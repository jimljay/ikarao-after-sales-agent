#!/usr/bin/env python3
"""Upgrade an existing ECS Docker workbench, preserving gateway/config/private data.
Run as root after an isolated image test. Never prints environment values.
"""
from __future__ import annotations
import argparse
from contextlib import closing, suppress
import hashlib
import http.client
from itertools import chain
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import shutil
import socket
import sqlite3
import ssl
import stat
import subprocess
import tempfile
import time
import urllib.request
import uuid

INTERNAL_NETWORK = 'ikarao-chat-internal'
INTERNAL_SUBNET = '172.30.10.0/24'
CHAT_CONTAINER = 'ikarao-chat-api'
CHAT_VOLUME = 'ikarao-chat-data'
CHAT_IP = '172.30.10.20'
CADDY_IP = '172.30.10.2'
AGENT_IPS = ('172.30.10.10', '172.30.10.11')
AGENT_ALIAS = 'ikarao-agent'
AGENT_CANDIDATE_ALIAS = 'ikarao-agent-candidate'


class DeploymentPreflightError(RuntimeError):
    """Deployment preflight failed before switching traffic."""


def docker(*args, timeout=120, capture=True, input=None):
    return subprocess.run(['docker',*args],check=True,text=True,capture_output=capture,timeout=timeout,input=input)


def inspect(name):return json.loads(docker('inspect',name).stdout)[0]


def _normalized_container_path(path):
    if '..' in PurePosixPath(path).parts:
        raise RuntimeError('Parent directory traversal (..) is not allowed in container path')
    return PurePosixPath(posixpath.normpath(str(PurePosixPath('/app') / path)))


def resolve_container_path(container_path, mounts):
    raw = container_path.strip() or '/app/.data/operations.db'
    path = _normalized_container_path(raw)
    matches = []
    for mount in mounts:
        dest = PurePosixPath(mount['Destination'])
        if dest == path or dest in path.parents:
            matches.append((dest, mount))
    dest, mount = max(matches, key=lambda item: len(item[0].parts), default=(None, {}))
    if not mount.get('RW') or not mount.get('Source'):
        raise RuntimeError('OPERATIONS_DB_PATH is not backed by a writable persistent mount')
    mount_root = Path(mount['Source'])
    return mount_root / path.relative_to(dest), mount_root


def resolve_db_triplet(container_db_path: PurePosixPath, mounts):
    return [resolve_container_path(str(container_db_path.with_name(container_db_path.name + suffix)), mounts)
            for suffix in ('', '-wal', '-shm')]


def verify_colocated_sqlite_triplet(triplet):
    db_path, wal_path, shm_path = (
        Path(entry[0] if isinstance(entry, (tuple, list)) else entry) for entry in triplet
    )
    db_parent = db_path.parent.resolve()
    for path, suffix in ((wal_path, '-wal'), (shm_path, '-shm')):
        if path.parent.resolve() / path.name != db_parent / (db_path.name + suffix):
            raise RuntimeError('Split-mount operations.db WAL/SHM cannot be safely inspected for in-flight sends')


def _mount_identity(mount_root: Path, *, allow_file=False):
    if mount_root.is_symlink():
        raise RuntimeError('Unexpected symlink inside persistent mount')
    real_path = mount_root.resolve(strict=True)
    if not real_path.is_dir() and not (allow_file and real_path.is_file()):
        raise RuntimeError('Expected persistent mount directory')
    st = os.stat(real_path)
    return str(real_path), st.st_dev, st.st_ino


def verify_within_mount(target: Path, mount_root: Path, *, expected_identity=None, allow_file=False):
    try:
        identity = _mount_identity(mount_root, allow_file=allow_file and target == mount_root)
    except (OSError, RuntimeError) as exc:
        if expected_identity is None:
            raise
        raise RuntimeError('Persistent mount identity changed before rollback') from exc
    if expected_identity is not None and identity != expected_identity:
        raise RuntimeError('Persistent mount identity changed before rollback')
    base = Path(identity[0])
    try:
        relative = target.relative_to(mount_root)
    except ValueError as exc:
        raise RuntimeError('Path outside persistent mount') from exc
    if '..' in relative.parts:
        raise RuntimeError('Path outside persistent mount')
    current = mount_root
    # A separately mounted directory or database file is itself the mount root.
    if not relative.parts:
        return identity
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise RuntimeError('Unexpected symlink inside persistent mount')
    if (not target.parent.resolve(strict=True).is_relative_to(base)
            or (target.exists() and not target.resolve(strict=True).is_relative_to(base))):
        raise RuntimeError('Path outside persistent mount')
    return identity


def paddle_gate_config(env, mounts):
    keys = ('PADDLE_LOCAL_PYTHON', 'PADDLE_LOCAL_MODELS', 'PADDLE_LOCAL_PAIR')
    paths = [env.get(key, '') for key in keys[:2]]
    if not any(paths):
        return {}, []
    if not all(path.startswith('/') for path in paths):
        raise RuntimeError('PADDLE_LOCAL_PYTHON and PADDLE_LOCAL_MODELS must both be absolute POSIX paths')
    paths = [_normalized_container_path(path) for path in paths]
    prod_sources = [Path(m['Source']).resolve() for m in mounts if m.get('RW') and m.get('Source')]
    destinations = [(PurePosixPath(posixpath.normpath(m['Destination'])), m) for m in mounts]
    paddle_mounts = []

    def include_readonly(dest, mount):
        if dest.is_relative_to('/app/.data'):
            raise RuntimeError('PaddleOCR mount cannot reside inside /app/.data')
        if mount.get('RW'):
            raise RuntimeError('PaddleOCR runtime path is backed by a writable mount; refusing isolated gate')
        if mount.get('Source'):
            src = Path(mount['Source']).resolve()
            if any(src == p or src in p.parents or p in src.parents for p in prod_sources):
                raise RuntimeError('PaddleOCR mount overlaps a writable production data path; refusing isolated gate')
        if mount not in paddle_mounts:
            paddle_mounts.append(mount)

    for path in paths:
        covering = [(dest, m) for dest, m in destinations if path.is_relative_to(dest)]
        dest, effective = max(covering, key=lambda item: len(item[0].parts), default=(None, None))
        if effective is not None:
            include_readonly(dest, effective)
        for sub_dest, sub_m in destinations:
            if sub_dest != dest and sub_dest.is_relative_to(path):
                if sub_m.get('RW'):
                    raise RuntimeError('PaddleOCR directory contains a writable nested mount; refusing isolated gate')
                include_readonly(sub_dest, sub_m)
    return {key: env[key] for key in keys if env.get(key)}, paddle_mounts


def mount_args(mounts):
    args = []
    for mount in mounts:
        source = mount.get('Name') if mount['Type'] == 'volume' else mount['Source']
        spec = f"type={mount['Type']},source={source},target={mount['Destination']}"
        args.extend(['--mount', spec if mount.get('RW') else spec + ',readonly'])
    return args


def verify_draft_runtime(image):
    result = docker('run', '--rm', '--network', 'none', '--read-only',
                    '--tmpfs', '/tmp:rw,nosuid,nodev,size=64m', '--entrypoint', 'python',
                    image, '-B', '-m', 'scripts.draft_runtime_gate', timeout=90)
    if 'DRAFT_RUNTIME_OK' not in result.stdout:
        raise DeploymentPreflightError('Draft runtime smoke gate did not complete')
    print(result.stdout.strip(), flush=True)


def verify_recognition(image, version, *, paddle_env=None, paddle_mounts=(), allow_no_paddle=False):
    """Exercise the candidate before creating a backup or interrupting the old writer."""
    probe = Path(__file__).with_name('recognition_gate.py').read_text(encoding='utf-8')
    image_id = docker('image', 'inspect', '--format', '{{.Id}}', image).stdout.strip()
    if not image_id.startswith('sha256:'):
        raise RuntimeError('Cannot identify candidate image')
    name = 'ikarao-recognition-' + uuid.uuid4().hex
    command = [
        'docker', 'run', '--name', name, '--rm', '--pull=never', '--network', 'none',
        '--read-only', '--cpus=1', '--memory=875m','--memory-swap=1200m', '--pids-limit=100',
        '--tmpfs', '/tmp:rw,size=220m', '--tmpfs', '/app/.data:rw,size=96m',
        '-e', 'IKARAO_ISOLATED_GATE=1', '-e', 'GATE_VERSION=' + version,
    ]
    for key, value in (paddle_env or {}).items():
        command.extend(['-e', f'{key}={value}'])
    command.extend(mount_args(m for m in paddle_mounts if not m.get('RW')
                              and not PurePosixPath(m['Destination']).is_relative_to('/app/.data')))
    if allow_no_paddle:
        command.extend(['-e', 'GATE_REQUIRE_PADDLE=0'])
    command.extend(['--entrypoint', 'python', '-i', image_id, '-B', '-u', '-'])
    try:
        result = subprocess.run(command, input=probe, text=True, timeout=1000, stdout=subprocess.PIPE)
    except BaseException:
        # A disconnected docker client can leave its disposable container running.
        subprocess.run(['docker', 'rm', '-f', name], capture_output=True, timeout=30)
        raise
    print(result.stdout, end='', flush=True)
    if result.returncode or result.stdout.splitlines()[-1:] != ['RECOGNITION_OK ' + version]:
        raise RuntimeError('Candidate failed the SN/order recognition gate')
    return image_id


