import json
import math
import re
import unicodedata
import urllib.error
import urllib.request
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Optional


def calculate_haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """
    Calcula a distância do grande círculo (em km) entre dois pontos na Terra
    usando a fórmula de Haversine.

    Isso permite ao backend calcular a proximidade em memória sem
    revelar as coordenadas geográficas exatas do locador ao locatário.
    """
    R = 6371.0  # Raio da Terra em km

    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = (math.sin(delta_phi / 2.0) ** 2 +
         math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2)
    a = min(1.0, max(0.0, a))
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))

    return round(R * c, 2)


def normalize_geo_text(text: str) -> str:
    """Remove acentos e normaliza espaços/caixa para comparação geográfica."""
    nfd = unicodedata.normalize("NFD", str(text or ""))
    without_marks = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return " ".join(without_marks.lower().split())


_DATA_PATH = Path(__file__).resolve().parent / "data" / "ibge_cities.json"


def _load_ibge_cities() -> tuple[list[dict], dict[int, dict], list[tuple[dict, str]], frozenset[str]]:
    raw = json.loads(_DATA_PATH.read_text(encoding="utf-8"))
    cities = [
        {"ibge": int(ibge), "name": str(name), "uf": str(uf), "lat": float(lat), "lon": float(lon)}
        for ibge, name, uf, lat, lon in raw
    ]
    by_code = {c["ibge"]: c for c in cities}
    indexed = [(c, normalize_geo_text(c["name"])) for c in cities]
    ufs = frozenset(c["uf"] for c in cities)
    return cities, by_code, indexed, ufs


IBGE_CITIES, _IBGE_BY_CODE, _IBGE_INDEX, VALID_UFS = _load_ibge_cities()
_QUERY_WITH_UF_RE = re.compile(r"^(.*?)[,\s-]+([a-z]{2})$")
_CEP_RE = re.compile(r"^\s*(\d{5})-?(\d{3})\s*$")
_CEP_CACHE: dict[str, dict] = {}
_CEP_CACHE_MAX = 1024


class CepNotFoundError(Exception):
    """CEP válido sintaticamente, porém inexistente nas bases consultadas."""


