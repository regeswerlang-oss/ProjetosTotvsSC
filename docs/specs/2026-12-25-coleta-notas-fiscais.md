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
- Tipo da nota (`_fat_tipo`): código de serviço 99.04 no item é locação e os demais códigos são
  NFS-e. Sem código, vale espécie SPED = produto (NF-e) e planilha 007 ou série 999 = locação.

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
- Com o `TSCTSSREST` 1.1: `MONITORFAIXA` do NFeSBRA (NF-e) e `MONITORX` do NFSE001 (NFS-e),
  nota a nota, em `bruto.monitor` (`rec`, `erros: [[código, mensagem]]`, `falha`). Nota
  não autorizada é relida sempre.
- Primeira leitura real em 28/12/2026: a SF3 traz código e mensagem. Em 29 NFS-e a mensagem é
  só "Schema Invalido", e o detalhe está no `MONITORX`.

### O que existe de padrão (TDN, lido em 28/12/2026)

| Serviço | O que entrega | Por que não basta aqui |
|---|---|---|
| `TSSAPIDOC` (REST do TSS), pageId 811237572 | XML e DANFE da NF-e | Precisa do REST ligado no TSS; o Portal do Cliente (718992131) não o oferece para NFS-e. `MV_FNPCTSS` vazio e `MV_SPEDGRV` = 1 (o portal pede 2) |
| `LOCW042NF` (REST do Protheus, SIGALOC), pageId 1020370917 | Notas de saída com XML, por cliente | A consulta passa pela FPY, vazia na base |
| `MONITORX` (SOAP do TSS), pageId 683375454 | Status e rejeições da NFS-e | SOAP: alguém precisa chamar, e é o que o `TSCTSSREST` faz |

Não achamos no TDN um REST padrão que devolva status e rejeição.

**Situação em 28/12/2026: fonte não compilado nem chamado em ambiente nenhum. Os nomes
dos campos vêm do TDN e do Manual Técnico do TSS; se o client da base diferir, a nota volta
com `erro_status` e o XML continua vindo.**

Na mesma mudança: notas desde 01/11/2026, medições só da revisão atual do contrato e
notas importadas à mão (`prt-xml-*`) deixam de ser marcadas como excluídas.

**Retenções e valor (28/12/2026):** a retenção que a SF2 deixa zerada (em geral a CSLL) vem das
regras S00101 a S00112 do Configurador (F2D). Em parte das notas o `F2_VALBRUT` já vem sem as
retenções; `valor` guarda o bruto (itens + IPI) quando a diferença é exatamente a retenção, e o
número original fica em `bruto.valbrut`.

**Base de testes (29/12/2026, pedido do Reges):** `?ambiente=teste` lê a base de testes e grava em
`totvs.fat_notas_teste` e `totvs.fat_docs_teste`; os contratos vão para `ctrimp_coletas` com
`ambiente='teste'`. Sem o parâmetro vale a produção, e outro valor devolve 400. Tabelas separadas
porque outros painéis leem `fat_notas` direto e não podem ver nota de teste. Só pelo botão, nada agendado.

**Perfis do Configurador (30/12/2026):** `bruto.pf` traz `cli` (perfis do cliente, F22), `prod` (perfis de cada
código de produto, F24) e `op` (perfil de operação das regras aplicadas: F2D → F2B por `F2D_IDCAD`). Lista vazia
quer dizer sem perfil no cadastro; chave ausente, tabela não lida. O perfil de todos (`TPP001`) não entra.
Os nomes ficam em `fat_docs` (`prt`/`F20`); o código se repete entre os tipos (02 cliente, 03 operação, 04 produto).
O código em `bruto.tribGen` (`F2D_TRIB`) é a regra aplicada (`F2B_REGRA`); a descrição está em `fat_docs` (`prt`/`F2B`).

**Base limpa (01/01/2027):** nota que sai da SF2 fica `excluida`. Se o número voltar, é outra nota: o que veio do
XML e o retorno do TSS da antiga não passam para ela, e o XML é buscado de novo. Leitura de contratos sem nenhuma
linha também grava coleta, para o painel não seguir mostrando contratos que já não existem.
