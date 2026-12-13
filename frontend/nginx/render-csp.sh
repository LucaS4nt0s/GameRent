#!/bin/sh
# Renderiza a região do Amazon Cognito na diretiva connect-src da CSP.
# A spec CSP não aceita curinga no meio do host (ex.: cognito-idp.*.amazonaws.com),
# então substituímos __COGNITO_REGION__ pela região válida (padrão: sa-east-1).
set -eu

REGION="${VITE_COGNITO_REGION:-${AWS_REGION:-sa-east-1}}"
case "$REGION" in
  *[!a-z0-9-]*|"")
    echo "[render-csp] VITE_COGNITO_REGION inválido ('$REGION'); usando sa-east-1." >&2
    REGION="sa-east-1"
    ;;
esac

sed "s/__COGNITO_REGION__/${REGION}/g" \
  /etc/nginx/snippets/security-headers.conf.template \
  > /etc/nginx/snippets/security-headers.conf
