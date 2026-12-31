"""One state per shot with a reason, Keep this clip, and Update film."""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from backend.api import storyboard as storyboard_api
from backend.main import create_app
from metascan.core import clip_joins as joins
from metascan.core import storyboard_film as film
from metascan.core import storyboard_plan as plan
from metascan.core.comfy_bindings import resolve_bindings
from tests.test_background_generation import until
from tests.test_storyboard_chains import WORKFLOW, Rig
from tests.test_storyboard_rewrite import board, Board, Vlm  # noqa: F401
from tests.test_storyboard_videogen import _media, _preset, db  # noqa: F401


def state(board, pid):  # noqa: F811
    shown = board.shown()[pid]["film"]
    return shown["state"], shown["reason"]


OK = ("up_to_date", None)


def parts_of(board, pid):  # noqa: F811
    tree = board.tree()
    scene, panel = next(
        (s, p) for s in tree["scenes"] for p in s["panels"] if p["id"] == pid
    )
    return (
        plan.video_parts(tree, scene, panel),
        plan.video_hash(tree, scene, panel),
    )


# -- Every field, its part and its reason --------------------------------------

LINE = {"subject_id": None, "text": "Go.", "voice": None}
EDITS = [
    ("beat", {"action": "she runs"}, "story", "What happens changed."),
    ("beat", {"emotional_intent": "fear"}, "story", "What happens changed."),
    ("beat", {"is_cut": 1}, "camera", "The camera changed."),
    ("beat", {"shot_size": "CU"}, "camera", "The camera changed."),
    ("beat", {"angle": "low"}, "camera", "The camera changed."),
    ("beat", {"lens": "wide"}, "camera", "The camera changed."),
    ("beat", {"light_quality": "hard"}, "camera", "The camera changed."),
    ("beat", {"camera_motion": "push_in"}, "camera", "The camera changed."),
    ("beat", {"camera_amplitude": "large"}, "camera", "The camera changed."),
    ("beat", {"camera_speed": "slow"}, "camera", "The camera changed."),
    ("beat", {"dialog": [LINE]}, "dialogue", "The dialogue changed."),
    ("beat", {"sound": "gulls"}, "sound", "The sound changed."),
    ("beat", {"duration_s": 3.0}, "length", "The length changed."),
    ("beat", {"subject_ids": []}, "cast", "The cast changed."),
    ("panel", {"action": "Maya waits"}, "story", "What happens changed."),
    ("panel", {"duration_s": 8.0}, "length", "The length changed."),
    ("panel", {"video_anchor": "keeper"}, "start", "The first frame changed."),
    ("scene", {"name": "Other"}, "scene", "The scene changed."),
    ("scene", {"setting": "a barn"}, "scene", "The scene changed."),
    ("scene", {"location": "barn"}, "scene", "The scene changed."),
    ("scene", {"time_of_day": "night"}, "scene", "The scene changed."),
    ("scene", {"lighting": "dim"}, "scene", "The scene changed."),
    ("scene", {"mood": "tense"}, "scene", "The scene changed."),
    ("scene", {"music": "a drum"}, "sound", "The sound changed."),
    ("subject", {"name": "Mia"}, "cast", "The cast changed."),
    ("subject", {"description": "short"}, "cast", "The cast changed."),
    ("subject", {"voice": "high"}, "cast", "The cast changed."),
    ("subject", {"sheet_ref": 1}, "cast", "The cast changed."),
    ("subject", {"pov_ref": 1}, "cast", "The cast changed."),
    ("board", {"style_block": "grain"}, "look", "The look changed."),
    ("board", {"video_mode": "t2va"}, "look", "The look changed."),
]


