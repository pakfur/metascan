"""The dialogue stage: fitting, sources, checks and the runner's stage."""

import asyncio
import json
import re

import pytest

from metascan.core import clip_joins as joins
from metascan.core import storyboard_dialogue as talk
from metascan.core import storyboard_story as story
from metascan.core.database_sqlite import DatabaseManager
from metascan.core.storyboard_runner import (
    ConfirmRequiredError,
    OneShot,
    StoryboardError,
    StoryboardRunner,
)
from metascan.core.storyboard_wording import is_spoken

pytestmark = pytest.mark.asyncio


def line(text, sid=1, source="llm", **kw):
    return {
        "subject_id": sid,
        "voice": None,
        "delivery": None,
        "language": "English",
        "text": text,
        "source": source,
        **kw,
    }


def words(n):
    return " ".join(["word"] * n)


def beat(seconds, cast=(1,), dialog=()):
    return {
        "duration_s": seconds,
        "subject_ids": list(cast),
        "dialog": list(dialog),
        "action": "a",
    }


def room(beats, max_s=15.0, clip_s=None):
    total = sum(b["duration_s"] for b in beats)
    return talk.ShotRoom(beats, clip_s if clip_s is not None else total, max_s)


def texts(fit):
    return [[ln["text"] for ln in d] for d in fit.dialog]


# -- fitting ------------------------------------------------------------------


async def test_line_that_fits_stays():
    fit = talk.fit_shot(room([beat(4), beat(4)]), {0: [line(words(10))]})
    assert texts(fit) == [[words(10)], []]
    assert fit.durations == [4, 4] and not fit.problems


async def test_overflow_moves_to_a_later_beat_with_room():
    fit = talk.fit_shot(room([beat(4), beat(4)]), {0: [line(words(8)), line(words(9))]})
    assert texts(fit) == [[words(8)], [words(9)]]
    assert fit.durations == [4, 4]


async def test_overflow_skips_beats_without_the_speaker_then_lengthens():
    fit = talk.fit_shot(room([beat(4), beat(4, cast=(2,))]), {0: [line(words(15))]})
    assert texts(fit) == [[words(15)], []]
    assert fit.durations == [6.0, 4] and not fit.problems


async def test_a_moved_line_leaves_room_for_the_later_beats_own():
    own = line(words(9), sid=2)
    fit = talk.fit_shot(
        room([beat(2), beat(4, cast=(1, 2))]), {0: [line(words(6))], 1: [own]}
    )
    assert texts(fit) == [[words(6)], [words(9)]]
    assert fit.durations == [2.4, 4]


async def test_lines_keep_their_order():
    fit = talk.fit_shot(
        room([beat(2), beat(4), beat(6)]),
        {0: [line(words(10) + " one")], 1: [line("two")]},
    )
    assert texts(fit)[:2] == [[], []]
    assert [t for d in texts(fit) for t in d] == [words(10) + " one", "two"]


async def test_too_long_for_the_clip_is_reported():
    fit = talk.fit_shot(room([beat(4)], max_s=5.0), {0: [line(words(20))]})
    assert fit.durations == [5.0]
    assert len(fit.problems) == 1 and "3.0s more" in fit.problems[0]
    assert texts(fit) == [[words(20)]]  # never dropped or cut


async def test_kept_lines_are_untouched_and_never_passed():
    mine = line("I wrote this myself", source="user")
    beats = [beat(2), beat(4, dialog=[mine]), beat(6)]
    fit = talk.fit_shot(room(beats), {0: [line(words(10))], 1: [line("no")]})
    assert fit.dialog[1] == [mine]
    assert texts(fit)[0] == [words(10)] and fit.durations == [4.0, 4, 6]


async def test_kept_line_too_long_is_reported_but_time_is_not_changed():
    beats = [beat(2, dialog=[line(words(10), source="user")])]
    fit = talk.fit_shot(room(beats), {})
    assert fit.durations == [2] and "need 4.0s" in fit.problems[0]


