"""Multiple libraries: the registry, the first start's migration, config
layering, removal that keeps media, and the switch API (synthetic data only)."""

import json
import os
from pathlib import Path

import pytest

from metascan.core import libraries as lib
from metascan.core.libraries import LibraryError, LibraryRegistry
from metascan.utils import app_paths


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return Path(os.environ["METASCAN_HOME"])


@pytest.fixture
def registry(home: Path) -> LibraryRegistry:
    return LibraryRegistry(home)


def _global_dir() -> Path:
    return app_paths.get_global_data_dir()


# ---- names ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["Photos", "Mé Libräry 2", "a" * lib.MAX_NAME_LENGTH, "  Padded  "]
)
def test_valid_names(name: str) -> None:
    assert lib.validate_name(name) == name.strip()


@pytest.mark.parametrize(
    "name",
    [
        "",
        "   ",
        "a/b",
        "a\\b",
        "x:y",
        "what?",
        "end.",
        "..",
        "CON",
        "com1.txt",
        3,
        "a" * (lib.MAX_NAME_LENGTH + 1),
        "tab\there",
    ],
)
def test_invalid_names(name: object) -> None:
    with pytest.raises(LibraryError) as err:
        lib.validate_name(name)
    assert err.value.code == "invalid_name"


# ---- config layering ---------------------------------------------------------------


def test_effective_config_layers_library_over_global() -> None:
    glob = {
        "library_root": "G:/global",
        "watch_directories": True,
        "directories": [{"filepath": "G:/global"}],
        "upscale": {"original_root": "G:/orig", "max_count": 4, "window": 2},
        "thumbnail_size": [256, 256],
    }
    library = {"upscale": {"max_count": 8}, "taste": {"auto_retrain": False}}
    merged = lib.effective_config(glob, library)
    # Library-scoped keys are never inherited from the global file.
    assert "library_root" not in merged
    assert "directories" not in merged
    assert "watch_directories" not in merged
    assert "original_root" not in merged["upscale"]
    # Overrides win key by key; the rest is inherited.
    assert merged["upscale"] == {"max_count": 8, "window": 2}
    assert merged["thumbnail_size"] == [256, 256]
    assert merged["taste"] == {"auto_retrain": False}
    assert glob["upscale"]["original_root"] == "G:/orig"  # inputs untouched


def test_effective_config_without_a_library_is_the_global_one() -> None:
    glob = {"library_root": "G:/x"}
    assert lib.effective_config(glob, None) == glob


def test_new_library_config_drops_what_is_the_library_own() -> None:
    glob = {
        "library_root": "G:/x",
        "directories": [],
        "comfy": {"output_root": "data/storyboards", "base_url": "http://h:1"},
        "upscale": {"staging_root": "G:/s", "scales": [2]},
        "models": {"huggingface_token": "t"},
    }
    config = lib.new_library_config(glob)
    assert "library_root" not in config and "directories" not in config
    assert config["comfy"] == {"base_url": "http://h:1"}
    assert config["upscale"] == {"scales": [2]}
    assert config["models"] == {"huggingface_token": "t"}


def test_load_and_save_follow_the_active_library(registry: LibraryRegistry) -> None:
    from backend.config import load_app_config, save_app_config

    app_paths.get_config_path().write_text(
        json.dumps({"library_root": "G:/old", "thumbnail_size": [128, 128]})
    )
    info = registry.create("Lib", {"library_root": "L:/mine"})
    app_paths.set_active_library_home(registry.home_of(info))
    config = load_app_config()
    assert config["library_root"] == "L:/mine"
    assert config["thumbnail_size"] == [128, 128]
    config["thumbnail_size"] = [64, 64]
    save_app_config(config)
    # The save is the library's override; the global file is untouched.
    saved = json.loads(registry.config_path_of(info).read_text())
    assert saved["thumbnail_size"] == [64, 64]
    assert json.loads(app_paths.get_config_path().read_text())["thumbnail_size"] == [
        128,
        128,
    ]


def test_data_dir_is_the_active_library(registry: LibraryRegistry) -> None:
    assert app_paths.get_data_dir() == _global_dir()  # no library yet
    info = registry.create("One", {})
    # Another process (no home set) reads the registry's active library.
    assert app_paths.get_data_dir() == registry.home_of(info)
    other = registry.create("Two", {})
    app_paths.set_active_library_home(registry.home_of(other))
    assert app_paths.get_data_dir() == registry.home_of(other)
    assert app_paths.get_global_data_dir() == _global_dir()