@pytest.mark.parametrize("row,fields,part,reason", EDITS)
async def test_every_field_is_noticed_and_named(board, row, fields, part, reason):
    sid, (a,) = board.scene(1)
    await board.compile()
    board.take(a)
    assert state(board, a) == OK
    before, digest = parts_of(board, a)

    beat = board.tree()["scenes"][0]["panels"][0]["beats"][0]
    update, row_id = {
        "beat": (board.db.update_beat, beat["id"]),
        "panel": (board.db.update_panel, a),
        "scene": (board.db.update_scene, sid),
        "subject": (board.db.update_subject, board.maya),
        "board": (board.db.update_storyboard, board.id),
    }[row]
    update(row_id, **fields)

    after, new_digest = parts_of(board, a)
    assert {n for n in after if after[n] != before[n]} == {part}
    assert new_digest != digest
    assert board.shown()[a]["prompt_stale"]
    assert state(board, a) == ("out_of_date", reason)


async def test_what_the_prompt_does_not_hold(board):
    _, (a,) = board.scene(1)
    await board.compile()
    board.take(a)
    board.db.update_panel(a, video_loras=[{"name": "x", "strength": 1.0}])
    assert state(board, a) == ("out_of_date", "The clip LoRAs changed.")
    board.db.update_panel(a, video_loras=[])
    assert state(board, a) == OK
    board.db.update_storyboard(board.id, aspect_ratio="1:1")
    assert state(board, a) == ("out_of_date", "The aspect ratio changed.")
    board.db.update_storyboard(board.id, aspect_ratio="16:9", base_seed=99)
    assert state(board, a) == OK
    board.db.update_panel(a, video_prompt="mine", video_prompt_locked=1)
    assert state(board, a)[0] == "out_of_date"
    assert "video prompt" in state(board, a)[1]


async def test_several_changes_and_a_new_beat(board):
    _, (a,) = board.scene(1)
    assert state(board, a) == ("not_filmed", None)
    await board.compile()
    board.take(a)
    beat = board.tree()["scenes"][0]["panels"][0]["beats"][0]
    board.db.update_beat(beat["id"], lens="wide", sound="gulls")
    assert state(board, a)[1] == "The camera and the sound changed."
    board.db.update_beat(beat["id"], action="she runs")
    assert state(board, a)[1] == "What happens, the camera and the sound changed."
    board.db.update_storyboard(board.id, style_block="grain")
    assert state(board, a)[1] == "Several things changed."
    board.db.update_storyboard(board.id, style_block=None)
    board.db.create_beat(a, action="more", sort_order=5)
    assert state(board, a)[1] == "The beats changed."


async def test_a_take_of_unknown_origin(board):
    _, (a,) = board.scene(1)
    vid = board.take(a)
    with board.db.lock, board.db._get_connection() as conn:
        conn.execute("UPDATE panel_videos SET made_from = NULL WHERE id = ?", (vid,))
        conn.commit()
    assert state(board, a)[0] == "out_of_date"


async def test_the_stored_origin_stays_on_the_server(board):
    _, (a,) = board.scene(1)
    board.take(a)
    assert "made_from" not in board.shown()[a]["videos"][0]


# -- Undo, keep, continued shots -----------------------------------------------


def chain(board, shots=3):  # noqa: F811
    """Shots that continue from one another, all filmed."""
    _, ids = board.scene(shots)
    for pid in ids[1:]:
        board.db.update_panel(pid, join_mode="continue")
    source = None
    for pid in ids:
        source = board.take(
            pid, **({"continued_from_video_id": source} if source else {})
        )
    return ids


async def test_a_change_runs_through_the_shots_that_continue(board):
    a, b, c = chain(board)
    assert [state(board, p) for p in (a, b, c)] == [OK] * 3
    length = board.db.get_panel(a)["duration_s"]
    board.db.update_panel(a, duration_s=9.0)
    assert state(board, a)[1] == "The length changed."
    assert state(board, b)[1] == "It continues from shot 1, which changed."
    assert state(board, c)[1] == "It continues from shot 2, which changed."
    board.db.update_panel(a, duration_s=length)
    assert [state(board, p) for p in (a, b, c)] == [OK] * 3


async def test_another_take_of_the_shot_before(board):
    a, b, _c = chain(board)
    old = joins.chosen_take(board.shown()[a])["id"]
    board.take(a)
    assert state(board, b)[1] == "It continues from another take of shot 1."
    board.db.update_panel(a, selected_video_id=old)
    assert state(board, b) == OK
    for video in board.shown()[a]["videos"]:
        board.db.delete_panel_video(video["id"])
    assert state(board, b)[1] == "It continues from shot 1, which is not filmed."