def account_signature(root):
    path=root/'workbench-users.db'
    if not path.exists():return None
    with sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True) as db:
        # Compare the preserved identity/security fields across additive schema
        # upgrades, such as the new profile revision column.
        values=db.execute('SELECT id,username,name,password,role,active,created_at FROM users ORDER BY id').fetchall()
    return hashlib.sha256(repr(values).encode()).hexdigest(),len(values)


def protected_https(domain,secret,expected_online_chat_enabled=False):
    def request(path,method='GET',payload=None,cookie=None,origin=None,cron=None):
        connection=http.client.HTTPSConnection(domain,443,context=ssl.create_default_context(),timeout=20)
        connection._create_connection=lambda *a,**kw:socket.create_connection(('127.0.0.1',443),20)
        headers={}
        if origin:headers['Origin']=origin
        if cookie:headers['Cookie']=cookie
        if cron:headers['x-cron-secret']=cron
        body=json.dumps(payload).encode() if payload is not None else None
        if body is not None:headers['Content-Type']='application/json'
        connection.request(method,path,body=body,headers=headers)
        response=connection.getresponse();data=response.read();status=response.status;fields=response.getheaders();connection.close()
        return status,data,fields
    # The gateway deliberately strips the operator header on public requests.
    if request('/review/profile')[0]!=401 or request('/review/profile',cron=secret)[0]!=401:
        raise RuntimeError('Gateway is not restricting unauthenticated/operator-header access')
    if request('/review/users')[0] != 401:
        raise RuntimeError('Account administration is accessible without a session')
    status,body,_=request('/workbench')
    import re
    import sys
    project_root = Path(__file__).resolve().parent.parent
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from app.workbench_page import render_workbench_html
    source=render_workbench_html(online_chat_enabled=bool(expected_online_chat_enabled))
    served=body.decode()
    nonce=re.search(r'<style nonce="([^"]+)"',served)
    if status!=200 or not nonce or served.replace(nonce.group(1),'__NONCE__')!=source:
        raise RuntimeError('The public URL is not serving the exact new workbench source')
    print('Verified public source and unauthenticated access restrictions without provisioning production accounts.', flush=True)


LABEL='ikarao.upgrade'
CURRENT=Path('/opt/ikarao-workbench-current.json')
OFFLINE_ROLLBACK_PHASES = ('backed_up', 'renamed', 'created')


def atomic_json(path,value):
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as out:
        temporary=Path(out.name)
        out.write(json.dumps(value).encode())
        out.flush()
        os.fsync(out.fileno())
    temporary.replace(path)
    fsync_directory(path.parent)


def fsync_directory(directory):
    fd=os.open(directory,os.O_RDONLY)
    try:os.fsync(fd)
    finally:os.close(fd)


def atomic_copy(source, target, *, uid=None, gid=None, mode=None):
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
        temporary = Path(out.name)
    try:
        shutil.copy2(source, temporary)
        with temporary.open('rb') as copied:
            if uid is not None and gid is not None:
                os.chown(temporary, uid, gid)
            if mode is not None:
                os.chmod(temporary, mode)
            os.fsync(copied.fileno())
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def snapshot_offline_targets(backup, targets, *, resolved=False):
    """Expand legacy database paths unless each SQLite file was resolved separately."""
    directory = backup / 'pre-migration'
    directory.mkdir(mode=0o700, exist_ok=True)
    manifest = directory / 'manifest.json'
    entries = json.loads(manifest.read_text()) if manifest.exists() else []
    recorded = {entry['target'] for entry in entries}
    for item in targets:
        # A bare database path denotes a file directly under its mount root.
        db, mount_root = (item, item.parent) if isinstance(item, Path) else item
        file_mount = db == mount_root and mount_root.is_file()
        suffixes = ('',) if resolved or file_mount else ('', '-wal', '-shm')
        for suffix in suffixes:
            target = db.with_name(db.name + suffix)
            mount_real, mount_dev, mount_ino = verify_within_mount(target, mount_root, allow_file=file_mount)
            if str(target) in recorded:
                continue
            existed = target.exists()
            snapshot = f'{len(entries):04d}-{target.name}'
            metadata = {}
            if existed:
                st = os.lstat(target)
                metadata = dict(uid=st.st_uid, gid=st.st_gid, mode=stat.S_IMODE(st.st_mode))
                atomic_copy(target, directory / snapshot)
            entries.append(dict(target=str(target), mount_root=str(mount_root),
                                mount_real=mount_real, mount_dev=mount_dev, mount_ino=mount_ino,
                                file_mount=file_mount, existed=existed, snapshot=snapshot, **metadata))
            recorded.add(str(target))
    atomic_json(manifest, entries)
    fsync_directory(backup)


def snapshot_offline_directory(backup, target_dir, mount_root):
    mount_real, mount_dev, mount_ino = verify_within_mount(target_dir, mount_root)
    existed = target_dir.exists()
    if existed and not target_dir.is_dir():
        raise RuntimeError('Expected directory for offline migration snapshot')
    directory = backup / 'pre-migration'
    directory.mkdir(mode=0o700, exist_ok=True)
    manifest = directory / 'manifest.json'
    entries = json.loads(manifest.read_text()) if manifest.exists() else []
    if any(entry['target'] == str(target_dir) for entry in entries):
        return
    entries.append(dict(kind='directory', target=str(target_dir), mount_root=str(mount_root),
                        mount_real=mount_real, mount_dev=mount_dev, mount_ino=mount_ino,
                        existed=existed,
                        existing_entries=sorted(p.name for p in target_dir.iterdir()) if existed else []))
    atomic_json(manifest, entries)
    fsync_directory(backup)


def _verified_rollback_target(entry):
    target = Path(entry['target'])
    expected = (entry.get('mount_real'), entry.get('mount_dev'), entry.get('mount_ino'))
    verify_within_mount(target, Path(entry['mount_root']), expected_identity=expected,
                        allow_file=bool(entry.get('file_mount')))
    return target


def rollback_offline_migrations(backup):
    directory = backup / 'pre-migration'
    entries = json.loads((directory / 'manifest.json').read_text())
    # Reject stale mounts across the entire manifest before changing any files.
    for entry in entries:
        _verified_rollback_target(entry)
    for entry in entries:
        target = _verified_rollback_target(entry)
        if entry.get('kind') == 'directory':
            if target.exists():
                existing_entries = set(entry['existing_entries'])
                for p in target.iterdir():
                    if p.name not in existing_entries and not p.is_symlink() and p.is_file():
                        p.unlink()
                fsync_directory(target)
                if not entry['existed'] and not any(target.iterdir()):
                    target.rmdir()
        elif entry.get('file_mount') and entry['existed']:
            # Replacing the path would leave the bind mount on the migrated inode.
            with (directory / entry['snapshot']).open('rb') as source, target.open('wb') as out:
                shutil.copyfileobj(source, out)
                out.flush()
                os.chown(out.fileno(), entry['uid'], entry['gid'])
                os.chmod(out.fileno(), entry['mode'])
                os.fsync(out.fileno())
        elif entry['existed']:
            atomic_copy(directory / entry['snapshot'], target, uid=entry.get('uid'),
                        gid=entry.get('gid'), mode=entry.get('mode'))
        else:
            target.unlink(missing_ok=True)
        fsync_directory(target.parent)


def run_release_helper(candidate_id, mounts, env_file, release, step, program, timeout, extra_mounts=()):
    helper_name = f"ikarao-upgrade-{step}-{release[:12]}-{uuid.uuid4().hex[:8]}"
    command = ['run', '--name', helper_name, '--rm', '--label', f'{LABEL}={release}',
               '--label', 'ikarao.upgrade.role=helper', '--network', 'none',
               '--env-file', str(env_file), '-i', *extra_mounts, *mount_args(mounts)]
    try:
        return subprocess.run(['docker', *command, candidate_id, 'python', '-'],
                              input=program, text=True, capture_output=True, timeout=timeout)
    except BaseException:
        # Preserve the original failure if the daemon is unavailable. Restore
        # also checks for surviving helpers before allowing any writer back.
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(['docker', 'rm', '-f', helper_name], capture_output=True, timeout=30)
        raise


