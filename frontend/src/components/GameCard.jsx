import GameImage from './BoxCover.jsx'
import Reveal from './Reveal.jsx'
import { Icon } from './Brand.jsx'
import { brl, displayTitle, km, ownerShort } from '../utils/format.js'
import { isOwner } from '../utils/ownership.js'

export default function GameCard({ game, user, featured = false, delay = 0, onRent, myRental, onReturn, returning = '' }) {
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
        {featured && <p className="desc">{game.description}</p>}
        <div className="row">
          <span className="price">
            {brl(game.price_per_day)} <small>/dia</small>
          </span>
          <RentAction game={game} user={user} mine={mine} myRental={myRental} onRent={onRent} onReturn={onReturn} returning={returning} />
        </div>
      </div>
    </Reveal>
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
