"""Whether each shot's clip still shows what the board says, and why not.

A take keeps what it was made from (``panel_videos.made_from``), recorded when it
was submitted: the parts of ``storyboard_plan.video_parts`` plus what else changes
the picture (the user's own prompt, clip LoRAs, aspect ratio, first frame) and the
take it continues from. A take is out of date while the board says something else,
so an edit that is taken back makes it good again.

Pure module (no I/O).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from metascan.core import clip_joins as joins
from metascan.core import storyboard_plan as plan

NOT_FILMED = "not_filmed"
OUT_OF_DATE = "out_of_date"
UP_TO_DATE = "up_to_date"

# What the user reads when a part changed, most telling first.
_NAMES: Dict[str, str] = {
    "beats": "the beats",
    "story": "what happens",
    "dialogue": "the dialogue",
    "camera": "the camera",
    "cast": "the cast",
    "scene": "the scene",
    "look": "the look",
    "length": "the length",
    "sound": "the sound",
    "prompt": "the video prompt",
    "loras": "the clip LoRAs",
    "shape": "the aspect ratio",
    "start": "the first frame",
}
# These follow the beats: adding one changes them all.
_BEAT_PARTS = frozenset({"story", "dialogue", "camera", "cast", "length", "sound"})


@dataclass(frozen=True)
class ShotFilm:
    """The state of one shot's clip."""

    number: int  # as the user counts, through all scenes
    state: str
    reason: Optional[str]
    take_id: Optional[int]
    mark: str  # the board's side of the shot and the take it shows


def take_parts(
    tree: Mapping[str, Any], scene: Mapping[str, Any], panel: Mapping[str, Any]
) -> Dict[str, str]:
    """What a take of the shot would be made from now."""
    parts = plan.video_parts(tree, scene, panel)
    # Extra frames for the next clip change nothing in this shot, and a clip
    # without them can be continued as well (``clip_joins.has_tail``).
    del parts["tail"]
    anchor = panel.get("video_anchor")
    picture: Any = None
    if anchor == "keeper":
        first = (panel.get("beats") or [{}])[0]
        picture = first.get("selected_image_id")
    elif anchor == "prev_last":
        before = _shot_before(tree, panel)
        take = joins.chosen_take(before) if before else None
        picture = take["id"] if take else None
    own_prompt = panel.get("video_prompt") if panel.get("video_prompt_locked") else None
    loras = [[e.get("name"), e.get("strength")] for e in panel.get("video_loras") or []]
    extra: Dict[str, Any] = {
        "prompt": own_prompt,
        "loras": loras,
        "shape": [tree.get("aspect_ratio"), tree.get("target_model")],
        "start": [anchor or None, picture],
    }
    return {**parts, **{name: plan._digest(value) for name, value in extra.items()}}


def _shot_before(
    tree: Mapping[str, Any], panel: Mapping[str, Any]
) -> Optional[Dict[str, Any]]:
    before: Optional[Dict[str, Any]] = None
    for scene in tree["scenes"]:
        for other in scene["panels"]:
            if other["id"] == panel["id"]:
                return before
            before = other
    return None


def made_from(
    tree: Mapping[str, Any],
    scene: Mapping[str, Any],
    panel: Mapping[str, Any],
    source: Optional[int],
    accepted: Optional[str] = None,
) -> Dict[str, Any]:
    """What to store with a take. ``source``: the take it continues from.
    ``accepted``: the mark of an out-of-date shot before it that the user chose to
    live with (Keep this clip)."""
    return {
        "parts": take_parts(tree, scene, panel),
        "source": source,
        "accepted": accepted,
    }


