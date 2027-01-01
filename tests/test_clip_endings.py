"""Continued shots: written as a continuation, and opening on what the take
before them really shows."""

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from metascan.cache.thumbnail import get_ffmpeg_path
from metascan.core import clip_endings as endings
from metascan.core import clip_joins as joins
from metascan.core import storyboard_plan as plan
from metascan.core import storyboard_runner as runner_mod
from metascan.core import storyboard_story as story
from metascan.core.storyboard_context import Told
from metascan.core.vlm_client import VlmError
from metascan.utils.clip_concat import save_last_moments
from tests.test_background_generation import until
from tests.test_storyboard_chains import (  # noqa: F401
    Rig,
    _continue_preset,
    comfy,
    db,
    events,
    make_runner,
    workflow,
)
from tests.test_storyboard_videogen import _storyboard

SEEN = "Maya stands at the left with the lamp in her right hand, still turning."


def _beat(action="walks", size="MS", **kw):
    base = {"action": action, "shot_size": size, "reveals": "r", "duration_s": 4.0}
    return {**base, **kw}


def _board(shots, *, drop=0, places=(None, None)):
    """Shots as (scene, panel fields); a tree as the database gives it."""
    scenes = [
        {"id": i, "name": f"S{i}", "location": place, "panels": []}
        for i, place in enumerate(places)
    ]
    for n, (scene, fields) in enumerate(shots, 1):
        scenes[scene]["panels"].append(
            {"id": n, "duration_s": 4.0, "videos": [], "join_mode": "cut", **fields}
        )
    return {"geiru_drop": drop, "scenes": scenes, "subjects": []}


def _take(**kw):
    return {"id": 5, "tail_frames": 0, **kw}


# -- the opening ----------------------------------------------------------------


def test_opening_is_planned_until_the_take_was_read():
    first = {"end_state": "Maya is halfway to the door", "beats": [_beat()]}
    second = {"join_mode": "continue", "beats": [_beat("opens the door")]}
    first["beats"][0].update(camera_motion="push_in", camera_speed="slow")
    tree = _board([(0, first), (0, second)])
    scene, (a, b) = tree["scenes"][0], tree["scenes"][0]["panels"]
    assert endings.opening_of(tree, scene, a) is None
    planned = endings.opening_of(tree, scene, b)
    assert not planned.seen
    assert planned.moment.startswith("Maya is halfway to the door. The camera still")
    before = plan.video_hash(tree, scene, b)
    cut_hash = plan.video_hash(tree, scene, a)

    take = _take()
    a["videos"] = [take]
    assert endings.needs_reading(tree, b, take)
    answer = {"moment": SEEN, "conflict": "The door is not in reach."}
    take["ending"] = endings.pack_reading(tree, b, take, answer)
    assert not endings.needs_reading(tree, b, take)
    assert endings.opening_of(tree, scene, b) == endings.Opening(
        SEEN, True, "The door is not in reach."
    )
    # The next prompt is compiled again, the filmed shot's is not.
    assert plan.video_hash(tree, scene, b) != before
    assert plan.video_hash(tree, scene, a) == cut_hash

    # Another first action: the picture is the same, the judgement is not.
    b["beats"][0]["action"] = "sits down"
    assert endings.needs_reading(tree, b, take)
    assert endings.opening_of(tree, scene, b) == endings.Opening(SEEN, True, None)
    # The next clip starts at another frame now: the reading is of no use.
    take["tail_frames"], tree["geiru_drop"] = 17, 1
    assert not endings.opening_of(tree, scene, b).seen


def test_a_missing_end_state_is_not_replaced_by_the_last_action():
    tree = _board([(0, {"beats": [_beat()]}), (0, {"join_mode": "continue"})])
    scene = tree["scenes"][0]
    assert endings.opening_of(tree, scene, scene["panels"][1]).moment == ""


