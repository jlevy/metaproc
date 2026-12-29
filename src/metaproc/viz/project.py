"""Pure projection: ``Plan`` (+ authored ``ProcessSpec`` + optional progress) → ``VizModel``.

The projection is one-directional: ``engine → Plan → viz``. Callers provide a
:class:`PlanBundle` holding everything needed to emit the visual model — the
resolved plan, the authored spec, the source path, the spec body, and a
map of already-loaded child bundles for any composite steps. Loading children
from disk is the caller's job (composite recursion requires ``build_plan`` and
``load_process_spec`` which live in the engine layer).

The projector populates every authored step/dep field into ``StepDetails`` and
``DepDetails`` so drill-down panels have something real to render.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, cast

from metaproc.models.authored import (
    AdapterConfig,
    IOSpec,
    ProcessDefaults,
    ProcessInput,
    ProcessOutput,
    ProcessSource,
    ProcessSpec,
    ValueType,
)
from metaproc.models.plan import FanOut, ResolvedAdapter, ResolvedDep, ResolvedStep
from metaproc.models.viz import (
    AdapterSummary,
    ArtifactDetails,
    DefaultsBlock,
    DepDetails,
    FanOutDetails,
    InputSpec,
    IOSummaryEntry,
    OutputSpec,
    ProcessHeader,
    ProgressSnapshot,
    SourceDetails,
    StepDetails,
    TaskOutputProjection,
    VizEdge,
    VizModel,
    VizNode,
)

ReusePolicy = Literal["validated_outputs", "exact_inputs", "never"]
_VALID_REUSE_POLICIES = frozenset({"validated_outputs", "exact_inputs", "never"})


# PlanBundle moved to metaproc.models.plan_bundle so engine and runtime
# code can consume it without reaching into the viz package. This re-export
# (with the explicit `as` form) keeps existing
# `from metaproc.viz.project import PlanBundle` callers working without
# triggering basedpyright's reportPrivateLocalImportUsage.
from metaproc.models.plan_bundle import PlanBundle as PlanBundle  # noqa: E402


def build_viz_model(
    bundle: PlanBundle,
    *,
    progress: ProgressSnapshot | None = None,
    task_projection: TaskOutputProjection | None = None,
) -> VizModel:
    """Project a :class:`PlanBundle` into a :class:`VizModel`.

    Each subgraph (the root, and every composite child process) materializes as
    a :class:`VizNode` with ``kind="process"`` carrying its own
    :class:`ProcessHeader`. Step and dep nodes in a subgraph point their
    ``parent`` field at that process node, giving the renderer a direct
    compound-graph tree to feed into a hierarchical layout engine. Composite
    step nodes sit as leaves in their parent subgraph; the child process node
    is nested *inside* the composite step, so an ELK-style walk of the
    ``parent`` chain yields: root-process → composite-step → child-process
    → child-steps.

    ``progress``, if given, attaches :class:`NodeProgress` entries to step nodes
    whose qualified node id appears in ``progress.nodes``. The key format
    matches :func:`_step_node_id` — bare ``step_id`` at the root level,
    ``parent::child`` for composite descendants — so progress for a child
    step never collides with a sibling of the same name at another level.

    ``task_projection`` is an optional read-only runtime view rebuilt by the caller
    from existing task records. The structural projector carries it without deriving
    or persisting another source of truth.
    """
    nodes: list[VizNode] = []
    edges: list[VizEdge] = []
    subgraphs: dict[str, list[str]] = {}

    header = _project_header(bundle.spec, bundle.source_path, bundle.body_markdown)
    root_process_node_id = _process_node_id("root")
    _project_bundle(
        bundle=bundle,
        parent_step_id=None,
        subgraph_key="root",
        nodes=nodes,
        edges=edges,
        subgraphs=subgraphs,
        progress=progress,
    )

    levels = _topological_levels(nodes, edges)

    return VizModel(
        root_process=bundle.source_path,
        header=header,
        nodes=nodes,
        edges=edges,
        levels=levels,
        subgraphs=subgraphs,
        root_process_node=root_process_node_id,
        progress=progress,
        task_projection=task_projection,
    )


# ── Recursive projection ────────────────────────────────────────


def _project_bundle(
    *,
    bundle: PlanBundle,
    parent_step_id: str | None,
    subgraph_key: str,
    nodes: list[VizNode],
    edges: list[VizEdge],
    subgraphs: dict[str, list[str]],
    progress: ProgressSnapshot | None,
) -> None:
    """Emit a process node + its steps + deps; recurse into composite children.

    ``parent_step_id`` is the composite step node that invoked this subgraph,
    or ``None`` for the root bundle. The process node for this subgraph takes
    that as its ``parent`` so the compound-graph tree nests the child process
    inside the composite step's box.
    """
    bucket: list[str] = []
    subgraphs[subgraph_key] = bucket

    process_node_id = _process_node_id(subgraph_key)
    nodes.append(
        VizNode(
            id=process_node_id,
            kind="process",
            label=bundle.spec.name or subgraph_key,
            path=bundle.source_path,
            parent=parent_step_id,
            process=_project_header(
                bundle.spec,
                bundle.source_path,
                bundle.body_markdown,
            ),
        )
    )
    bucket.append(process_node_id)

    step_ids = {step.step_id for step in bundle.plan.steps}
    authored_steps_by_id = {step.id: step for step in bundle.spec.steps}
    resolved_steps_by_id = {step.step_id: step for step in bundle.plan.steps}
    seen_edges: set[tuple[str, str, str]] = set()

    def _add_edge(
        src: str,
        tgt: str,
        kind: Literal["needs", "produces", "consumes", "sources"],
        label: str | None = None,
    ) -> None:
        key = (src, tgt, kind)
        if key in seen_edges:
            return
        seen_edges.add(key)
        edges.append(VizEdge(source=src, target=tgt, kind=kind, label=label))

    # Project external/local data sources (websites, APIs, CLI tools, catalogs, benchmarks).
    source_consumers: dict[str, list[str]] = {
        src_id: [cid for cid in src.consumed_by if cid in step_ids]
        for src_id, src in bundle.spec.sources.items()
    }
    step_sources_map: dict[str, list[str]] = {sid: [] for sid in step_ids}
    for src_id, consumers in source_consumers.items():
        for cid in consumers:
            if src_id not in step_sources_map[cid]:
                step_sources_map[cid].append(src_id)
    for step in bundle.plan.steps:
        for src_id in step.sources:
            if src_id in bundle.spec.sources:
                if step.step_id not in source_consumers[src_id]:
                    source_consumers[src_id].append(step.step_id)
                if src_id not in step_sources_map[step.step_id]:
                    step_sources_map[step.step_id].append(src_id)

    for src_id, src_decl in bundle.spec.sources.items():
        s_node_id = _source_node_id(subgraph_key, src_id)
        consumers = source_consumers.get(src_id, [])
        nodes.append(
            VizNode(
                id=s_node_id,
                kind="source",
                label=src_decl.label or src_id,
                parent=process_node_id,
                source=_project_source_details(
                    src_id,
                    src_decl,
                    consumers=consumers,
                    source_path=bundle.source_path,
                    process_schema_token=bundle.spec.schema_,
                ),
            )
        )
        bucket.append(s_node_id)
        for cid in consumers:
            _add_edge(s_node_id, _step_node_id(subgraph_key, cid), "sources", src_decl.kind)

    for dep_name, dep in bundle.plan.deps.items():
        node_id = _dep_node_id(subgraph_key, dep_name)
        nodes.append(
            VizNode(
                id=node_id,
                kind="dep",
                label=dep_name,
                path=dep.path,
                parent=process_node_id,
                dep=_project_dep_details(
                    dep_name,
                    dep,
                    spec=bundle.spec,
                    source_path=bundle.source_path,
                    process_schema_token=bundle.spec.schema_,
                ),
            )
        )
        bucket.append(node_id)
        if dep.produced_by and dep.produced_by in step_ids:
            _add_edge(_step_node_id(subgraph_key, dep.produced_by), node_id, "produces", dep_name)
        for consumer in dep.consumers:
            if consumer in step_ids:
                _add_edge(_step_node_id(subgraph_key, consumer), node_id, "consumes", dep_name)

    step_nodes_by_id: dict[str, VizNode] = {}
    for step in bundle.plan.steps:
        step_node_id = _step_node_id(subgraph_key, step.step_id)
        node_progress = None
        if progress is not None and step_node_id in progress.nodes:
            node_progress = progress.nodes[step_node_id]
        step_viz_node = VizNode(
            id=step_node_id,
            kind="step",
            label=step.step_id,
            parent=process_node_id,
            step=_project_step_details(
                step,
                bundle.plan.deps,
                source_ids=step_sources_map.get(step.step_id, []),
                source_path=bundle.source_path,
                process_schema_token=bundle.spec.schema_,
            ),
            progress=node_progress,
        )
        nodes.append(step_viz_node)
        step_nodes_by_id[step.step_id] = step_viz_node
        bucket.append(step_node_id)
        for need in step.needs:
            if need in step_ids:
                _add_edge(_step_node_id(subgraph_key, need), step_node_id, "needs")

        if step.mode == "composite" and step.step_id in bundle.children:
            child_bundle = bundle.children[step.step_id]
            child_key = _child_subgraph_key(subgraph_key, step.step_id)
            _project_bundle(
                bundle=child_bundle,
                parent_step_id=step_node_id,
                subgraph_key=child_key,
                nodes=nodes,
                edges=edges,
                subgraphs=subgraphs,
                progress=progress,
            )

    # Project step-produced artifacts (ref: producer.output, collect: upstream, public outputs).
    # Keyed by (producer_step, art_name, collect_consumer) where collect_consumer is None for
    # step outputs/refs and the consumer step ID for fan-in collect manifests, keeping collect
    # manifests disjoint from same-named producer outputs and from sibling collect consumers.
    artifacts_by_key: dict[tuple[str, str, str | None], ArtifactDetails] = {}
    artifact_node_ids: dict[tuple[str, str, str | None], str] = {}

    def _ensure_artifact(
        producer_step: str,
        art_name: str,
        *,
        io_spec: IOSpec | None = None,
        collect_from: str | None = None,
        collect_consumer: str | None = None,
        require: str | None = None,
        is_public_output: bool = False,
        public_output_name: str | None = None,
        public_output_format: str | None = None,
        description: str | None = None,
    ) -> tuple[str, ArtifactDetails]:
        key = (producer_step, art_name, collect_consumer if collect_from else None)
        existing = artifacts_by_key.get(key)
        if existing is not None:
            if is_public_output:
                existing.is_public_output = True
                if public_output_name and not existing.public_output_name:
                    existing.public_output_name = public_output_name
            if public_output_format and not existing.format:
                existing.format = public_output_format
            if description and not existing.description:
                existing.description = description
            return artifact_node_ids[key], existing
        resolved_prod = resolved_steps_by_id.get(producer_step)
        if collect_from is not None:
            out_io = io_spec
        else:
            out_io = (
                resolved_prod.outputs.get(art_name)
                if resolved_prod is not None and art_name in resolved_prod.outputs
                else io_spec
            )
        art_path = out_io.path if out_io is not None else None
        art_format = (out_io.format if out_io is not None else None) or public_output_format
        art_details = ArtifactDetails(
            artifact_name=art_name,
            path=art_path,
            kind=out_io.kind if out_io is not None else None,
            format=art_format,
            contract=out_io.contract if out_io is not None else None,
            produced_by=producer_step,
            consumers=[],
            collect_from=collect_from,
            require=require,
            is_public_output=is_public_output,
            public_output_name=public_output_name,
            description=description,
            source_path=bundle.source_path,
            process_schema_token=bundle.spec.schema_,
        )
        if collect_from is not None and collect_consumer is not None:
            art_id = _collect_artifact_node_id(
                subgraph_key, producer_step, collect_consumer, art_name
            )
        else:
            art_id = _artifact_node_id(subgraph_key, producer_step, art_name)
        artifacts_by_key[key] = art_details
        artifact_node_ids[key] = art_id
        label = _artifact_display_label(art_name, art_path)
        nodes.append(
            VizNode(
                id=art_id,
                kind="artifact",
                label=label,
                path=art_path,
                parent=process_node_id,
                artifact=art_details,
            )
        )
        bucket.append(art_id)
        _add_edge(
            _step_node_id(subgraph_key, producer_step),
            art_id,
            "produces",
            "collect" if collect_from else art_name,
        )
        return art_id, art_details

    for step_id, authored_step in authored_steps_by_id.items():
        if step_id not in step_ids:
            continue
        resolved_step = resolved_steps_by_id.get(step_id)
        for in_name, authored_io in authored_step.inputs.items():
            resolved_io = (
                resolved_step.inputs.get(in_name, authored_io)
                if resolved_step is not None
                else authored_io
            )
            if (
                authored_io.ref
                and "." in authored_io.ref
                and not authored_io.ref.startswith("deps.")
            ):
                prod_step, _, out_name = authored_io.ref.partition(".")
                if prod_step in step_ids and out_name:
                    art_id, details = _ensure_artifact(prod_step, out_name, io_spec=resolved_io)
                    if step_id not in details.consumers:
                        details.consumers.append(step_id)
                    edge_label = (
                        "for_each"
                        if authored_step.for_each and authored_step.for_each.over == in_name
                        else in_name
                    )
                    _add_edge(_step_node_id(subgraph_key, step_id), art_id, "consumes", edge_label)
            elif authored_io.collect and authored_io.collect in step_ids:
                upstream = authored_io.collect
                art_id, details = _ensure_artifact(
                    upstream,
                    in_name,
                    io_spec=resolved_io,
                    collect_from=upstream,
                    collect_consumer=step_id,
                    require=authored_io.require or "succeeded",
                )
                if step_id not in details.consumers:
                    details.consumers.append(step_id)
                req_label = f"collect ({authored_io.require or 'succeeded'})"
                _add_edge(_step_node_id(subgraph_key, step_id), art_id, "consumes", req_label)

    # Project public process outputs (ref: step.output) and contract-bearing terminal outputs.
    # Only top-level root process outputs are marked ``is_public_output=True``; child
    # sub-process outputs are internal sub-process return ports.
    is_root_process = parent_step_id is None
    for out_key, out_decl in bundle.spec.outputs.items():
        if out_decl.ref and "." in out_decl.ref:
            prod_step, _, step_out = out_decl.ref.partition(".")
            if prod_step in step_ids and step_out:
                _ensure_artifact(
                    prod_step,
                    step_out,
                    is_public_output=is_root_process,
                    public_output_name=out_key if is_root_process else None,
                    public_output_format=out_decl.format,
                    description=out_decl.description,
                )

    for step in bundle.plan.steps:
        for out_name, out_io in step.outputs.items():
            if out_io.contract and (step.step_id, out_name, None) not in artifacts_by_key:
                _ensure_artifact(step.step_id, out_name, io_spec=out_io)

    # Compute per-step incoming data-stream fan-in (sources + consumed artifacts).
    fan_in_counts: dict[str, int] = {sid: 0 for sid in step_ids}
    step_node_id_to_step: dict[str, str] = {
        _step_node_id(subgraph_key, sid): sid for sid in step_ids
    }
    for edge in edges:
        if edge.kind == "sources" and edge.target in step_node_id_to_step:
            fan_in_counts[step_node_id_to_step[edge.target]] += 1
        elif edge.kind == "consumes" and edge.source in step_node_id_to_step:
            if ":dep:" not in edge.target and not edge.target.startswith("dep:"):
                fan_in_counts[step_node_id_to_step[edge.source]] += 1
    for sid, s_node in step_nodes_by_id.items():
        if s_node.step is not None:
            s_node.step.fan_in_count = fan_in_counts.get(sid, 0)


# ── Header projection ───────────────────────────────────────────


def _project_header(spec: ProcessSpec, source_path: str, body_markdown: str) -> ProcessHeader:
    inputs = {name: _project_input(name, decl) for name, decl in spec.inputs.items()}
    outputs = {name: _project_output(name, decl) for name, decl in spec.outputs.items()}
    return ProcessHeader(
        name=spec.name,
        description=spec.description or None,
        process_schema_token=spec.schema_,
        source_path=source_path,
        process_inputs=inputs,
        process_outputs=outputs,
        defaults=_project_defaults(spec.defaults),
        body_markdown=body_markdown,
    )


def _project_input(name: str, decl: ProcessInput) -> InputSpec:
    return InputSpec(
        name=name,
        path=decl.path,
        param=decl.param,
        as_type=_value_type_to_string(decl.as_),
        parse=decl.parse.model_copy() if decl.parse is not None else None,
        required=decl.required,
        default=decl.default,
        on_change=decl.on_change,
        description=decl.description,
    )


def _project_output(name: str, decl: ProcessOutput) -> OutputSpec:
    return OutputSpec(
        name=name,
        path=decl.path,
        ref=decl.ref,
        as_type=_value_type_to_string(decl.as_),
        format=decl.format,
        template=decl.template,
        condition=decl.condition,
        description=decl.description,
    )


def _project_defaults(defaults: ProcessDefaults) -> DefaultsBlock:
    adapters = {name: _project_adapter_config(cfg) for name, cfg in defaults.adapters.items()}
    return DefaultsBlock(
        default_adapter=defaults.default_adapter or None,
        adapters=adapters,
        default_execution_profile=defaults.default_execution_profile,
        recommended_execution_profiles=list(defaults.recommended_execution_profiles),
        reuse_policy=defaults.reuse_policy,
        retry=defaults.retry,
    )


def _project_adapter_config(cfg: AdapterConfig) -> AdapterSummary:
    return _adapter_summary(cfg.type, cfg.config)


# ── Step / dep projection ───────────────────────────────────────


def _project_step_details(
    step: ResolvedStep,
    deps: Mapping[str, ResolvedDep],
    *,
    source_ids: list[str] | None = None,
    source_path: str,
    process_schema_token: str,
) -> StepDetails:
    reuse: ReusePolicy | None = None
    if step.reuse_policy in _VALID_REUSE_POLICIES:
        reuse = cast("ReusePolicy", step.reuse_policy)
    return StepDetails(
        step_id=step.step_id,
        mode=step.mode,
        description=step.description or None,
        needs=list(step.needs),
        source_path=source_path,
        process_schema_token=process_schema_token,
        handler=step.handler,
        command=step.command,
        uses_path=step.uses_path,
        prompt_paths=list(step.prompt_paths),
        produced_refs=list(step.produced_refs),
        checkout_root=step.checkout_root,
        prompt_prefix=step.prompt_prefix,
        inputs=_clone_io_map(step.inputs),
        outputs=_clone_io_map(step.outputs),
        output_root=step.output_root,
        with_=dict(step.with_),  # pyright: ignore[reportCallIssue]  # alias="with" populated by name
        adapter=_project_adapter(step.adapter),
        resources=dict(step.resources),
        variant=step.variant,
        env=dict(step.env),
        max_budget_usd=step.max_budget_usd,
        token_budget=step.token_budget,
        spend=step.spend,
        reuse_policy=reuse,
        on_failure=step.on_failure,
        execution_profile=step.execution_profile,
        artifact_namespace=step.artifact_namespace,
        fan_out=_project_fan_out(step.fan_out),
        repeat=step.repeat,
        inputs_summary=_io_summaries(step.inputs, deps),
        outputs_summary=_io_summaries(step.outputs, deps),
        sources=list(source_ids if source_ids is not None else step.sources),
        combines=step.combines,
    )


def _project_source_details(
    source_id: str,
    src: ProcessSource,
    *,
    consumers: list[str],
    source_path: str,
    process_schema_token: str,
) -> SourceDetails:
    return SourceDetails(
        source_id=source_id,
        label=src.label or source_id,
        source_kind=src.kind,
        url=src.url,
        docs_url=src.docs_url,
        endpoints=list(src.endpoints),
        cadence=src.cadence,
        access=src.access,
        evidence_class=src.evidence_class,
        fields=list(src.fields),
        description=src.description,
        caveats=src.caveats,
        consumers=list(consumers),
        source_path=source_path,
        process_schema_token=process_schema_token,
    )


def _artifact_display_label(
    art_name: str,
    art_path: str | None,
) -> str:
    if art_path:
        cleaned = art_path.rstrip("/")
        leaf = cleaned.rsplit("/", 1)[-1]
        if leaf and "{{" not in leaf:
            return leaf
    return art_name


def _io_summaries(
    io: Mapping[str, IOSpec],
    deps: Mapping[str, ResolvedDep],
) -> list[IOSummaryEntry]:
    """Compact entries for on-canvas step cards.

    The authored shorthand ``inputs: { items: deps.items }`` resolves to
    an :class:`IOSpec` with the dep's path inlined and no back-reference, so
    the projection reconnects inputs to deps here by name+path: when an
    input's name matches a dep and their paths agree, pull the dep's
    ``as_type`` and ``produced_by``. Entries with no matching dep carry
    whatever the authored ``IOSpec.type`` was.
    """
    entries: list[IOSummaryEntry] = []
    for name, spec in io.items():
        dep = _match_dep_for_io(name, spec, deps)
        as_type = spec.type
        if as_type is None and dep is not None and dep.as_ is not None:
            as_type = _value_type_to_string(dep.as_)
        produced_by = dep.produced_by if dep is not None else None
        entries.append(IOSummaryEntry(name=name, as_type=as_type, produced_by=produced_by))
    return entries


def _match_dep_for_io(
    name: str,
    spec: IOSpec,
    deps: Mapping[str, ResolvedDep],
) -> ResolvedDep | None:
    """Best-effort dep lookup for an IO entry after ref-shorthand resolution."""
    dep = deps.get(name)
    if dep is None:
        return None
    if spec.path is not None and dep.path == spec.path:
        return dep
    if spec.path is None and spec.ref is None:
        return dep
    return None


def _project_dep_details(
    name: str,
    dep: ResolvedDep,
    *,
    spec: ProcessSpec,
    source_path: str,
    process_schema_token: str,
) -> DepDetails:
    parse_dict: dict[str, object] | None = None
    if dep.parse is not None:
        parse_dict = dep.parse.model_dump()
    as_type = _value_type_to_string(dep.as_) if dep.as_ is not None else None
    return DepDetails(
        dep_name=name,
        path=dep.path,
        usage=_compute_dep_usage(name, spec),
        as_type=as_type,
        parse=parse_dict,
        produced_by=dep.produced_by,
        consumers=list(dep.consumers),
        source_path=source_path,
        process_schema_token=process_schema_token,
    )


def _compute_dep_usage(dep_name: str, spec: ProcessSpec) -> list[str]:
    """Return the set of spec keywords that reference ``deps.<dep_name>``.

    Chip labels are the verbatim keyword (``uses``, ``for_each.over``, ``with``,
    ``prompt_paths``) so viz readers see the source language unchanged.
    """
    ref = f"deps.{dep_name}"
    usage: list[str] = []
    for step in spec.steps:
        if step.uses == ref and "uses" not in usage:
            usage.append("uses")
        if step.for_each and step.for_each.over == ref and "for_each.over" not in usage:
            usage.append("for_each.over")
        if step.with_ and ref in step.with_.values() and "with" not in usage:
            usage.append("with")
        if ref in step.prompt_paths and "prompt_paths" not in usage:
            usage.append("prompt_paths")
        for io in list(step.inputs.values()) + list(step.outputs.values()):
            if io.ref == ref and "inputs" not in usage:
                usage.append("inputs")
                break
    return usage


def _project_adapter(adapter: ResolvedAdapter) -> AdapterSummary:
    return _adapter_summary(adapter.type, adapter.config)


def _project_fan_out(fan_out: FanOut | None) -> FanOutDetails | None:
    if fan_out is None:
        return None
    return FanOutDetails(
        over=fan_out.over,
        bind=fan_out.bind,
        source=fan_out.source,
        bind_fields=list(fan_out.bind_fields),
        batch_size=fan_out.batch_size,
        retry=fan_out.retry,
        item_count=len(fan_out.items),
        filtered_count=fan_out.filtered_count,
        align=fan_out.align,
        max_concurrency=fan_out.max_concurrency,
        breaker=fan_out.breaker,
    )


# ── Conversion helpers ──────────────────────────────────────────


def _adapter_summary(type_: str, config: Mapping[str, object]) -> AdapterSummary:
    """Flatten adapter-config keys that carry visual meaning across types."""
    model = _str_or_none(config.get("model"))
    provider = _str_or_none(config.get("provider"))
    tools_raw = config.get("tools")
    tools: list[str] = []
    if isinstance(tools_raw, list):
        tools = [str(t) for t in tools_raw]  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    timeout_s = _int_or_none(config.get("timeout_s"))
    max_budget_usd = _float_or_none(config.get("max_budget_usd"))
    return AdapterSummary(
        type=type_,
        model=model,
        provider=provider,
        tools=tools,
        timeout_s=timeout_s,
        max_budget_usd=max_budget_usd,
    )


def _value_type_to_string(vt: ValueType) -> str:
    """Format a :class:`ValueType` back into its authored short form."""
    if vt.kind in {"string", "path"}:
        return vt.kind
    if vt.kind == "list":
        inner = _value_type_to_string(vt.element) if vt.element is not None else "string"
        return f"list<{inner}>"
    if vt.kind == "map":
        key = _value_type_to_string(vt.key) if vt.key is not None else "string"
        value = _value_type_to_string(vt.value) if vt.value is not None else "string"
        return f"map<{key}, {value}>"
    return str(vt.kind)


def _clone_io_map(io: Mapping[str, IOSpec]) -> dict[str, IOSpec]:
    return {k: v.model_copy() for k, v in io.items()}


def _str_or_none(v: object) -> str | None:
    return v if isinstance(v, str) else None


def _int_or_none(v: object) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _float_or_none(v: object) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int | float):
        return float(v)
    return None


# ── Graph helpers ───────────────────────────────────────────────


# Qualified-id helpers live in `metaproc.models.node_ids` so engine/runtime
# code can consume the same contract without reaching into the viz package.
# These underscore-prefixed names remain as in-package aliases so existing
# call sites compile unchanged; new code should import from
# `metaproc.models.node_ids` directly.
from metaproc.models.node_ids import (
    artifact_node_id as _artifact_node_id,
)
from metaproc.models.node_ids import (
    child_subgraph_key as _child_subgraph_key,
)
from metaproc.models.node_ids import (
    collect_artifact_node_id as _collect_artifact_node_id,
)
from metaproc.models.node_ids import (
    dep_node_id as _dep_node_id,
)
from metaproc.models.node_ids import (
    process_node_id as _process_node_id,
)
from metaproc.models.node_ids import (
    source_node_id as _source_node_id,
)
from metaproc.models.node_ids import (
    step_node_id as _step_node_id,
)

__all_node_id_helpers__ = (
    "_step_node_id",
    "_dep_node_id",
    "_source_node_id",
    "_artifact_node_id",
    "_process_node_id",
    "_child_subgraph_key",
)


def _topological_levels(nodes: list[VizNode], edges: list[VizEdge]) -> list[list[str]]:
    """Kahn-style layering over ``needs`` edges among step nodes."""
    step_ids = {n.id for n in nodes if n.kind == "step"}
    incoming: dict[str, set[str]] = {sid: set() for sid in step_ids}
    outgoing: dict[str, set[str]] = {sid: set() for sid in step_ids}
    for e in edges:
        if e.kind != "needs":
            continue
        if e.source in step_ids and e.target in step_ids:
            incoming[e.target].add(e.source)
            outgoing[e.source].add(e.target)

    levels: list[list[str]] = []
    remaining = set(step_ids)
    while remaining:
        current = sorted(sid for sid in remaining if not incoming[sid])
        if not current:
            levels.append(sorted(remaining))
            break
        levels.append(current)
        remaining.difference_update(current)
        for sid in current:
            for downstream in outgoing[sid]:
                incoming[downstream].discard(sid)
    return levels
