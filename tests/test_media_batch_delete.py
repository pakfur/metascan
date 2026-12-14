"""POST /api/media-batch/delete: Select mode's Delete. Each file goes the
single delete's way (trash, then row, a tombstone keeping its grade), and a
file that fails fails alone."""

import os
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from metascan.core.database_sqlite import DatabaseManager
from metascan.core.media import Media
from metascan.utils.path_utils import to_native_path


def _media(path: Path) -> Media:
    return Media(
        file_path=path,
        file_size=1,
        width=1,
        height=1,
        format="png",
        created_at=datetime.now(),
        modified_at=datetime.now(),
    )


@pytest.fixture
def setup(tmp_path):
    os.environ.setdefault("METASCAN_API_KEY", "")
    lib = tmp_path / "lib"
    lib.mkdir()
    files = []
    for name in ("a.png", "b.png", "c.png"):
        f = lib / name
        f.write_bytes(b"synthetic")
        files.append(f)
    db = DatabaseManager(tmp_path / "db")
    for f in files:
        db.save_media(_media(f))
    import backend.dependencies as deps

    old = deps._db_singleton
    deps._db_singleton = db  # type: ignore[attr-defined]
    trashed = []

    def fake_trash(path: str) -> None:
        if Path(path).name == "c.png":
            raise OSError("refused")
        trashed.append(Path(path).name)
        Path(path).unlink()

    with patch("backend.dependencies.get_data_dir", return_value=tmp_path), patch(
        "backend.services.media_service.send2trash", fake_trash
    ):
        from backend.api import judgments, media

        app = FastAPI()
        app.include_router(media.router)
        app.include_router(judgments.router)
        yield TestClient(app), db, files, trashed
    deps._db_singleton = old  # type: ignore[attr-defined]
    db.close()


def _listed(client) -> set:
    return {Path(r["file_path"]).name for r in client.get("/api/media").json()}


def test_batch_delete_deletes_each_and_reports_failures(setup) -> None:
    client, db, files, trashed = setup
    paths = [to_native_path(str(f)) for f in files]
    r = client.post("/api/media-batch/delete", json={"paths": paths})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "deleted"
    assert [Path(p).name for p in body["deleted"]] == ["a.png", "b.png"]
    assert [Path(p).name for p in body["failed"]] == ["c.png"]
    assert trashed == ["a.png", "b.png"]
    # The failed file keeps its row and its file.
    assert _listed(client) == {"c.png"}
    assert files[2].exists()


def test_batch_delete_keeps_a_grade_as_a_tombstone(setup) -> None:
    client, db, files, _ = setup
    path = to_native_path(str(files[0]))
    assert (
        client.patch(f"/api/judgments/{path}", json={"grade": "pass"}).status_code
        == 200
    )
    r = client.post("/api/media-batch/delete", json={"paths": [path]})
    assert r.json()["deleted"] == [path]
    with db._get_connection() as conn:
        grades = [row[0] for row in conn.execute("SELECT grade FROM media_tombstones")]
    assert grades == ["pass"]


def test_batch_delete_unknown_path_fails_alone(setup) -> None:
    client, _, files, _ = setup
    known = to_native_path(str(files[1]))
    r = client.post(
        "/api/media-batch/delete", json={"paths": ["/nowhere/x.png", known]}
    )
    assert r.json()["deleted"] == [known]
    assert r.json()["failed"] == ["/nowhere/x.png"]


@pytest.mark.parametrize("body", [{}, {"paths": "a"}, {"paths": [1]}])
def test_batch_delete_rejects_a_bad_body(setup, body) -> None:
    client, *_ = setup
    assert client.post("/api/media-batch/delete", json=body).status_code == 422