async def test_a_shot_set_to_continue_does_not_outdate_the_one_before(board):
    _, (a, b) = board.scene(2)
    board.take(a)
    board.take(b)
    board.db.update_panel(b, join_mode="continue")
    assert state(board, a) == OK
    assert state(board, b)[0] == "out_of_date"


def keep(board, pid):  # noqa: F811
    kept = film.keep_take(board.tree(), pid)
    assert kept is not None
    board.db.set_take_made_from(*kept)


async def test_keep_holds_until_the_next_edit(board):
    a, b, c = chain(board)
    board.db.update_panel(a, duration_s=9.0)
    keep(board, a)
    assert [state(board, p) for p in (a, b, c)] == [OK] * 3
    board.db.update_panel(a, duration_s=8.0)
    assert state(board, a)[0] == "out_of_date"


async def test_keep_a_shot_whose_source_changed(board):
    a, b, c = chain(board)
    source = board.shown()[b]["videos"][0]["continued_from_video_id"]
    board.db.update_panel(a, duration_s=9.0)
    keep(board, b)
    assert state(board, a)[0] == "out_of_date"
    assert state(board, b) == state(board, c) == OK
    board.db.update_panel(a, duration_s=8.0)  # the shot before changes further
    assert state(board, b)[1] == "It continues from shot 1, which changed."
    keep(board, b)
    board.take(a)  # and is filmed again
    assert state(board, b)[1] == "It continues from another take of shot 1."
    # What it was really made from is still known, for the joined film.
    keep(board, b)
    assert state(board, b) == OK
    assert board.shown()[b]["videos"][0]["continued_from_video_id"] == source


async def test_nothing_to_keep(board):
    _, (a,) = board.scene(1)
    assert film.keep_take(board.tree(), a) is None


# -- Update film ----------------------------------------------------------------


@pytest.fixture
def ready(board):  # noqa: F811
    """The board with a workflow that can continue a clip."""
    workflow = json.loads(WORKFLOW.read_text(encoding="utf-8"))
    preset = board.db.create_workflow_preset(
        "cont",
        "ref2v",
        json.dumps(workflow),
        resolve_bindings(workflow, "ref2v").to_json(),
    )
    board.db.update_storyboard(board.id, video_preset_id=preset)
    board.runner.updater.poll_s = 0.01
    board.comfy = board.runner.comfy
    board.rig = Rig(board.db, board.comfy, board.runner)
    return board


def finals(board):  # noqa: F811
    return [
        (ev, data)
        for ev, data in board.events
        if ev in ("film_update_complete", "film_update_error")
    ]


async def test_a_board_with_nothing_written_is_filmed_in_one_call(ready):
    _, (a, b, c) = ready.scene(3)
    ready.db.replace_panel_beats(b, [])
    result = await ready.runner.updater.update(ready.id)
    assert ready.vlm.stages.count("beats") == 1 and "dialogue" in ready.vlm.stages
    assert ready.rig.panels == [a, b, c]
    assert len(result["jobs"]) == 3 and result["skipped"] == []
    assert [ev for ev, _ in finals(ready)] == ["film_update_complete"]
    steps = [d["step"] for ev, d in ready.events if ev == "film_update_progress"]
    assert steps == ["beats", "prompts", "filming"]

    for i in range(3):
        ready.rig.finish(i)
        ready.db.update_generation_job(i + 1, state="done")
    await until(lambda: all(ready.db.list_panel_videos(p) for p in (a, b, c)))
    assert [state(ready, p) for p in (a, b, c)] == [OK] * 3
    assert (await ready.runner.updater.plan(ready.id))["shots"] == []


