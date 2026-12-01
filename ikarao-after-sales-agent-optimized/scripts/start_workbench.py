#!/usr/bin/env python3
"""Start/reopen a loopback-only workbench using portable configuration paths."""
from __future__ import annotations
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from dotenv import dotenv_values

APP = Path(__file__).resolve().parent.parent


def health(base: str):
    try:
        with urllib.request.urlopen(base+'/healthz', timeout=2) as response:
            return json.load(response)
    except (OSError, ValueError):
        return None


def launch(config_dir: Path, port: int, python: Path):
    config_dir = config_dir.expanduser().resolve()
    python = python.expanduser().absolute()  # Keep the virtualenv executable path.
    if not python.is_file() or not (config_dir/'.env').is_file():
        raise RuntimeError('缺少 Python 环境或 .env，请先运行 bash workbench.command 完成初始化。')
    if not 1024 <= port <= 65535:
        raise ValueError('端口必须在 1024–65535 之间。')
    values = dotenv_values(config_dir/'.env')
    if (values.get('STATE_BACKEND') or 'sqlite') != 'sqlite':
        raise RuntimeError('此启动助手供本地 SQLite 工作台使用；云端工作台需先配置持久化档案存储。')
    data = config_dir/'.data'
    data.mkdir(parents=True, exist_ok=True)
    os.chmod(data, 0o700)
    base = f'http://127.0.0.1:{port}'
    current = health(base)
    expected_mailbox = (values.get('SUPPORT_EMAIL') or 'support@ikarao.com').lower()
    if current and (not current.get('workbench_enabled') or current.get('support_email', '').lower() != expected_mailbox):
        raise RuntimeError(f'{port} 端口由其他服务或邮箱占用，请停止旧服务或选择其他端口。')
    if not current:
        env = dict(os.environ)
        env.update(OPERATIONS_DB_PATH=str(data/f'operations-autoscan-{port}.db'),
                   SQLITE_DB_PATH=str(data/'processed_messages.db'),
                   MAILBOX_LEASE_DB_PATH=str(data/'operations.db'),
                   REVIEW_DB_PATH=str(data/'review-history.db'), HUMAN_SEND_ENABLED='true')
        log_path = data/f'workbench-{port}.log'
        fd = os.open(log_path, os.O_WRONLY|os.O_CREAT|os.O_APPEND, 0o600)
        with os.fdopen(fd,'a') as log:
            child = subprocess.Popen([str(python),'-B','-m','uvicorn','app.main:app','--host','127.0.0.1',
                                      '--port',str(port),'--env-file',str(config_dir/'.env')],
                                     cwd=APP,env=env,stdout=log,stderr=log,start_new_session=True)
        for _ in range(60):
            if child.poll() is not None:
                raise RuntimeError(f'启动失败，请查看 {log_path}。')
            if health(base):
                break
            time.sleep(.5)
        else:
            raise RuntimeError('服务尚未启动，请稍后重试。')
    secret = os.environ.get('CRON_SHARED_SECRET') or values.get('CRON_SHARED_SECRET','')
    request = urllib.request.Request(base+'/review/start-link',data=b'{}',method='POST',
        headers={'x-cron-secret':secret,'Content-Type':'application/json'})
    try:
        with urllib.request.urlopen(request,timeout=10) as response:
            link = base+json.load(response)['path']
    except urllib.error.URLError:
        raise RuntimeError('工作台连接失败，请检查访问密钥及服务日志。') from None
    entry = data/'workbench-entry.json'
    with os.fdopen(os.open(entry,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600),'w') as file:
        json.dump({'url':link,'created_at':time.time()},file)
    print('工作台已运行：'+base+'/workbench')
    if os.getenv('NO_OPEN_BROWSER')!='1':
        webbrowser.open(link)


def main(argv=None):
    parser = argparse.ArgumentParser(description='启动本机客服工作台，不依赖固定电脑路径。')
    parser.add_argument('--config-dir', type=Path, default=APP, help='包含 .env 的目录（默认项目目录）')
    parser.add_argument('--port', type=int, default=int(os.getenv('WORKBENCH_PORT', '8082')))
    parser.add_argument('--python', type=Path, default=Path(sys.executable))
    args = parser.parse_args(argv)
    launch(args.config_dir, args.port, args.python)


if __name__=='__main__':
    try:
        main()
    except (RuntimeError, ValueError) as exc:
        sys.exit(str(exc))
