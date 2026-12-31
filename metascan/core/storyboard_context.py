"""What every story call is told about the film around the step it writes.

Pure module. ``tell`` reads the board and returns the same blocks for the shots,
beats, dialogue and rewrite calls, so none of them can miss the ending, the
people or what happens next. The prompt builders place the blocks; the system
prompts say what each label means.

The blocks share a budget (``BUDGET_TOKENS``), since the smaller models serve
about 8,000 tokens a call. Over it, the oldest shots lose detail first. The
premise, the arc, the shot before and the shot after are never cut.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence

from metascan.core import storyboard_story as story

BUDGET_TOKENS = 2500
# An older shot, or the looks of somebody who is not in the shot, cut short.
_SHORT_CHARS = 160

_WIDE_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+|(?<=[。！？])")


@dataclass(frozen=True)
class Told:
    """Text blocks without their headings; "" where there is nothing to say."""

    story: str
    people: str
    speech: str
    so_far: str
    next: str

    @property
    def talks(self) -> str:
        """The speech block with its heading, or nothing at all."""
        return f"HOW THIS FILM TALKS\n{self.speech}\n\n" if self.speech else ""


@dataclass
class _Earlier:
    scene: str
    action: str
    lines: List[str]
    end: Optional[str] = None


@dataclass
class _Person:
    name: str
    looks: str
    rest: List[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        out = f"- {self.name}: {self.looks or 'looks not described'}"
        return "\n  ".join([out, *self.rest])


def outline_of(tree: Mapping[str, Any]) -> Dict[str, Any]:
    """The board's outline; {} without one or when it is not JSON."""
    try:
        value = json.loads(tree.get("outline") or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _tokens(text: str) -> float:
    """A rough count: four letters, or one Chinese, Japanese or Korean sign."""
    wide = len(_WIDE_RE.findall(text))
    return wide + (len(text) - wide) / 4


def _short(text: str) -> str:
    first = _SENTENCE_RE.split(text.strip(), maxsplit=1)[0]
    if len(first) <= _SHORT_CHARS:
        return first
    return first[:_SHORT_CHARS].rsplit(" ", 1)[0] + " …"


def _story_text(tree: Mapping[str, Any], outline: Mapping[str, Any]) -> str:
    arc = "\n".join(
        f"- {a.get('beat')}: {a.get('summary') or ''}"
        for a in outline.get("arc") or []
        if isinstance(a, dict)
    )
    return (
        f"Premise: {story.premise_text(tree.get('source_text')) or 'not given'}\n"
        f"Logline: {outline.get('logline') or ''}\n"
        f"Tone: {outline.get('tone') or 'unspecified'}\n"
        f"The whole story, start to end:\n{arc or '- not written'}"
    )


def _people(
    subjects: Sequence[Mapping[str, Any]], outline: Mapping[str, Any]
) -> List[_Person]:
    known = {
        str(p.get("name") or "").strip().lower(): p
        for p in outline.get("people") or []
        if isinstance(p, dict)
    }
    out = []
    for s in subjects:
        person = known.get(str(s["name"]).strip().lower(), {})
        said = {
            "Voice": s.get("voice"),
            "In the story": person.get("role"),
            "Wants": person.get("wants"),
            "Manner": person.get("manner"),
        }
        out.append(
            _Person(
                str(s["name"]),
                str(s.get("description") or "").strip(),
                [f"{k}: {v}" for k, v in said.items() if v],
            )
        )
    return out


def _so_far_text(shots: Sequence[_Earlier], left_out: bool) -> str:
    out: List[str] = ["(the start is left out)"] if left_out else []
    scene: Optional[str] = None
    for shot in shots:
        if shot.scene != scene:
            scene = shot.scene
            out.append(scene)
        out.append(f"- {shot.action}")
        out.extend(f"  {line}" for line in shot.lines)
        if shot.end:
            out.append(f"  Ends with: {shot.end}")
    return "\n".join(out) or "(nothing yet: the film starts here)"


def _next_text(
    tree: Mapping[str, Any], scene: Mapping[str, Any], at: int, after: int
) -> str:
    if after < len(scene["panels"]):
        return str(scene["panels"][after]["action"])
    if at + 1 >= len(tree["scenes"]):
        return "Nothing: this is where the film ends."
    following = tree["scenes"][at + 1]
    out = f"A new scene, {following['name']}."
    if following.get("brief"):
        out += f" {following['brief']}"
    planned = following.get("story_shots") or []
    first = (
        following["panels"][0]["action"]
        if following.get("panels")
        else planned[0].get("happens") if planned else None
    )
    return f"{out}\nIts first shot: {first}" if first else out


def tell(
    tree: Mapping[str, Any],
    scene: Mapping[str, Any],
    *,
    before: int,
    after: int,
    spoken: Optional[Mapping[int, Sequence[str]]] = None,
    cast_only: bool = False,
    about: str = "",
) -> Told:
    """The film around a step of ``scene``. ``before``: how many of the scene's
    shots have already happened; ``after``: the index of the shot that comes
    next, or the number of shots when that is the next scene's. ``spoken``: the
    lines heard in earlier shots, by panel id. ``cast_only``: leave out places
    and things. ``about``: what the step is about; whoever it names keeps their
    full looks."""
    outline = outline_of(tree)
    at = next(i for i, s in enumerate(tree["scenes"]) if s["id"] == scene["id"])
    heard = spoken or {}
    shots: List[_Earlier] = []
    for i, s in enumerate(tree["scenes"][: at + 1], 1):
        panels = s["panels"][:before] if i == at + 1 else s["panels"]
        shots.extend(
            _Earlier(
                f"Scene {i}, {s['name']}",
                str(p["action"]),
                # A shot written a moment ago is not saved yet: no id, no lines.
                list(heard.get(p.get("id") or 0, ())),
            )
            for p in panels
        )
        if panels:
            end = story.closing_state(panels[-1])
            for earlier in shots[:-1]:
                earlier.end = None
            shots[-1].end = end

    subjects = tree.get("subjects") or []
    people = _people(
        story.castable_subjects(subjects) if cast_only else subjects, outline
    )
    fixed = [
        _story_text(tree, outline),
        str(outline.get("speech") or "").strip(),
        _next_text(tree, scene, at, after),
    ]
    left_out = False

    def _over() -> bool:
        texts = [*fixed, _so_far_text(shots, left_out), *(p.text for p in people)]
        return sum(_tokens(t) for t in texts) > BUDGET_TOKENS

    # From here on only what the budget forces, least missed first.
    for shot in shots[:-1]:
        if not _over():
            break
        shot.action = _short(shot.action)
    for shot in shots[:-1]:
        if not _over():
            break
        shot.lines = []
    named = about.lower()
    for person in people:
        if person.name.lower() not in named and _over():
            person.looks = _short(person.looks)
    while len(shots) > 1 and _over():
        del shots[0]
        left_out = True

    return Told(
        story=fixed[0],
        people="\n".join(p.text for p in people) or "(none yet)",
        speech=fixed[1],
        so_far=_so_far_text(shots, left_out),
        next=fixed[2],
    )


def note_lines(panel: Mapping[str, Any]) -> str:
    """Why the shot is in the film, from the film plan; "" for a shot the user
    wrote or changed."""
    note = panel.get("story_shot") or {}
    said = {
        "It happens because": note.get("because"),
        "What it changes": note.get("changes"),
        "What they talk about": note.get("talk"),
    }
    return "".join(f"{k}: {v}\n" for k, v in said.items() if v)


def scene_plan(scene: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The planned shots a scene is (re)built from; [] when it has none. The
    shots it has now come first, so a rebuild keeps their number and order; one
    the user wrote or changed stands in with its own text."""
    panels = scene.get("panels") or []
    if any(p.get("story_shot") for p in panels):
        return [
            p.get("story_shot")
            or {
                "stage": "turn" if p.get("is_turn") else None,
                "happens": p["action"],
                "because": None,
                "changes": None,
                "talk": None,
                "seconds": float(p.get("duration_s") or 12.0),
            }
            for p in panels
        ]
    return list(scene.get("story_shots") or [])
