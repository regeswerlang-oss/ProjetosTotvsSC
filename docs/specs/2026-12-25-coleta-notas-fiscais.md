# Coleta de notas fiscais — Monitor de Contratos e Notas

*25/12/2026 — pedido do Reges: acompanhar no Go Live a emissão dos contratos e das
notas, comparar os impostos do Protheus com o legado e apontar ajustes no
Configurador de Tributos. A tela é o painel `/notas-digitro/` do DashboardIndex;
este repositório só faz a leitura da base.*

## Rota

`/api/cron/coleta-notas` (Bearer `CRON_SECRET`), chamada pelo pg_cron.
`?contratos=1` relê também os contratos (mesmo SELECT da aba Contratos).
A resposta traz contagens e erros, nunca dado de cliente.

## O que lê (só SELECT)

1. `ALL_TAB_COLUMNS`: quais campos existem. Campo ausente sai do SELECT.
2. SF2 + SA1 (cabeçalho), SD2 (itens), F2D (tributos do Configurador, pelo
   `D2_IDTRIB`), SC5 (pedido → contrato e planilha) e CND (medições).
3. Totais por dia de SF1 (entradas), SE5 (baixas) e CT2 (lançamentos).

## Onde grava

- `totvs.fat_notas`, `origem = 'protheus'`: uma linha por nota, com `trib` (iss,
  issRet, pis, cofins, irrf, csrf, inss, icms, ipi, difal, ibs, cbs, outros).
- `totvs.fat_docs`: `auto/*` (totais do dia), `prt/*` (pedidos e medições),
  `sync/protheus` (última leitura, erros, campos ausentes) e `sync/erro`.

## Decisões

- Tributo do Configurador só completa o que o legado deixou zerado. Código que
  não casa com a tabela `FAT_TRIB` aparece em `trib.outros`.
- Nota que some da SF2 vira `excluida`; nada é apagado.
- Sem itens ou pedidos a coleta falha inteira, para não apagar contrato e regime.
- Locação: planilha do tipo 007 ou série 999.

Teste: `python3 docs/testes/coleta-notas-back.py`.
