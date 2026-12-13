import { useEffect, useState } from 'react'
import { DEMO_USERS, EXPIRED_KEY, useAuth } from '../auth.jsx'
import { PASSWORD_RULES, passwordOk } from '../cognito.js'
import { navigate } from '../router.js'
import { displayTitle } from '../utils/format.js'

export default function Login({ next = '/' }) {
  const auth = useAuth()

  function finish(session) {
    navigate(next.startsWith('/admin') && !session.isAdmin ? '/' : next)
  }

  return (
    <main className="wrap login">
      <div className="login-card">{auth.provider === 'cognito' ? <CognitoLogin auth={auth} onDone={finish} /> : <LocalLogin auth={auth} onDone={finish} />}</div>
    </main>
  )
}

// Quem clicou em "Entrar para alugar" vê qual jogo está esperando por ele
function PendingRentNote({ signup = false }) {
  let game = null
  try {
    game = JSON.parse(sessionStorage.getItem('jogai.pendingRent') || 'null')?.game
  } catch {
    // ignora
  }
  if (!game) return null
  return (
    <p className="form-info">
      Para alugar <b>{displayTitle(game.title)}</b>, {signup ? <>entre na sua conta ou crie uma em <b>Criar conta</b></> : 'entre com seu nome e e-mail'}. Depois disso o aluguel continua de onde parou.
    </p>
  )
}

function LocalLogin({ auth, onDone }) {
  const [name, setName] = useState('')
  const [email, setEmail] = useState('')
  const [nameError, setNameError] = useState('')
  return (
    <>
      <h1>Entrar no Jogaí</h1>
      <PendingRentNote />
      <p className="lead">Use seu nome e e-mail para alugar e anunciar jogos.</p>
      <form
        className="login-form"
        onSubmit={(event) => {
          event.preventDefault()
          if (!name.trim()) {
            setNameError('Digite seu nome (não vale só espaços).')
            return
          }
          onDone(auth.loginLocal({ name, email }))
        }}
      >
        <label>
          <span>Seu nome</span>
          <input value={name} onChange={(e) => (setName(e.target.value), setNameError(''))} required autoComplete="name" placeholder="Maria Eduarda" />
        </label>
        {nameError && <p className="form-error">{nameError}</p>}
        <label>
          <span>E-mail</span>
          <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} required autoComplete="email" placeholder="voce@exemplo.com" />
        </label>
        <button className="btn btn-brick wide" type="submit">
          Entrar
        </button>
      </form>
      <div className="demo">
        <span>Contas de demonstração</span>
        <div>
          {DEMO_USERS.map((demo) => (
            <button key={demo.email} type="button" className="btn btn-line" onClick={() => onDone(auth.loginLocal(demo))}>
              {demo.label}
            </button>
          ))}
        </div>
      </div>
      <p className="fine">Modo de desenvolvimento: o login fica só neste navegador. Em produção, o Jogaí usa o Amazon Cognito.</p>
    </>
  )
}

const TITLES = {
  signin: 'Entrar no Jogaí',
  signup: 'Criar sua conta',
  confirm: 'Confirme seu e-mail',
  forgot: 'Esqueci minha senha',
  reset: 'Criar uma senha nova',
  newpass: 'Defina sua senha',
}

