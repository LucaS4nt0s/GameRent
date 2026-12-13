# GameRent (Jogaí) — Relatório Técnico Final

**Plataforma distribuída de aluguel de jogos de tabuleiro na AWS**

- **Disciplina:** Sistemas Distribuídos
- **Entrega:** Entrega 5 — Entrega Final (sistema completo)
- **Provedor de nuvem:** Amazon Web Services (AWS) — região `sa-east-1` (São Paulo)
- **Produção:** `https://d3ny5ufkwoh9tp.cloudfront.net`
- **Repositório:** `LucaS4nt0s/GameRent`
- **Data:** 14/12/2026

**Integrantes do grupo**

| Integrante    | Frente principal                                                     |
|---------------|----------------------------------------------------------------------|
| Luca Samuel   | Backend, Coordenação, Consistência e Dados                           |
| Kauan Simão   | Middleware, APIs, Comunicação, Resiliência e Validação E2E           |
| Maria Eduarda | Infraestrutura AWS, Segurança, Front-end e Documentação              |

---

## Resumo executivo

O GameRent, publicado com a marca **Jogaí**, conecta quem tem jogos de tabuleiro parados na estante a
quem quer jogar perto de casa. O locatário busca por cidade, CEP ou GPS, vê só a distância até o jogo
(nunca o endereço de quem anuncia), aluga um ou vários jogos de uma vez e devolve pela própria conta.
O locador anuncia, pausa e acompanha as locações recebidas. O administrador tem um laboratório ao vivo
para demonstrar os mecanismos distribuídos.

O sistema roda na AWS em produção e cobre os **8 blocos** do edital:

| Bloco                          | Como aparece no GameRent                                                                                  |
|--------------------------------|-----------------------------------------------------------------------------------------------------------|
| 1. Arquitetura e Middleware    | Microsserviços (`catalog-service`, `rental-service`) atrás de CloudFront e Nginx, com REST e Amazon SQS    |
| 2. Processos e Virtualização   | EC2 com Docker Compose, duas réplicas do catálogo, workers assíncronos e disputas concorrentes             |
| 3. Comunicação                 | REST síncrono entre serviços (`X-Service-Token`) e mensageria assíncrona por SQS com `correlation_id` e DLQ |
| 4. Coordenação                 | Relógio de Lamport (`X-Lamport-Clock`), exclusão mútua por escrita condicional e Saga orquestrada do carrinho |
| 5. Nomeação                    | URNs `urn:gamerent:...` e descoberta de serviço por DNS (Docker DNS e Route 53 privado)                   |
| 6. Consistência e Replicação   | DynamoDB Multi-AZ, réplicas sem estado e escolha entre leitura forte e eventual                           |
| 7. Tolerância a Falhas         | Failover no Nginx e no S2S, Retry com backoff e jitter, Circuit Breaker, DLQ, compensação da Saga, auto-recover |
| 8. Segurança                   | HTTPS no CloudFront, Cognito (JWT RS256), autorização por grupo e token de serviço, SSM + KMS, rate limit e auditoria |

---

## 1. Introdução

### 1.1. Tema e modelo distribuído

O GameRent funciona como um marketplace de vizinhança, no estilo de um aplicativo de entregas: as
transações são entre pessoas, mas a rede segue o modelo **cliente-servidor com intermediário**. Os
clientes nunca falam diretamente entre si. Duas premissas, definidas já na Entrega 1, justificam o
modelo:

- **Privacidade de geolocalização relativa:** as coordenadas do locador ficam só no servidor. A busca
  devolve apenas a distância calculada (fórmula de Haversine), e o jogo só aparece se o locatário
  estiver dentro do raio que o locador aceita atender.
- **Árbitro único contra reserva dupla:** quando duas pessoas tentam alugar o mesmo exemplar, o servidor
  (apoiado em escrita condicional no banco) decide quem venceu, sem depender de acordo entre clientes.

### 1.2. Evolução por entrega

| Entrega | Foco                                              | Principais resultados                                                                                   |
|---------|---------------------------------------------------|---------------------------------------------------------------------------------------------------------|
| 1       | Desenho arquitetural                              | Tema, arquitetura de alto nível na AWS, quadro de tecnologias e divisão de responsabilidades            |
| 2       | Primeiros módulos e comunicação                   | Dois serviços FastAPI com REST síncrono, geolocalização relativa, `409` em conflito, `503` com o catálogo fora, primeira EC2 |
| 3       | Coordenação, Nomeação, Consistência e Replicação  | Escrita condicional no DynamoDB, Lamport, URNs, Route 53 privado, duas réplicas, leitura forte × eventual, painel `/admin` |
| 4       | Tolerância a Falhas e Segurança                   | Failover, Retry, Circuit Breaker, SQS + DLQ, CloudWatch, Cognito, SSM + KMS, rate limit e auditoria     |
| 5       | Sistema completo                                  | Carrinho com Saga orquestrada e pagamento simulado, cancelamento, devolução pelo locador, avaliações, busca por texto, privacidade de dados, deploy final |

