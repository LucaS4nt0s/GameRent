import { useEffect, useState } from 'react'
import { api } from '../api.js'
import { useAuth } from '../auth.jsx'
import { PASSWORD_RULES, passwordOk } from '../cognito.js'
import GameImage from '../components/BoxCover.jsx'
import { Icon } from '../components/Brand.jsx'
import ConfirmDialog from '../components/ConfirmDialog.jsx'
import PlacePicker from '../components/PlacePicker.jsx'
import { findPlace, isCep, loadCities, lookupCep, norm } from '../utils/places.js'
import { isOwner } from '../utils/ownership.js'
import { brl, daysLeft, displayTitle, dueDate, shortDate, STATUS_LABEL } from '../utils/format.js'

const POLL_MS = 5000
const CATEGORIES = ['Estratégia', 'Família', 'Festa', 'Cooperativo', 'Cartas', 'Infantil']

// Recarrega a cada POLL_MS e guarda o último erro, para a tela não ficar no skeleton para sempre
function usePolling(load, deps) {
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    let stopped = false
    let timer
    const tick = async () => {
      if (!document.hidden) {
        try {
          await load()
          if (!stopped) setError('')
        } catch (err) {
          if (!stopped) setError(err?.message || 'Falha ao carregar.')
        }
      }
      if (!stopped) timer = setTimeout(tick, POLL_MS)
    }
    tick()
    return () => {
      stopped = true
      clearTimeout(timer)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, attempt])
  return {
    error,
    retry: () => {
      setError('')
      setAttempt((n) => n + 1)
    },
  }
}

// Erro de carregamento: sem dados ainda, ocupa o lugar da lista; com dados, vira um aviso discreto
function LoadError({ error, hasData, what, onRetry }) {
  if (!error) return null
  if (hasData) {
    return (
      <p className="load-warn" role="status">
        Não conseguimos atualizar {what} agora.{' '}
        <button type="button" className="link-btn" onClick={onRetry}>
          Tentar novamente
        </button>
      </p>
    )
  }
  return (
    <div className="empty-state small error" role="alert">
      <h3>Não conseguimos carregar {what}</h3>
      <p>Verifique sua conexão. Se continuar, o serviço pode estar se recuperando de uma falha.</p>
      <button className="btn btn-ink" type="button" onClick={onRetry}>
        Tentar novamente
      </button>
    </div>
  )
}

const TABS = [
  ['locacoes', 'Minhas locações', '#/conta'],
  ['jogos', 'Meus jogos anunciados', '#/conta/jogos'],
  ['recebidas', 'Locações recebidas', '#/conta/recebidas'],
  ['dados', 'Minha conta', '#/conta/dados'],
]
export const ACCOUNT_SECTIONS = TABS.map(([id]) => id)

export default function Account({ section, notify, onChanged }) {
  const { user, logout } = useAuth()
  const tabs = TABS
  return (
    <main className="wrap acct">
      <aside className="side">
        <div className="who">
          <b>{user.name}</b>
          <small>{user.email}</small>
        </div>
        {tabs.map(([id, label, href]) => (
          <a key={id} href={href} className={section === id ? 'on' : ''} aria-current={section === id ? 'page' : undefined}>
            {label}
          </a>
        ))}
        {user.isAdmin && (
          <a href="#/admin" className="side-admin">
            Área do administrador
          </a>
        )}
        <button
          type="button"
          className="side-out"
          onClick={() => {
            // Sai da área logada antes de encerrar a sessão, senão a rota manda para o login
            window.location.hash = '/'
            setTimeout(logout, 0)
          }}
        >
          Sair
        </button>
      </aside>
      <section>
        {section === 'jogos' ? (
          <MyGames user={user} notify={notify} onChanged={onChanged} />
        ) : section === 'recebidas' ? (
          <ReceivedRentals user={user} notify={notify} onChanged={onChanged} />
        ) : section === 'dados' ? (
          <Profile />
        ) : (
          <MyRentals user={user} notify={notify} onChanged={onChanged} />
        )}
      </section>
    </main>
  )
}

