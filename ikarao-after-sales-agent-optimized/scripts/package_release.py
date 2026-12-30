#!/usr/bin/env python3
"""Build a clean, source-only ZIP; exclude local credentials and runtime state."""
from __future__ import annotations

import hashlib
from pathlib import Path
import zipfile

if __package__:
    from .stage_structured_kb import runtime_assets
else:
    from stage_structured_kb import runtime_assets

ROOT = Path(__file__).resolve().parent.parent
BLOCKED_DIRS = {".git", ".data", ".data-chat", ".qa", "__pycache__", ".pytest_cache", "node_modules"}
PRIVATE_DOCUMENTS = {'emotion_factor_calibration_audit_v2.md', 'emotion_factor_supplement_v2.csv', 'emotion_factor_analysis_1000_v3.md',
                     'emotion_factor_dataset_1000_v3.csv', 'emotion_factor_solutions_scoring_1000_v3.csv'}


def included(path: Path) -> bool:
    relative = path.relative_to(ROOT)
    if relative.parts[0] == "knowledge-base":
        return False
    if path.is_symlink() or not path.is_file():
        return False
    if any(part in BLOCKED_DIRS or part.startswith((".venv", "._")) or part in {".DS_Store", "__MACOSX"} for part in relative.parts):
        return False
    name = path.name
    if name in PRIVATE_DOCUMENTS or name.lower().startswith(('credentials', 'service-account', 'service_account')):
        return False
    if name.lower().startswith(("client_secret", "token")) or name in (".env", ".DS_Store", "last_eval_report.json"):
        return False
    if name.startswith(".env") and name != ".env.example":
        return False
    if name.endswith(".env"):
        return False
    if name == ".env.example":
        return True
    if name in ("Dockerfile", ".gitignore", ".dockerignore", ".gcloudignore"):
        return True
    if relative.as_posix() in (
        "deploy/Caddyfile",
        "deploy/Dockerfile.chat",
        "requirements-chat.txt",
        "scripts/chat_db_backup.py",
        "scripts/start_chat_container.py",
    ):
        return True
    if relative.parts[:1] == ("deploy",) and path.suffix in {".yml", ".yaml"}:
        return True
    return path.suffix in {".py", ".md", ".json", ".txt", ".sh", ".command", ".html", ".css", ".js", ".cjs", ".csv", ".yml", ".yaml", ".swift", ".service", ".timer", ".liquid"}


def build(output: Path | None = None) -> Path:
    output = output or ROOT.parent / "ikarao-after-sales-agent-v1.8.0-optimized.zip"
    files = {path.relative_to(ROOT).as_posix(): path for path in ROOT.rglob("*") if included(path)}
    files.update(runtime_assets(ROOT))
    manifest = []
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for relative, path in sorted(files.items()):
            archive.write(path, ROOT.name + "/" + relative)
            manifest.append(hashlib.sha256(path.read_bytes()).hexdigest() + "  " + relative)
        archive.writestr(ROOT.name + "/MANIFEST.sha256", "\n".join(manifest) + "\n")
    with zipfile.ZipFile(output) as archive:
        if archive.testzip() is not None:
            raise RuntimeError("ZIP integrity check failed")
    checksum = hashlib.sha256(output.read_bytes()).hexdigest()
    output.with_suffix(".zip.sha256").write_text(checksum + "  " + output.name + "\n")
    print(f"{output}\n{len(files)} source files; {output.stat().st_size} bytes")
    return output


if __name__ == "__main__":
    build()
