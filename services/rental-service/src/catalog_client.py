import asyncio
import json
import logging
import os
import threading
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlparse, urlunparse

import boto3
import httpx

import auth
import naming
import observability
from lamport_clock import get_lamport_time
from resilience import CircuitBreaker, CircuitBreakerOpenError, retry_async

logger = logging.getLogger("rental-service.catalog-client")

TRANSIENT_HTTP_STATUSES = {502, 503, 504}
DETERMINISTIC_HTTP_STATUSES = {400, 401, 403, 404, 409, 422}


class CatalogCommunicationError(Exception):
    """Erro quando a comunicação (SQS ou HTTP) com o catalog-service falha."""
    pass


class _TransientCatalogError(CatalogCommunicationError):
    """Erro transitório de rede/timeout/5xx elegível para failover, retry e Circuit Breaker."""
    pass


class GameNotFoundError(Exception):
    """Erro quando o jogo não existe no catálogo remoto."""
    pass


class GameConflictError(Exception):
    """Erro quando o jogo está indisponível ou já reservado (409 Conflict)."""
    def __init__(self, message: str, status_code: int = 409, lamport_clock: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code
        self.lamport_clock = lamport_clock


class SelfRentalError(Exception):
    """Erro quando o locador tenta alugar o próprio anúncio (403 Forbidden)."""
    def __init__(self, message: str, lamport_clock: Optional[int] = None):
        super().__init__(message)
        self.lamport_clock = lamport_clock


class CatalogClient:
    """
    Cliente de mensageria assíncrona (Amazon SQS) e RPC HTTP responsável
    pela comunicação inter-serviços (Rental-Service -> Catalog-Service).
    """

    def __init__(self, base_url: Optional[str] = None, timeout_seconds: float = 6.0):
        primary_url = (base_url or os.getenv("CATALOG_SERVICE_URL", f"http://catalog.{naming.INTERNAL_DOMAIN}:8001")).rstrip("/")
        self.base_url = primary_url
        self.target_urls: List[str] = self._build_target_urls(primary_url)
        self.timeout = timeout_seconds
        self.endpoint = os.getenv("SQS_ENDPOINT_URL") or None
        self.region = os.getenv("AWS_REGION", "sa-east-1")
        self.req_queue_name = os.getenv("CATALOG_REQUESTS_QUEUE_NAME", "gamerent_catalog_requests")
        self.resp_queue_name = os.getenv("RENTAL_RESPONSES_QUEUE_NAME", "gamerent_rental_responses")
        self.dlq_queue_name = os.getenv("CATALOG_DLQ_NAME", "gamerent_catalog_dlq")
        self.max_receive_count = int(os.getenv("SQS_MAX_RECEIVE_COUNT", "3"))
        self.use_sqs = bool(self.endpoint) or os.getenv("USE_SQS", "").lower() in ("1", "true", "yes")
        self.circuit_breaker = CircuitBreaker(name="catalog-service")

        self.sqs = None
        self.req_queue_url: Optional[str] = None
        self.resp_queue_url: Optional[str] = None
        self.dlq_queue_url: Optional[str] = None
        self._pending: Dict[str, asyncio.Future] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock = threading.Lock()
        self._worker_thread = None

        if self.use_sqs:
            # Chaves fictícias só para a fila local (ElasticMQ). Na AWS, sem endpoint, o boto3 usa a
            # IAM Role da instância; passar "local"/"local" ali dava InvalidClientTokenId no SQS.
            creds = {
                "aws_access_key_id": os.getenv("AWS_ACCESS_KEY_ID", "local"),
                "aws_secret_access_key": os.getenv("AWS_SECRET_ACCESS_KEY", "local"),
            } if self.endpoint else {}
            self.sqs = boto3.client("sqs", endpoint_url=self.endpoint, region_name=self.region, **creds)
            self._worker_thread = threading.Thread(target=self._response_worker, daemon=True)
            self._worker_thread.start()
            logger.info(f"CatalogClient configurado com Amazon SQS (filas: {self.req_queue_name} -> {self.resp_queue_name})")
        else:
            logger.info(f"CatalogClient configurado com HTTP RPC para {self.target_urls}")

    @staticmethod
    def _build_target_urls(primary_url: str) -> List[str]:
        urls: List[str] = [primary_url.rstrip("/")]
        raw_fallbacks = os.getenv("CATALOG_FALLBACK_URLS", "")
        for item in raw_fallbacks.split(","):
            candidate = item.strip().rstrip("/")
            if candidate and candidate not in urls:
                urls.append(candidate)
        return urls

    @staticmethod
    def _http_headers(clk: int, include_json: bool = False) -> Dict[str, str]:
        headers: Dict[str, str] = {"X-Lamport-Clock": str(clk)}
        req_id = observability.get_request_id()
        if req_id and req_id != "-":
            headers["X-Request-ID"] = req_id
        if include_json:
            headers["Content-Type"] = "application/json"
        if auth.SERVICE_TOKEN:
            headers["X-Service-Token"] = auth.SERVICE_TOKEN
        return headers

    async def _execute_with_resilience(
        self,
        operation_name: str,
        call_fn: Callable[[int], Awaitable[Any]],
    ) -> Any:
        """
        Orquestra Circuit Breaker (fail-fast) + Retry com Exponential Backoff & Full Jitter.
        Erros determinísticos de negócio (404, 409, 401, 403, 422) não disparam retry nem abrem o circuito.
        """
        try:
            self.circuit_breaker.allow_request()
        except CircuitBreakerOpenError as exc:
            raise CatalogCommunicationError(str(exc)) from exc

        try:
            result = await retry_async(
                call_fn,
                retryable_exceptions=(_TransientCatalogError,),
                operation_name=operation_name,
            )
            self.circuit_breaker.record_success()
            return result
        except _TransientCatalogError as exc:
            self.circuit_breaker.record_failure(str(exc))
            raise
        except (GameConflictError, GameNotFoundError, SelfRentalError):
            # 403(SELF_RENTAL)/404/409 são respostas de negócio: o catálogo está no ar e respondeu. Conta como sucesso
            # para o Circuit Breaker, senão um disjuntor em HALF_OPEN nunca voltaria a CLOSED com elas.
            self.circuit_breaker.record_success()
            raise
        except CatalogCommunicationError:
            # Outros erros determinísticos (401, 403, 422) não indicam falha de disponibilidade
            raise

    async def _http_request_with_failover(
        self,
        method: str,
        path: str,
        *,
        headers: Dict[str, str],
        json_body: Optional[dict] = None,
    ) -> httpx.Response:
        """
        Executa chamada HTTP tentando a URL primária e, em caso de falha transitória
        (rede/timeout/502/503/504), realiza failover automático pelas URLs em CATALOG_FALLBACK_URLS.
        """
        last_error: Optional[str] = None
        total = len(self.target_urls)

        for idx, base in enumerate(self.target_urls):
            url = f"{base}{path}"
            try:
                await naming.resolve_async(base)
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.request(method, url, json=json_body, headers=headers)

                if response.status_code in TRANSIENT_HTTP_STATUSES:
                    last_error = f"HTTP {response.status_code} em {url}"
                    if idx + 1 < total:
                        observability.metrics.record_failover()
                        logger.warning(
                            f"[FAILOVER] Réplica {url} respondeu {response.status_code}; "
                            f"acionando failover para {self.target_urls[idx + 1]}"
                        )
                        continue
                    raise _TransientCatalogError(f"Catalog-service indisponível ({last_error})")

                return response
            except httpx.RequestError as exc:
                last_error = f"{type(exc).__name__} em {url}: {exc}"
                if idx + 1 < total:
                    observability.metrics.record_failover()
                    logger.warning(
                        f"[FAILOVER] Falha de rede em {url} ({exc}); "
                        f"acionando failover para {self.target_urls[idx + 1]}"
                    )
                    continue
                raise _TransientCatalogError(f"Não foi possível contatar o catalog-service ({last_error})") from exc

        raise _TransientCatalogError(f"Todas as réplicas do catalog-service falharam ({last_error})")

    def _normalize_url(self, queue_url: str) -> str:
        if self.endpoint and "://" in queue_url:
            end_p = urlparse(self.endpoint)
            q_p = urlparse(queue_url)
            return urlunparse(q_p._replace(scheme=end_p.scheme, netloc=end_p.netloc))
        return queue_url

    def _get_queue_url(self, name: str, attributes: Optional[dict] = None) -> str:
        try:
            url = self.sqs.get_queue_url(QueueName=name)["QueueUrl"]
        except Exception:
            try:
                kwargs = {"QueueName": name}
                if attributes:
                    kwargs["Attributes"] = attributes
                url = self.sqs.create_queue(**kwargs)["QueueUrl"]
            except Exception:
                # Corrida entre processos: outra instância pode ter criado a fila neste instante
                url = self.sqs.get_queue_url(QueueName=name)["QueueUrl"]
        return self._normalize_url(url)

    def _ensure_queues(self):
        with self._lock:
            if not self.dlq_queue_url:
                self.dlq_queue_url = self._get_queue_url(self.dlq_queue_name)
            if not self.req_queue_url:
                dlq_arn = self.sqs.get_queue_attributes(
                    QueueUrl=self.dlq_queue_url,
                    AttributeNames=["QueueArn"],
                ).get("Attributes", {}).get("QueueArn")
                redrive_policy = (
                    json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": str(self.max_receive_count)})
                    if dlq_arn
                    else None
                )
                req_attrs = {"RedrivePolicy": redrive_policy} if redrive_policy else None
                self.req_queue_url = self._get_queue_url(self.req_queue_name, attributes=req_attrs)
                if redrive_policy:
                    try:
                        self.sqs.set_queue_attributes(
                            QueueUrl=self.req_queue_url,
                            Attributes={"RedrivePolicy": redrive_policy},
                        )
                    except Exception as exc:
                        logger.warning(f"[SQS_DLQ] Falha ao aplicar RedrivePolicy em {self.req_queue_name}: {exc}")
            if not self.resp_queue_url:
                self.resp_queue_url = self._get_queue_url(self.resp_queue_name)

    def get_queue_metrics(self) -> Dict[str, Any]:
        """Retorna métricas de profundidade das filas SQS (principal, respostas e DLQ)."""
        if not self.use_sqs or self.sqs is None:
            return {"enabled": False, "queues": {}}
        try:
            self._ensure_queues()
        except Exception as exc:
            return {"enabled": True, "error": str(exc), "queues": {}}

        queues: Dict[str, Any] = {}
        for label, qname, qurl in (
            ("requests", self.req_queue_name, self.req_queue_url),
            ("responses", self.resp_queue_name, self.resp_queue_url),
            ("dlq", self.dlq_queue_name, self.dlq_queue_url),
        ):
            try:
                attrs = self.sqs.get_queue_attributes(
                    QueueUrl=qurl,
                    AttributeNames=[
                        "ApproximateNumberOfMessages",
                        "ApproximateNumberOfMessagesNotVisible",
                    ],
                ).get("Attributes", {})
                queues[label] = {
                    "name": qname,
                    "approximate_messages": int(attrs.get("ApproximateNumberOfMessages", 0)),
                    "approximate_messages_not_visible": int(attrs.get("ApproximateNumberOfMessagesNotVisible", 0)),
                }
            except Exception as exc:
                queues[label] = {"name": qname, "error": str(exc)}
        return {"enabled": True, "queues": queues}

    def _handle_response_message(self, msg: dict) -> bool:
        """Processa uma mensagem da fila de respostas com log de auditoria para payloads malformados."""
        receipt = msg["ReceiptHandle"]
        msg_id = msg.get("MessageId", "unknown")
        raw_body = msg.get("Body", "")
        try:
            data = json.loads(raw_body)
            if not isinstance(data, dict):
                raise ValueError("Payload JSON de resposta não é um objeto dict")
        except Exception as err:
            safe_preview = str(raw_body)[:200].replace("\r", " ").replace("\n", " ")
            logger.error(
                f"[SQS_AUDIT] Mensagem malformada descartada da fila de respostas "
                f"(MessageId={msg_id}, erro={err}, preview='{safe_preview}')"
            )
            self.sqs.delete_message(QueueUrl=self.resp_queue_url, ReceiptHandle=receipt)
            return False

        corr_id = data.get("correlation_id")
        if not corr_id:
            logger.warning(
                f"[SQS_AUDIT] Mensagem sem correlation_id na fila de respostas "
                f"(MessageId={msg_id}); descartando após auditoria."
            )
            self.sqs.delete_message(QueueUrl=self.resp_queue_url, ReceiptHandle=receipt)
            return False

        with self._lock:
            fut = self._pending.get(corr_id)
        if fut is not None and self._loop:
            self._loop.call_soon_threadsafe(
                lambda f=fut, d=data: f.set_result(d) if not f.done() else None
            )
        else:
            logger.warning(
                f"[SQS_AUDIT] Resposta órfã ou expirada recebida (MessageId={msg_id}, correlation_id={corr_id})."
            )
        self.sqs.delete_message(QueueUrl=self.resp_queue_url, ReceiptHandle=receipt)
        return True

    def _response_worker(self):
        while True:
            if not self.resp_queue_url:
                try:
                    self._ensure_queues()
                except Exception:
                    threading.Event().wait(1)
                    continue
            try:
                resp = self.sqs.receive_message(
                    QueueUrl=self.resp_queue_url,
                    MaxNumberOfMessages=10,
                    WaitTimeSeconds=2,
                )
                for msg in resp.get("Messages", []):
                    try:
                        self._handle_response_message(msg)
                    except Exception as err:
                        logger.error(f"[SQS_AUDIT] Erro inesperado no _response_worker: {err}")
            except Exception:
                threading.Event().wait(1)

    async def _send_and_wait(self, action: str, payload: dict) -> Dict[str, Any]:
        self._loop = asyncio.get_running_loop()
        self._ensure_queues()
        corr_id = str(uuid.uuid4())
        future = self._loop.create_future()
        with self._lock:
            self._pending[corr_id] = future

        msg_body = {
            "correlation_id": corr_id,
            "request_id": observability.get_request_id(),
            "reply_to": self.resp_queue_url,
            "action": action,
            "payload": payload,
            # Autentica a mensagem no consumidor (catalog-service), espelhando require_service_or_admin.
            "service_token": auth.SERVICE_TOKEN,
        }

        try:
            self.sqs.send_message(
                QueueUrl=self.req_queue_url,
                MessageBody=json.dumps(msg_body),
            )
            resp = await asyncio.wait_for(future, timeout=self.timeout)
        except asyncio.TimeoutError:
            raise _TransientCatalogError("Timeout aguardando resposta do catalog-service via Amazon SQS")
        except Exception as exc:
            if isinstance(exc, (GameConflictError, GameNotFoundError, SelfRentalError, CatalogCommunicationError)):
                raise
            raise _TransientCatalogError(f"Falha de mensageria SQS com catalog-service: {exc}")
        finally:
            with self._lock:
                self._pending.pop(corr_id, None)

        status_code = resp.get("status", 500)
        if status_code in (200, 201):
            data = resp.get("data", {})
            if "lamport_clock" in resp and "lamport_clock" not in data:
                data["lamport_clock"] = resp["lamport_clock"]
            return data
        elif status_code == 409:
            raise GameConflictError(resp.get("detail", "Jogo indisponível ou já reservado."), lamport_clock=resp.get("lamport_clock"))
        elif status_code == 403:
            detail = resp.get("detail", "Operação negada pelo catalog-service.")
            if resp.get("error_code") == "SELF_RENTAL":
                raise SelfRentalError(detail, lamport_clock=resp.get("lamport_clock"))
            raise CatalogCommunicationError(detail)
        elif status_code == 404:
            raise GameNotFoundError(resp.get("detail", "Jogo com ID informado não encontrado no catálogo."))
        elif status_code in TRANSIENT_HTTP_STATUSES:
            raise _TransientCatalogError(resp.get("detail", f"Erro transitório no catalog-service: status {status_code}"))
        else:
            raise CatalogCommunicationError(resp.get("detail", f"Erro no catalog-service: status {status_code}"))

    async def reserve_game(
        self,
        game_id: int,
        rental_id: str,
        renter_name: str,
        renter_email: Optional[str] = None,
        lamport_clock: Optional[int] = None,
        renter_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Reserva atômica de exemplar via SQS ou HTTP com propagação de Lamport, Retry, Failover e Circuit Breaker."""
        clk = lamport_clock if lamport_clock is not None else get_lamport_time()
        payload = {
            "rental_id": rental_id,
            "renter_name": renter_name,
            "renter_email": renter_email,
            "renter_id": renter_id,
            "lamport_clock": clk,
        }
        if self.use_sqs:
            logger.info(f"Disparando reserva atômica via SQS: Jogo={game_id}, Rental={rental_id}, Clock={clk}")
            return await self._execute_with_resilience(
                f"sqs:reserve:{game_id}",
                lambda _attempt: self._send_and_wait("reserve", {"game_id": game_id, **payload}),
            )

        path = f"/games/{game_id}/reserve"
        headers = self._http_headers(clk, include_json=True)

        async def _call(_attempt: int) -> Dict[str, Any]:
            logger.info(f"Disparando reserva atômica S2S: POST {path} (Rental={rental_id}, Clock={clk})")
            response = await self._http_request_with_failover("POST", path, headers=headers, json_body=payload)
            if response.status_code == 200:
                data = response.json()
                resp_clock = response.headers.get("X-Lamport-Clock")
                if resp_clock and "lamport_clock" not in data:
                    data["lamport_clock"] = int(resp_clock)
                logger.info(f"Reserva do jogo {game_id} confirmada pelo catálogo remoto.")
                return data
            elif response.status_code == 409:
                err_detail = response.json().get("detail", "Jogo indisponível ou já reservado.")
                resp_clock = response.headers.get("X-Lamport-Clock")
                clk_resp = int(resp_clock) if resp_clock and resp_clock.isdigit() else None
                logger.warning(f"Conflito 409 reportado pelo catálogo para jogo {game_id}: {err_detail}")
                raise GameConflictError(err_detail, lamport_clock=clk_resp)
            elif response.status_code == 403:
                body = response.json()
                err_detail = body.get("detail", "Operação negada pelo catalog-service.")
                resp_clock = response.headers.get("X-Lamport-Clock")
                clk_resp = int(resp_clock) if resp_clock and resp_clock.isdigit() else None
                if body.get("error_code") == "SELF_RENTAL" or response.headers.get("X-Error-Code") == "SELF_RENTAL":
                    raise SelfRentalError(err_detail, lamport_clock=clk_resp)
                raise CatalogCommunicationError("Erro inesperado no catálogo: status 403")
            elif response.status_code == 404:
                err_detail = response.json().get("detail", f"Jogo com ID {game_id} não encontrado.")
                logger.warning(f"Jogo {game_id} não encontrado no catálogo: 404 Not Found")
                raise GameNotFoundError(err_detail)
            else:
                logger.error(f"Catalog-service retornou status inesperado {response.status_code}: {response.text}")
                raise CatalogCommunicationError(f"Erro inesperado no catálogo: status {response.status_code}")

        return await self._execute_with_resilience(f"http:reserve:{game_id}", _call)

    async def release_game(
        self,
        game_id: int,
        rental_id: Optional[str] = None,
        lamport_clock: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Liberação atômica de exemplar via SQS ou HTTP com propagação de Lamport, Retry, Failover e Circuit Breaker."""
        clk = lamport_clock if lamport_clock is not None else get_lamport_time()
        if self.use_sqs:
            logger.info(f"Disparando liberação atômica via SQS: Jogo={game_id}, Rental={rental_id}, Clock={clk}")
            return await self._execute_with_resilience(
                f"sqs:release:{game_id}",
                lambda _attempt: self._send_and_wait("release", {
                    "game_id": game_id,
                    "rental_id": rental_id,
                    "lamport_clock": clk,
                }),
            )

        path = f"/games/{game_id}/release"
        headers = self._http_headers(clk, include_json=True)
        payload = {"rental_id": rental_id, "lamport_clock": clk} if rental_id else {"lamport_clock": clk}

        async def _call(_attempt: int) -> Dict[str, Any]:
            logger.info(f"Disparando liberação atômica S2S: POST {path} (Game={game_id}, Clock={clk})")
            response = await self._http_request_with_failover("POST", path, headers=headers, json_body=payload)
            if response.status_code == 200:
                data = response.json()
                resp_clock = response.headers.get("X-Lamport-Clock")
                if resp_clock and "lamport_clock" not in data:
                    data["lamport_clock"] = int(resp_clock)
                logger.info(f"Liberação do jogo {game_id} confirmada pelo catálogo remoto.")
                return data
            elif response.status_code == 409:
                err_detail = response.json().get("detail", "Operação negada na liberação do jogo.")
                resp_clock = response.headers.get("X-Lamport-Clock")
                clk_resp = int(resp_clock) if resp_clock and resp_clock.isdigit() else None
                logger.warning(f"Conflito 409 reportado pelo catálogo na liberação do jogo {game_id}: {err_detail}")
                raise GameConflictError(err_detail, lamport_clock=clk_resp)
            elif response.status_code == 404:
                raise GameNotFoundError(f"Jogo {game_id} não encontrado no catálogo para liberação.")
            else:
                raise CatalogCommunicationError(f"Erro ao liberar jogo no catálogo: {response.status_code}")

        return await self._execute_with_resilience(f"http:release:{game_id}", _call)

    async def get_game(self, game_id: int, lamport_clock: Optional[int] = None) -> Dict[str, Any]:
        """Consulta dados de jogo via SQS ou HTTP com propagação de Lamport, Retry, Failover e Circuit Breaker."""
        clk = lamport_clock if lamport_clock is not None else get_lamport_time()
        if self.use_sqs:
            return await self._execute_with_resilience(
                f"sqs:get_game:{game_id}",
                lambda _attempt: self._send_and_wait("get_game", {
                    "game_id": game_id,
                    "lamport_clock": clk,
                }),
            )

        path = f"/games/{game_id}"
        headers = self._http_headers(clk, include_json=False)

        async def _call(_attempt: int) -> Dict[str, Any]:
            response = await self._http_request_with_failover("GET", path, headers=headers)
            if response.status_code == 200:
                data = response.json()
                resp_clock = response.headers.get("X-Lamport-Clock")
                if resp_clock and "lamport_clock" not in data:
                    data["lamport_clock"] = int(resp_clock)
                return data
            elif response.status_code == 404:
                raise GameNotFoundError(f"Jogo {game_id} não encontrado no catálogo.")
            else:
                raise CatalogCommunicationError(f"Erro ao consultar catálogo: {response.status_code}")

        return await self._execute_with_resilience(f"http:get_game:{game_id}", _call)

    async def add_review(
        self,
        game_id: int,
        rental_id: str,
        reviewer_name: str,
        rating: int,
        comment: Optional[str] = None,
        lamport_clock: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Persiste avaliação no catalog-service via SQS ou HTTP S2S."""
        clk = lamport_clock if lamport_clock is not None else get_lamport_time()
        payload = {
            "rental_id": rental_id,
            "reviewer_name": reviewer_name,
            "rating": int(rating),
            "comment": comment,
            "lamport_clock": clk,
        }
        if self.use_sqs:
            return await self._execute_with_resilience(
                f"sqs:add_review:{game_id}",
                lambda _attempt: self._send_and_wait("add_review", {"game_id": game_id, **payload}),
            )

        path = f"/games/{game_id}/reviews"
        headers = self._http_headers(clk, include_json=True)

        async def _call(_attempt: int) -> Dict[str, Any]:
            response = await self._http_request_with_failover("POST", path, headers=headers, json_body=payload)
            if response.status_code in (200, 201):
                data = response.json()
                resp_clock = response.headers.get("X-Lamport-Clock")
                if resp_clock and "lamport_clock" not in data:
                    data["lamport_clock"] = int(resp_clock)
                return data
            elif response.status_code == 409:
                err_detail = response.json().get("detail", "Esta locação já foi avaliada.")
                raise GameConflictError(err_detail)
            elif response.status_code == 404:
                err_detail = response.json().get("detail", f"Jogo {game_id} não encontrado no catálogo.")
                raise GameNotFoundError(err_detail)
            else:
                raise CatalogCommunicationError(f"Erro ao registrar avaliação no catálogo: {response.status_code}")

        return await self._execute_with_resilience(f"http:add_review:{game_id}", _call)

    async def set_game_status(self, game_id: int, new_status: str, lamport_clock: Optional[int] = None) -> bool:
        """
        [DEPRECADO / LEGADO — Issue #9]: Atualização de status via PATCH /games/{id}/status.
        Substituído pelo fluxo atômico S2S direto via reserve_game() e release_game() para eliminar
        condições de corrida (double-booking). Mantido apenas para compatibilidade retroativa.
        """
        clk = lamport_clock if lamport_clock is not None else get_lamport_time()
        if self.use_sqs:
            res = await self._send_and_wait("set_status", {
                "game_id": game_id,
                "status": new_status,
                "lamport_clock": clk,
            })
            return res is not None

        url = f"{self.base_url}/games/{game_id}/status"
        await naming.resolve_async(self.base_url)
        headers = self._http_headers(clk, include_json=True)
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.patch(url, json={"status": new_status}, headers=headers)
            if response.status_code == 200:
                logger.info(f"Status do jogo {game_id} atualizado com sucesso no catálogo remoto.")
                return True
            else:
                logger.warning(f"Falha ao atualizar status no catálogo. Código: {response.status_code}")
                return False
        except httpx.RequestError as exc:
            logger.error(f"Falha de rede na atualização de status em {url}: {exc}")
            raise CatalogCommunicationError(f"Erro de comunicação ao atualizar catálogo: {exc}")
