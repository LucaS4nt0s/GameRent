import { useEffect, useState } from 'react'
import { api } from '../api.js'
import { CITIES } from '../data/cities.js'

/*
 * Localidades para a busca "estilo iFood": todos os 5.570 municípios do IBGE e consulta de CEP.
 * A lista completa vem do catalog-service (GET /locations/cities) uma vez por sessão; enquanto ela não
 * chega, ou se o serviço estiver fora, a busca usa a tabela local de cidades (data/cities.js).
 */

const CACHE_KEY = 'jogai.cities.v1'

export const norm = (text) =>
  String(text ?? '')
    .normalize('NFD')
    .replace(/\p{M}/gu, '')
    .toLowerCase()
    .replace(/\s+/g, ' ')
    .trim()

function num(value) {
  const n = typeof value === 'string' ? Number(value.replace(',', '.')) : Number(value)
  return Number.isFinite(n) ? n : null
}

// Aceita os formatos mais comuns de resposta (nome/name, latitude/lat, longitude/lon/lng...)
export function toPlace(raw) {
  if (!raw) return null
  const name = raw.name ?? raw.nome ?? raw.city ?? raw.cidade ?? raw.localidade ?? raw.municipio
  const uf = String(raw.uf ?? raw.state ?? raw.estado ?? raw.sigla_uf ?? '').toUpperCase()
  const lat = num(raw.lat ?? raw.latitude)
  const lon = num(raw.lon ?? raw.lng ?? raw.longitude)
  if (!name || lat === null || lon === null) return null
  return { name: String(name), uf, lat, lon, label: uf ? `${name}, ${uf}` : String(name), ibge: raw.ibge ?? raw.codigo_ibge ?? raw.id }
}

function listFrom(body) {
  const items = Array.isArray(body) ? body : body?.items || body?.cities || body?.municipios || []
  return items.map(toPlace).filter(Boolean)
}

let allCities = null
let loading = null

function readCache() {
  try {
    const cached = JSON.parse(sessionStorage.getItem(CACHE_KEY) || 'null')
    return Array.isArray(cached) && cached.length > CITIES.length ? cached : null
  } catch {
    return null
  }
}

export function loadCities() {
  if (allCities) return Promise.resolve(allCities)
  const cached = readCache()
  if (cached) {
    allCities = cached
    return Promise.resolve(allCities)
  }
  if (!loading) {
    loading = api.locations
      .cities()
      .then((body) => {
        const list = listFrom(body)
        if (list.length < CITIES.length) throw new Error('lista de municípios incompleta')
        allCities = list
        try {
          sessionStorage.setItem(CACHE_KEY, JSON.stringify(list))
        } catch {
          // sessionStorage cheio: segue só em memória
        }
        return allCities
      })
      .catch(() => {
        loading = null
        return CITIES
      })
  }
  return loading
}

// Lista atual de cidades (completa assim que carregar)
export function useCities() {
  const [cities, setCities] = useState(allCities || readCache() || CITIES)
  useEffect(() => {
    let alive = true
    loadCities().then((list) => alive && setCities(list))
    return () => {
      alive = false
    }
  }, [])
  return cities
}

export function onlyDigits(text) {
  return String(text ?? '').replace(/\D/g, '')
}

export function isCep(text) {
  return /^\s*\d{5}-?\d{3}\s*$/.test(String(text ?? ''))
}

export function formatCep(text) {
  const d = onlyDigits(text)
  return d.length === 8 ? `${d.slice(0, 5)}-${d.slice(5)}` : d
}

const UFS = new Set('AC AL AP AM BA CE DF ES GO MA MT MS MG PA PB PR PE PI RJ RN RS RO RR SC SP SE TO'.split(' '))

function splitQuery(query) {
  // "Campinas, SP" / "campinas sp" -> nome + UF opcional
  const raw = norm(query)
  const match = raw.match(/^(.*?)[,\s-]+([a-z]{2})$/)
  if (match && match[1] && UFS.has(match[2].toUpperCase())) return { q: match[1].trim(), uf: match[2].toUpperCase() }
  return { q: raw.replace(/,.*$/, '').trim(), uf: '' }
}

