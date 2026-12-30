"""Validate a ComfyUI workflow against the MS_* contract for a preset's
declared video target and generation mode.

Pure module (no I/O) layered on top of comfy_bindings: where
``resolve_bindings`` raises on the first hard failure, this module walks
the whole workflow and returns a ``ValidationReport`` -- every error and
warning at once, plus machine-applicable ``TitleFix`` suggestions (the
one fix that is safe to compute without knowing anything about a
target's node classes: renaming a misspelled ``MS_*`` title to the
closest known one).

The target/mode axis is an extension point: validators are registered
per ``(video_target, video_mode)`` pair in ``_VALIDATORS``. Only
``("minimax", "ref2va")`` and ``("minimax", "i2va")`` ship today; a pair
without a validator gets a single "no target-specific validation"
warning on top of the generic contract checks, so registering a preset
for a future target/mode never hard-fails just because its validator
hasn't been written yet.

The preset ``kind`` is the other one: ``_KIND_VALIDATORS`` maps a kind to
a validator that runs after the generic pass whatever the target and
mode (image presets have neither). Only ``"t2i"`` ships today.
"""

from __future__ import annotations

import difflib
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from metascan.core.comfy_bindings import (
    _REQUIRED_TITLES,
    _REQUIRED_WIDGETS,
    DENOISE_WIDGETS,
    MODEL_WIDGETS,
)

# Canonical axes for the association stored on workflow_presets
# (video_target / video_mode, both nullable). Extend these tuples as new
# dialects land -- the storyboard routes and the registration dialog both
# validate against them.
VIDEO_TARGETS: Tuple[str, ...] = ("minimax",)
VIDEO_MODES: Tuple[str, ...] = ("t2va", "i2va", "fl2va", "ref2va")

# Every title the MS_* contract knows, whether or not it carries required
# widgets (MS_SEED / MS_SAVE / MS_LORA_STACK have none).
KNOWN_TITLES: Tuple[str, ...] = tuple(
    sorted(
        set(_REQUIRED_WIDGETS)
        | {
            "MS_SEED",
            "MS_SAVE",
            "MS_LORA_STACK",
            "MS_SOURCE_VIDEO",
            "MS_MODEL",
            "MS_DENOISE",
        }
    )
)


@dataclass(frozen=True)
class Finding:
    """One validation result. ``level`` is 'error' (registration should be
    refused) or 'warning' (usable, but a capability will be missing)."""

    level: str
    code: str
    message: str
    node_id: Optional[str] = None


@dataclass(frozen=True)
class TitleFix:
    """A machine-applicable fix: set ``_meta.title`` on one node."""

    node_id: str
    old_title: Optional[str]
    title: str
    reason: str


@dataclass
class ValidationReport:
    findings: List[Finding] = field(default_factory=list)
    fixes: List[TitleFix] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(f.level == "error" for f in self.findings)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "findings": [asdict(f) for f in self.findings],
            "fixes": [asdict(f) for f in self.fixes],
        }


