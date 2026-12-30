"""How clips join: lengths, the chosen take, the prompt's times and the
exact-frame scene join."""

import subprocess

import numpy as np
import pytest

from metascan.cache.thumbnail import get_ffmpeg_path
from metascan.core import clip_joins as joins
from metascan.core import h3_compiler as h3
from metascan.core.clip_latents import clip_latents_dir, sweep_clip_latents
from metascan.utils import clip_concat
from metascan.utils.clip_concat import Clip, join_clips


def _panel(pid, mode="cut", duration_s=5.0, framing="MS", videos=(), **kw):
    return {
        "id": pid,
        "join_mode": mode,
        "duration_s": duration_s,
        "beats": [{"shot_size": framing, "duration_s": duration_s}],
        "videos": list(videos),
        **kw,
    }


# -- lengths ----------------------------------------------------------------


@pytest.mark.parametrize("wanted", [0.5, 3.0, 5.0, 7.3, 12.0, 13.4])
@pytest.mark.parametrize("held,opening,dropped", [(0, 0, 0), (22, 0, 17), (22, 30, 17)])
def test_length_is_on_the_grid_and_holds_the_shot(wanted, held, opening, dropped):
    t = joins.clip_timing(wanted, held, opening, dropped)
    assert (t.frames - 5) % 17 == 0
    if t.over_s == 0:
        assert t.end_s - t.start_s >= wanted - 1 / 24
        assert t.end_s - t.start_s < wanted + 18 / 24
    else:
        assert t.frames == 362


def test_longest_shot_per_join():
    assert joins.max_shot_s() == pytest.approx(362 / 24)
    assert joins.max_shot_s(held=22) == pytest.approx(340 / 24)
    assert joins.max_shot_s(held=22, dropped=17) == pytest.approx(323 / 24)
    t = joins.clip_timing(20.0, held=22)
    assert t.frames == 362
    assert t.over_s == pytest.approx(20 - 340 / 24)


def test_shot_join_reads_both_neighbours():
    panels = [_panel(1, "continue"), _panel(2, "continue"), _panel(3), _panel(4)]
    first, second, third, _ = (joins.shot_join(panels, i, True) for i in range(4))
    # The first shot of a storyboard always starts with a cut.
    assert first.previous is None and first.timing.signature == "0:0:17"
    assert second.previous is panels[0] and second.timing.signature == "22:0:0"
    assert third.timing.signature == joins.PLAIN_SIGNATURE
    assert joins.shot_join(panels, 0, False).timing.dropped == 0


def test_new_framing_gets_an_opening():
    panels = [_panel(1, framing="WS"), _panel(2, "continue", framing="CU")]
    assert joins.shot_join(panels, 1, True).timing.signature == "22:30:0"
    panels[0]["beats"][0]["shot_size"] = None
    assert joins.shot_join(panels, 1, True).timing.opening == 0


def test_stale_only_when_a_compiled_prompt_has_another_join():
    panels = [_panel(1), _panel(2, "continue")]
    join = joins.shot_join(panels, 1, True)
    assert not joins.join_stale(panels[1], join)  # never compiled
    panels[1]["video_prompt"] = "x"
    assert joins.join_stale(panels[1], join)  # compiled before joins existed
    panels[1]["video_compiled_join"] = "22:0:0"
    assert not joins.join_stale(panels[1], join)


# -- takes ------------------------------------------------------------------


def _take(vid, **kw):
    return {"id": vid, "file_path": f"{vid}.mp4", **kw}


def test_chosen_take_is_the_pick_else_the_newest():
    p = _panel(1, videos=[_take(3), _take(9)])
    assert joins.chosen_take(p)["id"] == 9
    p["selected_video_id"] = 3
    assert joins.chosen_take(p)["id"] == 3
    p["selected_video_id"] = 77  # gone
    assert joins.chosen_take(p)["id"] == 9
    assert joins.chosen_take(_panel(1)) is None


def _tree(*scenes, **kw):
    return {
        "scenes": [{"id": i, "panels": list(p)} for i, p in enumerate(scenes, 1)],
        **kw,
    }


def test_scene_join_drops_frames_only_before_a_take_made_from_that_one():
    made = _take(2, continued_from_video_id=1, geiru_drop=1)
    parts, warnings = joins.plan_scene_join(
        _tree([_panel(1, videos=[_take(1)]), _panel(2, videos=[made])]), 1
    )
    assert [(p.drop_end, p.continues) for p in parts] == [(17, False), (0, True)]
    assert warnings == []

    # The user picked another take of shot 1 since.
    other = _panel(1, videos=[_take(1), _take(5)])
    parts, warnings = joins.plan_scene_join(_tree([other, _panel(2, videos=[made])]), 1)
    assert [(p.drop_end, p.continues) for p in parts] == [(0, False), (0, False)]
    assert "another take" in warnings[0]

    parts, warnings = joins.plan_scene_join(
        _tree([_panel(1), _panel(2, videos=[_take(4)])]), 1
    )
    assert len(parts) == 1 and "no take" in warnings[0]


