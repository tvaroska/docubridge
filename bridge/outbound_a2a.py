"""Canonical A2A v1.0 HTTP JSON-RPC SendMessage discovery, egress validation, and retry helpers."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol
from urllib.parse import urljoin, urlparse

from bridge import netguard

A2A_PROTOCOL_VERSION = "1.0"
A2A_CARD_WELL_KNOWN_PATH = "/.well-known/agent-card.json"
_OUTBOUND_ALLOWLIST_ENVS = ("BRIDGE_PUSH_ALLOWLIST", "BRIDGE_FETCH_ALLOWLIST")
TRANSIENT_HTTP_STATUSES = frozenset({502, 503, 504})


def _outbound_allowlist(extra_hosts: frozenset[str] = frozenset()) -> frozenset[str]:
    allowed = set(extra_hosts)
    for env_name in _OUTBOUND_ALLOWLIST_ENVS:
        allowed.update(netguard.allowlist_from_env(env_name))
    return frozenset(h for h in allowed if h)


def _require_outbound_url_allowed(
    url: str, *, extra_hosts: frozenset[str] = frozenset()
) -> None:
    ok, reason = netguard.url_allowed(
        url, allowlist=_outbound_allowlist(extra_hosts=extra_hosts)
    )
    if not ok:
        raise ValueError(f"outbound A2A URL {url!r} blocked by egress guard: {reason}")


def is_transient_http_error(exc: BaseException) -> bool:
    """Return True for transient httpx timeouts/connect errors or 502/503/504 responses."""
    import httpx

    if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        return exc.response.status_code in TRANSIENT_HTTP_STATUSES
    return False


def run_with_transient_retry[T](
    fn: Callable[[], T],
    *,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
    sleep_fn: Callable[[float], None] | None = None,
) -> T:
    """Retry ``fn`` on transient httpx transport/502-504 failures with exponential backoff."""
    if max_attempts < 1:
        raise ValueError(f"max_attempts must be >= 1; got {max_attempts}")
    if retry_delay_s < 0:
        raise ValueError(f"retry_delay_s must be >= 0; got {retry_delay_s}")
    sleeper = sleep_fn or time.sleep
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except Exception as exc:
            if attempt >= max_attempts or not is_transient_http_error(exc):
                raise
            delay = retry_delay_s * (2 ** (attempt - 1))
            if delay > 0:
                sleeper(delay)
    raise RuntimeError("unreachable retry exhaustion")  # pragma: no cover


class _HttpResponseLike(Protocol):
    def raise_for_status(self) -> object: ...

    def json(self) -> object: ...


class _HttpClientLike(Protocol):
    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> _HttpResponseLike: ...

    def post(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> _HttpResponseLike: ...


def stringify_decimals(value: object) -> object:
    """Recursively convert ``Decimal`` values to strings before A2A JSON/Struct encoding."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: stringify_decimals(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [stringify_decimals(v) for v in value]
    return value


def _host_token(value: str) -> str:
    parsed = urlparse(value if "//" in value else f"//{value}")
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if (parsed.scheme == "https" and port == 443) or (
        parsed.scheme == "http" and port == 80
    ):
        port = None
    return f"{host}:{port}" if port is not None else host


def reconcile_origin(target_url: str, expected_origin: str) -> str:
    """Verify a peer card's advertised RPC URL shares the expected origin scheme and host."""
    target_scheme = urlparse(target_url).scheme.lower()
    expected_scheme = urlparse(expected_origin).scheme.lower()
    if target_scheme not in ("http", "https"):
        raise ValueError(
            f"peer Agent Card URL {target_url!r} uses unsupported scheme "
            f"{target_scheme!r}; refusing to send."
        )
    advertised = _host_token(target_url)
    authorized = _host_token(expected_origin)
    if not advertised or not authorized:
        raise ValueError(
            f"peer Agent Card URL {target_url!r} or expected origin "
            f"{expected_origin!r} is missing a host; refusing to send."
        )
    if advertised != authorized:
        raise ValueError(
            f"peer Agent Card host {advertised!r} (from {target_url!r}) does not "
            f"match expected origin host {authorized!r}; refusing to send."
        )
    if expected_scheme == "https" and target_scheme != expected_scheme:
        raise ValueError(
            f"peer Agent Card scheme {target_scheme!r} (from {target_url!r}) "
            f"downgrades expected {expected_scheme!r} origin; refusing to send."
        )
    return target_url


