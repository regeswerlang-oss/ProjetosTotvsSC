#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Projetos · TOTVS SC — backend serverless (Vercel)
=================================================
Porte do Projetos/server.py + pci_client.py para função serverless.

- Lista de projetos: lida de cockpit.projetos (Supabase), sincronizada de HORA
  em HORA pelo pg_cron do Supabase (jobid 7 "projetos-sync" -> GET
  /api/cron/sync com Bearer CRON_SECRET) e sob demanda pelo botão "Sincronizar
  API" (POST /api/sync?page=N, paginado pelo front para não estourar os 60s).
- RECORTE: só entram projetos da regional (região do coordenador titular ou
  auxiliar em SYNC_REGIOES), de clientes de cockpit.clientes, ou de clientes da
  regional com projeto ainda vivo. Ver no_recorte() — e a MESMA regra em SQL em
  purga_fora_do_recorte().
- Detalhe (mapa/cronograma): AO VIVO na API PCI, com cache curto em memória.
- Login e recorte por cliente: mesmos do ecossistema (cockpit.usuarios_login +
  cockpit.usuario_clientes). Admin vê todos os clientes.
"""
from __future__ import annotations

import base64, csv, email.message, hashlib, hmac, imaplib, io, json, os, re, secrets, \
    time, unicodedata, urllib.parse, zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import psycopg2, psycopg2.extras, requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg2.extras import execute_values
from flask import Flask, Response, request, redirect, make_response
from werkzeug.exceptions import HTTPException

BASE_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = BASE_DIR / "web"          # NÃO usar "public/": a Vercel serviria estático
                                    # antes da função e furaria a porta de login.

DATABASE_URL = os.environ.get("DATABASE_URL", "")
TASKS_BASE = os.environ.get("TASKS_SC_BASE_URL", "https://api.tscst.com.br/restAPI").rstrip("/")
TASKS_USER = os.environ.get("TASKS_USERNAME", "")
TASKS_PASS = os.environ.get("TASKS_PASSWORD", "")
SESSION_SECRET = os.environ.get("SESSION_SECRET", "dev-insecure-secret")
CRON_SECRET = os.environ.get("CRON_SECRET", "")

# ── Recorte do sync (regional SC Sul + clientes do Cockpit) ─────────────────
# A API PCI devolve os ~1.7 mil projetos de TODA a TOTVS SC. Só interessam os da
# regional e os dos clientes atendidos: sem isso a lista vira palheiro e o cron
# grava 700 projetos que ninguém abre. Um projeto entra se a REGIÃO do
# coordenador (titular OU auxiliar) estiver em SYNC_REGIOES, ou se o cliente
# estiver em cockpit.clientes. SYNC_REGIOES vazio = sem filtro (volta ao antigo).
SYNC_REGIOES = {r.strip() for r in os.environ.get("SYNC_REGIOES", "201,202,211").split(",")
                if r.strip()}
# O cron apaga o que está fora do recorte (projeto que trocou de coordenador/
# região some da base). SYNC_PURGE=0 desliga.
SYNC_PURGE = os.environ.get("SYNC_PURGE", "1").strip().lower() not in ("0", "false", "off")
# Terceiro critério: cliente DA regional cujo projeto ainda está vivo, mesmo com
# coordenador de outra região (ex.: PRODUZA/203, GROWTH/601, SOLFACIL/302 — todos
# clientes 201). Sem o corte por status isso arrastaria 644 projetos finalizados.
SYNC_ENCERRADOS = {"finalizado", "cancelado"}
SESSION_TTL = 12 * 3600
COOKIE_NAME = "proj_sess"

LISTA_URL = f"{TASKS_BASE}/custom/tscst/pci/api/v1/projetos"
MAPA_URL = f"{TASKS_BASE}/PCITConectaProjetos/mapa"
CRONO_URL = f"{TASKS_BASE}/PCITConectaProjetos/cronograma"

app = Flask(__name__)

# ── Roteamento na Vercel — o contrato "?__path=" ────────────────────────────
# Com `destination: "/api/index"` (seco), a Vercel entrega à função o caminho de
# DESTINO: o Flask recebe PATH_INFO=/api/index em TODA request, nenhuma rota casa
# e tudo cai no catch-all `/<path:asset>` → 404 "Rota de API desconhecida." (o
# site inteiro morre, inclusive `/` e `/api/health`). O `vercel.json` passa o
# caminho original em `?__path=/$1` e este middleware o devolve ao PATH_INFO.
# Os dois andam em par: mexeu no destination, mexa aqui.
FUNC_PATHS = ("/api/index", "/api/index.py")


class _VercelRewritePath:
    """Devolve ao PATH_INFO o caminho original vindo em ?__path=.
    Inerte quando o PATH_INFO já chega certo (dev local ou se a Vercel voltar a
    preservar o caminho)."""

    def __init__(self, wsgi):
        self.wsgi = wsgi

    def __call__(self, environ, start_response):
        if environ.get("PATH_INFO", "") in FUNC_PATHS:
            pares = urllib.parse.parse_qsl(environ.get("QUERY_STRING", ""),
                                           keep_blank_values=True)
            resto = [(k, v) for k, v in pares if k != "__path"]
            path = next((v for k, v in pares if k == "__path"), "") \
                or environ.get("HTTP_X_VERCEL_ORIGINAL_PATH", "")
            if path:
                if "?" in path:                      # query que veio no próprio $1
                    path, extra = path.split("?", 1)
                    resto += urllib.parse.parse_qsl(extra, keep_blank_values=True)
                environ["PATH_INFO"] = path if path.startswith("/") else "/" + path
                environ["QUERY_STRING"] = urllib.parse.urlencode(resto)
        return self.wsgi(environ, start_response)


app.wsgi_app = _VercelRewritePath(app.wsgi_app)


class PCIUnavailable(Exception):
    """API PCI indisponível (timeout/5xx persistente) — erro esperado."""


# ── util ────────────────────────────────────────────────────────────────────
def _json(o, code=200):
    return Response(json.dumps(o, ensure_ascii=False, default=str), status=code,
                    mimetype="application/json")


def _err(code, msg):
    return _json({"ok": False, "error": msg}, code)


def _slug(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", s.lower())


@app.errorhandler(Exception)
def _on_error(e):
    if isinstance(e, HTTPException):
        return e
    if isinstance(e, PCIUnavailable):
        return _json({"ok": False, "error": str(e), "api_indisponivel": True}, 503)
    return _json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


# ── Postgres (Supabase) ─────────────────────────────────────────────────────
def db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL não configurada.")
    c = psycopg2.connect(DATABASE_URL, connect_timeout=10)
    c.autocommit = True
    return c


def q(sql, params=None, one=False):
    with db() as c, c.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params or ())
        if cur.description is None:
            return None
        rows = cur.fetchall()
        return (rows[0] if rows else None) if one else rows


def execute(sql, params=None):
    with db() as c, c.cursor() as cur:
        cur.execute(sql, params or ())


# ── Sessão / login (mesmo padrão do ecossistema) ────────────────────────────
def _sign(p):
    return hmac.new(SESSION_SECRET.encode(), p.encode(), hashlib.sha256).hexdigest()


def make_session(email, nome, view_as=None):
    d = {"e": email, "n": nome, "x": int(time.time()) + SESSION_TTL}
    if view_as:
        d["v"] = view_as          # admin simulando a visão de outro usuário
    raw = json.dumps(d)
    b = base64.urlsafe_b64encode(raw.encode()).decode()
    return f"{b}.{_sign(b)}"


def read_session():
    tok = request.cookies.get(COOKIE_NAME, "")
    if not tok or "." not in tok:
        return None
    b, sig = tok.rsplit(".", 1)
    if not hmac.compare_digest(sig, _sign(b)):
        return None
    try:
        d = json.loads(base64.urlsafe_b64decode(b.encode()).decode())
    except Exception:
        return None
    return d if int(d.get("x", 0)) > time.time() else None


def current_user():
    """Usuário REAL do login (nunca o simulado). Use para auditoria/escrita."""
    s = read_session()
    return s.get("e") if s else None


def is_admin(email):
    if not email:
        return False
    r = q("select coalesce(is_admin,false) adm from cockpit.usuarios_login "
          "where lower(email)=%s", (email.lower(),), one=True)
    return bool(r and r["adm"])


def effective_user():
    """Usuário cuja VISÃO vale. É o simulado (view_as) somente se quem está
    logado for admin de verdade — a simulação jamais amplia acesso, só restringe."""
    s = read_session()
    if not s:
        return None
    alvo = s.get("v")
    if alvo and is_admin(s.get("e")):
        return alvo
    return s.get("e")


def require_auth():
    return None if current_user() else _err(401, "Não autenticado.")


def require_admin():
    if not current_user():
        return _err(401, "Não autenticado.")
    if not is_admin(current_user()):
        return _err(403, "Apenas administradores.")
    return None


def verify_scrypt(stored, senha):
    """scrypt$salt$hash. O Cockpit gera com Node scryptSync(pw, saltString, 64):
    o salt vai como STRING (o hex em UTF-8). Tentamos essa variante primeiro e,
    como fallback, o salt decodificado de hex (formato legado)."""
    try:
        scheme, salt_hex, hash_hex = stored.split("$", 2)
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    dklen = len(hash_hex) // 2
    variants = [salt_hex.encode()]
    try:
        variants.append(bytes.fromhex(salt_hex))
    except ValueError:
        pass
    for salt in variants:
        for n in (16384, 32768, 8192, 65536):
            try:
                dk = hashlib.scrypt(senha.encode(), salt=salt, n=n, r=8, p=1,
                                    dklen=dklen, maxmem=132 * 1024 * 1024)
            except Exception:
                continue
            if hmac.compare_digest(dk.hex(), hash_hex):
                return True
    return False


# ── Acesso por cliente (admin vê tudo; comum só os liberados) ───────────────
def allowed_customers():
    email = effective_user()      # respeita o "ver como"
    if not email:
        return set()
    row = q("select coalesce(is_admin,false) adm from cockpit.usuarios_login "
            "where lower(email)=%s", (email.lower(),), one=True)
    if row and row["adm"]:
        return None
    rows = q("select customer from cockpit.usuario_clientes where lower(email)=%s",
             (email.lower(),))
    lib = {r["customer"] for r in rows}
    # Gestor de Demandas (09/11/2026): aqui ele vê os projetos em que atua como
    # consultor (usuario_clientes) E os clientes da carteira que ele gere. No
    # cockpit-unico-tsc é diferente de propósito: lá vê SÓ a carteira.
    if perfil_do(email) in PERFIS_POR_CARTEIRA:
        lib |= set(carteira_do_gestor(email))
    return lib


def carteira_do_gestor(email):
    """Clientes da carteira de demandas do gestor. Banco sem a tabela (migration
    0015 do cockpit-unico-tsc ainda não aplicada) = carteira vazia, nunca erro."""
    try:
        return [r["customer"] for r in q(
            "select customer from cockpit.carteira_demandas where lower(email)=%s",
            ((email or "").lower(),))]
    except Exception:
        return []


def deny_customer(cust):
    a = allowed_customers()
    return None if (a is None or cust in a) else _err(403, "Sem acesso a este cliente.")


# ── Perfil, abas liberadas e a ÁREA DE CLIENTES ─────────────────────────────
# TRÊS EIXOS, e confundi-los abre acesso:
#   allowed_customers() → QUAIS CLIENTES ele vê
#   abas_liberadas()    → QUE ABAS ele vê NAQUELE cliente
#   perfil              → ele é da TOTVS (interno) ou é o cliente
#
# Esconder o botão na tela NÃO é proteger: quem não é interno é barrado aqui,
# no servidor (require_interno), mesmo chamando a rota na mão.
PERFIS = ("admin", "gestor", "comum", "consultoria", "cliente", "leitor")
# 'consultoria' = consultor que trabalha nos projetos (TOTVS ou parceiro): tem o
# MESMO poder de 'comum', só o rótulo é próprio, para dar para separar quem é
# consultoria de quem é do time fixo sem inventar um terceiro eixo de permissão.
# ARMADILHA: a tabela usuarios_login é compartilhada com o cockpit-unico-tsc, e
# lá perfil desconhecido degrada para 'leitor' — o perfil novo tem que entrar no
# CHECK do banco E no src/lib/auth/perfis.ts antes de ser usado de verdade.
PERFIS_INTERNOS = ("admin", "gestor", "comum", "consultoria", "leitor")   # gente da TOTVS
# 'gestor' = Gestor de Demandas (09/11/2026). Poder de 'comum' + a CARTEIRA DE
# DEMANDAS (cockpit.carteira_demandas, um gestor por cliente). Continua podendo
# ter papel de consultor nos projetos (é interno). Mesmo trio de sempre: CHECK
# do banco (migration 0015 do cockpit-unico-tsc), aqui e o perfis.ts de lá.
PERFIS_POR_CARTEIRA = ("gestor",)
PERFIL_LABEL = {"admin": "Administrador", "gestor": "Gestor de Demandas",
                "comum": "Comum", "consultoria": "Consultoria",
                "cliente": "Cliente", "leitor": "Leitor"}

# Catálogo das abas do detalhe do projeto. 'cliente' diz se a aba PODE ser
# liberada para um usuário do cliente — 'consumo' fica de fora de propósito
# (é margem/valoração interna, não se mostra para o cliente).
ABAS = [
    {"id": "resumo",    "label": "Resumo",               "cliente": True},
    {"id": "crono",     "label": "Cronograma",           "cliente": True},
    # Plano de Trabalho (27/10/2026): substitui a planilha de atividades do CP.
    # Liberável ao cliente — o CP do cliente é quem mais usa (Minhas pendências).
    {"id": "plano",     "label": "Plano de Trabalho",    "cliente": True},
    # Plano de Virada (04/11/2026): fases, atividades e janela recomendada do
    # go-live. Liberável ao cliente para CONSULTA; incluir/editar/excluir é da
    # equipe TOTVS (require_interno nas rotas de escrita).
    {"id": "virada",    "label": "Plano de Virada",      "cliente": True},
    {"id": "modulos",   "label": "Por Módulo",           "cliente": True},
    {"id": "etapas",    "label": "Por Etapa",            "cliente": True},
    {"id": "consumo",   "label": "Consumo",              "cliente": True, "sensivel": True},
    {"id": "gaps",      "label": "GAPs",                 "cliente": True},
    {"id": "tarefas",   "label": "Tarefas",              "cliente": True},
    {"id": "cadastros", "label": "Cadastros e Movimentos", "cliente": True},
    {"id": "cobertura", "label": "Cobertura",            "cliente": True},
    {"id": "empresas",  "label": "Empresas e Compartilhamento", "cliente": True},
    {"id": "estrutura", "label": "Estrutura de Empresas", "cliente": True, "sensivel": True},
    {"id": "compara",   "label": "Compara (dicionário)",  "cliente": True, "sensivel": True},
    {"id": "auditoria", "label": "Auditoria de Tabelas",  "cliente": True, "sensivel": True},
    # Integrações (13/10/2026): filas Quírons/Ahgora/eSocial SST da base. Fica
    # interna por enquanto — o detalhe traz matrícula e nome de funcionário.
    {"id": "integracoes", "label": "Integrações",        "cliente": True, "sensivel": True},
    {"id": "prototipo", "label": "Protótipo",            "cliente": True},
    {"id": "transicao", "label": "Transição",            "cliente": True},
    # Radar (27/10/2026): definições pendentes da equipe TOTVS e do cliente,
    # alimentado pela leitura agendada (e-mails, transcrições, Drive, Tasks).
    # INTERNO por natureza — "cliente": False impede liberar na tela de Acessos.
    {"id": "radar",     "label": "Radar de Definições",  "cliente": False, "sensivel": True},
    # Pendências e Retornos (28/10/2026): a visão do CLIENTE — MIT006 espelhada,
    # itens do Radar marcados "visível ao cliente" e a prontidão por processo
    # do Diagnóstico (sem SQL, amostra nem nota interna).
    {"id": "pendencias", "label": "Pendências e Retornos", "cliente": True},
    # Documentação (30/10/2026): casa única da documentação por processo
    # (substitui a Página Indexada e absorve o Portal de Processos). Liberável:
    # o cliente só recebe as versões vigentes marcadas "cliente" — o recorte é
    # do servidor (_doc_payload), não da tela.
    {"id": "documentos", "label": "Documentação", "cliente": True},
    # Tributos (30/10/2026): Configurador de Tributos (FISA170) comparado entre
    # Produção e Teste. Liberável ao cliente — foi pedida para ser mostrada a
    # ele; a coleta continua só com a equipe TOTVS.
    {"id": "tributos",  "label": "Configurador de Tributos", "cliente": True},
    # Protótipo Core (09/11/2026): trilha ao vivo da proposta CRM → iPaaS →
    # ZA3 → Painel de Projetos → Contratos, lida pela REST da base durante o
    # protótipo integrado da Dígitro. Liberável ao cliente; a LEITURA na base
    # continua só com a equipe TOTVS (require_interno), como toda coleta.
    {"id": "core",      "label": "Protótipo Core",       "cliente": True},
    # Contratos (16/12/2026): auditoria dos contratos importados — JSONs da
    # importação × CN9/CNA/CNB/CNF da base. Sensível: traz valor de contrato.
    {"id": "contratos", "label": "Contratos importados", "cliente": True, "sensivel": True},
]
ABAS_IDS = [a["id"] for a in ABAS]
# 23/10/2026: TODAS as abas passaram a ser liberáveis para o perfil cliente
# (pedido do Reges). As que eram internas ficam marcadas "sensivel" — a tela de
# Acessos mostra ⚠ nelas: Consumo traz margem/valoração; Integrações, matrícula
# e nome de funcionário; Estrutura/Compara/Auditoria são de configuração.
ABAS_CLIENTE_OK = {a["id"] for a in ABAS if a["cliente"]}
# O que a área de clientes libera quando a liberação existe mas ninguém marcou
# aba nenhuma (coluna abas NULL). Protótipo de 03/09/2026: só Cadastros e
# Movimentos. Lista vazia ('{}') é diferente: aí é "nenhuma aba", de propósito.
ABAS_PADRAO_CLIENTE = ["cadastros"]


def perfil_do(email):
    """admin | comum | cliente | leitor. MESMA regra do cockpit-unico-tsc
    (src/lib/auth/perfis.ts): perfil VAZIO cai no is_admin legado; perfil
    PREENCHIDO mas desconhecido degrada para 'leitor', nunca para 'comum' —
    a tabela é compartilhada e um perfil novo pode chegar antes do deploy."""
    if not email:
        return "leitor"
    r = q("select perfil, coalesce(is_admin,false) adm from cockpit.usuarios_login "
          "where lower(email)=%s and ativo", (email.lower(),), one=True)
    if not r:
        return "leitor"
    p = (r["perfil"] or "").strip()
    if p in PERFIS:
        return p
    if not p:
        return "admin" if r["adm"] else "comum"
    return "leitor"


def eh_interno(email=None):
    """Interno = TOTVS. Usa o usuário EFETIVO: 'ver como' um cliente tem que
    mostrar a tela do cliente, senão a simulação não serve para conferir."""
    return perfil_do(email or effective_user()) in PERFIS_INTERNOS


def abas_liberadas(customer=None):
    """Abas do usuário efetivo. None = todas (interno).
    Sem customer devolve o mapa {customer: set(abas)} — é o que o front usa
    para montar a barra de abas do projeto aberto."""
    email = effective_user()
    if not email:
        return set() if customer else {}
    if perfil_do(email) in PERFIS_INTERNOS:
        return None
    rows = q("select customer, abas from cockpit.usuario_clientes where lower(email)=%s",
             (email.lower(),))
    mapa = {}
    for r in rows:
        lista = ABAS_PADRAO_CLIENTE if r["abas"] is None else list(r["abas"])
        mapa[r["customer"]] = {a for a in lista if a in ABAS_CLIENTE_OK}
    return mapa if customer is None else mapa.get(customer, set())


def deny_aba(customer, *abas):
    """Barra o acesso a uma aba NESTE cliente. Passe mais de uma quando a rota
    serve duas telas — /api/monitmov alimenta Cadastros E Cobertura."""
    if (d := deny_customer(customer)):
        return d
    lib = abas_liberadas(customer)
    if lib is None or (set(abas) & lib):
        return None
    return _err(403, "Esta aba não está liberada para você neste cliente.")


def require_interno():
    """Portão das ações de OPERAÇÃO: importar medição, script SQL, ambiente,
    coletar, cenários, publicar painel, sincronizar, decidir GAP. O usuário do
    cliente consulta e exporta — não opera."""
    if (r := require_auth()):
        return r
    if not eh_interno():
        return _err(403, "Ação restrita à equipe TOTVS.")
    return None


def hash_scrypt(senha):
    """Gera no ÚNICO formato que o ecossistema entende: scrypt$<saltHex>$<hashHex>,
    com o salt usado como STRING (o hex em UTF-8), N=16384 r=8 p=1 dklen=64 —
    igual ao scryptSync do Node no cockpit-unico-tsc. Gravar bcrypt aqui
    derruba o login de TODOS os dashboards: eles leem a mesma tabela."""
    salt_hex = secrets.token_hex(16)   # 32 hex -> hash de 168 chars, igual ao do cockpit
    dk = hashlib.scrypt(senha.encode(), salt=salt_hex.encode(), n=16384, r=8, p=1,
                        dklen=64, maxmem=132 * 1024 * 1024)
    return f"scrypt${salt_hex}${dk.hex()}"


def senha_provisoria():
    """Legível ao telefone: sem 0/O/1/l/I."""
    alfabeto = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alfabeto) for _ in range(12))


_RE_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+[.][A-Za-z]{2,}")


def emails_do_texto(v):
    """Aceita lista OU um blocão colado (vírgula, ponto-e-vírgula, quebra de
    linha, 'Nome <email>'). É isso que faz 'adicionar e-mails' ser prático:
    o admin cola o que veio do cliente e a tela entende."""
    txt = v if isinstance(v, str) else " ".join(str(x) for x in (v or []))
    vistos, out = set(), []
    for m in _RE_EMAIL.findall(txt):
        e = m.strip().lower()
        if e not in vistos:
            vistos.add(e)
            out.append(e)
    return out


# ── OAuth Tasks SC (a API PCI usa o mesmo) ──────────────────────────────────
_tok = {"t": None, "exp": 0}


def _token(force=False):
    now = time.time()
    if not force and _tok["t"] and _tok["exp"] - 120 > now:
        return _tok["t"]
    r = requests.post(f"{TASKS_BASE}/api/oauth2/v1/token",
                      data={"grant_type": "password", "username": TASKS_USER,
                            "password": TASKS_PASS},
                      headers={"Content-Type": "application/x-www-form-urlencoded"},
                      timeout=30)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"OAuth falhou HTTP {r.status_code}: {r.text[:200]}")
    d = r.json()
    _tok["t"] = d["access_token"]
    _tok["exp"] = now + int(d.get("expires_in", 3600))
    return _tok["t"]


def pci_get(url, params):
    """GET na API PCI com retry (401/5xx) e o encoding mentiroso (cp1252)."""
    ultimo = None
    for i in range(3):
        try:
            r = requests.get(url, params=params, timeout=(8, 40),
                             headers={"Authorization": f"Bearer {_token(force=i >= 1)}",
                                      "Accept": "application/json"})
        except (requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError,
                requests.exceptions.ReadTimeout) as ex:
            ultimo = ex
            time.sleep(1.5 * (i + 1))
            continue
        if r.status_code == 401 and i < 2:
            continue
        # 500 incluído: a API da TOTVS devolve 500 em soluços transitórios.
        if r.status_code in (500, 502, 503, 504) and i < 2:
            ultimo = f"HTTP {r.status_code}"
            time.sleep(1.5 * (i + 1))
            continue
        r.raise_for_status()
        txt = r.content.decode("utf-8", errors="replace")
        if "�" not in txt:
            return json.loads(txt)
        try:
            return json.loads(r.content.decode("cp1252"))
        except Exception:
            return json.loads(txt)
    raise PCIUnavailable(f"API Totvs SC indisponível após 3 tentativas — {ultimo}. "
                         f"Instabilidade temporária; tente novamente em instantes.")


# ── Páginas ─────────────────────────────────────────────────────────────────
def serve(name, ctype="text/html; charset=utf-8"):
    f = WEB_DIR / name
    if not f.exists():
        return _err(404, f"{name} não encontrado.")
    resp = Response(f.read_bytes(), mimetype=ctype)
    # A tela é um arquivo só e troca a cada deploy: sem no-store, aba ou
    # navegador com a versão antiga continuava sem as abas novas (04/11/2026).
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


@app.get("/login")
def page_login():
    return serve("login.html")


@app.get("/")
def page_root():
    return serve("index.html") if current_user() else redirect("/login", 302)


@app.get("/index.html")
def page_index():
    return serve("index.html") if current_user() else redirect("/login", 302)


# ── Auth API ────────────────────────────────────────────────────────────────
@app.post("/api/login")
def api_login():
    b = request.get_json(silent=True) or {}
    email = (b.get("email") or "").strip().lower()
    senha = b.get("senha") or ""
    if not email or not senha:
        return _err(400, "Informe e-mail e senha.")
    row = q("select email, nome, senha_hash, ativo from cockpit.usuarios_login "
            "where lower(email)=%s", (email,), one=True)
    if not row or not row["ativo"]:
        return _err(401, "Usuário não autorizado.")
    if not verify_scrypt(row["senha_hash"], senha):
        return _err(401, "Credenciais inválidas.")
    resp = make_response(_json({"ok": True, "email": row["email"], "nome": row["nome"]}))
    resp.set_cookie(COOKIE_NAME, make_session(row["email"], row["nome"] or ""),
                    max_age=SESSION_TTL, httponly=True, secure=True, samesite="Lax", path="/")
    return resp


@app.post("/api/logout")
def api_logout():
    r = make_response(_json({"ok": True}))
    r.set_cookie(COOKIE_NAME, "", max_age=0, path="/")
    return r


@app.get("/api/me")
def api_me():
    s = read_session()
    if not s:
        return _err(401, "Não autenticado.")
    real = s["e"]
    adm = is_admin(real)
    alvo = s.get("v") if (s.get("v") and adm) else None
    efetivo = alvo or real
    perfil = perfil_do(efetivo)
    lib = abas_liberadas()                 # None = interno (todas as abas)
    return _json({"ok": True, "email": real, "nome": s.get("n"), "is_admin": adm,
                  "view_as": alvo, "efetivo": efetivo,
                  "perfil": perfil,
                  "interno": perfil in PERFIS_INTERNOS,
                  # modo 'cliente' = ÁREA DE CLIENTES: mesma tela, sem as ações
                  # de operação e só com as abas liberadas.
                  "modo": "interno" if perfil in PERFIS_INTERNOS else "cliente",
                  "abas_catalogo": ABAS,
                  "abas": None if lib is None else {c: sorted(a) for c, a in lib.items()}})


@app.get("/api/usuarios")
def api_usuarios():
    """Lista de usuários para o seletor 'ver como' — só admin."""
    if (r := require_admin()):
        return r
    rows = q("""select u.email, u.nome, coalesce(u.is_admin,false) as is_admin, u.ativo,
                       (select count(*) from cockpit.usuario_clientes uc
                         where lower(uc.email)=lower(u.email)) as n_clientes
                from cockpit.usuarios_login u order by u.nome""")
    return _json({"ok": True, "usuarios": rows})


@app.post("/api/view-as")
def api_view_as():
    """Liga/desliga a simulação. Só admin. Body: {email} ou {email: null} p/ sair."""
    if (r := require_admin()):
        return r
    body = request.get_json(silent=True) or {}
    alvo = (body.get("email") or "").strip().lower() or None
    if alvo:
        u = q("select email from cockpit.usuarios_login where lower(email)=%s",
              (alvo,), one=True)
        if not u:
            return _err(404, "Usuário não encontrado.")
        alvo = u["email"]
    s = read_session()
    resp = make_response(_json({"ok": True, "view_as": alvo}))
    resp.set_cookie(COOKIE_NAME, make_session(s["e"], s.get("n"), view_as=alvo),
                    max_age=SESSION_TTL, httponly=True, secure=True,
                    samesite="Lax", path="/")
    return resp


# ── ACESSOS — e-mails x cliente x abas (tela "Acessos", só admin) ───────────
# A liberação vive em cockpit.usuario_clientes: (email, customer) já existia e
# agora carrega a coluna abas text[]. NULL = herda (interno vê tudo; cliente
# recebe ABAS_PADRAO_CLIENTE). '{}' = liberado no cliente e sem nenhuma aba.
@app.get("/api/acessos")
def api_acessos():
    if (r := require_admin()):
        return r
    usuarios = q("""select u.email, u.nome, u.perfil, coalesce(u.is_admin,false) as is_admin,
                           u.ativo, u.last_login,
                           (select ct.status from cockpit.credenciais_tasks ct
                             where ct.email = lower(u.email)) as cred_tasks,
                           exists (select 1 from cockpit.gmail_credenciais gc
                                    where gc.usuario = u.email) as cred_email
                      from cockpit.usuarios_login u
                     order by coalesce(u.nome, u.email)""")
    liberacoes = q("""select uc.email, uc.customer, uc.abas, uc.papel,
                             c.nome as cliente_nome
                        from cockpit.usuario_clientes uc
                        left join cockpit.clientes c on c.customer = uc.customer
                       order by uc.customer, uc.email""")
    clientes = q("select customer, nome, tipo from cockpit.clientes order by nome")
    try:
        carteira = q("select customer, email from cockpit.carteira_demandas order by customer")
        carteira_ok = True
    except Exception:          # banco sem a migration 0015: a tela não cai por isso
        carteira, carteira_ok = [], False
    # Papel e módulos vêm JUNTO das abas porque é a mesma pergunta do admin:
    # "o que essa pessoa faz neste cliente?". Ter que abrir o modal do protótipo
    # só para dizer que fulano valida Faturamento era o atrito que sobrava.
    return _json({"ok": True, "usuarios": usuarios, "liberacoes": liberacoes,
                  "clientes": clientes, "abas": ABAS, "perfis": list(PERFIS),
                  "perfil_label": PERFIL_LABEL,
                  "carteira": carteira, "carteira_ok": carteira_ok,
                  "abas_padrao_cliente": ABAS_PADRAO_CLIENTE,
                  "papeis": [{"id": p, "label": PROTO_PAPEL_LABEL[p],
                              "totvs": p in PROTO_PAPEIS_TOTVS} for p in PROTO_PAPEIS],
                  "modulos_cliente": modulos_por_cliente(),
                  "modulos_liberados": q("""select customer, email, modulo, papel
                                              from cockpit.proto_usuario_modulos
                                             order by customer, email, papel, modulo""")})


@app.post("/api/acessos")
def api_acessos_salvar():
    """Libera N e-mails em N clientes com as MESMAS abas, numa tacada.

    Cria o login de quem ainda não existe com uma senha provisória, devolvida
    UMA ÚNICA VEZ nesta resposta — não fica gravada em lugar nenhum, nem em log.

    Body: {emails: "colado ou lista", customers: [...], abas: [...],
           perfil: "cliente", criar_login: true,
           papel: null|"consultor"|…, papel_modulo: "executa"|"valida",
           modulos: ["Faturamento", …] ou ["*"]}
    """
    if (r := require_admin()):
        return r
    b = request.get_json(silent=True) or {}
    emails = emails_do_texto(b.get("emails"))
    customers = [str(c).strip() for c in (b.get("customers") or []) if str(c).strip()]
    abas = [a for a in (b.get("abas") or []) if a in ABAS_IDS]
    perfil = (b.get("perfil") or "cliente").strip().lower()
    criar = b.get("criar_login") is not False

    if not emails:
        return _err(400, "Nenhum e-mail válido no que foi colado.")
    if not customers:
        return _err(400, "Escolha pelo menos um cliente.")
    if perfil not in PERFIS:
        return _err(400, f"Perfil desconhecido: {perfil}")
    if perfil == "admin":
        return _err(400, "Perfil admin não se concede por aqui — admin vê todos os clientes.")
    # Aba fora do catálogo do cliente vira acesso indevido silencioso.
    if perfil == "cliente" and (fora := [a for a in abas if a not in ABAS_CLIENTE_OK]):
        return _err(400, "Abas não liberáveis para o perfil cliente: " + ", ".join(fora))
    # Cliente inexistente em cockpit.clientes = liberação que não aparece na tela.
    conhecidos = {r["customer"] for r in q("select customer from cockpit.clientes")}
    if (nc := [c for c in customers if c not in conhecidos]):
        return _err(409, "Cliente não cadastrado em cockpit.clientes: " + ", ".join(nc))

    criados, existentes = [], []
    for e in emails:
        row = q("select email, perfil, ativo from cockpit.usuarios_login "
                "where lower(email)=%s", (e,), one=True)
        if row:
            existentes.append({"email": row["email"], "perfil": row["perfil"],
                               "ativo": row["ativo"]})
            continue
        if not criar:
            return _err(409, f"{e} não tem login e 'criar login' está desligado.")
        pw = senha_provisoria()
        execute("""insert into cockpit.usuarios_login (email, senha_hash, nome, ativo, perfil, created_by)
                   values (%s,%s,%s,true,%s,%s)""",
                (e, hash_scrypt(pw), e.split("@")[0].replace(".", " ").title(),
                 perfil, current_user()))
        criados.append({"email": e, "senha_provisoria": pw})

    # Perfil dos que já existiam: só REBAIXA para 'cliente' se quem chamou pediu
    # explicitamente. Promover alguém por engano numa tela de liberação seria
    # exatamente o tipo de acidente que esta tela existe para evitar.
    if b.get("aplicar_perfil"):
        for e in [x["email"] for x in existentes]:
            execute("update cockpit.usuarios_login set perfil=%s, updated_at=now() "
                    "where lower(email)=%s and coalesce(is_admin,false)=false",
                    (perfil, e.lower()))

    # A FK de usuario_clientes aponta para usuarios_login(email) — casing EXATO.
    # Inserir o e-mail em minúsculo quando o login foi criado "Fulano@x.com"
    # estoura a FK. Sempre resolver o e-mail canônico do banco.
    canon = {r["email"].lower(): r["email"] for r in
             q("select email from cockpit.usuarios_login where lower(email) = any(%s)",
               (emails,))}
    if (sem := [e for e in emails if e not in canon]):
        return _err(500, "Login não encontrado após a criação: " + ", ".join(sem))
    pares = [(canon[e], c, abas) for e in emails for c in customers]
    with db() as conn, conn.cursor() as cur:
        execute_values(cur,
            """insert into cockpit.usuario_clientes (email, customer, abas, created_by)
               values %s
               on conflict (email, customer) do update set abas = excluded.abas""",
            [(e, c, a, current_user()) for e, c, a in pares])
    # ── Papel e módulos NESTE cliente ──────────────────────────────────────
    # É a mesma tabela que o modal "Equipe do protótipo" grava. Está aqui
    # porque liberar o consultor e dizer o que ele valida é UMA decisão só:
    # separar em duas telas era o que fazia sobrar consultor liberado no
    # cliente e sem módulo nenhum — e ele descobria isso ao ser barrado.
    alvos = [canon[e] for e in emails]
    papel = (b.get("papel") or "").strip() or None
    papel_mod = (b.get("papel_modulo") or "").strip() or None
    modulos = [str(m).strip() for m in (b.get("modulos") or []) if str(m).strip()]
    ignorados = []

    if papel:
        if papel not in PROTO_PAPEIS:
            return _err(400, f"Papel desconhecido: {papel}")
        # Papel de coordenação/validação é da TOTVS. Confere DEPOIS de criar o
        # login e de aplicar o perfil — senão recusaria o consultor que acabou
        # de ser criado com o perfil certo nesta mesma chamada.
        if papel in PROTO_PAPEIS_TOTVS:
            externos = [e for e in alvos if perfil_do(e) not in PERFIS_INTERNOS]
            if externos:
                return _err(409, "Papel da TOTVS não pode ser dado a login de cliente: "
                                 + ", ".join(externos))
        execute("""update cockpit.usuario_clientes set papel=%s
                    where customer=any(%s) and lower(email)=any(%s)""",
                (papel, customers, emails))

    if modulos:
        if papel_mod not in ("executa", "valida"):
            return _err(400, "Para liberar módulos, diga se a pessoa EXECUTA ou VALIDA.")
        # Módulo que não existe naquele cliente vira liberação fantasma: fica
        # gravada, não aparece em lugar nenhum e engana na próxima conferência.
        # '*' é o coringa "todos" e passa sempre.
        catalogo = {c: set(modulos_do_cliente(c)) for c in customers}
        linhas = []
        for c in customers:
            for m in modulos:
                if m == "*" or m in catalogo[c]:
                    linhas += [(c, e, m, papel_mod, None, current_user()) for e in alvos]
                else:
                    ignorados.append(f"{c} · {m}")
        # SUBSTITUI o conjunto daquele papel nos pares marcados: o que a tela
        # mostra desmarcado tem que sair, senão desmarcar não faria nada.
        execute("""delete from cockpit.proto_usuario_modulos
                    where customer=any(%s) and lower(email)=any(%s) and papel=%s""",
                (customers, emails, papel_mod))
        if linhas:
            with db() as conn, conn.cursor() as cur:
                execute_values(cur,
                    """insert into cockpit.proto_usuario_modulos
                         (customer, email, modulo, papel, processo, created_by) values %s
                       on conflict do nothing""", linhas)

    return _json({"ok": True, "emails": emails, "customers": customers, "abas": abas,
                  "criados": criados, "existentes": existentes,
                  "liberacoes": len(pares), "papel": papel,
                  "modulos": modulos if modulos else [], "papel_modulo": papel_mod,
                  "modulos_ignorados": sorted(set(ignorados))})


# ── CARTEIRA DE DEMANDAS — qual gestor cuida de cada cliente (09/11/2026) ────
# Um gestor por cliente (PK = customer). É o recorte do perfil 'gestor' no
# cockpit-unico-tsc (Cockpit e Triagem mostram SÓ a carteira) e soma aos
# clientes dele aqui. Vive em tabela própria e NÃO em usuario_clientes: lá ficam
# os projetos em que a pessoa é consultor, com papel e abas.
@app.post("/api/acessos/carteira")
def api_acessos_carteira():
    """Body: {customers: [...], email: "gestor@" | null}. email null = tira o
    gestor desses clientes. Só aceita login ativo com perfil 'gestor'."""
    if (r := require_admin()):
        return r
    b = request.get_json(silent=True) or {}
    customers = sorted({str(c).strip() for c in (b.get("customers") or []) if str(c).strip()})
    email = (b.get("email") or "").strip().lower() or None
    if not customers:
        return _err(400, "Escolha pelo menos um cliente.")
    conhecidos = {r["customer"] for r in q("select customer from cockpit.clientes")}
    if (nc := [c for c in customers if c not in conhecidos]):
        return _err(409, "Cliente não cadastrado em cockpit.clientes: " + ", ".join(nc))
    try:
        if email is None:
            execute("delete from cockpit.carteira_demandas where customer = any(%s)",
                    (customers,))
            return _json({"ok": True, "customers": customers, "email": None})
        u = q("select email, perfil, ativo from cockpit.usuarios_login where lower(email)=%s",
              (email,), one=True)
        if not u:
            return _err(404, f"Login não encontrado: {email}")
        if u["perfil"] not in PERFIS_POR_CARTEIRA:
            return _err(409, f"{u['email']} não tem o perfil Gestor de Demandas — "
                             "promova antes de dar carteira.")
        if not u["ativo"]:
            return _err(409, f"{u['email']} está inativo.")
        with db() as conn, conn.cursor() as cur:
            execute_values(cur,
                """insert into cockpit.carteira_demandas (customer, email, created_by)
                   values %s
                   on conflict (customer) do update
                      set email = excluded.email, updated_at = now(),
                          created_by = excluded.created_by""",
                [(c, u["email"], current_user()) for c in customers])
    except psycopg2.errors.UndefinedTable:
        return _err(503, "Tabela cockpit.carteira_demandas ainda não existe — aplique a "
                         "migration 0015_gestor_demandas do cockpit-unico-tsc.")
    return _json({"ok": True, "customers": customers, "email": u["email"]})


@app.post("/api/acessos/perfil")
def api_acessos_perfil():
    """Troca o perfil de um login existente (promover a Gestor de Demandas e
    voltar). Não concede nem tira 'admin' — isso é decisão rara, fica no banco."""
    if (r := require_admin()):
        return r
    b = request.get_json(silent=True) or {}
    email = (b.get("email") or "").strip().lower()
    perfil = (b.get("perfil") or "").strip().lower()
    if perfil not in PERFIS or perfil == "admin":
        return _err(400, f"Perfil inválido aqui: {perfil or '(vazio)'}")
    u = q("select email, perfil from cockpit.usuarios_login where lower(email)=%s",
          (email,), one=True)
    if not u:
        return _err(404, "Usuário não encontrado.")
    if u["perfil"] == "admin" or email == (current_user() or "").lower():
        return _err(409, "Perfil de administrador não se altera por aqui.")
    try:
        execute("update cockpit.usuarios_login set perfil=%s, updated_at=now() "
                "where email=%s", (perfil, u["email"]))
    except psycopg2.errors.CheckViolation:
        return _err(503, f"O banco ainda não aceita o perfil '{perfil}' — aplique a "
                         "migration 0015_gestor_demandas do cockpit-unico-tsc.")
    return _json({"ok": True, "email": u["email"], "perfil": perfil,
                  "antes": u["perfil"]})


@app.delete("/api/acessos")
def api_acessos_remover():
    """Tira a liberação de um par (email, customer). Não apaga o login."""
    if (r := require_admin()):
        return r
    email = (request.args.get("email") or "").strip().lower()
    customer = (request.args.get("customer") or "").strip()
    if not email or not customer:
        return _err(400, "Informe email e customer.")
    execute("delete from cockpit.usuario_clientes where lower(email)=%s and customer=%s",
            (email, customer))
    return _json({"ok": True})


@app.post("/api/acessos/senha")
def api_acessos_senha():
    """Nova senha provisória. Devolvida uma única vez — não fica gravada."""
    if (r := require_admin()):
        return r
    b = request.get_json(silent=True) or {}
    email = (b.get("email") or "").strip().lower()
    if not q("select 1 from cockpit.usuarios_login where lower(email)=%s", (email,), one=True):
        return _err(404, "Usuário não encontrado.")
    pw = senha_provisoria()
    execute("update cockpit.usuarios_login set senha_hash=%s, updated_at=now() "
            "where lower(email)=%s", (hash_scrypt(pw), email))
    return _json({"ok": True, "email": email, "senha_provisoria": pw})


@app.post("/api/acessos/ativo")
def api_acessos_ativo():
    if (r := require_admin()):
        return r
    b = request.get_json(silent=True) or {}
    email = (b.get("email") or "").strip().lower()
    ativo = bool(b.get("ativo"))
    if email == (current_user() or "").lower() and not ativo:
        return _err(409, "Você não pode se desativar.")
    execute("update cockpit.usuarios_login set ativo=%s, updated_at=now() "
            "where lower(email)=%s", (ativo, email))
    return _json({"ok": True, "email": email, "ativo": ativo})


@app.get("/api/health")
def api_health():
    info = {"ok": True, "service": "projetos-vercel",
            "recorte": {"regioes": sorted(SYNC_REGIOES), "purga": SYNC_PURGE},
            "env": {"DATABASE_URL": bool(DATABASE_URL), "TASKS_USERNAME": bool(TASKS_USER),
                    "TASKS_PASSWORD": bool(TASKS_PASS), "SESSION_SECRET": SESSION_SECRET != "dev-insecure-secret"},
            "db": False}
    try:
        r = q("select 1 ok", one=True)
        info["db"] = bool(r and r.get("ok") == 1)
        c = q("select count(*) n, max(synced_at) s from cockpit.projetos", one=True)
        info["projetos"] = c["n"]
        info["ultimo_sync"] = c["s"]
    except Exception as e:
        info["ok"] = False
        info["db_error"] = f"{type(e).__name__}: {e}"
    return _json(info)


# ── Raio X · maturidade da equipe (schema pdi) ──────────────────────────────
# Matriz consultor × módulo com escala 0..5 (0 não conhece → 5 especialista).
# Toda escrita passa pelas funções pdi.fn_*, que validam a escala e deixam a
# trigger registrar o histórico.
#
# QUEM VÊ O QUÊ — a regra toda mora aqui, não no front:
#   perfil 'consultoria'  → só a PRÓPRIA linha, e só edita a própria
#                           autoavaliação. Nunca vê a nota que o gestor deu a
#                           outra pessoa, nem o recorte da célula.
#   perfil 'gestor'       → igual a 'consultoria' (09/11/2026): o Gestor de
#                           Demandas vem da consultoria e gere a fila de
#                           demandas, não a maturidade dos colegas.
#   admin / comum / leitor → a célula inteira (é o CP e o time fixo).
#   cliente                → nada: require_interno() barra antes.
# O vínculo login→consultor é o e-mail em pdi.consultores.email, preenchido na
# sub-aba Cadastro. SEM vínculo, um 'consultoria' não vê linha nenhuma — falhar
# fechado é melhor que mostrar a pessoa errada.
RX_SO_EU = ("consultoria", "gestor")
RX_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                     r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _rx_uuid(v):
    v = (str(v or "")).strip()
    return v if RX_UUID.match(v) else None


def _rx_nivel(v):
    """None limpa a célula; fora de 0..5 é erro, não silêncio."""
    if v in (None, ""):
        return None, None
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None, "nível precisa ser um número de 0 a 5."
    if not 0 <= n <= 5:
        return None, "nível fora da escala 0..5."
    return n, None


def _rx_par(b):
    cons, mod = _rx_uuid(b.get("consultor")), _rx_uuid(b.get("modulo"))
    if not cons or not mod:
        return None, None, _err(400, "consultor e módulo precisam ser UUID.")
    return cons, mod, None


def _rx_ctx():
    """(email, perfil, so_eu, meu_id). so_eu=True ⇒ enxerga uma linha só."""
    email = effective_user() or ""
    perfil = perfil_do(email)
    so_eu = perfil in RX_SO_EU
    meu = q("select id from pdi.consultores where ativo and lower(email)=%s",
            (email.lower(),), one=True) if email else None
    return email, perfil, so_eu, (meu["id"] if meu else None)


def _rx_gestor():
    """Portão das ações de gestão: nota do gestor, meta, cadastro, frente,
    vínculo de e-mail e arquivamento. Consultor não mexe em nada disso."""
    if (r := require_interno()):
        return r
    if perfil_do(effective_user() or "") in RX_SO_EU:
        return _err(403, "Ação restrita à coordenação.")
    return None


@app.get("/api/raiox")
def api_raiox():
    if (r := require_interno()):
        return r
    email, perfil, so_eu, meu_id = _rx_ctx()
    if so_eu and not meu_id:
        return _json({"sem_vinculo": True, "eu": {"email": email, "perfil": perfil,
                      "so_eu": True, "consultor_id": None, "pode_gerir": False},
                      "niveis": [], "grupos": [], "consultores": [], "modulos": [],
                      "avaliacoes": [], "historico": []})
    if so_eu:
        row = q("select pdi.fn_snapshot_consultor(%s::uuid) as s", (meu_id,), one=True)
    else:
        row = q("select pdi.fn_snapshot() as s", one=True)
    s = (row or {}).get("s") or {}
    s["eu"] = {"email": email, "perfil": perfil, "so_eu": so_eu,
               "consultor_id": meu_id, "pode_gerir": not so_eu}
    return _json(s)


@app.post("/api/raiox/nivel")
def api_raiox_nivel():
    if (r := require_interno()):
        return r
    b = request.get_json(silent=True) or {}
    campo = (b.get("campo") or "").strip()
    if campo not in ("auto", "gestor", "meta"):
        return _err(400, "campo deve ser auto, gestor ou meta.")
    nivel, erro = _rx_nivel(b.get("valor"))
    if erro:
        return _err(400, erro)
    cons, mod, falha = _rx_par(b)
    if falha:
        return falha

    _, _, so_eu, meu_id = _rx_ctx()
    if so_eu:
        # O consultor preenche a própria autoavaliação — e só isso.
        if campo != "auto":
            return _err(403, "Você só pode preencher a sua autoavaliação.")
        if not meu_id or cons != meu_id:
            return _err(403, "Você só pode avaliar a sua própria linha.")

    row = q("select pdi.fn_set_nivel(%s::uuid, %s::uuid, %s, %s::smallint) as r",
            (cons, mod, campo, nivel), one=True)
    return _json(row["r"] if row else {"ok": True})


@app.post("/api/raiox/detalhe")
def api_raiox_detalhe():
    if (r := _rx_gestor()):
        return r
    b = request.get_json(silent=True) or {}
    cons, mod, falha = _rx_par(b)
    if falha:
        return falha
    prazo = (b.get("prazo") or "").strip() or None
    row = q("select pdi.fn_set_detalhe(%s::uuid, %s::uuid, %s, %s::date) as r",
            (cons, mod, (b.get("obs") or "").strip(), prazo), one=True)
    return _json(row["r"] if row else {"ok": True})


@app.post("/api/raiox/frente")
def api_raiox_frente():
    if (r := _rx_gestor()):
        return r
    b = request.get_json(silent=True) or {}
    cons = _rx_uuid(b.get("consultor"))
    frente = (b.get("frente") or "").strip()
    if not cons:
        return _err(400, "consultor precisa ser UUID.")
    if not frente:
        return _err(400, "a frente não pode ficar vazia.")
    row = q("select pdi.fn_set_frente(%s::uuid, %s) as r", (cons, frente), one=True)
    return _json(row["r"] if row else {"ok": True})


@app.post("/api/raiox/email")
def api_raiox_email():
    """Vincula o login do consultor à linha dele. É isto que faz o recorte
    'só a minha linha' funcionar — sem e-mail, o consultor não vê nada."""
    if (r := _rx_gestor()):
        return r
    b = request.get_json(silent=True) or {}
    cons = _rx_uuid(b.get("consultor"))
    if not cons:
        return _err(400, "consultor precisa ser UUID.")
    row = q("select pdi.fn_set_email(%s::uuid, %s) as r",
            (cons, (b.get("email") or "").strip()), one=True)
    return _json(row["r"] if row else {"ok": True})


@app.post("/api/raiox/modulo")
def api_raiox_modulo():
    if (r := _rx_gestor()):
        return r
    b = request.get_json(silent=True) or {}
    codigo = re.sub(r"\s+", "_", (b.get("codigo") or "").strip()).upper()
    nome = (b.get("nome") or "").strip()
    grupo = (b.get("grupo") or "").strip()
    if not codigo or not nome or not grupo:
        return _err(400, "código, nome e grupo são obrigatórios.")
    row = q("select pdi.fn_upsert_modulo(%s, %s, %s, %s, %s) as r",
            (codigo, nome, (b.get("sigla") or "").strip(), grupo,
             bool(b.get("critico"))), one=True)
    return _json(row["r"] if row else {"ok": True})


@app.post("/api/raiox/consultor")
def api_raiox_consultor():
    if (r := _rx_gestor()):
        return r
    b = request.get_json(silent=True) or {}
    codigo = (b.get("codigo") or "").strip().upper()
    nome = (b.get("nome") or "").strip()
    if not codigo or not nome:
        return _err(400, "código e nome são obrigatórios.")
    row = q("select pdi.fn_upsert_consultor(%s, %s, %s, %s, %s) as r",
            (codigo, nome, (b.get("funcao") or "").strip(),
             (b.get("celula") or "201").strip(),
             (b.get("frente") or "Funcional").strip() or "Funcional"), one=True)
    return _json(row["r"] if row else {"ok": True})


@app.post("/api/raiox/arquivar")
def api_raiox_arquivar():
    if (r := _rx_gestor()):
        return r
    b = request.get_json(silent=True) or {}
    tipo = (b.get("tipo") or "").strip()
    alvo = _rx_uuid(b.get("id"))
    if tipo not in ("modulo", "consultor"):
        return _err(400, "tipo deve ser modulo ou consultor.")
    if not alvo:
        return _err(400, "id precisa ser UUID.")
    row = q("select pdi.fn_arquivar(%s, %s::uuid) as r", (tipo, alvo), one=True)
    return _json(row["r"] if row else {"ok": True})


# ── Dados ───────────────────────────────────────────────────────────────────
@app.get("/api/clientes")
def api_clientes():
    if (r := require_auth()):
        return r
    allowed = allowed_customers()
    rows = q("select customer, nome from cockpit.clientes order by nome")
    out = [{"codigo": r["customer"], "nome": r["nome"], "chave": _slug(r["nome"])}
           for r in rows if allowed is None or r["customer"] in allowed]
    return _json({"ok": True, "clientes": out})


@app.get("/api/projetos")
def api_projetos():
    """Lista da tabela sincronizada, já recortada pelos clientes liberados."""
    if (r := require_auth()):
        return r
    allowed = allowed_customers()
    rows = q("select * from cockpit.projetos order by nome_cliente_projeto, codigo_projeto")
    nomes = {r["customer"]: r["nome"] for r in q("select customer, nome from cockpit.clientes")}
    projetos, sync = [], None
    for r in rows:
        cli = r["codigo_cliente_projeto"]
        if allowed is not None and cli not in allowed:
            continue
        sync = sync or r["synced_at"]
        p = dict(r.get("raw") or {})
        p.update({
            "codigo_projeto": r["codigo_projeto"],
            "codigo_cliente_projeto": cli,
            "nome_cliente_projeto": r["nome_cliente_projeto"],
            "descricao_projeto": r["descricao_projeto"],
            "nome_coordenador_projeto": r["nome_coordenador_projeto"],
            "status_projeto": r["status_projeto"],
            "tipo_projeto": r["tipo_projeto"],
            "versao_projeto": r["versao_projeto"],
            "_nome_cliente_local": nomes.get(cli) or r["nome_cliente_projeto"],
        })
        projetos.append(p)
    return _json({"ok": True, "total": len(projetos), "projetos": projetos,
                  "sincronizado_em": sync})


@app.post("/api/sync")
def api_sync():
    """Sincroniza UMA página da API PCI para cockpit.projetos.
    O front chama page=1,2,3… enquanto hasNext for true (evita timeout)."""
    if (r := require_interno()):
        return r
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de sincronizar.")
    page = int(request.args.get("page", 1))
    size = int(request.args.get("pageSize", 200))
    data = pci_get(LISTA_URL, {"page": page, "pageSize": size})
    if not isinstance(data, dict):
        return _err(502, "Resposta inesperada da API PCI.")
    items, ignorados = filtra_recorte(data.get("items") or [])
    for p in items:
        cod = p.get("codigo_projeto")
        if not cod:
            continue
        execute("""
            insert into cockpit.projetos (codigo_projeto, codigo_cliente_projeto,
              nome_cliente_projeto, descricao_projeto, nome_coordenador_projeto,
              status_projeto, tipo_projeto, versao_projeto, raw, synced_at)
            values (%s,%s,%s,%s,%s,%s,%s,%s,%s,now())
            on conflict (codigo_projeto) do update set
              codigo_cliente_projeto=excluded.codigo_cliente_projeto,
              nome_cliente_projeto=excluded.nome_cliente_projeto,
              descricao_projeto=excluded.descricao_projeto,
              nome_coordenador_projeto=excluded.nome_coordenador_projeto,
              status_projeto=excluded.status_projeto,
              tipo_projeto=excluded.tipo_projeto,
              versao_projeto=excluded.versao_projeto,
              raw=excluded.raw, synced_at=now()
        """, (cod, p.get("codigo_cliente_projeto"), p.get("nome_cliente_projeto"),
              p.get("descricao_projeto"), p.get("nome_coordenador_projeto"),
              p.get("status_projeto"), p.get("tipo_projeto"), p.get("versao_projeto"),
              json.dumps(p)))
    return _json({"ok": True, "page": page, "gravados": len(items),
                  "ignorados": ignorados, "hasNext": bool(data.get("hasNext"))})


# ── Recorte: quem entra na base ─────────────────────────────────────────────
_CLIENTES_CACHE = {"t": 0.0, "v": frozenset()}


def clientes_cockpit(force=False):
    """customers liberados em cockpit.clientes — cache de 5 min.
    Se o banco falhar, devolve o último valor conhecido (nunca vazio por erro:
    conjunto vazio + regiões vazias apagaria a base inteira na purga)."""
    if not force and _CLIENTES_CACHE["v"] and time.time() - _CLIENTES_CACHE["t"] < 300:
        return _CLIENTES_CACHE["v"]
    try:
        v = frozenset(str(r["customer"] or "").strip()
                      for r in q("select customer from cockpit.clientes"))
    except Exception:
        return _CLIENTES_CACHE["v"]
    if v:
        _CLIENTES_CACHE.update(t=time.time(), v=v)
    return v


def no_recorte(p, clientes=None):
    """True se o projeto é da regional (região do coordenador titular ou auxiliar)
    ou de um cliente do Cockpit."""
    if not SYNC_REGIOES:
        return True
    for k in ("regiao_coordenador_projeto", "regiao_coordenador_auxiliar"):
        if str(p.get(k) or "").strip() in SYNC_REGIOES:
            return True
    if str(p.get("regiao_cliente_projeto") or "").strip() in SYNC_REGIOES \
            and str(p.get("status_projeto") or "").strip().lower() not in SYNC_ENCERRADOS:
        return True
    cli = str(p.get("codigo_cliente_projeto") or "").strip()
    return bool(cli) and cli in (clientes if clientes is not None else clientes_cockpit())


def filtra_recorte(items, clientes=None):
    if not SYNC_REGIOES:
        return list(items), 0
    clientes = clientes_cockpit() if clientes is None else clientes
    dentro = [p for p in items if no_recorte(p, clientes)]
    return dentro, len(items) - len(dentro)


def purga_fora_do_recorte():
    """Apaga de cockpit.projetos o que não casa mais com o recorte. Roda no fim do
    cron; a regra SQL é a MESMA do no_recorte() — mexeu numa, mexa na outra."""
    if not (SYNC_PURGE and SYNC_REGIOES):
        return 0
    regs = list(SYNC_REGIOES)
    with db() as c, c.cursor() as cur:
        cur.execute("""
            delete from cockpit.projetos
             where coalesce(btrim(raw->>'regiao_coordenador_projeto'), '') <> all(%s)
               and coalesce(btrim(raw->>'regiao_coordenador_auxiliar'), '') <> all(%s)
               and not (coalesce(btrim(raw->>'regiao_cliente_projeto'), '') = any(%s)
                        and lower(coalesce(btrim(status_projeto), '')) <> all(%s))
               and coalesce(btrim(codigo_cliente_projeto), '') not in (
                     select coalesce(btrim(customer), '') from cockpit.clientes)
        """, (regs, regs, regs, list(SYNC_ENCERRADOS)))
        return cur.rowcount or 0


# ── Sync completo para o CRON (pg_cron + pg_net) ────────────────────────────
def _upsert_projetos(items):
    """Upsert em LOTE (execute_values) — muito mais rápido que 1 insert por linha,
    o que é o que permite sincronizar as ~9 páginas dentro dos 60s da função."""
    rows = [(p.get("codigo_projeto"), p.get("codigo_cliente_projeto"),
             p.get("nome_cliente_projeto"), p.get("descricao_projeto"),
             p.get("nome_coordenador_projeto"), p.get("status_projeto"),
             p.get("tipo_projeto"), p.get("versao_projeto"), json.dumps(p))
            for p in items if p.get("codigo_projeto")]
    if not rows:
        return 0
    with db() as c, c.cursor() as cur:
        execute_values(cur, """
            insert into cockpit.projetos (codigo_projeto, codigo_cliente_projeto,
              nome_cliente_projeto, descricao_projeto, nome_coordenador_projeto,
              status_projeto, tipo_projeto, versao_projeto, raw, synced_at)
            values %s
            on conflict (codigo_projeto) do update set
              codigo_cliente_projeto=excluded.codigo_cliente_projeto,
              nome_cliente_projeto=excluded.nome_cliente_projeto,
              descricao_projeto=excluded.descricao_projeto,
              nome_coordenador_projeto=excluded.nome_coordenador_projeto,
              status_projeto=excluded.status_projeto,
              tipo_projeto=excluded.tipo_projeto,
              versao_projeto=excluded.versao_projeto,
              raw=excluded.raw, synced_at=now()
        """, rows, template="(%s,%s,%s,%s,%s,%s,%s,%s,%s,now())", page_size=200)
    return len(rows)


def _cron_autorizado():
    """O cron não tem sessão: autentica por Authorization: Bearer <CRON_SECRET>.
    Aceita também ?secret= para facilitar teste manual."""
    if not CRON_SECRET:
        return False
    auth = request.headers.get("Authorization", "")
    tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    return hmac.compare_digest(tok or request.args.get("secret", ""), CRON_SECRET)


@app.route("/api/cron/sync", methods=["GET", "POST"])
def api_cron_sync():
    """Sincroniza TODAS as páginas da API PCI numa tacada. Disparado de hora em
    hora pelo pg_cron do Supabase (via pg_net). Não exige login — exige o Bearer."""
    if not _cron_autorizado():
        return _err(401, "CRON_SECRET inválido ou ausente.")
    ini = time.time()
    page, total, paginas, ignorados = 1, 0, 0, 0
    clientes = clientes_cockpit(force=True)
    while page <= 50:
        data = pci_get(LISTA_URL, {"page": page, "pageSize": 200})
        if not isinstance(data, dict):
            break
        items, fora = filtra_recorte(data.get("items") or [], clientes)
        ignorados += fora
        total += _upsert_projetos(items)
        paginas += 1
        if not data.get("hasNext"):
            break
        page += 1
    apagados = purga_fora_do_recorte()
    dur = int((time.time() - ini) * 1000)
    try:
        execute("""insert into cockpit.sync_log
                   (source, status, started_at, finished_at, duration_ms,
                    tickets_processed, tickets_upserted)
                   values ('projetos-vercel','success', to_timestamp(%s), now(), %s, %s, %s)""",
                (ini, dur, total, total))
    except Exception:
        pass
    return _json({"ok": True, "paginas": paginas, "projetos": total,
                  "ignorados": ignorados, "apagados": apagados,
                  "regioes": sorted(SYNC_REGIOES), "duration_ms": dur})


# ── MONITCAD — status dos cadastros (aba "Cadastros") ───────────────────────
def _data_iso(v):
    """Aceita '20260427' (AAAAMMDD) ou '2026-04-27'; devolve ISO ou None."""
    s = str(v or "").strip()
    if re.fullmatch(r"\d{8}", s):
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else None


def _dt_hora(v):
    """('11/08/2026 11:43') -> ('2026-08-11', '11:43'). Aceita também ISO e AAAAMMDD."""
    s = str(v or "").strip()
    if not s:
        return None, None
    hora = None
    if " " in s:
        s, _, h = s.partition(" ")
        hora = h.strip()[:8] or None
    if m := re.fullmatch(r"(\d{2})[/-](\d{2})[/-](\d{4})", s):
        d, mes, a = m.groups()
        return f"{a}-{mes}-{d}", hora
    return _data_iso(s), hora


# Nomes de coluna aceitos no CSV (sem acento, maiúsculo, sem espaço/underscore)
# QTD_REAL / QTD_ESTIMADA estão aqui por um motivo concreto: o script SQL que a
# própria aba gera usa esses nomes, e em 18/08/2026 uma medição da Olim entrou
# com as 112 tabelas e realizado = 0 porque a coluna não era reconhecida. Ao
# acrescentar um alias novo, lembre que coluna ignorada vira ZERO silencioso.
CSV_COLS = {
    "MODULO": "modulo", "TABELA": "tabela", "DESCRICAO": "descricao",
    "QTDE": "realizado", "QTD": "realizado", "QUANTIDADE": "realizado",
    "REALIZADO": "realizado", "REGISTROS": "realizado", "CONTAGEM": "realizado",
    "QTDREAL": "realizado", "QTDATUAL": "realizado", "QTDREGISTROS": "realizado",
    "ESTIMATIVA": "estimativa", "META": "estimativa", "ESTIMADA": "estimativa",
    "PREVISTO": "estimativa", "QTDESTIMADA": "estimativa",
    "QTDESTIMATIVA": "estimativa", "QTDPREVISTA": "estimativa",
    "FILTRO": "filtro", "ETAPA": "etapa", "RESPONSAVEL": "responsavel",
    "STATUS": "status", "DATAPREV": "data_prev", "PREVISAO": "data_prev",
    "DTLEITURA": "_dt", "DATA": "_dt", "DATAMEDICAO": "_dt", "SEMANA": "_semana",
}

# Tabelas de CONFIGURAÇÃO do Protheus, não de cadastro do cliente: a contagem é
# do dicionário/parametrização que já vem com o produto (dezenas de milhares de
# linhas que ninguém "cadastra" no projeto), então elas poluíam a lista e nunca
# teriam estimativa. Retiradas da análise em 23/08/2026. Filtramos na importação
# para que um CSV gerado por um script antigo não as traga de volta.
# SX5 por GRUPO (SX5_S4, SX5_T3...) continua valendo — aquilo é cadastro de verdade.
TABELAS_IGNORADAS = {"SX5", "SX6", "SX7"}

# Documento e saldo NÃO são carga de cadastro: nota fiscal, pedido, título,
# ordem de produção, saldo de estoque e saldo contábil nascem da operação, não do
# trabalho de cadastramento do projeto. Somados junto, distorciam a contagem da
# aba Cadastros — e a pergunta que eles respondem ("a operação já rodou?") é a da
# aba Movimentos/Cobertura, que trabalha por cenário, não por contagem de tabela.
#
# Estas tabelas continuam sendo IMPORTADAS (o histórico não se perde); só entram
# com painel='movimento' e a aba Cadastros as filtra fora. Reversível: basta um
# update em cockpit.monitcad_tabelas.painel.
#
# Classificar aqui, e não só no script do Protheus, é o que impede a tabela de
# voltar quando alguém roda um script antigo — mesmo motivo do TABELAS_IGNORADAS.
TABELAS_MOVIMENTO = {
    "SC1", "SC7", "SC8",                       # compras: solicitação, pedido, cotação
    "SC5", "SC6",                              # pedido de venda
    "SF1", "SD1", "SF2", "SD2", "SF3",         # notas de entrada/saída e livros
    "SE1", "SE2", "SEB",                       # títulos e retorno bancário
    "SC2",                                     # ordem de produção
    "SB2", "SB8", "SB9", "SBF", "SBJ",         # saldos de estoque
    "SN3", "SN4",                              # saldos e movimentos do ativo
    "CV3",                                     # saldos contábeis
    "SL1", "SL2",                              # venda frente de loja
    "AB3", "AB4", "AB5",                       # orçamentos de serviço
    "AB6", "AB7", "AB8", "AB9", "ABC",         # ordens de serviço e apontamentos
    "CN9", "CNB",                              # contratos: cabeçalho e itens da planilha
}


def _painel_da_tabela(tabela):
    return "movimento" if (tabela or "").strip().upper() in TABELAS_MOVIMENTO else "cadastro"

# Só para a mensagem de erro — os nomes na forma em que o usuário escreve
QTD_ACEITOS = "QTDE, QTD, QTD_REAL, QUANTIDADE, REALIZADO, REGISTROS"


def _norm_col(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Z0-9]", "", s.upper())


def _csv_para_body(texto):
    """Converte o CSV de status de cadastros no mesmo formato do
    historico-semanal.json. Uma medição por data encontrada em DT_LEITURA."""
    amostra = texto[:4096]
    try:
        dial = csv.Sniffer().sniff(amostra, delimiters=",;\t|")
    except csv.Error:
        dial = csv.excel
    linhas = list(csv.reader(io.StringIO(texto), dial))
    if not linhas:
        raise ValueError("CSV vazio.")
    cabec = [CSV_COLS.get(_norm_col(c)) for c in linhas[0]]
    if "tabela" not in cabec:
        raise ValueError("CSV sem a coluna TABELA. Esperado: MODULO, TABELA, "
                         "DESCRICAO, DT_LEITURA, SEMANA, QTDE.")
    # Sem coluna de quantidade a medição entraria inteira zerada e pareceria uma
    # base vazia. Falhar aqui é MUITO mais barato do que descobrir depois.
    if "realizado" not in cabec:
        raise ValueError(f"CSV sem coluna de quantidade — aceito: {QTD_ACEITOS}. "
                         "Cabeçalho recebido: "
                         + ", ".join(c.strip() for c in linhas[0] if c.strip()))

    por_data = {}
    for linha in linhas[1:]:
        if not any((c or "").strip() for c in linha):
            continue
        reg = {}
        for col, val in zip(cabec, linha):
            if col:
                reg[col] = (val or "").strip()
        if not reg.get("tabela"):
            continue
        dt, hora = _dt_hora(reg.pop("_dt", ""))
        if not dt:
            raise ValueError("CSV sem data válida em DT_LEITURA (ex.: 11/08/2026 11:43).")
        semana = reg.pop("_semana", "")
        med = por_data.setdefault(dt, {
            "data_iso": dt, "hora_medicao": hora,
            "semana": int(re.sub(r"^.*W", "", semana) or 0) or None,
            "tabelas": [],
        })
        for k in ("realizado", "estimativa"):
            if k in reg:
                reg[k] = float(str(reg[k]).replace(".", "").replace(",", ".") or 0)
        if "data_prev" in reg:
            reg["data_prev"] = _dt_hora(reg["data_prev"])[0]
        med["tabelas"].append(reg)

    if not por_data:
        raise ValueError("CSV sem linhas de tabela.")
    return {"medicoes": [por_data[d] for d in sorted(por_data)]}


AMBIENTES = ("producao", "teste")


def _ambiente():
    """Produção e teste são bases DIFERENTES: nunca somar as duas na mesma
    leitura. O ambiente vem sempre explícito do front."""
    a = (request.args.get("ambiente") or "producao").strip().lower()
    return a if a in AMBIENTES else "producao"


@app.get("/api/monitcad/<customer>")
def api_monitcad(customer):
    """Última medição + histórico de carga dos cadastros do cliente, no ambiente
    pedido. Sem medição naquele ambiente, devolve vazio:true."""
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "cadastros")):
        return d
    amb = _ambiente()
    proj = q("select * from cockpit.monitcad_projetos where customer=%s",
             (customer,), one=True)
    meds = q("""select id, data_medicao, semana, hora_medicao, origem
                  from cockpit.monitcad_medicoes
                 where customer=%s and ambiente=%s order by data_medicao""",
             (customer, amb))
    if not meds:
        return _json({"ok": True, "customer": customer, "projeto": proj, "ambiente": amb,
                      "vazio": True, "tabelas": [], "serie": [], "total_medicoes": 0})
    ult = meds[-1]
    # painel='cadastro': documento e saldo vivem na aba Movimentos (ver
    # TABELAS_MOVIMENTO). O filtro precisa estar em TODAS as consultas da aba —
    # deixar de fora a dos módulos ou a da série faria os totais brigarem com a
    # lista logo abaixo deles.
    tabelas = q("""select tabela, descricao, modulo, filtro, realizado, estimativa,
                          percentual, data_prev, etapa, responsavel, status
                     from cockpit.monitcad_tabelas
                    where medicao_id=%s and painel='cadastro'
                    order by modulo nulls last, realizado desc, tabela""", (ult["id"],))
    # Sem monitcad.estimativas cadastradas não existe % de carga — só contagem.
    tem_est = any(float(t["estimativa"] or 0) > 0 for t in tabelas)
    modulos = q("""select coalesce(modulo,'(sem módulo)') as modulo,
                          count(*) as tabelas,
                          count(*) filter (where realizado > 0) as com_carga,
                          sum(realizado) as registros
                     from cockpit.monitcad_tabelas
                    where medicao_id=%s and painel='cadastro'
                    group by 1 order by 4 desc, 1""", (ult["id"],))
    serie = q("""select m.data_medicao, m.semana,
                        sum(t.realizado)  as realizado,
                        sum(t.estimativa) as estimativa,
                        count(*) filter (where t.realizado > 0) as tabelas_com_carga,
                        case when sum(t.estimativa) > 0
                             then round(100.0 * sum(t.realizado) / sum(t.estimativa), 1)
                             else null end as pct
                   from cockpit.monitcad_medicoes m
                   join cockpit.monitcad_tabelas t on t.medicao_id = m.id
                  where m.customer=%s and m.ambiente=%s and t.painel='cadastro'
                  group by m.data_medicao, m.semana
                  order by m.data_medicao""", (customer, amb))
    return _json({"ok": True, "customer": customer, "projeto": proj, "ambiente": amb,
                  "vazio": False, "ultima_medicao": ult["data_medicao"],
                  "total_medicoes": len(meds), "tem_estimativa": tem_est,
                  "tabelas": tabelas, "modulos": modulos, "serie": serie})


SQL_EVO_MEDICOES = """
with med as (
  select id, data_medicao, hora_medicao,
         to_char(data_medicao,'IYYY')||'-W'||lpad(to_char(data_medicao,'IW'),2,'0') as semana_iso,
         row_number() over (partition by to_char(data_medicao,'IYYY-IW')
                            order by data_medicao desc, id desc) = 1 as fim_semana
    from cockpit.monitcad_medicoes
   where customer = %s and ambiente = %s
)
select m.data_medicao, m.semana_iso, m.fim_semana, m.hora_medicao,
       count(t.*)                              as tabelas,
       count(*) filter (where t.realizado > 0) as com_carga,
       sum(t.realizado)                        as realizado,
       sum(t.estimativa)                       as estimativa
  from med m
  join cockpit.monitcad_tabelas t on t.medicao_id = m.id and t.painel = 'cadastro'
 group by 1, 2, 3, 4
 order by 1
"""

SQL_EVO_MATRIZ = """
with med as (
  select id, data_medicao
    from cockpit.monitcad_medicoes
   where customer = %s and ambiente = %s
), ult as (
  select id from med order by data_medicao desc, id desc limit 1
)
select t.tabela,
       max(t.descricao) as descricao,
       max(t.modulo)    as modulo,
       max(t.estimativa) filter (where t.medicao_id = (select id from ult)) as estimativa,
       jsonb_object_agg(to_char(m.data_medicao,'YYYY-MM-DD'), t.realizado)  as serie
  from med m
  join cockpit.monitcad_tabelas t on t.medicao_id = m.id and t.painel = 'cadastro'
 group by t.tabela
 order by max(t.modulo) nulls last, t.tabela
"""


@app.get("/api/monitcad/<customer>/evolucao")
def api_monitcad_evolucao(customer):
    """Evolução dos cadastros entre medições: eixo de medições + matriz
    tabela x medição. Ranking e consolidação semanal são derivados no front a
    partir daqui — o banco devolve o retrato bruto, uma vez só.

    A estimativa vem SÓ da última medição: é o retrato vigente. Pegar o max()
    de todas faria uma estimativa antiga, já corrigida para baixo, continuar
    valendo. E `serie` só tem chave nas datas em que a tabela foi medida — a
    ausência da chave significa fora do escopo naquela data, que é diferente de
    medida com zero."""
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "cadastros")):
        return d
    amb = _ambiente()
    medicoes = q(SQL_EVO_MEDICOES, (customer, amb))
    if not medicoes:
        return _json({"ok": True, "customer": customer, "ambiente": amb,
                      "vazio": True, "medicoes": [], "tabelas": []})
    return _json({"ok": True, "customer": customer, "ambiente": amb,
                  "vazio": False, "medicoes": medicoes,
                  "tabelas": q(SQL_EVO_MATRIZ, (customer, amb))})


@app.delete("/api/monitcad/<customer>/medicao")
def api_monitcad_medicao_remover(customer):
    """Apaga uma medição inteira — a daquela data, naquele ambiente.

    Só admin: não há desfazer e a medição some do histórico de todo mundo. O
    caso real é o import que entrou zerado: enquanto ele está lá, a série mostra
    uma queda que não existiu."""
    if (r := require_admin()):
        return r
    # A simulação ('ver como') só restringe: apagar medição enquanto se olha a
    # tela de outro é o jeito mais fácil de destruir histórico sem perceber.
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de apagar medições.")
    if (d := deny_customer(customer)):
        return d
    amb = _ambiente()
    data = _data_iso(request.args.get("data"))
    if not data:
        return _err(400, "Informe a data da medição (AAAA-MM-DD).")

    ids = q("""select id from cockpit.monitcad_medicoes
                where customer=%s and ambiente=%s and data_medicao=%s""",
            (customer, amb, data))
    if not ids:
        return _err(404, f"Nenhuma medição de {data} na base {amb} deste cliente.")
    linhas = 0
    for a in ids:
        r0 = q("select count(*) n from cockpit.monitcad_tabelas where medicao_id=%s",
               (a["id"],), one=True)
        linhas += int(r0["n"] if r0 else 0)
        execute("delete from cockpit.monitcad_tabelas where medicao_id=%s", (a["id"],))
        execute("delete from cockpit.monitcad_medicoes where id=%s", (a["id"],))

    # ultima_medicao tem que recuar junto, senão o cabeçalho do projeto passa a
    # apontar para uma medição que não existe mais
    execute("""update cockpit.monitcad_projetos p
                  set ultima_medicao = (select max(m.data_medicao)
                                          from cockpit.monitcad_medicoes m
                                         where m.customer = p.customer
                                           and m.ambiente = 'producao'),
                      updated_at = now()
                where p.customer=%s""", (customer,))
    return _json({"ok": True, "customer": customer, "ambiente": amb, "data": data,
                  "medicoes": len(ids), "linhas": linhas})


# sm0 = P0 (leitura da SM0) e empresas = P1 da aba Empresas e Compartilhamento
SCRIPT_TIPOS = ("cadastros", "movimentos", "sm0", "empresas")


def _tipo_script():
    t = (request.args.get("tipo") or "cadastros").strip().lower()
    return t if t in SCRIPT_TIPOS else "cadastros"


@app.get("/api/monitcad/<customer>/script")
def api_monitcad_script(customer):
    """Script SQL de contagem customizado do cliente.

    Um por tipo (cadastros/movimentos) e válido para as DUAS bases: o escopo de
    tabelas é o mesmo em produção e em teste, o que muda é onde rodar — e disso
    cuida o cabeçalho, que o front reescreve na hora de exibir."""
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    tipo = _tipo_script()
    row = q("""select customer, tipo, sql, dialeto, sufixo, updated_by, updated_at
                 from cockpit.monitcad_scripts
                where customer=%s and tipo=%s""", (customer, tipo), one=True)
    return _json({"ok": True, "customer": customer, "tipo": tipo, "script": row})


@app.post("/api/monitcad/<customer>/script")
def api_monitcad_script_salvar(customer):
    """Salva o script colado. Quem enxerga o cliente pode salvar — mesma régua
    da importação de medição —, e fica registrado quem foi."""
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de salvar o script.")
    if not q("select 1 from cockpit.clientes where customer=%s", (customer,), one=True):
        return _err(409, f"Cliente {customer} não cadastrado em cockpit.clientes.")

    body = request.get_json(silent=True) or {}
    sql = (body.get("sql") or "").strip()
    if len(sql) < 20:
        return _err(400, "Cole o script antes de salvar.")
    # O script nunca é executado aqui — vai para o console do Protheus. A única
    # checagem é que exista um SELECT, o que também deixa passar CTE (WITH ...).
    if not re.search(r"\bselect\b", sql, re.I):
        return _err(400, "O script precisa conter um SELECT.")

    tipo = _tipo_script()
    dialeto = (body.get("dialeto") or "")[:20] or None
    # Console do TCloud (Oracle) recusa o ';' final com "Esta consulta apresenta
    # erros" — sem ORA- nenhum. Gravar já sem ele evita levar o erro para a
    # base; o SQL Server aceita os dois, então lá o texto fica como veio.
    if dialeto == "oracle":
        sql = re.sub(r"(\s*;)+\s*$", "", sql)
    execute("""insert into cockpit.monitcad_scripts
                 (customer, tipo, sql, dialeto, sufixo, updated_by, updated_at)
               values (%s,%s,%s,%s,%s,%s, now())
               on conflict (customer, tipo) do update set
                 sql=excluded.sql, dialeto=excluded.dialeto, sufixo=excluded.sufixo,
                 updated_by=excluded.updated_by, updated_at=now()""",
            (customer, tipo, sql, dialeto,
             (body.get("sufixo") or "")[:10] or None, current_user()))
    return _json({"ok": True, "customer": customer, "tipo": tipo, "bytes": len(sql)})


@app.delete("/api/monitcad/<customer>/script")
def api_monitcad_script_remover(customer):
    """Apaga o script salvo — o modal volta a abrir com o gerado."""
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de remover o script.")
    execute("delete from cockpit.monitcad_scripts where customer=%s and tipo=%s",
            (customer, _tipo_script()))
    return _json({"ok": True, "customer": customer, "tipo": _tipo_script(), "removido": True})


# ── Catálogo de tabelas e seleção por projeto (14/10/2026) ──────────────────
# Pedido do Cássio: escolher por checkbox, POR PROJETO, quais tabelas monitorar,
# e cadastrar tabela nova sem mexer na query. O catálogo é GLOBAL (uma tabela do
# Protheus é a mesma em qualquer cliente); a seleção é do projeto e pode trocar
# o módulo de agrupamento só ali (SA3 em Financeiro na Digitro).
# Sem seleção gravada nada muda: o script segue saindo da última medição.
RE_TABELA = re.compile(r"^[A-Z][A-Z0-9]{2}$")


def _txt(v, n):
    v = (v or "").strip()
    return v[:n] if v else None


@app.get("/api/monitcad/catalogo")
def api_monitcad_catalogo():
    if (r := require_interno()):
        return r
    rows = q("""select c.tabela, c.modulo, c.descricao, c.filtro, c.painel, c.origem,
                       c.ativo, c.updated_by, c.updated_at,
                       (select count(*) from cockpit.monitcad_selecao s
                         where s.tabela = c.tabela) as projetos
                  from cockpit.monitcad_catalogo c
                 order by c.modulo, c.tabela""")
    return _json({"ok": True, "tabelas": rows})


@app.post("/api/monitcad/catalogo")
def api_monitcad_catalogo_salvar():
    """Inclui ou altera uma tabela do catálogo. Tabela nova nasce 'manual' — é o
    que permite apagar depois sem arriscar uma do conjunto padrão."""
    if (r := require_interno()):
        return r
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de alterar o catálogo.")
    b = request.get_json(silent=True) or {}
    tab = (b.get("tabela") or "").strip().upper()
    if not RE_TABELA.match(tab):
        return _err(400, "Tabela inválida — use o alias de 3 caracteres do Protheus (ex.: SA1, DA0, Z01).")
    if tab in TABELAS_IGNORADAS:
        return _err(400, f"{tab} fica fora do monitoramento (SX5/SX6/SX7 não são cadastro do projeto).")
    mod = _txt(b.get("modulo"), 40)
    if not mod:
        return _err(400, "Informe o módulo (ex.: Faturamento, Compras, GFE).")
    desc = _txt(b.get("descricao"), 120) or ""
    filtro = _txt(b.get("filtro"), 400)
    if filtro and re.search(r";|--|/\*|\b(drop|delete|update|insert|alter|truncate|exec)\b", filtro, re.I):
        return _err(400, "O filtro aceita só a condição do WHERE (sem ';', comentário ou comando).")
    row = q("""insert into cockpit.monitcad_catalogo
                 (tabela, modulo, descricao, filtro, painel, origem, created_by, updated_by)
               values (%s,%s,%s,%s,%s,'manual',%s,%s)
               on conflict (tabela) do update set
                 modulo=excluded.modulo, descricao=excluded.descricao, filtro=excluded.filtro,
                 ativo=true, updated_by=excluded.updated_by, updated_at=now()
               returning tabela, modulo, descricao, filtro, painel, origem,
                         (xmax = 0) as nova""",
            (tab, mod, desc, filtro, _painel_da_tabela(tab), current_user(), current_user()),
            one=True)
    return _json({"ok": True, "tabela": row})


@app.delete("/api/monitcad/catalogo/<tabela>")
def api_monitcad_catalogo_remover(tabela):
    """Só sai do catálogo a tabela incluída à mão e que nenhum projeto usa —
    as do conjunto padrão e as em uso apenas se desmarcam na seleção."""
    if (r := require_interno()):
        return r
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de alterar o catálogo.")
    tab = (tabela or "").strip().upper()
    c = q("select origem from cockpit.monitcad_catalogo where tabela=%s", (tab,), one=True)
    if not c:
        return _err(404, f"{tab} não está no catálogo.")
    if c["origem"] != "manual":
        return _err(409, f"{tab} é do conjunto padrão — desmarque na seleção do projeto.")
    uso = q("select string_agg(customer, ', ') c from cockpit.monitcad_selecao where tabela=%s",
            (tab,), one=True)
    if uso and uso["c"]:
        return _err(409, f"{tab} está selecionada em: {uso['c']}. Desmarque lá antes de remover.")
    execute("delete from cockpit.monitcad_catalogo where tabela=%s", (tab,))
    return _json({"ok": True, "tabela": tab, "removida": True})


@app.get("/api/monitcad/<customer>/selecao")
def api_monitcad_selecao(customer):
    """Tabelas escolhidas para o projeto, já com módulo/descrição/filtro
    efetivos. Leitura liberada a quem vê a aba: a Situação atual usa para mostrar
    a tabela selecionada que ainda não apareceu em nenhuma medição."""
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "cadastros")):
        return d
    rows = q("""select s.tabela, coalesce(s.modulo, c.modulo) as modulo, c.descricao,
                       coalesce(s.filtro, c.filtro) as filtro, c.painel,
                       s.modulo as modulo_projeto, s.filtro as filtro_projeto,
                       s.updated_by, s.updated_at
                  from cockpit.monitcad_selecao s
                  join cockpit.monitcad_catalogo c on c.tabela = s.tabela
                 where s.customer=%s
                 order by 2, 1""", (customer,))
    ult = max((r["updated_at"] for r in rows), default=None)
    por = next((r["updated_by"] for r in rows if r["updated_at"] == ult), None)
    return _json({"ok": True, "customer": customer, "tabelas": rows,
                  "updated_at": ult, "updated_by": por})


@app.put("/api/monitcad/<customer>/selecao")
def api_monitcad_selecao_salvar(customer):
    """Regrava a seleção inteira do projeto numa transação só — meia seleção
    gravada geraria um script com metade das tabelas."""
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de salvar a seleção.")
    b = request.get_json(silent=True) or {}
    itens = b.get("tabelas")
    if not isinstance(itens, list) or not itens:
        return _err(400, "Marque ao menos uma tabela.")
    norm = {}
    for it in itens:
        it = it if isinstance(it, dict) else {"tabela": it}
        tab = (it.get("tabela") or "").strip().upper()
        if RE_TABELA.match(tab):
            norm[tab] = (_txt(it.get("modulo"), 40), _txt(it.get("filtro"), 400))
    cat = {r["tabela"] for r in q("select tabela from cockpit.monitcad_catalogo "
                                  "where ativo and tabela = any(%s)", (list(norm),))}
    fora = sorted(set(norm) - cat)
    if fora:
        return _err(400, "Fora do catálogo: " + ", ".join(fora) + ". Cadastre antes de marcar.")
    quem = current_user()
    c = db()
    c.autocommit = False
    try:
        with c, c.cursor() as cur:
            cur.execute("delete from cockpit.monitcad_selecao where customer=%s", (customer,))
            execute_values(cur, """insert into cockpit.monitcad_selecao
                                     (customer, tabela, modulo, filtro, updated_by) values %s""",
                           [(customer, t, m, f, quem) for t, (m, f) in sorted(norm.items())])
    finally:
        c.close()
    return _json({"ok": True, "customer": customer, "tabelas": len(norm)})


def _gravar_cadastros(customer, amb, body, origem="upload"):
    """Núcleo da carga de cadastros — o MESMO caminho para o arquivo subido à
    mão e para a coleta automática pela REST do cliente. De propósito: as regras
    que decidem o que entra (TABELAS_IGNORADAS) e em que painel entra
    (_painel_da_tabela) não podem ganhar uma segunda cópia, que é exatamente
    como uma tabela de movimento volta a aparecer em Cadastros.
    `medicoes` já vem validada pelo chamador."""
    medicoes = body.get("medicoes") or []
    execute("""insert into cockpit.monitcad_projetos
                 (customer, slug, projeto, cliente_nome, gp_totvs_nome, gp_cliente_nome, updated_at)
               values (%s,%s,%s,%s,%s,%s, now())
               on conflict (customer) do update set
                 projeto=coalesce(excluded.projeto, cockpit.monitcad_projetos.projeto),
                 cliente_nome=coalesce(excluded.cliente_nome, cockpit.monitcad_projetos.cliente_nome),
                 gp_totvs_nome=coalesce(excluded.gp_totvs_nome, cockpit.monitcad_projetos.gp_totvs_nome),
                 gp_cliente_nome=coalesce(excluded.gp_cliente_nome, cockpit.monitcad_projetos.gp_cliente_nome),
                 updated_at=now()""",
            (customer, _slug(body.get("projeto") or "") or None, body.get("projeto"),
             body.get("cliente"), body.get("gp_totvs"), body.get("gp_cliente")))

    n_med = n_tab = 0
    ultima = None
    for m in medicoes:
        dt = _data_iso(m.get("data_iso") or m.get("data_medicao"))
        if not dt:
            continue
        # regrava a medição inteira DAQUELE ambiente — produção e teste convivem
        # na mesma data sem uma apagar a outra
        antigos = q("""select id from cockpit.monitcad_medicoes
                        where customer=%s and data_medicao=%s and ambiente=%s""",
                    (customer, dt, amb))
        for a in antigos:
            execute("delete from cockpit.monitcad_tabelas where medicao_id=%s", (a["id"],))
            execute("delete from cockpit.monitcad_medicoes where id=%s", (a["id"],))
        row = q("""insert into cockpit.monitcad_medicoes
                     (customer, ambiente, data_medicao, semana, hora_medicao, origem, payload)
                   values (%s,%s,%s,%s,%s,%s,%s) returning id""",
                (customer, amb, dt, m.get("semana"), m.get("hora_medicao"), origem,
                 json.dumps({k: v for k, v in m.items() if k != "tabelas"})), one=True)
        mid = row["id"]
        n_med += 1
        ultima = max(ultima or dt, dt)
        linhas = []
        for t in (m.get("tabelas") or []):
            if (t.get("tabela") or "").strip().upper() in TABELAS_IGNORADAS:
                continue
            est = float(t.get("estimativa") or 0)
            real = float(t.get("realizado") or 0)
            pct = t.get("percentual")
            if pct is None:
                pct = round(100.0 * real / est, 1) if est > 0 else 0
            linhas.append((mid, customer, amb, dt, t.get("tabela"), t.get("descricao"),
                           t.get("modulo"), t.get("filtro"), real, est, pct,
                           _data_iso(t.get("data_prev")), t.get("etapa"),
                           t.get("responsavel"), t.get("status"),
                           _painel_da_tabela(t.get("tabela"))))
        if linhas:
            with db() as c, c.cursor() as cur:
                execute_values(cur, """
                    insert into cockpit.monitcad_tabelas
                      (medicao_id, customer, ambiente, data_medicao, tabela, descricao,
                       modulo, filtro, realizado, estimativa, percentual, data_prev,
                       etapa, responsavel, status, painel)
                    values %s""", linhas, page_size=200)
            n_tab += len(linhas)

    if ultima and amb == "producao":     # o marco do projeto é a base de produção
        execute("update cockpit.monitcad_projetos set ultima_medicao=%s, updated_at=now() "
                "where customer=%s", (ultima, customer))
    return {"medicoes": n_med, "tabelas": n_tab, "ultima_medicao": ultima}


@app.post("/api/monitcad/<customer>/upload")
def api_monitcad_upload(customer):
    """Carga manual enquanto o job do Protheus não roda. Aceita DOIS formatos:
    o historico-semanal.json e o CSV de status de cadastros (MODULO, TABELA,
    DESCRICAO, DT_LEITURA, SEMANA, QTDE). Idempotente: regrava a medição inteira
    quando a data já existe."""
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de subir medições.")

    if (f := request.files.get("arquivo")):
        bruto, nome = f.read(), (f.filename or "")
    else:
        bruto, nome = request.get_data(), ""
    if not bruto:
        return _err(400, "Arquivo vazio.")
    # O Protheus exporta em cp1252 — tenta os encodings na ordem mais provável
    texto = None
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            texto = bruto.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    texto = texto if texto is not None else bruto.decode("utf-8", errors="replace")

    ehcsv = nome.lower().endswith(".csv") or "csv" in (request.content_type or "") \
        or not texto.lstrip().startswith(("{", "["))
    if ehcsv:
        try:
            body = _csv_para_body(texto)
        except Exception as e:
            return _err(400, f"CSV inválido: {e}")
    else:
        try:
            body = json.loads(texto)
        except Exception as e:
            return _err(400, f"JSON inválido: {e}")

    if not isinstance(body, dict):
        return _err(400, "Envie o historico-semanal.json ou o CSV de cadastros.")
    medicoes = body.get("medicoes") or []
    if not isinstance(medicoes, list) or not medicoes:
        return _err(400, "Arquivo sem medições.")

    # FK: o customer precisa existir em cockpit.clientes
    if not q("select 1 from cockpit.clientes where customer=%s", (customer,), one=True):
        return _err(409, f"Cliente {customer} não cadastrado em cockpit.clientes.")
    amb = _ambiente()
    r = _gravar_cadastros(customer, amb, body)
    return _json({"ok": True, "customer": customer, "ambiente": amb,
                  "formato": "csv" if ehcsv else "json", **r})



# ── EMPRESAS E COMPARTILHAMENTO (MONITEMP) ──────────────────────────────────
# Cadastros conta "quanto foi carregado"; esta aba responde "ONDE foi
# carregado": em qual empresa (SRA010, SRA030…), com que conteúdo no campo
# filial e se isso bate com o compartilhamento da SX2 daquela empresa. Carga de
# legado costuma errar exatamente aqui — tudo na empresa 01, filial em branco
# numa tabela exclusiva, código de filial de outra empresa.
#
# Dois passos, de propósito:
#   P0  leitura MANUAL da SM0 (SYS_COMPANY) → cockpit.monitemp_sm0
#   P1  medição empresa × tabela × filial   → cockpit.monitemp_medicoes/_itens
# O script do P1 é MONTADO a partir do P0 (empresas e filiais viram literais):
# sem conferir a SM0 com o cliente antes, o script mede a estrutura errada.
# Gerador dos dois: web/assets/js/monitemp-sql.js (fonte única, browser + node).
# Spec: docs/specs/2026-09-18-aba-empresas-compartilhamento.md

EMP_SM0_COLS = {
    "EMPRESA": "empresa", "FILIAL": "filial", "NOMEEMPRESA": "nome_empresa",
    "NOMEFILIAL": "nome_filial", "CNPJ": "cnpj", "LEIAUTE": "leiaute",
    "SIZEFIL": "sizefil", "SX2": "sx2", "QTDTABELAS": "qtd_tabelas",
    "TABELASEXISTENTES": "tabelas", "DTLEITURA": "_dt", "SEMANA": "_semana",
}
EMP_COLS = {
    "EMPRESA": "empresa", "NOMEEMPRESA": "nome_empresa", "LEIAUTE": "leiaute",
    "TIPO": "tipo", "TABELA": "tabela", "DESCRICAO": "descricao",
    "TABELAFISICA": "tabela_fisica", "SITUACAO": "situacao", "SX2": "sx2",
    "FILIAL": "filial", "FILIALTIPO": "filial_tipo", "NOMEFILIAL": "nome_filial",
    "QTDE": "qtde", "QTD": "qtde", "DTLEITURA": "_dt", "SEMANA": "_semana",
}


def _csv_linhas(texto, mapa, obrig):
    """CSV → lista de dicts pelas colunas de `mapa`. Mesmo sniff do importador
    de cadastros (';' do console e da REST, ',' de planilha)."""
    try:
        dial = csv.Sniffer().sniff(texto[:4096], delimiters=",;\t|")
    except csv.Error:
        dial = csv.excel
    linhas = list(csv.reader(io.StringIO(texto), dial))
    if not linhas:
        raise ValueError("CSV vazio.")
    cabec = [mapa.get(_norm_col(c)) for c in linhas[0]]
    falta = [c for c in obrig if mapa[c] not in cabec]
    if falta:
        raise ValueError("CSV sem a(s) coluna(s) " + ", ".join(falta) + ". Cabeçalho recebido: "
                         + ", ".join(c.strip() for c in linhas[0] if c.strip()))
    out = []
    for linha in linhas[1:]:
        if not any((c or "").strip() for c in linha):
            continue
        out.append({col: (val or "").strip() for col, val in zip(cabec, linha) if col})
    return out


def _csv_sm0(texto):
    regs = _csv_linhas(texto, EMP_SM0_COLS, ["EMPRESA", "FILIAL"])
    out = []
    for r in regs:
        if not r.get("empresa") or not r.get("filial"):
            continue
        r["sizefil"] = int(float(r["sizefil"])) if (r.get("sizefil") or "").strip() else None
        r["qtd_tabelas"] = int(float(r["qtd_tabelas"])) if (r.get("qtd_tabelas") or "").strip() else None
        r["sx2"] = (r.get("sx2") or "S").upper() != "N"
        out.append(r)
    if not out:
        raise ValueError("CSV da SM0 sem nenhuma empresa/filial.")
    return out


def _niveis_leiaute(leiaute, tam):
    """Tamanho de cada nível no código da filial. 'EEUUFF' → (2, 2, 2).
    Sem leiaute de gestão corporativa, tudo é filial."""
    lei = (leiaute or "").strip().upper()
    if not lei:
        return 0, 0, int(tam or 0)
    return lei.count("E"), lei.count("U"), lei.count("F")


def _consistencia(it, tam_fil):
    """Confronta o conteúdo do campo filial com o compartilhamento da SX2.

    SX2 vem como 'EMP|UNID|FIL' (X2_MODOEMP|X2_MODOUN|X2_MODO). O tamanho
    esperado do conteúdo é o do último nível EXCLUSIVO: tabela exclusiva por
    filial guarda o código inteiro; compartilhada na filial mas exclusiva na
    empresa guarda só a parte da empresa; tudo compartilhado guarda branco."""
    sit = (it.get("situacao") or "").upper()
    if sit == "NAO EXISTE":
        return "TABELA NAO EXISTE"
    if sit == "VAZIA":
        return "VAZIA"
    if sit == "SEM CAMPO FILIAL":
        return "SEM CAMPO FILIAL"
    sx2 = (it.get("sx2") or "").upper()
    partes = sx2.split("|")
    if len(partes) != 3:
        return sx2 or "SEM SX2"          # SEM SX2 / SEM REGISTRO NA SX2
    m_emp, m_un, m_fil = [p.strip() for p in partes]
    ne, nu, nf = _niveis_leiaute(it.get("leiaute"), tam_fil)
    total = ne + nu + nf
    if m_fil == "E":
        esperado = total
    elif m_un == "E" and nu:
        esperado = ne + nu
    elif m_emp == "E" and ne:
        esperado = ne
    else:
        esperado = 0
    tipo = (it.get("filial_tipo") or "").upper()
    valor = "" if tipo == "BRANCO" else (it.get("filial") or "").strip()
    if esperado == 0:
        return "OK" if not valor else "PREENCHIDA EM TABELA COMPARTILHADA"
    if not valor:
        return "BRANCO EM TABELA EXCLUSIVA"
    if total and len(valor) != esperado:
        return f"TAMANHO {len(valor)} - ESPERADO {esperado}"
    if tipo in ("FILIAL DE OUTRA EMPRESA", "NAO CADASTRADA NA SM0"):
        return tipo
    return "OK"


def _csv_empresas(texto):
    regs = _csv_linhas(texto, EMP_COLS, ["EMPRESA", "TABELA", "SITUACAO"])
    if not regs:
        raise ValueError("CSV sem linhas.")
    dt = hora = None
    semana = None
    itens = []
    for r in regs:
        d, h = _dt_hora(r.pop("_dt", ""))
        dt, hora = dt or d, hora or h
        s = r.pop("_semana", "")
        semana = semana or (int(re.sub(r"^.*W", "", s) or 0) or None if s else None)
        r["qtde"] = float(str(r.get("qtde") or "0").replace(",", ".") or 0)
        for k in ("filial", "filial_tipo", "nome_filial"):
            r[k] = r.get(k) or None
        itens.append(r)
    if not dt:
        raise ValueError("CSV sem data válida em DT_LEITURA.")
    return {"data_iso": dt, "hora_medicao": hora, "semana": semana, "itens": itens}


def _gravar_sm0(customer, amb, linhas):
    """A leitura da SM0 SUBSTITUI a anterior daquela base: filial que saiu da
    SM0 não pode continuar aparecendo como válida no painel."""
    lido = None
    for r in linhas:
        lido = lido or " ".join(x for x in _dt_hora(r.get("_dt", "")) if x) or None
    execute("delete from cockpit.monitemp_sm0 where customer=%s and ambiente=%s", (customer, amb))
    vals = [(customer, amb, r["empresa"], r["filial"], r.get("nome_empresa"), r.get("nome_filial"),
             r.get("cnpj"), r.get("leiaute"), r.get("sizefil"), r.get("sx2"),
             r.get("qtd_tabelas"), r.get("tabelas"), lido, current_user() or "coleta")
            for r in linhas]
    with db() as c, c.cursor() as cur:
        execute_values(cur, """
            insert into cockpit.monitemp_sm0
              (customer, ambiente, empresa, filial, nome_empresa, nome_filial, cnpj, leiaute,
               sizefil, sx2, qtd_tabelas, tabelas, lido_em, updated_by)
            values %s""", vals, page_size=200)
    return {"empresas": len({r["empresa"] for r in linhas}), "filiais": len(linhas)}


def _gravar_empresas(customer, amb, body, origem="upload"):
    dt = _data_iso(body.get("data_iso"))
    tam = {r["empresa"]: r["sizefil"] for r in q(
        "select empresa, max(sizefil) sizefil from cockpit.monitemp_sm0 "
        "where customer=%s and ambiente=%s group by empresa", (customer, amb))}
    for a in q("""select id from cockpit.monitemp_medicoes
                   where customer=%s and ambiente=%s and data_medicao=%s""", (customer, amb, dt)):
        execute("delete from cockpit.monitemp_medicoes where id=%s", (a["id"],))   # cascade
    mid = q("""insert into cockpit.monitemp_medicoes
                 (customer, ambiente, data_medicao, hora_medicao, semana, origem)
               values (%s,%s,%s,%s,%s,%s) returning id""",
            (customer, amb, dt, body.get("hora_medicao"), body.get("semana"), origem),
            one=True)["id"]
    vals = []
    for it in body["itens"]:
        vals.append((mid, customer, amb, it.get("empresa"), it.get("nome_empresa"),
                     it.get("leiaute"), it.get("tipo"), (it.get("tabela") or "").upper(),
                     it.get("descricao"), it.get("tabela_fisica"), it.get("situacao"),
                     it.get("sx2"), it.get("filial"), it.get("filial_tipo"),
                     it.get("nome_filial"), it.get("qtde") or 0,
                     _consistencia(it, tam.get(it.get("empresa")))))
    # O P1 so mede o que o P0 achou: tabela inexistente nao entra no SQL, senao o
    # script passa de 300 KB e a base devolve HTTP 500. As linhas "NAO EXISTE"
    # sao recompostas aqui, cruzando o escopo da aba Estrutura com as empresas da
    # SM0 - elas sao justamente uma das respostas que a aba tem de dar, entao nao
    # podem sumir da matriz so porque nao ha o que medir.
    escopo = q("""select tabela, descricao, tipo from cockpit.estrut_tabelas
                    where customer=%s and ativo order by tabela""", (customer,))
    if escopo:
        emps = q("""select distinct on (empresa) empresa, nome_empresa, leiaute
                      from cockpit.monitemp_sm0 where customer=%s and ambiente=%s
                     order by empresa""", (customer, amb))
        vistos = {(v[3], v[7]) for v in vals}
        for inf in emps:
            e = inf["empresa"]
            for tb in escopo:
                alias = (tb["tabela"] or "").upper()
                if not alias or (e, alias) in vistos:
                    continue
                vals.append((mid, customer, amb, e, inf.get("nome_empresa"), inf.get("leiaute"),
                             (tb.get("tipo") or "cadastro").upper(), alias, tb.get("descricao"),
                             f"{alias}{e}0", "NAO EXISTE", None, None, None, None, 0,
                             _consistencia({"situacao": "NAO EXISTE"}, tam.get(e))))
    with db() as c, c.cursor() as cur:
        execute_values(cur, """
            insert into cockpit.monitemp_itens
              (medicao_id, customer, ambiente, empresa, nome_empresa, leiaute, tipo, tabela,
               descricao, tabela_fisica, situacao, sx2, filial, filial_tipo, nome_filial,
               qtde, consistencia)
            values %s""", vals, page_size=500)
    return {"medicoes": 1, "itens": len(vals), "ultima_medicao": dt}


def _texto_upload():
    if (f := request.files.get("arquivo")):
        bruto = f.read()
    else:
        bruto = request.get_data()
    if not bruto:
        return None
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return bruto.decode(enc)
        except UnicodeDecodeError:
            continue
    return bruto.decode("utf-8", errors="replace")


@app.get("/api/monitemp/<customer>")
def api_monitemp(customer):
    """SM0 lida + última medição (itens) + lista de medições da base pedida."""
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "empresas")):
        return d
    amb = _ambiente()
    sm0 = q("""select empresa, filial, nome_empresa, nome_filial, cnpj, leiaute, sizefil,
                      sx2, qtd_tabelas, tabelas, lido_em, updated_by, updated_at
                 from cockpit.monitemp_sm0 where customer=%s and ambiente=%s
                order by empresa, filial""", (customer, amb))
    meds = q("""select id, data_medicao, hora_medicao, semana, origem
                  from cockpit.monitemp_medicoes where customer=%s and ambiente=%s
                 order by data_medicao""", (customer, amb))
    data = request.args.get("data")
    alvo = next((m for m in meds if str(m["data_medicao"]) == data), meds[-1] if meds else None)
    itens = []
    if alvo:
        itens = q("""select empresa, nome_empresa, leiaute, tipo, tabela, descricao, tabela_fisica,
                            situacao, sx2, filial, filial_tipo, nome_filial, qtde, consistencia
                       from cockpit.monitemp_itens where medicao_id=%s
                      order by empresa, tipo, tabela, filial nulls first""", (alvo["id"],))
    # O ESCOPO medido vem da aba Estrutura: o que a consultoria definiu para este
    # cliente e o que os scripts P0/P1 vao procurar. Vazio (cliente que ainda nao
    # definiu nada) cai na lista padrao do gerador - senao o painel nao mediria
    # nada e pareceria quebrado.
    escopo = q("""select modulo, tabela, descricao, tipo
                    from cockpit.estrut_tabelas where customer=%s and ativo
                   order by modulo, tabela""", (customer,))
    # A coluna "Tabelas do escopo" da SM0 e CONGELADA no P0: ela diz o que aquela
    # leitura procurou e achou. Se o escopo mudou depois, o numerador vira uma
    # mentira silenciosa ("25 de 131" quando so procurou 34), entao a tela precisa
    # saber que a leitura ficou para tras.
    lim = q("""select max(greatest(coalesce(definido_em, created_at), created_at)) em
                 from cockpit.estrut_tabelas where customer=%s and ativo""",
            (customer,), one=True)
    sm0_em = max([r["updated_at"] for r in sm0 if r.get("updated_at")], default=None)
    escopo_mudou = bool(lim and lim.get("em") and sm0_em and lim["em"] > sm0_em)
    # O BANCO vem do cadastro ⚙ Ambiente, não de um select na tela: o dialeto do
    # script não é preferência, é fato da base — e quem já informou a REST já
    # informou o banco. Perguntar de novo é mais um campo para errar.
    cfg = q("select banco from cockpit.protheus_ambientes where customer=%s and ambiente=%s",
            (customer, amb), one=True)
    return _json({"ok": True, "customer": customer, "ambiente": amb, "sm0": sm0,
                  "medicoes": meds, "medicao": alvo, "itens": itens,
                  "escopo": escopo, "escopo_mudou": escopo_mudou,
                  "banco": (cfg or {}).get("banco")})


@app.post("/api/monitemp/<customer>/sm0")
def api_monitemp_sm0(customer):
    """Sobe o CSV do P0 (leitura da SM0) daquela base."""
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de subir a SM0.")
    texto = _texto_upload()
    if not texto:
        return _err(400, "Arquivo vazio.")
    try:
        linhas = _csv_sm0(texto)
    except Exception as e:
        return _err(400, f"CSV da SM0 inválido: {e}")
    if not q("select 1 from cockpit.clientes where customer=%s", (customer,), one=True):
        return _err(409, f"Cliente {customer} não cadastrado em cockpit.clientes.")
    amb = _ambiente()
    return _json({"ok": True, "customer": customer, "ambiente": amb,
                  **_gravar_sm0(customer, amb, linhas)})


@app.post("/api/monitemp/<customer>/upload")
def api_monitemp_upload(customer):
    """Sobe o CSV da medição de Empresas (script P1). Regrava a data."""
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de subir medições.")
    texto = _texto_upload()
    if not texto:
        return _err(400, "Arquivo vazio.")
    try:
        body = _csv_empresas(texto)
    except Exception as e:
        return _err(400, f"CSV inválido: {e}")
    if not q("select 1 from cockpit.clientes where customer=%s", (customer,), one=True):
        return _err(409, f"Cliente {customer} não cadastrado em cockpit.clientes.")
    amb = _ambiente()
    return _json({"ok": True, "customer": customer, "ambiente": amb,
                  **_gravar_empresas(customer, amb, body)})


@app.delete("/api/monitemp/<customer>/medicao")
def api_monitemp_medicao_remover(customer):
    """Apaga a medição de uma data — só admin, como em Cadastros."""
    if (r := require_admin()):
        return r
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de apagar medições.")
    if (d := deny_customer(customer)):
        return d
    data = _data_iso(request.args.get("data"))
    if not data:
        return _err(400, "Informe a data da medição (AAAA-MM-DD).")
    ids = q("""select id from cockpit.monitemp_medicoes
                where customer=%s and ambiente=%s and data_medicao=%s""",
            (customer, _ambiente(), data))
    for a in ids:
        execute("delete from cockpit.monitemp_medicoes where id=%s", (a["id"],))
    return _json({"ok": True, "removidas": len(ids)})


# ── MOVIMENTOS — cobertura de cenários, não volume por tabela ───────────────
# O total por tabela responde "tem movimento?". A pergunta que decide go-live é
# outra: "qual cenário ainda não rodou?" — venda para contribuinte de outro
# estado, NCM com ST, baixa com adiantamento, transferência entre contas. Numa
# contagem por tabela isso tudo vira uma linha só.
# Por isso a medição de movimentos carrega uma quebra dimensional
# (cockpit.monitmov_dimensoes, alimentada pelo SQL D5) e é cruzada com a lista
# de cenários combinados com o cliente (cockpit.monitmov_cenarios).
# Spec: docs/specs/2026-08-25-movimentos-cobertura-cenarios.md

# Colunas DIM1..DIM4 genéricas de propósito: incluir uma análise nova
# (SD1 de entrada, SD3 de estoque) não muda layout de arquivo nem banco nem tela.
MOV_CSV_COLS = {
    "ANALISE": "analise", "ANALISE1": "analise", "TIPOANALISE": "analise",
    "DESCRICAO": "descricao", "DESCR": "descricao", "OBSERVACAO": "descricao",
    "DIM1NOME": "dim1_nome", "DIM2NOME": "dim2_nome",
    "DIM3NOME": "dim3_nome", "DIM4NOME": "dim4_nome",
    "DIM1": "dim1", "DIM2": "dim2", "DIM3": "dim3", "DIM4": "dim4",
    "PERIODO": "periodo",
    "QTDE": "qtde", "QTD": "qtde", "QUANTIDADE": "qtde", "REGISTROS": "qtde",
    "CONTAGEM": "qtde", "LINHAS": "qtde", "REALIZADO": "qtde",
    "QTDDOC": "qtd_doc", "QTDDOCS": "qtd_doc", "DOCUMENTOS": "qtd_doc",
    "QTDDOCUMENTOS": "qtd_doc", "DOCS": "qtd_doc",
    "DTLEITURA": "_dt", "DATA": "_dt", "DATAMEDICAO": "_dt", "SEMANA": "_semana",
}

# Uma linha em monitmov_itens por análise, derivada da quebra — assim os KPIs e
# o gráfico por módulo que já existiam continuam de pé sem um segundo arquivo.
MOV_ANALISES = {
    "SD2_FISCAL":   ("SD2", "Fiscal",     "Itens de NF de saída (UF × contribuinte × NCM × CFOP)"),
    "SE5_BANCARIO": ("SE5", "Financeiro", "Movimento bancário (operação × sentido × tipo)"),
}


def _periodo_datas(txt):
    """'20260101-20991231' → (date, date). Aceita AAAAMMDD, AAAA-MM-DD e
    DD/MM/AAAA dos dois lados; qualquer coisa fora disso vira (None, None) e o
    período fica só como texto — não é motivo para recusar o arquivo."""
    partes = re.split(r"\s*(?:-{1,2}|até|ate|to|a)\s*", (txt or "").strip(),
                      maxsplit=1, flags=re.I)
    if len(partes) != 2:
        m = re.fullmatch(r"(\d{8})\D+(\d{8})", (txt or "").strip())
        partes = [m.group(1), m.group(2)] if m else []
    saida = []
    for p in partes[:2]:
        p = (p or "").strip()
        if re.fullmatch(r"\d{8}", p):
            saida.append(f"{p[0:4]}-{p[4:6]}-{p[6:8]}")
        else:
            saida.append(_dt_hora(p)[0])   # aceita DD/MM/AAAA além de ISO
    return (saida + [None, None])[:2]


def _num_br(v):
    """Número do export do Protheus: '1.240' é mil duzentos e quarenta, mas
    '1240.5' é um decimal. Só trata ponto como separador de milhar quando o
    formato é inequívoco — trocar sempre quebraria a segunda forma."""
    s = str(v if v is not None else "").strip()
    if not s:
        return 0.0
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return 0.0


def _csv_movimentos(texto):
    """CSV do D5 → mesmo formato do JSON de importação. Uma medição por data
    encontrada em DT_LEITURA."""
    try:
        dial = csv.Sniffer().sniff(texto[:4096], delimiters=",;\t|")
    except csv.Error:
        dial = csv.excel
    linhas = list(csv.reader(io.StringIO(texto), dial))
    if not linhas:
        raise ValueError("CSV vazio.")
    cabec = [MOV_CSV_COLS.get(_norm_col(c)) for c in linhas[0]]
    if "analise" not in cabec:
        raise ValueError("CSV sem a coluna ANALISE. Esperado o layout do D5: "
                         "ANALISE, DESCRICAO, DIM1_NOME, DIM1 … QTDE, QTD_DOC.")
    # Mesma lição do import de cadastros: coluna de quantidade não reconhecida
    # entraria como medição inteira zerada e pareceria base vazia.
    if "qtde" not in cabec:
        raise ValueError("CSV sem coluna de quantidade — aceito: QTDE, QTD, "
                         "QUANTIDADE, REGISTROS, LINHAS. Cabeçalho recebido: "
                         + ", ".join(c.strip() for c in linhas[0] if c.strip()))

    por_data = {}
    for linha in linhas[1:]:
        if not any((c or "").strip() for c in linha):
            continue
        reg = {}
        for col, val in zip(cabec, linha):
            if col:
                reg[col] = (val or "").strip()
        if not reg.get("analise"):
            continue
        dt, hora = _dt_hora(reg.pop("_dt", ""))
        if not dt:
            raise ValueError("CSV sem data válida em DT_LEITURA (ex.: 25/08/2026 11:43).")
        semana = reg.pop("_semana", "")
        med = por_data.setdefault(dt, {
            "data_iso": dt, "hora_medicao": hora,
            "semana": int(re.sub(r"^.*W", "", semana) or 0) or None,
            "periodo": reg.get("periodo") or "",
            "dimensoes": [],
        })
        reg["qtde"] = _num_br(reg.get("qtde"))
        reg["qtd_doc"] = _num_br(reg.get("qtd_doc")) if reg.get("qtd_doc") else None
        med["dimensoes"].append(reg)
    return {"medicoes": list(por_data.values())}


def _norm_dim(v):
    return (v or "").strip().upper()


def _casa_cenario(cen, obs):
    """Coringa '*' (ou vazio) casa com qualquer valor. Comparação é por texto
    normalizado: o que vem do banco do cliente tem padding e caixa variável."""
    if _norm_dim(cen["analise"]) != _norm_dim(obs["analise"]):
        return False
    for k in ("dim1", "dim2", "dim3", "dim4"):
        alvo = _norm_dim(cen.get(k)) or "*"
        if alvo == "*":
            continue
        if _norm_dim(obs.get(k)) != alvo:
            return False
    return True


def _payload_dict(v):
    if isinstance(v, dict):
        return v
    try:
        d = json.loads(v) if v else {}
        return d if isinstance(d, dict) else {}
    except (TypeError, ValueError):
        return {}


def _medidas_da_medicao(payload, dimensoes):
    """Análises que a medição PERGUNTOU à base. A coleta por perfil grava isso no
    payload (analises_medidas); medição antiga ou subida à mão não tem, e aí vale
    o que veio no arquivo — análise ausente do arquivo não foi medida."""
    pl = _payload_dict(payload)
    if isinstance(pl.get("analises_medidas"), list):
        return {_norm_dim(a) for a in pl["analises_medidas"]}
    return {_norm_dim(d.get("analise")) for d in dimensoes}


def _cobertura(dimensoes, cenarios, medidas=None):
    """Cruza esperado × observado. Devolve a lista de cenários com status e a
    lista do que foi observado sem cenário que case.

    `medidas` = análises que a medição perguntou à base. Cenário de análise que
    ficou de fora é NAO_MEDIDO, não FALTANTE: "não aconteceu" e "ninguém
    perguntou" pedem ações diferentes (operar × ligar o bloco no perfil).
    Sem `medidas` o comportamento é o de antes.

    NÃO PREVISTO não é erro: numa base de produção é o normal enquanto a lista
    de cenários não está fechada. Vira sinal depois que o cliente combinou tudo.
    """
    cobertura, casados = [], set()
    for c in cenarios:
        achou = [o for o in dimensoes if _casa_cenario(c, o)]
        qtde = sum(float(o.get("qtde") or 0) for o in achou)
        for o in achou:
            casados.add(id(o))
        cobertura.append({
            **c,
            "qtde": qtde,
            "qtd_doc": sum(float(o.get("qtd_doc") or 0) for o in achou),
            "ocorrencias": len(achou),
            "status": ("COBERTO" if qtde > 0
                       else "NAO_MEDIDO" if (medidas is not None
                                             and _norm_dim(c["analise"]) not in medidas)
                       else ("FALTANTE" if c.get("esperado", True) else "OPCIONAL")),
        })
    # Só faz sentido apontar "não previsto" para a análise que já tem cenário
    # combinado — senão a primeira medição do cliente vira uma lista de acusações.
    com_cenario = {_norm_dim(c["analise"]) for c in cenarios}
    nao_previstos = [o for o in dimensoes
                     if id(o) not in casados
                     and _norm_dim(o.get("analise")) in com_cenario
                     and float(o.get("qtde") or 0) > 0]
    ordem = {"FALTANTE": 0, "NAO_MEDIDO": 1, "COBERTO": 2, "OPCIONAL": 3}
    cobertura.sort(key=lambda c: (ordem.get(c["status"], 9), c["analise"],
                                  c.get("descricao") or ""))
    nao_previstos.sort(key=lambda o: -float(o.get("qtde") or 0))
    return cobertura, nao_previstos


SQL_MOV_EVO_DIM = """
  select medicao_id, analise, descricao,
         dim1_nome, dim1, dim2_nome, dim2, dim3_nome, dim3, dim4_nome, dim4,
         qtde, qtd_doc
    from cockpit.monitmov_dimensoes
   where medicao_id = any(%s)
"""


def _chave_dim(d):
    """Identidade de uma combinação observada, estável entre medições."""
    return "|".join(_norm_dim(d.get(k)) for k in ("analise", "dim1", "dim2", "dim3", "dim4"))


def _periodo_req():
    """Filtro opcional de período das telas de movimentos: ?de=AAAA-MM-DD&ate=AAAA-MM-DD
    (aceita também AAAAMMDD). Devolve o trecho SQL e os parâmetros sobre
    data_medicao — vazio quando nenhum dos dois veio, para não mudar quem já chama."""
    de = _data_iso(request.args.get("de"))
    ate = _data_iso(request.args.get("ate"))
    sql, par = "", []
    if de:
        sql += " and data_medicao >= %s"
        par.append(de)
    if ate:
        sql += " and data_medicao <= %s"
        par.append(ate)
    return sql, tuple(par), de, ate


@app.get("/api/monitmov/<customer>/evolucao")
def api_monitmov_evolucao(customer):
    """Evolução dos MOVIMENTOS: uma linha por medição com movimentos, combinações
    e cobertura, mais a matriz cenário × medição.

    A cobertura é recalculada com `_cobertura()` — a MESMA função da "Situação
    atual". Reescrever a regra de casamento aqui (coringa, normalização, o que
    conta como não previsto) faria as duas visões divergirem no dia em que uma
    delas mudasse, e o usuário veria 7/11 numa aba e 8/11 na outra sem explicação.

    Uma consulta só traz as dimensões de TODAS as medições; agrupar em Python
    evita N+1 no Postgres — são poucas medições, mas centenas de combinações
    cada."""
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "cadastros")):
        return d
    amb = _ambiente()
    f_sql, f_par, f_de, f_ate = _periodo_req()
    meds = q(f"""select id, data_medicao, semana, hora_medicao,
                       periodo_ini, periodo_fim, origem, payload
                  from cockpit.monitmov_medicoes
                 where customer=%s and ambiente=%s{f_sql} order by data_medicao, id""",
             (customer, amb) + f_par)
    cenarios = q("""select id, analise, dim1, dim2, dim3, dim4, descricao,
                           esperado, etapa, responsavel
                      from cockpit.monitmov_cenarios where customer=%s
                     order by analise, descricao""", (customer,))
    if not meds:
        return _json({"ok": True, "customer": customer, "ambiente": amb,
                      "vazio": True, "medicoes": [], "cenarios": [], "serie": [],
                      "filtro_de": f_de, "filtro_ate": f_ate})

    dims = q(SQL_MOV_EVO_DIM, ([m["id"] for m in meds],))
    por_med = {}
    for d in dims:
        por_med.setdefault(d["medicao_id"], []).append(d)

    # Análises que TÊM cenário combinado. As que não têm (o SD2_FISCAL do Olim,
    # com 243 movimentos e 60 combinações) sumiam da evolução inteira: cobertura
    # não se aplica a elas, e sem um bloco próprio o lado fiscal ficava invisível.
    com_cenario = {_norm_dim(c["analise"]) for c in cenarios}

    serie, matriz, analises, fora = [], {}, {}, {}
    for m in meds:
        ds = por_med.get(m["id"], [])
        cob, nao_prev = _cobertura(ds, cenarios, _medidas_da_medicao(m.get("payload"), ds))
        cobertos = sum(1 for c in cob if c["status"] == "COBERTO")
        faltantes = sum(1 for c in cob if c["status"] == "FALTANTE")
        nao_medidos = sum(1 for c in cob if c["status"] == "NAO_MEDIDO")
        data = str(m["data_medicao"])

        # ── por análise: vale para TODAS, tenham cenário ou não ──────────────
        for d in ds:
            a = d["analise"]
            linha = analises.setdefault(_norm_dim(a), {
                "analise": a, "tem_cenario": _norm_dim(a) in com_cenario, "serie": {}})
            x = linha["serie"].setdefault(data, {"movimentos": 0.0, "documentos": 0.0,
                                                 "combinacoes": 0})
            x["movimentos"] += float(d["qtde"] or 0)
            x["documentos"] += float(d["qtd_doc"] or 0)
            x["combinacoes"] += 1
        for c in cob:
            linha = analises.get(_norm_dim(c["analise"]))
            if not linha:            # cenário de análise que não veio nesta medição
                continue
            x = linha["serie"].setdefault(data, {"movimentos": 0.0, "documentos": 0.0,
                                                 "combinacoes": 0})
            x["cenarios"] = x.get("cenarios", 0) + 1
            if c["status"] == "COBERTO":
                x["cobertos"] = x.get("cobertos", 0) + 1
            elif c["status"] == "FALTANTE":
                x["faltantes"] = x.get("faltantes", 0) + 1

        # ── fora do combinado: a lista, não só a contagem ────────────────────
        for o in nao_prev:
            k = _chave_dim(o)
            item = fora.setdefault(k, {
                "analise": o["analise"],
                "dims": [(o.get("dim1_nome"), o.get("dim1")), (o.get("dim2_nome"), o.get("dim2")),
                         (o.get("dim3_nome"), o.get("dim3")), (o.get("dim4_nome"), o.get("dim4"))],
                "serie": {}})
            item["serie"][data] = item["serie"].get(data, 0) + float(o.get("qtde") or 0)
        serie.append({
            "data_medicao": m["data_medicao"], "semana": m["semana"],
            "hora_medicao": m["hora_medicao"],
            "periodo_ini": m["periodo_ini"], "periodo_fim": m["periodo_fim"],
            "movimentos": sum(float(d["qtde"] or 0) for d in ds),
            "documentos": sum(float(d["qtd_doc"] or 0) for d in ds),
            "combinacoes": len(ds),
            "analises": len({_norm_dim(d["analise"]) for d in ds}),
            "cobertos": cobertos, "faltantes": faltantes, "nao_medidos": nao_medidos,
            "cenarios": len(cob), "nao_previstos": len(nao_prev),
        })
        # A chave da matriz é o id do cenário: descrição repete entre análises.
        for c in cob:
            linha = matriz.setdefault(c["id"], {
                "id": c["id"], "analise": c["analise"], "descricao": c["descricao"],
                "esperado": c["esperado"], "etapa": c["etapa"],
                "responsavel": c["responsavel"], "serie": {}})
            linha["serie"][data] = {"qtde": c["qtde"], "status": c["status"]}

    # Faltante primeiro: é o que precisa de ação. Depois o que tem menos volume.
    ordem = {"FALTANTE": 0, "NAO_MEDIDO": 1, "COBERTO": 2, "OPCIONAL": 3}
    ultima = str(meds[-1]["data_medicao"])
    linhas = sorted(matriz.values(),
                    key=lambda l: (ordem.get((l["serie"].get(ultima) or {}).get("status"), 9),
                                   l["analise"], l["descricao"] or ""))
    # Fora do combinado ordenado pelo que MAIS pesa na última medição: é a fila
    # de trabalho ("isto virou regra ou é ruído?"), não um relatório de acusação.
    lista_fora = sorted(fora.values(),
                        key=lambda f: -(f["serie"].get(ultima) or 0))
    return _json({"ok": True, "customer": customer, "ambiente": amb, "vazio": False,
                  "medicoes": [str(m["data_medicao"]) for m in meds],
                  "serie": serie, "cenarios": linhas,
                  "analises": sorted(analises.values(), key=lambda a: a["analise"]),
                  "fora_combinado": lista_fora, "filtro_de": f_de, "filtro_ate": f_ate})


@app.get("/api/monitmov/<customer>")
def api_monitmov(customer):
    """Última medição de MOVIMENTOS do cliente no ambiente pedido: totais por
    análise, quebra dimensional e cobertura de cenários."""
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "cadastros", "cobertura")):
        return d
    amb = _ambiente()
    # Período opcional: a "Situação atual" passa a ser a ÚLTIMA medição DENTRO
    # do período, e a série/total de medições também respeitam o recorte.
    f_sql, f_par, f_de, f_ate = _periodo_req()
    f_sql_m = f_sql.replace("data_medicao", "m.data_medicao")
    meds = q(f"""select id, data_medicao, semana, hora_medicao, periodo_ini, periodo_fim,
                       origem, payload, created_at
                  from cockpit.monitmov_medicoes
                 where customer=%s and ambiente=%s{f_sql} order by data_medicao""",
             (customer, amb) + f_par)
    cenarios = q("""select id, analise, dim1, dim2, dim3, dim4, descricao,
                           esperado, etapa, responsavel
                      from cockpit.monitmov_cenarios where customer=%s
                     order by analise, descricao""", (customer,))
    if not meds:
        return _json({"ok": True, "customer": customer, "ambiente": amb, "vazio": True,
                      "itens": [], "modulos": [], "serie": [], "total_medicoes": 0,
                      "dimensoes": [], "analises": [], "cenarios": cenarios,
                      "cobertura": [], "nao_previstos": [], "a_classificar": [],
                      "filtro_de": f_de, "filtro_ate": f_ate})
    ult = meds[-1]
    itens = q("""select tabela, descricao, modulo, filtro, quantidade, valor, periodo
                   from cockpit.monitmov_itens where medicao_id=%s
                  order by modulo nulls last, quantidade desc, tabela""", (ult["id"],))
    modulos = q("""select coalesce(modulo,'(sem módulo)') as modulo, count(*) as tabelas,
                          count(*) filter (where quantidade > 0) as com_movimento,
                          sum(quantidade) as registros
                     from cockpit.monitmov_itens where medicao_id=%s
                    group by 1 order by 4 desc, 1""", (ult["id"],))
    serie = q(f"""select m.data_medicao, m.semana, sum(i.quantidade) as realizado,
                        count(*) filter (where i.quantidade > 0) as tabelas_com_carga
                   from cockpit.monitmov_medicoes m
                   join cockpit.monitmov_itens i on i.medicao_id = m.id
                  where m.customer=%s and m.ambiente=%s{f_sql_m}
                  group by m.data_medicao, m.semana order by m.data_medicao""",
              (customer, amb) + f_par)
    dimensoes = q("""select analise, descricao, dim1_nome, dim1, dim2_nome, dim2,
                            dim3_nome, dim3, dim4_nome, dim4, periodo, qtde, qtd_doc
                       from cockpit.monitmov_dimensoes where medicao_id=%s
                      order by analise, qtde desc, dim1, dim2, dim3, dim4""",
                  (ult["id"],))
    analises = q("""select analise, count(*) as combinacoes,
                           count(*) filter (where qtde > 0) as com_movimento,
                           count(distinct dim1) as valores_dim1,
                           max(dim1_nome) as dim1_nome, max(dim2_nome) as dim2_nome,
                           max(dim3_nome) as dim3_nome, max(dim4_nome) as dim4_nome,
                           sum(qtde) as qtde, sum(qtd_doc) as qtd_doc
                      from cockpit.monitmov_dimensoes where medicao_id=%s
                     group by analise order by analise""", (ult["id"],))
    pl = _payload_dict(ult.get("payload"))
    medidas = _medidas_da_medicao(pl, dimensoes)
    cobertura, nao_previstos = _cobertura(dimensoes, cenarios, medidas)
    # Fila de trabalho do consultor: o que o de-para bancário ainda não sabe ler
    a_classificar = [d for d in dimensoes if _norm_dim(d.get("dim1")) == "(A CLASSIFICAR)"]
    return _json({"ok": True, "customer": customer, "ambiente": amb, "vazio": False,
                  "ultima_medicao": ult["data_medicao"], "total_medicoes": len(meds),
                  "periodo_ini": ult["periodo_ini"], "periodo_fim": ult["periodo_fim"],
                  "itens": itens, "modulos": modulos, "serie": serie,
                  "dimensoes": dimensoes, "analises": analises, "cenarios": cenarios,
                  "cobertura": cobertura, "nao_previstos": nao_previstos,
                  "a_classificar": a_classificar, "filtro_de": f_de, "filtro_ate": f_ate,
                  "hora_medicao": ult.get("hora_medicao"), "origem": ult.get("origem"),
                  "gravada_em": ult.get("created_at"),
                  "analises_medidas": sorted(medidas),
                  "nao_se_aplica": pl.get("nao_se_aplica") or [],
                  "coleta_blocos": pl.get("blocos") or [],
                  "coleta_parcial": bool(pl.get("parcial")),
                  "coleta_forcada": bool(pl.get("forcado"))})


def _gravar_movimentos(customer, amb, body, origem="upload"):
    """Núcleo da carga de movimentos (cobertura de cenários). Mesmo motivo do
    _gravar_cadastros: upload manual e coleta automática entram pela mesma
    porta."""
    n_med = n_dim = 0
    ultima = None
    for m in body["medicoes"]:
        dt = _data_iso(m.get("data_iso") or m.get("data_medicao"))
        if not dt:
            continue
        dims = m.get("dimensoes") or []
        periodo = m.get("periodo") or (dims[0].get("periodo") if dims else "")
        p_ini, p_fim = _periodo_datas(periodo)
        for a in q("""select id from cockpit.monitmov_medicoes
                       where customer=%s and data_medicao=%s and ambiente=%s""",
                   (customer, dt, amb)):
            execute("delete from cockpit.monitmov_dimensoes where medicao_id=%s", (a["id"],))
            execute("delete from cockpit.monitmov_itens where medicao_id=%s", (a["id"],))
            execute("delete from cockpit.monitmov_medicoes where id=%s", (a["id"],))
        row = q("""insert into cockpit.monitmov_medicoes
                     (customer, ambiente, data_medicao, semana, hora_medicao,
                      periodo_ini, periodo_fim, origem, payload)
                   values (%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                (customer, amb, dt, m.get("semana"), m.get("hora_medicao"),
                 p_ini, p_fim, origem,
                 json.dumps({k: v for k, v in m.items() if k != "dimensoes"})), one=True)
        mid = row["id"]
        n_med += 1
        ultima = max(ultima or dt, dt)

        linhas, porAnalise = [], {}
        for x in dims:
            analise = (x.get("analise") or "").strip().upper()
            if not analise:
                continue
            qt = float(x.get("qtde") or 0)
            qd = x.get("qtd_doc")
            linhas.append((mid, customer, amb, dt, analise, x.get("descricao"),
                           x.get("dim1_nome"), x.get("dim1"), x.get("dim2_nome"), x.get("dim2"),
                           x.get("dim3_nome"), x.get("dim3"), x.get("dim4_nome"), x.get("dim4"),
                           x.get("periodo") or periodo, qt,
                           float(qd) if qd not in (None, "") else None))
            ag = porAnalise.setdefault(analise, {"qtde": 0.0, "periodo": x.get("periodo") or periodo})
            ag["qtde"] += qt
        if linhas:
            with db() as c, c.cursor() as cur:
                execute_values(cur, """
                    insert into cockpit.monitmov_dimensoes
                      (medicao_id, customer, ambiente, data_medicao, analise, descricao,
                       dim1_nome, dim1, dim2_nome, dim2, dim3_nome, dim3,
                       dim4_nome, dim4, periodo, qtde, qtd_doc)
                    values %s""", linhas, page_size=200)
            n_dim += len(linhas)
        # itens = um resumo por análise, para os KPIs e o gráfico por módulo
        resumo = []
        for analise, ag in porAnalise.items():
            tab, mod, desc = MOV_ANALISES.get(
                analise, (analise.split("_")[0], "(sem módulo)", analise))
            resumo.append((mid, customer, amb, dt, tab, desc, mod, None,
                           ag["qtde"], None, ag["periodo"]))
        if resumo:
            with db() as c, c.cursor() as cur:
                execute_values(cur, """
                    insert into cockpit.monitmov_itens
                      (medicao_id, customer, ambiente, data_medicao, tabela, descricao,
                       modulo, filtro, quantidade, valor, periodo)
                    values %s""", resumo, page_size=100)
    return {"medicoes": n_med, "dimensoes": n_dim, "ultima_medicao": ultima}


@app.delete("/api/monitmov/<customer>/medicao")
def api_monitmov_medicao_remover(customer):
    """Apaga uma medição de MOVIMENTOS inteira — a daquela data, naquele ambiente
    (dimensões + resumo por análise + cabeçalho).

    Mesma política do DELETE de cadastros: só admin, fora do 'ver como', sem
    desfazer. Caso real (22/10/2026, Digitro): medições de teste que só
    carregavam SD2/SE5 de outra janela poluíam a evolução dos contratos."""
    if (r := require_admin()):
        return r
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de apagar medições.")
    if (d := deny_customer(customer)):
        return d
    amb = _ambiente()
    data = _data_iso(request.args.get("data"))
    if not data:
        return _err(400, "Informe a data da medição (AAAA-MM-DD).")
    ids = q("""select id from cockpit.monitmov_medicoes
                where customer=%s and ambiente=%s and data_medicao=%s""",
            (customer, amb, data))
    if not ids:
        return _err(404, f"Nenhuma medição de movimentos de {data} na base {amb} deste cliente.")
    linhas = 0
    for a in ids:
        r0 = q("select count(*) n from cockpit.monitmov_dimensoes where medicao_id=%s",
               (a["id"],), one=True)
        linhas += int(r0["n"] if r0 else 0)
        execute("delete from cockpit.monitmov_dimensoes where medicao_id=%s", (a["id"],))
        execute("delete from cockpit.monitmov_itens where medicao_id=%s", (a["id"],))
        execute("delete from cockpit.monitmov_medicoes where id=%s", (a["id"],))
    return _json({"ok": True, "customer": customer, "ambiente": amb, "data": data,
                  "medicoes": len(ids), "linhas": linhas})


@app.post("/api/monitmov/<customer>/upload")
def api_monitmov_upload(customer):
    """Importa o export do D5 (CSV) ou o mesmo conteúdo em JSON. Idempotente:
    regrava a medição inteira daquela data, naquele ambiente."""
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de subir movimentos.")

    if (f := request.files.get("arquivo")):
        bruto, nome = f.read(), (f.filename or "")
    else:
        bruto, nome = request.get_data(), ""
    if not bruto:
        return _err(400, "Arquivo vazio.")
    texto = None
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            texto = bruto.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    texto = texto if texto is not None else bruto.decode("utf-8", errors="replace")

    ehcsv = nome.lower().endswith(".csv") or "csv" in (request.content_type or "") \
        or not texto.lstrip().startswith(("{", "["))
    try:
        body = _csv_movimentos(texto) if ehcsv else json.loads(texto)
    except Exception as e:
        return _err(400, f"{'CSV' if ehcsv else 'JSON'} inválido: {e}")
    if not isinstance(body, dict) or not body.get("medicoes"):
        return _err(400, "Arquivo sem medições.")
    if not q("select 1 from cockpit.clientes where customer=%s", (customer,), one=True):
        return _err(409, f"Cliente {customer} não cadastrado em cockpit.clientes.")
    amb = _ambiente()
    r = _gravar_movimentos(customer, amb, body)
    return _json({"ok": True, "customer": customer, "ambiente": amb,
                  "formato": "csv" if ehcsv else "json", **r})


# ── Ambientes Protheus — coleta automática pela REST do cliente ─────────────
# A medição sempre nasceu de um caminho manual: abrir o modal "Script SQL",
# copiar, colar no console TCloud, exportar CSV e arrastar o arquivo aqui. O
# fonte TLPP TSCMONITREST (fontes/tlpp/ do cockpit) publica na base do cliente
# um POST /tscmonit/query que recebe ESSE MESMO script e devolve ESSE MESMO
# CSV — então a coleta automática entra pelo importador de sempre
# (_gravar_cadastros / _gravar_movimentos), sem uma segunda cópia das regras.
#
# Produção e teste são bases DIFERENTES: uma linha por (customer, ambiente),
# cada uma com URL, environment, empresa/filial, sufixo e banco próprios.
# É por isso que o teste de conexão compara environment e banco com o que o
# /ping devolve: coletar da base errada é o erro caro deste processo — o número
# chega bonito, plausível, e vem do lugar errado.

BANCOS = ("oracle", "mssql", "postgres")
# Com ssl_verificar=false o urllib3 imprime um InsecureRequestWarning por
# chamada. A escolha e do consultor, por ambiente, e ja aparece na tela — o
# aviso so polui o log da Vercel.
try:
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except Exception:
    pass
TIMEOUT_TETO = 50          # a função da Vercel morre em 60s (vercel.json)


def _cred_key():
    b = base64.b64decode(os.environ.get("PROTHEUS_CRED_KEY", "") or "")
    if len(b) != 32:
        raise RuntimeError("PROTHEUS_CRED_KEY ausente ou inválida "
                           "(32 bytes em base64: openssl rand -base64 32).")
    return b


def _cifra(txt, aad):
    """base64(iv||tag||ct), AES-256-GCM — o mesmo formato do cockpit
    (src/lib/tasks-sc/crypto.ts). A AAD amarra o segredo ao par
    cliente/ambiente: um blob copiado para outra linha não decifra."""
    if not txt:
        return None
    iv = os.urandom(12)
    sel = AESGCM(_cred_key()).encrypt(iv, txt.encode(), aad.encode())  # ct||tag
    return base64.b64encode(iv + sel[-16:] + sel[:-16]).decode()


def _decifra(blob, aad):
    if not blob:
        return ""
    raw = base64.b64decode(blob)
    iv, tag, ct = raw[:12], raw[12:28], raw[28:]
    return AESGCM(_cred_key()).decrypt(iv, ct + tag, aad.encode()).decode()


def _aad(customer, ambiente):
    return f"{customer}|{ambiente}"


def _amb_path(ambiente):
    a = (ambiente or "").strip().lower()
    return a if a in AMBIENTES else None


def _cfg_ambiente(customer, ambiente):
    return q("select * from cockpit.protheus_ambientes where customer=%s and ambiente=%s",
             (customer, ambiente), one=True)


def _log_coleta(customer, ambiente, tipo, ini, ok, **kw):
    """Log de cada disparo. Sem isso, 'não atualizou' vira caça ao log da
    Vercel — e o cliente não tem como provar quando a leitura foi feita."""
    try:
        execute("""insert into cockpit.protheus_coletas
                     (customer, ambiente, tipo, iniciado_em, duracao_ms, ok, http_status,
                      linhas, medicoes, itens, bytes, data_medicao, erro, disparado_por)
                   values (%s,%s,%s, to_timestamp(%s), %s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (customer, ambiente, tipo, ini, int((time.time() - ini) * 1000), ok,
                 kw.get("http_status"), kw.get("linhas"), kw.get("medicoes"),
                 kw.get("itens"), kw.get("bytes"), kw.get("data_medicao"),
                 (kw.get("erro") or "")[:2000] or None, kw.get("por") or current_user()))
    except Exception:
        pass          # log não pode derrubar a coleta


def _guarda_ambiente(customer, ambiente, escrita=False):
    """Devolve (erro_response, ambiente_normalizado). Guarda das rotas
    /api/protheus/* — credencial e coleta do ambiente do cliente são operação,
    não consulta: o usuário do cliente não passa por aqui."""
    if (r := require_interno()):
        return r, None
    if (d := deny_customer(customer)):
        return d, None
    amb = _amb_path(ambiente)
    if not amb:
        return _err(400, "Ambiente inválido — use 'producao' ou 'teste'."), None
    if escrita and effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de alterar ambientes."), None
    return None, amb


@app.get("/api/protheus/<customer>")
def api_protheus_listar(customer):
    """Parâmetros dos dois ambientes + as últimas coletas. Segredo NUNCA sai
    daqui: só os booleanos tem_senha/tem_token, que é o que a tela precisa."""
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    rows = q("""select customer, ambiente, url_rest, environment, empresa, filial,
                       usuario, banco, sufixo, timeout_s, limite_linhas, ativo,
                       coalesce(ssl_verificar, true) as ssl_verificar,
                       (senha_enc is not null) as tem_senha,
                       (token_enc is not null) as tem_token,
                       ultimo_teste_em, ultimo_teste_ok, ultimo_teste_msg,
                       observacao, updated_by, updated_at
                  from cockpit.protheus_ambientes
                 where customer=%s order by ambiente""", (customer,))
    coletas = q("""select ambiente, tipo, iniciado_em, duracao_ms, ok, linhas,
                          medicoes, data_medicao, erro, disparado_por
                     from cockpit.protheus_coletas
                    where customer=%s order by iniciado_em desc limit 12""", (customer,))
    return _json({"ok": True, "customer": customer, "ambientes": rows,
                  "coletas": coletas, "chave_ok": bool(os.environ.get("PROTHEUS_CRED_KEY"))})


@app.post("/api/protheus/<customer>/<ambiente>")
def api_protheus_salvar(customer, ambiente):
    """Salva a conexão. Senha e token só são regravados quando vêm preenchidos:
    reabrir a tela e salvar outro campo não pode apagar a credencial."""
    erro, amb = _guarda_ambiente(customer, ambiente, escrita=True)
    if erro:
        return erro
    if not q("select 1 from cockpit.clientes where customer=%s", (customer,), one=True):
        return _err(409, f"Cliente {customer} não cadastrado em cockpit.clientes.")

    b = request.get_json(silent=True) or {}
    url = (b.get("url_rest") or "").strip().rstrip("/")
    if not re.match(r"^https?://", url, re.I):
        return _err(400, "URL REST inválida — informe http://host:porta/tscmonit.")
    # As rotas do TSCMONITREST são fixas em /tscmonit. Sem o sufixo, o /ping
    # cai no próprio AppServer (que responde 200 com {"serverStatus":...}) e o
    # teste parece "conectou, mas veio outra coisa" — Digitro, 14/10/2026.
    url = re.sub(r"/(ping|query)$", "", url, flags=re.I)
    if not url.lower().endswith("/tscmonit"):
        url += "/tscmonit"
    banco = (b.get("banco") or "").strip().lower() or None
    if banco and banco not in BANCOS:
        return _err(400, f"Banco inválido — use um de: {', '.join(BANCOS)}.")

    senha_enc = token_enc = None
    try:
        if (s := (b.get("senha") or "").strip()):
            senha_enc = _cifra(s, _aad(customer, amb))
        if (t := (b.get("token") or "").strip()):
            token_enc = _cifra(t, _aad(customer, amb))
    except RuntimeError as e:
        return _err(500, str(e))

    execute("""insert into cockpit.protheus_ambientes
                 (customer, ambiente, url_rest, environment, empresa, filial, usuario,
                  senha_enc, token_enc, banco, sufixo, timeout_s, limite_linhas,
                  ativo, ssl_verificar, observacao, updated_by, updated_at)
               values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, now())
               on conflict (customer, ambiente) do update set
                 url_rest=excluded.url_rest, environment=excluded.environment,
                 empresa=excluded.empresa, filial=excluded.filial,
                 usuario=excluded.usuario,
                 senha_enc=coalesce(excluded.senha_enc, cockpit.protheus_ambientes.senha_enc),
                 token_enc=coalesce(excluded.token_enc, cockpit.protheus_ambientes.token_enc),
                 banco=excluded.banco, sufixo=excluded.sufixo,
                 timeout_s=excluded.timeout_s, limite_linhas=excluded.limite_linhas,
                 ativo=excluded.ativo, ssl_verificar=excluded.ssl_verificar,
                 observacao=excluded.observacao,
                 updated_by=excluded.updated_by, updated_at=now()""",
            (customer, amb, url, (b.get("environment") or "").strip() or None,
             (b.get("empresa") or "01").strip(), (b.get("filial") or "01").strip(),
             (b.get("usuario") or "").strip() or None, senha_enc, token_enc, banco,
             (b.get("sufixo") or "").strip()[:10] or None,
             int(b.get("timeout_s") or 45), int(b.get("limite_linhas") or 50000),
             bool(b.get("ativo", True)), bool(b.get("ssl_verificar", True)),
             (b.get("observacao") or "").strip() or None,
             current_user()))
    return _json({"ok": True, "customer": customer, "ambiente": amb})


@app.delete("/api/protheus/<customer>/<ambiente>")
def api_protheus_remover(customer, ambiente):
    erro, amb = _guarda_ambiente(customer, ambiente, escrita=True)
    if erro:
        return erro
    execute("delete from cockpit.protheus_ambientes where customer=%s and ambiente=%s",
            (customer, amb))
    return _json({"ok": True, "customer": customer, "ambiente": amb, "removido": True})


def _json_da_resposta(r):
    """Le o corpo como JSON SEM exigir o content-type. O AppServer nem sempre
    carimba o cabecalho que o fonte pede, e recusar por causa disso transformava
    uma resposta boa em "HTTP 200 nao reconhecido"."""
    try:
        return r.json()
    except ValueError:
        return {}


def _trecho(r):
    """Primeiros caracteres do corpo — sem isso o erro nao diz NADA sobre o que
    a base respondeu, e o diagnostico vira adivinhacao."""
    txt = " ".join((r.text or "").split())
    return (txt[:160] + "...") if len(txt) > 160 else (txt or "(corpo vazio)")


def _verifica_tls(cfg):
    """Valida o certificado do servidor? Padrao SIM.

    Base TCloud publicada por IP tem certificado emitido para
    *.protheus.cloudtotvs.com.br: o nome nao bate com o IP e o `requests`
    recusa com SSLError antes de qualquer coisa do Protheus (o navegador
    tambem recusaria; ele so ja tem a excecao guardada). O certo e cadastrar
    a URL pelo HOSTNAME; quando o cliente so fornece o IP, esta chave desliga
    a validacao para aquele ambiente — e so para ele."""
    return cfg.get("ssl_verificar") is not False


def _motivo_rede(e):
    """Uma frase que diz o que fazer. 'SSLError' sozinho nao separa
    certificado invalido de porta errada, e foi isso que custou tempo na
    Acosul em 22/09/2026."""
    nome = type(e).__name__
    txt = " ".join(str(e).split())[:200]
    if isinstance(e, requests.exceptions.SSLError):
        dica = ("Certificado recusado. Se a URL usa IP, o certificado do TCloud e "
                "emitido para o hostname (*.protheus.cloudtotvs.com.br) e nunca vai "
                "casar: use o hostname, ou marque 'Nao validar certificado' aqui. "
                "Se o servico for HTTP puro, troque https:// por http://.")
    elif isinstance(e, requests.exceptions.ConnectTimeout):
        dica = "Conectou em nada dentro do tempo: confira porta, firewall e VPN."
    else:
        dica = "Confira URL, porta, VPN e o [HTTPURI] do appserver.ini."
    return f"Sem resposta: {nome}. {dica} Detalhe: {txt}"


def _sessao_protheus(cfg, customer, amb, tenant=True):
    """Monta (headers, auth, timeout) a partir do cadastro.

    `tenantId` e obrigatorio quando a URI REST do cliente esta com
    `PrepareIn=All` (caso do Olim): sem ele o AppServer nao sabe em que
    empresa/filial preparar o ambiente. Mandamos TAMBEM empresa/filial como
    query params porque instalacoes mais antigas so entendem daquele jeito —
    quem nao usa um dos dois simplesmente ignora.
    Basic auth vai sempre que houver usuario cadastrado: com `SECURITY=1` no
    [HTTPREST] a chamada sem credencial leva 401 mesmo com o token correto.

    `tenant=False` derruba o tenantId de proposito: e assim que descobrimos a
    empresa/filial REAIS da base. Sem o header o AppServer prepara o ambiente
    pelo PrepareIn e o /ping devolve o cEmpAnt/cFilAnt que valem ali. A
    mascara da filial muda de cliente para cliente (01, 0101, 010101) e
    digitar essa mascara a mao e o erro que essa segunda tentativa evita."""
    tok = _decifra(cfg.get("token_enc"), _aad(customer, amb))
    sen = _decifra(cfg.get("senha_enc"), _aad(customer, amb))
    heads = {"Accept": "application/json"}
    if tenant:
        heads["tenantId"] = f"{cfg.get('empresa') or '01'},{cfg.get('filial') or '01'}"
    if tok:
        heads["X-TSC-Token"] = tok
    auth = (cfg.get("usuario"), sen) if cfg.get("usuario") else None
    return heads, auth, tok, min(int(cfg.get("timeout_s") or 45), TIMEOUT_TETO)


def _ping_protheus(cfg, customer, amb, tenant=True):
    """GET /tscmonit/ping. Com `tenant=False` sai sem tenantId e sem os query
    params de empresa/filial — a chamada de DESCOBERTA."""
    heads, auth, _tok, tmo = _sessao_protheus(cfg, customer, amb, tenant)
    params = ({"empresa": cfg.get("empresa") or "01",
               "filial": cfg.get("filial") or "01"} if tenant else None)
    r = requests.get(f"{cfg['url_rest']}/ping", headers=heads, auth=auth,
                     params=params, timeout=min(tmo, 30), verify=_verifica_tls(cfg))
    return r, _json_da_resposta(r)


def _sugestao_tenant(cfg, dados):
    """Empresa/filial que a BASE informou, quando diferem do cadastro. Devolve
    sempre os dois campos: a tela aplica o par inteiro, nao metade dele."""
    emp, fil = str(dados.get("empresa") or "").strip(), str(dados.get("filial") or "").strip()
    if not emp and not fil:
        return None
    if emp == (cfg.get("empresa") or "").strip() and fil == (cfg.get("filial") or "").strip():
        return None
    return {"empresa": emp or (cfg.get("empresa") or ""),
            "filial": fil or (cfg.get("filial") or "")}


@app.post("/api/protheus/<customer>/<ambiente>/testar")
def api_protheus_testar(customer, ambiente):
    """GET /tscmonit/ping. Além de "respondeu", confere se o environment e o
    banco são os que foram cadastrados — divergência aqui é aviso, não erro:
    quem decide se a URL está apontando para a base certa é o consultor."""
    erro, amb = _guarda_ambiente(customer, ambiente)
    if erro:
        return erro
    cfg = _cfg_ambiente(customer, amb)
    if not cfg:
        return _err(404, f"Ambiente {amb} ainda não cadastrado para {customer}.")

    ini = time.time()
    try:
        r, dados = _ping_protheus(cfg, customer, amb)
    except requests.RequestException as e:
        return _fecha_teste(customer, amb, ini, False, None, _motivo_rede(e))

    if r.status_code >= 400 or not dados.get("ok"):
        # Segunda tentativa SEM tenantId: se a base responder assim, ela mesma
        # diz a empresa/filial que valem ali. E o caso do 403 "Usuario sem
        # acesso a empresa/filial", que quase sempre e mascara de filial
        # errada — 01 onde a base usa 010101.
        sug = None
        try:
            r2, d2 = _ping_protheus(cfg, customer, amb, tenant=False)
            if r2.status_code < 400 and d2.get("ok"):
                sug = _sugestao_tenant(cfg, d2)
        except requests.RequestException:
            pass
        msg = (dados.get("erro") or
               f"HTTP {r.status_code} na rota /ping, mas a resposta nao é o JSON do "
               f"TSCMONITREST. A base devolveu: {_trecho(r)}")
        if '"serverStatus"' in (r.text or "") or r.url.split("?")[0].lower().endswith("/rest/ping"):
            msg = (f"A URL chegou ao AppServer, mas nao ao TSCMONITREST: quem respondeu foi o "
                   f"/ping nativo do REST ({_trecho(r)}). A URL precisa terminar em "
                   f"/tscmonit — ex.: https://host:porta/rest/tscmonit.")
        if r.status_code == 404:
            # 404 = o AppServer respondeu, mas a rota nao existe nele. Quase
            # sempre e fonte nao compilado naquele RPO ou AppServer nao
            # reiniciado (as anotacoes so entram na subida do servico).
            msg = (f"HTTP 404: o servidor respondeu, mas a rota /tscmonit/ping nao existe "
                   f"nele. Confira se o TSCMONITREST.tlpp esta compilado NESTE RPO e se o "
                   f"AppServer do REST foi reiniciado depois (as rotas anotadas so entram na "
                   f"subida do servico); e se o prefixo do [HTTPURI] e o mesmo da URL.")
        if sug:
            msg = (f"HTTP {r.status_code} com empresa/filial "
                   f"{cfg.get('empresa')}/{cfg.get('filial')}. Sem o tenantId a base "
                   f"respondeu como {sug['empresa']}/{sug['filial']} — use esses valores.")
        return _fecha_teste(customer, amb, ini, False, r.status_code, msg, sugestao=sug)

    avisos = []
    if cfg.get("environment") and dados.get("environment") and \
            cfg["environment"].strip().lower() != str(dados["environment"]).strip().lower():
        avisos.append(f"environment cadastrado ({cfg['environment']}) ≠ do servidor "
                      f"({dados['environment']})")
    if cfg.get("banco") and dados.get("banco") and \
            cfg["banco"] != str(dados["banco"]).strip().lower():
        avisos.append(f"banco cadastrado ({cfg['banco']}) ≠ do servidor ({dados['banco']})")
    if (sug := _sugestao_tenant(cfg, dados)):
        avisos.append(f"empresa/filial cadastrada ({cfg.get('empresa')}/{cfg.get('filial')}) "
                      f"≠ do servidor ({sug['empresa']}/{sug['filial']})")
    if not dados.get("token_ok"):
        avisos.append("token recusado pela base (confira MV_TSCTOKN) — a coleta vai falhar")

    msg = "Conexão OK." if not avisos else "Conectou, mas: " + "; ".join(avisos)
    return _fecha_teste(customer, amb, ini, not avisos, r.status_code, msg, dados, sug)


def _fecha_teste(customer, amb, ini, ok, status, msg, dados=None, sugestao=None):
    execute("""update cockpit.protheus_ambientes
                  set ultimo_teste_em=now(), ultimo_teste_ok=%s, ultimo_teste_msg=%s
                where customer=%s and ambiente=%s""", (ok, msg[:500], customer, amb))
    _log_coleta(customer, amb, "ping", ini, ok, http_status=status,
                erro=None if ok else msg)
    return _json({"ok": ok, "customer": customer, "ambiente": amb, "mensagem": msg,
                  "http_status": status, "servidor": dados or {},
                  "sugestao": sugestao}, 200)


_RE_COMENT_INI = re.compile(r"^\s*(?:--[^\n]*(?:\n|$)|/\*.*?\*/)", re.S)


def _sql_execucao(texto):
    """Deixa o script como o banco aceita receber: sem cabeçalho de comentário e
    sem o ';' do fim.

    Comentário no MEIO da consulta o banco aceita. No INÍCIO, não: o texto chega
    ao TCGenQry sem começar por SELECT/WITH, o driver não abre cursor e o erro
    volta como "TC_GetError - NO CONNECTION" — mensagem sem nenhuma relação com a
    causa. Foi ela que custou a madrugada de 06→07/09/2026, porque o mesmo script
    sem o banner respondia 200 no Postman. O ';' final é normal num console SQL e
    o Oracle recusa via TCGenQry (ORA-00911).

    A rota TSCMONITREST v1.3 também corta os dois. Aqui é de propósito: a coleta
    não pode depender de qual versão do fonte está compilada na base do cliente,
    e o script salvo continua guardando o banner que documenta a consulta.
    """
    sql = texto or ""
    while True:
        novo = _RE_COMENT_INI.sub("", sql, count=1)
        if novo == sql:
            break
        sql = novo
    return sql.strip().rstrip(";").strip()


@app.post("/api/protheus/<customer>/<ambiente>/coletar")
def api_protheus_coletar(customer, ambiente):
    """Executa na base do cliente o script salvo em cockpit.monitcad_scripts e
    grava a medição — o mesmo destino do arquivo subido à mão.

        POST /api/protheus/TFEHXQ00/teste/coletar?tipo=cadastros
    """
    erro, amb = _guarda_ambiente(customer, ambiente, escrita=True)
    if erro:
        return erro
    tipo = _tipo_script()
    cfg = _cfg_ambiente(customer, amb)
    if not cfg:
        return _err(404, f"Ambiente {amb} ainda não cadastrado para {customer}.")
    if not cfg.get("ativo"):
        return _err(409, f"Ambiente {amb} está inativo — reative antes de coletar.")
    script = q("""select sql, dialeto, sufixo from cockpit.monitcad_scripts
                   where customer=%s and tipo=%s""", (customer, tipo), one=True)
    if not script or not (script.get("sql") or "").strip():
        return _err(409, f"Nenhum script de {tipo} salvo para {customer}. "
                         f"Salve no modal 'Script SQL' antes de coletar.")

    ini = time.time()
    try:
        heads, auth, tok, tmo = _sessao_protheus(cfg, customer, amb)
    except RuntimeError as e:
        return _err(500, str(e))
    if not tok:
        return _err(409, "Sem token cadastrado para este ambiente — a REST da base recusa "
                         "a chamada sem o X-TSC-Token.")

    sql_exec = _sql_execucao(script["sql"])
    if not sql_exec:
        return _err(409, f"O script de {tipo} salvo para {customer} só tem comentários.")

    corpo = {"token": tok, "tipo": tipo, "sql": sql_exec,
             "limite": int(cfg.get("limite_linhas") or 50000)}
    try:
        r = requests.post(f"{cfg['url_rest']}/query", json=corpo, headers=heads, auth=auth,
                          params={"empresa": cfg.get("empresa") or "01",
                                  "filial": cfg.get("filial") or "01"}, timeout=tmo,
                          verify=_verifica_tls(cfg))
        dados = _json_da_resposta(r)
    except requests.RequestException as e:
        msg = (f"Falha ao chamar a base: {_motivo_rede(e)} "
               f"Timeout do ambiente = {tmo}s (a função da Vercel morre em 60s).")
        _log_coleta(customer, amb, tipo, ini, False, erro=msg)
        return _err(502, msg)

    if r.status_code >= 400 or not dados.get("ok"):
        msg = dados.get("erro") or (f"HTTP {r.status_code} na rota /query, mas a resposta "
                                    f"nao é o JSON do TSCMONITREST. A base devolveu: {_trecho(r)}")
        if r.status_code == 404 and not dados.get("erro"):
            # Página HTML de 404 do AppServer: a rota não existe NESTE servidor.
            # Foi o caso da base de testes da Digitro (15/10/2026) — produção,
            # com o fonte compilado, coletou no mesmo minuto.
            msg = (f"HTTP 404: o servidor {cfg['url_rest'].split('/rest')[0]} respondeu, mas a rota "
                   f"/tscmonit/query nao existe nele. O TSCMONITREST.tlpp nao esta compilado no RPO "
                   f"deste ambiente ({cfg.get('environment') or '?'}) ou o servico REST nao foi "
                   f"reiniciado depois de compilar. Confira tambem se a porta e o prefixo do "
                   f"[HTTPURI] da URL sao os deste ambiente.")
        _log_coleta(customer, amb, tipo, ini, False, http_status=r.status_code, erro=msg)
        return _err(502, f"A base recusou a consulta: {msg}")

    # Truncado NÃO grava. Uma medição cortada entra sem erro nenhum: os números
    # chegam bonitos e errados e ninguém percebe olhando o painel. Melhor recusar
    # e pedir mais limite do que sujar o histórico com um número que parece bom.
    if dados.get("truncado"):
        msg = (f"A consulta bateu no limite de {corpo['limite']} linha(s) e voltou "
               f"cortada — nada foi gravado. Aumente o limite de linhas do ambiente "
               f"ou reduza o alcance do script antes de coletar de novo.")
        _log_coleta(customer, amb, tipo, ini, False, http_status=r.status_code,
                    linhas=dados.get("linhas"), erro=msg)
        return _err(409, msg)

    csv_txt = dados.get("csv") or ""
    if not csv_txt.strip():
        msg = "A consulta rodou e voltou vazia — nenhuma linha para gravar."
        _log_coleta(customer, amb, tipo, ini, False, http_status=r.status_code,
                    linhas=0, erro=msg)
        return _err(409, msg)

    try:
        if tipo == "sm0":
            body = _csv_sm0(csv_txt)
        elif tipo == "empresas":
            body = _csv_empresas(csv_txt)
        elif tipo == "movimentos":
            body = _csv_movimentos(csv_txt)
        else:
            body = _csv_para_body(csv_txt)
    except Exception as e:
        msg = f"CSV devolvido pela base é inválido: {e}"
        _log_coleta(customer, amb, tipo, ini, False, http_status=r.status_code,
                    linhas=dados.get("linhas"), bytes=len(csv_txt), erro=msg)
        return _err(422, msg)

    if not q("select 1 from cockpit.clientes where customer=%s", (customer,), one=True):
        return _err(409, f"Cliente {customer} não cadastrado em cockpit.clientes.")

    if tipo == "sm0":
        res = _gravar_sm0(customer, amb, body)
        res["ultima_medicao"] = None
        itens = res.get("filiais")
    elif tipo == "empresas":
        res = _gravar_empresas(customer, amb, body, origem="coleta")
        itens = res.get("itens")
    elif tipo == "movimentos":
        # Mesma trava e mesmo registro do lote por perfil (🧩): o caminho antigo
        # não pode ser a porta por onde o script errado ainda grava.
        medidas = set(_mov_analises_sql(script["sql"])) | {
            (d.get("analise") or "").strip().upper()
            for m in body["medicoes"] for d in m.get("dimensoes") or []}
        medidas.discard("")
        if (msg := _mov_trava(customer, medidas, request.args.get("forcar") == "1")):
            _log_coleta(customer, amb, tipo, ini, False, http_status=r.status_code,
                        linhas=dados.get("linhas"), erro=msg)
            return _json({"ok": False, "recusa": True, "error": msg,
                          "medidas": sorted(medidas)}, 409)
        for m in body["medicoes"]:
            m["analises_medidas"] = sorted(medidas)
        res = _gravar_movimentos(customer, amb, body, origem="coleta")
        itens = res.get("dimensoes")
    else:
        res = _gravar_cadastros(customer, amb, body, origem="coleta")
        itens = res.get("tabelas")

    _log_coleta(customer, amb, tipo, ini, True, http_status=r.status_code,
                linhas=dados.get("linhas"), medicoes=res.get("medicoes"), itens=itens,
                bytes=len(csv_txt), data_medicao=res.get("ultima_medicao"))
    return _json({"ok": True, "customer": customer, "ambiente": amb, "tipo": tipo,
                  "environment": dados.get("environment"), "banco": dados.get("banco"),
                  "linhas": dados.get("linhas"), "truncado": dados.get("truncado"),
                  "tempo_base_ms": dados.get("tempo_ms"), **res})


# ── TRANSFERÊNCIA DE CADASTROS ENTRE BASES (Produção ↔ Teste) ───────────────
# 04/11/2026. Até aqui a REST da base só LIA (TSCMONITREST, só SELECT/WITH). A
# transferência usa um fonte IRMÃO, o TSCTRANSREST.tlpp (fontes/tlpp/), com as
# rotas /tsctrans/ler e /tsctrans/gravar no mesmo prefixo REST. A trava do
# TSCMONITREST NÃO foi afrouxada: quem grava é outro fonte, com outra trava.
#
# Um lote = uma invocação da Vercel (60 s): lê até N registros na ORIGEM
# (paginado por R_E_C_N_O_) e manda para a gravação no DESTINO. O navegador
# repete com o ultimo_recno até `fim`. Simulação é o padrão nas duas pontas.
#
# Proteções, de fora para dentro:
#   1. só interno, fora do "ver como", origem ≠ destino, ambos ativos com token;
#   2. tabela de 3 letras, nada de dicionário (SX*, XX*, SIX); tabela de
#      MOVIMENTO só com `forcar_movimento` (a aba é de cadastros);
#   3. gravar em PRODUÇÃO exige admin e a frase "PRODUCAO <TABELA>";
#   4. na base destino, a gravação só existe com MV_TSCGRAV = .T. (o fonte
#      recusa com 403 se o parâmetro não existir) — produção nasce fechada.
# Spec: docs/specs/2026-11-04-transferencia-cadastros-entre-bases.md

TRANS_TABELA_RE = re.compile(r"^[A-Z][A-Z0-9]{2}$")
TRANS_LOTE_MAX = 500
TRANS_PROIBIDAS = {"INSERT", "UPDATE", "DELETE", "MERGE", "DROP", "CREATE", "ALTER",
                   "TRUNCATE", "GRANT", "REVOKE", "EXEC", "EXECUTE", "CALL", "INTO",
                   "BEGIN", "DECLARE", "COMMIT", "ROLLBACK", "UNION"}


class _TransErro(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


def _trans_url(cfg, fonte="TSCTRANSREST"):
    """…/rest/tscmonit → …/rest/tsctrans (ou /tsctss): os fontes moram no mesmo
    [HTTPURI], então a URL cadastrada no ⚙ Ambiente serve a todos."""
    return re.sub(r"/tscmonit$", "", (cfg.get("url_rest") or "").rstrip("/"), flags=re.I) + (
        "/tsctss" if fonte == "TSCTSSREST" else "/tsctrans")


def _trans_tabela(v):
    t = (v or "").strip().upper()
    if not TRANS_TABELA_RE.match(t):
        return None, "Tabela inválida — informe o alias de 3 caracteres (ex.: SA1)."
    if t.startswith(("SX", "XX")) or t == "SIX":
        return None, f"{t} é tabela de dicionário — não se transfere por aqui."
    return t, None


def _trans_filtro(v):
    """Mesma trava do fonte, repetida aqui de propósito: recusar antes de gastar
    uma chamada REST (e licença) com um filtro que a base vai recusar."""
    f = " ".join((v or "").split())
    if not f:
        return "", None
    if len(f) > 500:
        return None, "Filtro acima de 500 caracteres."
    if ";" in f or "--" in f or "/*" in f:
        return None, "Filtro não pode ter ';', '--' nem '/*'."
    for tok in re.split(r"[^A-Z0-9_]+", f.upper()):
        if tok in TRANS_PROIBIDAS or tok.startswith(("DBMS_", "UTL_", "XP_", "SP_")):
            return None, f"Filtro recusado: palavra '{tok}' não é permitida."
    return f, None


def _trans_campos(v):
    if isinstance(v, list):
        itens = v
    else:
        itens = re.split(r"[,;\s]+", v or "")
    return sorted({c.strip().upper() for c in itens if re.match(r"^[A-Za-z0-9_]{3,10}$", c.strip())})


def _trans_norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return " ".join(s.upper().split())


def _trans_chamar(cfg, customer, amb, rota, corpo, tmo, fonte="TSCTRANSREST"):
    """POST numa rota dos fontes irmãos do TSCMONITREST (TSCTRANSREST ou TSCTSSREST)."""
    heads, auth, tok, _t = _sessao_protheus(cfg, customer, amb)
    if not tok:
        raise _TransErro(409, f"Sem token cadastrado na {amb} — a REST da base recusa sem o X-TSC-Token.")
    base = _trans_url(cfg, fonte)
    url = f"{base}/{rota}"
    try:
        r = requests.post(url, json={"token": tok, **corpo}, headers=heads, auth=auth,
                          params={"empresa": cfg.get("empresa") or "01",
                                  "filial": cfg.get("filial") or "01"},
                          timeout=tmo, verify=_verifica_tls(cfg))
    except requests.RequestException as e:
        raise _TransErro(502, f"{amb}: {_motivo_rede(e)}")
    dados = _json_da_resposta(r)
    if r.status_code >= 400 or not dados.get("ok"):
        msg = dados.get("erro")
        if not msg and r.status_code == 404:
            msg = (f"HTTP 404 em /{base.rsplit('/', 1)[-1]}/{rota}: o {fonte}.tlpp não está compilado no RPO "
                   f"desta base ({cfg.get('environment') or '?'}) ou o REST não foi reiniciado "
                   f"depois de compilar. Ele é um fonte separado do TSCMONITREST.")
        raise _TransErro(502 if r.status_code < 400 else r.status_code,
                         f"{amb}: {msg or f'HTTP {r.status_code} — {_trecho(r)}'}")
    return dados


@app.post("/api/protheus/<customer>/transferir")
def api_protheus_transferir(customer):
    """Um LOTE da transferência: lê na origem, grava (ou simula) no destino.

        POST /api/protheus/HSABV6/transferir
        {origem, destino, tabela, filtro?, apos_recno, lote, modo, simular,
         filial_de?, filial_para?, campos_excluir?, confirmacao?, forcar_movimento?}
    """
    b = request.get_json(silent=True) or {}
    erro, origem = _guarda_ambiente(customer, b.get("origem"), escrita=True)
    if erro:
        return erro
    erro, destino = _guarda_ambiente(customer, b.get("destino"), escrita=True)
    if erro:
        return erro
    if origem == destino:
        return _err(400, "Origem e destino são a mesma base.")

    tabela, msg = _trans_tabela(b.get("tabela"))
    if msg:
        return _err(400, msg)
    if _painel_da_tabela(tabela) == "movimento" and not b.get("forcar_movimento"):
        return _err(409, f"{tabela} é tabela de MOVIMENTO. Esta função é de cadastros — "
                         f"marque 'É movimento, transferir assim mesmo' se for isso mesmo.")
    filtro, msg = _trans_filtro(b.get("filtro"))
    if msg:
        return _err(400, msg)
    modo = (b.get("modo") or "incluir").strip().lower()
    if modo not in ("incluir", "incluir_alterar"):
        return _err(400, "Modo inválido — use 'incluir' ou 'incluir_alterar'.")
    simular = b.get("simular") is not False          # padrão: simular
    try:
        lote = max(1, min(int(b.get("lote") or 100), TRANS_LOTE_MAX))
        apos = max(0, int(b.get("apos_recno") or 0))
    except (TypeError, ValueError):
        return _err(400, "lote/apos_recno precisam ser números.")

    if destino == "producao" and not simular:
        if not is_admin(current_user()):
            return _err(403, "Gravar na Base Produção é só para administrador.")
        if _trans_norm(b.get("confirmacao")) != f"PRODUCAO {tabela}":
            return _err(409, f"Para gravar na Base Produção digite exatamente: PRODUCAO {tabela}")

    cfg_o, cfg_d = _cfg_ambiente(customer, origem), _cfg_ambiente(customer, destino)
    for amb, cfg in ((origem, cfg_o), (destino, cfg_d)):
        if not cfg:
            return _err(404, f"Ambiente {amb} ainda não cadastrado para {customer} (⚙ Ambiente).")
        if not cfg.get("ativo"):
            return _err(409, f"Ambiente {amb} está inativo — reative antes de transferir.")

    ini = time.time()
    try:
        lido = _trans_chamar(cfg_o, customer, origem, "ler",
                             {"tabela": tabela, "filtro": filtro, "apos_recno": apos,
                              "limite": lote},
                             min(int(cfg_o.get("timeout_s") or 45), 22))
    except RuntimeError as e:
        return _err(500, str(e))
    except _TransErro as e:
        return _err(e.status, f"Leitura na origem falhou — {e}")

    regs = lido.get("registros") or []
    res = {"incluidos": 0, "alterados": 0, "ignorados": 0, "erros": [], "campos_sem_destino": []}
    if regs:
        corpo = {"tabela": tabela, "modo": modo, "simular": simular, "registros": regs,
                 "filial_de": (b.get("filial_de") or "").strip(),
                 "filial_para": (b.get("filial_para") or "").strip(),
                 "campos_excluir": _trans_campos(b.get("campos_excluir"))}
        if (chave := _trans_campos(b.get("chave"))):
            # Localiza no destino por estes campos (SQL), não pelo índice 1 —
            # no FISA170 o índice pode usar o ID técnico, que muda por base.
            corpo["chave"] = chave
        resta = TIMEOUT_TETO - (time.time() - ini) - 3
        if resta < 5:
            return _err(504, "A leitura na origem consumiu o tempo do lote — reduza o tamanho do lote.")
        try:
            res = _trans_chamar(cfg_d, customer, destino, "gravar", corpo,
                                min(int(cfg_d.get("timeout_s") or 45), int(resta)))
        except RuntimeError as e:
            return _err(500, str(e))
        except _TransErro as e:
            if not simular:
                _log_coleta(customer, destino, "transferencia", ini, False,
                            http_status=e.status, linhas=len(regs),
                            erro=f"{tabela} {origem}→{destino}: {e}")
            return _err(e.status, f"Gravação no destino falhou — {e}")

    erros = res.get("erros") or []
    if not simular and regs:
        _log_coleta(customer, destino, "transferencia", ini, not erros,
                    linhas=len(regs), itens=int(res.get("incluidos") or 0) + int(res.get("alterados") or 0),
                    erro=(f"{tabela} {origem}→{destino}: {len(erros)} erro(s); "
                          f"1º: {erros[0].get('chave')} — {erros[0].get('erro')}") if erros else None)
    return _json({"ok": True, "customer": customer, "origem": origem, "destino": destino,
                  "tabela": tabela, "simular": simular, "modo": modo,
                  "lidos": len(regs), "ultimo_recno": lido.get("ultimo_recno") or apos,
                  "fim": bool(lido.get("fim", True)) or not regs,
                  "chave": res.get("chave") or lido.get("chave"),
                  "env_origem": lido.get("environment"), "env_destino": res.get("environment"),
                  "incluidos": int(res.get("incluidos") or 0),
                  "alterados": int(res.get("alterados") or 0),
                  "ignorados": int(res.get("ignorados") or 0),
                  "erros": erros[:50], "qtd_erros": len(erros),
                  "campos_sem_destino": res.get("campos_sem_destino") or []})


@app.post("/api/protheus/<customer>/<ambiente>/transferir-ping")
def api_protheus_transferir_ping(customer, ambiente):
    """GET /tsctrans/ping da base: o fonte está compilado? token ok? a gravação
    está liberada (MV_TSCGRAV)? A tela mostra antes do primeiro lote."""
    erro, amb = _guarda_ambiente(customer, ambiente)
    if erro:
        return erro
    cfg = _cfg_ambiente(customer, amb)
    if not cfg:
        return _err(404, f"Ambiente {amb} ainda não cadastrado para {customer}.")
    try:
        heads, auth, _tok, tmo = _sessao_protheus(cfg, customer, amb)
        r = requests.get(f"{_trans_url(cfg)}/ping", headers=heads, auth=auth,
                         params={"empresa": cfg.get("empresa") or "01",
                                 "filial": cfg.get("filial") or "01"},
                         timeout=min(tmo, 20), verify=_verifica_tls(cfg))
    except RuntimeError as e:
        return _err(500, str(e))
    except requests.RequestException as e:
        return _json({"ok": False, "ambiente": amb, "mensagem": _motivo_rede(e)})
    d = _json_da_resposta(r)
    if r.status_code == 404:
        return _json({"ok": False, "ambiente": amb,
                      "mensagem": "TSCTRANSREST não publicado nesta base (HTTP 404) — compile o "
                                  "fonte no RPO e reinicie o REST."})
    if r.status_code >= 400 or not d.get("ok"):
        return _json({"ok": False, "ambiente": amb,
                      "mensagem": d.get("erro") or f"HTTP {r.status_code} — {_trecho(r)}"})
    return _json({"ok": True, "ambiente": amb, "environment": d.get("environment"),
                  "versao": d.get("versao"), "token_ok": bool(d.get("token_ok")),
                  "gravacao_liberada": bool(d.get("gravacao_liberada")),
                  "empresa": d.get("empresa"), "filial": d.get("filial")})



# ── PERFIL DE COLETA DE MOVIMENTOS — particularidades de cada cliente ───────
# 30/10/2026. Até aqui a coleta de movimentos era UM script por cliente, o mesmo
# nas duas bases, rodado de uma vez. Três coisas deram errado com isso:
#
# 1. Cada cliente mede outra coisa. A Dígitro mede o fluxo de contratos (D10,
#    14 análises), a Olim mede fiscal + financeiro + compras. Um cenário cuja
#    análise não está no script (os 11 SE5_BANCARIO da Dígitro) aparecia como
#    FALTANTE: parecia operação que não aconteceu, quando era pergunta que
#    ninguém fez à base.
# 2. Um script de outra coisa salvo como "movimentos" (um diagnóstico de campos
#    GCT, 22/10/2026) gravou a medição de PRODUÇÃO da Dígitro sem erro nenhum. A
#    Cobertura passou a mostrar 0/41 e parecia base parada.
# 3. Tabela de módulo não implantado (ORA-00942) derruba a consulta inteira, e o
#    teto de ~146 KB / 60 s vale para o script todo.
#
# A saída: a coleta vira um LOTE de BLOCOS. O script salvo continua sendo o
# primeiro bloco (nada do que funciona hoje muda), e o perfil do cliente
# acrescenta blocos — do catálogo (SD2_FISCAL, SE5_BANCARIO, gerados pela tela
# no dialeto da base) ou próprios. Cada bloco é uma chamada ao /tscmonit/query;
# o lote junta tudo e grava UMA medição pelo _gravar_movimentos de sempre.
#
# Particularidade por base sai dos placeholders, trocados na hora de rodar com o
# cadastro do ⚙ Ambiente: {{SUFIXO}}, {{EMPRESA}}, {{FILIAL}} e a janela do
# perfil {{DT_INI}}, {{DT_FIM}}, {{PERIODO}}. O mesmo bloco serve teste e
# produção mesmo quando o sufixo ou a filial mudam.
#
# A medição passa a guardar QUAIS análises foram medidas (payload
# analises_medidas). É isso que separa "medido e sem movimento" (FALTANTE) de
# "ninguém perguntou" (NAO_MEDIDO).
#
# Quem orquestra é o navegador (cada bloco = uma invocação da Vercel, com os
# seus 60 s) ou o cron (/api/cron/coleta-movimentos), que retoma o lote aberto
# na chamada seguinte quando o orçamento acaba. As duas portas usam as MESMAS
# funções _mov_lote_*.
# Spec: docs/specs/2026-10-30-perfil-coleta-movimentos.md

MOV_PH_RE = re.compile(r"\{\{\s*(SUFIXO|DT_INI|DT_FIM|PERIODO|EMPRESA|FILIAL)\s*\}\}", re.I)
# 'CN9_CONTRATO' AS ANALISE — o jeito que todo script do layout D5 declara a
# análise. Lido do SQL, e não do resultado, para saber o que o bloco PERGUNTA
# mesmo quando a resposta volta vazia.
MOV_RE_ANALISE = re.compile(r"'([A-Z][A-Z0-9]{1,3}_[A-Z0-9_]+)'\s+AS\s+\"?ANALISE\b", re.I)
# Tabela que não existe na base = módulo não implantado. O bloco "não se aplica"
# — não é falha, e não pode travar o lote. Coluna inexistente (ORA-00904) NÃO
# entra aqui: é script errado, e tem que aparecer como erro.
MOV_RE_NAO_EXISTE = re.compile(
    r"ORA-00942|Invalid object name|relation \S+ does not exist|42P01", re.I)
MOV_CATALOGO = ("SD2_FISCAL", "SE5_BANCARIO")
MOV_AGENDAS = ("off", "diaria", "semanal")
MOV_AGENDA_HORAS = {"diaria": 20, "semanal": 24 * 6.5}
MOV_CRON_ORCAMENTO_S = 48          # a função morre em 60 s
MOV_CRON_FOLGA_S = 12              # abaixo disso não começa bloco novo
MOV_CRON_ESPERA_H = 6              # lote do cron que falhou não é refeito antes disso


def _mov_analises_sql(sql):
    return sorted({m.group(1).upper() for m in MOV_RE_ANALISE.finditer(sql or "")})


def _mov_perfil(customer):
    p = q("select * from cockpit.monitmov_perfil where customer=%s", (customer,), one=True)
    return dict(p) if p else {"customer": customer, "usar_script_salvo": True,
                              "janela_dias": 0, "agenda": "off", "agenda_ambientes": "*"}


def _mov_blocos(customer, amb=None, so_ativos=True, com_sql=True):
    """O que uma coleta roda, em ordem: o script salvo (🗄 Script SQL) e os
    blocos do perfil. O script salvo NÃO é copiado para a tabela de blocos: duas
    cópias divergiriam no primeiro "Salvar" do modal."""
    perfil = _mov_perfil(customer)
    out = []
    s = q("""select sql, dialeto, updated_by, updated_at from cockpit.monitcad_scripts
              where customer=%s and tipo='movimentos'""", (customer,), one=True)
    if s and (s.get("sql") or "").strip():
        out.append({"id": "script", "nome": "Script salvo (🗄 Script SQL)", "origem": "script",
                    "catalogo": None, "ambientes": "*", "dialeto": s.get("dialeto"),
                    "sql": s["sql"], "ativo": bool(perfil.get("usar_script_salvo", True)),
                    "ordem": 0, "analises": _mov_analises_sql(s["sql"]),
                    "updated_by": s.get("updated_by"), "updated_at": s.get("updated_at")})
    for b in q("""select * from cockpit.monitmov_blocos where customer=%s
                   order by ordem, id""", (customer,)):
        b = dict(b)
        b["id"] = str(b["id"])
        b["analises"] = list(b.get("analises") or []) or _mov_analises_sql(b["sql"])
        out.append(b)
    if so_ativos:
        out = [b for b in out if b.get("ativo")]
    if amb:
        out = [b for b in out if (b.get("ambientes") or "*") in ("*", amb)]
    for b in out:
        b["bytes"] = len((b.get("sql") or "").encode("utf-8"))
        if not com_sql:
            b.pop("sql", None)
    return perfil, out


def _mov_janela(perfil, hoje=None):
    hoje = hoje or datetime.now(TZ_SP).date()
    dias = int(perfil.get("janela_dias") or 0)
    if dias > 0:
        ini, fim = (hoje - timedelta(days=dias)).strftime("%Y%m%d"), hoje.strftime("%Y%m%d")
        return ini, fim, f"{ini}-{fim}"
    # '19000101', e não '': no Oracle '' é NULL e o BETWEEN NULL não traz nada.
    return "19000101", "20991231", "total"


def _mov_sql_bloco(sql, cfg, perfil, hoje=None):
    """Troca os placeholders pelo cadastro DESTA base. Script sem placeholder
    (os antigos, com 010 fixo) passa intacto."""
    ini, fim, per = _mov_janela(perfil, hoje)
    vals = {"SUFIXO": (cfg.get("sufixo") or "010").strip(), "DT_INI": ini, "DT_FIM": fim,
            "PERIODO": per, "EMPRESA": (cfg.get("empresa") or "01").strip(),
            "FILIAL": (cfg.get("filial") or "").strip()}
    return MOV_PH_RE.sub(lambda m: vals[m.group(1).upper()], sql or "")


def _mov_roda_sql(cfg, customer, amb, sql, timeout=None):
    """Uma chamada ao /tscmonit/query. Nunca levanta exceção: devolve o resultado
    num dict, que é o que vai para o lote (e para a tela) do jeito que veio."""
    ini = time.time()
    fim = lambda **kw: {"ms": int((time.time() - ini) * 1000), **kw}  # noqa: E731
    try:
        heads, auth, tok, tmo = _sessao_protheus(cfg, customer, amb)
    except RuntimeError as e:
        return fim(ok=False, erro=str(e))
    if not tok:
        return fim(ok=False, erro="Sem token cadastrado para esta base — a REST recusa a "
                                  "chamada sem o X-TSC-Token (⚙ Ambiente).")
    sql_exec = _sql_execucao(sql)
    if not sql_exec:
        return fim(ok=False, erro="O bloco só tem comentários.")
    tam = len(sql_exec.encode("utf-8"))
    if tam > FASE_SQL_TETO:
        return fim(ok=False, erro=f"Bloco com {tam // 1024} KB, acima do teto de "
                                  f"{FASE_SQL_TETO // 1024} KB — divida em dois blocos.")
    if timeout:
        tmo = max(5, min(tmo, int(timeout)))
    try:
        r = requests.post(f"{cfg['url_rest']}/query",
                          json={"token": tok, "tipo": "movimentos", "sql": sql_exec,
                                "limite": int(cfg.get("limite_linhas") or 50000)},
                          headers=heads, auth=auth,
                          params={"empresa": cfg.get("empresa") or "01",
                                  "filial": cfg.get("filial") or "01"},
                          timeout=tmo, verify=_verifica_tls(cfg))
        dados = _json_da_resposta(r)
    except requests.RequestException as e:
        return fim(ok=False, erro=f"Falha ao chamar a base: {_motivo_rede(e)} "
                                  f"(timeout do bloco = {tmo}s).")
    if r.status_code >= 400 or not dados.get("ok"):
        msg = dados.get("erro") or f"HTTP {r.status_code}: {_trecho(r)}"
        if r.status_code == 404 and not dados.get("erro"):
            msg = ("HTTP 404: a rota /tscmonit/query não existe neste servidor — fonte "
                   "TSCMONITREST não compilado neste RPO ou REST não reiniciado depois.")
        return fim(ok=False, erro=msg, http_status=r.status_code,
                   nao_se_aplica=bool(MOV_RE_NAO_EXISTE.search(msg)))
    if dados.get("truncado"):
        return fim(ok=False, http_status=r.status_code, linhas=dados.get("linhas"),
                   erro=f"Bateu o limite de {cfg.get('limite_linhas') or 50000} linha(s) — "
                        "medição truncada é medição errada. Suba o limite no ⚙ Ambiente "
                        "ou reduza a janela do perfil.")
    return fim(ok=True, csv=dados.get("csv") or "", linhas=dados.get("linhas") or 0,
               http_status=r.status_code, environment=dados.get("environment"),
               banco=dados.get("banco"))


def _mov_cfg_valida(customer, amb):
    """(cfg, erro). As mesmas recusas do /coletar, num lugar só."""
    cfg = _cfg_ambiente(customer, amb)
    if not cfg:
        return None, f"{AMB_ROT.get(amb, amb)} ainda não cadastrada para {customer} (⚙ Ambiente)."
    if not cfg.get("ativo"):
        return None, f"{AMB_ROT.get(amb, amb)} está inativa — reative no ⚙ Ambiente."
    if not cfg.get("token_enc"):
        return None, f"{AMB_ROT.get(amb, amb)} sem token cadastrado (⚙ Ambiente)."
    return cfg, None


AMB_ROT = {"producao": "Base Produção", "teste": "Base de Testes"}


def _mov_lote(lote_id, customer=None):
    row = q("select * from cockpit.monitmov_lotes where id=%s", (lote_id,), one=True)
    if row and customer and row["customer"] != customer:
        return None
    return row


def _mov_lote_abre(customer, amb, quem):
    """Cria o lote com o PLANO (blocos e análises). Devolve (lote, erro)."""
    cfg, erro = _mov_cfg_valida(customer, amb)
    if erro:
        return None, erro
    perfil, blocos = _mov_blocos(customer, amb, com_sql=False)
    plano, pulados = [], {}
    for b in blocos:
        p = {"id": b["id"], "nome": b["nome"], "analises": b["analises"],
             "bytes": b["bytes"]}
        # Bloco do catálogo é gerado num dialeto. Rodar SQL de Oracle numa base
        # Postgres só devolveria erro de sintaxe — melhor dizer o porquê.
        if cfg.get("banco") and b.get("dialeto") and b["dialeto"] != cfg["banco"]:
            pulados[b["id"]] = {"ok": False, "nao_se_aplica": True, "pulado": True, "ms": 0,
                                "erro": f"Bloco em {b['dialeto']}, base em {cfg['banco']}."}
        plano.append(p)
    if not plano:
        return None, ("Nenhum bloco de coleta ativo para esta base. Salve o 🗄 Script SQL "
                      "de movimentos ou adicione um bloco no 🧩 Perfil de coleta.")
    if len(pulados) == len(plano):
        return None, "Todos os blocos estão em outro dialeto que o banco desta base."
    # Lote aberto antigo da mesma base é abandonado: dois lotes gravando a mesma
    # data se atropelariam.
    execute("""update cockpit.monitmov_lotes set status='abandonado', fechado_em=now()
                where customer=%s and ambiente=%s and status='aberto'""", (customer, amb))
    lote = q("""insert into cockpit.monitmov_lotes
                  (customer, ambiente, disparado_por, blocos, resultados, janela)
                values (%s,%s,%s,%s::jsonb,%s::jsonb,%s) returning *""",
             (customer, amb, quem, json.dumps(plano), json.dumps(pulados),
              _mov_janela(perfil)[2]), one=True)
    return lote, None


def _mov_lote_bloco(lote, bloco_id, timeout=None):
    """Roda UM bloco do lote e guarda o resultado (CSV incluso) no próprio lote."""
    plano = {p["id"]: p for p in (lote["blocos"] or [])}
    if bloco_id not in plano:
        return {"ok": False, "erro": f"Bloco {bloco_id} não faz parte deste lote."}
    if lote["status"] != "aberto":
        return {"ok": False, "erro": f"Lote {lote['id']} já está {lote['status']}."}
    customer, amb = lote["customer"], lote["ambiente"]
    cfg, erro = _mov_cfg_valida(customer, amb)
    if erro:
        res = {"ok": False, "erro": erro, "ms": 0}
    else:
        perfil, blocos = _mov_blocos(customer, amb, so_ativos=False)
        b = next((x for x in blocos if x["id"] == bloco_id), None)
        if not b:
            res = {"ok": False, "erro": "Bloco removido do perfil depois que o lote abriu.", "ms": 0}
        else:
            res = _mov_roda_sql(cfg, customer, amb, _mov_sql_bloco(b["sql"], cfg, perfil),
                                timeout=timeout)
    execute("""update cockpit.monitmov_lotes
                  set resultados = coalesce(resultados,'{}'::jsonb) || %s::jsonb
                where id=%s""", (json.dumps({bloco_id: res}), lote["id"]))
    return res


def _mov_trava(customer, medidas, forcar=False):
    """Recusa gravar uma coleta que não mede NADA do que foi combinado. É o caso
    da produção da Dígitro em 22/10/2026: um script de dicionário (GCT_CAMPO,
    GCT_TABELA) salvo como movimentos — o número chega, plausível, e apaga a
    medição boa. Cliente sem cenário passa: ainda está montando a lista."""
    if forcar:
        return None
    cen = {(r["analise"] or "").strip().upper() for r in q(
        "select distinct analise from cockpit.monitmov_cenarios where customer=%s", (customer,))}
    cen.discard("")
    if cen and not (set(medidas) & cen):
        return (f"Nada foi gravado: esta coleta mediu {', '.join(sorted(medidas)) or 'nenhuma análise'}"
                f" e nenhuma delas tem cenário combinado ({', '.join(sorted(cen))}). Confira se "
                f"o script salvo é mesmo o de movimentos — ou grave assim mesmo.")
    return None


def _mov_lote_fecha(lote, forcar=False, parcial=False, quem=None):
    """Junta os blocos e grava UMA medição. Devolve (status_http, dict)."""
    plano = lote["blocos"] or []
    res = lote["resultados"] or {}
    customer, amb = lote["customer"], lote["ambiente"]
    if lote["status"] != "aberto":
        return 409, {"ok": False, "error": f"Lote {lote['id']} já está {lote['status']}."}
    pend = [p["nome"] for p in plano if p["id"] not in res]
    falhos = [{"id": p["id"], "nome": p["nome"], "erro": res[p["id"]].get("erro")}
              for p in plano if p["id"] in res
              and not res[p["id"]].get("ok") and not res[p["id"]].get("nao_se_aplica")]
    if (pend or falhos) and not parcial:
        return 409, {"ok": False, "pendentes": pend, "falhos": falhos,
                     "error": "Há bloco que não rodou — tente de novo ou grave só o que rodou."}
    rodaram = [p for p in plano if res.get(p["id"], {}).get("ok")]
    if not rodaram:
        return 409, {"ok": False, "falhos": falhos,
                     "error": "Nenhum bloco rodou com sucesso — nada para gravar."}

    dims, datas = [], []
    for p in rodaram:
        txt = res[p["id"]].get("csv") or ""
        if not txt.strip():
            continue                # bloco rodou e não achou movimento: medido, zero
        try:
            body = _csv_movimentos(txt)
        except Exception as e:
            return 422, {"ok": False, "error": f"Bloco '{p['nome']}' devolveu CSV inválido: {e}"}
        for m in body["medicoes"]:
            datas.append(m)
            dims.extend(m["dimensoes"])

    retornadas = {(d.get("analise") or "").strip().upper() for d in dims} - {""}
    declaradas = {a for p in plano for a in (p.get("analises") or [])}
    medidas = set(retornadas)
    for p in rodaram:
        medidas |= set(p.get("analises") or [])
    nao_aplica = sorted({a for p in plano if res.get(p["id"], {}).get("nao_se_aplica")
                         for a in (p.get("analises") or [])} - medidas)
    sem_medir = sorted({a for p in plano if p["nome"] in pend
                        or any(f["id"] == p["id"] for f in falhos)
                        for a in (p.get("analises") or [])} - medidas)

    if (msg := _mov_trava(customer, medidas, forcar)):
        # O lote fica ABERTO: na tela, "Gravar mesmo assim" fecha este mesmo lote
        # com forcar=1, sem rodar a base de novo. O cron é quem encerra o dele.
        _log_coleta(customer, amb, "movimentos", lote["iniciado_em"].timestamp(), False,
                    erro=msg, por=quem)
        return 409, {"ok": False, "recusa": True, "error": msg,
                     "medidas": sorted(medidas)}

    if datas:
        ult = max(datas, key=lambda m: (m["data_iso"], m.get("hora_medicao") or ""))
    else:
        agora = datetime.now(TZ_SP)
        ult = {"data_iso": agora.date().isoformat(), "hora_medicao": agora.strftime("%H:%M"),
               "semana": int(agora.strftime("%V")), "periodo": lote.get("janela") or ""}
    linhas = sum(int(res[p["id"]].get("linhas") or 0) for p in rodaram)
    med = {"data_iso": ult["data_iso"], "hora_medicao": ult.get("hora_medicao"),
           "semana": ult.get("semana"), "periodo": ult.get("periodo") or lote.get("janela") or "",
           "dimensoes": dims,
           "analises_medidas": sorted(medidas), "nao_se_aplica": nao_aplica,
           "sem_medir": sem_medir, "lote_id": lote["id"], "forcado": bool(forcar),
           "parcial": bool(pend or falhos),
           "blocos": [{"nome": p["nome"], "ok": bool(res.get(p["id"], {}).get("ok")),
                       "nao_se_aplica": bool(res.get(p["id"], {}).get("nao_se_aplica")),
                       "linhas": res.get(p["id"], {}).get("linhas"),
                       "ms": res.get(p["id"], {}).get("ms"),
                       "erro": res.get(p["id"], {}).get("erro")} for p in plano]}
    g = _gravar_movimentos(customer, amb, {"medicoes": [med]}, origem="coleta")
    avisos = []
    if (alheias := sorted(retornadas - declaradas)):
        avisos.append("Análise(s) que nenhum bloco declara: " + ", ".join(alheias) + ".")
    if nao_aplica:
        avisos.append("Não se aplica nesta base (tabela inexistente ou outro dialeto): "
                      + ", ".join(nao_aplica) + ".")
    if sem_medir:
        avisos.append("Gravado sem: " + ", ".join(sem_medir) + " (bloco falhou).")
    resumo = {"medidas": sorted(medidas), "nao_se_aplica": nao_aplica, "sem_medir": sem_medir,
              "linhas": linhas, "avisos": avisos, **g}
    # O CSV só servia para juntar. Fica o resumo de cada bloco.
    limpos = {k: {kk: vv for kk, vv in v.items() if kk != "csv"} for k, v in res.items()}
    execute("""update cockpit.monitmov_lotes set status='gravado', fechado_em=now(),
                     resultados=%s::jsonb, resumo=%s::jsonb where id=%s""",
            (json.dumps(limpos), json.dumps(resumo, default=str), lote["id"]))
    _log_coleta(customer, amb, "movimentos", lote["iniciado_em"].timestamp(), True,
                http_status=200, linhas=linhas, medicoes=g.get("medicoes"),
                itens=g.get("dimensoes"), data_medicao=g.get("ultima_medicao"), por=quem,
                erro=" ".join(avisos) or None)
    return 200, {"ok": True, "customer": customer, "ambiente": amb, "lote_id": lote["id"],
                 **resumo}


# ── rotas do perfil ────────────────────────────────────────────────────────
def _guarda_mov(customer, escrita=False):
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    if escrita and effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de alterar a coleta.")
    return None


@app.get("/api/monitmov/<customer>/perfil-coleta")
def api_monitmov_perfil(customer):
    """Tudo o que a tela do 🧩 Perfil precisa: perfil, blocos (com SQL, para
    editar), as duas bases, a cobertura das análises com cenário e os últimos
    lotes. Segredo nenhum sai daqui."""
    if (g := _guarda_mov(customer)):
        return g
    perfil, blocos = _mov_blocos(customer, so_ativos=False)
    ambs = q("""select ambiente, url_rest, environment, banco, sufixo, empresa, filial, ativo,
                       (token_enc is not null) as tem_token
                  from cockpit.protheus_ambientes where customer=%s order by ambiente""",
             (customer,))
    cen = q("""select analise, count(*) as cenarios, count(*) filter (where esperado) as esperados
                 from cockpit.monitmov_cenarios where customer=%s group by analise
                order by analise""", (customer,))
    ativas = {a for b in blocos if b.get("ativo") for a in b["analises"]}
    for c in cen:
        c["medida"] = (c["analise"] or "").upper() in ativas
        c["no_catalogo"] = (c["analise"] or "").upper() in MOV_CATALOGO
    lotes = q("""select id, ambiente, iniciado_em, fechado_em, status, disparado_por, resumo
                   from cockpit.monitmov_lotes where customer=%s
                  order by iniciado_em desc limit 8""", (customer,))
    return _json({"ok": True, "customer": customer, "perfil": perfil, "blocos": blocos,
                  "ambientes": ambs, "cenarios": cen, "lotes": lotes,
                  "catalogo": list(MOV_CATALOGO), "janela": _mov_janela(perfil)[2]})


@app.post("/api/monitmov/<customer>/perfil-coleta")
def api_monitmov_perfil_salvar(customer):
    if (g := _guarda_mov(customer, escrita=True)):
        return g
    b = request.get_json(silent=True) or {}
    agenda = (b.get("agenda") or "off").strip().lower()
    if agenda not in MOV_AGENDAS:
        return _err(400, "Agenda inválida — off, diaria ou semanal.")
    agamb = (b.get("agenda_ambientes") or "*").strip().lower()
    if agamb not in ("*",) + AMBIENTES:
        return _err(400, "Bases da agenda: *, producao ou teste.")
    try:
        janela = max(0, min(int(b.get("janela_dias") or 0), 3650))
    except (TypeError, ValueError):
        return _err(400, "Janela em dias precisa ser um número (0 = base inteira).")
    execute("""insert into cockpit.monitmov_perfil
                 (customer, usar_script_salvo, janela_dias, agenda, agenda_ambientes,
                  updated_by, updated_at)
               values (%s,%s,%s,%s,%s,%s, now())
               on conflict (customer) do update set
                 usar_script_salvo=excluded.usar_script_salvo, janela_dias=excluded.janela_dias,
                 agenda=excluded.agenda, agenda_ambientes=excluded.agenda_ambientes,
                 updated_by=excluded.updated_by, updated_at=now()""",
            (customer, b.get("usar_script_salvo") is not False, janela, agenda, agamb,
             current_user()))
    return _json({"ok": True, "perfil": _mov_perfil(customer)})


@app.post("/api/monitmov/<customer>/blocos")
def api_monitmov_bloco_salvar(customer):
    """Cria (sem id) ou altera (com id) um bloco do perfil."""
    if (g := _guarda_mov(customer, escrita=True)):
        return g
    b = request.get_json(silent=True) or {}
    nome = (b.get("nome") or "").strip()[:80]
    sql = (b.get("sql") or "").strip()
    if not nome:
        return _err(400, "Dê um nome ao bloco.")
    if not re.search(r"\bselect\b", sql, re.I):
        return _err(400, "O bloco precisa conter um SELECT.")
    # A trava de escrita do /fase, menos o DBMS_: a contagem blindada (DBMS_XMLGEN)
    # é leitura e a base aceita — o script salvo da Olim roda assim desde 09/2026.
    if (m := _fase_sql_erro(_sql_execucao(sql),
                                  tuple(x for x in FASE_PROIBIDO if x != "DBMS_"))):
        return _err(400, m)
    amb = (b.get("ambientes") or "*").strip().lower()
    if amb not in ("*",) + AMBIENTES:
        return _err(400, "Bases: *, producao ou teste.")
    dialeto = (b.get("dialeto") or "").strip().lower() or None
    if dialeto and dialeto not in BANCOS:
        return _err(400, "Dialeto: oracle, mssql ou postgres.")
    if dialeto == "oracle":
        sql = re.sub(r"(\s*;)+\s*$", "", sql)
    origem = "catalogo" if (b.get("origem") == "catalogo") else "custom"
    catalogo = (b.get("catalogo") or "").strip().upper() or None
    analises = [a.strip().upper() for a in (b.get("analises") or []) if a and a.strip()] \
        or _mov_analises_sql(sql)
    if not analises:
        return _err(400, "Não achei nenhuma análise no bloco ('XXX_YYY' AS ANALISE). "
                         "Informe as análises que ele mede.")
    campos = (nome, origem, catalogo, amb, dialeto, sql, b.get("ativo") is not False,
              int(b.get("ordem") or 100), analises, current_user())
    try:
        if b.get("id"):
            row = q("""update cockpit.monitmov_blocos set nome=%s, origem=%s, catalogo=%s,
                          ambientes=%s, dialeto=%s, sql=%s, ativo=%s, ordem=%s, analises=%s,
                          updated_by=%s, updated_at=now()
                        where id=%s and customer=%s returning id""",
                    campos + (int(b["id"]), customer), one=True)
            if not row:
                return _err(404, "Bloco não encontrado neste cliente.")
        else:
            row = q("""insert into cockpit.monitmov_blocos
                         (nome, origem, catalogo, ambientes, dialeto, sql, ativo, ordem,
                          analises, updated_by, customer)
                       values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                    campos + (customer,), one=True)
    except psycopg2.IntegrityError:
        return _err(409, f"Já existe um bloco chamado '{nome}' neste cliente.")
    return _json({"ok": True, "id": str(row["id"]), "analises": analises})


@app.delete("/api/monitmov/<customer>/blocos/<int:bid>")
def api_monitmov_bloco_remover(customer, bid):
    if (g := _guarda_mov(customer, escrita=True)):
        return g
    execute("delete from cockpit.monitmov_blocos where id=%s and customer=%s", (bid, customer))
    return _json({"ok": True, "removido": bid})


@app.post("/api/monitmov/<customer>/lote")
def api_monitmov_lote_abrir(customer):
    """Abre o lote de UMA base. O navegador roda os blocos um a um e fecha."""
    if (g := _guarda_mov(customer, escrita=True)):
        return g
    amb = _amb_path(request.args.get("ambiente"))
    if not amb:
        return _err(400, "Ambiente inválido — use 'producao' ou 'teste'.")
    lote, erro = _mov_lote_abre(customer, amb, current_user())
    if erro:
        return _err(409, erro)
    return _json({"ok": True, "lote_id": lote["id"], "ambiente": amb,
                  "janela": lote.get("janela"), "blocos": lote["blocos"],
                  "resultados": lote["resultados"]})


@app.post("/api/monitmov/<customer>/lote/<int:lote_id>/bloco/<bloco_id>")
def api_monitmov_lote_bloco(customer, lote_id, bloco_id):
    if (g := _guarda_mov(customer, escrita=True)):
        return g
    lote = _mov_lote(lote_id, customer)
    if not lote:
        return _err(404, "Lote não encontrado neste cliente.")
    res = _mov_lote_bloco(lote, bloco_id)
    # O CSV fica no lote; a tela só precisa do resumo.
    return _json({"bloco": bloco_id, **{k: v for k, v in res.items() if k != "csv"}})


@app.post("/api/monitmov/<customer>/lote/<int:lote_id>/fechar")
def api_monitmov_lote_fechar(customer, lote_id):
    if (g := _guarda_mov(customer, escrita=True)):
        return g
    lote = _mov_lote(lote_id, customer)
    if not lote:
        return _err(404, "Lote não encontrado neste cliente.")
    if not q("select 1 from cockpit.clientes where customer=%s", (customer,), one=True):
        return _err(409, f"Cliente {customer} não cadastrado em cockpit.clientes.")
    st, corpo = _mov_lote_fecha(lote, forcar=request.args.get("forcar") == "1",
                                parcial=request.args.get("parcial") == "1",
                                quem=current_user())
    return _json(corpo, st)


# ── cron: coleta agendada ────────────────────────────────────────────────────
def _mov_cron_proximo(customer=None, ambiente=None):
    """Próxima base a coletar: primeiro um lote do cron que ficou aberto (o
    orçamento acabou no meio); depois a base agendada há mais tempo sem coleta.
    customer= força (teste manual): ignora agenda e espera."""
    filtro, par = "", []
    if customer:
        filtro += " and l.customer=%s"
        par.append(customer)
    if ambiente:
        filtro += " and l.ambiente=%s"
        par.append(ambiente)
    aberto = q(f"""select l.* from cockpit.monitmov_lotes l
                   where l.status='aberto' and l.disparado_por='cron'
                     and l.iniciado_em > now() - interval '{MOV_CRON_ESPERA_H} hours' {filtro}
                   order by l.iniciado_em limit 1""", tuple(par), one=True)
    if aberto:
        return {"lote": aberto, "customer": aberto["customer"], "ambiente": aberto["ambiente"]}

    if customer:
        cands = q("""select a.customer, a.ambiente from cockpit.protheus_ambientes a
                      where a.customer=%s and a.ativo and a.token_enc is not null
                        and (%s::text is null or a.ambiente=%s)
                      order by a.ambiente""", (customer, ambiente, ambiente))
        return {"customer": cands[0]["customer"], "ambiente": cands[0]["ambiente"]} if cands else None

    cands = q(f"""
        select a.customer, a.ambiente, p.agenda,
               (select max(l.fechado_em) from cockpit.monitmov_lotes l
                 where l.customer=a.customer and l.ambiente=a.ambiente
                   and l.status='gravado') as ult_ok,
               (select max(l.iniciado_em) from cockpit.monitmov_lotes l
                 where l.customer=a.customer and l.ambiente=a.ambiente
                   and l.disparado_por='cron') as ult_cron
          from cockpit.monitmov_perfil p
          join cockpit.protheus_ambientes a on a.customer=p.customer
         where p.agenda in ('diaria','semanal') and a.ativo and a.token_enc is not null
           and p.agenda_ambientes in ('*', a.ambiente)
         order by 4 nulls first""")
    agora = datetime.now(timezone.utc)
    for c in cands:
        horas = MOV_AGENDA_HORAS[c["agenda"]]
        if c["ult_ok"] and (agora - c["ult_ok"]).total_seconds() < horas * 3600:
            continue
        if c["ult_cron"] and (agora - c["ult_cron"]).total_seconds() < MOV_CRON_ESPERA_H * 3600:
            continue
        return {"customer": c["customer"], "ambiente": c["ambiente"]}
    return None


def _mov_cron_executa(alvo, ini):
    """Roda o que couber no orçamento. Lote que não terminou fica aberto e a
    próxima chamada do cron retoma de onde parou."""
    lote = alvo.get("lote")
    if not lote:
        lote, erro = _mov_lote_abre(alvo["customer"], alvo["ambiente"], "cron")
        if erro:
            _log_coleta(alvo["customer"], alvo["ambiente"], "movimentos", time.time(), False,
                        erro=f"[agenda] {erro}", por="cron")
            return {**alvo, "ok": False, "erro": erro, "concluido": True}
    feitos = []
    for p in lote["blocos"]:
        if p["id"] in (lote["resultados"] or {}):
            continue
        resta = MOV_CRON_ORCAMENTO_S - (time.time() - ini)
        if resta < MOV_CRON_FOLGA_S:
            return {**alvo, "lote_id": lote["id"], "ok": True, "concluido": False,
                    "rodados": feitos, "retoma": True}
        r = _mov_lote_bloco(lote, p["id"], timeout=resta - 4)
        feitos.append({"bloco": p["nome"], "ok": r.get("ok"), "erro": r.get("erro")})
        lote = _mov_lote(lote["id"])
    st, corpo = _mov_lote_fecha(lote, quem="cron")
    if st != 200:
        execute("""update cockpit.monitmov_lotes set status=%s, fechado_em=now(),
                         resumo=%s::jsonb where id=%s and status='aberto'""",
                ("recusado" if corpo.get("recusa") else "falhou",
                 json.dumps(corpo, default=str), lote["id"]))
    if st != 200 and not corpo.get("recusa"):
        _log_coleta(lote["customer"], lote["ambiente"], "movimentos",
                    lote["iniciado_em"].timestamp(), False, por="cron",
                    erro="[agenda] " + (corpo.get("error") or "falhou") + " " +
                         "; ".join(f"{f['nome']}: {f.get('erro')}" for f in corpo.get("falhos") or []))
    return {**alvo, "lote_id": lote["id"], "ok": st == 200, "concluido": True,
            "rodados": feitos, "resultado": {k: v for k, v in corpo.items() if k != "dimensoes"}}


@app.route("/api/cron/coleta-movimentos", methods=["GET", "POST"])
def api_cron_coleta_movimentos():
    """pg_cron (madrugada, de 10 em 10 min): coleta as bases com agenda ligada no
    🧩 Perfil de coleta. Uma base por vez, retomando lote aberto. Não exige
    login — exige o Bearer CRON_SECRET. ?customer=&ambiente= força uma base."""
    if not _cron_autorizado():
        return _err(401, "CRON_SECRET inválido ou ausente.")
    ini = time.time()
    forca_c = (request.args.get("customer") or "").strip() or None
    forca_a = _amb_path(request.args.get("ambiente")) if request.args.get("ambiente") else None
    feitos = []
    while time.time() - ini < MOV_CRON_ORCAMENTO_S - 2 * MOV_CRON_FOLGA_S:
        alvo = _mov_cron_proximo(forca_c, forca_a)
        if not alvo:
            break
        r = _mov_cron_executa(alvo, ini)
        feitos.append(r)
        if forca_c or not r.get("concluido"):
            break
    return _json({"ok": True, "duracao_ms": int((time.time() - ini) * 1000),
                  "bases": feitos})


CEN_CAMPOS = ("analise", "dim1", "dim2", "dim3", "dim4", "descricao",
              "esperado", "etapa", "responsavel")


def _cenarios_do_txt(texto):
    """Lê o CENARIOS_MONITOR.TXT — o mesmo arquivo que vai para a \\system\\ do
    Protheus. Uma fonte, dois consumidores: o job TLPP e este painel."""
    fora = []
    for n, linha in enumerate(texto.splitlines(), 1):
        linha = linha.strip()
        if not linha or linha.startswith("#"):
            continue
        p = [c.strip() for c in linha.split(";")]
        if len(p) < 5:
            raise ValueError(f"Linha {n}: esperado ANALISE;DIM1;DIM2;DIM3;DIM4;"
                             f"DESCRICAO;ESPERADO;ETAPA;RESPONSAVEL — veio {len(p)} campo(s).")
        p += [""] * (9 - len(p))
        fora.append({
            "analise": p[0].upper(),
            "dim1": p[1] or "*", "dim2": p[2] or "*",
            "dim3": p[3] or "*", "dim4": p[4] or "*",
            "descricao": p[5] or None,
            "esperado": (p[6] or "S").strip().upper() not in ("N", "NAO", "NÃO", "0", "FALSE"),
            "etapa": p[7] or None, "responsavel": p[8] or None,
        })
    if not fora:
        raise ValueError("Nenhum cenário no arquivo (só comentários?).")
    return fora


@app.get("/api/monitmov/<customer>/cenarios")
def api_monitmov_cenarios(customer):
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    return _json({"ok": True, "customer": customer,
                  "cenarios": q("""select id, analise, dim1, dim2, dim3, dim4, descricao,
                                          esperado, etapa, responsavel, updated_by, updated_at
                                     from cockpit.monitmov_cenarios where customer=%s
                                    order by analise, descricao""", (customer,))})


@app.post("/api/monitmov/<customer>/cenarios")
def api_monitmov_cenarios_salvar(customer):
    """Substitui a lista inteira. O arquivo é a verdade — mesma regra do
    TABELAS_MONITOR.TXT: editar em dois lugares é como as listas divergem."""
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de salvar cenários.")
    if not q("select 1 from cockpit.clientes where customer=%s", (customer,), one=True):
        return _err(409, f"Cliente {customer} não cadastrado em cockpit.clientes.")
    b = request.get_json(silent=True) or {}
    if isinstance(b.get("texto"), str):
        try:
            cens = _cenarios_do_txt(b["texto"])
        except Exception as e:
            return _err(400, str(e))
    elif isinstance(b.get("cenarios"), list):
        cens = [{k: c.get(k) for k in CEN_CAMPOS} for c in b["cenarios"]]
    else:
        return _err(400, "Envie o conteúdo do CENARIOS_MONITOR.TXT em 'texto' "
                         "ou a lista em 'cenarios'.")
    execute("delete from cockpit.monitmov_cenarios where customer=%s", (customer,))
    gravados = 0
    for c in cens:
        if not (c.get("analise") or "").strip():
            continue
        execute("""insert into cockpit.monitmov_cenarios
                     (customer, analise, dim1, dim2, dim3, dim4, descricao,
                      esperado, etapa, responsavel, updated_by, updated_at)
                   values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, now())
                   on conflict (customer, analise, dim1, dim2, dim3, dim4)
                   do update set descricao=excluded.descricao,
                                 esperado=excluded.esperado, etapa=excluded.etapa,
                                 responsavel=excluded.responsavel,
                                 updated_by=excluded.updated_by, updated_at=now()""",
                (customer, (c["analise"] or "").strip().upper(),
                 (c.get("dim1") or "*").strip(), (c.get("dim2") or "*").strip(),
                 (c.get("dim3") or "*").strip(), (c.get("dim4") or "*").strip(),
                 c.get("descricao"), bool(c.get("esperado", True)),
                 c.get("etapa"), c.get("responsavel"), current_user()))
        gravados += 1
    return _json({"ok": True, "customer": customer, "cenarios": gravados})


@app.delete("/api/monitmov/<customer>/cenarios")
def api_monitmov_cenarios_remover(customer):
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de remover cenários.")
    execute("delete from cockpit.monitmov_cenarios where customer=%s", (customer,))
    return _json({"ok": True, "customer": customer, "removidos": True})


# ── GAPs (aba "GAPs") ───────────────────────────────────────────────────────
# GAP = ticket com a tag EXATA "GAP" em cockpit.ticket_tags. Existe também o
# campo tipo_atividade='GAP', que quase coincide (630 nos dois, 15 só em cada) —
# a tag é a fonte da verdade aqui, por decisão de 11/08/2026.
DECISOES = ("aprovar", "segunda_fase", "contorno", "entendimento_projeto",
            "recusar", "pendente")

SQL_GAPS = """
  select t.uuid_ticket, t.raw->>'id' as id, t.titulo, t.status_tasks,
         t.status_temporario, t.etapa_gap, t.classificacao_gap, t.produto,
         t.competencia, t.projeto, t.prioridade, t.time_estimate, t.aging_dias,
         t.due_date, t.atrasado, t.bloqueado, t.user_assigned,
         u.nome as responsavel_nome, t.assigned_customer, t.observador,
         t.ult_ocorr_texto, t.ult_ocorr_data, t.ult_ocorr_autor, t.updated_at,
         d.decisao, d.estimativa as decisao_estimativa, d.observacao as decisao_obs,
         d.decided_by, d.decided_at,
         (a.uuid_ticket is not null) as tem_alinhamento,
         coalesce((select array_agg(g2.raw_tag order by g2.raw_tag)
                     from cockpit.ticket_tags g2
                    where g2.uuid_ticket = t.uuid_ticket
                      and g2.raw_tag <> 'GAP'), '{}') as tags
    from cockpit.tickets t
    join cockpit.ticket_tags g
      on g.uuid_ticket = t.uuid_ticket and g.raw_tag = 'GAP'
    left join cockpit.usuarios u on u.codigo = t.user_assigned
    left join cockpit.decisoes d on d.uuid_ticket = t.uuid_ticket
    left join cockpit.gap_alinhamentos a on a.uuid_ticket = t.uuid_ticket
   where t.customer = %s
   order by t.time_estimate desc nulls last, t.titulo
"""


def _customer_do_ticket(uuid):
    r = q("select customer from cockpit.tickets where uuid_ticket=%s", (uuid,), one=True)
    return r["customer"] if r else None


# ── TAREFAS — a mesma leitura dos GAPs, sem a tag GAP obrigatória ───────────
# A aba GAPs existe para decidir escopo, então parte de uma tag só. Esta aqui é
# de garimpo: o recorte é o que o usuário marcar. Duas diferenças que importam:
#   1. sem o `join ... raw_tag = 'GAP'`, entra TODO ticket do cliente;
#   2. o array de tags NÃO exclui 'GAP' — aqui ela é uma tag como outra qualquer
#      e precisa aparecer para poder ser marcada no filtro.
# `eh_gap` vem junto para a lista poder marcar quais já são GAP sem uma segunda
# consulta.
SQL_TAREFAS = """
  select t.uuid_ticket, t.raw->>'id' as id, t.titulo, t.status_tasks,
         t.status_temporario, t.etapa_gap, t.classificacao_gap, t.produto,
         t.competencia, t.projeto, t.prioridade, t.time_estimate, t.aging_dias,
         t.due_date, t.atrasado, t.bloqueado, t.user_assigned,
         u.nome as responsavel_nome, t.assigned_customer, t.observador,
         t.ult_ocorr_texto, t.ult_ocorr_data, t.ult_ocorr_autor, t.updated_at,
         d.decisao, d.estimativa as decisao_estimativa, d.observacao as decisao_obs,
         d.decided_by, d.decided_at,
         (a.uuid_ticket is not null) as tem_alinhamento,
         exists (select 1 from cockpit.ticket_tags g3
                  where g3.uuid_ticket = t.uuid_ticket and g3.raw_tag = 'GAP') as eh_gap,
         coalesce((select array_agg(g2.raw_tag order by g2.raw_tag)
                     from cockpit.ticket_tags g2
                    where g2.uuid_ticket = t.uuid_ticket), '{}') as tags
    from cockpit.tickets t
    left join cockpit.usuarios u on u.codigo = t.user_assigned
    left join cockpit.decisoes d on d.uuid_ticket = t.uuid_ticket
    left join cockpit.gap_alinhamentos a on a.uuid_ticket = t.uuid_ticket
   where t.customer = %s
   order by t.time_estimate desc nulls last, t.titulo
"""


@app.get("/api/tarefas/<customer>")
def api_tarefas(customer):
    """Todos os tickets do cliente. O detalhe continua em /api/gaps/ticket/<uuid>:
    aquela rota autoriza pelo cliente DONO do ticket e nunca exigiu a tag GAP,
    então serve para qualquer tarefa sem rota nova."""
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "tarefas")):
        return d
    itens = q(SQL_TAREFAS, (customer,))
    horas = sum(float(t["time_estimate"] or 0) for t in itens)
    return _json({"ok": True, "customer": customer, "total": len(itens),
                  "horas_estimadas": horas,
                  "gaps": sum(1 for t in itens if t["eh_gap"]),
                  "tarefas": itens})


def _guarda_ticket(uuid):
    """Autoriza pelo cliente DONO do ticket — nunca pelo que o front mandou."""
    cust = _customer_do_ticket(uuid)
    if not cust:
        return _err(404, "GAP não encontrado."), None
    return deny_aba(cust, "gaps", "tarefas"), cust


@app.get("/api/gaps/<customer>")
def api_gaps(customer):
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "gaps")):
        return d
    gaps = q(SQL_GAPS, (customer,))
    horas = sum(float(g["time_estimate"] or 0) for g in gaps)
    return _json({"ok": True, "customer": customer, "total": len(gaps),
                  "horas_estimadas": horas, "gaps": gaps})


@app.get("/api/gaps/ticket/<uuid>")
def api_gap_detalhe(uuid):
    if (r := require_auth()):
        return r
    negado, _ = _guarda_ticket(uuid)
    if negado:
        return negado
    t = q("""select t.uuid_ticket, t.raw->>'id' as id, t.titulo, t.descricao, t.cliente,
                    t.status_tasks, t.etapa_gap, t.classificacao_gap, t.produto,
                    t.competencia, t.time_estimate, t.due_date, t.aging_dias,
                    t.user_assigned, u.nome as responsavel_nome, t.assigned_customer,
                    t.observador, t.updated_at, t.synced_at
               from cockpit.tickets t
               left join cockpit.usuarios u on u.codigo = t.user_assigned
              where t.uuid_ticket = %s""", (uuid,), one=True)
    tags = q("""select raw_tag, dimensao, valor from cockpit.ticket_tags
                 where uuid_ticket=%s order by dimensao_idx nulls last, raw_tag""", (uuid,))
    ocorr = q("""select uuid_history, tipo, details, autor, occurred_at
                   from cockpit.ocorrencias where uuid_ticket=%s
                  order by occurred_at desc nulls last limit 30""", (uuid,))
    dec = q("select * from cockpit.decisoes where uuid_ticket=%s", (uuid,), one=True)
    ali = q("select * from cockpit.gap_alinhamentos where uuid_ticket=%s", (uuid,), one=True)
    return _json({"ok": True, "ticket": t, "tags": tags, "ocorrencias": ocorr,
                  "decisao": dec, "alinhamento": ali})


@app.post("/api/gaps/ticket/<uuid>/decisao")
def api_gap_decisao(uuid):
    """Grava a decisão LOCAL (cockpit.decisoes). Não toca no Tasks SC."""
    if (r := require_interno()):
        return r
    negado, _ = _guarda_ticket(uuid)
    if negado:
        return negado
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de decidir.")
    b = request.get_json(silent=True) or {}
    decisao = (b.get("decisao") or "pendente").strip()
    if decisao not in DECISOES:
        return _err(400, f"Decisão inválida: {decisao}")
    est = b.get("estimativa")
    est = float(est) if est not in (None, "") else None
    execute("""insert into cockpit.decisoes
                 (uuid_ticket, decisao, estimativa, observacao, classe,
                  decided_by, decided_at, updated_at)
               values (%s,%s,%s,%s,%s,%s, now(), now())
               on conflict (uuid_ticket) do update set
                 decisao=excluded.decisao, estimativa=excluded.estimativa,
                 observacao=excluded.observacao, classe=excluded.classe,
                 decided_by=excluded.decided_by, decided_at=now(), updated_at=now()""",
            (uuid, decisao, est, b.get("observacao"), b.get("classe"), current_user()))
    return _json({"ok": True, "uuid_ticket": uuid, "decisao": decisao})


@app.post("/api/gaps/ticket/<uuid>/alinhamento")
def api_gap_alinhamento(uuid):
    """Alinhamento comercial do GAP. ATENÇÃO: argumentacao_interna é INTERNA —
    não expor ao cliente em e-mail nem em painel compartilhado."""
    if (r := require_interno()):
        return r
    negado, cust = _guarda_ticket(uuid)
    if negado:
        return negado
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de gravar.")
    b = request.get_json(silent=True) or {}
    tid = q("select raw->>'id' as id from cockpit.tickets where uuid_ticket=%s",
            (uuid,), one=True)
    execute("""insert into cockpit.gap_alinhamentos
                 (uuid_ticket, task_id, customer, questionamento_cliente,
                  argumentacao_interna, alinhamento_reuniao, retorno_cliente,
                  created_by, updated_by, updated_at)
               values (%s,%s,%s,%s,%s,%s,%s,%s,%s, now())
               on conflict (uuid_ticket) do update set
                 questionamento_cliente=excluded.questionamento_cliente,
                 argumentacao_interna=excluded.argumentacao_interna,
                 alinhamento_reuniao=excluded.alinhamento_reuniao,
                 retorno_cliente=excluded.retorno_cliente,
                 updated_by=excluded.updated_by, updated_at=now()""",
            (uuid, (tid or {}).get("id"), cust, b.get("questionamento_cliente"),
             b.get("argumentacao_interna"), b.get("alinhamento_reuniao"),
             b.get("retorno_cliente"), current_user(), current_user()))
    return _json({"ok": True, "uuid_ticket": uuid})


# ── Gmail: rascunho por IMAP APPEND ─────────────────────────────────────────
# A App Password fica cifrada (Fernet) em cockpit.gmail_credenciais, com a chave
# derivada do SESSION_SECRET da Vercel — trocar o SESSION_SECRET invalida todas
# as credenciais salvas, e cada usuário só precisa salvar de novo pela própria
# tela. A senha NUNCA volta para o front.
IMAP_HOST = "imap.gmail.com"


def _fernet():
    from cryptography.fernet import Fernet
    if SESSION_SECRET == "dev-insecure-secret":
        raise RuntimeError("SESSION_SECRET não configurado — não dá para cifrar a senha.")
    chave = base64.urlsafe_b64encode(hashlib.sha256(SESSION_SECRET.encode()).digest())
    return Fernet(chave)


def _imap_login(gmail, senha):
    m = imaplib.IMAP4_SSL(IMAP_HOST, timeout=25)
    m.login(gmail, senha)
    return m


def _pasta_rascunhos(m):
    """O nome da pasta muda com o idioma da conta ([Gmail]/Drafts, /Rascunhos…).
    Acha pela flag \\Drafts, que é estável."""
    ok, linhas = m.list()
    if ok == "OK":
        for l in linhas:
            txt = l.decode("utf-8", "replace") if isinstance(l, bytes) else str(l)
            if "\\Drafts" in txt:
                return '"' + txt.split(' "/" ')[-1].strip().strip('"') + '"'
    return '"[Gmail]/Drafts"'


def _cred_gmail(usuario):
    row = q("select gmail_email, senha_cif from cockpit.gmail_credenciais where usuario=%s",
            (usuario,), one=True)
    if not row:
        return None, None
    try:
        return row["gmail_email"], _fernet().decrypt(row["senha_cif"].encode()).decode()
    except Exception:
        return row["gmail_email"], None      # cifrada com outro SESSION_SECRET


@app.get("/api/gmail/cred")
def api_gmail_cred_get():
    if (r := require_auth()):
        return r
    gmail, senha = _cred_gmail(current_user())
    return _json({"ok": True, "configurado": bool(gmail and senha), "gmail_email": gmail,
                  "precisa_resalvar": bool(gmail and not senha)})


@app.post("/api/gmail/cred")
def api_gmail_cred_set():
    """Valida a App Password fazendo login IMAP de verdade antes de gravar."""
    if (r := require_auth()):
        return r
    b = request.get_json(silent=True) or {}
    gmail = (b.get("gmail_email") or "").strip().lower()
    senha = (b.get("app_password") or "").replace(" ", "")
    if not gmail or not senha:
        return _err(400, "Informe o e-mail do Gmail e a App Password.")
    try:
        m = _imap_login(gmail, senha)
        m.logout()
    except Exception as e:
        return _err(400, f"O Gmail recusou a credencial: {e}")
    execute("""insert into cockpit.gmail_credenciais
                 (usuario, gmail_email, senha_cif, validado_em, updated_at)
               values (%s,%s,%s, now(), now())
               on conflict (usuario) do update set
                 gmail_email=excluded.gmail_email, senha_cif=excluded.senha_cif,
                 validado_em=now(), updated_at=now()""",
            (current_user(), gmail, _fernet().encrypt(senha.encode()).decode()))
    _espelha_edge(current_user(), gmail, senha)
    return _json({"ok": True, "gmail_email": gmail})


# ── Ponte p/ a edge gmail-digitro (leitura da label Digitro) — 26/10/2026 ───
# A edge (Supabase) não enxerga o SESSION_SECRET (Sensitive na Vercel). Então,
# só para as contas de cockpit.gmail_digitro_contas, a MESMA senha de app salva
# em Minha conta é espelhada em gmail_credenciais.senha_cif_edge, cifrada com
# sha256(totvs.app_secrets.gmail_edge_key). Um trigger no banco zera o espelho
# se outro app trocar a senha; /api/cron/gmail-edge-sync refaz (pg_cron).
def _fernet_edge():
    from cryptography.fernet import Fernet
    row = q("select value from totvs.app_secrets where name='gmail_edge_key'", one=True)
    if not row or not (row.get("value") or "").strip():
        return None
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(row["value"].strip().encode()).digest()))


def _digitro_autorizado(gmail):
    return bool(q("select 1 from cockpit.gmail_digitro_contas where email=%s and ativo",
                  ((gmail or "").strip().lower(),), one=True))


def _espelha_edge(usuario, gmail, senha):
    """Best effort: nunca derruba o salvar de Minha conta."""
    try:
        if not _digitro_autorizado(gmail):
            return False
        f = _fernet_edge()
        if not f:
            return False
        execute("update cockpit.gmail_credenciais set senha_cif_edge=%s where usuario=%s",
                (f.encrypt(senha.encode()).decode(), usuario))
        return True
    except Exception as e:
        print(f"[gmail-edge] espelho não gravado: {type(e).__name__}")
        return False


@app.route("/api/cron/gmail-edge-sync", methods=["GET", "POST"])
def api_cron_gmail_edge_sync():
    """Backfill/refresh do espelho da edge gmail-digitro. Exige o Bearer CRON_SECRET.
    Só contas da allowlist; idempotente; nunca devolve senha."""
    if not _cron_autorizado():
        return _err(401, "CRON_SECRET inválido ou ausente.")
    f = _fernet_edge()
    if not f:
        return _err(500, "gmail_edge_key ausente em totvs.app_secrets.")
    rows = q("""select gc.usuario, gc.gmail_email, gc.senha_cif
                  from cockpit.gmail_credenciais gc
                  join cockpit.gmail_digitro_contas dc
                    on dc.email = lower(gc.gmail_email) and dc.ativo
                 where gc.senha_cif_edge is null""")
    feitas, falhas = [], []
    for r in rows:
        try:
            senha = _fernet().decrypt(r["senha_cif"].encode()).decode()
            execute("""update cockpit.gmail_credenciais set senha_cif_edge=%s
                        where usuario=%s and senha_cif=%s""",
                    (f.encrypt(senha.encode()).decode(), r["usuario"], r["senha_cif"]))
            feitas.append(r["gmail_email"])
        except Exception as e:
            falhas.append({"gmail_email": r["gmail_email"], "erro": type(e).__name__})
    return _json({"ok": True, "espelhadas": feitas, "falhas": falhas})


@app.delete("/api/gmail/cred")
def api_gmail_cred_del():
    if (r := require_auth()):
        return r
    execute("delete from cockpit.gmail_credenciais where usuario=%s", (current_user(),))
    return _json({"ok": True})


# ── MINHA CONTA — credencial do Tasks SC POR USUÁRIO (15/10/2026) ───────────
# Escrita no Tasks SC sai SEMPRE em nome de quem está logado, nunca da conta de
# serviço (TASKS_USERNAME fica só para leitura/sync). Cada usuário cadastra a
# própria credencial do AD em "👤 Minha conta"; o admin NUNCA digita senha de
# ninguém — em Acessos ele só vê se a pessoa já cadastrou.
#
# MESMA TABELA E MESMO FORMATO do cockpit-unico-tsc (src/lib/tasks-sc/crypto.ts
# e user-auth.ts): cockpit.credenciais_tasks, senha_enc = base64(iv||tag||ct)
# AES-256-GCM, AAD = e-mail em minúsculas, chave TASKS_CRED_KEY. Quem cadastra
# num app já está cadastrado no outro — DESDE QUE a TASKS_CRED_KEY da Vercel
# seja a MESMA nos dois projetos. Chaves diferentes = "invalida" do outro lado.
_LIXO_CRED = re.compile(r"[\r\n\t\u200b-\u200d\ufeff]")


def _tasks_cred_key():
    b = base64.b64decode(os.environ.get("TASKS_CRED_KEY", "") or "")
    if len(b) != 32:
        raise RuntimeError("TASKS_CRED_KEY ausente ou inválida na Vercel (copie a do "
                           "cockpit-unico-tsc; 32 bytes em base64).")
    return b


def _cifra_tasks(senha, email):
    iv = os.urandom(12)
    sel = AESGCM(_tasks_cred_key()).encrypt(iv, senha.encode(), email.encode())  # ct||tag
    return base64.b64encode(iv + sel[-16:] + sel[:-16]).decode()


def _decifra_tasks(blob, email):
    raw = base64.b64decode(blob)
    iv, tag, ct = raw[:12], raw[12:28], raw[28:]
    return AESGCM(_tasks_cred_key()).decrypt(iv, ct + tag, email.encode()).decode()


def _oauth_tasks(username, senha):
    """Password grant no Tasks SC. Devolve (token, expires_in) ou levanta com
    .status. Sucesso vem 201, não 200 — aceitar os dois."""
    r = requests.post(f"{TASKS_BASE}/api/oauth2/v1/token",
                      data={"grant_type": "password", "username": username,
                            "password": senha},
                      headers={"Content-Type": "application/x-www-form-urlencoded"},
                      timeout=30)
    if r.status_code not in (200, 201):
        e = RuntimeError(f"Tasks SC recusou o login (HTTP {r.status_code}).")
        e.status = r.status_code
        raise e
    d = r.json()
    return d["access_token"], int(d.get("expires_in", 3600))


def _usuario_ad(dominio, usuario):
    return f"{dominio}\\{usuario}" if dominio else usuario


_tok_usuario = {}   # email -> {"t": token, "exp": epoch}


class SemCredencialTasks(Exception):
    """Sem credencial válida do usuário logado — vira 428 para o front abrir
    'Minha conta' em vez de gravar com outra conta."""


def token_tasks_usuario(email=None, force=False):
    """Token OAuth do USUÁRIO LOGADO para ESCRITAS no Tasks SC. Nunca cai na
    conta de serviço: sem credencial válida, levanta SemCredencialTasks."""
    email = (email or current_user() or "").strip().lower()
    agora = time.time()
    c = _tok_usuario.get(email)
    if not force and c and c["exp"] - 120 > agora:
        return c["t"]
    row = q("""select ad_domain, ad_username, senha_enc from cockpit.credenciais_tasks
                where email=%s""", (email,), one=True)
    if not row:
        raise SemCredencialTasks("Cadastre sua credencial do Tasks SC em 👤 Minha conta.")
    try:
        senha = _decifra_tasks(row["senha_enc"], email)
    except Exception:
        raise SemCredencialTasks("Sua credencial do Tasks SC foi gravada com outra chave. "
                                 "Salve de novo em 👤 Minha conta.")
    try:
        tok, exp = _oauth_tasks(_usuario_ad(row["ad_domain"], row["ad_username"]), senha)
    except Exception as e:
        if getattr(e, "status", None) in (400, 401):
            execute("""update cockpit.credenciais_tasks set status='invalida',
                         atualizada_em=now() where email=%s""", (email,))
            _tok_usuario.pop(email, None)
            raise SemCredencialTasks("O Tasks SC recusou sua senha (trocada ou expirada). "
                                     "Atualize em 👤 Minha conta.")
        raise
    _tok_usuario[email] = {"t": tok, "exp": agora + exp}
    execute("""update cockpit.credenciais_tasks set status='valida', validada_em=now(),
                 atualizada_em=now() where email=%s""", (email,))
    return tok


@app.errorhandler(SemCredencialTasks)
def _sem_cred_tasks(e):
    return _json({"ok": False, "error": str(e), "precisa_credencial": "tasks"}, 428)


@app.get("/api/conta")
def api_conta():
    """Status das duas credenciais do usuário logado. Senha nunca volta."""
    if (r := require_auth()):
        return r
    eu = current_user()
    t = q("""select ad_domain, ad_username, status, validada_em
               from cockpit.credenciais_tasks where email=%s""", (eu.strip().lower(),), one=True)
    gmail, senha = _cred_gmail(eu)       # gmail_credenciais usa o e-mail como veio do login
    return _json({"ok": True, "email": eu,
                  "tasks": {"configurada": bool(t), "status": t and t["status"],
                            "ad_domain": t and t["ad_domain"],
                            "ad_username": t and t["ad_username"],
                            "validada_em": t and t["validada_em"],
                            "chave_ok": bool(os.environ.get("TASKS_CRED_KEY"))},
                  "email_caixa": {"configurada": bool(gmail and senha),
                                  "gmail_email": gmail,
                                  "precisa_resalvar": bool(gmail and not senha)}})


@app.post("/api/conta/tasks")
def api_conta_tasks_set():
    """Testa o login no Tasks SC de verdade ANTES de gravar: só entra o que
    autentica. Grava no formato do cockpit (vale nos dois apps)."""
    if (r := require_auth()):
        return r
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de mexer na sua conta.")
    b = request.get_json(silent=True) or {}
    dominio = _LIXO_CRED.sub("", b.get("ad_domain") or "").strip()
    usuario = _LIXO_CRED.sub("", b.get("ad_username") or "").strip()
    senha = _LIXO_CRED.sub("", b.get("senha") or "")
    if "\\" in usuario and not dominio:            # colou "actvs\\fulano" num campo só
        dominio, usuario = usuario.split("\\", 1)
    if not usuario or not senha:
        return _err(400, "Informe usuário e senha do Tasks SC.")
    try:
        _tasks_cred_key()
    except RuntimeError as e:
        return _err(500, str(e))
    try:
        _oauth_tasks(_usuario_ad(dominio, usuario), senha)
    except Exception as e:
        if getattr(e, "status", None) in (400, 401):
            return _err(400, "O Tasks SC recusou a credencial. Confira domínio, usuário e senha.")
        return _err(502, f"Não foi possível validar no Tasks SC agora: {e}")
    eu = current_user().strip().lower()
    execute("""insert into cockpit.credenciais_tasks
                 (email, ad_domain, ad_username, senha_enc, status, validada_em,
                  criada_em, atualizada_em)
               values (%s,%s,%s,%s,'valida', now(), now(), now())
               on conflict (email) do update set
                 ad_domain=excluded.ad_domain, ad_username=excluded.ad_username,
                 senha_enc=excluded.senha_enc, status='valida',
                 validada_em=now(), atualizada_em=now()""",
            (eu, dominio, usuario, _cifra_tasks(senha, eu)))
    _tok_usuario.pop(eu, None)
    return _json({"ok": True, "ad_domain": dominio, "ad_username": usuario})


@app.delete("/api/conta/tasks")
def api_conta_tasks_del():
    if (r := require_auth()):
        return r
    eu = current_user().strip().lower()
    execute("delete from cockpit.credenciais_tasks where email=%s", (eu,))
    _tok_usuario.pop(eu, None)
    return _json({"ok": True})


# ── GESTÃO DE GAPs (menu 🧭 Interno → GAPs) — 15/10/2026 ────────────────────
# Painel de administração dos GAPs de um cliente: fase, % concluído, datas,
# dependências, Gantt. DUAS ORIGENS, e misturar as duas é o erro a evitar:
#   Task (Tasks SC)  → progress, start_date, due_date, end_date. A Task é a
#                      verdade; o painel GRAVA LÁ (com a credencial do usuário
#                      logado, nunca a conta de serviço) e guarda cópia em
#                      cockpit.gap_plano.
#   Só Supabase      → fase (cockpit.gap_fases + histórico) e dependências.
# Leitura: o espelho totvs.tickets.payload (sync a cada 15 min). Logo após uma
# gravação o espelho ainda está velho — por isso, quando gap_plano.updated_at é
# mais novo que o synced_at do espelho, vale a cópia do painel.
# Escrita na Task: GET → merge → PUT do ticket INTEIRO (a API não tem PATCH; o
# PUT sem um campo apaga o campo). Port de buildPayload do cockpit
# (src/lib/tasks-sc/mutations.ts) — mexeu num, mexa no outro.
TASKS_API = f"{TASKS_BASE}/custom/tscst/tasks"
STATUS_TASKS = [("001", "Novo"), ("002", "Aberto"), ("003", "Agendado"),
                ("004", "Em Andamento"), ("005", "Em Validacao"), ("006", "Resolvido"),
                ("007", "Em Espera"), ("008", "Impeditivo"), ("009", "Cancelado"),
                ("010", "Em Validacao (Cliente)"), ("011", "Em Andamento (Cliente)")]

SQL_GESTAO_GAPS = """
  select t.uuid_ticket, t.raw->>'id' as id, t.titulo, t.status_tasks, t.produto,
         t.etapa_gap, t.user_assigned, u.nome as responsavel_nome,
         t.time_estimate, t.assigned_customer,
         coalesce(p.payload, t.raw) as pl, p.synced_at as espelho_em,
         g.fase_id, g.observacao, g.updated_by, g.updated_at as plano_em,
         g.progress as g_progress, g.start_date as g_start, g.due_date as g_due,
         g.end_date as g_end,
         coalesce((select array_agg(x.raw_tag order by x.raw_tag)
                     from cockpit.ticket_tags x
                    where x.uuid_ticket = t.uuid_ticket and x.raw_tag <> 'GAP'), '{}') as tags,
         coalesce((select array_agg(d.depende_de) from cockpit.gap_dependencias d
                    where d.uuid_ticket = t.uuid_ticket), '{}') as depende_de
    from cockpit.tickets t
    join cockpit.ticket_tags tg on tg.uuid_ticket = t.uuid_ticket and tg.raw_tag = 'GAP'
    left join totvs.tickets p on upper(p.uuid) = upper(t.uuid_ticket)
    left join cockpit.usuarios u on u.codigo = t.user_assigned
    left join cockpit.gap_plano g on g.uuid_ticket = t.uuid_ticket
   where t.customer = %s
"""


def _data_ou_none(v):
    v = (str(v or "")).strip()[:10]
    return v if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v) else None


def _linha_gap(r):
    pl = r.pop("pl") or {}
    if isinstance(pl, str):
        pl = json.loads(pl)
    usa_plano = bool(r["plano_em"]) and (not r["espelho_em"] or r["plano_em"] > r["espelho_em"])
    def campo(nome, copia):
        return copia if (usa_plano and copia is not None) else pl.get(nome)
    prog = campo("progress", r.pop("g_progress"))
    r["progress"] = float(prog) if prog not in (None, "") else 0
    r["start_date"] = _data_ou_none(campo("start_date", r.pop("g_start")))
    r["due_date"] = _data_ou_none(campo("due_date", r.pop("g_due")))
    r["end_date"] = _data_ou_none(campo("end_date", r.pop("g_end")))
    r["time_spent"] = float(pl.get("time_spent") or 0)
    r["open_date"] = _data_ou_none(pl.get("open_date"))
    r["status_desc"] = (pl.get("status_description") or r.get("status_tasks") or "").strip()
    r.pop("espelho_em", None)
    return r


@app.get("/api/gestao-gaps/clientes")
def api_gestao_gaps_clientes():
    if (r := require_interno()):
        return r
    return _json({"ok": True, "clientes": q("""
        select t.customer, coalesce(c.nome, max(t.cliente)) as nome, count(*) as gaps
          from cockpit.tickets t
          join cockpit.ticket_tags g on g.uuid_ticket = t.uuid_ticket and g.raw_tag = 'GAP'
          left join cockpit.clientes c on c.customer = t.customer
         group by t.customer, c.nome
         order by 2""")})


@app.get("/api/gestao-gaps/<customer>")
def api_gestao_gaps(customer):
    if (r := require_interno()):
        return r
    gaps = [_linha_gap(dict(x)) for x in q(SQL_GESTAO_GAPS, (customer,))]
    fases = q("select id, nome, ordem, pct_padrao, cor from cockpit.gap_fases "
              "where ativo order by ordem")
    usuarios = q("select codigo, nome from cockpit.usuarios "
                 "where coalesce(ativo,true) order by nome")
    return _json({"ok": True, "customer": customer, "gaps": gaps, "fases": fases,
                  "status": [{"cod": c, "nome": n} for c, n in STATUS_TASKS],
                  "usuarios": usuarios})


def _tasks_req(method, url, body=None):
    """Request no Tasks SC com o token do USUÁRIO LOGADO (renova 1x no 401)."""
    for i in range(2):
        tok = token_tasks_usuario(force=i > 0)
        r = requests.request(method, url, json=body, timeout=(8, 40),
                             headers={"Authorization": f"Bearer {tok}",
                                      "Accept": "application/json"})
        if r.status_code != 401:
            break
    if not r.ok:
        raise RuntimeError(f"Tasks SC {method} → HTTP {r.status_code}: {r.text[:300]}")
    txt = r.content.decode("utf-8", errors="replace")
    if "�" in txt:
        txt = r.content.decode("cp1252", errors="replace")
    return json.loads(txt) if txt.strip() else {}


def _s(v):
    return ("" if v is None else str(v)).strip()


def _payload_ticket(cur, tag_ids, changes):
    """Port de buildPayload (cockpit). Preserva o estado atual e aplica changes."""
    p = {
        "uuid": cur.get("uuid"), "id": cur.get("id"),
        "title": _s(cur.get("title")), "description": _s(cur.get("description")),
        "customer": cur.get("customer"),
        "status": _s(cur.get("status")) or "001",
        "status_description": _s(cur.get("status_description")),
        "service": _s(cur.get("service")),
        "service_description": _s(cur.get("service_description")),
        "user_assigned": _s(cur.get("user_assigned")),
        "assigned_customer": _s(cur.get("assigned_customer")) or None,
        "observer": [], "tags": tag_ids,
        "start_date": _s(cur.get("start_date")), "start_time": _s(cur.get("start_time")),
        "end_date": _s(cur.get("end_date")), "end_time": _s(cur.get("end_time")),
        "due_date": _s(cur.get("due_date")), "reminder_date": _s(cur.get("reminder_date")),
        "issue_totvs": _s(cur.get("issue_totvs")), "ticket_totvs": _s(cur.get("ticket_totvs")),
        "ticket_customer": _s(cur.get("ticket_customer")),
        "time_estimate": cur.get("time_estimate") if cur.get("time_estimate") is not None else 1,
        "priority": cur.get("priority") or 0,
        "progress": cur.get("progress") or 0,
        "milestone": bool(cur.get("milestone")),
        "project": _s(cur.get("project")) or None,
        "activity": _s(cur.get("activity")),
        "time_spent": cur.get("time_spent") or 0,
        "_id_reference": "", "_keepChecklist": False, "obsArq": "",
    }
    p.update(changes)
    return p


def put_ticket_usuario(uuid, changes):
    """GET → merge → PUT do ticket inteiro, em nome do usuário logado."""
    cur = (_tasks_req("GET", f"{TASKS_API}/tickets/{uuid}").get("items") or [None])[0]
    if not cur:
        raise RuntimeError(f"Ticket {uuid} não encontrado no Tasks SC.")
    tags = [_s(t.get("id")) for t in
            (_tasks_req("GET", f"{TASKS_API}/tickets/tags/{uuid}").get("items") or [])
            if _s(t.get("id"))]
    _tasks_req("PUT", f"{TASKS_API}/tickets", _payload_ticket(cur, tags, changes))
    return cur


def _guarda_gap(uuid):
    """Só GAP de cliente existente, e o customer vem do banco (nunca do front)."""
    row = q("""select t.customer from cockpit.tickets t
                 join cockpit.ticket_tags g on g.uuid_ticket = t.uuid_ticket and g.raw_tag='GAP'
                where t.uuid_ticket = %s""", (uuid,), one=True)
    return row["customer"] if row else None


@app.post("/api/gestao-gaps/<uuid>/task")
def api_gestao_gaps_task(uuid):
    """% concluído e datas: grava NA TASK (credencial do usuário) e, só depois
    que o Tasks aceitou, a cópia em gap_plano. Sem fila."""
    if (r := require_interno()):
        return r
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de gravar.")
    customer = _guarda_gap(uuid)
    if not customer:
        return _err(404, "GAP não encontrado.")
    b = request.get_json(silent=True) or {}
    changes, tipos = {}, []
    if "progress" in b:
        try:
            pr = round(float(b["progress"]))
        except (TypeError, ValueError):
            return _err(400, "% concluído inválido.")
        if not 0 <= pr <= 100:
            return _err(400, "% concluído deve ficar entre 0 e 100.")
        changes["progress"] = pr
        tipos.append("progresso")
    for k in ("start_date", "due_date", "end_date"):
        if k in b:
            v = b[k] or ""
            if v and not _data_ou_none(v):
                return _err(400, f"Data inválida em {k}: {v}")
            changes[k] = v
            if "datas" not in tipos:
                tipos.append("datas")
    if "status" in b:
        cod = _s(b["status"])
        nomes = dict(STATUS_TASKS)
        if cod not in nomes:
            return _err(400, f"Status inválido: {cod}")
        changes["status"], changes["status_description"] = cod, nomes[cod]
        tipos.append("status")
    if "user_assigned" in b:
        cod = _s(b["user_assigned"])
        if not q("select 1 from cockpit.usuarios where codigo=%s", (cod,), one=True):
            return _err(400, f"Responsável desconhecido: {cod}")
        changes["user_assigned"] = cod
        tipos.append("responsavel")
    if "time_estimate" in b:
        try:
            he = round(float(b["time_estimate"]))
        except (TypeError, ValueError):
            return _err(400, "Estimativa inválida.")
        if he < 0:
            return _err(400, "Estimativa não pode ser negativa.")
        changes["time_estimate"] = he
        tipos.append("estimativa")
    if not changes:
        return _err(400, "Nada para gravar.")
    eu = current_user()
    try:
        antes = put_ticket_usuario(uuid, changes)
    except SemCredencialTasks:
        raise
    except Exception as e:
        for tp in tipos:
            execute("""insert into cockpit.action_queue
                         (uuid_ticket, action_type, payload, status, error_message, created_by)
                       values (%s,%s,%s,'erro',%s,%s)""",
                    (uuid, tp, json.dumps(changes), str(e)[:500], eu))
        return _err(502, f"O Tasks SC não aceitou a alteração: {e}")
    for tp in tipos:
        execute("""insert into cockpit.action_queue
                     (uuid_ticket, action_type, payload, status, result, created_by, applied_at)
                   values (%s,%s,%s,'aplicado',%s,%s, now())""",
                (uuid, tp, json.dumps(changes),
                 json.dumps({k: antes.get(k) for k in changes}), eu))
    execute("""insert into cockpit.gap_plano
                 (uuid_ticket, customer, progress, start_date, due_date, end_date,
                  updated_by, updated_at)
               values (%(u)s, %(c)s, %(p)s, %(s)s, %(d)s, %(e)s, %(by)s, now())
               on conflict (uuid_ticket) do update set
                 progress   = coalesce(%(p)s, cockpit.gap_plano.progress),
                 start_date = case when %(ts)s then %(s)s else cockpit.gap_plano.start_date end,
                 due_date   = case when %(td)s then %(d)s else cockpit.gap_plano.due_date end,
                 end_date   = case when %(te)s then %(e)s else cockpit.gap_plano.end_date end,
                 updated_by = %(by)s, updated_at = now()""",
            {"u": uuid, "c": customer, "p": changes.get("progress"),
             "s": changes.get("start_date") or None, "d": changes.get("due_date") or None,
             "e": changes.get("end_date") or None,
             "ts": "start_date" in changes, "td": "due_date" in changes,
             "te": "end_date" in changes, "by": eu})
    return _json({"ok": True, "uuid_ticket": uuid, "gravado": changes})


@app.post("/api/gestao-gaps/<uuid>/ocorrencia")
def api_gestao_gaps_ocorrencia(uuid):
    """Ocorrência (histórico) na Task, em nome do usuário. tipo '1' = Externo
    (o cliente vê), '2' = Interno."""
    if (r := require_interno()):
        return r
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de gravar.")
    if not _guarda_gap(uuid):
        return _err(404, "GAP não encontrado.")
    b = request.get_json(silent=True) or {}
    texto = (b.get("texto") or "").strip()
    tipo = "2" if str(b.get("tipo")) == "2" else "1"
    if not texto:
        return _err(400, "Escreva a ocorrência.")
    eu = current_user()
    corpo = {"type": tipo, "uuid_ticket": uuid, "uuid_history": "",
             "details": texto, "duration": ""}
    try:
        res = _tasks_req("POST", f"{TASKS_API}/tickets/history", corpo)
    except SemCredencialTasks:
        raise
    except Exception as e:
        execute("""insert into cockpit.action_queue
                     (uuid_ticket, action_type, payload, status, error_message, created_by)
                   values (%s,'historico',%s,'erro',%s,%s)""",
                (uuid, json.dumps(corpo), str(e)[:500], eu))
        return _err(502, f"O Tasks SC não aceitou a ocorrência: {e}")
    execute("""insert into cockpit.action_queue
                 (uuid_ticket, action_type, payload, status, result, created_by, applied_at)
               values (%s,'historico',%s,'aplicado',%s,%s, now())""",
            (uuid, json.dumps(corpo), json.dumps(res), eu))
    return _json({"ok": True})


@app.get("/api/gestao-gaps/<uuid>/ocorrencias")
def api_gestao_gaps_ocorrencias(uuid):
    if (r := require_interno()):
        return r
    return _json({"ok": True, "ocorrencias": q("""
        select tipo, details, autor, occurred_at from cockpit.ocorrencias
         where uuid_ticket=%s order by occurred_at desc nulls last limit 30""", (uuid,))})


@app.post("/api/gestao-gaps/<uuid>/fase")
def api_gestao_gaps_fase(uuid):
    """Fase e observação: SÓ Supabase. Cada troca de fase vira histórico."""
    if (r := require_interno()):
        return r
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de gravar.")
    customer = _guarda_gap(uuid)
    if not customer:
        return _err(404, "GAP não encontrado.")
    b = request.get_json(silent=True) or {}
    fase = b.get("fase_id")
    fase = int(fase) if fase not in (None, "") else None
    eu = current_user()
    atual = q("select fase_id from cockpit.gap_plano where uuid_ticket=%s", (uuid,), one=True)
    de = atual["fase_id"] if atual else None
    execute("""insert into cockpit.gap_plano (uuid_ticket, customer, fase_id, observacao,
                                              updated_by, updated_at)
               values (%s,%s,%s,%s,%s, now())
               on conflict (uuid_ticket) do update set
                 fase_id=excluded.fase_id,
                 observacao=coalesce(excluded.observacao, cockpit.gap_plano.observacao),
                 updated_by=excluded.updated_by, updated_at=now()""",
            (uuid, customer, fase, b.get("observacao"), eu))
    if de != fase:
        execute("""insert into cockpit.gap_fase_hist (uuid_ticket, fase_de, fase_para, por)
                   values (%s,%s,%s,%s)""", (uuid, de, fase, eu))
    return _json({"ok": True, "fase_id": fase})


@app.get("/api/gestao-gaps/<uuid>/historico-fase")
def api_gestao_gaps_hist(uuid):
    if (r := require_interno()):
        return r
    return _json({"ok": True, "historico": q("""
        select h.em, h.por, fd.nome as de, fp.nome as para
          from cockpit.gap_fase_hist h
          left join cockpit.gap_fases fd on fd.id = h.fase_de
          left join cockpit.gap_fases fp on fp.id = h.fase_para
         where h.uuid_ticket = %s order by h.em desc limit 50""", (uuid,))})


@app.post("/api/gestao-gaps/<uuid>/dependencias")
def api_gestao_gaps_deps(uuid):
    """Substitui a lista de 'depende de' do GAP. Recusa ciclo (A→B→…→A) e GAP
    de outro cliente."""
    if (r := require_interno()):
        return r
    customer = _guarda_gap(uuid)
    if not customer:
        return _err(404, "GAP não encontrado.")
    b = request.get_json(silent=True) or {}
    novos = [str(x) for x in (b.get("depende_de") or []) if str(x) and str(x) != uuid]
    if novos:
        ok = {x["uuid_ticket"] for x in q("""select uuid_ticket from cockpit.tickets
                                             where uuid_ticket = any(%s) and customer = %s""",
                                          (novos, customer))}
        fora = [x for x in novos if x not in ok]
        if fora:
            return _err(400, "Dependência com GAP de outro cliente ou inexistente.")
    # grafo do cliente sem as arestas atuais deste GAP + as novas
    arestas = {}
    for x in q("""select d.uuid_ticket, d.depende_de from cockpit.gap_dependencias d
                    join cockpit.tickets t on t.uuid_ticket = d.uuid_ticket
                   where t.customer = %s and d.uuid_ticket <> %s""", (customer, uuid)):
        arestas.setdefault(x["uuid_ticket"], set()).add(x["depende_de"])
    arestas[uuid] = set(novos)
    vistos, pilha = set(), list(novos)
    while pilha:                      # alguém do qual eu dependo depende de mim?
        n = pilha.pop()
        if n == uuid:
            return _err(400, "Essa dependência cria um ciclo (o GAP acabaria dependendo dele mesmo).")
        if n in vistos:
            continue
        vistos.add(n)
        pilha.extend(arestas.get(n, ()))
    eu = current_user()
    execute("delete from cockpit.gap_dependencias where uuid_ticket=%s", (uuid,))
    for d in novos:
        execute("""insert into cockpit.gap_dependencias (uuid_ticket, depende_de, criado_por)
                   values (%s,%s,%s) on conflict do nothing""", (uuid, d, eu))
    return _json({"ok": True, "depende_de": novos})


@app.post("/api/gmail/rascunho")
def api_gmail_rascunho():
    """Cria um rascunho HTML na conta do usuário logado (IMAP APPEND)."""
    if (r := require_interno()):
        return r
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de criar rascunhos.")
    b = request.get_json(silent=True) or {}
    assunto = (b.get("assunto") or "").strip()
    html = b.get("html") or ""
    para = (b.get("para") or "").strip()
    if not assunto or not html:
        return _err(400, "Informe assunto e corpo do e-mail.")

    gmail, senha = _cred_gmail(current_user())
    if not gmail:
        return _err(428, "Sem credencial do Gmail. Cadastre uma App Password.")
    if not senha:
        return _err(428, "A credencial do Gmail não pôde ser lida (SESSION_SECRET mudou). "
                         "Cadastre a App Password de novo.")

    msg = email.message.EmailMessage()
    msg["From"] = gmail
    if para:
        msg["To"] = para
    if cc := (b.get("cc") or "").strip():
        msg["Cc"] = cc
    msg["Subject"] = assunto
    msg.set_content("Este e-mail tem formatação HTML — abra num cliente compatível.")
    msg.add_alternative(html, subtype="html")

    try:
        m = _imap_login(gmail, senha)
        try:
            m.append(_pasta_rascunhos(m), "\\Draft", imaplib.Time2Internaldate(time.time()),
                     msg.as_bytes())
        finally:
            m.logout()
    except Exception as e:
        return _err(502, f"Falha ao criar o rascunho no Gmail: {e}")
    return _json({"ok": True, "gmail_email": gmail, "assunto": assunto, "para": para})


# ── Painéis do cliente (aba "Transição") ────────────────────────────────────
# O HTML fica em cockpit.paineis_cliente, NÃO no git: este repo é público e o
# painel carrega o plano de atividades, consultores e GAPs do cliente.
@app.get("/api/paineis")
def api_paineis():
    """Painéis disponíveis para os clientes que o usuário enxerga."""
    if (r := require_auth()):
        return r
    allowed = allowed_customers()
    rows = q("""select p.customer, p.slug, p.titulo, p.descricao, p.updated_at,
                       c.nome as cliente_nome
                  from cockpit.paineis_cliente p
                  join cockpit.clientes c on c.customer = p.customer
                 where p.ativo order by c.nome, p.slug""")
    out = [r for r in rows if allowed is None or r["customer"] in allowed]
    return _json({"ok": True, "paineis": out, "pode_subir": is_admin(current_user())})


@app.get("/painel/<customer>/<slug>")
def page_painel(customer, slug):
    """Serve o painel dentro do iframe da aba Transição — exige sessão e acesso
    ao cliente. É por isso que o HTML não pode morar em web/ (estático livre)."""
    if not current_user():
        return redirect("/login", 302)
    if (d := deny_aba(customer, "transicao")):
        return d
    row = q("select html from cockpit.paineis_cliente "
            "where customer=%s and slug=%s and ativo", (customer, slug), one=True)
    if not row:
        return _err(404, "Painel não encontrado.")
    return Response(row["html"], mimetype="text/html; charset=utf-8")


@app.post("/api/paineis/<customer>/<slug>")
def api_painel_upload(customer, slug):
    """Publica/atualiza o HTML do painel. Só admin; o corpo é o arquivo inteiro."""
    if (r := require_admin()):
        return r
    if not q("select 1 from cockpit.clientes where customer=%s", (customer,), one=True):
        return _err(409, f"Cliente {customer} não cadastrado em cockpit.clientes.")
    html = request.get_data(as_text=True) or ""
    if (f := request.files.get("arquivo")):
        html = f.read().decode("utf-8", errors="replace")
    if "<" not in html or len(html) < 200:
        return _err(400, "Envie o HTML completo do painel.")
    titulo = request.args.get("titulo") or slug
    execute("""insert into cockpit.paineis_cliente
                 (customer, slug, titulo, html, updated_by, updated_at)
               values (%s,%s,%s,%s,%s, now())
               on conflict (customer, slug) do update set
                 titulo=excluded.titulo, html=excluded.html,
                 updated_by=excluded.updated_by, updated_at=now(), ativo=true""",
            (customer, slug, titulo, html, current_user()))
    return _json({"ok": True, "customer": customer, "slug": slug, "bytes": len(html)})


# detalhe AO VIVO (cache curto por instância quente)
_cache: dict = {}
TTL = 90


def _cached(key, loader):
    e = _cache.get(key)
    now = time.time()
    if e and now - e["t"] < TTL:
        return e["v"]
    try:
        v = loader()
        _cache[key] = {"t": now, "v": v}
        return v
    except PCIUnavailable:
        if e:  # serve o cache vencido em vez de tela de erro
            v = e["v"]
            if isinstance(v, dict):
                return {**v, "_stale": True, "_stale_idade_min": int((now - e["t"]) / 60)}
            return v
        raise


@app.get("/api/projeto/<cli>/<cod>/<ver>/<loja>/<kind>")
def api_projeto_detalhe(cli, cod, ver, loja, kind):
    if (r := require_auth()):
        return r
    if (d := deny_customer(cli)):
        return d
    if kind not in ("mapa", "cronograma"):
        return _err(400, "Esperado mapa|cronograma.")
    params = {"CLIENTE": cli, "CODIGO": cod, "VERSAO": ver, "LOJA": loja or "undefined"}
    if kind == "mapa":
        params["t"] = int(time.time() * 1000)
    url = MAPA_URL if kind == "mapa" else CRONO_URL
    return _json(_cached(f"{kind}:{cli}:{cod}:{ver}:{loja}", lambda: pci_get(url, params)))


# ============================================================================
#  PROTÓTIPO — roteiro MIT045, ciclos, papéis e aproveitamento
# ============================================================================
# A PERGUNTA QUE ESTA ÁREA RESPONDE não é "qual o status do item", é
# **"o aproveitamento ANDOU do ciclo anterior para este?"**. Por isso o
# resultado NÃO mora no item: mora no par (item × ciclo). O mesmo roteiro é
# executado de novo a cada ciclo — interno, isolado, integrado — e comparar os
# ciclos é o produto final. Guardar o status no item apagaria a história.
#
# DOIS EIXOS DE RESPOSTA, e confundi-los fecha o protótipo sozinho:
#   status    → o que o CLIENTE respondeu (executado, dúvida, erro, n/a)
#   validacao → o que o CONSULTOR disse   (pendente, ok, reprovado)
# "Executei" não é "está certo". O APROVEITAMENTO conta somente `validacao=ok`:
# sem isso o cliente marca 40 itens como executados e o protótipo fecha em 100%
# sem ninguém da TOTVS ter olhado.
#
# TRÊS INDICADORES, cada um responde uma pergunta diferente:
#   EXECUÇÃO       = % respondido como executado (o cliente andou?)
#   APROVEITAMENTO = % validado com OK           (o trabalho presta?)
#   MATURAÇÃO      = média das notas 0–10        (o usuário se sente seguro?)
# A distância entre execução e aproveitamento é a FILA DE VALIDAÇÃO — é ela que
# denuncia consultor parado, não o número de itens executados.

PROTO_STATUS = ("nao_iniciado", "executado", "duvida", "erro", "nao_aplicavel")
PROTO_STATUS_LABEL = {
    "nao_iniciado": "Não iniciado",
    "executado": "Executado",
    "duvida": "Com dúvida",
    "erro": "Com erro",
    "nao_aplicavel": "Não aplicável",
}
PROTO_VALID = ("pendente", "ok", "reprovado")
PROTO_VALID_LABEL = {"pendente": "Aguardando validação", "ok": "OK do consultor",
                     "reprovado": "Reprovado"}
PROTO_TIPOS = ("interno", "isolado", "integrado")
PROTO_TIPO_LABEL = {"interno": "Interno (consultoria)", "isolado": "Isolado",
                    "integrado": "Integrado"}

# Papéis NO CLIENTE (não no sistema). O perfil de usuarios_login diz o que a
# pessoa é no sistema; o papel aqui diz o que ela é NAQUELE PROJETO — a mesma
# consultora é cp_totvs na Dígitro e consultor no Olim.
PROTO_PAPEIS = ("cp_totvs", "consultor", "cp_cliente", "usuario_chave")
PROTO_PAPEL_LABEL = {
    "cp_totvs": "CP TOTVS — coordena o projeto",
    "consultor": "Consultor TOTVS — valida os módulos dele",
    "cp_cliente": "CP do Cliente — distribui e acompanha",
    "usuario_chave": "Usuário-chave — executa o que lhe foi atribuído",
}
PROTO_PAPEIS_TOTVS = ("cp_totvs", "consultor")

# De-para do texto da planilha para o domínio. Chave normalizada por _norm_col.
PROTO_STATUS_DE = {
    "NAOINICIADO": "nao_iniciado", "": "nao_iniciado",
    "EXECUTADOCOMEXITO": "executado", "EXITO": "executado", "OK": "executado",
    "EXECUTADO": "executado",
    "EXECUTADOCOMRESSALVA": "duvida", "COMRESSALVA": "duvida", "RESSALVA": "duvida",
    "COMDUVIDA": "duvida", "DUVIDA": "duvida",
    "ERRONECESSARIOAJUSTE": "erro", "ERRO": "erro", "NECESSARIOAJUSTE": "erro",
    "COMERRO": "erro",
    "NAOAPLICAVEL": "nao_aplicavel", "NA": "nao_aplicavel",
}

# Cabeçalho do MIT045. Aceita com e sem acento porque a planilha viaja entre
# xlsx, Sheets e CSV exportado, e cada um mexe no acento de um jeito.
PROTO_COLS = {
    "ID": "ordem", "ITEM": "ordem", "SEQ": "ordem",
    "MODULO": "modulo", "PROCESSO": "processo", "SUBPROCESSO": "subprocesso",
    "DESCRICAO": "descricao", "ATIVIDADE": "descricao",
    "CONSULTOR": "consultor", "USUARIO": "usuario", "USUARIOCHAVE": "usuario",
    "DATAPLANEJADA": "data_planejada", "DATAPREVISTA": "data_planejada",
    "STATUS": "status", "SITUACAO": "status",
    "DATACONCLUSAO": "data_conclusao", "OCORRENCIA": "ocorrencia",
    "OBSERVACAO": "ocorrencia", "OBSERVACOES": "ocorrencia",
}


def _proto_data(v):
    """Datas do roteiro chegam em três dialetos: '1/5/2026' (Sheets), o date do
    openpyxl e o ISO. Nada de dateutil — a função tem que ser previsível."""
    if v is None:
        return None
    if hasattr(v, "isoformat"):                     # date/datetime do openpyxl
        try:
            return v.date().isoformat() if hasattr(v, "date") else v.isoformat()
        except Exception:
            return None
    s = str(v).strip()
    if not s:
        return None
    # ARMADILHA: a célula de data já chegou aqui como TEXTO ("2026-05-01 00:00:00"),
    # porque quem lê a planilha normaliza tudo para string antes. Sem cortar a
    # hora, _data_iso não casa e a Data do Protótipo entra NULA — o roteiro
    # importa 40 itens certinhos e sem data, e ninguém percebe.
    if (m := re.match(r"(\d{4}-\d{2}-\d{2})[T ]", s)):
        return m.group(1)
    if (iso := _data_iso(s)):
        return iso
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", s)
    if m:
        d, mth, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
        # dd/mm/aaaa é o padrão daqui; só inverte quando o primeiro campo não
        # pode ser dia. Adivinhar mais do que isso troca 05/01 por 01/05.
        if d > 12 and mth <= 12:
            pass
        elif mth > 12 and d <= 12:
            d, mth = mth, d
        try:
            return f"{y:04d}-{mth:02d}-{d:02d}"
        except Exception:
            return None
    return None


def _proto_linhas_xlsx(dados):
    """Lê a primeira aba do .xlsx. openpyxl é dependência declarada; se faltar,
    a mensagem tem que dizer o que fazer, não estourar ImportError na cara."""
    try:
        import openpyxl
    except ImportError:
        raise ValueError("Leitura de .xlsx indisponível no servidor (openpyxl). "
                         "Exporte o roteiro como CSV e suba de novo.")
    wb = openpyxl.load_workbook(io.BytesIO(dados), data_only=True, read_only=True)
    ws = wb[wb.sheetnames[0]]
    return [list(r) for r in ws.iter_rows(values_only=True)]


def _proto_linhas_csv(texto):
    amostra = texto[:4096]
    try:
        dial = csv.Sniffer().sniff(amostra, delimiters=",;\t|")
    except csv.Error:
        dial = csv.excel
    return [list(r) for r in csv.reader(io.StringIO(texto), dial)]


def _proto_cel(v):
    return "" if v is None else str(v).strip()


def _proto_parse(linhas):
    """Devolve {meta:{projeto,data_prototipo}, itens:[...]}.

    ARMADILHA: o MIT045 tem uma COLUNA VAZIA à esquerda e três linhas de
    cabeçalho antes da tabela. Procurar a linha de cabeçalho pelo CONTEÚDO
    (tem 'descricao' e ('modulo' ou 'processo')) é o que faz o parser aguentar
    a planilha ganhar uma linha de logo amanhã.
    """
    idx_cabec, mapa = None, {}
    for i, linha in enumerate(linhas[:40]):
        m = {}
        for j, c in enumerate(linha):
            alvo = PROTO_COLS.get(_norm_col(_proto_cel(c)))
            if alvo and alvo not in m:
                m[alvo] = j
        if "descricao" in m and ("modulo" in m or "processo" in m):
            idx_cabec, mapa = i, m
            break
    if idx_cabec is None:
        raise ValueError("Não achei o cabeçalho do roteiro. Esperado uma linha com "
                         "DESCRIÇÃO e MÓDULO/PROCESSO (padrão MIT045).")

    # Metadados ficam ACIMA do cabeçalho, no formato rótulo | valor.
    meta = {"projeto": None, "data_prototipo": None}
    for linha in linhas[:idx_cabec]:
        celulas = [_proto_cel(c) for c in linha]
        for j, c in enumerate(celulas):
            rot = _norm_col(c)
            val = next((x for x in celulas[j + 1:] if x), "")
            if rot == "PROJETO" and val and not meta["projeto"]:
                meta["projeto"] = val
            if rot in ("DATAPROTOTIPO", "DATADOPROTOTIPO") and val:
                meta["data_prototipo"] = _proto_data(val)

    def pega(linha, campo):
        j = mapa.get(campo)
        return _proto_cel(linha[j]) if (j is not None and j < len(linha)) else ""

    itens, ordem_auto = [], 0
    for linha in linhas[idx_cabec + 1:]:
        if not any(_proto_cel(c) for c in linha):
            continue
        desc = pega(linha, "descricao")
        if not desc:
            continue                       # linha de nota/rodapé, não é item
        bruto = pega(linha, "ordem")
        try:
            ordem = int(float(bruto))
        except (TypeError, ValueError):
            ordem_auto += 1
            ordem = ordem_auto
        ordem_auto = max(ordem_auto, ordem)
        itens.append({
            "ordem": ordem,
            "modulo": pega(linha, "modulo") or None,
            "processo": pega(linha, "processo") or None,
            "subprocesso": pega(linha, "subprocesso") or None,
            "descricao": desc,
            "consultor": pega(linha, "consultor") or None,
            "usuario": pega(linha, "usuario") or None,
            "data_planejada": _proto_data(pega(linha, "data_planejada")),
            # o status que JÁ estava na planilha: não vira item, mas serve para
            # semear o primeiro ciclo (senão o CP redigita 40 linhas).
            "status_planilha": PROTO_STATUS_DE.get(_norm_col(pega(linha, "status"))),
            "ocorrencia_planilha": pega(linha, "ocorrencia") or None,
            "data_conclusao_planilha": _proto_data(pega(linha, "data_conclusao")),
        })
    if not itens:
        raise ValueError("Cabeçalho encontrado, mas nenhuma linha de item com descrição.")
    # ordem repetida quebraria o unique (roteiro_id, ordem) no meio do insert
    vistos, saida = set(), []
    for it in itens:
        while it["ordem"] in vistos:
            it["ordem"] += 1
        vistos.add(it["ordem"])
        saida.append(it)
    return {"meta": meta, "itens": saida}
# ── PAPÉIS NO CLIENTE ──────────────────────────────────────────────────────
# DOIS EIXOS, e confundi-los abre acesso:
#   usuarios_login.perfil   → o que a pessoa é no SISTEMA (admin/comum/cliente/leitor)
#   usuario_clientes.papel  → o que ela é NAQUELE PROJETO (cp_totvs/consultor/…)
# O perfil continua mandando em "pode gravar no Tasks SC"; o papel manda em
# "pode coordenar ESTE protótipo".
def papel_no_cliente(customer, email=None):
    email = (email or effective_user() or "").lower()
    if not email:
        return None
    r = q("select papel from cockpit.usuario_clientes "
          "where customer=%s and lower(email)=%s", (customer, email), one=True)
    return (r or {}).get("papel")


def eh_cp_totvs(customer, email=None):
    """Admin sempre é — senão, marcar o primeiro CP seria impossível
    (bootstrap). Fora isso, exige o papel NESTE cliente e que a pessoa seja
    interna: papel de coordenação não se concede a login de cliente."""
    email = email or effective_user()
    if perfil_do(email) == "admin":
        return True
    return (papel_no_cliente(customer, email) == "cp_totvs"
            and perfil_do(email) in PERFIS_INTERNOS)


def require_cp(customer):
    """Portão da COORDENAÇÃO do protótipo: importar/criar roteiro, criar ciclo,
    montar a equipe, atribuir responsável. Consultor comum não passa — foi
    exatamente isso que você pediu ao separar o papel de CP."""
    if (r := require_auth()):
        return r
    if not eh_cp_totvs(customer):
        return _err(403, "Ação restrita ao Coordenador de Projetos da TOTVS neste cliente.")
    return None


# ── CATÁLOGO DE MÓDULOS DO CLIENTE ─────────────────────────────────────────
# FONTE ÚNICA, de propósito: a tela de Acessos e o modal "Equipe do protótipo"
# liberam módulo para a MESMA pessoa — duas listas diferentes é como se libera
# num lugar um módulo que o outro nem enxerga.
#
# ARMADILHA (11/09/2026): a lista vinha SÓ dos itens do roteiro do protótipo.
# Cliente sem MIT045 importado abria o modal com "* todos" e mais nada — e o
# admin concluía que o recurso estava quebrado. Módulo também mora em Cadastros
# (monitcad_tabelas) e em Movimentos (monitmov_itens), que existem bem antes do
# roteiro: é a união das três que dá uma lista útil no primeiro dia do projeto.
_SQL_MODULOS = """
    select r.customer as customer, i.modulo as modulo
      from cockpit.proto_itens i
      join cockpit.proto_roteiros r on r.id = i.roteiro_id
     where r.ativo
    union
    select t.customer, t.modulo from cockpit.monitcad_tabelas t
    union
    select m.customer, m.modulo from cockpit.monitmov_itens m
"""


# '(sem módulo)' é RÓTULO de tela que já entrou no dado (agrupamento de
# medição sem módulo preenchido). Liberar alguém nele não significa nada.
_MODULO_VALIDO = ("modulo is not null and btrim(modulo) <> '' "
                  "and lower(btrim(modulo)) not in "
                  "('(sem módulo)','(sem modulo)','sem módulo','sem modulo')")


def modulos_do_cliente(customer):
    """Módulos que EXISTEM neste cliente, ordenados. Lista vazia é resposta
    legítima: o projeto ainda não tem roteiro nem medição."""
    rows = q(f"""select distinct modulo from ({_SQL_MODULOS}) x
                  where customer=%s and {_MODULO_VALIDO}
                  order by 1""", (customer,))
    return [r["modulo"] for r in rows]


def modulos_por_cliente():
    """{customer: [módulos]} numa consulta só — a tela de Acessos mexe em
    vários clientes de uma vez e não pode fazer uma ida ao banco por cliente."""
    rows = q(f"""select customer, modulo from ({_SQL_MODULOS}) x
                  where {_MODULO_VALIDO}
                  group by customer, modulo order by customer, modulo""")
    mapa = {}
    for r in rows:
        mapa.setdefault(r["customer"], []).append(r["modulo"])
    return mapa


def proto_modulos_do_usuario(customer, email=None, papel="executa"):
    """Módulos em que a pessoa EXECUTA (ou VALIDA, com papel='valida').
    None = todos. Conjunto vazio = nenhum."""
    email = (email or effective_user() or "").lower()
    if not email:
        return set()
    # CP TOTVS e CP do Cliente enxergam e agem no cliente inteiro.
    if eh_cp_totvs(customer, email):
        return None
    if papel == "executa" and papel_no_cliente(customer, email) == "cp_cliente":
        return None
    rows = q("""select modulo from cockpit.proto_usuario_modulos
                 where customer=%s and lower(email)=%s and papel=%s""",
             (customer, email, papel))
    mods = {r["modulo"] for r in rows}
    return None if "*" in mods else mods


# ── ATRIBUIÇÃO DE RESPONSÁVEL ──────────────────────────────────────────────
# PRECEDÊNCIA, do mais específico para o mais geral. É isto que permite
# "define uma vez no roteiro e sobrescreve só onde precisa":
#   1) exceção do CICLO   : item > processo > módulo
#   2) padrão do ROTEIRO  : item > processo > módulo
#   3) a coluna Usuário que veio da planilha
# Inverter essa ordem faria a atribuição do módulo apagar a da linha.
_PESO_ESCOPO = {"item": 3, "processo": 2, "modulo": 1}


def proto_responsaveis(roteiro_id, ciclo_id, itens):
    """{item_id: email}. Uma consulta só; a precedência é resolvida aqui."""
    regras = q("""select ciclo_id, escopo, alvo, email
                    from cockpit.proto_atribuicoes
                   where roteiro_id=%s and (ciclo_id is null or ciclo_id=%s)""",
               (roteiro_id, ciclo_id))
    saida = {}
    for it in itens:
        melhor, peso = None, 0
        for r in regras:
            if r["escopo"] == "item" and str(r["alvo"]) != str(it["id"]):
                continue
            if r["escopo"] == "processo" and (r["alvo"] or "") != (it.get("processo") or ""):
                continue
            if r["escopo"] == "modulo" and (r["alvo"] or "") != (it.get("modulo") or ""):
                continue
            # exceção do ciclo pesa mais que qualquer padrão do roteiro
            p = _PESO_ESCOPO[r["escopo"]] + (10 if r["ciclo_id"] else 0)
            if p > peso:
                melhor, peso = r["email"], p
        saida[it["id"]] = melhor or (it.get("usuario") or None)
    return saida


# ── QUEM PODE RESPONDER E QUEM PODE VALIDAR ────────────────────────────────
def _proto_ciclo_aberto(ciclo):
    if not ciclo:
        return "Ciclo não encontrado."
    if not ciclo["aberto"]:
        return "Este ciclo está fechado — a foto dele já foi congelada."
    if not eh_interno() and not ciclo["visivel_cliente"]:
        return "Ciclo não disponível para você."
    return None


def proto_pode_responder(customer, ciclo, item, responsavel=None):
    """Mensagem do erro ou None. Responder é do CLIENTE (e da TOTVS no ciclo
    interno). Passa quem: é interno; é CP do Cliente; tem o módulo com papel
    'executa'; ou é o RESPONSÁVEL atribuído àquela linha — este último é o que
    faz a atribuição por linha valer alguma coisa."""
    if (m := _proto_ciclo_aberto(ciclo)):
        return m
    email = (effective_user() or "").lower()
    if eh_interno(email):
        return None
    if papel_no_cliente(customer, email) == "cp_cliente":
        return None
    if responsavel and responsavel.strip().lower() == email:
        return None
    mods = proto_modulos_do_usuario(customer, email, "executa")
    if mods is None:
        return None
    if not mods:
        return ("Você não é o responsável por este item e não tem módulo liberado "
                "neste cliente. Fale com o coordenador do projeto.")
    if (item.get("modulo") or "") not in mods:
        return f"O módulo {item.get('modulo') or '(sem módulo)'} não está liberado para você."
    return None


def proto_pode_validar(customer, ciclo, item):
    """Validar é da TOTVS. Passa o CP TOTVS e o consultor com o módulo no papel
    'valida'. O cliente NUNCA valida o próprio trabalho — é essa separação que
    dá sentido ao OK do consultor."""
    if (m := _proto_ciclo_aberto(ciclo)):
        return m
    email = (effective_user() or "").lower()
    if not eh_interno(email):
        return "Validar o item é ação do consultor da TOTVS."
    if eh_cp_totvs(customer, email):
        return None
    mods = proto_modulos_do_usuario(customer, email, "valida")
    if mods is None:
        return None
    if (item.get("modulo") or "") not in mods:
        return (f"Você não é o consultor responsável por validar o módulo "
                f"{item.get('modulo') or '(sem módulo)'} neste cliente.")
    return None


# ── Leitura ────────────────────────────────────────────────────────────────
def _proto_ctx(customer):
    """O que a tela precisa saber sobre QUEM está olhando, num lugar só."""
    email = (effective_user() or "").lower()
    papel = papel_no_cliente(customer, email)
    exec_ = proto_modulos_do_usuario(customer, email, "executa")
    vali = proto_modulos_do_usuario(customer, email, "valida")
    return {
        "email": email, "papel": papel, "interno": eh_interno(email),
        "cp_totvs": eh_cp_totvs(customer, email),
        "cp_cliente": papel == "cp_cliente",
        "modulos_executa": None if exec_ is None else sorted(exec_),
        "modulos_valida": None if vali is None else sorted(vali),
    }


@app.get("/api/proto/<customer>")
def api_proto_lista(customer):
    """Roteiros do cliente + ciclos. O cliente NUNCA vê o ciclo interno: ele é
    a consultoria ensaiando, não resultado."""
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "prototipo")):
        return d
    ctx = _proto_ctx(customer)
    roteiros = q("""select r.*, (select count(*) from cockpit.proto_itens i
                                  where i.roteiro_id=r.id and i.ativo) as n_itens
                      from cockpit.proto_roteiros r
                     where r.customer=%s and r.ativo
                     order by r.escopo_nome, r.created_at desc""", (customer,))
    ids = [r["id"] for r in roteiros]
    ciclos = q("""select c.*,
                    (select count(*) from cockpit.proto_resultados x
                      where x.ciclo_id=c.id and x.status <> 'nao_iniciado') as respondidos
                   from cockpit.proto_ciclos c
                  where c.roteiro_id = any(%s::uuid[]) order by c.tipo, c.numero""",
               (ids,)) if ids else []
    if not ctx["interno"]:
        ciclos = [c for c in ciclos if c["visivel_cliente"]]
    return _json({"ok": True, "customer": customer, "roteiros": roteiros,
                  "ciclos": ciclos, "ctx": ctx,
                  "status": [{"id": k, "label": PROTO_STATUS_LABEL[k]} for k in PROTO_STATUS],
                  "validacoes": [{"id": k, "label": PROTO_VALID_LABEL[k]} for k in PROTO_VALID],
                  "tipos": [{"id": t, "label": PROTO_TIPO_LABEL[t]} for t in PROTO_TIPOS],
                  "papeis": [{"id": p, "label": PROTO_PAPEL_LABEL[p]} for p in PROTO_PAPEIS]})


@app.get("/api/proto/<customer>/roteiro/<rid>")
def api_proto_roteiro(customer, rid):
    """Itens + ciclos + resultados + RESPONSÁVEL resolvido por item."""
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "prototipo")):
        return d
    rot = q("select * from cockpit.proto_roteiros where id=%s and customer=%s",
            (rid, customer), one=True)
    if not rot:
        return _err(404, "Roteiro não encontrado.")
    ctx = _proto_ctx(customer)
    itens = q("select * from cockpit.proto_itens where roteiro_id=%s and ativo order by ordem",
              (rid,))
    ciclos = q("select * from cockpit.proto_ciclos where roteiro_id=%s order by tipo, numero",
               (rid,))
    if not ctx["interno"]:
        ciclos = [c for c in ciclos if c["visivel_cliente"]]
    cids = [c["id"] for c in ciclos]
    res = q("select * from cockpit.proto_resultados where ciclo_id = any(%s::uuid[])",
            (cids,)) if cids else []
    # Responsável é por CICLO (a exceção do ciclo sobrepõe o padrão do roteiro),
    # então vem um mapa por ciclo — a tela troca de ciclo sem nova requisição.
    resp = {c["id"]: proto_responsaveis(rid, c["id"], itens) for c in ciclos}
    atrib = q("select * from cockpit.proto_atribuicoes where roteiro_id=%s", (rid,))
    return _json({"ok": True, "roteiro": rot, "itens": itens, "ciclos": ciclos,
                  "resultados": res, "responsaveis": resp, "atribuicoes": atrib,
                  "ctx": ctx,
                  "status": [{"id": k, "label": PROTO_STATUS_LABEL[k]} for k in PROTO_STATUS],
                  "validacoes": [{"id": k, "label": PROTO_VALID_LABEL[k]} for k in PROTO_VALID]})


# ── Importação e criação do roteiro ────────────────────────────────────────
def _proto_grava_itens(roteiro_id, itens):
    with db() as conn, conn.cursor() as cur:
        execute_values(cur,
            """insert into cockpit.proto_itens
                 (roteiro_id, ordem, modulo, processo, subprocesso, descricao,
                  consultor, usuario, data_planejada) values %s""",
            [(roteiro_id, i["ordem"], i.get("modulo"), i.get("processo"),
              i.get("subprocesso"), i["descricao"], i.get("consultor"),
              i.get("usuario"), i.get("data_planejada")) for i in itens])


def _proto_novo_roteiro(customer, a, **kw):
    escopo = (a.get("escopo") or "modulo").strip().lower()
    if escopo not in ("modulo", "processo"):
        raise ValueError("escopo deve ser 'modulo' ou 'processo'.")
    nome = (a.get("escopo_nome") or "").strip()
    if not nome:
        raise ValueError("Informe o nome do módulo ou do processo do roteiro.")
    return q("""insert into cockpit.proto_roteiros
                 (customer, codigo_projeto, escopo, escopo_nome, titulo, fonte_url,
                  fonte_csv_url, origem, arquivo_nome, data_prototipo, created_by, updated_by)
               values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning *""",
             (customer, (a.get("codigo_projeto") or "").strip() or None, escopo, nome,
              (a.get("titulo") or nome).strip(), (a.get("fonte_url") or "").strip() or None,
              kw.get("csv_url"), kw.get("origem", "upload"), kw.get("arquivo"),
              kw.get("data_prototipo"), current_user(), current_user()), one=True)


@app.post("/api/proto/<customer>/roteiro")
def api_proto_importar(customer):
    """Importa um MIT045. Três caminhos, um parser só: arquivo no corpo,
    ?csv_url= (a URL de 'Publicar na web > CSV') ou o CSV colado.

    O LINK DO DRIVE NÃO É FONTE DE DADOS: o backend na Vercel não tem
    credencial Google. Ele é gravado em fonte_url para rastreabilidade.
    """
    if (r := require_cp(customer)):
        return r
    if (d := deny_customer(customer)):
        return d
    a = request.args
    csv_url = (a.get("csv_url") or "").strip() or None
    nome = (a.get("arquivo") or "").strip()
    origem, linhas = "upload", None
    if csv_url:
        origem = "csv"
        try:
            rr = requests.get(csv_url, timeout=25)
            rr.raise_for_status()
            rr.encoding = rr.encoding or "utf-8"
            linhas = _proto_linhas_csv(rr.text)
        except Exception as e:
            return _err(502, f"Não consegui ler o CSV publicado: {e}")
    else:
        arq = request.files.get("arquivo")
        dados = arq.read() if arq else request.get_data()
        nome = nome or (arq.filename if arq else "")
        if not dados:
            return _err(400, "Envie o arquivo do roteiro (.xlsx ou .csv) ou uma csv_url.")
        try:
            if nome.lower().endswith(".xlsx") or dados[:2] == b"PK":
                linhas = _proto_linhas_xlsx(dados)
            else:
                linhas = _proto_linhas_csv(dados.decode("utf-8-sig", "replace"))
        except ValueError as e:
            return _err(422, str(e))
    try:
        parsed = _proto_parse(linhas)
        rot = _proto_novo_roteiro(customer, a, csv_url=csv_url, origem=origem,
                                  arquivo=nome or None,
                                  data_prototipo=parsed["meta"]["data_prototipo"])
    except ValueError as e:
        return _err(422, str(e))

    itens = parsed["itens"]
    _proto_grava_itens(rot["id"], itens)
    ciclo = None
    if a.get("semear") == "1":
        ciclo = _proto_cria_ciclo(rot["id"], "interno", 1, visivel_cliente=False)
        por_ordem = {r["ordem"]: r["id"] for r in
                     q("select id, ordem from cockpit.proto_itens where roteiro_id=%s",
                       (rot["id"],))}
        with db() as conn, conn.cursor() as cur:
            execute_values(cur,
                """insert into cockpit.proto_resultados
                     (ciclo_id, item_id, status, ocorrencia, data_conclusao, respondido_por)
                   values %s on conflict (ciclo_id, item_id) do nothing""",
                [(ciclo["id"], por_ordem[i["ordem"]], i["status_planilha"] or "nao_iniciado",
                  i["ocorrencia_planilha"], i["data_conclusao_planilha"], current_user())
                 for i in itens if i["ordem"] in por_ordem])
    return _json({"ok": True, "roteiro": rot, "itens": len(itens),
                  "modulos": sorted({i["modulo"] for i in itens if i["modulo"]}),
                  "ciclo_semeado": ciclo, "meta": parsed["meta"]})


@app.post("/api/proto/<customer>/roteiro/manual")
def api_proto_roteiro_manual(customer):
    """Cria um roteiro SEM planilha: do zero (itens no corpo, podendo vir
    vazio) ou copiando outro roteiro já existente (?copiar_de=<rid>).

    Copiar é o que faz a biblioteca crescer sozinha: o roteiro de 'Gestão de
    Contratos' de um cliente vira o ponto de partida do próximo. Copia a
    ESTRUTURA (itens), nunca os resultados — resultado é do projeto onde foi
    executado.
    """
    if (r := require_cp(customer)):
        return r
    if (d := deny_customer(customer)):
        return d
    b = request.get_json(silent=True) or {}
    copiar = (request.args.get("copiar_de") or b.get("copiar_de") or "").strip()
    itens = []
    if copiar:
        origem = q("select * from cockpit.proto_roteiros where id=%s", (copiar,), one=True)
        if not origem:
            return _err(404, "Roteiro de origem não encontrado.")
        if (d2 := deny_customer(origem["customer"])):
            return d2          # não copia de cliente que você não enxerga
        itens = [dict(x) for x in q(
            """select ordem, modulo, processo, subprocesso, descricao, consultor,
                      null::date as data_planejada, null as usuario
                 from cockpit.proto_itens where roteiro_id=%s and ativo order by ordem""",
            (copiar,))]
        b.setdefault("titulo", origem["titulo"])
        b.setdefault("escopo", origem["escopo"])
        b.setdefault("escopo_nome", origem["escopo_nome"])
    else:
        for n, it in enumerate(b.get("itens") or [], start=1):
            desc = (it.get("descricao") or "").strip()
            if not desc:
                continue
            itens.append({"ordem": int(it.get("ordem") or n),
                          "modulo": (it.get("modulo") or "").strip() or None,
                          "processo": (it.get("processo") or "").strip() or None,
                          "subprocesso": (it.get("subprocesso") or "").strip() or None,
                          "descricao": desc,
                          "consultor": (it.get("consultor") or "").strip() or None,
                          "usuario": (it.get("usuario") or "").strip() or None,
                          "data_planejada": _proto_data(it.get("data_planejada"))})
    try:
        rot = _proto_novo_roteiro(customer, b, origem="cowork" if copiar else "upload")
    except ValueError as e:
        return _err(422, str(e))
    if itens:
        _proto_grava_itens(rot["id"], itens)
    return _json({"ok": True, "roteiro": rot, "itens": len(itens),
                  "copiado_de": copiar or None})


@app.get("/api/proto/modelos")
def api_proto_modelos():
    """Roteiros que dá para copiar — só dos clientes que o usuário enxerga."""
    if (r := require_auth()):
        return r
    if not eh_interno():
        return _err(403, "Ação restrita à equipe TOTVS.")
    permitidos = allowed_customers()
    rows = q("""select r.id, r.customer, r.titulo, r.escopo, r.escopo_nome,
                       c.nome as cliente_nome,
                       (select count(*) from cockpit.proto_itens i
                         where i.roteiro_id=r.id and i.ativo) as n_itens
                  from cockpit.proto_roteiros r
                  left join cockpit.clientes c on c.customer=r.customer
                 where r.ativo order by c.nome, r.titulo""")
    if permitidos is not None:
        rows = [x for x in rows if x["customer"] in permitidos]
    return _json({"ok": True, "roteiros": rows})


@app.route("/api/proto/<customer>/roteiro/<rid>/itens", methods=["POST", "DELETE"])
def api_proto_itens(customer, rid):
    """Acrescenta itens ao roteiro (linha a linha ou em bloco) ou inativa um."""
    if (r := require_cp(customer)):
        return r
    if (d := deny_customer(customer)):
        return d
    if not q("select 1 from cockpit.proto_roteiros where id=%s and customer=%s",
             (rid, customer), one=True):
        return _err(404, "Roteiro não encontrado.")
    if request.method == "DELETE":
        iid = (request.args.get("item") or "").strip()
        # inativa, não apaga: o item pode ter resultado de ciclo anterior
        execute("update cockpit.proto_itens set ativo=false where id=%s and roteiro_id=%s",
                (iid, rid))
        return _json({"ok": True})
    b = request.get_json(silent=True) or {}
    prox = (q("select coalesce(max(ordem),0)+1 n from cockpit.proto_itens where roteiro_id=%s",
              (rid,), one=True) or {}).get("n", 1)
    novos = []
    for it in (b.get("itens") or [b]):
        desc = (it.get("descricao") or "").strip()
        if not desc:
            continue
        novos.append({"ordem": prox + len(novos),
                      "modulo": (it.get("modulo") or "").strip() or None,
                      "processo": (it.get("processo") or "").strip() or None,
                      "subprocesso": (it.get("subprocesso") or "").strip() or None,
                      "descricao": desc,
                      "consultor": (it.get("consultor") or "").strip() or None,
                      "usuario": (it.get("usuario") or "").strip() or None,
                      "data_planejada": _proto_data(it.get("data_planejada"))})
    if not novos:
        return _err(400, "Nenhum item com descrição.")
    _proto_grava_itens(rid, novos)
    return _json({"ok": True, "itens": len(novos)})


@app.delete("/api/proto/<customer>/roteiro/<rid>")
def api_proto_remover(customer, rid):
    """Inativa o roteiro. NÃO apaga: os resultados dos ciclos são histórico."""
    if (r := require_cp(customer)):
        return r
    if (d := deny_customer(customer)):
        return d
    execute("update cockpit.proto_roteiros set ativo=false, updated_at=now(), updated_by=%s "
            "where id=%s and customer=%s", (current_user(), rid, customer))
    return _json({"ok": True})


# ── Ciclos ─────────────────────────────────────────────────────────────────
def _proto_cria_ciclo(roteiro_id, tipo, numero=None, visivel_cliente=None, **kw):
    if numero is None:
        numero = (q("select coalesce(max(numero),0)+1 n from cockpit.proto_ciclos "
                    "where roteiro_id=%s and tipo=%s", (roteiro_id, tipo), one=True) or {})["n"]
    if visivel_cliente is None:
        # Interno é ensaio da consultoria: nasce fechado para o cliente.
        visivel_cliente = tipo != "interno"
    return q("""insert into cockpit.proto_ciclos
                  (roteiro_id, tipo, numero, visivel_cliente, data_inicio, observacao, created_by)
                values (%s,%s,%s,%s,%s,%s,%s)
                on conflict (roteiro_id, tipo, numero) do update
                  set visivel_cliente = excluded.visivel_cliente
                returning *""",
             (roteiro_id, tipo, numero, visivel_cliente, kw.get("data_inicio"),
              kw.get("observacao"), current_user()), one=True)


@app.post("/api/proto/<customer>/roteiro/<rid>/ciclo")
def api_proto_ciclo_novo(customer, rid):
    if (r := require_cp(customer)):
        return r
    if (d := deny_customer(customer)):
        return d
    if not q("select 1 from cockpit.proto_roteiros where id=%s and customer=%s",
             (rid, customer), one=True):
        return _err(404, "Roteiro não encontrado.")
    b = request.get_json(silent=True) or {}
    tipo = (b.get("tipo") or "").strip().lower()
    if tipo not in PROTO_TIPOS:
        return _err(400, f"tipo deve ser um de: {', '.join(PROTO_TIPOS)}.")
    vis = b.get("visivel_cliente")
    c = _proto_cria_ciclo(rid, tipo, b.get("numero"), None if vis is None else bool(vis),
                          data_inicio=_proto_data(b.get("data_inicio")),
                          observacao=(b.get("observacao") or "").strip() or None)
    return _json({"ok": True, "ciclo": c})


@app.route("/api/proto/<customer>/ciclo/<cid>", methods=["PATCH", "POST"])
def api_proto_ciclo_editar(customer, cid):
    if (r := require_cp(customer)):
        return r
    if (d := deny_customer(customer)):
        return d
    if not q("""select 1 from cockpit.proto_ciclos c join cockpit.proto_roteiros r
                  on r.id=c.roteiro_id where c.id=%s and r.customer=%s""",
             (cid, customer), one=True):
        return _err(404, "Ciclo não encontrado.")
    b = request.get_json(silent=True) or {}
    campos, vals = [], []
    for k, conv in (("aberto", bool), ("visivel_cliente", bool),
                    ("data_inicio", _proto_data), ("data_fim", _proto_data),
                    ("observacao", lambda v: (v or "").strip() or None)):
        if k in b:
            campos.append(f"{k}=%s"); vals.append(conv(b[k]))
    if not campos:
        return _err(400, "Nada para alterar.")
    vals.append(cid)
    execute(f"update cockpit.proto_ciclos set {', '.join(campos)} where id=%s", tuple(vals))
    return _json({"ok": True, "ciclo": q("select * from cockpit.proto_ciclos where id=%s",
                                         (cid,), one=True)})


@app.delete("/api/proto/<customer>/ciclo/<cid>")
def api_proto_ciclo_remover(customer, cid):
    if (r := require_cp(customer)):
        return r
    if (d := deny_customer(customer)):
        return d
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de apagar ciclos.")
    n = (q("""select count(*) n from cockpit.proto_resultados x
                join cockpit.proto_ciclos c on c.id=x.ciclo_id
                join cockpit.proto_roteiros r on r.id=c.roteiro_id
               where c.id=%s and r.customer=%s and x.status <> 'nao_iniciado'""",
           (cid, customer), one=True) or {}).get("n", 0)
    if n and request.args.get("confirmar") != "1":
        return _err(409, f"Este ciclo já tem {n} item(ns) respondido(s). Reenvie com "
                         "confirmar=1 se é isso mesmo — não há desfazer.")
    execute("""delete from cockpit.proto_ciclos c using cockpit.proto_roteiros r
                where c.roteiro_id=r.id and c.id=%s and r.customer=%s""", (cid, customer))
    return _json({"ok": True})


# ── Resposta do cliente e validação do consultor ───────────────────────────
def _proto_ciclo_do(customer, cid):
    return q("""select c.* from cockpit.proto_ciclos c
                  join cockpit.proto_roteiros r on r.id=c.roteiro_id
                 where c.id=%s and r.customer=%s""", (cid, customer), one=True)


@app.post("/api/proto/<customer>/ciclo/<cid>/resultado")
def api_proto_resultado(customer, cid):
    """A RESPOSTA do cliente. Body: {itens:[{item_id,status,nota,ocorrencia,
    data_conclusao}]} — ou os campos soltos para um item só.

    Responder um item que já tinha OK do consultor devolve a validação para
    'pendente': mudou a resposta, o OK anterior era sobre outra coisa.
    """
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "prototipo")):
        return d
    ciclo = _proto_ciclo_do(customer, cid)
    if not ciclo:
        return _err(404, "Ciclo não encontrado.")
    b = request.get_json(silent=True) or {}
    lote = b.get("itens") if isinstance(b.get("itens"), list) else [b]
    ids = [str(x.get("item_id") or "") for x in lote if x.get("item_id")]
    if not lote or len(ids) != len(lote):
        return _err(400, "Todo item precisa de item_id.")
    itens = q("select * from cockpit.proto_itens where id = any(%s::uuid[]) and roteiro_id=%s",
              (ids, ciclo["roteiro_id"]))
    donos = {str(i["id"]): i for i in itens}
    if len(donos) != len(set(ids)):
        return _err(404, "Item que não pertence a este roteiro.")
    resp = proto_responsaveis(ciclo["roteiro_id"], cid, itens)

    linhas = []
    for x in lote:
        item = donos[str(x["item_id"])]
        if (msg := proto_pode_responder(customer, ciclo, item, resp.get(item["id"]))):
            return _err(403, msg)
        st = (x.get("status") or "nao_iniciado").strip()
        if st not in PROTO_STATUS:
            return _err(400, f"Status inválido: {st}")
        nota = x.get("nota")
        if nota in ("", None):
            nota = None
        else:
            try:
                nota = int(nota)
            except (TypeError, ValueError):
                return _err(400, "Nota tem que ser um número de 0 a 10.")
            if not 0 <= nota <= 10:
                return _err(400, "Nota fora da faixa 0–10.")
        linhas.append((cid, item["id"], st, nota,
                       (x.get("ocorrencia") or "").strip() or None,
                       _proto_data(x.get("data_conclusao")), effective_user()))
    with db() as conn, conn.cursor() as cur:
        execute_values(cur,
            """insert into cockpit.proto_resultados
                 (ciclo_id, item_id, status, nota, ocorrencia, data_conclusao, respondido_por)
               values %s
               on conflict (ciclo_id, item_id) do update set
                 status=excluded.status, nota=excluded.nota,
                 ocorrencia=excluded.ocorrencia, data_conclusao=excluded.data_conclusao,
                 respondido_por=excluded.respondido_por, respondido_em=now(),
                 -- mudou a resposta: o OK anterior era sobre outra coisa
                 validacao='pendente', validado_por=null, validado_em=null""", linhas)
    return _json({"ok": True, "gravados": len(linhas)})


@app.post("/api/proto/<customer>/ciclo/<cid>/validar")
def api_proto_validar(customer, cid):
    """O OK DO CONSULTOR. Body: {itens:[{item_id, validacao, parecer}]}.

    Só a TOTVS valida — o cliente nunca dá OK no próprio trabalho. É essa
    separação que faz o aproveitamento significar alguma coisa.
    """
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "prototipo")):
        return d
    ciclo = _proto_ciclo_do(customer, cid)
    if not ciclo:
        return _err(404, "Ciclo não encontrado.")
    b = request.get_json(silent=True) or {}
    lote = b.get("itens") if isinstance(b.get("itens"), list) else [b]
    ids = [str(x.get("item_id") or "") for x in lote if x.get("item_id")]
    if not lote or len(ids) != len(lote):
        return _err(400, "Todo item precisa de item_id.")
    donos = {str(i["id"]): i for i in q(
        "select * from cockpit.proto_itens where id = any(%s::uuid[]) and roteiro_id=%s",
        (ids, ciclo["roteiro_id"]))}
    if len(donos) != len(set(ids)):
        return _err(404, "Item que não pertence a este roteiro.")
    linhas = []
    for x in lote:
        item = donos[str(x["item_id"])]
        if (msg := proto_pode_validar(customer, ciclo, item)):
            return _err(403, msg)
        v = (x.get("validacao") or "pendente").strip()
        if v not in PROTO_VALID:
            return _err(400, f"Validação inválida: {v}")
        linhas.append((cid, item["id"], v, (x.get("parecer") or "").strip() or None,
                       effective_user()))
    with db() as conn, conn.cursor() as cur:
        execute_values(cur,
            """insert into cockpit.proto_resultados
                 (ciclo_id, item_id, validacao, parecer, validado_por, validado_em, status)
               values %s
               on conflict (ciclo_id, item_id) do update set
                 validacao=excluded.validacao, parecer=excluded.parecer,
                 validado_por=excluded.validado_por, validado_em=now()""",
            [(c, i, v, p, u, "nao_iniciado") for c, i, v, p, u in linhas],
            # 6 %s + now() = as 7 colunas do insert. Contar errado aqui estoura
            # "not all arguments converted" só quando alguém validar de verdade.
            template="(%s,%s,%s,%s,%s,now(),%s)")
    return _json({"ok": True, "validados": len(linhas)})


# ── Equipe: papéis + módulos de quem executa e de quem valida ──────────────
@app.route("/api/proto/<customer>/equipe", methods=["GET", "POST", "DELETE"])
def api_proto_equipe(customer):
    """O CP TOTVS monta a equipe aqui: define o papel de cada um NESTE cliente
    e os módulos em que cada consultor VALIDA / cada usuário-chave EXECUTA."""
    if (r := require_cp(customer)):
        return r
    if (d := deny_customer(customer)):
        return d
    if request.method == "GET":
        pessoas = q("""select uc.email, uc.papel, u.nome, u.perfil, u.ativo
                         from cockpit.usuario_clientes uc
                         join cockpit.usuarios_login u on u.email = uc.email
                        where uc.customer=%s order by coalesce(u.nome, uc.email)""",
                    (customer,))
        # Mesma lista da tela de Acessos (roteiro + Cadastros + Movimentos):
        # antes vinha só do roteiro e o modal abria vazio em cliente sem MIT045.
        mods = modulos_do_cliente(customer)
        procs = q("""select distinct i.processo from cockpit.proto_itens i
                       join cockpit.proto_roteiros r on r.id=i.roteiro_id
                      where r.customer=%s and r.ativo and i.processo is not null
                      order by 1""", (customer,))
        return _json({"ok": True, "pessoas": pessoas,
                      "liberacoes": q("""select * from cockpit.proto_usuario_modulos
                                          where customer=%s order by email, papel, modulo""",
                                      (customer,)),
                      "modulos": mods,
                      "processos": [p["processo"] for p in procs],
                      "papeis": [{"id": p, "label": PROTO_PAPEL_LABEL[p]} for p in PROTO_PAPEIS]})

    b = request.get_json(silent=True) or {}
    emails = emails_do_texto(b.get("emails"))
    if not emails:
        return _err(400, "Informe pelo menos um e-mail.")
    # Só mexe em quem JÁ está liberado no cliente. Papel não cria acesso — o
    # acesso continua sendo decisão da tela de Acessos.
    conhecidos = {r["email"].lower(): r["email"] for r in q(
        "select email from cockpit.usuario_clientes where customer=%s and lower(email)=any(%s)",
        (customer, emails))}
    if (fora := [e for e in emails if e not in conhecidos]):
        return _err(409, "Estes e-mails ainda não têm acesso a este cliente — libere em "
                         "Acessos primeiro: " + ", ".join(fora))
    alvos = [conhecidos[e] for e in emails]

    if request.method == "DELETE":
        modulos = [str(m).strip() for m in (b.get("modulos") or []) if str(m).strip()]
        papel = (b.get("papel_modulo") or "executa").strip()
        if modulos:
            execute("""delete from cockpit.proto_usuario_modulos
                        where customer=%s and lower(email)=any(%s) and modulo=any(%s)
                          and papel=%s""", (customer, emails, modulos, papel))
        else:
            execute("""update cockpit.usuario_clientes set papel=null
                        where customer=%s and lower(email)=any(%s)""", (customer, emails))
        return _json({"ok": True})

    papel = (b.get("papel") or "").strip() or None
    if papel and papel not in PROTO_PAPEIS:
        return _err(400, f"Papel desconhecido: {papel}")
    if papel in PROTO_PAPEIS_TOTVS:
        # papel de coordenação/validação não se concede a login de cliente
        externos = [e for e in alvos if perfil_do(e) not in PERFIS_INTERNOS]
        if externos:
            return _err(409, "Papel da TOTVS não pode ser dado a login de cliente: "
                             + ", ".join(externos))
    if papel:
        execute("""update cockpit.usuario_clientes set papel=%s
                    where customer=%s and lower(email)=any(%s)""",
                (papel, customer, emails))

    modulos = [str(m).strip() for m in (b.get("modulos") or []) if str(m).strip()]
    papel_mod = (b.get("papel_modulo") or "").strip()
    if modulos:
        if papel_mod not in ("executa", "valida"):
            return _err(400, "papel_modulo deve ser 'executa' ou 'valida'.")
        proc = (b.get("processo") or "").strip() or None
        with db() as conn, conn.cursor() as cur:
            execute_values(cur,
                """insert into cockpit.proto_usuario_modulos
                     (customer, email, modulo, papel, processo, created_by) values %s
                   on conflict do nothing""",
                [(customer, e, m, papel_mod, proc, current_user()) for e in alvos for m in modulos])
    return _json({"ok": True, "emails": alvos, "papel": papel,
                  "modulos": len(modulos)})


# ── Atribuição: quem executa o quê ─────────────────────────────────────────
@app.route("/api/proto/<customer>/roteiro/<rid>/atribuicoes", methods=["POST", "DELETE"])
def api_proto_atribuicoes(customer, rid):
    """Body: {ciclo_id: null|uuid, regras:[{escopo,alvo,email}]}.

    ciclo_id NULL = padrão do roteiro (vale para todos os ciclos).
    ciclo_id preenchido = exceção daquele ciclo. É isso que evita redistribuir
    40 linhas a cada ciclo e ainda permite trocar uma pessoa só onde precisa.

    O CP do CLIENTE também atribui — distribuir trabalho entre quem já tem
    acesso é o trabalho dele. O que ele não faz é liberar acesso novo.
    """
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "prototipo")):
        return d
    if not (eh_cp_totvs(customer) or papel_no_cliente(customer) == "cp_cliente"):
        return _err(403, "Atribuir responsável é do Coordenador de Projetos "
                         "(TOTVS ou do cliente).")
    if not q("select 1 from cockpit.proto_roteiros where id=%s and customer=%s",
             (rid, customer), one=True):
        return _err(404, "Roteiro não encontrado.")
    b = request.get_json(silent=True) or {}
    ciclo_id = (b.get("ciclo_id") or None)
    regras = b.get("regras") if isinstance(b.get("regras"), list) else [b]
    limpas = []
    for g in regras:
        escopo = (g.get("escopo") or "").strip()
        alvo = str(g.get("alvo") or "").strip()
        if escopo not in ("modulo", "processo", "item") or not alvo:
            return _err(400, "Cada regra precisa de escopo (modulo|processo|item) e alvo.")
        limpas.append((escopo, alvo, (g.get("email") or "").strip().lower()))
    if not limpas:
        return _err(400, "Nada para atribuir.")

    if request.method == "DELETE":
        for escopo, alvo, _ in limpas:
            execute("""delete from cockpit.proto_atribuicoes
                        where roteiro_id=%s and escopo=%s and alvo=%s
                          and ciclo_id is not distinct from %s""",
                    (rid, escopo, alvo, ciclo_id))
        return _json({"ok": True})

    # Atribuir a quem não tem acesso ao cliente cria responsável fantasma: a
    # linha fica com dono e ninguém consegue responder.
    emails = {e for _, _, e in limpas if e}
    if emails:
        tem = {r["email"].lower() for r in q(
            "select email from cockpit.usuario_clientes where customer=%s and lower(email)=any(%s)",
            (customer, sorted(emails)))}
        if (fora := sorted(emails - tem)):
            return _err(409, "Sem acesso a este cliente (libere em Acessos antes): "
                             + ", ".join(fora))
    with db() as conn, conn.cursor() as cur:
        execute_values(cur,
            """insert into cockpit.proto_atribuicoes
                 (roteiro_id, ciclo_id, escopo, alvo, email, created_by) values %s
               on conflict (roteiro_id, ciclo_id, escopo, alvo) do update
                 set email = excluded.email, created_by = excluded.created_by""",
            [(rid, ciclo_id, escopo, alvo, email, current_user())
             for escopo, alvo, email in limpas])
    return _json({"ok": True, "regras": len(limpas), "ciclo_id": ciclo_id})


# ── Indicadores ────────────────────────────────────────────────────────────
def _proto_agrega(chave, res_por_item, itens, resp=None):
    """Agrega por uma chave qualquer (módulo, consultor, usuário, responsável).

    'nao_aplicavel' SAI do denominador: item que o cliente não usa reprovaria o
    módulo inteiro sem nada de errado ter havido.

    EXECUÇÃO e APROVEITAMENTO são numeradores DIFERENTES de propósito:
      execução       = o cliente respondeu 'executado'
      aproveitamento = o consultor deu OK
    A diferença entre os dois é a fila de validação.
    """
    saida = {}
    for it in itens:
        k = (resp.get(it["id"]) if (chave == "responsavel" and resp) else it.get(chave)) \
            or "(sem informação)"
        b = saida.setdefault(k, {"chave": k, "total": 0, "aplicaveis": 0, "executado": 0,
                                 "duvida": 0, "erro": 0, "nao_iniciado": 0,
                                 "nao_aplicavel": 0, "ok": 0, "reprovado": 0,
                                 "aguardando": 0, "notas": []})
        r = res_por_item.get(it["id"]) or {}
        st = r.get("status") or "nao_iniciado"
        val = r.get("validacao") or "pendente"
        b["total"] += 1
        b[st] = b.get(st, 0) + 1
        if st != "nao_aplicavel":
            b["aplicaveis"] += 1
        if val == "ok":
            b["ok"] += 1
        elif val == "reprovado":
            b["reprovado"] += 1
        # aguardando = trabalho FEITO que ninguém conferiu ainda. É este número
        # que denuncia consultor parado — não a contagem de executados.
        if st in ("executado", "duvida") and val == "pendente":
            b["aguardando"] += 1
        if r.get("nota") is not None:
            b["notas"].append(r["nota"])
    for b in saida.values():
        ap = b["aplicaveis"]
        b["execucao"] = round(100.0 * b["executado"] / ap, 1) if ap else None
        b["aproveitamento"] = round(100.0 * b["ok"] / ap, 1) if ap else None
        b["maturacao"] = round(sum(b["notas"]) / len(b["notas"]), 1) if b["notas"] else None
        b["respondidos"] = b["total"] - b["nao_iniciado"]
        b.pop("notas", None)
    return sorted(saida.values(), key=lambda x: str(x["chave"]))


@app.get("/api/proto/<customer>/indicadores/<rid>")
def api_proto_indicadores(customer, rid):
    """Um retrato por ciclo + o comparativo entre ciclos. O comparativo É o
    produto: número solto de um ciclo não diz se o protótipo andou."""
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "prototipo")):
        return d
    rot = q("select * from cockpit.proto_roteiros where id=%s and customer=%s",
            (rid, customer), one=True)
    if not rot:
        return _err(404, "Roteiro não encontrado.")
    itens = q("select * from cockpit.proto_itens where roteiro_id=%s and ativo", (rid,))
    ciclos = q("select * from cockpit.proto_ciclos where roteiro_id=%s", (rid,))
    if not eh_interno():
        ciclos = [c for c in ciclos if c["visivel_cliente"]]
    cids = [c["id"] for c in ciclos]
    res = q("select * from cockpit.proto_resultados where ciclo_id = any(%s::uuid[])",
            (cids,)) if cids else []
    por_ciclo = {}
    for r_ in res:
        por_ciclo.setdefault(r_["ciclo_id"], {})[r_["item_id"]] = r_

    ORDEM = {"interno": 0, "isolado": 1, "integrado": 2}
    saida = []
    for c in sorted(ciclos, key=lambda c: (ORDEM.get(c["tipo"], 9), c["numero"])):
        m = por_ciclo.get(c["id"], {})
        resp = proto_responsaveis(rid, c["id"], itens)
        geral = _proto_agrega("__todos__", m, [{**i, "__todos__": "Geral"} for i in itens])
        saida.append({
            "ciclo": c, "rotulo": f"{PROTO_TIPO_LABEL[c['tipo']]} · {c['numero']}",
            "geral": geral[0] if geral else None,
            "por_modulo": _proto_agrega("modulo", m, itens),
            "por_consultor": _proto_agrega("consultor", m, itens),
            "por_responsavel": _proto_agrega("responsavel", m, itens, resp),
        })
    # A evolução é contra o ciclo ANTERIOR na ordem metodológica, não na de criação.
    for i, s in enumerate(saida):
        ant = saida[i - 1]["geral"] if i and saida[i - 1]["geral"] else None
        g = s["geral"]
        for campo in ("aproveitamento", "execucao"):
            s[f"delta_{campo}"] = (
                None if not (g and ant and g[campo] is not None and ant[campo] is not None)
                else round(g[campo] - ant[campo], 1))
    return _json({"ok": True, "roteiro": rot, "ciclos": saida, "itens": len(itens)})


# ── Exportar de volta no formato MIT045 ────────────────────────────────────
@app.get("/api/proto/<customer>/roteiro/<rid>/export")
def api_proto_export(customer, rid):
    """Gera o .xlsx no layout MIT045 com o preenchimento de UM ciclo, para
    anexar no Drive do projeto. Mantém a coluna vazia à esquerda e as três
    linhas de cabeçalho — é assim que o arquivo original é, e é assim que o
    nosso próprio parser reconhece na volta."""
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "prototipo")):
        return d
    rot = q("select * from cockpit.proto_roteiros where id=%s and customer=%s",
            (rid, customer), one=True)
    if not rot:
        return _err(404, "Roteiro não encontrado.")
    ciclo = None
    if (cid := (request.args.get("ciclo") or "").strip()):
        ciclo = _proto_ciclo_do(customer, cid)
        if not ciclo:
            return _err(404, "Ciclo não encontrado.")
        if not eh_interno() and not ciclo["visivel_cliente"]:
            return _err(403, "Ciclo não disponível para você.")
    itens = q("select * from cockpit.proto_itens where roteiro_id=%s and ativo order by ordem",
              (rid,))
    res = {r["item_id"]: r for r in q(
        "select * from cockpit.proto_resultados where ciclo_id=%s", (cid,))} if ciclo else {}
    resp = proto_responsaveis(rid, ciclo["id"] if ciclo else None, itens)
    cli = (q("select nome from cockpit.clientes where customer=%s", (customer,), one=True)
           or {}).get("nome") or customer
    try:
        import openpyxl
    except ImportError:
        return _err(503, "Exportação .xlsx indisponível no servidor (openpyxl).")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Roteiro"
    ws.append([None, "Roteiro Protótipo ", "Roteiro de Protótipo - MIT045"])
    ws.append([None, "Projeto", cli, None, None, None, None,
               "Data Protótipo", rot["data_prototipo"]])
    ws.append([None, "Ciclo", (f"{PROTO_TIPO_LABEL[ciclo['tipo']]} · {ciclo['numero']}"
                               if ciclo else "sem ciclo")])
    ws.append([None, "ID", "Módulo", "Processo", "Subprocesso", "Descrição", "Consultor",
               "Usuário", "Data planejada", "Status", "Data conclusão", "Ocorrência",
               "Validação", "Parecer do consultor", "Nota"])
    for i in itens:
        r = res.get(i["id"]) or {}
        ws.append([None, i["ordem"], i["modulo"], i["processo"], i["subprocesso"],
                   i["descricao"], i["consultor"], resp.get(i["id"]) or i["usuario"],
                   i["data_planejada"],
                   PROTO_STATUS_LABEL.get(r.get("status") or "nao_iniciado"),
                   r.get("data_conclusao"), r.get("ocorrencia"),
                   PROTO_VALID_LABEL.get(r.get("validacao") or "pendente"),
                   r.get("parecer"), r.get("nota")])
    buf = io.BytesIO()
    wb.save(buf)
    nome = _slug(f"MIT045 {rot['titulo']} {cli}") + ".xlsx"
    return Response(buf.getvalue(),
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{nome}"'})


# ═══════════════════════════════════════════════════════════════════════════
#  ESTRUTURA DE EMPRESAS — a DEFINIÇÃO (o que foi decidido na implantação)
# ═══════════════════════════════════════════════════════════════════════════
# NÃO confundir com a aba Empresas e Compartilhamento (monitemp_*): lá se MEDE
# a base do cliente (SM0 + SX2 lidas do banco dele); aqui se DESENHA, antes de
# existir base. Uma responde "como está", a outra "como combinamos que seria".
# A TDN é explícita: "a estrutura das tabelas deve ser definida na implantação
# do sistema (...) não aconselhamos a alteração no compartilhamento das tabelas
# após a implantação" — por isso esta tela existe, e existe ANTES da carga.
#
# COMPARTILHAMENTO SEMPRE EM 3 POSIÇÕES: Empresa · Unidade de Negócio · Filial,
# na MESMA ordem de X2_MODOEMP|X2_MODOUN|X2_MODO que a aba de medição já mostra.
# 'E' = exclusiva, 'C' = compartilhada. Trocar essa ordem entre as duas telas
# faria o consultor comparar coisas diferentes achando que são a mesma.

ESTRUT_LEIAUTES = {
    "FF":     {"label": "FF · só filial", "tam": (0, 0, 2),
               "ajuda": "Uma empresa só. O código de filial é o código inteiro."},
    "EEFF":   {"label": "EEFF · empresa + filial", "tam": (2, 0, 2),
               "ajuda": "O código da filial começa pelo código da empresa (ex.: 01 + 01 = 0101)."},
    "EEUUFF": {"label": "EEUUFF · empresa + unidade + filial", "tam": (2, 2, 2),
               "ajuda": "Empresa + unidade de negócio + filial (ex.: 01 + 01 + 02 = 010102)."},
}
# Índice de cada nível dentro da string de 3 posições do compartilhamento.
# ATENÇÃO: esta ordem é CANÔNICA e não muda nunca — é a da SX2
# (X2_MODOEMP | X2_MODOUN | X2_MODO). A ordem escolhida pelo cliente muda como o
# CÓDIGO da filial é montado e como a tela EXIBE, jamais como o compartilhamento
# é gravado. Trocar a gravação faria a comparação com a medição da aba Empresas
# confrontar níveis diferentes achando que são o mesmo.
ESTRUT_NIVEL = {"empresa": 0, "unidade": 1, "filial": 2}

# Ordem das entidades dentro do código da filial. A TOTVS documenta o código
# corporativo como "EEEUUUFFF (Empresa, Unidade de Negócio e Filial)": a ordem é
# fixa, o que varia é o tamanho de cada nível. As outras permutações existem a
# pedido do projeto (01/10/2026) e a conferência avisa quando saem do padrão.
ESTRUT_ORDEM_PADRAO = "EUF"
ESTRUT_ORDENS = {
    "EUF": "Empresa · Unidade · Filial (padrão TOTVS)",
    "EFU": "Empresa · Filial · Unidade",
    "UEF": "Unidade · Empresa · Filial",
    "UFE": "Unidade · Filial · Empresa",
    "FEU": "Filial · Empresa · Unidade",
    "FUE": "Filial · Unidade · Empresa",
}
ESTRUT_LETRA = {"E": 0, "U": 1, "F": 2}


def _estrut_ordem(cfg):
    """Ordem escolhida, validada. Qualquer coisa fora das permutações volta ao
    padrão: ordem inválida gravada é melhor ignorar do que propagar."""
    o = (cfg.get("ordem") or ESTRUT_ORDEM_PADRAO).upper()
    return o if o in ESTRUT_ORDENS else ESTRUT_ORDEM_PADRAO


def _estrut_fatias(cfg):
    """Onde cada nível começa dentro do código da filial, na ordem escolhida.
    Devolve {nivel: (inicio, tamanho)} — é isso que permite conferir o código
    sem assumir que a empresa vem primeiro."""
    tam = {0: cfg.get("tam_empresa") or 0, 1: cfg.get("tam_unidade") or 0,
           2: cfg.get("tam_filial") or 0}
    pos, ini = {}, 0
    for letra in _estrut_ordem(cfg):
        i = ESTRUT_LETRA[letra]
        pos[i] = (ini, tam[i])
        ini += tam[i]
    return pos
ESTRUT_NIVEL_LABEL = ("Empresa", "Unidade de Negócio", "Filial")


def _estrut_niveis(leiaute):
    """Quais posições do compartilhamento VALEM neste leiaute.
    Sem unidade de negócio no código, a posição do meio é decorativa: cobrar
    coerência dela geraria alerta que ninguém consegue resolver."""
    t = ESTRUT_LEIAUTES.get(leiaute, ESTRUT_LEIAUTES["EEFF"])["tam"]
    return [i for i in range(3) if t[i] > 0]


def _estrut_compart_ok(v):
    return isinstance(v, str) and len(v) == 3 and all(c in "EC" for c in v)


def _estrut_mais_compart(a, b, niveis):
    """'a' é MAIS compartilhada que 'b'? (C é mais amplo que E).
    Só é verdade quando 'a' é >= em TODOS os níveis que valem e > em algum —
    dois modos cruzados (um mais amplo aqui, menos ali) não são comparáveis e
    não viram alerta: inventar ordem onde não há vira alarme falso."""
    if not (_estrut_compart_ok(a) and _estrut_compart_ok(b)):
        return False
    maior = False
    for i in niveis:
        pa, pb = a[i] == "C", b[i] == "C"
        if pb and not pa:
            return False
        if pa and not pb:
            maior = True
    return maior


def _estrut_cfg(customer):
    r = q("select * from cockpit.estrut_config where customer=%s", (customer,), one=True)
    if r:
        return dict(r)
    return {"customer": customer, "leiaute": "EEFF", "tam_empresa": 2,
            "tam_unidade": 0, "tam_filial": 2, "observacao": None,
            "usa_unidade": False, "ordem": ESTRUT_ORDEM_PADRAO,
            "definido_por": None, "definido_em": None, "novo": True}


def _estrut_tam_esperado(cfg):
    t = ESTRUT_LEIAUTES.get(cfg["leiaute"], ESTRUT_LEIAUTES["EEFF"])["tam"]
    return (cfg.get("tam_empresa") or t[0]) + (cfg.get("tam_unidade") or t[1]) \
         + (cfg.get("tam_filial") or t[2])


def _estrut_alertas(cfg, empresas, filiais, tabelas):
    """As três famílias de problema que só aparecem quando alguém confere:

      1. CÓDIGO que não fecha com o leiaute (tamanho, ou filial que não começa
         pelo código da empresa dona). É o erro que só aparece na carga.
      2. Tabela DEFINIDA fora do padrão sugerido — não é erro, é decisão; entra
         como aviso para a ata da reunião, nunca como bloqueio.
      3. REGRAS da TDN (cockpit.estrut_regras): movimento mais compartilhado que
         o cadastro (1:n) e pares que têm de ser idênticos. Essa é a que quebra
         o go-live em silêncio.
    """
    niveis = _estrut_niveis(cfg["leiaute"])
    tam = _estrut_tam_esperado(cfg)
    tam_emp = cfg.get("tam_empresa") or 0
    fatias = _estrut_fatias(cfg)
    al = []
    # Sair de E-U-F é decisão do projeto, não erro de digitação - entra como
    # aviso para a ata, com a fonte, e não como bloqueio.
    if _estrut_ordem(cfg) != ESTRUT_ORDEM_PADRAO:
        al.append({"nivel": "aviso", "onde": "leiaute", "chave": _estrut_ordem(cfg),
                   "texto": "A ordem das entidades no código foge do padrão. A TOTVS "
                            "documenta o código corporativo como EEEUUUFFF (Empresa, "
                            "Unidade de Negócio e Filial) - o que varia é o tamanho de "
                            "cada nível, não a ordem. Confirme com a fábrica antes da carga.",
                   "fonte": "Central de Atendimento - SIGAFIN - gestão corporativa (ex.: EEUUFF)"})
    emp_por_id = {e["id"]: e for e in empresas}

    for e in empresas:
        if tam_emp and len(e["codigo"] or "") != tam_emp:
            al.append({"nivel": "erro", "onde": "empresa", "chave": e["codigo"],
                       "texto": f"Código da empresa com {len(e['codigo'] or '')} caractere(s); "
                                f"o leiaute {cfg['leiaute']} espera {tam_emp}."})
    for f in filiais:
        cod = f["codigo"] or ""
        if len(cod) != tam:
            al.append({"nivel": "erro", "onde": "filial", "chave": cod,
                       "texto": f"Código da filial com {len(cod)} caractere(s); "
                                f"o leiaute {cfg['leiaute']} espera {tam}."})
        # Onde o pedaço da empresa cai depende da ORDEM escolhida: com UEF ele
        # não está no começo. Conferir por posição em vez de startswith é o que
        # faz a regra continuar valendo fora do padrão.
        dona = emp_por_id.get(f["empresa_id"])
        ini, n = fatias.get(ESTRUT_NIVEL["empresa"], (0, 0))
        if n and dona and len(cod) >= ini + n and cod[ini:ini + n] != (dona["codigo"] or ""):
            al.append({"nivel": "erro", "onde": "filial", "chave": cod,
                       "texto": f"A filial é da empresa {dona['codigo']}, mas a posição "
                                f"{ini + 1}-{ini + n} do código traz '{cod[ini:ini + n]}'."})
    if not any(f.get("matriz") for f in filiais) and filiais:
        al.append({"nivel": "aviso", "onde": "filial", "chave": "—",
                   "texto": "Nenhuma filial marcada como matriz."})

    por_tab = {t["tabela"]: t for t in tabelas if t.get("compart")}
    for t in tabelas:
        if t.get("compart") and t.get("sugestao") and t["compart"] != t["sugestao"]:
            al.append({"nivel": "info", "onde": "tabela", "chave": t["tabela"],
                       "texto": f"Definida como {t['compart']} — a sugestão era {t['sugestao']}. "
                                f"Registre o porquê na observação."})
        if not t.get("compart"):
            al.append({"nivel": "aviso", "onde": "tabela", "chave": t["tabela"],
                       "texto": "Sem compartilhamento definido."})

    for r in q("select * from cockpit.estrut_regras"):
        a, b = por_tab.get(r["tab_a"]), por_tab.get(r["tab_b"])
        if not (a and b):
            continue                      # regra sobre tabela que este projeto não usa
        if r["tipo"] == "nao_mais" and _estrut_mais_compart(b["compart"], a["compart"], niveis):
            al.append({"nivel": "erro", "onde": "regra", "chave": f"{r['tab_b']} x {r['tab_a']}",
                       "texto": f"{r['tab_b']} ({b['compart']}) está MAIS compartilhada que "
                                f"{r['tab_a']} ({a['compart']}). {r['motivo']}",
                       "fonte": r["fonte"], "tabelas": [r["tab_a"], r["tab_b"]]})
        if r["tipo"] == "igual" and a["compart"] != b["compart"]:
            al.append({"nivel": "erro", "onde": "regra", "chave": f"{r['tab_a']} x {r['tab_b']}",
                       "texto": f"{r['tab_a']} ({a['compart']}) e {r['tab_b']} ({b['compart']}) "
                                f"precisam ser iguais. {r['motivo']}",
                       "fonte": r["fonte"], "tabelas": [r["tab_a"], r["tab_b"]]})
    ordem = {"erro": 0, "aviso": 1, "info": 2}
    return sorted(al, key=lambda x: (ordem.get(x["nivel"], 9), x["onde"], str(x["chave"])))


# ── Trilha de alterações e propostas (01/10/2026) ──────────────────────────
# Spec: docs/specs/2026-10-01-estrutura-alteracoes-e-propostas.md
# Dois consultores mexem na mesma definição. A trilha diz QUEM trocou o
# compartilhamento (o ✓ da linha); a proposta deixa o segundo consultor
# registrar a opinião dele SEM sobrescrever a do primeiro, e a conversa
# acontece em cima do registro, não de memória.

def _estrut_hist(tabela_id, customer, tabela, antes, depois, origem="edicao",
                 proposta_id=None):
    """Grava UMA troca real. Sem mudança, não grava: reabrir o modal e salvar
    igual não pode virar 'alterado por fulano' e acusar quem só olhou."""
    if (antes or None) == (depois or None):
        return
    execute("""insert into cockpit.estrut_tabelas_hist
                 (tabela_id, customer, tabela, compart_antes, compart_depois, origem,
                  proposta_id, alterado_por)
               values (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (tabela_id, customer, tabela, antes or None, depois or None, origem,
             proposta_id, current_user()))


def _estrut_anexa_trilha(customer, tabelas):
    """Pendura em cada tabela a trilha (mais nova primeiro) e as propostas.
    Duas queries para o cliente inteiro — por linha seriam ~130 idas ao banco."""
    hist, props = {}, {}
    for h in q("""select id, tabela_id, compart_antes, compart_depois, origem,
                         alterado_por, alterado_em
                    from cockpit.estrut_tabelas_hist where customer=%s
                   order by alterado_em desc""", (customer,)) or []:
        hist.setdefault(h["tabela_id"], []).append(h)
    for p in q("""select id, tabela_id, compart, compart_na_hora, motivo, autor, criado_em,
                         status, resolvido_por, resolvido_em, resolucao
                    from cockpit.estrut_propostas where customer=%s
                   order by criado_em desc""", (customer,)) or []:
        props.setdefault(p["tabela_id"], []).append(p)
    for t in tabelas:
        t["historico"] = hist.get(t["id"], [])
        t["propostas"] = props.get(t["id"], [])


@app.post("/api/estrutura/<customer>/proposta")
def api_estrutura_proposta(customer):
    """Abre, aplica ou descarta uma proposta de compartilhamento.
      {tabela_id, compart, motivo}            -> abre
      {id, acao: 'aplicar'|'descartar', resolucao} -> resolve
    Aplicar troca a definição E grava a trilha com origem 'proposta', para o ✓
    contar que a mudança saiu de uma discussão, não de um clique solto."""
    if (r := require_interno()):
        return r
    if (d := deny_aba(customer, "estrutura")):
        return d
    b = request.get_json(silent=True) or {}
    if b.get("id"):
        acao = b.get("acao")
        if acao not in ("aplicar", "descartar"):
            return _err(422, "Ação inválida: use aplicar ou descartar.")
        p = q("""select * from cockpit.estrut_propostas
                  where id=%s and customer=%s""", (b["id"], customer), one=True)
        if not p:
            return _err(404, "Proposta não encontrada.")
        if p["status"] != "aberta":
            return _err(409, f"Esta proposta já foi {p['status']}.")
        resolucao = (b.get("resolucao") or "").strip() or None
        if acao == "descartar" and not resolucao:
            return _err(422, "Diga por que a proposta foi descartada — é o que fica para a ata.")
        if acao == "aplicar":
            t = q("select * from cockpit.estrut_tabelas where id=%s and customer=%s",
                  (p["tabela_id"], customer), one=True)
            if not t:
                return _err(404, "A tabela da proposta não existe mais na definição.")
            execute("""update cockpit.estrut_tabelas set compart=%s, definido_por=%s,
                         definido_em=now() where id=%s""",
                    (p["compart"], current_user(), t["id"]))
            _estrut_hist(t["id"], customer, t["tabela"], t["compart"], p["compart"],
                         "proposta", p["id"])
        execute("""update cockpit.estrut_propostas set status=%s, resolvido_por=%s,
                     resolvido_em=now(), resolucao=%s where id=%s""",
                ("aplicada" if acao == "aplicar" else "descartada", current_user(),
                 resolucao, p["id"]))
        return _json({"ok": True})
    compart = (b.get("compart") or "").strip().upper()
    motivo = (b.get("motivo") or "").strip()
    if not _estrut_compart_ok(compart):
        return _err(422, "Proposta precisa de 3 posições E/C (Empresa·Unidade·Filial).")
    if not motivo:
        return _err(422, "Explique o motivo da proposta — sem ele não há o que discutir.")
    t = q("select * from cockpit.estrut_tabelas where id=%s and customer=%s and ativo",
          (b.get("tabela_id"), customer), one=True)
    if not t:
        return _err(404, "Tabela não encontrada na definição deste cliente.")
    if compart == (t["compart"] or ""):
        return _err(422, f"{t['tabela']} já está definida como {compart}.")
    execute("""insert into cockpit.estrut_propostas
                 (tabela_id, customer, tabela, compart, compart_na_hora, motivo, autor)
               values (%s,%s,%s,%s,%s,%s,%s)""",
            (t["id"], customer, t["tabela"], compart, t["compart"], motivo, current_user()))
    return _json({"ok": True})


@app.get("/api/estrutura/<customer>")
def api_estrutura(customer):
    """Tudo da aba numa requisição: sem isso a tela faria cinco chamadas e o
    consultor veria a árvore montar em pedaços na frente do cliente."""
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "estrutura")):
        return d
    cfg = _estrut_cfg(customer)
    grupos = q("select * from cockpit.estrut_grupos where customer=%s and ativo "
               "order by ordem, codigo", (customer,))
    empresas = q("select * from cockpit.estrut_empresas where customer=%s and ativo "
                 "order by ordem, codigo", (customer,))
    filiais = q("select * from cockpit.estrut_filiais where customer=%s and ativo "
                "order by ordem, codigo", (customer,))
    unidades = q("select * from cockpit.estrut_unidades where customer=%s and ativo "
                 "order by ordem, codigo", (customer,))
    tabelas = q("select * from cockpit.estrut_tabelas where customer=%s and ativo "
                "order by modulo, tabela", (customer,))
    catalogo = q("select modulo, count(*) n from cockpit.estrut_catalogo "
                 "group by modulo order by min(ordem), modulo")
    _estrut_anexa_trilha(customer, tabelas)
    # Referencia, so leitura: o que a aba Empresas ja leu da base do cliente
    # (monitemp_sm0). NAO alimenta a arvore acima - serve para o consultor ver
    # lado a lado o que foi combinado e o que a base tem. Producao na frente;
    # sem ela, a de testes, porque em projeto novo so existe a de testes.
    sm0, sm0_amb = [], None
    for amb in ("producao", "teste"):
        linhas = q("""select empresa, filial, nome_empresa, nome_filial, cnpj, leiaute,
                             sizefil, lido_em, updated_by
                        from cockpit.monitemp_sm0 where customer=%s and ambiente=%s
                       order by empresa, filial""", (customer, amb))
        if linhas:
            sm0, sm0_amb = linhas, amb
            break
    return _json({"ok": True, "customer": customer, "config": cfg,
                  "sm0": sm0, "sm0_ambiente": sm0_amb,
                  "leiautes": [{"id": k, **{x: v[x] for x in ("label", "ajuda")}}
                               for k, v in ESTRUT_LEIAUTES.items()],
                  "niveis": _estrut_niveis(cfg["leiaute"]),
                  "niveis_label": list(ESTRUT_NIVEL_LABEL),
                  "ordem": _estrut_ordem(cfg),
                  "ordem_padrao": ESTRUT_ORDEM_PADRAO,
                  # Índices dos níveis NA ORDEM DE EXIBIÇÃO. A tela percorre esta
                  # lista para desenhar as colunas; o valor continua gravado na
                  # posição canônica da SX2.
                  "ordem_niveis": [ESTRUT_LETRA[c] for c in _estrut_ordem(cfg)],
                  "ordens": [{"id": k, "label": v} for k, v in ESTRUT_ORDENS.items()],
                  "grupos": grupos, "empresas": empresas, "filiais": filiais,
                  "unidades": unidades,
                  "tabelas": tabelas, "catalogo": catalogo,
                  "alertas": _estrut_alertas(cfg, empresas, filiais, tabelas),
                  "interno": eh_interno()})


@app.get("/api/estrutura/catalogo/<modulo>")
def api_estrutura_catalogo(modulo):
    if (r := require_interno()):
        return r
    return _json({"ok": True, "modulo": modulo,
                  "tabelas": q("select * from cockpit.estrut_catalogo where modulo=%s "
                               "order by tipo desc, tabela", (modulo,))})


@app.post("/api/estrutura/<customer>/config")
def api_estrutura_config(customer):
    if (r := require_interno()):
        return r
    if (d := deny_aba(customer, "estrutura")):
        return d
    b = request.get_json(silent=True) or {}
    leiaute = (b.get("leiaute") or "EEFF").upper()
    # O campo "usa unidade de negócio" e o leiaute são a MESMA decisão vista de
    # dois lugares: marcar liga o nível, desmarcar derruba. Um só dono evita a
    # tela dizer que usa unidade enquanto o código não reserva espaço para ela.
    usa_un = bool(b.get("usa_unidade"))
    if "usa_unidade" in b:
        if usa_un and leiaute != "EEUUFF":
            leiaute = "EEUUFF"
        elif not usa_un and leiaute == "EEUUFF":
            leiaute = "EEFF"
    else:
        usa_un = leiaute == "EEUUFF"
    if leiaute not in ESTRUT_LEIAUTES:
        return _err(422, "Leiaute inválido.")
    ordem = (b.get("ordem") or ESTRUT_ORDEM_PADRAO).upper()
    if ordem not in ESTRUT_ORDENS:
        return _err(422, "Ordem inválida — use uma permutação de E, U e F.")
    t = ESTRUT_LEIAUTES[leiaute]["tam"]
    execute("""insert into cockpit.estrut_config
                 (customer, leiaute, tam_empresa, tam_unidade, tam_filial,
                  usa_unidade, ordem, observacao, definido_por, definido_em)
               values (%s,%s,%s,%s,%s,%s,%s,%s,%s, now())
               on conflict (customer) do update
                  set leiaute=excluded.leiaute, tam_empresa=excluded.tam_empresa,
                      tam_unidade=excluded.tam_unidade, tam_filial=excluded.tam_filial,
                      usa_unidade=excluded.usa_unidade, ordem=excluded.ordem,
                      observacao=excluded.observacao, definido_por=excluded.definido_por,
                      definido_em=now()""",
            (customer, leiaute,
             int(b.get("tam_empresa") or t[0]), int(b.get("tam_unidade") or t[1]),
             int(b.get("tam_filial") or t[2]), usa_un, ordem,
             (b.get("observacao") or "").strip() or None, current_user()))
    return _json({"ok": True, "config": _estrut_cfg(customer)})


def _estrut_txt(b, campo, obrig=False):
    v = (b.get(campo) or "").strip()
    if obrig and not v:
        raise ValueError(f"Informe {campo}.")
    return v or None


@app.post("/api/estrutura/<customer>/grupo")
def api_estrutura_grupo(customer):
    if (r := require_interno()):
        return r
    if (d := deny_aba(customer, "estrutura")):
        return d
    b = request.get_json(silent=True) or {}
    if b.get("excluir") and b.get("id"):
        # Inativar, não apagar: o grupo pode já ter virado decisão em ata.
        execute("update cockpit.estrut_grupos set ativo=false where id=%s and customer=%s",
                (b["id"], customer))
        return _json({"ok": True})
    try:
        codigo, nome = _estrut_txt(b, "codigo", True), _estrut_txt(b, "nome", True)
    except ValueError as e:
        return _err(422, str(e))
    if b.get("id"):
        execute("""update cockpit.estrut_grupos set codigo=%s, nome=%s, observacao=%s,
                     ordem=%s where id=%s and customer=%s""",
                (codigo, nome, _estrut_txt(b, "observacao"), int(b.get("ordem") or 0),
                 b["id"], customer))
    else:
        execute("""insert into cockpit.estrut_grupos
                     (customer, codigo, nome, observacao, ordem, created_by)
                   values (%s,%s,%s,%s,%s,%s)
                   on conflict (customer, codigo) do update
                      set nome=excluded.nome, observacao=excluded.observacao, ativo=true""",
                (customer, codigo, nome, _estrut_txt(b, "observacao"),
                 int(b.get("ordem") or 0), current_user()))
    return _json({"ok": True})


@app.post("/api/estrutura/<customer>/empresa")
def api_estrutura_empresa(customer):
    if (r := require_interno()):
        return r
    if (d := deny_aba(customer, "estrutura")):
        return d
    b = request.get_json(silent=True) or {}
    if b.get("excluir") and b.get("id"):
        execute("update cockpit.estrut_empresas set ativo=false where id=%s and customer=%s",
                (b["id"], customer))
        return _json({"ok": True})
    try:
        codigo, nome = _estrut_txt(b, "codigo", True), _estrut_txt(b, "nome", True)
    except ValueError as e:
        return _err(422, str(e))
    campos = (b.get("grupo_id") or None, codigo, nome, _estrut_txt(b, "cnpj"),
              (_estrut_txt(b, "uf") or "").upper() or None, _estrut_txt(b, "observacao"),
              int(b.get("ordem") or 0))
    if b.get("id"):
        execute("""update cockpit.estrut_empresas set grupo_id=%s, codigo=%s, nome=%s,
                     cnpj=%s, uf=%s, observacao=%s, ordem=%s
                   where id=%s and customer=%s""", campos + (b["id"], customer))
    else:
        execute("""insert into cockpit.estrut_empresas
                     (customer, grupo_id, codigo, nome, cnpj, uf, observacao, ordem, created_by)
                   values (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   on conflict (customer, codigo) do update
                      set grupo_id=excluded.grupo_id, nome=excluded.nome, cnpj=excluded.cnpj,
                          uf=excluded.uf, observacao=excluded.observacao, ativo=true""",
                (customer,) + campos + (current_user(),))
    return _json({"ok": True})


@app.post("/api/estrutura/<customer>/unidade")
def api_estrutura_unidade(customer):
    """Codificação da unidade de negócio. Pendura na empresa porque é assim que
    o código da filial se compõe; a ORDEM escolhida muda onde o pedaço da
    unidade cai dentro do código, não de quem ela é filha."""
    if (r := require_interno()):
        return r
    if (d := deny_aba(customer, "estrutura")):
        return d
    b = request.get_json(silent=True) or {}
    if b.get("excluir") and b.get("id"):
        execute("update cockpit.estrut_unidades set ativo=false where id=%s and customer=%s",
                (b["id"], customer))
        return _json({"ok": True})
    if not b.get("empresa_id"):
        return _err(422, "A unidade precisa pertencer a uma empresa.")
    try:
        codigo, nome = _estrut_txt(b, "codigo", True), _estrut_txt(b, "nome", True)
    except ValueError as e:
        return _err(422, str(e))
    cfg = _estrut_cfg(customer)
    tam_un = cfg.get("tam_unidade") or 0
    if not cfg.get("usa_unidade"):
        return _err(409, "Este cliente não usa unidade de negócio. Marque a opção no "
                         "Leiaute antes de cadastrar unidades.")
    if tam_un and len(codigo) != tam_un:
        return _err(422, f"O código da unidade tem {len(codigo)} caractere(s); o leiaute "
                         f"reserva {tam_un}.")
    campos = (b["empresa_id"], codigo, nome, _estrut_txt(b, "observacao"),
              int(b.get("ordem") or 0))
    if b.get("id"):
        execute("""update cockpit.estrut_unidades set empresa_id=%s, codigo=%s, nome=%s,
                     observacao=%s, ordem=%s
                   where id=%s and customer=%s""", campos + (b["id"], customer))
    else:
        execute("""insert into cockpit.estrut_unidades
                     (customer, empresa_id, codigo, nome, observacao, ordem, created_by)
                   values (%s,%s,%s,%s,%s,%s,%s)
                   on conflict (customer, empresa_id, codigo) do update
                      set nome=excluded.nome, observacao=excluded.observacao,
                          ordem=excluded.ordem, ativo=true""",
                (customer,) + campos + (current_user(),))
    return _json({"ok": True})


@app.post("/api/estrutura/<customer>/filial")
def api_estrutura_filial(customer):
    if (r := require_interno()):
        return r
    if (d := deny_aba(customer, "estrutura")):
        return d
    b = request.get_json(silent=True) or {}
    if b.get("excluir") and b.get("id"):
        execute("update cockpit.estrut_filiais set ativo=false where id=%s and customer=%s",
                (b["id"], customer))
        return _json({"ok": True})
    if not b.get("empresa_id"):
        return _err(422, "A filial precisa pertencer a uma empresa.")
    try:
        codigo, nome = _estrut_txt(b, "codigo", True), _estrut_txt(b, "nome", True)
    except ValueError as e:
        return _err(422, str(e))
    # Matriz é UMA por empresa: duas matrizes viram divergência silenciosa no
    # cadastro da SM0 e ninguém repara até a emissão do primeiro documento.
    if b.get("matriz"):
        execute("""update cockpit.estrut_filiais set matriz=false
                    where customer=%s and empresa_id=%s""", (customer, b["empresa_id"]))
    campos = (b["empresa_id"], codigo, _estrut_txt(b, "unidade"), nome,
              _estrut_txt(b, "cnpj"), (_estrut_txt(b, "uf") or "").upper() or None,
              _estrut_txt(b, "municipio"), bool(b.get("matriz")),
              _estrut_txt(b, "observacao"), int(b.get("ordem") or 0))
    if b.get("id"):
        execute("""update cockpit.estrut_filiais set empresa_id=%s, codigo=%s, unidade=%s,
                     nome=%s, cnpj=%s, uf=%s, municipio=%s, matriz=%s, observacao=%s, ordem=%s
                   where id=%s and customer=%s""", campos + (b["id"], customer))
    else:
        execute("""insert into cockpit.estrut_filiais
                     (customer, empresa_id, codigo, unidade, nome, cnpj, uf, municipio,
                      matriz, observacao, ordem, created_by)
                   values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   on conflict (customer, codigo) do update
                      set empresa_id=excluded.empresa_id, unidade=excluded.unidade,
                          nome=excluded.nome, cnpj=excluded.cnpj, uf=excluded.uf,
                          municipio=excluded.municipio, matriz=excluded.matriz,
                          observacao=excluded.observacao, ativo=true""",
                (customer,) + campos + (current_user(),))
    return _json({"ok": True})


@app.post("/api/estrutura/<customer>/semear")
def api_estrutura_semear(customer):
    """Traz um módulo inteiro do catálogo para a definição do cliente.
    'do nothing' no conflito de propósito: semear de novo NÃO pode apagar o que
    a consultoria já decidiu — semeadura é ponto de partida, não reset."""
    if (r := require_interno()):
        return r
    if (d := deny_aba(customer, "estrutura")):
        return d
    b = request.get_json(silent=True) or {}
    mods = [m for m in (b.get("modulos") or []) if isinstance(m, str)]
    if not mods:
        return _err(422, "Escolha ao menos um módulo.")
    linhas = q("select * from cockpit.estrut_catalogo where modulo = any(%s::text[]) "
               "order by modulo, tabela", (mods,))
    if not linhas:
        return _json({"ok": True, "incluidas": 0})
    usar_sugestao = bool(b.get("usar_sugestao", True))
    with db() as conn, conn.cursor() as cur:
        execute_values(cur,
            """insert into cockpit.estrut_tabelas
                 (customer, modulo, tabela, descricao, tipo, compart, sugestao, origem,
                  definido_por, definido_em)
               values %s on conflict (customer, modulo, tabela) do nothing""",
            [(customer, l["modulo"], l["tabela"], l["descricao"], l["tipo"],
              l["sugestao"] if usar_sugestao else None, l["sugestao"], "catalogo",
              current_user())
             for l in linhas],
            template="(%s,%s,%s,%s,%s,%s,%s,%s,%s, now())")
    return _json({"ok": True, "incluidas": len(linhas), "modulos": mods})


@app.post("/api/estrutura/<customer>/tabela")
def api_estrutura_tabela(customer):
    """Inclusão manual e edição da definição. A inclusão manual é obrigatória de
    verdade: tabela customizada (Z*) e alias de módulo que não está no catálogo
    aparecem em todo projeto, e sem isso a planilha volta a ser do Excel."""
    if (r := require_interno()):
        return r
    if (d := deny_aba(customer, "estrutura")):
        return d
    b = request.get_json(silent=True) or {}
    if b.get("excluir") and b.get("id"):
        execute("update cockpit.estrut_tabelas set ativo=false where id=%s and customer=%s",
                (b["id"], customer))
        return _json({"ok": True})
    compart = (b.get("compart") or "").strip().upper() or None
    if compart and not _estrut_compart_ok(compart):
        return _err(422, "Compartilhamento deve ter 3 posições E/C (Empresa·Unidade·Filial), "
                         "por exemplo ECC ou CCC.")
    if b.get("id"):
        antes = q("select tabela, compart from cockpit.estrut_tabelas where id=%s and customer=%s",
                  (b["id"], customer), one=True)
        if not antes:
            return _err(404, "Tabela não encontrada.")
        execute("""update cockpit.estrut_tabelas set descricao=%s, tipo=%s, compart=%s,
                     observacao=%s, definido_por=%s, definido_em=now()
                   where id=%s and customer=%s""",
                (_estrut_txt(b, "descricao"), b.get("tipo") or "cadastro", compart,
                 _estrut_txt(b, "observacao"), current_user(), b["id"], customer))
        _estrut_hist(b["id"], customer, antes["tabela"], antes["compart"], compart)
        return _json({"ok": True})
    tabela = (b.get("tabela") or "").strip().upper()
    modulo = (b.get("modulo") or "").strip()
    if not tabela or not modulo:
        return _err(422, "Informe o módulo e o nome da tabela.")
    antes = q("""select compart, ativo from cockpit.estrut_tabelas
                  where customer=%s and modulo=%s and tabela=%s""",
              (customer, modulo, tabela), one=True)
    execute("""insert into cockpit.estrut_tabelas
                 (customer, modulo, tabela, descricao, tipo, compart, origem,
                  observacao, definido_por, definido_em)
               values (%s,%s,%s,%s,%s,%s,'manual',%s,%s, now())
               on conflict (customer, modulo, tabela) do update
                  set descricao=excluded.descricao, tipo=excluded.tipo,
                      compart=excluded.compart, observacao=excluded.observacao,
                      ativo=true, definido_por=excluded.definido_por, definido_em=now()""",
            (customer, modulo, tabela, _estrut_txt(b, "descricao"),
             b.get("tipo") or "cadastro", compart, _estrut_txt(b, "observacao"),
             current_user()))
    # Inclusão nova não é "alteração" (ninguém tinha decidido antes); regravar
    # por cima de uma existente com outro compartilhamento, é.
    if antes and antes["compart"] and antes["compart"] != compart:
        novo = q("""select id from cockpit.estrut_tabelas
                     where customer=%s and modulo=%s and tabela=%s""",
                 (customer, modulo, tabela), one=True)
        _estrut_hist(novo["id"], customer, tabela, antes["compart"], compart, "manual")
    return _json({"ok": True})


# ── Coleta FASEADA: o script de Empresas não cabe numa consulta só ──────────
# O gerador monta UM BLOCO por empresa × tabela. Com 4 empresas o script passou
# de 257 KB e a REST recusa acima de ~146 KB (LIM_SQL do TSCMONITREST). O teto
# não é capricho: script desse tamanho PRENDE A LICENÇA do REST até o banco
# responder. A saída não é subir o teto — é mandar uma empresa por vez.
#
# Quem orquestra o laço é o NAVEGADOR, não esta rota: cada fase vira uma
# invocação própria da Vercel, com seus próprios 60s. Quatro leituras numa
# invocação só disputariam o mesmo orçamento e a última morreria pela metade.
# Esta rota faz UMA fase e devolve o CSV cru — não grava nada. Quem junta as
# fases e grava a medição é o painel, pelo /upload de sempre.
FASE_SQL_TETO = 140 * 1024          # abaixo do LIM_SQL do fonte, com folga
FASE_PROIBIDO = ("INSERT", "UPDATE", "DELETE", "MERGE", "DROP", "CREATE", "ALTER",
                 "TRUNCATE", "GRANT", "REVOKE", "EXECUTE", "EXEC", "CALL", "COMMIT",
                 "ROLLBACK", "INTO", "DBMS_", "UTL_", "XP_", "SP_", "OPENROWSET",
                 "OPENQUERY", "BULK")
FASE_SEP = set(" \t\r\n(),.;=<>+-*/|")


def _fase_sql_erro(sql, proibido=None):
    """Mesma regra do SqlSeguro do TSCMONITREST, repetida aqui de propósito. A
    base já recusaria — mas o SQL desta rota vem do navegador, e uma segunda
    porta trancada custa quinze linhas."""
    limpo = re.sub(r"--[^\n]*", " ", re.sub(r"/\*.*?\*/", " ", sql, flags=re.S))
    limpo = re.sub(r"'[^']*'", " ", limpo)
    limpo = re.sub(r"[\s]+", " ", limpo).strip().upper()
    if not (limpo.startswith("SELECT") or limpo.startswith("WITH")):
        return "A fase precisa começar com SELECT ou WITH (somente leitura)."
    if ";" in limpo[:-1]:
        return "Envie um único comando — remova o ';' do meio da fase."
    for palavra in (proibido or FASE_PROIBIDO):
        for m in re.finditer(re.escape(palavra), limpo):
            ant = limpo[m.start() - 1] if m.start() else " "
            dep = limpo[m.end()] if m.end() < len(limpo) else ""
            if ant in FASE_SEP and (dep == "" or dep in FASE_SEP):
                return f"Comando não permitido nesta rota: {palavra}."
    return None


@app.post("/api/protheus/<customer>/<ambiente>/fase")
def api_protheus_fase(customer, ambiente):
    """Roda UMA fase da coleta na base do cliente e devolve o CSV cru.

        POST /api/protheus/TFEHXQ00/producao/fase   {"sql": "...", "rotulo": "01"}
    """
    erro, amb = _guarda_ambiente(customer, ambiente, escrita=True)
    if erro:
        return erro
    return _fase_roda(customer, amb, request.get_json(silent=True) or {})


# Clientes que a consulta sem sessão pode ler. Lista fechada de propósito: o
# segredo do cron abre a base do cliente, e um cliente novo entra por decisão.
CONSULTA_REST_CLIENTES = ("000348D0",)


@app.post("/api/cron/consulta")
def api_cron_consulta():
    """Consulta avulsa, SÓ LEITURA, na REST da base, sem sessão do painel.

        POST /api/cron/consulta   Authorization: Bearer <CRON_SECRET>
        {"customer": "000348D0", "ambiente": "producao", "sql": "SELECT ...", "rotulo": "ct5"}

    Chamada pelo pg_net do Supabase. A credencial do Protheus é decifrada aqui e
    não sai daqui. O segredo só vale no cabeçalho: em ?secret= ele ficaria no log.
    """
    if not request.headers.get("Authorization") or not _cron_autorizado():
        return _err(401, "CRON_SECRET inválido ou ausente.")
    b = request.get_json(silent=True)
    b = b if isinstance(b, dict) else {}
    customer = str(b.get("customer") or "").strip().upper()
    amb = _amb_path(str(b.get("ambiente") or ""))
    if customer not in CONSULTA_REST_CLIENTES:
        return _err(403, "Cliente não liberado para a consulta sem sessão.")
    if not amb:
        return _err(400, "Ambiente inválido — use 'producao' ou 'teste'.")
    print(f"[consulta-rest] {customer}/{amb} rotulo={str(b.get('rotulo') or '')[:40]!r}")
    return _fase_roda(customer, amb, b)


def _fase_roda(customer, amb, b):
    """Uma leitura no /tscmonit/query, com a trava de SELECT/WITH e os tetos.
    Quem chama já autenticou."""
    cfg = _cfg_ambiente(customer, amb)
    if not cfg:
        return _err(404, f"Ambiente {amb} ainda não cadastrado para {customer}.")
    if not cfg.get("ativo"):
        return _err(409, f"Ambiente {amb} está inativo — reative antes de coletar.")

    sql = str(b.get("sql") or "").strip()
    rotulo = str(b.get("rotulo") or "fase").strip()[:40]
    if not sql:
        return _err(400, f"Fase {rotulo} chegou sem SQL.")
    if len(sql.encode("utf-8")) > FASE_SQL_TETO:
        return _err(400, f"A fase {rotulo} tem {len(sql.encode('utf-8')) // 1024} KB, "
                         f"acima do teto de {FASE_SQL_TETO // 1024} KB. Quebre em mais fases.")
    if (m := _fase_sql_erro(sql)):
        return _err(400, m)

    ini = time.time()
    try:
        heads, auth, tok, tmo = _sessao_protheus(cfg, customer, amb)
    except RuntimeError as e:
        return _err(500, str(e))
    if not tok:
        return _err(409, "Sem token cadastrado para este ambiente — a REST da base "
                         "recusa a chamada sem o X-TSC-Token.")
    teto = min(int(cfg.get("timeout_s") or 45), TIMEOUT_TETO)
    try:
        # a porta REST às vezes não abre: desiste em 5 s e tenta de novo dentro do mesmo prazo
        r = _fat_post(requests, f"{cfg['url_rest']}/query", lambda: teto - (time.time() - ini), teto,
                      json={"token": tok, "tipo": "cadastros", "sql": sql,
                            "limite": int(cfg.get("limite_linhas") or 50000)},
                      headers=heads, auth=auth,
                      params={"empresa": cfg.get("empresa") or "01",
                              "filial": cfg.get("filial") or "01"})
        dados = _json_da_resposta(r)
    except (requests.RequestException, RuntimeError) as e:
        return _err(502, f"Fase {rotulo}: falha ao chamar a base ({type(e).__name__}). "
                         f"Timeout do ambiente = {cfg.get('timeout_s')}s.")
    if r.status_code >= 400 or not dados.get("ok"):
        return _err(502, f"Fase {rotulo} — a base recusou: " + (dados.get("erro")
                    or f"HTTP {r.status_code}. {_trecho(r)}"))
    if dados.get("truncado"):
        return _err(502, f"Fase {rotulo} bateu o limite de linhas — medição truncada é "
                         "medição errada. Suba o limite no ⚙ Ambiente.")
    csv_txt = dados.get("csv") or ""
    return _json({"ok": True, "rotulo": rotulo, "csv": csv_txt,
                  "linhas": dados.get("linhas"), "bytes": len(csv_txt),
                  "duracao_ms": int((time.time() - ini) * 1000)})


# ── Compara: dicionário (SX2/SX3/SX6) entre as empresas da MESMA base ───────
# A pergunta desta tela é "as empresas desta base foram montadas iguais?". No
# Protheus o dicionário é por GRUPO DE EMPRESAS: SX2010, SX2020 e SX2030 são
# dicionários DIFERENTES, e é aí que mora a divergência que ninguém vê até o
# cliente reclamar que o campo existe numa empresa e não na outra.
#
# Transporte: o /tscmonit/query que já existe (só leitura). A agregação do X3 e
# do X6 roda NO BANCO de propósito — trazer o SX3 inteiro de três empresas são
# ~90 mil linhas, acima do limite e do tempo da função da Vercel. Volta só o que
# DIVERGE. O X2 vem inteiro porque "a tabela existe só na empresa 1 e 2" é uma
# pergunta sobre AUSÊNCIA: sem a lista completa não dá para saber quem falta.
CMP_RE_SUFIXO = re.compile(r"^SX([236])(\d{3})$")
# A 99 é a empresa de exemplo que vem no pacote do Protheus: existe em toda base
# e não é do cliente. Comparar contra ela só produz ruído — "a tabela falta na
# 99" aparecia em quase tudo e inflava a contagem de divergências. Fora antes da
# consulta, não na tela: assim nem entra no UNION e as três leituras ficam menores.
CMP_EMPRESAS_IGNORADAS = ("99",)
CMP_SQL_SUFIXOS = ("SELECT TABLE_NAME AS TABELA FROM ALL_TABLES "
                   "WHERE TABLE_NAME LIKE 'SX2%' OR TABLE_NAME LIKE 'SX3%' "
                   "OR TABLE_NAME LIKE 'SX6%' ORDER BY TABLE_NAME")


# X2_MODULO é só o número. Entram aqui os que dá para afirmar; o resto a tela
# mostra como "Módulo NN" em vez de um nome adivinhado.
CMP_MODULOS = {
    1: "ATF · Ativo Fixo", 2: "COM · Compras", 4: "EST · Estoque e Custos",
    5: "FAT · Faturamento", 6: "FIN · Financeiro", 7: "GPE · Gestão de Pessoal",
    9: "FIS · Livros Fiscais", 10: "PCP · Planejamento da Produção", 11: "VEI · Veículos",
    12: "LOJ · Controle de Lojas", 13: "TMK · Call Center", 14: "OFI · Oficina",
    16: "PON · Ponto Eletrônico", 17: "EIC · Importação", 19: "MNT · Manutenção de Ativos",
    20: "RSP · Recrutamento e Seleção", 21: "QIE · Inspeção de Entradas", 22: "QMT · Metrologia",
    24: "QDO · Controle de Documentos", 25: "QIP · Inspeção de Processos", 26: "TRM · Treinamento",
    28: "TEC · Gestão de Serviços", 29: "EEC · Exportação", 30: "EFF · Financiamento Exportação",
    31: "ECO · Contabilização do Comércio Exterior", 33: "PLS · Plano de Saúde",
    34: "CTB · Contabilidade Gerencial", 35: "MDT · Medicina e Segurança do Trabalho",
    36: "QNC · Não Conformidades", 37: "QAD · Auditoria da Qualidade",
    39: "OMS · Distribuição", 40: "CSA · Cargos e Salários", 42: "WMS · Armazém",
    43: "TMS · Transporte", 44: "PMS · Gestão de Projetos", 45: "CDA · Direitos Autorais",
    46: "ACD · Coletores de Dados", 49: "GE · Gestão Educacional", 50: "EDC · Drawback",
    51: "HSP · Gestão Hospitalar", 53: "APD · Avaliação de Desempenho", 56: "SGA · Gestão Ambiental",
    57: "PCO · Planejamento Orçamentário", 59: "GAC · Acervos", 64: "APT · Processos Trabalhistas",
    67: "AGR · Agroindústria", 69: "GCT · Gestão de Contratos", 70: "ORG · Arquitetura Organizacional",
    73: "CRM · Relacionamento com o Cliente", 76: "JURI · Gestão Jurídica", 77: "PFS · Pré-faturamento de Serviços",
    78: "GFE · Frete Embarcador", 79: "SFC · Chão de Fábrica", 84: "TAF · Automação Fiscal",
    85: "ESS · Comércio Exterior de Serviços", 87: "GCP · Gestão de Compras Públicas",
    88: "GTP · Transporte de Passageiros", 89: "TUR · Turismo",
}


def _cmp_modulos(x2, x3):
    """Carimba o módulo (do SX2) nas tabelas do SX3 e devolve {código: nome} dos
    que aparecem. O SX3 não guarda o módulo, e o SX6 também não."""
    de = {t["chave"]: t["modulo"] for t in x2}
    for t in x3:
        t["modulo"] = de.get(t["arquivo"], "0")
    usados = {t["modulo"] for t in x2} | {t["modulo"] for t in x3}
    return {m: "Sem módulo" if m == "0" else CMP_MODULOS.get(int(m), f"Módulo {m}")
            for m in usados}


def _cmp_union(sufixos, corpo):
    return "\n  UNION ALL\n".join(corpo(s) for s in sufixos)


def _cmp_sql_x2(sufixos):
    corpo = lambda s: (
        f"  SELECT '{s}' AS EMP, RTRIM(X2_CHAVE) AS CHAVE, RTRIM(X2_NOME) AS NOME, "
        f"RTRIM(X2_ARQUIVO) AS ARQ, RTRIM(X2_MODOEMP) AS MODOEMP, "
        f"RTRIM(X2_MODOUN) AS MODOUN, RTRIM(X2_MODO) AS MODO, "
        f"TO_CHAR(X2_MODULO) AS MODULO "
        f"FROM SX2{s} WHERE D_E_L_E_T_ = ' '")
    return ("WITH T AS (\n" + _cmp_union(sufixos, corpo) + "\n)\n"
            "SELECT CHAVE, EMP, NOME, ARQ, MODOEMP, MODOUN, MODO, MODULO FROM T "
            "ORDER BY CHAVE, EMP")


def _cmp_sql_x3(sufixos):
    """Campos por tabela. Só volta (arquivo, campo) que falta em alguma empresa
    OU que muda de tipo/tamanho/decimal entre elas — o resto é ruído."""
    corpo = lambda s: (
        f"  SELECT '{s}' AS EMP, RTRIM(X3_ARQUIVO) AS ARQ, RTRIM(X3_CAMPO) AS CAMPO, "
        f"RTRIM(X3_TIPO) AS TIPO, TO_CHAR(X3_TAMANHO) AS TAM, "
        f"TO_CHAR(X3_DECIMAL) AS DECIMAIS, RTRIM(SUBSTR(X3_TITULO, 1, 40)) AS TITULO "
        f"FROM SX3{s} WHERE D_E_L_E_T_ = ' '")
    return ("WITH T AS (\n" + _cmp_union(sufixos, corpo) + "\n),\n"
            "A AS (SELECT ARQ, CAMPO, COUNT(DISTINCT EMP) AS EMPS, "
            "COUNT(DISTINCT TIPO || '/' || TAM || '/' || DECIMAIS) AS VARI "
            "FROM T GROUP BY ARQ, CAMPO)\n"
            "SELECT T.ARQ, T.CAMPO, T.EMP, T.TIPO, T.TAM, T.DECIMAIS, T.TITULO "
            "FROM T JOIN A ON A.ARQ = T.ARQ AND A.CAMPO = T.CAMPO "
            f"WHERE A.EMPS < {len(sufixos)} OR A.VARI > 1 "
            "ORDER BY T.ARQ, T.CAMPO, T.EMP")


def _cmp_sql_x6(sufixos):
    """Parâmetros. Divergência vem em três sabores, nesta ordem: o parâmetro não
    existe na empresa; existe com compartilhamento diferente (X6_FIL em branco =
    vale para todas as filiais, preenchido = só naquela); existe com conteúdo
    diferente. O ';' do conteúdo vira ',' porque o transporte é CSV com ';'."""
    cont = "RTRIM(REPLACE(REPLACE(SUBSTR(X6_CONTEUD, 1, 180), ';', ','), CHR(10), ' '))"
    corpo = lambda s: (
        f"  SELECT '{s}' AS EMP, RTRIM(X6_VAR) AS PARAM, RTRIM(X6_FIL) AS FIL, "
        f"RTRIM(X6_TIPO) AS TIPO, {cont} AS CONTEUDO, "
        f"RTRIM(SUBSTR(X6_DESCRIC, 1, 60)) AS DESCR "
        f"FROM SX6{s} WHERE D_E_L_E_T_ = ' '")
    return ("WITH T AS (\n" + _cmp_union(sufixos, corpo) + "\n),\n"
            "A AS (SELECT PARAM, COUNT(DISTINCT EMP) AS EMPS, COUNT(DISTINCT FIL) AS FILS, "
            "COUNT(DISTINCT CONTEUDO) AS CONTS FROM T GROUP BY PARAM)\n"
            "SELECT T.PARAM, T.EMP, T.FIL, T.TIPO, T.CONTEUDO, T.DESCR "
            "FROM T JOIN A ON A.PARAM = T.PARAM "
            f"WHERE A.EMPS < {len(sufixos)} OR A.FILS > 1 OR A.CONTS > 1 "
            "ORDER BY T.PARAM, T.EMP, T.FIL")


def _cmp_cel(linha, i):
    return (linha[i] if i < len(linha) and linha[i] is not None else "").strip()


def _cmp_agrega_x2(linhas, sufixos):
    itens = {}
    for ln in linhas[1:]:
        chave = _cmp_cel(ln, 0)
        if not chave:
            continue
        it = itens.setdefault(chave, {"chave": chave, "nome": _cmp_cel(ln, 2),
                                      "arquivo": _cmp_cel(ln, 3), "modulo": "0",
                                      "empresas": {}})
        mod = _cmp_cel(ln, 7)
        if it["modulo"] == "0" and mod.isdigit():
            it["modulo"] = str(int(mod))
        it["empresas"][_cmp_cel(ln, 1)] = (_cmp_cel(ln, 4) + _cmp_cel(ln, 5)
                                           + _cmp_cel(ln, 6))
        it["nome"] = it["nome"] or _cmp_cel(ln, 2)
    saida = []
    for it in itens.values():
        presentes = [s for s in sufixos if s in it["empresas"]]
        modos = {it["empresas"][s] for s in presentes}
        it["presentes"] = presentes
        it["falta_em"] = [s for s in sufixos if s not in it["empresas"]]
        it["modo_diverge"] = len(modos) > 1
        saida.append(it)
    saida.sort(key=lambda x: x["chave"])
    return saida


def _cmp_agrega_x3(linhas, sufixos):
    tab = {}
    for ln in linhas[1:]:
        arq, campo, emp = _cmp_cel(ln, 0), _cmp_cel(ln, 1), _cmp_cel(ln, 2)
        if not arq or not campo:
            continue
        t = tab.setdefault(arq, {"arquivo": arq, "campos": {}})
        c = t["campos"].setdefault(campo, {"campo": campo, "titulo": _cmp_cel(ln, 6),
                                           "empresas": {}})
        c["empresas"][emp] = {"tipo": _cmp_cel(ln, 3), "tamanho": _cmp_cel(ln, 4),
                              "decimal": _cmp_cel(ln, 5)}
        c["titulo"] = c["titulo"] or _cmp_cel(ln, 6)
    saida = []
    for t in tab.values():
        campos = []
        for c in t["campos"].values():
            c["falta_em"] = [s for s in sufixos if s not in c["empresas"]]
            fmts = {f"{v['tipo']}/{v['tamanho']}/{v['decimal']}" for v in c["empresas"].values()}
            c["formato_diverge"] = len(fmts) > 1
            campos.append(c)
        campos.sort(key=lambda x: x["campo"])
        t["campos"] = campos
        t["ausentes"] = sum(1 for c in campos if c["falta_em"])
        t["formatos"] = sum(1 for c in campos if c["formato_diverge"])
        saida.append(t)
    saida.sort(key=lambda x: x["arquivo"])
    return saida


def _cmp_agrega_x6(linhas, sufixos):
    itens = {}
    for ln in linhas[1:]:
        param = _cmp_cel(ln, 0)
        if not param:
            continue
        it = itens.setdefault(param, {"param": param, "descricao": _cmp_cel(ln, 5),
                                      "empresas": {}})
        it["empresas"].setdefault(_cmp_cel(ln, 1), []).append(
            {"filial": _cmp_cel(ln, 2), "tipo": _cmp_cel(ln, 3),
             "conteudo": _cmp_cel(ln, 4)})
        it["descricao"] = it["descricao"] or _cmp_cel(ln, 5)
    saida = []
    for it in itens.values():
        it["falta_em"] = [s for s in sufixos if s not in it["empresas"]]
        # Compartilhamento = o CONJUNTO de filiais em que o parâmetro existe.
        # Empresa com {''} tem o parâmetro global; {'0101'} tem só numa filial.
        compart = {s: sorted({r["filial"] for r in rs})
                   for s, rs in it["empresas"].items()}
        it["compartilhamento"] = compart
        it["compart_diverge"] = len({tuple(v) for v in compart.values()}) > 1
        conteudos = {r["conteudo"] for rs in it["empresas"].values() for r in rs}
        it["conteudo_diverge"] = len(conteudos) > 1
        saida.append(it)
    saida.sort(key=lambda x: x["param"])
    return saida


def _cmp_abre(customer, amb):
    """(cfg, sessão) do ambiente, ou (None, resposta de erro) pronta para devolver."""
    cfg = _cfg_ambiente(customer, amb)
    if not cfg:
        return None, _err(404, f"Ambiente {amb} ainda não cadastrado para {customer} — "
                               "preencha a REST em ⚙ Ambiente antes de comparar.")
    if not cfg.get("ativo"):
        return None, _err(409, f"Ambiente {amb} está inativo.")
    banco = (cfg.get("banco") or "").lower()
    if banco and banco != "oracle":
        return None, _err(409, "A comparação de dicionário só tem SQL de Oracle por enquanto; "
                               f"o ambiente {amb} está cadastrado como {banco}.")
    try:
        sessao = _sessao_protheus(cfg, customer, amb)
    except RuntimeError as e:
        return None, _err(500, str(e))
    if not sessao[2]:
        return None, _err(409, f"Sem token cadastrado para o ambiente {amb} — a REST da base "
                               "recusa a chamada sem o X-TSC-Token.")
    return cfg, sessao


def _cmp_prazo(cfg, ini):
    return ini + min(int(cfg.get("timeout_s") or 45), TIMEOUT_TETO)


def _cmp_roda(cfg, sessao, prazo, sql, rotulo, le_csv):
    """Um SELECT na REST da base. Truncado é erro, nunca resultado parcial."""
    heads, auth, tok, _ = sessao
    resta = prazo - time.time()
    if resta < 5:
        raise RuntimeError(
            f"Tempo esgotado antes de ler {rotulo}. A função da Vercel morre em 60s "
            "— rode numa base com menos empresas ou fora do horário de pico.")
    r = requests.post(f"{cfg['url_rest']}/query",
                      json={"token": tok, "tipo": "cadastros", "sql": sql,
                            "limite": int(cfg.get("limite_linhas") or 50000)},
                      headers=heads, auth=auth,
                      params={"empresa": cfg.get("empresa") or "01",
                              "filial": cfg.get("filial") or "01"},
                      timeout=max(5, int(resta)))
    dados = _json_da_resposta(r)
    if r.status_code >= 400 or not dados.get("ok"):
        raise RuntimeError(dados.get("erro")
                           or f"HTTP {r.status_code} ao ler {rotulo}: {_trecho(r)}")
    if dados.get("truncado"):
        raise RuntimeError(f"{rotulo} bateu o limite de linhas — comparação truncada é "
                           "comparação errada. Suba o limite no ⚙ Ambiente.")
    return le_csv(dados.get("csv") or "")


def _cmp_sufixos(linhas):
    """(completos, parciais). Só compara o sufixo que tem os TRÊS dicionários:
    um SX3 sem o SX2 do mesmo grupo é sobra de migração, não empresa."""
    por_dic = {"2": set(), "3": set(), "6": set()}
    for ln in linhas[1:]:
        m = CMP_RE_SUFIXO.match(_cmp_cel(ln, 0).upper())
        if m and m.group(2)[:-1] not in CMP_EMPRESAS_IGNORADAS:
            por_dic[m.group(1)].add(m.group(2))
    completos = por_dic["2"] & por_dic["3"] & por_dic["6"]
    todos = por_dic["2"] | por_dic["3"] | por_dic["6"]
    return sorted(completos), sorted(todos - completos)


# ── Compara: Testes × Produção ──────────────────────────────────────────────
# São dois bancos, cada um com a sua REST: não há UNION possível e o SX3 (180 mil
# linhas por base na Dígitro) não cabe no limite nem nos 50s. Por isso o SX3 vai
# em dois passos: uma MARCA por tabela (quantidade + soma de ORA_HASH dos campos),
# calculada em cada banco, e depois os campos só das tabelas em que ela difere.
CMP_BASES = (("teste", "Testes", "Base de Testes"),
             ("producao", "Produção", "Base Produção"))


def _cmp_sql_x3_marca(s):
    return ("SELECT RTRIM(X3_ARQUIVO) AS ARQ, COUNT(*) AS QTD, "
            "TO_CHAR(SUM(ORA_HASH(RTRIM(X3_CAMPO) || '/' || RTRIM(X3_TIPO) || '/' || "
            "TO_CHAR(X3_TAMANHO) || '/' || TO_CHAR(X3_DECIMAL)))) AS MARCA "
            f"FROM SX3{s} WHERE D_E_L_E_T_ = ' ' GROUP BY RTRIM(X3_ARQUIVO) ORDER BY 1")


def _cmp_sql_x3_campos(s, tabelas):
    # Oracle recusa lista IN com mais de mil itens (ORA-01795).
    lotes = [tabelas[i:i + 900] for i in range(0, len(tabelas), 900)]
    filtro = " OR ".join("X3_ARQUIVO IN (" + ",".join(f"'{t}'" for t in lt) + ")"
                         for lt in lotes)
    return ("SELECT RTRIM(X3_ARQUIVO) AS ARQ, RTRIM(X3_CAMPO) AS CAMPO, '-' AS EMP, "
            "RTRIM(X3_TIPO) AS TIPO, TO_CHAR(X3_TAMANHO) AS TAM, "
            "TO_CHAR(X3_DECIMAL) AS DECIMAIS, RTRIM(SUBSTR(X3_TITULO, 1, 40)) AS TITULO "
            f"FROM SX3{s} WHERE D_E_L_E_T_ = ' ' AND ({filtro}) ORDER BY 1, 2")


def _cmp_x3_tabelas(marcas, x2):
    """Tabelas cujo SX3 difere. A que falta no SX2 de uma base fica de fora: o
    bloco do SX2 já diz isso, e repetir todos os campos dela só faz ruído."""
    m = [{_cmp_cel(ln, 0): (_cmp_cel(ln, 1), _cmp_cel(ln, 2)) for ln in marcas[b][1:]}
         for b, _, _ in CMP_BASES]
    so_num_lado = {t["chave"] for t in x2 if t["falta_em"]}
    return sorted(a for a in set(m[0]) | set(m[1])
                  if AUD_RE_ALIAS.match(a) and a not in so_num_lado
                  and m[0].get(a) != m[1].get(a))


def _cmp_junta(por_base, col):
    """Uma lista só, com a base na coluna que os agregadores leem como empresa."""
    saida = [[]]
    for b, _, _ in CMP_BASES:
        for ln in por_base[b][1:]:
            ln = list(ln)
            if len(ln) > col:
                ln[col] = b
                saida.append(ln)
    return saida


def _cmp_x6_bases(x6):
    """Entre bases o conteúdo se compara filial a filial: um parâmetro com um
    valor em cada filial, igual nos dois lados, NÃO diverge."""
    saida = []
    for it in x6:
        if not it["falta_em"]:
            t, p = ({r["filial"]: r["conteudo"] for r in it["empresas"][b]}
                    for b, _, _ in CMP_BASES)
            it["conteudo_diverge"] = any(t[f] != p[f] for f in set(t) & set(p))
        else:
            it["conteudo_diverge"] = False
        if it["falta_em"] or it["compart_diverge"] or it["conteudo_diverge"]:
            saida.append(it)
    return saida


def _cmp_entre_bases(customer, grupo):
    from concurrent.futures import ThreadPoolExecutor
    ini = time.time()
    bases = {}
    for b, _, _ in CMP_BASES:
        cfg, sessao = _cmp_abre(customer, b)
        if cfg is None:
            return sessao
        bases[b] = (cfg, sessao, _cmp_prazo(cfg, ini))
    cols = [b for b, _, _ in CMP_BASES]
    nomes = {b: nome for b, _, nome in CMP_BASES}

    def le(b, sql, rotulo):
        try:
            return _cmp_roda(*bases[b], sql, f"{rotulo} ({nomes[b]})", _aud_csv)
        except requests.RequestException as e:
            raise RuntimeError(f"Falha ao chamar a {nomes[b]}: {type(e).__name__}. "
                               f"Timeout do ambiente = {bases[b][0].get('timeout_s')}s.")

    def nas_duas(pool, sql, rotulo):
        fs = {b: pool.submit(le, b, sql, rotulo) for b in cols}
        return {b: f.result() for b, f in fs.items()}

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            achados = {b: _cmp_sufixos(v) for b, v in
                       nas_duas(pool, CMP_SQL_SUFIXOS, "a lista de dicionários").items()}
            comuns = sorted(set(achados["teste"][0]) & set(achados["producao"][0]))
            if not comuns:
                return _err(409, "Nenhum grupo de empresas tem o dicionário completo "
                                 "(SX2/SX3/SX6) nas duas bases. "
                                 f"Testes: {', '.join(achados['teste'][0]) or 'nenhum'}; "
                                 f"Produção: {', '.join(achados['producao'][0]) or 'nenhum'}.")
            padrao = f"{bases['producao'][0].get('empresa') or '01'}0"
            suf = grupo or (padrao if padrao in comuns else comuns[0])
            if suf not in comuns:
                return _err(400, f"Grupo {suf} não existe nas duas bases — "
                                 f"use um destes: {', '.join(comuns)}.")
            x2 = _cmp_agrega_x2(_cmp_junta(nas_duas(pool, _cmp_sql_x2([suf]), "o SX2"), 1), cols)
            tabs = _cmp_x3_tabelas(nas_duas(pool, _cmp_sql_x3_marca(suf), "a marca do SX3"), x2)
            x3 = []
            if tabs:
                x3 = _cmp_agrega_x3(_cmp_junta(
                    nas_duas(pool, _cmp_sql_x3_campos(suf, tabs), "o SX3"), 2), cols)
                for t in x3:
                    t["campos"] = [c for c in t["campos"] if c["falta_em"] or c["formato_diverge"]]
                x3 = [t for t in x3 if t["campos"]]
            div2 = [t for t in x2 if t["falta_em"] or t["modo_diverge"]]
            modulos = _cmp_modulos(x2, x3)
            modulos = {m: n for m, n in modulos.items()
                       if m in {t["modulo"] for t in div2 + x3}}
            x6l = nas_duas(pool, _aud_sql_x6(suf, "oracle"), "o SX6")
            x6 = _cmp_x6_bases(_cmp_agrega_x6(
                [[]] + [[r["param"], b, r["fil"], r["tipo"], r["conteudo"], r["descricao"]]
                        for b in cols for r in _aud_parse_x6(x6l[b])], cols))
    except RuntimeError as e:
        return _err(502, str(e))

    return _json({
        "ok": True, "customer": customer, "ambiente": "ambas",
        "environment": " × ".join(bases[b][0].get("environment") or nomes[b] for b in cols),
        "lido_em_ts": int(time.time()),
        "duracao_ms": int((time.time() - ini) * 1000),
        # Mesmo formato da comparação entre empresas: cada base é uma coluna.
        "empresas": [{"sufixo": b, "codigo": rot, "nome": nome} for b, rot, nome in CMP_BASES],
        "grupo": suf, "grupos": comuns,
        "sufixos_parciais": sorted(set(achados["teste"][1]) | set(achados["producao"][1])),
        # Só o que diverge: são ~11 mil tabelas, e as iguais pesariam na tela à toa.
        "x2_total": len(x2),
        "x2": div2, "modulos": modulos,
        "x3": x3, "x6": x6,
    })


@app.post("/api/estrutura/<customer>/comparar")
def api_estrutura_comparar(customer):
    """Lê SX2/SX3/SX6 e devolve as divergências.

        POST /api/estrutura/TFEHXQ00/comparar?ambiente=producao  (entre as empresas da base)
        POST /api/estrutura/TFEHXQ00/comparar?ambiente=ambas[&grupo=010]  (Testes × Produção)
    """
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    if (d := deny_aba(customer, "compara")):
        return d
    pedido = (request.args.get("ambiente") or "producao").strip().lower()
    if pedido == "ambas":
        grupo = (request.args.get("grupo") or "").strip()
        if grupo and not re.fullmatch(r"\d{3}", grupo):
            return _err(400, "Grupo inválido — use os 3 dígitos do sufixo, como 010.")
        return _cmp_entre_bases(customer, grupo)
    amb = _amb_path(pedido)
    if not amb:
        return _err(400, "Ambiente inválido — use 'producao', 'teste' ou 'ambas'.")
    ini = time.time()
    cfg, sessao = _cmp_abre(customer, amb)
    if cfg is None:
        return sessao
    prazo = _cmp_prazo(cfg, ini)

    def roda(sql, rotulo):
        return _cmp_roda(cfg, sessao, prazo, sql, rotulo, _proto_linhas_csv)

    try:
        sufixos, parciais = _cmp_sufixos(roda(CMP_SQL_SUFIXOS, "a lista de dicionários"))
        if len(sufixos) < 2:
            return _err(409, "Esta base tem só um grupo de empresas com dicionário completo "
                             f"({', '.join(sufixos) or 'nenhum'}), então não há outra empresa "
                             "para comparar. Para comparar as duas bases, escolha "
                             "'Testes × Produção'.")
        x2 = _cmp_agrega_x2(roda(_cmp_sql_x2(sufixos), "o SX2"), sufixos)
        x3 = _cmp_agrega_x3(roda(_cmp_sql_x3(sufixos), "o SX3"), sufixos)
        x6 = _cmp_agrega_x6(roda(_cmp_sql_x6(sufixos), "o SX6"), sufixos)
        modulos = _cmp_modulos(x2, x3)
    except requests.RequestException as e:
        return _err(502, f"Falha ao chamar a base: {type(e).__name__}. "
                         f"Timeout do ambiente = {cfg.get('timeout_s')}s.")
    except RuntimeError as e:
        return _err(502, str(e))

    return _json({
        "ok": True, "customer": customer, "ambiente": amb,
        "url_rest": cfg.get("url_rest"), "environment": cfg.get("environment"),
        # Epoch, não string: o servidor roda em UTC na Vercel e quem precisa da
        # hora de Florianópolis é a tela — ela formata no fuso do navegador.
        "lido_em_ts": int(time.time()),
        "duracao_ms": int((time.time() - ini) * 1000),
        # sufixo 010 = grupo de empresas 01; o nome vem do SM0 que a aba já tem.
        "empresas": [{"sufixo": s, "codigo": s[:-1]} for s in sufixos],
        "sufixos_parciais": parciais, "modulos": modulos,
        "x2": x2, "x3": x3, "x6": x6,
    })


# ============================================================================
#  ABA AUDITORIA DE TABELAS — compartilhamento (SX2) e volume, Teste × Produção
# ============================================================================
# Nasceu no ticket #00019592 da Cresol (Configurador de Tributos): a cliente
# mandou um De/Para de compartilhamento e a pergunta passou a ser TRÊS, e não
# uma — como está na base de Testes, como está na de Produção, e o quanto cada
# base ainda falta para chegar no alvo combinado na aba Estrutura.
#
#   Estrutura  → o ALVO (cockpit.estrut_tabelas.compart), digitado pela consultoria
#   Empresas   → mede UMA base por vez, pela SM0, com o foco na carga
#   Compara    → empresas da MESMA base, ao vivo, sem guardar
#   Auditoria  → as DUAS bases lado a lado, contra o alvo, com volume por filial
#
# GUARDA cada coleta (cockpit.audtab_*), ao contrário da Compara: as duas bases
# são lidas em momentos diferentes (cada uma tem a sua REST), e a comparação só
# existe se a primeira leitura ainda estiver lá quando a segunda chegar. Guardar
# também é o que dá o acompanhamento — "quantos registros faltam converter" tem
# de cair de uma coleta para a outra.
#
# Transporte: o MESMO /tscmonit/query (só leitura), DUAS chamadas por base:
#   1) SX2 das tabelas do escopo + existência física + existência do campo filial
#   2) contagem por conteúdo do campo filial, um bloco estático por tabela que
#      existe — tabela ausente nem entra, então nunca derruba a consulta.

AUD_RE_ALIAS = re.compile(r"^[A-Z0-9]{3}$")
AUD_RE_ARQ = re.compile(r"^[A-Z0-9_]{3,30}$")

# Famílias do Configurador de Tributos (FISA170) — só RÓTULO de agrupamento na
# tela. Tabela fora daqui cai no módulo que a aba Estrutura deu a ela.
AUD_FAMILIAS = [
    ("Regras fiscais · Cadastros", "F29 F2A CIQ CIR CI2 CIS CIT CIU CIV CIX CIY CJ0 CJ1 CJ4 CJ5 CJ6 CJ7 F0R CKB CJN CL1"),
    ("Regras fiscais · Perfis", "F20 F21 F22 F23 F24 F25 F26 CIO CKC CK4 CI6"),
    ("Regras fiscais · Regras de cálculo", "F27 F28 F2B CIN CJ2 CK3 CK5 FK5"),
    ("Regras fiscais · Ajuste de lançamento", "CJ8 CJ9 CJA"),
    ("Regras fiscais · IPM", "CKD CKE CKF"),
    ("Regras fiscais · Mensagens", "CK6 CK7 CK8 CK9"),
    ("Regras fiscais · Apuração", "F2N F2G"),
    ("Regras financeiras", "FKL FKV FOV F0V F7R FKS FOS F0S F7S FKN FKP FKO FKT FOT F0T FKU FOU F0U FKK FOO F0O"),
    ("Regras de estoque/custos", "D4H"),
]
AUD_FAMILIA_DE = {t: g for g, ts in AUD_FAMILIAS for t in ts.split()}

# Lidas SEMPRE, mesmo fora do escopo. Estruturais: a TDN (FISA170) proíbe mudar
# o compartilhamento — a aba só vigia se Teste e Produção continuam iguais.
# Referência: os cadastros que os perfis apontam (F22 → SA1/SA2, F24 → SB1).
AUD_ESTRUTURAIS = ["F2D", "F2F", "F2H", "F2I", "F2J", "F2K", "F2L", "F2M", "CJ3"]
AUD_REFERENCIA = ["SA1", "SA2", "SB1", "SB5", "SED", "SF4"]
# Perfil × cadastro que ele referencia: perfil MAIS exclusivo que o cadastro faz
# o cadastro não gravar (caso do fornecedor da Cresol em 08/10/2026).
AUD_PERFIL_X_CADASTRO = [("F22", "SA1"), ("F22", "SA2"), ("F24", "SB1")]
AUD_PERFIS = ["F20", "F21", "F22", "F23", "F24", "F25", "F26", "CIO", "CKC", "CK4", "CI6"]
AUD_REGRAS_CIN = ["F27", "F28", "F2B", "CIN", "CJ2"]


def _aud_variantes(alias):
    """FOV/FOS/FOT/FOU/FOO do levantamento da Cresol podem ser F0V… (zero).
    Lê as duas grafias; a tela mostra qual existe."""
    if len(alias) == 3 and alias[0] == "F" and alias[1] == "O":
        return [alias, "F0" + alias[2]]
    return [alias]


def _aud_escopo(customer):
    rows = q("""select modulo, tabela, descricao, compart, observacao, id
                  from cockpit.estrut_tabelas
                 where customer=%s and ativo
                 order by modulo, tabela""", (customer,))
    escopo, vistos = [], set()
    for r in rows:
        t = (r["tabela"] or "").strip().upper()
        if not AUD_RE_ALIAS.match(t) or t in vistos:
            continue
        vistos.add(t)
        escopo.append({"tabela": t, "descricao": r["descricao"], "alvo": r["compart"],
                       "modulo": r["modulo"], "observacao": r["observacao"],
                       "tabela_id": str(r["id"]), "papel": "escopo",
                       "grupo": AUD_FAMILIA_DE.get(t) or r["modulo"]})
    # Uma faixa por família, na ordem do FISA170: ordenar só por módulo/tabela
    # repetiria a faixa "Perfis" duas vezes na tela.
    ordem = {g: i for i, (g, _ts) in enumerate(AUD_FAMILIAS)}
    escopo.sort(key=lambda e: (ordem.get(e["grupo"], len(ordem)), e["grupo"] or "", e["tabela"]))
    for lista, papel, grupo in ((AUD_ESTRUTURAIS, "estrutural", "Estruturais · não alterar (FISA170)"),
                                (AUD_REFERENCIA, "referencia", "Cadastros de referência")):
        for t in lista:
            if t not in vistos:
                vistos.add(t)
                escopo.append({"tabela": t, "descricao": None, "alvo": None, "modulo": None,
                               "observacao": None, "tabela_id": None, "papel": papel,
                               "grupo": grupo})
    return escopo


def _aud_aliases(escopo):
    out = []
    for e in escopo:
        for v in _aud_variantes(e["tabela"]):
            if v not in out:
                out.append(v)
    return out


def _aud_sufixo(cfg):
    s = (cfg.get("sufixo") or "").strip()
    if re.match(r"^\d{3}$", s):
        return s
    emp = re.sub(r"\D", "", cfg.get("empresa") or "01")[:2] or "01"
    return emp.zfill(2) + "0"


def _aud_sql_sx2(aliases, sufixo, banco):
    """Passo 1. Uma linha por tabela do escopo que está na SX2, com a existência
    física e a do campo filial resolvidas NO BANCO — o passo 2 só cita tabela e
    coluna que existem, e por isso não derruba a consulta inteira (ORA-00904)."""
    lista = ",".join(f"'{a}'" for a in aliases)
    if banco == "mssql":
        # COLLATE DATABASE_DEFAULT nos DOIS lados: a SX2 do Protheus costuma vir
        # em Latin1_General_BIN e o catálogo (sys.tables/sys.columns) na
        # collation do banco — sem isso dá erro 468 "Cannot resolve the
        # collation conflict" (base de Testes da Cresol, 21/10/2026).
        fil = ("(CASE WHEN LEFT(X.X2_CHAVE,1) = 'S' THEN SUBSTRING(X.X2_CHAVE,2,2) "
               "ELSE RTRIM(X.X2_CHAVE) END + '_FILIAL') COLLATE DATABASE_DEFAULT")
        return (f"SELECT RTRIM(X.X2_CHAVE) AS CHAVE, RTRIM(X.X2_NOME) AS NOME, "
                f"RTRIM(X.X2_ARQUIVO) AS ARQ, X.X2_MODOEMP AS MODOEMP, X.X2_MODOUN AS MODOUN, "
                f"X.X2_MODO AS MODO, "
                f"(SELECT COUNT(*) FROM sys.tables T WHERE T.name COLLATE DATABASE_DEFAULT = "
                f"RTRIM(X.X2_ARQUIVO) COLLATE DATABASE_DEFAULT) AS EXISTE, "
                f"(SELECT COUNT(*) FROM sys.columns C WHERE C.object_id = OBJECT_ID(RTRIM(X.X2_ARQUIVO)) "
                f"AND C.name COLLATE DATABASE_DEFAULT = {fil}) AS TEMFIL "
                f"FROM SX2{sufixo} X WHERE X.D_E_L_E_T_ = ' ' AND X.X2_CHAVE IN ({lista}) "
                f"ORDER BY X.X2_CHAVE")
    fil = ("CASE WHEN SUBSTR(X.X2_CHAVE,1,1) = 'S' THEN SUBSTR(X.X2_CHAVE,2,2) "
           "ELSE RTRIM(X.X2_CHAVE) END || '_FILIAL'")
    return (f"SELECT RTRIM(X.X2_CHAVE) AS CHAVE, RTRIM(X.X2_NOME) AS NOME, "
            f"RTRIM(X.X2_ARQUIVO) AS ARQ, X.X2_MODOEMP AS MODOEMP, X.X2_MODOUN AS MODOUN, "
            f"X.X2_MODO AS MODO, "
            f"(SELECT COUNT(*) FROM ALL_TABLES T WHERE T.TABLE_NAME = RTRIM(X.X2_ARQUIVO) "
            f"AND T.OWNER = SYS_CONTEXT('USERENV','CURRENT_SCHEMA')) AS EXISTE, "
            f"(SELECT COUNT(*) FROM ALL_TAB_COLUMNS C WHERE C.TABLE_NAME = RTRIM(X.X2_ARQUIVO) "
            f"AND C.OWNER = SYS_CONTEXT('USERENV','CURRENT_SCHEMA') "
            f"AND C.COLUMN_NAME = {fil}) AS TEMFIL "
            f"FROM SX2{sufixo} X WHERE X.D_E_L_E_T_ = ' ' AND X.X2_CHAVE IN ({lista}) "
            f"ORDER BY X.X2_CHAVE")


def _aud_campo_filial(alias):
    return (alias[1:3] if alias.startswith("S") else alias) + "_FILIAL"


def _aud_sql_contagem(tabelas):
    """Passo 2. `tabelas` = [(alias, arquivo, tem_filial)] só das que EXISTEM.
    Sem campo filial a tabela ainda é contada, com a filial '*'."""
    blocos = []
    for alias, arq, temfil in tabelas:
        if temfil:
            cf = _aud_campo_filial(alias)
            blocos.append(f"SELECT '{alias}' AS TABELA, {cf} AS FILIAL, COUNT(*) AS QTD "
                          f"FROM {arq} WHERE D_E_L_E_T_ = ' ' GROUP BY {cf}")
        else:
            blocos.append(f"SELECT '{alias}' AS TABELA, '*' AS FILIAL, COUNT(*) AS QTD "
                          f"FROM {arq} WHERE D_E_L_E_T_ = ' ' HAVING COUNT(*) > 0")
    return "\nUNION ALL\n".join(blocos)


def _aud_int(v):
    try:
        return int(float(str(v).strip() or 0))
    except ValueError:
        return 0


def _aud_parse_sx2(linhas):
    """CSV do passo 1 → {alias: {...}}. A 1ª linha é o cabeçalho."""
    if not linhas:
        return {}
    cab = [c.strip().upper() for c in linhas[0]]
    idx = {c: i for i, c in enumerate(cab)}
    cel = lambda ln, c: _cmp_cel(ln, idx[c]) if c in idx else ""
    out = {}
    for ln in linhas[1:]:
        a = cel(ln, "CHAVE").upper()
        if not AUD_RE_ALIAS.match(a):
            continue
        modo = (cel(ln, "MODOEMP") or "?")[:1] + (cel(ln, "MODOUN") or "?")[:1] + (cel(ln, "MODO") or "?")[:1]
        out[a] = {"nome": cel(ln, "NOME"), "arquivo": cel(ln, "ARQ").upper(),
                  "sx2": modo.upper(), "existe": _aud_int(cel(ln, "EXISTE")) > 0,
                  "tem_filial": _aud_int(cel(ln, "TEMFIL")) > 0}
    return out


def _aud_parse_contagem(linhas):
    out = {}
    if not linhas:
        return out
    cab = [c.strip().upper() for c in linhas[0]]
    idx = {c: i for i, c in enumerate(cab)}
    for ln in linhas[1:]:
        a = _cmp_cel(ln, idx.get("TABELA", 0)).upper()
        if not AUD_RE_ALIAS.match(a):
            continue
        fil = _cmp_cel(ln, idx.get("FILIAL", 1))
        out.setdefault(a, []).append({"filial": fil, "qtd": _aud_int(_cmp_cel(ln, idx.get("QTD", 2)))})
    return out


def _aud_leiaute(customer, amb):
    """Tamanho de empresa e unidade no código da filial. A SM0 lida pela aba
    Empresas vale mais que a definição: é o que a base TEM. Sem nenhuma das
    duas, o padrão é o da Cresol (EEUU, cooperativa 0126) — e a tela diz isso."""
    r = q("""select leiaute from cockpit.monitemp_sm0
              where customer=%s and ambiente=%s and coalesce(leiaute,'')<>'' limit 1""",
          (customer, amb), one=True)
    if r and r["leiaute"]:
        ne, nu, nf = _niveis_leiaute(r["leiaute"], 0)
        return {"emp": ne, "un": nu, "fil": nf, "fonte": f"SM0 ({r['leiaute']})"}
    c = q("select * from cockpit.estrut_config where customer=%s", (customer,), one=True)
    if c:
        t = ESTRUT_LEIAUTES.get(c["leiaute"], ESTRUT_LEIAUTES["EEFF"])["tam"]
        return {"emp": c.get("tam_empresa") or t[0], "un": c.get("tam_unidade") or t[1],
                "fil": c.get("tam_filial") or t[2], "fonte": f"Estrutura ({c['leiaute']})"}
    return {"emp": 2, "un": 2, "fil": 0, "fonte": "padrão EEUU (sem SM0 nem Estrutura)"}


def _aud_esperado(modo, lei):
    """Tamanho esperado do conteúdo do campo filial para um modo Emp·Un·Fil.
    None = não dá para afirmar (filial exclusiva sem o tamanho da filial)."""
    if not _estrut_compart_ok(modo):
        return None
    ne, nu, nf = lei["emp"], lei["un"], lei["fil"]
    if modo[2] == "E":
        return (ne + nu + nf) if nf else None
    if modo[1] == "E" and nu:
        return ne + nu
    if modo[0] == "E" and ne:
        return ne
    return 0


def _aud_fora(modo, filiais, lei):
    """Registros cujo campo filial NÃO serve para o modo. É o volume a converter
    junto com a SX2: mudar o X2_MODO sem converter deixa o registro invisível."""
    if not filiais:
        return 0
    esp = _aud_esperado(modo, lei)
    if esp is None:
        minimo = lei["emp"] + lei["un"] + 1
        return sum(f["qtd"] for f in filiais if f["filial"] != "*" and len(f["filial"]) < minimo)
    return sum(f["qtd"] for f in filiais if f["filial"] != "*" and len(f["filial"]) != esp)


def _aud_ultimas(customer):
    """Última coleta de cada base + itens. Duas bases, duas leituras — nunca somar."""
    out = {}
    for amb in AMBIENTES:
        c = q("""select * from cockpit.audtab_coletas where customer=%s and ambiente=%s
                  order by lido_em desc limit 1""", (customer, amb), one=True)
        if not c:
            out[amb] = None
            continue
        itens = q("""select tabela, nome, arquivo, sx2, existe, tem_filial, filial, qtde
                       from cockpit.audtab_itens where coleta_id=%s order by tabela, filial""",
                  (c["id"],))
        tabs = {}
        for it in itens:
            t = tabs.setdefault(it["tabela"], {"nome": it["nome"], "arquivo": it["arquivo"],
                                               "sx2": it["sx2"], "existe": it["existe"],
                                               "tem_filial": it["tem_filial"], "filiais": []})
            if it["filial"] is not None:
                t["filiais"].append({"filial": it["filial"], "qtd": int(it["qtde"] or 0)})
        hist = q("""select lido_em, total_registros, fora_padrao, tabelas_lidas
                      from cockpit.audtab_coletas where customer=%s and ambiente=%s
                     order by lido_em desc limit 10""", (customer, amb))
        out[amb] = {"id": c["id"], "lido_em": c["lido_em"], "environment": c["environment"],
                    "sufixo": c["sufixo"], "banco": c["banco"], "duracao_ms": c["duracao_ms"],
                    "disparado_por": c["disparado_por"], "leiaute": c["leiaute"],
                    "x3_ok": c.get("x3_ok"), "x6_ok": c.get("x6_ok"),
                    "x3_linhas": c.get("x3_linhas"), "x6_linhas": c.get("x6_linhas"),
                    "erro_dic": c.get("erro_dic"), "origem": c.get("origem") or "rest",
                    "tabelas": tabs, "historico": hist}
    return out


def _aud_propostas(customer):
    rows = q("""select t.tabela, p.compart, p.motivo, p.autor
                  from cockpit.estrut_propostas p
                  join cockpit.estrut_tabelas t on t.id = p.tabela_id
                 where t.customer=%s and p.status='aberta'""", (customer,))
    out = {}
    for r in rows:
        out.setdefault(r["tabela"], []).append(
            {"compart": r["compart"], "motivo": r["motivo"], "autor": r["autor"]})
    return out


# ── Dicionário (SX3 · SX6) entre as duas bases ──────────────────────────────
# Mesma pergunta da aba Compara, mas ENTRE BASES (Teste × Produção) e não entre
# empresas da mesma base. Por isso a agregação não pode rodar no banco: cada
# base é lida pela sua REST, e a diferença só existe aqui.
#  - SX3: só as tabelas da auditoria (escopo + estruturais + referência). O SX3
#    inteiro passa de 90 mil linhas e não cabe nos 50s da função.
#  - SX6: inteiro. Parâmetro não tem "escopo" — o que muda o cálculo fiscal pode
#    estar em qualquer MV_.
# Falhar no SX3/SX6 NÃO derruba a coleta: SX2 e volume já valem sozinhos, e a
# tela diz qual leitura do dicionário faltou.
AUD_X6_CONT = 200          # caracteres do conteúdo guardados (X6_CONTEUD tem 250)
AUD_DIC_MANTER = 3         # coletas por base que guardam o dicionário


def _aud_sql_x3(aliases, sufixo, banco):
    lista = ",".join(f"'{a}'" for a in aliases)
    if banco == "mssql":
        return (f"SELECT RTRIM(X3_ARQUIVO) AS ARQ, RTRIM(X3_CAMPO) AS CAMPO, RTRIM(X3_TIPO) AS TIPO, "
                f"CAST(X3_TAMANHO AS VARCHAR(10)) AS TAM, CAST(X3_DECIMAL AS VARCHAR(10)) AS DECIMAIS, "
                f"RTRIM(SUBSTRING(X3_TITULO, 1, 40)) AS TITULO, RTRIM(X3_CONTEXT) AS CONTEXTO "
                f"FROM SX3{sufixo} WHERE D_E_L_E_T_ = ' ' AND X3_ARQUIVO IN ({lista}) "
                f"ORDER BY X3_ARQUIVO, X3_CAMPO")
    return (f"SELECT RTRIM(X3_ARQUIVO) AS ARQ, RTRIM(X3_CAMPO) AS CAMPO, RTRIM(X3_TIPO) AS TIPO, "
            f"TO_CHAR(X3_TAMANHO) AS TAM, TO_CHAR(X3_DECIMAL) AS DECIMAIS, "
            f"RTRIM(SUBSTR(X3_TITULO, 1, 40)) AS TITULO, RTRIM(X3_CONTEXT) AS CONTEXTO "
            f"FROM SX3{sufixo} WHERE D_E_L_E_T_ = ' ' AND X3_ARQUIVO IN ({lista}) "
            f"ORDER BY X3_ARQUIVO, X3_CAMPO")


def _aud_sql_x6(sufixo, banco):
    """O ';' e a quebra de linha a REST já troca por espaço; aspas viram espaço
    aqui para o CSV não abrir campo citado no meio de um conteúdo."""
    if banco == "mssql":
        cont = (f"RTRIM(REPLACE(SUBSTRING(X6_CONTEUD, 1, {AUD_X6_CONT}), '\"', ' '))")
        return (f"SELECT RTRIM(X6_VAR) AS PARAM, RTRIM(X6_FIL) AS FIL, RTRIM(X6_TIPO) AS TIPO, "
                f"{cont} AS CONTEUDO, RTRIM(SUBSTRING(X6_DESCRIC, 1, 60)) AS DESCR "
                f"FROM SX6{sufixo} WHERE D_E_L_E_T_ = ' ' ORDER BY X6_VAR, X6_FIL")
    cont = f"RTRIM(REPLACE(SUBSTR(X6_CONTEUD, 1, {AUD_X6_CONT}), '\"', ' '))"
    return (f"SELECT RTRIM(X6_VAR) AS PARAM, RTRIM(X6_FIL) AS FIL, RTRIM(X6_TIPO) AS TIPO, "
            f"{cont} AS CONTEUDO, RTRIM(SUBSTR(X6_DESCRIC, 1, 60)) AS DESCR "
            f"FROM SX6{sufixo} WHERE D_E_L_E_T_ = ' ' ORDER BY X6_VAR, X6_FIL")


def _aud_csv(texto):
    """CSV da REST: separador ';' FIXO e sem aspas. O Sniffer do _proto_linhas_csv
    adivinha o separador pelas primeiras linhas — com conteúdo de parâmetro
    cheio de vírgula ele pode adivinhar errado."""
    return [list(r) for r in csv.reader(io.StringIO(texto or ""), delimiter=";",
                                        quoting=csv.QUOTE_NONE)]


def _aud_linhas_cab(linhas):
    if not linhas:
        return []
    cab = [c.strip().upper() for c in linhas[0]]
    out = []
    for ln in linhas[1:]:
        if not any((c or "").strip() for c in ln):
            continue
        out.append({c: _cmp_cel(ln, i) for i, c in enumerate(cab)})
    return out


def _aud_parse_x3(linhas):
    out = []
    for r in _aud_linhas_cab(linhas):
        arq, campo = r.get("ARQ", "").upper(), r.get("CAMPO", "").upper()
        if AUD_RE_ALIAS.match(arq) and campo:
            out.append({"tabela": arq, "campo": campo, "tipo": r.get("TIPO", ""),
                        "tamanho": _aud_int(r.get("TAM")), "decimal": _aud_int(r.get("DECIMAIS")),
                        "titulo": r.get("TITULO", ""), "contexto": r.get("CONTEXTO", "")})
    return out


def _aud_parse_x6(linhas):
    out = []
    for r in _aud_linhas_cab(linhas):
        par = r.get("PARAM", "").upper()
        if par:
            # Aspas viram espaço AQUI também: o SQL já troca, mas o CSV do console
            # pode trazer o conteúdo original — e os dois caminhos têm de comparar igual.
            out.append({"param": par, "fil": r.get("FIL", ""), "tipo": r.get("TIPO", ""),
                        "conteudo": (r.get("CONTEUDO", "") or "").replace('"', " "),
                        "descricao": r.get("DESCR", "")})
    return out


def _aud_dic_compara(customer, ct, cp):
    """Diferenças de SX3 e SX6 entre a última coleta de Teste (ct) e a de
    Produção (cp). Volta só o que diverge + os totais — o igual é ruído."""
    res = {"x3": None, "x6": None}
    if not ct or not cp:
        return res
    if ct.get("x3_ok") and cp.get("x3_ok"):
        rows = q("""select coleta_id, tabela, campo, tipo, tamanho, decimal, titulo
                      from cockpit.audtab_sx3 where coleta_id in (%s, %s)""", (ct["id"], cp["id"]))
        campos = {}
        for r in rows:
            lado = "teste" if r["coleta_id"] == ct["id"] else "producao"
            k = (r["tabela"], r["campo"])
            campos.setdefault(k, {})[lado] = {"tipo": r["tipo"], "tamanho": int(r["tamanho"] or 0),
                                             "decimal": int(r["decimal"] or 0), "titulo": r["titulo"]}
        div, tabs = [], set()
        for (tab, campo), lados in sorted(campos.items()):
            t, p = lados.get("teste"), lados.get("producao")
            if t and p and (t["tipo"], t["tamanho"], t["decimal"]) == (p["tipo"], p["tamanho"], p["decimal"]):
                continue
            tipo = "so_teste" if not p else "so_producao" if not t else "formato"
            div.append({"tabela": tab, "campo": campo, "situacao": tipo, "teste": t, "producao": p,
                        "titulo": (t or p)["titulo"]})
            tabs.add(tab)
        res["x3"] = {"total": len(campos), "divergentes": div, "tabelas": len(tabs)}
    if ct.get("x6_ok") and cp.get("x6_ok"):
        rows = q("""select coleta_id, param, fil, tipo, conteudo, descricao
                      from cockpit.audtab_sx6 where coleta_id in (%s, %s)""", (ct["id"], cp["id"]))
        pars = {}
        for r in rows:
            lado = "teste" if r["coleta_id"] == ct["id"] else "producao"
            pr = pars.setdefault(r["param"], {"teste": {}, "producao": {}, "descricao": r["descricao"]})
            pr[lado][r["fil"] or ""] = {"tipo": r["tipo"], "conteudo": r["conteudo"] or ""}
        div = []
        for par, pr in sorted(pars.items()):
            t, p = pr["teste"], pr["producao"]
            if not t or not p:
                sit = "so_teste" if t else "so_producao"
            elif set(t) != set(p):
                sit = "filial"
            elif any(t[f]["conteudo"].strip() != p[f]["conteudo"].strip() or t[f]["tipo"] != p[f]["tipo"]
                     for f in t):
                sit = "conteudo"
            else:
                continue
            fils = sorted(set(t) | set(p))
            div.append({"param": par, "situacao": sit, "descricao": pr["descricao"],
                        "linhas": [{"fil": f, "teste": t.get(f), "producao": p.get(f)} for f in fils]})
        res["x6"] = {"total": len(pars), "divergentes": div}
    return res


def _aud_gravar(customer, amb, escopo, *, environment, sufixo, banco, sx2, cont, x3, x6,
                erros_dic, duracao_ms, origem, substitui=None):
    """Grava UMA coleta (SX2 + volume + dicionário) — a mesma gravação para a
    REST e para o upload do console. `substitui` = coleta de upload que esta
    completa (o resultado do Script 2 chega depois do Script 1)."""
    lei = _aud_leiaute(customer, amb)
    alvo = {e["tabela"]: e["alvo"] for e in escopo}
    total = sum(f["qtd"] for fs in cont.values() for f in fs)
    fora = 0
    for a, fs in cont.items():
        base = next((e["tabela"] for e in escopo if a in _aud_variantes(e["tabela"])), a)
        if alvo.get(base):
            fora += _aud_fora(alvo[base], fs, lei)

    # Coleta e itens na MESMA transação: coleta sem itens apareceria na tela
    # como "base vazia", que é o pior erro possível aqui.
    con = db()
    con.autocommit = False
    try:
        with con, con.cursor() as cur:
            cur.execute("""insert into cockpit.audtab_coletas
                           (customer, ambiente, environment, sufixo, banco, leiaute, duracao_ms,
                            tabelas_lidas, total_registros, fora_padrao, disparado_por,
                            x3_ok, x6_ok, x3_linhas, x6_linhas, erro_dic, origem)
                         values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                      (customer, amb, environment, sufixo,
                       banco, lei["fonte"], duracao_ms, len(sx2), total,
                       fora, current_user(), x3 is not None, x6 is not None,
                       len(x3) if x3 is not None else None, len(x6) if x6 is not None else None,
                       "; ".join(erros_dic)[:800] or None, origem))
            cid = cur.fetchone()[0]
            linhas = []
            for a, v in sx2.items():
                fs = cont.get(a) or []
                if not fs:
                    linhas.append((cid, customer, amb, a, v["nome"], v["arquivo"], v["sx2"],
                                   v["existe"], v["tem_filial"], None, 0))
                for f in fs:
                    linhas.append((cid, customer, amb, a, v["nome"], v["arquivo"], v["sx2"],
                                   v["existe"], v["tem_filial"], f["filial"], f["qtd"]))
            psycopg2.extras.execute_values(
                cur, """insert into cockpit.audtab_itens
                          (coleta_id, customer, ambiente, tabela, nome, arquivo, sx2, existe,
                           tem_filial, filial, qtde) values %s""", linhas)
            if x3:
                psycopg2.extras.execute_values(
                    cur, """insert into cockpit.audtab_sx3
                              (coleta_id, tabela, campo, tipo, tamanho, decimal, titulo, contexto)
                            values %s""",
                    [(cid, r["tabela"], r["campo"], r["tipo"], r["tamanho"], r["decimal"],
                      r["titulo"], r["contexto"]) for r in x3], page_size=1000)
            if x6:
                psycopg2.extras.execute_values(
                    cur, """insert into cockpit.audtab_sx6
                              (coleta_id, param, fil, tipo, conteudo, descricao) values %s""",
                    [(cid, r["param"], r["fil"], r["tipo"], r["conteudo"], r["descricao"])
                     for r in x6], page_size=1000)
            if substitui:
                cur.execute("delete from cockpit.audtab_coletas where id=%s", (substitui,))
            # Dicionário pesa (o SX6 inteiro por coleta): só as últimas
            # AUD_DIC_MANTER de cada base guardam. SX2/volume ficam sempre.
            cur.execute("""with velhas as (
                             select id from cockpit.audtab_coletas
                              where customer=%s and ambiente=%s
                              order by lido_em desc offset %s)
                           delete from cockpit.audtab_sx3 where coleta_id in (select id from velhas)""",
                        (customer, amb, AUD_DIC_MANTER))
            cur.execute("""with velhas as (
                             select id from cockpit.audtab_coletas
                              where customer=%s and ambiente=%s
                              order by lido_em desc offset %s)
                           delete from cockpit.audtab_sx6 where coleta_id in (select id from velhas)""",
                        (customer, amb, AUD_DIC_MANTER))
    finally:
        con.close()
    return cid


@app.get("/api/auditoria/<customer>")
def api_auditoria(customer):
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "auditoria")):
        return d
    escopo = _aud_escopo(customer)
    amb_cfg = {a: bool(_cfg_ambiente(customer, a)) for a in AMBIENTES}
    coletas = _aud_ultimas(customer)
    return _json({"ok": True, "customer": customer, "escopo": escopo,
                  "coletas": coletas, "propostas": _aud_propostas(customer),
                  "dicionario": _aud_dic_compara(customer, coletas["teste"], coletas["producao"]),
                  "leiaute": {a: _aud_leiaute(customer, a) for a in AMBIENTES},
                  "ambientes": amb_cfg})


@app.post("/api/auditoria/<customer>/coletar")
def api_auditoria_coletar(customer):
    """Lê SX2 + volume por filial de UMA base e grava a coleta.

        POST /api/auditoria/TFCTQI00/coletar?ambiente=teste
    """
    if (r := require_interno()):
        return r
    if (d := deny_aba(customer, "auditoria")):
        return d
    amb = _amb_path(request.args.get("ambiente") or "")
    if not amb:
        return _err(400, "Ambiente inválido — use 'producao' ou 'teste'.")
    cfg = _cfg_ambiente(customer, amb)
    if not cfg:
        return _err(404, f"Ambiente {amb} ainda não cadastrado para {customer} — "
                         "preencha a REST em ⚙ Ambiente antes de coletar.")
    if not cfg.get("ativo"):
        return _err(409, f"Ambiente {amb} está inativo.")
    banco = (cfg.get("banco") or "oracle").lower()
    if banco not in ("oracle", "mssql"):
        return _err(409, f"A auditoria tem SQL de Oracle e SQL Server; este ambiente é {banco}.")
    escopo = _aud_escopo(customer)
    if not any(e["papel"] == "escopo" for e in escopo):
        return _err(409, "Nenhuma tabela definida na aba Estrutura para este cliente. "
                         "A auditoria mede contra o alvo de lá — defina antes de coletar.")
    aliases = _aud_aliases(escopo)
    sufixo = _aud_sufixo(cfg)

    ini = time.time()
    try:
        heads, auth, tok, _tmo = _sessao_protheus(cfg, customer, amb)
    except RuntimeError as e:
        return _err(500, str(e))
    if not tok:
        return _err(409, "Sem token cadastrado para este ambiente — a REST da base "
                         "recusa a chamada sem o X-TSC-Token.")
    prazo = ini + min(int(cfg.get("timeout_s") or 45), TIMEOUT_TETO)
    limite = int(cfg.get("limite_linhas") or 50000)

    def roda(sql, rotulo):
        resta = prazo - time.time()
        if resta < 5:
            raise RuntimeError(f"Tempo esgotado antes de ler {rotulo}. A função da Vercel "
                               "morre em 60s — tente fora do horário de pico.")
        r = requests.post(f"{cfg['url_rest']}/query",
                          json={"token": tok, "tipo": "cadastros", "sql": sql, "limite": limite},
                          headers=heads, auth=auth,
                          params={"empresa": cfg.get("empresa") or "01",
                                  "filial": cfg.get("filial") or "01"},
                          timeout=max(5, int(resta)), verify=_verifica_tls(cfg))
        dados = _json_da_resposta(r)
        if r.status_code >= 400 or not dados.get("ok"):
            raise RuntimeError(dados.get("erro")
                               or f"HTTP {r.status_code} ao ler {rotulo}: {_trecho(r)}")
        if dados.get("truncado"):
            raise RuntimeError(f"{rotulo} bateu o limite de linhas — leitura truncada é "
                               "leitura errada. Suba o limite no ⚙ Ambiente.")
        return dados, _proto_linhas_csv(dados.get("csv") or "")

    try:
        d1, l1 = roda(_aud_sql_sx2(aliases, sufixo, banco), f"a SX2{sufixo}")
        sx2 = _aud_parse_sx2(l1)
        lidas = [(a, v["arquivo"], v["tem_filial"]) for a, v in sx2.items()
                 if v["existe"] and AUD_RE_ARQ.match(v["arquivo"] or "")]
        cont = {}
        if lidas:
            _d2, l2 = roda(_aud_sql_contagem(lidas), "a contagem por filial")
            cont = _aud_parse_contagem(l2)
    except requests.RequestException as e:
        _log_coleta(customer, amb, "auditoria", ini, False, erro=type(e).__name__,
                    disparado_por=current_user())
        return _err(502, f"Falha ao chamar a base: {type(e).__name__}. "
                         f"Timeout do ambiente = {cfg.get('timeout_s')}s.")
    except RuntimeError as e:
        _log_coleta(customer, amb, "auditoria", ini, False, erro=str(e)[:500],
                    disparado_por=current_user())
        return _err(502, str(e))

    # SX3 e SX6: leituras extras, NÃO fatais. A falha vira aviso na coleta.
    x3 = x6 = None
    erros_dic = []
    for rotulo, montar, parse in (
            (f"o SX3{sufixo}", lambda: _aud_sql_x3(sorted(sx2) or aliases, sufixo, banco), _aud_parse_x3),
            (f"o SX6{sufixo}", lambda: _aud_sql_x6(sufixo, banco), _aud_parse_x6)):
        try:
            dados, _l = roda(montar(), rotulo)
            val = parse(_aud_csv(dados.get("csv") or ""))
        except (requests.RequestException, RuntimeError) as e:
            erros_dic.append(f"{rotulo}: {e if isinstance(e, RuntimeError) else type(e).__name__}")
            continue
        if parse is _aud_parse_x3:
            x3 = val
        else:
            x6 = val

    _aud_gravar(customer, amb, escopo, environment=d1.get("environment") or cfg.get("environment"),
                sufixo=sufixo, banco=banco, sx2=sx2, cont=cont, x3=x3, x6=x6, erros_dic=erros_dic,
                duracao_ms=int((time.time() - ini) * 1000), origem="rest")
    total = sum(f["qtd"] for fs in cont.values() for f in fs)
    _log_coleta(customer, amb, "auditoria", ini, True, linhas=len(sx2), itens=total,
                disparado_por=current_user())
    return api_auditoria(customer)



# ── Sem REST: scripts para o console TCloud + upload do resultado ───────────
# Base sem TSCMONITREST publicado (caso da base de Testes da Cresol) faz a MESMA
# coleta à mão: os scripts abaixo são os MESMOS SELECTs que a REST executaria,
# e o upload passa pela MESMA gravação (_aud_gravar). O painel não sabe — nem
# precisa saber — por qual caminho a coleta chegou; só mostra "upload" no selo.
#
# São dois passos, como na aba Empresas (P0 → P1), e pelo mesmo motivo: a
# contagem só pode citar tabela e coluna que EXISTEM (ORA-00942/00904 derrubam
# a consulta inteira), e quem diz o que existe é o resultado do Script 1.
#   Passo 1 → Scripts 1 (SX2), 3 (SX3) e 4 (SX6): independentes, rodam juntos.
#   Passo 2 → Script 2 (contagem), gerado a partir do Script 1 já subido.
AUD_UPLOAD_JANELA_DIAS = 7   # o Script 2 completa a coleta de upload desta janela

AUD_TIPOS_CSV = {            # cabeçalho normalizado (_norm_col) → tipo do arquivo
    "sx2": {"CHAVE", "MODOEMP", "MODOUN", "MODO"},
    "contagem": {"TABELA", "FILIAL", "QTD"},
    "sx3": {"ARQ", "CAMPO", "TAM"},
    "sx6": {"PARAM", "FIL", "CONTEUDO"},
}


def _aud_csv_upload(texto):
    """CSV vindo do console/SQL Developer/planilha: o separador varia (';' ou
    ','), o cabeçalho pode vir entre aspas e com o nome da coluna original.
    Devolve linhas com o cabeçalho já normalizado e o tipo reconhecido."""
    texto = (texto or "").lstrip("﻿")
    try:
        dial = csv.Sniffer().sniff(texto[:4096], delimiters=",;\t|")
    except csv.Error:
        dial = csv.excel
    linhas = [list(r) for r in csv.reader(io.StringIO(texto), dial)]
    if not linhas:
        return None, []
    cab = [_norm_col(c) for c in linhas[0]]
    tipo = next((t for t, cols in AUD_TIPOS_CSV.items() if cols <= set(cab)), None)
    return tipo, [cab] + linhas[1:]


def _aud_ultima_coleta(customer, amb, origem=None, dias=None):
    sql = "select * from cockpit.audtab_coletas where customer=%s and ambiente=%s"
    par = [customer, amb]
    if origem:
        sql += " and coalesce(origem,'rest')=%s"
        par.append(origem)
    if dias:
        sql += " and lido_em > now() - (%s || ' days')::interval"
        par.append(str(dias))
    return q(sql + " order by lido_em desc limit 1", tuple(par), one=True)


def _aud_estado_coleta(c):
    """Reconstrói sx2/cont/x3/x6 de uma coleta gravada — o upload do Script 2
    sobrepõe só a parte que chegou e regrava o resto como estava."""
    sx2, cont = {}, {}
    for it in q("""select tabela, nome, arquivo, sx2, existe, tem_filial, filial, qtde
                     from cockpit.audtab_itens where coleta_id=%s""", (c["id"],)):
        sx2.setdefault(it["tabela"], {"nome": it["nome"], "arquivo": it["arquivo"], "sx2": it["sx2"],
                                      "existe": it["existe"], "tem_filial": it["tem_filial"]})
        if it["filial"] is not None:
            cont.setdefault(it["tabela"], []).append({"filial": it["filial"], "qtd": int(it["qtde"] or 0)})
    x3 = x6 = None
    if c.get("x3_ok"):
        x3 = [dict(r) for r in q("""select tabela, campo, tipo, tamanho, decimal, titulo, contexto
                                      from cockpit.audtab_sx3 where coleta_id=%s""", (c["id"],))]
    if c.get("x6_ok"):
        x6 = [dict(r) for r in q("""select param, fil, tipo, conteudo, descricao
                                      from cockpit.audtab_sx6 where coleta_id=%s""", (c["id"],))]
    return sx2, cont, x3, x6


def _aud_banco_sufixo(customer, amb):
    """Banco e sufixo: o cadastro do ⚙ Ambiente vale mais (mesmo sem REST, ele
    guarda banco e sufixo); a query string só entra quando não há cadastro."""
    cfg = _cfg_ambiente(customer, amb) or {}
    banco = (cfg.get("banco") or request.args.get("banco") or "oracle").lower()
    if banco not in ("oracle", "mssql"):
        banco = "oracle"
    suf = (cfg.get("sufixo") or request.args.get("sufixo") or "").strip()
    sufixo = suf if re.match(r"^\d{3}$", suf) else _aud_sufixo(cfg)
    return banco, sufixo, bool(cfg)


@app.get("/api/auditoria/<customer>/scripts")
def api_auditoria_scripts(customer):
    """Os SELECTs da coleta, prontos para o console TCloud.

        GET /api/auditoria/TFCTQI00/scripts?ambiente=teste[&banco=oracle&sufixo=010]
    """
    if (r := require_interno()):
        return r
    if (d := deny_aba(customer, "auditoria")):
        return d
    amb = _amb_path(request.args.get("ambiente") or "")
    if not amb:
        return _err(400, "Ambiente inválido — use 'producao' ou 'teste'.")
    escopo = _aud_escopo(customer)
    if not any(e["papel"] == "escopo" for e in escopo):
        return _err(409, "Nenhuma tabela definida na aba Estrutura para este cliente.")
    banco, sufixo, cadastrado = _aud_banco_sufixo(customer, amb)
    aliases = _aud_aliases(escopo)
    rot = {"producao": "Producao", "teste": "Teste"}[amb]
    # Cabeçalho ASCII: o console e o SQL Developer do cliente nem sempre estão
    # em UTF-8, e o comentário é o que diz de qual base o resultado saiu.
    cab = lambda n, txt: (f"-- Auditoria de Tabelas - Script {n} - {txt} - {customer} - "
                          f"base {rot} - SX2{sufixo} - {banco}. Exportar o resultado em CSV.\n")
    ult = _aud_ultima_coleta(customer, amb)
    contagem, base = None, None
    if ult:
        sx2, _c, _x3, _x6 = _aud_estado_coleta(ult)
        lidas = [(a, v["arquivo"], v["tem_filial"]) for a, v in sorted(sx2.items())
                 if v["existe"] and AUD_RE_ARQ.match(v["arquivo"] or "")]
        if lidas:
            contagem = cab(2, "contagem por filial") + _aud_sql_contagem(lidas)
            base = {"lido_em": ult["lido_em"], "origem": ult.get("origem") or "rest",
                    "tabelas": len(lidas)}
    return _json({"ok": True, "customer": customer, "ambiente": amb, "banco": banco,
                  "sufixo": sufixo, "ambiente_cadastrado": cadastrado, "contagem_base": base,
                  "scripts": [
                      {"id": "sx2", "n": 1, "rotulo": "Script 1 · SX2 + existência das tabelas",
                       "sql": cab(1, "SX2 + existencia") + _aud_sql_sx2(aliases, sufixo, banco)},
                      {"id": "contagem", "n": 2, "rotulo": "Script 2 · contagem por filial",
                       "sql": contagem,
                       "pendente": None if contagem else
                       "Suba primeiro o resultado do Script 1: a contagem só pode citar as tabelas que existem."},
                      {"id": "sx3", "n": 3, "rotulo": "Script 3 · SX3 das tabelas auditadas",
                       "sql": cab(3, "SX3") + _aud_sql_x3(aliases, sufixo, banco)},
                      {"id": "sx6", "n": 4, "rotulo": "Script 4 · SX6 inteiro",
                       "sql": cab(4, "SX6") + _aud_sql_x6(sufixo, banco)},
                  ]})


@app.post("/api/auditoria/<customer>/upload")
def api_auditoria_upload(customer):
    """Recebe os CSVs dos scripts (um ou vários de uma vez) e grava a coleta.

        POST /api/auditoria/TFCTQI00/upload?ambiente=teste
        {"arquivos": [{"nome": "sx2.csv", "texto": "CHAVE;NOME;..."}, ...]}

    Com o Script 1 (SX2) no pacote nasce uma coleta nova. Sem ele, o pacote
    completa a última coleta de UPLOAD desta base (até 7 dias) — é o caminho
    do Script 2, que só existe depois do 1.
    """
    if (r := require_interno()):
        return r
    if (d := deny_aba(customer, "auditoria")):
        return d
    amb = _amb_path(request.args.get("ambiente") or "")
    if not amb:
        return _err(400, "Ambiente inválido — use 'producao' ou 'teste'.")
    escopo = _aud_escopo(customer)
    if not any(e["papel"] == "escopo" for e in escopo):
        return _err(409, "Nenhuma tabela definida na aba Estrutura para este cliente.")
    corpo = request.get_json(silent=True) or {}
    arquivos = corpo.get("arquivos") or []
    if not arquivos:
        return _err(400, "Nenhum arquivo recebido.")

    lidos, ignorados = {}, []
    for a in arquivos:
        tipo, linhas = _aud_csv_upload(a.get("texto") or "")
        if not tipo:
            ignorados.append(a.get("nome") or "?")
            continue
        if tipo in lidos:
            return _err(400, f"Dois arquivos do mesmo script ({tipo.upper()}): "
                             f"{lidos[tipo][0]} e {a.get('nome')}. Suba um de cada.")
        lidos[tipo] = (a.get("nome") or tipo, linhas)
    if not lidos:
        return _err(400, "Não reconheci nenhum arquivo. O cabeçalho precisa ser o dos scripts "
                         "da aba (ex.: CHAVE;NOME;ARQ;MODOEMP;MODOUN;MODO;EXISTE;TEMFIL). "
                         f"Recebidos: {', '.join(ignorados)}.")

    sx2 = _aud_parse_sx2(lidos["sx2"][1]) if "sx2" in lidos else None
    cont = _aud_parse_contagem(lidos["contagem"][1]) if "contagem" in lidos else None
    x3 = _aud_parse_x3(lidos["sx3"][1]) if "sx3" in lidos else None
    x6 = _aud_parse_x6(lidos["sx6"][1]) if "sx6" in lidos else None
    if sx2 is not None and not sx2:
        return _err(400, f"{lidos['sx2'][0]}: nenhuma tabela reconhecida no resultado do Script 1.")

    banco, sufixo, _cad = _aud_banco_sufixo(customer, amb)
    substitui = None
    if sx2 is None:
        ant = _aud_ultima_coleta(customer, amb, origem="upload", dias=AUD_UPLOAD_JANELA_DIAS)
        if not ant:
            return _err(409, "Suba primeiro o resultado do Script 1 (SX2) desta base: "
                             "o Script 2 e o dicionário completam essa coleta.")
        sx2, cont_ant, x3_ant, x6_ant = _aud_estado_coleta(ant)
        cont = cont if cont is not None else cont_ant
        x3 = x3 if x3 is not None else x3_ant
        x6 = x6 if x6 is not None else x6_ant
        substitui = ant["id"]
        banco, sufixo = ant.get("banco") or banco, ant.get("sufixo") or sufixo
    cont = cont or {}
    # Contagem de tabela que o Script 1 não listou é de outro script/base: fora.
    estranhas = sorted(set(cont) - set(sx2))
    for t in estranhas:
        cont.pop(t)

    ini = time.time()
    _aud_gravar(customer, amb, escopo, environment="upload", sufixo=sufixo, banco=banco,
                sx2=sx2, cont=cont, x3=x3, x6=x6, erros_dic=[], duracao_ms=0,
                origem="upload", substitui=substitui)
    _log_coleta(customer, amb, "auditoria", ini, True, linhas=len(sx2),
                itens=sum(f["qtd"] for fs in cont.values() for f in fs),
                disparado_por=current_user())
    j = json.loads(api_auditoria(customer).get_data(as_text=True))
    j["upload"] = {"arquivos": {t: v[0] for t, v in lidos.items()}, "ignorados": ignorados,
                   "estranhas": estranhas, "completou": bool(substitui),
                   "falta_contagem": not cont}
    return _json(j)


# ============================================================================
#  ABA CONTRATOS — auditoria dos contratos importados (16/12/2026)
# ----------------------------------------------------------------------------
#  Spec: docs/specs/2026-12-16-aba-contratos-importados.md
#  SQL:  docs/sql/2026-12-16-contratos-importados.sql
#
#  A pergunta é "o que o cliente mandou importar é o que a base gravou — e o
#  que ele mandou faz sentido?". Dois lados:
#    ESPERADO  JSONs da importação (um por contrato). O NAVEGADOR resume cada
#              planilha (o pacote cru passa de 8 MB e a Vercel recusa corpo
#              acima de 4,5 MB) e manda em lotes; aqui se calculam as
#              divergências A* — as que o JSON já traz sozinho.
#    PROTHEUS  CN9 (revisão atual) + CNA + CNB somada + CNF + SA1, lidos pela
#              REST (tscmonit/query) ou pelo CSV do mesmo SELECT no TCloud.
#              Divergências P* — o que a base gravou diferente do JSON.
#  A comparação acontece na LEITURA; não há resultado gravado para envelhecer.
# ============================================================================
CTR_TOL = 0.05          # centavos de arredondamento não são divergência
CTR_MAX_PLANILHAS_POR_ENVIO = 400

CTR_CODIGOS = {
    # A* — o próprio JSON (importação do cliente)
    "A1": ("Planilha sem cronograma com valor já pago no legado",
           "Saldo fica aberto no Protheus e pode ser medido e faturado de novo", "Importação"),
    "A2": ("Planilha com valor, sem cronograma e sem legado",
           "Valor a faturar sem previsão de medição", "Importação"),
    "A3": ("Valor original ≠ legado pago + cronograma novo",
           "Parcelas faltando ou valor original errado", "Importação"),
    "A4": ("Competência repetida no cronograma",
           "Duas medições no mesmo mês", "Importação"),
    "A5": ("Cronograma fora de ordem cronológica",
           "Sequência de parcelas não acompanha as datas", "Importação"),
    "A6": ("Cronograma começa em período já pago no legado",
           "Risco de faturar de novo o que já foi pago", "Importação"),
    "A7": ("Lacuna entre o último pagamento do legado e o cronograma",
           "Meses sem faturamento (o legado só traz parcelas pagas)", "Cliente confirmar"),
    "A8": ("Cronograma termina depois da vigência",
           "Parcelas além do prazo contratual", "Importação"),
    "A9": ("Cronograma termina antes da vigência",
           "Meses sem parcela até o fim do contrato", "Importação"),
    "A10": ("Valor mensal novo difere mais de 15% do último faturado",
            "Reajuste ou aditivo a confirmar", "Cliente confirmar"),
    "A11": ("Parcelas com medição prevista há mais de 30 dias",
            "Competências passadas entrando para medir", "Importação"),
    "A12": ("Contrato sem vendedor", "Comissão não calculada", "Importação"),
    "I1": ("Cliente da planilha ≠ cliente do contrato",
           "Informativo: faturamento para outro CNPJ/loja", "Conferir"),
    # P* — o que a base gravou × o JSON
    "P01": ("Contrato não encontrado no Protheus", "Importação não gravou o contrato", "Importação"),
    "P02": ("Planilha não encontrada no Protheus", "Planilha do JSON não gravada", "Importação"),
    "P03": ("Planilha a mais no Protheus", "Existe na base e não no JSON", "Conferir"),
    "P04": ("Cliente/loja da planilha diferente do JSON", "Faturamento para outro cliente", "Importação"),
    "P05": ("Valor dos itens (CNB) ≠ JSON", "Saldo do contrato errado", "Importação"),
    "P06": ("Quantidade de parcelas (CNF) ≠ JSON", "Cronograma incompleto ou com sobra", "Importação"),
    "P07": ("Soma do cronograma (CNF) ≠ JSON", "Valor a faturar diferente", "Importação"),
    "P08": ("Parcelas com competência ou valor diferente", "Medição sai com valor/mês errado", "Importação"),
    "P09": ("Contrato não vigente (CN9_SITUAC ≠ 05)", "Não mede nem gera pedido", "Protheus"),
    "P10": ("Planilha sem cronograma com saldo a medir", "Confirma na base o risco do A1", "Importação"),
    "P11": ("Parcelas em dobro na CNF (mesma parcela, competência e valor 2x)",
            "Σ CNF e a medição saem em dobro", "Importação (apagar o cronograma repetido)"),
    "P13": ("Planilha com saldo, sem cronograma, mas já paga no legado",
            "Saldo aberto indevido: o legado pago cobre o valor original", "Importação (zerar o saldo ou não importar)"),
    "P12": ("Competência da CNF 1 mês antes da do JSON (mesmos valores)",
            "Fatura cai na competência anterior à combinada", "Definir convenção: Importação ou Protheus"),
}


def _ctr_chave(numero):
    return re.sub(r"\D", "", str(numero or ""))


def _ctr_num(v):
    """'1.234,56' | '1234,56' | '1234.56' | 1234.56 → float. Vazio → None."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(" ", "")
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _ctr_mes(comp):
    """'MM/AAAA' → índice de mês (ano*12+mês-1). Inválido → None."""
    m = re.match(r"^\s*(\d{1,2})/(\d{4})\s*$", str(comp or ""))
    return int(m.group(2)) * 12 + int(m.group(1)) - 1 if m else None


def _ctr_mes_str(k):
    return f"{k % 12 + 1:02d}/{k // 12}" if k is not None else ""


def _ctr_analisa(p, hoje=None):
    """Planilha resumida pelo navegador → campos calculados + divergências A*.

    As regras são as da análise de 16/12/2026 (504 contratos da Dígitro):
    o item da planilha é o SALDO (= soma do cronograma novo); o legado só traz
    parcelas PAGAS; a competência usa duas convenções — A (mês do serviço) e
    B (mês seguinte) — e cada planilha é julgada pela sua.
    """
    hoje = hoje or time.strftime("%Y%m%d")
    lim30 = time.strftime("%Y%m%d", time.localtime(time.time() - 30 * 86400))
    parc = [x for x in (p.get("parcelas") or []) if isinstance(x, dict)]
    ks = [_ctr_mes(x.get("competencia")) for x in parc]
    ks_ok = [k for k in ks if k is not None]
    vit = round(sum((_ctr_num(i.get("valor")) or 0) for i in (p.get("itens") or [])), 2)
    soma = round(sum((_ctr_num(x.get("valor")) or 0) for x in parc), 2)
    leg = p.get("legado") or {}
    n_leg, soma_leg = int(leg.get("n") or 0), _ctr_num(leg.get("soma")) or 0
    ult = leg.get("ultimo") or None
    vo = _ctr_num(p.get("valorOriginal")) or 0
    ini = str(p.get("dataInicio") or "")
    vig = int(p.get("vigencia") or 0)
    fim = (int(ini[:4]) * 12 + int(ini[4:6]) - 1 + vig - 1) if re.match(r"^\d{8}$", ini) and vig else None

    ref = None
    if ult:
        m = re.search(r"Ref[\.:]?\s*(\d\d)/(\d\d)/(\d{2,4})", ult.get("descricao") or "")
        if m:
            a = int(m.group(3)); a = a + 2000 if a < 100 else a
            ref = a * 12 + int(m.group(2)) - 1
        elif re.match(r"^\d{8}$", str(ult.get("previsao") or "")):
            pv = str(ult["previsao"]); ref = int(pv[:4]) * 12 + int(pv[4:6]) - 2

    vals = [(_ctr_num(x.get("valor")) or 0) for x in parc]
    mensal = max(set(vals), key=vals.count) if vals else None
    div, conv = [], ""
    if not parc and vit > CTR_TOL:
        div.append("A1" if n_leg and abs(soma_leg - vit) <= CTR_TOL else "A2")
    if "A1" not in div and abs(vo - soma_leg - soma) > CTR_TOL:
        div.append("A3")
    if len(set(ks_ok)) != len(ks_ok):
        div.append("A4")
    if ks_ok != sorted(ks_ok):
        div.append("A5")
    if ks_ok:
        gap = (min(ks_ok) - ref) if ref is not None else None
        if gap in (1, 2):
            conv = "A" if gap == 1 else "B"
        if gap is not None and gap < 1:
            div.append("A6")
        if gap is not None and gap > 2:
            div.append("A7")
        if fim is not None:
            s = (gap - 1) if gap in (1, 2) else (1 if max(ks_ok) - fim >= 1 else 0)
            off = max(ks_ok) - fim
            if off > s:
                div.append("A8")
            if off < s:
                div.append("A9")
    ult_val = _ctr_num(ult.get("valor")) if ult else None
    if parc and ult_val and mensal and abs(mensal - ult_val) / ult_val > 0.15:
        div.append("A10")
    if any(str(x.get("dataMedicao") or "") < lim30 for x in parc if x.get("dataMedicao")):
        div.append("A11")
    if not (p.get("vendedor") or "").strip():
        div.append("A12")
    if (p.get("clienteCtr"), p.get("lojaCtr")) != (p.get("cliente"), p.get("loja")):
        div.append("I1")
    return {
        "valor_itens": vit, "n_parcelas": len(parc), "soma_parcelas": soma,
        "valor_mensal": mensal, "prim_comp": _ctr_mes_str(min(ks_ok)) if ks_ok else "",
        "ult_comp": _ctr_mes_str(max(ks_ok)) if ks_ok else "",
        "ult_leg_ref": _ctr_mes_str(ref) if ref is not None else "",
        "ult_leg_valor": ult_val, "n_legado": n_leg, "soma_legado": round(soma_leg, 2),
        "convencao": conv, "divergencias": div,
        "parcelas": [{"competencia": x.get("competencia"), "dataMedicao": x.get("dataMedicao"),
                      "dataVencimento": x.get("dataVencimento"),
                      "valor": _ctr_num(x.get("valor"))} for x in parc],
    }


def _ctr_sql(sufixo):
    """SELECT único (Oracle): 1 linha por parcela; planilha sem cronograma sai
    com 1 linha e o CNF vazio. Sem ';' no fim e sem ';' nos textos — o CSV da
    REST é separado por ';' e sem aspas."""
    s = re.sub(r"\W", "", sufixo or "010")
    nome = lambda campo: (f"(SELECT MAX(REPLACE(TRIM(A1.{campo}), ';', ',')) FROM SA1{s} A1 "
                          f"WHERE A1.D_E_L_E_T_ = ' ' AND A1.A1_COD = CNA.CNA_CLIENT "
                          f"AND A1.A1_LOJA = CNA.CNA_LOJACL)")
    return f"""SELECT CN9.CN9_FILIAL AS FILIAL, TRIM(CN9.CN9_NUMERO) AS CONTRATO, CN9.CN9_REVISA AS REVISAO,
       CN9.CN9_SITUAC AS SITUACAO, CN9.CN9_TPCTO AS TIPO_CTR, CN9.CN9_DTINIC AS DT_INICIO,
       CN9.CN9_DTFIM AS DT_FIM, CN9.CN9_CONDPG AS COND_PAG, CN9.CN9_VLATU AS CN9_VLATU,
       CN9.CN9_SALDO AS CN9_SALDO, CNA.CNA_NUMERO AS PLANILHA, CNA.CNA_TIPPLA AS TIPO_PLAN,
       CNA.CNA_CLIENT AS CLIENTE, CNA.CNA_LOJACL AS LOJA, {nome('A1_NOME')} AS NOME_CLIENTE,
       {nome('A1_CGC')} AS CNPJ, CNA.CNA_VLTOT AS CNA_VLTOT, CNA.CNA_SALDO AS CNA_SALDO,
       ITN.QTD_ITENS AS QTD_ITENS, ITN.PRODUTOS AS PRODUTOS, ITN.SOMA_ITENS AS SOMA_CNB,
       ITN.SALDO_MED AS SALDO_MED_CNB, CNF.CNF_NUMERO AS CRONOGRAMA, CNF.CNF_PARCEL AS PARCELA, CNF.CNF_COMPET AS COMPETENCIA,
       CNF.CNF_PRUMED AS DT_PREV_MEDICAO, CNF.CNF_DTVENC AS DT_VENCIMENTO,
       CNF.CNF_VLPREV AS VL_PREVISTO, CNF.CNF_VLREAL AS VL_REALIZADO, CNF.CNF_SALDO AS SALDO_PARCELA
  FROM CN9{s} CN9
  JOIN CNA{s} CNA ON CNA.D_E_L_E_T_ = ' ' AND CNA.CNA_FILIAL = CN9.CN9_FILIAL
   AND CNA.CNA_CONTRA = CN9.CN9_NUMERO AND CNA.CNA_REVISA = CN9.CN9_REVISA
  LEFT JOIN (SELECT CNB_FILIAL, CNB_CONTRA, CNB_REVISA, CNB_NUMERO, COUNT(*) AS QTD_ITENS,
                    LISTAGG(TRIM(CNB_PRODUT), '|') WITHIN GROUP (ORDER BY CNB_ITEM) AS PRODUTOS,
                    SUM(CNB_VLTOT) AS SOMA_ITENS, SUM(CNB_SLDMED) AS SALDO_MED
               FROM CNB{s} WHERE D_E_L_E_T_ = ' '
              GROUP BY CNB_FILIAL, CNB_CONTRA, CNB_REVISA, CNB_NUMERO) ITN
    ON ITN.CNB_FILIAL = CNA.CNA_FILIAL AND ITN.CNB_CONTRA = CNA.CNA_CONTRA
   AND ITN.CNB_REVISA = CNA.CNA_REVISA AND ITN.CNB_NUMERO = CNA.CNA_NUMERO
  LEFT JOIN CNF{s} CNF ON CNF.D_E_L_E_T_ = ' ' AND CNF.CNF_FILIAL = CNA.CNA_FILIAL
   AND CNF.CNF_CONTRA = CNA.CNA_CONTRA AND CNF.CNF_REVISA = CNA.CNA_REVISA
   AND CNF.CNF_NUMPLA = CNA.CNA_NUMERO
 WHERE CN9.D_E_L_E_T_ = ' ' AND CN9.CN9_REVATU = ' '
 ORDER BY CN9.CN9_NUMERO, CNA.CNA_NUMERO, CNF.CNF_NUMERO, CNF.CNF_PARCEL"""


CTR_COLS_OBRIG = {"CONTRATO", "PLANILHA", "CNA_VLTOT", "COMPETENCIA", "VL_PREVISTO"}


def _ctr_parse_protheus(linhas):
    """Linhas do SELECT (1ª = cabeçalho) → planilhas agrupadas com parcelas."""
    if not linhas:
        return None
    cab = [re.sub(r"\W", "", (c or "").strip().upper()) for c in linhas[0]]
    if not CTR_COLS_OBRIG <= set(cab):
        return None
    pl = {}
    for ln in linhas[1:]:
        if not any((c or "").strip() for c in ln):
            continue
        r = {c: (ln[i].strip() if i < len(ln) and ln[i] is not None else "") for i, c in enumerate(cab)}
        chave = _ctr_chave(r.get("CONTRATO"))
        if not chave:
            continue
        # Chave pelo número COMPLETO: a base pode ter 0058/2022 e 0058-IMP/2022
        # ao mesmo tempo (mesmos dígitos, contratos diferentes).
        k = (r.get("FILIAL") or "", (r.get("CONTRATO") or "").strip(), r.get("PLANILHA") or "")
        if k not in pl:
            pl[k] = {"filial": k[0], "contrato": r.get("CONTRATO"), "contrato_chave": chave,
                     "revisao": r.get("REVISAO"), "situacao": r.get("SITUACAO"),
                     "tipo_ctr": r.get("TIPO_CTR"), "dt_inicio": r.get("DT_INICIO"),
                     "dt_fim": r.get("DT_FIM"), "cond_pag": r.get("COND_PAG"),
                     "cn9_vlatu": _ctr_num(r.get("CN9_VLATU")), "cn9_saldo": _ctr_num(r.get("CN9_SALDO")),
                     "planilha": k[2], "tipo_plan": r.get("TIPO_PLAN"),
                     "cliente": r.get("CLIENTE"), "loja": r.get("LOJA"),
                     "nome_cliente": r.get("NOME_CLIENTE"), "cnpj": r.get("CNPJ"),
                     "cna_vltot": _ctr_num(r.get("CNA_VLTOT")), "cna_saldo": _ctr_num(r.get("CNA_SALDO")),
                     "qtd_itens": int(_ctr_num(r.get("QTD_ITENS")) or 0), "produtos": r.get("PRODUTOS"),
                     "soma_cnb": _ctr_num(r.get("SOMA_CNB")), "saldo_med_cnb": _ctr_num(r.get("SALDO_MED_CNB")),
                     "parcelas": []}
        if (r.get("COMPETENCIA") or r.get("PARCELA")):
            pl[k]["parcelas"].append({
                "cronograma": r.get("CRONOGRAMA"), "parcela": r.get("PARCELA"),
                "competencia": r.get("COMPETENCIA"),
                "dataMedicao": r.get("DT_PREV_MEDICAO"), "dataVencimento": r.get("DT_VENCIMENTO"),
                "valor": _ctr_num(r.get("VL_PREVISTO")), "realizado": _ctr_num(r.get("VL_REALIZADO")),
                "saldo": _ctr_num(r.get("SALDO_PARCELA"))})
    for v in pl.values():
        v["n_parcelas"] = len(v["parcelas"])
        v["soma_parcelas"] = round(sum(x["valor"] or 0 for x in v["parcelas"]), 2)
    return list(pl.values())


def _ctr_gravar_coleta(customer, amb, planilhas, origem, environment=None, duracao_ms=0, linhas=0):
    con = db()
    con.autocommit = False
    try:
        with con, con.cursor() as cur:
            cur.execute("""insert into cockpit.ctrimp_coletas
                             (customer, ambiente, origem, environment, duracao_ms, linhas,
                              contratos, planilhas, disparado_por)
                           values (%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                        (customer, amb, origem, environment, duracao_ms, linhas,
                         len({p["contrato_chave"] for p in planilhas}), len(planilhas), current_user()))
            cid = cur.fetchone()[0]
            if planilhas:
                execute_values(cur, """insert into cockpit.ctrimp_protheus
                    (coleta_id, filial, contrato, contrato_chave, revisao, situacao, tipo_ctr,
                     dt_inicio, dt_fim, cond_pag, cn9_vlatu, cn9_saldo, planilha, tipo_plan,
                     cliente, loja, nome_cliente, cnpj, cna_vltot, cna_saldo, qtd_itens, produtos,
                     soma_cnb, saldo_med_cnb, n_parcelas, soma_parcelas, parcelas) values %s
                    on conflict do nothing""",
                    [(cid, p["filial"], p["contrato"], p["contrato_chave"], p["revisao"], p["situacao"],
                      p["tipo_ctr"], p["dt_inicio"], p["dt_fim"], p["cond_pag"], p["cn9_vlatu"],
                      p["cn9_saldo"], p["planilha"], p["tipo_plan"], p["cliente"], p["loja"],
                      p["nome_cliente"], p["cnpj"], p["cna_vltot"], p["cna_saldo"], p["qtd_itens"],
                      p["produtos"], p["soma_cnb"], p["saldo_med_cnb"], p["n_parcelas"],
                      p["soma_parcelas"], json.dumps(p["parcelas"], ensure_ascii=False))
                     for p in planilhas], page_size=500)
            # Guarda as 3 últimas coletas por base: a anterior serve de "antes".
            cur.execute("""delete from cockpit.ctrimp_coletas where customer=%s and ambiente=%s
                             and id not in (select id from cockpit.ctrimp_coletas
                                             where customer=%s and ambiente=%s
                                             order by lido_em desc limit 3)""",
                        (customer, amb, customer, amb))
    finally:
        con.close()
    return cid


def _ctr_lote(customer):
    return q("""select id, nome, carregado_em, carregado_por, contratos, planilhas
                  from cockpit.ctrimp_lotes where customer=%s and planilhas > 0
                 order by carregado_em desc limit 1""", (customer,), one=True)


def _ctr_coleta(customer, amb):
    return q("""select id, ambiente, origem, environment, lido_em, duracao_ms, linhas,
                       contratos, planilhas, disparado_por
                  from cockpit.ctrimp_coletas where customer=%s and ambiente=%s
                 order by lido_em desc limit 1""", (customer, amb), one=True)


def _ctr_par_planilhas(esp, prot):
    """Casa planilhas do JSON (seq 1..n) com as da base (CNA_NUMERO) de UM
    contrato: primeiro por número (000001 = seq 1), o resto por posição.
    A base pode trazer o mesmo número em contratos de nome diferente
    (0058/2022 e 0058-IMP/2022, ou o contrato dividido entre os dois):
    entre os candidatos vence o de CNB igual ao valor dos itens do JSON e,
    depois, o de número igual ao do contrato do JSON."""
    prot = sorted(prot, key=lambda p: (p["planilha"], p.get("contrato") or ""))
    livres = list(prot)
    par = {}
    for e in esp:
        cands = [p for p in livres if (_ctr_num(p["planilha"]) or -1) == e["seq"]]
        if cands:
            v = float(e.get("valor_itens") or 0)
            alvo = (e.get("contrato") or "").strip()
            m = min(cands, key=lambda p: (abs(float(p.get("soma_cnb") or 0) - v) > CTR_TOL,
                                          (p.get("contrato") or "").strip() != alvo))
            par[e["seq"]] = m; livres.remove(m)
    for e in esp:
        if e["seq"] not in par and livres:
            par[e["seq"]] = livres.pop(0)
    return par, livres


def _ctr_diverge_parcelas(pe, pp):
    """Quantas competências diferem (falta num lado ou valor diferente)."""
    a, b = {}, {}
    for x in pe or []:
        a[x.get("competencia")] = a.get(x.get("competencia"), 0) + (x.get("valor") or 0)
    for x in pp or []:
        b[x.get("competencia")] = b.get(x.get("competencia"), 0) + (x.get("valor") or 0)
    return sum(1 for c in set(a) | set(b)
               if c not in a or c not in b or abs(a[c] - b[c]) > CTR_TOL)


def _ctr_por_comp(parcelas, unicas=False, desloca=0):
    """Parcelas → {competência 'MM/AAAA': Σ valor}. unicas: conta uma vez a
    parcela repetida (mesma parcela+competência+valor, cronograma em dobro);
    desloca: meses somados à competência."""
    vistos, m = set(), {}
    for x in parcelas or []:
        k = _ctr_mes(x.get("competencia"))
        if k is None:
            continue
        if unicas:
            ident = (str(x.get("parcela") or "").strip(), k, round(x.get("valor") or 0, 2))
            if ident in vistos:
                continue
            vistos.add(ident)
        c = _ctr_mes_str(k + desloca)
        m[c] = round(m.get(c, 0) + (x.get("valor") or 0), 2)
    return m


def _ctr_cronograma(pe, pp):
    """Compara cronograma JSON × CNF de uma planilha.
    → (classe, em_dobro, {comp: valor da CNF ajustada}) — classe ∈ igual |
    deslocada | diferente | sem. Com mais de um CNF_NUMERO na planilha
    (cronograma em dobro) a comparação usa só o cronograma que bate com o
    JSON (ou o de menor número); sem CNF_NUMERO (coleta antiga) tira as
    parcelas repetidas. Se a planilha está deslocada, a CNF ajustada move a
    competência +1 mês."""
    a = _ctr_por_comp(pe)
    igual = lambda x, y: set(x) == set(y) and all(abs(x[c] - y[c]) <= CTR_TOL for c in x)
    grupos = {}
    for x in pp or []:
        grupos.setdefault(str(x.get("cronograma") or "").strip(), []).append(x)
    if len(grupos) > 1 or (grupos and "" not in grupos):
        dobro = len(grupos) > 1
        cands = [grupos[k] for k in sorted(grupos)]
    else:
        lista = grupos.get("", [])
        bruto = sum(1 for x in lista if _ctr_mes(x.get("competencia")) is not None)
        unicas = len({(str(x.get("parcela") or "").strip(), _ctr_mes(x.get("competencia")), round(x.get("valor") or 0, 2))
                      for x in lista if _ctr_mes(x.get("competencia")) is not None})
        dobro = bruto > unicas
        cands = [lista]
    melhor = None
    for g in cands:
        b = _ctr_por_comp(g, unicas=True)
        if not a and not b:
            r = ("sem", dobro, b)
        elif igual(a, b):
            r = ("igual", dobro, b)
        elif igual(a, _ctr_por_comp(g, unicas=True, desloca=1)):
            r = ("deslocada", dobro, _ctr_por_comp(g, unicas=True, desloca=1))
        else:
            r = ("diferente", dobro, b)
        if melhor is None or (melhor[0] == "diferente" and r[0] != "diferente"):
            melhor = r
    return melhor or ("sem" if not a else "diferente", dobro, {})


def _ctr_cronogramas(pp):
    """Parcelas da base → [{numero, n, soma, realizado}] por CNF_NUMERO."""
    g = {}
    for x in pp or []:
        k = str(x.get("cronograma") or "").strip() or "—"
        c = g.setdefault(k, {"numero": k, "n": 0, "soma": 0.0, "realizado": 0.0})
        c["n"] += 1
        c["soma"] = round(c["soma"] + (x.get("valor") or 0), 2)
        c["realizado"] = round(c["realizado"] + (x.get("realizado") or 0), 2)
    return [g[k] for k in sorted(g)]


def _ctr_comparar(customer, amb):
    lote, col = _ctr_lote(customer), _ctr_coleta(customer, amb)
    esp = q("""select contrato, contrato_chave, seq, arquivo, tipo_venda, cliente_ctr, loja_ctr,
                      cliente, loja, tipo_plan, produtos, data_inicio, vigencia, cond_pag, vendedor,
                      valor_original, valor_itens, n_legado, soma_legado, ult_leg_ref, ult_leg_valor,
                      n_parcelas, soma_parcelas, valor_mensal, prim_comp, ult_comp, convencao,
                      divergencias, parcelas
                 from cockpit.ctrimp_esperado where lote_id=%s""", (lote["id"],)) if lote else []
    prot = q("""select * from cockpit.ctrimp_protheus where coleta_id=%s""", (col["id"],)) if col else []
    pe_por, pp_por = {}, {}
    for e in esp:
        pe_por.setdefault(e["contrato_chave"], []).append(e)
    for p in prot:
        pp_por.setdefault(p["contrato_chave"], []).append(p)
    f = lambda v: float(v) if v is not None else None
    linhas = []
    for chave, es in pe_por.items():
        ps = pp_por.get(chave, [])
        par, sobra = _ctr_par_planilhas(es, ps) if ps else ({}, [])
        for e in sorted(es, key=lambda x: x["seq"]):
            p = par.get(e["seq"])
            pd = []
            if col:
                if not ps:
                    pd.append("P01")
                elif not p:
                    pd.append("P02")
                else:
                    if (p["cliente"] or "").strip() != (e["cliente"] or "").strip() or \
                       (p["loja"] or "").strip() != (e["loja"] or "").strip():
                        pd.append("P04")
                    if abs((f(p["soma_cnb"]) or 0) - (f(e["valor_itens"]) or 0)) > CTR_TOL:
                        pd.append("P05")
                    if (p["n_parcelas"] or 0) != (e["n_parcelas"] or 0):
                        pd.append("P06")
                    if abs((f(p["soma_parcelas"]) or 0) - (f(e["soma_parcelas"]) or 0)) > CTR_TOL:
                        pd.append("P07")
                    cls, dobro, _aj = _ctr_cronograma(e["parcelas"], p["parcelas"])
                    if _ctr_diverge_parcelas(e["parcelas"], p["parcelas"]):
                        pd.append("P08")
                    if dobro:
                        pd.append("P11")
                    if cls == "deslocada":
                        pd.append("P12")
                    if (p["situacao"] or "").strip() != "05":
                        pd.append("P09")
                    if not p["n_parcelas"] and (f(p["cna_saldo"]) or 0) > CTR_TOL:
                        pd.append("P10")
                        if (f(e["soma_legado"]) or 0) >= (f(e["valor_original"]) or 0) - CTR_TOL:
                            pd.append("P13")
            linhas.append({
                "contrato": e["contrato"], "chave": chave, "seq": e["seq"], "tipo": e["tipo_venda"],
                "cliente": f"{e['cliente']}/{e['loja']}", "cliente_ctr": f"{e['cliente_ctr']}/{e['loja_ctr']}",
                "tipo_plan": e["tipo_plan"], "produtos": e["produtos"], "inicio": e["data_inicio"],
                "vigencia": e["vigencia"], "vendedor": e["vendedor"],
                "valor_original": f(e["valor_original"]), "valor_itens": f(e["valor_itens"]),
                "n_legado": e["n_legado"], "soma_legado": f(e["soma_legado"]),
                "ult_leg_ref": e["ult_leg_ref"], "ult_leg_valor": f(e["ult_leg_valor"]),
                "n_parcelas": e["n_parcelas"], "soma_parcelas": f(e["soma_parcelas"]),
                "valor_mensal": f(e["valor_mensal"]), "prim_comp": e["prim_comp"],
                "ult_comp": e["ult_comp"], "convencao": e["convencao"],
                "div_json": list(e["divergencias"] or []), "div_base": pd,
                "p": None if not p else {
                    "contrato": p["contrato"], "planilha": p["planilha"], "filial": p["filial"], "revisao": p["revisao"],
                    "situacao": p["situacao"], "tipo_ctr": p["tipo_ctr"],
                    "cliente": f"{p['cliente']}/{p['loja']}", "nome": p["nome_cliente"],
                    "cnpj": p["cnpj"], "cna_vltot": f(p["cna_vltot"]), "cna_saldo": f(p["cna_saldo"]),
                    "soma_cnb": f(p["soma_cnb"]), "n_parcelas": p["n_parcelas"],
                    "soma_parcelas": f(p["soma_parcelas"]),
                    "cronograma": cls, "em_dobro": dobro,
                    "cronogramas": _ctr_cronogramas(p["parcelas"])},
            })
        for p in sobra:
            linhas.append({"contrato": p["contrato"], "chave": chave, "seq": None, "tipo": None,
                           "cliente": f"{p['cliente']}/{p['loja']}", "div_json": [], "div_base": ["P03"],
                           "p": {"planilha": p["planilha"], "situacao": p["situacao"],
                                 "cliente": f"{p['cliente']}/{p['loja']}", "nome": p["nome_cliente"],
                                 "cna_vltot": f(p["cna_vltot"]), "cna_saldo": f(p["cna_saldo"]),
                                 "soma_cnb": f(p["soma_cnb"]), "n_parcelas": p["n_parcelas"],
                                 "soma_parcelas": f(p["soma_parcelas"])}})
    # Contratos da base que não estão no JSON não entram: a base tem outros
    # contratos legítimos. A conta deles vai no resumo.
    fora = len({(p["contrato"] or "").strip() for c in set(pp_por) - set(pe_por) for p in pp_por[c]})
    nomes = {}
    for p in prot:
        if p["nome_cliente"]:
            nomes[f"{p['cliente']}/{p['loja']}"] = p["nome_cliente"]
    return lote, col, linhas, fora, nomes


@app.get("/api/contratos/<customer>")
def api_contratos(customer):
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "contratos")):
        return d
    amb = _amb_path(request.args.get("ambiente") or "producao") or "producao"
    lote, col, linhas, fora, nomes = _ctr_comparar(customer, amb)
    return _json({"ok": True, "customer": customer, "ambiente": amb, "lote": lote,
                  "coleta": col, "coletas": {a: _ctr_coleta(customer, a) for a in AMBIENTES},
                  "ambientes": {a: bool(_cfg_ambiente(customer, a)) for a in AMBIENTES},
                  "codigos": {k: {"titulo": v[0], "impacto": v[1], "ajuste": v[2]}
                              for k, v in CTR_CODIGOS.items()},
                  "linhas": linhas, "contratos_fora_do_json": fora, "nomes": nomes})


@app.get("/api/contratos/<customer>/planilha")
def api_contratos_planilha(customer):
    """Parcelas lado a lado de UMA planilha: ?chave=01042022&seq=1&ambiente=producao"""
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "contratos")):
        return d
    amb = _amb_path(request.args.get("ambiente") or "producao") or "producao"
    chave = _ctr_chave(request.args.get("chave"))
    seq = int(request.args.get("seq") or 0)
    lote, col = _ctr_lote(customer), _ctr_coleta(customer, amb)
    es = q("""select contrato, seq, valor_itens, parcelas from cockpit.ctrimp_esperado
               where lote_id=%s and contrato_chave=%s""", (lote["id"], chave)) if lote else []
    ps = q("""select contrato, planilha, cliente, loja, situacao, soma_cnb, parcelas from cockpit.ctrimp_protheus
               where coleta_id=%s and contrato_chave=%s""", (col["id"], chave)) if col else []
    par, _s = _ctr_par_planilhas(es, ps) if ps else ({}, [])
    e = next((x for x in es if x["seq"] == seq), None)
    p = par.get(seq)
    return _json({"ok": True, "esperado": (e or {}).get("parcelas") or [],
                  "protheus": (p or {}).get("parcelas") or [], "planilha": (p or {}).get("planilha")})


@app.get("/api/contratos/<customer>/competencias")
def api_contratos_competencias(customer):
    """Valor a faturar por competência, planilha a planilha (para a vista
    "Por competência"): j = cronograma do JSON; b = CNF como está na base;
    a = CNF ajustada (sem parcelas em dobro e, nas planilhas deslocadas,
    competência +1 mês). Linhas casadas como em /api/contratos."""
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "contratos")):
        return d
    amb = _amb_path(request.args.get("ambiente") or "producao") or "producao"
    lote, col = _ctr_lote(customer), _ctr_coleta(customer, amb)
    es = q("""select contrato, contrato_chave, seq, valor_itens, parcelas from cockpit.ctrimp_esperado where lote_id=%s""",
           (lote["id"],)) if lote else []
    ps = q("""select contrato, contrato_chave, planilha, soma_cnb, parcelas from cockpit.ctrimp_protheus where coleta_id=%s""",
           (col["id"],)) if col else []
    pe_por, pp_por = {}, {}
    for e in es:
        pe_por.setdefault(e["contrato_chave"], []).append(e)
    for p in ps:
        pp_por.setdefault(p["contrato_chave"], []).append(p)
    out = []
    for chave, lista in pe_por.items():
        esc = pp_por.get(chave, [])
        par, _s = _ctr_par_planilhas(lista, esc) if esc else ({}, [])
        for e in lista:
            p = par.get(e["seq"])
            pp = (p or {}).get("parcelas") or []
            _c, _d, aj = _ctr_cronograma(e["parcelas"], pp)
            out.append({"chave": chave, "seq": e["seq"], "j": _ctr_por_comp(e["parcelas"]),
                        "b": _ctr_por_comp(pp), "a": aj if p else {}})
    fora = {}
    for chave, lista in pp_por.items():
        if chave in pe_por:
            continue
        for p in lista:
            for c, v in _ctr_por_comp(p["parcelas"]).items():
                fora[c] = round(fora.get(c, 0) + v, 2)
    return _json({"ok": True, "planilhas": out, "fora_do_json": fora,
                  "coleta": col and col.get("id"), "lote": lote and lote.get("id")})


@app.post("/api/contratos/<customer>/esperado")
def api_contratos_esperado(customer):
    """Recebe as planilhas resumidas dos JSONs (em lotes) e grava o ESPERADO.

        POST /api/contratos/000348D0/esperado
        {"lote": null|123, "nome": "CONTRATOS-IMPORTADOS-15-12", "planilhas": [...]}

    lote null abre um lote novo; os envios seguintes mandam o id devolvido.
    """
    if (r := require_interno()):
        return r
    if (d := deny_aba(customer, "contratos")):
        return d
    corpo = request.get_json(silent=True) or {}
    pls = corpo.get("planilhas") or []
    if not pls:
        return _err(400, "Nenhuma planilha recebida.")
    if len(pls) > CTR_MAX_PLANILHAS_POR_ENVIO:
        return _err(413, f"Mande no máximo {CTR_MAX_PLANILHAS_POR_ENVIO} planilhas por envio.")
    lote = corpo.get("lote")
    if lote:
        ok = q("select id from cockpit.ctrimp_lotes where id=%s and customer=%s",
               (int(lote), customer), one=True)
        if not ok:
            return _err(404, "Lote não encontrado para este cliente — recomece o envio.")
        lote = ok["id"]
    else:
        lote = q("""insert into cockpit.ctrimp_lotes (customer, nome, carregado_por)
                    values (%s,%s,%s) returning id""",
                 (customer, (corpo.get("nome") or "")[:200] or None, current_user()), one=True)["id"]
    linhas = []
    for p in pls:
        num = str(p.get("contrato") or "").strip()
        chave = _ctr_chave(num)
        if not chave:
            continue
        a = _ctr_analisa(p)
        linhas.append((lote, customer, (p.get("arquivo") or "")[:200], num, chave, int(p.get("seq") or 1),
                       p.get("tipoVenda"), p.get("clienteCtr"), p.get("lojaCtr"), p.get("cliente"),
                       p.get("loja"), p.get("tipoPlanilha"),
                       "|".join(str(i.get("produto") or "") for i in (p.get("itens") or [])),
                       p.get("dataInicio"), int(p.get("vigencia") or 0) or None, p.get("condicaoPagamento"),
                       p.get("vendedor"), _ctr_num(p.get("valorOriginal")), a["valor_itens"],
                       a["n_legado"], a["soma_legado"], a["ult_leg_ref"], a["ult_leg_valor"],
                       a["n_parcelas"], a["soma_parcelas"], a["valor_mensal"], a["prim_comp"],
                       a["ult_comp"], a["convencao"], a["divergencias"],
                       json.dumps(a["parcelas"], ensure_ascii=False)))
    with db() as c, c.cursor() as cur:
        execute_values(cur, """insert into cockpit.ctrimp_esperado
            (lote_id, customer, arquivo, contrato, contrato_chave, seq, tipo_venda, cliente_ctr,
             loja_ctr, cliente, loja, tipo_plan, produtos, data_inicio, vigencia, cond_pag, vendedor,
             valor_original, valor_itens, n_legado, soma_legado, ult_leg_ref, ult_leg_valor,
             n_parcelas, soma_parcelas, valor_mensal, prim_comp, ult_comp, convencao,
             divergencias, parcelas) values %s
            on conflict (lote_id, contrato_chave, seq) do update set
              arquivo=excluded.arquivo, valor_itens=excluded.valor_itens,
              n_parcelas=excluded.n_parcelas, soma_parcelas=excluded.soma_parcelas,
              divergencias=excluded.divergencias, parcelas=excluded.parcelas""",
            linhas, page_size=200)
        cur.execute("""update cockpit.ctrimp_lotes l set
                         contratos=(select count(distinct contrato_chave) from cockpit.ctrimp_esperado where lote_id=l.id),
                         planilhas=(select count(*) from cockpit.ctrimp_esperado where lote_id=l.id)
                       where id=%s""", (lote,))
    return _json({"ok": True, "lote": lote, "gravadas": len(linhas)})


@app.get("/api/contratos/<customer>/script")
def api_contratos_script(customer):
    if (r := require_interno()):
        return r
    if (d := deny_aba(customer, "contratos")):
        return d
    amb = _amb_path(request.args.get("ambiente") or "producao") or "producao"
    cfg = _cfg_ambiente(customer, amb) or {}
    sufixo = _aud_sufixo(cfg) if cfg else "010"
    rot = {"producao": "Producao", "teste": "Teste"}[amb]
    sql = (f"-- Contratos importados - {customer} - base {rot} - sufixo {sufixo} - Oracle.\n"
           "-- 1 linha por parcela (CNF). Exportar o resultado em CSV com cabecalho.\n" + _ctr_sql(sufixo))
    return _json({"ok": True, "ambiente": amb, "sufixo": sufixo, "sql": sql})


@app.post("/api/contratos/<customer>/coletar")
def api_contratos_coletar(customer):
    """Lê CN9/CNA/CNB/CNF/SA1 de UMA base pela REST e grava a coleta."""
    if (r := require_interno()):
        return r
    if (d := deny_aba(customer, "contratos")):
        return d
    amb = _amb_path(request.args.get("ambiente") or "")
    if not amb:
        return _err(400, "Ambiente inválido — use 'producao' ou 'teste'.")
    cfg = _cfg_ambiente(customer, amb)
    if not cfg:
        return _err(404, f"Ambiente {amb} ainda não cadastrado — preencha a REST em ⚙ Ambiente.")
    if not cfg.get("ativo"):
        return _err(409, f"Ambiente {amb} está inativo.")
    if (cfg.get("banco") or "oracle").lower() != "oracle":
        return _err(409, "O SELECT dos contratos está escrito para Oracle. Use 🗄 Script SQL "
                         "adaptado e suba o CSV.")
    ini = time.time()
    try:
        heads, auth, tok, _tmo = _sessao_protheus(cfg, customer, amb)
    except RuntimeError as e:
        return _err(500, str(e))
    if not tok:
        return _err(409, "Sem token cadastrado para este ambiente — a REST recusa sem o X-TSC-Token.")
    prazo = min(int(cfg.get("timeout_s") or 45), TIMEOUT_TETO)
    try:
        r = requests.post(f"{cfg['url_rest']}/query",
                          json={"token": tok, "tipo": "cadastros", "sql": _ctr_sql(_aud_sufixo(cfg)),
                                "limite": max(int(cfg.get("limite_linhas") or 50000), 50000)},
                          headers=heads, auth=auth,
                          params={"empresa": cfg.get("empresa") or "01", "filial": cfg.get("filial") or "01"},
                          timeout=prazo, verify=_verifica_tls(cfg))
    except requests.RequestException as e:
        _log_coleta(customer, amb, "contratos", ini, False, erro=type(e).__name__)
        return _err(502, f"Falha ao chamar a base: {type(e).__name__}. Sem resposta em {prazo}s — "
                         "use 🗄 Script SQL no console TCloud e suba o CSV.")
    dados = _json_da_resposta(r)
    if r.status_code >= 400 or not dados.get("ok"):
        msg = dados.get("erro") or f"HTTP {r.status_code}: {_trecho(r)}"
        _log_coleta(customer, amb, "contratos", ini, False, erro=msg, http_status=r.status_code)
        return _err(502, msg)
    if dados.get("truncado"):
        return _err(502, "A leitura bateu o limite de linhas e veio truncada. Suba o limite em "
                         "⚙ Ambiente ou use 🗄 Script SQL.")
    linhas = _aud_csv(dados.get("csv") or "")
    pls = _ctr_parse_protheus(linhas)
    if pls is None:
        return _err(502, "A base respondeu, mas sem as colunas esperadas (CONTRATO, PLANILHA, "
                         "CNA_VLTOT, COMPETENCIA, VL_PREVISTO).")
    _ctr_gravar_coleta(customer, amb, pls, "rest", environment=dados.get("environment"),
                       duracao_ms=int((time.time() - ini) * 1000), linhas=max(len(linhas) - 1, 0))
    _log_coleta(customer, amb, "contratos", ini, True, linhas=max(len(linhas) - 1, 0), itens=len(pls))
    return api_contratos(customer)


@app.post("/api/contratos/<customer>/upload")
def api_contratos_upload(customer):
    """CSV do 🗄 Script SQL rodado no console TCloud.

        POST /api/contratos/000348D0/upload?ambiente=producao
        {"arquivos": [{"nome": "contratos.csv", "texto": "FILIAL;CONTRATO;..."}]}
    """
    if (r := require_interno()):
        return r
    if (d := deny_aba(customer, "contratos")):
        return d
    amb = _amb_path(request.args.get("ambiente") or "")
    if not amb:
        return _err(400, "Ambiente inválido — use 'producao' ou 'teste'.")
    arqs = (request.get_json(silent=True) or {}).get("arquivos") or []
    if not arqs:
        return _err(400, "Nenhum arquivo recebido.")
    todas, n = [], 0
    for a in arqs:
        linhas = _proto_linhas_csv(a.get("texto") or "")
        pls = _ctr_parse_protheus(linhas)
        if pls is None:
            return _err(400, f"{a.get('nome')}: cabeçalho fora do padrão do script "
                             "(precisa de CONTRATO, PLANILHA, CNA_VLTOT, COMPETENCIA, VL_PREVISTO).")
        todas += pls
        n += max(len(linhas) - 1, 0)
    ini = time.time()
    _ctr_gravar_coleta(customer, amb, todas, "upload", environment="upload", linhas=n)
    _log_coleta(customer, amb, "contratos", ini, True, linhas=n, itens=len(todas))
    return api_contratos(customer)


# ============================================================================
#  PAINEL CP — as duas filas que travam o faturamento do coordenador
# ============================================================================
# A PERGUNTA é "o que está parado na minha mão e na da minha equipe?", e ela
# tem DUAS filas que não se misturam:
#
#   LANÇAMENTO → a agenda aconteceu e ninguém gerou a OS. Quem destrava é o
#                CONSULTOR (ou o CP, lançando por ele). Fonte: a agenda da
#                célula na API Totvs SC, lida AO VIVO.
#   ACEITE     → a OS existe, foi assinada, e o CLIENTE não aceitou. Quem
#                destrava é o RESPONSÁVEL no cliente. Fonte: cockpit.os_aceites,
#                que o cockpit-unico-tsc sincroniza do tspace/TConecta.
#
# Confundi-las esconde o problema: uma OS pendente de aceite JÁ foi lançada, e
# uma agenda pendente de lançamento ainda não tem OS para ninguém aceitar. Por
# isso são dois blocos, duas fontes e dois donos da ação — nunca um total só.
#
# POR QUE A AGENDA E NÃO O CRONOGRAMA: o cronograma
# (/PCITConectaProjetos/cronograma) também traz as agendas, mas é UMA CHAMADA
# POR PROJETO — o CP com mais carteira aqui tem 211 projetos ativos, o que
# estoura os 60s da Vercel em uma ordem de grandeza. O endpoint de agenda
# devolve a célula inteira do período em duas ou três páginas e cada registro
# já responde `service_order_exist`: exatamente "a OS foi gerada?". Não
# inferimos isso do status — status conta o ciclo da agenda, não o da OS.

# A rota da agenda no host do Tasks não está documentada e pode mudar de nome
# entre releases. Tentamos os candidatos em ordem, guardamos o que respondeu na
# instância quente e deixamos TASKS_AGENDA_PATH para fixar sem deploy de código.
CP_AGENDA_PATHS = tuple(dict.fromkeys(p for p in (
    os.environ.get("TASKS_AGENDA_PATH", "").strip(),
    "/PCITConectaResourceSchedule",
    "/PCITConectaProjetos/agenda",
) if p))
_cp_agenda_path = None            # candidato que funcionou nesta instância

CP_STATUS_LABEL = {"P": "Planejado", "C": "Confirmado", "S": "Em espera",
                   "ZA": "Apontado", "ZV": "Cancelado"}
# ZV = cancelada: não é pendência de ninguém. ZA = já apontada.
CP_STATUS_FORA = {"ZV", "ZA"}
# A CÉLULA. Sem `region` o endpoint devolve a agenda da TOTVS SC INTEIRA — no
# primeiro uso real vieram 1242 consultores e a paginação morreu no teto de
# tempo antes de terminar, com os totais saindo por baixo. A célula é a mesma
# regional que já recorta o sync de projetos (SYNC_REGIOES = 201, 202, 211), e
# o endpoint só aceita UMA região por chamada — por isso uma chamada por região.
# CP_REGIOES vazio volta ao comportamento antigo (a empresa toda).
CP_REGIOES = tuple(r.strip() for r in os.environ.get(
    "CP_REGIOES", ",".join(sorted(SYNC_REGIOES))).split(",") if r.strip())
CP_PAGESIZE = 100
CP_MAX_PAGINAS = 12
CP_TETO_S = 40                    # a função morre em 60s; sai antes e avisa
CP_FAIXAS = (("0-3", 0, 3), ("4-5", 4, 5), ("6-10", 6, 10),
             ("11-15", 11, 15), ("16+", 16, 10 ** 6))
TZ_SP = timezone(timedelta(hours=-3))


def _cp_hoje():
    """Hoje em Florianópolis. A função roda em UTC na Vercel: depois das 21h
    locais já é o dia seguinte em UTC e a agenda de HOJE apareceria atrasada."""
    return datetime.now(TZ_SP).date()


def _cp_dia(s):
    try:
        return date.fromisoformat(str(s)[:10])
    except Exception:
        return None


def _cp_faixa(dias):
    for nome, lo, hi in CP_FAIXAS:
        if lo <= dias <= hi:
            return nome
    return "16+"


def _cp_norm(s):
    """Nome comparável. Duas sujeiras reais do cadastro do Protheus:
    o prefixo '(*)' (marca matrícula inativa, NÃO é outro coordenador) e o
    acento, que vem de três encodings diferentes dependendo do endpoint."""
    s = re.sub(r"^\(\*\)\s*", "", (s or "").strip())
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", s).strip().upper()


def _cp_coordenadores():
    """Catálogo de CPs a partir de cockpit.projetos, agrupado pelo nome
    normalizado: o mesmo coordenador aparece como 'ALESSANDRA TATIANA VITI' e
    '(*) ALESSANDRA TATIANA VITI', e com matrículas diferentes quando trocou de
    código — guardamos TODOS os códigos, senão a lente por `owner` perde a
    agenda criada com a matrícula antiga."""
    rows = q("""select p.nome_coordenador_projeto nome,
                       p.raw->>'codigo_coordenador_projeto' cod,
                       p.codigo_cliente_projeto cli, p.codigo_projeto cod_proj,
                       coalesce(c.nome, p.nome_cliente_projeto) cli_nome,
                       p.descricao_projeto desc_proj, p.status_projeto st
                from cockpit.projetos p
                left join cockpit.clientes c on c.customer = p.codigo_cliente_projeto""")
    out = {}
    for r in rows:
        k = _cp_norm(r["nome"])
        if not k:
            continue
        c = out.setdefault(k, {"chave": k, "nome": _cp_norm(r["nome"]).title(),
                               "codigos": set(), "clientes": {},
                               "projetos": {}, "ativos": 0})
        if (r["cod"] or "").strip():
            c["codigos"].add(r["cod"].strip())
        vivo = (r["st"] or "") not in ("Finalizado", "Cancelado")
        if r["cli"]:
            # O cliente é a unidade do seletor da tela, então guarda nome e
            # contagem aqui: montar isso na rota exigiria varrer tudo de novo.
            cli = c["clientes"].setdefault(r["cli"], {
                "codigo": r["cli"], "nome": r["cli_nome"] or r["cli"],
                "projetos": 0, "ativos": 0})
            cli["projetos"] += 1
            cli["ativos"] += 1 if vivo else 0
            if r["cli_nome"]:
                cli["nome"] = r["cli_nome"]
        if r["cod_proj"]:
            c["projetos"][r["cod_proj"]] = {
                "cliente": r["cli"], "cliente_nome": r["cli_nome"],
                "descricao": r["desc_proj"], "status": r["st"]}
        if vivo:
            c["ativos"] += 1
    return out


def _cp_palpite(coords, nome_login):
    """Casa 'Reges Werlang' (nome do login) com 'REGES PAULO WERLANG' (nome do
    Protheus): TODO token do login tem de estar no nome do CP. O nome do meio
    não é exigido porque o login quase nunca o traz. Se dois CPs casarem, não
    adivinhamos — devolve None e a tela pede para escolher."""
    toks = [t for t in _cp_norm(nome_login).split(" ") if len(t) > 1]
    if not toks:
        return None
    casa = [k for k in coords if all(t in k.split(" ") for t in toks)]
    return casa[0] if len(casa) == 1 else None


def _cp_agenda_pagina(params):
    """GET na agenda tentando os candidatos de rota. 400/404/405 = a rota não
    existe NESTE host, então passa para o próximo; qualquer outro erro sobe."""
    global _cp_agenda_path
    ordem = ([_cp_agenda_path] if _cp_agenda_path else [])
    ordem += [p for p in CP_AGENDA_PATHS if p != _cp_agenda_path]
    erros = []
    for p in ordem:
        try:
            d = pci_get(f"{TASKS_BASE}{p}", params)
        except requests.exceptions.HTTPError as ex:
            cod = getattr(ex.response, "status_code", 0)
            if cod in (400, 404, 405):
                erros.append(f"{p} -> HTTP {cod}")
                _cp_agenda_path = None
                continue
            raise
        _cp_agenda_path = p
        return d, p
    raise PCIUnavailable(
        "Não encontrei o endpoint de agenda na API Totvs SC (" + "; ".join(erros)
        + "). Configure TASKS_AGENDA_PATH com a rota correta.")


def _cp_agenda(de, ate, regioes=None, cliente=""):
    """Agenda da CÉLULA no período — todo mundo que tem agenda, não só o CP.
    A resposta é items[] = {resource, scheduleData[]}, uma entrada por
    consultor com todos os compromissos dele na janela.

    DOIS recortes vão na própria API, e não no Python depois:

    `region` — o endpoint só aceita UMA região por chamada, então varremos as
    regiões da célula uma a uma. Sem isso ele devolve a TOTVS SC inteira (1242
    consultores no primeiro uso real) e a paginação morre no teto de tempo com
    os totais saindo por baixo.

    `customer` — mesmo motivo, quando a tela está recortada por cliente. O
    filtro por cliente é REFEITO em _cp_pendentes: se a API ignorar o
    parâmetro, o resultado continua certo. O de região não dá para refazer,
    porque o recurso pode vir com region vazia ou "000" e seria pior derrubar
    gente de verdade do que confiar no filtro do servidor."""
    ini = time.time()
    regioes = list(regioes) if regioes else [""]
    itens, paginas, rota, truncado = [], 0, None, False
    lidas = []
    for reg in regioes:
        pagina = 0
        while pagina < CP_MAX_PAGINAS:
            pagina += 1
            paginas += 1
            d, rota = _cp_agenda_pagina({
                "dateStart": de, "dateEnd": ate, "resource": "", "region": reg,
                "customer": cliente, "project": "", "owner": "", "team": "false",
                "view": "", "page": pagina, "pagesize": CP_PAGESIZE,
                "filterCustomer": "false"})
            lote = d.get("items") if isinstance(d, dict) else None
            if not isinstance(lote, list) or not lote:
                break
            itens.extend(lote)
            if len(lote) < CP_PAGESIZE:
                break
            if time.time() - ini > CP_TETO_S:
                truncado = True
                break
        lidas.append(reg or "(todas)")
        if truncado:
            break
    return itens, {"rota": rota, "paginas": paginas, "recursos": len(itens),
                   "regioes": lidas, "regioes_pedidas": [r or "(todas)" for r in regioes],
                   "truncado": truncado}


def _cp_pendentes(itens, hoje, coord, coords, allowed, cliente=""):
    """Achata a agenda e separa o que está PENDENTE DE LANÇAMENTO.

    Pendente = a data já passou (ou é hoje) E não existe OS. `service_order_exist`
    é o campo da própria API; status só tira o que morreu (ZV) ou já foi
    apontado (ZA). Agenda futura não é atraso — é plano."""
    c = coords.get(coord) or {}
    cod_cp = {x.upper() for x in (c.get("codigos") or set())}
    projetos_cp = c.get("projetos") or {}
    out, vistos = [], set()
    for it in itens:
        res = (it.get("resource") or {}) if isinstance(it, dict) else {}
        for a in (it.get("scheduleData") or []):
            if not isinstance(a, dict):
                continue
            # Varremos uma região por chamada: um consultor cadastrado em duas
            # regiões voltaria duas vezes e a agenda dele contaria em dobro.
            ident = a.get("id")
            if ident is not None:
                if ident in vistos:
                    continue
                vistos.add(ident)
            dia = _cp_dia(a.get("date"))
            if not dia or dia > hoje:
                continue
            st = (a.get("status") or "").strip().upper()
            if st in CP_STATUS_FORA or a.get("service_order_exist"):
                continue
            cust = (a.get("customer") or "").strip()
            if allowed is not None and cust and cust not in allowed:
                continue
            if cliente and cust != cliente:
                continue
            proj = a.get("project")
            proj = (proj[0] if isinstance(proj, list) and proj else proj) or ""
            proj = str(proj).strip()
            pnome = a.get("project_name")
            pnome = (pnome[0] if isinstance(pnome, list) and pnome else pnome) or ""
            owner = (a.get("owner") or "").strip()
            # DUAS LENTES, e a tela deixa o CP escolher: 'owner' = a agenda é
            # dela (ela marcou / responde por ela); 'coord' = o projeto é dela,
            # mesmo que outro tenha marcado a agenda.
            por = []
            if coord and (owner.upper() in cod_cp
                          or _cp_norm(a.get("owner_name")) == coord):
                por.append("owner")
            if coord and proj in projetos_cp:
                por.append("coord")
            if coord and not por:
                continue
            mods = a.get("modulo") or []
            atvs = a.get("activities") or []
            out.append({
                "id": a.get("id"),
                "data": dia.isoformat(),
                "dias": (hoje - dia).days,
                "faixa": _cp_faixa((hoje - dia).days),
                "consultor_cod": (a.get("resource") or res.get("code") or "").strip(),
                "consultor": (res.get("nome") or a.get("nome") or "").strip(),
                "consultor_email": (res.get("email") or "").strip(),
                "owner": owner,
                "owner_nome": (a.get("owner_name") or "").strip(),
                "cliente": cust,
                "cliente_nome": (a.get("customer_name") or "").strip(),
                "regiao": (a.get("customer_region") or "").strip(),
                "projeto": proj,
                "projeto_nome": str(pnome).strip(),
                "titulo": (a.get("title") or "").strip(),
                "modulo": ", ".join(str(m).strip() for m in mods if str(m).strip())
                          if isinstance(mods, list) else str(mods).strip(),
                "atividade": ", ".join(str(x).strip() for x in atvs if str(x).strip())
                             if isinstance(atvs, list) else str(atvs).strip(),
                "hora_inicio": (a.get("hourStart") or "").strip(),
                "hora_fim": (a.get("hourEnd") or "").strip(),
                "horas": float(a.get("estimativa") or 0),
                "realizada": float(a.get("realizada") or 0),
                "local": (a.get("local") or "").strip(),
                "observacao": (a.get("observacao") or "").strip(),
                "status": st,
                "status_label": CP_STATUS_LABEL.get(st, st or "—"),
                "por": por,
            })
    out.sort(key=lambda r: (-r["dias"], r["consultor"], r["cliente_nome"]))
    return out


@app.get("/api/cp/contexto")
def api_cp_contexto():
    """Quem são os CPs, quantos projetos cada um tem, qual deles é o usuário —
    e os CLIENTES do CP pedido (ou do palpite, na primeira carga).

    A lista de clientes vem só do CP em foco, nunca de todos: o maior deles tem
    162 clientes ativos e mandar isso para os ~25 coordenadores engordaria a
    resposta em centenas de KB para a tela usar um só."""
    if (r := require_interno()):
        return r
    allowed = allowed_customers()
    coords = _cp_coordenadores()
    eu = effective_user() or ""
    rl = q("select nome from cockpit.usuarios_login where lower(email)=%s",
           (eu.lower(),), one=True) if eu else None
    nome = (rl or {}).get("nome") or (read_session() or {}).get("n") or ""
    palpite = _cp_palpite(coords, nome)
    lista = []
    for k, c in coords.items():
        if allowed is not None and not (set(c["clientes"]) & allowed):
            continue
        lista.append({"chave": k, "nome": c["nome"], "ativos": c["ativos"],
                      "projetos": len(c["projetos"]), "clientes": len(c["clientes"]),
                      "codigos": sorted(c["codigos"])})
    lista.sort(key=lambda x: (-x["ativos"], x["nome"]))

    foco = _cp_norm(request.args.get("coord") or "") or palpite or ""
    if foco not in coords:
        foco = ""
    clientes = [cli for cod, cli in (coords.get(foco) or {}).get("clientes", {}).items()
                if allowed is None or cod in allowed]
    clientes.sort(key=lambda x: (x["nome"] or "").upper())
    return _json({"ok": True, "eu": {"email": eu, "nome": nome},
                  "palpite": palpite, "coord": foco, "clientes": clientes,
                  "hoje": _cp_hoje().isoformat(), "coordenadores": lista})


# ── FOTO da fila de lançamento (cockpit.cp_lanc_pendente) ──────────────────
# A tela NÃO lê mais a agenda ao vivo ao abrir: lê a foto no Supabase. A API só
# é chamada pelo cron (/api/cron/cp-lancamento, de 2 em 2 h) e pelo botão
# "↻ Atualizar" (?live=1). Toda leitura ao vivo que termina sem truncar refaz a
# foto do ESCOPO que leu (janela + cliente): o que não voltou ganhou OS e sai.
# A foto guarda a célula inteira SEM a lente do CP — a lente é aplicada na
# leitura, então a mesma foto serve a todos os coordenadores.
CP_SNAP_DIAS = int(os.environ.get("CP_SNAP_DIAS", "30"))


def _cp_lente(rows, coord, coords):
    """Reaplica as DUAS lentes ('owner' e 'coord') sobre linhas da foto,
    exatamente como _cp_pendentes faz na leitura ao vivo."""
    if not coord:
        return [{**r, "por": []} for r in rows]
    c = coords.get(coord) or {}
    cod_cp = {x.upper() for x in (c.get("codigos") or set())}
    projetos_cp = c.get("projetos") or {}
    out = []
    for r in rows:
        por = []
        if ((r.get("owner") or "").upper() in cod_cp
                or _cp_norm(r.get("owner_nome")) == coord):
            por.append("owner")
        if (r.get("projeto") or "") in projetos_cp:
            por.append("coord")
        if por:
            out.append({**r, "por": por})
    return out


def _cp_grava_foto(pend, de, ate, cliente, diag, origem):
    """Grava a leitura ao vivo na foto. Só apaga o que sumiu se a leitura foi
    COMPLETA (não truncada) — leitura pela metade apagaria pendência real."""
    agora = datetime.now(timezone.utc)
    with db() as c, c.cursor() as cur:
        for r in pend:
            ident = r.get("id")
            chave = str(ident) if ident is not None else "|".join(str(r.get(k) or "") for k in (
                "consultor_cod", "data", "hora_inicio", "cliente", "projeto"))
            dados = {k: v for k, v in r.items() if k not in ("dias", "faixa", "por")}
            cur.execute("""insert into cockpit.cp_lanc_pendente
                           (agenda_id, data, cliente, owner, owner_nome, projeto, dados, synced_at)
                           values (%s,%s,%s,%s,%s,%s,%s::jsonb,%s)
                           on conflict (agenda_id) do update set
                             data=excluded.data, cliente=excluded.cliente,
                             owner=excluded.owner, owner_nome=excluded.owner_nome,
                             projeto=excluded.projeto, dados=excluded.dados,
                             synced_at=excluded.synced_at""",
                        (chave, r["data"], r.get("cliente"), r.get("owner"),
                         r.get("owner_nome"), r.get("projeto"),
                         json.dumps(dados, ensure_ascii=False, default=str), agora))
        removidos = 0
        if not diag.get("truncado"):
            sql = """delete from cockpit.cp_lanc_pendente
                     where data between %s and %s and synced_at < %s"""
            par = [de, ate, agora]
            if cliente:
                sql += " and cliente = %s"
                par.append(cliente)
            cur.execute(sql, par)
            removidos = cur.rowcount or 0
        # higiene: nada além da maior janela da tela (180 d) precisa ficar
        cur.execute("delete from cockpit.cp_lanc_pendente where data < current_date - 200")
        cur.execute("""insert into cockpit.cp_lanc_sync
                       (origem, de, ate, cliente, total, removidos, truncado, diag)
                       values (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                    (origem, de, ate, cliente or "", len(pend), removidos,
                     bool(diag.get("truncado")), json.dumps(diag, default=str)))
    return removidos


def _cp_le_ao_vivo(de, ate, cliente, origem):
    """Agenda da célula na API → linhas pendentes (sem lente) → foto."""
    itens, diag = _cp_agenda(de, ate, list(CP_REGIOES), cliente)
    pend = _cp_pendentes(itens, _cp_hoje(), "", {}, None, cliente)
    diag["removidos"] = _cp_grava_foto(pend, de, ate, cliente, diag, origem)
    return diag


@app.get("/api/cp/lancamento")
def api_cp_lancamento():
    """BLOCO 1 — agendas realizadas sem OS gerada.

    Padrão: lê a FOTO em cockpit.cp_lanc_pendente (sem tocar na API).
    ?live=1 (botão ↻ Atualizar): lê a agenda ao vivo na API Totvs SC, grava
    na foto e devolve a partir dela."""
    if (r := require_interno()):
        return r
    coord = _cp_norm(request.args.get("coord") or "")
    cliente = (request.args.get("cliente") or "").strip()
    live = (request.args.get("live") or "") in ("1", "true", "sim")
    # 15 dias é o padrão: a cobrança de lançamento é semanal e uma janela larga
    # devolve atraso antigo, que já é outro assunto (e não some ao ser cobrado).
    try:
        dias = int(request.args.get("dias") or 15)
    except ValueError:
        dias = 15
    dias = max(1, min(dias, 365))
    hoje = _cp_hoje()
    de = (hoje - timedelta(days=dias)).isoformat()
    ate = hoje.isoformat()
    coords = _cp_coordenadores()
    if coord and coord not in coords:
        return _err(404, f"Não encontrei o coordenador '{coord}' em cockpit.projetos.")

    diag_live = None
    if live:
        diag_live = _cp_le_ao_vivo(de, ate, cliente, "botao")

    rows = q("""select dados, synced_at from cockpit.cp_lanc_pendente
                where data between %s and %s
                  and (%s = '' or cliente = %s)""", (de, ate, cliente, cliente))
    allowed = allowed_customers()
    base, foto_em = [], None
    for x in rows or []:
        d = dict(x["dados"] or {})
        cust = (d.get("cliente") or "").strip()
        if allowed is not None and cust and cust not in allowed:
            continue
        dia = _cp_dia(d.get("data"))
        if not dia or dia > hoje:
            continue
        d["dias"] = (hoje - dia).days
        d["faixa"] = _cp_faixa(d["dias"])
        base.append(d)
        if x["synced_at"] and (foto_em is None or x["synced_at"] > foto_em):
            foto_em = x["synced_at"]
    pend = _cp_lente(base, coord, coords)
    pend.sort(key=lambda r: (-r["dias"], r.get("consultor") or "", r.get("cliente_nome") or ""))

    # Última leitura COMPLETA da célula (cliente vazio): é a "idade da foto" que a
    # tela mostra, e diz até quantos dias a foto automática cobre.
    ult = q("""select origem, de, ate, total, truncado, diag, criado_em
               from cockpit.cp_lanc_sync where cliente = ''
               order by criado_em desc limit 1""", one=True)
    foto = None
    if ult:
        foto = {"origem": ult["origem"], "de": ult["de"].isoformat(),
                "ate": ult["ate"].isoformat(), "truncado": ult["truncado"],
                "em": ult["criado_em"], "diag": ult["diag"] or {},
                "cobre": (hoje - ult["de"]).days}
    return _json({"ok": True, "coord": coord, "cliente": cliente,
                  "de": de, "ate": ate, "hoje": hoje.isoformat(), "dias": dias,
                  "fonte": "api" if live else "supabase",
                  "total": len(pend),
                  "horas": round(sum(float(r.get("horas") or 0) for r in pend), 2),
                  "pendentes": pend, "diag": diag_live or (foto or {}).get("diag") or {},
                  "foto": foto, "foto_linhas_em": foto_em,
                  "lido_em_ts": int(time.time())})


@app.route("/api/cron/cp-lancamento", methods=["GET", "POST"])
def api_cron_cp_lancamento():
    """pg_cron (de 2 em 2 h): lê a agenda da célula ao vivo e refaz a foto dos
    últimos CP_SNAP_DIAS dias. Não exige login — exige o Bearer CRON_SECRET."""
    if not _cron_autorizado():
        return _err(401, "CRON_SECRET inválido ou ausente.")
    ini = time.time()
    try:
        dias = int(request.args.get("dias") or CP_SNAP_DIAS)
    except ValueError:
        dias = CP_SNAP_DIAS
    hoje = _cp_hoje()
    de = (hoje - timedelta(days=max(1, min(dias, 180)))).isoformat()
    diag = _cp_le_ao_vivo(de, hoje.isoformat(), "", "cron")
    dur = int((time.time() - ini) * 1000)
    try:
        execute("""insert into cockpit.sync_log
                   (source, status, started_at, finished_at, duration_ms,
                    tickets_processed, tickets_upserted)
                   values ('projetos-cp-lancamento', %s, to_timestamp(%s), now(), %s, %s, %s)""",
                ("partial" if diag.get("truncado") else "success", ini, dur,
                 diag.get("recursos") or 0, diag.get("recursos") or 0))
    except Exception:
        pass
    return _json({"ok": True, "de": de, "ate": hoje.isoformat(),
                  "duracao_ms": dur, **diag})


@app.get("/api/cp/aceite")
def api_cp_aceite():
    """BLOCO 2 — OS pendentes de aceite do cliente (cockpit.os_aceites).

    `dias_sem_aceite` e `faixa` da tabela são do dia da sincronização: a OS não
    para de envelhecer porque o cron não rodou. Recalculamos pelo data_os e
    devolvemos a idade do sincronismo para a tela poder avisar."""
    if (r := require_interno()):
        return r
    coord = _cp_norm(request.args.get("coord") or "")
    cliente = (request.args.get("cliente") or "").strip()
    allowed = allowed_customers()
    coords = _cp_coordenadores()
    projetos_cp = (coords.get(coord) or {}).get("projetos") or {}
    hoje = _cp_hoje()
    rows = q("""select zo2recno, numero_os, customer, cliente_nome, tipo_cliente,
                       consultor_cod, consultor_nome, consultor_email,
                       coord_nome, coord_email, resp_nome, resp_email,
                       resp_cargo, resp_setor, data_os, hora_inicio, hora_fim,
                       hora_total, horas, competencia, projeto, servico, modulo,
                       atividade, historico, contestada, zo2_status, synced_at
                from cockpit.os_aceites
                where coalesce(aceite_status, 0) = 0
                order by data_os, numero_os""")
    out, sync = [], None
    for r in rows or []:
        cli = (r["customer"] or "").strip()
        if allowed is not None and cli and cli not in allowed:
            continue
        if cliente and cli != cliente:
            continue
        # projeto vem como "TFESR00001 Servico de Implantacao": os 10 primeiros
        # caracteres são o codigo_projeto, o resto é a descrição.
        pcod = (r["projeto"] or "")[:10].strip()
        por = []
        if coord and _cp_norm(r["coord_nome"]) == coord:
            por.append("coord_os")
        if coord and pcod and pcod in projetos_cp:
            por.append("coord")
        if coord and not por:
            continue
        d = _cp_dia(r["data_os"])
        idade = (hoje - d).days if d else 0
        if r["synced_at"] and (sync is None or r["synced_at"] > sync):
            sync = r["synced_at"]
        out.append({**{k: r[k] for k in (
            "zo2recno", "numero_os", "customer", "cliente_nome", "tipo_cliente",
            "consultor_cod", "consultor_nome", "consultor_email", "coord_nome",
            "coord_email", "resp_nome", "resp_email", "resp_cargo", "resp_setor",
            "hora_inicio", "hora_fim", "hora_total", "competencia", "servico",
            "modulo", "atividade", "historico", "contestada", "zo2_status")},
            "data_os": d.isoformat() if d else None,
            "horas": float(r["horas"] or 0),
            "projeto": pcod,
            "projeto_nome": (r["projeto"] or "")[10:].strip(),
            "dias": idade, "faixa": _cp_faixa(idade), "por": por})
    out.sort(key=lambda x: (-x["dias"], x["cliente_nome"] or "", x["numero_os"] or ""))
    return _json({"ok": True, "coord": coord, "cliente": cliente,
                  "hoje": hoje.isoformat(),
                  "total": len(out), "horas": round(sum(x["horas"] for x in out), 2),
                  "sincronizado_em": sync, "pendentes": out,
                  "lido_em_ts": int(time.time())})


# ============================================================================
#  ABA INTEGRAÇÕES — filas das integrações de RH na base do cliente
# ============================================================================
# A PERGUNTA é "as integrações estão rodando, quanto atrasaram e o que falhou?".
# Cada integração guarda a sua fila numa tabela do Protheus, com data e status:
#
#   RJP / RU7  → Protheus → Quírons (JOB GPEM923). RJP_DTIN vazio = pendente;
#                RU7 = histórico de envio (só existe com MV_HISTQUI 1 ou 2).
#   RUM        → Protheus → Ahgora (JOB GPEM943 ou tela GPEM929).
#                RUM_STATUS 0 não integrado · 3 inconsistência · 4 aguardando
#                retorno · 6 integrado.
#   RJE        → eventos SST do eSocial que o Quírons manda pelo Middleware
#                (S-2210, S-2220, S-2240). RJE_STATUS 4 = transmitido.
#   SX6        → os parâmetros que ligam cada integração (sem os de senha).
#
# Transporte: o MESMO /tscmonit/query da coleta de Cadastros (só leitura), um
# bloco por chamada. Bloco em chamada separada é de propósito: base sem Ahgora
# não tem RUM, e um UNION único morreria inteiro com ORA-00942 — separado, só
# aquele indicador fica cinza e o resto da tela continua valendo.
#
# Além das filas, o healthcheck da Quírons (/api/rh/v1/integrationcheck/
# healthcheck, expedição RH recente) devolve o laudo P1–P7/Q1–Q3 do GPEM926.
#
# Cada coleta vira UMA linha em cockpit.integ_medicoes: a série histórica é o
# que mostra se a fila está crescendo — o número de um dia só não diz isso.
# SQL: docs/sql/2026-10-13-integracoes.sql · Spec: docs/specs/2026-10-13-aba-integracoes.md

INTEG_PARAMS = ("MV_RHNG", "MV_HISTQUI", "MV_RHMSGNG", "MV_URIQR", "MV_GPEURLP",
                "MV_RHAHGOR", "MV_INTEGPW", "MV_FINAPW")
# Nunca: MV_EMAILQR, MV_SENHAQR, MV_AHGORA1, MV_AHGORA2 — são credenciais.
INTEG_SST = ("S2210", "S2220", "S2240")
INTEG_NIVEIS = ("cinza", "verde", "amarelo", "vermelho")
INTEG_LOTE_PADRAO = 100            # MV_RHMSGNG ausente = 100 (TDN)
INTEG_TEMPO_MIN = 4                # s mínimos para valer a pena abrir mais um bloco

# Grupos que uma base pode monitorar (protheus_ambientes.integ_grupos). Nulo =
# só RH, que é como a aba nasceu: base de RH não paga consulta de Compras e
# base de Compras (Rio Deserto) não vê 8 cartões cinza de Quírons/Ahgora.
INTEG_GRUPOS_BASE = ("rh", "transmite", "crm", "eai", "compras")
INTEG_GRUPOS_PADRAO = ("rh",)

# ── TOTVS Transmite (16/10/2026) ──────────────────────────────────────────
# Caminho do XML de entrada: SEFAZ → Transmite → SCHEDIMPTRA/COMXCOL grava
# CKOCOL + SDS (Importador XML / Monitor) → usuário classifica (SF1) →
# SCHEDUPDTRA grava CKO_STRAN = 4 e devolve "Classificada" → o Transmite
# manifesta a Confirmação da Operação na SEFAZ, com a data/hora da SF1.
# Spec: docs/specs/2026-10-16-integracoes-transmite.md
TRA_PARAMS = ("MV_NGINN", "MV_NGLIDOS", "MV_IMPXML", "MV_DTINITR", "MV_XMLDIAS",
              "MV_COLEDI", "MV_EXCEDI", "MV_APITRAN", "MV_DOCIMP", "MV_COMCOL1",
              "MV_COMCOL2", "MV_COMCOL3", "MV_HORARMT", "MV_HORANFE")
TRA_MASCARA = ("MV_APITRAN",)      # pode guardar chave de API: só "preenchido" ou vazio
TRA_CKO = "CKOCOL"                 # tabela do TOTVS Colaboração: nome fixo, sem sufixo
TRA_JANELA = 120                   # dias de SF1/CKO lidos (o prazo do evento é 90)
TRA_PRAZO = 90                     # prazo do evento contado da emissão (diagnóstico 16/10)
TRA_PRAZO_AMARELO, TRA_PRAZO_VERMELHO = 60, 80
TRA_FILA_AMARELO, TRA_FILA_VERMELHO = 30, 60   # dias na CKOCOL sem classificar
TRA_FOLGA_MIN = 10                 # min de folga entre o relógio do painel e o do AppServer
# Prazo do evento por base (protheus_ambientes.integ_params.tra_prazo_dias): a
# Rio Deserto trabalha com 60 (reunião com a usuária-chave, 10/11/2026).
TRA_PRAZOS_OK = (60, 90, 180)
# Atraso de captura (emissão → Monitor/SDS): % das notas que chegam tarde.
TRA_CAPT_CTE_DIAS = 1                          # CT-e: tarde = mais de 1 dia
TRA_CAPT_CTE_AM, TRA_CAPT_CTE_VM = 10, 20      # % de CT-e tarde
TRA_CAPT_NFE_DIAS = 3                          # NF-e: tarde = 4 dias ou mais
TRA_CAPT_NFE_AM, TRA_CAPT_NFE_VM = 2, 5        # % de NF-e tarde
TRA_PARADA_AM, TRA_PARADA_VM = 12, 24          # horas sem importar NF-e/CT-e
TRA_EDI_CAPTURA = {"109": "NF-e", "214": "CT-e"}
TRA_CONSUMO = ("NF3E", "NFCOM", "NFAG")        # contas de consumo: energia, comunicação, água
TRA_STRAN = {"4": "Classificada"}  # único código documentado; os outros vão crus
TRA_DS_STATUS = {"B": "revisão cadastral"}
# F1_TIPO de complemento (preço/frete, ICMS, IPI): o Transmite não trata nota de
# complemento — ela nunca recebe "Classificada". Sai do cartão de sem retorno e
# vai para o seu próprio (reunião com a consultoria, 09/11/2026).
TRA_TIPOS_FORA = {"C": "complemento de preço/frete", "I": "complemento de ICMS",
                  "P": "complemento de IPI"}
# Motivo de o Importador não processar o XML (CKO_CODERR). Texto lido da base
# da Rio Deserto em 30/10/2026 (CKO_MSGERR); quando a coleta consegue ler o
# memo, vale o texto da base. `quem` diz QUEM resolve — é a pergunta do cartão:
#   cadastro  → falta cadastro no Protheus (fornecedor, amarração, nota de origem)
#   nao_atendido → o Importador/Transmite não atende esse tipo (ajuste, devolução ou
#                  complemento de imposto): lançar à mão — fica fora da conta de erros
#                  que pedem ação e ganha cartão próprio (reunião de 09/11/2026)
#   duplicado → o documento já existe (Monitor ou SF1): conferir e descartar o XML
#   nada      → cancelada pelo emitente ou XML sem destino no grupo: sem ação
TRA_CODERR = {
    "COM003": ("Devolução/complemento de ICMS-IPI não é tratado pelo Importador", "nao_atendido"),
    "COM004": ("NF-e de ajuste não é tratada pelo Importador", "nao_atendido"),
    "COM005": ("Chave de NF-e já registrada em outra nota de entrada", "duplicado"),
    "COM007": ("Fornecedor inexistente na base", "cadastro"),
    "COM020": ("CT-e cita documento de entrada inexistente", "cadastro"),
    # COM025: na Rio Deserto (09/11/2026) eram NFS-e já digitadas à mão antes de o XML
    # chegar, e NFS-e com número repetido (250000000, 260000000) — conferir na SF1.
    "COM025": ("Documento já processado — conferir se já está lançado no Documento de Entrada", "duplicado"),
    "COM030": ("Fornecedor bloqueado na base", "cadastro"),
    "COM036": ("CT-e cancelado", "nada"),
    "COM040": ("NF-e cancelada", "nada"),
    "COM044": ("Documento de entrada já existe no Monitor", "duplicado"),
    "COM047": ("Complemento de imposto não é tratado pelo Colaboração/Importador — gerar o documento manualmente",
               "nao_atendido"),
    "COM052": ("XML não pertence a nenhuma empresa/filial", "nada"),
}
TRA_QUEM = {"cadastro": "Cadastro", "nao_atendido": "Não atendido pelo Importador",
            "duplicado": "Duplicidade", "nada": "Sem ação", "outros": "Não mapeado"}
TRA_QUEM_ACAO = ("cadastro", "duplicado", "outros")   # pedem alguém
TRA_ERRO_VERMELHO = 7              # dias: erro que pede ação parado há 7+ dias


def _integ_vazio(col):
    """Campo caractere VAZIO nos dois bancos. No Oracle o DBAccess grava o
    campo com espaços e RTRIM('    ') vira NULL; no SQL Server vira ''. Um
    `= ' '` comparado com VARCHAR2 de 8 posições nunca casa."""
    return f"(RTRIM({col}) IS NULL OR RTRIM({col}) = '')"


def _integ_preenchido(col):
    """Campo caractere PREENCHIDO nos três bancos. `<> ''` não serve: no
    Oracle '' é NULL e a comparação nunca é verdadeira. `> ' '` vale para
    qualquer texto visível e é falso para vazio/NULL em Oracle, SQL Server e
    Postgres."""
    return f"RTRIM({col}) > ' '"


def _integ_grupos(v):
    """protheus_ambientes.integ_grupos → tupla válida na ordem de
    INTEG_GRUPOS_BASE. Nulo, vazio ou só valores desconhecidos = RH."""
    if isinstance(v, str):
        v = [x for x in re.split(r"[\s,;{}]+", v) if x]
    g = {str(x).strip().lower() for x in (v or [])}
    return tuple(x for x in INTEG_GRUPOS_BASE if x in g) or INTEG_GRUPOS_PADRAO


def _integ_desde(v):
    """Data de corte do ⚙ Ambiente (protheus_ambientes.integ_desde) → date|None."""
    if not v:
        return None
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _integ_memo_exprs(col, banco, n=400):
    """Expressões que leem os primeiros `n` bytes de um campo MEMO, na ordem de
    tentativa. No Oracle o DBAccess grava memo como BLOB (UTL_RAW + DBMS_LOB);
    se a base tiver CLOB, a segunda forma serve. SQL Server guarda IMAGE/VARBINARY.
    A última opção é sempre SEM a mensagem: a lista nunca morre por causa dela.

    A REST aceita DBMS_LOB/UTL_RAW porque a trava do TSCMONITREST compara a
    PALAVRA inteira ("DBMS_" seguido de separador) — DBMS_LOB.SUBSTR passa."""
    b = (banco or "oracle").lower()
    if b == "mssql":
        return [f"CONVERT(VARCHAR({n}), CONVERT(VARBINARY({n}), {col}))", None]
    if b == "postgres":
        return [None]
    return [f"UTL_RAW.CAST_TO_VARCHAR2(DBMS_LOB.SUBSTR({col}, {n}, 1))",
            f"DBMS_LOB.SUBSTR({col}, {n}, 1)", None]


def _integ_scripts(sufixo, hoje, desde=None, banco=None, grupos=None, agora=None, params=None,
                   customer=None):
    """Blocos dos grupos ligados na base. `grupos` nulo = só RH (como antes).
    Ordem dentro de cada grupo = resumos antes dos detalhes; a coleta ainda
    reordena tudo (resumos de todos os grupos primeiro)."""
    grupos = _integ_grupos(grupos)
    lista = []
    if "rh" in grupos:
        lista += _integ_scripts_rh(sufixo, hoje, desde, banco)
    if "transmite" in grupos:
        lista += _tra_scripts(sufixo, hoje, desde, agora, banco, params)
    if "crm" in grupos:
        lista += _crm_scripts(sufixo, hoje, desde, banco)
    if "eai" in grupos:
        lista += _eai_scripts(sufixo, hoje, desde, banco)
    if "compras" in grupos:
        lista += _com_scripts(sufixo, hoje, desde, banco, customer, params)
    for b in lista:
        if "sqls" in b:
            b["sql"] = b["sqls"][0]
        else:
            b["sqls"] = [b["sql"]]
    return lista


def _integ_scripts_rh(sufixo, hoje, desde=None, banco=None):
    """Os blocos da coleta, já com o sufixo da base e as datas como literal.

    `desde` (corte por base, 13/10/2026): só entra movimento a partir dessa
    data — RJP_DTGER, RUM_DATMOV, RJE_DTG. Base em produção há meses carrega
    pendência de implantação que já virou outro assunto; sem o corte ela
    pinta o painel de vermelho para sempre e esconde o que quebrou ontem.
    Datas calculadas aqui, no fuso de Florianópolis, e não com SYSDATE/GETDATE:
    o SQL fica igual em Oracle, SQL Server e Postgres. Sem ';' no fim (o Oracle
    recusa via TCGenQry). Ordem = prioridade: os resumos vêm antes dos
    detalhes, então se o tempo acabar o que falta é a lista, não o número."""
    s = (sufixo or "010").strip()
    h = hoje.strftime("%Y%m%d")
    d7 = (hoje - timedelta(days=7)).strftime("%Y%m%d")
    ds = desde.strftime("%Y%m%d") if desde else None
    if ds and ds > d7:
        d7 = ds                      # a janela de 7 dias também respeita o corte
    c_rjp = f" AND RJP_DTGER >= '{ds}'" if ds else ""
    c_rum = f" AND RUM_DATMOV >= '{ds}'" if ds else ""
    c_rumA = f" AND RUM.RUM_DATMOV >= '{ds}'" if ds else ""
    c_rje = f" AND RJE_DTG >= '{ds}'" if ds else ""
    params = ", ".join(f"'{p}'" for p in INTEG_PARAMS)
    sst = ", ".join(f"'{e}'" for e in INTEG_SST)
    pend_rum = (f"(RUM.RUM_STATUS = '3' OR (RUM.RUM_STATUS = '4' AND RUM.RUM_DATINT < '{h}') "
                f"OR (RUM.RUM_STATUS = '0' AND RUM.RUM_DATMOV < '{h}'))")
    lista = [
        {"id": "config", "rotulo": "Parâmetros das integrações (SX6)", "tabela": f"SX6{s}",
         "limite": 200,
         "sql": (f"SELECT RTRIM(X6_VAR) AS PARAMETRO, RTRIM(X6_FIL) AS FILIAL, "
                 f"RTRIM(X6_CONTEUD) AS CONTEUDO FROM SX6{s} "
                 f"WHERE D_E_L_E_T_ = ' ' AND RTRIM(X6_VAR) IN ({params}) "
                 f"ORDER BY X6_VAR, X6_FIL")},
        {"id": "rjp_fila", "rotulo": "Quírons — fila pendente por tabela (RJP)",
         "tabela": f"RJP{s}", "limite": 500,
         "sql": (f"SELECT RJP_FILIAL AS FILIAL, RTRIM(RJP_TAB) AS TABELA, "
                 f"RTRIM(RJP_OPER) AS OPER, COUNT(*) AS QTD, MIN(RJP_DTGER) AS MAIS_ANTIGO "
                 f"FROM RJP{s} WHERE D_E_L_E_T_ = ' ' AND {_integ_vazio('RJP_DTIN')}{c_rjp} "
                 f"GROUP BY RJP_FILIAL, RJP_TAB, RJP_OPER ORDER BY QTD DESC")},
        {"id": "rjp_vazao", "rotulo": "Quírons — envios por dia, últimos 7 dias (RJP)",
         "tabela": f"RJP{s}", "limite": 50,
         "sql": (f"SELECT RJP_DTIN AS DIA, COUNT(*) AS QTD, MIN(RJP_HORAIN) AS PRIMEIRA, "
                 f"MAX(RJP_HORAIN) AS ULTIMA FROM RJP{s} "
                 f"WHERE D_E_L_E_T_ = ' ' AND RJP_DTIN >= '{d7}' "
                 f"GROUP BY RJP_DTIN ORDER BY RJP_DTIN")},
        {"id": "ru7_erros", "rotulo": "Quírons — erros de envio, últimos 7 dias (RU7)",
         "tabela": f"RU7{s}", "limite": 200,
         "sql": (f"SELECT RU7_DTIN AS DIA, RTRIM(RU7_CODRET) AS COD_HTTP, COUNT(*) AS QTD "
                 f"FROM RU7{s} WHERE D_E_L_E_T_ = ' ' AND RU7_SUCESS = 'N' "
                 f"AND RU7_DTIN >= '{d7}' GROUP BY RU7_DTIN, RU7_CODRET "
                 f"ORDER BY RU7_DTIN DESC, QTD DESC")},
        {"id": "rum_resumo", "rotulo": "Ahgora — situação da fila (RUM)",
         "tabela": f"RUM{s}", "limite": 200,
         "sql": (f"SELECT RTRIM(RUM_TIPO) AS TIPO, RTRIM(RUM_OPER) AS OPER, "
                 f"RTRIM(RUM_STATUS) AS STATUS, COUNT(*) AS QTD, "
                 f"MIN(RUM_DATMOV) AS MOV_MAIS_ANTIGO, MAX(RUM_DATINT) AS ULT_INTEGRACAO, "
                 f"SUM(CASE WHEN (RUM_STATUS = '4' AND RUM_DATINT < '{h}') "
                 f"OR (RUM_STATUS = '0' AND RUM_DATMOV < '{h}') THEN 1 ELSE 0 END) AS ATRASADOS "
                 f"FROM RUM{s} WHERE D_E_L_E_T_ = ' '{c_rum} "
                 f"GROUP BY RUM_TIPO, RUM_OPER, RUM_STATUS ORDER BY STATUS, TIPO, OPER")},
        {"id": "rje_sst", "rotulo": "eSocial SST — eventos por status (RJE)",
         "tabela": f"RJE{s}", "limite": 100,
         "sql": (f"SELECT RTRIM(RJE_EVENTO) AS EVENTO, RTRIM(RJE_STATUS) AS STATUS, "
                 f"COUNT(*) AS QTD, MIN(RJE_DTG) AS MAIS_ANTIGO, MAX(RJE_DTG) AS MAIS_RECENTE "
                 f"FROM RJE{s} WHERE D_E_L_E_T_ = ' ' AND RTRIM(RJE_EVENTO) IN ({sst}){c_rje} "
                 f"GROUP BY RJE_EVENTO, RJE_STATUS ORDER BY EVENTO, STATUS")},
        # ── detalhes: lista para agir. Truncar aqui é aceitável (a tela avisa).
        # Motivos das inconsistências: a mensagem que a Ahgora devolveu fica no
        # memo RUM_STAMSN (erros separados por '|'). Vem crua, registro a
        # registro; a classificação (licença/integração/cadastro/campo) é feita
        # aqui no Python e só o RESUMO é gravado — 2.000 mensagens por coleta
        # engordariam o histórico à toa.
        {"id": "rum_motivos", "rotulo": "Ahgora — motivos das inconsistências",
         "tabela": f"RUM{s}", "limite": 2000, "detalhe": True,
         "sqls": [(f"SELECT RTRIM(RUM_TIPO) AS TIPO, RTRIM(RUM_OPER) AS OPER, "
                   f"{e} AS MENSAGEM FROM RUM{s} "
                   f"WHERE D_E_L_E_T_ = ' ' AND RUM_STATUS = '3'{c_rum}")
                  for e in _integ_memo_exprs("RUM_STAMSN", banco) if e]},
        {"id": "rum_pendencias", "rotulo": "Ahgora — registros parados ou com inconsistência",
         "tabela": f"RUM{s}", "limite": 300, "detalhe": True,
         "sqls": [(f"SELECT RUM.RUM_FIL AS FILIAL, RUM.RUM_MAT AS MATRICULA, "
                   f"RTRIM(SRA.RA_NOME) AS NOME, RTRIM(RUM.RUM_CODINT) AS COD_INTERNO, "
                   f"RTRIM(RUM.RUM_TIPO) AS TIPO, RTRIM(RUM.RUM_OPER) AS OPER, "
                   f"RTRIM(RUM.RUM_STATUS) AS STATUS, RUM.RUM_DATMOV AS DT_MOV, "
                   f"RUM.RUM_DATINT AS DT_INTEG, RUM.RUM_HORINT AS HR_INTEG"
                   + (f", {e} AS MENSAGEM " if e else " ")
                   + f"FROM RUM{s} RUM LEFT JOIN SRA{s} SRA ON SRA.RA_FILIAL = RUM.RUM_FIL "
                   f"AND SRA.RA_MAT = RUM.RUM_MAT AND SRA.D_E_L_E_T_ = ' ' "
                   f"WHERE RUM.D_E_L_E_T_ = ' ' AND {pend_rum}{c_rumA} "
                   f"ORDER BY RUM.RUM_DATMOV, RUM.RUM_FIL, RUM.RUM_MAT")
                  for e in _integ_memo_exprs("RUM.RUM_STAMSN", banco)]},
        {"id": "rjp_antigos", "rotulo": "Quírons — pendências mais antigas (RJP)",
         "tabela": f"RJP{s}", "limite": 100, "detalhe": True,
         "sql": (f"SELECT RJP_FILIAL AS FILIAL, RTRIM(RJP_TAB) AS TABELA, "
                 f"RTRIM(RJP_OPER) AS OPER, RTRIM(REPLACE(RJP_KEY, ';', ',')) AS CHAVE, "
                 f"RJP_DTGER AS GERADO FROM RJP{s} "
                 f"WHERE D_E_L_E_T_ = ' ' AND {_integ_vazio('RJP_DTIN')}{c_rjp} "
                 f"ORDER BY RJP_DTGER, RJP_TAB")},
        {"id": "rje_pendentes", "rotulo": "eSocial SST — eventos não transmitidos (RJE)",
         "tabela": f"RJE{s}", "limite": 100, "detalhe": True,
         "sql": (f"SELECT RJE_FIL AS FILIAL, RTRIM(RJE_EVENTO) AS EVENTO, "
                 f"RTRIM(RJE_STATUS) AS STATUS, RTRIM(REPLACE(RJE_KEY, ';', ',')) AS CHAVE, "
                 f"RJE_DTG AS GERADO FROM RJE{s} "
                 f"WHERE D_E_L_E_T_ = ' ' AND RTRIM(RJE_EVENTO) IN ({sst}) "
                 f"AND RTRIM(RJE_STATUS) <> '4'{c_rje} ORDER BY RJE_DTG, RJE_EVENTO")},
    ]
    # Bloco com variantes ("sqls") tenta uma por vez na coleta; "sql" é a
    # primeira, que é a que a rota de scripts mostra e a que costuma valer.
    # Banco sem forma de ler o memo (Postgres): o bloco de motivos não existe.
    lista = [b for b in lista if b.get("sqls", [None]) != []]
    for b in lista:
        if "sqls" in b:
            b["sql"] = b["sqls"][0]
        else:
            b["sqls"] = [b["sql"]]
    return lista


def _integ_csv(texto):
    """CSV do TSCMONITREST → lista de dicts (cabeçalho em maiúsculas). O
    separador é sempre ';' — não usar o Sniffer, que com uma URL no conteúdo
    (MV_URIQR) chegou a escolher ':' como delimitador."""
    linhas = [r for r in csv.reader(io.StringIO(texto or ""), delimiter=";") if r]
    if not linhas:
        return []
    cab = [c.strip().upper() for c in linhas[0]]
    return [{cab[i]: (v or "").strip() for i, v in enumerate(ln) if i < len(cab)}
            for ln in linhas[1:]]


# ── Motivo da inconsistência ───────────────────────────────────────────────
# A Ahgora devolve texto livre ("E-mail já cadastrado.", "CPF Inválido",
# "Centro de custo inválido | CNPJ inválido", "matrícula: 998877 - O
# afastamento possui intersecção com outro(s) já cadastrado(s)."), e o lado
# Protheus grava ali também falha de chamada (401, 500, licença). A pergunta do
# consultor é QUEM resolve, e isso define as categorias:
#   licenca    → infraestrutura TOTVS/TCloud (License Server sem licença livre)
#   integracao → comunicação/autenticação/servidor (credencial, timeout, 5xx)
#   cadastro   → o dado conflita ou depende de algo que não existe do outro lado
#                (duplicidade, intersecção, centro de custo/escala/sindicato/
#                 CNPJ/motivo não cadastrado na Ahgora)
#   campo      → o valor de um campo do Protheus está vazio ou inválido (CPF,
#                PIS, e-mail, data, formato)
#   outros     → não reconhecido — a mensagem crua aparece para virar regra.
# Ordem importa: "E-mail já cadastrado" é CADASTRO (duplicidade), não campo.
INTEG_CATS = (("licenca", "Licença"), ("integracao", "Integração"),
              ("cadastro", "Cadastro"), ("campo", "Campo"), ("outros", "Outros"))
_INTEG_RE_CAT = (
    ("licenca", None, re.compile(r"licen[cs]|license")),
    ("integracao", None, re.compile(
        r"unauthori|nao autoriz|forbidden|\b40[13]\b|\b50[0-4]\b|timeout|timed out|time out|"
        r"internal server|token|conex|connection|expired|subunique|request format|"
        r"comunica|indisponi|sem resposta|ssl|http")),
    ("cadastro", "duplicidade/conflito", re.compile(
        r"cadastrad|duplicad|ja existe|already|intersec|sobrepo|conflit")),
    ("cadastro", "tabela de apoio", re.compile(
        r"centro de custo|centrocusto|escala|turno|sindicato|cargo|funca|departamento|"
        r"motivo|localiza|cnpj|filial|empresa|chefia|gestor|nao encontrad|inexistente|"
        r"nao localizad|not found")),
    ("campo", None, re.compile(
        r"invalid|obrigat|formato|format|tamanho|nao informad|vazi|em branco|required|"
        r"\bdata\b|date|cpf|pis|e-?mail|nome|sexo|telefone|\brg\b|matricula")),
)


def _integ_norm(txt):
    t = unicodedata.normalize("NFKD", txt or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", t).strip()


def _integ_classifica(txt):
    """(categoria, subcategoria) de UM trecho de mensagem."""
    n = _integ_norm(txt)
    if not n:
        return "outros", None
    for cat, sub, rx in _INTEG_RE_CAT:
        if rx.search(n):
            return cat, sub
    return "outros", None


def _integ_mascara(txt):
    """Tira matrícula/CPF/código do texto: duas mensagens que só diferem no
    número são o MESMO motivo."""
    t = re.sub(r"\d{3,}", "…", (txt or "").strip())
    return re.sub(r"\s+", " ", t).strip(" .;-")


def _integ_motivos(linhas):
    """Resumo dos motivos a partir das linhas (TIPO, OPER, MENSAGEM) do bloco
    rum_motivos. Um registro com 'A | B' conta nos dois motivos, mas na
    categoria só UMA vez (a mais grave na ordem de INTEG_CATS)."""
    ordem = [c for c, _ in INTEG_CATS]
    cats = {c: 0 for c in ordem}
    motivos, sem_msg = {}, 0
    for ln in linhas:
        msg = (ln.get("MENSAGEM") or "").strip()
        if not msg:
            sem_msg += 1
            continue
        pedacos = [p for p in (x.strip() for x in msg.split("|")) if p] or [msg]
        cats_reg = set()
        for p in pedacos:
            cat, sub = _integ_classifica(p)
            cats_reg.add(cat)
            chave = _integ_norm(_integ_mascara(p))
            m = motivos.setdefault(chave, {"texto": _integ_mascara(p), "categoria": cat,
                                           "sub": sub, "qtd": 0, "tipos": {}})
            m["qtd"] += 1
            t = ln.get("TIPO") or "?"
            m["tipos"][t] = m["tipos"].get(t, 0) + 1
        cats[min(cats_reg, key=ordem.index)] += 1
    lista = sorted(motivos.values(), key=lambda m: (-m["qtd"], m["texto"]))
    return {"registros": len(linhas), "sem_mensagem": sem_msg, "categorias": cats,
            "motivos": lista[:60], "motivos_total": len(lista)}


def _integ_motivo(msg, tabela):
    """Tabela inexistente é situação NORMAL (cliente sem Ahgora não tem RUM):
    vira cinza com frase clara, não erro vermelho."""
    m = msg or ""
    if re.search(r"ORA-00942|does not exist|Invalid object name|n[aã]o existe", m, re.I):
        return True, (f"A tabela {tabela} não existe nesta base — a integração não está "
                      f"instalada ou o dicionário está desatualizado.")
    if re.search(r"ORA-00904|Invalid column name|column .* does not exist", m, re.I):
        return False, (f"Campo inexistente em {tabela} — dicionário anterior à expedição "
                       f"contínua do RH que criou o campo. Detalhe: {m[:200]}")
    return False, m[:400]


def _integ_data(v):
    s = (v or "").strip()
    if len(s) == 8 and s.isdigit():
        try:
            return date(int(s[:4]), int(s[4:6]), int(s[6:]))
        except ValueError:
            return None
    return None


def _integ_ddmm(d):
    return d.strftime("%d/%m/%Y") if d else "—"


def _integ_int(v, padrao=0):
    try:
        return int(float(str(v).replace(",", ".")))
    except (TypeError, ValueError):
        return padrao


def _integ_logico(v):
    s = (v or "").strip().upper().replace(".", "")
    return s in ("T", "TRUE", "S", "1") if s else None


def _integ_pior(niveis):
    """Pior nível, ignorando cinza (sem dado não é problema). Tudo cinza = cinza."""
    ordem = {"verde": 1, "amarelo": 2, "vermelho": 3}
    val = [n for n in niveis if n in ordem]
    return max(val, key=ordem.get) if val else "cinza"


def _integ_norm_status(v):
    if isinstance(v, bool):
        return "ok" if v else "erro"
    s = str(v or "").strip().lower()
    if s in ("ok", "success", "sucesso", "passed", "pass", "aprovado", "verde", "true", "done"):
        return "ok"
    if s in ("warning", "warn", "aviso", "alerta", "amarelo"):
        return "aviso"
    if s in ("error", "erro", "fail", "failed", "falha", "reprovado", "vermelho",
             "false", "fatal"):
        return "erro"
    return s or "?"


_INTEG_ID = ("id", "codigo", "item", "check", "chave", "requisito", "nome", "name")
_INTEG_ST = ("status", "resultado", "situacao", "ok", "sucesso", "result")
_INTEG_MSG = ("mensagem", "message", "detalhe", "detail", "descricao", "description", "msg")


def _integ_health_itens(obj, saida=None):
    """Itens do laudo do healthcheck. A TDN descreve o laudo (P1–P7, Q1–Q3),
    mas não o formato exato do JSON — então procura, em qualquer nível, objetos
    que tenham um identificador E um status, em vez de amarrar num caminho."""
    saida = [] if saida is None else saida
    if isinstance(obj, dict):
        k_id = next((k for k in obj if k.lower() in _INTEG_ID), None)
        k_st = next((k for k in obj if k.lower() in _INTEG_ST), None)
        if k_id and k_st and not isinstance(obj[k_st], (dict, list)):
            k_msg = next((k for k in obj if k.lower() in _INTEG_MSG), None)
            saida.append({"id": str(obj[k_id])[:40],
                          "status": _integ_norm_status(obj[k_st]),
                          "mensagem": str(obj.get(k_msg) or "")[:300] if k_msg else ""})
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _integ_health_itens(v, saida)
    elif isinstance(obj, list):
        for v in obj:
            _integ_health_itens(v, saida)
    return saida


def _integ_params(blocos, bloco="config"):
    """{PARAMETRO: conteúdo}. Com o mesmo parâmetro em várias filiais vale o
    de filial em branco (o global) — é o que o JOB lê quando roda por grupo."""
    b = blocos.get(bloco) or {}
    out = {}
    for ln in b.get("linhas") or []:
        p = ln.get("PARAMETRO", "")
        if p and (p not in out or not ln.get("FILIAL")):
            out[p] = ln.get("CONTEUDO", "")
    return out


def _integ_ind(chave, grupo, rotulo, valor, nivel, texto):
    return {"chave": chave, "grupo": grupo, "rotulo": rotulo, "valor": valor,
            "nivel": nivel, "texto": texto}


def _integ_bloco_falhou(b, chave, grupo, rotulo):
    """Indicador cinza para bloco que não veio. Tabela ausente é informação;
    erro de leitura também não é vermelho — vermelho é a FILA com problema."""
    if not b:
        return _integ_ind(chave, grupo, rotulo, None, "cinza", "Não lido nesta coleta.")
    return _integ_ind(chave, grupo, rotulo, None, "cinza", b.get("erro") or "Não lido.")


def _integ_indicadores(blocos, health, hoje, grupos=None, agora=None, params=None, customer=None):
    """Indicadores dos grupos ligados na base. `grupos` nulo = só RH."""
    grupos = _integ_grupos(grupos)
    out = []
    if "rh" in grupos:
        out += _integ_indicadores_rh(blocos, health, hoje)
    if "transmite" in grupos:
        out += _tra_indicadores(blocos, hoje, agora, params)
    if "crm" in grupos:
        out += _crm_indicadores(blocos, hoje, agora)
    if "eai" in grupos:
        out += _eai_indicadores(blocos, hoje, agora)
    if "compras" in grupos:
        out += _com_indicadores(blocos, hoje, customer, params)
    return out


def _integ_indicadores_rh(blocos, health, hoje):
    """Indicadores da seção 4 da proposta de monitoramento (12/10/2026). Função
    PURA: recebe os blocos já lidos e a data de hoje — testada em
    docs/testes/integracoes-back.py."""
    par = _integ_params(blocos)
    lote = _integ_int(par.get("MV_RHMSGNG"), 0) or INTEG_LOTE_PADRAO
    out = []

    # ── Quírons: fila pendente ─────────────────────────────────────────────
    b = blocos.get("rjp_fila")
    pend_q = 0
    if not b or not b.get("ok"):
        out.append(_integ_bloco_falhou(b, "quirons_fila", "quirons", "Fila Quírons"))
    else:
        pend_q = sum(_integ_int(ln.get("QTD")) for ln in b["linhas"])
        datas = [d for d in (_integ_data(ln.get("MAIS_ANTIGO")) for ln in b["linhas"]) if d]
        antiga = min(datas) if datas else None
        idade = (hoje - antiga).days if antiga else 0
        if pend_q == 0:
            nivel, txt = "verde", "Fila zerada."
        else:
            nivel = ("verde" if pend_q <= lote else
                     "amarelo" if pend_q <= 3 * lote else "vermelho")
            if idade >= 2:
                nivel = "vermelho"
            elif idade == 1 and nivel == "verde":
                nivel = "amarelo"
            txt = (f"Mais antiga de {_integ_ddmm(antiga)} ({idade} dia(s)). "
                   f"Lote do JOB (MV_RHMSGNG) = {lote}.")
        if _integ_logico(par.get("MV_RHNG")) is False:
            txt += " MV_RHNG = .F.: nada novo é enfileirado."
        out.append(_integ_ind("quirons_fila", "quirons", "Fila Quírons", pend_q, nivel, txt))

    # ── Quírons: último envio (o JOB está rodando?) ────────────────────────
    b = blocos.get("rjp_vazao")
    if not b or not b.get("ok"):
        out.append(_integ_bloco_falhou(b, "quirons_envios", "quirons", "Envios Quírons (7 dias)"))
    else:
        dias = sorted((d, ln) for d, ln in ((_integ_data(x.get("DIA")), x) for x in b["linhas"]) if d)
        total = sum(_integ_int(ln.get("QTD")) for _d, ln in dias)
        if not dias:
            nivel = "vermelho" if pend_q else "cinza"
            txt = ("Nenhum envio em 7 dias com fila pendente — confira o JOB GPEM923 no Schedule."
                   if pend_q else "Sem movimento para enviar nos últimos 7 dias.")
        else:
            ult_d, ult = dias[-1]
            atraso = (hoje - ult_d).days
            nivel = "vermelho" if (pend_q and atraso >= 1) else "verde"
            txt = f"Último envio em {_integ_ddmm(ult_d)} às {ult.get('ULTIMA') or '—'}."
            if nivel == "vermelho":
                txt += " Há fila pendente e nada saiu hoje — JOB GPEM923 parado?"
        out.append(_integ_ind("quirons_envios", "quirons", "Envios Quírons (7 dias)",
                              total, nivel, txt))

    # ── Quírons: erros (RU7) ───────────────────────────────────────────────
    b = blocos.get("ru7_erros")
    hist = (par.get("MV_HISTQUI") or "").strip()
    if not b or not b.get("ok"):
        out.append(_integ_bloco_falhou(b, "quirons_erros", "quirons", "Erros Quírons (7 dias)"))
    elif hist == "0":
        out.append(_integ_ind("quirons_erros", "quirons", "Erros Quírons (7 dias)", None, "cinza",
                              "MV_HISTQUI = 0: a base não grava os erros. Use 1 para ver só os erros."))
    else:
        total = sum(_integ_int(ln.get("QTD")) for ln in b["linhas"])
        por_dia = {}
        for ln in b["linhas"]:
            por_dia[ln.get("DIA")] = por_dia.get(ln.get("DIA"), 0) + _integ_int(ln.get("QTD"))
        tem401 = any(ln.get("COD_HTTP") == "401" for ln in b["linhas"])
        pico = max(por_dia.values()) if por_dia else 0
        if total == 0:
            nivel, txt = "verde", "Nenhum erro registrado."
        else:
            nivel = "vermelho" if (tem401 or pico > 10) else "amarelo"
            codigos = sorted({ln.get("COD_HTTP") or "?" for ln in b["linhas"]})
            txt = f"Códigos HTTP: {', '.join(codigos)}. Pico de {pico} no dia."
            if tem401:
                txt += " 401 = credencial do Quírons recusada: o JOB aborta o lote inteiro."
        out.append(_integ_ind("quirons_erros", "quirons", "Erros Quírons (7 dias)", total, nivel, txt))

    # ── Ahgora (RUM) ───────────────────────────────────────────────────────
    b = blocos.get("rum_resumo")
    if not b or not b.get("ok"):
        for ch, rot in (("ahgora_inconsistencias", "Ahgora — inconsistências"),
                        ("ahgora_aguardando", "Ahgora — retorno perdido"),
                        ("ahgora_nao_enviados", "Ahgora — não enviados")):
            out.append(_integ_bloco_falhou(b, ch, "ahgora", rot))
    else:
        ls = b["linhas"]
        soma = lambda st, campo="QTD": sum(_integ_int(x.get(campo)) for x in ls if x.get("STATUS") == st)
        inc = soma("3")
        res = (blocos.get("rum_motivos") or {}).get("resumo") or {}
        partes = [f"{rot} {res['categorias'][c]}" for c, rot in INTEG_CATS
                  if (res.get("categorias") or {}).get(c)]
        txt_inc = ("Nenhuma." if inc == 0 else
                   ("Por motivo: " + " · ".join(partes) + "." if partes else
                    "A Ahgora recusou (e-mail/CPF/PIS duplicado, centro de custo, CNPJ…). "
                    "Corrija o cadastro e reenvie."))
        out.append(_integ_ind(
            "ahgora_inconsistencias", "ahgora", "Ahgora — inconsistências", inc,
            "verde" if inc == 0 else "amarelo" if inc <= 5 else "vermelho", txt_inc))
        ar = soma("4", "ATRASADOS")
        out.append(_integ_ind(
            "ahgora_aguardando", "ahgora", "Ahgora — retorno perdido", ar,
            "verde" if ar == 0 else "vermelho",
            "Nenhum." if ar == 0 else
            "Enviados antes de hoje e ainda em 'aguardando retorno': a consulta expirou. "
            "Use Reintegração na tela GPEM929 (status volta para 0)."))
        nao = soma("0")
        atrasados = soma("0", "ATRASADOS")
        datas = [d for d in (_integ_data(x.get("MOV_MAIS_ANTIGO")) for x in ls if x.get("STATUS") == "0") if d]
        antiga = min(datas) if datas else None
        idade = (hoje - antiga).days if antiga else 0
        ult = max((d for d in (_integ_data(x.get("ULT_INTEGRACAO")) for x in ls) if d), default=None)
        if atrasados == 0:
            nivel = "verde"
        else:
            nivel = "vermelho" if idade >= 2 else "amarelo"
        txt = (f"{atrasados} com movimento anterior a hoje" + (f", mais antigo de {_integ_ddmm(antiga)}" if antiga else "")
               + f". Última integração: {_integ_ddmm(ult)}.")
        if _integ_logico(par.get("MV_RHAHGOR")) is False:
            txt += " MV_RHAHGOR = .F.: alterações não geram fila."
        out.append(_integ_ind("ahgora_nao_enviados", "ahgora", "Ahgora — não enviados", nao, nivel, txt))

    # ── eSocial SST (RJE) ──────────────────────────────────────────────────
    b = blocos.get("rje_sst")
    if not b or not b.get("ok"):
        out.append(_integ_bloco_falhou(b, "sst_pendentes", "esocial", "eSocial SST não transmitidos"))
    else:
        pend = [x for x in b["linhas"] if x.get("STATUS") != "4"]
        n = sum(_integ_int(x.get("QTD")) for x in pend)
        datas = [d for d in (_integ_data(x.get("MAIS_ANTIGO")) for x in pend) if d]
        antiga = min(datas) if datas else None
        idade = (hoje - antiga).days if antiga else 0
        tot = sum(_integ_int(x.get("QTD")) for x in b["linhas"])
        nivel = "verde" if n == 0 else ("vermelho" if idade >= 2 else "amarelo")
        por_ev = {}
        for x in pend:
            por_ev[x.get("EVENTO")] = por_ev.get(x.get("EVENTO"), 0) + _integ_int(x.get("QTD"))
        txt = (f"{tot} evento(s) S-2210/2220/2240 na fila, todos transmitidos." if n == 0 else
               "Pendentes: " + ", ".join(f"{k} {v}" for k, v in sorted(por_ev.items()))
               + f". Mais antigo de {_integ_ddmm(antiga)}.")
        out.append(_integ_ind("sst_pendentes", "esocial", "eSocial SST não transmitidos", n, nivel, txt))

    # ── Healthcheck Quírons ────────────────────────────────────────────────
    h = health or {}
    itens = h.get("itens") or []
    if not h.get("ok"):
        out.append(_integ_ind("quirons_laudo", "quirons", "Laudo Quírons (GPEM926)", None, "cinza",
                              h.get("mensagem") or "Healthcheck não consultado."))
    elif not itens:
        out.append(_integ_ind("quirons_laudo", "quirons", "Laudo Quírons (GPEM926)", None, "cinza",
                              "O healthcheck respondeu, mas sem itens reconhecíveis — veja a resposta crua."))
    else:
        # P2 em aviso/401 neste modo é "prova de vida do REST" (TDN): não pesa.
        def conta(it):
            return not (it["id"].upper().startswith("P2") and it["status"] == "aviso")
        erros = [i for i in itens if i["status"] == "erro" and conta(i)]
        avisos = [i for i in itens if i["status"] not in ("ok", "erro") and conta(i)]
        oks = sum(1 for i in itens if i["status"] == "ok" or not conta(i))
        nivel = "vermelho" if erros else "amarelo" if avisos else "verde"
        txt = ("Todos os requisitos OK." if nivel == "verde" else
               "Reprovados: " + ", ".join(i["id"] for i in (erros or avisos)) + ".")
        out.append(_integ_ind("quirons_laudo", "quirons", "Laudo Quírons (GPEM926)",
                              f"{oks}/{len(itens)}", nivel, txt))
    return out


# ── TOTVS Transmite: blocos e indicadores ──────────────────────────────────
def _tra_hora_limite(agora):
    """Hora (HH:MM:SS) a partir da qual uma F1_HORA de HOJE é "futura": agora
    + folga, para o relógio do AppServer adiantado alguns minutos não virar
    alarme. Sem `agora`, ou se a folga passar da meia-noite, só a DATA futura
    conta."""
    if not agora:
        return None
    t = agora + timedelta(minutes=TRA_FOLGA_MIN)
    return t.strftime("%H:%M:%S") if t.date() == agora.date() else None


def _tra_prazos(params=None):
    """(prazo, amarelo, vermelho) do evento para a base. Amarelo e vermelho
    ficam 30 e 10 dias antes do prazo (90 → 60/80, como sempre foi)."""
    try:
        p = int((params or {}).get("tra_prazo_dias") or TRA_PRAZO)
    except (TypeError, ValueError):
        p = TRA_PRAZO
    if p not in TRA_PRAZOS_OK:
        p = TRA_PRAZO
    return p, p - 30, p - 10


def _tra_dias_sql(fim, ini, banco):
    """Dias entre duas datas gravadas como 'AAAAMMDD' (fim − início) no dialeto."""
    b = (banco or "oracle").lower()
    if b == "mssql":
        return f"DATEDIFF(day, CAST({ini} AS DATE), CAST({fim} AS DATE))"
    if b == "postgres":
        return f"(CAST({fim} AS DATE) - CAST({ini} AS DATE))"
    return f"(TO_DATE({fim}, 'YYYYMMDD') - TO_DATE({ini}, 'YYYYMMDD'))"


def _tra_sql_fns(banco):
    """(SUBSTRING, LENGTH) do dialeto: o Oracle só tem SUBSTR e o SQL Server
    só tem LEN. É o que deixa o mesmo bloco rodar nos três bancos."""
    b = (banco or "oracle").lower()
    if b == "mssql":
        return "SUBSTRING", "LEN"
    if b == "postgres":
        return "SUBSTRING", "LENGTH"
    return "SUBSTR", "LENGTH"


def _tra_memo_exprs(col, banco, n=300):
    """Como ler os primeiros bytes do memo CKO_MSGERR em cada banco. No
    Postgres o DBAccess grava memo em BYTEA: o CAST devolve '\\x434f4d…' e o
    Python decodifica (_tra_msg). A última variante é sempre SEM a mensagem."""
    b = (banco or "oracle").lower()
    if b == "postgres":
        return [f"SUBSTRING(CAST({col} AS VARCHAR), 1, {2 * n + 2})", None]
    return _integ_memo_exprs(col, b, n)


def _tra_msg(v):
    """Mensagem do memo → texto. Aceita o hexa do BYTEA do Postgres e tira o
    prefixo 'COM052 - ' (o código já vai em coluna própria)."""
    t = (v or "").strip()
    m = re.match(r"^\\+x([0-9a-fA-F]+)$", t)     # BYTEA: \x434f… (1 ou 2 barras)
    if m:
        h = m.group(1)
        try:
            t = bytes.fromhex(h[: len(h) // 2 * 2]).decode("latin-1")
        except ValueError:
            return ""
    t = t.replace("\x00", " ").replace("\r", " ").replace("\n", " ")
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"^COM\d{3}\s*-\s*", "", t)
    return t[:200]


def _tra_scripts(sufixo, hoje, desde=None, agora=None, banco=None, params=None):
    """Blocos do grupo Transmite. Mesmas regras do RH: datas calculadas aqui
    (nada de SYSDATE/GETDATE/CURRENT_DATE), sem ';', só SELECT, vazio robusto.
    A CKOCOL é a tabela do TOTVS Colaboração — nome fixo, sem o sufixo.

    Janela: SF1/CKO/SDS dos últimos TRA_JANELA dias (o prazo do evento é
    TRA_PRAZO); com `desde` mais recente, vale o corte da base."""
    s = (sufixo or "010").strip()
    prazo, prazo_am, prazo_vm = _tra_prazos(params)
    ini = hoje - timedelta(days=max(TRA_JANELA, prazo + 30))
    if desde and desde > ini:
        ini = desde
    j = ini.strftime("%Y%m%d")
    h = hoje.strftime("%Y%m%d")
    dia = lambda n: (hoje - timedelta(days=n)).strftime("%Y%m%d")
    e_vc, e_vm, e_am = dia(prazo), dia(prazo_vm), dia(prazo_am)
    f_am, f_vm = dia(TRA_FILA_AMARELO), dia(TRA_FILA_VERMELHO)
    hl = _tra_hora_limite(agora)
    cko = TRA_CKO
    sub, ln = _tra_sql_fns(banco)
    params = ", ".join(f"'{p}'" for p in TRA_PARAMS)
    masc = ", ".join(f"'{p}'" for p in TRA_MASCARA)
    # Nota de TERCEIRO com chave (NF-e/CT-e recebida). Formulário próprio
    # (F1_FORMUL = 'S') é nota que a própria empresa emitiu: não passa pelo Transmite.
    terc = f"{_integ_preenchido('SF1.F1_CHVNFE')} AND SF1.F1_FORMUL <> 'S'"
    classif = _integ_preenchido("SF1.F1_STATUS")          # F1_STATUS vazio = pré-nota
    nao4 = f"({_integ_vazio('CKO.CKO_STRAN')} OR RTRIM(CKO.CKO_STRAN) <> '4')"
    mesma_chave = "RTRIM(CKO.CKO_CHVDOC) = RTRIM(SF1.F1_CHVNFE) AND CKO.D_E_L_E_T_ = ' '"
    futura = (f"(SF1.F1_DTDIGIT > '{h}'"
              + (f" OR (SF1.F1_DTDIGIT = '{h}' AND SF1.F1_HORA > '{hl}')" if hl else "") + ")")
    sds_datas = ("DS_DATAIMP", "DS_EMISSA")              # a 1ª que a base tiver
    tipos_fora = ", ".join(f"'{t}'" for t in TRA_TIPOS_FORA)
    # notas classificadas de terceiro que não passaram pelo Importador (SF1 sem SDS)
    sm_where = (f"SF1.D_E_L_E_T_ = ' ' AND {classif} AND {terc} AND SF1.F1_DTDIGIT >= '{j}' "
                f"AND NOT EXISTS (SELECT 1 FROM SDS{s} SDS WHERE RTRIM(SDS.DS_CHAVENF) = "
                f"RTRIM(SF1.F1_CHVNFE) AND SDS.D_E_L_E_T_ = ' ')")
    mesmo_doc = ("SD1.D1_FILIAL = SF1.F1_FILIAL AND SD1.D1_DOC = SF1.F1_DOC AND SD1.D1_SERIE = SF1.F1_SERIE "
                 "AND SD1.D1_FORNECE = SF1.F1_FORNECE AND SD1.D1_LOJA = SF1.F1_LOJA AND SD1.D_E_L_E_T_ = ' '")
    sm_cols = (f"SF1.F1_FILIAL AS FILIAL, RTRIM(SF1.F1_ESPECIE) AS ESPECIE, RTRIM(SF1.F1_DOC) AS DOC, "
               f"RTRIM(SF1.F1_SERIE) AS SERIE, RTRIM(SF1.F1_FORNECE) AS FORNECEDOR, RTRIM(SF1.F1_LOJA) AS LOJA, "
               f"SF1.F1_EMISSAO AS EMISSAO, SF1.F1_DTDIGIT AS DTDIGIT, RTRIM(SF1.F1_HORA) AS HORA, "
               f"RTRIM(SF1.F1_TIPO) AS TIPO_NF, RTRIM(SF1.F1_CHVNFE) AS CHAVE, "
               f"(SELECT MAX(RTRIM(CKO.CKO_STRAN)) FROM {cko} CKO WHERE {mesma_chave}) AS STRAN, "
               f"(SELECT COUNT(*) FROM {cko} CKO WHERE {mesma_chave}) AS NA_CKO")
    dias_capt = _tra_dias_sql("DS_DATAIMP", "DS_EMISSA", banco)
    capt_where = (f"D_E_L_E_T_ = ' ' AND DS_DATAIMP >= '{j}' AND DS_DATAIMP <= '{h}' "
                  f"AND DS_EMISSA >= '20000101' AND DS_EMISSA <= DS_DATAIMP")
    normal = f"SF1.F1_TIPO NOT IN ({tipos_fora})"        # o que o Transmite trata
    compl = f"SF1.F1_TIPO IN ({tipos_fora})"
    return [
        {"id": "tra_config", "rotulo": "Transmite — parâmetros do Importador (SX6)",
         "tabela": f"SX6{s}", "limite": 200,
         "sql": (f"SELECT RTRIM(X6_VAR) AS PARAMETRO, RTRIM(X6_FIL) AS FILIAL, "
                 f"CASE WHEN RTRIM(X6_VAR) IN ({masc}) THEN CASE WHEN "
                 f"{_integ_preenchido('X6_CONTEUD')} THEN '(preenchido)' ELSE '' END "
                 f"ELSE RTRIM(X6_CONTEUD) END AS CONTEUDO FROM SX6{s} "
                 f"WHERE D_E_L_E_T_ = ' ' AND RTRIM(X6_VAR) IN ({params}) "
                 f"ORDER BY X6_VAR, X6_FIL")},
        {"id": "tra_fila", "rotulo": "Transmite — XML importados por situação (CKOCOL)",
         "tabela": cko, "limite": 200,
         "sql": (f"SELECT RTRIM(CKO_CODEDI) AS CODEDI, RTRIM(CKO_STRAN) AS STRAN, "
                 f"COUNT(*) AS QTD, MIN(CKO_DT_IMP) AS MAIS_ANTIGO, MAX(CKO_DT_IMP) AS MAIS_RECENTE, "
                 f"SUM(CASE WHEN CKO_DT_IMP <= '{f_am}' THEN 1 ELSE 0 END) AS PARADOS_AMARELO, "
                 f"SUM(CASE WHEN CKO_DT_IMP <= '{f_vm}' THEN 1 ELSE 0 END) AS PARADOS_VERMELHO "
                 f"FROM {cko} WHERE D_E_L_E_T_ = ' ' AND CKO_DT_IMP >= '{j}' "
                 f"GROUP BY CKO_CODEDI, CKO_STRAN ORDER BY CODEDI, STRAN")},
        # M1: dias da emissão até o Monitor (SDS), em faixas, por espécie.
        {"id": "tra_captura", "rotulo": "Transmite — atraso de captura (emissão → Monitor) por espécie",
         "tabela": f"SDS{s}", "limite": 100,
         "sql": (f"SELECT X.ESPECIE, COUNT(*) AS QTD, "
                 f"SUM(CASE WHEN X.DIAS <= 1 THEN 1 ELSE 0 END) AS ATE1, "
                 f"SUM(CASE WHEN X.DIAS BETWEEN 2 AND 3 THEN 1 ELSE 0 END) AS D2A3, "
                 f"SUM(CASE WHEN X.DIAS BETWEEN 4 AND 7 THEN 1 ELSE 0 END) AS D4A7, "
                 f"SUM(CASE WHEN X.DIAS > 7 THEN 1 ELSE 0 END) AS MAIS7, MAX(X.DIAS) AS MAXIMO "
                 f"FROM (SELECT RTRIM(DS_ESPECI) AS ESPECIE, {dias_capt} AS DIAS FROM SDS{s} "
                 f"WHERE {capt_where}) X GROUP BY X.ESPECIE")},
        # M5: última importação por tipo, com hora (CKO_HR_IMP).
        {"id": "tra_ultima", "rotulo": "Transmite — última importação por tipo (CKOCOL)",
         "tabela": cko, "limite": 50,
         "sql": (f"SELECT A.EDI, A.ULT_DATA, A.QTD, (SELECT MAX(RTRIM(B.CKO_HR_IMP)) FROM {cko} B "
                 f"WHERE B.D_E_L_E_T_ = ' ' AND B.CKO_CODEDI = A.EDI_COL AND B.CKO_DT_IMP = A.ULT_DATA) AS ULT_HORA "
                 f"FROM (SELECT CKO_CODEDI AS EDI_COL, RTRIM(CKO_CODEDI) AS EDI, MAX(CKO_DT_IMP) AS ULT_DATA, "
                 f"COUNT(*) AS QTD FROM {cko} WHERE D_E_L_E_T_ = ' ' AND CKO_DT_IMP >= '{j}' "
                 f"AND CKO_DT_IMP <= '{h}' GROUP BY CKO_CODEDI) A")},
        # M2: transferências entre filiais (emitente é empresa/filial da SM0) lançadas
        # sem passar pelo Monitor; CK diz se o XML chegou ao Transmite (CKOCOL).
        {"id": "tra_transf", "rotulo": "Transmite — transferências entre filiais lançadas fora do Importador",
         "tabela": f"SF1{s}", "limite": 300,
         "sql": (f"SELECT Y.FILIAL, Y.ESPECIE, Y.CK, COUNT(*) AS QTD, MIN(Y.DTDIGIT) AS MAIS_ANTIGA, "
                 f"MAX(Y.DTDIGIT) AS MAIS_RECENTE FROM (SELECT SF1.F1_FILIAL AS FILIAL, "
                 f"RTRIM(SF1.F1_ESPECIE) AS ESPECIE, SF1.F1_DTDIGIT AS DTDIGIT, "
                 f"CASE WHEN C.K IS NULL THEN 'N' ELSE 'S' END AS CK FROM SF1{s} SF1 "
                 f"LEFT JOIN (SELECT DISTINCT RTRIM(DS_CHAVENF) AS K FROM SDS{s} WHERE D_E_L_E_T_ = ' ') D "
                 f"ON D.K = RTRIM(SF1.F1_CHVNFE) "
                 f"LEFT JOIN (SELECT DISTINCT RTRIM(CKO_CHVDOC) AS K FROM {cko} WHERE D_E_L_E_T_ = ' ') C "
                 f"ON C.K = RTRIM(SF1.F1_CHVNFE) "
                 f"WHERE SF1.D_E_L_E_T_ = ' ' AND {classif} AND {terc} AND SF1.F1_DTDIGIT >= '{j}' "
                 f"AND D.K IS NULL AND EXISTS (SELECT 1 FROM SA2{s} SA2 WHERE SA2.A2_COD = SF1.F1_FORNECE "
                 f"AND SA2.A2_LOJA = SF1.F1_LOJA AND SA2.D_E_L_E_T_ = ' ' AND RTRIM(SA2.A2_CGC) IN "
                 f"(SELECT RTRIM(M0_CGC) FROM SYS_COMPANY WHERE D_E_L_E_T_ = ' '))) Y "
                 f"GROUP BY Y.FILIAL, Y.ESPECIE, Y.CK")},
        # EXISTS e não JOIN: XML reimportado gera 2 linhas na CKOCOL e dobraria a contagem.
        {"id": "tra_sem_retorno", "rotulo": "Transmite — classificadas sem 'Classificada' (SF1 × CKOCOL)",
         "tabela": f"SF1{s}", "limite": 200,
         "sql": (f"SELECT SF1.F1_FILIAL AS FILIAL, COUNT(*) AS QTD, "
                 f"MIN(SF1.F1_DTDIGIT) AS DIGIT_MAIS_ANTIGA, MIN(SF1.F1_EMISSAO) AS EMISSAO_MAIS_ANTIGA, "
                 f"SUM(CASE WHEN SF1.F1_EMISSAO < '{e_vc}' THEN 1 ELSE 0 END) AS VENCIDAS, "
                 f"SUM(CASE WHEN SF1.F1_EMISSAO >= '{e_vc}' AND SF1.F1_EMISSAO <= '{e_vm}' "
                 f"THEN 1 ELSE 0 END) AS CRITICAS, "
                 f"SUM(CASE WHEN SF1.F1_EMISSAO > '{e_vm}' AND SF1.F1_EMISSAO <= '{e_am}' "
                 f"THEN 1 ELSE 0 END) AS ATENCAO "
                 f"FROM SF1{s} SF1 WHERE SF1.D_E_L_E_T_ = ' ' AND {classif} AND {terc} AND {normal} "
                 f"AND SF1.F1_DTDIGIT >= '{j}' AND EXISTS (SELECT 1 FROM {cko} CKO "
                 f"WHERE {mesma_chave} AND {nao4}) "
                 f"GROUP BY SF1.F1_FILIAL ORDER BY QTD DESC")},
        # Complementos sem "Classificada": não é falha do Transmite, ele não os trata.
        {"id": "tra_complementos", "rotulo": "Transmite — complementos fora do Transmite (SF1 tipo C/I/P × CKOCOL)",
         "tabela": f"SF1{s}", "limite": 200,
         "sql": (f"SELECT SF1.F1_FILIAL AS FILIAL, RTRIM(SF1.F1_TIPO) AS TIPO_NF, COUNT(*) AS QTD, "
                 f"MIN(SF1.F1_DTDIGIT) AS DIGIT_MAIS_ANTIGA, MIN(SF1.F1_EMISSAO) AS EMISSAO_MAIS_ANTIGA "
                 f"FROM SF1{s} SF1 WHERE SF1.D_E_L_E_T_ = ' ' AND {classif} AND {terc} AND {compl} "
                 f"AND SF1.F1_DTDIGIT >= '{j}' AND EXISTS (SELECT 1 FROM {cko} CKO "
                 f"WHERE {mesma_chave} AND {nao4}) "
                 f"GROUP BY SF1.F1_FILIAL, SF1.F1_TIPO ORDER BY QTD DESC")},
        {"id": "tra_futuras", "rotulo": "Transmite — digitação com data/hora no futuro (SF1)",
         "tabela": f"SF1{s}", "limite": 200,
         "sql": (f"SELECT SF1.F1_FILIAL AS FILIAL, SF1.F1_DTDIGIT AS DTDIGIT, COUNT(*) AS QTD, "
                 f"MIN(SF1.F1_HORA) AS PRIMEIRA, MAX(SF1.F1_HORA) AS ULTIMA "
                 f"FROM SF1{s} SF1 WHERE SF1.D_E_L_E_T_ = ' ' AND {terc} AND {futura} "
                 f"GROUP BY SF1.F1_FILIAL, SF1.F1_DTDIGIT ORDER BY DTDIGIT, FILIAL")},
        # Variantes: o campo de data da SDS muda entre releases. Sem nenhum,
        # conta tudo (sem janela) — o número de B continua valendo.
        {"id": "tra_revisao", "rotulo": "Transmite — Importador XML por status (SDS)",
         "tabela": f"SDS{s}", "limite": 100,
         "sqls": [(f"SELECT RTRIM(DS_STATUS) AS STATUS, COUNT(*) AS QTD, MIN({c}) AS MAIS_ANTIGO, "
                   f"MAX({c}) AS MAIS_RECENTE FROM SDS{s} WHERE D_E_L_E_T_ = ' ' AND {c} >= '{j}' "
                   f"GROUP BY DS_STATUS ORDER BY STATUS") for c in sds_datas]
                 + [f"SELECT RTRIM(DS_STATUS) AS STATUS, COUNT(*) AS QTD FROM SDS{s} "
                    f"WHERE D_E_L_E_T_ = ' ' GROUP BY DS_STATUS ORDER BY STATUS"]},
        {"id": "tra_sem_monitor", "rotulo": "Transmite — classificadas sem passar pelo Importador (SF1 sem SDS)",
         "tabela": f"SF1{s}", "limite": 200,
         "sql": (f"SELECT SF1.F1_FILIAL AS FILIAL, RTRIM(SF1.F1_ESPECIE) AS ESPECIE, COUNT(*) AS QTD, "
                 f"MIN(SF1.F1_DTDIGIT) AS MAIS_ANTIGO, MAX(SF1.F1_DTDIGIT) AS MAIS_RECENTE "
                 f"FROM SF1{s} SF1 WHERE SF1.D_E_L_E_T_ = ' ' AND {classif} AND {terc} "
                 f"AND SF1.F1_DTDIGIT >= '{j}' AND NOT EXISTS (SELECT 1 FROM SDS{s} SDS "
                 f"WHERE RTRIM(SDS.DS_CHAVENF) = RTRIM(SF1.F1_CHVNFE) AND SDS.D_E_L_E_T_ = ' ') "
                 f"GROUP BY SF1.F1_FILIAL, SF1.F1_ESPECIE ORDER BY QTD DESC")},
        # Por que o Importador parou: CKO_CODERR × situação × tipo, só o que
        # não chegou a Classificada. Classificação em subconsulta: o DBAccess
        # do Postgres reescreve CASE dentro de concatenação e quebra o SQL, e o
        # Oracle não aceita GROUP BY por apelido nem por posição.
        {"id": "tra_erros", "rotulo": "Transmite — XML parados por motivo do Importador (CKO_CODERR)",
         "tabela": cko, "limite": 300,
         "sql": (f"SELECT X.ERRO, X.STRAN, X.TIPO, COUNT(*) AS QTD, MIN(X.DT) AS MAIS_ANTIGO, "
                 f"MAX(X.DT) AS MAIS_RECENTE FROM (SELECT CASE WHEN {_integ_preenchido('CKO_CODERR')} "
                 f"THEN RTRIM(CKO_CODERR) ELSE '-' END AS ERRO, CASE WHEN {_integ_preenchido('CKO_STRAN')} "
                 f"THEN RTRIM(CKO_STRAN) ELSE '-' END AS STRAN, CASE WHEN {ln}(RTRIM(CKO_CHVDOC)) <> 44 "
                 f"THEN 'NFSE' WHEN {sub}(CKO_CHVDOC, 21, 2) = '57' THEN 'CTE' ELSE 'NFE' END AS TIPO, "
                 f"CKO_DT_IMP AS DT FROM {cko} WHERE D_E_L_E_T_ = ' ' AND CKO_DT_IMP >= '{j}' "
                 f"AND ({_integ_vazio('CKO_STRAN')} OR RTRIM(CKO_STRAN) <> '4')) X "
                 f"GROUP BY X.ERRO, X.STRAN, X.TIPO ORDER BY QTD DESC")},
        # ── detalhes: as notas para agir ───────────────────────────────────
        # Uma mensagem por código (o 1º XML de cada um): o texto exato que o
        # Importador gravou. Se o memo não vier, vale o texto de TRA_CODERR.
        {"id": "tra_erros_msg", "rotulo": "Transmite — mensagem de cada código do Importador (CKO_MSGERR)",
         "tabela": cko, "limite": 100, "detalhe": True,
         "sqls": [(f"SELECT RTRIM(CKO_CODERR) AS ERRO" + (f", {e} AS MENSAGEM" if e else "")
                   + f" FROM {cko} WHERE R_E_C_N_O_ IN (SELECT MIN(R_E_C_N_O_) FROM {cko} "
                   f"WHERE D_E_L_E_T_ = ' ' AND CKO_DT_IMP >= '{j}' AND {_integ_preenchido('CKO_CODERR')} "
                   f"GROUP BY CKO_CODERR)") for e in _tra_memo_exprs("CKO_MSGERR", banco)]},
        # Empresas/filiais (SM0) para dar nome ao CNPJ de destino no popup do
        # CKO_CODERR (COM052: XML de um CNPJ que não é filial da base).
        {"id": "tra_empresas", "rotulo": "Transmite — empresas/filiais da base (SM0) por CNPJ",
         "tabela": "SYS_COMPANY", "limite": 2000, "detalhe": True,
         "sqls": ["SELECT M0_CODIGO AS EMPRESA, M0_CODFIL AS FILIAL, RTRIM(M0_FILIAL) AS NOME, "
                  "RTRIM(M0_NOMECOM) AS RAZAO, RTRIM(M0_CGC) AS CNPJ FROM SYS_COMPANY WHERE D_E_L_E_T_ = ' '",
                  "SELECT M0_CODIGO AS EMPRESA, M0_CODFIL AS FILIAL, RTRIM(M0_FILIAL) AS NOME, "
                  "RTRIM(M0_CGC) AS CNPJ FROM SYS_COMPANY WHERE D_E_L_E_T_ = ' '"]},
        # M1: as notas que mais demoraram a chegar ao Monitor (2 dias ou mais).
        {"id": "tra_captura_lista", "rotulo": "Transmite — notas que mais demoraram a chegar ao Monitor",
         "tabela": f"SDS{s}", "limite": 300, "detalhe": True,
         "sql": (f"SELECT X.* FROM (SELECT DS_FILIAL AS FILIAL, RTRIM(DS_ESPECI) AS ESPECIE, "
                 f"RTRIM(DS_DOC) AS DOC, RTRIM(DS_SERIE) AS SERIE, RTRIM(DS_FORNEC) AS FORNECEDOR, "
                 f"RTRIM(DS_LOJA) AS LOJA, RTRIM(DS_CNPJ) AS CNPJ, DS_EMISSA AS EMISSAO, "
                 f"DS_DATAIMP AS DT_IMP, RTRIM(DS_HORAIMP) AS HR_IMP, RTRIM(DS_STATUS) AS DS_STATUS, "
                 f"RTRIM(DS_CHAVENF) AS CHAVE, {dias_capt} AS DIAS FROM SDS{s} WHERE {capt_where}) X "
                 f"WHERE X.DIAS >= 2 ORDER BY X.DIAS DESC, X.DT_IMP DESC")},
        {"id": "tra_erros_lista", "rotulo": "Transmite — XML parados com motivo do Importador, um a um",
         "tabela": cko, "limite": 600, "detalhe": True,
         "sql": (f"SELECT RTRIM(CKO_CODERR) AS ERRO, RTRIM(CKO_STRAN) AS STRAN, RTRIM(CKO_CODEDI) AS CODEDI, "
                 f"CKO_DT_IMP AS DT_IMP, RTRIM(CKO_DOC) AS DOC, RTRIM(CKO_CNPJIM) AS DESTINO, "
                 f"RTRIM(CKO_CHVDOC) AS CHAVE FROM {cko} WHERE D_E_L_E_T_ = ' ' AND CKO_DT_IMP >= '{j}' "
                 f"AND {_integ_preenchido('CKO_CODERR')} "
                 f"AND ({_integ_vazio('CKO_STRAN')} OR RTRIM(CKO_STRAN) <> '4') "
                 f"ORDER BY CKO_CODERR, CKO_DT_IMP")},
        {"id": "tra_sem_retorno_lista", "rotulo": "Transmite — notas classificadas sem retorno",
         "tabela": f"SF1{s}", "limite": 300, "detalhe": True,
         "sql": (f"SELECT SF1.F1_FILIAL AS FILIAL, RTRIM(SF1.F1_DOC) AS DOC, RTRIM(SF1.F1_SERIE) AS SERIE, "
                 f"RTRIM(SF1.F1_FORNECE) AS FORNECEDOR, RTRIM(SF1.F1_LOJA) AS LOJA, "
                 f"SF1.F1_EMISSAO AS EMISSAO, SF1.F1_DTDIGIT AS DTDIGIT, RTRIM(SF1.F1_HORA) AS HORA, "
                 f"RTRIM(CKO.CKO_STRAN) AS STRAN, RTRIM(CKO.CKO_CODEDI) AS CODEDI, "
                 f"CKO.CKO_DT_IMP AS DT_IMP, RTRIM(SDS.DS_STATUS) AS DS_STATUS, "
                 f"CASE WHEN SDS.DS_CHAVENF IS NULL THEN 'N' ELSE 'S' END AS TEM_SDS, "
                 f"RTRIM(SDS.DS_DOC) AS DS_DOC, RTRIM(SDS.DS_SERIE) AS DS_SERIE, "
                 f"RTRIM(SDS.DS_FORNEC) AS DS_FORNEC, RTRIM(SDS.DS_LOJA) AS DS_LOJA, "
                 f"RTRIM(SF1.F1_TIPO) AS TIPO_NF, RTRIM(SF1.F1_CHVNFE) AS CHAVE "
                 f"FROM SF1{s} SF1 INNER JOIN {cko} CKO ON {mesma_chave} AND {nao4} "
                 f"LEFT JOIN SDS{s} SDS ON RTRIM(SDS.DS_CHAVENF) = RTRIM(SF1.F1_CHVNFE) "
                 f"AND SDS.D_E_L_E_T_ = ' ' "
                 f"WHERE SF1.D_E_L_E_T_ = ' ' AND {classif} AND {terc} AND SF1.F1_DTDIGIT >= '{j}' "
                 f"ORDER BY SF1.F1_EMISSAO, SF1.F1_FILIAL, SF1.F1_DOC")},
        # As notas de "lançadas fora do Importador", uma a uma (a tela filtra por
        # filial/espécie). Situação na CKOCOL por subconsulta: XML reimportado
        # tem 2 linhas e um JOIN duplicaria a nota.
        {"id": "tra_sem_monitor_lista", "rotulo": "Transmite — notas lançadas fora do Importador, uma a uma",
         "tabela": f"SF1{s}", "limite": 1000, "detalhe": True,
         # 1ª: com CFOP/TES/itens (SD1), valor, UF e nome do fornecedor (SA2) para o
         # popup; 2ª: só a SF1, se alguma dessas leituras falhar na base.
         "sqls": [(f"SELECT {sm_cols}, SF1.F1_VALBRUT AS VALOR, RTRIM(SF1.F1_EST) AS UF, "
                   f"(SELECT MIN(RTRIM(SA2.A2_NOME)) FROM SA2{s} SA2 WHERE SA2.A2_COD = SF1.F1_FORNECE "
                   f"AND SA2.A2_LOJA = SF1.F1_LOJA AND SA2.D_E_L_E_T_ = ' ') AS FORN_NOME, "
                   f"(SELECT MIN(RTRIM(SA2.A2_CGC)) FROM SA2{s} SA2 WHERE SA2.A2_COD = SF1.F1_FORNECE "
                   f"AND SA2.A2_LOJA = SF1.F1_LOJA AND SA2.D_E_L_E_T_ = ' ') AS FORN_CGC, "
                   f"(SELECT MIN(RTRIM(SD1.D1_CF)) FROM SD1{s} SD1 WHERE {mesmo_doc}) AS CFOP_MIN, "
                   f"(SELECT MAX(RTRIM(SD1.D1_CF)) FROM SD1{s} SD1 WHERE {mesmo_doc}) AS CFOP_MAX, "
                   f"(SELECT COUNT(DISTINCT SD1.D1_CF) FROM SD1{s} SD1 WHERE {mesmo_doc}) AS N_CFOP, "
                   f"(SELECT MIN(RTRIM(SD1.D1_TES)) FROM SD1{s} SD1 WHERE {mesmo_doc}) AS TES_MIN, "
                   f"(SELECT MAX(RTRIM(SD1.D1_TES)) FROM SD1{s} SD1 WHERE {mesmo_doc}) AS TES_MAX, "
                   f"(SELECT COUNT(*) FROM SD1{s} SD1 WHERE {mesmo_doc}) AS ITENS "
                   f"FROM SF1{s} SF1 WHERE {sm_where} ORDER BY SF1.F1_FILIAL, SF1.F1_ESPECIE, SF1.F1_DTDIGIT, SF1.F1_DOC"),
                  (f"SELECT {sm_cols} FROM SF1{s} SF1 WHERE {sm_where} "
                   f"ORDER BY SF1.F1_FILIAL, SF1.F1_ESPECIE, SF1.F1_DTDIGIT, SF1.F1_DOC")]},
        # CFOP × TES das notas sem SDS, por filial e espécie (resumo do popup).
        {"id": "tra_sem_monitor_cfop", "rotulo": "Transmite — notas lançadas fora do Importador por CFOP e TES",
         "tabela": f"SD1{s}", "limite": 1000, "detalhe": True,
         "sql": (f"SELECT SF1.F1_FILIAL AS FILIAL, RTRIM(SF1.F1_ESPECIE) AS ESPECIE, RTRIM(SD1.D1_CF) AS CFOP, "
                 f"RTRIM(SD1.D1_TES) AS TES, COUNT(DISTINCT SF1.R_E_C_N_O_) AS NOTAS, COUNT(*) AS ITENS, "
                 f"SUM(SD1.D1_TOTAL) AS VALOR FROM SF1{s} SF1 INNER JOIN SD1{s} SD1 ON {mesmo_doc} "
                 f"WHERE {sm_where} GROUP BY SF1.F1_FILIAL, SF1.F1_ESPECIE, SD1.D1_CF, SD1.D1_TES")},
        {"id": "tra_futuras_lista", "rotulo": "Transmite — notas com data/hora no futuro",
         "tabela": f"SF1{s}", "limite": 100, "detalhe": True,
         "sql": (f"SELECT SF1.F1_FILIAL AS FILIAL, RTRIM(SF1.F1_DOC) AS DOC, RTRIM(SF1.F1_SERIE) AS SERIE, "
                 f"RTRIM(SF1.F1_FORNECE) AS FORNECEDOR, SF1.F1_EMISSAO AS EMISSAO, "
                 f"SF1.F1_DTDIGIT AS DTDIGIT, RTRIM(SF1.F1_HORA) AS HORA, "
                 f"RTRIM(SF1.F1_STATUS) AS STATUS, RTRIM(SF1.F1_CHVNFE) AS CHAVE "
                 f"FROM SF1{s} SF1 WHERE SF1.D_E_L_E_T_ = ' ' AND {terc} AND {futura} "
                 f"ORDER BY SF1.F1_DTDIGIT, SF1.F1_HORA")},
        {"id": "tra_fila_antigos", "rotulo": f"Transmite — XML há mais de {TRA_FILA_AMARELO} dias sem 'Classificada'",
         "tabela": cko, "limite": 200, "detalhe": True,
         "sql": (f"SELECT RTRIM(CKO.CKO_CODEDI) AS CODEDI, RTRIM(CKO.CKO_STRAN) AS STRAN, "
                 f"CKO.CKO_DT_IMP AS DT_IMP, RTRIM(CKO.CKO_DOC) AS DOC, RTRIM(CKO.CKO_CHVDOC) AS CHAVE, "
                 f"RTRIM(SF1.F1_FILIAL) AS FILIAL_SF1, RTRIM(SF1.F1_STATUS) AS F1_STATUS "
                 f"FROM {cko} CKO LEFT JOIN SF1{s} SF1 ON RTRIM(SF1.F1_CHVNFE) = RTRIM(CKO.CKO_CHVDOC) "
                 f"AND SF1.D_E_L_E_T_ = ' ' "
                 f"WHERE CKO.D_E_L_E_T_ = ' ' AND {nao4} AND CKO.CKO_DT_IMP >= '{j}' "
                 f"AND CKO.CKO_DT_IMP <= '{f_am}' ORDER BY CKO.CKO_DT_IMP")},
        {"id": "tra_revisao_lista", "rotulo": "Transmite — documentos em revisão cadastral (SDS, status B)",
         "tabela": f"SDS{s}", "limite": 200, "detalhe": True,
         "sqls": [(f"SELECT DS_FILIAL AS FILIAL, RTRIM(DS_DOC) AS DOC, RTRIM(DS_SERIE) AS SERIE, "
                   f"RTRIM(DS_FORNEC) AS FORNECEDOR, DS_EMISSA AS EMISSAO, DS_DATAIMP AS DT_IMP, "
                   f"RTRIM(DS_CHAVENF) AS CHAVE FROM SDS{s} WHERE D_E_L_E_T_ = ' ' "
                   f"AND RTRIM(DS_STATUS) = 'B' AND DS_DATAIMP >= '{j}' ORDER BY DS_DATAIMP"),
                  (f"SELECT DS_FILIAL AS FILIAL, RTRIM(DS_DOC) AS DOC, RTRIM(DS_SERIE) AS SERIE, "
                   f"RTRIM(DS_CHAVENF) AS CHAVE FROM SDS{s} WHERE D_E_L_E_T_ = ' ' "
                   f"AND RTRIM(DS_STATUS) = 'B' ORDER BY DS_FILIAL, DS_DOC")]},
    ]


def _tra_soma(linhas, campo="QTD"):
    return sum(_integ_int(x.get(campo)) for x in linhas)


def _tra_min_data(linhas, campo):
    ds = [d for d in (_integ_data(x.get(campo)) for x in linhas) if d]
    return min(ds) if ds else None


def _tra_erros_resumo(blocos):
    """Resumo por código do Importador (CKO_CODERR), a partir dos blocos
    tra_erros (contagem) e tra_erros_msg (texto gravado na base). Função PURA:
    a coleta grava o resultado em blocos["tra_erros"]["resumo"] e o cartão usa
    o mesmo cálculo. Código sem mensagem lida usa o texto de TRA_CODERR."""
    b = blocos.get("tra_erros") or {}
    if not b.get("ok"):
        return None
    msgs = {}
    for ln in (blocos.get("tra_erros_msg") or {}).get("linhas") or []:
        t = _tra_msg(ln.get("MENSAGEM"))
        if ln.get("ERRO") and t:
            msgs[ln["ERRO"]] = t
    por, sem_erro = {}, {}
    for ln in b.get("linhas") or []:
        cod, qtd = (ln.get("ERRO") or "-").strip() or "-", _integ_int(ln.get("QTD"))
        if cod == "-":
            st = ln.get("STRAN") or "-"
            sem_erro[st] = sem_erro.get(st, 0) + qtd
            continue
        c = por.setdefault(cod, {"codigo": cod, "qtd": 0, "tipos": {}, "situacoes": {},
                                 "mais_antigo": None, "mais_recente": None})
        c["qtd"] += qtd
        c["tipos"][ln.get("TIPO") or "?"] = c["tipos"].get(ln.get("TIPO") or "?", 0) + qtd
        c["situacoes"][ln.get("STRAN") or "-"] = c["situacoes"].get(ln.get("STRAN") or "-", 0) + qtd
        for campo, f in (("mais_antigo", min), ("mais_recente", max)):
            d = _integ_data(ln.get(campo.upper()))
            if d:
                c[campo] = d if not c[campo] else f(c[campo], d)
    cods = []
    for c in por.values():
        padrao = TRA_CODERR.get(c["codigo"])
        c["texto"] = msgs.get(c["codigo"]) or (padrao[0] if padrao else "Código sem descrição — veja a mensagem no Monitor do Importador.")
        c["fonte"] = "base" if c["codigo"] in msgs else ("padrao" if padrao else "nenhuma")
        c["quem"] = padrao[1] if padrao else "outros"
        cods.append(c)
    cods.sort(key=lambda c: (c["quem"] == "nada", c["quem"] == "nao_atendido", -c["qtd"], c["codigo"]))
    acao = [c for c in cods if c["quem"] in TRA_QUEM_ACAO]
    antigas = [c["mais_antigo"] for c in acao if c["mais_antigo"]]
    for c in cods:
        for k in ("mais_antigo", "mais_recente"):
            c[k] = c[k].strftime("%Y%m%d") if c[k] else None
    return {"codigos": cods, "acao": sum(c["qtd"] for c in acao),
            "sem_acao": sum(c["qtd"] for c in cods if c["quem"] == "nada"),
            "nao_atendido": sum(c["qtd"] for c in cods if c["quem"] == "nao_atendido"),
            "sem_erro": sum(sem_erro.values()), "sem_erro_por_situacao": sem_erro,
            "mais_antigo_acao": min(antigas).strftime("%Y%m%d") if antigas else None}


def _tra_ind_parada(linhas, agora):
    """M5 · horas desde a última NF-e e o último CT-e importados (CKO_DT_IMP +
    CKO_HR_IMP). Vale também no fim de semana: CT-e chega no sábado."""
    G, rot = "transmite", "Captura parada (horas)"
    partes, pior, nivel = [], 0, "verde"
    ordem = {"verde": 0, "amarelo": 1, "vermelho": 2}
    for edi, nome in TRA_EDI_CAPTURA.items():
        x = next((l for l in linhas if (l.get("EDI") or "").strip() == edi), None)
        d = _integ_data(x.get("ULT_DATA")) if x else None
        if not d:
            partes.append(f"{nome}: nenhum na janela")
            continue
        hh = (x.get("ULT_HORA") or "00:00").strip()[:5]
        try:
            hr, mi = int(hh[:2]), int(hh[3:5])
        except ValueError:
            hr, mi = 0, 0
        quando = datetime(d.year, d.month, d.day, hr, mi, tzinfo=agora.tzinfo)
        horas = max(0, int((agora - quando).total_seconds() // 3600))
        nv = "vermelho" if horas > TRA_PARADA_VM else "amarelo" if horas > TRA_PARADA_AM else "verde"
        if ordem[nv] > ordem[nivel]:
            nivel = nv
        pior = max(pior, horas)
        partes.append(f"{nome} há {horas} h ({_integ_ddmm(d)} {hh})")
    txt = "Última importação: " + " · ".join(partes) + "."
    if nivel != "verde":
        txt += (f" Mais de {TRA_PARADA_AM if nivel == 'amarelo' else TRA_PARADA_VM} h sem receber: confira o "
                "SCHEDIMPTRA / COMXCOL e a captura (busca e e-mail) no portal do Transmite.")
    return _integ_ind("tra_entrada", G, rot, pior, nivel, txt)


def _tra_ind_captura(b):
    """M1 · % das notas que chegam ao Monitor tarde, por espécie: CT-e com mais
    de 1 dia, NF-e com 4 dias ou mais (relato da usuária-chave, 10/11/2026)."""
    G, rot = "transmite", "Atraso de captura (emissão → Monitor)"
    if not b or not b.get("ok"):
        return _integ_bloco_falhou(b, "tra_captura", G, rot)
    ls = b["linhas"]
    if not ls:
        return _integ_ind("tra_captura", G, rot, 0, "verde", "Nenhuma nota no Monitor na janela.")
    ordem = {"verde": 0, "amarelo": 1, "vermelho": 2}
    nivel, partes, tarde_total = "verde", [], 0
    for x in sorted(ls, key=lambda l: -_integ_int(l.get("QTD"))):
        esp = (x.get("ESPECIE") or "?").strip() or "?"
        n = _integ_int(x.get("QTD"))
        d23, d47, m7 = (_integ_int(x.get(c)) for c in ("D2A3", "D4A7", "MAIS7"))
        if not n:
            continue
        if esp.startswith("CTE"):
            tarde, regra = d23 + d47 + m7, "mais de 1 dia"
            pct = round(100 * tarde / n)
            nv = "vermelho" if pct >= TRA_CAPT_CTE_VM else "amarelo" if pct >= TRA_CAPT_CTE_AM else "verde"
        else:
            tarde, regra = d47 + m7, "4 dias ou mais"
            pct = round(100 * tarde / n)
            nv = ("vermelho" if pct >= TRA_CAPT_NFE_VM else "amarelo" if pct >= TRA_CAPT_NFE_AM else "verde") \
                if esp in ("SPED", "NFE") else "verde"
        tarde_total += d47 + m7
        if ordem[nv] > ordem[nivel]:
            nivel = nv
        if tarde:
            partes.append(f"{esp}: {tarde} de {n} ({pct}%) com {regra}, máx. {_integ_int(x.get('MAXIMO'))} d")
    txt = ("Dias da emissão até o Monitor do Importador. " + ("; ".join(partes) + "." if partes
           else "Tudo chega em até 1 dia."))
    if nivel != "verde":
        txt += " Leve a lista ao suporte do Transmite (busca/captura por e-mail)."
    return _integ_ind("tra_captura", G, rot, tarde_total, nivel, txt)


def _tra_ind_transf(b, hoje):
    """M2 · transferências entre filiais lançadas sem passar pelo Monitor. Sem
    SDS o SCHEDUPDTRA não devolve 'Classificada' — a Confirmação fica à mão."""
    G, rot = "transmite", "Transferências fora do Importador"
    if not b or not b.get("ok"):
        return _integ_bloco_falhou(b, "tra_transf", G, rot)
    ls = b["linhas"]
    n = _tra_soma(ls)
    if n == 0:
        return _integ_ind("tra_transf", G, rot, 0, "verde",
                          "Toda transferência entre filiais do período passou pelo Monitor do Importador.")
    sem_xml = _tra_soma([x for x in ls if (x.get("CK") or "").strip() == "N"])
    ant = _tra_min_data(ls, "MAIS_ANTIGA")
    por_fil = {}
    for x in ls:
        por_fil[x.get("FILIAL") or "—"] = por_fil.get(x.get("FILIAL") or "—", 0) + _integ_int(x.get("QTD"))
    fil = " · ".join(f"{f} {q}" for f, q in sorted(por_fil.items(), key=lambda kv: -kv[1])[:6])
    txt = (f"{n} nota(s) de filial do grupo digitadas direto no Documento de Entrada (sem SDS); "
           f"{sem_xml} sem XML no Transmite. Não recebem 'Classificada': a Confirmação da Operação "
           f"fica à mão. Por filial: {fil}.")
    if ant:
        txt += f" Mais antiga digitada em {_integ_ddmm(ant)} ({(hoje - ant).days} dia(s))."
    return _integ_ind("tra_transf", G, rot, n, "amarelo", txt)


def _tra_indicadores(blocos, hoje, agora=None, params=None):
    """Indicadores do grupo Transmite. Função PURA (blocos + hoje), testada em
    docs/testes/integracoes-back.py. A pergunta de cada cartão é a da Kelen:
    "a nota que eu classifiquei vai ter a Confirmação na SEFAZ a tempo?"."""
    prazo, prazo_am, prazo_vm = _tra_prazos(params)
    G = "transmite"
    out = []
    par = _integ_params(blocos, "tra_config")

    # Revisão cadastral (B) é lida antes: ela explica o cartão de sem retorno.
    br = blocos.get("tra_revisao")
    rev_n = None
    if br and br.get("ok"):
        rev = [x for x in br["linhas"] if x.get("STATUS") == "B"]
        rev_n = _tra_soma(rev)

    # ── 1. Classificadas no Protheus sem "Classificada" no Transmite ──────
    b = blocos.get("tra_sem_retorno")
    rot = "Classificadas sem retorno ao Transmite"
    if not b or not b.get("ok"):
        out.append(_integ_bloco_falhou(b, "tra_sem_retorno", G, rot))
        out.append(_integ_bloco_falhou(b, "tra_prazo", G, f"Prazo do evento ({prazo} dias)"))
    else:
        ls = b["linhas"]
        n = _tra_soma(ls)
        antiga = _tra_min_data(ls, "DIGIT_MAIS_ANTIGA")
        idade = (hoje - antiga).days if antiga else 0
        if n == 0:
            nivel, txt = "verde", "Toda nota classificada no período já voltou ao Transmite (CKO_STRAN = 4)."
        else:
            nivel = "vermelho" if idade >= 2 else "amarelo"
            fil = " · ".join(f"{x.get('FILIAL') or '—'} {_integ_int(x.get('QTD'))}" for x in ls[:6])
            txt = (f"CKO_STRAN ≠ 4: o SCHEDUPDTRA não devolveu 'Classificada' e o Transmite não "
                   f"manifesta a Confirmação. Mais antiga digitada em {_integ_ddmm(antiga)} "
                   f"({idade} dia(s)). Por filial: {fil}.")
            if rev_n:
                txt += f" {rev_n} documento(s) em revisão cadastral (B) no Importador."
        out.append(_integ_ind("tra_sem_retorno", G, rot, n, nivel, txt))

        # ── 2. Prazo do evento, contado da emissão ────────────────────────
        venc, crit, aten = (_tra_soma(ls, c) for c in ("VENCIDAS", "CRITICAS", "ATENCAO"))
        risco = venc + crit + aten
        nivel = ("vermelho" if venc or crit else "amarelo" if aten else "verde")
        if risco == 0:
            txt = (f"Nenhuma nota sem retorno com mais de {prazo_am} dias de emissão."
                   if n else "Nada pendente.")
        else:
            partes = [f"{venc} com o prazo vencido (> {prazo} dias)" if venc else "",
                      f"{crit} entre {prazo_vm} e {prazo} dias" if crit else "",
                      f"{aten} entre {prazo_am} e {prazo_vm} dias" if aten else ""]
            txt = ("Emissão: " + "; ".join(p for p in partes if p) +
                   ". Sem a Confirmação no prazo, a nota cai na malha fiscal estadual.")
        out.append(_integ_ind("tra_prazo", G, f"Prazo do evento ({prazo} dias)", risco, nivel, txt))

    # ── 2b. Complementos: fora do Transmite (não é falha) ─────────────────
    b = blocos.get("tra_complementos")
    rot = "Complementos fora do Transmite"
    if not b or not b.get("ok"):
        out.append(_integ_bloco_falhou(b, "tra_complementos", G, rot))
    else:
        ls = b["linhas"]
        n = _tra_soma(ls)
        if n == 0:
            nivel, txt = "verde", "Nenhuma nota de complemento classificada sem retorno no período."
        else:
            nivel = "info"          # informativo: não pesa na cor do grupo
            por_tipo = {}
            for x in ls:
                t = (x.get("TIPO_NF") or "?").strip() or "?"
                por_tipo[t] = por_tipo.get(t, 0) + _integ_int(x.get("QTD"))
            tipos = " · ".join(f"{t} {q} ({TRA_TIPOS_FORA.get(t, '?')})" for t, q in
                               sorted(por_tipo.items(), key=lambda kv: -kv[1]))
            por_fil = {}
            for x in ls:
                f = x.get("FILIAL") or "—"
                por_fil[f] = por_fil.get(f, 0) + _integ_int(x.get("QTD"))
            fil = " · ".join(f"{f} {q}" for f, q in sorted(por_fil.items(), key=lambda kv: -kv[1])[:6])
            em = _tra_min_data(ls, "EMISSAO_MAIS_ANTIGA")
            txt = (f"Notas de complemento (F1_TIPO {'/'.join(TRA_TIPOS_FORA)}) não são tratadas pelo "
                   f"Transmite e nunca recebem 'Classificada' — separadas do cartão de sem retorno. "
                   f"{tipos}. Por filial: {fil}.")
            if em:
                txt += (f" Emissão mais antiga {_integ_ddmm(em)} ({(hoje - em).days} dia(s)): a "
                        f"Confirmação da Operação dessas notas, se exigida, é feita fora do Transmite.")
        out.append(_integ_ind("tra_complementos", G, rot, n, nivel, txt))

    # ── 3. Data/hora de digitação no futuro ───────────────────────────────
    b = blocos.get("tra_futuras")
    rot = "Digitação com data/hora futura"
    if not b or not b.get("ok"):
        out.append(_integ_bloco_falhou(b, "tra_hora_futura", G, rot))
    else:
        ls = b["linhas"]
        n = _tra_soma(ls)
        datas = sorted({d for d in (_integ_data(x.get("DTDIGIT")) for x in ls) if d and d > hoje})
        if n == 0:
            nivel, txt = "verde", (f"Nenhuma nota com F1_DTDIGIT/F1_HORA à frente do relógio "
                                   f"(folga de {TRA_FOLGA_MIN} min).")
        else:
            nivel = "vermelho"
            txt = ("O evento sai com esse horário e a SEFAZ recusa. Correção de produto: "
                   "DMANMAT02-56222 (12.1.2510); conferir também o PE A140IGRV.")
            if datas:
                txt = (f"Data de digitação adiantada ({', '.join(_integ_ddmm(d) for d in datas[:3])}) — "
                       f"data-base do sistema à frente? " + txt)
        out.append(_integ_ind("tra_hora_futura", G, rot, n, nivel, txt))

    # ── 4. Importador XML: revisão cadastral (B) ──────────────────────────
    rot = "Importador em revisão cadastral (B)"
    if not br or not br.get("ok"):
        out.append(_integ_bloco_falhou(br, "tra_revisao", G, rot))
    else:
        rev = [x for x in br["linhas"] if x.get("STATUS") == "B"]
        antiga = _tra_min_data(rev, "MAIS_ANTIGO")
        idade = (hoje - antiga).days if antiga else None
        outros = " · ".join(f"{x.get('STATUS') or '(vazio)'} {_integ_int(x.get('QTD'))}"
                            for x in br["linhas"] if x.get("STATUS") != "B")
        if not rev_n:
            nivel, txt = "verde", "Nenhum documento aguardando revisão de cadastro."
        else:
            nivel = "vermelho" if (idade or 0) >= 7 else "amarelo"
            txt = ("Parados no Importador (COMXCOL) por cadastro: produto × fornecedor, TES, pedido. "
                   "Não viram documento e não têm o que devolver ao Transmite (ticket 30316540).")
            if antiga:
                txt += f" Mais antigo de {_integ_ddmm(antiga)} ({idade} dia(s))."
        if outros:
            txt += f" Demais status: {outros}."
        if br.get("variante") == 2:
            txt += " A SDS desta base não tem DS_DATAIMP/DS_EMISSA: contado sem janela de datas."
        out.append(_integ_ind("tra_revisao", G, rot, rev_n, nivel, txt))

    # ── 5. Fila parada e 6. última importação (CKOCOL) ────────────────────
    b = blocos.get("tra_fila")
    if not b or not b.get("ok"):
        out.append(_integ_bloco_falhou(b, "tra_fila", G, f"XML parados > {TRA_FILA_AMARELO} dias"))
        out.append(_integ_bloco_falhou(b, "tra_entrada", G, "Dias sem importar XML"))
    else:
        ls = b["linhas"]
        pend = [x for x in ls if x.get("STRAN") != "4"]
        n = _tra_soma(pend)
        p_am, p_vm = _tra_soma(pend, "PARADOS_AMARELO"), _tra_soma(pend, "PARADOS_VERMELHO")
        nivel = "vermelho" if p_vm else "amarelo" if p_am else "verde"
        txt = (f"{n} XML da janela ainda sem 'Classificada'; {p_am} há mais de {TRA_FILA_AMARELO} dias"
               f" ({p_vm} há mais de {TRA_FILA_VERMELHO}).")
        if p_am:
            txt += (" Inclui os que o Transmite recusa por estarem em DisponivelCancelamento — "
                    "o Protheus repete o envio a cada execução.")
        out.append(_integ_ind("tra_fila", G, f"XML parados > {TRA_FILA_AMARELO} dias", p_am, nivel, txt))

        ult = max((d for d in (_integ_data(x.get("MAIS_RECENTE")) for x in ls) if d), default=None)
        bu = blocos.get("tra_ultima")
        if bu and bu.get("ok") and agora is not None:
            out.append(_tra_ind_parada(bu["linhas"], agora))
        elif not ult:
            out.append(_integ_ind("tra_entrada", G, "Dias sem importar XML", None, "vermelho",
                                  f"Nenhum XML na CKOCOL nos últimos {TRA_JANELA} dias: SCHEDIMPTRA / "
                                  f"COMXCOL parado, ou MV_IMPXML / MV_DTINITR impedindo a leitura."))
        else:
            atraso = (hoje - ult).days
            nivel = "verde" if atraso <= 2 else "amarelo" if atraso <= 4 else "vermelho"
            txt = f"Último XML importado em {_integ_ddmm(ult)}."
            if nivel != "verde":
                txt += " Confira o SCHEDIMPTRA / COMXCOL no Schedule."
            out.append(_integ_ind("tra_entrada", G, "Dias sem importar XML", atraso, nivel, txt))

    # ── 6b. Atraso de captura: emissão → Monitor (M1) ─────────────────────
    out.append(_tra_ind_captura(blocos.get("tra_captura")))
    # ── 6c. Transferências entre filiais fora do Importador (M2) ──────────
    out.append(_tra_ind_transf(blocos.get("tra_transf"), hoje))

    # ── 7. Classificadas fora do Importador ───────────────────────────────
    b = blocos.get("tra_sem_monitor")
    rot = "Lançadas fora do Importador"
    if not b or not b.get("ok"):
        out.append(_integ_bloco_falhou(b, "tra_sem_monitor", G, rot))
    else:
        n = _tra_soma(b["linhas"])
        out.append(_integ_ind(
            "tra_sem_monitor", G, rot, n, "amarelo" if n else "verde",
            "Todas as notas de terceiro com chave passaram pelo Importador." if not n else
            "Notas com chave digitadas direto no Documento de Entrada (sem SDS). Confira no "
            "Transmite se elas recebem 'Classificada' e a Confirmação."))

    # ── 8. Por que o Importador parou (CKO_CODERR) ────────────────────────
    rot = "XML parados por erro do Importador"
    res = (blocos.get("tra_erros") or {}).get("resumo") or _tra_erros_resumo(blocos)
    if res is None:
        out.append(_integ_bloco_falhou(blocos.get("tra_erros"), "tra_erros", G, rot))
        out.append(_integ_bloco_falhou(blocos.get("tra_erros"), "tra_nao_atendidos", G,
                                       "Não atendidos pelo Importador"))
    else:
        antiga = _integ_data(res.get("mais_antigo_acao"))
        idade = (hoje - antiga).days if antiga else 0
        n = res["acao"]
        nivel = ("verde" if n == 0 else "vermelho" if idade >= TRA_ERRO_VERMELHO else "amarelo")
        top = [c for c in res["codigos"] if c["quem"] in TRA_QUEM_ACAO][:3]
        txt = ("Nenhum XML parado por erro que peça ação." if n == 0 else
               "Por motivo: " + " · ".join(f"{c['codigo']} {c['texto'][:48]} ({c['qtd']})" for c in top)
               + f". Mais antigo de {_integ_ddmm(antiga)} ({idade} dia(s)).")
        if res.get("nao_atendido"):
            txt += f" Não atendidos pelo Importador (cartão à parte): {res['nao_atendido']}."
        if res["sem_acao"]:
            txt += f" Sem ação (cancelados ou fora do grupo): {res['sem_acao']}."
        out.append(_integ_ind("tra_erros", G, rot, n, nivel, txt))

        # ── 8b. Não atendidos pelo Importador (ajuste/complemento) ────────
        na = [c for c in res["codigos"] if c["quem"] == "nao_atendido"]
        n_na = sum(c["qtd"] for c in na)
        if n_na == 0:
            txt = "Nenhum XML de ajuste, devolução ou complemento de imposto parado no Importador."
        else:
            ant = min((_integ_data(c.get("mais_antigo")) for c in na if c.get("mais_antigo")), default=None)
            txt = ("O Importador/Transmite não atende estes tipos — lançar à mão no Documento de "
                   "Entrada. Por motivo: " + " · ".join(f"{c['codigo']} {c['texto'][:48]} ({c['qtd']})" for c in na)
                   + (f". Mais antigo de {_integ_ddmm(ant)} ({(hoje - ant).days} dia(s))." if ant else "."))
        out.append(_integ_ind("tra_nao_atendidos", G, "Não atendidos pelo Importador", n_na,
                              "info" if n_na else "verde", txt))

    # ── 9. Parâmetros ─────────────────────────────────────────────────────
    b = blocos.get("tra_config")
    rot = "Parâmetros do Importador"
    if not b or not b.get("ok"):
        out.append(_integ_bloco_falhou(b, "tra_params", G, rot))
    else:
        probs = []
        if _integ_logico(par.get("MV_IMPXML")) is False:
            probs.append("MV_IMPXML = .F.: o Importador não lê o XML do Transmite")
        dt = _integ_data(par.get("MV_DTINITR"))
        if "MV_DTINITR" not in par or not (par.get("MV_DTINITR") or "").strip():
            probs.append("MV_DTINITR vazio")
        elif not dt:
            probs.append(f"MV_DTINITR = {par.get('MV_DTINITR')}: não é uma data AAAAMMDD")
        ok_txt = (f"MV_IMPXML = {par.get('MV_IMPXML') or '—'} · "
                  f"MV_DTINITR = {_integ_ddmm(dt) if dt else '—'}.")
        out.append(_integ_ind("tra_params", G, rot, f"{len(par)}/{len(TRA_PARAMS)}",
                              "amarelo" if probs else "verde",
                              ("; ".join(probs) + ". " if probs else "") + ok_txt))
    return out


# ── CRM × iPaaS × Painel de Projetos (30/10/2026) ─────────────────────────
# Piloto: DÍGITRO (000348D0). A proposta ganha no TOTVS CRM vai pelo iPaaS ao
# POST /api/v1/CRMIntegracao, que grava a ZA3 (Etapa 1: STG1 R→P→L|E). O job
# U_CRMPROJT (ou o Sincronizar da DIG00A05) faz a Etapa 2 (STG2 A→P→S|E): um
# projeto (ZA0) por Ordem de Venda, um contrato (CN9) por oportunidade, numa
# transação só. ZA3_STIPA é o retorno ao CRM — ainda NÃO implementado
# (reunião de 27/10): aparece, mas não pesa. Medição (CND) não é gerada pela
# integração; o painel só mede se o contrato gerado já foi medido.
# O lado Protheus → CRM (produtos e tabelas de preço) ainda não tem gatilho
# nem tabela de controle definidos (P1): o painel mede a PRONTIDÃO dos
# cadastros (produto ativo com preço em tabela vigente) e o EFEITO (proposta
# barrada por cadastro, classificada pelo texto do ZA3_ERRO).
# Spec: docs/specs/2026-10-30-integracoes-crm-ipaas.md
CRM_PARAMS = ("MV_ZCRMMOD", "MV_ZCRMURL", "MV_ZCRMTOK", "MV_ZCRMLOG", "MV_ZMAILPP",
              "MV_ZOPEMAI", "MV_ZLICORI", "MV_ZLICURL", "MV_ZLICIPA", "MV_ZGRPLIC",
              "MV_ZLICTOK", "MV_ZLICCLI", "MV_ZLICSEC")
CRM_MASCARA = ("MV_ZCRMTOK", "MV_ZLICTOK", "MV_ZLICCLI", "MV_ZLICSEC")   # só "(preenchido)"
CRM_PARADA_MIN = 60                # min parado na fila (Etapa 1 ou 2) = atenção
CRM_PARADA_HORAS = 24              # h parado = crítico (o job roda em schedule)
CRM_ERRO_DIAS = 1                  # erro sem correção há 1 dia ou mais = crítico
CRM_COB_VERDE, CRM_COB_AMARELO = 0.9, 0.6    # produtos ativos com preço vigente
CRM_PRJ = "PRJ"                    # prefixo do produto que a Etapa 2 cria (projeto físico)
CRM_STG1 = {"R": "Recebido", "P": "Processando", "L": "Liberado", "E": "Erro"}
CRM_STG2 = {"N": "Não liberado", "A": "Aguardando", "P": "Processando", "S": "Sucesso", "E": "Erro"}
CRM_STIPA = {"N": "Não disponível", "A": "Aguardando", "P": "Enviando", "S": "Sucesso", "E": "Erro"}
# Causa do erro = QUEM resolve. Ordem importa: "produto sem preço na tabela"
# é tabela de preço, não produto; duplicidade vem antes de tudo.
CRM_CAUSAS = (
    ("duplicidade", "Duplicidade", r"duplic|ja receb|ja exist|ja cadastr|ja process|messageid"),
    ("tabela", "Tabela de preço", r"tabela de pre|tab\.? ?pre|\bda0\b|\bda1\b|sem pre[cç]o|preco"),
    ("cliente", "Cliente", r"client|\bsa1\b|\bloja\b"),
    ("vendedor", "Vendedor / representante", r"vendedor|represent|\bsa3\b"),
    ("produto", "Produto", r"produto|\bsb1\b"),
    ("condicao", "Condição de pagamento", r"condi[cç]|\bse4\b|pagamento"),
    ("tipo_contrato", "Tipo de contrato", r"tipo de contrato|tipo de venda|tipovenda|\bcn1\b|\bcnl\b"),
    ("mensagem", "Mensagem (JSON)", r"json|obrigat|invalid|nao informad|layout|parse|formato"),
    ("ambiente", "Ambiente / infraestrutura", r"token|unauthori|\b40[13]\b|\b50[0-4]\b|timeout|conex|lock|licen|thread"),
)
_CRM_RE_CAUSA = tuple((c, r, re.compile(x)) for c, r, x in CRM_CAUSAS)


def _crm_causa(txt):
    """Causa do erro gravado no ZA3_ERRO (texto livre do Protheus)."""
    n = _integ_norm(txt)
    if not n:
        return "sem_texto"
    for causa, _rot, rx in _CRM_RE_CAUSA:
        if rx.search(n):
            return causa
    return "outros"


def _crm_scripts(sufixo, hoje, desde=None, banco=None):
    """Blocos do grupo CRM. Mesmas regras dos outros grupos: datas calculadas
    aqui, sem ';', só SELECT, vazio robusto, sufixo do ⚙ Ambiente.

    A chave da cadeia é o CONTRATO gravado na ZA3 (ZA3_CONTRA), não o número
    da proposta: na ZA3 a proposta só existe dentro do JSON, e o CN9_XOPORT
    tem 6 posições contra 50 do ZA0_PROPOS (P10) — a junção quebraria calada.
    `desde` (corte da base) vale para ZA3_DTINC: o que entrou antes não conta."""
    s = (sufixo or "010").strip()
    h = hoje.strftime("%Y%m%d")
    jan = f" AND ZA3_DTINC >= '{desde.strftime('%Y%m%d')}'" if desde else ""
    janZ = f" AND Z.ZA3_DTINC >= '{desde.strftime('%Y%m%d')}'" if desde else ""
    params = ", ".join(f"'{p}'" for p in CRM_PARAMS)
    masc = ", ".join(f"'{p}'" for p in CRM_MASCARA)
    # Contratos que a integração gerou (Etapa 2 com sucesso), na janela.
    gerados = (f"SELECT RTRIM(Z.ZA3_CONTRA) FROM ZA3{s} Z WHERE Z.D_E_L_E_T_ = ' ' "
               f"AND Z.ZA3_STG2 = 'S' AND {_integ_preenchido('Z.ZA3_CONTRA')}{janZ}")
    erro = "(ZA3_STG1 = 'E' OR ZA3_STG2 = 'E')"
    sem_sucesso = (f"NOT EXISTS (SELECT 1 FROM ZA3{s} Z WHERE Z.D_E_L_E_T_ = ' ' "
                   f"AND Z.ZA3_IDCRM = ZA3{s}.ZA3_IDCRM AND Z.ZA3_STG2 = 'S')")
    # Propostas que já tiveram sucesso (para o erro antigo de uma proposta
    # reprocessada não contar como aberto). Derivada + LEFT JOIN: portátil.
    com_ok = (f"SELECT DISTINCT ZA3_IDCRM AS ID FROM ZA3{s} WHERE D_E_L_E_T_ = ' ' "
              f"AND ZA3_STG2 = 'S'")
    fila = "(ZA3_STG1 IN ('R','P') OR (ZA3_STG1 = 'L' AND ZA3_STG2 IN ('A','P')))"
    # Preço vigente: item com preço > 0 numa tabela ativa e dentro da vigência.
    # LEFT JOIN numa derivada (e não SUM(CASE WHEN EXISTS)): subconsulta dentro
    # de agregação não roda no SQL Server.
    vigentes = (f"SELECT DISTINCT RTRIM(DA1.DA1_CODPRO) AS COD FROM DA1{s} DA1 INNER JOIN DA0{s} DA0 "
                f"ON DA0.DA0_FILIAL = DA1.DA1_FILIAL AND DA0.DA0_CODTAB = DA1.DA1_CODTAB "
                f"AND DA0.D_E_L_E_T_ = ' ' AND DA0.DA0_ATIVO = '1' AND DA0.DA0_DATDE <= '{h}' "
                f"AND ({_integ_vazio('DA0.DA0_DATATE')} OR DA0.DA0_DATATE >= '{h}') "
                f"WHERE DA1.D_E_L_E_T_ = ' ' AND DA1.DA1_PRCVEN > 0")
    ativo = (f"SB1.D_E_L_E_T_ = ' ' AND SB1.B1_MSBLQL <> '1' "
             f"AND SB1.B1_COD NOT LIKE '{CRM_PRJ}%'")
    pedidos = (f"SELECT DISTINCT RTRIM(C5_MDCONTR) AS CT, RTRIM(C5_MDNUMED) AS MD FROM SC5{s} "
               f"WHERE D_E_L_E_T_ = ' ' AND {_integ_preenchido('C5_MDCONTR')}")
    cnd_sql = lambda ped: (
        f"SELECT RTRIM(CND.CND_SITUAC) AS SITUAC, COUNT(*) AS QTD, "
        f"COUNT(DISTINCT CND.CND_CONTRA) AS CONTRATOS"
        + (", SUM(CASE WHEN PV.CT IS NULL THEN 0 ELSE 1 END) AS COM_PEDIDO" if ped else "")
        + f" FROM CND{s} CND"
        + (f" LEFT JOIN ({pedidos}) PV ON PV.CT = RTRIM(CND.CND_CONTRA) "
           f"AND PV.MD = RTRIM(CND.CND_NUMMED)" if ped else "")
        + f" WHERE CND.D_E_L_E_T_ = ' ' AND RTRIM(CND.CND_CONTRA) IN ({gerados}) "
        f"GROUP BY CND.CND_SITUAC ORDER BY SITUAC")
    prod_sql = lambda zf: (
        f"SELECT RTRIM(SB1.B1_TIPO) AS TIPO, COUNT(*) AS ATIVOS, "
        f"SUM(CASE WHEN PR.COD IS NULL THEN 0 ELSE 1 END) AS COM_PRECO"
        + (f", SUM(CASE WHEN {_integ_preenchido('SB1.B1_ZFATURA')} THEN 1 ELSE 0 END) AS COM_ZFATURA"
           if zf else "")
        + f" FROM SB1{s} SB1 LEFT JOIN ({vigentes}) PR ON PR.COD = RTRIM(SB1.B1_COD) "
        f"WHERE {ativo} GROUP BY SB1.B1_TIPO ORDER BY ATIVOS DESC")
    erro_lista = lambda expr: (
        f"SELECT RTRIM(ZA3_IDCRM) AS IDCRM, RTRIM(ZA3_MSGID) AS MSGID, ZA3_STG1 AS STG1, "
        f"ZA3_STG2 AS STG2, ZA3_STIPA AS STIPA, RTRIM(ZA3_ETAPA) AS ETAPA, ZA3_DTINC AS DTINC, "
        f"RTRIM(ZA3_HRINC) AS HRINC, ZA3_DTFIM AS DTFIM, RTRIM(ZA3_HRFIM) AS HRFIM, "
        f"CASE WHEN {sem_sucesso} THEN 'N' ELSE 'S' END AS JA_OK"
        + (f", {expr} AS ERRO" if expr else "")
        + f" FROM ZA3{s} WHERE D_E_L_E_T_ = ' ' AND ({erro} OR {fila}){jan} "
        f"ORDER BY ZA3_DTINC DESC, ZA3_HRINC DESC")
    return [
        {"id": "crm_config", "rotulo": "CRM — parâmetros da integração (SX6)",
         "tabela": f"SX6{s}", "limite": 200,
         "sql": (f"SELECT RTRIM(X6_VAR) AS PARAMETRO, RTRIM(X6_FIL) AS FILIAL, "
                 f"CASE WHEN RTRIM(X6_VAR) IN ({masc}) THEN CASE WHEN "
                 f"{_integ_preenchido('X6_CONTEUD')} THEN '(preenchido)' ELSE '' END "
                 f"ELSE RTRIM(X6_CONTEUD) END AS CONTEUDO FROM SX6{s} "
                 f"WHERE D_E_L_E_T_ = ' ' AND RTRIM(X6_VAR) IN ({params}) "
                 f"ORDER BY X6_VAR, X6_FIL")},
        {"id": "crm_totais", "rotulo": "CRM — propostas recebidas e tratadas (ZA3)",
         "tabela": f"ZA3{s}", "limite": 5,
         "sql": (f"SELECT COUNT(*) AS MENSAGENS, COUNT(DISTINCT ZA3_IDCRM) AS PROPOSTAS, "
                 f"COUNT(DISTINCT CASE WHEN ZA3_STG1 = 'L' THEN ZA3_IDCRM END) AS LIBERADAS, "
                 f"COUNT(DISTINCT CASE WHEN ZA3_STG2 = 'S' THEN ZA3_IDCRM END) AS TRATADAS, "
                 f"COUNT(DISTINCT CASE WHEN ZA3_STG2 = 'S' AND {_integ_preenchido('ZA3_CONTRA')} "
                 f"THEN ZA3_CONTRA END) AS CONTRATOS_ZA3, "
                 f"COUNT(DISTINCT CASE WHEN ZA3_STIPA = 'S' THEN ZA3_IDCRM END) AS RETORNADAS, "
                 f"MIN(ZA3_DTINC) AS MAIS_ANTIGA, MAX(ZA3_DTINC) AS MAIS_RECENTE "
                 f"FROM ZA3{s} WHERE D_E_L_E_T_ = ' '{jan}")},
        {"id": "crm_situacao", "rotulo": "CRM — registros por etapa (ZA3_STG1 × STG2 × STIPA)",
         "tabela": f"ZA3{s}", "limite": 100,
         "sql": (f"SELECT ZA3_STG1 AS STG1, ZA3_STG2 AS STG2, ZA3_STIPA AS STIPA, COUNT(*) AS QTD, "
                 f"COUNT(DISTINCT ZA3_IDCRM) AS PROPOSTAS, MIN(ZA3_DTINC) AS MAIS_ANTIGO, "
                 f"MAX(ZA3_DTINC) AS MAIS_RECENTE FROM ZA3{s} WHERE D_E_L_E_T_ = ' '{jan} "
                 f"GROUP BY ZA3_STG1, ZA3_STG2, ZA3_STIPA ORDER BY STG2, STG1, STIPA")},
        # Fila e erro POR DIA: o par (data, menor hora) dá a idade exata sem
        # concatenar campo (|| no Oracle, + no SQL Server).
        {"id": "crm_fila", "rotulo": "CRM — paradas na fila (Etapa 1 ou 2), por dia",
         "tabela": f"ZA3{s}", "limite": 400,
         "sql": (f"SELECT ZA3_STG1 AS STG1, ZA3_STG2 AS STG2, ZA3_DTINC AS DIA, COUNT(*) AS QTD, "
                 f"MIN(ZA3_HRINC) AS PRIMEIRA FROM ZA3{s} WHERE D_E_L_E_T_ = ' ' AND {fila}{jan} "
                 f"GROUP BY ZA3_STG1, ZA3_STG2, ZA3_DTINC ORDER BY DIA")},
        {"id": "crm_erros", "rotulo": "CRM — registros em erro, por dia",
         "tabela": f"ZA3{s}", "limite": 400,
         "sql": (f"SELECT E.ZA3_STG1 AS STG1, E.ZA3_STG2 AS STG2, E.ZA3_DTINC AS DIA, COUNT(*) AS QTD, "
                 f"COUNT(DISTINCT E.ZA3_IDCRM) AS PROPOSTAS, "
                 f"COUNT(DISTINCT CASE WHEN OK.ID IS NULL THEN E.ZA3_IDCRM END) AS SEM_SUCESSO "
                 f"FROM ZA3{s} E LEFT JOIN ({com_ok}) OK ON OK.ID = E.ZA3_IDCRM "
                 f"WHERE E.D_E_L_E_T_ = ' ' AND (E.ZA3_STG1 = 'E' OR E.ZA3_STG2 = 'E')"
                 f"{jan.replace('ZA3_DTINC', 'E.ZA3_DTINC')} "
                 f"GROUP BY E.ZA3_STG1, E.ZA3_STG2, E.ZA3_DTINC ORDER BY DIA")},
        {"id": "crm_projetos", "rotulo": "CRM — projetos gerados (ZA0)",
         "tabela": f"ZA0{s}", "limite": 100,
         "sql": (f"SELECT RTRIM(ZA0_TPPROD) AS TPPROD, RTRIM(ZA0_STATUS) AS STATUS, COUNT(*) AS QTD, "
                 f"COUNT(DISTINCT ZA0_CONTRA) AS CONTRATOS, MIN(ZA0_EMISSA) AS MAIS_ANTIGO, "
                 f"MAX(ZA0_EMISSA) AS MAIS_RECENTE FROM ZA0{s} WHERE D_E_L_E_T_ = ' ' "
                 f"AND RTRIM(ZA0_CONTRA) IN ({gerados}) "
                 f"GROUP BY ZA0_TPPROD, ZA0_STATUS ORDER BY TPPROD, STATUS")},
        {"id": "crm_contratos", "rotulo": "CRM — contratos gerados (CN9)",
         "tabela": f"CN9{s}", "limite": 100,
         "sql": (f"SELECT RTRIM(CN9_SITUAC) AS SITUAC, COUNT(DISTINCT CN9_NUMERO) AS CONTRATOS, "
                 f"COUNT(*) AS REVISOES, MIN(CN9_DTINIC) AS INICIO_MAIS_ANTIGO "
                 f"FROM CN9{s} WHERE D_E_L_E_T_ = ' ' AND RTRIM(CN9_NUMERO) IN ({gerados}) "
                 f"GROUP BY CN9_SITUAC ORDER BY SITUAC")},
        {"id": "crm_medicoes", "rotulo": "CRM — medições dos contratos gerados (CND)",
         "tabela": f"CND{s}", "limite": 100,
         "sqls": [cnd_sql(True), cnd_sql(False)]},
        {"id": "crm_cad_produtos", "rotulo": "CRM — produtos ativos com preço vigente (SB1 × DA0/DA1)",
         "tabela": f"SB1{s}", "limite": 100,
         "sqls": [prod_sql(True), prod_sql(False)]},
        {"id": "crm_cad_tabelas", "rotulo": "CRM — tabelas de preço (DA0)",
         "tabela": f"DA0{s}", "limite": 300,
         "sql": (f"SELECT RTRIM(DA0.DA0_FILIAL) AS FILIAL, RTRIM(DA0.DA0_CODTAB) AS TABELA, "
                 f"RTRIM(DA0.DA0_DESCRI) AS DESCRICAO, RTRIM(DA0.DA0_ATIVO) AS ATIVO, "
                 f"DA0.DA0_DATDE AS DE, DA0.DA0_DATATE AS ATE, "
                 f"(SELECT COUNT(*) FROM DA1{s} DA1 WHERE DA1.D_E_L_E_T_ = ' ' "
                 f"AND DA1.DA1_FILIAL = DA0.DA0_FILIAL AND DA1.DA1_CODTAB = DA0.DA0_CODTAB) AS ITENS, "
                 f"(SELECT COUNT(*) FROM DA1{s} DA1 WHERE DA1.D_E_L_E_T_ = ' ' "
                 f"AND DA1.DA1_FILIAL = DA0.DA0_FILIAL AND DA1.DA1_CODTAB = DA0.DA0_CODTAB "
                 f"AND DA1.DA1_PRCVEN > 0) AS COM_PRECO "
                 f"FROM DA0{s} DA0 WHERE DA0.D_E_L_E_T_ = ' ' ORDER BY DA0.DA0_CODTAB")},
        # ── detalhes ───────────────────────────────────────────────────────
        {"id": "crm_pendentes_lista", "rotulo": "CRM — propostas com erro ou paradas na fila (ZA3)",
         "tabela": f"ZA3{s}", "limite": 200, "detalhe": True,
         "sqls": [erro_lista(e) for e in _integ_memo_exprs("ZA3_ERRO", banco)]},
        {"id": "crm_rastreio_lista", "rotulo": "CRM — rastreio proposta → projetos → contrato → medições",
         "tabela": f"ZA3{s}", "limite": 200, "detalhe": True,
         "sql": (f"SELECT RTRIM(Z.ZA3_IDCRM) AS IDCRM, Z.ZA3_DTINC AS DTINC, RTRIM(Z.ZA3_HRINC) AS HRINC, "
                 f"Z.ZA3_DTFIM AS DTFIM, RTRIM(Z.ZA3_HRFIM) AS HRFIM, RTRIM(Z.ZA3_CONTRA) AS CONTRATO, "
                 f"Z.ZA3_STIPA AS STIPA, "
                 f"(SELECT MAX(RTRIM(P.ZA0_PROPOS)) FROM ZA0{s} P WHERE P.D_E_L_E_T_ = ' ' "
                 f"AND RTRIM(P.ZA0_CONTRA) = RTRIM(Z.ZA3_CONTRA)) AS PROPOSTA, "
                 f"(SELECT COUNT(*) FROM ZA0{s} P WHERE P.D_E_L_E_T_ = ' ' "
                 f"AND RTRIM(P.ZA0_CONTRA) = RTRIM(Z.ZA3_CONTRA)) AS PROJETOS, "
                 f"(SELECT MIN(RTRIM(C.CN9_SITUAC)) FROM CN9{s} C WHERE C.D_E_L_E_T_ = ' ' "
                 f"AND RTRIM(C.CN9_NUMERO) = RTRIM(Z.ZA3_CONTRA) AND C.CN9_SITUAC <> '10') AS SITUAC, "
                 f"(SELECT COUNT(*) FROM CND{s} M WHERE M.D_E_L_E_T_ = ' ' "
                 f"AND RTRIM(M.CND_CONTRA) = RTRIM(Z.ZA3_CONTRA)) AS MEDICOES "
                 f"FROM ZA3{s} Z WHERE Z.D_E_L_E_T_ = ' ' AND Z.ZA3_STG2 = 'S'{janZ} "
                 f"ORDER BY Z.ZA3_DTINC DESC, Z.ZA3_HRINC DESC")},
        {"id": "crm_sem_preco_lista", "rotulo": "CRM — produtos ativos sem preço em tabela vigente",
         "tabela": f"SB1{s}", "limite": 200, "detalhe": True,
         "sql": (f"SELECT RTRIM(SB1.B1_COD) AS PRODUTO, RTRIM(SB1.B1_DESC) AS DESCRICAO, "
                 f"RTRIM(SB1.B1_TIPO) AS TIPO, RTRIM(SB1.B1_GRUPO) AS GRUPO FROM SB1{s} SB1 "
                 f"LEFT JOIN ({vigentes}) PR ON PR.COD = RTRIM(SB1.B1_COD) "
                 f"WHERE {ativo} AND PR.COD IS NULL ORDER BY SB1.B1_COD")},
    ]


def _crm_idade_min(dia, hora, agora):
    """Minutos entre ZA3_DTINC/HRINC e agora (relógio de Florianópolis)."""
    d = _integ_data(dia)
    if not d or not agora:
        return None
    try:
        hh, mm, *_ = [int(x) for x in (hora or "00:00").strip().split(":")] + [0]
    except ValueError:
        hh, mm = 0, 0
    ini = datetime(d.year, d.month, d.day, min(hh, 23), min(mm, 59), tzinfo=agora.tzinfo)
    return max(0, int((agora - ini).total_seconds() // 60))


def _crm_anota_causas(b):
    """Classifica cada linha em erro da lista (CAUSA) e resume por causa.
    A lista continua gravada: é o que o consultor abre para agir."""
    if not b or not b.get("ok"):
        return
    resumo = {}
    for ln in b["linhas"]:
        if "E" not in (ln.get("STG1"), ln.get("STG2")):
            continue
        ln["CAUSA"] = _crm_causa(ln.get("ERRO"))
        if ln.get("JA_OK") == "S":
            continue                     # já houve sucesso depois: erro antigo, não pesa
        resumo[ln["CAUSA"]] = resumo.get(ln["CAUSA"], 0) + 1
    b["causas"] = resumo


def _crm_indicadores(blocos, hoje, agora=None):
    """Indicadores do grupo CRM. Cinza = sem dado e não piora a situação."""
    out, G = [], "crm"
    par = _integ_params(blocos, "crm_config")

    # 1. Propostas recebidas e tratadas (funil — informação)
    b = blocos.get("crm_totais")
    rot = "Propostas recebidas"
    if not (b and b.get("ok")):
        out.append(_integ_bloco_falhou(b, "crm_recebidas", G, rot))
    else:
        t = (b["linhas"] or [{}])[0]
        n, ok_ = _integ_int(t.get("PROPOSTAS")), _integ_int(t.get("TRATADAS"))
        if not n:
            out.append(_integ_ind("crm_recebidas", G, rot, 0, "cinza",
                                  "Nenhuma proposta chegou do iPaaS nesta base no período."))
        else:
            ult = _integ_data(t.get("MAIS_RECENTE"))
            out.append(_integ_ind(
                "crm_recebidas", G, rot, n, "verde",
                f"{ok_} com projetos e contrato gerados ({_integ_int(t.get('MENSAGENS'))} mensagem(ns) "
                f"do iPaaS). Última recebida em {_integ_ddmm(ult)}."))

    # 2. Erros sem correção (proposta cujo único desfecho é erro)
    b = blocos.get("crm_erros")
    rot = "Propostas com erro"
    if not (b and b.get("ok")):
        out.append(_integ_bloco_falhou(b, "crm_erros", G, rot))
    else:
        ls = b["linhas"]
        abertas = sum(_integ_int(x.get("SEM_SUCESSO")) for x in ls)
        dias = [d for d in (_integ_data(x.get("DIA")) for x in ls if _integ_int(x.get("SEM_SUCESSO"))) if d]
        antiga = min(dias) if dias else None
        idade = (hoje - antiga).days if antiga else 0
        e1 = sum(_integ_int(x.get("QTD")) for x in ls if x.get("STG1") == "E")
        e2 = sum(_integ_int(x.get("QTD")) for x in ls if x.get("STG2") == "E")
        if not abertas:
            nivel = "verde"
            txt = ("Nenhuma proposta parada em erro." if not ls else
                   f"{e1 + e2} erro(s) no período, todos já com sucesso depois (reprocessados).")
        else:
            nivel = "vermelho" if idade >= CRM_ERRO_DIAS else "amarelo"
            causas = (blocos.get("crm_pendentes_lista") or {}).get("causas") or {}
            rot_c = {c: r for c, r, _x in CRM_CAUSAS}
            rot_c.update({"outros": "Outros", "sem_texto": "Sem texto"})
            pc = " · ".join(f"{rot_c.get(c, c)} {q}" for c, q in
                            sorted(causas.items(), key=lambda kv: -kv[1]))
            txt = (f"Etapa 1 (recebimento) {e1} · Etapa 2 (geração) {e2}. Mais antiga de "
                   f"{_integ_ddmm(antiga)}. Corrija o cadastro e use Sincronizar na Administração "
                   f"do Painel (DIG00A05)." + (f" Por causa: {pc}." if pc else ""))
        out.append(_integ_ind("crm_erros", G, rot, abertas, nivel, txt))

    # 3. Paradas na fila (Etapa 1 sem liberar ou Etapa 2 aguardando o job)
    b = blocos.get("crm_fila")
    rot = "Paradas na fila"
    if not (b and b.get("ok")):
        out.append(_integ_bloco_falhou(b, "crm_fila", G, rot))
    else:
        ls = b["linhas"]
        n = sum(_integ_int(x.get("QTD")) for x in ls)
        idades = [i for i in (_crm_idade_min(x.get("DIA"), x.get("PRIMEIRA"), agora) for x in ls)
                  if i is not None]
        if not idades and ls:            # sem relógio: só a data
            idades = [((hoje - d).days * 1440) for d in
                      (_integ_data(x.get("DIA")) for x in ls) if d]
        maior = max(idades) if idades else 0
        if not n:
            nivel, txt = "verde", "Fila vazia: tudo o que chegou foi processado."
        else:
            nivel = ("vermelho" if maior >= CRM_PARADA_HORAS * 60 else
                     "amarelo" if maior >= CRM_PARADA_MIN else "verde")
            e1 = sum(_integ_int(x.get("QTD")) for x in ls if x.get("STG1") in ("R", "P"))
            txt = (f"{n - e1} aguardando a Etapa 2 (Sincronizar ou job U_CRMPROJT) · {e1} presa(s) no recebimento "
                   f"(Etapa 1). A mais antiga está parada há "
                   f"{maior // 1440} d {(maior % 1440) // 60} h. "
                   + ("Use Sincronizar no Painel de Projetos (DIG00A05); o job só roda se estiver agendado." if nivel != "verde" else ""))
        out.append(_integ_ind("crm_fila", G, rot, n, nivel, txt.strip()))

    # 4. Sucesso sem contrato / projeto (a transação diz S e o resultado não está lá)
    bt, bc, bp = blocos.get("crm_totais"), blocos.get("crm_contratos"), blocos.get("crm_projetos")
    rot = "Contratos gerados"
    if not (bc and bc.get("ok")) or not (bt and bt.get("ok")):
        out.append(_integ_bloco_falhou(bc if not (bc and bc.get("ok")) else bt, "crm_contratos", G, rot))
    else:
        esperados = _integ_int((bt["linhas"] or [{}])[0].get("CONTRATOS_ZA3"))
        por_sit = {x.get("SITUAC") or "": _integ_int(x.get("CONTRATOS")) for x in bc["linhas"]}
        achados = sum(q for sit, q in por_sit.items() if sit != "10")
        cancel = por_sit.get("01", 0)
        projetos = sum(_integ_int(x.get("QTD")) for x in (bp or {}).get("linhas") or []) \
            if bp and bp.get("ok") else None
        faltam = max(0, esperados - achados)
        if not esperados:
            nivel, txt = "cinza", "Nenhum contrato gerado pela integração no período."
        else:
            nivel = "vermelho" if faltam else "verde"
            txt = (f"{achados} de {esperados} contrato(s) gravados na ZA3 existem na CN9"
                   + (f"; {faltam} não encontrado(s) — sucesso sem contrato" if faltam else "")
                   + (f". {cancel} cancelado(s) (erro estrutural: cancela e gera de novo)" if cancel else "")
                   + (f". {projetos} projeto(s) no Painel." if projetos is not None else "."))
        out.append(_integ_ind("crm_contratos", G, rot, achados, nivel, txt))

    # 5. Medições dos contratos gerados (informação: a integração não mede)
    bm = blocos.get("crm_medicoes")
    rot = "Contratos já medidos"
    if not (bm and bm.get("ok")):
        out.append(_integ_bloco_falhou(bm, "crm_medicoes", G, rot))
    else:
        ls = bm["linhas"]
        med = sum(_integ_int(x.get("QTD")) for x in ls)
        enc = sum(_integ_int(x.get("QTD")) for x in ls if x.get("SITUAC") == "E")
        ped = sum(_integ_int(x.get("COM_PEDIDO")) for x in ls) if any("COM_PEDIDO" in x for x in ls) else None
        # contratos distintos: o maior por situação é o piso; a lista dá o exato
        rast = (blocos.get("crm_rastreio_lista") or {})
        if rast.get("ok") and not rast.get("truncado"):
            cts = {x.get("CONTRATO") for x in rast["linhas"] if _integ_int(x.get("MEDICOES"))}
            medidos = len(cts)
        else:
            medidos = max((_integ_int(x.get("CONTRATOS")) for x in ls), default=0)
        tot = sum(q for sit, q in ({x.get("SITUAC") or "": _integ_int(x.get("CONTRATOS"))
                                    for x in (bc or {}).get("linhas") or []}).items() if sit != "10") \
            if bc and bc.get("ok") else 0
        if not tot:
            nivel, txt = "cinza", "Sem contrato gerado pela integração para medir."
        else:
            nivel = "verde"
            txt = (f"{medidos} de {tot} contrato(s) com medição · {med} medição(ões), {enc} encerrada(s)"
                   + (f", {ped} com pedido de venda" if ped is not None else "") + ".")
        out.append(_integ_ind("crm_medicoes", G, rot, f"{medidos}/{tot}" if tot else None, nivel, txt))

    # 6. Retorno ao CRM (ZA3_STIPA) — ainda não implementado: não pesa
    b = blocos.get("crm_situacao")
    rot = "Retorno ao CRM"
    if not (b and b.get("ok")):
        out.append(_integ_bloco_falhou(b, "crm_retorno", G, rot))
    else:
        st = {}
        for x in b["linhas"]:
            st[x.get("STIPA") or ""] = st.get(x.get("STIPA") or "", 0) + _integ_int(x.get("QTD"))
        if st.get("E"):
            nivel, val = "vermelho", st["E"]
            txt = f"{st['E']} retorno(s) ao CRM com erro."
        elif st.get("S") or st.get("P"):
            nivel, val = ("amarelo" if st.get("A") else "verde"), st.get("S", 0)
            txt = f"{st.get('S', 0)} devolvido(s) ao CRM · {st.get('A', 0)} aguardando."
        else:
            nivel, val = "cinza", None
            txt = ("Retorno ao CRM ainda não implementado (P11): a integração termina ao gerar "
                   "projetos e contrato. O resultado chega só por e-mail (MV_ZMAILPP).")
        out.append(_integ_ind("crm_retorno", G, rot, val, nivel, txt))

    # 7. Prontidão dos cadastros para o CRM (produto ativo com preço vigente)
    b = blocos.get("crm_cad_produtos")
    rot = "Produtos com preço vigente"
    if not (b and b.get("ok")):
        out.append(_integ_bloco_falhou(b, "crm_cad_produtos", G, rot))
    else:
        ls = b["linhas"]
        tot = sum(_integ_int(x.get("ATIVOS")) for x in ls)
        com = sum(_integ_int(x.get("COM_PRECO")) for x in ls)
        if not tot:
            nivel, txt, val = "vermelho", "Nenhum produto ativo nesta base — nada para subir ao CRM.", 0
        else:
            cob = com / tot
            nivel = "verde" if cob >= CRM_COB_VERDE else "amarelo" if cob >= CRM_COB_AMARELO else "vermelho"
            val = f"{round(cob * 100)}%"
            zf = (f" · {sum(_integ_int(x.get('COM_ZFATURA')) for x in ls)} com indicador de faturamento "
                  f"(B1_ZFATURA)") if any("COM_ZFATURA" in x for x in ls) else ""
            txt = (f"{com} de {tot} produto(s) ativo(s) têm preço numa tabela ativa e vigente{zf}. "
                   f"Código sem preço barra a proposta inteira (tudo ou nada).")
        out.append(_integ_ind("crm_cad_produtos", G, rot, val, nivel, txt))

    b = blocos.get("crm_cad_tabelas")
    rot = "Tabelas de preço vigentes"
    if not (b and b.get("ok")):
        out.append(_integ_bloco_falhou(b, "crm_cad_tabelas", G, rot))
    else:
        h = hoje.strftime("%Y%m%d")
        vig = [x for x in b["linhas"] if (x.get("ATIVO") == "1" and (x.get("DE") or "") <= h
                                          and (not (x.get("ATE") or "").strip() or x.get("ATE") >= h))]
        itens = sum(_integ_int(x.get("COM_PRECO")) for x in vig)
        if not vig:
            nivel = "vermelho"
            txt = f"Nenhuma tabela ativa e vigente ({len(b['linhas'])} cadastrada(s))."
        else:
            nivel = "verde" if itens else "amarelo"
            txt = (f"{len(vig)} de {len(b['linhas'])} tabela(s) ativas e vigentes, {itens} item(ns) com preço. "
                   + ("" if itens else "Nenhum item com preço."))
        out.append(_integ_ind("crm_cad_tabelas", G, rot, len(vig), nivel, txt.strip()))

    # 8. Parâmetros
    b = blocos.get("crm_config")
    rot = "Parâmetros da integração"
    if not (b and b.get("ok")):
        out.append(_integ_bloco_falhou(b, "crm_params", G, rot))
    else:
        nivel, avisos = "verde", []
        modo = (par.get("MV_ZCRMMOD") or "").strip()
        if modo and modo != "2":
            nivel = "amarelo"
            avisos.append(f"MV_ZCRMMOD = {modo} (o combinado é 2: o iPaaS envia; 1 é contingência)")
        if not (par.get("MV_ZMAILPP") or "").strip():
            nivel = "amarelo"
            avisos.append("MV_ZMAILPP vazio: o e-mail de erro da geração não sai")
        txt = ("; ".join(avisos) + ".") if avisos else \
              f"MV_ZCRMMOD = {modo or '(padrão 2)'} · e-mails para {par.get('MV_ZMAILPP')}."
        out.append(_integ_ind("crm_params", G, rot, f"{len(par)}/{len(CRM_PARAMS)}", nivel, txt))
    return out


# ── EAI Protheus × Schedule (30/10/2026 — Dígitro) ─────────────────────────
# Caminho de um cadastro que sobe para outro sistema pela Mensagem Única:
# evento no cadastro → adapter da XX4 → fila XX3 → envio pelo canal do adapter
# (3 = iPaaS/PAD.APP, 1 = ESB) → o destino devolve a ResponseMessage → ela
# entra na XX3 e o FWEAIRECE (Schedule) processa → grava o de-para na XXF e a
# mensagem vira Finalizada. Sem o FWEAIRECE rodando a mensagem fica para
# sempre "Entregue" e a XXF fica vazia — foi o diagnóstico da Produção da
# Dígitro em 30/10 (969 entregues, 0 finalizadas, XXF vazia).
# Spec: docs/specs/2026-10-30-integracoes-eai-schedule.md
#
# Tabelas: XX3/XX4/XXE têm o sufixo da empresa (XX3010); XX0, XX1, XX2, XXD,
# XXF e SCHDTSK são do framework e ficam SEM sufixo (TDN: migração das tabelas
# do Schedule e do EAI para o banco). O FWEAICLEAR apaga FISICAMENTE as
# finalizadas — por isso o painel mede o que ficou ABERTO (idade da entregue
# sem retorno, falhas) e o de-para gravado, nunca "% finalizadas".
EAI_PARAMS = ("MV_EAIURL", "MV_EAIURL2", "MV_EAIPORT", "MV_EAIWS", "MV_EAIMETH",
              "MV_EAIUSER", "MV_EAIPASS", "MV_EAICOMP", "MV_EAIXSD", "MV_EAIFLDS",
              "MV_EAISBZ", "MV_EAIESBC", "MV_EAIGPR")
EAI_MASCARA = ("MV_EAIPASS",)                  # senha do ESB: só "(preenchido)"
# XX3_STATUS: a TDN lista as legendas sem o código. A ordem da legenda (0 a 7)
# casa com os dados da Dígitro: 7 com URL e sem tentativa = Entregue; 5 com 4
# tentativas = Não entregue. O código vai sempre junto do rótulo na tela.
EAI_STATUS = {"0": "Aguardando execução", "1": "Executando", "2": "Finalizada", "3": "Falhou",
              "4": "Bloqueado", "5": "Não entregue", "6": "Recusada", "7": "Entregue"}
EAI_ST_FINAL = "2"
EAI_ST_AGUARDA = ("0", "1")
EAI_ST_FALHA = ("3", "5", "6")                 # reenviáveis pelo "tentar novamente"
EAI_ST_ENTREGUE = "7"                          # saiu e espera a ResponseMessage
EAI_CANAL = {"1": "ESB (TOTVS ESB)", "2": "EAI (Web Service)", "3": "EAI · PAD.APP (iPaaS / REST)"}
EAI_METODO = {"1": "Síncrono", "2": "Assíncrono"}
EAI_TENTATIVAS = 4                             # TDN: a partir de 4 só com intervenção
EAI_RET_MIN = 30                               # min sem ResponseMessage = atenção
EAI_RET_HORAS = 24                             # h sem ResponseMessage = crítico
EAI_AGUARDA_MIN, EAI_AGUARDA_HORAS = 15, 2     # parada antes do envio (FWEAISEND)
EAI_SCHED_MIN, EAI_SCHED_HORAS = 15, 2         # FWEAIRECE/SEND sem rodar
EAI_LIMPEZA_DIAS = 2                           # FWEAICLEAR (diário) sem rodar
EAI_ROTINAS = ("FWEAISEND", "FWEAIRECE", "FWEAICLEAR")
# Mensagem única → alias do cadastro (de-para na XXF e contagem do cadastro).
EAI_ALIAS = {"CUSTOMERVENDOR": "SA1", "ITEM": "SB1", "SELLER": "SA3",
             "PAYMENTCONDITION": "SE4", "UNITOFMEASURE": "SAH", "CARRIER": "SA4",
             "STOCKGROUP": "SBM", "PRICELISTHEADERITEM": "DA0", "PRICELIST": "DA0"}
EAI_CADASTROS = ("SA1", "SA2", "SB1", "SA3", "SE4", "SAH", "SA4", "SBM", "DA0", "DA1")
EAI_JANELA = 30                                # dias da fila aberta lidos por dia


def _eai_texto_exprs(col, banco, n=300):
    """Primeiros `n` caracteres de um campo CLOB/texto (XX3_RETURN, XX1_RECORR).
    Diferente do memo do DBAccess (BLOB, _integ_memo_exprs): aqui o Oracle
    guarda CLOB. A última opção é sempre sem o campo."""
    b = (banco or "oracle").lower()
    if b == "mssql":
        return [f"CONVERT(VARCHAR({n}), {col})", None]
    if b == "postgres":
        return [f"SUBSTRING({col}, 1, {n})", None]
    return [f"DBMS_LOB.SUBSTR({col}, {n}, 1)", f"SUBSTR({col}, 1, {n})", None]


def _eai_scripts(sufixo, hoje, desde=None, banco=None):
    """Blocos do grupo EAI × Schedule. Só SELECT, sem ';', datas como literal,
    vazio robusto. Sem concatenar campo (|| no Oracle, + no SQL Server): a
    idade sai do par (dia, menor hora) calculada no Python."""
    s = (sufixo or "010").strip()
    lim = hoje - timedelta(days=EAI_JANELA)
    ini = max(lim, desde) if desde else lim
    jan = f" AND XX3_TRDATA >= '{ini.strftime('%Y%m%d')}'"
    corte = f" AND XX3_TRDATA >= '{desde.strftime('%Y%m%d')}'" if desde else ""
    params = ", ".join(f"'{p}'" for p in EAI_PARAMS)
    masc = ", ".join(f"'{p}'" for p in EAI_MASCARA)
    rotinas = " OR ".join(f"UPPER(X.XX1_ROTINA) LIKE '{r}%'" for r in EAI_ROTINAS)
    aberta = f"XX3_STATUS <> '{EAI_ST_FINAL}'"
    cad = " UNION ALL ".join(
        f"SELECT '{a}' AS ALIAS, COUNT(*) AS QTD FROM {a}{s} WHERE D_E_L_E_T_ = ' '"
        for a in EAI_CADASTROS)
    agend = lambda expr: (
        f"SELECT X.XX1_CODIGO AS CODIGO, RTRIM(X.XX1_ROTINA) AS ROTINA, X.XX1_STATUS AS STATUS, "
        f"RTRIM(X.XX1_ENV) AS AMBIENTE, X.XX1_DATA AS INICIO, RTRIM(X.XX1_HORA) AS HORA, "
        f"X.XX1_ULTDIA AS ULTDIA, RTRIM(X.XX1_ULTHOR) AS ULTHOR, X.XX1_MODULO AS MODULO, "
        f"CASE WHEN {rotinas} THEN 'S' ELSE 'N' END AS EAI"
        + (f", {expr} AS RECORR" if expr else "")
        + " FROM XX1 X WHERE X.D_E_L_E_T_ = ' ' ORDER BY X.XX1_CODIGO")
    # Abertas: as N mais antigas DE CADA mensagem (senão os 821 clientes de um
    # dia escondem o vendedor). ROW_NUMBER roda em Oracle, SQL Server e Postgres.
    pend = lambda expr: (
        f"SELECT * FROM (SELECT RTRIM(XX3_FUNCOD) AS MENSAGEM, XX3_STATUS AS STATUS, XX3_CHANEL AS CANAL, "
        f"XX3_TPTRAN AS TPTRAN, XX3_TENTAT AS TENTATIVAS, XX3_TRDATA AS DIA, RTRIM(XX3_TRHORA) AS HORA, "
        f"XX3_TNDATA AS ULT_TENTATIVA, RTRIM(XX3_TNHORA) AS ULT_TENT_HORA, RTRIM(XX3_EVENT) AS EVENTO, "
        f"RTRIM(XX3_WBSER) AS WEBSERVICE, RTRIM(XX3_UUID) AS UUID, "
        f"CASE WHEN {_integ_preenchido('XX3_URL')} THEN 'S' ELSE 'N' END AS COM_DESTINO"
        + (f", {expr} AS RETORNO" if expr else "")
        + f", ROW_NUMBER() OVER (PARTITION BY XX3_FUNCOD ORDER BY XX3_TRDATA, XX3_TRHORA) AS RN "
        f"FROM XX3{s} WHERE D_E_L_E_T_ = ' ' AND {aberta}{corte}) T "
        f"WHERE T.RN <= {EAI_POR_TIPO_ABERTAS} ORDER BY T.MENSAGEM, T.DIA, T.HORA")
    ultimas = (
        f"SELECT * FROM (SELECT RTRIM(XX3_FUNCOD) AS MENSAGEM, XX3_STATUS AS STATUS, XX3_CHANEL AS CANAL, "
        f"XX3_TPTRAN AS TPTRAN, XX3_TENTAT AS TENTATIVAS, XX3_TRDATA AS DIA, RTRIM(XX3_TRHORA) AS HORA, "
        f"XX3_PRDATA AS PROC_DIA, RTRIM(XX3_PRHORA) AS PROC_HORA, RTRIM(XX3_EVENT) AS EVENTO, "
        f"ROW_NUMBER() OVER (PARTITION BY XX3_FUNCOD ORDER BY XX3_TRDATA DESC, XX3_TRHORA DESC) AS RN "
        f"FROM XX3{s} WHERE D_E_L_E_T_ = ' '{corte}) T "
        f"WHERE T.RN <= {EAI_POR_TIPO_ULTIMAS} ORDER BY T.MENSAGEM, T.DIA DESC, T.HORA DESC")
    return [
        {"id": "eai_config", "rotulo": "EAI — parâmetros (SX6 MV_EAI*)",
         "tabela": f"SX6{s}", "limite": 200,
         "sql": (f"SELECT RTRIM(X6_VAR) AS PARAMETRO, RTRIM(X6_FIL) AS FILIAL, "
                 f"CASE WHEN RTRIM(X6_VAR) IN ({masc}) THEN CASE WHEN "
                 f"{_integ_preenchido('X6_CONTEUD')} THEN '(preenchido)' ELSE '' END "
                 f"ELSE RTRIM(X6_CONTEUD) END AS CONTEUDO FROM SX6{s} "
                 f"WHERE D_E_L_E_T_ = ' ' AND RTRIM(X6_VAR) IN ({params}) "
                 f"ORDER BY X6_VAR, X6_FIL")},
        {"id": "eai_adapters", "rotulo": "EAI — adapters cadastrados (XX4)",
         "tabela": f"XX4{s}", "limite": 300,
         "sql": (f"SELECT RTRIM(XX4_ROTINA) AS ROTINA, RTRIM(XX4_MODEL) AS MENSAGEM, "
                 f"RTRIM(XX4_DESCRI) AS DESCRICAO, XX4_SENDER AS ENVIA, XX4_RECEIV AS RECEBE, "
                 f"XX4_METODO AS METODO, XX4_CHANEL AS CANAL, XX4_UNMESS AS UNICA, "
                 f"RTRIM(XX4_SNDVER) AS VERSAO, RTRIM(XX4_FORMAT) AS FORMATO, "
                 f"RTRIM(XX4_EXPSQL) AS CONDICAO FROM XX4{s} WHERE D_E_L_E_T_ = ' ' "
                 f"ORDER BY XX4_MODEL, XX4_ROTINA")},
        # Retrato da fila inteira por mensagem × status × canal (sem janela:
        # o FWEAICLEAR já apaga as finalizadas; só o corte da base vale).
        {"id": "eai_status", "rotulo": "EAI — fila por mensagem, status e canal (XX3)",
         "tabela": f"XX3{s}", "limite": 500,
         "sql": (f"SELECT RTRIM(XX3_FUNCOD) AS MENSAGEM, XX3_STATUS AS STATUS, XX3_CHANEL AS CANAL, "
                 f"XX3_TPTRAN AS TPTRAN, COUNT(*) AS QTD, MAX(XX3_TENTAT) AS MAX_TENTATIVAS, "
                 f"SUM(CASE WHEN XX3_TENTAT >= {EAI_TENTATIVAS} THEN 1 ELSE 0 END) AS ESGOTADAS, "
                 f"SUM(CASE WHEN {_integ_preenchido('XX3_URL')} THEN 1 ELSE 0 END) AS COM_DESTINO, "
                 f"MIN(XX3_TRDATA) AS MAIS_ANTIGA, MAX(XX3_TRDATA) AS MAIS_RECENTE "
                 f"FROM XX3{s} WHERE D_E_L_E_T_ = ' '{corte} "
                 f"GROUP BY XX3_FUNCOD, XX3_STATUS, XX3_CHANEL, XX3_TPTRAN "
                 f"ORDER BY MENSAGEM, STATUS")},
        # Abertas por dia, com a menor hora: dá a idade exata da mais antiga.
        {"id": "eai_abertas", "rotulo": f"EAI — mensagens abertas por dia ({EAI_JANELA} dias)",
         "tabela": f"XX3{s}", "limite": 3000,
         "sql": (f"SELECT RTRIM(XX3_FUNCOD) AS MENSAGEM, XX3_STATUS AS STATUS, XX3_TRDATA AS DIA, "
                 f"COUNT(*) AS QTD, MIN(XX3_TRHORA) AS PRIMEIRA, MAX(XX3_TENTAT) AS MAX_TENTATIVAS "
                 f"FROM XX3{s} WHERE D_E_L_E_T_ = ' ' AND {aberta}{jan} "
                 f"GROUP BY XX3_FUNCOD, XX3_STATUS, XX3_TRDATA ORDER BY DIA")},
        {"id": "eai_depara", "rotulo": "EAI — de-para gravado (XXF)",
         "tabela": "XXF", "limite": 300,
         "sql": ("SELECT RTRIM(XXF_ALIAS) AS ALIAS, RTRIM(XXF_REFER) AS REFERENCIA, "
                 "RTRIM(XXF_UNMESS) AS MENSAGEM, COUNT(*) AS QTD FROM XXF "
                 "WHERE D_E_L_E_T_ = ' ' GROUP BY XXF_ALIAS, XXF_REFER, XXF_UNMESS ORDER BY ALIAS")},
        {"id": "eai_empresa", "rotulo": "EAI — de-para de empresa/filial (XXD)",
         "tabela": "XXD", "limite": 100,
         "sql": ("SELECT RTRIM(XXD_REFER) AS REFERENCIA, RTRIM(XXD_COMPA) AS EMPRESA_EXT, "
                 "RTRIM(XXD_BRANCH) AS FILIAL_EXT, RTRIM(XXD_EMPPRO) AS EMPRESA, "
                 "RTRIM(XXD_FILPRO) AS FILIAL FROM XXD WHERE D_E_L_E_T_ = ' ' ORDER BY XXD_REFER")},
        {"id": "eai_cadastros", "rotulo": "EAI — tamanho dos cadastros que sobem por Mensagem Única",
         "tabela": f"SA1{s}", "limite": 50, "sql": cad},
        {"id": "eai_agendamentos", "rotulo": "Schedule — agendamentos (XX1)",
         "tabela": "XX1", "limite": 500,
         "sqls": [agend(e) for e in _eai_texto_exprs("X.XX1_RECORR", banco, 160)]},
        {"id": "eai_agend_empfil", "rotulo": "Schedule — empresa/filial dos agendamentos (XX2)",
         "tabela": "XX2", "limite": 2000,
         "sql": ("SELECT XX2_AGEND AS CODIGO, RTRIM(XX2_EMPFIL) AS EMPFIL FROM XX2 "
                 "WHERE D_E_L_E_T_ = ' ' ORDER BY XX2_AGEND, XX2_EMPFIL")},
        {"id": "eai_tarefas", "rotulo": "Schedule — tarefas geradas (SCHDTSK)",
         "tabela": "SCHDTSK", "limite": 1000,
         "sql": ("SELECT TSK_CODIGO AS CODIGO, RTRIM(TSK_ROTINA) AS ROTINA, TSK_STATUS AS STATUS, "
                 "COUNT(*) AS QTD, MIN(TSK_DIA) AS PRIMEIRA, MAX(TSK_DIA) AS ULTIMA, "
                 "MAX(TSK_TENTAT) AS MAX_TENTATIVAS FROM SCHDTSK WHERE D_E_L_E_T_ = ' ' "
                 "GROUP BY TSK_CODIGO, TSK_ROTINA, TSK_STATUS ORDER BY TSK_CODIGO, TSK_STATUS")},
        {"id": "eai_agents", "rotulo": "Schedule — agents (XX0)",
         "tabela": "XX0", "limite": 100,
         "sql": ("SELECT XX0_CODIGO AS CODIGO, RTRIM(XX0_DESCR) AS DESCRICAO, RTRIM(XX0_IP) AS IP, "
                 "XX0_PORTA AS PORTA, RTRIM(XX0_ENV) AS AMBIENTE, XX0_EMP AS EMPRESA, "
                 "XX0_THREAD AS THREADS, XX0_STATUS AS STATUS, XX0_ULTDIA AS ULTDIA, "
                 "RTRIM(XX0_ULTHOR) AS ULTHOR FROM XX0 WHERE D_E_L_E_T_ = ' ' ORDER BY XX0_CODIGO")},
        # ── detalhe ────────────────────────────────────────────────────────
        # Nunca XX3_URL nem XX3_TRANS: a URL do iPaaS leva a api-key em texto
        # claro e o TRANS é a mensagem inteira. Só "tem destino" (S/N).
        {"id": "eai_pendentes_lista",
         "rotulo": f"EAI — abertas mais antigas, {EAI_POR_TIPO_ABERTAS} por mensagem (XX3)",
         "tabela": f"XX3{s}", "limite": 600, "detalhe": True,
         "sqls": [pend(e) for e in _eai_texto_exprs("XX3_RETURN", banco, 300)]},
        {"id": "eai_ultimas_lista",
         "rotulo": f"EAI — últimas {EAI_POR_TIPO_ULTIMAS} mensagens de cada tipo (XX3)",
         "tabela": f"XX3{s}", "limite": 400, "detalhe": True, "sql": ultimas},
    ]


def _eai_idade_min(dia, hora, agora):
    """Minutos desde (AAAAMMDD, HH:MM[:SS]). Mesmo relógio da ZA3."""
    return _crm_idade_min(dia, hora, agora)


def _eai_fmt_idade(minutos):
    if minutos is None:
        return "—"
    if minutos < 60:
        return f"{minutos} min"
    if minutos < 1440:
        return f"{minutos // 60} h {minutos % 60} min"
    return f"{minutos // 1440} d {(minutos % 1440) // 60} h"


def _eai_mais_antiga(linhas, status, agora, hoje):
    """(qtd, idade em min da mais antiga) das linhas de eai_abertas nos status."""
    ls = [x for x in linhas if (x.get("STATUS") or "") in status]
    n = sum(_integ_int(x.get("QTD")) for x in ls)
    idades = [i for i in (_eai_idade_min(x.get("DIA"), x.get("PRIMEIRA"), agora) for x in ls)
              if i is not None]
    if not idades and ls:
        idades = [(hoje - d).days * 1440 for d in (_integ_data(x.get("DIA")) for x in ls) if d]
    return n, (max(idades) if idades else None)


def _eai_ult_exec(ag, agora):
    """Minutos desde a última execução de um agendamento (XX1_ULTDIA/ULTHOR)."""
    if not _integ_data(ag.get("ULTDIA")):
        return None
    return _eai_idade_min(ag.get("ULTDIA"), ag.get("ULTHOR") or "00:00", agora)


# Tipos de informação (como o consultor e o cliente falam): cada tipo junta o
# cadastro, os adapters que o enviam, as mensagens da XX3 e o de-para da XXF.
# CUSTOMERVENDOR é UMA mensagem para cliente (CRMA980/MATA030) e fornecedor
# (MATA020): a XX3 não diz qual dos dois sem abrir o XX3_TRANS (não lido), então
# a mensagem vai para o tipo cujo adapter envia; se os dois enviam, ela aparece
# nos dois marcada como compartilhada. A XXF separa pelo alias (SA1 × SA2).
EAI_TIPOS = (
    ("clientes", "Clientes", "SA1", ("CUSTOMERVENDOR",), ("CRMA980", "MATA030")),
    ("fornecedores", "Fornecedores", "SA2", ("CUSTOMERVENDOR",), ("MATA020",)),
    ("produtos", "Produtos", "SB1", ("ITEM",), ("MATA010",)),
    ("grupos", "Grupos de produto", "SBM", ("STOCKGROUP",), ("MATA035",)),
    ("tabelas", "Tabelas de preço", "DA0", ("PRICELISTHEADERITEM", "PRICELIST"), ("OMSA010",)),
    ("vendedores", "Vendedores", "SA3", ("SELLER",), ("MATA040",)),
    ("condicoes", "Condições de pagamento", "SE4", ("PAYMENTCONDITION",), ("MATA360",)),
    ("unidades", "Unidades de medida", "SAH", ("UNITOFMEASURE",), ("QIEA030",)),
    ("transportadoras", "Transportadoras", "SA4", ("CARRIER",), ("MATA050",)),
    ("filiais", "Filiais", "SM0", ("BRANCH",), ("APCFG230",)),
)
EAI_POR_TIPO_ABERTAS = 30          # abertas mais antigas lidas por mensagem
EAI_POR_TIPO_ULTIMAS = 10          # últimas mensagens lidas por mensagem


def _eai_por_tipo(blocos, hoje, agora=None):
    """Resumo por tipo de informação, montado dos blocos já lidos (função pura).
    Uma linha por tipo, sempre na ordem de EAI_TIPOS, com o nível do tipo."""
    ok = lambda k: (blocos.get(k) or {}).get("ok")
    lin = lambda k: (blocos.get(k) or {}).get("linhas") or [] if ok(k) else []
    adapters = lin("eai_adapters")
    st = lin("eai_status")
    ab = lin("eai_abertas")
    cad = {(x.get("ALIAS") or "").upper(): _integ_int(x.get("QTD")) for x in lin("eai_cadastros")}
    dp = {}
    for x in lin("eai_depara"):
        a = (x.get("ALIAS") or "").upper()
        dp[a] = dp.get(a, 0) + _integ_int(x.get("QTD"))
    # Quem envia cada mensagem: tipos com adapter ENVIA = 1
    envia_por_msg = {}
    for chave, _r, _a, msgs, rotinas in EAI_TIPOS:
        if any((a.get("ROTINA") or "").upper() in rotinas and a.get("ENVIA") == "1" for a in adapters):
            for m in msgs:
                envia_por_msg.setdefault(m, set()).add(chave)
    out = []
    for chave, rot, alias, msgs, rotinas in EAI_TIPOS:
        ads = [a for a in adapters if (a.get("ROTINA") or "").upper() in rotinas]
        envia = any(a.get("ENVIA") == "1" for a in ads)
        meus = [m for m in msgs if chave in envia_por_msg.get(m, set())]
        compart = [m for m in meus if len(envia_por_msg.get(m, ())) > 1]
        ls = [x for x in st if (x.get("MENSAGEM") or "").upper() in meus and (x.get("TPTRAN") or "1") == "1"]
        por_st = {}
        for x in ls:
            k = x.get("STATUS") or ""
            por_st[k] = por_st.get(k, 0) + _integ_int(x.get("QTD"))
        total = sum(por_st.values())
        falhas = sum(por_st.get(s, 0) for s in EAI_ST_FALHA)
        esgot = sum(_integ_int(x.get("ESGOTADAS")) for x in ls if (x.get("STATUS") or "") in EAI_ST_FALHA)
        entreg = por_st.get(EAI_ST_ENTREGUE, 0)
        aguard = sum(por_st.get(s, 0) for s in EAI_ST_AGUARDA)
        final = por_st.get(EAI_ST_FINAL, 0)
        recentes = [d for d in (_integ_data(x.get("MAIS_RECENTE")) for x in ls) if d]
        abm = [x for x in ab if (x.get("MENSAGEM") or "").upper() in meus]
        _n, idade_ent = _eai_mais_antiga(abm, (EAI_ST_ENTREGUE,), agora, hoje)
        _n, idade_ab = _eai_mais_antiga(abm, tuple(EAI_STATUS) , agora, hoje)
        reg = cad.get(alias)
        itens = cad.get("DA1") if chave == "tabelas" else None
        depara = dp.get(alias, 0) if ok("eai_depara") else None
        # Nível do tipo: a mesma régua dos cartões, aplicada só a ele.
        if not ok("eai_adapters") or not ok("eai_status"):
            nivel, txt = "cinza", "Adapters ou fila do EAI não lidos nesta coleta."
        elif not ads:
            nivel = "cinza"
            txt = (f"Sem adapter cadastrado ({' / '.join(rotinas)}): este tipo não sobe por Mensagem Única"
                   + (f" — {reg} registro(s) no {alias} ficam só no Protheus." if reg else "."))
        elif not envia:
            nivel, txt = "cinza", f"Adapter {', '.join(a.get('ROTINA') for a in ads)} cadastrado sem envio (só recebe ou desligado)."
        elif reg and not total and not depara:
            nivel = "vermelho"
            txt = (f"{reg} registro(s) no {alias}" + (f" ({itens} item(ns) na DA1)" if itens else "")
                   + " e nenhuma mensagem nem de-para: a carga foi feita por fora do evento do cadastro.")
        elif falhas:
            nivel = "vermelho" if esgot else "amarelo"
            txt = f"{falhas} com falha" + (f", {esgot} com {EAI_TENTATIVAS}+ tentativas (só pelo “tentar novamente”)" if esgot else "") + "."
        elif entreg and (idade_ent or 0) >= EAI_RET_HORAS * 60:
            nivel, txt = "vermelho", f"{entreg} entregue(s) sem retorno; a mais antiga há {_eai_fmt_idade(idade_ent)}."
        elif entreg and (idade_ent or 0) >= EAI_RET_MIN:
            nivel, txt = "amarelo", f"{entreg} entregue(s) esperando o retorno há {_eai_fmt_idade(idade_ent)}."
        elif aguard:
            nivel, txt = "amarelo", f"{aguard} aguardando envio."
        elif depara == 0 and total:
            nivel, txt = "amarelo", "Mensagens sem de-para gravado na XXF."
        elif not reg and not total:
            nivel, txt = "cinza", f"Cadastro {alias} vazio e nada na fila."
        else:
            nivel, txt = "verde", "Enviado e com retorno processado." if depara else "Sem pendência na fila."
        if compart:
            txt += f" Mensagem {', '.join(compart)} compartilhada com outro tipo (a fila não separa cliente de fornecedor)."
        out.append({
            "TIPO": chave, "ROTULO": rot, "ALIAS": alias, "MENSAGENS": ", ".join(msgs),
            "ROTINAS": ", ".join(rotinas), "TEM_ADAPTER": "S" if ads else "N", "ENVIA": "S" if envia else "N",
            "CANAL": ", ".join(sorted({a.get("CANAL") or "" for a in ads if a.get("ENVIA") == "1"})),
            "CONDICAO": "; ".join(a.get("CONDICAO") for a in ads if a.get("CONDICAO")),
            "REGISTROS": reg, "ITENS": itens, "FILA": total, "AGUARDANDO": aguard, "FALHAS": falhas,
            "ESGOTADAS": esgot, "ENTREGUES": entreg, "FINALIZADAS": final, "DEPARA": depara,
            "IDADE_ENTREGUE_MIN": idade_ent, "IDADE_ABERTA_MIN": idade_ab,
            "ULTIMA": max(recentes).strftime("%Y%m%d") if recentes else None,
            "STATUS": por_st, "COMPARTILHADA": compart, "NIVEL": nivel, "TEXTO": txt})
    return out


def _eai_anota_tipos(blocos, hoje, agora=None):
    """Grava o resumo por tipo junto da coleta (bloco eai_por_tipo)."""
    if not any(k.startswith("eai_") for k in blocos):
        return
    blocos["eai_por_tipo"] = {"rotulo": "EAI — por tipo de informação", "tabela": "XX3/XX4/XXF",
                              "ok": True, "linhas": _eai_por_tipo(blocos, hoje, agora)}


def _eai_indicadores(blocos, hoje, agora=None):
    """Indicadores do grupo EAI × Schedule. Cinza = sem dado, não piora."""
    out, G = [], "eai"
    par = _integ_params(blocos, "eai_config")
    ad_b = blocos.get("eai_adapters")
    adapters = (ad_b or {}).get("linhas") or [] if ad_b and ad_b.get("ok") else []
    envia = [a for a in adapters if (a.get("ENVIA") or "") == "1"]
    st_b = blocos.get("eai_status")
    st = st_b["linhas"] if st_b and st_b.get("ok") else None
    ab_b = blocos.get("eai_abertas")
    ab = ab_b["linhas"] if ab_b and ab_b.get("ok") else None
    ag_b = blocos.get("eai_agendamentos")
    ags = ag_b["linhas"] if ag_b and ag_b.get("ok") else None

    # 1. Entregues sem a ResponseMessage (o retorno que finaliza e grava a XXF)
    rot = "Entregues sem retorno"
    if ab is None:
        out.append(_integ_bloco_falhou(ab_b, "eai_sem_retorno", G, rot))
    else:
        n, idade = _eai_mais_antiga(ab, (EAI_ST_ENTREGUE,), agora, hoje)
        if not n:
            nivel, txt = "verde", "Nenhuma mensagem entregue esperando a resposta do destino."
        else:
            nivel = ("vermelho" if (idade or 0) >= EAI_RET_HORAS * 60 else
                     "amarelo" if (idade or 0) >= EAI_RET_MIN else "verde")
            por = {}
            for x in ab:
                if x.get("STATUS") == EAI_ST_ENTREGUE:
                    por[x.get("MENSAGEM")] = por.get(x.get("MENSAGEM"), 0) + _integ_int(x.get("QTD"))
            top = " · ".join(f"{k} {v}" for k, v in sorted(por.items(), key=lambda kv: -kv[1])[:4])
            txt = (f"A mais antiga espera há {_eai_fmt_idade(idade)}. Sem a ResponseMessage processada "
                   f"(FWEAIRECE) a mensagem não finaliza e o de-para não vai para a XXF. {top}.")
        out.append(_integ_ind("eai_sem_retorno", G, rot, n, nivel, txt))

    # 2. Falhas (Falhou, Não entregue, Recusada) — 4 tentativas = só com intervenção
    rot = "Mensagens com falha"
    if st is None:
        out.append(_integ_bloco_falhou(st_b, "eai_falhas", G, rot))
    else:
        fl = [x for x in st if (x.get("STATUS") or "") in EAI_ST_FALHA]
        n = sum(_integ_int(x.get("QTD")) for x in fl)
        esg = sum(_integ_int(x.get("ESGOTADAS")) for x in fl)
        if not n:
            nivel, txt = "verde", "Nenhuma mensagem com falha na fila."
        else:
            dias = [d for d in (_integ_data(x.get("MAIS_ANTIGA")) for x in fl) if d]
            antiga = min(dias) if dias else hoje
            nivel = "vermelho" if (hoje - antiga).days >= 1 or esg else "amarelo"
            por = " · ".join(f"{x.get('MENSAGEM')} {_integ_int(x.get('QTD'))} "
                             f"({EAI_STATUS.get(x.get('STATUS'), x.get('STATUS'))})" for x in fl[:5])
            txt = (f"{esg} com {EAI_TENTATIVAS} tentativas ou mais: só voltam pelo “tentar novamente” "
                   f"no monitor do EAI (SIGACFG › Schedule › EAI). Mais antiga de {_integ_ddmm(antiga)}. {por}.")
        out.append(_integ_ind("eai_falhas", G, rot, n, nivel, txt))

    # 3. Aguardando envio (o FWEAISEND / o envio na hora não levou a mensagem)
    rot = "Aguardando envio"
    if ab is None:
        out.append(_integ_bloco_falhou(ab_b, "eai_aguardando", G, rot))
    else:
        n, idade = _eai_mais_antiga(ab, EAI_ST_AGUARDA, agora, hoje)
        if not n:
            nivel, txt = "verde", "Nada parado antes do envio."
        else:
            nivel = ("vermelho" if (idade or 0) >= EAI_AGUARDA_HORAS * 60 else
                     "amarelo" if (idade or 0) >= EAI_AGUARDA_MIN else "verde")
            txt = (f"A mais antiga está parada há {_eai_fmt_idade(idade)}. "
                   + ("Confira se o FWEAISEND está rodando no Schedule." if nivel != "verde" else ""))
        out.append(_integ_ind("eai_aguardando", G, rot, n, nivel, txt.strip()))

    # 4. Mensagem que saiu por canal diferente do adapter (ex.: SELLER no ESB)
    rot = "Canal diferente do adapter"
    if st is None or not (ad_b and ad_b.get("ok")):
        out.append(_integ_bloco_falhou(st_b if st is None else ad_b, "eai_canal", G, rot))
    else:
        canais = {}
        for a in envia:
            canais.setdefault((a.get("MENSAGEM") or "").upper(), set()).add(a.get("CANAL") or "")
        fora = [x for x in st if (x.get("STATUS") or "") != EAI_ST_FINAL
                and (x.get("MENSAGEM") or "").upper() in canais
                and (x.get("CANAL") or "") not in canais[(x.get("MENSAGEM") or "").upper()]]
        n = sum(_integ_int(x.get("QTD")) for x in fora)
        if not n:
            nivel, txt = "verde", "Todas as mensagens abertas saíram pelo canal cadastrado no adapter."
        else:
            nivel = "amarelo"
            txt = (" · ".join(f"{x.get('MENSAGEM')} {_integ_int(x.get('QTD'))} no canal "
                              f"{EAI_CANAL.get(x.get('CANAL'), x.get('CANAL'))}" for x in fora[:4])
                   + ". Confira MV_EAIPORT/MV_EAIURL e as rotas do adapter; trate as mensagens no monitor.")
        out.append(_integ_ind("eai_canal", G, rot, n, nivel, txt))

    # 5. De-para gravado (XXF) para o que foi enviado
    rot = "De-para (XXF)"
    dp_b = blocos.get("eai_depara")
    if not (dp_b and dp_b.get("ok")) or st is None:
        out.append(_integ_bloco_falhou(dp_b if not (dp_b and dp_b.get("ok")) else st_b, "eai_depara", G, rot))
    else:
        tot = sum(_integ_int(x.get("QTD")) for x in dp_b["linhas"])
        com = {(x.get("ALIAS") or "").upper() for x in dp_b["linhas"] if _integ_int(x.get("QTD"))}
        enviados = sorted({(x.get("MENSAGEM") or "").upper() for x in st
                           if (x.get("TPTRAN") or "1") == "1" and _integ_int(x.get("QTD"))})
        esperam = [m for m in enviados if EAI_ALIAS.get(m)]
        sem = [m for m in esperam if EAI_ALIAS[m] not in com]
        if not esperam:
            nivel = "cinza"
            txt = f"Nenhuma mensagem de cadastro enviada para comparar. {tot} registro(s) na XXF."
        elif not tot:
            nivel = "vermelho"
            txt = (f"XXF vazia com {len(esperam)} mensagem(ns) de cadastro enviada(s) "
                   f"({', '.join(esperam)}). O de-para nasce no processamento do retorno: sem ele "
                   f"não há ID do outro sistema para o Protheus (ex.: vendedor do CRM).")
        elif sem:
            nivel = "amarelo"
            txt = f"{tot} registro(s) na XXF; sem de-para: {', '.join(f'{m} ({EAI_ALIAS[m]})' for m in sem)}."
        else:
            nivel, txt = "verde", f"{tot} registro(s) de de-para cobrindo {', '.join(sorted(com))}."
        out.append(_integ_ind("eai_depara", G, rot, tot, nivel, txt))

    # 6. Cadastro com adapter de envio e nenhuma mensagem (carga fora do EAI)
    rot = "Cadastros sem envio"
    cd_b = blocos.get("eai_cadastros")
    if not (cd_b and cd_b.get("ok")) or st is None or not (ad_b and ad_b.get("ok")):
        falho = next((b for b in (cd_b, st_b, ad_b) if not (b and b.get("ok"))), None)
        out.append(_integ_bloco_falhou(falho, "eai_cobertura", G, rot))
    else:
        qtd = {(x.get("ALIAS") or "").upper(): _integ_int(x.get("QTD")) for x in cd_b["linhas"]}
        msgs = {}
        for x in st:
            if (x.get("TPTRAN") or "1") == "1":
                m = (x.get("MENSAGEM") or "").upper()
                msgs[m] = msgs.get(m, 0) + _integ_int(x.get("QTD"))
        # O FWEAICLEAR apaga as finalizadas: cadastro já integrado some da XX3,
        # mas deixa o de-para na XXF. Sem mensagem E sem de-para = nunca subiu.
        dp = blocos.get("eai_depara")
        com_dp = {(x.get("ALIAS") or "").upper() for x in (dp or {}).get("linhas") or []
                  if _integ_int(x.get("QTD"))} if dp and dp.get("ok") else set()
        faltam = []
        for a in envia:
            m = (a.get("MENSAGEM") or "").upper()
            al = EAI_ALIAS.get(m)
            if al and qtd.get(al) and not msgs.get(m) and al not in com_dp:
                faltam.append(f"{m} ({al}: {qtd[al]} registro(s), 0 mensagem)")
        if not envia:
            nivel, txt = "cinza", "Nenhum adapter de envio cadastrado na XX4."
        elif faltam:
            nivel = "vermelho"
            txt = ("Adapter de envio ativo e cadastro preenchido sem nenhuma mensagem na fila: "
                   + "; ".join(faltam) + ". Carga por banco, MILE ou Datasul não dispara o evento — "
                   "reprocesse pelo outro sistema ou altere o cadastro.")
        else:
            nivel = "verde"
            txt = f"Todo cadastro com adapter de envio ({len(envia)}) tem mensagem na fila."
        out.append(_integ_ind("eai_cobertura", G, rot, len(faltam), nivel, txt))

    # 7. Jobs do EAI no Schedule (FWEAIRECE, FWEAISEND, FWEAICLEAR)
    rot = "Jobs do EAI no Schedule"
    if ags is None:
        out.append(_integ_bloco_falhou(ag_b, "eai_jobs", G, rot))
    else:
        assinc = any((a.get("METODO") or "") == "2" for a in adapters)
        achou = {r: [a for a in ags if (a.get("ROTINA") or "").upper().startswith(r)] for r in EAI_ROTINAS}
        nivel, avisos, val = "verde", [], 0
        for r in ("FWEAIRECE", "FWEAISEND"):
            lst = achou[r]
            idades = [i for i in (_eai_ult_exec(a, agora) for a in lst) if i is not None]
            ult = min(idades) if idades else None
            if not lst:
                if assinc:
                    avisos.append(f"{r} não agendado")
                    nivel = "vermelho"
            elif ult is None:
                avisos.append(f"{r} agendado ({', '.join(a.get('CODIGO') or '' for a in lst)}) e nunca executou")
                nivel = "vermelho"
            elif ult >= EAI_SCHED_HORAS * 60:
                avisos.append(f"{r} sem rodar há {_eai_fmt_idade(ult)}")
                nivel = "vermelho"
            elif ult >= EAI_SCHED_MIN:
                avisos.append(f"{r} sem rodar há {_eai_fmt_idade(ult)}")
                nivel = "amarelo" if nivel == "verde" else nivel
            else:
                val += 1
        lst = achou["FWEAICLEAR"]
        idades = [i for i in (_eai_ult_exec(a, agora) for a in lst) if i is not None]
        if not lst:
            avisos.append("FWEAICLEAR não agendado (a XX3 cresce sem limpeza)")
            nivel = "amarelo" if nivel == "verde" else nivel
        elif not idades or min(idades) >= EAI_LIMPEZA_DIAS * 1440:
            avisos.append("FWEAICLEAR sem rodar há " + (_eai_fmt_idade(min(idades)) if idades else "sempre"))
            nivel = "amarelo" if nivel == "verde" else nivel
        txt = ("; ".join(avisos) + ". Agendamento “sempre ativo” não se altera: exclua e recrie com "
               "intervalo, na porta do Smart Schedule." if nivel == "vermelho" else
               "; ".join(avisos) + "." if avisos else
               "FWEAIRECE e FWEAISEND rodando; FWEAICLEAR em dia.")
        out.append(_integ_ind("eai_jobs", G, rot, f"{val}/2", nivel, txt))

    # 8. Agendamentos que nunca rodaram (qualquer rotina)
    rot = "Agendamentos parados"
    if ags is None:
        out.append(_integ_bloco_falhou(ag_b, "eai_agendamentos", G, rot))
    else:
        h = hoje.strftime("%Y%m%d")
        parados = [a for a in ags if not _integ_data(a.get("ULTDIA"))
                   and (a.get("INICIO") or "99999999") < h]
        tk_b = blocos.get("eai_tarefas")
        tarefas = sum(_integ_int(x.get("QTD")) for x in (tk_b or {}).get("linhas") or []) \
            if tk_b and tk_b.get("ok") else None
        if not ags:
            nivel, txt = "cinza", "Nenhum agendamento na XX1 desta base."
        elif parados:
            nivel = "vermelho"
            txt = (f"{len(parados)} de {len(ags)} agendamento(s) com início no passado e nenhuma execução: "
                   + ", ".join(f"{a.get('CODIGO')} {a.get('ROTINA')}" for a in parados[:5]) + ".")
        else:
            nivel = "verde"
            txt = f"Os {len(ags)} agendamento(s) já executaram ao menos uma vez."
        if tarefas is not None:
            txt += f" {tarefas} tarefa(s) na SCHDTSK."
        out.append(_integ_ind("eai_agendamentos", G, rot, len(parados), nivel, txt))

    # 9. Parâmetros coerentes com os canais em uso
    rot = "Parâmetros do EAI"
    b = blocos.get("eai_config")
    if not (b and b.get("ok")):
        out.append(_integ_bloco_falhou(b, "eai_params", G, rot))
    else:
        canais = {a.get("CANAL") or "" for a in envia}
        url = (par.get("MV_EAIURL") or "").strip()
        porta = (par.get("MV_EAIPORT") or "").strip()
        nivel, avisos = "verde", []
        if "1" in canais and not url:
            nivel = "vermelho"
            avisos.append("adapter de envio no canal 1 (ESB) com MV_EAIURL vazio: a mensagem não tem destino")
        if porta and "1" not in canais:
            nivel = "amarelo" if nivel == "verde" else nivel
            avisos.append(f"MV_EAIPORT = {porta} sem adapter de envio no canal ESB: mensagem que cair "
                          f"no canal 1 falha")
        txt = ("; ".join(avisos) + ".") if avisos else \
            f"Canais em uso: {', '.join(EAI_CANAL.get(c, c) for c in sorted(canais)) or 'nenhum'}."
        out.append(_integ_ind("eai_params", G, rot, f"{len(par)}/{len(EAI_PARAMS)}", nivel, txt))
    return out


# ── Compras × Transmite × Contas a Pagar (15/11/2026) ─────────────────────
# Monitor pós-implantação de UMA unidade: o fluxo esperado é pedido liberado
# (SC7 + alçada SCR) → XML no Transmite → Monitor do Importador (SDS) →
# documento de entrada com pedido (SF1/SD1) → título no contas a pagar (SE2).
# Tudo que sai desse caminho vira cartão: pedido parado na aprovação, nota
# lançada fora do Importador, nota sem pedido, pré-nota esquecida, nota sem
# título, XML parado no Monitor e título lançado direto no Financeiro.
# Spec: docs/specs/2026-11-15-integracoes-compras.md
#
# A filial NÃO é parâmetro de tela: é a unidade que entrou em produção, fixada
# por cliente (Cresol: virada da 010000 em 26/10/2026 — Wizard do COMXCOL
# configurado para a empresa 010000, OS de 26/10 do Murilo; ordem das ondas
# definida pela Débora em 22/10). Próxima onda = trocar aqui.
# Filtro por prefixo (LIKE '010000%'): casa com o campo filial de qualquer
# tamanho, sem RTRIM na coluna (o índice continua valendo).
COM_IMPLANTACAO = {
    "TFCTQI00": {"filiais": ("010000",), "inicio": "2026-10-26"},
}
COM_JANELA = 120                   # dias de SF1/SE2 lidos (limitado pelo início da unidade)
COM_APROV_DIAS = 5                 # pedido aguardando aprovação há mais de N dias = crítico
COM_PRENOTA_DIAS = 3               # pré-nota sem classificar há mais de N dias = atenção
COM_SCR_PENDENTE = "02"            # CR_STATUS: aguardando liberação do aprovador
COM_ORIGEM_DOC = "MATA10"          # E2_ORIGEM dos títulos do Documento de Entrada (MATA100/103)
COM_CLASSES = {"DOC_TRANSMITE": "Documento · Transmite", "DOC_MANUAL": "Documento · manual",
               "DOC_IMPOSTOS": "Impostos do documento", "FINANCEIRO": "Lançado no Financeiro"}
COM_APROVACAO = {"B": "Aguardando aprovação", "R": "Rejeitado", "L": "Liberado"}


def _com_cfg(customer, params=None):
    """Filiais e início da unidade implantada. integ_params.com_filiais /
    com_inicio sobrepõem a tabela (uso interno, sem tela)."""
    base = dict(COM_IMPLANTACAO.get((customer or "").strip().upper(), {}))
    p = params or {}
    fil = p.get("com_filiais") or base.get("filiais") or ()
    if isinstance(fil, str):
        fil = [x for x in re.split(r"[\s,;]+", fil) if x]
    fil = tuple(f for f in (str(x).strip() for x in fil) if re.fullmatch(r"[0-9A-Za-z]{1,12}", f))
    ini = _integ_desde(p.get("com_inicio") or base.get("inicio"))
    return {"filiais": fil, "inicio": ini}


def _com_fil(col, filiais):
    """Condição de filial por prefixo. Sem filial definida = nada (1 = 0):
    o grupo nunca lê a base inteira por engano."""
    if not filiais:
        return "1 = 0"
    return "(" + " OR ".join(f"{col} LIKE '{f}%'" for f in filiais) + ")"


def _com_num(v):
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return 0.0


def _com_brl(v):
    s = f"{_com_num(v):,.2f}"
    return "R$ " + s.replace(",", "X").replace(".", ",").replace("X", ".")


def _com_scripts(sufixo, hoje, desde=None, banco=None, customer=None, params=None):
    """Blocos do grupo Compras. Só SELECT, sem ';', datas como literal, vazio
    robusto, sem concatenação. Variantes: campo que não existir na release
    (C7_QTDACLA, E2_FILORIG, DS_EMISSA, SAK) cai para a próxima forma."""
    s = (sufixo or "010").strip()
    cfg = _com_cfg(customer, params)
    fil = cfg["filiais"]
    ini = hoje - timedelta(days=COM_JANELA)
    for d in (cfg["inicio"], desde):
        if d and d > ini:
            ini = d
    d_ini, d_hoje = ini.strftime("%Y%m%d"), hoje.strftime("%Y%m%d")
    d_aprov = (hoje - timedelta(days=COM_APROV_DIAS)).strftime("%Y%m%d")
    d_inicio = (cfg["inicio"] or ini).strftime("%Y%m%d")
    vz, pr = _integ_vazio, _integ_preenchido
    rot_fil = ", ".join(fil) or "(sem filial definida)"

    # Pedidos de compra em aberto: saldo, não eliminado por resíduo, não encerrado.
    pc_onde = (f"FROM SC7{s} C7 WHERE C7.D_E_L_E_T_ = ' ' "
               f"AND ({_com_fil('C7.C7_FILIAL', fil)} OR {_com_fil('C7.C7_FILENT', fil)}) "
               f"AND {vz('C7.C7_RESIDUO')} AND {vz('C7.C7_ENCER')} AND C7.C7_QUJE < C7.C7_QUANT")
    pc_res = lambda acla: (
        "SELECT C7.C7_CONAPRO AS APROVACAO, COUNT(*) AS ITENS, COUNT(DISTINCT C7.C7_NUM) AS PEDIDOS, "
        "SUM((C7.C7_QUANT - C7.C7_QUJE) * C7.C7_PRECO) AS SALDO, MIN(C7.C7_EMISSAO) AS MAIS_ANTIGO, "
        f"COUNT(DISTINCT CASE WHEN C7.C7_EMISSAO <= '{d_aprov}' THEN C7.C7_NUM END) AS PEDIDOS_ANTIGOS, "
        f"SUM(CASE WHEN C7.C7_DATPRF < '{d_hoje}' THEN 1 ELSE 0 END) AS ENTREGA_VENCIDA, "
        "SUM(CASE WHEN C7.C7_QUJE > 0 THEN 1 ELSE 0 END) AS PARCIAIS, "
        + (f"SUM(CASE WHEN C7.C7_QTDACLA > 0 THEN 1 ELSE 0 END) AS EM_PRENOTA, " if acla else "0 AS EM_PRENOTA, ")
        + f"SUM(CASE WHEN C7.C7_EMISSAO < '{d_inicio}' THEN 1 ELSE 0 END) AS ANTES_INICIO "
        + pc_onde + " GROUP BY C7.C7_CONAPRO")
    fornec = lambda cod, loja: (f"(SELECT MAX(A2.A2_NOME) FROM SA2{s} A2 WHERE A2.D_E_L_E_T_ = ' ' "
                                f"AND A2.A2_COD = {cod} AND A2.A2_LOJA = {loja})")
    pc_lista = lambda acla: (
        "SELECT C7.C7_FILIAL AS FILIAL, C7.C7_NUM AS PEDIDO, C7.C7_ITEM AS ITEM, C7.C7_EMISSAO AS EMISSAO, "
        "C7.C7_DATPRF AS ENTREGA, C7.C7_FORNECE AS FORNECEDOR, C7.C7_LOJA AS LOJA, "
        f"{fornec('C7.C7_FORNECE', 'C7.C7_LOJA')} AS NOME, RTRIM(C7.C7_PRODUTO) AS PRODUTO, "
        "RTRIM(C7.C7_DESCRI) AS DESCRICAO, C7.C7_QUANT AS QUANT, C7.C7_QUJE AS QUJE, "
        + ("C7.C7_QTDACLA AS EM_PRENOTA, " if acla else "0 AS EM_PRENOTA, ")
        + "(C7.C7_QUANT - C7.C7_QUJE) * C7.C7_PRECO AS SALDO, C7.C7_CONAPRO AS APROVACAO, "
        "RTRIM(C7.C7_NUMSC) AS SC, RTRIM(C7.C7_CC) AS CC "
        + pc_onde + " ORDER BY C7.C7_EMISSAO, C7.C7_NUM, C7.C7_ITEM")
    aprov = lambda sak: (
        "SELECT CR.CR_FILIAL AS FILIAL, RTRIM(CR.CR_NUM) AS PEDIDO, CR.CR_TIPO AS TIPO, CR.CR_NIVEL AS NIVEL, "
        "CR.CR_APROV AS APROVADOR, "
        + (f"(SELECT MAX(AK.AK_NOME) FROM SAK{s} AK WHERE AK.D_E_L_E_T_ = ' ' AND AK.AK_COD = CR.CR_APROV) AS NOME, "
           if sak else "")
        + f"CR.CR_EMISSAO AS EMISSAO, CR.CR_TOTAL AS VALOR FROM SCR{s} CR WHERE CR.D_E_L_E_T_ = ' ' "
        f"AND {_com_fil('CR.CR_FILIAL', fil)} AND CR.CR_TIPO IN ('PC','IP') "
        f"AND CR.CR_STATUS = '{COM_SCR_PENDENTE}' ORDER BY CR.CR_EMISSAO, CR.CR_NUM, CR.CR_NIVEL")

    # Documentos de entrada: origem (SDS = veio pelo Importador/Transmite),
    # pedido (SD1.D1_PEDIDO), status (pré-nota) e título (SE2).
    chave_d1 = ("D.D1_FILIAL = F.F1_FILIAL AND D.D1_DOC = F.F1_DOC AND D.D1_SERIE = F.F1_SERIE "
                "AND D.D1_FORNECE = F.F1_FORNECE AND D.D1_LOJA = F.F1_LOJA")
    tem_sds = (f"EXISTS (SELECT 1 FROM SDS{s} DS WHERE DS.D_E_L_E_T_ = ' ' AND DS.DS_FILIAL = F.F1_FILIAL "
               "AND DS.DS_DOC = F.F1_DOC AND DS.DS_SERIE = F.F1_SERIE AND DS.DS_FORNEC = F.F1_FORNECE "
               "AND DS.DS_LOJA = F.F1_LOJA)")
    doc_sub = lambda fo: (
        f"SELECT F.F1_FILIAL AS FILIAL, F.F1_DOC AS DOC, F.F1_SERIE AS SERIE, F.F1_FORNECE AS FORNECEDOR, "
        f"F.F1_LOJA AS LOJA, F.F1_ESPECIE AS ESPECIE, F.F1_EMISSAO AS EMISSAO, F.F1_DTDIGIT AS DIGIT, "
        f"F.F1_TIPO AS TIPO, F.F1_VALBRUT AS VALOR, F.F1_PREFIXO AS PREFIXO, F.F1_DUPL AS DUPL, "
        f"CASE WHEN {tem_sds} THEN 'T' ELSE 'M' END AS ORIGEM, "
        f"CASE WHEN NOT EXISTS (SELECT 1 FROM SD1{s} D WHERE D.D_E_L_E_T_ = ' ' AND {chave_d1} "
        f"AND {pr('D.D1_PEDIDO')}) THEN 'SEM' "
        f"WHEN EXISTS (SELECT 1 FROM SD1{s} D WHERE D.D_E_L_E_T_ = ' ' AND {chave_d1} "
        f"AND {vz('D.D1_PEDIDO')}) THEN 'PARCIAL' ELSE 'COM' END AS PC, "
        f"CASE WHEN {vz('F.F1_STATUS')} THEN 'P' ELSE F.F1_STATUS END AS STATUS, "
        f"CASE WHEN {pr('F.F1_STATUS')} AND {pr('F.F1_DUPL')} AND NOT EXISTS (SELECT 1 FROM SE2{s} E "
        f"WHERE E.D_E_L_E_T_ = ' ' AND E.{fo} = F.F1_FILIAL AND E.E2_PREFIXO = F.F1_PREFIXO "
        f"AND E.E2_NUM = F.F1_DUPL AND E.E2_FORNECE = F.F1_FORNECE AND E.E2_LOJA = F.F1_LOJA) "
        f"THEN 1 ELSE 0 END AS SEM_TITULO "
        f"FROM SF1{s} F WHERE F.D_E_L_E_T_ = ' ' AND {_com_fil('F.F1_FILIAL', fil)} "
        f"AND F.F1_DTDIGIT >= '{d_ini}'")
    doc_res = lambda fo: (
        "SELECT T.ORIGEM, T.TIPO, T.PC, T.STATUS, COUNT(*) AS QTD, SUM(T.VALOR) AS VALOR, "
        "MIN(T.DIGIT) AS MAIS_ANTIGA, SUM(T.SEM_TITULO) AS SEM_TITULO "
        f"FROM ({doc_sub(fo)}) T GROUP BY T.ORIGEM, T.TIPO, T.PC, T.STATUS")
    doc_lista = lambda fo: (
        "SELECT T.FILIAL, T.DOC, T.SERIE, T.FORNECEDOR, T.LOJA, "
        f"{fornec('T.FORNECEDOR', 'T.LOJA')} AS NOME, T.ESPECIE, T.TIPO, T.EMISSAO, T.DIGIT, T.VALOR, "
        "T.ORIGEM, T.PC, T.STATUS, T.SEM_TITULO, "
        f"(SELECT MIN(D.D1_PEDIDO) FROM SD1{s} D WHERE D.D_E_L_E_T_ = ' ' AND D.D1_FILIAL = T.FILIAL "
        "AND D.D1_DOC = T.DOC AND D.D1_SERIE = T.SERIE AND D.D1_FORNECE = T.FORNECEDOR "
        f"AND D.D1_LOJA = T.LOJA AND {pr('D.D1_PEDIDO')}) AS PEDIDO "
        f"FROM ({doc_sub(fo)}) T WHERE T.ORIGEM = 'M' OR T.PC <> 'COM' OR T.STATUS = 'P' OR T.SEM_TITULO = 1 "
        "ORDER BY T.DIGIT DESC, T.DOC")

    # XML no Monitor do Importador que ainda não virou documento.
    mon_sub = lambda emis: (
        "SELECT DS.DS_FILIAL AS FILIAL, DS.DS_DOC AS DOC, DS.DS_SERIE AS SERIE, DS.DS_FORNEC AS FORNECEDOR, "
        f"DS.DS_LOJA AS LOJA, DS.DS_TIPO AS TIPO, CASE WHEN {vz('DS.DS_STATUS')} THEN '-' ELSE DS.DS_STATUS END AS STATUS, "
        + ("DS.DS_EMISSA AS EMISSAO, " if emis else "")
        + f"CASE WHEN EXISTS (SELECT 1 FROM SF1{s} F WHERE F.D_E_L_E_T_ = ' ' AND F.F1_FILIAL = DS.DS_FILIAL "
        "AND F.F1_DOC = DS.DS_DOC AND F.F1_SERIE = DS.DS_SERIE AND F.F1_FORNECE = DS.DS_FORNEC "
        "AND F.F1_LOJA = DS.DS_LOJA) THEN 1 ELSE 0 END AS JA_SF1 "
        f"FROM SDS{s} DS WHERE DS.D_E_L_E_T_ = ' ' AND {_com_fil('DS.DS_FILIAL', fil)} "
        f"AND (DS.DS_STATUS <> 'P' OR {vz('DS.DS_STATUS')})")
    mon_res = ("SELECT T.STATUS, COUNT(*) AS QTD, SUM(T.JA_SF1) AS JA_SF1 "
               f"FROM ({mon_sub(False)}) T GROUP BY T.STATUS")
    mon_lista = lambda emis: (
        f"SELECT T.*, {fornec('T.FORNECEDOR', 'T.LOJA')} AS NOME FROM ({mon_sub(emis)}) T "
        "ORDER BY T.FILIAL, T.DOC")

    # Contas a pagar: classe do título pela origem e pelo documento de entrada.
    cp_sub = lambda fo: (
        f"SELECT E.{fo} AS FILIAL, E.E2_PREFIXO AS PREFIXO, E.E2_NUM AS NUMERO, E.E2_PARCELA AS PARCELA, "
        "E.E2_TIPO AS TIPO, E.E2_FORNECE AS FORNECEDOR, E.E2_LOJA AS LOJA, E.E2_NOMFOR AS NOME, "
        "E.E2_EMIS1 AS CONTABIL, E.E2_VENCREA AS VENCIMENTO, E.E2_VALOR AS VALOR, E.E2_SALDO AS SALDO, "
        "E.E2_ORIGEM AS ORIGEM, E.E2_NATUREZ AS NATUREZA, "
        f"CASE WHEN E.E2_ORIGEM LIKE '{COM_ORIGEM_DOC}%' AND EXISTS (SELECT 1 FROM SF1{s} F "
        f"WHERE F.D_E_L_E_T_ = ' ' AND F.F1_FILIAL = E.{fo} AND F.F1_PREFIXO = E.E2_PREFIXO "
        "AND F.F1_DUPL = E.E2_NUM AND F.F1_FORNECE = E.E2_FORNECE AND F.F1_LOJA = E.E2_LOJA "
        f"AND {tem_sds}) THEN 'DOC_TRANSMITE' "
        f"WHEN E.E2_ORIGEM LIKE '{COM_ORIGEM_DOC}%' AND EXISTS (SELECT 1 FROM SF1{s} F "
        f"WHERE F.D_E_L_E_T_ = ' ' AND F.F1_FILIAL = E.{fo} AND F.F1_PREFIXO = E.E2_PREFIXO "
        "AND F.F1_DUPL = E.E2_NUM AND F.F1_FORNECE = E.E2_FORNECE AND F.F1_LOJA = E.E2_LOJA) "
        "THEN 'DOC_MANUAL' "
        f"WHEN E.E2_ORIGEM LIKE '{COM_ORIGEM_DOC}%' THEN 'DOC_IMPOSTOS' ELSE 'FINANCEIRO' END AS CLASSE, "
        f"CASE WHEN E.E2_SALDO > 0 AND E.E2_VENCREA < '{d_hoje}' THEN 1 ELSE 0 END AS VENCIDO "
        f"FROM SE2{s} E WHERE E.D_E_L_E_T_ = ' ' AND {_com_fil('E.' + fo, fil)} "
        f"AND E.E2_EMIS1 >= '{d_ini}' AND E.E2_TIPO NOT LIKE '%-'")
    cp_res = lambda fo: (
        "SELECT T.CLASSE, T.ORIGEM, COUNT(*) AS QTD, SUM(T.VALOR) AS VALOR, SUM(T.SALDO) AS SALDO, "
        "SUM(T.VENCIDO) AS VENCIDOS, SUM(CASE WHEN T.VENCIDO = 1 THEN T.SALDO ELSE 0 END) AS SALDO_VENCIDO "
        f"FROM ({cp_sub(fo)}) T GROUP BY T.CLASSE, T.ORIGEM")
    cp_lista = lambda fo: (
        f"SELECT T.* FROM ({cp_sub(fo)}) T WHERE T.CLASSE = 'FINANCEIRO' OR T.VENCIDO = 1 "
        "ORDER BY T.VENCIMENTO, T.NUMERO, T.PARCELA")
    fos = ("E2_FILORIG", "E2_FILIAL")
    jan = f"desde {ini.strftime('%d/%m/%Y')}"
    return [
        {"id": "com_pc_resumo", "rotulo": f"Compras — pedidos em aberto por aprovação ({rot_fil})",
         "tabela": f"SC7{s}", "limite": 20, "sqls": [pc_res(True), pc_res(False)]},
        {"id": "com_doc_resumo", "rotulo": f"Compras — documentos de entrada por origem e pedido ({rot_fil}, {jan})",
         "tabela": f"SF1{s}", "limite": 200, "sqls": [doc_res(fo) for fo in fos]},
        {"id": "com_mon_resumo", "rotulo": f"Compras — XML no Monitor sem documento ({rot_fil})",
         "tabela": f"SDS{s}", "limite": 20, "sql": mon_res},
        {"id": "com_cp_resumo", "rotulo": f"Compras — contas a pagar por origem do título ({rot_fil}, {jan})",
         "tabela": f"SE2{s}", "limite": 200, "sqls": [cp_res(fo) for fo in fos]},
        # ── detalhe ────────────────────────────────────────────────────────
        {"id": "com_pc_lista", "rotulo": f"Compras — itens de pedido em aberto, dos mais antigos ({rot_fil})",
         "tabela": f"SC7{s}", "limite": 500, "detalhe": True, "sqls": [pc_lista(True), pc_lista(False)]},
        {"id": "com_pc_aprov", "rotulo": f"Compras — alçadas aguardando o aprovador (SCR {COM_SCR_PENDENTE})",
         "tabela": f"SCR{s}", "limite": 300, "detalhe": True, "sqls": [aprov(True), aprov(False)]},
        {"id": "com_doc_lista", "rotulo": f"Compras — documentos fora do fluxo ({rot_fil}, {jan})",
         "tabela": f"SF1{s}", "limite": 600, "detalhe": True, "sqls": [doc_lista(fo) for fo in fos]},
        {"id": "com_mon_lista", "rotulo": f"Compras — XML no Monitor sem documento, um a um ({rot_fil})",
         "tabela": f"SDS{s}", "limite": 300, "detalhe": True, "sqls": [mon_lista(True), mon_lista(False)]},
        {"id": "com_cp_lista", "rotulo": f"Compras — títulos do Financeiro e vencidos em aberto ({rot_fil}, {jan})",
         "tabela": f"SE2{s}", "limite": 600, "detalhe": True, "sqls": [cp_lista(fo) for fo in fos]},
    ]


# ── Script único + importação manual (15/11/2026) ─────────────────────────
# Para quando a REST da base ainda não está cadastrada: os 9 blocos viram UMA
# consulta (UNION ALL) com a coluna BLOCO e as colunas genéricas C01..C17, todas
# texto. O consultor roda no console TCloud, exporta CSV/XLSX e importa na aba;
# a importação devolve cada bloco às colunas originais e grava a medição como
# se fosse a coleta da REST. A 1ª linha (com_meta) diz cliente, filiais e o dia
# em que o script foi gerado (as datas de vencido/parado estão no SQL).
COM_COLUNAS = {
    "com_pc_resumo": ("APROVACAO", "ITENS", "PEDIDOS", "SALDO", "MAIS_ANTIGO", "PEDIDOS_ANTIGOS",
                      "ENTREGA_VENCIDA", "PARCIAIS", "EM_PRENOTA", "ANTES_INICIO"),
    "com_doc_resumo": ("ORIGEM", "TIPO", "PC", "STATUS", "QTD", "VALOR", "MAIS_ANTIGA", "SEM_TITULO"),
    "com_mon_resumo": ("STATUS", "QTD", "JA_SF1"),
    "com_cp_resumo": ("CLASSE", "ORIGEM", "QTD", "VALOR", "SALDO", "VENCIDOS", "SALDO_VENCIDO"),
    "com_pc_lista": ("FILIAL", "PEDIDO", "ITEM", "EMISSAO", "ENTREGA", "FORNECEDOR", "LOJA", "NOME",
                     "PRODUTO", "DESCRICAO", "QUANT", "QUJE", "EM_PRENOTA", "SALDO", "APROVACAO", "SC", "CC"),
    "com_pc_aprov": ("FILIAL", "PEDIDO", "TIPO", "NIVEL", "APROVADOR", "NOME", "EMISSAO", "VALOR"),
    "com_doc_lista": ("FILIAL", "DOC", "SERIE", "FORNECEDOR", "LOJA", "NOME", "ESPECIE", "TIPO", "EMISSAO",
                      "DIGIT", "VALOR", "ORIGEM", "PC", "STATUS", "SEM_TITULO", "PEDIDO"),
    "com_mon_lista": ("FILIAL", "DOC", "SERIE", "FORNECEDOR", "LOJA", "TIPO", "STATUS", "EMISSAO", "JA_SF1", "NOME"),
    "com_cp_lista": ("FILIAL", "PREFIXO", "NUMERO", "PARCELA", "TIPO", "FORNECEDOR", "LOJA", "NOME", "CONTABIL",
                     "VENCIMENTO", "VALOR", "SALDO", "ORIGEM", "NATUREZA", "CLASSE", "VENCIDO"),
}
COM_META_COLS = ("CLIENTE", "FILIAIS", "GERADO_EM", "INICIO_JANELA")
# Colunas numéricas: o CAST do Oracle segue o NLS da sessão do console e pode
# devolver "1234,5" — a importação volta para ponto decimal.
COM_NUMERICAS = {"ITENS", "PEDIDOS", "SALDO", "PEDIDOS_ANTIGOS", "ENTREGA_VENCIDA", "PARCIAIS",
                 "EM_PRENOTA", "ANTES_INICIO", "QTD", "VALOR", "SEM_TITULO", "JA_SF1", "VENCIDOS",
                 "SALDO_VENCIDO", "QUANT", "QUJE", "VENCIDO"}


def _com_numero_txt(v):
    t = (v or "").strip()
    if re.fullmatch(r"-?\d{1,3}(\.\d{3})+,\d+", t):        # 1.234,56
        return t.replace(".", "").replace(",", ".")
    if re.fullmatch(r"-?\d*,\d+", t):                      # 1234,5  ,5
        return t.replace(",", ".")
    return t


COM_NCOL = max(len(v) for v in COM_COLUNAS.values())
# A união perde o ORDER BY de cada bloco: a importação reordena.
COM_ORDEM = {"com_pc_lista": (("EMISSAO", "PEDIDO", "ITEM"), False),
             "com_pc_aprov": (("EMISSAO", "PEDIDO", "NIVEL"), False),
             "com_doc_lista": (("DIGIT", "DOC"), True),
             "com_mon_lista": (("FILIAL", "DOC"), False),
             "com_cp_lista": (("VENCIMENTO", "NUMERO", "PARCELA"), False)}


def _com_script_unico(sufixo, hoje, desde=None, banco=None, customer=None, params=None):
    """Os blocos do grupo Compras numa consulta só. Usa a 1ª variante de cada
    bloco (dicionário padrão da release 12: C7_QTDACLA, E2_FILORIG, DS_EMISSA,
    SAK). CAST para VARCHAR roda igual em Oracle, SQL Server e Postgres; o
    ORDER BY de cada bloco sai (SQL Server não aceita em tabela derivada)."""
    blocos = _com_scripts(sufixo, hoje, desde, banco, customer, params)
    cfg = _com_cfg(customer, params)
    ini = hoje - timedelta(days=COM_JANELA)
    for d in (cfg["inicio"], desde):
        if d and d > ini:
            ini = d
    txt = lambda v: "CAST(" + ("NULL" if v is None else v) + f" AS VARCHAR(250))"
    lit = lambda v: "'" + re.sub(r"[^0-9A-Za-z ,._-]", "", str(v or "")) + "'"
    meta = [lit((customer or "").upper()), lit(",".join(cfg["filiais"])), lit(hoje.strftime("%Y%m%d")),
            lit(ini.strftime("%Y%m%d"))]
    # Linha única de identificação: agregado sem GROUP BY sobre um conjunto
    # vazio devolve sempre UMA linha, nos três bancos (o Oracle não tem SELECT
    # sem FROM). SX6 existe em toda base; o 1 = 0 nem lê a tabela.
    s = (sufixo or "010").strip()
    meta.append("COUNT(*)")
    partes = ["SELECT 'com_meta' AS BLOCO, " + ", ".join(
        f"{txt(meta[i]) if i < len(meta) else txt(None)} AS C{i + 1:02d}" for i in range(COM_NCOL))
        + f" FROM SX6{s} WHERE D_E_L_E_T_ = ' ' AND 1 = 0"]
    for b in blocos:
        cols = COM_COLUNAS[b["id"]]
        sql = re.sub(r"\s+ORDER BY [^()]*$", "", (b.get("sqls") or [b["sql"]])[0])
        sel = ", ".join(f"{txt('X.' + cols[i]) if i < len(cols) else txt(None)} AS C{i + 1:02d}"
                        for i in range(COM_NCOL))
        partes.append(f"SELECT '{b['id']}' AS BLOCO, {sel} FROM ({sql}) X")
    return "\nUNION ALL\n".join(partes)


def _com_linhas_arquivo(nome, bruto):
    """Arquivo exportado do console (CSV com ; , ou TAB, ou XLSX) → linhas
    (listas de texto). O delimitador sai do cabeçalho (BLOCO;C01;…), que não
    tem vírgula nem ponto e vírgula dentro — o conteúdo pode ter."""
    if (nome or "").lower().endswith((".xlsx", ".xlsm")) or bruto[:2] == b"PK":
        return [["" if v is None else str(v).strip() for v in r] for r in _proto_linhas_xlsx(bruto)]
    texto = None
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            texto = bruto.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    texto = texto if texto is not None else bruto.decode("utf-8", errors="replace")
    cab = next((ln for ln in texto.splitlines() if ln.strip()), "")
    delim = max((";", ",", "\t", "|"), key=cab.count)
    return [[(v or "").strip() for v in r] for r in csv.reader(io.StringIO(texto), delimiter=delim) if any(r)]


def _com_importar_linhas(linhas, customer, hoje, params=None):
    """Linhas do script único → (blocos no formato da coleta, meta, avisos).
    Levanta ValueError com a mensagem para a tela."""
    if not linhas:
        raise ValueError("Arquivo vazio.")
    cab = [re.sub(r"[^A-Z0-9_]", "", c.upper()) for c in linhas[0]]
    if "BLOCO" not in cab:
        raise ValueError("Cabeçalho sem a coluna BLOCO — exporte o resultado do script único "
                         "(🗄 Scripts SQL › Compras × CP) com o cabeçalho.")
    ib = cab.index("BLOCO")
    ic = {int(c[1:]): i for i, c in enumerate(cab) if re.fullmatch(r"C\d{2}", c)}
    defs = {b["id"]: b for b in _com_scripts("010", hoje, None, None, customer, params)}
    brutos, meta, avisos, desconhecidos = {}, None, [], set()
    for ln in linhas[1:]:
        bloco = (ln[ib] if ib < len(ln) else "").strip().lower()
        if not bloco:
            continue
        val = lambda n: (ln[ic[n]] if n in ic and ic[n] < len(ln) else "").strip()
        if bloco == "com_meta":
            meta = {k: val(i + 1) for i, k in enumerate(COM_META_COLS)}
            continue
        cols = COM_COLUNAS.get(bloco)
        if not cols:
            desconhecidos.add(bloco)
            continue
        brutos.setdefault(bloco, []).append(
            {c: (_com_numero_txt(val(i + 1)) if c in COM_NUMERICAS else val(i + 1)) for i, c in enumerate(cols)})
    if desconhecidos:
        avisos.append("Blocos ignorados: " + ", ".join(sorted(desconhecidos))[:300] + ".")
    if not brutos and not meta:
        raise ValueError("Nenhum bloco do Compras × CP no arquivo. Confira se é o resultado do script único.")
    if meta:
        cli = (meta.get("CLIENTE") or "").strip().upper()
        if cli and cli != (customer or "").upper():
            raise ValueError(f"O arquivo é do cliente {cli}, não de {customer}.")
        fil_arq = {f for f in (meta.get("FILIAIS") or "").split(",") if f}
        fil_cfg = set(_com_cfg(customer, params)["filiais"])
        if fil_arq and fil_arq != fil_cfg:
            avisos.append(f"Script gerado para a(s) filial(is) {', '.join(sorted(fil_arq))}; "
                          f"a unidade hoje é {', '.join(sorted(fil_cfg)) or '—'}.")
    else:
        avisos.append("Sem a linha com_meta: não deu para conferir cliente e data do script.")
    blocos = {}
    for bid, d in defs.items():
        base = {"rotulo": d["rotulo"], "tabela": d["tabela"]}
        ls = brutos.get(bid)
        if ls is None:
            # Resumo sem linha é legítimo (nenhum pedido aberto, nenhum XML parado):
            # com o com_meta presente o script rodou inteiro.
            if meta:
                blocos[bid] = {**base, "ok": True, "linhas": [], "ms": 0, "truncado": False,
                               "limite": d["limite"], "variante": 0, "origem": "arquivo"}
            else:
                blocos[bid] = {**base, "ok": False, "linhas": [], "erro": "Não veio no arquivo."}
            continue
        if bid in COM_ORDEM:
            chaves, desc = COM_ORDEM[bid]
            ls.sort(key=lambda r: tuple(r.get(k, "") for k in chaves), reverse=desc)
        trunc = len(ls) > d["limite"]
        blocos[bid] = {**base, "ok": True, "linhas": ls[:d["limite"]], "ms": 0, "truncado": trunc,
                       "limite": d["limite"], "variante": 0, "origem": "arquivo"}
    return blocos, meta, avisos


def _com_indicadores(blocos, hoje, customer=None, params=None):
    """Indicadores do grupo Compras. Cinza = bloco não lido (não piora)."""
    out, G = [], "compras"
    cfg = _com_cfg(customer, params)
    if not cfg["filiais"]:
        return [_integ_ind("com_unidade", G, "Unidade implantada", None, "cinza",
                           "Cliente sem unidade definida em COM_IMPLANTACAO: o grupo não lê a base.")]
    lin = lambda k: (blocos.get(k) or {}).get("linhas") if (blocos.get(k) or {}).get("ok") else None

    # 1. Pedidos aguardando aprovação (workflow de alçadas)
    pc = lin("com_pc_resumo")
    rot = "Pedidos aguardando aprovação"
    if pc is None:
        out.append(_integ_bloco_falhou(blocos.get("com_pc_resumo"), "com_pc_aprovacao", G, rot))
    else:
        bl = [x for x in pc if (x.get("APROVACAO") or "").strip() == "B"]
        n = sum(_integ_int(x.get("PEDIDOS")) for x in bl)
        velhos = sum(_integ_int(x.get("PEDIDOS_ANTIGOS")) for x in bl)
        saldo = sum(_com_num(x.get("SALDO")) for x in bl)
        if not n:
            nivel, txt = "verde", "Nenhum pedido em aberto parado na alçada."
        else:
            dias = [d for d in (_integ_data(x.get("MAIS_ANTIGO")) for x in bl) if d]
            nivel = "vermelho" if velhos else "amarelo"
            txt = (f"{_com_brl(saldo)} em aprovação. {velhos} pedido(s) emitido(s) há mais de "
                   f"{COM_APROV_DIAS} dias; o mais antigo é de {_integ_ddmm(min(dias) if dias else None)}. "
                   f"Aprovadores pendentes na lista abaixo.")
        out.append(_integ_ind("com_pc_aprovacao", G, rot, n, nivel, txt))

        # 2. Pedidos em aberto (retrato)
        rot = "Pedidos em aberto"
        n = sum(_integ_int(x.get("PEDIDOS")) for x in pc)
        saldo = sum(_com_num(x.get("SALDO")) for x in pc)
        rej = sum(_integ_int(x.get("PEDIDOS")) for x in pc if (x.get("APROVACAO") or "").strip() == "R")
        parc = sum(_integ_int(x.get("PARCIAIS")) for x in pc)
        pre = sum(_integ_int(x.get("EM_PRENOTA")) for x in pc)
        antes = sum(_integ_int(x.get("ANTES_INICIO")) for x in pc)
        txt = (f"{_com_brl(saldo)} a receber. {parc} item(ns) atendido(s) em parte, {pre} em pré-nota"
               + (f", {rej} pedido(s) rejeitado(s)" if rej else "")
               + (f". {antes} item(ns) emitido(s) antes da virada da unidade" if antes else "") + ".")
        out.append(_integ_ind("com_pc_abertos", G, rot, n, "info", txt))

        # 3. Entrega vencida (pedido liberado, data de entrega passada, saldo)
        rot = "Itens com entrega vencida"
        lib = [x for x in pc if (x.get("APROVACAO") or "").strip() not in ("B", "R")]
        n = sum(_integ_int(x.get("ENTREGA_VENCIDA")) for x in lib)
        out.append(_integ_ind("com_pc_entrega", G, rot, n, "amarelo" if n else "verde",
                              "Itens de pedido liberado com a data de entrega (C7_DATPRF) vencida e saldo a receber: "
                              "nota que não chegou ou pedido a eliminar por resíduo." if n else
                              "Nenhum item liberado com entrega vencida."))

    # 4–7. Documentos de entrada
    dc = lin("com_doc_resumo")
    if dc is None:
        b = blocos.get("com_doc_resumo")
        for ch, rot in (("com_doc_transmite", "Entradas pelo Transmite"), ("com_doc_sem_pc", "Notas sem pedido de compra"),
                        ("com_doc_prenota", "Pré-notas sem classificar"), ("com_doc_sem_titulo", "Classificadas sem título")):
            out.append(_integ_bloco_falhou(b, ch, G, rot))
    else:
        normal = [x for x in dc if (x.get("TIPO") or "").strip() in ("N", "")]
        tot = sum(_integ_int(x.get("QTD")) for x in normal)
        tra = sum(_integ_int(x.get("QTD")) for x in normal if x.get("ORIGEM") == "T")
        man = tot - tra
        v_man = sum(_com_num(x.get("VALOR")) for x in normal if x.get("ORIGEM") != "T")
        if not tot:
            nivel, txt = "cinza", "Nenhuma nota normal digitada na janela."
        elif man:
            nivel = "amarelo"
            txt = (f"{man} nota(s) normal(is) lançada(s) sem passar pelo Monitor do Importador "
                   f"({_com_brl(v_man)}). Confirmar se é exceção aceita (nota sem XML).")
        else:
            nivel, txt = "verde", "Todas as notas normais vieram pelo Importador XML (Transmite)."
        out.append(_integ_ind("com_doc_transmite", G, "Entradas pelo Transmite", f"{tra}/{tot}", nivel, txt))

        sem = [x for x in normal if x.get("PC") in ("SEM", "PARCIAL")]
        n = sum(_integ_int(x.get("QTD")) for x in sem)
        n_t = sum(_integ_int(x.get("QTD")) for x in sem if x.get("ORIGEM") == "T")
        n_p = sum(_integ_int(x.get("QTD")) for x in sem if x.get("PC") == "PARCIAL")
        out.append(_integ_ind("com_doc_sem_pc", G, "Notas sem pedido de compra", n, "amarelo" if n else "verde",
                              (f"{n_t} veio(ram) pelo Transmite sem amarração (A140IVPED não achou pedido: saldo, "
                               f"fornecedor × produto) e {n - n_t} lançada(s) à mão. {n_p} com pedido só em parte "
                               f"dos itens.") if n else "Todas as notas normais têm pedido em todos os itens."))

        pre = [x for x in dc if x.get("STATUS") == "P"]
        n = sum(_integ_int(x.get("QTD")) for x in pre)
        dias = [d for d in (_integ_data(x.get("MAIS_ANTIGA")) for x in pre) if d]
        antiga = min(dias) if dias else None
        idade = (hoje - antiga).days if antiga else 0
        out.append(_integ_ind("com_doc_prenota", G, "Pré-notas sem classificar", n,
                              "amarelo" if n and idade > COM_PRENOTA_DIAS else "verde",
                              f"A mais antiga foi digitada em {_integ_ddmm(antiga)} ({idade} dia(s))."
                              if n else "Nenhuma pré-nota pendente na janela."))

        n = sum(_integ_int(x.get("SEM_TITULO")) for x in dc)
        out.append(_integ_ind("com_doc_sem_titulo", G, "Classificadas sem título", n, "vermelho" if n else "verde",
                              "Nota classificada com duplicata (F1_DUPL) e nenhum título na SE2: conferir TES, "
                              "condição de pagamento e o contas a pagar." if n else
                              "Toda nota classificada com duplicata tem título no contas a pagar."))

    # 8. XML no Monitor sem documento
    mn = lin("com_mon_resumo")
    rot = "XML no Monitor sem documento"
    if mn is None:
        out.append(_integ_bloco_falhou(blocos.get("com_mon_resumo"), "com_monitor", G, rot))
    else:
        q = {(x.get("STATUS") or "-").strip(): _integ_int(x.get("QTD")) for x in mn}
        n = sum(q.values())
        ja = sum(_integ_int(x.get("JA_SF1")) for x in mn)
        oco, rev = q.get("E", 0), q.get("B", 0)
        nivel = "vermelho" if oco else "amarelo" if n else "verde"
        txt = (f"{oco} com ocorrência (E), {rev} em revisão cadastral (B), {n - oco - rev} pendente(s)"
               + (f"; {ja} já lançado(s) na SF1 por fora do Monitor" if ja else "") + ".") if n else \
            "Todo XML do Monitor virou documento."
        out.append(_integ_ind("com_monitor", G, rot, n, nivel, txt))

    # 9–10. Contas a pagar
    cp = lin("com_cp_resumo")
    if cp is None:
        b = blocos.get("com_cp_resumo")
        out.append(_integ_bloco_falhou(b, "com_cp_origem", G, "Títulos por origem"))
        out.append(_integ_bloco_falhou(b, "com_cp_vencidos", G, "Vencidos em aberto"))
    else:
        por = {}
        for x in cp:
            c = por.setdefault(x.get("CLASSE") or "FINANCEIRO", [0, 0.0])
            c[0] += _integ_int(x.get("QTD"))
            c[1] += _com_num(x.get("VALOR"))
        n = sum(v[0] for v in por.values())
        txt = " · ".join(f"{COM_CLASSES[k]} {por[k][0]} ({_com_brl(por[k][1])})" for k in COM_CLASSES if k in por)
        fin = por.get("FINANCEIRO", [0, 0])[0]
        out.append(_integ_ind("com_cp_origem", G, "Títulos por origem", n, "info",
                              (txt or "Nenhum título na janela.")
                              + (f". {fin} lançado(s) direto no Financeiro: confirmar que são despesas fora "
                                 f"do fluxo de compras." if fin else "")))
        nv = sum(_integ_int(x.get("VENCIDOS")) for x in cp)
        sv = sum(_com_num(x.get("SALDO_VENCIDO")) for x in cp)
        out.append(_integ_ind("com_cp_vencidos", G, "Vencidos em aberto", nv, "amarelo" if nv else "verde",
                              f"{_com_brl(sv)} vencido(s) e não baixado(s)." if nv else
                              "Nenhum título da janela vencido em aberto."))
    return out


def _integ_health(cfg, customer, amb, timeout):
    """GET <raiz REST>/api/rh/v1/integrationcheck/healthcheck com o Basic do
    ⚙ Ambiente. A raiz sai da URL do TSCMONITREST (…/rest/tscmonit → …/rest).
    O X-TSC-Token NÃO vai: é segredo da nossa rota, não do RH."""
    url = (cfg.get("url_rest") or "").rstrip("/")
    if not url.lower().endswith("/tscmonit"):
        return {"ok": False, "mensagem": "A URL do ⚙ Ambiente não termina em /tscmonit — "
                                         "não dá para chegar na raiz do REST."}
    url = url[: -len("/tscmonit")] + "/api/rh/v1/integrationcheck/healthcheck"
    heads, auth, _tok, _tmo = _sessao_protheus(cfg, customer, amb)
    heads.pop("X-TSC-Token", None)
    if not auth:
        return {"ok": False, "url": url, "mensagem": "O healthcheck exige usuário/senha "
                                                     "(Basic) — preencha no ⚙ Ambiente."}
    try:
        r = requests.get(url, headers=heads, auth=auth, timeout=max(5, min(timeout, 20)),
                         params={"empresa": cfg.get("empresa") or "01",
                                 "filial": cfg.get("filial") or "01"},
                         verify=_verifica_tls(cfg))
    except requests.RequestException as e:
        return {"ok": False, "url": url, "mensagem": _motivo_rede(e)}
    if r.status_code == 404:
        return {"ok": False, "url": url, "http": 404,
                "mensagem": "Healthcheck não existe nesta base: a expedição contínua do RH é "
                            "anterior ao Verificador GPEM926."}
    if r.status_code in (401, 403):
        return {"ok": False, "url": url, "http": r.status_code,
                "mensagem": f"HTTP {r.status_code}: usuário/senha do ⚙ Ambiente recusados no REST do RH."}
    dados = _json_da_resposta(r)
    if r.status_code >= 400 or not dados:
        return {"ok": False, "url": url, "http": r.status_code,
                "mensagem": f"HTTP {r.status_code} no healthcheck: {_trecho(r)}"}
    bruto = json.dumps(dados, ensure_ascii=False)
    return {"ok": True, "url": url, "http": r.status_code,
            "itens": _integ_health_itens(dados),
            "bruto": dados if len(bruto) <= 20000 else {"truncado": bruto[:20000]}}


def _integ_guarda_leitura(customer):
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    return deny_aba(customer, "integracoes")


def _integ_payload(customer, amb, n=60):
    cfg = _cfg_ambiente(customer, amb)
    ult = q("""select id, coletado_em, duracao_ms, nivel, indicadores, blocos, health,
                      environment, disparado_por
                 from cockpit.integ_medicoes where customer=%s and ambiente=%s
                order by coletado_em desc limit 1""", (customer, amb), one=True)
    serie = q("""select id, coletado_em, nivel,
                        (select jsonb_agg(jsonb_build_object('chave', i->>'chave',
                                 'valor', i->'valor', 'nivel', i->>'nivel'))
                           from jsonb_array_elements(m.indicadores) i) as indicadores
                   from cockpit.integ_medicoes m where customer=%s and ambiente=%s
                  order by coletado_em desc limit %s""", (customer, amb, n))
    coletas = q("""select iniciado_em, duracao_ms, ok, linhas, itens, erro, disparado_por
                     from cockpit.protheus_coletas
                    where customer=%s and ambiente=%s and tipo='integracoes'
                    order by iniciado_em desc limit 10""", (customer, amb))
    amb_cfg = None
    if cfg:
        amb_cfg = {k: cfg.get(k) for k in ("url_rest", "environment", "banco", "sufixo",
                                            "empresa", "filial", "ativo", "ultimo_teste_ok",
                                            "ultimo_teste_msg", "ultimo_teste_em",
                                            "integ_desde")}
        amb_cfg["integ_grupos"] = list(_integ_grupos(cfg.get("integ_grupos")))
        amb_cfg["tra_prazo"] = _tra_prazos(cfg.get("integ_params"))[0]
        amb_cfg["tem_token"] = bool(cfg.get("token_enc"))
        amb_cfg["tem_senha"] = bool(cfg.get("senha_enc"))
    # A OUTRA base (Produção × Teste): só o retrato da última coleta, lido do
    # Supabase — o grupo CRM compara as duas lado a lado. Não toca a base.
    outro = "teste" if amb == "producao" else "producao"
    o_cfg = _cfg_ambiente(customer, outro)
    o_ult = q("""select coletado_em, nivel, indicadores, blocos->'_meta' as meta, environment
                   from cockpit.integ_medicoes where customer=%s and ambiente=%s
                  order by coletado_em desc limit 1""", (customer, outro), one=True)
    outra = {"ambiente": outro, "cadastrada": bool(o_cfg),
             "integ_grupos": list(_integ_grupos((o_cfg or {}).get("integ_grupos"))) if o_cfg else [],
             "ultima": o_ult}
    return {"ok": True, "customer": customer, "ambiente": amb,
            "hoje": _cp_hoje().isoformat(), "ambiente_cfg": amb_cfg,
            "ultima": ult, "serie": list(reversed(serie or [])), "coletas": coletas,
            "outra": outra}


@app.get("/api/integracoes/<customer>")
def api_integracoes(customer):
    """Última coleta + série histórica + log, lidos do Supabase (sem tocar na base).

        GET /api/integracoes/TFEHM600?ambiente=producao
    """
    if (r := _integ_guarda_leitura(customer)):
        return r
    amb = _amb_path(request.args.get("ambiente") or "producao")
    if not amb:
        return _err(400, "Ambiente inválido — use 'producao' ou 'teste'.")
    n = max(5, min(_integ_int(request.args.get("n"), 60), 365))
    return _json(_integ_payload(customer, amb, n))


@app.post("/api/integracoes/<customer>/corte")
def api_integracoes_corte(customer):
    """Grava a data de corte da base: {"desde": "2026-10-01"} ou {"desde": null}.
    Não coleta — a próxima coleta é que passa a usar o corte.

        POST /api/integracoes/TFEHM600/corte?ambiente=producao
    """
    erro, amb = _guarda_ambiente(customer, request.args.get("ambiente") or "producao",
                                 escrita=True)
    if erro:
        return erro
    if (d := deny_aba(customer, "integracoes")):
        return d
    if not _cfg_ambiente(customer, amb):
        return _err(404, f"Ambiente {amb} ainda não cadastrado para {customer}.")
    b = request.get_json(silent=True) or {}
    bruto = (b.get("desde") or "").strip() if isinstance(b.get("desde"), str) else b.get("desde")
    desde = _integ_desde(bruto) if bruto else None
    if bruto and not desde:
        return _err(400, "Data de corte inválida — use AAAA-MM-DD.")
    if desde and desde > _cp_hoje():
        return _err(400, "A data de corte não pode ser futura.")
    execute("""update cockpit.protheus_ambientes set integ_desde=%s, updated_by=%s, updated_at=now()
                where customer=%s and ambiente=%s""", (desde, current_user(), customer, amb))
    return _json({"ok": True, "customer": customer, "ambiente": amb,
                  "desde": desde.isoformat() if desde else None})


@app.post("/api/integracoes/<customer>/grupos")
def api_integracoes_grupos(customer):
    """Liga/desliga os grupos monitorados na base: {"grupos": ["rh", "transmite"]}.
    Pelo menos um. Como o corte, não coleta — vale a partir da próxima coleta.

        POST /api/integracoes/TFDPHR00/grupos?ambiente=producao
    """
    erro, amb = _guarda_ambiente(customer, request.args.get("ambiente") or "producao",
                                 escrita=True)
    if erro:
        return erro
    if (d := deny_aba(customer, "integracoes")):
        return d
    if not _cfg_ambiente(customer, amb):
        return _err(404, f"Ambiente {amb} ainda não cadastrado para {customer}.")
    bruto = (request.get_json(silent=True) or {}).get("grupos")
    if not isinstance(bruto, list) or not bruto:
        return _err(400, "Informe ao menos um grupo: " + ", ".join(INTEG_GRUPOS_BASE) + ".")
    pedidos = {str(x).strip().lower() for x in bruto}
    if pedidos - set(INTEG_GRUPOS_BASE):
        return _err(400, "Grupo desconhecido: " + ", ".join(sorted(pedidos - set(INTEG_GRUPOS_BASE)))
                    + ". Use " + ", ".join(INTEG_GRUPOS_BASE) + ".")
    grupos = list(_integ_grupos(list(pedidos)))
    execute("""update cockpit.protheus_ambientes set integ_grupos=%s, updated_by=%s, updated_at=now()
                where customer=%s and ambiente=%s""", (grupos, current_user(), customer, amb))
    return _json({"ok": True, "customer": customer, "ambiente": amb, "grupos": grupos})


@app.post("/api/integracoes/<customer>/params")
def api_integracoes_params(customer):
    """Parâmetros do monitoramento por base. Hoje: tra_prazo_dias (60, 90 ou 180)
    — o prazo do evento que a base usa para manifestar.
        POST /api/integracoes/TFDPHR00/params?ambiente=producao  {"tra_prazo_dias": 60}
    """
    erro, amb = _guarda_ambiente(customer, request.args.get("ambiente") or "producao", escrita=True)
    if erro:
        return erro
    if (d := deny_aba(customer, "integracoes")):
        return d
    cfg = _cfg_ambiente(customer, amb)
    if not cfg:
        return _err(404, f"Ambiente {amb} ainda não cadastrado para {customer}.")
    corpo = request.get_json(silent=True) or {}
    atual = dict(cfg.get("integ_params") or {})
    if "tra_prazo_dias" in corpo:
        try:
            p = int(corpo["tra_prazo_dias"])
        except (TypeError, ValueError):
            p = None
        if p not in TRA_PRAZOS_OK:
            return _err(400, "Prazo do evento: use " + ", ".join(map(str, TRA_PRAZOS_OK)) + " dias.")
        atual["tra_prazo_dias"] = p
    execute("""update cockpit.protheus_ambientes set integ_params=%s::jsonb, updated_by=%s, updated_at=now()
                where customer=%s and ambiente=%s""",
            (json.dumps(atual), current_user(), customer, amb))
    return _json({"ok": True, "customer": customer, "ambiente": amb, "params": atual})


INTEG_OCORR_TIPOS = ("pdf", "busca", "captura_email", "status", "outro")


@app.route("/api/integracoes/<customer>/ocorrencias", methods=["GET", "POST"])
def api_integracoes_ocorrencias(customer):
    """M8 · ocorrências do portal do Transmite que a base não enxerga (PDF que não
    abre, busca lenta). Registro manual para anexar ao chamado.
        GET  /api/integracoes/TFDPHR00/ocorrencias?ambiente=producao
        POST /api/integracoes/TFDPHR00/ocorrencias?ambiente=producao
             {"ocorrido_em": "2026-11-10T16:20", "tipo": "pdf", "usuario": "Bruna",
              "descricao": "...", "chamado": "123"}
    """
    escrita = request.method == "POST"
    erro, amb = _guarda_ambiente(customer, request.args.get("ambiente") or "producao", escrita=escrita)
    if erro:
        return erro
    if (d := deny_aba(customer, "integracoes")):
        return d
    if not escrita:
        ls = q("""select id, ocorrido_em, tipo, usuario, descricao, chamado, criado_por, criado_em
                    from cockpit.integ_ocorrencias where customer=%s and ambiente=%s
                   order by ocorrido_em desc limit 300""", (customer, amb))
        return _json({"ok": True, "ocorrencias": ls})
    c = request.get_json(silent=True) or {}
    tipo = str(c.get("tipo") or "").strip().lower()
    if tipo not in INTEG_OCORR_TIPOS:
        return _err(400, "Tipo: " + ", ".join(INTEG_OCORR_TIPOS) + ".")
    quando = str(c.get("ocorrido_em") or "").strip()
    try:
        dt = datetime.fromisoformat(quando)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ_SP)
    except ValueError:
        return _err(400, "Informe data e hora da ocorrência (AAAA-MM-DDTHH:MM).")
    desc = str(c.get("descricao") or "").strip()[:1000]
    if not desc:
        return _err(400, "Descreva o que aconteceu.")
    r = q("""insert into cockpit.integ_ocorrencias
               (customer, ambiente, grupo, ocorrido_em, tipo, usuario, descricao, chamado, criado_por)
             values (%s,%s,'transmite',%s,%s,%s,%s,%s,%s) returning id""",
          (customer, amb, dt, tipo, str(c.get("usuario") or "").strip()[:80] or None, desc,
           str(c.get("chamado") or "").strip()[:60] or None, current_user()), one=True)
    return _json({"ok": True, "id": r["id"]})


@app.delete("/api/integracoes/<customer>/ocorrencias/<int:oid>")
def api_integracoes_ocorrencia_apaga(customer, oid):
    erro, amb = _guarda_ambiente(customer, request.args.get("ambiente") or "producao", escrita=True)
    if erro:
        return erro
    if (d := deny_aba(customer, "integracoes")):
        return d
    execute("delete from cockpit.integ_ocorrencias where id=%s and customer=%s and ambiente=%s",
            (oid, customer, amb))
    return _json({"ok": True})


@app.get("/api/integracoes/<customer>/scripts")
def api_integracoes_scripts(customer):
    """Os SQL exatamente como a coleta manda — para rodar no console TCloud
    quando a REST ainda não está publicada, ou para conferir um número."""
    if (r := _integ_guarda_leitura(customer)):
        return r
    amb = _amb_path(request.args.get("ambiente") or "producao")
    if not amb:
        return _err(400, "Ambiente inválido — use 'producao' ou 'teste'.")
    cfg = _cfg_ambiente(customer, amb) or {}
    suf = (cfg.get("sufixo") or "").strip()
    # ?grupos=compras,transmite escolhe os grupos sem mexer no ⚙ Ambiente (o
    # modal deixa marcar). Sem o parâmetro: os grupos da base; base ainda não
    # cadastrada de cliente com unidade implantada = Transmite + Compras.
    pedido = [x for x in re.split(r"[\s,;]+", request.args.get("grupos") or "") if x]
    if pedido:
        desconhecidos = {x.lower() for x in pedido} - set(INTEG_GRUPOS_BASE)
        if desconhecidos:
            return _err(400, "Grupo desconhecido: " + ", ".join(sorted(desconhecidos)) + ".")
        grupos = _integ_grupos(pedido)
    elif not cfg and _com_cfg(customer)["filiais"]:
        grupos = ("transmite", "compras")
    else:
        grupos = _integ_grupos(cfg.get("integ_grupos"))
    banco = (request.args.get("banco") or cfg.get("banco") or "oracle").strip().lower()
    if banco not in ("oracle", "mssql", "postgres"):
        return _err(400, "Banco inválido — use oracle, mssql ou postgres.")
    unico = None
    if "compras" in grupos:
        unico = _com_script_unico(suf or "010", _cp_hoje(), _integ_desde(cfg.get("integ_desde")),
                                  banco, customer, cfg.get("integ_params") or {})
    return _json({"ok": True, "customer": customer, "ambiente": amb, "cadastrado": bool(cfg),
                  "script_unico": unico,
                  "sufixo": suf or None, "sufixo_usado": suf or "010", "banco": banco,
                  "desde": cfg.get("integ_desde"), "grupos": list(grupos),
                  "grupos_base": list(_integ_grupos(cfg.get("integ_grupos"))) if cfg else None,
                  "scripts": [{k: s[k] for k in ("id", "rotulo", "tabela", "sql")}
                              for s in _integ_scripts(suf or "010", _cp_hoje(),
                                                      _integ_desde(cfg.get("integ_desde")),
                                                      banco, grupos,
                                                      datetime.now(TZ_SP),
                                                      cfg.get("integ_params") or {},
                                                      customer)]})


@app.post("/api/integracoes/<customer>/importar")
def api_integracoes_importar(customer):
    """Importa o resultado do script único do Compras × CP (CSV ou XLSX
    exportado do console TCloud) e grava a medição como uma coleta.

        POST /api/integracoes/TFCTQI00/importar?ambiente=producao   (multipart: arquivo)

    Não precisa do ⚙ Ambiente cadastrado: é o caminho de quando a REST da base
    ainda não está no painel."""
    erro, amb = _guarda_ambiente(customer, request.args.get("ambiente") or "producao", escrita=True)
    if erro:
        return erro
    if (d := deny_aba(customer, "integracoes")):
        return d
    f = request.files.get("arquivo")
    bruto, nome = (f.read(), f.filename or "") if f else (request.get_data(), "")
    if not bruto:
        return _err(400, "Arquivo vazio.")
    if len(bruto) > 20 * 1024 * 1024:
        return _err(413, "Arquivo maior que 20 MB — gere o script com um corte de data mais recente.")
    ini = time.time()
    cfg = _cfg_ambiente(customer, amb) or {}
    params = cfg.get("integ_params") or {}
    if not _com_cfg(customer, params)["filiais"]:
        return _err(409, f"{customer} não tem unidade implantada definida para o Compras × CP.")
    hoje = _cp_hoje()
    try:
        linhas = _com_linhas_arquivo(nome, bruto)
        blocos, meta, avisos = _com_importar_linhas(linhas, customer, hoje, params)
    except ValueError as e:
        _log_coleta(customer, amb, "integracoes", ini, False, bytes=len(bruto), erro=f"Importação: {e}")
        return _err(400, str(e))
    grupos = ("compras",)
    health = {"ok": False, "mensagem": "Importado de arquivo — sem healthcheck."}
    inds = _integ_indicadores(blocos, health, hoje, grupos, datetime.now(TZ_SP), params, customer)
    nivel = _integ_pior(i["nivel"] for i in inds)
    cc = _com_cfg(customer, params)
    blocos["_meta"] = {"desde": None, "grupos": list(grupos), "origem": "arquivo",
                       "arquivo": nome[:120] or None, "avisos": avisos,
                       "script_gerado_em": (meta or {}).get("GERADO_EM"),
                       "com_filiais": list(cc["filiais"]),
                       "com_inicio": cc["inicio"].isoformat() if cc["inicio"] else None}
    n_linhas = sum(len(b.get("linhas") or []) for k, b in blocos.items() if not k.startswith("_"))
    q("""insert into cockpit.integ_medicoes
           (customer, ambiente, duracao_ms, nivel, indicadores, blocos, health,
            environment, disparado_por)
         values (%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s,%s) returning id""",
      (customer, amb, int((time.time() - ini) * 1000), nivel,
       json.dumps(inds, ensure_ascii=False, default=str),
       json.dumps(blocos, ensure_ascii=False, default=str),
       json.dumps(health, ensure_ascii=False, default=str), "arquivo", current_user()),
      one=True)
    _log_coleta(customer, amb, "integracoes", ini, True, linhas=n_linhas, itens=len(inds),
                bytes=len(bruto), erro=("; ".join(["Importado de arquivo"] + avisos))[:1800])
    return _json({**_integ_payload(customer, amb), "importacao": {"linhas": n_linhas, "avisos": avisos,
                                                                   "arquivo": nome}})


@app.post("/api/integracoes/<customer>/coletar")
def api_integracoes_coletar(customer):
    """Roda os blocos na base pela REST, chama o healthcheck e grava a coleta.

        POST /api/integracoes/TFEHM600/coletar?ambiente=producao
    """
    erro, amb = _guarda_ambiente(customer, request.args.get("ambiente") or "producao",
                                 escrita=True)
    if erro:
        return erro
    if (d := deny_aba(customer, "integracoes")):
        return d
    cfg = _cfg_ambiente(customer, amb)
    if not cfg:
        return _err(404, f"Ambiente {amb} ainda não cadastrado para {customer} — "
                         "preencha a REST em ⚙ Ambiente (aba Cadastros) antes de coletar.")
    if not cfg.get("ativo"):
        return _err(409, f"Ambiente {amb} está inativo — reative antes de coletar.")
    suf = (cfg.get("sufixo") or "").strip()
    if not suf:
        return _err(409, "Informe o sufixo das tabelas no ⚙ Ambiente (ex.: 010) — "
                         "as tabelas das integrações (RJP/RUM/RJE, SF1/SDS, ZA3/ZA0/CN9) são lidas com ele.")

    ini = time.time()
    try:
        heads, auth, tok, tmo = _sessao_protheus(cfg, customer, amb)
    except RuntimeError as e:
        return _err(500, str(e))
    if not tok:
        return _err(409, "Sem token cadastrado para este ambiente — a REST da base "
                         "recusa a chamada sem o X-TSC-Token.")
    prazo = ini + tmo
    hoje = _cp_hoje()
    blocos, ambiente_srv, linhas_tot, conectou = {}, None, 0, False

    desde = _integ_desde(cfg.get("integ_desde"))
    grupos = _integ_grupos(cfg.get("integ_grupos"))
    params = cfg.get("integ_params") or {}
    scripts = _integ_scripts(suf, hoje, desde, cfg.get("banco"), grupos, datetime.now(TZ_SP), params,
                             customer)
    # Ordem: resumos → healthcheck → detalhes. Se o tempo acabar, falta a
    # lista, não o número.
    resumos = [s for s in scripts if not s.get("detalhe")]
    detalhes = [s for s in scripts if s.get("detalhe")]

    def roda(s):
        nonlocal ambiente_srv, linhas_tot, conectou
        t0 = time.time()
        resta = prazo - t0
        base = {"rotulo": s["rotulo"], "tabela": s["tabela"]}
        if resta < INTEG_TEMPO_MIN:
            blocos[s["id"]] = {**base, "ok": False, "linhas": [],
                               "erro": "Não lido: o tempo da coleta acabou antes deste bloco."}
            return
        # Variantes: a 1ª que a base aceitar vale (ex.: memo como BLOB → CLOB →
        # sem a mensagem). Tabela inexistente não tenta a próxima: nenhuma serve.
        falhas_var = []
        for k, sql in enumerate(s["sqls"]):
            resta = prazo - time.time()
            if k and resta < INTEG_TEMPO_MIN:
                break
            try:
                r = requests.post(f"{cfg['url_rest']}/query",
                                  json={"token": tok, "tipo": "integracoes", "sql": sql,
                                        "limite": s["limite"]},
                                  headers=heads, auth=auth,
                                  params={"empresa": cfg.get("empresa") or "01",
                                          "filial": cfg.get("filial") or "01"},
                                  timeout=max(5, int(resta)), verify=_verifica_tls(cfg))
                dados = _json_da_resposta(r)
            except requests.RequestException as e:
                if not conectou:
                    raise
                blocos[s["id"]] = {**base, "ok": False, "linhas": [], "erro": _motivo_rede(e)}
                return
            conectou = True
            if r.status_code < 400 and dados.get("ok"):
                break
            msg = dados.get("erro") or f"HTTP {r.status_code}: {_trecho(r)}"
            ausente, motivo = _integ_motivo(msg, s["tabela"])
            falhas_var.append(motivo)
            if ausente:
                break
        ms = int((time.time() - t0) * 1000)
        if r.status_code >= 400 or not dados.get("ok"):
            msg = dados.get("erro") or f"HTTP {r.status_code}: {_trecho(r)}"
            ausente, motivo = _integ_motivo(msg, s["tabela"])
            blocos[s["id"]] = {**base, "ok": False, "ausente": ausente, "erro": motivo,
                               "linhas": [], "ms": ms}
            return
        ambiente_srv = dados.get("environment") or ambiente_srv
        linhas = _integ_csv(dados.get("csv") or "")
        linhas_tot += len(linhas)
        # Resumo truncado é número errado: não vira indicador. Detalhe truncado
        # é lista parcial, e a tela diz isso.
        if dados.get("truncado") and not s.get("detalhe"):
            blocos[s["id"]] = {**base, "ok": False, "linhas": [], "ms": ms,
                               "erro": f"Resumo bateu o limite de {s['limite']} linhas — descartado."}
            return
        blocos[s["id"]] = {**base, "ok": True, "linhas": linhas, "ms": ms,
                           "truncado": bool(dados.get("truncado")), "limite": s["limite"],
                           "variante": k}
        if falhas_var:
            blocos[s["id"]]["aviso_variante"] = falhas_var[0][:300]

    try:
        for s in resumos:
            roda(s)
    except requests.RequestException as e:
        msg = f"Falha ao chamar a base: {_motivo_rede(e)} Timeout = {tmo}s."
        _log_coleta(customer, amb, "integracoes", ini, False, erro=msg)
        return _err(502, msg)

    # O healthcheck é do RH (Quírons): base sem o grupo RH não paga a chamada.
    if "rh" not in grupos:
        health = {"ok": False, "mensagem": "Grupo RH desligado nesta base."}
    elif prazo - time.time() >= INTEG_TEMPO_MIN:
        health = _integ_health(cfg, customer, amb, prazo - time.time())
    else:
        health = {"ok": False, "mensagem": "Não consultado: o tempo da coleta acabou."}
    for s in detalhes:
        roda(s)

    if not any(b.get("ok") for b in blocos.values()):
        msgs = "; ".join(f"{k}: {b.get('erro')}" for k, b in blocos.items())[:1800]
        _log_coleta(customer, amb, "integracoes", ini, False, erro=msgs)
        return _err(502, f"Nenhum bloco foi lido. {msgs}")

    bm = blocos.get("rum_motivos")
    if bm and bm.get("ok"):
        bm["resumo"] = _integ_motivos(bm["linhas"])
        bm["linhas"] = []                  # só o resumo vai para o histórico
    for ln in (blocos.get("tra_erros_msg") or {}).get("linhas") or []:
        ln["MENSAGEM"] = _tra_msg(ln.get("MENSAGEM"))     # BYTEA em hexa → texto
    bt = blocos.get("tra_erros")
    if bt and bt.get("ok"):
        bt["resumo"] = _tra_erros_resumo(blocos)
    _crm_anota_causas(blocos.get("crm_pendentes_lista"))
    _eai_anota_tipos(blocos, hoje, datetime.now(TZ_SP))
    inds = _integ_indicadores(blocos, health, hoje, grupos, datetime.now(TZ_SP), params, customer)
    nivel = _integ_pior(i["nivel"] for i in inds)
    # O corte usado fica GRAVADO com a coleta: trocar o corte depois não pode
    # fazer um número antigo parecer medido com a regra nova.
    blocos["_meta"] = {"desde": desde.isoformat() if desde else None, "grupos": list(grupos),
                       "tra_prazo": _tra_prazos(params)[0]}
    if "compras" in grupos:
        cc = _com_cfg(customer, params)
        blocos["_meta"]["com_filiais"] = list(cc["filiais"])
        blocos["_meta"]["com_inicio"] = cc["inicio"].isoformat() if cc["inicio"] else None
    duracao = int((time.time() - ini) * 1000)
    q("""insert into cockpit.integ_medicoes
           (customer, ambiente, duracao_ms, nivel, indicadores, blocos, health,
            environment, disparado_por)
         values (%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s,%s) returning id""",
      (customer, amb, duracao, nivel, json.dumps(inds, ensure_ascii=False, default=str),
       json.dumps(blocos, ensure_ascii=False, default=str),
       json.dumps(health, ensure_ascii=False, default=str), ambiente_srv, current_user()),
      one=True)
    falhas = [f"{k}: {b.get('erro')}" for k, b in blocos.items()
              if not k.startswith("_") and not b.get("ok")]
    _log_coleta(customer, amb, "integracoes", ini, True, http_status=200,
                linhas=linhas_tot, itens=len(inds),
                erro=("; ".join(falhas)[:1800] or None))
    return _json(_integ_payload(customer, amb))


# ── RADAR DE DEFINIÇÕES ─────────────────────────────────────────────────────
# Spec: docs/specs/2026-10-27-aba-radar.md · SQL: docs/sql/2026-10-27-radar.sql
# Camada INTERNA (separada da MIT006): itens por processo e por ligação da
# cadeia, evidências e a fila de PROPOSTAS que a leitura agendada grava. Nada
# muda num item sem alguém aprovar — a aprovação é a RPC
# cockpit.radar_aplicar_proposta(), a mesma que o radar.html do DashboardIndex usa.
# Portão: require_interno() + deny_customer() em TODA rota (o usuário do
# cliente nunca vê; a aba nem é liberável em Acessos).
RADAR_STATUS = ("aberta", "em_discussao", "decidida", "implementada", "cancelada")
RADAR_LADOS = ("TOTVS", "DIGITRO", "AMBOS")
RADAR_PRIOS = ("alta", "media", "baixa")
RADAR_TIPOS = ("definicao", "atividade")
# Campos que a tela pode gravar num item (o resto é do banco: código, datas, autor)
RADAR_CAMPOS = ("titulo", "contexto", "status", "tipo", "prioridade", "processo_id",
                "ligacao_id", "dono_lado", "dono_nome", "prazo", "bloqueia",
                "decisao", "task_ids", "mit006_ref",
                # 28/10/2026 — visão do cliente (aba Pendências): só sai o que
                # foi marcado, com o texto pensado para ele, nunca o contexto.
                "visivel_cliente", "texto_cliente", "retorno_cliente")


def _radar_gate(customer):
    if (d := require_interno()):
        return d
    return deny_customer(customer)


def _radar_campos(b, novo=False):
    """Valida e normaliza o que veio da tela. Devolve (dict, erro)."""
    out = {}
    for k in RADAR_CAMPOS:
        if k not in b:
            continue
        v = b[k]
        if isinstance(v, str):
            v = v.strip() or None
        if v is None and k in ("status", "dono_lado", "prioridade", "tipo", "processo_id"):
            continue          # colunas NOT NULL: vazio na tela = "não mexer"
        if k == "visivel_cliente":
            if v is None:
                continue          # NOT NULL: vazio = não mexer
            v = v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "sim", "s", "on")
        elif k == "task_ids":
            if isinstance(v, str):
                v = re.split(r"[,;\s]+", v)
            v = [str(x).strip() for x in (v or []) if str(x).strip()]
        elif k in ("processo_id", "ligacao_id"):
            v = int(v) if v not in (None, "") else None
        elif k == "status" and v not in RADAR_STATUS:
            return None, "Status inválido."
        elif k == "dono_lado" and v not in RADAR_LADOS:
            return None, "Dono (lado) inválido."
        elif k == "prioridade" and v not in RADAR_PRIOS:
            return None, "Prioridade inválida."
        elif k == "tipo" and v not in RADAR_TIPOS:
            return None, "Tipo inválido."
        elif k == "prazo" and v and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            return None, "Prazo inválido (use AAAA-MM-DD)."
        out[k] = v
    if (novo or "titulo" in out) and not out.get("titulo"):
        return None, "O título é obrigatório."
    if novo and not out.get("processo_id"):
        return None, "Escolha o processo."
    return out, None


def _radar_proc_ok(customer, *ids):
    ids = [i for i in ids if i]
    if not ids:
        return True
    r = q("select count(*) n from cockpit.radar_processos where customer=%s and id = any(%s)",
          (customer, ids), one=True)
    return r["n"] == len(set(ids))


@app.get("/api/radar/<customer>")
def api_radar(customer):
    """Tudo que a aba desenha numa ida só: taxonomia, itens (com aging),
    propostas pendentes e a última leitura agendada."""
    if (d := _radar_gate(customer)):
        return d
    procs = q("select * from cockpit.radar_processos where customer=%s and ativo order by ordem",
              (customer,))
    itens = q("select * from cockpit.vw_radar_itens where customer=%s", (customer,))
    props = q("select * from cockpit.radar_propostas where customer=%s and situacao='pendente' "
              "order by created_at, id", (customer,))
    ex = q("select * from cockpit.radar_execucoes where customer=%s order by iniciada_em desc limit 1",
           (customer,), one=True)
    return _json({"ok": True, "processos": procs, "itens": itens, "propostas": props,
                  "execucao": ex, "usuario": current_user()})


@app.get("/api/radar/<customer>/item/<int:item_id>/evidencias")
def api_radar_evidencias(customer, item_id):
    if (d := _radar_gate(customer)):
        return d
    rows = q("select e.* from cockpit.radar_evidencias e join cockpit.radar_itens i on i.id=e.item_id "
             "where i.customer=%s and e.item_id=%s order by e.ocorrido_em desc nulls last, e.id desc",
             (customer, item_id))
    return _json({"ok": True, "evidencias": rows})


@app.post("/api/radar/<customer>/item")
def api_radar_item_novo(customer):
    if (d := _radar_gate(customer)):
        return d
    campos, erro = _radar_campos(request.get_json(silent=True) or {}, novo=True)
    if erro:
        return _err(400, erro)
    if not _radar_proc_ok(customer, campos.get("processo_id"), campos.get("ligacao_id")):
        return _err(400, "Processo ou ligação não pertence a este cliente.")
    u = current_user()
    campos.update(customer=customer, created_by=u, updated_by=u)
    if campos.get("status") == "decidida":
        campos["decidida_em"] = date.today().isoformat()
    cols = list(campos)
    r = q(f"insert into cockpit.radar_itens ({', '.join(cols)}) values ({', '.join(['%s'] * len(cols))}) "
          "returning id, codigo", [campos[c] for c in cols], one=True)
    return _json({"ok": True, "id": r["id"], "codigo": r["codigo"]})


@app.post("/api/radar/<customer>/item/<int:item_id>")
def api_radar_item_salvar(customer, item_id):
    if (d := _radar_gate(customer)):
        return d
    atual = q("select id, decidida_em from cockpit.radar_itens where id=%s and customer=%s",
              (item_id, customer), one=True)
    if not atual:
        return _err(404, "Item não encontrado neste cliente.")
    campos, erro = _radar_campos(request.get_json(silent=True) or {})
    if erro:
        return _err(400, erro)
    if not campos:
        return _err(400, "Nada para salvar.")
    if not _radar_proc_ok(customer, campos.get("processo_id"), campos.get("ligacao_id")):
        return _err(400, "Processo ou ligação não pertence a este cliente.")
    if campos.get("status") == "decidida" and not atual["decidida_em"]:
        campos["decidida_em"] = date.today().isoformat()
    campos["updated_by"] = current_user()
    sets = ", ".join(f"{c}=%s" for c in campos)
    q(f"update cockpit.radar_itens set {sets} where id=%s and customer=%s returning id",
      [*campos.values(), item_id, customer], one=True)
    return _json({"ok": True})


@app.post("/api/radar/<customer>/item/<int:item_id>/evidencia")
def api_radar_evidencia_nova(customer, item_id):
    """Registro manual ('confirmado por telefone', 'Izabel respondeu no WhatsApp')."""
    if (d := _radar_gate(customer)):
        return d
    b = request.get_json(silent=True) or {}
    txt = (b.get("trecho") or "").strip()
    if not txt:
        return _err(400, "Escreva o que foi dito ou decidido.")
    if not q("select 1 from cockpit.radar_itens where id=%s and customer=%s", (item_id, customer), one=True):
        return _err(404, "Item não encontrado neste cliente.")
    u = current_user()
    q("insert into cockpit.radar_evidencias (item_id, fonte, fonte_ref, titulo, autor, ocorrido_em, link, trecho, created_by) "
      "values (%s,'manual',%s,'Registro manual',%s,now(),%s,%s,%s) returning id",
      (item_id, f"manual-{int(time.time() * 1000)}", u, (b.get("link") or "").strip() or None, txt[:4000], u), one=True)
    return _json({"ok": True})


@app.post("/api/radar/<customer>/proposta/<int:pid>/aprovar")
def api_radar_aprovar(customer, pid):
    """Aprova. Se a tela mandou `payload` (campos corrigidos antes de aprovar),
    ele substitui o proposto — só os campos conhecidos, validados."""
    if (d := _radar_gate(customer)):
        return d
    p = q("select id, payload from cockpit.radar_propostas where id=%s and customer=%s and situacao='pendente'",
          (pid, customer), one=True)
    if not p:
        return _err(404, "Proposta não encontrada ou já revisada.")
    b = request.get_json(silent=True) or {}
    if isinstance(b.get("payload"), dict):
        ed, erro = _radar_campos(b["payload"])
        if erro:
            return _err(400, erro)
        novo = {**(p["payload"] or {}), **ed}
        novo = {k: v for k, v in novo.items() if v not in (None, "", [])}
        if not _radar_proc_ok(customer, novo.get("processo_id"), novo.get("ligacao_id")):
            return _err(400, "Processo ou ligação não pertence a este cliente.")
        q("update cockpit.radar_propostas set payload=%s where id=%s returning id",
          (json.dumps(novo, ensure_ascii=False), pid), one=True)
    try:
        r = q("select cockpit.radar_aplicar_proposta(%s, %s) as item_id", (pid, current_user()), one=True)
    except psycopg2.Error as e:
        return _err(400, f"Não foi possível aplicar: {getattr(e.diag, 'message_primary', None) or e}")
    return _json({"ok": True, "item_id": r["item_id"]})


@app.post("/api/radar/<customer>/proposta/<int:pid>/rejeitar")
def api_radar_rejeitar(customer, pid):
    if (d := _radar_gate(customer)):
        return d
    if not q("select 1 from cockpit.radar_propostas where id=%s and customer=%s and situacao='pendente'",
             (pid, customer), one=True):
        return _err(404, "Proposta não encontrada ou já revisada.")
    mot = ((request.get_json(silent=True) or {}).get("motivo") or "").strip() or None
    q("select cockpit.radar_rejeitar_proposta(%s, %s, %s)", (pid, current_user(), mot), one=True)
    return _json({"ok": True})


# ── DIAGNÓSTICO DE SOBREVIVÊNCIA + PENDÊNCIAS DO CLIENTE ────────────────────
# Spec: docs/specs/2026-10-28-diagnostico-e-pendencias.md
# SQL:  docs/sql/2026-10-28-diagnostico-pendencias.sql
#
# Matriz PROCESSO × CAMADA (cadastro, movimento, contabilização, fluxo). Cada
# célula é a pior cor das verificações dela. Verificação = uma consulta Oracle
# na base do cliente (TSCMONITREST /query), uma comparação produção × teste
# das medições de Cadastros (monitcad) ou uma avaliação manual do consultor.
# Uma consulta POR verificação, em paralelo: campo ausente derruba só aquela.
DIAG_CAMADAS = ("cadastro", "movimento", "contabilizacao", "fluxo")
DIAG_CORES = ("verde", "amarelo", "vermelho", "cinza")
DIAG_TEMPO_MIN = 4
DIAG_PARALELO = 6
DIAG_CATALOGO_URL = os.environ.get(
    "DIAG_CATALOGO_URL",
    "https://raw.githubusercontent.com/regeswerlang-oss/ProjetosTotvsSC/main/docs/diagnostico/catalogo_padrao.json")
_RE_DIAG_TAB = re.compile(r"\{([A-Z][A-Z0-9]{2})\}")


def _diag_num(v):
    if v is None:
        return None
    s = str(v).strip().replace(",", ".")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _diag_status(regra, amb, valor, total):
    """Cor de UMA verificação. Função pura (testada em docs/testes/diag-back.py).

    modo zero      VALOR = registros com problema; 0 = verde; até `amarelo`
                   (fração do TOTAL, padrão 10%) = amarelo; acima = vermelho.
                   `teto: amarelo` = nunca passa de amarelo. TOTAL 0 = cinza.
    modo minimo    VALOR >= min = verde; >0 = amarelo; 0 = vermelho.
    modo cobertura VALOR/TOTAL (ou /meta) >= verde = verde; >= amarelo = amarelo.
    modo paridade  igual a cobertura (produção ÷ teste).
    modo info      só mostra o número.
    A regra pode ter um bloco por ambiente ({"producao": {"modo": "info"}})."""
    r = dict(regra or {})
    r.update((regra or {}).get(amb) or {})
    modo = r.get("modo", "zero")
    if modo == "info":
        return "info"
    if valor is None:
        return "cinza"
    if modo == "minimo":
        m = float(r.get("min", 1))
        return "verde" if valor >= m else ("amarelo" if valor > 0 else "vermelho")
    if modo in ("cobertura", "paridade"):
        base = r.get("meta") or total
        if not base:
            return "cinza"
        pct = valor / float(base)
        return "verde" if pct >= float(r.get("verde", 1)) else (
            "amarelo" if pct >= float(r.get("amarelo", 0.5)) else "vermelho")
    # zero
    if not total:
        return "verde" if valor == 0 and total is None else "cinza"
    if valor == 0:
        return "verde"
    cor = "amarelo" if valor / float(total) <= float(r.get("amarelo", 0.1)) else "vermelho"
    if r.get("teto") == "amarelo":
        cor = "amarelo"
    return cor


def _diag_sql(sql, sufixo):
    """{SB1} → SB1010. Só troca códigos de 3 caracteres em maiúsculas."""
    return _RE_DIAG_TAB.sub(lambda m: m.group(1) + (sufixo or ""), sql or "")


def _diag_monitcad(customer, tabela):
    """(produção, teste) da última medição de Cadastros de cada base."""
    rows = q("""select distinct on (m.ambiente) m.ambiente, t.realizado, m.data_medicao
                  from cockpit.monitcad_medicoes m
                  join cockpit.monitcad_tabelas t on t.medicao_id = m.id and t.tabela = %s
                 where m.customer = %s
                 order by m.ambiente, m.data_medicao desc""", (tabela, customer))
    d = {r["ambiente"]: r for r in rows}
    p, t = d.get("producao"), d.get("teste")
    return (_diag_num(p["realizado"]) if p else None, _diag_num(t["realizado"]) if t else None,
            f"produção {p['data_medicao'] if p else '—'} · teste {t['data_medicao'] if t else '—'}")


def _diag_coletar(customer, amb, disparado_por):
    """Roda as verificações de um ambiente e grava cockpit.diag_resultados.
    Devolve (payload, erro_http)."""
    from concurrent.futures import ThreadPoolExecutor
    cfg = _cfg_ambiente(customer, amb)
    checks = q("""select check_id, tipo, sql, regra from cockpit.diag_checks
                   where customer=%s and ativo and tipo in ('sql','monitcad') and %s = any(ambientes)
                   order by ordem""", (customer, amb))
    if not checks:
        return None, _err(409, f"Nenhuma verificação ativa para {customer} em {amb}.")
    ex = q("insert into cockpit.diag_execucoes (customer, ambiente, disparado_por) values (%s,%s,%s) "
           "returning id", (customer, amb, disparado_por), one=True)["id"]
    ini = time.time()
    res = []

    def grava(c, valor, total, amostra=None, erro=None, ms=None):
        st = "cinza" if erro else _diag_status(c["regra"], amb, valor, total)
        res.append((ex, customer, c["check_id"], amb, valor, total, st,
                    (amostra or None) and str(amostra)[:2000], (erro or None) and str(erro)[:1000], ms))

    for c in [c for c in checks if c["tipo"] == "monitcad"]:
        tab = (c["regra"] or {}).get("tabela")
        p, t, quando = _diag_monitcad(customer, tab)
        if p is None or t is None:
            grava(c, p, t, quando, "Sem medição de Cadastros nas duas bases para comparar.")
        else:
            grava(c, p, t, quando)

    sqls = [c for c in checks if c["tipo"] == "sql"]
    erro_geral = None
    if sqls:
        if not cfg or not cfg.get("ativo"):
            erro_geral = f"Ambiente {amb} não cadastrado ou inativo (⚙ Ambiente, aba Cadastros)."
        else:
            try:
                heads, auth, tok, tmo = _sessao_protheus(cfg, customer, amb)
            except RuntimeError as e:
                heads = tok = None
                erro_geral = str(e)
            if not erro_geral and not tok:
                erro_geral = "Sem token cadastrado para este ambiente (X-TSC-Token)."
        if erro_geral:
            for c in sqls:
                grava(c, None, None, None, erro_geral)
        else:
            prazo = ini + tmo
            suf = (cfg.get("sufixo") or "").strip()
            params = {"empresa": cfg.get("empresa") or "01", "filial": cfg.get("filial") or "01"}

            def roda(c):
                t0 = time.time()
                resta = prazo - t0
                if resta < DIAG_TEMPO_MIN:
                    return c, None, None, None, "Não lido: o tempo da coleta acabou.", 0
                try:
                    r = requests.post(f"{cfg['url_rest']}/query",
                                      json={"token": tok, "tipo": "diagnostico",
                                            "sql": _sql_execucao(_diag_sql(c["sql"], suf)), "limite": 5},
                                      headers=heads, auth=auth, params=params,
                                      timeout=max(5, int(resta)), verify=_verifica_tls(cfg))
                    dados = _json_da_resposta(r)
                except requests.RequestException as e:
                    return c, None, None, None, _motivo_rede(e), int((time.time() - t0) * 1000)
                ms = int((time.time() - t0) * 1000)
                if r.status_code >= 400 or not dados.get("ok"):
                    return c, None, None, None, dados.get("erro") or f"HTTP {r.status_code}: {_trecho(r)}", ms
                linhas = _integ_csv(dados.get("csv") or "")
                if not linhas:
                    return c, None, None, None, "A consulta não devolveu linha.", ms
                l0 = linhas[0]
                return c, _diag_num(l0.get("VALOR")), _diag_num(l0.get("TOTAL")), l0.get("AMOSTRA"), None, ms

            with ThreadPoolExecutor(max_workers=DIAG_PARALELO) as pool:
                for c, v, t, a, e, ms in pool.map(roda, sqls):
                    grava(c, v, t, a, e, ms)

    if res:
        with db() as cn, cn.cursor() as cur:
            execute_values(cur, """insert into cockpit.diag_resultados
                (execucao_id, customer, check_id, ambiente, valor, total, status, amostra, erro, ms) values %s""", res)
    falhas = sum(1 for x in res if x[8])
    execute("update cockpit.diag_execucoes set finalizada_em=now(), ok=%s, falhas=%s, erro=%s where id=%s",
            (len(res) - falhas, falhas, erro_geral, ex))
    _log_coleta(customer, amb, "diagnostico", ini, falhas < len(res), itens=len(res),
                erro=erro_geral or (f"{falhas} verificação(ões) com erro" if falhas else None))
    return {"ok": True, "execucao_id": ex, "ambiente": amb, "verificacoes": len(res), "falhas": falhas,
            "erro": erro_geral, "duracao_ms": int((time.time() - ini) * 1000)}, None


def _diag_payload(customer, completo=True):
    """Catálogo + último resultado por ambiente. `completo=False` é o recorte do
    cliente: sem SQL, amostra, nota, erro e só o que é visível ao cliente."""
    checks = q("select * from cockpit.diag_checks where customer=%s and ativo order by ordem", (customer,))
    ult = q("select check_id, ambiente, valor, total, status, amostra, erro, coletado_em, ms "
            "from cockpit.vw_diag_ultimo where customer=%s", (customer,))
    por = {}
    for u in ult:
        por.setdefault(u["check_id"], {})[u["ambiente"]] = u
    out = []
    for c in checks:
        r = por.get(c["check_id"], {})
        if c["tipo"] == "manual":
            r = {"producao": {"status": c["status_manual"] or "cinza", "coletado_em": c["avaliado_em"]}}
        principal = (c["ambientes"] or ["producao"])[0]
        item = {k: c[k] for k in ("check_id", "processo_prefixo", "camada", "titulo", "pergunta", "tipo",
                                  "impeditivo", "marco", "responsavel_lado", "ambientes")}
        item["principal"] = principal
        item["resultados"] = r
        item["status"] = (r.get(principal) or {}).get("status") or "cinza"
        if completo:
            item.update({k: c[k] for k in ("sql", "regra", "radar_codigos", "mit006_ids", "visivel_cliente",
                                           "status_manual", "nota", "avaliado_por", "avaliado_em", "ordem")})
        else:
            if not c["visivel_cliente"]:
                continue
            item["resultados"] = {a: {k: v.get(k) for k in ("valor", "total", "status", "coletado_em")}
                                  for a, v in r.items()}
        out.append(item)
    return out


def _diag_gate(customer):
    if (d := require_interno()):
        return d
    return deny_customer(customer)


@app.get("/api/diag/<customer>")
def api_diag(customer):
    """Tudo das visões Estratégico e Diagnóstico (aba Radar) numa ida só."""
    if (d := _diag_gate(customer)):
        return d
    procs = q("select id, nome, prefixo, grupo, ordem from cockpit.radar_processos "
              "where customer=%s and ativo and tipo='processo' order by ordem", (customer,))
    execs = q("""select distinct on (ambiente) * from cockpit.diag_execucoes where customer=%s
                 order by ambiente, iniciada_em desc""", (customer,))
    tickets = q("""select raw->>'id' as id, titulo, status_tasks, etapa_gap, aging_dias, ult_ocorr_at,
                          ult_ocorr_autor, left(ult_ocorr_texto, 300) as ult_ocorr_texto
                     from cockpit.tickets
                    where left(customer,6)=left(%s,6)
                      and status_tasks not in ('Resolvido','Cancelado','Fechado')
                    order by aging_dias desc nulls last""", (customer,))
    return _json({"ok": True, "processos": procs,
                  "marcos": q("select * from cockpit.diag_marcos where customer=%s order by ordem", (customer,)),
                  "checks": _diag_payload(customer),
                  "execucoes": execs,
                  "legado": q("select * from cockpit.diag_legado where customer=%s order by partidas desc", (customer,)),
                  "mit006": q("select * from cockpit.mit006_itens where customer=%s and ativo "
                              "order by nullif(regexp_replace(mit_id,'\\D','','g'),'')::int nulls last", (customer,)),
                  "tickets": tickets, "admin": is_admin(current_user())})


@app.post("/api/diag/<customer>/coletar")
def api_diag_coletar(customer):
    """POST /api/diag/000348D0/coletar?ambiente=teste — roda as consultas agora."""
    erro, amb = _guarda_ambiente(customer, request.args.get("ambiente") or "teste", escrita=True)
    if erro:
        return erro
    res, err = _diag_coletar(customer, amb, current_user())
    return err or _json(res)


@app.post("/api/diag/<customer>/check/<check_id>")
def api_diag_check(customer, check_id):
    """Avaliação manual (status + nota) — qualquer interno. SQL, regra e
    ativo só o admin: SQL mexe no que a base do cliente executa."""
    if (d := _diag_gate(customer)):
        return d
    b = request.get_json(silent=True) or {}
    sets, vals = [], []
    if "status_manual" in b:
        st = (b.get("status_manual") or "").strip() or None
        if st and st not in DIAG_CORES:
            return _err(400, "Status inválido.")
        sets += ["status_manual=%s", "avaliado_por=%s", "avaliado_em=now()"]
        vals += [st, current_user()]
    if "nota" in b:
        sets.append("nota=%s")
        vals.append((b.get("nota") or "").strip() or None)
    adm = {k: b[k] for k in ("sql", "regra", "ativo", "impeditivo", "visivel_cliente") if k in b}
    if adm and not is_admin(current_user()):
        return _err(403, "Só o admin altera SQL, regra ou visibilidade de uma verificação.")
    for k, v in adm.items():
        sets.append(f"{k}=%s")
        vals.append(json.dumps(v) if k == "regra" else v)
    if not sets:
        return _err(400, "Nada para gravar.")
    r = q(f"update cockpit.diag_checks set {', '.join(sets)}, updated_at=now() "
          "where customer=%s and check_id=%s returning check_id", (*vals, customer, check_id), one=True)
    return _json({"ok": True}) if r else _err(404, "Verificação não encontrada.")


@app.post("/api/diag/<customer>/catalogo")
def api_diag_catalogo(customer):
    """Atualiza as verificações SQL a partir do catálogo padrão do repositório
    (docs/diagnostico/catalogo_padrao.json). Não mexe no que é do cliente:
    impeditivo, marco, vínculos, avaliação manual e regra já personalizada."""
    if (d := _diag_gate(customer)):
        return d
    if not is_admin(current_user()):
        return _err(403, "Só o admin atualiza o catálogo.")
    try:
        cat = requests.get(DIAG_CATALOGO_URL, timeout=20).json()
    except Exception as e:
        return _err(502, f"Não consegui ler o catálogo: {e}")
    n = 0
    for c in cat:
        q("""insert into cockpit.diag_checks (customer, check_id, processo_prefixo, camada, titulo, pergunta,
                                              tipo, sql, regra, ambientes, ordem)
             values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
             on conflict (customer, check_id) do update set sql=excluded.sql, camada=excluded.camada,
                    processo_prefixo=excluded.processo_prefixo, tipo=excluded.tipo, updated_at=now()
             returning check_id""",
          (customer, c["check_id"], c["processo_prefixo"], c["camada"], c["titulo"], c.get("pergunta"),
           c.get("tipo", "sql"), c.get("sql"), json.dumps(c.get("regra") or {"modo": "zero"}),
           c.get("ambientes") or ["producao", "teste"], c.get("ordem") or 0), one=True)
        n += 1
    return _json({"ok": True, "verificacoes": n})


@app.route("/api/cron/diagnostico", methods=["GET", "POST"])
def api_cron_diagnostico():
    """Para agendamento futuro (pg_cron/pg_net com o Bearer do CRON_SECRET):
    GET /api/cron/diagnostico?customer=000348D0&ambiente=teste"""
    if not _cron_autorizado():
        return _err(401, "CRON_SECRET inválido ou ausente.")
    customer = (request.args.get("customer") or "").strip()
    amb = _amb_path(request.args.get("ambiente"))
    if not customer or not amb:
        return _err(400, "Informe customer e ambiente (producao|teste).")
    res, err = _diag_coletar(customer, amb, "cron")
    return err or _json(res)


@app.get("/api/pendencias/<customer>")
def api_pendencias(customer):
    """Aba Pendências e Retornos — a visão do CLIENTE (liberável em Acessos).
    Só sai o que foi pensado para ele: MIT006 (já é documento do cliente), itens
    do Radar com visivel_cliente e a prontidão do Diagnóstico sem SQL/amostra."""
    if (d := require_auth()):
        return d
    if (d := deny_aba(customer, "pendencias")):
        return d
    itens = q("""select codigo, tipo, coalesce(nullif(texto_cliente,''), titulo) as titulo, processo_nome,
                        processo_prefixo, dono_lado, dono_nome, status, prioridade, bloqueia, prazo,
                        retorno_cliente, decisao, decidida_em, aberta_em, dias_aberta, mit006_ref, task_ids
                   from cockpit.vw_radar_itens
                  where customer=%s and visivel_cliente and status <> 'cancelada'
                  order by processo_ordem, codigo""", (customer,))
    mit = q("""select mit_id, agrupador, modulo, pendencia, historico, go_nogo, criticidade, atribuicao,
                      status, resp_totvs, resp_cliente, data_abertura, documentos, tasks, processo_prefixo,
                      sincronizado_em
                 from cockpit.mit006_itens where customer=%s and ativo
                order by nullif(regexp_replace(mit_id,'\\D','','g'),'')::int nulls last""", (customer,))
    procs = q("select nome, prefixo, grupo, ordem from cockpit.radar_processos "
              "where customer=%s and ativo and tipo='processo' order by ordem", (customer,))
    return _json({"ok": True, "marcos": q("select marco, nome, data, descricao from cockpit.diag_marcos "
                                          "where customer=%s order by ordem", (customer,)),
                  "processos": procs, "itens": itens, "mit006": mit,
                  "checks": _diag_payload(customer, completo=False)})


# ── DOCUMENTAÇÃO (aba "documentos") ─────────────────────────────────────────
# Spec: docs/specs/2026-10-30-aba-documentacao.md · SQL: docs/sql/2026-10-30-documentacao.sql
#
# Casa única da documentação por processo. A navegação é a dos Processos
# Principais do Radar (cockpit.radar_processos) — mesma taxonomia, mesmo nome.
#
# TRÊS TRAVAS, e todas no servidor:
#   1. o TIPO define até onde o documento pode chegar (doc_tipos.nivel_max):
#      parecer, desenho técnico e registro interno nunca vão ao cliente;
#   2. só ADMIN libera ao cliente (visibilidade 'cliente');
#   3. o cliente só recebe a versão VIGENTE e liberada — _doc_payload recorta
#      os campos e a rota do arquivo confere de novo (link copiado não fura).
#
# Arquivo mora em bytea (doc_arquivos), deduplicado por sha256. Teto de 3,5 MB
# por arquivo: a função da Vercel não devolve corpo acima de 4,5 MB. PDF maior
# → comprimir (150 dpi) ou publicar como link externo.
DOC_FORMATOS = {
    "html": "text/html; charset=utf-8", "jpeg": "image/jpeg", "png": "image/png",
    "svg": "image/svg+xml", "pdf": "application/pdf",
    "md": "text/markdown; charset=utf-8", "txt": "text/plain; charset=utf-8",
}
DOC_EXT = {".html": "html", ".htm": "html", ".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png",
           ".svg": "svg", ".pdf": "pdf", ".md": "md", ".txt": "txt"}
DOC_VIS = ("rascunho", "consultoria", "cliente")
DOC_MAX_BYTES = 3_500_000
DOC_MAX_PACOTE = 4_400_000
# Formatos que executam script se abertos direto numa aba: vão com CSP sandbox
# (origem opaca — não leem cookie nem chamam /api com a sessão do usuário).
DOC_SANDBOX = {"html", "svg"}
DOC_CSP = ("sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox "
           "allow-modals allow-downloads allow-forms")


def _doc_formato(nome, url=None):
    """Formato pelo nome do arquivo. Sem extensão (as transcrições do Gemini
    chegam assim) vira txt; extensão desconhecida devolve None."""
    if url and not nome:
        return "link"
    ext = os.path.splitext((nome or "").strip().lower())[1]
    if not ext:
        return "txt"
    return DOC_EXT.get(ext)


def _doc_serie_slug(titulo):
    s = unicodedata.normalize("NFKD", titulo or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", s)).strip("-")[:80] or "documento"


def _doc_vis_erro(vis, nivel_max, admin):
    """None = pode. Ordem importa: a trava do TIPO vale até para admin."""
    if vis not in DOC_VIS:
        return "Visibilidade inválida."
    if vis == "cliente" and nivel_max != "cliente":
        return "Este tipo de documento é interno da consultoria — não pode ser liberado ao cliente."
    if vis == "cliente" and not admin:
        return "Só administrador libera documento para o cliente."
    return None


def _doc_data(v):
    v = (v or "").strip() if isinstance(v, str) else v
    if not v:
        return None, None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(v)):
        return None, "Data inválida (use AAAA-MM-DD)."
    return str(v), None


def _doc_ids(v):
    """processos chegam como lista, '1,2,3' ou JSON — devolve lista de int."""
    if isinstance(v, str):
        v = v.strip()
        if v.startswith("["):
            try:
                v = json.loads(v)
            except ValueError:
                v = []
        else:
            v = re.split(r"[,;\s]+", v)
    out = []
    for x in v or []:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            continue
    return sorted(set(out))


def _doc_cobertura(processos, series, tipos, dispensas):
    """Matriz processo × tipo obrigatório. Célula: 'ok' (tem versão vigente),
    'falta', 'dispensado'. Só processos (não ligações) entram. 'cliente' diz
    se ao menos uma versão vigente da célula já foi liberada ao cliente."""
    obrig = [t["codigo"] for t in tipos if t["obrigatorio"]]
    disp = {(d["processo_id"], d["tipo"]): d for d in dispensas}
    linhas = []
    for p in processos:
        if p.get("tipo") != "processo":
            continue
        cel, ok_n, req_n = {}, 0, 0
        for t in [x["codigo"] for x in tipos]:
            ss = [s for s in series if s["tipo"] == t and p["id"] in s["processos"]
                  and any(v["vigente"] for v in s["versoes"])]
            if ss:
                st = "ok"
            elif (p["id"], t) in disp:
                st = "dispensado"
            elif t in obrig:
                st = "falta"
            else:
                st = None
            if t in obrig and st != "dispensado":
                req_n += 1
                ok_n += st == "ok"
            if st:
                cel[t] = {"status": st, "series": [s["id"] for s in ss],
                          "cliente": any(v["vigente"] and v["visibilidade"] == "cliente"
                                         for s in ss for v in s["versoes"]),
                          "motivo": (disp.get((p["id"], t)) or {}).get("motivo")}
        linhas.append({"processo_id": p["id"], "celulas": cel, "ok": ok_n, "exigidos": req_n})
    return linhas


def _doc_recorte_cliente(series, tipos):
    """O que o CLIENTE recebe: só versão vigente + liberada + de tipo liberável,
    sem quem publicou, origem, nota interna nem histórico."""
    pode = {t["codigo"] for t in tipos if t["nivel_max"] == "cliente"}
    out = []
    for s in series:
        if s["tipo"] not in pode:
            continue
        vs = [{k: v[k] for k in ("id", "formato", "versao", "data_documento", "tamanho",
                                  "nome_arquivo", "url_externa", "liberado_em") if k in v}
              for v in s["versoes"] if v["vigente"] and v["visibilidade"] == "cliente"]
        if vs:
            out.append({k: s[k] for k in ("id", "serie", "tipo", "titulo", "descricao",
                                          "ordem", "processos")} | {"versoes": vs})
    return out


def _doc_load(customer, email):
    tipos = q("select codigo, nome, descricao, obrigatorio, nivel_max, formatos, ordem "
              "from cockpit.doc_tipos where ativo order by ordem")
    procs = q("select id, tipo, grupo, nome, prefixo, ordem, origem_id, destino_id "
              "from cockpit.radar_processos where customer=%s and ativo order by tipo desc, ordem",
              (customer,))
    series = q("""select s.id, s.serie, s.tipo, s.titulo, s.descricao, s.ordem, s.updated_at,
                         coalesce((select array_agg(sp.processo_id order by sp.processo_id)
                                     from cockpit.doc_serie_processos sp where sp.serie_id=s.id),
                                  '{}') as processos
                    from cockpit.doc_series s
                   where s.customer=%s and s.ativo order by s.ordem, s.titulo""", (customer,))
    vers = q("""select v.id, v.serie_id, v.formato, v.versao, v.data_documento, v.vigente,
                       v.visibilidade, v.url_externa, v.nome_arquivo, v.origem, v.nota,
                       v.publicado_por, v.publicado_em, v.liberado_por, v.liberado_em,
                       a.tamanho
                  from cockpit.doc_versoes v
                  join cockpit.doc_series s on s.id = v.serie_id
             left join cockpit.doc_arquivos a on a.id = v.arquivo_id
                 where s.customer=%s and s.ativo
                   and (v.visibilidade <> 'rascunho' or lower(coalesce(v.publicado_por,''))=%s)
              order by v.vigente desc, v.publicado_em desc""", (customer, (email or "").lower()))
    por = {}
    for v in vers:
        por.setdefault(v["serie_id"], []).append(v)
    for s in series:
        s["processos"] = list(s["processos"] or [])
        s["versoes"] = por.get(s["id"], [])
    series = [s for s in series if s["versoes"]]
    return tipos, procs, series


def _doc_serie_do_cliente(customer, serie_id):
    return q("select s.id, s.tipo, t.nivel_max from cockpit.doc_series s "
             "join cockpit.doc_tipos t on t.codigo=s.tipo where s.id=%s and s.customer=%s",
             (serie_id, customer), one=True)


def _doc_versao_do_cliente(customer, vid):
    return q("""select v.*, s.customer, s.tipo, s.titulo, t.nivel_max
                  from cockpit.doc_versoes v
                  join cockpit.doc_series s on s.id=v.serie_id
                  join cockpit.doc_tipos t on t.codigo=s.tipo
                 where v.id=%s and s.customer=%s and s.ativo""", (vid, customer), one=True)


def _doc_grava_arquivo(dados, formato):
    sha = hashlib.sha256(dados).hexdigest()
    r = q("""insert into cockpit.doc_arquivos (sha256, mime, tamanho, conteudo)
             values (%s,%s,%s,%s) on conflict (sha256) do nothing returning id""",
          (sha, DOC_FORMATOS.get(formato, "application/octet-stream"), len(dados),
           psycopg2.Binary(dados)), one=True)
    if not r:
        r = q("select id from cockpit.doc_arquivos where sha256=%s", (sha,), one=True)
    return r["id"], sha


def _doc_nova_versao(serie_id, formato, arquivo_id=None, url=None, versao=None, data=None,
                     vigente=True, vis="consultoria", nome=None, origem=None, nota=None, por=None):
    """Publica uma versão. Vigente = derruba a vigente anterior do MESMO formato
    (o HTML novo não tira a imagem do ar). Mesmo arquivo já publicado na série e
    formato não duplica: devolve a versão existente (importar duas vezes é seguro)."""
    if arquivo_id:
        ja = q("select id from cockpit.doc_versoes where serie_id=%s and formato=%s and arquivo_id=%s",
               (serie_id, formato, arquivo_id), one=True)
        if ja:
            return ja["id"], False
    if vigente:
        execute("update cockpit.doc_versoes set vigente=false, updated_at=now() "
                "where serie_id=%s and formato=%s and vigente", (serie_id, formato))
    r = q("""insert into cockpit.doc_versoes (serie_id, formato, versao, data_documento, vigente,
                visibilidade, arquivo_id, url_externa, nome_arquivo, origem, nota, publicado_por,
                liberado_por, liberado_em)
             values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, case when %s then now() end)
             returning id""",
          (serie_id, formato, versao, data, vigente, vis, arquivo_id, url, nome, origem, nota, por,
           por if vis == "cliente" else None, vis == "cliente"), one=True)
    execute("update cockpit.doc_series set updated_at=now() where id=%s", (serie_id,))
    return r["id"], True


def _doc_upsert_serie(customer, serie, tipo, titulo, descricao=None, processos=None, ordem=None, por=None):
    r = q("""insert into cockpit.doc_series (customer, serie, tipo, titulo, descricao, ordem, criado_por)
             values (%s,%s,%s,%s,%s,coalesce(%s,0),%s)
             on conflict (customer, serie) do update set
               tipo=excluded.tipo, titulo=excluded.titulo,
               descricao=coalesce(excluded.descricao, cockpit.doc_series.descricao),
               ordem=coalesce(%s, cockpit.doc_series.ordem), ativo=true, updated_at=now()
             returning id""", (customer, serie, tipo, titulo, descricao, ordem, por, ordem), one=True)
    if processos is not None:
        _doc_liga_processos(customer, r["id"], processos)
    return r["id"]


def _doc_liga_processos(customer, serie_id, ids):
    validos = {r["id"] for r in q("select id from cockpit.radar_processos where customer=%s and id = any(%s)",
                                  (customer, list(ids) or [0]))}
    execute("delete from cockpit.doc_serie_processos where serie_id=%s", (serie_id,))
    for pid in sorted(validos):
        execute("insert into cockpit.doc_serie_processos (serie_id, processo_id) values (%s,%s) "
                "on conflict do nothing", (serie_id, pid))


@app.get("/api/docs/<customer>")
def api_docs(customer):
    """Aba Documentação. Interno recebe tudo (histórico, visibilidade, matriz de
    cobertura, dispensas); o cliente recebe o recorte de _doc_recorte_cliente."""
    if (d := require_auth()):
        return d
    if (d := deny_aba(customer, "documentos")):
        return d
    email = current_user()
    interno = eh_interno()
    tipos, procs, series = _doc_load(customer, email)
    if not interno:
        series = _doc_recorte_cliente(series, tipos)
        usados = {p for s in series for p in s["processos"]}
        return _json({"ok": True, "interno": False,
                      "tipos": [t for t in tipos if t["nivel_max"] == "cliente"],
                      "processos": [p for p in procs if p["id"] in usados], "series": series})
    disp = q("select processo_id, tipo, motivo, dispensado_por, dispensado_em "
             "from cockpit.doc_dispensas where customer=%s", (customer,))
    return _json({"ok": True, "interno": True, "pode_liberar": is_admin(email),
                  "usuario": email, "max_bytes": DOC_MAX_BYTES, "max_pacote": DOC_MAX_PACOTE,
                  "tipos": tipos, "processos": procs, "series": series, "dispensas": disp,
                  "cobertura": _doc_cobertura(procs, series, tipos, disp)})


@app.get("/api/docs/<customer>/arquivo/<int:vid>")
def api_docs_arquivo(customer, vid):
    """Entrega o arquivo. Confere de NOVO o que o payload já recortou — o link
    pode ter sido copiado e aberto por quem não devia."""
    if (d := require_auth()):
        return d
    if (d := deny_aba(customer, "documentos")):
        return d
    v = _doc_versao_do_cliente(customer, vid)
    nao = _err(404, "Documento não encontrado.")
    if not v or not v["arquivo_id"]:
        return nao
    if v["visibilidade"] == "rascunho" and (v["publicado_por"] or "").lower() != (current_user() or "").lower():
        return nao
    if not eh_interno() and not (v["vigente"] and v["visibilidade"] == "cliente"
                                 and v["nivel_max"] == "cliente"):
        return nao
    a = q("select mime, conteudo from cockpit.doc_arquivos where id=%s", (v["arquivo_id"],), one=True)
    if not a:
        return nao
    nome = v["nome_arquivo"] or f"documento-{vid}"
    disp = "attachment" if request.args.get("baixar") else "inline"
    resp = Response(bytes(a["conteudo"]), mimetype=a["mime"].split(";")[0])
    resp.headers["Content-Type"] = a["mime"]
    resp.headers["Content-Disposition"] = (
        f"{disp}; filename=\"{_slug(nome) or 'documento'}\"; "
        f"filename*=UTF-8''{urllib.parse.quote(nome)}")
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, max-age=300"
    if v["formato"] in DOC_SANDBOX:
        resp.headers["Content-Security-Policy"] = DOC_CSP
    return resp


@app.post("/api/docs/<customer>/publicar")
def api_docs_publicar(customer):
    """Publica um arquivo (multipart 'arquivo') ou link ('url') numa série
    existente (serie_id) ou nova (titulo + tipo + processos)."""
    if (d := require_interno()):
        return d
    if (d := deny_customer(customer)):
        return d
    f = request.form
    email = current_user()
    url = (f.get("url") or "").strip() or None
    up = request.files.get("arquivo")
    if not up and not url:
        return _err(400, "Escolha um arquivo ou informe o link.")
    if url and not re.match(r"https?://", url):
        return _err(400, "O link precisa começar com http:// ou https://.")
    nome = (up.filename if up else None) or None
    formato = _doc_formato(nome, url)
    if not formato:
        return _err(400, "Formato não aceito. Use HTML, JPEG, PNG, SVG, PDF, MD ou TXT.")
    data, e = _doc_data(f.get("data_documento"))
    if e:
        return _err(400, e)
    sid = f.get("serie_id")
    if sid:
        s = _doc_serie_do_cliente(customer, int(sid))
        if not s:
            return _err(404, "Série não encontrada neste cliente.")
        serie_id, nivel_max = s["id"], s["nivel_max"]
    else:
        titulo = (f.get("titulo") or "").strip()
        tipo = q("select codigo, nivel_max from cockpit.doc_tipos where codigo=%s and ativo",
                 (f.get("tipo") or "",), one=True)
        if not titulo:
            return _err(400, "Dê um título ao documento.")
        if not tipo:
            return _err(400, "Escolha o tipo do documento.")
        procs = _doc_ids(f.get("processos"))
        if not procs:
            return _err(400, "Ligue o documento a pelo menos um processo.")
        slug = _doc_serie_slug(titulo)
        if q("select 1 from cockpit.doc_series where customer=%s and serie=%s", (customer, slug), one=True):
            slug = f"{slug}-{secrets.token_hex(2)}"
        serie_id = _doc_upsert_serie(customer, slug, tipo["codigo"], titulo,
                                     (f.get("descricao") or "").strip() or None, procs, por=email)
        nivel_max = tipo["nivel_max"]
    vis = f.get("visibilidade") or "consultoria"
    if (e := _doc_vis_erro(vis, nivel_max, is_admin(email))):
        return _err(400 if vis not in ("cliente",) else 403, e)
    arq = None
    if up:
        dados = up.read()
        if not dados:
            return _err(400, "Arquivo vazio.")
        if len(dados) > DOC_MAX_BYTES:
            return _err(413, f"Arquivo de {len(dados)/1e6:.1f} MB — o teto é {DOC_MAX_BYTES/1e6:.1f} MB. "
                             "Comprima o PDF (150 dpi) ou publique como link.")
        arq, _ = _doc_grava_arquivo(dados, formato)
    vid, novo = _doc_nova_versao(serie_id, formato, arq, url, (f.get("versao") or "").strip() or None,
                                 data, f.get("vigente", "1") not in ("0", "false"), vis, nome,
                                 None, (f.get("nota") or "").strip() or None, email)
    return _json({"ok": True, "serie_id": serie_id, "versao_id": vid, "novo": novo})


@app.post("/api/docs/<customer>/serie/<int:sid>")
def api_docs_serie(customer, sid):
    """Edita título, descrição, tipo e processos — ou arquiva (ativo=false)."""
    if (d := require_interno()):
        return d
    if (d := deny_customer(customer)):
        return d
    s = _doc_serie_do_cliente(customer, sid)
    if not s:
        return _err(404, "Série não encontrada neste cliente.")
    b = request.get_json(silent=True) or {}
    sets, vals = [], []
    if "titulo" in b:
        if not str(b["titulo"]).strip():
            return _err(400, "O título é obrigatório.")
        sets.append("titulo=%s"); vals.append(str(b["titulo"]).strip())
    if "descricao" in b:
        sets.append("descricao=%s"); vals.append(str(b["descricao"] or "").strip() or None)
    if "tipo" in b:
        t = q("select nivel_max from cockpit.doc_tipos where codigo=%s and ativo", (b["tipo"],), one=True)
        if not t:
            return _err(400, "Tipo inválido.")
        if t["nivel_max"] != "cliente" and q(
                "select 1 from cockpit.doc_versoes where serie_id=%s and visibilidade='cliente'", (sid,), one=True):
            return _err(409, "Há versão liberada ao cliente: recolha a liberação antes de mudar para um tipo interno.")
        sets.append("tipo=%s"); vals.append(b["tipo"])
    if "ativo" in b:
        sets.append("ativo=%s"); vals.append(bool(b["ativo"]))
    if sets:
        execute(f"update cockpit.doc_series set {', '.join(sets)}, updated_at=now() where id=%s", (*vals, sid))
    if "processos" in b:
        ids = _doc_ids(b["processos"])
        if not ids:
            return _err(400, "Ligue o documento a pelo menos um processo.")
        _doc_liga_processos(customer, sid, ids)
    return _json({"ok": True})


@app.post("/api/docs/<customer>/versao/<int:vid>")
def api_docs_versao(customer, vid):
    """Visibilidade, vigência, rótulo/nota — ou excluir (só admin)."""
    if (d := require_interno()):
        return d
    if (d := deny_customer(customer)):
        return d
    v = _doc_versao_do_cliente(customer, vid)
    if not v:
        return _err(404, "Versão não encontrada neste cliente.")
    email = current_user()
    b = request.get_json(silent=True) or {}
    if b.get("excluir"):
        if not is_admin(email):
            return _err(403, "Só administrador exclui versão.")
        execute("delete from cockpit.doc_versoes where id=%s", (vid,))
        return _json({"ok": True, "excluida": True})
    if "visibilidade" in b and b["visibilidade"] != v["visibilidade"]:
        vis = b["visibilidade"]
        if (e := _doc_vis_erro(vis, v["nivel_max"], is_admin(email))):
            return _err(403 if vis == "cliente" else 400, e)
        if v["visibilidade"] == "cliente" and not is_admin(email):
            return _err(403, "Só administrador recolhe uma liberação ao cliente.")
        execute("""update cockpit.doc_versoes set visibilidade=%s,
                     liberado_por=case when %s='cliente' then %s end,
                     liberado_em=case when %s='cliente' then now() end, updated_at=now()
                   where id=%s""", (vis, vis, email, vis, vid))
    if b.get("vigente") is True and not v["vigente"]:
        execute("update cockpit.doc_versoes set vigente=false, updated_at=now() "
                "where serie_id=%s and formato=%s and vigente", (v["serie_id"], v["formato"]))
        execute("update cockpit.doc_versoes set vigente=true, updated_at=now() where id=%s", (vid,))
    for k in ("versao", "nota"):
        if k in b:
            execute(f"update cockpit.doc_versoes set {k}=%s, updated_at=now() where id=%s",
                    (str(b[k] or "").strip() or None, vid))
    return _json({"ok": True})


@app.post("/api/docs/<customer>/dispensa")
def api_docs_dispensa(customer):
    """'Este processo não precisa deste tipo' (ex.: sem customização → sem MIT044)."""
    if (d := require_interno()):
        return d
    if (d := deny_customer(customer)):
        return d
    b = request.get_json(silent=True) or {}
    try:
        pid = int(b.get("processo_id"))
    except (TypeError, ValueError):
        return _err(400, "Processo inválido.")
    if not q("select 1 from cockpit.radar_processos where id=%s and customer=%s", (pid, customer), one=True):
        return _err(404, "Processo não encontrado neste cliente.")
    if not q("select 1 from cockpit.doc_tipos where codigo=%s", (b.get("tipo"),), one=True):
        return _err(400, "Tipo inválido.")
    if b.get("remover"):
        execute("delete from cockpit.doc_dispensas where customer=%s and processo_id=%s and tipo=%s",
                (customer, pid, b["tipo"]))
    else:
        motivo = str(b.get("motivo") or "").strip()
        if not motivo:
            return _err(400, "Diga o motivo da dispensa.")
        execute("""insert into cockpit.doc_dispensas (customer, processo_id, tipo, motivo, dispensado_por)
                   values (%s,%s,%s,%s,%s) on conflict (customer, processo_id, tipo)
                   do update set motivo=excluded.motivo, dispensado_por=excluded.dispensado_por,
                                 dispensado_em=now()""", (customer, pid, b["tipo"], motivo, current_user()))
    return _json({"ok": True})


@app.post("/api/docs/<customer>/processo")
def api_docs_processo(customer):
    """Cria um Processo Principal para o cliente que ainda não tem a taxonomia
    (é a mesma tabela do Radar — o processo aparece lá também)."""
    if (d := require_interno()):
        return d
    if (d := deny_customer(customer)):
        return d
    b = request.get_json(silent=True) or {}
    nome = str(b.get("nome") or "").strip()
    if not nome:
        return _err(400, "Dê um nome ao processo.")
    grupo = b.get("grupo") if b.get("grupo") in ("principal", "complementar") else "principal"
    prefixo = re.sub(r"[^A-Z0-9]", "", str(b.get("prefixo") or "").upper())[:4] or \
        re.sub(r"[^A-Z0-9]", "", _slug(nome).upper())[:3] or None
    r = q("""insert into cockpit.radar_processos (customer, tipo, grupo, nome, prefixo, ordem)
             values (%s,'processo',%s,%s,%s,
                     coalesce((select max(ordem) from cockpit.radar_processos where customer=%s),0)+10)
             on conflict (customer, tipo, nome) do update set ativo=true returning id""",
          (customer, grupo, nome, prefixo, customer), one=True)
    return _json({"ok": True, "id": r["id"]})


def _doc_manifesto(man, procs):
    """Valida o manifest.json do pacote. Processo por id, prefixo ou nome (de
    processo ou de ligação). Devolve (series, erros)."""
    chave = {}
    for p in procs:
        chave[str(p["id"])] = p["id"]
        if p.get("prefixo"):
            chave[p["prefixo"].upper()] = p["id"]
        chave[_slug(p["nome"])] = p["id"]
    erros, out = [], []
    for i, s in enumerate((man or {}).get("series") or []):
        rot = s.get("titulo") or f"série {i + 1}"
        ids, faltou = [], []
        for ref in s.get("processos") or []:
            pid = chave.get(str(ref).upper()) or chave.get(str(ref)) or chave.get(_slug(str(ref)))
            (ids if pid else faltou).append(pid or ref)
        if faltou:
            erros.append(f"{rot}: processo não encontrado ({', '.join(map(str, faltou))}).")
        if not s.get("titulo") or not s.get("tipo"):
            erros.append(f"{rot}: título e tipo são obrigatórios.")
        vs = []
        for v in s.get("versoes") or []:
            fmt = v.get("formato") or _doc_formato(v.get("arquivo"), v.get("url"))
            if fmt not in list(DOC_FORMATOS) + ["link"]:
                erros.append(f"{rot}: formato não aceito ({v.get('arquivo')}).")
                continue
            if v.get("data") and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(v["data"])):
                erros.append(f"{rot}: data inválida ({v['data']}).")
            vs.append({**v, "formato": fmt})
        if not vs:
            erros.append(f"{rot}: nenhuma versão.")
        out.append({**s, "serie": s.get("serie") or _doc_serie_slug(s.get("titulo")),
                    "processo_ids": sorted(set(ids)), "versoes": vs})
    if not out:
        erros.append("manifest.json sem séries.")
    return out, erros


@app.post("/api/docs/<customer>/pacote")
def api_docs_pacote(customer):
    """Importa um .zip com manifest.json + arquivos (até 4,4 MB por pacote).
    Idempotente: reimportar o mesmo pacote não duplica versão. Tudo entra
    como 'consultoria' — liberar ao cliente é sempre um ato explícito."""
    if (d := require_interno()):
        return d
    if (d := deny_customer(customer)):
        return d
    up = request.files.get("pacote")
    if not up:
        return _err(400, "Envie o pacote .zip.")
    try:
        z = zipfile.ZipFile(io.BytesIO(up.read()))
        man = json.loads(z.read("manifest.json").decode("utf-8"))   # na raiz do zip
    except (zipfile.BadZipFile, KeyError, ValueError) as e:
        return _err(400, f"Pacote inválido: {e}")
    procs = q("select id, nome, prefixo from cockpit.radar_processos where customer=%s and ativo", (customer,))
    series, erros = _doc_manifesto(man, procs)
    tipos = {r["codigo"] for r in q("select codigo from cockpit.doc_tipos where ativo")}
    erros += [f"{s.get('titulo')}: tipo '{s['tipo']}' não existe." for s in series if s.get("tipo") not in tipos]
    for s in series:
        for v in s["versoes"]:
            if v.get("arquivo") and v["arquivo"] not in z.namelist():
                erros.append(f"{s.get('titulo')}: arquivo ausente no zip ({v['arquivo']}).")
    if erros:
        return _err(400, " · ".join(erros))
    email, novos, iguais = current_user(), 0, 0
    for s in series:
        sid = _doc_upsert_serie(customer, s["serie"], s["tipo"], s["titulo"], s.get("descricao"),
                                s["processo_ids"], s.get("ordem"), email)
        for v in s["versoes"]:
            arq = None
            if v.get("arquivo"):
                dados = z.read(v["arquivo"])
                if len(dados) > DOC_MAX_BYTES:
                    return _err(413, f"{v['arquivo']}: acima de {DOC_MAX_BYTES/1e6:.1f} MB.")
                arq, _ = _doc_grava_arquivo(dados, v["formato"])
            _, criou = _doc_nova_versao(sid, v["formato"], arq, v.get("url"), v.get("versao"), v.get("data"),
                                        bool(v.get("vigente", True)), "consultoria",
                                        v.get("nome") or (v.get("arquivo") or "").split("/")[-1] or None,
                                        v.get("origem"), v.get("nota"), email)
            novos += criou
            iguais += not criou
    return _json({"ok": True, "series": len(series), "versoes_novas": novos, "ja_existiam": iguais})


# ── PLANO DE TRABALHO (aba "plano") ─────────────────────────────────────────
# Substitui a planilha de atividades do CP (Açosul - Plano de Trabalho Completo).
# Spec: docs/specs/2026-10-27-aba-plano-trabalho.md · SQL: docs/sql/2026-10-27-plano-trabalho.sql
#
# Atividades e cadastros moram na MESMA tabela (coluna tipo). As datas de
# protótipo/go-live NÃO ficam na linha: vêm de plano_marcos — eram iguais nas
# 97 linhas da Lista de Tarefas e foi assim que o go-live divergiu entre abas.
PLANO_STATUS = {
    "atividade": ("agendado", "em_andamento", "finalizado", "finalizado_restricoes", "cancelado"),
    "cadastro": ("nao_iniciado", "em_cadastro", "entregue", "validado", "nao_aplicavel"),
}
PLANO_STATUS_INICIAL = {"atividade": "agendado", "cadastro": "nao_iniciado"}
PLANO_FINALIZADOS = ("finalizado", "finalizado_restricoes")
PLANO_ABERTOS = {"atividade": ("agendado", "em_andamento"),
                 "cadastro": ("nao_iniciado", "em_cadastro")}
PLANO_MARCOS = ("base_liberada", "treinamentos", "prototipo", "go_live")

# De-para do texto da planilha. Chave normalizada por _norm_col.
PLANO_STATUS_DE = {
    "AGENDADO": "agendado", "PLANEJADO": "agendado", "": None,
    "EMANDAMENTO": "em_andamento", "INICIADO": "em_andamento", "EMEXECUCAO": "em_andamento",
    "FINALIZADO": "finalizado", "CONCLUIDO": "finalizado", "REALIZADO": "finalizado",
    "FINALIZADOCOMRESTRICOES": "finalizado_restricoes",
    "FINALIZADOCOMRESTRICAO": "finalizado_restricoes",
    "CONCLUIDOCOMRESTRICOES": "finalizado_restricoes",
    "CANCELADO": "cancelado",
    "NAOINICIADO": "nao_iniciado", "EMCADASTRO": "em_cadastro", "ENTREGUE": "entregue",
    "VALIDADO": "validado", "NAOAPLICAVEL": "nao_aplicavel", "NA": "nao_aplicavel",
}

# Cabeçalho das abas de módulo. "Produto da Atividade" (Financeiro/Faturamento)
# e "Produto" (PCP/Fiscal) coexistem NO MESMO ARQUIVO da Açosul.
PLANO_COLS_ATIV = {
    "SEQUENCIA": "sequencia", "SEQ": "sequencia", "ETAPA": "etapa",
    "TIPODEAGENDA": "tipo_agenda", "TIPOAGENDA": "tipo_agenda",
    "ATIVIDADE": "atividade", "DATADE": "data_de", "DATAINICIO": "data_de",
    "DATAATE": "data_ate", "DATAFIM": "data_ate",
    "NROHORAS": "horas", "NHORAS": "horas", "HORAS": "horas",
    "RESPONSAVEL": "lado", "USUARIOCONSULTOR": "usuario", "USUARIO": "usuario",
    "CONSULTOR": "usuario", "PRODUTODAATIVIDADE": "produto", "PRODUTO": "produto",
    "STATUS": "status", "OBSERVACOES": "observacoes", "OBSERVACAO": "observacoes",
}
PLANO_COLS_CAD = {
    "MODULO": "modulo", "CADASTROENTIDADEBASICA": "cadastro", "CADASTRO": "cadastro",
    "CONSULTOR": "consultor", "AMBIENTE": "ambiente",
    "BASELIBERADAAPARTIR": "base_liberada", "BASELIBERADA": "base_liberada",
    "DATALIMITETREINAMENTOS": "treinamentos", "DATALIMITEPROTOTIPO": "prototipo",
    "DATALIMITEGOLIVE": "go_live", "STATUS": "status", "OBSERVACOES": "observacoes",
}

# Campos que a tela grava. 'proprio' = consultor nas atividades/cadastros dele.
PLANO_CAMPOS = {
    "modulo": "txt", "ordem": "int", "status": "txt", "responsavel_lado": "txt",
    "responsavel_nome": "txt", "responsavel_email": "txt", "consultor_nome": "txt",
    "consultor_email": "txt", "observacoes": "txt", "sequencia": "int", "etapa": "txt",
    "tipo_agenda": "txt", "atividade": "txt", "data_de": "data", "data_ate": "data",
    "horas": "num", "produto": "txt", "motivo_restricao": "txt", "rotina": "txt",
    "entidade": "txt", "ambiente": "txt", "tabela": "txt",
}
PLANO_CAMPOS_PROPRIO = {"status", "observacoes", "motivo_restricao"}


def _plano_txt(v):
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _plano_num(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "."))
    except ValueError:
        return None


def _plano_int(v):
    n = _plano_num(v)
    return int(n) if n is not None else None


def _plano_status_de(v, tipo):
    """Status da planilha → domínio. Vazio vira o inicial do tipo; texto
    desconhecido também, mas volta como aviso (None no 2º elemento = ok)."""
    chave = _norm_col(str(v or ""))
    st = PLANO_STATUS_DE.get(chave)
    if st is None:
        return PLANO_STATUS_INICIAL[tipo], (None if not chave else f"status '{v}' desconhecido")
    if st not in PLANO_STATUS[tipo]:
        return PLANO_STATUS_INICIAL[tipo], f"status '{v}' não vale para {tipo}"
    return st, None


def _plano_modulo(nome_aba):
    return (nome_aba or "").strip().replace("_", "/")


def _plano_rotina(txt):
    """'MATA030 - Clientes' → ('MATA030', 'Clientes'). Sem o traço, tudo é entidade."""
    s = _plano_txt(txt) or ""
    m = re.match(r"^\s*([A-Za-z]{2,6}\d{2,4}[A-Za-z]?)\s*[-–—:]\s*(.+)$", s)
    if m:
        return m.group(1).upper(), m.group(2).strip()
    return None, s or None


def _plano_cabecalho(rows, obrigatorias, limite=12):
    """Índice da linha de cabeçalho: a primeira, entre as `limite` iniciais, que
    tem todas as colunas obrigatórias (normalizadas)."""
    for i, r in enumerate(rows[:limite]):
        nomes = {_norm_col(str(c)) for c in r if c not in (None, "")}
        if obrigatorias <= nomes:
            return i
    return None


def _plano_mapa_cols(header, aliases):
    mapa = {}
    for j, c in enumerate(header):
        k = aliases.get(_norm_col(str(c or "")))
        if k and k not in mapa:
            mapa[k] = j
    return mapa


def _plano_le_xlsx(dados):
    """{nome_aba: [linhas]} — só valores, cortando as linhas vazias do fim
    (as abas da planilha vêm formatadas até a linha 1000)."""
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(dados), data_only=True, read_only=True)
    except Exception as e:
        raise ValueError(f"Não consegui abrir o .xlsx: {e}")
    abas = {}
    for ws in wb.worksheets:
        linhas = []
        for r in ws.iter_rows(max_col=40, values_only=True):
            linhas.append(list(r))
        while linhas and not any(c not in (None, "") for c in linhas[-1]):
            linhas.pop()
        abas[ws.title] = linhas
    wb.close()
    return abas


def _plano_parse(abas, cliente_nome="", hoje=None):
    """Planilha do CP → itens. Função pura (recebe {aba: linhas}) para o teste
    rodar sem banco nem arquivo. Devolve atividades, cadastros, marcos sugeridos,
    avisos e quantas linhas foram ignoradas."""
    hoje = hoje or _cp_hoje()
    atividades, cadastros, avisos = [], [], []
    marcos_cont = {m: {} for m in PLANO_MARCOS}
    ignoradas = 0
    cli_norm = _norm_col(cliente_nome)

    for aba, rows in abas.items():
        # ── aba de cadastros (Lista de Tarefas) ─────────────────────────────
        hi = _plano_cabecalho(rows, {"CADASTROENTIDADEBASICA"})
        if hi is not None:
            header = rows[hi]
            mapa = _plano_mapa_cols(header, PLANO_COLS_CAD)
            # Responsável do cliente: a linha de cima traz as EMPRESAS sobre as
            # colunas (Açosul | Cortesul | Perfilados). Só a do cliente vale.
            col_resp, empresas = None, []
            if hi > 0:
                empresas = [(j, str(c).strip()) for j, c in enumerate(rows[hi - 1])
                            if c not in (None, "")]
                for j, nome in empresas:
                    n = _norm_col(nome)
                    if n and cli_norm and (cli_norm.startswith(n) or n.startswith(cli_norm)):
                        col_resp = j
                        break
            if col_resp is None:
                col_resp = next((j for j, c in enumerate(header)
                                 if _norm_col(str(c or "")).startswith("PESSOARESPONSAVEL")), None)
            ordem_mod = {}
            for r in rows[hi + 1:]:
                g = lambda k: r[mapa[k]] if k in mapa and mapa[k] < len(r) else None
                cad_txt = _plano_txt(g("cadastro"))
                if not cad_txt:
                    if any(c not in (None, "") for c in r):
                        ignoradas += 1
                    continue
                modulo = _plano_txt(g("modulo")) or "(sem módulo)"
                rotina, entidade = _plano_rotina(cad_txt)
                st, av = _plano_status_de(g("status"), "cadastro")
                if av:
                    avisos.append(f"{aba} · {cad_txt}: {av}")
                ordem_mod[modulo] = ordem_mod.get(modulo, 0) + 1
                resp = _plano_txt(r[col_resp]) if col_resp is not None and col_resp < len(r) else None
                # a MESMA rotina aparece em mais de uma linha (FISA170 tem cinco:
                # perfis, regras de base, TTDs, cBenef, ajuste) — a chave leva a entidade
                chave = f"C|{_norm_col(modulo)}|{rotina or ''}|{_norm_col(entidade)}"
                cadastros.append({
                    "tipo": "cadastro", "modulo": modulo, "ordem": ordem_mod[modulo],
                    "status": st, "rotina": rotina, "entidade": entidade,
                    "consultor_nome": _plano_txt(g("consultor")),
                    "responsavel_lado": "cliente", "responsavel_nome": resp,
                    "ambiente": _plano_txt(g("ambiente")),
                    # Base liberada e limite de treinamento VARIAM POR MÓDULO
                    # (Compras/Estoque/PCP/Fiscal vencem antes): são o período do
                    # cadastro, não marco do projeto.
                    "data_de": _proto_data(g("base_liberada")),
                    "data_ate": _proto_data(g("treinamentos")),
                    "observacoes": _plano_txt(g("observacoes")),
                    "origem_chave": chave, "inconsistencia": None,
                })
                for m in PLANO_MARCOS:
                    d = _proto_data(g(m))
                    if d:
                        marcos_cont[m][d] = marcos_cont[m].get(d, 0) + 1
            continue

        # ── abas de módulo (Plano de Trabalho) ──────────────────────────────
        hi = _plano_cabecalho(rows, {"ETAPA", "ATIVIDADE", "STATUS"})
        if hi is None:
            avisos.append(f"Aba '{aba}' ignorada: sem cabeçalho de atividades nem de cadastros.")
            continue
        mapa = _plano_mapa_cols(rows[hi], PLANO_COLS_ATIV)
        modulo = _plano_modulo(aba)
        ordem = 0
        vistos = set()
        for r in rows[hi + 1:]:
            g = lambda k: r[mapa[k]] if k in mapa and mapa[k] < len(r) else None
            atividade = _plano_txt(g("atividade"))
            if not atividade:
                # linha de total (só horas) e linhas vazias
                if any(c not in (None, "") for c in r):
                    ignoradas += 1
                continue
            ordem += 1
            seq = _plano_int(g("sequencia"))
            st, av = _plano_status_de(g("status"), "atividade")
            if av:
                avisos.append(f"{modulo} · {atividade[:50]}: {av}")
            lado_txt = _norm_col(str(g("lado") or ""))
            lado = None if not lado_txt else ("totvs" if lado_txt == "TOTVS" else "cliente")
            d_de, d_ate = _proto_data(g("data_de")), _proto_data(g("data_ate"))
            inc = None
            if st in PLANO_FINALIZADOS and d_de and d_de > hoje.isoformat():
                inc = f"Marcada como finalizada, mas começa em {d_de[8:10]}/{d_de[5:7]}/{d_de[:4]}."
            elif st == "finalizado_restricoes":
                inc = "Finalizada com restrições sem motivo registrado."
            chave_base = f"A|{_norm_col(modulo)}|{seq if seq is not None else 'o' + str(ordem)}"
            chave = chave_base
            n = 2
            while chave in vistos:          # sequência repetida na mesma aba
                chave = f"{chave_base}#{n}"
                n += 1
            vistos.add(chave)
            atividades.append({
                "tipo": "atividade", "modulo": modulo, "ordem": ordem, "sequencia": seq,
                "etapa": _plano_txt(g("etapa")), "tipo_agenda": _plano_txt(g("tipo_agenda")),
                "atividade": atividade, "data_de": d_de, "data_ate": d_ate,
                "horas": _plano_num(g("horas")), "responsavel_lado": lado,
                "responsavel_nome": _plano_txt(g("usuario")),
                "produto": _plano_txt(g("produto")), "status": st,
                "observacoes": _plano_txt(g("observacoes")),
                "origem_chave": chave, "inconsistencia": inc,
            })

    # Módulo do cadastro casado com o da aba de atividades: a Lista de Tarefas
    # diz "Estoque" e a aba se chama "Estoque_Custos". Só casa quando há UM
    # candidato que começa com o nome do cadastro — senão fica como veio.
    mods_ativ = {a["modulo"] for a in atividades}
    for c in cadastros:
        if c["modulo"] in mods_ativ:
            continue
        cand = [m for m in mods_ativ if _norm_col(m).startswith(_norm_col(c["modulo"]))]
        if len(cand) == 1:
            c["modulo"] = cand[0]
            c["origem_chave"] = "C|" + _norm_col(cand[0]) + "|" + c["origem_chave"].split("|", 2)[2]

    # Só vira marco a coluna com UMA data só (protótipo e go-live na Açosul).
    # Coluna que varia por módulo já está no período de cada cadastro.
    marcos = {m: next(iter(c)) for m, c in marcos_cont.items() if len(c) == 1}
    if not atividades and not cadastros:
        raise ValueError("Nenhuma atividade nem cadastro encontrado. A planilha precisa de "
                         "abas com as colunas Etapa/Atividade/Status ou "
                         "'Cadastro/Entidade Básica'.")
    return {"atividades": atividades, "cadastros": cadastros, "marcos": marcos,
            "avisos": avisos, "ignoradas": ignoradas}


def _plano_sem_acento(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _plano_resolve(nome, candidatos):
    """Nome da planilha → e-mail do login. Todo token do nome tem de aparecer no
    nome do login OU na parte local do e-mail ('Fabrício Andrade' casa com
    'fabricio.sandrade'). Dois candidatos = não adivinha (devolve None, True)."""
    toks = [t for t in _plano_sem_acento(nome).split() if len(t) >= 2]
    if not toks:
        return None, False
    achados = []
    for c in candidatos:
        alvo = _plano_sem_acento(c.get("nome") or "") + " " + \
            _plano_sem_acento((c.get("email") or "").split("@")[0])
        if all(t in alvo for t in toks):
            achados.append(c["email"])
    achados = sorted(set(achados))
    if len(achados) == 1:
        return achados[0], False
    return None, len(achados) > 1


def _plano_atrasado(it, marcos, hoje):
    """Derivado, nunca gravado: o item envelhece mesmo sem ninguém mexer."""
    h = hoje.isoformat() if hasattr(hoje, "isoformat") else str(hoje)
    if it.get("tipo") == "atividade":
        return bool(it.get("data_ate") and str(it["data_ate"]) < h
                    and it.get("status") in PLANO_ABERTOS["atividade"])
    prazo = it.get("data_ate") or marcos.get("prototipo")
    return bool(prazo and str(prazo) < h and it.get("status") in PLANO_ABERTOS["cadastro"])


def _plano_coage(campo, v):
    tipo = PLANO_CAMPOS[campo]
    if tipo == "txt":
        return _plano_txt(v)
    if tipo == "int":
        return _plano_int(v)
    if tipo == "num":
        return _plano_num(v)
    return _proto_data(v)


def _plano_valida(atual, mud, hoje):
    """Regras de gravação da TELA. `atual` = linha do banco, `mud` = só os campos
    que mudaram. Devolve (erro|None, reagendou). A importação NÃO passa por
    aqui — ela traz a planilha fiel e só aponta a inconsistência."""
    novo = {**atual, **mud}
    tipo = novo["tipo"]
    h = hoje.isoformat()
    if "status" in mud and novo["status"] not in PLANO_STATUS[tipo]:
        return f"Status '{novo['status']}' não vale para {tipo}.", False
    for c in ("atividade",) if tipo == "atividade" else ():
        if c in mud and not novo.get(c):
            return "A atividade precisa de descrição.", False
    if tipo == "cadastro" and ("rotina" in mud or "entidade" in mud) \
            and not (novo.get("rotina") or novo.get("entidade")):
        return "O cadastro precisa de rotina ou entidade.", False
    if novo.get("data_de") and novo.get("data_ate") and str(novo["data_ate"]) < str(novo["data_de"]):
        return "A data final é anterior à inicial.", False
    if tipo == "atividade":
        if ({"status", "data_de"} & set(mud)) and novo["status"] in PLANO_FINALIZADOS \
                and novo.get("data_de") and str(novo["data_de"]) > h:
            d = str(novo["data_de"])
            return (f"Não dá para finalizar uma atividade que começa em "
                    f"{d[8:10]}/{d[5:7]}/{d[:4]}."), False
        if ({"status", "motivo_restricao"} & set(mud)) \
                and novo["status"] == "finalizado_restricoes" and not novo.get("motivo_restricao"):
            return "Finalizado com restrições exige o motivo (o que ficou pendente).", False
    reag = (tipo == "atividade" and bool({"data_de", "data_ate"} & set(mud))
            and atual.get("status") not in PLANO_FINALIZADOS + ("cancelado",)
            and (atual.get("data_de") or atual.get("data_ate")) is not None)
    return None, reag


def _plano_serial(v):
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if hasattr(v, "as_integer_ratio") and not isinstance(v, (int, float)):
        return float(v)                       # Decimal
    return v


def _plano_row(r):
    return {k: _plano_serial(v) for k, v in dict(r).items()}


def plano_permissao(customer, email=None):
    """'tudo' | 'proprio' | None. Os dois eixos de sempre: perfil no SISTEMA
    (leitor nunca grava) × papel NESTE cliente. Decisão de 27/10/2026: o CP do
    cliente edita TUDO, igual ao CP TOTVS; consultor só os itens dele."""
    email = (email or effective_user() or "").lower()
    if not email:
        return None
    perfil = perfil_do(email)
    if perfil == "leitor":
        return None
    if eh_cp_totvs(customer, email):
        return "tudo"
    papel = papel_no_cliente(customer, email)
    if papel == "cp_cliente":
        return "tudo"
    if papel == "consultor" and perfil in PERFIS_INTERNOS:
        return "proprio"
    return None


def _plano_e_meu(it, email):
    e = (email or "").lower()
    return bool(e) and e in ((it.get("responsavel_email") or "").lower(),
                             (it.get("consultor_email") or "").lower())


def _plano_candidatos(customer):
    """Quem pode ser responsável: os logins liberados no cliente."""
    return q("""select lower(uc.email) as email, coalesce(u.nome, uc.email) as nome,
                       uc.papel, u.perfil
                  from cockpit.usuario_clientes uc
                  left join cockpit.usuarios_login u on lower(u.email) = lower(uc.email)
                 where uc.customer = %s and coalesce(u.ativo, true)
                 order by 2""", (customer,))


def _plano_marcos(customer, projeto):
    return {r["marco"]: r["data"].isoformat() for r in
            q("select marco, data from cockpit.plano_marcos where customer=%s and codigo_projeto=%s",
              (customer, projeto))}


def _plano_gate_escrita(customer):
    if (r := require_auth()):
        return r, None
    if (d := deny_aba(customer, "plano")):
        return d, None
    if effective_user() != current_user():
        return _err(409, "Saia da simulação ('ver como') antes de alterar o plano."), None
    perm = plano_permissao(customer)
    if not perm:
        return _err(403, "Você não tem permissão para alterar o plano deste projeto."), None
    return None, perm


@app.get("/api/plano/<customer>/<projeto>")
def api_plano(customer, projeto):
    if (r := require_auth()):
        return r
    if (d := deny_aba(customer, "plano")):
        return d
    hoje = _cp_hoje()
    marcos = _plano_marcos(customer, projeto)
    itens = [_plano_row(r) for r in q(
        """select * from cockpit.plano_itens
            where customer=%s and codigo_projeto=%s and ativo
            order by tipo, modulo, ordem, sequencia nulls last, created_at""",
        (customer, projeto))]
    eu = (effective_user() or "").lower()
    perm = plano_permissao(customer)
    for it in itens:
        it["atrasado"] = _plano_atrasado(it, marcos, hoje)
        it["meu"] = _plano_e_meu(it, eu)
        it["editavel"] = perm == "tudo" or (perm == "proprio" and it["meu"])
    imp = q("""select arquivo, por, em, criados, alterados, ignorados
                 from cockpit.plano_importacoes where customer=%s and codigo_projeto=%s
                order by em desc limit 1""", (customer, projeto), one=True)
    return _json({"ok": True, "hoje": hoje.isoformat(), "itens": itens, "marcos": marcos,
                  "permissao": perm, "eu": eu,
                  "papel": papel_no_cliente(customer),
                  "candidatos": [dict(c) for c in _plano_candidatos(customer)],
                  "ultima_importacao": _plano_row(imp) if imp else None,
                  "status": PLANO_STATUS, "marcos_ids": PLANO_MARCOS})


@app.post("/api/plano/<customer>/<projeto>/importar")
def api_plano_importar(customer, projeto):
    """Importa o xlsx do CP. Idempotente por origem_chave: reimportar atualiza o
    que veio da planilha, não apaga o que foi criado na tela e não inativa nada
    sozinho. Traz a planilha FIEL — o que violaria as regras vira inconsistência."""
    err, perm = _plano_gate_escrita(customer)
    if err:
        return err
    if perm != "tudo":
        return _err(403, "Importar é do CP (TOTVS ou do cliente).")
    arq = request.files.get("arquivo")
    dados = arq.read() if arq else request.get_data()
    nome = (arq.filename if arq else request.args.get("arquivo")) or None
    if not dados:
        return _err(400, "Envie o arquivo .xlsx do plano.")
    cli = q("select nome from cockpit.clientes where customer=%s", (customer,), one=True)
    if not cli:
        return _err(404, "Cliente não cadastrado no Cockpit.")
    try:
        parsed = _plano_parse(_plano_le_xlsx(dados), cli["nome"] or "")
    except ValueError as e:
        return _err(422, str(e))

    cands = [dict(c) for c in _plano_candidatos(customer)]
    sem_login, ambiguos = set(), set()

    def resolve(nome_):
        if not nome_:
            return None
        em, amb = _plano_resolve(nome_, cands)
        if not em:
            (ambiguos if amb else sem_login).add(nome_)
        return em

    itens = parsed["atividades"] + parsed["cadastros"]
    for it in itens:
        it["responsavel_email"] = resolve(it.get("responsavel_nome"))
        if it["tipo"] == "cadastro":
            it["consultor_email"] = resolve(it.get("consultor_nome"))

    por = current_user()
    existentes = {r["origem_chave"]: dict(r) for r in q(
        """select * from cockpit.plano_itens
            where customer=%s and codigo_projeto=%s and origem_chave is not null""",
        (customer, projeto))}
    # A TELA VENCE: campo que alguém já mudou na tela não volta ao valor da
    # planilha numa reimportação (senão reimportar o xlsx antigo desfaria o dia
    # de trabalho do CP sem ninguém perceber). Fica contado em "preservados".
    na_tela = {(str(r["item_id"]), r["campo"]) for r in q(
        """select distinct h.item_id, h.campo from cockpit.plano_itens_hist h
             join cockpit.plano_itens i on i.id = h.item_id
            where i.customer=%s and i.codigo_projeto=%s and h.origem='tela'""",
        (customer, projeto))}
    criados = alterados = preservados = 0
    vindos = set()
    with db() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        conn.autocommit = False
        for it in itens:
            chave = it["origem_chave"]
            vindos.add(chave)
            campos = {k: v for k, v in it.items() if k in PLANO_CAMPOS or k == "inconsistencia"}
            atual = existentes.get(chave)
            if not atual:
                cols = ["customer", "codigo_projeto", "tipo", "origem_chave",
                        "created_by", "updated_by"] + list(campos)
                vals = [customer, projeto, it["tipo"], chave, por, por] + list(campos.values())
                cur.execute(f"""insert into cockpit.plano_itens ({', '.join(cols)})
                                values ({', '.join(['%s'] * len(cols))}) returning id""", vals)
                iid = cur.fetchone()["id"]
                cur.execute("""insert into cockpit.plano_itens_hist (item_id, campo, de, para, por, origem)
                               values (%s, 'criado', null, %s, %s, 'importacao')""",
                            (iid, nome or "planilha", por))
                criados += 1
                continue
            mud = {}
            for k, v in campos.items():
                # e-mail resolvido à mão na tela não é apagado por uma planilha
                # que não sabe resolver o nome
                if k in ("responsavel_email", "consultor_email") and v is None:
                    continue
                if (str(atual["id"]), k) in na_tela:
                    if str(_plano_serial(atual.get(k)) if atual.get(k) is not None else "") != \
                            str(v if v is not None else ""):
                        preservados += 1
                    continue
                if str(_plano_serial(atual.get(k)) if atual.get(k) is not None else "") != \
                        str(v if v is not None else ""):
                    mud[k] = v
            if "inconsistencia" in mud and any((str(atual["id"]), c) in na_tela
                                               for c in ("status", "data_de", "motivo_restricao")):
                mud.pop("inconsistencia")       # a tela já resolveu; não ressuscita o ⚠
            if not mud and atual["ativo"]:
                continue
            sets = ", ".join(f"{k}=%s" for k in mud)
            cur.execute(f"""update cockpit.plano_itens set {sets + ', ' if sets else ''}
                            ativo=true, updated_by=%s, updated_at=now() where id=%s""",
                        list(mud.values()) + [por, atual["id"]])
            for k, v in mud.items():
                if k == "inconsistencia":
                    continue
                cur.execute("""insert into cockpit.plano_itens_hist (item_id, campo, de, para, por, origem)
                               values (%s, %s, %s, %s, %s, 'importacao')""",
                            (atual["id"], k, _plano_txt(_plano_serial(atual.get(k))),
                             _plano_txt(v), por))
            alterados += 1
        for m, d in parsed["marcos"].items():
            # o marco OFICIAL não é sobrescrito: o go-live da Lista de Tarefas
            # (17/12) não pode derrubar o que o CP definiu (virada 04/01/2027)
            cur.execute("""insert into cockpit.plano_marcos (customer, codigo_projeto, marco, data, updated_by)
                           values (%s, %s, %s, %s, %s) on conflict do nothing""",
                        (customer, projeto, m, d, por))
        ausentes = [{"chave": k, "descricao": v.get("atividade") or v.get("entidade") or v.get("rotina"),
                     "modulo": v.get("modulo")}
                    for k, v in existentes.items() if k not in vindos and v["ativo"]]
        resumo = {"avisos": parsed["avisos"],
                  "inconsistencias": [f"{i['modulo']} · {i.get('atividade') or i.get('entidade')}: "
                                      f"{i['inconsistencia']}" for i in itens if i.get("inconsistencia")],
                  "sem_login": sorted(sem_login), "ambiguos": sorted(ambiguos),
                  "ausentes": ausentes, "marcos_planilha": parsed["marcos"],
                  "preservados": preservados,
                  "atividades": len(parsed["atividades"]), "cadastros": len(parsed["cadastros"])}
        cur.execute("""insert into cockpit.plano_importacoes
                         (customer, codigo_projeto, arquivo, por, criados, alterados, ignorados, resumo)
                       values (%s, %s, %s, %s, %s, %s, %s, %s)""",
                    (customer, projeto, nome, por, criados, alterados, parsed["ignoradas"],
                     json.dumps(resumo, ensure_ascii=False)))
        conn.commit()
    return _json({"ok": True, "criados": criados, "alterados": alterados,
                  "ignorados": parsed["ignoradas"], **resumo})


@app.post("/api/plano/<customer>/<projeto>/item")
def api_plano_novo(customer, projeto):
    err, perm = _plano_gate_escrita(customer)
    if err:
        return err
    if perm != "tudo":
        return _err(403, "Criar item é do CP (TOTVS ou do cliente).")
    b = request.get_json(silent=True) or {}
    tipo = b.get("tipo")
    if tipo not in PLANO_STATUS:
        return _err(400, "tipo deve ser 'atividade' ou 'cadastro'.")
    campos = {k: _plano_coage(k, b[k]) for k in PLANO_CAMPOS if k in b}
    campos.setdefault("status", PLANO_STATUS_INICIAL[tipo])
    if not campos.get("modulo"):
        return _err(400, "Informe o módulo.")
    base = {"tipo": tipo, "status": campos["status"], "data_de": None, "data_ate": None}
    erro, _ = _plano_valida(base, campos, _cp_hoje())
    if not erro and tipo == "atividade" and not campos.get("atividade"):
        erro = "A atividade precisa de descrição."
    if not erro and tipo == "cadastro" and not (campos.get("rotina") or campos.get("entidade")):
        erro = "O cadastro precisa de rotina ou entidade."
    if erro:
        return _err(422, erro)
    if "ordem" not in campos:
        mx = q("""select coalesce(max(ordem), 0) m from cockpit.plano_itens
                   where customer=%s and codigo_projeto=%s and tipo=%s and modulo=%s""",
               (customer, projeto, tipo, campos["modulo"]), one=True)
        campos["ordem"] = (mx["m"] or 0) + 1
    por = current_user()
    cols = ["customer", "codigo_projeto", "tipo", "created_by", "updated_by"] + list(campos)
    row = q(f"""insert into cockpit.plano_itens ({', '.join(cols)})
                values ({', '.join(['%s'] * len(cols))}) returning *""",
            [customer, projeto, tipo, por, por] + list(campos.values()), one=True)
    execute("""insert into cockpit.plano_itens_hist (item_id, campo, de, para, por, origem)
               values (%s, 'criado', null, 'tela', %s, 'tela')""", (row["id"], por))
    return _json({"ok": True, "item": _plano_row(row)})


def _plano_item_dono(iid):
    """O customer vem do ITEM, nunca da URL: é ele que diz de quem é a linha."""
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", iid or ""):
        return None
    return q("select * from cockpit.plano_itens where id=%s", (iid,), one=True)


@app.post("/api/plano/item/<iid>")
def api_plano_item(iid):
    it = _plano_item_dono(iid)
    if not it:
        return _err(404, "Item não encontrado.")
    err, perm = _plano_gate_escrita(it["customer"])
    if err:
        return err
    it = dict(it)
    eu = (current_user() or "").lower()
    b = request.get_json(silent=True) or {}
    pedidos = {k: _plano_coage(k, v) for k, v in b.items() if k in PLANO_CAMPOS}
    if perm == "proprio":
        if not _plano_e_meu(it, eu):
            return _err(403, "Você só altera as atividades e cadastros em que é o responsável.")
        fora = set(pedidos) - PLANO_CAMPOS_PROPRIO
        if fora:
            return _err(403, "Consultor altera só status e observações. Campo(s) recusado(s): "
                             + ", ".join(sorted(fora)))
    mud = {k: v for k, v in pedidos.items()
           if str(_plano_serial(it.get(k)) if it.get(k) is not None else "") != str(v if v is not None else "")}
    if not mud:
        return _json({"ok": True, "item": _plano_row(it), "sem_mudanca": True})
    erro, reag = _plano_valida(it, mud, _cp_hoje())
    if erro:
        return _err(422, erro)
    if reag:
        mud["qtd_reagendamentos"] = (it.get("qtd_reagendamentos") or 0) + 1
    # saiu pela tela passando nas regras → a inconsistência da importação acabou
    mud["inconsistencia"] = None
    with db() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        conn.autocommit = False
        sets = ", ".join(f"{k}=%s" for k in mud)
        cur.execute(f"""update cockpit.plano_itens set {sets}, updated_by=%s, updated_at=now()
                        where id=%s returning *""", list(mud.values()) + [eu, iid])
        novo = cur.fetchone()
        for k, v in mud.items():
            if k in ("inconsistencia", "qtd_reagendamentos"):
                continue
            cur.execute("""insert into cockpit.plano_itens_hist (item_id, campo, de, para, por, origem)
                           values (%s, %s, %s, %s, %s, 'tela')""",
                        (iid, k, _plano_txt(_plano_serial(it.get(k))), _plano_txt(_plano_serial(v)), eu))
        conn.commit()
    out = _plano_row(novo)
    out["atrasado"] = _plano_atrasado(out, _plano_marcos(it["customer"], it["codigo_projeto"]), _cp_hoje())
    out["meu"] = _plano_e_meu(out, eu)
    out["editavel"] = perm == "tudo" or out["meu"]
    return _json({"ok": True, "item": out, "reagendou": reag})


@app.post("/api/plano/item/<iid>/inativar")
def api_plano_inativar(iid):
    it = _plano_item_dono(iid)
    if not it:
        return _err(404, "Item não encontrado.")
    err, perm = _plano_gate_escrita(it["customer"])
    if err:
        return err
    if perm != "tudo":
        return _err(403, "Remover item é do CP (TOTVS ou do cliente).")
    por = current_user()
    execute("update cockpit.plano_itens set ativo=false, updated_by=%s, updated_at=now() where id=%s",
            (por, iid))
    execute("""insert into cockpit.plano_itens_hist (item_id, campo, de, para, por, origem)
               values (%s, 'ativo', 'true', 'false', %s, 'tela')""", (iid, por))
    return _json({"ok": True})


@app.get("/api/plano/item/<iid>/hist")
def api_plano_hist(iid):
    if (r := require_auth()):
        return r
    it = _plano_item_dono(iid)
    if not it:
        return _err(404, "Item não encontrado.")
    if (d := deny_aba(it["customer"], "plano")):
        return d
    rows = q("""select h.campo, h.de, h.para, h.por, h.origem, h.em,
                       coalesce(u.nome, h.por) as por_nome
                  from cockpit.plano_itens_hist h
                  left join cockpit.usuarios_login u on lower(u.email) = lower(h.por)
                 where h.item_id=%s order by h.em desc, h.id desc""", (iid,))
    return _json({"ok": True, "hist": [_plano_row(r) for r in rows]})


@app.post("/api/plano/<customer>/<projeto>/marcos")
def api_plano_marcos(customer, projeto):
    err, perm = _plano_gate_escrita(customer)
    if err:
        return err
    if perm != "tudo":
        return _err(403, "Marcos são do CP (TOTVS ou do cliente).")
    b = (request.get_json(silent=True) or {}).get("marcos") or {}
    por = current_user()
    for m, v in b.items():
        if m not in PLANO_MARCOS:
            return _err(400, f"Marco desconhecido: {m}")
        d = _proto_data(v)
        if d:
            execute("""insert into cockpit.plano_marcos (customer, codigo_projeto, marco, data, updated_by)
                       values (%s, %s, %s, %s, %s)
                       on conflict (customer, codigo_projeto, marco)
                       do update set data=excluded.data, updated_by=excluded.updated_by, updated_at=now()""",
                    (customer, projeto, m, d, por))
        else:
            execute("delete from cockpit.plano_marcos where customer=%s and codigo_projeto=%s and marco=%s",
                    (customer, projeto, m))
    return _json({"ok": True, "marcos": _plano_marcos(customer, projeto)})


# ── CONFIGURADOR DE TRIBUTOS (FISA170) ──────────────────────────────────────
# Spec: docs/specs/2026-10-30-aba-tributos.md · SQL: docs/sql/2026-10-30-tributos.sql
# Aba "Tributos": o Configurador de Tributos lido nas DUAS bases (Produção e
# Teste) pela mesma REST TSCMONITREST (/tscmonit/query, só SELECT) e comparado
# registro a registro. Responde três perguntas, nesta ordem:
#   1. O que está em Teste e ainda não subiu para a Produção (e o contrário)?
#   2. O que existe mas não funciona (referência quebrada, vencida, "em teste")?
#   3. O que falta para a Reforma (CBS/IBS), por filial?
# A coleta é FASEADA: a função da Vercel morre em 60 s e são ~40 tabelas por
# base. A 1ª chamada lê o dicionário e as quantidades; as seguintes leem o
# conteúdo das tabelas de cadastro até acabar o tempo, e devolvem o que falta.
# O front repete a chamada enquanto houver tabela pendente.

# código: (rótulo, grupo, tipo) — 'cad' = conteúdo lido e comparado;
# 'mov' = só quantidade (cálculo, escrituração por item, apuração).
TRIB_TABELAS = {
    "F2E": ("Cadastro de Tributo", "tributos", "cad"),
    "F2C": ("Tributos De/Para", "tributos", "cad"),
    "F20": ("Perfis Tributários", "perfis", "cad"),
    "F21": ("Perfil Origem/Destino", "perfis", "cad"),
    "F22": ("Perfil de Participante", "perfis", "cad"),
    "F23": ("Perfil de Operação", "perfis", "cad"),
    "F24": ("Perfil de Produto", "perfis", "cad"),
    "F25": ("Perfil Produto × Origem", "perfis", "cad"),
    "F26": ("Perfil Tipo de Operação", "perfis", "cad"),
    "CIO": ("Cód. Serviço do Perfil de Operação", "perfis", "cad"),
    "F27": ("Regra de Base de Cálculo", "regras", "cad"),
    "F28": ("Regra de Alíquota", "regras", "cad"),
    "F29": ("Unidade de Referência Fiscal", "regras", "cad"),
    "F2A": ("Valores da URF", "regras", "cad"),
    "CIN": ("Fórmulas", "regras", "cad"),
    "F2B": ("Regra de Cálculo — Documentos Fiscais", "regras", "cad"),
    "CIQ": ("Tabela Progressiva", "regras", "cad"),
    "CIR": ("Itens da Tabela Progressiva", "regras", "cad"),
    "CIS": ("Regra por NCM — Cabeçalho", "ncm", "cad"),
    "CIT": ("Tributo × Regra (NCM)", "ncm", "cad"),
    "CIU": ("Regra Adicional por NCM", "ncm", "cad"),
    "CIV": ("Regra por Dependentes", "regras", "cad"),
    "CIX": ("Regra de ISS — Cabeçalho", "iss", "cad"),
    "CIY": ("Alíquota de ISS por Município", "iss", "cad"),
    "CJ0": ("CST — Cabeçalho", "escrituracao", "cad"),
    "CJ1": ("CST — Item", "escrituracao", "cad"),
    "CJ2": ("Regra de Escrituração", "escrituracao", "cad"),
    "CJ4": ("Regra de Guia de Recolhimento", "apuracao", "cad"),
    "CJ5": ("Regra de Código de Receita", "apuracao", "cad"),
    "CJ6": ("Código de Receita por Estado", "apuracao", "cad"),
    "CJ7": ("Mod. Documento × Código de Receita", "apuracao", "cad"),
    "CJ8": ("Cadastro de Mensagem", "escrituracao", "cad"),
    "CJ9": ("Regra de Ajuste de Lançamento", "escrituracao", "cad"),
    "CJA": ("Itens da Regra de Ajuste", "escrituracao", "cad"),
    "F2G": ("Regra de Apuração", "apuracao", "cad"),
    "F2N": ("Regras de Título da Apuração", "apuracao", "cad"),
    "F2D": ("Tributos Calculados (por item de NF)", "movimento", "mov"),
    "F2F": ("Títulos de Tributos × NF", "movimento", "mov"),
    "CJ3": ("Escrituração por Item", "movimento", "mov"),
    "CJL": ("Mensagens Decodificadas", "movimento", "mov"),
    "CJM": ("Controle de Estorno ICMS", "movimento", "mov"),
    "F2H": ("Apuração Tributo Genérico", "movimento", "mov"),
    "F2I": ("Saldos da Apuração", "movimento", "mov"),
    "F2J": ("Resumo da Apuração por Regra", "movimento", "mov"),
    "F2K": ("Resumo Analítico", "movimento", "mov"),
    "F2L": ("Títulos da Apuração", "movimento", "mov"),
    "F2M": ("Ajustes da Apuração", "movimento", "mov"),
    # Classificação Tributária by Systax — alimenta perfis e regras (F2B_ORIGEM = 2)
    "CJK": ("Enquadramento de Participante (Systax)", "classificador", "cad"),
    "CJH": ("Natureza de Operação do Classificador", "classificador", "cad"),
    "CJF": ("Natureza de Operação × CFOP (Classificador)", "classificador", "cad"),
    "CJE": ("Configuração do Classificador", "classificador", "cad"),
    "CIZ": ("Código de Serviço Federal", "classificador", "cad"),
}
TRIB_GRUPOS = (("tributos", "Tributos"), ("perfis", "Perfis"), ("regras", "Regras de cálculo"),
               ("ncm", "Regras por NCM"), ("iss", "ISS"), ("escrituracao", "Escrituração e CST"),
               ("apuracao", "Apuração e guias"), ("classificador", "Classificação Tributária (Systax)"),
               ("movimento", "Uso (movimento)"))
TRIB_LIMITE = 5000            # linhas por tabela; acima disso a lista vem parcial
TRIB_MEMO_N = 1000            # bytes lidos de cada memo (fórmulas)
TRIB_ITENS_MAX = 1500         # itens "iguais" devolvidos por tabela (os diferentes vão todos)
TRIB_HISTORICO = 6            # coletas guardadas por base
# Coluna técnica nunca entra na comparação: o DBAccess e o log de usuário mudam
# de base para base sem que a regra mude.
_TRIB_TECNICAS = {"R_E_C_N_O_", "R_E_C_D_E_L_", "D_E_L_E_T_", "S_T_A_M_P_", "I_N_S_D_T_"}
_TRIB_RE_LOG = re.compile(r"_USERG[IA]$|_USERL?G[IA]$|_USRLG[IA]$")
# Carimbo de alteração e hash: mudam sem a regra mudar — fora da comparação.
_TRIB_RE_CARIMBO = re.compile(r"_(DTALT|HRALT|CHVMD5)$")
_TRIB_MEMO_TIPOS = {"BLOB", "CLOB", "NCLOB", "LONG", "LONG RAW", "IMAGE", "TEXT", "NTEXT",
                    "VARBINARY", "BYTEA"}
# Chave de negócio preferida (quando as colunas existem). O SIX ordem 1 é o
# plano B; ID técnico (FWUUID) nunca vale como chave — muda de base para base.
TRIB_CHAVE = {
    "F2E": ["TRIB"], "F2B": ["REGRA", "VIGINI"], "F20": ["CODIGO", "TIPO"],
    "F27": ["CODIGO"], "F28": ["CODIGO"], "F29": ["CODIGO"], "CJ2": ["CODIGO"],
    "CIN": ["CODIGO"], "CJ8": ["CODIGO"], "CIS": ["CODIGO"], "CIX": ["CODIGO"],
    "CJ0": ["CODIGO"], "CJ5": ["CODIGO"], "CJ4": ["CODIGO"], "CJ9": ["CODIGO"],
    "F2G": ["CODIGO"], "CIQ": ["CODIGO"], "CJK": ["CODIGO"], "CJH": ["COD"],
    "CJE": ["PARAM"], "F2C": ["CODIGO"], "CJ1": ["CODCAB", "CST"], "CJK": ["CODIGO", "TIPO"],
}
TRIB_VENCE_DIAS = 90          # regra vigente que termina dentro deste prazo vira alerta
# Referências da Regra de Cálculo (F2B) → cadastro que precisa existir.
# Só são checadas quando as duas colunas existem na base. O 6º item filtra o
# destino: o perfil é um só cadastro (F20) com o TIPO dizendo de quê — o mesmo
# código TPP001 existe como participante (02) e como produto (04) na Dígitro.
TRIB_REFS = (
    ("F2B", "TRIB", "F2E", "TRIB", "Tributo", None),
    ("F2B", "RBASE", "F27", "CODIGO", "Regra de base", None),
    ("F2B", "RBASES", "F27", "CODIGO", "Base auxiliar", None),
    ("F2B", "RALIQ", "F28", "CODIGO", "Regra de alíquota", None),
    ("F2B", "PEROD", "F20", "CODIGO", "Perfil origem/destino", ("F20_TIPO", "01")),
    ("F2B", "PERFPA", "F20", "CODIGO", "Perfil de participante", ("F20_TIPO", "02")),
    ("F2B", "PERFOP", "F20", "CODIGO", "Perfil de operação", ("F20_TIPO", "03")),
    ("F2B", "PERFPR", "F20", "CODIGO", "Perfil de produto", ("F20_TIPO", "04")),
    ("F2B", "CODESC", "CJ2", "CODIGO", "Regra de escrituração", None),
    ("F2B", "RAPUR", "F2G", "CODIGO", "Regra de apuração", None),
    ("F2B", "TRBMAJ", "F2E", "TRIB", "Tributo de majoração", None),
    ("F2B", "TBCONF", "F2E", "TRIB", "Tributo para consulta", None),
)
# Família do tributo pela 1ª palavra da descrição da regra — para achar regra
# cuja descrição fala de um tributo e calcula outro.
TRIB_FAMILIA = {"IR": {"IRF", "IR", "IRRF"}, "IRRF": {"IRF", "IR", "IRRF"}, "CSLL": {"CSL", "CSLL"},
                "PIS": {"PIS", "PISRET"}, "COFINS": {"COF", "COFRET", "COFINS"}, "INSS": {"INSS"},
                "ISS": {"ISS"}, "ICMS": {"ICMS", "CRDPRE", "ICMSST", "DIFAL"}, "IPI": {"IPI"},
                "CBSFED": {"CBSFED"}, "IBSEST": {"IBSEST"}, "IBSMUN": {"IBSMUN"}}
TRIB_RE_REFORMA = re.compile(r"^(CBS|IBS)")


def _trib_lista_sql(codigos, suf):
    return ", ".join(f"'{c}{suf}'" for c in codigos)


def _trib_scripts_meta(suf, banco):
    """Leituras da fase 0 — dicionário e quantidades vêm depois, montadas a
    partir do que a base respondeu aqui."""
    b = (banco or "oracle").lower()
    nomes = _trib_lista_sql(TRIB_TABELAS, suf)
    chaves = ", ".join(f"'{c}'" for c in TRIB_TABELAS)
    if b == "oracle":
        col = (f"SELECT C.TABLE_NAME, C.COLUMN_NAME, C.DATA_TYPE, C.COLUMN_ID FROM USER_TAB_COLUMNS C "
               f"WHERE C.TABLE_NAME IN ({nomes}) ORDER BY C.TABLE_NAME, C.COLUMN_ID")
    else:
        col = (f"SELECT UPPER(C.TABLE_NAME) TABLE_NAME, UPPER(C.COLUMN_NAME) COLUMN_NAME, "
               f"UPPER(C.DATA_TYPE) DATA_TYPE, C.ORDINAL_POSITION COLUMN_ID "
               f"FROM INFORMATION_SCHEMA.COLUMNS C WHERE UPPER(C.TABLE_NAME) IN ({nomes}) "
               f"ORDER BY 1, 4")
    return [
        {"id": "colunas", "sqls": [col], "limite": 20000},
        {"id": "sx2", "limite": 500, "sqls": [
            f"SELECT X2_CHAVE, X2_NOME, X2_MODO, X2_MODOUN, X2_MODOEMP FROM SX2{suf} "
            f"WHERE D_E_L_E_T_ = ' ' AND X2_CHAVE IN ({chaves})"]},
        {"id": "sx3", "limite": 20000, "sqls": [
            f"SELECT X3_ARQUIVO, X3_CAMPO, X3_TITULO, X3_CBOX, X3_CONTEXT FROM SX3{suf} "
            f"WHERE D_E_L_E_T_ = ' ' AND X3_ARQUIVO IN ({chaves}) ORDER BY X3_ARQUIVO, X3_ORDEM",
            f"SELECT X3_ARQUIVO, X3_CAMPO, X3_TITULO FROM SX3{suf} "
            f"WHERE D_E_L_E_T_ = ' ' AND X3_ARQUIVO IN ({chaves}) ORDER BY X3_ARQUIVO, X3_ORDEM"]},
        {"id": "six", "limite": 500, "sqls": [
            f"SELECT INDICE, ORDEM, CHAVE FROM SIX{suf} WHERE D_E_L_E_T_ = ' ' "
            f"AND INDICE IN ({chaves}) AND ORDEM = '1'"]},
        {"id": "filiais", "limite": 2000, "sqls": [
            "SELECT M0_CODIGO, M0_CODFIL, M0_FILIAL, M0_ESTENT FROM SYS_COMPANY WHERE D_E_L_E_T_ = ' ' "
            "ORDER BY M0_CODIGO, M0_CODFIL"]},
    ]


def _trib_dicionario(linhas_col, suf):
    """USER_TAB_COLUMNS → {código: {"tabela", "colunas": [(nome, tipo)]}}."""
    out = {}
    for r in linhas_col:
        t = (r.get("TABLE_NAME") or "").upper()
        if not t.endswith(suf.upper()):
            continue
        cod = t[: -len(suf)]
        if cod not in TRIB_TABELAS:
            continue
        out.setdefault(cod, {"tabela": t, "colunas": []})["colunas"].append(
            ((r.get("COLUMN_NAME") or "").upper(), (r.get("DATA_TYPE") or "").upper()))
    return out


def _trib_filial_col(cod, colunas):
    nome = f"{cod}_FILIAL"
    return nome if any(c == nome for c, _t in colunas) else None


def _trib_sql_contagem(dic):
    """UMA consulta com a quantidade de todas as tabelas por filial."""
    partes = []
    for cod in sorted(dic):
        fil = _trib_filial_col(cod, dic[cod]["colunas"])
        t = dic[cod]["tabela"]
        if fil:
            partes.append(f"SELECT '{cod}' TAB, {fil} FIL, COUNT(*) QTD FROM {t} "
                          f"WHERE D_E_L_E_T_ = ' ' GROUP BY {fil}")
        else:
            partes.append(f"SELECT '{cod}' TAB, ' ' FIL, COUNT(*) QTD FROM {t} WHERE D_E_L_E_T_ = ' '")
    return " UNION ALL ".join(partes) if partes else None


def _trib_cols_leitura(cod, colunas):
    """(escalares, memos) — sem coluna técnica nem log de usuário."""
    esc, memo = [], []
    for c, tipo in colunas:
        if c in _TRIB_TECNICAS or _TRIB_RE_LOG.search(c):
            continue
        (memo if tipo in _TRIB_MEMO_TIPOS else esc).append(c)
    return esc, memo


def _trib_sqls_tabela(cod, info, banco, chave=None):
    """Variantes da leitura do conteúdo: com os memos (BLOB → CLOB) e, por
    último, sem eles. A 1ª que a base aceitar vale."""
    esc, memo = _trib_cols_leitura(cod, info["colunas"])
    if not esc:
        return [], esc, memo
    ordem = [c for c in (chave or []) if c in esc] or esc[:2]
    base = f" FROM {info['tabela']} WHERE D_E_L_E_T_ = ' ' ORDER BY {', '.join(ordem)}"
    if not memo:
        return [f"SELECT {', '.join(esc)}{base}"], esc, []
    variantes = []
    n_var = len(_integ_memo_exprs("X", banco, TRIB_MEMO_N))
    for k in range(n_var):
        exprs = []
        for m in memo:
            e = _integ_memo_exprs(m, banco, TRIB_MEMO_N)[k]
            if e:
                exprs.append(f"{e} {m}")
        variantes.append(f"SELECT {', '.join(esc + exprs)}{base}")
    # sem duplicar a última (todas None = só escalares)
    vistos, out = set(), []
    for v in variantes:
        if v not in vistos:
            vistos.add(v); out.append(v)
    return out, esc, memo


def _trib_six_chave(chave, cod):
    """'F2B_FILIAL+F2B_REGRA+DTOS(F2B_VIGINI)' → ['F2B_FILIAL','F2B_REGRA','F2B_VIGINI']."""
    out = []
    for p in (chave or "").split("+"):
        m = re.search(rf"({cod}_[A-Z0-9_]+)", p.upper())
        if m:
            out.append(m.group(1))
    return out


def _trib_cbox(txt):
    """'1=Em teste;2=Aprovado' → {'1': 'Em teste', '2': 'Aprovado'}. Combo com
    função (#...) não se decodifica aqui. ARMADILHA: o CSV do TSCMONITREST usa
    ';' como separador e devolve o X3_CBOX com ESPAÇO no lugar do ';'
    ("1=Em Teste 2=Aprovada") — o corte é pelo "<código>=" e não pelo ';'."""
    t = (txt or "").strip()
    if not t or t.startswith("#"):
        return {}
    partes = re.split(r"(?:^|[;\s]+)([0-9A-Za-z]{1,3})=", t)
    out = {}
    for i in range(1, len(partes) - 1, 2):
        out[partes[i]] = partes[i + 1].strip(" ;")
    return out


# ── coleta (rota) ───────────────────────────────────────────────────────────
def _trib_query(cfg, heads, auth, tok, sql, limite, timeout):
    r = requests.post(f"{cfg['url_rest']}/query",
                      json={"token": tok, "tipo": "tributos", "sql": sql, "limite": limite},
                      headers=heads, auth=auth,
                      params={"empresa": cfg.get("empresa") or "01", "filial": cfg.get("filial") or "01"},
                      timeout=max(5, int(timeout)), verify=_verifica_tls(cfg))
    dados = _json_da_resposta(r)
    if r.status_code < 400 and dados.get("ok"):
        return True, dados, None
    return False, dados, dados.get("erro") or f"HTTP {r.status_code}: {_trecho(r)}"


def _trib_roda(cfg, heads, auth, tok, sqls, limite, prazo, tabela=""):
    """Tenta as variantes em ordem. Devolve (ok, csv, erro, variante, truncado, environment)."""
    erro = None
    for k, sql in enumerate(sqls):
        resta = prazo - time.time()
        if resta < INTEG_TEMPO_MIN:
            return False, "", erro or "Não lido: o tempo da chamada acabou.", k, False, None
        ok, dados, erro = _trib_query(cfg, heads, auth, tok, sql, limite, resta)
        if ok:
            return True, dados.get("csv") or "", None, k, bool(dados.get("truncado")), dados.get("environment")
        ausente, motivo = _integ_motivo(erro, tabela or "do Configurador")
        erro = motivo
        if ausente:
            break
    return False, "", erro, None, False, None


def _trib_matriz(csv_txt):
    """CSV → (colunas, linhas[list]) — compacto para o jsonb."""
    linhas = [r for r in csv.reader(io.StringIO(csv_txt or ""), delimiter=";") if r]
    if not linhas:
        return [], []
    cab = [c.strip().upper() for c in linhas[0]]
    return cab, [[(v or "").strip() for v in ln[: len(cab)]] + [""] * (len(cab) - len(ln))
                 for ln in linhas[1:]]


def _trib_fase0(cfg, heads, auth, tok, suf, prazo):
    """Dicionário + quantidades. Devolve (meta, pendentes, environment, erros)."""
    banco = cfg.get("banco")
    lidos, erros, env = {}, {}, None
    for s in _trib_scripts_meta(suf, banco):
        ok, txt, erro, _k, trunc, e = _trib_roda(cfg, heads, auth, tok, s["sqls"], s["limite"], prazo)
        env = e or env
        if ok:
            lidos[s["id"]] = _integ_csv(txt)
        else:
            erros[s["id"]] = erro
    if "colunas" not in lidos:
        raise RuntimeError(f"Não deu para ler o dicionário da base: {erros.get('colunas')}")
    dic = _trib_dicionario(lidos["colunas"], suf)
    sx2 = {r.get("X2_CHAVE", "").strip(): r for r in lidos.get("sx2", [])}
    sx3 = {}
    for r in lidos.get("sx3", []):
        sx3.setdefault(r.get("X3_ARQUIVO", "").strip(), []).append(r)
    six = {r.get("INDICE", "").strip(): r.get("CHAVE", "") for r in lidos.get("six", [])}
    meta = {"tabelas": {}, "filiais": [], "erros": erros}
    for cod, (rot, grupo, tipo) in TRIB_TABELAS.items():
        info = dic.get(cod)
        x2 = sx2.get(cod) or {}
        m = {"rotulo": rot, "grupo": grupo, "tipo": tipo, "existe": bool(info),
             "nome_sx2": (x2.get("X2_NOME") or "").strip() or None,
             "modo": "".join((x2.get(k) or "").strip() for k in ("X2_MODOEMP", "X2_MODOUN", "X2_MODO")) or None}
        if info:
            cols = [c for c, _t in info["colunas"]]
            titulos, cbox = {}, {}
            for r in sx3.get(cod, []):
                campo = (r.get("X3_CAMPO") or "").strip()
                if campo in cols:
                    titulos[campo] = (r.get("X3_TITULO") or "").strip()
                    cb = _trib_cbox(r.get("X3_CBOX"))
                    if cb:
                        cbox[campo] = cb
            esc, memo = _trib_cols_leitura(cod, info["colunas"])
            m.update({"tabela": info["tabela"], "colunas": cols, "memos": memo,
                      "titulos": titulos, "cbox": cbox,
                      "six": _trib_six_chave(six.get(cod), cod),
                      "filial_col": _trib_filial_col(cod, info["colunas"])})
        meta["tabelas"][cod] = m
    # Quantidades: uma consulta só (UNION ALL); se falhar, tabela a tabela.
    sql = _trib_sql_contagem(dic)
    if sql:
        ok, txt, erro, _k, _t, _e = _trib_roda(cfg, heads, auth, tok, [sql], 20000, prazo)
        rows = _integ_csv(txt) if ok else []
        if not ok:
            meta["erros"]["contagem"] = erro
        for r in rows:
            cod = (r.get("TAB") or "").strip()
            fil = (r.get("FIL") or "").strip()
            n = _integ_int(r.get("QTD"))
            t = meta["tabelas"].get(cod)
            if t is not None:
                t.setdefault("por_filial", {})[fil] = t.get("por_filial", {}).get(fil, 0) + n
                t["total"] = t.get("total", 0) + n
        for cod, t in meta["tabelas"].items():
            if t["existe"] and ok:
                t.setdefault("total", 0)
                t.setdefault("por_filial", {})
    emp = (cfg.get("empresa") or "01").strip()
    meta["filiais"] = [{"codigo": (r.get("M0_CODFIL") or "").strip(),
                        "nome": (r.get("M0_FILIAL") or "").strip(),
                        "uf": (r.get("M0_ESTENT") or "").strip()}
                       for r in lidos.get("filiais", []) if (r.get("M0_CODIGO") or "").strip() == emp]
    # Pendentes = tabelas de cadastro que existem e têm registro (vazia não
    # precisa de chamada: o conteúdo é a lista vazia).
    pend = [c for c, t in meta["tabelas"].items()
            if t["tipo"] == "cad" and t["existe"] and t.get("total", 1) > 0]
    return meta, pend, env


def _trib_le_tabelas(cfg, heads, auth, tok, meta, pendentes, prazo):
    """Lê o conteúdo das pendentes até acabar o tempo. Devolve (dados, resto)."""
    dados, resto = {}, list(pendentes)
    banco = cfg.get("banco")
    while resto and prazo - time.time() >= INTEG_TEMPO_MIN + 2:
        cod = resto[0]
        t = meta["tabelas"].get(cod) or {}
        memos = set(t.get("memos") or [])
        info = {"tabela": t.get("tabela"),
                "colunas": [(c, "BLOB" if c in memos else "C") for c in t.get("colunas") or []]}
        chave = _trib_chave(cod, t)
        sqls, _esc, _memo = _trib_sqls_tabela(cod, info, banco, chave)
        if not sqls:
            dados[cod] = {"ok": False, "erro": "Sem coluna legível."}
            resto.pop(0)
            continue
        ok, txt, erro, k, trunc, _e = _trib_roda(cfg, heads, auth, tok, sqls, TRIB_LIMITE, prazo, t.get("tabela"))
        if not ok and (erro or "").startswith("Não lido: o tempo"):
            break                                  # fica para a próxima chamada
        resto.pop(0)
        if ok:
            cols, linhas = _trib_matriz(txt)
            dados[cod] = {"ok": True, "cols": cols, "linhas": linhas, "truncado": trunc,
                          "variante": k, "sem_memo": bool(t.get("memos")) and k == len(sqls) - 1}
        else:
            dados[cod] = {"ok": False, "erro": erro}
    return dados, resto


def _trib_chave(cod, t):
    """Chave de negócio da tabela: TRIB_CHAVE → SIX ordem 1 sem ID técnico."""
    cols = set(t.get("colunas") or [])
    fil = t.get("filial_col")
    pref = TRIB_CHAVE.get(cod)
    if pref:
        ch = [f"{cod}_{c}" for c in pref]
        if all(c in cols for c in ch):
            return ([fil] if fil else []) + ch
    six = [c for c in (t.get("six") or []) if c in cols and not _trib_eh_id(c)]
    if six and (len(six) > 1 or not fil):
        return six
    return None


def _trib_eh_id(col):
    return bool(re.search(r"_ID(_?[A-Z0-9]+)?$", col)) and not col.endswith("_IDTRIB")


def _trib_guarda_leitura(customer):
    if (r := require_auth()):
        return r
    if (d := deny_customer(customer)):
        return d
    return deny_aba(customer, "tributos")


@app.post("/api/tributos/<customer>/coletar")
def api_tributos_coletar(customer):
    """Uma FASE da coleta numa base. Sem `coleta_id` abre uma coleta nova e lê
    dicionário + quantidades; com ele, lê o conteúdo das tabelas pendentes.

        POST /api/tributos/000348D0/coletar?ambiente=producao   {"coleta_id": 12}
    Resposta: {"ok", "coleta_id", "pendentes": [...], "status"}. O front chama
    de novo enquanto `pendentes` não vier vazio.
    """
    erro, amb = _guarda_ambiente(customer, request.args.get("ambiente") or "producao", escrita=True)
    if erro:
        return erro
    if (d := deny_aba(customer, "tributos")):
        return d
    cfg = _cfg_ambiente(customer, amb)
    if not cfg:
        return _err(404, f"Ambiente {amb} ainda não cadastrado para {customer} — "
                         "preencha a REST em ⚙ Ambiente antes de coletar.")
    if not cfg.get("ativo"):
        return _err(409, f"Ambiente {amb} está inativo — reative antes de coletar.")
    suf = (cfg.get("sufixo") or "").strip()
    if not suf:
        return _err(409, "Informe o sufixo das tabelas no ⚙ Ambiente (ex.: 010).")
    ini = time.time()
    try:
        heads, auth, tok, tmo = _sessao_protheus(cfg, customer, amb)
    except RuntimeError as e:
        return _err(500, str(e))
    if not tok:
        return _err(409, "Sem token cadastrado para este ambiente.")
    prazo = ini + min(tmo, TIMEOUT_TETO - 5)
    cid = (request.get_json(silent=True) or {}).get("coleta_id")
    try:
        if not cid:
            meta, pend, env = _trib_fase0(cfg, heads, auth, tok, suf, prazo)
            row = q("""insert into cockpit.trib_coletas
                         (customer, ambiente, status, meta, dados, pendentes, environment,
                          sufixo, disparado_por, chamadas)
                       values (%s,%s,'coletando',%s::jsonb,'{}'::jsonb,%s,%s,%s,%s,1) returning id""",
                    (customer, amb, json.dumps(meta, ensure_ascii=False, default=str), pend,
                     env, suf, current_user()), one=True)
            cid = row["id"]
            dados, resto = _trib_le_tabelas(cfg, heads, auth, tok, meta, pend, prazo)
        else:
            row = q("""select id, meta, pendentes, status from cockpit.trib_coletas
                        where id=%s and customer=%s and ambiente=%s""", (cid, customer, amb), one=True)
            if not row:
                return _err(404, "Coleta não encontrada.")
            if row["status"] != "coletando":
                return _json({"ok": True, "coleta_id": cid, "pendentes": [], "status": row["status"]})
            execute("update cockpit.trib_coletas set chamadas = chamadas + 1 where id=%s", (cid,))
            dados, resto = _trib_le_tabelas(cfg, heads, auth, tok, row["meta"], row["pendentes"] or [], prazo)
    except requests.RequestException as e:
        msg = f"Falha ao chamar a base: {_motivo_rede(e)}"
        _log_coleta(customer, amb, "tributos", ini, False, erro=msg)
        if cid:
            execute("update cockpit.trib_coletas set status='erro', erro=%s, concluido_em=now() where id=%s",
                    (msg, cid))
        return _err(502, msg)
    except RuntimeError as e:
        _log_coleta(customer, amb, "tributos", ini, False, erro=str(e))
        return _err(502, str(e))
    status = "coletando" if resto else None
    if not resto:
        falhou = [k for k, v in dados.items() if not v.get("ok")]
        prev = q("select dados from cockpit.trib_coletas where id=%s", (cid,), one=True)
        falhou += [k for k, v in ((prev or {}).get("dados") or {}).items() if not v.get("ok")]
        status = "parcial" if falhou else "ok"
    execute("""update cockpit.trib_coletas
                  set dados = dados || %s::jsonb, pendentes=%s,
                      status=%s, concluido_em = case when %s <> 'coletando' then now() end,
                      duracao_ms = coalesce(duracao_ms, 0) + %s
                where id=%s""",
            (json.dumps(dados, ensure_ascii=False, default=str), resto, status, status,
             int((time.time() - ini) * 1000), cid))
    if status != "coletando":
        # histórico curto: o conteúdo é grande e o que vale é o retrato atual
        execute("""delete from cockpit.trib_coletas where customer=%s and ambiente=%s and id not in
                     (select id from cockpit.trib_coletas where customer=%s and ambiente=%s
                       order by iniciado_em desc limit %s)""",
                (customer, amb, customer, amb, TRIB_HISTORICO))
        _log_coleta(customer, amb, "tributos", ini, True, http_status=200,
                    itens=len(dados), erro=None if status == "ok" else "coleta parcial")
    return _json({"ok": True, "coleta_id": cid, "pendentes": resto, "status": status,
                  "lidas": sorted(dados)})


# ── comparação e análises (puro Python — testável sem base) ────────────────
def _trib_alterado(cod, meta_t):
    """(coluna, valor) que marca a VERSÃO ANTERIOR de um registro. O FISA170
    não sobrescreve: alterar uma base/alíquota/regra grava a nova e deixa a
    antiga com *_ALTERA = '1'. Sem esse corte o mesmo código aparece duas vezes
    (F27 000004 e F28 000019 na Produção da Dígitro, 30/10/2026).
    ARMADILHA: o X3_CBOX da CIN diz "0=Foi alterado", mas os dados dizem o
    contrário — na Dígitro 398 fórmulas vigentes têm '0' e as 3 antigas (as
    fórmulas das versões anteriores da F27/F28) têm '1'. Vale o dado: '1'."""
    col = f"{cod}_ALTERA"
    if col not in ((meta_t or {}).get("colunas") or []):
        return None
    return col, "1"


def _trib_registros(meta_t, dado, cod=None):
    """Linhas da tabela como dicts — só a versão VIGENTE de cada registro.
    Devolve (registros, n_versoes_anteriores)."""
    if not dado or not dado.get("ok"):
        return None, 0
    cols = dado.get("cols") or []
    regs = [dict(zip(cols, ln)) for ln in dado.get("linhas") or []]
    alt = _trib_alterado(cod, meta_t) if cod else None
    if not alt:
        return regs, 0
    col, val = alt
    atuais = [r for r in regs if (r.get(col) or "").strip() != val]
    return atuais, len(regs) - len(atuais)


def _trib_ignorar(cod, regs_p, regs_t):
    """Colunas fora da comparação: ID técnico (FWUUID) e afins."""
    cols = set()
    for regs in (regs_p or [], regs_t or []):
        for r in regs[:1]:
            cols.update(r)
    return sorted(c for c in cols if _trib_eh_id(c) or _TRIB_RE_CARIMBO.search(c) or c.endswith("_ALTERA"))


def _trib_assinatura(reg, ignorar):
    return json.dumps({k: v for k, v in sorted(reg.items()) if k not in ignorar},
                      ensure_ascii=False, sort_keys=True)


def _trib_compara_tabela(cod, chave, regs_p, regs_t, ignorar):
    """Compara as duas bases. Com chave: por chave (e campo a campo). Sem
    chave: por conteúdo (multiconjunto de assinaturas)."""
    itens = []
    res = {"so_teste": 0, "so_prod": 0, "iguais": 0, "diverg": 0, "mesmo_conteudo": 0}
    regs_p, regs_t = regs_p or [], regs_t or []
    if chave:
        kf = lambda r: tuple(r.get(c, "") for c in chave)
        mp, mt = {}, {}
        for r in regs_p:
            mp.setdefault(kf(r), r)
        for r in regs_t:
            mt.setdefault(kf(r), r)
        conteudo = lambda r: _trib_assinatura({k: v for k, v in r.items() if k not in chave}, ignorar)
        for k in sorted(set(mp) | set(mt)):
            p, t = mp.get(k), mt.get(k)
            if p and t:
                difs = [c for c in sorted(set(p) | set(t))
                        if c not in ignorar and (p.get(c, "") != t.get(c, ""))]
                sit = "diverg" if difs else "iguais"
                itens.append({"k": list(k), "sit": sit, "p": p, "t": t, "difs": difs})
            else:
                sit = "so_teste" if t else "so_prod"
                itens.append({"k": list(k), "sit": sit, "p": p, "t": t, "difs": []})
            res[sit] += 1
        # "mesmo conteúdo, código diferente": casa só-Teste com só-Produção
        sp = {}
        for it in itens:
            if it["sit"] == "so_prod":
                sp.setdefault(conteudo(it["p"]), []).append(it)
        for it in itens:
            if it["sit"] == "so_teste":
                cands = sp.get(conteudo(it["t"]))
                if cands:
                    par = cands.pop(0)
                    it["par"] = par["k"]; par["par"] = it["k"]
                    res["mesmo_conteudo"] += 1
    else:
        from collections import Counter
        cp = Counter(_trib_assinatura(r, ignorar) for r in regs_p)
        ct = Counter(_trib_assinatura(r, ignorar) for r in regs_t)
        exemplo = {}
        for r in regs_p + regs_t:
            exemplo.setdefault(_trib_assinatura(r, ignorar), r)
        for s in sorted(set(cp) | set(ct)):
            a, b = cp.get(s, 0), ct.get(s, 0)
            comum = min(a, b)
            for _ in range(comum):
                itens.append({"k": None, "sit": "iguais", "p": exemplo[s], "t": exemplo[s], "difs": []})
            for _ in range(a - comum):
                itens.append({"k": None, "sit": "so_prod", "p": exemplo[s], "t": None, "difs": []})
            for _ in range(b - comum):
                itens.append({"k": None, "sit": "so_teste", "p": None, "t": exemplo[s], "difs": []})
            res["iguais"] += comum; res["so_prod"] += a - comum; res["so_teste"] += b - comum
    return res, itens


def _trib_vigencia(ini, fim, hoje_s):
    ini, fim = (ini or "").strip(), (fim or "").strip()
    if ini and ini > hoje_s:
        return "futura"
    if fim and fim < hoje_s:
        return "encerrada"
    return "vigente"


def _trib_filial_casa(fil_ref, fil_src):
    """xFilial simplificado: a filial do cadastro referenciado casa quando é
    vazia (compartilhado) ou é prefixo da filial da regra."""
    a, b = (fil_ref or "").strip(), (fil_src or "").strip()
    return not a or b.startswith(a) or a.startswith(b)


def _trib_num(v):
    try:
        return float(str(v).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None


def _trib_coerencia(regs):
    """Achados de coerência da Regra de Cálculo, só sobre o que a base já tem:
    - a descrição fala de um tributo e a regra calcula outro;
    - a descrição traz um percentual e a alíquota amarrada é outra;
    - código fora do tamanho dos demais da mesma tabela (TA001 × TA0002)."""
    out = []
    f2b = regs.get("F2B") or []
    aliq = {(d.get("F28_CODIGO") or "").strip(): _trib_num(d.get("F28_ALIQ")) for d in regs.get("F28") or []}
    for r in f2b:
        desc = (r.get("F2B_DESC") or "").strip()
        trib = (r.get("F2B_TRIB") or "").strip()
        base = {"filial": r.get("F2B_FILIAL", ""), "regra": r.get("F2B_REGRA", ""), "trib": trib, "desc": desc}
        m = re.match(r"([A-Za-z]+)", _integ_norm(desc).upper())
        fam = TRIB_FAMILIA.get(m.group(1)) if m else None
        if fam and trib and trib not in fam:
            out.append({**base, "tipo": "tributo",
                        "texto": f"a descrição fala de {m.group(1)} e a regra calcula {trib}"})
        pct = re.findall(r"(\d+(?:[.,]\d+)?)\s*%", desc)
        cod = (r.get("F2B_RALIQ") or "").strip()
        a = aliq.get(cod)
        if pct and a is not None and cod:
            vals = {round(_trib_num(x), 4) for x in pct if _trib_num(x) is not None}
            if vals and round(a, 4) not in vals:
                out.append({**base, "tipo": "aliquota",
                            "texto": f"a descrição diz {', '.join(p + '%' for p in pct)} e a alíquota {cod} é {a:g}%"})
    for tab, col in (("F27", "F27_CODIGO"), ("F28", "F28_CODIGO"), ("F2B", "F2B_REGRA"), ("CJ2", "CJ2_CODIGO")):
        cods = sorted({(d.get(col) or "").strip() for d in regs.get(tab) or []} - {""})
        if len(cods) < 3:
            continue
        from collections import Counter
        tam = Counter(len(c) for c in cods).most_common(1)[0][0]
        for c in cods:
            if len(c) != tam:
                out.append({"filial": "", "regra": c, "trib": "", "desc": "", "tipo": "codigo", "tabela": tab,
                            "texto": f"{tab}: código {c} com {len(c)} posições (os demais têm {tam})"})
    return out


def _trib_analisa_base(meta, regs, hoje_s):
    """Achados de UMA base: referência quebrada, vigência, status, órfãos,
    coerência. `regs` já vem só com a versão vigente de cada registro."""
    out = {"refs": [], "vig": {"vigente": 0, "futura": 0, "encerrada": 0}, "status": {},
           "em_teste": [], "orfaos": [], "regras": 0, "coerencia": [], "versoes": {}}
    f2b = regs.get("F2B") or []
    out["regras"] = len(f2b)
    tabs = meta.get("tabelas") or {}
    cbox = (tabs.get("F2B") or {}).get("cbox") or {}
    try:
        limite = (datetime.strptime(hoje_s, "%Y%m%d") + timedelta(days=TRIB_VENCE_DIAS)).strftime("%Y%m%d")
    except ValueError:
        limite = hoje_s
    out["vence"] = []
    for r in f2b:
        v = _trib_vigencia(r.get("F2B_VIGINI"), r.get("F2B_VIGFIM"), hoje_s)
        out["vig"][v] += 1
        fim = (r.get("F2B_VIGFIM") or "").strip()
        if v == "vigente" and fim and fim <= limite:
            out["vence"].append({"filial": r.get("F2B_FILIAL", ""), "regra": r.get("F2B_REGRA", ""),
                                 "trib": r.get("F2B_TRIB", ""), "desc": r.get("F2B_DESC", ""), "fim": fim})
        st = r.get("F2B_STATUS")
        if st is not None:
            rot = (cbox.get("F2B_STATUS") or {}).get(st, st or "(vazio)")
            out["status"][rot] = out["status"].get(rot, 0) + 1
            if "teste" in _integ_norm(rot) and v == "vigente":
                out["em_teste"].append({"filial": r.get("F2B_FILIAL", ""), "regra": r.get("F2B_REGRA", ""),
                                        "trib": r.get("F2B_TRIB", ""), "desc": r.get("F2B_DESC", ""),
                                        "status": rot})
    usados = set()
    for src, csrc, dst, cdst, rot, filtro in TRIB_REFS:
        col_s, col_d = f"{src}_{csrc}", f"{dst}_{cdst}"
        lst_s, lst_d = regs.get(src), regs.get(dst)
        if lst_s is None or not lst_s or col_s not in lst_s[0]:
            continue
        if lst_d is None or (lst_d and col_d not in lst_d[0]):
            continue
        if filtro and lst_d and filtro[0] not in lst_d[0]:
            filtro = None
        fd = f"{dst}_FILIAL"
        idx = {}
        for d in lst_d:
            if filtro and (d.get(filtro[0]) or "").strip() != filtro[1]:
                continue
            idx.setdefault((d.get(col_d) or "").strip(), []).append(d.get(fd, ""))
        for r in lst_s:
            cod = (r.get(col_s) or "").strip()
            if not cod:
                continue
            usados.add((dst, filtro[1] if filtro else "", cod))
            fils = idx.get(cod)
            if not fils or not any(_trib_filial_casa(f, r.get(f"{src}_FILIAL", "")) for f in fils):
                motivo = "não existe" if not fils else "existe em outra filial"
                if not fils and filtro and any((d.get(col_d) or "").strip() == cod for d in lst_d):
                    motivo = "existe, mas com outro tipo de perfil"
                out["refs"].append({"filial": r.get(f"{src}_FILIAL", ""), "regra": r.get("F2B_REGRA", ""),
                                    "trib": r.get("F2B_TRIB", ""), "campo": col_s, "rotulo": rot,
                                    "valor": cod, "destino": dst, "motivo": motivo})
    tipos_f20 = ((tabs.get("F20") or {}).get("cbox") or {}).get("F20_TIPO") or {}
    for dst, colc in (("F20", "F20_CODIGO"), ("F27", "F27_CODIGO"), ("F28", "F28_CODIGO"),
                      ("CJ2", "CJ2_CODIGO"), ("F2G", "F2G_CODIGO")):
        lst = regs.get(dst)
        if not f2b or not lst or colc not in lst[0]:
            continue
        vistos = set()
        for d in lst:
            cod = (d.get(colc) or "").strip()
            tipo = (d.get("F20_TIPO") or "").strip() if dst == "F20" else ""
            if cod and (dst, tipo, cod) not in usados and (dst, tipo, cod) not in vistos:
                vistos.add((dst, tipo, cod))
                out["orfaos"].append({"tabela": dst, "codigo": cod,
                                      "tipo": tipos_f20.get(tipo, tipo) if tipo else "",
                                      "desc": d.get(f"{dst}_DESC") or d.get(f"{dst}_DESCRI") or ""})
    out["coerencia"] = _trib_coerencia(regs)
    return out


def _trib_reforma(regs_p, regs_t, filiais, hoje_s):
    """Regras VIGENTES de CBS/IBS por tributo × filial, nas duas bases."""
    def mapa(regs):
        m = {}
        for r in regs or []:
            trib = (r.get("F2B_TRIB") or "").strip()
            if not TRIB_RE_REFORMA.match(trib):
                continue
            if _trib_vigencia(r.get("F2B_VIGINI"), r.get("F2B_VIGFIM"), hoje_s) != "vigente":
                continue
            fil = (r.get("F2B_FILIAL") or "").strip()
            m.setdefault(trib, {}).setdefault(fil, 0)
            m[trib][fil] += 1
        return m
    mp, mt = mapa(regs_p), mapa(regs_t)
    tribs = sorted(set(mp) | set(mt))
    fils = [f["codigo"] for f in filiais or []]
    vistas = sorted({f for m in (mp, mt) for d in m.values() for f in d})
    for f in vistas:
        if f and f not in fils and not any(x.startswith(f) for x in fils):
            fils.append(f)
    compart = "" in vistas
    return {"tributos": tribs, "filiais": fils, "compartilhada": compart,
            "producao": mp, "teste": mt}


def _trib_migracao(itens_f2b, regs_t, regs_p):
    """Para cada regra só em Teste (ou divergente), o que mais precisa subir:
    os cadastros que ela referencia e que a Produção não tem."""
    def existe(regs, tab, col, cod):
        return any((d.get(col) or "").strip() == cod for d in regs.get(tab) or [])
    out = []
    for it in itens_f2b:
        if it["sit"] not in ("so_teste", "diverg"):
            continue
        r = it["t"]
        deps = []
        for src, csrc, dst, cdst, rot, _f in TRIB_REFS:
            if src != "F2B":
                continue
            cod = (r.get(f"F2B_{csrc}") or "").strip()
            if not cod or not regs_t.get(dst):
                continue
            if existe(regs_t, dst, f"{dst}_{cdst}", cod) and not existe(regs_p, dst, f"{dst}_{cdst}", cod):
                deps.append({"tabela": dst, "rotulo": rot, "codigo": cod})
        out.append({"sit": it["sit"], "filial": r.get("F2B_FILIAL", ""), "regra": r.get("F2B_REGRA", ""),
                    "trib": r.get("F2B_TRIB", ""), "desc": r.get("F2B_DESC", ""),
                    "vigini": r.get("F2B_VIGINI", ""), "difs": it.get("difs") or [], "deps": deps,
                    "par": it.get("par")})
    return out


def _trib_ind(chave, rotulo, valor, nivel, texto):
    return {"chave": chave, "rotulo": rotulo, "valor": valor, "nivel": nivel, "texto": texto}


def _trib_monta(col_p, col_t, hoje_s):
    """Payload da aba a partir das duas coletas (qualquer uma pode faltar)."""
    meta_p = (col_p or {}).get("meta") or {}
    meta_t = (col_t or {}).get("meta") or {}
    dad_p = (col_p or {}).get("dados") or {}
    dad_t = (col_t or {}).get("dados") or {}
    tp, tt = meta_p.get("tabelas") or {}, meta_t.get("tabelas") or {}
    regs_p, regs_t, ver = {}, {}, {}
    for c in TRIB_TABELAS:
        regs_p[c], vp = _trib_registros(tp.get(c), dad_p.get(c), c)
        regs_t[c], vt = _trib_registros(tt.get(c), dad_t.get(c), c)
        ver[c] = {"p": vp, "t": vt}
    # tabela que existe mas veio vazia (total 0) = lista vazia, não "não lida"
    for c in TRIB_TABELAS:
        if regs_p[c] is None and (tp.get(c) or {}).get("existe") and (tp.get(c) or {}).get("total") == 0:
            regs_p[c] = []
        if regs_t[c] is None and (tt.get(c) or {}).get("existe") and (tt.get(c) or {}).get("total") == 0:
            regs_t[c] = []
    quantidades, comparacao = [], {}
    for cod, (rot, grupo, tipo) in TRIB_TABELAS.items():
        a, b = tp.get(cod) or {}, tt.get(cod) or {}
        fil = sorted(set((a.get("por_filial") or {})) | set((b.get("por_filial") or {})))
        quantidades.append({
            "tab": cod, "rotulo": rot, "grupo": grupo, "tipo": tipo,
            "nome_sx2": a.get("nome_sx2") or b.get("nome_sx2"),
            "existe": {"p": a.get("existe"), "t": b.get("existe")},
            "modo": {"p": a.get("modo"), "t": b.get("modo")},
            "p": a.get("total"), "t": b.get("total"),
            "anteriores": ver[cod],
            "filiais": [{"fil": f, "p": (a.get("por_filial") or {}).get(f), "t": (b.get("por_filial") or {}).get(f)}
                        for f in fil]})
        if tipo != "cad" or (regs_p[cod] is None and regs_t[cod] is None):
            continue
        base_meta = a if a.get("existe") else b
        chave = _trib_chave(cod, base_meta) if base_meta.get("existe") else None
        if chave and b.get("existe") and a.get("existe") and _trib_chave(cod, b) != chave:
            chave = None                     # dicionários diferentes: compara por conteúdo
        ign = _trib_ignorar(cod, regs_p[cod], regs_t[cod])
        res, itens = _trib_compara_tabela(cod, chave, regs_p[cod], regs_t[cod], ign)
        cols_p, cols_t = set(a.get("colunas") or []), set(b.get("colunas") or [])
        iguais = [i for i in itens if i["sit"] == "iguais"]
        outros = [i for i in itens if i["sit"] != "iguais"]
        comparacao[cod] = {
            "chave": chave, "ignoradas": ign, "resumo": res,
            "lida": {"p": regs_p[cod] is not None, "t": regs_t[cod] is not None},
            "truncada": {"p": bool((dad_p.get(cod) or {}).get("truncado")),
                         "t": bool((dad_t.get(cod) or {}).get("truncado"))},
            "colunas": [c for c in (a.get("colunas") or b.get("colunas") or [])
                        if c not in _TRIB_TECNICAS and not _TRIB_RE_LOG.search(c)],
            "so_dic": {"p": sorted(cols_p - cols_t), "t": sorted(cols_t - cols_p)} if cols_p and cols_t else None,
            "titulos": {**(b.get("titulos") or {}), **(a.get("titulos") or {})},
            "cbox": {**(b.get("cbox") or {}), **(a.get("cbox") or {})},
            "itens": outros + iguais[:TRIB_ITENS_MAX],
            "iguais_omitidos": max(0, len(iguais) - TRIB_ITENS_MAX)}
    an_p = _trib_analisa_base(meta_p, {k: v or [] for k, v in regs_p.items() if v is not None}, hoje_s) if col_p else None
    an_t = _trib_analisa_base(meta_t, {k: v or [] for k, v in regs_t.items() if v is not None}, hoje_s) if col_t else None
    filiais = meta_p.get("filiais") or meta_t.get("filiais") or []
    reforma = _trib_reforma(regs_p.get("F2B"), regs_t.get("F2B"), filiais, hoje_s)
    # Tributos da Reforma CADASTRADOS (F2E) sem nenhuma regra vigente: informativo
    # — em 2026 só CBS e IBS estadual têm alíquota de teste; o resto é cadastro.
    cad = {(r.get("F2E_TRIB") or "").strip(): (r.get("F2E_DESC") or "").strip()
           for regs in (regs_p.get("F2E") or [], regs_t.get("F2E") or []) for r in regs}
    reforma["sem_regra"] = [{"trib": t, "desc": d} for t, d in sorted(cad.items())
                            if TRIB_RE_REFORMA.match(t) and t not in reforma["tributos"]]
    mig = _trib_migracao((comparacao.get("F2B") or {}).get("itens") or [],
                         {k: v or [] for k, v in regs_t.items()}, {k: v or [] for k, v in regs_p.items()})
    # indicadores
    inds = []
    c2b = (comparacao.get("F2B") or {}).get("resumo") or {}
    if col_p and col_t and "F2B" in comparacao:
        n = c2b.get("so_teste", 0)
        inds.append(_trib_ind("migrar", "Regras só em Teste", n, "verde" if not n else "amarelo",
                              "Regras de cálculo homologadas em Teste que ainda não estão na Produção."
                              if n else "Toda regra de Teste já está na Produção."))
        n = c2b.get("diverg", 0)
        inds.append(_trib_ind("diverg", "Mesmo código, conteúdo diferente", n,
                              "verde" if not n else "amarelo",
                              "Regra com o mesmo código nas duas bases e algum campo diferente."))
        n = c2b.get("so_prod", 0)
        inds.append(_trib_ind("so_prod", "Regras só na Produção", n, "verde" if not n else "amarelo",
                              "Regra criada direto na Produção, sem passar pelo Teste."))
    else:
        inds.append(_trib_ind("migrar", "Regras só em Teste", None, "cinza",
                              "Colete as duas bases para comparar."))
    for amb, an in (("p", an_p), ("t", an_t)):
        if not an:
            continue
        sfx = "Produção" if amb == "p" else "Teste"
        n = len(an["refs"])
        inds.append(_trib_ind(f"refs_{amb}", f"Referências quebradas ({sfx})", n,
                              "verde" if not n else "vermelho",
                              "Regra apontando para tributo, perfil, base, alíquota ou escrituração que não existe."))
    an_v = an_p or an_t
    if an_v:
        vence = an_v.get("vence") or []
        n = len(vence)
        inds.append(_trib_ind("vence", f"Regras que vencem em até {TRIB_VENCE_DIAS} dias"
                              + (" (Produção)" if an_p else " (Teste)"), n, "verde" if not n else "amarelo",
                              (f"{n} regra(s) vigente(s) com data final até "
                               f"{max(v['fim'] for v in vence)[6:8]}/{max(v['fim'] for v in vence)[4:6]}/"
                               f"{max(v['fim'] for v in vence)[:4]} — sem a regra do período seguinte, o "
                               f"tributo deixa de ser calculado." if n else "Nenhuma regra vigente perto do fim.")))
    if an_p:
        n = len(an_p["em_teste"])
        inds.append(_trib_ind("em_teste_prod", "Regras 'em teste' vigentes na Produção", n,
                              "verde" if not n else "amarelo",
                              "Status da regra ainda em teste numa base que fatura."))
    tem = bool(reforma["tributos"])
    if col_p:
        faltam = [(t, f) for t in reforma["tributos"] for f in (reforma["filiais"] or [""])
                  if not reforma["compartilhada"] and not (reforma["producao"].get(t) or {}).get(f)]
        inds.append(_trib_ind("reforma", "CBS/IBS na Produção",
                              f"{len(reforma['tributos'])} trib." if tem else 0,
                              "cinza" if not tem else ("amarelo" if faltam else "verde"),
                              ("Nenhuma regra CBS/IBS vigente cadastrada." if not tem else
                               (f"{len(faltam)} combinação(ões) tributo × filial sem regra vigente na Produção."
                                if faltam else "Toda filial tem regra vigente para cada tributo da Reforma."))))
    return {"quantidades": quantidades, "comparacao": comparacao,
            "analise": {"producao": an_p, "teste": an_t}, "reforma": reforma,
            "migracao": mig, "indicadores": inds, "filiais": filiais,
            "grupos": [{"id": g, "rotulo": r} for g, r in TRIB_GRUPOS]}


def _trib_ultima(customer, amb):
    """Última coleta concluída (ok/parcial) da base + a em andamento, se houver."""
    fim = q("""select id, iniciado_em, concluido_em, status, environment, disparado_por, sufixo,
                      duracao_ms, chamadas, meta, dados
                 from cockpit.trib_coletas where customer=%s and ambiente=%s and status in ('ok','parcial')
                order by iniciado_em desc limit 1""", (customer, amb), one=True)
    andam = q("""select id, iniciado_em, pendentes from cockpit.trib_coletas
                  where customer=%s and ambiente=%s and status='coletando'
                    and iniciado_em > now() - interval '30 minutes'
                  order by iniciado_em desc limit 1""", (customer, amb), one=True)
    return fim, andam


@app.get("/api/tributos/<customer>")
def api_tributos(customer):
    """Comparação Produção × Teste a partir da última coleta de cada base
    (lida do Supabase, sem tocar nas bases)."""
    if (r := _trib_guarda_leitura(customer)):
        return r
    hoje_s = _cp_hoje().strftime("%Y%m%d")
    bases = {}
    cols = {}
    for amb in ("producao", "teste"):
        cfg = _cfg_ambiente(customer, amb)
        try:
            fim, andam = _trib_ultima(customer, amb)
        except psycopg2.errors.UndefinedTable:
            return _err(503, "A tabela cockpit.trib_coletas ainda não existe no Supabase — "
                             "rode docs/sql/2026-10-30-tributos.sql.")
        cols[amb] = fim
        bases[amb] = {
            "cadastrada": bool(cfg), "ativo": bool(cfg and cfg.get("ativo")),
            "environment_cfg": (cfg or {}).get("environment"),
            "coleta": ({k: fim[k] for k in ("id", "iniciado_em", "concluido_em", "status", "environment",
                                            "disparado_por", "sufixo", "duracao_ms", "chamadas")}
                       if fim else None),
            "erros": ({**((fim.get("meta") or {}).get("erros") or {}),
                       **{k: v.get("erro") for k, v in (fim.get("dados") or {}).items() if not v.get("ok")}}
                      if fim else {}),
            "andamento": ({"id": andam["id"], "iniciado_em": andam["iniciado_em"],
                           "pendentes": andam["pendentes"]} if andam else None)}
    corpo = _trib_monta(cols["producao"], cols["teste"], hoje_s)
    return _json({"ok": True, "customer": customer, "hoje": _cp_hoje().isoformat(),
                  "interno": eh_interno(), "bases": bases, **corpo})


@app.get("/api/tributos/<customer>/scripts")
def api_tributos_scripts(customer):
    """Os SQL da fase 0 (dicionário) — para conferir no console TCloud."""
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    amb = _amb_path(request.args.get("ambiente") or "producao")
    if not amb:
        return _err(400, "Ambiente inválido — use 'producao' ou 'teste'.")
    cfg = _cfg_ambiente(customer, amb) or {}
    suf = (cfg.get("sufixo") or "010").strip()
    return _json({"ok": True, "ambiente": amb, "sufixo": suf,
                  "scripts": [{"id": s["id"], "sql": s["sqls"][0]} for s in _trib_scripts_meta(suf, cfg.get("banco"))]})


# ── TRIBUTOS: transferir UM registro (e o que ele precisa) entre as bases ───
# 04/11/2026. O botão ⇄ da linha monta um PACOTE a partir das últimas coletas
# (cockpit.trib_coletas) e o navegador executa passo a passo pela mesma rota de
# lote da aba Cadastros (/api/protheus/<cli>/transferir → TSCTRANSREST):
#   1. o registro escolhido, filtrado pela chave de negócio (TRIB_CHAVE / SIX
#      sem ID) e localizado no destino pelos MESMOS campos — nunca pelo ID;
#   2. regra de cálculo (F2B): os cadastros que ela usa (TRIB_REFS) e que o
#      destino ainda não tem — subir só a F2B quebra (decisão 7 da aba);
#   3. registro que vai ser INCLUÍDO com ID técnico: os itens filhos ligados
#      por <FILHA>_ID<PAI> (F21..F26 → F20 pelo F21_IDF20 etc.), com o mesmo
#      ID, para o vínculo continuar fechando no destino.
# Registro que já existe no destino (conteúdo diferente) é ALTERADO sem tocar
# nas colunas _ID*: o ID do destino fica, e os filhos dele também. A versão
# anterior (*_ALTERA = '1') fica fora da leitura.

def _trib_lit(v):
    return "'" + str(v if v is not None else "").strip().replace("'", "''") + "'"


def _trib_cond(col, val):
    """Portável (Oracle/SQL Server/Postgres) e tolerante ao preenchimento com
    espaços. Vazio: no Oracle RTRIM('  ') é NULL, nos outros é ''."""
    v = str(val if val is not None else "").strip()
    if not v:
        return f"(RTRIM({col}) = '' OR RTRIM({col}) IS NULL)"
    return f"RTRIM({col}) = {_trib_lit(v)}"


def _trib_plano(customer, cod, k, origem):
    destino = "teste" if origem == "producao" else "producao"
    col_o, _a = _trib_ultima(customer, origem)
    col_d, _b = _trib_ultima(customer, destino)
    if not col_o or not col_d:
        raise _TransErro(409, "As duas bases precisam ter uma coleta concluída na aba Tributos "
                              "(⚡ Coletar Produção + Teste) antes de transferir.")
    mo = (col_o.get("meta") or {}).get("tabelas") or {}
    md = (col_d.get("meta") or {}).get("tabelas") or {}
    do, dd = col_o.get("dados") or {}, col_d.get("dados") or {}
    cache = {}

    def regs(lado, c):
        if (lado, c) not in cache:
            meta, dad = (mo, do) if lado == "o" else (md, dd)
            cache[(lado, c)] = _trib_registros(meta.get(c), dad.get(c), c)[0] or []
        return cache[(lado, c)]

    def chave_de(c):
        a, b = mo.get(c) or {}, md.get(c) or {}
        if not a.get("existe") or not b.get("existe"):
            return None
        ch = _trib_chave(c, a)
        return ch if ch and ch == _trib_chave(c, b) else None

    def filtro(c, pares):
        f = " AND ".join(_trib_cond(col, v) for col, v in pares)
        if f"{c}_ALTERA" in (mo.get(c) or {}).get("colunas", []):
            f += f" AND {c}_ALTERA <> '1'"
        return f

    cod = (cod or "").strip().upper()
    if cod not in TRIB_TABELAS or TRIB_TABELAS[cod][2] != "cad":
        raise _TransErro(400, f"{cod} não é cadastro do Configurador de Tributos.")
    if not (md.get(cod) or {}).get("existe"):
        raise _TransErro(409, f"A tabela {cod} não existe na base destino ({destino}).")
    chave = chave_de(cod)
    if not chave:
        raise _TransErro(409, f"{cod} não tem chave estável nas duas bases (comparada pelo conteúdo) — "
                              f"não dá para escolher um registro só. Use ⇄ Transferir entre bases na lateral.")
    k = [str(x if x is not None else "").strip() for x in (k or [])]
    if len(k) != len(chave):
        raise _TransErro(400, f"Chave incompleta: {cod} usa {' + '.join(chave)}.")
    kf = lambda r, ch: [str(r.get(c) or "").strip() for c in ch]
    rec = next((r for r in regs("o", cod) if kf(r, chave) == k), None)
    if not rec:
        raise _TransErro(409, f"{cod} {' / '.join(k)} não está na última coleta da {origem}.")

    passos, vistos = [], set()

    def ids_da(c):
        return [x for x in (mo.get(c) or {}).get("colunas", []) if _trib_eh_id(x)]

    def filhos(c, r):
        """Itens ligados por <FILHA>_ID<PAI> ao ID técnico do registro."""
        idv = str(r.get(f"{c}_ID") or "").strip()
        if not idv:
            return
        for f2, (rot2, _g, tipo2) in TRIB_TABELAS.items():
            col = f"{f2}_ID{c}"
            if tipo2 != "cad" or f2 == c or col not in (mo.get(f2) or {}).get("colunas", []):
                continue
            if not (md.get(f2) or {}).get("existe"):
                continue
            n = sum(1 for x in regs("o", f2) if str(x.get(col) or "").strip() == idv)
            if n:
                add(f2, rot2, [(col, idv)], "incluir", None, [], f"itens de {c} ligados pelo {col}", n)

    def add(c, rot, pares, modo, ch, excluir, motivo, n=1):
        flt = filtro(c, pares)
        if (c, flt) in vistos:
            return
        vistos.add((c, flt))
        passos.append({"tabela": c, "rotulo": rot, "filtro": flt, "modo": modo, "chave": ch or [],
                       "campos_excluir": excluir, "motivo": motivo, "registros": n,
                       "descricao": " / ".join(v for _c, v in pares)})

    existe_dest = any(kf(r, chave) == k for r in regs("d", cod))
    rot = TRIB_TABELAS[cod][0]
    if existe_dest:
        add(cod, rot, list(zip(chave, k)), "incluir_alterar", chave, ids_da(cod),
            "registro escolhido — já existe no destino: atualiza os campos, mantém o ID do destino")
    else:
        add(cod, rot, list(zip(chave, k)), "incluir", chave, [], "registro escolhido — não existe no destino")
        filhos(cod, rec)

    if cod == "F2B":
        for src, csrc, dst, cdst, rot_ref, filt in TRIB_REFS:
            if src != "F2B":
                continue
            codigo = str(rec.get(f"F2B_{csrc}") or "").strip()
            col_dst = f"{dst}_{cdst}"
            if not codigo or col_dst not in (mo.get(dst) or {}).get("colunas", []):
                continue
            casa = lambda r: (str(r.get(col_dst) or "").strip() == codigo and
                              (not filt or str(r.get(filt[0]) or "").strip() == filt[1]))
            if any(casa(r) for r in regs("d", dst)):
                continue                                   # destino já tem
            achados = [r for r in regs("o", dst) if casa(r)]
            ch_dst = chave_de(dst)
            for r in achados:
                pares = ([(c, str(r.get(c) or "").strip()) for c in ch_dst] if ch_dst
                         else [(col_dst, codigo)] + ([(filt[0], filt[1])] if filt else []))
                add(dst, TRIB_TABELAS[dst][0], pares, "incluir", ch_dst, [],
                    f"{rot_ref} {codigo} usado pela regra e ausente no destino")
                filhos(dst, r)

    avisos = []
    if any(p["modo"] == "incluir_alterar" for p in passos):
        avisos.append("Alteração direta: o FISA170 normalmente grava uma NOVA versão e marca a antiga "
                      "(*_ALTERA = '1'); aqui o registro do destino é sobrescrito, sem histórico.")
    if any(c.endswith("_ID") for c in rec) and not existe_dest:
        avisos.append("O registro entra com o MESMO ID técnico da origem — é isso que mantém os itens "
                      "filhos ligados. Fórmulas (CIN) ligadas por outro nome de campo não entram no pacote: "
                      "confira na comparação depois de coletar de novo.")
    return {"origem": origem, "destino": destino, "tabela": cod, "k": k, "chave": chave,
            "existe_destino": existe_dest, "passos": passos, "avisos": avisos,
            "coleta_origem": col_o.get("concluido_em") or col_o.get("iniciado_em"),
            "coleta_destino": col_d.get("concluido_em") or col_d.get("iniciado_em")}


@app.post("/api/tributos/<customer>/transferir/plano")
def api_tributos_transferir_plano(customer):
    """Pacote de passos para levar UM registro da aba Tributos à outra base.
    Não grava nada: quem executa é o navegador, passo a passo, pela rota de
    lote /api/protheus/<cli>/transferir (simulação primeiro)."""
    if (r := require_interno()):
        return r
    if (d := deny_customer(customer)):
        return d
    b = request.get_json(silent=True) or {}
    origem = _amb_path(b.get("origem"))
    if not origem:
        return _err(400, "Origem inválida — use 'producao' ou 'teste'.")
    try:
        plano = _trib_plano(customer, b.get("tabela"), b.get("k"), origem)
    except psycopg2.errors.UndefinedTable:
        return _err(503, "A tabela cockpit.trib_coletas ainda não existe no Supabase.")
    except _TransErro as e:
        return _err(e.status, str(e))
    return _json({"ok": True, "customer": customer, **plano})


# ══════════════════════════════════════════════════════════════════════════════
#  PLANO DE VIRADA — Spec: docs/specs/2026-11-04-aba-plano-virada.md
#  SQL: docs/sql/2026-11-04-plano-virada.sql
# ══════════════════════════════════════════════════════════════════════════════
# Um plano por cliente (virada_planos: datas-marco, recomendação e janelas
# avaliadas) e as atividades (virada_itens) por fase. Consulta segue a aba
# liberada; escrever é só da equipe TOTVS. Excluir é lógico (ativo=false):
# o código PV-nnn não volta a ser usado.
VIRADA_FASES = ("preparacao", "testes", "go_nogo", "congelamento", "corte",
                "carga", "dia_d", "assistida", "fechamento")
VIRADA_STATUS = ("planejado", "em_andamento", "concluido", "bloqueado", "cancelado")
VIRADA_LADOS = ("TOTVS", "CLIENTE", "AMBOS")
VIRADA_CRIT = ("alta", "media", "baixa")
VIRADA_TEXTO = ("frente", "atividade", "detalhe", "resp_nome", "dependencia",
                "referencia", "observacao")
VIRADA_DATAS = ("data_inicio", "data_fim")
VIRADA_PLANO_DATAS = ("data_virada", "data_go_nogo", "data_congelamento",
                      "data_corte", "fim_assistida")


def _virada_data(v):
    """'' → None; aceita só AAAA-MM-DD (o <input type=date> manda assim)."""
    v = (str(v).strip() if v is not None else "")
    if not v:
        return None, None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        return None, f"Data inválida: {v} (use AAAA-MM-DD)."
    try:
        date.fromisoformat(v)
    except ValueError:
        return None, f"Data inválida: {v}."
    return v, None


def _virada_campos(b, novo=False):
    """Valida o que vem da tela. Devolve (campos, erro). Campo desconhecido é
    ignorado — customer, codigo e origem nunca vêm do corpo."""
    c = {}
    for k in VIRADA_TEXTO:
        if k in b:
            v = (str(b[k]).strip() if b[k] is not None else "")[:4000]
            c[k] = v or None
    for k, dom, msg in (("fase", VIRADA_FASES, "Fase inválida."), ("status", VIRADA_STATUS, "Status inválido."),
                        ("resp_lado", VIRADA_LADOS, "Responsável (lado) inválido."),
                        ("criticidade", VIRADA_CRIT, "Criticidade inválida.")):
        if k in b and b[k] not in (None, ""):
            if b[k] not in dom:
                return None, msg
            c[k] = b[k]
    for k in VIRADA_DATAS:
        if k in b:
            v, e = _virada_data(b[k])
            if e:
                return None, e
            c[k] = v
    if "criterio_go" in b:
        c["criterio_go"] = b["criterio_go"] in (True, 1, "1", "true", "on", "sim")
    if "ordem" in b and str(b["ordem"]).strip():
        try:
            c["ordem"] = int(b["ordem"])
        except (TypeError, ValueError):
            return None, "Ordem inválida."
    if novo:
        if not c.get("atividade"):
            return None, "Descreva a atividade."
        if not c.get("frente"):
            return None, "Informe a frente (processo/área)."
        if not c.get("fase"):
            return None, "Escolha a fase."
    else:
        for k, msg in (("atividade", "Descreva a atividade."), ("frente", "Informe a frente (processo/área).")):
            if k in c and not c[k]:
                return None, msg
    ini, fim = c.get("data_inicio"), c.get("data_fim")
    if ini and fim and fim < ini:
        return None, "A data fim não pode ser antes do início."
    return c, None


def _virada_proximo_codigo(cur, customer):
    cur.execute("""select coalesce(max(substring(codigo from '^PV-(\\d+)$')::int), 0) n
                   from cockpit.virada_itens where customer=%s""", (customer,))
    return f"PV-{(cur.fetchone()['n'] or 0) + 1:03d}"


@app.get("/api/virada/<customer>")
def api_virada(customer):
    if (d := require_auth()):
        return d
    if (d := deny_aba(customer, "virada")):
        return d
    try:
        plano = q("select * from cockpit.virada_planos where customer=%s", (customer,), one=True)
        itens = q("""select * from cockpit.virada_itens where customer=%s and ativo
                     order by array_position(%s::text[], fase), ordem, codigo""",
                  (customer, list(VIRADA_FASES)))
    except psycopg2.errors.UndefinedTable:
        return _err(503, "As tabelas do Plano de Virada ainda não existem no Supabase.")
    return _json({"ok": True, "customer": customer, "interno": eh_interno(),
                  "hoje": datetime.now(TZ_SP).date().isoformat(),
                  "plano": plano, "itens": itens})


@app.post("/api/virada/<customer>/item")
def api_virada_novo(customer):
    if (d := require_interno()):
        return d
    if (d := deny_customer(customer)):
        return d
    c, erro = _virada_campos(request.get_json(silent=True) or {}, novo=True)
    if erro:
        return _err(422, erro)
    por = current_user()
    with db() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        conn.autocommit = False
        # serializa a numeração do cliente (dois "incluir" ao mesmo tempo)
        cur.execute("select pg_advisory_xact_lock(hashtext('virada:' || %s))", (customer,))
        cod = _virada_proximo_codigo(cur, customer)
        if "ordem" not in c:
            cur.execute("""select coalesce(max(ordem), 0) + 1 n from cockpit.virada_itens
                           where customer=%s and fase=%s""", (customer, c["fase"]))
            c["ordem"] = cur.fetchone()["n"]
        cols = ["customer", "codigo", "origem", "created_by", "updated_by"] + list(c)
        cur.execute(f"""insert into cockpit.virada_itens ({', '.join(cols)})
                        values ({', '.join(['%s'] * len(cols))}) returning *""",
                    [customer, cod, "manual", por, por] + list(c.values()))
        row = cur.fetchone()
        conn.commit()
    return _json({"ok": True, "item": row})


def _virada_item(iid):
    """O customer vem do ITEM, nunca da URL."""
    return q("select * from cockpit.virada_itens where id=%s and ativo", (iid,), one=True)


@app.post("/api/virada/item/<int:iid>")
def api_virada_editar(iid):
    if (d := require_interno()):
        return d
    it = _virada_item(iid)
    if not it:
        return _err(404, "Item não encontrado.")
    if (d := deny_customer(it["customer"])):
        return d
    c, erro = _virada_campos(request.get_json(silent=True) or {})
    if erro:
        return _err(422, erro)
    ini = c.get("data_inicio", it["data_inicio"] and str(it["data_inicio"]))
    fim = c.get("data_fim", it["data_fim"] and str(it["data_fim"]))
    if ini and fim and str(fim) < str(ini):
        return _err(422, "A data fim não pode ser antes do início.")
    if not c:
        return _json({"ok": True, "item": it, "sem_mudanca": True})
    sets = ", ".join(f"{k}=%s" for k in c)
    row = q(f"""update cockpit.virada_itens set {sets}, updated_by=%s, updated_at=now()
                where id=%s returning *""", list(c.values()) + [current_user(), iid], one=True)
    return _json({"ok": True, "item": row})


@app.post("/api/virada/item/<int:iid>/excluir")
def api_virada_excluir(iid):
    if (d := require_interno()):
        return d
    it = _virada_item(iid)
    if not it:
        return _err(404, "Item não encontrado.")
    if (d := deny_customer(it["customer"])):
        return d
    execute("""update cockpit.virada_itens set ativo=false, updated_by=%s, updated_at=now()
               where id=%s""", (current_user(), iid))
    return _json({"ok": True})


@app.post("/api/virada/<customer>/plano")
def api_virada_plano(customer):
    """Datas-marco e recomendação. Cria o plano se o cliente ainda não tem."""
    if (d := require_interno()):
        return d
    if (d := deny_customer(customer)):
        return d
    b = request.get_json(silent=True) or {}
    c = {}
    for k in VIRADA_PLANO_DATAS:
        if k in b:
            v, e = _virada_data(b[k])
            if e:
                return _err(422, e)
            c[k] = v
    if "recomendacao" in b:
        c["recomendacao"] = (str(b["recomendacao"] or "").strip()[:8000]) or None
    atual = q("select data_virada from cockpit.virada_planos where customer=%s", (customer,), one=True)
    if not (c.get("data_virada") or (atual and "data_virada" not in c)):
        return _err(422, "Informe a data da virada.")
    if not c:
        return _json({"ok": True, "sem_mudanca": True})
    por = current_user()
    cols = ["customer", "updated_by"] + list(c)
    upd = ", ".join(f"{k}=excluded.{k}" for k in ["updated_by"] + list(c))
    row = q(f"""insert into cockpit.virada_planos ({', '.join(cols)})
                values ({', '.join(['%s'] * len(cols))})
                on conflict (customer) do update set {upd}, updated_at=now()
                returning *""", [customer, por] + list(c.values()), one=True)
    return _json({"ok": True, "plano": row})


# ═══════════════════════════════════════════════════════════════════════════
#  PROTÓTIPO CORE — trilha da proposta CRM → iPaaS → ZA3 → Painel → Contratos
#  Spec: docs/specs/2026-11-09-aba-prototipo-core.md
# ═══════════════════════════════════════════════════════════════════════════
# A pergunta da tela, durante o protótipo integrado (09–10/11/2026): "a
# proposta que a Aline acabou de digitar no CRM chegou? gravou ZA3? virou
# projeto? virou contrato? e os VALORES batem com o que a regra diz?".
#
# Transporte: o MESMO /tscmonit/query (só leitura) das outras abas. Diferenças
# de desenho que custam caro se desfeitas:
#
# 1. Os campos de cada tabela vêm do DICIONÁRIO (SX3) da base, não de uma lista
#    fixa. A proposta do CRM tem "variações e campos possíveis" — o que existe
#    na ZA3/ZA0/CN9 daquela base é o que a tela mostra. Campos virtuais
#    (X3_CONTEXT = 'V') ficam de fora: não existem no banco. Se o SX3 não puder
#    ser lido, vale a lista mínima conhecida (CORE_CAMPOS_MINIMOS).
# 2. Memo (JSON da proposta, memorial, IT, erro) é lido em HEXADECIMAL, em
#    pedaços de CORE_MEMO_CHUNK bytes. O CSV da REST separa por ';' e o JSON é
#    cheio de ';', aspas e quebras de linha — em hex só há [0-9A-F]. O Python
#    junta os pedaços, decodifica (UTF-8 → cp1252) e faz o json.loads.
# 3. A chave da cadeia é o CONTRATO da ZA3 (ZA3_CONTRA) e o CÓDIGO do projeto
#    (ZA0_CODIGO = CTD_ITEM = CNB_ITEMCTA = ZA1_CODIGO). O número da proposta
#    só existe dentro do JSON e no ZA0_PROPOS (50) × CN9_XOPORT (6).
# 4. Os CONCEITOS (catálogo C01–C25 do projeto Dígitro) são avaliados aqui,
#    comparando o que o JSON diz que deveria acontecer com o que as tabelas
#    mostram. Cada conceito devolve ok/alerta/erro/info e o par esperado ×
#    observado — a tela só desenha.

CORE_TABELAS = ("ZA3", "ZA0", "ZA1", "ZA4", "CN9", "CNA", "CNB", "CTD", "SB1")
CORE_MEMO_CHUNK = 1900            # bytes por pedaço (RAWTOHEX → 3800 chars < 4000 do Oracle)
CORE_MEMO_CHUNKS_LISTA = 1        # na lista basta o começo do JSON (nº da proposta)
CORE_MEMO_CHUNKS_TRILHA = 24      # 24 × 1900 ≈ 45 KB por memo
CORE_LISTA_LIMITE = 120
CORE_DIC_TTL = 600                # s de cache do dicionário por (customer, ambiente)
_CORE_DIC_CACHE = {}

# Campos mínimos, usados só se o SX3 não puder ser lido (ou não tiver a tabela).
CORE_CAMPOS_MINIMOS = {
    "ZA3": [("ZA3_FILIAL", "C"), ("ZA3_MSGID", "C"), ("ZA3_IDCRM", "C"), ("ZA3_ETAPA", "C"),
            ("ZA3_STG1", "C"), ("ZA3_STG2", "C"), ("ZA3_STIPA", "C"), ("ZA3_DTINC", "D"),
            ("ZA3_HRINC", "C"), ("ZA3_DTFIM", "D"), ("ZA3_HRFIM", "C"), ("ZA3_CONTRA", "C"),
            ("ZA3_PROJET", "M"), ("ZA3_OPORT", "M"), ("ZA3_ITOPOR", "M"), ("ZA3_ORDVEN", "M"),
            ("ZA3_JSONFI", "M"), ("ZA3_ERRO", "M")],
    "ZA0": [("ZA0_FILIAL", "C"), ("ZA0_CODIGO", "C"), ("ZA0_STATUS", "C"), ("ZA0_EMISSA", "D"),
            ("ZA0_NOME", "C"), ("ZA0_DESCRI", "C"), ("ZA0_IT", "M"), ("ZA0_MODALI", "C"),
            ("ZA0_NATURE", "C"), ("ZA0_PLATAF", "C"), ("ZA0_NUMSER", "C"), ("ZA0_TPPROD", "C"),
            ("ZA0_TPVEND", "C"), ("ZA0_MANUTE", "C"), ("ZA0_GARANT", "C"), ("ZA0_CONTRA", "C"),
            ("ZA0_PROPOS", "C"), ("ZA0_ORIGEM", "C"), ("ZA0_GESTOR", "C"), ("ZA0_VENDED", "C"),
            ("ZA0_VENSUP", "C"), ("ZA0_REPRES", "C"), ("ZA0_CODCON", "C"), ("ZA0_CONDIC", "C"),
            ("ZA0_CODCLI", "C"), ("ZA0_LOJCLI", "C"), ("ZA0_RAZCLI", "C"), ("ZA0_USUCLI", "C"),
            ("ZA0_USULOJ", "C"), ("ZA0_USURAZ", "C"), ("ZA0_RAZENT", "C"), ("ZA0_ENDENT", "C"),
            ("ZA0_ENDINS", "C")],
    "ZA1": [("ZA1_FILIAL", "C"), ("ZA1_CODIGO", "C"), ("ZA1_ITEM", "C"), ("ZA1_PRODUT", "C"),
            ("ZA1_DESCRI", "C"), ("ZA1_QUANT", "N"), ("ZA1_CRM", "C"), ("ZA1_AUTO", "C")],
    "ZA4": [("ZA4_FILIAL", "C"), ("ZA4_SEQUEN", "C"), ("ZA4_CODCLI", "C"), ("ZA4_LOJCLI", "C"),
            ("ZA4_CODPRJ", "C"), ("ZA4_TIPO", "C"), ("ZA4_PLATAF", "C"), ("ZA4_PRODUT", "C"),
            ("ZA4_NUMSER", "C"), ("ZA4_ORIGEM", "C"), ("ZA4_USER", "C"), ("ZA4_DATA", "D"),
            ("ZA4_HORA", "C"), ("ZA4_STATUS", "C")],
    "CN9": [("CN9_FILIAL", "C"), ("CN9_NUMERO", "C"), ("CN9_REVISA", "C"), ("CN9_SITUAC", "C"),
            ("CN9_TPCTO", "C"), ("CN9_DTINIC", "D"), ("CN9_DTFIM", "D"), ("CN9_VIGE", "N"),
            ("CN9_UNVIGE", "C"), ("CN9_VLTOT", "N"), ("CN9_CONDPG", "C"), ("CN9_ZCODVD", "C"),
            ("CN9_ZNOMVD", "C"), ("CN9_ZREPRE", "C"), ("CN9_ZMODAL", "C"), ("CN9_ZMEMOR", "M"),
            ("CN9_ZGARAA", "C"), ("CN9_ZMONIT", "C"), ("CN9_ZTABPR", "C"), ("CN9_ZUNNEG", "C"),
            ("CN9_XOPORT", "C"), ("CN9_XCRM", "C"), ("CN9_XEXEC1", "C"), ("CN9_XEXEC2", "C"),
            ("CN9_XEXEC3", "C"), ("CN9_XPART1", "N"), ("CN9_XPART2", "N"), ("CN9_XPART3", "N")],
    "CNA": [("CNA_FILIAL", "C"), ("CNA_CONTRA", "C"), ("CNA_REVISA", "C"), ("CNA_NUMERO", "C"),
            ("CNA_CLIENT", "C"), ("CNA_LOJACL", "C"), ("CNA_VLTOT", "N"), ("CNA_XPROJ", "C"),
            ("CNA_ZPLATA", "C")],
    "CNB": [("CNB_FILIAL", "C"), ("CNB_CONTRA", "C"), ("CNB_REVISA", "C"), ("CNB_NUMERO", "C"),
            ("CNB_ITEM", "C"), ("CNB_PRODUT", "C"), ("CNB_DESCRI", "C"), ("CNB_QUANT", "N"),
            ("CNB_VLUNIT", "N"), ("CNB_VLTOT", "N"), ("CNB_ITEMCTA", "C"), ("CNB_ZFATUR", "C")],
    "CTD": [("CTD_FILIAL", "C"), ("CTD_ITEM", "C"), ("CTD_DESC01", "C"), ("CTD_CLASSE", "C"),
            ("CTD_BLOQ", "C"), ("CTD_DTEXIS", "D")],
    "SB1": [("B1_FILIAL", "C"), ("B1_COD", "C"), ("B1_DESC", "C"), ("B1_TIPO", "C"),
            ("B1_UM", "C"), ("B1_GRUPO", "C"), ("B1_PRV1", "N"), ("B1_MSBLQL", "C"),
            ("B1_ZFATURA", "C"), ("B1_LOCPAD", "C")],
}

# Chaves que a trilha usa para ligar as tabelas. Se o dicionário tiver nomes
# diferentes, _core_chave() procura pelo padrão.
CORE_CHAVES = {
    "ZA0_COD": ("ZA0_CODIGO", r"^ZA0_(CODIGO|COD|PROJET|NUM)$"),
    "ZA1_COD": ("ZA1_CODIGO", r"^ZA1_(CODIGO|COD|PROJET|CODPRJ|NUMPRJ)$"),
    "ZA1_PROD": ("ZA1_PRODUT", r"^ZA1_(PRODUT|COD(PRO|PRD)|PRODUTO|ITEMSB1)$"),
    "ZA4_PRJ": ("ZA4_CODPRJ", r"^ZA4_(CODPRJ|PROJET|PROJ|CODIGO)$"),
    "CNA_PRJ": ("CNA_XPROJ", r"^CNA_(XPROJ|ZPROJ|PROJET|XPROJET)$"),
    "CNB_CTA": ("CNB_ITEMCTA", r"^CNB_ITEMCTA$"),
    "CNB_PROD": ("CNB_PRODUT", r"^CNB_PRODUT$"),
    "CTD_ITEM": ("CTD_ITEM", r"^CTD_ITEM$"),
}

CORE_LEGENDAS = {
    "ZA3_STG1": {"R": "Recebido", "P": "Processando", "L": "Liberado", "E": "Erro"},
    "ZA3_STG2": {"N": "Não liberado", "A": "Aguardando", "P": "Processando", "S": "Sucesso", "E": "Erro"},
    "ZA3_STIPA": {"N": "Não disponível", "A": "Aguardando", "P": "Enviando", "S": "Sucesso", "E": "Erro"},
    "ZA0_STATUS": {"1": "Em Implantação", "2": "Vigente", "3": "Não Vigente", "4": "Cancelado",
                   "5": "Devolvida", "6": "Em Produção", "7": "Em Devolução", "8": "Suspensa",
                   "9": "Migrada"},
    "ZA0_TPPROD": {"1": "Físico", "2": "Virtual"},
    "ZA0_TPVEND": {"1": "Venda Direta", "2": "Venda por Canais"},
    "ZA0_MODALI": {"1": "Venda Dígitro", "2": "Venda Representante", "3": "Locação",
                   "4": "Licenciamento de Software", "5": "Sem Ônus", "6": "Prestação de Serviços"},
    "CN9_ZMODAL": {"1": "Venda Dígitro", "2": "Venda Representante", "3": "Locação",
                   "4": "Licenciamento de Software", "5": "Sem Ônus", "6": "Prestação de Serviços"},
    "CN9_ZUNNEG": {"1": "NVC", "2": "NVD", "3": "GSD", "NVC": "NVC", "NVD": "NVD", "GSD": "GSD"},
    "CN9_SITUAC": {"01": "Em Elaboração", "02": "Em Aprovação", "03": "Emitido", "04": "Reprovado",
                   "05": "Vigente", "06": "Paralisado", "07": "Solic. Finalização", "08": "Finalizado",
                   "09": "Revisão", "10": "Revisado", "11": "Encerrado"},
    "CN9_TPCTO": {"001": "Locação", "002": "Suporte", "003": "SaaS", "004": "Licenciamento de Software",
                  "005": "Serviço"},
}

# Estágios do fluxo que a tela desenha (ordem = ordem no desenho).
CORE_ESTAGIOS = [
    {"id": "crm", "rotulo": "Proposta no CRM", "sub": "oportunidade · itens · ordens de venda"},
    {"id": "etapa1", "rotulo": "iPaaS → Etapa 1", "sub": "POST /api/v1/CRMIntegracao · ZA3"},
    {"id": "etapa2", "rotulo": "Etapa 2 · Sincronizar", "sub": "U_CRMPROJT · transação única"},
    {"id": "painel", "rotulo": "Painel de Projetos", "sub": "ZA0 · ZA1 · SB1 PRJ · CTD · NS"},
    {"id": "contrato", "rotulo": "Contratos", "sub": "CN9 · CNA planilhas · CNB itens"},
    {"id": "retorno", "rotulo": "Retorno ao CRM", "sub": "ZA3_STIPA · P11"},
]


def _core_dialeto(banco):
    b = (banco or "oracle").strip().lower()
    return b if b in BANCOS else "oracle"


def _core_memo_hex(col, banco, chunks, variante):
    """Expressões (uma por pedaço) que devolvem `chunks` × CORE_MEMO_CHUNK bytes
    do memo em HEX. `variante` 0 = forma principal do banco, 1 = alternativa,
    None = sem o memo. No Oracle o DBAccess grava memo como BLOB
    (RAWTOHEX(DBMS_LOB.SUBSTR)); se a base tiver CLOB vale a 2ª forma. No SQL
    Server o memo é IMAGE/VARBINARY — CONVERT(..., 2) dá hex sem o 0x."""
    if variante is None:
        return None
    n, b = CORE_MEMO_CHUNK, _core_dialeto(banco)
    offs = [1 + i * n for i in range(chunks)]
    if b == "mssql":
        if variante > 0:
            return None
        return [f"CONVERT(VARCHAR(MAX), SUBSTRING(CONVERT(VARBINARY(MAX), {col}), {o}, {n}), 2)"
                for o in offs]
    if b == "postgres":
        if variante > 0:
            return None
        return [f"ENCODE(SUBSTRING({col}::bytea FROM {o} FOR {n}), 'hex')" for o in offs]
    if variante == 0:
        return [f"RAWTOHEX(DBMS_LOB.SUBSTR({col}, {n}, {o}))" for o in offs]
    if variante == 1:
        return [f"RAWTOHEX(UTL_RAW.CAST_TO_RAW(DBMS_LOB.SUBSTR({col}, {n}, {o})))" for o in offs]
    return None


def _core_variantes(banco):
    """Ordem de tentativa das variantes de memo por banco (None = sem memo)."""
    return [0, 1, None] if _core_dialeto(banco) == "oracle" else [0, None]


def _core_hex_texto(hexs):
    """Junta os pedaços hex de um memo e devolve texto. Pedaço vazio encerra.
    UTF-8 primeiro (o iPaaS manda UTF-8); cp1252 se não for UTF-8 válido."""
    partes = []
    for h in hexs:
        h = (h or "").strip()
        if not h:
            break
        partes.append(h)
    raw = "".join(partes)
    if not raw:
        return ""
    try:
        b = bytes.fromhex(raw)
    except ValueError:
        return raw
    b = b.rstrip(b"\x00 ")
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("cp1252", errors="replace")


def _core_sql_dicionario(sufixo):
    s = (sufixo or "010").strip()
    tabs = ", ".join(f"'{t}'" for t in CORE_TABELAS)
    return (f"SELECT RTRIM(X3_ARQUIVO) AS ARQ, RTRIM(X3_CAMPO) AS CAMPO, X3_TIPO AS TIPO, "
            f"X3_TAMANHO AS TAM, X3_DECIMAL AS DEC, RTRIM(X3_TITULO) AS TITULO, "
            f"RTRIM(X3_ORDEM) AS ORDEM, X3_CONTEXT AS CTX, RTRIM(X3_CBOX) AS CBOX "
            f"FROM SX3{s} WHERE D_E_L_E_T_ = ' ' AND X3_ARQUIVO IN ({tabs}) "
            f"ORDER BY X3_ARQUIVO, X3_ORDEM")


def _core_dicionario(cfg, customer, amb):
    """{tabela: [{campo, tipo, tam, titulo, cbox}]} lido do SX3 da base, com
    cache curto. Sem SX3 → CORE_CAMPOS_MINIMOS. Campos virtuais ficam fora."""
    suf = (cfg.get("sufixo") or "010").strip()
    chave = (customer, amb, suf)
    agora = time.time()
    hit = _CORE_DIC_CACHE.get(chave)
    if hit and agora - hit[0] < CORE_DIC_TTL:
        return hit[1], hit[2]
    r = _mov_roda_sql(cfg, customer, amb, _core_sql_dicionario(suf), timeout=40)
    dic, origem = {}, "sx3"
    if r.get("ok"):
        for ln in _integ_csv(r.get("csv") or ""):
            if (ln.get("CTX") or "").strip().upper() == "V":
                continue
            tab = (ln.get("ARQ") or "").strip().upper()
            campo = (ln.get("CAMPO") or "").strip().upper()
            if not tab or not campo:
                continue
            dic.setdefault(tab, []).append({
                "campo": campo, "tipo": (ln.get("TIPO") or "C").strip().upper()[:1] or "C",
                "tam": _num(ln.get("TAM")), "dec": _num(ln.get("DEC")),
                "titulo": (ln.get("TITULO") or "").strip() or campo,
                "cbox": (ln.get("CBOX") or "").strip()})
    if not dic:
        origem = "minimo" if r.get("ok") else f"minimo ({r.get('erro') or 'SX3 não lido'})"
    for tab, lista in CORE_CAMPOS_MINIMOS.items():
        if not dic.get(tab):
            dic[tab] = [{"campo": c, "tipo": t, "tam": None, "dec": None, "titulo": c, "cbox": ""}
                        for c, t in lista]
    _CORE_DIC_CACHE[chave] = (agora, dic, origem)
    return dic, origem


def _num(v):
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _core_chave(dic, nome):
    """Nome real do campo-chave na base (ou o padrão, se o dicionário não
    tiver nenhum que case)."""
    padrao, rx = CORE_CHAVES[nome]
    tab = padrao[:3]
    nomes = [f["campo"] for f in dic.get(tab, [])]
    if padrao in nomes:
        return padrao
    for n in nomes:
        if re.match(rx, n):
            return n
    return padrao


def _core_ordem(dic, tab, *candidatos):
    """ORDER BY só com colunas que EXISTEM no dicionário da base (ZA4_SEQ ×
    ZA4_SEQUEN custou um ORA-00904 em 09/11). Sem nenhuma: R_E_C_N_O_."""
    nomes = {f["campo"] for f in dic.get(tab, [])}
    cols = []
    for c in candidatos:
        nome, _, dirc = c.partition(" ")
        if nome in nomes or nome == "R_E_C_N_O_":
            cols.append(c)
    return ", ".join(cols) if cols else "R_E_C_N_O_"


def _core_select(dic, tab, sufixo, where, order, banco, chunks, variante, limite=None):
    """SELECT de TODOS os campos reais da tabela, com os memos em hex."""
    s = (sufixo or "010").strip()
    cols = []
    for f in dic.get(tab, []):
        c = f["campo"]
        if f["tipo"] == "M":
            exprs = _core_memo_hex(c, banco, chunks, variante)
            if not exprs:
                continue
            cols += [f"{e} AS {c}__{i}" for i, e in enumerate(exprs)]
        elif f["tipo"] == "C":
            cols.append(f"RTRIM({c}) AS {c}")
        else:
            cols.append(c)
    cols.append("R_E_C_N_O_ AS RECNO")
    b = _core_dialeto(banco)
    top = f"TOP {int(limite)} " if (limite and b == "mssql") else ""
    sql = f"SELECT {top}{', '.join(cols)} FROM {tab}{s} WHERE D_E_L_E_T_ = ' '"
    if where:
        sql += f" AND ({where})"
    if order:
        sql += f" ORDER BY {order}"
    if limite and b == "oracle":
        # Subconsulta com ROWNUM: vale em qualquer versão do Oracle (FETCH FIRST só no 12c+)
        sql = f"SELECT * FROM ({sql}) WHERE ROWNUM <= {int(limite)}"
    elif limite and b == "postgres":
        sql += f" LIMIT {int(limite)}"
    return sql


def _core_linhas(csv_txt, dic, tab):
    """CSV → linhas com os memos já juntados e decodificados."""
    memos = [f["campo"] for f in dic.get(tab, []) if f["tipo"] == "M"]
    out = []
    for ln in _integ_csv(csv_txt):
        row = {}
        for k, v in ln.items():
            if "__" in k:
                continue
            row[k] = v
        for m in memos:
            pedacos = [ln.get(f"{m}__{i}") for i in range(CORE_MEMO_CHUNKS_TRILHA)
                       if f"{m}__{i}" in ln]
            if pedacos:
                row[m] = _core_hex_texto(pedacos)
        out.append(row)
    return out


def _core_lista_in(valores):
    vals = sorted({(v or "").strip() for v in valores if (v or "").strip()})
    if not vals:
        return None
    return ", ".join("'" + v.replace("'", "''") + "'" for v in vals)


def _core_roda(cfg, customer, amb, dic, tab, where, order, limite=None, chunks=1):  # noqa: C901
    """Roda o SELECT da tabela tentando as variantes de memo. Devolve
    (linhas, erro, variante_usada)."""
    ult = None
    for var in _core_variantes(cfg.get("banco")):
        sql = _core_select(dic, tab, cfg.get("sufixo"), where, order, cfg.get("banco"), chunks, var, limite)
        r = _mov_roda_sql(cfg, customer, amb, sql, timeout=50)
        if r.get("ok"):
            return _core_linhas(r.get("csv") or "", dic, tab), None, var
        ult = r.get("erro") or "falha"
        if r.get("nao_se_aplica"):
            break
    return [], ult, None


# ── JSON da proposta ─────────────────────────────────────────────────────────
def _core_json(texto):
    """json.loads tolerante: tira lixo depois do último '}' / ']' (memo com
    resto de gravação anterior) e devolve None se não for JSON."""
    t = (texto or "").strip()
    if not t:
        return None
    for tentativa in (t, t[: max(t.rfind("}"), t.rfind("]")) + 1]):
        if not tentativa:
            continue
        try:
            return json.loads(tentativa)
        except ValueError:
            continue
    return None


def _core_norm(s):
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower())


def _core_busca(obj, *nomes, lista=False):
    """Primeiro valor cujo NOME de chave (normalizado) seja um dos `nomes`,
    em qualquer profundidade. Com lista=True devolve todos os valores que
    forem list (ex.: ordensVenda)."""
    alvos = {_core_norm(n) for n in nomes}
    achados = []

    def anda(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if _core_norm(k) in alvos:
                    if lista:
                        if isinstance(v, list):
                            achados.append(v)
                    else:
                        achados.append(v)
                anda(v)
        elif isinstance(o, list):
            for v in o:
                anda(v)
    anda(obj)
    if lista:
        return achados[0] if achados else []
    for a in achados:
        if a not in (None, "", [], {}):
            return a
    return achados[0] if achados else None


def _core_txt(v):
    if v is None:
        return ""
    if isinstance(v, dict):
        for k in ("codigo", "code", "id", "valor", "value", "nome", "name", "descricao"):
            if k in v:
                return str(v[k])
        return json.dumps(v, ensure_ascii=False)
    return str(v).strip()


def _core_proposta_resumo(js):
    """Campos-chave do cabeçalho, com os nomes do de-para do Fluxo Sistêmico."""
    if not js:
        return {}
    cli = _core_busca(js, "cliente", "customer")
    return {
        "numeroProposta": _core_txt(_core_busca(js, "numeroProposta", "numProposta", "proposta", "proposalNumber")),
        "opportunityId": _core_txt(_core_busca(js, "opportunityId", "idOportunidade", "oportunidadeId")),
        "cliente": _core_txt(_core_busca(cli, "codigo", "code") if isinstance(cli, dict) else cli),
        "clienteLoja": _core_txt(_core_busca(cli, "loja", "store") if isinstance(cli, dict) else None),
        "clienteNome": _core_txt(_core_busca(cli, "nome", "razaoSocial", "name") if isinstance(cli, dict) else None),
        "tipoVenda": _core_txt(_core_busca(js, "tipoVenda", "tipoDeVenda", "saleType")),
        "modalidade": _core_txt(_core_busca(js, "modalidade")),
        "unidadeNegocio": _core_txt(_core_busca(js, "unidadeNegocio", "unidadeDeNegocio", "businessUnit")),
        "tabelaPreco": _core_txt(_core_busca(js, "tabelaPreco", "tabelaDePreco", "priceTable")),
        "condicaoPagamento": _core_txt(_core_busca(js, "condicaoPagamento", "condPagamento", "paymentCondition")),
        "vendedor": _core_txt(_core_busca(js, "consultorVendedor", "vendedor", "consultor", "seller")),
        "representante": _core_txt(_core_busca(js, "representante")),
        "garantia": _core_txt(_core_busca(js, "garantia")),
        "monitoramento": _core_txt(_core_busca(js, "monitoramento")),
        "memorialCalculo": _core_txt(_core_busca(js, "memorialCalculo", "memorial")),
        "valorTotal": _core_busca(js, "valorTotal", "valorTotalProposta", "totalValue"),
        "ordensVenda": _core_busca(js, "ordensVenda", "ordensDeVenda", "salesOrders", "ordemVenda", lista=True),
    }


def _core_ordens(js):
    """Ordens de venda normalizadas: plataforma, tipoProduto, descrição,
    natureza, itens (código, quantidade, valor unitário)."""
    out = []
    for ov in _core_busca(js, "ordensVenda", "ordensDeVenda", "salesOrders", "ordemVenda", lista=True) or []:
        if not isinstance(ov, dict):
            continue
        itens = []
        for it in (_core_busca(ov, "itens", "items", "produtos", lista=True) or []):
            if not isinstance(it, dict):
                continue
            prod = _core_busca(it, "produto", "product", "codigo", "codigoProduto", "code")
            itens.append({
                "codigo": _core_txt(_core_busca(prod, "codigo", "code") if isinstance(prod, dict) else prod),
                "descricao": _core_txt(_core_busca(it, "descricao", "description", "nome")),
                "quantidade": _num(_core_txt(_core_busca(it, "quantidade", "qtd", "quantity"))),
                "valorUnitario": _num(_core_txt(_core_busca(it, "valorUnitario", "precoUnitario", "unitPrice", "valor"))),
                "valorTotal": _num(_core_txt(_core_busca(it, "valorTotal", "total", "totalValue"))),
            })
        out.append({
            "id": _core_txt(_core_busca(ov, "id", "ordemVendaId", "salesOrderId", "numero")),
            "descricao": _core_txt(_core_busca(ov, "descricao", "description", "nome")),
            "plataforma": _core_txt(_core_busca(ov, "plataforma", "platform")),
            "tipoProduto": _core_txt(_core_busca(ov, "tipoProduto", "tipoDeProduto", "productType")),
            "natureza": _core_txt(_core_busca(ov, "natureza")),
            "tipoManutencao": _core_txt(_core_busca(ov, "tipoManutencao", "manutencao")),
            "instrucaoTecnica": _core_txt(_core_busca(ov, "instrucaoTecnica", "IT")),
            "clienteUsuario": _core_txt(_core_busca(ov, "clienteUsuario", "usuarioFinal")),
            "projetoOrigem": _core_txt(_core_busca(ov, "projetoOrigem", "origem")),
            "itens": itens,
            "valorTotal": sum((i["valorTotal"] or ((i["quantidade"] or 0) * (i["valorUnitario"] or 0))) for i in itens),
        })
    return out


# ── Conceitos (catálogo C01–C25) ─────────────────────────────────────────────
def _core_conceitos(resumo, ordens, za3, projetos, itens, prjs, ctds, cn9s, cnas, cnbs, ns):
    """Cada conceito → {cod, titulo, regra, nivel, esperado, observado, dica}.
    nivel: ok | alerta | erro | info | na (não se aplica / sem dado)."""
    C = []

    def add(cod, titulo, regra, nivel, esperado, observado, dica="", estagio="painel"):
        C.append({"cod": cod, "titulo": titulo, "regra": regra, "nivel": nivel,
                  "esperado": esperado, "observado": observado, "dica": dica, "estagio": estagio})

    cn9 = cn9s[0] if cn9s else None
    ok2 = (za3 or {}).get("ZA3_STG2") == "S"
    nprop = resumo.get("numeroProposta") or ""
    tem_json = bool(resumo)

    # C23 nº da proposta / ID da oportunidade — ZA0_PROPOS (50) × CN9_XOPORT (6)
    if tem_json:
        xop = (cn9 or {}).get("CN9_XOPORT", "")
        prop_prj = {p.get("ZA0_PROPOS", "") for p in projetos}
        if not ok2:
            add("C23", "Nº da proposta / ID da oportunidade", "ZA0_PROPOS (C50) recebe o número; CN9_XOPORT tem só 6 posições (P10)",
                "info", nprop or "—", "Etapa 2 ainda não gerou projeto/contrato", "", "crm")
        else:
            nivel = "ok" if nprop and prop_prj == {nprop} else ("alerta" if nprop else "info")
            if cn9 is not None and nprop and len(nprop) > 6 and xop and xop != nprop:
                nivel = "alerta"
            add("C23", "Nº da proposta / ID da oportunidade", "ZA0_PROPOS (C50) recebe o número; CN9_XOPORT tem só 6 posições (P10)",
                nivel, nprop or "—",
                f"ZA0_PROPOS: {', '.join(sorted(prop_prj)) or '—'} · CN9_XOPORT: {xop or '—'}",
                "Se o número tiver mais de 6 posições, o contrato guarda truncado ou vazio.", "contrato")

    # Cardinalidade: 1 projeto por OV, 1 contrato por oportunidade, 1 planilha por projeto
    if tem_json and ok2:
        n_ov, n_prj = len(ordens), len(projetos)
        add("CARD", "1 projeto por ordem de venda", "Cada item de ordensVenda[] gera um ZA0 (Etapa 2, passo 2)",
            "ok" if n_ov and n_ov == n_prj else ("alerta" if n_ov else "info"),
            f"{n_ov} ordem(ns) de venda", f"{n_prj} projeto(s) na ZA0 com este contrato", "", "painel")
        add("CARD2", "1 contrato por oportunidade · 1 planilha por projeto", "Etapa 2, passo 5 — CN9 única, uma CNA por ZA0",
            "ok" if len(cn9s) == 1 and len(cnas) == n_prj else ("erro" if not cn9s else "alerta"),
            f"1 contrato · {n_prj} planilha(s)", f"{len(cn9s)} contrato(s) na CN9 · {len(cnas)} planilha(s) na CNA", "", "contrato")

    # C07 físico × virtual → SB1 PRJ, NS, itens da CNB
    for ov, p in (zip(ordens, projetos) if (ordens and projetos and len(ordens) == len(projetos)) else []):
        cod = p.get("ZA0_CODIGO", "")
        tp = p.get("ZA0_TPPROD", "")
        its = [i for i in itens if i.get("_PRJ") == cod]
        auto = [i for i in its if (i.get("ZA1_AUTO") or "").upper() == "S"]
        prj_cod = [i.get("_PRODUTO", "") for i in auto]
        sb1 = [b for b in prjs if b.get("B1_COD") in prj_cod]
        cnb_p = [b for b in cnbs if (b.get("CNB_ITEMCTA") or "").replace(" ", "") == cod.replace(" ", "")]
        if tp == "1":   # físico
            n_ok = bool(auto) and bool(sb1)
            add("C07", f"Físico · projeto {cod}", "Ordem Físico → produto PRJ<seq><ano> criado no SB1 e incluído como item 'Gerado Aut.' (ZA1_AUTO = S)",
                "ok" if n_ok else "erro", "1 produto PRJ no SB1 + 1 item ZA1_AUTO = S",
                f"{len(auto)} item(ns) ZA1_AUTO · SB1: {', '.join(b.get('B1_COD','') for b in sb1) or 'nenhum'}",
                "", "painel")
            # C19 venda × locação
            modal = p.get("ZA0_MODALI", "") or resumo.get("modalidade", "")
            locacao = modal == "3" or _core_norm(modal).startswith("locacao")
            prj_na_cnb = [b for b in cnb_p if (b.get("CNB_PRODUT") or "").startswith(CRM_PRJ)]
            if locacao:
                add("C19", f"Locação com físico · {cod}", "LOCAÇÃO: o físico NÃO vai ao contrato; o valor é diluído no item 'Locação NGC' (Cássio, 02/11). O as-built põe o PRJ na CNB → ajustar Etapa 2",
                    "erro" if prj_na_cnb else "ok", "PRJ fora da CNB", f"{len(prj_na_cnb)} item(ns) PRJ na CNB deste projeto",
                    "Evidência da divergência as-built × regra: registrar.", "contrato")
            else:
                add("C19", f"Venda de físico · {cod}", "VENDA: o PRJ compõe o contrato (1 item na CNB com o valor total da ordem) e é vendido após a medição",
                    "ok" if len(prj_na_cnb) == 1 else ("alerta" if prj_na_cnb else "erro"),
                    "1 item PRJ na CNB", f"{len(prj_na_cnb)} item(ns) PRJ · {len(cnb_p)} item(ns) do projeto na CNB", "", "contrato")
            # valor do PRJ = Σ qtd × unitário da ordem
            if sb1 and ov.get("valorTotal"):
                prv = _num(sb1[0].get("B1_PRV1"))
                add("VAL", f"Valor do PRJ · {cod}", "Preço do produto do projeto = Σ qtd × valor unitário da ordem de venda",
                    "ok" if prv is not None and abs(prv - ov["valorTotal"]) < 0.01 else "alerta",
                    f"R$ {ov['valorTotal']:,.2f}", f"B1_PRV1 = {prv if prv is not None else '—'}", "", "painel")
        elif tp == "2":  # virtual
            nsv = (p.get("ZA0_NUMSER") or "").strip()
            add("C07", f"Virtual · projeto {cod}", "Ordem Virtual → NS automático V + 11 dígitos na inclusão; um item CNB por produto; não gera SB1",
                "ok" if nsv.startswith("V") and len(nsv) == 12 and not auto else ("alerta" if nsv else "erro"),
                "ZA0_NUMSER = Vnnnnnnnnnnn · sem item 'Gerado Aut.'",
                f"NS: {nsv or 'vazio'} · {len(auto)} item(ns) ZA1_AUTO · {len(cnb_p)} item(ns) na CNB para {len([i for i in its if (i.get('ZA1_CRM') or '').upper()=='S'])} item(ns) CRM",
                "", "painel")
        # C18 valor zero só no projeto
        zeros = [i for i in ov.get("itens", []) if (i.get("valorUnitario") or 0) == 0 and (i.get("valorTotal") or 0) == 0]
        tem_valor = any(((i.get("valorUnitario") or 0) > 0 or (i.get("valorTotal") or 0) > 0) for i in ov.get("itens", []))
        if zeros and tem_valor:
            cods0 = {i["codigo"] for i in zeros}
            na_cnb = [b for b in cnb_p if (b.get("CNB_PRODUT") or "") in cods0]
            add("C18", f"Itens com valor zero · {cod}", "Item com valor ≠ 0 vai ao contrato e é faturável; valor zero fica só no projeto (Cássio, 02/11)",
                "erro" if na_cnb else "ok", f"{len(zeros)} item(ns) zero só na ZA1",
                f"{len(na_cnb)} item(ns) zero encontrados na CNB", "", "contrato")
        # C06 plataforma projeto × planilha
        cna_p = [a for a in cnas if (a.get("_PRJ") or "").replace(" ", "") == cod.replace(" ", "")]
        if cna_p:
            add("C06", f"Plataforma · {cod}", "plataforma da OV → ZA0_PLATAF e CNA_ZPLATA (imutável no projeto)",
                "ok" if (cna_p[0].get("CNA_ZPLATA") or "") == (p.get("ZA0_PLATAF") or "") else "alerta",
                f"OV: {ov.get('plataforma') or '—'}", f"ZA0_PLATAF {p.get('ZA0_PLATAF') or '—'} · CNA_ZPLATA {cna_p[0].get('CNA_ZPLATA') or '—'}", "", "contrato")
        # C02 IT
        if ov.get("instrucaoTecnica"):
            add("C02", f"Instrução Técnica · {cod}", "instrucaoTecnica → ZA0_IT (projeto, não contrato; 4.000 caracteres)",
                "ok" if (p.get("ZA0_IT") or "").strip() else "erro", f"{len(ov['instrucaoTecnica'])} caracteres no JSON",
                f"ZA0_IT com {len((p.get('ZA0_IT') or '').strip())} caracteres", "", "painel")
        # CTD
        ctd = [c for c in ctds if (c.get("CTD_ITEM") or "").replace(" ", "") == cod.replace(" ", "")]
        add("CTD", f"Item Contábil · {cod}", "Elo de tudo: CTD com o mesmo código do projeto (ZA0_CODIGO = CTD_ITEM = CNB_ITEMCTA)",
            "ok" if ctd else "erro", "1 CTD", f"{len(ctd)} CTD · {len(cnb_p)} item(ns) CNB com ITEMCTA = projeto", "", "painel")

    # Cabeçalho × contrato
    if cn9 is not None and tem_json:
        # C03 tipo de venda → CN9_TPCTO
        tv = resumo.get("tipoVenda") or ""
        add("C03", "Tipo de Venda → tipo de contrato", "tipoVenda com os códigos da CN1 (001 Locação … 005 Serviço, 06/11) → CN9_TPCTO",
            "ok" if tv and (cn9.get("CN9_TPCTO") or "").lstrip("0") == tv.lstrip("0") else ("alerta" if tv else "info"),
            tv or "—", f"CN9_TPCTO = {cn9.get('CN9_TPCTO') or '—'} ({CORE_LEGENDAS['CN9_TPCTO'].get(cn9.get('CN9_TPCTO') or '', '')})", "", "contrato")
        # C04 modalidade
        mo = resumo.get("modalidade") or ""
        add("C04", "Modalidade", "modalidade 1–6 → ZA0_MODALI (todos os projetos) e CN9_ZMODAL",
            "ok" if mo and (cn9.get("CN9_ZMODAL") or "") == mo and all((p.get("ZA0_MODALI") or "") == mo for p in projetos) else ("alerta" if mo else "info"),
            f"{mo} {CORE_LEGENDAS['ZA0_MODALI'].get(mo, '')}".strip() or "—",
            f"CN9_ZMODAL {cn9.get('CN9_ZMODAL') or '—'} · ZA0_MODALI {', '.join(sorted({p.get('ZA0_MODALI') or '—' for p in projetos}))}", "", "contrato")
        # C05 unidade de negócio
        un = resumo.get("unidadeNegocio") or ""
        add("C05", "Unidade de Negócio", "unidadeNegocio NVC/NVD/GSD → CN9_ZUNNEG (sem duplicar campo, MIT044 §18)",
            "ok" if un and CORE_LEGENDAS["CN9_ZUNNEG"].get(cn9.get("CN9_ZUNNEG") or "", "") == CORE_LEGENDAS["CN9_ZUNNEG"].get(un, un) else ("alerta" if un else "info"),
            un or "—", f"CN9_ZUNNEG = {cn9.get('CN9_ZUNNEG') or '—'}", "", "contrato")
        # C13 tabela de preço
        tb = resumo.get("tabelaPreco") or ""
        add("C13", "Tabela de Preço", "tabelaPreco (CRM usa a 08, 05/11) → CN9_ZTABPR",
            "ok" if tb and (cn9.get("CN9_ZTABPR") or "").lstrip("0") == tb.lstrip("0") else ("alerta" if tb else "info"),
            tb or "—", f"CN9_ZTABPR = {cn9.get('CN9_ZTABPR') or '—'}", "", "contrato")
        # C12 condição → vigência
        cp = resumo.get("condicaoPagamento") or ""
        m = re.match(r"^C(\d{1,3})$", cp.upper())
        meses_esp = int(m.group(1)) if m else 1
        vig = _num(cn9.get("CN9_VIGE"))
        add("C12", "Condição de pagamento → vigência", "'C'+meses define a vigência do contrato (C12 = 12 meses); fora do padrão = 1 mês",
            "ok" if vig is not None and int(vig) == meses_esp else ("alerta" if cp else "info"),
            f"{cp or '—'} → {meses_esp} mês(es)", f"CN9_VIGE = {vig if vig is not None else '—'} {cn9.get('CN9_UNVIGE') or ''} · {cn9.get('CN9_DTINIC') or ''} → {cn9.get('CN9_DTFIM') or ''}",
            "Dia de vencimento das parcelas (20 ou 30) ainda sem regra.", "contrato")
        # C01 memorial
        mem_json = resumo.get("memorialCalculo") or ""
        mem_cn9 = (cn9.get("CN9_ZMEMOR") or "").strip()
        add("C01", "Memorial de Cálculo", "memorialCalculo (≤ 4.000) → CN9_ZMEMOR, aba Outros/Integração CRM; Contratos não altera (auditoria); não vai ao projeto",
            ("ok" if mem_cn9 else "erro") if mem_json else ("alerta" if not mem_cn9 else "ok"),
            f"{len(mem_json)} caracteres no JSON" if mem_json else "não veio no JSON (opcional na v3 — M3)",
            f"CN9_ZMEMOR com {len(mem_cn9)} caracteres", "M1: acima de 4.000 → documento/anexo/link.", "contrato")
        # C16 vendedor / representante
        vd = resumo.get("vendedor") or ""
        add("C16", "Vendedor e representante", "consultorVendedor.codigo (SA3) → ZA0_VENDED e CN9_ZCODVD; representante → ZA0_REPRES / CN9_ZREPRE (de-para P16, campo-mestre P15)",
            "ok" if vd and (cn9.get("CN9_ZCODVD") or "") == vd else ("alerta" if vd else "info"),
            f"vendedor {vd or '—'} · representante {resumo.get('representante') or '—'}",
            f"CN9_ZCODVD {cn9.get('CN9_ZCODVD') or '—'} ({cn9.get('CN9_ZNOMVD') or ''}) · CN9_ZREPRE {cn9.get('CN9_ZREPRE') or '—'}",
            "Em 30/10 o CRM mandou só o ID do usuário, não o código SA3.", "contrato")
        # C17 participação
        parts = [(_num(cn9.get(f"CN9_XPART{i}")) or 0) for i in (1, 2, 3)]
        if any(parts) or any((cn9.get(f"CN9_XEXEC{i}") or "").strip() for i in (1, 2, 3)):
            add("C17", "Participação comercial", "CN9_XEXEC1–3 / CN9_XPART1–3; percentuais independentes (06/11), Cléo valida antes da assinatura",
                "info", "percentuais informados pelo CRM/Contratos", " · ".join(f"{cn9.get(f'CN9_XEXEC{i}') or '—'}: {parts[i-1]:g}%" for i in (1, 2, 3)), "", "contrato")
        # C10/C11 garantia e monitoramento
        add("C10", "Garantia e monitoramento", "garantia → ZA0_GARANT + CN9_ZGARAA; monitoramento → CN9_ZMONIT",
            "ok" if (cn9.get("CN9_ZGARAA") or "").strip() and (cn9.get("CN9_ZMONIT") or "").strip() else "alerta",
            f"garantia '{resumo.get('garantia') or '—'}' · monitoramento '{resumo.get('monitoramento') or '—'}'",
            f"CN9_ZGARAA '{cn9.get('CN9_ZGARAA') or '—'}' · CN9_ZMONIT '{cn9.get('CN9_ZMONIT') or '—'}'", "", "contrato")
        # Valor total
        tot_cnb = sum((_num(b.get("CNB_VLTOT")) or 0) for b in cnbs)
        tot_ov = sum(o.get("valorTotal") or 0 for o in ordens)
        if tot_ov or tot_cnb:
            add("VALC", "Valor do contrato", "Σ itens das ordens de venda (≠ 0) = Σ CNB_VLTOT; CN9_VLTOT acompanha",
                "ok" if abs(tot_ov - tot_cnb) < 0.01 else "alerta",
                f"R$ {tot_ov:,.2f}", f"CNB: R$ {tot_cnb:,.2f} · CN9_VLTOT: {cn9.get('CN9_VLTOT') or '—'}",
                "Em LOCAÇÃO o físico é diluído no item Locação NGC — diferença esperada.", "contrato")

    # C14 três clientes
    if tem_json and projetos:
        p = projetos[0]
        usu = {(q.get("ZA0_USUCLI") or "").strip() for q in projetos} - {""}
        add("C14", "Três clientes", "cliente principal (cabeçalho) → ZA0_CODCLI/LOJCLI; cliente usuário/entrega (OV) → ZA0_USUCLI/USULOJ/USURAZ; faturamento = contrato",
            "ok" if (p.get("ZA0_CODCLI") or "") == (resumo.get("cliente") or p.get("ZA0_CODCLI")) else "alerta",
            f"principal {resumo.get('cliente') or '—'}/{resumo.get('clienteLoja') or '—'} · usuário {', '.join(o.get('clienteUsuario') or '—' for o in ordens)}",
            f"ZA0_CODCLI {p.get('ZA0_CODCLI') or '—'}/{p.get('ZA0_LOJCLI') or '—'} {p.get('ZA0_RAZCLI') or ''} · usuário(s): {', '.join(sorted(usu)) or 'nenhum'}",
            "P17: cliente usuário veio sem loja em 30/10.", "painel")

    # Retorno ao CRM
    st = (za3 or {}).get("ZA3_STIPA") or ""
    add("P11", "Retorno ao CRM (ZA3_STIPA)", "A especificação cria o status de retorno, mas não define o que volta ao CRM nem quando (P11). Hoje o resultado chega por e-mail (MV_ZMAILPP)",
        "erro" if st == "E" else ("ok" if st == "S" else "info"), "S quando implementado",
        f"ZA3_STIPA = {st or '—'} ({CORE_LEGENDAS['ZA3_STIPA'].get(st, 'não implementado')})", "", "retorno")
    return C


def _core_estagios(za3, resumo, ordens, projetos, itens, cn9s, cnas, cnbs):
    """Nível e resumo de cada estágio do fluxo (o que a tela desenha como
    card). O detalhe (campos) vai à parte."""
    s1, s2, sti = (za3 or {}).get("ZA3_STG1") or "", (za3 or {}).get("ZA3_STG2") or "", (za3 or {}).get("ZA3_STIPA") or ""
    est = {e["id"]: {**e, "nivel": "na", "resumo": [], "kpis": []} for e in CORE_ESTAGIOS}

    crm = est["crm"]
    if resumo:
        crm["nivel"] = "ok"
        crm["kpis"] = [("Proposta", resumo.get("numeroProposta") or "—"), ("Ordens de venda", len(ordens)),
                       ("Itens", sum(len(o["itens"]) for o in ordens)),
                       ("Valor", f"R$ {sum(o['valorTotal'] or 0 for o in ordens):,.2f}")]
        crm["resumo"] = [f"Tipo de venda {resumo.get('tipoVenda') or '—'} · modalidade {resumo.get('modalidade') or '—'} · UN {resumo.get('unidadeNegocio') or '—'}",
                         f"Cliente {resumo.get('cliente') or '—'}/{resumo.get('clienteLoja') or '—'} {resumo.get('clienteNome') or ''}".strip()]
    elif za3:
        crm["nivel"] = "alerta"
        crm["resumo"] = ["JSON da proposta não pôde ser lido (memo vazio ou inválido)."]

    e1 = est["etapa1"]
    if za3:
        e1["nivel"] = {"L": "ok", "E": "erro", "R": "alerta", "P": "alerta"}.get(s1, "na")
        e1["kpis"] = [("Etapa 1", f"{s1} · {CORE_LEGENDAS['ZA3_STG1'].get(s1, '—')}"),
                      ("messageId", (za3.get("ZA3_MSGID") or "—")[:40]),
                      ("Recebido em", f"{_core_data(za3.get('ZA3_DTINC'))} {za3.get('ZA3_HRINC') or ''}".strip())]
        if s1 == "E":
            e1["resumo"] = [(za3.get("ZA3_ERRO") or "erro sem detalhe")[:600]]

    e2 = est["etapa2"]
    if za3:
        e2["nivel"] = {"S": "ok", "E": "erro", "A": "alerta", "P": "alerta", "N": "na"}.get(s2, "na")
        e2["kpis"] = [("Etapa 2", f"{s2} · {CORE_LEGENDAS['ZA3_STG2'].get(s2, '—')}"),
                      ("Contrato", za3.get("ZA3_CONTRA") or "—"),
                      ("Concluído em", f"{_core_data(za3.get('ZA3_DTFIM'))} {za3.get('ZA3_HRFIM') or ''}".strip() or "—")]
        if s2 == "E":
            e2["resumo"] = [(za3.get("ZA3_ERRO") or "erro sem detalhe")[:600]]
        elif s2 == "A":
            e2["resumo"] = ["Aguardando o Sincronizar (U_CRMPROJT sem agendamento até fechar os de-paras)."]
        if za3.get("ZA3_PROJET"):
            e2["resumo"].append(f"Projetos gravados na ZA3: {za3['ZA3_PROJET'][:200]}")

    pa = est["painel"]
    if projetos:
        pa["nivel"] = "ok"
        fis = sum(1 for p in projetos if p.get("ZA0_TPPROD") == "1")
        pa["kpis"] = [("Projetos", len(projetos)), ("Físicos / virtuais", f"{fis} / {len(projetos) - fis}"),
                      ("Itens ZA1", len(itens)), ("Itens CRM", sum(1 for i in itens if (i.get("ZA1_CRM") or "").upper() == "S"))]
        pa["resumo"] = [f"{p.get('ZA0_CODIGO')} · {p.get('ZA0_NOME') or ''} · {CORE_LEGENDAS['ZA0_STATUS'].get(p.get('ZA0_STATUS') or '', p.get('ZA0_STATUS') or '')}" for p in projetos[:6]]
    elif s2 == "S":
        pa["nivel"] = "erro"
        pa["resumo"] = ["Etapa 2 com sucesso, mas nenhum ZA0 com este contrato."]

    co = est["contrato"]
    if cn9s:
        c = cn9s[0]
        co["nivel"] = "ok" if len(cn9s) == 1 else "alerta"
        co["kpis"] = [("Contrato", f"{c.get('CN9_NUMERO')} rev. {c.get('CN9_REVISA') or '—'}"),
                      ("Situação", f"{c.get('CN9_SITUAC')} · {CORE_LEGENDAS['CN9_SITUAC'].get(c.get('CN9_SITUAC') or '', '')}"),
                      ("Planilhas / itens", f"{len(cnas)} / {len(cnbs)}"),
                      ("Valor", f"R$ {sum((_num(b.get('CNB_VLTOT')) or 0) for b in cnbs):,.2f}")]
        co["resumo"] = [f"Tipo {c.get('CN9_TPCTO') or '—'} · vigência {c.get('CN9_VIGE') or '—'} {c.get('CN9_UNVIGE') or ''} · {_core_data(c.get('CN9_DTINIC'))} → {_core_data(c.get('CN9_DTFIM'))}"]
    elif s2 == "S":
        co["nivel"] = "erro"
        co["resumo"] = ["Etapa 2 com sucesso, mas o contrato da ZA3 não está na CN9."]

    re_ = est["retorno"]
    re_["nivel"] = {"S": "ok", "E": "erro", "A": "alerta", "P": "alerta"}.get(sti, "na")
    re_["kpis"] = [("STIPA", f"{sti or '—'} · {CORE_LEGENDAS['ZA3_STIPA'].get(sti, 'não implementado (P11)')}")]
    return [est[e["id"]] for e in CORE_ESTAGIOS]


def _core_data(v):
    v = (v or "").strip()
    if re.fullmatch(r"\d{8}", v):
        return f"{v[6:8]}/{v[4:6]}/{v[0:4]}"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}.*", v):
        return f"{v[8:10]}/{v[5:7]}/{v[0:4]}"
    return v


def _core_gate(customer):
    """Leitura da trilha é operação na base (usa licença no REST): só equipe
    TOTVS, como as outras coletas. A aba em si é liberável ao cliente para
    ver o que foi exportado/publicado."""
    if (r := require_interno()):
        return r
    return deny_aba(customer, "core")


def _core_cfg(customer):
    amb = _amb_path(request.args.get("ambiente") or "teste")
    if not amb:
        return None, None, _err(400, "Ambiente inválido — use 'producao' ou 'teste'.")
    cfg, erro = _mov_cfg_valida(customer, amb)
    if erro:
        return None, amb, _err(409, erro)
    if not (cfg.get("sufixo") or "").strip():
        return None, amb, _err(409, "Informe o sufixo das tabelas no ⚙ Ambiente (ex.: 010).")
    return cfg, amb, None


@app.get("/api/core/<customer>/propostas")
def api_core_propostas(customer):
    """Últimas mensagens da ZA3 (uma linha por messageId), com o começo do
    JSON lido para mostrar o nº da proposta e o cliente, mais os projetos e o
    contrato já encontrados.

        GET /api/core/000348D0/propostas?ambiente=teste&limite=60
    """
    if (d := _core_gate(customer)):
        return d
    cfg, amb, erro = _core_cfg(customer)
    if erro:
        return erro
    ini = time.time()
    dic, origem = _core_dicionario(cfg, customer, amb)
    limite = max(10, min(int(request.args.get("limite") or CORE_LISTA_LIMITE), 500))
    za3, erro3, var = _core_roda(cfg, customer, amb, dic, "ZA3", None,
                                 "ZA3_DTINC DESC, ZA3_HRINC DESC, R_E_C_N_O_ DESC",
                                 limite=limite, chunks=CORE_MEMO_CHUNKS_LISTA)
    if erro3 and not za3:
        _log_coleta(customer, amb, "core_lista", ini, False, erro=erro3)
        return _err(502, f"Não foi possível ler a ZA3: {erro3}")
    za3 = za3[:limite]
    contras = _core_lista_in([z.get("ZA3_CONTRA") for z in za3])
    projetos, cn9s = [], []
    if contras:
        projetos, _, _ = _core_roda(cfg, customer, amb, dic, "ZA0", f"RTRIM(ZA0_CONTRA) IN ({contras})",
                                    "ZA0_CODIGO", chunks=1)
        cn9s, _, _ = _core_roda(cfg, customer, amb, dic, "CN9", f"RTRIM(CN9_NUMERO) IN ({contras})",
                                "CN9_NUMERO, CN9_REVISA", chunks=1)
    por_ct_p, por_ct_c = {}, {}
    for p in projetos:
        por_ct_p.setdefault((p.get("ZA0_CONTRA") or "").strip(), []).append(p)
    for c in cn9s:
        por_ct_c.setdefault((c.get("CN9_NUMERO") or "").strip(), []).append(c)
    lista = []
    for z in za3:
        js = _core_json(z.get("ZA3_JSONFI") or z.get("ZA3_OPORT") or "")
        res = _core_proposta_resumo(js) if js else {}
        bruto = (z.get("ZA3_JSONFI") or z.get("ZA3_OPORT") or "")
        if not res.get("numeroProposta"):
            m = re.search(r'"numero(?:Da)?Proposta"\s*:\s*"?([^",}]*)', bruto, re.I)
            if m:
                res["numeroProposta"] = m.group(1).strip()
        ct = (z.get("ZA3_CONTRA") or "").strip()
        prjs = por_ct_p.get(ct, []) if ct else []
        lista.append({
            "msgid": z.get("ZA3_MSGID"), "idcrm": z.get("ZA3_IDCRM"), "etapa": z.get("ZA3_ETAPA"),
            "stg1": z.get("ZA3_STG1"), "stg2": z.get("ZA3_STG2"), "stipa": z.get("ZA3_STIPA"),
            "dtinc": z.get("ZA3_DTINC"), "hrinc": z.get("ZA3_HRINC"),
            "dtfim": z.get("ZA3_DTFIM"), "hrfim": z.get("ZA3_HRFIM"),
            "contrato": ct, "recno": z.get("RECNO"),
            "proposta": res.get("numeroProposta") or (prjs[0].get("ZA0_PROPOS") if prjs else "") or "",
            "cliente": res.get("clienteNome") or res.get("cliente") or (prjs[0].get("ZA0_RAZCLI") if prjs else "") or "",
            "tipo_venda": res.get("tipoVenda") or "", "modalidade": res.get("modalidade") or "",
            "ordens": len(res.get("ordensVenda") or []) if res else None,
            "projetos": len(prjs), "contrato_cn9": bool(por_ct_c.get(ct)) if ct else False,
            "erro": (z.get("ZA3_ERRO") or "")[:300],
        })
    _log_coleta(customer, amb, "core_lista", ini, True, linhas=len(lista))
    return _json({"ok": True, "ambiente": amb, "customer": customer, "lido_em": datetime.now(TZ_SP).isoformat(),
                  "dicionario": origem, "memo_variante": var, "banco": cfg.get("banco"),
                  "propostas": lista, "estagios": CORE_ESTAGIOS, "legendas": CORE_LEGENDAS,
                  "ms": int((time.time() - ini) * 1000)})


@app.get("/api/core/<customer>/trilha")
def api_core_trilha(customer):
    """A trilha completa de UMA mensagem da ZA3: JSON da proposta, ZA3, ZA0/ZA1
    (+ SB1 PRJ, CTD, ZA4), CN9/CNA/CNB, estágios e conceitos.

        GET /api/core/000348D0/trilha?ambiente=teste&msgid=…   (ou &idcrm=… / &recno=…)
    """
    if (d := _core_gate(customer)):
        return d
    cfg, amb, erro = _core_cfg(customer)
    if erro:
        return erro
    msgid = (request.args.get("msgid") or "").strip()
    idcrm = (request.args.get("idcrm") or "").strip()
    recno = (request.args.get("recno") or "").strip()
    if not (msgid or idcrm or recno):
        return _err(400, "Informe msgid, idcrm ou recno.")
    ini = time.time()
    dic, origem = _core_dicionario(cfg, customer, amb)
    esc = lambda v: v.replace("'", "''")  # noqa: E731
    if recno and recno.isdigit():
        where = f"R_E_C_N_O_ = {int(recno)}"
    elif msgid:
        where = f"RTRIM(ZA3_MSGID) = '{esc(msgid)}'"
    else:
        where = f"RTRIM(ZA3_IDCRM) = '{esc(idcrm)}'"
    za3s, erro3, var = _core_roda(cfg, customer, amb, dic, "ZA3", where,
                                  "ZA3_DTINC DESC, ZA3_HRINC DESC, R_E_C_N_O_ DESC",
                                  chunks=CORE_MEMO_CHUNKS_TRILHA)
    if erro3 and not za3s:
        return _err(502, f"Não foi possível ler a ZA3: {erro3}")
    if not za3s:
        return _err(404, "Mensagem não encontrada na ZA3 desta base.")
    za3 = za3s[0]
    # Outras mensagens da mesma oportunidade (reprocessamentos)
    irmas = []
    if za3.get("ZA3_IDCRM"):
        irmas, _, _ = _core_roda(cfg, customer, amb, dic, "ZA3",
                                 f"RTRIM(ZA3_IDCRM) = '{esc(za3['ZA3_IDCRM'].strip())}'",
                                 "ZA3_DTINC DESC, ZA3_HRINC DESC", chunks=0)
    js = _core_json(za3.get("ZA3_JSONFI") or "") or _core_json(za3.get("ZA3_OPORT") or "")
    # Se o consolidado não tiver as ordens, junta os três blocos
    if js is not None and not _core_busca(js, "ordensVenda", "ordensDeVenda", "salesOrders", "ordemVenda", lista=True):
        extra = {}
        for campo, chave in (("ZA3_OPORT", "oportunidade"), ("ZA3_ITOPOR", "itens"), ("ZA3_ORDVEN", "ordensVenda")):
            j = _core_json(za3.get(campo) or "")
            if j is not None:
                extra[chave] = j
        if extra.get("ordensVenda") is not None:
            js = {"consolidado": js, **extra}
    resumo = _core_proposta_resumo(js) if js is not None else {}
    ordens = _core_ordens(js) if js is not None else []

    ct = (za3.get("ZA3_CONTRA") or "").strip()
    projetos, itens, prjs, ctds, cn9s, cnas, cnbs, ns, avisos = [], [], [], [], [], [], [], [], []
    k_za0, k_za1, k_za1p = _core_chave(dic, "ZA0_COD"), _core_chave(dic, "ZA1_COD"), _core_chave(dic, "ZA1_PROD")
    k_za4, k_cna, k_cnb_cta, k_ctd = _core_chave(dic, "ZA4_PRJ"), _core_chave(dic, "CNA_PRJ"), _core_chave(dic, "CNB_CTA"), _core_chave(dic, "CTD_ITEM")
    if ct:
        ctq = esc(ct)
        projetos, e, _ = _core_roda(cfg, customer, amb, dic, "ZA0", f"RTRIM(ZA0_CONTRA) = '{ctq}'", _core_ordem(dic, "ZA0", k_za0), chunks=3)
        if e:
            avisos.append(f"ZA0: {e}")
        cn9s, e, _ = _core_roda(cfg, customer, amb, dic, "CN9", f"RTRIM(CN9_NUMERO) = '{ctq}'", _core_ordem(dic, "CN9", "CN9_REVISA DESC"), chunks=3)
        if e:
            avisos.append(f"CN9: {e}")
        cnas, e, _ = _core_roda(cfg, customer, amb, dic, "CNA", f"RTRIM(CNA_CONTRA) = '{ctq}'", _core_ordem(dic, "CNA", "CNA_REVISA DESC", "CNA_NUMERO"), chunks=1)
        if e:
            avisos.append(f"CNA: {e}")
        cnbs, e, _ = _core_roda(cfg, customer, amb, dic, "CNB", f"RTRIM(CNB_CONTRA) = '{ctq}'", _core_ordem(dic, "CNB", "CNB_REVISA DESC", "CNB_NUMERO", "CNB_ITEM"), chunks=1)
        if e:
            avisos.append(f"CNB: {e}")
        # Só a revisão vigente (maior) do contrato
        if cn9s:
            rev = cn9s[0].get("CN9_REVISA")
            cnas = [a for a in cnas if a.get("CNA_REVISA") == rev] or cnas
            cnbs = [b for b in cnbs if b.get("CNB_REVISA") == rev] or cnbs
        for a in cnas:
            a["_PRJ"] = a.get(k_cna) or ""
    cods = _core_lista_in([p.get(k_za0) for p in projetos])
    if cods:
        itens, e, _ = _core_roda(cfg, customer, amb, dic, "ZA1", f"RTRIM({k_za1}) IN ({cods})", _core_ordem(dic, "ZA1", k_za1, "ZA1_ITEM", "R_E_C_N_O_"), chunks=1)
        if e:
            avisos.append(f"ZA1: {e}")
        for i in itens:
            i["_PRJ"] = i.get(k_za1) or ""
            i["_PRODUTO"] = i.get(k_za1p) or ""
        cods_sem = _core_lista_in([(p.get(k_za0) or "").replace(" ", "") for p in projetos]) or cods
        ctds, e, _ = _core_roda(cfg, customer, amb, dic, "CTD",
                                f"RTRIM({k_ctd}) IN ({cods}) OR RTRIM({k_ctd}) IN ({cods_sem})", _core_ordem(dic, "CTD", k_ctd), chunks=1)
        if e:
            avisos.append(f"CTD: {e}")
        ns, e, _ = _core_roda(cfg, customer, amb, dic, "ZA4", f"RTRIM({k_za4}) IN ({cods})", _core_ordem(dic, "ZA4", k_za4, "ZA4_SEQUEN", "ZA4_SEQ", "R_E_C_N_O_"), chunks=1)
        if e and "ZA4" in dic:
            avisos.append(f"ZA4: {e}")
        prod_prj = _core_lista_in([i.get("_PRODUTO") for i in itens if (i.get("_PRODUTO") or "").startswith(CRM_PRJ)]
                                  + [b.get("CNB_PRODUT") for b in cnbs if (b.get("CNB_PRODUT") or "").startswith(CRM_PRJ)])
        if prod_prj:
            prjs, e, _ = _core_roda(cfg, customer, amb, dic, "SB1", f"RTRIM(B1_COD) IN ({prod_prj})", "B1_COD", chunks=1)
            if e:
                avisos.append(f"SB1: {e}")
    for p in projetos:
        p["_COD"] = p.get(k_za0) or ""
    conceitos = _core_conceitos(resumo, ordens, za3, projetos, itens, prjs, ctds, cn9s, cnas, cnbs, ns)
    estagios = _core_estagios(za3, resumo, ordens, projetos, itens, cn9s, cnas, cnbs)
    titulos = {t: {f["campo"]: f["titulo"] for f in dic.get(t, [])} for t in CORE_TABELAS}
    _log_coleta(customer, amb, "core_trilha", ini, True, linhas=len(projetos) + len(cnbs) + 1)
    return _json({"ok": True, "ambiente": amb, "lido_em": datetime.now(TZ_SP).isoformat(),
                  "dicionario": origem, "memo_variante": var, "avisos": avisos,
                  "za3": za3, "irmas": [{k: v for k, v in z.items() if not k.startswith("ZA3_JSON")} for z in irmas],
                  "json": js, "resumo": resumo, "ordens": ordens,
                  "projetos": projetos, "itens": itens, "sb1": prjs, "ctd": ctds, "ns": ns,
                  "cn9": cn9s, "cna": cnas, "cnb": cnbs,
                  "estagios": estagios, "conceitos": conceitos, "titulos": titulos,
                  "legendas": CORE_LEGENDAS, "ms": int((time.time() - ini) * 1000)})


# ── estáticos do web/ (assets) ──────────────────────────────────────────────
@app.get("/<path:asset>")
def static_assets(asset):
    if asset.startswith("api/"):
        return _err(404, "Rota de API desconhecida.")
    safe = (WEB_DIR / asset).resolve()
    if WEB_DIR in safe.parents and safe.is_file():
        # Nenhum HTML (fora o login) sai sem sessão — inclui transicao.html
        if safe.suffix.lower() == ".html" and safe.name != "login.html" and not current_user():
            return redirect("/login", 302)
        ext = safe.suffix.lower()
        ctype = {".html": "text/html; charset=utf-8", ".js": "application/javascript",
                 ".css": "text/css", ".json": "application/json", ".png": "image/png",
                 ".jpg": "image/jpeg", ".svg": "image/svg+xml", ".ico": "image/x-icon",
                 ".woff2": "font/woff2"}.get(ext, "application/octet-stream")
        return Response(safe.read_bytes(), mimetype=ctype)
    return _err(404, "Não encontrado.")


# ── Coleta de notas fiscais (Monitor de Contratos e Notas) ──────────────────
# Spec: docs/specs/2026-12-25-coleta-notas-fiscais.md. Alimenta o painel
# /notas-digitro/ do DashboardIndex (tabelas totvs.fat_notas e totvs.fat_docs).
# Só SELECT na base do cliente. Os campos variam por versão do dicionário:
# primeiro perguntamos ao banco o que existe (ALL_TAB_COLUMNS) e só então
# montamos as leituras — campo ausente some do SELECT em vez de derrubar tudo.
FAT_CUSTOMER = "000348D0"
FAT_DESDE = "20261101"
FAT_CAMPOS = {
    "SF2": ["F2_FILIAL", "F2_DOC", "F2_SERIE", "F2_CLIENTE", "F2_LOJA", "F2_TIPO", "F2_EMISSAO",
            "F2_ESPECIE", "F2_VALBRUT", "F2_VALMERC", "F2_FIMP", "F2_NFELETR", "F2_CHVNFE",
            "F2_RECISS", "F2_VALISS", "F2_VALIRRF", "F2_VALINSS", "F2_VALPIS", "F2_VALCOFI",
            "F2_VALCSLL", "F2_VALIMP5", "F2_VALIMP6", "F2_VALICM", "F2_VALIPI", "F2_DIFAL"],
    "SD2": ["D2_FILIAL", "D2_DOC", "D2_SERIE", "D2_CLIENTE", "D2_LOJA", "D2_ITEM", "D2_COD",
            "D2_TOTAL", "D2_TES", "D2_CF", "D2_PEDIDO", "D2_CODISS", "D2_CLASFIS", "D2_IDTRIB",
            "D2_ALIQISS", "D2_ALQIMP5", "D2_ALQIMP6", "D2_PICM", "D2_IPI"],
    "SF3": ["F3_FILIAL", "F3_NFISCAL", "F3_SERIE", "F3_CLIEFOR", "F3_LOJA", "F3_CODRSEF",
            "F3_DESCRET", "F3_CODRET", "F3_PROTOC"],
    "SC5": ["C5_FILIAL", "C5_NUM", "C5_EMISSAO", "C5_CLIENTE", "C5_LOJACLI", "C5_NOTA", "C5_SERIE",
            "C5_MDCONTR", "C5_MDPLANI", "C5_MDNUMED"],
    "CND": ["CND_FILIAL", "CND_CONTRA", "CND_NUMMED", "CND_NUMPLA", "CND_COMPET", "CND_PEDIDO",
            "CND_VLTOT", "CND_SITUAC", "CND_DTINIC", "CND_DTFIM", "CND_REVISA"],
    "F2D": ["F2D_FILIAL", "F2D_IDREL", "F2D_TRIB", "F2D_BASE", "F2D_ALIQ", "F2D_VALOR", "F2D_IDCAD"],
    "SF1": ["F1_FILIAL", "F1_DTDIGIT", "F1_VALBRUT"],
    "SE1": ["E1_FILIAL", "E1_EMISSAO", "E1_VALOR", "E1_TIPO"],
    "SE2": ["E2_FILIAL", "E2_EMISSAO", "E2_VALOR", "E2_TIPO"],
    "SE5": ["E5_DATA", "E5_RECPAG", "E5_VALOR", "E5_TIPODOC", "E5_SITUACA"],
    "CT2": ["CT2_DATA", "CT2_VALOR", "CT2_DC"],
    # perfis do Configurador: cadastro (F20), clientes (F22), produtos (F24) e a operação da regra (F2B)
    "F20": ["F20_CODIGO", "F20_DESC", "F20_TIPO"],
    "F22": ["F22_CODIGO", "F22_TPPART", "F22_CLIFOR", "F22_LOJA"],
    "F24": ["F24_CODIGO", "F24_CDPROD"],
    "F2B": ["F2B_ID", "F2B_PERFOP", "F2B_REGRA", "F2B_DESC", "F2B_TRIB"],
}
# Código de tributo do Configurador (F2D_TRIB) → chave do painel. O que não casa
# vai para trib.outros com o código cru: melhor aparecer do que sumir.
FAT_TRIB = (("CBS", "cbs"), ("IBS", "ibs"), ("ISS", "iss"), ("IRR", "irrf"), ("IRF", "irrf"),
            ("INS", "inss"), ("CSL", "csll"), ("DIFAL", "difal"), ("ICM", "icms"), ("IPI", "ipi"),
            ("PIS", "pis"), ("COF", "cofins"))
# Regras de retenção do Configurador da Dígitro (F2B_REGRA): o código não traz o nome do tributo.
FAT_RET = {"S00101": "irrf", "S00102": "irrf", "S00103": "irrf", "S00112": "irrf",
           "S00105": "F2_VALPIS", "S00108": "F2_VALPIS", "S00106": "F2_VALCOFI", "S00109": "F2_VALCOFI",
           "S00104": "F2_VALCSLL", "S00107": "F2_VALCSLL"}


def _fat_sel(campos, alias):
    """Lista de colunas; ';' sai do texto porque o CSV da REST não tem aspas."""
    return ", ".join(f"REPLACE(TRIM({alias}.{c}), ';', ',') AS {c}" for c in campos)


def _fat_dicts(linhas):
    if not linhas:
        return []
    cab = [re.sub(r"\W", "", (c or "").strip().upper()) for c in linhas[0]]
    return [{c: (ln[i].strip() if i < len(ln) and ln[i] else "") for i, c in enumerate(cab)}
            for ln in linhas[1:] if any((c or "").strip() for c in ln)]


def _fat_sqls(s, tem, desde):
    """{rótulo: SELECT}. `tem` = {alias: [campos que existem]}; tabela sem o
    mínimo necessário simplesmente não é lida."""
    ok = lambda t, *cs: all(c in tem.get(t, ()) for c in cs)
    out = {}
    if ok("SF2", "F2_DOC", "F2_SERIE", "F2_EMISSAO"):
        out["SF2"] = (f"SELECT {_fat_sel(tem['SF2'], 'F2')}, F2.R_E_C_N_O_ AS RECNO, REPLACE(TRIM(A1.A1_NOME), ';', ',') AS A1_NOME, "
                      f"TRIM(A1.A1_CGC) AS A1_CGC, A1.A1_EST AS A1_EST FROM SF2{s} F2 "
                      f"LEFT JOIN SA1{s} A1 ON A1.D_E_L_E_T_ = ' ' AND A1.A1_COD = F2.F2_CLIENTE "
                      f"AND A1.A1_LOJA = F2.F2_LOJA "
                      f"WHERE F2.D_E_L_E_T_ = ' ' AND F2.F2_EMISSAO >= '{desde}'")
        if ok("SD2", "D2_DOC", "D2_SERIE", "D2_PEDIDO"):
            casa = (f"D2.D2_FILIAL = F2.F2_FILIAL AND D2.D2_DOC = F2.F2_DOC AND D2.D2_SERIE = F2.F2_SERIE "
                    f"AND D2.D2_CLIENTE = F2.F2_CLIENTE AND D2.D2_LOJA = F2.F2_LOJA")
            base = (f"FROM SF2{s} F2 JOIN SD2{s} D2 ON D2.D_E_L_E_T_ = ' ' AND {casa} ")
            onde = f"WHERE F2.D_E_L_E_T_ = ' ' AND F2.F2_EMISSAO >= '{desde}'"
            out["SD2"] = f"SELECT {_fat_sel(tem['SD2'], 'D2')} {base}{onde}"
            if ok("SD2", "D2_IDTRIB") and ok("F2D", "F2D_IDREL", "F2D_TRIB", "F2D_VALOR"):
                # Sem filtro de deletado na F2B: a nota pode ter usado uma versão antiga da regra.
                op = (f", (SELECT MAX(TRIM(RG.F2B_PERFOP)) FROM F2B{s} RG WHERE RG.F2B_ID = TG.F2D_IDCAD) AS F2B_PERFOP"
                      if ok("F2D", "F2D_IDCAD") and ok("F2B", "F2B_ID", "F2B_PERFOP") else "")
                out["F2D"] = (f"SELECT {_fat_sel(tem['F2D'], 'TG')}{op} {base}"
                              f"JOIN F2D{s} TG ON TG.D_E_L_E_T_ = ' ' AND TG.F2D_IDREL = D2.D2_IDTRIB "
                              f"{onde} AND D2.D2_IDTRIB <> ' '")
        if ok("SF3", "F3_NFISCAL", "F3_SERIE", "F3_CLIEFOR", "F3_LOJA", "F3_CODRSEF"):
            # O monitor padrão do Protheus grava aqui o código e a mensagem do retorno da
            # SEFAZ ou da prefeitura. É o status sem depender de fonte compilado.
            out["SF3"] = (f"SELECT DISTINCT {_fat_sel(tem['SF3'], 'F3')} FROM SF2{s} F2 JOIN SF3{s} F3 "
                          f"ON F3.D_E_L_E_T_ = ' ' AND F3.F3_FILIAL = F2.F2_FILIAL AND F3.F3_NFISCAL = F2.F2_DOC "
                          f"AND F3.F3_SERIE = F2.F2_SERIE AND F3.F3_CLIEFOR = F2.F2_CLIENTE AND F3.F3_LOJA = F2.F2_LOJA "
                          f"WHERE F2.D_E_L_E_T_ = ' ' AND F2.F2_EMISSAO >= '{desde}'")
    if ok("SC5", "C5_NUM", "C5_EMISSAO", "C5_MDCONTR"):
        out["SC5"] = (f"SELECT {_fat_sel(tem['SC5'], 'C5')}, (SELECT SUM(C6.C6_VALOR) FROM SC6{s} C6 "
                      f"WHERE C6.D_E_L_E_T_ = ' ' AND C6.C6_FILIAL = C5.C5_FILIAL AND C6.C6_NUM = C5.C5_NUM) AS VALOR "
                      f"FROM SC5{s} C5 WHERE C5.D_E_L_E_T_ = ' ' AND C5.C5_EMISSAO >= '{desde}'")
    if ok("CND", "CND_CONTRA", "CND_REVISA", "CND_NUMMED", "CND_DTINIC"):
        # Cada revisão do contrato copia as medições na CND: vale só a revisão atual.
        out["CND"] = (f"SELECT {_fat_sel(tem['CND'], 'ND')} FROM CND{s} ND "
                      f"WHERE ND.D_E_L_E_T_ = ' ' AND ND.CND_DTINIC >= '{desde}' AND EXISTS (SELECT 1 FROM CN9{s} C9 "
                      f"WHERE C9.D_E_L_E_T_ = ' ' AND C9.CN9_FILIAL = ND.CND_FILIAL AND C9.CN9_NUMERO = ND.CND_CONTRA "
                      f"AND C9.CN9_REVISA = ND.CND_REVISA AND C9.CN9_REVATU = ' ')")
    if ok("F20", "F20_CODIGO", "F20_DESC", "F20_TIPO"):
        out["F20"] = f"SELECT {_fat_sel(tem['F20'], 'PF')} FROM F20{s} PF WHERE PF.D_E_L_E_T_ = ' '"
    if ok("F22", "F22_CODIGO", "F22_TPPART", "F22_CLIFOR", "F22_LOJA"):
        out["F22"] = (f"SELECT DISTINCT {_fat_sel(tem['F22'], 'PC')} FROM F22{s} PC "
                      f"WHERE PC.D_E_L_E_T_ = ' ' AND PC.F22_TPPART = '2'")
    if ok("F24", "F24_CODIGO", "F24_CDPROD"):
        out["F24"] = f"SELECT DISTINCT {_fat_sel(tem['F24'], 'PP')} FROM F24{s} PP WHERE PP.D_E_L_E_T_ = ' '"
    if ok("F2B", "F2B_ID", "F2B_REGRA", "F2B_DESC", "F2B_TRIB"):
        # nome da regra: o F2D_TRIB da nota é o código dela; vale a descrição mais recente
        out["F2B"] = (f"SELECT {_fat_sel(['F2B_REGRA', 'F2B_DESC', 'F2B_TRIB'], 'RG')} FROM F2B{s} RG "
                      f"WHERE RG.D_E_L_E_T_ = ' ' ORDER BY RG.R_E_C_N_O_")
    dia = lambda rot, t, dt, vl, extra="", grupo="": (
        f"SELECT '{rot}' AS PROC, T.{dt} AS DIA, {grupo or chr(39) + ' ' + chr(39)} AS TIPO, COUNT(*) AS QTD, "
        f"SUM(T.{vl}) AS VALOR FROM {t}{s} T WHERE T.D_E_L_E_T_ = ' ' AND T.{dt} >= '{desde}'{extra} "
        f"GROUP BY T.{dt}" + (f", {grupo}" if grupo else ""))
    if ok("SF1", "F1_DTDIGIT", "F1_VALBRUT"):
        out["SF1"] = dia("ent", "SF1", "F1_DTDIGIT", "F1_VALBRUT")
    if ok("SE5", "E5_DATA", "E5_RECPAG", "E5_VALOR", "E5_TIPODOC", "E5_SITUACA"):
        out["SE5"] = dia("bx", "SE5", "E5_DATA", "E5_VALOR",
                         " AND T.E5_SITUACA <> 'C' AND T.E5_TIPODOC IN ('VL','BA','CP')", "T.E5_RECPAG")
    if ok("CT2", "CT2_DATA", "CT2_VALOR", "CT2_DC"):
        out["CT2"] = dia("ctb", "CT2", "CT2_DATA", "CT2_VALOR", " AND T.CT2_DC <> '4'")
    return out


def _fat_dt(v):
    v = re.sub(r"\D", "", v or "")
    return f"{v[:4]}-{v[4:6]}-{v[6:8]}" if len(v) == 8 else None


def _fat_n(v):
    return round(float(_ctr_num(v) or 0), 2)


def _fat_situacao(fimp):
    return {"S": "autorizada", "N": "rejeitada", "D": "denegada", "T": "transmitida"}.get(
        (fimp or "").strip().upper(), "pendente")


def _fat_livro(r):
    r = r or {}
    ret = r.get("F3_CODRET") or ""   # NFS-e; na NF-e o monitor grava só um "M" aqui
    return {k: v for k, v in (("cod", r.get("F3_CODRSEF") or (ret if len(ret) > 1 else "")), ("msg", r.get("F3_DESCRET")),
                              ("prot", r.get("F3_PROTOC"))) if v}


def _fat_tipo(esp, serie, serv, cfs, tps):
    """Produto (NF-e), NFS-e ou Locação. A locação também sai como NFS-e, então quem
    separa é o código de serviço do item: 99.04 é locação de bens móveis. Só sem código
    valem a série e o tipo da planilha do contrato."""
    so_serv = bool(cfs) and all(c.endswith("933") for c in cfs)
    if (esp == "SPED" and not (serv and so_serv)) or (not esp and not serv and cfs and not so_serv):
        return "NF-e"
    if serv:
        return "Locação" if any(c.startswith("9904") for c in serv) else "NFS-e"
    return "Locação" if serie == "999" or tps == {"007"} else "NFS-e"


def _fat_perfis(dados, cli, its, trib):
    """Perfis do Configurador na nota: do cliente (F22), de cada produto (F24) e
    da operação das regras aplicadas (F2B). Lista vazia = sem perfil no cadastro;
    chave ausente = tabela não lida. Os perfis de "todos" (TPP001) não dizem nada."""
    pf = {}
    if "F22" in dados:
        pf["cli"] = sorted({r.get("F22_CODIGO") or "" for r in dados["F22"]
                            if (r.get("F22_CLIFOR"), r.get("F22_LOJA")) == cli} - {"", "TPP001"})
    if "F24" in dados:
        pf["prod"] = {c: sorted({r.get("F24_CODIGO") or "" for r in dados["F24"]
                                 if r.get("F24_CDPROD") == c} - {"", "TPP001"})
                      for c in {d.get("D2_COD") for d in its} - {None, ""}}
    if any("F2B_PERFOP" in g for g in dados.get("F2D", ())):
        pf["op"] = sorted({g.get("F2B_PERFOP") or "" for d in its if d.get("D2_IDTRIB")
                           for g in trib.get(d["D2_IDTRIB"], ())} - {"", "TPP001"})
    return pf


def _fat_montar(dados, tipo_plan=None):
    """Linhas cruas → notas no formato de totvs.fat_notas. Função pura (testável).
    tipo_plan = {contrato: {tipos de planilha}} da última coleta de contratos."""
    itens, trib, ped, livro = {}, {}, {}, {}
    for r in dados.get("SF3", ()):
        k = tuple(r.get(c) or "" for c in ("F3_FILIAL", "F3_NFISCAL", "F3_SERIE", "F3_CLIEFOR", "F3_LOJA"))
        # Uma linha por CFOP e alíquota: vale a que tem o retorno preenchido.
        if k not in livro or r.get("F3_CODRSEF") or r.get("F3_DESCRET"):
            livro[k] = r
    for g in dados.get("F2D", ()):
        trib.setdefault(g.get("F2D_IDREL"), []).append(g)
    for p in dados.get("SC5", ()):
        ped[(p.get("C5_FILIAL"), p.get("C5_NUM"))] = p
    chave = lambda r, x: tuple(r.get(f"{x}_{c}") or "" for c in ("FILIAL", "DOC", "SERIE", "CLIENTE", "LOJA"))
    for d in dados.get("SD2", ()):
        itens.setdefault(chave(d, "D2"), []).append(d)
    notas = []
    for f in dados.get("SF2", ()):
        its = itens.get(chave(f, "F2"), [])
        t = {"iss": _fat_n(f.get("F2_VALISS")), "irrf": _fat_n(f.get("F2_VALIRRF")),
             "inss": _fat_n(f.get("F2_VALINSS")),
             "pis": _fat_n(f.get("F2_VALIMP6")), "cofins": _fat_n(f.get("F2_VALIMP5")),
             "icms": _fat_n(f.get("F2_VALICM")), "ipi": _fat_n(f.get("F2_VALIPI")),
             "difal": _fat_n(f.get("F2_DIFAL"))}
        soma, outros, bruto_tg, retg = {}, {}, [], {}
        for d in its:
            for g in trib.get(d.get("D2_IDTRIB"), []) if d.get("D2_IDTRIB") else []:
                cod, vl = (g.get("F2D_TRIB") or "").upper(), _fat_n(g.get("F2D_VALOR"))
                bruto_tg.append([cod, _fat_n(g.get("F2D_BASE")), _ctr_num(g.get("F2D_ALIQ")) or 0, vl])
                k = next((v for p, v in FAT_TRIB if p in cod), None)
                if cod in FAT_RET:
                    retg[FAT_RET[cod]] = round(retg.get(FAT_RET[cod], 0) + vl, 2)
                if k:
                    soma[k] = round(soma.get(k, 0) + vl, 2)
                else:
                    outros[cod] = round(outros.get(cod, 0) + vl, 2)
        # IBS/CBS só existem no Configurador; nos demais o livro legado manda e o
        # Configurador completa o que o legado deixou zerado.
        for k, v in soma.items():
            if not t.get(k):
                t[k] = v
        # Retenções: cada tributo que a SF2 deixou zerado (a CSLL, em geral) vem do Configurador.
        t["irrf"] = t["irrf"] or retg.get("irrf", 0)
        t["csrf"] = round(sum(_fat_n(f.get(c)) or retg.get(c, 0)
                              for c in ("F2_VALPIS", "F2_VALCOFI", "F2_VALCSLL")), 2)
        reciss = (f.get("F2_RECISS") or "").strip() in ("1", "S")
        if reciss and t["iss"]:
            t["issRet"] = t["iss"]
        if outros:
            t["outros"] = outros
        cts = sorted({(ped.get((d.get("D2_FILIAL"), d.get("D2_PEDIDO"))) or {}).get("C5_MDCONTR") or "" for d in its} - {""})
        pls = sorted({(ped.get((d.get("D2_FILIAL"), d.get("D2_PEDIDO"))) or {}).get("C5_MDPLANI") or "" for d in its} - {""})
        tps = set().union(*[(tipo_plan or {}).get(c, set()) for c in cts]) if cts else set()
        esp, serie = (f.get("F2_ESPECIE") or "").upper(), (f.get("F2_SERIE") or "").strip()
        aliq = {round(float(_ctr_num(d.get("D2_ALQIMP6")) or 0), 2) for d in its}
        regime = ("C" if aliq == {0.65} else "N" if aliq == {1.65} else "Z" if aliq == {0.0} else
                  "M" if aliq else None)
        # Em parte das notas o F2_VALBRUT já vem sem as retenções. O valor da nota é o bruto:
        # quando a diferença para itens + IPI é a própria retenção, ela volta para o valor.
        valbrut = valor = _fat_n(f.get("F2_VALBRUT"))
        ret = t["irrf"] + t["csrf"] + t["inss"] + t.get("issRet", 0)
        cheio = round(sum(_fat_n(d.get("D2_TOTAL")) for d in its) + t["ipi"], 2)
        if its and ret and abs(cheio - valbrut - ret) < 0.05:
            valor = cheio
        serv = sorted({re.sub(r"\D", "", d.get("D2_CODISS") or "") for d in its} - {""})
        cfs = sorted({d.get("D2_CF") or "" for d in its} - {""})
        tipo = _fat_tipo(esp, serie, serv, cfs, tps)
        em = _fat_dt(f.get("F2_EMISSAO"))
        notas.append({
            "id": "prt-" + "-".join(re.sub(r"\W", "", x) or "0" for x in chave(f, "F2")),
            "tipo": tipo, "serie": serie, "numero": (f.get("F2_DOC") or "").lstrip("0") or "0",
            "emissao": em, "cnpj": re.sub(r"\D", "", f.get("A1_CGC") or "") or None,
            "cliente": f.get("A1_NOME"), "uf": f.get("A1_EST"),
            "servico": "+".join(serv if tipo != "NF-e" else cfs) or None, "regime": regime,
            "situacao": _fat_situacao(f.get("F2_FIMP")), "valor": valor,
            "liquido": round(valor - ret, 2),
            "contrato": "+".join(cts) or None, "planilha": "+".join(pls) or None,
            "competencia": f"{em[5:7]}/{em[:4]}" if em else None,
            "rps": f.get("F2_NFELETR") or None, "chave": f.get("F2_CHVNFE") or None, "trib": t,
            "bruto": {"especie": esp, "filial": f.get("F2_FILIAL"), "recno": int(_ctr_num(f.get("RECNO")) or 0),
                      "tss": _fat_livro(livro.get(chave(f, "F2"))), "tribGen": bruto_tg, "valbrut": valbrut,
                      "pf": _fat_perfis(dados, (f.get("F2_CLIENTE"), f.get("F2_LOJA")), its, trib),
                      "itens": [{k[3:].lower(): d.get(k) for k in
                                 ("D2_ITEM", "D2_COD", "D2_TOTAL", "D2_TES", "D2_CF", "D2_PEDIDO",
                                  "D2_CODISS", "D2_CLASFIS", "D2_ALIQISS", "D2_ALQIMP5", "D2_ALQIMP6")
                                 if d.get(k)} for d in its]}})
    return notas


FAT_COLS = ("id", "tipo", "serie", "numero", "emissao", "cnpj", "cliente", "uf", "servico", "regime",
            "situacao", "valor", "liquido", "contrato", "planilha", "competencia", "rps", "chave")


# O que o XML da nota já preencheu (ver fat-app.js do painel) vale mais que o livro
# da SF2: a releitura só mexe no resto, salvo se o valor da nota mudou.
# Nota excluída que volta é outra nota com o mesmo número (base limpa e numeração
# reiniciada): nada da antiga, nem XML nem retorno do TSS, vale para ela.
FAT_DO_XML = ("emissao", "cnpj", "cliente", "uf", "servico", "regime", "liquido", "competencia", "rps", "chave")
FAT_TEM_XML = "(fat_notas.bruto ? 'amb' and fat_notas.valor = excluded.valor and fat_notas.situacao <> 'excluida')"


def _fat_set():
    cols = [f"{c}=case when {FAT_TEM_XML} then fat_notas.{c} else excluded.{c} end" if c in FAT_DO_XML
            else f"{c}=excluded.{c}" for c in FAT_COLS[1:]]
    return ", ".join(cols + [
        f"trib=case when {FAT_TEM_XML} then excluded.trib || fat_notas.trib else excluded.trib end",
        # `monitor` vem do TSS, não da SF2: atravessa a releitura.
        f"bruto=case when {FAT_TEM_XML} then fat_notas.bruto || excluded.bruto else "
        "jsonb_strip_nulls(jsonb_build_object('monitor', case when fat_notas.situacao <> 'excluida' "
        "then fat_notas.bruto->'monitor' end)) || excluded.bruto end"])


def _fat_sufixo(amb):
    """A base de testes grava em tabelas próprias (fat_notas_teste, fat_docs_teste):
    os painéis que leem as da produção nunca veem nota de teste."""
    return {"producao": "", "teste": "_teste"}[amb]


def _fat_gravar(notas, docs, desde, amb):
    x = _fat_sufixo(amb)
    con = db()
    con.autocommit = False
    try:
        with con, con.cursor() as cur:
            if notas:
                execute_values(cur, f"""insert into totvs.fat_notas{x} as fat_notas
                    ({', '.join(FAT_COLS)}, trib, bruto, origem, lote, atualizado_em, atualizado_por) values %s
                    on conflict (id) do update set
                    {_fat_set()}, atualizado_em=now()""",
                    [tuple(n[c] for c in FAT_COLS) + (json.dumps(n["trib"]), json.dumps(n["bruto"]))
                     for n in notas], page_size=300,
                    template="(" + ",".join(["%s"] * (len(FAT_COLS) + 2)) + ",'protheus','rest',now(),'coleta')")
            # Nota que sumiu da SF2 (excluída no Protheus) fica marcada, não apagada.
            cur.execute(f"""update totvs.fat_notas{x} set situacao='excluida', atualizado_em=now()
                            where origem='protheus' and emissao >= %s and situacao <> 'excluida'
                              and id not like 'prt-xml-%%' and not (id = any(%s))""", (_fat_dt(desde), [n["id"] for n in notas]))
            # E o XML dela deixa de contar como lido, para ser buscado de novo se o número voltar.
            cur.execute(f"""update totvs.fat_docs{x} d set data = d.data || '{{"sit":"excluida"}}'::jsonb
                            from totvs.fat_notas{x} n
                            where d.col='xml' and n.id = d.id and n.situacao='excluida'
                              and d.data->>'sit' is distinct from 'excluida'""")
            execute_values(cur, f"""insert into totvs.fat_docs{x}(col, id, data, updated_at, updated_by) values %s
                on conflict (col, id) do update set data=excluded.data, updated_at=now(), updated_by='coleta'""",
                [(c, i, json.dumps(d, ensure_ascii=False)) for c, i, d in docs],
                template="(%s,%s,%s,now(),'coleta')", page_size=300)
    finally:
        con.close()


# ── XML das notas no TSS ────────────────────────────────────────────────────
# O XML vem de dentro do Protheus: o TSCTSSREST.tlpp chama os métodos de consulta
# do TSS. Aqui só guardamos o texto em fat_docs (col 'xml', id da nota); quem lê
# bases, alíquotas e DIFAL é o lerXml do painel, para não haver dois leitores.
FAT_XML_LOTE = 10
FAT_CONEXAO_S = 5


def _fat_post(sessao, url, resta, tmo, **kw):
    """POST que desiste rápido de abrir a conexão e tenta de novo. A porta REST às
    vezes não responde à abertura, e esperar o timeout cheio gastava o prazo da função.
    Repetir é seguro: sem conexão, a consulta nem chegou ao Protheus."""
    while True:
        falta = resta()
        if falta < 3:
            raise RuntimeError("tempo da função esgotado: o Protheus não aceitou a conexão a tempo")
        try:
            return sessao.post(url, timeout=(min(FAT_CONEXAO_S, falta), min(tmo, falta)), **kw)
        except requests.exceptions.ConnectTimeout:
            continue


def _fat_xml_texto(nota):
    """Dos XMLs que o TSS guarda da mesma nota, o mais completo: nota autorizada,
    depois a DPS enviada. Sem nenhum conhecido, o primeiro que vier."""
    xs = []
    for k in ("xml", "xml_prot", "xml_ret", "xml_erp"):
        if nota.get(k):
            try:
                b = base64.b64decode(nota[k])
            except ValueError:
                continue
            try:
                xs.append(b.decode("utf-8"))
            except UnicodeDecodeError:
                xs.append(b.decode("cp1252", "replace"))
    for marca in ("infNFSe", "infNFe", "infDPS"):
        for x in xs:
            if re.search(r"<(\w+:)?" + marca + r"[\s>]", x):
                return x
    return xs[0] if xs else ""


def _fat_monitor(nota):
    """Retorno do monitor do TSS → {rec, erros: [[código, mensagem]]}. Os nomes mudam entre
    NF-e (CCODRETNFE/CMSGRETNFE) e NFS-e (CCODIGO/CMENSAGEM), então casa pelo padrão."""
    out = {"rec": "", "erros": []}

    def anda(x):
        if isinstance(x, list):
            for y in x:
                anda(y)
        elif isinstance(x, dict):
            for k, v in x.items():
                if k == "CRECOMENDACAO" and v:
                    out["rec"] = str(v)[:300]
                elif k.startswith("CCOD"):
                    msg = x.get("CMENSAGEM") if k == "CCODIGO" else x.get(k.replace("CCOD", "CMSG", 1))
                    par = [str(v or "")[:20], str(msg or "")[:500]]
                    if msg and par not in out["erros"]:
                        out["erros"].append(par)
                elif isinstance(v, (dict, list)):
                    anda(v)
    anda(nota.get("monitor"))
    if nota.get("erro_status"):
        out["falha"] = str(nota["erro_status"])[:300]
    return out


def _fat_xml_faltam(notas, tem):
    """Notas sem XML guardado, ou que mudaram de situação ou valor desde a última
    busca. No fim da fila, as que já deram erro e as não autorizadas, porque a rejeição
    muda sem a SF2 mudar."""
    fila = []
    for n in notas:
        if not n["bruto"].get("recno") or n["situacao"] == "pendente":
            continue
        d = tem.get(n["id"])
        if d and not d.get("erro") and d.get("sit") == n["situacao"] and float(d.get("valor") or 0) == n["valor"] \
                and n["situacao"] == "autorizada":
            continue
        fila.append((bool(d), n))
    return [n for _, n in sorted(fila, key=lambda x: x[0])]


def _fat_xml_coletar(cfg, amb, notas, resta):
    """Busca os XMLs que faltam enquanto houver tempo. `resta` devolve segundos."""
    x_ = _fat_sufixo(amb)
    tem = {r["id"]: r for r in q(f"""select id, data->>'sit' sit, data->>'valor' valor, data->>'erro' erro
                                      from totvs.fat_docs{x_} where col='xml'""")}
    fila, lidos, falhas = _fat_xml_faltam(notas, tem), 0, 0
    total = len(fila)
    while fila and resta() > 12:
        lote, fila = fila[:FAT_XML_LOTE], fila[FAT_XML_LOTE:]
        d = _trans_chamar(cfg, FAT_CUSTOMER, amb, "xml", {"recnos": [n["bruto"]["recno"] for n in lote]},
                          resta() - 3, fonte="TSCTSSREST")
        por = {int(x.get("recno") or 0): x for x in d.get("notas") or []}
        for n in lote:
            x = por.get(n["bruto"]["recno"])
            if x is None:      # o Protheus parou no tempo dele; volta na próxima leitura
                continue
            txt = _fat_xml_texto(x)
            doc = {"sit": n["situacao"], "valor": n["valor"], "em": datetime.now(timezone.utc).isoformat()}
            doc.update({"xml": txt} if txt else {"erro": (x.get("erro") or "O TSS não devolveu XML.")[:300]})
            lidos, falhas = lidos + bool(txt), falhas + (not txt)
            # Erro numa nova busca não apaga o XML que já estava guardado.
            execute(f"""insert into totvs.fat_docs{x_} as fat_docs(col, id, data, updated_at, updated_by)
                       values ('xml', %s, %s, now(), 'coleta') on conflict (col, id) do update set
                       data = case when excluded.data ? 'xml' and excluded.data->>'xml' is distinct from fat_docs.data->>'xml'
                                   then excluded.data else (fat_docs.data - 'erro') || excluded.data end,
                       updated_at = now(), updated_by = 'coleta'""", (n["id"], json.dumps(doc, ensure_ascii=False)))
            if x.get("monitor") or x.get("erro_status"):
                execute(f"update totvs.fat_notas{x_} set bruto = bruto || jsonb_build_object('monitor', %s::jsonb) where id = %s",
                        (json.dumps(_fat_monitor(x), ensure_ascii=False), n["id"]))
    return {"pendentes": total - lidos - falhas, "lidos": lidos, "falhas": falhas}


@app.route("/api/cron/coleta-notas", methods=["GET", "POST"])
def api_cron_coleta_notas():
    """pg_cron: lê SF2/SD2/F2D/SC5/CND e os totais do dia (SF1/SE5/CT2) da
    produção e grava no monitor. Resposta só com contagens, nunca com dado de
    cliente. ?contratos=1 relê também os contratos (CN9/CNA/CNF).
    ?ambiente=teste lê a base de testes e grava nas tabelas *_teste."""
    if not _cron_autorizado():
        return _err(401, "CRON_SECRET inválido ou ausente.")
    ini, amb = time.time(), (request.args.get("ambiente") or "producao").strip().lower()
    if amb not in ("producao", "teste"):
        return _err(400, "ambiente deve ser producao ou teste.")
    x = _fat_sufixo(amb)
    cfg = _cfg_ambiente(FAT_CUSTOMER, amb)
    if not cfg or not cfg.get("ativo"):
        return _err(409, f"Ambiente {amb} não cadastrado ou inativo.")
    try:
        heads, auth, tok, tmo = _sessao_protheus(cfg, FAT_CUSTOMER, amb)
    except RuntimeError as e:
        return _err(500, str(e))
    s = _aud_sufixo(cfg)
    sessao = requests.Session()     # reaproveita a conexão entre as consultas

    def ler(sql):
        if (m := _fase_sql_erro(sql)):
            raise RuntimeError(m)
        r = _fat_post(sessao, f"{cfg['url_rest']}/query",
                      lambda: MOV_CRON_ORCAMENTO_S - (time.time() - ini), tmo,
                      json={"token": tok, "tipo": "cadastros", "sql": sql,
                            "limite": max(int(cfg.get("limite_linhas") or 50000), 50000)},
                      headers=heads, auth=auth,
                      params={"empresa": cfg.get("empresa") or "01", "filial": cfg.get("filial") or "01"},
                      verify=_verifica_tls(cfg))
        d = _json_da_resposta(r)
        if r.status_code >= 400 or not d.get("ok"):
            raise RuntimeError(d.get("erro") or f"HTTP {r.status_code}: {_trecho(r)}")
        if d.get("truncado"):
            raise RuntimeError("leitura truncada pelo limite de linhas")
        return _aud_csv(d.get("csv") or "")

    dados, erros, contratos, xmls = {}, {}, None, {}
    try:
        tabs = ", ".join(f"'{t}{s}'" for t in FAT_CAMPOS)
        cols = _fat_dicts(ler("SELECT DISTINCT TABLE_NAME AS T, COLUMN_NAME AS C FROM ALL_TAB_COLUMNS "
                              f"WHERE TABLE_NAME IN ({tabs})"))
        ex = {(c["T"][:3], c["C"]) for c in cols}
        tem = {t: [c for c in cs if (t, c) in ex] for t, cs in FAT_CAMPOS.items()}
        for rot, sql in _fat_sqls(s, tem, FAT_DESDE).items():
            try:
                dados[rot] = _fat_dicts(ler(sql))
            except (RuntimeError, requests.RequestException) as e:
                erros[rot] = str(e)[:300]
        if "SF2" not in dados:
            raise RuntimeError("SF2: " + erros.get("SF2", "campos mínimos não encontrados"))
        # Sem os itens, contrato e regime sairiam vazios por cima do que já foi lido.
        if "SD2" not in dados or "SC5" not in dados:
            raise RuntimeError("itens ou pedidos não lidos: " + str(erros))
        tp = {}
        for r in q("""select contrato, tipo_plan from cockpit.ctrimp_protheus where coleta_id =
                        (select id from cockpit.ctrimp_coletas where customer=%s and ambiente=%s
                          order by lido_em desc limit 1)""", (FAT_CUSTOMER, amb)):
            tp.setdefault((r["contrato"] or "").strip(), set()).add((r["tipo_plan"] or "").strip())
        notas = _fat_montar(dados, tp)
        docs = [("auto", rot, {"linhas": dados[rot]}) for rot in ("SF1", "SE5", "CT2") if rot in dados]
        docs += [("prt", rot, {"linhas": dados[rot]}) for rot in ("SC5", "CND", "F20", "F2B") if rot in dados]
        faltam = {t: [c for c in cs if (t, c) not in ex] for t, cs in FAT_CAMPOS.items()}
        docs.append(("sync", "protheus", {
            "em": datetime.now(timezone.utc).isoformat(), "ok": not erros, "erros": erros,
            "linhas": {k: len(v) for k, v in dados.items()}, "notas": len(notas),
            "campos_ausentes": {t: c for t, c in faltam.items() if c}}))
        _fat_gravar(notas, docs, FAT_DESDE, amb)
        # As notas já estão gravadas: falha no XML aparece no painel e não derruba a leitura.
        try:
            xmls = _fat_xml_coletar(cfg, amb, notas, lambda: MOV_CRON_ORCAMENTO_S - (time.time() - ini))
        except (_TransErro, RuntimeError) as e:
            xmls = {"erro": str(e)[:300]}
        execute(f"""insert into totvs.fat_docs{x}(col, id, data, updated_by) values ('sync','xml',%s,'coleta')
                   on conflict (col, id) do update set data=excluded.data, updated_at=now()""",
                (json.dumps({"em": datetime.now(timezone.utc).isoformat(), **xmls}, ensure_ascii=False),))
        if request.args.get("contratos") == "1":
            t0 = time.time()
            linhas = ler(_ctr_sql(s))
            pls = _ctr_parse_protheus(linhas)
            # Lista vazia também vale: depois da limpeza da base não há contrato.
            if pls is not None:
                _ctr_gravar_coleta(FAT_CUSTOMER, amb, pls, "rest",
                                   duracao_ms=int((time.time() - t0) * 1000), linhas=len(linhas) - 1)
                contratos = len(pls)
    except (RuntimeError, requests.RequestException, psycopg2.Error) as e:
        msg = f"{type(e).__name__}: {e}"[:500]
        _log_coleta(FAT_CUSTOMER, amb, "notas", ini, False, erro=msg, por="cron")
        try:
            execute(f"""insert into totvs.fat_docs{x}(col, id, data, updated_by) values ('sync','erro',%s,'coleta')
                       on conflict (col, id) do update set data=excluded.data, updated_at=now()""",
                    (json.dumps({"em": datetime.now(timezone.utc).isoformat(), "erro": msg}),))
        except psycopg2.Error:
            pass
        return _err(502, msg)
    _log_coleta(FAT_CUSTOMER, amb, "notas", ini, True, itens=len(notas),
                linhas=sum(map(len, dados.values())), por="cron")
    return _json({"ok": True, "notas": len(notas), "linhas": {k: len(v) for k, v in dados.items()},
                  "erros": erros, "xml": xmls, "contratos": contratos, "duracao_ms": int((time.time() - ini) * 1000)})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5055)), debug=True)
