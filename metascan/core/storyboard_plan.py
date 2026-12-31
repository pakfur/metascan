"""What in a storyboard is out of date after an edit, and the pure half of
rewriting the story forward from an edited step.

A plan step is a shot. Every stage stores a fingerprint of what it read
(``panels.beats_input_hash``, ``panels.video_input_hash``); comparing it with
the board as it is now says what an edit left behind. No fingerprint means
"unknown", never "stale": boards from before fingerprints are left alone until
something on them is edited (``missing_fingerprints``).

Pure module (no I/O): ``storyboard_rewrite`` makes the calls and writes.
"""

from __future__ import annotations

import hashlib
import json
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from metascan.core import clip_endings as endings
from metascan.core import clip_joins as joins
from metascan.core import h3_compiler as h3
from metascan.core import storyboard_context as context
from metascan.core import storyboard_dialogue as talk
from metascan.core import storyboard_story as story

# What the user edits when they change a step, and what a rewrite returns.
PLAN_FIELDS: Tuple[str, ...] = ("action", "subtext", "end_state", "is_turn")
# The scene fields the shots are written from.
SCENE_PLAN_FIELDS: Tuple[str, ...] = (
    "brief",
    "setting",
    "location",
    "mood",
    "time_of_day",
    "function",
)

# Fingerprint of beats or a prompt known to be too old: matches nothing.
OUTDATED = "outdated"
# ``panels.beats_take`` of beats the user chose to keep, whatever the shot before
# them shows. Else it is the take they were written from.
KEEP_BEATS = 0

_STORY_FIELDS = ("action", "emotional_intent")
_CAMERA_FIELDS = (
    "is_cut",
    "shot_size",
    "angle",
    "lens",
    "light_quality",
    "camera_motion",
    "camera_amplitude",
    "camera_speed",
)
_BEAT_PROMPT_FIELDS = (
    *_STORY_FIELDS,
    *_CAMERA_FIELDS,
    "duration_s",
    "subject_ids",
    "sound",
)
# What a clip that continues takes over from the end of the one before it.
_HELD_BEAT_FIELDS = (
    "shot_size",
    "angle",
    "lens",
    "camera_motion",
    "camera_amplitude",
    "camera_speed",
)
_LINE_FIELDS = ("subject_id", "voice", "delivery", "language", "text")
_SUBJECT_FIELDS = (
    "id",
    "name",
    "description",
    "voice",
    "reference_path",
    "reference_path_2",
    "voice_ref_path",
    "sheet_ref",
    "pov_ref",
    "sort_order",
)
_SCENE_PROMPT_FIELDS = (
    "name",
    "setting",
    "location",
    "time_of_day",
    "lighting",
    "mood",
    "reference_path",
)
_SCENE_BEATS_FIELDS = (
    "brief",
    "setting",
    "location",
    "time_of_day",
    "lighting",
    "mood",
)


def _digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=True, default=str)
    return hashlib.sha256(text.encode("ascii")).hexdigest()[:32]


def _pick(row: Mapping[str, Any], fields: Sequence[str]) -> List[Any]:
    # Empty text and NULL read the same in every prompt.
    return [row.get(f) or None for f in fields]


def plan_of(panel: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        f: (int(panel.get(f) or 0) if f == "is_turn" else panel.get(f) or None)
        for f in PLAN_FIELDS
    }


def scene_plan_of(scene: Mapping[str, Any]) -> Dict[str, Any]:
    return {f: scene.get(f) or None for f in SCENE_PLAN_FIELDS}


def story_of(board: Mapping[str, Any]) -> Dict[str, Any]:
    """What the scenes are written from: the premise and the outline's text."""
    raw = board.get("outline") or ""
    try:
        outline = json.loads(raw)
    except (TypeError, ValueError):
        outline = None
    if not isinstance(outline, dict):
        outline = {"logline": raw}
    arc = outline.get("arc")
    people = "; ".join(
        f"{p.get('name')}: "
        + ", ".join(str(p[k]) for k in ("role", "wants", "manner") if p.get(k))
        for p in outline.get("people") or []
        if isinstance(p, dict)
    )
    speech = outline.get("speech")
    return {
        "premise": story.premise_text(board.get("source_text")) or None,
        "logline": outline.get("logline") or None,
        "tone": outline.get("tone") or None,
        "arc": "; ".join(
            f"{a.get('beat')}: {a.get('summary') or ''}"
            for a in (arc if isinstance(arc, list) else [])
            if isinstance(a, dict)
        )
        or None,
        # Only where there are any: an older outline still equals its copy.
        **({"people": people} if people else {}),
        **({"speech": speech} if speech else {}),
    }


