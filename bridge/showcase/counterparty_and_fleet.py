"""Path-A counterparty exchange, 1-click skill promotion, and Meridian fleet runner support.

All scenario identifiers, doctype slugs, counterparty endpoints, and policy limits are read
from the loaded `ScenarioManifest` or request body so `bridge/` stays 100% generic.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, cast

import httpx
from fastapi import HTTPException
from pydantic import ValidationError

from bridge import patha
from bridge.agent_gym.models import _gcp_project_number
from bridge.extraction.gemini import REASONING_MODEL, WORKHORSE_MODEL
from bridge.identity import SPIFFE_ID_HEADER, SPIFFE_SVID_HEADER, mint_jwt_svid
from bridge.outbound import stringify_decimals
from bridge.ports import Port, get_adapter, resolve_mode
from bridge.showcase.engine import ScenarioEngine
from bridge.showcase.live_extraction import (
    GenaiClientLike,
    _build_genai_client,
    build_initial_live_telemetry,
    is_live_gemini_configured,
)
from bridge.showcase.operations.consolidation import recompute_counts
from bridge.telemetry import (
    close_outcome,
    resume_outcome,
    start_outcome,
    trace_step,
)
from bridge.telemetry.outcome import inject_outcome_headers, without_outcome_baggage
from bridge.telemetry.payload_log import emit_trace_payload_log
from bridge.user_interaction.surfaces import ingest_accepted_submission
from bridge.vault import VaultImmutabilityError, redact_personal_data
from contract.enums import Disposition
from contract.extraction import ExtractionResult
from contract.scenario import ScenarioManifest
from contract.wire import ArtifactRef, LedgerEntry

if TYPE_CHECKING:
    from bridge.showcase.context import OperationContext


@dataclass(frozen=True)
class _PayoffRequest:
    borrower_name: str
    account_ref: str
    requested_amount: str | None


@dataclass(frozen=True)
class _PayoffStateUpdate:
    entry: LedgerEntry
    ingest_vault_uri: str
    raw_sha256: str
    counterparty_spiffe: str
    a2a_ms: int
    schema_ms: int
    used_live: bool


@dataclass(frozen=True)
class _FleetDealParams:
    case_id: str
    case_type: str
    deal_entity_id: str
    borrower_name: str
    pdf_uris: list[str]
    wire_amount: str
    wire_facility_ref: str
    wire_memo: str
    policy_ceiling_usd: str
    skill_doctype: str
    effective_version: str
    outcome_id: str
    use_live: bool
    genai_client: GenaiClientLike | None


def _parse_money(raw: str) -> Decimal:
    cleaned = (
        str(raw or "0").replace("$", "").replace(",", "").replace("USD", "").strip()
    )
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return Decimal("0")


def _select_counterparty(
    manifest: ScenarioManifest, counterparty_id: str | None
) -> dict[str, Any]:
    stage = manifest.stage
    parties = list(stage.a2a_counterparties) if stage else []
    if not parties:
        raise HTTPException(
            status_code=404,
            detail=f"Scenario {manifest.id!r} declares no a2a_counterparties.",
        )
    if not counterparty_id:
        return dict(parties[0])
    for item in parties:
        if item.get("counterparty_id") == counterparty_id:
            return dict(item)
    raise HTTPException(
        status_code=404,
        detail=f"Unknown a2a_counterparty {counterparty_id!r} in {manifest.id!r}.",
    )


def _fetch_counterparty_assertion(
    spec: dict[str, Any],
    query: _PayoffRequest,
    *,
    mode: str,
    http_client: httpx.Client | None = None,
) -> tuple[dict[str, Any], str, bool]:
    url_env = str(spec.get("url_env", "BRIDGE_FNB_AGENT_URL"))
    endpoint_url = (
        os.environ.get(url_env, "").strip() or str(spec.get("target_url", "")).strip()
    )
    source_spiffe = "spiffe://agents.docubridge.io/ingest/docubridge-collector"
    svid = mint_jwt_svid(source_spiffe)
    outbound_headers = inject_outcome_headers(
        {
            "content-type": "application/json",
            SPIFFE_ID_HEADER: source_spiffe,
            SPIFFE_SVID_HEADER: svid,
            "x-actor-token": "cfo@borrower.example",
        },
        is_external=True,
    )

    if mode == "live" and (endpoint_url or http_client is not None):
        raw_amount = (
            query.requested_amount
            if query.requested_amount not in (None, "")
            else spec.get("expected_amount", "")
        )
        amount_str = str(raw_amount)
        payload = cast(
            dict[str, Any],
            stringify_decimals(
                {
                    "borrower_name": query.borrower_name,
                    "loan_account": query.account_ref,
                    "payoff_amount": amount_str,
                    "payoff_amount_decimal": _parse_money(amount_str),
                    "doctype": spec["doctype"],
                }
            ),
        )
        a2a_port = get_adapter(Port.a2a_client, resolve_mode(Port.a2a_client))
        a2a_res = a2a_port.send_message(
            endpoint_url=endpoint_url,
            payload=payload,
            expected_skill=str(spec["doctype"]),
            context_id=f"payoff:{spec.get('counterparty_id', 'counterparty')}:{query.account_ref}",
            headers=outbound_headers,
            http_client=http_client,
            timeout=15.0,
        )
        found = a2a_res.find_data_part(
            kind=str(spec["doctype"]), artifact_name=str(spec["doctype"])
        )
        if found is None:
            raise HTTPException(
                status_code=502,
                detail=(
                    f"Counterparty {spec.get('counterparty_id')!r} A2A SendMessage "
                    f"returned no structured {spec['doctype']!r} artifact."
                ),
            )
        data_part, _, _ = found
        assertion = data_part.get("assertion", data_part)
        counterparty_spiffe = str(
            a2a_res.find_metadata_value("agent_spiffe_id")
            or spec.get("agent_spiffe_id", "")
        )
        return assertion, counterparty_spiffe, True

    fallback = dict(spec.get("fallback_assertion") or {})
    if not fallback:
        raise HTTPException(
            status_code=503,
            detail=f"Counterparty {spec.get('counterparty_id')!r} unreachable and no fallback configured.",
        )
    if query.requested_amount and "fields" in fallback:
        fields = dict(fallback["fields"])
        kf = dict(fields.get("key_fields") or {})
        kf["payoff_amount"] = query.requested_amount
        kf["loan_account"] = query.account_ref
        kf["borrower_name"] = query.borrower_name
        fields["key_fields"] = kf
        fallback["fields"] = fields
    return fallback, str(spec.get("agent_spiffe_id", "")), False


def _record_a2a_payoff_in_state(
    ctx: OperationContext,
    spec: dict[str, Any],
    update: _PayoffStateUpdate,
) -> None:
    entry = update.entry
    target_item_id = spec.get("checklist_item_id")
    payoff_amt = entry.key_fields.get("payoff_amount", spec.get("expected_amount", ""))
    for item in ctx.state.get("borrower_checklist", []):
        if item.get("id") == target_item_id:
            item.update(
                {
                    "status": "satisfied",
                    "badge_text": f"A2A PATH-A · 0 TOKENS ({update.a2a_ms} ms)",
                    "reason": (
                        f"Verified signed A2A structured payoff assertion from {entry.issuer} "
                        f"({spec.get('account_ref')} · {payoff_amt}, 0 LLM tokens, schema check {update.schema_ms} ms)."
                    ),
                    "source_citation": f"A2A Path-A · {update.counterparty_spiffe}",
                    "doc_id": entry.doc_id,
                    "vault_uri": update.ingest_vault_uri,
                    "sha256": update.raw_sha256,
                    "source_mode": "A2A_PATH_A",
                }
            )
    recompute_counts(ctx.state)
    telem = ctx.state.setdefault("live_telemetry", build_initial_live_telemetry())
    telem["last_action_latency_ms"] = update.a2a_ms
    telem["worm_objects_locked"] = int(telem.get("worm_objects_locked", 0)) + 1
    telem["a2a_path_a_payoff"] = {
        "counterparty_id": spec["counterparty_id"],
        "creditor": entry.issuer,
        "account_ref": spec.get("account_ref"),
        "payoff_amount": payoff_amt,
        "source_mode": "A2A_PATH_A",
        "llm_tokens": 0,
        "schema_check_ms": update.schema_ms,
        "a2a_latency_ms": update.a2a_ms,
        "used_live_agent": update.used_live,
        "counterparty_spiffe_id": update.counterparty_spiffe,
        "vault_uri": update.ingest_vault_uri,
    }
    telem.setdefault("recent_extractions", []).insert(
        0,
        {
            "filename": f"A2A {spec.get('account_ref', '')} ({entry.issuer})",
            "doc_role": "a2a_payoff",
            "model": "Path-A Schema Check (0 tokens)",
            "mode": "live_gcp" if update.used_live else "instant_cached",
            "latency_ms": update.a2a_ms,
            "input_tokens": 0,
            "output_tokens": 0,
            "pii_redacted": 0,
            "sha256": update.raw_sha256,
            "vault_uri": update.ingest_vault_uri,
            "pdf_url": "",
            "highlight_page": 1,
            "summary": f"Signed Path-A payoff {payoff_amt} (0 LLM tokens)",
        },
    )


def request_a2a_payoff(
    engine: ScenarioEngine,
    scenario_id: str,
    *,
    counterparty_id: str | None = None,
    mode: str = "live",
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Execute live or cached `Path-A` A2A structured payoff verification (`0` LLM tokens)."""
    manifest = engine.get(scenario_id)
    spec = _select_counterparty(manifest, counterparty_id)
    ctx = engine.context(scenario_id)
    owner = os.environ.get(
        "BRIDGE_APPHUB_APPLICATION_ID", "meridian-loan-consolidation"
    )
    if ctx.state.get("outcome_id"):
        resume_outcome(str(ctx.state["outcome_id"]), owner=owner)
    else:
        ctx.state["outcome_id"] = start_outcome(owner=owner)

    if int(ctx.state.get("beat", 0)) < 1:
        engine.run_beat(scenario_id, 1)

    t0 = time.monotonic()
    source_spiffe = manifest.agents.get(
        "bridge", "spiffe://agents.docubridge.io/ingest/docubridge-collector"
    )
    raw_target = str(
        spec.get(
            "target_resource",
            f"projects/{_gcp_project_number()}/locations/us-central1/agents/agentregistry-fnb-payoff-agent",
        )
    ).replace("projects/0/", f"projects/{_gcp_project_number()}/")
    gw = engine.gym.evaluate_gateway_route(
        governed_access_path="AGENT_TO_ANYWHERE",
        source_principal="spiffe://agents.docubridge.io/ingest/docubridge-collector",
        target_resource=ctx.render(raw_target),
        protocol="A2A",
    )
    if not gw.get("allowed", False):
        raise HTTPException(
            status_code=403, detail=str(gw.get("reason", "Gateway denied"))
        )

    assertion_raw, counterparty_spiffe, used_live = _fetch_counterparty_assertion(
        spec,
        _PayoffRequest(
            borrower_name=manifest.display.client,
            account_ref=str(spec.get("account_ref", "")),
            requested_amount=str(spec.get("expected_amount", "")),
        ),
        mode=mode,
        http_client=http_client,
    )
    a2a_ms = max(4, int((time.monotonic() - t0) * 1000))

    schema_t0 = time.monotonic()
    doc_id = f"doc-a2a-{spec['counterparty_id']}"
    try:
        entry = patha.validate_only_entry(
            assertion_raw,
            doc_id=doc_id,
            candidate_doctypes=list(manifest.doctypes),
            artifact=ArtifactRef(
                uri=f"a2a://{spec['counterparty_id']}/{spec.get('account_ref', 'payoff').lstrip('#')}",
                mime_type="application/json",
            ),
            require_installed_schema=True,
        )
    except (ValidationError, ValueError) as exc:
        raise HTTPException(
            status_code=422, detail=f"Path-A schema validation failed: {exc}"
        ) from exc
    schema_ms = max(1, int((time.monotonic() - schema_t0) * 1000))

    redacted_assertion, _ = redact_personal_data(
        ExtractionResult.model_validate(assertion_raw)
    )
    raw_json_bytes = json.dumps(
        redacted_assertion.model_dump(mode="json"), sort_keys=True
    ).encode("utf-8")
    conv_map = ctx.state.setdefault("_conversation_context_ids", {})
    context_id = conv_map.setdefault("a2a", f"ctx-a2a-{manifest.id}")
    doc_ver_map = ctx.state.setdefault("_doc_versions", {})
    ver_key = f"{context_id}:{doc_id}"
    doc_version = int(doc_ver_map.get(ver_key, 0))
    ingest_vault_uri = ""

    with trace_step(
        "docubridge.collab.a2a_path_a_payoff",
        {
            "docubridge.zone": "2_mediation_quarantine",
            "docubridge.entity_id": ctx.entity_id,
            "entity_id": ctx.entity_id,
            "docubridge.doc_id": doc_id,
            "skill_id": entry.doctype,
            "skill_version": engine.gym.get_active_skill_revision(
                entry.doctype
            ).version,
            "source_mode": "A2A_PATH_A",
            "docubridge.source_mode": "A2A_PATH_A",
            "docubridge.agent_spiffe_id": source_spiffe,
            "docubridge.counterparty_spiffe_id": counterparty_spiffe,
            "docubridge.a2a_roundtrip_ms": a2a_ms,
            "docubridge.schema_check_ms": schema_ms,
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": "path_a_validate_payoff_assertion",
            "gen_ai.agent.name": "document_bridge_path_a",
            "gen_ai.usage.input_tokens": 0,
            "gen_ai.usage.output_tokens": 0,
            "finops.traffic_type": "production_inference",
        },
    ):
        if entry.disposition is Disposition.accepted:
            while True:
                doc_version += 1
                doc_ver_map[ver_key] = doc_version
                try:
                    ingest_res = ingest_accepted_submission(
                        entry,
                        entity_id=ctx.entity_id,
                        context_id=context_id,
                        version=doc_version,
                        raw_document_bytes=raw_json_bytes,
                        filename=f"{doc_id}.json",
                        operational_store=ctx.store,
                        knowledge_catalog=ctx.catalog,
                        agent_gym=ctx.gym,
                        input_tokens=0,
                        output_tokens=0,
                        thinking_tokens=0,
                        source_mode="A2A_PATH_A",
                    )
                    entry = ingest_res.entry
                    ingest_vault_uri = ingest_res.vault_record.vault_uri
                    break
                except VaultImmutabilityError:
                    if doc_version >= 100:
                        raise

    if entry.disposition is Disposition.accepted:
        _record_a2a_payoff_in_state(
            ctx,
            spec,
            _PayoffStateUpdate(
                entry=entry,
                ingest_vault_uri=ingest_vault_uri,
                raw_sha256=hashlib.sha256(raw_json_bytes).hexdigest(),
                counterparty_spiffe=counterparty_spiffe,
                a2a_ms=a2a_ms,
                schema_ms=schema_ms,
                used_live=used_live,
            ),
        )
    return engine.state(scenario_id).payload


