"""Compose engine-side loaders into a :class:`PlanBundle` for the projector.

Lives outside ``metaproc.viz`` (which must not depend on the engine) and
outside ``metaproc.engine`` (which must not depend on viz). This module sits
above both and composes them: read a ``.process.md`` file from disk, build the
resolved :class:`Plan`, extract the markdown body, and recurse into composites.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from metaproc.commands.helpers import load_process_spec, resolve_process_path
from metaproc.engine.build_plan import build_plan
from metaproc.engine.placeholders import resolve_templates
from metaproc.engine.process_scope import (
    expand_process_vars,
    is_dep_ref,
    parse_dep_ref,
    resolve_process_dep_path,
)
from metaproc.engine.run_status import scan_step_progress
from metaproc.engine.validation import validate_mapped_composite_reuse_policies
from metaproc.io import fmf_read, read_yaml_file
from metaproc.models.authored import ProcessSpec
from metaproc.models.execution_profile import ExecutionProfile
from metaproc.models.node_ids import child_subgraph_key, step_node_id
from metaproc.models.plan import Plan
from metaproc.models.viz import NodeProgress, ProgressSnapshot
from metaproc.paths import run_config_file
from metaproc.viz.project import PlanBundle


@dataclass(frozen=True, slots=True)
class PlanBundleLaunch:
    """Launch profile settings for recursive resource snapshot planning."""

    adapter_override: str | None = None
    profile_files: tuple[Path, ...] = ()
    recorded_profiles: Mapping[str, ExecutionProfile] | None = None
    profile_model_overrides: Mapping[str, str] | None = None
    namespace_default_models: Mapping[str, str] | None = None
    artifact_namespace: str | None = None


def load_plan_bundle(
    process_path: Path,
    params: dict[str, str] | None = None,
    *,
    validate_spec: bool = True,
    resolved_root: tuple[ProcessSpec, Plan] | None = None,
    launch: PlanBundleLaunch | None = None,
) -> PlanBundle:
    """Load ``process_path`` recursively and return a :class:`PlanBundle`.

    Expands declared process inputs, resolves the plan, reads the body
    markdown, and recurses into every composite step whose resolved
    ``uses_path`` points at another ``.process.md`` file.

    When *validate_spec* is False, spec-level validation (fan-out contracts,
    framework template names, scope collisions, agent write boundaries) is
    skipped so viewers can render structurally-valid-but-semantically-invalid
    specs. See :func:`metaproc.engine.build_plan.build_plan`.

    Pass *resolved_root* when the caller has already planned the root with
    launch settings. The bundle uses that plan's composite paths. Pass *launch*
    to resolve children with the same profile sources and inherited override as execution.
    """
    resolved_path = resolve_process_path(process_path)
    return _load_bundle(
        resolved_path,
        dict(params or {}),
        validate_spec=validate_spec,
        resolved_root=resolved_root,
        launch=launch,
    )


def _resolve_child_params(
    parent_vars: Mapping[str, str], with_mappings: Mapping[str, str] | None
) -> dict[str, str]:
    """Mirror runtime composite child variable inheritance and ``with:`` expansion."""
    child_vars = dict(parent_vars)
    if with_mappings:
        for key, template in with_mappings.items():
            child_vars[key] = resolve_templates(template, parent_vars)
    return child_vars


def validate_static_composite_specs(
    process_path: Path,
    params: Mapping[str, str] | None = None,
    *,
    _active_paths: tuple[Path, ...] = (),
    _enclosing_boundary: tuple[Literal["mapped", "repeated"], str, str] | None = None,
    _root_step_id: str | None = None,
) -> None:
    """Validate static composite child specs without resolving execution profiles.

    Checks readability, composite cycles, authored schema validity, and
    mapped/repeated-composite ``reuse_policy: never`` restrictions. Used by
    ``run-process --cloud`` so remote execution-profile and namespace planning
    stay on the orchestrator host.
    """
    resolved_path = resolve_process_path(process_path)
    canonical_path = resolved_path.resolve()
    if canonical_path in _active_paths:
        chain = " -> ".join(path.name for path in (*_active_paths, canonical_path))
        raise ValueError(f"composite process cycle detected: {chain}")
    active_paths = (*_active_paths, canonical_path)
    spec = load_process_spec(resolved_path)
    if _enclosing_boundary is not None:
        reuse_errors = validate_mapped_composite_reuse_policies(
            spec,
            enclosing_kind=_enclosing_boundary[0],
            enclosing_composite=_enclosing_boundary[1],
            root_step_id=_enclosing_boundary[2],
        )
        if reuse_errors:
            raise ValueError("invalid reuse policies:\n  " + "\n  ".join(reuse_errors))
    expanded = expand_process_vars(spec, dict(params or {}), process_dir=resolved_path.parent)
    for step in spec.steps:
        if step.mode != "composite" or not step.uses or not is_dep_ref(step.uses):
            continue
        dep_name = parse_dep_ref(step.uses, context=f"step '{step.id}' uses")
        dep = spec.deps.get(dep_name)
        if dep is None or dep.produced_by is not None:
            continue
        child_path = _resolve_child_path(
            resolved_path,
            resolve_process_dep_path(dep.path, expanded, resolved_path.parent),
        )
        if not child_path.exists():
            continue
        child_root_step_id = _root_step_id or step.id
        child_boundary = _enclosing_boundary
        if child_boundary is None:
            if step.for_each is not None:
                child_boundary = ("mapped", step.id, child_root_step_id)
            elif step.repeat is not None:
                child_boundary = ("repeated", step.id, child_root_step_id)
        validate_static_composite_specs(
            child_path,
            _resolve_child_params(expanded, step.with_),
            _active_paths=active_paths,
            _enclosing_boundary=child_boundary,
            _root_step_id=child_root_step_id,
        )


def load_plan_bundle_from_run(run_dir: Path) -> PlanBundle | None:
    """Best-effort recursive bundle reload from an immutable run config."""
    config_path = run_config_file(run_dir)
    if not config_path.exists():
        return None
    try:
        raw = read_yaml_file(config_path)
        if not isinstance(raw, Mapping):
            return None
        process_spec = raw.get("process_spec")
        if not isinstance(process_spec, str) or not process_spec:
            return None
        variables_raw = raw.get("variables")
        variables = (
            {
                key: value
                for key, value in variables_raw.items()
                if isinstance(key, str) and isinstance(value, str)
            }
            if isinstance(variables_raw, Mapping)
            else {}
        )
        return load_plan_bundle(Path(process_spec), params=variables, validate_spec=False)
    except Exception:  # noqa: BLE001 - callers can fall back to a persisted ledger
        return None


def _load_bundle(
    process_path: Path,
    params: dict[str, str],
    *,
    validate_spec: bool,
    resolved_root: tuple[ProcessSpec, Plan] | None = None,
    launch: PlanBundleLaunch | None = None,
    _active_paths: tuple[Path, ...] = (),
    _enclosing_boundary: tuple[Literal["mapped", "repeated"], str, str] | None = None,
    _root_step_id: str | None = None,
) -> PlanBundle:
    canonical_path = process_path.resolve()
    if canonical_path in _active_paths:
        chain = " -> ".join(path.name for path in (*_active_paths, canonical_path))
        raise ValueError(f"composite process cycle detected: {chain}")
    active_paths = (*_active_paths, canonical_path)
    if resolved_root is None:
        spec = load_process_spec(process_path)
        expanded = expand_process_vars(spec, params, process_dir=process_path.parent)
        plan = build_plan(
            spec,
            expanded,
            process_path=process_path,
            validate_required_inputs=False,
            validate_spec=validate_spec,
            adapter_override=launch.adapter_override if launch else None,
            artifact_namespace=launch.artifact_namespace if launch else None,
            profile_files=launch.profile_files if launch else (),
            recorded_profiles=launch.recorded_profiles if launch else None,
            profile_model_overrides=launch.profile_model_overrides if launch else None,
            namespace_default_models=launch.namespace_default_models if launch else None,
        )
        parent_vars = expanded
    else:
        spec, plan = resolved_root
        parent_vars = {**plan.params, **params}
    if validate_spec and _enclosing_boundary is not None:
        reuse_errors = validate_mapped_composite_reuse_policies(
            spec,
            enclosing_kind=_enclosing_boundary[0],
            enclosing_composite=_enclosing_boundary[1],
            root_step_id=_enclosing_boundary[2],
        )
        if reuse_errors:
            raise ValueError("invalid reuse policies:\n  " + "\n  ".join(reuse_errors))
    body = _extract_body_markdown(process_path)
    children: dict[str, PlanBundle] = {}
    authored_steps = {step.id: step for step in spec.steps}
    for step in plan.steps:
        if step.mode == "composite" and step.uses_path:
            authored_step = authored_steps[step.step_id]
            # A child spec produced by an earlier step in this process may be absent
            # (first launch) or stale (before --from <producer> --force regenerates it).
            # Leave its validation to runtime scope preparation so stale generated specs
            # never block regeneration.
            if validate_spec and authored_step.uses and is_dep_ref(authored_step.uses):
                dep_name = parse_dep_ref(authored_step.uses, context=f"step '{step.step_id}' uses")
                dep = spec.deps.get(dep_name)
                if dep is not None and dep.produced_by is not None:
                    continue
            child_path = _resolve_child_path(process_path, step.uses_path)
            if child_path.exists():
                child_launch = None
                if launch is not None:
                    pinned = authored_step.execution_profile
                    child_profile = (
                        (step.execution_profile or pinned) if pinned else launch.adapter_override
                    )
                    child_launch = replace(
                        launch,
                        adapter_override=child_profile,
                        artifact_namespace=step.artifact_namespace,
                    )
                child_root_step_id = _root_step_id or step.step_id
                child_boundary = _enclosing_boundary
                if child_boundary is None:
                    if step.fan_out is not None:
                        child_boundary = ("mapped", step.step_id, child_root_step_id)
                    elif step.repeat is not None:
                        child_boundary = ("repeated", step.step_id, child_root_step_id)
                children[step.step_id] = _load_bundle(
                    child_path,
                    _resolve_child_params(parent_vars, step.with_),
                    validate_spec=validate_spec,
                    launch=child_launch,
                    _active_paths=active_paths,
                    _enclosing_boundary=child_boundary,
                    _root_step_id=child_root_step_id,
                )
    return PlanBundle(
        plan=plan,
        spec=spec,
        source_path=str(process_path),
        body_markdown=body,
        children=children,
    )


def _resolve_child_path(parent_path: Path, uses_path: str) -> Path:
    candidate = Path(uses_path)
    if candidate.is_absolute():
        return candidate
    return (parent_path.parent / candidate).resolve()


def _extract_body_markdown(path: Path) -> str:
    """Return the markdown body that follows the frontmatter block."""
    try:
        body, _ = fmf_read(path)
    except OSError, ValueError:
        return ""
    return body or ""


def scan_bundle_progress(run_dir: Path, bundle: PlanBundle) -> ProgressSnapshot:
    """Scan ``run_dir`` recursively and emit one :class:`NodeProgress` per step in ``bundle``.

    Composite steps execute under nested run dirs (``run_dir/step_id/...``),
    so a flat scan at the top level would miss every child-step status.
    This walks the bundle tree, scanning each level's local run dir, and
    keys results by the qualified node id (``step_node_id`` convention) so
    child progress never collides with a root-level step of the same name.
    """
    nodes: dict[str, NodeProgress] = {}
    _walk_bundle_progress(run_dir, bundle, subgraph_key="root", nodes=nodes)
    return ProgressSnapshot(
        run_dir=str(run_dir),
        generated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        nodes=nodes,
    )


def _walk_bundle_progress(
    run_dir: Path,
    bundle: PlanBundle,
    *,
    subgraph_key: str,
    nodes: dict[str, NodeProgress],
) -> None:
    local = scan_step_progress(run_dir, bundle.plan)
    for step in bundle.plan.steps:
        qualified = step_node_id(subgraph_key, step.step_id)
        if step.step_id in local.nodes:
            nodes[qualified] = local.nodes[step.step_id]
        if step.mode == "composite" and step.step_id in bundle.children:
            child_run_dir = run_dir / step.step_id
            child_key = child_subgraph_key(subgraph_key, step.step_id)
            _walk_bundle_progress(
                child_run_dir,
                bundle.children[step.step_id],
                subgraph_key=child_key,
                nodes=nodes,
            )
