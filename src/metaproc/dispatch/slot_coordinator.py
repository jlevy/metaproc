"""Per-item credential slot coordinator.

Bridges :mod:`metaproc.dispatch.credential_pool` (selection + health)
to the worker subprocess launch machinery in
:mod:`metaproc.commands.run_parallel` (per-item env + slot directory
lifecycle).

Each item calls :meth:`SlotCoordinator.acquire_slot` to:

1. Select an eligible credential via :func:`select_credential`
   (within-adapter strategy) or :func:`select_fallback`
   (cross-adapter under :class:`FallbackPolicy`).
2. Materialize the blob into a per-attempt slot directory under
   ``<RUNS_DIR>/<run_id>/.state/auth/<step>/<item>/a<attempt>/`` via the
   adapter's ``materialize_credential``.
3. Return the scope env (``CLAUDE_CONFIG_DIR`` / ``CODEX_HOME`` /
   ``GEMINI_CONFIG_DIR``) and scrub env the caller merges into the
   subprocess env.

On item exit the coordinator:

1. Flushes the refreshed credential and writes back to the pool if the
   fingerprint changed (``write_back_rotated``).
2. Marks the label ``ok`` / ``cooling`` / ``expired`` per the failure
   classifier.
3. ``rm -rf``s the slot dir.

Concurrency is owned by :class:`metaproc.runpool.pool.RunPool`; many
concurrent items can share the same label simultaneously. The
coordinator is stateless — no per-item bookkeeping beyond what the
returned :class:`SlotLease` carries.
"""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import logging
import os
import random
import re
import shutil
import stat
import tempfile
import time
import time as _time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from strif import atomic_output_file
from xflock import ForeignEntriesLeftoverError, LockTimeoutError, XfLock, acquire_xflock

from metaproc.adapters.base import (
    AuthCapableCliAdapter,
    AuthFailureClassification,
    NativeSessionLogCapable,
    NativeSessionLogSet,
)
from metaproc.adapters.registry import get_auth_capable
from metaproc.config.env_vars import MetaprocEnv
from metaproc.dispatch.credential_pool import (
    ActiveLeaseCounter,
    AtomicCounter,
    ConcurrentModificationError,
    FallbackPolicy,
    PoolBackend,
    SelectionStrategy,
    eligible_labels,
    mark_cooling,
    mark_expired,
    mark_ok,
    select_credential,
    select_fallback,
    write_back_rotated,
)
from metaproc.dispatch.credential_pool import Vehicle as _Vehicle
from metaproc.io import SECRET_FILE_MODE
from metaproc.paths import native_session_logs_destination

if TYPE_CHECKING:
    from collections.abc import Mapping

log = logging.getLogger(__name__)


# Env var set on every launched subprocess so the worker entrypoint's
# one-time bootstrap(home) becomes a no-op when the pool already
# materialized the credential. Read by the Claude + Codex adapter
# bootstrap paths; keeping this as an env var avoids worker imports
# of the coordinator. Sourced from the typed registry so a rename in
# env_vars.py automatically propagates here.
SLOT_ACTIVE_ENV_VAR = MetaprocEnv.METAPROC_AUTH_POOL_RUN.name


@dataclass(frozen=True)
class SlotLease:
    """Per-item credential materialization handle.

    ``scope_env`` and ``scrub_env`` are returned separately so the
    launcher can enforce the scrub contract (values equal to ``""``
    mean "unset this key") without losing track of which keys came
    from which source. The dispatch-side helper :func:`apply_slot_env`
    merges them correctly onto a parent env.

    ``bootstrap_fp`` is the fingerprint of the blob as handed to the
    slot, so :meth:`SlotCoordinator.teardown` can decide whether to
    write back without re-reading the pool.

    ``holder`` is a debug string of the form
    ``<run_id>:<step>:<item>:a<attempt>``. It does not gate concurrency
    — multiple items can share the same label simultaneously.

    ``run_id`` / ``step_id`` / ``item`` / ``attempt`` /
    ``session_log_path`` are the schema-v2 join keys (spec
    plan-2026-05-03). They duplicate the components of ``holder``
    in structured form so :class:`AuthOutcome` and the
    ``auth_lease_acquired`` event can carry them as primary-key fields
    without re-parsing the holder string. ``session_log_path`` is
    ``None`` only on legacy SlotLeases constructed before run_parallel
    threaded the path through (e.g. the in-tree probe path that doesn't
    drive a real session log).
    """

    adapter: str
    label: str
    slot_dir: Path
    holder: str
    scope_env: dict[str, str]
    scrub_env: dict[str, str]
    bootstrap_fp: str
    # V-B safe mode: when the lease was acquired against a Vehicle B
    # credential, this is the path to the per-label xflock mutex and its
    # token-bound lease handle that serialize refresh-window access for that
    # label across attempts on this host. teardown releases the lock via the
    # token-bound lease handle. None for V-A leases (no refresh writeback path).
    label_lock_path: Path | None = None
    label_lock_lease: XfLock | None = None
    # Schema-v2 join keys.
    run_id: str = ""
    step_id: str = ""
    item: str = ""
    attempt: int = 0
    session_log_path: Path | None = None


