import logging
import os
import socket
import threading
import time
from datetime import datetime, timezone
from typing import List, Optional
from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from models import (
    CepLocationResponse,
    CityLocationResponse,
    ConsistencyMode,
    DiscoveryResponse,
    DNSResolutionInfo,
    DynamoDBStatusInfo,
    Game,
    GameCreateRequest,
    GameNearbyResponse,
    GamePublicResponse,
    GameReleaseRequest,
    GameReserveRequest,
    GameStatus,
    GameUpdateRequest,
    ReviewCreateInternalRequest,
    ReviewPublicResponse,
    SafeUF,
    StatusUpdatePayload,
)
from database import build_seed_games, repository, is_conditional_failure
from geo_utils import (
    CepNotFoundError,
    CepServiceUnavailableError,
    calculate_haversine_distance,
    normalize_geo_text,
    resolve_cep,
    search_ibge_cities,
)
import naming
import auth
import observability
from lamport_clock import LamportClock, clock as lamport_clock, get_lamport_time, tick_lamport
from security_validators import SafeStr

SERVICE_NAME = "catalog-service"
NODE_URN = naming.node_urn(SERVICE_NAME)
# Nomes simbólicos deste nó: Route 53 / Cloud Map na AWS, aliases do Docker DNS localmente
DNS_TARGETS = [t for t in os.getenv("DNS_DISCOVERY_TARGETS", f"catalog.{naming.INTERNAL_DOMAIN},catalog-service").split(",") if t]

# Configuração de Logs
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [CATALOG-SERVICE] %(message)s"
)
logger = logging.getLogger("catalog-service")

# Caracteres de controle (0x00-0x1F inclui \n, \r, \t e ESC/ANSI) + DEL: removidos de valores
# controlados pelo usuário antes de logar, prevenindo log injection.
_CONTROL_CHARS = dict.fromkeys(range(0x20))
_CONTROL_CHARS[0x7F] = None


def _log_safe(value) -> str:
    """Sanitiza um valor livre (ex.: renter_name/renter_email) antes de registrá-lo nos logs."""
    return str(value).translate(_CONTROL_CHARS)


PRODUCTION_AWS = (
    os.getenv("PRODUCTION_AWS", "").lower() in ("1", "true", "yes")
    or (
        os.getenv("USE_DYNAMODB", "").lower() in ("1", "true", "yes")
        and not os.getenv("DYNAMODB_ENDPOINT_URL")
    )
)

app = FastAPI(
    title="GameRent — Catalog Service",
    description="Microsserviço de Catálogo e Cálculo de Proximidade Relativa de Jogos de Tabuleiro.",
    version="1.0.0",
    docs_url=None if PRODUCTION_AWS else "/docs",
    redoc_url=None if PRODUCTION_AWS else "/redoc",
    openapi_url=None if PRODUCTION_AWS else "/openapi.json",
)

app.add_middleware(CORSMiddleware, **auth.cors_settings())
app.add_middleware(
    observability.ObservabilityMiddleware,
    get_lamport_fn=get_lamport_time,
    service_name=SERVICE_NAME,
)


@app.exception_handler(Exception)
async def _unhandled_exception_handler(_request, exc: Exception):
    logger.exception("Erro interno não tratado no catalog-service: %s", exc)
    return JSONResponse(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, content={"detail": "Erro interno no servidor."})

# ponytail: lock em memória por processo; migrar para DynamoDB ConditionalExpression em multi-réplica
_lock = threading.Lock()

INSTANCE_ID = naming.instance_id()
DNS_TARGET = os.getenv("DNS_DISCOVERY_TARGET", DNS_TARGETS[0])


def _resolve_dns(target: str) -> DNSResolutionInfo:
    """Resolução via naming.resolve (timeout e log [DNS]) no formato DNSResolutionInfo."""
    r = naming.resolve(target)
    return DNSResolutionInfo(
        target_hostname=r["hostname"],
        resolved_ips=r["resolved_ips"],
        status=r["status"],
        error_message=r["error"],
    )


def _get_dynamodb_status() -> DynamoDBStatusInfo:
    endpoint = os.getenv("DYNAMODB_ENDPOINT_URL") or None
    name = os.getenv("GAMES_TABLE_NAME", "gamerent_games")
    table = _get_ddb_table()
    if table is not None:
        # Qualquer endpoint explícito é o DynamoDB Local (ex.: http://dynamodb-local:8000 no Compose)
        mode = "LOCAL_DYNAMODB" if endpoint else "AWS_DYNAMODB"
        return DynamoDBStatusInfo(
            connected=True,
            table_name=name,
            mode=mode,
            endpoint_url=endpoint
        )
    return DynamoDBStatusInfo(
        connected=False,
        table_name=name,
        mode="IN_MEMORY_FALLBACK",
        endpoint_url=endpoint
    )


# Base de dados em memória (fallback quando o DynamoDB está indisponível). A fonte de
# verdade é o Amazon DynamoDB; GAMES_DB nasce do seed (build_seed_games) e é sincronizado
# com a tabela na primeira conexão bem-sucedida.
GAMES_DB: dict[int, Game] = build_seed_games()
REVIEWS_DB: dict[str, dict] = {}

# ponytail: scan/get_item com ConsistentRead e filtro Haversine em memória; usar GeoIndex/GSI se acervo crescer >10k itens
_games_db_loaded = False


def _get_ddb_table():
    """Retorna a tabela do DynamoDB via repositório e sincroniza o GAMES_DB na 1ª conexão.

    A criação automática da tabela e o seed inicial ficam no repositório (database.py);
    aqui apenas espelhamos o conteúdo persistido no fallback em memória (GAMES_DB).
    """
    global _games_db_loaded
    table = repository.table
    if table is not None and not _games_db_loaded:
        try:
            loaded = {}
            for it in repository.scan_items(consistent=False):
                try:
                    loaded[int(it["id"])] = Game(**it)
                except Exception:
                    pass
            GAMES_DB.clear()
            GAMES_DB.update(loaded)
            _games_db_loaded = True
        except Exception:
            pass
    return table


ADMIN_TOKEN = os.getenv("ADMIN_TOKEN") or None
# Na AWS o DynamoDB é gerenciado e DYNAMODB_ENDPOINT_URL fica vazio; no ambiente local
# o endpoint aponta para o dynamodb-local. Sem ADMIN_TOKEN, liberação forçada só é
# permitida no desenvolvimento local.
if ADMIN_TOKEN is None:
    if PRODUCTION_AWS:
        logger.error("ADMIN_TOKEN não definido: liberação forçada (force=true) DESABILITADA na AWS.")
    else:
        logger.warning("ADMIN_TOKEN não definido: liberação forçada (force=true) aceita sem autenticação (modo de desenvolvimento).")

# Footgun de deploy: em produção (AWS) o AUTH_PROVIDER deve ser 'cognito'. Com 'none', a
# autorização de force=true passa a depender só de ADMIN_TOKEN; sinalize com clareza.
if PRODUCTION_AWS and auth.AUTH_PROVIDER != "cognito":
    logger.error(
        "PRODUCTION_AWS ativo com AUTH_PROVIDER=%r: use AUTH_PROVIDER=cognito e defina ADMIN_TOKEN "
        "em produção (a liberação forçada fica desabilitada se ADMIN_TOKEN estiver ausente).",
        auth.AUTH_PROVIDER,
    )


