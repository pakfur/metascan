"""user_version 8 -> 9: the storyboard fields nothing reads are dropped."""

import json
import sqlite3

import pytest

from metascan.core import database_sqlite
from metascan.core.database_sqlite import (
    STORYBOARD_FIELDS_V9,
    DatabaseManager,
    MigrationError,
)

pytestmark = pytest.mark.skipif(
    not database_sqlite._can_drop_columns(),
    reason="this SQLite cannot drop a column",
)


def _columns(path, table):
    conn = sqlite3.connect(path)
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def _version(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def _run(path, *statements):
    conn = sqlite3.connect(path)
    try:
        for sql in statements:
            conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def old(tmp_path):
    """A version 8 database with one invented shot; ``(folder, file, ids)``."""
    db = DatabaseManager(tmp_path)
    sb = db.create_storyboard(
        name="B", target_model="sd", architecture="t2i", source_text="Premise."
    )
    scene = db.create_scene(sb, name="S", brief="Maya waits.")
    panel = db.create_panel(scene, action="a", duration_s=4.0)
    (beat,), _ = db.replace_panel_beats(
        panel, [{"action": "b", "light_quality": "soft"}]
    )
    path = tmp_path / "metascan.db"
    _run(
        path,
        *(f"ALTER TABLE {t} ADD COLUMN {c} TEXT" for t, c in STORYBOARD_FIELDS_V9),
        *(f"UPDATE {t} SET {c} = 'x'" for t, c in STORYBOARD_FIELDS_V9),
        "PRAGMA user_version = 8",
    )
    return tmp_path, path, (sb, scene, panel, beat)


def test_v9_drops_the_fields_and_keeps_the_rest(old):
    folder, path, (sb, *_) = old
    db = DatabaseManager(folder)
    assert _version(path) == 9
    for table, column in STORYBOARD_FIELDS_V9:
        assert column not in _columns(path, table)
    tree = db.get_storyboard_tree(sb)
    scene = tree["scenes"][0]
    assert (tree["source_text"], scene["brief"]) == ("Premise.", "Maya waits.")
    beat = scene["panels"][0]["beats"][0]
    assert (beat["action"], beat["light_quality"]) == ("b", "soft")
    DatabaseManager(folder)  # opening it again changes nothing
    assert _version(path) == 9


def test_v9_keeps_the_fields_unread_when_they_cannot_go(old, monkeypatch):
    folder, path, (sb, *_) = old
    monkeypatch.setattr(database_sqlite, "_can_drop_columns", lambda: False)
    db = DatabaseManager(folder)
    assert _version(path) == 9
    assert "composition" in _columns(path, "beats")
    scene = db.create_scene(sb, name="S2")
    panel = db.create_panel(scene, action="a", duration_s=4.0)
    db.replace_panel_beats(panel, [{"action": "c"}])


def test_v9_survives_a_view_that_names_a_field(old):
    folder, path, _ = old
    _run(path, "CREATE VIEW v AS SELECT notes FROM scenes")
    DatabaseManager(folder)
    assert _version(path) == 9
    # all or nothing
    assert {"composition", "reveals"} <= _columns(path, "beats")


def test_a_failed_v9_changes_nothing(old, monkeypatch):
    folder, path, _ = old

    def boom():
        raise RuntimeError("disk")

    monkeypatch.setattr(database_sqlite, "_can_drop_columns", boom)
    with pytest.raises(MigrationError):
        DatabaseManager(folder)
    assert _version(path) == 8 and "notes" in _columns(path, "scenes")


def test_a_version_saved_before_v9_does_not_look_changed(old):
    folder, path, (_, scene, panel, beat) = old
    db = DatabaseManager(folder)
    version = db.save_plan_version(scene, "rewrite")
    conn = sqlite3.connect(path)
    data = json.loads(
        conn.execute(
            "SELECT data FROM plan_versions WHERE id = ?", (version,)
        ).fetchone()[0]
    )
    data["panels"][0]["beats"][0].update(composition="centered", reveals="x")
    conn.execute(
        "UPDATE plan_versions SET data = ? WHERE id = ?", (json.dumps(data), version)
    )
    # A picture on the beat: a shot that looked changed would be left as it is.
    conn.execute("INSERT INTO media (file_path, data) VALUES ('/x/a.png', '{}')")
    conn.execute(
        "INSERT INTO beat_images (beat_id, file_path, seed) VALUES (?, '/x/a.png', 1)",
        (beat,),
    )
    conn.commit()
    conn.close()
    result = db.restore_plan_version(version)
    assert (result["restored"], result["kept"]) == ([panel], [])
