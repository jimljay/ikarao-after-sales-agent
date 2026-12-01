#!/usr/bin/env python3
"""Portable launcher; this script can be invoked by macOS system Python 3.9."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent


def find_python():
    candidates = [sys.executable]
    for name in ("python3.12", "python3.13", "python3"):
        path = shutil.which(name)
        if path:
            candidates.append(path)
    for directory in (Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        candidates.extend(str(directory / f"python3.{minor}") for minor in (12, 13))
    # Optional existing desktop runtime; no dependency on Codex for normal installs.
    candidates.append(str(Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/python/bin/python3"))
    for executable in dict.fromkeys(candidates):
        try:
            check = subprocess.run([executable, "-c", "import sys; raise SystemExit(0 if (3,12) <= sys.version_info[:2] <= (3,13) else 1)"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            if check.returncode == 0:
                return executable
        except (OSError, subprocess.TimeoutExpired):
            continue
    raise RuntimeError("此启动包需要 Python 3.12 或3.13，推荐3.12。请安装后重新运行。")


def main():
    python = find_python()
    if "--check" in sys.argv:
        print("可用 Python：" + python)
        return
    os.chdir(ROOT)
    env_dir = ROOT / ".venv"
    env_python = env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not env_python.exists():
        subprocess.check_call([python, "-m", "venv", str(env_dir)])
    compatible = subprocess.run([str(env_python), "-c", "import sys; raise SystemExit(0 if (3,12) <= sys.version_info[:2] <= (3,13) else 1)"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if compatible.returncode:
        raise RuntimeError("现有 .venv 的 Python 版本不兼容，请将该目录改名保留后重新运行启动脚本。")
    # Pin the tested dependency set; re-install only when requirements change.
    files = [ROOT / "requirements.txt", ROOT / "constraints-tested.txt"]
    digest = hashlib.sha256(b"".join(path.read_bytes() for path in files)).hexdigest()
    marker = env_dir / ".ikarao-dependencies"
    if not marker.exists() or marker.read_text() != digest:
        subprocess.check_call([str(env_python), "-m", "pip", "install", "--only-binary=:all:",
                               "-r", str(files[0]), "-c", str(files[1])])
        subprocess.check_call([str(env_python), "-m", "pip", "check"])
        marker.write_text(digest)
    subprocess.check_call([str(env_python), str(ROOT / "scripts/init_local.py")])
    if "--workbench" in sys.argv:
        os.execv(str(env_python), [str(env_python), "-B", str(ROOT / "scripts/start_workbench.py"),
                                  "--config-dir", str(ROOT)])
        return
    port = int(os.environ.get("PORT", "8081"))
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            raise RuntimeError(f"端口 {port} 已被占用，请关闭旧服务，或设置 PORT 使用其他端口。")
    print(f"\n打开 http://127.0.0.1:{port}/docs\n按 Control+C 停止。修改 .env 后请重启。\n", flush=True)
    os.execv(str(env_python), [str(env_python), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--env-file", ".env"])


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        raise SystemExit(1)
