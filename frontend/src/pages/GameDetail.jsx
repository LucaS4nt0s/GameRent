import { useEffect, useState } from 'react'
import { api } from '../api.js'
import GameImage from '../components/BoxCover.jsx'
import { Icon } from '../components/Brand.jsx'
import { RentAction } from '../components/GameCard.jsx'
import { brl, displayTitle, km, ownerShort, STATUS_LABEL } from '../utils/format.js'
import { isOwner } from '../utils/ownership.js'

const POLL_MS = 5000

export default function GameDetail({ id, user, loc, refreshKey, myRentals = [], onRent, onReturn, returning = '' }) {
  const [game, setGame] = useState(null)
  const [distance, setDistance] = useState(null)
  const [error, setError] = useState('')
  const { lat, lon } = loc.location

  useEffect(() => {
    let stopped = false
    let timer
    async function load(first) {
      if (!first && document.hidden) {
        timer = setTimeout(() => load(false), POLL_MS)
        return
      }
      try {
        const data = await api.catalog.getGame(id)
        if (!stopped) {
          setGame(data)
          setError('')
        }
      } catch (err) {
        if (!stopped) setError(err.status === 404 || err.status === 422 ? 'notfound' : 'Não conseguimos carregar este jogo agora. Tente de novo em instantes.')
      }
      if (!stopped) timer = setTimeout(() => load(false), POLL_MS)
    }
    load(true)
    return () => {
      stopped = true
      clearTimeout(timer)
    }
  }, [id, refreshKey])

  // A API pública não expõe a posição do jogo: a distância vem da busca por proximidade
  useEffect(() => {
    let alive = true
    setDistance(null)
    api.catalog
      .nearby({ lat, lon, maxKm: 500 })
      .then((data) => {
        const hit = data.items.find((g) => String(g.id) === String(id))
        if (alive && hit) setDistance(hit.distance_km)
      })
      .catch(() => {})
    return () => {
      alive = false
    }
  }, [id, lat, lon])

  if (error === 'notfound') {
    return (
      <main className="wrap denied">
        <h1>Jogo não encontrado</h1>
        <p className="lead">Esse anúncio não existe mais ou foi removido pelo dono.</p>
        <a className="btn btn-ink" href="#/">
          Voltar ao catálogo
        </a>
      </main>
    )
  }

  if (!game) {
    return (
      <main className="wrap detail">
        <a className="back" href="#/">
          ← Catálogo
        </a>
        {error ? <p className="empty">{error}</p> : <div className="detail-grid"><div className="detail-art skeleton" /><div className="rental skeleton" /></div>}
      </main>
    )
  }

  const title = displayTitle(game.title)
  const mine = isOwner(game, user)
  const myRental = myRentals.find((r) => String(r.game_id) === String(game.id))
  const place = [game.city, game.uf].filter(Boolean).join(', ')
  const status = myRental ? 'Com você' : STATUS_LABEL[game.status] || game.status

  return (
    <main className="wrap detail">
      <a className="back" href="#/">
        ← Catálogo
      </a>
      <div className="detail-grid">
        <div className="detail-art">
          <GameImage game={game} title={title} />
          {mine && <span className="state own">Seu anúncio</span>}
        </div>
        <div className="detail-body">
          <span className="kicker">{game.category}</span>
          <h1>{title}</h1>
          {title !== game.title && <p className="sub">{game.title}</p>}
          <div className="detail-facts">
            <span className={`pill ${myRental || game.status === 'AVAILABLE' ? 'act' : game.status === 'RENTED' ? 'rented' : 'done'}`}>{status}</span>
            {(place || distance !== null) && (
              <span className="fact">
                <Icon id="pin" />
                {[place, distance !== null ? `a ${km(distance)} de você` : ''].filter(Boolean).join(' · ')}
              </span>
            )}
            {game.max_radius_km ? <span className="fact">Atende até {game.max_radius_km} km</span> : null}
            <span className="fact">{mine ? 'Anunciado por você' : `Anunciado por ${ownerShort(game.owner_name)}`}</span>
          </div>
          <p className="desc">{game.description}</p>
          <div className="detail-buy">
            <span className="price">
              {brl(game.price_per_day)} <small>/dia</small>
            </span>
            <RentAction big game={game} mine={mine} myRental={myRental} onRent={onRent} onReturn={onReturn} returning={returning} />
          </div>
          {mine && <p className="hint">Este jogo é seu: edite, pause ou exclua em Meus jogos.</p>}
          {!mine && !myRental && game.status === 'RENTED' && <p className="hint">Alguém está com esse jogo agora. Volte em alguns dias.</p>}
          <p className="fine">Mostramos só a distância até o jogo, nunca o endereço de quem anuncia.</p>
        </div>
      </div>
    </main>
  )
}
