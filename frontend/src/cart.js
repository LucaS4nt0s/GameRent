import { useCallback, useEffect, useRef, useState } from 'react'

/*
 * Carrinho multi-jogos do Jogaí, guardado no navegador (localStorage "jogai.cart").
 * Cada item: { game: { id, title, price_per_day, ... }, days }. O fechamento acontece
 * no rental-service (POST /rentals/checkout), que executa a Saga com rollback automático.
 */
const CART_KEY = 'jogai.cart'
export const MIN_DAYS = 1
export const MAX_DAYS = 30
export const MAX_ITEMS = 10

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

function read() {
  try {
    const items = JSON.parse(localStorage.getItem(CART_KEY) || '[]')
    if (!Array.isArray(items)) return []
    return items
      .filter((item) => item && item.game && item.game.id !== undefined)
      .map((item) => ({ game: item.game, days: clampDays(item.days) }))
  } catch {
    return []
  }
}

function write(items) {
  try {
    localStorage.setItem(CART_KEY, JSON.stringify(items))
  } catch {
    // navegador sem armazenamento: o carrinho dura até recarregar a página
  }
}

export function useCart() {
  const [items, setItems] = useState(read)
  // Cópia síncrona do carrinho: vale mesmo com o localStorage bloqueado e entre
  // duas chamadas de add() feitas antes do React renderizar de novo
  const itemsRef = useRef(items)

  // Mantém várias abas do Jogaí com o mesmo carrinho
  useEffect(() => {
    const onStorage = (event) => {
      if (event.key !== CART_KEY) return
      const next = read()
      itemsRef.current = next
      setItems(next)
    }
    window.addEventListener('storage', onStorage)
    return () => window.removeEventListener('storage', onStorage)
  }, [])

  const update = useCallback((fn) => {
    const next = fn(itemsRef.current)
    itemsRef.current = next
    write(next)
    setItems(next)
  }, [])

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

  return { items, add, remove, setDays, clear, has }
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