function CognitoLogin({ auth, onDone }) {
  // auth.jsx marca quando a sessão venceu, para explicar por que a pessoa voltou ao login
  const [expired] = useState(() => {
    try {
      return sessionStorage.getItem(EXPIRED_KEY) === '1'
    } catch {
      return false
    }
  })
  useEffect(() => {
    try {
      sessionStorage.removeItem(EXPIRED_KEY)
    } catch {
      // ignora
    }
  }, [])
  const [mode, setMode] = useState('signin')
  const [name, setName] = useState('')
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [code, setCode] = useState('')
  const [show, setShow] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [info, setInfo] = useState(expired ? 'Sua sessão expirou. Entre de novo para continuar de onde parou.' : '')
  const [challenge, setChallenge] = useState(null)
  const [cooldown, setCooldown] = useState(0)

  useEffect(() => {
    if (cooldown <= 0) return undefined
    const timer = setTimeout(() => setCooldown((c) => c - 1), 1000)
    return () => clearTimeout(timer)
  }, [cooldown])

  function go(nextMode, message = '') {
    setMode(nextMode)
    setError('')
    setInfo(message)
    setCode('')
  }

  async function run(action) {
    setBusy(true)
    setError('')
    try {
      await action()
    } catch (err) {
      setError(err.message)
      if (err.type === 'UserNotConfirmedException') {
        // Não reenvia sozinho: invalidaria o código que já chegou e gasta a cota de e-mails do Cognito
        go('confirm', `Sua conta ainda não foi confirmada. Digite o código que enviamos para ${email.trim()} ou peça um novo.`)
      }
    } finally {
      setBusy(false)
    }
  }

  // Entra e conclui; usado depois de confirmar o e-mail ou trocar a senha
  async function signInAndFinish() {
    const result = await auth.signIn(email, password)
    if (result.challenge === 'NEW_PASSWORD_REQUIRED') {
      setChallenge(result)
      setPassword('')
      go('newpass', 'Por segurança, crie uma senha nova para a sua conta.')
      return
    }
    if (result.challenge) throw new Error('Esta conta pede uma etapa de login que o Jogaí ainda não oferece.')
    onDone(result.session)
  }

  const submit = {
    signin: () => run(signInAndFinish),
    signup: () =>
      run(async () => {
        if (!passwordOk(password)) throw new Error('A senha ainda não atende a todos os requisitos.')
        const data = await auth.signUp(name, email, password)
        setCooldown(30)
        if (data.UserConfirmed) return signInAndFinish()
        const to = data.CodeDeliveryDetails?.Destination || email.trim()
        go('confirm', `Enviamos um código de 6 números para ${to}. Ele vale por 24 horas.`)
      }),
    confirm: () =>
      run(async () => {
        await auth.confirmSignUp(email, code)
        if (password) await signInAndFinish()
        else go('signin', 'E-mail confirmado! Agora é só entrar.')
      }),
    forgot: () =>
      run(async () => {
        const data = await auth.forgotPassword(email)
        setCooldown(30)
        const to = data.CodeDeliveryDetails?.Destination || email.trim()
        setPassword('')
        go('reset', `Se existir uma conta com esse e-mail, enviamos um código para ${to}.`)
      }),
    reset: () =>
      run(async () => {
        if (!passwordOk(password)) throw new Error('A senha ainda não atende a todos os requisitos.')
        await auth.confirmForgotPassword(email, code, password)
        await signInAndFinish()
      }),
    newpass: () =>
      run(async () => {
        if (!passwordOk(password)) throw new Error('A senha ainda não atende a todos os requisitos.')
        const needsName = String(challenge?.params?.requiredAttributes || '').includes('name')
        onDone(await auth.completeNewPassword(email, password, challenge.session, needsName ? name : undefined))
      }),
  }[mode]

  const resend = (fn) =>
    run(async () => {
      await fn(email)
      setCooldown(30)
      setInfo('Enviamos um código novo. Confira também a caixa de spam.')
    })

  const newPassword = mode === 'signup' || mode === 'reset' || mode === 'newpass'
  const needsNameOnChallenge = mode === 'newpass' && String(challenge?.params?.requiredAttributes || '').includes('name')

  return (
    <>
      {(mode === 'signin' || mode === 'signup') && (
        <div className="tabs-mini login-tabs" role="tablist">
          <button type="button" role="tab" aria-selected={mode === 'signin'} className={`f ${mode === 'signin' ? 'on' : ''}`} onClick={() => go('signin')}>
            Entrar
          </button>
          <button type="button" role="tab" aria-selected={mode === 'signup'} className={`f ${mode === 'signup' ? 'on' : ''}`} onClick={() => go('signup')}>
            Criar conta
          </button>
        </div>
      )}
      <h1>{TITLES[mode]}</h1>
      {(mode === 'signin' || mode === 'signup') && <PendingRentNote signup />}
      {info && <p className="form-info">{info}</p>}

      <form
        className="login-form"
        onSubmit={(event) => {
          event.preventDefault()
          submit()
        }}
      >
        {(mode === 'signup' || needsNameOnChallenge) && (
          <label>
            <span>Seu nome</span>
            <input value={name} onChange={(e) => setName(e.target.value)} required autoComplete="name" placeholder="Maria Eduarda" />
          </label>
        )}

        {(mode === 'signin' || mode === 'signup' || mode === 'forgot') && (
          <label>
            <span>E-mail</span>
            <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} required autoComplete="email" placeholder="voce@exemplo.com" />
          </label>
        )}

        {(mode === 'confirm' || mode === 'reset') && (
          <label>
            <span>Código de 6 números</span>
            <input
              className="code-input"
              value={code}
              onChange={(e) => setCode(e.target.value.replace(/\D/g, '').slice(0, 6))}
              required
              inputMode="numeric"
              autoComplete="one-time-code"
              pattern="\d{6}"
              placeholder="000000"
              autoFocus
            />
          </label>
        )}

        {(mode === 'signin' || newPassword) && (
          <label>
            <span>{mode === 'signin' ? 'Senha' : 'Senha nova'}</span>
            <div className="pass-row">
              <input
                type={show ? 'text' : 'password'}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                required
                autoComplete={mode === 'signin' ? 'current-password' : 'new-password'}
              />
              <button type="button" className="btn btn-ghost small" onClick={() => setShow((s) => !s)} aria-label={show ? 'Esconder senha' : 'Mostrar senha'}>
                {show ? 'Esconder' : 'Mostrar'}
              </button>
            </div>
          </label>
        )}

        {newPassword && (
          <ul className="pass-rules" aria-label="Requisitos da senha">
            {PASSWORD_RULES.map(([label, test]) => (
              <li key={label} className={test(password) ? 'ok' : ''}>
                {label}
              </li>
            ))}
          </ul>
        )}

        {error && <p className="form-error">{error}</p>}

        <button className="btn btn-brick wide" type="submit" disabled={busy}>
          {busy
            ? 'Aguarde…'
            : {
                signin: 'Entrar',
                signup: 'Criar conta',
                confirm: 'Confirmar e entrar',
                forgot: 'Enviar código',
                reset: 'Salvar senha e entrar',
                newpass: 'Salvar senha e entrar',
              }[mode]}
        </button>
      </form>

      <div className="login-links">
        {mode === 'signin' && (
          <button type="button" className="link" onClick={() => go('forgot')}>
            Esqueci minha senha
          </button>
        )}
        {(mode === 'confirm' || mode === 'reset') && (
          <button type="button" className="link" disabled={cooldown > 0 || busy} onClick={() => resend(mode === 'confirm' ? auth.resendCode : auth.forgotPassword)}>
            {cooldown > 0 ? `Reenviar código em ${cooldown}s` : 'Reenviar código'}
          </button>
        )}
        {mode !== 'signin' && mode !== 'signup' && (
          <button type="button" className="link" onClick={() => go('signin')}>
            Voltar para entrar
          </button>
        )}
      </div>
      <p className="fine">Sua senha vai direto para o Amazon Cognito: os servidores do Jogaí nunca a recebem.</p>
    </>
  )
}
