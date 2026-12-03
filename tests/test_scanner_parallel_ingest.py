"""Scanner.scan_directory ingests several files at a time."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import List, Optional
from unittest.mock import MagicMock

import pytest
from PIL import Image

from metascan.core import scanner as scanner_mod
from metascan.core.database_sqlite import DatabaseManager
from metascan.core.media import Media
from metascan.core.scanner import Scanner


def _pngs(folder: Path, n: int) -> List[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for i in range(n):
        p = folder / f"img{i:03d}.png"
        Image.new("RGB", (32 + i % 7, 32), (i * 7 % 255, 30, 90)).save(p)
        out.append(p)
    return out


def _rows(db: DatabaseManager) -> dict:
    out = {}
    for path, phash in db.get_all_phashes().items():
        m = db.get_media(Path(path))
        assert m is not None
        out[Path(path).name] = (m.width, m.height, m.file_size, phash)
    return out


@pytest.mark.parametrize("workers", [1, 4, 8])
def test_parallel_scan_stores_what_a_serial_scan_does(tmp_path: Path, workers: int):
    _pngs(tmp_path / "media", 40)
    (tmp_path / "media" / "junk.png").write_bytes(b"not an image")

    serial_db = DatabaseManager(tmp_path / "serial")
    serial = Scanner(serial_db).scan_directory(
        str(tmp_path / "media"), ingest_workers=1
    )
    db = DatabaseManager(tmp_path / f"db{workers}")
    count = Scanner(db).scan_directory(str(tmp_path / "media"), ingest_workers=workers)

    assert count == serial == 40
    assert _rows(db) == _rows(serial_db)
    assert len(_rows(db)) == 40


def test_the_default_runs_files_at_the_same_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _pngs(tmp_path / "media", 16)
    db = DatabaseManager(tmp_path / "db")
    scanner = Scanner(db)
    lock = threading.Lock()
    running = 0
    peak = 0

    def slow_ingest(path: Path) -> Optional[Media]:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)  # stands in for waiting on ExifTool / ffmpeg
        with lock:
            running -= 1
        return MagicMock(spec=Media)

    monkeypatch.setattr(scanner, "ingest_file", slow_ingest)
    assert scanner.scan_directory(str(tmp_path / "media")) == len(files)
    assert 1 < peak <= scanner_mod.SCAN_INGEST_WORKERS


def test_progress_runs_on_the_calling_thread_once_per_file(tmp_path: Path) -> None:
    _pngs(tmp_path / "media", 20)
    db = DatabaseManager(tmp_path / "db")
    seen = []
    caller = threading.get_ident()

    def progress(current: int, total: int, path: Path) -> bool:
        assert threading.get_ident() == caller
        seen.append((current, total))
        return True

    Scanner(db).scan_directory(
        str(tmp_path / "media"), True, progress, ingest_workers=4
    )
    assert seen == [(i, 20) for i in range(1, 21)]


def test_a_cancel_stops_handing_out_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pngs(tmp_path / "media", 60)
    db = DatabaseManager(tmp_path / "db")
    scanner = Scanner(db)
    started: List[Path] = []
    lock = threading.Lock()

    def ingest(path: Path) -> Optional[Media]:
        with lock:
            started.append(path)
        time.sleep(0.01)
        return MagicMock(spec=Media)

    monkeypatch.setattr(scanner, "ingest_file", ingest)

    def progress(current: int, total: int, path: Path) -> bool:
        return current <= 10  # the 11th file is refused

    count = scanner.scan_directory(
        str(tmp_path / "media"), True, progress, ingest_workers=4
    )
    # Every file handed out finishes and counts; nothing after the cancel.
    assert count == len(started) == 10


def test_a_file_that_raises_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _pngs(tmp_path / "media", 12)
    db = DatabaseManager(tmp_path / "db")
    scanner = Scanner(db)
    real = scanner.ingest_file

    def ingest(path: Path) -> Optional[Media]:
        if path.name == "img005.png":
            raise OSError("the drive went away")
        return real(path)

    monkeypatch.setattr(scanner, "ingest_file", ingest)
    assert scanner.scan_directory(str(tmp_path / "media"), ingest_workers=4) == 11
    assert len(_rows(db)) == 11
    assert db.get_media(files[5]) is None


def test_an_existing_file_is_skipped_as_before(tmp_path: Path) -> None:
    _pngs(tmp_path / "media", 6)
    db = DatabaseManager(tmp_path / "db")
    assert Scanner(db).scan_directory(str(tmp_path / "media")) == 6
    _pngs(tmp_path / "media" / "more", 3)
    assert Scanner(db).scan_directory(str(tmp_path / "media")) == 3
