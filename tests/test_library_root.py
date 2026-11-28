"""The single library root and the T2I / I2V output roots written relative
to it: config reading, path resolution, the config save's checks, the
picker's scoped browse and the output previews."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.config import get_directories, get_library_root, get_t2i_config
from metascan.core import library_paths as lp
from metascan.core.i2v_runner import i2v_output_root
from metascan.core.t2i_runner import t2i_output_root

# ---- library_paths -------------------------------------------------------


@pytest.mark.parametrize(
    "text", ["/abs", "\\abs", "C:/x", "c:\\x", "\\\\server\\share", "D:"]
)
def test_absolute_spellings_are_refused(text):
    assert lp.is_absolute_text(text)
    assert lp.relative_path_error(text) is not None


@pytest.mark.parametrize("text", ["..", "a/../..", "a\\..\\b", ".", "./"])
def test_leaving_or_naming_the_root_is_refused(text):
    assert lp.relative_path_error(text) is not None


@pytest.mark.parametrize("text", ["", "  ", "t2i", "gen/t2i", "gen\\i2v\\", "./a"])
def test_relative_folders_and_blank_are_fine(text):
    assert lp.relative_path_error(text) is None


def test_normalize_relative():
    assert lp.normalize_relative(" gen\\\\t2i/./out/ ") == "gen/t2i/out"


def test_a_relative_root_is_joined_to_the_library(tmp_path):
    got = lp.resolve_under_library("gen\\t2i", str(tmp_path))
    assert got == tmp_path / "gen" / "t2i"


def test_an_absolute_legacy_root_is_used_as_is(tmp_path):
    other = tmp_path / "elsewhere"
    assert lp.resolve_under_library(str(other), str(tmp_path / "lib")) == other


def test_blank_resolves_to_none(tmp_path):
    assert lp.resolve_under_library("  ", str(tmp_path)) is None


def test_relative_to_library(tmp_path):
    lib = tmp_path / "Lib"
    assert lp.relative_to_library(str(lib / "a" / "b"), str(lib)) == "a/b"
    assert lp.relative_to_library(str(lib), str(lib)) is None
    assert lp.relative_to_library(str(tmp_path / "Library"), str(lib)) is None
    assert lp.relative_to_library("a\\b", str(lib)) == "a/b"
    assert lp.relative_to_library("../x", str(lib)) is None
    assert lp.relative_to_library("", str(lib)) is None


def test_is_within_is_separator_aware(tmp_path):
    lib = tmp_path / "lib"
    assert lp.is_within(str(lib / "x"), str(lib))
    assert lp.is_within(str(lib), str(lib))
    assert not lp.is_within(str(tmp_path / "library"), str(lib))


# ---- backend.config ------------------------------------------------------


def test_library_root_wins_over_legacy_directories():
    cfg = {
        "library_root": " /lib ",
        "directories": [{"filepath": "/a"}, {"filepath": "/b"}],
    }
    assert get_library_root(cfg) == "/lib"
    dirs = get_directories(cfg)
    assert [(d.filepath, d.search_subfolders) for d in dirs] == [("/lib", True)]


def test_one_legacy_directory_is_the_root():
    cfg = {"directories": [{"filepath": "/a", "search_subfolders": False}]}
    assert get_library_root(cfg) == "/a"
    assert [d.filepath for d in get_directories(cfg)] == ["/a"]


def test_several_legacy_directories_keep_being_scanned_with_no_root():
    cfg = {"directories": [{"filepath": "/a"}, {"filepath": "/b"}, {}, "junk"]}
    assert get_library_root(cfg) is None
    assert [d.filepath for d in get_directories(cfg)] == ["/a", "/b"]


def test_no_library_at_all():
    assert get_library_root({}) is None
    assert get_directories({}) == []


def test_the_section_readers_keep_the_root_as_written():
    cfg = get_t2i_config({"library_root": "/lib", "t2i": {"output_root": "gen"}})
    assert cfg["output_root"] == "gen"
    assert "library_root" not in cfg  # read with get_library_root


# ---- resolvers -----------------------------------------------------------


def test_the_resolvers_read_relative_roots_under_the_library(tmp_path):
    lib = str(tmp_path)
    assert t2i_output_root("gen/t2i", "data/storyboards", lib) == (
        tmp_path / "gen" / "t2i"
    )
    assert i2v_output_root("gen/i2v", "data/storyboards", lib) == (
        tmp_path / "gen" / "i2v"
    )


def test_a_blank_root_keeps_the_comfy_default(tmp_path):
    assert t2i_output_root("", str(tmp_path), "/lib") == tmp_path / "t2i"
    assert i2v_output_root("", str(tmp_path), "/lib") == tmp_path / "i2v"


def test_the_scan_sees_the_resolved_roots(tmp_path):
    from backend.api import scan

    cfg = {
        "library_root": str(tmp_path),
        "comfy": {"output_root": str(tmp_path / "comfy")},
        "t2i": {"output_root": "gen/t2i"},
        "i2v": {"output_root": "gen/i2v"},
    }
    assert scan._generated_output_roots(cfg) == [
        str(tmp_path / "gen" / "t2i"),
        str(tmp_path / "gen" / "i2v"),
    ]


# ---- PUT /api/config -----------------------------------------------------


@pytest.fixture
def api(tmp_path, monkeypatch):
    from backend.api import config as config_api

    lib = tmp_path / "lib"
    (lib / "gen").mkdir(parents=True)
    stored: Dict[str, Any] = {
        "library_root": str(lib),
        "upscale": {"original_root": str(tmp_path / "keep")},
    }

    class Db:
        def list_upscale_records(self):
            return []

    monkeypatch.setattr(config_api, "load_app_config", lambda: dict(stored))
    monkeypatch.setattr(config_api, "save_app_config", stored.update)
    monkeypatch.setattr(config_api, "get_db", lambda: Db())
    app = FastAPI()
    app.include_router(config_api.router)
    client: Any = TestClient(app)
    client.lib = lib
    client.tmp = tmp_path
    client.stored = stored
    return client


def test_a_relative_output_root_saves(api):
    r = api.put("/api/config", json={"t2i": {"output_root": "gen"}})
    assert r.status_code == 200
    assert api.stored["t2i"]["output_root"] == "gen"


@pytest.mark.parametrize("bad", ["/abs/path", "C:/x", "../out", "."])
def test_an_output_root_outside_the_library_is_refused(api, bad):
    r = api.put("/api/config", json={"i2v": {"output_root": bad}})
    assert r.status_code == 400
    assert "i2v" not in api.stored


def test_an_unchanged_legacy_absolute_root_does_not_block_a_save(api):
    api.stored["i2v"] = {"output_root": "/old/abs", "window": 4}
    r = api.put("/api/config", json={"i2v": {"output_root": "/old/abs", "window": 2}})
    assert r.status_code == 200


def test_an_output_root_needs_a_library(api):
    api.stored.pop("library_root")
    r = api.put("/api/config", json={"t2i": {"output_root": "gen"}})
    assert r.status_code == 400
    assert "library folder" in r.json()["detail"]


def test_the_library_root_must_be_an_existing_absolute_folder(api):
    assert api.put("/api/config", json={"library_root": "rel"}).status_code == 400
    missing = str(api.tmp / "nope")
    assert api.put("/api/config", json={"library_root": missing}).status_code == 400
    other = api.tmp / "other"
    other.mkdir()
    assert api.put("/api/config", json={"library_root": str(other)}).status_code == 200
    assert api.stored["library_root"] == str(other)


def test_the_original_folder_may_not_sit_in_the_new_library(api):
    r = api.put("/api/config", json={"library_root": str(api.tmp)})
    assert r.status_code == 400


# ---- GET /api/config/browse?within= --------------------------------------


def test_browse_within_starts_at_the_library_and_stops_there(api):
    body = api.get("/api/config/browse", params={"within": str(api.lib)}).json()
    assert Path(body["path"]) == api.lib.resolve()
    assert body["parent"] is None
    assert body["relative"] == ""
    assert [d["name"] for d in body["dirs"]] == ["gen"]


def test_browse_within_reads_a_relative_path_below_the_library(api):
    body = api.get(
        "/api/config/browse", params={"within": str(api.lib), "path": "gen"}
    ).json()
    assert body["relative"] == "gen"
    assert Path(body["parent"]) == api.lib.resolve()


def test_browse_within_refuses_a_path_outside(api):
    for path in (str(api.tmp), "../"):
        r = api.get("/api/config/browse", params={"within": str(api.lib), "path": path})
        assert r.status_code == 400


# ---- output previews -----------------------------------------------------


@pytest.fixture
def previews(tmp_path, monkeypatch):
    from backend.api import i2v as i2v_api
    from backend.api import t2i as t2i_api

    (tmp_path / "gen").mkdir()
    cfg = {"library_root": str(tmp_path), "comfy": {"output_root": str(tmp_path)}}
    monkeypatch.setattr(i2v_api, "load_app_config", lambda: cfg)
    monkeypatch.setattr(t2i_api, "load_app_config", lambda: cfg)
    return tmp_path, i2v_api, t2i_api


def test_the_previews_resolve_under_the_library(previews):
    lib, i2v_api, t2i_api = previews
    for api in (i2v_api, t2i_api):
        res = api.output_preview(root="gen", prefix="/x_")
        assert res["error"] is None
        assert Path(res["path"]).parent == lib / "gen"


def test_the_previews_refuse_an_absolute_root(previews):
    lib, i2v_api, t2i_api = previews
    for api in (i2v_api, t2i_api):
        res = api.output_preview(root=str(lib / "gen"), prefix="/x_")
        assert res["path"] is None and "inside the library" in res["error"]
