#!/usr/bin/env python3
"""
Suíte E2E — Entrega Final (Issue #78): Saga do Carrinho, Ciclo de Vida, Avaliações, Busca e Privacidade.

Cobre:
  1. Saga do Carrinho (POST /rentals/checkout e GET /rentals/sagas/{saga_id}):
     - Checkout de 2 jogos com sucesso + Lamport monotônico;
     - Idempotência por idempotency_key;
     - Rollback por conflito 409 (1º jogo compensado para AVAILABLE + Saga COMPENSATED);
     - Rollback por falha de pagamento (simulate_payment_failure=true -> 402 + Saga COMPENSATED);
     - Concorrência cruzada anti-deadlock ([A, B] vs [B, A] simultâneos).
  2. Cancelamento (POST /rentals/{id}/cancel), Devolução (POST /rentals/{id}/return) e Avaliações
     (POST /rentals/{id}/review + GET /games/{id}/reviews).
  3. Busca textual q (case/accent-insensitive), privacidade (sem current_rental_id/current_renter_name,
     MAINTENANCE oculto -> 404 público / 200 admin) e bloqueio 409 ao editar jogo RENTED.
  4. Autorização com AUTH_PROVIDER=cognito (JWKS simulado): devolução pelo locador (owner_id),
     rejeição de terceiro em /return e /review (403/404).

Respeita SQS_ENDPOINT_URL do ambiente (no CI exercita o transporte SQS não-bloqueante com ElasticMQ).
"""

import base64
import concurrent.futures
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT = Path(__file__).resolve().parent.parent
CATALOG_SRC = ROOT / "services" / "catalog-service" / "src"
RENTAL_SRC = ROOT / "services" / "rental-service" / "src"

ADMIN_TOKEN = "e2e-admin-secret-78"
SERVICE_TOKEN = "e2e-service-secret-78"

REGION, POOL, CLIENT = "sa-east-1", "sa-east-1_TESTPOOL78", "test-client-78"
ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}"
KID = "chave-78"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64(n: int) -> str:
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


PUB = KEY.public_key().public_numbers()
JWKS = {"keys": [{"kty": "RSA", "kid": KID, "use": "sig", "alg": "RS256", "n": _b64(PUB.n), "e": _b64(PUB.e)}]}


class JwksHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(JWKS).encode())

    def log_message(self, *_):
        pass


def make_token(sub: str, email: str, name: str, groups=None) -> str:
    now = int(time.time())
    claims = {
        "sub": sub,
        "email": email,
        "name": name,
        "iss": ISSUER,
        "aud": CLIENT,
        "token_use": "id",
        "iat": now,
        "exp": now + 3600,
    }
    if groups:
        claims["cognito:groups"] = groups
    return jwt.encode(claims, KEY, algorithm="RS256", headers={"kid": KID})


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def req(url: str, method: str = "GET", body=None, headers: dict = None, token: str = None, timeout: float = 12.0):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json"} if body is not None else {}
    if headers:
        hdrs.update(headers)
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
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


def _base_env(catalog_url: str, *, use_cognito: bool = False, jwks_url: str = "", queue_suffix: str = "") -> dict:
    env = os.environ.copy()
    # Se SQS_ENDPOINT_URL estiver definido (ex.: ElasticMQ no CI), exercita o transporte SQS não-bloqueante!
    if env.get("SQS_ENDPOINT_URL"):
        env["USE_SQS"] = "true"
        if queue_suffix:
            env["CATALOG_REQUESTS_QUEUE_NAME"] = f"{env.get('CATALOG_REQUESTS_QUEUE_NAME', 'ci_e5_catalog_requests')}_{queue_suffix}"
            env["RENTAL_RESPONSES_QUEUE_NAME"] = f"{env.get('RENTAL_RESPONSES_QUEUE_NAME', 'ci_e5_rental_responses')}_{queue_suffix}"
            env["CATALOG_DLQ_NAME"] = f"{env.get('CATALOG_DLQ_NAME', 'ci_e5_catalog_dlq')}_{queue_suffix}"
    else:
        env["USE_SQS"] = "false"

    env["ADMIN_TOKEN"] = ADMIN_TOKEN
    env["SERVICE_TOKEN"] = SERVICE_TOKEN
    env["CATALOG_SERVICE_URL"] = catalog_url
    if use_cognito:
        env["AUTH_PROVIDER"] = "cognito"
        env["COGNITO_REGION"] = REGION
        env["COGNITO_USER_POOL_ID"] = POOL
        env["COGNITO_CLIENT_ID"] = CLIENT
        env["COGNITO_JWKS_URL"] = jwks_url
    else:
        env["AUTH_PROVIDER"] = "none"
    return env


