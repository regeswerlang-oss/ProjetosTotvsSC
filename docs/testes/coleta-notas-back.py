# Teste das funções PURAS da coleta de notas fiscais (25/12/2026).
#
# Como rodar, de qualquer lugar:  python3 docs/testes/coleta-notas-back.py
# Extrai o trecho do módulo em vez de importá-lo (o módulo exige Supabase e
# chaves). Cobre: SELECTs montados só com campos existentes e aceitos pelo
# filtro de leitura, junção nota × item × pedido × Configurador, retenções e
# líquido, tipo (NF-e, NFS-e, locação) e situação. Dados fictícios.
import ast, base64, json, pathlib, re
from datetime import datetime, timezone
from types import SimpleNamespace as NS

RAIZ = pathlib.Path(__file__).resolve().parents[2]
src = (RAIZ / 'api' / 'index.py').read_text(encoding='utf-8')
arv = ast.parse(src)
FN = {'_ctr_num', '_fase_sql_erro', '_fat_sel', '_fat_dicts', '_fat_sqls', '_fat_dt', '_fat_n',
      '_fat_situacao', '_fat_tipo', '_fat_montar', '_fat_perfis', '_fat_livro', '_fat_monitor', '_fat_set', '_fat_xml_texto', '_fat_xml_faltam',
      '_fat_xml_coletar', '_fat_sufixo', '_fat_gravar', '_trans_url', '_fat_post'}
VAR = {'FASE_PROIBIDO', 'FASE_SEP', 'FAT_CAMPOS', 'FAT_TRIB', 'FAT_RET', 'FAT_COLS', 'FAT_DO_XML',
       'FAT_TEM_XML', 'FAT_XML_LOTE', 'FAT_CUSTOMER', 'FAT_CONEXAO_S'}
ns = {'re': re, 'base64': base64, 'json': json, 'datetime': datetime, 'timezone': timezone}
for n in arv.body:
    if (isinstance(n, ast.FunctionDef) and n.name in FN) or (
            isinstance(n, ast.Assign) and getattr(n.targets[0], 'id', '') in VAR):
        exec(compile(ast.get_source_segment(src, n), 'fat', 'exec'), ns)

ok = falhou = 0


def confere(nome, cond, extra=None):
    global ok, falhou
    if cond:
        ok += 1
    else:
        falhou += 1
        print('FALHOU:', nome, extra if extra is not None else '')


sq = ns['_fat_sqls']('010', ns['FAT_CAMPOS'], '20261101')
confere('todas as leituras', set(sq) == {'SF2', 'SD2', 'F2D', 'SF3', 'SC5', 'CND', 'SF1', 'SE5', 'CT2', 'F20', 'F22', 'F24', 'F2B'}, set(sq))
for k, v in sq.items():
    confere(f'{k} só leitura', ns['_fase_sql_erro'](v) is None, ns['_fase_sql_erro'](v))
    confere(f'{k} sem deletados', "D_E_L_E_T_ = ' '" in v)
sem = dict(ns['FAT_CAMPOS'], SF2=[c for c in ns['FAT_CAMPOS']['SF2'] if c != 'F2_DIFAL'], F2D=[])
sq2 = ns['_fat_sqls']('010', sem, '20261201')
confere('campo ausente sai do SELECT', 'F2_DIFAL' not in sq2['SF2'])
confere('sem F2D não lê tributos', 'F2D' not in sq2)
sq3 = ns['_fat_sqls']('010', dict(ns['FAT_CAMPOS'], F20=[], F22=[], F24=[], F2B=[]), '20261101')
confere('perfis só se as tabelas existem', not {'F20', 'F22', 'F24', 'F2B'} & set(sq3) and 'F2B' not in sq3['F2D'] and 'F2B_PERFOP' in sq['F2D'])