export function searchPlaces(cities, query, limit = 6) {
  const split = splitQuery(query)
  if (!split.uf) return matchPlaces(cities, split, limit)
  // "sao pa" pode ser "São Paulo" (nome digitado pela metade) ou "São ..., PA": mostra os dois
  const asName = matchPlaces(cities, { q: norm(query).replace(/,/g, ''), uf: '' }, limit)
  const withUf = matchPlaces(cities, split, limit)
  const exactUf = withUf.filter((c) => norm(c.name) === split.q)
  const seen = new Set()
  return [...exactUf, ...asName, ...withUf].filter((c) => !seen.has(c.label) && seen.add(c.label)).slice(0, limit)
}

function matchPlaces(cities, { q, uf }, limit) {
  if (!q) return []
  const exact = []
  const starts = []
  const words = []
  for (const city of cities) {
    if (uf && city.uf !== uf) continue
    const n = norm(city.name)
    if (n === q) exact.push(city)
    else if (n.startsWith(q)) starts.push(city)
    else if (n.includes(` ${q}`)) words.push(city)
  }
  // Cidades com nome repetido (ex.: Bom Jesus) aparecem todas, maiores primeiro se vierem ordenadas
  return [...exact, ...starts, ...words].slice(0, limit)
}

export function findPlace(cities, query) {
  return searchPlaces(cities, query, 1)[0] || null
}

function nearestIn(cities, lat, lon) {
  let best = null
  for (const city of cities) {
    const d = (city.lat - lat) ** 2 + ((city.lon - lon) * Math.cos((lat * Math.PI) / 180)) ** 2
    if (!best || d < best.d) best = { city, d }
  }
  return best?.city || null
}

/*
 * CEP -> { lat, lon, label, cep }. Primeiro o catalog-service (GET /locations/cep/{cep});
 * se ele não responder, usa o ViaCEP. Quando o CEP não traz coordenadas, usa o centro do município.
 */
export async function lookupCep(cep) {
  const digits = onlyDigits(cep)
  if (digits.length !== 8) throw new Error('Digite um CEP com 8 números.')
  const cities = await loadCities()

  const fromBody = (body) => {
    if (!body) return null
    const coords = body.location?.coordinates || {}
    const lat = num(body.lat ?? body.latitude ?? coords.latitude)
    const lon = num(body.lon ?? body.lng ?? body.longitude ?? coords.longitude)
    const cityName = body.city ?? body.cidade ?? body.localidade ?? body.municipio ?? ''
    const uf = String(body.uf ?? body.state ?? body.estado ?? '').toUpperCase()
    const city = cityName ? findPlace(cities, uf ? `${cityName}, ${uf}` : cityName) : null
    const base = city || (lat !== null && lon !== null ? nearestIn(cities, lat, lon) : null)
    if (lat !== null && lon !== null) {
      return { lat, lon, label: base ? base.label : `CEP ${formatCep(digits)}`, cep: formatCep(digits) }
    }
    if (city) return { lat: city.lat, lon: city.lon, label: city.label, cep: formatCep(digits) }
    return null
  }

  try {
    const place = fromBody(await api.locations.cep(digits))
    if (place) return place
  } catch (err) {
    // 404 com detalhe próprio = CEP inexistente; 404 "Not Found" genérico = rota ainda não publicada
    if (err.status === 404 && !/^not found$/i.test(err.message)) throw new Error('CEP não encontrado. Confira os números.')
  }
  try {
    // ViaCEP: gratuito e sem chave; não traz coordenadas, então usamos o centro do município
    const res = await fetch(`https://viacep.com.br/ws/${digits}/json/`)
    if (res.ok) {
      const body = await res.json()
      if (body?.erro) throw new Error('CEP não encontrado. Confira os números.')
      const place = fromBody(body)
      if (place) return place
    }
  } catch (err) {
    if (err.message.startsWith('CEP')) throw err
  }
  throw new Error('Não conseguimos consultar esse CEP agora. Digite o nome da cidade.')
}