def _strip_outcome_baggage(headers: dict[str, str]) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for key, val in headers.items():
        if key.lower() == "baggage":
            kept = [
                part.strip()
                for part in val.split(",")
                if part.strip()
                and not part.strip()
                .lower()
                .startswith(("outcome.id=", "outcome.owner="))
            ]
            if kept:
                cleaned[key] = ",".join(kept)
        else:
            cleaned[key] = val
    return cleaned


@dataclass(frozen=True)
class A2ASendResult:
    """Parsed canonical A2A v1.0 JSON-RPC ``SendMessage`` response."""

    card_url: str
    rpc_url: str
    task_id: str
    task_state: str
    card: dict[str, Any]
    artifacts: tuple[dict[str, Any], ...]
    task_metadata: dict[str, Any]
    response_text: str

    def find_data_part(
        self,
        *,
        kind: str | None = None,
        artifact_name: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
        """Select a JSON data part by ``metadata.kind`` / ``artifact.name`` (never by index)."""
        if kind or artifact_name:
            for artifact in self.artifacts:
                art_name = str(artifact.get("name") or "")
                art_meta = dict(artifact.get("metadata") or {})
                for part in artifact.get("parts") or ():
                    data = part.get("data")
                    if not isinstance(data, dict):
                        continue
                    part_meta = dict(part.get("metadata") or {})
                    if kind and part_meta.get("kind") == kind:
                        return data, part_meta, art_meta
                    if artifact_name and art_name == artifact_name:
                        return data, part_meta, art_meta
        for artifact in self.artifacts:
            art_meta = dict(artifact.get("metadata") or {})
            for part in artifact.get("parts") or ():
                data = part.get("data")
                if isinstance(data, dict):
                    return data, dict(part.get("metadata") or {}), art_meta
        return None

    def find_file_uri(
        self,
        *,
        mime_type: str | None = None,
        artifact_name: str | None = None,
    ) -> str:
        """Extract a by-reference document URI from A2A URL parts or artifact metadata."""
        for artifact in self.artifacts:
            if artifact_name and str(artifact.get("name") or "") != artifact_name:
                continue
            for part in artifact.get("parts") or ():
                url = str(part.get("url") or "").strip()
                if not url:
                    continue
                part_mime = str(
                    part.get("mediaType") or part.get("media_type") or ""
                ).strip()
                if mime_type is None or part_mime == mime_type:
                    return url
        for key in ("pdf_uri", "file_uri"):
            found = self.find_metadata_value(key)
            if isinstance(found, str) and found.strip():
                return found.strip()
        return ""

    def find_metadata_value(self, key: str) -> object:
        """Look up a metadata attribute across artifact parts, artifacts, data, task, and card."""
        for artifact in self.artifacts:
            for part in artifact.get("parts") or ():
                part_meta = part.get("metadata")
                if isinstance(part_meta, dict) and part_meta.get(key) not in (None, ""):
                    return part_meta[key]
            art_meta = artifact.get("metadata")
            if isinstance(art_meta, dict) and art_meta.get(key) not in (None, ""):
                return art_meta[key]
            for part in artifact.get("parts") or ():
                data = part.get("data")
                if isinstance(data, dict) and data.get(key) not in (None, ""):
                    return data[key]
        if self.task_metadata.get(key) not in (None, ""):
            return self.task_metadata[key]
        if self.card.get(key) not in (None, ""):
            return self.card[key]
        return None


def _card_advertises_skill(card: dict[str, Any], expected_skill: str) -> bool:
    for skill in card.get("skills") or ():
        if not isinstance(skill, dict):
            continue
        if skill.get("id") == expected_skill:
            return True
        tags = skill.get("tags") or ()
        if f"process:{expected_skill}" in tags:
            return True
    return False


def _resolve_rpc_url(card: dict[str, Any], endpoint_url: str) -> str:
    interfaces = (
        card.get("supportedInterfaces") or card.get("supported_interfaces") or ()
    )
    for iface in interfaces:
        if not isinstance(iface, dict):
            continue
        binding = str(
            iface.get("protocolBinding") or iface.get("protocol_binding") or ""
        ).upper()
        url = str(iface.get("url") or "").strip()
        if url and (not binding or binding == "JSONRPC"):
            return url
    card_url = str(card.get("url") or "").strip()
    if card_url:
        return card_url
    return f"{endpoint_url.rstrip('/')}/" if endpoint_url else "/"


def _build_card_url(endpoint_url: str) -> str:
    cleaned = endpoint_url.strip()
    if not cleaned:
        return A2A_CARD_WELL_KNOWN_PATH
    if cleaned.endswith((A2A_CARD_WELL_KNOWN_PATH, "/.well-known/agent.json")):
        return cleaned
    return f"{cleaned.rstrip('/')}{A2A_CARD_WELL_KNOWN_PATH}"


def _reconcile_discovered_rpc_url(
    card: dict[str, Any],
    endpoint_url: str,
    *,
    http_client: _HttpClientLike | None,
    url_reconciler: Callable[[str], str] | None,
    extra_hosts: frozenset[str] = frozenset(),
) -> str:
    rpc_url = _resolve_rpc_url(card, endpoint_url)
    if rpc_url.startswith("/") and endpoint_url.strip():
        rpc_url = urljoin(f"{endpoint_url.rstrip('/')}/", rpc_url.lstrip("/"))
    client_base = str(getattr(http_client, "base_url", "") or "").strip()
    expected_origin = endpoint_url.strip() or client_base
    if expected_origin:
        rpc_url = reconcile_origin(rpc_url, expected_origin)
    if url_reconciler is not None:
        rpc_url = url_reconciler(rpc_url)
    if http_client is None:
        _require_outbound_url_allowed(rpc_url, extra_hosts=extra_hosts)
    return rpc_url


def discover_a2a_card(  # noqa: PLR0913 - public A2A discovery contract with keyword options
    endpoint_url: str,
    *,
    expected_skill: str | None = None,
    headers: dict[str, str] | None = None,
    http_client: _HttpClientLike | None = None,
    timeout: float = 15.0,
    url_reconciler: Callable[[str], str] | None = None,
    auth_header_provider: Callable[[str], dict[str, str]] | None = None,
    extra_hosts: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], str, str]:
    """Fetch ``/.well-known/agent-card.json``, gate on ``expected_skill``, and resolve RPC URL."""
    card_url = _build_card_url(endpoint_url)
    if url_reconciler is not None:
        card_url = url_reconciler(card_url)
    if http_client is None:
        _require_outbound_url_allowed(card_url, extra_hosts=extra_hosts)
    get_headers = _strip_outcome_baggage(dict(headers or {}))
    get_headers["A2A-Version"] = A2A_PROTOCOL_VERSION
    if auth_header_provider is not None:
        get_headers.update(auth_header_provider(card_url))

    if http_client is not None:
        resp: _HttpResponseLike = http_client.get(card_url, headers=get_headers)
    else:
        import httpx

        with httpx.Client(timeout=timeout) as client:
            resp = client.get(card_url, headers=get_headers)
    resp.raise_for_status()
    card = resp.json()
    if not isinstance(card, dict):
        raise ValueError(f"Agent Card at {card_url!r} did not return a JSON object.")

    if expected_skill and not _card_advertises_skill(card, expected_skill):
        advertised = [
            s.get("id") for s in (card.get("skills") or ()) if isinstance(s, dict)
        ]
        raise ValueError(
            f"peer Agent Card at {card_url!r} does not advertise skill "
            f"{expected_skill!r}; advertised: {advertised}"
        )

    rpc_url = _reconcile_discovered_rpc_url(
        card,
        endpoint_url,
        http_client=http_client,
        url_reconciler=url_reconciler,
        extra_hosts=extra_hosts,
    )
    return card, card_url, rpc_url