def promote_compiled_skill(
    engine: ScenarioEngine,
    scenario_id: str,
    *,
    revision_id: str | None = None,
) -> dict[str, Any]:
    """One-click human promotion of a `DRAFT` Agent Gym `SkillRevision` to `ACTIVE` (`Decision 20`)."""
    manifest = engine.get(scenario_id)
    stage = manifest.stage
    live_cfg = dict(stage.live_extraction) if stage and stage.live_extraction else {}
    doctype = str(live_cfg.get("gym_skill_doctype", ""))
    if not doctype:
        raise HTTPException(
            status_code=404,
            detail=f"Scenario {scenario_id!r} has no gym_skill_doctype.",
        )
    ctx = engine.context(scenario_id)
    owner = os.environ.get(
        "BRIDGE_APPHUB_APPLICATION_ID", "meridian-loan-consolidation"
    )
    if ctx.state.get("outcome_id"):
        resume_outcome(str(ctx.state["outcome_id"]), owner=owner)

    revs = engine.gym.list_skill_revisions(doctype)
    if not revs:
        raise HTTPException(
            status_code=409,
            detail=f"No compiled SkillRevision exists yet for {doctype!r}; compile first.",
        )
    target_id = revision_id or revs[-1].revision_id
    promoted = engine.gym.promote_skill_revision(
        doctype, target_id, install_to_port=True
    )
    payoff = ctx.state.get("agent_gym_payoff")
    if isinstance(payoff, dict):
        payoff["target_state"] = promoted.target_state
        payoff["is_default_revision"] = promoted.is_default_revision
        payoff["skill_version"] = promoted.version
        payoff["skill_revision_id"] = promoted.revision_id
        payoff["skill_markdown"] = promoted.skill_markdown
    if isinstance(ctx.state.get("agent1_bridge_status"), dict):
        ctx.state["agent1_bridge_status"]["skill_revision"] = (
            f"{doctype}@{promoted.version} ({promoted.revision_id})"
        )
    return engine.state(scenario_id).payload