def _authorize_forced_release(x_admin_token: Optional[str]) -> None:
    """force=true ignora o rental_id ativo; exige X-Admin-Token quando configurado.

    Com AUTH_PROVIDER=cognito, auth.require_admin já validou admin/token antes desta função.
    """
    if auth.AUTH_PROVIDER == "cognito":
        return
    if ADMIN_TOKEN is not None:
        # Comparação em tempo constante (hmac.compare_digest) para não vazar o segredo por timing.
        if not auth.verify_admin_token(x_admin_token):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Liberação forçada exige o header X-Admin-Token válido.",
            )
    elif PRODUCTION_AWS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Liberação forçada desabilitada: configure ADMIN_TOKEN no ambiente.",
        )


def _get_game_for_mutation(game_id: int) -> Optional[Game]:
    """Obtém o jogo para mutação, sincronizando com DynamoDB com ConsistentRead."""
    table = _get_ddb_table()
    if table is not None:
        try:
            item = repository.get_item(game_id, consistent=True)
            if item:
                game = Game(**item)
                GAMES_DB[game_id] = game
                return game
            GAMES_DB.pop(game_id, None)
            return None
        except Exception as exc:
            logger.warning(f"Erro ao sincronizar jogo {game_id} do DynamoDB: {exc}")
    return GAMES_DB.get(game_id)


def _read_games(consistency: ConsistencyMode) -> tuple[list[Game], float]:
    table = _get_ddb_table()
    t0 = time.perf_counter()
    if table is not None:
        try:
            items = repository.scan_items(consistent=(consistency == "strong"))
            games = sorted((Game(**it) for it in items), key=lambda g: g.id)
            if consistency == "strong":
                with _lock:
                    GAMES_DB.clear()
                    GAMES_DB.update({g.id: g for g in games})
            return games, round((time.perf_counter() - t0) * 1000, 3)
        except Exception as exc:
            logger.warning(f"Falha ao ler catálogo no DynamoDB: {exc}")
    return list(GAMES_DB.values()), round((time.perf_counter() - t0) * 1000, 3)


def _read_game(game_id: int, consistency: ConsistencyMode) -> tuple[Optional[Game], float]:
    table = _get_ddb_table()
    t0 = time.perf_counter()
    if table is not None:
        try:
            item = repository.get_item(game_id, consistent=(consistency == "strong"))
            latency_ms = round((time.perf_counter() - t0) * 1000, 3)
            if item:
                game = Game(**item)
                GAMES_DB[game_id] = game
                return game, latency_ms
            if consistency == "strong":
                GAMES_DB.pop(game_id, None)
            return None, latency_ms
        except Exception as exc:
            logger.warning(f"Falha ao ler jogo {game_id} no DynamoDB: {exc}")
    return GAMES_DB.get(game_id), round((time.perf_counter() - t0) * 1000, 3)


def _set_read_headers(response: Response, consistency: ConsistencyMode, latency_ms: float) -> dict:
    response.headers["X-Consistency-Mode"] = consistency
    response.headers["X-DB-Read-Latency-Ms"] = str(latency_ms)
    response.headers["X-Served-By-Node"] = NODE_URN
    return {"consistency_mode": consistency, "db_read_latency_ms": latency_ms, "served_by_node": NODE_URN}


def _resolve_actor(
    authorization: Optional[str] = Header(default=None),
    x_admin_token: Optional[str] = Header(default=None),
) -> tuple[Optional[auth.User], bool]:
    if auth.verify_admin_token(x_admin_token):
        return auth.optional_user(authorization=authorization), True
    user = auth.require_user(authorization=authorization)
    return user, bool(user and user.is_admin)


def _can_see_maintenance(
    g: Game,
    *,
    owner_id: Optional[str],
    include_maintenance: bool,
    status_filter: Optional[GameStatus],
    user: Optional[auth.User],
    is_admin: bool,
) -> bool:
    wants_maintenance = include_maintenance or status_filter == GameStatus.MAINTENANCE or bool(owner_id)
    if not wants_maintenance:
        return False
    if is_admin:
        return True
    if auth.AUTH_PROVIDER == "cognito":
        return user is not None and g.owner_id == user.sub
    return bool(owner_id and g.owner_id == owner_id)


def _is_read_admin(user: Optional[auth.User], x_admin_token: Optional[str]) -> bool:
    """Admin para leitura de PII/MAINTENANCE: JWT admin, X-Admin-Token ou modo demo local aberto."""
    if (user and user.is_admin) or auth.verify_admin_token(x_admin_token):
        return True
    return auth.AUTH_PROVIDER == "none" and not PRODUCTION_AWS and ADMIN_TOKEN is None


def _to_public_game(
    g: Game,
    meta: dict,
    *,
    user: Optional[auth.User] = None,
    is_admin: bool = False,
    cls=GamePublicResponse,
    **extra,
):
    """Oculta PII (current_rental_id e current_renter_name) para quem não é dono do jogo nem admin."""
    data = g.model_dump()
    can_see_pii = is_admin or (user is not None and g.owner_id == user.sub)
    if not can_see_pii:
        data["current_rental_id"] = None
        data["current_renter_name"] = None
    return cls(**data, **meta, **extra)


def _matches(
    g: Game,
    status_filter: Optional[GameStatus],
    category: Optional[str],
    owner_id: Optional[str],
    city: Optional[str] = None,
    uf: Optional[str] = None,
    q: Optional[str] = None,
    *,
    include_maintenance: bool = False,
    user: Optional[auth.User] = None,
    is_admin: bool = False,
) -> bool:
    if g.status == GameStatus.MAINTENANCE and not _can_see_maintenance(
        g,
        owner_id=owner_id,
        include_maintenance=include_maintenance,
        status_filter=status_filter,
        user=user,
        is_admin=is_admin,
    ):
        return False
    if q and q.strip():
        needle = normalize_geo_text(q)
        haystack = (
            normalize_geo_text(g.title),
            normalize_geo_text(g.description),
            normalize_geo_text(g.category),
        )
        if not any(needle in field for field in haystack):
            return False
    return (
        (not status_filter or g.status == status_filter)
        and (not category or g.category.lower() == category.strip().lower())
        and (not owner_id or g.owner_id == owner_id)
        and (not city or normalize_geo_text(g.city) == normalize_geo_text(city))
        and (not uf or g.uf.upper() == uf.strip().upper())
    )


@app.get("/health", tags=["Monitoramento"])
def health_check(
    response: Response = None,
    x_lamport_clock: Optional[int] = Header(default=None)
):
    """Endpoint de integridade para monitoramento (Health Check)."""
    clock = tick_lamport(x_lamport_clock)
    if response:
        response.headers["X-Lamport-Clock"] = str(clock)
    # Conta pela fonte de verdade (DynamoDB quando ativo), igual em todas as réplicas
    games, _ = _read_games("eventual")
    return {
        "status": "HEALTHY",
        "service": "catalog-service",
        "node_urn": NODE_URN,
        "instance_id": INSTANCE_ID,
        "total_games": len(games),
        "lamport_clock": clock
    }


@app.get("/metrics", tags=["Observabilidade"])
def get_metrics(
    response: Response,
    x_lamport_clock: Optional[int] = Header(default=None),
    _auth: None = Depends(auth.require_metrics_access),
):
    """RF-10: Métricas consolidadas de HTTP, auditoria de segurança e filas SQS/DLQ."""
    clock = tick_lamport(x_lamport_clock)
    response.headers["X-Lamport-Clock"] = str(clock)
    snap = observability.metrics.snapshot()
    return {
        "service": SERVICE_NAME,
        "node_urn": NODE_URN,
        "instance_id": INSTANCE_ID,
        "lamport_clock": clock,
        "uptime_seconds": snap["uptime_seconds"],
        "http": snap["http"],
        "security": snap["security"],
        "sqs": get_sqs_queue_metrics(),
    }


def log_dns_resolution():
    logger.info(f"Nó {NODE_URN} iniciado")
    for target in DNS_TARGETS:
        naming.resolve(target)


