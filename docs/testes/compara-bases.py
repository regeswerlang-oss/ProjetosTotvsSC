# Teste da comparação Testes × Produção (POST /api/estrutura/<cli>/comparar?ambiente=ambas).
# Como rodar, da raiz do repo:  python3 docs/testes/compara-bases.py [saida.json]
import base64, importlib.util, json, os, pathlib, sys

os.environ.setdefault("DATABASE_URL", "postgres://fake")
os.environ["PROTHEUS_CRED_KEY"] = base64.b64encode(b"k" * 32).decode()
RAIZ = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RAIZ / "api"))
spec = importlib.util.spec_from_file_location("app_idx", RAIZ / "api" / "index.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.require_interno = lambda *a, **k: None
m.deny_customer = lambda *a, **k: None
m.deny_aba = lambda *a, **k: None
m.app.before_request_funcs.clear()

falhou = 0


def confere(nome, cond):
    global falhou
    if not cond:
        falhou += 1
        print("FALHOU:", nome)


def cfg(amb):
    aad = m._aad("CLI", amb)
    return {"ativo": True, "url_rest": f"https://{amb}/rest/tscmonit", "usuario": "u",
            "banco": "oracle", "empresa": "01", "filial": "01", "environment": amb.upper(),
            "timeout_s": 45, "limite_linhas": 50000,
            "senha_enc": m._cifra("s", aad), "token_enc": m._cifra("tok", aad)}


CFGS = {a: cfg(a) for a in ("teste", "producao")}
m._cfg_ambiente = lambda c, a: CFGS.get(a)

SUF = {"teste": ["010", "990"], "producao": ["010", "990"]}
X2 = {"teste": ["SA1;-;Clientes;SA1010;C;C;C;73", "SB1;-;Produtos, e mais;SB1010;C;C;C;4", "ZT1;-;So teste;ZT1010;E;E;E;0"],
      "producao": ["SA1;-;Clientes;SA1010;C;C;C;73", "SB1;-;Produtos, e mais;SB1010;E;E;E;4"]}
# A tabela ARQ existe de verdade e tem o mesmo nome do cabeçalho do CSV.
MARCA = {"teste": ["ARQ;2;10", "SA1;3;111", "SB1;1;5", "ZT1;1;9"],
         "producao": ["ARQ;2;11", "SA1;2;222", "SB1;1;5"]}
X3 = {"teste": ["ARQ;ARQ_X;-;C;5;0;X", "SA1;A1_COD;-;C;6;0;Codigo", "SA1;A1_NOME;-;C;60;0;Nome", "SA1;A1_XZZ;-;C;1;0;So teste"],
      "producao": ["ARQ;ARQ_X;-;C;6;0;X", "SA1;A1_COD;-;C;6;0;Codigo", "SA1;A1_NOME;-;C;40;0;Nome"]}
X6 = {"teste": ["MV_IGUAL;;C;a,b;Igual", "MV_FIL;0101;C;X;Por filial", "MV_FIL;0102;C;Y;Por filial",
                "MV_CONT;;C;http://t;Conteudo", "MV_COMP;;C;1;Compart", "MV_SOT;;C;1;So teste"],
      "producao": ["MV_IGUAL;;C;a,b;Igual", "MV_FIL;0101;C;X;Por filial", "MV_FIL;0102;C;Y;Por filial",
                   "MV_CONT;;C;http://p;Conteudo", "MV_COMP;0101;C;1;Compart"]}
truncar = set()
sqls = []


class Resp:
    status_code, headers = 200, {"Content-Type": "application/json"}

    def __init__(self, d):
        self.d, self.text = d, json.dumps(d)
        self.content = self.text.encode()

    def json(self):
        return self.d


def fake_post(url, json=None, **kw):
    amb = "teste" if "//teste/" in url else "producao"
    sql = json["sql"]
    sqls.append((amb, sql))
    if "ALL_TABLES" in sql:
        ls = ["TABELA"] + [f"SX{d}{s}" for s in SUF[amb] for d in "236"]
    elif "ORA_HASH" in sql:
        ls = ["ARQ;QTD;MARCA"] + MARCA[amb]
    elif "FROM SX2" in sql:
        ls = ["CHAVE;EMP;NOME;ARQ;MODOEMP;MODOUN;MODO;MODULO"] + X2[amb]
    elif "FROM SX3" in sql:
        ls = ["ARQ;CAMPO;EMP;TIPO;TAM;DECIMAIS;TITULO"] + X3[amb]
    else:
        ls = ["PARAM;FIL;TIPO;CONTEUDO;DESCR"] + X6[amb]
    return Resp({"ok": True, "csv": "\r\n".join(ls) + "\r\n", "truncado": amb in truncar})


m.requests.post = fake_post
cli = m.app.test_client()


def chama(qs):
    r = cli.post(f"/api/estrutura/CLI/comparar?{qs}")
    return r.status_code, r.get_json()


st, d = chama("ambiente=ambas")
confere(f"200 ({st} {d.get('error') or d.get('erro') or ''})", st == 200)
confere("colunas", [e["sufixo"] for e in d["empresas"]] == ["teste", "producao"])
confere("grupo sem a 99", d["grupo"] == "010" and d["grupos"] == ["010"])
confere("x2 só divergentes", [t["chave"] for t in d["x2"]] == ["SB1", "ZT1"] and d["x2_total"] == 3)
confere("módulo no SX3 vem do SX2", [t["modulo"] for t in d["x3"]] == ["0", "73"])
confere("módulos só dos divergentes", d["modulos"] == {"0": "Sem módulo", "4": "EST · Estoque e Custos", "73": "CRM · Relacionamento com o Cliente"})
confere("x2 falta", d["x2"][1]["falta_em"] == ["producao"])
confere("x3 tabelas", [t["arquivo"] for t in d["x3"]] == ["ARQ", "SA1"])
confere("x3 campos", [c["campo"] for c in d["x3"][1]["campos"]] == ["A1_NOME", "A1_XZZ"])
ped = [s for _, s in sqls if "X3_ARQUIVO IN" in s]
confere("x3 pede só o que difere", len(ped) == 2 and all("('ARQ','SA1')" in s for s in ped))
confere("x6", {p["param"] for p in d["x6"]} == {"MV_CONT", "MV_COMP", "MV_SOT"})
if len(sys.argv) > 1:
    pathlib.Path(sys.argv[1]).write_text(json.dumps(d))

confere("IN em lotes", m._cmp_sql_x3_campos("010", [f"T{i:03d}"[:4] for i in range(950)]).count(" IN (") == 2)
confere("grupo inexistente", chama("ambiente=ambas&grupo=020")[0] == 400)
confere("grupo malicioso", chama("ambiente=ambas&grupo=010%20X")[0] == 400)

st, e = chama("ambiente=teste")
confere("um grupo só explica a saída", st == 409 and "Testes × Produção" in json.dumps(e, ensure_ascii=False))

SUF["teste"] = ["010", "020"]
st, e = chama("ambiente=teste")
confere("entre empresas continua", st == 200 and [x["sufixo"] for x in e["empresas"]] == ["010", "020"])
SUF["teste"] = ["020"]
confere("sem grupo comum", chama("ambiente=ambas")[0] == 409)
SUF["teste"] = ["010"]

truncar.add("producao")
st, e = chama("ambiente=ambas")
confere("truncado é erro", st == 502 and "Base Produção" in json.dumps(e, ensure_ascii=False))
truncar.clear()
guardado = CFGS.pop("teste")
confere("ambiente ausente", chama("ambiente=ambas")[0] == 404)

print("OK" if not falhou else f"{falhou} falha(s)")
sys.exit(1 if falhou else 0)
