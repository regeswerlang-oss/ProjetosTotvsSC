# Aba Contratos — auditoria dos contratos importados

*16/12/2026 — pedido do Reges na validação dos contratos que a Dígitro importou
na base de Produção (504 contratos, 787 planilhas, JSON de 15/12/2026).*
SQL: `docs/sql/2026-12-16-contratos-importados.sql`.

## A pergunta

"O que o cliente mandou importar é o que a base gravou, e o que ele mandou faz
sentido?" São duas perguntas, por isso há dois grupos de divergência:

| Grupo | Compara | Exemplo |
|---|---|---|
| **A\*** (JSON) | o JSON com ele mesmo e com o legado que veio junto | implantação já paga entrando com saldo (A1), competência repetida (A4), cronograma em período já pago (A6) |
| **P\*** (base) | o JSON com CN9/CNA/CNB/CNF da base | contrato que não gravou (P01), CNF com soma diferente (P07), parcela com mês ou valor diferente (P08) |

`I1` (cliente da planilha ≠ do contrato) é informativo e não conta como erro.

## Decisões

- **Esperado vem dos JSONs, resumidos no navegador.** O pacote cru passa de
  8 MB e a função da Vercel recusa corpo acima de 4,5 MB. O navegador manda só
  o que a comparação usa (cabeçalho, itens, cronograma novo e o resumo do
  legado), em envios de 150 planilhas. As regras A* rodam no servidor
  (`_ctr_analisa`), uma vez, na gravação.
- **Base lida pela REST ou pelo CSV.** O mesmo SELECT (`_ctr_sql`) vai pelo
  `tscmonit/query` no ⚡ Coletar ou sai no 🗄 Script SQL para o console TCloud.
  Oracle apenas, por enquanto (LISTAGG).
- **Comparação na leitura.** `GET /api/contratos/<customer>` cruza o último
  lote do esperado com a última coleta da base escolhida; nada de resultado
  gravado envelhecendo. Guardam-se as 3 últimas coletas por base.
- **Casamento de planilha:** dentro do contrato, seq do JSON = `CNA_NUMERO`
  numérico (000001 = 1); o que sobra casa por posição. Planilha da base sem par
  vira P03.
- **Interna para operar** (`require_interno` em carregar, coletar, script e
  upload); consulta liberável e marcada sensível (traz valor de contrato).

## Convenção de competência

Na Dígitro convivem duas: **A** (competência = mês do serviço) e **B** (mês
seguinte). A8/A9 e A6/A7 julgam cada planilha pela convenção que ela mesma
mostra (distância entre o último "Ref." pago no legado e a 1ª competência).

## Rotas

| Método | Rota | Papel |
|---|---|---|
| GET | `/api/contratos/<c>?ambiente=` | resumo + linhas comparadas + códigos |
| GET | `/api/contratos/<c>/planilha?chave=&seq=&ambiente=` | parcelas lado a lado |
| POST | `/api/contratos/<c>/esperado` | grava planilhas do JSON (lote) |
| GET | `/api/contratos/<c>/script?ambiente=` | SELECT para o console |
| POST | `/api/contratos/<c>/coletar?ambiente=` | lê a base pela REST |
| POST | `/api/contratos/<c>/upload?ambiente=` | grava o CSV do console |

## Próximos passos

Medição e pedido de venda (CND/SC5/SC6) da competência corrente para conferir
o valor que vai faturar, quando a validação passar para a homologação.

## Vista "Por competência" (16/12/2026)

Valor a faturar mês a mês, JSON × base. `GET /api/contratos/<customer>/competencias?ambiente=`
devolve, por planilha casada, três mapas `{MM/AAAA: valor}`:

- `j`: cronograma novo do JSON;
- `b`: CNF como está na base (CNF_COMPET × CNF_VLPREV);
- `a`: CNF ajustada, sem parcelas repetidas (mesma parcela + competência + valor) e,
  quando a planilha inteira bate com o JSON deslocando um mês, com a competência +1.

A tela soma pelo filtro de texto/código (ignora "Só com divergência"), destaca a
competência atual, mostra o total das competências anteriores (medições atrasadas)
e abre o detalhe por cliente ao clicar no mês. O CSV da vista sai por competência × cliente.

Novos códigos: **P11** parcelas em dobro na CNF; **P12** competência da CNF um mês antes da do JSON.
O SELECT passa a trazer `CNF_NUMERO AS CRONOGRAMA` para identificar o cronograma repetido.

## Cronogramas por planilha (17/12/2026)

A coleta traz `CNF_NUMERO`; cada planilha da base mostra a quantidade de cronogramas e o Σ de
cada um (`p.cronogramas`). A comparação com o JSON usa um cronograma por planilha (o que bate,
ou o de menor número); os demais aparecem como repetição (P11). Vista Planilhas: colunas
"Cronog." e "Σ por cronograma"; detalhe com uma coluna por cronograma. Vista Por cliente:
planilhas sem/2 cronogramas, Σ CNF de 1 cronograma × JSON, Σ CNF de todos. Novo **P13**: planilha
sem cronograma, com saldo, cujo legado pago cobre o valor original (saldo deveria ser zero).

## Número completo do contrato (17/12/2026)

A base tem contratos com os mesmos dígitos e nomes diferentes (0058/2022 e 0058-IMP/2022;
0580-IMP/2024 com a planilha 1 e 0580/2024 com a planilha 2). A coleta passa a agrupar pelo
número completo (PK `coleta_id, filial, contrato, planilha`); antes, planilhas de mesmo número
nos dois contratos eram somadas numa só, e os cronogramas dos dois pareciam duplicados.
O casamento com o JSON continua pelos dígitos, planilha a planilha; entre candidatos de mesmo
número vence o de CNB igual ao JSON e, depois, o de número igual ao do JSON. A planilha que
sobra entra como P03, com o número do contrato da base.
