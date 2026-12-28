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

## XML das notas, buscado no TSS (26/12/2026)

Pedido do Reges: comparar bases, alíquotas e DIFAL nota a nota com novembro, com o
XML vindo do TSS por dentro do Protheus, via REST. As tabelas do TSS não ficam no
banco do Protheus, então SQL não alcança.

- Fonte novo `fontes/tlpp/TSCTSSREST.tlpp`, só leitura, mesmo `MV_TSCTOKN` e mesmo
  `[HTTPURI]` do TSCMONITREST:
  - `GET /tsctss/ping`: base, filial e, com o token, URL e entidade do TSS.
  - `POST /tsctss/xml`: `{recnos: [...]}` (até 30 R_E_C_N_O_ da SF2) ou `{doc, serie}`.
    Chama `RETORNANOTASNX` (NF-e) ou `RETORNANFSE` (NFS-e), como o DANFE e o DANFSE.
    Os XMLs voltam em Base64. Erro de uma nota fica na nota.
- Instalação: compilar no RPO do ambiente do REST e reiniciar o serviço. Precisa dos
  clients `WSNFESBRA` e `WSNFSE001` no RPO, que já atendem o DANFE e o DANFSE.
- A coleta grava as notas e, com o tempo que sobra, pede em lotes de 10 os XMLs que
  faltam: `fat_docs`, `col = 'xml'`, `id` da nota. Pede de novo quando a situação ou
  o valor muda. `sync/xml` guarda a contagem ou o erro (404 = fonte não compilado).
- Quem lê o XML é o painel (`lerXml`); a releitura da SF2 não desfaz o que veio dele.
- O ambiente sai do `tpAmb` do XML, não do parâmetro.

## Status e rejeições (28/12/2026)

- Sem compilar nada: a coleta lê na SF3 o que o monitor padrão grava (`F3_CODRSEF` na
  NF-e, `F3_CODRET` na NFS-e, `F3_DESCRET`, `F3_PROTOC`) e guarda em `bruto.tss`. Só tem
  valor depois que alguém, ou o job, passou pelo monitor.
- Com o `TSCTSSREST` 1.1: `MONITORFAIXA` nota a nota, em `bruto.monitor`
  (`rec`, `erros: [[código, mensagem]]`, `falha`). Nota não autorizada é relida sempre.
- REST padrão que entregue XML e status: pesquisa em aberto no TDN (as páginas não abrem
  da nuvem). Candidata: "DT Download da Danfe (padrão) + XML", pageId 818454756. Se
  servir, substitui o TSCTSSREST.
- O uso dos campos da SF3 veio de fonte não oficial: confirmar com dado real.

**Situação em 28/12/2026: fonte não compilado nem chamado em ambiente nenhum. Os nomes
do monitor da NFS-e não foram conferidos no client da base; se diferirem, a nota volta
com `erro_status` e o XML continua vindo.**

Na mesma mudança: notas desde 01/11/2026, medições só da revisão atual do contrato e
notas importadas à mão (`prt-xml-*`) deixam de ser marcadas como excluídas.
