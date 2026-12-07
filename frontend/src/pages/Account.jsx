import { useEffect, useState } from 'react'
import { api } from '../api.js'
import { useAuth } from '../auth.jsx'
import GameImage from '../components/BoxCover.jsx'
import PlacePicker from '../components/PlacePicker.jsx'
import { findPlace, isCep, loadCities, lookupCep, norm } from '../utils/places.js'
import { isOwner } from '../utils/ownership.js'
import { brl, daysLeft, displayTitle, dueDate, shortDate, STATUS_LABEL } from '../utils/format.js'

const POLL_MS = 5000
const CATEGORIES = ['Estratégia', 'Família', 'Festa', 'Cooperativo', 'Cartas', 'Infantil']

function usePolling(load, deps) {
  useEffect(() => {
    let stopped = false
    let timer
    const tick = async () => {
      if (!document.hidden) await load().catch(() => {})
      if (!stopped) timer = setTimeout(tick, POLL_MS)
    }
    tick()
    return () => {
      stopped = true
      clearTimeout(timer)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps)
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
          <ReceivedRentals user={user} />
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

  const load = async () => {
    const data = await api.rental.listRentals({ renterEmail: user.email })
    setRentals(data.items.sort((a, b) => String(b.created_at).localeCompare(String(a.created_at))))
  }
  usePolling(load, [user.email])

  const active = (rentals || []).filter((r) => r.status === 'CONFIRMED')
  const past = (rentals || []).filter((r) => r.status !== 'CONFIRMED')
  const list = tab === 'now' ? active : past

  async function giveBack(rental) {
    setBusy(rental.rental_id)
    try {
      await api.rental.returnRental(rental.rental_id)
      notify(`Devolução de ${displayTitle(rental.game_title)} registrada. Obrigado!`)
      await load()
      onChanged?.() // atualiza o contador "Com você" do cabeçalho e o card na vitrine
    } catch (err) {
      notify(err.message, 'error')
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
      {rentals === null && <div className="rental skeleton" />}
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
                <button className="btn btn-line small" type="button" disabled={busy === rental.rental_id} onClick={() => giveBack(rental)}>
                  {busy === rental.rental_id ? 'Devolvendo…' : 'Devolver'}
                </button>
              )}
            </div>
          </article>
        )
      })}
    </>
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
  usePolling(load, [user.id])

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
        notify('Esse anúncio mudou desde que você abriu (outra aba ou uma reserva). Abra de novo para ver os dados atuais.', 'error')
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
            <button className="btn btn-brick" type="submit" disabled={saving}>
              {saving ? (isNew ? 'Publicando…' : 'Salvando…') : isNew ? 'Publicar anúncio' : 'Salvar alterações'}
            </button>
          </div>
        </form>
      )}

      {games === null && <div className="rental skeleton" />}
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
                <button className="btn btn-line small" type="button" onClick={() => openEdit(game)}>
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
function ReceivedRentals({ user }) {
  const [rentals, setRentals] = useState(null)
  const [tab, setTab] = useState('now')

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
  usePolling(load, [user.id])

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
      {rentals === null && <div className="rental skeleton" />}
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
            </div>
          </article>
        )
      })}
    </>
  )
}

function Profile() {
  const { user, updateName, provider } = useAuth()
  const [name, setName] = useState(user.name)
  const [saved, setSaved] = useState(false)
  return (
    <>
      <h1>Minha conta</h1>
      <p className="lead">Seus dados de acesso ao Jogaí.</p>
      <form
        className="profile"
        onSubmit={(e) => {
          e.preventDefault()
          updateName(name.trim())
          setSaved(true)
        }}
      >
        <label className="field">
          <span>Nome</span>
          <input value={name} onChange={(e) => (setName(e.target.value), setSaved(false))} disabled={provider === 'cognito'} required />
        </label>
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
    </>
  )
}
