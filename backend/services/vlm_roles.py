"""Writer and general VLM model roles.

Two roles share the llama-server pool:

* ``writer`` -- T2I prompt writing (and its variants), I2V prompt
  writing and the Prompt Playground chat. Defaults to ``qwen3vl-8b`` (``WRITER_DEFAULT_MODEL``): writer
  adapters are trained on it and the scorecard's base-writer baseline is
  measured with it. A writer on another model (Qwen4) writes Base prompts
  only: it loads no adapter (``writer_adapters_served`` is False, the
  snapshot says so). Never a model whose spec says ``writer_allowed=False``.
* ``general`` -- tagging, retag, ``/api/prompt/*``, the LLM proxy and
  storyboards. Defaults to the preloaded VLM, else the hardware pick.

The Prompt Playground may pick another model for itself: a third, unsaved
slot (``playground_client``) that is no role. A pick one of the roles already
uses shares that role's client; any other gets its own, and the next pick
retires it. Neither role, nor the config, ever changes for it.

Both roles naming the same model share ONE ``VlmClient`` (one
llama-server). Two ids mean two clients, each with its own port, stderr
drainer and supervision -- the ``VlmClient`` rules apply per instance.
Distinct models stay loaded together only when their ``approx_vram_gb`` fit
in the detected VRAM minus ``VRAM_HEADROOM_GB``; otherwise they take turns:
before one spawns, others are shut down until it fits (after a bounded wait
for their in-flight requests). Neither role changes model -- only which one
is resident.

ComfyUI keeps its last model in VRAM after a render. A spawn that finds too
little VRAM free asks it to let go first (``reclaim_gpu``): Windows does not
refuse a model that does not fit, it pages part of it to system memory, and
every request then runs many times slower and times out.

A client no role uses any more is *retired*: it refuses to start again,
so a caller still holding it cannot respawn the old model untracked.

Prompt-writer adapters (LoRA fine-tunes of the writer model) are served
by the writer's llama-server: it spawns with ``--lora <file>`` for every
servable registry adapter whose base model is the writer model, and a
request picks one by position. ``refresh_adapters()`` re-reads the
registry; a client whose running server has a different list is restarted
when it is idle (no request in flight or waiting, no hold, not loading),
otherwise ``restart_pending`` is set and the restart happens after its next
idle moment. A stopped client just spawns with the new list next time.

Config keys: ``models.writer_vlm`` / ``models.general_vlm``.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Literal,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from metascan.core.hardware import free_cuda_vram_gb
from metascan.core.vlm_client import is_background_vlm_work
from metascan.core.writer_adapters import (
    ADAPTER_BASE_MODEL,
    AdapterFile,
    writer_serves_adapters,
)
from metascan.core.vlm_models import (
    REGISTRY,
    is_retired,
    replacement_for,
    serving_spec,
    WRITER_DEFAULT_MODEL,
    writer_allowed,
    writer_missing_hint,
)

logger = logging.getLogger(__name__)

Role = Literal["writer", "general"]
ROLES: Tuple[Role, Role] = ("writer", "general")

# VRAM kept free when deciding whether two role models fit together.
VRAM_HEADROOM_GB = 2.0
# How long a swap waits for the outgoing client's in-flight requests.
IDLE_TIMEOUT_S = 30.0
# A client whose last request ended less than this ago counts as busy (a
# tagging batch between two items), so the roles do not swap per item.
SWAP_GRACE_S = 0.5
# How long a swap waits for the other client's model load to finish
# (matches VlmClient.ensure_started's wait for a load in progress).
LOAD_TIMEOUT_S = 600.0
# Background work (tag drain, retag) only takes the GPU back from the other
# role once that role has been idle this long: a writer between two
# Generate Prompt clicks, or between captions, is not evicted.
BACKGROUND_GRACE_S = 30.0
# Poll interval of a background swap's wait.
_BACKGROUND_POLL_S = 0.05

NOTE_TAKE_TURNS = (
    "writer and tagging models take turns — they don't fit in VRAM together"
)
NOTE_WRITER_FALLS_BACK = "writer falls back to general"
NOTE_WRITER_BASE_ONLY = (
    "the writer writes Base prompts only: writer adapters run on {base}"
)

_RESIDENT_STATES = ("spawning", "loading", "ready")


class WriterModelNotAllowed(ValueError):
    """The model may not serve the writer role (``writer_allowed=False``)."""


class ModelRetired(ValueError):
    """The model is retired: a role can no longer be pointed at it."""


@dataclass(frozen=True)
class AdapterSlot:
    """An adapter the writer client loads: ``position`` is its index in the
    ``--lora`` list the writer's next spawn uses."""

    adapter_id: int
    position: int
    path: Path