def _parse_a2a_task_response(
    task: dict[str, Any],
    *,
    card_url: str,
    rpc_url: str,
    card: dict[str, Any],
) -> A2ASendResult:
    raw_status = task.get("status")
    status: dict[str, Any] = raw_status if isinstance(raw_status, dict) else {}
    raw_msg = status.get("message")
    status_msg: dict[str, Any] = raw_msg if isinstance(raw_msg, dict) else {}
    artifacts = tuple(a for a in (task.get("artifacts") or ()) if isinstance(a, dict))
    response_text = " ".join(
        str(p.get("text"))
        for p in (status_msg.get("parts") or ())
        if isinstance(p, dict) and isinstance(p.get("text"), str)
    ).strip()
    task_id = str(task.get("id") or "")
    task_state = str(status.get("state") or "")
    if task_state in (
        "TASK_STATE_FAILED",
        "TASK_STATE_REJECTED",
        "TASK_STATE_CANCELED",
    ):
        raise RuntimeError(
            f"A2A SendMessage task {task_id!r} at {rpc_url!r} ended in "
            f"{task_state}: {response_text or 'no details'}"
        )
    return A2ASendResult(
        card_url=card_url,
        rpc_url=rpc_url,
        task_id=task_id,
        task_state=task_state,
        card=card,
        artifacts=artifacts,
        task_metadata=dict(task.get("metadata") or {}),
        response_text=response_text,
    )


