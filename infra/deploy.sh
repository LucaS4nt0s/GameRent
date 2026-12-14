#!/bin/bash
# Atualiza o Jogaí/GameRent na EC2 com a última versão da branch main.
#
#   cd /opt/gamerent && sudo bash infra/deploy.sh            # usa a main
#   cd /opt/gamerent && sudo bash infra/deploy.sh dev        # outra branch, para testar
#
# Pré-requisitos: /opt/gamerent/.env preenchido (modelo em .env.example) e a IAM Role na instância.
# Segredos (SERVICE_TOKEN, ADMIN_TOKEN, Cognito) vêm do SSM Parameter Store /gamerent/prod/*
# (infra/setup_ssm_secrets.sh) e têm prioridade sobre o .env.
set -euo pipefail

BRANCH="${1:-main}"
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.aws.yml)

cd "$APP_DIR"

if [ ! -f .env ]; then
  echo "ERRO: falta $APP_DIR/.env. Copie .env.example para .env e preencha." >&2
  exit 1
fi

echo "==> Baixando a branch $BRANCH"
git fetch --prune origin
git checkout "$BRANCH"
git reset --hard "origin/$BRANCH"

echo "==> Carregando configuração (.env) e segredos (SSM)"
set -a
. ./.env
set +a
export AWS_REGION="${AWS_REGION:-sa-east-1}"
# shellcheck disable=SC1091
. infra/load_ssm_env.sh

# Backends só na própria EC2: tráfego externo passa por CloudFront -> Nginx (RF-12)
export BACKEND_BIND_IP=127.0.0.1

if [ -z "${CORS_ORIGINS:-}" ] || [ "$CORS_ORIGINS" = "*" ]; then
  echo "ERRO: defina CORS_ORIGINS com o endereço do site (ex.: https://dxxxx.cloudfront.net); '*' não é aceito em produção." >&2
  exit 1
fi

if command -v aws >/dev/null 2>&1; then
  echo "==> Garantindo tabelas DynamoDB (gamerent_sagas e gamerent_carts)"
  for spec in "${SAGAS_TABLE_NAME:-gamerent_sagas}:saga_id" "${CARTS_TABLE_NAME:-gamerent_carts}:user_id"; do
    tbl="${spec%%:*}"
    pk="${spec##*:}"
    if ! aws dynamodb describe-table --region "$AWS_REGION" --table-name "$tbl" >/dev/null 2>&1; then
      aws dynamodb create-table --region "$AWS_REGION" --table-name "$tbl" \
        --attribute-definitions "AttributeName=$pk,AttributeType=S" \
        --key-schema "AttributeName=$pk,KeyType=HASH" \
        --billing-mode PAY_PER_REQUEST >/dev/null
      aws dynamodb wait table-exists --region "$AWS_REGION" --table-name "$tbl"
    fi
  done
fi

echo "==> Construindo e subindo os containers"
"${COMPOSE[@]}" up -d --build --remove-orphans

echo "==> Esperando os serviços ficarem saudáveis (até 3 min)"
for _ in $(seq 1 36); do
  unhealthy=$("${COMPOSE[@]}" ps --format '{{.Name}} {{.Health}}' | awk '$2 != "" && $2 != "healthy"')
  if [ -z "$unhealthy" ]; then
    "${COMPOSE[@]}" ps
    echo "==> Portas dos backends (devem aparecer só em 127.0.0.1)"
    if command -v ss >/dev/null 2>&1; then
      exposed=$(ss -ltnH '( sport = :8001 or sport = :8002 or sport = :8003 )' | awk '{print $4}' | grep -v '^127\.0\.0\.1:' || true)
      if [ -n "$exposed" ]; then
        echo "ERRO: backend exposto fora do localhost: $exposed" >&2
        exit 1
      fi
      ss -ltnH '( sport = :8001 or sport = :8002 or sport = :8003 )' | awk '{print "    " $4}'
    fi
    echo "==> Deploy concluído: $(git rev-parse --short HEAD) da branch $BRANCH"
    docker image prune -f >/dev/null
    exit 0
  fi
  sleep 5
done

echo "ERRO: serviços sem ficar saudáveis:" >&2
echo "$unhealthy" >&2
"${COMPOSE[@]}" logs --tail=40 >&2
exit 1
