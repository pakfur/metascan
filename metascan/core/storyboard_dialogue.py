"""The dialogue stage of the story engine: its grammar, prompt and checks, and
fitting the lines into the time the clips have.

Pure module (no I/O beyond the prompt store); the VLM call lives in
``storyboard_runner``. The beats stage says where people talk and what they
want (``beats.exchange``); this stage writes the words, one call per scene in
story order, so each call sees every line spoken before it.

A line written here carries ``source: "llm"``. Any other line (typed or edited
by the user, from a shot template, from before this stage existed) is *kept*:
it is shown to the model as fixed and is never changed, moved or replaced, and
nothing new is written on its beat.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from metascan.core.storyboard_wording import is_spoken, lint_speech, silent_people
from metascan.core.storyboard_story import (
    _COMMON_RULES,
    StoryError,
    _clean,
    _loads_array,
    scene_context_block,
)

if TYPE_CHECKING:
    from metascan.core.storyboard_context import Told

WORDS_PER_S = 2.5
# Silence between two lines in one beat.
LINE_GAP_S = 0.3
SOURCE_LLM = "llm"
SOURCE_USER = "user"
_MAX_LINES = 24

# A silent beat gives the speaking ones time, but keeps this much itself.
MIN_SILENT_S = 2.5

_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_LINE_KEYS = ("subject_id", "voice", "delivery", "language", "text")


def __getattr__(name: str) -> str:
    if name == "STORY_DIALOGUE_SYSTEM":
        from metascan.core.prompt_store import get_prompt_store

        return get_prompt_store().get(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# -- Time ---------------------------------------------------------------------


def count_words(text: str) -> float:
    """Spoken length in words. A Chinese, Japanese or Korean character counts
    as half a word, since those scripts put no spaces between words."""
    cjk = len(_CJK_RE.findall(text))
    return cjk * 0.5 + len(_CJK_RE.sub(" ", text).split())


def speech_s(text: str) -> float:
    return count_words(text) / WORDS_PER_S


def _lines_s(lines: Sequence[Mapping[str, Any]]) -> float:
    if not lines:
        return 0.0
    return sum(speech_s(str(ln["text"])) for ln in lines) + LINE_GAP_S * (
        len(lines) - 1
    )


# -- Whose line is it ----------------------------------------------------------


def kept_lines(beat: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The beat's lines this stage must not touch."""
    return [
        ln
        for ln in beat.get("dialog") or []
        if ln.get("source") != SOURCE_LLM and str(ln.get("text") or "").strip()
    ]


def has_user_lines(beat: Mapping[str, Any]) -> bool:
    return any(ln.get("source") == SOURCE_USER for ln in kept_lines(beat))


def mark_sources(
    new: Sequence[Mapping[str, Any]], old: Sequence[Mapping[str, Any]]
) -> List[Dict[str, Any]]:
    """``new`` as sent by a client, with each line's source: an unchanged line
    keeps the one it has, any other is the user's."""

    def key(line: Mapping[str, Any]) -> Tuple[Any, ...]:
        return tuple(line.get(k) for k in _LINE_KEYS)

    known = {key(ln): ln.get("source") for ln in old}
    out = []
    for line in new:
        k = key(line)
        source = known[k] if k in known else SOURCE_USER
        out.append({**{f: line.get(f) for f in _LINE_KEYS}, "source": source})
    return out


def drop_lines(
    lines: Sequence[Mapping[str, Any]], old: Sequence[Mapping[str, Any]]
) -> List[Dict[str, Any]]:
    """``lines`` without the ones of ``old``: what was added since stays."""
    left = [dict(ln) for ln in old]
    out: List[Dict[str, Any]] = []
    for line in lines:
        if dict(line) in left:
            left.remove(dict(line))
        else:
            out.append(dict(line))
    return out


# -- The scene as the model sees it ----------------------------------------------


@dataclass
class ShotRoom:
    """The time one shot's beats have for speech."""

    beats: Sequence[Mapping[str, Any]]
    clip_s: float  # what the clip gives these beats
    max_s: float  # the longest the shot can become

    @property
    def total_s(self) -> float:
        return sum(float(b.get("duration_s") or 0) for b in self.beats)

    @property
    def scale(self) -> float:
        """Below 1 when the shot is too long for its clip, so its beats are
        squeezed; a clip's few spare frames are never counted on."""
        total = self.total_s
        return min(1.0, self.clip_s / total) if total > 0 else 1.0

    def beat_s(self, index: int) -> float:
        return float(self.beats[index].get("duration_s") or 0) * self.scale


