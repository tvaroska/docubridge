"""Zone 5 User Interaction: A2UI widget/surface builders and end-to-end submission ingestion."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from bridge.agent_gym import AgentGymEngine, TrustAutonomyLevel, agent_gym_from_env
from bridge.agent_gym.models import issuer_matches_pattern
from bridge.extraction.derivations import apply_field_derivations
from bridge.identity import (
    UserPrincipal,
    authorize_entity_access,
    filter_quotes_for_principal,
)
from bridge.knowledge_catalog import (
    CatalogRole,
    DeliveryChannel,
    KnowledgeCatalog,
    LineageTrace,
    knowledge_catalog_from_env,
)
from bridge.operational_store import (
    BrokerView,
    ClaimsView,
    ConsolidatedFact,
    FactConflict,
    OperationalStore,
    SourceTrace,
    UnderwriterView,
    operational_store_from_env,
)
from bridge.signals import dispose_signals, signals_from_result
from bridge.telemetry import trace_step
from bridge.user_interaction.auth import (
    _DEFAULT_VIEW_BY_ROLE,
    A2uiDeliveryEnvelope,
    A2uiSourceLink,
    A2uiWidget,
)
from bridge.vault import (
    AuditVaultStore,
    VaultPromotionRefused,
    VaultRecord,
    promote_accepted_to_vault,
    redact_personal_data,
    vault_from_env,
)
from contract.enums import Disposition, Gate
from contract.extraction import ExtractionFields, ExtractionResult, review_path
from contract.wire import LedgerEntry


def _to_a2ui_source_link(
    entity_id: str,
    field_name: str,
    trace: SourceTrace,
    *,
    allow_raw_vault_uri: bool,
) -> A2uiSourceLink:
    """Build a channel-appropriate click-to-PDF citation link."""
    if allow_raw_vault_uri and trace.vault_uri:
        viewer_href = f"{trace.vault_uri}#page={trace.page_number}"
    else:
        viewer_href = (
            f"/portal/source-pdf/{entity_id}/{trace.doc_id}"
            f"?page={trace.page_number}&field={field_name}"
        )
    return A2uiSourceLink(
        entity_id=entity_id,
        doc_id=trace.doc_id,
        field_name=field_name,
        doctype=trace.doctype,
        page_number=trace.page_number,
        bounding_box=trace.bounding_box,
        snippet=trace.snippet,
        citation_label=f"Click value -> source PDF (p. {trace.page_number})",
        viewer_href=viewer_href,
    )


def _build_broker_widgets(
    view: BrokerView,
    *,
    allow_raw_vault_uri: bool,
    allow_competitor_quotes: bool,
    principal: UserPrincipal | None = None,
) -> list[A2uiWidget]:
    all_links: list[A2uiSourceLink] = []
    quotes_rows: list[dict[str, Any]] = []
    if principal is not None:
        visible_quotes = filter_quotes_for_principal(
            view.quotes,
            principal,
            allow_competitor_quotes=allow_competitor_quotes,
        )
    else:
        visible_quotes = (
            list(view.quotes) if allow_competitor_quotes else list(view.quotes[:1])
        )
    for q in visible_quotes:
        for fname, tr in q.traces.items():
            all_links.append(
                _to_a2ui_source_link(
                    view.entity_id,
                    fname,
                    tr,
                    allow_raw_vault_uri=allow_raw_vault_uri,
                )
            )
        quotes_rows.append(
            {
                "issuer": q.issuer,
                "doc_id": q.doc_id,
                "doctype": q.doctype,
                "premium": q.premium,
                "deductible": q.deductible,
                "coverage_limits": q.coverage_limits,
                "exclusions": q.exclusions,
            }
        )

    return [
        A2uiWidget(
            widget_id=f"metric:broker:{view.entity_id}",
            widget_type="metric_card",
            title=f"Placement Financial Summary — {view.entity_id}",
            subtitle=f"{len(visible_quotes)} active carrier submission(s)",
            data={
                "currency": view.financials.currency,
                "total_premium": view.financials.total_premium,
                "total_deductible": view.financials.total_deductible,
                "total_coverage_limit": view.financials.total_coverage_limit,
                "total_insured_value": view.financials.total_insured_value,
                "deductible_to_limit_pct": view.financials.deductible_to_limit_pct,
                "coverage_gaps": list(view.coverage_gaps),
            },
            source_links=all_links,
        ),
        A2uiWidget(
            widget_id=f"table:broker:{view.entity_id}",
            widget_type="comparison_table",
            title="Consolidated Carrier Quote & Policy Comparison",
            data={"quotes": quotes_rows},
            source_links=all_links,
        ),
    ]


def _build_claims_widgets(
    view: ClaimsView,
    *,
    allow_raw_vault_uri: bool,
) -> list[A2uiWidget]:
    links = [
        _to_a2ui_source_link(
            view.entity_id,
            item.field_path.split(".")[-1],
            item.trace,
            allow_raw_vault_uri=allow_raw_vault_uri,
        )
        for item in view.active_coverages
    ]
    return [
        A2uiWidget(
            widget_id=f"metric:claims:{view.entity_id}",
            widget_type="metric_card",
            title="Active Coverage on Loss Date",
            subtitle=f"Loss Date: {view.loss_date.isoformat()}",
            data={
                "loss_date": view.loss_date.isoformat(),
                "active_limit_total": view.active_limit_total,
                "active_deductible_total": view.active_deductible_total,
                "endorsement_count": view.endorsement_count,
                "active_coverages": [
                    {
                        "field_path": c.field_path,
                        "field_value": c.field_value,
                        "numeric_value": c.numeric_value,
                        "doctype": c.doctype,
                        "doc_id": c.doc_id,
                        "page_number": c.trace.page_number,
                    }
                    for c in view.active_coverages
                ],
            },
            source_links=links,
        )
    ]


def _build_underwriter_widgets(
    view: UnderwriterView,
    *,
    allow_raw_vault_uri: bool,
) -> list[A2uiWidget]:
    links = [
        _to_a2ui_source_link(
            view.entity_id,
            item.field_path.split(".")[-1],
            item.trace,
            allow_raw_vault_uri=allow_raw_vault_uri,
        )
        for item in view.exposure_items
    ]
    return [
        A2uiWidget(
            widget_id=f"metric:underwriter:{view.entity_id}",
            widget_type="metric_card",
            title="Underwriter Exposure & Risk Ratios",
            subtitle=f"Flagged Items: {view.flagged_items_count}",
            data={
                "total_insured_value": view.financials.total_insured_value,
                "total_coverage_limit": view.financials.total_coverage_limit,
                "total_deductible": view.financials.total_deductible,
                "deductible_to_limit_pct": view.financials.deductible_to_limit_pct,
                "flagged_items_count": view.flagged_items_count,
            },
            source_links=links,
        )
    ]


@dataclass(frozen=True)
class _ViewRenderRequest:
    entity_id: str
    resolved_view: str
    as_of_learned: datetime | None
    effective_on: datetime | None
    allow_raw_vault_uri: bool
    allow_competitor_quotes: bool
    principal: UserPrincipal | None


def _build_primary_view_widgets(
    store: OperationalStore,
    req: _ViewRenderRequest,
) -> tuple[list[A2uiWidget], str]:
    if req.resolved_view == "v_broker_placement":
        b_view = store.broker_view(req.entity_id, learned_as_of=req.as_of_learned)
        widgets = _build_broker_widgets(
            b_view,
            allow_raw_vault_uri=req.allow_raw_vault_uri,
            allow_competitor_quotes=req.allow_competitor_quotes,
            principal=req.principal,
        )
        headline = (
            f"Placement view for {req.entity_id} ({len(b_view.quotes)} submission(s))"
        )
        return widgets, headline
    if req.resolved_view == "v_claims_coverage":
        loss_dt = req.effective_on or req.as_of_learned or datetime.now(UTC)
        c_view = store.claims_view(
            req.entity_id,
            loss_date=loss_dt,
            learned_as_of=req.as_of_learned,
        )
        widgets = _build_claims_widgets(
            c_view, allow_raw_vault_uri=req.allow_raw_vault_uri
        )
        headline = (
            f"Claims coverage view for {req.entity_id} "
            f"as of {c_view.loss_date.isoformat()}"
        )
        return widgets, headline
    if req.resolved_view == "v_underwriter_exposure":
        u_view = store.underwriter_view(req.entity_id, learned_as_of=req.as_of_learned)
        widgets = _build_underwriter_widgets(
            u_view, allow_raw_vault_uri=req.allow_raw_vault_uri
        )
        return widgets, f"Underwriter exposure view for {req.entity_id}"
    raise ValueError(f"Unsupported business view '{req.resolved_view}'.")


def _append_timeline_and_conflicts(
    widgets: list[A2uiWidget],
    store: OperationalStore,
    req: _ViewRenderRequest,
    *,
    allow_internal_conflict_notes: bool,
) -> None:
    all_history = store.list_facts(req.entity_id)
    distinct_recordings = sorted({f.recorded_at for f in all_history})
    if len(distinct_recordings) > 1:
        widgets.append(
            A2uiWidget(
                widget_id=f"timeline:{req.entity_id}",
                widget_type="time_travel_timeline",
                title="Bi-Temporal Version History (Point-in-Time Audit)",
                subtitle=f"{len(distinct_recordings)} recorded states available",
                data={
                    "recorded_timestamps": [
                        ts.isoformat() for ts in distinct_recordings
                    ],
                    "total_fact_versions": len(all_history),
                },
            )
        )
    if not allow_internal_conflict_notes:
        return
    _, conflicts = store.query_as_of(
        req.entity_id, learned_as_of=req.as_of_learned, effective_on=req.effective_on
    )
    if conflicts:
        widgets.append(
            A2uiWidget(
                widget_id=f"conflicts:{req.entity_id}",
                widget_type="conflict_alert",
                title="Cross-Document Discrepancy Alerts",
                subtitle=f"{len(conflicts)} discrepancy flag(s) detected",
                data={
                    "conflicts": [
                        {
                            "field_path": c.field_path,
                            "winning_doc_id": c.winning_doc_id,
                            "winning_value": c.winning_value,
                            "conflicting_doc_id": c.conflicting_doc_id,
                            "conflicting_value": c.conflicting_value,
                            "reason": c.reason,
                        }
                        for c in conflicts
                    ]
                },
            )
        )


def render_domain_agent_a2ui(  # noqa: PLR0913 - public A2UI surface rendering contract
    entity_id: str,
    *,
    role: CatalogRole,
    channel: DeliveryChannel,
    target_view: str | None = None,
    as_of_learned: datetime | None = None,
    effective_on: datetime | None = None,
    operational_store: OperationalStore | None = None,
    knowledge_catalog: KnowledgeCatalog | None = None,
    agent_gym: AgentGymEngine | None = None,
    principal: UserPrincipal | None = None,
    agent_spiffe_id: str | None = None,
    svid_verified: bool = False,
) -> A2uiDeliveryEnvelope:
    """Execute a governed Domain Agent query and return an A2UI delivery envelope."""
    resolved_view = target_view or _DEFAULT_VIEW_BY_ROLE[role]
    with trace_step(
        "docubridge.a2ui.render_surface",
        {
            "docubridge.zone": "5_user_interaction_a2ui",
            "docubridge.entity_id": entity_id,
            "docubridge.role": role,
            "docubridge.channel": channel,
            "docubridge.target_view": resolved_view,
            "docubridge.agent_spiffe_id": agent_spiffe_id
            or (
                f"spiffe://agents.docubridge.io/internal/{role}-agent"
                if channel == "gemini_app"
                else "spiffe://agents.docubridge.io/portal/external-portal-agent"
            ),
            "docubridge.svid_verified": svid_verified,
        },
    ) as span:
        store = operational_store or operational_store_from_env()
        catalog = knowledge_catalog or knowledge_catalog_from_env(
            operational_store=store
        )
        gym = agent_gym_from_env(agent_gym)
        if hasattr(catalog, "bind_operational_store"):
            catalog.bind_operational_store(store)

        if principal is not None:
            authorize_entity_access(principal, entity_id)

        agent_ctx = catalog.build_agent_context(
            role=role,
            channel=channel,
            target_view=resolved_view,
            agent_spiffe_id=agent_spiffe_id,
            svid_verified=svid_verified,
        )
        if not agent_ctx.access_decision.allowed:
            raise PermissionError(agent_ctx.access_decision.reason)

        if hasattr(catalog, "validate_consolidation_view"):
            catalog.validate_consolidation_view(
                resolved_view,
                learned_as_of=as_of_learned,
                effective_on=effective_on,
                raise_on_invalid=True,
            )

        req = _ViewRenderRequest(
            entity_id=entity_id,
            resolved_view=resolved_view,
            as_of_learned=as_of_learned,
            effective_on=effective_on,
            allow_raw_vault_uri=agent_ctx.access_decision.allow_raw_vault_uri,
            allow_competitor_quotes=agent_ctx.access_decision.allow_competitor_quotes,
            principal=principal,
        )
        widgets, headline = _build_primary_view_widgets(store, req)

        if channel == "gemini_app" and widgets:
            prefs = gym.get_presentation_preferences(role=role)
            if prefs:
                primary_data = dict(widgets[0].data)
                primary_data["applied_tribal_rules"] = [
                    {
                        "rule_id": r.rule_id,
                        "title": r.title,
                        "field_path": r.field_path,
                        "instruction": r.instruction,
                    }
                    for r in prefs
                ]
                widgets[0] = widgets[0].model_copy(update={"data": primary_data})

        _append_timeline_and_conflicts(
            widgets,
            store,
            req,
            allow_internal_conflict_notes=agent_ctx.access_decision.allow_internal_conflict_notes,
        )

        lineage_records = catalog.list_lineage_for_entity(entity_id)
        span.set_attribute("docubridge.widget_count", len(widgets))
        span.set_attribute("docubridge.lineage_count", len(lineage_records))
        return A2uiDeliveryEnvelope(
            channel=channel,
            role=role,
            target_view=resolved_view,
            entity_id=entity_id,
            as_of_learned=as_of_learned,
            effective_on=effective_on,
            governance=agent_ctx.access_decision,
            summary_headline=headline,
            widgets=widgets,
            lineage_count=len(lineage_records),
        )


class EnterpriseIngestionResult(BaseModel):
    """Result of promoting an accepted submission across Zones 2, 3, and 6."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    entry: LedgerEntry
    vault_record: VaultRecord
    facts: tuple[ConsolidatedFact, ...]
    conflicts: tuple[FactConflict, ...]
    lineage_traces: tuple[LineageTrace, ...]
    applied_extraction_hints: tuple[str, ...] = ()


