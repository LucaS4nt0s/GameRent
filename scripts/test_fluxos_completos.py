#!/usr/bin/env python3
"""
Suíte E2E — Entrega Final (Issue #78): Saga do Carrinho, Ciclo de Vida, Avaliações, Busca e Privacidade.

Cobre:
  1. Saga do Carrinho (POST /rentals/checkout e GET /rentals/sagas/{saga_id}):
     - Checkout de 2 jogos com sucesso + Lamport monotônico;
     - Idempotência por idempotency_key;
     - Rollback por conflito 409 (1º jogo compensado de volta para AVAILABLE);
     - Rollback por falha de pagamento (simulate_payment_failure=true);
     - Concorrência cruzada anti-deadlock ([A, B] vs [B, A] simultâneos).
  2. Cancelamento (POST /rentals/{id}/cancel), Devolução (POST /rentals/{id}/return) e Avaliações
     (POST /rentals/{id}/review + GET /games/{id}/reviews).
  3. Busca textual q (case/accent-insensitive), privacidade (sem current_rental_id/current_renter_name,
     MAINTENANCE oculto -> 404 público / 200 admin) e bloqueio 409 ao editar jogo RENTED.
"""

import concurrent.futures
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATALOG_SRC = ROOT / "services" / "catalog-service" / "src"
RENTAL_SRC = ROOT / "services" / "rental-service" / "src"

CATALOG_PORT = 8001
RENTAL_PORT = 8002
CATALOG_URL = f"http://127.0.0.1:{CATALOG_PORT}"
RENTAL_URL = f"http://127.0.0.1:{RENTAL_PORT}"

ADMIN_TOKEN = "e2e-admin-secret-78"
SERVICE_TOKEN = "e2e-service-secret-78"


