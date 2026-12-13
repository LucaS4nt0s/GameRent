import { useEffect, useRef } from 'react'

/*
 * Confirmação para ações que não dá para desfazer (devolver, cancelar locação...).
 * confirm = { title, text, action, tone, run } | null — run() é chamado no "sim".
 */
export default function ConfirmDialog({ confirm, busy = false, onClose }) {
  const yesRef = useRef(null)

  useEffect(() => {
    if (!confirm) return undefined
    const onKey = (event) => event.key === 'Escape' && !busy && onClose()
    window.addEventListener('keydown', onKey)
    yesRef.current?.focus()
    return () => window.removeEventListener('keydown', onKey)
  }, [confirm, busy, onClose])

  if (!confirm) return null
  return (
    <div className="overlay" onClick={() => !busy && onClose()}>
      <div className="confirm-box" role="alertdialog" aria-modal="true" aria-labelledby="confirm-title" aria-describedby="confirm-text" onClick={(e) => e.stopPropagation()}>
        <h3 id="confirm-title">{confirm.title}</h3>
        {confirm.text && <p id="confirm-text">{confirm.text}</p>}
        <div className="confirm-actions">
          <button className="btn btn-ghost" type="button" disabled={busy} onClick={onClose}>
            {confirm.cancelLabel || 'Voltar'}
          </button>
          <button ref={yesRef} className={`btn ${confirm.tone === 'danger' ? 'btn-danger' : 'btn-brick'}`} type="button" disabled={busy} onClick={confirm.run}>
            {busy ? confirm.busyLabel || 'Aguarde…' : confirm.action}
          </button>
        </div>
      </div>
    </div>
  )
}