def _resolve_process_skill_name(entity_id: str, doctype: str) -> str:
    """Resolve the domain process skill name for process-instance lineage tracking."""
    ent_lower = entity_id.lower()
    dtype_lower = doctype.lower()
    if ent_lower.startswith("mortgage-") or "westbrook" in ent_lower:
        return "trid-mortgage-closing"
    if (
        any(
            tok in dtype_lower
            for tok in ("quote", "endorsement", "binder", "policy", "sov")
        )
        or "terrepower" in ent_lower
        or ent_lower.startswith("sub-")
    ):
        return "commercial-property-placement"
    return "commercial-loan-closing"


def _redact_and_apply_gym_derivations(
    entry: LedgerEntry, gym: AgentGymEngine
) -> tuple[LedgerEntry, list[str]]:
    sanitized_extraction, _ = redact_personal_data(
        ExtractionResult(
            fields=ExtractionFields(
                doctype=entry.doctype,
                issuer=entry.issuer,
                key_fields=dict(entry.key_fields),
                tables=dict(entry.tables),
                source_anchors=dict(entry.source_anchors),
            ),
            overall_confidence=(
                entry.overall_confidence
                if entry.overall_confidence is not None
                else 1.0
            ),
            legible=True,
        )
    )
    normalized_entry = entry.model_copy(
        update={
            "key_fields": dict(sanitized_extraction.fields.key_fields),
            "tables": dict(sanitized_extraction.fields.tables),
            "source_anchors": dict(sanitized_extraction.fields.source_anchors),
        }
    )
    if normalized_entry.issuer:
        norm_issuer = gym.normalize_entity_or_issuer(normalized_entry.issuer)
        if norm_issuer and norm_issuer != normalized_entry.issuer:
            new_key_fields = dict(normalized_entry.key_fields)
            if "issuer" in new_key_fields:
                new_key_fields["issuer"] = norm_issuer
            normalized_entry = normalized_entry.model_copy(
                update={"issuer": norm_issuer, "key_fields": new_key_fields}
            )

    hints = gym.get_extraction_hints(
        issuer=normalized_entry.issuer or "",
        doctype=normalized_entry.doctype,
    )
    derived_fields, applied_rules = apply_field_derivations(
        ExtractionFields(
            doctype=normalized_entry.doctype,
            issuer=normalized_entry.issuer,
            key_fields=dict(normalized_entry.key_fields),
            tables=dict(normalized_entry.tables),
            source_anchors=dict(normalized_entry.source_anchors),
        ),
        active_hints=hints,
    )
    applied_hint_ids = list(applied_rules)
    if derived_fields.key_fields != normalized_entry.key_fields or applied_hint_ids:
        update_payload: dict[str, Any] = {"key_fields": dict(derived_fields.key_fields)}
        if (
            applied_hint_ids
            and normalized_entry.disposition == Disposition.pending
            and normalized_entry.gate == Gate.hitl_review
            and normalized_entry.reason_code != "illegible"
        ):
            matching_policies = [
                p
                for p in gym.list_trust_policies()
                if p.doctype == normalized_entry.doctype
                and issuer_matches_pattern(
                    normalized_entry.issuer or "", p.issuer_pattern
                )
            ]
            in_shadow_mode = any(
                p.autonomy_level == TrustAutonomyLevel.SHADOW_MODE
                for p in matching_policies
            )
            hinted_paths = {
                path_variant
                for h in hints
                if h.rule_id in applied_hint_ids and h.field_path
                for path_variant in (
                    h.field_path,
                    review_path(h.field_path, derived_fields),
                )
            }
            unresolved_reviews = [
                fr
                for fr in normalized_entry.field_reviews
                if review_path(fr.path, derived_fields) not in hinted_paths
            ]
            remaining_flagged = [
                review_path(fr.path, derived_fields) for fr in unresolved_reviews
            ]
            recheck_verdict = dispose_signals(
                signals_from_result(
                    ExtractionResult(
                        fields=derived_fields,
                        legible=True,
                        overall_confidence=(
                            normalized_entry.overall_confidence
                            if normalized_entry.overall_confidence is not None
                            else 0.0
                        ),
                        flagged_fields=remaining_flagged,
                    ),
                    candidate_doctypes=[normalized_entry.doctype],
                    as_of=normalized_entry.recorded_at,
                )
            )
            if (
                not in_shadow_mode
                and recheck_verdict.disposition is Disposition.accepted
            ):
                update_payload["disposition"] = Disposition.accepted
                update_payload["gate"] = Gate.auto_approve
                update_payload["reason_code"] = None
                update_payload["field_reviews"] = unresolved_reviews
        normalized_entry = normalized_entry.model_copy(update=update_payload)
    return normalized_entry, applied_hint_ids


