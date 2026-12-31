"""Shots that continue from one another: order, waiting, stopping, the latent
hand-over, and the joined scene."""

import asyncio
import json
from pathlib import Path

import pytest

from metascan.core.clip_latents import clip_latents_dir
from metascan.core.comfy_bindings import (
    BindingError,
    GenerationParams,
    apply_overrides,
    resolve_bindings,
)
from metascan.core.storyboard_runner import StoryboardError
from tests.test_background_generation import until
from tests.test_storyboard_videogen import (  # noqa: F401
    FakeComfy,
    _bare_panel,
    _media,
    _preset,
    _storyboard,
    comfy,
    db,
    events,
    make_runner,
)

WORKFLOW = Path("data/workflows/minimax_ref2va_continue_api.json")


@pytest.fixture
def workflow():
    return json.loads(WORKFLOW.read_text(encoding="utf-8"))


def _continue_preset(db, workflow) -> int:  # noqa: F811
    bindings = resolve_bindings(workflow, "ref2v")
    return db.create_workflow_preset(
        "cont", "ref2v", json.dumps(workflow), bindings.to_json()
    )


def _scene(db, sb_id, modes, order=0):  # noqa: F811
    """One scene with a shot per join mode, prompts compiled for their join."""
    scene_id, ids = None, []
    for i, mode in enumerate(modes):
        scene_id, pid = _bare_panel(
            db, sb_id, scene_id=scene_id, scene_sort_order=order, panel_sort_order=i
        )
        held = 22 if mode == "continue" and i else 0
        drop = 17 if modes[i + 1 : i + 2] == ["continue"] else 0
        db.update_panel(pid, join_mode=mode, video_compiled_join=f"{held}:0:{drop}")
        ids.append(pid)
    return scene_id, ids


class Rig:
    def __init__(self, db, comfy, runner):  # noqa: F811
        self.db, self.comfy, self.runner = db, comfy, runner

    def finish(self, index, latent=True):
        """ComfyUI finished the submission at ``index``."""
        job_id = index + 1
        path = f"/clips/{job_id}.mp4"
        self.db.save_media(_media(path))
        self.db.update_generation_job(
            job_id, state="running", comfy_prompt_id=f"p{job_id}"
        )
        payload = {"job_id": job_id, "files": [path]}
        if latent:
            folder = clip_latents_dir()
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{job_id}.safetensors").write_bytes(b"x")
            payload["latent"] = str(folder / f"{job_id}.safetensors")
        self.runner.handle_job_event("job_outputs", payload)

    def end(self, index, state):
        self.db.update_generation_job(index + 1, state=state, error="boom")
        self.runner.handle_job_event(
            "job_update", {"job_id": index + 1, "state": state, "error": "boom"}
        )

    @property
    def panels(self):
        return [pid for _, _, pid, _ in self.comfy.submitted]


@pytest.fixture
async def rig(db, comfy, events, tmp_path):  # noqa: F811
    runner = make_runner(db, comfy, events, tmp_path)
    yield Rig(db, comfy, runner)
    await runner.aclose()


async def test_chain_waits_for_each_take(rig, db, workflow, events):  # noqa: F811
    sb = _storyboard(db, _continue_preset(db, workflow))
    _, (a, b, c) = _scene(db, sb, ["cut", "continue", "continue"])
    _, (d,) = _scene(db, sb, ["cut"], order=1)

    result = await rig.runner.generate_video(sb)
    # The other scene does not wait.
    assert rig.panels == [a, d]
    assert result["waiting"] == [b, c]
    assert rig.runner.chains_running()
    with pytest.raises(StoryboardError, match="already waiting"):
        await rig.runner.generate_video(sb, panel_ids=[b])

    first = rig.comfy.submitted[0][1]
    assert first.context_latent is None
    assert first.duration_s == 175 / 24  # 6 s + the 17 frames made again

    rig.finish(0)
    await until(lambda: len(rig.comfy.submitted) == 3)
    params = rig.comfy.submitted[2][1]
    take = db.list_panel_videos(a)[0]
    assert take["latent_path"] == "1.safetensors" and take["tail_frames"] == 17
    assert params.context_latent.endswith("1.safetensors")
    assert params.geiru_drop and params.first_frame is None
    assert params.meta["continued_from_video_id"] == take["id"]
    graph = rig.comfy.applied_graphs[2]
    assert graph["160"]["inputs"]["clip_index"] == 1
    assert graph["161"]["inputs"]["geiru_drop"] is True

    rig.finish(2)
    await until(lambda: len(rig.comfy.submitted) == 4)
    assert rig.panels == [a, d, b, c]
    made = db.list_panel_videos(b)[0]
    assert made["continued_from_video_id"] == take["id"] and made["geiru_drop"] == 1
    rig.finish(3)
    await until(lambda: not rig.runner.chains_running())
    progress = [d for _, ev, d in events if ev == "video_chain_progress"]
    assert progress[-1]["waiting"] == [] and progress[-1]["error"] is None


