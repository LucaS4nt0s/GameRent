import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from './api.js'

/*
 * Carrinho multi-jogos do Jogaí:
 *  - Logado: sincronizado entre dispositivos no rental-service (GET/PUT /cart no DynamoDB)
 *    com cache local por conta ("jogai.cart.<userId>").
 *  - Visitante: guardado em "jogai.cart.guest" e transferido para a conta ao entrar.
 * O fechamento acontece no rental-service (POST /rentals/checkout), com Saga e rollback.
 */
const CART_PREFIX = 'jogai.cart.'
const GUEST_KEY = `${CART_PREFIX}guest`
export const MIN_DAYS = 1
export const MAX_DAYS = 30
export const MAX_ITEMS = 10

export function cartKey(userId) {
  return userId ? `${CART_PREFIX}${userId}` : GUEST_KEY
}

export function mergeItems(base, incoming) {
  const out = [...base]
  for (const item of incoming) {
    if (out.length >= MAX_ITEMS) break
    if (!out.some((x) => String(x.game.id) === String(item.game.id))) out.push(item)
  }
  return out
}

// Só o que a tela do carrinho precisa; o preço final vem sempre do servidor
function snapshot(game) {
  const { id, title, category, price_per_day, owner_id, owner_name, image_url, status, distance_km, city, uf } = game
  return { id, title, category, price_per_day, owner_id, owner_name, image_url, status, distance_km, city, uf }
}

export function clampDays(days) {
  const n = Math.round(Number(days))
  if (!Number.isFinite(n)) return MIN_DAYS
  return Math.min(MAX_DAYS, Math.max(MIN_DAYS, n))
}

function normalize(items) {
  if (!Array.isArray(items)) return []
  return items
    .filter((item) => item && item.game && item.game.id !== undefined)
    .map((item) => ({ game: item.game, days: clampDays(item.days) }))
}

function read(key) {
  try {
    return normalize(JSON.parse(localStorage.getItem(key) || '[]'))
  } catch {
    return []
  }
}

function write(key, items) {
  try {
    if (items.length) localStorage.setItem(key, JSON.stringify(items))
    else localStorage.removeItem(key)
  } catch {
    // navegador sem armazenamento: o carrinho dura até recarregar a página
  }
}

