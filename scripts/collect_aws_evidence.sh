#!/usr/bin/env bash
# Coleta automatizada de evidências em produção na AWS (Issue #73 / EF-03).
#
# Uso na EC2 (ou máquina com acesso ao domínio de produção):
#   SITE_URL="https://seu-dominio.cloudfront.net" \
#   EC2_PUBLIC_IP="1.2.3.4" \
#   ADMIN_TOKEN="seu-admin-token" \
#   ./scripts/collect_aws_evidence.sh
#
# Gera um resumo consolidado em reports/aws_production_evidence.txt.

set -euo pipefail

SITE_URL="${SITE_URL:-http://localhost:8080}"
EC2_PUBLIC_IP="${EC2_PUBLIC_IP:-}"
ADMIN_TOKEN="${ADMIN_TOKEN:-}"
OUT_FILE="${OUT_FILE:-reports/aws_production_evidence.txt}"

mkdir -p "$(dirname "$OUT_FILE")"

{
  echo "================================================================================"
  echo "  EVIDÊNCIAS DE PRODUÇÃO AWS — GAMERENT (EF-03 / ISSUE #73)"
  echo "  Data UTC: $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  echo "  Alvo:     $SITE_URL"
  echo "================================================================================"

  echo
  echo "=== [1] CABEÇALHOS DE SEGURANÇA (CSP, HSTS, X-Frame-Options, X-Request-ID) ==="
  curl -sI "$SITE_URL" | grep -iE 'HTTP/|content-security-policy|strict-transport-security|x-frame-options|x-content-type-options|referrer-policy|permissions-policy|x-request-id' || true

  echo
  echo "=== [2] BALANCEAMENTO MULTI-RÉPLICA (X-Served-By-Node + X-Lamport-Clock) ==="
  for i in 1 2 3 4 5 6; do
    HDRS=$(curl -sD - -o /dev/null "$SITE_URL/api/catalog/health")
    NODE=$(echo "$HDRS" | grep -i x-served-by-node | awk '{print $2}' | tr -d '\r')
    CLK=$(echo "$HDRS" | grep -i x-lamport-clock | awk '{print $2}' | tr -d '\r')
    echo "  Req #$i -> node=${NODE:-N/A} lamport=${CLK:-N/A}"
  done

  echo
  echo "=== [3] RATE LIMITING (Rajada de 35 requisições em /api/catalog/games -> 429) ==="
  for i in $(seq 1 35); do
    curl -s -o /dev/null -w '%{http_code}\n' "$SITE_URL/api/catalog/games"
  done | sort | uniq -c

  echo
  echo "=== [4] AUDITORIA DE SEGURANÇA (401 sem token em /metrics) ==="
  curl -s -o /dev/null -w 'GET /api/rental/metrics sem token -> HTTP %{http_code}\n' \
    -H "X-Request-ID: aws-evidence-unauth-401" \
    "$SITE_URL/api/rental/metrics"

  if [[ -n "$ADMIN_TOKEN" ]]; then
    echo
    echo "=== [5] MÉTRICAS EM PRODUÇÃO (GET /metrics com X-Admin-Token) ==="
    echo "--- catalog-service /metrics ---"
    curl -s -H "X-Admin-Token: $ADMIN_TOKEN" "$SITE_URL/api/catalog/metrics"
    echo
    echo "--- rental-service /metrics ---"
    curl -s -H "X-Admin-Token: $ADMIN_TOKEN" "$SITE_URL/api/rental/metrics"
    echo
  else
    echo
    echo "=== [5] MÉTRICAS EM PRODUÇÃO (pulei: defina ADMIN_TOKEN para coletar /metrics) ==="
  fi

  if [[ -n "$EC2_PUBLIC_IP" ]]; then
    echo
    echo "=== [6] VERIFICAÇÃO DE PORTAS INTERNAS FECHADAS EXTERNAMENTE (8001-8003) ==="
    for port in 8001 8002 8003; do
      if curl -s --connect-timeout 2 "http://${EC2_PUBLIC_IP}:${port}/health" >/dev/null 2>&1; then
        echo "  [ALERTA] Porta ${port} acessível externamente em ${EC2_PUBLIC_IP}!"
      else
        echo "  [OK] Porta ${port} bloqueada externamente em ${EC2_PUBLIC_IP}."
      fi
    done
  fi

  echo
  echo "================================================================================"
  echo "  FIM DA COLETA AUTOMATIZADA"
  echo "================================================================================"
} | tee "$OUT_FILE"

echo "[OK] Evidências salvas em: $OUT_FILE"