def _node_titles(workflow: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Every (node_id, MS_*-prefixed title) pair, in workflow order."""
    out: List[Tuple[str, str]] = []
    for node_id, node in workflow.items():
        if not isinstance(node, dict):
            continue
        title = (node.get("_meta") or {}).get("title")
        if isinstance(title, str) and title.startswith("MS_"):
            out.append((str(node_id), title))
    return out


def _inputs(workflow: Dict[str, Any], node_id: str) -> Dict[str, Any]:
    node = workflow.get(node_id) or {}
    inputs = node.get("inputs")
    return inputs if isinstance(inputs, dict) else {}


def _generic_findings(
    workflow: Dict[str, Any], kind: str
) -> Tuple[List[Finding], List[TitleFix], Dict[str, str]]:
    """Kind-level MS_* contract checks, mirroring resolve_bindings but as
    a full report. Returns (findings, fixes, title -> node_id map)."""
    findings: List[Finding] = []
    fixes: List[TitleFix] = []

    pairs = _node_titles(workflow)
    found: Dict[str, str] = {}
    for node_id, title in pairs:
        if title in KNOWN_TITLES and title not in found:
            found[title] = node_id

    # Duplicates of known titles.
    seen: Dict[str, int] = {}
    for _, title in pairs:
        if title in KNOWN_TITLES:
            seen[title] = seen.get(title, 0) + 1
    for title, count in sorted(seen.items()):
        if count > 1:
            findings.append(
                Finding(
                    "error",
                    "duplicate_title",
                    f"{title} appears on {count} nodes; each MS_* title may "
                    "appear on at most one node.",
                )
            )

    # Unknown MS_* titles: warn, and propose a rename when there is exactly
    # one close known match that isn't already taken.
    for node_id, title in pairs:
        if title in KNOWN_TITLES:
            continue
        candidates = [t for t in KNOWN_TITLES if t not in found]
        match = difflib.get_close_matches(title, candidates, n=1, cutoff=0.6)
        if match:
            fixes.append(
                TitleFix(
                    node_id=node_id,
                    old_title=title,
                    title=match[0],
                    reason=f"{title} looks like a misspelling of {match[0]}",
                )
            )
            findings.append(
                Finding(
                    "warning",
                    "unknown_title",
                    f"Node {node_id} has unknown title {title}; did you mean "
                    f"{match[0]}? A fix is available.",
                    node_id=node_id,
                )
            )
        else:
            findings.append(
                Finding(
                    "warning",
                    "unknown_title",
                    f"Node {node_id} has unknown MS_* title {title}; metascan "
                    "will ignore it.",
                    node_id=node_id,
                )
            )

    # Missing required titles for the kind. A pending rename fix that would
    # supply the title keeps this an error (the fix hasn't been applied),
    # but the message points at it.
    fixable = {f.title for f in fixes}
    for title in _REQUIRED_TITLES.get(kind, ()):
        if title in found:
            continue
        suffix = " A title fix above would supply it." if title in fixable else ""
        findings.append(
            Finding(
                "error",
                "missing_required",
                f"Missing required node title {title} for kind {kind!r}." + suffix,
            )
        )

    # Widget checks on bound nodes.
    for title, node_id in sorted(found.items()):
        required = _REQUIRED_WIDGETS.get(title)
        if required:
            inputs = _inputs(workflow, node_id)
            missing = [w for w in required if w not in inputs]
            if missing:
                findings.append(
                    Finding(
                        "error",
                        "missing_widget",
                        f"Node {node_id} titled {title} is missing required "
                        "widget(s): " + ", ".join(missing),
                        node_id=node_id,
                    )
                )
    if "MS_SEED" in found:
        inputs = _inputs(workflow, found["MS_SEED"])
        if "seed" not in inputs and "noise_seed" not in inputs:
            findings.append(
                Finding(
                    "error",
                    "missing_widget",
                    f"Node {found['MS_SEED']} titled MS_SEED exposes neither a "
                    "'seed' nor a 'noise_seed' widget.",
                    node_id=found["MS_SEED"],
                )
            )

    if "MS_MODEL" in found:
        inputs = _inputs(workflow, found["MS_MODEL"])
        if not any(w in inputs for w in MODEL_WIDGETS):
            findings.append(
                Finding(
                    "error",
                    "missing_widget",
                    f"Node {found['MS_MODEL']} titled MS_MODEL exposes neither a "
                    "'unet_name' nor a 'ckpt_name' widget.",
                    node_id=found["MS_MODEL"],
                )
            )

    if "MS_DENOISE" in found:
        inputs = _inputs(workflow, found["MS_DENOISE"])
        if not any(
            w in inputs and not isinstance(inputs[w], list) for w in DENOISE_WIDGETS
        ):
            findings.append(
                Finding(
                    "error",
                    "missing_widget",
                    f"Node {found['MS_DENOISE']} titled MS_DENOISE exposes neither "
                    "a 'denoise' nor a 'value' widget.",
                    node_id=found["MS_DENOISE"],
                )
            )

    if "MS_SOURCE_VIDEO" in found:
        inputs = _inputs(workflow, found["MS_SOURCE_VIDEO"])
        if "video" not in inputs and "file" not in inputs:
            findings.append(
                Finding(
                    "error",
                    "missing_widget",
                    f"Node {found['MS_SOURCE_VIDEO']} titled MS_SOURCE_VIDEO exposes "
                    "neither a 'video' nor a 'file' widget.",
                    node_id=found["MS_SOURCE_VIDEO"],
                )
            )

    return findings, fixes, found


# -- Per-(target, mode) validators ----------------------------------------

Validator = Callable[[Dict[str, Any], Dict[str, str]], List[Finding]]


def _validate_minimax_ref2va(
    workflow: Dict[str, Any], found: Dict[str, str]
) -> List[Finding]:
    """MiniMax H3 ref2va: reference pictures, voice audio, and a driven
    duration are how the storyboard pipeline feeds the workflow -- their
    absence doesn't break generation, it silently drops a capability."""
    findings: List[Finding] = []
    if "MS_REF_IMAGE" not in found:
        findings.append(
            Finding(
                "warning",
                "no_ref_image_slot",
                "No MS_REF_IMAGE slot: subject/scene reference pictures "
                "cannot be attached (ref2va is reference-driven).",
            )
        )
    if "MS_AUDIO" not in found:
        findings.append(
            Finding(
                "warning",
                "no_audio_slot",
                "No MS_AUDIO slot: subject voice references cannot be " "attached.",
            )
        )
    if "MS_DURATION" not in found:
        findings.append(
            Finding(
                "warning",
                "no_duration",
                "No MS_DURATION node: clip length will not follow the "
                "shot's duration.",
            )
        )
    context = ("MS_CONTEXT_LATENT", "MS_CONTEXT", "MS_SAVE_LATENT")
    missing = [t for t in context if t not in found]
    if missing and len(missing) < len(context):
        findings.append(
            Finding(
                "warning",
                "incomplete_context",
                f"{', '.join(missing)} missing: a shot cannot continue from the "
                "previous one without all three motion-context nodes.",
            )
        )
    for title in ("MS_FIRST_FRAME", "MS_LAST_FRAME"):
        if title in found:
            findings.append(
                Finding(
                    "warning",
                    "keyframe_slot_unused",
                    f"{title} is bound but ref2va never writes keyframes; "
                    "the baked-in image will be used verbatim.",
                    node_id=found[title],
                )
            )
    return findings


# A workflow whose sampler runs this many steps or fewer is treated as
# step-distilled (a turbo LoRA build: 4 steps, 8 at the outside). The i2v
# dialog's Steps selector (20-40) only ever drives the High quality preset,
# so the MS_STEPS expectation flips on this boundary.
STEP_DISTILLED_MAX: int = 8


def _literal_steps(node: Any) -> Optional[int]:
    """A node's literal integer ``steps`` input, or None when it has no
    such input or the input is a link (``[node_id, slot]``)."""
    if not isinstance(node, dict):
        return None
    inputs = node.get("inputs")
    value = inputs.get("steps") if isinstance(inputs, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def sampler_step_node(
    workflow: Dict[str, Any], found: Dict[str, str]
) -> Tuple[Optional[str], Optional[int]]:
    """(node id, baked-in step count) of the node that sets the sampler's
    step count: the MS_STEPS node when titled, else the node with the
    highest literal ``steps`` input. (None, None) when nothing qualifies."""
    if "MS_STEPS" in found:
        node_id = found["MS_STEPS"]
        return node_id, _literal_steps(workflow.get(node_id))
    best: Tuple[Optional[str], Optional[int]] = (None, None)
    for node_id, node in workflow.items():
        steps = _literal_steps(node)
        if steps is not None and (best[1] is None or steps > best[1]):
            best = (str(node_id), steps)
    return best


def _validate_minimax_i2va(
    workflow: Dict[str, Any], found: Dict[str, str]
) -> List[Finding]:
    """MiniMax H3 i2va (the image-to-video flow): the selected library
    image is driven into MS_FIRST_FRAME, so its absence is fatal;
    duration and the lora stack are optional capabilities."""
    findings: List[Finding] = []
    if "MS_FIRST_FRAME" not in found:
        findings.append(
            Finding(
                "error",
                "no_first_frame",
                "No MS_FIRST_FRAME node: i2va drives the selected image "
                "in as the first frame; without it the flow cannot run.",
            )
        )
    if "MS_DURATION" not in found:
        findings.append(
            Finding(
                "warning",
                "no_duration",
                "No MS_DURATION node: clip length will not follow the "
                "dialog's duration setting.",
            )
        )
    if "MS_RESOLUTION" not in found:
        findings.append(
            Finding(
                "warning",
                "no_resolution",
                "No MS_RESOLUTION node: output size will not follow the "
                "dialog's quality setting, and the clip may not match the "
                "source image's aspect ratio.",
            )
        )
    if "MS_LORA_STACK" not in found:
        findings.append(
            Finding(
                "warning",
                "no_lora_stack",
                "No MS_LORA_STACK node: the dialog's lora list cannot " "be applied.",
            )
        )
    # MS_STEPS applies to High quality presets only. The validator is not
    # told which slot a preset is headed for, so it reads the graph: a
    # full-step sampler should expose MS_STEPS, a step-distilled one must
    # not (the Fast slot never writes it, and 20-40 steps through a 4-step
    # distillation renders garbage if the preset lands in the quality slot).
    step_node, baked_steps = sampler_step_node(workflow, found)
    if baked_steps is not None:
        distilled = baked_steps <= STEP_DISTILLED_MAX
        if "MS_STEPS" not in found and not distilled:
            findings.append(
                Finding(
                    "warning",
                    "no_steps",
                    f"No MS_STEPS node: this workflow samples at {baked_steps} "
                    "steps and looks like a High quality preset, but the "
                    "dialog's Steps setting cannot be applied. Title the node "
                    "that carries the `steps` widget MS_STEPS.",
                    node_id=step_node,
                )
            )
        elif "MS_STEPS" in found and distilled:
            findings.append(
                Finding(
                    "warning",
                    "steps_on_distilled",
                    f"MS_STEPS is bound on a {baked_steps}-step workflow, which "
                    "looks step-distilled (turbo). Steps only applies to High "
                    "quality presets; remove the title from a Fast preset.",
                    node_id=step_node,
                )
            )
    for title in (
        "MS_LAST_FRAME",
        "MS_REF_IMAGE",
        "MS_REF_IMAGE_2",
        "MS_REF_IMAGE_3",
        "MS_AUDIO",
        "MS_AUDIO_2",
    ):
        if title in found:
            findings.append(
                Finding(
                    "warning",
                    "slot_unused",
                    f"{title} is bound but the i2v flow never writes it; "
                    "the baked-in value will be used verbatim.",
                    node_id=found[title],
                )
            )
    return findings


_VALIDATORS: Dict[Tuple[str, str], Validator] = {
    ("minimax", "ref2va"): _validate_minimax_ref2va,
    ("minimax", "i2va"): _validate_minimax_i2va,
}


# -- Per-kind validators ----------------------------------------------------


def _validate_t2i(workflow: Dict[str, Any], found: Dict[str, str]) -> List[Finding]:
    """Text-to-image presets: the T2I dialog offers a LoRA list and, for
    models that take one, a negative prompt. Neither is needed to render --
    their absence silently drops a capability rather than breaking the
    workflow, so both are warnings."""
    findings: List[Finding] = []
    if "MS_LORA_STACK" not in found:
        findings.append(
            Finding(
                "warning",
                "no_lora_stack",
                "No MS_LORA_STACK node: LoRAs chosen in the T2I dialog cannot "
                "be applied, and a batch that includes one is refused.",
            )
        )
    if "MS_NEGATIVE" not in found:
        findings.append(
            Finding(
                "warning",
                "no_negative",
                "No MS_NEGATIVE node: the T2I dialog's negative prompt cannot "
                "be applied and will be ignored. That is expected for a model "
                "that takes none (Krea 2, Z-Image); MOSS-Image, Qwen-Image and SDXL use one.",
            )
        )
    return findings


def _audio_reaches(workflow: Dict[str, Any], node_id: str) -> bool:
    """True when ``node_id`` or anything upstream has a linked ``audio`` input."""
    seen = set()
    todo = [node_id]
    while todo:
        current = todo.pop()
        if current in seen:
            continue
        seen.add(current)
        for name, value in _inputs(workflow, current).items():
            # In an API-format graph a link is [node_id, output_index].
            if isinstance(value, list) and value and str(value[0]) in workflow:
                if name == "audio":
                    return True
                todo.append(str(value[0]))
    return False


def _validate_upscale_video(
    workflow: Dict[str, Any], found: Dict[str, str]
) -> List[Finding]:
    """Keeping the soundtrack is the workflow's job: a graph that never wires
    audio into its output silently drops it from the library file."""
    if "MS_SAVE" not in found or _audio_reaches(workflow, found["MS_SAVE"]):
        return []
    return [
        Finding(
            "warning",
            "no_audio_output",
            "Nothing wires audio into MS_SAVE: an upscaled video will have no "
            "soundtrack. Connect the video loader's audio output to the save "
            "node to keep it.",
            node_id=found["MS_SAVE"],
        )
    ]


_KIND_VALIDATORS: Dict[str, Validator] = {
    "t2i": _validate_t2i,
    "upscale_video": _validate_upscale_video,
}


def validate_workflow(
    workflow: Dict[str, Any],
    kind: str,
    video_target: Optional[str] = None,
    video_mode: Optional[str] = None,
) -> ValidationReport:
    """Full-workflow validation: the generic MS_* contract for ``kind``,
    then the kind's own validator when one is registered (whatever the
    target and mode), then the (target, mode) validator when one is."""
    findings, fixes, found = _generic_findings(workflow, kind)
    kind_validator = _KIND_VALIDATORS.get(kind)
    if kind_validator is not None:
        findings.extend(kind_validator(workflow, found))
    if video_target and video_mode:
        validator = _VALIDATORS.get((video_target, video_mode))
        if validator is not None:
            findings.extend(validator(workflow, found))
        else:
            findings.append(
                Finding(
                    "warning",
                    "no_validator",
                    f"No target-specific validation exists yet for "
                    f"({video_target}, {video_mode}); only the generic MS_* "
                    "contract was checked.",
                )
            )
    return ValidationReport(findings=findings, fixes=fixes)


def apply_fixes(workflow: Dict[str, Any], fixes: List[TitleFix]) -> Dict[str, Any]:
    """Return a deep copy of ``workflow`` with each fix's title applied.
    A fix whose node no longer exists is skipped silently -- fixes are
    computed against the same graph they are applied to in practice."""
    graph: Dict[str, Any] = json.loads(json.dumps(workflow))
    for fix in fixes:
        node = graph.get(fix.node_id)
        if isinstance(node, dict):
            meta = node.setdefault("_meta", {})
            if isinstance(meta, dict):
                meta["title"] = fix.title
    return graph


__all__ = [
    "Finding",
    "STEP_DISTILLED_MAX",
    "TitleFix",
    "ValidationReport",
    "VIDEO_MODES",
    "VIDEO_TARGETS",
    "apply_fixes",
    "sampler_step_node",
    "validate_workflow",
]