# Executa uma vez ao carregar o módulo (antes de o uvicorn aceitar conexões)
log_dns_resolution()


@app.get("/discovery", response_model=DiscoveryResponse, tags=["Observabilidade"])
def get_discovery(
    response: Response,
    x_lamport_clock: Optional[int] = Header(default=None),
    _admin: Optional[auth.User] = Depends(auth.require_admin),
):
    """
    FC-01: Descoberta de serviços, identidade de nó (URNs), resolução DNS e telemetria.
    """
    clock = tick_lamport(x_lamport_clock)
    response.headers["X-Lamport-Clock"] = str(clock)

    extras = naming.naming_extras(DNS_TARGETS)
    return DiscoveryResponse(
        service="catalog-service",
        node_urn=NODE_URN,
        instance_id=INSTANCE_ID,
        hostname=socket.gethostname(),
        local_ip=(extras["local_ips"] or ["127.0.0.1"])[0],
        dns_target=DNS_TARGET,
        dns_resolution=_resolve_dns(DNS_TARGET),
        lamport_clock=clock,
        dynamodb=_get_dynamodb_status(),
        timestamp=datetime.now(timezone.utc).isoformat(),
        **extras,
    )


@app.post("/games", response_model=GamePublicResponse, status_code=status.HTTP_201_CREATED, tags=["Catálogo"])
def create_game(
    payload: GameCreateRequest,
    response: Response,
    x_lamport_clock: Optional[int] = Header(default=None),
    user: Optional[auth.User] = Depends(auth.require_user),
):
    """FA-01: Cadastra um novo jogo de tabuleiro pelo locador sem expor coordenadas de GPS."""
    if user is not None and not user.is_admin:
        # O dono do anúncio é quem está logado, não o que veio no corpo
        payload = payload.model_copy(update={"owner_id": user.sub, "owner_name": payload.owner_name or user.name})
    clock = tick_lamport(x_lamport_clock)
    response.headers["X-Lamport-Clock"] = str(clock)
    with _lock:
        table = _get_ddb_table()
        max_id = max(GAMES_DB.keys(), default=0)
        if table is None:
            new_id = max_id + 1
            game = Game(id=new_id, lamport_clock=clock, **payload.model_dump())
            GAMES_DB[new_id] = game
        else:
            # O scan dá um palpite; a gravação condicional (attribute_not_exists) garante que duas
            # réplicas nunca fiquem com o mesmo ID: quem perde a corrida tenta o próximo.
            try:
                existing_ids = repository.scan_ids()
                max_id = max(max_id, max(existing_ids, default=0))
            except Exception as exc:
                logger.warning(f"Falha ao consultar maior ID no DynamoDB: {exc}")
            game = None
            for attempt in range(10):
                candidate = Game(id=max_id + 1 + attempt, lamport_clock=clock, **payload.model_dump())
                try:
                    repository.put_game(candidate, condition={"ConditionExpression": "attribute_not_exists(id)"})
                    game = candidate
                    break
                except Exception as exc:
                    if not is_conditional_failure(exc):
                        logger.error(f"Falha ao persistir o jogo no DynamoDB: {exc}")
                        raise HTTPException(
                            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Serviço de persistência temporariamente indisponível.",
                        )
            if game is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Não foi possível reservar um ID livre para o jogo; tente novamente.",
                )
            GAMES_DB[game.id] = game
    logger.info(f"[LAMPORT={clock}] Novo jogo cadastrado: ID={game.id}, URN={game.urn}")
    return _post_mutation_response(response, game.id, game)


def _post_mutation_response(response: Response, game_id: int, fallback):
    if _get_ddb_table() is not None:
        read_back, latency_ms = _read_game(game_id, "strong")
        meta = _set_read_headers(response, "strong", latency_ms)
        if read_back is not None:
            return GamePublicResponse(**read_back.model_dump(), **meta)
    else:
        meta = _set_read_headers(response, "strong", 0.0)
    if isinstance(fallback, Game):
        return GamePublicResponse(**fallback.model_dump(), **meta)
    return {**fallback, **meta}


@app.get("/games", response_model=List[GamePublicResponse], tags=["Catálogo"])
def list_games(
    response: Response,
    status_filter: Optional[GameStatus] = None,
    category: Optional[SafeStr] = Query(None, max_length=50),
    owner_id: Optional[SafeStr] = Query(None, max_length=128),
    city: Optional[SafeStr] = Query(None, min_length=1, max_length=100),
    uf: Optional[SafeUF] = Query(None),
    q: Optional[SafeStr] = Query(None, max_length=100, description="Busca por texto em título, descrição ou categoria"),
    include_maintenance: bool = Query(False),
    consistency: ConsistencyMode = "strong",
    user: Optional[auth.User] = Depends(auth.optional_user),
    x_admin_token: Optional[str] = Header(default=None),
):
    """FA-02 / FA-07: Lista jogos com filtros opcionais, busca por texto e ocultação de MAINTENANCE/PII."""
    is_admin = _is_read_admin(user, x_admin_token)
    games, latency_ms = _read_games(consistency)
    meta = _set_read_headers(response, consistency, latency_ms)
    return [
        _to_public_game(g, meta, user=user, is_admin=is_admin)
        for g in games
        if _matches(
            g,
            status_filter,
            category,
            owner_id,
            city=city,
            uf=uf,
            q=q,
            include_maintenance=include_maintenance,
            user=user,
            is_admin=is_admin,
        )
    ]


@app.get("/games/nearby", response_model=List[GameNearbyResponse], tags=["Catálogo"])
def list_nearby_games(
    response: Response,
    lat: float = Query(..., ge=-90.0, le=90.0, description="Latitude do locatário"),
    lon: float = Query(..., ge=-180.0, le=180.0, description="Longitude do locatário"),
    max_km: Optional[float] = Query(None, gt=0, le=5000.0, description="Raio máximo de busca em km"),
    radius_km: Optional[float] = Query(None, gt=0, le=5000.0, description="Alias opcional de max_km"),
    status_filter: Optional[GameStatus] = None,
    category: Optional[SafeStr] = Query(None, max_length=50),
    owner_id: Optional[SafeStr] = Query(None, max_length=128),
    city: Optional[SafeStr] = Query(None, min_length=1, max_length=100),
    uf: Optional[SafeUF] = Query(None),
    q: Optional[SafeStr] = Query(None, max_length=100, description="Busca por texto em título, descrição ou categoria"),
    include_maintenance: bool = Query(False),
    consistency: ConsistencyMode = "strong",
    user: Optional[auth.User] = Depends(auth.optional_user),
    x_admin_token: Optional[str] = Header(default=None),
):
    """FA-02 / FA-06 / FA-07: Calcula Haversine com interseção dupla de raios, busca por texto e ocultação de MAINTENANCE/PII."""
    is_admin = _is_read_admin(user, x_admin_token)
    effective_max_km = max_km if max_km is not None else (radius_km if radius_km is not None else 10.0)
    games, latency_ms = _read_games(consistency)
    meta = _set_read_headers(response, consistency, latency_ms)
    results = [
        _to_public_game(g, meta, user=user, is_admin=is_admin, cls=GameNearbyResponse, distance_km=dist)
        for g in games
        if _matches(
            g,
            status_filter,
            category,
            owner_id,
            city=city,
            uf=uf,
            q=q,
            include_maintenance=include_maintenance,
            user=user,
            is_admin=is_admin,
        )
        and (dist := calculate_haversine_distance(lat, lon, g.latitude, g.longitude)) <= effective_max_km
        and dist <= g.max_radius_km
    ]
    results.sort(key=lambda x: x.distance_km)
    return results


