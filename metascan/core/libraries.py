"""Libraries: several media libraries, each with its own data folder.

Layout (``app_paths.get_metascan_home()``, the OS's user app-data folder):

    <home>/libraries.json             the registry: every library, the active one
    <home>/libraries/<Library Name>/  $METASCAN_LIBRARY_HOME, one per library
        config.json                   overrides the global config.json
        metascan.db                   the library's database
        thumbnails/ archive/ similarity/ taste/ training/ ...

What every library shares stays in the global data folder
(``app_paths.get_global_data_dir()``, ``./data`` in a checkout): models,
binaries, vocabularies, templates, prompt guides, caption lists, workflows,
``meta_prompt.yml`` and ``upscale_refine_prompts.yml``.

Configuration: a library's ``config.json`` starts as a copy of the global one
and overrides it key by key (``merge_configs``). The keys that say which
media a library holds (``LIBRARY_SCOPED_KEYS``, ``LIBRARY_SCOPED_NESTED``) are
read from the library's file only, never inherited from the global one.

Removing a library never removes media: its data folder is deleted, but a
top-level entry that holds media (``MEDIA_SUBDIRS`` with anything inside, or a
folder the library's config scans or writes generated output to) is kept.

The first start of a build with libraries finds no registry: it makes the
library "Default" and moves the library-scoped files of the global data
folder into it (``ensure_registry``). Media folders stay where they are and
the Default library's config points at them, since the database names their
files by absolute path.

Pure filesystem and JSON: no backend imports, no database."""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import shutil
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

REGISTRY_FILENAME = "libraries.json"
LIBRARIES_DIRNAME = "libraries"
LIBRARY_CONFIG_FILENAME = "config.json"
REGISTRY_VERSION = 1
DEFAULT_LIBRARY_NAME = "Default"
MAX_NAME_LENGTH = 64

# Read from a library's own config.json only: which folders it scans and
# watches, and where its upscale originals and candidates are kept.
LIBRARY_SCOPED_KEYS: Tuple[str, ...] = (
    "library_root",
    "directories",
    "watch_directories",
)
LIBRARY_SCOPED_NESTED: Tuple[Tuple[str, str], ...] = (
    ("upscale", "original_root"),
    ("upscale", "staging_root"),
)
# Not copied into a new library: each library writes its generated output
# into its own folder unless its config says otherwise.
NOT_COPIED_NESTED: Tuple[Tuple[str, str], ...] = (("comfy", "output_root"),)

# Entries of a library folder that hold media: kept when the library is
# removed, unless empty.
MEDIA_SUBDIRS: Tuple[str, ...] = ("_original", "upscale_candidates", "storyboards")

# What moves from the global data folder into the Default library on the
# first start (relative paths; globs allowed in the last part).
LEGACY_LIBRARY_ITEMS: Tuple[str, ...] = (
    "metascan.db",
    "metascan.db-wal",
    "metascan.db-shm",
    "metascan.db-journal",
    "metascan.db.pre-v6-*.bak",
    "background_state.json",
    "taste_snapshot_before_full_clean.json",
    "taste_snapshot_before_full_clean.json.corrupt-*",
    "full_clean_incomplete",
    "thumbnails",
    "archive",
    "similarity",
    "training",
    "library_transfer",
    "logs",
    "taste/models",
    "taste/runs",
    "models/vlm/adapters",
)

_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.I)
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

_lock = threading.RLock()


