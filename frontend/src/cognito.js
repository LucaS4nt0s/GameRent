/*
 * Cliente mínimo da API pública do Amazon Cognito User Pools, sem bibliotecas extras.
 *
 * As ações usadas aqui (InitiateAuth, SignUp, ConfirmSignUp, ...) são "não autenticadas":
 * o navegador chama https://cognito-idp.<região>.amazonaws.com/ só com o ClientId do App client
 * público (sem client secret), como faz o SDK oficial. Assim o login acontece nas próprias telas
 * do Jogaí, sem redirecionar para a Hosted UI.
 */

export const REGION = import.meta.env.VITE_COGNITO_REGION || 'sa-east-1'
export const CLIENT_ID = import.meta.env.VITE_COGNITO_CLIENT_ID || ''
const ENDPOINT = `https://cognito-idp.${REGION}.amazonaws.com/`

// Mensagens em português para as exceções do Cognito
const MESSAGES = {
  NotAuthorizedException: 'E-mail ou senha incorretos.',
  UserNotFoundException: 'E-mail ou senha incorretos.',
  UserNotConfirmedException: 'Confirme seu e-mail antes de entrar.',
  UsernameExistsException: 'Já existe uma conta com esse e-mail. Entre ou recupere a senha.',
  AliasExistsException: 'Já existe uma conta com esse e-mail. Entre ou recupere a senha.',
  CodeMismatchException: 'Código incorreto. Confira os 6 números do e-mail.',
  ExpiredCodeException: 'Esse código expirou. Peça um novo.',
  InvalidPasswordException: 'A senha não atende aos requisitos: pelo menos 8 caracteres, com maiúscula, minúscula e número.',
  InvalidParameterException: 'Confira os dados digitados.',
  LimitExceededException: 'Muitas tentativas. Espere alguns minutos e tente de novo.',
  TooManyRequestsException: 'Muitas tentativas. Espere alguns minutos e tente de novo.',
  TooManyFailedAttemptsException: 'Muitas tentativas. Espere alguns minutos e tente de novo.',
  CodeDeliveryFailureException: 'Não conseguimos enviar o e-mail com o código. Tente de novo em instantes.',
  PasswordResetRequiredException: 'Você precisa criar uma senha nova. Use "Esqueci minha senha".',
  ResourceNotFoundException: 'Login indisponível: o App client do Cognito não foi encontrado (confira COGNITO_CLIENT_ID).',
}

export class CognitoError extends Error {
  constructor(type, message) {
    super(MESSAGES[type] || message || 'Não foi possível falar com o serviço de login agora.')
    this.type = type
  }
}

export async function call(action, body) {
  if (!CLIENT_ID) throw new CognitoError('Config', 'Login não configurado: falta VITE_COGNITO_CLIENT_ID.')
  let res
  try {
    res = await fetch(ENDPOINT, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/x-amz-json-1.1',
        'X-Amz-Target': `AWSCognitoIdentityProviderService.${action}`,
      },
      body: JSON.stringify(body),
    })
  } catch {
    throw new CognitoError('Network', 'Sem conexão com o serviço de login. Verifique sua internet.')
  }
  const text = await res.text()
  let data = {}
  try {
    data = text ? JSON.parse(text) : {}
  } catch {
    // resposta fora do padrão (ex.: erro de proxy): cai na mensagem genérica abaixo
  }
  if (!res.ok) {
    // "__type" vem como "NotAuthorizedException" ou "...#NotAuthorizedException"
    const type = String(data.__type || '').split('#').pop()
    throw new CognitoError(type, data.message)
  }
  return data
}

export function decodeJwt(token) {
  // Base64URL sem "=": completa o padding, senão atob() falha em alguns navegadores/WebViews
  const raw = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')
  const payload = raw.padEnd(Math.ceil(raw.length / 4) * 4, '=')
  const json = decodeURIComponent(
    atob(payload)
      .split('')
      .map((c) => `%${c.charCodeAt(0).toString(16).padStart(2, '0')}`)
      .join('')
  )
  return JSON.parse(json)
}