def _run_fleet_flash_extractions(deal: _FleetDealParams) -> tuple[int, int, int]:
    flash_in, flash_out, flash_think = 0, 0, 0
    for uri in deal.pdf_uris:
        if deal.use_live:
            from google.genai import types

            from bridge.extraction.resolve import validate_gs_uri

            client = _build_genai_client(deal.genai_client)
            if uri.startswith("gs://"):
                bucket, obj, mime = validate_gs_uri(uri)
                part = types.Part.from_uri(
                    file_uri=f"gs://{bucket}/{obj}", mime_type=mime
                )
            else:
                part = types.Part.from_bytes(
                    data=b"%PDF-1.4\n%fleet\n", mime_type="application/pdf"
                )
            prompt_txt = (
                f"Extract payoff facility, wire amount, and PAID IN FULL settlement status for "
                f"{deal.borrower_name} (skill {deal.skill_doctype}@{deal.effective_version}, case {deal.case_id}). "
                f"Return concise JSON with borrower, facility_ref, wire_amount, and paid_in_full."
            )
            resp = client.models.generate_content(
                model=WORKHORSE_MODEL,
                contents=[prompt_txt, part],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.0,
                    thinking_config=types.ThinkingConfig(thinking_budget=0),
                ),
            )
            usage = getattr(resp, "usage_metadata", None)
            in_t = int(getattr(usage, "prompt_token_count", 0) or 0)
            out_t = int(getattr(usage, "candidates_token_count", 0) or 0)
            th_t = int(getattr(usage, "thoughts_token_count", 0) or 0)
        else:
            in_t, out_t, th_t = 920, 140, 0
        flash_in += in_t
        flash_out += out_t
        flash_think += th_t
        with trace_step(
            "docubridge.fleet.flash_pdf_extract",
            {
                "entity_id": deal.deal_entity_id,
                "skill_id": deal.skill_doctype,
                "skill_version": deal.effective_version,
                "source_mode": "PDF_PATH_B_FLASH",
                "gen_ai.system": "gemini_platform",
                "gen_ai.operation.name": "extract_document",
                "gen_ai.agent.name": "document_bridge_sense_a",
                "gen_ai.request.model": WORKHORSE_MODEL,
                "gen_ai.response.model": WORKHORSE_MODEL,
                "gen_ai.usage.input_tokens": in_t,
                "gen_ai.usage.output_tokens": out_t,
                "gen_ai.usage.reasoning.output_tokens": th_t,
                "finops.traffic_type": "production_inference",
            },
        ):
            pass
    return flash_in, flash_out, flash_think


