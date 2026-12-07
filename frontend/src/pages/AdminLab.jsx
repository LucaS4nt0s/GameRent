import { useEffect, useRef, useState } from 'react'
import { lab } from '../api.js'

/*
 * Laboratório Entrega 4 — Tolerância a Falhas & Segurança (issue #53, FD-05).
 *
 * - Réplicas: consulta GET /api/catalog/health a cada 1,5 s e anota o nó que respondeu
 *   (X-Served-By-Node / instance_id). Com o Nginx balanceando, as leituras alternam entre
 *   catalog-1 e catalog-2; ao dar `docker stop` numa réplica, o painel mostra o tráfego
 *   indo todo para a outra sem erro para o usuário (failover do upstream).
 * - GET /metrics dos dois serviços (a cada 4 s): Circuit Breaker do rental-service, contadores
 *   de Retry/failover, filas SQS e DLQ (gamerent_catalog_dlq) e eventos [SECURITY_AUDIT].
 * - Testes rápidos para a apresentação: rajada de leituras (balanceamento + rate limit 429)
 *   e chamada com credencial forjada (401/403 auditado).
 */
const HEALTH_POLL_MS = 1500
const METRICS_POLL_MS = 4000
const HISTORY = 40
const STALE_MS = 6000
const EXPECTED_CATALOG = ['catalog-1', 'catalog-2']
const BURST = 30

// "urn:gamerent:node:catalog-service:catalog-1" -> "catalog-1"
export function shortNode(node) {
  if (!node) return ''
  const parts = String(node).split(':')
  return parts[parts.length - 1]
}

function ago(ts, now) {
  if (!ts) return 'nunca'
  const s = Math.max(0, Math.round((now - ts) / 1000))
  return s < 2 ? 'agora' : `há ${s}s`
}

function countBy(items, key) {
  return items.reduce((acc, item) => {
    const k = key(item)
    acc[k] = (acc[k] || 0) + 1
    return acc
  }, {})
}

function usePolling(fn, ms) {
  const fnRef = useRef(fn)
  fnRef.current = fn
  useEffect(() => {
    let stopped = false
    let timer
    const tick = async () => {
      if (!document.hidden) await fnRef.current()
      if (!stopped) timer = setTimeout(tick, ms)
    }
    tick()
    return () => {
      stopped = true
      clearTimeout(timer)
    }
  }, [ms])
}