@app.get("/locations/cities", response_model=List[CityLocationResponse], tags=["Localização"])
def list_ibge_cities(
    response: Response,
    q: Optional[SafeStr] = Query(None, max_length=100, description="Busca por nome do município (ou 'Cidade, UF')"),
    uf: Optional[SafeUF] = Query(None, description="Filtro opcional por UF (2 letras)"),
    limit: Optional[int] = Query(None, ge=1, le=6000, description="Limite máximo de municípios retornados"),
):
    """FA-06: Lista ou filtra os municípios brasileiros do IBGE com coordenadas da sede."""
    response.headers["Cache-Control"] = "public, max-age=86400"
    return search_ibge_cities(q=q, uf=uf, limit=limit)


@app.get("/locations/cep/{cep}", response_model=CepLocationResponse, tags=["Localização"])
def lookup_cep(cep: str = Path(..., max_length=9, description="CEP brasileiro (8 dígitos com ou sem hífen)")):
    """FA-06: Resolve CEP brasileiro via BrasilAPI v2 / ViaCEP sem redirecionamentos SSRF."""
    try:
        return resolve_cep(cep)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    except CepNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except CepServiceUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))


@app.get("/games/{game_id}", response_model=GamePublicResponse, tags=["Catálogo"])
def get_game_by_id(
    game_id: int,
    response: Response,
    consistency: ConsistencyMode = "strong",
    user: Optional[auth.User] = Depends(auth.optional_user),
    x_admin_token: Optional[str] = Header(default=None),
):
    """Consulta um jogo específico com seletor de consistência, ocultando MAINTENANCE e PII para terceiros."""
    is_admin = _is_read_admin(user, x_admin_token)
    game, latency_ms = _read_game(game_id, consistency)
    meta = _set_read_headers(response, consistency, latency_ms)
    is_owner = user is not None and game is not None and game.owner_id == user.sub
    if game is None or (game.status == GameStatus.MAINTENANCE and not is_admin and not is_owner):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Jogo com ID {game_id} não encontrado no catálogo."
        )
    return _to_public_game(game, meta, user=user, is_admin=is_admin)


def _list_reviews_for_game(game_id: int) -> list[dict]:
    if repository.reviews_table is not None:
        try:
            items = repository.scan_reviews_by_game(game_id)
            for it in items:
                REVIEWS_DB[it["review_id"]] = it
            return sorted(items, key=lambda r: r.get("created_at", ""), reverse=True)
        except Exception as exc:
            logger.warning(f"Falha ao listar avaliações do jogo {game_id} no DynamoDB: {exc}")
    items = [r for r in REVIEWS_DB.values() if r.get("game_id") == game_id]
    return sorted(items, key=lambda r: r.get("created_at", ""), reverse=True)