def panel_subjects(
    tree: Mapping[str, Any], panel: Mapping[str, Any]
) -> List[Dict[str, Any]]:
    """The subjects a shot's prompt and uploads must account for: everyone its
    beats cast or give a line, in roster order."""
    wanted: Set[Any] = set()
    for beat in panel.get("beats") or []:
        wanted.update(beat.get("subject_ids") or [])
        wanted.update(
            d["subject_id"]
            for d in beat.get("dialog") or []
            if d.get("subject_id") is not None
        )
    return [s for s in tree["subjects"] if s["id"] in wanted]


def _index_of(scene: Mapping[str, Any], panel: Mapping[str, Any]) -> int:
    return next((i for i, p in enumerate(scene["panels"]) if p["id"] == panel["id"]), 0)


def beats_hash(
    tree: Mapping[str, Any], scene: Mapping[str, Any], panel: Mapping[str, Any]
) -> str:
    """What the beats call reads that belongs to the scene and its shots. The
    premise and outline are left out (``outline_stale`` covers them), and so are
    the roster's descriptions, which do not change what happens. So is what a
    take's ending really shows: a render must not outdate the beats it films."""
    i = _index_of(scene, panel)
    before = _pick(scene["panels"][i - 1], ("action", "end_state")) if i else None
    read = [plan_of(panel), _pick(scene, _SCENE_BEATS_FIELDS), before]
    join = joins.board_join(tree, scene, panel)
    if join.previous is not None and not join.new_place:
        last = (join.previous.get("beats") or [{}])[-1]
        read.append(
            [
                "continues",
                _pick(join.previous, ("action", "end_state")),
                _pick(last, _HELD_BEAT_FIELDS),
            ]
        )
    return _digest(read)


def video_parts(
    tree: Mapping[str, Any], scene: Mapping[str, Any], panel: Mapping[str, Any]
) -> Dict[str, str]:
    """Everything the H3 compiler reads for a shot, hashed in named parts so that
    a change can be named, except the ambience of the shot before it: that would
    make one changed sound recompile a whole scene."""
    join = joins.board_join(tree, scene, panel)
    timing = join.timing
    opening: Any = None
    if join.previous is not None:
        moment = endings.opening_of(tree, scene, panel, join)
        opening = [moment.moment if moment else ""]
        if moment and moment.first_action:
            opening.append(["first action", moment.first_action])
        if timing.opening:
            last = (join.previous.get("beats") or [{}])[-1]
            opening += _pick(last, ("shot_size", "angle", "lens", "subject_ids"))
        if join.new_place:
            opening.append("new place")
    beats = panel.get("beats") or []
    # A prompt the user wrote holds its own music, and the scene's may be chosen
    # later, by the first compile of another shot.
    music = None if panel.get("video_prompt_locked") else scene.get("music") or None
    parts: Dict[str, Any] = {
        "look": _pick(tree, ("video_mode", "style_block")),
        "scene": _pick(scene, _SCENE_PROMPT_FIELDS),
        "beats": len(beats),
        "story": [panel.get("action"), [_pick(b, _STORY_FIELDS) for b in beats]],
        "camera": [_pick(b, _CAMERA_FIELDS) for b in beats],
        "dialogue": [
            [_pick(d, _LINE_FIELDS) for d in b.get("dialog") or []] for b in beats
        ],
        "sound": [music, [b.get("sound") or None for b in beats]],
        "length": [
            round(joins.wanted_s(panel) * joins.FPS),
            [b.get("duration_s") or None for b in beats],
        ],
        "cast": [
            [_pick(s, _SUBJECT_FIELDS) for s in panel_subjects(tree, panel)],
            [b.get("subject_ids") or None for b in beats],
        ],
        "start": panel.get("video_anchor") or None,
        "join": [timing.held, timing.opening, opening],
        "tail": timing.dropped,
    }
    return {name: _digest(value) for name, value in parts.items()}


def video_hash(
    tree: Mapping[str, Any], scene: Mapping[str, Any], panel: Mapping[str, Any]
) -> str:
    return _digest(video_parts(tree, scene, panel))


