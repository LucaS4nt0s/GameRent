#!/usr/bin/env bash
# Endurece a EC2 do Jogaí (RF-12): IMDSv2 obrigatório e conferência da IAM Role.
#
# IMDSv2 (HttpTokens=required): o serviço de metadados da EC2 (169.254.169.254) só responde com um
# token obtido por PUT. Isso bloqueia o roubo das credenciais da IAM Role por SSRF, porque uma
# requisição GET forjada por um atacante não consegue o token.
#
# HttpPutResponseHopLimit=2: os containers (boto3 dos microsserviços) estão um "salto" de rede
# depois da EC2 (bridge do Docker). Com limite 1 eles não receberiam o token e ficariam sem
# credenciais para DynamoDB/SQS/SSM.
#
# Uso (da sua máquina, com AWS CLI de administrador):
#   ./infra/harden_ec2.sh <EC2_INSTANCE_ID>
#
# Idempotente. Não reinicia a instância.

set -euo pipefail

INSTANCE_ID="${1:-}"
REGION="${AWS_REGION:-sa-east-1}"

if [[ -z "$INSTANCE_ID" ]]; then
  echo "Uso: $0 <EC2_INSTANCE_ID>" >&2
  exit 1
fi

echo "==> IMDSv2 obrigatório em $INSTANCE_ID"
aws ec2 modify-instance-metadata-options \
  --region "$REGION" \
  --instance-id "$INSTANCE_ID" \
  --http-tokens required \
  --http-endpoint enabled \
  --http-put-response-hop-limit 2 >/dev/null

for _ in $(seq 1 12); do
  state=$(aws ec2 describe-instances --region "$REGION" --instance-ids "$INSTANCE_ID" \
    --query 'Reservations[0].Instances[0].MetadataOptions.State' --output text)
  [[ "$state" == "applied" ]] && break
  sleep 5
done

aws ec2 describe-instances --region "$REGION" --instance-ids "$INSTANCE_ID" \
  --query 'Reservations[0].Instances[0].{IMDS:MetadataOptions.HttpTokens,HopLimit:MetadataOptions.HttpPutResponseHopLimit,Estado:MetadataOptions.State,Role:IamInstanceProfile.Arn}' \
  --output table

cat <<'EOF'

Para conferir de dentro da EC2:
  curl -s -o /dev/null -w '%{http_code}\n' http://169.254.169.254/latest/meta-data/   # 401 = IMDSv2 ativo
  TOKEN=$(curl -s -X PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 60')
  curl -s -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/iam/info
EOF
