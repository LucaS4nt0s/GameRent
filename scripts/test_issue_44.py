"""Self-check da issue #44 (FA-07): Ciclo Completo de Anúncios no catalog-service.

Valida:
  1. Consistência multi-réplica (catalog-1 e catalog-2 sobre FakeDynamoTable compartilhada):
     criação, edição com trava otimista, pausa MAINTENANCE e exclusão sem ressurreição de cache;
  2. Exclusão condicional (#st <> :rented) bloqueando DELETE concorrente quando RENTED (409);
  3. Fluxo HTTP com AUTH_PROVIDER=cognito + rental-service:
     PUT/PATCH /games/{id}, inferência IBGE ao mover GPS, image_url=null, privacidade GPS,
     edição permitida durante RENTED, 401/403/409/422, visibilidade MAINTENANCE e DELETE 204;
  4. Preflight CORS OPTIONS /games/{id} liberando PUT e DELETE.
"""

from __future__ import annotations

import base64
import copy
import http.server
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
from pathlib import Path
from types import SimpleNamespace

import jwt
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
CATALOG_SRC = ROOT / "services" / "catalog-service" / "src"

REGION, POOL, CLIENT = "sa-east-1", "sa-east-1_TESTPOOL44", "test-client-44"
ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}"
SERVICE_TOKEN = "segredo-s2s-issue44"
KID = "chave-44"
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
                return x.status, None, dict(x.headers.items())
            try:
                return x.status, json.loads(raw), dict(x.headers.items())
            except Exception:
                return x.status, raw.decode(errors="replace"), dict(x.headers.items())
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            parsed = json.loads(raw) if raw else {}
        except Exception:
            parsed = {"raw": raw.decode(errors="replace")}
        return e.code, parsed, dict(e.headers.items())


def wait(url: str):
    for _ in range(60):
        try:
            urllib.request.urlopen(f"{url}/health", timeout=1)
            return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f"{url} não subiu")


class FakeDynamoTable:
    """Tabela DynamoDB em memória com ConditionalCheckFailedException para testar 2 réplicas."""

    def __init__(self):
        self.items: dict[int, dict] = {}
        self.lock = threading.Lock()
        self.on_before_delete = None

    @staticmethod
    def _cond_err(op_name: str):
        return ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": "Condition failed"}},
            op_name,
        )

    def scan(self, **kwargs):
        with self.lock:
            proj = kwargs.get("ProjectionExpression")
            out = []
            for item in self.items.values():
                if proj == "id":
                    out.append({"id": item["id"]})
                else:
                    out.append(copy.deepcopy(item))
            return {"Items": out}

    def get_item(self, Key: dict, **_kwargs):
        with self.lock:
            item = self.items.get(int(Key["id"]))
            return {"Item": copy.deepcopy(item)} if item is not None else {}

    def put_item(self, Item: dict, **kwargs):
        cond = kwargs.get("ConditionExpression", "")
        vals = kwargs.get("ExpressionAttributeValues", {})
        gid = int(Item["id"])
        with self.lock:
            existing = self.items.get(gid)
            if "attribute_not_exists(id)" in cond and existing is not None:
                raise self._cond_err("PutItem")
            if "attribute_exists(id)" in cond and existing is None:
                raise self._cond_err("PutItem")
            if "#v = :expected" in cond:
                if existing is None or int(existing.get("version", 0)) != int(vals[":expected"]):
                    raise self._cond_err("PutItem")
            self.items[gid] = copy.deepcopy(Item)

    def delete_item(self, Key: dict, **kwargs):
        if self.on_before_delete:
            self.on_before_delete(self, int(Key["id"]))
        cond = kwargs.get("ConditionExpression", "")
        vals = kwargs.get("ExpressionAttributeValues", {})
        gid = int(Key["id"])
        with self.lock:
            existing = self.items.get(gid)
            if "attribute_exists(id)" in cond and existing is None:
                raise self._cond_err("DeleteItem")
            if "#st <> :rented" in cond and existing is not None and existing.get("status") == vals[":rented"]:
                raise self._cond_err("DeleteItem")
            self.items.pop(gid, None)


@contextmanager
def _isolated_catalog_import(instance_id: str, extra_env: dict[str, str]):
    saved_env = os.environ.copy()
    saved_modules = sys.modules.copy()
    saved_path = list(sys.path)
    try:
        for k in list(sys.modules):
            if k in {"app", "database", "models", "auth", "geo_utils", "naming", "lamport_clock", "security_validators", "observability"}:
                sys.modules.pop(k, None)
        os.environ.update(extra_env)
        os.environ["INSTANCE_ID"] = instance_id
        sys.path.insert(0, str(CATALOG_SRC))
        yield
    finally:
        sys.path[:] = saved_path
        for k in list(sys.modules):
            if k not in saved_modules:
                sys.modules.pop(k, None)
        sys.modules.update(saved_modules)
        os.environ.clear()
        os.environ.update(saved_env)


