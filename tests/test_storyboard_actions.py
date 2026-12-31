"""The other actions of the storyboard: reorder, export and playback, writing one
shot again, following a changed story, and finding a clip's shot."""

import asyncio
import json

import pytest

from metascan.core import clip_joins as joins
from metascan.core import storyboard_dialogue as talk
from metascan.core import storyboard_story as story
from metascan.core import storyboard_export, storyboard_plan as plan
from metascan.core.storyboard_runner import RunCancelled, StoryboardError
from metascan.core.storyboard_story import BEATS_GRAMMAR
from metascan.utils import clip_concat
from metascan.utils.clip_concat import Clip, Stopped, join_clips, measure
from tests.test_background_generation import until
from tests.test_clip_joins import _clip, _lumas, needs_ffmpeg
from tests.test_storyboard_compose import OUTLINE
from tests.test_storyboard_film import client  # noqa: F401
from tests.test_storyboard_rewrite import board  # noqa: F401
from tests.test_storyboard_videogen import _media, db  # noqa: F401


def order_of(board):  # noqa: F811
    return [(s["id"], [p["id"] for p in s["panels"]]) for s in board.tree()["scenes"]]


def line(text, who=None, source="user"):
    return {
        "subject_id": who,
        "voice": None,
        "delivery": None,
        "language": "English",
        "text": text,
        "source": source,
    }


def last(board, event):  # noqa: F811
    return [d for ev, d in board.events if ev == event][-1]


# -- Reorder --------------------------------------------------------------------


async def test_a_shot_moves_to_another_scene_with_all_it_has(board):  # noqa: F811
    s1, (a, b, c) = board.scene()
    s2, (d,) = board.scene(shots=1)
    take = board.take(b)
    beats = board.db.list_beats(b)
    board.db.set_board_order(board.id, [(s2, [d, b]), (s1, [c, a])])
    assert order_of(board) == [(s2, [d, b]), (s1, [c, a])]
    assert [v["id"] for v in board.db.list_panel_videos(b)] == [take]
    assert board.db.list_beats(b) == beats
    # A scene may end up empty.
    board.db.set_board_order(board.id, [(s2, []), (s1, [c, a, b, d])])
    assert order_of(board) == [(s2, []), (s1, [c, a, b, d])]


async def test_an_order_that_misses_anything_changes_nothing(board):  # noqa: F811
    s1, (a, b) = board.scene(shots=2)
    s2, (c,) = board.scene(shots=1)
    before = order_of(board)
    for wrong in (
        [(s1, [a, b])],
        [(s2, [c]), (s1, [a])],
        [(s2, [c, a]), (s1, [a, b])],
        [(s2, [c]), (s1, [a, b, 999])],
        [(s2, [c]), (s1, [a, b]), (s1, [])],
    ):
        with pytest.raises(ValueError):
            board.db.set_board_order(board.id, wrong)
        assert order_of(board) == before


async def test_moving_a_continued_shot_outdates_its_clip(board):  # noqa: F811
    s1, (a, b, c) = board.scene()
    board.db.update_panel(b, join_mode="continue")
    first = board.take(a)
    board.take(b, continued_from_video_id=first)
    board.take(c)
    assert {p["film"]["state"] for p in board.shown().values()} == {"up_to_date"}
    board.db.set_board_order(board.id, [(s1, [a, c, b])])
    shown = board.shown()
    assert [shown[p]["film"]["state"] for p in (a, c, b)] == [
        "up_to_date",
        "up_to_date",
        "out_of_date",
    ]


# -- Export and playback ----------------------------------------------------------


def test_the_film_follows_joins_across_scenes():
    def shot(pid, *videos):
        return {"id": pid, "videos": list(videos)}

    one = {"id": 1, "file_path": "1.mp4"}
    two = {
        "id": 2,
        "file_path": "2.mp4",
        "continued_from_video_id": 1,
        "geiru_drop": 1,
    }
    tree = {
        "scenes": [
            {"id": 1, "panels": [shot(11, one)]},
            {"id": 2, "panels": [shot(12, two), shot(13)]},
        ]
    }
    parts, warnings = joins.plan_join(tree)
    assert [(p.panel_id, p.take_id, p.drop_end, p.continues) for p in parts] == [
        (11, 1, 17, False),
        (12, 2, 0, True),
    ]
    assert warnings == ["Shot 3 has no take and was left out."]


