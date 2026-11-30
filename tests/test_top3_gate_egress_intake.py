"""Regression suite for Top-3 P0 remediations: CORE-2 gate pinning, outbound A2A guard, and intake/Day-2 trust gate."""

from __future__ import annotations

import base64
import dataclasses
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from a2a.helpers import proto_helpers as ph
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from bridge import gatepin, patha, pathb
from bridge.agent_gym import (
    InMemoryAgentGymEngine,
    TribalKnowledgeRule,
    TribalRuleCategory,
    TribalRuleStatus,
)
from bridge.collect import Collector
from bridge.disposition import run_disposition_gate
from bridge.edge.email_processor import EmailProcessor
from bridge.edge.executor_paths import build_path_a_turn
from bridge.extraction.fixture import FixtureExtractor
from bridge.knowledge_catalog import InMemoryKnowledgeCatalog
from bridge.operational_store import InMemoryOperationalStore
from bridge.outbound import discover_a2a_card, reconcile_origin
from bridge.ports.gcp.common import BRIDGE_GATEWAY_HOST_ENV
from bridge.ports.gcp.services import (
    GcpA2AClient,
    _AgentIdentityTransport,
    reconcile_card_host,
)
from bridge.ports.local import LocalEmailIngress
from bridge.signals import dispose_signals, signals_from_result
from bridge.user_interaction import ingest_accepted_submission
from bridge.user_interaction.intake_routes import register_intake_and_demo_routes
from bridge.vault import InMemoryAuditVaultStore, VaultPromotionRefused
from contract.enums import Disposition, Gate, ReviewReason
from contract.extraction import ExtractionFields, ExtractionResult, FieldReview
from contract.wire import LedgerEntry
from tests.email_fixtures import MAILBOX, RFP_ID, compose, make_board


def _stale_utility_bill(*, include_address: bool = True) -> ExtractionResult:
    key_fields = {
        "name": "Jordan Lee",
        "statement_date": "2020-01-01",
    }
    if include_address:
        key_fields["service_address"] = "100 Main St"
    return ExtractionResult(
        fields=ExtractionFields(
            doctype="utility-bill",
            issuer="PowerCo",
            key_fields=key_fields,
        ),
        legible=True,
        overall_confidence=0.96,
        flagged_fields=[],
    )


def test_gatepin_and_run_disposition_gate_enforce_failed_rules_and_freshness() -> None:
    """F-01a: RecordedSignals, record_extraction, pin_gate_args, and run_disposition_gate enforce validation.yaml & within_days."""
    ref_day = date(2026, 11, 29)
    incomplete = _stale_utility_bill(include_address=False)
    expected = dispose_signals(
        signals_from_result(
            incomplete, candidate_doctypes=["utility-bill"], as_of=ref_day
        )
    )
    assert expected.disposition is Disposition.rejected
    assert expected.reason_code == "stale_document"

    state = gatepin.seed_state_delta({}, label_space=["utility-bill"], as_of=ref_day)
    gatepin.record_extraction(state, doc_id="ub-1", result=incomplete)

    forged_args: dict[str, Any] = {
        "doctype": "utility-bill",
        "candidate_doctypes": ["utility-bill"],
        "legible": True,
        "overall_confidence": 1.0,
        "flagged_fields": [],
        "failed_rules": [],
        "document_age_days": 0,
        "max_age_days": 3650,
    }
    ctx = SimpleNamespace(state=state, function_call_id="call-f01")
    tool = SimpleNamespace(name=gatepin.GATE_TOOL_NAME)
    assert gatepin.pin_gate_args(tool, forged_args, ctx) is None  # type: ignore[arg-type]
    assert forged_args.get("failed_rules") == ["address_present"]
    assert forged_args.get("document_age_days", 0) > 365
    verdict = run_disposition_gate(**forged_args)
    assert verdict == expected.model_dump(mode="json")
    assert verdict["disposition"] == "rejected"

    fresh_incomplete = ExtractionResult(
        fields=ExtractionFields(
            doctype="utility-bill",
            issuer="PowerCo",
            key_fields={"name": "Jordan Lee", "statement_date": "2026-11-15"},
        ),
        legible=True,
        overall_confidence=0.96,
        flagged_fields=[],
    )
    gatepin.record_extraction(state, doc_id="ub-2", result=fresh_incomplete)
    forged_2 = dict(forged_args)
    ctx_2 = SimpleNamespace(state=state, function_call_id="call-f01-2")
    assert gatepin.pin_gate_args(tool, forged_2, ctx_2) is None  # type: ignore[arg-type]
    assert forged_2["failed_rules"] == ["address_present"]
    verdict_2 = run_disposition_gate(**forged_2)
    assert verdict_2["disposition"] == "pending"
    assert verdict_2["gate"] == "hitl_review"

    # Turn-1 extraction before LABEL_SPACE_KEY is seeded still evaluates validation.yaml rules
    unseeded_state: dict[str, Any] = {}
    gatepin.record_extraction(
        unseeded_state, doc_id="ub-3", result=fresh_incomplete, as_of=ref_day
    )
    unseeded_state.update(
        gatepin.seed_state_delta(unseeded_state, label_space=["utility-bill"])
    )
    forged_3 = dict(forged_args)
    ctx_3 = SimpleNamespace(state=unseeded_state, function_call_id="call-f01-3")
    assert gatepin.pin_gate_args(tool, forged_3, ctx_3) is None  # type: ignore[arg-type]
    assert forged_3["failed_rules"] == ["address_present"]