---

## 2. Quadro de seleção de tecnologias

O quadro da Entrega 1 foi revisto ao longo do projeto. A tabela mostra o que foi planejado, o que foi
adotado e o motivo de cada mudança.

| Camada                      | Planejado (Entrega 1)                 | Adotado (Entrega Final)                                              | Justificativa                                                                                                  |
|-----------------------------|---------------------------------------|----------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------|
| Middleware de entrada       | API Gateway + Elastic Load Balancing  | **Amazon CloudFront + Nginx**                                       | CloudFront termina o TLS e é a única origem pública; o Nginx faz balanceamento, failover e rate limit sem custo de ALB |
| Processos e virtualização   | ECS/Fargate ou EC2                    | **EC2 `t3.micro` + Docker Compose**                                 | Mesmo `docker-compose.yml` no laptop, no CI e na AWS; controle total para os testes de falha ao vivo          |
| Comunicação                 | REST/gRPC + SQS/SNS                   | **REST/JSON + Amazon SQS (com DLQ)**                                | REST basta para os contratos; SQS desacopla a reserva com `correlation_id` e não perde mensagem (DLQ)          |
| Coordenação                 | Conditional writes do DynamoDB        | **Conditional writes + relógio de Lamport + Saga orquestrada**      | Exclusão mútua sem coordenador extra; Lamport ordena causalmente; Saga garante tudo-ou-nada no carrinho       |
| Nomeação                    | Cloud Map + Route 53                  | **URNs + Route 53 Private Hosted Zone** (`gamerent.internal`)        | Com uma EC2, a zona privada resolve os nomes; Cloud Map ficaria ocioso                                        |
| Consistência e replicação   | Aurora Multi-AZ ou DynamoDB           | **Amazon DynamoDB on-demand (Multi-AZ)**                            | Escrita condicional atômica por item, `ConsistentRead` por chamada e replicação em 3 AZs sem administrar servidor |
| Tolerância a falhas         | Auto Scaling + CloudWatch             | **Réplicas + failover + Retry + Circuit Breaker + DLQ + CloudWatch auto-recover** | Recuperação em várias camadas cabendo numa instância; Auto Scaling fica como trabalho futuro                 |
| Segurança                   | IAM + Secrets Manager + KMS           | **IAM Role + SSM Parameter Store (SecureString/KMS) + Amazon Cognito** | Parameter Store sem custo para poucos segredos; Cognito entrega cadastro, login e JWT RS256 prontos           |
| Interface                   | Aplicativo e web                      | **SPA React + Vite servida pelo Nginx**                             | Uma interface para locatário, locador e o laboratório do administrador                                        |

---

## 3. Arquitetura final

### 3.1. Visão geral

Todo o tráfego externo entra pelo **CloudFront (HTTPS)** e chega ao **Nginx** na EC2. As portas dos
microsserviços (`8001`, `8002`, `8003`) ficam presas a `127.0.0.1`, sem exposição direta na internet.

![Arquitetura distribuída final na AWS](diagrams/entrega-final/arquitetura-final.png)

```text
Navegador (SPA Jogaí)  ── login nativo ──►  Amazon Cognito (JWT RS256)
  └─▶ CloudFront (HTTPS / TLS 1.2+)
        └─▶ Nginx (failover, rate limit 429, cabeçalhos de segurança, X-Request-ID)
              ├─▶ catalog-1 / catalog-2 (FastAPI :8001 / :8003) ──┐
              └─▶ rental-service (FastAPI :8002)                  ├─▶ DynamoDB (Multi-AZ)
                    · Saga do carrinho                            ├─▶ SQS + DLQ
                    · Circuit Breaker + Retry + failover          ├─▶ SSM Parameter Store (KMS)
                    · REST S2S ou SQS ─────────▶ catálogo         └─▶ CloudWatch + SNS (auto-recover)
```

### 3.2. Componentes

