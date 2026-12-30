"""Rewriting a storyboard forward from an edited step: what counts as out of
date, what a rewrite may touch, undo, and edits made while it runs."""

import asyncio
import json
import re

import pytest

from metascan.core import h3_compiler as h3
from metascan.core import storyboard_film as film
from metascan.core import storyboard_plan as plan
from metascan.core import storyboard_story as story
from metascan.core.storyboard_runner import (
    ConfirmRequiredError,
    StoryboardError,
    StoryboardRunner,
)
from tests.test_background_generation import until
from tests.test_storyboard_compose import BEATS, OUTLINE
from tests.test_storyboard_videogen import (  # noqa: F401
    FakeComfy,
    _media,
    _preset,
    db,
)

SOUND = {"overall_soundscape": "Rain on tin.", "non_diegetic_music": "Low cello."}


class Vlm:
    """Rewrites every open shot unless told to keep it; counts by stage."""

    model_id = "qwen3vl-30b-a3b"

    def __init__(self):
        self.stages = []
        self.replans = []  # user prompts
        self.keep = set()
        self.brief = "A new brief."
        self.during = None  # called inside a replan call
        self.during_beats = None
        self.fail = False

    async def ensure_started(self, model_id):
        pass

    async def shutdown(self):
        pass

    async def generate_text(self, *, user_prompt, grammar=None, **kw):
        if grammar.startswith('root ::= "{" ws') and "shot" in grammar.split("\n")[1]:
            self.stages.append("replan")
            self.replans.append(user_prompt)
            if self.fail:
                raise RuntimeError("model died")
            if self.during:
                self.during()
            numbers = [int(n) for n in re.findall(r"^shot(\d+) ::=", grammar, re.M)]
            data = {
                "shots": [
                    (
                        {"shot": n, "keep": True}
                        if n in self.keep
                        else {
                            "shot": n,
                            "action": f"New action {n}",
                            "subtext": f"New subtext {n}",
                            "end_state": f"New end {n}",
                            "is_turn": False,
                        }
                    )
                    for n in numbers
                ]
            }
            if '\\"brief\\"' in grammar:
                data["brief"] = self.brief
            return json.dumps(data)
        if grammar == story.BEATS_GRAMMAR:
            self.stages.append("beats")
            if self.during_beats:
                self.during_beats()
            return json.dumps(BEATS)
        if grammar == h3.SOUND_GRAMMAR:
            self.stages.append("sound")
            return json.dumps(SOUND)
        self.stages.append("dialogue")
        return "[]"


