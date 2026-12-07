"""Self-check da issue #42 (RF-07): Hardening de Backend, Anti-Injeção, S2S Token e Auto-Aluguel.

Sobe instâncias locais efêmeras de catalog-service e rental-service (via HTTP S2S sem precisar
de Docker/SQS) e valida:
  1. Rejeição HTTP 422 para SQLi, NoSQLi, XSS, caracteres de controle e limites Pydantic;
  2. Proteção anti-SSRF em image_url (https obrigatório + bloqueio de loopback/RFC1918/169.254);
  3. Ocultação de /docs, /redoc e /openapi.json com PRODUCTION_AWS=true + mascaramento de erro 503;
  4. Envio de X-Service-Token nas chamadas HTTP S2S e bloqueio direto sem token (403);
  5. Bloqueio de auto-aluguel (403 Forbidden) por user.sub e por owner_id == renter_email.
"""

from __future__ import annotations

import base64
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

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REGION, POOL, CLIENT = "sa-east-1", "sa-east-1_TESTPOOL42", "test-client-42"
ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}"
SERVICE_TOKEN = "segredo-s2s-issue42"
KID = "chave-42"

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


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


def make_token(sub: str, email: str, groups: list[str] | None = None) -> str:
    now = int(time.time())
    claims = {
        "sub": sub,
        "email": email,
        "name": sub.title(),
        "iss": ISSUER,
        "aud": CLIENT,
        "token_use": "id",
        "iat": now,
        "exp": now + 3600,
    }
    if groups:
        claims["cognito:groups"] = groups
    return jwt.encode(claims, KEY, algorithm="RS256", headers={"kid": KID})


def req(url: str, method: str = "GET", body=None, tok: str | None = None, headers=None):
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
        try:
            parsed = json.loads(raw) if raw else {}
        except Exception:
            parsed = {"raw": raw.decode(errors="replace")}
        return e.code, parsed


def wait(url: str):
    for _ in range(60):
        try:
            urllib.request.urlopen(f"{url}/health", timeout=1)
            return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f"{url} não subiu")


