import asyncio
import logging
import os
import random
import threading
import time
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, Type

logger = logging.getLogger("rental-service.resilience")


class CircuitState(str, Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitBreakerOpenError(Exception):
    """Lançada quando o Circuit Breaker está OPEN e bloqueia a chamada em modo fail-fast."""

    def __init__(self, message: str, opened_at: Optional[str] = None, retry_after_s: float = 0.0):
        super().__init__(message)
        self.opened_at = opened_at
        self.retry_after_s = retry_after_s


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _env_float(name: str, default: float, minimum: float = 0.01) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        return default


class CircuitBreaker:
    """
    Implementação thread-safe do padrão Circuit Breaker (CLOSED -> OPEN -> HALF_OPEN -> CLOSED)
    para proteger a comunicação S2S contra falhas em cascata.
    """

    def __init__(
        self,
        name: str = "catalog-service",
        failure_threshold: Optional[int] = None,
        recovery_timeout: Optional[float] = None,
        half_open_successes: Optional[int] = None,
    ):
        self.name = name
        self.failure_threshold = (
            failure_threshold
            if failure_threshold is not None
            else _env_int("CB_FAILURE_THRESHOLD", 3, minimum=1)
        )
        self.recovery_timeout = (
            recovery_timeout
            if recovery_timeout is not None
            else _env_float("CB_RECOVERY_TIMEOUT", 15.0, minimum=0.05)
        )
        self.half_open_successes = (
            half_open_successes
            if half_open_successes is not None
            else _env_int("CB_HALF_OPEN_SUCCESSES", 1, minimum=1)
        )

        self._lock = threading.RLock()
        self._state: CircuitState = CircuitState.CLOSED
        self._failure_count: int = 0
        self._half_open_success_count: int = 0
        self._last_failure_at: Optional[str] = None
        self._opened_at: Optional[str] = None
        self._opened_monotonic: Optional[float] = None
        self._transitions: List[Dict[str, Any]] = []

    def _transition(self, new_state: CircuitState, reason: str) -> None:
        old_state = self._state
        if old_state == new_state:
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        self._state = new_state
        entry = {
            "from": old_state.value,
            "to": new_state.value,
            "at": now_iso,
            "reason": reason,
        }
        self._transitions.append(entry)
        # Mantém histórico recente limitado para evitar crescimento ilimitado de memória
        if len(self._transitions) > 50:
            self._transitions = self._transitions[-50:]

        if new_state == CircuitState.OPEN:
            self._opened_at = now_iso
            self._opened_monotonic = time.monotonic()
            self._half_open_success_count = 0
        elif new_state == CircuitState.HALF_OPEN:
            self._half_open_success_count = 0
        elif new_state == CircuitState.CLOSED:
            self._failure_count = 0
            self._half_open_success_count = 0
            self._opened_at = None
            self._opened_monotonic = None

        logger.warning(
            f"[CIRCUIT_BREAKER] [{self.name}] Transição de estado: "
            f"{old_state.value} -> {new_state.value} (motivo={reason}, falhas={self._failure_count})"
        )

    @property
    def state(self) -> CircuitState:
        with self._lock:
            self._maybe_transition_to_half_open()
            return self._state

    def _maybe_transition_to_half_open(self) -> None:
        if self._state == CircuitState.OPEN and self._opened_monotonic is not None:
            elapsed = time.monotonic() - self._opened_monotonic
            if elapsed >= self.recovery_timeout:
                self._transition(
                    CircuitState.HALF_OPEN,
                    f"recovery_timeout atingido ({elapsed:.2f}s >= {self.recovery_timeout}s)",
                )

    def allow_request(self) -> None:
        """Verifica se a chamada pode prosseguir ou deve falhar rápido (OPEN)."""
        with self._lock:
            self._maybe_transition_to_half_open()
            if self._state == CircuitState.OPEN:
                elapsed = (
                    time.monotonic() - self._opened_monotonic
                    if self._opened_monotonic is not None
                    else 0.0
                )
                remaining = max(0.0, self.recovery_timeout - elapsed)
                logger.warning(
                    f"[CIRCUIT_BREAKER] [{self.name}] Fail-fast acionado: circuito OPEN "
                    f"(recuperação em {remaining:.2f}s)"
                )
                raise CircuitBreakerOpenError(
                    f"Circuit Breaker OPEN para {self.name} (fail-fast ativo; tente novamente em {remaining:.1f}s).",
                    opened_at=self._opened_at,
                    retry_after_s=round(remaining, 3),
                )

    def record_success(self) -> None:
        """Registra sucesso de uma chamada S2S, fechando o circuito quando aplicável."""
        with self._lock:
            if self._state == CircuitState.HALF_OPEN:
                self._half_open_success_count += 1
                if self._half_open_success_count >= self.half_open_successes:
                    self._transition(
                        CircuitState.CLOSED,
                        f"sonda HALF_OPEN bem-sucedida ({self._half_open_success_count}/{self.half_open_successes})",
                    )
            elif self._state == CircuitState.CLOSED:
                self._failure_count = 0

    def record_failure(self, reason: str = "transient_error") -> None:
        """Registra falha transitória e abre o circuito ao atingir o limiar configurado."""
        with self._lock:
            self._failure_count += 1
            self._last_failure_at = datetime.now(timezone.utc).isoformat()
            if self._state == CircuitState.HALF_OPEN:
                self._transition(
                    CircuitState.OPEN,
                    f"falha durante sonda HALF_OPEN ({reason})",
                )
            elif self._state == CircuitState.CLOSED and self._failure_count >= self.failure_threshold:
                self._transition(
                    CircuitState.OPEN,
                    f"limiar de falhas atingido ({self._failure_count}/{self.failure_threshold}: {reason})",
                )

    def reset(self) -> None:
        """Reseta o circuito para o estado inicial CLOSED (útil para testes)."""
        with self._lock:
            self._state = CircuitState.CLOSED
            self._failure_count = 0
            self._half_open_success_count = 0
            self._last_failure_at = None
            self._opened_at = None
            self._opened_monotonic = None
            self._transitions.clear()

    def snapshot(self) -> Dict[str, Any]:
        """Retorna um retrato serializável do estado atual do Circuit Breaker."""
        with self._lock:
            self._maybe_transition_to_half_open()
            return {
                "name": self.name,
                "state": self._state.value,
                "failure_count": self._failure_count,
                "failure_threshold": self.failure_threshold,
                "recovery_timeout_s": self.recovery_timeout,
                "half_open_successes": self.half_open_successes,
                "last_failure_at": self._last_failure_at,
                "opened_at": self._opened_at,
                "transitions": list(self._transitions),
            }


def compute_backoff_delay_s(
    attempt: int,
    base_delay_ms: Optional[int] = None,
    max_delay_ms: Optional[int] = None,
) -> float:
    """
    Calcula o tempo de espera em segundos usando Exponential Backoff com Full Jitter:
        delay = random.uniform(0, min(max_delay_ms, base_delay_ms * 2^(attempt - 1))) / 1000.0
    """
    base_ms = (
        base_delay_ms
        if base_delay_ms is not None
        else _env_int("RETRY_BASE_DELAY_MS", 150, minimum=1)
    )
    max_ms = (
        max_delay_ms
        if max_delay_ms is not None
        else _env_int("RETRY_MAX_DELAY_MS", 1500, minimum=1)
    )
    cap_ms = min(max_ms, base_ms * (2 ** max(0, attempt - 1)))
    return random.uniform(0.0, float(cap_ms)) / 1000.0


async def retry_async(
    operation: Callable[[int], Awaitable[Any]],
    *,
    retryable_exceptions: Tuple[Type[BaseException], ...],
    max_attempts: Optional[int] = None,
    base_delay_ms: Optional[int] = None,
    max_delay_ms: Optional[int] = None,
    operation_name: str = "s2s_call",
) -> Any:
    """
    Executa uma operação assíncrona com Retry + Exponential Backoff + Full Jitter.
    Repete APENAS exceções listadas em `retryable_exceptions`; erros de negócio propagam imediatamente.
    """
    attempts = (
        max_attempts
        if max_attempts is not None
        else _env_int("RETRY_MAX_ATTEMPTS", 3, minimum=1)
    )
    last_exc: Optional[BaseException] = None

    for attempt in range(1, attempts + 1):
        try:
            return await operation(attempt)
        except retryable_exceptions as exc:
            last_exc = exc
            if attempt >= attempts:
                try:
                    import observability
                    observability.metrics.record_retry_exhausted()
                except Exception:
                    pass
                logger.error(
                    f"[RETRY] [{operation_name}] Esgotadas todas as {attempts} tentativas: {exc}"
                )
                raise
            try:
                import observability
                observability.metrics.record_retry()
            except Exception:
                pass
            delay_s = compute_backoff_delay_s(
                attempt,
                base_delay_ms=base_delay_ms,
                max_delay_ms=max_delay_ms,
            )
            logger.warning(
                f"[RETRY] [{operation_name}] Tentativa {attempt}/{attempts} falhou ({exc}). "
                f"Aguardando {delay_s * 1000:.1f}ms antes da próxima tentativa."
            )
            await asyncio.sleep(delay_s)

    if last_exc is not None:
        raise last_exc
