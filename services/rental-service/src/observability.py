"""Observabilidade, Correlation ID (X-Request-ID), Auditoria de Segurança e Métricas.

Este módulo é compartilhado (idêntico) entre catalog-service e rental-service.
"""
import contextvars
import logging
import math
import threading
import time
import uuid
from collections import deque
from typing import Any, Callable, Deque, Dict, Optional

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

logger = logging.getLogger("gamerent.observability")

REQUEST_ID_CTX: contextvars.ContextVar[str] = contextvars.ContextVar("gamerent_request_id", default="-")
_AUDITED_IN_REQUEST_CTX: contextvars.ContextVar[bool] = contextvars.ContextVar("gamerent_audited", default=False)


def sanitize_request_id(raw: Optional[str]) -> str:
    """Sanitiza um X-Request-ID recebido para prevenir log injection."""
    if not raw:
        return str(uuid.uuid4())
    cleaned = "".join(ch for ch in str(raw).strip() if ch.isprintable() and ch not in ("\r", "\n", "\t"))
    if not cleaned:
        return str(uuid.uuid4())
    return cleaned[:128]


def get_request_id() -> str:
    return REQUEST_ID_CTX.get()


def set_request_id(req_id: Optional[str]) -> contextvars.Token:
    return REQUEST_ID_CTX.set(sanitize_request_id(req_id))


def reset_request_id(token: contextvars.Token) -> None:
    REQUEST_ID_CTX.reset(token)


class MetricsCollector:
    """Coletor thread-safe de métricas HTTP, segurança e resiliência em memória."""

    def __init__(self, max_latency_samples: int = 1000):
        self._lock = threading.RLock()
        self._started_at = time.monotonic()
        self._requests_total = 0
        self._status_2xx = 0
        self._status_4xx = 0
        self._status_5xx = 0
        self._latencies_ms: Deque[float] = deque(maxlen=max_latency_samples)
        self._security_blocked_total = 0
        self._security_events_by_type: Dict[str, int] = {}
        self._retry_attempts_total = 0
        self._retry_exhausted_total = 0
        self._failover_total = 0

    def record_request(self, status_code: int, latency_ms: float) -> None:
        with self._lock:
            self._requests_total += 1
            if 200 <= status_code < 300:
                self._status_2xx += 1
            elif 400 <= status_code < 500:
                self._status_4xx += 1
            elif status_code >= 500:
                self._status_5xx += 1
            self._latencies_ms.append(max(0.0, float(latency_ms)))

    def record_security_event(self, event_type: str) -> None:
        with self._lock:
            self._security_blocked_total += 1
            self._security_events_by_type[event_type] = self._security_events_by_type.get(event_type, 0) + 1

    def record_retry(self) -> None:
        with self._lock:
            self._retry_attempts_total += 1

    def record_retry_exhausted(self) -> None:
        with self._lock:
            self._retry_exhausted_total += 1

    def record_failover(self) -> None:
        with self._lock:
            self._failover_total += 1

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            samples = list(self._latencies_ms)
            if samples:
                avg_ms = round(sum(samples) / len(samples), 3)
                sorted_s = sorted(samples)
                idx = min(len(sorted_s) - 1, max(0, math.ceil(0.95 * len(sorted_s)) - 1))
                p95_ms = round(sorted_s[idx], 3)
            else:
                avg_ms = 0.0
                p95_ms = 0.0

            return {
                "uptime_seconds": round(time.monotonic() - self._started_at, 2),
                "http": {
                    "total": self._requests_total,
                    "2xx": self._status_2xx,
                    "4xx": self._status_4xx,
                    "5xx": self._status_5xx,
                    "avg_latency_ms": avg_ms,
                    "p95_ms": p95_ms,
                },
                "security": {
                    "security_blocked_total": self._security_blocked_total,
                    "events_by_type": dict(self._security_events_by_type),
                },
                "retry": {
                    "attempts_total": self._retry_attempts_total,
                    "exhausted_total": self._retry_exhausted_total,
                    "failover_total": self._failover_total,
                },
            }


metrics = MetricsCollector()


def audit_security_event(
    event_type: str,
    detail: str,
    status_code: int,
    actor: Optional[str] = None,
) -> None:
    """
    Emite log padronizado [SECURITY_AUDIT] com REQ_ID e incrementa métricas de segurança.
    Nunca loga tokens, senhas ou credenciais.
    """
    req_id = get_request_id()
    safe_detail = str(detail).replace("\r", " ").replace("\n", " ")[:300]
    actor_part = f" actor={actor}" if actor else ""
    metrics.record_security_event(event_type)
    _AUDITED_IN_REQUEST_CTX.set(True)
    logger.warning(
        f"[SECURITY_AUDIT] [REQ_ID={req_id}] event={event_type} status={status_code}{actor_part} detail=\"{safe_detail}\""
    )


class ObservabilityMiddleware(BaseHTTPMiddleware):
    """
    Middleware FastAPI que:
      1. Lê ou gera X-Request-ID (Correlation ID) e o devolve no response header;
      2. Mede a latência da requisição em ms e alimenta o MetricsCollector;
      3. Emite log estruturado com [REQ_ID=...], [LAMPORT=...], método, rota, status e latência;
      4. Garante log [SECURITY_AUDIT] para respostas 401, 403 e 429.
    """

    def __init__(self, app, *, get_lamport_fn: Optional[Callable[[], int]] = None, service_name: str = "gamerent"):
        super().__init__(app)
        self._get_lamport_fn = get_lamport_fn
        self._service_name = service_name

    async def dispatch(self, request: Request, call_next) -> Response:
        req_id = sanitize_request_id(request.headers.get("X-Request-ID"))
        req_token = REQUEST_ID_CTX.set(req_id)
        audit_token = _AUDITED_IN_REQUEST_CTX.set(False)
        t0 = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Request-ID"] = req_id
            return response
        finally:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            metrics.record_request(status_code, latency_ms)

            if status_code in (401, 403, 429) and not _AUDITED_IN_REQUEST_CTX.get():
                event_map = {
                    401: "auth_unauthorized",
                    403: "auth_forbidden",
                    429: "rate_limit_exceeded",
                }
                audit_security_event(
                    event_map[status_code],
                    f"{request.method} {request.url.path}",
                    status_code,
                )

            lamport_val = self._get_lamport_fn() if self._get_lamport_fn else 0
            logger.info(
                f"[REQ_ID={req_id}] [LAMPORT={lamport_val}] service={self._service_name} "
                f"method={request.method} path={request.url.path} status={status_code} latency_ms={latency_ms:.3f}"
            )
            REQUEST_ID_CTX.reset(req_token)
            _AUDITED_IN_REQUEST_CTX.reset(audit_token)