def run_auth_authorization_suite() -> None:
    """Bloco 8: valida devolução pelo locador (owner_id) e bloqueio de terceiro em /return e /review com Cognito simulado."""
    print("\n[8/8] Testando autorização com Cognito simulado (devolução pelo locador e bloqueio de terceiro em /return e /review)...")
    jwks_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), JwksHandler)
    jwks_port = jwks_srv.server_address[1]
    threading.Thread(target=jwks_srv.serve_forever, daemon=True).start()

    cat_port = _free_port()
    ren_port = _free_port()
    cat_url = f"http://127.0.0.1:{cat_port}"
    ren_url = f"http://127.0.0.1:{ren_port}"
    env = _base_env(cat_url, use_cognito=True, jwks_url=f"http://127.0.0.1:{jwks_port}/jwks.json", queue_suffix="auth")

    cat_proc = None
    ren_proc = None
    try:
        cat_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(cat_port)],
            cwd=str(CATALOG_SRC),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ren_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(ren_port)],
            cwd=str(RENTAL_SRC),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        wait_healthy(cat_url)
        wait_healthy(ren_url)

        # Jogo 1 pertence a owner_id="locador-001"
        owner_tok = make_token("locador-001", "ana.locadora@gamerent.com", "Ana Paula")
        renter_tok = make_token("locatario-001", "bruno.locatario@gamerent.com", "Bruno")
        stranger_tok = make_token("terceiro-999", "intruso@gamerent.com", "Intruso")

        # Locatário aluga Jogo 1
        st_r, r_body, _ = req(
            f"{ren_url}/rentals",
            method="POST",
            token=renter_tok,
            body={"renter_name": "Bruno", "renter_email": "bruno.locatario@gamerent.com", "game_id": 1, "rental_days": 2},
        )
        assert st_r == 201, f"Falha ao criar locação autenticada: {st_r} {r_body}"
        rid = r_body["rental_id"]

        # Terceiro tenta devolver -> bloqueado (403 ou 404)
        st_str_ret, _, _ = req(f"{ren_url}/rentals/{rid}/return", method="POST", token=stranger_tok)
        assert st_str_ret in (403, 404), f"Terceiro deveria ser bloqueado no /return, obteve {st_str_ret}"

        # Locador (owner_id="locador-001") confirma devolução -> 200 COMPLETED
        st_own_ret, own_ret_body, _ = req(f"{ren_url}/rentals/{rid}/return", method="POST", token=owner_tok)
        assert st_own_ret == 200 and own_ret_body["status"] == "COMPLETED", (
            f"Locador deveria conseguir confirmar devolução: {st_own_ret} {own_ret_body}"
        )

        # Terceiro tenta avaliar a locação concluída -> 403
        st_str_rev, _, _ = req(
            f"{ren_url}/rentals/{rid}/review",
            method="POST",
            token=stranger_tok,
            body={"rating": 1, "comment": "Review indevida"},
        )
        assert st_str_rev in (403, 404), f"Terceiro deveria ser bloqueado no /review (403/404), obteve {st_str_rev}"

        # Locador também não pode avaliar o próprio jogo como se fosse o locatário -> 403
        st_own_rev, _, _ = req(
            f"{ren_url}/rentals/{rid}/review",
            method="POST",
            token=owner_tok,
            body={"rating": 5, "comment": "Auto-avaliacao"},
        )
        assert st_own_rev == 403, f"Locador não deveria avaliar locação como locatário (403), obteve {st_own_rev}"

        # Locatário avalia com sucesso -> 201
        st_ren_rev, _, _ = req(
            f"{ren_url}/rentals/{rid}/review",
            method="POST",
            token=renter_tok,
            body={"rating": 5, "comment": "Jogo impecável!"},
        )
        assert st_ren_rev in (200, 201), f"Locatário deveria conseguir avaliar: {st_ren_rev}"
        print("  [OK] Devolução pelo locador (200), bloqueio de terceiro em /return e /review e avaliação do locatário validados!")
    finally:
        stop_proc(ren_proc)
        stop_proc(cat_proc)
        jwks_srv.shutdown()


