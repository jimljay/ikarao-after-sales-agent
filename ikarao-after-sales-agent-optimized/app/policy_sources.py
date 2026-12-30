"""Select real Markdown policy sources, excluding macOS archive metadata."""
from pathlib import Path


def macos_metadata(name: str) -> bool:
    return name.startswith("._") or name in {".DS_Store", "__MACOSX"}


def policy_files(root: Path, pattern: str):
    return sorted(path for path in root.rglob(pattern)
                  if not any(macos_metadata(part) for part in path.relative_to(root).parts))


def read_policy(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise UnicodeDecodeError(exc.encoding, exc.object, exc.start, exc.end,
                                 f"{exc.reason} in policy file {path.name}") from None
