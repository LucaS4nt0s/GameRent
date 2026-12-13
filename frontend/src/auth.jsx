import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import { setAuthHandlers, setAuthToken } from './api.js'
import { cognito } from './cognito.js'

/*
 * Autenticação com dois provedores, escolhidos por VITE_AUTH_PROVIDER:
 *  - "cognito" (produção): login nativo nas telas do Jogaí usando a API do Amazon Cognito
 *    (InitiateAuth, SignUp, ConfirmSignUp, ForgotPassword...). O id_token vai no
 *    Authorization: Bearer das chamadas e é validado pelos serviços (RS256 + JWKS).
 *    O refresh_token renova a sessão em silêncio antes do id_token vencer.
 *    Admin = usuário no grupo "admin" do User Pool (claim cognito:groups).
 *  - "local": login de demonstração guardado no navegador, sem senha. Só para desenvolvimento
 *    offline e para o CI; não é segurança real.
 */
const PROVIDER = (import.meta.env.VITE_AUTH_PROVIDER || 'local').toLowerCase()
const ADMIN_EMAILS = (import.meta.env.VITE_ADMIN_EMAILS || 'admin@jogai.test')
  .split(',')
  .map((email) => email.trim().toLowerCase())
  .filter(Boolean)
const SESSION_KEY = 'jogai.session'
export const EXPIRED_KEY = 'jogai.sessionExpired'
// Renova o id_token quando faltar este tempo para vencer
const REFRESH_AHEAD_MS = 2 * 60 * 1000

const AuthContext = createContext(null)

function readSession() {
  try {
    const session = JSON.parse(localStorage.getItem(SESSION_KEY) || 'null')
    if (!session || typeof session !== 'object' || session.provider !== PROVIDER) return null
    // Token vencido sem refresh_token: sessão acabou. Com refresh_token, o efeito abaixo renova.
    if (session.expiresAt && Date.now() > session.expiresAt && !session.refreshToken) return null
    return session
  } catch {
    return null
  }
}

function saveSession(session) {
  try {
    if (session) localStorage.setItem(SESSION_KEY, JSON.stringify(session))
    else localStorage.removeItem(SESSION_KEY)
  } catch {
    // navegador sem armazenamento: a sessão dura até recarregar a página
  }
}