function MyRentals({ user, notify, onChanged }) {
  const [rentals, setRentals] = useState(null)
  const [tab, setTab] = useState('now')
  const [busy, setBusy] = useState('')
  const [confirm, setConfirm] = useState(null)
  const [reviewing, setReviewing] = useState(null)

  const load = async () => {
    const data = await api.rental.listRentals({ renterEmail: user.email })
    setRentals(data.items.sort((a, b) => String(b.created_at).localeCompare(String(a.created_at))))
  }
  const { error, retry } = usePolling(load, [user.email])

  const active = (rentals || []).filter((r) => r.status === 'CONFIRMED')
  const past = (rentals || []).filter((r) => r.status !== 'CONFIRMED')
  const list = tab === 'now' ? active : past

  // Devolver e cancelar encerram a locação de vez: as duas passam pelo diálogo de confirmação
  function ask(rental, kind) {
    const title = displayTitle(rental.game_title)
    const cancel = kind === 'cancel'
    setConfirm({
      title: cancel ? `Cancelar a locação de ${title}?` : `Devolver ${title}?`,
      text: cancel
        ? 'Use se você desistiu antes de pegar o jogo. A locação fica como cancelada no histórico e o jogo volta para o catálogo.'
        : 'Confirme só depois de entregar o jogo para quem anunciou. A locação é encerrada e o jogo volta para o catálogo.',
      action: cancel ? 'Sim, cancelar locação' : 'Sim, devolver',
      busyLabel: cancel ? 'Cancelando…' : 'Devolvendo…',
      cancelLabel: cancel ? 'Manter locação' : 'Voltar',
      tone: cancel ? 'danger' : undefined,
      run: () => finish(rental, kind),
    })
  }

  async function finish(rental, kind) {
    setBusy(rental.rental_id)
    try {
      if (kind === 'cancel') {
        await api.rental.cancelRental(rental.rental_id)
        notify(`Locação de ${displayTitle(rental.game_title)} cancelada. O jogo voltou para o catálogo.`)
      } else {
        await api.rental.returnRental(rental.rental_id)
        notify(`Devolução de ${displayTitle(rental.game_title)} registrada. Obrigado!`)
      }
      setConfirm(null)
      await load().catch(() => {})
      onChanged?.() // atualiza o contador "Com você" do cabeçalho e o card na vitrine
    } catch (err) {
      notify(
        err.status === 409 && kind === 'cancel' ? 'Essa locação já foi encerrada e não pode mais ser cancelada.' : err.message,
        'error'
      )
      setConfirm(null)
      await load().catch(() => {})
    } finally {
      setBusy('')
    }
  }

  return (
    <>
      <h1>Minhas locações</h1>
      <p className="lead">O que está com você agora e o que você já devolveu.</p>
      <div className="tabs-mini" role="tablist">
        <button type="button" role="tab" aria-selected={tab === 'now'} className={`f ${tab === 'now' ? 'on' : ''}`} onClick={() => setTab('now')}>
          Com você ({active.length})
        </button>
        <button type="button" role="tab" aria-selected={tab === 'past'} className={`f ${tab === 'past' ? 'on' : ''}`} onClick={() => setTab('past')}>
          Histórico ({past.length})
        </button>
      </div>
      <LoadError error={error} hasData={rentals !== null} what="suas locações" onRetry={retry} />
      {rentals === null && !error && <div className="rental skeleton" />}
      {rentals !== null && list.length === 0 && (
        <div className="empty-state small">
          <h3>{tab === 'now' ? 'Nenhum jogo com você agora' : 'Nada no histórico ainda'}</h3>
          <p>Que tal escolher um jogo para a próxima partida?</p>
          <a className="btn btn-ink" href="#/">
            Ver jogos perto de mim
          </a>
        </div>
      )}
      {list.map((rental) => {
        const left = daysLeft(rental)
        const isActive = rental.status === 'CONFIRMED'
        const title = displayTitle(rental.game_title)
        return (
          <article className="rental" key={rental.rental_id}>
            <div className="th">
              <GameImage game={{ id: rental.game_id, title: rental.game_title }} title={title} crop />
            </div>
            <div>
              <h3>{title}</h3>
              <div className="meta">
                {rental.rental_days} {rental.rental_days === 1 ? 'dia' : 'dias'} · alugado em {shortDate(rental.created_at)}
                {!isActive && rental.returned_at && ` · devolvido em ${shortDate(rental.returned_at)}`}
                {rental.status === 'CANCELLED' && rental.cancelled_at && ` · cancelado em ${shortDate(rental.cancelled_at)}`}
              </div>
              {isActive && (
                <>
                  <div className="prog">
                    <i style={{ width: `${Math.min(100, Math.max(4, (1 - left / rental.rental_days) * 100))}%` }} />
                  </div>
                  <div className={`meta ${left < 0 ? 'late' : ''}`}>
                    {left > 1 ? `${left} dias restantes` : left === 1 ? 'Último dia: devolva até amanhã' : left === 0 ? 'Devolver hoje' : `Atrasado desde ${shortDate(dueDate(rental).toISOString())}`}
                  </div>
                </>
              )}
            </div>
            <div className="r">
              <span className={`pill ${isActive ? 'act' : 'done'}`}>{isActive ? 'Com você' : rental.status === 'CANCELLED' ? 'Cancelado' : 'Devolvido'}</span>
              <span className="price">{brl(rental.total_price)}</span>
              {isActive && (
                <div className="actions">
                  <button className="btn btn-line small" type="button" disabled={busy === rental.rental_id} onClick={() => ask(rental, 'return')}>
                    Devolver
                  </button>
                  <button className="btn btn-ghost small danger" type="button" disabled={busy === rental.rental_id} onClick={() => ask(rental, 'cancel')}>
                    Cancelar locação
                  </button>
                </div>
              )}
              {rental.status === 'COMPLETED' &&
                (rental.reviewed ? (
                  <span className="reviewed">
                    <Icon id="star" /> Avaliado
                  </span>
                ) : (
                  <button className="btn btn-brick small" type="button" onClick={() => setReviewing(rental)}>
                    Avaliar jogo
                  </button>
                ))}
            </div>
          </article>
        )
      })}
      <ConfirmDialog confirm={confirm} busy={Boolean(busy)} onClose={() => setConfirm(null)} />
      {reviewing && (
        <ReviewModal
          rental={reviewing}
          onClose={() => setReviewing(null)}
          onDone={async (message, kind) => {
            setReviewing(null)
            notify(message, kind)
            await load().catch(() => {})
            onChanged?.()
          }}
        />
      )}
    </>
  )
}

