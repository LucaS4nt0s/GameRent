# Infraestrutura — Entrega 3

## Ambiente local (Docker)

```bash
docker compose up -d --build
python scripts/test_issue_3.py
```

| Serviço             | Porta host | Papel                                                           |
|---------------------|-----------:|-----------------------------------------------------------------|
| `dynamodb-local`    |       8000 | Amazon DynamoDB em container (`-sharedDb -inMemory`), só em 127.0.0.1 |
| `catalog-service`   |       8001 | Réplica 1 do catálogo (`INSTANCE_ID=catalog-1`)                 |
| `catalog-service-2` |       8003 | Réplica 2 do catálogo (`INSTANCE_ID=catalog-2`), mesma tabela   |
| `rental-service`    |       8002 | Orquestrador de locações                                        |
| `frontend`          |       8080 | Interface web                                                   |

Variáveis de ambiente injetadas nos serviços: `AWS_REGION=sa-east-1`, `DYNAMODB_ENDPOINT_URL`,
`INSTANCE_ID`, `GAMES_TABLE_NAME`, `RENTALS_TABLE_NAME`.

O `rental-service` fala só com a réplica 1 (`catalog-service`). A réplica 2 lê a mesma tabela, mas
ainda não entra no balanceamento: `PATCH /status` e a geração de IDs usam o estado em memória de cada
réplica até a exclusão mútua no DynamoDB (#4/#7). Depois disso, basta dar à réplica 2 o alias
`catalog-service` para o Docker DNS distribuir as chamadas entre as duas.

Na AWS, o nome simbólico `catalog.gamerent.internal` vem do Route 53 (issue #5), não do Docker.

> O `dynamodb-local` roda em memória: os dados somem ao recriar o container.

## AWS (sa-east-1)

### 1. IAM Role da EC2

```bash
./infra/setup_iam.sh <EC2_INSTANCE_ID>
```

Cria a role `GameRentEC2Role` com a política [`iam/gamerent-ec2-policy.json`](iam/gamerent-ec2-policy.json)
(`dynamodb:*` nas tabelas `gamerent_*`; no Route 53, criar e ler zonas e alterar só registros `*.gamerent.internal`; no Cloud Map, só leitura e descoberta), cria o Instance Profile e
o associa à instância. Nenhuma chave de acesso fica na EC2: o boto3 usa as credenciais temporárias da role.

Validação dentro da EC2:

```bash
aws sts get-caller-identity
aws dynamodb list-tables --region sa-east-1
```

### 2. Subir os serviços contra o DynamoDB gerenciado

O [`user_data_ec2.sh`](user_data_ec2.sh) instala Docker/Compose v2 e AWS CLI, clona o repositório e roda:

```bash
docker compose -f docker-compose.yml -f docker-compose.aws.yml up -d --build
```

O override [`docker-compose.aws.yml`](../docker-compose.aws.yml) zera `DYNAMODB_ENDPOINT_URL` e liga
`USE_DYNAMODB=true`, então os serviços passam a usar o DynamoDB real em `sa-east-1`.

### 3. Token de administrador

A liberação forçada de um jogo (`POST /games/{id}/release?force=true`) ignora a locação ativa, então na
EC2 ela deve ficar protegida. Defina `ADMIN_TOKEN` antes de subir a stack:

```bash
export ADMIN_TOKEN=$(openssl rand -hex 16)
docker compose -f docker-compose.yml -f docker-compose.aws.yml up -d --build
```

Com o token definido, a chamada exige o header `X-Admin-Token`. Os scripts de teste o enviam
automaticamente quando `ADMIN_TOKEN` está no ambiente.

Na AWS (DynamoDB gerenciado, sem `DYNAMODB_ENDPOINT_URL`), se `ADMIN_TOKEN` não estiver definido a
liberação forçada é **recusada com 403**. No desenvolvimento local com DynamoDB Local ela continua
aberta para não quebrar os testes, e o catálogo registra um aviso no log.

### 4. Login com Amazon Cognito e regras de acesso

Os dois serviços leem `AUTH_PROVIDER`:

| Valor | Quando usar | Comportamento |
|---|---|---|
| `none` (padrão) | desenvolvimento e testes locais | rotas abertas, como antes; quem chama informa `renter_email`/`owner_id` |
| `cognito` | EC2 / produção | rotas de escrita exigem `Authorization: Bearer <id_token>` do Cognito |

Com `cognito`, o token é validado nos próprios serviços (assinatura RS256 pelas chaves JWKS do pool, emissor,
audiência = App client, `token_use = id` e expiração), e as regras ficam assim:

| Rota | Quem pode |
|---|---|
| `GET /games`, `/games/nearby`, `/games/{id}`, `/health` | qualquer pessoa |
| `POST /games` | usuário logado; o `owner_id` gravado é o `sub` do token |
| `PATCH /games/{id}/status` | dono do anúncio ou admin |
| `POST /rentals` | usuário logado; `renter_email` vem do token (admin pode informar outro, usado no simulador) |
| `GET /rentals`, `GET /rentals/{id}`, `POST /rentals/{id}/return` | o próprio locatário ou admin |
| `GET /discovery` | admin |
| `POST /games/{id}/reserve` e `/release` | só o `rental-service` (`X-Service-Token`) ou admin; bloqueadas no nginx |
| `POST /games/{id}/release?force=true` | admin (grupo `admin` ou `X-Admin-Token`) |

Admin = usuário no grupo `admin` do User Pool. O `docker-compose.aws.yml` liga `AUTH_PROVIDER=cognito` e
**se recusa a subir** sem `COGNITO_USER_POOL_ID`, `COGNITO_CLIENT_ID` e `SERVICE_TOKEN`.

**Login nativo no Jogaí (RF-13).** O site não redireciona para a Hosted UI da AWS: as telas de entrar, criar
conta, confirmar e-mail (código de 6 números), esqueci minha senha e troca de senha temporária chamam direto a
API pública do Cognito (`https://cognito-idp.sa-east-1.amazonaws.com/`, `Content-Type: application/x-amz-json-1.1`)
com o App client público. Por isso não há domínio do Cognito nem URLs de callback para configurar.

| Tela | Ação do Cognito |
|---|---|
| Entrar | `InitiateAuth` (`USER_PASSWORD_AUTH`) → `id_token`, `access_token`, `refresh_token`, `sub`, `cognito:groups` |
| Criar conta | `SignUp` (nome, e-mail, senha com checagem visual dos requisitos) |
| Confirmar e-mail | `ConfirmSignUp` e `ResendConfirmationCode` |
| Esqueci minha senha | `ForgotPassword` e `ConfirmForgotPassword` |
| Primeiro login de conta criada pelo admin | `RespondToAuthChallenge` (`NEW_PASSWORD_REQUIRED`) |
| Renovação silenciosa | `InitiateAuth` (`REFRESH_TOKEN_AUTH`) 2 min antes do `id_token` vencer |
| Sair | `GlobalSignOut` (revoga o `refresh_token`) |

Se a API responder `401`, o front tenta `refreshSession()` uma vez e repete a chamada; se não der, encerra a
sessão e manda para `#/entrar?next=<rota atual>`.

**Criando o User Pool (uma vez, da sua máquina com AWS CLI de administrador):**

```bash
./infra/setup_cognito.sh
ADMIN_EMAIL=voce@exemplo.com ./infra/setup_cognito.sh   # depois de criar a conta no site: vira admin
```

O script é idempotente e cria, em `sa-east-1`:

- User Pool `jogai-gamerent` no plano **Lite** (10.000 usuários ativos/mês grátis), login por e-mail,
  atributos obrigatórios `email` e `name`, senha com 8+ caracteres, maiúscula, minúscula e número;
- confirmação **só por e-mail**, com o remetente padrão do Cognito (sem SES, sem SNS/SMS): custo R$ 0,00;
- App client público `jogai-web`, **sem client secret**, com `ALLOW_USER_PASSWORD_AUTH`,
  `ALLOW_REFRESH_TOKEN_AUTH` e `ALLOW_USER_SRP_AUTH` (`id_token` de 60 min, `refresh_token` de 30 dias);
- grupo `admin`.

**Subindo na EC2:**

```bash
export COGNITO_USER_POOL_ID=sa-east-1_XXXXXXXXX
export COGNITO_CLIENT_ID=xxxxxxxxxxxxxxxxxxxxxxxxxx
export SERVICE_TOKEN=$(openssl rand -hex 32)
export ADMIN_TOKEN=$(openssl rand -hex 16)
export CORS_ORIGINS=https://<seu-dominio>
docker compose -f docker-compose.yml -f docker-compose.aws.yml up -d --build
```

Guarde esses valores fora do repositório (por exemplo, num arquivo `.env` na EC2, que já está no
`.gitignore`). Para validar as regras sem a AWS: `python scripts/test_auth.py`, que gera tokens no formato do
Cognito com uma chave local.

### 5. Mensageria Amazon SQS

O `rental-service` conversa com o `catalog-service` por **Amazon SQS**. A IAM Role permite criar as
filas `gamerent_*`, enviar, receber e apagar mensagens; nenhuma URL ou chave de acesso fica no código.
No ambiente local o `docker-compose.yml` sobe `softwaremill/elasticmq-native` (`sqs-local`); na AWS o
`SQS_ENDPOINT_URL` fica vazio e o boto3 usa a região `sa-east-1` com as credenciais da Instance Profile.
As duas réplicas do catálogo consomem a mesma fila (competing consumers), e a exclusão mútua é garantida
pelas escritas condicionais no DynamoDB.


### 6. CloudFront na frente da EC2 (HTTPS)

A EC2 serve HTTP. O CloudFront dá HTTPS ao site (senha e tokens do login nunca trafegam em texto puro):
o navegador fala HTTPS com o CloudFront, e ele busca o site na EC2 por HTTP.

**Origem (EC2):**

| Campo | Valor |
|---|---|
| Origin domain | DNS público da EC2. Use um **Elastic IP**: sem ele o endereço muda a cada stop/start e o CloudFront passa a dar 504 |
| Protocol | **HTTP only** (a EC2 não tem certificado; "HTTPS only" ou "Match viewer" dá 504) |
| HTTP port | `80`, com `FRONTEND_PORT=80` no `.env` (ou `8080` se mantiver a porta padrão) |

**Security Group da EC2:** libere a porta da origem para a lista de prefixos gerenciada
`com.amazonaws.global.cloudfront.origin-facing`. Se a regra estiver só com "Meu IP", o site abre para quem
criou a regra (acesso direto pelo IP) e dá **504 para todo mundo pelo CloudFront**.

**Comportamentos (behaviors):**

| Caminho | Cache policy | Origin request policy | Métodos |
|---|---|---|---|
| `/api/*` | `CachingDisabled` | `AllViewerExceptHostHeader` (repassa o `Authorization` com o token do Cognito) | GET, HEAD, OPTIONS, PUT, POST, PATCH, DELETE |
| padrão (`*`) | `CachingOptimized` | nenhuma | GET, HEAD |

Viewer protocol policy: *Redirect HTTP to HTTPS*. O nginx já manda `no-cache` no `index.html`, cache longo
em `/assets/` (arquivos com hash) e `no-store` nas respostas da API.

Depois de criar a distribuição, use `https://<id>.cloudfront.net` em `CORS_ORIGINS`. Com o login nativo
(RF-13) o Cognito não precisa de URLs de callback.

**504 Gateway Timeout:** o CloudFront não alcançou a EC2. Confira, nesta ordem: endereço da origem
atualizado, protocolo HTTP only, porta igual à do `FRONTEND_PORT`, Security Group liberando o CloudFront e
`docker compose ps` com tudo `healthy`. Um teste rápido: `curl -I http://<ip-da-ec2>:<porta>/` de fora da AWS.

### 7. Atualizar o deploy

Na primeira vez, o [`user_data_ec2.sh`](user_data_ec2.sh) instala tudo e clona o repositório em
`/opt/gamerent` (branch padrão, `main`). Crie o `.env` a partir de [`.env.example`](../.env.example) e, para
cada nova versão:

```bash
cd /opt/gamerent && sudo bash infra/deploy.sh
```

O script baixa a `main`, reconstrói as imagens, sobe a stack e espera os healthchecks de todos os serviços
(catálogo, locações e front-end). Se algo não ficar saudável em 3 minutos, ele mostra os últimos logs e sai
com erro. Os logs dos containers têm rotação (10 MB × 3 arquivos por serviço).