@needs_ffmpeg
def test_a_long_film_is_joined_in_pieces_to_the_frame(tmp_path, monkeypatch):
    monkeypatch.setattr(clip_concat, "CLIPS_PER_PASS", 2)
    dark = _clip(tmp_path / "a b's.mp4", 20, 0x20, audio_s=1.0)
    light = _clip(tmp_path / "light.mp4", 13, 0xD0)
    clips = [Clip(dark, 5), Clip(light), Clip(dark, 5), Clip(light), Clip(dark)]
    done = []
    out = tmp_path / "out" / "film.mp4"
    seconds = join_clips(clips, out, done.append)
    assert done == [2, 4, 5]
    counts = [15, 13, 15, 13, 20]
    assert seconds == pytest.approx(sum(counts) / 24)
    # The preview shows the same lengths.
    assert [n.frames for n in measure(clips)] == counts
    assert measure(clips)[0].end_s == pytest.approx(15 / 24)
    bright = [v > 128 for v in _lumas(out)]
    assert bright == [i % 2 == 1 for i, n in enumerate(counts) for _ in range(n)]
    info = clip_concat._probe(out)
    assert info.fps == 24 and info.frames == sum(counts) and info.has_audio


@needs_ffmpeg
def test_a_stopped_join_leaves_no_file(tmp_path, monkeypatch):
    monkeypatch.setattr(clip_concat, "CLIPS_PER_PASS", 1)
    clip = _clip(tmp_path / "a.mp4", 10, 0x20)
    done = []
    with pytest.raises(Stopped):
        join_clips(
            [Clip(clip)] * 3, tmp_path / "out" / "f.mp4", done.append, lambda: done
        )
    assert done == [1] and list((tmp_path / "out").iterdir()) == []


@needs_ffmpeg
def test_a_running_ffmpeg_is_stopped():
    endless = ["-f", "lavfi", "-i", "color=black:s=64x48", "-f", "null", "-"]
    with pytest.raises(Stopped):
        clip_concat._run(
            [clip_concat.get_ffmpeg_path(), "-v", "error", "-re", *endless],
            "waiting",
            lambda: True,
        )


@pytest.fixture
def filmed(board, tmp_path):  # noqa: F811
    """Three shots; the first two have a clip on disk."""
    _, ids = board.scene()
    for i, pid in enumerate(ids[:2]):
        path = tmp_path / f"{i}.mp4"
        path.write_bytes(b"x")
        board.db.save_media(_media(str(path)))
        board.db.create_panel_video(pid, file_path=str(path))

    class Scanner:
        def ingest_file(self, path):
            board.db.save_media(_media(str(path)))

    board.runner.comfy.scanner = Scanner()
    return ids


async def test_export_film_files_the_video(board, filmed, monkeypatch):  # noqa: F811
    def fake(clips, out_path, on_progress, stopped):
        on_progress(1)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"film")
        return 9.0

    monkeypatch.setattr(storyboard_export, "join_clips", fake)
    result = await board.runner.exporter.export(board.id)
    steps = [d["done"] for ev, d in board.events if ev == "film_export_progress"]
    assert steps == [0, 1]
    done = last(board, "film_export_complete")
    assert done["file_path"] == result["file_path"] and done["clips"] == 2
    assert done["warnings"] == ["Shot 3 has no take and was left out."]
    folder = board.db.get_folder(board.db.get_storyboard(board.id)["folder_id"])
    assert result["file_path"] in folder["items"]
    assert board.runner.film_export(board.id) is None


