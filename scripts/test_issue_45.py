"""Self-check da issue #45 (FB-04): Histórico de Locações Recebidas pelo Locador e Isolamento no Rental-Service.

Valida:
  1. Repositório DynamoDB (FakeRentalsTable): gravação/leitura de owner_id e owner_name,
     filtro combinável por owner_id/game_id/status e compatibilidade com itens legados sem owner_id;
  2. Fluxo HTTP E2E com AUTH_PROVIDER=cognito (catalog-service + rental-service):
     - POST /rentals grava e retorna owner_id/owner_name do dono real do jogo;
     - GET /rentals?role=owner isola exclusivamente ao user.sub (ignora owner_id/renter_email falsos);
     - GET /rentals?role=renter (e default) isola ao user.email (ignora owner_id de terceiros);
     - GET /rentals?role=invalido -> 422;
     - GET /rentals/{id}: 200 para locatário, dono do jogo e admin; 404 para terceiros;
     - POST /rentals/{id}/return: 404 para terceiros, 403 para locador dono do jogo, 200 para locatário;
     - Admin filtra livremente por owner_id, renter_email, game_id e status;
  3. Modo AUTH_PROVIDER=none: GET /rentals?role=owner sem owner_id retorna [], com owner_id filtra corretamente.
"""

from __future__ import annotations

import base64
import copy
import http.server
import importlib
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

import jwt
from boto3.dynamodb.conditions import And, Attr, Equals
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
RENTAL_SRC = ROOT / "services" / "rental-service" / "src"

REGION, POOL, CLIENT = "sa-east-1", "sa-east-1_TESTPOOL45", "test-client-45"
ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}"
SERVICE_TOKEN = "segredo-s2s-issue45"
KID = "chave-45"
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


def make_token(sub: str, email: str, name: str, groups: list[str] | None = None) -> str:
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


def check(label: str, cond: bool, detail: str = ""):
    print(f"  {'[OK]' if cond else '[FALHOU]'} {label}{f' ({detail})' if detail else ''}")
    assert cond, f"{label} falhou{f': {detail}' if detail else ''}"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def req(url: str, method: str = "GET", body=None, tok: str | None = None, headers=None):
    h = {"Content-Type": "application/json", **(headers or {})}
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=15) as x:
            raw = x.read()
            if not raw:
                return x.status, None
            return x.status, json.loads(raw)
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


class FakeRentalsTable:
    """Tabela DynamoDB em memória que avalia FilterExpression (Equals / And) do boto3."""

    def __init__(self):
        self.items: dict[str, dict] = {}

    @staticmethod
    def _eval_cond(cond, item: dict) -> bool:
        if cond is None:
            return True
        if isinstance(cond, And):
            return all(FakeRentalsTable._eval_cond(sub, item) for sub in cond._values)
        if isinstance(cond, Equals):
            attr_obj, expected = cond._values
            name = attr_obj.name if isinstance(attr_obj, Attr) else str(attr_obj)
            val = item.get(name)
            if isinstance(val, Decimal) and isinstance(expected, int):
                return int(val) == expected
            return val == expected
        raise NotImplementedError(f"Condição não suportada no mock: {type(cond)}")

    def put_item(self, Item: dict, **_kwargs):
        self.items[Item["rental_id"]] = copy.deepcopy(Item)

    def get_item(self, Key: dict, **_kwargs):
        item = self.items.get(Key["rental_id"])
        return {"Item": copy.deepcopy(item)} if item is not None else {}

    def scan(self, **kwargs):
        fexp = kwargs.get("FilterExpression")
        out = [copy.deepcopy(it) for it in self.items.values() if self._eval_cond(fexp, it)]
        return {"Items": out}


@contextmanager
def _isolated_rental_import(extra_env: dict[str, str]):
    saved_env = os.environ.copy()
    saved_modules = sys.modules.copy()
    saved_path = list(sys.path)
    try:
        for k in list(sys.modules):
            if k in {"app", "database", "models", "auth", "catalog_client", "naming", "lamport_clock", "security_validators"}:
                sys.modules.pop(k, None)
        os.environ.update(extra_env)
        sys.path.insert(0, str(RENTAL_SRC))
        yield
    finally:
        sys.path[:] = saved_path
        for k in list(sys.modules):
            if k not in saved_modules:
                sys.modules.pop(k, None)
        sys.modules.update(saved_modules)
        os.environ.clear()
        os.environ.update(saved_env)


