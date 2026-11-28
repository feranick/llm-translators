"""io_util.py — atomic text and JSON file helpers shared across llm-translators."""
from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Any


def write_atomic(path: Path | str, text: str) -> None:
    """Writes a file whole or not at all (sibling temp file + os.replace)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(text)
    os.replace(tmp, p)


def read_json(path: Path | str, default: Any = None) -> Any:
    """Reads and parses a JSON file; returns `default` when missing, unreadable, or malformed."""
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def write_json(path: Path | str, data: Any, *, indent: int | None = None, trailing_newline: bool = False) -> None:
    """Serializes `data` as JSON and writes it atomically."""
    text = json.dumps(data, indent=indent) + ("\n" if trailing_newline else "")
    write_atomic(path, text)
