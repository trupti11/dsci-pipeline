"""Content hashing + unified diff for change detection."""
from __future__ import annotations

import difflib
import hashlib
import re


def normalize_for_hash(text: str) -> str:
    t = text
    t = re.sub(r"Page\s+\d+\s+of\s+\d+", "", t, flags=re.IGNORECASE)
    t = re.sub(r"current as of [^\n]*", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s+", " ", t)
    return t.strip().lower()


def hash_content(text: str) -> str:
    return hashlib.sha256(normalize_for_hash(text).encode("utf-8")).hexdigest()


def unified_diff(old_text: str, new_text: str, *, max_lines: int = 800) -> str:
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    lines = list(difflib.unified_diff(
        old_lines, new_lines,
        fromfile="previous_version", tofile="new_version",
        lineterm="", n=3,
    ))
    if len(lines) > max_lines:
        lines = lines[:max_lines] + [f"... ({len(lines) - max_lines} more diff lines truncated)"]
    return "\n".join(lines)