async def test_export_film_can_be_stopped(board, filmed, monkeypatch):  # noqa: F811
    def fake(clips, out_path, on_progress, stopped):
        while not stopped():
            pass
        raise Stopped()

    monkeypatch.setattr(storyboard_export, "join_clips", fake)
    task = asyncio.ensure_future(board.runner.exporter.export(board.id))
    await until(lambda: board.runner.film_export(board.id) == {"done": 0, "total": 2})
    with pytest.raises(StoryboardError, match="already"):
        await board.runner.exporter.export(board.id)
    await board.runner.cancel(board.id)
    with pytest.raises(RunCancelled):
        await task
    assert last(board, "film_export_error")["error"] == "cancelled"
    assert board.runner.film_export(board.id) is None


async def test_nothing_to_export(board):  # noqa: F811
    _, (a,) = board.scene(shots=1)
    with pytest.raises(StoryboardError, match="no shot of this storyboard"):
        await board.runner.exporter.check(board.id)
    board.take(a)  # its file is gone
    with pytest.raises(StoryboardError, match="missing video files"):
        await board.runner.exporter.check(board.id)


async def test_playback_leaves_out_what_cannot_play(board, filmed):  # noqa: F811
    play = await board.runner.exporter.playback(board.id)
    assert play["shots"] == [] and play["duration_s"] == 0
    assert play["unreadable"] == filmed[:2] and play["not_filmed"] == filmed[2:]


@needs_ffmpeg
async def test_playback_places_each_clip(board, tmp_path):  # noqa: F811
    _, (a, b) = board.scene(shots=2)
    made = []
    for pid, frames in ((a, 41), (b, 24)):
        path = _clip(tmp_path / f"{pid}.mp4", frames, 0x20)
        board.db.save_media(_media(str(path)))
        extra = {"continued_from_video_id": made[0], "geiru_drop": True} if made else {}
        made.append(board.db.create_panel_video(pid, file_path=str(path), **extra))
    play = await board.runner.exporter.playback(board.id)
    one, two = play["shots"]
    assert (one["start_s"], one["end_s"], one["drop_end"]) == (0, 1.0, 17)
    assert (two["start_s"], two["duration_s"], two["continues"]) == (1.0, 1.0, True)
    assert play["duration_s"] == 2.0


# -- One shot again ---------------------------------------------------------------


class Asked:
    """Keeps the prompts of the beats and dialogue calls."""

    def __init__(self, vlm, dialogue="[]"):
        self.beats, self.dialogue = [], []
        self.fail_dialogue = False
        inner = vlm.generate_text

        async def generate_text(*, user_prompt, grammar=None, **kw):
            raw = await inner(user_prompt=user_prompt, grammar=grammar, **kw)
            if vlm.stages[-1] == "dialogue":
                self.dialogue.append(user_prompt)
                if self.fail_dialogue:
                    raise RuntimeError("model died")
                return dialogue
            if grammar == BEATS_GRAMMAR:
                self.beats.append(user_prompt)
            return raw

        vlm.generate_text = generate_text


def spoken(board, pid):  # noqa: F811
    return [d["text"] for b in board.db.list_beats(pid) for d in b["dialog"]]


async def test_a_wish_rewrites_the_shot_and_keeps_the_users_lines(board):  # noqa: F811
    _, (a, b, c) = board.scene()
    beat = board.db.list_beats(b)[0]
    board.db.update_beat(
        beat["id"], dialog=[line("Mine.", board.maya), line("Old.", source="llm")]
    )
    board.take(b)
    others = [board.db.list_beats(p) for p in (a, c)]
    asked = Asked(board.vlm)
    result = await board.runner.rewriter.rewrite_shot(
        board.id, b, "shot", wish="Make it slower"
    )
    prompt = asked.beats[0]
    assert "WHAT THE AUTHOR ASKS FOR\nMake it slower" in prompt
    assert prompt.index("Make it slower") < prompt.index("STORY\n")
    assert "- beat 1 [" in prompt and 'Maya: "Mine."' in prompt
    assert "Old." not in prompt
    assert "Make it slower" in asked.dialogue[0]
    assert board.db.list_beats(b)[0]["action"] == "a1"
    assert spoken(board, b) == ["Mine."]
    assert [board.db.list_beats(p) for p in (a, c)] == others
    assert board.actions([b]) == ["Maya step 1"]
    assert len(board.db.list_panel_videos(b)) == 1
    # A render keeps what the user asked for.
    assert board.db.get_panel(b)["beats_take"] == plan.KEEP_BEATS
    done = last(board, "rewrite_complete")
    assert done["only"] == "shot" and done["beats"] == 1 == result["beats"]

    version = board.tree()["scenes"][0]["plan_version"]["id"]
    board.db.restore_plan_version(version)
    assert board.db.list_beats(b)[0]["action"] == "beat 1"
    assert spoken(board, b) == ["Mine.", "Old."]