export function AuthProvider({ children }) {
  // Token disponível já na primeira requisição, antes de qualquer efeito rodar
  const [user, setUser] = useState(() => {
    const session = readSession()
    setAuthToken(session?.token || null)
    return session
  })
  const userRef = useRef(user)
  const refreshing = useRef(null)

  const apply = useCallback((session) => {
    userRef.current = session
    saveSession(session)
    setUser(session)
    setAuthToken(session?.token || null)
  }, [])

  // Sessão vencida/revogada: limpa e manda para #/entrar?next=<rota atual>, avisando o motivo
  const expire = useCallback(() => {
    if (!userRef.current) return
    const here = window.location.hash.replace(/^#/, '') || '/'
    try {
      sessionStorage.setItem(EXPIRED_KEY, '1')
    } catch {
      // sem armazenamento: só não mostra o aviso
    }
    apply(null)
    // Depois do render: páginas protegidas já redirecionam sozinhas; as públicas vão para o login aqui
    setTimeout(() => {
      const now = window.location.hash.replace(/^#/, '') || '/'
      if (!now.startsWith('/entrar')) window.location.hash = `/entrar?next=${encodeURIComponent(here)}`
    }, 0)
  }, [apply])

  // Renovação silenciosa (REFRESH_TOKEN_AUTH). Várias chamadas ao mesmo tempo compartilham a mesma promessa.
  const refreshSession = useCallback(async () => {
    const current = userRef.current
    if (!current || current.provider !== 'cognito' || !current.refreshToken) return null
    if (!refreshing.current) {
      refreshing.current = cognito
        .refresh(current.refreshToken)
        .then((next) => {
          apply(next)
          return next
        })
        .catch((err) => {
          // Refresh token revogado ou vencido (30 dias): encerra a sessão
          if (err.type === 'NotAuthorizedException') expire()
          throw err
        })
        .finally(() => {
          refreshing.current = null
        })
    }
    return refreshing.current
  }, [apply, expire])

  const logout = useCallback(() => {
    const current = userRef.current
    if (current?.provider === 'cognito' && current.accessToken) cognito.signOut(current.accessToken)
    apply(null)
  }, [apply])

  // api.js: em 401 tenta renovar uma vez; se o Cognito recusar, avisa que a sessão expirou
  useEffect(() => {
    setAuthHandlers({
      // 'expired' só quando o Cognito recusa o refresh token; erro de rede vira 'unavailable'
      refresh: async () => {
        try {
          return (await refreshSession()) ? 'renewed' : 'expired'
        } catch (err) {
          return err?.type === 'NotAuthorizedException' ? 'expired' : 'unavailable'
        }
      },
      expired: expire,
    })
    return () => setAuthHandlers(null)
  }, [refreshSession, expire])

  // Agenda a renovação antes do vencimento (e renova já, se o token guardado estiver vencido)
  useEffect(() => {
    if (!user || user.provider !== 'cognito' || !user.refreshToken || !user.expiresAt) return undefined
    const wait = Math.max(0, user.expiresAt - Date.now() - REFRESH_AHEAD_MS)
    const timer = setTimeout(() => refreshSession().catch(() => {}), wait)
    return () => clearTimeout(timer)
  }, [user, refreshSession])

  // Ao voltar para a aba depois de muito tempo (timers podem ter sido congelados pelo navegador)
  useEffect(() => {
    const onVisible = () => {
      const current = userRef.current
      if (!document.hidden && current?.provider === 'cognito' && current.expiresAt - Date.now() < REFRESH_AHEAD_MS) {
        refreshSession().catch(() => {})
      }
    }
    document.addEventListener('visibilitychange', onVisible)
    return () => document.removeEventListener('visibilitychange', onVisible)
  }, [refreshSession])

  const value = useMemo(
    () => ({
      user,
      provider: PROVIDER,
      loginLocal({ name, email }) {
        const cleanEmail = email.trim().toLowerCase()
        const session = {
          provider: 'local',
          id: cleanEmail,
          email: cleanEmail,
          name: name.trim(),
          isAdmin: ADMIN_EMAILS.includes(cleanEmail),
          token: null,
        }
        apply(session)
        return session
      },
      // Cognito: devolve { session } ou { challenge } (ex.: NEW_PASSWORD_REQUIRED)
      async signIn(email, password) {
        const result = await cognito.signIn(email.trim().toLowerCase(), password)
        // Com desafio (ex.: NEW_PASSWORD_REQUIRED), result.session é o Session do Cognito (texto),
        // não a sessão do usuário: só entra depois que o desafio for concluído
        if (result.session && !result.challenge) apply(result.session)
        return result
      },
      async completeNewPassword(email, password, challengeSession, name) {
        const session = await cognito.completeNewPassword(email.trim().toLowerCase(), password, challengeSession, name)
        apply(session)
        return session
      },
      signUp: (name, email, password) => cognito.signUp(name.trim(), email.trim().toLowerCase(), password),
      confirmSignUp: (email, code) => cognito.confirmSignUp(email.trim().toLowerCase(), code.trim()),
      resendCode: (email) => cognito.resendCode(email.trim().toLowerCase()),
      forgotPassword: (email) => cognito.forgotPassword(email.trim().toLowerCase()),
      confirmForgotPassword: (email, code, password) => cognito.confirmForgotPassword(email.trim().toLowerCase(), code.trim(), password),
      refreshSession,
      // Cognito: troca a senha. Renova a sessão antes se o access_token estiver perto de vencer.
      async changePassword(previousPassword, proposedPassword) {
        let current = userRef.current
        if (!current || current.provider !== 'cognito') throw new Error('Troca de senha disponível só com login do Cognito.')
        if (!current.accessToken || (current.expiresAt && current.expiresAt - Date.now() < 60 * 1000)) {
          current = (await refreshSession()) || current
        }
        if (!current.accessToken) throw new Error('Sua sessão expirou. Entre de novo para trocar a senha.')
        await cognito.changePassword(current.accessToken, previousPassword, proposedPassword)
      },
      updateName(name) {
        const next = { ...userRef.current, name }
        apply(next)
      },
      logout,
    }),
    [user, apply, refreshSession, logout]
  )

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}

export function useAuth() {
  return useContext(AuthContext)
}

export const DEMO_USERS = [
  { name: 'Cliente Demo', email: 'cliente@jogai.test', label: 'Entrar como cliente' },
  { name: 'Admin Demo', email: ADMIN_EMAILS[0] || 'admin@jogai.test', label: 'Entrar como admin' },
]