| Componente            | Papel                                                                                                    | Onde está                                              |
|-----------------------|----------------------------------------------------------------------------------------------------------|--------------------------------------------------------|
| Front-end (Jogaí)     | SPA React: busca, carrinho, conta do locatário e do locador, laboratório `/admin`                        | `frontend/src/`                                        |
| Nginx                 | Proxy reverso, balanceamento e failover das réplicas, rate limit, CSP/HSTS, Correlation ID               | `frontend/nginx.conf`, `frontend/nginx/*.conf`         |
| `catalog-service` ×2  | Acervo, busca geográfica e por texto, reserva atômica, avaliações, consumidor SQS                        | `services/catalog-service/src/`                        |
| `rental-service`      | Locações, Saga do carrinho, cancelamento e devolução, cliente resiliente do catálogo                     | `services/rental-service/src/`                         |
| DynamoDB              | `gamerent_games`, `gamerent_rentals`, `gamerent_sagas`, `gamerent_reviews`                               | `services/*/src/database.py`                           |
| SQS                   | `gamerent_catalog_requests`, `gamerent_rental_responses` e a DLQ `gamerent_catalog_dlq`                  | `catalog_client.py`, consumidor no catálogo            |
| Cognito               | Cadastro com código por e-mail, login, renovação, troca de senha e logout global                         | `frontend/src/cognito.js`, `infra/setup_cognito.sh`    |
| Route 53              | Zona privada `gamerent.internal` (`catalog.` e `rental.`)                                                | `infra/setup_route53.sh`                               |
| SSM + KMS             | `SERVICE_TOKEN` e `ADMIN_TOKEN` em `SecureString`                                                        | `infra/setup_ssm_secrets.sh`, `infra/load_ssm_env.sh`  |
| CloudWatch + SNS      | Alarmes de CPU, status check, auto-recover da EC2 e mensagens na DLQ                                     | `infra/setup_cloudwatch.sh`                            |

### 3.3. Fluxos de comunicação

![Fluxos de comunicação — REST/S2S, SQS/DLQ e Cognito](diagrams/entrega-final/fluxos-comunicacao.png)

---

## 4. O produto: fluxos de usuário

| Papel        | O que faz                                                                                                                                                       |
|--------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Visitante    | Escolhe cidade (todos os municípios do IBGE), CEP ou GPS e raio; busca por nome, tema ou categoria; vê a distância e a nota média de cada jogo                |
| Locatário    | Cria conta e entra pelo Cognito; aluga um jogo ou monta um **carrinho** com vários e paga de forma simulada (Pix, crédito ou débito); cancela antes de pegar; devolve; avalia de 1 a 5 estrelas; troca a senha |
| Locador      | Anuncia com foto, preço, local e raio máximo de atendimento; edita, pausa (`MAINTENANCE`) e exclui; acompanha as **locações recebidas** e confirma a devolução |
| Administrador| Laboratório `/admin`: disputa concorrente, service discovery, forte × eventual, acervo técnico, falhas e segurança (Entrega 4) e Saga do carrinho                |

Regras de negócio aplicadas no servidor: ninguém aluga o próprio anúncio (`403`), jogo alugado não pode
ser editado nem excluído (`409`), jogo pausado não aparece para terceiros (`404`), a avaliação é única
por locação devolvida, e o nome de quem alugou só aparece para o dono do jogo ou para o administrador.

---

## 5. Implementação dos 8 blocos

### 5.1. Bloco 1 — Arquitetura e Middleware

**Estilo arquitetural.** Microsserviços com responsabilidades separadas: o `catalog-service` é dono do
estado dos jogos e o `rental-service` é dono das locações e orquestra o aluguel. Cada serviço tem sua
própria API, suas próprias tabelas e pode ser escalado ou reiniciado sem derrubar o outro.

**Middleware.**

- **CloudFront** na borda: TLS, cache dos arquivos estáticos e única origem pública da EC2.
- **Nginx** como proxy reverso e balanceador: `/api/catalog/` vai para o *upstream* com as duas
  réplicas e `/api/rental/` para o `rental-service`. Rotas internas de reserva e liberação
  (`/games/*/reserve|release`) ficam bloqueadas para o público (`403`).
- **Amazon SQS** como middleware orientado a mensagens entre os serviços (seção 5.3).

### 5.2. Bloco 2 — Processos e Virtualização

- **Virtualização:** EC2 (`t3.micro`, Ubuntu 24.04, `sa-east-1`) com Docker Compose. O mesmo arquivo
  sobe a stack no laptop (com DynamoDB Local e ElasticMQ), no GitHub Actions e na AWS (com o override
  `docker-compose.aws.yml`, que liga DynamoDB, SQS, Cognito e Route 53 gerenciados).
- **Processos e réplicas:** quatro containers em produção (`frontend`, `catalog-1`, `catalog-2`,
  `rental`), cada um com health check e `restart: unless-stopped`.
- **Concorrência:** os serviços são assíncronos (FastAPI/uvicorn). O consumidor SQS do catálogo roda em
  *thread* própria. A concorrência entre processos é exercitada pelo teste de 10 reservas simultâneas
  (seção 6) e pela disputa cruzada de carrinhos na Saga.
