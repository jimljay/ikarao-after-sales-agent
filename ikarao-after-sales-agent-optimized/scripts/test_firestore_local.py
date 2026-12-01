"""Start an isolated loopback emulator, run the suite, then stop that process.

Requires an existing Java 21 binary and official Firestore emulator JAR. This
script never downloads software, starts production services or reads .env.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--java", required=True, help="Path to Java 21 executable")
    parser.add_argument("--emulator-jar", required=True, help="Official Firestore emulator JAR")
    parser.add_argument("--only-firestore", action="store_true")
    args = parser.parse_args()
    java, jar = Path(args.java).resolve(), Path(args.emulator_jar).resolve()
    if not java.is_file() or not jar.is_file():
        parser.error("Java executable or emulator JAR is missing")
    root = Path(__file__).resolve().parent.parent
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    env = dict(os.environ)
    env["FIRESTORE_EMULATOR_HOST"] = f"127.0.0.1:{port}"
    env["GOOGLE_CLOUD_PROJECT"] = "demo-ikarao-local-validation"
    env.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
    with tempfile.TemporaryDirectory(prefix="ikarao-firestore-test-") as directory:
        log_path = Path(directory) / "emulator.log"
        with log_path.open("w+") as log:
            process = subprocess.Popen([
                str(java), "-XX:+IgnoreUnrecognizedVMOptions", "-XX:UseAVX=2", "-jar", str(jar),
                "--host", "127.0.0.1", "--port", str(port),
                "--project_id", "demo-ikarao-local-validation", "--single_project_mode", "false",
            ], cwd=directory, env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        log.flush()
                        print(log_path.read_text(), file=sys.stderr)
                        raise RuntimeError("Local Firestore emulator exited before readiness")
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                            break
                    except OSError:
                        time.sleep(0.2)
                else:
                    raise RuntimeError("Local Firestore emulator did not become ready")
                command = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"]
                if args.only_firestore:
                    command += ["-p", "test_firestore_emulator.py"]
                print(f"Running isolated tests against 127.0.0.1:{port}; no production database.", flush=True)
                return subprocess.run(command, cwd=root, env=env, timeout=300).returncode
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


if __name__ == "__main__":
    raise SystemExit(main())