def _core_add_review(
    game_id: int,
    rental_id: str,
    reviewer_name: str,
    rating: int,
    comment: Optional[str],
    clock: int,
) -> dict:
    with _lock:
        game = _get_game_for_mutation(game_id)
        if game is None:
            return {"status": 404, "detail": f"Jogo com ID {game_id} não encontrado no catálogo.", "lamport_clock": clock}

        review_id = rental_id
        if review_id in REVIEWS_DB:
            return {"status": 409, "detail": "Esta locação já foi avaliada.", "lamport_clock": clock}

        review = {
            "review_id": review_id,
            "game_id": game_id,
            "rental_id": rental_id,
            "reviewer_name": reviewer_name,
            "rating": int(rating),
            "comment": comment,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

        if repository.reviews_table is not None:
            try:
                repository.put_review(review)
            except Exception as exc:
                if is_conditional_failure(exc):
                    return {"status": 409, "detail": "Esta locação já foi avaliada.", "lamport_clock": clock}
                logger.error(f"Falha ao gravar avaliação da locação {rental_id} no DynamoDB: {exc}")
                return {"status": 503, "detail": "Serviço de persistência temporariamente indisponível.", "lamport_clock": clock}

        REVIEWS_DB[review_id] = review

        all_reviews = _list_reviews_for_game(game_id)
        if not any(r["review_id"] == review_id for r in all_reviews):
            all_reviews.append(review)
        count = len(all_reviews)
        avg = round(sum(int(r["rating"]) for r in all_reviews) / count, 2)

        updated_game = game.model_copy(
            update={
                "average_rating": avg,
                "reviews_count": count,
                "lamport_clock": clock,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        if _get_ddb_table() is not None:
            try:
                repository.update_game_rating(game_id, avg, count, clock)
            except Exception as exc:
                logger.warning(f"Falha ao atualizar agregados de avaliação do jogo {game_id} no DynamoDB: {exc}")
        GAMES_DB[game_id] = updated_game

    logger.info(f"[LAMPORT={clock}] Avaliação registrada: Jogo={game_id}, Rental={rental_id}, Nota={rating}, Média={avg} ({count})")
    return {"status": 201, "data": ReviewPublicResponse(**review).model_dump(), "lamport_clock": clock}


@app.post("/games/{game_id}/reviews", response_model=ReviewPublicResponse, status_code=status.HTTP_201_CREATED, tags=["Avaliações"])
def create_game_review_internal(
    game_id: int,
    payload: ReviewCreateInternalRequest,
    response: Response,
    x_lamport_clock: Optional[int] = Header(default=None),
    _internal: None = Depends(auth.require_service_or_admin),
):
    """Rota interna S2S chamada pelo rental-service para persistir avaliação e recalcular a média do jogo."""
    incoming_clock = x_lamport_clock if x_lamport_clock is not None else payload.lamport_clock
    clock = tick_lamport(incoming_clock)
    response.headers["X-Lamport-Clock"] = str(clock)
    res = _core_add_review(
        game_id=game_id,
        rental_id=payload.rental_id,
        reviewer_name=payload.reviewer_name,
        rating=payload.rating,
        comment=payload.comment,
        clock=clock,
    )
    if res["status"] != 201:
        raise HTTPException(status_code=res["status"], detail=res["detail"], headers={"X-Lamport-Clock": str(clock)})
    return res["data"]


@app.get("/games/{game_id}/reviews", response_model=List[ReviewPublicResponse], tags=["Avaliações"])
def list_game_reviews(
    game_id: int,
    response: Response,
    x_lamport_clock: Optional[int] = Header(default=None),
    user: Optional[auth.User] = Depends(auth.optional_user),
    x_admin_token: Optional[str] = Header(default=None),
):
    """Lista avaliações públicas de um jogo (sem expor e-mail do avaliador)."""
    clock = tick_lamport(x_lamport_clock)
    response.headers["X-Lamport-Clock"] = str(clock)
    is_admin = _is_read_admin(user, x_admin_token)
    game, _ = _read_game(game_id, "strong")
    is_owner = user is not None and game is not None and game.owner_id == user.sub
    if game is None or (game.status == GameStatus.MAINTENANCE and not is_admin and not is_owner):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Jogo com ID {game_id} não encontrado no catálogo.",
        )
    return [ReviewPublicResponse(**r) for r in _list_reviews_for_game(game_id)]


def _core_update_status(
    game_id: int,
    new_status: GameStatus,
    clock: int,
    user: Optional[auth.User] = None,
    is_admin: bool = False,
) -> dict:
    with _lock:
        game = _get_game_for_mutation(game_id)
        if game is None:
            logger.warning(f"Jogo ID={game_id} não encontrado para atualização de status.")
            return {"status": 404, "detail": f"Jogo com ID {game_id} não encontrado no catálogo.", "lamport_clock": clock}

        if not is_admin and user is not None and game.owner_id != user.sub:
            return {
                "status": 403,
                "detail": "Só o dono do anúncio pode alterar o status deste jogo.",
                "lamport_clock": clock,
            }

        if (
            (game.status == GameStatus.RENTED and new_status != GameStatus.AVAILABLE)
            or (game.status == GameStatus.MAINTENANCE and new_status == GameStatus.RENTED)
        ):
            logger.warning(f"[LAMPORT={clock}] Conflito 409: tentativa de alterar jogo ID={game_id} de {game.status.value} para {new_status.value}")
            return {
                "status": 409,
                "detail": f"Transição inválida de '{game.status.value}' para '{new_status.value}' no jogo '{game.title}'.",
                "lamport_clock": clock,
            }

        expected_version = game.version
        updated = game.model_copy(
            update={
                "status": new_status,
                "version": expected_version + 1,
                "lamport_clock": clock,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )

        table = _get_ddb_table()
        if table is not None:
            # Controle otimista: só grava se ninguém (outra réplica, uma reserva) mudou o item
            # desde a leitura forte acima. Sem isso, o put_item sobrescreve uma reserva concorrente.
            try:
                repository.put_game(updated, condition={
                    "ConditionExpression": "attribute_exists(id) AND #v = :expected AND #st = :expected_status",
                    "ExpressionAttributeNames": {"#v": "version", "#st": "status"},
                    "ExpressionAttributeValues": {
                        ":expected": expected_version,
                        ":expected_status": game.status.value,
                    },
                })
            except Exception as exc:
                current = _get_game_for_mutation(game_id)
                if is_conditional_failure(exc):
                    if current is None:
                        return {"status": 404, "detail": f"Jogo com ID {game_id} não encontrado no catálogo.", "lamport_clock": clock}
                    logger.warning(f"[LAMPORT={clock}] Conflito 409: jogo ID={game_id} mudou durante a atualização de status")
                    return {
                        "status": 409,
                        "detail": f"O jogo '{game.title}' foi alterado por outra operação; atualize e tente novamente.",
                        "lamport_clock": clock,
                    }
                logger.error(f"Falha ao persistir o status no DynamoDB: {exc}")
                return {
                    "status": 503,
                    "detail": "Serviço de persistência temporariamente indisponível.",
                    "lamport_clock": clock,
                }
        GAMES_DB[game_id] = updated
    return {"status": 200, "data": GamePublicResponse(**updated.model_dump(), served_by_node=NODE_URN).model_dump(), "lamport_clock": clock}


@app.patch("/games/{game_id}/status", response_model=GamePublicResponse, tags=["Catálogo"])
def update_game_status(
    game_id: int,
    payload: StatusUpdatePayload,
    response: Response,
    x_lamport_clock: Optional[int] = Header(default=None),
    actor: tuple[Optional[auth.User], bool] = Depends(_resolve_actor),
):
    """
    FA-05: Atualiza o status do jogo (bloqueia com 409 Conflict se estiver RENTED
    e tentar ir para MAINTENANCE ou ser locado novamente, permitindo devolução para AVAILABLE).
    """
    clock = tick_lamport(x_lamport_clock)
    response.headers["X-Lamport-Clock"] = str(clock)
    user, is_admin = actor
    logger.info(f"[LAMPORT={clock}] Atualização de status do jogo ID={game_id} para {payload.status.value}")
    res = _core_update_status(game_id, payload.status, clock, user=user, is_admin=is_admin)
    if res["status"] != 200:
        raise HTTPException(status_code=res["status"], detail=res["detail"])
    return _post_mutation_response(response, game_id, res["data"])


def _core_update_game(
    game_id: int,
    payload: GameUpdateRequest,
    clock: int,
    user: Optional[auth.User] = None,
    is_admin: bool = False,
) -> dict:
    with _lock:
        game = _get_game_for_mutation(game_id)
        if game is None:
            return {"status": 404, "detail": f"Jogo com ID {game_id} não encontrado no catálogo.", "lamport_clock": clock}

        if not is_admin and user is not None and game.owner_id != user.sub:
            return {
                "status": 403,
                "detail": "Só o dono do anúncio pode editar este jogo.",
                "lamport_clock": clock,
            }

        if game.status == GameStatus.RENTED:
            return {
                "status": 409,
                "detail": f"Não é possível editar o jogo '{game.title}' enquanto estiver alugado.",
                "lamport_clock": clock,
            }

        if payload.version is not None and payload.version != game.version:
            return {
                "status": 409,
                "detail": f"Conflito de versão no jogo '{game.title}': versão atual é {game.version}, recebida {payload.version}.",
                "lamport_clock": clock,
            }

        expected_version = game.version
        fields = payload.model_fields_set - {"version"}
        merged = game.model_dump()
        for field_name in fields:
            merged[field_name] = getattr(payload, field_name)
        if "latitude" in fields:
            if "city" not in fields or merged.get("city") is None:
                merged["city"] = ""
            if "uf" not in fields or merged.get("uf") is None:
                merged["uf"] = ""
        merged["version"] = expected_version + 1
        merged["lamport_clock"] = clock
        merged["updated_at"] = datetime.now(timezone.utc).isoformat()
        updated = Game(**merged)

        table = _get_ddb_table()
        if table is not None:
            try:
                repository.put_game(updated, condition={
                    "ConditionExpression": "attribute_exists(id) AND #v = :expected AND #st = :expected_status",
                    "ExpressionAttributeNames": {"#v": "version", "#st": "status"},
                    "ExpressionAttributeValues": {
                        ":expected": expected_version,
                        ":expected_status": game.status.value,
                    },
                })
            except Exception as exc:
                current = _get_game_for_mutation(game_id)
                if is_conditional_failure(exc):
                    if current is None:
                        return {"status": 404, "detail": f"Jogo com ID {game_id} não encontrado no catálogo.", "lamport_clock": clock}
                    return {
                        "status": 409,
                        "detail": f"O jogo '{game.title}' foi alterado por outra operação; atualize e tente novamente.",
                        "lamport_clock": clock,
                    }
                logger.error(f"Falha ao atualizar o jogo {game_id} no DynamoDB: {exc}")
                return {
                    "status": 503,
                    "detail": "Serviço de persistência temporariamente indisponível.",
                    "lamport_clock": clock,
                }
        GAMES_DB[game_id] = updated
    return {"status": 200, "data": GamePublicResponse(**updated.model_dump(), served_by_node=NODE_URN).model_dump(), "lamport_clock": clock}


@app.put("/games/{game_id}", response_model=GamePublicResponse, tags=["Catálogo"])
@app.patch("/games/{game_id}", response_model=GamePublicResponse, tags=["Catálogo"])
def update_game(
    game_id: int,
    payload: GameUpdateRequest,
    response: Response,
    x_lamport_clock: Optional[int] = Header(default=None),
    actor: tuple[Optional[auth.User], bool] = Depends(_resolve_actor),
):
    """FA-07: Atualiza dados do anúncio pelo dono (ou admin) com controle otimista."""
    clock = tick_lamport(x_lamport_clock)
    response.headers["X-Lamport-Clock"] = str(clock)
    user, is_admin = actor
    logger.info(f"[LAMPORT={clock}] Edição do jogo ID={game_id}")
    res = _core_update_game(game_id, payload, clock, user=user, is_admin=is_admin)
    if res["status"] != 200:
        raise HTTPException(status_code=res["status"], detail=res["detail"])
    return _post_mutation_response(response, game_id, res["data"])


@app.delete("/games/{game_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response, tags=["Catálogo"])
def delete_game(
    game_id: int,
    x_lamport_clock: Optional[int] = Header(default=None),
    actor: tuple[Optional[auth.User], bool] = Depends(_resolve_actor),
):
    """FA-07: Exclui o anúncio do dono (ou admin), bloqueando com 409 se estiver RENTED."""
    clock = tick_lamport(x_lamport_clock)
    user, is_admin = actor
    with _lock:
        game = _get_game_for_mutation(game_id)
        if game is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Jogo com ID {game_id} não encontrado no catálogo.",
            )
        if not is_admin and user is not None and game.owner_id != user.sub:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Só o dono do anúncio pode excluir este jogo.",
            )
        if game.status == GameStatus.RENTED:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Não é possível excluir o jogo '{game.title}' enquanto estiver alugado.",
            )
        table = _get_ddb_table()
        if table is not None:
            try:
                repository.delete_game_if_not_rented(game_id)
            except Exception as exc:
                current = _get_game_for_mutation(game_id)
                if is_conditional_failure(exc):
                    if current is None:
                        raise HTTPException(
                            status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"Jogo com ID {game_id} não encontrado no catálogo.",
                        )
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Não é possível excluir o jogo '{current.title}' enquanto estiver alugado.",
                    )
                logger.error(f"Falha ao excluir jogo {game_id} no DynamoDB: {exc}")
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Serviço de persistência temporariamente indisponível.",
                )
        GAMES_DB.pop(game_id, None)
    logger.info(f"[LAMPORT={clock}] Jogo ID={game_id} excluído do catálogo.")
    return Response(
        status_code=status.HTTP_204_NO_CONTENT,
        headers={"X-Lamport-Clock": str(clock), "X-Served-By-Node": NODE_URN},
    )