def build_holder_id(run_id: str, step: str, item: str, attempt: int) -> str:
    """Canonical holder string for a slot — debug/audit only."""
    return f"{run_id}:{step}:{item}:a{attempt}"


def slot_dir_for(runs_dir: Path, run_id: str, step: str, item: str, attempt: int) -> Path:
    """Canonical slot directory for a per-item attempt.

    ``<runs_dir>/<run_id>/.state/auth/<step>/<item>/a<attempt>/``. Lives
    under the run's ``.state/`` tree alongside other run-private state
    (``.state/orchestrator-lease.yaml``, ``.state/runpool-status.yaml``,
    ``.state/scale-state.yaml``) — operator's mental model is "anything
    private to this run is under ``.state/``", and ``**/.state/`` is the
    one path covered by the project's `.gitignore`.

    Each retry attempt gets a fresh directory so a failed attempt's
    slot is never mutated by the retry — needed so flush_refreshed_
    credential can cleanly compare the pre- and post-spawn blobs.

    Item names may contain characters (``/``, spaces) that are awkward
    in filesystem paths; we hash long or suspicious names to keep the
    filesystem safe while staying reproducible.
    """
    safe_item = _safe_path_segment(item)
    safe_step = _safe_path_segment(step)
    return runs_dir / run_id / ".state" / "auth" / safe_step / safe_item / f"a{attempt}"


def vehicle_b_lock_dir() -> Path:
    """Return the directory under which Vehicle B per-label locks live.

    Defaults to ``~/.metaproc/auth-pool/locks``. Overridable via
    ``METAPROC_AUTH_POOL_LOCK_DIR`` so cloud workers sharing a
    filestore mount can co-locate their lock state under it (without
    that override, two workers on the same host see each other's locks
    via $HOME but workers on different VMs do not).

    In V-B safe mode the per-label lock is what serializes refresh-window
    access on a single host. Cross-host coordination requires pointing
    this at a shared mount.
    """
    override = (
        MetaprocEnv.METAPROC_AUTH_POOL_LOCK_DIR.read_str(default="")
        if hasattr(MetaprocEnv, "METAPROC_AUTH_POOL_LOCK_DIR")
        else ""
    )
    if override:
        return Path(override)
    return Path.home() / ".metaproc" / "auth-pool" / "locks"


_WINDOWS_RESERVED_NAME_RE = re.compile(
    r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.IGNORECASE
)
# xflock XF-NAM-02 requires ASCII [A-Za-z0-9._][A-Za-z0-9._-]{0,127}(?<!\.).
# Combined with the 5-character ".lock" suffix, a safe non-dot label stem must
# start with an ASCII alphanumeric/underscore and be at most 123 characters.
_XFLOCK_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,122}$")


def vehicle_b_label_lock_path(adapter: str, label: str) -> Path:
    """Resolve the per-label lock path for a Vehicle B label.

    Stable across attempts so two parallel dispatches against the
    same label serialize through the same dir. Sanitized via the
    same path-segment rule slot dirs use, plus xflock's XF-NAM-02
    lock-name grammar (ASCII only, no leading ``-`` or ``.``, no
    trailing ``.``, no Windows reserved device stems, length <= 128
    with ``.lock``), so every valid operator label produces a valid
    xflock path.
    """
    safe_label = _safe_path_segment(label)
    if (
        _XFLOCK_SAFE_LABEL_RE.fullmatch(safe_label) is None
        or _WINDOWS_RESERVED_NAME_RE.match(safe_label)
        or safe_label.endswith(".")
    ):
        digest = hashlib.sha256(label.encode("utf-8")).hexdigest()[:12]
        prefix = "".join(
            c for c in label[:16] if c.isascii() and (c.isalnum() or c in "-_")
        ).lstrip("-")
        if not prefix or _WINDOWS_RESERVED_NAME_RE.match(prefix):
            prefix = "x"
        safe_label = f"{prefix}-{digest}"
    return vehicle_b_lock_dir() / _safe_path_segment(adapter) / f"{safe_label}.lock"


def _vehicle_b_lock_timeout_s() -> float:
    """Resolve the V-B per-label lock timeout (seconds).

    Generous default (300s) — V-B leases run a full subprocess inside
    the lock, so the wait at the head of the queue could easily be
    minutes during a fan-out. Operators tighten via
    ``METAPROC_AUTH_POOL_LOCK_TIMEOUT_S`` for diagnostic dispatches
    that should fail fast rather than queue.
    """
    if hasattr(MetaprocEnv, "METAPROC_AUTH_POOL_LOCK_TIMEOUT_S"):
        return float(MetaprocEnv.METAPROC_AUTH_POOL_LOCK_TIMEOUT_S.read_int(default=300))
    return 300.0


