const CATALOG = import.meta.env.VITE_CATALOG_URL || '/api/catalog'
const RENTAL = import.meta.env.VITE_RENTAL_URL || '/api/rental'

// Token do Cognito (id_token) quando o login real estiver ligado; os serviços validam com JWKS.
let authToken = null
export function setAuthToken(token) {
  authToken = token
}

// auth.jsx registra { refresh, expired }: em 401 a API tenta renovar a sessão uma vez
let authHandlers = null
export function setAuthHandlers(handlers) {
  authHandlers = handlers
}

async function send(url, options = {}) {
  // Token usado NESTA chamada (lido antes do fetch: outra chamada pode renovar enquanto esta está no ar)
  const sentToken = authToken
  const res = await fetch(url, withAuth(options))
  if (res.status !== 401 || !sentToken || !authHandlers) return res
  // Outra requisição já renovou a sessão: só repete com o token novo, sem outro REFRESH_TOKEN_AUTH
  if (authToken && authToken !== sentToken) return fetch(url, withAuth(options))
  const outcome = await authHandlers.refresh() // 'renewed' | 'expired' | 'unavailable'
  if (outcome === 'renewed' && authToken && authToken !== sentToken) {
    const retry = await fetch(url, withAuth(options))
    if (retry.status === 401) authHandlers.expired()
    return retry
  }
  // Refresh token vencido/revogado: limpa e manda para #/entrar?next=<rota atual>.
  // Falha de rede no refresh ('unavailable') não derruba a sessão: a chamada só falha desta vez.
  if (outcome === 'expired') authHandlers.expired()
  return res
}

function withAuth(options = {}) {
  if (!authToken) return options
  return { ...options, headers: { ...(options.headers || {}), Authorization: `Bearer ${authToken}` } }
}

function readMeta(res) {
  const latency = res.headers.get('X-DB-Read-Latency-Ms')
  const lamport = res.headers.get('X-Lamport-Clock')
  return {
    consistency_mode: res.headers.get('X-Consistency-Mode') || 'strong',
    db_read_latency_ms: latency === null ? null : Number(latency),
    served_by_node: res.headers.get('X-Served-By-Node') || '',
    lamport_clock: lamport === null ? null : Number(lamport),
  }
}

async function parseBody(res) {
  const text = await res.text()
  if (!text) return null
  try {
    return JSON.parse(text)
  } catch {
    return text
  }
}

// Nome amigável dos campos nas mensagens de validação (422) do FastAPI/Pydantic
const FIELD_LABEL = {
  title: 'Nome do jogo',
  description: 'Descrição',
  category: 'Categoria',
  price_per_day: 'Preço por dia',
  image_url: 'Foto (link)',
  owner_name: 'Seu nome',
  renter_name: 'Nome',
  renter_email: 'E-mail',
  max_radius_km: 'Raio de entrega',
  city: 'Cidade',
  uf: 'UF',
  rental_days: 'Dias de aluguel',
  rating: 'Nota',
  comment: 'Comentário',
  payment_method: 'Forma de pagamento',
  items: 'Carrinho',
  q: 'Busca',
}

function validationMessage(item) {
  const field = Array.isArray(item?.loc) ? item.loc[item.loc.length - 1] : ''
  // "Value error, Entrada rejeitada..." -> "Entrada rejeitada..."
  const msg = String(item?.msg || 'valor inválido').replace(/^Value error,\s*/i, '')
  const label = FIELD_LABEL[field]
  return label ? `${label}: ${msg}` : msg
}

function errorMessage(body, status) {
  if (body && body.detail) {
    if (typeof body.detail === 'string') return body.detail
    if (Array.isArray(body.detail)) return body.detail.map(validationMessage).join(' · ')
    return JSON.stringify(body.detail)
  }
  return `Erro HTTP ${status}`
}

async function request(url, options) {
  const res = await send(url, options)
  const body = await parseBody(res)
  if (!res.ok) {
    const error = new Error(errorMessage(body, res.status))
    error.status = res.status
    error.body = body
    error.meta = readMeta(res)
    throw error
  }
  return { body, meta: readMeta(res), status: res.status }
}