def test_validate_ending_cleans_what_goes_into_a_prompt():
    out = endings.validate_ending(json.dumps({"moment": "<Maya> [stands]\n still"}))
    assert out == "Maya stands still."
    told = {
        "moment": "He sits. Between the pictures, Maya turns. In the final "
        "picture, she stops by the window frame, in the frame of the door.",
        "conflict": None,
    }
    assert endings.validate_ending(json.dumps(told)) == (
        "He sits. Maya turns. She stops by the window frame, in the frame of the door."
    )
    long = endings.validate_ending(
        json.dumps({"moment": "She turns. " * 200, "conflict": None})
    )
    assert len(long) <= endings.MAX_MOMENT_CHARS
    for raw in ("no", "[]", '{"moment": " ", "conflict": null}'):
        with pytest.raises(endings.EndingError):
            endings.validate_ending(raw)


def test_a_bridge_never_loses_the_text():
    panel = {"beats": [_beat("She reads the note"), _beat("She sighs")]}

    def bridge(**kw):
        return endings.validate_bridge(json.dumps(kw), panel)

    nothing = {"first_action": None, "conflict": None}
    assert bridge(missing_step="null", instead="she reads the note.") == nothing
    # A step the text tells itself is not told twice.
    assert bridge(missing_step="She reads the note.") == nothing
    out = bridge(missing_step="She picks up the note")
    assert out["first_action"] == "She picks up the note. She reads the note"
    assert bridge(instead="She reads on")["first_action"] == "She reads on"
    # What cannot be reached is not papered over.
    out = bridge(missing_step="She picks up the lamp", conflict="No lamp.")
    assert out == {"first_action": None, "conflict": "No lamp."}


@pytest.mark.skipif(not get_ffmpeg_path(), reason="needs ffmpeg")
def test_the_last_picture_is_the_last_frame_kept(tmp_path):
    from PIL import Image

    # Frame n is grey level 2n.
    clip = tmp_path / "c.mp4"
    subprocess.run(
        [get_ffmpeg_path(), "-v", "error", "-f", "lavfi", "-i"]
        + ["color=black:s=64x64:r=24:d=4,format=gray,geq=lum='2*N'"]
        + ["-c:v", "libx264", "-qp", "0", "-pix_fmt", "gray", str(clip)],
        check=True,
    )
    for drop, last in ((0, 95), (17, 78)):
        out = tmp_path / str(drop)
        out.mkdir()
        frames = save_last_moments(clip, out, drop, 5, 2.0)
        assert [round(s, 2) for _, s in frames] == [2.0, 1.5, 1.0, 0.5, 0.0]
        levels = [Image.open(p).convert("L").getpixel((32, 32)) for p, _ in frames]
        assert abs(levels[-1] - 2 * last) <= 2
        assert abs(levels[0] - 2 * (last - 48)) <= 2


# -- the beats stage --------------------------------------------------------------


def test_beats_prompt_and_rules_of_a_continued_shot():
    held = _beat("she reaches the door", "CU", angle="low", camera_motion="push_in")
    text = story.build_beats_user_prompt(
        Told(story="", people="", speech="", so_far="", next=""),
        {},
        {"name": "Hall"},
        {"action": "She opens it"},
        {"beats_min": 1, "beats_max": 2, "beat_asl_s": 4},
        None,
        None,
        continues={"action": "p", "moment": SEEN, "seen": True, "beat": held},
    )
    assert "CONTINUES the previous clip" in text and SEEN in text
    assert "as the finished clip shows it" in text and "push_in" in text
    assert "with is_cut false and shot_size CU, angle low" in text
    assert "opening shot" not in text

    def lint(beats, **kw):
        out = story.lint_beats(
            beats,
            is_turn_panel=True,
            is_scene_opener=True,
            prev_shot_sizes=["CU", "CU"],
            continues_from=held,
            **kw,
        )
        return [v for v in out if "reveals" not in v]

    good = [_beat("a", "CU", angle="low"), _beat("b", "MS")]
    assert lint(good) == []
    assert "beat 1 carries on" in lint([_beat("a", "WS"), _beat("b", "MS")])[0]
    fixed = story.hold_framing([_beat("a", "WS", is_cut=1), _beat("b")], held)
    assert (fixed[0]["shot_size"], fixed[0]["angle"]) == ("CU", "low")
    assert fixed[0]["is_cut"] == 0 and fixed[1]["shot_size"] == "MS"