def _core_reserve(
    game_id: int,
    rental_id: str,
    renter_name: str,
    clock: int,
    renter_id: Optional[str] = None,
    renter_email: Optional[str] = None,
) -> dict:
    with _lock:
        game = _get_game_for_mutation(game_id)
        if game is None:
            logger.warning(f"Jogo ID={game_id} não encontrado para reserva.")
            return {"status": 404, "detail": f"Jogo com ID {game_id} não encontrado no catálogo.", "lamport_clock": clock}

        if (renter_id and game.owner_id == renter_id) or (
            renter_email and game.owner_id.strip().lower() == renter_email.strip().lower()
        ):
            logger.warning(f"[LAMPORT={clock}] Auto-aluguel bloqueado (403) no jogo ID={game_id} para owner={_log_safe(game.owner_id)}")
            return {
                "status": 403,
                "error_code": "SELF_RENTAL",
                "detail": "Você não pode alugar um jogo anunciado por você mesmo.",
                "lamport_clock": clock,
            }

        # Idempotência: se já estiver RENTED para o mesmo rental_id, confirma sem erro
        if game.status == GameStatus.RENTED and game.current_rental_id == rental_id:
            logger.info(f"[LAMPORT={clock}] Retentativa idempotente de reserva confirmada para jogo ID={game_id} (Rental={rental_id}).")
            return {
                "status": 200,
                "data": GamePublicResponse(**game.model_dump(), served_by_node=NODE_URN).model_dump(),
                "lamport_clock": clock,
            }

        if game.status != GameStatus.AVAILABLE:
            logger.warning(f"[LAMPORT={clock}] Conflito 409: Jogo ID={game_id} indisponível para reserva (status atual: {game.status.value})")
            return {"status": 409, "detail": f"O jogo '{game.title}' não está disponível para reserva no momento (status atual: {game.status.value}).", "lamport_clock": clock}

        prev_status = game.status
        prev_rental = game.current_rental_id
        prev_renter = game.current_renter_name
        prev_ver = game.version
        prev_clock = game.lamport_clock
        prev_updated_at = game.updated_at

        game.status = GameStatus.RENTED
        game.current_rental_id = rental_id
        game.current_renter_name = renter_name
        game.version += 1
        game.lamport_clock = clock
        game.updated_at = datetime.now(timezone.utc).isoformat()

    # I/O DynamoDB executado fora do lock em memória para evitar thread starvation
    table = _get_ddb_table()
    if table is not None:
        try:
            repository.reserve_game_atomically(game_id, rental_id, clock, renter_name)
        except Exception as exc:
            with _lock:
                game.status = prev_status
                game.current_rental_id = prev_rental
                game.current_renter_name = prev_renter
                game.version = prev_ver
                game.lamport_clock = prev_clock
                game.updated_at = prev_updated_at
            if is_conditional_failure(exc):
                # Sincroniza estado real do DynamoDB em caso de disputa concorrente
                _get_game_for_mutation(game_id)
                logger.warning(f"[LAMPORT={clock}] DynamoDB ConditionalCheckFailedException para jogo ID={game_id}")
                return {"status": 409, "detail": f"Conflito de concorrência: o jogo '{game.title}' acabou de ser reservado por outro locatário.", "lamport_clock": clock}
            logger.warning(f"Erro ao persistir reserva no DynamoDB: {exc}")
            return {"status": 503, "detail": "Serviço de persistência temporariamente indisponível.", "lamport_clock": clock}

    if table is not None:
        # Não reescrever o item de forma incondicional: a reserva já foi aplicada pelo
        # update condicional acima. Relê o estado canônico para responder sem lost update.
        game = _get_game_for_mutation(game_id) or game
    logger.info(f"[LAMPORT={clock}] Jogo ID={game_id} reservado com sucesso para rental {rental_id}.")
    return {
        "status": 200,
        "data": GamePublicResponse(**game.model_dump(), served_by_node=NODE_URN).model_dump(),
        "lamport_clock": clock,
    }


@app.post("/games/{game_id}/reserve", response_model=GamePublicResponse, tags=["Catálogo"])
def reserve_game(
    game_id: int,
    payload: GameReserveRequest,
    response: Response,
    x_lamport_clock: Optional[int] = Header(default=None),
    _internal: None = Depends(auth.require_service_or_admin),
):
    """
    FA-03 / FA-04: Reserva atômica de exemplar para locação.
    Garante exclusão mútua: se o jogo não estiver AVAILABLE, rejeita imediatamente com 409 Conflict.
    Suporta retentativas idempotentes para a mesma locação (mesmo rental_id).
    """
    incoming_clock = x_lamport_clock if x_lamport_clock is not None else payload.lamport_clock
    clock = tick_lamport(incoming_clock)
    response.headers["X-Lamport-Clock"] = str(clock)
    logger.info(f"[LAMPORT={clock}] Tentativa de reserva atômica para o jogo ID={game_id} (Rental={_log_safe(payload.rental_id)}, Locatário={_log_safe(payload.renter_name)})")
    res = _core_reserve(
        game_id,
        payload.rental_id,
        payload.renter_name,
        clock,
        renter_id=payload.renter_id,
        renter_email=payload.renter_email,
    )
    if res["status"] != 200:
        err_headers = {"X-Lamport-Clock": str(res.get("lamport_clock", clock))}
        if "error_code" in res:
            err_headers["X-Error-Code"] = res["error_code"]
            return JSONResponse(
                status_code=res["status"],
                content={"detail": res["detail"], "error_code": res["error_code"]},
                headers=err_headers,
            )
        raise HTTPException(
            status_code=res["status"],
            detail=res["detail"],
            headers=err_headers,
        )
    return res["data"]