async def test_take_without_a_tail_is_continued_from_its_last_frames(
    rig, db, workflow  # noqa: F811
):
    """The first shot was rendered before the second was set to continue: its
    last frames are its last beat, so none of them may be dropped."""
    sb = _storyboard(db, _continue_preset(db, workflow))
    _, (a, b) = _scene(db, sb, ["cut", "cut"])
    await rig.runner.generate_video(sb, panel_ids=[a])
    rig.finish(0)
    await until(lambda: db.list_panel_videos(a))
    assert db.list_panel_videos(a)[0]["tail_frames"] == 0

    db.update_panel(a, video_compiled_join="0:0:17")
    db.update_panel(b, join_mode="continue", video_compiled_join="22:0:0")
    await rig.runner.generate_video(sb, panel_ids=[b])
    assert rig.comfy.submitted[1][1].context_latent.endswith("1.safetensors")
    assert rig.comfy.applied_graphs[1]["161"]["inputs"]["geiru_drop"] is False
    rig.finish(1)
    await until(lambda: db.list_panel_videos(b))
    # So the joined scene cuts nothing from the first take.
    assert db.list_panel_videos(b)[0]["geiru_drop"] == 0


async def test_chain_runs_on_into_the_next_scene(rig, db, workflow):  # noqa: F811
    sb = _storyboard(db, _continue_preset(db, workflow))
    _, (a,) = _scene(db, sb, ["cut"])
    _, (b,) = _scene(db, sb, ["continue"], order=1)
    db.update_panel(a, video_compiled_join="0:0:17")
    db.update_panel(b, video_compiled_join="22:0:0")
    result = await rig.runner.generate_video(sb)
    assert rig.panels == [a] and result["waiting"] == [b]
    rig.finish(0)
    await until(lambda: len(rig.comfy.submitted) == 2)
    assert rig.panels == [a, b]
    params = rig.comfy.submitted[1][1]
    assert params.meta["continued_from_video_id"] == db.list_panel_videos(a)[0]["id"]


async def test_failure_stops_only_its_chain(rig, db, workflow, events):  # noqa: F811
    sb = _storyboard(db, _continue_preset(db, workflow))
    _, (a, b) = _scene(db, sb, ["cut", "continue"])
    _, (c, d) = _scene(db, sb, ["cut", "continue"], order=1)
    await rig.runner.generate_video(sb)
    rig.end(0, "failed")
    rig.finish(1)
    await until(lambda: len(rig.comfy.submitted) == 3)
    assert rig.panels == [a, c, d]
    errors = [
        p["error"] for _, ev, p in events if ev == "video_chain_progress" and p["error"]
    ]
    assert len(errors) == 1 and "boom" in errors[0]


async def test_take_without_latent_stops_the_chain(
    rig, db, workflow, events  # noqa: F811
):
    sb = _storyboard(db, _continue_preset(db, workflow))
    _scene(db, sb, ["cut", "continue"])
    await rig.runner.generate_video(sb)
    rig.finish(0, latent=False)
    await until(lambda: not rig.runner.chains_running())
    assert len(rig.comfy.submitted) == 1
    assert "no saved latent" in events[-1][2]["error"]


async def test_cancel_stops_the_chain(rig, db, workflow):  # noqa: F811
    sb = _storyboard(db, _continue_preset(db, workflow))
    _scene(db, sb, ["cut", "continue"])
    await rig.runner.generate_video(sb)
    await rig.runner.cancel(sb)
    rig.finish(0)  # it was already saving
    await until(lambda: not rig.runner.chains_running())
    assert len(rig.comfy.submitted) == 1


async def test_continuing_from_an_existing_take(rig, db, workflow):  # noqa: F811
    sb = _storyboard(db, _continue_preset(db, workflow))
    _, (a, b) = _scene(db, sb, ["cut", "continue"])
    with pytest.raises(StoryboardError, match="no take to continue from"):
        await rig.runner.generate_video(sb, panel_ids=[b])
    db.save_media(_media("/clips/a.mp4"))
    db.create_panel_video(panel_id=a, file_path="/clips/a.mp4", seed=1, variant_index=0)
    with pytest.raises(StoryboardError, match="no saved latent"):
        await rig.runner.generate_video(sb, panel_ids=[b])
    clip_latents_dir().mkdir(parents=True, exist_ok=True)
    (clip_latents_dir() / "a.safetensors").write_bytes(b"x")
    db.save_media(_media("/clips/a2.mp4"))
    db.create_panel_video(
        panel_id=a,
        file_path="/clips/a2.mp4",
        seed=1,
        variant_index=1,
        latent_path="a.safetensors",
    )
    assert (await rig.runner.generate_video(sb, panel_ids=[b]))["waiting"] == []
    assert rig.panels == [b]


async def test_preset_without_the_nodes_is_refused(rig, db):  # noqa: F811
    sb = _storyboard(db, _preset(db))
    _scene(db, sb, ["cut", "continue"])
    with pytest.raises(StoryboardError, match="MS_CONTEXT_LATENT"):
        await rig.runner.generate_video(sb)
    assert rig.comfy.submitted == []


