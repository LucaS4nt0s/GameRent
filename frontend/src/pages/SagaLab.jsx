import { useMemo, useState } from 'react'
import { api } from '../api.js'
import { newIdempotencyKey } from '../cart.js'
import { STATUS_LABEL, brl } from '../utils/format.js'
import { SAGA_STATUS_LABEL, stepLabel, stepTone } from '../utils/saga.js'

/*
 * Painel "Saga do carrinho" do /admin: dispara POST /rentals/checkout com 2+ jogos e mostra,
 * ao vivo, a ordem das reservas (por game_id), o relógio de Lamport de cada etapa e as compensações.
 */
const MODES = [
  ['ok', 'Sucesso', 'Reserva todos, aprova o pagamento e cria as locações.'],
  ['conflict', 'Conflito 409', 'Antes do checkout, um "concorrente" aluga o jogo de maior id. A Saga reserva os anteriores, recebe 409 no último e libera tudo em ordem reversa.'],
  ['payment', 'Falha de pagamento', 'Reserva todos e o pagamento simulado é recusado (simulate_payment_failure). As reservas são compensadas e o checkout devolve 402.'],
]

const LAB_RENTER = { renter_name: 'Laboratório da Saga', renter_email: 'saga-lab@gamerent.test' }

export default function SagaLab({ games, reload, notify }) {
  const [picked, setPicked] = useState([])
  const [mode, setMode] = useState('ok')
  const [running, setRunning] = useState(false)
  const [run, setRun] = useState(null)
  const [persisted, setPersisted] = useState(null)
  const [cleaning, setCleaning] = useState(false)

  const available = useMemo(() => games.filter((g) => g.status === 'AVAILABLE'), [games])
  const byId = useMemo(() => new Map(games.map((g) => [String(g.id), g])), [games])
  const chosen = picked.filter((id) => byId.get(String(id))?.status === 'AVAILABLE')
  const order = [...chosen].sort((a, b) => Number(a) - Number(b))

  function toggle(id) {
    setPicked((list) => (list.includes(id) ? list.filter((x) => x !== id) : [...list, id]))
  }

  async function start() {
    if (chosen.length < 2) {
      notify('Escolha pelo menos 2 jogos disponíveis para a Saga.', 'error')
      return
    }
    setRunning(true)
    setRun(null)
    setPersisted(null)
    const log = []
    let blocker = null
    let result = null
    try {
      if (mode === 'conflict') {
        const target = order[order.length - 1]
        const res = await api.rental.createRentalRaw({
          game_id: Number(target),
          renter_name: 'Concorrente do laboratório',
          renter_email: 'concorrente@gamerent.test',
          rental_days: 1,
        })
        if (!res.ok) {
          notify(`Não deu para preparar o conflito no jogo #${target}: ${res.error}`, 'error')
          return
        }
        blocker = res.body
        log.push(`Concorrente alugou o jogo #${target} antes do checkout (locação ${String(blocker.rental_id).slice(0, 8)}).`)
      }

      const res = await api.rental.checkout({
        items: chosen.map((id) => ({ game_id: Number(id), rental_days: 1 })),
        payment_method: 'PIX',
        idempotency_key: newIdempotencyKey(),
        simulate_payment_failure: mode === 'payment',
        ...LAB_RENTER,
      })

      result = { mode, status: res.status, ok: res.ok, body: res.body || {}, error: res.error, lamport: res.meta?.lamport_clock, log, order }
    } catch (err) {
      notify(`Falha de rede no checkout: ${err.message}`, 'error')
    } finally {
      // Encerra a locação do concorrente mesmo se o checkout falhar por rede,
      // para o jogo não ficar preso como RENTED depois da demonstração.
      if (blocker) {
        try {
          await api.rental.returnRental(blocker.rental_id)
          log.push(`Locação do concorrente encerrada: jogo #${blocker.game_id} liberado de novo.`)
        } catch (err) {
          const msg = `Não deu para encerrar a locação do concorrente (${err.message}). Use a aba Acervo (técnico).`
          log.push(msg)
          if (!result) notify(msg, 'error')
        }
      }
      if (result) setRun(result)
      setRunning(false)
      await reload().catch(() => {})
    }
  }

  async function checkPersisted() {
    const id = run?.body?.saga_id
    if (!id) return
    try {
      const saga = await api.rental.getSaga(id)
      setPersisted({ status: saga.status, steps: (saga.steps || []).length, ok: true })
    } catch (err) {
      setPersisted({ ok: false, error: err.message })
    }
  }

  async function cleanUp() {
    const rentals = run?.body?.rentals || []
    setCleaning(true)
    let fails = 0
    for (const rental of rentals) {
      try {
        await api.rental.returnRental(rental.rental_id)
      } catch {
        fails += 1
      }
    }
    setCleaning(false)
    notify(fails ? `${fails} locação(ões) não foram encerradas; veja o Acervo (técnico).` : 'Locações da demonstração encerradas e jogos liberados.', fails ? 'error' : 'ok')
    setRun((current) => (current ? { ...current, cleaned: true } : current))
    await reload().catch(() => {})
  }

  const body = run?.body || {}
  const steps = body.steps || []

  return (
    <div className="adm-grid">
      <div className="panel">
        <div className="panel-top">
          <div>
            <b>Saga orquestrada do carrinho</b>
            <p className="muted">POST /rentals/checkout com vários jogos: reservas em ordem de id, pagamento simulado e rollback em ordem reversa.</p>
          </div>
        </div>

        <fieldset className="saga-modes" disabled={running}>
          <legend className="sr-only">Cenário</legend>
          {MODES.map(([value, label, hint]) => (
            <label key={value} className={mode === value ? 'on' : ''}>
              <input type="radio" name="saga-mode" value={value} checked={mode === value} onChange={() => setMode(value)} />
              <b>{label}</b>
              <small>{hint}</small>
            </label>
          ))}
        </fieldset>

        <div className="saga-pick" role="group" aria-label="Jogos do carrinho de teste">
          {games.length === 0 && <p className="muted">Carregando jogos…</p>}
          {games.map((g) => {
            const free = g.status === 'AVAILABLE'
            return (
              <label key={g.id} className={`${free ? '' : 'off'} ${chosen.includes(g.id) ? 'on' : ''}`}>
                <input type="checkbox" disabled={!free || running} checked={chosen.includes(g.id)} onChange={() => toggle(g.id)} />
                <span className="mono">#{g.id}</span> {g.title}
                {!free && <small> · {STATUS_LABEL[g.status] || g.status}</small>}
              </label>
            )
          })}
        </div>

        <div className="sim-controls">
          <button className="adm-btn" type="button" onClick={start} disabled={running || chosen.length < 2}>
            {running ? 'Executando a Saga…' : `Executar checkout (${chosen.length} ${chosen.length === 1 ? 'jogo' : 'jogos'})`}
          </button>
          {available.length >= 2 && chosen.length < 2 && (
            <button className="link-btn" type="button" disabled={running} onClick={() => setPicked(available.slice(0, 3).map((g) => g.id))}>
              Escolher 3 disponíveis
            </button>
          )}
        </div>
        {order.length >= 2 && (
          <p className="mono muted">
            ordem de reserva (game_id crescente): {order.map((id) => `#${id}`).join(' → ')}
            {mode === 'conflict' && ` · conflito no #${order[order.length - 1]}`}
          </p>
        )}

        {run && (
          <div className="saga-result">
            <div className={`saga-head ${run.ok ? 'ok' : 'fail'}`}>
              <b>HTTP {run.status}</b>
              <span>{SAGA_STATUS_LABEL[body.status] || body.status || run.error}</span>
              {body.saga_id && <span className="mono muted">saga {body.saga_id}</span>}
              {run.lamport !== null && run.lamport !== undefined && <span className="mono muted">L {run.lamport}</span>}
            </div>
            {run.log.length > 0 && (
              <ul className="saga-log">
                {run.log.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            )}
            <ol className="saga-steps">
              {steps.map((step) => {
                const game = byId.get(String(step.game_id))
                return (
                  <li key={step.step} className={stepTone(step)}>
                    <span className="mono n">{step.step}</span>
                    <div>
                      <b>{stepLabel(step)}</b>
                      {step.game_id !== null && step.game_id !== undefined && (
                        <span>
                          {' '}
                          · #{step.game_id} {game?.title || ''}
                        </span>
                      )}
                      {step.detail && <small>{step.detail}</small>}
                    </div>
                    <span className="mono l">L {step.lamport_clock}</span>
                  </li>
                )
              })}
            </ol>
            {steps.length === 0 && run.error && <p className="form-error">{run.error}</p>}
            <div className="sim-controls">
              {body.saga_id && (
                <button className="link-btn" type="button" onClick={checkPersisted}>
                  Reconsultar GET /rentals/sagas/{String(body.saga_id).slice(0, 8)}…
                </button>
              )}
              {run.ok && (body.rentals || []).length > 0 && !run.cleaned && (
                <button className="adm-btn" type="button" disabled={cleaning} onClick={cleanUp}>
                  {cleaning ? 'Encerrando…' : `Encerrar as ${(body.rentals || []).length} locações da demo`}
                </button>
              )}
            </div>
            {persisted && (
              <p className="mono muted">
                {persisted.ok ? `persistida no DynamoDB: ${SAGA_STATUS_LABEL[persisted.status] || persisted.status} · ${persisted.steps} etapas` : `consulta falhou: ${persisted.error}`}
              </p>
            )}
            {run.ok && <p className="mono muted">total {brl(body.total_price)} · {(body.rentals || []).length} locações criadas</p>}
          </div>
        )}
      </div>
      <div className="panel">
        <b>Como ler</b>
        <ul className="explain">
          <li>
            <span className="tagc win">ok</span> reserva atômica no catálogo (escrita condicional no DynamoDB) ou pagamento aprovado.
          </li>
          <li>
            <span className="tagc lose">falhou</span> o passo que interrompeu a Saga: 409 (alguém reservou antes) ou 402 (pagamento recusado).
          </li>
          <li>
            <span className="tagc undo">liberado</span> compensação: o jogo reservado nesta Saga volta para AVAILABLE, em ordem reversa.
          </li>
          <li>As reservas seguem o game_id crescente: dois carrinhos com os mesmos jogos nunca esperam um pelo outro em ordem cruzada (sem deadlock).</li>
          <li>Cada etapa carrega o relógio de Lamport, mostrando a ordem causal entre rental-service e catalog-service.</li>
          <li>A idempotency_key evita reservas duplicadas se o mesmo pedido for reenviado.</li>
        </ul>
      </div>
    </div>
  )
}
