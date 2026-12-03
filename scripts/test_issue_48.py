#!/usr/bin/env python3
"""
Bateria de Validação Automatizada — Issue #48 (RF-10: Logs Estruturados, Correlation ID e /metrics)

Valida:
  1. Geração automática e eco de X-Request-ID nos response headers em ambos os serviços.
  2. Propagação ponta a ponta do mesmo X-Request-ID nos logs de rental-service e catalog-service durante POST /rentals.
  3. Proteção de GET /metrics (401 sem credencial -> emite [SECURITY_AUDIT] e incrementa security_blocked_total;
     200 com X-Admin-Token ou X-Service-Token).
  4. Estrutura completa de /metrics (uptime, http 2xx/4xx/5xx/avg/p95, security, sqs e resilience).
  5. Presença de X-Request-ID em allow_headers e expose_headers de cors_settings().
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATALOG_SRC = ROOT / "services" / "catalog-service" / "src"
RENTAL_SRC = ROOT / "services" / "rental-service" / "src"

CATALOG_PORT = 8001
RENTAL_PORT = 8002
CATALOG_URL = f"http://127.0.0.1:{CATALOG_PORT}"
RENTAL_URL = f"http://127.0.0.1:{RENTAL_PORT}"

ADMIN_TOKEN = "adm-test-48-secret"
SERVICE_TOKEN = "svc-test-48-secret"


def req(url: str, method: str = "GET", body: dict = None, headers: dict = None, timeout: float = 10.0):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json"} if body is not None else {}
    if headers:
        hdrs.update(headers)
    r = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {}), dict(resp.headers.items())
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            parsed = json.loads(raw) if raw else {}
        except Exception:
            parsed = {"detail": raw}
        return e.code, parsed, dict(e.headers.items())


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


def stop_proc(proc: subprocess.Popen) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=4)
    except Exception:
        proc.kill()


def main() -> None:
    print("=" * 78)
    print("  BATERIA DE VALIDAÇÃO OFICIAL — ISSUE #48: OBSERVABILIDADE, AUDIT & /METRICS")
    print("=" * 78)

    # 1. Validação de CORS em auth.py
    print("\n[1/5] Validando X-Request-ID em cors_settings()...")
    sys.path.insert(0, str(CATALOG_SRC))
    import auth as cat_auth  # noqa: E402

    cors = cat_auth.cors_settings()
    assert "X-Request-ID" in cors["allow_headers"], f"X-Request-ID ausente em allow_headers: {cors}"
    assert "X-Request-ID" in cors["expose_headers"], f"X-Request-ID ausente em expose_headers: {cors}"
    print("  [OK] X-Request-ID presente em allow_headers e expose_headers.")

    cat_log_file = tempfile.NamedTemporaryFile(mode="w+", delete=False, encoding="utf-8", suffix="_cat.log")
    ren_log_file = tempfile.NamedTemporaryFile(mode="w+", delete=False, encoding="utf-8", suffix="_ren.log")
    cat_log_path = Path(cat_log_file.name)
    ren_log_path = Path(ren_log_file.name)
    cat_log_file.close()
    ren_log_file.close()

    cat_proc = None
    ren_proc = None
    try:
        base_env = os.environ.copy()
        base_env.pop("SQS_ENDPOINT_URL", None)
        base_env["USE_SQS"] = "false"
        base_env["AUTH_PROVIDER"] = "none"
        base_env["ADMIN_TOKEN"] = ADMIN_TOKEN
        base_env["SERVICE_TOKEN"] = SERVICE_TOKEN
        base_env["CATALOG_SERVICE_URL"] = CATALOG_URL

        print("\n[INFO] Iniciando catalog-service (8001) e rental-service (8002) com ADMIN_TOKEN e SERVICE_TOKEN...")
        cat_fp = open(cat_log_path, "w", encoding="utf-8")
        ren_fp = open(ren_log_path, "w", encoding="utf-8")
        cat_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(CATALOG_PORT)],
            cwd=str(CATALOG_SRC),
            env=base_env,
            stdout=cat_fp,
            stderr=subprocess.STDOUT,
        )
        ren_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(RENTAL_PORT)],
            cwd=str(RENTAL_SRC),
            env=base_env,
            stdout=ren_fp,
            stderr=subprocess.STDOUT,
        )
        wait_healthy(CATALOG_URL)
        wait_healthy(RENTAL_URL)

        # 2. Geração automática e eco de X-Request-ID
        print("\n[2/5] Testando geração automática e eco de X-Request-ID...")
        st, _, hdrs = req(f"{CATALOG_URL}/health")
        assert st == 200
        auto_id = hdrs.get("x-request-id") or hdrs.get("X-Request-ID")
        assert auto_id and len(auto_id) >= 8, f"X-Request-ID não gerado automaticamente: {hdrs}"

        custom_id = "trace-e4-issue48-12345"
        st2, body2, hdrs2 = req(
            f"{RENTAL_URL}/rentals",
            method="POST",
            headers={"X-Request-ID": custom_id},
            body={
                "renter_name": "Observer Tester",
                "renter_email": "observer@gamerent.com",
                "game_id": 1,
                "rental_days": 2,
            },
        )
        assert st2 == 201, f"Falha ao criar locação: {st2} {body2}"
        echo_id = hdrs2.get("x-request-id") or hdrs2.get("X-Request-ID")
        assert echo_id == custom_id, f"Esperava X-Request-ID={custom_id}, obteve {echo_id}"
        print(f"  [OK] X-Request-ID gerado ({auto_id}) e propagado no eco ({echo_id}).")

        # 3. Proteção de /metrics e emissão de [SECURITY_AUDIT]
        print("\n[3/5] Testando proteção de GET /metrics e auditoria [SECURITY_AUDIT]...")
        st_unauth, _, _ = req(f"{RENTAL_URL}/metrics", headers={"X-Request-ID": "audit-unauth-001"})
        assert st_unauth == 401, f"Esperava 401 sem credencial em /metrics, obteve {st_unauth}"

        st_forb, _, _ = req(
            f"{CATALOG_URL}/games/1/reserve",
            method="POST",
            headers={"X-Service-Token": "token-errado", "X-Request-ID": "audit-forb-002"},
            body={"rental_id": "x", "renter_name": "Invader"},
        )
        assert st_forb == 403, f"Esperava 403 com SERVICE_TOKEN inválido, obteve {st_forb}"
        print("  [OK] Bloqueios 401 (/metrics) e 403 (/reserve) confirmados.")

        # 4. Leitura de GET /metrics com X-Admin-Token e X-Service-Token
        print("\n[4/5] Validando payload completo de GET /metrics em ambos os serviços...")
        st_m_cat, m_cat, _ = req(f"{CATALOG_URL}/metrics", headers={"X-Admin-Token": ADMIN_TOKEN})
        assert st_m_cat == 200, f"Esperava 200 em catalog /metrics com X-Admin-Token: {st_m_cat}"
        assert m_cat["service"] == "catalog-service"
        assert m_cat["http"]["total"] >= 2
        assert m_cat["http"]["4xx"] >= 1
        assert m_cat["security"]["security_blocked_total"] >= 1
        assert "sqs" in m_cat

        st_m_ren, m_ren, _ = req(f"{RENTAL_URL}/metrics", headers={"X-Service-Token": SERVICE_TOKEN})
        assert st_m_ren == 200, f"Esperava 200 em rental /metrics com X-Service-Token: {st_m_ren}"
        assert m_ren["service"] == "rental-service"
        assert m_ren["http"]["total"] >= 2
        assert m_ren["http"]["2xx"] >= 1
        assert m_ren["security"]["security_blocked_total"] >= 1
        assert "circuit_breaker" in m_ren["resilience"]
        assert "retry" in m_ren["resilience"]
        assert "sqs" in m_ren
        print(
            f"  [OK] /metrics validado: catalog(total={m_cat['http']['total']}, p95={m_cat['http']['p95_ms']}ms, "
            f"sec_blocked={m_cat['security']['security_blocked_total']}) | "
            f"rental(total={m_ren['http']['total']}, p95={m_ren['http']['p95_ms']}ms, "
            f"sec_blocked={m_ren['security']['security_blocked_total']})"
        )

        # 5. Verificação de correlação ponta a ponta e [SECURITY_AUDIT] nos logs
        print("\n[5/5] Verificando propagação ponta a ponta de REQ_ID e [SECURITY_AUDIT] nos logs...")
        stop_proc(ren_proc)
        stop_proc(cat_proc)
        ren_fp.close()
        cat_fp.close()

        cat_logs = cat_log_path.read_text(encoding="utf-8", errors="ignore")
        ren_logs = ren_log_path.read_text(encoding="utf-8", errors="ignore")

        assert f"[REQ_ID={custom_id}]" in ren_logs, "REQ_ID ausente nos logs do rental-service"
        assert f"[REQ_ID={custom_id}]" in cat_logs, "REQ_ID não propagado nos logs do catalog-service"
        assert "[SECURITY_AUDIT]" in ren_logs and "audit-unauth-001" in ren_logs, "SECURITY_AUDIT ausente no rental-service"
        assert "[SECURITY_AUDIT]" in cat_logs and "audit-forb-002" in cat_logs, "SECURITY_AUDIT ausente no catalog-service"
        assert "token-errado" not in cat_logs, "Token inválido não pode vazar nos logs!"
        assert ADMIN_TOKEN not in ren_logs and SERVICE_TOKEN not in cat_logs, "Segredos não podem vazar nos logs!"
        print(f"  [OK] Mesmo [REQ_ID={custom_id}] confirmado nos logs de rental e catalog + [SECURITY_AUDIT] sem vazamento de segredos.")

        print("\n" + "=" * 78)
        print("  TODOS OS CRITÉRIOS DE ACEITE DA ISSUE #48 FORAM ATENDIDOS COM SUCESSO!")
        print("=" * 78)
    finally:
        stop_proc(ren_proc)
        stop_proc(cat_proc)
        for p in (cat_log_path, ren_log_path):
            try:
                p.unlink(missing_ok=True)
            except Exception:
                pass


if __name__ == "__main__":
    main()