def test_ticking_continue_marks_the_beats_but_a_render_does_not():
    first = {"beats": [_beat(size="CU")], "end_state": "e"}
    tree = _board([(0, first), (1, {"beats": [_beat()]})])
    scene = tree["scenes"][1]
    a, b = tree["scenes"][0]["panels"][0], scene["panels"][0]
    b["beats_input_hash"] = plan.beats_hash(tree, scene, b)
    assert not plan.beats_stale(tree, scene, b)
    b["join_mode"] = "continue"
    assert plan.beats_stale(tree, scene, b)
    b["beats_input_hash"] = plan.beats_hash(tree, scene, b)
    take = _take()
    a["videos"] = [take]
    take["ending"] = endings.pack_reading(tree, b, take, {"moment": SEEN})
    assert not plan.beats_stale(tree, scene, b)
    # In another place the shot cuts, so its beats owe the join nothing.
    b["beats_input_hash"] = None
    tree["scenes"][0]["location"], scene["location"] = "quay", "attic"
    elsewhere = plan.beats_hash(tree, scene, b)
    b["join_mode"] = "cut"
    assert plan.beats_hash(tree, scene, b) == elsewhere


def test_match_framing_follows_the_opening_beats_only():
    prev = [_beat(size="CU", angle="low", lens=None)]
    beats = [
        _beat(size="MS", lens="wide", is_cut=1),
        _beat(size="MS", lens="wide"),
        _beat(size="WS", lens="wide"),
        _beat(size="MS", lens="wide"),
    ]
    changes = joins.match_framing(prev, beats)
    assert changes[0] == {"shot_size": "CU", "angle": "low", "is_cut": 0}
    assert changes[1] == {"shot_size": "CU", "angle": "low"}
    assert changes[2:] == [{}, {}]
    after = [{**b, **c} for b, c in zip(beats, changes)]
    assert not joins.opens_on_new_framing(prev, after)


# -- before a render ----------------------------------------------------------------


class Vlm:
    model_id = "qwen3vl-4b"
    bridge = {"conflict": "No door.", "missing_step": None, "instead": None}

    def __init__(self):
        self.reads, self.error, self.order = [], None, []

    async def ensure_started(self, model_id):
        self.order.append("start")

    async def shutdown(self):
        self.order.append("stop")

    async def generate_text(self, **kw):
        if not kw.get("image_paths"):
            return json.dumps({"overall_soundscape": "Wind.", "non_diegetic_music": ""})
        if kw["system_prompt"] == endings.CLIP_BRIDGE_SYSTEM:
            assert SEEN in kw["user_prompt"]
            return json.dumps({"check": "", **self.bridge})
        self.reads.append(kw)
        self.order.append("read")
        if self.error:
            raise self.error
        return json.dumps({"moment": SEEN})


@pytest.fixture
async def rig(db, comfy, events, tmp_path, monkeypatch):  # noqa: F811
    runner = make_runner(db, comfy, events, tmp_path, unload_vlm=True)
    vlm = Vlm()
    runner.get_vlm = lambda: vlm
    monkeypatch.setattr(runner_mod, "_IDLE_POLL_S", 0.01)
    drops = []

    def frames(path, out_dir, drop, count, span):
        drops.append(drop)
        return [(out_dir / "01.png", 0.0)]

    async def free():
        vlm.order.append("free")

    monkeypatch.setattr(runner_mod, "save_last_moments", frames)
    comfy.free_memory = free
    out = Rig(db, comfy, runner)
    out.vlm, out.drops = vlm, drops
    yield out
    await runner.aclose()


async def _shots(rig, workflow, n=2):  # noqa: F811
    sb = _storyboard(rig.db, _continue_preset(rig.db, workflow))
    scene = rig.db.create_scene(sb, name="Hall", sort_order=0)
    ids = []
    for i in range(n):
        pid = rig.db.create_panel(scene, action=f"s{i}", duration_s=4.0, sort_order=i)
        rig.db.update_panel(
            pid, join_mode="continue" if i else "cut", end_state=f"planned {i}"
        )
        rig.db.create_beat(
            pid, action=f"b{i}", duration_s=4.0, sort_order=0, shot_size="MS"
        )
        ids.append(pid)
    await rig.runner.compile_video(sb)
    return sb, ids