def _run_fleet_day1_stage(
    deal: _FleetDealParams,
) -> tuple[str, bool, int, str, int, int]:
    if deal.use_live:
        from google.genai import types

        client = _build_genai_client(deal.genai_client)
        bank_uri = deal.pdf_uris[-1] if deal.pdf_uris else ""
        contents: list[Any] = [
            f"Reconcile prior-year debt facility {deal.wire_facility_ref} for {deal.borrower_name} "
            f"against the 28-page operating bank statement outgoing wire ({deal.wire_amount}, "
            f"memo '{deal.wire_memo}') and recommend Underwriter Overwatch action."
        ]
        if bank_uri.startswith("gs://"):
            from bridge.extraction.resolve import validate_gs_uri

            bucket, obj, mime = validate_gs_uri(bank_uri)
            contents.append(
                types.Part.from_uri(file_uri=f"gs://{bucket}/{obj}", mime_type=mime)
            )
        resp = client.models.generate_content(
            model=REASONING_MODEL,
            contents=contents,
            config=types.GenerateContentConfig(
                temperature=0.1,
                max_output_tokens=1024,
                thinking_config=types.ThinkingConfig(
                    thinking_level=types.ThinkingLevel.LOW
                ),
            ),
        )
        usage = getattr(resp, "usage_metadata", None)
        argon_in = int(getattr(usage, "prompt_token_count", 0) or 0)
        argon_out = int(getattr(usage, "candidates_token_count", 0) or 0)
        argon_think = int(getattr(usage, "thoughts_token_count", 0) or 0)
    else:
        argon_in, argon_out, argon_think = 6800, 210, 180

    with trace_step(
        "docubridge.fleet.argon_cross_doc_reconcile",
        {
            "entity_id": deal.deal_entity_id,
            "skill_id": deal.skill_doctype,
            "skill_version": "1.0.0",
            "source_mode": "PDF_PATH_B_ARGON",
            "gen_ai.system": "gemini_platform",
            "gen_ai.operation.name": "cross_document_reconcile",
            "gen_ai.agent.name": "credit_underwriting_sense_b",
            "gen_ai.request.model": REASONING_MODEL,
            "gen_ai.response.model": REASONING_MODEL,
            "gen_ai.usage.input_tokens": argon_in,
            "gen_ai.usage.output_tokens": argon_out,
            "gen_ai.usage.reasoning.output_tokens": argon_think,
            "finops.traffic_type": "conflict_escalation",
        },
    ):
        pass
    with trace_step(
        "docubridge.collab.underwriter_approve_waiver",
        {
            "entity_id": deal.deal_entity_id,
            "skill_id": deal.skill_doctype,
            "skill_version": "1.0.0",
            "hitl.review": "true",
            "finops.traffic_type": "production_inference",
        },
    ):
        pass
    return "succeeded", True, 1, "PDF_PATH_B_ARGON", argon_in, argon_out