def _emit_extract_llm_span(
    attrs: dict[str, Any],
    *,
    input_tokens: int | None,
    output_tokens: int | None,
    thinking_tokens: int | None,
) -> None:
    if input_tokens is not None:
        attrs["gen_ai.usage.input_tokens"] = int(input_tokens)
    if output_tokens is not None:
        attrs["gen_ai.usage.output_tokens"] = int(output_tokens)
    if thinking_tokens is not None:
        attrs["gen_ai.usage.reasoning.output_tokens"] = int(thinking_tokens)
        attrs["docubridge.thinking_tokens"] = int(thinking_tokens)
    with trace_step("docubridge.extract.call_llm", attrs):
        pass


def ingest_accepted_submission(  # noqa: PLR0913 - public enterprise submission ingestion contract
    entry: LedgerEntry,
    *,
    entity_id: str,
    context_id: str,
    raw_document_bytes: bytes,
    filename: str | None = None,
    mime_type: str | None = None,
    version: int = 1,
    vault_store: AuditVaultStore | None = None,
    operational_store: OperationalStore | None = None,
    knowledge_catalog: KnowledgeCatalog | None = None,
    agent_gym: AgentGymEngine | None = None,
    recorded_at: datetime | None = None,
    effective_from: datetime | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    thinking_tokens: int | None = None,
    source_mode: str = "PDF_PATH_B_FLASH",
) -> EnterpriseIngestionResult:
    """Promote an accepted entry through Vault (WORM), Operational Store, and Catalog."""
    if not raw_document_bytes:
        raise ValueError(
            "raw_document_bytes must be non-empty bytes for Audit Vault promotion"
        )
    with trace_step(
        "docubridge.intake.ingest_accepted_submission",
        {
            "docubridge.zone": "2_3_6_enterprise_ingestion",
            "docubridge.entity_id": entity_id,
            "entity_id": entity_id,
            "docubridge.context_id": context_id,
            "docubridge.doc_id": entry.doc_id,
            "docubridge.doctype": entry.doctype,
            "skill_id": entry.doctype,
            "source_mode": source_mode,
            "docubridge.source_mode": source_mode,
            "docubridge.version": version,
            "docubridge.agent_spiffe_id": "spiffe://agents.docubridge.io/internal/extraction-agent",
        },
    ) as span:
        vault = vault_store or vault_from_env()
        store = operational_store or operational_store_from_env()
        catalog = knowledge_catalog or knowledge_catalog_from_env()
        gym = agent_gym_from_env(agent_gym)

        normalized_entry, applied_hint_ids = _redact_and_apply_gym_derivations(
            entry, gym
        )
        if normalized_entry.disposition is not Disposition.accepted:
            raise VaultPromotionRefused(
                f"Cannot promote entry '{normalized_entry.doc_id}' with disposition "
                f"'{normalized_entry.disposition.value}' to Audit Vault (accepted required)."
            )
        span.set_attribute(
            "docubridge.applied_extraction_hints", ",".join(applied_hint_ids)
        )

        process_skill_name = _resolve_process_skill_name(
            entity_id, normalized_entry.doctype
        )
        active_doc_skill = gym.get_active_skill_revision(normalized_entry.doctype)
        active_proc_skill = gym.get_active_skill_revision(process_skill_name)
        effective_compiled_rules = tuple(
            dict.fromkeys([*active_doc_skill.compiled_rule_ids, *applied_hint_ids])
        )
        normalized_entry = normalized_entry.model_copy(
            update={
                "skill_version": active_doc_skill.version,
                "skill_revision_id": active_doc_skill.revision_id,
                "skill_urn": active_doc_skill.skill_urn,
                "process_skill_revision_id": active_proc_skill.revision_id,
                "compiled_rule_ids": list(effective_compiled_rules),
            }
        )
        gym.record_process_skill_lineage(
            context_id=context_id,
            entity_id=entity_id,
            doc_id=normalized_entry.doc_id,
            doctype=normalized_entry.doctype,
            document_version=version,
            process_skill_name=process_skill_name,
            applied_rule_ids=tuple(applied_hint_ids),
            recorded_at=recorded_at,
            effective_from=effective_from,
        )

        _emit_extract_llm_span(
            {
                "docubridge.zone": "2_extraction_quarantine",
                "docubridge.entity_id": entity_id,
                "entity_id": entity_id,
                "docubridge.context_id": context_id,
                "docubridge.doc_id": entry.doc_id,
                "docubridge.doctype": entry.doctype,
                "skill_id": entry.doctype,
                "skill_version": active_doc_skill.version,
                "source_mode": source_mode,
                "docubridge.source_mode": source_mode,
                "docubridge.skill.version": active_doc_skill.version,
                "docubridge.skill.revision_id": active_doc_skill.revision_id,
                "docubridge.skill.urn": active_doc_skill.skill_urn,
                "docubridge.process_skill.name": process_skill_name,
                "docubridge.process_skill.revision_id": active_proc_skill.revision_id,
                "gen_ai.system": "gemini_platform",
                "gen_ai.operation.name": "call_llm",
                "gen_ai.agent.name": "extraction_agent",
                "gen_ai.request.model": "gemini-3.8-flash",
                "gen_ai.response.model": "gemini-3.8-flash",
                "docubridge.finops.traffic_type": "production_inference",
                "finops.traffic_type": "production_inference",
                "docubridge.day2_distilled_execution": bool(applied_hint_ids),
            },
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            thinking_tokens=thinking_tokens,
        )

        resolved_mime = mime_type or (
            "application/json"
            if (filename or "").lower().endswith(".json")
            else "application/pdf"
        )
        promoted_entry, vault_record = promote_accepted_to_vault(
            vault,
            context_id=context_id,
            entity_id=entity_id,
            entry=normalized_entry,
            data=raw_document_bytes,
            filename=filename,
            mime_type=resolved_mime,
            version=version,
            recorded_at=recorded_at,
            effective_from=effective_from,
        )
        facts = store.ingest_entry(
            promoted_entry,
            entity_id=entity_id,
            context_id=context_id,
            recorded_at=promoted_entry.recorded_at,
            effective_from=promoted_entry.effective_from,
            version=version,
        )
        _, conflicts = store.query_as_of(entity_id)

        if conflicts and not applied_hint_ids:
            with trace_step(
                "docubridge.consolidation.adjudicate_conflict",
                {
                    "docubridge.zone": "3_operational_store",
                    "docubridge.entity_id": entity_id,
                    "entity_id": entity_id,
                    "docubridge.context_id": context_id,
                    "docubridge.doc_id": entry.doc_id,
                    "skill_id": entry.doctype,
                    "skill_version": active_doc_skill.version,
                    "source_mode": "PDF_PATH_B_ARGON",
                    "docubridge.source_mode": "PDF_PATH_B_ARGON",
                    "docubridge.conflict_count": len(conflicts),
                    "gen_ai.system": "gemini_platform",
                    "gen_ai.operation.name": "call_llm",
                    "gen_ai.agent.name": "conflict_adjudicator",
                    "gen_ai.request.model": "gemini-4-argon",
                    "gen_ai.response.model": "gemini-4-argon",
                    "docubridge.finops.traffic_type": "conflict_escalation",
                    "finops.traffic_type": "conflict_escalation",
                },
            ):
                pass

        lineage_traces = catalog.register_submission_lineage(promoted_entry, facts)
        span.set_attribute("docubridge.fact_count", len(facts))
        span.set_attribute("docubridge.conflict_count", len(conflicts))
        span.set_attribute("docubridge.lineage_trace_count", len(lineage_traces))
        return EnterpriseIngestionResult(
            entry=promoted_entry,
            vault_record=vault_record,
            facts=tuple(facts),
            conflicts=tuple(conflicts),
            lineage_traces=tuple(lineage_traces),
            applied_extraction_hints=tuple(applied_hint_ids),
        )