@pytest.mark.parametrize("replace", [False, True])
async def test_only_the_lines_are_written_again(board, replace):  # noqa: F811
    _, (a, b, c) = board.scene()
    beat = board.db.list_beats(b)[0]
    mine = line("Mine.", board.maya, "user" if replace else "llm")
    board.db.update_beat(beat["id"], dialog=[mine])
    new = [
        {
            "beat": "B2",
            "speaker": "Maya",
            "voice": None,
            "delivery": None,
            "language": "English",
            "text": "Go home now.",
        }
    ]
    asked = Asked(board.vlm, json.dumps(new))
    await board.runner.rewriter.rewrite_shot(
        board.id, b, "dialogue", wish="Angrier", replace_lines=replace
    )
    assert asked.beats == [] and 'Maya: "Mine."' in asked.dialogue[0]
    assert "Angrier" in asked.dialogue[0]
    assert spoken(board, b) == ["Go home now."]
    assert board.db.list_beats(b)[0]["id"] == beat["id"]


async def test_replaced_lines_go_even_when_nobody_speaks_now(board):  # noqa: F811
    _, (a,) = board.scene(shots=1)
    beat = board.db.list_beats(a)[0]
    board.db.update_beat(beat["id"], dialog=[line("Mine.", board.maya)])
    asked = Asked(board.vlm)
    await board.runner.rewriter.rewrite_shot(
        board.id, a, "dialogue", replace_lines=True
    )
    assert asked.dialogue and spoken(board, a) == []


async def test_beats_without_their_lines_are_marked(board):  # noqa: F811
    _, (a,) = board.scene(shots=1)
    Asked(board.vlm).fail_dialogue = True
    with pytest.raises(RuntimeError):
        await board.runner.rewriter.rewrite_shot(board.id, a, "shot")
    assert last(board, "rewrite_error")["error"] == "model died"
    assert board.shown()[a]["beats_stale"]
    assert not board.runner.active_runs()


async def test_what_writing_a_shot_again_would_cost(board):  # noqa: F811
    _, (a, b) = board.scene(shots=2)
    check = board.runner.rewriter.check_shot
    assert await check(board.id, a, "shot", False) is None
    board.db.update_panel(a, beats_source="user")
    assert "edited" in await check(board.id, a, "shot", False)
    beat = board.db.list_beats(b)[0]
    board.db.update_beat(beat["id"], dialog=[line("Mine.")])
    with pytest.raises(ValueError, match="lines you wrote"):
        await check(board.id, b, "dialogue", False)
    assert await check(board.id, b, "dialogue", True) is None
    # The user's lines are carried over, so they cost nothing.
    assert await check(board.id, b, "shot", False) is None
    with pytest.raises(ValueError, match="not on this storyboard"):
        await check(board.id, 999, "shot", False)


