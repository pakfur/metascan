"""The film plan and the story context: what each writing call is told.

The fake model's texts are markers that occur nowhere else, so a prompt that
holds one was given that part of the story.
"""

import asyncio
import json
import re
from datetime import datetime
from pathlib import Path

import pytest

from metascan.core import ref_describe
from metascan.core import storyboard_context as context
from metascan.core import storyboard_dialogue as talk
from metascan.core import storyboard_plan as plan
from metascan.core import storyboard_story as story
from metascan.core.database_sqlite import DatabaseManager
from metascan.core.media import Media
from metascan.core.storyboard_runner import StoryboardRunner
from metascan.core.vlm_client import VlmError
from tests.test_storyboard_compose import BEATS

ASKS = "Maya asks for it"

PREMISE = "PREMISE-MARK: Maya wants her boat back."
ARC = [
    {"beat": "setup", "summary": "ARC-START"},
    {"beat": "turn", "summary": "ARC-TURN"},
    {"beat": "resolution", "summary": "ARC-END"},
]
STAGES = ["setup", "setup", "turn", "turn", "resolution", "resolution"]
WORDS = "amber bridge copper dragon ember falcon".split()
ACTS = (WORDS + "garnet harbor island jacket kettle lantern".split()) * 2


def _planned(n=6, **over):
    shots = [
        {
            "stage": STAGES[i % 6] if i != 3 else "resolution",
            "happens": f"HAPPENS{i} {WORDS[i % 6]} arrives beside Maya",
            "because": f"BECAUSE{i}" if i else None,
            "changes": f"CHANGES{i}",
            "talk": f"TALK{i}",
            "seconds": 6 + i,
        }
        for i in range(n)
    ]
    return [{**s, **over} for s in shots]


OUTLINE = {
    "logline": "L",
    "tone": "T",
    "pacing": "standard",
    "subjects": [{"name": "Maya", "description": "LOOKS-MAYA", "voice": "VOICE-MAYA"}],
    "people": [
        {
            "name": "Maya",
            "role": "ROLE-MAYA",
            "wants": "WANTS-MAYA",
            "manner": "MANNER-MAYA",
        }
    ],
    "speech": "SPEECH-MARK",
    "arc": ARC,
    "shots": _planned(),
}
SCENES = [
    {"name": f"Place{i}", "first_shot": n, "brief": f"BRIEF{i}", "function": "reveal"}
    | {"charge_in": a, "charge_out": b}
    for i, (n, a, b) in enumerate([(1, -2, -1), (3, -1, 4), (5, 4, 3)])
]


class Vlm:
    """Answers each stage in its own shape and keeps what it was asked."""

    model_id = "qwen3vl-30b-a3b"

    def __init__(self, outline=OUTLINE, scenes=SCENES):
        self.outline, self.scenes = outline, scenes
        self.asked = {k: [] for k in ("outline", "scenes", "shots", "beats", "talk")}
        self.written = 0
        self.pictures = []
        self.blind = False
        self.running = self.most = 0

    async def ensure_started(self, model_id):
        pass

    async def generate_text(self, *, system_prompt, user_prompt, grammar, **kw):
        if grammar == ref_describe.SUBJECT_DESCRIBE_GRAMMAR:
            self.pictures.append(kw["image_paths"])
            if self.blind:
                raise VlmError("cannot see")
            return json.dumps({"description": "SEEN-LOOKS", "voice": "SEEN-VOICE"})
        kind = {
            story.STORY_OUTLINE_SYSTEM: "outline",
            story.STORY_SCENES_SYSTEM: "scenes",
            story.STORY_SHOTS_SYSTEM: "shots",
            story.STORY_BEATS_SYSTEM: "beats",
            talk.STORY_DIALOGUE_SYSTEM: "talk",
        }[system_prompt]
        self.asked[kind].append(user_prompt)
        if kind == "outline":
            return json.dumps(self.outline)
        if kind == "scenes":
            return json.dumps(self.scenes)
        if kind == "beats":
            return json.dumps([{**BEATS[0], "exchange": ASKS}, *BEATS[1:]])
        if kind == "talk":
            n = len(self.asked["talk"])
            labels = re.findall(r"  (B\d+) \[room[^\n]*\n    Exchange", user_prompt)
            assert labels
            line = {"speaker": "Maya", "text": f"LINE{n}"}
            return json.dumps([{"beat": x, **line} for x in labels])
        self.running += 1
        self.most = max(self.most, self.running)
        await asyncio.sleep(0)
        self.running -= 1
        wanted = 1 + int(re.search(r"ws shot\)\{(?:0,)?(\d+)\}", grammar).group(1))
        out = []
        for _ in range(wanted):
            i = self.written
            self.written += 1
            out.append(
                {
                    "action": f"ACTION{i} {ACTS[i % 12]} moves",
                    "subtext": f"SUBTEXT{i}",
                    "end_state": f"END{i}",
                }
            )
        return json.dumps(out)


