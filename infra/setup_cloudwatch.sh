#!/usr/bin/env bash
# Monitoramento do Jogaí na AWS com Amazon CloudWatch (RF-12), dentro do Free Tier.
#
# Alarmes criados (o Free Tier inclui 10 alarmes e as métricas básicas da EC2, a cada 5 min):
#   gamerent-ec2-cpu-alta           CPUUtilization > 80% por 2 períodos de 5 min
#   gamerent-ec2-status-check       StatusCheckFailed >= 1 (instância ou hardware com problema)
#   gamerent-ec2-auto-recover       StatusCheckFailed_System >= 1 por 2 min -> a AWS recupera a
#                                   instância sozinha em outro hardware (mesmo ID, IP e volume)
#   gamerent-sqs-dlq-mensagens      mensagens na DLQ gamerent_catalog_dlq (consumo com falha, RF-09)
#
# Notificação por e-mail (opcional): tópico SNS "gamerent-alertas" (1.000 e-mails/mês grátis).
#
# Uso (da sua máquina, com AWS CLI de administrador):
#   ./infra/setup_cloudwatch.sh <EC2_INSTANCE_ID> [email@exemplo.com]
#
# Ao passar o e-mail, a AWS manda um link de confirmação: clique nele para receber os alertas.
# Idempotente (put-metric-alarm substitui o alarme com o mesmo nome).

set -euo pipefail

INSTANCE_ID="${1:-}"
EMAIL="${2:-}"
REGION="${AWS_REGION:-sa-east-1}"
DLQ_NAME="${DLQ_NAME:-gamerent_catalog_dlq}"
TOPIC_NAME="gamerent-alertas"

if [[ -z "$INSTANCE_ID" ]]; then
  echo "Uso: $0 <EC2_INSTANCE_ID> [email-para-alertas]" >&2
  exit 1
fi

cw() {
  aws cloudwatch "$@" --region "$REGION"
}

ACTIONS=()
if [[ -n "$EMAIL" ]]; then
  echo "==> Tópico SNS $TOPIC_NAME"
  TOPIC_ARN=$(aws sns create-topic --region "$REGION" --name "$TOPIC_NAME" --query TopicArn --output text)
  already=$(aws sns list-subscriptions-by-topic --region "$REGION" --topic-arn "$TOPIC_ARN" \
    --query "Subscriptions[?Endpoint=='$EMAIL'] | length(@)" --output text)
  if [[ "$already" == "0" ]]; then
    aws sns subscribe --region "$REGION" --topic-arn "$TOPIC_ARN" --protocol email --notification-endpoint "$EMAIL" >/dev/null
    echo "    Confirme a inscrição no e-mail enviado para $EMAIL"
  fi
  ACTIONS=(--alarm-actions "$TOPIC_ARN" --ok-actions "$TOPIC_ARN")
fi

echo "==> Alarme de CPU alta"
cw put-metric-alarm \
  --alarm-name gamerent-ec2-cpu-alta \
  --alarm-description "Jogaí: CPU da EC2 acima de 80% por 10 minutos" \
  --namespace AWS/EC2 --metric-name CPUUtilization \
  --dimensions "Name=InstanceId,Value=$INSTANCE_ID" \
  --statistic Average --period 300 --evaluation-periods 2 \
  --threshold 80 --comparison-operator GreaterThanThreshold \
  --treat-missing-data missing \
  ${ACTIONS[@]+"${ACTIONS[@]}"}

echo "==> Alarme de status check"
cw put-metric-alarm \
  --alarm-name gamerent-ec2-status-check \
  --alarm-description "Jogaí: falha no status check da EC2 (instância ou hardware)" \
  --namespace AWS/EC2 --metric-name StatusCheckFailed \
  --dimensions "Name=InstanceId,Value=$INSTANCE_ID" \
  --statistic Maximum --period 300 --evaluation-periods 1 \
  --threshold 1 --comparison-operator GreaterThanOrEqualToThreshold \
  --treat-missing-data breaching \
  ${ACTIONS[@]+"${ACTIONS[@]}"}

echo "==> Recuperação automática da EC2 (falha de hardware da AWS)"
RECOVER=(--alarm-actions "arn:aws:automate:$REGION:ec2:recover")
if [[ -n "$EMAIL" ]]; then
  RECOVER=(--alarm-actions "arn:aws:automate:$REGION:ec2:recover" "$TOPIC_ARN")
fi
cw put-metric-alarm \
  --alarm-name gamerent-ec2-auto-recover \
  --alarm-description "Jogaí: recupera a EC2 automaticamente quando o status check de sistema falha" \
  --namespace AWS/EC2 --metric-name StatusCheckFailed_System \
  --dimensions "Name=InstanceId,Value=$INSTANCE_ID" \
  --statistic Maximum --period 60 --evaluation-periods 2 \
  --threshold 1 --comparison-operator GreaterThanOrEqualToThreshold \
  "${RECOVER[@]}"

echo "==> Alarme da DLQ $DLQ_NAME"
cw put-metric-alarm \
  --alarm-name gamerent-sqs-dlq-mensagens \
  --alarm-description "Jogaí: mensagens paradas na DLQ do catálogo (consumo falhou depois das tentativas)" \
  --namespace AWS/SQS --metric-name ApproximateNumberOfMessagesVisible \
  --dimensions "Name=QueueName,Value=$DLQ_NAME" \
  --statistic Maximum --period 300 --evaluation-periods 1 \
  --threshold 1 --comparison-operator GreaterThanOrEqualToThreshold \
  --treat-missing-data notBreaching \
  ${ACTIONS[@]+"${ACTIONS[@]}"}

echo
cw describe-alarms --alarm-name-prefix gamerent- \
  --query 'MetricAlarms[].[AlarmName,StateValue,MetricName,Threshold]' --output table

cat <<'EOF'

Para testar um alarme sem esperar (demonstração):
  aws cloudwatch set-alarm-state --region sa-east-1 --alarm-name gamerent-ec2-cpu-alta \
    --state-value ALARM --state-reason "Teste da apresentação"
O CloudWatch volta ao estado real na próxima avaliação.
EOF
