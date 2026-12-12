# GameRent (Jogaí) — Plataforma Distribuída de Aluguel de Jogos de Tabuleiro

Trabalho Prático da disciplina de **Sistemas Distribuídos** — Sistema completo em produção na **Amazon Web Services (AWS — `sa-east-1`)**, cobrindo os **8 blocos de requisitos técnicos** do edital.

## 👥 Integrantes do Grupo
* **Luca Samuel** — Backend, Coordenação, Consistência, Dados & Integração
* **Kauan Simão** — Middleware, APIs, Comunicação, Resiliência & Validação E2E
* **Maria Eduarda** — Infraestrutura, Nuvem AWS, Segurança, Front-end & Documentação

---

## 🧩 Mapeamento dos 8 Blocos de Sistemas Distribuídos

| Bloco | Requisito Técnico | Implementação no GameRent (Jogaí) |
| :--- | :--- | :--- |
| **1. Arquitetura** | Estilo arquitetural + Middleware | Microsserviços (`catalog-service`, `rental-service`), Nginx Reverse Proxy/Load Balancer, Amazon CloudFront e Amazon SQS. |
| **2. Processos e Virtualização** | Containers/Nuvem + Concorrência | AWS EC2 (`sa-east-1`), Docker Compose multi-réplica (`catalog-1`, `catalog-2`, `rental-1`), workers assíncronos e disputas concorrentes. |
| **3. Comunicação** | RPC/REST + Mensageria | Comunicação síncrona REST/HTTP S2S (`X-Service-Token`) + mensageria assíncrona via Amazon SQS (`gamerent_catalog_requests`, `gamerent_rental_responses` e DLQ). |
| **4. Coordenação** | Relógios lógicos + Exclusão mútua | Relógio lógico de **Lamport** propagado via `X-Lamport-Clock` + exclusão mútua via escrita condicional otimista (`ConditionExpression`) no DynamoDB. |
| **5. Nomeação** | Esquema de nomes e serviços | URNs padronizadas (`urn:gamerent:game:...`, `urn:gamerent:rental:...`) + Service Discovery via Amazon Route 53 (`catalog.gamerent.internal`) / DNS interno do Docker. |
| **6. Consistência e Replicação** | Replicação + Modelos de consistência | Amazon DynamoDB Multi-AZ + réplicas stateless do catálogo (`catalog-1` e `catalog-2`) + comparativo entre leitura forte (`ConsistentRead=True`) e eventual. |
| **7. Tolerância a Falhas** | Detecção e recuperação automática | Failover automático no Nginx (`max_fails=2`, zero `502`), Circuit Breaker (`CLOSED/OPEN/HALF_OPEN`), Retry com Backoff+Jitter, SQS DLQ (`maxReceiveCount=3`) e CloudWatch Auto-Recover. |
| **8. Segurança** | Criptografia + Autenticação/Autorização | HTTPS/TLS 1.2+ via CloudFront, login nativo Amazon Cognito (JWT RS256 JWKS + Refresh Token), `X-Service-Token`, AWS SSM Parameter Store (KMS), Rate Limiting (`429`), hardening e logs `[SECURITY_AUDIT]`. |

---

## 🏗️ Arquitetura Final na AWS

Todo o tráfego externo entra exclusivamente via **Amazon CloudFront (HTTPS)** para o **Nginx (porta 80)**. As portas internas dos microsserviços (`8001`, `8002`, `8003`) ficam restritas a `127.0.0.1` na EC2, sem exposição direta na internet.

```text
Cliente (SPA Jogaí)
  └─▶ CloudFront (HTTPS / TLS 1.2+)
        └─▶ Nginx Reverse Proxy (Failover + Rate Limit 429)
              ├─▶ catalog-1 / catalog-2 (FastAPI :8001 / :8003) ──┐
              └─▶ rental-service (FastAPI :8002, CB + Retry) ─────┼─▶ DynamoDB (Multi-AZ)
                                                                  ├─▶ SQS + DLQ
                                                                  ├─▶ Cognito (JWT RS256)
                                                                  ├─▶ SSM Parameter Store (KMS)
                                                                  └─▶ CloudWatch (Auto-Recover)
```

![Arquitetura Distribuída Final na AWS](docs/diagrams/entrega-final/arquitetura-final.png)

### Fluxos de Comunicação, Resiliência e Autenticação