def _acquire_vehicle_b_label_lock(lock_path: Path) -> XfLock:
    """Acquire the Vehicle B per-label lock via ``xflock``.

    Polls until acquired or the timeout elapses. ``xflock`` is fail-closed
    by design so long LLM runs (10–22+ minutes) are never evicted by age while
    dead local holders are still reclaimed immediately via scoped
    owner-liveness checks.
    The release side is :func:`_release_vehicle_b_label_lock` (called
    from teardown). Acquisition and release are split across two coordinator
    calls (``acquire_slot`` and ``teardown``), so this path uses
    ``acquire_xflock`` rather than the context-manager wrapper.
    """
    timeout_s = _vehicle_b_lock_timeout_s()
    metaproc_home = Path.home() / ".metaproc"
    if lock_path.is_relative_to(metaproc_home):
        # Never let xflock create ~/.metaproc with default 0o755 permissions.
        metaproc_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            metaproc_home.chmod(0o700)
        lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    else:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        return acquire_xflock(lock_path, timeout=timeout_s, make_parents=False)
    except LockTimeoutError as exc:
        msg = f"V-B safe-mode: {exc}"
        if exc.holder_state in ("running", "contended"):
            # xflock found the holder running on this machine, or the lock changing hands.
            msg += (
                ". The lock is busy, so the adapter and label combination is "
                "fan-out-saturated: wait, or dispatch with a different label."
            )
        elif exc.holder_state == "unknown":
            # xflock could not judge the holder. On a shared METAPROC_AUTH_POOL_LOCK_DIR,
            # a live dispatch on another host looks like this. A holder proved dead, or a
            # lock without a valid record, gets no hint: xflock's message says what to do.
            msg += (
                ". If the holder named above is a live dispatch, for example on another "
                "host that shares METAPROC_AUTH_POOL_LOCK_DIR, the adapter and label "
                "combination is fan-out-saturated: wait, or dispatch with a different label."
            )
        raise LockTimeoutError(
            msg,
            lock_path=exc.lock_path,
            holder_token=exc.holder_token,
            holder_state=exc.holder_state,
        ) from exc


def _release_vehicle_b_label_lock(lock_lease: XfLock) -> None:
    """Release the V-B per-label lock via its token-bound lease handle.

    Runs from teardown and from the acquire error path, so it never raises: a
    duplicate release on an already-released handle is a quiet no-op
    (preserving :meth:`SlotCoordinator.teardown`'s idempotency), a forked
    child's ``RuntimeError`` or release ``OSError`` is logged, foreign
    leftovers after retirement are logged clearly, and a lock found released
    or reclaimed by another process is logged because two attempts may then
    have shared the refresh window.
    """
    if lock_lease.released:
        return
    try:
        released = lock_lease.release()
    except ForeignEntriesLeftoverError as exc:
        log.warning(
            "V-B safe-mode: released per-label lock %s (token %s), but foreign entries "
            "remain (%s); remove them before the next acquisition",
            lock_lease.lock_path,
            lock_lease.token,
            ", ".join(exc.entries),
        )
        return
    except OSError:
        log.warning(
            "V-B safe-mode: failed to release per-label lock %s (token %s)",
            lock_lease.lock_path,
            lock_lease.token,
            exc_info=True,
        )
        return
    except RuntimeError:
        log.warning(
            "V-B safe-mode: refusing to release per-label lock %s (token %s) from another process",
            lock_lease.lock_path,
            lock_lease.token,
            exc_info=True,
        )
        return
    if not released and not lock_lease.released:
        log.warning(
            "V-B safe-mode: per-label lock %s (token %s) was no longer held at release; "
            "another process released or reclaimed it",
            lock_lease.lock_path,
            lock_lease.token,
        )


def _safe_path_segment(segment: str) -> str:
    """Return a filesystem-safe segment for *segment*.

    Short, plain-alnum-and-dashes segments pass through. Anything
    else is replaced with a deterministic ``<prefix>-<sha12>`` form
    so the slot dir stays reconstructable from logs.
    """
    if (
        0 < len(segment) <= 64
        and all(c.isalnum() or c in "-_." for c in segment)
        and not segment.startswith(".")
    ):
        return segment
    digest = hashlib.sha256(segment.encode("utf-8")).hexdigest()[:12]
    # Keep a human-readable prefix (first 16 safe chars) so logs
    # are still greppable.
    prefix = "".join(c for c in segment[:16] if c.isalnum() or c in "-_") or "x"
    return f"{prefix}-{digest}"


