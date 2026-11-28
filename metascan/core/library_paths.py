"""Paths relative to the library root.

The library is one folder, ``library_root`` in config.json (see
``backend.config.get_library_root``). The T2I and I2V output roots
(``t2i.output_root`` / ``i2v.output_root``) are written relative to it, so
generated files always land inside the library. Pure (no I/O).

A value saved before this rule may still be absolute: it keeps working as
it is (``resolve_under_library``), and the Configuration panel offers its
relative form when it lies inside the library (``relative_to_library``).
"""

from __future__ import annotations

import ntpath
import os
import re
from pathlib import Path
from typing import Any, Optional

from metascan.utils.path_utils import to_native_path

_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def is_absolute_text(text: str) -> bool:
    """True for a path written absolutely on any OS: ``/x``, ``\\x``,
    ``C:...`` or a UNC ``\\\\server\\share``. A relative value must be none."""
    text = text.strip()
    return (
        text.startswith(("/", "\\"))
        or bool(_DRIVE_RE.match(text))
        or ntpath.isabs(text)
    )


def normalize_relative(text: str) -> str:
    """``text`` with forward slashes, no ``.`` or empty parts and no
    leading / trailing separators: ``t2i\\\\out/`` -> ``t2i/out``."""
    parts = [p for p in text.strip().replace("\\", "/").split("/")]
    return "/".join(p for p in parts if p not in ("", "."))


def relative_path_error(text: Any) -> Optional[str]:
    """Why ``text`` is not a usable library-relative folder, or None.
    Blank is fine (it means the default location)."""
    if not isinstance(text, str):
        return "must be text"
    if not text.strip():
        return None
    if is_absolute_text(text):
        return "must be a folder inside the library root, written relative to it"
    parts = normalize_relative(text).split("/")
    if any(p == ".." for p in parts):
        return "must not leave the library root ('..')"
    if not normalize_relative(text):
        return "must be a folder below the library root, not the root itself"
    return None


def output_root_problem(root: Any, library_root: Any) -> Optional[str]:
    """Why ``root`` can't be saved as an output root below the library, as a
    sentence for the Configuration panel, or None. Blank is fine."""
    problem = relative_path_error(root)
    if problem:
        return f"The output folder {problem}."
    if str(root).strip() and not str(library_root or "").strip():
        return "Set the library folder first (Configuration, Directories)."
    return None


def resolve_under_library(configured: Any, library_root: Any) -> Optional[Path]:
    """The folder a configured output root names, or None when it is blank.

    A relative value is joined to ``library_root``; with no library root it
    is returned as written (relative to the working directory, the old
    behaviour). An absolute value (saved before the rule) is used as is."""
    text = str(configured or "").strip()
    if not text:
        return None
    if is_absolute_text(text):
        return Path(to_native_path(text))
    root = str(library_root or "").strip()
    rel = normalize_relative(text)
    if not root:
        return Path(to_native_path(rel))
    return Path(to_native_path(root)).joinpath(*rel.split("/"))


def _key(path: str) -> str:
    return os.path.normcase(os.path.abspath(to_native_path(path)))


def is_within(path: Any, library_root: Any) -> bool:
    """True when ``path`` is ``library_root`` or lies below it."""
    root = str(library_root or "").strip()
    if not root or not str(path or "").strip():
        return False
    p, r = _key(str(path)), _key(root)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def relative_to_library(path: Any, library_root: Any) -> Optional[str]:
    """``path`` written relative to ``library_root`` (forward slashes), or
    None when it is not strictly below it. A relative ``path`` is returned
    normalised; the root itself is None (an output root must be below)."""
    text = str(path or "").strip()
    if not text:
        return None
    if not is_absolute_text(text):
        if relative_path_error(text) is not None:
            return None
        return normalize_relative(text) or None
    root = str(library_root or "").strip()
    if not root or not is_within(text, root):
        return None
    p = os.path.abspath(to_native_path(text))
    r = os.path.abspath(to_native_path(root))
    rel = normalize_relative(os.path.relpath(p, r))
    return rel or None