def run_repository_suite():
    print("[1] Repositório DynamoDB (owner_id/owner_name, scan_rentals e itens legados)")
    env = {
        "AUTH_PROVIDER": "none",
        "DYNAMODB_ENDPOINT_URL": "",
        "USE_DYNAMODB": "false",
        "USE_SQS": "false",
    }
    with _isolated_rental_import(env):
        db_mod = importlib.import_module("database")
        models_mod = importlib.import_module("models")

        fake_table = FakeRentalsTable()
        repo = db_mod.RentalsRepository()
        repo._enabled = True
        repo._table = fake_table

        repo.put_rental({
            "rental_id": "11111111-1111-4111-8111-111111111111",
            "game_id": 10,
            "game_title": "Catan",
            "owner_id": "owner-a",
            "owner_name": "Alice",
            "renter_name": "Carlos",
            "renter_email": "carlos@test.com",
            "rental_days": 3,
            "daily_rate": 15.0,
            "total_price": 45.0,
            "status": models_mod.RentalStatus.CONFIRMED,
            "lamport_clock": 2,
            "created_at": "2026-12-01T10:00:00+00:00",
            "returned_at": None,
        })
        repo.put_rental({
            "rental_id": "22222222-2222-4222-8222-222222222222",
            "game_id": 11,
            "game_title": "Root",
            "owner_id": "owner-a",
            "owner_name": "Alice",
            "renter_name": "Diana",
            "renter_email": "diana@test.com",
            "rental_days": 2,
            "daily_rate": 20.0,
            "total_price": 40.0,
            "status": models_mod.RentalStatus.COMPLETED,
            "lamport_clock": 4,
            "created_at": "2026-12-01T11:00:00+00:00",
            "returned_at": "2026-12-02T11:00:00+00:00",
        })
        repo.put_rental({
            "rental_id": "33333333-3333-4333-8333-333333333333",
            "game_id": 12,
            "game_title": "Dixit",
            "owner_id": "owner-b",
            "owner_name": "Bruno",
            "renter_name": "Carlos",
            "renter_email": "carlos@test.com",
            "rental_days": 1,
            "daily_rate": 12.0,
            "total_price": 12.0,
            "status": models_mod.RentalStatus.CONFIRMED,
            "lamport_clock": 5,
            "created_at": "2026-12-01T12:00:00+00:00",
            "returned_at": None,
        })
        # Item legado sem owner_id/owner_name gravado no DynamoDB antes da #45
        fake_table.items["44444444-4444-4444-8444-444444444444"] = {
            "rental_id": "44444444-4444-4444-8444-444444444444",
            "game_id": Decimal("1"),
            "game_title": "Legado",
            "renter_name": "Carlos",
            "renter_email": "carlos@test.com",
            "rental_days": Decimal("1"),
            "daily_rate": Decimal("10.0"),
            "total_price": Decimal("10.0"),
            "status": "COMPLETED",
            "lamport_clock": Decimal("1"),
            "created_at": "2026-11-01T10:00:00+00:00",
        }

        only_a = repo.scan_rentals(owner_id="owner-a")
        check("scan_rentals(owner_id='owner-a') retorna apenas 2 locações de Alice", len(only_a) == 2 and {r["owner_id"] for r in only_a} == {"owner-a"})

        only_a_completed = repo.scan_rentals(owner_id="owner-a", game_id=11, status_filter=models_mod.RentalStatus.COMPLETED)
        check("scan_rentals combina owner_id + game_id + status", len(only_a_completed) == 1 and only_a_completed[0]["rental_id"].startswith("2222"))

        legacy = repo.get_rental("44444444-4444-4444-8444-444444444444")
        check("item legado retorna owner_id='' e owner_name=''", legacy is not None and legacy["owner_id"] == "" and legacy["owner_name"] == "")
        resp = models_mod.RentalResponse(**legacy)
        check("RentalResponse serializa item legado sem erro", resp.owner_id == "" and resp.owner_name == "")

        # Valida script idempotente de backfill (scripts/backfill_rental_owners.py)
        import backfill_rental_owners as bf

        class FakeGamesTable:
            def __init__(self, games: dict[int, dict]):
                self.games = games

            def get_item(self, Key: dict):
                item = self.games.get(int(Key["id"]))
                return {"Item": dict(item)} if item else {}

        def _fake_update_item(Key: dict, UpdateExpression: str, ExpressionAttributeValues: dict, **_kw):
            rid = Key["rental_id"]
            fake_table.items[rid]["owner_id"] = ExpressionAttributeValues[":oid"]
            fake_table.items[rid]["owner_name"] = ExpressionAttributeValues[":oname"]

        fake_table.update_item = _fake_update_item
        fake_table.items["55555555-5555-4555-8555-555555555555"] = {
            **fake_table.items["44444444-4444-4444-8444-444444444444"],
            "rental_id": "55555555-5555-4555-8555-555555555555",
            "game_id": Decimal("999"),
        }
        fake_games = FakeGamesTable({1: {"id": 1, "owner_id": "owner-a", "owner_name": "Alice"}})
        st_first = bf.backfill_tables(fake_table, fake_games)
        st_second = bf.backfill_tables(fake_table, fake_games)
        healed = repo.get_rental("44444444-4444-4444-8444-444444444444")
        deleted_game_rental = repo.get_rental("55555555-5555-4555-8555-555555555555")
        check(
            "backfill_rental_owners preenche legado existente, ignora jogo excluído e é idempotente",
            st_first == {"scanned": 5, "already_filled": 3, "updated": 1, "missing_game": 1}
            and st_second == {"scanned": 5, "already_filled": 4, "updated": 0, "missing_game": 1}
            and healed["owner_id"] == "owner-a"
            and healed["owner_name"] == "Alice"
            and deleted_game_rental["owner_id"] == "",
        )