@dataclass
class SceneTalk:
    """A scene's shots, with a label for each beat the model may write on."""

    shots: List[ShotRoom]
    labels: Dict[str, Tuple[int, int]] = field(default_factory=dict)

    @classmethod
    def build(cls, shots: Sequence[ShotRoom], open_shots: Set[int]) -> "SceneTalk":
        """``open_shots``: indexes of the shots to write; the others are
        context."""
        talk = cls(list(shots))
        n = 0
        for si, shot in enumerate(talk.shots):
            for bi, beat in enumerate(shot.beats):
                n += 1
                if si in open_shots and not kept_lines(beat):
                    talk.labels[f"B{n}"] = (si, bi)
        return talk

    def owed(self) -> List[str]:
        """The labels of the beats in which somebody speaks, so that each needs
        a line."""
        out = []
        for label, (si, bi) in self.labels.items():
            beat = self.shots[si].beats[bi]
            if is_spoken(beat.get("exchange"), beat.get("action")):
                out.append(label)
        return out


def _quoted(value: str) -> str:
    inner = json.dumps(json.dumps(value, ensure_ascii=False), ensure_ascii=False)
    return inner


def dialogue_grammar(
    labels: Sequence[str], names: Sequence[str], owed: Sequence[str] = ()
) -> str:
    """An array of at most two lines per open beat, for these beats and these
    speakers only. Without ``owed`` an empty array is allowed: silence is an
    answer. A beat in ``owed`` always gets a line: told so in words only, the
    model still leaves a planned confession unsaid now and then."""
    rules = _COMMON_RULES.replace("{{", "{").replace("}}", "}")
    must = [x for x in labels if x in owed]
    if must:
        root, lines = _owed_rules(labels, set(must))
    else:
        most = max(0, min(_MAX_LINES, 2 * len(labels)) - 1)
        root = f'(line (ws "," ws line){{0,{most}}})?'
        lines = (
            'line ::= "{" ws "\\"beat\\"" ws ":" ws beat ws "," ws who string ws "}"\n'
            f"beat ::= {' | '.join(_quoted(x) for x in labels)}\n"
        )
    return (
        f'root ::= "[" ws {root} ws "]"\n'
        f"{lines}"
        'who ::= "\\"speaker\\"" ws ":" ws speaker ws "," '
        'ws "\\"voice\\"" ws ":" ws nullable ws "," '
        'ws "\\"delivery\\"" ws ":" ws nullable ws "," '
        'ws "\\"language\\"" ws ":" ws string ws "," '
        'ws "\\"text\\"" ws ":" ws\n'
        f"speaker ::= {' | '.join([*(_quoted(n) for n in names), chr(34) + 'null' + chr(34)])}\n"
        + rules
    )


def _owed_rules(labels: Sequence[str], must: Set[str]) -> Tuple[str, str]:
    """The root's lines and their rules, in the order of the beats, with at
    least one line that has words in it for every label in ``must``."""
    more = 2 if 2 * len(labels) <= _MAX_LINES else 1
    parts: List[str] = []
    rules = 'said ::= "\\"" [^"\\\\\\x7F\\x00-\\x20.>-] char* "\\""\n'
    begun = False
    for i, label in enumerate(labels):
        head = f'"{{" ws "\\"beat\\"" ws ":" ws {_quoted(label)} ws "," ws who'
        rules += f'line{i} ::= {head} string ws "}}"\n'
        if label in must:
            rules += f'said{i} ::= {head} said ws "}}"\n'
            comma = 'ws "," ws ' if begun else ""
            parts.append(f'{comma}said{i} (ws "," ws line{i})?')
            begun = True
        elif begun:
            parts.append(f'(ws "," ws line{i}){{0,{more}}}')
        else:
            parts.append(f'(line{i} ws "," ws){{0,{more}}}')
    return " ".join(parts), rules


def said(line: Mapping[str, Any], name_by_id: Mapping[int, str]) -> str:
    who = name_by_id.get(line.get("subject_id") or 0) or "A voice"
    return f'{who}: "{line["text"]}"'


