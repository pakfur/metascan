"""Wording a video model cannot film.

"A couch or a seat" leaves it to choose, and it may show both or something in
between. "Mara speaks" with no line makes it invent speech, which comes out as
gibberish. The writing stages send these back to the language model, and the
compiler warns about what is left (or was typed by hand).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Sequence

_CLAUSE_RE = re.compile(r"[.;:!?\n\u2014]+|\s-\s")
_OR_RE = re.compile(r"\bor\b", re.I)
# "does not blink or shift" and "without offering or setting down" are definite.
_NEGATED_RE = re.compile(
    r"\b(?:not|no|never|neither|nor|without|cannot|nothing|nobody|none|any|rather than"
    r"|instead of|as if|as though|hardly|barely|refus\w+|resist\w+)\b|n['\u2019]t\b",
    re.I,
)
_FIXED_OR_RE = re.compile(r"\b(?:more or less|or so)\b", re.I)
_DIALOG_TAG_RE = re.compile(r"<d>.*?</d>", re.S)

_SPEECH_RE = re.compile(
    r"\b(?:says?|saying|speaks?|speaking|talks?|talking|whisper(?:s|ing)?"
    r"|murmur(?:s|ing)?|mutter(?:s|ing)?|repl(?:y|ies|ying)|asks?|asking"
    r"|shout(?:s|ing)?|yell(?:s|ing)?|blurt(?:s|ing)?|explain(?:s|ing)?"
    r"|confess(?:es|ing)?|apologi[sz](?:es|ing)|argu(?:es|ing)|calls? out"
    r"|tells (?:him|her|them)|lips (?:move|moving|form)"
    r"|(?:his|her|their|['\u2019]s) (?:\w+ )?voice)\b",
    re.I,
)
_SILENT_RE = re.compile(
    r"\bno (?:words?|sound) (?:comes?|came|leaves?|escapes?)\b"
    r"|\b(?:says?|saying) nothing\b"
    r"|\bwithout (?:a word|speaking|saying|replying|answering)\b"
    r"|\b(?:does not|doesn['\u2019]t|cannot|can['\u2019]t) (?:speak|answer|reply|say)\b"
    r"|\b(?:stays?|remains?|is|stands?|sits?) silent\b"
    r"|\bin (?:\w+ )?silence\b|\bwordless(?:ly)?\b",
    re.I,
)
_TELLS_RE = re.compile(
    r"\b(?:tells|admits|greets|demands|begs|orders|warns|promises|insists|thanks)\b",
    re.I,
)
_GESTURE_RE = re.compile(r"\b(?:silen(?:t|tly|ce)|unspoken|nonverbal(?:ly)?)\b", re.I)
# Speech that has not begun, is over, or is only wished for.
_NOT_SPOKEN_RE = re.compile(
    r"\b(?:about to|as if to|as though to|tries to|trying to|wants to|before|after"
    r"|stops?|stopped|finish\w*)\s+(?:\w+\s+)?$",
    re.I,
)


def ambiguous_choices(text: Any) -> List[str]:
    """The clauses of ``text`` that offer two things to show."""
    plain = _DIALOG_TAG_RE.sub(" ", str(text or ""))
    out = []
    for clause in _CLAUSE_RE.split(plain):
        for m in _OR_RE.finditer(_FIXED_OR_RE.sub(" ", clause)):
            if not _NEGATED_RE.search(clause[: m.start()]):
                out.append(" ".join(clause.split()))
                break
    return out


def lint_choices(
    label: str, item: Mapping[str, Any], fields: Sequence[str]
) -> List[str]:
    return [
        f'{label} leaves a choice open in its {field}: "{clause}" \u2014 a camera '
        'films one thing, so pick one and drop the "or"'
        for field in fields
        for clause in ambiguous_choices(item.get(field))
    ]


def says_speech(text: Any) -> Optional[str]:
    """The words with which ``text`` has somebody speak, else None."""
    for clause in _CLAUSE_RE.split(str(text or "")):
        if _SILENT_RE.search(clause):
            continue
        for m in _SPEECH_RE.finditer(clause):
            before = clause[: m.start()]
            if not _NEGATED_RE.search(before) and not _NOT_SPOKEN_RE.search(before):
                return m[0]
    return None


def is_spoken(exchange: Any, action: Any = None) -> bool:
    """Whether ``exchange`` (or a plan's talk) is said aloud. The model also
    writes one for a look or a gesture ("silently hands her the map")."""
    text = str(exchange or "").strip()
    if not text:
        return False
    if says_speech(text) or says_speech(action):
        return True
    # "Ruth tells Ada; Ada takes it without speaking": one of them talks.
    if any(
        _TELLS_RE.search(c) and not _SILENT_RE.search(c) and not _GESTURE_RE.search(c)
        for c in _CLAUSE_RE.split(text)
    ):
        return True
    return not _GESTURE_RE.search(text) and not _SILENT_RE.search(text)


def silent_people(text: Any, names: Mapping[int, str]) -> List[int]:
    """Ids of the people ``text`` keeps silent: whoever was named last before
    the words that say so."""
    out: List[int] = []
    body = str(text or "")
    for m in _SILENT_RE.finditer(body):
        at: Dict[int, int] = {
            sid: body.rfind(name, 0, m.start()) for sid, name in names.items() if name
        }
        who = max(at, key=lambda sid: at[sid], default=None)
        if who is not None and at[who] >= 0 and who not in out:
            out.append(who)
    return out


def lint_speech(
    label: str,
    beat: Mapping[str, Any],
    lines: Sequence[Mapping[str, Any]],
    names: Mapping[int, str],
) -> List[str]:
    """Speech without words, and words from someone who stays silent."""
    out: List[str] = []
    action = beat.get("action")
    if not lines:
        spoken = says_speech(action) or says_speech(beat.get("emotional_intent"))
        if spoken:
            out.append(
                f'{label} says that someone speaks ("{spoken}") but has no line: '
                "the video model makes up gibberish there, so write the words"
            )
    speakers = {ln.get("subject_id") for ln in lines}
    out.extend(
        f"{label} gives {names[sid]} a line, but its action says that "
        f"{names[sid]} does not speak: leave it out"
        for sid in silent_people(action, names)
        if sid in speakers
    )
    return out