def test_comfy_output_defaults_into_the_library(registry: LibraryRegistry) -> None:
    from backend.config import get_comfy_config

    assert get_comfy_config({})["output_root"] == "data/storyboards"
    info = registry.create("Gen", {})
    app_paths.set_active_library_home(registry.home_of(info))
    assert get_comfy_config({})["output_root"] == str(
        registry.home_of(info) / "storyboards"
    )


# ---- the first start --------------------------------------------------------------


def _legacy_data(data: Path) -> None:
    (data / "metascan.db").write_bytes(b"db")
    (data / "metascan.db-wal").write_bytes(b"wal")
    (data / "metascan.db.pre-v6-20260101-000000.bak").write_bytes(b"bak")
    (data / "thumbnails").mkdir()
    (data / "thumbnails" / "t.jpg").write_bytes(b"t")
    (data / "similarity").mkdir()
    (data / "similarity" / "faiss_index.bin").write_bytes(b"f")
    (data / "taste" / "models").mkdir(parents=True)
    (data / "taste" / "models" / "taste_1.npz").write_bytes(b"m")
    (data / "taste" / "scorecard_briefs.txt").write_text("shipped")
    (data / "models" / "vlm" / "adapters" / "3").mkdir(parents=True)
    (data / "models" / "vlm" / "base.gguf").write_bytes(b"w")
    (data / "_original").mkdir()
    (data / "_original" / "o.png").write_bytes(b"o")
    (data / "upscale_candidates").mkdir()
    (data / "vocabulary").mkdir(exist_ok=True)
    (data / "vocabulary" / "nsfw.txt").write_text("x")


def test_first_start_moves_the_library_into_default(
    registry: LibraryRegistry,
) -> None:
    data = _global_dir()
    _legacy_data(data)
    app_paths.get_config_path().write_text(
        json.dumps({"library_root": "D:/media", "watch_directories": True})
    )
    info = registry.ensure(data, app_paths.get_config_path())
    assert info.name == lib.DEFAULT_LIBRARY_NAME
    lib_home = registry.home_of(info)
    assert lib_home == registry.libraries_dir / "Default"
    for rel in (
        "metascan.db",
        "metascan.db-wal",
        "metascan.db.pre-v6-20260101-000000.bak",
        "thumbnails/t.jpg",
        "similarity/faiss_index.bin",
        "taste/models/taste_1.npz",
        "models/vlm/adapters/3",
    ):
        assert (lib_home / rel).exists(), rel
        assert not (data / rel).exists(), rel
    # Global data and media stay.
    for rel in (
        "taste/scorecard_briefs.txt",
        "models/vlm/base.gguf",
        "vocabulary/nsfw.txt",
        "_original/o.png",
        "upscale_candidates",
    ):
        assert (data / rel).exists(), rel
    config = json.loads(registry.config_path_of(info).read_text())
    assert config["library_root"] == "D:/media"
    assert config["watch_directories"] is True
    assert config["upscale"]["original_root"] == str((data / "_original").resolve())
    assert config["upscale"]["staging_root"] == str(
        (data / "upscale_candidates").resolve()
    )
    assert os.path.isabs(config["comfy"]["output_root"])
    assert registry.active() == info
    # A second start changes nothing.
    assert registry.ensure(data, app_paths.get_config_path()) == info
    assert len(registry.list()) == 1


def test_an_interrupted_migration_finishes(registry: LibraryRegistry) -> None:
    data = _global_dir()
    _legacy_data(data)
    target = registry.libraries_dir / "Default"
    target.mkdir(parents=True)
    os.replace(data / "metascan.db", target / "metascan.db")  # moved before a kill
    info = registry.ensure(data, app_paths.get_config_path())
    home = registry.home_of(info)
    assert (home / "metascan.db").read_bytes() == b"db"
    assert (home / "thumbnails" / "t.jpg").exists()


def test_a_fresh_install_gets_an_empty_default(registry: LibraryRegistry) -> None:
    info = registry.ensure(_global_dir(), app_paths.get_config_path())
    assert registry.home_of(info).is_dir()
    assert registry.list() == [info]


# ---- create / rename / remove --------------------------------------------------------


def test_names_are_unique_ignoring_case(registry: LibraryRegistry) -> None:
    registry.create("Photos", {})
    with pytest.raises(LibraryError) as err:
        registry.create("photos", {})
    assert err.value.code == "name_taken"