class Board:
    """A board of invented scenes, composed and compiled."""

    def __init__(self, db, runner, vlm):  # noqa: F811
        self.db, self.runner, self.vlm = db, runner, vlm
        self.id = db.create_storyboard(
            name="B", target_model="sd", architecture="sdxl", base_seed=1
        )
        db.update_storyboard(
            self.id,
            video_target="minimax",
            source_text="Maya takes the lamp.",
            outline=json.dumps(OUTLINE),
        )
        self.maya = db.create_subject(
            self.id, name="Maya", description="a tall woman", voice="low"
        )

    def scene(self, shots=3, **fields):
        order = len(self.tree()["scenes"])
        sid = self.db.create_scene(
            self.id, name=f"S{order}", sort_order=order, setting="a pier"
        )
        self.db.update_scene(sid, brief="Maya leaves.", **fields)
        ids = []
        for i in range(shots):
            pid = self.db.create_panel(sid, action=f"Maya step {i}", sort_order=i)
            self.db.update_panel(pid, subtext=f"sub {i}", end_state=f"end {i}")
            self.db.replace_panel_beats(
                pid,
                [
                    {
                        "duration_s": 6.0,
                        "action": f"beat {i}",
                        "is_cut": 0,
                        "shot_size": "MS",
                        "camera_motion": "static",
                        "subject_ids": [self.maya],
                        "sound": "waves",
                        "dialog": [],
                    }
                ],
            )
            ids.append(pid)
        return sid, ids

    def tree(self):
        return self.db.get_storyboard_tree(self.id)

    def shown(self):
        return {
            p["id"]: p
            for s in plan.annotate_plan(film.annotate_film(self.tree()))["scenes"]
            for p in s["panels"]
        }

    def fingerprint(self):
        self.db.set_fingerprints(plan.missing_fingerprints(self.tree()))

    async def compile(self):
        await self.runner.compile_video(self.id)
        self.fingerprint()
        self.vlm.stages.clear()

    def edit(self, pid, note=True, **fields):
        """What PATCH /panels/{id} does with a plan step."""
        self.fingerprint()
        row = self.db.get_panel(pid)
        before, after = plan.plan_of(row), plan.plan_of({**row, **fields})
        self.db.update_panel(
            pid,
            **fields,
            **plan.edit_marks(row, before, after),
            plan_source="user",
            plan_locked=1,
        )
        if note:
            self.runner.note_edit(self.id, panel_id=pid)

    def take(self, pid, **fields):
        path = f"/clips/{pid}-{self.db.count_panel_videos(pid)}.mp4"
        self.db.save_media(_media(path))
        tree = self.tree()
        scene, panel = next(
            (s, p) for s in tree["scenes"] for p in s["panels"] if p["id"] == pid
        )
        return self.db.create_panel_video(
            pid,
            made_from=film.made_from(
                tree, scene, panel, fields.get("continued_from_video_id")
            ),
            file_path=path,
            seed=1,
            variant_index=0,
            prompt_used=self.db.get_panel(pid)["video_prompt"],
            preset_id=None,
            comfy_prompt_id="x",
            **fields,
        )

    async def settled(self):
        await until(
            lambda: not self.runner.rewriter._tasks and not self.runner.active_runs()
        )

    def actions(self, ids):
        return [self.db.get_panel(p)["action"] for p in ids]


@pytest.fixture
async def board(db, tmp_path):  # noqa: F811
    vlm = Vlm()
    runner = StoryboardRunner(
        db=db, comfy=FakeComfy(db), get_vlm=lambda: vlm, output_root=tmp_path
    )
    runner.rewriter.settle_s = 0.02
    b = Board(db, runner, vlm)
    b.events = []
    runner.on_event(lambda ch, ev, data: b.events.append((ev, data)))
    yield b
    await runner.aclose()


# -- What is out of date ------------------------------------------------------


@pytest.mark.parametrize(
    "field,value,beats,prompt",
    [
        ("action", "Maya sits", True, True),
        ("subtext", "other", True, False),
        ("end_state", "other", True, False),
        ("is_turn", 1, True, False),
        ("video_loras", [{"name": "x", "strength": 1.0}], False, False),
    ],
)
async def test_each_shot_field_marks_what_reads_it(board, field, value, beats, prompt):
    _, (a, b, c) = board.scene()
    await board.compile()
    assert not any(
        p["beats_stale"] or p["prompt_stale"] for p in board.shown().values()
    )
    board.db.update_panel(b, **{field: value})
    now = board.shown()
    assert (now[b]["beats_stale"], now[b]["prompt_stale"]) == (beats, prompt)
    # The next shot starts where this one ends.
    assert now[c]["beats_stale"] == (field in ("action", "end_state"))
    assert not now[a]["beats_stale"]
    assert not now[a]["prompt_stale"] and not now[c]["prompt_stale"]


@pytest.mark.parametrize(
    "field,value,beats,prompt",
    [
        ("brief", "other", True, False),
        ("mood", "bright", True, True),
        ("lighting", "noon", True, True),
        ("music", "drums", False, True),
        ("notes", "n", False, False),
    ],
)
async def test_each_scene_field_marks_what_reads_it(board, field, value, beats, prompt):
    sid, _ = board.scene(2)
    _, (other,) = board.scene(1)
    await board.compile()
    board.db.update_scene(sid, **{field: value})
    now = board.shown()
    assert not now.pop(other)["prompt_stale"]
    for panel in now.values():
        assert (panel["beats_stale"], panel["prompt_stale"]) == (beats, prompt)