export default function AdminLab({ notify }) {
  const [hits, setHits] = useState([])
  const [lastSeen, setLastSeen] = useState({})
  const [rental, setRental] = useState(null)
  const [metrics, setMetrics] = useState({ catalog: null, rental: null, at: null })
  const [now, setNow] = useState(Date.now())

  usePolling(async () => {
    const [catalog, rentalHealth] = await Promise.all([lab.catalogHealth(), lab.rentalHealth()])
    const t = Date.now()
    const node = shortNode(catalog.node)
    setHits((list) => [...list, { t, node, status: catalog.status, ms: catalog.ms }].slice(-HISTORY))
    if (catalog.ok && node) setLastSeen((seen) => ({ ...seen, [node]: t }))
    setRental({ ...rentalHealth, t })
    setNow(t)
  }, HEALTH_POLL_MS)

  async function loadMetrics() {
    const [catalog, rentalMetrics] = await Promise.all([lab.catalogMetrics(), lab.rentalMetrics()])
    const next = { catalog, rental: rentalMetrics, at: new Date() }
    setMetrics(next)
    return next
  }
  usePolling(loadMetrics, METRICS_POLL_MS)

  const nodes = [...new Set([...EXPECTED_CATALOG, ...Object.keys(lastSeen)])]
  const recent = hits.slice(-10)
  const failing = recent.filter((h) => h.status !== 200).length

  return (
    <>
      <p className="mono muted live">
        ao vivo · /health a cada {HEALTH_POLL_MS / 1000}s · /metrics a cada {METRICS_POLL_MS / 1000}s
        {metrics.at ? ` · métricas às ${metrics.at.toLocaleTimeString('pt-BR')}` : ''}
      </p>

      <div className="panel lab-replicas">
        <div className="panel-top">
          <div>
            <b>Réplicas e failover do Nginx</b>
            <p className="muted">
              Cada ponto é uma leitura de /api/catalog/health e a cor mostra qual réplica respondeu. Pare uma réplica com{' '}
              <code>docker stop gamerent-catalog-2</code>: as leituras passam a cair só na outra, sem erro.
            </p>
          </div>
        </div>
        <div className="replica-cards">
          {nodes.map((node) => {
            const alive = lastSeen[node] && now - lastSeen[node] < STALE_MS
            return (
              <div key={node} className={`replica ${alive ? 'up' : lastSeen[node] ? 'down' : 'wait'}`}>
                <span className={`dot ${alive ? 'ok' : lastSeen[node] ? 'down' : ''}`} />
                <div>
                  <b className="mono">{node}</b>
                  <span className="muted">{alive ? 'respondendo' : lastSeen[node] ? 'sem resposta (fora do balanceamento)' : 'aguardando'}</span>
                  <span className="mono muted">última resposta {ago(lastSeen[node], now)}</span>
                </div>
              </div>
            )
          })}
          <div className={`replica ${rental?.ok ? 'up' : rental ? 'down' : 'wait'}`}>
            <span className={`dot ${rental?.ok ? 'ok' : rental ? 'down' : ''}`} />
            <div>
              <b className="mono">{shortNode(rental?.node) || 'rental-service'}</b>
              <span className="muted">{rental?.ok ? 'respondendo' : rental ? `falhou (${rental.status})` : 'aguardando'}</span>
              <span className="mono muted">rental-service</span>
            </div>
          </div>
        </div>
        <div className="hit-strip" aria-label="Últimas leituras por réplica">
          {hits.map((h) => (
            <i
              key={h.t}
              className={h.status !== 200 ? 'err' : `n${Math.max(0, nodes.indexOf(h.node)) % 4}`}
              title={`${new Date(h.t).toLocaleTimeString('pt-BR')} · ${h.status} · ${h.node || 'sem nó'} · ${h.ms.toFixed(0)} ms`}
            />
          ))}
        </div>
        <p className="mono muted sum">
          {Object.entries(countBy(hits.filter((h) => h.status === 200), (h) => h.node || '?'))
            .map(([node, n]) => `${node}: ${n}`)
            .join(' · ') || 'sem leituras ainda'}
          {failing > 0 && ` · ${failing} falha(s) nas últimas 10 leituras`}
        </p>
      </div>

      <MetricsPanels metrics={metrics} />
      <QuickTests reloadMetrics={loadMetrics} notify={notify} />
    </>
  )
}

function MetricsGate({ result, children }) {
  if (!result) return <p className="muted">Consultando /metrics…</p>
  if (result.status === 401 || result.status === 403)
    return <p className="form-error">/metrics é protegido: entre com uma conta do grupo admin do Cognito ({result.status}).</p>
  if (!result.ok) return <p className="form-error">Sem resposta de /metrics ({result.status}). {result.error}</p>
  return children(result.body)
}

const CB_TEXT = {
  CLOSED: 'Fechado: chamadas ao catálogo passam normalmente.',
  OPEN: 'Aberto: o catálogo falhou seguidamente e as chamadas são recusadas na hora (fail fast).',
  HALF_OPEN: 'Meio-aberto: deixando passar chamadas de teste para ver se o catálogo voltou.',
}