def sound_hash(scene: Mapping[str, Any], panel: Mapping[str, Any]) -> str:
    """What the sound call reads. While it holds, a recompile can keep the
    sound sections it has and needs no model."""
    return _digest(
        [
            _pick(scene, ("setting", "location", "time_of_day", "mood")),
            [_pick(b, ("action", "sound")) for b in panel.get("beats") or []],
        ]
    )


def kept_sound(
    scene: Mapping[str, Any], panel: Mapping[str, Any]
) -> Optional[Tuple[str, str]]:
    """The (soundscape, music) of the shot's prompt when both still hold."""
    document = panel.get("video_prompt") or ""
    if not document or panel.get("video_sound_hash") != sound_hash(scene, panel):
        return None
    soundscape = h3.soundscape_of(document)
    music = scene.get("music") or h3.music_of(document)
    return (soundscape, music) if soundscape and music else None


def beats_stale(
    tree: Mapping[str, Any], scene: Mapping[str, Any], panel: Mapping[str, Any]
) -> bool:
    known = panel.get("beats_input_hash")
    return bool(
        known and panel.get("beats") and known != beats_hash(tree, scene, panel)
    )


def _seconds(value: Any) -> str:
    return str(value or "").replace("T", " ")


def _older_than_beats(
    tree: Mapping[str, Any], scene: Mapping[str, Any], panel: Mapping[str, Any]
) -> bool:
    """The evidence a prompt without a fingerprint leaves."""
    if joins.join_stale(panel, joins.board_join(tree, scene, panel)):
        return True
    at = _seconds(panel.get("video_compiled_at"))
    return bool(at) and any(
        _seconds(b.get("updated_at")) > at for b in panel.get("beats") or []
    )


def prompt_stale(
    tree: Mapping[str, Any], scene: Mapping[str, Any], panel: Mapping[str, Any]
) -> bool:
    if not (panel.get("video_prompt") or "").strip():
        return False
    known = panel.get("video_input_hash")
    if known:
        return bool(known != video_hash(tree, scene, panel))
    return _older_than_beats(tree, scene, panel)


def missing_fingerprints(tree: Mapping[str, Any]) -> Dict[int, Dict[str, str]]:
    """The fingerprints to store just before an edit, for what has none: the
    board as it is becomes what later edits are compared with."""
    out: Dict[int, Dict[str, str]] = {}
    for scene in tree["scenes"]:
        for panel in scene["panels"]:
            new: Dict[str, str] = {}
            if panel.get("beats") and not panel.get("beats_input_hash"):
                new["beats_input_hash"] = beats_hash(tree, scene, panel)
            if panel.get("video_prompt") and not panel.get("video_input_hash"):
                if _older_than_beats(tree, scene, panel):
                    new["video_input_hash"] = OUTDATED
                else:
                    new["video_input_hash"] = video_hash(tree, scene, panel)
                    new["video_sound_hash"] = sound_hash(scene, panel)
            if new:
                out[panel["id"]] = new
    return out


# -- What a rewrite must leave alone ------------------------------------------


def shot_kept(
    panel: Mapping[str, Any],
    rendering: AbstractSet[int] = frozenset(),
    include_rendered: bool = False,
) -> Optional[str]:
    """Why a rewrite keeps a shot's text, or None when it may change it."""
    if panel.get("plan_locked"):
        return "locked"
    if panel["id"] in rendering:
        return "rendering"
    if panel.get("videos") and not include_rendered:
        return "rendered"
    return None


def beats_kept(panel: Mapping[str, Any]) -> Optional[str]:
    """Why a rewrite keeps a shot's beats, or None when it may replace them."""
    beats = panel.get("beats") or []
    if any(b.get("images") for b in beats):
        return "images"
    if any(b.get("prompt_locked") for b in beats):
        return "locked prompt"
    if panel.get("beats_source") == "user" or any(
        talk.has_user_lines(b) for b in beats
    ):
        return "edited"
    return None


def own_text(panel: Mapping[str, Any]) -> bool:
    """True when the shot's text, beats or lines are the user's, so that a change
    elsewhere in the story does not rewrite them."""
    return bool(
        panel.get("plan_locked")
        or panel.get("beats_source") == "user"
        or any(talk.has_user_lines(b) for b in panel.get("beats") or [])
    )