class SlotCoordinator:
    """Acquires + materializes + tears down credential slots.

    Stateless: instances are cheap, no per-item state carried across
    calls. Tests instantiate a fresh coordinator per fixture.
    """

    def __init__(
        self,
        backend: PoolBackend,
        *,
        adapter_registry: Mapping[str, object] | None = None,
        active_counter: ActiveLeaseCounter | None = None,
        rr_counter: AtomicCounter | None = None,
    ) -> None:
        self._backend = backend
        self._registry = adapter_registry
        # Counters for ROUND_ROBIN / LEAST_ACTIVE policies. Each
        # SlotCoordinator owns one instance of each — they are scoped
        # to the dispatch (per (adapter, run)) at construction time.
        # Auto-instantiated when omitted so PRIORITY_ORDER callers
        # don't need to pass anything.
        self._active_counter = active_counter or ActiveLeaseCounter()
        self._rr_counter = rr_counter or AtomicCounter()

    @property
    def active_counter(self) -> ActiveLeaseCounter:
        """Expose the active-lease counter for observability snapshots."""
        return self._active_counter

    @property
    def backend(self) -> PoolBackend:
        """Expose the configured backend for read-only coordination queries."""
        return self._backend

    # ── Slot acquisition ────────────────────────────────────────

    def acquire_slot(
        self,
        adapter: str,
        *,
        runs_dir: Path,
        run_id: str,
        step: str,
        item: str,
        attempt: int,
        strategy: SelectionStrategy = SelectionStrategy(),
        exclude: tuple[tuple[str, str], ...] = (),
        fallback_policy: FallbackPolicy = FallbackPolicy.NONE,
        session_log_path: Path | None = None,
    ) -> SlotLease | None:
        """Select an eligible credential and materialize a slot.

        ``strategy`` selects within the requested adapter. When that
        exhausts and ``fallback_policy`` is non-NONE, the coordinator
        walks to compatible adapters via :func:`select_fallback`.

        ``exclude`` is the set of (adapter, label) pairs the caller
        wants skipped — typically labels that already failed on this
        item's earlier attempts.

        Returns ``None`` when nothing is eligible; the caller decides
        whether to fail or reschedule the item.
        """
        holder = build_holder_id(run_id=run_id, step=step, item=item, attempt=attempt)
        attempted: set[tuple[str, str]] = set(exclude)

        while True:
            selection = select_credential(
                self._backend,
                adapter,
                strategy=strategy,
                exclude_labels=attempted,
                active_counter=self._active_counter,
                rr_counter=self._rr_counter,
            )
            if selection is None and fallback_policy != FallbackPolicy.NONE:
                selection = select_fallback(
                    self._backend,
                    adapter,
                    exclude_labels=attempted,
                    policy=fallback_policy,
                    adapter_registry=self._registry or {},
                )
            if selection is None:
                return None

            adapter_impl = self._resolve_adapter(selection.adapter)
            if adapter_impl is None:
                # Selection landed on an adapter that isn't registered
                # or isn't auth-capable. Skip and walk forward.
                log.warning(
                    "slot_coordinator: adapter %r not auth-capable; skipping",
                    selection.adapter,
                )
                attempted.add((selection.adapter, selection.label))
                continue

            slot_dir = slot_dir_for(
                runs_dir=runs_dir,
                run_id=run_id,
                step=step,
                item=item,
                attempt=attempt,
            )
            # V-B safe mode: for Vehicle B leases, acquire a per-label
            # xflock BEFORE materializing so two parallel attempts on
            # the same V-B label serialize through one access-token-
            # refresh window. V-A leases have no refresh writeback path,
            # so no lock.
            label_lock_path: Path | None = None
            label_lock_lease: XfLock | None = None
            if selection.vehicle is _Vehicle.LOGIN_CREDENTIALS:
                label_lock_path = vehicle_b_label_lock_path(selection.adapter, selection.label)
                label_lock_lease = _acquire_vehicle_b_label_lock(label_lock_path)
            counter_acquired = False
            try:
                # Vehicle-aware materialization: pass the selection's
                # vehicle and blob through to the adapter so Vehicle A
                # entries get env-var-only injection (no .credentials.json
                # written) and Vehicle B entries get the legacy slot-file
                # path.
                adapter_impl.materialize_credential(
                    slot_dir, selection.blob, vehicle=selection.vehicle
                )

                # Acquisition-time counter +1. Pair with -1 in
                # :meth:`teardown` so success and failure release
                # symmetrically. ROUND_ROBIN doesn't read this counter, but
                # we increment unconditionally so the snapshot embedded in
                # ``auth_lease_acquired`` events accurately reflects all
                # in-flight leases regardless of policy.
                self._active_counter.acquire(selection.adapter, selection.label)
                counter_acquired = True
                return SlotLease(
                    adapter=selection.adapter,
                    label=selection.label,
                    slot_dir=slot_dir,
                    holder=holder,
                    scope_env=adapter_impl.credential_scope_env(
                        slot_dir, vehicle=selection.vehicle, blob=selection.blob
                    ),
                    scrub_env=adapter_impl.credential_scrub_env(vehicle=selection.vehicle),
                    bootstrap_fp=selection.fingerprint,
                    label_lock_path=label_lock_path,
                    label_lock_lease=label_lock_lease,
                    run_id=run_id,
                    step_id=step,
                    item=item,
                    attempt=attempt,
                    session_log_path=session_log_path,
                )
            except BaseException:
                # If bootstrap raises or is interrupted, unwind the counter and
                # release the V-B lock so the label isn't stuck blocked.
                if counter_acquired:
                    self._active_counter.release(selection.adapter, selection.label)
                if label_lock_lease is not None:
                    _release_vehicle_b_label_lock(label_lock_lease)
                raise

    # ── Slot teardown ───────────────────────────────────────────

    def teardown(
        self,
        lease: SlotLease,
        *,
        failure: AuthFailureClassification | None = None,
    ) -> str | None:
        """Write back refreshed creds, transition state, clean up.

        Failure-class behavior:
          * ``None`` / ``ok`` — flush the on-disk blob, write back if
            its fingerprint rotated; otherwise just bump ``last_ok_ts``.
          * ``cooling`` — :func:`mark_cooling` records the reset ts so
            selection skips this label until then. Concurrent items
            already in flight on this label finish their work.
          * ``expired`` — :func:`mark_expired` requires operator action.
          * ``unknown`` — defer to the generic retry classifier; pool
            state unchanged.

        ``rm -rf``s the slot dir on the way out so failed attempts get
        a fresh ``a<attempt+1>/`` on retry. The caller is responsible
        for calling :meth:`preserve_diagnostics` and
        :meth:`preserve_native_session_logs` first if it wants the
        slot's diagnostic files (``claude-code-debug.log``, …) and the
        CLI's own session records preserved in the run's isolated native-log
        namespace. Teardown itself never copies anything out. Idempotent.

        Returns the flushed blob (or ``None``) so the caller can stamp
        post-run fingerprints into the ``auth_outcome`` event.
        """
        flushed_blob: str | None = None
        try:
            adapter_impl = self._resolve_adapter(lease.adapter)
            try:
                if failure is None or failure.status == "ok":
                    if adapter_impl is not None:
                        flushed_blob = adapter_impl.flush_refreshed_credential(lease.slot_dir)
                        if flushed_blob is not None:
                            write_back_rotated(
                                self._backend,
                                lease.adapter,
                                lease.label,
                                new_blob=flushed_blob,
                            )
                        else:
                            mark_ok(self._backend, lease.adapter, lease.label)
                elif failure.status == "cooling":
                    mark_cooling(
                        self._backend,
                        lease.adapter,
                        lease.label,
                        cooling_until_ts=failure.cooling_until_ts,
                        reason=failure.reason,
                    )
                elif failure.status == "expired":
                    mark_expired(
                        self._backend,
                        lease.adapter,
                        lease.label,
                        reason=failure.reason,
                    )
            except ConcurrentModificationError:
                log.warning(
                    "slot_coordinator: pool state changed during teardown for %s/%s",
                    lease.adapter,
                    lease.label,
                )
        finally:
            try:
                if lease.slot_dir.exists():
                    shutil.rmtree(lease.slot_dir)
            except OSError:
                log.warning(
                    "slot_coordinator: failed to rm -rf %s",
                    lease.slot_dir,
                    exc_info=True,
                )
            if lease.label_lock_lease is not None:
                _release_vehicle_b_label_lock(lease.label_lock_lease)
            self._active_counter.release(lease.adapter, lease.label)
        return flushed_blob

    def preserve_diagnostics(self, lease: SlotLease, target_log_path: Path) -> None:
        """Copy adapter-declared diagnostic files out before teardown.

        The set of files preserved is whatever the lease's adapter
        returns from :meth:`AuthCapableCliAdapter.diagnostic_filenames`
        (e.g. ``("claude-code-debug.log",)`` for Claude Code; ``()``
        for codex / gemini until they grow equivalents). Anything not
        in that set is treated as cred-bearing and stays inside
        ``slot_dir`` to be wiped by ``teardown``.

        Files land alongside the step's session log: given
        ``target_log_path = .../<step>_<item>_<ts>.jsonl``, each
        diagnostic file ``<name>`` becomes
        ``.../<step>_<item>_<ts>.<name>`` so the operator-facing
        ``.logs/`` tree shows session log + every adapter's diagnostic
        side-by-side in lexical order.

        Best-effort: any exception is logged and swallowed —
        diagnostic preservation must never block credential cleanup
        or fail a run. Idempotent: missing source files are a no-op.
        """
        if not lease.slot_dir.exists():
            return
        adapter_impl = self._resolve_adapter(lease.adapter)
        if adapter_impl is None:
            return
        filenames = tuple(adapter_impl.diagnostic_filenames())
        if not filenames:
            return
        target_dir = target_log_path.parent
        for name in filenames:
            src = lease.slot_dir / name
            if not src.exists():
                continue
            target = target_dir / f"{target_log_path.stem}.{name}"
            try:
                with atomic_output_file(target, make_parents=True) as staged:
                    # Keep partial copies private until copy2 applies source metadata.
                    staged.touch(mode=SECRET_FILE_MODE, exist_ok=False)
                    staged.chmod(SECRET_FILE_MODE)
                    shutil.copy2(src, staged)
            except OSError:
                log.warning(
                    "slot_coordinator: failed to copy %s -> %s",
                    src,
                    target,
                    exc_info=True,
                )

    def preserve_native_session_logs(self, lease: SlotLease, target_log_path: Path) -> None:
        """Copy the agent CLI's own session records out of the slot before teardown.

        The slot is the CLI's config home, so the CLI writes its native session record
        there (Codex rollouts, Claude transcripts). Those records carry per-response
        usage, model, and timestamps that the captured stdout stream lacks, and
        ``teardown`` would otherwise delete them with the credentials.

        For each :class:`NativeSessionLogSet` the lease's adapter declares, regular
        files matching the set's patterns below its root are copied, keeping their
        relative layout, to the corresponding
        ``.logs/native/<step>[/<item>]/<stem>.<set name>/`` directory. The tree is staged
        privately and published with one rename, so readers see either no directory or
        the complete copy. Symlinks are neither followed nor copied, so an entry cannot
        pull a credential file into ``.logs/``.

        Best-effort, like :meth:`preserve_diagnostics`: failures are logged and never
        block credential cleanup or fail a run. If any planned file changes or cannot
        be copied, the whole set is discarded rather than publishing a partial record.
        """
        if not lease.slot_dir.exists():
            return
        adapter_impl = self._resolve_adapter(lease.adapter)
        if adapter_impl is None or not isinstance(adapter_impl, NativeSessionLogCapable):
            return
        for log_set in adapter_impl.native_session_log_sets():
            try:
                _publish_native_session_log_set(lease.slot_dir, log_set, target_log_path)
            except OSError, ValueError:
                log.warning(
                    "slot_coordinator: failed to preserve native session log set %r from %s",
                    log_set.name,
                    lease.slot_dir,
                    exc_info=True,
                )

    # ── Internal helpers ────────────────────────────────────────

    def _resolve_adapter(self, adapter_name: str) -> AuthCapableCliAdapter | None:
        """Resolve *adapter_name* via the injected registry or the global."""
        if self._registry is not None:
            cand = self._registry.get(adapter_name)
            if isinstance(cand, AuthCapableCliAdapter):
                return cand
            if cand is not None:
                return None
        return get_auth_capable(adapter_name)

    # ── In-dispatch wait mode ────────────────────────────────────

    def wait_for_pool_recovery(
        self,
        adapter: str,
        *,
        max_wait_s: int = 6 * 60 * 60,
        poll_interval_s: int = 300,
        sleeper: Any | None = None,
        clock: Any | None = None,
    ) -> bool:
        """Block until any label on *adapter* becomes eligible.

        Sleeps to ``min(cooling_until_ts_earliest, now + poll_interval_s)``
        plus a small jitter, then re-probes the pool. Returns ``True``
        as soon as at least one label is eligible. Returns ``False``
        when *max_wait_s* elapses without recovery (caller raises a
        RetryLaterError / fails fast).

        ``sleeper`` and ``clock`` are injection seams for tests so
        we don't actually sleep. Production passes ``time.sleep`` /
        ``time.time``.
        """
        sleep_fn = sleeper if sleeper is not None else time.sleep
        clock_fn = clock if clock is not None else time.time

        deadline = clock_fn() + max_wait_s
        while clock_fn() < deadline:
            entries = self._backend.list_entries(adapter=adapter)
            now_int = int(clock_fn())
            if eligible_labels(entries, now=now_int):
                return True
            # Earliest cooling_until across cooling labels.
            earliest = None
            for e in entries:
                ts = e.state.cooling_until_ts
                if ts is not None and (earliest is None or ts < earliest):
                    earliest = ts
            sleep_target = poll_interval_s
            if earliest is not None:
                to_earliest = max(0, earliest - now_int)
                sleep_target = min(sleep_target, to_earliest)
            # Jitter 30-120s per spec so a fleet of wait-mode
            # dispatches doesn't thundering-herd the same reset.
            jitter = random.uniform(30, 120)
            sleep_fn(sleep_target + jitter)
        return False