async def test_the_next_clip_opens_on_what_the_take_shows(rig, workflow):  # noqa: F811
    sb, (a, b) = await _shots(rig, workflow)
    assert "Planned 0" in rig.db.get_panel(b)["video_prompt"]
    result = await rig.runner.generate_video(sb)
    assert result["waiting"] == [b]
    rig.vlm.order.clear()
    rig.finish(0)
    # The model is not loaded beside a render.
    await asyncio.sleep(0.1)
    assert rig.vlm.reads == []
    rig.db.update_generation_job(1, state="done")
    await until(lambda: len(rig.comfy.submitted) == 2)

    assert rig.vlm.order[:3] == ["free", "start", "read"]
    assert rig.vlm.order[-1] == "stop"
    assert rig.drops == [17]
    prompt = rig.comfy.submitted[1][1].positive
    assert SEEN in prompt and "Planned 0" not in prompt
    panel = rig.db.get_panel(b)
    assert panel["video_prompt"] == prompt
    assert any("No door." in w for w in panel["video_prompt_warnings"])
    rig.finish(1)
    await until(lambda: not rig.runner.chains_running())

    # Read once per take: rendering the shot again asks nothing.
    rig.db.update_generation_job(2, state="done")
    again = await rig.runner.generate_video(sb, panel_ids=[b])
    assert len(again["jobs"]) == 1 and len(rig.vlm.reads) == 1


async def test_the_first_beat_gets_the_step_the_take_left_out(
    rig, workflow  # noqa: F811
):
    """Planned: the note is in the hand. Filmed: the hand touches it."""
    sb, (a, b) = await _shots(rig, workflow)
    beat = rig.db.get_storyboard_tree(sb)["scenes"][0]["panels"][1]["beats"][0]["id"]
    rig.db.update_beat(beat, action="She reads the note in her hand")
    rig.vlm.bridge = {"missing_step": "She picks up the note", "conflict": None}
    await rig.runner.generate_video(sb, confirm=True)
    rig.finish(0)
    rig.db.update_generation_job(1, state="done")
    await until(lambda: len(rig.comfy.submitted) == 2)
    prompt = rig.comfy.submitted[1][1].positive
    assert "She picks up the note. She reads the note in her hand" in prompt
    assert rig.db.get_beat(beat)["action"] == "She reads the note in her hand"
    tree = plan.annotate_plan(joins.annotate_joins(rig.db.get_storyboard_tree(sb)))
    panel = tree["scenes"][0]["panels"][1]
    assert panel["join"]["first_action"].startswith("She picks up the note.")
    assert not panel["prompt_stale"]


async def test_re_beat_looks_at_the_take_first(rig, workflow):  # noqa: F811
    sb, (a, b) = await _shots(rig, workflow)
    await rig.runner.generate_video(sb, panel_ids=[a])
    rig.finish(0)
    await until(lambda: len(rig.db.list_panel_videos(a)) == 1)
    rig.db.update_storyboard(sb, outline=json.dumps({"logline": "l", "arc": []}))
    prompts = []
    look = rig.vlm.generate_text

    async def generate(**kw):
        if kw.get("image_paths"):
            return await look(**kw)
        prompts.append(kw["user_prompt"])
        beat = _beat("new", "MS", emotional_intent="", subjects=[])
        return json.dumps([beat])

    rig.vlm.generate_text = generate
    await rig.runner.compose_story(sb, stages=("beats",), panel_ids=[b], confirm=True)
    assert len(rig.vlm.reads) == 1 and SEEN in prompts[0]

    # Both written anew: the old take will be filmed again, so it says nothing.
    prompts.clear()
    await rig.runner.compose_story(
        sb, stages=("beats",), panel_ids=[a, b], confirm=True
    )
    assert len(rig.vlm.reads) == 1 and not any(SEEN in p for p in prompts)


async def test_a_rendered_take_is_read_outside_the_request(rig, workflow):  # noqa: F811
    sb, (a, b) = await _shots(rig, workflow)
    await rig.runner.generate_video(sb, panel_ids=[a])
    rig.finish(0)
    await until(lambda: len(rig.db.list_panel_videos(a)) == 1)
    rig.db.update_generation_job(1, state="done")
    take = rig.db.list_panel_videos(a)[0]["id"]
    rig.db.update_panel(a, selected_video_id=take)
    result = await rig.runner.generate_video(sb, panel_ids=[b])
    assert result == {"jobs": [], "skipped": [], "waiting": [b]}
    await until(lambda: len(rig.comfy.submitted) == 2)
    assert SEEN in rig.comfy.submitted[1][1].positive
    # The user's pick on a shot this run did not render stays.
    assert rig.db.get_panel(a)["selected_video_id"] == take