def build_dialogue_user_prompt(
    told: "Told",
    outline: Mapping[str, Any],
    scene: Mapping[str, Any],
    panels: Sequence[Mapping[str, Any]],
    talk: SceneTalk,
    characters: Sequence[Mapping[str, Any]],
    wish: Optional[str] = None,
    current: Sequence[str] = (),
) -> str:
    """``wish``: what the author asks for in the open shots; ``current``: the
    lines those shots have now."""
    name_by_id = {int(s["id"]): str(s["name"]) for s in characters}
    label_of = {pos: label for label, pos in talk.labels.items()}
    shots: List[str] = []
    for si, (panel, shot) in enumerate(zip(panels, talk.shots)):
        shots.append(f"Shot {si + 1}: {panel.get('action') or ''}")
        if (panel.get("story_shot") or {}).get("talk"):
            shots.append(f"  What they talk about: {panel['story_shot']['talk']}")
        if panel.get("subtext"):
            shots.append(f"  Not shown, only meant: {panel['subtext']}")
        for bi, beat in enumerate(shot.beats):
            label = label_of.get((si, bi))
            present = ", ".join(
                name_by_id[i] for i in beat.get("subject_ids") or [] if i in name_by_id
            )
            head = (
                f"  {label} [room for {int(shot.beat_s(bi) * WORDS_PER_S)} words]"
                if label
                else "  (fixed)"
            )
            shots.append(
                f"{head} On screen: {present or 'nobody'}. {beat.get('action') or ''}"
            )
            if label and beat.get("exchange"):
                shots.append(f"    Exchange: {beat['exchange']}")
            for line in kept_lines(beat):
                shots.append(f"    Already spoken: {said(line, name_by_id)}")
        if panel.get("end_state"):
            shots.append(f"  Ends with: {panel['end_state']}")
    asked = ""
    if wish:
        now = "\n".join(f"- {x}" for x in current) or "(none)"
        asked = (
            f"WHAT THE AUTHOR ASKS FOR\n{wish}\n\n"
            "THE LINES AS THEY ARE NOW (write them again so that they do what the "
            f"author asks; keep what already does)\n{now}\n\n"
        )
    return (
        "When two sections disagree, the earlier one in this list wins: lines "
        f"marked Already spoken, {'WHAT THE AUTHOR ASKS FOR, ' if wish else ''}"
        "SHOTS AND BEATS, SCENE, CHARACTERS, HOW THIS FILM TALKS, STORY.\n\n"
        f"{asked}"
        f"STORY\n{told.story}\n\n"
        f"CHARACTERS\n{told.people}\n\n"
        f"{told.talks}"
        f"STORY SO FAR, WITH WHAT WAS SAID\n{told.so_far}\n\n"
        f"SCENE\n{scene['name']} ({scene.get('function') or 'no set function'}); "
        f"mood: {scene.get('mood') or 'unspecified'}\n"
        f"{scene_context_block(outline, scene)}\n"
        "SHOTS AND BEATS\n" + "\n".join(shots) + "\n\n"
        f"NEXT, AFTER THIS SCENE\n{told.next}\n\n"
        "Write the dialogue JSON for the beats that have a label. Every word, "
        "shouts and curses too, is in the language of the premise at the top of "
        "STORY, unless the premise or HOW THIS FILM TALKS names another: a voice's "
        "accent or a foreign name never changes it."
    )


# -- Reading the answer -----------------------------------------------------------


def validate_dialogue_response(
    raw: str, labels: Mapping[str, Tuple[int, int]], roster: Mapping[str, int]
) -> Dict[str, List[Dict[str, Any]]]:
    """``{beat label: lines}``. A line for another beat or speaker is dropped;
    no lines at all is a valid answer."""
    data = _loads_array(raw)
    if not isinstance(data, list):
        raise StoryError("dialogue response is not a JSON array")
    out: Dict[str, List[Dict[str, Any]]] = {}
    for item in data:
        if not isinstance(item, dict) or item.get("beat") not in labels:
            continue
        text = _clean(item.get("text"))
        if text and len(text) > 1 and text[0] in '"“' and text[-1] in '"”':
            text = _clean(text[1:-1])
        name = _clean(item.get("speaker"))
        # The model fills silent beats with ">" or "None." from nobody.
        if not text or not _normal(text):
            continue
        if not name and _normal(text) in _PLACEHOLDERS:
            continue
        subject_id = roster.get(name.lower()) if name else None
        if name and subject_id is None:
            continue
        out.setdefault(str(item["beat"]), []).append(
            {
                "subject_id": subject_id,
                # A character's own voice comes from the roster.
                "voice": _clean(item.get("voice")) if subject_id is None else None,
                "delivery": _clean(item.get("delivery")),
                "language": _clean(item.get("language")) or "English",
                "text": text,
                "source": SOURCE_LLM,
            }
        )
    return out


