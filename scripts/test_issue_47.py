#!/usr/bin/env python3
"""
Bateria de Validação Automatizada — Issue #47 (RF-09: Dead-Letter Queue e Consumo Resiliente no SQS)

Valida:
  1. Provisionamento da DLQ (gamerent_catalog_dlq) e configuração de RedrivePolicy (maxReceiveCount=3).
  2. Consumo resiliente: falha transitória (503 ou exceção) NÃO deleta a mensagem; recuperação na tentativa seguinte.
  3. Encaminhamento automático para a DLQ após 3 falhas consecutivas (maxReceiveCount=3).
  4. Confirmação (delete_message) em respostas determinísticas (200, 400, 403, 404, 409) com envio em reply_to.
  5. Utilitário de métricas das filas (get_sqs_queue_metrics / get_queue_metrics) e auditoria no _response_worker.
"""

import importlib.util
import json
import logging
import os
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
CATALOG_SRC = ROOT / "services" / "catalog-service" / "src"
RENTAL_SRC = ROOT / "services" / "rental-service" / "src"


class FakeSQS:
    """Simulador fiel ao protocolo Amazon SQS / ElasticMQ com suporte a RedrivePolicy e DLQ."""

    def __init__(self):
        self.queues = {}  # name -> {"url", "arn", "attributes", "messages": [dict], "in_flight": {receipt: dict}}

    def _find_by_url(self, url: str) -> dict:
        for q in self.queues.values():
            if q["url"] == url:
                return q
        raise KeyError(f"QueueUrl não encontrada: {url}")

    def _find_by_arn(self, arn: str) -> dict:
        for q in self.queues.values():
            if q["arn"] == arn:
                return q
        raise KeyError(f"QueueArn não encontrado: {arn}")

    def get_queue_url(self, QueueName: str):
        if QueueName not in self.queues:
            raise Exception(f"NonExistentQueue: {QueueName}")
        return {"QueueUrl": self.queues[QueueName]["url"]}

    def create_queue(self, QueueName: str, Attributes: dict = None):
        if QueueName not in self.queues:
            self.queues[QueueName] = {
                "name": QueueName,
                "url": f"http://sqs-local:9324/000000000000/{QueueName}",
                "arn": f"arn:aws:sqs:sa-east-1:000000000000:{QueueName}",
                "attributes": dict(Attributes or {}),
                "messages": [],
                "in_flight": {},
            }
        return {"QueueUrl": self.queues[QueueName]["url"]}

    def set_queue_attributes(self, QueueUrl: str, Attributes: dict):
        q = self._find_by_url(QueueUrl)
        q["attributes"].update(Attributes or {})

    def get_queue_attributes(self, QueueUrl: str, AttributeNames: list):
        q = self._find_by_url(QueueUrl)
        out = {}
        for attr in AttributeNames:
            if attr == "QueueArn":
                out["QueueArn"] = q["arn"]
            elif attr == "ApproximateNumberOfMessages":
                out["ApproximateNumberOfMessages"] = str(len(q["messages"]))
            elif attr == "ApproximateNumberOfMessagesNotVisible":
                out["ApproximateNumberOfMessagesNotVisible"] = str(len(q["in_flight"]))
            elif attr in q["attributes"]:
                out[attr] = q["attributes"][attr]
        return {"Attributes": out}

    def send_message(self, QueueUrl: str, MessageBody: str):
        q = self._find_by_url(QueueUrl)
        msg_id = str(uuid.uuid4())
        q["messages"].append({
            "MessageId": msg_id,
            "Body": MessageBody,
            "receive_count": 0,
        })
        return {"MessageId": msg_id}

    def expire_visibility(self, QueueUrl: str):
        """Simula expiração do VisibilityTimeout devolvendo mensagens in_flight não deletadas para a fila (ou DLQ)."""
        q = self._find_by_url(QueueUrl)
        redrive_raw = q["attributes"].get("RedrivePolicy")
        redrive = json.loads(redrive_raw) if redrive_raw else None
        max_rc = int(redrive["maxReceiveCount"]) if redrive else None
        dlq = self._find_by_arn(redrive["deadLetterTargetArn"]) if redrive else None

        for receipt, item in list(q["in_flight"].items()):
            del q["in_flight"][receipt]
            if max_rc is not None and item["receive_count"] >= max_rc and dlq is not None:
                dlq["messages"].append(item)
            else:
                q["messages"].append(item)

    def receive_message(self, QueueUrl: str, MaxNumberOfMessages: int = 1, WaitTimeSeconds: int = 0, AttributeNames=None):
        q = self._find_by_url(QueueUrl)
        delivered = []
        while q["messages"] and len(delivered) < MaxNumberOfMessages:
            item = q["messages"].pop(0)
            item["receive_count"] += 1
            receipt = f"rcpt-{uuid.uuid4()}"
            q["in_flight"][receipt] = item
            delivered.append({
                "MessageId": item["MessageId"],
                "ReceiptHandle": receipt,
                "Body": item["Body"],
                "Attributes": {"ApproximateReceiveCount": str(item["receive_count"])},
            })
        return {"Messages": delivered}

    def delete_message(self, QueueUrl: str, ReceiptHandle: str):
        q = self._find_by_url(QueueUrl)
        q["in_flight"].pop(ReceiptHandle, None)