@pytest.fixture
def db(tmp_path):
    return DatabaseManager(tmp_path / "t.db")


@pytest.fixture
def board(db):
    sb = db.create_storyboard(
        name="B", target_model="sd", architecture="t2i", base_seed=1
    )
    db.update_storyboard(sb, source_text=PREMISE, video_target="minimax")
    return sb


def _runner(db, tmp_path, vlm):
    return StoryboardRunner(
        db=db, comfy=None, get_vlm=lambda: vlm, output_root=tmp_path
    )


def _compose(db, tmp_path, vlm, board, **kw):
    runner = _runner(db, tmp_path, vlm)
    events = []
    runner.on_event(lambda ch, ev, d: events.append((ev, d)))
    asyncio.run(runner.compose_story(board, **kw))
    return [d for ev, d in events if ev == "story_stage_complete"]


def _all_panels(tree):
    return [p for s in tree["scenes"] for p in s["panels"]]


# -- who is told what ---------------------------------------------------------

EVERYWHERE = ["PREMISE-MARK", "ARC-START", "ARC-TURN", "ARC-END", "SPEECH-MARK"]
PEOPLE = ["LOOKS-MAYA", "VOICE-MAYA", "ROLE-MAYA", "WANTS-MAYA", "MANNER-MAYA"]


def test_every_call_is_told_the_story_around_it(db, tmp_path, board):
    vlm = Vlm()
    _compose(db, tmp_path, vlm, board)
    shots, beats, lines = vlm.asked["shots"], vlm.asked["beats"], vlm.asked["talk"]
    assert (len(shots), len(beats), len(lines)) == (3, 6, 3)
    for prompt in [*shots, *beats, *lines]:
        for mark in EVERYWHERE + PEOPLE:
            assert mark in prompt, mark

    # Scene 2's shots: the real ones before, their own plan, what is next.
    assert "ACTION0" in shots[1] and "ACTION1" in shots[1] and "END1" in shots[1]
    assert "HAPPENS2" in shots[1] and "BECAUSE3" in shots[1] and "TALK2" in shots[1]
    assert "HAPPENS4" in shots[1] and "BRIEF2" in shots[1]
    assert "HAPPENS5" not in shots[1] and "HAPPENS0" not in shots[1]
    assert "this is where the film ends" in shots[2]

    # Shot 4 of 6: everything before it, why it happens, the shot after it.
    fourth = next(p for p in beats if "Shot: ACTION3" in p)
    for mark in ("ACTION0", "ACTION1", "ACTION2", "BECAUSE3", "CHANGES3", "TALK3"):
        assert mark in fourth, mark
    assert "ACTION4" in fourth and "BRIEF2" in fourth and "ACTION5" not in fourth
    assert "BECAUSE4" not in fourth
    assert "ACTION3" in next(p for p in beats if "Shot: ACTION2" in p)

    # Dialogue: what happened and was said before, and the scene after.
    assert "ACTION0" in lines[1] and 'Maya: "LINE1"' in lines[1]
    assert "TALK2" in lines[1] and "ACTION4" in lines[1]
    assert "nothing yet" in lines[0] and "LINE" not in lines[0]


def test_a_rewrite_is_told_the_story_but_not_the_old_plan(db, tmp_path, board):
    _compose(db, tmp_path, Vlm(), board)
    tree = db.get_storyboard_tree(board)
    text = plan.build_replan_user_prompt(tree, tree["scenes"][2], [1, 2])
    for mark in EVERYWHERE + PEOPLE + ["ACTION0", "ACTION3"]:
        assert mark in text, mark
    assert "HAPPENS" not in text and "BECAUSE" not in text


# -- the plan -------------------------------------------------------------------