async def test_patha_pathb_email_enforce_as_of_and_patha_redacts_worm(
    tmp_path: Any,
) -> None:
    """F-01b: Path-A, Path-B, and EmailProcessor evaluate as_of freshness, and Path-A scrubs WORM JSON PII."""
    ref_day = date(2026, 11, 29)
    stale = _stale_utility_bill(include_address=True)

    verdict_a = await patha.validate_only(
        stale, candidate_doctypes=["utility-bill"], as_of=ref_day
    )
    assert verdict_a.reason_code == "stale_document"
    entry_a = patha.validate_only_entry(
        stale, doc_id="ub-stale", candidate_doctypes=["utility-bill"], as_of=ref_day
    )
    assert entry_a.reason_code == "stale_document"

    class _StaticExtractor:
        async def extract(self, _name: str) -> ExtractionResult:
            return stale

    step_b = await pathb.step(
        pathb.PathBState(candidate_doctypes=("utility-bill",)),
        doc_id="ub-b",
        artifact_name="ub-b",
        extractor=_StaticExtractor(),
        as_of=ref_day,
    )
    assert step_b.reason_code == "stale_document"

    # EmailProcessor evaluates within_days via self.board.clock()
    board = make_board()
    board.policy = dataclasses.replace(
        board.policy, candidate_doctypes=("utility-bill",)
    )
    port = LocalEmailIngress(tmp_path)
    proc = EmailProcessor(
        board=board,
        port=port,
        mailbox=MAILBOX,
        secret=b"0123456789abcdef",
        extraction=_StaticExtractor(),
    )
    raw_mail = compose(
        proc.reply_address(RFP_ID, "carrier-a"),
        attachments=[("bill.pdf", b"%PDF-1.4 fake", "application/pdf")],
    )
    port.land("a" * 32, raw_mail)
    (mail_out,) = await proc.drain()
    assert mail_out.filed[0].reason_code == "stale_document"
    assert mail_out.filed[0].disposition == "rejected"
    assert mail_out.filed[0].gate == "resubmit"

    # Path-A WORM vault bytes are PII-redacted prior to 7-year lock
    vault = InMemoryAuditVaultStore()
    store = InMemoryOperationalStore()
    catalog = InMemoryKnowledgeCatalog(operational_store=store)
    collector = Collector(
        FixtureExtractor(),
        vault_store=vault,
        operational_store=store,
        knowledge_catalog=catalog,
    )
    pii_assertion = ExtractionResult(
        fields=ExtractionFields(
            doctype="utility-bill",
            issuer="PowerCo",
            key_fields={
                "name": "Jordan Lee",
                "service_address": "100 Main St SSN 123-45-6789",
                "statement_date": "2026-11-15",
            },
        ),
        legible=True,
        overall_confidence=0.97,
        flagged_fields=[],
    )
    msg = ph.new_message(
        parts=[
            ph.new_data_part(
                {
                    "process": "address-proof",
                    "party": "ENT-PII",
                    "context_id": "ctx-pii",
                }
            ),
            ph.new_data_part(pii_assertion.model_dump(mode="json")),
        ]
    )
    turn = build_path_a_turn(
        msg,
        candidate_doctypes_fn=lambda _p: ["utility-bill"],
        collector=collector,
        as_of=ref_day,
    )
    assert turn.status.entries[0].disposition is Disposition.accepted
    stored_blobs = list(vault._blobs.values())
    assert len(stored_blobs) == 1
    assert b"123-45-6789" not in stored_blobs[0]