def test_joined_scenes_follow_one_another():
    """Scene 2 opens on a take made from the end of scene 1."""
    made = _take(2, continued_from_video_id=1, geiru_drop=1)
    first = _panel(1, videos=[_take(1)])
    tree = _tree([first], [_panel(2, videos=[made])])
    parts, warnings = joins.plan_scene_join(tree, 1)
    assert [(p.drop_end, p.continues) for p in parts] == [(17, False)]
    parts, more = joins.plan_scene_join(tree, 2)
    # Nothing is before it in its own file.
    assert [(p.drop_end, p.continues) for p in parts] == [(0, False)]
    assert warnings == more == []

    first["videos"].append(_take(5))
    _, warnings = joins.plan_scene_join(tree, 2)
    assert "Shot 2 was made from another take of shot 1" in warnings[0]


# -- across scenes ----------------------------------------------------------


def test_first_shot_of_a_scene_continues_from_the_scene_before():
    tree = _tree([_panel(1, "continue"), _panel(2)], [], [_panel(3, "continue")])
    one, _, three = tree["scenes"]
    assert joins.shot_numbers(tree) == {1: 1, 2: 2, 3: 3}
    assert joins.board_join(tree, one, one["panels"][0]).previous is None
    assert joins.board_join(tree, one, one["panels"][1]).timing.signature == "0:0:17"
    join = joins.board_join(tree, three, three["panels"][0])
    assert join.previous is one["panels"][1]
    assert join.timing.signature == "22:0:0" and not join.new_place


@pytest.mark.parametrize(
    "before, after, elsewhere",
    [
        ({"location": "Pier"}, {"location": " pier"}, False),
        ({"location": "Pier"}, {"location": "Kitchen"}, True),
        ({"time_of_day": "dawn"}, {"time_of_day": "night"}, True),
        ({"setting": "A pier"}, {"setting": "A kitchen"}, True),
        # The same place in other words.
        (
            {"location": "Pier", "setting": "A wet pier"},
            {"location": "Pier", "setting": "The pier in rain"},
            False,
        ),
        ({"location": "Pier"}, {}, False),
    ],
)
def test_a_new_place_gets_a_cut(before, after, elsewhere):
    tree = _tree([_panel(1)], [_panel(2, "continue")])
    tree["scenes"][0].update(before)
    tree["scenes"][1].update(after)
    scene = tree["scenes"][1]
    join = joins.board_join(tree, scene, scene["panels"][0])
    assert join.new_place is elsewhere
    assert join.timing.opening == (joins.OPENING_FRAMES if elsewhere else 0)
    # Without a join there is nothing to cut away from.
    scene["panels"][0]["join_mode"] = "cut"
    assert not joins.board_join(tree, scene, scene["panels"][0]).new_place


def test_prompt_tells_the_new_place_at_the_cut():
    beats = [{"action": "She sits.", "shot_size": "MS", "duration_s": 5}]
    scene = {"setting": "a kitchen", "time_of_day": "night"}
    refplan = h3.assign_reference_labels([], scene)

    def render(elsewhere):
        timeline = h3.compute_timeline(
            beats,
            7.0,
            "ref2va",
            refplan,
            start_s=2.0,
            opening_framing="wide shot",
            opening_elsewhere=elsewhere,
        )
        speakers = h3.assign_speakers(beats, [], refplan)
        return h3.render_detailed_description(
            "cinematic", beats, timeline, speakers, [], refplan, scene
        ).split("\n")

    top, opening, cut = render(True)
    assert "kitchen" not in top + opening and "same place as before" in opening
    assert cut.startswith("[Shot 2] At 00:02.000, the shot cuts. It is another place")
    assert "a kitchen" in cut and "night" in cut and "unchanged" not in cut
    top, opening, cut = render(False)
    assert "kitchen" in top and "unchanged" in cut


# -- the prompt -------------------------------------------------------------


def _describe(beats, timing, **kw):
    refplan = h3.RefPlan({}, None, [], None)
    timeline = h3.compute_timeline(
        beats,
        timing.duration_s,
        "ref2va",
        refplan,
        start_s=timing.start_s,
        end_s=timing.end_s if timing.dropped else None,
        **kw,
    )
    speakers = h3.assign_speakers(beats, [], refplan)
    text = h3.render_detailed_description("noir", beats, timeline, speakers)
    return text, timeline


BEATS = [
    {"action": "He opens the door", "duration_s": 2.0, "shot_size": "CU"},
    {"action": "He walks in", "duration_s": 2.0},
]


def test_continued_prompt_waits_for_the_held_frames():
    timing = joins.clip_timing(4.0, held=22, dropped=17)
    text, timeline = _describe(BEATS, timing)
    assert "[Shot 2]" not in text
    assert "continues from the previous clip" in text
    assert f"At {h3.format_timecode(22 / 24)}, " in text
    assert timeline.beat_starts[0] == pytest.approx(22 / 24)
    assert f"From {h3.format_timecode(timing.end_s)} to the end" in text


