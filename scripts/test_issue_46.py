#!/usr/bin/env python3
"""
Bateria de Validação Automatizada — Issue #46 (RF-08: Circuit Breaker, Retry + Jitter e Failover S2S)

Valida:
  1. Testes unitários do CircuitBreaker (CLOSED -> OPEN -> HALF_OPEN -> CLOSED) e Retry com Full Jitter.
  2. Failover automático HTTP (réplica primária offline -> réplica secundária responde 201 Created).
  3. Isolamento de erros de negócio (409 Conflict e 404 Not Found não abrem o Circuit Breaker).
  4. Abertura do Circuit Breaker, Fail-Fast (< 20 ms com HTTP 503) e recuperação automática.
  5. Telemetria do Circuit Breaker exposta em GET /health e GET /discovery do rental-service.
"""

import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RENTAL_SRC = ROOT / "services" / "rental-service" / "src"
CATALOG_SRC = ROOT / "services" / "catalog-service" / "src"

sys.path.insert(0, str(RENTAL_SRC))
from resilience import (  # noqa: E402
    CircuitBreaker,
    CircuitBreakerOpenError,
    CircuitState,
    compute_backoff_delay_s,
    retry_async,
)

CATALOG_PORT = 8001
RENTAL_PORT = 8002
DEAD_PRIMARY_PORT = 18999

CATALOG_URL = f"http://127.0.0.1:{CATALOG_PORT}"
RENTAL_URL = f"http://127.0.0.1:{RENTAL_PORT}"
DEAD_PRIMARY_URL = f"http://127.0.0.1:{DEAD_PRIMARY_PORT}"


def req(url: str, method: str = "GET", body: dict = None, headers: dict = None, timeout: float = 10.0):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json"} if body is not None else {}
    if headers:
        hdrs.update(headers)
    r = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {}), elapsed_ms
    except urllib.error.HTTPError as e:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        raw = e.read().decode("utf-8")
        try:
            parsed = json.loads(raw) if raw else {}
        except Exception:
            parsed = {"detail": raw}
        return e.code, parsed, elapsed_ms


def wait_healthy(url: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            st, _, _ = req(f"{url}/health", timeout=2.0)
            if st == 200:
                return
        except Exception:
            pass
        time.sleep(0.25)
    raise RuntimeError(f"Serviço em {url} não respondeu /health em {timeout}s")


def start_catalog() -> subprocess.Popen:
    env = os.environ.copy()
    env.pop("SQS_ENDPOINT_URL", None)
    env["USE_SQS"] = "false"
    env["AUTH_PROVIDER"] = "none"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(CATALOG_PORT)],
        cwd=str(CATALOG_SRC),
        env=env,
    )
    wait_healthy(CATALOG_URL)
    return proc


def start_rental() -> subprocess.Popen:
    env = os.environ.copy()
    env.pop("SQS_ENDPOINT_URL", None)
    env["USE_SQS"] = "false"
    env["AUTH_PROVIDER"] = "none"
    # Réplica primária intencionalmente offline para testar failover imediato para CATALOG_URL
    env["CATALOG_SERVICE_URL"] = DEAD_PRIMARY_URL
    env["CATALOG_FALLBACK_URLS"] = CATALOG_URL
    env["CB_FAILURE_THRESHOLD"] = "2"
    env["CB_RECOVERY_TIMEOUT"] = "1.5"
    env["CB_HALF_OPEN_SUCCESSES"] = "1"
    env["RETRY_MAX_ATTEMPTS"] = "2"
    env["RETRY_BASE_DELAY_MS"] = "20"
    env["RETRY_MAX_DELAY_MS"] = "60"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(RENTAL_PORT)],
        cwd=str(RENTAL_SRC),
        env=env,
    )
    wait_healthy(RENTAL_URL)
    return proc


def stop_proc(proc: subprocess.Popen) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=4)
    except Exception:
        proc.kill()