![Fluxos de Comunicação — REST/S2S, SQS/DLQ e Cognito](docs/diagrams/entrega-final/fluxos-comunicacao.png)

---

## 🚀 Como Executar Localmente

### Pré-requisitos
* Docker e Docker Compose instalados.
* Python 3.11+ (para executar os scripts de teste automatizado).

### Subir a stack completa (DynamoDB Local + ElasticMQ/SQS + 2 Réplicas + Front-end)
```bash
docker compose up --build
```

Serviços locais (vinculados a `127.0.0.1`):
* **Front-end (Jogaí) + Nginx Proxy:** `http://localhost:8080`
* **Catálogo — réplica 1 (`catalog-1`):** `http://localhost:8001` (Swagger: `/docs`)
* **Catálogo — réplica 2 (`catalog-2`):** `http://localhost:8003`
* **Reservas (`rental-1`):** `http://localhost:8002` (Swagger: `/docs`)
* **DynamoDB Local:** `http://localhost:8000`
* **SQS Local (ElasticMQ):** `http://localhost:9324`

### Front-end (Jogaí) e Autenticação
O front-end em `frontend/` (React + Vite) oferece:
* **Início (`#/`):** busca por geolocalização (GPS) ou cidade e vitrine de jogos.
* **Minha Conta (`#/conta`, `#/conta/jogos`, `#/conta/dados`):** gestão de locações, anúncios e perfil.
* **Área Administrativa (`#/admin`):** Laboratório de Sistemas Distribuídos (disputa concorrente, service discovery, leitura forte × eventual e auditoria de URN/Lamport/versão).

| Variável | Uso |
| :--- | :--- |
| `VITE_AUTH_PROVIDER` | `local` (padrão local sem senha) ou `cognito` (forçado em produção no `docker-compose.aws.yml`) |
| `VITE_COGNITO_REGION` | Região do User Pool (`sa-east-1`) |
| `VITE_COGNITO_CLIENT_ID` | App client público do Cognito (`USER_PASSWORD_AUTH` + `REFRESH_TOKEN_AUTH`) |

---

## ☁️ Deploy na AWS (Produção)

A implantação na EC2 (`sa-east-1`) usa `docker-compose.yml` + `docker-compose.aws.yml` com credenciais via **IAM Role (Instance Profile)** e segredos carregados do **AWS SSM Parameter Store (SecureString/KMS)**:

```bash
# Na instância EC2, na raiz do repositório:
bash infra/deploy.sh
```

O script `infra/deploy.sh` carrega os parâmetros do SSM (`infra/load_ssm_env.sh`), valida `CORS_ORIGINS` (recusando curinga `*`), garante `BACKEND_BIND_IP=127.0.0.1` e sobe a stack com `docker compose -f docker-compose.yml -f docker-compose.aws.yml up -d --build`.

Consulte o passo a passo completo de provisionamento (IAM, Route 53, Cognito, SSM, CloudFront e CloudWatch) em [`infra/README.md`](infra/README.md).

---

## 🧪 Suíte de Testes Automatizados

Com a stack em execução, execute os testes em `scripts/`:

```bash
# Suítes consolidadas de integração e resiliência
python scripts/test_entrega3.py
python scripts/test_entrega4.py

# Testes específicos (comunicação, SQS, autenticação, concorrência e segurança)
python scripts/test_communication.py
python scripts/test_sqs_communication.py
python scripts/test_auth.py
```

Todos os scripts de validação por issue (`scripts/test_issue_*.py`) também podem ser executados individualmente com `python scripts/test_issue_<N>.py`.

---

## 📚 Documentação e Links Úteis

* **Diagrama de Arquitetura Final:** [`docs/diagrams/entrega-final/arquitetura-final.png`](docs/diagrams/entrega-final/arquitetura-final.png)
* **Diagrama de Fluxos de Comunicação:** [`docs/diagrams/entrega-final/fluxos-comunicacao.png`](docs/diagrams/entrega-final/fluxos-comunicacao.png)
* **Guia de Infraestrutura & Segurança AWS:** [`infra/README.md`](infra/README.md)
* **Service Discovery (Route 53):** [`infra/SERVICE_DISCOVERY.md`](infra/SERVICE_DISCOVERY.md)
* **Relatório Técnico Final (PDF):** [`docs/relatorio-final.pdf`](docs/relatorio-final.pdf)