const RATING_LABEL = ['', 'Ruim', 'Fraco', 'Bom', 'Muito bom', 'Excelente']

// Avaliação 1–5 estrelas de uma locação devolvida (só quem alugou, uma vez por locação)
function ReviewModal({ rental, onClose, onDone }) {
  const [rating, setRating] = useState(0)
  const [hover, setHover] = useState(0)
  const [comment, setComment] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const title = displayTitle(rental.game_title)
  const shown = hover || rating

  useEffect(() => {
    const onKey = (event) => event.key === 'Escape' && !busy && onClose()
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [busy, onClose])

  async function submit(event) {
    event.preventDefault()
    if (!rating) {
      setError('Escolha de 1 a 5 estrelas.')
      return
    }
    setBusy(true)
    setError('')
    try {
      await api.rental.reviewRental(rental.rental_id, { rating, comment: comment.trim() })
      onDone(`Obrigado! Sua avaliação de ${title} já aparece na página do jogo.`)
    } catch (err) {
      if (err.status === 409) onDone('Essa locação já tinha sido avaliada.', 'error')
      else setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="overlay" onClick={() => !busy && onClose()}>
      <form className="confirm-box review-box" role="dialog" aria-modal="true" aria-labelledby="review-title" onClick={(e) => e.stopPropagation()} onSubmit={submit}>
        <h3 id="review-title">Como foi jogar {title}?</h3>
        <div className="star-pick" role="radiogroup" aria-label="Nota de 1 a 5 estrelas" onMouseLeave={() => setHover(0)}>
          {[1, 2, 3, 4, 5].map((n) => (
            <button
              key={n}
              type="button"
              role="radio"
              aria-checked={rating === n}
              aria-label={`${n} ${n === 1 ? 'estrela' : 'estrelas'}`}
              className={n <= shown ? 'on' : ''}
              onMouseEnter={() => setHover(n)}
              onClick={() => (setRating(n), setError(''))}
            >
              <Icon id="star" />
            </button>
          ))}
          <span className="star-label">{RATING_LABEL[shown] || 'Escolha a nota'}</span>
        </div>
        <label className="field wide">
          <span>Comentário (opcional)</span>
          <textarea rows="3" maxLength={500} value={comment} onChange={(e) => setComment(e.target.value)} placeholder="Estado da caixa, peças, se a partida rendeu…" />
          <small className="hint">{comment.length}/500 · Seu e-mail não aparece, só o seu nome.</small>
        </label>
        {error && <p className="form-error">{error}</p>}
        <div className="confirm-actions">
          <button className="btn btn-ghost" type="button" disabled={busy} onClick={onClose}>
            Agora não
          </button>
          <button className="btn btn-brick" type="submit" disabled={busy}>
            {busy ? 'Enviando…' : 'Enviar avaliação'}
          </button>
        </div>
      </form>
    </div>
  )
}

const EMPTY_FORM = { title: '', category: 'Estratégia', price_per_day: '', description: '', image_url: '', max_radius_km: '10' }
const RADIUS_PRESETS = [5, 10, 25, 50]

// Rotas de edição/exclusão ainda não publicadas no catalog-service respondem 404 "Not Found" ou 405
function notReady(err) {
  return err.status === 405 || (err.status === 404 && /^not found$/i.test(err.message))
}

function cityOf(label = '') {
  const match = String(label).match(/^(.+?), ([A-Z]{2})\b/)
  return match ? { city: match[1], uf: match[2] } : {}
}

function MyGames({ user, notify, onChanged }) {
  const [games, setGames] = useState(null)
  const [editing, setEditing] = useState(null) // null | 'new' | jogo em edição
  const [form, setForm] = useState(EMPTY_FORM)
  const [where, setWhere] = useState(null)
  // Texto digitado no PlacePicker sem escolher uma sugestão (resolvido no submit)
  const [placeText, setPlaceText] = useState('')
  const [locError, setLocError] = useState('')
  const [saving, setSaving] = useState(false)
  const [imgOk, setImgOk] = useState(true)
  const [confirming, setConfirming] = useState(null)
  const [busy, setBusy] = useState('')

  const load = async () => {
    const data = await api.catalog.listGames({ ownerId: user.id })
    setGames(data.items)
  }
  const { error, retry } = usePolling(load, [user.id])

  async function refresh() {
    await load().catch(() => {})
    onChanged?.()
  }

  function openNew() {
    setEditing('new')
    setForm(EMPTY_FORM)
    setWhere(null)
    setPlaceText('')
    setLocError('')
    setImgOk(true)
  }

  function openEdit(game) {
    setEditing(game)
    setForm({
      title: game.title || '',
      category: game.category || CATEGORIES[0],
      price_per_day: String(game.price_per_day ?? ''),
      description: game.description || '',
      image_url: game.image_url || '',
      max_radius_km: String(game.max_radius_km ?? 10),
    })
    setWhere(null)
    setPlaceText('')
    setLocError('')
    setImgOk(true)
    setConfirming(null)
    window.scrollTo({ top: 0, behavior: 'smooth' })
  }

  function close() {
    setEditing(null)
    setLocError('')
  }

  async function submit(event) {
    event.preventDefault()
    const isNew = editing === 'new'
    if (!form.title.trim() || !form.description.trim()) {
      notify('Preencha o nome e a descrição do jogo (não vale só espaços).', 'error')
      return
    }
    if (form.image_url.trim() && !imgOk) {
      notify('Não conseguimos abrir a foto desse link. Corrija o link ou deixe o campo vazio.', 'error')
      return
    }
    // Cidade/CEP digitado sem clicar na sugestão: resolve aqui, para não salvar sem o local novo
    let place = where
    const typed = placeText.trim()
    if (!place && typed) {
      try {
        if (isCep(typed)) {
          const found = await lookupCep(typed)
          place = { lat: found.lat, lon: found.lon, label: `${found.label} (CEP ${found.cep})` }
        } else {
          const city = findPlace(await loadCities(), typed)
          if (!city || norm(city.name) !== norm(typed.split(/[,(-]/)[0])) {
            throw new Error(`Não encontramos "${typed}". Escolha uma das sugestões da lista.`)
          }
          place = { lat: city.lat, lon: city.lon, label: city.label }
        }
        setWhere(place)
      } catch (err) {
        setLocError(err.message)
        return
      }
    }
    if (isNew && !place) {
      setLocError('Use o GPS ou escolha a cidade (ou CEP) onde o jogo fica, clicando em uma das sugestões.')
      return
    }
    const radius = Number(form.max_radius_km)
    if (!Number.isFinite(radius) || radius < 1 || radius > 200) {
      notify('O raio de atendimento precisa ficar entre 1 e 200 km.', 'error')
      return
    }
    const payload = {
      title: form.title.trim(),
      category: form.category,
      price_per_day: Number(form.price_per_day),
      description: form.description.trim(),
      image_url: form.image_url.trim() || (isNew ? undefined : null),
      max_radius_km: radius,
    }
    if (place) Object.assign(payload, { latitude: place.lat, longitude: place.lon }, cityOf(place.label))
    // Trava otimista (#64): o servidor recusa com 409 se o anúncio mudou desde que foi aberto
    if (!isNew && editing.version) payload.version = editing.version
    setSaving(true)
    try {
      if (isNew) {
        await api.catalog.createGame({ ...payload, owner_id: user.id, owner_name: user.name })
        notify(`${payload.title} já aparece no catálogo.`)
      } else {
        await api.catalog.updateGame(editing.id, payload)
        notify(`Anúncio de ${displayTitle(payload.title)} atualizado.`)
      }
      close()
      await refresh()
    } catch (err) {
      if (!isNew && err.status === 409) {
        notify(
          editing.status === 'RENTED' || /alugad/i.test(err.message)
            ? 'Esse jogo está alugado agora. Espere a devolução para editar o anúncio.'
            : 'Esse anúncio mudou desde que você abriu (outra aba ou uma reserva). Abra de novo para ver os dados atuais.',
          'error'
        )
        close()
        await refresh()
        return
      }
      notify(notReady(err) ? 'O servidor ainda não aceita edição de anúncios. Tente de novo mais tarde.' : err.message, 'error')
    } finally {
      setSaving(false)
    }
  }

  async function toggle(game) {
    const next = game.status === 'MAINTENANCE' ? 'AVAILABLE' : 'MAINTENANCE'
    setBusy(game.id)
    try {
      await api.catalog.updateStatus(game.id, next)
      notify(next === 'AVAILABLE' ? `${displayTitle(game.title)} voltou ao catálogo.` : `${displayTitle(game.title)} foi pausado e não aparece para aluguel.`)
      await refresh()
    } catch (err) {
      notify(err.message, 'error')
    } finally {
      setBusy('')
    }
  }

  async function remove(game) {
    setBusy(game.id)
    try {
      await api.catalog.deleteGame(game.id)
      notify(`${displayTitle(game.title)} foi excluído do Jogaí.`)
      setConfirming(null)
      if (editing && editing !== 'new' && editing.id === game.id) close()
      await refresh()
    } catch (err) {
      notify(
        err.status === 409 ? 'Esse jogo está alugado agora. Espere a devolução para excluir.' : notReady(err) ? 'O servidor ainda não aceita exclusão de anúncios. Tente de novo mais tarde.' : err.message,
        'error'
      )
    } finally {
      setBusy('')
    }
  }

  const isNew = editing === 'new'

  return (
    <>
      <div className="head-row">
        <div>
          <h1>Meus jogos</h1>
          <p className="lead">Anuncie os jogos da sua estante, edite quando quiser e pause quando for jogar.</p>
        </div>
        {!editing && (
          <button className="btn btn-brick" type="button" onClick={openNew}>
            Anunciar um jogo
          </button>
        )}
      </div>

      {editing && (
        <form className="lend-form" onSubmit={submit}>
          <h2 className="lend-title">{isNew ? 'Novo anúncio' : `Editar ${displayTitle(editing.title)}`}</h2>
          <div className="lend-grid">
            <div className="lend-fields">
              <label className="field wide">
                <span>Nome do jogo</span>
                <input value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} required placeholder="Ex.: Dixit" />
              </label>
              <label className="field">
                <span>Categoria</span>
                <select value={form.category} onChange={(e) => setForm({ ...form, category: e.target.value })}>
                  {[...new Set([...CATEGORIES, form.category])].map((c) => (
                    <option key={c}>{c}</option>
                  ))}
                </select>
              </label>
              <label className="field">
                <span>Preço por dia (R$)</span>
                <input type="number" min="1" step="0.5" value={form.price_per_day} onChange={(e) => setForm({ ...form, price_per_day: e.target.value })} required placeholder="15" />
              </label>
              <label className="field wide">
                <span>Descrição</span>
                <textarea rows="3" value={form.description} onChange={(e) => setForm({ ...form, description: e.target.value })} required placeholder="Para quantas pessoas, quanto tempo dura, estado da caixa…" />
              </label>
              <label className="field wide">
                <span>Link da foto da caixa (opcional)</span>
                <input
                  type="url"
                  pattern="https://.+"
                  title="Use um link https:// (ex.: https://site.com/foto.jpg)"
                  value={form.image_url}
                  onChange={(e) => {
                    setImgOk(true)
                    setForm({ ...form, image_url: e.target.value })
                  }}
                  placeholder="https://…/foto.jpg"
                />
              </label>
              <div className="field wide">
                <span>Onde o jogo fica{isNew ? '' : ' (deixe em branco para manter)'}</span>
                <PlacePicker
                  key={isNew ? 'new' : editing.id}
                  value={where}
                  onChange={setWhere}
                  onTextChange={setPlaceText}
                  error={locError}
                  onError={setLocError}
                  keepLabel={isNew ? '' : [editing.city, editing.uf].filter(Boolean).join(', ') || 'local já cadastrado'}
                />
                <small className="hint">Quem busca vê só a distância até o jogo, nunca o seu endereço.</small>
              </div>
              <div className="field wide">
                <span>Raio máximo de atendimento (km)</span>
                <div className="radius-pick">
                  {RADIUS_PRESETS.map((value) => (
                    <button
                      key={value}
                      type="button"
                      className={`f ${Number(form.max_radius_km) === value ? 'on' : ''}`}
                      onClick={() => setForm({ ...form, max_radius_km: String(value) })}
                    >
                      {value} km
                    </button>
                  ))}
                  <input
                    type="number"
                    min="1"
                    max="200"
                    step="1"
                    value={form.max_radius_km}
                    onChange={(e) => setForm({ ...form, max_radius_km: e.target.value })}
                    aria-label="Raio máximo de atendimento em km"
                    required
                  />
                </div>
                <small className="hint">Até onde você topa entregar ou receber quem aluga. O jogo só aparece para quem estiver dentro desse raio.</small>
              </div>
            </div>
            <div className="lend-preview">
              <span className="hint">Como vai aparecer</span>
              <div className="art">
                {form.image_url && imgOk ? (
                  <img className="photo" src={form.image_url} alt="" referrerPolicy="no-referrer" onError={() => setImgOk(false)} />
                ) : (
                  <GameImage game={{ id: isNew ? 0 : editing.id, title: form.title || 'Seu jogo' }} title={form.title || 'Seu jogo'} />
                )}
              </div>
              <b>{form.title || 'Nome do jogo'}</b>
              <span className="meta">
                {form.category} · {form.price_per_day ? `${brl(form.price_per_day)}/dia` : 'preço por dia'} · até {form.max_radius_km || '?'} km
              </span>
              {form.image_url && !imgOk && <p className="form-error">Não conseguimos abrir essa imagem. Confira o link.</p>}
            </div>
          </div>
          <div className="lend-actions">
            <button className="btn btn-ghost" type="button" onClick={close}>
              Cancelar
            </button>
            <button className="btn btn-brick" type="submit" disabled={saving || Boolean(form.image_url.trim() && !imgOk)}>
              {saving ? (isNew ? 'Publicando…' : 'Salvando…') : isNew ? 'Publicar anúncio' : 'Salvar alterações'}
            </button>
          </div>
        </form>
      )}

      <LoadError error={error} hasData={games !== null} what="seus jogos" onRetry={retry} />
      {games === null && !error && <div className="rental skeleton" />}
      {games !== null && games.length === 0 && !editing && (
        <div className="empty-state small">
          <h3>Você ainda não anunciou nenhum jogo</h3>
          <p>Leva um minuto: nome, preço por dia, uma foto e pronto.</p>
        </div>
      )}
      {(games || []).map((game) => {
        const title = displayTitle(game.title)
        const rented = game.status === 'RENTED'
        return (
          <article className={`rental ${confirming === game.id ? 'confirming' : ''}`} key={game.id}>
            <a className="th" href={`#/jogo/${game.id}`} aria-label={`Ver ${title}`}>
              <GameImage game={game} title={title} crop />
            </a>
            <div>
              <h3>
                <a href={`#/jogo/${game.id}`}>{title}</a>
              </h3>
              <div className="meta">
                {game.category} · {brl(game.price_per_day)}/dia
                {game.max_radius_km ? ` · atende até ${game.max_radius_km} km` : ''}
                {game.city ? ` · ${game.city}${game.uf ? `, ${game.uf}` : ''}` : ''}
              </div>
              {game.status === 'MAINTENANCE' && <div className="meta">Pausado: só você vê este anúncio.</div>}
              {rented && <div className="meta">Alugado agora: editar, pausar e excluir voltam depois da devolução.</div>}
              {confirming === game.id && (
                <div className="confirm-row" role="alert">
                  <span>Excluir {title} de vez? Isso não pode ser desfeito.</span>
                  <button className="btn btn-danger small" type="button" disabled={busy === game.id} onClick={() => remove(game)}>
                    {busy === game.id ? 'Excluindo…' : 'Sim, excluir'}
                  </button>
                  <button className="btn btn-ghost small" type="button" onClick={() => setConfirming(null)}>
                    Manter
                  </button>
                </div>
              )}
            </div>
            <div className="r">
              <span className={`pill ${game.status === 'AVAILABLE' ? 'act' : rented ? 'rented' : 'done'}`}>
                {rented ? `Alugado${game.current_renter_name ? ` por ${game.current_renter_name.split(' ')[0]}` : ''}` : STATUS_LABEL[game.status]}
              </span>
              <div className="actions">
                {!rented && (
                  <button className="btn btn-line small" type="button" disabled={busy === game.id} onClick={() => toggle(game)}>
                    {game.status === 'MAINTENANCE' ? 'Reativar' : 'Pausar'}
                  </button>
                )}
                <button
                  className="btn btn-line small"
                  type="button"
                  disabled={rented}
                  title={rented ? 'Não dá para editar enquanto o jogo está alugado' : undefined}
                  onClick={() => openEdit(game)}
                >
                  Editar
                </button>
                <button
                  className="btn btn-ghost small danger"
                  type="button"
                  disabled={rented}
                  title={rented ? 'Não dá para excluir enquanto o jogo está alugado' : undefined}
                  onClick={() => setConfirming(game.id)}
                >
                  Excluir
                </button>
              </div>
            </div>
          </article>
        )
      })}
    </>
  )
}

// Locações dos jogos do usuário: quem alugou, quando e em que situação
function ReceivedRentals({ user, notify, onChanged }) {
  const [rentals, setRentals] = useState(null)
  const [tab, setTab] = useState('now')
  const [confirm, setConfirm] = useState(null)
  const [busy, setBusy] = useState('')

  const load = async () => {
    const { items: mine } = await api.catalog.listGames({ ownerId: user.id })
    const ids = new Set(mine.map((g) => String(g.id)))
    let items
    try {
      items = (await api.rental.listRentals({ role: 'owner', ownerId: user.id })).items
    } catch {
      // rental-service sem o filtro por dono: busca jogo a jogo
      const lists = await Promise.all(mine.map((g) => api.rental.listRentals({ gameId: g.id }).then((r) => r.items)))
      items = lists.flat()
    }
    // Nunca mostra locação de jogo que não é do usuário, mesmo que o serviço devolva mais coisa.
    // Com owner_id gravado na locação (#65), o histórico continua mesmo depois de excluir o jogo;
    // locações antigas, sem owner_id, caem no filtro pelos jogos atuais.
    const mineRental = (r) => (r.owner_id ? isOwner(r, user) : ids.has(String(r.game_id)))
    setRentals(items.filter(mineRental).sort((a, b) => String(b.created_at).localeCompare(String(a.created_at))))
  }
  const { error, retry } = usePolling(load, [user.id])

  // O dono confirma que o jogo voltou para a estante (mesma rota de devolução do locatário)
  function askReturn(rental) {
    const title = displayTitle(rental.game_title)
    setConfirm({
      title: `${title} já voltou para você?`,
      text: `Confirme só depois de receber o jogo de ${rental.renter_name}. A locação é encerrada e o jogo volta a aparecer no catálogo.`,
      action: 'Sim, recebi o jogo',
      busyLabel: 'Confirmando…',
      run: async () => {
        setBusy(rental.rental_id)
        try {
          await api.rental.returnRental(rental.rental_id)
          notify(`Devolução de ${title} confirmada. O jogo voltou para o catálogo.`)
          setConfirm(null)
          await load().catch(() => {})
          onChanged?.()
        } catch (err) {
          notify(err.status === 409 ? 'Essa locação já tinha sido encerrada.' : err.message, 'error')
          setConfirm(null)
          await load().catch(() => {})
        } finally {
          setBusy('')
        }
      },
    })
  }

  const active = (rentals || []).filter((r) => r.status === 'CONFIRMED')
  const past = (rentals || []).filter((r) => r.status !== 'CONFIRMED')
  const list = tab === 'now' ? active : past
  const earned = (rentals || []).filter((r) => r.status !== 'CANCELLED').reduce((sum, r) => sum + Number(r.total_price || 0), 0)

  return (
    <>
      <h1>Locações recebidas</h1>
      <p className="lead">
        Quem alugou os seus jogos, por quanto tempo e o que já voltou.
        {rentals && rentals.length > 0 && <> Total recebido: <b>{brl(earned)}</b>.</>}
      </p>
      <div className="tabs-mini" role="tablist">
        <button type="button" role="tab" aria-selected={tab === 'now'} className={`f ${tab === 'now' ? 'on' : ''}`} onClick={() => setTab('now')}>
          Com alguém agora ({active.length})
        </button>
        <button type="button" role="tab" aria-selected={tab === 'past'} className={`f ${tab === 'past' ? 'on' : ''}`} onClick={() => setTab('past')}>
          Histórico ({past.length})
        </button>
      </div>
      <LoadError error={error} hasData={rentals !== null} what="as locações recebidas" onRetry={retry} />
      {rentals === null && !error && <div className="rental skeleton" />}
      {rentals !== null && list.length === 0 && (
        <div className="empty-state small">
          <h3>{tab === 'now' ? 'Nenhum jogo seu está alugado agora' : 'Nenhuma locação encerrada ainda'}</h3>
          <p>Quando alguém alugar um jogo seu, ele aparece aqui.</p>
          <a className="btn btn-ink" href="#/conta/jogos">
            Ver meus jogos
          </a>
        </div>
      )}
      {list.map((rental) => {
        const isActive = rental.status === 'CONFIRMED'
        const left = daysLeft(rental)
        const title = displayTitle(rental.game_title)
        return (
          <article className="rental" key={rental.rental_id}>
            <a className="th" href={`#/jogo/${rental.game_id}`} aria-label={`Ver ${title}`}>
              <GameImage game={{ id: rental.game_id, title: rental.game_title }} title={title} crop />
            </a>
            <div>
              <h3>{title}</h3>
              <div className="meta">
                Alugado por <b>{rental.renter_name}</b>
                {rental.renter_email ? ` (${rental.renter_email})` : ''}
              </div>
              <div className={`meta ${isActive && left < 0 ? 'late' : ''}`}>
                {shortDate(rental.created_at)} → {isActive ? `devolução até ${shortDate(dueDate(rental).toISOString())}` : rental.returned_at ? `devolvido em ${shortDate(rental.returned_at)}` : shortDate(dueDate(rental).toISOString())}
                {` · ${rental.rental_days} ${rental.rental_days === 1 ? 'dia' : 'dias'}`}
                {isActive && left < 0 ? ' · atrasado' : ''}
              </div>
            </div>
            <div className="r">
              <span className={`pill ${isActive ? 'rented' : 'done'}`}>{isActive ? 'Em andamento' : rental.status === 'CANCELLED' ? 'Cancelado' : 'Devolvido'}</span>
              <span className="price">{brl(rental.total_price)}</span>
              {isActive && (
                <button className="btn btn-line small" type="button" disabled={busy === rental.rental_id} onClick={() => askReturn(rental)}>
                  Confirmar devolução
                </button>
              )}
            </div>
          </article>
        )
      })}
      <ConfirmDialog confirm={confirm} busy={Boolean(busy)} onClose={() => setConfirm(null)} />
    </>
  )
}

function Profile() {
  const { user, updateName, provider } = useAuth()
  const [name, setName] = useState(user.name)
  const [saved, setSaved] = useState(false)
  const [nameError, setNameError] = useState('')

  // O nome pode mudar fora daqui (outra aba, renovação da sessão): acompanha o da sessão
  useEffect(() => {
    setName(user.name)
  }, [user.name])

  return (
    <>
      <h1>Minha conta</h1>
      <p className="lead">Seus dados de acesso ao Jogaí.</p>
      <form
        className="profile"
        onSubmit={(e) => {
          e.preventDefault()
          const clean = name.trim()
          if (!clean) {
            setNameError('Digite seu nome (não vale só espaços).')
            return
          }
          updateName(clean)
          setSaved(true)
        }}
      >
        <label className="field">
          <span>Nome</span>
          <input value={name} onChange={(e) => (setName(e.target.value), setSaved(false), setNameError(''))} disabled={provider === 'cognito'} required />
        </label>
        {nameError && <p className="form-error">{nameError}</p>}
        <label className="field">
          <span>E-mail</span>
          <input value={user.email} disabled />
        </label>
        <div className="field">
          <span>Tipo de conta</span>
          <p className="plain">{user.isAdmin ? 'Administrador' : 'Cliente'}</p>
        </div>
        {provider !== 'cognito' && (
          <button className="btn btn-ink" type="submit">
            {saved ? 'Salvo' : 'Salvar'}
          </button>
        )}
      </form>
      {provider === 'cognito' && <ChangePassword />}
    </>
  )
}

// Troca de senha no Amazon Cognito (ChangePassword com o access_token da sessão)
function ChangePassword() {
  const { changePassword } = useAuth()
  const [current, setCurrent] = useState('')
  const [next, setNext] = useState('')
  const [again, setAgain] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [done, setDone] = useState(false)

  async function submit(event) {
    event.preventDefault()
    setDone(false)
    if (!passwordOk(next)) {
      setError('A senha nova precisa ter 8 caracteres ou mais, com maiúscula, minúscula e número.')
      return
    }
    if (next !== again) {
      setError('A confirmação não bate com a senha nova.')
      return
    }
    if (next === current) {
      setError('A senha nova precisa ser diferente da atual.')
      return
    }
    setBusy(true)
    setError('')
    try {
      await changePassword(current, next)
      setCurrent('')
      setNext('')
      setAgain('')
      setDone(true)
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <form className="profile password-form" onSubmit={submit}>
      <h2>Alterar senha</h2>
      <label className="field">
        <span>Senha atual</span>
        <input type="password" value={current} onChange={(e) => (setCurrent(e.target.value), setError(''), setDone(false))} required autoComplete="current-password" />
      </label>
      <label className="field">
        <span>Senha nova</span>
        <input type="password" value={next} onChange={(e) => (setNext(e.target.value), setError(''), setDone(false))} required autoComplete="new-password" />
      </label>
      <ul className="pw-rules" aria-label="Regras da senha">
        {PASSWORD_RULES.map(([label, test]) => (
          <li key={label} className={next && test(next) ? 'ok' : ''}>
            {label}
          </li>
        ))}
      </ul>
      <label className="field">
        <span>Confirme a senha nova</span>
        <input type="password" value={again} onChange={(e) => (setAgain(e.target.value), setError(''), setDone(false))} required autoComplete="new-password" />
      </label>
      {error && <p className="form-error">{error}</p>}
      {done && (
        <p className="form-info" role="status">
          Senha alterada. Use a nova no próximo login.
        </p>
      )}
      <button className="btn btn-ink" type="submit" disabled={busy}>
        {busy ? 'Alterando…' : 'Alterar senha'}
      </button>
    </form>
  )
}