async function requestData(url, options) {
  return (await request(url, options)).body
}

function query(params) {
  const search = new URLSearchParams()
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== '') {
      search.set(key, String(value))
    }
  })
  const text = search.toString()
  return text ? `?${text}` : ''
}

export const api = {
  catalog: {
    health: () => requestData(`${CATALOG}/health`),
    discovery: () => requestData(`${CATALOG}/discovery`),
    listGames: async ({ consistency = 'strong', status, category, ownerId, q } = {}) => {
      const response = await request(
        `${CATALOG}/games${query({
          consistency,
          status_filter: status,
          category,
          owner_id: ownerId,
          q,
        })}`
      )
      const items = Array.isArray(response.body) ? response.body : []
      const first = items[0] || {}
      return {
        items,
        meta: {
          consistency_mode: first.consistency_mode || response.meta.consistency_mode,
          db_read_latency_ms:
            first.db_read_latency_ms ?? response.meta.db_read_latency_ms,
          served_by_node: first.served_by_node || response.meta.served_by_node,
          lamport_clock: response.meta.lamport_clock,
        },
      }
    },
    getGame: (id) => requestData(`${CATALOG}/games/${encodeURIComponent(id)}`),
    nearby: async ({ lat, lon, maxKm = 10, consistency = 'strong', q } = {}) => {
      const response = await request(
        `${CATALOG}/games/nearby${query({
          lat,
          lon,
          max_km: maxKm,
          consistency,
          q,
        })}`
      )
      const items = Array.isArray(response.body) ? response.body : []
      const first = items[0] || {}
      return {
        items,
        meta: {
          consistency_mode: first.consistency_mode || response.meta.consistency_mode,
          db_read_latency_ms:
            first.db_read_latency_ms ?? response.meta.db_read_latency_ms,
          served_by_node: first.served_by_node || response.meta.served_by_node,
          lamport_clock: response.meta.lamport_clock,
        },
      }
    },
    createGame: (payload) =>
      requestData(`${CATALOG}/games`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      }),
    updateStatus: (id, status) =>
      requestData(`${CATALOG}/games/${encodeURIComponent(id)}/status`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status }),
      }),
    updateGame: (id, payload) =>
      requestData(`${CATALOG}/games/${encodeURIComponent(id)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      }),
    deleteGame: (id) => requestData(`${CATALOG}/games/${encodeURIComponent(id)}`, { method: 'DELETE' }),
    // Avaliações públicas do jogo (sem e-mail de quem avaliou)
    reviews: (id) => requestData(`${CATALOG}/games/${encodeURIComponent(id)}/reviews`),
  },
  locations: {
    // Todos os municípios do IBGE (com coordenadas) e consulta de CEP, servidos pelo catalog-service
    cities: () => requestData(`${CATALOG}/locations/cities`),
    cep: (cep) => requestData(`${CATALOG}/locations/cep/${encodeURIComponent(cep)}`),
  },
  rental: {
    health: () => requestData(`${RENTAL}/health`),
    discovery: () => requestData(`${RENTAL}/discovery`),
    listRentals: async ({ renterEmail, gameId, status, role, ownerId } = {}) => {
      const response = await request(
        `${RENTAL}/rentals${query({
          renter_email: renterEmail,
          game_id: gameId,
          status,
          role,
          owner_id: ownerId,
        })}`
      )
      return {
        items: Array.isArray(response.body) ? response.body : [],
        meta: response.meta,
      }
    },
    createRental: async (payload) => {
      const response = await request(`${RENTAL}/rentals`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      return { ...response.body, _meta: response.meta }
    },
    createRentalRaw: async (payload) => {
      const res = await send(`${RENTAL}/rentals`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      const body = await parseBody(res)
      return {
        ok: res.ok,
        status: res.status,
        body,
        error: res.ok ? null : errorMessage(body, res.status),
        meta: readMeta(res),
      }
    },
    returnRental: (id) =>
      requestData(`${RENTAL}/rentals/${encodeURIComponent(id)}/return`, { method: 'POST' }),
    cancelRental: (id) =>
      requestData(`${RENTAL}/rentals/${encodeURIComponent(id)}/cancel`, { method: 'POST' }),
    reviewRental: (id, { rating, comment }) =>
      requestData(`${RENTAL}/rentals/${encodeURIComponent(id)}/review`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ rating, comment: comment || null }),
      }),
    // Saga do carrinho: nunca lança erro HTTP, para a tela mostrar sucesso ou rollback com as etapas.
    // Só falha de rede lança (aí a mesma idempotency_key pode ser reenviada sem duplicar reservas).
    getCart: (userId) => requestData(`${RENTAL}/cart${query({ user_id: userId })}`),
    saveCart: (items, userId) =>
      requestData(`${RENTAL}/cart${query({ user_id: userId })}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ items }),
      }),
    checkout: async (payload) => {
      const res = await send(`${RENTAL}/rentals/checkout`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      const body = await parseBody(res)
      return {
        ok: res.ok,
        status: res.status,
        body,
        error: res.ok ? null : errorMessage(body, res.status),
        meta: readMeta(res),
      }
    },
    getSaga: (sagaId) => requestData(`${RENTAL}/rentals/sagas/${encodeURIComponent(sagaId)}`),
  },
}