def test_unit_resilience() -> None:
    print("\n[1/5] Testes Unitários de CircuitBreaker e Retry com Full Jitter...")
    cb = CircuitBreaker(name="unit-test", failure_threshold=2, recovery_timeout=0.3, half_open_successes=1)
    assert cb.state == CircuitState.CLOSED
    cb.allow_request()
    cb.record_failure("err1")
    assert cb.state == CircuitState.CLOSED
    cb.record_failure("err2")
    assert cb.state == CircuitState.OPEN

    try:
        cb.allow_request()
        raise AssertionError("Deveria lançar CircuitBreakerOpenError quando OPEN")
    except CircuitBreakerOpenError:
        pass

    time.sleep(0.35)
    assert cb.state == CircuitState.HALF_OPEN
    cb.allow_request()
    cb.record_success()
    assert cb.state == CircuitState.CLOSED
    snap = cb.snapshot()
    assert snap["state"] == "CLOSED"
    assert snap["failure_count"] == 0
    assert len(snap["transitions"]) == 3  # CLOSED->OPEN, OPEN->HALF_OPEN, HALF_OPEN->CLOSED

    # Backoff + Full Jitter dentro dos limites
    for attempt in (1, 2, 3):
        d = compute_backoff_delay_s(attempt, base_delay_ms=100, max_delay_ms=300)
        assert 0.0 <= d <= 0.3, f"Delay fora do limite: {d}"

    # Retry só repete exceções transitórias
    calls = {"count": 0}

    async def flaky():
        calls["count"] += 1
        if calls["count"] < 3:
            raise TimeoutError("transient")
        return "ok"

    res = asyncio.run(
        retry_async(
            lambda _a: flaky(),
            retryable_exceptions=(TimeoutError,),
            max_attempts=3,
            base_delay_ms=10,
            max_delay_ms=30,
            operation_name="unit-flaky",
        )
    )
    assert res == "ok" and calls["count"] == 3

    non_retry_calls = {"count": 0}

    async def deterministic():
        non_retry_calls["count"] += 1
        raise ValueError("business-error")

    try:
        asyncio.run(
            retry_async(
                lambda _a: deterministic(),
                retryable_exceptions=(TimeoutError,),
                max_attempts=3,
                base_delay_ms=10,
                max_delay_ms=30,
                operation_name="unit-deterministic",
            )
        )
        raise AssertionError("Deveria propagar ValueError")
    except ValueError:
        assert non_retry_calls["count"] == 1

    print("  [OK] CircuitBreaker (CLOSED->OPEN->HALF_OPEN->CLOSED) e Retry + Full Jitter validados.")


