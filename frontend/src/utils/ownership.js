// O anúncio é do usuário logado? (owner_id do jogo = id da sessão: e-mail no modo local, sub no Cognito)
export function isOwner(game, user) {
  if (!game || !user) return false
  const owner = String(game.owner_id ?? '').toLowerCase()
  return Boolean(owner) && (owner === String(user.id ?? '').toLowerCase() || owner === String(user.email ?? '').toLowerCase())
}