nf = dict(F2_FILIAL='0101', F2_CLIENTE='000001', F2_LOJA='01', F2_EMISSAO='20261222', A1_NOME='CLIENTE A',
          A1_CGC='11.111.111/0001-11', A1_EST='SC', F2_ESPECIE='NFS', F2_FIMP='S')
it = dict(D2_FILIAL='0101', D2_CLIENTE='000001', D2_LOJA='01', D2_ITEM='01', D2_COD='SERV')
dados = {
    'SF2': [dict(nf, F2_DOC='000000043', F2_SERIE='1', F2_VALBRUT='1000', F2_VALISS='20', F2_RECISS='1',
                 F2_VALIRRF='15', F2_VALPIS='6,5', F2_VALCOFI='30', F2_VALCSLL='10'),
            dict(nf, F2_DOC='000000044', F2_SERIE='1', F2_VALBRUT='500', F2_FIMP='N'),
            dict(nf, F2_DOC='000000045', F2_SERIE='3', F2_ESPECIE='SPED', F2_VALBRUT='80', F2_FIMP='')],
    'SD2': [dict(it, D2_DOC='000000043', D2_SERIE='1', D2_PEDIDO='000010', D2_IDTRIB='X1',
                 D2_ALQIMP6='0,65', D2_CODISS='1.07.01'),
            dict(it, D2_DOC='000000044', D2_SERIE='1', D2_PEDIDO='000011', D2_ALQIMP6='1.65'),
            dict(it, D2_DOC='000000045', D2_SERIE='3', D2_CF='5102')],
    'SC5': [dict(C5_FILIAL='0101', C5_NUM='000010', C5_MDCONTR='0001/2026', C5_MDPLANI='000001'),
            dict(C5_FILIAL='0101', C5_NUM='000011', C5_MDCONTR='0002/2026', C5_MDPLANI='000001')],
    'F2D': [dict(F2D_IDREL='X1', F2D_TRIB='CBS', F2D_VALOR='8.49', F2D_ALIQ='0.9', F2D_BASE='943.5'),
            dict(F2D_IDREL='X1', F2D_TRIB='IBSEST', F2D_VALOR='0.94', F2D_ALIQ='0.1', F2D_BASE='943.5'),
            dict(F2D_IDREL='X1', F2D_TRIB='CPRB', F2D_VALOR='45', F2D_ALIQ='4.5', F2D_BASE='1000')],
}
dados['SF3'] = [dict(F3_FILIAL='0101', F3_NFISCAL='000000044', F3_SERIE='1', F3_CLIEFOR='000001', F3_LOJA='01',
                     F3_CODRET=x, F3_DESCRET=y) for x, y in (('', ''), ('E1235', 'indDest inválido'), ('', ''))]
a, b, c = ns['_fat_montar'](dados, {'0002/2026': {'007'}})
confere('número sem zeros', a['numero'] == '43')
confere('contrato pelo pedido', a['contrato'] == '0001/2026', a['contrato'])
confere('regime cumulativo', a['regime'] == 'C' and b['regime'] == 'N')
confere('CSRF somada', a['trib']['csrf'] == 46.5, a['trib'])
confere('ISS retido e líquido', a['trib']['issRet'] == 20 and a['liquido'] == 918.5, a['liquido'])
# retenções: CSLL que só está no Configurador e F2_VALBRUT que já vem sem as retenções
def _ret(bruto, ir, pis, cof, gen, ipi='0', total='1000'):
    return ns['_fat_montar']({'SF2': [dict(nf, F2_DOC='9', F2_SERIE='997', F2_VALBRUT=bruto, F2_VALIRRF=ir, F2_VALPIS=pis, F2_VALCOFI=cof, F2_VALIPI=ipi)],
        'SD2': [dict(it, D2_DOC='9', D2_SERIE='997', D2_TOTAL=total, D2_IDTRIB='R', D2_CODISS='99.04')],
        'F2D': [dict(F2D_IDREL='R', F2D_TRIB=k, F2D_VALOR=v) for k, v in gen.items()]})[0]