def _directory_open_flags() -> int:
    """Return flags required for handle-relative, no-follow directory traversal."""
    no_follow = getattr(os, "O_NOFOLLOW", None)
    directory = getattr(os, "O_DIRECTORY", None)
    if (
        no_follow is None
        or directory is None
        or os.open not in os.supports_dir_fd
        or os.stat not in os.supports_dir_fd
        or os.listdir not in os.supports_fd
    ):
        raise OSError("secure native session log traversal is unavailable on this platform")
    return os.O_RDONLY | no_follow | directory | getattr(os, "O_CLOEXEC", 0)


def _same_file(left: os.stat_result, right: os.stat_result) -> bool:
    return left.st_dev == right.st_dev and left.st_ino == right.st_ino


def _open_checked_directory(parent_fd: int, name: str, expected: os.stat_result) -> int:
    """Open one directory without following links and verify it was not replaced."""
    child_fd = os.open(name, _directory_open_flags(), dir_fd=parent_fd)
    try:
        actual = os.fstat(child_fd)
        if not stat.S_ISDIR(actual.st_mode) or not _same_file(expected, actual):
            raise OSError(f"native session log directory changed while opening: {name}")
    except BaseException:
        os.close(child_fd)
        raise
    return child_fd


def _open_native_session_log_root(slot_dir: Path, log_set: NativeSessionLogSet) -> int | None:
    """Open the declared root through no-follow directory handles.

    Returning an open descriptor pins the slot tree that was validated. Later path
    replacement cannot redirect traversal into credential files or outside the slot.
    """
    relative = PurePosixPath(log_set.root)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        msg = f"native session log root must be a slot-relative path: {log_set.root!r}"
        raise ValueError(msg)
    try:
        current_fd = os.open(slot_dir, _directory_open_flags())
    except FileNotFoundError:
        return None
    try:
        for part in relative.parts:
            try:
                expected = os.stat(part, dir_fd=current_fd, follow_symlinks=False)
            except FileNotFoundError:
                os.close(current_fd)
                return None
            if not stat.S_ISDIR(expected.st_mode):
                os.close(current_fd)
                log.warning(
                    "slot_coordinator: native session log root %s is not a real directory; skipping",
                    slot_dir / relative,
                )
                return None
            next_fd = _open_checked_directory(current_fd, part, expected)
            os.close(current_fd)
            current_fd = next_fd
    except BaseException:
        os.close(current_fd)
        raise
    return current_fd