_PLACEHOLDERS = frozenset(
    ("none", "null", "silence", "silent", "n a", "nothing", "no dialogue", "no line")
)


def _normal(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.lower()))


def lint_dialogue(
    lines: Mapping[str, Sequence[Mapping[str, Any]]],
    talk: SceneTalk,
    earlier_texts: Sequence[str] = (),
    names: Optional[Mapping[int, str]] = None,
    planned: Optional[Mapping[int, str]] = None,
) -> List[str]:
    """Too much talk for a shot even at its longest, repeated lines, speech
    with no words and words from someone who stays silent. ``planned``: what
    people talk about in a shot (by its index), so that it needs a line."""
    out: List[str] = []
    for si, about in (planned or {}).items():
        open_here = [label for label, (s, _) in talk.labels.items() if s == si]
        fixed = any(kept_lines(b) for b in talk.shots[si].beats)
        if (
            open_here
            and not fixed
            and is_spoken(about)
            and not any(lines.get(label) for label in open_here)
        ):
            out.append(
                f"people talk in shot {si + 1} ({about}) but it has no line: "
                "write what they say"
            )
    for si, shot in enumerate(talk.shots):
        new = [
            ln
            for label, (s, _) in talk.labels.items()
            if s == si
            for ln in lines.get(label, ())
        ]
        if not new:
            continue
        labels = [label for label, (s, _) in talk.labels.items() if s == si]
        for label in labels[:-1]:  # the last beat has nowhere to send a reply
            who = {ln.get("subject_id") for ln in lines.get(label, ())}
            if len(who) > 1:
                out.append(
                    f"{label} has two speakers: move the reply to a later beat "
                    "of the shot"
                )
        kept = [ln for b in shot.beats for ln in kept_lines(b)]
        room = shot.max_s - _lines_s(kept)
        if _lines_s(new) > room:
            words = sum(count_words(str(ln["text"])) for ln in new)
            out.append(
                f"shot {si + 1} has {words:.0f} spoken words but its clip holds "
                f"at most {max(0, int(room * WORDS_PER_S))}: cut or shorten lines"
            )
    for label, (si, bi) in talk.labels.items():
        beat = talk.shots[si].beats[bi]
        spoken = kept_lines(beat) or lines.get(label, ())
        out.extend(lint_speech(label, beat, spoken, names or {}))
    seen = {_normal(t) for t in earlier_texts}
    for label in talk.labels:
        for ln in lines.get(label, ()):
            key = _normal(str(ln["text"]))
            # A "Yes." or a name may well come twice.
            if len(key.split()) >= 4 and key in seen:
                out.append(
                    f'{label} repeats a line already spoken: "{ln["text"]}" — '
                    "say something new or leave the beat silent"
                )
            seen.add(key)
    return out


# -- Fitting the lines into the clip -------------------------------------------------


@dataclass
class Fit:
    dialog: List[List[Dict[str, Any]]]  # per beat, kept lines included
    durations: List[float]
    problems: List[str]