def containers(all_states=False):
    ids=docker('ps','-aq' if all_states else '-q','--no-trunc').stdout.split()
    return json.loads(docker('inspect',*ids).stdout) if ids else []


def writers(roots, expected=None):
    roots = [roots] if isinstance(roots, Path) else roots
    roots = [root.resolve() for root in roots]
    actual=set()
    for container in containers():
        for mount in container['Mounts']:
            if not mount.get('RW') or not mount.get('Source'):continue
            source=Path(mount['Source']).resolve()
            if any(source == root or source in root.parents or root in source.parents for root in roots):
                actual.add(container['Id'])
    if actual!=({expected} if expected else set()):
        raise RuntimeError('Unexpected data volume writer, refusing switch')


def policy(old):
    p=old['HostConfig']['RestartPolicy']
    name=p['Name'] or 'no'
    if name=='on-failure' and p.get('MaximumRetryCount'):
        name+=':'+str(p['MaximumRetryCount'])
    return name


PROBE_PORT = 8081


def probe(route):
    with urllib.request.urlopen(
        f'http://127.0.0.1:{PROBE_PORT}/' + route, timeout=3
    ) as response:
        if response.status!=200:raise RuntimeError('probe error')
        return json.load(response)


def business_ready(version):
    status=probe('healthz')
    if status.get('version')!=version or status.get('status')!='ok':return False
    if version=='1.7.11':return True  # No /ready on the original rollback image.
    result=probe('ready')
    return result.get('status')=='ready' and all(result.get('checks',{}).get(key) is True
               for key in ('databases','worker','sync','queue','disk'))


def verify_idle(roots, extra_dbs=()):
    roots = [roots] if isinstance(roots, Path) else roots
    discovered = (path for root in roots if root.is_dir() for path in root.rglob('*.db'))
    seen = set()
    for path in chain(extra_dbs, discovered):
        if path.is_symlink():
            raise RuntimeError('Unexpected database link')
        if not path.exists():
            continue
        path = path.resolve(strict=True)
        if path in seen:
            continue
        seen.add(path)
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operations'").fetchone():continue
            if db.execute("""SELECT 1 FROM operations WHERE kind='human_send' AND
                  json_extract(data,'$.state')='sending' AND json_extract(data,'$.updated_at')>? LIMIT 1""",
                  (time.time()-900,)).fetchone():
                raise RuntimeError('In-flight human send, retry upgrade later')


def _parse_online_chat_bool(value, default=False):
    if type(value) is bool:
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    text = str(value).strip().lower()
    if text in ('1', 'true', 'yes', 'on'):
        return True
    if text in ('0', 'false', 'no', 'off', ''):
        return False
    return default


def _container_env(container):
    if not isinstance(container, dict):
        return {}
    values = {}
    for entry in (container.get('Config') or {}).get('Env') or []:
        if isinstance(entry, str) and '=' in entry:
            key, value = entry.split('=', 1)
            values[key] = value
    return values


def _read_env_file(path):
    path = Path(path)
    if not path.is_file():
        raise DeploymentPreflightError('Chat 环境文件不存在')
    values = {}
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[7:].strip()
        if '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def read_agent_online_chat_enabled(agent_container_env):
    if not agent_container_env:
        return False
    return _parse_online_chat_bool(agent_container_env.get('AGENT_ONLINE_CHAT_ENABLED', 'false'))


def read_chat_api_online_chat_enabled(chat_container_env):
    if not chat_container_env:
        return False
    return _parse_online_chat_bool(chat_container_env.get('CHAT_API_ONLINE_CHAT_ENABLED', 'false'))


def resolve_online_chat_flags(agent_env, chat_env):
    for forbidden in ('CHAT_API_ONLINE_CHAT_ENABLED', 'CHAT_INTERNAL_PROXY_SECRET'):
        if forbidden in agent_env:
            raise DeploymentPreflightError('严禁将 Chat API 专属变量写入 Agent 容器环境：' + forbidden)
    agent_enabled = read_agent_online_chat_enabled(agent_env)
    chat_enabled = read_chat_api_online_chat_enabled(chat_env)
    if agent_enabled != chat_enabled:
        raise DeploymentPreflightError('AGENT_ONLINE_CHAT_ENABLED 与 CHAT_API_ONLINE_CHAT_ENABLED 不一致，拒绝升级')
    return bool(agent_enabled and chat_enabled)


def discover_chat_container(name=CHAT_CONTAINER):
    try:
        return inspect(name)
    except Exception:
        return None


def _chat_env_from_sources(chat_container, chat_env_file=None):
    # The live container's Config.Env is authoritative. Never let a local
    # env file override (and hide drift in) the running container config.
    if chat_container is not None:
        return _container_env(chat_container)
    if chat_env_file is not None:
        return _read_env_file(chat_env_file)
    return {}


def _trusted_list(env, key, expected):
    raw = env.get(key, '')
    entries = [part.strip() for part in str(raw).split(',') if part.strip()]
    if not entries or any('/' in entry for entry in entries):
        raise DeploymentPreflightError(f'{key} 必须只包含精确受信 IP')
    if set(entries) != set(expected):
        raise DeploymentPreflightError(f'{key} 与预批准精确 IP 列表不一致')
    return set(entries)


def _network_subnet_ok(network):
    if not isinstance(network, dict):
        return False
    if 'Internal' in network and network.get('Internal') is not True:
        return False
    configs = (network.get('IPAM') or {}).get('Config') or []
    subnets = {entry.get('Subnet') for entry in configs if isinstance(entry, dict)}
    return INTERNAL_SUBNET in subnets


def _choose_agent_ips(old):
    networks = (old.get('NetworkSettings') or {}).get('Networks') or {}
    attached = networks.get(INTERNAL_NETWORK) or {}
    existing_ip = attached.get('IPAddress') or ''
    if existing_ip in AGENT_IPS:
        original = existing_ip
        candidate = AGENT_IPS[1] if existing_ip == AGENT_IPS[0] else AGENT_IPS[0]
    else:
        if existing_ip:
            raise DeploymentPreflightError('现有 Agent 内部网络 IP 不在预批准列表')
        original = AGENT_IPS[1]
        candidate = AGENT_IPS[0]
    return original, candidate


def _is_caddy_container(container):
    name = str(container.get('Name') or '').lstrip('/').lower()
    image = str(
        container.get('Image')
        or ((container.get('Config') or {}).get('Image'))
        or ''
    ).lower()
    labels = (container.get('Config') or {}).get('Labels') or {}
    return (
        name in ('caddy', 'ikarao-caddy')
        or 'caddy' in name
        or 'caddy' in image
        or labels.get('com.docker.compose.service') == 'caddy'
    )


def verify_caddy_network_identity(network):
    """Verify any configured Caddy container owns the exact trusted IP."""
    try:
        all_containers = containers(True)
    except Exception:
        all_containers = []
    caddy_containers = [c for c in all_containers if _is_caddy_container(c)]
    if len(caddy_containers) > 1:
        raise DeploymentPreflightError('检测到多个 Caddy 容器，无法确认受信代理身份')
    if not caddy_containers:
        raise DeploymentPreflightError('未找到已配置的 Caddy 容器，无法确认受信代理身份')
    network_owner = None
    net_containers = network.get('Containers') if isinstance(network, dict) else None
    if isinstance(net_containers, dict):
        for cid, entry in net_containers.items():
            if not isinstance(entry, dict):
                continue
            address = str(entry.get('IPv4Address') or '').split('/')[0]
            if address == CADDY_IP:
                network_owner = (
                    str(cid),
                    str(entry.get('Name') or '').lstrip('/'),
                )
                break
    if caddy_containers:
        caddy = caddy_containers[0]
        endpoint = (
            ((caddy.get('NetworkSettings') or {}).get('Networks') or {})
            .get(INTERNAL_NETWORK)
        )
        if not endpoint:
            raise DeploymentPreflightError('Caddy 容器未接入 ikarao-chat-internal 网络')
        ipam_ip = ((endpoint.get('IPAMConfig') or {}).get('IPv4Address') or '')
        actual_ip = endpoint.get('IPAddress') or ''
        if ipam_ip and ipam_ip != CADDY_IP:
            raise DeploymentPreflightError('Caddy 内部网络静态 IP 不是预批准的 172.30.10.2')
        if actual_ip and actual_ip != CADDY_IP:
            raise DeploymentPreflightError('Caddy 内部网络运行 IP 不是预批准的 172.30.10.2')
        if not ipam_ip and not actual_ip:
            raise DeploymentPreflightError('Caddy 内部网络缺少静态 IP 配置')
        if network_owner is None:
            raise DeploymentPreflightError(
                '未找到受信代理 IP 172.30.10.2 的持有容器，无法确认 Caddy 实际运行地址'
            )
        caddy_id = str(caddy.get('Id') or '')
        caddy_name = str(caddy.get('Name') or '').lstrip('/')
        if network_owner[0] != caddy_id and network_owner[1] != caddy_name:
            raise DeploymentPreflightError('信任 IP 172.30.10.2 被其他容器占用')
        return caddy
    raise DeploymentPreflightError('未找到已配置的 Caddy 容器，无法确认受信代理身份')


