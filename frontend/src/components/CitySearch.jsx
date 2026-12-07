import { useState } from 'react'
import { findPlace, formatCep, isCep, lookupCep, searchPlaces, useCities } from '../utils/places.js'
import { Icon } from './Brand.jsx'

export const RADII = [5, 10, 25, 50]

export default function CitySearch({ location, locating, gpsError, onGps, onCity, radius, onRadius, onSearch, dark = true }) {
  const cities = useCities()
  const [text, setText] = useState(location.source === 'city' ? location.label : '')
  const [open, setOpen] = useState(false)
  const [active, setActive] = useState(0)
  const [error, setError] = useState('')
  const [cepBusy, setCepBusy] = useState(false)
  // Texto do lugar já resolvido: buscar de novo (ex.: só mudou o raio) não refaz a busca da cidade,
  // senão "Bom Jesus, RN (CEP 59270-000)" viraria outra Bom Jesus ou perderia as coordenadas do CEP
  const [resolved, setResolved] = useState(location.source === 'city' ? location.label : '')
  const cep = isCep(text)
  const hits = cep ? [] : searchPlaces(cities, text)

  function pick(city) {
    setText(city.label)
    setResolved(city.label)
    setOpen(false)
    setError('')
    onCity(city)
  }

  async function submit(event) {
    event.preventDefault()
    if (text.trim() && text.trim() === resolved) {
      setOpen(false)
      onSearch?.()
      return
    }
    if (cep) {
      setCepBusy(true)
      setError('')
      try {
        const place = await lookupCep(text)
        const label = `${place.label} (CEP ${place.cep})`
        setText(label)
        setResolved(label)
        setOpen(false)
        onCity(place)
        onSearch?.()
      } catch (err) {
        setError(err.message)
      } finally {
        setCepBusy(false)
      }
      return
    }
    if (text.trim()) {
      const city = hits[active] || findPlace(cities, text)
      if (!city) {
        setError('Não encontramos essa cidade. Escolha uma das sugestões ou digite o CEP.')
        return
      }
      pick(city)
    } else if (location.source === 'default') {
      setError('Digite sua cidade ou CEP, ou use sua localização.')
      return
    }
    onSearch?.()
  }

  return (
    <form className={`search-form ${dark ? '' : 'light'}`} onSubmit={submit} role="search">
      <div className="city-input">
        <Icon id="pin" />
        <input
          value={text}
          onChange={(event) => {
            setText(event.target.value)
            setActive(0)
            setOpen(true)
            setError('')
          }}
          onFocus={(event) => {
            event.target.select()
            setOpen(true)
          }}
          onBlur={() => setTimeout(() => setOpen(false), 150)}
          onKeyDown={(event) => {
            if (!open || !hits.length) return
            if (event.key === 'ArrowDown') {
              event.preventDefault()
              setActive((i) => Math.min(hits.length - 1, i + 1))
            } else if (event.key === 'ArrowUp') {
              event.preventDefault()
              setActive((i) => Math.max(0, i - 1))
            }
          }}
          placeholder={location.source === 'gps' ? `Perto de ${location.label}` : 'Cidade ou CEP'}
          aria-label="Cidade ou CEP"
          autoComplete="off"
          role="combobox"
          aria-expanded={open && hits.length > 0}
          aria-controls="city-suggest"
        />
        {open && cep && (
          <ul className="suggest open" id="city-suggest" role="listbox">
            <li role="option" aria-selected="true" className="act" onMouseDown={(event) => (event.preventDefault(), submit(event))}>
              <span>Buscar pelo CEP {formatCep(text)}</span>
              <small>Enter</small>
            </li>
          </ul>
        )}
        {open && hits.length > 0 && (
          <ul className="suggest open" id="city-suggest" role="listbox">
            {hits.map((city, i) => (
              <li
                key={`${city.label}-${city.ibge ?? i}`}
                role="option"
                aria-selected={i === active}
                className={i === active ? 'act' : ''}
                onMouseDown={(event) => {
                  event.preventDefault()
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
      <div className="search-row">
        <div className="radius" role="group" aria-label="Distância máxima">
          <span>Até</span>
          {RADII.map((value) => (
            <button key={value} type="button" className={`chip ${radius === value ? 'on' : ''}`} onClick={() => onRadius(value)}>
              {value} km
            </button>
          ))}
        </div>
        <button className="btn btn-brick" type="submit" disabled={cepBusy}>
          {cepBusy ? 'Consultando CEP…' : 'Buscar jogos'}
        </button>
      </div>
      <button
        className="geo"
        type="button"
        disabled={locating}
        onClick={async () => {
          const ok = await onGps()
          if (ok) {
            setText('')
            onSearch?.()
          }
        }}
      >
        <Icon id="target" />
        {locating ? 'Localizando…' : location.source === 'gps' ? `Usando sua localização (${location.label})` : 'Usar minha localização'}
      </button>
      {(error || gpsError) && <p className="form-error">{error || gpsError}</p>}
    </form>
  )
}