async def test_beat_cast_and_board_edits_mark_the_prompt_only(board):
    _, (a, b) = board.scene(2)
    _, (c,) = board.scene(1)
    beat = board.tree()["scenes"][1]["panels"][0]["beats"][0]
    board.db.update_beat(beat["id"], subject_ids=[])
    await board.compile()

    beat = board.tree()["scenes"][0]["panels"][0]["beats"][0]
    board.db.update_beat(beat["id"], sound="gulls")
    now = board.shown()
    assert [now[p]["prompt_stale"] for p in (a, b, c)] == [True, False, False]
    # The roster marks only the shots it is in.
    board.db.update_subject(board.maya, description="a short woman")
    now = board.shown()
    assert [now[p]["prompt_stale"] for p in (a, b, c)] == [True, True, False]
    board.db.update_storyboard(board.id, style_block="grainy")
    now = board.shown()
    assert all(p["prompt_stale"] and not p["beats_stale"] for p in now.values())


async def test_no_fingerprint_is_unknown_not_stale(board):
    _, ids = board.scene()
    await board.compile()
    with board.db.lock, board.db._get_connection() as conn:
        conn.execute(
            "UPDATE panels SET beats_input_hash = NULL, video_input_hash = NULL"
        )
        conn.commit()
    board.db.update_panel(ids[0], action="Changed before the upgrade")
    assert not any(
        p["beats_stale"] or p["prompt_stale"] for p in board.shown().values()
    )
    # The first edit afterwards fixes the baseline just before it.
    board.edit(ids[0], note=False, action="Changed after it")
    now = board.shown()
    assert now[ids[0]]["beats_stale"] and now[ids[0]]["prompt_stale"]
    assert not now[ids[2]]["beats_stale"]


async def test_a_take_is_stale_after_a_new_prompt_or_source_take(board):
    _, (a, b) = board.scene(2)
    board.db.update_panel(b, join_mode="continue")
    await board.compile()
    first = board.take(a)
    board.take(b, continued_from_video_id=first)
    assert not board.shown()[b]["videos"][0]["stale"]
    board.take(a)  # the newer take is the chosen one
    assert board.shown()[b]["videos"][0]["stale"]
    board.db.update_panel(a, selected_video_id=first)
    assert not board.shown()[b]["videos"][0]["stale"]
    board.db.update_panel(b, video_prompt="another", video_prompt_locked=1)
    assert board.shown()[b]["videos"][0]["stale"]


async def test_an_edit_taken_back_leaves_nothing_to_follow(board):
    _, (a, _b) = board.scene(2)
    board.edit(a, note=False, action="Maya runs")
    assert board.shown()[a]["rewrite_due"]
    board.edit(a, note=False, action="Maya step 0")
    assert not board.shown()[a]["rewrite_due"]


# -- The rewrite ----------------------------------------------------------------


async def test_an_edit_rewrites_the_shots_after_it(board):
    sid, (a, b, c, d) = board.scene(4)
    _, (other,) = board.scene(1)
    await board.compile()
    board.vlm.keep = {4}
    board.edit(b, action="Maya drops the lamp")
    await board.settled()

    assert board.actions([a, b, c, d, other]) == [
        "Maya step 0",
        "Maya drops the lamp",
        "New action 3",
        "Maya step 3",
        "Maya step 0",
    ]
    # One call for the plan; beats for the edited and the changed shot only.
    assert board.vlm.stages.count("replan") == 1
    assert board.vlm.stages.count("beats") == 2
    prompt = board.vlm.replans[0]
    assert "Action, before: Maya step 1" in prompt
    assert "Shot 2 [FIXED]" in prompt and "Shot 3 [OPEN]" in prompt
    now = board.shown()
    assert not any(
        p["beats_stale"] or p["prompt_stale"] or p["rewrite_due"] for p in now.values()
    )
    assert "drops the lamp" in now[b]["video_prompt"]
    assert "New action 3" in now[c]["video_prompt"]
    assert [p["id"] for p in board.tree()["scenes"][0]["panels"]] == [a, b, c, d]
    done = [data for ev, data in board.events if ev == "rewrite_complete"]
    assert done[0]["shots"] == 1 and done[0]["ends_differently"] is None