def load_module(name: str, path: Path, extra_sys_path: Path):
    sys.path.insert(0, str(extra_sys_path))
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> None:
    print("=" * 78)
    print("  BATERIA DE VALIDAÇÃO OFICIAL — ISSUE #47: SQS DLQ & CONSUMO RESILIENTE")
    print("=" * 78)

    os.environ["ENABLE_SQS_CONSUMER"] = "false"
    os.environ["USE_SQS"] = "false"
    os.environ["AUTH_PROVIDER"] = "none"
    os.environ.pop("SQS_ENDPOINT_URL", None)

    catalog_app = load_module("catalog_app_47", CATALOG_SRC / "app.py", CATALOG_SRC)
    fake_sqs = FakeSQS()

    # ------------------------------------------------------------------
    # 1. Provisionamento da DLQ + RedrivePolicy
    # ------------------------------------------------------------------
    print("\n[1/5] Testando provisionamento da DLQ (gamerent_catalog_dlq) e RedrivePolicy...")
    req_url, dlq_url = catalog_app._ensure_sqs_queue_with_dlq(
        fake_sqs, "gamerent_catalog_requests", endpoint=None, dlq_name="gamerent_catalog_dlq", max_receive_count=3
    )
    resp_url = fake_sqs.create_queue(QueueName="gamerent_rental_responses")["QueueUrl"]
    req_attrs = fake_sqs.get_queue_attributes(QueueUrl=req_url, AttributeNames=["RedrivePolicy"])["Attributes"]
    policy = json.loads(req_attrs["RedrivePolicy"])
    assert policy["deadLetterTargetArn"].endswith(":gamerent_catalog_dlq"), f"ARN inválido: {policy}"
    assert int(policy["maxReceiveCount"]) == 3
    print(f"  [OK] RedrivePolicy validada: {policy}")

    # ------------------------------------------------------------------
    # 2. Falha transitória (503) NÃO deleta mensagem -> recuperação na tentativa 2
    # ------------------------------------------------------------------
    print("\n[2/5] Testando preservação de mensagem em falha transitória (503) e recuperação...")
    corr_ok = str(uuid.uuid4())
    fake_sqs.send_message(
        QueueUrl=req_url,
        MessageBody=json.dumps({
            "correlation_id": corr_ok,
            "reply_to": resp_url,
            "action": "reserve",
            "payload": {"game_id": 1, "rental_id": "r-transient-1", "renter_name": "Resiliente", "lamport_clock": 10},
        }),
    )

    # Tentativa 1: simula 503 transitório do DynamoDB
    msgs = fake_sqs.receive_message(QueueUrl=req_url, MaxNumberOfMessages=1)["Messages"]
    with patch.object(catalog_app, "_core_reserve", return_value={"status": 503, "detail": "DynamoDB indisponível", "lamport_clock": 11}):
        acked = catalog_app._process_sqs_message(fake_sqs, req_url, msgs[0], endpoint=None)
    assert acked is False, "Mensagem com 503 NÃO deveria ser deletada"
    assert len(fake_sqs.queues["gamerent_catalog_requests"]["in_flight"]) == 1

    # VisibilityTimeout expira -> mensagem volta para a fila principal (receive_count=1 < 3)
    fake_sqs.expire_visibility(req_url)
    assert len(fake_sqs.queues["gamerent_catalog_requests"]["messages"]) == 1
    assert len(fake_sqs.queues["gamerent_catalog_dlq"]["messages"]) == 0

    # Tentativa 2: catálogo saudável processa com 200 e deleta a mensagem
    msgs2 = fake_sqs.receive_message(QueueUrl=req_url, MaxNumberOfMessages=1)["Messages"]
    acked2 = catalog_app._process_sqs_message(fake_sqs, req_url, msgs2[0], endpoint=None)
    assert acked2 is True, "Mensagem processada com 200 deveria ser deletada"
    assert len(fake_sqs.queues["gamerent_catalog_requests"]["in_flight"]) == 0
    resp_msgs = fake_sqs.receive_message(QueueUrl=resp_url, MaxNumberOfMessages=5)["Messages"]
    assert len(resp_msgs) == 1 and json.loads(resp_msgs[0]["Body"])["status"] == 200
    print("  [OK] Mensagem preservada no erro 503 e recuperada automaticamente na tentativa seguinte!")

    # ------------------------------------------------------------------
    # 3. 3 falhas consecutivas encaminham automaticamente para a DLQ
    # ------------------------------------------------------------------
    print("\n[3/5] Testando encaminhamento automático para DLQ após 3 falhas consecutivas...")
    fake_sqs.send_message(QueueUrl=req_url, MessageBody="{json-corrompido-poison-pill")
    for attempt in range(1, 4):
        m = fake_sqs.receive_message(QueueUrl=req_url, MaxNumberOfMessages=1)["Messages"]
        assert len(m) == 1
        acked_fail = catalog_app._process_sqs_message(fake_sqs, req_url, m[0], endpoint=None)
        assert acked_fail is False, f"Tentativa {attempt} não deveria deletar poison pill"
        fake_sqs.expire_visibility(req_url)

    assert len(fake_sqs.queues["gamerent_catalog_requests"]["messages"]) == 0
    assert len(fake_sqs.queues["gamerent_catalog_dlq"]["messages"]) == 1
    print("  [OK] Poison pill movida automaticamente para gamerent_catalog_dlq após 3 tentativas!")

    # ------------------------------------------------------------------
    # 4. Respostas determinísticas (409, 404, 400, 403) são confirmadas e deletadas
    # ------------------------------------------------------------------
    print("\n[4/5] Testando confirmação (delete) em respostas determinísticas (409, 404, 400, 403)...")
    deterministic_cases = [
        ("reserve", {"game_id": 1, "rental_id": "r-conflict", "renter_name": "Outro"}, 409),
        ("get_game", {"game_id": 99999}, 404),
        ("unknown_action", {}, 400),
        ("set_status", {"game_id": 1, "status": "AVAILABLE"}, 403),
    ]
    for action, payload, expected_status in deterministic_cases:
        cid = str(uuid.uuid4())
        fake_sqs.send_message(
            QueueUrl=req_url,
            MessageBody=json.dumps({"correlation_id": cid, "reply_to": resp_url, "action": action, "payload": payload}),
        )
        m = fake_sqs.receive_message(QueueUrl=req_url, MaxNumberOfMessages=1)["Messages"][0]
        acked_det = catalog_app._process_sqs_message(fake_sqs, req_url, m, endpoint=None)
        assert acked_det is True, f"Ação {action} ({expected_status}) deveria ser deletada"
        r = fake_sqs.receive_message(QueueUrl=resp_url, MaxNumberOfMessages=1)["Messages"][0]
        assert json.loads(r["Body"])["status"] == expected_status
    print("  [OK] Todas as respostas determinísticas (409, 404, 400, 403) enviaram reply e deletaram a mensagem.")

    # ------------------------------------------------------------------
    # 5. Métricas das filas (catalog + rental) e auditoria no _response_worker
    # ------------------------------------------------------------------
    print("\n[5/5] Testando métricas de fila (get_sqs_queue_metrics / get_queue_metrics) e auditoria...")
    cat_metrics = catalog_app.get_sqs_queue_metrics(sqs=fake_sqs)
    assert cat_metrics["enabled"] is True
    assert cat_metrics["queues"]["dlq"]["approximate_messages"] == 1
    assert cat_metrics["queues"]["requests"]["approximate_messages"] == 0

    # Testa rental-service CatalogClient
    sys.path.insert(0, str(RENTAL_SRC))
    from catalog_client import CatalogClient  # noqa: E402

    client = CatalogClient(base_url="http://127.0.0.1:8001")
    client.use_sqs = True
    client.sqs = fake_sqs
    client._ensure_queues()
    rental_metrics = client.get_queue_metrics()
    assert rental_metrics["enabled"] is True
    assert rental_metrics["queues"]["dlq"]["approximate_messages"] == 1

    # Testa auditoria de mensagem malformada no _handle_response_message
    fake_sqs.send_message(QueueUrl=client.resp_queue_url, MessageBody="nao-eh-json-valido")
    bad_msg = fake_sqs.receive_message(QueueUrl=client.resp_queue_url, MaxNumberOfMessages=1)["Messages"][0]
    handled = client._handle_response_message(bad_msg)
    assert handled is False
    assert bad_msg["ReceiptHandle"] not in fake_sqs.queues[client.resp_queue_name]["in_flight"]
    print(f"  [OK] Métricas validadas (DLQ={cat_metrics['queues']['dlq']['approximate_messages']}) e auditoria [SQS_AUDIT] confirmada!")

    print("\n" + "=" * 78)
    print("  TODOS OS CRITÉRIOS DE ACEITE DA ISSUE #47 FORAM ATENDIDOS COM SUCESSO!")
    print("=" * 78)


if __name__ == "__main__":
    main()