def _core_release(game_id: int, rental_id: Optional[str], is_forced: bool, clock: int) -> dict:
    with _lock:
        game = _get_game_for_mutation(game_id)
        if game is None:
            logger.warning(f"Jogo ID={game_id} não encontrado para liberação.")
            return {"status": 404, "detail": f"Jogo com ID {game_id} não encontrado no catálogo.", "lamport_clock": clock}

        # Validação de segurança: se o jogo estiver RENTED com um rental_id ativo,
        # exige confirmação do rental_id correspondente (salvo se liberação forçada)
        if not is_forced and game.status == GameStatus.RENTED and game.current_rental_id:
            if not rental_id or rental_id != game.current_rental_id:
                logger.warning(
                    f"[LAMPORT={clock}] Conflito 409 na liberação: rental_id fornecido '{rental_id}' "
                    f"não coincide com a locação ativa '{game.current_rental_id}' do jogo ID={game_id}."
                )
                return {
                    "status": 409,
                    "detail": f"Operação negada: o rental_id informado não corresponde à locação ativa do jogo '{game.title}'.",
                    "lamport_clock": clock,
                }

        prev_status = game.status
        prev_rental = game.current_rental_id
        prev_renter = game.current_renter_name
        prev_version = game.version
        prev_clock = game.lamport_clock
        prev_updated_at = game.updated_at

        game.status = GameStatus.AVAILABLE
        game.current_rental_id = None
        game.current_renter_name = None
        game.version += 1
        game.lamport_clock = clock
        game.updated_at = datetime.now(timezone.utc).isoformat()

    table = _get_ddb_table()
    if table is not None:
        try:
            repository.release_game_atomically(game_id, clock, rental_id=rental_id, is_forced=is_forced)
        except Exception as exc:
            with _lock:
                game.status = prev_status
                game.current_rental_id = prev_rental
                game.current_renter_name = prev_renter
                game.version = prev_version
                game.lamport_clock = prev_clock
                game.updated_at = prev_updated_at
            if is_conditional_failure(exc):
                # A liberação local já foi desfeita; recarrega o estado canônico do DynamoDB
                _get_game_for_mutation(game_id)
                return {
                    "status": 409,
                    "detail": f"Operação negada: o rental_id informado não corresponde à locação ativa do jogo '{game.title}'.",
                    "lamport_clock": clock,
                }
            logger.warning(f"Erro ao persistir liberação no DynamoDB: {exc}")
            return {"status": 503, "detail": "Serviço de persistência temporariamente indisponível.", "lamport_clock": clock}
        game = _get_game_for_mutation(game_id) or game

    logger.info(f"[LAMPORT={clock}] Jogo ID={game_id} liberado com sucesso para AVAILABLE.")
    return {"status": 200, "data": GamePublicResponse(**game.model_dump(), served_by_node=NODE_URN).model_dump(), "lamport_clock": clock}


@app.post("/games/{game_id}/release", response_model=GamePublicResponse, tags=["Catálogo"])
def release_game(
    game_id: int,
    response: Response,
    payload: Optional[GameReleaseRequest] = None,
    force: bool = Query(False, description="Liberação administrativa forçada ignorando validação de rental_id"),
    x_lamport_clock: Optional[int] = Header(default=None),
    x_admin_token: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    _internal: None = Depends(auth.require_service_or_admin),
):
    """
    FB-01: Liberação atômica de exemplar alugado.
    Restaura status para AVAILABLE e limpa vínculos de locação ativa.
    Exige validação do rental_id da locação ativa para prevenir liberações desautorizadas.
    """
    incoming_clock = x_lamport_clock if x_lamport_clock is not None else (payload.lamport_clock if payload else None)
    clock = tick_lamport(incoming_clock)
    response.headers["X-Lamport-Clock"] = str(clock)
    logger.info(f"[LAMPORT={clock}] Liberação de exemplar solicitada para o jogo ID={game_id}")

    is_forced = force or (payload.force if payload else False)
    if is_forced:
        # Ignora o rental_id ativo: só administradores (grupo admin do Cognito ou X-Admin-Token)
        auth.require_admin(authorization=authorization, x_admin_token=x_admin_token)
        _authorize_forced_release(x_admin_token)
    rental_id = payload.rental_id if payload else None
    res = _core_release(game_id, rental_id, is_forced, clock)
    if res["status"] != 200:
        err_headers = {"X-Lamport-Clock": str(res.get("lamport_clock", clock))}
        if "error_code" in res:
            err_headers["X-Error-Code"] = res["error_code"]
            return JSONResponse(
                status_code=res["status"],
                content={"detail": res["detail"], "error_code": res["error_code"]},
                headers=err_headers,
            )
        raise HTTPException(
            status_code=res["status"],
            detail=res["detail"],
            headers=err_headers,
        )
    return res["data"]


# ---------------------------------------------------------
# Consumidor Amazon SQS para comunicação inter-serviços
# ---------------------------------------------------------
def _get_sqs_client():
    import boto3
    endpoint = os.getenv("SQS_ENDPOINT_URL") or None
    region = os.getenv("AWS_REGION", "sa-east-1")
    creds = {
        "aws_access_key_id": os.getenv("AWS_ACCESS_KEY_ID", "local"),
        "aws_secret_access_key": os.getenv("AWS_SECRET_ACCESS_KEY", "local"),
    } if endpoint else {}
    return boto3.client("sqs", endpoint_url=endpoint, region_name=region, **creds)


def _normalize_sqs_url(queue_url: str, endpoint: Optional[str]) -> str:
    if endpoint and "://" in queue_url:
        from urllib.parse import urlparse, urlunparse
        end_p = urlparse(endpoint)
        q_p = urlparse(queue_url)
        return urlunparse(q_p._replace(scheme=end_p.scheme, netloc=end_p.netloc))
    return queue_url


SQS_DETERMINISTIC_STATUSES = {200, 201, 400, 403, 404, 409}


def _get_or_create_sqs_queue(sqs, name: str, endpoint: Optional[str], attributes: Optional[dict] = None) -> str:
    try:
        url = sqs.get_queue_url(QueueName=name)["QueueUrl"]
    except Exception:
        try:
            kwargs = {"QueueName": name}
            if attributes:
                kwargs["Attributes"] = attributes
            url = sqs.create_queue(**kwargs)["QueueUrl"]
        except Exception:
            # Corrida entre processos: outra instância pode ter criado a fila neste instante
            url = sqs.get_queue_url(QueueName=name)["QueueUrl"]
    return _normalize_sqs_url(url, endpoint)


def _ensure_sqs_queue_with_dlq(
    sqs,
    req_queue_name: str,
    endpoint: Optional[str],
    dlq_name: Optional[str] = None,
    max_receive_count: Optional[int] = None,
) -> tuple[str, str]:
    """
    Provisiona a Dead-Letter Queue (gamerent_catalog_dlq) e vincula a RedrivePolicy
    na fila principal de requisições do catálogo (compatível com ElasticMQ e Amazon SQS).
    """
    import json

    dlq_queue_name = dlq_name or os.getenv("CATALOG_DLQ_NAME", "gamerent_catalog_dlq")
    max_receives = max_receive_count or int(os.getenv("SQS_MAX_RECEIVE_COUNT", "3"))

    dlq_url = _get_or_create_sqs_queue(sqs, dlq_queue_name, endpoint)
    dlq_attrs = sqs.get_queue_attributes(QueueUrl=dlq_url, AttributeNames=["QueueArn"]).get("Attributes", {})
    dlq_arn = dlq_attrs.get("QueueArn")

    redrive_policy = (
        json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": str(max_receives)})
        if dlq_arn
        else None
    )
    req_attrs = {"RedrivePolicy": redrive_policy} if redrive_policy else None
    req_url = _get_or_create_sqs_queue(sqs, req_queue_name, endpoint, attributes=req_attrs)

    if redrive_policy:
        try:
            sqs.set_queue_attributes(QueueUrl=req_url, Attributes={"RedrivePolicy": redrive_policy})
            logger.info(
                f"[SQS_DLQ] RedrivePolicy configurada na fila '{req_queue_name}' -> "
                f"DLQ '{dlq_queue_name}' (maxReceiveCount={max_receives})"
            )
        except Exception as exc:
            logger.warning(f"[SQS_DLQ] Não foi possível aplicar RedrivePolicy em '{req_queue_name}': {exc}")

    return req_url, dlq_url