- **Infra como código:** `infra/user_data_ec2.sh`, `infra/deploy.sh` e os scripts `setup_*.sh`
  reproduzem IAM, Route 53, Cognito, SSM e CloudWatch.

### 5.3. Bloco 3 — Comunicação

**Síncrona (REST/JSON).** O `rental-service` chama o catálogo por HTTP em
`POST /games/{id}/reserve`, `/release` e `/reviews`, enviando `X-Service-Token` (autenticação entre
serviços), `X-Lamport-Clock` e `X-Request-ID`. Respostas de negócio (`404`, `409`, `403`) voltam ao
cliente com o mesmo significado.

**Assíncrona (SQS).** Com `USE_SQS=true`, a mesma operação vira uma mensagem em
`gamerent_catalog_requests` com um `correlation_id`. O consumidor do catálogo processa e responde em
`gamerent_rental_responses`; o `rental-service` casa a resposta pelo `correlation_id` e descarta
respostas órfãs ou expiradas com log `[SQS_AUDIT]`. A mensagem só é apagada depois de processada; se
falhar 3 vezes, vai para a DLQ (seção 5.7).

| Operação                     | REST                              | SQS (ação)    |
|------------------------------|-----------------------------------|---------------|
| Reservar jogo                | `POST /games/{id}/reserve`        | `reserve`     |
| Liberar jogo                 | `POST /games/{id}/release`        | `release`     |
| Consultar jogo               | `GET /games/{id}`                 | `get_game`    |
| Registrar avaliação          | `POST /games/{id}/reviews`        | `add_review`  |

### 5.4. Bloco 4 — Coordenação

**Exclusão mútua por escrita condicional.** Em vez de um algoritmo com troca de mensagens
(centralizado, Ricart–Agrawala ou anel), o DynamoDB atua como árbitro com *compare-and-set* atômico por
item:

```text
UpdateItem gamerent_games
  ConditionExpression: attribute_exists(id) AND #status = :available
  UpdateExpression:    SET #status = :rented, current_rental_id = :rental_id,
                           lamport_clock = :clock, version = version + :one
```

Se a condição falha, o catálogo responde `409 Conflict`. Edições e mudanças de status usam o mesmo
princípio com controle otimista por `version`.

**Relógio lógico de Lamport.** Cada nó mantém `L`: `L = L + 1` ao enviar, `L = max(L, L_msg) + 1` ao
receber, propagado em `X-Lamport-Clock` e gravado em cada item (`lamport_clock`). Isso registra a
relação *happens-before* entre `rental-service` e as réplicas do catálogo.

**Saga orquestrada do carrinho (Entrega Final).** Alugar vários jogos de uma vez é uma transação
distribuída: cada jogo é um item diferente no catálogo. O `rental-service` orquestra
`POST /rentals/checkout`:

1. **Idempotência:** `idempotency_key` por usuário; reenviar o mesmo pedido devolve o resultado anterior.
2. **Ordenação determinística:** os itens são reservados por `game_id` crescente. Dois carrinhos
   `[A, B]` e `[B, A]` disputam na mesma ordem, o que evita espera circular (deadlock/livelock).
3. **Reservas:** uma escrita condicional por jogo, cada passo com seu Lamport.
4. **Pagamento simulado:** Pix, crédito ou débito; o administrador pode forçar a recusa (`402`) para
   demonstração.
5. **Compensação:** se uma reserva ou o pagamento falham, os jogos já reservados são liberados **em
   ordem reversa**, e cada compensação é registrada (`COMPENSATED` ou `COMPENSATION_FAILED`).
6. **Persistência:** a Saga completa (etapas, Lamport, resultado) fica em `gamerent_sagas` e pode ser
   consultada em `GET /rentals/sagas/{saga_id}`.

```text
reserva #2 ok (L 91) → reserva #5 ok (L 94) → reserva #101 409 (L 97)
   → compensação #5 liberado (L 100) → compensação #2 liberado (L 103)   ⇒ HTTP 409, COMPENSATED
```

### 5.5. Bloco 5 — Nomeação

**URNs independentes de localização** (`services/*/src/naming.py`):

| Recurso | Formato                                          | Exemplo                                     |
|---------|--------------------------------------------------|---------------------------------------------|
| Nó      | `urn:gamerent:node:{serviço}:{instância}`        | `urn:gamerent:node:catalog-service:catalog-2` |
| Jogo    | `urn:gamerent:game:{região}:{id}`                | `urn:gamerent:game:sa-east-1:1`             |
| Locação | `urn:gamerent:rental:{uuid_v4}`                  | `urn:gamerent:rental:4db0ddd6-...`          |
| Locador | `urn:gamerent:owner:{owner_id}`                  | `urn:gamerent:owner:locador-001`            |

