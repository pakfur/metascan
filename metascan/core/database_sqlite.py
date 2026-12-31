import glob
import json
import math
import os
import re
import shutil
import sqlite3
import time
from pathlib import Path
from typing import (
    Any,
    Callable,
    ClassVar,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)
from contextlib import contextmanager
import logging
from datetime import datetime, timezone
from threading import Lock

import numpy as np

from metascan.utils.startup_profiler import log_startup
from metascan.utils.path_utils import to_posix_path, to_native_path
from metascan.core.media import Media
from metascan.core.move_detector import Candidate, parse_mtime
from metascan.core.writer_adapters import parse_adapter_writer_id
from metascan.core.judgments import (
    CATEGORY_NAME_MAX,
    CATEGORY_SOURCES,
    EVENT_GRADE_CLEAR,
    EVENT_GRADE_FAIL,
    EVENT_GRADE_PASS,
    GRADES,
    REASONS,
    CategoryRef,
    Grade,
    JudgmentState,
)
from metascan.core.prompt_tokenizer import PromptTokenizer

logger = logging.getLogger(__name__)


SUBJECT_TYPE_VALUES = ("character", "location", "prop")

_LOCATION_WORDS = (
    "cabin",
    "house",
    "home",
    "room",
    "kitchen",
    "bedroom",
    "bathroom",
    "hall",
    "hallway",
    "corridor",
    "office",
    "college",
    "school",
    "campus",
    "lawn",
    "garden",
    "yard",
    "street",
    "road",
    "alley",
    "city",
    "town",
    "village",
    "forest",
    "woods",
    "beach",
    "shore",
    "lake",
    "river",
    "mountain",
    "field",
    "farm",
    "barn",
    "church",
    "bar",
    "cafe",
    "diner",
    "restaurant",
    "hotel",
    "motel",
    "station",
    "airport",
    "harbor",
    "dock",
    "warehouse",
    "factory",
    "lab",
    "laboratory",
    "hospital",
    "clinic",
    "apartment",
    "flat",
    "loft",
    "attic",
    "basement",
    "cellar",
    "garage",
    "rooftop",
    "bridge",
    "tunnel",
    "park",
    "plaza",
    "square",
    "market",
    "shop",
    "store",
    "interior",
    "exterior",
    "landscape",
    "setting",
    "location",
    "building",
    "castle",
    "temple",
    "ruins",
    "cave",
    "desert",
    "island",
    "ship",
    "spaceship",
    "corridor",
    "deck",
)
_PROP_WORDS = (
    "knife",
    "gun",
    "pistol",
    "rifle",
    "sword",
    "letter",
    "note",
    "phone",
    "key",
    "keys",
    "ring",
    "necklace",
    "watch",
    "bag",
    "suitcase",
    "book",
    "map",
    "photo",
    "photograph",
    "bottle",
    "glass",
    "cup",
    "mug",
    "box",
    "package",
    "envelope",
    "coin",
    "coins",
    "lamp",
    "candle",
    "mirror",
    "painting",
    "device",
    "gadget",
    "artifact",
    "relic",
    "object",
    "item",
    "tool",
    "weapon",
    "prop",
)


def infer_subject_type(name: str, description: str = "") -> str:
    """Spec Phase C1 backfill heuristic: classify a roster entry from its
    name (weighted) and description as ``location`` / ``prop`` when the
    text makes it obvious, else ``character``. Deliberately conservative
    -- a wrong ``location`` guess un-casts a real performer, whereas a
    wrong ``character`` guess just keeps the old behavior."""
    n = re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower()).split()
    d = re.sub(r"[^a-z0-9 ]+", " ", (description or "").lower()).split()
    if not n:
        return "character"
    if n[-1] in _LOCATION_WORDS or all(w in _LOCATION_WORDS for w in n):
        return "location"
    if n[-1] in _PROP_WORDS or all(w in _PROP_WORDS for w in n):
        return "prop"
    head = d[:12]
    person_words = {
        "woman",
        "man",
        "girl",
        "boy",
        "female",
        "male",
        "person",
        "child",
        "teen",
        "teenager",
        "lady",
        "gentleman",
        "dog",
        "cat",
        "creature",
        "he",
        "she",
        "her",
        "his",
        "they",
        "years",
        "old",
        "aged",
    }
    if any(w in person_words for w in head):
        return "character"
    if head and head[0] in ("a", "an", "the") and len(head) > 1:
        # "a sun-drenched college lawn ..." / "a rusted iron key"
        for w in head[1:6]:
            if w in _LOCATION_WORDS:
                return "location"
            if w in _PROP_WORDS:
                return "prop"
    return "character"


def _idempotent_add_column(
    conn: sqlite3.Connection, table: str, column: str, ddl: str
) -> None:
    """Run ``ddl`` (an ``ALTER TABLE ... ADD COLUMN``) and swallow the
    duplicate-column error so concurrent ``DatabaseManager`` instances can
    both try the migration without one crashing the other.

    ``get_db()`` constructs a new manager per request and FastAPI resolves
    dependencies in a threadpool, so it's normal for two inits to enter
    ``_init_database`` simultaneously on a cold DB. The PRAGMA-then-ALTER
    pattern has a TOCTOU race — the loser raises
    ``sqlite3.OperationalError: duplicate column name``, which is benign."""
    try:
        conn.execute(ddl)
        logger.info("Added %s column to %s table", column, table)
    except sqlite3.OperationalError as e:
        if "duplicate column name" in str(e).lower():
            logger.debug(
                "Migration for %s.%s lost race with another init; " "already present.",
                table,
                column,
            )
            return
        raise


def _index_columns(ddl: str) -> List[str]:
    """The column names of a ``CREATE INDEX ... ON table(a, b)`` statement."""
    start, end = ddl.find("(") + 1, ddl.rfind(")")
    return [part.split()[0] for part in ddl[start:end].split(",") if part.strip()]


def _ensure_index(
    conn: sqlite3.Connection, name: str, table: str, columns: Sequence[str]
) -> None:
    """``CREATE INDEX IF NOT EXISTS name ON table(columns)``, first dropping
    an index of that name built on other columns (one that gained a column
    since, e.g. to keep covering a query), so it is rebuilt as declared.
    ``DROP ... IF EXISTS``: two inits may race here (see
    ``_idempotent_add_column``)."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
        (name,),
    ).fetchone()
    if row is not None and _index_columns(str(row[0] or "")) != list(columns):
        conn.execute(f"DROP INDEX IF EXISTS {name}")
        logger.info("Rebuilding index %s on %s(%s)", name, table, ", ".join(columns))
    conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table}({', '.join(columns)})")


# Format of the full-clean taste snapshot (``export_taste_state``): 2 = each
# judgment row carries its ``grade``; 3 = it also carries every hindsight
# brief (``briefs``) and each ✓ library image's metadata prompt and model
# names (``library_prompts``), which a completed full clean keeps on the
# tombstone of a path that did not come back, as a delete does. A file
# without a ``version`` key was written before grades, with the old meaning
# (``passed = 1`` a reject, a favorite the positive);
# ``backend/services/taste_snapshot.py`` translates it, and a version-2 one,
# on load, and ``restore_taste_state`` only takes version 3.
TASTE_SNAPSHOT_VERSION = 3

# Moving a media row (``move_media_batch``): every (table, column) that
# holds a media path and is re-keyed with it. ``media.file_path`` is the
# parent and is handled first. The ``file_path`` inside ``media.data`` is
# rewritten too. ``tests/test_move_media.py`` walks the schema and fails on
# a *path* / *file* column that is on neither list.
MOVE_PATH_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("media", "file_path"),
    ("beat_images", "file_path"),
    ("folder_items", "file_path"),
    ("hindsight_briefs", "file_path"),
    ("i2v_videos", "file_path"),
    ("i2v_videos", "source_path"),
    ("generation_jobs", "i2v_source_path"),
    ("generation_jobs", "upscale_source_path"),
    ("upscale_records", "file_path"),
    ("upscale_candidates", "source_path"),
    ("indices", "file_path"),
    ("judgment_events", "file_path"),
    ("media_categories", "file_path"),
    ("media_hashes", "file_path"),
    ("media_judgments", "file_path"),
    ("panel_videos", "file_path"),
    ("saved_prompts", "file_path"),
    ("scenes", "reference_path"),
    ("storyboard_subjects", "reference_path"),
    ("storyboard_subjects", "reference_path_2"),
    ("t2i_images", "file_path"),
    ("taste_scores", "file_path"),
    ("vlm_tag_exhausted", "file_path"),
    ("vlm_tag_queue", "file_path"),
)

# Path-like columns that must NOT move with a media row, each for a reason:
# tombstones are history (and ``thumb_path`` is an archive file);
# ``path_rewritten`` is a flag; ``params_path`` / ``log_path`` /
# writer-adapter ``file_path`` name files that are not library media;
# ``voice_ref_path`` is an audio reference with no FK to ``media``;
# ``faiss_pending_renames`` IS the record of moves (written by the move);
# ``media.file_size`` is a number.
MOVE_EXCLUDED_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("media_tombstones", "file_path"),
    ("media_tombstones", "thumb_path"),
    ("media_tombstones", "path_rewritten"),
    ("taste_models", "params_path"),
    ("training_runs", "log_path"),
    ("writer_adapters", "file_path"),
    ("storyboard_subjects", "voice_ref_path"),
    # A file name inside the library's clip_latents folder, not a media file.
    ("panel_videos", "latent_path"),
    ("media", "file_size"),
    ("faiss_pending_renames", "old_path"),
    ("faiss_pending_renames", "new_path"),
    # Upscale: a kept original and a candidate are not library files, and an
    # open journal row is finished by its own paths (swaps and moves share
    # ``move_gate``).
    ("upscale_records", "original_path"),
    ("upscale_candidates", "file_path"),
    ("upscale_candidates", "file_size"),
    ("upscale_journal", "media_path"),
    ("upscale_journal", "target_path"),
    ("upscale_journal", "original_path"),
    ("upscale_journal", "tmp_path"),
    ("upscale_journal", "aside_path"),
)
_MOVE_IN_CHUNK = 500

# A lineage prune guard that keeps failing is logged at WARNING at most this
# often (seconds); the failures in between go to DEBUG.
PRUNE_GUARD_WARN_INTERVAL_S = 3600.0


# A queued VLM tagging item that fails this many times is dropped
# (``fail_tag``); the next retag or scan queues it again.
MAX_TAG_ATTEMPTS = 3
# The embedding worker's old tag hand-off, imported by the v8 migration.
VLM_PENDING_FILENAME = "vlm_pending.jsonl"
VLM_PENDING_SUBDIR = "similarity"


class MigrationError(RuntimeError):
    """A schema migration could not run: none of its changes were made
    (``PRAGMA user_version`` is unchanged, the ratings are as they were)
    and opening the database failed. The message is owner-facing -- it
    names the cause and what to do -- and the server prints it and refuses
    to start (``backend/main.py`` lifespan). The next start retries the
    migration."""


# Free space the v6 backup needs on the database's drive: a full copy of
# the database plus a margin for the migration's own writes.
V6_BACKUP_SPACE_FACTOR = 1.2

# How long a start waits for another Metascan's pre-v6 backup of the same
# database to finish before it gives up (MigrationError; retried next start).
V6_BACKUP_LOCK_TIMEOUT_S = 10.0

# ALTER TABLE ... DROP COLUMN arrived in SQLite 3.35.0; 3.35.5 fixed defects
# in it that could corrupt the database file. Older, v6 leaves the pre-grades
# reject columns where they are (see _legacy_tombstone_fill).
DROP_COLUMN_MIN_SQLITE = (3, 35, 5)


# Storyboard fields that never reached the video prompt; v9 drops them.
STORYBOARD_FIELDS_V9 = (
    ("beats", "composition"),
    ("beats", "reveals"),
    ("beats", "movement_motivation"),
    ("scenes", "subtitle"),
    ("scenes", "notes"),
    ("storyboards", "notes"),
)


def _can_drop_columns() -> bool:
    """True when the SQLite this process runs can drop a column safely."""
    return sqlite3.sqlite_version_info >= DROP_COLUMN_MIN_SQLITE


# media_hashes.embedding_updated_at is SQLite's CURRENT_TIMESTAMP: whole
# seconds, the fraction dropped, so a mark stored as second s happened
# before s + MARK_RESOLUTION_S.
MARK_RESOLUTION_S = 1.0


def _utc_epoch(stamp: Optional[str]) -> Optional[float]:
    """Epoch seconds of a stored UTC timestamp ('YYYY-MM-DD HH:MM:SS', as
    CURRENT_TIMESTAMP writes it); None when absent or unreadable."""
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _loaded_after_mark(embedded_at: Optional[str], loaded_at: Optional[float]) -> bool:
    """True when an index loaded from disk at ``loaded_at`` (taken before
    its files were read: ``FaissIndexManager.loaded_at``) holds the row the
    embedding worker saved for a file it then marked embedded at
    ``embedded_at``: the worker marks only after the save, so the save
    happened before ``embedded_at + MARK_RESOLUTION_S``. Unknown either way
    is False. The server's in-memory index is replaced only after a run
    completes, so it can lag the marks."""
    mark = _utc_epoch(embedded_at)
    if mark is None or loaded_at is None:
        return False
    return mark + MARK_RESOLUTION_S <= loaded_at


# The delete-time read of the server's in-memory FAISS index:
# fn(native_path) -> (vector, CLIP model key, the index's loaded_at) | None.
EmbeddingLookup = Callable[[str], Optional[Tuple[Any, str, Optional[float]]]]


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(r[1] == column for r in conn.execute(f"PRAGMA table_info({table})"))


def _legacy_tombstone_fill(conn: sqlite3.Connection) -> Tuple[str, Tuple[int, ...]]:
    """``(columns, values)`` a new media_tombstones row must add on a
    database whose v6 upgrade could not drop the pre-grades reject flag
    (an SQLite older than ``DROP_COLUMN_MIN_SQLITE``): ``passed`` is NOT
    NULL with no default there, so it gets the constant 0 -- a placeholder
    that means nothing and that nothing reads. ``("", ())`` once the column
    is gone, as on every database upgraded by a newer SQLite and every new
    one. (media_judgments' copy has a default, so nothing writes it.)"""
    if _has_column(conn, "media_tombstones", "passed"):
        return ", passed", (0,)
    return "", ()


def _free_disk_bytes(directory: Path) -> int:
    """Free bytes on the drive holding ``directory``."""
    return int(shutil.disk_usage(str(directory)).free)


def _human_size(n: int) -> str:
    """``n`` bytes for a person, rounded up: ``3.5 GB``, ``120 MB``."""
    if n >= 1_000_000_000:
        return f"{math.ceil(n / 100_000_000) / 10:.1f} GB"
    return f"{max(1, math.ceil(n / 1_000_000))} MB"


def _fsync_dir(directory: Path) -> None:
    """Make a rename in ``directory`` durable. Best effort: Windows (and
    some filesystems) cannot open or fsync a directory."""
    if os.name == "nt":
        return
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _copy_database(src: sqlite3.Connection, dest: Path) -> None:
    """Write a consistent copy of ``src`` to ``dest`` through the SQLite
    backup API, as one self-contained file: the copy inherits WAL mode from
    the source's header, so it is switched to a rollback journal and
    opening it never grows ``-wal`` / ``-shm`` files beside it."""
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode = DELETE")
    finally:
        dst.close()


def _has_ratings_to_migrate(conn: sqlite3.Connection) -> bool:
    """True when v6 has something to map: a judgment row, a tombstone or a
    favorite (read as v5 read it: any non-zero ``is_favorite``). A missing
    table counts as empty."""
    tables = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    probes = (
        ("media_judgments", "SELECT 1 FROM media_judgments LIMIT 1"),
        ("media_tombstones", "SELECT 1 FROM media_tombstones LIMIT 1"),
        ("media", "SELECT 1 FROM media WHERE is_favorite != 0 LIMIT 1"),
    )
    return any(
        table in tables and conn.execute(sql).fetchone() is not None
        for table, sql in probes
    )


def _partial_path(target: Path) -> Path:
    """Where a backup is written before it is complete."""
    return target.with_name(target.name + ".partial")


def _v6_backup_target(db_path: Path, now: datetime) -> Path:
    """``<db file>.pre-v6-<YYYYmmdd-HHMMSS>.bak`` from ``now``. When that name
    (or its ``.partial``) is taken -- two starts within one second -- the
    timestamp gets ``-2``, ``-3``, ...: an existing backup is never
    overwritten."""
    stamp = now.strftime("%Y%m%d-%H%M%S")
    n = 1
    while True:
        suffix = "" if n == 1 else f"-{n}"
        target = db_path.with_name(f"{db_path.name}.pre-v6-{stamp}{suffix}.bak")
        if not target.exists() and not _partial_path(target).exists():
            return target
        n += 1


def _remove_partial_backup(partial: Path) -> None:
    """Delete an incomplete backup and any journal SQLite left beside it."""
    for path in (partial,) + tuple(
        partial.with_name(partial.name + s) for s in ("-journal", "-wal", "-shm")
    ):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not remove the incomplete backup %s: %s", path, exc)


def _remove_stale_partials(db_path: Path) -> None:
    """Delete what earlier pre-v6 backups of ``db_path`` left half-written:
    a start killed mid-copy leaves ``<backup>.partial`` (and maybe its
    journal) behind for good. Called only with the database's write lock
    held (``backup_before_v6``), so no backup is being written."""
    pattern = f"{glob.escape(db_path.name)}.pre-v6-*.bak.partial"
    for partial in sorted(db_path.parent.glob(pattern)):
        logger.info("Removing an incomplete backup from an earlier start: %s", partial)
        _remove_partial_backup(partial)


def _backup_failed(directory: Path, exc: BaseException) -> MigrationError:
    return MigrationError(
        "Metascan could not back up its database before upgrading it to "
        f"version 6 (pass/fail grades): {exc}. Your ratings have not been "
        f"changed. Make sure {directory} is writable and has free space, "
        "then start Metascan again."
    )


def _hold_write_lock(db_path: Path) -> sqlite3.Connection:
    """A connection holding the write lock of ``db_path`` (an empty write
    transaction; closing the connection lets go). It waits up to
    ``V6_BACKUP_LOCK_TIMEOUT_S`` for another connection to let go, then
    raises ``MigrationError``."""
    try:
        guard = sqlite3.connect(str(db_path), timeout=V6_BACKUP_LOCK_TIMEOUT_S)
    except sqlite3.Error as exc:
        raise _backup_failed(db_path.parent, exc) from exc
    try:
        guard.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        guard.close()
        if getattr(exc, "sqlite_errorname", "") not in ("SQLITE_BUSY", "SQLITE_LOCKED"):
            raise _backup_failed(db_path.parent, exc) from exc
        raise MigrationError(
            "Metascan could not back up its database before upgrading it to "
            f"version 6 (pass/fail grades): the database is busy ({exc}), "
            "perhaps because another Metascan is upgrading it. Your ratings "
            "have not been changed. Wait until that one has started (or stop "
            "it), then start Metascan again."
        ) from exc
    return guard


def _discard_backup(backup: Path) -> bool:
    """Delete the backup of a v6 attempt that was rolled back: the database
    still matches it, and a cause that repeats on every start must not pile
    up full copies. False (with a WARNING) when it could not be deleted."""
    try:
        backup.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(
            "Could not remove the backup %s of the failed upgrade: %s", backup, exc
        )
        return False
    logger.info(
        "Removed the backup %s: the failed upgrade was rolled back, so the "
        "database still matches it",
        backup,
    )
    return True


def backup_before_v6(db_path: Path, now: datetime) -> Optional[Path]:
    """Back up the database file ``db_path`` before the v6 (pass/fail
    grades) migration: a consistent copy through the SQLite backup API at
    ``<db file>.pre-v6-<YYYYmmdd-HHMMSS>.bak``, the timestamp being ``now``
    as given (the migration passes its UTC migration time). The copy is
    written as ``<backup>.partial`` and renamed once complete, so a
    ``.bak`` file is always a whole copy. The owner deletes it when
    satisfied.

    Returns the backup's path, or None when there is nothing to back up
    for: the database is already at version 6, or holds nothing to
    migrate (no judgment rows, tombstones or favorites).

    One backup at a time: the database's write lock is held (nothing is
    written) from before the first step until the copy is in place. The
    first step removes the ``.partial`` files a start killed mid-backup
    left behind -- with the lock held, none of them can be a backup another
    start is still writing; such a start makes this one wait (up to
    ``V6_BACKUP_LOCK_TIMEOUT_S``).

    The drive must have ``V6_BACKUP_SPACE_FACTOR`` x the database's size
    free first. When it hasn't, or the backup fails in any way, raises
    ``MigrationError`` (owner-facing) with no partial copy left; the
    database itself is only ever read. The caller must have nothing
    uncommitted on the database."""
    guard = _hold_write_lock(db_path)
    try:
        _remove_stale_partials(db_path)
        return _copy_before_v6(db_path, now)
    finally:
        guard.close()


def _copy_before_v6(db_path: Path, now: datetime) -> Optional[Path]:
    """``backup_before_v6`` once the write lock is held."""
    directory = db_path.parent
    partial: Optional[Path] = None
    try:
        src = sqlite3.connect(str(db_path))
        try:
            version = int(src.execute("PRAGMA user_version").fetchone()[0])
            if version >= 6 or not _has_ratings_to_migrate(src):
                logger.debug("No ratings to migrate: the pre-v6 backup is skipped")
                return None
            page_size = int(src.execute("PRAGMA page_size").fetchone()[0])
            page_count = int(src.execute("PRAGMA page_count").fetchone()[0])
            need = math.ceil(page_size * page_count * V6_BACKUP_SPACE_FACTOR)
            free: Optional[int]
            try:
                free = _free_disk_bytes(directory)
            except OSError as exc:
                # The copy's own failure (handled below) still guards the drive.
                logger.warning(
                    "Could not read the free space on the drive holding %s "
                    "(%s); backing up anyway",
                    directory,
                    exc,
                )
                free = None
            if free is not None and free < need:
                raise MigrationError(
                    "Metascan has to back up its database before upgrading it "
                    "to version 6 (pass/fail grades), but the drive holding "
                    f"{directory} has only {_human_size(free)} free and the "
                    f"backup needs about {_human_size(need)}. Free at least "
                    f"{_human_size(need - free)} on that drive, then start "
                    "Metascan again. Your ratings have not been changed."
                )
            target = _v6_backup_target(db_path, now)
            partial = _partial_path(target)
            logger.info(
                "Backing up the database (%s) to %s before upgrading it to "
                "version 6 (pass/fail grades); this can take a while",
                _human_size(page_size * page_count),
                target,
            )
            _copy_database(src, partial)
        finally:
            src.close()
        os.replace(partial, target)
        _fsync_dir(directory)
    except MigrationError:
        raise
    except Exception as exc:
        if partial is not None:
            _remove_partial_backup(partial)
        raise _backup_failed(directory, exc) from exc
    logger.info(
        "Backed up the database to %s before upgrading it to version 6 "
        "(pass/fail grades); delete the backup once you are happy with the "
        "upgrade",
        target,
    )
    return target


class DatabaseManager:
    def __init__(self, db_path: Path):
        log_startup("    DatabaseManager.__init__: Starting")
        self.db_path = db_path
        self.db_path.mkdir(parents=True, exist_ok=True)
        self.db_file = self.db_path / "metascan.db"
        self.lock = Lock()
        # fn(native_path) -> (vector, model_key, loaded_at) | None; see
        # set_embedding_lookup.
        self._embedding_lookup: Optional[EmbeddingLookup] = None
        # fn() -> True while the T2I / I2V lineage prune must wait; see
        # set_lineage_prune_guard. When it last failed loudly (monotonic).
        self._lineage_prune_guard: Optional[Callable[[], bool]] = None
        self._prune_guard_warned_at: Optional[float] = None
        # What a new tombstone row must still fill; set by _init_database.
        self._tombstone_fill: Tuple[str, Tuple[int, ...]] = ("", ())

        # Lazy-initialize prompt tokenizer (deferred until first use)
        self._prompt_tokenizer: Optional[PromptTokenizer] = None

        log_startup("    DatabaseManager: Initializing database schema...")
        self._init_database()
        log_startup("    DatabaseManager.__init__: Complete")

    @property
    def prompt_tokenizer(self) -> PromptTokenizer:
        """Lazy-load the PromptTokenizer on first access."""
        if self._prompt_tokenizer is None:
            log_startup("    DatabaseManager: Lazy-loading PromptTokenizer...")
            self._prompt_tokenizer = PromptTokenizer()
        return self._prompt_tokenizer

    def _init_database(self) -> None:
        with self._get_connection() as conn:
            # Main media table
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media (
                    file_path TEXT PRIMARY KEY,
                    data TEXT NOT NULL,
                    is_favorite INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """
            )

            cursor = conn.execute("PRAGMA table_info(media)")
            columns = [column[1] for column in cursor.fetchall()]
            if "is_favorite" not in columns:
                _idempotent_add_column(
                    conn,
                    "media",
                    "is_favorite",
                    "ALTER TABLE media ADD COLUMN is_favorite INTEGER DEFAULT 0",
                )
            if "playback_speed" not in columns:
                _idempotent_add_column(
                    conn,
                    "media",
                    "playback_speed",
                    "ALTER TABLE media ADD COLUMN playback_speed REAL DEFAULT NULL",
                )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS indices (
                    index_type TEXT NOT NULL,
                    index_key TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    source TEXT,
                    PRIMARY KEY (index_type, index_key, file_path),
                    FOREIGN KEY (file_path) REFERENCES media(file_path) ON DELETE CASCADE
                )
            """
            )

            # Migration for existing DBs created before the `source` column
            # was added. For non-tag rows ``source`` is always NULL; for tag
            # rows it's one of 'prompt', 'clip', 'both' — see
            # `_generate_indices` and `add_tag_indices`.
            cursor = conn.execute("PRAGMA table_info(indices)")
            index_cols = [column[1] for column in cursor.fetchall()]
            if "source" not in index_cols:
                _idempotent_add_column(
                    conn,
                    "indices",
                    "source",
                    "ALTER TABLE indices ADD COLUMN source TEXT",
                )

            # Materialize summary fields that would otherwise live inside the
            # ``data`` JSON blob. Without these columns, the list endpoint
            # had to pull the entire blob off disk through ``json_extract``
            # (710 MB of overflow pages for a 12 K-row library on WSL
            # /mnt/c). Adding columns means the summary SELECT touches only
            # narrow rows — orders of magnitude faster.
            #
            # We detect the migration using ``modified_at`` as a sentinel:
            # if it's absent we assume *none* of the six are present and
            # treat them as one group so the backfill does a single pass
            # over the blob instead of six.
            if "modified_at" not in columns:
                _idempotent_add_column(
                    conn, "media", "width", "ALTER TABLE media ADD COLUMN width INTEGER"
                )
                _idempotent_add_column(
                    conn,
                    "media",
                    "height",
                    "ALTER TABLE media ADD COLUMN height INTEGER",
                )
                _idempotent_add_column(
                    conn,
                    "media",
                    "file_size",
                    "ALTER TABLE media ADD COLUMN file_size INTEGER",
                )
                _idempotent_add_column(
                    conn,
                    "media",
                    "frame_rate",
                    "ALTER TABLE media ADD COLUMN frame_rate REAL",
                )
                _idempotent_add_column(
                    conn,
                    "media",
                    "duration",
                    "ALTER TABLE media ADD COLUMN duration REAL",
                )
                _idempotent_add_column(
                    conn,
                    "media",
                    "modified_at",
                    "ALTER TABLE media ADD COLUMN modified_at TEXT",
                )
                logger.info(
                    "Backfilling materialized summary columns from Media "
                    "JSON blob (one-time, may take a minute on large "
                    "libraries)…"
                )
                conn.execute(
                    """
                    UPDATE media SET
                        width       = json_extract(data, '$.width'),
                        height      = json_extract(data, '$.height'),
                        file_size   = json_extract(data, '$.file_size'),
                        frame_rate  = json_extract(data, '$.frame_rate'),
                        duration    = json_extract(data, '$.duration'),
                        modified_at = json_extract(data, '$.modified_at')
                    """
                )
                logger.info("Summary-column backfill complete.")

            # Photo-EXIF columns (real-world photo support).
            _idempotent_add_column(
                conn,
                "media",
                "camera_make",
                "ALTER TABLE media ADD COLUMN camera_make TEXT",
            )
            _idempotent_add_column(
                conn,
                "media",
                "camera_model",
                "ALTER TABLE media ADD COLUMN camera_model TEXT",
            )
            _idempotent_add_column(
                conn,
                "media",
                "lens_model",
                "ALTER TABLE media ADD COLUMN lens_model TEXT",
            )
            _idempotent_add_column(
                conn,
                "media",
                "datetime_original",
                "ALTER TABLE media ADD COLUMN datetime_original TEXT",
            )
            _idempotent_add_column(
                conn,
                "media",
                "gps_latitude",
                "ALTER TABLE media ADD COLUMN gps_latitude REAL",
            )
            _idempotent_add_column(
                conn,
                "media",
                "gps_longitude",
                "ALTER TABLE media ADD COLUMN gps_longitude REAL",
            )
            _idempotent_add_column(
                conn,
                "media",
                "gps_altitude",
                "ALTER TABLE media ADD COLUMN gps_altitude REAL",
            )
            _idempotent_add_column(
                conn,
                "media",
                "orientation",
                "ALTER TABLE media ADD COLUMN orientation INTEGER",
            )
            _idempotent_add_column(
                conn,
                "media",
                "photo_exposure",
                "ALTER TABLE media ADD COLUMN photo_exposure TEXT",
            )
            _idempotent_add_column(
                conn,
                "media",
                "hidden",
                "ALTER TABLE media ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0",
            )

            # Covering indexes for the grid list endpoint. The `media` row
            # layout is `[file_path][data][is_favorite]...[width]...`, so
            # reading any column positioned after `data` would force SQLite
            # to seek through `data`'s 700+ MB overflow-page chain. A
            # covering index holds every summary column at the leaf level,
            # letting the query planner answer list requests without
            # touching the main table — ~6 ms instead of ~25 s.
            #
            # Both indexes must include *every* column the summary SELECT
            # projects. When a new column (e.g. ``modified_at`` /
            # ``created_at``) is added to the summary response, the old
            # covering index silently stops covering and each list request
            # falls back to the main table — the 20-second regression we're
            # guarding against. Drop any pre-existing index whose DDL is
            # missing the current column set so the CREATE below rebuilds.
            required_cols = (
                "modified_at",
                "created_at",
                "camera_make",
                "camera_model",
                "datetime_original",
                "gps_latitude",
                "gps_longitude",
                "orientation",
                "hidden",
            )
            for idx_name in ("idx_media_summary_added", "idx_media_summary_modified"):
                ddl_row = conn.execute(
                    "SELECT sql FROM sqlite_master " "WHERE type='index' AND name=?",
                    (idx_name,),
                ).fetchone()
                ddl_sql = (ddl_row["sql"] or "") if ddl_row else ""
                if ddl_row and any(col not in ddl_sql for col in required_cols):
                    conn.execute(f"DROP INDEX IF EXISTS {idx_name}")
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_media_summary_added
                ON media(
                    created_at, file_path, is_favorite, playback_speed,
                    width, height, file_size, frame_rate, duration,
                    modified_at,
                    camera_make, camera_model, datetime_original,
                    gps_latitude, gps_longitude, orientation, hidden
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_media_summary_modified
                ON media(
                    modified_at, file_path, is_favorite, playback_speed,
                    width, height, file_size, frame_rate, duration,
                    created_at,
                    camera_make, camera_model, datetime_original,
                    gps_latitude, gps_longitude, orientation, hidden
                )
                """
            )

            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_indices_lookup ON indices(index_type, index_key)"
            )
            # Composite index serving the two per-file workloads that were
            # otherwise SQLite's worst cases here:
            #
            # (1) `DELETE/UPDATE ... WHERE file_path = ?` inside
            #     `_update_indices` — the compound PK starts with
            #     index_type, so it can't serve a file_path lookup and
            #     writes degrade to O(total rows) per file, making a full
            #     scan O(N²).
            # (2) `get_tags_for_file` (`SELECT index_key ... WHERE
            #     file_path=? AND index_type='tag' ORDER BY index_key`) —
            #     the SQLite planner prefers the autoindex on
            #     (index_type, index_key, file_path) as a covering index
            #     for `index_type='tag'` alone, which means scanning every
            #     `tag` row (~115 K on a 12 K-file library) to filter down
            #     to the ~30-150 rows actually matching. That took ~1.8 s
            #     per detail-panel open.
            #
            # A composite `(file_path, index_type, index_key)` covers both:
            # DELETE seeks on the file_path prefix, and the tag SELECT is
            # answered entirely from the index (prefix match + covered
            # projection, and `index_key` is already sorted so no explicit
            # sort step). Result: DELETE ~ms instead of O(N), tag lookup
            # ~0.3 ms instead of 1.8 s.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_indices_by_file_type "
                "ON indices(file_path, index_type, index_key)"
            )
            # Supersedes the earlier narrower file_path-only index — the
            # composite above handles the same queries plus more. Drop
            # idempotently so existing DBs reclaim the space on next boot.
            conn.execute("DROP INDEX IF EXISTS idx_indices_file_path")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_created ON media(created_at)"
            )

            # Durable VLM tag queue: a row stays until its tags are written.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vlm_tag_queue (
                    file_path TEXT PRIMARY KEY,
                    enqueued_at TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    FOREIGN KEY (file_path) REFERENCES media(file_path) ON DELETE CASCADE
                )
            """
            )

            # Images the VLM gave up on (or tagged with nothing): hygiene does
            # not queue them again; a forced retag clears the row.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vlm_tag_exhausted (
                    file_path TEXT PRIMARY KEY,
                    FOREIGN KEY (file_path) REFERENCES media(file_path) ON DELETE CASCADE
                )
            """
            )

            # Similarity / embedding tracking table
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media_hashes (
                    file_path TEXT PRIMARY KEY,
                    phash TEXT,
                    clip_model TEXT,
                    has_embedding INTEGER DEFAULT 0,
                    embedding_updated_at TIMESTAMP,
                    FOREIGN KEY (file_path) REFERENCES media(file_path) ON DELETE CASCADE
                )
            """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_hashes_phash ON media_hashes(phash)"
            )

            # Folders (manual + smart) — persistent replacement for the
            # localStorage-backed folders store. ``kind='manual'`` folders
            # have explicit memberships in folder_items; ``kind='smart'``
            # folders carry a JSON rules blob and compute membership live.
            # sort_order exists so drag-to-reorder lands without another
            # migration; the current UI writes 0 for everything.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS folders (
                    id         TEXT PRIMARY KEY,
                    kind       TEXT NOT NULL
                               CHECK(kind IN ('manual','smart')),
                    name       TEXT NOT NULL,
                    icon       TEXT NOT NULL DEFAULT 'pi-folder',
                    rules      TEXT,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS folder_items (
                    folder_id TEXT NOT NULL
                              REFERENCES folders(id) ON DELETE CASCADE,
                    file_path TEXT NOT NULL
                              REFERENCES media(file_path) ON DELETE CASCADE,
                    added_at  REAL NOT NULL,
                    PRIMARY KEY (folder_id, file_path)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_folder_items_by_file "
                "ON folder_items(file_path)"
            )

            # Saved prompts. Side-channel storage for the Prompt Playground
            # feature (TA-10): named, persisted prompts associated with an
            # image. NOT linked to the inverted `indices` table — these are
            # user-curated experimental prompts, NOT canonical metadata, and
            # must not affect tag search.
            # CASCADE on file_path so deleting a media row clears its saved
            # prompts.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS saved_prompts (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_path     TEXT NOT NULL
                                  REFERENCES media(file_path) ON DELETE CASCADE,
                    name          TEXT NOT NULL,
                    prompt        TEXT NOT NULL,
                    negative      TEXT,
                    target_model  TEXT NOT NULL,
                    architecture  TEXT NOT NULL,
                    styles        TEXT NOT NULL DEFAULT '[]',
                    temperature   REAL,
                    max_tokens    INTEGER,
                    source_prompt TEXT,
                    mode          TEXT NOT NULL
                                  CHECK(mode IN ('generate','transform','clean')),
                    vlm_model_id  TEXT,
                    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_saved_prompts_file "
                "ON saved_prompts(file_path)"
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS workflow_presets (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    name          TEXT NOT NULL UNIQUE,
                    kind          TEXT NOT NULL
                                  CHECK(kind IN ('t2i','ref','ref2v',
                                                 'upscale_image',
                                                 'upscale_video')),
                    workflow_json TEXT NOT NULL,
                    bindings      TEXT NOT NULL,
                    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
                    video_target  TEXT,
                    video_mode    TEXT
                )
                """
            )
            # workflow_presets.kind originally only allowed ('t2i','ref').
            # V4 (video generation) adds 'ref2v', then upscaling adds its two
            # kinds. A DB created before either still has the old CHECK baked
            # into its DDL --
            # SQLite CHECK constraints can't be altered in place, so detect
            # the stale constraint from the live schema and rebuild the
            # table (create/copy/drop/rename), mirroring the
            # storyboards.folder_id INTEGER->TEXT rebuild above.
            old_presets_ddl = conn.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type='table' AND name='workflow_presets'"
            ).fetchone()
            if old_presets_ddl and "upscale_video" not in (
                old_presets_ddl["sql"] or ""
            ):
                logger.info("Migrating workflow_presets.kind CHECK to the new kinds…")
                # PRAGMA foreign_keys is a no-op while a transaction is
                # open (SQLite requires it be toggled outside one) -- the
                # summary-column backfill earlier in this method runs an
                # UPDATE that leaves an implicit transaction pending even
                # on a fresh DB with zero media rows. Commit it first so
                # the OFF actually takes, or DROP TABLE below raises
                # "FOREIGN KEY constraint failed" the moment any other
                # table (e.g. generation_jobs) has a row referencing
                # workflow_presets.
                conn.commit()
                conn.execute("PRAGMA foreign_keys = OFF")
                # A rebuild killed before its commit leaves this table behind.
                conn.execute("DROP TABLE IF EXISTS workflow_presets_kind_migration")
                conn.execute(
                    """
                    CREATE TABLE workflow_presets_kind_migration (
                        id            INTEGER PRIMARY KEY AUTOINCREMENT,
                        name          TEXT NOT NULL UNIQUE,
                        kind          TEXT NOT NULL
                                      CHECK(kind IN ('t2i','ref','ref2v',
                                                 'upscale_image',
                                                 'upscale_video')),
                        workflow_json TEXT NOT NULL,
                        bindings      TEXT NOT NULL,
                        created_at    TEXT NOT NULL DEFAULT (datetime('now')),
                        updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
                        video_target  TEXT,
                        video_mode    TEXT
                    )
                    """
                )
                # A DB from before the dialect tag has no such columns yet.
                present = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(workflow_presets)")
                }
                copied = ", ".join(
                    c
                    for c in (
                        "id",
                        "name",
                        "kind",
                        "workflow_json",
                        "bindings",
                        "created_at",
                        "updated_at",
                        "video_target",
                        "video_mode",
                    )
                    if c in present
                )
                conn.execute(
                    f"INSERT INTO workflow_presets_kind_migration ({copied}) "
                    f"SELECT {copied} FROM workflow_presets"
                )
                conn.execute("DROP TABLE workflow_presets")
                conn.execute(
                    "ALTER TABLE workflow_presets_kind_migration "
                    "RENAME TO workflow_presets"
                )
                conn.commit()
                conn.execute("PRAGMA foreign_keys = ON")
            _idempotent_add_column(
                conn,
                "workflow_presets",
                "video_target",
                "ALTER TABLE workflow_presets ADD COLUMN video_target TEXT",
            )
            _idempotent_add_column(
                conn,
                "workflow_presets",
                "video_mode",
                "ALTER TABLE workflow_presets ADD COLUMN video_mode TEXT",
            )
            # NOTE: panel_id deliberately carries no REFERENCES clause. The
            # panels table arrives in Phase B; with PRAGMA foreign_keys = ON
            # an INSERT naming a FK to a missing table fails at runtime, and
            # SQLite cannot add a FK to an existing table without rebuilding
            # it. Phase B deletes matching job rows explicitly instead.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS generation_jobs (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    preset_id       INTEGER NOT NULL
                                    REFERENCES workflow_presets(id),
                    panel_id        INTEGER,
                    state           TEXT NOT NULL DEFAULT 'queued'
                                    CHECK(state IN ('queued','running','done',
                                                    'failed','cancelled')),
                    comfy_prompt_id TEXT,
                    params          TEXT NOT NULL,
                    error           TEXT,
                    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
                    started_at      TEXT,
                    finished_at     TEXT
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_generation_jobs_state "
                "ON generation_jobs(state)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_generation_jobs_prompt "
                "ON generation_jobs(comfy_prompt_id)"
            )
            _idempotent_add_column(
                conn,
                "generation_jobs",
                "output_dir",
                "ALTER TABLE generation_jobs ADD COLUMN output_dir TEXT",
            )

            # ---- Phase B: storyboard tables --------------------------------
            # Shot/beat model reorganization (spec 2026-08-17): panels thin
            # to H3-scene containers, beats carry framing/prompt/keeper,
            # panel_images becomes beat_images. Read user_version once, up
            # front -- this same value is reused below for the '<1'/'<2'
            # one-shot migrations further down in this method; nothing
            # writes the pragma in between. Dev data is disposable by
            # decision -- drop and recreate the panel-tree tables, but
            # first release what the old tables were holding: unhide media
            # the old panel_images kept hidden, and purge panel-scoped
            # generation_jobs so a restart can't re-adopt jobs for panels
            # that no longer exist. This must run before the
            # ``CREATE TABLE IF NOT EXISTS panels/beats/beat_images``
            # statements below so the drop is followed by a clean re-create
            # in this same _init_database call. ``PRAGMA user_version = 3``
            # itself is written further down, alongside the other one-shot
            # migration gates.
            version_row = conn.execute("PRAGMA user_version").fetchone()
            user_version = int(version_row[0]) if version_row else 0
            if user_version < 3:
                old_tables = {
                    r["name"]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "panel_images" in old_tables:
                    conn.execute(
                        "UPDATE media SET hidden = 0 WHERE file_path IN "
                        "(SELECT file_path FROM panel_images)"
                    )
                if "generation_jobs" in old_tables:
                    conn.execute(
                        "DELETE FROM generation_jobs WHERE panel_id IS NOT NULL"
                    )
                conn.execute("DROP TABLE IF EXISTS panel_images")
                conn.execute("DROP TABLE IF EXISTS beat_images")
                conn.execute("DROP TABLE IF EXISTS beats")
                conn.execute("DROP TABLE IF EXISTS panels")

            # storyboards.folder_id was originally declared INTEGER, but
            # folders.id is TEXT (a uuid4 string) -- a numeric-looking uuid
            # would silently coerce and corrupt add_folder_items lookups.
            # This table shipped only on the storyboard-domain branch (never
            # released), so a fresh DB just gets the correct DDL below. A dev
            # DB created from an earlier commit on this branch would still
            # have the old INTEGER column, though -- detect that from the
            # live schema and do a standard SQLite column-type rebuild
            # (create/copy/drop/rename) rather than DROP+recreate, which
            # would lose data. Follows the off/rebuild/on procedure SQLite's
            # own docs recommend for schema changes under FK enforcement.
            old_storyboards_ddl = conn.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type='table' AND name='storyboards'"
            ).fetchone()
            # sqlite_master preserves the CREATE TABLE text verbatim,
            # whitespace and all -- match on the column pair with
            # flexible whitespace rather than a literal substring so this
            # doesn't depend on exact formatting.
            if old_storyboards_ddl and re.search(
                r"folder_id\s+INTEGER", old_storyboards_ddl["sql"] or ""
            ):
                logger.info(
                    "Migrating storyboards.folder_id INTEGER -> TEXT "
                    "(dev DB predating the folder_id type fix)…"
                )
                conn.execute("PRAGMA foreign_keys = OFF")
                conn.execute(
                    """
                    CREATE TABLE storyboards_folder_id_migration (
                        id            INTEGER PRIMARY KEY AUTOINCREMENT,
                        name          TEXT NOT NULL,
                        source_text   TEXT,
                        aspect_ratio  TEXT NOT NULL DEFAULT '16:9',
                        style_block   TEXT,
                        negative      TEXT,
                        target_model  TEXT NOT NULL,
                        architecture  TEXT NOT NULL,
                        preset_id     INTEGER REFERENCES workflow_presets(id),
                        base_seed     INTEGER NOT NULL,
                        batch_size    INTEGER NOT NULL DEFAULT 4,
                        folder_id     TEXT REFERENCES folders(id)
                                      ON DELETE SET NULL,
                        created_at    TEXT NOT NULL DEFAULT (datetime('now')),
                        updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO storyboards_folder_id_migration "
                    "(id, name, source_text, aspect_ratio, style_block, "
                    "negative, target_model, architecture, preset_id, "
                    "base_seed, batch_size, folder_id, created_at, updated_at) "
                    "SELECT id, name, source_text, aspect_ratio, style_block, "
                    "negative, target_model, architecture, preset_id, "
                    "base_seed, batch_size, CAST(folder_id AS TEXT), "
                    "created_at, updated_at FROM storyboards"
                )
                conn.execute("DROP TABLE storyboards")
                conn.execute(
                    "ALTER TABLE storyboards_folder_id_migration "
                    "RENAME TO storyboards"
                )
                conn.commit()
                conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS storyboards (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    name          TEXT NOT NULL,
                    source_text   TEXT,
                    aspect_ratio  TEXT NOT NULL DEFAULT '16:9',
                    style_block   TEXT,
                    negative      TEXT,
                    target_model  TEXT NOT NULL,
                    architecture  TEXT NOT NULL,
                    preset_id     INTEGER REFERENCES workflow_presets(id),
                    base_seed     INTEGER NOT NULL,
                    batch_size    INTEGER NOT NULL DEFAULT 4,
                    folder_id     TEXT REFERENCES folders(id)
                                  ON DELETE SET NULL,
                    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
                    pacing        TEXT NOT NULL DEFAULT 'standard',
                    story_scale   TEXT NOT NULL DEFAULT 'standard'
                )
                """
            )
            _idempotent_add_column(
                conn,
                "storyboards",
                "pacing",
                "ALTER TABLE storyboards ADD COLUMN pacing "
                "TEXT NOT NULL DEFAULT 'standard'",
            )
            _idempotent_add_column(
                conn,
                "storyboards",
                "story_scale",
                "ALTER TABLE storyboards ADD COLUMN story_scale "
                "TEXT NOT NULL DEFAULT 'standard'",
            )
            # How many shots the film has, when the user sets it; NULL: by length.
            _idempotent_add_column(
                conn,
                "storyboards",
                "shot_count",
                "ALTER TABLE storyboards ADD COLUMN shot_count INTEGER",
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS storyboard_subjects (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    storyboard_id  INTEGER NOT NULL
                                   REFERENCES storyboards(id) ON DELETE CASCADE,
                    name           TEXT NOT NULL,
                    description    TEXT NOT NULL,
                    lora_name      TEXT,
                    lora_strength  REAL DEFAULT 0.8,
                    reference_path TEXT REFERENCES media(file_path)
                                   ON DELETE SET NULL,
                    sort_order     INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scenes (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    storyboard_id INTEGER NOT NULL
                                  REFERENCES storyboards(id) ON DELETE CASCADE,
                    sort_order    INTEGER NOT NULL DEFAULT 0,
                    name          TEXT NOT NULL,
                    setting       TEXT,
                    location      TEXT,
                    time_of_day   TEXT,
                    mood          TEXT,
                    lighting      TEXT,
                    arc_beats     TEXT NOT NULL DEFAULT '[]',
                    charge_in     INTEGER,
                    charge_out    INTEGER
                )
                """
            )
            _idempotent_add_column(
                conn,
                "scenes",
                "setting",
                "ALTER TABLE scenes ADD COLUMN setting TEXT",
            )
            _idempotent_add_column(
                conn,
                "scenes",
                "arc_beats",
                "ALTER TABLE scenes ADD COLUMN arc_beats " "TEXT NOT NULL DEFAULT '[]'",
            )
            _idempotent_add_column(
                conn,
                "scenes",
                "charge_in",
                "ALTER TABLE scenes ADD COLUMN charge_in INTEGER",
            )
            _idempotent_add_column(
                conn,
                "scenes",
                "charge_out",
                "ALTER TABLE scenes ADD COLUMN charge_out INTEGER",
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS panels (
                    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                    scene_id           INTEGER NOT NULL
                                       REFERENCES scenes(id) ON DELETE CASCADE,
                    sort_order         INTEGER NOT NULL DEFAULT 0,
                    action             TEXT NOT NULL,
                    duration_s         REAL NOT NULL DEFAULT 12.0,
                    image_loras        TEXT NOT NULL DEFAULT '[]',
                    video_loras        TEXT NOT NULL DEFAULT '[]',
                    is_turn            INTEGER NOT NULL DEFAULT 0,
                    subtext            TEXT,
                    created_at         TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at         TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            _idempotent_add_column(
                conn,
                "panels",
                "image_loras",
                "ALTER TABLE panels ADD COLUMN image_loras "
                "TEXT NOT NULL DEFAULT '[]'",
            )
            _idempotent_add_column(
                conn,
                "panels",
                "video_loras",
                "ALTER TABLE panels ADD COLUMN video_loras "
                "TEXT NOT NULL DEFAULT '[]'",
            )
            _idempotent_add_column(
                conn,
                "panels",
                "is_turn",
                "ALTER TABLE panels ADD COLUMN is_turn " "INTEGER NOT NULL DEFAULT 0",
            )
            _idempotent_add_column(
                conn,
                "panels",
                "subtext",
                "ALTER TABLE panels ADD COLUMN subtext TEXT",
            )
            # Where people are when the shot ends; the next shot starts there.
            _idempotent_add_column(
                conn,
                "panels",
                "end_state",
                "ALTER TABLE panels ADD COLUMN end_state TEXT",
            )
            # beats.selected_image_id references beat_images, which in turn
            # references beats -- a circular FK. SQLite allows forward
            # references in DDL as long as both tables exist before rows
            # are inserted, so creation order is beats -> beat_images
            # (mirroring the old panels -> panel_images precedent, which
            # had the same cycle).
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS beats (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    panel_id    INTEGER NOT NULL
                                REFERENCES panels(id) ON DELETE CASCADE,
                    sort_order  INTEGER NOT NULL DEFAULT 0,
                    duration_s  REAL NOT NULL DEFAULT 4.0,
                    action      TEXT NOT NULL,
                    shot_size   TEXT,
                    angle       TEXT,
                    lens        TEXT,
                    subject_ids TEXT NOT NULL DEFAULT '[]',
                    camera_motion    TEXT,
                    camera_amplitude TEXT,
                    camera_speed     TEXT,
                    is_cut      INTEGER NOT NULL DEFAULT 0,
                    dialog      TEXT NOT NULL DEFAULT '[]',
                    sound       TEXT,
                    brief       TEXT,
                    prompt      TEXT,
                    prompt_locked INTEGER NOT NULL DEFAULT 0,
                    prompt_source TEXT,
                    selected_image_id INTEGER REFERENCES beat_images(id)
                                      ON DELETE SET NULL,
                    light_quality TEXT,
                    emotional_intent TEXT,
                    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            _idempotent_add_column(
                conn,
                "beats",
                "light_quality",
                "ALTER TABLE beats ADD COLUMN light_quality TEXT",
            )
            _idempotent_add_column(
                conn,
                "beats",
                "emotional_intent",
                "ALTER TABLE beats ADD COLUMN emotional_intent TEXT",
            )
            # What people want from each other when they talk here: the beats
            # stage's note to the dialogue stage. NULL = nobody speaks.
            _idempotent_add_column(
                conn,
                "beats",
                "exchange",
                "ALTER TABLE beats ADD COLUMN exchange TEXT",
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS beat_images (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    beat_id         INTEGER NOT NULL
                                    REFERENCES beats(id) ON DELETE CASCADE,
                    file_path       TEXT NOT NULL REFERENCES media(file_path)
                                    ON DELETE CASCADE,
                    seed            INTEGER,
                    variant_index   INTEGER NOT NULL DEFAULT 0,
                    prompt_used     TEXT,
                    preset_id       INTEGER REFERENCES workflow_presets(id),
                    comfy_prompt_id TEXT,
                    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            conn.execute(
                # Rendered clips are panel-scoped (one clip covers the whole
                # shot / all its beats), unlike the per-beat keyframe images
                # above. Mirrors beat_images otherwise.
                """
                CREATE TABLE IF NOT EXISTS panel_videos (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    panel_id        INTEGER NOT NULL
                                    REFERENCES panels(id) ON DELETE CASCADE,
                    file_path       TEXT NOT NULL REFERENCES media(file_path)
                                    ON DELETE CASCADE,
                    seed            INTEGER,
                    variant_index   INTEGER NOT NULL DEFAULT 0,
                    prompt_used     TEXT,
                    preset_id       INTEGER REFERENCES workflow_presets(id),
                    comfy_prompt_id TEXT,
                    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            # Image-to-video flow: which library image produced which clip.
            # No REFERENCES media(file_path) on either column by design:
            # list_i2v_videos JOINs media and lazily prunes rows whose media
            # is gone (never while a full clean is unfinished, see
            # set_lineage_prune_guard), and deleting the source image keeps
            # the videos.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS i2v_videos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_path TEXT NOT NULL,
                    file_path TEXT NOT NULL UNIQUE,
                    prompt_used TEXT,
                    idea TEXT,
                    seed INTEGER,
                    duration_s REAL,
                    quality TEXT,
                    width INTEGER,
                    height INTEGER,
                    steps INTEGER,
                    render_s REAL,
                    preset_id INTEGER,
                    comfy_prompt_id TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    megapixels REAL,
                    loras TEXT,
                    form_state TEXT
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_i2v_videos_source "
                "ON i2v_videos(source_path)"
            )
            # Dev DBs created before the resolution feature lack these.
            _idempotent_add_column(
                conn,
                "i2v_videos",
                "width",
                "ALTER TABLE i2v_videos ADD COLUMN width INTEGER",
            )
            _idempotent_add_column(
                conn,
                "i2v_videos",
                "height",
                "ALTER TABLE i2v_videos ADD COLUMN height INTEGER",
            )
            # ...and these predate the Steps selector / per-clip details
            # label. steps is NULL for Fast renders and for presets with no
            # MS_STEPS node; render_s is NULL for rows ingested before it.
            _idempotent_add_column(
                conn,
                "i2v_videos",
                "steps",
                "ALTER TABLE i2v_videos ADD COLUMN steps INTEGER",
            )
            _idempotent_add_column(
                conn,
                "i2v_videos",
                "render_s",
                "ALTER TABLE i2v_videos ADD COLUMN render_s REAL",
            )
            # megapixels / loras complete the as-rendered facts (both JSON-
            # free facts were previously unrecorded). form_state is the
            # EDITABLE copy the dialog autosaves into -- see
            # metascan/core/i2v_form.py for why the two are kept apart.
            # All three are NULL for clips ingested before they existed.
            _idempotent_add_column(
                conn,
                "i2v_videos",
                "megapixels",
                "ALTER TABLE i2v_videos ADD COLUMN megapixels REAL",
            )
            _idempotent_add_column(
                conn,
                "i2v_videos",
                "loras",
                "ALTER TABLE i2v_videos ADD COLUMN loras TEXT",
            )
            _idempotent_add_column(
                conn,
                "i2v_videos",
                "form_state",
                "ALTER TABLE i2v_videos ADD COLUMN form_state TEXT",
            )
            # Text-to-image flow: one row per generated picture. Same shape
            # of contract as i2v_videos -- no REFERENCES on any column,
            # list_t2i_images JOINs media and lazily prunes rows whose media
            # is gone (never while a full clean is unfinished, see
            # set_lineage_prune_guard). The columns before form_state are
            # the as-rendered facts (written once at ingest); form_state is
            # the editable copy, and set_t2i_image_form_state the only
            # UPDATE there is (see metascan/core/t2i_form.py). No extra
            # index: the list queries order by id, which is the rowid.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS t2i_images (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_path TEXT NOT NULL UNIQUE,
                    batch_id TEXT,
                    model TEXT,
                    preset_id INTEGER,
                    caption TEXT,
                    prompt_used TEXT,
                    negative_used TEXT,
                    seed INTEGER,
                    prompt_seed INTEGER,
                    width INTEGER,
                    height INTEGER,
                    megapixels REAL,
                    aspect_ratio TEXT,
                    loras TEXT,
                    render_s REAL,
                    comfy_prompt_id TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    form_state TEXT
                )
                """
            )
            # get_t2i_batch_position counts a batch on every judgment GET.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_t2i_images_batch "
                "ON t2i_images(batch_id)"
            )
            # Taste-rating capture. media_judgments cascades with its media
            # row; judgment_events and media_tombstones deliberately carry
            # no FK so the history outlives a deleted file. A database made
            # before v6 also has a ``passed`` column (the old *reject* flag)
            # on media_judgments and media_tombstones: _migrate_to_v6 maps
            # it to grades and drops it, so a new table never gets it.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media_judgments (
                    file_path TEXT PRIMARY KEY
                        REFERENCES media(file_path) ON DELETE CASCADE,
                    reasons TEXT NOT NULL DEFAULT '[]',
                    seen_at TEXT,
                    judged_at TEXT,
                    confirmed_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS judgment_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_path TEXT NOT NULL,
                    event TEXT NOT NULL,
                    reason TEXT,
                    category TEXT,
                    score_shown REAL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_judgment_events_path "
                "ON judgment_events(file_path)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media_tombstones (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_path TEXT NOT NULL,
                    deleted_at TEXT NOT NULL,
                    is_favorite INTEGER NOT NULL,
                    reasons TEXT NOT NULL,
                    categories TEXT NOT NULL DEFAULT '[]',
                    seen_at TEXT,
                    confirmed_at TEXT,
                    embedding BLOB,
                    embedding_model TEXT,
                    lineage TEXT
                )
                """
            )
            # Pass / fail grades (filled from the old ratings once, by
            # _migrate_to_v6): grade is 'pass' / 'fail' / NULL (no grade),
            # the only training signal; ★ (media.is_favorite) is never one.
            # A tombstone also keeps what a deleted graded item still
            # teaches: its hindsight brief and the model that wrote it, a
            # library item's prompt and model name, and an archived
            # thumbnail (thumb_path, relative to the data dir).
            _grade_ddl = "grade TEXT CHECK (grade IN ('pass', 'fail'))"
            _idempotent_add_column(
                conn,
                "media_judgments",
                "grade",
                f"ALTER TABLE media_judgments ADD COLUMN {_grade_ddl}",
            )
            # (grade, file_path) covers every "which paths are ✓" read --
            # pass_prompt_candidates (per guided write) and the hindsight
            # briefs job -- from the index alone (CLAUDE.md's covering-index
            # rule). An index built before file_path joined it is rebuilt.
            _ensure_index(
                conn,
                "idx_media_judgments_grade",
                "media_judgments",
                ("grade", "file_path"),
            )
            # judged_at is the deleted judgment row's (when its grade was
            # last set; NULL on tombstones written before the column): the
            # taste scorer bounds a migrated grade's legacy score_shown
            # event by it, as it does for a live row. model_name holds a ✓
            # library image's metadata model names (a JSON list, as its
            # ``indices`` rows had them). scorecard_id is the lineage's
            # ``t2i.scorecard_id`` (filled by _insert_tombstone, back-filled
            # by _migrate_to_v6): scorecard results find deleted scorecard
            # images by it instead of parsing every lineage.
            # The evidence a FAISS row read by the tombstone's path is its
            # own file's vector (a row holds the last file embedded at the
            # path): embedded_model is the CLIP model the file was embedded
            # with when it was deleted (its media_hashes row), '' when it
            # never was, NULL when nothing is known (a tombstone written
            # before the column, one restored from a full-clean snapshot, or
            # a mark with no time: one made before the fix, v7); embedded_at
            # is that mark's time (media_hashes.embedding_updated_at), read
            # against the loaded index's loaded_at; path_rewritten is set by
            # the embedding worker on every tombstone of each path whose row
            # it appends or overwrites (mark_tombstone_paths_rewritten),
            # after which the row is never read for them.
            for _col, _ddl in (
                ("grade", _grade_ddl),
                ("judged_at", "judged_at TEXT"),
                ("brief", "brief TEXT"),
                ("brief_model", "brief_model TEXT"),
                ("prompt", "prompt TEXT"),
                ("model_name", "model_name TEXT"),
                ("thumb_path", "thumb_path TEXT"),
                ("scorecard_id", "scorecard_id TEXT"),
                ("embedded_model", "embedded_model TEXT"),
                ("embedded_at", "embedded_at TEXT"),
                ("path_rewritten", "path_rewritten INTEGER NOT NULL DEFAULT 0"),
            ):
                _idempotent_add_column(
                    conn,
                    "media_tombstones",
                    _col,
                    f"ALTER TABLE media_tombstones ADD COLUMN {_ddl}",
                )
            # Partial indexes: only scorecard / archived tombstones are in
            # them, so they stay tiny.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_tombstones_scorecard "
                "ON media_tombstones(scorecard_id) WHERE scorecard_id IS NOT NULL"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_tombstones_thumb "
                "ON media_tombstones(thumb_path) WHERE thumb_path IS NOT NULL"
            )
            # Every tombstone of a path: the embedding worker stamps them
            # (path_rewritten) for each path it embeds, in every save.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_tombstones_path "
                "ON media_tombstones(file_path)"
            )
            # A deleted item's CLIP vector, one per CLIP model (model_key as
            # the FAISS index names it). No FK: tombstones are never deleted.
            # It replaces media_tombstones.embedding / embedding_model, which
            # _migrate_to_v6 copied here; nothing writes or reads those now.
            # Filled at deletion (the in-memory index) and by the by-path
            # backfill once an index loads, both only with the evidence
            # above, and by the re-embedder from the archived thumbnail
            # (backend/services/tombstone_reembed.py).
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tombstone_vectors (
                    tombstone_id INTEGER NOT NULL,
                    model_key TEXT NOT NULL,
                    embedding BLOB NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (tombstone_id, model_key)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS categories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media_categories (
                    file_path TEXT NOT NULL
                        REFERENCES media(file_path) ON DELETE CASCADE,
                    category_id INTEGER NOT NULL
                        REFERENCES categories(id) ON DELETE CASCADE,
                    source TEXT NOT NULL,
                    assigned_at TEXT NOT NULL,
                    PRIMARY KEY (file_path, category_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_categories_category "
                "ON media_categories(category_id)"
            )
            # Taste scorer: one row per trained model (at most one 'active')
            # and the latest model's score per image. Scores cascade with
            # their media row; no backfill, so no user_version bump.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS taste_models (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    labels_as_of TEXT NOT NULL,
                    status TEXT NOT NULL
                        CHECK (status IN ('active','retired','failed')),
                    embedding_model TEXT NOT NULL,
                    dim INTEGER NOT NULL,
                    categories TEXT NOT NULL,
                    n_pos INTEGER NOT NULL,
                    n_neg INTEGER NOT NULL,
                    n_pairs INTEGER NOT NULL,
                    holdout_auc REAL,
                    half_life_days REAL NOT NULL,
                    params_path TEXT NOT NULL,
                    error TEXT,
                    n_no_vector INTEGER NOT NULL DEFAULT 0,
                    labels_version INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            # Labeled rows the worker had no CLIP vector for (a partial
            # index); the retrain loop treats a large share as due.
            _taste_cols = [
                c[1] for c in conn.execute("PRAGMA table_info(taste_models)")
            ]
            if "n_no_vector" not in _taste_cols:
                _idempotent_add_column(
                    conn,
                    "taste_models",
                    "n_no_vector",
                    "ALTER TABLE taste_models ADD COLUMN "
                    "n_no_vector INTEGER NOT NULL DEFAULT 0",
                )
            # The label rules a model was trained under (taste_runner's
            # LABELS_VERSION; 1 = favorites and views, before grades). The
            # service treats an active model of an older version as due.
            if "labels_version" not in _taste_cols:
                _idempotent_add_column(
                    conn,
                    "taste_models",
                    "labels_version",
                    "ALTER TABLE taste_models ADD COLUMN "
                    "labels_version INTEGER NOT NULL DEFAULT 1",
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS taste_scores (
                    file_path TEXT PRIMARY KEY
                        REFERENCES media(file_path) ON DELETE CASCADE,
                    model_id INTEGER NOT NULL,
                    score REAL NOT NULL
                )
                """
            )
            # ✓ pass diversity per 14-day window (mean pairwise CLIP cosine
            # distance of the window's ✓ T2I generations), written by each
            # taste training run.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS taste_diversity (
                    window_start TEXT PRIMARY KEY,
                    n INTEGER,
                    mean_distance REAL,
                    computed_at TEXT
                )
                """
            )
            # Prompt-writer LoRA adapters (taste learning) and their training
            # runs. A deleted adapter keeps its row (deleted_at) so history
            # rows named ``adapter:<id>`` still show its name.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS writer_adapters (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    scope TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK (kind IN ('t2i','i2v')),
                    base_model TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    data_cutoff TEXT,
                    hyperparams TEXT NOT NULL,
                    counts TEXT NOT NULL,
                    holdout_agreement REAL,
                    base_agreement REAL,
                    file_path TEXT,
                    error TEXT,
                    deleted_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS training_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    adapter_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    step INTEGER NOT NULL DEFAULT 0,
                    total_steps INTEGER,
                    checkpoint_dir TEXT,
                    started_at TEXT,
                    updated_at TEXT,
                    log_path TEXT,
                    error TEXT
                )
                """
            )
            # The name an adapter was created with: next_adapter_name numbers
            # from these, so a rename never frees its number. NULL on rows
            # from before the column (their current name stands in).
            _idempotent_add_column(
                conn,
                "writer_adapters",
                "generated_name",
                "ALTER TABLE writer_adapters ADD COLUMN generated_name TEXT",
            )
            # A training run's working dir (task.json, JSONL, checkpoints)
            # and its options JSON (scope, effort, hyperparams, ...).
            for _col in ("run_dir", "options"):
                _idempotent_add_column(
                    conn,
                    "training_runs",
                    _col,
                    f"ALTER TABLE training_runs ADD COLUMN {_col} TEXT",
                )
            # Generation lineage on both generated-media tables; nullable,
            # existing rows stay NULL.
            for _lineage_table in ("t2i_images", "i2v_videos"):
                for _lineage_col, _lineage_type in (
                    ("writer_id", "TEXT"),
                    ("variant_group", "TEXT"),
                    ("variant_index", "INTEGER"),
                    # The writer's draft and whether the rendered prompt
                    # differs from it (whitespace-normalized); write-once.
                    ("draft_prompt", "TEXT"),
                    ("edited", "INTEGER"),
                    # The VLM model id that wrote the draft (NULL for a
                    # typed prompt, a fallback, or an older row).
                    ("writer_model", "TEXT"),
                ):
                    _idempotent_add_column(
                        conn,
                        _lineage_table,
                        _lineage_col,
                        f"ALTER TABLE {_lineage_table} ADD COLUMN "
                        f"{_lineage_col} {_lineage_type}",
                    )
            # The scorecard run a T2I image was rendered for (NULL for every
            # ordinary generation). Scorecard images are never training data.
            _idempotent_add_column(
                conn,
                "t2i_images",
                "scorecard_id",
                "ALTER TABLE t2i_images ADD COLUMN scorecard_id TEXT",
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_t2i_images_scorecard "
                "ON t2i_images(scorecard_id)"
            )
            # Writer-adapter scorecard runs (backend/services/scorecard.py):
            # one row per run, and the T2I batch each brief rendered in (a
            # late ingest after a restart finds its scorecard_id here).
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scorecards (
                    id TEXT PRIMARY KEY,
                    adapter_id INTEGER NOT NULL,
                    target_model TEXT NOT NULL,
                    preset_id INTEGER,
                    status TEXT NOT NULL,
                    total INTEGER NOT NULL DEFAULT 0,
                    done INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scorecard_batches (
                    batch_id TEXT PRIMARY KEY,
                    scorecard_id TEXT NOT NULL,
                    brief_index INTEGER NOT NULL
                )
                """
            )
            # One row per submitted scorecard job: the writer lineage a late
            # ingest after a restart (no in-memory snapshot) needs to pair it.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scorecard_jobs (
                    job_id INTEGER PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    scorecard_id TEXT NOT NULL,
                    brief_index INTEGER NOT NULL,
                    writer_id TEXT,
                    writer_model TEXT,
                    variant_index INTEGER
                )
                """
            )
            # The caption as the writer saw it (tokens resolved) and the
            # direction it was written with: the writer training data's user
            # turn. NULL on older rows and typed prompts.
            # prompt_categories: JSON list of the category names the prompt
            # was written for (an all-scope adapter's CATEGORIES line).
            for _col in ("resolved_caption", "direction", "prompt_categories"):
                _idempotent_add_column(
                    conn,
                    "t2i_images",
                    _col,
                    f"ALTER TABLE t2i_images ADD COLUMN {_col} TEXT",
                )
            # The general VLM's short brief of a ✓ image: the user turn of a
            # writer-training "hindsight" example. Cascades with its media
            # row; a delete first copies it onto the tombstone
            # (media_tombstones.brief), which keeps the example.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS hindsight_briefs (
                    file_path TEXT PRIMARY KEY
                        REFERENCES media(file_path) ON DELETE CASCADE,
                    brief TEXT NOT NULL,
                    model TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            # FAISS rows to rename after a media move (move_media_batch
            # writes them in its own transaction): the file's vector stays,
            # only the path it is stored under changes. Applied by the
            # embedding worker at the start of a run, or by the server while
            # no worker is alive; a row is cleared once the renamed index is
            # saved (or its old path is not in the index at all).
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS faiss_pending_renames (
                    old_path TEXT PRIMARY KEY,
                    new_path TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_scenes_storyboard "
                "ON scenes(storyboard_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_panels_scene ON panels(scene_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_subjects_storyboard "
                "ON storyboard_subjects(storyboard_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_beats_panel ON beats(panel_id)"
            )
            _idempotent_add_column(
                conn,
                "storyboards",
                "outline",
                "ALTER TABLE storyboards ADD COLUMN outline TEXT",
            )
            _idempotent_add_column(
                conn,
                "storyboard_subjects",
                "voice",
                "ALTER TABLE storyboard_subjects ADD COLUMN voice TEXT",
            )
            _idempotent_add_column(
                conn,
                "storyboard_subjects",
                "reference_path_2",
                "ALTER TABLE storyboard_subjects ADD COLUMN reference_path_2 "
                "TEXT REFERENCES media(file_path) ON DELETE SET NULL",
            )
            _idempotent_add_column(
                conn,
                "storyboard_subjects",
                "sheet_ref",
                "ALTER TABLE storyboard_subjects ADD COLUMN sheet_ref "
                "INTEGER NOT NULL DEFAULT 0",
            )
            _idempotent_add_column(
                conn,
                "storyboard_subjects",
                "pov_ref",
                "ALTER TABLE storyboard_subjects ADD COLUMN pov_ref "
                "INTEGER NOT NULL DEFAULT 0",
            )
            # Spec Phase C1: only 'character' subjects are castable into a
            # beat's subject_ids (locations/props are roster entries for
            # the compiler's <Subject N> definitions, never performers).
            _idempotent_add_column(
                conn,
                "storyboard_subjects",
                "subject_type",
                "ALTER TABLE storyboard_subjects ADD COLUMN subject_type "
                "TEXT NOT NULL DEFAULT 'character'",
            )
            # Spec Phase D: the dramatic function of a scene -- the shot
            # template selection key. Nullable; existing rows stay NULL.
            _idempotent_add_column(
                conn,
                "scenes",
                "function",
                "ALTER TABLE scenes ADD COLUMN function TEXT",
            )
            # User-selected scene templates: the chosen shot-list template,
            # the compose-time brief driving it, and provenance of the last
            # compose that touched the scene. All nullable; existing rows
            # stay NULL.
            _idempotent_add_column(
                conn,
                "scenes",
                "template_id",
                "ALTER TABLE scenes ADD COLUMN template_id TEXT",
            )
            _idempotent_add_column(
                conn, "scenes", "brief", "ALTER TABLE scenes ADD COLUMN brief TEXT"
            )
            # The score, one for the whole scene: the first compile fills it,
            # NULL = not chosen yet, "N/A" = no music.
            _idempotent_add_column(
                conn, "scenes", "music", "ALTER TABLE scenes ADD COLUMN music TEXT"
            )
            _idempotent_add_column(
                conn,
                "scenes",
                "composed_from",
                "ALTER TABLE scenes ADD COLUMN composed_from TEXT",
            )
            # The film plan (outline ``shots``): the entries a scene is built
            # from (JSON list), and the one each shot was written for (JSON).
            for table, column in (("scenes", "story_shots"), ("panels", "story_shot")):
                _idempotent_add_column(
                    conn,
                    table,
                    column,
                    f"ALTER TABLE {table} ADD COLUMN {column} TEXT",
                )
            # Spec Phase E: template slot kind
            # (establishing/action/reaction/insert). NULL for beats the
            # beats stage composed.
            _idempotent_add_column(
                conn,
                "beats",
                "kind",
                "ALTER TABLE beats ADD COLUMN kind TEXT",
            )
            _idempotent_add_column(
                conn,
                "scenes",
                "reference_path",
                "ALTER TABLE scenes ADD COLUMN reference_path "
                "TEXT REFERENCES media(file_path) ON DELETE SET NULL",
            )
            _idempotent_add_column(
                conn,
                "storyboards",
                "video_target",
                "ALTER TABLE storyboards ADD COLUMN video_target TEXT",
            )
            _idempotent_add_column(
                conn,
                "storyboards",
                "video_mode",
                "ALTER TABLE storyboards ADD COLUMN video_mode TEXT",
            )
            _idempotent_add_column(
                conn,
                "panels",
                "video_prompt",
                "ALTER TABLE panels ADD COLUMN video_prompt TEXT",
            )
            _idempotent_add_column(
                conn,
                "panels",
                "video_prompt_locked",
                "ALTER TABLE panels ADD COLUMN video_prompt_locked "
                "INTEGER NOT NULL DEFAULT 0",
            )
            _idempotent_add_column(
                conn,
                "panels",
                "video_prompt_source",
                "ALTER TABLE panels ADD COLUMN video_prompt_source TEXT",
            )
            _idempotent_add_column(
                conn,
                "panels",
                "video_prompt_warnings",
                "ALTER TABLE panels ADD COLUMN video_prompt_warnings TEXT",
            )
            _idempotent_add_column(
                conn,
                "storyboards",
                "video_preset_id",
                "ALTER TABLE storyboards ADD COLUMN video_preset_id "
                "INTEGER REFERENCES workflow_presets(id)",
            )
            _idempotent_add_column(
                conn,
                "panels",
                "video_anchor",
                "ALTER TABLE panels ADD COLUMN video_anchor TEXT",
            )
            _idempotent_add_column(
                conn,
                "panels",
                "video_compiled_anchor",
                "ALTER TABLE panels ADD COLUMN video_compiled_anchor TEXT",
            )
            # Carry-over between clips (metascan/core/clip_joins.py): how the
            # shot starts, the take the user picked (NULL = the newest), and
            # the join its prompt was compiled for.
            _idempotent_add_column(
                conn,
                "panels",
                "join_mode",
                "ALTER TABLE panels ADD COLUMN join_mode TEXT NOT NULL DEFAULT 'cut'",
            )
            _idempotent_add_column(
                conn,
                "panels",
                "selected_video_id",
                "ALTER TABLE panels ADD COLUMN selected_video_id INTEGER",
            )
            _idempotent_add_column(
                conn,
                "panels",
                "video_compiled_join",
                "ALTER TABLE panels ADD COLUMN video_compiled_join TEXT",
            )
            _idempotent_add_column(
                conn,
                "storyboards",
                "geiru_drop",
                "ALTER TABLE storyboards ADD COLUMN geiru_drop "
                "INTEGER NOT NULL DEFAULT 1",
            )
            # Rewriting the story forward (metascan/core/storyboard_plan.py).
            # plan_locked: a rewrite keeps this step word for word.
            # rewrite_from: the step as it was before edits that the steps
            # after it have not followed yet (JSON; NULL = nothing to follow).
            # beats_source 'user': the beats were edited by hand. The *_hash
            # columns fingerprint what the beats and the prompt were made from.
            # beats_take: the take of the shot before whose real ending the beats
            # were written from (NULL = none, 0 = the user keeps these beats).
            for table, column, ddl in (
                ("storyboards", "auto_rewrite", "INTEGER NOT NULL DEFAULT 1"),
                ("storyboards", "story_before", "TEXT"),
                ("scenes", "plan_locked", "INTEGER NOT NULL DEFAULT 0"),
                ("scenes", "rewrite_from", "TEXT"),
                ("scenes", "story_from", "TEXT"),
                ("panels", "plan_source", "TEXT"),
                ("panels", "plan_locked", "INTEGER NOT NULL DEFAULT 0"),
                ("panels", "rewrite_from", "TEXT"),
                ("panels", "beats_source", "TEXT"),
                ("panels", "beats_input_hash", "TEXT"),
                ("panels", "beats_take", "INTEGER"),
                ("panels", "video_input_hash", "TEXT"),
                ("panels", "video_sound_hash", "TEXT"),
            ):
                _idempotent_add_column(
                    conn,
                    table,
                    column,
                    f"ALTER TABLE {table} ADD COLUMN {column} {ddl}",
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS plan_versions (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    scene_id   INTEGER NOT NULL
                               REFERENCES scenes(id) ON DELETE CASCADE,
                    reason     TEXT NOT NULL,
                    data       TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_plan_versions_scene "
                "ON plan_versions(scene_id)"
            )
            # What a take was made from. latent_path is a file name inside the
            # library's clip_latents folder, so a renamed library keeps it.
            _idempotent_add_column(
                conn,
                "panel_videos",
                "latent_path",
                "ALTER TABLE panel_videos ADD COLUMN latent_path TEXT",
            )
            _idempotent_add_column(
                conn,
                "panel_videos",
                "continued_from_video_id",
                "ALTER TABLE panel_videos ADD COLUMN continued_from_video_id INTEGER",
            )
            _idempotent_add_column(
                conn,
                "panel_videos",
                "geiru_drop",
                "ALTER TABLE panel_videos ADD COLUMN geiru_drop "
                "INTEGER NOT NULL DEFAULT 0",
            )
            # Extra frames at the take's end for the next clip to make again;
            # NULL on a take from before this was recorded (clip_joins.has_tail).
            _idempotent_add_column(
                conn,
                "panel_videos",
                "tail_frames",
                "ALTER TABLE panel_videos ADD COLUMN tail_frames INTEGER",
            )
            # What the take's last moment shows (JSON, clip_endings).
            _idempotent_add_column(
                conn,
                "panel_videos",
                "ending",
                "ALTER TABLE panel_videos ADD COLUMN ending TEXT",
            )
            # What the board said when the take was submitted (JSON,
            # storyboard_film): tells whether the take still matches it.
            _idempotent_add_column(
                conn,
                "panel_videos",
                "made_from",
                "ALTER TABLE panel_videos ADD COLUMN made_from TEXT",
            )
            # When the panel's video_prompt was last compiled (UTC, SQLite
            # datetime('now') shape). The frontend flags "beats changed
            # since compile" when any beat's updated_at is newer.
            _idempotent_add_column(
                conn,
                "panels",
                "video_compiled_at",
                "ALTER TABLE panels ADD COLUMN video_compiled_at TEXT",
            )
            _idempotent_add_column(
                conn,
                "storyboard_subjects",
                "voice_ref_path",
                # Plain filesystem path -- audio files are not library media,
                # so unlike reference_path(/_2) this deliberately carries no
                # REFERENCES media(file_path) FK.
                "ALTER TABLE storyboard_subjects ADD COLUMN voice_ref_path TEXT",
            )
            _idempotent_add_column(
                conn,
                "generation_jobs",
                "beat_id",
                # Deliberately no REFERENCES clause -- same rationale as
                # panel_id: the release helpers delete job rows explicitly.
                "ALTER TABLE generation_jobs ADD COLUMN beat_id INTEGER",
            )
            _idempotent_add_column(
                conn,
                "storyboards",
                "video_output_dir",
                # A configured library directory (validated at the API
                # layer); rendered clips land under it instead of
                # comfy.output_root when set.
                "ALTER TABLE storyboards ADD COLUMN video_output_dir TEXT",
            )
            _idempotent_add_column(
                conn,
                "storyboards",
                "video_name_template",
                "ALTER TABLE storyboards ADD COLUMN video_name_template TEXT",
            )
            _idempotent_add_column(
                conn,
                "storyboards",
                "image_name_template",
                "ALTER TABLE storyboards ADD COLUMN image_name_template TEXT",
            )
            _idempotent_add_column(
                conn,
                "generation_jobs",
                "output_prefix",
                # Expanded (strftime) filename prefix computed by the
                # runner at submit time; collect_outputs prepends it to
                # ComfyUI's filename when writing the local copy.
                "ALTER TABLE generation_jobs ADD COLUMN output_prefix TEXT",
            )
            _idempotent_add_column(
                conn,
                "generation_jobs",
                "output_name",
                # Whole local filename stem (i2v: "<prefix><epoch>").
                # When set, collect_outputs drops ComfyUI's own filename
                # and keeps only its suffix; output_prefix is ignored.
                "ALTER TABLE generation_jobs ADD COLUMN output_name TEXT",
            )
            # i2v flow correlation. Like panel_id/beat_id: no REFERENCES
            # clause (SQLite cannot add an FK to an existing table without a
            # rebuild); cleanup is explicit in the i2v delete paths.
            _idempotent_add_column(
                conn,
                "generation_jobs",
                "i2v_source_path",
                "ALTER TABLE generation_jobs ADD COLUMN i2v_source_path TEXT",
            )
            # t2i flow correlation: the batch (uuid4 hex) a job belongs to.
            # Nullable TEXT, no REFERENCES -- the panel_id / i2v_source_path
            # precedent. GET /api/comfy/jobs returns it (SELECT *).
            _idempotent_add_column(
                conn,
                "generation_jobs",
                "t2i_batch_id",
                "ALTER TABLE generation_jobs ADD COLUMN t2i_batch_id TEXT",
            )
            # Upscale correlation: the media a job is for. Nullable TEXT, no
            # REFERENCES -- the panel_id / i2v_source_path precedent.
            _idempotent_add_column(
                conn,
                "generation_jobs",
                "upscale_source_path",
                "ALTER TABLE generation_jobs ADD COLUMN upscale_source_path TEXT",
            )
            # Upscaling. No FK to media: truncate_all_data must leave these
            # alone, so an upscaled file still knows its original after a Full
            # clean. See metascan/core/upscale_store.py.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS upscale_records (
                    file_path     TEXT PRIMARY KEY,
                    original_path TEXT NOT NULL,
                    original_name TEXT NOT NULL,
                    upscaled_size INTEGER NOT NULL,
                    preset_id     INTEGER,
                    upscaled_at   TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS upscale_candidates (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_path TEXT NOT NULL,
                    file_path   TEXT NOT NULL UNIQUE,
                    kind        TEXT NOT NULL,
                    preset_id   INTEGER,
                    preset_name TEXT,
                    seed        INTEGER,
                    prompt      TEXT,
                    scale       REAL,
                    width       INTEGER,
                    height      INTEGER,
                    duration_s  REAL,
                    file_size   INTEGER,
                    render_s    REAL,
                    audio_lost  INTEGER NOT NULL DEFAULT 0,
                    job_id      INTEGER,
                    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_upscale_candidates_source "
                "ON upscale_candidates(source_path)"
            )
            candidate_columns = {
                r[1] for r in conn.execute("PRAGMA table_info(upscale_candidates)")
            }
            if "denoise" not in candidate_columns:
                _idempotent_add_column(
                    conn,
                    "upscale_candidates",
                    "denoise",
                    "ALTER TABLE upscale_candidates ADD COLUMN denoise REAL",
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS upscale_journal (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    op            TEXT NOT NULL CHECK(op IN ('accept','revert')),
                    media_path    TEXT NOT NULL,
                    target_path   TEXT NOT NULL,
                    original_path TEXT NOT NULL,
                    candidate_id  INTEGER,
                    tmp_path      TEXT NOT NULL,
                    aside_path    TEXT NOT NULL,
                    payload       TEXT NOT NULL,
                    phase         TEXT NOT NULL
                                  CHECK(phase IN ('prepared','placing','committed')),
                    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_beat_images_beat "
                "ON beat_images(beat_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_panel_videos_panel "
                "ON panel_videos(panel_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_panel_videos_file "
                "ON panel_videos(file_path)"
            )

            # Data move: rendered clips used to ingest as beat_images rows
            # on the panel's first beat (the only container that existed
            # before panel_videos). Relocate them to their panel. Idempotent
            # by construction -- after the move no video-suffixed rows
            # remain in beat_images. The keeper pointer is cleared first
            # where it referenced a moved clip.
            _video_pred = (
                "(lower(file_path) LIKE '%.mp4' OR lower(file_path) "
                "LIKE '%.webm' OR lower(file_path) LIKE '%.mov')"
            )
            conn.execute(
                "UPDATE beats SET selected_image_id = NULL "
                "WHERE selected_image_id IN "
                f"(SELECT id FROM beat_images WHERE {_video_pred})"
            )
            conn.execute(
                "INSERT INTO panel_videos (panel_id, file_path, seed, "
                "variant_index, prompt_used, preset_id, comfy_prompt_id, "
                "created_at) "
                "SELECT b.panel_id, bi.file_path, bi.seed, bi.variant_index, "
                "bi.prompt_used, bi.preset_id, bi.comfy_prompt_id, "
                "bi.created_at "
                "FROM beat_images bi JOIN beats b ON b.id = bi.beat_id "
                f"WHERE {_video_pred.replace('file_path', 'bi.file_path')}"
            )
            conn.execute(f"DELETE FROM beat_images WHERE {_video_pred}")
            # Invariant enforcement, not a one-shot: a clip attached to a
            # live panel stays hidden -- the frontend surfaces it only
            # inside the storyboard's folder view. Release paths (panel /
            # storyboard delete with keep-in-library) remove the
            # panel_videos rows in the same transaction they unhide, so
            # released clips are never re-hidden here.
            conn.execute(
                "UPDATE media SET hidden = 1 WHERE file_path IN "
                "(SELECT file_path FROM panel_videos)"
            )

            # One-shot backfill: ``created_at`` previously tracked the last
            # rescan (INSERT OR REPLACE was DELETE+INSERT, firing the
            # ``DEFAULT CURRENT_TIMESTAMP`` every time). Smart-folder "Added"
            # rules now need first-ingest semantics; the upsert was fixed to
            # preserve ``created_at`` on update, but existing rows already
            # carry the collapsed rescan timestamp. Copy ``modified_at``
            # (file mtime on disk) over as a reasonable proxy — it's the
            # closest signal we have to when the row really became part of
            # the library. Gated on ``PRAGMA user_version`` so it runs once.
            # (``user_version`` was already read once, up front, in the
            # Phase B storyboard-tables section above -- nothing writes the
            # pragma in between, so it's reused here rather than re-read.)
            if user_version < 1:
                logger.info(
                    "Backfilling created_at from modified_at (one-time; "
                    "fixes 'Added' smart-folder rule collapsing onto the "
                    "last rescan date)…"
                )
                cur = conn.execute(
                    "UPDATE media SET created_at = modified_at "
                    "WHERE modified_at IS NOT NULL"
                )
                logger.info(f"created_at backfill updated {cur.rowcount} row(s).")
                conn.execute("PRAGMA user_version = 1")

            if user_version < 2:
                # Photo-EXIF support landed: orientation is now applied at
                # thumbnail-generation time. Existing thumbnails for sideways
                # iPhone photos would stay cached forever (key is
                # (path, mtime, size), and mtime hasn't changed). Wipe the
                # cache directory contents once so they regenerate correctly
                # on next view. Idempotent guard: only fire on first launch
                # with the v2 schema.
                from metascan.utils.app_paths import get_thumbnail_cache_dir

                try:
                    cache_dir = get_thumbnail_cache_dir()
                    if cache_dir.exists():
                        wiped = 0
                        for entry in cache_dir.iterdir():
                            if entry.is_file():
                                try:
                                    entry.unlink()
                                    wiped += 1
                                except OSError as exc:
                                    logger.warning(
                                        "Could not delete cached thumbnail " "%s: %s",
                                        entry,
                                        exc,
                                    )
                        logger.info(
                            "Wiped %d cached thumbnail(s) for v2 migration "
                            "(EXIF orientation handling).",
                            wiped,
                        )
                except Exception as exc:
                    logger.warning(
                        "Thumbnail cache wipe (v2 migration) failed: %s",
                        exc,
                    )
                # PRAGMA fires regardless of wipe success: a persistent failure
                # in get_thumbnail_cache_dir would otherwise re-attempt every
                # launch. The wipe is best-effort by design (spec §5).
                conn.execute("PRAGMA user_version = 2")

            if user_version < 3:
                # Writes the pragma for the shot/beat model reorganization
                # whose drop-and-recreate ran up front, in the Phase B
                # storyboard-tables section above.
                conn.execute("PRAGMA user_version = 3")

            if user_version < 4:
                # Spec Phase C1: pre-existing roster rows were all written
                # before subject_type existed. Infer location/prop from
                # the name + description where obvious; everything else
                # stays 'character' and the user corrects it in the UI.
                rows = conn.execute(
                    "SELECT id, name, description FROM storyboard_subjects"
                ).fetchall()
                for r in rows:
                    inferred = infer_subject_type(r["name"], r["description"])
                    if inferred != "character":
                        conn.execute(
                            "UPDATE storyboard_subjects SET subject_type = ? "
                            "WHERE id = ?",
                            (inferred, r["id"]),
                        )
                conn.execute("PRAGMA user_version = 4")

            if user_version < 5:
                # Taste-rating capture: every existing favorite becomes a
                # confirmed judgment so the new tables start consistent
                # with media.is_favorite. (Not a reject: a table made before
                # v6 defaults its old ``passed`` flag to 0; v6 then makes the
                # row ✓.)
                now = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    "INSERT INTO media_judgments "
                    "(file_path, reasons, seen_at, judged_at, confirmed_at) "
                    "SELECT file_path, '[]', ?, ?, ? FROM media "
                    "WHERE is_favorite = 1 "
                    "ON CONFLICT(file_path) DO NOTHING",
                    (now, now, now),
                )
                conn.execute(
                    "INSERT INTO judgment_events "
                    "(file_path, event, created_at) "
                    "SELECT file_path, 'favorite', ? FROM media "
                    "WHERE is_favorite = 1",
                    (now,),
                )
                conn.execute("PRAGMA user_version = 5")

            # Everything above is committed before v6: the v6 backup must
            # see it, and v6 runs as a transaction of its own.
            conn.commit()

            if user_version < 6:
                self._migrate_to_v6(conn)
            if user_version < 7:
                self._migrate_to_v7(conn)
            if user_version < 8:
                self._migrate_to_v8(conn)
            if user_version < 9:
                self._migrate_to_v9(conn)
            self._tombstone_fill = _legacy_tombstone_fill(conn)

    def _migrate_to_v9(self, conn: sqlite3.Connection) -> None:
        """user_version 8 -> 9: drops the storyboard fields nothing reads any
        more (``STORYBOARD_FIELDS_V9``), text in them included. One
        transaction, the version re-read under the write lock.

        On an SQLite that cannot drop a column safely
        (``DROP_COLUMN_MIN_SQLITE``), or when something else in the schema
        names one (DROP COLUMN refuses; the savepoint undoes them all), they
        stay, unread: they are nullable, so nothing has to write them. Any
        other failure rolls back (still version 8) and raises
        ``MigrationError``; the next open retries."""
        dropped = 0
        kept: Optional[str] = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            if int(conn.execute("PRAGMA user_version").fetchone()[0]) >= 9:
                conn.rollback()  # another manager migrated meanwhile
                return
            present = [
                (table, column)
                for table, column in STORYBOARD_FIELDS_V9
                if _has_column(conn, table, column)
            ]
            if present and not _can_drop_columns():
                kept = f"SQLite {sqlite3.sqlite_version} cannot drop them safely"
            elif present:
                conn.execute("SAVEPOINT v9_drop")
                try:
                    for table, column in present:
                        conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
                except sqlite3.OperationalError as exc:
                    if not conn.in_transaction:
                        raise
                    conn.execute("ROLLBACK TO v9_drop")
                    kept = str(exc)
                else:
                    dropped = len(present)
                conn.execute("RELEASE v9_drop")
            conn.execute("PRAGMA user_version = 9")
            conn.commit()
        except Exception as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                logger.exception("Rolling back the failed v9 migration raised")
            raise MigrationError(
                "Metascan could not upgrade its database to version 9 (unused "
                f"storyboard fields): {exc}. Nothing was changed and the "
                "database is still at version 8. To retry, start Metascan "
                "again; if it fails the same way, report this message."
            ) from exc
        if kept is not None:
            logger.warning("The unused storyboard fields stay, unread: %s", kept)
        logger.log(
            logging.INFO if dropped else logging.DEBUG,
            "Database upgraded to version 9 (%d unused storyboard field(s) removed)",
            dropped,
        )

    def _migrate_to_v8(self, conn: sqlite3.Connection) -> None:
        """user_version 7 -> 8: the embedding worker's ``vlm_pending.jsonl``
        (``<db dir>/similarity/``, where ``EmbeddingQueue`` keeps it) becomes
        rows of ``vlm_tag_queue``. ``conn`` must have nothing uncommitted.

        Lines are de-duplicated and only paths that still have a media row
        are queued; a malformed line is skipped. One transaction, the
        version re-read under the write lock. The file is removed after the
        commit. A failure rolls back (still version 7) and raises
        ``MigrationError``; the next open retries. The counts line (never a
        path) is INFO, DEBUG when nothing was queued or dropped."""
        pending = self.db_path / VLM_PENDING_SUBDIR / VLM_PENDING_FILENAME
        queued = dropped = 0
        try:
            conn.execute("BEGIN IMMEDIATE")
            if int(conn.execute("PRAGMA user_version").fetchone()[0]) >= 8:
                conn.rollback()  # another manager migrated meanwhile
                return
            paths: Dict[str, None] = {}
            try:
                text = pending.read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                text = ""
            for raw in text.splitlines():
                line = raw.strip()
                if not line:
                    continue
                try:
                    paths[to_posix_path(json.loads(line)["path"])] = None
                except (ValueError, KeyError, TypeError):
                    dropped += 1
            now = datetime.now(timezone.utc).isoformat()
            for path in paths:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO vlm_tag_queue (file_path, enqueued_at) "
                    "SELECT file_path, ? FROM media WHERE file_path = ?",
                    (now, path),
                )
                if cur.rowcount:
                    queued += 1
                else:
                    dropped += 1
            conn.execute("PRAGMA user_version = 8")
            conn.commit()
        except Exception as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                logger.exception("Rolling back the failed v8 migration raised")
            raise MigrationError(
                "Metascan could not upgrade its database to version 8 (the "
                f"durable VLM tag queue): {exc}. Nothing was changed and the "
                "database is still at version 7. To retry, start Metascan "
                "again; if it fails the same way, report this message."
            ) from exc
        try:
            pending.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Could not remove the imported %s", VLM_PENDING_FILENAME)
        logger.log(
            logging.INFO if queued or dropped else logging.DEBUG,
            "Database upgraded to version 8 (durable VLM tag queue): "
            "%d pending tag(s) imported, %d line(s) dropped (duplicate, "
            "malformed or no longer in the library)",
            queued,
            dropped,
        )

    def _migrate_to_v7(self, conn: sqlite3.Connection) -> None:
        """user_version 6 -> 7: live files on a deleted file's path are
        embedded again, and the marks made before it are not evidence.
        ``conn`` must have nothing uncommitted.

        ``FaissIndexManager.add`` used to keep a path's first vector, so a
        file that landed on a deleted file's path kept the deleted file's
        row while its ``media_hashes`` row said it was embedded, and no
        incremental build looked at it again. Every live path that also has
        a tombstone (it had another life) gets ``has_embedding = 0`` --
        an unreadable file's -1 too, so it is retried -- and the next
        incremental build re-embeds it, overwriting the row. A path whose
        earlier file left no tombstone cannot be told apart, so every other
        ``has_embedding = 1`` row loses its ``embedding_updated_at``: a
        mark with no time is no evidence (``_write_tombstones`` writes such
        a tombstone ``embedded_model`` NULL: the old guards, no capture),
        and the fixed worker's marks carry a time again. It only resets
        flags and times, so there is no backup; one transaction, the
        version re-read under the write lock (a concurrent open migrates
        once). The counts line (never a path) is INFO, DEBUG when both are
        zero. A failure rolls it back (still version 6) and raises
        ``MigrationError``; the next open retries."""
        try:
            conn.execute("BEGIN IMMEDIATE")
            if int(conn.execute("PRAGMA user_version").fetchone()[0]) >= 7:
                conn.rollback()  # another manager migrated meanwhile
                return
            reset = conn.execute(
                "UPDATE media_hashes SET has_embedding = 0 "
                "WHERE has_embedding != 0 "
                "AND file_path IN (SELECT file_path FROM media_tombstones) "
                "AND file_path IN (SELECT file_path FROM media)"
            ).rowcount
            untimed = conn.execute(
                "UPDATE media_hashes SET embedding_updated_at = NULL "
                "WHERE has_embedding = 1 AND embedding_updated_at IS NOT NULL"
            ).rowcount
            conn.execute("PRAGMA user_version = 7")
            conn.commit()
        except Exception as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                logger.exception("Rolling back the failed v7 migration raised")
            raise MigrationError(
                "Metascan could not upgrade its database to version 7 (files "
                f"on a deleted file's path are embedded again): {exc}. Nothing "
                "was changed and the database is still at version 6. To "
                "retry, start Metascan again; if it fails the same way, "
                "report this message."
            ) from exc
        logger.log(
            logging.INFO if reset or untimed else logging.DEBUG,
            "Database upgraded to version 7 (stale CLIP rows on reused paths): "
            "%d live file(s) on a deleted file's path will be embedded again "
            "by the next index build; %d earlier mark(s) are no evidence for "
            "a deleted file's vector",
            reset,
            untimed,
        )

    def _migrate_to_v6(self, conn: sqlite3.Connection) -> None:
        """user_version 5 -> 6: today's ratings become pass / fail grades
        (spec docs/superpowers/specs/2026-10-24-pass-fail-grades-design.md,
        "Migration"). ``conn`` must have nothing uncommitted.

        ``backup_before_v6`` first, then ONE transaction: a favorite gets
        grade 'pass' (one with no judgment row gets a row, its seen_at /
        judged_at / confirmed_at the migration time); the old
        ``passed = 1`` -- a *reject* -- gets 'fail'; every other row NULL
        (seen-only rows stay seen-only). Tombstones the same way. Every
        tombstone embedding is copied into ``tombstone_vectors`` under its
        ``embedding_model``, and every tombstone of a scorecard image gets
        its lineage's ``t2i.scorecard_id`` in ``scorecard_id`` (what the
        scorecard results select deleted images by). Where an item is
        both favorite and passed, ★
        wins, as v5 read it (``_read_judgment``, the taste labels).
        Reasons, seen_at / judged_at / confirmed_at and ``is_favorite``
        are not touched, and no event is written: a synthetic event would
        become the newest verdict event, erase its score_shown halving and
        trip the retrain count at once. Then both ``passed`` columns are
        dropped, so nothing can read the old reject flag as a grade again
        -- on an SQLite older than ``DROP_COLUMN_MIN_SQLITE`` they stay,
        never read (``_legacy_tombstone_fill``); the backup keeps them
        either way. The drops run in a savepoint: DROP COLUMN refuses a
        column something else in the schema still names (a view, a
        trigger, an index), and that refusal would come back on every
        start, so it undoes both drops instead, keeps the columns (unread,
        as on an old SQLite), logs a WARNING and lets the upgrade complete.
        A table made by this code never had the column (a database older
        than v5 upgraded now): it has no reject to map.

        On any other failure none of this is written (user_version stays
        5, the columns are back) and ``MigrationError`` is raised; the next
        open retries. Once the rollback is confirmed (``_roll_back_v6``) the
        attempt's backup is deleted -- the database still matches it -- so
        a failure that repeats never piles up copies; an unconfirmed one
        keeps it and the message names it. Concurrent managers are safe:
        the version is re-read under the write lock, and
        ``backup_before_v6`` takes one backup at a time."""
        now = datetime.now(timezone.utc)
        backup = backup_before_v6(self.db_file, now)
        ts = now.isoformat()
        can_drop = _can_drop_columns()
        legacy: List[str] = []
        dropped = 0
        drop_error: Optional[sqlite3.OperationalError] = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            if int(conn.execute("PRAGMA user_version").fetchone()[0]) >= 6:
                conn.rollback()  # another manager migrated meanwhile
                return
            legacy = [
                table
                for table in ("media_judgments", "media_tombstones")
                if _has_column(conn, table, "passed")
            ]

            def reject(table: str) -> str:
                return "WHEN passed != 0 THEN 'fail' " if table in legacy else ""

            # Favorites are read from the covering summary index (the
            # ``data`` blob sits before ``is_favorite`` in the row).
            conn.execute(
                "UPDATE media_judgments SET grade = CASE "
                "WHEN file_path IN "
                "(SELECT file_path FROM media WHERE is_favorite != 0) "
                f"THEN 'pass' {reject('media_judgments')}ELSE NULL END"
            )
            created = conn.execute(
                "INSERT INTO media_judgments (file_path, reasons, "
                "seen_at, judged_at, confirmed_at, grade) "
                "SELECT file_path, '[]', ?, ?, ?, 'pass' FROM media "
                "WHERE is_favorite != 0 ON CONFLICT(file_path) DO NOTHING",
                (ts, ts, ts),
            ).rowcount
            conn.execute(
                "UPDATE media_tombstones SET grade = CASE "
                "WHEN is_favorite != 0 THEN 'pass' "
                f"{reject('media_tombstones')}ELSE NULL END"
            )
            # The scorecard of each deleted T2I image, from its lineage (new
            # tombstones get it at deletion). The CASE keeps json_type off
            # a lineage that is not JSON; a non-text id is no scorecard.
            conn.execute(
                "UPDATE media_tombstones "
                "SET scorecard_id = json_extract(lineage, '$.t2i.scorecard_id') "
                "WHERE lineage IS NOT NULL AND scorecard_id IS NULL "
                "AND (CASE WHEN json_valid(lineage) "
                "THEN json_type(lineage, '$.t2i.scorecard_id') END) = 'text'"
            )
            vectors = conn.execute(
                "INSERT OR IGNORE INTO tombstone_vectors "
                "(tombstone_id, model_key, embedding, created_at) "
                "SELECT id, embedding_model, embedding, ? FROM media_tombstones "
                "WHERE embedding IS NOT NULL AND embedding_model IS NOT NULL",
                (ts,),
            ).rowcount
            # The old reject flag has been read for the last time.
            if can_drop and legacy:
                conn.execute("SAVEPOINT v6_drop_passed")
                try:
                    for table in legacy:
                        conn.execute(f"ALTER TABLE {table} DROP COLUMN passed")
                except sqlite3.OperationalError as exc:
                    if not conn.in_transaction:
                        raise  # it took the transaction with it: fail the upgrade
                    conn.execute("ROLLBACK TO v6_drop_passed")
                    drop_error = exc
                else:
                    dropped = len(legacy)
                conn.execute("RELEASE v6_drop_passed")
            conn.execute("PRAGMA user_version = 6")
            counts = self._v6_counts(conn)
            conn.commit()
        except Exception as exc:
            # Once the rollback is confirmed the database matches this
            # attempt's backup again, so the backup goes: the next start
            # takes its own (a cause that repeats would otherwise add a full
            # copy every time). Unconfirmed, it is the copy to keep.
            rolled_back = self._roll_back_v6(conn)
            if backup is not None and rolled_back and _discard_backup(backup):
                backup = None
            at_backup = (
                f" The backup taken just before is at {backup}." if backup else ""
            )
            raise MigrationError(
                "Metascan could not upgrade its database to version 6 "
                f"(pass/fail grades): {exc}. The upgrade was rolled back, so "
                "your ratings are unchanged and the database is still at "
                f"version 5.{at_backup} To retry, start Metascan again; if it "
                "fails the same way, keep the database"
                f"{' and the backup' if backup else ''} and report this message."
            ) from exc
        numbers = (
            counts["pass"],
            created,
            counts["fail"],
            counts["tomb_pass"],
            counts["tomb_fail"],
            vectors,
            dropped,
        )
        # All zeros on a new database: nothing to announce.
        logger.log(
            logging.INFO if any(numbers) else logging.DEBUG,
            "Database upgraded to version 6 (pass/fail grades): favorites -> "
            "pass %d (judgment rows created %d), rejects -> fail %d, "
            "tombstones -> pass %d / fail %d, tombstone vectors copied %d, "
            "old reject columns dropped %d",
            *numbers,
        )
        if drop_error is not None:
            logger.warning(
                "Could not drop the old reject columns (%s): they stay in %s, "
                "never read",
                drop_error,
                ", ".join(legacy),
            )
        if legacy and not can_drop:
            logger.info(
                "SQLite %s cannot drop a column safely (%s or newer can): the "
                "old reject columns stay in %s, never read",
                sqlite3.sqlite_version,
                ".".join(str(n) for n in DROP_COLUMN_MIN_SQLITE),
                ", ".join(legacy),
            )

    @staticmethod
    def _roll_back_v6(conn: sqlite3.Connection) -> bool:
        """Roll a failed v6 attempt back. True once the database reads as
        version 5 again: it then matches the backup taken before it."""
        try:
            conn.rollback()
            return int(conn.execute("PRAGMA user_version").fetchone()[0]) < 6
        except sqlite3.Error:
            # Closing the connection discards the transaction anyway.
            logger.exception("Rolling back the failed v6 migration raised")
            return False

    @staticmethod
    def _v6_counts(conn: sqlite3.Connection) -> Dict[str, int]:
        """Grades by kind after the v6 mapping (counts only, for the log)."""
        row = conn.execute(
            "SELECT "
            "(SELECT COUNT(*) FROM media_judgments WHERE grade = 'pass'), "
            "(SELECT COUNT(*) FROM media_judgments WHERE grade = 'fail'), "
            "(SELECT COUNT(*) FROM media_tombstones WHERE grade = 'pass'), "
            "(SELECT COUNT(*) FROM media_tombstones WHERE grade = 'fail')"
        ).fetchone()
        return {
            "pass": int(row[0]),
            "fail": int(row[1]),
            "tomb_pass": int(row[2]),
            "tomb_fail": int(row[3]),
        }

    @contextmanager
    def _get_connection(self):  # type: ignore[no-untyped-def]
        conn = sqlite3.connect(str(self.db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")  # Better concurrency
        try:
            yield conn
        finally:
            conn.close()

    def close(self) -> None:
        pass

    @contextmanager
    def batch_writer(self):  # type: ignore[no-untyped-def]
        with self.lock:
            with self._get_connection() as conn:
                try:
                    yield conn
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    logger.error(f"Batch write failed: {e}")
                    raise

    def _existing_media_paths(
        self, conn: sqlite3.Connection, paths: Sequence[str]
    ) -> Set[str]:
        found: Set[str] = set()
        uniq = list(dict.fromkeys(paths))
        for i in range(0, len(uniq), _MOVE_IN_CHUNK):
            chunk = uniq[i : i + _MOVE_IN_CHUNK]
            marks = ",".join("?" * len(chunk))
            found.update(
                r[0]
                for r in conn.execute(
                    f"SELECT file_path FROM media WHERE file_path IN ({marks})",
                    chunk,
                )
            )
        return found

    def _lineage_paths(
        self, conn: sqlite3.Connection, paths: Sequence[str]
    ) -> Set[str]:
        """Paths that already hold a T2I / I2V lineage row or an upscale record
        (each keys ``file_path`` UNIQUE with no FK, so a dangling row can sit
        on a path that has no media row)."""
        found: Set[str] = set()
        uniq = list(dict.fromkeys(paths))
        for i in range(0, len(uniq), _MOVE_IN_CHUNK):
            chunk = uniq[i : i + _MOVE_IN_CHUNK]
            marks = ",".join("?" * len(chunk))
            for table in ("t2i_images", "i2v_videos", "upscale_records"):
                found.update(
                    r[0]
                    for r in conn.execute(
                        f"SELECT file_path FROM {table} "
                        f"WHERE file_path IN ({marks})",
                        chunk,
                    )
                )
        return found

    def move_media_batch_applied(
        self, pairs: Sequence[Tuple[str, str]]
    ) -> List[Tuple[str, str]]:
        """Move media rows ``(old, new)`` (stored POSIX paths) and everything
        attached to them, in ONE transaction; returns the pairs applied.

        Skipped: a pair whose source has no row, whose target already has a
        media row (or a T2I / I2V lineage row), a repeated source or target,
        old == new, and a cycle (a <-> b) that cannot be ordered. A chain
        (a -> b, b -> c) is applied in the order that works (b -> c first).
        Foreign keys stay ON but are deferred: the parent and the children
        are updated by hand (no ON UPDATE clause) and checked at commit, so
        any failure rolls the whole batch back. Tombstones are history and
        are untouched; ``judgment_events`` is re-keyed."""
        cleaned: List[Tuple[str, str]] = []
        seen_src: Set[str] = set()
        seen_dst: Set[str] = set()
        for old, new in pairs:
            if old == new or old in seen_src or new in seen_dst:
                continue
            seen_src.add(old)
            seen_dst.add(new)
            cleaned.append((old, new))
        if not cleaned:
            return []
        with self.lock, self._get_connection() as conn:
            # The write lock first, then the plan: a row that appears between
            # the checks and the update skips its pair instead of failing the
            # commit's foreign-key check and rolling the whole batch back.
            try:
                conn.execute("BEGIN IMMEDIATE")
                plan = self._move_rows(conn, cleaned)
                if not plan:
                    conn.rollback()
                    return []
                conn.commit()
            except Exception as e:
                conn.rollback()
                logger.error(f"Move of {len(cleaned)} media rows failed: {e}")
                raise
            return plan

    def _move_rows(
        self, conn: sqlite3.Connection, cleaned: Sequence[Tuple[str, str]]
    ) -> List[Tuple[str, str]]:
        """Inside a write transaction the caller holds: plan ``cleaned`` (see
        ``move_media_batch_applied`` for what is skipped), apply it to every
        table in ``MOVE_PATH_COLUMNS`` and queue the FAISS renames. Returns
        the pairs applied."""
        occupied = self._existing_media_paths(
            conn, [p for pair in cleaned for p in pair]
        )
        lineage = self._lineage_paths(conn, [new for _, new in cleaned])
        todo = [(o, n) for o, n in cleaned if o in occupied and n not in lineage]
        plan: List[Tuple[str, str]] = []
        progressed = True
        while todo and progressed:
            progressed = False
            rest = []
            for o, n in todo:
                if n in occupied:
                    rest.append((o, n))
                    continue
                occupied.discard(o)
                occupied.add(n)
                plan.append((o, n))
                progressed = True
            todo = rest
        if not plan:
            return []
        conn.execute("PRAGMA defer_foreign_keys = ON")
        conn.executemany(
            "UPDATE media SET file_path = ?, data = CASE WHEN "
            "json_valid(data) AND json_type(data, '$.file_path') "
            "IS NOT NULL THEN json_set(data, '$.file_path', ?) "
            "ELSE data END WHERE file_path = ?",
            [(n, n, o) for o, n in plan],
        )
        for table, column in MOVE_PATH_COLUMNS[1:]:
            conn.executemany(
                f"UPDATE {table} SET {column} = ? WHERE {column} = ?",
                [(n, o) for o, n in plan],
            )
        self._queue_faiss_renames(conn, plan)
        return plan

    @staticmethod
    def _queue_faiss_renames(
        conn: sqlite3.Connection, plan: Sequence[Tuple[str, str]]
    ) -> None:
        """Record ``plan`` (applied moves, in order) in
        ``faiss_pending_renames``, inside the move's transaction. A chain
        collapses: a pending a -> b meets b -> c and becomes a -> c (the old
        row, a, is the one in the index), and a pending row that ends where
        it started is dropped. A source that is already pending keeps its
        first target (the file now there is not the one the row belongs to)."""
        for old, new in plan:
            pending_here = conn.execute(
                "SELECT new_path FROM faiss_pending_renames WHERE old_path = ?",
                (old,),
            ).fetchone()
            chained = [
                r[0]
                for r in conn.execute(
                    "SELECT old_path FROM faiss_pending_renames WHERE new_path = ?",
                    (old,),
                ).fetchall()
            ]
            if not chained:
                if pending_here is not None:
                    # ``old`` is the index row of the file that moved off it
                    # (pending), yet the file here now moves too: which
                    # file's vector the row holds is unknown. Neither file
                    # may take it; both are embedded again.
                    conn.execute(
                        "DELETE FROM faiss_pending_renames WHERE old_path = ?",
                        (old,),
                    )
                    DatabaseManager._reset_embedded(conn, [str(pending_here[0]), new])
                else:
                    conn.execute(
                        "INSERT INTO faiss_pending_renames "
                        "(old_path, new_path) VALUES (?, ?)",
                        (old, new),
                    )
                continue
            for first in chained:
                if first == new:
                    conn.execute(
                        "DELETE FROM faiss_pending_renames WHERE old_path = ?",
                        (first,),
                    )
                else:
                    conn.execute(
                        "UPDATE faiss_pending_renames SET new_path = ? "
                        "WHERE old_path = ?",
                        (new, first),
                    )

    @staticmethod
    def _reset_embedded(conn: sqlite3.Connection, posix_paths: Sequence[str]) -> None:
        """Mark files not embedded (as ``clear_embeddings`` does), so the
        next build embeds them; they never read a row by their path."""
        conn.executemany(
            "UPDATE media_hashes SET has_embedding = 0, clip_model = NULL, "
            "embedding_updated_at = NULL WHERE file_path = ?",
            [(p,) for p in posix_paths],
        )

    def reset_embedded(self, file_paths: Sequence[str]) -> None:
        """``_reset_embedded`` for stored POSIX paths, in one transaction."""
        if not file_paths:
            return
        with self.lock, self._get_connection() as conn:
            self._reset_embedded(conn, file_paths)
            conn.commit()

    def drop_pending_rename_from(self, file_path: str) -> bool:
        """The embedding worker is about to write ``file_path``'s FAISS row
        (stored POSIX path). When a rename is pending *from* it, the row no
        longer belongs to the file that moved: drop the rename and mark that
        file not embedded, so it is embedded again rather than given the
        vector of the file now at this path. True when a row was dropped."""
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT new_path FROM faiss_pending_renames WHERE old_path = ?",
                (file_path,),
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                "DELETE FROM faiss_pending_renames WHERE old_path = ?", (file_path,)
            )
            self._reset_embedded(conn, [str(row[0])])
            conn.commit()
            return True

    def drop_pending_renames_from(self, file_paths: Sequence[str]) -> int:
        """``drop_pending_rename_from`` for a batch of stored POSIX paths, in
        one transaction. Returns how many renames were dropped."""
        if not file_paths:
            return 0
        dropped: List[str] = []
        with self.lock, self._get_connection() as conn:
            for path in dict.fromkeys(file_paths):
                row = conn.execute(
                    "SELECT new_path FROM faiss_pending_renames WHERE old_path = ?",
                    (path,),
                ).fetchone()
                if row is None:
                    continue
                conn.execute(
                    "DELETE FROM faiss_pending_renames WHERE old_path = ?", (path,)
                )
                dropped.append(str(row[0]))
            if dropped:
                self._reset_embedded(conn, dropped)
                conn.commit()
        return len(dropped)

    def list_faiss_pending_renames(self) -> List[Tuple[str, str]]:
        """Pending FAISS renames ``(old, new)`` (stored POSIX paths)."""
        with self.lock, self._get_connection() as conn:
            return [
                (r[0], r[1])
                for r in conn.execute(
                    "SELECT old_path, new_path FROM faiss_pending_renames "
                    "ORDER BY created_at, rowid"
                ).fetchall()
            ]

    def clear_faiss_pending_renames(self, pairs: Sequence[Tuple[str, str]]) -> int:
        """Drop the pending rows exactly equal to ``pairs``: a row a later
        move re-pointed while the rename ran stays."""
        cleared = 0
        with self.lock, self._get_connection() as conn:
            for old, new in pairs:
                cur = conn.execute(
                    "DELETE FROM faiss_pending_renames "
                    "WHERE old_path = ? AND new_path = ?",
                    (old, new),
                )
                cleared += max(cur.rowcount, 0)
            conn.commit()
        return cleared

    def embedded_paths(self, file_paths: Sequence[str]) -> Set[str]:
        """Of the stored POSIX ``file_paths``, those whose ``media_hashes``
        row says the file is embedded (``has_embedding = 1``)."""
        found: Set[str] = set()
        paths = list(dict.fromkeys(file_paths))
        with self.lock, self._get_connection() as conn:
            for start in range(0, len(paths), 500):
                chunk = paths[start : start + 500]
                marks = ",".join("?" * len(chunk))
                found.update(
                    r[0]
                    for r in conn.execute(
                        f"SELECT file_path FROM media_hashes "
                        f"WHERE has_embedding = 1 AND file_path IN ({marks})",
                        chunk,
                    )
                )
        return found

    def move_media_batch(self, pairs: Sequence[Tuple[str, str]]) -> int:
        """``move_media_batch_applied``'s count."""
        return len(self.move_media_batch_applied(pairs))

    # True upsert — preserves the row's original ``created_at`` on rescan.
    # ``INSERT OR REPLACE`` is DELETE+INSERT under the hood, which fires the
    # ``DEFAULT CURRENT_TIMESTAMP`` every time, making ``created_at`` track
    # the most recent rescan rather than the first ingest. Smart folders
    # keying off "Added" need that first-ingest semantic.
    #
    # It also never changes an existing row's ★: ``Media.is_favorite``
    # defaults to False, so re-ingesting a path (a rescan, ``ingest_file``)
    # used to clear a favorite with no event. Only the ★ paths
    # (``set_favorite`` and friends) change it; a new row takes the
    # caller's value.
    _MEDIA_UPSERT_SQL = """
        INSERT INTO media (
            file_path, data, is_favorite, playback_speed,
            width, height, file_size, frame_rate, duration, modified_at,
            camera_make, camera_model, lens_model, datetime_original,
            gps_latitude, gps_longitude, gps_altitude, orientation,
            photo_exposure,
            updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(file_path) DO UPDATE SET
            data = excluded.data,
            is_favorite = media.is_favorite,
            playback_speed = excluded.playback_speed,
            width = excluded.width,
            height = excluded.height,
            file_size = excluded.file_size,
            frame_rate = excluded.frame_rate,
            duration = excluded.duration,
            modified_at = excluded.modified_at,
            camera_make = excluded.camera_make,
            camera_model = excluded.camera_model,
            lens_model = excluded.lens_model,
            datetime_original = excluded.datetime_original,
            gps_latitude = excluded.gps_latitude,
            gps_longitude = excluded.gps_longitude,
            gps_altitude = excluded.gps_altitude,
            orientation = excluded.orientation,
            photo_exposure = excluded.photo_exposure,
            updated_at = CURRENT_TIMESTAMP
    """

    @staticmethod
    def _media_upsert_params(media: Media, posix_path: str) -> tuple:
        import json as _json

        expo_json = None
        if media.photo_exposure is not None:
            expo_json = _json.dumps(
                {
                    "shutter_speed": media.photo_exposure.shutter_speed,
                    "aperture": media.photo_exposure.aperture,
                    "iso": media.photo_exposure.iso,
                    "flash": media.photo_exposure.flash,
                    "focal_length": media.photo_exposure.focal_length,
                    "focal_length_35mm": media.photo_exposure.focal_length_35mm,
                }
            )
        return (
            posix_path,
            media.to_json(),  # type: ignore[attr-defined]
            1 if media.is_favorite else 0,
            media.playback_speed,
            media.width,
            media.height,
            media.file_size,
            media.frame_rate,
            media.duration,
            media.modified_at.isoformat() if media.modified_at else None,
            media.camera_make,
            media.camera_model,
            media.lens_model,
            media.datetime_original.isoformat() if media.datetime_original else None,
            media.gps_latitude,
            media.gps_longitude,
            media.gps_altitude,
            media.orientation,
            expo_json,
        )

    def save_media(self, media: Media) -> bool:
        try:
            with self.lock:
                with self._get_connection() as conn:
                    # Convert file_path to POSIX format for storage
                    posix_path = to_posix_path(media.file_path)
                    conn.execute(
                        self._MEDIA_UPSERT_SQL,
                        self._media_upsert_params(media, posix_path),
                    )

                    self._update_indices(conn, media)
                    conn.commit()
                    return True
        except Exception as e:
            logger.error(f"Failed to save media {media.file_path}: {e}")
            return False

    # ------------------------------------------------------------------
    # Saved-prompt CRUD (Prompt Playground — side-channel, never touches
    # the inverted `indices` table).
    # ------------------------------------------------------------------

    def save_prompt(
        self,
        *,
        file_path: str,
        name: str,
        prompt: str,
        target_model: str,
        architecture: str,
        styles: List[str],
        temperature: Optional[float],
        max_tokens: Optional[int],
        source_prompt: Optional[str],
        mode: str,
        negative: Optional[str],
        vlm_model_id: Optional[str],
    ) -> int:
        """Insert a saved prompt; return its new auto-incremented id."""
        import json as _json

        with self.lock:
            with self._get_connection() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO saved_prompts (
                        file_path, name, prompt, negative,
                        target_model, architecture, styles,
                        temperature, max_tokens, source_prompt,
                        mode, vlm_model_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        file_path,
                        name,
                        prompt,
                        negative,
                        target_model,
                        architecture,
                        _json.dumps(list(styles)),
                        temperature,
                        max_tokens,
                        source_prompt,
                        mode,
                        vlm_model_id,
                    ),
                )
                conn.commit()
                return int(cur.lastrowid)

    def list_saved_prompts(self, file_path: str) -> List[Dict[str, Any]]:
        """All saved prompts for a media file_path, newest first."""
        import json as _json

        with self.lock:
            with self._get_connection() as conn:
                rows = conn.execute(
                    "SELECT * FROM saved_prompts WHERE file_path=? " "ORDER BY id DESC",
                    (file_path,),
                ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["styles"] = _json.loads(d["styles"]) if d.get("styles") else []
            except (TypeError, ValueError):
                d["styles"] = []
            out.append(d)
        return out

    def get_saved_prompt(self, prompt_id: int) -> Optional[Dict[str, Any]]:
        """Fetch a single saved prompt by id, or None if not found."""
        import json as _json

        with self.lock:
            with self._get_connection() as conn:
                row = conn.execute(
                    "SELECT * FROM saved_prompts WHERE id=?", (prompt_id,)
                ).fetchone()
        if row is None:
            return None
        d = dict(row)
        try:
            d["styles"] = _json.loads(d["styles"]) if d.get("styles") else []
        except (TypeError, ValueError):
            d["styles"] = []
        return d

    def delete_saved_prompt(self, prompt_id: int) -> bool:
        """Delete a saved prompt by id. Return True if deleted, False if missing."""
        with self.lock:
            with self._get_connection() as conn:
                cur = conn.execute("DELETE FROM saved_prompts WHERE id=?", (prompt_id,))
                conn.commit()
                return int(cur.rowcount) > 0

    def search_saved_prompts(
        self,
        folder_id: Optional[str],
        target_model: Optional[str],
        name: Optional[str],
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Search the saved_prompts table by optional folder / model / name.

        When ``folder_id`` is supplied, the folder must be ``kind='manual'`` —
        smart folders raise ``ValueError`` because their membership rule
        engine lives in the frontend (Pinia store) and would need a Python
        port before this method could resolve them. The companion
        ``POST /api/prompt/search`` route catches the ValueError and
        returns 400.

        Returns rows in the same dict shape as ``list_saved_prompts`` so
        ``SavedPromptOut`` Pydantic parsing works unchanged (styles
        deserialized from JSON string to Python list).
        """
        import json as _json

        # Hard cap to match the API contract.
        capped_limit = max(1, min(limit, 500))

        with self.lock:
            with self._get_connection() as conn:
                if folder_id is not None:
                    row = conn.execute(
                        "SELECT kind FROM folders WHERE id = ?", (folder_id,)
                    ).fetchone()
                    if row is None:
                        raise ValueError(f"folder not found: {folder_id}")
                    if row["kind"] == "smart":
                        raise ValueError(
                            f"smart folders are not supported by search_saved_prompts "
                            f"(folder_id={folder_id}); manual folders only"
                        )

                sql_parts = ["SELECT saved_prompts.* FROM saved_prompts"]
                params: List[Any] = []
                wheres: List[str] = []

                if folder_id is not None:
                    sql_parts.append("JOIN folder_items USING (file_path)")
                    wheres.append("folder_items.folder_id = ?")
                    params.append(folder_id)

                if target_model is not None:
                    wheres.append("saved_prompts.target_model = ?")
                    params.append(target_model)

                if name is not None:
                    wheres.append("saved_prompts.name = ?")
                    params.append(name)

                if wheres:
                    sql_parts.append("WHERE " + " AND ".join(wheres))

                sql_parts.append("ORDER BY saved_prompts.created_at DESC")
                sql_parts.append("LIMIT ?")
                params.append(capped_limit)

                sql = " ".join(sql_parts)
                rows = conn.execute(sql, params).fetchall()

        # Mirror list_saved_prompts row shape: deserialize styles JSON
        # for caller convenience. (See list_saved_prompts in this file
        # for the canonical row-shaping logic.)
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            styles_raw = d.get("styles") or "[]"
            try:
                d["styles"] = _json.loads(styles_raw)
            except (ValueError, TypeError):
                d["styles"] = []
            out.append(d)
        return out

    # ---- ComfyUI workflow presets ---------------------------------------

    _JOB_UPDATABLE: ClassVar[frozenset] = frozenset(
        {"state", "comfy_prompt_id", "error", "started_at", "finished_at"}
    )

    # NOTE: the lock attribute is `self.lock` (database_sqlite.py:49), and the
    # established pattern is `with self.lock:` wrapping `with
    # self._get_connection() as conn:`. The combined form below is equivalent.

    def create_workflow_preset(
        self,
        name: str,
        kind: str,
        workflow_json: str,
        bindings: str,
        video_target: Optional[str] = None,
        video_mode: Optional[str] = None,
    ) -> int:
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO workflow_presets (name, kind, workflow_json, "
                "bindings, video_target, video_mode) VALUES (?, ?, ?, ?, ?, ?)",
                (name, kind, workflow_json, bindings, video_target, video_mode),
            )
            conn.commit()
            return int(cur.lastrowid)

    def get_workflow_preset(self, preset_id: int) -> Optional[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM workflow_presets WHERE id = ?", (preset_id,)
            ).fetchone()
            return dict(row) if row else None

    def give_storyboards_a_workflow(self) -> None:
        """Storyboards without a video workflow get the newest one that fits
        them, one made for their mode first."""
        with self.lock, self._get_connection() as conn:
            conn.execute(
                "UPDATE storyboards SET video_preset_id = ("
                "SELECT p.id FROM workflow_presets p WHERE p.kind = 'ref2v' "
                "AND COALESCE(p.video_target, storyboards.video_target) "
                "IS storyboards.video_target "
                "AND COALESCE(p.video_mode, storyboards.video_mode) "
                "IS storyboards.video_mode "
                "ORDER BY p.video_mode IS NULL, p.id DESC LIMIT 1) "
                "WHERE video_preset_id IS NULL AND video_target IS NOT NULL"
            )
            conn.commit()

    def list_workflow_presets(self) -> List[Dict[str, Any]]:
        """Summary rows. Omits workflow_json — the graphs are large and no
        list view needs them."""
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT id, name, kind, bindings, video_target, video_mode, "
                "created_at, updated_at FROM workflow_presets ORDER BY id"
            ).fetchall()
            return [dict(r) for r in rows]

    def update_workflow_preset_workflow(
        self, preset_id: int, workflow_json: str, bindings: str
    ) -> bool:
        """Replace a preset's graph (and its bindings snapshot) in place.

        The id -- and with it every config slot and generation_jobs row
        pointing at the preset -- is preserved, which is the point of
        updating rather than delete + re-register (delete is refused
        outright once jobs reference the preset). Name, kind and the
        dialect tag are deliberately not updatable here. Returns False
        when no such preset exists.
        """
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "UPDATE workflow_presets SET workflow_json = ?, bindings = ?, "
                "updated_at = datetime('now') WHERE id = ?",
                (workflow_json, bindings, preset_id),
            )
            conn.commit()
            return int(cur.rowcount) > 0

    def delete_workflow_preset(self, preset_id: int) -> bool:
        """Delete a preset.

        Raises ``sqlite3.IntegrityError`` when generation_jobs rows still
        reference it: ``generation_jobs.preset_id`` is NOT NULL with no
        ``ON DELETE`` clause and ``PRAGMA foreign_keys = ON``. That is
        deliberate — cascading would silently destroy job history, and
        making the column nullable would orphan it. Callers should report
        the conflict; see ``count_jobs_for_preset``.
        """
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "DELETE FROM workflow_presets WHERE id = ?", (preset_id,)
            )
            conn.commit()
            return int(cur.rowcount) > 0

    def count_jobs_for_preset(self, preset_id: int) -> int:
        """How many generation_jobs rows reference a preset."""
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM generation_jobs WHERE preset_id = ?",
                (preset_id,),
            ).fetchone()
            return int(row["n"]) if row else 0

    # ---- Upscaling ------------------------------------------------------
    #
    # Paths are stored POSIX. The file work and its ordering live in
    # metascan/core/upscale_store.py.

    _UPSCALE_STAT_COLUMNS: ClassVar[Tuple[str, ...]] = (
        "width",
        "height",
        "file_size",
        "frame_rate",
        "duration",
        "modified_at",
    )
    _UPSCALE_STAT_BLOB_KEYS: ClassVar[Tuple[str, ...]] = (
        "width",
        "height",
        "file_size",
        "format",
        "modified_at",
        "frame_rate",
        "duration",
        "video_length",
    )

    def upscale_record(self, file_path: str) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM upscale_records WHERE file_path = ?", (file_path,)
            ).fetchone()
        return dict(row) if row else None

    def list_upscale_records(self) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute("SELECT * FROM upscale_records").fetchall()
        return [dict(r) for r in rows]

    def repoint_upscale_original(self, file_path: str, original_path: str) -> None:
        with self.lock, self._get_connection() as conn:
            conn.execute(
                "UPDATE upscale_records SET original_path = ? WHERE file_path = ?",
                (original_path, file_path),
            )
            conn.commit()

    def upscale_records_without_media(self) -> List[Dict[str, Any]]:
        """Records whose media row is gone (a storyboard purge, a delete that
        does not pass ``release_upscale``, a file removed by hand)."""
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT r.* FROM upscale_records r LEFT JOIN media m "
                "ON m.file_path = r.file_path WHERE m.file_path IS NULL"
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_upscale_record(self, file_path: str) -> None:
        with self.lock, self._get_connection() as conn:
            conn.execute(
                "DELETE FROM upscale_records WHERE file_path = ?", (file_path,)
            )
            conn.commit()

    def add_upscale_candidate(self, **fields: Any) -> int:
        """One finished candidate; ``file_path`` is UNIQUE, so recording the
        same file twice (a restart's sweep) keeps the first row."""
        columns = list(fields)
        marks = ", ".join("?" * len(columns))
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                f"INSERT OR IGNORE INTO upscale_candidates ({', '.join(columns)}) "
                f"VALUES ({marks})",
                [fields[c] for c in columns],
            )
            conn.commit()
            return int(cur.lastrowid or 0)

    def get_upscale_candidate(self, candidate_id: int) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM upscale_candidates WHERE id = ?", (candidate_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_upscale_candidates(self, source_path: str) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM upscale_candidates WHERE source_path = ? "
                "ORDER BY id DESC",
                (source_path,),
            ).fetchall()
        return [dict(r) for r in rows]

    def t2i_loras_for_path(self, file_path: str) -> Optional[List[Dict[str, Any]]]:
        """The LoRA stack a T2I image was generated with, exactly as it was
        sent (``[{name, strength}]``, file names with their extension), or
        None when the path is no T2I image. Metadata parsing drops the
        extension, so the upscale dialog prefers this."""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT loras FROM t2i_images WHERE file_path = ? LIMIT 1",
                (file_path,),
            ).fetchone()
        if row is None:
            return None
        try:
            raw = json.loads(row["loras"] or "[]")
        except (TypeError, ValueError):
            return []
        out: List[Dict[str, Any]] = []
        for entry in raw if isinstance(raw, list) else []:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                continue
            strength = entry.get("strength")
            out.append(
                {
                    "name": entry["name"],
                    "strength": (
                        float(strength) if isinstance(strength, (int, float)) else 1.0
                    ),
                }
            )
        return out

    def i2v_generation_for_path(self, file_path: str) -> Optional[Dict[str, Any]]:
        """What an I2V clip was rendered with, for the upscale dialog's
        pre-fill: ``{prompt, seed, loras, workflow}`` (the prompt sent, the
        seed, the LoRA stack exactly as sent, and the preset's API graph,
        None when the preset is gone or unreadable), or None when the path
        is no I2V clip. A MiniMax refine needs the clip's own prompt, model
        and LoRAs, and the model and baked LoRAs live only in the graph."""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT v.prompt_used, v.seed, v.loras, p.workflow_json "
                "FROM i2v_videos v LEFT JOIN workflow_presets p "
                "ON p.id = v.preset_id WHERE v.file_path = ? LIMIT 1",
                (file_path,),
            ).fetchone()
        if row is None:
            return None
        try:
            raw = json.loads(row["loras"] or "[]")
        except (TypeError, ValueError):
            raw = []
        loras: List[Dict[str, Any]] = []
        for entry in raw if isinstance(raw, list) else []:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                continue
            strength = entry.get("strength")
            loras.append(
                {
                    "name": entry["name"],
                    "strength": (
                        float(strength) if isinstance(strength, (int, float)) else 1.0
                    ),
                }
            )
        workflow: Optional[Dict[str, Any]] = None
        try:
            parsed = json.loads(row["workflow_json"]) if row["workflow_json"] else None
            workflow = parsed if isinstance(parsed, dict) else None
        except (TypeError, ValueError):
            workflow = None
        return {
            "prompt": row["prompt_used"],
            "seed": row["seed"],
            "loras": loras,
            "workflow": workflow,
        }

    def list_all_upscale_candidate_files(self) -> List[str]:
        with self._get_connection() as conn:
            rows = conn.execute("SELECT file_path FROM upscale_candidates").fetchall()
        return [str(r[0]) for r in rows]

    def delete_upscale_candidate(self, candidate_id: int) -> None:
        with self.lock, self._get_connection() as conn:
            conn.execute("DELETE FROM upscale_candidates WHERE id = ?", (candidate_id,))
            conn.commit()

    def upscale_jobs_without_candidate(self) -> List[Dict[str, Any]]:
        """Finished upscale jobs no candidate came from: their outputs landed
        while no runner was listening (a restart)."""
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT j.* FROM generation_jobs j "
                "LEFT JOIN upscale_candidates c ON c.job_id = j.id "
                "WHERE j.upscale_source_path IS NOT NULL AND j.state = 'done' "
                "AND c.id IS NULL"
            ).fetchall()
        return [dict(r) for r in rows]

    def open_upscale_journal(
        self,
        op: str,
        media_path: str,
        target_path: str,
        original_path: str,
        candidate_id: Optional[int],
        tmp_path: str,
        aside_path: str,
        payload: str,
    ) -> int:
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO upscale_journal (op, media_path, target_path, "
                "original_path, candidate_id, tmp_path, aside_path, payload, phase) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'prepared')",
                (
                    op,
                    media_path,
                    target_path,
                    original_path,
                    candidate_id,
                    tmp_path,
                    aside_path,
                    payload,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)

    def get_upscale_journal(self, journal_id: int) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM upscale_journal WHERE id = ?", (journal_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_upscale_journal(self) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute("SELECT * FROM upscale_journal ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def set_upscale_journal(self, journal_id: int, **fields: Any) -> None:
        """Update ``phase`` and / or ``payload`` of an open journal row."""
        unknown = set(fields) - {"phase", "payload"}
        if unknown:
            raise ValueError(f"Not updatable: {', '.join(sorted(unknown))}")
        assignments = ", ".join(f"{k} = ?" for k in fields)
        with self.lock, self._get_connection() as conn:
            conn.execute(
                f"UPDATE upscale_journal SET {assignments} WHERE id = ?",
                [*fields.values(), journal_id],
            )
            conn.commit()

    def close_upscale_journal(self, journal_id: int) -> None:
        with self.lock, self._get_connection() as conn:
            conn.execute("DELETE FROM upscale_journal WHERE id = ?", (journal_id,))
            conn.commit()

    def upscale_busy_paths(self) -> Set[str]:
        """Stored paths a swap is in the middle of changing: the file there
        and the media row do not agree yet, so neither Import nor hygiene may
        read it. ``move_gate`` does not cover them (ingest does not take it)."""
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT media_path, target_path FROM upscale_journal "
                "WHERE phase = 'placing'"
            ).fetchall()
        return {p for row in rows for p in (row[0], row[1])}

    def upscale_paths_in_use(self, paths: Sequence[str]) -> Set[str]:
        """Those of ``paths`` a media row, lineage row or record already holds."""
        with self._get_connection() as conn:
            return self._existing_media_paths(conn, paths) | self._lineage_paths(
                conn, paths
            )

    def apply_upscale_swap(
        self,
        journal_id: int,
        old_path: str,
        new_path: str,
        stats: Dict[str, Any],
        record: Optional[Dict[str, Any]],
    ) -> None:
        """The swap's one transaction: re-key the row when the path changed,
        write the file's new facts, forget its pHash and CLIP vector, write or
        (``record`` None, a revert) remove the upscale record and mark the
        journal row ``committed``. Nothing else about the item changes: its
        generation metadata, ★, grade, categories and folders stay.

        Raises when the row is gone or the move was refused. The caller's
        journal row is left as it was, so the swap can be finished later."""
        columns = [c for c in self._UPSCALE_STAT_COLUMNS if c in stats]
        keys = [k for k in self._UPSCALE_STAT_BLOB_KEYS if k in stats]
        blob_paths = ", ".join("?, ?" for _ in keys)
        blob_values = [v for k in keys for v in (f"$.{k}", stats[k])]
        assignments = ", ".join(f"{c} = ?" for c in columns)
        with self.lock, self._get_connection() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                if old_path != new_path:
                    if self._move_rows(conn, [(old_path, new_path)]) != [
                        (old_path, new_path)
                    ]:
                        raise ValueError("the media row could not be moved")
                    conn.execute(
                        "UPDATE indices SET index_key = ? "
                        "WHERE file_path = ? AND index_type = 'ext'",
                        (Path(new_path).suffix.lower(), new_path),
                    )
                    conn.execute(
                        "UPDATE indices SET index_key = ? "
                        "WHERE file_path = ? AND index_type = 'path'",
                        (new_path.lower(), new_path),
                    )
                cur = conn.execute(
                    f"UPDATE media SET {assignments}, data = CASE WHEN "
                    f"json_valid(data) THEN json_set(data, {blob_paths}) "
                    "ELSE data END WHERE file_path = ?",
                    [*(stats[c] for c in columns), *blob_values, new_path],
                )
                if cur.rowcount != 1:
                    raise ValueError("the media row is gone")
                conn.execute(
                    "UPDATE media_hashes SET phash = NULL, has_embedding = 0, "
                    "clip_model = NULL, embedding_updated_at = NULL "
                    "WHERE file_path = ?",
                    (new_path,),
                )
                if record is None:
                    conn.execute(
                        "DELETE FROM upscale_records WHERE file_path = ?",
                        (new_path,),
                    )
                else:
                    conn.execute(
                        "INSERT INTO upscale_records (file_path, original_path, "
                        "original_name, upscaled_size, preset_id) "
                        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(file_path) DO UPDATE SET "
                        "original_path = excluded.original_path, "
                        "original_name = excluded.original_name, "
                        "upscaled_size = excluded.upscaled_size, "
                        "preset_id = excluded.preset_id, "
                        "upscaled_at = datetime('now')",
                        (
                            new_path,
                            record["original_path"],
                            record["original_name"],
                            record["upscaled_size"],
                            record.get("preset_id"),
                        ),
                    )
                conn.execute(
                    "UPDATE upscale_journal SET phase = 'committed' WHERE id = ?",
                    (journal_id,),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    # ---- ComfyUI generation jobs ----------------------------------------

    def create_generation_job(
        self,
        preset_id: int,
        params: str,
        panel_id: Optional[int] = None,
        output_dir: Optional[str] = None,
        beat_id: Optional[int] = None,
        output_prefix: Optional[str] = None,
        i2v_source_path: Optional[str] = None,
        output_name: Optional[str] = None,
        t2i_batch_id: Optional[str] = None,
        upscale_source_path: Optional[str] = None,
    ) -> int:
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO generation_jobs (preset_id, params, panel_id, "
                "output_dir, beat_id, output_prefix, i2v_source_path, "
                "output_name, t2i_batch_id, upscale_source_path) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    preset_id,
                    params,
                    panel_id,
                    output_dir,
                    beat_id,
                    output_prefix,
                    i2v_source_path,
                    output_name,
                    t2i_batch_id,
                    upscale_source_path,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)

    def get_generation_job(self, job_id: int) -> Optional[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM generation_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_job_by_comfy_prompt_id(self, prompt_id: str) -> Optional[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM generation_jobs WHERE comfy_prompt_id = ?",
                (prompt_id,),
            ).fetchone()
            return dict(row) if row else None

    def update_generation_job(self, job_id: int, **fields: Any) -> None:
        """Update a whitelisted subset of job columns.

        The whitelist is what keeps this from becoming a SQL-injection
        surface — column names cannot be parameterized.
        """
        unknown = set(fields) - self._JOB_UPDATABLE
        if unknown:
            raise ValueError(
                f"Not updatable on generation_jobs: {', '.join(sorted(unknown))}"
            )
        if not fields:
            return
        assignments = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [job_id]
        with self.lock, self._get_connection() as conn:
            conn.execute(
                f"UPDATE generation_jobs SET {assignments} WHERE id = ?", values
            )
            conn.commit()

    def list_generation_jobs(
        self,
        states: Optional[List[str]] = None,
        limit: int = 100,
        panel_ids: Optional[List[int]] = None,
        beat_ids: Optional[List[int]] = None,
    ) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM generation_jobs"
        conditions: List[str] = []
        params: List[Any] = []
        if states:
            conditions.append("state IN (" + ",".join("?" * len(states)) + ")")
            params.extend(states)
        if panel_ids:
            conditions.append("panel_id IN (" + ",".join("?" * len(panel_ids)) + ")")
            params.extend(panel_ids)
        if beat_ids:
            conditions.append("beat_id IN (" + ",".join("?" * len(beat_ids)) + ")")
            params.extend(beat_ids)
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY id LIMIT ?"
        params.append(limit)
        with self.lock, self._get_connection() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    # ---- Storyboards ------------------------------------------------------

    _STORYBOARD_UPDATABLE: ClassVar[frozenset] = frozenset(
        {
            "name",
            "source_text",
            "aspect_ratio",
            "style_block",
            "negative",
            "target_model",
            "architecture",
            "preset_id",
            "base_seed",
            "batch_size",
            "folder_id",
            "outline",
            "video_target",
            "video_mode",
            "video_preset_id",
            "video_output_dir",
            "video_name_template",
            "image_name_template",
            "pacing",
            "story_scale",
            "shot_count",
            "geiru_drop",
            "auto_rewrite",
        }
    )
    _SUBJECT_UPDATABLE: ClassVar[frozenset] = frozenset(
        {
            "name",
            "description",
            "lora_name",
            "lora_strength",
            "reference_path",
            "reference_path_2",
            "sort_order",
            "voice",
            "voice_ref_path",
            "sheet_ref",
            "pov_ref",
            "subject_type",
        }
    )
    _SCENE_UPDATABLE: ClassVar[frozenset] = frozenset(
        {
            "function",
            "name",
            "sort_order",
            "setting",
            "location",
            "time_of_day",
            "mood",
            "lighting",
            "reference_path",
            "arc_beats",
            "charge_in",
            "charge_out",
            "template_id",
            "brief",
            "music",
            "composed_from",
            "plan_locked",
            "rewrite_from",
        }
    )
    _PANEL_UPDATABLE: ClassVar[frozenset] = frozenset(
        {
            "sort_order",
            "action",
            "duration_s",
            "image_loras",
            "video_loras",
            "video_prompt",
            "video_prompt_locked",
            "video_prompt_source",
            "video_prompt_warnings",
            "video_anchor",
            "video_compiled_anchor",
            "video_compiled_at",
            "video_compiled_join",
            "join_mode",
            "selected_video_id",
            "is_turn",
            "subtext",
            "end_state",
            "plan_source",
            "plan_locked",
            "rewrite_from",
            "beats_source",
            "beats_input_hash",
            "beats_take",
            "video_input_hash",
            "video_sound_hash",
        }
    )
    # ``selected_image_id`` is deliberately absent -- keeper selection goes
    # through ``select_beat_image``, mirroring the old panel rule.
    _BEAT_UPDATABLE: ClassVar[frozenset] = frozenset(
        {
            "kind",
            "sort_order",
            "duration_s",
            "action",
            "shot_size",
            "angle",
            "lens",
            "subject_ids",
            "camera_motion",
            "camera_amplitude",
            "camera_speed",
            "is_cut",
            "dialog",
            "exchange",
            "sound",
            "brief",
            "prompt",
            "prompt_locked",
            "prompt_source",
            "light_quality",
            "emotional_intent",
        }
    )

    def create_storyboard(
        self,
        *,
        name: str,
        target_model: str,
        architecture: str,
        aspect_ratio: str = "16:9",
        style_block: Optional[str] = None,
        negative: Optional[str] = None,
        preset_id: Optional[int] = None,
        base_seed: int = 0,
        batch_size: int = 4,
        source_text: Optional[str] = None,
    ) -> int:
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO storyboards (name, source_text, aspect_ratio, "
                "style_block, negative, target_model, architecture, "
                "preset_id, base_seed, batch_size) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    name,
                    source_text,
                    aspect_ratio,
                    style_block,
                    negative,
                    target_model,
                    architecture,
                    preset_id,
                    base_seed,
                    batch_size,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)

    def get_storyboard(self, storyboard_id: int) -> Optional[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM storyboards WHERE id = ?", (storyboard_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_storyboards(self) -> List[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            rows = conn.execute("SELECT * FROM storyboards ORDER BY id").fetchall()
            return [dict(r) for r in rows]

    def update_storyboard(self, storyboard_id: int, **fields: Any) -> None:
        unknown = set(fields) - self._STORYBOARD_UPDATABLE
        if unknown:
            raise ValueError(
                f"Not updatable on storyboards: {', '.join(sorted(unknown))}"
            )
        if not fields:
            return
        assignments = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [storyboard_id]
        tells_story = bool({"source_text", "outline"} & set(fields))
        with self.lock, self._get_connection() as conn:
            before = self._story_row(conn, storyboard_id) if tells_story else None
            conn.execute(
                f"UPDATE storyboards SET {assignments}, "
                "updated_at = datetime('now') WHERE id = ?",
                values,
            )
            if before is not None:
                self._mark_story_edit(conn, storyboard_id, before)
            conn.commit()

    @staticmethod
    def _story_row(
        conn: sqlite3.Connection, storyboard_id: int
    ) -> Optional[Dict[str, Any]]:
        row = conn.execute(
            "SELECT source_text, outline, story_before FROM storyboards WHERE id = ?",
            (storyboard_id,),
        ).fetchone()
        return dict(row) if row else None

    def _mark_story_edit(
        self, conn: sqlite3.Connection, storyboard_id: int, before: Mapping[str, Any]
    ) -> None:
        """The premise or the outline changed: each scene with shots keeps the
        story it was written from (``scenes.story_from``) until it follows the new
        one, or the edit is taken back. The board keeps the text itself
        (``storyboards.story_before``), so that it can be."""
        import json as _json

        from metascan.core.storyboard_plan import parse_plan, story_of

        if not before.get("outline"):
            return  # the scenes were not written from it
        now = story_of(self._story_row(conn, storyboard_id) or {})
        rows = conn.execute(
            "SELECT id, story_from FROM scenes WHERE storyboard_id = ? AND id IN "
            "(SELECT scene_id FROM panels)",
            (storyboard_id,),
        ).fetchall()
        kept = before.get("story_before")
        if not kept or not any(r["story_from"] for r in rows):
            kept = _json.dumps({k: before[k] for k in ("source_text", "outline")})
        taken_back = not rows or story_of(_json.loads(kept)) == now
        conn.execute(
            "UPDATE storyboards SET story_before = ? WHERE id = ?",
            (None if taken_back else kept, storyboard_id),
        )
        for row in rows:
            base = parse_plan(row["story_from"]) or story_of(before)
            conn.execute(
                "UPDATE scenes SET story_from = ? WHERE id = ?",
                (None if base == now else _json.dumps(base), row["id"]),
            )

    def set_story_followed(self, scene_id: int, story: Mapping[str, Any]) -> None:
        """The scene was brought in line with ``story``. An edit made meanwhile
        stays marked, counted from it."""
        import json as _json

        from metascan.core.shot_templates import outline_hash
        from metascan.core.storyboard_plan import story_of

        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT storyboard_id, composed_from FROM scenes WHERE id = ?",
                (scene_id,),
            ).fetchone()
            if row is None:
                return
            now = self._story_row(conn, int(row["storyboard_id"])) or {}
            # Going back would leave this scene behind instead.
            conn.execute(
                "UPDATE storyboards SET story_before = NULL WHERE id = ?",
                (row["storyboard_id"],),
            )
            if story_of(now) != dict(story):
                conn.execute(
                    "UPDATE scenes SET story_from = ? WHERE id = ?",
                    (_json.dumps(dict(story)), scene_id),
                )
            else:
                stamp = _json.loads(row["composed_from"] or "null")
                if isinstance(stamp, dict):
                    stamp["outline_hash"] = outline_hash(now.get("outline"))
                conn.execute(
                    "UPDATE scenes SET story_from = NULL, composed_from = ? "
                    "WHERE id = ?",
                    (_json.dumps(stamp) if stamp else None, scene_id),
                )
            conn.commit()

    def set_board_order(
        self, storyboard_id: int, order: Sequence[Tuple[int, Sequence[int]]]
    ) -> None:
        """Put the scenes, and the shots in them, in this order. A shot moved to
        another scene keeps everything it has. ValueError unless ``order`` holds
        exactly the board's scenes and shots."""
        with self.lock, self._get_connection() as conn:
            scenes = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM scenes WHERE storyboard_id = ?", (storyboard_id,)
                ).fetchall()
            ]
            panels = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT p.id FROM panels p JOIN scenes s ON s.id = p.scene_id "
                    "WHERE s.storyboard_id = ?",
                    (storyboard_id,),
                ).fetchall()
            ]
            if sorted(sid for sid, _ in order) != sorted(scenes) or sorted(
                pid for _, ids in order for pid in ids
            ) != sorted(panels):
                raise ValueError("the scenes or shots of this storyboard have changed")
            for at, (scene_id, panel_ids) in enumerate(order):
                conn.execute(
                    "UPDATE scenes SET sort_order = ? WHERE id = ?", (at, scene_id)
                )
                conn.executemany(
                    "UPDATE panels SET scene_id = ?, sort_order = ? WHERE id = ?",
                    [(scene_id, i, pid) for i, pid in enumerate(panel_ids)],
                )
            conn.commit()

    def find_clip_owner(self, file_path: str) -> Optional[Dict[str, Any]]:
        """The storyboard and shot a rendered clip belongs to."""
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT s.storyboard_id, b.name, p.scene_id, v.panel_id, "
                "v.id AS video_id FROM panel_videos v "
                "JOIN panels p ON p.id = v.panel_id "
                "JOIN scenes s ON s.id = p.scene_id "
                "JOIN storyboards b ON b.id = s.storyboard_id "
                "WHERE v.file_path = ? ORDER BY v.id DESC LIMIT 1",
                (to_posix_path(file_path),),
            ).fetchone()
            return dict(row) if row else None

    def delete_storyboard(
        self,
        storyboard_id: int,
        purge_images: bool = False,
        thumbs: Optional[Mapping[str, str]] = None,
    ) -> Tuple[bool, List[str], Optional[str]]:
        """Delete a storyboard and everything under it, including its
        library folder (the "Storyboard: <name>" folder the runner
        created, if any -- folder_items cascade with it).

        Returns ``(deleted, purged_file_paths, deleted_folder_id)``.

        Before the cascade (storyboards -> scenes -> panels -> beats ->
        beat_images), unhides the media rows any curated beat_images
        pointed at and purges generation_jobs for the panels being
        destroyed -- see _release_panels. With ``purge_images=True`` the
        media rows are deleted instead (unless still referenced elsewhere)
        and their native-format file paths returned so the caller can
        remove the files from disk; ``thumbs`` (``{posix path: archived
        thumbnail}``) goes onto their tombstones (``_purge_media_rows``).
        """
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT folder_id FROM storyboards WHERE id = ?", (storyboard_id,)
            ).fetchone()
            folder_id: Optional[str] = row["folder_id"] if row is not None else None
            panel_ids = self._panel_ids_for_storyboard(conn, storyboard_id)
            purge_paths = self._release_panels(conn, panel_ids, purge_images)
            cur = conn.execute("DELETE FROM storyboards WHERE id = ?", (storyboard_id,))
            deleted_files = self._purge_media_rows(conn, purge_paths, thumbs)
            deleted_folder: Optional[str] = None
            if folder_id is not None:
                fcur = conn.execute("DELETE FROM folders WHERE id = ?", (folder_id,))
                if int(fcur.rowcount) > 0:
                    deleted_folder = folder_id
            conn.commit()
            return int(cur.rowcount) > 0, deleted_files, deleted_folder

    # ---- Storyboard subjects ------------------------------------------------

    def create_subject(
        self,
        storyboard_id: int,
        *,
        name: str,
        description: str,
        lora_name: Optional[str] = None,
        lora_strength: float = 0.8,
        reference_path: Optional[str] = None,
        reference_path_2: Optional[str] = None,
        sort_order: int = 0,
        voice: Optional[str] = None,
        voice_ref_path: Optional[str] = None,
        subject_type: str = "character",
    ) -> int:
        # storyboard_subjects.reference_path(/_2) FKs media(file_path),
        # which is always stored POSIX -- a native-style path (Windows/WSL)
        # would never match an existing row and surface as a confusing
        # sqlite3.IntegrityError higher up. voice_ref_path is a plain
        # filesystem path (no media FK -- audio files aren't library media)
        # and is stored verbatim.
        posix_reference_path = (
            to_posix_path(reference_path) if reference_path else reference_path
        )
        posix_reference_path_2 = (
            to_posix_path(reference_path_2) if reference_path_2 else reference_path_2
        )
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO storyboard_subjects (storyboard_id, name, "
                "description, lora_name, lora_strength, reference_path, "
                "reference_path_2, sort_order, voice, voice_ref_path, "
                "subject_type) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    storyboard_id,
                    name,
                    description,
                    lora_name,
                    lora_strength,
                    posix_reference_path,
                    posix_reference_path_2,
                    sort_order,
                    voice,
                    voice_ref_path,
                    subject_type,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)

    def update_subject(self, subject_id: int, **fields: Any) -> None:
        unknown = set(fields) - self._SUBJECT_UPDATABLE
        if unknown:
            raise ValueError(
                f"Not updatable on storyboard_subjects: "
                f"{', '.join(sorted(unknown))}"
            )
        if not fields:
            return
        if fields.get("reference_path"):
            fields["reference_path"] = to_posix_path(fields["reference_path"])
        if fields.get("reference_path_2"):
            fields["reference_path_2"] = to_posix_path(fields["reference_path_2"])
        assignments = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [subject_id]
        with self.lock, self._get_connection() as conn:
            if fields.get("name"):
                self._rename_in_outline(conn, subject_id, fields["name"])
            conn.execute(
                f"UPDATE storyboard_subjects SET {assignments} WHERE id = ?",
                values,
            )
            conn.commit()

    @staticmethod
    def _rename_in_outline(
        conn: sqlite3.Connection, subject_id: int, name: str
    ) -> None:
        """The outline knows people by name: a renamed subject keeps its role."""
        import json as _json

        row = conn.execute(
            "SELECT b.id, b.outline, s.name FROM storyboard_subjects s "
            "JOIN storyboards b ON b.id = s.storyboard_id WHERE s.id = ?",
            (subject_id,),
        ).fetchone()
        try:
            outline = _json.loads(row["outline"] or "{}") if row else {}
        except ValueError:
            return
        people = outline.get("people") if isinstance(outline, dict) else None
        old = str(row["name"]).strip().lower() if row else ""
        found = [
            p
            for p in people or []
            if isinstance(p, dict) and str(p.get("name")).strip().lower() == old
        ]
        for person in found:
            person["name"] = name
        if found:
            conn.execute(
                "UPDATE storyboards SET outline = ? WHERE id = ?",
                (_json.dumps(outline), row["id"]),
            )

    def get_subject(self, subject_id: int) -> Optional[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM storyboard_subjects WHERE id = ?", (subject_id,)
            ).fetchone()
            return dict(row) if row else None

    def _subject_referencing_beats(
        self, conn: sqlite3.Connection, subject_id: int
    ) -> List[sqlite3.Row]:
        """Every beat of the subject's storyboard whose ``subject_ids``
        casts it or whose ``dialog`` has a line spoken by it. Returns the
        raw rows (id, panel_id, subject_ids, dialog) so callers can rewrite
        them in the same transaction. Text mentions are never references."""
        import json as _json

        sub = conn.execute(
            "SELECT storyboard_id FROM storyboard_subjects WHERE id = ?",
            (subject_id,),
        ).fetchone()
        if sub is None:
            return []
        rows = conn.execute(
            "SELECT b.id, b.panel_id, b.subject_ids, b.dialog FROM beats b "
            "JOIN panels p ON p.id = b.panel_id "
            "JOIN scenes s ON s.id = p.scene_id "
            "WHERE s.storyboard_id = ? ORDER BY b.id",
            (int(sub["storyboard_id"]),),
        ).fetchall()
        out: List[sqlite3.Row] = []
        for r in rows:
            try:
                ids = _json.loads(r["subject_ids"] or "[]")
            except (TypeError, ValueError):
                ids = []
            try:
                dialog = _json.loads(r["dialog"] or "[]")
            except (TypeError, ValueError):
                dialog = []
            if subject_id in ids or any(
                isinstance(d, dict) and d.get("subject_id") == subject_id
                for d in dialog
            ):
                out.append(r)
        return out

    def subject_references(self, subject_id: int) -> Dict[str, Any]:
        """``{beat_ids, image_count}`` for the beats that cast or voice the
        subject -- what a delete would touch. Read-only; the frontend uses
        it to decide whether to prompt for a deletion mode."""
        with self.lock, self._get_connection() as conn:
            rows = self._subject_referencing_beats(conn, subject_id)
            beat_ids = [int(r["id"]) for r in rows]
            image_count = 0
            if beat_ids:
                placeholders = ",".join("?" * len(beat_ids))
                image_count = int(
                    conn.execute(
                        f"SELECT COUNT(*) AS n FROM beat_images "
                        f"WHERE beat_id IN ({placeholders})",
                        beat_ids,
                    ).fetchone()["n"]
                )
            return {"beat_ids": beat_ids, "image_count": image_count}

    SUBJECT_DELETE_MODES = ("unlink", "content", "purge")

    def delete_subject(
        self,
        subject_id: int,
        mode: str = "unlink",
        thumbs: Optional[Mapping[str, str]] = None,
    ) -> Tuple[bool, List[str]]:
        """Delete a subject and every non-text reference to it.

        ``mode`` decides what happens to the beats that cast or voice it:

        * ``unlink`` -- the beats survive; the id is stripped from their
          ``subject_ids`` and dialog lines spoken by the subject keep their
          text with ``subject_id`` set to NULL. Scene/shot/beat prose is
          never touched (a name mention in text is not a reference).
        * ``content`` -- those beats are deleted (images released into the
          library, jobs purged -- see _release_beats), then any shot left
          without beats and any scene left without shots is deleted too.
        * ``purge`` -- ``content``, but the beats' generated media rows are
          deleted and their native paths returned for the caller to trash
          (``thumbs`` as in ``_purge_media_rows``).

        Returns ``(deleted, purged_file_paths)`` -- same contract as
        delete_beat/delete_panel. Raises ValueError on an unknown mode.
        """
        if mode not in self.SUBJECT_DELETE_MODES:
            raise ValueError(
                f"unknown subject delete mode {mode!r}; "
                f"expected one of {self.SUBJECT_DELETE_MODES}"
            )
        import json as _json

        with self.lock, self._get_connection() as conn:
            rows = self._subject_referencing_beats(conn, subject_id)
            deleted_files: List[str] = []
            if mode == "unlink":
                for r in rows:
                    ids = [
                        i
                        for i in _json.loads(r["subject_ids"] or "[]")
                        if i != subject_id
                    ]
                    dialog = []
                    for d in _json.loads(r["dialog"] or "[]"):
                        if isinstance(d, dict) and d.get("subject_id") == subject_id:
                            d = {**d, "subject_id": None}
                        dialog.append(d)
                    conn.execute(
                        "UPDATE beats SET subject_ids = ?, dialog = ?, "
                        "updated_at = datetime('now') WHERE id = ?",
                        (_json.dumps(ids), _json.dumps(dialog), int(r["id"])),
                    )
            else:
                purge = mode == "purge"
                beat_ids = [int(r["id"]) for r in rows]
                panel_ids = sorted({int(r["panel_id"]) for r in rows})
                purge_paths = self._release_beats(conn, beat_ids, purge)
                if beat_ids:
                    placeholders = ",".join("?" * len(beat_ids))
                    conn.execute(
                        f"DELETE FROM beats WHERE id IN ({placeholders})", beat_ids
                    )
                empty_panels = [
                    pid
                    for pid in panel_ids
                    if conn.execute(
                        "SELECT 1 FROM beats WHERE panel_id = ? LIMIT 1", (pid,)
                    ).fetchone()
                    is None
                ]
                for pid in panel_ids:
                    if pid not in empty_panels:
                        self._sync_panel_duration(conn, pid)
                if empty_panels:
                    ph = ",".join("?" * len(empty_panels))
                    scene_ids = sorted(
                        {
                            int(r["scene_id"])
                            for r in conn.execute(
                                f"SELECT scene_id FROM panels WHERE id IN ({ph})",
                                empty_panels,
                            ).fetchall()
                        }
                    )
                    purge_paths += self._release_panels(conn, empty_panels, purge)
                    conn.execute(f"DELETE FROM panels WHERE id IN ({ph})", empty_panels)
                    for scid in scene_ids:
                        if (
                            conn.execute(
                                "SELECT 1 FROM panels WHERE scene_id = ? LIMIT 1",
                                (scid,),
                            ).fetchone()
                            is None
                        ):
                            conn.execute("DELETE FROM scenes WHERE id = ?", (scid,))
                deleted_files = self._purge_media_rows(conn, purge_paths, thumbs)
            cur = conn.execute(
                "DELETE FROM storyboard_subjects WHERE id = ?", (subject_id,)
            )
            conn.commit()
            return int(cur.rowcount) > 0, deleted_files

    # ---- Scenes -------------------------------------------------------------

    def create_scene(
        self,
        storyboard_id: int,
        *,
        name: str,
        sort_order: int = 0,
        setting: Optional[str] = None,
        location: Optional[str] = None,
        time_of_day: Optional[str] = None,
        mood: Optional[str] = None,
        lighting: Optional[str] = None,
        reference_path: Optional[str] = None,
        function: Optional[str] = None,
        brief: Optional[str] = None,
        template_id: Optional[str] = None,
    ) -> int:
        # scenes.reference_path FKs media(file_path), which is always
        # stored POSIX -- see create_subject's identical rationale.
        posix_reference_path = (
            to_posix_path(reference_path) if reference_path else reference_path
        )
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO scenes (storyboard_id, sort_order, name, "
                "setting, location, time_of_day, mood, lighting, "
                "reference_path, function, brief, template_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    storyboard_id,
                    sort_order,
                    name,
                    setting,
                    location,
                    time_of_day,
                    mood,
                    lighting,
                    posix_reference_path,
                    function,
                    brief,
                    template_id,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)

    def update_scene(self, scene_id: int, **fields: Any) -> None:
        unknown = set(fields) - self._SCENE_UPDATABLE
        if unknown:
            raise ValueError(f"Not updatable on scenes: {', '.join(sorted(unknown))}")
        if not fields:
            return
        if fields.get("reference_path"):
            fields["reference_path"] = to_posix_path(fields["reference_path"])
        if "arc_beats" in fields:
            import json as _json

            fields["arc_beats"] = _json.dumps(list(fields["arc_beats"] or []))
        if "composed_from" in fields:
            import json as _json

            cf = fields["composed_from"]
            fields["composed_from"] = _json.dumps(cf) if cf is not None else None
        assignments = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [scene_id]
        with self.lock, self._get_connection() as conn:
            conn.execute(f"UPDATE scenes SET {assignments} WHERE id = ?", values)
            conn.commit()

    def set_scene_music_if_unset(self, scene_id: int, music: str) -> None:
        """Store the score a compile chose, unless there is one by now."""
        with self.lock, self._get_connection() as conn:
            conn.execute(
                "UPDATE scenes SET music = ? WHERE id = ? AND music IS NULL",
                (music, scene_id),
            )
            conn.commit()

    def get_scene(self, scene_id: int) -> Optional[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM scenes WHERE id = ?", (scene_id,)
            ).fetchone()
            return self._decode_scene_row(row) if row else None

    def merge_scenes(self, scene_ids: List[int]) -> int:
        """Fold two or more ADJACENT scenes into the first (by sort_order)
        and return its id. Deterministic, no VLM: descriptors come from the
        first scene, ``charge_out`` from the last, ``brief`` is
        joined, ``arc_beats`` is the ordered union, ``template_id`` is
        cleared (the user picks again for the merged unit). The absorbed
        scenes' panels are re-parented after the survivor's own panels --
        beats, images and jobs are untouched -- then the absorbed rows are
        deleted and the storyboard's scenes resequenced 0..n-1.

        Raises ``ValueError`` on fewer than two ids, ids outside one
        storyboard, unknown ids, or non-contiguous scenes.
        """
        import json as _json
        from datetime import datetime, timezone

        from metascan.core.shot_templates import outline_hash
        from metascan.core.storyboard_story import ARC_BEAT_VALUES

        ids = [int(i) for i in scene_ids]
        if len(set(ids)) < 2:
            raise ValueError("merge needs at least two distinct scenes")
        with self.lock, self._get_connection() as conn:
            rows = [
                self._decode_scene_row(r)
                for r in conn.execute(
                    "SELECT * FROM scenes WHERE id IN (%s)" % ",".join("?" * len(ids)),
                    ids,
                ).fetchall()
            ]
            found = {r["id"] for r in rows}
            missing = [i for i in ids if i not in found]
            if missing:
                raise ValueError(f"unknown scene id(s): {missing}")
            storyboard_ids = {r["storyboard_id"] for r in rows}
            if len(storyboard_ids) != 1:
                raise ValueError("scenes to merge must belong to the same storyboard")
            storyboard_id = storyboard_ids.pop()
            ordered = sorted(rows, key=lambda r: (r["sort_order"], r["id"]))
            all_scenes = conn.execute(
                "SELECT id FROM scenes WHERE storyboard_id = ? "
                "ORDER BY sort_order, id",
                (storyboard_id,),
            ).fetchall()
            positions = [i for i, r in enumerate(all_scenes) if r["id"] in found]
            if positions[-1] - positions[0] != len(positions) - 1:
                raise ValueError("scenes to merge must be adjacent")

            first, last = ordered[0], ordered[-1]
            survivor = int(first["id"])

            def _join(key: str) -> Optional[str]:
                parts = [
                    str(r.get(key)).strip()
                    for r in ordered
                    if r.get(key) and str(r.get(key)).strip()
                ]
                return "\n\n".join(parts) if parts else None

            present = {b for r in ordered for b in (r.get("arc_beats") or [])}
            arc = [b for b in ARC_BEAT_VALUES if b in present]
            outline_row = conn.execute(
                "SELECT outline FROM storyboards WHERE id = ?", (storyboard_id,)
            ).fetchone()
            stamp = {
                "stage": "merge",
                "template_id": None,
                "outline_hash": outline_hash(
                    outline_row["outline"] if outline_row else None
                ),
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            conn.execute(
                "UPDATE scenes SET brief = ?, arc_beats = ?, "
                "charge_out = ?, template_id = NULL, composed_from = ?, "
                "story_shots = ?, story_from = ? WHERE id = ?",
                (
                    _join("brief"),
                    _json.dumps(arc),
                    last.get("charge_out"),
                    _json.dumps(stamp),
                    # Part of a plan is no plan: a rebuild would lose the rest.
                    (
                        _json.dumps([x for r in ordered for x in r["story_shots"]])
                        if all(r["story_shots"] for r in ordered)
                        else None
                    ),
                    next(
                        (r["story_from"] for r in ordered if r.get("story_from")), None
                    ),
                    survivor,
                ),
            )

            # Re-parent panels in scene order, continuing the survivor's
            # own numbering.
            next_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM panels "
                "WHERE scene_id = ?",
                (survivor,),
            ).fetchone()["n"]
            for r in ordered[1:]:
                panel_rows = conn.execute(
                    "SELECT id FROM panels WHERE scene_id = ? "
                    "ORDER BY sort_order, id",
                    (r["id"],),
                ).fetchall()
                for pr in panel_rows:
                    conn.execute(
                        "UPDATE panels SET scene_id = ?, sort_order = ? WHERE id = ?",
                        (survivor, next_order, pr["id"]),
                    )
                    next_order += 1
                conn.execute("DELETE FROM scenes WHERE id = ?", (r["id"],))

            remaining = conn.execute(
                "SELECT id FROM scenes WHERE storyboard_id = ? "
                "ORDER BY sort_order, id",
                (storyboard_id,),
            ).fetchall()
            for i, r in enumerate(remaining):
                conn.execute(
                    "UPDATE scenes SET sort_order = ? WHERE id = ?", (i, r["id"])
                )
            conn.execute(
                "UPDATE storyboards SET updated_at = datetime('now') WHERE id = ?",
                (storyboard_id,),
            )
            conn.commit()
            return survivor

    def delete_scene(
        self,
        scene_id: int,
        purge_images: bool = False,
        thumbs: Optional[Mapping[str, str]] = None,
    ) -> Tuple[bool, List[str]]:
        """Delete a scene and its panels.

        Returns ``(deleted, purged_file_paths)``.

        Before the cascade (scenes -> panels -> beats -> beat_images),
        unhides the media rows any curated beat_images pointed at and
        purges generation_jobs for the panels being destroyed -- see
        _release_panels. With ``purge_images=True`` the media rows are
        deleted instead (unless still referenced elsewhere) and their
        native-format file paths returned so the caller can remove the
        files from disk (``thumbs`` as in ``_purge_media_rows``).
        """
        with self.lock, self._get_connection() as conn:
            panel_ids = self._panel_ids_for_scene(conn, scene_id)
            purge_paths = self._release_panels(conn, panel_ids, purge_images)
            cur = conn.execute("DELETE FROM scenes WHERE id = ?", (scene_id,))
            deleted_files = self._purge_media_rows(conn, purge_paths, thumbs)
            conn.commit()
            return int(cur.rowcount) > 0, deleted_files

    # ---- Panels ---------------------------------------------------------

    def create_panel(
        self,
        scene_id: int,
        *,
        action: str,
        sort_order: Optional[int] = None,
        duration_s: float = 12.0,
    ) -> int:
        """``sort_order`` None: after the scene's other shots."""
        with self.lock, self._get_connection() as conn:
            if sort_order is None:
                row = conn.execute(
                    "SELECT COALESCE(MAX(sort_order) + 1, 0) AS n FROM panels "
                    "WHERE scene_id = ?",
                    (scene_id,),
                ).fetchone()
                sort_order = int(row["n"])
            cur = conn.execute(
                "INSERT INTO panels (scene_id, sort_order, action, duration_s) "
                "VALUES (?, ?, ?, ?)",
                (scene_id, sort_order, action, duration_s),
            )
            conn.commit()
            return int(cur.lastrowid)

    def update_panel(self, panel_id: int, **fields: Any) -> None:
        import json as _json

        unknown = set(fields) - self._PANEL_UPDATABLE
        if unknown:
            raise ValueError(f"Not updatable on panels: {', '.join(sorted(unknown))}")
        if not fields:
            return
        for key in ("image_loras", "video_loras"):
            if key in fields:
                fields[key] = _json.dumps(list(fields[key] or []))
        assignments = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [panel_id]
        with self.lock, self._get_connection() as conn:
            if "action" in fields:  # the film plan's reasons are for the old text
                conn.execute(
                    "UPDATE panels SET story_shot = NULL WHERE id = ? AND action != ?",
                    (panel_id, fields["action"]),
                )
            conn.execute(
                f"UPDATE panels SET {assignments}, "
                "updated_at = datetime('now') WHERE id = ?",
                values,
            )
            conn.commit()

    @staticmethod
    def _decode_panel_row(row: sqlite3.Row) -> Dict[str, Any]:
        import json as _json

        d = dict(row)
        for key in ("video_prompt_warnings", "image_loras", "video_loras"):
            try:
                decoded = _json.loads(d.get(key) or "[]")
            except (ValueError, TypeError):
                decoded = []
            d[key] = decoded if isinstance(decoded, list) else []
        d["story_shot"] = _json.loads(d.get("story_shot") or "null")
        return d

    @staticmethod
    def _decode_scene_row(row: sqlite3.Row) -> Dict[str, Any]:
        import json as _json

        d = dict(row)
        try:
            decoded = _json.loads(d.get("arc_beats") or "[]")
        except (ValueError, TypeError):
            decoded = []
        d["arc_beats"] = decoded if isinstance(decoded, list) else []
        cf_raw = d.get("composed_from")
        try:
            cf = _json.loads(cf_raw) if cf_raw else None
        except (ValueError, TypeError):
            cf = None
        d["composed_from"] = cf if isinstance(cf, dict) else None
        d["story_shots"] = _json.loads(d.get("story_shots") or "[]")
        return d

    def get_panel(self, panel_id: int) -> Optional[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM panels WHERE id = ?", (panel_id,)
            ).fetchone()
            return self._decode_panel_row(row) if row is not None else None

    @staticmethod
    def _beat_ids_for_panels(
        conn: sqlite3.Connection, panel_ids: Sequence[int]
    ) -> List[int]:
        """The beats of ``panel_ids`` (what deleting those panels destroys)."""
        if not panel_ids:
            return []
        placeholders = ",".join("?" * len(panel_ids))
        return [
            int(r["id"])
            for r in conn.execute(
                f"SELECT id FROM beats WHERE panel_id IN ({placeholders})",
                list(panel_ids),
            ).fetchall()
        ]

    @staticmethod
    def _panel_ids_for_scene(conn: sqlite3.Connection, scene_id: int) -> List[int]:
        return [
            int(r["id"])
            for r in conn.execute(
                "SELECT id FROM panels WHERE scene_id = ?", (scene_id,)
            ).fetchall()
        ]

    @staticmethod
    def _beat_image_paths(
        conn: sqlite3.Connection, beat_ids: Sequence[int]
    ) -> List[str]:
        """The stored paths of the beat images of ``beat_ids``, distinct."""
        if not beat_ids:
            return []
        placeholders = ",".join("?" * len(beat_ids))
        return [
            str(r["file_path"])
            for r in conn.execute(
                f"SELECT DISTINCT file_path FROM beat_images "
                f"WHERE beat_id IN ({placeholders})",
                list(beat_ids),
            ).fetchall()
        ]

    _PURGE_SCOPES: ClassVar[Tuple[str, ...]] = (
        "storyboard",
        "scene",
        "panel",
        "beat",
        "subject",
    )

    def purge_image_candidates(self, scope: str, scope_id: int) -> List[str]:
        """The beat images (stored POSIX) a purging delete or replace of one
        storyboard / scene / panel / beat -- or a ``purge``-mode subject
        delete -- may delete: those of exactly the beats it destroys,
        picked by the same helpers the operations use. ``_purge_media_rows``
        then keeps whatever something else still uses. Read-only: a delete
        archives the graded images among them first
        (``training_archive.purge_keeping_signal``). A shot's clips are
        videos, never archived, so they are no candidates.

        * ``storyboard``: delete_storyboard, replace_storyboard_structure,
          replace_storyboard_scenes;
        * ``scene``: delete_scene, replace_scene_panels;
        * ``panel``: delete_panel, replace_panel_beats;
        * ``beat``: delete_beat; ``subject``: delete_subject.

        ValueError for any other scope."""
        if scope not in self._PURGE_SCOPES:
            raise ValueError(f"unknown purge scope {scope!r}")
        with self.lock, self._get_connection() as conn:
            if scope == "subject":
                beat_ids = [
                    int(r["id"])
                    for r in self._subject_referencing_beats(conn, scope_id)
                ]
            elif scope == "beat":
                beat_ids = [scope_id]
            else:
                if scope == "storyboard":
                    panel_ids = self._panel_ids_for_storyboard(conn, scope_id)
                elif scope == "scene":
                    panel_ids = self._panel_ids_for_scene(conn, scope_id)
                else:
                    panel_ids = [scope_id]
                beat_ids = self._beat_ids_for_panels(conn, panel_ids)
            return self._beat_image_paths(conn, beat_ids)

    def _release_beats(
        self,
        conn: sqlite3.Connection,
        beat_ids: List[int],
        purge_images: bool = False,
    ) -> List[str]:
        """Unhide beat_images' media rows and purge generation_jobs for
        ``beat_ids``, before those beats (and their beat_images) are
        cascade-deleted. Same transaction rule and purge contract as
        _release_panels (which now delegates the image work here)."""
        if not beat_ids:
            return []
        placeholders = ",".join("?" * len(beat_ids))
        purged: List[str] = []
        if purge_images:
            purged = self._beat_image_paths(conn, beat_ids)
        else:
            conn.execute(
                f"UPDATE media SET hidden = 0 WHERE file_path IN "
                f"(SELECT file_path FROM beat_images "
                f"WHERE beat_id IN ({placeholders}))",
                beat_ids,
            )
        conn.execute(
            f"DELETE FROM generation_jobs WHERE beat_id IN ({placeholders})",
            beat_ids,
        )
        return purged

    def _release_panels(
        self,
        conn: sqlite3.Connection,
        panel_ids: List[int],
        purge_images: bool = False,
    ) -> List[str]:
        """Release the panels' beats (unhiding beat_images' media rows and
        purging beat-scoped generation_jobs via _release_beats), then purge
        the panels' own (video) generation_jobs, before those panels (and
        their beats/beat_images) are cascade-deleted.

        Must run in the same transaction as the delete/replace that
        follows -- see delete_panel / delete_scene / delete_storyboard /
        replace_storyboard_structure. Without this, beat_images cascading
        away leaves the underlying media rows permanently hidden=1 (nothing
        else ever flips them back once the panel is gone), and stale
        generation_jobs rows for now-deleted panels/beats could be
        re-adopted by a restart (``ComfyClient._rehydrate_jobs``).

        With ``purge_images=True`` the unhide is skipped; instead the
        beats' image paths (POSIX) are returned so the caller can run
        ``_purge_media_rows`` after the cascade delete. The media rows
        must not be deleted here: beat_images FKs media(file_path) with
        ON DELETE CASCADE, so removing a media row now would also take
        out any *other* beat's beat_images row for a shared file --
        and the shared-reference checks in ``_purge_media_rows`` only
        make sense once the doomed beats' own rows are gone.
        """
        if not panel_ids:
            return []
        placeholders = ",".join("?" * len(panel_ids))
        beat_ids = self._beat_ids_for_panels(conn, panel_ids)
        purged = self._release_beats(conn, beat_ids, purge_images)
        # The panels' own rendered clips (panel_videos) follow the same
        # contract as beat images: purge collects their paths for
        # _purge_media_rows, release unhides (a no-op for clips, which
        # ingest visible -- but a pre-panel_videos clip may still be
        # hidden).
        if purge_images:
            purged.extend(
                str(r["file_path"])
                for r in conn.execute(
                    f"SELECT DISTINCT file_path FROM panel_videos "
                    f"WHERE panel_id IN ({placeholders})",
                    panel_ids,
                ).fetchall()
            )
        else:
            conn.execute(
                f"UPDATE media SET hidden = 0 WHERE file_path IN "
                f"(SELECT file_path FROM panel_videos "
                f"WHERE panel_id IN ({placeholders}))",
                panel_ids,
            )
        conn.execute(
            f"DELETE FROM generation_jobs WHERE panel_id IN ({placeholders})",
            panel_ids,
        )
        return purged

    @staticmethod
    def _still_referenced(conn: sqlite3.Connection, path: str) -> bool:
        """Whether a beat image, panel video, subject or scene reference
        still holds ``path`` (stored POSIX) -- the purge survival rule."""
        return any(
            conn.execute(sql, (path,)).fetchone() is not None
            for sql in (
                "SELECT 1 FROM beat_images WHERE file_path = ? LIMIT 1",
                "SELECT 1 FROM panel_videos WHERE file_path = ? LIMIT 1",
                "SELECT 1 FROM storyboard_subjects WHERE reference_path = ? LIMIT 1",
                "SELECT 1 FROM scenes WHERE reference_path = ? LIMIT 1",
            )
        )

    def _purge_media_rows(
        self,
        conn: sqlite3.Connection,
        posix_paths: List[str],
        thumbs: Optional[Mapping[str, str]] = None,
    ) -> List[str]:
        """Delete the media rows behind purged beat images; return the
        native-format paths actually deleted (the caller removes those
        files from disk).

        Must run after the panels'/beats' cascade delete, in the same
        transaction. A path still referenced by a surviving beat_images
        row (another beat's variant), a storyboard_subjects.reference_path,
        or a scenes.reference_path is NOT deleted -- the media FK's ON
        DELETE CASCADE / SET NULL would silently destroy that other
        beat's image row or null the subject's/scene's reference -- it is
        unhidden instead, the same release-into-the-library semantics as
        a non-purge delete. Deleting a media row cascades its indices
        and folder_items rows. ``thumbs`` (``{posix path: archived
        thumbnail}``) goes onto the tombstones (``_write_tombstones``).
        """
        deleted: List[str] = []
        for path in posix_paths:
            if self._still_referenced(conn, path):
                conn.execute("UPDATE media SET hidden = 0 WHERE file_path = ?", (path,))
            else:
                self._write_tombstones(conn, [path], self._iso(None), thumbs)
                conn.execute("DELETE FROM media WHERE file_path = ?", (path,))
                deleted.append(to_native_path(path))
        return deleted

    def purgeable_paths(self, file_paths: Sequence[Union[str, Path]]) -> List[str]:
        """The paths among ``file_paths`` that ``_purge_media_rows`` would
        delete right now (nothing in a storyboard holds them), native
        format, in order. The T2I / I2V deletes trash exactly these before
        their DB delete (a released file stays on disk)."""
        posix = list(dict.fromkeys(to_posix_path(p) for p in file_paths))
        with self.lock, self._get_connection() as conn:
            return [
                to_native_path(p) for p in posix if not self._still_referenced(conn, p)
            ]

    def set_embedding_lookup(self, fn: Optional[EmbeddingLookup]) -> None:
        """Install the callable tombstones use to snapshot a deleted item's
        embedding: ``fn(native_path)`` returns ``(vector, model_key,
        loaded_at)`` -- the in-memory index's row, its CLIP model and when
        that index was loaded (``FaissIndexManager.loaded_at``) -- or None;
        the vector is kept in ``tombstone_vectors`` under that model. It is
        called only for a file its ``media_hashes`` row says was embedded
        (with a time), and its answer is kept only when ``model_key`` is the
        model the file was embedded with and the index was loaded after the
        file was marked (``_loaded_after_mark``; ``_insert_tombstone``). It
        runs while the DB lock is held, so it must be a fast in-memory
        lookup that never loads from disk. Default: no lookup (the
        tombstone gets no vector)."""
        self._embedding_lookup = fn

    def set_lineage_prune_guard(self, fn: Optional[Callable[[], bool]]) -> None:
        """Install the callable that pauses the lazy prune of
        ``list_t2i_images`` / ``list_i2v_videos``: while ``fn()`` is True
        they still list only the rows whose media row exists, but delete
        none of the others. A full clean & rescan empties ``media`` and
        re-adds it file by file, so until the rescan reaches a file its
        lineage row looks dangling -- and the completed full clean reads a
        vanished item's lineage from that row when it tombstones it. The
        lifespan installs ``taste_snapshot.lineage_prune_guard`` (a full
        clean is running, its marker says one has not been followed by a
        completed scan yet, or its pending file exists). A guard that raises
        counts as True: never prune when unsure (one WARNING per
        ``PRUNE_GUARD_WARN_INTERVAL_S``, DEBUG in between). It runs while
        the DB lock
        is held (so a truncate cannot land between the read and the
        delete): it must be fast and must not touch the database. Default:
        no guard, the listings prune."""
        self._lineage_prune_guard = fn

    def _lineage_prune_paused(self) -> bool:
        """Whether the installed guard holds the lineage prune back right
        now. Caller holds the lock."""
        guard = self._lineage_prune_guard
        if guard is None:
            return False
        try:
            return bool(guard())
        except Exception as e:
            now = time.monotonic()
            last = self._prune_guard_warned_at
            if last is None or now - last >= PRUNE_GUARD_WARN_INTERVAL_S:
                self._prune_guard_warned_at = now
                logger.warning(
                    "Lineage prune guard failed (%r); the T2I / I2V lists keep "
                    "rows whose media is gone until it works (repeats within "
                    "%.0f s are logged at DEBUG)",
                    e,
                    PRUNE_GUARD_WARN_INTERVAL_S,
                )
            else:
                logger.debug("Lineage prune guard failed (%r); not pruning", e)
            return True

    def _write_tombstones(
        self,
        conn: sqlite3.Connection,
        posix_paths: List[str],
        now: str,
        thumbs: Optional[Mapping[str, str]] = None,
    ) -> None:
        """Record a media_tombstones row for each path that carries training
        signal (a judgment, a category link, or a generated-image/video
        row). Must run before the media DELETE, inside the caller's
        transaction and lock -- never takes the lock itself.

        The row also keeps what a deleted graded image still teaches (spec
        "Deleting keeps the signal"): its hindsight brief and the model
        that wrote it (``hindsight_briefs`` cascades away with the media
        row); for a ✓ library image (no T2I / I2V row, so no lineage) its
        metadata prompt and model names; and ``thumbs[path]``, the
        thumbnail the caller archived from the live file
        (``training_archive``), relative to the data dir. Its
        ``embedded_model`` / ``embedded_at`` come from the ``media_hashes``
        row (which cascades away with the media row): the CLIP model the
        file was embedded with and when it was marked, '' when it was not
        embedded, NULL when its mark has no time (made before the fix:
        v7)."""
        for path in posix_paths:
            judgment = conn.execute(
                "SELECT grade, reasons, seen_at, judged_at, confirmed_at "
                "FROM media_judgments WHERE file_path = ?",
                (path,),
            ).fetchone()
            cat_names = [
                r["name"]
                for r in conn.execute(
                    "SELECT c.name FROM media_categories mc "
                    "JOIN categories c ON c.id = mc.category_id "
                    "WHERE mc.file_path = ?",
                    (path,),
                ).fetchall()
            ]
            t2i = conn.execute(
                "SELECT * FROM t2i_images WHERE file_path = ? LIMIT 1", (path,)
            ).fetchone()
            i2v = conn.execute(
                "SELECT * FROM i2v_videos WHERE file_path = ? LIMIT 1", (path,)
            ).fetchone()
            if judgment is None and not cat_names and t2i is None and i2v is None:
                continue
            media = conn.execute(
                "SELECT is_favorite FROM media WHERE file_path = ?", (path,)
            ).fetchone()
            if media is None:
                continue
            brief = conn.execute(
                "SELECT brief, model FROM hindsight_briefs WHERE file_path = ?",
                (path,),
            ).fetchone()
            prompt: Optional[str] = None
            model_names: Optional[str] = None
            if judgment is not None and self._keeps_library_prompt(
                path, judgment["grade"], t2i is not None or i2v is not None
            ):
                prompt, model_names = self._library_prompt(conn, path)
            hashes = conn.execute(
                "SELECT clip_model, has_embedding, embedding_updated_at "
                "FROM media_hashes WHERE file_path = ?",
                (path,),
            ).fetchone()
            embedded_model: Optional[str] = ""
            embedded_at: Optional[str] = None
            if hashes is not None and hashes["has_embedding"] == 1:
                if hashes["clip_model"] and hashes["embedding_updated_at"]:
                    embedded_model = str(hashes["clip_model"])
                    embedded_at = str(hashes["embedding_updated_at"])
                else:
                    embedded_model = None  # marked, but nothing says when
            self._insert_tombstone(
                conn,
                path,
                now,
                bool(media["is_favorite"]),
                dict(judgment) if judgment is not None else None,
                cat_names,
                t2i,
                i2v,
                thumb_path=(thumbs or {}).get(path),
                brief=brief["brief"] if brief is not None else None,
                brief_model=brief["model"] if brief is not None else None,
                prompt=prompt,
                model_name=model_names,
                embedded_model=embedded_model,
                embedded_at=embedded_at,
            )

    @classmethod
    def _keeps_library_prompt(
        cls, path: str, grade: Optional[str], generated: bool
    ) -> bool:
        """Whether the tombstone of ``path`` keeps its metadata prompt and
        model names (``_library_prompt``): a ✓ library image -- graded
        pass, an image, and no T2I / I2V row (``generated``; a generation's
        prompt is in its lineage). The one rule for a delete
        (``_write_tombstones``) and for the full-clean snapshot
        (``export_taste_state``), whose tombstones must match."""
        return grade == "pass" and not generated and cls._is_image_path(path)

    @staticmethod
    def _library_prompt(
        conn: sqlite3.Connection, path: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """``(metadata prompt, model names as a JSON list)`` of a library
        image -- what library hindsight reads (``writer_dataset_raw``) --
        each None when absent. A ``data`` blob that is not JSON reads as
        no prompt (guarded in SQL): it never blocks the delete. Any other
        database error is raised."""
        row = conn.execute(
            "SELECT CASE WHEN json_valid(data) "
            "THEN json_extract(data, '$.prompt') END AS prompt FROM media "
            "WHERE file_path = ?",
            (path,),
        ).fetchone()
        prompt = row["prompt"] if row is not None else None
        names = [
            str(r["index_key"])
            for r in conn.execute(
                "SELECT index_key FROM indices WHERE file_path = ? "
                "AND index_type = 'model' ORDER BY index_key",
                (path,),
            )
        ]
        return (
            prompt if isinstance(prompt, str) else None,
            json.dumps(names) if names else None,
        )

    def _insert_tombstone(
        self,
        conn: sqlite3.Connection,
        path: str,
        now: str,
        is_favorite: bool,
        judgment: Optional[Dict[str, Any]],
        cat_names: List[str],
        t2i: Optional[sqlite3.Row],
        i2v: Optional[sqlite3.Row],
        *,
        thumb_path: Optional[str] = None,
        brief: Optional[str] = None,
        brief_model: Optional[str] = None,
        prompt: Optional[str] = None,
        model_name: Optional[str] = None,
        embedded_model: Optional[str] = None,
        embedded_at: Optional[str] = None,
    ) -> None:
        """Insert one media_tombstones row. ``judgment`` is a live
        media_judgments row or a version-3 snapshot row (both carry
        ``grade``); the keyword fields are stored as given (see
        ``_write_tombstones``; ``restore_taste_state`` passes the
        snapshot's), and ``scorecard_id`` comes from the T2I lineage.
        ``embedded_model`` / ``embedded_at`` are the evidence for reading
        the FAISS index by this path: the CLIP model the file was embedded
        with and when it was marked, '' when it never was, None when
        nothing is known (a snapshot restore, a mark with no time). Only
        when it names the in-memory index's model (the installed lookup)
        and that index was loaded after the mark is the item's vector there
        read, into ``tombstone_vectors`` under that model; a skipped read
        keeps the evidence for the backfill on a later load. The legacy
        single-vector columns are no longer written. Caller
        holds the lock."""
        lineage: Optional[Dict[str, Any]] = None
        for key, row in (("t2i", t2i), ("i2v", i2v)):
            if row is not None:
                data = {k: row[k] for k in row.keys() if k != "form_state"}
                lineage = {key: data}
                break
        blob: Optional[bytes] = None
        model_key: Optional[str] = None
        if (
            embedded_model
            and _utc_epoch(embedded_at) is not None
            and self._embedding_lookup is not None
        ):
            try:
                found = self._embedding_lookup(to_native_path(path))
                if found is not None:
                    vector, key, loaded_at = found
                    # The file's own row is in the index of the model it was
                    # embedded with, from the save before its mark: an index
                    # of another model, or one loaded before that save, is
                    # not known to hold it at this path.
                    if key == embedded_model and _loaded_after_mark(
                        embedded_at, loaded_at
                    ):
                        blob = np.asarray(vector).astype(np.float32).tobytes()
                        model_key = key
            except Exception as e:
                logger.debug(f"Tombstone embedding lookup failed for {path}: {e}")
                blob, model_key = None, None
        # Copied as stored, never derived (a snapshot written before grades
        # is translated before it gets here).
        grade = judgment["grade"] if judgment is not None else None
        scorecard_id = ((lineage or {}).get("t2i") or {}).get("scorecard_id")
        # Empty unless an old SQLite kept a NOT NULL legacy column.
        fill_columns, fill_values = self._tombstone_fill
        cur = conn.execute(
            "INSERT INTO media_tombstones (file_path, deleted_at, "
            "is_favorite, grade, reasons, categories, seen_at, "
            "judged_at, confirmed_at, lineage, "
            "brief, brief_model, prompt, model_name, thumb_path, scorecard_id, "
            f"embedded_model, embedded_at{fill_columns}) VALUES (?, ?, ?, ?, ?, "
            f"?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?{', ?' * len(fill_values)})",
            (
                path,
                now,
                1 if is_favorite else 0,
                grade,
                judgment["reasons"] if judgment is not None else "[]",
                json.dumps(sorted(cat_names)),
                judgment["seen_at"] if judgment is not None else None,
                judgment["judged_at"] if judgment is not None else None,
                judgment["confirmed_at"] if judgment is not None else None,
                json.dumps(lineage, default=str) if lineage else None,
                brief,
                brief_model,
                prompt,
                model_name,
                thumb_path,
                scorecard_id if isinstance(scorecard_id, str) else None,
                embedded_model,
                embedded_at,
                *fill_values,
            ),
        )
        if blob is not None and model_key:
            conn.execute(
                "INSERT OR IGNORE INTO tombstone_vectors "
                "(tombstone_id, model_key, embedding, created_at) "
                "VALUES (?, ?, ?, ?)",
                (cur.lastrowid, model_key, blob, now),
            )

    def tombstones_for_vector_backfill(
        self, model_key: str, loaded_at: Optional[float]
    ) -> List[Tuple[int, str]]:
        """``(id, posix file_path)`` of the tombstones that may take the
        vector a FAISS index of CLIP model ``model_key``, loaded from disk
        at ``loaded_at`` (``FaissIndexManager.loaded_at``), holds at their
        path. Oldest first.

        A row there is the vector of the last file embedded at the path,
        which after a delete may be another file's (Review Focus 5), so a
        tombstone is listed only with evidence that the row is its own:

        * nothing has been embedded at the path since it was written
          (``path_rewritten = 0``: the embedding worker stamps every
          tombstone of each path it appends or overwrites), and
        * its file was embedded with ``model_key`` when it was deleted
          (``embedded_model``), the index was loaded after that mark
          (``embedded_at``, ``_loaded_after_mark``: an index loaded earlier
          may hold another file's row at the path) and it has no vector for
          that model yet; or
        * it has no evidence (``embedded_model`` NULL: written before the
          column, restored from a full-clean snapshot, or deleted with a
          mark from before the fix) and passes the
          old guards: no vector for any CLIP model (an index of another
          model was built after the file was gone), no archived thumbnail
          (the re-embedder computes its vector from its own image), and a
          path that no live media row holds now and no other tombstone
          shares (the path has had another life).

        A tombstone whose file was never embedded (``embedded_model = ''``)
        is never listed."""
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT t.id, t.file_path, t.embedded_model, t.embedded_at, "
                "t.path_rewritten, t.thumb_path IS NOT NULL AS archived, "
                "EXISTS (SELECT 1 FROM media m WHERE m.file_path = t.file_path) "
                "AS live, "
                "EXISTS (SELECT 1 FROM tombstone_vectors v "
                "WHERE v.tombstone_id = t.id) AS has_vector, "
                "EXISTS (SELECT 1 FROM tombstone_vectors v "
                "WHERE v.tombstone_id = t.id AND v.model_key = ?) AS has_model_vector "
                "FROM media_tombstones t ORDER BY t.id",
                (model_key,),
            ).fetchall()
        lives: Dict[str, int] = {}
        for r in rows:
            lives[r["file_path"]] = lives.get(r["file_path"], 0) + 1

        def eligible(r: sqlite3.Row) -> bool:
            if r["path_rewritten"]:
                return False
            if r["embedded_model"] is not None:
                return bool(
                    r["embedded_model"] == model_key
                    and not r["has_model_vector"]
                    and _loaded_after_mark(r["embedded_at"], loaded_at)
                )
            return (
                not (r["has_vector"] or r["archived"] or r["live"])
                and lives[r["file_path"]] == 1
            )

        return [(int(r["id"]), str(r["file_path"])) for r in rows if eligible(r)]

    def tombstones_needing_vectors(self, model_key: str) -> List[Tuple[int, str]]:
        """``(id, thumb_path)`` of every graded image tombstone with an
        archived thumbnail and no vector for CLIP model ``model_key``: what
        the re-embedder computes from the archive (never from the item's old
        path, which may hold another file now). Newest first: recent grades
        weigh most in training."""
        # No ORDER BY: with one, SQLite scans every tombstone in rowid order
        # instead of searching the small partial thumb index (sorted below).
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT t.id, t.file_path, t.thumb_path FROM media_tombstones t "
                "WHERE t.thumb_path IS NOT NULL AND t.grade IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM tombstone_vectors v "
                "WHERE v.tombstone_id = t.id AND v.model_key = ?)",
                (model_key,),
            ).fetchall()
        return sorted(
            (
                (int(r["id"]), str(r["thumb_path"]))
                for r in rows
                if self._is_image_path(r["file_path"])
            ),
            reverse=True,
        )

    def mark_tombstone_paths_rewritten(
        self, file_paths: Sequence[Union[str, Path]]
    ) -> int:
        """Stamp ``path_rewritten = 1`` on every tombstone at each of
        ``file_paths`` (native or POSIX): the paths whose FAISS row the
        embedding worker appended or overwrote, for any CLIP model and any
        index (a fresh one after a CLIP switch too). From then on the row at
        such a path is not known to be a tombstone's own -- it is the vector
        of the last file embedded there -- so it is never read for them by
        path (``tombstones_for_vector_backfill``). The worker calls this
        before each index save; it commits before returning and raises on a
        database error (the index must not be saved then). Returns how many
        tombstones were newly stamped."""
        posix = list(dict.fromkeys(to_posix_path(p) for p in file_paths))
        if not posix:
            return 0
        stamped = 0
        with self.lock, self._get_connection() as conn:
            for start in range(0, len(posix), 500):
                end = start + 500
                part = posix[start:end]
                marks = ",".join("?" * len(part))
                cur = conn.execute(
                    "UPDATE media_tombstones INDEXED BY idx_media_tombstones_path "
                    f"SET path_rewritten = 1 WHERE file_path IN ({marks}) "
                    "AND path_rewritten = 0",
                    part,
                )
                stamped += max(cur.rowcount, 0)
            conn.commit()
        return stamped

    def add_tombstone_vectors(self, rows: Sequence[Tuple[int, str, bytes]]) -> int:
        """Store ``(tombstone id, CLIP model key, float32 vector bytes)`` rows
        in ``tombstone_vectors``, in one transaction. A tombstone keeps the
        vector it already has for a model (INSERT OR IGNORE), and an id with
        no tombstone gets none. Returns how many were added."""
        if not rows:
            return 0
        now = self._iso(None)
        added = 0
        with self.lock, self._get_connection() as conn:
            for tomb_id, model_key, blob in rows:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO tombstone_vectors "
                    "(tombstone_id, model_key, embedding, created_at) "
                    "SELECT id, ?, ?, ? FROM media_tombstones WHERE id = ?",
                    (model_key, blob, now, tomb_id),
                )
                added += max(cur.rowcount, 0)
            conn.commit()
        return added

    def get_tombstone_vectors(self, tombstone_id: int) -> Dict[str, bytes]:
        """``{CLIP model key: float32 vector bytes}`` stored for a tombstone."""
        with self.lock, self._get_connection() as conn:
            return {
                str(r["model_key"]): bytes(r["embedding"])
                for r in conn.execute(
                    "SELECT model_key, embedding FROM tombstone_vectors "
                    "WHERE tombstone_id = ?",
                    (tombstone_id,),
                )
            }

    def list_tombstones(self) -> List[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            rows = conn.execute("SELECT * FROM media_tombstones ORDER BY id").fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["lineage"] = json.loads(d["lineage"]) if d["lineage"] else None
            out.append(d)
        return out

    def graded_image_paths(self, file_paths: Sequence[Union[str, Path]]) -> List[str]:
        """The graded (✓ or ✗) images among ``file_paths``, as stored POSIX
        paths in input order: what a delete archives a thumbnail of
        (``training_archive``; videos never are)."""
        wanted = [
            p
            for p in dict.fromkeys(to_posix_path(fp) for fp in file_paths)
            if self._is_image_path(p)
        ]
        if not wanted:
            return []
        graded: Set[str] = set()
        with self.lock, self._get_connection() as conn:
            for start in range(0, len(wanted), 500):
                end = start + 500
                part = wanted[start:end]
                marks = ",".join("?" * len(part))
                graded.update(
                    r["file_path"]
                    for r in conn.execute(
                        "SELECT file_path FROM media_judgments "
                        f"WHERE grade IS NOT NULL AND file_path IN ({marks})",
                        part,
                    )
                )
        return [p for p in wanted if p in graded]

    def tombstone_thumbs_in_use(self, thumb_paths: Sequence[str]) -> Set[str]:
        """The archived thumbnails among ``thumb_paths`` a tombstone points
        at (an index search)."""
        wanted = list(dict.fromkeys(thumb_paths))
        used: Set[str] = set()
        with self.lock, self._get_connection() as conn:
            for start in range(0, len(wanted), 500):
                end = start + 500
                part = wanted[start:end]
                marks = ",".join("?" * len(part))
                used.update(
                    r["thumb_path"]
                    for r in conn.execute(
                        "SELECT thumb_path FROM media_tombstones "
                        f"WHERE thumb_path IN ({marks})",
                        part,
                    )
                )
        return used

    def set_tombstone_brief(self, tombstone_id: int, brief: str, model: str) -> bool:
        """Store (or replace) the hindsight brief of a deleted image -- the
        briefs job writes it from the image's archived thumbnail. False
        when there is no such tombstone."""
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "UPDATE media_tombstones SET brief = ?, brief_model = ? WHERE id = ?",
                (brief, model, tombstone_id),
            )
            conn.commit()
            return int(cur.rowcount) > 0

    def _panel_ids_for_storyboard(
        self, conn: sqlite3.Connection, storyboard_id: int
    ) -> List[int]:
        return [
            int(r["id"])
            for r in conn.execute(
                "SELECT p.id AS id FROM panels p "
                "JOIN scenes s ON p.scene_id = s.id "
                "WHERE s.storyboard_id = ?",
                (storyboard_id,),
            ).fetchall()
        ]

    _STORYBOARD_OF: ClassVar[Dict[str, str]] = {
        "storyboards": "SELECT id AS sid FROM storyboards WHERE id = ?",
        "storyboard_subjects": (
            "SELECT storyboard_id AS sid FROM storyboard_subjects WHERE id = ?"
        ),
        "scenes": "SELECT storyboard_id AS sid FROM scenes WHERE id = ?",
        "panels": (
            "SELECT s.storyboard_id AS sid FROM panels p "
            "JOIN scenes s ON p.scene_id = s.id WHERE p.id = ?"
        ),
        "beats": (
            "SELECT s.storyboard_id AS sid FROM beats b "
            "JOIN panels p ON b.panel_id = p.id "
            "JOIN scenes s ON p.scene_id = s.id WHERE b.id = ?"
        ),
        "plan_versions": (
            "SELECT s.storyboard_id AS sid FROM plan_versions v "
            "JOIN scenes s ON v.scene_id = s.id WHERE v.id = ?"
        ),
    }

    def storyboard_id_of(self, table: str, row_id: int) -> Optional[int]:
        """The storyboard a row of ``table`` belongs to."""
        with self.lock, self._get_connection() as conn:
            row = conn.execute(self._STORYBOARD_OF[table], (row_id,)).fetchone()
            return int(row["sid"]) if row is not None else None

    def storyboard_id_for_panel(self, panel_id: int) -> Optional[int]:
        """Resolve a panel's storyboard id via panels -> scenes -> storyboards.

        ``get_panel`` alone doesn't carry the storyboard id, and loading the
        full tree just to find it is wasteful for the ingest hot path in
        ``StoryboardRunner._ingest_outputs`` -- this is a cheap two-JOIN
        SELECT instead.
        """
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT s.storyboard_id AS sid FROM panels p "
                "JOIN scenes s ON p.scene_id = s.id WHERE p.id = ?",
                (panel_id,),
            ).fetchone()
            return int(row["sid"]) if row is not None else None

    def panel_id_for_beat(self, beat_id: int) -> Optional[int]:
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT panel_id FROM beats WHERE id = ?", (beat_id,)
            ).fetchone()
            return int(row["panel_id"]) if row is not None else None

    def delete_panel(
        self,
        panel_id: int,
        purge_images: bool = False,
        thumbs: Optional[Mapping[str, str]] = None,
    ) -> Tuple[bool, List[str]]:
        """Delete a panel, plus any generation_jobs referencing it.

        Returns ``(deleted, purged_file_paths)``.

        ``generation_jobs.panel_id`` carries no FK/cascade (see spec §4.1:
        the panels table didn't exist yet when generation_jobs was
        created), so the job rows are deleted explicitly first. Also
        unhides the media rows any curated beat_images pointed at before
        they cascade away -- see _release_panels. With
        ``purge_images=True`` the media rows are deleted instead (unless
        still referenced elsewhere) and their native-format file paths
        returned so the caller can remove the files from disk (``thumbs``
        as in ``_purge_media_rows``).
        """
        with self.lock, self._get_connection() as conn:
            cur = conn.execute("SELECT id FROM panels WHERE id = ?", (panel_id,))
            if cur.fetchone() is None:
                return False, []
            purge_paths = self._release_panels(conn, [panel_id], purge_images)
            conn.execute("DELETE FROM panels WHERE id = ?", (panel_id,))
            deleted_files = self._purge_media_rows(conn, purge_paths, thumbs)
            conn.commit()
            return True, deleted_files

    # ---- Beats ----

    def create_beat(
        self,
        panel_id: int,
        *,
        action: str,
        sort_order: int = 0,
        duration_s: float = 4.0,
        shot_size: Optional[str] = None,
        angle: Optional[str] = None,
        lens: Optional[str] = None,
        subject_ids: Optional[List[int]] = None,
        camera_motion: Optional[str] = None,
        camera_amplitude: Optional[str] = None,
        camera_speed: Optional[str] = None,
        is_cut: int = 0,
        dialog: Optional[List[Dict[str, Any]]] = None,
        sound: Optional[str] = None,
    ) -> int:
        import json as _json

        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO beats (panel_id, sort_order, duration_s, action, "
                "shot_size, angle, lens, subject_ids, camera_motion, "
                "camera_amplitude, camera_speed, is_cut, dialog, sound) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    panel_id,
                    sort_order,
                    duration_s,
                    action,
                    shot_size,
                    angle,
                    lens,
                    _json.dumps(list(subject_ids or [])),
                    camera_motion,
                    camera_amplitude,
                    camera_speed,
                    is_cut,
                    _json.dumps(list(dialog or [])),
                    sound,
                ),
            )
            self._sync_panel_duration(conn, panel_id)
            conn.commit()
            return int(cur.lastrowid)

    def _sync_panel_duration(self, conn: sqlite3.Connection, panel_id: int) -> None:
        """panels.duration_s is derived whenever the panel has beats: the
        sum of its beats' durations. Called (same transaction) from every
        beat mutation -- create/update/delete/replace. A beat-less panel
        keeps its stored value: that number is the beats-compose rescale
        target (``rescale_beat_durations``), not a leftover. Bumps
        panels.updated_at so detail editors resync (see the CLAUDE.md
        commit-on-change rule)."""
        row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(duration_s), 0) AS total "
            "FROM beats WHERE panel_id = ?",
            (panel_id,),
        ).fetchone()
        if row is None or int(row["n"]) == 0:
            return
        conn.execute(
            "UPDATE panels SET duration_s = ?, updated_at = datetime('now') "
            "WHERE id = ? AND duration_s != ?",
            (round(float(row["total"]), 1), panel_id, round(float(row["total"]), 1)),
        )

    @staticmethod
    def _decode_beat_row(row: sqlite3.Row) -> Dict[str, Any]:
        import json as _json

        d = dict(row)
        try:
            d["dialog"] = _json.loads(d["dialog"] or "[]")
        except (ValueError, TypeError):
            d["dialog"] = []
        try:
            d["subject_ids"] = _json.loads(d["subject_ids"] or "[]")
        except (ValueError, TypeError):
            d["subject_ids"] = []
        return d

    def get_beat(self, beat_id: int) -> Optional[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM beats WHERE id = ?", (beat_id,)
            ).fetchone()
            return self._decode_beat_row(row) if row is not None else None

    def list_beats(self, panel_id: int) -> List[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM beats WHERE panel_id = ? ORDER BY sort_order, id",
                (panel_id,),
            ).fetchall()
            return [self._decode_beat_row(r) for r in rows]

    def update_beat(self, beat_id: int, **fields: Any) -> None:
        import json as _json

        unknown = set(fields) - self._BEAT_UPDATABLE
        if unknown:
            raise ValueError(f"Not updatable on beats: {', '.join(sorted(unknown))}")
        if not fields:
            return
        if "dialog" in fields:
            fields["dialog"] = _json.dumps(list(fields["dialog"] or []))
        if "subject_ids" in fields:
            fields["subject_ids"] = _json.dumps(list(fields["subject_ids"] or []))
        assignments = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [beat_id]
        with self.lock, self._get_connection() as conn:
            conn.execute(
                f"UPDATE beats SET {assignments}, "
                "updated_at = datetime('now') WHERE id = ?",
                values,
            )
            if "duration_s" in fields:
                row = conn.execute(
                    "SELECT panel_id FROM beats WHERE id = ?", (beat_id,)
                ).fetchone()
                if row is not None:
                    self._sync_panel_duration(conn, int(row["panel_id"]))
            conn.commit()

    def delete_beat(
        self,
        beat_id: int,
        purge_images: bool = False,
        thumbs: Optional[Mapping[str, str]] = None,
    ) -> Tuple[bool, List[str]]:
        """Delete a beat, releasing (or purging) its beat_images/jobs first.

        Returns ``(deleted, purged_file_paths)`` -- same contract as
        delete_panel (``thumbs`` too).
        """
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "SELECT id, panel_id FROM beats WHERE id = ?", (beat_id,)
            )
            row = cur.fetchone()
            if row is None:
                return False, []
            purge_paths = self._release_beats(conn, [beat_id], purge_images)
            conn.execute("DELETE FROM beats WHERE id = ?", (beat_id,))
            self._sync_panel_duration(conn, int(row["panel_id"]))
            deleted_files = self._purge_media_rows(conn, purge_paths, thumbs)
            conn.commit()
            return True, deleted_files

    def replace_panel_beats(
        self,
        panel_id: int,
        beats: List[Dict[str, Any]],
        purge_images: bool = False,
        thumbs: Optional[Mapping[str, str]] = None,
    ) -> Tuple[List[int], List[str]]:
        """Transactionally replace a panel's beats (compose stage 4).
        Releases the old beats' images/jobs first -- beats carry identity
        (keepers, locked prompts) since the shot/beat reorg. With
        ``purge_images=True`` (a user-confirmed destructive recompose) the
        old beats' image media rows are deleted via ``_purge_media_rows``
        instead of unhidden (``thumbs`` as there); returns
        ``(new_beat_ids, purged_files)`` where
        ``purged_files`` are native paths for the caller to trash. The
        panel's rendered clips (panel_videos) are untouched either way --
        clips are shot-scoped and survive a beats recompose."""
        import json as _json

        with self.lock, self._get_connection() as conn:
            old_ids = self._beat_ids_for_panels(conn, [panel_id])
            purge_paths = self._release_beats(conn, old_ids, purge_images)
            conn.execute("DELETE FROM beats WHERE panel_id = ?", (panel_id,))
            deleted_files = (
                self._purge_media_rows(conn, purge_paths, thumbs)
                if purge_images
                else []
            )
            new_ids: List[int] = []
            for i, b in enumerate(beats):
                cur = conn.execute(
                    "INSERT INTO beats (panel_id, sort_order, duration_s, "
                    "action, shot_size, angle, lens, subject_ids, "
                    "camera_motion, camera_amplitude, camera_speed, "
                    "is_cut, dialog, sound, light_quality, "
                    "emotional_intent, kind, exchange) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    "?, ?)",
                    (
                        panel_id,
                        b.get("sort_order", i),
                        b.get("duration_s", 4.0),
                        b["action"],
                        b.get("shot_size"),
                        b.get("angle"),
                        b.get("lens"),
                        _json.dumps(list(b.get("subject_ids") or [])),
                        b.get("camera_motion"),
                        b.get("camera_amplitude"),
                        b.get("camera_speed"),
                        int(b.get("is_cut", 0)),
                        _json.dumps(list(b.get("dialog") or [])),
                        b.get("sound"),
                        b.get("light_quality"),
                        b.get("emotional_intent"),
                        b.get("kind"),
                        b.get("exchange"),
                    ),
                )
                new_ids.append(int(cur.lastrowid))
            self._sync_panel_duration(conn, panel_id)
            conn.execute(
                "UPDATE panels SET beats_source = 'llm', beats_input_hash = NULL, "
                "beats_take = NULL WHERE id = ?",
                (panel_id,),
            )
            conn.commit()
            return new_ids, deleted_files

    # ---- Rewriting forward: fingerprints and versions ----------------------

    def set_fingerprints(
        self, by_panel: Mapping[int, Mapping[str, Union[str, int, None]]]
    ) -> None:
        """Store panel fingerprints. updated_at stays: nothing the user sees in
        an editor changed."""
        with self.lock, self._get_connection() as conn:
            for panel_id, values in by_panel.items():
                unknown = set(values) - {
                    "beats_input_hash",
                    "beats_take",
                    "video_input_hash",
                    "video_sound_hash",
                }
                if unknown:
                    raise ValueError(f"not fingerprints: {sorted(unknown)}")
                assignments = ", ".join(f"{k} = ?" for k in values)
                conn.execute(
                    f"UPDATE panels SET {assignments} WHERE id = ?",
                    [*values.values(), panel_id],
                )
            conn.commit()

    PLAN_VERSIONS_KEPT: ClassVar[int] = 10
    # What a version holds of a shot, besides its beats.
    _VERSION_PANEL: ClassVar[Tuple[str, ...]] = (
        "action",
        "subtext",
        "end_state",
        "is_turn",
        "story_shot",
        "duration_s",
        "plan_source",
        "plan_locked",
        "rewrite_from",
        "beats_source",
        "beats_input_hash",
        "video_prompt",
        "video_prompt_locked",
        "video_prompt_source",
        "video_prompt_warnings",
        "video_compiled_anchor",
        "video_compiled_at",
        "video_compiled_join",
        "video_input_hash",
        "video_sound_hash",
    )
    _VERSION_SCENE: ClassVar[Tuple[str, ...]] = (
        "brief",
        "plan_locked",
        "rewrite_from",
        "story_from",
    )

    def _save_plan_version(
        self, conn: sqlite3.Connection, scene_id: int, reason: str
    ) -> int:
        import json as _json

        scene = conn.execute(
            f"SELECT {', '.join(self._VERSION_SCENE)} FROM scenes WHERE id = ?",
            (scene_id,),
        ).fetchone()
        if scene is None:
            raise ValueError(f"no scene with id {scene_id}")
        panels = []
        for row in conn.execute(
            f"SELECT id, {', '.join(self._VERSION_PANEL)} FROM panels "
            "WHERE scene_id = ? ORDER BY sort_order, id",
            (scene_id,),
        ).fetchall():
            beats = conn.execute(
                "SELECT * FROM beats WHERE panel_id = ? ORDER BY sort_order, id",
                (row["id"],),
            ).fetchall()
            panels.append({**dict(row), "beats": [dict(b) for b in beats]})
        cur = conn.execute(
            "INSERT INTO plan_versions (scene_id, reason, data) VALUES (?, ?, ?)",
            (scene_id, reason, _json.dumps({"scene": dict(scene), "panels": panels})),
        )
        conn.execute(
            "DELETE FROM plan_versions WHERE scene_id = ? AND id NOT IN ("
            "SELECT id FROM plan_versions WHERE scene_id = ? "
            "ORDER BY id DESC LIMIT ?)",
            (scene_id, scene_id, self.PLAN_VERSIONS_KEPT),
        )
        return int(cur.lastrowid or 0)

    def save_plan_version(self, scene_id: int, reason: str) -> int:
        """Keep the scene's plan, beats and prompts as they are now."""
        with self.lock, self._get_connection() as conn:
            version_id = self._save_plan_version(conn, scene_id, reason)
            conn.commit()
            return version_id

    def restore_plan_version(self, version_id: int) -> Dict[str, Any]:
        """Bring a version back, and keep what it replaces as the scene's newest
        version, so undoing twice changes nothing. Shots made since stay. A shot
        whose beats have changed and hold images now is left as it is: putting
        its old beats back would drop them.

        Returns ``{"scene_id", "restored": [panel ids], "kept": [panel ids]}``;
        ValueError for an unknown version."""
        import json as _json

        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM plan_versions WHERE id = ?", (version_id,)
            ).fetchone()
            if row is None:
                raise ValueError("that version is gone")
            scene_id = int(row["scene_id"])
            data = _json.loads(row["data"])
            self._save_plan_version(
                conn, scene_id, "rewrite" if row["reason"] == "undo" else "undo"
            )
            conn.execute("DELETE FROM plan_versions WHERE id = ?", (version_id,))
            conn.execute(
                "UPDATE scenes SET "
                + ", ".join(f"{k} = ?" for k in self._VERSION_SCENE)
                + " WHERE id = ?",
                [*(data["scene"].get(k) for k in self._VERSION_SCENE), scene_id],
            )
            live = set(self._panel_ids_for_scene(conn, scene_id))
            restored: List[int] = []
            kept: List[int] = []
            beat_columns = {
                r["name"] for r in conn.execute("PRAGMA table_info(beats)").fetchall()
            }

            def _content(beat: Mapping[str, Any]) -> Dict[str, Any]:
                # A version saved before v9 still names the dropped columns.
                return {k: beat[k] for k in beat_columns & set(beat) - {"updated_at"}}

            for panel in data["panels"]:
                pid = int(panel["id"])
                if pid not in live:
                    continue
                now = [
                    dict(b)
                    for b in conn.execute(
                        "SELECT * FROM beats WHERE panel_id = ? "
                        "ORDER BY sort_order, id",
                        (pid,),
                    ).fetchall()
                ]
                old = panel["beats"]
                if [_content(b) for b in now] != [_content(b) for b in old]:
                    ids = [int(b["id"]) for b in now]
                    if self._beat_image_paths(conn, ids):
                        kept.append(pid)
                        continue
                    self._release_beats(conn, ids)
                    conn.execute("DELETE FROM beats WHERE panel_id = ?", (pid,))
                    for beat in old:
                        # Its images, if it had any, are gone.
                        values = {
                            k: v
                            for k, v in beat.items()
                            if k in beat_columns
                            and k not in ("updated_at", "selected_image_id")
                        }
                        conn.execute(
                            f"INSERT INTO beats ({', '.join(values)}) "
                            f"VALUES ({', '.join('?' * len(values))})",
                            list(values.values()),
                        )
                    # The user wants these beats: a render does not replace them.
                    conn.execute(
                        "UPDATE panels SET beats_take = 0 WHERE id = ?", (pid,)
                    )
                conn.execute(
                    "UPDATE panels SET "
                    + ", ".join(f"{k} = ?" for k in self._VERSION_PANEL)
                    + ", updated_at = datetime('now') WHERE id = ?",
                    # A version saved before a column was added has no value for it.
                    [*(panel.get(k) for k in self._VERSION_PANEL), pid],
                )
                restored.append(pid)
            conn.commit()
            return {"scene_id": scene_id, "restored": restored, "kept": kept}

    def apply_plan(
        self,
        scene_id: int,
        *,
        shots: Mapping[int, Tuple[Mapping[str, Any], Mapping[str, Any]]],
        followed: Mapping[int, Mapping[str, Any]],
        brief: Optional[Tuple[Optional[str], str]] = None,
        scene_followed: Optional[Mapping[str, Any]] = None,
    ) -> List[int]:
        """Write a rewrite's result in place, in one transaction: shot rows keep
        their ids, takes and length.

        ``shots``: panel id -> (plan it was rewritten from, new plan). A shot
        that was edited, locked or deleted meanwhile is skipped.
        ``followed``: the edited shots -> the plan the later ones now follow;
        an edit made meanwhile stays marked, counted from that plan. ``brief``
        is (old, new) and ``scene_followed`` the same for the scene's own
        fields. Returns the panel ids that were rewritten."""
        import json as _json

        written: List[int] = []
        with self.lock, self._get_connection() as conn:
            for pid, (before, after) in shots.items():
                keys = list(before)
                row = conn.execute(
                    f"SELECT {', '.join(keys)}, plan_locked FROM panels "
                    "WHERE id = ? AND scene_id = ?",
                    (pid, scene_id),
                ).fetchone()
                if row is None or row["plan_locked"]:
                    continue
                if any((row[k] or None) != (before[k] or None) for k in keys):
                    continue
                conn.execute(
                    "UPDATE panels SET "
                    + ", ".join(f"{k} = ?" for k in after)
                    + ", plan_source = 'llm', story_shot = NULL, "
                    "updated_at = datetime('now') "
                    "WHERE id = ?",
                    [*after.values(), pid],
                )
                written.append(pid)

            def _follow(table: str, row_id: int, plan: Mapping[str, Any]) -> None:
                row = conn.execute(
                    f"SELECT {', '.join(plan)} FROM {table} WHERE id = ?", (row_id,)
                ).fetchone()
                if row is None:
                    return
                same = all((row[k] or None) == (plan[k] or None) for k in plan)
                conn.execute(
                    f"UPDATE {table} SET rewrite_from = ? WHERE id = ?",
                    (None if same else _json.dumps(dict(plan)), row_id),
                )

            for pid, plan in followed.items():
                _follow("panels", pid, plan)
            if scene_followed is not None:
                _follow("scenes", scene_id, scene_followed)
            if brief is not None:
                conn.execute(
                    "UPDATE scenes SET brief = ? WHERE id = ? AND plan_locked = 0 "
                    "AND COALESCE(brief, '') = ?",
                    (brief[1], scene_id, brief[0] or ""),
                )
            conn.commit()
        return written

    # ---- Structure replace + tree read -----------------------------------

    def replace_storyboard_structure(
        self,
        storyboard_id: int,
        parsed: Dict[str, Any],
        purge_images: bool = False,
        thumbs: Optional[Mapping[str, str]] = None,
    ) -> List[str]:
        """Destructively replace subjects/scenes/panels from a parse result.

        ``parsed`` is the validated shape from storyboard_parse: subjects
        carry name/description; panels carry only ``action`` -- subject
        assignment now lives at the beat level (via ``subject_ids`` on
        ``create_beat``/``replace_panel_beats``), so panel-level subject
        name resolution no longer applies here. One transaction.

        Before the destructive delete (which cascades scenes -> panels ->
        beats -> beat_images), unhides the media rows any curated
        beat_images pointed at and purges generation_jobs for the panels
        (and their beats) being destroyed -- see _release_panels.
        Re-parsing an existing storyboard would otherwise leave those
        media rows hidden forever. With ``purge_images=True`` (a
        user-confirmed destructive re-parse) the generated media rows are
        deleted via ``_purge_media_rows`` instead (``thumbs`` as there);
        returns the native paths for the caller to trash (empty when not
        purging).
        """
        with self.lock:
            with self._get_connection() as conn:
                panel_ids = self._panel_ids_for_storyboard(conn, storyboard_id)
                purge_paths = self._release_panels(conn, panel_ids, purge_images)
                conn.execute(
                    "DELETE FROM storyboard_subjects WHERE storyboard_id = ?",
                    (storyboard_id,),
                )
                conn.execute(
                    "DELETE FROM scenes WHERE storyboard_id = ?", (storyboard_id,)
                )
                deleted_files = (
                    self._purge_media_rows(conn, purge_paths, thumbs)
                    if purge_images
                    else []
                )
                for i, subj in enumerate(parsed.get("subjects") or []):
                    conn.execute(
                        "INSERT INTO storyboard_subjects "
                        "(storyboard_id, name, description, sort_order) "
                        "VALUES (?, ?, ?, ?)",
                        (storyboard_id, subj["name"], subj["description"], i),
                    )
                for si, scene in enumerate(parsed.get("scenes") or []):
                    cur = conn.execute(
                        "INSERT INTO scenes (storyboard_id, sort_order, name, "
                        "location, time_of_day, mood, lighting) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            storyboard_id,
                            si,
                            scene["name"],
                            scene.get("location"),
                            scene.get("time_of_day"),
                            scene.get("mood"),
                            scene.get("lighting"),
                        ),
                    )
                    scene_id = int(cur.lastrowid)
                    for pi, panel in enumerate(scene.get("panels") or []):
                        conn.execute(
                            "INSERT INTO panels (scene_id, sort_order, action) "
                            "VALUES (?, ?, ?)",
                            (scene_id, pi, panel["action"]),
                        )
                conn.execute(
                    "UPDATE storyboards SET updated_at = datetime('now') "
                    "WHERE id = ?",
                    (storyboard_id,),
                )
                conn.commit()
                return deleted_files

    def replace_storyboard_scenes(
        self,
        storyboard_id: int,
        scenes: List[Dict[str, Any]],
        purge_images: bool = False,
        thumbs: Optional[Mapping[str, str]] = None,
    ) -> Tuple[List[int], List[str]]:
        """Destructively replace all scenes (compose stage 2); subjects are
        untouched. Releases panel media/jobs first — see _release_panels.
        With ``purge_images=True`` (a user-confirmed destructive recompose)
        the generated media rows are deleted via ``_purge_media_rows``
        instead of unhidden (``thumbs`` as there); returns
        ``(new_scene_ids, purged_files)``."""
        import json as _json

        with self.lock, self._get_connection() as conn:
            panel_ids = self._panel_ids_for_storyboard(conn, storyboard_id)
            purge_paths = self._release_panels(conn, panel_ids, purge_images)
            conn.execute("DELETE FROM scenes WHERE storyboard_id = ?", (storyboard_id,))
            deleted_files = (
                self._purge_media_rows(conn, purge_paths, thumbs)
                if purge_images
                else []
            )
            new_ids: List[int] = []
            for i, sc in enumerate(scenes):
                cur = conn.execute(
                    "INSERT INTO scenes (storyboard_id, sort_order, name, "
                    "setting, location, time_of_day, mood, "
                    "lighting, arc_beats, charge_in, charge_out, "
                    "function, brief, story_shots) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        storyboard_id,
                        i,
                        sc["name"],
                        sc.get("setting"),
                        sc.get("location"),
                        sc.get("time_of_day"),
                        sc.get("mood"),
                        sc.get("lighting"),
                        _json.dumps(list(sc.get("arc_beats") or [])),
                        sc.get("charge_in"),
                        sc.get("charge_out"),
                        sc.get("function"),
                        sc.get("brief"),
                        (
                            _json.dumps(sc["story_shots"])
                            if sc.get("story_shots")
                            else None
                        ),
                    ),
                )
                new_ids.append(int(cur.lastrowid))
            conn.execute(
                "UPDATE storyboards SET updated_at = datetime('now') " "WHERE id = ?",
                (storyboard_id,),
            )
            conn.commit()
            return new_ids, deleted_files

    def replace_scene_panels(
        self,
        scene_id: int,
        panels: List[Dict[str, Any]],
        purge_images: bool = False,
        thumbs: Optional[Mapping[str, str]] = None,
    ) -> Tuple[List[int], List[str]]:
        """Destructively replace one scene's panels (compose stage 3).
        ``panels`` carry ``action`` + ``duration_s`` -- framing/subject_ids
        now live at the beat level. With ``purge_images=True`` (a
        user-confirmed destructive recompose) the panels' generated media
        rows -- beat images and rendered clips -- are deleted via
        ``_purge_media_rows`` instead of unhidden (``thumbs`` as there);
        returns ``(new_panel_ids, purged_files)``."""
        import json as _json

        with self.lock, self._get_connection() as conn:
            old_ids = self._panel_ids_for_scene(conn, scene_id)
            purge_paths = self._release_panels(conn, old_ids, purge_images)
            conn.execute("DELETE FROM panels WHERE scene_id = ?", (scene_id,))
            # The new shots are written from the scene as it is now.
            conn.execute(
                "UPDATE scenes SET rewrite_from = NULL, story_from = NULL "
                "WHERE id = ?",
                (scene_id,),
            )
            deleted_files = (
                self._purge_media_rows(conn, purge_paths, thumbs)
                if purge_images
                else []
            )
            new_ids: List[int] = []
            for i, p in enumerate(panels):
                cur = conn.execute(
                    "INSERT INTO panels (scene_id, sort_order, action, "
                    "duration_s, is_turn, subtext, end_state, story_shot) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        scene_id,
                        i,
                        p["action"],
                        p.get("duration_s", 12.0),
                        int(p.get("is_turn", 0)),
                        p.get("subtext"),
                        p.get("end_state"),
                        _json.dumps(p["story_shot"]) if p.get("story_shot") else None,
                    ),
                )
                new_ids.append(int(cur.lastrowid))
            conn.commit()
            return new_ids, deleted_files

    def get_storyboard_tree(self, storyboard_id: int) -> Optional[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            sb_row = conn.execute(
                "SELECT * FROM storyboards WHERE id = ?", (storyboard_id,)
            ).fetchone()
            if sb_row is None:
                return None
            tree = dict(sb_row)

            subjects = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM storyboard_subjects WHERE storyboard_id = ? "
                    "ORDER BY sort_order, id",
                    (storyboard_id,),
                ).fetchall()
            ]
            tree["subjects"] = subjects

            scene_rows = conn.execute(
                "SELECT * FROM scenes WHERE storyboard_id = ? "
                "ORDER BY sort_order, id",
                (storyboard_id,),
            ).fetchall()
            scenes = []
            for scene_row in scene_rows:
                scene = self._decode_scene_row(scene_row)
                panel_rows = conn.execute(
                    "SELECT * FROM panels WHERE scene_id = ? "
                    "ORDER BY sort_order, id",
                    (scene["id"],),
                ).fetchall()
                panels = []
                for panel_row in panel_rows:
                    panel = self._decode_panel_row(panel_row)
                    beats = []
                    for br in conn.execute(
                        "SELECT * FROM beats WHERE panel_id = ? "
                        "ORDER BY sort_order, id",
                        (panel["id"],),
                    ).fetchall():
                        beat = self._decode_beat_row(br)
                        beat["images"] = []
                        for ir in conn.execute(
                            "SELECT * FROM beat_images WHERE beat_id = ? "
                            "ORDER BY variant_index, id",
                            (beat["id"],),
                        ).fetchall():
                            image = dict(ir)
                            image["file_path"] = to_native_path(image["file_path"])
                            beat["images"].append(image)
                        beats.append(beat)
                    panel["beats"] = beats
                    panel["videos"] = []
                    for vr in conn.execute(
                        "SELECT * FROM panel_videos WHERE panel_id = ? "
                        "ORDER BY variant_index, id",
                        (panel["id"],),
                    ).fetchall():
                        video = dict(vr)
                        video["file_path"] = to_native_path(video["file_path"])
                        panel["videos"].append(video)
                    panels.append(panel)
                scene["panels"] = panels
                version = conn.execute(
                    "SELECT id, reason, created_at FROM plan_versions "
                    "WHERE scene_id = ? ORDER BY id DESC LIMIT 1",
                    (scene["id"],),
                ).fetchone()
                scene["plan_version"] = dict(version) if version else None
                scenes.append(scene)
            tree["scenes"] = scenes
            return tree

    # ---- Beat images -----------------------------------------------------

    def create_beat_image(
        self,
        beat_id: int,
        *,
        file_path: str,
        seed: Optional[int] = None,
        variant_index: int = 0,
        prompt_used: Optional[str] = None,
        preset_id: Optional[int] = None,
        comfy_prompt_id: Optional[str] = None,
    ) -> int:
        posix_path = to_posix_path(file_path)
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO beat_images (beat_id, file_path, seed, "
                "variant_index, prompt_used, preset_id, comfy_prompt_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    beat_id,
                    posix_path,
                    seed,
                    variant_index,
                    prompt_used,
                    preset_id,
                    comfy_prompt_id,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)

    def list_beat_images(self, beat_id: int) -> List[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM beat_images WHERE beat_id = ? "
                "ORDER BY variant_index, id",
                (beat_id,),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["file_path"] = to_native_path(d["file_path"])
                out.append(d)
            return out

    def count_beat_images(self, beat_id: int) -> int:
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM beat_images WHERE beat_id = ?",
                (beat_id,),
            ).fetchone()
            return int(row["n"]) if row else 0

    # ---- Panel videos ----------------------------------------------------

    def create_panel_video(
        self,
        panel_id: int,
        *,
        file_path: str,
        seed: Optional[int] = None,
        variant_index: int = 0,
        prompt_used: Optional[str] = None,
        preset_id: Optional[int] = None,
        comfy_prompt_id: Optional[str] = None,
        latent_path: Optional[str] = None,
        continued_from_video_id: Optional[int] = None,
        geiru_drop: bool = False,
        tail_frames: Optional[int] = None,
        made_from: Optional[Mapping[str, Any]] = None,
    ) -> int:
        import json as _json

        posix_path = to_posix_path(file_path)
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO panel_videos (panel_id, file_path, seed, "
                "variant_index, prompt_used, preset_id, comfy_prompt_id, "
                "latent_path, continued_from_video_id, geiru_drop, tail_frames, "
                "made_from) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    panel_id,
                    posix_path,
                    seed,
                    variant_index,
                    prompt_used,
                    preset_id,
                    comfy_prompt_id,
                    latent_path,
                    continued_from_video_id,
                    int(geiru_drop),
                    tail_frames,
                    _json.dumps(made_from) if made_from else None,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)

    def set_take_ending(self, video_id: int, ending: str) -> None:
        with self.lock, self._get_connection() as conn:
            conn.execute(
                "UPDATE panel_videos SET ending = ? WHERE id = ?", (ending, video_id)
            )
            conn.commit()

    def set_take_made_from(self, video_id: int, made_from: Mapping[str, Any]) -> None:
        import json as _json

        with self.lock, self._get_connection() as conn:
            conn.execute(
                "UPDATE panel_videos SET made_from = ? WHERE id = ?",
                (_json.dumps(made_from), video_id),
            )
            conn.commit()

    def list_panel_videos(self, panel_id: int) -> List[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM panel_videos WHERE panel_id = ? "
                "ORDER BY variant_index, id",
                (panel_id,),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["file_path"] = to_native_path(d["file_path"])
                out.append(d)
            return out

    def clip_latent_names(self) -> Set[str]:
        """The latent files that some take still uses."""
        with self.lock, self._get_connection() as conn:
            return {
                str(r["latent_path"])
                for r in conn.execute(
                    "SELECT latent_path FROM panel_videos "
                    "WHERE latent_path IS NOT NULL"
                ).fetchall()
            }

    def count_panel_videos(self, panel_id: int) -> int:
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM panel_videos WHERE panel_id = ?",
                (panel_id,),
            ).fetchone()
            return int(row["n"]) if row else 0

    def delete_panel_video(self, video_id: int) -> Tuple[bool, List[str]]:
        """Delete one rendered clip completely: its panel_videos row, then
        its media row (indices/folder_items cascade with it) via
        _purge_media_rows' survival rules -- a file another take, subject
        reference, or scene reference still points at is unhidden instead
        of deleted. Returns ``(deleted, purged_file_paths)`` with
        native-format paths for the caller to remove from disk."""
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT file_path FROM panel_videos WHERE id = ?", (video_id,)
            ).fetchone()
            if row is None:
                return False, []
            conn.execute("DELETE FROM panel_videos WHERE id = ?", (video_id,))
            conn.execute(
                "UPDATE panels SET selected_video_id = NULL "
                "WHERE selected_video_id = ?",
                (video_id,),
            )
            deleted_files = self._purge_media_rows(conn, [str(row["file_path"])])
            conn.commit()
            return True, deleted_files

    # ---- i2v videos ------------------------------------------------------

    def create_i2v_video(
        self,
        *,
        source_path: str,
        file_path: str,
        prompt_used: Optional[str] = None,
        idea: Optional[str] = None,
        seed: Optional[int] = None,
        duration_s: Optional[float] = None,
        quality: Optional[str] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        steps: Optional[int] = None,
        render_s: Optional[float] = None,
        preset_id: Optional[int] = None,
        comfy_prompt_id: Optional[str] = None,
        megapixels: Optional[float] = None,
        loras: Optional[List[Dict[str, Any]]] = None,
        form_state: Optional[Dict[str, Any]] = None,
        writer_id: Optional[str] = None,
        variant_group: Optional[str] = None,
        variant_index: Optional[int] = None,
        draft_prompt: Optional[str] = None,
        edited: Optional[int] = None,
        writer_model: Optional[str] = None,
    ) -> int:
        import json as _json

        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO i2v_videos (source_path, file_path, prompt_used, "
                "idea, seed, duration_s, quality, width, height, steps, "
                "render_s, preset_id, comfy_prompt_id, megapixels, loras, "
                "form_state, writer_id, variant_group, variant_index, "
                "draft_prompt, edited, writer_model) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?)",
                (
                    to_posix_path(source_path),
                    to_posix_path(file_path),
                    prompt_used,
                    idea,
                    seed,
                    duration_s,
                    quality,
                    width,
                    height,
                    steps,
                    render_s,
                    preset_id,
                    comfy_prompt_id,
                    megapixels,
                    _json.dumps(loras) if loras is not None else None,
                    _json.dumps(form_state) if form_state is not None else None,
                    writer_id,
                    variant_group,
                    variant_index,
                    draft_prompt,
                    edited,
                    writer_model,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)

    @staticmethod
    def _i2v_video_row(row: Any) -> Dict[str, Any]:
        """One i2v_videos row as the API shape: native paths, and the two
        JSON columns parsed. Unparseable JSON reads as None so a single
        bad row can never break the dialog's clip strip."""
        import json as _json

        d = dict(row)
        d["file_path"] = to_native_path(d["file_path"])
        d["source_path"] = to_native_path(d["source_path"])
        for column, kind in (("loras", list), ("form_state", dict)):
            raw = d.get(column)
            parsed = None
            if raw:
                try:
                    parsed = _json.loads(raw)
                except (TypeError, ValueError):
                    parsed = None
            d[column] = parsed if isinstance(parsed, kind) else None
        return d

    def get_i2v_video(self, video_id: int) -> Optional[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM i2v_videos WHERE id = ?", (video_id,)
            ).fetchone()
            return self._i2v_video_row(row) if row is not None else None

    def set_i2v_video_form_state(
        self, video_id: int, form_state: Dict[str, Any]
    ) -> bool:
        """Replace a clip's EDITABLE form state. Deliberately the only
        i2v_videos update there is: the as-rendered columns (prompt_used,
        seed, quality, ...) are facts about the clip and never change."""
        import json as _json

        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "UPDATE i2v_videos SET form_state = ? WHERE id = ?",
                (_json.dumps(form_state), video_id),
            )
            conn.commit()
            return bool(cur.rowcount > 0)

    def list_i2v_videos(self, source_path: str) -> List[Dict[str, Any]]:
        """Videos generated from one source image, newest first, with
        media.is_favorite and the grade (None when ungraded) merged in.
        Rows whose media row no longer exists (deleted from the library)
        are pruned in the same call -- the JOIN is the referential
        integrity here, by design -- or, while the lineage prune guard
        holds the prune back (a full clean is running, unfinished or pending,
        ``set_lineage_prune_guard``), only left out."""
        posix = to_posix_path(source_path)
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT v.*, m.file_path AS media_path, m.is_favorite, "
                "j.grade AS judged_grade "
                "FROM i2v_videos v "
                "LEFT JOIN media m ON m.file_path = v.file_path "
                "LEFT JOIN media_judgments j ON j.file_path = v.file_path "
                "WHERE v.source_path = ? ORDER BY v.id DESC",
                (posix,),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            stale: List[int] = []
            for r in rows:
                d = self._i2v_video_row(r)
                if d.pop("media_path") is None:
                    stale.append(int(d["id"]))
                    continue
                d["is_favorite"] = bool(d.get("is_favorite"))
                d["grade"] = self._row_grade(d)
                out.append(d)
            if stale and not self._lineage_prune_paused():
                conn.execute(
                    "DELETE FROM i2v_videos WHERE id IN ("
                    + ",".join("?" * len(stale))
                    + ")",
                    stale,
                )
                conn.commit()
            return out

    def list_all_i2v_videos(
        self, limit: int = 60, before_id: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Every I2V video in the library, newest first, one page at a time
        (``before_id`` is the last id of the previous page). Same row shape
        as ``list_i2v_videos`` (``source_path`` included). Read-only: the
        inner JOIN leaves out a row whose media is gone, and nothing is
        pruned -- ``list_i2v_videos`` owns that."""
        sql = (
            "SELECT v.*, m.is_favorite, j.grade AS judged_grade "
            "FROM i2v_videos v "
            "JOIN media m ON m.file_path = v.file_path "
            "LEFT JOIN media_judgments j ON j.file_path = v.file_path "
        )
        args: List[Any] = []
        if before_id is not None:
            sql += "WHERE v.id < ? "
            args.append(before_id)
        sql += "ORDER BY v.id DESC LIMIT ?"
        args.append(limit)
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(sql, args).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = self._i2v_video_row(r)
            d["is_favorite"] = bool(d.get("is_favorite"))
            d["grade"] = self._row_grade(d)
            out.append(d)
        return out

    def list_i2v_source_paths(self) -> List[str]:
        """Native paths of every source image with at least one i2v clip
        still in the library. Feeds the "Has I2V video" smart-folder rule.
        Read-only: the media JOIN filters dangling rows rather than pruning
        them (list_i2v_videos owns the prune)."""
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT v.source_path FROM i2v_videos v "
                "JOIN media m ON m.file_path = v.file_path"
            ).fetchall()
            return [to_native_path(str(r["source_path"])) for r in rows]

    def delete_i2v_video(
        self, video_id: int, thumbs: Optional[Mapping[str, str]] = None
    ) -> Tuple[bool, List[str]]:
        """Delete one generated clip completely: its i2v_videos row, then
        its media row via _purge_media_rows' survival rules (``thumbs`` as
        there; a clip is a video, so callers have none). Returns (deleted,
        purged_native_paths): the files the media rows went with."""
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT file_path FROM i2v_videos WHERE id = ?", (video_id,)
            ).fetchone()
            if row is None:
                return False, []
            # Purge first so the tombstone can still read the lineage row.
            deleted_files = self._purge_media_rows(
                conn, [str(row["file_path"])], thumbs
            )
            conn.execute("DELETE FROM i2v_videos WHERE id = ?", (video_id,))
            conn.commit()
            return True, deleted_files

    # ---- t2i images ------------------------------------------------------

    def create_t2i_image(
        self,
        *,
        file_path: str,
        batch_id: Optional[str] = None,
        model: Optional[str] = None,
        preset_id: Optional[int] = None,
        caption: Optional[str] = None,
        prompt_used: Optional[str] = None,
        negative_used: Optional[str] = None,
        seed: Optional[int] = None,
        prompt_seed: Optional[int] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        megapixels: Optional[float] = None,
        aspect_ratio: Optional[str] = None,
        loras: Optional[List[Dict[str, Any]]] = None,
        render_s: Optional[float] = None,
        comfy_prompt_id: Optional[str] = None,
        form_state: Optional[Dict[str, Any]] = None,
        writer_id: Optional[str] = None,
        variant_group: Optional[str] = None,
        variant_index: Optional[int] = None,
        draft_prompt: Optional[str] = None,
        edited: Optional[int] = None,
        writer_model: Optional[str] = None,
        scorecard_id: Optional[str] = None,
        resolved_caption: Optional[str] = None,
        direction: Optional[str] = None,
        prompt_categories: Optional[List[str]] = None,
    ) -> int:
        """Record one generated picture: its as-rendered facts, plus the
        form_state the dialog will load when its tile is selected. Raises
        sqlite3.IntegrityError for a file_path that already has a row."""
        import json as _json

        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO t2i_images (file_path, batch_id, model, preset_id, "
                "caption, prompt_used, negative_used, seed, prompt_seed, width, "
                "height, megapixels, aspect_ratio, loras, render_s, "
                "comfy_prompt_id, form_state, writer_id, variant_group, "
                "variant_index, draft_prompt, edited, writer_model, scorecard_id, "
                "resolved_caption, direction, prompt_categories) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?, ?)",
                (
                    to_posix_path(file_path),
                    batch_id,
                    model,
                    preset_id,
                    caption,
                    prompt_used,
                    negative_used,
                    seed,
                    prompt_seed,
                    width,
                    height,
                    megapixels,
                    aspect_ratio,
                    _json.dumps(loras) if loras is not None else None,
                    render_s,
                    comfy_prompt_id,
                    _json.dumps(form_state) if form_state is not None else None,
                    writer_id,
                    variant_group,
                    variant_index,
                    draft_prompt,
                    edited,
                    writer_model,
                    scorecard_id,
                    resolved_caption,
                    direction,
                    (
                        _json.dumps(list(prompt_categories))
                        if prompt_categories is not None
                        else None
                    ),
                ),
            )
            conn.commit()
            return int(cur.lastrowid)

    # media LEFT JOIN: a NULL media_path marks a row whose media is gone.
    _T2I_IMAGE_SELECT: ClassVar[str] = (
        "SELECT t.*, m.file_path AS media_path, m.is_favorite, "
        "j.grade AS judged_grade "
        "FROM t2i_images t LEFT JOIN media m ON m.file_path = t.file_path "
        "LEFT JOIN media_judgments j ON j.file_path = t.file_path"
    )
    # media INNER JOIN: only the rows whose media exists (a paused listing,
    # which prunes nothing, lets SQLite skip the rest).
    _T2I_LIVE_IMAGE_SELECT: ClassVar[str] = (
        "SELECT t.*, m.file_path AS media_path, m.is_favorite, "
        "j.grade AS judged_grade "
        "FROM t2i_images t JOIN media m ON m.file_path = t.file_path "
        "LEFT JOIN media_judgments j ON j.file_path = t.file_path"
    )

    @staticmethod
    def _row_grade(d: Dict[str, Any]) -> Optional[Grade]:
        """Pop ``judged_grade`` off a list row: the stored grade, else None."""
        grade = d.pop("judged_grade", None)
        return grade if grade in GRADES else None

    @staticmethod
    def _t2i_image_row(row: Any) -> Dict[str, Any]:
        """One _T2I_IMAGE_SELECT row as the API shape: native path plus
        file_name, is_favorite as a bool, the grade (None when ungraded),
        and the JSON columns parsed.
        Unparseable or wrong-shape JSON reads as None so a single bad row
        can never break the dialog's strip."""
        import json as _json

        d = dict(row)
        d.pop("media_path", None)
        posix = str(d["file_path"])
        d["file_path"] = to_native_path(posix)
        d["file_name"] = posix.rsplit("/", 1)[-1]
        d["is_favorite"] = bool(d.get("is_favorite"))
        d["grade"] = DatabaseManager._row_grade(d)
        # A scorecard image with no grade yet: the dialog hides its writer,
        # variant and prompt until it is graded ✓ or ✗. ★ never reveals it
        # (the writer would show before the grade).
        d["scorecard_blind"] = d.get("scorecard_id") is not None and d["grade"] is None
        for column, kind in (
            ("loras", list),
            ("form_state", dict),
            ("prompt_categories", list),
        ):
            raw = d.get(column)
            parsed = None
            if raw:
                try:
                    parsed = _json.loads(raw)
                except (TypeError, ValueError):
                    parsed = None
            d[column] = parsed if isinstance(parsed, kind) else None
        return d

    def get_t2i_image(self, image_id: int) -> Optional[Dict[str, Any]]:
        """One image in the same shape list_t2i_images returns (so a PATCH
        can answer with a row the strip can drop in). Never prunes."""
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                self._T2I_IMAGE_SELECT + " WHERE t.id = ?", (image_id,)
            ).fetchone()
            return self._t2i_image_row(row) if row is not None else None

    def set_t2i_image_form_state(
        self, image_id: int, form_state: Dict[str, Any]
    ) -> bool:
        """Replace an image's EDITABLE form state. Deliberately the only
        t2i_images update there is: the as-rendered columns (prompt_used,
        seed, model, ...) are facts about the picture and never change."""
        import json as _json

        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "UPDATE t2i_images SET form_state = ? WHERE id = ?",
                (_json.dumps(form_state), image_id),
            )
            conn.commit()
            return bool(cur.rowcount > 0)

    def list_t2i_images(
        self, limit: int = 60, before_id: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Generated images newest first, with media.is_favorite merged in.
        ``before_id`` pages: only rows with a smaller id. Rows whose media
        row no longer exists (deleted from the library) are pruned in the
        same call -- the JOIN is the referential integrity here, by design
        -- and the page is refilled past them, because the strip treats a
        short page as the last one. While the lineage prune guard holds
        the prune back (a full clean is running, unfinished or pending,
        ``set_lineage_prune_guard``) they are only left out, by ONE inner
        JOIN query: the refill loop would walk thousands of dangling rows a
        round trip at a time under the lock, and has nothing to prune."""
        out: List[Dict[str, Any]] = []
        stale: List[int] = []
        cursor = before_id
        with self.lock, self._get_connection() as conn:
            # Read once, under the lock: a truncate cannot land between
            # this read and the delete below.
            if limit > 0 and self._lineage_prune_paused():
                sql = self._T2I_LIVE_IMAGE_SELECT
                args: List[Any] = []
                if before_id is not None:
                    sql += " WHERE t.id < ?"
                    args.append(before_id)
                args.append(limit)
                return [
                    self._t2i_image_row(r)
                    for r in conn.execute(sql + " ORDER BY t.id DESC LIMIT ?", args)
                ]
            while len(out) < limit:
                want = limit - len(out)
                if cursor is None:
                    rows = conn.execute(
                        self._T2I_IMAGE_SELECT + " ORDER BY t.id DESC LIMIT ?",
                        (want,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        self._T2I_IMAGE_SELECT
                        + " WHERE t.id < ? ORDER BY t.id DESC LIMIT ?",
                        (cursor, want),
                    ).fetchall()
                for r in rows:
                    cursor = int(r["id"])
                    if r["media_path"] is None:
                        stale.append(cursor)
                    else:
                        out.append(self._t2i_image_row(r))
                if len(rows) < want:
                    break
            if stale:
                for start in range(0, len(stale), 500):
                    chunk = stale[start : start + 500]
                    conn.execute(
                        "DELETE FROM t2i_images WHERE id IN ("
                        + ",".join("?" * len(chunk))
                        + ")",
                        chunk,
                    )
                conn.commit()
        return out

    def generated_paths_without_media(self) -> List[str]:
        """Native paths of the T2I images and I2V clips whose media row is
        missing, each once. Generated output enters the library through
        ComfyClient's ingest, usually outside every scan folder, so after a
        full clean the folder walk never brings it back: the scan route
        re-ingests the ones still on disk. Read-only."""
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT t.file_path FROM t2i_images t WHERE NOT EXISTS "
                "(SELECT 1 FROM media m WHERE m.file_path = t.file_path) "
                "UNION SELECT v.file_path FROM i2v_videos v WHERE NOT EXISTS "
                "(SELECT 1 FROM media m WHERE m.file_path = v.file_path)"
            ).fetchall()
        return [to_native_path(str(r["file_path"])) for r in rows]

    def list_t2i_paths(self) -> List[str]:
        """Native paths of every generated image still in the library, in
        creation order. Feeds the "Generated with T2I" smart-folder rule.
        Read-only: the media JOIN filters dangling rows rather than pruning
        them (list_t2i_images owns the prune)."""
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT t.file_path FROM t2i_images t "
                "JOIN media m ON m.file_path = t.file_path ORDER BY t.id"
            ).fetchall()
            return [to_native_path(str(r["file_path"])) for r in rows]

    def delete_t2i_image(
        self, image_id: int, thumbs: Optional[Mapping[str, str]] = None
    ) -> Tuple[bool, List[str]]:
        """Delete one generated image completely: its t2i_images row, then
        its media row (indices and folder_items cascade) via
        _purge_media_rows' survival rules -- a file a storyboard still
        references is released, not purged; ``thumbs`` (``{posix path:
        archived thumbnail}``) goes onto the tombstone. Returns (deleted,
        purged_native_paths): the files the media rows went with."""
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT file_path FROM t2i_images WHERE id = ?", (image_id,)
            ).fetchone()
            if row is None:
                return False, []
            # Purge first so the tombstone can still read the lineage row.
            deleted_files = self._purge_media_rows(
                conn, [str(row["file_path"])], thumbs
            )
            conn.execute("DELETE FROM t2i_images WHERE id = ?", (image_id,))
            conn.commit()
            return True, deleted_files

    def select_beat_image(self, beat_id: int, image_id: Optional[int]) -> bool:
        """Set a beat's keeper. Unhides the new keeper's media row, re-hides
        the previous keeper's. image_id=None clears the selection."""
        with self.lock:
            with self._get_connection() as conn:
                beat = conn.execute(
                    "SELECT selected_image_id FROM beats WHERE id = ?",
                    (beat_id,),
                ).fetchone()
                if beat is None:
                    return False
                new_path = None
                if image_id is not None:
                    row = conn.execute(
                        "SELECT file_path FROM beat_images "
                        "WHERE id = ? AND beat_id = ?",
                        (image_id, beat_id),
                    ).fetchone()
                    if row is None:
                        return False
                    new_path = row["file_path"]
                old_id = beat["selected_image_id"]
                if old_id is not None and old_id != image_id:
                    old = conn.execute(
                        "SELECT file_path FROM beat_images WHERE id = ?",
                        (old_id,),
                    ).fetchone()
                    if old is not None:
                        conn.execute(
                            "UPDATE media SET hidden = 1 WHERE file_path = ?",
                            (old["file_path"],),
                        )
                if new_path is not None:
                    conn.execute(
                        "UPDATE media SET hidden = 0 WHERE file_path = ?",
                        (new_path,),
                    )
                conn.execute(
                    "UPDATE beats SET selected_image_id = ?, "
                    "updated_at = datetime('now') WHERE id = ?",
                    (image_id, beat_id),
                )
                conn.commit()
                return True

    # ---- Generation-job panel lookups --------------------------------------

    def latest_jobs_for_panels(self, panel_ids: List[int]) -> Dict[int, Dict[str, Any]]:
        """Latest (max id) generation_jobs row per panel."""
        if not panel_ids:
            return {}
        placeholders = ",".join("?" * len(panel_ids))
        sql = (
            "SELECT gj.* FROM generation_jobs gj "
            "JOIN (SELECT panel_id, MAX(id) AS mid FROM generation_jobs "
            f"WHERE panel_id IN ({placeholders}) GROUP BY panel_id) m "
            "ON gj.id = m.mid"
        )
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(sql, panel_ids).fetchall()
            return {int(r["panel_id"]): dict(r) for r in rows}

    def latest_jobs_for_beats(self, beat_ids: List[int]) -> Dict[int, Dict[str, Any]]:
        """Latest (max id) generation_jobs row per beat."""
        if not beat_ids:
            return {}
        placeholders = ",".join("?" * len(beat_ids))
        sql = (
            "SELECT gj.* FROM generation_jobs gj "
            "JOIN (SELECT beat_id, MAX(id) AS mid FROM generation_jobs "
            f"WHERE beat_id IN ({placeholders}) GROUP BY beat_id) m "
            "ON gj.id = m.mid"
        )
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(sql, beat_ids).fetchall()
            return {int(r["beat_id"]): dict(r) for r in rows}

    def save_media_batch(self, media_list: List[Media]) -> int:
        saved_count = 0
        with self.batch_writer() as conn:
            for media in media_list:
                try:
                    # Convert file_path to POSIX format for storage
                    posix_path = to_posix_path(media.file_path)
                    conn.execute(
                        self._MEDIA_UPSERT_SQL,
                        self._media_upsert_params(media, posix_path),
                    )

                    self._update_indices(conn, media)
                    saved_count += 1
                except Exception as e:
                    logger.error(
                        f"Failed to save media in batch {media.file_path}: {e}"
                    )

        return saved_count

    def get_media(self, file_path: Path) -> Optional[Media]:
        try:
            with self._get_connection() as conn:
                # Convert to POSIX format for database lookup
                posix_path = to_posix_path(file_path)
                row = conn.execute(
                    "SELECT data FROM media WHERE file_path = ?", (posix_path,)
                ).fetchone()

                if row:
                    return Media.from_json(row["data"])  # type: ignore[attr-defined,no-any-return]
                return None
        except Exception as e:
            logger.error(f"Failed to get media {file_path}: {e}")
            return None

    def get_all_media(self) -> List[Media]:
        media_list = []
        try:
            with self._get_connection() as conn:
                rows = conn.execute("SELECT data FROM media ORDER BY created_at DESC")
                for row in rows:
                    try:
                        media = Media.from_json(row["data"])  # type: ignore[attr-defined]
                        media_list.append(media)
                    except Exception as e:
                        logger.error(f"Failed to decode media: {e}")
        except Exception as e:
            logger.error(f"Failed to get all media: {e}")

        return media_list

    def get_all_media_with_details(self) -> List[Media]:
        """Load all media with favorite status and playback speed in a single query.

        This eliminates N+1 query problems by fetching data, is_favorite, and
        playback_speed together instead of making separate queries per item.
        """
        media_list = []
        try:
            with self._get_connection() as conn:
                rows = conn.execute(
                    "SELECT data, is_favorite, playback_speed FROM media ORDER BY created_at DESC"
                )
                for row in rows:
                    try:
                        media = Media.from_json_fast(row["data"])
                        media.is_favorite = bool(row["is_favorite"])
                        if row["playback_speed"] is not None:
                            media.playback_speed = float(row["playback_speed"])
                        media_list.append(media)
                    except Exception as e:
                        logger.error(f"Failed to decode media: {e}")
        except Exception as e:
            logger.error(f"Failed to get all media with details: {e}")

        return media_list

    @staticmethod
    def _media_summary_sql(
        favorites_only: bool, sort: str, include_hidden: bool
    ) -> str:
        """The grid summary's media read. Every column it projects is in
        both covering indexes (``idx_media_summary_added`` /
        ``_modified``), so it never touches the main table."""
        order_clause = {
            "date_modified": "modified_at DESC",
            # file_name sort happens in the service layer (Python basename
            # extraction) — SQLite has no cheap basename function.
        }.get(sort, "created_at DESC")
        conditions = []
        if favorites_only:
            conditions.append("is_favorite = 1")
        if not include_hidden:
            conditions.append("hidden = 0")
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        return (
            "SELECT file_path, is_favorite, playback_speed, "
            "width, height, file_size, frame_rate, duration, "
            "modified_at, created_at, "
            "camera_make, camera_model, datetime_original, "
            "gps_latitude, gps_longitude, orientation, hidden "
            f"FROM media {where} ORDER BY {order_clause}"
        )

    # The grades the grid summary carries (tile badges, the ``grade``
    # smart-folder rule), answered from the (grade, file_path) index alone
    # and visiting graded rows only. A separate read, not a JOIN: the grade
    # is not a media column, and a LEFT JOIN probes media_judgments once per
    # media row (measured on 12K files / 4K graded: the whole call +18 %,
    # vs +6 % for this ~1 ms read; on 50K files +26 % vs +6 %), while the
    # media read keeps its covering-index plan untouched.
    _SUMMARY_GRADES_SQL: ClassVar[str] = (
        "SELECT file_path, grade FROM media_judgments "
        "WHERE grade IN ('pass', 'fail')"
    )

    def get_all_media_summaries(
        self,
        favorites_only: bool = False,
        sort: str = "date_added",
        include_hidden: bool = False,
    ) -> List[Dict[str, Any]]:
        """Return a per-file summary tailored for the thumbnail grid.

        All media fields live on columns (see the ``_init_database``
        migration that materializes ``width``, ``height``, ``file_size``,
        ``frame_rate``, ``duration`` and ``modified_at`` off the JSON
        blob). A projection across these narrow columns skips the 700+ MB
        of overflow pages a ``json_extract`` query would have to page in.
        ``grade`` (``"pass"`` / ``"fail"`` / None) comes from
        ``_SUMMARY_GRADES_SQL``, read in the same snapshot.
        """
        sql = self._media_summary_sql(favorites_only, sort, include_hidden)
        out: List[Dict[str, Any]] = []
        video_exts = {".mp4", ".webm", ".mov"}
        try:
            with self._get_connection() as conn:
                # One read transaction: the grades and the rows are the same
                # moment of the database.
                conn.execute("BEGIN")
                grades = {
                    r["file_path"]: r["grade"]
                    for r in conn.execute(self._SUMMARY_GRADES_SQL)
                }
                upscaled = {
                    r[0] for r in conn.execute("SELECT file_path FROM upscale_records")
                }
                rows = conn.execute(sql).fetchall()
                conn.commit()
                for row in rows:
                    file_path = to_native_path(row["file_path"])
                    ext = Path(file_path).suffix.lower()
                    playback = row["playback_speed"]
                    out.append(
                        {
                            "file_path": file_path,
                            "is_favorite": bool(row["is_favorite"]),
                            "is_video": ext in video_exts,
                            "playback_speed": (
                                float(playback) if playback is not None else None
                            ),
                            "width": row["width"],
                            "height": row["height"],
                            "file_size": row["file_size"],
                            "frame_rate": row["frame_rate"],
                            "duration": row["duration"],
                            "modified_at": row["modified_at"],
                            "created_at": row["created_at"],
                            "camera_make": row["camera_make"],
                            "camera_model": row["camera_model"],
                            "datetime_original": row["datetime_original"],
                            "gps_latitude": row["gps_latitude"],
                            "gps_longitude": row["gps_longitude"],
                            "orientation": row["orientation"],
                            "hidden": bool(row["hidden"]),
                            "grade": grades.get(row["file_path"]),
                            "upscaled": row["file_path"] in upscaled,
                        }
                    )
        except Exception as e:
            logger.error(f"Failed to get media summaries: {e}")
        return out

    def get_grade(self, file_path: str) -> Optional[Grade]:
        """One item's grade (✓ ``pass`` / ✗ ``fail``), None when ungraded or
        unknown -- from ``media_judgments.grade``. For a single summary row
        (the ★ PATCH response). A failed read raises: it is not "no
        grade", and answering None would clear the item's badge."""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT grade FROM media_judgments WHERE file_path = ?",
                (to_posix_path(file_path),),
            ).fetchone()
        grade = row["grade"] if row is not None else None
        return grade if grade in GRADES else None

    def get_media_with_details(self, file_path: Path) -> Optional[Media]:
        """Load a single media item with favorite status and playback speed.

        Args:
            file_path: Path to the media file

        Returns:
            Media object with is_favorite and playback_speed set, or None if not found
        """
        try:
            with self._get_connection() as conn:
                # Convert to POSIX format for database lookup
                posix_path = to_posix_path(file_path)
                row = conn.execute(
                    "SELECT data, is_favorite, playback_speed FROM media WHERE file_path = ?",
                    (posix_path,),
                ).fetchone()

                if row:
                    media = Media.from_json_fast(row["data"])
                    media.is_favorite = bool(row["is_favorite"])
                    if row["playback_speed"] is not None:
                        media.playback_speed = float(row["playback_speed"])
                    return media
                return None
        except Exception as e:
            logger.error(f"Failed to get media with details {file_path}: {e}")
            return None

    def delete_media(self, file_path: Path, thumb_path: Optional[str] = None) -> bool:
        """Delete one media row (indices etc. cascade), tombstoning it first
        when it carries training signal; ``thumb_path`` is the thumbnail
        the caller archived from the live file (``training_archive``), kept
        on the tombstone. False when there was no row or the delete failed
        (logged)."""
        try:
            with self.lock:
                with self._get_connection() as conn:
                    # Convert to POSIX format for database lookup
                    posix_path = to_posix_path(file_path)
                    # Delete from media table (indices will cascade delete)
                    self._write_tombstones(
                        conn,
                        [posix_path],
                        self._iso(None),
                        {posix_path: thumb_path} if thumb_path else None,
                    )
                    cursor = conn.execute(
                        "DELETE FROM media WHERE file_path = ?", (posix_path,)
                    )
                    conn.commit()
                    return cursor.rowcount > 0  # type: ignore[no-any-return]
        except Exception as e:
            logger.error(f"Failed to delete media {file_path}: {e}")
            return False

    def delete_media_batch(
        self,
        file_paths: List[Path],
        thumbs: Optional[Mapping[str, str]] = None,
    ) -> int:
        """Delete multiple media items in a single transaction.

        This is much faster than calling delete_media() repeatedly because
        it uses a single commit for all deletes instead of one per item.
        ``thumbs`` maps a stored POSIX path to its archived thumbnail (the
        stale-file cleanup has none: its files are gone).

        Returns the number of items successfully deleted.
        """
        if not file_paths:
            return 0

        try:
            with self.lock:
                with self._get_connection() as conn:
                    # Convert paths to POSIX format for database lookup
                    path_tuples = [(to_posix_path(fp),) for fp in file_paths]
                    self._write_tombstones(
                        conn,
                        list(dict.fromkeys(t[0] for t in path_tuples)),
                        self._iso(None),
                        thumbs,
                    )
                    conn.executemany(
                        "DELETE FROM media WHERE file_path = ?", path_tuples
                    )
                    conn.commit()
                    return len(file_paths)
        except Exception as e:
            logger.error(f"Failed to batch delete media: {e}")
            return 0

    def get_existing_file_paths(self) -> Set[str]:
        try:
            with self._get_connection() as conn:
                cursor = conn.execute("SELECT file_path FROM media")
                # Convert paths from POSIX storage format to native format
                return {to_native_path(row["file_path"]) for row in cursor}
        except Exception as e:
            logger.error(f"Failed to get existing file paths: {e}")
            return set()

    def get_favorite_file_paths(self) -> List[str]:
        """Return all file paths flagged as favorite."""
        try:
            with self._get_connection() as conn:
                cursor = conn.execute(
                    "SELECT file_path FROM media WHERE is_favorite = 1"
                )
                return [to_native_path(row["file_path"]) for row in cursor]
        except Exception as e:
            logger.error(f"Failed to get favorite file paths: {e}")
            return []

    def search_by_index(self, index_type: str, term: str) -> Set[str]:
        try:
            with self._get_connection() as conn:
                rows = conn.execute(
                    """
                    SELECT DISTINCT file_path
                    FROM indices
                    WHERE index_type = ? AND index_key = ?
                """,
                    (index_type, term.lower()),
                )

                # Convert paths from POSIX storage format to native format
                return {to_native_path(row["file_path"]) for row in rows}
        except Exception as e:
            logger.error(f"Index search failed for {index_type}:{term}: {e}")
            return set()

    def get_tag_path_index(self, keys: List[str]) -> Dict[str, List[str]]:
        """Return ``{tag_key: [file_path, ...]}`` for the given tag keys only.

        Smart folders usually reference a handful of tags, not the whole
        universe. Fetching every tag row (``~100k+`` on real libraries) just
        to populate a client-side cache put a multi-megabyte JSON blob
        through the DB lock on every app refresh, blocking the media list
        query behind it. The caller hands us the exact keys it needs.
        """
        if not keys:
            return {}
        out: Dict[str, List[str]] = {k: [] for k in keys}
        try:
            with self._get_connection() as conn:
                placeholders = ",".join("?" for _ in keys)
                rows = conn.execute(
                    f"SELECT index_key, file_path FROM indices "
                    f"WHERE index_type = 'tag' AND index_key IN ({placeholders})",
                    list(keys),
                ).fetchall()
                for row in rows:
                    out[row["index_key"]].append(to_native_path(row["file_path"]))
        except Exception as e:
            logger.error(f"Failed to fetch tag path index: {e}")
        return out

    def get_tags_for_file(self, file_path: Path) -> List[Tuple[str, str]]:
        """Return every tag attached to ``file_path`` with its source.

        Tags are stored in ``indices`` with ``index_type='tag'`` and a
        ``source`` of ``'prompt'``, ``'clip'``, ``'vlm'``, ``'both'``
        (prompt+clip), or ``'vlm+prompt'``. Returns ``(name, source)``
        tuples so the UI can render per-source styling.
        """
        try:
            with self._get_connection() as conn:
                posix_path = to_posix_path(file_path)
                rows = conn.execute(
                    "SELECT index_key, source FROM indices "
                    "WHERE file_path = ? AND index_type = 'tag' "
                    "ORDER BY index_key",
                    (posix_path,),
                )
                return [(row["index_key"], row["source"] or "prompt") for row in rows]
        except Exception as e:
            logger.error(f"Failed to get tags for {file_path}: {e}")
            return []

    def _update_indices(self, conn: sqlite3.Connection, media: Media) -> None:
        """Refresh non-tag indices and prompt-source tag rows for ``media``.

        VLM-source tag rows survive a rescan unchanged (the embedding/VLM
        worker writes them separately via ``add_tag_indices``). Prompt-source
        rows are torn down and rebuilt from the freshly-parsed metadata.
        """
        posix_path = to_posix_path(media.file_path)

        # Drop non-tag rows (we'll rebuild them) and pure prompt-tag rows.
        # Tag rows with source IN ('clip', 'vlm', 'both', 'vlm+prompt') are
        # preserved across this DELETE — but the 'both' / 'vlm+prompt' rows
        # need their prompt half rewritten below.
        conn.execute(
            "DELETE FROM indices WHERE file_path = ? AND "
            "(index_type != 'tag' OR source IS NULL OR source = 'prompt')",
            (posix_path,),
        )
        # Demote 'both' (clip+prompt) → 'clip' so the upsert below can
        # promote back to 'both' for tags the new prompt still contains.
        conn.execute(
            "UPDATE indices SET source = 'clip' "
            "WHERE file_path = ? AND index_type = 'tag' AND source = 'both'",
            (posix_path,),
        )
        # Demote 'vlm+prompt' → 'vlm' for the same reason.
        conn.execute(
            "UPDATE indices SET source = 'vlm' "
            "WHERE file_path = ? AND index_type = 'tag' AND source = 'vlm+prompt'",
            (posix_path,),
        )

        non_tag_rows: List[tuple] = []
        prompt_tag_keys: List[str] = []
        for index_type, index_key, source in self._generate_indices(media):
            if index_type == "tag" and source == "prompt":
                prompt_tag_keys.append(index_key)
            else:
                non_tag_rows.append((index_type, index_key, posix_path, source))

        if non_tag_rows:
            conn.executemany(
                "INSERT INTO indices (index_type, index_key, file_path, source) "
                "VALUES (?, ?, ?, ?)",
                non_tag_rows,
            )
        # Re-insert prompt-source tags. Collisions promote to the merged
        # source name (both / vlm+prompt) per the same case ladder used in
        # _add_prompt_tags.
        for key in prompt_tag_keys:
            conn.execute(
                "INSERT INTO indices (index_type, index_key, file_path, source) "
                "VALUES ('tag', ?, ?, 'prompt') "
                "ON CONFLICT(index_type, index_key, file_path) DO UPDATE SET "
                "source = CASE "
                "  WHEN indices.source = 'clip' THEN 'both' "
                "  WHEN indices.source = 'both' THEN 'both' "
                "  WHEN indices.source = 'vlm' THEN 'vlm+prompt' "
                "  WHEN indices.source = 'vlm+prompt' THEN 'vlm+prompt' "
                "  ELSE 'prompt' END",
                (key, posix_path),
            )

    # ------------------------------------------------------------------
    # Durable VLM tag queue
    # ------------------------------------------------------------------

    def enqueue_tags(self, paths: Iterable[Union[str, Path]]) -> int:
        """Queue ``paths`` (native or POSIX) for VLM tagging. A path already
        queued, or with no media row, is skipped. Returns how many rows were
        added."""
        posix = list(dict.fromkeys(to_posix_path(p) for p in paths))
        if not posix:
            return 0
        now = datetime.now(timezone.utc).isoformat()
        added = 0
        with self.lock, self._get_connection() as conn:
            for path in posix:
                added += conn.execute(
                    "INSERT OR IGNORE INTO vlm_tag_queue (file_path, enqueued_at) "
                    "SELECT file_path, ? FROM media WHERE file_path = ?",
                    (now, path),
                ).rowcount
            conn.commit()
        return added

    def queued_tag_paths(self, paths: Iterable[Union[str, Path]]) -> "set[str]":
        """The POSIX forms of those of ``paths`` already in the queue."""
        posix = list(dict.fromkeys(to_posix_path(p) for p in paths))
        found: "set[str]" = set()
        with self.lock, self._get_connection() as conn:
            for start in range(0, len(posix), 500):
                part = posix[start : start + 500]
                marks = ",".join("?" * len(part))
                found.update(
                    r[0]
                    for r in conn.execute(
                        "SELECT file_path FROM vlm_tag_queue "
                        f"WHERE file_path IN ({marks})",
                        part,
                    )
                )
        return found

    def next_tag_batch(self, limit: int) -> List[str]:
        """Up to ``limit`` queued POSIX paths, oldest first, skipping rows
        that failed ``MAX_TAG_ATTEMPTS`` times."""
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT file_path FROM vlm_tag_queue WHERE attempts < ? "
                "ORDER BY enqueued_at, rowid LIMIT ?",
                (MAX_TAG_ATTEMPTS, limit),
            ).fetchall()
        return [r[0] for r in rows]

    def finish_tag(self, path: Union[str, Path]) -> None:
        """Remove ``path`` from the queue (its tags are written, or the file
        is gone)."""
        with self.lock, self._get_connection() as conn:
            conn.execute(
                "DELETE FROM vlm_tag_queue WHERE file_path = ?", (to_posix_path(path),)
            )
            conn.commit()

    def fail_tag(self, path: Union[str, Path], error: str) -> bool:
        """Count a failed attempt on ``path``. Returns True when it was the
        last allowed one and the row was removed."""
        posix = to_posix_path(path)
        with self.lock, self._get_connection() as conn:
            conn.execute(
                "UPDATE vlm_tag_queue SET attempts = attempts + 1, last_error = ? "
                "WHERE file_path = ?",
                (error[:500], posix),
            )
            removed = conn.execute(
                "DELETE FROM vlm_tag_queue WHERE file_path = ? AND attempts >= ?",
                (posix, MAX_TAG_ATTEMPTS),
            ).rowcount
            if removed:
                conn.execute(
                    "INSERT OR IGNORE INTO vlm_tag_exhausted (file_path) "
                    "SELECT file_path FROM media WHERE file_path = ?",
                    (posix,),
                )
            conn.commit()
        return bool(removed)

    def mark_tag_exhausted(self, path: Union[str, Path]) -> None:
        """Record that tagging ``path`` produced nothing: hygiene leaves it
        alone until a forced retag."""
        with self.lock, self._get_connection() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO vlm_tag_exhausted (file_path) "
                "SELECT file_path FROM media WHERE file_path = ?",
                (to_posix_path(path),),
            )
            conn.commit()

    def clear_tag_exhausted(self, paths: Iterable[Union[str, Path]]) -> int:
        """Forget that tagging gave up on ``paths`` (a forced retag)."""
        posix = list(dict.fromkeys(to_posix_path(p) for p in paths))
        cleared = 0
        with self.lock, self._get_connection() as conn:
            for start in range(0, len(posix), 500):
                part = posix[start : start + 500]
                marks = ",".join("?" * len(part))
                cleared += conn.execute(
                    f"DELETE FROM vlm_tag_exhausted WHERE file_path IN ({marks})",
                    part,
                ).rowcount
            conn.commit()
        return cleared

    def tag_queue_count(self) -> int:
        """Rows still waiting to be tagged (failed-out rows are gone)."""
        with self.lock, self._get_connection() as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM vlm_tag_queue WHERE attempts < ?",
                    (MAX_TAG_ATTEMPTS,),
                ).fetchone()[0]
            )

    def images_without_vlm_tags(self, *, for_hygiene: bool = False) -> List[str]:
        """POSIX paths of library images with no VLM-sourced tag row.

        ``for_hygiene`` is the background check's list: it leaves out T2I /
        I2V output (generated images are not retro-tagged) and the images
        tagging gave up on (``vlm_tag_exhausted``)."""
        from metascan.core.vlm_client import VlmClient

        extra = (
            " AND m.file_path NOT IN (SELECT file_path FROM t2i_images)"
            " AND m.file_path NOT IN (SELECT file_path FROM i2v_videos)"
            " AND m.file_path NOT IN (SELECT file_path FROM vlm_tag_exhausted)"
            if for_hygiene
            else ""
        )
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT m.file_path FROM media m WHERE NOT EXISTS ("
                "SELECT 1 FROM indices i WHERE i.file_path = m.file_path "
                "AND i.index_type = 'tag' AND i.source IN ('vlm', 'vlm+prompt'))"
                + extra
            ).fetchall()
        return [
            r[0]
            for r in rows
            if VlmClient.is_image_path(Path(r[0]))  # videos never enter the queue
        ]

    def add_tag_indices(
        self, file_path: Path, tags: List[str], source: str = "clip"
    ) -> None:
        """Add or merge tag rows sourced from ``source`` for ``file_path``.

        Sources:
          - ``prompt`` — extracted from generation metadata.
          - ``clip``   — CLIP retrieval over the vocabulary.
          - ``vlm``    — generative tagger (Qwen3-VL).

        Merge rules (spec §7.4):
          - vlm × clip → preserve vlm (CLIP cannot overwrite VLM).
          - clip × vlm → replace clip rows with vlm.
          - vlm × prompt or prompt × vlm → upsert to ``vlm+prompt``.
          - clip × prompt or prompt × clip → upsert to ``both`` (legacy name
            for ``clip+prompt``).
          - vlm × vlm → wholesale replace existing vlm tags.
        """
        if source not in ("prompt", "clip", "vlm"):
            raise ValueError(
                f"tag source must be one of prompt/clip/vlm, got {source!r}"
            )
        if not tags:
            return
        posix_path = to_posix_path(file_path)

        try:
            with self.lock:
                with self._get_connection() as conn:
                    if source == "vlm":
                        self._add_vlm_tags(conn, posix_path, tags)
                    elif source == "clip":
                        self._add_clip_tags(conn, posix_path, tags)
                    else:  # prompt
                        self._add_prompt_tags(conn, posix_path, tags)
                    conn.commit()
        except Exception as e:
            logger.error(f"Failed to add {source} tag indices for {file_path}: {e}")

    def add_clip_tag_indices_batch(
        self, items: Sequence[Tuple[Union[str, Path], List[str]]]
    ) -> None:
        """``add_tag_indices(path, tags, source="clip")`` for many files in
        one transaction (the embedding worker's per-batch write). A file
        whose rows fail is logged and skipped; the others are kept."""
        rows = [(to_posix_path(p), tags) for p, tags in items if tags]
        if not rows:
            return
        try:
            with self.lock, self._get_connection() as conn:
                # One transaction: each file's rows in a savepoint inside it.
                conn.execute("BEGIN")
                for posix_path, tags in rows:
                    conn.execute("SAVEPOINT clip_tags")
                    try:
                        self._add_clip_tags(conn, posix_path, tags)
                        conn.execute("RELEASE clip_tags")
                    except Exception as e:
                        conn.execute("ROLLBACK TO clip_tags")
                        conn.execute("RELEASE clip_tags")
                        logger.error(
                            f"Failed to add clip tag indices for {posix_path}: {e}"
                        )
                conn.commit()
        except Exception as e:
            logger.error(f"Failed to add clip tag indices for {len(rows)} files: {e}")

    def _add_vlm_tags(
        self, conn: sqlite3.Connection, posix_path: str, tags: List[str]
    ) -> None:
        """Replace clip-source tags wholesale; merge with prompt-source.

        VLM is the authoritative tagger when it runs, so existing
        clip / clip+prompt rows are downgraded — clip rows are deleted, and
        the prompt half of ``both`` rows is preserved by demoting to prompt.
        Existing vlm / vlm+prompt rows are wholesale replaced (re-tag).
        """
        conn.execute(
            "DELETE FROM indices WHERE file_path=? AND index_type='tag' "
            "AND source IN ('vlm', 'vlm+prompt')",
            (posix_path,),
        )
        conn.execute(
            "DELETE FROM indices WHERE file_path=? AND index_type='tag' "
            "AND source='clip'",
            (posix_path,),
        )
        conn.execute(
            "UPDATE indices SET source='prompt' "
            "WHERE file_path=? AND index_type='tag' AND source='both'",
            (posix_path,),
        )
        for t in tags:
            if not t:
                continue
            conn.execute(
                "INSERT INTO indices (index_type, index_key, file_path, source) "
                "VALUES ('tag', ?, ?, 'vlm') "
                "ON CONFLICT(index_type, index_key, file_path) DO UPDATE SET "
                "source = CASE "
                "  WHEN indices.source = 'prompt' THEN 'vlm+prompt' "
                "  WHEN indices.source = 'vlm+prompt' THEN 'vlm+prompt' "
                "  ELSE excluded.source END",
                (t.lower(), posix_path),
            )

    def _add_clip_tags(
        self, conn: sqlite3.Connection, posix_path: str, tags: List[str]
    ) -> None:
        """Insert clip-source tags. Skipped if any vlm row exists for this
        file (vlm wins). Merges with prompt-source rows to ``both``."""
        row = conn.execute(
            "SELECT 1 FROM indices WHERE file_path=? AND index_type='tag' "
            "AND source IN ('vlm', 'vlm+prompt') LIMIT 1",
            (posix_path,),
        ).fetchone()
        if row is not None:
            return
        for t in tags:
            if not t:
                continue
            conn.execute(
                "INSERT INTO indices (index_type, index_key, file_path, source) "
                "VALUES ('tag', ?, ?, 'clip') "
                "ON CONFLICT(index_type, index_key, file_path) DO UPDATE SET "
                "source = CASE "
                "  WHEN indices.source = 'prompt' THEN 'both' "
                "  WHEN indices.source = 'both' THEN 'both' "
                "  ELSE excluded.source END",
                (t.lower(), posix_path),
            )

    def _add_prompt_tags(
        self, conn: sqlite3.Connection, posix_path: str, tags: List[str]
    ) -> None:
        """Insert prompt-source tags. Merges with both clip and vlm rows."""
        for t in tags:
            if not t:
                continue
            conn.execute(
                "INSERT INTO indices (index_type, index_key, file_path, source) "
                "VALUES ('tag', ?, ?, 'prompt') "
                "ON CONFLICT(index_type, index_key, file_path) DO UPDATE SET "
                "source = CASE "
                "  WHEN indices.source = 'clip' THEN 'both' "
                "  WHEN indices.source = 'both' THEN 'both' "
                "  WHEN indices.source = 'vlm' THEN 'vlm+prompt' "
                "  WHEN indices.source = 'vlm+prompt' THEN 'vlm+prompt' "
                "  ELSE excluded.source END",
                (t.lower(), posix_path),
            )

    def _generate_indices(self, media: Media) -> List[tuple]:
        """Returns ``(index_type, index_key, source)`` triples. ``source`` is
        non-NULL only for tag rows — see the ``indices.source`` column.
        Callers writing non-tag rows should pass ``source=None``."""
        indices: List[tuple] = []

        if media.metadata_source:
            indices.append(("source", media.metadata_source.lower(), None))

        # Add index for each model in the list
        if media.model:
            for model_name in media.model:
                if model_name:  # Skip empty strings
                    indices.append(("model", model_name.lower(), None))

        indices.append(("ext", media.file_extension, None))

        if media.camera_make:
            indices.append(("camera_make", media.camera_make.strip().lower(), None))
        if media.camera_model:
            indices.append(("camera_model", media.camera_model.strip().lower(), None))
        if media.gps_latitude is not None and media.gps_longitude is not None:
            indices.append(("has_gps", "yes", None))

        # Add reverse index for the fully qualified file path (in POSIX format)
        path_str = to_posix_path(media.file_path).lower()
        indices.append(("path", path_str, None))

        # Tag rows coming from media.tags are sourced from the prompt
        # tokenizer (see scanner.py). CLIP-sourced tags are written later
        # by the embedding worker via add_tag_indices().
        for tag in media.tags:
            indices.append(("tag", tag.lower(), "prompt"))

        if media.prompt:
            filtered_words = self.prompt_tokenizer.tokenize(media.prompt)
            for word in filtered_words:
                indices.append(("prompt", word, None))

        for lora in media.loras:
            indices.append(("lora", lora.lora_name.lower(), None))

        return indices

    def get_filter_data(
        self, sort_order: str = "count"
    ) -> Dict[str, List[Dict[str, Any]]]:
        filter_data: Dict[str, List[Dict[str, Any]]] = {}
        try:
            with self._get_connection() as conn:
                # Choose sort order
                if sort_order == "alphabetical":
                    order_clause = "ORDER BY index_type, index_key ASC"
                else:  # default to count
                    order_clause = "ORDER BY index_type, count DESC, index_key"

                query = f"""
                    SELECT index_type, index_key, COUNT(*) as count
                    FROM indices
                    GROUP BY index_type, index_key
                    {order_clause}
                """

                rows = conn.execute(query).fetchall()

                for row in rows:
                    index_type = row["index_type"]
                    if index_type not in filter_data:
                        filter_data[index_type] = []

                    filter_data[index_type].append(
                        {"key": row["index_key"], "count": row["count"]}
                    )
        except Exception as e:
            logger.error(f"Failed to get filter data: {e}")
        return filter_data

    def get_filtered_media_paths(self, filters: Dict[str, List[str]]) -> Set[str]:
        if not filters:
            return set()

        try:
            with self._get_connection() as conn:
                # Start with all media paths
                result_set = None

                for index_type, index_keys in filters.items():
                    if index_keys:  # Skip empty lists
                        # Get paths matching this filter type
                        if index_type == "path":
                            # Special handling for path filters - use LIKE for prefix matching
                            # Convert path to POSIX format for database query
                            path_prefix = to_posix_path(index_keys[0]).lower()
                            query = """
                                SELECT DISTINCT file_path
                                FROM indices
                                WHERE index_type = 'path' AND index_key LIKE ?
                            """
                            rows = conn.execute(query, [f"{path_prefix}%"])
                        else:
                            # Regular filter handling for other types
                            # Multiple values within same type use OR logic
                            placeholders = ",".join(["?" for _ in index_keys])
                            query = f"""
                                SELECT DISTINCT file_path
                                FROM indices
                                WHERE index_type = ? AND index_key IN ({placeholders})
                            """
                            params = [index_type] + list(index_keys)
                            rows = conn.execute(query, params)

                        # Get paths for this filter (convert from POSIX to native)
                        current_paths = {
                            to_native_path(row["file_path"]) for row in rows
                        }

                        # Apply AND logic between different filter types
                        if result_set is None:
                            result_set = current_paths
                        else:
                            result_set = result_set.intersection(current_paths)

                        # Early exit if no matches
                        if not result_set:
                            return set()

                return result_set if result_set is not None else set()
        except Exception as e:
            logger.error(f"Failed to get filtered media paths: {e}")
            return set()

    # ------------------------------------------------------------------
    # Judgments (taste-rating capture)
    # ------------------------------------------------------------------
    # Every public method takes self.lock once and delegates to the private
    # helpers below, which take an open connection and never touch the lock
    # (it is a plain, non-reentrant Lock).

    @staticmethod
    def _iso(now: Optional[datetime]) -> str:
        return (now or datetime.now(timezone.utc)).isoformat()

    @staticmethod
    def _log_judgment_event(
        conn: sqlite3.Connection,
        posix_path: str,
        event: str,
        created_at: str,
        score_shown: Optional[float] = None,
        reason: Optional[str] = None,
        category: Optional[str] = None,
    ) -> None:
        conn.execute(
            "INSERT INTO judgment_events "
            "(file_path, event, reason, category, score_shown, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (posix_path, event, reason, category, score_shown, created_at),
        )

    @staticmethod
    def _read_media_categories(
        conn: sqlite3.Connection, posix_path: str
    ) -> List[CategoryRef]:
        rows = conn.execute(
            "SELECT c.id, c.name FROM media_categories mc "
            "JOIN categories c ON c.id = mc.category_id "
            "WHERE mc.file_path = ? ORDER BY c.name COLLATE NOCASE, c.id",
            (posix_path,),
        ).fetchall()
        return [CategoryRef(id=r["id"], name=r["name"]) for r in rows]

    def _read_judgment(
        self, conn: sqlite3.Connection, posix_path: str
    ) -> Optional[JudgmentState]:
        """★ from ``media.is_favorite``, the grade and its reasons from
        ``media_judgments.grade`` -- never from the legacy ``passed`` column
        or any event. Reasons describe the grade: none without one."""
        media = conn.execute(
            "SELECT is_favorite FROM media WHERE file_path = ?", (posix_path,)
        ).fetchone()
        if media is None:
            return None
        row = conn.execute(
            "SELECT grade, reasons, seen_at, judged_at, confirmed_at "
            "FROM media_judgments WHERE file_path = ?",
            (posix_path,),
        ).fetchone()
        grade: Optional[Grade] = None
        if row is not None and row["grade"] in GRADES:
            grade = row["grade"]
        reasons: List[str] = []
        if row is not None and grade is not None:
            try:
                reasons = [r for r in json.loads(row["reasons"]) if r in REASONS]
            except (TypeError, ValueError):
                reasons = []
        return JudgmentState(
            file_path=posix_path,
            favorite=bool(media["is_favorite"]),
            grade=grade,
            reasons=reasons,
            seen_at=row["seen_at"] if row is not None else None,
            judged_at=row["judged_at"] if row is not None else None,
            confirmed_at=row["confirmed_at"] if row is not None else None,
            categories=self._read_media_categories(conn, posix_path),
        )

    @staticmethod
    def _ensure_judgment_row(conn: sqlite3.Connection, posix_path: str) -> None:
        conn.execute(
            "INSERT INTO media_judgments (file_path) VALUES (?) "
            "ON CONFLICT(file_path) DO NOTHING",
            (posix_path,),
        )

    _GRADE_EVENTS: ClassVar[Dict[Optional[str], str]] = {
        "pass": EVENT_GRADE_PASS,
        "fail": EVENT_GRADE_FAIL,
        None: EVENT_GRADE_CLEAR,
    }

    @staticmethod
    def _write_grade(
        conn: sqlite3.Connection, posix_path: str, grade: Optional[Grade], ts: str
    ) -> None:
        """Store a new (or cleared) grade: the reasons go (they described
        the other grade), ``judged_at = confirmed_at = ts``, ``seen_at`` if
        unset. Caller holds the lock and commits."""
        DatabaseManager._ensure_judgment_row(conn, posix_path)
        conn.execute(
            "UPDATE media_judgments SET grade = ?, reasons = '[]', "
            "judged_at = ?, confirmed_at = ?, seen_at = COALESCE(seen_at, ?) "
            "WHERE file_path = ?",
            (grade, ts, ts, ts, posix_path),
        )

    def _apply_grade(
        self,
        conn: sqlite3.Connection,
        posix_path: str,
        grade: Optional[Grade],
        score_shown: Optional[float],
        now: Optional[datetime],
    ) -> Optional[JudgmentState]:
        """Set the grade; never touches ★. The same grade again refreshes
        ``confirmed_at`` only (re-grading restarts the decay clock) and logs
        nothing; a change or a clear logs ``grade_pass`` / ``grade_fail`` /
        ``grade_clear`` with ``score_shown``. Clearing an ungraded item is
        a no-op. Caller holds the lock and commits."""
        current = self._read_judgment(conn, posix_path)
        if current is None:
            return None
        ts = self._iso(now)
        if grade == current.grade:
            if grade is not None:
                conn.execute(
                    "UPDATE media_judgments SET confirmed_at = ? WHERE file_path = ?",
                    (ts, posix_path),
                )
            return self._read_judgment(conn, posix_path)
        self._log_judgment_event(
            conn, posix_path, self._GRADE_EVENTS[grade], ts, score_shown
        )
        self._write_grade(conn, posix_path, grade, ts)
        return self._read_judgment(conn, posix_path)

    def _apply_favorite(
        self,
        conn: sqlite3.Connection,
        posix_path: str,
        is_favorite: bool,
        now: Optional[datetime],
    ) -> bool:
        """Set ★ only: ``media.is_favorite`` plus a ``favorite`` /
        ``unfavorite`` event when it changes. Never touches the grade, its
        reasons or any judgment timestamp; ★ is not a rating, so the event
        carries no score. False when the media row is missing. Caller holds
        the lock and commits."""
        row = conn.execute(
            "SELECT is_favorite FROM media WHERE file_path = ?", (posix_path,)
        ).fetchone()
        if row is None:
            return False
        if bool(row["is_favorite"]) == is_favorite:
            return True
        conn.execute(
            "UPDATE media SET is_favorite = ?, updated_at = CURRENT_TIMESTAMP "
            "WHERE file_path = ?",
            (1 if is_favorite else 0, posix_path),
        )
        self._log_judgment_event(
            conn,
            posix_path,
            "favorite" if is_favorite else "unfavorite",
            self._iso(now),
        )
        return True

    def get_judgment(self, file_path: str) -> Optional[JudgmentState]:
        posix_path = to_posix_path(file_path)
        with self.lock, self._get_connection() as conn:
            return self._read_judgment(conn, posix_path)

    def get_media_categories(self, file_path: str) -> List[CategoryRef]:
        posix_path = to_posix_path(file_path)
        with self.lock, self._get_connection() as conn:
            return self._read_media_categories(conn, posix_path)

    @staticmethod
    def _clean_category_name(name: str) -> str:
        name = (name or "").strip()
        if not name or len(name) > CATEGORY_NAME_MAX:
            raise ValueError("invalid_name")
        return name

    def create_category(self, name: str) -> CategoryRef:
        name = self._clean_category_name(name)
        with self.lock, self._get_connection() as conn:
            try:
                cur = conn.execute(
                    "INSERT INTO categories (name, created_at) VALUES (?, ?)",
                    (name, self._iso(None)),
                )
            except sqlite3.IntegrityError:
                raise ValueError("duplicate_name") from None
            conn.commit()
            assert cur.lastrowid is not None
            return CategoryRef(id=int(cur.lastrowid), name=name)

    def list_categories(self) -> List[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT c.id, c.name, c.created_at, "
                "(SELECT COUNT(*) FROM media_categories mc "
                " WHERE mc.category_id = c.id) AS item_count "
                "FROM categories c ORDER BY c.name COLLATE NOCASE, c.id"
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "name": r["name"],
                    "item_count": r["item_count"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    def rename_category(self, category_id: int, name: str) -> Optional[CategoryRef]:
        name = self._clean_category_name(name)
        with self.lock, self._get_connection() as conn:
            if (
                conn.execute(
                    "SELECT 1 FROM categories WHERE id = ?", (category_id,)
                ).fetchone()
                is None
            ):
                return None
            try:
                conn.execute(
                    "UPDATE categories SET name = ? WHERE id = ?",
                    (name, category_id),
                )
            except sqlite3.IntegrityError:
                raise ValueError("duplicate_name") from None
            conn.commit()
            return CategoryRef(id=category_id, name=name)

    def delete_category(self, category_id: int) -> bool:
        with self.lock, self._get_connection() as conn:
            cat = conn.execute(
                "SELECT name FROM categories WHERE id = ?", (category_id,)
            ).fetchone()
            if cat is None:
                return False
            ts = self._iso(None)
            linked = conn.execute(
                "SELECT file_path FROM media_categories WHERE category_id = ?",
                (category_id,),
            ).fetchall()
            for r in linked:
                self._log_judgment_event(
                    conn,
                    r["file_path"],
                    "category_off",
                    ts,
                    category=cat["name"],
                )
            conn.execute("DELETE FROM categories WHERE id = ?", (category_id,))
            conn.commit()
            return True

    def _link_category(
        self,
        conn: sqlite3.Connection,
        posix_path: str,
        category_id: int,
        category_name: str,
        source: str,
        ts: str,
        score_shown: Optional[float] = None,
    ) -> bool:
        """Link a media row to a category; log category_on only for a new link.

        Caller holds the lock and commits.
        """
        cur = conn.execute(
            "INSERT INTO media_categories "
            "(file_path, category_id, source, assigned_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(file_path, category_id) DO NOTHING",
            (posix_path, category_id, source, ts),
        )
        if cur.rowcount <= 0:
            return False
        self._log_judgment_event(
            conn,
            posix_path,
            "category_on",
            ts,
            score_shown,
            category=category_name,
        )
        return True

    def add_media_categories(
        self, file_paths: List[str], category_id: int, source: str
    ) -> int:
        if source not in CATEGORY_SOURCES:
            raise ValueError("invalid_source")
        with self.lock, self._get_connection() as conn:
            cat = conn.execute(
                "SELECT name FROM categories WHERE id = ?", (category_id,)
            ).fetchone()
            if cat is None:
                raise ValueError("unknown_category")
            ts = self._iso(None)
            added = 0
            for posix_path in dict.fromkeys(to_posix_path(p) for p in file_paths):
                if (
                    conn.execute(
                        "SELECT 1 FROM media WHERE file_path = ?", (posix_path,)
                    ).fetchone()
                    is None
                ):
                    continue
                if self._link_category(
                    conn, posix_path, category_id, cat["name"], source, ts
                ):
                    added += 1
            conn.commit()
            return added

    def remove_media_categories(self, file_paths: List[str], category_id: int) -> int:
        with self.lock, self._get_connection() as conn:
            cat = conn.execute(
                "SELECT name FROM categories WHERE id = ?", (category_id,)
            ).fetchone()
            if cat is None:
                return 0
            ts = self._iso(None)
            removed = 0
            for posix_path in dict.fromkeys(to_posix_path(p) for p in file_paths):
                cur = conn.execute(
                    "DELETE FROM media_categories "
                    "WHERE file_path = ? AND category_id = ?",
                    (posix_path, category_id),
                )
                if cur.rowcount > 0:
                    removed += 1
                    self._log_judgment_event(
                        conn,
                        posix_path,
                        "category_off",
                        ts,
                        category=cat["name"],
                    )
            conn.commit()
            return removed

    def _sticky_category_name(
        self, conn: sqlite3.Connection, sticky_category_id: Optional[int]
    ) -> Optional[str]:
        """The sticky category's name, None without one; ValueError
        ``unknown_category`` for an id that does not exist."""
        if sticky_category_id is None:
            return None
        cat = conn.execute(
            "SELECT name FROM categories WHERE id = ?", (sticky_category_id,)
        ).fetchone()
        if cat is None:
            raise ValueError("unknown_category")
        return str(cat["name"])

    def _link_sticky(
        self,
        conn: sqlite3.Connection,
        posix_path: str,
        state: JudgmentState,
        sticky_category_id: Optional[int],
        category_name: Optional[str],
        score_shown: Optional[float],
        now: Optional[datetime],
    ) -> JudgmentState:
        """Link the sticky category (source ``sticky``) after a grade; the
        state re-read when the link is new. Caller holds the lock."""
        if category_name is None or sticky_category_id is None:
            return state
        if self._link_category(
            conn,
            posix_path,
            sticky_category_id,
            category_name,
            "sticky",
            self._iso(now),
            score_shown,
        ):
            reread = self._read_judgment(conn, posix_path)
            if reread is not None:
                return reread
        return state

    def set_grade(
        self,
        file_path: str,
        grade: Optional[Grade],
        score_shown: Optional[float] = None,
        now: Optional[datetime] = None,
        sticky_category_id: Optional[int] = None,
    ) -> Optional[JudgmentState]:
        """Grade an item ✓ ``pass`` / ✗ ``fail``, or clear it (None). See
        ``_apply_grade``; ★ is never touched. The sticky category is linked
        on a non-null grade only. None when the media row is missing;
        ValueError ``unknown_grade`` / ``unknown_category``."""
        if grade is not None and grade not in GRADES:
            raise ValueError("unknown_grade")
        posix_path = to_posix_path(file_path)
        with self.lock, self._get_connection() as conn:
            category_name = (
                self._sticky_category_name(conn, sticky_category_id)
                if grade is not None
                else None
            )
            state = self._apply_grade(conn, posix_path, grade, score_shown, now)
            if state is None:
                return None
            state = self._link_sticky(
                conn,
                posix_path,
                state,
                sticky_category_id,
                category_name,
                score_shown,
                now,
            )
            conn.commit()
            return state

    def set_favorite_state(
        self, file_path: str, is_favorite: bool, now: Optional[datetime] = None
    ) -> Optional[JudgmentState]:
        """★ only (see ``_apply_favorite``); the judgment state after, None
        when the media row is missing. Database errors propagate (the
        judgments route); ``set_favorite`` is the legacy boolean form."""
        posix_path = to_posix_path(file_path)
        with self.lock, self._get_connection() as conn:
            if not self._apply_favorite(conn, posix_path, is_favorite, now):
                return None
            conn.commit()
            return self._read_judgment(conn, posix_path)

    def set_reason(
        self,
        file_path: str,
        reason: str,
        on: bool,
        score_shown: Optional[float] = None,
        now: Optional[datetime] = None,
    ) -> Optional[JudgmentState]:
        if reason not in REASONS:
            raise ValueError("unknown_reason")
        posix_path = to_posix_path(file_path)
        with self.lock, self._get_connection() as conn:
            state = self._read_judgment(conn, posix_path)
            if state is None:
                return None
            # Reasons describe a grade (★ is not one).
            if state.grade is None:
                raise ValueError("no_grade")
            if (reason in state.reasons) == on:
                return state
            reasons = set(state.reasons)
            if on:
                reasons.add(reason)
            else:
                reasons.discard(reason)
            ordered = [r for r in REASONS if r in reasons]
            ts = self._iso(now)
            self._ensure_judgment_row(conn, posix_path)
            conn.execute(
                "UPDATE media_judgments SET reasons = ? WHERE file_path = ?",
                (json.dumps(ordered), posix_path),
            )
            self._log_judgment_event(
                conn,
                posix_path,
                "reason_on" if on else "reason_off",
                ts,
                score_shown,
                reason=reason,
            )
            conn.commit()
            return self._read_judgment(conn, posix_path)

    def mark_seen(
        self,
        file_path: str,
        now: Optional[datetime] = None,
        score_shown: Optional[float] = None,
    ) -> Optional[JudgmentState]:
        """Record that the item was seen: ``seen_at`` and one ``seen`` event,
        the first time only. Viewing teaches nothing, so a later view never
        refreshes ``confirmed_at`` (there is no reconfirm). ``score_shown``
        is the taste score on screen at dwell time, kept on the event."""
        posix_path = to_posix_path(file_path)
        with self.lock, self._get_connection() as conn:
            state = self._read_judgment(conn, posix_path)
            if state is None:
                return None
            if state.seen_at is not None:
                return state
            ts = self._iso(now)
            self._ensure_judgment_row(conn, posix_path)
            conn.execute(
                "UPDATE media_judgments SET seen_at = ? WHERE file_path = ?",
                (ts, posix_path),
            )
            self._log_judgment_event(conn, posix_path, "seen", ts, score_shown)
            conn.commit()
            return self._read_judgment(conn, posix_path)

    def list_judgment_events(
        self, file_path: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            if file_path is None:
                rows = conn.execute(
                    "SELECT * FROM judgment_events ORDER BY id"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM judgment_events WHERE file_path = ? ORDER BY id",
                    (to_posix_path(file_path),),
                ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Taste scorer: training rows, models, scores
    # ------------------------------------------------------------------

    @staticmethod
    def _is_image_path(path: str) -> bool:
        from metascan.core.taste_examples import is_image_path

        return is_image_path(path)

    # The ✓ images among a list of paths, answered from the (grade,
    # file_path) index alone (covering: no table row, and never the media
    # table, whose data blob sits before every column).
    _PASS_PATHS_SQL: ClassVar[str] = (
        "SELECT file_path FROM media_judgments "
        "INDEXED BY idx_media_judgments_grade "
        "WHERE grade = 'pass' AND file_path IN ({marks})"
    )

    def pass_prompt_candidates(
        self, paths: List[str], model_id: Optional[str] = None
    ) -> Dict[str, str]:
        """``{posix_path: prompt}`` for the ✓ images (grade ``pass``; ★ and
        views never count) among ``paths`` whose prompt is known:
        ``t2i_images.prompt_used`` first, else the library metadata prompt.
        Videos and blank prompts are left out.

        With ``model_id`` (a ``MODEL_PROFILES`` id) only items of that model
        family are kept; the rule is ``taste_examples.matches_model_family``'s
        module docstring. Cheap by construction: the grades come from the
        covering ``idx_media_judgments_grade`` (``_PASS_PATHS_SQL``), and
        ``data`` is opened only for ✓ library items that have no T2I
        prompt. Callers pass a bounded list (a FAISS top-k)."""
        from metascan.core.taste_examples import matches_model_family

        wanted = list(
            dict.fromkeys(
                to_posix_path(p) for p in paths if self._is_image_path(str(p))
            )
        )
        if not wanted:
            return {}
        out: Dict[str, str] = {}
        chunk = 500
        with self.lock, self._get_connection() as conn:
            for start in range(0, len(wanted), chunk):
                part = wanted[start : start + chunk]
                marks = ",".join("?" * len(part))
                pass_paths = [
                    r["file_path"]
                    for r in conn.execute(
                        self._PASS_PATHS_SQL.format(marks=marks), part
                    )
                ]
                if not pass_paths:
                    continue
                fmarks = ",".join("?" * len(pass_paths))
                t2i: Dict[str, Tuple[Optional[str], Optional[str]]] = {
                    r["file_path"]: (r["model"], r["prompt_used"])
                    for r in conn.execute(
                        "SELECT file_path, model, prompt_used FROM t2i_images "
                        f"WHERE file_path IN ({fmarks})",
                        pass_paths,
                    )
                }
                # Metadata model names, only where no T2I row names the model.
                models: Dict[str, List[str]] = {}
                unnamed = [p for p in pass_paths if not t2i.get(p, (None, None))[0]]
                if model_id is not None and unnamed:
                    umarks = ",".join("?" * len(unnamed))
                    for r in conn.execute(
                        "SELECT file_path, index_key FROM indices "
                        f"WHERE index_type = 'model' AND file_path IN ({umarks})",
                        unnamed,
                    ):
                        models.setdefault(r["file_path"], []).append(r["index_key"])

                def family_ok(path: str) -> bool:
                    if model_id is None:
                        return True
                    t2i_model = t2i.get(path, (None, None))[0]
                    if t2i_model:
                        return t2i_model == model_id
                    return matches_model_family(models.get(path, []), model_id)

                kept = [p for p in pass_paths if family_ok(p)]
                need = [
                    p for p in kept if not (t2i.get(p, (None, None))[1] or "").strip()
                ]
                metadata: Dict[str, str] = {}
                if need:
                    nmarks = ",".join("?" * len(need))
                    for r in conn.execute(
                        "SELECT file_path, json_extract(data, '$.prompt') AS prompt "
                        f"FROM media WHERE file_path IN ({nmarks})",
                        need,
                    ):
                        if isinstance(r["prompt"], str) and r["prompt"].strip():
                            metadata[r["file_path"]] = r["prompt"]
                for p in kept:
                    used = t2i.get(p, (None, None))[1]
                    if used and used.strip():
                        out[p] = used
                    elif p in metadata:
                        out[p] = metadata[p]
        return out

    @staticmethod
    def _grade_score_sql(
        path: str, grade: str, legacy_until: str, until: Optional[str] = None
    ) -> Tuple[str, Dict[str, str]]:
        """``(sql, named params)``: an expression for the ``score_shown``
        that applies to the grade in column ``grade`` of the item at
        ``path`` -- that of its newest grade event; for a grade the v6
        migration made from an old verdict (no grade event) that of the
        newest legacy event that set it, at or before ``legacy_until``
        (``LEGACY_GRADE_EVENTS`` in taste_labels: a favorite for ✓, the old
        reject "pass" for ✗). Later favorite / unfavorite events are view
        events and never match. NULL without a grade or a score. ``until``
        bounds every event (a tombstone ignores what happened at its path
        after the delete)."""
        from metascan.core.taste_labels import GRADE_EVENT_KINDS, LEGACY_GRADE_EVENTS

        params = {f"ev_grade_{i}": kind for i, kind in enumerate(GRADE_EVENT_KINDS)}
        # Named by role: the old event that set a ✓ (a favorite) and the one
        # that set a ✗ (the old reject, logged as "pass").
        params["ev_legacy_favorite"] = LEGACY_GRADE_EVENTS["pass"]
        params["ev_legacy_reject"] = LEGACY_GRADE_EVENTS["fail"]
        is_grade_event = "e.event IN (%s)" % ", ".join(
            f":ev_grade_{i}" for i in range(len(GRADE_EVENT_KINDS))
        )
        bound = f" AND e.created_at <= {until}" if until else ""
        sql = (
            f"CASE WHEN {grade} IS NULL THEN NULL ELSE ("
            "SELECT e.score_shown FROM judgment_events e "
            f"WHERE e.file_path = {path}{bound} AND ({is_grade_event} OR ("
            f"e.event = CASE {grade} WHEN 'pass' THEN :ev_legacy_favorite "
            "WHEN 'fail' THEN :ev_legacy_reject END "
            f"AND e.created_at <= {legacy_until})) "
            f"ORDER BY {is_grade_event} DESC, e.id DESC LIMIT 1) END"
        )
        return sql, params

    def taste_training_raw(self, vector_model: Optional[str] = None) -> Dict[str, Any]:
        """Raw rows for ``taste_labels.build_label_set``: every live image
        (a training run scores them all) and every graded image tombstone;
        videos are never training data. A row carries its ``grade``, the
        ``judged_at`` / ``confirmed_at`` the decay clock reads, and
        ``grade_score_shown`` (``_grade_score_sql``); never ★, views or
        the legacy ``passed``. A tombstone row's ``embedding`` /
        ``embedding_model`` is its ``tombstone_vectors`` row for CLIP model
        ``vector_model`` (the FAISS index's), else None: a vector for any
        other model -- and the legacy single-vector columns -- is never
        read. None (no index) gives no tombstone a vector."""
        live_score, params = self._grade_score_sql(
            "m.file_path", "j.grade", "j.judged_at"
        )
        # A tombstone's judged_at is NULL when it was written before the
        # column: everything before such a delete predates grades.
        tomb_score, _ = self._grade_score_sql(
            "t.file_path",
            "t.grade",
            "COALESCE(t.judged_at, t.deleted_at)",
            until="t.deleted_at",
        )
        with self.lock, self._get_connection() as conn:
            cats: Dict[str, List[str]] = {}
            for r in conn.execute(
                "SELECT mc.file_path AS p, c.name AS n FROM media_categories mc "
                "JOIN categories c ON c.id = mc.category_id ORDER BY c.name"
            ):
                cats.setdefault(r["p"], []).append(r["n"])
            media: List[Dict[str, Any]] = []
            for r in conn.execute(
                "SELECT m.file_path, j.grade, j.judged_at, j.confirmed_at, "
                f"{live_score} AS grade_score_shown, t.batch_id AS t2i_batch_id "
                "FROM media m "
                "LEFT JOIN media_judgments j ON j.file_path = m.file_path "
                "LEFT JOIN t2i_images t ON t.file_path = m.file_path",
                params,
            ):
                if not self._is_image_path(r["file_path"]):
                    continue
                d = dict(r)
                d["categories"] = cats.get(d["file_path"], [])
                media.append(d)
            tombstones: List[Dict[str, Any]] = []
            for r in conn.execute(
                "SELECT t.id, t.file_path, t.deleted_at, t.grade, t.judged_at, "
                "t.confirmed_at, v.embedding AS embedding, "
                "v.model_key AS embedding_model, t.categories, "
                f"t.lineage, {tomb_score} AS grade_score_shown "
                "FROM media_tombstones t LEFT JOIN tombstone_vectors v "
                "ON v.tombstone_id = t.id AND v.model_key = :vector_model "
                "WHERE t.grade IS NOT NULL ORDER BY t.id",
                {**params, "vector_model": vector_model},
            ):
                if not self._is_image_path(r["file_path"]):
                    continue
                d = dict(r)
                d["categories"] = json.loads(d["categories"] or "[]")
                lineage = json.loads(d.pop("lineage") or "null") or {}
                d["batch_id"] = (lineage.get("t2i") or {}).get("batch_id")
                tombstones.append(d)
        return {"media": media, "tombstones": tombstones}

    def taste_scoring_raw(self) -> Dict[str, Any]:
        """Every live image with its category names -- what a rescore
        needs, in the ``{"media": [...]}`` shape of ``taste_training_raw``
        (no judgments, score_shown subqueries or tombstones)."""
        with self.lock, self._get_connection() as conn:
            cats: Dict[str, List[str]] = {}
            for r in conn.execute(
                "SELECT mc.file_path AS p, c.name AS n FROM media_categories mc "
                "JOIN categories c ON c.id = mc.category_id ORDER BY c.name"
            ):
                cats.setdefault(r["p"], []).append(r["n"])
            media = [
                {
                    "file_path": r["file_path"],
                    "categories": cats.get(r["file_path"], []),
                }
                for r in conn.execute("SELECT file_path FROM media")
                if self._is_image_path(r["file_path"])
            ]
        return {"media": media}

    def taste_label_counts_raw(self) -> Dict[str, Any]:
        """The slim shape of ``taste_training_raw`` that
        ``taste_labels.count_labels`` needs: graded live images and graded
        image tombstones only (an ungraded row is no label and hides none,
        so dropping it changes no count), without embeddings, categories or
        score_shown. Cheap enough to poll."""
        with self.lock, self._get_connection() as conn:
            media = [
                dict(r)
                for r in conn.execute(
                    "SELECT m.file_path, j.grade, j.judged_at, j.confirmed_at "
                    "FROM media_judgments j "
                    "JOIN media m ON m.file_path = j.file_path "
                    "WHERE j.grade IS NOT NULL"
                )
                if self._is_image_path(r["file_path"])
            ]
            tombstones = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, file_path, grade, judged_at, confirmed_at "
                    "FROM media_tombstones WHERE grade IS NOT NULL ORDER BY id"
                )
                if self._is_image_path(r["file_path"])
            ]
        return {"media": media, "tombstones": tombstones}

    def count_training_events_since(
        self, since: Optional[str]
    ) -> Tuple[int, Optional[str]]:
        """``(count, newest created_at)`` of the judgment events that change
        a taste label or model input (``taste_labels.TRAINING_EVENT_KINDS``:
        grades, reasons, categories -- never ★, seen or the pre-grades
        verdict events) on images, logged after ``since``."""
        from metascan.core.taste_labels import TRAINING_EVENT_KINDS

        marks = ",".join("?" * len(TRAINING_EVENT_KINDS))
        sql = (
            "SELECT COUNT(*) AS n, MAX(created_at) AS newest "
            f"FROM judgment_events WHERE event IN ({marks})"
        )
        params: List[Any] = list(TRAINING_EVENT_KINDS)
        if since is not None:
            sql += " AND created_at > ?"
            params.append(since)
        # Images only, by the test every other taste read uses (the scorer
        # never labels or scores a video); after the cheap terms.
        sql += " AND is_image_path(file_path)"
        with self.lock, self._get_connection() as conn:
            conn.create_function(
                "is_image_path",
                1,
                lambda p: p is not None and self._is_image_path(p),
                deterministic=True,
            )
            row = conn.execute(sql, params).fetchone()
        return int(row["n"]), row["newest"]

    @staticmethod
    def _taste_model_dict(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["categories"] = json.loads(d["categories"] or "[]")
        return d

    def record_taste_model(self, row: Dict[str, Any]) -> int:
        """Insert ``row`` as the active model and retire the previous one.
        ``row["status"] == "failed"`` records a failed training run instead
        and leaves the current active model in place. ``row`` must carry
        ``labels_version`` (KeyError otherwise)."""
        status = row.get("status") or "active"
        if status not in ("active", "failed"):
            raise ValueError(f"cannot record a taste model as {status!r}")
        # Every model says which label rules it was trained under; there
        # is deliberately no default (an old one would make it look due).
        labels_version = int(row["labels_version"])
        with self.lock, self._get_connection() as conn:
            if status == "active":
                conn.execute(
                    "UPDATE taste_models SET status = 'retired' "
                    "WHERE status = 'active'"
                )
            cur = conn.execute(
                "INSERT INTO taste_models (created_at, labels_as_of, status, "
                "embedding_model, dim, categories, n_pos, n_neg, n_pairs, "
                "holdout_auc, half_life_days, params_path, error, n_no_vector, "
                "labels_version) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["created_at"],
                    row["labels_as_of"],
                    status,
                    row["embedding_model"],
                    int(row["dim"]),
                    json.dumps(list(row.get("categories") or [])),
                    int(row["n_pos"]),
                    int(row["n_neg"]),
                    int(row["n_pairs"]),
                    row.get("holdout_auc"),
                    float(row["half_life_days"]),
                    row["params_path"],
                    row.get("error"),
                    int(row.get("n_no_vector") or 0),
                    labels_version,
                ),
            )
            conn.commit()
            return int(cur.lastrowid or 0)

    def get_active_taste_model(self) -> Optional[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM taste_models WHERE status = 'active' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return self._taste_model_dict(row) if row is not None else None

    def list_taste_models(self, limit: int = 10) -> List[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM taste_models ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._taste_model_dict(r) for r in rows]

    def replace_taste_scores(self, model_id: int, scores: Dict[str, float]) -> int:
        """Swap the whole score table in one transaction. Paths with no
        media row are skipped; returns how many rows were written."""
        with self.lock, self._get_connection() as conn:
            conn.execute("DELETE FROM taste_scores")
            written = 0
            for path, score in scores.items():
                cur = conn.execute(
                    "INSERT INTO taste_scores (file_path, model_id, score) "
                    "SELECT file_path, ?, ? FROM media WHERE file_path = ?",
                    (model_id, float(score), to_posix_path(path)),
                )
                written += max(cur.rowcount, 0)
            conn.commit()
        return written

    def get_taste_scores(
        self, file_paths: Optional[List[str]] = None
    ) -> Tuple[Optional[int], Dict[str, float]]:
        """``(model_id, {posix path: score})``; ``model_id`` is None when
        no scores are stored."""
        with self.lock, self._get_connection() as conn:
            head = conn.execute("SELECT model_id FROM taste_scores LIMIT 1").fetchone()
            if head is None:
                return None, {}
            out: Dict[str, float] = {}
            if file_paths is None:
                rows = conn.execute("SELECT file_path, score FROM taste_scores")
                out = {r["file_path"]: r["score"] for r in rows}
            else:
                paths = [to_posix_path(p) for p in file_paths]
                for i in range(0, len(paths), 500):
                    chunk = paths[i : i + 500]
                    marks = ",".join("?" * len(chunk))
                    for r in conn.execute(
                        "SELECT file_path, score FROM taste_scores "
                        f"WHERE file_path IN ({marks})",
                        chunk,
                    ):
                        out[r["file_path"]] = r["score"]
            return int(head["model_id"]), out

    def taste_review_queue(self, limit: int = 200) -> List[str]:
        """Scored images with no grade (seen, ★ or untouched alike: none of
        those is a grade), the most uncertain (score nearest 0.5) first,
        ties by path. Posix paths; only images are ever scored."""
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT s.file_path FROM taste_scores s "
                "LEFT JOIN media_judgments j ON j.file_path = s.file_path "
                "WHERE j.grade IS NULL "
                "ORDER BY ABS(s.score - 0.5), s.file_path LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [r["file_path"] for r in rows]

    _GENERATION_TABLES = (("t2i", "t2i_images"), ("i2v", "i2v_videos"))

    def generation_outcomes(
        self, since: Optional[str] = None, vector_model: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """One row per T2I image / I2V clip: ``{kind, file_path, writer_id,
        writer_model, created_at, grade, tombstone, embedding,
        embedding_model}``. ``grade`` is ✓ ``'pass'`` / ✗ ``'fail'`` / None,
        the only outcome: no row carries ★ or a view time. Live generations
        come from the lineage tables JOINed to media; deleted ones
        (``tombstone`` True) from the newest tombstone whose lineage
        carries the generation row (so deleting failures does not inflate a
        rate), unless the path is live again. Every row says whether it is
        a tombstone.
        Scorecard images (``t2i_images.scorecard_id`` set, live or in the
        tombstone lineage) are left out: their results have their own rows.
        ``since`` (an ISO date) drops older generations. With
        ``vector_model`` (the FAISS index's CLIP model) a deleted row's
        ``embedding`` / ``embedding_model`` is its ``tombstone_vectors`` row
        for that model -- vector bytes and the model key -- else None; live
        rows always None. A deleted row has no other vector (its path may
        hold another file now)."""
        out: Dict[Tuple[str, str], Dict[str, Any]] = {}
        with self.lock, self._get_connection() as conn:
            for kind, table in self._GENERATION_TABLES:
                # No media column is read: the JOIN only proves the
                # generation is live (media's primary-key index answers it).
                sql = (
                    f"SELECT g.file_path, g.writer_id, g.writer_model, g.created_at, "
                    "j.grade "
                    f"FROM {table} g JOIN media m ON m.file_path = g.file_path "
                    "LEFT JOIN media_judgments j ON j.file_path = g.file_path"
                )
                params: List[Any] = []
                where: List[str] = []
                if kind == "t2i":
                    # Scorecard renders have their own results rows.
                    where.append("g.scorecard_id IS NULL")
                if since is not None:
                    where.append("g.created_at >= ?")
                    params.append(since)
                if where:
                    sql += " WHERE " + " AND ".join(where)
                for r in conn.execute(sql, params):
                    out[(kind, r["file_path"])] = {
                        "kind": kind,
                        "file_path": r["file_path"],
                        "writer_id": r["writer_id"],
                        "writer_model": r["writer_model"],
                        "created_at": r["created_at"],
                        "grade": r["grade"],
                        "tombstone": False,
                        "embedding": None,
                        "embedding_model": None,
                    }
            live = set(out)
            if vector_model is None:
                sql = (
                    "SELECT t.id, t.file_path, t.grade, t.lineage, "
                    "NULL AS embedding FROM media_tombstones t "
                    "WHERE t.lineage IS NOT NULL"
                )
                params = []
            else:
                sql = (
                    "SELECT t.id, t.file_path, t.grade, t.lineage, "
                    "v.embedding AS embedding FROM media_tombstones t "
                    "LEFT JOIN tombstone_vectors v "
                    "ON v.tombstone_id = t.id AND v.model_key = ? "
                    "WHERE t.lineage IS NOT NULL"
                )
                params = [vector_model]
            if since is not None:
                # Filter in SQL: most tombstones are library deletes or old
                # generations, not worth parsing under the lock.
                sql += (
                    " AND json_valid(t.lineage) AND ("
                    "json_extract(t.lineage, '$.t2i.created_at') >= ? "
                    "OR json_extract(t.lineage, '$.i2v.created_at') >= ?)"
                )
                params += [since, since]
            for r in conn.execute(sql + " ORDER BY t.id", params):
                try:
                    lineage = json.loads(r["lineage"])
                except ValueError:
                    lineage = None
                if not isinstance(lineage, dict):
                    logger.debug(
                        "skipping malformed tombstone lineage (id %s)", r["id"]
                    )
                    continue
                for kind, _ in self._GENERATION_TABLES:
                    gen = lineage.get(kind)
                    if gen is None:
                        continue
                    created_at = (
                        gen.get("created_at") if isinstance(gen, dict) else None
                    )
                    if not created_at:
                        logger.debug(
                            "skipping malformed tombstone lineage (id %s)", r["id"]
                        )
                        continue
                    key = (kind, r["file_path"])
                    if key in live or gen.get("scorecard_id") is not None:
                        continue
                    if since is not None and str(created_at) < since:
                        continue
                    # Ascending id: a newer tombstone replaces an older one.
                    out[key] = {
                        "kind": kind,
                        "file_path": r["file_path"],
                        "writer_id": gen.get("writer_id"),
                        "writer_model": gen.get("writer_model"),
                        "created_at": str(created_at),
                        "grade": r["grade"],
                        "tombstone": True,
                        "embedding": r["embedding"],
                        "embedding_model": (
                            vector_model if r["embedding"] is not None else None
                        ),
                    }
        return list(out.values())

    # ---- prompt-writer adapters -------------------------------------

    _ADAPTER_JSON = ("hyperparams", "counts")
    _ADAPTER_FIELDS = (
        "data_cutoff",
        "hyperparams",
        "counts",
        "holdout_agreement",
        "base_agreement",
        "file_path",
        "error",
    )

    def _adapter_row(self, r: sqlite3.Row) -> Dict[str, Any]:
        out = dict(r)
        for key in self._ADAPTER_JSON:
            out[key] = json.loads(out[key]) if out[key] else {}
        return out

    @staticmethod
    def _clean_adapter_name(name: str) -> str:
        name = " ".join(str(name).split())
        if not name or len(name) > 80:
            raise ValueError("invalid_name")
        return name

    def create_writer_adapter(
        self,
        name: str,
        scope: str,
        kind: str,
        base_model: str,
        status: str = "training",
        data_cutoff: Optional[str] = None,
        hyperparams: Optional[Dict[str, Any]] = None,
        counts: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Register an adapter; ValueError("duplicate_name") when the name
        (case-insensitive, deleted adapters included) is taken."""
        name = self._clean_adapter_name(name)
        with self.lock, self._get_connection() as conn:
            try:
                cur = conn.execute(
                    "INSERT INTO writer_adapters (name, generated_name, scope, "
                    "kind, base_model, status, created_at, data_cutoff, "
                    "hyperparams, counts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        name,
                        name,
                        scope,
                        kind,
                        base_model,
                        status,
                        self._iso(None),
                        data_cutoff,
                        json.dumps(hyperparams or {}),
                        json.dumps(counts or {}),
                    ),
                )
            except sqlite3.IntegrityError:
                raise ValueError("duplicate_name") from None
            conn.commit()
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def get_writer_adapter(self, adapter_id: int) -> Optional[Dict[str, Any]]:
        """One adapter row (deleted ones included), or None."""
        with self.lock, self._get_connection() as conn:
            r = conn.execute(
                "SELECT * FROM writer_adapters WHERE id = ?", (adapter_id,)
            ).fetchone()
            return self._adapter_row(r) if r else None

    def list_writer_adapters(
        self, include_deleted: bool = False
    ) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM writer_adapters"
        if not include_deleted:
            sql += " WHERE deleted_at IS NULL"
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(sql + " ORDER BY id").fetchall()
            return [self._adapter_row(r) for r in rows]

    def rename_writer_adapter(self, adapter_id: int, name: str) -> bool:
        """False when no such adapter; ValueError for a blank/duplicate name."""
        name = self._clean_adapter_name(name)
        with self.lock, self._get_connection() as conn:
            try:
                cur = conn.execute(
                    "UPDATE writer_adapters SET name = ? WHERE id = ?",
                    (name, adapter_id),
                )
            except sqlite3.IntegrityError:
                raise ValueError("duplicate_name") from None
            conn.commit()
            return bool(cur.rowcount > 0)

    def set_writer_adapter_status(
        self, adapter_id: int, status: str, **fields: Any
    ) -> None:
        """Set the status and any of data_cutoff / hyperparams / counts /
        holdout_agreement / base_agreement / file_path / error."""
        unknown = set(fields) - set(self._ADAPTER_FIELDS)
        if unknown:
            raise ValueError(f"unknown adapter fields: {sorted(unknown)}")
        sets = ["status = ?"]
        args: List[Any] = [status]
        for key, value in fields.items():
            sets.append(f"{key} = ?")
            args.append(json.dumps(value) if key in self._ADAPTER_JSON else value)
        args.append(adapter_id)
        with self.lock, self._get_connection() as conn:
            conn.execute(
                f"UPDATE writer_adapters SET {', '.join(sets)} WHERE id = ?", args
            )
            conn.commit()

    def soft_delete_writer_adapter(self, adapter_id: int) -> None:
        """Mark deleted but keep the row: history rows named
        ``adapter:<id>`` still resolve its name."""
        with self.lock, self._get_connection() as conn:
            conn.execute(
                "UPDATE writer_adapters SET status = 'deleted', deleted_at = ?, "
                "file_path = NULL WHERE id = ?",
                (self._iso(None), adapter_id),
            )
            conn.commit()

    def promote_writer_adapter(self, adapter_id: int) -> bool:
        """``untested -> ready`` (a compare-and-set: True only for the call
        that flipped it; a ready, deleted or failed adapter stays as is)."""
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "UPDATE writer_adapters SET status = 'ready' "
                "WHERE id = ? AND status = 'untested' AND deleted_at IS NULL",
                (adapter_id,),
            )
            conn.commit()
            return bool(cur.rowcount > 0)

    # ---- writer-adapter scorecards ---------------------------------------

    _SCORECARD_FIELDS: ClassVar[Tuple[str, ...]] = (
        "status",
        "total",
        "done",
        "error",
        "target_model",
        "preset_id",
    )

    def create_scorecard(
        self,
        scorecard_id: str,
        adapter_id: int,
        target_model: str,
        preset_id: Optional[int],
        total: int,
        status: str = "running",
    ) -> None:
        ts = self._iso(None)
        with self.lock, self._get_connection() as conn:
            conn.execute(
                "INSERT INTO scorecards (id, adapter_id, target_model, preset_id, "
                "status, total, done, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (
                    scorecard_id,
                    adapter_id,
                    target_model,
                    preset_id,
                    status,
                    total,
                    ts,
                    ts,
                ),
            )
            conn.commit()

    def update_scorecard(self, scorecard_id: str, **fields: Any) -> None:
        unknown = set(fields) - set(self._SCORECARD_FIELDS)
        if unknown:
            raise ValueError(f"unknown scorecard fields: {sorted(unknown)}")
        sets = [f"{k} = ?" for k in fields] + ["updated_at = ?"]
        args = list(fields.values()) + [self._iso(None), scorecard_id]
        with self.lock, self._get_connection() as conn:
            conn.execute(f"UPDATE scorecards SET {', '.join(sets)} WHERE id = ?", args)
            conn.commit()

    def get_scorecard(self, scorecard_id: str) -> Optional[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            r = conn.execute(
                "SELECT * FROM scorecards WHERE id = ?", (scorecard_id,)
            ).fetchone()
            return dict(r) if r else None

    def list_scorecards(self, adapter_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """Scorecards oldest first (one adapter's, or all)."""
        sql = "SELECT * FROM scorecards"
        args: Tuple[Any, ...] = ()
        if adapter_id is not None:
            sql += " WHERE adapter_id = ?"
            args = (adapter_id,)
        with self.lock, self._get_connection() as conn:
            return [
                dict(r) for r in conn.execute(sql + " ORDER BY created_at, rowid", args)
            ]

    def mark_interrupted_scorecards(self) -> int:
        """Startup: a run the last server left ``running`` is ``interrupted``
        (its missing briefs render on the next start)."""
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "UPDATE scorecards SET status = 'interrupted', updated_at = ? "
                "WHERE status = 'running'",
                (self._iso(None),),
            )
            conn.commit()
            return int(cur.rowcount or 0)

    def add_scorecard_batch(
        self, batch_id: str, scorecard_id: str, brief_index: int
    ) -> None:
        with self.lock, self._get_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO scorecard_batches (batch_id, scorecard_id, "
                "brief_index) VALUES (?, ?, ?)",
                (batch_id, scorecard_id, brief_index),
            )
            conn.commit()

    def add_scorecard_job(
        self,
        job_id: int,
        batch_id: str,
        scorecard_id: str,
        brief_index: int,
        writer_id: Optional[str],
        writer_model: Optional[str],
        variant_index: Optional[int],
    ) -> None:
        """Remember a submitted scorecard job's writer lineage (a late ingest
        after a restart reads it back with ``scorecard_job``)."""
        with self.lock, self._get_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO scorecard_jobs (job_id, batch_id, "
                "scorecard_id, brief_index, writer_id, writer_model, variant_index) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    int(job_id),
                    batch_id,
                    scorecard_id,
                    int(brief_index),
                    writer_id,
                    writer_model,
                    variant_index,
                ),
            )
            conn.commit()

    def scorecard_job(self, job_id: int) -> Optional[Dict[str, Any]]:
        """``{job_id, batch_id, scorecard_id, brief_index, writer_id,
        writer_model, variant_index}`` of a scorecard job, else None."""
        with self.lock, self._get_connection() as conn:
            r = conn.execute(
                "SELECT * FROM scorecard_jobs WHERE job_id = ?", (int(job_id),)
            ).fetchone()
            return dict(r) if r else None

    def scorecard_pending_briefs(self, scorecard_id: str) -> List[int]:
        """Brief indexes of ``scorecard_id`` with a job still queued or
        running in ComfyUI (``generation_jobs.state``; a restart re-queues
        ``queued`` rows and fails ``running`` ones, so both are live)."""
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT s.brief_index FROM scorecard_jobs s "
                "JOIN generation_jobs g ON g.id = s.job_id "
                "WHERE s.scorecard_id = ? AND g.state IN ('queued', 'running') "
                "ORDER BY s.brief_index",
                (scorecard_id,),
            ).fetchall()
            return [int(r["brief_index"]) for r in rows]

    def scorecard_id_for_batch(self, batch_id: str) -> Optional[str]:
        with self.lock, self._get_connection() as conn:
            r = conn.execute(
                "SELECT scorecard_id FROM scorecard_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            return str(r["scorecard_id"]) if r else None

    def scorecard_cleanup_candidates(self, scorecard_id: str) -> Tuple[List[int], int]:
        """``(ids of the graded live images, count of the ungraded ones)`` of
        one scorecard: what "delete the graded images" may remove, and what
        it keeps (an ungraded image deleted would leave its brief without a
        judged pair, and a resume would render it again)."""
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT t.id, j.grade FROM t2i_images t "
                "JOIN media m ON m.file_path = t.file_path "
                "LEFT JOIN media_judgments j ON j.file_path = t.file_path "
                "WHERE t.scorecard_id = ? ORDER BY t.id",
                (scorecard_id,),
            ).fetchall()
        graded = [int(r["id"]) for r in rows if r["grade"] in GRADES]
        return graded, len(rows) - len(graded)

    def scorecard_image_rows(
        self,
        adapter_id: Optional[int] = None,
        scorecard_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """One row per scorecard image (of one adapter, one scorecard, or
        all), in image-id order: ``adapter_id``, ``scorecard_id``,
        ``batch_id``, ``brief_index`` (None when its batch is unknown),
        ``writer_id``, ``grade`` (✓ ``'pass'`` / ✗ ``'fail'`` / None: the
        only judgment -- no row carries ★ or a view), the stored taste
        ``score`` (None when unscored) and ``tombstone``.

        Live images come from ``t2i_images`` JOINed to media. A deleted
        image that had a grade comes from its tombstone, found by its
        ``scorecard_id`` column (``_scorecard_tombstones_sql``): that
        grade, the writer and batch of its lineage (the brief and the
        adapter through ``scorecard_batches`` / ``scorecards``, which are
        never deleted); it has no score (``taste_scores`` cascade). So
        deleting a judged image changes no result, promotion or resume. A
        path that holds a live T2I image again counts as that live row,
        and of several tombstones of one path the newest counts (as in
        ``generation_outcomes`` / ``writer_dataset_raw``). A deleted image
        that was never graded judged nothing and is left out, so its brief
        has no complete pair and a resume renders it again."""
        sql = (
            "SELECT t.id AS image_id, c.adapter_id, t.scorecard_id, t.batch_id, "
            "b.brief_index, t.writer_id, j.grade, s.score "
            "FROM t2i_images t JOIN media m ON m.file_path = t.file_path "
            "JOIN scorecards c ON c.id = t.scorecard_id "
            "LEFT JOIN scorecard_batches b ON b.batch_id = t.batch_id "
            "LEFT JOIN media_judgments j ON j.file_path = t.file_path "
            "LEFT JOIN taste_scores s ON s.file_path = t.file_path "
            "WHERE t.scorecard_id IS NOT NULL"
        )
        args: List[Any] = []
        if adapter_id is not None:
            sql += " AND c.adapter_id = ?"
            args.append(adapter_id)
        if scorecard_id is not None:
            sql += " AND t.scorecard_id = ?"
            args.append(scorecard_id)
        with self.lock, self._get_connection() as conn:
            live = [dict(r) for r in conn.execute(sql, args)]
            deleted = self._graded_scorecard_tombstones(conn, adapter_id, scorecard_id)
        ordered: List[Tuple[int, Dict[str, Any]]] = []
        for r in live:
            image_id = int(r.pop("image_id"))
            r["grade"] = r["grade"] if r["grade"] in GRADES else None
            r["tombstone"] = False
            ordered.append((image_id, r))
        ordered.extend(deleted)
        ordered.sort(key=lambda pair: pair[0])
        return [row for _, row in ordered]

    @staticmethod
    def _scorecard_tombstones_sql(
        adapter_id: Optional[int] = None, scorecard_id: Optional[str] = None
    ) -> Tuple[str, List[Any]]:
        """The tombstones of deleted scorecard images (of one adapter, one
        scorecard, or all) whose path holds no live T2I image: selected by
        ``media_tombstones.scorecard_id`` (its partial index) and the
        scorecards table alone -- no lineage is read in SQL, so a scorecard
        grade never parses other tombstones under the DB lock. Unordered:
        an ``ORDER BY id`` makes SQLite scan the table in rowid order
        instead (the caller sorts the few rows)."""
        sql = (
            "SELECT x.id, x.file_path, x.grade, x.scorecard_id, x.lineage, "
            "c.adapter_id "
            "FROM media_tombstones x JOIN scorecards c ON c.id = x.scorecard_id "
            "WHERE x.scorecard_id IS NOT NULL"
        )
        args: List[Any] = []
        if adapter_id is not None:
            sql += " AND c.adapter_id = ?"
            args.append(adapter_id)
        if scorecard_id is not None:
            sql += " AND x.scorecard_id = ?"
            args.append(scorecard_id)
        sql += (
            " AND NOT EXISTS (SELECT 1 FROM t2i_images t "
            "JOIN media m ON m.file_path = t.file_path "
            "WHERE t.file_path = x.file_path)"
        )
        return sql, args

    def _graded_scorecard_tombstones(
        self,
        conn: sqlite3.Connection,
        adapter_id: Optional[int] = None,
        scorecard_id: Optional[str] = None,
    ) -> List[Tuple[int, Dict[str, Any]]]:
        """``(t2i image id, scorecard_image_rows row)`` for every deleted
        scorecard image (of ``adapter_id`` / ``scorecard_id`` when given)
        that had a grade, read from the newest tombstone of each path with
        no live T2I row (see ``scorecard_image_rows``); only those rows'
        lineages are parsed (image id, batch, writer). Caller holds the
        lock."""
        sql, args = self._scorecard_tombstones_sql(adapter_id, scorecard_id)
        tombs = sorted(conn.execute(sql, args).fetchall(), key=lambda r: int(r["id"]))
        if not tombs:
            return []
        cards = sorted({str(r["scorecard_id"]) for r in tombs})
        marks = ",".join("?" * len(cards))
        briefs = {
            str(r["batch_id"]): int(r["brief_index"])
            for r in conn.execute(
                "SELECT batch_id, brief_index FROM scorecard_batches "
                f"WHERE scorecard_id IN ({marks})",
                cards,
            )
        }
        newest: Dict[str, Tuple[int, Dict[str, Any]]] = {}
        malformed = 0
        for r in tombs:
            try:
                gen = json.loads(r["lineage"] or "null")["t2i"]
            except (ValueError, KeyError, TypeError):
                gen = None
            image_id = gen.get("id") if isinstance(gen, dict) else None
            if not isinstance(gen, dict) or not isinstance(image_id, int):
                malformed += 1
                continue
            batch = gen.get("batch_id")
            # Ascending id: a newer tombstone of the path replaces an older.
            newest[str(r["file_path"])] = (
                image_id,
                {
                    "adapter_id": int(r["adapter_id"]),
                    "scorecard_id": str(r["scorecard_id"]),
                    "batch_id": batch,
                    "brief_index": (
                        briefs.get(batch) if isinstance(batch, str) else None
                    ),
                    "writer_id": gen.get("writer_id"),
                    "grade": r["grade"] if r["grade"] in GRADES else None,
                    "score": None,
                    "tombstone": True,
                },
            )
        if malformed:
            logger.warning(
                "scorecard results: %d tombstone(s) with a malformed lineage skipped",
                malformed,
            )
        # Never graded: it judged nothing.
        return [
            (image_id, row)
            for image_id, row in newest.values()
            if row["grade"] is not None
        ]

    def scorecard_for_path(self, file_path: str) -> Optional[Dict[str, Any]]:
        """``{scorecard_id, adapter_id, blind}`` for a live scorecard image,
        else None. ``blind``: no grade yet -- the viewer, the T2I tiles and
        the details panel hide its writer and prompt until it is graded ✓
        or ✗. ★ is no grade and never reveals it."""
        with self.lock, self._get_connection() as conn:
            r = conn.execute(
                "SELECT t.scorecard_id, c.adapter_id, j.grade "
                "FROM t2i_images t JOIN media m ON m.file_path = t.file_path "
                "LEFT JOIN scorecards c ON c.id = t.scorecard_id "
                "LEFT JOIN media_judgments j ON j.file_path = t.file_path "
                "WHERE t.file_path = ? AND t.scorecard_id IS NOT NULL "
                "ORDER BY t.id DESC LIMIT 1",
                (to_posix_path(file_path),),
            ).fetchone()
        if r is None:
            return None
        return {
            "scorecard_id": str(r["scorecard_id"]),
            "adapter_id": int(r["adapter_id"]) if r["adapter_id"] is not None else None,
            "blind": r["grade"] not in GRADES,
        }

    # ---- training runs (writer LoRA training) ----------------------------

    _RUN_FIELDS = (
        "status",
        "step",
        "total_steps",
        "checkpoint_dir",
        "started_at",
        "updated_at",
        "log_path",
        "error",
        "run_dir",
        "options",
    )

    @staticmethod
    def _run_row(r: Any) -> Dict[str, Any]:
        out = dict(r)
        out["options"] = json.loads(out["options"]) if out.get("options") else {}
        return out

    def create_training_run(
        self,
        adapter_id: int,
        *,
        status: str = "running",
        run_dir: Optional[str] = None,
        checkpoint_dir: Optional[str] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> int:
        now = self._iso(None)
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO training_runs (adapter_id, status, step, "
                "checkpoint_dir, started_at, updated_at, run_dir, options) "
                "VALUES (?, ?, 0, ?, ?, ?, ?, ?)",
                (
                    adapter_id,
                    status,
                    checkpoint_dir,
                    now,
                    now,
                    run_dir,
                    json.dumps(options or {}),
                ),
            )
            conn.commit()
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def get_training_run(self, run_id: int) -> Optional[Dict[str, Any]]:
        with self.lock, self._get_connection() as conn:
            r = conn.execute(
                "SELECT * FROM training_runs WHERE id = ?", (run_id,)
            ).fetchone()
            return self._run_row(r) if r else None

    def list_training_runs(
        self, statuses: Optional[Sequence[str]] = None
    ) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM training_runs"
        args: List[Any] = []
        if statuses:
            sql += f" WHERE status IN ({', '.join('?' for _ in statuses)})"
            args.extend(statuses)
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(sql + " ORDER BY id", args).fetchall()
            return [self._run_row(r) for r in rows]

    def update_training_run(
        self,
        run_id: int,
        *,
        only_if_status: Optional[Sequence[str]] = None,
        **fields: Any,
    ) -> bool:
        """Set ``fields`` (and ``updated_at``). With ``only_if_status`` the
        update applies only while the run's status is one of those (a
        compare-and-set); returns whether a row changed."""
        unknown = set(fields) - set(self._RUN_FIELDS)
        if unknown:
            raise ValueError(f"unknown training run fields: {sorted(unknown)}")
        sets = ["updated_at = ?"]
        args: List[Any] = [self._iso(None)]
        for key, value in fields.items():
            sets.append(f"{key} = ?")
            args.append(json.dumps(value) if key == "options" else value)
        sql = f"UPDATE training_runs SET {', '.join(sets)} WHERE id = ?"
        args.append(run_id)
        if only_if_status:
            sql += f" AND status IN ({', '.join('?' for _ in only_if_status)})"
            args.extend(only_if_status)
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(sql, args)
            conn.commit()
            return bool(cur.rowcount > 0)

    def complete_training_run(
        self, run_id: int, adapter_id: int, adapter_fields: Dict[str, Any]
    ) -> bool:
        """Atomically mark the run ``completed`` and its adapter
        ``untested`` with ``adapter_fields`` -- only while the run is not
        already completed. False when another completion got there first
        (so a run never registers its adapter twice)."""
        unknown = set(adapter_fields) - set(self._ADAPTER_FIELDS)
        if unknown:
            raise ValueError(f"unknown adapter fields: {sorted(unknown)}")
        now = self._iso(None)
        with self.lock, self._get_connection() as conn:
            cur = conn.execute(
                "UPDATE training_runs SET status = 'completed', updated_at = ?, "
                "error = NULL WHERE id = ? AND status != 'completed'",
                (now, run_id),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False
            sets = ["status = 'untested'", "error = NULL"]
            args: List[Any] = []
            for key, value in adapter_fields.items():
                sets.append(f"{key} = ?")
                args.append(json.dumps(value) if key in self._ADAPTER_JSON else value)
            args.append(adapter_id)
            conn.execute(
                f"UPDATE writer_adapters SET {', '.join(sets)} WHERE id = ?", args
            )
            conn.commit()
            return True

    def mark_interrupted_training_runs(self) -> List[int]:
        """Startup: runs left ``running`` by a server that stopped become
        ``paused`` (resumable), and so do their ``training`` adapters.
        Returns the run ids."""
        now = self._iso(None)
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT id, adapter_id FROM training_runs WHERE status = 'running'"
            ).fetchall()
            for run_id, adapter_id in rows:
                conn.execute(
                    "UPDATE training_runs SET status = 'paused', updated_at = ? "
                    "WHERE id = ?",
                    (now, run_id),
                )
                conn.execute(
                    "UPDATE writer_adapters SET status = 'paused' "
                    "WHERE id = ? AND status = 'training'",
                    (adapter_id,),
                )
            conn.commit()
            return [int(r[0]) for r in rows]

    def next_adapter_name(self, scope_slug: str) -> str:
        """``taste-<scope_slug>-v<N>`` with N one past the highest N any
        adapter of that slug was *created* with (``generated_name``; deleted
        and renamed ones included, so a number is never reused). A user's
        rename to e.g. ``taste-all-v7`` does not move the sequence, but a
        name already taken (UNIQUE, deleted rows included) is skipped."""
        prefix = f"taste-{scope_slug}-v"
        low = prefix.lower()

        def number(name: Any) -> Optional[int]:
            lowered = str(name).lower()
            tail = lowered[len(low) :]
            if lowered.startswith(low) and tail.isascii() and tail.isdigit():
                return int(tail)
            return None

        top = 0
        taken: Set[int] = set()
        with self.lock, self._get_connection() as conn:
            for name, generated in conn.execute(
                "SELECT name, COALESCE(generated_name, name) FROM writer_adapters"
            ):
                n = number(generated)
                if n is not None:
                    top = max(top, n)
                n = number(name)
                if n is not None:
                    taken.add(n)
        nxt = top + 1
        while nxt in taken:
            nxt += 1
        return f"{prefix}{nxt}"

    def writer_window_stats(
        self,
        window_days: int = 14,
        windows: int = 6,
        now: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """Pass rate among GRADED generations per writer (and the model
        that wrote its drafts) per window: ``[{kind, writer_id,
        writer_model, window_start, n_graded, n_pass, rate}]``.
        ``n_graded`` counts ✓ pass and ✗ fail, ``n_pass`` the ✓, ``rate``
        is ``n_pass / n_graded`` (None when ``n_graded`` is 0); ★ favorites
        and views count for nothing. Every ``(kind, writer, writer_model)``
        with a generation in the last ``windows`` windows gets all of them.
        A NULL writer is ``"unknown"``; a NULL ``writer_model`` (typed,
        fallback, or a row older than the column) stays None. Windows by
        the generation's ``created_at`` (UTC), counting back from today."""
        from metascan.core.taste_labels import window_for, window_starts

        starts = window_starts(now or datetime.now(timezone.utc), window_days, windows)
        counts: Dict[Tuple[str, str, Optional[str]], Dict[str, List[int]]] = {}
        for g in self.generation_outcomes(since=starts[0]):
            start = window_for(g["created_at"], starts, window_days)
            if start is None:
                continue
            writer = g["writer_id"] or "unknown"
            model = g.get("writer_model") or None
            per = counts.setdefault((g["kind"], writer, model), {})
            cell = per.setdefault(start, [0, 0])
            if g["grade"] in GRADES:
                cell[0] += 1
                cell[1] += int(g["grade"] == "pass")
        rows: List[Dict[str, Any]] = []
        names = {a["id"]: a["name"] for a in self.list_writer_adapters(True)}
        for (kind, writer, model), per in sorted(
            counts.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2] or "")
        ):
            adapter_id = parse_adapter_writer_id(writer)
            for start in starts:
                n_graded, n_pass = per.get(start, [0, 0])
                row: Dict[str, Any] = {
                    "kind": kind,
                    "writer_id": writer,
                    "writer_model": model,
                    "window_start": start,
                    "n_graded": n_graded,
                    "n_pass": n_pass,
                    "rate": n_pass / n_graded if n_graded else None,
                }
                if adapter_id is not None:
                    # An adapter row carries its remembered name (the
                    # registry keeps deleted adapters for exactly this).
                    row["name"] = names.get(adapter_id)
                rows.append(row)
        return rows

    # ---- prompt-writer training data (taste learning project 4) ----------

    def set_hindsight_brief(
        self,
        file_path: str,
        brief: str,
        model: str,
        now: Optional[datetime] = None,
    ) -> bool:
        """Store (or replace) the hindsight brief of one image. False when
        the path has no media row (the FK would refuse it)."""
        posix_path = to_posix_path(file_path)
        with self.lock, self._get_connection() as conn:
            if (
                conn.execute(
                    "SELECT 1 FROM media WHERE file_path = ?", (posix_path,)
                ).fetchone()
                is None
            ):
                return False
            conn.execute(
                "INSERT INTO hindsight_briefs (file_path, brief, model, created_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(file_path) DO UPDATE SET "
                "brief = excluded.brief, model = excluded.model, "
                "created_at = excluded.created_at",
                (posix_path, brief, model, self._iso(now)),
            )
            conn.commit()
            return True

    def get_hindsight_briefs(
        self, paths: Optional[List[str]] = None
    ) -> Dict[str, Dict[str, Any]]:
        """``{posix_path: {brief, model, created_at}}`` for ``paths`` (every
        brief when None)."""
        out: Dict[str, Dict[str, Any]] = {}
        sql = "SELECT file_path, brief, model, created_at FROM hindsight_briefs"
        with self.lock, self._get_connection() as conn:
            if paths is None:
                rows = list(conn.execute(sql))
            else:
                wanted = list(dict.fromkeys(to_posix_path(p) for p in paths))
                rows = []
                for start in range(0, len(wanted), 500):
                    part = wanted[start : start + 500]
                    marks = ",".join("?" * len(part))
                    rows.extend(
                        conn.execute(f"{sql} WHERE file_path IN ({marks})", part)
                    )
        for r in rows:
            out[r["file_path"]] = {
                "brief": r["brief"],
                "model": r["model"],
                "created_at": r["created_at"],
            }
        return out

    _DATASET_LINEAGE_COLS: ClassVar[Tuple[str, ...]] = (
        "model",
        "caption",
        "resolved_caption",
        "direction",
        "prompt_categories",
        "prompt_seed",
        "prompt_used",
        "draft_prompt",
        "edited",
        "writer_id",
        "writer_model",
        "variant_group",
        "variant_index",
        "batch_id",
        "scorecard_id",
        "created_at",
    )

    @staticmethod
    def _name_list(raw: Any) -> Optional[List[str]]:
        """A stored JSON list of names, or None (absent or unreadable)."""
        if not isinstance(raw, str):
            return None
        try:
            value = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(value, list):
            return None
        return [str(v) for v in value]

    def writer_dataset_raw(self, candidates: bool = False) -> Dict[str, Any]:
        """Raw rows for ``writer_dataset.build_examples`` (no filtering
        beyond shape; the rules live there). Grades are the only label, so
        no row carries ★, a view time or the pre-grades reject flag:

        * ``categories``: ``{id: name}``.
        * ``generations``: one dict per T2I image -- live rows (JOINed to
          media) and, for paths no longer live, the newest tombstone whose
          lineage carries a ``t2i`` row. Keys: ``file_path``, ``live``, the
          lineage columns (``_DATASET_LINEAGE_COLS``), ``grade`` (``'pass'``
          / ``'fail'`` / None), ``judged_at`` (when the grade was last set
          or cleared; a tombstone from before tombstones kept it gives its
          ``confirmed_at``), ``category_ids`` and ``category_names`` (every
          link source), ``prompt_categories`` (the stored names the prompt
          was written for, parsed; None when absent) and
          ``generation_categories`` (names of the
          ``source = 'generation'`` links; a tombstone's stored names). A
          tombstone row also carries ``tombstone_id``, its own ``brief``
          and ``thumb_path`` (the archived thumbnail) and ``path_live``
          (another live file -- no T2I row -- holds the path now).
          Malformed tombstones are skipped with one WARNING (count only).
        * ``briefs``: ``{path: {brief, model, created_at}}`` of live images
          (``hindsight_briefs``; a deleted image's brief is on its row).
        * ``library``: ``{path: {live, prompt, model_names, grade,
          judged_at, category_ids, category_names,
          generation_categories}}``. Live (``live`` True): ✓ images that
          have a brief but no live T2I row (with ``candidates=True``: every
          ✓ image without a live T2I row, briefed or not -- what the
          hindsight-briefs job selects from), prompt from the metadata blob
          (read for those paths only). Deleted (``live`` False, plus
          ``tombstone_id``, ``brief``, ``thumb_path``): for each image path
          no live file holds, its newest tombstone without lineage (any
          grade: the newest wins), with the prompt and model names it kept.
        """
        cols = self._DATASET_LINEAGE_COLS
        with self.lock, self._get_connection() as conn:
            categories = {
                int(r["id"]): str(r["name"])
                for r in conn.execute("SELECT id, name FROM categories")
            }
            by_name = {name.lower(): cid for cid, name in categories.items()}
            links: Dict[str, List[int]] = {}
            generated: Dict[str, List[int]] = {}
            for r in conn.execute(
                "SELECT file_path, category_id, source FROM media_categories "
                "ORDER BY category_id"
            ):
                links.setdefault(r["file_path"], []).append(int(r["category_id"]))
                if r["source"] == "generation":
                    generated.setdefault(r["file_path"], []).append(
                        int(r["category_id"])
                    )

            def names_of(ids: List[int]) -> List[str]:
                return [categories[i] for i in ids if i in categories]

            generations: Dict[str, Dict[str, Any]] = {}
            select = ", ".join(f"g.{c}" for c in cols)
            # No media column is read: the JOIN only proves the image is
            # live (answered from media's primary-key index).
            for r in conn.execute(
                f"SELECT g.file_path, {select}, j.grade, j.judged_at "
                "FROM t2i_images g "
                "JOIN media m ON m.file_path = g.file_path "
                "LEFT JOIN media_judgments j ON j.file_path = g.file_path"
            ):
                d = dict(r)
                d["live"] = True
                d["prompt_categories"] = self._name_list(d["prompt_categories"])
                ids = links.get(d["file_path"], [])
                d["category_ids"] = list(ids)
                d["category_names"] = names_of(ids)
                d["generation_categories"] = names_of(generated.get(d["file_path"], []))
                generations[d["file_path"]] = d
            live = set(generations)
            malformed = 0
            # judged_at as the live row had it, so deleting an image never
            # moves its example's as_of; a tombstone written before the
            # column has only confirmed_at.
            for r in conn.execute(
                "SELECT x.id, x.file_path, x.grade, "
                "COALESCE(x.judged_at, x.confirmed_at) AS judged_at, "
                "x.categories, x.lineage, x.brief, x.thumb_path, "
                "EXISTS (SELECT 1 FROM media m WHERE m.file_path = x.file_path) "
                "AS path_live FROM media_tombstones x "
                "WHERE x.lineage IS NOT NULL AND json_valid(x.lineage) "
                "AND json_type(x.lineage, '$.t2i') = 'object' ORDER BY x.id"
            ):
                if r["file_path"] in live:
                    continue
                try:
                    gen = json.loads(r["lineage"])["t2i"]
                    names = json.loads(r["categories"] or "[]")
                except (ValueError, KeyError, TypeError):
                    malformed += 1
                    continue
                if not isinstance(gen, dict):
                    malformed += 1
                    continue
                if not isinstance(names, list):
                    names = []
                d = {"file_path": r["file_path"], "live": False}
                for c in cols:
                    d[c] = gen.get(c)
                d["prompt_categories"] = self._name_list(d["prompt_categories"])
                d["grade"] = r["grade"]
                d["judged_at"] = r["judged_at"]
                d["category_names"] = [str(n) for n in names]
                d["category_ids"] = [
                    by_name[str(n).lower()] for n in names if str(n).lower() in by_name
                ]
                # Tombstones keep no link source: their stored names stand in.
                d["generation_categories"] = list(d["category_names"])
                d["tombstone_id"] = int(r["id"])
                d["brief"] = r["brief"]
                d["thumb_path"] = r["thumb_path"]
                d["path_live"] = bool(r["path_live"])
                # Newest tombstone wins (ORDER BY id).
                generations[r["file_path"]] = d

            briefs: Dict[str, Dict[str, Any]] = {
                r["file_path"]: {
                    "brief": r["brief"],
                    "model": r["model"],
                    "created_at": r["created_at"],
                }
                for r in conn.execute(
                    "SELECT file_path, brief, model, created_at FROM hindsight_briefs"
                )
            }
            library: Dict[str, Dict[str, Any]] = {}
            if candidates:
                # ✓ images (a judgment row implies a live media row: FK),
                # from the (grade, file_path) index.
                others = [
                    r["file_path"]
                    for r in conn.execute(
                        "SELECT file_path FROM media_judgments WHERE grade = 'pass'"
                    )
                ]
            else:
                others = list(briefs)
            # Images without a live T2I row only; the data blob is opened
            # for the ✓ ones among them alone.
            others = [p for p in others if p not in live and self._is_image_path(p)]
            for start in range(0, len(others), 500):
                part = others[start : start + 500]
                marks = ",".join("?" * len(part))
                for r in conn.execute(
                    "SELECT j.file_path, j.grade, j.judged_at, "
                    "json_extract(m.data, '$.prompt') AS prompt "
                    "FROM media_judgments j "
                    "JOIN media m ON m.file_path = j.file_path "
                    f"WHERE j.grade = 'pass' AND j.file_path IN ({marks})",
                    part,
                ):
                    ids = links.get(r["file_path"], [])
                    gen_ids = generated.get(r["file_path"], [])
                    library[r["file_path"]] = {
                        "live": True,
                        "generation_categories": names_of(gen_ids),
                        "prompt": r["prompt"] if isinstance(r["prompt"], str) else None,
                        "model_names": [],
                        "grade": r["grade"],
                        "judged_at": r["judged_at"],
                        "category_ids": list(ids),
                        "category_names": [
                            categories[i] for i in ids if i in categories
                        ],
                    }
            found = list(library)
            for start in range(0, len(found), 500):
                part = found[start : start + 500]
                marks = ",".join("?" * len(part))
                for r in conn.execute(
                    "SELECT file_path, index_key FROM indices "
                    f"WHERE index_type = 'model' AND file_path IN ({marks})",
                    part,
                ):
                    library[r["file_path"]]["model_names"].append(r["index_key"])
            deleted, bad = self._deleted_library_rows(conn, by_name)
            malformed += bad
            # No clash: a deleted row's path has no media row at all.
            library.update(deleted)
        if malformed:
            logger.warning(
                "writer dataset: skipped %d malformed tombstone(s)", malformed
            )
        return {
            "categories": categories,
            "generations": list(generations.values()),
            "briefs": briefs,
            "library": library,
        }

    @classmethod
    def _deleted_library_rows(
        cls, conn: sqlite3.Connection, by_name: Mapping[str, int]
    ) -> Tuple[Dict[str, Dict[str, Any]], int]:
        """``({path: deleted library row}, malformed count)`` for
        ``writer_dataset_raw``: the newest tombstone without lineage of
        each image path that no live file holds, any grade. Caller holds
        the lock."""
        rows: Dict[str, Dict[str, Any]] = {}
        malformed = 0
        for r in conn.execute(
            "SELECT x.id, x.file_path, x.grade, "
            "COALESCE(x.judged_at, x.confirmed_at) AS judged_at, x.categories, "
            "x.prompt, x.model_name, x.brief, x.thumb_path "
            "FROM media_tombstones x WHERE x.lineage IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM media m WHERE m.file_path = x.file_path) "
            "ORDER BY x.id"
        ):
            if not cls._is_image_path(r["file_path"]):
                continue
            names = cls._name_list(r["categories"])
            if names is None:
                malformed += 1
                continue
            # Newest tombstone wins (ORDER BY id).
            rows[r["file_path"]] = {
                "live": False,
                "tombstone_id": int(r["id"]),
                "prompt": r["prompt"] if isinstance(r["prompt"], str) else None,
                "model_names": cls._name_list(r["model_name"]) or [],
                "grade": r["grade"],
                "judged_at": r["judged_at"],
                "category_names": names,
                "category_ids": [
                    by_name[n.lower()] for n in names if n.lower() in by_name
                ],
                # The CATEGORIES line names generation links only, which a
                # library image (no T2I row) practically never has; its
                # stored names are the owner's own, so none stand in (a
                # deleted generation's do).
                "generation_categories": [],
                "brief": r["brief"],
                "thumb_path": r["thumb_path"],
            }
        return rows, malformed

    def record_taste_diversity(
        self, rows: List[Dict[str, Any]], computed_at: str
    ) -> None:
        """Upsert one training run's per-window ✓ pass diversity."""
        with self.lock, self._get_connection() as conn:
            for r in rows:
                md = r.get("mean_distance")
                conn.execute(
                    "INSERT INTO taste_diversity (window_start, n, mean_distance, "
                    "computed_at) VALUES (?, ?, ?, ?) ON CONFLICT(window_start) "
                    "DO UPDATE SET n = excluded.n, "
                    "mean_distance = excluded.mean_distance, "
                    "computed_at = excluded.computed_at",
                    (
                        str(r["window_start"]),
                        int(r.get("n") or 0),
                        None if md is None else float(md),
                        computed_at,
                    ),
                )
            conn.commit()

    def latest_taste_diversity(self) -> List[Dict[str, Any]]:
        """The newest training run's diversity rows, oldest window first
        (possibly older than the active model: it is whatever was last
        computed)."""
        with self.lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT window_start, n, mean_distance, computed_at "
                "FROM taste_diversity "
                "WHERE computed_at = (SELECT MAX(computed_at) FROM taste_diversity) "
                "ORDER BY window_start"
            ).fetchall()
        return [
            {
                "window_start": r["window_start"],
                "n": int(r["n"] or 0),
                "mean_distance": r["mean_distance"],
                "computed_at": r["computed_at"],
            }
            for r in rows
        ]

    def get_t2i_batch_position(self, file_path: str) -> Optional[Tuple[int, int]]:
        """``(1-based index, size)`` of a T2I image within its ``batch_id``,
        ordered by ``t2i_images.id``; None for a non-T2I item or one with
        no batch."""
        with self.lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT id, batch_id FROM t2i_images WHERE file_path = ?",
                (to_posix_path(file_path),),
            ).fetchone()
            if row is None or row["batch_id"] is None:
                return None
            pos = conn.execute(
                "SELECT SUM(CASE WHEN id <= ? THEN 1 ELSE 0 END) AS idx, "
                "COUNT(*) AS size FROM t2i_images WHERE batch_id = ?",
                (row["id"], row["batch_id"]),
            ).fetchone()
        return int(pos["idx"]), int(pos["size"])

    def toggle_favorite(self, file_path: Path) -> bool:
        """Flip ★ only (never the grade or its reasons); the new ★, False
        when the media row is missing or the write failed (logged)."""
        try:
            posix_path = to_posix_path(file_path)
            with self.lock, self._get_connection() as conn:
                row = conn.execute(
                    "SELECT is_favorite FROM media WHERE file_path = ?",
                    (posix_path,),
                ).fetchone()
                if row is None:
                    return False
                target = not bool(row["is_favorite"])
                self._apply_favorite(conn, posix_path, target, None)
                conn.commit()
                return target
        except Exception as e:
            logger.error(f"Failed to toggle favorite for {file_path}: {e}")
            return False

    def set_favorite(self, file_path: Path, is_favorite: bool) -> bool:
        """Set ★ only (``_apply_favorite``): logs ``favorite`` /
        ``unfavorite``, never touches the grade or its reasons. False when
        the media row is missing or the write failed (logged)."""
        try:
            return self.set_favorite_state(str(file_path), is_favorite) is not None
        except Exception as e:
            logger.error(f"Failed to set favorite for {file_path}: {e}")
            return False

    def set_media_hidden(self, file_path: str, hidden: bool) -> bool:
        """Hide/unhide one media row from the default grid query."""
        try:
            with self.lock:
                with self._get_connection() as conn:
                    cur = conn.execute(
                        "UPDATE media SET hidden = ? WHERE file_path = ?",
                        (1 if hidden else 0, to_posix_path(file_path)),
                    )
                    conn.commit()
                    return cur.rowcount > 0  # type: ignore[no-any-return]
        except Exception as e:
            logger.error(f"Failed to set hidden for {file_path}: {e}")
            return False

    def get_favorite_media_paths(self) -> Set[str]:
        try:
            with self._get_connection() as conn:
                rows = conn.execute("SELECT file_path FROM media WHERE is_favorite = 1")
                # Convert paths from POSIX storage format to native format
                return {to_native_path(row["file_path"]) for row in rows}
        except Exception as e:
            logger.error(f"Failed to get favorite media paths: {e}")
            return set()

    def load_favorite_status(self, media_list: List[Media]) -> None:
        try:
            with self._get_connection() as conn:
                for media in media_list:
                    # Convert to POSIX format for database lookup
                    posix_path = to_posix_path(media.file_path)
                    row = conn.execute(
                        "SELECT is_favorite FROM media WHERE file_path = ?",
                        (posix_path,),
                    ).fetchone()
                    if row:
                        media.is_favorite = bool(row["is_favorite"])
        except Exception as e:
            logger.error(f"Failed to load favorite status: {e}")

    def load_playback_speed(self, media_list: List[Media]) -> None:
        """Load playback_speed for a list of media objects from the database."""
        try:
            with self._get_connection() as conn:
                for media in media_list:
                    # Convert to POSIX format for database lookup
                    posix_path = to_posix_path(media.file_path)
                    row = conn.execute(
                        "SELECT playback_speed FROM media WHERE file_path = ?",
                        (posix_path,),
                    ).fetchone()
                    if row and row["playback_speed"] is not None:
                        media.playback_speed = float(row["playback_speed"])
        except Exception as e:
            logger.error(f"Failed to load playback speed: {e}")

    def update_playback_speed(self, file_path: Path, speed: float) -> bool:
        """Update the playback speed for a specific media file."""
        try:
            with self.lock:
                with self._get_connection() as conn:
                    # Convert to POSIX format for database lookup
                    posix_path = to_posix_path(file_path)
                    conn.execute(
                        """
                        UPDATE media
                        SET playback_speed = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE file_path = ?
                    """,
                        (speed, posix_path),
                    )
                    conn.commit()
                    return True
        except Exception as e:
            logger.error(f"Failed to update playback speed for {file_path}: {e}")
            return False

    def update_media_dimensions(self, file_path: Path, width: int, height: int) -> bool:
        """
        Update the dimensions of a media file in the database.

        Args:
            file_path: Path to the media file
            width: New width in pixels
            height: New height in pixels

        Returns:
            True if updated successfully, False otherwise
        """
        try:
            with self.lock:
                with self._get_connection() as conn:
                    # Get the current media record
                    media = self.get_media(file_path)
                    if not media:
                        return False

                    # Update the dimensions in the media object
                    media.width = width
                    media.height = height

                    # Update the database record (use POSIX format for query)
                    posix_path = to_posix_path(file_path)
                    conn.execute(
                        """UPDATE media SET data = ? WHERE file_path = ?""",
                        (media.to_json(), posix_path),  # type: ignore[attr-defined]
                    )

                    conn.commit()
                    return True

        except Exception as e:
            logger.error(f"Error updating media dimensions for {file_path}: {e}")
            return False

    def save_media_hash(
        self, file_path: Path, phash: Optional[str], clip_model: Optional[str] = None
    ) -> bool:
        """Save a perceptual hash for a media file."""
        try:
            with self.lock:
                with self._get_connection() as conn:
                    posix_path = to_posix_path(file_path)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO media_hashes
                            (file_path, phash, clip_model, has_embedding, embedding_updated_at)
                        VALUES (?, ?, ?, 0, NULL)
                    """,
                        (posix_path, phash, clip_model),
                    )
                    conn.commit()
                    return True
        except Exception as e:
            logger.error(f"Failed to save media hash for {file_path}: {e}")
            return False

    def save_media_hash_batch(self, items: List[tuple]) -> int:
        """Save perceptual hashes in batch.

        Each item is a tuple of (file_path: Path, phash: str).
        """
        saved = 0
        try:
            with self.lock:
                with self._get_connection() as conn:
                    for file_path, phash in items:
                        try:
                            posix_path = to_posix_path(file_path)
                            conn.execute(
                                """
                                INSERT OR REPLACE INTO media_hashes
                                    (file_path, phash, clip_model, has_embedding, embedding_updated_at)
                                VALUES (?, ?, NULL, 0, NULL)
                            """,
                                (posix_path, phash),
                            )
                            saved += 1
                        except Exception as e:
                            logger.error(f"Failed to save hash for {file_path}: {e}")
                    conn.commit()
        except Exception as e:
            logger.error(f"Failed to save media hash batch: {e}")
        return saved

    def get_all_phashes(self) -> Dict[str, str]:
        """Return dict of {file_path (native): phash_hex} for all files with a pHash."""
        try:
            with self._get_connection() as conn:
                rows = conn.execute(
                    "SELECT file_path, phash FROM media_hashes WHERE phash IS NOT NULL"
                )
                return {to_native_path(row["file_path"]): row["phash"] for row in rows}
        except Exception as e:
            logger.error(f"Failed to get all phashes: {e}")
            return {}

    def all_media_paths(self) -> List[str]:
        """Every media row's stored (POSIX) path, without reading the data
        blob: the import watcher's seed."""
        with self._get_connection() as conn:
            return [r[0] for r in conn.execute("SELECT file_path FROM media")]

    def media_paths_present(self, paths: Sequence[str]) -> Set[str]:
        """Which of ``paths`` (stored spelling) have a media row."""
        with self._get_connection() as conn:
            return self._existing_media_paths(conn, list(paths))

    def candidate_for(self, path: str) -> Optional[Candidate]:
        """The row at ``path`` (stored POSIX spelling) as a move candidate:
        ``file_size`` and ``modified_at`` (either historical shape, read by
        ``parse_mtime``; the materialised columns, else the JSON blob) and the
        phash from ``media_hashes``. None when there is no row."""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(m.file_size, json_extract(m.data, '$.file_size')),"
                " COALESCE(m.modified_at, json_extract(m.data, '$.modified_at')),"
                " h.phash FROM media m LEFT JOIN media_hashes h"
                " ON h.file_path = m.file_path WHERE m.file_path = ?",
                (path,),
            ).fetchone()
        if row is None or row[0] is None:
            return None
        return Candidate(path, int(row[0]), parse_mtime(row[1]), row[2] or None)

    def media_stat_page(
        self, after: str, limit: int
    ) -> List[Tuple[str, Optional[int], Optional[float]]]:
        """Up to ``limit`` rows after the stored path ``after``, in path
        order: ``(path, file_size, modified_at as epoch seconds)`` (the
        materialised columns, else the JSON blob; either historical shape).
        Each call is its own short read, so a caller pages off the lock."""
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT m.file_path,"
                " COALESCE(m.file_size, json_extract(m.data, '$.file_size')),"
                " COALESCE(m.modified_at, json_extract(m.data, '$.modified_at'))"
                " FROM media m WHERE m.file_path > ? ORDER BY m.file_path LIMIT ?",
                (after, limit),
            ).fetchall()
        return [
            (r[0], None if r[1] is None else int(r[1]), parse_mtime(r[2])) for r in rows
        ]

    def mark_unembedded(self, paths: Iterable[str]) -> int:
        """``has_embedding = 0`` for ``paths`` (stored spelling): the next
        incremental build embeds them again. Ratings are not touched."""
        posix = [to_posix_path(p) for p in paths]
        n = 0
        with self.lock, self._get_connection() as conn:
            for start in range(0, len(posix), 500):
                part = posix[start : start + 500]
                marks = ",".join("?" * len(part))
                n += conn.execute(
                    "UPDATE media_hashes SET has_embedding = 0 "
                    f"WHERE has_embedding != 0 AND file_path IN ({marks})",
                    part,
                ).rowcount
            conn.commit()
        return n

    def set_phash(self, path: str, phash: str) -> None:
        """Store a phash without touching the embedding mark (a row that has
        none is created unembedded)."""
        with self.lock, self._get_connection() as conn:
            conn.execute(
                "INSERT INTO media_hashes (file_path, phash, has_embedding) "
                "SELECT file_path, ?, 0 FROM media WHERE file_path = ? "
                "ON CONFLICT(file_path) DO UPDATE SET phash = excluded.phash",
                (phash, to_posix_path(path)),
            )
            conn.commit()

    def media_missing_derived(self, after: str, limit: int) -> List[str]:
        """Up to ``limit`` stored paths after ``after`` whose ``media_hashes``
        row has no phash (or is missing)."""
        with self._get_connection() as conn:
            return [
                r[0]
                for r in conn.execute(
                    "SELECT m.file_path FROM media m LEFT JOIN media_hashes h"
                    " ON h.file_path = m.file_path"
                    " WHERE m.file_path > ? AND (h.phash IS NULL OR h.phash = '')"
                    " ORDER BY m.file_path LIMIT ?",
                    (after, limit),
                )
            ]

    def get_unembedded_file_paths(self) -> List[str]:
        """Get file paths that exist in media but don't have CLIP embeddings."""
        try:
            with self._get_connection() as conn:
                rows = conn.execute(
                    """
                    SELECT m.file_path FROM media m
                    LEFT JOIN media_hashes mh ON m.file_path = mh.file_path
                    WHERE mh.has_embedding IS NULL OR mh.has_embedding = 0
                """
                )
                return [to_native_path(row["file_path"]) for row in rows]
        except Exception as e:
            logger.error(f"Failed to get unembedded file paths: {e}")
            return []

    def mark_embedded(self, file_paths: List[str], clip_model: str) -> int:
        """Mark files as having CLIP embeddings in the index, now
        (``embedding_updated_at``). The embedding worker calls it only after
        the index holding their rows was saved: the time is the evidence a
        deleted file's row is in any index loaded after it
        (``_loaded_after_mark``)."""
        marked = 0
        try:
            with self.lock:
                with self._get_connection() as conn:
                    for fp in file_paths:
                        posix_path = to_posix_path(fp)
                        conn.execute(
                            """
                            INSERT INTO media_hashes (file_path, clip_model, has_embedding, embedding_updated_at)
                            VALUES (?, ?, 1, CURRENT_TIMESTAMP)
                            ON CONFLICT(file_path) DO UPDATE SET
                                clip_model = excluded.clip_model,
                                has_embedding = 1,
                                embedding_updated_at = CURRENT_TIMESTAMP
                        """,
                            (posix_path, clip_model),
                        )
                        marked += 1
                    conn.commit()
        except Exception as e:
            logger.error(f"Failed to mark files as embedded: {e}")
        return marked

    def mark_embedding_skipped(self, file_paths: List[str]) -> int:
        """Mark files as permanently skipped for embedding (e.g. corrupt, unreadable).

        Sets has_embedding = -1 so get_unembedded_file_paths() excludes them.
        A full rebuild (clear_embeddings) resets these back to 0 for retry.
        """
        if not file_paths:
            return 0
        marked = 0
        try:
            with self.lock:
                with self._get_connection() as conn:
                    for fp in file_paths:
                        posix_path = to_posix_path(fp)
                        conn.execute(
                            """
                            INSERT INTO media_hashes (file_path, has_embedding)
                            VALUES (?, -1)
                            ON CONFLICT(file_path) DO UPDATE SET
                                has_embedding = -1
                        """,
                            (posix_path,),
                        )
                        marked += 1
                    conn.commit()
        except Exception as e:
            logger.error(f"Failed to mark files as skipped: {e}")
        return marked

    def clear_embeddings(self) -> bool:
        """Reset all has_embedding flags (used when CLIP model changes)."""
        try:
            with self.lock:
                with self._get_connection() as conn:
                    conn.execute(
                        "UPDATE media_hashes SET has_embedding = 0, clip_model = NULL, embedding_updated_at = NULL"
                    )
                    conn.commit()
                    return True
        except Exception as e:
            logger.error(f"Failed to clear embeddings: {e}")
            return False

    def get_embedding_stats(self) -> Dict[str, Any]:
        """Get statistics about embedding coverage."""
        try:
            with self._get_connection() as conn:
                total = conn.execute("SELECT COUNT(*) as c FROM media").fetchone()["c"]
                hashed = conn.execute(
                    "SELECT COUNT(*) as c FROM media_hashes WHERE phash IS NOT NULL"
                ).fetchone()["c"]
                embedded = conn.execute(
                    "SELECT COUNT(*) as c FROM media_hashes WHERE has_embedding = 1"
                ).fetchone()["c"]
                model_row = conn.execute(
                    "SELECT clip_model FROM media_hashes WHERE clip_model IS NOT NULL LIMIT 1"
                ).fetchone()
                return {
                    "total_media": total,
                    "hashed": hashed,
                    "embedded": embedded,
                    "clip_model": model_row["clip_model"] if model_row else None,
                }
        except Exception as e:
            logger.error(f"Failed to get embedding stats: {e}")
            return {
                "total_media": 0,
                "hashed": 0,
                "embedded": 0,
                "clip_model": None,
            }

    def get_stats(self) -> Dict[str, Any]:
        try:
            with self._get_connection() as conn:
                total_media = conn.execute(
                    "SELECT COUNT(*) as count FROM media"
                ).fetchone()["count"]

                sources = {}
                rows = conn.execute(
                    """
                    SELECT json_extract(data, '$.metadata_source') as source, COUNT(*) as count
                    FROM media
                    GROUP BY source
                """
                )
                for row in rows:
                    source = row["source"] or "unknown"
                    sources[source] = row["count"]

                db_size = self.db_file.stat().st_size if self.db_file.exists() else 0

                return {
                    "total_media": total_media,
                    "by_source": sources,
                    "db_size_bytes": db_size,
                }
        except Exception as e:
            logger.error(f"Failed to get stats: {e}")
            return {"total_media": 0, "by_source": {}, "db_size_bytes": 0}

    def truncate_all_data(self) -> bool:
        try:
            with self.lock:
                # First, delete data in a transaction
                with self._get_connection() as conn:
                    # Delete all data from both tables
                    conn.execute("DELETE FROM indices")
                    conn.execute("DELETE FROM media")

                    try:
                        conn.execute("DELETE FROM sqlite_sequence WHERE name='media'")
                        conn.execute("DELETE FROM sqlite_sequence WHERE name='indices'")
                    except Exception:
                        # sqlite_sequence doesn't exist if no auto-increment columns are used
                        pass

                    conn.commit()

                with self._get_connection() as conn:
                    conn.execute("VACUUM")

                logger.info("Successfully truncated all database data")
                return True
        except Exception as e:
            logger.error(f"Failed to truncate database: {e}")
            return False

    # ------------------------------------------------------------------
    # Taste-state snapshot (full clean & rescan)
    # ------------------------------------------------------------------
    #
    # ``truncate_all_data`` deletes every media row -- with its data blob
    # and ``indices`` rows, where a library prompt and model names are read
    # from -- and media_judgments / media_categories / hindsight_briefs
    # cascade with it. judgment_events, categories, media_tombstones,
    # t2i_images and i2v_videos carry no FK to media and survive. The
    # full-clean scan takes this snapshot first and puts it back verbatim
    # afterwards.

    def export_taste_state(self) -> Dict[str, Any]:
        """Snapshot (``version`` 3) every media_judgments row -- file_path,
        grade, reasons, seen_at, judged_at, confirmed_at; no legacy
        ``passed`` -- every media_categories link (with its category name),
        every ``is_favorite = 1`` path (★ only: it carries no grade), every
        hindsight brief (``briefs``: file_path, brief, model, created_at, as
        ``hindsight_briefs`` holds them) and each ✓ library image's metadata
        prompt and model names (``library_prompts``: file_path, prompt,
        model_name -- what ``_library_prompt`` gives a delete's tombstone,
        model_name a sorted JSON list; ``_keeps_library_prompt`` picks the
        images, and one with neither is left out). Paths are the stored
        POSIX form. Plain JSON-serialisable data."""
        with self.lock, self._get_connection() as conn:
            judgments = [
                dict(r)
                for r in conn.execute(
                    "SELECT file_path, grade, reasons, seen_at, judged_at, "
                    "confirmed_at FROM media_judgments ORDER BY file_path"
                ).fetchall()
            ]
            links = [
                dict(r)
                for r in conn.execute(
                    "SELECT mc.file_path, mc.category_id, c.name AS category_name, "
                    "mc.source, mc.assigned_at FROM media_categories mc "
                    "JOIN categories c ON c.id = mc.category_id "
                    "ORDER BY mc.file_path, mc.category_id"
                ).fetchall()
            ]
            favorites = [
                r["file_path"]
                for r in conn.execute(
                    "SELECT file_path FROM media WHERE is_favorite = 1 "
                    "ORDER BY file_path"
                ).fetchall()
            ]
            briefs = [
                dict(r)
                for r in conn.execute(
                    "SELECT file_path, brief, model, created_at "
                    "FROM hindsight_briefs ORDER BY file_path"
                ).fetchall()
            ]
            library_prompts: List[Dict[str, Any]] = []
            # The ✓ rows come from the (grade, file_path) index; the two
            # lineage tables are searched by their unique file_path.
            for r in conn.execute(
                "SELECT j.file_path, j.grade, "
                "EXISTS (SELECT 1 FROM t2i_images g "
                "WHERE g.file_path = j.file_path) "
                "OR EXISTS (SELECT 1 FROM i2v_videos v "
                "WHERE v.file_path = j.file_path) AS generated "
                "FROM media_judgments j WHERE j.grade = 'pass' "
                "ORDER BY j.file_path"
            ).fetchall():
                path = r["file_path"]
                if not self._keeps_library_prompt(
                    path, r["grade"], bool(r["generated"])
                ):
                    continue
                prompt, model_name = self._library_prompt(conn, path)
                if prompt is not None or model_name is not None:
                    library_prompts.append(
                        {"file_path": path, "prompt": prompt, "model_name": model_name}
                    )
        return {
            "version": TASTE_SNAPSHOT_VERSION,
            "taken_at": self._iso(None),
            "judgments": judgments,
            "categories": links,
            "favorites": favorites,
            "briefs": briefs,
            "library_prompts": library_prompts,
        }

    def restore_taste_state(
        self, snapshot: Dict[str, Any], tombstone_missing: bool = False
    ) -> Dict[str, Any]:
        """Put a version-3 ``export_taste_state`` snapshot back for every
        path whose media row exists again: judgment rows verbatim (the
        grade as stored, never derived; original timestamps), category
        links (only for categories that still exist), ★ by raw UPDATE and
        the hindsight brief as stored (model and ``created_at`` included).
        Logs **no** judgment_events -- this is a put-back, not a
        re-judgment. Idempotent. A snapshot of any other version (an older
        one must be translated first) is refused with ValueError before
        anything is written.

        Never overwrites newer data: a path whose live row already carries
        a grade, a reason or a ``judged_at`` (it was graded, or a grade
        cleared, after it re-appeared) keeps that row; a seen-only row is
        filled from the snapshot. ★ is not a grade, so neither blocks the
        other: a ★ set after the item re-appeared never stops its grade
        coming back, and the snapshot's ★ is put back beside a newer grade.
        A restore only ever sets ★, never clears it. Category links and
        briefs are added with ON CONFLICT DO NOTHING: a path briefed again
        after it re-appeared keeps that brief.

        With ``tombstone_missing``, each snapshot path whose media row did
        not come back gets one media_tombstones row built from the snapshot
        (``_tombstone_from_snapshot``): the brief and its model, a ✓ library
        image's ``library_prompts`` prompt and model names and the lineage
        of the surviving t2i/i2v row -- for a path a delete would tombstone,
        the row ``_write_tombstones`` writes, but with no thumbnail (the
        rescan did not find the file) and no FAISS evidence. It gets no
        vector: the truncate took the item's embedding record with it, so
        nothing says whose row the FAISS index holds at the path;
        ``embedded_model`` stays NULL, which the by-path backfill treats as
        no evidence (the old guards). A snapshot path is any path with an
        entry in it, so a ★-only or brief-only one, which a delete never
        tombstones, gets a tombstone too, with no grade. Returns
        ``{restored, missing, tombstoned}`` counted in paths plus
        ``remaining``: the snapshot narrowed to the paths that were not
        restored (same shape and version, same ``taken_at``)."""
        version = snapshot.get("version")
        if version != TASTE_SNAPSHOT_VERSION:
            raise ValueError(
                f"taste snapshot version {version!r} is not "
                f"{TASTE_SNAPSHOT_VERSION}: translate an older one first"
            )
        judgments: Dict[str, Dict[str, Any]] = {
            j["file_path"]: j for j in snapshot.get("judgments") or []
        }
        links_by_path: Dict[str, List[Dict[str, Any]]] = {}
        for link in snapshot.get("categories") or []:
            links_by_path.setdefault(link["file_path"], []).append(link)
        favorites = set(snapshot.get("favorites") or [])
        briefs: Dict[str, Dict[str, Any]] = {
            b["file_path"]: b for b in snapshot.get("briefs") or []
        }
        prompts: Dict[str, Dict[str, Any]] = {
            lp["file_path"]: lp for lp in snapshot.get("library_prompts") or []
        }
        paths = sorted(
            set(judgments) | set(links_by_path) | favorites | set(briefs) | set(prompts)
        )

        restored = missing = tombstoned = 0
        missing_paths: List[str] = []
        with self.lock, self._get_connection() as conn:
            existing_cats = {
                int(r["id"]) for r in conn.execute("SELECT id FROM categories")
            }
            now = self._iso(None)
            for path in paths:
                media_row = conn.execute(
                    "SELECT 1 FROM media WHERE file_path = ?", (path,)
                ).fetchone()
                path_links = links_by_path.get(path, [])
                if media_row is None:
                    missing += 1
                    missing_paths.append(path)
                    if tombstone_missing:
                        self._tombstone_from_snapshot(
                            conn,
                            path,
                            now,
                            path in favorites,
                            judgments.get(path),
                            path_links,
                            briefs.get(path),
                            prompts.get(path),
                        )
                        tombstoned += 1
                    continue
                restored += 1
                if path in favorites:
                    conn.execute(
                        "UPDATE media SET is_favorite = 1 WHERE file_path = ?",
                        (path,),
                    )
                j = judgments.get(path)
                if j is not None and not self._has_newer_judgment(conn, path):
                    self._put_back_judgment(conn, path, j)
                for lk in path_links:
                    if int(lk["category_id"]) not in existing_cats:
                        continue
                    conn.execute(
                        "INSERT INTO media_categories "
                        "(file_path, category_id, source, assigned_at) "
                        "VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(file_path, category_id) DO NOTHING",
                        (path, int(lk["category_id"]), lk["source"], lk["assigned_at"]),
                    )
                self._put_back_brief(conn, path, briefs.get(path))
            conn.commit()
        keep = set(missing_paths)
        remaining = {
            # Keeps the version even when no judgment row is left: a
            # version-less file is read as written before grades, where a
            # favorite means ✓.
            "version": TASTE_SNAPSHOT_VERSION,
            "taken_at": snapshot.get("taken_at"),
            "judgments": [j for p, j in judgments.items() if p in keep],
            "categories": [
                lk for p, links in links_by_path.items() if p in keep for lk in links
            ],
            "favorites": sorted(favorites & keep),
            "briefs": [b for p, b in briefs.items() if p in keep],
            "library_prompts": [lp for p, lp in prompts.items() if p in keep],
        }
        return {
            "restored": restored,
            "missing": missing,
            "tombstoned": tombstoned,
            "remaining": remaining,
        }

    @staticmethod
    def _has_newer_judgment(conn: sqlite3.Connection, path: str) -> bool:
        """True when the live row carries a rating the snapshot must not
        overwrite: a grade, any reason, or a ``judged_at`` (set by every
        grade change, a clear included). ★ is not a rating: a ★ set after
        the item re-appeared never blocks the put-back."""
        row = conn.execute(
            "SELECT grade, reasons, judged_at FROM media_judgments "
            "WHERE file_path = ?",
            (path,),
        ).fetchone()
        if row is None:
            return False
        return bool(
            row["grade"] is not None
            or row["judged_at"] is not None
            or (row["reasons"] or "[]") != "[]"
        )

    @staticmethod
    def _put_back_judgment(
        conn: sqlite3.Connection, path: str, j: Dict[str, Any]
    ) -> None:
        """Write a version-3 snapshot judgment verbatim over an absent or
        seen-only row, keeping the live seen_at only when the snapshot has
        none. The grade is copied as stored, never derived. Caller holds
        the lock."""
        conn.execute(
            "INSERT INTO media_judgments (file_path, grade, "
            "reasons, seen_at, judged_at, confirmed_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(file_path) DO UPDATE SET "
            "grade = excluded.grade, "
            "reasons = excluded.reasons, "
            "seen_at = COALESCE(excluded.seen_at, media_judgments.seen_at), "
            "judged_at = excluded.judged_at, "
            "confirmed_at = excluded.confirmed_at",
            (
                path,
                j["grade"],
                j["reasons"],
                j["seen_at"],
                j["judged_at"],
                j["confirmed_at"],
            ),
        )

    @staticmethod
    def _put_back_brief(
        conn: sqlite3.Connection, path: str, brief: Optional[Dict[str, Any]]
    ) -> None:
        """Put a snapshot hindsight brief back as stored (its model and
        ``created_at`` too) unless the path has one again: a brief written
        after the item re-appeared is never overwritten. Caller holds the
        lock."""
        if brief is None:
            return
        conn.execute(
            "INSERT INTO hindsight_briefs (file_path, brief, model, created_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(file_path) DO NOTHING",
            (path, brief["brief"], brief["model"], brief["created_at"]),
        )

    def _tombstone_from_snapshot(
        self,
        conn: sqlite3.Connection,
        path: str,
        now: str,
        is_favorite: bool,
        judgment: Optional[Dict[str, Any]],
        links: List[Dict[str, Any]],
        brief: Optional[Dict[str, Any]],
        library: Optional[Dict[str, Any]],
    ) -> None:
        """The tombstone of a snapshot path that did not come back, from the
        snapshot: the brief and its model, a ✓ library image's
        ``library_prompts`` prompt and model names, and the lineage of the
        surviving t2i/i2v row -- for a path a delete would tombstone, what
        ``_write_tombstones`` keeps. No thumbnail: the rescan did not find
        the file, so there is none to archive. No FAISS evidence either
        (``embedded_model`` / ``embedded_at`` NULL, so no vector is read):
        the truncate took the item's embedding record with it. Caller holds
        the lock."""
        self._insert_tombstone(
            conn,
            path,
            now,
            is_favorite,
            judgment,
            [lk["category_name"] for lk in links],
            conn.execute(
                "SELECT * FROM t2i_images WHERE file_path = ? LIMIT 1", (path,)
            ).fetchone(),
            conn.execute(
                "SELECT * FROM i2v_videos WHERE file_path = ? LIMIT 1", (path,)
            ).fetchone(),
            brief=brief["brief"] if brief is not None else None,
            brief_model=brief["model"] if brief is not None else None,
            prompt=library["prompt"] if library is not None else None,
            model_name=library["model_name"] if library is not None else None,
            embedded_model=None,
            embedded_at=None,
        )

    # ------------------------------------------------------------------
    # Folders (manual + smart)
    # ------------------------------------------------------------------
    #
    # Records use the exact shape the frontend already produces so the
    # Pinia store can swap its persistence layer without reshaping the
    # rest of the UI. ``rules`` is stored as a JSON string on disk and
    # surfaced as a dict; ``items`` is resolved from folder_items on read
    # (manual folders only). ``count`` is materialized server-side so the
    # sidebar row count doesn't need a separate round-trip.

    @staticmethod
    def _row_to_folder(
        row: sqlite3.Row,
        items: Optional[List[str]] = None,
        count: int = 0,
    ) -> Dict[str, Any]:
        kind = row["kind"]
        record: Dict[str, Any] = {
            "id": row["id"],
            "kind": kind,
            "name": row["name"],
            "icon": row["icon"],
            "sort_order": row["sort_order"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "count": count,
        }
        if kind == "smart":
            import json as _json

            rules_raw = row["rules"] or ""
            try:
                record["rules"] = _json.loads(rules_raw) if rules_raw else None
            except Exception:
                record["rules"] = None
        else:
            record["items"] = items if items is not None else []
        return record

    def list_folders(self) -> List[Dict[str, Any]]:
        """Return all folders as a list of records.

        Manual folders carry an ``items`` list; smart folders carry a
        ``rules`` dict. Both carry a materialized ``count`` — for manual
        it's the number of items, for smart it's left at 0 (membership
        is computed client-side against in-memory Media; hydrating it
        server-side would require applying the rule engine here too).
        """
        with self._get_connection() as conn:
            folders = conn.execute(
                "SELECT id, kind, name, icon, rules, sort_order, "
                "created_at, updated_at "
                "FROM folders ORDER BY kind, sort_order, created_at"
            ).fetchall()
            if not folders:
                return []
            # Pre-fetch items per manual folder in one pass.
            items_by_folder: Dict[str, List[str]] = {}
            counts: Dict[str, int] = {}
            manual_ids = [f["id"] for f in folders if f["kind"] == "manual"]
            if manual_ids:
                placeholders = ",".join("?" for _ in manual_ids)
                rows = conn.execute(
                    "SELECT folder_id, file_path FROM folder_items "
                    f"WHERE folder_id IN ({placeholders}) "
                    "ORDER BY folder_id, added_at",
                    manual_ids,
                ).fetchall()
                for r in rows:
                    fid = r["folder_id"]
                    items_by_folder.setdefault(fid, []).append(
                        to_native_path(r["file_path"])
                    )
                for fid, paths in items_by_folder.items():
                    counts[fid] = len(paths)
            return [
                self._row_to_folder(
                    f,
                    items=(
                        items_by_folder.get(f["id"], [])
                        if f["kind"] == "manual"
                        else None
                    ),
                    count=counts.get(f["id"], 0),
                )
                for f in folders
            ]

    def get_folder(self, folder_id: str) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT id, kind, name, icon, rules, sort_order, "
                "created_at, updated_at FROM folders WHERE id = ?",
                (folder_id,),
            ).fetchone()
            if row is None:
                return None
            items: Optional[List[str]] = None
            count = 0
            if row["kind"] == "manual":
                paths = conn.execute(
                    "SELECT file_path FROM folder_items "
                    "WHERE folder_id = ? ORDER BY added_at",
                    (folder_id,),
                ).fetchall()
                items = [to_native_path(p["file_path"]) for p in paths]
                count = len(items)
            return self._row_to_folder(row, items=items, count=count)

    def create_folder(
        self,
        folder_id: str,
        kind: str,
        name: str,
        icon: str = "pi-folder",
        rules: Optional[Dict[str, Any]] = None,
        items: Optional[List[str]] = None,
        sort_order: int = 0,
    ) -> Optional[Dict[str, Any]]:
        """Create a folder and return the normalized record.

        Returns None if the insert conflicts (duplicate id). Callers
        should treat that as a client bug — ids are UUIDs generated by
        the frontend.
        """
        if kind not in ("manual", "smart"):
            raise ValueError(f"invalid folder kind: {kind!r}")
        import json as _json
        import time as _time

        rules_blob = _json.dumps(rules) if kind == "smart" and rules else None
        now = _time.time()
        try:
            with self.lock:
                with self._get_connection() as conn:
                    conn.execute(
                        "INSERT INTO folders "
                        "(id, kind, name, icon, rules, sort_order, "
                        " created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            folder_id,
                            kind,
                            name,
                            icon,
                            rules_blob,
                            sort_order,
                            now,
                            now,
                        ),
                    )
                    if kind == "manual" and items:
                        unique = list(dict.fromkeys(items))
                        conn.executemany(
                            "INSERT OR IGNORE INTO folder_items "
                            "(folder_id, file_path, added_at) "
                            "VALUES (?, ?, ?)",
                            [(folder_id, to_posix_path(Path(p)), now) for p in unique],
                        )
                    conn.commit()
        except sqlite3.IntegrityError as e:
            logger.error(f"Failed to create folder {folder_id}: {e}")
            return None
        return self.get_folder(folder_id)

    def update_folder(
        self,
        folder_id: str,
        name: Optional[str] = None,
        icon: Optional[str] = None,
        rules: Optional[Dict[str, Any]] = None,
        sort_order: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Patch a folder record. Only fields passed as non-None are written.

        Returns the updated record, or None if the folder doesn't exist.
        Passing ``rules`` on a manual folder is silently ignored.
        """
        sets: List[str] = []
        params: List[Any] = []
        if name is not None:
            sets.append("name = ?")
            params.append(name)
        if icon is not None:
            sets.append("icon = ?")
            params.append(icon)
        if sort_order is not None:
            sets.append("sort_order = ?")
            params.append(int(sort_order))
        if rules is not None:
            import json as _json

            sets.append("rules = ?")
            params.append(_json.dumps(rules))
        if not sets:
            # No-op patch: still bump updated_at so the WS broadcast is
            # truthful about "something changed".
            return self.get_folder(folder_id)
        import time as _time

        sets.append("updated_at = ?")
        params.append(_time.time())
        params.append(folder_id)
        with self.lock:
            with self._get_connection() as conn:
                cur = conn.execute(
                    f"UPDATE folders SET {', '.join(sets)} WHERE id = ?",
                    params,
                )
                conn.commit()
                if cur.rowcount == 0:
                    return None
        return self.get_folder(folder_id)

    def delete_folder(self, folder_id: str) -> bool:
        with self.lock:
            with self._get_connection() as conn:
                cur = conn.execute("DELETE FROM folders WHERE id = ?", (folder_id,))
                conn.commit()
                return int(cur.rowcount) > 0

    def add_folder_items(self, folder_id: str, paths: List[str]) -> Optional[int]:
        """Add paths to a manual folder. Returns the number actually added
        (dedupes against existing membership), or None if the folder
        doesn't exist or is a smart folder.
        """
        if not paths:
            return 0
        import time as _time

        with self.lock:
            with self._get_connection() as conn:
                row = conn.execute(
                    "SELECT kind FROM folders WHERE id = ?", (folder_id,)
                ).fetchone()
                if row is None or row["kind"] != "manual":
                    return None
                now = _time.time()
                unique = list(dict.fromkeys(paths))
                before = conn.execute(
                    "SELECT COUNT(*) AS n FROM folder_items " "WHERE folder_id = ?",
                    (folder_id,),
                ).fetchone()["n"]
                conn.executemany(
                    "INSERT OR IGNORE INTO folder_items "
                    "(folder_id, file_path, added_at) VALUES (?, ?, ?)",
                    [(folder_id, to_posix_path(Path(p)), now) for p in unique],
                )
                after = conn.execute(
                    "SELECT COUNT(*) AS n FROM folder_items " "WHERE folder_id = ?",
                    (folder_id,),
                ).fetchone()["n"]
                if after != before:
                    conn.execute(
                        "UPDATE folders SET updated_at = ? WHERE id = ?",
                        (now, folder_id),
                    )
                conn.commit()
                return int(after - before)

    def remove_folder_items(self, folder_id: str, paths: List[str]) -> Optional[int]:
        """Remove paths from a manual folder. Returns the number actually
        removed, or None if the folder doesn't exist or is a smart folder.
        """
        if not paths:
            return 0
        import time as _time

        with self.lock:
            with self._get_connection() as conn:
                row = conn.execute(
                    "SELECT kind FROM folders WHERE id = ?", (folder_id,)
                ).fetchone()
                if row is None or row["kind"] != "manual":
                    return None
                posix_paths = [to_posix_path(Path(p)) for p in paths]
                placeholders = ",".join("?" for _ in posix_paths)
                cur = conn.execute(
                    f"DELETE FROM folder_items WHERE folder_id = ? "
                    f"AND file_path IN ({placeholders})",
                    [folder_id, *posix_paths],
                )
                removed = int(cur.rowcount)
                if removed:
                    conn.execute(
                        "UPDATE folders SET updated_at = ? WHERE id = ?",
                        (_time.time(), folder_id),
                    )
                conn.commit()
                return removed