G = {'S00103': '15', 'S00107': '10', 'S00108': '6.5', 'S00109': '30'}
for nome, x in (('líquido no VALBRUT', _ret('938.5', '15', '6.5', '30', G)), ('bruto no VALBRUT', _ret('1000', '15', '6.5', '30', G))):
    confere(nome, (x['valor'], x['trib']['csrf'], x['liquido']) == (1000, 46.5, 938.5), (x['valor'], x['trib'], x['liquido']))
x = _ret('10495', '480', '0', '0', {'S00112': '480'}, '975', '10000')
confere('NF-e com IPI e IRRF', (x['valor'], x['liquido'], x['bruto']['valbrut']) == (10975, 10495, 10495), x)
x = _ret('382.45', '0', '0', '0', {}, '0', '270')
confere('diferença que não é retenção fica como está', x['valor'] == 382.45)
confere('IBS/CBS do Configurador', a['trib']['cbs'] == 8.49 and a['trib']['ibs'] == 0.94)
confere('tributo desconhecido aparece', a['trib']['outros'] == {'CPRB': 45.0}, a['trib'].get('outros'))
confere('locação pelo tipo de planilha', b['tipo'] == 'Locação')
confere('situações', [x['situacao'] for x in (a, b, c)] == ['autorizada', 'rejeitada', 'pendente'])
tp = ns['_fat_tipo']
confere('tipo pelo código de serviço', [
    tp('RPS', '997', ['9904'], ['6933'], set()), tp('RPS', '997', ['990401'], ['6933'], set()),
    tp('RPS', '999', ['0107'], ['6933'], set()), tp('SPED', '998', ['0107'], ['6933'], set()),
    tp('SPED', 'HM5', ['0107'], ['5102'], set()), tp('SPED', 'HM5', [], ['6107'], set()),
    tp('', '900', [], ['6949'], set()), tp('RPS', '900', [], ['6933'], {'007'}), tp('RPS', '998', [], ['6933'], set())]
    == ['Locação', 'Locação', 'NFS-e', 'NFS-e', 'NF-e', 'NF-e', 'NF-e', 'Locação', 'NFS-e'])
confere('NF-e usa CFOP', c['tipo'] == 'NF-e' and c['servico'] == '5102')
confere('cnpj só dígitos', a['cnpj'] == '11111111000111')
confere('medição só da revisão atual', "CN9_REVATU = ' '" in sq['CND'])
confere('recno da SF2', 'F2.R_E_C_N_O_ AS RECNO' in sq['SF2'])
confere('releitura preserva o XML', 'then fat_notas.chave else excluded.chave' in ns['_fat_set']()
        and 'contrato=excluded.contrato' in ns['_fat_set']())

# perfis do Configurador
pf = lambda **x: ns['_fat_montar']({'SF2': [dict(nf, F2_DOC='1', F2_SERIE='1')], 'SD2': [
    dict(it, D2_DOC='1', D2_SERIE='1', D2_COD=k, D2_IDTRIB='R' + k) for k in ('A', 'B')], **x})[0]['bruto']['pf']
confere('perfis do cliente, do produto e da operação', pf(
    F22=[dict(F22_CODIGO=c, F22_CLIFOR='000001', F22_LOJA=l) for c, l in (('000007', '01'), ('000003', '01'), ('TPP001', '01'), ('000005', '02'))],
    F24=[dict(F24_CODIGO='000002', F24_CDPROD='A')],
    F2D=[dict(F2D_IDREL=i, F2B_PERFOP=o) for i, o in (('RA', '000056'), ('RA', 'L00001'), ('RB', '000056'), ('RX', '000029'))])
    == {'cli': ['000003', '000007'], 'prod': {'A': ['000002'], 'B': []}, 'op': ['000056', 'L00001']})
confere('perfil não lido fica ausente', a['bruto']['pf'] == {}, a['bruto']['pf'])

