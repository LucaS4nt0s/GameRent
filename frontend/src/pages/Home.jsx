import { useEffect, useMemo, useState } from 'react'
import { api } from '../api.js'
import BoxStory from '../components/BoxStory.jsx'
import CitySearch from '../components/CitySearch.jsx'
import GameCard from '../components/GameCard.jsx'
import Reveal from '../components/Reveal.jsx'
import Steps from '../components/Steps.jsx'
import { Logo } from '../components/Brand.jsx'
import { navigate } from '../router.js'

const POLL_MS = 5000

export default function Home({ loc, user, onRent, refreshKey, myRentals = [], onReturn, returning = '', inCart, onAddToCart }) {
  const { location } = loc
  const [radius, setRadius] = useState(10)
  const [games, setGames] = useState([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [category, setCategory] = useState('Todos')
  const [search, setSearch] = useState('')
  const [q, setQ] = useState('')

  // Busca por nome, descrição ou categoria: espera a pessoa parar de digitar antes de consultar
  useEffect(() => {
    const timer = setTimeout(() => setQ(search.trim()), 350)
    return () => clearTimeout(timer)
  }, [search])

  useEffect(() => {
    let stopped = false
    let timer
    async function load(first) {
      if (!first && document.hidden) {
        timer = setTimeout(() => load(false), POLL_MS)
        return
      }
      if (first) setLoading(true)
      try {
        const data = await api.catalog.nearby({ lat: location.lat, lon: location.lon, maxKm: radius, q: q || undefined })
        if (!stopped) {
          // Jogos pausados (MAINTENANCE) nunca aparecem na vitrine; o dono os vê em Meus jogos
          setGames(data.items.filter((g) => g.status !== 'MAINTENANCE'))
          setError('')
        }
      } catch (err) {
        if (!stopped && first) setError('Não conseguimos carregar o catálogo agora. Tente de novo em instantes.')
      } finally {
        if (!stopped && first) setLoading(false)
        if (!stopped) timer = setTimeout(() => load(false), POLL_MS)
      }
    }
    load(true)
    return () => {
      stopped = true
      clearTimeout(timer)
    }
  }, [location.lat, location.lon, radius, refreshKey, q])

  const categories = useMemo(() => ['Todos', ...new Set(games.map((g) => g.category))], [games])
  // Disponíveis primeiro (mantendo a ordem por distância), para o destaque ser um jogo alugável
  const shown = (category === 'Todos' ? games : games.filter((g) => g.category === category))
    .map((g, i) => [g, i])
    .sort(([a, i], [b, j]) => (a.status === 'AVAILABLE' ? 0 : 1) - (b.status === 'AVAILABLE' ? 0 : 1) || i - j)
    .map(([g]) => g)
  const available = games.filter((g) => g.status === 'AVAILABLE').length
  const city = location.source === 'gps' ? `perto de ${location.label}` : `em ${location.label.split(',')[0]}`
  const needsChoice = loc.needsChoice

  useEffect(() => {
    if (!categories.includes(category)) setCategory('Todos')
  }, [categories, category])

  return (
    <>
      <BoxStory cityLabel={needsChoice ? 'sua cidade' : location.label.split(',')[0]} onFindGames={() => document.getElementById('buscar')?.scrollIntoView({ behavior: 'smooth' })} />

      <section className="search-band" id="buscar">
        <div className="wrap">
          <Reveal className={`search-card ${needsChoice ? 'needs-city' : ''}`}>
            <div>
              <span className="kicker on-dark">{needsChoice ? 'Primeiro passo: onde você está?' : 'Busca por cidade ou CEP'}</span>
              <h2>
                Em que cidade é <em>a mesa</em> hoje?
              </h2>
              <p className="search-sub">
                {needsChoice
                  ? 'Escolha sua cidade, digite o CEP ou use o GPS para ver os jogos perto de você. Enquanto isso, mostramos jogos de São Paulo como exemplo.'
                  : 'Use o GPS do celular, escolha qualquer cidade do Brasil ou digite o CEP. Mostramos só a distância, nunca o endereço de quem aluga.'}
              </p>
            </div>
            <CitySearch
              location={location}
              locating={loc.locating}
              gpsError={loc.gpsError}
              onGps={loc.useGps}
              onCity={loc.useCity}
              radius={radius}
              onRadius={setRadius}
              onSearch={() => document.getElementById('catalogo')?.scrollIntoView({ behavior: 'smooth' })}
            />
          </Reveal>
        </div>
      </section>

      <section className="wrap" id="catalogo">
        <Reveal className="sec-head">
          <div>
            <span className="kicker">
              {loading ? 'Procurando jogos…' : needsChoice ? `Exemplo: ${available} ${available === 1 ? 'jogo disponível' : 'jogos disponíveis'} em São Paulo` : `${available} ${available === 1 ? 'jogo disponível' : 'jogos disponíveis'} ${city}`}
            </span>
            <h2>{needsChoice ? 'Escolha sua cidade para ver o que tem perto' : `Perto de você, até ${radius} km`}</h2>
            <label className="q-search">
              <span className="sr-only">Buscar jogo por nome</span>
              <input
                type="search"
                value={search}
                maxLength={100}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Buscar por nome, tema ou categoria"
                aria-label="Buscar jogo por nome, descrição ou categoria"
              />
            </label>
          </div>
          {categories.length > 2 && (
            <div className="filters" role="tablist" aria-label="Categoria">
              {categories.map((c) => (
                <button key={c} type="button" role="tab" aria-selected={category === c} className={`f ${category === c ? 'on' : ''}`} onClick={() => setCategory(c)}>
                  {c}
                </button>
              ))}
            </div>
          )}
        </Reveal>

        {error && <p className="empty">{error}</p>}
        {!error && !loading && shown.length === 0 && (
          <div className="empty-state">
            <h3>{q ? `Nada encontrado para "${q}"` : 'Nenhum jogo nesse raio ainda'}</h3>
            <p>{q ? 'Tente outra palavra, aumente a distância ou limpe a busca.' : 'Aumente a distância ou tente outra cidade. Se você tem jogos parados, que tal ser o primeiro a anunciar por aqui?'}</p>
            <div className="empty-actions">
              {q && (
                <button className="btn btn-line" type="button" onClick={() => setSearch('')}>
                  Limpar busca
                </button>
              )}
              {radius < 50 && (
                <button className="btn btn-ink" type="button" onClick={() => setRadius(50)}>
                  Buscar até 50 km
                </button>
              )}
              <a className="btn btn-line" href="#/conta/jogos">
                Anunciar meu jogo
              </a>
            </div>
          </div>
        )}
        {loading && games.length === 0 && (
          <div className="grid">
            {Array.from({ length: 4 }, (_, i) => (
              <div className="game skeleton" key={i} />
            ))}
          </div>
        )}
        {shown.length > 0 && (
          <div className="grid">
            {shown.map((game, i) => (
              <GameCard
                key={game.id}
                game={game}
                user={user}
                featured={i === 0 && shown.length >= 4}
                delay={(i % 4) * 0.07}
                onRent={onRent}
                myRental={myRentals.find((r) => r.game_id === game.id)}
                onReturn={onReturn}
                returning={returning}
                blocked={needsChoice ? 'Escolha sua cidade' : ''}
                inCart={inCart}
                onAddToCart={onAddToCart}
              />
            ))}
          </div>
        )}
      </section>

      <Steps />

      <section className="wrap">
        <Reveal className="cta-band" id="anunciar">
          <h2>Tem jogo parado na estante? Deixe outra mesa jogar e ganhe com isso.</h2>
          <button className="btn" type="button" onClick={() => navigate('/conta/jogos')}>
            Anunciar meu jogo
          </button>
          <div className="meeples" aria-hidden="true">
            {[0, 1, 2].map((i) => (
              <svg key={i} width="60" height="60">
                <use href="#meeple" />
              </svg>
            ))}
          </div>
        </Reveal>
        <footer className="site-footer">
          <div>
            <Logo />
            <p>Aluguel de jogos de tabuleiro entre pessoas da mesma cidade. Projeto de Sistemas Distribuídos, Unicamp, 2026.</p>
          </div>
          <div>
            <b>Alugar</b>
            <a href="#/" onClick={(e) => (e.preventDefault(), document.getElementById('catalogo')?.scrollIntoView({ behavior: 'smooth' }))}>
              Catálogo
            </a>
            <a href="#/" onClick={(e) => (e.preventDefault(), document.getElementById('como')?.scrollIntoView({ behavior: 'smooth' }))}>
              Como funciona
            </a>
          </div>
          <div>
            <b>Anunciar</b>
            <a href="#/conta/jogos">Anunciar um jogo</a>
            <a href="#/conta/jogos">Meus jogos</a>
          </div>
          <div>
            <b>Conta</b>
            <a href="#/conta">Minhas locações</a>
            <a href="#/conta/dados">Minha conta</a>
          </div>
        </footer>
      </section>
    </>
  )
}