def test_lines_are_carried_to_the_same_moment():
    old = [
        {"duration_s": 4.0, "dialog": [line("One.", 1), line("Model.", 1, "llm")]},
        {"duration_s": 4.0, "dialog": [line("Two.", 2)]},
        {"duration_s": 4.0, "dialog": [line("Three.", 1)]},
    ]
    new = [
        {"duration_s": 3.0, "subject_ids": [who], "dialog": [], "action": "x"}
        for who in (2, 1, 2, 1)
    ]
    room = talk.ShotRoom(beats=new, clip_s=12.0, max_s=15.0)
    fit = talk.carry_lines(old, room)
    assert [[ln["text"] for ln in d] for d in fit.dialog] == [
        [],
        ["One."],
        ["Two."],
        ["Three."],
    ]
    assert talk.carry_lines([{"duration_s": 4.0, "dialog": []}], room) is None


# -- Follow a changed story ---------------------------------------------------------


def changed(board):  # noqa: F811
    tree = plan.annotate_plan(board.tree())
    assert all("story_from" not in s for s in tree["scenes"])
    return [s["story_changed"] for s in tree["scenes"]]


async def test_a_story_edit_marks_the_scenes_until_it_is_taken_back(
    board,  # noqa: F811
):
    board.scene(shots=1)
    board.scene(shots=1)
    board.scene(shots=0)
    edit = board.db.update_storyboard
    edit(board.id, name="Other")
    assert changed(board) == [False] * 3
    edit(board.id, source_text="Maya sells the lamp.")
    assert changed(board) == [True, True, False]
    edit(board.id, source_text="Maya takes the lamp.")
    assert changed(board) == [False] * 3
    other = {**OUTLINE, "arc": [{"beat": "setup", "summary": "other"}]}
    edit(board.id, outline=json.dumps(other))
    assert changed(board) == [True, True, False]
    # Shorter is not another story.
    edit(board.id, outline=json.dumps({**OUTLINE, "duration_target_s": 30}))
    assert changed(board) == [False] * 3


async def test_scenes_follow_the_story_and_keep_what_is_the_users(board):  # noqa: F811
    s1, (a, b) = board.scene(shots=2)
    s2, (c, d) = board.scene(shots=2)
    s3, (e,) = board.scene(shots=1, template_id="any")
    s4, (f,) = board.scene(shots=1, plan_locked=1)
    board.db.update_panel(b, plan_locked=1, plan_source="user")
    take = board.take(a)
    before = order_of(board)
    board.db.update_storyboard(board.id, source_text="Maya sells the lamp.")

    rewriter = board.runner.rewriter
    scenes = {s["scene_id"]: s for s in await rewriter.follow_plan(board.id)}
    assert list(scenes) == [s1, s2, s3, s4]
    assert (scenes[s1]["shots"], scenes[s1]["filmed"]) == (1, 1)
    assert scenes[s1]["kept"] == [{"panel_id": b, "reason": "locked"}]
    assert scenes[s3]["template"] and scenes[s3]["shots"] == 0
    assert board.vlm.stages == []

    await rewriter.rewrite(
        board.id,
        [(s1, None), (s2, None), (s4, None)],
        include_rendered=True,
        follow_story=True,
    )
    assert order_of(board) == before
    assert board.actions([a, b, c, d]) == [
        "New action 1",
        "Maya step 1",
        "New action 1",
        "New action 2",
    ]
    assert [v["id"] for v in board.db.list_panel_videos(a)] == [take]
    assert board.shown()[a]["film"]["state"] == "out_of_date"
    assert board.db.get_scene(s1)["brief"] == "A new brief."
    assert board.db.get_scene(s4)["brief"] == "Maya leaves."
    assert changed(board) == [False, False, True, False]
    first, second = board.vlm.replans[:2]
    assert "Premise, before: Maya takes the lamp." in first
    assert "Premise, now: Maya sells the lamp." in first
    assert "The scene before this one was changed" not in first
    assert "The scene before this one was changed" in second
    done = last(board, "rewrite_complete")
    assert done["follow_story"] and done["ends_differently"] is None

    # Undo brings the old text back, and with it the mark.
    version = board.tree()["scenes"][0]["plan_version"]["id"]
    board.db.restore_plan_version(version)
    assert board.actions([a]) == ["Maya step 0"]
    assert changed(board) == [True, False, True, False]