export function useCart(userId = null) {
  const key = cartKey(userId)
  const [items, setItems] = useState(() => read(key))
  const [synced, setSynced] = useState(!userId)
  // Cópia síncrona do carrinho: vale mesmo com o localStorage bloqueado e entre
  // duas chamadas de add() feitas antes do React renderizar de novo
  const itemsRef = useRef(items)
  const keyRef = useRef(key)
  const userIdRef = useRef(userId)
  const versionRef = useRef(0)
  const savingRef = useRef(null)
  const dirtyRef = useRef(false)
  const syncingRef = useRef(false)

  // Serializa e agrupa PUTs no mesmo tick: evita race condition de PUT antigo sobrescrever novo
  const flushSave = useCallback(() => {
    if (!userIdRef.current) return
    dirtyRef.current = true
    if (savingRef.current) return
    savingRef.current = userIdRef.current
    queueMicrotask(async () => {
      try {
        while (dirtyRef.current && userIdRef.current) {
          dirtyRef.current = false
          const uid = userIdRef.current
          savingRef.current = uid
          await api.rental.saveCart(itemsRef.current, uid).catch(() => {})
        }
      } finally {
        savingRef.current = null
      }
    })
  }, [])

  const sync = useCallback(async () => {
    const uid = userIdRef.current
    if (!uid || syncingRef.current || savingRef.current === uid || dirtyRef.current) return
    syncingRef.current = true
    const targetKey = keyRef.current
    const startVersion = versionRef.current
    try {
      const data = await api.rental.getCart(uid)
      if (userIdRef.current !== uid || versionRef.current !== startVersion || savingRef.current === uid || dirtyRef.current) return
      let next = normalize(data?.items)
      const pendingGuest = read(GUEST_KEY)
      if (pendingGuest.length) {
        next = mergeItems(next, pendingGuest)
        await api.rental.saveCart(next, uid)
        if (userIdRef.current !== uid || versionRef.current !== startVersion || savingRef.current === uid || dirtyRef.current) return
        write(GUEST_KEY, [])
      }
      itemsRef.current = next
      write(targetKey, next)
      setItems(next)
    } catch {
      // sem conexão: mantém o cache local da conta e o carrinho de visitante para tentar de novo
    } finally {
      syncingRef.current = false
      if (userIdRef.current === uid) setSynced(true)
    }
  }, [])

  // Troca de usuário (login/logout) e carga inicial: isola por conta e sincroniza com o servidor.
  // Se o visitante montou carrinho antes de entrar, transfere para a conta após o servidor confirmar.
  useEffect(() => {
    const prevKey = keyRef.current
    keyRef.current = key
    userIdRef.current = userId
    versionRef.current += 1
    setSynced(!userId)

    if (prevKey !== key) {
      dirtyRef.current = false
      if (prevKey !== GUEST_KEY) write(prevKey, [])
      let next = read(key)
      if (prevKey === GUEST_KEY && key !== GUEST_KEY) {
        const guest = itemsRef.current.length ? itemsRef.current : read(GUEST_KEY)
        if (guest.length) {
          next = mergeItems(next, guest)
          write(key, next)
          write(GUEST_KEY, guest)
        }
      }
      itemsRef.current = next
      setItems(next)
    }

    if (userId) sync()
  }, [key, userId, sync])

  // Mantém várias abas e dispositivos do mesmo usuário em sincronia
  useEffect(() => {
    const onStorage = (event) => {
      if (event.key !== key) return
      const next = read(key)
      itemsRef.current = next
      setItems(next)
    }
    const onFocus = () => {
      if (!document.hidden && userIdRef.current) sync()
    }
    window.addEventListener('storage', onStorage)
    window.addEventListener('focus', onFocus)
    document.addEventListener('visibilitychange', onFocus)
    return () => {
      window.removeEventListener('storage', onStorage)
      window.removeEventListener('focus', onFocus)
      document.removeEventListener('visibilitychange', onFocus)
    }
  }, [key, sync])

  const update = useCallback(
    (fn) => {
      versionRef.current += 1
      const next = fn(itemsRef.current)
      itemsRef.current = next
      write(keyRef.current, next)
      if (userIdRef.current) write(GUEST_KEY, [])
      setItems(next)
      flushSave()
    },
    [flushSave]
  )

  // Devolve '' quando entrou no carrinho, ou o motivo de não ter entrado
  const add = useCallback(
    (game, days = 2) => {
      const current = itemsRef.current
      if (current.some((item) => String(item.game.id) === String(game.id))) return 'Esse jogo já está no seu carrinho.'
      if (current.length >= MAX_ITEMS) return `O carrinho aceita até ${MAX_ITEMS} jogos por pedido.`
      if (game.status !== 'AVAILABLE') return 'Esse jogo não está disponível agora.'
      update((list) => (list.some((item) => String(item.game.id) === String(game.id)) ? list : [...list, { game: snapshot(game), days: clampDays(days) }]))
      return ''
    },
    [update]
  )

  const remove = useCallback((gameId) => update((list) => list.filter((item) => String(item.game.id) !== String(gameId))), [update])
  const setDays = useCallback(
    (gameId, days) => update((list) => list.map((item) => (String(item.game.id) === String(gameId) ? { ...item, days: clampDays(days) } : item))),
    [update]
  )
  const clear = useCallback(() => update(() => []), [update])
  const has = useCallback((gameId) => items.some((item) => String(item.game.id) === String(gameId)), [items])

  return { items, add, remove, setDays, clear, has, sync, synced }
}

export const PAYMENT_METHODS = [
  ['PIX', 'Pix', 'Aprovação na hora'],
  ['CREDIT_CARD', 'Cartão de crédito', 'Pagamento simulado'],
  ['DEBIT_CARD', 'Cartão de débito', 'Pagamento simulado'],
]

export function newIdempotencyKey() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID()
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}-${Math.random().toString(36).slice(2)}`
}