def test_the_film_follows_the_plan(db, tmp_path, board):
    vlm = Vlm()
    _compose(db, tmp_path, vlm, board)
    tree = db.get_storyboard_tree(board)
    outline = json.loads(tree["outline"])
    assert outline["duration_target_s"] == sum(range(6, 12))
    assert [len(s["panels"]) for s in tree["scenes"]] == [2, 2, 2]
    assert [s["arc_beats"] for s in tree["scenes"]] == [
        ["setup"],
        ["turn", "resolution"],
        ["resolution"],
    ]
    panels = _all_panels(tree)
    assert [p["is_turn"] for p in panels] == [0, 0, 1, 0, 0, 0]
    assert [p["story_shot"]["because"] for p in panels[1:]] == [
        f"BECAUSE{i}" for i in range(1, 6)
    ]
    assert vlm.most == 1  # scenes one after another
    assert len(vlm.asked["outline"]) == len(vlm.asked["scenes"]) == 1  # no retry


@pytest.mark.parametrize(
    "scale, count, expected",
    [
        ("short", None, "{3,5}"),
        ("standard", None, "{7,11}"),
        ("extended", None, "{15,23}"),
        ("short", 9, "{8,8}"),
        ("standard", 99, "{23,23}"),
        ("standard", 1, "{1,1}"),
    ],
)
def test_the_number_of_shots_is_in_the_grammar(scale, count, expected):
    grammar = story.outline_grammar(scale, count)
    assert f'shots ::= "[" ws shot (ws "," ws shot){expected} ws "]"' in grammar
    lo, hi = story.plan_range(scale, count)
    prompt = story.build_outline_user_prompt("p", [], scale, count)
    said = f"exactly {lo} shots" if lo == hi else f"between {lo} and {hi} shots"
    assert said in prompt


def test_the_users_number_decides_over_the_length():
    assert story.scale_of("extended", 5) == "short"
    assert story.scale_of("short", 12) == "standard"
    assert story.scale_of("short", 20) == "extended"
    assert story.scale_of("short") == "short"
    assert story.scale_of("odd") == "standard"


def test_a_renamed_person_keeps_their_role(db, tmp_path, board):
    _compose(db, tmp_path, Vlm(), board, stages=("outline",))
    (maya,) = db.get_storyboard_tree(board)["subjects"]
    db.update_subject(maya["id"], name="Mara")
    db.update_subject(maya["id"], name="Mara", description="new")
    outline = context.outline_of(db.get_storyboard_tree(board))
    assert outline["people"][0]["name"] == "Mara"
    assert outline["people"][0]["wants"] == "WANTS-MAYA"
    assert outline["shots"] == story.settle_plan(OUTLINE, 15.0)["shots"]


def test_grammars_name_no_missing_rule():
    for grammar in (
        story.outline_grammar("short", 5),
        story.scenes_grammar(planned=9),
        story.scenes_grammar(),
        story.shots_grammar(planned=3),
        story.shots_grammar(),
    ):
        rules = set(re.findall(r"^([a-z]+) ::=", grammar, re.M))
        bare = re.sub(
            r'"(?:[^"\\]|\\.)*"|\[(?:[^\]\\]|\\.)*\]|\{[\d,]+\}', " ", grammar
        )
        assert set(re.findall(r"[a-z]+", bare)) <= rules


def test_lengths_and_the_turn_are_settled_in_code():
    shots = _planned(3, stage="turn", seconds=40.0)
    shots[0]["seconds"] = 1.0
    out = story.settle_plan({"shots": shots, "duration_target_s": 90.0}, 15.0)
    assert [s["seconds"] for s in out["shots"]] == [5.0, 15.0, 15.0]
    assert out["duration_target_s"] == 35.0
    assert [s["stage"] for s in out["shots"]] == ["turn", "climax", "climax"]
    assert story.settle_plan({"duration_target_s": 60}, 15.0) == {
        "duration_target_s": 60
    }


@pytest.mark.parametrize(
    "starts, sizes",
    [
        ([1, 3, 5], [2, 2, 2]),
        ([2, 2, 9, 4], [1, 2, 3]),
        ([None], [6]),
        ([1, 6], [5, 1]),
    ],
)
def test_every_planned_shot_lands_in_one_scene(starts, sizes):
    planned = _planned()
    scenes = [{"name": f"S{i}", "first_shot": n} for i, n in enumerate(starts)]
    got = story.assign_shots(scenes, planned)
    assert [len(s["story_shots"]) for s in got] == sizes
    assert [x for s in got for x in s["story_shots"]] == planned
    ok = starts in ([1, 3, 5], [1, 6])
    assert (story.lint_scene_shots(scenes, 6) == []) is ok


