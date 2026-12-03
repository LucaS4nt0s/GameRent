#!/usr/bin/env bash
# Guarda os segredos de produção do Jogaí no AWS SSM Parameter Store (RF-12).
#
# Por que SSM: parâmetros "Standard" são gratuitos, os do tipo SecureString são criptografados
# com a chave gerenciada aws/ssm do KMS (também sem custo) e a EC2 lê tudo pela IAM Role,
# sem nenhum segredo em texto puro no disco.
#
# Parâmetros criados (caminho /gamerent/prod/):
#   SERVICE_TOKEN          SecureString  segredo das rotas internas rental -> catalog
#   ADMIN_TOKEN            SecureString  header X-Admin-Token da liberação forçada
#   COGNITO_USER_POOL_ID   String        ID do User Pool (não é segredo)
#   COGNITO_CLIENT_ID      String        App client público (não é segredo)
#   VITE_COGNITO_DOMAIN    String        domínio do Cognito (opcional)
#
# Uso (da sua máquina, com AWS CLI de um usuário administrador):
#   ./infra/setup_ssm_secrets.sh                 # gera SERVICE_TOKEN/ADMIN_TOKEN novos se não existirem
#   COGNITO_USER_POOL_ID=sa-east-1_abc COGNITO_CLIENT_ID=123 ./infra/setup_ssm_secrets.sh
#   ROTATE=1 ./infra/setup_ssm_secrets.sh        # troca SERVICE_TOKEN e ADMIN_TOKEN por novos
#
# Os valores podem vir do ambiente (export SERVICE_TOKEN=...) ou de um arquivo .env:
#   ENV_FILE=.env ./infra/setup_ssm_secrets.sh
#
# Idempotente. Depois rode o deploy na EC2: sudo bash infra/deploy.sh

set -euo pipefail

REGION="${AWS_REGION:-sa-east-1}"
PREFIX="${SSM_PREFIX:-/gamerent/prod}"
ROTATE="${ROTATE:-0}"

if [[ -n "${ENV_FILE:-}" ]]; then
  if [[ ! -f "$ENV_FILE" ]]; then
    echo "ERRO: ENV_FILE=$ENV_FILE não existe" >&2
    exit 1
  fi
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

aws_ssm() {
  aws ssm "$@" --region "$REGION"
}

exists() {
  aws_ssm get-parameter --name "$PREFIX/$1" --query Parameter.Name --output text >/dev/null 2>&1
}

random_token() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  else
    python3 -c 'import secrets; print(secrets.token_hex(32))'
  fi
}

put() {
  local name="$1" type="$2" value="$3"
  aws_ssm put-parameter \
    --name "$PREFIX/$name" \
    --type "$type" \
    --value "$value" \
    --tier Standard \
    --overwrite \
    --description "Jogaí/GameRent produção: $name" >/dev/null
  echo "    $PREFIX/$name ($type)"
}

echo "==> Segredos em $PREFIX (região $REGION)"

for secret in SERVICE_TOKEN ADMIN_TOKEN; do
  value="${!secret:-}"
  if [[ "$ROTATE" == "1" ]]; then
    value="$(random_token)"
  elif [[ -z "$value" ]]; then
    if exists "$secret"; then
      echo "    $PREFIX/$secret já existe (mantido; use ROTATE=1 para trocar)"
      continue
    fi
    value="$(random_token)"
  fi
  put "$secret" SecureString "$value"
done

for plain in COGNITO_USER_POOL_ID COGNITO_CLIENT_ID VITE_COGNITO_DOMAIN; do
  value="${!plain:-}"
  if [[ -n "$value" ]]; then
    put "$plain" String "$value"
  elif exists "$plain"; then
    echo "    $PREFIX/$plain já existe (mantido)"
  else
    echo "    $PREFIX/$plain não definido (pule se ainda não criou o Cognito: infra/setup_cognito.sh)"
  fi
done

echo
echo "==> Conferência (nomes e tipos, sem mostrar valores)"
aws_ssm get-parameters-by-path --path "$PREFIX/" --recursive \
  --query 'Parameters[].[Name,Type,LastModifiedDate]' --output table

cat <<EOF

Pronto. Na EC2, o infra/deploy.sh carrega esses parâmetros com infra/load_ssm_env.sh.
Se o deploy ainda tiver SERVICE_TOKEN/ADMIN_TOKEN no /opt/gamerent/.env, apague as duas linhas de lá.
EOF
