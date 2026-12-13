import GameImage from './BoxCover.jsx'
import Reveal from './Reveal.jsx'
import { Icon } from './Brand.jsx'
import { brl, displayTitle, km, ownerShort } from '../utils/format.js'
import { isOwner } from '../utils/ownership.js'

export default function GameCard({ game, user, featured = false, delay = 0, onRent, myRental, onReturn, returning = '', blocked = '', inCart, onAddToCart }) {
  const title = displayTitle(game.title)
  const available = game.status === 'AVAILABLE'
  const withMe = Boolean(myRental)
  const mine = isOwner(game, user)
  const href = `#/jogo/${game.id}`
  return (
    <Reveal as="article" className={`game ${featured ? 'feature' : ''} ${available || withMe || mine ? '' : 'out'} ${withMe ? 'mine' : ''} ${mine ? 'own' : ''}`} delay={delay}>
      <a className="art" href={href} aria-label={`Ver detalhes de ${title}`}>
        <GameImage game={game} title={title} />
        {game.distance_km !== undefined && (
          <span className="dist">
            <Icon id="pin" />a {km(game.distance_km)}
          </span>
        )}
        {mine ? (
          <span className="state own">Seu anúncio</span>
        ) : withMe ? (
          <span className="state mine">Com você</span>
        ) : (
          !available && <span className="state">{game.status === 'RENTED' ? 'Alugado' : 'Em pausa'}</span>
        )}
      </a>
      <div className="game-b">
        <h3>
          <a href={href}>{title}</a>
        </h3>
        <span className="meta">
          {game.category} · {mine ? 'anunciado por você' : `de ${ownerShort(game.owner_name)}`}
        </span>
        <Rating game={game} />
        {featured && <p className="desc">{game.description}</p>}
        <div className="row">
          <span className="price">
            {brl(game.price_per_day)} <small>/dia</small>
          </span>
          <div className="row-actions">
            <CartAction game={game} mine={mine} myRental={myRental} blocked={blocked} inCart={inCart} onAddToCart={onAddToCart} />
            <RentAction game={game} user={user} mine={mine} myRental={myRental} onRent={onRent} onReturn={onReturn} returning={returning} blocked={blocked} />
          </div>
        </div>
      </div>
    </Reveal>
  )
}

// Nota média (1–5) e quantidade de avaliações; some enquanto o jogo não tem nenhuma
export function Rating({ game, big = false }) {
  const count = Number(game.reviews_count || 0)
  if (!count || game.average_rating === null || game.average_rating === undefined) return null
  const avg = Number(game.average_rating)
  return (
    <span className={`rating ${big ? 'big' : ''}`} aria-label={`Nota ${avg.toLocaleString('pt-BR', { maximumFractionDigits: 1 })} de 5, ${count} ${count === 1 ? 'avaliação' : 'avaliações'}`}>
      <Icon id="star" />
      <b>{avg.toLocaleString('pt-BR', { minimumFractionDigits: 1, maximumFractionDigits: 1 })}</b>
      <small>
        ({count} {count === 1 ? 'avaliação' : 'avaliações'})
      </small>
    </span>
  )
}

// Botão "adicionar ao carrinho": só para jogo disponível, que não é seu nem está com você
export function CartAction({ game, mine, myRental, blocked = '', inCart, onAddToCart, big = false }) {
  if (!onAddToCart || mine || myRental || game.status !== 'AVAILABLE') return null
  const added = inCart?.(game.id)
  const label = added ? 'No carrinho' : 'Adicionar ao carrinho'
  if (big) {
    return (
      <button className="btn btn-line" type="button" disabled={added || Boolean(blocked)} onClick={() => onAddToCart(game)}>
        <Icon id="bag" />
        {label}
      </button>
    )
  }
  return (
    <button className={`cart-add ${added ? 'added' : ''}`} type="button" disabled={added || Boolean(blocked)} onClick={() => onAddToCart(game)} aria-label={`${label}: ${displayTitle(game.title)}`} title={blocked || label}>
      <Icon id="bag" />
      {added && <span aria-hidden="true">✓</span>}
    </button>
  )
}

// Botão principal do jogo, igual no card e na página de detalhes
// blocked: motivo para não deixar alugar ainda (ex.: fora do raio de atendimento); vira o texto do botão
export function RentAction({ game, user, mine, myRental, onRent, onReturn, returning = '', big = false, blocked = '' }) {
  const available = game.status === 'AVAILABLE'
  const cls = big ? 'btn btn-brick' : 'rent'
  if (mine) {
    return (
      <a className={big ? 'btn btn-ink' : 'rent manage'} href="#/conta/jogos">
        Gerenciar
      </a>
    )
  }
  if (myRental) {
    return (
      <button className={big ? 'btn btn-line' : 'rent give-back'} type="button" disabled={returning === myRental.rental_id} onClick={() => onReturn(myRental)}>
        {returning === myRental.rental_id ? 'Devolvendo…' : 'Devolver'}
      </button>
    )
  }
  return (
    <button className={cls} type="button" disabled={!available || Boolean(blocked)} onClick={() => onRent(game)}>
      {!available ? 'Indisponível' : blocked || (user ? 'Alugar' : 'Entrar para alugar')}
    </button>
  )
}