async def test_an_edit_during_the_run_stays_marked(board):  # noqa: F811
    s1, _ = board.scene(shots=1)
    edit = board.db.update_storyboard
    edit(board.id, source_text="Second.")
    board.vlm.during = lambda: edit(board.id, source_text="Third.")
    await board.runner.rewriter.rewrite(
        board.id, [(s1, None)], include_rendered=True, follow_story=True
    )
    assert changed(board) == [True]
    base = json.loads(board.tree()["scenes"][0]["story_from"])
    assert base["premise"] == "Second."


async def test_shots_that_still_fit_follow_as_they_are(board):  # noqa: F811
    s1, ids = board.scene(shots=2)
    board.vlm.keep, board.vlm.brief = {1, 2}, "Maya leaves."
    board.db.update_storyboard(board.id, source_text="Maya sells the lamp.")
    await board.runner.rewriter.rewrite(
        board.id, [(s1, None)], include_rendered=True, follow_story=True
    )
    assert changed(board) == [False]
    assert board.vlm.stages == ["replan"]


# -- The list -----------------------------------------------------------------------


def test_the_list_shows_what_is_filmed(client):  # noqa: F811
    def board(name):
        body = {"name": name, "target_model": "sd"}
        return client.post("/api/storyboard", json=body).json()["id"]

    first, second = board("Lamp"), board("Empty")
    url = f"/api/storyboard/{first}"
    scene = client.post(f"{url}/scenes", json={"name": "S"}).json()["id"]
    panels = f"/api/storyboard/scenes/{scene}/panels"
    _, b, c = (client.post(panels, json={"action": "x"}).json()["id"] for _ in range(3))
    for pid in (b, c):
        client.db.save_media(_media(f"/clips/{pid}.mp4"))
        client.db.create_panel_video(pid, file_path=f"/clips/{pid}.mp4")
    with client.db._get_connection() as conn:
        conn.execute("UPDATE storyboards SET updated_at = '2020-01-01 00:00:00'")
        conn.execute(
            "UPDATE panels SET updated_at = '2030-01-01 00:00:00' WHERE id = ?", (c,)
        )
        conn.commit()
    cards = client.get("/api/storyboard").json()
    # The last edited first, whatever was edited on it.
    assert [card["id"] for card in cards] == [first, second]
    lamp, empty = cards
    assert (lamp["shots"], lamp["filmed"], lamp["out_of_date"]) == (3, 2, 2)
    assert lamp["edited_at"] == "2030-01-01 00:00:00"
    clips = client.get(url).json()["scenes"][0]["panels"][1]["videos"]
    assert lamp["cover"] == clips[0]["file_path"]
    assert (empty["shots"], empty["filmed"], empty["cover"]) == (0, 0, None)


# -- Routes -----------------------------------------------------------------------


