# GameRent (Jogaí) — Roteiro da Apresentação Final

- **Data da defesa:** 14/12/2026
- **Duração-alvo:** 20 minutos de apresentação + perguntas
- **Site em produção:** `https://d3ny5ufkwoh9tp.cloudfront.net`
- **Apoio:** [`relatorio-final.md`](relatorio-final.md), diagramas em `diagrams/entrega-final/`,
  runbook do teste de caos em `runbook-caos-ao-vivo.md` (EF-04)

## Divisão geral

| Tempo        | Quem          | Parte                                                                 | Blocos      |
|--------------|---------------|-----------------------------------------------------------------------|-------------|
| 0:00 – 2:00  | Maria Eduarda | Abertura, problema e produto                                          | —           |
| 2:00 – 5:00  | Maria Eduarda | Arquitetura na AWS e virtualização                                    | 1, 2        |
| 5:00 – 8:00  | Kauan         | Comunicação REST e SQS                                                | 3           |
| 8:00 – 12:00 | Luca          | Coordenação, Saga do carrinho, nomeação e consistência                | 4, 5, 6     |
| 12:00 – 16:00| Kauan         | Tolerância a falhas, com teste ao vivo                                | 7           |
| 16:00 – 19:00| Maria Eduarda | Segurança                                                             | 8           |
| 19:00 – 20:00| Luca          | Resultados, limitações e encerramento                                 | —           |

**Antes de começar (10 min antes):**

- [ ] Site aberto e logado com a conta **admin** numa aba; outra aba anônima para o fluxo de visitante.
- [ ] Terminal SSH na EC2 aberto na raiz do repositório, com `docker compose ps` já testado.
- [ ] Carrinho vazio; pelo menos três jogos `AVAILABLE` na cidade de demonstração.
- [ ] Vídeo de backup do teste de caos aberto e pausado no início.
- [ ] Relatório final e diagramas abertos para mostrar se o site cair.

---

## 1. Abertura e produto — Maria Eduarda (0:00 – 2:00)

**Na tela:** página inicial do Jogaí.

**Fala:**

> O Jogaí conecta quem tem jogo de tabuleiro parado na estante a quem quer jogar perto de casa. Escolho
> a cidade, vejo os jogos e a distância, mas nunca o endereço de quem anunciou: as coordenadas ficam só
> no servidor. Posso alugar um jogo ou montar um carrinho com vários e pagar de uma vez.

**Demonstração rápida:**

1. Escolher a cidade e mostrar a distância nos cards.
2. Buscar "Catan" na barra de busca.
3. Abrir um jogo e mostrar nota média e avaliações.
4. Adicionar dois jogos ao carrinho (o checkout fica para o Luca).

---

## 2. Arquitetura e virtualização — Maria Eduarda (2:00 – 5:00)

**Na tela:** `diagrams/entrega-final/arquitetura-final.png`.

**Pontos:**

- **Bloco 1, arquitetura e middleware:** dois microsserviços, cada um dono dos seus dados. O
  `catalog-service` cuida dos jogos e o `rental-service` das locações e do carrinho. CloudFront é a
  única porta de entrada (HTTPS); o Nginx balanceia entre as réplicas e aplica rate limit. SQS é o
  middleware de mensagens.
- **Bloco 2, processos e virtualização:** uma EC2 em São Paulo com Docker Compose. Quatro containers:
  front, duas réplicas do catálogo e o `rental-service`. O mesmo compose roda no laptop, no CI e na AWS.
- **Mudanças em relação ao plano da Entrega 1:** trocamos API Gateway + ELB por CloudFront + Nginx e
  ECS por EC2 + Compose, pelo custo e pelo controle para fazer o teste de falha ao vivo.

**Na tela (opcional):** terminal com `docker compose ps`, mostrando os backends só em `127.0.0.1`.

---

## 3. Comunicação — Kauan (5:00 – 8:00)

**Na tela:** `diagrams/entrega-final/fluxos-comunicacao.png`.

**Pontos:**

- **REST síncrono** entre serviços: o `rental-service` chama `POST /games/{id}/reserve` no catálogo,
  com `X-Service-Token`, `X-Lamport-Clock` e `X-Request-ID`.
- **SQS assíncrono** em produção: a mesma reserva vira mensagem na `gamerent_catalog_requests` com um
  `correlation_id`. O catálogo responde na `gamerent_rental_responses` e o `rental-service` casa a
  resposta pelo ID. Resposta órfã é descartada com log.