def preflight_chat_deployment(old, root, agent_env, chat_env, chat_container):
    if chat_container is None:
        raise DeploymentPreflightError('ikarao-chat-api 容器不存在')
    if not (chat_container.get('Id') or chat_container.get('Image')):
        raise DeploymentPreflightError('ikarao-chat-api 镜像/容器信息不完整')
    for key in ('WORKBENCH_FORWARD_AUTH_SECRET', 'CHAT_SERVICE_SECRET'):
        if not str(agent_env.get(key) or '').strip():
            raise DeploymentPreflightError('Agent 内部密钥配置缺失：' + key)
    for key in ('CHAT_INTERNAL_PROXY_SECRET', 'CHAT_SERVICE_SECRET'):
        if not str(chat_env.get(key) or '').strip():
            raise DeploymentPreflightError('Chat API 内部密钥配置缺失：' + key)
    if str(agent_env.get('CHAT_SERVICE_SECRET')) != str(chat_env.get('CHAT_SERVICE_SECRET')):
        raise DeploymentPreflightError('Agent 与 Chat API 的 CHAT_SERVICE_SECRET 不一致')
    _trusted_list(agent_env, 'WORKBENCH_TRUSTED_PROXY_IPS', {CADDY_IP})
    _trusted_list(agent_env, 'WORKBENCH_TRUSTED_INTERNAL_IPS', {CHAT_IP})
    _trusted_list(chat_env, 'CHAT_TRUSTED_PROXY_IPS', {CADDY_IP})
    _trusted_list(chat_env, 'CHAT_TRUSTED_INTERNAL_IPS', set(AGENT_IPS))
    if chat_env.get('CHAT_API_ONLINE_CHAT_ENABLED') is not None:
        if not read_chat_api_online_chat_enabled(chat_env):
            raise DeploymentPreflightError('Chat API 在线聊天硬开关未开启')
    mounts = chat_container.get('Mounts') or []
    data_mount = next((m for m in mounts if m.get('Destination') == '/app/.data'), None)
    if not data_mount or not data_mount.get('RW'):
        raise DeploymentPreflightError('ikarao-chat-api 缺少独立 /app/.data 卷')
    if data_mount.get('Type') not in (None, 'volume'):
        raise DeploymentPreflightError('ikarao-chat-api /app/.data 必须使用独立卷')
    volume_name = data_mount.get('Name') or ''
    if volume_name and volume_name != CHAT_VOLUME:
        raise DeploymentPreflightError('ikarao-chat-api 必须使用独立卷 ikarao-chat-data')
    source = data_mount.get('Source')
    if source:
        try:
            source_path = Path(source).resolve()
            agent_root = Path(root).resolve()
        except OSError as exc:
            raise DeploymentPreflightError('无法解析 Chat 数据卷路径') from exc
        if (source_path == agent_root or source_path in agent_root.parents
                or agent_root in source_path.parents):
            raise DeploymentPreflightError('Chat 数据卷路径与 Agent 数据卷重叠')
    try:
        volume_data = docker('volume', 'inspect', CHAT_VOLUME)
        if not (volume_data.stdout or '').strip():
            raise DeploymentPreflightError('ikarao-chat-data 卷不存在')
        parsed_volume = json.loads(volume_data.stdout)
        if not parsed_volume:
            raise DeploymentPreflightError('ikarao-chat-data 卷不存在')
    except DeploymentPreflightError:
        raise
    except Exception as exc:
        raise DeploymentPreflightError('ikarao-chat-data 卷不存在') from exc
    try:
        network_data = json.loads(docker('network', 'inspect', INTERNAL_NETWORK).stdout)
        if isinstance(network_data, list):
            network = network_data[0] if network_data else None
        else:
            network = network_data
        if not _network_subnet_ok(network):
            raise DeploymentPreflightError('ikarao-chat-internal 网络/子网配置不符合要求')
        verify_caddy_network_identity(network)
    except DeploymentPreflightError:
        raise
    except Exception as exc:
        raise DeploymentPreflightError('ikarao-chat-internal 内部网络不存在') from exc
    chat_networks = ((chat_container.get('NetworkSettings') or {}).get('Networks') or {})
    if set(chat_networks.keys()) != {INTERNAL_NETWORK}:
        raise DeploymentPreflightError('ikarao-chat-api 存在预期之外的 Docker 网络')
    chat_endpoint = chat_networks.get(INTERNAL_NETWORK) or {}
    chat_ip = chat_endpoint.get('IPAddress') or ''
    chat_ipam_ip = ((chat_endpoint.get('IPAMConfig') or {}).get('IPv4Address') or '')
    if chat_ip and chat_ip != CHAT_IP:
        raise DeploymentPreflightError('ikarao-chat-api 内部网络运行 IP 错误')
    if chat_ipam_ip and chat_ipam_ip != CHAT_IP:
        raise DeploymentPreflightError('ikarao-chat-api 内部网络静态 IP 错误')
    if CHAT_IP not in (chat_ip, chat_ipam_ip):
        raise DeploymentPreflightError('ikarao-chat-api 内部网络静态 IP 错误')
    chat_aliases = chat_endpoint.get('Aliases') or []
    if 'chat-api' not in chat_aliases:
        raise DeploymentPreflightError('ikarao-chat-api 缺少 chat-api 服务别名')
    host_config = chat_container.get('HostConfig') or {}
    if host_config.get('PortBindings'):
        raise DeploymentPreflightError('ikarao-chat-api 不应发布宿主机端口')
    network_ports = ((chat_container.get('NetworkSettings') or {}).get('Ports') or {})
    if any(bindings for bindings in network_ports.values()):
        raise DeploymentPreflightError('ikarao-chat-api 存在意外端口映射')
    exposed_ports = set(
        ((chat_container.get('Config') or {}).get('ExposedPorts') or {}).keys()
    )
    if exposed_ports - {'8090/tcp'}:
        raise DeploymentPreflightError('ikarao-chat-api 暴露了非预期端口')
    extra_mounts = [m for m in mounts if m.get('Destination') != '/app/.data']
    if extra_mounts:
        raise DeploymentPreflightError('ikarao-chat-api 存在非预期挂载')
    original_ip, candidate_ip = _choose_agent_ips(old)
    return {
        'chat_env': chat_env,
        'chat_container_name': CHAT_CONTAINER,
        'chat_container_id': chat_container.get('Id') or CHAT_CONTAINER,
        'agent_original_ip': original_ip,
        'agent_candidate_ip': candidate_ip,
        'internal_network': INTERNAL_NETWORK,
        'agent_alias': AGENT_ALIAS,
        'service_secret': str(agent_env.get('CHAT_SERVICE_SECRET')),
        'agent_env': dict(agent_env),
        'chat_env': dict(chat_env),
    }


def connect_agent_internal_network(container_id, ip, alias=AGENT_ALIAS):
    command = ['network', 'connect', '--ip', ip]
    if alias:
        command.extend(['--alias', alias])
    command.extend([INTERNAL_NETWORK, container_id])
    docker(*command)


def _verify_agent_internal_aliases(aliases, alias, *, require_present):
    """Enforce the strict single-role alias contract for the internal network."""
    values = [str(item) for item in (aliases or [])]
    if alias == AGENT_CANDIDATE_ALIAS:
        if AGENT_ALIAS in values:
            raise DeploymentPreflightError(
                '候选 Agent 网络别名不得同时包含生产别名 ikarao-agent'
            )
        if alias not in values and (require_present or values):
            raise DeploymentPreflightError(
                '候选 Agent 缺少精确的 ikarao-agent-candidate 网络别名'
            )
    elif alias == AGENT_ALIAS:
        if AGENT_CANDIDATE_ALIAS in values:
            raise DeploymentPreflightError(
                '生产 Agent 网络别名不得同时包含候选别名 ikarao-agent-candidate'
            )
        if alias not in values and (require_present or values):
            raise DeploymentPreflightError(
                'Agent internal network alias verification failed'
            )
    elif alias and alias not in values and (require_present or values):
        raise DeploymentPreflightError(
            'Agent internal network alias verification failed'
        )
    return True