# status e rejeições
confere('rejeição do livro fiscal', b['bruto']['tss'] == {'cod': 'E1235', 'msg': 'indDest inválido'}, b['bruto']['tss'])
confere('código da NF-e', ns['_fat_livro']({'F3_CODRSEF': '100', 'F3_CODRET': 'M'}) == {'cod': '100'})
confere('M não é código', ns['_fat_livro']({'F3_CODRET': 'M'}) == {})
confere('sem retorno', a['bruto']['tss'] == {})
mon = ns['_fat_monitor']
m1 = mon({'monitor': {'OWSMONITORNFE': [{'CID': '1', 'CRECOMENDACAO': '014 - NFe não autorizada', 'OWSERRO': {'OWSLOTENFE': [
    {'CCODENVLOTE': '103', 'CMSGENVLOTE': 'Lote recebido', 'CCODRETNFE': '778', 'CMSGRETNFE': 'NCM inexistente'}]}}]}})
confere('monitor NF-e', m1 == {'rec': '014 - NFe não autorizada',
                               'erros': [['103', 'Lote recebido'], ['778', 'NCM inexistente']]}, m1)
m2 = mon({'monitor': {'X': [{'OWSERRO': [{'CCODIGO': 'E1235', 'CMENSAGEM': 'indDest'}, {'CCODIGO': '', 'CMENSAGEM': ''}]}]}})
confere('monitor NFS-e', m2['erros'] == [['E1235', 'indDest']], m2)
confere('falha do monitor', mon({'erro_status': 'x'})['falha'] == 'x')

# XML do TSS
b64 = lambda s, e='utf-8': base64.b64encode(s.encode(e)).decode()
tx = ns['_fat_xml_texto']
confere('prefere a nota autorizada', '<infNFSe' in tx({
    'xml': b64('<DPS><infDPS Id="1"/></DPS>'), 'xml_ret': b64('<NFSe><infNFSe Id="1"/></NFSe>')}))
confere('aceita prefixo', 'infDPS' in tx({'xml': b64('<a/>'), 'xml_erp': b64('<n:infDPS Id="1"/>')}))
confere('texto em cp1252', 'São' in tx({'xml': b64('<infNFe >São</infNFe>', 'cp1252')}))
confere('sem XML', tx({'erro': 'x'}) == '')
mk = lambda i, sit='autorizada', tipo='NFS-e', rec=1: {
    'id': i, 'situacao': sit, 'tipo': tipo, 'valor': 10.0, 'bruto': {'recno': rec}}
tem = {'a': {'sit': 'autorizada', 'valor': '10.0'}, 'b': {'sit': 'transmitida', 'valor': '10'},
       'c': {'sit': 'autorizada', 'valor': '10', 'erro': 'x'}, 'h': {'sit': 'rejeitada', 'valor': '10'}}
fila = [n['id'] for n in ns['_fat_xml_faltam'](
    [mk('a'), mk('c'), mk('b'), mk('d'), mk('e', 'pendente'), mk('f', 'pendente', tipo='Locação'), mk('g', rec=0), mk('h', 'rejeitada')], tem)]
confere('fila do XML', fila == ['d', 'c', 'b', 'h'], fila)
gravados, pedidos = {}, []


def chamar(cfg, cust, amb, rota, corpo, tmo, fonte=''):
    pedidos.append((rota, corpo['recnos'], fonte))
    return {'notas': [{'recno': 3, 'erro': 'sem nota'} if r == 3 else {'recno': r, 'xml': b64('<infNFe >x</infNFe>')}
                      for r in corpo['recnos'] if r != 5]}


