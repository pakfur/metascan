"""Story-engine stage plumbing: grammars, validators, prompt builders.

Pure module (no I/O beyond the prompt store): the VLM calls live in
storyboard_runner.compose_story. Mirrors storyboard_parse.py. System
prompts are YAML-backed (hot reload); grammars are built here from the
enum constants — deviation from spec §4.6, recorded there.
"""

from __future__ import annotations

import json
import re
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from metascan.core.storyboard_wording import is_spoken, lint_choices, says_speech
from metascan.core.storyboard_parse import (
    ANGLE_VALUES,
    LENS_VALUES,
    SHOT_SIZE_VALUES,
)

if TYPE_CHECKING:
    from metascan.core.storyboard_context import Told

STAGES = ("outline", "scenes", "shots", "beats", "dialogue")

# Per-storyboard story length (storyboards.story_scale): how many shots the film
# plan has (``plan_lo``..``plan_hi``, unless storyboards.shot_count sets it), and
# the grammar caps and token budgets that go with it. ``shot_*`` are for a scene
# without a plan (added by hand, or from an older outline).
STORY_SCALES = ("short", "standard", "extended")

_SCALE_SPECS: Dict[str, Dict[str, Any]] = {
    "short": {
        "plan_lo": 4,
        "plan_hi": 6,
        "arc_hi": 3,  # arc: 2-4 entries
        "scene_lo": 0,  # scenes: 1-4
        "scene_hi": 3,
        "shot_hi": 3,  # shots: 1-4 per scene
        "shot_factor": 0.5,
        "shot_cap": 4,
        "arc_hint": "Keep the arc tight: three or four arc entries.",
        "outline_tokens": 2800,
        "scenes_tokens": 2048,
        "shots_tokens": 1600,
    },
    "standard": {
        "plan_lo": 8,
        "plan_hi": 12,
        "arc_hi": 6,  # arc: 2-7 entries
        "scene_lo": 1,  # scenes: 2-8
        "scene_hi": 7,
        "shot_hi": 5,  # shots: 1-6 per scene
        "shot_factor": 1.0,
        "shot_cap": 6,
        "arc_hint": None,
        "outline_tokens": 3800,
        "scenes_tokens": 2048,
        "shots_tokens": 1600,
    },
    "extended": {
        "plan_lo": 16,
        "plan_hi": 24,
        "arc_hi": 11,  # arc: 2-12 entries
        "scene_lo": 1,  # scenes: 2-12
        "scene_hi": 11,
        "shot_hi": 11,  # shots: 1-12 per scene
        "shot_factor": 2.0,
        "shot_cap": 12,
        "arc_hint": (
            "Give the story an extended middle: six to ten arc entries, "
            "repeating 'rising' stages between setup and resolution as "
            "the conflict escalates."
        ),
        "outline_tokens": 5600,
        "scenes_tokens": 4096,
        "shots_tokens": 3200,
    },
}


# The most shots a film plan can have: its answer must fit a small context.
MAX_SHOTS = 24
MIN_SHOTS = 2
# The shortest a planned shot may be, in seconds.
MIN_SHOT_S = 5.0
# Shots written in one call. A longer scene takes more calls, each seeing the
# shots before it.
SHOTS_PER_CALL = 8


def _scale_spec(scale: str) -> Dict[str, Any]:
    return _SCALE_SPECS.get(scale, _SCALE_SPECS["standard"])


def scale_of(scale: str, count: Optional[int] = None) -> str:
    """The length to write for: the user's own number of shots decides over the
    length they chose."""
    if not count:
        return scale if scale in _SCALE_SPECS else "standard"
    fits = (s for s in ("short", "standard") if count <= _SCALE_SPECS[s]["plan_hi"])
    return next(fits, "extended")


def plan_range(scale: str = "standard", count: Optional[int] = None) -> Tuple[int, int]:
    """How many shots the film plan may have; ``count`` is the user's own
    number."""
    if count:
        exact = max(MIN_SHOTS, min(MAX_SHOTS, int(count)))
        return exact, exact
    spec = _scale_spec(scale)
    return int(spec["plan_lo"]), int(spec["plan_hi"])


def stage_max_tokens(stage: str, scale: str = "standard") -> int:
    """Token budget for a compose stage at a story scale. Stages without
    a scaled budget (beats -- per-panel, bounded by the clip cap) fall
    back to the standard 1600."""
    return int(_scale_spec(scale).get(f"{stage}_tokens", 1600))


CAMERA_MOTION_VALUES = (
    "zoom_in",
    "zoom_out",
    "push_in",
    "pull_out",
    "pan_left",
    "pan_right",
    "truck_left",
    "truck_right",
    "tilt_up",
    "tilt_down",
    "pedestal_up",
    "pedestal_down",
    "arc",
    "tracking",
    "static",
    "shake_slight",
    "shake_strong",
    "pov",
    "roll_cw",
    "roll_ccw",
)
CAMERA_AMPLITUDE_VALUES = ("small", "large")
CAMERA_SPEED_VALUES = ("slow", "fast")
ARC_BEAT_VALUES = ("setup", "rising", "turn", "climax", "resolution")
PACING_VALUES = ("contemplative", "standard", "propulsive")
LIGHT_QUALITY_VALUES = (
    "hard",
    "soft",
    "dappled",
    "practical",
    "window",
    "firelight",
    "ambient",
)
# Spec Phase D: the dramatic work a scene does. Nullable on scenes; the
# shot-template selection key and the dialogue lint's "verbal" test.
SCENE_FUNCTION_VALUES = (
    "negotiation",
    "confession",
    "confrontation",
    "reveal",
    "arrival",
    "physical_action",
    "transit",
    "contemplation",
)
VERBAL_FUNCTIONS = frozenset({"negotiation", "confession", "confrontation"})
# Spec Phase C1: only characters are castable into beats' subject_ids.
SUBJECT_TYPE_VALUES = ("character", "location", "prop")

_PROMPT_KEYS = frozenset(
    {
        "STORY_OUTLINE_SYSTEM",
        "STORY_SCENES_SYSTEM",
        "STORY_SHOTS_SYSTEM",
        "STORY_BEATS_SYSTEM",
        "STORY_REPLAN_SYSTEM",
    }
)


