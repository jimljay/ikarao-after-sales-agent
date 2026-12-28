"""Read the ready-only after-sales index without importing the KB as a package."""
from __future__ import annotations

import importlib.util
import json
import os
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from app.config import PROJECT_ROOT


_load_lock = threading.Lock()


def _paths() -> Tuple[Path, Path]:
    roots = (PROJECT_ROOT.parent / "knowledge-base", PROJECT_ROOT / "knowledge-base")
    override = os.environ.get("STRUCTURED_KB_INDEX_PATH")
    if override:
        index = Path(override).resolve()
        script = index.parent.parent / "scripts/query_kb.py"
        if not script.is_file():
            for root in roots:
                script = root / "scripts/query_kb.py"
                if script.is_file():
                    break
        return index, script
    root = roots[0] if (roots[0] / "index/kb_index.json").is_file() else roots[1]
    return root / "index/kb_index.json", root / "scripts/query_kb.py"


@lru_cache(maxsize=1)
def _load_script(path: Path):
    spec = importlib.util.spec_from_file_location("_ikarao_query_kb", path)
    if spec is None or spec.loader is None:
        raise ImportError(str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.search_kb


@lru_cache(maxsize=1)
def _load_index(path: str, mtime_ns: int, size: int):
    # mtime_ns and size invalidate the cached snapshot on index rebuilds.
    index = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(index["cards"], list) or not isinstance(index["excluded_cards"], list):
        raise ValueError("Invalid KB card lists")
    if not isinstance(index["content_digest"], str) or not isinstance(index["latest_updated_at"], (str, type(None))):
        raise ValueError("Invalid KB metadata")
    excluded = {card["id"] for card in index["excluded_cards"]}
    ready_count = sum(1 for card in index["cards"]
                      if card.get("status") == "ready" and card["id"] not in excluded)
    return index, excluded, ready_count


def _snapshot(index_path: Path, script_path: Path):
    # lru_cache alone allows concurrent misses to execute the same loader twice.
    with _load_lock:
        path = index_path.resolve()
        stat = path.stat()
        search = _load_script(script_path.resolve())
        return search, _load_index(str(path), stat.st_mtime_ns, stat.st_size)


def kb_status() -> Dict[str, Any]:
    path = ""
    try:
        index_path, script_path = _paths()
        path = str(index_path)
        _, (index, excluded, count) = _snapshot(index_path, script_path)
        return {"available": True, "index_path": path, "ready_count": count,
                "excluded_count": len(excluded), "content_digest": index["content_digest"],
                "latest_updated_at": index["latest_updated_at"] or ""}
    except Exception:
        return {"available": False, "index_path": path, "ready_count": 0,
                "excluded_count": 0, "content_digest": "", "latest_updated_at": ""}


def retrieve_kb(
    query: str, *, model: Optional[str] = None, channel: Optional[str] = None,
    region: Optional[str] = None, stage: Optional[str] = None, domain: Optional[str] = None,
    top_k: int = 3, max_snippet_chars: int = 420,
) -> Dict[str, Any]:
    try:
        search, (index, excluded, count) = _snapshot(*_paths())
        results = search(query, index=index, model=model, channel=channel, region=region,
                         stage=stage, domain=domain, top_k=top_k)
        matches = []
        for item in results:
            if item.get("status") != "ready" or item.get("id") in excluded:
                continue
            snippet = item["snippet"]
            if len(snippet) > max_snippet_chars:
                snippet = snippet[:max_snippet_chars - 1].rstrip() + "…" if max_snippet_chars > 0 else ""
            matches.append({**item, "snippet": snippet})
        return {"status": "found" if matches else "not_found",
                "index_digest": index["content_digest"], "ready_count": count, "matches": matches}
    except Exception:
        return {"status": "unavailable", "index_digest": "", "ready_count": 0, "matches": []}