def _load_catalog_replica(alias: str, fake_table: FakeDynamoTable, env: dict[str, str]):
    with _isolated_catalog_import(alias, env):
        db_mod = importlib.import_module("database")
        repo = db_mod.GamesRepository(db_mod.build_seed_games().values())
        repo._enabled = True
        repo._table = fake_table
        repo._seed_if_empty(fake_table)
        db_mod.repository = repo

        spec = importlib.util.spec_from_file_location(f"catalog_app_{alias}", str(CATALOG_SRC / "app.py"))
        app_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = app_mod
        spec.loader.exec_module(app_mod)
        app_mod.repository = repo
        return app_mod


def run_multi_replica_suite():
    print("[1] Consistência multi-réplica (catalog-1 & catalog-2 em FakeDynamoTable compartilhada)")
    fake_table = FakeDynamoTable()
    env = {
        "AUTH_PROVIDER": "none",
        "ENABLE_SQS_CONSUMER": "false",
        "DYNAMODB_ENDPOINT_URL": "",
        "USE_DYNAMODB": "false",
    }
    rep1 = _load_catalog_replica("catalog_1", fake_table, env)
    rep2 = _load_catalog_replica("catalog_2", fake_table, env)
    c1 = TestClient(rep1.app)
    c2 = TestClient(rep2.app)

    # 1a. Criado na réplica 1 aparece imediatamente na réplica 2
    r_create = c1.post(
        "/games",
        json={
            "title": "Brass: Birmingham",
            "description": "Estratégia econômica industrial.",
            "category": "Estratégia",
            "price_per_day": 30.0,
            "owner_id": "owner-r1",
            "owner_name": "Luca",
            "latitude": -23.5505,
            "longitude": -46.6333,
        },
    )
    check("replica-1 cria jogo (201)", r_create.status_code == 201)
    gid = r_create.json()["id"]
    r_get2 = c2.get(f"/games/{gid}")
    check("replica-2 enxerga imediatamente via GET /games/{id}", r_get2.status_code == 200 and r_get2.json()["title"] == "Brass: Birmingham")
    check("replica-2 enxerga imediatamente via GET /games", any(g["id"] == gid for g in c2.get("/games").json()))

    # 1b. Edição na réplica 1 reflete na réplica 2; versão antiga dá 409
    r_put = c1.put(f"/games/{gid}", json={"price_per_day": 35.0, "version": 1})
    check("replica-1 edita com version=1 -> version=2", r_put.status_code == 200 and r_put.json()["version"] == 2)
    r_get2_after = c2.get(f"/games/{gid}")
    check("replica-2 vê preço atualizado (35.0)", r_get2_after.status_code == 200 and r_get2_after.json()["price_per_day"] == 35.0)
    r_stale = c2.put(f"/games/{gid}", json={"price_per_day": 40.0, "version": 1})
    check("replica-2 rejeita version desatualizada com 409", r_stale.status_code == 409)

    # 1c. Pausa MAINTENANCE na réplica 1 some da vitrine da réplica 2, mas dono vê
    r_pause = c1.patch(f"/games/{gid}/status", json={"status": "MAINTENANCE"})
    check("replica-1 pausa jogo (MAINTENANCE)", r_pause.status_code == 200)
    check("replica-2 oculta MAINTENANCE da vitrine pública", all(g["id"] != gid for g in c2.get("/games").json()))
    check("replica-2 exibe MAINTENANCE para owner_id dono", any(g["id"] == gid for g in c2.get("/games", params={"owner_id": "owner-r1"}).json()))

    # 1d. Exclusão na réplica 1 remove imediatamente da réplica 2 (sem ressurreição do GAMES_DB)
    check("jogo está no cache local da replica-2 antes do delete", gid in rep2.GAMES_DB)
    r_del = c1.delete(f"/games/{gid}")
    check("replica-1 exclui jogo (204)", r_del.status_code == 204 and r_del.content == b"")
    check("replica-2 retorna 404 em GET /games/{id}", c2.get(f"/games/{gid}").status_code == 404)
    check("replica-2 retorna 404 em PUT /games/{id}", c2.put(f"/games/{gid}", json={"title": "Fantasma"}).status_code == 404)
    check("replica-2 retorna 404 em PATCH /games/{id}/status", c2.patch(f"/games/{gid}/status", json={"status": "AVAILABLE"}).status_code == 404)
    check("replica-2 omite jogo deletado em GET /games", all(g["id"] != gid for g in c2.get("/games").json()))

    # 1e. Exclusão condicional (#st <> :rented) bloqueia corrida para RENTED com 409
    r_race = c1.post(
        "/games",
        json={
            "title": "Dune: Imperium",
            "description": "Deck-building e alocação.",
            "category": "Estratégia",
            "price_per_day": 28.0,
            "owner_id": "owner-race",
            "owner_name": "Luca",
            "latitude": -23.55,
            "longitude": -46.63,
        },
    )
    race_id = r_race.json()["id"]

    def flip_to_rented(tbl, target_id: int):
        if target_id == race_id and target_id in tbl.items:
            tbl.items[target_id]["status"] = "RENTED"
            tbl.on_before_delete = None

    fake_table.on_before_delete = flip_to_rented
    r_del_race = c1.delete(f"/games/{race_id}")
    check("DELETE concorrente quando banco virou RENTED retorna 409", r_del_race.status_code == 409)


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
    print("[2] Fluxo HTTP E2E (AUTH_PROVIDER=cognito + rental-service + CORS)")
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
    bob = make_token("bob-sub", "bob@exemplo.com")
    admin = make_token("adm-sub", "adm@exemplo.com", groups=["admin"])

    try:
        # 2a. Preflight CORS OPTIONS /games/{id}
        s_opt, _, h_opt = req(
            f"{catalog_url}/games/1",
            "OPTIONS",
            headers={"Origin": "https://jogai.test", "Access-Control-Request-Method": "DELETE"},
        )
        allow_methods = {m.strip().upper() for m in h_opt.get("access-control-allow-methods", h_opt.get("Access-Control-Allow-Methods", "")).split(",")}
        check("CORS OPTIONS libera PUT e DELETE", s_opt == 200 and {"PUT", "DELETE", "PATCH"}.issubset(allow_methods))

        # 2b. Cria anúncio como Ana com image_url
        s_c, game, _ = req(
            f"{catalog_url}/games",
            "POST",
            {
                "title": "Root",
                "description": "Guerra assimétrica na floresta.",
                "category": "Estratégia",
                "price_per_day": 20.0,
                "owner_id": "ignored",
                "owner_name": "Ana",
                "latitude": -23.5505,
                "longitude": -46.6333,
                "image_url": "https://cdn.jogai.test/root.jpg",
            },
            tok=ana,
        )
        check("Ana cria anúncio (201)", s_c == 201 and game["city"] == "São Paulo" and game["uf"] == "SP")
        gid = game["id"]

        # 2c. Autorização & validações em PUT/PATCH /games/{id}
        check("PUT anônimo bloqueado (401)", req(f"{catalog_url}/games/{gid}", "PUT", {"price_per_day": 22.0})[0] == 401)
        check("PUT terceiro (Bob) bloqueado (403)", req(f"{catalog_url}/games/{gid}", "PUT", {"price_per_day": 22.0}, tok=bob)[0] == 403)
        check("PUT payload vazio (422)", req(f"{catalog_url}/games/{gid}", "PUT", {}, tok=ana)[0] == 422)
        check("PUT XSS bloqueado (422)", req(f"{catalog_url}/games/{gid}", "PUT", {"title": "<script>alert(1)</script>"}, tok=ana)[0] == 422)
        check("PUT SSRF bloqueado (422)", req(f"{catalog_url}/games/{gid}", "PUT", {"image_url": "http://169.254.169.254/"}, tok=ana)[0] == 422)
        check("PUT latitude sem longitude (422)", req(f"{catalog_url}/games/{gid}", "PUT", {"latitude": -21.78}, tok=ana)[0] == 422)

        # 2d. PUT parcial pelo dono: move GPS -> re-infere Poços de Caldas/MG, limpa image_url e oculta lat/lon
        s_u, updated = req(
            f"{catalog_url}/games/{gid}",
            "PUT",
            {"price_per_day": 24.5, "latitude": -21.7880, "longitude": -46.5617, "image_url": None, "version": 1},
            tok=ana,
        )[:2]
        check(
            "PUT parcial atualiza campos, re-infere IBGE e limpa image_url",
            s_u == 200
            and updated["price_per_day"] == 24.5
            and updated["city"] == "Poços de Caldas"
            and updated["uf"] == "MG"
            and updated["image_url"] is None
            and updated["version"] == 2
            and "latitude" not in updated
            and "longitude" not in updated,
        )
        check("PUT versão antiga retorna 409", req(f"{catalog_url}/games/{gid}", "PUT", {"price_per_day": 26.0, "version": 1}, tok=ana)[0] == 409)

        # 2e. PATCH alias funciona e admin também pode editar
        s_p, patched = req(f"{catalog_url}/games/{gid}", "PATCH", {"max_radius_km": 25.0}, tok=admin)[:2]
        check("PATCH por admin atualiza max_radius_km e version=3", s_p == 200 and patched["max_radius_km"] == 25.0 and patched["version"] == 3)

        # 2f. Visibilidade MAINTENANCE
        check("Ana pausa anúncio (MAINTENANCE)", req(f"{catalog_url}/games/{gid}/status", "PATCH", {"status": "MAINTENANCE"}, tok=ana)[0] == 200)
        check("vitrine GET /games oculta MAINTENANCE", all(g["id"] != gid for g in req(f"{catalog_url}/games")[1]))
        check("vitrine GET /games/nearby oculta MAINTENANCE", all(g["id"] != gid for g in req(f"{catalog_url}/games/nearby?lat=-21.788&lon=-46.5617&max_km=30")[1]))
        check("anônimo não burla com ?include_maintenance=true", all(g["id"] != gid for g in req(f"{catalog_url}/games?include_maintenance=true")[1]))
        check("Bob não vê jogo pausado de Ana via ?owner_id=ana-sub", all(g["id"] != gid for g in req(f"{catalog_url}/games?owner_id=ana-sub", tok=bob)[1]))
        check("Bob não vê jogo pausado de Ana via ?include_maintenance=true", all(g["id"] != gid for g in req(f"{catalog_url}/games?include_maintenance=true", tok=bob)[1]))
        check("Ana vê seu jogo pausado em ?owner_id=ana-sub", any(g["id"] == gid for g in req(f"{catalog_url}/games?owner_id=ana-sub", tok=ana)[1]))
        check("Ana vê seu jogo pausado em ?include_maintenance=true", any(g["id"] == gid for g in req(f"{catalog_url}/games?include_maintenance=true", tok=ana)[1]))
        check("Admin vê jogo pausado em ?include_maintenance=true", any(g["id"] == gid for g in req(f"{catalog_url}/games?include_maintenance=true", tok=admin)[1]))
        s_det, det = req(f"{catalog_url}/games/{gid}")[:2]
        check("GET /games/{id} mantém detalhes disponíveis (status=MAINTENANCE)", s_det == 200 and det["status"] == "MAINTENANCE")

        # 2g. Reativa, aluga como Bob, edita durante RENTED e bloqueia DELETE (409)
        check("Ana reativa anúncio", req(f"{catalog_url}/games/{gid}/status", "PATCH", {"status": "AVAILABLE"}, tok=ana)[0] == 200)
        s_r, rental = req(
            f"{rental_url}/rentals",
            "POST",
            {"renter_name": "Bob", "renter_email": "bob@exemplo.com", "game_id": gid, "rental_days": 2},
            tok=bob,
        )[:2]
        check("Bob aluga jogo (201)", s_r == 201)
        rental_id = rental["rental_id"]

        s_er, edited_rented = req(
            f"{catalog_url}/games/{gid}",
            "PUT",
            {"description": "Edição durante locação ativa."},
            tok=ana,
        )[:2]
        check(
            "PUT permitido durante RENTED preservando vínculo da locação",
            s_er == 200 and edited_rented["status"] == "RENTED" and edited_rented["current_rental_id"] == rental_id,
        )
        check("DELETE anônimo bloqueado (401)", req(f"{catalog_url}/games/{gid}", "DELETE")[0] == 401)
        check("DELETE terceiro (Bob) bloqueado (403)", req(f"{catalog_url}/games/{gid}", "DELETE", tok=bob)[0] == 403)
        check("DELETE enquanto RENTED bloqueado (409)", req(f"{catalog_url}/games/{gid}", "DELETE", tok=ana)[0] == 409)

        # 2h. Bob devolve -> Ana exclui (204) -> 404
        check("Bob devolve jogo (200)", req(f"{rental_url}/rentals/{rental_id}/return", "POST", tok=bob)[0] == 200)
        s_del, del_body, _ = req(f"{catalog_url}/games/{gid}", "DELETE", tok=ana)
        check("Ana exclui jogo devolvido (204 sem corpo)", s_del == 204 and del_body is None)
        check("GET /games/{id} após DELETE retorna 404", req(f"{catalog_url}/games/{gid}")[0] == 404)
        check("listagem não inclui jogo excluído", all(g["id"] != gid for g in req(f"{catalog_url}/games")[1]))
    finally:
        srv.shutdown()
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=5)


if __name__ == "__main__":
    run_multi_replica_suite()
    run_http_e2e_suite()
    print("\nOK: Todos os cenários da issue #44 (FA-07) validados!")