async def test_room_follows_the_hold_and_the_drop():
    """A shot too long for a joined clip has its beats squeezed, so it holds
    fewer words; one that fits is not affected by the frames at its ends."""

    def scale(seconds, drop):
        panels = [
            {"duration_s": 4, "beats": [beat(4)]},
            {"duration_s": seconds, "beats": [beat(seconds)], "join_mode": "continue"},
            {"duration_s": 4, "beats": [beat(4)], "join_mode": "continue"},
        ]
        t = joins.shot_join(panels, 1, drop).timing
        return talk.ShotRoom(
            panels[1]["beats"],
            t.end_s - t.start_s,
            joins.max_shot_s(t.held, t.opening, t.dropped),
        ).scale

    assert scale(8, True) == 1.0
    held, both = scale(15, False), scale(15, True)
    assert both < held < 1.0
    assert both == pytest.approx((362 - 22 - 17) / 24 / 15)


async def test_cjk_is_counted_by_character():
    assert talk.count_words("你好世界") == 2
    assert talk.count_words("hello there") == 2


# -- sources, grammar, checks ----------------------------------------------------


async def test_mark_sources():
    old = [line("a"), line("b", source=None)]
    new = [dict(line("a"), source="user"), line("b"), line("c")]
    assert [ln["source"] for ln in talk.mark_sources(new, old)] == [
        "llm",
        None,
        "user",
    ]


async def test_scene_labels_skip_fixed_beats():
    rooms = [
        room([beat(3), beat(3, dialog=[line("x", source=None)])]),
        room([beat(3)]),
    ]
    plan = talk.SceneTalk.build(rooms, {0})
    assert plan.labels == {"B1": (0, 0)}


async def test_grammar_and_validation():
    g = talk.dialogue_grammar(["B1", "B3"], ['An "ace" pilot'])
    assert 'beat ::= "\\"B1\\"" | "\\"B3\\""' in g
    assert "{0,3})? ws" in g and "{{" not in g
    raw = json.dumps(
        [
            {"beat": "B1", "speaker": "Anna", "voice": "deep", "text": '"Go."'},
            {"beat": "B9", "speaker": "Anna", "text": "not a beat"},
            {"beat": "B1", "speaker": "Nobody", "text": "not a person"},
            {"beat": "B1", "speaker": None, "voice": "deep", "text": "Halt."},
            {"beat": "B1", "speaker": None, "text": "None."},
            {"beat": "B1", "speaker": "Anna", "text": ">"},
        ]
    )
    got = talk.validate_dialogue_response(raw, {"B1": (0, 0)}, {"anna": 7})
    assert [(ln["subject_id"], ln["voice"], ln["text"]) for ln in got["B1"]] == [
        (7, None, "Go."),
        (None, "deep", "Halt."),
    ]
    assert talk.validate_dialogue_response("[]", {}, {}) == {}
    with pytest.raises(story.StoryError):
        talk.validate_dialogue_response("{}", {}, {})


async def test_lint_too_many_words_and_repeats():
    plan = talk.SceneTalk.build([room([beat(4)], max_s=8.0)], {0})
    assert any("20" in m for m in talk.lint_dialogue({"B1": [line(words(25))]}, plan))
    said = "I never wanted the boat"
    out = talk.lint_dialogue({"B1": [line("I never wanted the boat!")]}, plan, [said])
    assert len(out) == 1 and "repeats" in out[0]
    assert not talk.lint_dialogue({"B1": [line("Yes.")]}, plan, ["Yes"])


async def test_lint_two_speakers_in_a_beat():
    plan = talk.SceneTalk.build([room([beat(4), beat(4)])], {0})
    both = [line("Come with me."), line("No.", sid=2)]
    out = talk.lint_dialogue({"B1": both}, plan)
    assert len(out) == 1 and "two speakers" in out[0]
    assert not talk.lint_dialogue({"B2": both}, plan)  # nowhere left to move it


