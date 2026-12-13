import { useId, useState } from 'react'
import { Icon } from './Brand.jsx'
import { formatCep, isCep, lookupCep, searchPlaces, useCities } from '../utils/places.js'
import { getGpsPosition } from '../utils/location.js'

/*
 * Escolha de onde o jogo fica no formulário de anúncio: GPS, cidade (qualquer município do IBGE) ou CEP.
 * value = { lat, lon, label } | null
 */
export default function PlacePicker({ value, onChange, error, onError, keepLabel, onTextChange }) {
  const cities = useCities()
  const [text, setText] = useState('')
  const [busy, setBusy] = useState('')
  const [open, setOpen] = useState(false)
  const [active, setActive] = useState(0)
  const listId = useId()
  const cep = isCep(text)
  const suggestions = open && text && !value && !cep ? searchPlaces(cities, text, 5) : []
  const showCep = open && cep && !value

  function pick(city) {
    onChange({ lat: city.lat, lon: city.lon, label: city.label })
    onError('')
    setOpen(false)
  }

  async function gps() {
    setBusy('gps')
    onError('')
    try {
      const pos = await getGpsPosition()
      onChange({ ...pos, label: 'Localização do GPS' })
    } catch (err) {
      onError(err.message)
    } finally {
      setBusy('')
    }
  }

  async function byCep() {
    setBusy('cep')
    onError('')
    try {
      const place = await lookupCep(text)
      onChange({ lat: place.lat, lon: place.lon, label: `${place.label} (CEP ${place.cep})` })
    } catch (err) {
      onError(err.message)
    } finally {
      setBusy('')
    }
  }

  return (
    <>
      <div className="where">
        <button type="button" className="btn btn-line small" onClick={gps} disabled={Boolean(busy)}>
          <Icon id="target" />
          {busy === 'gps' ? 'Localizando…' : 'Usar meu GPS'}
        </button>
        <span className="or">ou</span>
        <div className="city-mini">
          <input
            value={value ? value.label : text}
            onChange={(e) => {
              onChange(null)
              onError('')
              setText(e.target.value)
              setActive(0)
              setOpen(true)
              onTextChange?.(e.target.value)
            }}
            onFocus={() => setOpen(true)}
            onBlur={() => setTimeout(() => setOpen(false), 150)}
            onKeyDown={(e) => {
              if (e.key === 'Escape') {
                setOpen(false)
                return
              }
              if (e.key === 'Enter' && cep && !value) {
                e.preventDefault()
                byCep()
                return
              }
              if (!suggestions.length) return
              if (e.key === 'ArrowDown') {
                e.preventDefault()
                setActive((i) => Math.min(suggestions.length - 1, i + 1))
              } else if (e.key === 'ArrowUp') {
                e.preventDefault()
                setActive((i) => Math.max(0, i - 1))
              } else if (e.key === 'Enter') {
                e.preventDefault()
                pick(suggestions[Math.min(active, suggestions.length - 1)])
              }
            }}
            placeholder={keepLabel ? `Atual: ${keepLabel}` : 'Cidade ou CEP'}
            aria-label="Cidade ou CEP onde o jogo fica"
            autoComplete="off"
            role="combobox"
            aria-autocomplete="list"
            aria-expanded={Boolean(showCep || suggestions.length)}
            aria-controls={listId}
            aria-activedescendant={suggestions.length ? `${listId}-${Math.min(active, suggestions.length - 1)}` : undefined}
          />
          {showCep && (
            <ul className="suggest open" id={listId} role="listbox">
              <li
                role="option"
                aria-selected="true"
                className="act"
                onMouseDown={(e) => {
                  e.preventDefault()
                  byCep()
                }}
              >
                <span>{busy === 'cep' ? 'Consultando…' : `Usar o CEP ${formatCep(text)}`}</span>
              </li>
            </ul>
          )}
          {suggestions.length > 0 && (
            <ul className="suggest open" id={listId} role="listbox">
              {suggestions.map((city, i) => (
                <li
                  key={`${city.label}-${city.ibge ?? i}`}
                  id={`${listId}-${i}`}
                  role="option"
                  aria-selected={i === active}
                  className={i === active ? 'act' : ''}
                  onMouseEnter={() => setActive(i)}
                  onMouseDown={(e) => {
                    e.preventDefault()
                    pick(city)
                  }}
                >
                  <span>{city.name}</span>
                  <small>{city.uf}</small>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
      {error && <p className="form-error">{error}</p>}
    </>
  )
}
