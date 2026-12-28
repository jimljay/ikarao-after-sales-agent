#!/usr/bin/env python3
"""Copy the approved runtime index and query code into the app build context."""
from pathlib import Path
import json
import shutil

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ('index/kb_index.json', 'scripts/query_kb.py')


def runtime_assets(root: Path):
    canonical = root.parent / 'knowledge-base'
    source = canonical if canonical.exists() else root / 'knowledge-base'
    files = {f'knowledge-base/{name}': source / name for name in ASSETS}
    for path in files.values():
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(source.resolve()):
            raise FileNotFoundError(f'Missing or unsafe knowledge base asset: {path}')
    index = json.loads(files['knowledge-base/index/kb_index.json'].read_text(encoding='utf-8'))
    excluded = {card['id'] for card in index['excluded_cards']}
    if not any(card['status'] == 'ready' and card['id'] not in excluded for card in index['cards']):
        raise ValueError('The structured knowledge base has no approved cards')
    return files


def stage(root: Path = ROOT):
    for relative, source in runtime_assets(root).items():
        target = root / relative
        if source.resolve() == target.resolve():
            continue
        if target.is_symlink() or not target.resolve().is_relative_to(root.resolve()):
            raise ValueError(f'Unsafe knowledge base destination: {target}')
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


if __name__ == '__main__':
    stage()
