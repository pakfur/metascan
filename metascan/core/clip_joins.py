"""How one storyboard clip carries on from the one before it: the lengths,
the times inside the prompt, and which take of a shot is the chosen one.

Pure module (no I/O). The runner, the H3 compiler, the scene join and the
storyboard API all take their numbers from here, so a prompt's timestamps, the
length sent to ComfyUI and the frames cut at a join cannot disagree.

MiniMax H3 samples clips of ``17n + 5`` frames at 24 fps. A clip that continues
starts with the previous clip's last ``HELD_FRAMES`` frames, already finished:
the workflow trims them off its file. With Geiru drop the hold is taken from
before the previous clip's last ``DROP_FRAMES`` frames, which the new clip makes
again; the previous clip keeps them in its file and loses them at the join.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

FPS = 24
GRID_STEP = 17
GRID_BASE = 5
HELD_FRAMES = 22
DROP_FRAMES = 17
# H3's trained range ends here; no longer clip is ever asked for.
MAX_FRAMES = 362
# How long a continued shot that opens on another framing stays on the previous
# one, after the held frames, before it cuts. Without this H3 picks its own
# moment to cut.
OPENING_FRAMES = 30

# How a compiled prompt describes the extra frames at a clip's end.
TAIL_PHRASE = "to the end, the same movement carries on and nobody speaks."

JOIN_CUT = "cut"
JOIN_CONTINUE = "continue"
JOIN_MODES: Tuple[str, ...] = (JOIN_CUT, JOIN_CONTINUE)

_FRAMING_KEYS = ("shot_size", "angle", "lens")


def grid_frames(frames: int) -> int:
    """The shortest H3 clip length that holds ``frames``, at most MAX_FRAMES."""
    steps = max(0, math.ceil((frames - GRID_BASE) / GRID_STEP))
    return min(MAX_FRAMES, GRID_BASE + steps * GRID_STEP)


@dataclass(frozen=True)
class ClipTiming:
    """One clip on the sampled clock (the one H3 and its prompt see)."""

    frames: int  # what H3 samples, on the grid
    held: int = 0  # frames of the previous clip at the start
    opening: int = 0  # frames on the previous framing before the cut
    dropped: int = 0  # frames at the end that the next clip makes again
    over_s: float = 0.0  # how much of the wanted length did not fit

    @property
    def duration_s(self) -> float:
        return self.frames / FPS

    @property
    def start_s(self) -> float:
        """Where the shot's own beats begin."""
        return (self.held + self.opening) / FPS

    @property
    def end_s(self) -> float:
        """Where the shot's own beats end."""
        return (self.frames - self.dropped) / FPS

    @property
    def signature(self) -> str:
        """What a compiled prompt has to match to be rendered."""
        return f"{self.held}:{self.opening}:{self.dropped}"


# The signature of a clip with no join, also assumed for a prompt compiled
# before joins existed.
PLAIN_SIGNATURE = ClipTiming(frames=GRID_BASE).signature


def clip_timing(
    wanted_s: float, held: int = 0, opening: int = 0, dropped: int = 0
) -> ClipTiming:
    """The clip that gives a shot ``wanted_s`` seconds of its own."""
    extra = held + opening + dropped
    wanted = max(1, round(wanted_s * FPS))
    frames = grid_frames(wanted + extra)
    over = max(0, wanted + extra - frames)
    return ClipTiming(frames, held, opening, dropped, over / FPS)


def max_shot_s(held: int = 0, opening: int = 0, dropped: int = 0) -> float:
    """The longest a shot joined this way can be."""
    return (MAX_FRAMES - held - opening - dropped) / FPS


def _framing(beat: Mapping[str, Any]) -> Tuple[str, ...]:
    return tuple(str(beat.get(k) or "") for k in _FRAMING_KEYS)


def opens_on_new_framing(
    prev_beats: Sequence[Mapping[str, Any]], beats: Sequence[Mapping[str, Any]]
) -> bool:
    """True when the shot's first beat asks for another framing than the
    previous shot ended on (or is marked as a cut). A field that either side
    leaves empty is not a difference."""
    if not prev_beats or not beats:
        return False
    if beats[0].get("is_cut"):
        return True
    return any(
        a and b and a != b for a, b in zip(_framing(prev_beats[-1]), _framing(beats[0]))
    )


