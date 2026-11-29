# Trafulha Markets — v0.1 (observação apenas)

Robô separado do **Trafulha Sports**, preparado para procurar mercados de previsão de **criptomoedas** e **economia** na Polymarket e Kalshi.

**Estado:** consulta APIs públicas (GET), filtra mercados relevantes, guarda observações SQLite e mostra resumos nos logs do Railway. Procura títulos iguais como **candidatos para revisão**, nunca como arbitragem comprovada. Contratos, liquidez executável, taxas, livro de ordens, simulação de operações, liquidação e Telegram ainda não foram implementados nesta versão. Não executa ordens reais nem usa credenciais.

Esta versão reporta intencionalmente `verified_arbitrages=0` e `virtual_trades=0` até existir validação dos contratos e preços nas duas plataformas. Um título igual pode ter regras de resolução diferentes.

## Testar

```bash
python -m unittest discover -s tests -v
MARKETS_DB_PATH=./data/markets.sqlite3 python main.py --once
```

O Dockerfile arranca um worker permanente no Railway. Variáveis opcionais: `SCAN_SECONDS=180` (mínimo 60, máximo 1800) e `MARKETS_DB_PATH=/data/markets.sqlite3`. Recomendado volume persistente em `/data`.

Fontes:
- https://docs.polymarket.com/developers/gamma-markets-api
- https://docs.kalshi.com/api-reference/market/get-markets

**Próxima fase:** equivalência de contratos e fontes de liquidação, mercado bilateral com quotes executáveis e custos completos, carteira virtual independente e avisos Telegram. A utilização real de plataformas está sujeita a restrições legais e operacionais.