def req(url: str, method: str = "GET", body=None, headers: dict = None, timeout: float = 12.0):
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
    print("=" * 82)
    print("  SUÍTE E2E — ISSUE #78: SAGA DO CARRINHO, CICLO DE VIDA, AVALIAÇÕES & PRIVACIDADE")
    print("=" * 82)

    env = os.environ.copy()
    env.pop("SQS_ENDPOINT_URL", None)
    env["USE_SQS"] = "false"
    env["AUTH_PROVIDER"] = "none"
    env["ADMIN_TOKEN"] = ADMIN_TOKEN
    env["SERVICE_TOKEN"] = SERVICE_TOKEN
    env["CATALOG_SERVICE_URL"] = CATALOG_URL

    cat_proc = None
    ren_proc = None
    try:
        print("\n[INFO] Subindo catalog-service (8001) e rental-service (8002)...")
        cat_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(CATALOG_PORT)],
            cwd=str(CATALOG_SRC),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ren_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(RENTAL_PORT)],
            cwd=str(RENTAL_SRC),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        wait_healthy(CATALOG_URL)
        wait_healthy(RENTAL_URL)

        # ------------------------------------------------------------------
        # 1. Saga do Carrinho: sucesso + Lamport + idempotência
        # ------------------------------------------------------------------
        print("\n[1/7] Testando Saga do Carrinho (2 jogos), Lamport monotônico e idempotência...")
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
        st1, saga1, _ = req(f"{RENTAL_URL}/rentals/checkout", method="POST", body=checkout_payload)
        assert st1 == 201, f"Esperava 201 no checkout, obteve {st1}: {saga1}"
        assert saga1["status"] == "COMPLETED"
        assert len(saga1["rental_ids"]) == 2
        assert saga1["lamport_clock"] > 100
        saga_id_1 = saga1["saga_id"]

        # Consulta log da Saga
        st_s, saga_get, _ = req(f"{RENTAL_URL}/rentals/sagas/{saga_id_1}")
        assert st_s == 200 and saga_get["saga_id"] == saga_id_1

        # Idempotência: repetir com mesma idempotency_key não duplica
        st1_dup, saga1_dup, _ = req(f"{RENTAL_URL}/rentals/checkout", method="POST", body=checkout_payload)
        assert st1_dup in (200, 201), f"Replay idempotente falhou: {st1_dup} {saga1_dup}"
        assert saga1_dup["saga_id"] == saga_id_1
        assert saga1_dup["rental_ids"] == saga1["rental_ids"]
        print(f"  [OK] Saga {saga_id_1} concluída (Lamport={saga1['lamport_clock']}) e idempotência validada.")

        # ------------------------------------------------------------------
        # 2. Saga Rollback por conflito 409 + Rollback por falha de pagamento
        # ------------------------------------------------------------------
        print("\n[2/7] Testando Rollback da Saga por conflito 409 e por falha de pagamento...")
        # Jogo 3 disponível + Jogo 1 já RENTED -> deve compensar Jogo 3 de volta para AVAILABLE
        st_c, body_c, _ = req(
            f"{RENTAL_URL}/rentals/checkout",
            method="POST",
            body={
                "items": [{"game_id": 3, "rental_days": 2}, {"game_id": 1, "rental_days": 1}],
                "payment_method": "PIX",
                "renter_name": "Conflito Saga",
                "renter_email": "conflito@gamerent.com",
            },
        )
        assert st_c == 409, f"Esperava 409 em conflito da Saga, obteve {st_c}: {body_c}"
        _, g3, _ = req(f"{CATALOG_URL}/games/3")
        assert g3["status"] == "AVAILABLE", f"Jogo 3 deveria ter voltado para AVAILABLE após rollback: {g3}"

        # Falha de pagamento simulada em [3, 5] -> ambos voltam para AVAILABLE
        st_p, body_p, _ = req(
            f"{RENTAL_URL}/rentals/checkout",
            method="POST",
            body={
                "items": [{"game_id": 3, "rental_days": 1}, {"game_id": 5, "rental_days": 1}],
                "payment_method": "CARD",
                "simulate_payment_failure": True,
                "renter_name": "Pagamento Falhou",
                "renter_email": "payfail@gamerent.com",
            },
        )
        assert st_p in (402, 409, 422, 502), f"Esperava erro de pagamento simulado, obteve {st_p}: {body_p}"
        _, g3_after, _ = req(f"{CATALOG_URL}/games/3")
        _, g5_after, _ = req(f"{CATALOG_URL}/games/5")
        assert g3_after["status"] == "AVAILABLE" and g5_after["status"] == "AVAILABLE"
        print("  [OK] Rollback compensatório validado tanto em conflito 409 quanto em falha de pagamento.")

        # ------------------------------------------------------------------
        # 3. Concorrência cruzada anti-deadlock ([3, 5] vs [5, 3])
        # ------------------------------------------------------------------
        print("\n[3/7] Testando concorrência cruzada anti-deadlock ([3, 5] vs [5, 3])...")

        def run_cross(order, name):
            return req(
                f"{RENTAL_URL}/rentals/checkout",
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
        _, g3_c, _ = req(f"{CATALOG_URL}/games/3")
        _, g5_c, _ = req(f"{CATALOG_URL}/games/5")
        assert g3_c["status"] == "RENTED" and g5_c["status"] == "RENTED"
        print("  [OK] Concorrência cruzada concluída sem deadlock: exatamente 1 venceu (201) e 1 compensou (409).")

        # ------------------------------------------------------------------
        # 4. Bloqueio 409 ao editar jogo RENTED + Privacidade pública
        # ------------------------------------------------------------------
        print("\n[4/7] Testando privacidade pública e bloqueio 409 ao editar jogo RENTED...")
        st_g1, g1_pub, _ = req(f"{CATALOG_URL}/games/1")
        assert st_g1 == 200
        assert g1_pub.get("current_rental_id") is None, f"current_rental_id vazou na resposta pública: {g1_pub}"
        assert g1_pub.get("current_renter_name") is None, f"current_renter_name vazou na resposta pública: {g1_pub}"
        assert "latitude" not in g1_pub and "longitude" not in g1_pub

        st_edit, _, _ = req(
            f"{CATALOG_URL}/games/1",
            method="PATCH",
            headers={"X-Admin-Token": ADMIN_TOKEN},
            body={"price_per_day": 99.0},
        )
        assert st_edit == 409, f"Esperava 409 ao editar jogo RENTED, obteve {st_edit}"
        print("  [OK] Campos privados omitidos no catálogo público e edição de jogo RENTED bloqueada com 409.")

        # ------------------------------------------------------------------
        # 5. Cancelamento (CONFIRMED -> CANCELLED; 409 após COMPLETED)
        # ------------------------------------------------------------------
        print("\n[5/7] Testando cancelamento de locação (POST /rentals/{id}/cancel)...")
        rental_id_1 = saga1["rental_ids"][0]  # Jogo 1
        rental_id_2 = saga1["rental_ids"][1]  # Jogo 2

        st_can, can_body, _ = req(f"{RENTAL_URL}/rentals/{rental_id_2}/cancel", method="POST")
        assert st_can == 200 and can_body["status"] == "CANCELLED", f"Cancelamento falhou: {st_can} {can_body}"
        _, g2_after, _ = req(f"{CATALOG_URL}/games/2")
        assert g2_after["status"] == "AVAILABLE"
        print(f"  [OK] Cancelamento confirmado ({rental_id_2} -> CANCELLED) e Jogo 2 restaurado para AVAILABLE.")

        # ------------------------------------------------------------------
        # 6. Devolução e Avaliações (400 antes, 201 depois, 409 duplicada)
        # ------------------------------------------------------------------
        print("\n[6/7] Testando devolução (X-Admin-Token) e fluxo completo de avaliações...")
        # Avaliar antes de concluir -> 400
        st_rev_early, _, _ = req(
            f"{RENTAL_URL}/rentals/{rental_id_1}/review",
            method="POST",
            body={"rating": 5, "comment": "Tentativa precoce"},
        )
        assert st_rev_early == 400, f"Esperava 400 ao avaliar locação CONFIRMED, obteve {st_rev_early}"

        # Devolução via X-Admin-Token
        st_ret, ret_body, _ = req(
            f"{RENTAL_URL}/rentals/{rental_id_1}/return",
            method="POST",
            headers={"X-Admin-Token": ADMIN_TOKEN},
        )
        assert st_ret == 200 and ret_body["status"] == "COMPLETED"

        # Cancelar após COMPLETED -> 409
        st_can_after, _, _ = req(f"{RENTAL_URL}/rentals/{rental_id_1}/cancel", method="POST")
        assert st_can_after == 409, f"Esperava 409 ao cancelar locação COMPLETED, obteve {st_can_after}"

        # Avaliar após COMPLETED -> 201
        st_rev, rev_body, _ = req(
            f"{RENTAL_URL}/rentals/{rental_id_1}/review",
            method="POST",
            body={"rating": 5, "comment": "Excelente estado das peças!"},
        )
        assert st_rev in (200, 201), f"Falha ao avaliar locação concluída: {st_rev} {rev_body}"

        # Avaliação duplicada -> 409
        st_rev_dup, _, _ = req(
            f"{RENTAL_URL}/rentals/{rental_id_1}/review",
            method="POST",
            body={"rating": 4, "comment": "Duplicada"},
        )
        assert st_rev_dup == 409, f"Esperava 409 em avaliação duplicada, obteve {st_rev_dup}"

        # Verifica GET /games/1/reviews e average_rating
        st_revs, revs_list, _ = req(f"{CATALOG_URL}/games/1/reviews")
        assert st_revs == 200 and len(revs_list) >= 1
        _, g1_rated, _ = req(f"{CATALOG_URL}/games/1")
        assert g1_rated.get("reviews_count", 0) >= 1 and g1_rated.get("average_rating", 0) == 5.0
        print("  [OK] Devolução, bloqueio de cancelamento pós-devolução e avaliações (400/201/409 + média) validados.")

        # ------------------------------------------------------------------
        # 7. Busca textual q (acentos/case) e MAINTENANCE (404 público / 200 admin)
        # ------------------------------------------------------------------
        print("\n[7/7] Testando busca textual q (acentos/maiúsculas) e visibilidade MAINTENANCE...")
        q_encoded = urllib.parse.quote("CATÁN")
        st_q, q_games, _ = req(f"{CATALOG_URL}/games?q={q_encoded}")
        assert st_q == 200 and any(g["id"] == 1 for g in q_games), f"Busca q=CATÁN falhou: {q_games}"

        st_q_nb, q_nb, _ = req(f"{CATALOG_URL}/games/nearby?lat=-23.5505&lon=-46.6333&radius_km=50&q={q_encoded}")
        assert st_q_nb == 200 and any(g["id"] == 1 for g in q_nb)

        # Coloca Jogo 2 em MAINTENANCE -> anônimo recebe 404, admin recebe 200
        st_m, _, _ = req(
            f"{CATALOG_URL}/games/2/status",
            method="PATCH",
            headers={"X-Admin-Token": ADMIN_TOKEN},
            body={"status": "MAINTENANCE"},
        )
        assert st_m == 200
        st_m_pub, _, _ = req(f"{CATALOG_URL}/games/2")
        assert st_m_pub == 404, f"Jogo MAINTENANCE deveria retornar 404 para anônimo, obteve {st_m_pub}"
        st_m_adm, g2_adm, _ = req(f"{CATALOG_URL}/games/2", headers={"X-Admin-Token": ADMIN_TOKEN})
        assert st_m_adm == 200 and g2_adm["status"] == "MAINTENANCE"
        print("  [OK] Busca textual q (acentos/case) e ocultação MAINTENANCE (404 público / 200 admin) validados.")

        print("\n" + "=" * 82)
        print("  TODOS OS FLUXOS COMPLETOS DA ENTREGA FINAL (ISSUE #78) FORAM VALIDADOS!")
        print("=" * 82)
    finally:
        stop_proc(ren_proc)
        stop_proc(cat_proc)


if __name__ == "__main__":
    main()