async def test_edits_close_together_make_one_rewrite(board):
    _, (a, b, _c) = board.scene()
    board.edit(a, action="Maya one")
    await asyncio.sleep(0)
    board.edit(b, action="Maya two")
    await board.settled()
    assert board.vlm.stages.count("replan") == 1
    assert board.actions([a, b]) == ["Maya one", "Maya two"]


async def test_the_last_shot_changing_offers_the_next_scenes(board):
    sid, (_a, b) = board.scene(2)
    later, (c,) = board.scene(1)
    board.edit(b, end_state="Maya is in the water")
    await board.settled()
    done = [data for ev, data in board.events if ev == "rewrite_complete"]
    assert done[0]["ends_differently"] == sid
    assert "replan" not in board.vlm.stages  # nothing after it to plan
    assert board.actions([c]) == ["Maya step 0"]  # never by itself

    units = await board.runner.rewriter.plan_request(
        board.id, scene_id=sid, scenes_after=True
    )
    await board.runner.rewriter.rewrite(board.id, units, scenes_after=True)
    assert board.actions([c]) == ["New action 1"]
    assert board.db.get_scene(later)["brief"] == "A new brief."


async def test_a_scene_edit_rewrites_its_open_shots(board):
    sid, (a, b) = board.scene(2)
    board.fingerprint()
    board.db.update_panel(a, plan_locked=1)
    scene = board.db.get_scene(sid)
    before = plan.scene_plan_of(scene)
    after = {**before, "brief": "Maya stays."}
    board.db.update_scene(
        sid, brief="Maya stays.", plan_locked=1, **plan.edit_marks(scene, before, after)
    )
    board.runner.note_edit(board.id, scene_id=sid)
    await board.settled()
    assert board.actions([a, b]) == ["Maya step 0", "New action 2"]
    assert "Brief, before: Maya leaves." in board.vlm.replans[0]
    assert board.db.get_scene(sid)["brief"] == "Maya stays."
    assert board.db.get_scene(sid)["rewrite_from"] is None


# -- What must be left alone ------------------------------------------------------


async def test_locked_and_rendered_shots_are_kept(board):
    _, (a, b, c, d) = board.scene(4)
    await board.compile()
    board.db.update_panel(b, plan_locked=1)
    take = board.take(c)
    old_beats = board.db.list_beats(c)
    board.edit(a, action="Maya turns back")
    await board.settled()
    assert board.actions([b, c, d]) == ["Maya step 1", "Maya step 2", "New action 4"]
    assert board.db.list_beats(c) == old_beats
    assert [v["id"] for v in board.db.list_panel_videos(c)] == [take]
    done = [data for ev, data in board.events if ev == "rewrite_complete"][0]
    assert {(k["panel_id"], k["reason"]) for k in done["kept"]} == {
        (b, "locked"),
        (c, "rendered"),
    }

    # The user may ask for the filmed one too; its take stays, marked.
    units = await board.runner.rewriter.plan_request(board.id, panel_id=a)
    await board.runner.rewriter.rewrite(board.id, units, include_rendered=True)
    assert board.actions([b, c]) == ["Maya step 1", "New action 3"]
    assert board.shown()[c]["videos"][0]["stale"]


@pytest.mark.parametrize("why", ["images", "locked prompt", "line", "edited"])
async def test_the_users_beats_are_kept_and_flagged(board, why):
    _, (a, b) = board.scene(2)
    beat = board.db.list_beats(b)[0]["id"]
    if why == "images":
        board.db.save_media(_media("/k.png"))
        board.db.create_beat_image(
            beat,
            file_path="/k.png",
            seed=1,
            variant_index=0,
            prompt_used="p",
            preset_id=None,
            comfy_prompt_id="x",
        )
    elif why == "locked prompt":
        board.db.update_beat(beat, prompt="mine", prompt_locked=1)
    elif why == "line":
        line = {"subject_id": board.maya, "text": "No.", "source": "user"}
        board.db.update_beat(beat, dialog=[line])
    else:
        board.db.update_panel(b, beats_source="user")
    board.edit(a, action="Maya turns back")
    await board.settled()
    assert board.actions([b]) == ["New action 2"]
    assert [x["id"] for x in board.db.list_beats(b)] == [beat]
    assert board.shown()[b]["beats_stale"]


