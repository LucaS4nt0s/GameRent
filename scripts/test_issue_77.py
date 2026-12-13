"""Self-check da Issue #77: Saga do Carrinho, Cancelamento, Devolução pelo Locador,
Avaliações, Busca `q`, Privacidade/MAINTENANCE/RENTED e Consistência DB-first.

Sobe catalog-service e rental-service localmente (HTTP S2S + Cognito JWT simulado via JWKS)
e valida todos os critérios de aceite da Issue #77 sem depender de AWS/Docker.
"""
from __future__ import annotations

import base64
import concurrent.futures
import http.server
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

CATALOG, RENTAL = "http://127.0.0.1:8101", "http://127.0.0.1:8102"
REGION, POOL, CLIENT = "sa-east-1", "sa-east-1_TEST77", "test-client-77"
ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}"
JWKS_PORT = 8199
SERVICE_TOKEN = "svc-token-77"
ADMIN_TOKEN = "adm-token-77"
KID = "kid-77"

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64(n: int) -> str:
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


PUB = KEY.public_key().public_numbers()
JWKS = {"keys": [{"kty": "RSA", "kid": KID, "use": "sig", "alg": "RS256", "n": _b64(PUB.n), "e": _b64(PUB.e)}]}


class JwksHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(JWKS).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def token(sub: str, email: str, name: str, groups: list[str] | None = None) -> str:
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


def req(url, method="GET", body=None, tok=None, headers=None):
    h = {"Content-Type": "application/json", **(headers or {})}
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=15) as x:
            raw = x.read()
            return x.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, (json.loads(raw) if raw else {})


def wait(url):
    for _ in range(60):
        try:
            urllib.request.urlopen(f"{url}/health", timeout=1)
            return
        except Exception:
            time.sleep(0.3)
    raise RuntimeError(f"{url} não subiu")


def start(service: str, port: int):
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "services", service, "src")
    env = {
        **os.environ,
        "AUTH_PROVIDER": "cognito",
        "COGNITO_REGION": REGION,
        "COGNITO_USER_POOL_ID": POOL,
        "COGNITO_CLIENT_ID": CLIENT,
        "COGNITO_JWKS_URL": f"http://127.0.0.1:{JWKS_PORT}/jwks.json",
        "SERVICE_TOKEN": SERVICE_TOKEN,
        "ADMIN_TOKEN": ADMIN_TOKEN,
        "CATALOG_SERVICE_URL": CATALOG,
        "USE_SQS": "false",
        "ENABLE_SQS_CONSUMER": "false",
    }
    env.pop("SQS_ENDPOINT_URL", None)
    env.pop("DYNAMODB_ENDPOINT_URL", None)
    env.pop("USE_DYNAMODB", None)
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=src,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def check(label, cond, detail=""):
    print(f"  {'[OK]' if cond else '[FALHOU]'} {label}" + (f" ({detail})" if detail else ""))
    assert cond, f"FALHOU: {label} ({detail})"


