#!/usr/bin/env python3
"""Package the repository tree, never credentials, accounts or mailbox state."""
from __future__ import annotations
import argparse
import hashlib
import os
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[2]
BLOCKED = {'.git', '.data', '.data-chat', '.qa', '__pycache__', '.pytest_cache', 'node_modules', 'venv'}
PRIVATE_DOCUMENTS = {'emotion_factor_calibration_audit_v2.md', 'emotion_factor_supplement_v2.csv', 'emotion_factor_analysis_1000_v3.md',
                     'emotion_factor_dataset_1000_v3.csv', 'emotion_factor_solutions_scoring_1000_v3.csv'}
SUFFIXES = {'.py', '.md', '.json', '.txt', '.sh', '.command', '.html', '.css', '.js', '.cjs', '.csv', '.yml', '.yaml', '.swift', '.service', '.timer', '.liquid'}
NAMED = {'Dockerfile', 'Dockerfile.chat', 'Caddyfile', 'requirements-chat.txt', '.gitignore', '.dockerignore', '.gcloudignore', '.env.example'}


def included(path: Path):
    name = path.name
    if path.is_symlink() or not path.is_file():
        return False
    if path.relative_to(ROOT).parts[:2] == ("knowledge-base", "00-inbox"):
        return False
    if any(part in BLOCKED or part.startswith(('.venv', '._')) or part in {'.DS_Store', '__MACOSX'} for part in path.parts):
        return False
    if name.startswith('.env') and name != '.env.example':
        return False
    if name.endswith('.env'):
        return False
    if name.lower().startswith(('client_secret', 'token', 'credentials', 'service-account', 'service_account')):
        return False
    if name in {'.DS_Store', 'last_eval_report.json'} | PRIVATE_DOCUMENTS:
        return False
    return name in NAMED or path.suffix in SUFFIXES


def build(output: Path):
    manifest = []
    prefix = 'GitHub更新文件-v1.8.0/'
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for directory, dirs, files in os.walk(ROOT):
            dirs[:] = sorted(d for d in dirs if d not in BLOCKED and not d.startswith(('.venv', '._')) and d not in {'.DS_Store', '__MACOSX'}
                             and not (Path(directory)/d).is_symlink())
            if Path(directory).relative_to(ROOT).as_posix() == 'ikarao-after-sales-agent-optimized':
                dirs[:] = [d for d in dirs if d != 'knowledge-base']
            for name in sorted(files):
                path = Path(directory)/name
                if not included(path):
                    continue
                relative = path.relative_to(ROOT).as_posix()
                archive.write(path, prefix+relative)
                manifest.append(hashlib.sha256(path.read_bytes()).hexdigest()+'  '+relative)
        archive.writestr(prefix+'MANIFEST.sha256', '\n'.join(manifest)+'\n')
    with zipfile.ZipFile(output) as archive:
        if archive.testzip() is not None:
            raise RuntimeError('ZIP integrity check failed')
    checksum = hashlib.sha256(output.read_bytes()).hexdigest()
    output.with_suffix('.zip.sha256').write_text(checksum+'  '+output.name+'\n')
    print(f'{len(manifest)} source files; {output.stat().st_size} bytes; {output}')
    return output


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=ROOT.parent/'ikarao-github-update-v1.8.0.zip')
    build(parser.parse_args().output)