def test_rename_moves_the_folder(registry: LibraryRegistry) -> None:
    info = registry.create("Old", {"a": 1})
    (registry.home_of(info) / "metascan.db").write_bytes(b"x")
    renamed = registry.rename(info.id, "New")
    assert renamed.id == info.id and renamed.name == "New"
    assert not (registry.libraries_dir / "Old").exists()
    assert (registry.libraries_dir / "New" / "metascan.db").exists()
    # Case only.
    again = registry.rename(info.id, "NEW")
    assert again.name == "NEW"
    assert (registry.libraries_dir / "NEW" / "metascan.db").exists()


def test_remove_keeps_media_and_refuses_the_active_and_last(
    registry: LibraryRegistry, tmp_path: Path
) -> None:
    first = registry.create("First", {})
    with pytest.raises(LibraryError) as err:
        registry.remove(first.id)
    assert err.value.code in ("library_active", "last_library")
    media_root = registry.libraries_dir / "Second" / "inside"
    second = registry.create("Second", {"library_root": str(media_root)})
    home = registry.home_of(second)
    (home / "metascan.db").write_bytes(b"db")
    (home / "thumbnails").mkdir()
    (home / "thumbnails" / "t.jpg").write_bytes(b"t")
    (home / "_original").mkdir()
    (home / "_original" / "o.png").write_bytes(b"o")
    (home / "storyboards").mkdir()  # empty: goes
    media_root.mkdir()
    (media_root / "photo.png").write_bytes(b"p")
    with pytest.raises(LibraryError) as err:
        registry.remove(first.id)
    assert err.value.code == "library_active"
    kept = registry.remove(second.id)
    assert sorted(Path(p).name for p in kept) == ["_original", "inside"]
    assert (home / "_original" / "o.png").exists()
    assert (media_root / "photo.png").exists()
    assert not (home / "metascan.db").exists()
    assert not (home / "thumbnails").exists()
    assert not (home / "storyboards").exists()
    assert [i.id for i in registry.list()] == [first.id]


def test_remove_without_media_deletes_the_folder(registry: LibraryRegistry) -> None:
    registry.create("Keep", {})
    gone = registry.create("Gone", {})
    (registry.home_of(gone) / "metascan.db").write_bytes(b"db")
    assert registry.remove(gone.id) == []
    assert not registry.home_of(gone).exists()


# ---- the API and the switch -------------------------------------------------------


def _client():  # type: ignore[no-untyped-def]
    from fastapi.testclient import TestClient

    from backend.main import create_app

    return TestClient(create_app())


def test_switching_libraries_reopens_everything(
    registry: LibraryRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend import dependencies

    with _client() as client:
        listing = client.get("/api/libraries").json()
        assert [row["name"] for row in listing["libraries"]] == ["Default"]
        default_id = listing["active_id"]
        default_db = dependencies.get_db().db_file
        assert Path(default_db).parent == registry.libraries_dir / "Default"

        created = client.post("/api/libraries", json={"name": "Second", "switch": True})
        assert created.status_code == 200, created.text
        second_id = created.json()["library"]["id"]
        assert client.get("/api/libraries").json()["active_id"] == second_id
        assert Path(dependencies.get_db().db_file).parent == (
            registry.libraries_dir / "Second"
        )
        assert app_paths.get_data_dir() == registry.libraries_dir / "Second"
        assert registry.active().id == second_id

        # Rename the open library: closed, renamed, opened again.
        renamed = client.patch(f"/api/libraries/{second_id}", json={"name": "Renamed"})
        assert renamed.status_code == 200, renamed.text
        assert Path(dependencies.get_db().db_file).parent == (
            registry.libraries_dir / "Renamed"
        )

        # The open library can't be removed; switch back first.
        refused = client.delete(f"/api/libraries/{second_id}")
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "library_active"
        assert client.post(f"/api/libraries/{default_id}/activate").status_code == 200
        assert Path(dependencies.get_db().db_file) == Path(default_db)

        # Busy work refuses a switch.
        from backend.services import library_host

        with monkeypatch.context() as patch:
            patch.setattr(library_host, "switch_blockers", lambda: ["scan"])
            busy = client.post(f"/api/libraries/{second_id}/activate")
        assert busy.status_code == 409
        assert busy.json()["detail"]["reasons"] == ["scan"]

        removed = client.delete(f"/api/libraries/{second_id}")
        assert removed.status_code == 200, removed.text
        assert removed.json()["status"] == "deleted"
        assert not (registry.libraries_dir / "Renamed").exists()

        bad = client.post("/api/libraries", json={"name": "a/b"})
        assert bad.status_code == 400
        assert bad.json()["detail"]["code"] == "invalid_name"