function MetricsPanels({ metrics }) {
  return (
    <div className="adm-grid even lab-metrics">
      <div className="panel">
        <b>Circuit Breaker (rental → catalog)</b>
        <MetricsGate result={metrics.rental}>
          {(m) => {
            const cb = m.resilience?.circuit_breaker || {}
            const transitions = (cb.transitions || []).slice(-4).reverse()
            return (
              <>
                <div className={`cb-state ${cb.state || ''}`}>{cb.state || '—'}</div>
                <p className="muted">{CB_TEXT[cb.state] || ''}</p>
                <dl className="kv">
                  <dt>Falhas seguidas</dt>
                  <dd className="mono">
                    {cb.failure_count ?? '—'} / {cb.failure_threshold ?? '—'}
                  </dd>
                  <dt>Tempo para meio-aberto</dt>
                  <dd className="mono">{cb.recovery_timeout_s ?? '—'} s</dd>
                  <dt>Aberto desde</dt>
                  <dd className="mono">{cb.opened_at ? new Date(cb.opened_at).toLocaleTimeString('pt-BR') : '—'}</dd>
                </dl>
                {transitions.length > 0 && (
                  <ul className="cb-log mono">
                    {transitions.map((tr) => (
                      <li key={`${tr.at}-${tr.to}`}>
                        {new Date(tr.at).toLocaleTimeString('pt-BR')} {tr.from} → <b>{tr.to}</b> <span className="muted">{tr.reason}</span>
                      </li>
                    ))}
                  </ul>
                )}
              </>
            )
          }}
        </MetricsGate>
      </div>

      <div className="panel">
        <b>Retry, failover e filas SQS</b>
        <MetricsGate result={metrics.rental}>
          {(m) => {
            const retry = m.resilience?.retry || {}
            const catalogSqs = metrics.catalog?.ok ? metrics.catalog.body.sqs : null
            return (
              <>
                <div className="stat-row">
                  <Stat label="Novas tentativas" value={retry.attempts_total} />
                  <Stat label="Retries esgotados" value={retry.exhausted_total} />
                  <Stat label="Failovers de URL" value={retry.failover_total} />
                </div>
                <QueueTable title="rental-service" sqs={m.sqs} />
                {catalogSqs && <QueueTable title="catalog-service" sqs={catalogSqs} />}
              </>
            )
          }}
        </MetricsGate>
      </div>

      <div className="panel">
        <b>Segurança: eventos bloqueados [SECURITY_AUDIT]</b>
        {[
          ['catalog-service', metrics.catalog],
          ['rental-service', metrics.rental],
        ].map(([title, result]) => (
          <div key={title} className="sec-block">
            <span className="mono muted">
              {title}
              {result?.ok && result.body.node_urn ? ` · nó ${shortNode(result.body.node_urn)}` : ''}
              {title === 'catalog-service' && result?.ok ? ' (contadores desta réplica)' : ''}
            </span>
            <MetricsGate result={result}>
              {(m) => {
                const events = Object.entries(m.security?.events_by_type || {})
                return (
                  <>
                    <div className="stat-row">
                      <Stat label="Bloqueados" value={m.security?.security_blocked_total} warn />
                      <Stat label="HTTP 4xx" value={m.http?.['4xx']} />
                      <Stat label="HTTP 5xx" value={m.http?.['5xx']} />
                      <Stat label="p95" value={m.http?.p95_ms !== undefined ? `${m.http.p95_ms} ms` : undefined} />
                    </div>
                    {events.length > 0 ? (
                      <p className="mono muted">{events.map(([type, n]) => `${type} × ${n}`).join(' · ')}</p>
                    ) : (
                      <p className="muted">Nenhum evento bloqueado desde que o nó {shortNode(m.node_urn)} subiu.</p>
                    )}
                  </>
                )
              }}
            </MetricsGate>
          </div>
        ))}
      </div>
    </div>
  )
}

function Stat({ label, value, warn }) {
  return (
    <div className={`stat ${warn && value > 0 ? 'warn' : ''}`}>
      <b className="mono">{value ?? '—'}</b>
      <span>{label}</span>
    </div>
  )
}