class CepServiceUnavailableError(Exception):
    """Provedores externos de CEP indisponíveis no momento."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Redirects blocked", headers, fp)


_HTTP_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _default_fetch_json(url: str, timeout: float = 3.0) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "GameRent-Catalog/1.0", "Accept": "application/json"},
    )
    try:
        with _HTTP_OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {}
        return exc.code, parsed if isinstance(parsed, dict) else {}


def _match_ranked(q_norm: str, uf_filter: Optional[str]) -> list[dict]:
    exact, starts, words = [], [], []
    word_needle = f" {q_norm}"
    for city, norm_name in _IBGE_INDEX:
        if uf_filter and city["uf"] != uf_filter:
            continue
        if norm_name == q_norm:
            exact.append(city)
        elif norm_name.startswith(q_norm):
            starts.append(city)
        elif word_needle in norm_name:
            words.append(city)
    return exact + starts + words


def search_ibge_cities(
    q: Optional[str] = None,
    uf: Optional[str] = None,
    limit: Optional[int] = None,
) -> list[dict]:
    """Consulta municípios do IBGE em memória; sem filtros retorna os 5.571 municípios."""
    uf_norm = uf.strip().upper() if uf else None
    q_norm = normalize_geo_text(q) if q else ""

    if not q_norm and not uf_norm:
        return IBGE_CITIES[:limit] if limit is not None else IBGE_CITIES

    if not q_norm:
        results = [c for c in IBGE_CITIES if c["uf"] == uf_norm]
        return results[:limit] if limit is not None else results

    match = _QUERY_WITH_UF_RE.match(q_norm)
    has_comma = "," in str(q)
    if not uf_norm and match and match.group(1).strip() and match.group(2).upper() in VALID_UFS:
        q_part, uf_part = match.group(1).strip(), match.group(2).upper()
        with_uf = _match_ranked(q_part, uf_part)
        if has_comma:
            results = with_uf
        else:
            # Permite tanto "campinas sp" quanto prefixo como "sao pa" (São Paulo vs PA)
            as_name = _match_ranked(q_norm, None)
            exact_uf = [c for c in with_uf if normalize_geo_text(c["name"]) == q_part]
            seen: set[int] = set()
            results = []
            for c in exact_uf + as_name + with_uf:
                if c["ibge"] not in seen:
                    seen.add(c["ibge"])
                    results.append(c)
    else:
        results = _match_ranked(q_norm.replace(",", "").strip(), uf_norm)

    return results[:limit] if limit is not None else results


def find_ibge_city(
    city_name: Optional[str],
    uf: Optional[str] = None,
    ibge_code: Optional[int] = None,
) -> Optional[dict]:
    """Localiza município exato por código IBGE ou por (nome normalizado, UF)."""
    if ibge_code is not None and ibge_code in _IBGE_BY_CODE:
        return _IBGE_BY_CODE[ibge_code]
    q_norm = normalize_geo_text(city_name or "")
    if not q_norm:
        return None
    uf_norm = uf.strip().upper() if uf else None
    for city, norm_name in _IBGE_INDEX:
        if norm_name == q_norm and (not uf_norm or city["uf"] == uf_norm):
            return city
    return None


@lru_cache(maxsize=4096)
def _nearest_ibge_cached(lat_r: float, lon_r: float) -> dict:
    cos_lat = math.cos(math.radians(lat_r))
    return min(
        IBGE_CITIES,
        key=lambda c: (c["lat"] - lat_r) ** 2 + ((c["lon"] - lon_r) * cos_lat) ** 2,
    )


def nearest_ibge_city(lat: float, lon: float) -> dict:
    """Retorna o município IBGE cuja sede está mais próxima de (lat, lon), com cache por ~110m."""
    return _nearest_ibge_cached(round(float(lat), 3), round(float(lon), 3))


def _valid_coords(raw_lat: Any, raw_lon: Any) -> Optional[tuple[float, float]]:
    try:
        lat = float(raw_lat)
        lon = float(raw_lon)
    except (TypeError, ValueError):
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    if lat == 0.0 and lon == 0.0:
        return None
    return round(lat, 6), round(lon, 6)


def resolve_cep(
    cep: str,
    fetcher: Optional[Callable[[str], tuple[int, dict[str, Any]]]] = None,
) -> dict:
    """Resolve CEP brasileiro via BrasilAPI v2 com fallback ViaCEP e sede IBGE."""
    m = _CEP_RE.match(str(cep or ""))
    if not m:
        raise ValueError("CEP inválido: informe exatamente 8 dígitos numéricos.")
    digits = m.group(1) + m.group(2)
    formatted = f"{m.group(1)}-{m.group(2)}"

    use_cache = fetcher is None
    if use_cache and digits in _CEP_CACHE:
        return _CEP_CACHE[digits]

    fetch = fetcher or _default_fetch_json
    brasil_not_found = False
    viacep_not_found = False
    viacep_network_error = False

    # Provedor 1: BrasilAPI v2 (costuma incluir coordenadas)
    try:
        st, body = fetch(f"https://brasilapi.com.br/api/cep/v2/{digits}")
        if st == 200 and body.get("city") and body.get("state"):
            city_name = str(body["city"]).strip()
            uf = str(body["state"]).strip().upper()
            ibge_city = find_ibge_city(city_name, uf)
            coords_obj = (body.get("location") or {}).get("coordinates") or {}
            coords = _valid_coords(coords_obj.get("latitude"), coords_obj.get("longitude"))
            if coords is None and ibge_city is not None:
                coords = (ibge_city["lat"], ibge_city["lon"])
            if coords is not None:
                result = {
                    "cep": formatted,
                    "city": city_name,
                    "uf": uf,
                    "neighborhood": (body.get("neighborhood") or None),
                    "street": (body.get("street") or None),
                    "ibge": ibge_city["ibge"] if ibge_city else None,
                    "lat": coords[0],
                    "lon": coords[1],
                    "provider": "brasilapi",
                }
                if use_cache:
                    if len(_CEP_CACHE) >= _CEP_CACHE_MAX:
                        _CEP_CACHE.pop(next(iter(_CEP_CACHE)))
                    _CEP_CACHE[digits] = result
                return result
        elif st == 404:
            brasil_not_found = True
    except Exception:
        pass

    # Provedor 2: ViaCEP + coordenadas da sede municipal no IBGE
    try:
        st, body = fetch(f"https://viacep.com.br/ws/{digits}/json/")
        if st == 200:
            if body.get("erro"):
                raise CepNotFoundError(f"CEP {formatted} não encontrado.")
            city_name = str(body.get("localidade") or "").strip()
            uf = str(body.get("uf") or "").strip().upper()
            ibge_raw = str(body.get("ibge") or "").strip()
            ibge_code = int(ibge_raw) if ibge_raw.isdigit() else None
            ibge_city = find_ibge_city(city_name, uf, ibge_code=ibge_code)
            if ibge_city is not None:
                result = {
                    "cep": formatted,
                    "city": city_name or ibge_city["name"],
                    "uf": uf or ibge_city["uf"],
                    "neighborhood": (body.get("bairro") or None),
                    "street": (body.get("logradouro") or None),
                    "ibge": ibge_city["ibge"],
                    "lat": ibge_city["lat"],
                    "lon": ibge_city["lon"],
                    "provider": "viacep",
                }
                if use_cache:
                    if len(_CEP_CACHE) >= _CEP_CACHE_MAX:
                        _CEP_CACHE.pop(next(iter(_CEP_CACHE)))
                    _CEP_CACHE[digits] = result
                return result
        elif st in (400, 404):
            viacep_not_found = True
    except CepNotFoundError:
        raise
    except Exception:
        viacep_network_error = True

    if viacep_not_found or (brasil_not_found and not viacep_network_error):
        raise CepNotFoundError(f"CEP {formatted} não encontrado.")
    raise CepServiceUnavailableError("Serviço de consulta de CEP temporariamente indisponível.")
