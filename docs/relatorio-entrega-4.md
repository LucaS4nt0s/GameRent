# GameRent (Jogaí) — Relatório Técnico: Entrega 4

**Tolerância a Falhas, Segurança e Monitoramento na AWS**

- **Disciplina:** Sistemas Distribuídos
- **Provedor de Nuvem:** Amazon Web Services (AWS) — região `sa-east-1` (São Paulo)
- **Data:** Dezembro / 2026

**Integrantes do Grupo:**

- **Luca Samuel** — Backend, Coordenação, Consistência & Dados
- **Kauan Simão** — Middleware, APIs, Comunicação & Integração
- **Maria Eduarda** — Infraestrutura, Nuvem AWS, Resiliência & Front-end

> **Status deste documento:** o texto técnico e os trechos de código estão completos. Os itens marcados
> com **[EVIDÊNCIA PENDENTE]** precisam receber prints e logs coletados na EC2 de produção, seguindo o
> roteiro da seção 8, antes de gerar o PDF (seção 11). Não use prints do ambiente local no lugar deles.
>
> Situação dos PRs no momento da escrita: já estão em `dev` o Circuit Breaker/Retry/Failover (#54),
> SQS + DLQ (#55), observabilidade e auditoria (#56) e a bateria `scripts/test_entrega4.py` (#57).
> Ainda em revisão: Nginx com failover, rate limit, SSM, IMDSv2 e CloudWatch (#60), login nativo
> do Cognito (#59) e telas do FD-04 (#58). Revise as seções 3.2, 4.2 a 4.5 e 7 depois desses merges.

---

## 1. Introdução e Objetivos da Entrega 4

Até a Entrega 3 o GameRent já tinha exclusão mútua com escrita condicional no DynamoDB, relógio de
Lamport, URNs, DNS interno e duas réplicas do catálogo. O sistema ainda dependia de tudo estar no ar:
uma réplica caída gerava `502` para o usuário, uma falha do catálogo travava o `rental-service` até o
timeout, e uma mensagem SQS com erro podia ser perdida. Do lado da segurança, a autenticação era só de
demonstração e os segredos ficavam no `.env` da EC2.

A Entrega 4 cobre dois blocos do conteúdo da disciplina e adiciona monitoramento:

| Bloco | Tema                  | Problema no GameRent                                           | Solução adotada                                                                                     |
|-------|-----------------------|----------------------------------------------------------------|-----------------------------------------------------------------------------------------------------|
| 7     | Tolerância a Falhas   | Réplica parada, catálogo lento, mensagens com erro, EC2 travada | Failover no Nginx e no S2S, Retry com backoff, Circuit Breaker, DLQ, reinício e auto-recover        |
| 8     | Segurança             | Login fictício, segredos em texto puro, API aberta a abuso     | Cognito (JWT RS256), autorização por grupo e token de serviço, SSM + KMS, rate limit, auditoria     |
| —     | Monitoramento         | Sem visão do estado do sistema em produção                     | `/metrics`, `X-Request-ID`, logs `[SECURITY_AUDIT]`, alarmes do CloudWatch e painel `/admin`        |

---

## 2. Arquitetura Distribuída da Entrega 4

```
                     Navegador (React + Vite)  ── login nativo ──►  Amazon Cognito (User Pool, plano Lite)
                               │  HTTPS                              cognito-idp.sa-east-1.amazonaws.com
                               ▼
                  Amazon CloudFront (TLS, borda) ── acrescenta o IP real no X-Forwarded-For
                               │  HTTP na porta 80 (só a borda fala com a EC2)
  ┌────────────────────────────┼──────────────────────── EC2 sa-east-1 (IMDSv2, Docker Compose) ───┐
  │                            ▼                                                                    │
  │   Nginx (gamerent-frontend)                                                                    │
  │     · rate limit por IP (10 r/s; escrita 2 r/s) → 429                                         │
  │     · cabeçalhos de segurança (CSP, HSTS...), X-Request-ID                                     │
  │     · upstream catalog_backend: max_fails=2 fail_timeout=10s, proxy_next_upstream             │
  │          │                                     │                                               │
  │          ▼                                     ▼                                               │
  │   catalog-1 ◄──┐   catalog-2           rental-service (rental-1)                               │
  │   (127.0.0.1)  │   (127.0.0.1)           · Circuit Breaker + Retry (backoff + full jitter)     │
  │        ▲       └── failover S2S ─────────  · failover entre URLs do catálogo                   │
  │        │                                   · X-Service-Token, X-Request-ID, X-Lamport-Clock    │
  │        │ consome          SQS: gamerent_catalog_requests ──(3 recebimentos)──► gamerent_catalog_dlq
  │        └───────────────── SQS: respostas  ◄── rental-service                                   │
  │                                                                                                │
  │   SSM Parameter Store /gamerent/prod (tokens em SecureString/KMS) → carregados no deploy        │
  └────────────────────────────┬───────────────────────────────────────────────────────────────────┘
                               ▼
               Amazon DynamoDB (Multi-AZ, criptografia em repouso padrão da AWS)
               Amazon CloudWatch: alarmes de CPU, status check, auto-recover da EC2 e mensagens na DLQ → SNS
```

> **[EVIDÊNCIA PENDENTE]** Exportar este diagrama para `docs/diagrams/entrega-4/arquitetura.png`
> (draw.io ou Excalidraw) se a disciplina exigir figura em vez de ASCII.

### 2.1. Componentes

| Componente          | Papel na Entrega 4                                                                                   | Onde está                                         |
|---------------------|------------------------------------------------------------------------------------------------------|---------------------------------------------------|
| CloudFront          | Termina o TLS (HTTPS) e é a única origem pública da EC2                                              | Console AWS                                       |
| Nginx               | Balanceamento e failover das réplicas, rate limit, cabeçalhos de segurança, Correlation ID           | `frontend/nginx.conf`, `frontend/nginx/*.conf`    |
| catalog-1/catalog-2 | Réplicas sem estado do catálogo; consumidor SQS que não perde mensagem                               | `services/catalog-service/src/app.py`             |
| rental-service      | Cliente resiliente do catálogo (Circuit Breaker, Retry, failover)                                    | `services/rental-service/src/resilience.py`, `catalog_client.py` |
| SQS + DLQ           | Comunicação assíncrona; mensagens que falham 3 vezes vão para `gamerent_catalog_dlq`                 | `_ensure_sqs_queue_with_dlq` (catálogo)           |
| Cognito             | Cadastro, confirmação por e-mail, login, renovação e logout global                                   | `frontend/src/cognito.js`, `infra/setup_cognito.sh` |
| SSM + KMS           | `SERVICE_TOKEN` e `ADMIN_TOKEN` como SecureString (KMS); IDs do Cognito como String (não são segredo) | `infra/setup_ssm_secrets.sh`, `infra/load_ssm_env.sh` |
| CloudWatch + SNS    | Alarmes de CPU, status check, auto-recover e DLQ                                                     | `infra/setup_cloudwatch.sh`                       |
| Painel `/admin`     | Laboratório ao vivo da Entrega 4 (seção 6)                                                           | `frontend/src/pages/AdminLab.jsx`                 |

---

## 3. Bloco 7 — Tolerância a Falhas

### 3.1. Fundamentação

Um sistema distribuído é tolerante a falhas quando continua prestando o serviço, possivelmente
degradado, apesar de falhas parciais (TANENBAUM; VAN STEEN, cap. 8). No GameRent tratamos três
classes de falha:

- **Falha por parada (crash):** um container ou a própria EC2 para de responder.
- **Falha por omissão / temporização:** o catálogo demora ou não responde (rede, sobrecarga).
- **Falha de processamento de mensagem:** uma mensagem SQS não consegue ser processada.

As técnicas usadas são **redundância** (duas réplicas do catálogo), **detecção** (health checks,
`max_fails`, contagem de falhas no Circuit Breaker, alarmes) e **recuperação** (failover, nova
tentativa, reinício automático, reentrega e DLQ).

### 3.2. Redundância de réplicas e failover no Nginx (issue #50, PR #60)

O catálogo roda em duas réplicas idênticas (`catalog-1` e `catalog-2`) sobre o mesmo DynamoDB. O Nginx
balanceia entre elas e, se uma falhar, refaz a requisição na outra antes de responder ao navegador:

```nginx
upstream catalog_backend {
    zone catalog_backend 64k;
    server catalog-service:8001 resolve max_fails=2 fail_timeout=10s;
    server catalog-service-2:8001 resolve max_fails=2 fail_timeout=10s;
    keepalive 16;
}

location /api/catalog/ {
    proxy_pass http://catalog_backend/;
    proxy_next_upstream error timeout http_502 http_503 http_504;
    proxy_next_upstream_tries 2;
    ...
}
```

- `proxy_next_upstream` faz o **failover transparente**: o usuário não vê `502`.
- `proxy_read_timeout 25s`: acima dos ~18 s que o `rental-service` leva para esgotar o retry com o
  catálogo fora (assim o Circuit Breaker chega a registrar a falha) e abaixo dos 30 s do CloudFront.
- `max_fails=2 fail_timeout=10s` é a **detecção**: depois de 2 falhas a réplica sai do balanceamento por
  10 s e o Nginx volta a testá-la sozinho (**recuperação automática**).
- `resolve` + DNS interno do Docker permite que o Nginx suba com uma réplica parada e reencontre o
  container quando ele volta com outro IP.
- Todos os serviços usam `restart: unless-stopped`: um processo que morre é reiniciado pelo Docker.

### 3.3. Retry com Exponential Backoff e Full Jitter (issue #46, PR #54)

Falhas transitórias (rede, timeout, `502/503/504`) são repetidas com espera exponencial e aleatória,
o que evita que vários clientes repitam ao mesmo tempo e sobrecarreguem o catálogo que está voltando:

```python
# services/rental-service/src/resilience.py
def compute_backoff_delay_s(attempt, base_delay_ms=None, max_delay_ms=None) -> float:
    # delay = random.uniform(0, min(max_delay_ms, base_delay_ms * 2^(attempt - 1))) / 1000
```

Configuração padrão: `RETRY_MAX_ATTEMPTS=3`, `RETRY_BASE_DELAY_MS=150`, `RETRY_MAX_DELAY_MS=1500`.
Erros de negócio (`404`, `409`, `401`, `403`, `422`) **não** são repetidos: repetir não mudaria o
resultado.

Além da nova tentativa, o `rental-service` faz **failover entre URLs** do catálogo
(`CATALOG_FALLBACK_URLS`): se a primeira não responde, a mesma tentativa segue para a próxima.

### 3.4. Circuit Breaker (issue #46, PR #54)

Quando o catálogo está fora, insistir só acumula requisições presas. O Circuit Breaker do
`rental-service` passa a recusar na hora (*fail fast*) e testa periodicamente se o catálogo voltou:

```
  CLOSED ──(3 falhas transitórias seguidas)──► OPEN ──(15 s)──► HALF_OPEN
     ▲                                                              │
     └──────────────(chamada de teste bem-sucedida)─────────────────┘
                     (chamada de teste falhou → volta para OPEN)
```

```python
# services/rental-service/src/catalog_client.py
try:
    self.circuit_breaker.allow_request()          # OPEN → recusa na hora (503)
except CircuitBreakerOpenError as exc:
    raise CatalogCommunicationError(str(exc)) from exc
try:
    result = await retry_async(call_fn, retryable_exceptions=(_TransientCatalogError,), ...)
    self.circuit_breaker.record_success()
    return result
except _TransientCatalogError as exc:
    self.circuit_breaker.record_failure(str(exc))
    raise
except (GameConflictError, GameNotFoundError):
    self.circuit_breaker.record_success()         # o catálogo respondeu: está no ar
    raise
```

Configuração: `CB_FAILURE_THRESHOLD=3`, `CB_RECOVERY_TIMEOUT=15` s, `CB_HALF_OPEN_SUCCESSES=1`.

> **Correção feita nesta entrega (PR da issue #53):** respostas de negócio (`404`/`409`) passaram a
> contar como sucesso para o disjuntor. Antes, um disjuntor em `HALF_OPEN` só voltava a `CLOSED` com
> uma reserva real bem-sucedida; com o catálogo já recuperado ele ficava preso em `HALF_OPEN`.

Teste local feito pelo painel `/admin` (catálogo derrubado e religado), registrado como referência do
comportamento esperado. Os prints para o relatório devem ser os da EC2 (seção 8):

| Momento                     | Respostas do rental-service                          | Estado do disjuntor |
|-----------------------------|------------------------------------------------------|---------------------|
| Catálogo no ar              | 5 × `404` (~550 ms)                                  | `CLOSED`            |
| Catálogo parado             | 3 × `503` (~8 s, com retry) e 2 × `503` em ~11 ms    | `OPEN`              |
| Catálogo de volta, após 15 s| `404`                                                | `HALF_OPEN` → `CLOSED` |

### 3.5. Mensageria resiliente: SQS + Dead-Letter Queue (issue #47, PR #55)

O consumidor SQS do catálogo só apaga a mensagem depois de processá-la. Em falha transitória a
mensagem volta para a fila depois do *VisibilityTimeout*; depois de **3 recebimentos**
(`SQS_MAX_RECEIVE_COUNT`) a `RedrivePolicy` a move para `gamerent_catalog_dlq`, onde fica para análise
em vez de ser perdida:

```python
# services/catalog-service/src/app.py
redrive_policy = json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": str(max_receives)})
...
if status_code not in SQS_DETERMINISTIC_STATUSES:
    logger.warning("[SQS_CONSUMER] Falha transitória ... Mensagem mantida na fila para reentrega/DLQ.")
    return False                       # não apaga: o SQS reentrega
...
sqs.delete_message(QueueUrl=req_url, ReceiptHandle=receipt)   # só depois de responder
```

### 3.6. Recuperação da instância (issue #50, PR #60)

`infra/setup_cloudwatch.sh` cria alarmes na EC2:

- `StatusCheckFailed_System` com ação `ec2:recover` (**auto-recover**: a AWS move a instância para
  outro hardware mantendo IP e volumes);
- `StatusCheckFailed_Instance` e CPU alta, com aviso por SNS (e-mail);
- `ApproximateNumberOfMessagesVisible` da `gamerent_catalog_dlq` > 0 (mensagens que falharam).

### 3.7. Evidências do Bloco 7

- **[EVIDÊNCIA PENDENTE]** Print do painel `/admin` → "Entrega 4" com as leituras alternando entre
  `catalog-1` e `catalog-2`, e outro logo após `docker stop gamerent-catalog-2` mostrando todas as
  leituras em `catalog-1`, sem erro. Incluir a saída do `docker stop` / `docker start`.
- **[EVIDÊNCIA PENDENTE]** Prints do card do Circuit Breaker em `CLOSED`, `OPEN` e de volta a `CLOSED`
  (com o histórico de transições), usando o botão "Testar resiliência" com as duas réplicas paradas.
- **[EVIDÊNCIA PENDENTE]** Log do `rental-service` com `[RETRY]`, `[FAILOVER]` e a abertura do circuito
  (`docker logs gamerent-rental 2>&1 | grep -E "RETRY|FAILOVER|CIRCUIT"`).
- **[EVIDÊNCIA PENDENTE]** Print do console SQS (ou do painel) com mensagens em `gamerent_catalog_dlq`
  e da `RedrivePolicy` da fila principal.
- **[EVIDÊNCIA PENDENTE]** Print dos alarmes no console do CloudWatch (incluindo o de auto-recover).

---

## 4. Bloco 8 — Segurança

### 4.1. Fundamentação

Segurança em sistemas distribuídos envolve proteger os canais de comunicação (confidencialidade e
integridade), controlar **quem** acessa (autenticação) e **o que** pode fazer (autorização), e reduzir a
superfície de ataque (TANENBAUM; VAN STEEN, cap. 9). Aplicamos defesa em camadas: borda (CloudFront e
Nginx), aplicação (JWT, validação de entrada, autorização) e infraestrutura (SSM/KMS, IMDSv2, portas).

### 4.2. Criptografia

| Onde                     | Como                                                                                                     |
|--------------------------|----------------------------------------------------------------------------------------------------------|
| Navegador → borda        | HTTPS no CloudFront; `Strict-Transport-Security` enviado pelo Nginx                                      |
| Navegador → Cognito      | HTTPS direto para `cognito-idp.sa-east-1.amazonaws.com`; a senha nunca passa pelos servidores do Jogaí    |
| Segredos em repouso      | `SERVICE_TOKEN` e `ADMIN_TOKEN` como `SecureString` em `/gamerent/prod/*`, cifrados com KMS; os IDs do Cognito ficam como `String` (são públicos) |
| Dados em repouso         | DynamoDB e SQS com criptografia em repouso gerenciada pela AWS                                           |
| Tokens                   | JWT do Cognito assinado com RS256; os serviços validam a assinatura com as chaves públicas (JWKS)        |

A política IAM da EC2 (`infra/iam/gamerent-ec2-policy.json`) só permite ler `/gamerent/prod*` e só
permite `kms:Decrypt` quando a chamada vem do SSM (`kms:ViaService`) para esse caminho
(`kms:EncryptionContext:PARAMETER_ARN`).

### 4.3. Autenticação com Amazon Cognito (validação no backend já em `dev`; telas na issue #51, PR #59)

O login é nativo nas telas do Jogaí usando a API pública do Cognito (sem Hosted UI): cadastro com
confirmação por código no e-mail, login (`USER_PASSWORD_AUTH`), esqueci a senha, troca de senha
temporária, renovação silenciosa (`REFRESH_TOKEN_AUTH`, 2 min antes de vencer) e logout global
(`GlobalSignOut`, que revoga o refresh token). Quando uma chamada à API recebe `401`, o front renova o
token uma vez e repete; se não der, avisa que a sessão expirou.

Nos serviços, o token é validado localmente:

```python
# services/catalog-service/src/auth.py
signing_key = _jwks_client.get_signing_key_from_jwt(token)
claims = jwt.decode(token, signing_key.key, algorithms=["RS256"], audience=COGNITO_CLIENT_ID, issuer=COGNITO_ISSUER)
```

### 4.4. Autorização

- **Usuário comum:** só edita/remove os próprios anúncios; o e-mail do locatário vem do token.
- **Administrador:** membro do grupo `admin` do User Pool (claim `cognito:groups`); acessa `/admin`,
  `/metrics` e as ações administrativas.
- **Entre serviços:** rotas internas do catálogo exigem `X-Service-Token` (comparação em tempo
  constante); mensagens SQS também levam o token e o consumidor recusa ações sensíveis
  (`set_status`, liberação forçada) por essa via.

### 4.5. Proteção contra ataques

| Ataque / risco                     | Defesa                                                                                         | Resposta |
|------------------------------------|------------------------------------------------------------------------------------------------|----------|
| Força bruta e DDoS leve            | `limit_req` por IP real (último valor do `X-Forwarded-For`): 10 r/s; escrita 2 r/s com rajada de 15; `limit_conn` | `429`    |
| Acesso sem login / token forjado   | JWT RS256 + grupo admin; `X-Service-Token` nas rotas internas                                  | `401/403`|
| Injeção NoSQL / tipos inesperados  | Modelos Pydantic com tipos e limites (`price_per_day > 0`, latitude/longitude em faixa)        | `422`    |
| XSS e injeção em campos de texto   | `SafeStr`/`SafeText` (PR #62): recusam marcação HTML, `javascript:`, operadores NoSQL (`$ne`, `$gt`...) e caracteres de controle | `422`    |
| URL maliciosa de imagem            | `SafeHttpsImageUrl` (PR #62): só `https://`, sem usuário/senha na URL, sem `localhost`, IP privado, loopback ou de metadados; até 1000 caracteres. O servidor nunca baixa a imagem | `422`    |
| Auto-aluguel                       | O catálogo recusa reserva do próprio anúncio, por HTTP e por SQS (PR #62)                      | `403`    |
| XSS / clickjacking                 | CSP restritiva, `X-Frame-Options`, `X-Content-Type-Options`, React escapa o conteúdo           | —        |
| Abuso de CORS                      | `CORS_ORIGINS` obrigatório em produção; o deploy recusa `*`                                    | —        |
| Exposição direta dos serviços      | Portas 8001/8002/8003 publicadas só em `127.0.0.1`; só o Nginx é acessível                     | —        |
| Roubo de credenciais da instância  | IMDSv2 obrigatório com hop limit 2 (`infra/harden_ec2.sh`)                                     | —        |
| Fingerprinting e corpos gigantes   | `server_tokens off`, `client_max_body_size 64k`                                                | `413`    |

### 4.6. Auditoria de segurança (issue #48, PR #56)

Toda resposta `401`, `403` ou `429` **dada pelos serviços** gera um log padronizado e incrementa os
contadores de `/metrics` da instância que respondeu, sem registrar tokens ou senhas. O `429` do rate limit
acontece antes, no Nginx: ele fica no log de acesso do Nginx (com o `rid=` do `X-Request-ID`) e não
aparece nos contadores do Python. Cada réplica do catálogo tem seus próprios contadores em memória.

```
[SECURITY_AUDIT] [REQ_ID=6fa2b572-...] event=auth_unauthorized status=401 detail="GET /metrics"
```

O `X-Request-ID` (gerado no Nginx ou no serviço) acompanha a requisição entre Nginx, `rental-service`
e catálogo, então um único ID localiza o caminho completo de uma requisição nos logs.

### 4.7. Evidências do Bloco 8

- **[EVIDÊNCIA PENDENTE]** Prints do login Cognito em produção: tela de cadastro, e-mail com o código,
  usuário no console do User Pool e no grupo `admin`.
- **[EVIDÊNCIA PENDENTE]** Print do painel `/admin` → "Teste de auditoria" mostrando `401/403`, o
  `X-Request-ID` e o contador "Bloqueados" subindo, e o log correspondente com `[SECURITY_AUDIT]`.
- **[EVIDÊNCIA PENDENTE]** Print da "Rajada de 30 leituras" com respostas `429` (rate limit) e do log do
  Nginx (`docker logs gamerent-frontend 2>&1 | grep " 429 "`).
- **[EVIDÊNCIA PENDENTE]** Print dos parâmetros `/gamerent/prod/*` como SecureString no console do SSM
  (sem revelar os valores) e de `aws ec2 describe-instances ... MetadataOptions` com `HttpTokens: required`.
- **[EVIDÊNCIA PENDENTE]** Saída de `curl -sI https://<domínio>` mostrando os cabeçalhos de segurança.

---

## 5. Monitoramento

| Fonte                   | O que mostra                                                                                      |
|-------------------------|---------------------------------------------------------------------------------------------------|
| `GET /metrics` (2 serviços, só admin ou `X-Service-Token`) | HTTP (total, 2xx/4xx/5xx, latência média e p95), eventos de segurança por tipo, retry/failover, Circuit Breaker e filas SQS/DLQ |
| Logs estruturados       | `[REQ_ID=...] [LAMPORT=...]`, método, rota, status, latência; `[SECURITY_AUDIT]`, `[RETRY]`, `[FAILOVER]`, `[SQS_DLQ]` |
| Log do Nginx            | IP real, `rid=` (X-Request-ID), réplica que atendeu (`upstream=`), status do upstream e tempo   |
| CloudWatch              | CPU, status checks, auto-recover e mensagens na DLQ, com aviso por SNS                           |
| Painel `/admin`         | Tudo isso ao vivo, para a apresentação (seção 6)                                                  |

---

## 6. Painel `/admin` — Laboratório Entrega 4 (issue #53, FD-05)

Nova aba **"Entrega 4: falhas & segurança"** em `/admin`, visível só para o grupo `admin`:

1. **Réplicas e failover do Nginx:** consulta `/api/catalog/health` a cada 1,5 s e registra o nó que
   respondeu (`X-Served-By-Node`/`instance_id`). Cada réplica tem um card ("respondendo" ou "sem
   resposta") e uma faixa colorida mostra as últimas 40 leituras. Ao parar uma réplica, a faixa passa a
   ter uma cor só, sem falhas.
2. **Circuit Breaker:** estado (`CLOSED`/`OPEN`/`HALF_OPEN`), falhas seguidas sobre o limiar, tempo de
   recuperação e as últimas transições com o motivo.
3. **Retry, failover e filas SQS:** contadores de novas tentativas, retries esgotados e failovers; tabela
   das filas (`requests`, `responses`, `gamerent_catalog_dlq`), com a DLQ em destaque quando tem mensagem.
4. **Segurança:** total de eventos bloqueados e contagem por tipo em cada serviço, mais 4xx, 5xx e p95.
5. **Testes rápidos:**
   - *Testar resiliência:* 5 chamadas do `rental-service` ao catálogo com um jogo inexistente (nada é
     criado), para ver o disjuntor abrir e fechar;
   - *Rajada de 30 leituras:* divisão entre réplicas e `429` do rate limit;
   - *Tentar acesso forjado:* `GET /api/rental/metrics` com token falso; mostra o status, o `X-Request-ID`
     e o contador antes/depois. Usa o `rental-service` (instância única) para o antes/depois ler o mesmo
     processo; no catálogo o Nginx alterna as réplicas.

O painel lê `/metrics` com o token do admin logado; sem permissão, mostra o aviso em vez de quebrar.

---

## 7. Implantação na AWS

Ordem dos scripts (uma vez, de uma máquina com AWS CLI de administrador; depois o deploy na EC2):

```bash
./infra/setup_cognito.sh                       # User Pool, App client e grupo admin
ADMIN_EMAIL=<email> ./infra/setup_cognito.sh   # depois de criar a conta no site
./infra/setup_ssm_secrets.sh                   # SecureString em /gamerent/prod
./infra/setup_iam.sh <EC2_INSTANCE_ID>         # política da EC2 (SSM + KMS restritos)
./infra/harden_ec2.sh <EC2_INSTANCE_ID>        # IMDSv2 obrigatório, hop limit 2
./infra/setup_cloudwatch.sh <EC2_INSTANCE_ID> <email>  # alarmes, auto-recover e DLQ (+ SNS)
# na EC2:
sudo bash infra/deploy.sh                      # carrega o SSM, valida CORS e sobe o compose
```

> **[EVIDÊNCIA PENDENTE]** Saída do `deploy.sh` na EC2 e `docker compose ps` com todos os containers
> `healthy`.

---

## 8. Roteiro de coleta de evidências na EC2

| # | Evidência                         | Como coletar                                                                                                   | Salvar em `docs/diagrams/entrega-4/` |
|---|-----------------------------------|----------------------------------------------------------------------------------------------------------------|--------------------------------------|
| 1 | Bateria automatizada              | `python scripts/test_entrega4.py` na EC2; anexar a saída e `reports/entrega4_resilience_security.json`          | `test-entrega4.png`                  |
| 2 | Failover de réplica ao vivo       | `/admin` aberto → `docker stop gamerent-catalog-2` → print → `docker start gamerent-catalog-2` → print          | `failover-1.png`, `failover-2.png`   |
| 3 | Circuit Breaker                   | `docker stop gamerent-catalog-1 gamerent-catalog-2` → "Testar resiliência" → print OPEN → `docker start ...` → esperar 15 s → testar → print CLOSED | `cb-open.png`, `cb-closed.png` |
| 4 | DLQ                               | Rodar a suíte SQS do `test_entrega4.py` ou enviar uma mensagem inválida; print do console SQS e do painel        | `dlq.png`                            |
| 5 | CloudWatch                        | Console → Alarmes (incluindo auto-recover e DLQ) e o e-mail do SNS, se disparar                                 | `cloudwatch.png`                     |
| 6 | Login Cognito                     | Cadastro → código → login → console do User Pool                                                               | `cognito-*.png`                      |
| 7 | Auditoria                         | "Tentar acesso forjado" e `docker logs` filtrando o `X-Request-ID`                                              | `security-audit.png`                 |
| 8 | Rate limit                        | "Rajada de 30 leituras" com `429` e log do Nginx                                                                | `rate-limit.png`                     |
| 9 | Segredos e IMDSv2                 | Console SSM (valores ocultos) e `describe-instances` com `HttpTokens: required`                                 | `ssm.png`, `imdsv2.png`              |

---

## 9. Limitações e pendências conhecidas

- A sonda `ssrf_and_xss_payload_probe` da bateria `test_entrega4.py` passa a ser barrada (`422`) com o
  PR #62 (`SafeStr`, `SafeText`, `SafeHttpsImageUrl`). Até esse merge, só a CSP e o escape do React
  protegem o navegador.
- A checagem anti-SSRF da `image_url` é sintática: formas não canônicas de IP (`https://127.1/`) e DNS que
  aponta para IP privado passam. O impacto é baixo porque o servidor nunca busca a URL (ela só vira
  `<img>` no navegador).
- O teste de derrubada de réplica com Nginx não foi executado em ambiente local (Docker Desktop
  indisponível); a validação ao vivo fica para a EC2 (item 2 da seção 8).
- A bateria `scripts/test_issue_46.py` estoura o tempo no passo 4 quando roda no Windows (conexões
  recusadas demoram ~2,5 s por tentativa); no CI (Linux) e na EC2 roda normalmente.
- Há uma única EC2: falhas de zona de disponibilidade derrubam o front e os serviços. O auto-recover
  cobre falha de hardware; uma segunda instância com balanceador fica como trabalho futuro.

---

## 10. Conclusão

Com a Entrega 4 o GameRent passa a **detectar e contornar falhas** em todas as camadas: o Nginx tira
uma réplica doente do balanceamento sem o usuário perceber, o `rental-service` repete com backoff e
para de insistir quando o catálogo está fora, mensagens que falham vão para a DLQ em vez de sumir, e a
AWS recupera a instância em caso de falha de hardware. Na segurança, o sistema ganhou autenticação real
com Cognito, autorização por grupo e por token de serviço, segredos cifrados com KMS, rate limit e
auditoria rastreável por `X-Request-ID`. O painel `/admin` deixa tudo isso visível ao vivo para a defesa.

---

## 11. Como gerar o PDF

Salve os prints em `docs/diagrams/entrega-4/`, troque cada **[EVIDÊNCIA PENDENTE]** pela imagem
(`![Failover](diagrams/entrega-4/failover-1.png)`) e gere:

```bash
pandoc docs/relatorio-entrega-4.md -s -o docs/relatorio-entrega-4.html --metadata title="GameRent — Entrega 4"
# Abra o HTML no navegador e use "Imprimir → Salvar como PDF" para docs/relatorio-entrega-4.pdf
```

---

## Referências

- TANENBAUM, A. S.; VAN STEEN, M. *Distributed Systems*. 4. ed. — capítulos 8 (Tolerância a Falhas) e
  9 (Segurança).
- NYGARD, M. T. *Release It!* 2. ed. — padrões Circuit Breaker e Timeouts.
- AWS. *Exponential Backoff and Jitter* (Architecture Blog).
- AWS. Documentação do Amazon Cognito, SQS (dead-letter queues), Systems Manager Parameter Store,
  KMS, CloudWatch (EC2 recover) e IMDSv2.
- NGINX. Módulos `ngx_http_upstream_module` e `ngx_http_limit_req_module`.