def run_open_mode_suite():
    print("[2] Modo AUTH_PROVIDER=none (role=owner sem e com owner_id)")
    env = {
        "AUTH_PROVIDER": "none",
        "DYNAMODB_ENDPOINT_URL": "",
        "USE_DYNAMODB": "false",
        "USE_SQS": "false",
    }
    with _isolated_rental_import(env):
        spec = importlib.util.spec_from_file_location("rental_app_open_45", str(RENTAL_SRC / "app.py"))
        app_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = app_mod
        spec.loader.exec_module(app_mod)

        app_mod.RENTALS_DB["r-a"] = {
            "rental_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "game_id": 1,
            "game_title": "Catan",
            "owner_id": "owner-a",
            "owner_name": "Alice",
            "renter_name": "Carlos",
            "renter_email": "carlos@test.com",
            "rental_days": 2,
            "daily_rate": 15.0,
            "total_price": 30.0,
            "status": "CONFIRMED",
            "lamport_clock": 1,
            "created_at": "2026-12-01T10:00:00+00:00",
            "returned_at": None,
        }
        app_mod.RENTALS_DB["r-b"] = {
            "rental_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            "game_id": 2,
            "game_title": "Dixit",
            "owner_id": "owner-b",
            "owner_name": "Bruno",
            "renter_name": "Diana",
            "renter_email": "diana@test.com",
            "rental_days": 1,
            "daily_rate": 12.0,
            "total_price": 12.0,
            "status": "CONFIRMED",
            "lamport_clock": 2,
            "created_at": "2026-12-01T11:00:00+00:00",
            "returned_at": None,
        }

        client = TestClient(app_mod.app)
        r_no_owner = client.get("/rentals", params={"role": "owner"})
        check("AUTH_PROVIDER=none: role=owner sem owner_id retorna []", r_no_owner.status_code == 200 and r_no_owner.json() == [])

        r_with_owner = client.get("/rentals", params={"role": "owner", "owner_id": "owner-a"})
        data = r_with_owner.json()
        check(
            "AUTH_PROVIDER=none: role=owner&owner_id=owner-a filtra e omite renter_email",
            r_with_owner.status_code == 200
            and len(data) == 1
            and data[0]["owner_id"] == "owner-a"
            and data[0]["renter_name"] == "Carlos"
            and data[0]["renter_email"] == "",
        )


