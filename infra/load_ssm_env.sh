#!/usr/bin/env bash
# Carrega os parâmetros /gamerent/prod/* do SSM Parameter Store como variáveis de ambiente.
#
# Feito para ser usado com "source" pelo infra/deploy.sh, antes do docker compose:
#   . infra/load_ssm_env.sh
#
# - SecureString é descriptografado na hora (kms:Decrypt via IAM Role da EC2), e o valor fica
#   só na memória do processo do deploy, nunca em arquivo.
# - O nome da variável é o último trecho do caminho: /gamerent/prod/SERVICE_TOKEN -> SERVICE_TOKEN.
# - Valores do SSM têm prioridade sobre o .env.
# - Sem AWS CLI, sem permissão ou sem parâmetros: avisa e segue com o .env (não derruba o deploy).

_ssm_region="${AWS_REGION:-sa-east-1}"
_ssm_prefix="${SSM_PREFIX:-/gamerent/prod}"

if ! command -v aws >/dev/null 2>&1; then
  echo "AVISO: AWS CLI não encontrado; segredos vêm só do .env" >&2
  return 0 2>/dev/null || exit 0
fi

if ! _ssm_out="$(aws ssm get-parameters-by-path \
    --region "$_ssm_region" \
    --path "$_ssm_prefix/" \
    --recursive \
    --with-decryption \
    --query 'Parameters[].[Name,Value]' \
    --output text 2>/dev/null)"; then
  echo "AVISO: não foi possível ler $_ssm_prefix no SSM (IAM Role sem ssm:GetParametersByPath?); usando o .env" >&2
  return 0 2>/dev/null || exit 0
fi

if [[ -z "$_ssm_out" || "$_ssm_out" == "None" ]]; then
  echo "AVISO: nenhum parâmetro em $_ssm_prefix (rode infra/setup_ssm_secrets.sh); usando o .env" >&2
  return 0 2>/dev/null || exit 0
fi

_ssm_count=0
while IFS=$'\t' read -r _ssm_name _ssm_value; do
  [[ -z "$_ssm_name" ]] && continue
  _ssm_key="${_ssm_name##*/}"
  if [[ ! "$_ssm_key" =~ ^[A-Z_][A-Z0-9_]*$ ]]; then
    echo "AVISO: ignorando parâmetro com nome inválido: $_ssm_name" >&2
    continue
  fi
  export "$_ssm_key=$_ssm_value"
  _ssm_count=$((_ssm_count + 1))
  echo "    SSM: $_ssm_key"
done <<< "$_ssm_out"

echo "==> $_ssm_count parâmetro(s) carregado(s) de $_ssm_prefix"
unset _ssm_out _ssm_name _ssm_value _ssm_key _ssm_count _ssm_region _ssm_prefix