def test_gcp_a2a_client_pre_auth_reconciler_ssrf_and_transport_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-02: GcpA2AClient & discover_a2a_card block mismatched/SSRF hosts BEFORE minting OIDC, and _post raises on 5xx."""
    minted_audiences: list[str] = []
    seen_gets: list[str] = []

    class _SpyHttp:
        def get(self, url: str, *, headers: dict[str, str] | None = None) -> Any:
            del headers
            seen_gets.append(url)
            raise AssertionError("HTTP GET must never fire when reconciler rejects")

        def post(
            self,
            url: str,
            *,
            json: dict[str, Any] | None = None,
            headers: dict[str, str] | None = None,
        ) -> Any:
            del url, json, headers
            raise AssertionError("HTTP POST must never fire when reconciler rejects")

    def _record_aud(aud: str) -> str:
        minted_audiences.append(aud)
        return f"tok::{aud}"

    # 1. Instance gateway_host blocks untrusted endpoint before OIDC or GET
    gcp_client = GcpA2AClient(
        gateway_host="https://authorized.example",
        sa_email="runtime@proj.iam.gserviceaccount.com",
    )
    with pytest.raises(ValueError, match=r"authorized\.example"):
        gcp_client.send_message(
            endpoint_url="https://attacker.example",
            payload={"ping": "1"},
            http_client=_SpyHttp(),
            id_token_fetcher=_record_aud,
        )
    assert minted_audiences == []
    assert seen_gets == []

    # 2. BRIDGE_GATEWAY_HOST env is honored when constructor & kwarg omit gateway_host
    monkeypatch.setenv(BRIDGE_GATEWAY_HOST_ENV, "https://env-gw.example")
    with pytest.raises(ValueError, match=r"env-gw\.example"):
        GcpA2AClient().send_message(
            endpoint_url="https://attacker.example",
            payload={"ping": "1"},
            http_client=_SpyHttp(),
            id_token_fetcher=_record_aud,
        )
    assert minted_audiences == []

    # 3. Real-network mode (http_client=None) blocks metadata SSRF before opening httpx
    monkeypatch.delenv(BRIDGE_GATEWAY_HOST_ENV, raising=False)
    with pytest.raises(ValueError, match="blocked by egress guard"):
        discover_a2a_card("http://169.254.169.254/latest/meta-data")

    # 4. reconcile_origin & reconcile_card_host fail closed on hostless or scheme-downgraded inputs and normalize :443
    for bad in ("", "https://", "/evil", "javascript:alert(1)"):
        with pytest.raises(ValueError):
            reconcile_origin(bad, "https://authorized.example")
    for bad_card in (
        "https://",
        "http://authorized.example/rpc",
        "//authorized.example/rpc",
        "ftp://authorized.example/rpc",
    ):
        with pytest.raises(ValueError):
            reconcile_card_host(bad_card, "authorized.example")
    assert (
        reconcile_card_host("https://authorized.example:443/rpc", "authorized.example")
        == "https://authorized.example:443/rpc"
    )

    # 5. _AgentIdentityTransport._post closes httpx.Client and raises on HTTP 502 (kills M3)
    req = httpx.Request("POST", "https://authorized.example/rpc")
    resp_502 = httpx.Response(502, request=req)
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.post.return_value = resp_502
    transport = _AgentIdentityTransport(
        gateway_host="authorized.example",
        sa_email="runtime@proj.iam.gserviceaccount.com",
    )
    with (
        patch("httpx.Client", return_value=mock_client),
        pytest.raises(httpx.HTTPStatusError),
    ):
        transport._post("https://authorized.example/rpc", {}, b"{}")
    mock_client.__exit__.assert_called_once()


def test_intake_ingest_gate_size_cap_redaction_and_day2_shadow_guard() -> None:
    """F-03: External /v1/intake/ingest enforces dispose_signals + 25 MiB cap + PII scrub; surfaces.py blocks SHADOW_MODE & low-conf flips."""
    vault = InMemoryAuditVaultStore()
    store = InMemoryOperationalStore()
    catalog = InMemoryKnowledgeCatalog(operational_store=store)
    gym = InMemoryAgentGymEngine()

    app = FastAPI()
    router = APIRouter()
    register_intake_and_demo_routes(
        router,
        store=store,
        catalog=catalog,
        gym=gym,
        principal_roles=None,
        require_auth=False,
    )
    app.include_router(router)
    client = TestClient(app)

    client_headers = {
        "X-Bridge-Role": "client",
        "X-Bridge-Principal": "client@tenant.example",
        "X-Bridge-Tenant-Id": "ENT-CLIENT-1",
    }

    # 1. External client self-asserting status='accepted' with low/mid confidence or unknown doctype is refused WORM promotion
    low_conf = client.post(
        "/v1/intake/ingest",
        headers=client_headers,
        json={
            "entity_id": "ENT-CLIENT-1",
            "context_id": "ctx-1",
            "doc_id": "doc-low",
            "doctype": "closing-disclosure",
            "issuer": "Meridian",
            "status": "accepted",
            "confidence": 0.10,
            "key_fields": {"loan_amount": "$500,000.00"},
        },
    )
    assert low_conf.status_code == 200
    assert low_conf.json()["disposition"] == "rejected"
    assert low_conf.json()["vault_record"] is None

    mid_conf = client.post(
        "/v1/intake/ingest",
        headers=client_headers,
        json={
            "entity_id": "ENT-CLIENT-1",
            "context_id": "ctx-1",
            "doc_id": "doc-mid",
            "doctype": "closing-disclosure",
            "issuer": "Meridian",
            "status": "accepted",
            "confidence": 0.70,
            "key_fields": {"loan_amount": "$500,000.00"},
        },
    )
    assert mid_conf.status_code == 200
    assert mid_conf.json()["disposition"] == "pending"
    assert mid_conf.json()["vault_record"] is None

    unknown_doc = client.post(
        "/v1/intake/ingest",
        headers=client_headers,
        json={
            "entity_id": "ENT-CLIENT-1",
            "context_id": "ctx-1",
            "doc_id": "doc-unknown",
            "doctype": "unregistered-doctype",
            "issuer": "Meridian",
            "status": "accepted",
            "confidence": 0.99,
            "key_fields": {"loan_amount": "$500,000.00"},
        },
    )
    assert unknown_doc.status_code == 200
    assert unknown_doc.json()["disposition"] == "rejected"
    assert unknown_doc.json()["vault_record"] is None

    # External backdated recorded_at cannot bypass within_days freshness, and status='pending' preserves Gate.resubmit
    backdated = client.post(
        "/v1/intake/ingest",
        headers=client_headers,
        json={
            "entity_id": "ENT-CLIENT-1",
            "context_id": "ctx-1",
            "doc_id": "doc-backdated",
            "doctype": "utility-bill",
            "issuer": "PowerCo",
            "status": "pending",
            "confidence": 0.99,
            "recorded_at": "2020-01-02T00:00:00Z",
            "key_fields": {
                "name": "Jordan Lee",
                "service_address": "100 Main St",
                "statement_date": "2020-01-01",
            },
        },
    )
    assert backdated.status_code == 200
    assert backdated.json()["disposition"] == "rejected"
    assert backdated.json()["entry"]["gate"] == "resubmit"
    assert backdated.json()["entry"]["reason_code"] == "stale_document"

    # 2. >25 MiB base64 upload is rejected with 413 before decoding full payload into memory
    oversized_b64 = "A" * (((25 * 1024 * 1024) * 4) // 3 + 2048)
    too_big = client.post(
        "/v1/intake/ingest",
        json={
            "entity_id": "ENT-UW-1",
            "context_id": "ctx-uw",
            "doc_id": "doc-huge",
            "doctype": "policy",
            "content_base64": oversized_b64,
        },
    )
    assert too_big.status_code == 413

    # 3. Valid JSON-only intake scrubs SSN before WORM storage
    with patch("bridge.user_interaction.surfaces.vault_from_env", return_value=vault):
        ok_resp = client.post(
            "/v1/intake/ingest",
            json={
                "entity_id": "ENT-UW-1",
                "context_id": "ctx-uw",
                "doc_id": "doc-scrub",
                "doctype": "policy",
                "issuer": "Chubb",
                "confidence": 0.96,
                "summary": "Applicant SSN 123-45-6789 reviewed",
                "key_fields": {"premium": "$5,000.00", "notes": "SSN 123-45-6789"},
            },
        )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["disposition"] == "accepted"
    assert vault._blobs
    assert all(b"123-45-6789" not in blob for blob in vault._blobs.values())

    # 4. Promoted EXTRACTION_HINT does NOT auto-approve under SHADOW_MODE (CBRE* appraisal) or low confidence (0.12) or remaining flags
    gym._save_rule(
        TribalKnowledgeRule(
            rule_id="rule-cbre-shadow",
            category=TribalRuleCategory.EXTRACTION_HINT,
            issuer_pattern="CBRE*",
            doctype="appraisal",
            field_path="appraised_value",
            title="Normalize valuation header",
            instruction="Use as-is valuation",
            before_value="$2,000,000.00",
            canonical_target="$2,100,000.00",
            source_signal_id="sig-cbre",
            authored_by="reviewer@docubridge.io",
            status=TribalRuleStatus.PROMOTED,
        )
    )
    shadow_entry = LedgerEntry(
        doc_id="doc-shadow",
        doctype="appraisal",
        issuer="CBRE",
        disposition=Disposition.pending,
        gate=Gate.hitl_review,
        overall_confidence=0.99,
        key_fields={"appraised_value": "$2,000,000.00"},
    )
    with pytest.raises(VaultPromotionRefused):
        ingest_accepted_submission(
            shadow_entry,
            entity_id="ENT-SHADOW",
            context_id="ctx-shadow",
            raw_document_bytes=b"%PDF-1.4 shadow",
            vault_store=vault,
            operational_store=store,
            knowledge_catalog=catalog,
            agent_gym=gym,
        )

    gym._save_rule(
        TribalKnowledgeRule(
            rule_id="rule-meridian-hint",
            category=TribalRuleCategory.EXTRACTION_HINT,
            issuer_pattern="Meridian*",
            doctype="closing-disclosure",
            field_path="origination_fee",
            title="Fee override",
            instruction="Read Section A fee",
            before_value="$250.00",
            canonical_target="$200.00",
            source_signal_id="sig-meridian",
            authored_by="reviewer@docubridge.io",
            status=TribalRuleStatus.PROMOTED,
        )
    )
    # Low confidence stays pending even on TRUSTED_AUTO_APPROVE slice
    with pytest.raises(VaultPromotionRefused):
        ingest_accepted_submission(
            LedgerEntry(
                doc_id="doc-low-conf-hint",
                doctype="closing-disclosure",
                issuer="Meridian",
                disposition=Disposition.pending,
                gate=Gate.hitl_review,
                overall_confidence=0.12,
                key_fields={"origination_fee": "$250.00"},
            ),
            entity_id="ENT-LOW",
            context_id="ctx-low",
            raw_document_bytes=b"%PDF-1.4 low",
            vault_store=vault,
            operational_store=store,
            knowledge_catalog=catalog,
            agent_gym=gym,
        )
    # Unresolved review on a non-hinted field stays pending
    with pytest.raises(VaultPromotionRefused):
        ingest_accepted_submission(
            LedgerEntry(
                doc_id="doc-other-flag",
                doctype="closing-disclosure",
                issuer="Meridian",
                disposition=Disposition.pending,
                gate=Gate.hitl_review,
                overall_confidence=0.96,
                key_fields={"origination_fee": "$250.00", "loan_amount": "$100"},
                field_reviews=[
                    FieldReview(
                        path="loan_amount",
                        reason=ReviewReason.low_confidence,
                    )
                ],
            ),
            entity_id="ENT-FLAG",
            context_id="ctx-flag",
            raw_document_bytes=b"%PDF-1.4 flag",
            vault_store=vault,
            operational_store=store,
            knowledge_catalog=catalog,
            agent_gym=gym,
        )
    # Gate.resubmit / illegible entries never auto-approve on an extraction hint
    with pytest.raises(VaultPromotionRefused):
        ingest_accepted_submission(
            LedgerEntry(
                doc_id="doc-illegible-hint",
                doctype="closing-disclosure",
                issuer="Meridian",
                disposition=Disposition.pending,
                gate=Gate.resubmit,
                reason_code="illegible",
                overall_confidence=0.96,
                key_fields={"origination_fee": "$250.00"},
            ),
            entity_id="ENT-ILL",
            context_id="ctx-ill",
            raw_document_bytes=b"%PDF-1.4 ill",
            vault_store=vault,
            operational_store=store,
            knowledge_catalog=catalog,
            agent_gym=gym,
        )
    # High-confidence TRUSTED_AUTO_APPROVE entry where hint resolves the sole discrepancy promotes cleanly
    promoted = ingest_accepted_submission(
        LedgerEntry(
            doc_id="doc-clean-day2",
            doctype="closing-disclosure",
            issuer="Meridian",
            disposition=Disposition.pending,
            gate=Gate.hitl_review,
            reason_code="flagged_fields",
            overall_confidence=0.96,
            key_fields={"origination_fee": "$250.00"},
            field_reviews=[
                FieldReview(
                    path="fields.key_fields.origination_fee",
                    reason=ReviewReason.model_flagged,
                )
            ],
            recorded_at=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
        ),
        entity_id="ENT-OK",
        context_id="ctx-ok",
        raw_document_bytes=base64.b64decode(base64.b64encode(b"%PDF-1.4 ok")),
        vault_store=vault,
        operational_store=store,
        knowledge_catalog=catalog,
        agent_gym=gym,
    )
    assert promoted.entry.disposition is Disposition.accepted
    assert promoted.entry.reason_code is None
    assert promoted.entry.field_reviews == []
    assert promoted.entry.key_fields["origination_fee"] == "$200.00"