def test_plan_checks_name_what_is_wrong():
    def outline(shots):
        return {"arc": ARC, "shots": shots, "subjects": []}

    good = _planned()
    assert story.lint_plan(outline(good)) == []
    assert story.lint_plan({"arc": ARC}) == []  # an outline without a plan

    def broken(i, **over):
        return story.lint_plan(
            outline([{**s, **(over if j == i else {})} for j, s in enumerate(good)])
        )

    assert "shot 2 has no because" in broken(1, because=None)[0]
    assert "shot 3 has no changes" in broken(2, changes=None)[0]
    assert "only repeat what happens" in broken(2, changes=good[2]["happens"])[0]
    assert "repeats an action" in broken(4, happens=good[1]["happens"])[0]
    assert "exactly one shot must have the stage turn" in broken(0, stage="turn")[0]
    assert "film stops before its story" in broken(5, stage="setup")[0]


def test_a_cast_member_nobody_planned_is_a_warning(db, tmp_path, board):
    db.create_subject(board, name="Tomas", description="a tall man")
    db.create_subject(board, name="Pier", description="x", subject_type="location")
    vlm = Vlm()
    done = _compose(db, tmp_path, vlm, board, stages=("outline",))
    assert done[0]["notes"] == ["Tomas is in none of the planned shots."]
    assert done[0]["warnings"] == []
    assert len(vlm.asked["outline"]) == 1


def test_a_long_scene_is_written_in_parts(db, tmp_path, board):
    shots = [
        {**s, "stage": "setup"} for s in _planned(10)
    ]  # one scene, no turn to place
    for i, s in enumerate(shots):
        s["happens"] = f"HAPPENS{i} " + " ".join(f"{chr(97 + i) * 5}{k}" for k in "xyz")
    outline = {**OUTLINE, "arc": ARC[:1], "shots": shots}
    vlm = Vlm(outline, SCENES[:1])
    _compose(db, tmp_path, vlm, board, stages=("outline", "scenes", "shots"))
    first, second = vlm.asked["shots"][0], vlm.asked["shots"][-1]
    assert "planned shots: 1, 2, 3, 4, 5, 6, 7, 8." in first
    assert "planned shots: 9, 10." in second and "ACTION7" in second
    panels = _all_panels(db.get_storyboard_tree(board))
    assert [p["story_shot"]["happens"].split()[0] for p in panels] == [
        f"HAPPENS{i}" for i in range(10)
    ]


def test_too_few_shots_is_an_error():
    raw = json.dumps([{"action": "a", "subtext": "b", "end_state": "c"}])
    with pytest.raises(story.StoryError):
        story.validate_shots_response(raw, _planned(2))


def test_a_short_shot_gets_fewer_beats():
    table = story.pacing_guidance("propulsive", 15.0)
    short = story.beat_guidance(table, 5.0)
    assert (short["beats_min"], short["beats_max"]) == (2.0, 2.0)
    assert story.beat_guidance(table, 12.0)["beats_max"] == 4.0
    assert story.beat_guidance(table, 15.0) == table


# -- the plan after an edit --------------------------------------------------------


def test_a_changed_shot_loses_its_reasons_and_undo_brings_them_back(
    db, tmp_path, board
):
    _compose(db, tmp_path, Vlm(), board)
    scene = db.get_storyboard_tree(board)["scenes"][1]
    a, b = scene["panels"]
    version = db.save_plan_version(scene["id"], "rewrite")
    db.update_panel(a["id"], action=a["action"], duration_s=9)
    assert db.get_panel(a["id"])["story_shot"]  # the text is the same
    db.update_panel(a["id"], action="Maya sits down")
    assert db.get_panel(a["id"])["story_shot"] is None
    before = plan.plan_of(b)
    db.apply_plan(
        scene["id"], shots={b["id"]: (before, {**before, "action": "n"})}, followed={}
    )
    assert db.get_panel(b["id"])["story_shot"] is None
    db.restore_plan_version(version)
    assert db.get_panel(a["id"])["story_shot"] == a["story_shot"]
    assert db.get_panel(b["id"])["story_shot"] == b["story_shot"]


def test_a_version_from_before_the_plan_can_be_restored(db, tmp_path, board):
    _compose(db, tmp_path, Vlm(), board)
    scene = db.get_storyboard_tree(board)["scenes"][0]
    version = db.save_plan_version(scene["id"], "rewrite")
    with db.lock, db._get_connection() as conn:
        row = conn.execute("SELECT data FROM plan_versions").fetchone()
        data = json.loads(row["data"])
        for panel in data["panels"]:
            del panel["story_shot"]
        conn.execute("UPDATE plan_versions SET data = ?", (json.dumps(data),))
        conn.commit()
    assert len(db.restore_plan_version(version)["restored"]) == 2