async def test_an_unreadable_ending_falls_back_to_the_plan(rig, workflow):  # noqa: F811
    sb, (a, b) = await _shots(rig, workflow)
    rig.vlm.error = VlmError("no eyes")
    await rig.runner.generate_video(sb)
    rig.finish(0)
    rig.db.update_generation_job(1, state="done")
    await until(lambda: len(rig.comfy.submitted) == 2)
    assert "Planned 0" in rig.comfy.submitted[1][1].positive
    assert any("no eyes" in w for w in rig.db.get_panel(b)["video_prompt_warnings"])


async def test_a_prompt_the_user_wrote_is_not_touched(rig, workflow):  # noqa: F811
    sb, (a, b) = await _shots(rig, workflow)
    rig.db.update_panel(b, video_prompt="mine", video_prompt_locked=1)
    await rig.runner.generate_video(sb, confirm=True)
    rig.finish(0)
    rig.db.update_generation_job(1, state="done")
    await until(lambda: len(rig.comfy.submitted) == 2)
    assert rig.comfy.submitted[1][1].positive == "mine" and rig.vlm.reads == []


async def test_stopping_while_waiting_to_look_renders_nothing(
    rig, workflow, events  # noqa: F811
):
    sb, (a, b) = await _shots(rig, workflow)
    await rig.runner.generate_video(sb)
    rig.finish(0)  # its job still counts as running, so the chain waits
    await until(lambda: len(rig.db.list_panel_videos(a)) == 1)
    await rig.runner.cancel(sb)
    await until(lambda: not rig.runner.chains_running())
    assert len(rig.comfy.submitted) == 1 and rig.vlm.reads == []
    assert [d for _, e, d in events if e == "video_chain_progress"][-1]["error"] is None


async def test_beats_of_a_scene_wait_for_the_scene_they_continue(
    db, comfy, events, tmp_path  # noqa: F811
):
    """A continued first shot is written from the beats before it, new ones
    included, though scenes are written side by side."""
    prompts = []

    class Writer(Vlm):
        async def generate_text(self, **kw):
            prompts.append(kw["user_prompt"])
            await asyncio.sleep(0.02)
            beat = _beat(f"new {len(prompts)}", "CU", emotional_intent="", subjects=[])
            return json.dumps([beat])

    runner = make_runner(db, comfy, events, tmp_path)
    vlm = Writer()
    runner.get_vlm = lambda: vlm
    sb = _storyboard(db, None)
    db.update_storyboard(sb, outline=json.dumps({"logline": "l", "arc": []}))
    ids = []
    for i in range(2):
        scene = db.create_scene(sb, name=f"S{i}", sort_order=i)
        ids.append(db.create_panel(scene, action=f"s{i}", duration_s=4.0, sort_order=0))
    db.update_panel(ids[1], join_mode="continue")
    await runner.compose_story(sb, stages=("beats",))
    written = [p for p in prompts if "CONTINUES the previous clip" in p]
    assert written and "Its framing: shot_size CU" in written[0]
    assert "Its last beat: new" in written[0]
    tree = db.get_storyboard_tree(sb)
    scene = tree["scenes"][1]
    assert not plan.beats_stale(tree, scene, scene["panels"][0])
    assert not joins.board_join(tree, scene, scene["panels"][0]).timing.opening
    await runner.aclose()


# -- beats written from the take --------------------------------------------------


@pytest.fixture
async def writer(rig):  # noqa: F811
    """The rig with a model that writes beats too: ``prompts`` is what it read."""
    rig.prompts, rig.beats_error, rig.on_write = [], None, None
    look = rig.vlm.generate_text

    async def generate(**kw):
        if kw.get("image_paths") or kw["system_prompt"] != story.STORY_BEATS_SYSTEM:
            return await look(**kw)
        rig.prompts.append(kw["user_prompt"])
        rig.vlm.order.append("write")
        if rig.on_write:
            rig.on_write()
        if rig.beats_error:
            raise rig.beats_error
        n = len(rig.prompts)
        return json.dumps([_beat(f"new {n}", "MS", emotional_intent="", subjects=[])])

    rig.vlm.generate_text = generate
    rig.vlm.bridge = {"conflict": None, "missing_step": None, "instead": None}
    return rig