async def test_a_template_scene_is_never_replanned(board):
    sid, (a, b) = board.scene(2, template_id="shot_reverse_shot")
    board.edit(a, action="Maya turns back")
    await board.settled()
    assert board.actions([b]) == ["Maya step 1"]
    assert "replan" not in board.vlm.stages
    with pytest.raises(ValueError, match="template"):
        await board.runner.rewriter.plan_request(board.id, panel_id=a)


async def test_the_users_prompt_is_kept_and_flagged(board):
    _, (a, b) = board.scene(2)
    await board.compile()
    board.db.update_panel(b, video_prompt="mine", video_prompt_locked=1)
    board.edit(a, action="Maya turns back")
    await board.settled()
    now = board.shown()[b]
    assert now["video_prompt"] == "mine" and now["prompt_stale"]


# -- When it may run ----------------------------------------------------------------


async def test_switched_off_only_marks(board):
    _, (a, b) = board.scene(2)
    board.db.update_storyboard(board.id, auto_rewrite=0)
    board.edit(a, action="Maya turns back")
    await board.settled()
    assert board.vlm.stages == []
    assert board.shown()[a]["rewrite_due"]
    units = await board.runner.rewriter.plan_request(board.id, panel_id=a)
    await board.runner.rewriter.rewrite(board.id, units)
    assert board.actions([b]) == ["New action 2"]
    assert not board.shown()[a]["rewrite_due"]


@pytest.mark.parametrize("why", ["paused", "rendering", "no model"])
async def test_an_edit_only_marks_while_it_may_not_run(board, why):
    _, (a, b) = board.scene(2)
    await board.compile()
    if why == "paused":
        board.runner.may_start_alone = lambda: False
    elif why == "rendering":
        preset = _preset(board.db)
        board.db.create_generation_job(preset, "{}", None, None)
    else:
        board.runner.get_vlm = lambda: None
    board.edit(a, action="Maya turns back")
    await board.settled()
    assert board.vlm.stages == [] and board.actions([b]) == ["Maya step 1"]
    assert board.shown()[a]["rewrite_due"]


async def test_a_failed_rewrite_changes_nothing_and_says_so(board):
    _, (a, b) = board.scene(2)
    board.vlm.fail = True
    board.edit(a, action="Maya turns back")
    await board.settled()
    assert board.actions([b]) == ["Maya step 1"]
    assert board.shown()[a]["rewrite_due"]
    assert [ev for ev, _ in board.events if ev.startswith("rewrite_")] == [
        "rewrite_error"
    ]


async def test_a_rewrite_that_dies_before_the_beats_is_finished_later(board):
    _, (a, b) = board.scene(2)

    def die():
        board.vlm.during_beats = None
        raise RuntimeError("model died")

    board.vlm.during_beats = die
    board.edit(a, action="Maya turns back")
    await board.settled()
    assert board.actions([b]) == ["New action 2"]
    now = board.shown()
    assert now[a]["beats_stale"] and now[b]["beats_stale"]

    board.vlm.keep = {2}  # the plan is right already; its beats are not
    units = await board.runner.rewriter.plan_request(board.id, panel_id=a)
    await board.runner.rewriter.rewrite(board.id, units)
    assert board.db.list_beats(b)[0]["action"] == "a1"
    assert not board.shown()[b]["beats_stale"]


async def test_a_board_without_an_outline_only_marks(board):
    _, (a, b) = board.scene(2)
    board.db.update_storyboard(board.id, outline=None)
    board.edit(a, action="Maya turns back")
    await board.settled()
    assert board.vlm.stages == [] and board.actions([b]) == ["Maya step 1"]
    with pytest.raises(ValueError, match="outline"):
        await board.runner.rewriter.plan_request(board.id, panel_id=a)