def _parse_a2a_direct_message(
    direct_msg: dict[str, Any],
    *,
    card_url: str,
    rpc_url: str,
    card: dict[str, Any],
) -> A2ASendResult:
    msg_parts = [p for p in (direct_msg.get("parts") or ()) if isinstance(p, dict)]
    response_text = " ".join(
        str(p.get("text")) for p in msg_parts if isinstance(p.get("text"), str)
    ).strip()
    return A2ASendResult(
        card_url=card_url,
        rpc_url=rpc_url,
        task_id=str(direct_msg.get("taskId") or ""),
        task_state="TASK_STATE_COMPLETED",
        card=card,
        artifacts=(
            {
                "name": "",
                "parts": msg_parts,
                "metadata": dict(direct_msg.get("metadata") or {}),
            },
        ),
        task_metadata=dict(direct_msg.get("metadata") or {}),
        response_text=response_text,
    )


def _build_a2a_rpc_body(
    payload: dict[str, Any] | None,
    text: str | None,
    context_id: str | None,
    *,
    message_id: str | None = None,
    rpc_id: str | None = None,
) -> dict[str, Any]:
    sanitized = stringify_decimals(payload) if payload is not None else None
    parts: list[dict[str, Any]] = []
    if text is not None:
        parts.append({"text": text})
    elif sanitized is not None:
        parts.append({"text": json.dumps(sanitized, sort_keys=True)})
    if isinstance(sanitized, dict) and sanitized:
        parts.append({"data": sanitized, "mediaType": "application/json"})
    resolved_message_id = message_id or uuid.uuid4().hex
    message: dict[str, Any] = {
        "messageId": resolved_message_id,
        "role": "ROLE_USER",
        "parts": parts,
    }
    if context_id:
        message["contextId"] = context_id
    return {
        "jsonrpc": "2.0",
        "id": rpc_id or resolved_message_id,
        "method": "SendMessage",
        "params": {"message": message},
    }


def _post_a2a_json(  # noqa: PLR0913 - internal retryable JSON-RPC POST helper
    rpc_url: str,
    *,
    rpc_body: dict[str, Any],
    headers: dict[str, str],
    http_client: _HttpClientLike | None,
    timeout: float,
    max_attempts: int,
    retry_delay_s: float,
    sleep_fn: Callable[[float], None] | None,
) -> _HttpResponseLike:
    if http_client is not None:

        def _post_injected() -> _HttpResponseLike:
            resp = http_client.post(rpc_url, json=rpc_body, headers=headers)
            resp.raise_for_status()
            return resp

        return run_with_transient_retry(
            _post_injected,
            max_attempts=max_attempts,
            retry_delay_s=retry_delay_s,
            sleep_fn=sleep_fn,
        )
    import httpx

    with httpx.Client(timeout=timeout) as client:

        def _post_managed() -> _HttpResponseLike:
            resp = client.post(rpc_url, json=rpc_body, headers=headers)
            resp.raise_for_status()
            return resp

        return run_with_transient_retry(
            _post_managed,
            max_attempts=max_attempts,
            retry_delay_s=retry_delay_s,
            sleep_fn=sleep_fn,
        )


