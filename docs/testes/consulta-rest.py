# Teste da rota POST /api/cron/consulta (leitura avulsa na REST, sem sessão).
# Como rodar, da raiz do repo:  python3 docs/testes/consulta-rest.py
import base64, importlib.util, os, pathlib, sys

os.environ.setdefault("DATABASE_URL", "postgres://fake")
os.environ["PROTHEUS_CRED_KEY"] = base64.b64encode(b"k" * 32).decode()
RAIZ = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RAIZ / "api"))
spec = importlib.util.spec_from_file_location("app_idx", RAIZ / "api" / "index.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.CRON_SECRET = "s3gredo"

falhou = 0


def confere(nome, cond):
    global falhou
    if not cond:
        falhou += 1
        print("FALHOU:", nome)


aad = m._aad("000348D0", "producao")
CFG = {"ativo": True, "url_rest": "https://base/rest/tscmonit", "usuario": "u",
       "senha_enc": m._cifra("s", aad), "token_enc": m._cifra("tok", aad)}
m._cfg_ambiente = lambda c, a: CFG if a == "producao" else None
chamadas = []


class Resp:
    status_code = 200
    text = '{"ok": true, "csv": "A;B", "linhas": 1}'
    content = text.encode()
    headers = {"Content-Type": "application/json"}

    def json(self):
        return {"ok": True, "csv": "A;B", "linhas": 1}


def fake_post(url, **kw):
    chamadas.append((url, kw))
    return Resp()


m.requests.post = fake_post
cli = m.app.test_client()
H = {"Authorization": "Bearer s3gredo"}
B = {"customer": "000348D0", "ambiente": "producao", "sql": "SELECT 1 FROM DUAL"}
U = "/api/cron/consulta"

confere("sem segredo", cli.post(U, json=B).status_code == 401)
confere("segredo errado", cli.post(U, json=B, headers={"Authorization": "Bearer x"}).status_code == 401)
confere("segredo na URL não vale", cli.post(U + "?secret=s3gredo", json=B).status_code == 401)
confere("cliente fora da lista", cli.post(U, json=dict(B, customer="OUTRO"), headers=H).status_code == 403)
confere("ambiente inválido", cli.post(U, json=dict(B, ambiente="x"), headers=H).status_code == 400)
confere("ambiente sem cadastro", cli.post(U, json=dict(B, ambiente="teste"), headers=H).status_code == 404)
for ruim in ("DELETE FROM CT5010", "SELECT 1 FROM DUAL; DROP TABLE X", "WITH A AS (SELECT 1 FROM DUAL) UPDATE X", ""):
    confere("recusa: " + ruim, cli.post(U, json=dict(B, sql=ruim), headers=H).status_code == 400)
confere("corpo que não é objeto", cli.post(U, json=[1], headers=H).status_code == 403)
confere("nada chegou à base até aqui", not chamadas)
r = cli.post(U, json=B, headers=H)
confere("leitura devolve o CSV", r.status_code == 200 and r.get_json()["csv"] == "A;B")
confere("foi ao /query", len(chamadas) == 1 and chamadas[0][0].endswith("/tscmonit/query"))
confere("token não volta na resposta", b"tok" not in r.data)
confere("/fase segue exigindo login",
        cli.post("/api/protheus/000348D0/producao/fase", json=B, headers=H).status_code in (401, 403))
print("ok" if not falhou else f"{falhou} falha(s)")
sys.exit(bool(falhou))
