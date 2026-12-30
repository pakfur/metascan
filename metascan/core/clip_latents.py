"""The saved latents of storyboard takes, which a later clip continues from.

They live in the open library's ``clip_latents`` folder, about 8 MB each, and
``panel_videos.latent_path`` holds the file's name. Takes disappear in many
ways (deleted, recomposed, a cascade from a scene or from the media row), so
instead of every path removing files, ``sweep_clip_latents`` removes whatever
no take names any more.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from metascan.utils.app_paths import get_data_dir

logger = logging.getLogger(__name__)

# A latent is on disk a moment before its take's row exists.
SWEEP_GRACE_S = 60.0


def clip_latents_dir() -> Path:
    return get_data_dir() / "clip_latents"


def latent_file(name: str) -> Path:
    return clip_latents_dir() / Path(name).name


def sweep_clip_latents(db: Any, grace_s: float = SWEEP_GRACE_S) -> int:
    """Delete the latents no take uses, except those younger than ``grace_s``.
    Returns how many went."""
    folder = clip_latents_dir()
    if not folder.is_dir():
        return 0
    # Listed first: a file that appears after this is not looked at.
    files = [f for f in folder.iterdir() if f.suffix in (".safetensors", ".part")]
    if not files:
        return 0
    used = db.clip_latent_names()
    now = time.time()
    removed = 0
    for f in files:
        try:
            if f.name in used or now - f.stat().st_mtime < grace_s:
                continue
            f.unlink()
            removed += 1
        except OSError as exc:
            logger.warning("Could not remove the clip latent %s: %s", f.name, exc)
    return removed
