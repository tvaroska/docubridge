"""Zone 1–4 Intake, BigQuery Open Iceberg CDC Sync, and Interactive Demo Console routes."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import ValidationError

from bridge import patha
from bridge.agent_gym import AgentGymEngine
from bridge.doctypes import doctype_schemas
from bridge.identity import authorize_entity_access
from bridge.knowledge_catalog import CatalogRole, KnowledgeCatalog
from bridge.operational_store import OperationalStore
from bridge.operational_store.consolidation_rules import _TIER_KEYWORDS
from bridge.showcase.loader import demo_static_root
from bridge.signals import dispose_signals, signals_from_result
from bridge.telemetry.outcome import (
    close_outcome,
    current_outcome_id,
    start_outcome,
)
from bridge.user_interaction.demo_session import (
    issue_viewer_cookie,
    mutating_auth_dependency,
    read_auth_dependency,
    verified_mutating_identity,
)
from bridge.user_interaction.schemas import IngestSubmissionRequest
from bridge.user_interaction.surfaces import ingest_accepted_submission
from bridge.vault import VaultPromotionRefused, redact_personal_data
from contract.enums import Disposition, Gate
from contract.extraction import ExtractionFields, ExtractionResult
from contract.wire import LedgerEntry


def _serve_safe_demo_asset(
    subdir: str,
    filename: str,
    *,
    allowed_types: dict[str, str],
    cache_control: str | None = None,
) -> Response:
    if (
        not filename
        or "\x00" in filename
        or "\\" in filename
        or filename.startswith("/")
    ):
        raise HTTPException(status_code=400, detail="Invalid static asset path.")
    rel = Path(filename)
    if ".." in rel.parts:
        raise HTTPException(status_code=400, detail="Invalid static asset path.")
    base = (demo_static_root() / subdir).resolve()
    target = (base / rel).resolve()
    if not target.is_relative_to(base) or target == base:
        raise HTTPException(status_code=400, detail="Invalid static asset path.")
    media_type = allowed_types.get(target.suffix.lower())
    if media_type is None:
        raise HTTPException(status_code=404, detail="Unsupported static asset.")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Static asset not found.")
    headers = {"Cache-Control": cache_control} if cache_control else None
    return Response(
        content=target.read_bytes(),
        media_type=media_type,
        headers=headers,
    )


def _register_demo_static_routes(router: APIRouter) -> None:
    """Register `/demo/fonts/*` and `/demo/modules/*` static asset routes."""

    @router.get("/demo/fonts/{filename:path}")
    def get_demo_font_asset(filename: str) -> Response:
        """Serve bundled offline font CSS and WOFF2 assets with strict path containment."""
        is_binary_font = filename.lower().endswith((".woff2", ".woff"))
        return _serve_safe_demo_asset(
            "fonts",
            filename,
            allowed_types={
                ".css": "text/css; charset=utf-8",
                ".woff2": "font/woff2",
                ".woff": "font/woff",
            },
            cache_control=(
                "public, max-age=31536000, immutable" if is_binary_font else None
            ),
        )

    @router.get("/demo/modules/{filename:path}")
    def get_demo_module_asset(filename: str) -> Response:
        """Serve modular Enterprise Showcase ES module scripts with strict path containment."""
        return _serve_safe_demo_asset(
            "modules",
            filename,
            allowed_types={
                ".js": "application/javascript; charset=utf-8",
                ".mjs": "application/javascript; charset=utf-8",
            },
        )


def _register_demo_console_routes(router: APIRouter) -> None:
    @router.api_route("/demo", methods=["GET", "HEAD"], response_class=HTMLResponse)
    @router.api_route("/console", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def get_interactive_enterprise_console(
        request: Request,
        domain: str | None = None,
    ) -> HTMLResponse:
        """Serve the 5-scene interactive Enterprise Showcase HTML console (/demo and /console)."""
        demo_path = demo_static_root() / "enterprise-demo.html"
        if not demo_path.is_file():
            raise HTTPException(
                status_code=404,
                detail="Interactive console (enterprise-demo.html) not found.",
            )
        html_text = demo_path.read_text(encoding="utf-8")
        chosen_domain = (
            (domain or os.environ.get("BRIDGE_DEFAULT_DEMO_DOMAIN") or "")
            .strip()
            .lower()
        )
        if chosen_domain in ("banking", "mortgage", "insurance"):
            inject_script = (
                f'<script>window.DEFAULT_DEMO_DOMAIN = "{chosen_domain}";</script>\n'
            )
            if "</head>" in html_text:
                html_text = html_text.replace("</head>", f"{inject_script}</head>", 1)
            else:
                html_text = inject_script + html_text
        resp = HTMLResponse(content=html_text)
        issue_viewer_cookie(request, resp)
        return resp

    @router.get("/demo/enterprise-demo.css")
    def get_interactive_enterprise_console_css() -> Response:
        """Serve the modular stylesheet for the Enterprise Showcase console."""
        css_path = demo_static_root() / "enterprise-demo.css"
        if not css_path.is_file():
            raise HTTPException(
                status_code=404, detail="Stylesheet (enterprise-demo.css) not found."
            )
        return Response(
            content=css_path.read_text(encoding="utf-8"),
            media_type="text/css; charset=utf-8",
        )

    @router.get("/demo/enterprise-demo.js")
    def get_interactive_enterprise_console_js() -> Response:
        """Serve the modular JavaScript controller for the Enterprise Showcase console."""
        js_path = demo_static_root() / "enterprise-demo.js"
        if not js_path.is_file():
            raise HTTPException(
                status_code=404, detail="Script (enterprise-demo.js) not found."
            )
        return Response(
            content=js_path.read_text(encoding="utf-8"),
            media_type="application/javascript; charset=utf-8",
        )

    _register_demo_static_routes(router)


def _build_parked_intake_response(
    entry: LedgerEntry, *, outcome_id: str, entity_id: str
) -> dict[str, Any]:
    raw_fields = dict(entry.key_fields)
    msg_sentinel = "__bridge_parked_message__"
    if entry.message:
        raw_fields[msg_sentinel] = entry.message
    sanitized, _ = redact_personal_data(
        ExtractionResult(
            fields=ExtractionFields(
                doctype=entry.doctype,
                issuer=entry.issuer,
                key_fields=raw_fields,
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
    sanitized_fields = dict(sanitized.fields.key_fields)
    scrubbed_message = (
        sanitized_fields.pop(msg_sentinel, entry.message)
        if entry.message
        else entry.message
    )
    parked_entry = entry.model_copy(
        update={
            "key_fields": sanitized_fields,
            "tables": dict(sanitized.fields.tables),
            "source_anchors": dict(sanitized.fields.source_anchors),
            "message": scrubbed_message,
        }
    )
    if parked_entry.disposition is Disposition.rejected:
        close_outcome("failed", subject=entity_id, outcome_id=outcome_id)
    return {
        "outcome_id": outcome_id,
        "disposition": parked_entry.disposition.value,
        "redacted_fields": dict(parked_entry.key_fields),
        "applied_extraction_hints": [],
        "entry": parked_entry.model_dump(mode="json"),
        "vault_record": None,
        "vault_promoted": False,
        "facts": [],
        "conflicts": [],
        "lineage_traces": [],
    }


_MAX_INTAKE_DOCUMENT_BYTES = 25 * 1024 * 1024
_MAX_INTAKE_BASE64_CHARS = (_MAX_INTAKE_DOCUMENT_BYTES * 4) // 3 + 1024
_EXTERNAL_INTAKE_ROLES = frozenset({"client", "carrier"})


def _registered_intake_doctypes(
    catalog: KnowledgeCatalog, schemas: dict[str, dict[str, Any]]
) -> list[str]:
    allowed: set[str] = set(schemas)
    active_rev = catalog.get_active_ontology_revision()
    for spec in active_rev.entities.values():
        allowed.add(spec.entity_id)
        allowed.update(spec.aliases)
    if active_rev.entities:
        for _prio, _label, keywords in _TIER_KEYWORDS:
            allowed.update(keywords)
        allowed.update({"submission", "claim"})
    return sorted(allowed)


def _decode_or_synthesize_intake_bytes(
    body: IngestSubmissionRequest, candidate_result: ExtractionResult
) -> tuple[bytes, str, str]:
    if body.content_base64 is not None:
        import base64
        import binascii

        if len(body.content_base64) > _MAX_INTAKE_BASE64_CHARS:
            raise HTTPException(
                status_code=413,
                detail="Submitted document exceeds 25 MiB intake limit.",
            )
        try:
            raw_bytes = base64.b64decode(body.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid content_base64 payload: {exc}",
            ) from exc
        if not raw_bytes:
            raise HTTPException(
                status_code=422,
                detail="content_base64 decoded to empty bytes",
            )
        if len(raw_bytes) > _MAX_INTAKE_DOCUMENT_BYTES:
            raise HTTPException(
                status_code=413,
                detail="Submitted document exceeds 25 MiB intake limit.",
            )
        return raw_bytes, (body.filename or f"{body.doc_id}.pdf"), "application/pdf"

    import json

    msg_sentinel = "__bridge_intake_summary__"
    fields_with_summary = dict(candidate_result.fields.key_fields)
    if body.summary:
        fields_with_summary[msg_sentinel] = body.summary
    scrubbed_res, _ = redact_personal_data(
        candidate_result.model_copy(
            update={
                "fields": candidate_result.fields.model_copy(
                    update={"key_fields": fields_with_summary}
                )
            }
        )
    )
    scrubbed_fields = dict(scrubbed_res.fields.key_fields)
    scrubbed_summary = (
        scrubbed_fields.pop(msg_sentinel, body.summary)
        if body.summary
        else body.summary
    )
    scrubbed_payload = body.model_dump(mode="json", exclude={"content_base64"})
    scrubbed_payload["key_fields"] = scrubbed_fields
    scrubbed_payload["source_anchors"] = {
        k: v.model_dump(mode="json")
        for k, v in scrubbed_res.fields.source_anchors.items()
    }
    scrubbed_payload["summary"] = scrubbed_summary
    return (
        json.dumps(scrubbed_payload, sort_keys=True).encode("utf-8"),
        (body.filename or f"{body.doc_id}.json"),
        "application/json",
    )


def _resolve_intake_disposition(
    status: str,
    *,
    is_external: bool,
    verdict_disp: Disposition,
    verdict_gate: Gate,
    verdict_reason: str | None,
) -> tuple[Disposition, Gate, str | None]:
    if status == "rejected":
        return Disposition.rejected, Gate.unsupported, "caller_rejected"
    if status in ("parked", "pending"):
        if verdict_disp is Disposition.rejected and is_external:
            return Disposition.rejected, verdict_gate, verdict_reason
        reason = verdict_reason if verdict_disp is not Disposition.accepted else None
        return Disposition.pending, Gate.hitl_review, reason
    if verdict_disp is not Disposition.accepted:
        return verdict_disp, verdict_gate, verdict_reason
    return Disposition.accepted, Gate.auto_approve, None


def _build_intake_candidate_and_entry(
    body: IngestSubmissionRequest,
    *,
    catalog: KnowledgeCatalog,
    is_external: bool,
    rec_at: datetime,
) -> tuple[ExtractionResult, LedgerEntry, bool]:
    raw_fields = {k: str(v) for k, v in body.key_fields.items()}
    candidate_result = ExtractionResult(
        fields=ExtractionFields(
            doctype=body.doctype,
            issuer=body.issuer,
            key_fields=raw_fields,
            source_anchors=body.source_anchors,
        ),
        legible=True,
        overall_confidence=body.confidence,
    )
    schemas = doctype_schemas()
    if is_external:
        try:
            patha.validate_assertion(candidate_result, schemas=schemas)
        except ValidationError as exc:
            rejected = LedgerEntry(
                doc_id=body.doc_id,
                doctype=body.doctype,
                issuer=body.issuer,
                disposition=Disposition.rejected,
                gate=Gate.unsupported,
                reason_code="schema_invalid",
                overall_confidence=body.confidence,
                message=(
                    "The structured intake submission failed schema validation "
                    f"and was rejected before disposition: {exc.error_count()} error(s)."
                ),
                key_fields=raw_fields,
                source_anchors=body.source_anchors,
                recorded_at=rec_at,
                effective_from=body.effective_from,
            )
            return candidate_result, rejected, True

    registered_doctypes = _registered_intake_doctypes(catalog, schemas)
    gate_verdict = dispose_signals(
        signals_from_result(
            candidate_result,
            candidate_doctypes=registered_doctypes,
            as_of=rec_at.date(),
        )
    )
    disp, gate, reason_code = _resolve_intake_disposition(
        body.status,
        is_external=is_external,
        verdict_disp=gate_verdict.disposition,
        verdict_gate=gate_verdict.gate,
        verdict_reason=gate_verdict.reason_code,
    )
    entry = LedgerEntry(
        doc_id=body.doc_id,
        doctype=body.doctype,
        issuer=body.issuer,
        disposition=disp,
        gate=gate,
        reason_code=reason_code,
        overall_confidence=body.confidence,
        message=body.summary,
        key_fields=raw_fields,
        source_anchors=body.source_anchors,
        recorded_at=rec_at,
        effective_from=body.effective_from,
    )
    return candidate_result, entry, False


def register_intake_and_demo_routes(  # noqa: PLR0913 - public FastAPI route registrar
    router: APIRouter,
    *,
    store: OperationalStore,
    catalog: KnowledgeCatalog,
    gym: AgentGymEngine,
    principal_roles: dict[str, CatalogRole] | None,
    require_auth: bool,
) -> None:
    """Register intake, BigQuery CDC sync, and interactive demo routes onto ``router``."""

    ingest_auth = mutating_auth_dependency(
        default_role="underwriter",
        principal_roles=principal_roles,
        require_auth=require_auth,
        allow_external_roles=True,
    )

    @router.post("/v1/intake/ingest", dependencies=[ingest_auth])
    def ingest_submission_endpoint(
        request: Request,
        body: IngestSubmissionRequest,
        role: CatalogRole | None = None,
    ) -> dict[str, Any]:
        """Ingest a document submission across WORM Vault, Operational Store, Knowledge Catalog, and Agent Gym."""
        del role
        compound = verified_mutating_identity(request)
        try:
            authorize_entity_access(compound.user, body.entity_id)
            outcome_id = current_outcome_id() or start_outcome(
                owner=compound.user.subject
            )
            is_external = compound.user.role in _EXTERNAL_INTAKE_ROLES
            rec_at = (
                datetime.now(UTC)
                if is_external
                else (body.recorded_at or datetime.now(UTC))
            )
            candidate_result, entry, schema_failed = _build_intake_candidate_and_entry(
                body,
                catalog=catalog,
                is_external=is_external,
                rec_at=rec_at,
            )
            if schema_failed:
                return _build_parked_intake_response(
                    entry, outcome_id=outcome_id, entity_id=body.entity_id
                )
            raw_bytes, resolved_filename, resolved_mime = (
                _decode_or_synthesize_intake_bytes(body, candidate_result)
            )
            try:
                res = ingest_accepted_submission(
                    entry,
                    entity_id=body.entity_id,
                    context_id=body.context_id,
                    raw_document_bytes=raw_bytes,
                    filename=resolved_filename,
                    mime_type=resolved_mime,
                    version=body.version,
                    source_mode="CUSTOM_WEB_PORTAL",
                    operational_store=store,
                    knowledge_catalog=catalog,
                    agent_gym=gym,
                    recorded_at=rec_at,
                    effective_from=body.effective_from,
                )
            except VaultPromotionRefused:
                return _build_parked_intake_response(
                    entry, outcome_id=outcome_id, entity_id=body.entity_id
                )
            if res.entry.disposition is Disposition.accepted:
                close_outcome(
                    "succeeded",
                    subject=body.entity_id,
                    outcome_id=outcome_id,
                )
            elif res.entry.disposition is Disposition.rejected:
                close_outcome(
                    "failed",
                    subject=body.entity_id,
                    outcome_id=outcome_id,
                )
            return {
                "outcome_id": outcome_id,
                "disposition": res.entry.disposition.value,
                "redacted_fields": dict(res.entry.key_fields),
                "applied_extraction_hints": list(res.applied_extraction_hints),
                "entry": res.entry.model_dump(mode="json"),
                "vault_record": res.vault_record.model_dump(mode="json"),
                "facts": [f.model_dump(mode="json") for f in res.facts],
                "conflicts": [c.model_dump(mode="json") for c in res.conflicts],
                "lineage_traces": [
                    t.model_dump(mode="json") for t in res.lineage_traces
                ],
            }
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    sync_read_deps = [
        read_auth_dependency(
            default_role="broker",
            principal_roles=principal_roles,
            require_auth=require_auth,
            allow_external_roles=False,
        )
    ]

    @router.get("/v1/bigquery/sync", dependencies=sync_read_deps)
    def get_bigquery_iceberg_sync_endpoint(
        entity_id: str | None = None,
        since_recorded_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Export an incremental watermarked BigQuery Open Iceberg CDC sync batch."""
        batch = store.export_bigquery_sync_batch(
            entity_id=entity_id,
            since_recorded_at=since_recorded_at,
        )
        return batch.model_dump(mode="json")

    _register_demo_console_routes(router)
