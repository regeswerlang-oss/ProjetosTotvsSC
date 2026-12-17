-- Aba Contratos — auditoria dos contratos importados (16/12/2026)
-- Spec: docs/specs/2026-12-16-aba-contratos-importados.md
--
-- Dois lados, gravados separados porque chegam em momentos diferentes:
--   ESPERADO  = os JSONs que o cliente usou na importação (um por contrato),
--               resumidos no navegador e gravados por planilha (ctrimp_*).
--   PROTHEUS  = o que a base gravou (CN9/CNA/CNB/CNF + SA1), lido pela REST
--               (tscmonit/query) ou pelo CSV do script no console TCloud.
-- A comparação é feita na leitura (GET /api/contratos/<customer>), nunca gravada.

create table if not exists cockpit.ctrimp_lotes (
  id            bigserial primary key,
  customer      text not null,
  nome          text,
  carregado_em  timestamptz not null default now(),
  carregado_por text,
  contratos     int not null default 0,
  planilhas     int not null default 0,
  fechado       boolean not null default false
);
create index if not exists ctrimp_lotes_cust on cockpit.ctrimp_lotes (customer, carregado_em desc);

create table if not exists cockpit.ctrimp_esperado (
  lote_id        bigint not null references cockpit.ctrimp_lotes(id) on delete cascade,
  customer       text not null,
  arquivo        text,
  contrato       text not null,          -- como veio no JSON: 0104/2022
  contrato_chave text not null,          -- só dígitos: 01042022
  seq            int  not null,          -- posição da planilha no JSON (1..n)
  tipo_venda     text,
  cliente_ctr    text,
  loja_ctr       text,
  cliente        text,
  loja           text,
  tipo_plan      text,
  produtos       text,
  data_inicio    text,
  vigencia       int,
  cond_pag       text,
  vendedor       text,
  valor_original numeric(18,2),
  valor_itens    numeric(18,2),
  n_legado       int,
  soma_legado    numeric(18,2),
  ult_leg_ref    text,                   -- MM/AAAA do último faturamento pago (regular)
  ult_leg_valor  numeric(18,2),
  n_parcelas     int,
  soma_parcelas  numeric(18,2),
  valor_mensal   numeric(18,2),
  prim_comp      text,
  ult_comp       text,
  convencao      text,                   -- A (mês do serviço) | B (mês seguinte) | ''
  divergencias   text[] not null default '{}',
  parcelas       jsonb not null default '[]'::jsonb,
  primary key (lote_id, contrato_chave, seq)
);
create index if not exists ctrimp_esperado_cust on cockpit.ctrimp_esperado (customer, contrato_chave);

create table if not exists cockpit.ctrimp_coletas (
  id            bigserial primary key,
  customer      text not null,
  ambiente      text not null,
  origem        text not null default 'rest',   -- rest | upload
  environment   text,
  lido_em       timestamptz not null default now(),
  duracao_ms    int,
  linhas        int,
  contratos     int,
  planilhas     int,
  disparado_por text
);
create index if not exists ctrimp_coletas_cust on cockpit.ctrimp_coletas (customer, ambiente, lido_em desc);

create table if not exists cockpit.ctrimp_protheus (
  coleta_id      bigint not null references cockpit.ctrimp_coletas(id) on delete cascade,
  filial         text,
  contrato       text not null,
  contrato_chave text not null,
  revisao        text,
  situacao       text,
  tipo_ctr       text,
  dt_inicio      text,
  dt_fim         text,
  cond_pag       text,
  cn9_vlatu      numeric(18,2),
  cn9_saldo      numeric(18,2),
  planilha       text not null,
  tipo_plan      text,
  cliente        text,
  loja           text,
  nome_cliente   text,
  cnpj           text,
  cna_vltot      numeric(18,2),
  cna_saldo      numeric(18,2),
  qtd_itens      int,
  produtos       text,
  soma_cnb       numeric(18,2),
  saldo_med_cnb  numeric(18,2),
  n_parcelas     int,
  soma_parcelas  numeric(18,2),
  parcelas       jsonb not null default '[]'::jsonb,
  primary key (coleta_id, filial, contrato_chave, planilha)
);
create index if not exists ctrimp_protheus_chave on cockpit.ctrimp_protheus (coleta_id, contrato_chave);

-- Mesmo regime das demais tabelas cockpit.*: só a função da Vercel (service
-- role / DATABASE_URL) lê e escreve; nada exposto ao anon.
alter table cockpit.ctrimp_lotes    enable row level security;
alter table cockpit.ctrimp_esperado enable row level security;
alter table cockpit.ctrimp_coletas  enable row level security;
alter table cockpit.ctrimp_protheus enable row level security;

-- 17/12/2026: a base tem contratos com os mesmos dígitos (0058/2022 e 0058-IMP/2022).
-- A chave da coleta passa a ser o número completo.
alter table cockpit.ctrimp_protheus drop constraint if exists ctrimp_protheus_pkey;
alter table cockpit.ctrimp_protheus add primary key (coleta_id, filial, contrato, planilha);
create index if not exists ctrimp_protheus_chave_idx on cockpit.ctrimp_protheus (coleta_id, contrato_chave);