def __getattr__(name: str) -> str:
    if name in _PROMPT_KEYS:
        from metascan.core.prompt_store import get_prompt_store

        return get_prompt_store().get(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class StoryError(ValueError):
    """A stage response could not be validated."""


# ASL-derived guidance (spec §4). Beats are the film-shot unit (one beat ==
# one H3 [Shot n]); panels are generation containers capped by shot_cap.
_PACING_TABLE: Dict[str, Dict[str, float]] = {
    "contemplative": {
        "panel_min_s": 10.0,
        "panel_max_s": 15.0,
        "shots_min": 1,
        "shots_max": 3,
        "beats_min": 1,
        "beats_max": 3,
        "beat_asl_s": 7.0,
    },
    "standard": {
        "panel_min_s": 8.0,
        "panel_max_s": 15.0,
        "shots_min": 2,
        "shots_max": 4,
        "beats_min": 2,
        "beats_max": 4,
        "beat_asl_s": 4.5,
    },
    "propulsive": {
        "panel_min_s": 6.0,
        "panel_max_s": 12.0,
        "shots_min": 3,
        "shots_max": 6,
        "beats_min": 3,
        "beats_max": 5,
        "beat_asl_s": 2.5,
    },
}


def pacing_guidance(
    pacing: str, shot_cap: float, scale: str = "standard"
) -> Dict[str, float]:
    """Per-call prompt numbers for the shots/beats stages. Unknown pacing
    falls back to standard; panel bounds clamp to the video target's cap.
    ``scale`` (storyboards.story_scale) multiplies the shot-count range --
    the explicit "produce between N and M shots" instruction is what
    binds in practice -- clamped to that scale's grammar ceiling. Beat
    guidance is deliberately unscaled (bounded by the clip cap)."""
    row = dict(_PACING_TABLE.get(pacing, _PACING_TABLE["standard"]))
    row["panel_max_s"] = min(row["panel_max_s"], float(shot_cap))
    row["panel_min_s"] = min(row["panel_min_s"], row["panel_max_s"])
    spec = _scale_spec(scale)
    factor = float(spec["shot_factor"])
    hard_cap = float(spec["shot_cap"])
    row["shots_min"] = max(1.0, float(round(row["shots_min"] * factor)))
    row["shots_max"] = min(hard_cap, float(round(row["shots_max"] * factor)))
    row["shots_min"] = min(row["shots_min"], row["shots_max"])
    return row


# -- Grammar building blocks (str.format templates; literal JSON braces
# are doubled). Hyphens never appear as "\-" (CLAUDE.md). ------------------

_COMMON_RULES = r"""nullable ::= string | "null"
number ::= [0-9]+ ("." [0-9]+)?
boolean ::= "true" | "false"
string ::= "\"" char* "\""
char ::= [^"\\\x7F\x00-\x1F] | "\\" (["\\bfnrt] | "u" [0-9a-fA-F] [0-9a-fA-F] [0-9a-fA-F] [0-9a-fA-F])
ws ::= [ \t\n]{{0,20}}
"""


def _alts(values: Tuple[str, ...], with_null: bool = True) -> str:
    quoted = " | ".join('"\\"{0}\\""'.format(v) for v in values)
    return '{0} | "null"'.format(quoted) if with_null else quoted


_OUTLINE_TEMPLATE = (
    r"""root ::= "{{" ws "\"logline\"" ws ":" ws string ws "," ws "\"tone\"" ws ":" ws string ws "," ws "\"pacing\"" ws ":" ws pacingv ws "," ws "\"subjects\"" ws ":" ws subjects ws "," ws "\"people\"" ws ":" ws people ws "," ws "\"speech\"" ws ":" ws string ws "," ws "\"arc\"" ws ":" ws arc ws "," ws "\"shots\"" ws ":" ws shots ws "}}"
subjects ::= "[" ws subject (ws "," ws subject){{0,5}} ws "]"
subject ::= "{{" ws "\"name\"" ws ":" ws string ws "," ws "\"description\"" ws ":" ws string ws "," ws "\"voice\"" ws ":" ws nullable ws "}}"
people ::= "[" ws (person (ws "," ws person){{0,7}})? ws "]"
person ::= "{{" ws "\"name\"" ws ":" ws string ws "," ws "\"role\"" ws ":" ws string ws "," ws "\"wants\"" ws ":" ws string ws "," ws "\"manner\"" ws ":" ws string ws "}}"
shots ::= "[" ws shot (ws "," ws shot){{{shots_lo},{shots_hi}}} ws "]"
shot ::= "{{" ws "\"stage\"" ws ":" ws arcbeat ws "," ws "\"happens\"" ws ":" ws string ws "," ws "\"because\"" ws ":" ws nullable ws "," ws "\"changes\"" ws ":" ws string ws "," ws "\"talk\"" ws ":" ws nullable ws "," ws "\"seconds\"" ws ":" ws number ws "}}"
arc ::= "[" ws arcitem (ws "," ws arcitem){{1,{arc_hi}}} ws "]"
arcitem ::= "{{" ws "\"beat\"" ws ":" ws arcbeat ws "," ws "\"summary\"" ws ":" ws string ws "}}"
arcbeat ::= {arcbeat_alts}
pacingv ::= {pacing_alts}
"""
    + _COMMON_RULES
)

_SCENES_TEMPLATE = (
    r"""root ::= "[" ws scene (ws "," ws scene){{{scene_lo},{scene_hi}}} ws "]"
scene ::= "{{" ws "\"name\"" ws ":" ws string ws "," ws "\"setting\"" ws ":" ws nullable ws "," ws "\"location\"" ws ":" ws nullable ws "," ws "\"time_of_day\"" ws ":" ws nullable ws "," ws "\"mood\"" ws ":" ws nullable ws "," ws "\"lighting\"" ws ":" ws nullable ws "," ws {covers} ws "," ws "\"charge_in\"" ws ":" ws charge ws "," ws "\"charge_out\"" ws ":" ws charge ws "," ws "\"function\"" ws ":" ws scenefn ws "," ws "\"brief\"" ws ":" ws string ws "}}"
{covers_rules}scenefn ::= {scenefn_alts}
charge ::= "-"? [0-5]
"""
    + _COMMON_RULES
)

_SHOTS_TEMPLATE = (
    r"""root ::= "[" ws shot (ws "," ws shot){{0,{shot_hi}}} ws "]"
shot ::= "{{" ws "\"action\"" ws ":" ws string ws "," ws "\"duration_s\"" ws ":" ws number ws "," ws "\"subtext\"" ws ":" ws string ws "," ws "\"end_state\"" ws ":" ws string ws "," ws "\"is_turn\"" ws ":" ws boolean ws "}}"
"""
    + _COMMON_RULES
)


# A scene of a planned film says which shot it starts with; one from an outline
# without a plan names the arc stages it covers.
_COVERS_SHOTS = (r""""\"first_shot\"" ws ":" ws shotno""", "shotno ::= [1-9] [0-9]?\n")
_COVERS_ARC = (
    r""""\"arc_beats\"" ws ":" ws arcbeats""",
    r"""arcbeats ::= "[" ws (arcbeat (ws "," ws arcbeat){0,4})? ws "]"
arcbeat ::= """
    + _alts(ARC_BEAT_VALUES, with_null=False)
    + "\n",
)

# The shots of a planned scene: how many, how long and which is the turn is set.
_PLANNED_SHOTS_TEMPLATE = (
    r"""root ::= "[" ws shot (ws "," ws shot){{{more}}} ws "]"
shot ::= "{{" ws "\"action\"" ws ":" ws string ws "," ws "\"subtext\"" ws ":" ws string ws "," ws "\"end_state\"" ws ":" ws string ws "}}"
"""
    + _COMMON_RULES
)


def outline_grammar(scale: str = "standard", count: Optional[int] = None) -> str:
    lo, hi = plan_range(scale, count)
    return _OUTLINE_TEMPLATE.format(
        arcbeat_alts=_alts(ARC_BEAT_VALUES, with_null=False),
        pacing_alts=_alts(PACING_VALUES, with_null=False),
        arc_hi=_scale_spec(scale)["arc_hi"],
        shots_lo=lo - 1,
        shots_hi=hi - 1,
    )


def scenes_grammar(scale: str = "standard", planned: int = 0) -> str:
    """``planned``: the number of shots in the film plan, 0 without one."""
    spec = _scale_spec(scale)
    lo, hi = int(spec["scene_lo"]), int(spec["scene_hi"])
    if planned:
        lo, hi = 0, min(hi, planned - 1)
    covers, rules = _COVERS_SHOTS if planned else _COVERS_ARC
    return _SCENES_TEMPLATE.format(
        covers=covers,
        covers_rules=rules,
        scenefn_alts=_alts(SCENE_FUNCTION_VALUES),
        scene_lo=lo,
        scene_hi=hi,
    )


def shots_grammar(scale: str = "standard", planned: int = 0) -> str:
    """``planned``: exactly this many shots, whose length and turn are set."""
    if planned:
        return _PLANNED_SHOTS_TEMPLATE.format(more=planned - 1)
    return _SHOTS_TEMPLATE.format(shot_hi=_scale_spec(scale)["shot_hi"])


# Standard-scale constants, kept for existing imports.
OUTLINE_GRAMMAR = outline_grammar()
SCENES_GRAMMAR = scenes_grammar()
SHOTS_GRAMMAR = shots_grammar()

_BEATS_TEMPLATE = (
    r"""root ::= "[" ws beat (ws "," ws beat){{1,5}} ws "]"
beat ::= "{{" ws "\"duration_s\"" ws ":" ws number ws "," ws "\"action\"" ws ":" ws string ws "," ws "\"reveals\"" ws ":" ws string ws "," ws "\"emotional_intent\"" ws ":" ws string ws "," ws "\"shot_size\"" ws ":" ws shotsize ws "," ws "\"angle\"" ws ":" ws angle ws "," ws "\"lens\"" ws ":" ws lens ws "," ws "\"light_quality\"" ws ":" ws lightq ws "," ws "\"subjects\"" ws ":" ws namelist ws "," ws "\"camera_motion\"" ws ":" ws motion ws "," ws "\"camera_amplitude\"" ws ":" ws amplitude ws "," ws "\"camera_speed\"" ws ":" ws speed ws "," ws "\"movement_motivation\"" ws ":" ws nullable ws "," ws "\"is_cut\"" ws ":" ws boolean ws "," ws "\"sound\"" ws ":" ws nullable ws "," ws "\"exchange\"" ws ":" ws nullable ws "}}"
shotsize ::= {shotsize_alts}
angle ::= {angle_alts}
lens ::= {lens_alts}
lightq ::= {lightq_alts}
namelist ::= "[" ws (string (ws "," ws string){{0,5}})? ws "]"
motion ::= {motion_alts}
amplitude ::= {amplitude_alts}
speed ::= {speed_alts}
"""
    + _COMMON_RULES
)

BEATS_GRAMMAR = _BEATS_TEMPLATE.format(
    shotsize_alts=_alts(SHOT_SIZE_VALUES),
    angle_alts=_alts(ANGLE_VALUES),
    lens_alts=_alts(LENS_VALUES),
    lightq_alts=_alts(LIGHT_QUALITY_VALUES),
    motion_alts=_alts(CAMERA_MOTION_VALUES),
    amplitude_alts=_alts(CAMERA_AMPLITUDE_VALUES),
    speed_alts=_alts(CAMERA_SPEED_VALUES),
)


# -- User-prompt builders --------------------------------------------------


def _roster_lines(subjects: Sequence[Mapping[str, Any]]) -> str:
    return (
        "\n".join(f"- {s['name']}: {s['description']}" for s in subjects)
        or "(none yet)"
    )


# Longest premise repeated in every later call. The outline call always gets the
# whole text.
_PREMISE_CHARS = 4000


def premise_text(premise: Optional[str]) -> str:
    text = (premise or "").strip()
    if len(text) <= _PREMISE_CHARS:
        return text
    return text[:_PREMISE_CHARS].rsplit(" ", 1)[0] + " …"


def castable_subjects(
    subjects: Sequence[Mapping[str, Any]],
) -> List[Mapping[str, Any]]:
    """Spec Phase C1: the roster entries a beat may cast -- characters
    only. Rows without the column (older dicts, tests) count as
    characters, matching the schema default."""
    return [
        s for s in subjects if (s.get("subject_type") or "character") == "character"
    ]


def build_outline_user_prompt(
    premise: str,
    subjects: Sequence[Mapping[str, Any]],
    scale: str = "standard",
    count: Optional[int] = None,
    max_shot_s: float = 15.0,
) -> str:
    hint = _scale_spec(scale)["arc_hint"]
    hint_line = f"{hint}\n" if hint else ""
    lo, hi = plan_range(scale, count)
    number = f"exactly {lo}" if lo == hi else f"between {lo} and {hi}"
    return (
        f"PREMISE\n{premise}\n\n"
        "EXISTING SUBJECTS (reuse these names word for word; do not describe them "
        f"again)\n{_roster_lines(subjects)}\n\n"
        f"LENGTH\n{hint_line}Plan {number} shots, each {MIN_SHOT_S:.0f} to "
        f"{max_shot_s:.0f} seconds long.\n\n"
        "Write the story outline JSON. The film is spoken in the language the "
        "premise above is written in, unless the premise names another: where the "
        "story is set and what people are called never change it."
    )


def _plan_line(n: int, shot: Mapping[str, Any]) -> str:
    """One planned shot, as the scenes and the shots call read it."""
    out = [
        f"{n}. [{shot.get('stage') or 'no stage'}, "
        f"{float(shot.get('seconds') or 0):.0f} s] {shot['happens']}"
    ]
    for label, key in (
        ("Because", "because"),
        ("Changes", "changes"),
        ("They talk about", "talk"),
    ):
        if shot.get(key):
            out.append(f"   {label}: {shot[key]}")
    return "\n".join(out)


def build_scenes_user_prompt(outline: Mapping[str, Any], premise: str = "") -> str:
    premise_block = (
        f"Premise (wins where the outline differs):\n{premise.strip()}\n\n"
        if premise.strip()
        else ""
    )
    told = {k: v for k, v in outline.items() if k not in ("shots", "duration_target_s")}
    shots = outline.get("shots") or []
    plan = (
        "SHOTS OF THE FILM, IN ORDER\n"
        + "\n".join(_plan_line(i, s) for i, s in enumerate(shots, 1))
        + "\n\nPut every shot in a scene: first_shot is the number of the shot a "
        "scene starts with, and the scene runs until the next one starts. The first "
        "scene starts with shot 1.\n\n"
        if shots
        else ""
    )
    return (
        f"{premise_block}Story outline:\n{json.dumps(told, ensure_ascii=False)}\n\n"
        f"{plan}"
        "Write the scene list JSON."
    )


def build_shots_user_prompt(
    told: "Told",
    scene: Mapping[str, Any],
    guidance: Mapping[str, float],
    is_turn_scene: bool,
    planned: Sequence[Mapping[str, Any]] = (),
    first: int = 0,
    count: int = 0,
) -> str:
    """``planned``: the scene's shots in the film plan; ``count`` of them, from
    index ``first``, are written now."""
    arc = ", ".join(scene.get("arc_beats") or []) or "unspecified"
    brief = f"Brief: {scene['brief']}\n" if scene.get("brief") else ""
    if planned:
        numbers = [str(i + 1) for i in range(first, first + count)]
        task = "PLANNED SHOTS OF THIS SCENE\n" + "\n".join(
            _plan_line(i, s) for i, s in enumerate(planned, 1)
        ) + f"\n\nWrite one entry, in order, for each of these planned shots: " f"{', '.join(numbers)}. Each fills the seconds given." + (
            " The shots before them are written already." if first else ""
        )
        wins = "STORY, SCENE, PLANNED SHOTS OF THIS SCENE, STORY SO FAR"
    else:
        turn = (
            "This scene contains the story's TURN: exactly one shot must set "
            "is_turn to true — the shot where the scene's emotional value "
            "reverses. Every other shot sets is_turn false."
            if is_turn_scene
            else "This scene does not contain the story's turn: every shot "
            "sets is_turn false."
        )
        task = (
            f"LENGTH\n{turn}\n"
            f"Produce between {int(guidance['shots_min'])} and "
            f"{int(guidance['shots_max'])} shots, each lasting between "
            f"{guidance['panel_min_s']:.0f} and {guidance['panel_max_s']:.0f} "
            "seconds."
        )
        wins = "LENGTH, STORY, SCENE, STORY SO FAR"
    return (
        f"When two sections disagree, the earlier one in this list wins: {wins}.\n\n"
        f"STORY\n{told.story}\n\n"
        f"SUBJECTS (use these exact names)\n{told.people}\n\n"
        f"{told.talks}"
        f"STORY SO FAR\n{told.so_far}\n\n"
        f"SCENE\nScene to break into shots: {scene['name']}"
        f" — {scene.get('setting') or scene.get('location') or ''}\n"
        f"{brief}"
        f"Mood: {scene.get('mood') or 'unspecified'}; "
        f"lighting: {scene.get('lighting') or 'unspecified'}; "
        f"time: {scene.get('time_of_day') or 'unspecified'}\n"
        f"Arc stages this scene covers: {arc}\n"
        f"Emotional charge (protagonist's POV, -5..+5): opens at "
        f"{scene.get('charge_in')}, closes at {scene.get('charge_out')}\n\n"
        f"NEXT, AFTER THIS SCENE\n{told.next}\n\n"
        f"{task}\n\n"
        "Write the shot list JSON."
    )


def arc_summary_lines(outline: Mapping[str, Any], scene: Mapping[str, Any]) -> str:
    covered = set(scene.get("arc_beats") or [])
    return "\n".join(
        f"- {e.get('beat')}: {e.get('summary')}"
        for e in (outline.get("arc") or [])
        if isinstance(e, dict) and e.get("beat") in covered
    )


def scene_context_block(outline: Mapping[str, Any], scene: Mapping[str, Any]) -> str:
    """Brief + arc summaries, formatted for a user prompt; empty when the
    scene carries neither."""
    parts = []
    if scene.get("brief"):
        parts.append(f"Scene brief: {scene['brief']}\n")
    arc = arc_summary_lines(outline, scene)
    if arc:
        parts.append(f"Arc covered by this scene:\n{arc}\n")
    return "".join(parts)


def closing_state(panel: Mapping[str, Any]) -> Optional[str]:
    """Where a shot leaves people: its ``end_state``, else what its last beat
    does."""
    if panel.get("end_state"):
        return str(panel["end_state"])
    beats = panel.get("beats") or []
    return str(beats[-1]["action"]) if beats else None


# The beat fields a clip that continues shares with the end of the one before.
_HELD_FIELDS = ("shot_size", "angle", "lens")


def _continues_block(continues: Mapping[str, Any]) -> str:
    beat = continues.get("beat") or {}
    framing = ", ".join(f"{k} {beat[k]}" for k in _HELD_FIELDS if beat.get(k))
    camera = ", ".join(
        str(beat[k])
        for k in ("camera_motion", "camera_amplitude", "camera_speed")
        if beat.get(k)
    )
    source = "as the finished clip shows it" if continues.get("seen") else "as planned"
    return (
        "This shot CONTINUES the previous clip: the same camera is still running "
        "and nothing cuts.\n"
        f"What already happened there: {continues.get('action') or 'not written'}\n"
        f"Its last beat: {beat.get('action') or 'not written'}\n"
        f"Its last moment, {source}: {continues.get('moment') or 'not written'}\n"
        f"Its framing: {framing or 'not set'}\n"
        f"Its camera: {camera or 'static'}\n"
        "Beat 1 starts inside that last moment"
        + (f", with is_cut false and {framing}" if framing else ", with is_cut false")
        + ".\n"
    )


def hold_framing(
    beats: List[Dict[str, Any]], last_beat: Optional[Mapping[str, Any]]
) -> List[Dict[str, Any]]:
    """Give the first beat of a clip that continues the framing its first frames
    really have, whatever the model answered."""
    if beats and last_beat is not None:
        held = {k: last_beat[k] for k in _HELD_FIELDS if last_beat.get(k)}
        beats[0] = {**beats[0], **held, "is_cut": 0}
    return beats


def beat_guidance(guidance: Mapping[str, float], duration_s: float) -> Dict[str, float]:
    """The pacing's beat numbers for a shot of this length: a short one has no
    room for as many."""
    row = dict(guidance)
    row["beats_max"] = max(2.0, min(row["beats_max"], duration_s // 2.5))
    row["beats_min"] = min(row["beats_min"], row["beats_max"])
    row["beat_asl_s"] = min(row["beat_asl_s"], duration_s / row["beats_min"])
    return row


def build_beats_user_prompt(
    told: "Told",
    outline: Mapping[str, Any],
    scene: Mapping[str, Any],
    panel: Mapping[str, Any],
    guidance: Mapping[str, float],
    prev_panel_action: Optional[str],
    prev_framing: Optional[str],
    prev_end_state: Optional[str] = None,
    continues: Optional[Mapping[str, Any]] = None,
    wish: Optional[str] = None,
    spoken: Sequence[str] = (),
    note: str = "",
) -> str:
    """``note``: why this shot is in the film. ``wish``: what the author asks for
    in this shot, whose beats are written again. ``spoken``: the author's own lines, which stay in the shot.
    ``prev_end_state`` is the state people are in when this shot starts;
    for a scene's first shot it comes from the scene before. ``continues``
    (``action``, ``moment``, ``seen``, ``beat``) replaces all of it for a clip
    that carries on from the previous one without a cut."""
    duration = float(panel.get("duration_s") or 12.0)
    guidance = beat_guidance(guidance, duration)
    turn_line = (
        "This shot is the story's TURN: reserve its tightest framing for "
        "the beat where the turn lands.\n"
        if panel.get("is_turn")
        else ""
    )
    if continues is not None:
        prev_block = _continues_block(continues)
    elif prev_panel_action:
        prev_block = f"Previous shot in this scene: {prev_panel_action}\n"
        if prev_end_state:
            prev_block += f"It left people like this: {prev_end_state}\n"
        if prev_framing:
            prev_block += f"Its last framing: {prev_framing}\n"
    else:
        prev_block = (
            "This is the scene's opening shot: the first beat must "
            "establish the space wide (WS or EWS).\n"
        )
        if prev_end_state:
            prev_block += f"The scene before it ended with: {prev_end_state}\n"
    end_line = (
        f"The shot must end with: {panel['end_state']}\n"
        if panel.get("end_state")
        else ""
    )
    asked = ""
    if wish:
        now = "\n".join(
            f"- {b['action']} [{describe_beat_framing(b)}]"
            for b in panel.get("beats") or []
        )
        asked = (
            f"WHAT THE AUTHOR ASKS FOR\n{wish}\n\n"
            "THE BEATS AS THEY ARE NOW (write them again so that they do what the "
            f"author asks; keep what already does)\n{now or '(none)'}\n\n"
        )
    if spoken:
        asked += (
            "LINES THAT ARE SPOKEN IN THIS SHOT, IN THIS ORDER (they stay as they "
            "are: show each speaker while they speak, and give the beat an "
            "exchange)\n" + "\n".join(f"- {x}" for x in spoken) + "\n\n"
        )
    return (
        "When two sections disagree, the earlier one in this list wins: "
        f"{'WHAT THE AUTHOR ASKS FOR, ' if wish else ''}"
        "LENGTH, THIS SHOT, BEFORE THIS SHOT, SCENE, STORY, STORY SO FAR.\n\n"
        f"{asked}"
        f"STORY\n{told.story}\n\n"
        f"SUBJECTS (assign per beat; exact names)\n{told.people}\n\n"
        f"{told.talks}"
        f"STORY SO FAR\n{told.so_far}\n\n"
        f"SCENE\n{scene['name']} — setting: "
        f"{scene.get('setting') or scene.get('location') or 'unspecified'}\n"
        f"Time: {scene.get('time_of_day') or 'unspecified'}; "
        f"lighting: {scene.get('lighting') or 'unspecified'}; "
        f"mood: {scene.get('mood') or 'unspecified'}\n"
        f"{scene_context_block(outline, scene)}\n"
        f"BEFORE THIS SHOT\n{prev_block}\n"
        f"THIS SHOT\nShot: {panel['action']}\n"
        f"{note}"
        f"Shot subtext: {panel.get('subtext') or 'unspecified'}\n"
        f"{end_line}{turn_line}\n"
        f"NEXT, IN THE SHOT AFTER THIS ONE\n{told.next}\n\n"
        f"LENGTH\nTarget duration: {duration:.0f} seconds\n"
        f"Produce {int(guidance['beats_min'])} to "
        f"{int(guidance['beats_max'])} beats of roughly "
        f"{guidance['beat_asl_s']:.0f} seconds each.\n\n"
        "Write the beat list JSON."
    )


# -- Validators ------------------------------------------------------------


def _loads_array(raw: str) -> Any:
    """Parse a JSON array, salvaging complete leading elements when the
    response was truncated at the token limit mid-element.

    Grammar-constrained output is structurally valid until the exact
    point generation stopped, so trimming back to the last parseable
    element boundary and closing the array recovers everything the model
    finished. Falls through to ``_loads`` (and its truncation-hint
    error) when nothing salvageable remains.
    """
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        pass
    if isinstance(raw, str):
        end = len(raw)
        while True:
            i = raw.rfind("}", 0, end)
            if i < 0:
                break
            end = i
            try:
                data = json.loads(raw[: i + 1] + "]")
            except ValueError:
                # A '}' inside a string, or a nested object whose parent
                # element is itself unclosed — keep walking backwards.
                continue
            if isinstance(data, list) and data:
                return data
    return _loads(raw)


def _loads(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (TypeError, ValueError) as e:
        # A grammar-constrained response can only be malformed when
        # llama-server cut generation off at max_tokens — long output that
        # doesn't end on a JSON closer is the signature of that truncation.
        hint = ""
        if (
            isinstance(raw, str)
            and len(raw) > 200
            and not raw.rstrip().endswith(("}", "]"))
        ):
            hint = " (the response appears truncated at the token limit)"
        raise StoryError(f"response is not valid JSON: {e}{hint}") from e


def _clean(v: Any) -> Optional[str]:
    if isinstance(v, str):
        s = v.strip()
        return s or None
    return None


def validate_outline_response(raw: str) -> Dict[str, Any]:
    data = _loads(raw)
    if not isinstance(data, dict):
        raise StoryError("outline response is not a JSON object")
    logline = _clean(data.get("logline"))
    tone = _clean(data.get("tone"))
    if not logline or not tone:
        raise StoryError("outline is missing logline/tone")
    try:
        duration = float(data.get("duration_target_s") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        duration = 90.0
    subjects = []
    for s in data.get("subjects") or []:
        if not isinstance(s, dict):
            continue
        name = _clean(s.get("name"))
        desc = _clean(s.get("description"))
        if name and desc:
            subjects.append(
                {"name": name, "description": desc, "voice": _clean(s.get("voice"))}
            )
    arc = [
        {"beat": a["beat"], "summary": _clean(a.get("summary")) or ""}
        for a in (data.get("arc") or [])
        if isinstance(a, dict) and a.get("beat") in ARC_BEAT_VALUES
    ]
    if not arc:
        raise StoryError("outline has no arc entries")
    pacing = data.get("pacing")
    if pacing not in PACING_VALUES:
        pacing = "standard"
    people = [
        {
            "name": _clean(p.get("name")),
            **{k: _clean(p.get(k)) for k in ("role", "wants", "manner")},
        }
        for p in data.get("people") or []
        if isinstance(p, dict) and _clean(p.get("name"))
    ]
    shots = [s for s in map(_planned_shot, data.get("shots") or []) if s is not None]
    if shots:
        duration = sum(s["seconds"] for s in shots)
    return {
        "logline": logline,
        "tone": tone,
        "pacing": pacing,
        "duration_target_s": duration,
        "subjects": subjects,
        "people": people,
        "speech": _clean(data.get("speech")),
        "arc": arc,
        "shots": shots,
    }


def _planned_shot(item: Any) -> Optional[Dict[str, Any]]:
    happens = _clean(item.get("happens")) if isinstance(item, dict) else None
    if not happens:
        return None
    try:
        seconds = float(item.get("seconds") or 0)
    except (TypeError, ValueError):
        seconds = 0.0
    return {
        "stage": item.get("stage") if item.get("stage") in ARC_BEAT_VALUES else None,
        "happens": happens,
        **{k: _clean(item.get(k)) for k in ("because", "changes", "talk")},
        "seconds": seconds if seconds > 0 else 10.0,
    }


def settle_plan(outline: Dict[str, Any], max_shot_s: float) -> Dict[str, Any]:
    """The outline with the plan's arithmetic done in code: lengths the video
    model can film, their sum, and one turn at most."""
    shots: List[Dict[str, Any]] = []
    turned = False
    for shot in outline.get("shots") or []:
        seconds = round(max(MIN_SHOT_S, min(float(max_shot_s), shot["seconds"])), 1)
        stage = shot["stage"]
        if stage == "turn" and turned:
            stage = "climax"
        turned = turned or stage == "turn"
        shots.append({**shot, "seconds": seconds, "stage": stage})
    if not shots:
        return outline
    total = round(sum(s["seconds"] for s in shots), 1)
    return {**outline, "shots": shots, "duration_target_s": total}


def assign_shots(
    scenes: Sequence[Mapping[str, Any]], planned: Sequence[Mapping[str, Any]]
) -> List[Dict[str, Any]]:
    """Give each scene its run of the planned shots (``story_shots``) and the arc
    stages they cover. Every shot lands in exactly one scene: a scene that does
    not start after the one before it is dropped."""
    kept: List[Tuple[int, Mapping[str, Any]]] = []
    for scene in scenes:
        start = int(scene.get("first_shot") or 0) if kept else 1
        if not kept or kept[-1][0] < start <= len(planned):
            kept.append((start, scene))
    out: List[Dict[str, Any]] = []
    for i, (start, scene) in enumerate(kept):
        end = kept[i + 1][0] - 1 if i + 1 < len(kept) else len(planned)
        shots = [dict(s) for s in planned[start - 1 : end]]
        stages: List[str] = []
        for s in shots:
            if s.get("stage") and s["stage"] not in stages:
                stages.append(s["stage"])
        row = {k: v for k, v in scene.items() if k != "first_shot"}
        out.append({**row, "story_shots": shots, "arc_beats": stages})
    return out


def _charge(v: Any) -> Optional[int]:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if -5 <= n <= 5 else None


def _shot_number(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def validate_scenes_response(raw: str) -> List[Dict[str, Any]]:
    data = _loads_array(raw)
    if not isinstance(data, list):
        raise StoryError("scenes response is not a JSON array")
    scenes = []
    for sc in data:
        if not isinstance(sc, dict):
            continue
        name = _clean(sc.get("name"))
        if not name:
            continue
        scenes.append(
            {
                "name": name,
                "setting": _clean(sc.get("setting")),
                "location": _clean(sc.get("location")),
                "time_of_day": _clean(sc.get("time_of_day")),
                "mood": _clean(sc.get("mood")),
                "lighting": _clean(sc.get("lighting")),
                "arc_beats": [
                    b for b in (sc.get("arc_beats") or []) if b in ARC_BEAT_VALUES
                ],
                "first_shot": _shot_number(sc.get("first_shot")),
                "charge_in": _charge(sc.get("charge_in")),
                "charge_out": _charge(sc.get("charge_out")),
                "function": (
                    sc.get("function")
                    if sc.get("function") in SCENE_FUNCTION_VALUES
                    else None
                ),
                "brief": _clean(sc.get("brief")),
            }
        )
    if not scenes:
        raise StoryError("no scenes in the response")
    return scenes


def validate_shots_response(
    raw: str, planned: Sequence[Mapping[str, Any]] = ()
) -> List[Dict[str, Any]]:
    """``planned``: the planned shots these were written for, one each. They set
    the length and the turn."""
    data = _loads_array(raw)
    if not isinstance(data, list):
        raise StoryError("shots response is not a JSON array")
    panels: List[Dict[str, Any]] = []
    for p in data:
        if not isinstance(p, dict):
            continue
        action = _clean(p.get("action"))
        if not action:
            continue
        try:
            duration = float(p.get("duration_s") or 0)
        except (TypeError, ValueError):
            duration = 0.0
        panels.append(
            {
                "action": action,
                "duration_s": duration if duration > 0 else 12.0,
                "subtext": _clean(p.get("subtext")),
                "end_state": _clean(p.get("end_state")),
                "is_turn": 1 if p.get("is_turn") else 0,
            }
        )
    if not panels:
        raise StoryError("no shots in the response")
    if planned:
        if len(panels) != len(planned):
            raise StoryError(
                f"the response has {len(panels)} shots for {len(planned)} planned ones"
            )
        for panel, entry in zip(panels, planned):
            panel["duration_s"] = float(entry["seconds"])
            panel["is_turn"] = 1 if entry.get("stage") == "turn" else 0
            panel["story_shot"] = dict(entry)
    return panels


def validate_beats_response(
    raw: str, roster: Mapping[str, int]
) -> Tuple[List[Dict[str, Any]], List[str]]:
    data = _loads_array(raw)
    if not isinstance(data, list):
        raise StoryError("beats response is not a JSON array")
    beats: List[Dict[str, Any]] = []
    warnings: List[str] = []
    for b in data:
        if not isinstance(b, dict):
            continue
        action = _clean(b.get("action"))
        if not action:
            continue
        try:
            duration = float(b.get("duration_s") or 0)
        except (TypeError, ValueError):
            duration = 0.0
        ids: List[int] = []
        for n in b.get("subjects") or []:
            if not isinstance(n, str):
                continue
            key = n.strip().lower()
            if key in roster:
                ids.append(roster[key])
            elif key:
                warnings.append(f"unknown subject {n!r} dropped")
        dialog = []
        for line in b.get("dialog") or []:
            if not isinstance(line, dict):
                continue
            text = _clean(line.get("text"))
            if not text:
                continue
            name = _clean(line.get("subject"))
            dialog.append(
                {
                    "subject_id": roster.get(name.strip().lower()) if name else None,
                    "voice": _clean(line.get("voice")),
                    "delivery": _clean(line.get("delivery")),
                    "language": _clean(line.get("language")) or "English",
                    "text": text,
                }
            )
        beat = {
            "duration_s": duration if duration > 0 else 4.0,
            "action": action,
            "shot_size": (
                b.get("shot_size") if b.get("shot_size") in SHOT_SIZE_VALUES else None
            ),
            "angle": b.get("angle") if b.get("angle") in ANGLE_VALUES else None,
            "lens": b.get("lens") if b.get("lens") in LENS_VALUES else None,
            "subject_ids": ids,
            "camera_motion": (
                b.get("camera_motion")
                if b.get("camera_motion") in CAMERA_MOTION_VALUES
                else None
            ),
            "camera_amplitude": (
                b.get("camera_amplitude")
                if b.get("camera_amplitude") in CAMERA_AMPLITUDE_VALUES
                else None
            ),
            "camera_speed": (
                b.get("camera_speed")
                if b.get("camera_speed") in CAMERA_SPEED_VALUES
                else None
            ),
            "is_cut": 1 if b.get("is_cut") else 0,
            "sound": _clean(b.get("sound")),
            "dialog": dialog,
            "exchange": _clean(b.get("exchange")),
            "light_quality": (
                b.get("light_quality")
                if b.get("light_quality") in LIGHT_QUALITY_VALUES
                else None
            ),
            "emotional_intent": _clean(b.get("emotional_intent")),
            # Asked for so that the model gives a reason (lint_beats reads
            # them); not stored.
            "reveals": _clean(b.get("reveals")),
            "movement_motivation": _clean(b.get("movement_motivation")),
        }
        if beat["camera_motion"] in (None, "static"):
            beat["camera_amplitude"] = None
            beat["camera_speed"] = None
            beat["movement_motivation"] = None
        beats.append(beat)
    if not beats:
        raise StoryError("no beats in the response")
    return beats, warnings


def rescale_beat_durations(
    beats: List[Dict[str, Any]], target_s: float, tolerance: float = 0.25
) -> List[Dict[str, Any]]:
    """Proportionally rescale beat durations to ``target_s`` when their sum
    is outside ``target_s * (1 ± tolerance)``. Arithmetic is always
    code-side (spec §4.4) — never re-prompt the model for math."""
    total = sum(float(b.get("duration_s") or 0) for b in beats)
    if total <= 0 or target_s <= 0:
        return beats
    if abs(total - target_s) <= target_s * tolerance:
        return beats
    factor = target_s / total
    for b in beats:
        b["duration_s"] = round(float(b["duration_s"]) * factor, 1)
    return beats


# -- Cinematic lints (spec §6) ------------------------------------------------
# Each returns human-readable violations phrased as instructions: the
# runner appends them verbatim to a targeted re-roll prompt, and small
# models correct well against specific complaints.

_TIGHTNESS: Dict[str, int] = {v: i for i, v in enumerate(SHOT_SIZE_VALUES)}


def describe_beat_framing(beat: Mapping[str, Any]) -> str:
    """Short framing summary for re-injection into the next beats call."""
    bits = [
        beat.get("shot_size"),
        beat.get("angle"),
        beat.get("lens"),
        beat.get("light_quality"),
    ]
    present = [str(b) for b in bits if b]
    return ", ".join(present) or "unspecified framing"


def lint_scene_dialogue(
    panels: Sequence[Mapping[str, Any]],
    subjects: Sequence[Mapping[str, Any]],
    scene_function: Optional[str],
    *,
    min_dialog_ratio: float = 0.4,
    presence_floor: int = 3,
    max_speaker_share: float = 0.7,
) -> List[str]:
    """Spec Phase B2: scene-scoped dialogue-density lint, run after a
    scene's beats stage. Only fires for a verbal ``scene_function``
    (negotiation/confession/confrontation) with >= 2 character subjects.
    Each ``panels[i]["beats"]`` is a composed beat list. Returns
    warnings (never hard-fails); thresholds are starting points."""
    if scene_function not in VERBAL_FUNCTIONS:
        return []
    characters = castable_subjects(subjects)
    if len(characters) < 2:
        return []
    beats = [b for p in panels for b in (p.get("beats") or [])]
    if not beats:
        return []
    out: List[str] = []
    with_dialog = sum(1 for b in beats if b.get("dialog"))
    ratio = with_dialog / len(beats)
    if ratio < min_dialog_ratio:
        out.append(
            f"a {scene_function} scene must carry dialogue on at least "
            f"{int(min_dialog_ratio * 100)}% of its beats; only "
            f"{with_dialog} of {len(beats)} beats have a spoken line"
        )
    name_by_id = {int(s["id"]): str(s["name"]) for s in characters}
    presence: Dict[int, int] = {}
    lines: Dict[int, int] = {}
    total_lines = 0
    for b in beats:
        for sid in b.get("subject_ids") or []:
            if sid in name_by_id:
                presence[sid] = presence.get(sid, 0) + 1
        for d in b.get("dialog") or []:
            total_lines += 1
            sid = d.get("subject_id")
            if sid in name_by_id:
                lines[sid] = lines.get(sid, 0) + 1
    # The roster also holds things typed as characters ("the brooch"). The
    # outline gives a voice to whoever can speak, so only they are missed.
    voiced = {int(s["id"]) for s in characters if (s.get("voice") or "").strip()}
    for sid, n in presence.items():
        if sid in voiced and n >= presence_floor and lines.get(sid, 0) == 0:
            out.append(
                f"{name_by_id[sid]} is present in {n} beats of this "
                f"{scene_function} scene but never speaks — give them at "
                "least one line"
            )
    if total_lines >= 2:
        for sid, n in lines.items():
            if n / total_lines > max_speaker_share:
                out.append(
                    f"{name_by_id[sid]} holds {n} of {total_lines} lines — "
                    f"no speaker may carry more than "
                    f"{int(max_speaker_share * 100)}% of a scene's dialogue; "
                    "alternate the exchange"
                )
    return out


_LANGUAGE_RE = re.compile(
    r"\b(?:Arabic|Bengali|Bulgarian|Cantonese|Chinese|Croatian|Czech|Danish|Dutch"
    r"|Finnish|French|German|Greek|Hebrew|Hindi|Hungarian|Indonesian|Italian"
    r"|Japanese|Korean|Mandarin|Norwegian|Persian|Polish|Portuguese|Romanian"
    r"|Russian|Serbian|Spanish|Swahili|Swedish|Tagalog|Thai|Turkish|Ukrainian"
    r"|Urdu|Vietnamese)\b"
)
_ENGLISH_RE = re.compile(r"\b(?:the|and|is|to|of|his|her|their|with|has|that)\b", re.I)


def settle_language(outline: Mapping[str, Any], premise: str) -> Dict[str, Any]:
    """``outline`` with its speech in English when the premise is in English and
    never names the other language. The model takes one from the characters'
    names, and keeps it when told. A premise in another language is not judged."""
    out = dict(outline)
    if out.get("speech") and len(_ENGLISH_RE.findall(premise)) >= 3:
        told = premise.lower()
        out["speech"] = _LANGUAGE_RE.sub(
            lambda m: m[0] if m[0].lower() in told else "English", out["speech"]
        )
    return out


def lint_outline(outline: Mapping[str, Any]) -> List[str]:
    return [
        problem
        for s in outline.get("subjects") or []
        for problem in lint_choices(s["name"], s, ("description", "voice"))
    ] + lint_plan(outline)


def lint_plan(outline: Mapping[str, Any]) -> List[str]:
    """Whether the planned shots follow from one another and tell the whole arc."""
    shots = outline.get("shots") or []
    if not shots:
        return []
    out: List[str] = []
    for i, s in enumerate(shots, 1):
        if i > 1 and not s.get("because"):
            out.append(
                f"shot {i} has no because — name the earlier event that makes it "
                "happen, or replace the shot with one that follows from the story"
            )
        changes = s.get("changes")
        if not changes:
            out.append(f"shot {i} has no changes — say what is different afterwards")
        elif _same_words(changes, s["happens"]):
            out.append(
                f"shot {i}'s changes only repeat what happens — say what is "
                "different afterwards, and for whom"
            )
    out.extend(_lint_repeats("shot", [{"action": s["happens"]} for s in shots], ()))
    stages = [a["beat"] for a in outline.get("arc") or []]
    turns = sum(1 for s in shots if s.get("stage") == "turn")
    if "turn" in stages and turns != 1:
        out.append(
            "the arc has a turn, so exactly one shot must have the stage turn (you "
            f"gave it to {turns})"
        )
    if stages and shots[-1].get("stage") != stages[-1]:
        out.append(
            f"the last shot must belong to {stages[-1]}, the end of the arc: the "
            "film stops before its story does"
        )
    return out


def missing_cast(
    outline: Mapping[str, Any], subjects: Sequence[Mapping[str, Any]]
) -> List[str]:
    """The user's own characters whom no planned shot names."""
    shots = outline.get("shots") or []
    if not shots:
        return []
    text = " ".join(
        str(s.get(k) or "")
        for s in shots
        for k in ("happens", "because", "changes", "talk")
    ).lower()
    return [
        str(s["name"])
        for s in castable_subjects(subjects)
        if str(s["name"]).strip().lower() not in text
    ]


def lint_scene_shots(scenes: Sequence[Mapping[str, Any]], planned: int) -> List[str]:
    out: List[str] = []
    before = 0
    for i, scene in enumerate(scenes, 1):
        start = scene.get("first_shot") or 0
        if i == 1 and start != 1:
            out.append("the first scene must start with shot 1")
        elif i > 1 and not before < start <= planned:
            out.append(
                f"scene {i} must start with a shot after shot {before} and no later "
                f"than shot {planned}; you gave {start or 'none'}"
            )
        before = max(before, start)
    return out


def lint_scene_charges(
    scenes: Sequence[Mapping[str, Any]], arc: Sequence[Mapping[str, Any]]
) -> List[str]:
    out: List[str] = []
    expected = [a["beat"] for a in arc if isinstance(a, dict) and a.get("beat")]
    got = [b for sc in scenes for b in (sc.get("arc_beats") or [])]
    if expected and got != expected:
        out.append(
            "the scenes' arc_beats concatenated in scene order must be "
            f"exactly {expected} (every outline arc entry in exactly one "
            f"scene, in story order, no gaps); you produced {got}"
        )
    charges = [(sc.get("charge_in"), sc.get("charge_out")) for sc in scenes]
    for i, (cin, cout) in enumerate(charges, 1):
        if cin is None or cout is None:
            out.append(f"scene {i} is missing charge_in/charge_out")
    for i in range(1, len(charges)):
        prev_out, cur_in = charges[i - 1][1], charges[i][0]
        if prev_out is not None and cur_in is not None and prev_out != cur_in:
            out.append(
                f"scene {i + 1} charge_in={cur_in} but scene {i} "
                f"charge_out={prev_out} — the chain must be continuous"
            )
    swings = [
        abs(cout - cin) for cin, cout in charges if cin is not None and cout is not None
    ]
    turn_idx = next(
        (i for i, sc in enumerate(scenes) if "turn" in (sc.get("arc_beats") or [])),
        None,
    )
    if turn_idx is not None and swings:
        cin, cout = charges[turn_idx]
        if cin is not None and cout is not None and abs(cout - cin) < max(swings):
            out.append(
                f"the turn scene (scene {turn_idx + 1}) must have the "
                "largest charge swing of any scene; another scene swings "
                "harder"
            )
    first_in = charges[0][0] if charges else None
    last_out = charges[-1][1] if charges else None
    if (
        first_in is not None
        and last_out is not None
        and first_in != 0
        and last_out != 0
        and (first_in > 0) == (last_out > 0)
    ):
        out.append("the story must not end on the same charge polarity it opened on")
    return out


def lint_shots(
    panels: Sequence[Mapping[str, Any]],
    scene_is_turn: bool,
    earlier: Sequence[str] = (),
) -> List[str]:
    """``earlier``: the actions of the film's shots before these."""
    out: List[str] = []
    if scene_is_turn:
        turns = sum(1 for p in panels if p.get("is_turn"))
        if turns != 1:
            out.append(
                "this scene contains the story's turn: exactly one shot "
                f"must set is_turn true (you marked {turns})"
            )
    for i, p in enumerate(panels, 1):
        sub = (p.get("subtext") or "").strip()
        if not sub:
            out.append(f"shot {i} has an empty subtext")
        elif sub.lower() == (p.get("action") or "").strip().lower():
            out.append(
                f"shot {i}'s subtext restates its action — subtext is what "
                "the shot means but does not show"
            )
        if not (p.get("end_state") or "").strip():
            out.append(
                f"shot {i} has an empty end_state — say where each person is "
                "when it ends, their posture and what they hold"
            )
        out.extend(lint_choices(f"shot {i}", p, ("action", "end_state")))
    out.extend(_lint_repeats("shot", panels, earlier))
    return out


def _content_words(text: Any) -> frozenset:
    """A text's words worth comparing: no short words, no plural or verb s."""
    words = re.findall(r"[^\W\d_]{4,}", str(text or "").lower())
    return frozenset(w.rstrip("s") for w in words)


def _same_words(a: Any, b: Any) -> bool:
    one, two = _content_words(a), _content_words(b)
    return len(one) >= 3 and len(one & two) >= 0.75 * len(one | two)


def _lint_repeats(
    kind: str, items: Sequence[Mapping[str, Any]], earlier: Sequence[str]
) -> List[str]:
    """Actions that say nearly the same as one before them."""
    out: List[str] = []
    seen = [_content_words(a) for a in earlier]
    for i, item in enumerate(items, 1):
        words = _content_words(item.get("action"))
        if len(words) >= 3 and any(
            len(words & s) >= 0.75 * len(words | s) for s in seen
        ):
            out.append(
                f"{kind} {i} repeats an action that already happened: "
                f'"{item["action"]}" — move the story on instead'
            )
        seen.append(words)
    return out


def lint_beats(
    beats: Sequence[Mapping[str, Any]],
    *,
    is_turn_panel: bool,
    is_scene_opener: bool,
    prev_shot_sizes: Sequence[Optional[str]] = (),
    prev_actions: Sequence[str] = (),
    continues_from: Optional[Mapping[str, Any]] = None,
    planned_talk: Optional[str] = None,
) -> List[str]:
    """``prev_actions``: the beats of the scene's earlier shots.
    ``planned_talk``: what people talk about in this shot, by the film's plan.
    ``continues_from``: the last beat of the clip this one carries on from
    without a cut. Its framing is held, so the rules that want another one do
    not count the join."""
    out: List[str] = _lint_repeats("beat", beats, prev_actions)
    if continues_from is not None:
        prev_shot_sizes, is_scene_opener = (), False
        if beats:
            wrong = [
                f"{k} {continues_from[k]}"
                for k in _HELD_FIELDS
                if continues_from.get(k) and beats[0].get(k) != continues_from[k]
            ]
            if wrong or beats[0].get("is_cut"):
                out.append(
                    "beat 1 carries on in the previous clip's framing: use is_cut "
                    + ", ".join(["false", *wrong])
                )
    sizes = list(prev_shot_sizes) + [b.get("shot_size") for b in beats]
    run = 1
    for i in range(1, len(sizes)):
        if sizes[i] is not None and sizes[i] == sizes[i - 1]:
            run += 1
        else:
            run = 1
        if run == 3:
            out.append(
                f'three consecutive beats use shot_size "{sizes[i]}" — '
                "never the same shot size three beats running; vary the "
                "framing"
            )
    if is_scene_opener and beats:
        if beats[0].get("shot_size") not in ("WS", "EWS"):
            out.append(
                "the first beat of a scene's opening shot must establish "
                "the space wide: use WS or EWS"
            )
    if is_spoken(planned_talk) and not any(
        is_spoken(b.get("exchange"), b.get("action")) for b in beats
    ):
        out.append(
            f"people talk in this shot ({planned_talk}) but no beat has an exchange "
            "in which somebody speaks — give one to the beat where they say it"
        )
    for i, b in enumerate(beats, 1):
        out.extend(
            lint_choices(f"beat {i}", b, ("action", "emotional_intent", "sound"))
        )
        spoken = says_speech(b.get("action")) or says_speech(b.get("emotional_intent"))
        if spoken and not (b.get("exchange") or "").strip():
            out.append(
                f'beat {i} says that someone speaks ("{spoken}") but has no '
                "exchange — describe the exchange, or describe what they do "
                "without speaking"
            )
        motion = b.get("camera_motion")
        if (
            motion
            and motion != "static"
            and not (b.get("movement_motivation") or "").strip()
        ):
            out.append(
                f'beat {i} has camera_motion "{motion}" but empty '
                "movement_motivation — name what in the subject's behavior "
                'or emotional state pulls the camera, or use "static"'
            )
        if not (b.get("reveals") or "").strip():
            out.append(
                f"beat {i} has an empty reveals — state what this beat "
                "shows that the previous beat did not"
            )
    if is_turn_panel and len(beats) > 1 and continues_from is None:
        indexed = [
            (i, _TIGHTNESS[b["shot_size"]])
            for i, b in enumerate(beats)
            if b.get("shot_size") in _TIGHTNESS
        ]
        if indexed and min(indexed, key=lambda t: t[1])[0] == 0:
            out.append(
                "this shot is the story's turn: its tightest framing must "
                "land on the beat where the turn hits, not on beat 1"
            )
    return out