def test_rebuilding_a_scene_keeps_its_plan(db, tmp_path, board):
    _compose(db, tmp_path, Vlm(), board)
    scene = db.get_storyboard_tree(board)["scenes"][1]
    db.update_panel(scene["panels"][1]["id"], action="Maya sits down", duration_s=9)
    vlm = Vlm()
    vlm.written = 100
    _compose(
        db,
        tmp_path,
        vlm,
        board,
        stages=("shots",),
        scene_ids=[scene["id"]],
        confirm=True,
    )
    (prompt,) = vlm.asked["shots"]
    assert "HAPPENS2" in prompt and "9 s] Maya sits down" in prompt
    now = db.get_storyboard_tree(board)["scenes"][1]
    assert [p["duration_s"] for p in now["panels"]] == [8.0, 9.0]


def test_scenes_rebuilt_together_do_not_read_each_others_old_shots(db, tmp_path, board):
    _compose(db, tmp_path, Vlm(), board)
    vlm = Vlm()
    vlm.written = 100
    _compose(db, tmp_path, vlm, board, stages=("shots",), confirm=True)
    first, second, _ = vlm.asked["shots"]
    assert "ACTION" not in first and "HAPPENS2" in first
    assert "ACTION101" in second and "ACTION1 " not in second


def test_merged_scenes_keep_a_plan_only_when_it_is_whole(db, tmp_path, board):
    _compose(db, tmp_path, Vlm(), board, stages=("outline", "scenes"))
    a, b, c = (s["id"] for s in db.get_storyboard_tree(board)["scenes"])
    db.merge_scenes([a, b])
    assert len(db.get_scene(a)["story_shots"]) == 4
    extra = db.create_scene(board, name="Mine", sort_order=9)
    db.merge_scenes([c, extra])
    assert db.get_scene(c)["story_shots"] == []


def test_a_scene_without_a_plan_is_written_with_the_context(db, tmp_path, board):
    _compose(db, tmp_path, Vlm(), board)
    extra = db.create_scene(board, name="Mine", sort_order=9, brief="MY-BRIEF")
    vlm = Vlm()
    vlm.written = 102
    _compose(db, tmp_path, vlm, board, stages=("shots",), scene_ids=[extra])
    (prompt,) = vlm.asked["shots"]
    assert "Produce between" in prompt and "PLANNED SHOTS" not in prompt
    assert "ACTION5" in prompt and "ARC-END" in prompt and "MY-BRIEF" in prompt


# -- what is out of date --------------------------------------------------------------


def test_people_and_speech_are_part_of_the_story_but_outdate_no_shot(
    db, tmp_path, board
):
    _compose(db, tmp_path, Vlm(), board)
    before = db.get_storyboard_tree(board)
    hashes = [
        (plan.beats_hash(before, s, p), plan.video_hash(before, s, p))
        for s in before["scenes"]
        for p in s["panels"]
    ]
    outline = json.loads(before["outline"])
    outline["people"][0]["wants"] = "to sell it"
    db.update_storyboard(board, outline=json.dumps(outline))
    now = db.get_storyboard_tree(board)
    assert all(s["story_from"] for s in now["scenes"])
    assert hashes == [
        (plan.beats_hash(now, s, p), plan.video_hash(now, s, p))
        for s in now["scenes"]
        for p in s["panels"]
    ]
    text = plan.build_replan_user_prompt(now, now["scenes"][0], [1], follow_story=True)
    assert "People, before: Maya: ROLE-MAYA, WANTS-MAYA" in text
    # The next shot is only context: changing it leaves this one alone.
    panels = _all_panels(now)
    db.update_panel(panels[1]["id"], action="Maya sits down")
    later = db.get_storyboard_tree(board)
    first = later["scenes"][0]
    assert plan.beats_hash(later, first, first["panels"][0]) == hashes[0][0]


def test_an_older_outline_reads_as_it_did():
    told = plan.story_of({"outline": json.dumps({"logline": "L", "arc": ARC})})
    assert set(told) == {"premise", "logline", "tone", "arc"}


# -- the budget ---------------------------------------------------------------------