async def _story(rig, workflow, n=2):  # noqa: F811
    sb, ids = await _shots(rig, workflow, n)
    rig.db.update_storyboard(sb, outline=json.dumps({"logline": "l", "arc": []}))
    return sb, ids


async def _filmed(rig, index):
    """The clip at ``index`` is done, and ComfyUI has nothing left to do."""
    rig.finish(index)
    rig.db.update_generation_job(index + 1, state="done")


def _shot(rig, sb, i):
    tree = plan.annotate_plan(joins.annotate_joins(rig.db.get_storyboard_tree(sb)))
    return tree["scenes"][0]["panels"][i]


def _actions(rig, pid):
    return [b["action"] for b in rig.db.list_beats(pid)]


async def test_a_render_writes_the_beats_from_the_take_first(
    writer, workflow  # noqa: F811
):
    rig = writer
    sb, (a, b, c) = await _story(rig, workflow, 3)
    assert [_shot(rig, sb, i)["join"]["rebeat"] for i in range(3)] == [
        None,
        "plan",
        "plan",
    ]
    await rig.runner.generate_video(sb)
    rig.vlm.order.clear()
    await _filmed(rig, 0)
    await until(lambda: len(rig.comfy.submitted) == 2)
    # One look, then the beats, then the submit without the model.
    assert rig.vlm.order.index("free") < rig.vlm.order.index("read")
    assert rig.vlm.order.index("read") < rig.vlm.order.index("write")
    assert rig.vlm.order[-1] == "stop"
    assert len(rig.vlm.reads) == 1 and SEEN in rig.prompts[0]
    assert _actions(rig, a) == ["b0"] and _actions(rig, b) == ["new 1"]
    prompt = rig.comfy.submitted[1][1].positive
    assert "New 1" in prompt and SEEN in prompt and "B1" not in prompt
    shot = _shot(rig, sb, 1)
    assert shot["join"]["rebeat"] is None
    assert not shot["beats_stale"] and not shot["prompt_stale"]
    assert "beats_take" not in shot

    await _filmed(rig, 1)
    await until(lambda: len(rig.comfy.submitted) == 3)
    assert _actions(rig, c) == ["new 2"]
    await _filmed(rig, 2)
    await until(lambda: not rig.runner.chains_running())
    assert rig.runner.active_runs() == []

    # The same take again: its beats fit it.
    assert len((await rig.runner.generate_video(sb, panel_ids=[b]))["jobs"]) == 1
    await _filmed(rig, 3)
    # Another take of the first shot: they do not.
    await rig.runner.generate_video(sb, panel_ids=[a])
    await _filmed(rig, 4)
    await until(lambda: len(rig.db.list_panel_videos(a)) == 2)
    assert _shot(rig, sb, 1)["join"]["rebeat"] == "take"
    result = await rig.runner.generate_video(sb, panel_ids=[b])
    assert result["waiting"] == [b]
    await until(lambda: len(rig.comfy.submitted) == 6)
    assert _actions(rig, b) == ["new 3"]

    # Undo brings the old beats back, and they are kept from then on.
    scene = rig.db.get_storyboard_tree(sb)["scenes"][0]
    rig.db.restore_plan_version(scene["plan_version"]["id"])
    assert _actions(rig, b) == ["new 1"]
    assert _shot(rig, sb, 1)["join"]["rebeat"] is None


@pytest.mark.parametrize(
    "keep",
    [
        lambda db, pid, beat: db.update_panel(pid, beats_source="user"),
        lambda db, pid, beat: db.update_panel(pid, beats_take=plan.KEEP_BEATS),
        lambda db, pid, beat: db.update_beat(beat, prompt_locked=1),
        lambda db, pid, beat: db.update_beat(
            beat, dialog=[{"text": "Hi.", "source": "user"}]
        ),
        lambda db, pid, beat: db.update_panel(
            pid, video_prompt="mine", video_prompt_locked=1
        ),
    ],
)
async def test_what_the_user_wrote_is_not_replaced(
    writer, workflow, keep  # noqa: F811
):
    rig = writer
    sb, (a, b) = await _story(rig, workflow)
    keep(rig.db, b, rig.db.list_beats(b)[0]["id"])
    assert _shot(rig, sb, 1)["join"]["rebeat"] is None
    await rig.runner.generate_video(sb, confirm=True)
    await _filmed(rig, 0)
    await until(lambda: len(rig.comfy.submitted) == 2)
    assert rig.prompts == [] and _actions(rig, b) == ["b1"]