/*
 * Laboratório da Entrega 4 (/admin): chamadas que nunca lançam erro, para o painel
 * mostrar ao vivo o status HTTP (200, 401, 429, 502...), o nó que respondeu e o X-Request-ID.
 */
async function probe(url, { auth = true, headers = {}, method = 'GET', json } = {}) {
  const started = performance.now()
  try {
    const options = { method, headers: { ...headers }, cache: 'no-store' }
    if (json !== undefined) {
      options.headers['Content-Type'] = 'application/json'
      options.body = JSON.stringify(json)
    }
    const res = await fetch(url, auth ? withAuth(options) : options)
    const body = await parseBody(res)
    return {
      ok: res.ok,
      status: res.status,
      body,
      error: res.ok ? null : errorMessage(body, res.status),
      node: res.headers.get('X-Served-By-Node') || (body && body.instance_id) || '',
      requestId: res.headers.get('X-Request-ID') || '',
      ms: performance.now() - started,
    }
  } catch (err) {
    return { ok: false, status: 'REDE', body: null, error: err.message, node: '', requestId: '', ms: performance.now() - started }
  }
}

export const lab = {
  catalogHealth: () => probe(`${CATALOG}/health`),
  rentalHealth: () => probe(`${RENTAL}/health`),
  catalogMetrics: () => probe(`${CATALOG}/metrics`),
  rentalMetrics: () => probe(`${RENTAL}/metrics`),
  // Teste de resiliência: o rental-service consulta o catálogo por um jogo que não existe.
  // Catálogo no ar -> 404 (nada é criado). Catálogo fora -> 503 e o Circuit Breaker conta a falha;
  // depois de CB_FAILURE_THRESHOLD falhas, abre e responde na hora sem chamar o catálogo.
  rentalCallsCatalog: () =>
    probe(`${RENTAL}/rentals`, {
      method: 'POST',
      json: { game_id: 999999999, renter_name: 'Teste de resiliência', renter_email: 'resiliencia@gamerent.test', rental_days: 1 },
    }),
  // Teste de auditoria: credencial propositalmente inválida, deve gerar 401/403 e [SECURITY_AUDIT].
  // Vai no rental-service (instância única): no catálogo o Nginx alterna as réplicas e cada uma tem
  // seus contadores em memória, então antes/depois poderiam ler réplicas diferentes.
  forgedAdminCall: () =>
    probe(`${RENTAL}/metrics`, { auth: false, headers: { Authorization: 'Bearer token-forjado-para-teste', 'X-Admin-Token': 'token-errado' } }),
}
