#!/usr/bin/env python3
"""Package a reviewed ECS staging directory using portable tar, without macOS metadata."""
from __future__ import annotations

import argparse
from pathlib import Path, PurePosixPath
import tarfile


MEMBERS = ('source', 'Dockerfile', 'runtime.sha256', 'deploy-unified.py', '.dockerignore')


def macos_metadata(name):
    return any(part.startswith('._') or part in {'.DS_Store', '__MACOSX'}
               for part in PurePosixPath(name).parts)


def keep(member):
    if macos_metadata(member.name):
        return None
    if not (member.isfile() or member.isdir()):
        raise ValueError(f'Unsafe ECS staging member: {member.name}')
    return member


def build(stage, output):
    stage = Path(stage).resolve()
    output = Path(output).resolve()
    if not (stage/'source').is_dir() or not (stage/'Dockerfile').is_file():
        raise ValueError('Expected a reviewed source directory and its Dockerfile')
    if output == stage or stage in output.parents:
        raise ValueError('Write the archive outside the staging directory')
    with tarfile.open(output, 'w:gz', format=tarfile.PAX_FORMAT) as archive:
        for name in MEMBERS:
            path = stage/name
            if path.exists():
                archive.add(path, arcname=name, filter=keep)
    with tarfile.open(output, 'r:gz') as archive:
        if any(macos_metadata(member.name) for member in archive):
            raise ValueError('macOS metadata leaked into the ECS archive')
    return output


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    print(build(args.stage, args.output))