async def test_beats_edited_while_the_model_writes_stay(writer, workflow):  # noqa: F811
    rig = writer
    sb, (a, b) = await _story(rig, workflow)
    beat = rig.db.list_beats(b)[0]["id"]

    def edit():
        rig.db.update_beat(beat, action="my own")
        rig.db.update_panel(b, beats_source="user")

    rig.on_write = edit
    await rig.runner.generate_video(sb)
    await _filmed(rig, 0)
    await until(lambda: len(rig.comfy.submitted) == 2)
    assert _actions(rig, b) == ["my own"]
    assert "My own" in rig.comfy.submitted[1][1].positive


async def test_without_a_reading_the_beats_are_not_replaced(
    writer, workflow  # noqa: F811
):
    rig = writer
    sb, (a, b) = await _story(rig, workflow)
    rig.vlm.error = VlmError("no eyes")
    await rig.runner.generate_video(sb)
    await _filmed(rig, 0)
    await until(lambda: len(rig.comfy.submitted) == 2)
    assert rig.prompts == [] and _actions(rig, b) == ["b1"]
    assert len(rig.vlm.reads) == 1
    warnings = rig.db.get_panel(b)["video_prompt_warnings"]
    assert sum("no eyes" in w for w in warnings) == 1


async def test_a_failed_rewrite_renders_the_old_beats(writer, workflow):  # noqa: F811
    rig = writer
    sb, (a, b) = await _story(rig, workflow)
    rig.beats_error = VlmError("no words")
    await rig.runner.generate_video(sb)
    await _filmed(rig, 0)
    await until(lambda: len(rig.comfy.submitted) == 2)
    prompt = rig.comfy.submitted[1][1].positive
    assert "B1" in prompt and SEEN in prompt
    assert any("no words" in w for w in rig.db.get_panel(b)["video_prompt_warnings"])


async def test_beats_without_their_lines_are_written_again(
    writer, workflow, events, monkeypatch  # noqa: F811
):
    rig = writer
    sb, (a, b) = await _story(rig, workflow)

    async def broken(*args, **kw):
        raise VlmError("lost for words")

    monkeypatch.setattr(rig.runner, "_dialogue_stage", broken)
    await rig.runner.generate_video(sb)
    await _filmed(rig, 0)
    await until(lambda: not rig.runner.chains_running())
    assert len(rig.comfy.submitted) == 1
    last = [d for _, e, d in events if e == "video_chain_progress"][-1]
    assert "lost for words" in last["error"]
    assert _shot(rig, sb, 1)["join"]["rebeat"] == "take"


async def test_stopping_while_the_beats_are_written(writer, workflow):  # noqa: F811
    rig = writer
    sb, (a, b) = await _story(rig, workflow)
    stops = []
    rig.on_write = lambda: stops.append(asyncio.ensure_future(rig.runner.cancel(sb)))
    await rig.runner.generate_video(sb)
    await _filmed(rig, 0)
    await until(lambda: stops and not rig.runner.chains_running())
    assert len(rig.comfy.submitted) == 1 and rig.runner.active_runs() == []


async def test_re_beat_without_a_take_still_owes_the_look(
    writer, workflow  # noqa: F811
):
    """Written from the plan, the beats are written again once there is a take;
    written from the take, they are not."""
    rig = writer
    sb, (a, b) = await _story(rig, workflow)
    await rig.runner.compose_story(sb, stages=("beats",), panel_ids=[b])
    assert _shot(rig, sb, 1)["join"]["rebeat"] == "plan"
    await rig.runner.generate_video(sb, panel_ids=[a])
    await _filmed(rig, 0)
    await until(lambda: len(rig.db.list_panel_videos(a)) == 1)
    assert _shot(rig, sb, 1)["join"]["rebeat"] == "take"
    await rig.runner.compose_story(sb, stages=("beats",), panel_ids=[b])
    assert _shot(rig, sb, 1)["join"]["rebeat"] is None
    assert len(rig.vlm.reads) == 1 and SEEN in rig.prompts[-1]


