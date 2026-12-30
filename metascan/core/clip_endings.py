"""What a continued clip opens on: the last moment of the clip before it.

Until that clip is rendered this is the plan (the shot's ``end_state``). Once
there is a take, the vision model looks at its last frames and what it saw wins:
H3 does not always end where the script says. The reading is stored on the take
(``panel_videos.ending``), so the prompt compiler stays a pure function of the
board and one take is only looked at once.

Pure module (no I/O): ``StoryboardRunner`` grabs the frames and asks the model.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence

from metascan.core import clip_joins as joins
from metascan.core import h3_compiler as h3

# How the last moments are sampled, oldest first. The last picture is the last
# frame the next clip is given.
FRAME_COUNT = 5
SPAN_S = 2.0
MAX_MOMENT_CHARS = 700
MAX_STEP_CHARS = 250
MAX_ACTION_CHARS = 500

_JSON_RULES = r"""
nullable ::= string | "null"
string ::= "\"" char* "\""
char ::= [^"\\\x7F\x00-\x1F] | "\\" (["\\bfnrt] | "u" [0-9a-fA-F] [0-9a-fA-F] [0-9a-fA-F] [0-9a-fA-F])
ws ::= [ \t\n]*
"""


def _grammar(**fields: str) -> str:
    body = ' "," ws '.join(
        f'"\\"{name}\\"" ws ":" ws {rule} ws' for name, rule in fields.items()
    )
    return f'root ::= "{{" ws {body} "}}"' + _JSON_RULES


ENDING_GRAMMAR = _grammar(moment="string")
BRIDGE_GRAMMAR = _grammar(
    check="string", conflict="nullable", missing_step="nullable", instead="nullable"
)


def __getattr__(name: str) -> str:
    # Resolved at every access, so an edited prompt file is picked up.
    if name in ("CLIP_ENDING_SYSTEM", "CLIP_BRIDGE_SYSTEM"):
        from metascan.core.prompt_store import get_prompt_store

        return get_prompt_store().get(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class EndingError(ValueError):
    """The model's description of an ending could not be used."""


@dataclass(frozen=True)
class Opening:
    """The moment a continued shot starts in."""

    moment: str  # "" when nothing is known
    seen: bool = False  # read from the take, not from the plan
    conflict: Optional[str] = None  # why the shot cannot start from it
    # The first beat's action, told so that it begins in this moment. For the
    # video prompt only: the beat keeps what was planned.
    first_action: Optional[str] = None


def _first_action(panel: Mapping[str, Any]) -> str:
    beats = panel.get("beats") or []
    return str((beats[0] if beats else panel).get("action") or "")


def _second_action(panel: Mapping[str, Any]) -> str:
    beats = panel.get("beats") or []
    return str(beats[1].get("action") or "") if len(beats) > 1 else ""


def _start_key(panel: Mapping[str, Any]) -> str:
    """What the first action and the conflict were judged against."""
    read = json.dumps([_first_action(panel), _second_action(panel)])
    return hashlib.sha256(read.encode("utf-8")).hexdigest()[:16]


def stored_reading(
    tree: Mapping[str, Any], take: Mapping[str, Any]
) -> Optional[Dict[str, Any]]:
    """The take's reading, if it was made where the next clip starts now."""
    try:
        reading = json.loads(take.get("ending") or "null")
    except (TypeError, ValueError):
        return None
    if not isinstance(reading, dict) or not reading.get("moment"):
        return None
    return reading if reading.get("drop") == joins.drops_tail(tree, take) else None


def needs_reading(
    tree: Mapping[str, Any], panel: Mapping[str, Any], take: Mapping[str, Any]
) -> bool:
    """True when the take was not looked at yet for this continued shot."""
    reading = stored_reading(tree, take)
    return reading is None or reading.get("start") != _start_key(panel)


def pack_reading(
    tree: Mapping[str, Any],
    panel: Mapping[str, Any],
    take: Mapping[str, Any],
    answer: Mapping[str, Any],
    judged: bool = True,
) -> str:
    """``judged`` is False while the shot's first beat was not compared with the
    moment yet."""
    return json.dumps(
        {
            "moment": answer["moment"],
            "first_action": answer.get("first_action"),
            "conflict": answer.get("conflict"),
            "drop": joins.drops_tail(tree, take),
            "start": _start_key(panel) if judged else None,
        }
    )


def opening_of(
    tree: Mapping[str, Any],
    scene: Mapping[str, Any],
    panel: Mapping[str, Any],
    join: Optional[joins.ShotJoin] = None,
    planned: bool = False,
) -> Optional[Opening]:
    """The moment a shot opens on; None when it does not continue. ``planned``
    leaves the take out, for a previous shot that is being written anew."""
    join = join or joins.board_join(tree, scene, panel)
    if join.previous is None:
        return None
    take = joins.chosen_take(join.previous)
    reading = stored_reading(tree, take) if take and not planned else None
    if reading is not None:
        if reading.get("start") != _start_key(panel) or join.new_place:
            return Opening(str(reading["moment"]), True)
        return Opening(
            str(reading["moment"]),
            True,
            reading.get("conflict") or None,
            reading.get("first_action") or None,
        )
    # The last beat's action is no substitute for a missing end_state: H3 would
    # play it again.
    state = " ".join(str(join.previous.get("end_state") or "").split())
    bits = [h3._sentence(state)] if state else []
    last = (join.previous.get("beats") or [{}])[-1]
    if last.get("camera_motion") not in (None, "", "static"):
        camera = h3.render_camera(
            last.get("camera_motion"),
            last.get("camera_amplitude"),
            last.get("camera_speed"),
        )
        bits.append(f"The camera still {camera}.")
    return Opening(" ".join(bits))