def _run_fleet_day2_stage(
    engine: ScenarioEngine, deal: _FleetDealParams
) -> tuple[str, bool, int, str]:
    amt_dec = _parse_money(deal.wire_amount)
    ceiling_dec = _parse_money(deal.policy_ceiling_usd)
    memo_upper = deal.wire_memo.upper()
    in_policy = (
        deal.effective_version != "1.0.0"
        and amt_dec <= ceiling_dec
        and deal.wire_facility_ref.upper() in memo_upper
        and ("PAID IN FULL" in memo_upper or "FINAL PAYOFF" in memo_upper)
        and deal.case_type != "day2_out_of_policy"
    )
    if in_policy:
        return "succeeded", True, 0, "PDF_PATH_B_FLASH"
    with trace_step(
        "docubridge.collab.overwatch_policy_escalation",
        {
            "entity_id": deal.deal_entity_id,
            "skill_id": deal.skill_doctype,
            "skill_version": deal.effective_version,
            "hitl.review": "true",
            "docubridge.policy_violation": "outside_skill_policy_limits",
            "finops.traffic_type": "production_inference",
        },
    ):
        engine.inbox.create_action(
            entity_id=deal.deal_entity_id,
            title=f"Escalate Out-of-Policy Payoff Wire ({deal.wire_facility_ref} · {deal.wire_amount})",
            hint=f"Wire {deal.wire_amount} / memo '{deal.wire_memo}' exceeds {deal.skill_doctype}@{deal.effective_version} policy limits (<= ${ceiling_dec:,.2f} + exact PAID IN FULL match).",
            assigned_role="underwriter",
            target_view="v_underwriter_exposure",
            risk_level="HIGH",
            confidence_score=0.91,
            pause_for_review=True,
            outcome_id=deal.outcome_id,
        )
    return "escalated", False, 1, "PDF_PATH_B_FLASH"