def main() -> None:
    print("=" * 82)
    print("  SUÍTE E2E — ISSUE #78: SAGA DO CARRINHO, CICLO DE VIDA, AVALIAÇÕES & PRIVACIDADE")
    print("=" * 82)

    cat_port = _free_port()
    ren_port = _free_port()
    cat_url = f"http://127.0.0.1:{cat_port}"
    ren_url = f"http://127.0.0.1:{ren_port}"
    env = _base_env(cat_url, use_cognito=False, queue_suffix="main")
    transport = f"SQS ({env['SQS_ENDPOINT_URL']})" if env.get("USE_SQS") == "true" else "HTTP RPC"

    cat_proc = None
    ren_proc = None
    try:
        print(f"\n[INFO] Subindo catalog-service ({cat_port}) e rental-service ({ren_port}) via {transport}...")
        cat_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(cat_port)],
            cwd=str(CATALOG_SRC),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ren_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(ren_port)],
            cwd=str(RENTAL_SRC),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        wait_healthy(cat_url)
        wait_healthy(ren_url)

        # ------------------------------------------------------------------
        # 1. Saga do Carrinho: sucesso + Lamport + idempotência
        # ------------------------------------------------------------------
        print("\n[1/8] Testando Saga do Carrinho (2 jogos), Lamport monotônico e idempotência...")
        idem_key = f"idem-{uuid.uuid4().hex[:10]}"
        checkout_payload = {
            "items": [
                {"game_id": 1, "rental_days": 2},
                {"game_id": 2, "rental_days": 3},
            ],
            "payment_method": "PIX",
            "idempotency_key": idem_key,
            "renter_name": "Saga Tester",
            "renter_email": "saga@gamerent.com",
            "lamport_clock": 100,
        }
        st1, saga1, _ = req(f"{ren_url}/rentals/checkout", method="POST", body=checkout_payload)
        assert st1 == 201, f"Esperava 201 no checkout, obteve {st1}: {saga1}"
        assert saga1["status"] == "COMPLETED"
        assert len(saga1["rental_ids"]) == 2
        assert saga1["lamport_clock"] > 100
        saga_id_1 = saga1["saga_id"]

        st_s, saga_get, _ = req(f"{ren_url}/rentals/sagas/{saga_id_1}")
        assert st_s == 200 and saga_get["saga_id"] == saga_id_1

        st1_dup, saga1_dup, _ = req(f"{ren_url}/rentals/checkout", method="POST", body=checkout_payload)
        assert st1_dup in (200, 201), f"Replay idempotente falhou: {st1_dup} {saga1_dup}"
        assert saga1_dup["saga_id"] == saga_id_1
        assert saga1_dup["rental_ids"] == saga1["rental_ids"]
        print(f"  [OK] Saga {saga_id_1} concluída (Lamport={saga1['lamport_clock']}) e idempotência validada.")

        # ------------------------------------------------------------------
        # 2. Saga Rollback por conflito 409 + Rollback por falha de pagamento (COMPENSATED)
        # ------------------------------------------------------------------
        print("\n[2/8] Testando Rollback da Saga (409 e falha de pagamento) + log COMPENSATED...")
        # Jogo 3 (AVAILABLE) tem ID menor que Jogo 4 (RENTED no seed), garantindo que a Saga
        # (que ordena game_ids para evitar deadlock) reserve o Jogo 3, falhe no Jogo 4 (409)
        # e execute a compensação reversa real do Jogo 3 de volta para AVAILABLE.
        st_c, body_c, _ = req(
            f"{ren_url}/rentals/checkout",
            method="POST",
            body={
                "items": [{"game_id": 3, "rental_days": 2}, {"game_id": 4, "rental_days": 1}],
                "payment_method": "PIX",
                "renter_name": "Conflito Saga",
                "renter_email": "conflito@gamerent.com",
            },
        )
        assert st_c == 409, f"Esperava 409 em conflito da Saga, obteve {st_c}: {body_c}"
        assert body_c.get("status") == "COMPENSATED", f"Esperava status COMPENSATED: {body_c}"
        saga_c_id = body_c["saga_id"]
        st_sc, saga_c_log, _ = req(f"{ren_url}/rentals/sagas/{saga_c_id}")
        assert st_sc == 200 and saga_c_log["status"] == "COMPENSATED"
        assert any(step["action"] == "COMPENSATE" and step["status"] == "COMPENSATED" for step in saga_c_log["steps"])
        _, g3, _ = req(f"{cat_url}/games/3")
        assert g3["status"] == "AVAILABLE", f"Jogo 3 deveria ter voltado para AVAILABLE após rollback: {g3}"

        st_p, body_p, _ = req(
            f"{ren_url}/rentals/checkout",
            method="POST",
            body={
                "items": [{"game_id": 3, "rental_days": 1}, {"game_id": 5, "rental_days": 1}],
                "payment_method": "CREDIT_CARD",
                "simulate_payment_failure": True,
                "renter_name": "Pagamento Falhou",
                "renter_email": "payfail@gamerent.com",
            },
        )
        assert st_p == 402, f"Esperava 402 em pagamento recusado simulado, obteve {st_p}: {body_p}"
        assert body_p.get("status") == "COMPENSATED"
        _, g3_after, _ = req(f"{cat_url}/games/3")
        _, g5_after, _ = req(f"{cat_url}/games/5")
        assert g3_after["status"] == "AVAILABLE" and g5_after["status"] == "AVAILABLE"
        print(f"  [OK] Rollback compensatório validado em 409 (Saga {saga_c_id}=COMPENSATED) e 402 pagamento.")

        # ------------------------------------------------------------------
        # 3. Concorrência cruzada anti-deadlock ([3, 5] vs [5, 3])
        # ------------------------------------------------------------------
        print("\n[3/8] Testando concorrência cruzada anti-deadlock ([3, 5] vs [5, 3])...")

        def run_cross(order, name):
            return req(
                f"{ren_url}/rentals/checkout",
                method="POST",
                body={
                    "items": [{"game_id": gid, "rental_days": 1} for gid in order],
                    "payment_method": "PIX",
                    "renter_name": name,
                    "renter_email": f"{name.lower()}@gamerent.com",
                },
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(run_cross, [3, 5], "CrossA")
            f2 = pool.submit(run_cross, [5, 3], "CrossB")
            r1 = f1.result(timeout=15)
            r2 = f2.result(timeout=15)

        statuses = sorted([r1[0], r2[0]])
        assert statuses == [201, 409], f"Esperava [201, 409] na concorrência cruzada, obteve {statuses}"
        _, g3_c, _ = req(f"{cat_url}/games/3")
        _, g5_c, _ = req(f"{cat_url}/games/5")
        assert g3_c["status"] == "RENTED" and g5_c["status"] == "RENTED"
        print("  [OK] Concorrência cruzada concluída sem deadlock: exatamente 1 venceu (201) e 1 compensou (409).")

        # ------------------------------------------------------------------
        # 4. Bloqueio 409 ao editar jogo RENTED + Privacidade pública
        # ------------------------------------------------------------------
        print("\n[4/8] Testando privacidade pública e bloqueio 409 ao editar jogo RENTED...")
        st_g1, g1_pub, _ = req(f"{cat_url}/games/1")
        assert st_g1 == 200
        assert g1_pub.get("current_rental_id") is None, f"current_rental_id vazou na resposta pública: {g1_pub}"
        assert g1_pub.get("current_renter_name") is None, f"current_renter_name vazou na resposta pública: {g1_pub}"
        assert "latitude" not in g1_pub and "longitude" not in g1_pub

        st_edit, _, _ = req(
            f"{cat_url}/games/1",
            method="PATCH",
            headers={"X-Admin-Token": ADMIN_TOKEN},
            body={"price_per_day": 99.0},
        )
        assert st_edit == 409, f"Esperava 409 ao editar jogo RENTED, obteve {st_edit}"
        print("  [OK] Campos privados omitidos no catálogo público e edição de jogo RENTED bloqueada com 409.")

        # ------------------------------------------------------------------
        # 5. Cancelamento (CONFIRMED -> CANCELLED; 409 após COMPLETED)
        # ------------------------------------------------------------------
        print("\n[5/8] Testando cancelamento de locação (POST /rentals/{id}/cancel)...")
        rental_id_1 = saga1["rental_ids"][0]
        rental_id_2 = saga1["rental_ids"][1]

        st_can, can_body, _ = req(f"{ren_url}/rentals/{rental_id_2}/cancel", method="POST")
        assert st_can == 200 and can_body["status"] == "CANCELLED", f"Cancelamento falhou: {st_can} {can_body}"
        _, g2_after, _ = req(f"{cat_url}/games/2")
        assert g2_after["status"] == "AVAILABLE"
        print(f"  [OK] Cancelamento confirmado ({rental_id_2} -> CANCELLED) e Jogo 2 restaurado para AVAILABLE.")

        # ------------------------------------------------------------------
        # 6. Devolução e Avaliações (400 antes, 201 depois, 409 duplicada)
        # ------------------------------------------------------------------
        print("\n[6/8] Testando devolução (X-Admin-Token) e fluxo completo de avaliações...")
        st_rev_early, _, _ = req(
            f"{ren_url}/rentals/{rental_id_1}/review",
            method="POST",
            body={"rating": 5, "comment": "Tentativa precoce"},
        )
        assert st_rev_early == 400, f"Esperava 400 ao avaliar locação CONFIRMED, obteve {st_rev_early}"

        st_ret, ret_body, _ = req(
            f"{ren_url}/rentals/{rental_id_1}/return",
            method="POST",
            headers={"X-Admin-Token": ADMIN_TOKEN},
        )
        assert st_ret == 200 and ret_body["status"] == "COMPLETED"

        st_can_after, _, _ = req(f"{ren_url}/rentals/{rental_id_1}/cancel", method="POST")
        assert st_can_after == 409, f"Esperava 409 ao cancelar locação COMPLETED, obteve {st_can_after}"

        st_rev, rev_body, _ = req(
            f"{ren_url}/rentals/{rental_id_1}/review",
            method="POST",
            body={"rating": 5, "comment": "Excelente estado das peças!"},
        )
        assert st_rev in (200, 201), f"Falha ao avaliar locação concluída: {st_rev} {rev_body}"

        st_rev_dup, _, _ = req(
            f"{ren_url}/rentals/{rental_id_1}/review",
            method="POST",
            body={"rating": 4, "comment": "Duplicada"},
        )
        assert st_rev_dup == 409, f"Esperava 409 em avaliação duplicada, obteve {st_rev_dup}"

        st_revs, revs_list, _ = req(f"{cat_url}/games/1/reviews")
        assert st_revs == 200 and len(revs_list) >= 1
        _, g1_rated, _ = req(f"{cat_url}/games/1")
        assert g1_rated.get("reviews_count", 0) >= 1 and g1_rated.get("average_rating", 0) == 5.0
        print("  [OK] Devolução, bloqueio de cancelamento pós-devolução e avaliações (400/201/409 + média) validados.")

        # ------------------------------------------------------------------
        # 7. Busca textual q (acentos/case) e MAINTENANCE (404 público / 200 admin)
        # ------------------------------------------------------------------
        print("\n[7/8] Testando busca textual q (acentos/maiúsculas) e visibilidade MAINTENANCE...")
        q_encoded = urllib.parse.quote("CATÁN")
        st_q, q_games, _ = req(f"{cat_url}/games?q={q_encoded}")
        assert st_q == 200 and any(g["id"] == 1 for g in q_games), f"Busca q=CATÁN falhou: {q_games}"

        st_q_nb, q_nb, _ = req(f"{cat_url}/games/nearby?lat=-23.5505&lon=-46.6333&radius_km=50&q={q_encoded}")
        assert st_q_nb == 200 and any(g["id"] == 1 for g in q_nb)

        st_m, _, _ = req(
            f"{cat_url}/games/2/status",
            method="PATCH",
            headers={"X-Admin-Token": ADMIN_TOKEN},
            body={"status": "MAINTENANCE"},
        )
        assert st_m == 200
        st_m_pub, _, _ = req(f"{cat_url}/games/2")
        assert st_m_pub == 404, f"Jogo MAINTENANCE deveria retornar 404 para anônimo, obteve {st_m_pub}"
        st_m_adm, g2_adm, _ = req(f"{cat_url}/games/2", headers={"X-Admin-Token": ADMIN_TOKEN})
        assert st_m_adm == 200 and g2_adm["status"] == "MAINTENANCE"
        print("  [OK] Busca textual q (acentos/case) e ocultação MAINTENANCE (404 público / 200 admin) validados.")
    finally:
        stop_proc(ren_proc)
        stop_proc(cat_proc)

    # 8. Autorização Cognito (devolução pelo locador + bloqueio de terceiros)
    run_auth_authorization_suite()

    print("\n" + "=" * 82)
    print("  TODOS OS 8 BLOCOS DE FLUXOS COMPLETOS DA ENTREGA FINAL (ISSUE #78) PASSARAM!")
    print("=" * 82)


if __name__ == "__main__":
    main()