def _made(video: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    try:
        made = json.loads(video.get("made_from") or "null")
    except (TypeError, ValueError):
        return None
    return made if isinstance(made, dict) and made.get("parts") else None


def _listed(names: List[str]) -> str:
    if len(names) > 3:
        return "Several things changed."
    text = " and ".join(names) if len(names) < 3 else "{}, {} and {}".format(*names)
    return f"{text[0].upper()}{text[1:]} changed."


def _why_outdated(
    video: Mapping[str, Any],
    now: Mapping[str, str],
    before: Optional[ShotFilm],
) -> Optional[str]:
    """Why a take does not show the board as it is now; None when it does.
    ``before``: the shot it continues from."""
    made = _made(video)
    if made is None:
        return "It is not known what this clip was made from."
    parts = made["parts"]
    changed = {name for name in now if now[name] != parts.get(name)}
    if "beats" in changed:
        changed -= _BEAT_PARTS
    names = [text for name, text in _NAMES.items() if name in changed]
    if names:
        return _listed(names)
    if before is not None:
        same_source = made.get("source") == before.take_id
        accepted = same_source and made.get("accepted") == before.mark
        if before.state == NOT_FILMED and not accepted:
            return f"It continues from shot {before.number}, which is not filmed."
        if before.state == OUT_OF_DATE and not accepted:
            return f"It continues from shot {before.number}, which changed."
        if not same_source:
            return f"It continues from another take of shot {before.number}."
    if changed:
        return "How it joins the shot before it changed."
    return None


def film_states(tree: Mapping[str, Any]) -> Dict[int, ShotFilm]:
    """Each shot's state. A shot that continues from an out-of-date one is out of
    date too, unless the user kept its clip."""
    out: Dict[int, ShotFilm] = {}
    number = 0
    for scene in tree["scenes"]:
        for panel in scene["panels"]:
            number += 1
            previous = joins.board_join(tree, scene, panel).previous
            before = out[previous["id"]] if previous is not None else None
            now = take_parts(tree, scene, panel)
            take = joins.chosen_take(panel)
            reason = _why_outdated(take, now, before) if take else None
            out[panel["id"]] = ShotFilm(
                number=number,
                state=(
                    NOT_FILMED
                    if take is None
                    else OUT_OF_DATE if reason else UP_TO_DATE
                ),
                reason=reason,
                take_id=int(take["id"]) if take else None,
                mark=plan._digest(
                    [now, take["id"] if take else None, before.mark if before else None]
                ),
            )
    return out


def board_card(tree: Mapping[str, Any]) -> Dict[str, Any]:
    """What the list of storyboards shows of a board. ``cover``: the first filmed
    shot's clip."""
    films = film_states(tree)
    panels = [panel for scene in tree["scenes"] for panel in scene["panels"]]
    takes = [take for take in map(joins.chosen_take, panels) if take]
    beats = [beat for panel in panels for beat in panel["beats"]]
    rows = [tree, *tree["subjects"], *tree["scenes"], *panels, *beats]
    return {
        "shots": len(panels),
        "filmed": len(takes),
        "out_of_date": sum(film.state == OUT_OF_DATE for film in films.values()),
        "cover": takes[0]["file_path"] if takes else None,
        "edited_at": max(row.get("updated_at") or "" for row in rows),
    }


def keep_take(
    tree: Mapping[str, Any], panel_id: int
) -> Optional[Tuple[int, Dict[str, Any]]]:
    """The shot's chosen take, and the ``made_from`` that makes it count as filmed
    from the board as it is, until the next edit; None when it has no take."""
    films = film_states(tree)
    take_id = films[panel_id].take_id if panel_id in films else None
    if take_id is None:
        return None
    for scene in tree["scenes"]:
        for panel in scene["panels"]:
            if panel["id"] == panel_id:
                previous = joins.board_join(tree, scene, panel).previous
                before = films[previous["id"]] if previous is not None else None
                return take_id, made_from(
                    tree,
                    scene,
                    panel,
                    before.take_id if before else None,
                    before.mark if before else None,
                )
    return None


def annotate_film(tree: Dict[str, Any]) -> Dict[str, Any]:
    """Attach ``panel["film"]`` and ``videos[].stale``. Call it before
    ``annotate_plan``, which drops stored fields this reads."""
    films = film_states(tree)
    for scene in tree["scenes"]:
        for panel in scene["panels"]:
            film = films[panel["id"]]
            previous = joins.board_join(tree, scene, panel).previous
            before = films[previous["id"]] if previous is not None else None
            now = take_parts(tree, scene, panel)
            panel["film"] = {"state": film.state, "reason": film.reason}
            for video in panel.get("videos") or []:
                video["stale"] = _why_outdated(video, now, before) is not None
    for scene in tree["scenes"]:
        for panel in scene["panels"]:
            for video in panel.get("videos") or []:
                video.pop("made_from", None)
    return tree