async def test_edits_during_a_rewrite_are_not_lost(board):
    _, (a, b, c) = board.scene()

    def meanwhile():
        board.vlm.during = None
        board.edit(c, action="Maya, by hand")
        board.edit(a, action="Maya, again")

    board.vlm.during = meanwhile
    board.edit(a, action="Maya turns back")
    await board.settled()
    # The second edit is followed by a second rewrite, counted from the first.
    assert board.vlm.stages.count("replan") == 2
    assert "Action, before: Maya turns back" in board.vlm.replans[1]
    assert board.actions([a, b, c]) == ["Maya, again", "New action 2", "Maya, by hand"]
    assert not board.shown()[a]["rewrite_due"]


async def test_beats_edited_while_the_model_writes_are_kept(board):
    _, (a, b) = board.scene(2)
    beat = board.db.list_beats(b)[0]["id"]

    def meanwhile():
        board.vlm.during_beats = None
        board.db.update_beat(beat, action="my own")

    board.vlm.during_beats = meanwhile
    board.edit(a, action="Maya turns back")
    await board.settled()
    assert [x["action"] for x in board.db.list_beats(b)] == ["my own"]
    assert board.shown()[b]["beats_stale"]


async def test_a_stop_drops_waiting_edits_but_not_their_marks(board):
    _, (a, b) = board.scene(2)
    board.runner.rewriter.settle_s = 30
    board.edit(a, action="Maya turns back")
    board.runner.cancel_runs(board.id)
    await board.settled()
    assert board.vlm.stages == [] and board.shown()[a]["rewrite_due"]


# -- Undo ---------------------------------------------------------------------------


async def test_undo_and_undo_again(board):
    sid, ids = board.scene()
    await board.compile()
    board.edit(ids[0], action="Maya turns back")
    before = board.tree()["scenes"][0]["panels"]
    await board.settled()
    after = board.tree()["scenes"][0]["panels"]

    def text(panels):
        return [
            (
                p["action"],
                p["video_prompt"],
                [(b["id"], b["action"]) for b in p["beats"]],
            )
            for p in panels
        ]

    assert text(before) != text(after)
    version = board.tree()["scenes"][0]["plan_version"]
    result = board.db.restore_plan_version(version["id"])
    assert result == {"scene_id": sid, "restored": ids, "kept": []}
    assert text(board.tree()["scenes"][0]["panels"]) == text(before)
    assert board.shown()[ids[0]]["rewrite_due"]
    again = board.tree()["scenes"][0]["plan_version"]
    assert again["reason"] == "undo"
    board.db.restore_plan_version(again["id"])
    assert text(board.tree()["scenes"][0]["panels"]) == text(after)
    with pytest.raises(ValueError):
        board.db.restore_plan_version(version["id"])


async def test_undo_never_drops_images_made_since(board):
    _, (a, b) = board.scene(2)
    board.edit(a, action="Maya turns back")
    await board.settled()
    beat = board.db.list_beats(b)[0]["id"]
    board.db.save_media(_media("/k.png"))
    board.db.create_beat_image(
        beat,
        file_path="/k.png",
        seed=1,
        variant_index=0,
        prompt_used="p",
        preset_id=None,
        comfy_prompt_id="x",
    )
    version = board.tree()["scenes"][0]["plan_version"]
    assert board.db.restore_plan_version(version["id"])["kept"] == [b]
    assert board.db.list_beats(b)[0]["id"] == beat


def test_only_the_last_versions_are_kept(db):  # noqa: F811
    sb = db.create_storyboard(name="B", target_model="sd", architecture="sdxl")
    sid = db.create_scene(sb, name="S")
    ids = [db.save_plan_version(sid, "rewrite") for _ in range(13)]
    with db.lock, db._get_connection() as conn:
        rows = conn.execute("SELECT id FROM plan_versions ORDER BY id").fetchall()
    assert [r["id"] for r in rows] == ids[-db.PLAN_VERSIONS_KEPT :]


# -- Prompts ---------------------------------------------------------------------------