def start_service(service: str, port: int, extra_env: dict[str, str]):
    src = ROOT / "services" / service / "src"
    env = {**os.environ, **extra_env}
    for k in ("DYNAMODB_ENDPOINT_URL", "USE_DYNAMODB", "SQS_ENDPOINT_URL", "USE_SQS", "ADMIN_TOKEN"):
        env.pop(k, None)
    return subprocess.Popen(
        [sys.executable, "-B", "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(src),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def run_http_e2e_suite():
    print("[3] Fluxo HTTP E2E (AUTH_PROVIDER=cognito + catalog-service + rental-service)")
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
    procs = []
    owner_a = make_token("locador-a", "alice@exemplo.com", "Alice Locadora")
    owner_b = make_token("locador-b", "bruno@exemplo.com", "Bruno Locador")
    renter_c = make_token("locatario-c", "carlos@exemplo.com", "Carlos Locatario")
    renter_d = make_token("locatario-d", "diana@exemplo.com", "Diana Locataria")
    admin = make_token("adm-sub", "admin@exemplo.com", "Admin", groups=["admin"])

    try:
        procs.append(start_service("catalog-service", cat_port, common_env))
        wait(catalog_url)
        procs.append(start_service("rental-service", rent_port, common_env))
        wait(rental_url)
        def create_game(tok, title, owner_name):
            s, g = req(
                f"{catalog_url}/games",
                "POST",
                {
                    "title": title,
                    "description": f"Descrição de {title}",
                    "category": "Estratégia",
                    "price_per_day": 20.0,
                    "owner_id": "ignored",
                    "owner_name": owner_name,
                    "latitude": -23.5505,
                    "longitude": -46.6333,
                },
                tok=tok,
            )
            assert s == 201, f"Falha ao criar jogo {title}: {s} {g}"
            return g["id"]

        gid_a1 = create_game(owner_a, "Brass: Lancashire", "Alice Locadora")
        gid_a2 = create_game(owner_a, "Agricola", "Alice Locadora")
        gid_b1 = create_game(owner_b, "Scythe", "Bruno Locador")

        def rent(tok, gid, name, email):
            s, r = req(
                f"{rental_url}/rentals",
                "POST",
                {"renter_name": name, "renter_email": email, "game_id": gid, "rental_days": 2},
                tok=tok,
            )
            assert s == 201, f"Falha ao alugar {gid}: {s} {r}"
            return r

        r_c_a1 = rent(renter_c, gid_a1, "Carlos Locatario", "carlos@exemplo.com")
        r_c_b1 = rent(renter_c, gid_b1, "Carlos Locatario", "carlos@exemplo.com")
        r_d_a2 = rent(renter_d, gid_a2, "Diana Locataria", "diana@exemplo.com")

        check(
            "POST /rentals grava e retorna owner_id/owner_name reais do jogo",
            r_c_a1["owner_id"] == "locador-a"
            and r_c_a1["owner_name"] == "Alice Locadora"
            and r_c_b1["owner_id"] == "locador-b"
            and r_c_b1["owner_name"] == "Bruno Locador",
        )

        # Isolamento role=owner (tentando spoofing de owner_id e renter_email)
        s_oa, list_oa = req(
            f"{rental_url}/rentals?role=owner&owner_id=locador-b&renter_email=diana@exemplo.com",
            tok=owner_a,
        )
        ids_oa = {r["rental_id"] for r in list_oa}
        check(
            "GET /rentals?role=owner como Alice retorna apenas as 2 locações dos seus jogos e omite renter_email",
            s_oa == 200
            and ids_oa == {r_c_a1["rental_id"], r_d_a2["rental_id"]}
            and all(r["renter_email"] == "" and bool(r["renter_name"]) for r in list_oa),
        )

        s_ob, list_ob = req(f"{rental_url}/rentals?role=owner", tok=owner_b)
        check(
            "GET /rentals?role=owner como Bruno retorna apenas a locação do seu jogo",
            s_ob == 200 and [r["rental_id"] for r in list_ob] == [r_c_b1["rental_id"]],
        )

        # Isolamento role=renter (default e explícito, tentando passar owner_id)
        s_rc1, list_rc1 = req(f"{rental_url}/rentals?owner_id=locador-a", tok=renter_c)
        s_rc2, list_rc2 = req(f"{rental_url}/rentals?role=renter&owner_id=locador-a", tok=renter_c)
        expected_c = {r_c_a1["rental_id"], r_c_b1["rental_id"]}
        check(
            "GET /rentals?role=renter (e default) como Carlos retorna apenas locações dele",
            s_rc1 == 200 and s_rc2 == 200 and {r["rental_id"] for r in list_rc1} == expected_c and {r["rental_id"] for r in list_rc2} == expected_c,
        )

        check("GET /rentals?role=invalido retorna 422", req(f"{rental_url}/rentals?role=invalido", tok=owner_a)[0] == 422)

        # Acesso individual GET /rentals/{id}
        rid_target = r_c_a1["rental_id"]
        s_ind_c, body_ind_c = req(f"{rental_url}/rentals/{rid_target}", tok=renter_c)
        s_ind_a, body_ind_a = req(f"{rental_url}/rentals/{rid_target}", tok=owner_a)
        s_ind_adm, body_ind_adm = req(f"{rental_url}/rentals/{rid_target}", tok=admin)
        check("GET /rentals/{id} -> 200 para locatário (Carlos) com renter_email", s_ind_c == 200 and body_ind_c["renter_email"] == "carlos@exemplo.com")
        check("GET /rentals/{id} -> 200 para dono do jogo (Alice) sem renter_email", s_ind_a == 200 and body_ind_a["renter_email"] == "" and body_ind_a["renter_name"] == "Carlos Locatario")
        check("GET /rentals/{id} -> 404 para terceiro (Bruno)", req(f"{rental_url}/rentals/{rid_target}", tok=owner_b)[0] == 404)
        check("GET /rentals/{id} -> 200 para admin com renter_email", s_ind_adm == 200 and body_ind_adm["renter_email"] == "carlos@exemplo.com")

        # Encerramento POST /rentals/{id}/return
        check("POST /rentals/{id}/return -> 404 para terceiro (Bruno)", req(f"{rental_url}/rentals/{rid_target}/return", "POST", tok=owner_b)[0] == 404)
        check("POST /rentals/{id}/return -> 403 para locador dono do jogo (Alice)", req(f"{rental_url}/rentals/{rid_target}/return", "POST", tok=owner_a)[0] == 403)
        s_ret, ret_body = req(f"{rental_url}/rentals/{rid_target}/return", "POST", tok=renter_c)
        check(
            "POST /rentals/{id}/return -> 200 para locatário (Carlos) com COMPLETED",
            s_ret == 200 and ret_body["status"] == "COMPLETED" and bool(ret_body.get("returned_at")),
        )

        # Filtro combinado role=owner + status=COMPLETED
        s_comp, list_comp = req(f"{rental_url}/rentals?role=owner&status=COMPLETED", tok=owner_a)
        check(
            "GET /rentals?role=owner&status=COMPLETED retorna locação devolvida de Alice",
            s_comp == 200 and [r["rental_id"] for r in list_comp] == [rid_target],
        )

        # Admin com filtro livre
        s_adm, list_adm = req(f"{rental_url}/rentals?owner_id=locador-a&renter_email=diana@exemplo.com", tok=admin)
        check(
            "Admin filtra livremente por owner_id + renter_email",
            s_adm == 200 and [r["rental_id"] for r in list_adm] == [r_d_a2["rental_id"]],
        )
    finally:
        srv.shutdown()
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=5)


if __name__ == "__main__":
    run_repository_suite()
    run_open_mode_suite()
    run_http_e2e_suite()
    print("\nOK: Todos os cenários da issue #45 (FB-04) validados!")