def run_meridian_fleet_deal(  # noqa: PLR0913 - public fleet evaluation runner contract
    engine: ScenarioEngine,
    scenario_id: str,
    *,
    case_id: str,
    case_type: str,
    deal_entity_id: str,
    borrower_name: str,
    fnb_account: str,
    fnb_amount: str,
    pdf_uris: list[str],
    wire_amount: str,
    wire_facility_ref: str,
    wire_memo: str,
    policy_ceiling_usd: str = "100000.00",
    parent_outcome_id: str | None = None,
    mode: str = "live",
    genai_client: GenaiClientLike | None = None,
    http_client: httpx.Client | None = None,
) -> tuple[str, dict[str, Any]]:
    """Execute one real Day-1 or Day-2 commercial loan deal for `run_live_eval_fleet.py`."""
    from opentelemetry import context as otel_context

    manifest = engine.get(scenario_id)
    stage = manifest.stage
    live_cfg = dict(stage.live_extraction) if stage and stage.live_extraction else {}
    skill_doctype = str(live_cfg.get("gym_skill_doctype", manifest.doctypes[-1]))
    active_rev = engine.gym.get_active_skill_revision(skill_doctype)
    is_day1 = case_type == "day1"
    effective_version = "1.0.0" if is_day1 else active_rev.version

    owner = os.environ.get(
        "BRIDGE_APPHUB_APPLICATION_ID", "meridian-loan-consolidation"
    )
    otel_context.attach(without_outcome_baggage())
    outcome_id = start_outcome(owner=owner)
    deal = _FleetDealParams(
        case_id=case_id,
        case_type=case_type,
        deal_entity_id=deal_entity_id,
        borrower_name=borrower_name,
        pdf_uris=pdf_uris,
        wire_amount=wire_amount,
        wire_facility_ref=wire_facility_ref,
        wire_memo=wire_memo,
        policy_ceiling_usd=policy_ceiling_usd,
        skill_doctype=skill_doctype,
        effective_version=effective_version,
        outcome_id=outcome_id,
        use_live=mode == "live" and is_live_gemini_configured(genai_client),
        genai_client=genai_client,
    )

    try:
        spec = _select_counterparty(manifest, None)
        assertion_raw, cp_spiffe, _ = _fetch_counterparty_assertion(
            spec,
            _PayoffRequest(
                borrower_name=borrower_name,
                account_ref=fnb_account,
                requested_amount=fnb_amount,
            ),
            mode=mode,
            http_client=http_client,
        )
        with trace_step(
            "docubridge.fleet.a2a_path_a_payoff",
            {
                "entity_id": deal_entity_id,
                "skill_id": skill_doctype,
                "skill_version": effective_version,
                "source_mode": "A2A_PATH_A",
                "docubridge.counterparty_spiffe_id": cp_spiffe,
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": "path_a_validate_payoff_assertion",
                "gen_ai.agent.name": "document_bridge_path_a",
                "gen_ai.usage.input_tokens": 0,
                "gen_ai.usage.output_tokens": 0,
                "finops.traffic_type": "production_inference",
            },
        ):
            patha.validate_only_entry(
                assertion_raw,
                doc_id=f"doc-a2a-{case_id}",
                candidate_doctypes=list(manifest.doctypes),
                require_installed_schema=True,
            )

        flash_in, flash_out, _ = _run_fleet_flash_extractions(deal)
        argon_in, argon_out = 0, 0
        if is_day1:
            (
                outcome_status,
                ledger_locked,
                human_reviews,
                closing_mode,
                argon_in,
                argon_out,
            ) = _run_fleet_day1_stage(deal)
        else:
            outcome_status, ledger_locked, human_reviews, closing_mode = (
                _run_fleet_day2_stage(engine, deal)
            )

        emit_trace_payload_log(
            user_prompt=(
                f"Underwrite commercial consolidation deal {deal_entity_id} for {borrower_name} "
                f"(case={case_id}, stage={case_type}, skill={skill_doctype}@{effective_version})."
            ),
            retrieved_context=json.dumps(
                {
                    "a2a_fnb_account": fnb_account,
                    "a2a_fnb_amount": fnb_amount,
                    "pdf_uris": pdf_uris,
                    "wire_facility_ref": wire_facility_ref,
                    "wire_amount": wire_amount,
                    "wire_memo": wire_memo,
                    "policy_ceiling_usd": policy_ceiling_usd,
                }
            ),
            final_response=(
                f"Outcome={outcome_status}, ledger_locked={ledger_locked}, "
                f"skill_version={effective_version}, human_reviews={human_reviews}."
            ),
            apphub_application_id=owner,
        )
        close_outcome(
            outcome_status,
            subject=deal_entity_id,
            parent_id=parent_outcome_id,
            owner=owner,
            outcome_id=outcome_id,
            attributes={
                "ledger_locked": ledger_locked,
                "skill_id": skill_doctype,
                "skill_version": effective_version,
                "source_mode": closing_mode,
                "entity_id": deal_entity_id,
            },
        )
        return outcome_id, {
            "case_id": case_id,
            "case_type": case_type,
            "outcome_id": outcome_id,
            "outcome_status": outcome_status,
            "ledger_locked": ledger_locked,
            "skill_id": skill_doctype,
            "skill_version": effective_version,
            "human_reviews": human_reviews,
            "flash_input_tokens": flash_in,
            "flash_output_tokens": flash_out,
            "argon_input_tokens": argon_in,
            "argon_output_tokens": argon_out,
            "idempotency_key": uuid.uuid5(
                uuid.NAMESPACE_URL, f"{case_id}:{outcome_id}"
            ).hex,
        }
    finally:
        otel_context.attach(without_outcome_baggage())
