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
    DiscoveryResponse,
    DNSResolutionInfo,
    DynamoDBStatusInfo,
    RentalCreateRequest,
    RentalResponse,
    RentalStatus,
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

# Base em memória para reservas
RENTALS_DB: Dict[str, dict] = {}


def _get_ddb_table():
    """Retorna a tabela do DynamoDB via repositório (database.py).

    A criação automática da tabela ``gamerent_rentals`` fica no repositório; aqui apenas
    devolvemos a referência (``None`` quando o banco não está configurado/indisponível).
    """
    return repository.table


def _save_rental(record: dict) -> RentalResponse:
    rental_id = record["rental_id"]
    RENTALS_DB[rental_id] = record
    if repository.connected:
        try:
            repository.put_rental(record)
        except Exception as exc:
            logger.error(f"Falha ao persistir locação {rental_id} no DynamoDB: {exc}")
            if os.getenv("USE_DYNAMODB", "").lower() in ("1", "true", "yes") or repository.enabled:
                raise
    elif os.getenv("USE_DYNAMODB", "").lower() in ("1", "true", "yes"):
        raise RuntimeError("DynamoDB obrigatório mas desconectado")
    return RentalResponse(**record)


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
    return {
        "status": "HEALTHY",
        "service": "rental-service",
        "node_urn": NODE_URN,
        "instance_id": INSTANCE_ID,
        "total_rentals": len(RENTALS_DB),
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


@app.get("/rentals", response_model=List[RentalResponse], tags=["Locações"])
def list_rentals(
    response: Response,
    renter_email: Optional[SafeStr] = Query(None, max_length=254, description="FB-02: Filtra locações pelo e-mail do locatário (Painel 'Meus Aluguéis')"),
    owner_id: Optional[SafeStr] = Query(None, min_length=1, max_length=128, description="FB-04: Filtra locações pelo ID do locador dono do jogo"),
    role: Literal["renter", "owner"] = Query("renter", description="FB-04: Papel na consulta ('renter' = minhas locações; 'owner' = locações recebidas nos meus jogos)"),
    game_id: Optional[int] = Query(None, gt=0, description="FB-02: Filtra histórico de locações pelo ID do jogo (Visão do Locador)"),
    status: Optional[RentalStatus] = Query(None, description="Filtra por status da locação (CONFIRMED, COMPLETED, CANCELLED)"),
    x_lamport_clock: Optional[int] = Header(default=None),
    x_admin_token: Optional[str] = Header(default=None),
    user: Optional[auth.User] = Depends(auth.require_user),
):
    """
    FB-02 / FB-04: Consulta reservas com isolamento por papel (locatário vs locador).
    """
    is_admin = bool((user and user.is_admin) or auth.verify_admin_token(x_admin_token))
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
    for_return: bool = False,
    clock: Optional[int] = None,
) -> None:
    """Valida acesso à locação:
    - GET: locatário, locador dono do jogo ou admin (terceiros recebem 404).
    - return: apenas locatário ou admin (locador recebe 403; terceiros recebem 404).
    """
    if user is None or user.is_admin:
        return
    headers = {"X-Lamport-Clock": str(clock)} if clock is not None else None
    is_renter = bool(user.email) and (rental.get("renter_email") or "").lower() == user.email
    if is_renter:
        return
    is_game_owner = bool(user.sub) and (rental.get("owner_id") or "") == user.sub
    if is_game_owner:
        if not for_return:
            return
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Apenas o locatário (ou um administrador) pode encerrar a locação.",
            headers=headers,
        )
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Locação não encontrada.",
        headers=headers,
    )


@app.get("/rentals/{rental_id}", response_model=RentalResponse, tags=["Locações"])
def get_rental(
    rental_id: SafeStr = Path(..., min_length=1, max_length=128),
    user: Optional[auth.User] = Depends(auth.require_user),
):
    """Consulta detalhes de uma locação específica."""
    if rental_id not in RENTALS_DB:
        if repository.connected:
            try:
                item = repository.get_rental(rental_id)
                if item:
                    RENTALS_DB[rental_id] = item
            except Exception as exc:
                logger.warning(f"Falha ao buscar locação {rental_id} no DynamoDB: {exc}")

    if rental_id not in RENTALS_DB:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Locação com ID {rental_id} não encontrada."
        )
    rental = RENTALS_DB[rental_id]
    _ensure_rental_access(rental, user, for_return=False)
    if user is not None and not user.is_admin:
        is_renter = bool(user.email) and (rental.get("renter_email") or "").lower() == user.email
        if not is_renter:
            return RentalResponse(**{**rental, "renter_email": ""})
    return RentalResponse(**rental)


@app.post("/rentals/{rental_id}/return", response_model=RentalResponse, tags=["Locações"])
async def return_rental(
    response: Response,
    rental_id: SafeStr = Path(..., min_length=1, max_length=128),
    x_lamport_clock: Optional[int] = Header(default=None),
    user: Optional[auth.User] = Depends(auth.require_user),
):
    """
    FB-01 / FB-03: Finaliza a locação e comunica o catalog-service via /release para liberar o exemplar.
    Idempotente: se já estiver COMPLETED, retorna o estado final sem duplicar chamadas de liberação.
    """
    clock = tick_lamport(x_lamport_clock)

    if rental_id not in RENTALS_DB:
        if repository.connected:
            try:
                item = repository.get_rental(rental_id)
                if item:
                    RENTALS_DB[rental_id] = item
            except Exception as exc:
                logger.warning(f"Falha ao recuperar locação {rental_id} no DynamoDB: {exc}")

    if rental_id not in RENTALS_DB:
        response.headers["X-Lamport-Clock"] = str(clock)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Locação com ID {rental_id} não encontrada.")

    rental = RENTALS_DB[rental_id]
    _ensure_rental_access(rental, user, for_return=True, clock=clock)
    current_status = rental.get("status")
    if current_status == RentalStatus.COMPLETED or current_status == "COMPLETED":
        response.headers["X-Lamport-Clock"] = str(clock)
        logger.info(f"[LAMPORT={clock}] Locação {rental_id} já finalizada anteriormente (retorno idempotente).")
        return RentalResponse(**rental)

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

    rental["status"] = RentalStatus.COMPLETED
    rental["returned_at"] = datetime.now(timezone.utc).isoformat()
    rental["lamport_clock"] = clock
    response.headers["X-Lamport-Clock"] = str(clock)

    resp_obj = _save_rental(rental)
    logger.info(f"[LAMPORT={clock}] Locação {rental_id} finalizada com sucesso. Jogo {rental['game_id']} liberado no catálogo.")
    return resp_obj


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8002)