def verify_agent_internal_network_prestart(
    container_id, expected_ip, alias=AGENT_ALIAS
):
    """Validate the requested static IP/alias before the container starts."""
    container = inspect(container_id)
    networks = (container.get('NetworkSettings') or {}).get('Networks') or {}
    endpoint = networks.get(INTERNAL_NETWORK)
    if not endpoint:
        raise RuntimeError('Agent container is not attached to the internal chat network')
    ipam_ip = ((endpoint.get('IPAMConfig') or {}).get('IPv4Address') or '')
    actual_ip = endpoint.get('IPAddress') or ''
    if ipam_ip and ipam_ip != expected_ip:
        raise RuntimeError('Agent internal network IPAM IP verification failed')
    if actual_ip and actual_ip != expected_ip:
        raise RuntimeError('Agent internal network pre-start IP verification failed')
    if not ipam_ip and not actual_ip:
        raise RuntimeError('Agent internal network IPAM configuration missing')
    aliases = endpoint.get('Aliases') or []
    _verify_agent_internal_aliases(aliases, alias, require_present=False)
    return True


def verify_agent_internal_network_running(
    container_id, expected_ip, alias=AGENT_ALIAS
):
    """Validate the actual running IPv4 address and service alias."""
    container = inspect(container_id)
    networks = (container.get('NetworkSettings') or {}).get('Networks') or {}
    endpoint = networks.get(INTERNAL_NETWORK)
    if not endpoint:
        raise RuntimeError('Agent container is not attached to the internal chat network')
    ip = endpoint.get('IPAddress') or ''
    ipam_ip = ((endpoint.get('IPAMConfig') or {}).get('IPv4Address') or '')
    if ip != expected_ip:
        raise RuntimeError('Agent internal network running IP verification failed')
    if ipam_ip and ipam_ip != expected_ip:
        raise RuntimeError('Agent internal network IPAM IP verification failed')
    aliases = endpoint.get('Aliases') or []
    _verify_agent_internal_aliases(aliases, alias, require_present=True)
    return True


def verify_agent_internal_network(container_id, expected_ip, alias=AGENT_ALIAS):
    return verify_agent_internal_network_running(container_id, expected_ip, alias=alias)


def ensure_agent_internal_network(
    container_id, expected_ip, *, started=None, alias=AGENT_ALIAS
):
    if started is None:
        started = bool((inspect(container_id).get('State') or {}).get('Running'))
    try:
        connect_agent_internal_network(container_id, expected_ip, alias=alias)
    except Exception:
        pass
    if started:
        verify_agent_internal_network_running(container_id, expected_ip, alias=alias)
    else:
        verify_agent_internal_network_prestart(
            container_id, expected_ip, alias=alias
        )
    return True


_INTERNAL_PROBE_PROGRAM = """import json,sys,urllib.request,urllib.error
cfg=json.load(sys.stdin)
headers={'X-Chat-Service-Secret':cfg['secret']}
method=cfg.get('method') or 'GET'
data=None
if method != 'GET':
    data=json.dumps(cfg.get('json_body') or {}).encode('utf-8')
    headers['Content-Type']='application/json'
req=urllib.request.Request(cfg['url'],data=data,headers=headers,method=method)
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
status=0
body={}
try:
    response=opener.open(req,timeout=4)
    status=response.status
    body=json.load(response)
except urllib.error.HTTPError as exc:
    status=exc.code
except Exception:
    status=0
print(json.dumps({'status':status,'body':body if isinstance(body,dict) else {}}))
"""


def _docker_internal_probe(
    container_id,
    url,
    secret,
    expect_key=None,
    *,
    method='GET',
    json_body=None,
    expect_value=True,
    validator=None,
):
    payload = json.dumps({
        'url': url,
        'secret': secret,
        'method': method,
        'json_body': json_body or {},
    })
    result = docker(
        'exec', '-i', container_id,
        'python', '-c', _INTERNAL_PROBE_PROGRAM,
        input=payload,
    )
    lines = [line.strip() for line in (result.stdout or '').splitlines() if line.strip()]
    if not lines:
        raise RuntimeError('Internal auth probe returned no output')
    try:
        parsed = json.loads(lines[-1])
    except Exception as exc:
        raise RuntimeError('Internal auth probe returned invalid output') from exc
    body = parsed.get('body') if isinstance(parsed, dict) else {}
    status = parsed.get('status') if isinstance(parsed, dict) else None
    if status != 200 or not isinstance(body, dict):
        code = body.get('code') if isinstance(body, dict) else None
        detail = f" status={status}" + (f" code={code}" if code else '')
        raise RuntimeError('Internal auth probe failed:' + detail)
    if expect_key is not None and body.get(expect_key) is not expect_value:
        raise RuntimeError('Internal auth probe failed')
    if validator is not None:
        validator(body)
    return body


def validate_gate_refresh_payload(body):
    """Require a fresh successful gate probe and an enabled deployment."""
    if not isinstance(body, dict):
        raise RuntimeError('Chat gate refresh probe failed: invalid payload')
    if (
        body.get('refreshed') is not True
        or body.get('gate_state') != 'enabled'
        or body.get('deploy_enabled') is not True
    ):
        error = body.get('refresh_error')
        suffix = f" ({error})" if error else ''
        raise RuntimeError(
            'Chat gate refresh probe failed: fresh gate probe and enabled deployment not confirmed'
            + suffix
        )
    return True


def probe_agent_to_chat(
    agent_container_id,
    secret,
    chat_url=None,
    *,
    agent_env=None,
    expect_key='deploy_enabled',
):
    configured = None
    if chat_url:
        configured = chat_url
    elif isinstance(agent_env, dict):
        configured = agent_env.get('CHAT_API_INTERNAL_URL')
    base = (configured or 'http://chat-api:8090').rstrip('/')
    return _docker_internal_probe(
        agent_container_id,
        base + '/internal/chat/status',
        secret,
        expect_key,
    )


def probe_chat_to_agent(
    chat_container_id,
    secret,
    agent_ip=None,
    *,
    chat_env=None,
    agent_url=None,
):
    configured = None
    if agent_url:
        configured = agent_url
    elif isinstance(chat_env, dict):
        configured = chat_env.get('CHAT_AGENT_INTERNAL_URL')
    if configured:
        base = str(configured).rstrip('/')
    elif agent_ip:
        base = f'http://{agent_ip}:8080'
    else:
        base = 'http://ikarao-agent:8080'
    return _docker_internal_probe(
        chat_container_id,
        base + '/internal/auth/chat-gate',
        secret,
        'enabled',
    )


def trigger_chat_gate_refresh(
    agent_container_id,
    secret,
    *,
    probe_url=None,
    chat_url=None,
    agent_env=None,
):
    """Trigger gate refresh from the trusted Agent container (never chat-api)."""
    configured = None
    if chat_url:
        configured = chat_url
    elif isinstance(agent_env, dict):
        configured = agent_env.get('CHAT_API_INTERNAL_URL')
    base = (configured or 'http://chat-api:8090').rstrip('/')
    body = {}
    if probe_url:
        body['probe_url'] = probe_url
    return _docker_internal_probe(
        agent_container_id,
        base + '/internal/chat/gate-refresh',
        secret,
        None,
        method='POST',
        json_body=body,
        validator=validate_gate_refresh_payload,
    )


def trigger_rollback_chat_gate_refresh(
    agent_container_id,
    secret,
    *,
    attempts=3,
    chat_url=None,
    agent_env=None,
):
    """Refresh the rollback gate with bounded retries for startup transients."""
    last_error = None
    refresh_kwargs = {}
    if chat_url is not None:
        refresh_kwargs['chat_url'] = chat_url
    if agent_env is not None:
        refresh_kwargs['agent_env'] = agent_env
    for attempt in range(attempts):
        try:
            return trigger_chat_gate_refresh(
                agent_container_id, secret, **refresh_kwargs
            )
        except Exception as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(
        'Rollback failed: restored agent could not refresh chat deployment gate'
    ) from last_error


def verify_internal_auth_probes(
    agent_container_id,
    chat_container_id,
    secret,
    agent_ip=None,
    *,
    agent_env=None,
    chat_env=None,
    agent_url=None,
    agent_to_chat_expect_key='deploy_enabled',
):
    probe_agent_to_chat(
        agent_container_id,
        secret,
        agent_env=agent_env,
        expect_key=agent_to_chat_expect_key,
    )
    probe_chat_to_agent(
        chat_container_id,
        secret,
        agent_ip=agent_ip,
        chat_env=chat_env,
        agent_url=agent_url,
    )
    return {'agent_to_chat': True, 'chat_to_agent': True}


