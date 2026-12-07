#!/usr/bin/env bash
# Provisiona o login do Jogaí no Amazon Cognito (RF-13), a custo zero.
#
# Cria (ou reaproveita, se já existir com o mesmo nome) na região sa-east-1:
#   - User Pool "jogai-gamerent" no plano Lite (10.000 usuários ativos/mês grátis):
#       login por e-mail, atributos obrigatórios email e name,
#       senha com 8+ caracteres, maiúscula, minúscula e número,
#       confirmação de e-mail por código com o remetente padrão do Cognito (sem SES/SNS, sem SMS)
#   - App client público "jogai-web" sem client secret, com USER_PASSWORD_AUTH, REFRESH_TOKEN_AUTH
#     e USER_SRP_AUTH (id_token de 60 min, refresh_token de 30 dias, revogação de token ligada)
#   - Grupo "admin" (quem estiver nele vê a área do administrador)
#
# Uso (da sua máquina, com AWS CLI de administrador):
#   ./infra/setup_cognito.sh
#   ADMIN_EMAIL=voce@exemplo.com ./infra/setup_cognito.sh     # já coloca essa conta no grupo admin
#
# No fim, mostra COGNITO_USER_POOL_ID e COGNITO_CLIENT_ID. Guarde no SSM (infra/setup_ssm_secrets.sh)
# ou no /opt/gamerent/.env da EC2. Idempotente.

set -euo pipefail

REGION="${AWS_REGION:-sa-east-1}"
POOL_NAME="${POOL_NAME:-jogai-gamerent}"
CLIENT_NAME="${CLIENT_NAME:-jogai-web}"
# O Cognito guarda o e-mail em minúsculas (username case-insensitive): normaliza para o filtro do list-users
ADMIN_EMAIL="$(printf '%s' "${ADMIN_EMAIL:-}" | tr '[:upper:]' '[:lower:]')"

idp() {
  aws cognito-idp "$@" --region "$REGION"
}

echo "==> User Pool $POOL_NAME ($REGION)"
POOL_ID=$(idp list-user-pools --max-results 60 --query "UserPools[?Name=='$POOL_NAME'].Id | [0]" --output text)
if [[ -z "$POOL_ID" || "$POOL_ID" == "None" ]]; then
  # --user-pool-tier só existe no AWS CLI v2 recente (>= 2.22, nov/2024). O CLI do apt costuma ser antigo.
  TIER_ARGS=()
  if aws cognito-idp create-user-pool help 2>/dev/null | grep -q -- '--user-pool-tier'; then
    TIER_ARGS=(--user-pool-tier LITE)
  else
    echo "ERRO: este AWS CLI não conhece --user-pool-tier; o pool seria criado no plano padrão (Essentials)." >&2
    echo "      Atualize para o AWS CLI v2: https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html" >&2
    echo "      ou rode com ALLOW_DEFAULT_TIER=1 para aceitar o plano padrão." >&2
    [[ "${ALLOW_DEFAULT_TIER:-0}" == "1" ]] || exit 1
  fi
  POOL_ID=$(idp create-user-pool \
    --pool-name "$POOL_NAME" \
    ${TIER_ARGS[@]+"${TIER_ARGS[@]}"} \
    --username-attributes email \
    --auto-verified-attributes email \
    --username-configuration CaseSensitive=false \
    --policies 'PasswordPolicy={MinimumLength=8,RequireUppercase=true,RequireLowercase=true,RequireNumbers=true,RequireSymbols=false,TemporaryPasswordValidityDays=7}' \
    --schema 'Name=email,AttributeDataType=String,Required=true,Mutable=true' \
             'Name=name,AttributeDataType=String,Required=true,Mutable=true' \
    --mfa-configuration OFF \
    --account-recovery-setting 'RecoveryMechanisms=[{Priority=1,Name=verified_email}]' \
    --email-configuration EmailSendingAccount=COGNITO_DEFAULT \
    --verification-message-template 'DefaultEmailOption=CONFIRM_WITH_CODE,EmailSubject=Seu código do Jogaí,EmailMessage=Seu código de confirmação do Jogaí é {####}. Ele vale por 24 horas.' \
    --admin-create-user-config AllowAdminCreateUserOnly=false \
    --deletion-protection ACTIVE \
    --query UserPool.Id --output text)
  echo "    criado: $POOL_ID"