def _plan_native_session_log_files(root_fd: int, log_set: NativeSessionLogSet) -> list[Path]:
    """Plan matching regular files using only no-follow, handle-relative traversal."""
    planned: list[Path] = []

    def _walk(directory_fd: int, relative_dir: Path) -> None:
        for name in sorted(os.listdir(directory_fd)):
            entry = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            relative = relative_dir / name
            if stat.S_ISDIR(entry.st_mode):
                child_fd = _open_checked_directory(directory_fd, name, entry)
                try:
                    _walk(child_fd, relative)
                finally:
                    os.close(child_fd)
                continue
            if stat.S_ISREG(entry.st_mode) and any(
                fnmatch.fnmatchcase(name, pattern) for pattern in log_set.filename_patterns
            ):
                planned.append(relative)

    _walk(root_fd, Path())
    return planned


def _open_planned_native_session_log(root_fd: int, relative: Path) -> int:
    """Open a planned regular file and abort if any path component changed."""
    current_fd = os.dup(root_fd)
    try:
        for part in relative.parts[:-1]:
            expected = os.stat(part, dir_fd=current_fd, follow_symlinks=False)
            if not stat.S_ISDIR(expected.st_mode):
                raise OSError(f"native session log parent changed before copy: {relative}")
            next_fd = _open_checked_directory(current_fd, part, expected)
            os.close(current_fd)
            current_fd = next_fd

        name = relative.parts[-1]
        expected = os.stat(name, dir_fd=current_fd, follow_symlinks=False)
        if not stat.S_ISREG(expected.st_mode):
            raise OSError(f"native session log changed before copy: {relative}")
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        file_fd = os.open(name, flags, dir_fd=current_fd)
        try:
            actual = os.fstat(file_fd)
            if not stat.S_ISREG(actual.st_mode) or not _same_file(expected, actual):
                raise OSError(f"native session log changed while opening: {relative}")
        except BaseException:
            os.close(file_fd)
            raise
        return file_fd
    finally:
        os.close(current_fd)