# -- the runner ---------------------------------------------------------------


class Vlm:
    model_id = "qwen3vl-30b-a3b"

    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts = []

    async def ensure_started(self, model_id):
        pass

    async def generate_text(self, *, user_prompt, **kw):
        self.prompts.append(user_prompt)
        answer = self.answers.pop(0)
        return json.dumps(answer(self) if callable(answer) else answer)


def say(label, who, text):
    return {
        "beat": label,
        "speaker": who,
        "voice": None,
        "delivery": None,
        "language": "English",
        "text": text,
    }


@pytest.fixture
def db(tmp_path):
    return DatabaseManager(tmp_path / "t.db")


@pytest.fixture
def board(db):
    sb = db.create_storyboard(name="b", target_model="sd", architecture="sdxl")
    db.update_storyboard(
        sb,
        source_text="Anna must sell the boat.",
        outline=json.dumps({"logline": "L", "tone": "T", "arc": []}),
        video_target="minimax",
    )
    anna = db.create_subject(sb, name="Anna", description="d", voice="low and dry")
    tom = db.create_subject(sb, name="Tom", description="d", voice=None)
    panels = []
    for i in range(2):
        scene = db.create_scene(sb, name=f"S{i}", sort_order=i)
        panel = db.create_panel(scene, action=f"shot {i}", duration_s=6.0)
        db.replace_panel_beats(
            panel,
            [
                {
                    "duration_s": 3.0,
                    "action": f"scene {i} beat {j}",
                    "subject_ids": [anna, tom],
                    "exchange": "Anna asks Tom to help" if j == 0 else None,
                }
                for j in range(2)
            ],
        )
        panels.append(panel)
    return sb, anna, tom, panels


def runner_for(db, tmp_path, vlm):
    return StoryboardRunner(
        db=db, comfy=None, get_vlm=lambda: vlm, output_root=tmp_path
    )


def beats_of(db, sb):
    tree = db.get_storyboard_tree(sb)
    return [b for s in tree["scenes"] for p in s["panels"] for b in p["beats"]]


async def test_stage_writes_in_story_order_with_earlier_lines(db, tmp_path, board):
    sb, anna, tom, _ = board
    vlm = Vlm(
        [say("B1", "Anna", "Help me with the ropes."), say("B2", "Tom", "No.")],
        [say("B2", "Tom", "Give me the ropes.")],
    )
    counts = await runner_for(db, tmp_path, vlm).compose_story(sb, stages=("dialogue",))
    assert counts == {"dialogue": 3}
    first, second = vlm.prompts
    assert "Anna must sell the boat." in first and "low and dry" in first
    assert "Exchange: Anna asks Tom to help" in first
    assert "B1 [room for 7 words] On screen: Anna, Tom." in first
    assert "(nothing yet" in first
    assert 'Anna: "Help me with the ropes."' in second and 'Tom: "No."' in second
    got = [[ln["subject_id"] for ln in b["dialog"]] for b in beats_of(db, sb)]
    assert got == [[anna], [tom], [], [tom]]
    assert beats_of(db, sb)[0]["dialog"][0]["source"] == "llm"


async def test_rerun_replaces_written_lines_and_keeps_the_users(db, tmp_path, board):
    sb, anna, _, _ = board
    beats = beats_of(db, sb)
    mine = line("My own words", sid=anna, source="user")
    db.update_beat(beats[0]["id"], dialog=[mine])
    db.update_beat(beats[1]["id"], dialog=[line("old", sid=anna)])
    vlm = Vlm([say("B2", "Tom", "Fresh.")], [])
    await runner_for(db, tmp_path, vlm).compose_story(sb, stages=("dialogue",))
    assert 'Already spoken: Anna: "My own words"' in vlm.prompts[0]
    after = beats_of(db, sb)
    assert after[0]["dialog"] == [mine]
    assert [ln["text"] for ln in after[1]["dialog"]] == ["Fresh."]