def send_a2a_message(  # noqa: PLR0913 - public A2A SendMessage contract with keyword options
    *,
    endpoint_url: str,
    payload: dict[str, Any] | None = None,
    text: str | None = None,
    expected_skill: str | None = None,
    context_id: str | None = None,
    headers: dict[str, str] | None = None,
    http_client: _HttpClientLike | None = None,
    timeout: float = 20.0,
    url_reconciler: Callable[[str], str] | None = None,
    auth_header_provider: Callable[[str], dict[str, str]] | None = None,
    extra_hosts: frozenset[str] = frozenset(),
    idempotency_key: str | None = None,
    message_id: str | None = None,
    max_attempts: int = 3,
    retry_delay_s: float = 0.05,
    sleep_fn: Callable[[float], None] | None = None,
) -> A2ASendResult:
    """Discover a peer's Agent Card and send a canonical A2A v1.0 JSON-RPC ``SendMessage``."""
    card, card_url, rpc_url = discover_a2a_card(
        endpoint_url,
        expected_skill=expected_skill,
        headers=headers,
        http_client=http_client,
        timeout=timeout,
        url_reconciler=url_reconciler,
        auth_header_provider=auth_header_provider,
        extra_hosts=extra_hosts,
    )
    effective_key = (idempotency_key or "").strip() or None
    resolved_msg_id = (message_id or "").strip() or (
        uuid.uuid5(uuid.NAMESPACE_URL, f"docubridge:a2a:{effective_key}").hex
        if effective_key
        else uuid.uuid4().hex
    )
    rpc_id = (
        uuid.uuid5(uuid.NAMESPACE_URL, f"docubridge:rpc:{effective_key}").hex
        if effective_key
        else resolved_msg_id
    )
    rpc_body = _build_a2a_rpc_body(
        payload,
        text,
        context_id,
        message_id=resolved_msg_id,
        rpc_id=rpc_id,
    )
    post_headers = _strip_outcome_baggage(dict(headers or {}))
    post_headers.setdefault("content-type", "application/json")
    post_headers["A2A-Version"] = A2A_PROTOCOL_VERSION
    if not any(k.lower() == "idempotency-key" for k in post_headers):
        post_headers["Idempotency-Key"] = effective_key or resolved_msg_id
    if auth_header_provider is not None:
        post_headers.update(auth_header_provider(rpc_url))

    resp = _post_a2a_json(
        rpc_url,
        rpc_body=rpc_body,
        headers=post_headers,
        http_client=http_client,
        timeout=timeout,
        max_attempts=max_attempts,
        retry_delay_s=retry_delay_s,
        sleep_fn=sleep_fn,
    )
    body = resp.json()
    if not isinstance(body, dict):
        raise RuntimeError(
            f"A2A SendMessage at {rpc_url!r} returned non-object JSON payload."
        )
    if body.get("error"):
        raise RuntimeError(
            f"A2A SendMessage JSON-RPC error from {rpc_url!r}: {body['error']}"
        )

    result = body.get("result") or {}
    task = result.get("task") if isinstance(result, dict) else None
    if (
        not isinstance(task, dict)
        and isinstance(result, dict)
        and "artifacts" in result
    ):
        task = result

    if isinstance(task, dict):
        return _parse_a2a_task_response(
            task, card_url=card_url, rpc_url=rpc_url, card=card
        )

    direct_msg = result.get("message") if isinstance(result, dict) else None
    if isinstance(direct_msg, dict):
        return _parse_a2a_direct_message(
            direct_msg, card_url=card_url, rpc_url=rpc_url, card=card
        )

    raise RuntimeError(
        f"A2A SendMessage response from {rpc_url!r} contained neither a task nor a message."
    )