class LibraryError(Exception):
    """A library operation the owner asked for that cannot be done.
    ``code`` is stable for the API (409 / 400 / 404 bodies)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class LibraryInfo:
    id: str
    name: str
    created_at: str

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "name": self.name, "created_at": self.created_at}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_name(raw: object) -> str:
    """The library name as stored, or LibraryError ``invalid_name``. A name is
    a folder name on every OS: no path characters, no trailing dot or space,
    no Windows device name, at most ``MAX_NAME_LENGTH`` characters."""
    if not isinstance(raw, str):
        raise LibraryError("invalid_name", "A library name is required.")
    name = raw.strip()
    if not name:
        raise LibraryError("invalid_name", "A library name is required.")
    if len(name) > MAX_NAME_LENGTH:
        raise LibraryError(
            "invalid_name",
            f"A library name is at most {MAX_NAME_LENGTH} characters.",
        )
    if _BAD_CHARS.search(name):
        raise LibraryError(
            "invalid_name",
            'A library name cannot contain < > : " / \\ | ? * or control '
            "characters.",
        )
    if name in (".", "..") or name.endswith("."):
        raise LibraryError("invalid_name", "A library name cannot end with a dot.")
    if _WINDOWS_RESERVED.match(name):
        raise LibraryError(
            "invalid_name", f"{name!r} is reserved by Windows; pick another name."
        )
    return name


# ---- configuration ---------------------------------------------------------


def merge_configs(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """``override`` on top of ``base``: nested dicts merge key by key, any
    other value (lists included) replaces. Neither input is changed."""
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_configs(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _drop_nested(config: Dict[str, Any], pairs: Iterable[Tuple[str, str]]) -> None:
    for section, key in pairs:
        value = config.get(section)
        if isinstance(value, dict):
            value.pop(key, None)


def strip_library_scoped(config: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of ``config`` without the library-scoped keys."""
    stripped = copy.deepcopy(config)
    for key in LIBRARY_SCOPED_KEYS:
        stripped.pop(key, None)
    _drop_nested(stripped, LIBRARY_SCOPED_NESTED)
    return stripped


def read_json_config(path: Optional[Path]) -> Dict[str, Any]:
    """A config file's object, {} when absent. A file that is not a JSON
    object raises (as the single config.json always did)."""
    if path is None or not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path} does not hold a JSON object")
    return data