async def test_one_blocked_shot_does_not_stop_the_others(ready):
    _, (a, b, c) = ready.scene(3)
    ready.db.replace_panel_beats(b, [])
    ready.db.update_panel(b, action="")
    todo = await ready.runner.updater.plan(ready.id)
    assert todo["problem"] is None
    assert [(s["panel_id"], s["number"], s["state"]) for s in todo["shots"]] == [
        (a, 1, "not_filmed"),
        (b, 2, "not_filmed"),
        (c, 3, "not_filmed"),
    ]
    assert [s["blockers"] for s in todo["shots"]] == [[], ["it has no text yet"], []]
    result = await ready.runner.updater.update(ready.id)
    assert ready.rig.panels == [a, c]
    assert result["skipped"] == [{"panel_id": b, "error": "it has no text yet"}]


async def test_a_shot_that_continues_a_blocked_one_waits_for_it(ready):
    _, (a, b, c) = ready.scene(3)
    ready.db.update_panel(b, join_mode="continue")
    ready.db.update_panel(a, video_anchor="keeper")  # no keeper chosen
    todo = (await ready.runner.updater.plan(ready.id))["shots"]
    assert any("keeper" in b for b in todo[0]["blockers"])
    assert todo[1]["blockers"] == ["it continues from shot 1, which cannot be filmed"]
    await ready.runner.updater.update(ready.id)
    assert ready.rig.panels == [c]


async def test_only_what_changed_is_filmed_again(ready):
    ids = chain(ready)
    _, (d,) = ready.scene(1)
    ready.take(d)
    a, b, c = ids
    ready.db.update_panel(b, duration_s=9.0)
    todo = (await ready.runner.updater.plan(ready.id))["shots"]
    assert [s["panel_id"] for s in todo] == [b, c]
    keep(ready, c)
    todo = (await ready.runner.updater.plan(ready.id))["shots"]
    assert [(s["panel_id"], s["state"]) for s in todo] == [
        (b, "out_of_date"),
        (c, "up_to_date"),
    ]
    assert todo[1]["reason"] == (
        "It continues from shot 2, which will be filmed again."
    )


async def test_the_new_take_replaces_an_old_pick(ready):
    _, (a,) = ready.scene(1)
    await ready.compile()
    old = ready.take(a)
    ready.db.update_panel(a, selected_video_id=old, duration_s=9.0)
    await ready.runner.updater.update(ready.id, [a])
    ready.rig.finish(0)
    await until(lambda: len(ready.db.list_panel_videos(a)) == 2)
    await until(lambda: ready.db.get_panel(a)["selected_video_id"] is None)
    assert state(ready, a) == OK


async def test_another_take_of_a_shot_that_is_up_to_date(ready):
    _, (a, b) = ready.scene(2)
    await ready.compile()
    ready.db.update_panel(a, selected_video_id=ready.take(a))
    ready.take(b)
    update = ready.runner.updater
    assert (await update.plan(ready.id, {a}))["shots"] == []
    todo = (await update.plan(ready.id, {a}, again=True))["shots"]
    assert [(s["panel_id"], s["blockers"]) for s in todo] == [(a, [])]
    await update.update(ready.id, [a], again=True)
    assert ready.rig.panels == [a]
    ready.rig.finish(0)
    await until(lambda: len(ready.db.list_panel_videos(a)) == 2)
    await until(lambda: ready.db.get_panel(a)["selected_video_id"] is None)


async def test_a_prompt_the_user_wrote_needs_their_word(ready):
    _, (a, b) = ready.scene(2)
    await ready.compile()
    ready.db.update_panel(a, video_prompt="mine", video_prompt_locked=1)
    ready.db.set_fingerprints({a: {"video_input_hash": parts_of(ready, a)[1]}})
    ready.db.update_panel(a, duration_s=9.0)
    todo = (await ready.runner.updater.plan(ready.id))["shots"]
    assert todo[0]["own_prompt"] and todo[0]["blockers"]
    await ready.runner.updater.update(ready.id)
    assert ready.rig.panels == [b]
    await ready.runner.updater.update(ready.id, [a], confirm=True)
    assert ready.rig.panels == [b, a]
    assert ready.comfy.submitted[1][1].positive == "mine"