def _pictures(seconds_before: Sequence[float]) -> str:
    return "PICTURES\n" + "\n".join(
        f"Picture {i}: "
        + ("the final picture" if s <= 0 else f"{s:.1f} seconds before the final one")
        for i, s in enumerate(seconds_before, 1)
    )


def _people(subjects: Sequence[Mapping[str, Any]]) -> str:
    cast = "\n".join(
        f"- {s['name']}: {s.get('description') or 'no description'}" for s in subjects
    )
    return f"WHO MAY BE IN THEM (use these exact names)\n{cast or 'nobody is named'}"


def build_ending_user_prompt(
    previous: Mapping[str, Any],
    subjects: Sequence[Mapping[str, Any]],
    seconds_before: Sequence[float],
) -> str:
    """Asks what the pictures show. ``previous`` is the shot they are from."""
    return "\n\n".join(
        (
            _pictures(seconds_before),
            _people(subjects),
            "WHAT WAS PLANNED (it may have gone differently)\n"
            f"The shot: {previous.get('action') or 'not written'}\n"
            f"It was to end with: {previous.get('end_state') or 'not written'}",
            "Write the JSON.",
        )
    )


def build_bridge_user_prompt(
    panel: Mapping[str, Any],
    moment: str,
    subjects: Sequence[Mapping[str, Any]],
    seconds_before: Sequence[float],
) -> str:
    """Asks how the next shot, ``panel``, gets going from there. The plan of the
    shot before is left out: the model takes it for what happened."""
    return "\n\n".join(
        (
            _pictures(seconds_before),
            _people(subjects),
            f"WHERE THINGS STAND\n{moment}",
            f"THE TEXT: WHAT HAPPENS FIRST IN THE NEXT SHOT\n{_first_action(panel)}",
            "WHAT HAPPENS AFTER THE TEXT\n"
            f"{_second_action(panel) or 'the shot ends'}",
            "Write the JSON.",
        )
    )


def _prose(value: Any) -> str:
    # Nothing in it may look like the markup of a compiled prompt.
    text = re.sub(r"[<>\[\]]", "", str(value or ""))
    return " ".join(text.split())


# The model saw pictures; the video model must not hear of them.
_ABOUT_PICTURES_RE = re.compile(
    r"(^|[.!?]\s+)(?:between|across|comparing|from|over|in|throughout)\s+"
    r"(?:(?:the|these|all|final|last|first|two|few)\s+)*"
    r"(?:pictures?|images?|frames|sequence|clip)\s*,\s*(\w)",
    re.IGNORECASE,
)


def _told(value: Any, limit: int) -> str:
    text = _ABOUT_PICTURES_RE.sub(
        lambda m: m.group(1) + m.group(2).upper(), _prose(value)
    )
    if len(text) > limit:
        cut = text[:limit]
        text = cut[: cut.rfind(".") + 1] or cut
    return text


def _or_none(text: str) -> Optional[str]:
    nothing = ("", "null", "none", "no", "no conflict")
    return None if text.casefold().rstrip(".") in nothing else text


def _answer(raw: str) -> Dict[str, Any]:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise EndingError("the answer is not valid JSON") from exc
    if not isinstance(data, dict):
        raise EndingError("the answer is not a JSON object")
    return data


def validate_ending(raw: str) -> str:
    """The moment the pictures show."""
    moment = _told(_answer(raw).get("moment"), MAX_MOMENT_CHARS)
    if not moment:
        raise EndingError("the answer describes nothing")
    return h3._sentence(moment)


def validate_bridge(raw: str, panel: Mapping[str, Any]) -> Dict[str, Optional[str]]:
    """How the first action gets going from the final picture. A missing step goes
    in front of the text as it was written, so nothing of it is lost."""
    data = _answer(raw)
    text = _first_action(panel)
    conflict = _or_none(_prose(data.get("conflict")))
    step = _or_none(_told(data.get("missing_step"), MAX_STEP_CHARS))
    told = _or_none(_told(data.get("instead"), MAX_ACTION_CHARS)) or text
    if step and step.casefold().rstrip(".") not in told.casefold():
        told = f"{h3._sentence(step)} {told}"
    changed = told.casefold().rstrip(".") != text.casefold().rstrip(".")
    return {
        "first_action": told if changed and not conflict else None,
        "conflict": conflict,
    }


def ending_cast(
    tree: Mapping[str, Any], *panels: Mapping[str, Any]
) -> List[Mapping[str, Any]]:
    """Everyone the two shots around a join cast, in roster order."""
    wanted = {
        sid
        for p in panels
        for b in p.get("beats") or []
        for sid in b.get("subject_ids") or []
    }
    return [s for s in tree.get("subjects") or [] if s["id"] in wanted]