def restore(backup):
    state=json.loads((backup/'upgrade.json').read_text())
    protected_roots = [Path(p) for p in state.get('roots') or [state['root']]]
    name=state['name']
    old=inspect(state['original'])
    if old['Id']!=state['original'] or old['Name'].lstrip('/') not in (name,state['previous']):
        raise RuntimeError('Original identity changed; manual inspection required')
    candidate_ids = {
        value
        for value in (state.get('candidate_id'), state.get('candidate_container'))
        if value
    }
    candidate=next(
        (
            c
            for c in containers(True)
            if c['Id'] != old['Id']
            and c['Id'] != state.get('original')
            and (
                c['Name'].lstrip('/') == name
                or (state.get('candidate_container') and c['Name'].lstrip('/') == state.get('candidate_container'))
                or (state.get('candidate_id') and c['Id'] == state.get('candidate_id'))
            )
        ),
        None,
    )
    if candidate and candidate['Id']!=old['Id']:
        if (candidate['Config'].get('Labels') or {}).get(LABEL)!=state['release']:
            raise RuntimeError('Refusing to replace an unrelated container')
        if candidate['State']['Running']:
            if state.get('ops_triplet'):
                verify_colocated_sqlite_triplet(state['ops_triplet'])
            verify_idle(protected_roots, extra_dbs=(Path(state['ops_db']),) if state.get('ops_db') else ())
            docker('stop','--time','90',candidate['Id'],timeout=110)
        if inspect(candidate['Id'])['State']['Running']:raise RuntimeError('New writer still running')
        docker('rm',candidate['Id'])
    for c in containers(True):
        labels = c['Config'].get('Labels') or {}
        if (c['Id'] == old['Id'] or labels.get(LABEL) != state['release']
                or labels.get('ikarao.upgrade.role') != 'helper'):
            continue
        try:
            if c['State']['Running']:
                docker('stop', '--time', '15', c['Id'], timeout=30)
            docker('rm', c['Id'])
        except subprocess.CalledProcessError:
            # --rm can remove a helper as soon as it stops.
            if any(row['Id'] == c['Id'] for row in containers(True)):
                raise
    old=inspect(state['original'])
    writers(protected_roots, old['Id'] if old['State']['Running'] else None)
    manifest = backup / 'pre-migration' / 'manifest.json'
    if (not old['State']['Running'] and state.get('phase') in OFFLINE_ROLLBACK_PHASES
            and not state.get('offline_rollback_consumed') and manifest.exists()):
        rollback_offline_migrations(backup)
        state['offline_rollback_consumed'] = True
        atomic_json(backup / 'upgrade.json', state)
        manifest.replace(manifest.with_name('manifest.applied.json'))
        fsync_directory(manifest.parent)
    if old['Name'].lstrip('/')!=name:docker('rename',old['Id'],name)
    if policy(old)!=state['policy']:docker('update','--restart='+state['policy'],old['Id'])
    old_running = bool((inspect(old['Id']).get('State') or {}).get('Running'))
    if state.get('chat_deploy_enabled'):
        ensure_agent_internal_network(
            old['Id'],
            state.get('chat_agent_original_ip') or AGENT_IPS[1],
            started=old_running,
        )
    if not old_running:docker('start',old['Id'])
    current=inspect(name)
    if current['Id']!=old['Id'] or not current['State']['Running']:
        raise RuntimeError('Rollback not verified')
    if state.get('chat_deploy_enabled'):
        verify_agent_internal_network_running(
            old['Id'], state.get('chat_agent_original_ip') or AGENT_IPS[1]
        )
    writers(protected_roots, old['Id'])
    for _ in range(40):
        try:
            if business_ready(state['original_version']):break
        except Exception:pass
        time.sleep(1)
    else:raise RuntimeError('Original writer running but rollback health not verified')
    if state.get('chat_deploy_enabled'):
        # Restore the dual deployment gate against the rolled-back agent so
        # Chat API does not keep a stale gate observation from the candidate.
        # Wait until the restored old Agent is healthy first, then have that
        # same container initiate the refresh; failures are rollback failures
        # and must never be swallowed.
        old_env = _container_env(old)
        secret = str(old_env.get('CHAT_SERVICE_SECRET') or '')
        chat_target = state.get('chat_container_id') or state.get('chat_container')
        if not secret or not chat_target:
            raise RuntimeError(
                'Rollback failed: missing chat gate refresh secret or target'
            )
        trigger_rollback_chat_gate_refresh(
            old['Id'], secret, agent_env=old_env
        )
    if CURRENT.exists() and json.loads(CURRENT.read_text()).get('backup')==str(backup):
        if state.get('last') is not None:atomic_json(CURRENT,state['last'])
        else:CURRENT.unlink()
    atomic_json(backup/'upgrade.json',{**state,'phase':'rolled_back'})
    print('Rollback confirmed: original container is the sole running writer.',flush=True)


