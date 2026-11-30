# Trafulha Sports V18 — Kalshi como terceira fonte (fase 1, apenas diagnóstico)

O Trafulha Sports continua a operar em **paper trading** com a lógica existente **Polymarket ↔ SX.bet**, sem alterações às carteiras, verificações de contratos ou alertas. Esta fase acrescenta a **Kalshi** como fonte de descoberta **somente leitura**, para preparar comparações Polymarket ↔ Kalshi e SX.bet ↔ Kalshi.

**Não há ainda apostas virtuais com Kalshi.** Um mercado presente nas três plataformas não prova equivalência contratual. A seleção da combinação mais rentável das três exige verificar, para cada par, os lados opostos, a duração do evento, desempate/prolongamento, anulação/reembolsos, livro de ordens atual, profundidade, taxas reais e compatibilidade das moedas de liquidação.

## Código e funcionamento

- `sports_kalshi_v18.py`: consulta as séries da categoria **Sports** na API pública Kalshi e, por série, os contratos ativos por `status=open`; a resposta individual pode usar `status=active`.
- Faz amostragem por série com rotação, 8 séries/ciclo (configurável), até 1 página/série (configurável), cache de catálogo por 1h e intervalo mínimo de 10 minutos. Resultados limitados e rótulo `RESEARCH_ONLY_NO_SETTLEMENT_PROOF`.
- Um *worker* separado de um único thread evita que lentidão/erro da Kalshi bloqueie o monitor desportivo principal. O monitor emite o resumo `KALSHI_SPORTS_V18` nos logs do Railway.
- O adaptador **nunca** faz POST nem acede a contas, tokens ou saldos. As odds YES/NO do catálogo são **apenas indicativas**. Ainda não as usa para afirmar lucro nem para criar operações virtuais.
- Os novos resultados não são colocados automaticamente em `pair_markets`, porque essa função assume precisamente duas plataformas e contratos Polymarket/SX; forçar a entrada da Kalshi aí poderia criar falsas equivalências.

## Railway

```dotenv
KALSHI_SPORTS_ENABLED=1
SPORTS_KALSHI_INTERVAL_SECONDS=600
SPORTS_KALSHI_SERIES_PER_PASS=8
SPORTS_KALSHI_PAGES_PER_SERIES=1
```

As quatro variáveis são opcionais (os valores acima são as predefinições). `KALSHI_SPORTS_ENABLED=0` desativa a pesquisa Kalshi sem afetar o Sports V17. `--once` inclui uma pesquisa Kalshi síncrona para diagnóstico. A execução normal usa thread para não bloquear o loop.

## Autenticação

**Não é necessária chave API** para esta primeira fase: os endpoints `GET /series`, `GET /markets` e, segundo a documentação pública Kalshi de dados de mercado, o livro de ordens podem ser lidos sem conta. Alguns endpoints ou métodos de atualização rápida exigem autenticação. Para saldos, ordens reais ou WebSocket autenticado seria necessário um identificador de chave API e assinatura RSA-PSS, cuja utilização não está prevista aqui.

Fontes oficiais:
- https://docs.kalshi.com/getting_started/quick_start_market_data
- https://docs.kalshi.com/api-reference/market/get-series-list
- https://docs.kalshi.com/api-reference/market/get-markets
- https://docs.kalshi.com/api-reference/market/get-market-orderbook

## Próxima fase

Recolher regras oficiais completas, criar um comparador independente para três *venues* e verificar custos e profundidade antes de permitir o registo de operações virtuais que incluam a Kalshi. O Sports V17 mantém-se em funcionamento durante a validação.