def test_new_framing_opens_on_the_old_one_and_then_cuts():
    timing = joins.clip_timing(4.0, held=22, opening=30)
    text, timeline = _describe(BEATS, timing, opening_framing="wide shot")
    assert [s.number for s in timeline.shots] == [1, 2]
    assert timeline.shots[0].beat_indices == []
    assert timeline.shots[1].start_s == pytest.approx(52 / 24)
    opening, rest = text.split("[Shot 2]")
    assert "wide shot" in opening and "nobody speaks" in opening
    assert "He opens the door" in rest
    assert h3.format_timecode(52 / 24) in rest


def test_a_plain_clip_reads_as_before():
    timing = joins.clip_timing(4.0)
    text, _ = _describe(BEATS, timing)
    assert "previous clip" not in text and "to the end" not in text
    assert "At 00:00" not in text.split("He opens")[0]


# -- the scene join ---------------------------------------------------------

needs_ffmpeg = pytest.mark.skipif(not get_ffmpeg_path(), reason="ffmpeg not found")


def _clip(path, frames, luma, audio_s=None):
    """A flat grey clip, with a tone when ``audio_s`` is given."""
    cmd = [get_ffmpeg_path(), "-v", "error", "-y", "-f", "lavfi", "-i"]
    cmd += [f"color=c=0x{luma:02x}{luma:02x}{luma:02x}:s=64x48:r=24"]
    if audio_s:
        cmd += ["-f", "lavfi", "-t", str(audio_s), "-i", "sine=440:sample_rate=48000"]
    cmd += ["-frames:v", str(frames), "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(cmd, check=True, capture_output=True)
    return path


def _lumas(path):
    raw = subprocess.run(
        [get_ffmpeg_path(), "-v", "error", "-i", str(path), "-vf", "scale=1:1"]
        + ["-f", "rawvideo", "-pix_fmt", "gray", "-"],
        check=True,
        capture_output=True,
    ).stdout
    return list(raw)


@needs_ffmpeg
def test_join_cuts_at_the_exact_frame(tmp_path):
    a = _clip(tmp_path / "a.mp4", 40, 0x20, audio_s=1.0)  # sound too short
    b = _clip(tmp_path / "b.mp4", 24, 0xD0)  # and none at all
    c = _clip(tmp_path / "c.mp4", 24, 0x20, audio_s=3.0)
    out = tmp_path / "out" / "joined.mp4"
    seconds = join_clips([Clip(a, 17), Clip(b, 0, True), Clip(c)], out)

    assert seconds == pytest.approx((23 + 24 + 24) / 24)
    lumas = _lumas(out)
    assert len(lumas) == 71
    bright = [i for i, v in enumerate(lumas) if v > 128]
    assert bright == list(range(23, 47))
    assert [p.name for p in out.parent.iterdir()] == ["joined.mp4"]


@needs_ffmpeg
def test_failed_join_leaves_no_file(tmp_path):
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"not a video")
    with pytest.raises(RuntimeError):
        join_clips([Clip(bad)], tmp_path / "out.mp4")
    assert not (tmp_path / "out.mp4").exists()


def test_sound_keeps_step_with_the_frames():
    rate = clip_concat.SAMPLE_RATE
    tone = np.ones((rate * 2, 2), np.float32) * 0.5
    short = np.ones((100, 2), np.float32)
    kept = [23 / 24, 25 / 24, 7 / 24]
    out = clip_concat.assemble_sound(
        [(tone, kept[0], False), (short, kept[1], True), (tone, kept[2], False)]
    )
    assert len(out) == round(sum(kept) * rate)
    # The same sound on both sides of a continued join stays level.
    level = clip_concat.assemble_sound([(tone, 0.5, False), (tone, 0.5, True)])
    assert np.allclose(level, 0.5)


# -- latents ----------------------------------------------------------------


def test_sweep_removes_only_unused_old_latents():
    class Db:
        def clip_latent_names(self):
            return {"used.safetensors"}

    folder = clip_latents_dir()
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("used.safetensors", "lost.safetensors", "note.txt"):
        (folder / name).write_bytes(b"x")
    assert sweep_clip_latents(Db()) == 0  # too young
    assert sweep_clip_latents(Db(), 0.0) == 1
    assert {f.name for f in folder.iterdir()} == {"used.safetensors", "note.txt"}


def test_tail_of_a_take():
    tailed = h3._carry_on_sentence(6.0)
    assert joins.has_tail({"tail_frames": 17})
    assert not joins.has_tail({"tail_frames": 0, "prompt_used": tailed})
    # A take from before the frames were recorded: its prompt tells.
    assert joins.has_tail({"tail_frames": None, "prompt_used": tailed})
    assert not joins.has_tail({"tail_frames": None, "prompt_used": "She sits."})