// Converte a resposta de autenticação na sessão guardada pelo app
export function sessionFromAuth(result, previousRefreshToken) {
  const claims = decodeJwt(result.IdToken)
  const groups = claims['cognito:groups'] || []
  return {
    provider: 'cognito',
    id: claims.sub,
    email: claims.email,
    name: claims.name || claims.email,
    isAdmin: groups.includes('admin'),
    groups,
    token: result.IdToken,
    accessToken: result.AccessToken,
    // REFRESH_TOKEN_AUTH não devolve um refresh token novo: mantém o anterior
    refreshToken: result.RefreshToken || previousRefreshToken,
    expiresAt: claims.exp * 1000,
  }
}

export const cognito = {
  async signIn(email, password) {
    const data = await call('InitiateAuth', {
      AuthFlow: 'USER_PASSWORD_AUTH',
      ClientId: CLIENT_ID,
      AuthParameters: { USERNAME: email, PASSWORD: password },
    })
    if (data.ChallengeName) return { challenge: data.ChallengeName, session: data.Session, params: data.ChallengeParameters || {} }
    return { session: sessionFromAuth(data.AuthenticationResult) }
  },

  // Usuário criado pelo admin no console: precisa trocar a senha temporária no primeiro login
  async completeNewPassword(email, newPassword, challengeSession, name) {
    const responses = { USERNAME: email, NEW_PASSWORD: newPassword }
    if (name) responses['userAttributes.name'] = name
    const data = await call('RespondToAuthChallenge', {
      ChallengeName: 'NEW_PASSWORD_REQUIRED',
      ClientId: CLIENT_ID,
      Session: challengeSession,
      ChallengeResponses: responses,
    })
    if (data.ChallengeName) throw new CognitoError('Challenge', 'Esta conta pede uma etapa de login que o Jogaí ainda não oferece.')
    return sessionFromAuth(data.AuthenticationResult)
  },

  async refresh(refreshToken) {
    const data = await call('InitiateAuth', {
      AuthFlow: 'REFRESH_TOKEN_AUTH',
      ClientId: CLIENT_ID,
      AuthParameters: { REFRESH_TOKEN: refreshToken },
    })
    return sessionFromAuth(data.AuthenticationResult, refreshToken)
  },

  signUp(name, email, password) {
    return call('SignUp', {
      ClientId: CLIENT_ID,
      Username: email,
      Password: password,
      UserAttributes: [
        { Name: 'email', Value: email },
        { Name: 'name', Value: name },
      ],
    })
  },

  confirmSignUp(email, code) {
    return call('ConfirmSignUp', { ClientId: CLIENT_ID, Username: email, ConfirmationCode: code })
  },

  resendCode(email) {
    return call('ResendConfirmationCode', { ClientId: CLIENT_ID, Username: email })
  },

  forgotPassword(email) {
    return call('ForgotPassword', { ClientId: CLIENT_ID, Username: email })
  },

  confirmForgotPassword(email, code, password) {
    return call('ConfirmForgotPassword', { ClientId: CLIENT_ID, Username: email, ConfirmationCode: code, Password: password })
  },

  // Troca de senha de quem está logado (exige o access_token da sessão)
  async changePassword(accessToken, previousPassword, proposedPassword) {
    try {
      await call('ChangePassword', { AccessToken: accessToken, PreviousPassword: previousPassword, ProposedPassword: proposedPassword })
    } catch (err) {
      // Aqui NotAuthorizedException quer dizer senha atual errada (ou sessão revogada)
      if (err.type === 'NotAuthorizedException') throw new CognitoError('WrongPassword', 'Senha atual incorreta.')
      throw err
    }
  },

  // Encerra a sessão em todos os aparelhos (invalida o refresh token). Melhor esforço.
  signOut(accessToken) {
    return call('GlobalSignOut', { AccessToken: accessToken }).catch(() => {})
  },
}

// Mesmas regras da política de senha do User Pool (infra/setup_cognito.sh)
export const PASSWORD_RULES = [
  ['8 caracteres ou mais', (p) => p.length >= 8],
  ['uma letra maiúscula', (p) => /[A-Z]/.test(p)],
  ['uma letra minúscula', (p) => /[a-z]/.test(p)],
  ['um número', (p) => /\d/.test(p)],
]

export function passwordOk(password) {
  return PASSWORD_RULES.every(([, test]) => test(password))
}