def main():
    import fcntl
    import signal
    def interrupt(*_):raise InterruptedError('upgrade terminated')
    signal.signal(signal.SIGTERM,interrupt)
    os.umask(0o077)
    with Path('/run/lock/ikarao-maintenance.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        upgrade()


def upgrade():
    global PROBE_PORT
    parser=argparse.ArgumentParser()
    parser.add_argument('--container',default='ikarao-agent')
    parser.add_argument('--image')
    parser.add_argument('--domain')
    parser.add_argument('--backup-dir',type=Path,required=True)
    parser.add_argument('--version',default='1.8.0')
    parser.add_argument('--allow-no-paddle', action='store_true', default=False)
    parser.add_argument('--product-source',type=Path)
    parser.add_argument('--product-sha256')
    parser.add_argument('--repair-customer-records',action='store_true')
    parser.add_argument('--expected-auto-drafting',choices=('paused','enabled'),default='paused',
                        help='Validate the operator-confirmed existing setting without changing it.')
    parser.add_argument('--mail-priority-wait-cap-4', choices=('true','false'),
                        help='Set the waiting-only priority cap on the new container; otherwise retain its previous setting.')
    parser.add_argument('--chat-container', default=CHAT_CONTAINER)
    parser.add_argument('--chat-env-file', type=Path)
    parser.add_argument('--recover',action='store_true')
    args=parser.parse_args()
    args.backup_dir=args.backup_dir.resolve()
    if args.recover:return restore(args.backup_dir)
    if not args.image or not args.domain:parser.error('--image and --domain are required')
    expected_auto_enabled=args.expected_auto_drafting=='enabled'
    os.umask(0o077)
    if args.product_source:
        if not args.product_sha256 or hashlib.sha256(args.product_source.read_bytes()).hexdigest()!=args.product_sha256:
            raise RuntimeError('Private product source digest mismatch')
    old=inspect(args.container)
    if not old['State']['Running']:raise RuntimeError('Existing service is not running')
    mounts=old['Mounts']
    data_mount=next((m for m in mounts if m['Destination']=='/app/.data' and m.get('RW')),None)
    if not data_mount or data_mount['Type'] not in ('volume','bind'):raise RuntimeError('Persistent data mount is required')
    root=Path(data_mount['Source'])
    if shutil.disk_usage(root).free<8*1024**3:raise RuntimeError('Less than 8 GiB free before backup/build')
    if root.resolve() in (args.backup_dir,*args.backup_dir.parents):raise RuntimeError('Backup must be outside the live volume')
    env=dict(x.split('=',1) for x in old['Config']['Env'] if '=' in x)
    if args.mail_priority_wait_cap_4 is not None:
        env['MAIL_PRIORITY_WAIT_CAP_4'] = args.mail_priority_wait_cap_4
    if not env.get('CRON_SHARED_SECRET'):raise RuntimeError('Existing private API credential is missing')
    chat_container = discover_chat_container(args.chat_container)
    chat_env = _chat_env_from_sources(chat_container, args.chat_env_file)
    chat_deploy_enabled = resolve_online_chat_flags(env, chat_env)
    chat_context = None
    if chat_deploy_enabled:
        chat_context = preflight_chat_deployment(old, root, env, chat_env, chat_container)
    if args.allow_no_paddle and (env.get('PADDLE_LOCAL_PYTHON') or env.get('PADDLE_LOCAL_MODELS')):
        raise RuntimeError('Refusing --allow-no-paddle while existing service has PaddleOCR configured')
    paddle_env, paddle_mounts = paddle_gate_config(env, mounts)
    ops_container_path = _normalized_container_path(env.get('OPERATIONS_DB_PATH', '').strip() or '/app/.data/operations.db')
    ops_triplet = resolve_db_triplet(ops_container_path, mounts)
    verify_colocated_sqlite_triplet(ops_triplet)
    host_ops_db = ops_triplet[0][0]
    if not host_ops_db.parent.is_dir() or host_ops_db.is_symlink():
        raise RuntimeError('OPERATIONS_DB_PATH requires an existing parent directory and a non-symlink target')
    db_targets = list(ops_triplet)
    active_roots = [root]
    if args.product_source:
        kb_targets = resolve_db_triplet(ops_container_path.with_name('product-knowledge.db'), mounts)
        db_targets.extend(kb_targets)
        host_product_files, product_files_mount_root = resolve_container_path(
            str(ops_container_path.with_name('product-files')), mounts)
        active_roots.append(product_files_mount_root)
    if args.repair_customer_records:
        features_targets = resolve_db_triplet(ops_container_path.with_name('workbench-features.db'), mounts)
        db_targets.extend(features_targets)

    def verify_targets():
        for target, mount_root in db_targets:
            verify_within_mount(target, mount_root, allow_file=target == mount_root and mount_root.is_file())
        if args.product_source:
            verify_within_mount(host_product_files, product_files_mount_root)

    verify_targets()
    active_roots.extend(mount_root for _, mount_root in db_targets)
    protected_roots = list(dict.fromkeys(r.resolve() for r in active_roots))
    writers(protected_roots, old['Id'])
    verify_idle(protected_roots, extra_dbs=(host_ops_db,))
    if host_ops_db.exists():
        with closing(sqlite3.connect(host_ops_db.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
            db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone()
    candidate_id = verify_recognition(args.image, args.version, paddle_env=paddle_env,
                                      paddle_mounts=paddle_mounts, allow_no_paddle=args.allow_no_paddle)
    verify_draft_runtime(candidate_id)
    writers(protected_roots, old['Id'])
    verify_idle(protected_roots, extra_dbs=(host_ops_db,))
    # Preserve existing sync, archive, and OCR settings verbatim.
    backup=args.backup_dir;backup.mkdir(parents=True,exist_ok=False);backup.chmod(0o700)
    required=sum(p.stat().st_size for p in root.rglob('*') if p.is_file() and not p.is_symlink() and p.relative_to(root).parts[0]!='mail-files')
    if shutil.disk_usage(backup).free < required*1.05+2*1024**3:raise RuntimeError('Insufficient protected backup space')
    (backup/'old-container.json').write_text(json.dumps(old))
    env_file=backup/'runtime.env'
    if any('\n' in k+v or '\r' in k+v for k,v in env.items()):raise RuntimeError('Unsupported multiline environment value')
    env_file.write_text(''.join(k+'='+v+'\n' for k,v in env.items()))
    env_file.chmod(0o600)
    old_name=args.container+'-before-'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())
    original_version=probe('healthz')['version']
    if not business_ready(original_version):raise RuntimeError('Original service is not ready')
    state=dict(original_version=original_version,name=args.container,original=old['Id'],previous=old_name,root=str(root),policy=policy(old),
               roots=[str(r) for r in protected_roots], ops_db=str(host_ops_db),
               ops_triplet=[str(p) for p, _ in ops_triplet],
               release=uuid.uuid4().hex,last=json.loads(CURRENT.read_text()) if CURRENT.exists() else None)
    state['chat_deploy_enabled'] = bool(chat_deploy_enabled)
    if chat_context:
        state.update({
            'chat_internal_network': chat_context['internal_network'],
            'chat_agent_original_ip': chat_context['agent_original_ip'],
            'chat_agent_candidate_ip': chat_context['agent_candidate_ip'],
            'chat_agent_alias': chat_context['agent_alias'],
            'chat_container': chat_context['chat_container_name'],
            'chat_container_id': chat_context['chat_container_id'],
        })
    def phase(value):atomic_json(backup/'upgrade.json',{**state,'phase':value})
    phase('prepared')
    try:
        verify_targets()
        print('Stopping original service for a consistent private-data backup.',flush=True)
        docker('stop','--time','90',old['Id'],timeout=110)
        writers(protected_roots)
        verify_idle(protected_roots, extra_dbs=(host_ops_db,))
        phase('stopped')
        signature=account_signature(root)
        archive=backup/'private-data.tar.gz'
        subprocess.run(['tar','-czf',str(archive),'--exclude=./mail-files','-C',str(root),'.'],check=True,timeout=900)
        if not archive.exists() or archive.stat().st_size==0:raise RuntimeError('Private data backup failed')
        subprocess.run(['tar','-tzf',str(archive)],stdout=subprocess.DEVNULL,check=True,timeout=900)
        phase('backed_up')
        writers(protected_roots)
        if args.product_source:
            # Use the final image parser with the existing private volume;
            # neither a local database nor the original XLSX enters the image.
            program="""import json,hashlib
from pathlib import Path
from app.main import get_operations,get_settings
auto=get_operations().auto_scan(get_settings().support_email)
if bool(auto.get('enabled'))!=expected_auto_enabled:raise RuntimeError('Automatic drafting differs from the operator-confirmed setting')
from app.product_knowledge import store,ENGINE,parse_workbook
raw=Path('/private-source.xlsx').read_bytes()
if hashlib.sha256(raw).hexdigest() != expected_product_sha256:
 raise RuntimeError('Private product source digest changed before import')
parsed=parse_workbook(raw)
kb=store();source=kb.import_source(raw,'Ikarao产品规格参数.xlsx','deployment-admin')
if source['metadata']['engine']!=ENGINE:raise RuntimeError('Existing product source uses an older parser; manual migration required')
with kb.db() as db:
 rows=list(db.execute('SELECT * FROM kb_facts WHERE source_id=?',(source['id'],)))
 if len(rows)!=len(parsed['facts']):raise RuntimeError('Stored product facts do not match final parser')
 if any(r['status']!='review' for r in rows if r['location']=='Spec!C34'):raise RuntimeError('Untrusted C34 is not quarantined')
if not source['active']:source=kb.activate(source['id'],source['revision'],True,'deployment-admin')
print(json.dumps({'source_sha':hashlib.sha256(raw).hexdigest(),'engine':ENGINE,'facts':len(rows),'models':source['metadata']['model_count'],'images_unread':source['metadata']['image_count'],'active':source['active'],'auto_drafting_enabled':bool(auto.get('enabled'))}))
"""
            program = (f'expected_auto_enabled = {expected_auto_enabled!r}\n'
                       f'expected_product_sha256 = {args.product_sha256!r}\n' + program)
            snapshot_offline_targets(backup, kb_targets, resolved=True)
            snapshot_offline_directory(backup, host_product_files, product_files_mount_root)
            source_mount = f'type=bind,source={args.product_source.resolve()},target=/private-source.xlsx,readonly'
            check = run_release_helper(candidate_id, mounts, env_file, state['release'], 'product-import',
                                       program, timeout=90, extra_mounts=('--mount', source_mount))
            if check.returncode:
                (backup/'product-import-error.log').write_text(check.stdout+'\n'+check.stderr)
                raise RuntimeError('Private product import/setting verification failed; see private product-import-error.log')
            try:
                result_doc = json.loads(check.stdout)
            except (TypeError, json.JSONDecodeError) as exc:
                raise RuntimeError('Private product import returned an invalid verification receipt') from exc
            if not isinstance(result_doc, dict) or result_doc.get('source_sha') != args.product_sha256:
                raise RuntimeError('Private product import digest missing or mismatched')
            (backup/'product-import-verification.json').write_text(check.stdout)
            print('Private product import verified with final image parser.',flush=True)
        if args.repair_customer_records:
            repair="""import json,hashlib
from app.main import get_operations,get_settings
if bool(get_operations().auto_scan(get_settings().support_email).get('enabled'))!=expected_auto_enabled:raise RuntimeError('Automatic drafting differs from the operator-confirmed setting')
from app.customer_profiles import store,migrate_tick
s=store()
def snapshot():
 with s.db() as db:rows=list(db.execute('SELECT email,value FROM customers WHERE mailbox=?',(s.mailbox,)))
 manual=set()
 for row in rows:
  v=json.loads(row['value'])
  for key,val in v.get('fields',{}).items():
   if key in v.get('locked_fields',[]) or v.get('sources',{}).get(key,{}).get('method')=='manual':
    manual.add(hashlib.sha256(json.dumps([row['email'],'field',key,val],sort_keys=True).encode()).hexdigest())
  for r in v.get('purchases',[])+v.get('product_clues',[]):
   for key in ('product','serial_number','channel','order_number','phone','address'):
    if key in r.get('locked_fields',[]) or r.get('sources',{}).get(key,{}).get('method')=='manual':
     manual.add(hashlib.sha256(json.dumps([row['email'],r.get('id'),key,r.get(key,'')],sort_keys=True).encode()).hexdigest())
 return {r['email'] for r in rows},manual
before,manual_before=snapshot()
for _ in range(200):
 state=migrate_tick(500)
 if state.get('complete'):break
else:raise RuntimeError('Customer record repair did not complete')
after,manual_after=snapshot()
if before!=after or not manual_before.issubset(manual_after):raise RuntimeError('Customer/manual facts changed unexpectedly')
print(json.dumps({'complete':True,'customers_preserved':len(after),'manual_facts_preserved':len(manual_before),'scanned':state.get('scanned'),'updated':state.get('updated'),'gmail_calls':0}))
"""
            repair='expected_auto_enabled='+repr(expected_auto_enabled)+'\n'+repair
            snapshot_offline_targets(backup, features_targets, resolved=True)
            check = run_release_helper(candidate_id, mounts, env_file, state['release'], 'customer-repair',
                                       repair, timeout=180)
            if check.returncode:
                (backup/'customer-migration-error.log').write_text(check.stdout+'\n'+check.stderr)
                raise RuntimeError('Customer record repair failed; see private customer-migration-error.log')
            (backup/'customer-migration-verification.json').write_text(check.stdout)
            print('Existing customer records repaired offline; customers and manual facts preserved.',flush=True)
        writers(protected_roots)
        docker('rename',old['Id'],old_name)
        phase('renamed')
        docker('update','--restart=no',old_name)
        # The old writer is stopped and no other container shares the volume.
        # Recover only abandoned running jobs before starting the new worker.
        recovery="""from app.config import Settings
from app.operations import OperationsStore
ops = OperationsStore('sqlite', Settings.from_env().operations_db_path)
count=0
for row in ops.jobs():
 if row['status']=='running':
  count+=bool(ops.abandon(row['id'],row['owner']))
  ops.release('mailbox-work',row['owner'])
print('Recovered interrupted jobs:',count)
ops.close()
"""
        writers(protected_roots)
        snapshot_offline_targets(backup, ops_triplet, resolved=True)
        result = run_release_helper(candidate_id, mounts, env_file, state['release'], 'queue-recovery',
                                    recovery, timeout=60)
        if result.returncode:raise RuntimeError('Queue recovery failed; original data backup retained')
        print(result.stdout.strip(),flush=True)
        network=old['HostConfig']['NetworkMode']
        port_bindings=old['HostConfig'].get('PortBindings') or {}

        def base_create_command(name, extra_label=None, port_args=()):
            command=['create','--name',name,'--env-file',str(env_file),'--restart',policy(old),'--label',LABEL+'='+state['release']]
            if extra_label:
                command+=['--label',extra_label]
            command+=['--log-opt','max-size=10m','--log-opt','max-file=3']
            if network not in ('default','bridge'):
                command+=['--network',network]
            command.extend(mount_args(mounts))
            command.extend(port_args)
            command+=[args.image,*old['Config']['Cmd']]
            return command

        def production_port_args():
            args_list=[]
            for port,bindings in port_bindings.items():
                for b in bindings or []:
                    ip=b.get('HostIp') or '0.0.0.0'
                    if ':' in ip:ip='['+ip+']'
                    args_list+=['-p',ip+':'+b['HostPort']+':'+port]
            return args_list

        def temporary_port_args():
            args_list=[]
            probe_port=8081
            chosen=False
            for port,bindings in port_bindings.items():
                for b in bindings or []:
                    with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as sock:
                        sock.bind(('127.0.0.1',0))
                        temp_port=sock.getsockname()[1]
                    args_list+=['-p',f'127.0.0.1:{temp_port}:{port}']
                    if str(b.get('HostPort') or '')=='8081':
                        probe_port=temp_port
                        chosen=True
            if not chosen and args_list:
                # If no explicit 8081 binding existed, use the first temp port.
                probe_port=int(args_list[1].split(':')[-2])
            return args_list,probe_port

        def start_candidate(name, port_args, *, stage):
            global PROBE_PORT
            writers(protected_roots)
            command=base_create_command(
                name,
                extra_label='ikarao.upgrade.role=candidate' if stage else None,
                port_args=port_args,
            )
            new_id=docker(*command).stdout.strip()
            state['candidate_container']=name
            state['candidate_id']=new_id
            phase('created')
            if inspect(new_id)['Image']!=candidate_id:
                raise RuntimeError('Candidate image changed after recognition verification')
            if chat_context:
                candidate_alias = (
                    AGENT_CANDIDATE_ALIAS
                    if stage
                    else (chat_context.get('agent_alias') or AGENT_ALIAS)
                )
                ensure_agent_internal_network(
                    new_id,
                    chat_context['agent_candidate_ip'],
                    started=False,
                    alias=candidate_alias,
                )
            writers(protected_roots)
            if not stage:
                state['offline_rollback_consumed'] = True
            phase('starting')
            docker('start',new_id)
            writers(protected_roots, new_id)
            phase('started')
            if chat_context:
                candidate_alias = (
                    AGENT_CANDIDATE_ALIAS
                    if stage
                    else (chat_context.get('agent_alias') or AGENT_ALIAS)
                )
                verify_agent_internal_network_running(
                    new_id,
                    chat_context['agent_candidate_ip'],
                    alias=candidate_alias,
                )
            return new_id

        if chat_context:
            # Stage the candidate on temporary loopback ports first; production
            # host ports/name are only attached after readiness and probes pass.
            stage_name=f"{args.container}-candidate-{state['release'][:12]}"
            temp_args,staged_probe_port=temporary_port_args()
            staged_id=start_candidate(stage_name,temp_args,stage=True)
            old_probe_port=PROBE_PORT
            try:
                PROBE_PORT=staged_probe_port
                ready=False
                for _ in range(40):
                    try:
                        if args.version!='1.7.11' and business_ready(args.version):ready=True;break
                    except Exception:pass
                    time.sleep(1)
                if not ready:raise RuntimeError('Staged candidate did not become healthy')
                candidate_env=_container_env(inspect(staged_id))
                verify_internal_auth_probes(
                    staged_id,
                    chat_context['chat_container_id'],
                    chat_context['service_secret'],
                    agent_ip=chat_context['agent_candidate_ip'],
                    agent_url=f"http://{AGENT_CANDIDATE_ALIAS}:8080",
                    agent_env=candidate_env,
                    chat_env=chat_context['chat_env'],
                    agent_to_chat_expect_key='local_deploy_enabled',
                )
            finally:
                PROBE_PORT=old_probe_port
            docker('stop','--time','30',staged_id,timeout=40)
            docker('rm',staged_id)
            state['candidate_container']=None
            state['candidate_id']=None
            phase('created')
            new_id=start_candidate(
                args.container, production_port_args(), stage=False
            )
            writers(protected_roots, new_id)
            ready=False
            for _ in range(40):
                try:
                    if args.version!='1.7.11' and business_ready(args.version):ready=True;break
                except Exception:pass
                time.sleep(1)
            if not ready:raise RuntimeError('New version did not become healthy')
            trigger_chat_gate_refresh(
                new_id,
                chat_context['service_secret'],
                agent_env=_container_env(inspect(new_id)),
            )
            verify_internal_auth_probes(
                new_id,
                chat_context['chat_container_id'],
                chat_context['service_secret'],
                agent_ip=chat_context['agent_candidate_ip'],
                agent_url=(
                    f"http://{chat_context.get('agent_alias') or AGENT_ALIAS}:8080"
                ),
                agent_env=_container_env(inspect(new_id)),
                chat_env=chat_context['chat_env'],
                agent_to_chat_expect_key='deploy_enabled',
            )
        else:
            new_id=start_candidate(args.container, production_port_args(), stage=False)
            writers(protected_roots, new_id)
            ready=False
            for _ in range(40):
                try:
                    if args.version!='1.7.11' and business_ready(args.version):ready=True;break
                except Exception:pass
                time.sleep(1)
            if not ready:raise RuntimeError('New version did not become healthy')
        protected_https(args.domain,env['CRON_SHARED_SECRET'],expected_online_chat_enabled=bool(chat_deploy_enabled))
        if account_signature(root)!=signature:raise RuntimeError('Account rows changed during deployment')
        record={'version':args.version,'image':args.image,'image_id':candidate_id,'container':args.container,'previous_container':old_name,
                'backup':str(backup),'data_volume':data_mount.get('Name') or str(root),
                'public_url':'https://'+args.domain+'/workbench','verified_at':time.time(),
                'account_count':signature[1] if signature else 0,
                'online_chat_enabled':bool(chat_deploy_enabled)}
        writers(protected_roots, new_id)
        atomic_json(backup/'deployment-result.json',record)
        atomic_json(CURRENT,record)
        phase('verified')
        print('UPGRADE VERIFIED:',json.dumps({k:v for k,v in record.items() if k!='account_count'}),flush=True)
        print('Existing account rows preserved:',record['account_count'],flush=True)
    except BaseException:
        print('Upgrade validation failed; restoring the previous container with the same data volume.',flush=True)
        restore(backup)
        raise

if __name__=='__main__':main()
