"""Application path utilities for handling bundled and development environments."""

import os
import sys
from pathlib import Path
from typing import Optional

# The library the server works on (metascan/core/libraries.py): its data
# folder holds the database, thumbnails, the FAISS index, taste and training
# state. Set by the server when it opens a library; None in other processes,
# where get_data_dir() reads the registry's active library.
_active_library_home: Optional[Path] = None


def is_bundled() -> bool:
    """Check if we're running in a PyInstaller bundle."""
    return getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")


def get_base_path() -> Path:
    """Get the base path of the application.

    Returns the bundled app path when frozen, otherwise the project root.
    """
    if is_bundled():
        # PyInstaller creates a temp folder and stores path in _MEIPASS
        return Path(getattr(sys, "_MEIPASS", ""))
    else:
        # Development mode - return project root (3 levels up from this file)
        return Path(__file__).parent.parent.parent


def get_global_data_dir() -> Path:
    """The data shared by every library: models, binaries, vocabularies,
    templates, prompt guides, caption lists, workflows and the YAML prompt
    files.

    In bundled mode: Uses user's home directory under .metascan/data
    In development mode: Uses project_root/data
    """
    if is_bundled():
        # Use user's home directory for persistent data
        data_dir = Path.home() / ".metascan" / "data"
    else:
        # Development mode - use project root
        data_dir = get_base_path() / "data"

    # Ensure directory exists
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_logs_dir() -> Path:
    """The server's and the workers' log folder (``logs/`` beside ``data/``)."""
    return get_global_data_dir().parent / "logs"


def get_metascan_home() -> Path:
    """The per-user Metascan folder that holds the libraries.

    ``METASCAN_HOME`` overrides it (the test suite sets it). Otherwise the
    platform's user application-data folder: ``%LOCALAPPDATA%\\Metascan`` on
    Windows, ``~/Library/Application Support/Metascan`` on macOS and
    ``$XDG_DATA_HOME/Metascan`` (``~/.local/share/Metascan``) elsewhere."""
    override = os.environ.get("METASCAN_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        root = Path(base) if base else Path.home() / "AppData" / "Local"
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        base = os.environ.get("XDG_DATA_HOME", "").strip()
        root = Path(base) if base else Path.home() / ".local" / "share"
    return root / "Metascan"


def get_libraries_dir() -> Path:
    """``<Metascan home>/libraries``: one folder per library, named after it."""
    return get_metascan_home() / "libraries"


def set_active_library_home(home: Optional[Path]) -> None:
    """The server opened (or, with None, closed) a library."""
    global _active_library_home
    _active_library_home = Path(home) if home is not None else None


def get_active_library_home() -> Optional[Path]:
    """The open library's folder, else the registry's active one, else None
    (no library made yet)."""
    if _active_library_home is not None:
        return _active_library_home
    from metascan.core.libraries import registry_active_home

    return registry_active_home(get_metascan_home())


def get_data_dir() -> Path:
    """The active library's data folder ($METASCAN_LIBRARY_HOME): the
    database, thumbnails, archive, FAISS index, taste and training state.

    Before any library exists (a first start before the migration, tools run
    without a server) it is the global data folder, where everything lived
    before libraries."""
    home = get_active_library_home()
    data_dir = home if home is not None else get_global_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_library_config_path() -> Optional[Path]:
    """The active library's config.json, or None before any library exists."""
    home = get_active_library_home()
    return home / "config.json" if home is not None else None


def get_nltk_data_dir() -> Path:
    """The one NLTK data folder: setup, the Models tab and the tokenizer."""
    return Path.home() / ".metascan" / "nltk_data"


def get_config_path() -> Path:
    """Get the path to the global config file (every library's defaults;
    a library's own config.json overrides it: backend.config).

    In bundled mode: First checks user's config, then falls back to bundled
    In development mode: Uses project_root/config.json, creating from config_example.json if needed
    """
    if is_bundled():
        # Check for user config first
        user_config = Path.home() / ".metascan" / "config.json"
        if user_config.exists():
            return user_config

        # Fall back to bundled config (distribution version)
        bundled_config = get_base_path() / "config_dist.json"
        if bundled_config.exists():
            # Copy bundled config to user directory on first run
            user_config.parent.mkdir(parents=True, exist_ok=True)
            import shutil

            shutil.copy2(bundled_config, user_config)
            return user_config

        return bundled_config
    else:
        # Development mode
        config_path = get_base_path() / "config.json"

        # If config.json doesn't exist but config_example.json does, copy it
        if not config_path.exists():
            example_config = get_base_path() / "config_example.json"
            if example_config.exists():
                import shutil

                shutil.copy2(example_config, config_path)
                print("Created config.json from config_example.json")

        return config_path


def get_icon_path() -> Path:
    """Get the path to the application icon."""
    return get_base_path() / "icon.png"


def get_thumbnail_cache_dir() -> Path:
    """Get the thumbnail cache directory.

    Uses the data directory to keep thumbnails alongside the database,
    which simplifies cross-platform compatibility (Windows/WSL).
    """
    cache_dir = get_data_dir() / "thumbnails"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir
