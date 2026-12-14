import asyncio
import logging
import os
import socket
import threading
import uuid
from datetime import datetime, timezone
from typing import Dict, List, Literal, Optional
from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from models import (
    CartResponse,
    CartUpdateRequest,
    CheckoutRequest,
    DiscoveryResponse,
    DNSResolutionInfo,
    DynamoDBStatusInfo,
    PaymentMethod,
    RentalCreateRequest,
    RentalResponse,
    RentalStatus,
    ReviewCreateRequest,
    ReviewResponse,
    SagaResponse,
    SagaStep,
)
from database import repository
from catalog_client import (
    CatalogClient,
    CatalogCommunicationError,
    GameConflictError,
    GameNotFoundError,
    SelfRentalError,
)
import naming
import auth
import observability
from lamport_clock import LamportClock, clock as lamport_clock, get_lamport_time, tick_lamport
from resilience import CircuitBreakerOpenError
from security_validators import SafeStr

# Configuração de Logs
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [RENTAL-SERVICE] %(message)s"
)
logger = logging.getLogger("rental-service")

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
    title="GameRent — Rental Service",
    description="Microsserviço de Orquestração de Reservas e Locação com Comunicação Inter-Serviços.",
    version="1.0.0",
    docs_url=None if PRODUCTION_AWS else "/docs",
    redoc_url=None if PRODUCTION_AWS else "/redoc",
    openapi_url=None if PRODUCTION_AWS else "/openapi.json",
)

app.add_middleware(CORSMiddleware, **auth.cors_settings())
app.add_middleware(
    observability.ObservabilityMiddleware,
    get_lamport_fn=get_lamport_time,
    service_name="rental-service",
)


@app.exception_handler(Exception)
async def _unhandled_exception_handler(_request, exc: Exception):
    logger.exception("Erro interno não tratado no rental-service: %s", exc)
    return JSONResponse(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, content={"detail": "Erro interno no servidor."})

SERVICE_NAME = "rental-service"
INSTANCE_ID = naming.instance_id()
NODE_URN = naming.node_urn(SERVICE_NAME, INSTANCE_ID)
DNS_TARGET = os.getenv("DNS_DISCOVERY_TARGET", os.getenv("CATALOG_SERVICE_URL", f"catalog.{naming.INTERNAL_DOMAIN}"))
# dns[0] é o catálogo (o que este nó precisa achar); depois o próprio nome do rental
DNS_TARGETS = [DNS_TARGET, f"rental.{naming.INTERNAL_DOMAIN}"]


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
    name = os.getenv("RENTALS_TABLE_NAME", "gamerent_rentals")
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


# Inicializa o cliente de comunicação com o Catalog-Service
catalog_client = CatalogClient()

# Base em memória para reservas e sagas (cache/fallback; fonte da verdade é o DynamoDB)
RENTALS_DB: Dict[str, dict] = {}
SAGAS_DB: Dict[str, dict] = {}


def _get_ddb_table():
    """Retorna a tabela do DynamoDB via repositório (database.py).

    A criação automática da tabela ``gamerent_rentals`` fica no repositório; aqui apenas
    devolvemos a referência (``None`` quando o banco não está configurado/indisponível).
    """
    return repository.table


def _save_rental(record: dict) -> RentalResponse:
    """Persiste no DynamoDB ANTES de atualizar o cache RENTALS_DB."""
    rental_id = record["rental_id"]
    record_copy = dict(record)
    if repository.connected:
        try:
            repository.put_rental(record_copy)
        except Exception as exc:
            logger.error(f"Falha ao persistir locação {rental_id} no DynamoDB: {exc}")
            if os.getenv("USE_DYNAMODB", "").lower() in ("1", "true", "yes") or repository.enabled:
                raise
    elif os.getenv("USE_DYNAMODB", "").lower() in ("1", "true", "yes"):
        raise RuntimeError("DynamoDB obrigatório mas desconectado")
    RENTALS_DB[rental_id] = record_copy
    return RentalResponse(**record_copy)


def _get_rental_by_id(rental_id: str) -> Optional[dict]:
    """Consulta o DynamoDB como fonte da verdade primeiro; cai no cache local se desconectado."""
    if repository.connected:
        try:
            item = repository.get_rental(rental_id)
            if item:
                RENTALS_DB[rental_id] = item
                return dict(item)
            RENTALS_DB.pop(rental_id, None)
            return None
        except Exception as exc:
            logger.warning(f"Falha ao buscar locação {rental_id} no DynamoDB, usando cache: {exc}")
    cached = RENTALS_DB.get(rental_id)
    return dict(cached) if cached else None


_saga_lock = threading.Lock()


def _save_saga(record: dict) -> dict:
    saga_id = record["saga_id"]
    record_copy = dict(record)
    if repository.sagas_table is not None:
        try:
            repository.put_saga(record_copy)
        except Exception as exc:
            logger.error(f"Falha ao persistir Saga {saga_id} no DynamoDB: {exc}")
    with _saga_lock:
        SAGAS_DB[saga_id] = record_copy
    return record_copy


def _claim_saga(record: dict) -> tuple[bool, Optional[dict]]:
    """Grava a Saga como STARTED atomicamente (put_item condicional + lock local).

    Retorna (True, None) se reservou, ou (False, existing) se saga_id já existir.
    """
    saga_id = record["saga_id"]
    record_copy = dict(record)
    if repository.sagas_table is not None:
        try:
            created = repository.put_saga_if_absent(record_copy)
            if not created:
                return False, _get_saga_by_id(saga_id)
            with _saga_lock:
                SAGAS_DB[saga_id] = record_copy
            return True, None
        except Exception as exc:
            logger.error(f"Falha ao registrar Saga STARTED {saga_id} no DynamoDB: {exc}")
    with _saga_lock:
        existing = SAGAS_DB.get(saga_id)
        if existing is not None:
            return False, dict(existing)
        SAGAS_DB[saga_id] = record_copy
    return True, None


def _get_saga_by_id(saga_id: str) -> Optional[dict]:
    if repository.sagas_table is not None:
        try:
            item = repository.get_saga(saga_id)
            if item:
                SAGAS_DB[saga_id] = item
                return dict(item)
            SAGAS_DB.pop(saga_id, None)
            return None
        except Exception as exc:
            logger.warning(f"Falha ao buscar Saga {saga_id} no DynamoDB, usando cache: {exc}")
    cached = SAGAS_DB.get(saga_id)
    return dict(cached) if cached else None


def _find_saga_by_idempotency_key(idempotency_key: str, renter_email: str) -> Optional[dict]:
    if repository.sagas_table is not None:
        try:
            item = repository.find_saga_by_idempotency_key(idempotency_key, renter_email)
            if item:
                SAGAS_DB[item["saga_id"]] = item
                return dict(item)
        except Exception as exc:
            logger.warning(f"Falha ao consultar idempotency_key no DynamoDB, usando cache: {exc}")
    for s in SAGAS_DB.values():
        if s.get("idempotency_key") == idempotency_key and (s.get("renter_email") or "").lower() == renter_email.lower():
            return dict(s)
    return None


CARTS_DB: Dict[str, dict] = {}
_cart_lock = threading.Lock()


def _resolve_cart_user_id(current_user: Optional[auth.User], user_id: Optional[str]) -> str:
    if current_user is not None:
        return current_user.sub
    if not user_id or not user_id.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Informe user_id no modo local.")
    return user_id.strip().lower()


def _get_cart(user_id: str) -> dict:
    if repository.carts_table is not None:
        try:
            item = repository.get_cart(user_id)
            with _cart_lock:
                if item:
                    CARTS_DB[user_id] = item
                    return dict(item)
                CARTS_DB.pop(user_id, None)
                return {"user_id": user_id, "items": [], "updated_at": None}
        except Exception as exc:
            logger.warning(f"Falha ao ler carrinho de {_log_safe(user_id)} no DynamoDB, usando cache: {exc}")
    with _cart_lock:
        cached = CARTS_DB.get(user_id)
        return dict(cached) if cached else {"user_id": user_id, "items": [], "updated_at": None}


def _save_cart(user_id: str, items: list[dict]) -> dict:
    updated_at = datetime.now(timezone.utc).isoformat()
    if not items:
        _delete_cart(user_id, strict=True)
        return {"user_id": user_id, "items": [], "updated_at": updated_at}
    if repository.carts_table is not None:
        try:
            repository.put_cart(user_id, items, updated_at)
        except Exception as exc:
            logger.error(f"Falha ao persistir carrinho de {_log_safe(user_id)} no DynamoDB: {exc}")
            if os.getenv("USE_DYNAMODB", "").lower() in ("1", "true", "yes"):
                raise
    record = {"user_id": user_id, "items": items, "updated_at": updated_at}
    with _cart_lock:
        CARTS_DB[user_id] = record
    return dict(record)


def _delete_cart(user_id: str, *, strict: bool = False) -> None:
    if repository.carts_table is not None:
        try:
            repository.delete_cart(user_id)
        except Exception as exc:
            logger.warning(f"Falha ao limpar carrinho de {_log_safe(user_id)} no DynamoDB: {exc}")
            if strict and os.getenv("USE_DYNAMODB", "").lower() in ("1", "true", "yes"):
                raise
    with _cart_lock:
        CARTS_DB.pop(user_id, None)


def _find_rentals(
    renter_email: Optional[str] = None,
    owner_id: Optional[str] = None,
    game_id: Optional[int] = None,
    status_filter: Optional[RentalStatus] = None
) -> List[dict]:
    """Consulta locações no DynamoDB ou na memória local com suporte a múltiplos predicados de filtro."""
    if repository.connected:
        try:
            items = repository.scan_rentals(
                renter_email=renter_email,
                owner_id=owner_id,
                game_id=game_id,
                status_filter=status_filter,
            )
            for item in items:
                RENTALS_DB[item["rental_id"]] = item
            return items
        except Exception as exc:
            logger.warning(f"Falha ao consultar DynamoDB, utilizando base em memória: {exc}")

    # Fallback em memória local
    status_val = status_filter.value if isinstance(status_filter, RentalStatus) else (str(status_filter) if status_filter else None)
    return [
        r for r in RENTALS_DB.values()
        if (not renter_email or r.get("renter_email") == renter_email)
        and (not owner_id or r.get("owner_id") == owner_id)
        and (game_id is None or r.get("game_id") == game_id)
        and (not status_val or (r.get("status").value if isinstance(r.get("status"), RentalStatus) else r.get("status")) == status_val)
    ]


@app.get("/health", tags=["Monitoramento"])
def health_check(
    response: Response = None,
    x_lamport_clock: Optional[int] = Header(default=None)
):
    """Health check do rental-service."""
    clock = tick_lamport(x_lamport_clock)
    if response:
        response.headers["X-Lamport-Clock"] = str(clock)
    total_rentals = len(RENTALS_DB)
    if repository.connected:
        try:
            total_rentals = repository.count_rentals()
        except Exception as exc:
            logger.warning(f"Falha ao contar locações no DynamoDB para /health: {exc}")
    return {
        "status": "HEALTHY",
        "service": "rental-service",
        "node_urn": NODE_URN,
        "instance_id": INSTANCE_ID,
        "total_rentals": total_rentals,
        "target_catalog_url": catalog_client.base_url,
        "catalog_target_urls": catalog_client.target_urls,
        "circuit_breaker": catalog_client.circuit_breaker.snapshot(),
        "lamport_clock": clock
    }


@app.get("/metrics", tags=["Observabilidade"])
def get_metrics(
    response: Response,
    x_lamport_clock: Optional[int] = Header(default=None),
    _auth: None = Depends(auth.require_metrics_access),
):
    """RF-10: Métricas consolidadas de HTTP, auditoria de segurança, Circuit Breaker, Retry e SQS/DLQ."""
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
        "resilience": {
            "circuit_breaker": catalog_client.circuit_breaker.snapshot(),
            "retry": snap["retry"],
        },
        "sqs": catalog_client.get_queue_metrics(),
    }

def log_dns_resolution():
    logger.info(f"Nó {NODE_URN} iniciado; catálogo em {catalog_client.base_url}")
    naming.resolve(catalog_client.base_url)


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
        service="rental-service",
        node_urn=NODE_URN,
        instance_id=INSTANCE_ID,
        hostname=socket.gethostname(),
        local_ip=(extras["local_ips"] or ["127.0.0.1"])[0],
        dns_target=DNS_TARGET,
        dns_resolution=_resolve_dns(DNS_TARGET),
        lamport_clock=clock,
        dynamodb=_get_dynamodb_status(),
        timestamp=datetime.now(timezone.utc).isoformat(),
        circuit_breaker=catalog_client.circuit_breaker.snapshot(),
        **extras,
    )


@app.post("/rentals", response_model=RentalResponse, status_code=status.HTTP_201_CREATED, tags=["Locações"])
async def create_rental(
    payload: RentalCreateRequest,
    response: Response,
    x_lamport_clock: Optional[int] = Header(default=None),
    user: Optional[auth.User] = Depends(auth.require_user),
):
    """
    FA-03 / FA-04 / FB-01: Cria uma nova locação atômica de jogo de tabuleiro.
    Elimina condição de corrida (double-booking) delegando a reserva em chamada atômica única
    ao catalog-service via POST /games/{id}/reserve.
    """
    if user is not None and not user.is_admin:
        # O locatário é quem está logado; o admin pode informar outro (ex.: simulador de disputa)
        payload = payload.model_copy(update={"renter_email": user.email, "renter_name": payload.renter_name or user.name})
    incoming_clock = x_lamport_clock if x_lamport_clock is not None else payload.lamport_clock
    clock = tick_lamport(incoming_clock)
    rental_id = str(uuid.uuid4())
    renter_id = user.sub if (user is not None and not user.is_admin) else None
    logger.info(f"[LAMPORT={clock}] Solicitação de aluguel: Jogo {payload.game_id} por {_log_safe(payload.renter_name)} (Rental={rental_id})")

    # Chamada atômica de reserva com propagação de Lamport
    try:
        game_data = await catalog_client.reserve_game(
            game_id=payload.game_id,
            rental_id=rental_id,
            renter_name=payload.renter_name,
            renter_email=payload.renter_email,
            lamport_clock=clock,
            renter_id=renter_id,
        )
    except SelfRentalError as exc:
        if getattr(exc, "lamport_clock", None) is not None:
            clock = tick_lamport(exc.lamport_clock)
        logger.warning(f"[LAMPORT={clock}] Auto-aluguel bloqueado (403 Forbidden): {exc}")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
            headers={"X-Lamport-Clock": str(clock)}
        )
    except GameConflictError as exc:
        if getattr(exc, "lamport_clock", None) is not None:
            clock = tick_lamport(exc.lamport_clock)
        logger.warning(f"[LAMPORT={clock}] Reserva rejeitada com 409 Conflict: {exc}")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
            headers={"X-Lamport-Clock": str(clock)}
        )
    except GameNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
            headers={"X-Lamport-Clock": str(clock)}
        )
    except CatalogCommunicationError as exc:
        logger.error(f"[LAMPORT={clock}] Falha de comunicação inter-serviços na reserva: {exc}")
        safe_detail = (
            str(exc)
            if isinstance(exc.__cause__, CircuitBreakerOpenError)
            else "Serviço de catálogo temporariamente indisponível."
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=safe_detail,
            headers={"X-Lamport-Clock": str(clock)}
        )

    # Sincroniza o relógio de Lamport com o relógio retornado pelo catálogo
    resp_clock = game_data.get("lamport_clock")
    clock = tick_lamport(resp_clock)
    response.headers["X-Lamport-Clock"] = str(clock)

    daily_rate = float(game_data.get("price_per_day", 0.0))
    total_price = round(daily_rate * payload.rental_days, 2)
    created_at_iso = datetime.now(timezone.utc).isoformat()
    canonical_game_urn = game_data.get("urn") or f"urn:gamerent:game:sa-east-1:{payload.game_id}"

    rental_record = {
        "rental_id": rental_id,
        "urn": f"urn:gamerent:rental:{rental_id}",
        "game_id": payload.game_id,
        "game_urn": canonical_game_urn,
        "game_title": game_data.get("title", ""),
        "owner_id": game_data.get("owner_id") or "",
        "owner_name": game_data.get("owner_name") or "",
        "renter_name": payload.renter_name,
        "renter_email": payload.renter_email,
        "rental_days": payload.rental_days,
        "daily_rate": daily_rate,
        "total_price": total_price,
        "status": RentalStatus.CONFIRMED,
        "lamport_clock": clock,
        "created_at": created_at_iso,
        "returned_at": None,
    }

    try:
        resp_obj = _save_rental(rental_record)
    except Exception as exc:
        RENTALS_DB.pop(rental_id, None)
        logger.error(f"[LAMPORT={clock}] Falha ao persistir locação {rental_id}: {exc}. Executando rollback compensatório no catálogo.")
        try:
            await catalog_client.release_game(
                game_id=payload.game_id,
                rental_id=rental_id,
                lamport_clock=clock
            )
        except Exception as rollback_err:
            logger.critical(f"Falha catastrófica ao tentar compensar reserva do jogo {payload.game_id}: {rollback_err}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Erro interno ao registrar locação. A reserva do exemplar foi cancelada.",
            headers={"X-Lamport-Clock": str(clock)}
        )

    logger.info(f"[LAMPORT={clock}] Aluguel confirmado com sucesso! ID={rental_id}, URN={resp_obj.urn}, Total=R$ {total_price}")
    return resp_obj


def _resolve_actor(
    authorization: Optional[str] = Header(default=None),
    x_admin_token: Optional[str] = Header(default=None),
) -> tuple[Optional[auth.User], bool]:
    """Aceita X-Admin-Token mesmo sem JWT (Cognito); caso contrário exige usuário autenticado."""
    if auth.verify_admin_token(x_admin_token):
        return auth.optional_user(authorization=authorization), True
    user = auth.require_user(authorization=authorization)
    return user, bool(user and user.is_admin)


@app.get("/rentals", response_model=List[RentalResponse], tags=["Locações"])
def list_rentals(
    response: Response,
    renter_email: Optional[SafeStr] = Query(None, max_length=254, description="FB-02: Filtra locações pelo e-mail do locatário (Painel 'Meus Aluguéis')"),
    owner_id: Optional[SafeStr] = Query(None, min_length=1, max_length=128, description="FB-04: Filtra locações pelo ID do locador dono do jogo"),
    role: Literal["renter", "owner"] = Query("renter", description="FB-04: Papel na consulta ('renter' = minhas locações; 'owner' = locações recebidas nos meus jogos)"),
    game_id: Optional[int] = Query(None, gt=0, description="FB-02: Filtra histórico de locações pelo ID do jogo (Visão do Locador)"),
    status: Optional[RentalStatus] = Query(None, description="Filtra por status da locação (CONFIRMED, COMPLETED, CANCELLED)"),
    x_lamport_clock: Optional[int] = Header(default=None),
    actor: tuple[Optional[auth.User], bool] = Depends(_resolve_actor),
):
    """
    FB-02 / FB-04: Consulta reservas com isolamento por papel (locatário vs locador).
    """
    user, is_admin = actor
    clock = tick_lamport(x_lamport_clock)
    response.headers["X-Lamport-Clock"] = str(clock)

    if user is not None and not is_admin:
        if role == "owner":
            owner_id = user.sub
            renter_email = None
        else:
            renter_email = user.email
            owner_id = None
    elif user is None and not is_admin and role == "owner":
        renter_email = None
        if not owner_id:
            logger.info(f"[LAMPORT={clock}] Consulta role=owner sem owner_id em modo aberto -> []")
            return []

    logger.info(
        f"[LAMPORT={clock}] Consulta de locações: role={role}, owner_id={_log_safe(owner_id)}, "
        f"renter_email={_log_safe(renter_email)}, game_id={game_id}, status={status}"
    )

    records = _find_rentals(
        renter_email=renter_email,
        owner_id=owner_id,
        game_id=game_id,
        status_filter=status,
    )
    if role == "owner" and not is_admin:
        return [RentalResponse(**{**r, "renter_email": ""}) for r in records]
    return [RentalResponse(**r) for r in records]


def _ensure_rental_access(
    rental: dict,
    user: Optional[auth.User],
    *,
    is_admin: bool = False,
    mode: Literal["read", "return", "cancel", "review"] = "read",
    clock: Optional[int] = None,
) -> None:
    """Valida acesso à locação conforme o papel do chamador:
    - read / return: locatário, locador dono do jogo ou admin (terceiros recebem 404).
    - cancel: locatário ou admin (locador recebe 403; terceiros recebem 404).
    - review: exclusivamente o locatário (não-locatário recebe 403).
    """
    if user is None:
        return
    headers = {"X-Lamport-Clock": str(clock)} if clock is not None else None
    is_renter = bool(user.email) and (rental.get("renter_email") or "").lower() == user.email
    if mode == "review":
        if is_renter:
            return
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Apenas o locatário pode avaliar esta locação.",
            headers=headers,
        )
    if is_admin or user.is_admin:
        return
    if is_renter:
        return
    is_game_owner = bool(user.sub) and (rental.get("owner_id") or "") == user.sub
    if is_game_owner:
        if mode in ("read", "return"):
            return
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Apenas o locatário (ou um administrador) pode cancelar a locação.",
            headers=headers,
        )
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Locação não encontrada.",
        headers=headers,
    )


def _hydrate_saga_response(saga: dict, *, idempotent_replay: bool = False) -> SagaResponse:
    rentals = []
    for rid in saga.get("rental_ids") or []:
        rec = _get_rental_by_id(rid)
        if rec:
            rentals.append(RentalResponse(**rec))
    return SagaResponse(
        **{
            **saga,
            "rentals": rentals,
            "idempotent_replay": idempotent_replay,
        }
    )


def _saga_failure_response(saga: dict, clock: int, *, idempotent_replay: bool = False) -> JSONResponse:
    err_status = int(saga.get("failure_status") or status.HTTP_409_CONFLICT)
    content = {
        "detail": saga.get("failure_detail") or "Falha no checkout; reservas compensadas.",
        "saga_id": saga["saga_id"],
        "status": saga["status"],
        "failed_game_id": saga.get("failed_game_id"),
        "steps": saga.get("steps") or [],
        "lamport_clock": saga.get("lamport_clock", clock),
        "idempotent_replay": idempotent_replay,
    }
    return JSONResponse(
        status_code=err_status,
        content=content,
        headers={"X-Lamport-Clock": str(clock)},
    )


@app.post("/rentals/checkout", response_model=SagaResponse, status_code=status.HTTP_201_CREATED, tags=["Saga / Carrinho"])
async def checkout_cart_saga(
    payload: CheckoutRequest,
    response: Response,
    x_lamport_clock: Optional[int] = Header(default=None),
    actor: tuple[Optional[auth.User], bool] = Depends(_resolve_actor),
):
    """
    Saga Orquestrada de Carrinho Distribuído + Pagamento Simulado:
    1. Idempotência por idempotency_key + usuário.
    2. Ordenação determinística por game_id crescente (prevenção de deadlock/livelock).
    3. Propagação do Relógio Lógico de Lamport em cada passo.
    4. Reservas atômicas sequenciais no catalog-service.
    5. Pagamento simulado (com suporte a simulate_payment_failure para admin/lab).
    6. Compensação automática em ordem reversa (release_game) em qualquer falha.
    """
    user, is_admin = actor
    incoming_clock = x_lamport_clock if x_lamport_clock is not None else payload.lamport_clock
    clock = tick_lamport(incoming_clock)

    if payload.simulate_payment_failure and not is_admin and (PRODUCTION_AWS or auth.AUTH_PROVIDER == "cognito"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="simulate_payment_failure é restrito a administradores.",
            headers={"X-Lamport-Clock": str(clock)},
        )

    if user is not None and not is_admin:
        renter_email = user.email
        renter_name = payload.renter_name or user.name
        renter_id = user.sub
    else:
        renter_email = (payload.renter_email or (user.email if user else "locatario@gamerent.local")).lower()
        renter_name = payload.renter_name or (user.name if user else "Locatário")
        renter_id = None

    # 1. Trava atômica de idempotência + registro inicial STARTED antes de reservar
    saga_id = (
        str(uuid.uuid5(uuid.NAMESPACE_URL, f"gamerent:saga:{renter_email}:{payload.idempotency_key}"))
        if payload.idempotency_key
        else str(uuid.uuid4())
    )
    created_at = datetime.now(timezone.utc).isoformat()
    initial_saga = {
        "saga_id": saga_id,
        "status": "STARTED",
        "renter_email": renter_email,
        "renter_name": renter_name,
        "payment_method": payload.payment_method.value,
        "idempotency_key": payload.idempotency_key,
        "total_price": 0.0,
        "rental_ids": [],
        "failed_game_id": None,
        "failure_status": None,
        "failure_detail": None,
        "steps": [],
        "lamport_clock": clock,
        "created_at": created_at,
        "completed_at": None,
    }
    claimed, existing = _claim_saga(initial_saga)
    if not claimed:
        if existing is None:
            existing = _get_saga_by_id(saga_id) or initial_saga
        response.headers["X-Lamport-Clock"] = str(clock)
        if existing.get("status") == "COMPLETED":
            return _hydrate_saga_response(existing, idempotent_replay=True)
        if existing.get("status") == "STARTED":
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={
                    "detail": "Checkout com esta idempotency_key já está em andamento.",
                    "saga_id": existing["saga_id"],
                    "status": "STARTED",
                    "failed_game_id": None,
                    "steps": existing.get("steps") or [],
                    "lamport_clock": existing.get("lamport_clock", clock),
                    "idempotent_replay": True,
                },
                headers={"X-Lamport-Clock": str(clock)},
            )
        return _saga_failure_response(existing, clock, idempotent_replay=True)

    steps: List[dict] = []

    def _record_step(
        action: str,
        step_status: str,
        *,
        game_id: Optional[int] = None,
        rental_id: Optional[str] = None,
        detail: Optional[str] = None,
        clk: int,
    ) -> None:
        steps.append(
            {
                "step": len(steps) + 1,
                "game_id": game_id,
                "rental_id": rental_id,
                "action": action,
                "status": step_status,
                "detail": detail,
                "lamport_clock": clk,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )

    # 2. Ordenação determinística por game_id crescente (evita deadlock em concorrência cruzada [A,B] vs [B,A])
    sorted_items = sorted(payload.items, key=lambda it: it.game_id)
    reserved: List[dict] = []
    failed_game_id: Optional[int] = None
    failure_status: Optional[int] = None
    failure_detail: Optional[str] = None

    # 3. Fase de Reservas
    for item in sorted_items:
        rental_id = str(uuid.uuid4())
        clock = tick_lamport()
        try:
            game_data = await catalog_client.reserve_game(
                game_id=item.game_id,
                rental_id=rental_id,
                renter_name=renter_name,
                renter_email=renter_email,
                lamport_clock=clock,
                renter_id=renter_id,
            )
            clock = tick_lamport(game_data.get("lamport_clock"))
            reserved.append({"item": item, "rental_id": rental_id, "game_data": game_data, "clock": clock})
            _record_step(
                "RESERVE",
                "SUCCEEDED",
                game_id=item.game_id,
                rental_id=rental_id,
                detail=f"Jogo '{game_data.get('title', item.game_id)}' reservado.",
                clk=clock,
            )
        except SelfRentalError as exc:
            if getattr(exc, "lamport_clock", None) is not None:
                clock = tick_lamport(exc.lamport_clock)
            failed_game_id, failure_status, failure_detail = item.game_id, status.HTTP_403_FORBIDDEN, str(exc)
            _record_step("RESERVE", "FAILED", game_id=item.game_id, rental_id=rental_id, detail=str(exc), clk=clock)
            break
        except GameConflictError as exc:
            if getattr(exc, "lamport_clock", None) is not None:
                clock = tick_lamport(exc.lamport_clock)
            failed_game_id, failure_status, failure_detail = item.game_id, status.HTTP_409_CONFLICT, str(exc)
            _record_step("RESERVE", "FAILED", game_id=item.game_id, rental_id=rental_id, detail=str(exc), clk=clock)
            break
        except GameNotFoundError as exc:
            failed_game_id, failure_status, failure_detail = item.game_id, status.HTTP_404_NOT_FOUND, str(exc)
            _record_step("RESERVE", "FAILED", game_id=item.game_id, rental_id=rental_id, detail=str(exc), clk=clock)
            break
        except CatalogCommunicationError as exc:
            safe_detail = (
                str(exc)
                if isinstance(exc.__cause__, CircuitBreakerOpenError)
                else "Serviço de catálogo temporariamente indisponível."
            )
            failed_game_id, failure_status, failure_detail = item.game_id, status.HTTP_503_SERVICE_UNAVAILABLE, safe_detail
            _record_step("RESERVE", "FAILED", game_id=item.game_id, rental_id=rental_id, detail=safe_detail, clk=clock)
            break

    # 4. Fase de Pagamento Simulado
    total_price = round(
        sum(float(r["game_data"].get("price_per_day", 0.0)) * r["item"].rental_days for r in reserved),
        2,
    )
    if failure_status is None:
        clock = tick_lamport()
        if payload.simulate_payment_failure:
            failure_status = status.HTTP_402_PAYMENT_REQUIRED
            failure_detail = f"Pagamento simulado ({payload.payment_method.value}) recusado; reservas compensadas automaticamente."
            _record_step("PAYMENT", "FAILED", detail=failure_detail, clk=clock)
        else:
            _record_step(
                "PAYMENT",
                "SUCCEEDED",
                detail=f"Pagamento simulado aprovado via {payload.payment_method.value} (R$ {total_price:.2f}).",
                clk=clock,
            )

    async def _compensate_all() -> str:
        nonlocal clock
        comp_failed = False
        for entry in reversed(reserved):
            clock = tick_lamport()
            gid = entry["item"].game_id
            rid = entry["rental_id"]
            try:
                rel_data = await catalog_client.release_game(game_id=gid, rental_id=rid, lamport_clock=clock)
                clock = tick_lamport(rel_data.get("lamport_clock"))
                _record_step(
                    "COMPENSATE",
                    "COMPENSATED",
                    game_id=gid,
                    rental_id=rid,
                    detail=f"Reserva do jogo {gid} revertida para AVAILABLE.",
                    clk=clock,
                )
            except Exception as comp_exc:
                comp_failed = True
                logger.critical(f"[SAGA={saga_id}] Falha na compensação do jogo {gid} (Rental={rid}): {comp_exc}")
                _record_step(
                    "COMPENSATE",
                    "COMPENSATION_FAILED",
                    game_id=gid,
                    rental_id=rid,
                    detail=f"Falha ao compensar jogo {gid}: {comp_exc}",
                    clk=clock,
                )
        return "FAILED_COMPENSATION" if comp_failed else "COMPENSATED"

    # 5. Compensação em caso de falha na reserva ou pagamento
    if failure_status is not None:
        saga_status = await _compensate_all()
        saga_record = _save_saga(
            {
                "saga_id": saga_id,
                "status": saga_status,
                "renter_email": renter_email,
                "renter_name": renter_name,
                "payment_method": payload.payment_method.value,
                "idempotency_key": payload.idempotency_key,
                "total_price": 0.0,
                "rental_ids": [],
                "failed_game_id": failed_game_id,
                "failure_status": failure_status,
                "failure_detail": failure_detail,
                "steps": steps,
                "lamport_clock": clock,
                "created_at": created_at,
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        logger.warning(f"[SAGA={saga_id}] Rollback concluído (status={saga_status}, http={failure_status}, failed_game={failed_game_id})")
        return _saga_failure_response(saga_record, clock)

    # 6. Persistência das locações confirmadas (em caso de erro de DB, cancela as já salvas e compensa tudo)
    created_rentals: List[RentalResponse] = []
    persisted_records: List[dict] = []
    try:
        for entry in reserved:
            item = entry["item"]
            rid = entry["rental_id"]
            gdata = entry["game_data"]
            daily_rate = float(gdata.get("price_per_day", 0.0))
            item_total = round(daily_rate * item.rental_days, 2)
            rental_rec = {
                "rental_id": rid,
                "urn": f"urn:gamerent:rental:{rid}",
                "game_id": item.game_id,
                "game_urn": gdata.get("urn") or f"urn:gamerent:game:sa-east-1:{item.game_id}",
                "game_title": gdata.get("title", ""),
                "owner_id": gdata.get("owner_id") or "",
                "owner_name": gdata.get("owner_name") or "",
                "renter_name": renter_name,
                "renter_email": renter_email,
                "rental_days": item.rental_days,
                "daily_rate": daily_rate,
                "total_price": item_total,
                "status": RentalStatus.CONFIRMED,
                "lamport_clock": clock,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "returned_at": None,
                "cancelled_at": None,
                "saga_id": saga_id,
                "payment_method": payload.payment_method.value,
                "reviewed": False,
            }
            created_rentals.append(_save_rental(rental_rec))
            persisted_records.append(rental_rec)
    except Exception as exc:
        logger.error(f"[SAGA={saga_id}] Erro ao persistir locações da Saga: {exc}. Executando compensação.")
        cancel_failed = False
        for rec in reversed(persisted_records):
            clock = tick_lamport()
            try:
                _save_rental(
                    {
                        **rec,
                        "status": RentalStatus.CANCELLED,
                        "cancelled_at": datetime.now(timezone.utc).isoformat(),
                        "lamport_clock": clock,
                    }
                )
                _record_step(
                    "COMPENSATE_RENTAL",
                    "COMPENSATED",
                    game_id=rec["game_id"],
                    rental_id=rec["rental_id"],
                    detail=f"Locação {rec['rental_id']} marcada como CANCELLED.",
                    clk=clock,
                )
            except Exception as cancel_exc:
                cancel_failed = True
                logger.critical(f"[SAGA={saga_id}] Falha ao cancelar locação {rec['rental_id']} na compensação: {cancel_exc}")
                _record_step(
                    "COMPENSATE_RENTAL",
                    "COMPENSATION_FAILED",
                    game_id=rec["game_id"],
                    rental_id=rec["rental_id"],
                    detail=f"Falha ao cancelar locação {rec['rental_id']}: {cancel_exc}",
                    clk=clock,
                )
        saga_status = await _compensate_all()
        if cancel_failed:
            saga_status = "FAILED_COMPENSATION"
        saga_record = _save_saga(
            {
                "saga_id": saga_id,
                "status": saga_status,
                "renter_email": renter_email,
                "renter_name": renter_name,
                "payment_method": payload.payment_method.value,
                "idempotency_key": payload.idempotency_key,
                "total_price": 0.0,
                "rental_ids": [],
                "failed_game_id": None,
                "failure_status": status.HTTP_500_INTERNAL_SERVER_ERROR,
                "failure_detail": "Erro interno ao persistir locações da Saga; reservas compensadas.",
                "steps": steps,
                "lamport_clock": clock,
                "created_at": created_at,
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        return _saga_failure_response(saga_record, clock)

    clock = tick_lamport()
    saga_record = _save_saga(
        {
            "saga_id": saga_id,
            "status": "COMPLETED",
            "renter_email": renter_email,
            "renter_name": renter_name,
            "payment_method": payload.payment_method.value,
            "idempotency_key": payload.idempotency_key,
            "total_price": total_price,
            "rental_ids": [r.rental_id for r in created_rentals],
            "failed_game_id": None,
            "failure_status": None,
            "failure_detail": None,
            "steps": steps,
            "lamport_clock": clock,
            "created_at": created_at,
            "completed_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    await asyncio.to_thread(_delete_cart, user.sub if user is not None else renter_email.lower())
    response.headers["X-Lamport-Clock"] = str(clock)
    logger.info(f"[SAGA={saga_id}] [LAMPORT={clock}] Checkout concluído com {len(created_rentals)} locação(ões), total=R$ {total_price:.2f}")
    return SagaResponse(**{**saga_record, "rentals": created_rentals})


@app.get("/cart", response_model=CartResponse, tags=["Saga / Carrinho"])
def get_cart(
    user_id: Optional[SafeStr] = Query(default=None, max_length=128),
    current_user: Optional[auth.User] = Depends(auth.require_user),
):
    """Retorna o carrinho sincronizado da conta autenticada."""
    uid = _resolve_cart_user_id(current_user, user_id)
    return CartResponse(**_get_cart(uid))


@app.put("/cart", response_model=CartResponse, tags=["Saga / Carrinho"])
def put_cart(
    payload: CartUpdateRequest,
    user_id: Optional[SafeStr] = Query(default=None, max_length=128),
    current_user: Optional[auth.User] = Depends(auth.require_user),
):
    """Salva o carrinho da conta autenticada (lista vazia limpa o carrinho)."""
    uid = _resolve_cart_user_id(current_user, user_id)
    items = [item.model_dump() for item in payload.items]
    return CartResponse(**_save_cart(uid, items))


@app.get("/rentals/sagas/{saga_id}", response_model=SagaResponse, tags=["Saga / Carrinho"])
def get_saga(
    response: Response,
    saga_id: SafeStr = Path(..., min_length=1, max_length=128),
    x_lamport_clock: Optional[int] = Header(default=None),
    actor: tuple[Optional[auth.User], bool] = Depends(_resolve_actor),
):
    """Consulta o estado e a linha do tempo completa de uma Saga (dono da saga ou admin)."""
    user, is_admin = actor
    clock = tick_lamport(x_lamport_clock)
    response.headers["X-Lamport-Clock"] = str(clock)

    saga = _get_saga_by_id(saga_id)
    if saga is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Saga {saga_id} não encontrada.",
            headers={"X-Lamport-Clock": str(clock)},
        )
    if user is not None and not is_admin:
        if (saga.get("renter_email") or "").lower() != user.email:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Saga {saga_id} não encontrada.",
                headers={"X-Lamport-Clock": str(clock)},
            )
    return _hydrate_saga_response(saga)


@app.get("/rentals/{rental_id}", response_model=RentalResponse, tags=["Locações"])
def get_rental(
    rental_id: SafeStr = Path(..., min_length=1, max_length=128),
    actor: tuple[Optional[auth.User], bool] = Depends(_resolve_actor),
):
    """Consulta detalhes de uma locação específica (DynamoDB como fonte da verdade)."""
    user, is_admin = actor
    rental = _get_rental_by_id(rental_id)
    if rental is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Locação com ID {rental_id} não encontrada."
        )
    _ensure_rental_access(rental, user, is_admin=is_admin, mode="read")
    if user is not None and not is_admin:
        is_renter = bool(user.email) and (rental.get("renter_email") or "").lower() == user.email
        if not is_renter:
            return RentalResponse(**{**rental, "renter_email": ""})
    return RentalResponse(**rental)


@app.post("/rentals/{rental_id}/return", response_model=RentalResponse, tags=["Locações"])
async def return_rental(
    response: Response,
    rental_id: SafeStr = Path(..., min_length=1, max_length=128),
    x_lamport_clock: Optional[int] = Header(default=None),
    actor: tuple[Optional[auth.User], bool] = Depends(_resolve_actor),
):
    """
    FB-01 / FB-03: Finaliza a locação e comunica o catalog-service via /release para liberar o exemplar.
    Permitido para locatário, locador (owner_id) e admin (JWT ou X-Admin-Token).
    Idempotente: se já estiver COMPLETED, retorna o estado final sem duplicar chamadas de liberação.
    """
    user, is_admin = actor
    clock = tick_lamport(x_lamport_clock)

    rental = _get_rental_by_id(rental_id)
    if rental is None:
        response.headers["X-Lamport-Clock"] = str(clock)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Locação com ID {rental_id} não encontrada.")

    _ensure_rental_access(rental, user, is_admin=is_admin, mode="return", clock=clock)
    current_status = rental.get("status")
    if current_status == RentalStatus.COMPLETED or current_status == "COMPLETED":
        response.headers["X-Lamport-Clock"] = str(clock)
        logger.info(f"[LAMPORT={clock}] Locação {rental_id} já finalizada anteriormente (retorno idempotente).")
        return RentalResponse(**rental)
    if current_status == RentalStatus.CANCELLED or current_status == "CANCELLED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Não é possível devolver uma locação já cancelada.",
            headers={"X-Lamport-Clock": str(clock)},
        )

    # Libera jogo atomicamente no catálogo remoto
    try:
        release_data = await catalog_client.release_game(
            game_id=rental["game_id"],
            rental_id=rental_id,
            lamport_clock=clock
        )
        resp_clock = release_data.get("lamport_clock")
        clock = tick_lamport(resp_clock)
    except GameConflictError as exc:
        if getattr(exc, "lamport_clock", None) is not None:
            clock = tick_lamport(exc.lamport_clock)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
            headers={"X-Lamport-Clock": str(clock)}
        )
    except GameNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
            headers={"X-Lamport-Clock": str(clock)}
        )
    except Exception as exc:
        logger.error(f"Erro ao liberar jogo {rental['game_id']} no catálogo: {exc}")
        safe_detail = (
            str(exc)
            if isinstance(getattr(exc, "__cause__", None), CircuitBreakerOpenError)
            else "Serviço de catálogo temporariamente indisponível."
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=safe_detail,
            headers={"X-Lamport-Clock": str(clock)}
        )

    updated_rental = {
        **rental,
        "status": RentalStatus.COMPLETED,
        "returned_at": datetime.now(timezone.utc).isoformat(),
        "lamport_clock": clock,
    }
    response.headers["X-Lamport-Clock"] = str(clock)

    resp_obj = _save_rental(updated_rental)
    logger.info(f"[LAMPORT={clock}] Locação {rental_id} finalizada com sucesso. Jogo {rental['game_id']} liberado no catálogo.")
    if user is not None and not is_admin:
        is_renter = bool(user.email) and (updated_rental.get("renter_email") or "").lower() == user.email
        if not is_renter:
            return RentalResponse(**{**updated_rental, "renter_email": ""})
    return resp_obj


@app.post("/rentals/{rental_id}/cancel", response_model=RentalResponse, tags=["Locações"])
async def cancel_rental(
    response: Response,
    rental_id: SafeStr = Path(..., min_length=1, max_length=128),
    x_lamport_clock: Optional[int] = Header(default=None),
    actor: tuple[Optional[auth.User], bool] = Depends(_resolve_actor),
):
    """
    Cancela uma locação CONFIRMED, liberando o jogo no catalog-service.
    Permitido para locatário ou admin (JWT ou X-Admin-Token).
    Idempotente em CANCELLED (200); bloqueado em COMPLETED (409).
    """
    user, is_admin = actor
    clock = tick_lamport(x_lamport_clock)

    rental = _get_rental_by_id(rental_id)
    if rental is None:
        response.headers["X-Lamport-Clock"] = str(clock)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Locação com ID {rental_id} não encontrada.")

    _ensure_rental_access(rental, user, is_admin=is_admin, mode="cancel", clock=clock)
    current_status = rental.get("status")
    if current_status == RentalStatus.CANCELLED or current_status == "CANCELLED":
        response.headers["X-Lamport-Clock"] = str(clock)
        return RentalResponse(**rental)
    if current_status == RentalStatus.COMPLETED or current_status == "COMPLETED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Não é possível cancelar uma locação já devolvida (COMPLETED).",
            headers={"X-Lamport-Clock": str(clock)},
        )

    try:
        release_data = await catalog_client.release_game(
            game_id=rental["game_id"],
            rental_id=rental_id,
            lamport_clock=clock,
        )
        clock = tick_lamport(release_data.get("lamport_clock"))
    except GameConflictError as exc:
        if getattr(exc, "lamport_clock", None) is not None:
            clock = tick_lamport(exc.lamport_clock)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc), headers={"X-Lamport-Clock": str(clock)})
    except GameNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc), headers={"X-Lamport-Clock": str(clock)})
    except Exception as exc:
        logger.error(f"Erro ao liberar jogo {rental['game_id']} no cancelamento: {exc}")
        safe_detail = (
            str(exc)
            if isinstance(getattr(exc, "__cause__", None), CircuitBreakerOpenError)
            else "Serviço de catálogo temporariamente indisponível."
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=safe_detail,
            headers={"X-Lamport-Clock": str(clock)},
        )

    updated_rental = {
        **rental,
        "status": RentalStatus.CANCELLED,
        "cancelled_at": datetime.now(timezone.utc).isoformat(),
        "lamport_clock": clock,
    }
    response.headers["X-Lamport-Clock"] = str(clock)
    resp_obj = _save_rental(updated_rental)
    logger.info(f"[LAMPORT={clock}] Locação {rental_id} cancelada com sucesso. Jogo {rental['game_id']} liberado.")
    return resp_obj


@app.post("/rentals/{rental_id}/review", response_model=ReviewResponse, status_code=status.HTTP_201_CREATED, tags=["Avaliações"])
async def review_rental(
    payload: ReviewCreateRequest,
    response: Response,
    rental_id: SafeStr = Path(..., min_length=1, max_length=128),
    x_lamport_clock: Optional[int] = Header(default=None),
    user: Optional[auth.User] = Depends(auth.require_user),
):
    """
    Registra avaliação (1–5 estrelas) de uma locação COMPLETED (exclusivo do locatário, 1x por locação).
    Encaminha S2S ao catalog-service para persistir em gamerent_reviews e recalcular average_rating/reviews_count.
    """
    clock = tick_lamport(x_lamport_clock)
    rental = _get_rental_by_id(rental_id)
    if rental is None:
        response.headers["X-Lamport-Clock"] = str(clock)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Locação com ID {rental_id} não encontrada.")

    _ensure_rental_access(rental, user, mode="review", clock=clock)

    current_status = rental.get("status")
    if current_status != RentalStatus.COMPLETED and current_status != "COMPLETED":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Só é possível avaliar locações já finalizadas (COMPLETED).",
            headers={"X-Lamport-Clock": str(clock)},
        )
    if rental.get("reviewed"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Esta locação já foi avaliada.",
            headers={"X-Lamport-Clock": str(clock)},
        )

    reviewer_name = (user.name if user else None) or rental.get("renter_name") or "Locatário"
    try:
        review_data = await catalog_client.add_review(
            game_id=rental["game_id"],
            rental_id=rental_id,
            reviewer_name=reviewer_name,
            rating=payload.rating,
            comment=payload.comment,
            lamport_clock=clock,
        )
        clock = tick_lamport(review_data.get("lamport_clock"))
    except GameConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc), headers={"X-Lamport-Clock": str(clock)})
    except GameNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc), headers={"X-Lamport-Clock": str(clock)})
    except Exception as exc:
        logger.error(f"Erro ao registrar avaliação da locação {rental_id} no catálogo: {exc}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Serviço de catálogo temporariamente indisponível.",
            headers={"X-Lamport-Clock": str(clock)},
        )

    updated_rental = {
        **rental,
        "reviewed": True,
        "lamport_clock": clock,
    }
    _save_rental(updated_rental)
    response.headers["X-Lamport-Clock"] = str(clock)
    return ReviewResponse(**review_data)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8002)