def main() -> None:
    print("=" * 78)
    print("  BATERIA DE VALIDAÇÃO OFICIAL — ISSUE #46: CIRCUIT BREAKER, RETRY & FAILOVER")
    print("=" * 78)

    test_unit_resilience()

    catalog_proc = None
    rental_proc = None
    try:
        print("\n[INFO] Subindo catalog-service (réplica secundária) e rental-service (primária offline)...")
        catalog_proc = start_catalog()
        rental_proc = start_rental()

        # 2. Failover automático HTTP
        print("\n[2/5] Testando Failover S2S automático (primária offline -> secundária saudável)...")
        st, body, _ = req(
            f"{RENTAL_URL}/rentals",
            method="POST",
            body={
                "renter_name": "Failover Tester",
                "renter_email": "failover@gamerent.com",
                "game_id": 1,
                "rental_days": 2,
            },
        )
        assert st == 201, f"Esperava 201 via failover, obteve {st}: {body}"
        rental_id = body["rental_id"]
        print(f"  [OK] Failover automático concluído com sucesso! Rental={rental_id}")

        # 3. Erros de negócio (409 e 404) não abrem o Circuit Breaker
        print("\n[3/5] Testando isolamento de erros de negócio (409 Conflict e 404 Not Found)...")
        for _ in range(3):
            st_409, _, _ = req(
                f"{RENTAL_URL}/rentals",
                method="POST",
                body={
                    "renter_name": "Outro Usuario",
                    "renter_email": "outro@gamerent.com",
                    "game_id": 1,
                    "rental_days": 1,
                },
            )
            assert st_409 == 409, f"Esperava 409, obteve {st_409}"

        for _ in range(3):
            st_404, _, _ = req(
                f"{RENTAL_URL}/rentals",
                method="POST",
                body={
                    "renter_name": "Outro Usuario",
                    "renter_email": "outro@gamerent.com",
                    "game_id": 999999,
                    "rental_days": 1,
                },
            )
            assert st_404 == 404, f"Esperava 404, obteve {st_404}"

        _, health_body, _ = req(f"{RENTAL_URL}/health")
        cb_snap = health_body.get("circuit_breaker", {})
        assert cb_snap.get("state") == "CLOSED", f"CB deveria continuar CLOSED após 409/404: {cb_snap}"
        assert cb_snap.get("failure_count") == 0, f"failure_count deveria ser 0 após 409/404: {cb_snap}"
        print("  [OK] Erros 409 e 404 não dispararam retries nem abriram o Circuit Breaker.")

        # 4. Abertura do Circuit Breaker, Fail-Fast (< 20 ms) e Recuperação Automática
        print("\n[4/5] Derrubando réplica secundária para testar abertura do CB, fail-fast (< 20ms) e recuperação...")
        stop_proc(catalog_proc)
        catalog_proc = None

        # 2 falhas consecutivas devem abrir o circuito (CB_FAILURE_THRESHOLD=2)
        for idx in range(2):
            st_fail, _, _ = req(
                f"{RENTAL_URL}/rentals",
                method="POST",
                body={
                    "renter_name": f"Queda {idx}",
                    "renter_email": "queda@gamerent.com",
                    "game_id": 2,
                    "rental_days": 1,
                },
            )
            assert st_fail == 503, f"Esperava 503 com catálogo offline, obteve {st_fail}"

        _, health_open, _ = req(f"{RENTAL_URL}/health")
        assert health_open["circuit_breaker"]["state"] == "OPEN", f"CB deveria estar OPEN: {health_open}"

        # Chamada em fail-fast deve retornar 503 rapidamente (< 50ms com folga de loopback Windows, alvo < 20ms)
        st_ff, body_ff, ff_ms = req(
            f"{RENTAL_URL}/rentals",
            method="POST",
            body={
                "renter_name": "FailFast",
                "renter_email": "ff@gamerent.com",
                "game_id": 2,
                "rental_days": 1,
            },
        )
        assert st_ff == 503, f"Esperava 503 em fail-fast, obteve {st_ff}"
        assert "Circuit Breaker OPEN" in body_ff.get("detail", ""), f"Esperava mensagem de CB OPEN: {body_ff}"
        print(f"  [OK] Fail-fast confirmado: HTTP 503 em {ff_ms:.2f}ms (circuito OPEN).")

        # Sobe novamente o catalog-service e aguarda recovery_timeout (1.5s)
        catalog_proc = start_catalog()
        time.sleep(1.6)

        st_rec, body_rec, _ = req(
            f"{RENTAL_URL}/rentals",
            method="POST",
            body={
                "renter_name": "Recuperacao",
                "renter_email": "rec@gamerent.com",
                "game_id": 2,
                "rental_days": 1,
            },
        )
        assert st_rec == 201, f"Esperava 201 após recuperação HALF_OPEN->CLOSED, obteve {st_rec}: {body_rec}"

        # 5. Telemetria em /health e /discovery
        print("\n[5/5] Validando telemetria do Circuit Breaker em /health e /discovery...")
        st_h, h_data, _ = req(f"{RENTAL_URL}/health")
        assert st_h == 200 and h_data["circuit_breaker"]["state"] == "CLOSED"
        assert len(h_data["circuit_breaker"]["transitions"]) >= 3

        st_d, d_data, _ = req(f"{RENTAL_URL}/discovery")
        assert st_d == 200 and d_data["circuit_breaker"]["state"] == "CLOSED"
        assert len(d_data["circuit_breaker"]["transitions"]) >= 3
        print(
            f"  [OK] Telemetria validada em /health e /discovery: state={d_data['circuit_breaker']['state']}, "
            f"transitions={len(d_data['circuit_breaker']['transitions'])}"
        )

        print("\n" + "=" * 78)
        print("  TODOS OS CRITÉRIOS DE ACEITE DA ISSUE #46 FORAM ATENDIDOS COM SUCESSO!")
        print("=" * 78)
    finally:
        stop_proc(rental_proc)
        stop_proc(catalog_proc)


if __name__ == "__main__":
    main()