else
  echo "    já existe: $POOL_ID"
fi

echo "==> App client $CLIENT_NAME (público, sem client secret)"
CLIENT_ID=$(idp list-user-pool-clients --user-pool-id "$POOL_ID" --max-results 60 \
  --query "UserPoolClients[?ClientName=='$CLIENT_NAME'].ClientId | [0]" --output text)
CLIENT_ARGS=(
  --explicit-auth-flows ALLOW_USER_PASSWORD_AUTH ALLOW_REFRESH_TOKEN_AUTH ALLOW_USER_SRP_AUTH
  --prevent-user-existence-errors ENABLED
  --enable-token-revocation
  --access-token-validity 60 --id-token-validity 60 --refresh-token-validity 30
  --token-validity-units AccessToken=minutes,IdToken=minutes,RefreshToken=days
  --read-attributes email email_verified name
  --write-attributes email name
)
if [[ -z "$CLIENT_ID" || "$CLIENT_ID" == "None" ]]; then
  CLIENT_ID=$(idp create-user-pool-client --user-pool-id "$POOL_ID" --client-name "$CLIENT_NAME" \
    --no-generate-secret "${CLIENT_ARGS[@]}" --query UserPoolClient.ClientId --output text)
  echo "    criado: $CLIENT_ID"
else
  # O site é um cliente público (navegador): App client com secret não funciona no InitiateAuth sem SECRET_HASH
  HAS_SECRET=$(idp describe-user-pool-client --user-pool-id "$POOL_ID" --client-id "$CLIENT_ID" \
    --query 'UserPoolClient.ClientSecret != null' --output text)
  if [[ "$HAS_SECRET" == "True" ]]; then
    echo "ERRO: o App client $CLIENT_NAME ($CLIENT_ID) foi criado com client secret." >&2
    echo "      Apague-o no console (ou rode com CLIENT_NAME=jogai-web-2) e rode de novo." >&2
    exit 1
  fi
  idp update-user-pool-client --user-pool-id "$POOL_ID" --client-id "$CLIENT_ID" --client-name "$CLIENT_NAME" \
    "${CLIENT_ARGS[@]}" >/dev/null
  echo "    já existe (fluxos atualizados): $CLIENT_ID"
fi

echo "==> Grupo admin"
if ! idp get-group --user-pool-id "$POOL_ID" --group-name admin >/dev/null 2>&1; then
  idp create-group --user-pool-id "$POOL_ID" --group-name admin \
    --description "Administradores do Jogaí (painel /admin)" >/dev/null
  echo "    criado"
else
  echo "    já existe"
fi

if [[ -n "$ADMIN_EMAIL" ]]; then
  echo "==> $ADMIN_EMAIL no grupo admin"
  USERNAME=$(idp list-users --user-pool-id "$POOL_ID" --filter "email = \"$ADMIN_EMAIL\"" \
    --query 'Users[0].Username' --output text)
  if [[ -z "$USERNAME" || "$USERNAME" == "None" ]]; then
    echo "    conta ainda não existe: crie em 'Criar conta' no site e rode este script de novo" >&2
  else
    idp admin-add-user-to-group --user-pool-id "$POOL_ID" --username "$USERNAME" --group-name admin
    echo "    ok (a pessoa precisa sair e entrar de novo para o token trazer o grupo)"
  fi
fi

cat <<EOF

Pronto. Valores para o deploy:
  COGNITO_USER_POOL_ID=$POOL_ID
  COGNITO_CLIENT_ID=$CLIENT_ID

Guarde no SSM (se o infra/setup_ssm_secrets.sh já estiver na branch):
  COGNITO_USER_POOL_ID=$POOL_ID COGNITO_CLIENT_ID=$CLIENT_ID ./infra/setup_ssm_secrets.sh
ou coloque as duas linhas no /opt/gamerent/.env da EC2 e rode: sudo bash infra/deploy.sh

Custo: plano Lite do Cognito (até 10.000 usuários ativos/mês grátis) e e-mails pelo remetente padrão
do Cognito (sem SES e sem SMS): R\$ 0,00.
EOF