def test_routes(client):  # noqa: F811
    sid = client.post(
        "/api/storyboard", json={"name": "Lamp", "target_model": "sd"}
    ).json()["id"]
    url = f"/api/storyboard/{sid}"
    scenes = [
        client.post(f"{url}/scenes", json={"name": n, "sort_order": i}).json()["id"]
        for i, n in enumerate("ST")
    ]
    a, b, c = (
        client.post(
            f"/api/storyboard/scenes/{scene}/panels", json={"action": "x"}
        ).json()["id"]
        for scene in (scenes[0], scenes[0], scenes[1])
    )

    def send(*order):
        return client.post(
            f"{url}/order",
            json={"scenes": [{"id": s, "panel_ids": p} for s, p in order]},
        )

    assert send((scenes[1], [c, a]), (scenes[0], [b])).status_code == 200
    tree = client.get(url).json()
    assert [[p["id"] for p in s["panels"]] for s in tree["scenes"]] == [[c, a], [b]]
    assert tree["film_export"] is None
    r = send((scenes[1], [c]), (scenes[0], [b]))
    assert r.status_code == 409 and r.json()["detail"]["code"] == "board_changed"
    r = client.post("/api/storyboard/999/order", json={"scenes": []})
    assert r.status_code == 404

    client.db.save_media(_media("/clips/a.mp4"))
    client.db.create_panel_video(a, file_path="/clips/a.mp4")
    clip = client.get(url).json()["scenes"][0]["panels"][1]["videos"][0]["file_path"]
    find = "/api/storyboard/clip-owner"
    owner = client.post(find, json={"file_path": clip}).json()["owner"]
    assert (owner["storyboard_id"], owner["name"]) == (sid, "Lamp")
    assert (owner["panel_id"], owner["number"]) == (a, 2)
    assert client.post(find, json={"file_path": "/no.mp4"}).json() == {"owner": None}

    play = client.get(f"{url}/playback").json()
    assert play["unreadable"] == [a] and play["not_filmed"] == [c, b]
    assert client.get("/api/storyboard/999/playback").status_code == 404
    assert client.post(f"{url}/export-film").status_code == 400
    assert client.post("/api/storyboard/999/export-film").status_code == 404

    again = f"{url}/rewrite"
    for body in (
        {"panel_id": a, "wish": "x"},
        {"scene_id": scenes[0], "only": "shot"},
        {"panel_id": a, "only": "other"},
        {"panel_id": a, "only": "shot", "wish": "x" * 2001},
    ):
        assert client.post(again, json=body).status_code == 422
    r = client.post(again, json={"panel_id": a, "only": "shot"})
    assert r.status_code == 400 and "outline" in r.json()["detail"]
    assert client.get(f"{url}/follow-story").status_code == 400
    client.db.update_storyboard(sid, outline=json.dumps(OUTLINE))
    assert client.get(f"{url}/follow-story").json() == {"scenes": []}
    r = client.post(f"{url}/follow-story", json={})
    assert r.status_code == 400 and "No scene" in r.json()["detail"]
    client.patch(url, json={"source_text": "Another story."})
    found = client.get(f"{url}/follow-story").json()["scenes"]
    assert [s["scene_id"] for s in found] == [scenes[1], scenes[0]]
    client.db.replace_panel_beats(a, [{"action": "x", "duration_s": 4.0}])
    client.db.update_panel(a, beats_source="user")
    r = client.post(again, json={"panel_id": a, "only": "shot"})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "confirm_required"

    started = []

    class Rewriter:
        def __init__(self, real):
            self.real = real

        def __getattr__(self, name):
            return getattr(self.real, name)

        async def rewrite_shot(self, *args, **kw):
            started.append((args, kw))

        async def rewrite(self, *args, **kw):
            started.append((args, kw))

    from backend.api import storyboard as api

    runner = api.get_storyboard_runner()
    real, runner.rewriter = runner.rewriter, Rewriter(runner.rewriter)
    try:
        body = {"panel_id": a, "only": "shot", "wish": " slower ", "confirm": True}
        assert client.post(again, json=body).status_code == 202
        r = client.post(f"{url}/follow-story", json={"scene_ids": [scenes[0]]})
        assert r.status_code == 202
    finally:
        runner.rewriter = real
    assert started == [
        ((sid, a, "shot"), {"wish": "slower", "replace_lines": False}),
        (
            (sid, [(scenes[0], None)]),
            {"include_rendered": True, "follow_story": True},
        ),
    ]


# -- The Story page -----------------------------------------------------------------


async def test_a_story_edit_can_be_undone_until_a_scene_follows(board):  # noqa: F811
    s1, _ = board.scene(shots=1)
    s2, _ = board.scene(shots=1)
    edit = board.db.update_storyboard

    def undo():
        return plan.annotate_plan(board.tree())["story_undo"]

    was = board.tree()
    assert not undo()
    edit(board.id, source_text="Second.")
    edit(board.id, outline=json.dumps({**OUTLINE, "tone": "grim"}))
    assert undo()
    kept = json.loads(board.tree()["story_before"])
    assert kept == {k: was[k] for k in ("source_text", "outline")}
    edit(board.id, **kept)
    assert not undo() and changed(board) == [False, False]

    # One scene is left as it is: the mark goes, and so does the way back.
    edit(board.id, source_text="Third.")
    await board.runner.rewriter.leave_scenes(board.id, [s1])
    assert changed(board) == [False, True] and not undo()
    assert board.vlm.stages == []
    # The next edit starts anew.
    edit(board.id, source_text="Fourth.")
    assert json.loads(board.tree()["story_before"])["source_text"] == "Third."
    with pytest.raises(ValueError):
        await board.runner.rewriter.leave_scenes(board.id, [s2, 999])
    assert changed(board) == [True, True]