def rebeat_due(
    tree: Mapping[str, Any], scene: Mapping[str, Any], panel: Mapping[str, Any]
) -> bool:
    """True when a render writes the shot's beats again first: it carries on from
    the shot before, and its beats were not written from how the take it starts
    from really ends. Without a take yet, there will be one by then."""
    join = joins.board_join(tree, scene, panel)
    if (
        join.previous is None
        or join.new_place
        or not panel.get("beats")
        or not tree.get("outline")
        or scene.get("template_id")
        or panel.get("video_prompt_locked")
        or panel.get("beats_take") == KEEP_BEATS
        or beats_kept(panel) is not None
    ):
        return False
    take = joins.chosen_take(join.previous)
    return take is None or panel.get("beats_take") != take["id"]


# Stored for this module only; clients get the flags of ``annotate_plan``.
INTERNAL_FIELDS: Tuple[str, ...] = (
    "rewrite_from",
    "beats_input_hash",
    "beats_take",
    "video_input_hash",
    "video_sound_hash",
)


def edit_marks(
    row: Mapping[str, Any], before: Mapping[str, Any], after: Mapping[str, Any]
) -> Dict[str, Any]:
    """What to store with an edit that changes a plan step from ``before`` to
    ``after``: the text the later steps still follow, until they follow again.
    An edit taken back leaves nothing to follow."""
    base = parse_plan(row.get("rewrite_from")) or dict(before)
    return {"rewrite_from": None if base == dict(after) else json.dumps(base)}


def _annotate_opening(
    tree: Mapping[str, Any], scene: Mapping[str, Any], panel: Dict[str, Any]
) -> None:
    """Add to ``panel["join"]`` what the shot header says about a continued shot:
    the two framings, whether a render writes its beats again, and else why the
    take cannot lead into this shot."""
    shown = panel.get("join")
    if shown is None:
        return
    join = joins.board_join(tree, scene, panel)
    shown["previous_framing"] = shown["framing"] = None
    shown["conflict"] = shown["first_action"] = shown["rebeat"] = None
    if join.previous is None:
        return
    opening = endings.opening_of(tree, scene, panel, join)
    last, first = (
        (p.get("beats") or [{}])[at] for p, at in ((join.previous, -1), (panel, 0))
    )
    shown["previous_framing"] = h3.framing_phrase(last) or None
    shown["framing"] = h3.framing_phrase(first) or None
    if rebeat_due(tree, scene, panel):
        shown["rebeat"] = "take" if joins.chosen_take(join.previous) else "plan"
        return  # what was said about the old first beat is moot
    shown["conflict"] = opening.conflict if opening else None
    shown["first_action"] = opening.first_action if opening else None


def annotate_plan(tree: Dict[str, Any]) -> Dict[str, Any]:
    """Attach what the UI shows, and drop the stored fingerprints."""
    for scene in tree["scenes"]:
        panels = scene["panels"]
        fixed_scene = bool(scene.get("template_id"))
        is_open = [not fixed_scene and shot_kept(p) is None for p in panels]
        for i, panel in enumerate(panels):
            panel["beats_stale"] = beats_stale(tree, scene, panel)
            panel["prompt_stale"] = prompt_stale(tree, scene, panel)
            panel["own_text"] = own_text(panel)
            panel["rewrite_due"] = bool(panel.get("rewrite_from")) and any(
                is_open[i + 1 :]
            )
            _annotate_opening(tree, scene, panel)
        scene["rewrite_due"] = bool(scene.get("rewrite_from")) and any(is_open)
        scene.pop("rewrite_from", None)
        scene["story_changed"] = scene.pop("story_from", None) is not None
    tree["story_undo"] = bool(tree.pop("story_before", None)) and any(
        s["story_changed"] for s in tree["scenes"]
    )
    for scene in tree["scenes"]:
        for panel in scene["panels"]:
            for key in INTERNAL_FIELDS:
                panel.pop(key, None)
            for video in panel.get("videos") or []:
                video.pop("ending", None)
    return tree


# -- The rewrite call ----------------------------------------------------------


def replan_grammar(numbers: Sequence[int], with_brief: bool) -> str:
    """One entry per open shot, in order: kept as it is, or written anew."""
    rules = story._COMMON_RULES.replace("{{", "{").replace("}}", "}")
    parts: List[str] = []
    if with_brief:
        parts.append('"\\"brief\\"" ws ":" ws string ws "," ws')
    entries = ' ws "," ws '.join(f"shot{n}" for n in numbers)
    parts.append(f'"\\"shots\\"" ws ":" ws "[" ws {entries} ws "]"')
    lines = [f'root ::= "{{" ws {" ".join(parts)} ws "}}"']
    for n in numbers:
        lines.append(
            f'shot{n} ::= "{{" ws "\\"shot\\"" ws ":" ws "{n}" ws "," ws '
            '( "\\"keep\\"" ws ":" ws "true" | plan ) ws "}"'
        )
    lines.append(
        'plan ::= "\\"action\\"" ws ":" ws string ws "," ws '
        '"\\"subtext\\"" ws ":" ws string ws "," ws '
        '"\\"end_state\\"" ws ":" ws string ws "," ws '
        '"\\"is_turn\\"" ws ":" ws boolean'
    )
    return "\n".join(lines) + "\n" + rules