async def test_prompt_for_another_join_is_refused(rig, db, workflow):  # noqa: F811
    sb = _storyboard(db, _continue_preset(db, workflow))
    _, (a, b) = _scene(db, sb, ["cut", "cut"])
    db.update_panel(b, join_mode="continue")
    with pytest.raises(StoryboardError, match="compile it again"):
        await rig.runner.generate_video(sb)


async def test_new_take_replaces_an_old_pick_in_a_chain(
    rig, db, workflow  # noqa: F811
):
    sb = _storyboard(db, _continue_preset(db, workflow))
    _, (a, _b) = _scene(db, sb, ["cut", "continue"])
    db.save_media(_media("/clips/old.mp4"))
    old = db.create_panel_video(
        panel_id=a, file_path="/clips/old.mp4", seed=1, variant_index=0
    )
    db.update_panel(a, selected_video_id=old)
    await rig.runner.generate_video(sb)
    rig.finish(0)
    await until(lambda: len(rig.comfy.submitted) == 2)
    assert db.get_panel(a)["selected_video_id"] is None


def test_deleting_a_take_forgets_the_pick(db):  # noqa: F811
    sb = _storyboard(db, None)
    _, pid = _bare_panel(db, sb)
    db.save_media(_media("/clips/a.mp4"))
    vid = db.create_panel_video(
        panel_id=pid,
        file_path="/clips/a.mp4",
        seed=1,
        variant_index=0,
        latent_path="a.safetensors",
    )
    db.update_panel(pid, selected_video_id=vid)
    assert db.clip_latent_names() == {"a.safetensors"}
    db.delete_panel_video(vid)
    assert db.get_panel(pid)["selected_video_id"] is None
    assert db.clip_latent_names() == set()


# -- the workflow -----------------------------------------------------------


def _params(**kw):
    return GenerationParams(positive="x", seed=1, width=0, height=0, batch_size=1, **kw)


def test_plain_clip_loads_no_latent_and_no_baked_reference(workflow):
    bindings = resolve_bindings(workflow, "ref2v")
    assert bindings.can_continue
    graph = apply_overrides(workflow, bindings, _params(ref_images=["face.png"]))
    assert graph["160"]["inputs"]["clip_index"] == 0
    assert graph["160"]["inputs"]["latent_path"] == ""
    assert graph["161"]["inputs"]["geiru_drop"] is False
    h3_inputs = graph["136"]["inputs"]
    refs = [k for k in h3_inputs if k.startswith(("ref_images.", "ref_audios."))]
    assert refs == ["ref_images.ref_image_0"]
    assert not {"139", "141", "152", "153"} & set(graph)
    # Every link still leads somewhere.
    for node in graph.values():
        for value in node["inputs"].values():
            if isinstance(value, list):
                assert value[0] in graph


def test_latent_without_the_nodes_is_an_error(workflow):
    del workflow["162"]
    with pytest.raises(BindingError, match="MS_SAVE_LATENT"):
        apply_overrides(
            workflow, resolve_bindings(workflow, "ref2v"), _params(context_latent="a")
        )


def test_params_round_trip():
    params = _params(context_latent="a", geiru_drop=True, meta={"x": 1})
    assert GenerationParams.from_json(params.to_json()) == params


# -- joined scene -----------------------------------------------------------


async def test_join_scene_files_the_video(rig, db, tmp_path, monkeypatch):  # noqa: F811
    sb = _storyboard(db, None)
    scene_id, (a, b) = _scene(db, sb, ["cut", "continue"])
    with pytest.raises(StoryboardError, match="no shot"):
        await rig.runner.exporter.join_scene(sb, scene_id)
    ids = []
    for pid, name in ((a, "a.mp4"), (b, "b.mp4")):
        path = tmp_path / name
        path.write_bytes(b"x")
        db.save_media(_media(str(path)))
        extra = {"continued_from_video_id": ids[0], "geiru_drop": True} if ids else {}
        ids.append(
            db.create_panel_video(
                panel_id=pid, file_path=str(path), seed=1, variant_index=0, **extra
            )
        )
    got = []

    def fake_join(clips, out_path, *_):
        got.extend(clips)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"joined")
        return 4.0

    class Scanner:
        def ingest_file(self, path):
            db.save_media(_media(str(path)))

    monkeypatch.setattr("metascan.core.storyboard_export.join_clips", fake_join)
    rig.comfy.scanner = Scanner()
    result = await rig.runner.exporter.join_scene(sb, scene_id)
    assert [(c.path.name, c.drop_end, c.continues) for c in got] == [
        ("a.mp4", 17, False),
        ("b.mp4", 0, True),
    ]
    assert result["clips"] == 2 and result["warnings"] == []
    folder = db.get_folder(db.get_storyboard(sb)["folder_id"])
    assert result["file_path"] in folder["items"]
    await asyncio.sleep(0)