# Poll interval of a deferred adapter restart's wait for an idle client.
_ADAPTER_RESTART_POLL_S = 0.05


@dataclass(frozen=True)
class RoleModels:
    writer: Optional[str]
    general: Optional[str]
    # The writer is unset and uses the general model because the writer
    # default is not installed.
    writer_falls_back: bool = False
    # The writer's model is not installed (consumers fall back / refuse).
    writer_missing: bool = False


def _writer_for(
    writer_cfg: Optional[str],
    general: Optional[str],
    installed: Callable[[str], bool],
) -> Tuple[str, bool]:
    """(writer model, falls back to general) for a valid-or-None writer_cfg.

    A retired writer gives way to the writer default once that is
    installed, and keeps writing until then."""
    if writer_cfg is not None and not (
        is_retired(writer_cfg) and installed(WRITER_DEFAULT_MODEL)
    ):
        return writer_cfg, False
    if installed(WRITER_DEFAULT_MODEL):
        return WRITER_DEFAULT_MODEL, False
    if general is not None and writer_allowed(general):
        return general, True
    return WRITER_DEFAULT_MODEL, False


def _valid_writer_cfg(writer_cfg: Optional[str]) -> Optional[str]:
    if writer_cfg is None:
        return None
    if writer_cfg in REGISTRY and writer_allowed(writer_cfg):
        return writer_cfg
    logger.warning(
        "Ignoring models.writer_vlm %r: not a model the prompt writer can use",
        writer_cfg,
    )
    return None


def resolve_role_models(
    writer_cfg: Optional[str],
    general_cfg: Optional[str],
    *,
    installed: Callable[[str], bool],
    general_default: Callable[[], Optional[str]],
    usable: Optional[Callable[[str], bool]] = None,
) -> RoleModels:
    """Turn the configured ids (``None`` = unset) into the models to use.

    A configured id the registry does not know, or a configured writer the
    writer may not use, is ignored with a warning and the default applies.
    Writer default: ``WRITER_DEFAULT_MODEL`` when installed, else the
    general model when the writer may use it, else ``WRITER_DEFAULT_MODEL``
    anyway (flagged missing: T2I falls back, I2V says to download it).
    """
    general = general_cfg if general_cfg in REGISTRY else None
    if general_cfg is not None and general is None:
        logger.warning("Ignoring unknown models.general_vlm %r", general_cfg)
    if general is None:
        general = general_default()
    if usable is not None:
        general = replacement_for(general, usable)
    writer, falls_back = _writer_for(_valid_writer_cfg(writer_cfg), general, installed)
    return RoleModels(
        writer=writer,
        general=general,
        writer_falls_back=falls_back,
        writer_missing=not installed(writer),
    )


def vram_budget_gb(report: Any) -> Optional[float]:
    """VRAM the role models may share: CUDA VRAM, Apple unified memory
    (``ram_gb``) on MPS, None (unknown / CPU only) otherwise."""
    cuda = getattr(report, "cuda", None)
    if cuda is not None:
        return float(cuda.vram_gb)
    if getattr(report, "mps", False) and getattr(report, "ram_gb", None):
        return float(report.ram_gb)
    return None


def default_general_model() -> Optional[str]:
    """The hardware pick for the general role: the installed
    recommendation, else the bare recommendation (None on cpu_only)."""
    from backend.services.scan_dispatch import (
        preferred_vlm_model_id,
        recommended_vlm_model_id,
    )
    from metascan.core.hardware import detect_hardware

    report = detect_hardware()
    return preferred_vlm_model_id(report) or recommended_vlm_model_id(report)


def persist_role_model(role: Role, model_id: str) -> None:
    """Write ``models.<role>_vlm`` to config.json, keeping every other key."""
    from backend import config as app_config

    cfg = app_config.load_app_config()
    cfg.setdefault("models", {})[f"{role}_vlm"] = model_id
    app_config.save_app_config(cfg)


