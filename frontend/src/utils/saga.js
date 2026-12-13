// Textos da linha do tempo da Saga do carrinho (POST /rentals/checkout), usados no carrinho e no /admin

export const SAGA_STATUS_LABEL = {
  COMPLETED: 'Concluída',
  COMPENSATED: 'Compensada (rollback)',
  FAILED_COMPENSATION: 'Falha na compensação',
  STARTED: 'Em andamento',
}

const ACTION_LABEL = {
  RESERVE: 'Reserva',
  PAYMENT: 'Pagamento',
  COMPENSATE: 'Compensação',
}

const STEP_STATUS_LABEL = {
  SUCCEEDED: 'ok',
  FAILED: 'falhou',
  COMPENSATED: 'liberado',
  COMPENSATION_FAILED: 'não liberado',
}

export function stepTone(step) {
  if (step.status === 'SUCCEEDED') return 'ok'
  if (step.status === 'COMPENSATED') return 'undo'
  return 'fail'
}

export function stepLabel(step) {
  return `${ACTION_LABEL[step.action] || step.action} · ${STEP_STATUS_LABEL[step.status] || step.status}`
}

// Mensagem curta para quem está comprando, conforme o HTTP da falha
export function checkoutFailureMessage(status, title) {
  const name = title ? `"${title}"` : 'Um dos jogos'
  if (status === 409) return `${name} acabou de ser reservado por outra pessoa.`
  if (status === 403) return `${name} é um anúncio seu: não dá para alugar o próprio jogo.`
  if (status === 404) return `${name} não está mais no catálogo.`
  if (status === 402) return 'O pagamento foi recusado.'
  if (status === 503) return 'O catálogo está fora do ar agora. Tente de novo em instantes.'
  return 'Não foi possível concluir o pedido.'
}