ns.update(q=lambda *a: [], execute=lambda sql, p: gravados.update({p[0]: json.loads(p[1])}) if sql.lstrip().startswith('insert') else None, _trans_chamar=chamar)
tot = ns['_fat_xml_coletar']({}, 'producao', [mk(f'n{i}', rec=i) for i in range(1, 13)], lambda: 40)
confere('lotes de 10', [len(p[1]) for p in pedidos] == [10, 2] and pedidos[0][::2] == ('xml', 'TSCTSSREST'), pedidos)
confere('contagem do XML', tot == {'pendentes': 1, 'lidos': 10, 'falhas': 1}, tot)
confere('erro guardado, ausente não', gravados['n3']['erro'] == 'sem nota' and 'n5' not in gravados)
confere('sem tempo não chama', ns['_fat_xml_coletar']({}, 'producao', [mk('z')], lambda: 5)['pendentes'] == 1
        and len(pedidos) == 2)


# Base de testes: nenhum comando pode tocar as tabelas da produção, e vice-versa
def tabelas(amb):
    sqls = []

    class Cur:
        def __enter__(self): return self
        def __exit__(self, *e): return False
        def execute(self, sql, *a): sqls.append(sql)

    class Con(Cur):
        def cursor(self): return Cur()
        def close(self): pass

    ns.update(db=Con, execute_values=lambda cur, sql, *a, **k: sqls.append(sql),
              q=lambda sql, *a: sqls.append(sql) or [], execute=lambda sql, p: sqls.append(sql),
              _trans_chamar=lambda *a, **k: {'notas': [{'recno': 1, 'xml': b64('<infNFe >x</infNFe>'), 'erro_status': 'x'}]})
    n = dict({c: None for c in ns['FAT_COLS']}, **mk('n1'), trib={})
    ns['_fat_gravar']([n], [('sync', 'protheus', {})], '20261101', amb)
    ns['_fat_xml_coletar']({}, amb, [n], lambda: 40)
    return len(sqls), set(re.findall(r'totvs\.(\w+)', ' '.join(sqls)))


confere('base de testes em tabelas próprias', tabelas('teste') == (7, {'fat_notas_teste', 'fat_docs_teste'}), tabelas('teste'))
confere('produção segue nas dela', tabelas('producao') == (7, {'fat_notas', 'fat_docs'}), tabelas('producao'))
# Base limpa: número que volta é outra nota, e contrato vazio também é leitura
confere('nota excluída não passa o XML para a nova', "fat_notas.situacao <> 'excluida'" in ns['FAT_TEM_XML'] and "<> 'excluida' then fat_notas.bruto->'monitor'" in ns['_fat_set']())
confere('sem contratos grava coleta vazia', 'if pls is not None:\n                _ctr_gravar_coleta(FAT' in src)
u = {'url_rest': 'https://x/rest/tscmonit'}
confere('URL dos fontes', ns['_trans_url'](u) == 'https://x/rest/tsctrans'
        and ns['_trans_url'](u, 'TSCTSSREST') == 'https://x/rest/tsctss')


class SemConexao(Exception):
    pass


class Sessao:
    def __init__(self, falhas):
        self.falhas, self.prazos, self.relogio = falhas, [], 48

    def post(self, url, timeout, **kw):
        self.prazos.append(timeout)
        if len(self.prazos) <= self.falhas:
            self.relogio -= timeout[0]
            raise SemConexao()
        return 'resposta'


ns['requests'] = NS(exceptions=NS(ConnectTimeout=SemConexao))
ses = Sessao(2)
confere('conexão recusada tenta de novo', ns['_fat_post'](ses, 'u', lambda: ses.relogio, 45, json={}) == 'resposta'
        and ses.prazos == [(5, 45), (5, 43), (5, 38)], ses.prazos)
ses = Sessao(99)
try:
    ns['_fat_post'](ses, 'u', lambda: ses.relogio, 45)
    confere('desiste no prazo da função', False)
except RuntimeError as e:
    confere('desiste no prazo da função', 'não aceitou a conexão' in str(e) and len(ses.prazos) == 10, ses.prazos)
print(f'{ok} ok, {falhou} falhou')
raise SystemExit(1 if falhou else 0)