async def test_line_typed_while_the_model_writes_is_kept(db, tmp_path, board):
    sb, anna, _, _ = board
    bid = beats_of(db, sb)[0]["id"]
    mine = line("Typed just now", sid=anna, source="user")

    def answer(_):
        db.update_beat(bid, dialog=[mine])
        return [say("B1", "Anna", "Too late.")]

    await runner_for(db, tmp_path, Vlm(answer, [])).compose_story(
        sb, stages=("dialogue",)
    )
    assert beats_of(db, sb)[0]["dialog"] == [mine]


async def test_long_line_lengthens_the_shot(db, tmp_path, board):
    sb, _, _, panels = board
    vlm = Vlm([say("B2", "Anna", words(15))], [])
    await runner_for(db, tmp_path, vlm).compose_story(sb, stages=("dialogue",))
    assert db.get_panel(panels[0])["duration_s"] == 9.0
    assert db.get_panel(panels[1])["duration_s"] == 6.0


async def test_one_shot_only(db, tmp_path, board):
    sb, _, tom, panels = board
    vlm = Vlm([say("B1", "Tom", "Only here.")])
    await runner_for(db, tmp_path, vlm).compose_story(
        sb, stages=("dialogue",), panel_ids=[panels[1]]
    )
    assert len(vlm.prompts) == 1
    assert [len(b["dialog"]) for b in beats_of(db, sb)] == [0, 0, 1, 0]


async def test_needs_beats(db, tmp_path):
    sb = db.create_storyboard(name="b", target_model="sd", architecture="sdxl")
    db.update_storyboard(sb, source_text="p", outline="{}")
    with pytest.raises(StoryboardError, match="needs beats"):
        await runner_for(db, tmp_path, Vlm()).compose_story(sb, stages=("dialogue",))


async def test_beats_rerun_asks_before_deleting_user_lines(db, tmp_path, board):
    sb, anna, _, panels = board
    runner = runner_for(db, tmp_path, Vlm())
    await runner.check_compose_gates(sb, ("beats",), None, None, False)
    db.update_beat(
        beats_of(db, sb)[0]["id"], dialog=[line("Mine", sid=anna, source="user")]
    )
    with pytest.raises(ConfirmRequiredError, match="you wrote"):
        await runner.check_compose_gates(sb, ("beats",), None, None, False)
    # Another shot's lines are not at risk.
    await runner.check_compose_gates(sb, ("beats",), None, [panels[1]], False)


async def test_beats_for_one_scene_leave_the_others(db, tmp_path, board):
    sb, _, _, _ = board
    scene = db.get_storyboard_tree(sb)["scenes"][1]
    new = {
        "duration_s": 6,
        "action": "new",
        "reveals": "r",
        "shot_size": "WS",
        "subjects": ["Anna"],
    }
    await runner_for(db, tmp_path, Vlm([new])).compose_story(
        sb, stages=("beats",), scene_ids=[scene["id"]]
    )
    assert [b["action"] for b in beats_of(db, sb)] == [
        "scene 0 beat 0",
        "scene 0 beat 1",
        "new",
    ]


async def test_silent_beats_give_time_to_speech():
    fit = talk.fit_shot(room([beat(7), beat(5)], max_s=12.0), {1: [line(words(20))]})
    assert fit.durations == [4.0, 8.0] and not fit.problems
    fit = talk.fit_shot(room([beat(4), beat(5)], max_s=9.0), {1: [line(words(20))]})
    assert fit.durations == [2.5, 6.5]
    assert len(fit.problems) == 1 and "1.5s" in fit.problems[0]


async def test_a_silent_person_gets_no_line():
    mute = {**beat(4), "action": "Mara opens her mouth but no words come."}
    names = {1: "Mara", 2: "Joss"}
    plan = talk.SceneTalk.build([room([mute, beat(4)])], {0})
    lines = {"B1": [line("I did.")], "B2": [line("I sold it.")]}
    assert talk.drop_silenced(lines, plan, names) == {"B2": lines["B2"]}
    assert any(
        "does not speak" in p for p in talk.lint_dialogue(lines, plan, (), names)
    )
    # nor does a line that is too long move there
    fit = talk.fit_shot(room([beat(4), mute]), {0: [line(words(20))]}, names)
    assert fit.dialog[1] == []