def validate_replan(
    raw: str,
    scene: Mapping[str, Any],
    numbers: Sequence[int],
    with_brief: bool,
) -> Tuple[Optional[str], Dict[int, Dict[str, Any]]]:
    """(new brief, {shot number: its new plan}); a shot that is kept, or came
    back word for word, is left out."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise story.StoryError(f"response is not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("shots"), list):
        raise story.StoryError("the rewrite is not an object with a shots list")
    panels = scene["panels"]
    allowed = set(numbers)
    turn_scene = "turn" in (scene.get("arc_beats") or [])
    turn_taken = any(
        p.get("is_turn") for i, p in enumerate(panels, 1) if i not in allowed
    )
    out: Dict[int, Dict[str, Any]] = {}
    for item in data["shots"]:
        n = item.get("shot") if isinstance(item, dict) else None
        if not isinstance(n, int) or n not in allowed or item.get("keep"):
            continue
        old = plan_of(panels[n - 1])
        action = str(item.get("action") or "").strip()
        if not action:
            continue
        new = {
            "action": action,
            "subtext": str(item.get("subtext") or "").strip() or None,
            "end_state": str(item.get("end_state") or "").strip() or None,
            "is_turn": int(bool(item.get("is_turn")) and turn_scene and not turn_taken),
        }
        if new != old:
            out[n] = new
    brief = str(data.get("brief") or "").strip() if with_brief else ""
    if brief == (scene.get("brief") or ""):
        brief = ""
    return brief or None, out


def lint_replan(
    scene: Mapping[str, Any], changes: Mapping[int, Mapping[str, Any]]
) -> List[str]:
    """The shots stage's rules, over the scene as it would be, about the shots
    that were written anew."""
    merged = [{**p, **changes.get(i, {})} for i, p in enumerate(scene["panels"], 1)]
    untouched = tuple(
        f"shot {i}{end}"
        for i in range(1, len(merged) + 1)
        if i not in changes
        for end in (" ", "'", ":")
    )
    turn_scene = "turn" in (scene.get("arc_beats") or [])
    return [
        v
        for v in story.lint_shots(merged, bool(changes) and turn_scene)
        if not v.startswith(untouched)
    ]


_STORY_LABELS = {
    "premise": "Premise",
    "logline": "Logline",
    "tone": "Tone",
    "arc": "Arc",
    "people": "People",
    "speech": "How the film talks",
}


def _shot_block(n: int, panel: Mapping[str, Any], status: str) -> str:
    turn = " This is the story's TURN." if panel.get("is_turn") else ""
    return (
        f"Shot {n} [{status}], {float(panel.get('duration_s') or 12.0):.0f} seconds."
        f"{turn}\n"
        f"  Action: {panel['action']}\n"
        f"  Subtext: {panel.get('subtext') or 'not written'}\n"
        f"  Ends with: {panel.get('end_state') or 'not written'}"
    )


def _change_lines(
    before: Mapping[str, Any], now: Mapping[str, Any], labels: Mapping[str, str]
) -> List[str]:
    return [
        f"  {label}, before: {before.get(f) or 'nothing'}\n"
        f"  {label}, now: {now.get(f) or 'nothing'}"
        for f, label in labels.items()
        if (before.get(f) or None) != (now.get(f) or None)
    ]


_SHOT_LABELS = {
    "action": "Action",
    "subtext": "Subtext",
    "end_state": "Ends with",
    "is_turn": "Is the turn",
}
_SCENE_LABELS = {
    "brief": "Brief",
    "setting": "Setting",
    "location": "Location",
    "mood": "Mood",
    "time_of_day": "Time",
    "function": "Function",
}


def build_replan_user_prompt(
    tree: Mapping[str, Any],
    scene: Mapping[str, Any],
    numbers: Sequence[int],
    *,
    with_brief: bool = False,
    after_rewrite: bool = False,
    follow_story: bool = False,
) -> str:
    """``after_rewrite``: the scene before this one was changed, and this scene
    is rewritten to follow from it. ``follow_story``: the premise or the outline
    was changed, and the scene is brought in line with it."""
    scenes = tree["scenes"]
    at = next(i for i, s in enumerate(scenes) if s["id"] == scene["id"])
    changes: List[str] = []
    told = parse_plan(scene.get("story_from")) if follow_story else None
    if told:
        now = story_of(tree)
        lines = _change_lines(told, now, _STORY_LABELS)
        if lines:
            if told.get("premise") != now["premise"]:
                lines.append(
                    "  The outline and this scene's brief may still tell the old "
                    "story. Where they do, the premise as it is now wins."
                )
            changes.append("The story itself:\n" + "\n".join(lines))
    before_scene = parse_plan(scene.get("rewrite_from"))
    if before_scene is not None:
        lines = _change_lines(before_scene, scene_plan_of(scene), _SCENE_LABELS)
        if lines:
            changes.append("The scene itself:\n" + "\n".join(lines))
    for i, panel in enumerate(scene["panels"], 1):
        before = parse_plan(panel.get("rewrite_from"))
        if before is not None:
            lines = _change_lines(before, plan_of(panel), _SHOT_LABELS)
            if lines:
                changes.append(f"Shot {i}:\n" + "\n".join(lines))
    if after_rewrite:
        changes.append(
            "The scene before this one was changed. BEFORE THIS SCENE shows how "
            "it plays now."
        )
    if not changes:
        changes.append("An earlier step was edited. FIXED shots are as they should be.")

    if at:
        previous = scenes[at - 1]
        shown = previous["panels"] if after_rewrite else previous["panels"][-1:]
        before_text = f"{previous['name']}\n" + "\n".join(
            f"- {p['action']} Ends with: {p.get('end_state') or 'not written'}"
            for p in shown
        )
    else:
        before_text = "(this is the first scene)"
    following = scenes[at + 1] if at + 1 < len(scenes) else None
    after_text = (
        f"{following['name']}: {following.get('brief') or 'no brief'}"
        if following
        else "(this is the last scene)"
    )
    open_set = set(numbers)
    shots = "\n".join(
        _shot_block(i, p, "OPEN" if i in open_set else "FIXED")
        for i, p in enumerate(scene["panels"], 1)
    )
    turn = (
        "This scene contains the story's TURN: exactly one of its shots is the turn."
        if "turn" in (scene.get("arc_beats") or [])
        else "This scene does not contain the story's turn: is_turn is always false."
    )
    asked = ", ".join(str(n) for n in numbers)
    film = context.tell(
        tree,
        scene,
        before=0,
        after=len(scene["panels"]),
        about=" ".join(str(p["action"]) for p in scene["panels"]),
    )
    brief_line = (
        "Also return the scene's brief: word for word if it still holds, "
        "otherwise rewritten for the story as it is now.\n"
        if with_brief
        else ""
    )
    return (
        "When two sections disagree, the earlier one in this list wins: "
        "WHAT CHANGED, FIXED shots, SCENE, STORY, STORY SO FAR, OPEN shots.\n\n"
        f"STORY\n{film.story}\n\n"
        f"SUBJECTS (use these exact names)\n{film.people}\n\n"
        f"{film.talks}"
        f"STORY SO FAR\n{film.so_far}\n\n"
        f"BEFORE THIS SCENE\n{before_text}\n\n"
        f"SCENE\n{scene['name']} — "
        f"{scene.get('setting') or scene.get('location') or 'unspecified'}\n"
        f"Brief: {scene.get('brief') or 'none'}\n"
        f"Mood: {scene.get('mood') or 'unspecified'}; "
        f"lighting: {scene.get('lighting') or 'unspecified'}; "
        f"time: {scene.get('time_of_day') or 'unspecified'}\n{turn}\n\n"
        f"THE SCENE AFTER IT\n{after_text}\n\n"
        f"WHAT CHANGED\n{chr(10).join(changes)}\n\n"
        f"SHOTS, IN ORDER\n{shots}\n\n"
        f"{brief_line}"
        f"Return one entry for each OPEN shot, in order: {asked}."
    )


def parse_plan(raw: Any) -> Optional[Dict[str, Any]]:
    """A stored ``rewrite_from``: the step as it was before the edit."""
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}