class VlmRoles:
    """Maps each role to a client; equal model ids share one client.

    ``writer=None`` means the writer is unset: it follows the default rule
    (``WRITER_DEFAULT_MODEL`` when installed, else the general model) and
    ``refresh()`` re-applies the rule after a download or a general change.
    """

    def __init__(
        self,
        *,
        writer: Optional[str],
        general: Optional[str],
        client_factory: Callable[[], Any],
        save_model: Optional[Callable[[Role, str], None]] = None,
        installed: Optional[Callable[[str], bool]] = None,
        available: Optional[Callable[[str], bool]] = None,
        vram_gb: Optional[float] = None,
        cuda_vram_gb: Optional[float] = None,
        idle_timeout_s: float = IDLE_TIMEOUT_S,
        swap_grace_s: float = SWAP_GRACE_S,
        load_timeout_s: float = LOAD_TIMEOUT_S,
        background_grace_s: float = BACKGROUND_GRACE_S,
        adapter_source: Optional[Callable[[], Sequence[AdapterFile]]] = None,
        context_per_request: Optional[int] = None,
        free_vram_gb: Callable[[], Optional[float]] = free_cuda_vram_gb,
    ) -> None:
        self._factory = client_factory
        # Asks the GPU's other user (ComfyUI) to unload its models; set once
        # its client exists. None: nobody to ask.
        self.reclaim_gpu: Optional[Callable[[], Awaitable[Any]]] = None
        self._free_vram_gb = free_vram_gb
        # models.context_per_request: every client's, see ``set_context``.
        self._context = context_per_request
        # Reads the servable adapters off the registry (sync: DB + disk);
        # None means no adapters are served.
        self._adapter_source = adapter_source
        self._adapter_files: List[AdapterFile] = []
        # Adapters being deleted: never loaded again by this process, even
        # while their registry row survives a failed file removal.
        self._withdrawn: Set[int] = set()
        self._restart_task: Optional["asyncio.Task[None]"] = None
        self._save = save_model
        self._installed: Callable[[str], bool] = installed or (lambda _mid: True)
        # The model's hardware gate on this host (a retired model moves only
        # to a replacement that is installed AND available here).
        self._available: Callable[[str], bool] = available or (lambda _mid: True)
        self._vram_gb = vram_gb
        # CUDA VRAM alone decides how many slots a model is served with
        # (VlmClient: serving_spec), so its VRAM as served here.
        self._cuda_vram_gb = cuda_vram_gb
        self._idle_timeout_s = idle_timeout_s
        self._swap_grace_s = swap_grace_s
        self._load_timeout_s = load_timeout_s
        self._background_grace_s = background_grace_s
        self._writer_cfg: Optional[str] = writer
        # The configured general model; a retired one is served by its
        # replacement once that is usable (``resolve``).
        self._general_cfg: Optional[str] = general
        self._models: Dict[Role, Optional[str]] = {
            "writer": None,
            "general": self.resolve(general),
        }
        self._models["writer"] = self._effective_writer()
        if self._writer_cfg is None and self.writer_missing:
            logger.warning(
                "%s; the general model %s cannot write prompts",
                writer_missing_hint(str(self._models["writer"])),
                general,
            )
        self._clients: Dict[Optional[str], Any] = {}
        # The Prompt Playground's own model; None: it uses a role's client.
        self._playground: Optional[str] = None
        self._playground_lock = asyncio.Lock()
        self._lock = asyncio.Lock()
        self._residency_lock = asyncio.Lock()
        self._rebuild()

    @classmethod
    def from_config(
        cls,
        config: Dict[str, Any],
        *,
        client_factory: Callable[[], Any],
        save_model: Optional[Callable[[Role, str], None]] = persist_role_model,
        adapter_source: Optional[Callable[[], Sequence[AdapterFile]]] = None,
    ) -> "VlmRoles":
        """Build from the app config (sync: probes hardware and disk).

        An unset general role takes the first VLM in
        ``models.preload_at_startup`` -- before roles that was the loaded
        model ``pick_vlm_model`` chose -- else the hardware pick. A failing
        hardware probe leaves it unset (and the VRAM unknown) rather than
        failing startup."""
        from backend.config import (
            get_context_per_request,
            get_models_config,
            get_vlm_roles_config,
        )
        from metascan.core.vlm_select import vlm_model_installed

        preloaded: List[str] = [
            str(mid)
            for mid in get_models_config(config)["preload_at_startup"]
            if mid in REGISTRY
        ]

        def _general_default() -> Optional[str]:
            if preloaded:
                return preloaded[0]
            try:
                return default_general_model()
            except Exception:
                logger.exception("Could not pick a default general VLM model")
                return None

        raw = get_vlm_roles_config(config)
        general = raw["general_vlm"] if raw["general_vlm"] in REGISTRY else None
        if raw["general_vlm"] is not None and general is None:
            logger.warning("Ignoring unknown models.general_vlm %r", raw["general_vlm"])
        if general is None:
            general = _general_default()

        vram: Optional[float] = None
        cuda_vram: Optional[float] = None
        try:
            from metascan.core.hardware import detect_hardware

            report = detect_hardware()
            vram = vram_budget_gb(report)
            cuda = getattr(report, "cuda", None)
            cuda_vram = float(cuda.vram_gb) if cuda is not None else None
        except Exception:
            logger.exception("Could not read the VRAM budget for the VLM roles")

        def _available(mid: str) -> bool:
            from metascan.core.hardware import detect_hardware, feature_gates

            gate = feature_gates(detect_hardware()).get(mid)
            return gate is not None and gate.available

        return cls(
            writer=_valid_writer_cfg(raw["writer_vlm"]),
            general=general,
            client_factory=client_factory,
            save_model=save_model,
            installed=vlm_model_installed,
            available=_available,
            vram_gb=vram,
            cuda_vram_gb=cuda_vram,
            adapter_source=adapter_source,
            context_per_request=get_context_per_request(config),
        )

    # ---- lookups -------------------------------------------------------

    def _usable(self, model_id: str) -> bool:
        try:
            return self._installed(model_id) and self._available(model_id)
        except Exception:
            logger.exception("Could not check whether %s is usable", model_id)
            return False

    def resolve(self, model_id: Optional[str]) -> Optional[str]:
        """``model_id``, or the replacement a retired one is served by."""
        return replacement_for(model_id, self._usable)

    def client(self, role: Role) -> Any:
        return self._clients[self._models[role]]

    def model_id(self, role: Role) -> Optional[str]:
        return self._models[role]

    @property
    def shared(self) -> bool:
        return self.client("writer") is self.client("general")

    def _effective_writer(self) -> Optional[str]:
        writer, _ = _writer_for(
            self._writer_cfg, self._models["general"], self._installed
        )
        return writer

    @property
    def writer_falls_back(self) -> bool:
        """Computed from the current state: unset writer, default missing,
        general used instead."""
        _, falls_back = _writer_for(
            self._writer_cfg, self._models["general"], self._installed
        )
        return falls_back

    @property
    def writer_missing(self) -> bool:
        mid = self._models["writer"]
        return mid is not None and not self._installed(mid)

    @property
    def co_resident(self) -> bool:
        """True when both role models may stay loaded at once: one shared
        model, a role with no model, or both fit in VRAM with headroom."""
        return self._fit_together(self._models.values())

    def _fit_together(self, models: Iterable[Optional[str]]) -> bool:
        """True when ``models`` (None: no model) may all be loaded at once."""
        mids = {mid for mid in models if mid is not None}
        if len(mids) < 2:
            return True
        if self._vram_gb is None:
            return False
        if any(
            getattr(c, "context_stale", False) is True
            and getattr(c, "state", None) in _RESIDENT_STATES
            for c in self._clients.values()
        ):
            # Still running with the old context size: its VRAM is not what
            # the sum below says. It restarts at its next idle.
            return False
        # As served here: a large GPU gives the big models more slots, and a
        # larger context costs VRAM too (serving_spec).
        need = sum(self._served_vram_gb(mid) for mid in mids)
        return need <= self._vram_gb - VRAM_HEADROOM_GB

    def _served_vram_gb(self, model_id: str) -> float:
        return serving_spec(
            REGISTRY[model_id], self._cuda_vram_gb, self._context
        ).approx_vram_gb

    def distinct_clients(self) -> List[Any]:
        """Each client once, writer first, the playground's own last."""
        out: List[Any] = []
        for role in ROLES:
            c = self.client(role)
            if not any(c is seen for seen in out):
                out.append(c)
        if self._playground is not None:
            out.append(self._clients[self._playground])
        return out

    def roles_of(self, client: Any) -> List[Role]:
        return [role for role in ROLES if self.client(role) is client]

    def notes(self) -> List[str]:
        out: List[str] = []
        if self.writer_missing:
            out.append(writer_missing_hint(str(self._models["writer"])))
        if self.writer_falls_back:
            out.append(NOTE_WRITER_FALLS_BACK)
        if not self.writer_adapters_served:
            out.append(
                NOTE_WRITER_BASE_ONLY.format(
                    base=REGISTRY[ADAPTER_BASE_MODEL].display_name
                )
            )
        if not self.co_resident:
            out.append(NOTE_TAKE_TURNS)
        return out

    @property
    def writer_adapters_served(self) -> bool:
        """Whether the writer's model is the one writer adapters run on
        (``ADAPTER_BASE_MODEL``); another writer serves Base prompts only."""
        return writer_serves_adapters(self._models["writer"])

    def snapshot(self) -> Dict[str, Any]:
        def _row(mid: Optional[str]) -> Dict[str, Any]:
            c = self._clients[mid]
            return {
                "model_id": mid,
                "state": getattr(c, "state", None),
                "loaded_model_id": getattr(c, "model_id", None),
            }

        return {
            "writer": _row(self._models["writer"]),
            "general": _row(self._models["general"]),
            # Null while the Prompt Playground uses one of the roles' models.
            "playground": _row(self._playground) if self._playground else None,
            "shared": self.shared,
            "co_resident": self.co_resident,
            "writer_falls_back": self.writer_falls_back,
            "writer_missing": self.writer_missing,
            "writer_adapters": self.writer_adapters_served,
            "adapter_base_model": ADAPTER_BASE_MODEL,
            "notes": self.notes(),
        }

    # ---- residency -----------------------------------------------------

    async def _wait_for_background_turn(self, other: Any, client: Any) -> None:
        """A background spawn's wait: until ``other`` is idle for
        background work (``VlmClient.busy_for_background``: nothing in
        flight or waiting, no hold, idle for the background grace) or no
        longer resident -- no time cap, so background work never
        force-evicts the other role. If an interactive caller starts
        waiting for ``client`` meanwhile, the wait becomes the bounded
        interactive one from that moment."""
        busy = getattr(other, "busy_for_background", None)
        if busy is None:  # a duck-typed client: wait for in-flight work
            await other.wait_idle(self._idle_timeout_s, grace=self._swap_grace_s)
            return
        deadline: Optional[float] = None
        loop = asyncio.get_running_loop()
        while getattr(other, "state", None) in _RESIDENT_STATES and busy(
            self._background_grace_s
        ):
            if deadline is None and getattr(client, "interactive_waiters", 0) > 0:
                deadline = loop.time() + self._idle_timeout_s
            if deadline is not None and loop.time() >= deadline:
                logger.warning(
                    "VLM %s still busy after %.0fs; shutting it down to make "
                    "room for %s",
                    other.model_id,
                    self._idle_timeout_s,
                    client.preferred_model_id,
                )
                return
            await asyncio.sleep(_BACKGROUND_POLL_S)

    async def _wait_for_interactive_turn(self, other: Any, client: Any) -> None:
        """An interactive spawn's wait: bounded (``idle_timeout_s``) for
        ``other``'s requests to end, cut short as soon as all ``other`` is
        doing is background work (preempted: retried after the eviction)."""
        preemptible = getattr(other, "background_only", None)
        if preemptible is None:  # a duck-typed client
            idle = await other.wait_idle(self._idle_timeout_s, grace=self._swap_grace_s)
        else:
            idle = False
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self._idle_timeout_s
            while True:
                if preemptible():
                    logger.info(
                        "VLM %s is only doing background work; preempting it " "for %s",
                        other.model_id,
                        client.preferred_model_id,
                    )
                    return
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                slice_s = min(_BACKGROUND_POLL_S, remaining)
                if await other.wait_idle(slice_s, grace=self._swap_grace_s):
                    idle = True
                    break
        if not idle:
            logger.warning(
                "VLM %s still busy after %.0fs; shutting it down to make room "
                "for %s",
                other.model_id,
                self._idle_timeout_s,
                client.preferred_model_id,
            )

    async def _before_spawn(self, client: Any) -> None:
        """``before_spawn`` hook: our own models make room first, then
        ComfyUI's, if there is still too little."""
        await self._make_room(client)
        await self._reclaim_gpu(client)

    async def _reclaim_gpu(self, client: Any) -> None:
        """Best-effort: a spawn never fails for it."""
        mine = client.preferred_model_id
        if self.reclaim_gpu is None or mine not in REGISTRY:
            return
        free = await asyncio.to_thread(self._free_vram_gb)
        if free is None or free >= self._served_vram_gb(mine):
            return
        logger.info("%.1f GB of VRAM free for %s: asking ComfyUI to unload", free, mine)
        try:
            await self.reclaim_gpu()
        except Exception as exc:
            logger.warning("Could not free ComfyUI's VRAM: %s", type(exc).__name__)
            return
        free = await asyncio.to_thread(self._free_vram_gb)
        if free is not None and free < self._served_vram_gb(mine):
            logger.warning(
                "Only %.1f GB of VRAM free for %s: it may run very slowly",
                free,
                mine,
            )

    async def _make_room(self, client: Any) -> None:
        """When the models do not all fit together,
        shut other clients down until ``client``'s fits, before it spawns.

        An interactive spawn (prompt writing, chat, playground, storyboard)
        waits (bounded) for the other client's in-flight requests, then
        evicts it -- at once when all it is doing is background work, which
        is retried after an eviction. A background spawn (``background_vlm_
        work``: the tag drain, retag) never force-evicts: it waits, with no
        time cap, until the other client is idle for background work."""
        mine = client.preferred_model_id
        everyone = [c.preferred_model_id for c in self.distinct_clients()]
        if self._fit_together([mine, *everyone]):
            return
        background = is_background_vlm_work()
        async with self._residency_lock:
            # The playground's own model goes first, the writer's last.
            for other in reversed(self.distinct_clients()):
                if other is client:
                    continue
                if getattr(other, "state", None) not in _RESIDENT_STATES:
                    continue
                loaded = [
                    c.preferred_model_id
                    for c in self.distinct_clients()
                    if getattr(c, "state", None) in _RESIDENT_STATES
                ]
                if self._fit_together([mine, *loaded]):
                    return
                # An explicit shutdown (ComfyUI unload, /unload) landing
                # during the waits below wins: it is re-checked afterwards.
                stops_before = getattr(other, "_explicit_stops", None)
                # Never evict a load in progress: wait for it (bounded by
                # the load timeout); the swap grace then lets the requests
                # that waited for it run before it can go.
                if getattr(other, "state", None) in ("spawning", "loading"):
                    if not await other.wait_loaded(self._load_timeout_s):
                        logger.warning(
                            "VLM %s still loading after %.0fs; evicting it",
                            other.model_id,
                            self._load_timeout_s,
                        )
                if background:
                    await self._wait_for_background_turn(other, client)
                else:
                    await self._wait_for_interactive_turn(other, client)
                if getattr(other, "state", None) not in _RESIDENT_STATES:
                    # Stopped (or failed) meanwhile -- nothing to evict, and
                    # evict() must not mark it swapped_out behind an
                    # explicit unload's back.
                    continue
                if getattr(other, "_explicit_stops", None) != stops_before:
                    # Explicitly unloaded and started again while we waited:
                    # a deliberate load, leave it alone (co-resident for
                    # now) rather than undo it behind the caller's back.
                    logger.warning(
                        "VLM %s was explicitly reloaded while %s waited for "
                        "it; not evicting it",
                        other.model_id,
                        client.preferred_model_id,
                    )
                    continue
                logger.info(
                    "VLM roles take turns: unloading %s for %s",
                    other.model_id,
                    client.preferred_model_id,
                )
                # evict(): its next request brings the model back.
                await other.evict()

    # ---- changes -------------------------------------------------------

    def _rebuild(self) -> List[Any]:
        """Align the clients with the role models and the playground's own;
        retire and return the clients nothing uses any more (the caller
        shuts them down)."""
        needed = [self._models[r] for r in ROLES]
        if self._playground in needed:
            self._playground = None  # a role uses it now: one client
        if self._playground is not None:
            needed.append(self._playground)
        stale = [c for mid, c in self._clients.items() if mid not in needed]
        self._clients = {mid: c for mid, c in self._clients.items() if mid in needed}
        for mid in needed:
            if mid not in self._clients:
                c = self._factory()
                c.preferred_model_id = mid
                c.retired = False
                c.before_spawn = self._before_spawn
                self._clients[mid] = c
        for c in stale:
            c.retired = True
        self._apply_loras()
        return stale

    async def playground_client(self, model_id: Optional[str]) -> Any:
        """The client for the Prompt Playground's pick (None: the writer).

        A model a role uses is served by that role's client; any other gets
        its own, replacing the previous pick's, which is retired and shut
        down once its requests end (bounded by the idle timeout). Nothing is
        persisted and no role changes. Raises KeyError for an unknown id."""
        if model_id is not None and model_id not in REGISTRY:
            raise KeyError(model_id)
        async with self._playground_lock:
            stale: List[Any] = []
            async with self._lock:
                own = None if model_id in self._models.values() else model_id
                if own != self._playground:
                    self._playground = own
                    stale = self._rebuild()
                client = (
                    self.client("writer")
                    if model_id is None
                    else self._clients[model_id]
                )
            for c in stale:
                if getattr(c, "in_flight", 0):  # another tab's answer
                    await c.wait_idle(self._idle_timeout_s)
            await self._shutdown_stale(stale)
        return client

    # ---- writer adapters -----------------------------------------------

    def _writer_adapter_files(self) -> List[AdapterFile]:
        """The adapters the writer loads: servable, built on the writer's
        model, not being deleted; in registry id order."""
        writer = self._models["writer"]
        return [
            f
            for f in self._adapter_files
            if f.base_model == writer and f.adapter_id not in self._withdrawn
        ]

    def _apply_loras(self) -> None:
        """Give each client the context size and the adapter list its next
        spawn should load:
        the writer's adapters for the writer client (shared or not), none
        for a general-only client."""
        writer_paths = tuple(f.path for f in self._writer_adapter_files())
        writer_client = self._clients.get(self._models["writer"])
        for c in self._clients.values():
            c.lora_paths = writer_paths if c is writer_client else ()
            c.context_per_request = self._context

    def writer_adapters(self) -> List[AdapterSlot]:
        """The writer's adapters with their ``--lora`` positions."""
        return [
            AdapterSlot(f.adapter_id, position, f.path)
            for position, f in enumerate(self._writer_adapter_files())
        ]

    def adapter_path(self, adapter_id: int) -> Optional[Path]:
        """The GGUF of ``adapter_id`` when the writer serves it, else None
        (not servable, not on disk, another base model, being deleted)."""
        for slot in self.writer_adapters():
            if slot.adapter_id == adapter_id:
                return slot.path
        return None

    @property
    def restart_pending(self) -> bool:
        """True while a client waits to go idle for an adapter restart."""
        return self._restart_task is not None and not self._restart_task.done()

    def _needs_adapter_restart(self, client: Any) -> bool:
        stale = getattr(client, "loras_stale", False) or (
            getattr(client, "context_stale", False)
        )
        return bool(stale) and getattr(client, "state", None) in _RESIDENT_STATES

    def _idle_for_restart(self, client: Any) -> bool:
        """Nothing in flight or waiting, no hold (a T2I Random batch's
        prompting phase), not loading, and past the swap grace."""
        busy = getattr(client, "busy_for_background", None)
        if busy is None:
            return int(getattr(client, "in_flight", 0)) == 0
        return not busy(self._swap_grace_s)

    async def _restart_idle_stale(self) -> bool:
        """Restart every idle client whose server has a stale adapter list.
        True when some client still waits (busy)."""
        waiting = False
        for c in self.distinct_clients():
            if not self._needs_adapter_restart(c):
                continue
            if self._idle_for_restart(c):
                try:
                    await c.restart_for_loras()
                except Exception:
                    logger.exception("Restarting a VLM for its adapters raised")
            else:
                waiting = True
        return waiting

    async def _deferred_restart(self) -> None:
        while await self._restart_idle_stale():
            await asyncio.sleep(_ADAPTER_RESTART_POLL_S)

    async def refresh_adapters(self) -> None:
        """Re-read the adapter registry and apply it: an idle writer whose
        server has a different list is restarted now (it comes back with
        the new list on its next request), a busy one after its next idle
        moment (``restart_pending``), a stopped one at its next start."""
        if self._adapter_source is not None:
            try:
                files = list(await asyncio.to_thread(self._adapter_source))
            except Exception:
                logger.exception("Could not read the writer adapter registry")
                files = list(self._adapter_files)
            self._adapter_files = files
            # A withdrawn adapter the registry no longer lists was deleted:
            # nothing left to keep out.
            listed = {f.adapter_id for f in files}
            self._withdrawn &= listed
        await self._apply_and_restart()

    async def set_context(self, tokens: Optional[int]) -> None:
        """Serve every model with ``tokens`` of context per request (None:
        its own; less when the GPU cannot hold it). A running server changes
        like for an adapter: now when idle, else at its next idle moment."""
        self._context = tokens
        await self._apply_and_restart()

    async def _apply_and_restart(self) -> None:
        self._apply_loras()
        if await self._restart_idle_stale() and not self.restart_pending:
            self._restart_task = asyncio.create_task(
                self._deferred_restart(), name="vlm-adapter-restart"
            )

    async def withdraw_adapter(self, adapter_id: int) -> bool:
        """Stop serving ``adapter_id`` (it is being deleted): drop it from
        the writer's list and restart the writer without it when idle. True
        when no running server still has its file loaded (on Windows the
        file can only be removed then).

        False means the caller refuses the delete (409
        ``adapter_files_busy``): the id is put back at once, so the adapter
        stays served and no restart without it is left pending (a pending
        restart finds nothing stale and ends)."""
        aid = int(adapter_id)
        self._withdrawn.add(aid)
        await self.refresh_adapters()
        paths = {f.path for f in self._adapter_files if f.adapter_id == aid}
        free = not any(
            p in tuple(getattr(c, "loaded_lora_paths", ()))
            and getattr(c, "state", None) in _RESIDENT_STATES
            for c in self.distinct_clients()
            for p in paths
        )
        if not free:
            self._withdrawn.discard(aid)
            self._apply_loras()
        return free

    async def _shutdown_stale(self, stale: List[Any]) -> None:
        for c in stale:
            try:
                await c.shutdown()
            except Exception:
                logger.exception("Shutting down a replaced VLM client raised")

    def _check(self, role: Role, model_id: str) -> None:
        if role not in ROLES:
            raise ValueError(f"unknown role: {role}")
        if model_id not in REGISTRY:
            raise KeyError(model_id)
        if is_retired(model_id):
            raise ModelRetired(model_id)
        if role == "writer" and not writer_allowed(model_id):
            raise WriterModelNotAllowed(model_id)

    def _point(self, role: Role, model_id: str) -> List[Any]:
        if role == "writer":
            self._writer_cfg = model_id
        else:
            self._general_cfg = model_id
            self._models["general"] = model_id
        self._models["writer"] = self._effective_writer()
        return self._rebuild()

    async def set_model(self, role: Role, model_id: str) -> None:
        """Point ``role`` at ``model_id``, persist it, and rebuild the
        clients so equal ids share one. A client no role needs any more is
        retired and shut down. An unset writer follows the default rule.
        Raises KeyError for an unknown id and WriterModelNotAllowed for a
        model the writer may not use."""
        self._check(role, model_id)
        async with self._lock:
            if self._save is not None:
                await asyncio.to_thread(self._save, role, model_id)
            stale = self._point(role, model_id)
        await self._shutdown_stale(stale)

    async def activate(
        self,
        role: Role,
        model_id: str,
        swap: Callable[[Any], Awaitable[None]],
    ) -> None:
        """Point ``role`` at ``model_id`` and run ``swap(client)`` (load
        it); persist only when that succeeds, else roll the role back."""
        self._check(role, model_id)
        async with self._lock:
            before = (self._writer_cfg, self._general_cfg, dict(self._models))
            stale = self._point(role, model_id)
        await self._shutdown_stale(stale)
        try:
            await swap(self.client(role))
        except BaseException:
            async with self._lock:
                self._writer_cfg, self._general_cfg, models = before
                self._models = models
                stale = self._rebuild()
            await self._shutdown_stale(stale)
            raise
        if self._save is not None:
            await asyncio.to_thread(self._save, role, model_id)

    async def refresh(self) -> None:
        """Re-apply the unset-writer rule (e.g. after the writer default
        was downloaded) and a retired model's replacement (e.g. after Qwen4
        was downloaded) without a restart."""
        async with self._lock:
            general = self.resolve(self._general_cfg)
            before = (self._models["writer"], self._models["general"])
            self._models["general"] = general
            writer = self._effective_writer()
            if (writer, general) == before:
                return
            if general != before[1]:
                logger.info(
                    "General VLM %s is retired; using %s", self._general_cfg, general
                )
            self._models["writer"] = writer
            stale = self._rebuild()
        await self._shutdown_stale(stale)

    async def shutdown_all(self) -> None:
        """Shut each distinct client down once."""
        task = self._restart_task
        if task is not None and not task.done():
            task.cancel()
        for c in self.distinct_clients():
            try:
                await c.shutdown()
            except Exception:
                logger.exception("VLM client shutdown raised")