async def test_a_stale_prompt_is_compiled_before_the_render(board):
    _, (a,) = board.scene(1)
    preset = _preset(board.db)
    board.db.update_storyboard(board.id, video_preset_id=preset)
    await board.compile()
    beat = board.db.list_beats(a)[0]["id"]
    board.db.update_beat(beat, action="Maya lights a match")
    await board.runner.generate_video(board.id)
    positive = board.runner.comfy.submitted[0][1].positive
    assert "lights a match" in positive
    assert board.vlm.stages == ["sound"]


async def test_a_prompt_with_the_same_sound_needs_no_model(board):
    _, (a,) = board.scene(1)
    await board.compile()
    board.runner.get_vlm = lambda: None
    beat = board.db.list_beats(a)[0]["id"]
    board.db.update_beat(beat, shot_size="CU")
    with pytest.raises(StoryboardError):  # an explicit compile wants the model
        await board.runner.compile_video(board.id)
    await board.runner.rewriter.refresh_prompts(board.id, allow_model=False)
    now = board.shown()[a]
    assert not now["prompt_stale"]
    assert "Rain on tin." in now["video_prompt"] and "Low cello." in now["video_prompt"]


async def test_a_prompt_the_user_wrote_asks_first(board):
    _, (a,) = board.scene(1)
    preset = _preset(board.db)
    board.db.update_storyboard(board.id, video_preset_id=preset)
    await board.compile()
    board.db.update_panel(a, video_prompt="mine", video_prompt_locked=1)
    board.db.update_panel(a, action="Maya turns back")
    with pytest.raises(ConfirmRequiredError):
        await board.runner.generate_video(board.id)
    assert board.runner.comfy.submitted == []
    await board.runner.generate_video(board.id, confirm=True)
    assert board.runner.comfy.submitted[0][1].positive == "mine"
    await board.runner.generate_video(board.id)  # asked once per change


async def test_no_render_while_the_story_is_about_to_change(board):
    _, (a, _b) = board.scene(2)
    preset = _preset(board.db)
    board.db.update_storyboard(board.id, video_preset_id=preset)
    await board.compile()
    board.runner.rewriter.settle_s = 30
    board.edit(a, action="Maya turns back")
    with pytest.raises(StoryboardError, match="being rewritten"):
        await board.runner.generate_video(board.id)


# -- The reply -----------------------------------------------------------------------


def _scene(n=3, arc=(), **extra):
    return {
        "brief": "b",
        "arc_beats": list(arc),
        "panels": [
            {
                "id": i,
                "action": f"Act {i}",
                "subtext": "s",
                "end_state": "e",
                "is_turn": 0,
                **extra,
            }
            for i in range(1, n + 1)
        ],
    }


def test_replies_change_only_open_shots():
    new = {"action": "A", "subtext": "S", "end_state": "E", "is_turn": True}
    raw = json.dumps(
        {
            "brief": "b",
            "shots": [
                {"shot": 1, **new},
                {"shot": 2, "keep": True},
                {"shot": 3, **new},
            ],
        }
    )
    brief, changes = plan.validate_replan(raw, _scene(), [2, 3], True)
    assert brief is None  # the same words
    # Shot 1 was not open, and the scene has no turn to give away.
    assert changes == {3: {**new, "is_turn": 0}}
    _, changes = plan.validate_replan(raw, _scene(arc=["turn"]), [2, 3], False)
    assert changes[3]["is_turn"] == 1
    with pytest.raises(story.StoryError):
        plan.validate_replan("[]", _scene(), [2], False)


def test_the_grammar_asks_for_the_open_shots_in_order():
    g = plan.replan_grammar([2, 4], True)
    root = g.split("\n")[0]
    assert root.index("brief") < root.index("shot2") < root.index("shot4")
    assert "{{" not in g and "}}" not in g


# -- The routes -----------------------------------------------------------------------


