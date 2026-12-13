# Runbook — Teste de Tolerância a Falhas ao Vivo (Entrega Final / EF-04)

> **Duração alvo:** ~2 a 3 minutos durante a defesa oral (14/12/2026)  
> **Ambiente:** Instância AWS EC2 (`sa-east-1`) atrás do CloudFront (`https://<DOMINIO>`)  
> **Objetivo:** Comprovar ao vivo **failover multi-réplica sem `502`**, **Circuit Breaker (`CLOSED -> OPEN -> HALF_OPEN -> CLOSED`)**, **SQS + DLQ** e **recuperação automática**.

---

## 0. Pré-requisitos (5 minutos antes da apresentação)

1. Abrir **2 abas** no navegador:
   - Aba 1: vitrine do Jogaí (`https://<DOMINIO>`) logado com usuário comum.
   - Aba 2: painel administrativo (`https://<DOMINIO>/#/admin`) logado como admin.
2. Abrir **1 terminal SSH** conectado na EC2 em `/opt/gamerent`:
   ```bash
   cd /opt/gamerent
   export SITE_URL="https://<DOMINIO>"
   ```

---

## 1. Estado Saudável Inicial (~30 s)

Mostrar os dois containers de catálogo (`gamerent-catalog-1` e `gamerent-catalog-2`), o `rental-service` e o `frontend` (Nginx) todos `healthy`:

```bash
docker compose -f docker-compose.yml -f docker-compose.aws.yml ps
```

Comprovar balanceamento alternando entre `catalog-1` e `catalog-2` pelo cabeçalho `X-Served-By-Node`:

```bash
for i in 1 2 3 4; do
  curl -sD - -o /dev/null "$SITE_URL/api/catalog/health" | grep -iE 'HTTP/|x-served-by-node|x-lamport-clock'
done
```

---

## 2. Queda ao Vivo da Réplica Primária — Failover Zero-Downtime (~45 s)

Iniciar um loop contínuo de requisições de leitura em background enquanto derrubamos `gamerent-catalog-1`:

```bash
(for i in $(seq 1 25); do
  CODE=$(curl -s -o /dev/null -w '%{http_code}' "$SITE_URL/api/catalog/games")
  NODE=$(curl -sD - -o /dev/null "$SITE_URL/api/catalog/health" | grep -i x-served-by-node | awk '{print $2}' | tr -d '\r')
  echo "[$i] HTTP=$CODE node=$NODE"
  sleep 0.4
done) &

sleep 2
docker stop gamerent-catalog-1
wait
```

**O que destacar para a banca:**
- **Zero respostas `502 Bad Gateway`:** todas as requisições continuam retornando `200 OK`, assumidas automaticamente por `catalog-2`.
- Navegar na Aba 1 (busca por cidade/CEP e abrir um jogo) confirmando transparência total para o usuário final.

---

## 3. Circuit Breaker & SQS DLQ (~45 s)

### Opção A — Painel `/admin` (mais visual na apresentação)
- Na Aba 2 (`/#/admin` → **Laboratório da Entrega 4**), exibir os cards em tempo real de:
  - **Circuit Breaker** (`state`, `failure_count`, `transitions`);
  - **Profundidade das filas SQS / DLQ** (`gamerent_catalog_requests` e `gamerent_catalog_dlq`);
  - **Métricas `/metrics`** (`p95_ms`, `security_blocked_total`).

### Opção B — Logs ao vivo no terminal (se a banca pedir evidência no console)
```bash
docker logs --tail 30 gamerent-rental | grep -E 'CIRCUIT_BREAKER|RETRY|FAILOVER|SECURITY_AUDIT|REQ_ID'
```

---

## 4. Recuperação Automática (~30 s)

Subir novamente `gamerent-catalog-1` e aguardar ~10 s para o Nginx reinseri-la no upstream:

```bash
docker start gamerent-catalog-1
sleep 10
docker compose -f docker-compose.yml -f docker-compose.aws.yml ps

for i in 1 2 3 4; do
  curl -sD - -o /dev/null "$SITE_URL/api/catalog/health" | grep -i x-served-by-node
done
```

**Resultado esperado:** `catalog-1` volta a aparecer alternando com `catalog-2`, sem reiniciar o Nginx nem o `rental-service`.

---

## 5. Checklist do Vídeo de Backup (5 a 8 minutos na AWS)

Gravar em alta resolução (1080p) diretamente contra `https://<DOMINIO>` na AWS:

- [ ] **Fluxo do usuário (2–3 min):** Login nativo Cognito → busca por cidade/CEP (interseção de raios) → detalhes `#/jogo/:id` → carrinho/aluguel (Saga) → cancelamento/devolução → avaliação.
- [ ] **Painel `/admin` (1–2 min):** disputa concorrente (exclusão mútua), Lamport/URN, consistência forte × eventual, `/metrics` e auditoria.
- [ ] **Teste de caos ao vivo (2 min):** executar os Passos 1, 2 e 4 deste runbook (`docker stop gamerent-catalog-1` → zero `502` → `docker start gamerent-catalog-1`).
- [ ] **Compartilhamento:** subir o vídeo (Google Drive / YouTube não-listado) e incluir o link no roteiro final (`docs/relatorio-final.md` / EF-06).