def _copy_native_session_log_files(root_fd: int, planned: list[Path], staging: Path) -> None:
    """Copy the complete planned set from pinned source handles into *staging*."""
    for relative in planned:
        staged = staging / relative
        staged.parent.mkdir(parents=True, exist_ok=True)
        source_fd = _open_planned_native_session_log(root_fd, relative)
        with os.fdopen(source_fd, "rb") as source, staged.open("xb") as target:
            before = os.fstat(source.fileno())
            shutil.copyfileobj(source, target)
            after = os.fstat(source.fileno())
            if before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns:
                raise OSError(f"native session log changed while copying: {relative}")
        staged.chmod(0o600)


def _publish_native_session_log_set(
    slot_dir: Path, log_set: NativeSessionLogSet, target_log_path: Path
) -> None:
    """Stage one complete set in ``.logs/native`` and publish it with one rename."""
    opened_root = _open_native_session_log_root(slot_dir, log_set)
    if opened_root is None:
        return
    root_fd = opened_root
    try:
        planned = _plan_native_session_log_files(root_fd, log_set)
        if not planned:
            return
        destination = native_session_logs_destination(target_log_path, log_set.name)
        target_dir = destination.parent
        try:
            destination.lstat()
        except FileNotFoundError:
            pass
        else:
            log.warning(
                "slot_coordinator: native session log destination %s already exists; not replacing",
                destination,
            )
            return
        target_dir.mkdir(parents=True, exist_ok=True)
        # mkdtemp creates the staging directory mode 0700: transcripts carry prompt and
        # tool content, so the copy is no more readable than the slot it came from.
        staging = Path(
            tempfile.mkdtemp(prefix=f".{destination.name}.", suffix=".partial", dir=target_dir)
        )
        try:
            _copy_native_session_log_files(root_fd, planned, staging)
            # POSIX rename refuses a populated destination, while the lstat above also
            # preserves an already-visible empty destination. A concurrent process can
            # still create an empty directory between those operations; POSIX permits
            # replacing that empty directory, but never a destination containing data.
            os.rename(staging, destination)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
    finally:
        os.close(root_fd)