@dataclass(frozen=True)
class ShotJoin:
    """How one shot joins its neighbours."""

    previous: Optional[Mapping[str, Any]]  # the shot it continues from
    timing: ClipTiming
    new_place: bool = False  # it continues, but plays somewhere else


def wanted_s(panel: Mapping[str, Any]) -> float:
    """How long a shot's own part of the clip should be."""
    return float(
        panel.get("duration_s")
        or sum(float(b.get("duration_s") or 0) for b in panel.get("beats") or [])
        or 12.0
    )


def shot_join(
    panels: Sequence[Mapping[str, Any]],
    index: int,
    geiru_drop: bool,
    new_place: bool = False,
) -> ShotJoin:
    """The join of ``panels[index]``, given the storyboard's shots in order. The
    first one always starts with a cut. ``new_place``: it plays somewhere else
    than the shot before it, so a clip that continues has to cut."""
    panel = panels[index]
    previous: Optional[Mapping[str, Any]] = None
    held = opening = dropped = 0
    if index > 0 and panel.get("join_mode") == JOIN_CONTINUE:
        previous = panels[index - 1]
        held = HELD_FRAMES
        if new_place or opens_on_new_framing(
            previous.get("beats") or [], panel.get("beats") or []
        ):
            opening = OPENING_FRAMES
    if (
        geiru_drop
        and index + 1 < len(panels)
        and panels[index + 1].get("join_mode") == JOIN_CONTINUE
    ):
        dropped = DROP_FRAMES
    timing = clip_timing(wanted_s(panel), held, opening, dropped)
    return ShotJoin(previous, timing, new_place and previous is not None)