- A mensagem só sai da fila depois de processada. Depois de 3 falhas vai para a DLQ (retomo isso no
  bloco 7).
- **Correlation ID:** um único `X-Request-ID` aparece no log do Nginx, do `rental-service` e do
  catálogo.

---

## 4. Coordenação, nomeação e consistência — Luca (8:00 – 12:00)

### Bloco 4: coordenação (2 min)

**Na tela:** `/admin` → **Disputa concorrente**.

> Dez pessoas tentam alugar o mesmo jogo ao mesmo tempo. O DynamoDB só grava se o jogo ainda estiver
> disponível, numa única operação atômica. Resultado: um 201 e nove 409.

- Mostrar o relógio de Lamport de cada resposta crescendo.
- **Saga do carrinho:** voltar ao carrinho com dois jogos e finalizar (Pix). Em seguida, `/admin` →
  **Saga**, modo **Conflito 409** com três jogos:

> As reservas seguem a ordem do ID do jogo, para dois carrinhos não travarem um ao outro. O terceiro
> jogo já estava alugado, então a Saga desfaz as reservas na ordem inversa. Nenhum jogo fica preso e
> nada é cobrado. Cada passo tem seu Lamport.

### Bloco 5: nomeação (1 min)

**Na tela:** `/admin` → **Service discovery**.

- URNs: `urn:gamerent:game:sa-east-1:1`, `urn:gamerent:node:catalog-service:catalog-2`.
- O `rental-service` acha o catálogo por nome: `catalog.gamerent.internal` na zona privada do
  Route 53.

### Bloco 6: consistência e replicação (1 min)

**Na tela:** `/admin` → **Forte × Eventual**.

- DynamoDB replica em três zonas. As duas réplicas do catálogo não guardam estado.
- Leitura forte vê a última escrita e custa o dobro; eventual pode ler valor antigo e é mais rápida.
  Reserva e Saga usam leitura forte.

---

## 5. Tolerância a falhas ao vivo — Kauan (12:00 – 16:00)

Seguir o passo a passo de `runbook-caos-ao-vivo.md` (EF-04).

**Na tela:** `/admin` → **Entrega 4: falhas & segurança**, lado a lado com o terminal da EC2.

1. **Failover de réplica:** com o painel de réplicas aberto, parar uma réplica:

   ```bash
   docker compose stop catalog-service-2
   ```

   > A faixa fica de uma cor só e o usuário não vê erro: o Nginx tira a réplica do balanceamento e
   > refaz a requisição na outra.

2. **Circuit Breaker:** parar também a outra réplica e clicar em **Testar resiliência**:

   > As primeiras chamadas demoram porque o Retry tenta de novo com backoff e jitter. Depois de 3
   > falhas o disjuntor abre e passa a responder 503 na hora, sem esperar.

3. **Recuperação:** religar as duas réplicas:

   ```bash
   docker compose start catalog-service catalog-service-2
   ```

   > Depois de 15 segundos o disjuntor fica meio-aberto, testa uma chamada e fecha sozinho.

4. Mostrar a tabela de filas com a DLQ e citar o alarme do CloudWatch (auto-recover da EC2 e
   mensagens na DLQ).

**Plano B:** se a EC2 ou a rede falharem, tocar o vídeo de backup:
`<link do vídeo de backup da EF-04>`.

---

## 6. Segurança — Maria Eduarda (16:00 – 19:00)

**Pontos:**

- **Canal:** HTTPS no CloudFront e HSTS. O login vai direto ao Cognito; a senha nunca passa pelos
  nossos servidores.
- **Autenticação:** Cognito com cadastro por código no e-mail, renovação silenciosa e troca de senha.
  Os serviços validam o JWT RS256 com as chaves públicas.
- **Autorização:** dono do recurso pelo token, grupo `admin` para o painel, `X-Service-Token` entre
  serviços.
- **Segredos:** tokens de serviço e de admin como `SecureString` no SSM, cifrados com KMS. A EC2 usa
  IAM Role, sem chave na máquina.
- **Privacidade:** nome de quem alugou só para o dono do jogo ou admin; coordenadas nunca saem do
  servidor.

**Demonstração:** no painel, **Tentar acesso forjado** → `401`, com o `X-Request-ID` e o contador de
`[SECURITY_AUDIT]` subindo. Depois **Rajada de 30 leituras** → parte das respostas vira `429`.

