import { useEffect, useMemo, useRef, useState } from 'react'
import { api } from '../api.js'
import { navigate } from '../router.js'
import { MAX_DAYS, MIN_DAYS, PAYMENT_METHODS, newIdempotencyKey } from '../cart.js'
import GameImage from './BoxCover.jsx'
import { Icon } from './Brand.jsx'
import { brl, displayTitle } from '../utils/format.js'
import { isOwner } from '../utils/ownership.js'
import { checkoutFailureMessage } from '../utils/saga.js'

/*
 * Carrinho + checkout com pagamento simulado. O rental-service reserva os jogos em ordem de id,
 * simula o pagamento e, se algo falhar, libera de volta tudo o que já tinha reservado (Saga).
 */
export default function CartDrawer({ cart, user, onClose, onLogin, onDone, notify }) {
  const { items, remove, setDays, clear } = cart
  const [method, setMethod] = useState('PIX')
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState(null) // { kind: 'ok', saga } | { kind: 'fail', ... }
  const keyRef = useRef(null)
  const total = items.reduce((sum, item) => sum + Number(item.game.price_per_day || 0) * item.days, 0)

  // A mesma tentativa reenviada (ex.: queda de rede) reaproveita a chave; mudar o pedido gera outra
  const signature = useMemo(() => `${method}|${items.map((i) => `${i.game.id}:${i.days}`).join(',')}`, [items, method])
  useEffect(() => {
    keyRef.current = null
  }, [signature])

  useEffect(() => {
    const onKey = (event) => event.key === 'Escape' && !busy && onClose()
    window.addEventListener('keydown', onKey)
    document.body.style.overflow = 'hidden'
    return () => {
      window.removeEventListener('keydown', onKey)
      document.body.style.overflow = ''
    }
  }, [onClose, busy])

  async function checkout() {
    const own = items.filter((item) => isOwner(item.game, user))
    if (own.length) {
      own.forEach((item) => remove(item.game.id))
      notify(`Tiramos do carrinho ${own.length === 1 ? 'um anúncio seu' : 'anúncios seus'}: não dá para alugar o próprio jogo.`, 'error')
      return
    }
    if (!keyRef.current) keyRef.current = newIdempotencyKey()
    setBusy(true)
    setResult(null)
    try {
      const res = await api.rental.checkout({
        items: items.map((item) => ({ game_id: Number(item.game.id), rental_days: item.days })),
        payment_method: method,
        idempotency_key: keyRef.current,
        // Com Cognito o servidor usa o usuário do token; no modo local estes campos identificam o locatário
        renter_name: user.name,
        renter_email: user.email,
      })
      const body = res.body && typeof res.body === 'object' ? res.body : {}
      // O mesmo pedido ainda está em andamento no servidor (ex.: nova tentativa depois de uma queda
      // de rede). Mantém a chave: a próxima tentativa devolve o resultado dele, sem cobrar duas vezes.
      if (!res.ok && body.status === 'STARTED') {
        setResult({
          kind: 'fail',
          status: 'STARTED',
          message: 'Seu pedido ainda está sendo processado.',
          released: [],
          stuck: false,
          dropped: '',
          sagaId: body.saga_id,
        })
        return
      }
      keyRef.current = null
      if (res.ok) {
        setResult({ kind: 'ok', saga: res.body })
        clear()
        onDone?.()
        navigate('/conta')
        return
      }
      const failedId = body.failed_game_id
      const failedItem = items.find((item) => String(item.game.id) === String(failedId))
      const failedTitle = failedItem ? displayTitle(failedItem.game.title) : ''
      const released = (body.steps || [])
        .filter((step) => step.action === 'COMPENSATE' && step.status === 'COMPENSATED')
        .map((step) => items.find((item) => String(item.game.id) === String(step.game_id)))
        .filter(Boolean)
        .map((item) => displayTitle(item.game.title))
      const stuck = (body.steps || []).some((step) => step.status === 'COMPENSATION_FAILED')
      // Jogo que não dá mais para alugar sai do carrinho; os outros ficam para tentar de novo
      const drop = failedItem && [403, 404, 409].includes(res.status)
      if (drop) remove(failedItem.game.id)
      setResult({
        kind: 'fail',
        status: res.status,
        message: [401, 422].includes(res.status) ? res.error : checkoutFailureMessage(res.status, failedTitle),
        released,
        stuck,
        dropped: drop ? failedTitle : '',
        sagaId: body.saga_id,
      })
      onDone?.()
    } catch {
      setResult({ kind: 'fail', status: 'REDE', message: 'Sem conexão com o Jogaí. Tente de novo: o pedido não será duplicado.', released: [], stuck: false, dropped: '' })
    } finally {
      setBusy(false)
    }
  }

  const done = result?.kind === 'ok'

  return (
    <div className="overlay" onClick={() => !busy && onClose()}>
      <div className="sheet cart-sheet" role="dialog" aria-modal="true" aria-labelledby="cart-title" onClick={(event) => event.stopPropagation()}>
        <button className="sheet-close" type="button" onClick={onClose} disabled={busy} aria-label="Fechar carrinho">
          <Icon id="close" />
        </button>
        <div className="cart-body">
          {done ? (
            <Receipt saga={result.saga} onClose={onClose} />
          ) : (
            <>
              <span className="kicker">Seu pedido</span>
              <h3 id="cart-title">Carrinho</h3>

              {result?.kind === 'fail' && (
                <div className="cart-alert" role="alert">
                  <b>{result.message}</b>
                  {result.released.length > 0 && (
                    <p>
                      Nada foi cobrado. {result.released.length === 1 ? 'O jogo que já tinha sido reservado foi liberado' : 'Os jogos que já tinham sido reservados foram liberados'} automaticamente:{' '}
                      {result.released.join(', ')}.
                    </p>
                  )}
                  {result.status === 'STARTED' && (
                    <p>Aguarde alguns segundos e toque em Tentar de novo: se o pedido já tiver terminado, você vê o comprovante, sem cobrança duplicada. Ele também aparece em Minhas locações.</p>
                  )}
                  {result.released.length === 0 && !['REDE', 'STARTED'].includes(result.status) && <p>Nada foi cobrado e nenhum jogo ficou reservado.</p>}
                  {result.stuck && <p>Um jogo não pôde ser liberado agora; o administrador foi avisado pelos logs.</p>}
                  {result.dropped && <p>Tiramos {result.dropped} do carrinho. Os outros jogos continuam aqui para você tentar de novo.</p>}
                  {result.sagaId && <small className="mono">pedido {String(result.sagaId).slice(0, 8)}</small>}
                </div>
              )}

              {items.length === 0 ? (
                <div className="empty-state small">
                  <h3>Seu carrinho está vazio</h3>
                  <p>Junte vários jogos e alugue todos de uma vez.</p>
                  <button className="btn btn-ink" type="button" onClick={onClose}>
                    Ver jogos
                  </button>
                </div>
              ) : (
                <>
                  <ul className="cart-items">
                    {items.map(({ game, days }) => {
                      const title = displayTitle(game.title)
                      return (
                        <li key={game.id}>
                          <a className="th" href={`#/jogo/${game.id}`} onClick={onClose} aria-label={`Ver ${title}`}>
                            <GameImage game={game} title={title} crop />
                          </a>
                          <div className="cart-item-info">
                            <b>{title}</b>
                            <span className="meta">{brl(game.price_per_day)}/dia</span>
                            <div className="stepper small" role="group" aria-label={`Dias de ${title}`}>
                              <button type="button" disabled={busy || days <= MIN_DAYS} onClick={() => setDays(game.id, days - 1)} aria-label="Menos um dia">
                                −
                              </button>
                              <strong>
                                {days} {days === 1 ? 'dia' : 'dias'}
                              </strong>
                              <button type="button" disabled={busy || days >= MAX_DAYS} onClick={() => setDays(game.id, days + 1)} aria-label="Mais um dia">
                                +
                              </button>
                            </div>
                          </div>
                          <div className="cart-item-r">
                            <span className="price">{brl(Number(game.price_per_day || 0) * days)}</span>
                            <button type="button" className="link-btn" disabled={busy} onClick={() => remove(game.id)}>
                              Remover
                            </button>
                          </div>
                        </li>
                      )
                    })}
                  </ul>

                  <fieldset className="pay" disabled={busy}>
                    <legend>Forma de pagamento</legend>
                    {PAYMENT_METHODS.map(([value, label, hint]) => (
                      <label key={value} className={method === value ? 'on' : ''}>
                        <input type="radio" name="pay" value={value} checked={method === value} onChange={() => setMethod(value)} />
                        <span>{label}</span>
                        <small>{hint}</small>
                      </label>
                    ))}
                  </fieldset>

                  <div className="sheet-total">
                    <span>
                      Total · {items.length} {items.length === 1 ? 'jogo' : 'jogos'}
                    </span>
                    <strong>{brl(total)}</strong>
                  </div>

                  {user ? (
                    <button className="btn btn-brick wide" type="button" disabled={busy} onClick={checkout}>
                      {busy ? 'Reservando e pagando…' : result?.kind === 'fail' ? 'Tentar de novo' : 'Finalizar pedido'}
                    </button>
                  ) : (
                    <button className="btn btn-brick wide" type="button" onClick={onLogin}>
                      Entrar para finalizar
                    </button>
                  )}
                  <p className="fine">
                    Pagamento simulado, sem cobrança real. Se algum jogo não puder ser reservado, os outros são liberados na hora e nada é cobrado.
                  </p>
                </>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  )
}

function Receipt({ saga, onClose }) {
  const rentals = saga?.rentals || []
  return (
    <div className="receipt">
      <span className="kicker">Pedido confirmado</span>
      <h3 id="cart-title">Tudo certo! Os jogos são seus.</h3>
      <ul className="receipt-list">
        {rentals.map((rental) => (
          <li key={rental.rental_id}>
            <span>
              {displayTitle(rental.game_title)} · {rental.rental_days} {rental.rental_days === 1 ? 'dia' : 'dias'}
            </span>
            <b>{brl(rental.total_price)}</b>
          </li>
        ))}
      </ul>
      <div className="sheet-total">
        <span>Total pago ({PAYMENT_METHODS.find(([v]) => v === saga?.payment_method)?.[1] || 'simulado'})</span>
        <strong>{brl(saga?.total_price)}</strong>
      </div>
      <a className="btn btn-brick wide" href="#/conta" onClick={onClose}>
        Ver minhas locações
      </a>
      <p className="fine">Combine a retirada com quem anunciou. Devolva cada jogo pela sua conta quando terminar.</p>
    </div>
  )
}