# -- a beat in which somebody speaks gets a line ------------------------------


async def test_only_a_spoken_exchange_is_spoken():
    assert is_spoken("Ruth tells Ada the violin is gone; Ada stops moving")
    assert is_spoken("Nela shouts at Marek to stop; he does not answer")
    assert is_spoken("Ada wants the truth", "Ada asks a single quiet question")
    assert is_spoken("Ruth offers Ada a light greeting; Ada only nods")
    assert is_spoken("Ruth tells Ada it is sold. Ada receives it without speaking.")
    assert not is_spoken(None) and not is_spoken(" ")
    assert not is_spoken("The engineer silently presents the blueprint to Hanne")
    assert not is_spoken("He writes without looking up; his silence is damning")


async def test_a_spoken_beat_must_have_a_line():
    spoken = {**beat(3), "exchange": "Ruth tells Ada it is gone"}
    look = {**beat(3), "exchange": "Ada silently hands it back"}
    plan = talk.SceneTalk.build([room([beat(3), spoken]), room([look, spoken])], {0, 1})
    assert plan.owed() == ["B2", "B4"]
    g = talk.dialogue_grammar(list(plan.labels), ["Ruth"], plan.owed())
    root = g.splitlines()[0]
    # B1 may be silent, B2 must speak, B3 may be silent, B4 must speak.
    assert root == (
        'root ::= "[" ws (line0 ws "," ws){0,2} said1 (ws "," ws line1)? '
        '(ws "," ws line2){0,2} ws "," ws said3 (ws "," ws line3)? ws "]"'
    )
    assert r"\x00-\x20" in g  # its words cannot start with a blank
    for name in re.findall(r"\b(?:said|line)\d\b", root):
        assert f"\n{name} ::= " in g
    # The author's line is on the beat already: nothing is owed there.
    mine = {**spoken, "dialog": [line("Mine", source="user")]}
    assert talk.SceneTalk.build([room([mine])], {0}).owed() == []


async def test_planned_talk_without_a_line_is_sent_back():
    plan = talk.SceneTalk.build([room([beat(3)]), room([beat(3)])], {0, 1})
    about = {0: "Ruth admits it to Ada", 1: ""}
    out = talk.lint_dialogue({}, plan, planned=about)
    assert len(out) == 1 and "shot 1" in out[0]
    assert not talk.lint_dialogue({"B1": [line("It is gone.")]}, plan, planned=about)
    assert not talk.lint_dialogue({}, plan, planned={0: "She nods in silence"})


async def test_the_stage_owes_lines_unless_the_author_wishes(db, tmp_path, board):
    sb, _, _, panels = board

    class Keeps(Vlm):
        async def generate_text(self, *, user_prompt, grammar, **kw):
            self.grammars = [*getattr(self, "grammars", []), grammar]
            return await super().generate_text(user_prompt=user_prompt)

    vlm = Keeps([say("B1", "Anna", "Help me.")], [say("B1", "Anna", "Please.")])
    await runner_for(db, tmp_path, vlm).compose_story(sb, stages=("dialogue",))
    assert all("said0 ::=" in g for g in vlm.grammars)

    vlm = Keeps([])
    runner = runner_for(db, tmp_path, vlm)
    asked = OneShot(wish="Nobody speaks here", replace_lines=False)
    with_wish = runner._begin_run
    runner._begin_run = lambda *a, **k: _asked(with_wish(*a, **k), asked)
    await runner.compose_story(sb, stages=("dialogue",), panel_ids=[panels[0]])
    assert all("said0" not in g for g in vlm.grammars)


def _asked(run, asked):
    run.one_shot = asked
    return run