def apply_slot_env(
    parent_env: dict[str, str],
    *,
    scope_env: dict[str, str],
    scrub_env: dict[str, str],
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Merge a parent env + slot scope/scrub + caller's extras.

    Values equal to ``""`` in *scrub_env* are interpreted as "unset
    this key" — they drop out of the returned dict. All other values
    land in the result; *scope_env* and *extra* win over *parent_env*.
    The ``METAPROC_AUTH_POOL_RUN=1`` signal is always set so the
    worker entrypoint's legacy bootstrap(home) becomes a no-op.
    """
    merged: dict[str, str] = dict(parent_env)
    for k, v in scrub_env.items():
        if v == "":
            merged.pop(k, None)
        else:
            merged[k] = v
    merged.update(scope_env)
    if extra:
        merged.update(extra)
    merged[SLOT_ACTIVE_ENV_VAR] = "1"
    return merged


@dataclass
class StartupFailureCircuit:
    """Pool-level circuit breaker for the startup-crash pattern.

    Trips when N consecutive workers exit code 1 in under
    ``short_exit_s`` without any successful completion interleaved.
    The signature is distinctive: real LLM work runs 10-22 min, but a
    rate-limit-rejected CLI exits in 15-45s with exit 1. Ordinary
    transient failures don't trip the breaker because they interleave
    with successes.

    The breaker is advisory: ``should_trip()`` just reports; the
    RunPool decides whether to swap the pool-default label, call
    mark_cooling, and re-stage new spawns. Keeping the decision out
    of the circuit itself means the caller stays in control of the
    lease-swap semantics.
    """

    window_s: int = 120
    threshold: int = 3
    short_exit_s: int = 60
    # Internal state — list of (timestamp, exit_code, duration_s).
    _recent: list[tuple[float, int, float]] = field(default_factory=list)

    def record_exit(self, duration_s: float, exit_code: int, *, now: float | None = None) -> None:
        """Record a worker exit. Ages out entries beyond ``window_s``."""

        t = now if now is not None else _time.time()
        self._recent.append((t, exit_code, duration_s))
        # Keep the list bounded to the window so memory stays flat
        # under long-running dispatches.
        cutoff = t - self.window_s
        self._recent = [r for r in self._recent if r[0] >= cutoff]

    def should_trip(self, *, now: float | None = None) -> bool:
        """Return True iff the last ``threshold`` exits were short failures
        with no successful completion interleaved.
        """

        t = now if now is not None else _time.time()
        cutoff = t - self.window_s
        relevant = [r for r in self._recent if r[0] >= cutoff]
        if len(relevant) < self.threshold:
            return False
        tail = relevant[-self.threshold :]
        return all(
            exit_code == 1 and duration_s < self.short_exit_s
            for (_ts, exit_code, duration_s) in tail
        )

    def reset(self) -> None:
        """Clear state; called after a successful swap so the new label
        starts with a clean slate."""
        self._recent = []


__all__ = [
    "SLOT_ACTIVE_ENV_VAR",
    "SlotCoordinator",
    "SlotLease",
    "StartupFailureCircuit",
    "apply_slot_env",
    "build_holder_id",
    "slot_dir_for",
]