@pytest.fixture
def api(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from backend.api import storyboard as storyboard_api
    from backend.main import create_app
    from metascan.core.database_sqlite import DatabaseManager

    database = DatabaseManager(tmp_path / "api")
    monkeypatch.setattr("backend.dependencies.get_db", lambda: database)
    monkeypatch.setattr("backend.api.storyboard.get_db", lambda: database)
    with TestClient(create_app()) as client:
        client.db = database
        client.edits = []
        runner = storyboard_api._storyboard_runner
        # The rewriter has its own tests; here only what the routes tell it.
        monkeypatch.setattr(
            runner,
            "note_edit",
            lambda sid, **k: client.edits.append(
                {a: b for a, b in k.items() if b is not None}
            ),
        )
        client.runner = runner
        yield client


def _api_board(api):
    b = Board(api.db, None, None)
    sid, ids = b.scene(2)
    return b, sid, ids


def test_patching_a_step_marks_it_as_the_users(api):
    b, sid, (first, second) = _api_board(api)
    url = f"/api/storyboard/panels/{first}"
    reply = api.patch(url, json={"action": "Maya turns back"}).json()
    assert (reply["plan_source"], reply["plan_locked"]) == ("user", 1)
    assert not set(plan.INTERNAL_FIELDS) & set(reply)
    api.patch(url, json={"duration_s": 9})
    api.patch(f"/api/storyboard/scenes/{sid}", json={"brief": "Maya stays."})
    api.patch(f"/api/storyboard/scenes/{sid}", json={"notes": "n"})
    assert api.edits == [{"panel_id": first}, {}, {"scene_id": sid}, {}]

    tree = api.get(f"/api/storyboard/{b.id}").json()
    scene = tree["scenes"][0]
    assert scene["rewrite_due"] and scene["plan_locked"] == 1
    assert scene["panels"][0]["rewrite_due"] and scene["panels"][0]["beats_stale"]
    assert "beats_input_hash" not in scene["panels"][0]
    assert api.patch(url, json={"plan_locked": 0}).json()["plan_locked"] == 0


def test_a_beat_edit_makes_the_beats_the_users(api):
    b, _, (first, second) = _api_board(api)
    beat = api.db.list_beats(first)[0]["id"]
    api.patch(f"/api/storyboard/beats/{beat}", json={"sound": "waves"})  # no change
    assert api.db.get_panel(first)["beats_source"] == "llm"
    api.patch(f"/api/storyboard/beats/{beat}", json={"sound": "gulls"})
    assert api.db.get_panel(first)["beats_source"] == "user"
    assert api.db.get_panel(second)["beats_source"] == "llm"


def test_a_prompt_the_user_writes_belongs_to_the_shot_as_it_is(api):
    b, _, (first, _) = _api_board(api)
    url = f"/api/storyboard/panels/{first}"
    api.patch(url, json={"video_prompt": "mine"})

    def stale():
        tree = api.get(f"/api/storyboard/{b.id}").json()
        return tree["scenes"][0]["panels"][0]["prompt_stale"]

    assert not stale()
    api.patch(url, json={"action": "Maya turns back"})
    assert stale()


def test_the_rewrite_route_says_what_it_cannot_do(api):
    b, sid, (first, _) = _api_board(api)
    url = f"/api/storyboard/{b.id}/rewrite"
    assert api.post(url, json={}).status_code == 422
    assert api.post(url, json={"panel_id": 1, "scene_id": 1}).status_code == 422
    assert api.post(url, json={"panel_id": 999}).status_code == 400
    assert (
        api.post("/api/storyboard/999/rewrite", json={"panel_id": 1}).status_code == 404
    )
    # No scene comes after this one.
    body = {"scene_id": sid, "scenes_after": True}
    assert api.post(url, json=body).status_code == 400


def test_the_undo_route(api, monkeypatch):
    b, sid, (first, _) = _api_board(api)
    version = api.db.save_plan_version(sid, "rewrite")
    api.db.update_panel(first, action="Rewritten")
    tree = api.get(f"/api/storyboard/{b.id}").json()
    assert tree["scenes"][0]["plan_version"]["id"] == version
    url = f"/api/storyboard/plan-versions/{version}/restore"
    monkeypatch.setattr(api.runner, "active_runs", lambda: [{"storyboard_id": b.id}])
    assert api.post(url).status_code == 409
    monkeypatch.setattr(api.runner, "active_runs", lambda: [])
    assert api.post(url).json()["restored"]
    assert api.db.get_panel(first)["action"] == "Maya step 0"
    assert api.post(url).status_code == 404
