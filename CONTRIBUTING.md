# Contribuindo com o osquestreis

Obrigado pelo interesse em contribuir! Este projeto é open source sob a licença [MIT](LICENSE).

## Como começar

```bash
git clone https://github.com/evertonreis1/osquestreis.git
cd osquestreis
pip install -e ".[dev]"
pytest
```

## Padrões de qualidade

Antes de abrir um Pull Request, garanta que tudo passe localmente:

```bash
ruff check osquestreis tests
mypy osquestreis
pytest --cov=osquestreis
```

## Regras de conformidade

- Integrações devem usar **somente APIs oficiais** com chaves do próprio usuário.
- Nunca inclua chaves de API, tokens ou dados sensíveis em código, testes ou exemplos.
- Preços e limites de modelos devem ficar em arquivos de configuração e marcados como `verified: false` quando não verificados na documentação oficial.
- Todo teste da suíte principal deve rodar 100% offline usando `FakeProvider` e `FakeClock`.