def get_sqs_queue_metrics(sqs=None) -> dict:
    """
    Consulta atributos ApproximateNumberOfMessages e ApproximateNumberOfMessagesNotVisible
    da fila principal e da DLQ do catálogo para exibição em /metrics e /admin.
    """
    endpoint = os.getenv("SQS_ENDPOINT_URL") or None
    use_sqs = bool(endpoint) or os.getenv("USE_SQS", "").lower() in ("1", "true", "yes")
    if sqs is None and not use_sqs:
        return {"enabled": False, "queues": {}}

    req_queue_name = os.getenv("CATALOG_REQUESTS_QUEUE_NAME", "gamerent_catalog_requests")
    dlq_queue_name = os.getenv("CATALOG_DLQ_NAME", "gamerent_catalog_dlq")
    result = {"enabled": True, "queues": {}}
    try:
        client = sqs or _get_sqs_client()
        for label, qname in (("requests", req_queue_name), ("dlq", dlq_queue_name)):
            try:
                qurl = _normalize_sqs_url(client.get_queue_url(QueueName=qname)["QueueUrl"], endpoint)
                attrs = client.get_queue_attributes(
                    QueueUrl=qurl,
                    AttributeNames=[
                        "ApproximateNumberOfMessages",
                        "ApproximateNumberOfMessagesNotVisible",
                    ],
                ).get("Attributes", {})
                result["queues"][label] = {
                    "name": qname,
                    "approximate_messages": int(attrs.get("ApproximateNumberOfMessages", 0)),
                    "approximate_messages_not_visible": int(attrs.get("ApproximateNumberOfMessagesNotVisible", 0)),
                }
            except Exception as exc:
                result["queues"][label] = {"name": qname, "error": str(exc)}
    except Exception as exc:
        result["error"] = str(exc)
    return result


def _process_sqs_message(sqs, req_url: str, msg: dict, endpoint: Optional[str]) -> bool:
    """
    Processa uma única mensagem SQS do catálogo sem perda silenciosa.
    Retorna True se a mensagem foi confirmada (deletada) ou False se mantida na fila
    para reentrega automática após VisibilityTimeout (até encaminhamento à DLQ).
    """
    import json

    receipt = msg["ReceiptHandle"]
    msg_id = msg.get("MessageId", "unknown")
    receive_count = int((msg.get("Attributes") or {}).get("ApproximateReceiveCount", 1))

    req_token = None
    try:
        body = json.loads(msg["Body"])
        if body.get("request_id"):
            req_token = observability.set_request_id(body.get("request_id"))
        corr_id = body.get("correlation_id")
        reply_to = body.get("reply_to")
        if reply_to:
            reply_to = _normalize_sqs_url(reply_to, endpoint)
        action = body.get("action")
        payload = body.get("payload", {})
        clock = tick_lamport(payload.get("lamport_clock"))

        # Autenticação da mensagem (espelha auth.require_service_or_admin das rotas HTTP):
        # com SERVICE_TOKEN configurado, qualquer ação exige o token no corpo da mensagem.
        if not auth.verify_service_token(body.get("service_token")):
            res = {"status": 403, "detail": "Mensagem SQS rejeitada: service_token ausente ou inválido.", "lamport_clock": clock}
        elif action == "set_status":
            # set_status exige contexto de dono (auth.require_user + checagem de owner no
            # HTTP). Via SQS não existe esse contexto, então negar evita escalada de privilégio.
            res = {"status": 403, "detail": "Atualização de status não é permitida via SQS; use o endpoint HTTP autenticado.", "lamport_clock": clock}
        elif action == "reserve":
            res = _core_reserve(
                payload["game_id"],
                payload["rental_id"],
                payload["renter_name"],
                clock,
                renter_id=payload.get("renter_id"),
                renter_email=payload.get("renter_email"),
            )
        elif action == "release":
            if payload.get("force"):
                # A liberação forçada ignora a locação ativa e não deve ser aceita
                # por mensageria interna; use o endpoint HTTP com ADMIN_TOKEN.
                res = {"status": 403, "detail": "Liberação forçada não é permitida via SQS.", "lamport_clock": clock}
            else:
                res = _core_release(payload["game_id"], payload.get("rental_id"), False, clock)
        elif action == "add_review":
            res = _core_add_review(
                game_id=int(payload["game_id"]),
                rental_id=payload["rental_id"],
                reviewer_name=payload["reviewer_name"],
                rating=int(payload["rating"]),
                comment=payload.get("comment"),
                clock=clock,
            )
        elif action == "get_game":
            gid = payload["game_id"]
            game, _ = _read_game(gid, "strong")
            if game is None:
                res = {"status": 404, "detail": f"Jogo {gid} não encontrado.", "lamport_clock": clock}
            else:
                res = {"status": 200, "data": GamePublicResponse(**game.model_dump(), served_by_node=NODE_URN).model_dump(), "lamport_clock": clock}
        else:
            res = {"status": 400, "detail": f"Ação desconhecida: {action}", "lamport_clock": clock}

        status_code = int(res.get("status", 500))
        if status_code not in SQS_DETERMINISTIC_STATUSES:
            logger.warning(
                f"[SQS_CONSUMER] Falha transitória (status={status_code}) na mensagem {msg_id} "
                f"(action={action}, receive_count={receive_count}). Mensagem mantida na fila para reentrega/DLQ."
            )
            return False

        if reply_to and corr_id:
            res["correlation_id"] = corr_id
            sqs.send_message(QueueUrl=reply_to, MessageBody=json.dumps(res))

        sqs.delete_message(QueueUrl=req_url, ReceiptHandle=receipt)
        return True
    except Exception as exc:
        logger.error(
            f"[SQS_CONSUMER] [REQ_ID={observability.get_request_id()}] Exceção ao processar mensagem SQS {msg_id} "
            f"(receive_count={receive_count}): {exc}. Mensagem NÃO deletada para permitir reentrega/DLQ."
        )
        return False
    finally:
        if req_token is not None:
            observability.reset_request_id(req_token)


def _sqs_worker():
    endpoint = os.getenv("SQS_ENDPOINT_URL") or None
    req_queue_name = os.getenv("CATALOG_REQUESTS_QUEUE_NAME", "gamerent_catalog_requests")
    sqs = None
    req_url = None

    while True:
        try:
            sqs = _get_sqs_client()
            req_url, dlq_url = _ensure_sqs_queue_with_dlq(sqs, req_queue_name, endpoint)
            logger.info(f"Consumidor SQS do Catálogo ativo na fila: {req_url} (DLQ: {dlq_url})")
            break
        except Exception as exc:
            logger.warning(f"Aguardando inicialização da fila SQS {req_queue_name}: {exc}")
            time.sleep(2)

    while True:
        try:
            resp = sqs.receive_message(
                QueueUrl=req_url,
                MaxNumberOfMessages=5,
                WaitTimeSeconds=2,
                AttributeNames=["ApproximateReceiveCount"],
            )
            for msg in resp.get("Messages", []):
                _process_sqs_message(sqs, req_url, msg, endpoint)
        except Exception:
            time.sleep(1)


if os.getenv("ENABLE_SQS_CONSUMER", "true").lower() in ("1", "true", "yes") and (os.getenv("SQS_ENDPOINT_URL") or os.getenv("USE_SQS", "").lower() in ("1", "true", "yes")):
    threading.Thread(target=_sqs_worker, daemon=True).start()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