def _words(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def _plays_elsewhere(before: Mapping[str, Any], scene: Mapping[str, Any]) -> bool:
    """True when two scenes differ in place or time of day. The setting is
    prose, worded anew for each scene, so it only counts without a location."""
    key = "location" if before.get("location") and scene.get("location") else "setting"
    return any(
        bool(_words(before.get(k)) and _words(scene.get(k)))
        and _words(before.get(k)) != _words(scene.get(k))
        for k in (key, "time_of_day")
    )


def board_join(
    tree: Mapping[str, Any], scene: Mapping[str, Any], panel: Mapping[str, Any]
) -> ShotJoin:
    """The join of one shot of ``scene``. The shot before the first shot of a
    scene is the last one of the scenes before it."""
    # ``scene`` may be newer than the tree it came from.
    scenes = [
        scene if s.get("id") == scene.get("id") else s for s in tree.get("scenes") or []
    ]
    if not any(s is scene for s in scenes):
        scenes = [scene]
    placed = [(s, p) for s in scenes for p in s.get("panels") or []]
    index = next((i for i, (_, p) in enumerate(placed) if p["id"] == panel["id"]), None)
    if index is None:
        placed, index = [(scene, panel)], 0
    before = placed[index - 1][0] if index else scene
    return shot_join(
        [p for _, p in placed],
        index,
        bool(tree.get("geiru_drop", 1)),
        before is not scene and _plays_elsewhere(before, scene),
    )


def shot_numbers(tree: Mapping[str, Any]) -> Dict[int, int]:
    """Each shot's number as the user sees it: counted through all scenes."""
    ids = [p["id"] for s in tree.get("scenes") or [] for p in s.get("panels") or []]
    return {pid: n for n, pid in enumerate(ids, 1)}


def join_stale(panel: Mapping[str, Any], join: ShotJoin) -> bool:
    """True when the compiled prompt was written for another join."""
    if not (panel.get("video_prompt") or "").strip():
        return False
    compiled = panel.get("video_compiled_join") or PLAIN_SIGNATURE
    return bool(compiled != join.timing.signature)


def chosen_take(panel: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The take the user picked, else the newest one."""
    videos: List[Dict[str, Any]] = list(panel.get("videos") or [])
    if not videos:
        return None
    picked = panel.get("selected_video_id")
    for video in videos:
        if video["id"] == picked:
            return video
    return max(videos, key=lambda v: int(v["id"]))


def has_tail(take: Mapping[str, Any]) -> bool:
    """True when a take ends with the extra frames that Geiru drop makes again.

    One rendered before the next shot was set to continue ends on the shot's own
    last frame. Dropping frames from it would cut into its last beat, and the
    next clip would start in the beat before when that one is short."""
    tail = take.get("tail_frames")
    if tail is None:  # a take from before this was recorded
        return TAIL_PHRASE in (take.get("prompt_used") or "")
    return int(tail) > 0


def drops_tail(tree: Mapping[str, Any], take: Mapping[str, Any]) -> bool:
    """True when a clip continuing from ``take`` makes its extra frames again."""
    return bool(tree.get("geiru_drop", 1)) and has_tail(take)


def match_framing(
    prev_beats: Sequence[Mapping[str, Any]], beats: Sequence[Mapping[str, Any]]
) -> List[Dict[str, Any]]:
    """What to change in each of ``beats`` so that the shot opens on the framing
    the previous one ended on. Beats that share the first one's framing follow
    it, up to the first cut or change of framing."""
    changes: List[Dict[str, Any]] = [{} for _ in beats]
    if not prev_beats or not beats:
        return changes
    target = {k: prev_beats[-1][k] for k in _FRAMING_KEYS if prev_beats[-1].get(k)}
    first = _framing(beats[0])
    for i, beat in enumerate(beats):
        if i and (beat.get("is_cut") or _framing(beat) != first):
            break
        changes[i] = {k: v for k, v in target.items() if beat.get(k) != v}
    if beats[0].get("is_cut"):
        changes[0]["is_cut"] = 0
    return changes


def annotate_joins(tree: Dict[str, Any]) -> Dict[str, Any]:
    """Attach ``panel["join"]`` (what the shot header shows) to each shot."""
    for scene in tree.get("scenes") or []:
        for panel in scene.get("panels") or []:
            join = board_join(tree, scene, panel)
            t = join.timing
            take = chosen_take(panel)
            panel["join"] = {
                "continues": join.previous is not None,
                "new_framing": t.opening > 0,
                "new_place": join.new_place,
                "max_s": round(max_shot_s(t.held, t.opening, t.dropped), 2),
                "stale": join_stale(panel, join),
                "chosen_video_id": take["id"] if take else None,
            }
    return tree


@dataclass(frozen=True)
class JoinPart:
    """One take in a joined video, and how it meets the one before it."""

    panel_id: int
    take_id: int
    file_path: str
    drop_end: int  # frames cut from the end
    continues: bool  # carries on from the part before it


def plan_join(
    tree: Mapping[str, Any], scene_id: Optional[int] = None
) -> Tuple[List[JoinPart], List[str]]:
    """The chosen takes of one scene, or of the whole film, in order, and what
    the user should know about them. The joined files and the preview are both
    made from this.

    Frames are cut from a take only when the chosen take after it was really
    made from it with Geiru drop, whatever the shots' settings say now. That
    counts for the scene's last take too, so that the joined files of two
    scenes follow one another."""
    parts: List[JoinPart] = []
    warnings: List[str] = []
    placed = [(s["id"], p) for s in tree["scenes"] for p in s["panels"]]
    takes = [chosen_take(p) for _, p in placed]
    for i, take in enumerate(takes):
        if scene_id is not None and placed[i][0] != scene_id:
            continue
        if take is None:
            warnings.append(f"Shot {i + 1} has no take and was left out.")
            continue
        before = takes[i - 1] if i > 0 else None
        source = take.get("continued_from_video_id")
        continues = bool(
            source is not None and before is not None and before["id"] == source
        )
        if source is not None and not continues:
            warnings.append(
                f"Shot {i + 1} was made from another take of shot {i}, so "
                "the join will jump."
            )
        after = takes[i + 1] if i + 1 < len(takes) else None
        drop = (
            DROP_FRAMES
            if after is not None
            and after.get("continued_from_video_id") == take["id"]
            and after.get("geiru_drop")
            else 0
        )
        # The take before a scene's first one is not in the scene's own file.
        opens = scene_id is not None and i > 0 and placed[i - 1][0] != scene_id
        parts.append(
            JoinPart(
                placed[i][1]["id"],
                take["id"],
                take["file_path"],
                drop,
                continues and not opens,
            )
        )
    return parts, warnings
