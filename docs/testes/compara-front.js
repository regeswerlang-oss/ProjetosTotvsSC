// Teste da aba Compara: Testes × Produção e empresas da mesma base.
// Como rodar, da raiz do repo:
//   python3 docs/testes/compara-bases.py /tmp/compara.json
//   (cd web && python3 -m http.server 8731 --bind 127.0.0.1) &
//   node docs/testes/compara-front.js /tmp/compara.json [tela.png]
const { chromium } = require('playwright');
const dados = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));

(async () => {
  const b = await chromium.launch();
  const pg = await b.newPage({ viewport: { width: 1600, height: 1200 } });
  const erros = [], pedidos = [];
  pg.on('pageerror', e => { if (!/tailwind|lucide|Chart/i.test(e.message)) erros.push(e.message); });
  await pg.route('**/api/**', r => r.fulfill({ json: { ok: true } }));
  await pg.route('**/api/me', r => r.fulfill({ json: { ok: true, email: 'x@totvs.com.br', perfil: 'admin', is_admin: true, interno: true } }));
  await pg.route('**/api/projetos*', r => r.fulfill({ json: { ok: true, total: 0, projetos: [] } }));
  await pg.route('**/comparar?*', r => { pedidos.push(r.request().url()); return r.fulfill({ json: dados }); });
  await pg.goto('http://127.0.0.1:8731/index.html');
  await pg.waitForTimeout(400);
  const ok = [], bad = [];
  const t = (n, c, x) => (c ? ok : bad).push(n + (x !== undefined ? ` [${x}]` : ''));
  await pg.evaluate(() => {
    state.selected = { cli: 'CLI', projeto: { nome_cliente_projeto: 'CLIENTE TESTE' } };
    for (let n = document.querySelector('#tab-compara'); n; n = n.parentElement) n.classList?.remove('hidden');
    initCompara();
  });
  t('abre em Testes × Produção', (await pg.$eval('#cmp-ambiente', n => n.value)) === 'ambas');
  await pg.evaluate(() => { cmp.abertas = new Set(['x2', 'x3', 'x6']); return rodaCompara(); });
  t('pede ambas', /ambiente=ambas$/.test(pedidos[0]), pedidos[0]);
  const txt = await pg.$eval('#cmp-conteudo', n => n.textContent.replace(/\s+/g, ' '));
  t('colunas por base', (await pg.$$eval('[data-cmp-tab="x2"] th', n => n.map(x => x.textContent.trim()))).join() === 'Tabela,Nome,Arquivo,Testes,Produção,Situação');
  t('só em Testes', txt.includes('só em Testes'));
  t('falta em Produção', txt.includes('falta em Produção'));
  t('total de tabelas', txt.includes('de 3 tabelas'));
  t('um grupo: sem seletor', await pg.$eval('#cmp-grupo', n => n.classList.contains('hidden')));
  await pg.fill('#cmp-busca', 'A1_XZZ');
  t('busca', (await pg.$$eval('tr[data-cmp-linha]:not(.hidden)', n => n.length)) === 1);
  await pg.fill('#cmp-busca', '');
  if (process.argv[3]) await (await pg.$('#tab-compara')).screenshot({ path: process.argv[3] });
  dados.grupos = ['010', '020'];
  await pg.evaluate(() => rodaCompara());
  await pg.evaluate(() => { const s = document.querySelector('#cmp-grupo'); s.value = '020'; s.dispatchEvent(new Event('change')); });
  await pg.waitForTimeout(150);
  t('troca de grupo', /ambiente=ambas&grupo=020$/.test(pedidos.at(-1)), pedidos.at(-1));
  await pg.evaluate(() => document.querySelector('#est-comparar').click());
  await pg.waitForTimeout(150);
  t('atalho da Estrutura compara empresas', /ambiente=producao$/.test(pedidos.at(-1)), pedidos.at(-1));
  t('zero erro de JS', erros.length === 0, erros.join(' | '));
  await b.close();
  console.log(`${ok.length} OK, ${bad.length} falha(s)`);
  bad.forEach(x => console.log('FALHOU:', x));
  process.exit(bad.length ? 1 : 0);
})();