**Descoberta por DNS.** O `rental-service` encontra o catálogo por nome, nunca por IP fixo:
`catalog-service` no Docker DNS e `catalog.gamerent.internal` na zona privada do Route 53 na AWS. O
`GET /discovery` de cada serviço mostra URN, instância, nome resolvido e IPs, e o painel `/admin`
exibe isso ao vivo.

![Route 53 — zona privada gamerent.internal](diagrams/entrega-3/05-route53-gamerent-internal.webp)

### 5.6. Bloco 6 — Consistência e Replicação

- **Replicação de dados:** o DynamoDB replica cada tabela em três zonas de disponibilidade da região,
  com confirmação por quórum. As tabelas mostram "0 regiões de replicação" no console porque não usamos
  Global Tables (replicação entre regiões).
- **Réplicas de processamento:** `catalog-1` e `catalog-2` não guardam estado próprio; leem e escrevem
  no mesmo armazenamento replicado. `served_by_node` mostra qual réplica respondeu.
- **Modelos de consistência:** o cliente escolhe `consistency=strong` (`ConsistentRead=True`, lê a última
  escrita confirmada, custa o dobro) ou `eventual` (pode ler valor antigo, mais barata). Pelo **PACELC**,
  sem partição há troca entre latência e consistência; a Saga, as reservas e a idempotência usam leitura
  forte.
- **Fonte da verdade:** na Entrega Final o `rental-service` passou a ler o DynamoDB antes do cache em
  memória e a gravar no banco antes de atualizar o cache, eliminando divergência entre processos.

![Tabelas no DynamoDB](diagrams/entrega-3/07a-dynamodb-tabelas.png)

### 5.7. Bloco 7 — Tolerância a Falhas

| Falha                                  | Detecção                                            | Recuperação                                                                         |
|----------------------------------------|-----------------------------------------------------|-------------------------------------------------------------------------------------|
| Réplica do catálogo parada             | `max_fails=2 fail_timeout=10s` no Nginx              | `proxy_next_upstream` refaz na outra réplica: o usuário não vê `502`                |
| Catálogo lento ou fora (S2S)           | Timeout e falhas transitórias contadas              | Retry com backoff exponencial e *full jitter* (3 tentativas), failover entre URLs   |
| Catálogo fora por muito tempo          | Circuit Breaker: 3 falhas seguidas                  | `OPEN` responde `503` na hora (*fail fast*); após 15 s `HALF_OPEN` testa e fecha    |
| Mensagem SQS com erro                  | Contagem de recebimentos                            | Reentrega; após 3 recebimentos vai para `gamerent_catalog_dlq` com alarme           |
| Falha no meio do carrinho              | Erro em reserva ou pagamento na Saga                | Compensação em ordem reversa; nenhum jogo fica preso e nada é cobrado               |
| Processo travado                       | Health check do container                           | `restart: unless-stopped` reinicia                                                  |
| Falha de hardware da EC2               | `StatusCheckFailed_System` no CloudWatch            | `ec2:recover` move a instância mantendo IP e volumes; aviso por SNS                  |

Erros de negócio (`404`, `409`, `403`, `422`) não são repetidos e contam como sucesso para o disjuntor,
porque mostram que o catálogo está respondendo.

### 5.8. Bloco 8 — Segurança

| Camada            | Mecanismo                                                                                                                                  |
|-------------------|--------------------------------------------------------------------------------------------------------------------------------------------|
| Canal             | HTTPS no CloudFront (TLS 1.2+), HSTS; login direto no endpoint HTTPS do Cognito (a senha não passa pelos servidores do Jogaí)             |
| Autenticação      | Amazon Cognito: cadastro com código por e-mail, `USER_PASSWORD_AUTH`, renovação silenciosa (`REFRESH_TOKEN_AUTH`), troca de senha (`ChangePassword`) e `GlobalSignOut`; serviços validam o JWT RS256 com JWKS |
| Autorização       | Dono do recurso pelo `sub` do token; grupo `admin` para `/admin` e `/metrics`; `X-Service-Token` entre serviços (comparação em tempo constante) |
| Segredos          | `SERVICE_TOKEN` e `ADMIN_TOKEN` em `SecureString` (KMS) no SSM; política IAM restrita a `/gamerent/prod*` e `kms:ViaService`               |
| Privacidade       | Coordenadas nunca saem do servidor; `current_rental_id` e nome do locatário só para o dono do jogo ou admin; e-mail fora das avaliações    |
| Abuso             | Rate limit por IP real (10 r/s; escrita 2 r/s) com `429`; `limit_conn`; corpo máximo de 64 KB                                              |
| Entrada           | Pydantic com tipos e limites; `SafeStr`/`SafeText` recusam HTML, `javascript:` e operadores NoSQL; URL de imagem só `https://` pública   |
| Infraestrutura    | Backends só em `127.0.0.1`; IMDSv2 obrigatório; IAM Role sem chave de acesso na máquina; `CORS_ORIGINS` sem curinga                       |
| Auditoria         | Todo `401`, `403` e `429` gera `[SECURITY_AUDIT]` com `X-Request-ID`, sem token ou senha, e incrementa `/metrics`                          |

