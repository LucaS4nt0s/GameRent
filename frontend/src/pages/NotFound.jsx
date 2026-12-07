export default function NotFound() {
  return (
    <main className="wrap denied not-found">
      <span className="kicker">Erro 404</span>
      <h1>Página não encontrada</h1>
      <p className="lead">O endereço pode estar errado ou a página mudou de lugar. Os jogos continuam no catálogo.</p>
      <a className="btn btn-ink" href="#/">
        Voltar ao catálogo
      </a>
    </main>
  )
}