def test_no_rewrite_where_the_clip_cuts_or_nothing_was_composed():
    first = {"beats": [_beat()], "videos": [_take()]}
    second = {"join_mode": "continue", "beats": [_beat()], "beats_take": 4}

    def due(tree):
        scene = tree["scenes"][-1]
        return plan.rebeat_due(tree, scene, scene["panels"][-1])

    composed = {"outline": "{}"}
    assert due({**_board([(0, first), (1, second)]), **composed})
    assert not due(
        {**_board([(0, first), (1, {**second, "beats_take": 5})]), **composed}
    )
    assert not due(
        {**_board([(0, first), (1, {**second, "join_mode": "cut"})]), **composed}
    )
    assert not due({**_board([(0, first), (1, second)], places=("A", "B")), **composed})
    assert not due(_board([(0, first), (1, second)]))
    from_template = {**_board([(0, first), (1, second)]), **composed}
    from_template["scenes"][1]["template_id"] = "t"
    assert not due(from_template)


class _ComfyHttp:
    """ComfyUI's /free, /system_stats and /queue; ``used`` is what each
    /system_stats reading shows in use, in GB (the last one repeats)."""

    def __init__(self, used, running=()):
        self.used, self.running, self.posts, self.reads = list(used), running, [], 0

    async def post(self, url, json=None):
        self.posts.append(url)
        return self._reply({})

    async def get(self, url, timeout=None):
        if url.endswith("/queue"):
            return self._reply(
                {"queue_running": list(self.running), "queue_pending": []}
            )
        self.reads += 1
        used = self.used.pop(0) if len(self.used) > 1 else self.used[0]
        gb = 1024**3
        # Models held outside torch: its own figures stay near zero.
        device = {"vram_total": 32 * gb, "vram_free": int((32 - used) * gb)}
        return self._reply(
            {"devices": [{**device, "torch_vram_total": 0, "torch_vram_free": 0}]}
        )

    @staticmethod
    def _reply(data):
        from types import SimpleNamespace

        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: data)


def _comfy_with(http, active=False):
    from metascan.core.comfy_client import ComfyClient

    client = ComfyClient.__new__(ComfyClient)
    client.base_url, client._http = "http://x", http
    client.has_active_jobs = lambda: active
    return client


async def test_free_memory_sees_models_held_outside_torch():
    http = _ComfyHttp([9, 9, 1])
    await _comfy_with(http).free_memory()
    assert http.reads == 3


async def test_free_memory_stops_waiting_for_another_programs_memory(monkeypatch):
    monkeypatch.setattr("metascan.core.comfy_client._FREE_SETTLE_S", 0.1)
    http = _ComfyHttp([12])
    await _comfy_with(http).free_memory()
    assert http.reads == 2


async def test_comfyui_is_only_asked_to_unload_while_idle():
    idle, busy, ours = _ComfyHttp([1]), _ComfyHttp([1], [["job"]]), _ComfyHttp([1])
    assert await _comfy_with(idle).free_memory_if_idle() is True
    assert await _comfy_with(busy).free_memory_if_idle() is False
    assert await _comfy_with(ours, active=True).free_memory_if_idle() is False
    assert (idle.posts, busy.posts, ours.posts) == (["http://x/free"], [], [])


async def test_free_memory_waits_until_comfyui_let_go():
    from metascan.core.comfy_client import ComfyClient

    held = [9, 0]

    class Reply:
        def __init__(self, data=None):
            self.data = data

        def raise_for_status(self):
            pass

        def json(self):
            return self.data

    class Http:
        posts = []

        async def post(self, url, json=None):
            self.posts.append((url, json))
            return Reply()

        async def get(self, url):
            used = held.pop(0) * 1024**3
            return Reply({"devices": [{"torch_vram_total": used}]})

    client = ComfyClient.__new__(ComfyClient)
    client.base_url, client._http = "http://x", Http()
    await client.free_memory()
    assert held == []
    assert Http.posts == [
        ("http://x/free", {"unload_models": True, "free_memory": True})
    ]