def drop_silenced(
    lines: Mapping[str, Sequence[Mapping[str, Any]]],
    talk: SceneTalk,
    names: Mapping[int, str],
) -> Dict[str, List[Dict[str, Any]]]:
    """``lines`` without those of people whose beat says they do not speak."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    for label, items in lines.items():
        si, bi = talk.labels[label]
        mute = silent_people(talk.shots[si].beats[bi].get("action"), names)
        kept = [dict(ln) for ln in items if ln.get("subject_id") not in mute]
        if kept:
            out[label] = kept
    return out


def fit_shot(
    shot: ShotRoom,
    wanted: Mapping[int, Sequence[Mapping[str, Any]]],
    names: Optional[Mapping[int, str]] = None,
) -> Fit:
    """Place ``wanted`` (beat index -> new lines) at 2.5 words a second.

    A line that does not fit its beat moves to a later beat of the shot where
    its speaker is on screen and there is room beside that beat's own lines;
    else its beat grows, as far as the clip allows, then on time taken from the
    shot's silent beats; what is still too long is reported. Lines keep their
    order, never pass a kept line and never land where their speaker is silent."""
    n = len(shot.beats)
    scale = shot.scale
    durations = [float(b.get("duration_s") or 0) for b in shot.beats]
    spare = max(0.0, shot.max_s - sum(durations)) if scale >= 1.0 else 0.0
    kept = [kept_lines(b) for b in shot.beats]
    dialog: List[List[Dict[str, Any]]] = [list(k) for k in kept]
    pending = {i: list(wanted.get(i, ())) for i in range(n) if not kept[i]}
    problems = [
        f"beat {i + 1}: the lines need {_lines_s(k):.1f}s but the beat has "
        f"{durations[i] * scale:.1f}s"
        for i, k in enumerate(kept)
        if _lines_s(k) > durations[i] * scale + 0.05
    ]

    at = 0
    for i in range(n):
        for pos, line in enumerate(wanted.get(i, ()) if not kept[i] else ()):
            pending[i].pop(0)
            start = max(at, i)
            target: Optional[int] = None
            for k in range(start, n):
                if kept[k]:
                    break
                cast = shot.beats[k].get("subject_ids") or []
                if k > start and line.get("subject_id") not in (None, *cast):
                    continue
                if k > start and line.get("subject_id") in silent_people(
                    shot.beats[k].get("action"), names or {}
                ):
                    continue
                queue = pending[k] if k > i else []
                if _lines_s([*dialog[k], line, *queue]) <= durations[k] * scale + 0.05:
                    target = k
                    break
            if target is None:
                target = start
                need = _lines_s([*dialog[start], line]) - durations[start] * scale
                grow = min(math.ceil(max(0.0, need) * 10) / 10, spare)
                grow = math.floor(grow * 10 + 1e-6) / 10
                durations[start] = round(durations[start] + grow, 1)
                spare -= grow
            dialog[target].append(dict(line))
            at = target

    for i in range(n):
        if kept[i] or not dialog[i]:
            continue
        need = _lines_s(dialog[i]) / scale - durations[i]
        silent = [k for k in range(n) if not dialog[k]]
        for k in sorted(silent, key=lambda k: -durations[k]):
            if need <= 0.05:
                break
            give = min(math.ceil(need * 10) / 10, durations[k] - MIN_SILENT_S)
            give = math.floor(give * 10 + 1e-6) / 10
            if give > 0:
                durations[k] = round(durations[k] - give, 1)
                durations[i] = round(durations[i] + give, 1)
                need -= give
        if need * scale > 0.05:
            problems.append(
                f"beat {i + 1}: the lines need {need * scale:.1f}s more than the "
                "clip can give"
            )
    return Fit(dialog, durations, problems)


def carry_lines(
    old: Sequence[Mapping[str, Any]],
    shot: ShotRoom,
    names: Optional[Mapping[int, str]] = None,
) -> Optional[Fit]:
    """The lines of ``old`` beats that are not the model's, placed on the new
    beats of ``shot`` (which have none): at about the same moment, on a beat that
    shows the speaker where there is one, in the same order. None without any."""

    def _middles(beats: Sequence[Mapping[str, Any]]) -> List[float]:
        lengths = [float(b.get("duration_s") or 0) for b in beats]
        total = sum(lengths) or 1.0
        return [(sum(lengths[:i]) + n / 2) / total for i, n in enumerate(lengths)]

    if not shot.beats:
        return None
    places = _middles(shot.beats)
    wanted: Dict[int, List[Dict[str, Any]]] = {}
    at = 0
    for middle, beat in zip(_middles(old), old):
        for line in kept_lines(beat):
            who = line.get("subject_id")
            after = range(at, len(places))
            seen = [i for i in after if who in (shot.beats[i].get("subject_ids") or [])]
            at = min(seen or after, key=lambda i: abs(places[i] - middle))
            wanted.setdefault(at, []).append(dict(line))
    return fit_shot(shot, wanted, names) if wanted else None
