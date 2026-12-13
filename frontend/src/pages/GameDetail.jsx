import { useEffect, useState } from 'react'
import { api } from '../api.js'
import GameImage from '../components/BoxCover.jsx'
import { Icon } from '../components/Brand.jsx'
import { CartAction, Rating, RentAction } from '../components/GameCard.jsx'
import { brl, displayTitle, km, ownerShort, shortDate, STATUS_LABEL } from '../utils/format.js'
import { isOwner } from '../utils/ownership.js'

const POLL_MS = 5000

export default function GameDetail({ id, user, loc, refreshKey, myRentals = [], onRent, onReturn, returning = '', inCart, onAddToCart }) {
  const [game, setGame] = useState(null)
  const [distance, setDistance] = useState(null)
  // 'checking' | 'in' (dentro dos dois raios) | 'out' (fora) | 'unknown' (busca falhou: não bloqueia)
  const [reach, setReach] = useState('checking')
  const [error, setError] = useState('')
  const [reviews, setReviews] = useState(null)
  const { lat, lon } = loc.location

  // Trocou de jogo (#/jogo/1 -> #/jogo/2): não mostra nada do anterior enquanto carrega
  useEffect(() => {
    setGame(null)
    setError('')
    setDistance(null)
    setReviews(null)
  }, [id])

  useEffect(() => {
    let alive = true
    api.catalog
      .reviews(id)
      .then((items) => alive && setReviews(Array.isArray(items) ? items : []))
      .catch(() => alive && setReviews([]))
    return () => {
      alive = false
    }
  }, [id, refreshKey])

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
  // A busca por proximidade já aplica o raio do locador (max_radius_km): se o jogo não volta, está fora.
  useEffect(() => {
    let alive = true
    setDistance(null)
    if (loc.needsChoice) {
      // Ainda sem cidade escolhida: não calcula distância a partir do local padrão
      setReach('unknown')
      return undefined
    }
    setReach('checking')
    api.catalog
      .nearby({ lat, lon, maxKm: 500 })
      .then((data) => {
        if (!alive) return
        const hit = data.items.find((g) => String(g.id) === String(id))
        setDistance(hit ? hit.distance_km : null)
        setReach(hit ? 'in' : 'out')
      })
      .catch(() => alive && setReach('unknown'))
    return () => {
      alive = false
    }
  }, [id, lat, lon, loc.needsChoice])

  if (error === 'notfound') {
    return (
      <main className="wrap denied">
        <h1>Jogo indisponível</h1>
        <p className="lead">Esse anúncio não existe mais, foi removido ou está pausado pelo dono.</p>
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
  const paused = game.status === 'MAINTENANCE'
  // Jogo pausado não aparece na busca por proximidade, então não é "fora da região": é pausa do dono
  const blocked = paused ? 'Em pausa' : loc.needsChoice ? 'Escolha sua cidade' : reach === 'out' ? 'Fora da sua região' : reach === 'checking' ? 'Verificando…' : ''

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
          <Rating game={game} big />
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
            <div className="detail-actions">
              <CartAction big game={game} mine={mine} myRental={myRental} blocked={blocked} inCart={inCart} onAddToCart={onAddToCart} />
              <RentAction big game={game} user={user} mine={mine} myRental={myRental} onRent={onRent} onReturn={onReturn} returning={returning} blocked={blocked} />
            </div>
          </div>
          {mine && <p className="hint">Este jogo é seu: edite, pause ou exclua em Meus jogos.</p>}
          {!mine && paused && <p className="hint">O dono pausou este anúncio por enquanto. Ele volta a aparecer no catálogo quando for reativado.</p>}
          {!mine && !myRental && game.status === 'RENTED' && <p className="hint">Alguém está com esse jogo agora. Volte em alguns dias.</p>}
          {!mine && !myRental && loc.needsChoice && <p className="hint">Escolha sua cidade ou CEP no topo da página para ver a distância e se o jogo chega até você.</p>}
          {!mine && !myRental && !paused && !loc.needsChoice && reach === 'out' && (
            <p className="hint">
              Esse jogo fica fora da área atendida pelo dono{game.max_radius_km ? ` (até ${game.max_radius_km} km)` : ''}. Troque a cidade no topo da página se for buscar em outro lugar.
            </p>
          )}
          <p className="fine">Mostramos só a distância até o jogo, nunca o endereço de quem anuncia.</p>
        </div>
      </div>
      <Reviews reviews={reviews} />
    </main>
  )
}

function Reviews({ reviews }) {
  if (reviews === null) return null
  return (
    <section className="reviews" aria-labelledby="reviews-title">
      <h2 id="reviews-title">Avaliações de quem alugou</h2>
      {reviews.length === 0 ? (
        <p className="muted">Ninguém avaliou este jogo ainda. Alugue e conte como foi a partida.</p>
      ) : (
        <ul>
          {reviews.map((review) => (
            <li key={review.review_id}>
              <div className="review-head">
                <Stars value={review.rating} />
                <b>{review.reviewer_name}</b>
                <small>{shortDate(review.created_at)}</small>
              </div>
              {review.comment && <p>{review.comment}</p>}
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}

export function Stars({ value }) {
  const n = Math.round(Number(value) || 0)
  return (
    <span className="stars" aria-label={`${n} de 5 estrelas`}>
      {[1, 2, 3, 4, 5].map((i) => (
        <svg key={i} className={i <= n ? 'on' : ''} aria-hidden="true">
          <use href="#star" />
        </svg>
      ))}
    </span>
  )
}