function QueueTable({ title, sqs }) {
  if (!sqs) return null
  if (!sqs.enabled) return <p className="muted">{title}: SQS desligado neste ambiente (comunicação só por HTTP).</p>
  if (sqs.error) return <p className="form-error">{title}: {sqs.error}</p>
  const queues = Object.entries(sqs.queues || {})
  return (
    <table className="tech queue-table">
      <thead>
        <tr>
          <th>{title}</th>
          <th>Na fila</th>
          <th>Em processamento</th>
        </tr>
      </thead>
      <tbody>
        {queues.map(([label, q]) => (
          <tr key={label} className={label === 'dlq' && q.approximate_messages > 0 ? 'dlq-alert' : undefined}>
            <td className="mono">{q.name || label}</td>
            <td className="mono">{q.error ? '—' : q.approximate_messages}</td>
            <td className="mono">{q.error ? q.error : q.approximate_messages_not_visible}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function QuickTests({ reloadMetrics, notify }) {
  const [burst, setBurst] = useState(null)
  const [audit, setAudit] = useState(null)
  const [cbTest, setCbTest] = useState(null)
  const [running, setRunning] = useState('')

  async function runCircuit() {
    setRunning('cb')
    try {
      const calls = []
      for (let i = 0; i < 5; i += 1) calls.push(await lab.rentalCallsCatalog())
      const after = await reloadMetrics()
      setCbTest({ calls, state: after.rental?.ok ? after.rental.body.resilience?.circuit_breaker?.state : null })
    } finally {
      setRunning('')
    }
  }

  async function runBurst() {
    setRunning('burst')
    try {
      const results = await Promise.all(Array.from({ length: BURST }, () => lab.catalogHealth()))
      setBurst({
        statuses: countBy(results, (r) => r.status),
        nodes: countBy(
          results.filter((r) => r.ok),
          (r) => shortNode(r.node) || '?'
        ),
        limited: results.filter((r) => r.status === 429).length,
      })
    } finally {
      setRunning('')
    }
  }

  async function runAudit() {
    setRunning('audit')
    try {
      const before = (await reloadMetrics()).rental
      const result = await lab.forgedAdminCall()
      const after = (await reloadMetrics()).rental
      const count = (r) => (r?.ok ? r.body.security?.security_blocked_total ?? 0 : null)
      setAudit({ ...result, before: count(before), after: count(after) })
      if (result.ok) notify('A rota aceitou a credencial forjada: este ambiente está sem autenticação (AUTH_PROVIDER=none).', 'error')
    } finally {
      setRunning('')
    }
  }

  return (
    <div className="adm-grid even lab-tests">
      <div className="panel">
        <div className="panel-top">
          <div>
            <b>Teste do Circuit Breaker</b>
            <p className="muted">
              5 chamadas seguidas do rental-service ao catálogo (jogo inexistente, nada é criado). Com o catálogo no ar: 404. Pare as duas
              réplicas do catálogo e repita: 503 com novas tentativas, e o disjuntor vai para OPEN e passa a recusar na hora.
            </p>
          </div>
          <button className="adm-btn" type="button" onClick={runCircuit} disabled={!!running}>
            {running === 'cb' ? 'Chamando…' : 'Testar resiliência'}
          </button>
        </div>
        {cbTest && (
          <p className="mono muted sum">
            {cbTest.calls.map((c) => `${c.status} (${c.ms.toFixed(0)} ms)`).join(' · ')}
            {cbTest.state ? ` · disjuntor ${cbTest.state}` : ''}
          </p>
        )}
      </div>
      <div className="panel">
        <div className="panel-top">
          <div>
            <b>Rajada de {BURST} leituras</b>
            <p className="muted">
              Dispara {BURST} GET /api/catalog/health ao mesmo tempo. Mostra a divisão entre as réplicas e, se passar do limite do Nginx
              (10 req/s por IP), as respostas 429.
            </p>
          </div>
          <button className="adm-btn" type="button" onClick={runBurst} disabled={!!running}>
            {running === 'burst' ? 'Disparando…' : 'Disparar rajada'}
          </button>
        </div>
        {burst && (
          <p className="mono muted sum">
            {Object.entries(burst.statuses)
              .map(([status, n]) => `${n} × ${status}`)
              .join(' · ')}
            {' · por réplica: '}
            {Object.entries(burst.nodes)
              .map(([node, n]) => `${node} ${n}`)
              .join(' · ') || '—'}
            {burst.limited > 0 ? ` · rate limit segurou ${burst.limited}` : ''}
          </p>
        )}
      </div>
      <div className="panel">
        <div className="panel-top">
          <div>
            <b>Teste de auditoria</b>
            <p className="muted">Chama GET /api/rental/metrics com um token forjado. O esperado é 401/403, um log [SECURITY_AUDIT] e o contador do rental-service subir.</p>
          </div>
          <button className="adm-btn" type="button" onClick={runAudit} disabled={!!running}>
            {running === 'audit' ? 'Testando…' : 'Tentar acesso forjado'}
          </button>
        </div>
        {audit && (
          <dl className="kv">
            <dt>Resposta</dt>
            <dd className="mono">
              {audit.status} {audit.ok ? '(aceito!)' : `· ${audit.error}`}
            </dd>
            <dt>X-Request-ID</dt>
            <dd className="mono">{audit.requestId || '—'}</dd>
            <dt>Bloqueados no rental-service</dt>
            <dd className="mono">{audit.before === null ? '— (entre como admin para ler /metrics)' : `${audit.before} → ${audit.after}`}</dd>
          </dl>
        )}
        {audit?.requestId && (
          <p className="mono muted">
            Na EC2: {`docker logs gamerent-rental 2>&1 | grep ${audit.requestId}`}
          </p>
        )}
      </div>
    </div>
  )
}