def start_service(service: str, port: int, extra_env: dict[str, str]):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = os.path.join(root, "services", service, "src")
    env = {**os.environ, **extra_env}
    for k in ("DYNAMODB_ENDPOINT_URL", "USE_DYNAMODB", "SQS_ENDPOINT_URL", "USE_SQS", "ADMIN_TOKEN"):
        env.pop(k, None)
    return subprocess.Popen(
        [sys.executable, "-B", "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=src,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def check(label: str, got, expected):
    ok = got in expected if isinstance(expected, set) else got == expected
    print(f"  {'[OK]' if ok else '[FALHOU]'} {label}: {got}")
    assert ok, f"{label}: esperado {expected}, obtido {got}"


def run_security_suite():
    jwks_port = _free_port()
    cat_port = _free_port()
    rent_port = _free_port()
    catalog_url = f"http://127.0.0.1:{cat_port}"
    rental_url = f"http://127.0.0.1:{rent_port}"

    srv = http.server.HTTPServer(("127.0.0.1", jwks_port), JwksHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    common_env = {
        "AUTH_PROVIDER": "cognito",
        "COGNITO_REGION": REGION,
        "COGNITO_USER_POOL_ID": POOL,
        "COGNITO_CLIENT_ID": CLIENT,
        "COGNITO_JWKS_URL": f"http://127.0.0.1:{jwks_port}/jwks.json",
        "SERVICE_TOKEN": SERVICE_TOKEN,
        "CATALOG_SERVICE_URL": catalog_url,
        "ENABLE_SQS_CONSUMER": "false",
    }
    procs = [start_service("catalog-service", cat_port, common_env)]
    wait(catalog_url)
    procs.append(start_service("rental-service", rent_port, common_env))
    wait(rental_url)

    ana = make_token("ana-sub", "ana@exemplo.com")
    bia = make_token("bia-sub", "bia@exemplo.com")

    base_game = {
        "title": "Azul",
        "description": "Jogo abstrato de azulejos.",
        "category": "Abstrato",
        "price_per_day": 15.0,
        "owner_id": "ana-sub",
        "owner_name": "Ana",
        "latitude": -23.55,
        "longitude": -46.63,
    }
    base_rental = {
        "renter_name": "Bia",
        "renter_email": "bia@exemplo.com",
        "game_id": 1,
        "rental_days": 3,
    }

    try:
        print("[1] Limites Pydantic e Anti-Injeção (XSS / SQLi / NoSQLi / Query)")
        check("XSS script em title", req(f"{catalog_url}/games", "POST", {**base_game, "title": "<script>alert(1)</script>"}, ana)[0], 422)
        check("XSS onerror em description", req(f"{catalog_url}/games", "POST", {**base_game, "description": "<img src=x onerror=alert(1)>"}, ana)[0], 422)
        check("XSS javascript: em title", req(f"{catalog_url}/games", "POST", {**base_game, "title": "javascript:alert(1)"}, ana)[0], 422)
        check("SQLi OR 1=1 em title", req(f"{catalog_url}/games", "POST", {**base_game, "title": "' OR '1'='1"}, ana)[0], 422)
        check("SQLi UNION SELECT em category", req(f"{catalog_url}/games", "POST", {**base_game, "category": "Estrategia UNION SELECT * FROM users"}, ana)[0], 422)
        check("SQLi DROP TABLE em description", req(f"{catalog_url}/games", "POST", {**base_game, "description": "legal; DROP TABLE games;"}, ana)[0], 422)
        check("SQLi -- em owner_name", req(f"{catalog_url}/games", "POST", {**base_game, "owner_name": "Ana -- admin"}, ana)[0], 422)
        for desc_ok in (
            "Catan -- edição 2020",
            "Dixit /* expansão */",
            "Mecânica: draft; update de cartas; delete as anotações",
        ):
            check(f"aceita descrição legítima ({desc_ok[:24]}...)", req(f"{catalog_url}/games", "POST", {**base_game, "description": desc_ok}, ana)[0], 201)
        check("NoSQLi $ne em title", req(f"{catalog_url}/games", "POST", {**base_game, "title": '{"$ne": ""}'}, ana)[0], 422)
        check("Log injection CRLF em title", req(f"{catalog_url}/games", "POST", {**base_game, "title": "Azul\r\n[INFO] forged"}, ana)[0], 422)
        check("Query category=$where", req(f"{catalog_url}/games?category={urllib.parse.quote('$where')}")[0], 422)
        nosql_q = urllib.parse.quote('{"$ne":""}')
        check("Query renter_email JSON $ne", req(f"{rental_url}/rentals?renter_email={nosql_q}", tok=bia)[0], 422)

        check("title > 120 chars", req(f"{catalog_url}/games", "POST", {**base_game, "title": "A" * 121}, ana)[0], 422)
        check("price_per_day > 5000", req(f"{catalog_url}/games", "POST", {**base_game, "price_per_day": 5000.01}, ana)[0], 422)
        check("rental_days > 30", req(f"{rental_url}/rentals", "POST", {**base_rental, "rental_days": 31}, bia)[0], 422)
        check("renter_email inválido", req(f"{rental_url}/rentals", "POST", {**base_rental, "renter_email": "nao-e-email"}, bia)[0], 422)

        print("[2] Anti-SSRF em image_url")
        ssrf_urls = [
            "http://images.unsplash.com/photo-1.jpg",
            "https://169.254.169.254/latest/meta-data/",
            "https://localhost/admin",
            "https://127.0.0.1/secret",
            "https://10.0.0.1/internal",
            "https://172.16.0.1/internal",
            "https://192.168.1.1/router",
            "https://catalog.gamerent.internal/health",
            "https://[::1]/loopback",
            "https://127.1/secret",
            "https://0177.0.0.1/secret",
            "https://127.0.0.1.nip.io/secret",
        ]
        for bad_url in ssrf_urls:
            check(f"bloqueia SSRF {bad_url}", req(f"{catalog_url}/games", "POST", {**base_game, "image_url": bad_url}, ana)[0], 422)

        s_ok, game_ok = req(
            f"{catalog_url}/games",
            "POST",
            {**base_game, "image_url": "https://images.unsplash.com/photo-1610890716171-6b1bb98ffd09?auto=format"},
            ana,
        )
        check("aceita HTTPS público válido", s_ok, 201)

        print("[3] HTTP S2S com X-Service-Token + Bloqueio de Auto-Aluguel")
        check("reserve direto sem X-Service-Token dá 403", req(f"{catalog_url}/games/1/reserve", "POST", {"rental_id": "r-unauth", "renter_name": "X"}, bia)[0], 403)
        s_direct_self, body_direct_self = req(
            f"{catalog_url}/games/{game_ok['id']}/reserve",
            "POST",
            {"rental_id": "r-self", "renter_name": "Ana", "renter_id": "ana-sub"},
            headers={"X-Service-Token": SERVICE_TOKEN},
        )
        check("reserve S2S auto-aluguel expõe error_code=SELF_RENTAL", (s_direct_self, body_direct_self.get("error_code")), (403, "SELF_RENTAL"))
        check("auto-aluguel (ana alugando jogo da ana) dá 403", req(f"{rental_url}/rentals", "POST", {**base_rental, "game_id": game_ok["id"]}, ana)[0], 403)
        _, game_check = req(f"{catalog_url}/games/{game_ok['id']}")
        check("jogo continua AVAILABLE após tentativa de auto-aluguel", game_check["status"], "AVAILABLE")

        s_rent, rental_ok = req(f"{rental_url}/rentals", "POST", {**base_rental, "game_id": game_ok["id"]}, bia)
        check("Bia aluga jogo da Ana via HTTP S2S com X-Service-Token", s_rent, 201)
        s_ret, ret_ok = req(f"{rental_url}/rentals/{rental_ok['rental_id']}/return", "POST", tok=bia)
        check("Bia devolve jogo via HTTP S2S com X-Service-Token", (s_ret, ret_ok.get("status")), (200, "COMPLETED"))
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=5)
        srv.shutdown()


def run_prod_and_masking_suite():
    print("[4] PRODUCTION_AWS=true oculta /docs e mascara erros 503 internos")
    cat_port = _free_port()
    rent_port = _free_port()
    dead_port = _free_port()
    catalog_url = f"http://127.0.0.1:{cat_port}"
    rental_url = f"http://127.0.0.1:{rent_port}"

    procs = [
        start_service("catalog-service", cat_port, {"PRODUCTION_AWS": "true", "ENABLE_SQS_CONSUMER": "false"}),
        start_service(
            "rental-service",
            rent_port,
            {"PRODUCTION_AWS": "true", "ENABLE_SQS_CONSUMER": "false", "CATALOG_SERVICE_URL": f"http://127.0.0.1:{dead_port}"},
        ),
    ]
    try:
        wait(catalog_url)
        wait(rental_url)
        for base, name in ((catalog_url, "catalog"), (rental_url, "rental")):
            for doc_path in ("/docs", "/redoc", "/openapi.json"):
                check(f"{name}{doc_path} oculto (404)", req(f"{base}{doc_path}")[0], 404)

        s_503, body_503 = req(
            f"{rental_url}/rentals",
            "POST",
            {"renter_name": "Teste", "renter_email": "teste@exemplo.com", "game_id": 1, "rental_days": 2},
        )
        check("falha S2S retorna 503", s_503, 503)
        detail = str(body_503.get("detail", ""))
        check("503 mascara detalhes internos de conexão", ("127.0.0.1" not in detail and "httpx" not in detail.lower()), True)
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=5)


def run_email_self_rental_suite():
    print("[5] Bloqueio de auto-aluguel por owner_id == renter_email (modo dev)")
    cat_port = _free_port()
    rent_port = _free_port()
    catalog_url = f"http://127.0.0.1:{cat_port}"
    rental_url = f"http://127.0.0.1:{rent_port}"
    procs = [
        start_service("catalog-service", cat_port, {"AUTH_PROVIDER": "none", "ENABLE_SQS_CONSUMER": "false"}),
        start_service("rental-service", rent_port, {"AUTH_PROVIDER": "none", "ENABLE_SQS_CONSUMER": "false", "CATALOG_SERVICE_URL": catalog_url}),
    ]
    try:
        wait(catalog_url)
        wait(rental_url)
        s_g, g = req(
            f"{catalog_url}/games",
            "POST",
            {
                "title": "Carcassonne",
                "description": "Colocação de peças.",
                "category": "Família",
                "price_per_day": 14.0,
                "owner_id": "dono@exemplo.com",
                "owner_name": "Dono",
                "latitude": -23.55,
                "longitude": -46.63,
            },
        )
        check("cria jogo com owner_id=e-mail", s_g, 201)
        s_self, _ = req(
            f"{rental_url}/rentals",
            "POST",
            {"renter_name": "Dono", "renter_email": "dono@exemplo.com", "game_id": g["id"], "rental_days": 2},
        )
        check("bloqueia auto-aluguel por e-mail (403)", s_self, 403)
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=5)


if __name__ == "__main__":
    run_security_suite()
    run_prod_and_masking_suite()
    run_email_self_rental_suite()
    print("\nOK: Todos os cenários da issue #42 (RF-07) validados!")