---

## 6. Testes e resultados obtidos

### 6.1. Testes automatizados

O GitHub Actions roda a cada push três jobs: **Front-end (build)**, **Serviços (testes)** e
**Docker Compose (config)**. O job de serviços executa `test_auth.py` (regras de acesso com Cognito
simulado), a bateria da Entrega 3 e a bateria da Entrega 4. Cada issue também tem seu script em
`scripts/test_issue_<N>.py`.

| Suíte                          | O que verifica                                                                                     | Resultado |
|--------------------------------|----------------------------------------------------------------------------------------------------|-----------|
| `test_entrega3.py`             | Cadastro com URN e sem GPS, 10 reservas simultâneas, Lamport, devolução e nova locação, forte × eventual | Passou (local e AWS) |
| `test_entrega4.py`             | Failover entre réplicas, DLQ após 3 recebimentos, anti-ataque, ciclo do Circuit Breaker, métricas | Passou    |
| `test_issue_77.py`             | Saga com sucesso, rollback por `409` e `402`, idempotência, concorrência cruzada, cancelamento, devolução pelo locador, avaliações, busca, privacidade | 39/39 verificações |
| Build do front-end             | `npm run build` com todas as telas                                                                 | Passou    |

### 6.2. Coordenação: exclusão mútua e Lamport

Dez `POST /rentals` simultâneos para o mesmo jogo, pelo CloudFront de produção: **1 × 201 Created e
9 × 409 Conflict**, com o relógio de Lamport indo de 50 a 219. Entre as duas réplicas do catálogo, no
ambiente Docker, o resultado foi **1 × 200 e 9 × 409**.

![Disputa concorrente no laboratório](diagrams/entrega-3/09a-admin-disputa-concorrente.png)

Na EC2, uma locação feita pelo site e devolvida gera a cadeia **47 → 48 → 49 → 58 → 59**, alternando
entre `rental-service` e catálogo:

![Lamport crescendo nos logs da EC2](diagrams/entrega-3/04b-lamport-logs-ec2.png)

### 6.3. Saga do carrinho

Validação pelo front-end contra o backend da Entrega Final:

| Cenário                                  | Resultado                                                                                           |
|------------------------------------------|-----------------------------------------------------------------------------------------------------|
| Carrinho com 3 jogos, um já alugado      | `409`; os dois jogos reservados antes foram liberados; o jogo indisponível saiu do carrinho          |
| Nova tentativa com os 2 jogos restantes  | `201`; duas locações criadas (R$ 80,00 no Pix) e redirecionamento para *Minhas locações*            |
| Laboratório, cenário "Conflito 409"      | Reservas em ordem `#2 → #5 → #101`, `409` no `#101`, compensação `#5 → #2`, Lamport 91 → 103         |
| Idempotência e concorrência cruzada      | Verificadas em `test_issue_77.py`                                                                    |

### 6.4. Consistência: forte × eventual

Latência de leitura medida no serviço (`X-DB-Read-Latency-Ms`), 20 leituras alternadas por modo:

| Ambiente             | Modo     | Média (ms) | p95 (ms) |
|----------------------|----------|-----------:|---------:|
| EC2 (via CloudFront) | strong   |       5,30 |     8,79 |
| EC2 (via CloudFront) | eventual |       4,97 |     7,73 |
| Docker local         | strong   |      18,11 |    78,58 |
| Docker local         | eventual |      15,51 |    65,64 |

A leitura eventual foi sempre um pouco mais rápida, como o PACELC prevê. A diferença é pequena porque o
`Scan` lê poucos itens e o banco está na mesma região.

### 6.5. Tolerância a falhas

| Teste                                | Resultado                                                                                           |
|--------------------------------------|-----------------------------------------------------------------------------------------------------|
| Catálogo no ar                       | 5 × `404` (~550 ms), disjuntor `CLOSED`                                                             |
| Catálogo parado                      | 3 × `503` com retry (~8 s) e depois `503` em ~11 ms: disjuntor `OPEN`                              |
| Catálogo de volta, após 15 s         | `404`: `HALF_OPEN` → `CLOSED`                                                                       |
| Mensagem envenenada no SQS           | Chegou à `gamerent_catalog_dlq` depois de 3 recebimentos                                            |
| Fail fast do disjuntor (CI)          | `503` em 2,5 ms                                                                                     |
| Réplica parada no Nginx              | Requisições seguiram pela outra réplica, sem `502`                                                  |

