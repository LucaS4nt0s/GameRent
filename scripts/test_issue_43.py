"""Self-check da issue #43 (FA-06): Geolocalização estilo iFood (IBGE + CEP + Interseção de Raios).

Executa verificações determinísticas em memória (resolve_cep, Decimal no DynamoDB) e sobe uma
instância efêmera do catalog-service (sem Docker/SQS) para validar:
  1. GET /locations/cities com base completa do IBGE (>= 5.570 municípios, 27 UFs) e filtros ?q/?uf/?limit;
  2. GET /locations/cep/{cep} com validação 422 anti-SSRF/injeção, BrasilAPI v2, fallback ViaCEP, 404 e 503;
  3. POST /games em município fora das 62 cidades antigas e auto-inferência de city/uf via GPS;
  4. Interseção dupla de raios (regra iFood) em GET /games/nearby e privacidade absoluta de lat/lon.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CATALOG_SRC = os.path.join(ROOT, "services", "catalog-service", "src")
if CATALOG_SRC not in sys.path:
    sys.path.insert(0, CATALOG_SRC)

import app as catalog_app  # noqa: E402
import database  # noqa: E402
import geo_utils  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from models import Game  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def req(url: str, method: str = "GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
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


def wait_health(url: str):
    for _ in range(60):
        try:
            urllib.request.urlopen(f"{url}/health", timeout=1)
            return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f"{url} não subiu")


def check(label: str, cond: bool, detail: str = ""):
    print(f"  {'[OK]' if cond else '[FALHOU]'} {label}{f' ({detail})' if detail else ''}")
    assert cond, f"{label} falhou{f': {detail}' if detail else ''}"


def run_unit_checks():
    print("[1] Testes determinísticos de resolve_cep (BrasilAPI, ViaCEP, IBGE, 404, 503) e Decimal")

    # 1a. BrasilAPI com coordenadas
    res_bapi = geo_utils.resolve_cep(
        "01001-000",
        fetcher=lambda _u: (
            200,
            {
                "city": "São Paulo",
                "state": "SP",
                "neighborhood": "Sé",
                "street": "Praça da Sé",
                "location": {"coordinates": {"latitude": "-23.5503", "longitude": "-46.6339"}},
            },
        ),
    )
    check("BrasilAPI com coordenadas", res_bapi["provider"] == "brasilapi" and res_bapi["lat"] == -23.5503)

    # 1b. BrasilAPI sem coordenadas -> fallback sede IBGE
    res_bapi_no_coords = geo_utils.resolve_cep(
        "37701000",
        fetcher=lambda _u: (200, {"city": "Poços de Caldas", "state": "MG", "location": {"coordinates": {}}}),
    )
    check(
        "BrasilAPI sem coords cai para sede IBGE",
        res_bapi_no_coords["provider"] == "brasilapi"
        and res_bapi_no_coords["ibge"] == 3151800
        and res_bapi_no_coords["lat"] < -21.0,
    )

    # 1c. BrasilAPI falha -> fallback ViaCEP
    def mock_viacep(url: str):
        if "brasilapi" in url:
            raise OSError("timeout")
        return (200, {"localidade": "Gramado", "uf": "RS", "ibge": "4309100", "bairro": "Centro", "logradouro": "Av. Borges"})

    res_viacep = geo_utils.resolve_cep("95670-000", fetcher=mock_viacep)
    check("Fallback ViaCEP + IBGE", res_viacep["provider"] == "viacep" and res_viacep["city"] == "Gramado")

    # 1d. CEP inexistente -> CepNotFoundError (404 na rota)
    try:
        geo_utils.resolve_cep(
            "99999-999",
            fetcher=lambda u: (404, {}) if "brasilapi" in u else (200, {"erro": True}),
        )
        check("CEP inexistente lança CepNotFoundError", False)
    except geo_utils.CepNotFoundError:
        check("CEP inexistente lança CepNotFoundError", True)

    # 1e. Ambos provedores offline -> CepServiceUnavailableError (503 na rota)
    def always_down(_u: str):
        raise OSError("network unreachable")

    try:
        geo_utils.resolve_cep("01001-000", fetcher=always_down)
        check("Provedores offline lançam CepServiceUnavailableError", False)
    except geo_utils.CepServiceUnavailableError:
        check("Provedores offline lançam CepServiceUnavailableError", True)

    # 1f. Mapeamento de exceções na rota FastAPI /locations/cep/{cep}
    orig_resolve = catalog_app.resolve_cep
    try:
        catalog_app.resolve_cep = lambda _c: (_ for _ in ()).throw(geo_utils.CepNotFoundError("não existe"))
        try:
            catalog_app.lookup_cep("99999-999")
            check("Rota /locations/cep mapeia CepNotFoundError -> 404", False)
        except HTTPException as exc:
            check("Rota /locations/cep mapeia CepNotFoundError -> 404", exc.status_code == 404)

        catalog_app.resolve_cep = lambda _c: (_ for _ in ()).throw(geo_utils.CepServiceUnavailableError("offline"))
        try:
            catalog_app.lookup_cep("01001-000")
            check("Rota /locations/cep mapeia CepServiceUnavailableError -> 503", False)
        except HTTPException as exc:
            check("Rota /locations/cep mapeia CepServiceUnavailableError -> 503", exc.status_code == 503)
    finally:
        catalog_app.resolve_cep = orig_resolve

    # 1g. Serialização DynamoDB com Decimal para max_radius_km
    g = Game(
        id=999,
        title="Teste Geo",
        description="Desc",
        category="Estratégia",
        price_per_day=10.0,
        owner_id="u1",
        owner_name="Ana",
        latitude=-20.3855,
        longitude=-43.5036,
        max_radius_km=12.5,
    )
    item = database._to_game_item(g)
    check(
        "_to_game_item serializa max_radius_km como Decimal e infere Ouro Preto/MG",
        isinstance(item["max_radius_km"], Decimal)
        and item["max_radius_km"] == Decimal("12.5")
        and item["city"] == "Ouro Preto"
        and item["uf"] == "MG",
        f"city={item.get('city')}, uf={item.get('uf')}",
    )


def run_http_suite():
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = {**os.environ, "AUTH_PROVIDER": "none", "ENABLE_SQS_CONSUMER": "false"}
    for k in ("DYNAMODB_ENDPOINT_URL", "USE_DYNAMODB", "SQS_ENDPOINT_URL", "USE_SQS"):
        env.pop(k, None)

    proc = subprocess.Popen(
        [sys.executable, "-B", "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=CATALOG_SRC,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_health(base)

        print("[2] Endpoints /locations/cities e /locations/cep/{cep}")
        st, cities = req(f"{base}/locations/cities")
        ufs = {c["uf"] for c in cities} if isinstance(cities, list) else set()
        check("GET /locations/cities retorna >= 5570 municípios e 27 UFs", st == 200 and len(cities) >= 5570 and len(ufs) == 27, f"count={len(cities)}, ufs={len(ufs)}")

        st_q, q_hits = req(f"{base}/locations/cities?q={urllib.parse.quote('pocos de caldas')}")
        check("Busca sem acento ?q=pocos de caldas", st_q == 200 and any(c["name"] == "Poços de Caldas" and c["uf"] == "MG" for c in q_hits))

        st_uf, uf_hits = req(f"{base}/locations/cities?uf=MG&limit=5")
        check("Filtro ?uf=MG&limit=5", st_uf == 200 and len(uf_hits) == 5 and all(c["uf"] == "MG" for c in uf_hits))

        st_bad_uf, _ = req(f"{base}/locations/cities?uf=XX")
        check("UF inválida ?uf=XX retorna 422", st_bad_uf == 422)

        for bad_cep in ("abc", "1234567", urllib.parse.quote("01001-000;DROP")):
            st_c, _ = req(f"{base}/locations/cep/{bad_cep}")
            check(f"CEP inválido/injeção '{bad_cep}' -> 422", st_c == 422, f"status={st_c}")

        st_cep, _ = req(f"{base}/locations/cep/01001-000")
        check("GET /locations/cep/01001-000 responde 200 (online) ou 503 (offline)", st_cep in {200, 503}, f"status={st_cep}")

        print("[3] POST /games (cidade fora das 62 + auto-inferência GPS + privacidade)")
        st_gr, g_gramado = req(
            f"{base}/games",
            "POST",
            {
                "title": "Catan Gramado",
                "description": "Edição da Serra Gaúcha.",
                "category": "Estratégia",
                "price_per_day": 20.0,
                "owner_id": "locador-rs",
                "owner_name": "Pedro",
                "latitude": -29.3746,
                "longitude": -50.8764,
                "city": "Gramado",
                "uf": "RS",
                "max_radius_km": 8.0,
            },
        )
        check(
            "POST /games em Gramado/RS sem vazar lat/lon",
            st_gr == 201 and g_gramado["city"] == "Gramado" and g_gramado["uf"] == "RS" and "latitude" not in g_gramado and "longitude" not in g_gramado,
        )

        st_gps, g_gps = req(
            f"{base}/games",
            "POST",
            {
                "title": "Jogo via GPS",
                "description": "Anúncio sem city/uf explícito.",
                "category": "Família",
                "price_per_day": 14.0,
                "owner_id": "locador-gps",
                "owner_name": "Clara",
                "latitude": -20.3855,
                "longitude": -43.5036,
            },
        )
        check(
            "POST /games sem city/uf infere Ouro Preto/MG",
            st_gps == 201 and g_gps["city"] == "Ouro Preto" and g_gps["uf"] == "MG",
            f"city={g_gps.get('city')}, uf={g_gps.get('uf')}",
        )

        print("[4] Regra iFood: interseção dupla de raios em GET /games/nearby")
        # Ponto de referência em Curitiba (-25.4284, -49.2733) para isolar dos seeds de SP/MG
        st_a, ga = req(f"{base}/games", "POST", {
            "title": "Curitiba Centro R5", "description": "No centro.", "category": "Estratégia",
            "price_per_day": 15.0, "owner_id": "ctba-1", "owner_name": "João",
            "latitude": -25.4284, "longitude": -49.2733, "city": "Curitiba", "uf": "PR", "max_radius_km": 5.0,
        })
        # (-25.4910, -49.2733) fica a ~6.96 km do centro
        st_b, gb = req(f"{base}/games", "POST", {
            "title": "Curitiba Sul R5", "description": "Raio curto 5km.", "category": "Estratégia",
            "price_per_day": 15.0, "owner_id": "ctba-2", "owner_name": "Maria",
            "latitude": -25.4910, "longitude": -49.2733, "city": "Curitiba", "uf": "PR", "max_radius_km": 5.0,
        })
        st_c, gc = req(f"{base}/games", "POST", {
            "title": "Curitiba Sul R12", "description": "Raio amplo 12km.", "category": "Estratégia",
            "price_per_day": 15.0, "owner_id": "ctba-3", "owner_name": "Lucas",
            "latitude": -25.4910, "longitude": -49.2733, "city": "Curitiba", "uf": "PR", "max_radius_km": 12.0,
        })
        assert st_a == 201 and st_b == 201 and st_c == 201

        st_n10, near10 = req(f"{base}/games/nearby?lat=-25.4284&lon=-49.2733&max_km=10")
        ids10 = {g["id"] for g in near10}
        check(
            "max_km=10: exclui jogo a ~7km com max_radius_km=5 e inclui com max_radius_km=12",
            st_n10 == 200 and ga["id"] in ids10 and gb["id"] not in ids10 and gc["id"] in ids10,
            f"ids={ids10}",
        )
        check("GET /games/nearby não vaza latitude/longitude", all("latitude" not in g and "longitude" not in g for g in near10))

        st_n3, near3 = req(f"{base}/games/nearby?lat=-25.4284&lon=-49.2733&radius_km=3")
        ids3 = {g["id"] for g in near3}
        check(
            "radius_km=3: inclui apenas jogo a 0km (exclui jogo a ~7km mesmo com max_radius_km=12)",
            st_n3 == 200 and ga["id"] in ids3 and gc["id"] not in ids3,
            f"ids={ids3}",
        )

        st_city, near_city = req(f"{base}/games/nearby?lat=-29.3746&lon=-50.8764&max_km=20&city=Gramado&uf=RS")
        check(
            "Filtro ?city=Gramado&uf=RS em /games/nearby funciona",
            st_city == 200 and len(near_city) == 1 and near_city[0]["id"] == g_gramado["id"],
        )

        print("TODOS OS TESTES DA ISSUE #43 PASSARAM!")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    run_unit_checks()
    run_http_suite()