---

## 7. Resultados e encerramento — Luca (19:00 – 20:00)

- CI roda três jobs a cada push; `test_issue_77.py` com 39/39 verificações da Saga.
- Números: 1 × 201 e 9 × 409 na disputa; fail fast do disjuntor em ~2,5 ms; DLQ depois de 3
  recebimentos.
- **Limitações honestas:** uma única EC2 (falha de zona derruba tudo), Lamport em memória, pagamento
  simulado, tabelas sem backup contínuo.

> O GameRent cobre os oito blocos em produção na AWS. Obrigado, ficamos à disposição para perguntas.

---

## Perguntas prováveis

| Pergunta                                                                 | Quem responde | Resposta curta                                                                                                                                                                                                                       |
|--------------------------------------------------------------------------|---------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Onde o sistema fica no CAP?                                              | Luca          | Na partição, a reserva escolhe consistência: sem confirmar a escrita condicional, responde erro em vez de arriscar reserva dupla. A vitrine aceita leitura eventual. Pelo PACELC, sem partição trocamos latência por consistência quando a operação precisa. |
| Por que não Ricart–Agrawala ou anel para exclusão mútua?                 | Luca          | Precisam de troca de mensagens entre todos e de todos vivos. A escrita condicional do DynamoDB é atômica por item e já é replicada: o banco é o árbitro, sem coordenador extra.                                                       |
| O relógio de Lamport garante ordem real?                                 | Luca          | Garante: se A causou B, `L(A) < L(B)`. O contrário não vale, então não detecta concorrência; para isso seriam relógios vetoriais. Usamos `(L, id do nó)` para ordem total nos logs.                                                 |
| Por que Saga e não 2PC no carrinho?                                      | Luca          | 2PC bloqueia os participantes até o coordenador decidir e trava se ele cair. A Saga confirma cada reserva e, se algo falha, compensa na ordem inversa. A ordem por ID evita espera circular.                                         |
| O que acontece se o mesmo pedido de checkout chegar duas vezes?          | Luca          | A `idempotency_key` faz o segundo pedido devolver o resultado do primeiro, sem reservar de novo.                                                                                                                                     |
| Circuit Breaker e Retry não se contradizem?                              | Kauan         | Não. O Retry cobre falhas curtas (uma requisição perdida). O Circuit Breaker cobre falhas longas: depois de 3 falhas seguidas para de insistir e responde na hora, protegendo o catálogo que está voltando. O jitter evita que todos repitam ao mesmo tempo. |
| Por que erros 404 e 409 não abrem o disjuntor?                           | Kauan         | Mostram que o catálogo está respondendo; são respostas de negócio, não falhas de infraestrutura.                                                                                                                                    |
| Para que serve a DLQ?                                                    | Kauan         | Uma mensagem que falha 3 vezes vai para a fila de mensagens mortas em vez de travar a fila ou sumir. Um alarme avisa e a mensagem fica para análise.                                                                               |
| Como o Nginx sabe que uma réplica caiu?                                  | Kauan         | `max_fails=2` em `fail_timeout=10s`: depois de 2 falhas a réplica sai por 10 s. `proxy_next_upstream` refaz a requisição na outra antes de responder ao usuário.                                                                     |
| Como o serviço valida o token do Cognito?                                | Maria Eduarda | Verifica localmente a assinatura RS256 com as chaves públicas do User Pool (JWKS), além de emissor, audiência e validade. Não chama o Cognito a cada requisição.                                                                    |
| Por que SSM e não Secrets Manager? Onde entra o KMS?                     | Maria Eduarda | Para dois segredos sem rotação automática, o Parameter Store não tem custo. `SecureString` é cifrado com KMS, e a política IAM só permite decifrar via SSM e no caminho `/gamerent/prod`.                                          |
| E se alguém chamar os serviços direto, sem passar pelo Nginx?            | Maria Eduarda | As portas 8001 a 8003 só escutam em `127.0.0.1` na EC2. As rotas internas ainda exigem `X-Service-Token`.                                                                                                                         |
| O que acontece se a EC2 cair?                                            | Maria Eduarda | Falha de hardware: o alarme do CloudWatch faz auto-recover mantendo IP e disco. Falha de zona derruba o sistema; o próximo passo seria Auto Scaling com duas instâncias.                                                             |
