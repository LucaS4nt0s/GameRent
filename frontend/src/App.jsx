import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from './api.js'
import { AuthProvider, useAuth } from './auth.jsx'
import { useCart } from './cart.js'
import { Icons } from './components/Brand.jsx'
import CartDrawer from './components/CartDrawer.jsx'
import ConfirmDialog from './components/ConfirmDialog.jsx'
import Header from './components/Header.jsx'
import RentModal from './components/RentModal.jsx'
import { useUserLocation } from './utils/location.js'
import { brl, displayTitle } from './utils/format.js'
import { here, loginPath, navigate, safeNext, useRoute } from './router.js'
import { isOwner } from './utils/ownership.js'
import Account, { ACCOUNT_SECTIONS } from './pages/Account.jsx'
import Admin from './pages/Admin.jsx'
import GameDetail from './pages/GameDetail.jsx'
import Home from './pages/Home.jsx'
import Login from './pages/Login.jsx'
import NotFound from './pages/NotFound.jsx'

export default function App() {
  return (
    <AuthProvider>
      <Icons />
      <Shell />
    </AuthProvider>
  )
}

function Shell() {
  const { path, params } = useRoute()
  const { user, logout } = useAuth()
  const loc = useUserLocation()
  const [renting, setRenting] = useState(null)
  const [rentDays, setRentDays] = useState(2)
  const cart = useCart(user?.id || user?.email || null)
  const [cartOpen, setCartOpen] = useState(false)
  const [confirm, setConfirm] = useState(null)
  const [confirmBusy, setConfirmBusy] = useState(false)
  const [busy, setBusy] = useState(false)
  const [refreshKey, setRefreshKey] = useState(0)
  const [myRentals, setMyRentals] = useState([])
  const [returning, setReturning] = useState('')
  const [toasts, setToasts] = useState([])
  const toastId = useRef(0)

  const notify = useCallback((text, kind = 'ok') => {
    const id = ++toastId.current
    setToasts((list) => [...list, { id, text, kind }])
    setTimeout(() => setToasts((list) => list.filter((t) => t.id !== id)), kind === 'error' ? 7000 : 4500)
  }, [])

  // Locações em andamento do usuário: o card do jogo e o cabeçalho mostram "com você" e o botão Devolver
  useEffect(() => {
    if (!user) {
      setMyRentals([])
      return undefined
    }
    let stopped = false
    let timer
    const load = async () => {
      if (!document.hidden) {
        try {
          const data = await api.rental.listRentals({ renterEmail: user.email, status: 'CONFIRMED' })
          if (!stopped) setMyRentals(data.items.filter((r) => r.status === 'CONFIRMED'))
        } catch {
          // mantém a última lista; o erro aparece nas próprias telas
        }
      }
      if (!stopped) timer = setTimeout(load, 5000)
    }
    load()
    return () => {
      stopped = true
      clearTimeout(timer)
    }
  }, [user, refreshKey])

  // Devolver não tem volta: pede confirmação antes de encerrar a locação
  function giveBack(rental) {
    const title = displayTitle(rental.game_title)
    setConfirm({
      title: `Devolver ${title}?`,
      text: 'Confirme só depois de entregar o jogo para quem anunciou. A locação é encerrada e o jogo volta para o catálogo.',
      action: 'Sim, devolver',
      busyLabel: 'Devolvendo…',
      run: async () => {
        setConfirmBusy(true)
        setReturning(rental.rental_id)
        try {
          await api.rental.returnRental(rental.rental_id)
          notify(`Devolução de ${title} registrada. Obrigado!`)
          setRefreshKey((k) => k + 1)
          setConfirm(null)
        } catch (err) {
          notify(err.message, 'error')
        } finally {
          setConfirmBusy(false)
          setReturning('')
        }
      },
    })
  }

  // Volta para o aluguel pendente depois do login, na mesma tela onde ele começou (catálogo ou #/jogo/:id).
  // Se a pessoa for para outra tela sem concluir, o aluguel pendente é descartado.
  useEffect(() => {
    if (path === '/entrar') return
    try {
      const pending = JSON.parse(sessionStorage.getItem('jogai.pendingRent') || 'null')
      if (!pending) return
      if ((pending.from || '/').split('?')[0] !== path) {
        sessionStorage.removeItem('jogai.pendingRent')
        return
      }
      if (!user) return
      sessionStorage.removeItem('jogai.pendingRent')
      if (isOwner(pending.game, user)) notify('Esse anúncio é seu: não dá para alugar o próprio jogo.', 'error')
      else {
        setRentDays(Number(pending.days) || 2)
        setRenting(pending.game)
      }
    } catch {
      // ignora
    }
  }, [user, path, notify])

  // Anúncios do próprio usuário não ficam no carrinho (ex.: montou o carrinho antes de entrar)
  useEffect(() => {
    if (!user || !cart.synced) return
    cart.items.filter((item) => isOwner(item.game, user)).forEach((item) => cart.remove(item.game.id))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user, cart.synced, cart.items])

  // Sem login, guarda o jogo (e os dias escolhidos) e manda para entrar ou criar conta
  function askLogin(game, days) {
    const from = here()
    try {
      sessionStorage.setItem('jogai.pendingRent', JSON.stringify({ game, from, days }))
    } catch {
      // ignora
    }
    navigate(loginPath(from))
  }

  function startRent(game) {
    if (!user) {
      askLogin(game)
      return
    }
    if (isOwner(game, user)) {
      notify('Esse anúncio é seu: gerencie em Meus jogos.', 'error')
      return
    }
    setRentDays(2)
    setRenting(game)
  }

  function addToCart(game) {
    if (isOwner(game, user)) {
      notify('Esse anúncio é seu: não dá para alugar o próprio jogo.', 'error')
      return
    }
    const reason = cart.add(game)
    if (reason) notify(reason, 'error')
    else notify(`${displayTitle(game.title)} entrou no carrinho.`)
  }

  function addRentingToCart(days) {
    const game = renting
    if (isOwner(game, user)) {
      setRenting(null)
      notify('Esse anúncio é seu: não dá para alugar o próprio jogo.', 'error')
      return
    }
    const reason = cart.add(game, days)
    if (reason) {
      notify(reason, 'error')
      return
    }
    setRenting(null)
    notify(`${displayTitle(game.title)} entrou no carrinho por ${days} ${days === 1 ? 'dia' : 'dias'}.`)
  }

  async function confirmRent(days) {
    if (!user) {
      const game = renting
      setRenting(null)
      askLogin(game, days)
      return
    }
    if (isOwner(renting, user)) {
      setRenting(null)
      notify('Esse anúncio é seu: não dá para alugar o próprio jogo.', 'error')
      return
    }
    setBusy(true)
    try {
      const data = await api.rental.createRental({
        game_id: renting.id,
        renter_name: user.name,
        renter_email: user.email,
        rental_days: days,
      })
      setRenting(null)
      setRefreshKey((k) => k + 1)
      notify(`Pronto! ${displayTitle(data.game_title)} é seu por ${data.rental_days} ${data.rental_days === 1 ? 'dia' : 'dias'} (${brl(data.total_price)}). Acompanhe em Minhas locações.`)
    } catch (err) {
      notify(err.status === 409 ? 'Alguém acabou de reservar esse jogo. Escolha outro ou tente mais tarde.' : err.message, 'error')
      setRefreshKey((k) => k + 1)
      if (err.status === 409) setRenting(null)
    } finally {
      setBusy(false)
    }
  }

  let page
  let variant = 'light'
  if (path === '/entrar') {
    const next = safeNext(params.get('next'))
    page = user ? <Redirect to={next} /> : <Login next={next} />
  } else if (path === '/conta' || path.startsWith('/conta/')) {
    const section = path.split('/')[2] || 'locacoes'
    if (!ACCOUNT_SECTIONS.includes(section) || path.split('/').length > 3) page = <NotFound />
    else page = user ? <Account section={section} notify={notify} onChanged={() => setRefreshKey((k) => k + 1)} /> : <Redirect to={loginPath(path)} />
  } else if (/^\/jogo\/\d+$/.test(path)) {
    page = (
      <GameDetail
        id={path.split('/')[2]}
        user={user}
        loc={loc}
        refreshKey={refreshKey}
        myRentals={myRentals}
        onRent={startRent}
        onReturn={giveBack}
        returning={returning}
        inCart={cart.has}
        onAddToCart={addToCart}
      />
    )
  } else if (path === '/admin') {
    variant = 'admin'
    page = !user ? (
      <Redirect to={loginPath('/admin')} />
    ) : user.isAdmin ? (
      <Admin notify={notify} />
    ) : (
      <main className="wrap denied">
        <h1>Área restrita</h1>
        <p className="lead">Esta página é só para administradores do Jogaí.</p>
        <a className="btn btn-ink" href="#/">
          Voltar ao catálogo
        </a>
      </main>
    )
  } else if (path === '/') {
    page = (
      <Home
        loc={loc}
        user={user}
        onRent={startRent}
        refreshKey={refreshKey}
        myRentals={myRentals}
        onReturn={giveBack}
        returning={returning}
        inCart={cart.has}
        onAddToCart={addToCart}
      />
    )
  } else {
    page = <NotFound />
  }

  return (
    <div className={`app ${variant === 'admin' ? 'admin' : ''}`}>
      <Header
        user={user}
        withYou={myRentals.length}
        cartCount={cart.items.length}
        onCart={() => {
          cart.sync()
          setCartOpen(true)
        }}
        cityLabel={loc.needsChoice ? 'Escolha sua cidade' : loc.location.label}
        onLogout={() => {
          navigate('/')
          setTimeout(logout, 0)
        }}
        variant={variant}
      />
      {page}
      {renting && (
        <RentModal
          game={renting}
          user={user}
          busy={busy}
          initialDays={rentDays}
          inCart={cart.has(renting.id)}
          onClose={() => setRenting(null)}
          onConfirm={confirmRent}
          onAddToCart={addRentingToCart}
        />
      )}
      {cartOpen && (
        <CartDrawer
          cart={cart}
          user={user}
          notify={notify}
          onClose={() => setCartOpen(false)}
          onDone={() => setRefreshKey((k) => k + 1)}
          onLogin={() => {
            setCartOpen(false)
            navigate(loginPath())
          }}
        />
      )}
      <ConfirmDialog confirm={confirm} busy={confirmBusy} onClose={() => setConfirm(null)} />
      <div className="toasts" aria-live="polite">
        {toasts.map((t) => (
          <div key={t.id} className={`toast ${t.kind}`}>
            {t.text}
          </div>
        ))}
      </div>
    </div>
  )
}

function Redirect({ to }) {
  useEffect(() => navigate(to), [to])
  return null
}