### 6.6. Segurança

| Teste                                         | Resultado                                                         |
|-----------------------------------------------|-------------------------------------------------------------------|
| `/metrics` sem login e com token forjado      | `401`, com `X-Request-ID` registrado em `[SECURITY_AUDIT]`        |
| `/metrics` com cliente comum × admin          | `403` × `200`                                                     |
| Token de serviço inválido                     | `403`                                                             |
| URL de imagem maliciosa e injeção NoSQL       | `422`                                                             |
| Rajada de 30 leituras simultâneas             | 23 × `200` e 7 × `429`                                            |
| EC2                                           | IMDSv2 obrigatório (hop limit 2) e Instance Profile próprio        |

---

## 7. Evidências de produção (Entrega Final)

Prints coletados na AWS depois do deploy final da `main` (issue #75), em
`docs/diagrams/entrega-final/`:

| Evidência                                                         | Arquivo                                   |
|-------------------------------------------------------------------|-------------------------------------------|
| Saída do `infra/deploy.sh` e `docker compose ps` na EC2           | `ef-01-deploy-e-compose-ps.png`           |
| Login no Cognito (tela de entrada e conta logada)                 | `ef-02-cognito-cadastro-login.png`        |
| Carrinho e Saga em produção                                       | `ef-03-carrinho-saga.png`                 |
| SSM Parameter Store (`/gamerent/prod/*` como `SecureString`)      | `ef-04-ssm-parameter-store.png`           |
| Alarmes do CloudWatch (CPU, status check, auto-recover e DLQ)     | `ef-05-cloudwatch-alarmes.png`            |
| Distribuição do CloudFront                                        | `ef-06-cloudfront.png`                    |

**Deploy final da `main`.** Em 13/12/2026 o commit `6c1d432` (merge do PR #86, `dev` → `main`) foi
publicado na EC2 com `infra/deploy.sh`, executado pelo SSM Run Command, sem abrir SSH. Antes, o
`infra/setup_iam.sh` aplicou na role da instância a permissão `sqs:SetQueueAttributes` (#78). Os cinco
containers da aplicação sobem saudáveis, com os backends publicados só em `127.0.0.1`, e o health pelo
Nginx alterna entre `catalog-1` e `catalog-2`:

![Deploy da main e docker compose ps na EC2](diagrams/entrega-final/ef-01-deploy-e-compose-ps.png)

**Login no Cognito.** A senha vai direto do navegador para o Amazon Cognito (API nativa, sem Hosted
UI); o site só guarda o `id_token`, que os serviços validam por JWKS. À esquerda, a tela de entrada; à
direita, a conta de demonstração logada (e-mail ocultado no print):

![Login no Cognito em produção](diagrams/entrega-final/ef-02-cognito-cadastro-login.png)

**Carrinho e Saga em produção.** Pedido com Codenames e Splendor (2 dias cada, Pix simulado): a Saga
`7ca9ef27-…` reservou os dois jogos no catálogo via SQS, em ordem crescente de `game_id`, e respondeu
`201` com 2 locações e total de R$ 46,00. No log do `rental-service`:
`[SAGA=7ca9ef27-129a-5cb8-bca8-8747473361c5] Checkout concluído com 2 locação(ões), total=R$ 46.00`.

![Carrinho e Saga concluída em produção](diagrams/entrega-final/ef-03-carrinho-saga.png)

**O que o teste em produção revelou.** Duas situações que não apareciam no ambiente local:

- **Conta criada pelo admin ficava sem token.** No primeiro login com senha temporária o Cognito
  devolve o desafio `NEW_PASSWORD_REQUIRED`, e o front guardava o `Session` desse desafio como se
  fosse a sessão do usuário: o topo mostrava a pessoa logada, mas sem `id_token`, e o carrinho
  recebia `401`. Corrigido no PR #87 (a sessão só é aplicada sem desafio).
- **Primeiro checkout levou 20 s.** A tabela `gamerent_sagas` não existia na AWS e o `rental-service`
  a criou no primeiro checkout, esperando de forma síncrona até ela ficar ativa. Os checkouts seguintes
  não pagam esse custo; o ideal é criar a tabela no provisionamento, junto com as outras.

**Segredos no SSM Parameter Store.** `ADMIN_TOKEN` e `SERVICE_TOKEN` como `SecureString` (KMS); os IDs
do Cognito ficam como `String` por serem públicos. O console mostra só nomes e tipos:

![SSM Parameter Store — /gamerent/prod](diagrams/entrega-final/ef-04-ssm-parameter-store.png)

**Alarmes do CloudWatch** criados com `infra/setup_cloudwatch.sh` em 13/12/2026: CPU alta, status
check, auto-recover da EC2 e mensagens na DLQ, todos em `OK` e com aviso por e-mail pelo tópico SNS
`gamerent-alertas`:

![CloudWatch — alarmes do GameRent](diagrams/entrega-final/ef-05-cloudwatch-alarmes.png)

**CloudFront.** Distribuição `d3ny5ufkwoh9tp.cloudfront.net` habilitada, com origem na EC2 (Nginx na
porta 8080). Em 13/12/2026 encontramos a distribuição desligada e apontando para um IP antigo: um
reinício da EC2 em 07/12 tinha trocado o IP público. A correção foi associar um **IP elástico** à
instância e reapontar a origem do CloudFront para ele, de modo que novos reinícios não mudam mais o
endereço:

![CloudFront — distribuição do Jogaí](diagrams/entrega-final/ef-06-cloudfront.png)

As evidências de nomeação, IAM e DynamoDB da Entrega 3 continuam válidas e estão em
`docs/diagrams/entrega-3/`.

---

## 8. Limitações e trabalhos futuros

- **Instância única:** uma falha de zona de disponibilidade derruba o sistema. O próximo passo é um
  Auto Scaling Group com duas instâncias atrás de um balanceador.
- **Relógio de Lamport em memória:** recomeça a cada deploy. A ordem causal vale dentro de cada
  execução e o valor gravado em cada item fica como registro.
- **Lamport não detecta concorrência:** para isso seriam necessários relógios vetoriais.
- **Saga sem registro inicial:** a Saga é gravada ao fim; uma queda no meio da fase de reservas pode
  deixar jogos reservados sem registro. Gravar a Saga como `STARTED` antes das reservas resolve.
- **Backup:** as tabelas não têm *Point-in-Time Recovery*; a replicação Multi-AZ protege contra falha
  de hardware, não contra exclusão indevida.
- **Pagamento simulado:** não há integração com provedor de pagamento real.

---

## 9. Conclusão

O GameRent saiu de dois serviços com estado em memória (Entrega 2) para um sistema distribuído em
produção na AWS que cobre os 8 blocos da disciplina. A reserva de um exemplar é decidida por escrita
condicional atômica, a compra de vários jogos é uma Saga com compensação, os eventos carregam relógio
de Lamport, recursos e nós têm nomes estáveis, o cliente escolhe a consistência que precisa, falhas são
detectadas e contornadas em cada camada, e o acesso é autenticado, autorizado e auditado.

**Lições aprendidas**

- **Configuração por ambiente precisa ser explícita.** Subir a EC2 sem o override
  `docker-compose.aws.yml` deixou os serviços no banco local e sem Cognito; o painel de discovery
  mostrou a diferença.
- **Credenciais de desenvolvimento não podem vazar para a nuvem.** Chaves `local`/`local` passadas sem
  endpoint local sobrepunham a IAM Role e todo aluguel falhava no SQS.
- **Transação distribuída pede compensação, não trava global.** A Saga com ordem determinística
  resolveu o carrinho sem bloquear o catálogo inteiro.
- **Observabilidade é parte da defesa.** `X-Request-ID`, `[LAMPORT=n]`, `[SECURITY_AUDIT]` e o painel
  `/admin` tornaram visível o que acontece entre os nós.

---

## Referências

- TANENBAUM, A. S.; VAN STEEN, M. *Distributed Systems*. 4. ed., 2023.
- LAMPORT, L. Time, Clocks, and the Ordering of Events in a Distributed System. *Communications of the
  ACM*, 21(7), 1978.
- GARCIA-MOLINA, H.; SALEM, K. Sagas. *ACM SIGMOD*, 1987.
- ABADI, D. Consistency Tradeoffs in Modern Distributed Database System Design. *IEEE Computer*,
  45(2), 2012.
- ELHEMALI, M. et al. Amazon DynamoDB: A Scalable, Predictably Performant, and Fully Managed NoSQL
  Database Service. *USENIX ATC*, 2022.
- NYGARD, M. T. *Release It!* 2. ed., 2018.
- AWS. Documentação de DynamoDB, SQS, Route 53, Cognito, Systems Manager Parameter Store, KMS,
  CloudWatch, CloudFront e EC2 (IMDSv2); *Exponential Backoff and Jitter* (Architecture Blog).
- Relatórios das Entregas 1 a 4 do GameRent (`docs/`).
