import { useState } from 'react'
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
  const cep = isCep(text)
  const suggestions = text && !value && !cep ? searchPlaces(cities, text, 5) : []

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
              onTextChange?.(e.target.value)
            }}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && cep) {
                e.preventDefault()
                byCep()
              }
            }}
            placeholder={keepLabel ? `Atual: ${keepLabel}` : 'Cidade ou CEP'}
            aria-label="Cidade ou CEP onde o jogo fica"
          />
          {cep && !value && (
            <ul className="suggest open">
              <li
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
            <ul className="suggest open">
              {suggestions.map((city, i) => (
                <li
                  key={`${city.label}-${city.ibge ?? i}`}
                  onMouseDown={(e) => {
                    e.preventDefault()
                    onChange({ lat: city.lat, lon: city.lon, label: city.label })
                    onError('')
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