async def test_a_shot_being_filmed_is_left_alone(ready):
    _, (a, b) = ready.scene(2)
    await ready.compile()
    ready.db.update_panel(b, join_mode="continue")
    await ready.runner.generate_video(ready.id, panel_ids=[a])
    todo = (await ready.runner.updater.plan(ready.id))["shots"]
    assert [s["panel_id"] for s in todo] == [b]
    assert todo[0]["blockers"] == ["it continues from shot 1, which is being filmed"]


async def test_no_workflow_stops_the_update(board):
    board.scene(1)
    todo = await board.runner.updater.plan(board.id)
    assert "no video workflow" in todo["problem"] and len(todo["shots"]) == 1
    with pytest.raises(RuntimeError):
        await board.runner.updater.update(board.id)
    assert [ev for ev, _ in finals(board)] == ["film_update_error"]
    assert not board.runner.updater.updating(board.id)


async def test_cancel_while_it_waits_for_the_gpu(ready):
    _, (a, b) = ready.scene(2)
    await ready.compile()
    await ready.runner.generate_video(ready.id, panel_ids=[a])
    ready.db.replace_panel_beats(b, [])
    ready.db.update_panel(b, video_prompt=None)
    task = asyncio.ensure_future(ready.runner.updater.update(ready.id))
    await until(lambda: ready.runner.updater.updating(ready.id))
    with pytest.raises(RuntimeError, match="already being updated"):
        await ready.runner.updater.update(ready.id)
    await ready.runner.cancel(ready.id)
    with pytest.raises(RuntimeError, match="cancelled"):
        await task
    assert finals(ready)[-1][1]["error"] == "cancelled"
    assert ready.rig.panels == [a]


async def test_cancel_stops_the_writing(ready):
    _, (a,) = ready.scene(1)
    ready.db.replace_panel_beats(a, [])
    ready.vlm.during_beats = lambda: ready.runner.updater.cancel(ready.id)
    with pytest.raises(RuntimeError, match="cancelled"):
        await ready.runner.updater.update(ready.id)
    assert ready.rig.panels == []


async def test_a_board_without_an_outline_is_filmed_from_its_text(ready):
    ready.db.update_storyboard(ready.id, outline=None)
    _, (a,) = ready.scene(1)
    ready.db.replace_panel_beats(a, [])
    await ready.runner.updater.update(ready.id)
    assert "beats" not in ready.vlm.stages and ready.rig.panels == [a]


# -- New shots ------------------------------------------------------------------


async def test_a_new_shot_gets_beats_and_lines(board):
    sid, _ = board.scene(1)
    pid = board.db.create_panel(sid, action="Maya waves")
    assert board.db.get_panel(pid)["sort_order"] == 1
    board.runner.note_edit(board.id, panel_id=pid)
    await board.settled()
    assert board.db.list_beats(pid)
    assert board.vlm.stages == ["beats", "dialogue"]
    assert board.db.get_panel(pid)["action"] == "Maya waves"


@pytest.mark.parametrize("why", ["off", "empty", "gpu", "paused"])
async def test_a_new_shot_waits(board, why):
    sid, (a,) = board.scene(1)
    pid = board.db.create_panel(sid, action="" if why == "empty" else "Maya waves")
    if why == "off":
        board.db.update_storyboard(board.id, auto_rewrite=0)
    if why == "gpu":
        preset = _preset(board.db)
        board.db.create_generation_job(preset, "{}", a, None)
    if why == "paused":
        board.runner.may_start_alone = lambda: False
    board.runner.note_edit(board.id, panel_id=pid)
    await board.settled()
    assert board.db.list_beats(pid) == [] and board.vlm.stages == []


# -- Routes ---------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch, tmp_path):
    from metascan.core.database_sqlite import DatabaseManager

    database = DatabaseManager(tmp_path / "db")
    monkeypatch.setattr("backend.dependencies.get_db", lambda: database)
    monkeypatch.setattr("backend.api.storyboard.get_db", lambda: database)
    with TestClient(create_app()) as c:
        c.db = database
        runner = storyboard_api.get_storyboard_runner()
        runner.db = runner.updater._db = runner.rewriter._db = database
        runner.exporter._db = database
        yield c
    storyboard_api.set_storyboard_runner(None)