def effective_config(
    global_config: Dict[str, Any], library_config: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """What a library runs with: its own config over the global one, the
    library-scoped keys from its own only. With no library (None) the global
    config as it is, so tools run before the first library keep working."""
    if library_config is None:
        return copy.deepcopy(global_config)
    return merge_configs(strip_library_scoped(global_config), library_config)


def load_effective_config() -> Dict[str, Any]:
    """The active library's configuration (``effective_config`` over the
    files ``app_paths`` names)."""
    from metascan.utils.app_paths import get_config_path, get_library_config_path

    library_path = get_library_config_path()
    library = read_json_config(library_path) if library_path is not None else None
    return effective_config(read_json_config(get_config_path()), library)


def new_library_config(global_config: Dict[str, Any]) -> Dict[str, Any]:
    """The config.json a new library starts with: a copy of the global one
    without the keys that are the library's own."""
    config = strip_library_scoped(global_config)
    _drop_nested(config, NOT_COPIED_NESTED)
    return config


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---- the registry -------------------------------------------------------------


def registry_active_home(home: Path) -> Optional[Path]:
    """The active library's folder per the registry under ``home``, or None
    (no registry, or it can't be read). Never raises, never writes."""
    try:
        registry = LibraryRegistry(home)
        active = registry.active()
        return registry.home_of(active) if active is not None else None
    except Exception:
        return None


class LibraryRegistry:
    """``<home>/libraries.json`` and the library folders beside it.

    Thread-safe within a process (one module lock); the server is the only
    writer."""

    def __init__(self, home: Path) -> None:
        self.home = Path(home)
        self.libraries_dir = self.home / LIBRARIES_DIRNAME
        self.registry_path = self.home / REGISTRY_FILENAME

    # -- reading

    def exists(self) -> bool:
        return self.registry_path.is_file()

    def _load(self) -> Dict[str, Any]:
        if not self.registry_path.is_file():
            return {"version": REGISTRY_VERSION, "active": None, "libraries": []}
        with open(self.registry_path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("libraries"), list):
            raise ValueError(f"{self.registry_path} is not a library registry")
        return data

    def _save(self, data: Dict[str, Any]) -> None:
        data["version"] = REGISTRY_VERSION
        write_json_atomic(self.registry_path, data)

    @staticmethod
    def _info(row: Dict[str, Any]) -> LibraryInfo:
        return LibraryInfo(
            id=str(row["id"]),
            name=str(row["name"]),
            created_at=str(row.get("created_at") or ""),
        )

    def list(self) -> List[LibraryInfo]:
        with _lock:
            return [
                self._info(r) for r in self._load()["libraries"] if isinstance(r, dict)
            ]

    def get(self, library_id: str) -> LibraryInfo:
        for info in self.list():
            if info.id == library_id:
                return info
        raise LibraryError("library_not_found", "No such library.")

    def active(self) -> Optional[LibraryInfo]:
        with _lock:
            data = self._load()
            rows = [self._info(r) for r in data["libraries"] if isinstance(r, dict)]
            for info in rows:
                if info.id == data.get("active"):
                    return info
            return rows[0] if rows else None

    def home_of(self, info: LibraryInfo) -> Path:
        return self.libraries_dir / info.name

    def config_path_of(self, info: LibraryInfo) -> Path:
        return self.home_of(info) / LIBRARY_CONFIG_FILENAME

    # -- changing

    def _check_unique(
        self, data: Dict[str, Any], name: str, except_id: Optional[str] = None
    ) -> None:
        for row in data["libraries"]:
            if (
                isinstance(row, dict)
                and row.get("id") != except_id
                and str(row.get("name", "")).casefold() == name.casefold()
            ):
                raise LibraryError(
                    "name_taken", f"A library named {row['name']!r} already exists."
                )

    def create(
        self,
        name: object,
        config: Dict[str, Any],
        *,
        make_active: bool = False,
    ) -> LibraryInfo:
        """A new, empty library whose config.json is ``config``."""
        with _lock:
            clean = validate_name(name)
            data = self._load()
            self._check_unique(data, clean)
            folder = self.libraries_dir / clean
            if folder.exists() and any(folder.iterdir()):
                raise LibraryError(
                    "folder_exists",
                    f"The folder {folder} already exists and is not empty; pick "
                    "another name or move that folder away.",
                )
            folder.mkdir(parents=True, exist_ok=True)
            write_json_atomic(folder / LIBRARY_CONFIG_FILENAME, config)
            info = LibraryInfo(id=uuid.uuid4().hex, name=clean, created_at=_now())
            data["libraries"].append(info.to_dict())
            if make_active or not data.get("active"):
                data["active"] = info.id
            self._save(data)
            logger.info("Library created: %s", clean)
            return info

    def rename(self, library_id: str, new_name: object) -> LibraryInfo:
        """Rename a library and its folder. The caller makes sure nothing has
        the library's files open (the server closes an active library
        first)."""
        with _lock:
            clean = validate_name(new_name)
            data = self._load()
            row = next(
                (
                    r
                    for r in data["libraries"]
                    if isinstance(r, dict) and r.get("id") == library_id
                ),
                None,
            )
            if row is None:
                raise LibraryError("library_not_found", "No such library.")
            if row["name"] == clean:
                return self._info(row)
            self._check_unique(data, clean, except_id=library_id)
            old = self.libraries_dir / str(row["name"])
            new = self.libraries_dir / clean
            same_folder = str(old).casefold() == str(new).casefold()
            if not same_folder and new.exists():
                raise LibraryError(
                    "folder_exists",
                    f"The folder {new} already exists; pick another name.",
                )
            if old.exists():
                try:
                    if same_folder:
                        # A case-only rename on a case-insensitive disk.
                        step = old.with_name(f".{clean}.renaming")
                        os.rename(old, step)
                        os.rename(step, new)
                    else:
                        os.rename(old, new)
                except OSError as exc:
                    raise LibraryError(
                        "rename_failed",
                        f"Could not rename the library folder ({type(exc).__name__}"
                        "): a file in it may be open in another program.",
                    ) from exc
            else:
                new.mkdir(parents=True, exist_ok=True)
            row["name"] = clean
            self._save(data)
            logger.info("Library renamed to %s", clean)
            return self._info(row)

    def set_active(self, library_id: str) -> LibraryInfo:
        with _lock:
            data = self._load()
            for row in data["libraries"]:
                if isinstance(row, dict) and row.get("id") == library_id:
                    data["active"] = library_id
                    self._save(data)
                    return self._info(row)
            raise LibraryError("library_not_found", "No such library.")

    def remove(self, library_id: str) -> List[str]:
        """Forget a library and delete its data folder, keeping every entry
        that holds media (``kept_entries``). Never the active library, never
        the last one. Returns the kept paths."""
        with _lock:
            data = self._load()
            rows = [r for r in data["libraries"] if isinstance(r, dict)]
            row = next((r for r in rows if r.get("id") == library_id), None)
            if row is None:
                raise LibraryError("library_not_found", "No such library.")
            active = self.active()
            if active is not None and active.id == library_id:
                raise LibraryError(
                    "library_active",
                    "This library is open; switch to another library first.",
                )
            if len(rows) <= 1:
                raise LibraryError(
                    "last_library", "The last library cannot be removed."
                )
            info = self._info(row)
            folder = self.home_of(info)
            kept = delete_library_folder(folder) if folder.exists() else []
            data["libraries"] = [r for r in rows if r.get("id") != library_id]
            self._save(data)
            logger.info(
                "Library removed: %s (%d media entr%s kept)",
                info.name,
                len(kept),
                "y" if len(kept) == 1 else "ies",
            )
            return kept

    # -- first start

    def ensure(self, global_data_dir: Path, global_config_path: Path) -> LibraryInfo:
        """The active library, making the registry on the first start: the
        library "Default", holding what the global data folder held for the
        one library there was (``migrate_legacy_data``)."""
        with _lock:
            if self.exists():
                active = self.active()
                if active is not None:
                    self.home_of(active).mkdir(parents=True, exist_ok=True)
                    return active
            global_config = read_json_config(global_config_path)
            folder = self.libraries_dir / DEFAULT_LIBRARY_NAME
            folder.mkdir(parents=True, exist_ok=True)
            config_path = folder / LIBRARY_CONFIG_FILENAME
            if not config_path.exists():
                write_json_atomic(
                    config_path, legacy_library_config(global_config, global_data_dir)
                )
            moved = migrate_legacy_data(global_data_dir, folder)
            data = self._load()
            info = LibraryInfo(
                id=uuid.uuid4().hex, name=DEFAULT_LIBRARY_NAME, created_at=_now()
            )
            data["libraries"] = [info.to_dict()]
            data["active"] = info.id
            self._save(data)
            logger.info(
                "Libraries set up: %s holds the existing library (%d item(s) moved)",
                folder,
                moved,
            )
            return info


# ---- the first start's migration ------------------------------------------


def legacy_library_config(
    global_config: Dict[str, Any], global_data_dir: Path
) -> Dict[str, Any]:
    """The Default library's config.json: a copy of the global one, scoped
    keys included (they were this library's), plus absolute paths for the
    media folders that stay in the global data folder -- the database names
    their files by absolute path, so they must not move."""
    config = copy.deepcopy(global_config)
    upscale = config.get("upscale")
    if not isinstance(upscale, dict):
        upscale = {}
    original = upscale.get("original_root")
    if not (isinstance(original, str) and original.strip()):
        upscale["original_root"] = str((global_data_dir / "_original").resolve())
    upscale.setdefault(
        "staging_root", str((global_data_dir / "upscale_candidates").resolve())
    )
    config["upscale"] = upscale
    comfy = config.get("comfy")
    if not isinstance(comfy, dict):
        comfy = {}
    root = comfy.get("output_root")
    if not (isinstance(root, str) and root.strip()):
        # The old default, relative to the server's working directory.
        comfy["output_root"] = os.path.abspath("data/storyboards")
    config["comfy"] = comfy
    return config


def _legacy_matches(global_data_dir: Path, item: str) -> List[Path]:
    parent_rel, _, leaf = item.rpartition("/")
    parent = global_data_dir / parent_rel if parent_rel else global_data_dir
    if any(ch in leaf for ch in "*?["):
        return sorted(parent.glob(leaf)) if parent.is_dir() else []
    path = parent / leaf
    return [path] if path.exists() else []


def migrate_legacy_data(global_data_dir: Path, library_home: Path) -> int:
    """Move ``LEGACY_LIBRARY_ITEMS`` from the global data folder into
    ``library_home``. Idempotent: an item already at its target stays where
    it is (a start killed midway re-runs this). Returns how many moved."""
    moved = 0
    for item in LEGACY_LIBRARY_ITEMS:
        for source in _legacy_matches(global_data_dir, item):
            rel = source.relative_to(global_data_dir)
            target = library_home / rel
            if target.exists():
                logger.warning(
                    "Library migration: %s already exists; %s left in place",
                    target,
                    source,
                )
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
            moved += 1
    return moved


# ---- removal ---------------------------------------------------------------------


def _has_files(path: Path) -> bool:
    if path.is_file():
        return True
    for _root, _dirs, files in os.walk(path):
        if files:
            return True
    return False


def _configured_media_folders(folder: Path) -> List[Path]:
    """Folders the library's config scans or writes output to."""
    try:
        config = read_json_config(folder / LIBRARY_CONFIG_FILENAME)
    except Exception:
        return []
    paths: List[str] = []
    root = config.get("library_root")
    if isinstance(root, str):
        paths.append(root)
    for entry in config.get("directories") or []:
        if isinstance(entry, dict) and isinstance(entry.get("filepath"), str):
            paths.append(entry["filepath"])
    for section, key in (
        ("comfy", "output_root"),
        ("t2i", "output_root"),
        ("i2v", "output_root"),
        ("upscale", "original_root"),
        ("upscale", "staging_root"),
    ):
        value = (config.get(section) or {}).get(key)
        if isinstance(value, str) and value.strip():
            paths.append(value)
    out: List[Path] = []
    for raw in paths:
        p = Path(raw.strip()).expanduser()
        if not p.is_absolute():
            continue  # relative roots resolve elsewhere (cwd, the library root)
        out.append(p)
    return out


def kept_entries(folder: Path) -> List[Path]:
    """The top-level entries of a library folder that removal keeps: a
    ``MEDIA_SUBDIRS`` entry with any file in it, and any entry that is, or
    holds, a folder the library's config scans or writes output to."""
    media = _configured_media_folders(folder)
    keep: List[Path] = []
    for entry in sorted(folder.iterdir()):
        if entry.name in MEDIA_SUBDIRS and _has_files(entry):
            keep.append(entry)
            continue
        key = os.path.normcase(os.path.abspath(entry))
        for m in media:
            mkey = os.path.normcase(os.path.abspath(m))
            if mkey == key or mkey.startswith(key + os.sep):
                keep.append(entry)
                break
    return keep


def delete_library_folder(folder: Path) -> List[str]:
    """Delete a library folder except ``kept_entries``; the folder itself
    goes when nothing was kept. Returns the kept paths."""
    keep = kept_entries(folder)
    keep_keys = {os.path.normcase(str(p)) for p in keep}
    for entry in folder.iterdir():
        if os.path.normcase(str(entry)) in keep_keys:
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    if not keep:
        folder.rmdir()
    return [str(p) for p in keep]