if __name__ == "__main__":
    srv = http.server.HTTPServer(("127.0.0.1", JWKS_PORT), JwksHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    procs = [start("catalog-service", 8101)]
    wait(CATALOG)
    procs.append(start("rental-service", 8102))
    wait(RENTAL)

    ana = token("ana-sub", "ana@exemplo.com", "Ana Silva")
    bia = token("bia-sub", "bia@exemplo.com", "Bia Costa")
    carla = token("carla-sub", "carla@exemplo.com", "Carla Dias")
    admin = token("adm-sub", "admin@exemplo.com", "Admin", ["admin"])
    adm_hdr = {"X-Admin-Token": ADMIN_TOKEN}

    try:
        print("[1] Busca por texto `q`, privacidade (PII), MAINTENANCE em GET /games/{id} e bloqueio de edição RENTED")
        s, jogos_q = req(f"{CATALOG}/games?q=estrategia")
        check("GET /games?q=estrategia (sem acento) retorna jogos de Estratégia", s == 200 and len(jogos_q) >= 2, len(jogos_q))
        s, nearby_q = req(f"{CATALOG}/games/nearby?lat=-23.5505&lon=-46.6333&max_km=30&q=catan")
        check("GET /games/nearby?q=catan retorna Catan", s == 200 and len(nearby_q) == 1 and nearby_q[0]["id"] == 1)

        # Ana anuncia um jogo
        s, g_ana = req(
            f"{CATALOG}/games",
            "POST",
            {
                "title": "Dune Imperium",
                "description": "Deck-building estratégico em Arrakis",
                "category": "Estratégia",
                "price_per_day": 30.0,
                "owner_id": "ana-sub",
                "owner_name": "Ana Silva",
                "latitude": -23.5505,
                "longitude": -46.6333,
            },
            ana,
        )
        check("Ana cadastra jogo", s == 201, s)
        gid_ana = g_ana["id"]

        # Pausa MAINTENANCE -> 404 para anônimo e terceiro, 200 para dono e admin
        check("Ana pausa jogo", req(f"{CATALOG}/games/{gid_ana}/status", "PATCH", {"status": "MAINTENANCE"}, ana)[0] == 200)
        check("GET /games/{id} MAINTENANCE -> 404 anônimo", req(f"{CATALOG}/games/{gid_ana}")[0] == 404)
        check("GET /games/{id} MAINTENANCE -> 404 terceiro (Bia)", req(f"{CATALOG}/games/{gid_ana}", tok=bia)[0] == 404)
        check("GET /games/{id} MAINTENANCE -> 200 dono (Ana)", req(f"{CATALOG}/games/{gid_ana}", tok=ana)[0] == 200)
        check("GET /games/{id} MAINTENANCE -> 200 admin (X-Admin-Token)", req(f"{CATALOG}/games/{gid_ana}", headers=adm_hdr)[0] == 200)
        check("Ana reativa jogo", req(f"{CATALOG}/games/{gid_ana}/status", "PATCH", {"status": "AVAILABLE"}, ana)[0] == 200)

        # Bia aluga jogo da Ana -> PII oculta para público, visível para dono/admin; edição bloqueada (409)
        s, rent_bia = req(
            f"{RENTAL}/rentals",
            "POST",
            {"renter_name": "Bia Costa", "renter_email": "bia@exemplo.com", "game_id": gid_ana, "rental_days": 2},
            bia,
        )
        check("Bia aluga jogo da Ana", s == 201, s)
        rid_bia = rent_bia["rental_id"]

        _, g_pub = req(f"{CATALOG}/games/{gid_ana}")
        check("PII oculta em GET /games/{id} público", g_pub["current_rental_id"] is None and g_pub["current_renter_name"] is None)
        _, g_list_pub = req(f"{CATALOG}/games")
        g_in_list = next(g for g in g_list_pub if g["id"] == gid_ana)
        check("PII oculta em GET /games público", g_in_list["current_rental_id"] is None and g_in_list["current_renter_name"] is None)
        _, g_owner = req(f"{CATALOG}/games/{gid_ana}", tok=ana)
        check("PII visível para dono", g_owner["current_rental_id"] == rid_bia and g_owner["current_renter_name"] == "Bia Costa")
        _, g_adm = req(f"{CATALOG}/games/{gid_ana}", headers=adm_hdr)
        check("PII visível para admin", g_adm["current_rental_id"] == rid_bia)

        check(
            "PUT /games/{id} bloqueado com 409 quando RENTED",
            req(f"{CATALOG}/games/{gid_ana}", "PUT", {"price_per_day": 35.0}, ana)[0] == 409,
        )

        print("[2] Devolução pelo Locador + X-Admin-Token + Avaliações 1–5 estrelas")
        check("Avaliação antes de COMPLETED -> 400", req(f"{RENTAL}/rentals/{rid_bia}/review", "POST", {"rating": 5}, bia)[0] == 400)
        check("GET /rentals/{id} aceita X-Admin-Token sem JWT", req(f"{RENTAL}/rentals/{rid_bia}", headers=adm_hdr)[0] == 200)
        check("Terceiro (Carla) não devolve -> 404", req(f"{RENTAL}/rentals/{rid_bia}/return", "POST", tok=carla)[0] == 404)
        s, ret_owner = req(f"{RENTAL}/rentals/{rid_bia}/return", "POST", tok=ana)
        check("Locador (Ana) confirma devolução -> 200 COMPLETED", s == 200 and ret_owner["status"] == "COMPLETED", s)
        check("Cancelar após COMPLETED -> 409", req(f"{RENTAL}/rentals/{rid_bia}/cancel", "POST", tok=bia)[0] == 409)

        # Avaliação
        check("Terceiro (Carla) não avalia -> 403", req(f"{RENTAL}/rentals/{rid_bia}/review", "POST", {"rating": 5}, carla)[0] == 403)
        check("Dono (Ana) não avalia -> 403", req(f"{RENTAL}/rentals/{rid_bia}/review", "POST", {"rating": 5}, ana)[0] == 403)
        s, rev = req(f"{RENTAL}/rentals/{rid_bia}/review", "POST", {"rating": 5, "comment": "Excelente estado!"}, bia)
        check("Locatário (Bia) avalia locação COMPLETED -> 201", s == 201 and rev["rating"] == 5, s)
        check("Avaliação duplicada -> 409", req(f"{RENTAL}/rentals/{rid_bia}/review", "POST", {"rating": 4}, bia)[0] == 409)
        _, rent_after_rev = req(f"{RENTAL}/rentals/{rid_bia}", tok=bia)
        check("Locação marcada com reviewed=True", rent_after_rev["reviewed"] is True)
        s, revs_list = req(f"{CATALOG}/games/{gid_ana}/reviews")
        check(
            "GET /games/{id}/reviews lista avaliação sem e-mail",
            s == 200 and len(revs_list) == 1 and "email" not in json.dumps(revs_list[0]).lower(),
            revs_list,
        )
        _, g_rated = req(f"{CATALOG}/games/{gid_ana}")
        check("average_rating=5.0 e reviews_count=1 no catálogo", g_rated["average_rating"] == 5.0 and g_rated["reviews_count"] == 1)

        print("[3] Cancelamento de locação CONFIRMED (POST /rentals/{id}/cancel)")
        s, r_cancel = req(
            f"{RENTAL}/rentals",
            "POST",
            {"renter_name": "Bia Costa", "renter_email": "bia@exemplo.com", "game_id": gid_ana, "rental_days": 1},
            bia,
        )
        check("Bia cria locação para cancelar", s == 201)
        rid_c = r_cancel["rental_id"]
        check("Locador não cancela locação -> 403", req(f"{RENTAL}/rentals/{rid_c}/cancel", "POST", tok=ana)[0] == 403)
        s, cancelled = req(f"{RENTAL}/rentals/{rid_c}/cancel", "POST", tok=bia)
        check("Bia cancela locação -> 200 CANCELLED + cancelled_at", s == 200 and cancelled["status"] == "CANCELLED" and cancelled["cancelled_at"])
        check("Cancelamento idempotente -> 200", req(f"{RENTAL}/rentals/{rid_c}/cancel", "POST", tok=bia)[0] == 200)
        check("Devolução após CANCELLED -> 409", req(f"{RENTAL}/rentals/{rid_c}/return", "POST", tok=bia)[0] == 409)
        _, g_free = req(f"{CATALOG}/games/{gid_ana}")
        check("Jogo voltou para AVAILABLE após cancelamento", g_free["status"] == "AVAILABLE")

        print("[4] Saga Orquestrada (POST /rentals/checkout + GET /rentals/sagas/{id})")
        # 4a. Sucesso + Idempotência
        idem = "idem-checkout-001"
        s, saga_ok = req(
            f"{RENTAL}/rentals/checkout",
            "POST",
            {
                "items": [{"game_id": 3, "rental_days": 2}, {"game_id": 1, "rental_days": 3}],
                "payment_method": "PIX",
                "idempotency_key": idem,
            },
            bia,
        )
        check("Checkout 2 jogos -> 201 COMPLETED", s == 201 and saga_ok["status"] == "COMPLETED" and len(saga_ok["rentals"]) == 2, s)
        reserve_order = [st["game_id"] for st in saga_ok["steps"] if st["action"] == "RESERVE"]
        check("Ordenação determinística anti-deadlock [1, 3]", reserve_order == [1, 3], reserve_order)
        clocks = [st["lamport_clock"] for st in saga_ok["steps"]]
        check("Lamport clock monotonicamente crescente nas etapas", clocks == sorted(clocks) and len(set(clocks)) == len(clocks), clocks)

        s_rep, saga_rep = req(
            f"{RENTAL}/rentals/checkout",
            "POST",
            {
                "items": [{"game_id": 3, "rental_days": 2}, {"game_id": 1, "rental_days": 3}],
                "payment_method": "PIX",
                "idempotency_key": idem,
            },
            bia,
        )
        check("Replay idempotente retorna mesma saga_id sem duplicar", s_rep == 201 and saga_rep["saga_id"] == saga_ok["saga_id"] and saga_rep["idempotent_replay"] is True)

        s_get, saga_get = req(f"{RENTAL}/rentals/sagas/{saga_ok['saga_id']}", tok=bia)
        check("GET /rentals/sagas/{id} pelo dono -> 200", s_get == 200 and saga_get["saga_id"] == saga_ok["saga_id"])
        check("GET /rentals/sagas/{id} por terceiro -> 404", req(f"{RENTAL}/rentals/sagas/{saga_ok['saga_id']}", tok=carla)[0] == 404)
        check("GET /rentals/sagas/{id} por X-Admin-Token -> 200", req(f"{RENTAL}/rentals/sagas/{saga_ok['saga_id']}", headers=adm_hdr)[0] == 200)

        # 4b. Rollback por conflito 409 (jogo 2 disponível + jogo 4 já alugado)
        s_409, body_409 = req(
            f"{RENTAL}/rentals/checkout",
            "POST",
            {
                "items": [{"game_id": 2, "rental_days": 2}, {"game_id": 4, "rental_days": 1}],
                "payment_method": "CREDIT_CARD",
                "idempotency_key": "idem-409-001",
            },
            carla,
        )
        check("Rollback por conflito -> 409 + status COMPENSATED + failed_game_id=4", s_409 == 409 and body_409["status"] == "COMPENSATED" and body_409["failed_game_id"] == 4, (s_409, body_409.get("status")))
        _, g2_after = req(f"{CATALOG}/games/2")
        check("Jogo 2 voltou para AVAILABLE via compensação automática", g2_after["status"] == "AVAILABLE")

        # Replay idempotente de Saga COMPENSATED retorna mesmo 409 + saga_id
        s_409_rep, body_409_rep = req(
            f"{RENTAL}/rentals/checkout",
            "POST",
            {
                "items": [{"game_id": 2, "rental_days": 2}, {"game_id": 4, "rental_days": 1}],
                "payment_method": "CREDIT_CARD",
                "idempotency_key": "idem-409-001",
            },
            carla,
        )
        check("Replay idempotente de Saga COMPENSATED -> mesmo 409 e saga_id", s_409_rep == 409 and body_409_rep["saga_id"] == body_409["saga_id"] and body_409_rep["idempotent_replay"] is True)

        # 4c. Rollback por falha de pagamento simulada (bloqueado para comum -> 403; permitido para admin -> 402 + compensação reversa)
        check(
            "simulate_payment_failure=true bloqueado para usuário comum -> 403",
            req(
                f"{RENTAL}/rentals/checkout",
                "POST",
                {"items": [{"game_id": 2, "rental_days": 1}, {"game_id": 5, "rental_days": 1}], "simulate_payment_failure": True},
                carla,
            )[0] == 403,
        )
        s_402, body_402 = req(
            f"{RENTAL}/rentals/checkout",
            "POST",
            {
                "items": [{"game_id": 5, "rental_days": 1}, {"game_id": 2, "rental_days": 1}],
                "payment_method": "DEBIT_CARD",
                "simulate_payment_failure": True,
            },
            admin,
        )
        comp_order = [st["game_id"] for st in body_402["steps"] if st["action"] == "COMPENSATE"]
        check("Falha de pagamento (admin) -> 402 + compensação em ordem reversa [5, 2]", s_402 == 402 and body_402["status"] == "COMPENSATED" and comp_order == [5, 2], (s_402, comp_order))
        check("Jogos 2 e 5 voltaram para AVAILABLE", req(f"{CATALOG}/games/2")[1]["status"] == "AVAILABLE" and req(f"{CATALOG}/games/5")[1]["status"] == "AVAILABLE")

        # 4d. Concorrência cruzada [101, 102] vs [102, 101] (anti-deadlock)
        def _race(pair, tok):
            return req(
                f"{RENTAL}/rentals/checkout",
                "POST",
                {"items": [{"game_id": pair[0], "rental_days": 1}, {"game_id": pair[1], "rental_days": 1}], "payment_method": "PIX"},
                tok,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_race, (101, 102), bia)
            f2 = pool.submit(_race, (102, 101), carla)
            r1, r2 = f1.result(), f2.result()
        statuses = sorted([r1[0], r2[0]])
        check("Concorrência cruzada [101,102] vs [102,101] -> exatamente 1 vence (201) e 1 faz rollback (409)", statuses == [201, 409], statuses)

        # 4e. Duplo clique simultâneo com a mesma idempotency_key -> apenas 1 Saga executa
        def _dbl():
            return req(
                f"{RENTAL}/rentals/checkout",
                "POST",
                {
                    "items": [{"game_id": 103, "rental_days": 1}, {"game_id": 104, "rental_days": 1}],
                    "payment_method": "PIX",
                    "idempotency_key": "idem-race-001",
                },
                bia,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            d1, d2 = pool.submit(_dbl), pool.submit(_dbl)
            res_d1, res_d2 = d1.result(), d2.result()
        s_dbl = sorted([res_d1[0], res_d2[0]])
        check(
            "Duplo clique simultâneo com mesma idempotency_key -> mesma saga_id sem execução dupla",
            s_dbl in ([201, 201], [201, 409]) and res_d1[1]["saga_id"] == res_d2[1]["saga_id"],
            (s_dbl, res_d1[1].get("saga_id"), res_d2[1].get("saga_id")),
        )

        print("\nOK: Todos os critérios de aceite da Issue #77 validados com sucesso!")
    finally:
        for p in procs:
            p.terminate()
        srv.shutdown()