def test_routes(client):
    r = client.post("/api/storyboard", json={"name": "B", "target_model": "sd"})
    sid = r.json()["id"]
    url = f"/api/storyboard/{sid}"
    scene = client.post(f"{url}/scenes", json={"name": "S"}).json()["id"]
    pids = [
        client.post(
            f"/api/storyboard/scenes/{scene}/panels", json={"action": text}
        ).json()["id"]
        for text in ("one", "two")
    ]
    tree = client.get(url).json()
    panels = tree["scenes"][0]["panels"]
    assert [p["id"] for p in panels] == pids and tree["film_updating"] is False
    assert panels[0]["film"] == {"state": "not_filmed", "reason": None}
    # A shot the user wrote is theirs.
    assert panels[0]["plan_locked"] == 1

    keep_url = f"/api/storyboard/panels/{pids[0]}/keep-take"
    assert client.post(keep_url).status_code == 400
    assert client.post("/api/storyboard/panels/999/keep-take").status_code == 404
    client.db.save_media(_media("/clips/a.mp4"))
    client.db.create_panel_video(pids[0], file_path="/clips/a.mp4")
    shown = client.get(url).json()["scenes"][0]["panels"][0]
    assert shown["film"]["state"] == "out_of_date" and shown["videos"][0]["stale"]
    assert client.post(keep_url).status_code == 200
    shown = client.get(url).json()["scenes"][0]["panels"][0]
    assert shown["film"]["state"] == "up_to_date" and not shown["videos"][0]["stale"]
    client.patch(f"/api/storyboard/panels/{pids[0]}", json={"duration_s": 5})
    shown = client.get(url).json()["scenes"][0]["panels"][0]
    assert shown["film"]["reason"] == "The length changed."

    r = client.get(f"{url}/film-plan")
    assert r.status_code == 200, r.text
    todo = r.json()
    assert todo["problem"] and [s["panel_id"] for s in todo["shots"]] == pids
    todo = client.get(f"{url}/film-plan", params={"panel_id": pids[-1]}).json()
    assert [s["panel_id"] for s in todo["shots"]] == pids[-1:]
    assert client.get("/api/storyboard/999/film-plan").status_code == 404
    assert client.post(f"{url}/update-film", json={}).status_code == 400
    assert client.post("/api/storyboard/999/update-film", json={}).status_code == 404

    beat = client.post(
        f"/api/storyboard/panels/{pids[0]}/beats", json={"action": "x", "sort_order": 0}
    ).json()["id"]
    line = {"subject_id": None, "voice": "a man", "language": "English", "text": "Hi"}
    client.patch(f"/api/storyboard/beats/{beat}", json={"dialog": [line]})
    client.post(keep_url)
    before = client.get(url).json()["scenes"][0]["panels"][0]
    assert before["own_text"] is True and before["film"]["state"] == "up_to_date"
    back = f"/api/storyboard/panels/{pids[0]}/hand-back"
    assert client.post(back).status_code == 200
    after = client.get(url).json()["scenes"][0]["panels"][0]
    assert after["own_text"] is False and after["plan_locked"] == 0
    assert after["beats"][0]["dialog"][0]["source"] == "llm"
    assert after["beats"][0]["dialog"][0]["text"] == "Hi"
    # Whose text it is says nothing about the clip or the prompt.
    assert after["film"] == before["film"] and after["beats_stale"] is False
    assert client.post("/api/storyboard/panels/999/hand-back").status_code == 404

    started = []

    class Updater:
        busy = False

        def updating(self, storyboard_id):
            return self.busy

        def cancel(self, storyboard_id=None):
            return 0

        async def plan(self, *args):
            return {"problem": None, "shots": []}

        async def update(self, *args):
            started.append(args)

    runner = storyboard_api.get_storyboard_runner()
    runner.updater = Updater()
    body = {"panel_ids": pids, "confirm": True}
    assert client.post(f"{url}/update-film", json=body).status_code == 202
    assert started == [(sid, pids, True, False)]
    runner.updater.busy = True
    r = client.post(f"{url}/update-film", json={})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "film_updating"