async def test_rebuilding_says_everything_it_deletes(board):  # noqa: F811
    from metascan.core.storyboard_runner import ConfirmRequiredError

    _, (a, _b) = board.scene(shots=2)
    board.take(a)
    with pytest.raises(ConfirmRequiredError) as e:
        await board.runner.check_compose_gates(
            board.id, story.STAGES, None, None, False
        )
    assert "1 scene and 2 shots" in str(e.value)
    assert "1 clip will move to the trash" in str(e.value)


def test_a_new_storyboard_gets_a_workflow(client):  # noqa: F811
    def new():
        body = {"name": "Untitled", "target_model": "sd"}
        sid = client.post("/api/storyboard", json=body).json()["id"]
        return client.db.get_storyboard(sid)

    first = new()
    assert (first["video_target"], first["video_mode"]) == ("minimax", "ref2va")
    assert first["video_preset_id"] is None

    def preset(kind, mode=None):
        name = f"{kind} {mode}"
        return client.db.create_workflow_preset(name, kind, "{}", "{}", None, mode)

    tagged = preset("ref2v", "ref2va")
    preset("ref2v")
    preset("ref2v", "t2va")
    preset("t2i")
    assert new()["video_preset_id"] == tagged
    assert client.db.get_storyboard(first["id"])["video_preset_id"] == tagged


def test_undo_story_and_leave_scenes_routes(client):  # noqa: F811
    body = {"name": "B", "target_model": "sd"}
    sid = client.post("/api/storyboard", json=body).json()["id"]
    url = f"/api/storyboard/{sid}"
    client.db.update_storyboard(sid, source_text="One.", outline=json.dumps(OUTLINE))
    scene = client.post(f"{url}/scenes", json={"name": "S"}).json()["id"]
    client.post(f"/api/storyboard/scenes/{scene}/panels", json={"action": "x"})
    assert client.post(f"{url}/undo-story").status_code == 409
    client.patch(url, json={"source_text": "Two."})
    tree = client.get(url).json()
    assert tree["story_undo"] and "story_before" not in tree
    assert client.post(f"{url}/undo-story").status_code == 200
    tree = client.get(url).json()
    assert tree["source_text"] == "One." and not tree["story_undo"]
    client.patch(url, json={"source_text": "Two."})
    leave = f"{url}/leave-scenes"
    assert client.post(leave, json={"scene_ids": [999]}).status_code == 400
    assert client.post(leave, json={"scene_ids": [scene]}).status_code == 200
    assert not client.get(url).json()["scenes"][0]["story_changed"]
    assert client.post("/api/storyboard/9999/undo-story").status_code == 404


async def test_stop_ends_the_writing(board):  # noqa: F811
    s1, _ = board.scene(shots=1)
    s2, (kept,) = board.scene(shots=1)
    board.db.update_storyboard(board.id, source_text="Second.")
    runner = board.runner
    tasks = []

    def stop():
        tasks.append(asyncio.ensure_future(runner.cancel(board.id)))

    board.vlm.during = stop
    real = board.vlm.generate_text

    async def slow(**kw):
        out = await real(**kw)
        await asyncio.gather(*tasks)
        return out

    board.vlm.generate_text = slow
    with pytest.raises(RunCancelled):
        await runner.rewriter.rewrite(
            board.id, [(s1, None), (s2, None)], include_rendered=True, follow_story=True
        )
    assert board.actions([kept]) == ["Maya step 0"]
    assert last(board, "rewrite_error")["error"] == "cancelled"