def _long_board(words):
    panels = [
        {"id": i, "action": f"SHOT{i} walks. TAIL{i} " + "word " * words, "beats": []}
        for i in range(12)
    ]
    looks = "LOOKS {} is tall. " + "cloth " * 200 + "HEM{}"
    return {
        "source_text": PREMISE + " more" * 400,
        "outline": json.dumps(OUTLINE),
        "subjects": [
            {"name": n, "description": looks.format(n, n)} for n in ("Maya", "Tom")
        ],
        "scenes": [{"id": 1, "name": "S", "panels": panels}],
    }


def test_over_budget_the_least_needed_goes_first():
    tree = _long_board(120)
    scene = tree["scenes"][0]
    spoken = {i: [f'Maya: "SAID{i}"'] for i in range(12)}
    told = context.tell(
        tree, scene, before=10, after=11, spoken=spoken, about="Maya waits"
    )
    assert "TAIL0" not in told.so_far and "SHOT0" in told.so_far
    assert "TAIL9" in told.so_far and "SAID9" in told.so_far  # the shot before
    assert "TAIL11" in told.next
    assert "HEM" + "Maya" in told.people
    for mark in ("PREMISE-MARK", "ARC-END"):
        assert mark in told.story

    huge = _long_board(1600)
    told = context.tell(huge, huge["scenes"][0], before=10, after=11, spoken=spoken)
    assert told.so_far.startswith("(the start is left out)")
    assert "TAIL9" in told.so_far and "TAIL11" in told.next
    assert "HEMTom" not in told.people and "LOOKS Tom is tall." in told.people


def test_within_budget_nothing_is_cut():
    tree = _long_board(2)
    tree["source_text"] = PREMISE
    for s in tree["subjects"]:
        s["description"] = "short"
    told = context.tell(tree, tree["scenes"][0], before=11, after=12)
    assert all(f"TAIL{i}" in told.so_far for i in range(11))
    assert "film ends" in told.next


# -- pictures without a description -----------------------------------------------------


@pytest.fixture
def pictured(db, board):
    path = "/pics/ines.png"
    now = datetime.now()
    db.save_media(
        Media(
            file_path=Path(path),
            file_size=1,
            width=8,
            height=8,
            format="png",
            created_at=now,
            modified_at=now,
        )
    )

    def add(name, **over):
        fields = {"description": "", "reference_path": path, **over}
        return db.create_subject(board, name=name, **fields)

    return add


def test_a_picture_is_described_before_the_story_is_written(
    db, tmp_path, board, pictured
):
    ines = pictured("Ines")
    mine = pictured("Mine", description="MY TEXT")
    room = pictured("Room", subject_type="location")
    voiced = pictured("Voiced", voice="MY VOICE")
    bare = db.create_subject(board, name="Bare", description="")
    vlm = Vlm()
    done = _compose(db, tmp_path, vlm, board, stages=("outline",))
    now = {s["id"]: s for s in db.get_storyboard_tree(board)["subjects"]}
    assert len(vlm.pictures) == 3
    assert (now[ines]["description"], now[ines]["voice"]) == (
        "SEEN-LOOKS",
        "SEEN-VOICE",
    )
    assert now[mine]["description"] == "MY TEXT" and not now[mine]["voice"]
    assert now[room]["description"] == "SEEN-LOOKS" and not now[room]["voice"]
    assert now[voiced]["voice"] == "MY VOICE"
    assert now[bare]["description"] == ""
    assert "- Ines: SEEN-LOOKS" in vlm.asked["outline"][0]
    filled = done[0]["described"]
    assert [d["id"] for d in filled] == [ines, room, voiced]
    assert [("voice" in d) for d in filled] == [True, False, False]


def test_a_picture_that_cannot_be_described_stops_nothing(
    db, tmp_path, board, pictured
):
    ines = pictured("Ines")
    vlm = Vlm()
    vlm.blind = True
    done = _compose(db, tmp_path, vlm, board, stages=("outline",))
    assert done[0]["described"] == []
    assert "The picture of Ines was not described." in done[0]["notes"]
    assert db.get_subject(ines)["description"] == ""
    assert db.get_storyboard_tree(board)["outline"]


def test_a_description_typed_meanwhile_stays(db, tmp_path, board, pictured):
    ines = pictured("Ines")

    class Typed(Vlm):
        async def generate_text(self, **kw):
            if "image_paths" in kw:
                db.update_subject(ines, description="TYPED")
            return await super().generate_text(**kw)

    done = _compose(db, tmp_path, Typed(), board, stages=("outline",))
    assert db.get_subject(ines)["description"] == "TYPED"
    assert done[0]["described"] == []
