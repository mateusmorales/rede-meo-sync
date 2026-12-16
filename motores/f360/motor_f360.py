#!/usr/bin/env python3
"""
MOTOR F360 → Supabase (schema financeiro)
Rede MEO · rede-meo-sync

Camadas:
  incremental    diária 06:00 BRT · parcelas + cartões por tipoDatas=Atualização, janela 7 dias · cadastros
  recarga_curta  domingo          · 3 últimas competências completas (pega exclusão) · cadastros
  recarga_longa  dia 1º           · últimos 12 meses (16/12/2026; antes só o ano corrente) · cadastros
  extrato_diario também roda ao fim do incremental · extrato bancário das contas SANTANDER, últimos 60 dias
                 em janelas de até 31 dias (16/12/2026, MOT-09; antes 10 dias)
  Cartões apagados no F360: detectados no banco por financeiro.f360_detectar_cartoes_excluidos (pg_cron,
                 segunda-feira), a partir das recargas por data de Venda (16/12/2026, FIN-11)
  extrato_carga  manual           · extrato bancário mês a mês, EXTRATO_INI..EXTRATO_FIM (padrão 2025-01-01..hoje)
  conferir_abertos também roda no incremental (antes do pos_sync) · despesas em aberto do F360 x banco;
                 ausente em 2 dias diferentes → cancelada (financeiro.f360_conferir_abertos)

Variáveis de ambiente (GitHub Secrets):
  F360_KEY                chave da API pública F360 Finanças
  FINANCEIRO_DATABASE_URL postgresql://financeiro_motor.<ref>:<senha>@aws-1-sa-east-1.pooler.supabase.com:5432/postgres

Regras (MANUAL-api-f360-v4):
  R1 competência filtra-se no rateio (a RPC guarda tudo; o dre_montar filtra)
  R2 sinal em coluna gerada · R3 cancelada · R4 trava de ouro na RPC (sinal relativo, bruto|líquido, cancelada)
  R6 todo download decodificado com utf-8-sig
  Pausa de 0,5 s entre páginas: ~45 chamadas seguidas travam a tela do F360 para quem está logado
"""
import os, sys, json, time, calendar, collections, datetime as dt
import urllib.request, urllib.parse, urllib.error, http.client
import psycopg2, psycopg2.extras

B = 'https://financas.f360.com.br'
PAUSA = 0.5
LOTE = 500
BRT = dt.timezone(dt.timedelta(hours=-3))

# conferência diária dos títulos em aberto
CONF_ABERTOS_DIAS = 30            # janela começa em hoje - 30 dias (vencimento)
CONF_ABERTOS_FIM = '2027-12-31'   # TODO: virar "fim do ano seguinte"
STATUS_ABERTOS = 'Aberto'         # = 'Aberto (A Vencer)' + 'Aberto (Vencido)' — validado por sonda em 10/2026


# ----------------------------------------------------------------------------- API
# 14/12/2026: o token do F360 vale cerca de 1 hora. Com o F360 lento, a rodada passou de 1 hora e
# morria com "HTTP Error 401: Unauthorized" (13 e 14/12). Agora o motor guarda o token, entra de novo
# a cada 45 min e, se tomar 401, entra de novo e repete o pedido (sem gastar uma das tentativas).
# Também grava no log a resposta que o F360 manda junto com o erro (antes só ficava "HTTP Error 400").
_TOKEN = {'jwt': None, 'em': 0.0}
RENOVAR_TOKEN_S = 45 * 60
TIMEOUT_S = 300          # 14/12/2026: era 180; o F360 está demorando mais que 3 min em algumas chamadas
# 14/12/2026: dias que falharam nas 3 tentativas são pulados (a rodada segue e grava o resto);
# no fim o motor termina VERMELHO listando o que pulou. A janela de 7 dias da próxima rodada recupera.
PULADOS = []


def login():
    r = urllib.request.Request(B + '/PublicLoginAPI/DoLogin',
                               data=json.dumps({'token': os.environ['F360_KEY']}).encode(),
                               headers={'Content-Type': 'application/json'})
    jwt = json.loads(urllib.request.urlopen(r, timeout=120).read().decode('utf-8-sig'))['Token']
    _TOKEN['jwt'], _TOKEN['em'] = jwt, time.time()
    return jwt


def _token(jwt):
    """Token a usar agora: o mais novo que o motor tem; entra de novo se passou de 45 min."""
    if _TOKEN['jwt'] is None:
        _TOKEN['jwt'], _TOKEN['em'] = jwt, time.time()
    if time.time() - _TOKEN['em'] > RENOVAR_TOKEN_S:
        print('   token com mais de 45 min: entrando de novo no F360', flush=True)
        login()
    return _TOKEN['jwt']


def _detalhe(e):
    """Texto do erro com o corpo da resposta do F360, quando houver."""
    msg = f'{type(e).__name__}: {e}'
    if isinstance(e, urllib.error.HTTPError):
        try:
            corpo = e.read().decode('utf-8-sig', 'replace').strip()
            if corpo:
                msg += f' | resposta do F360: {corpo[:400]}'
        except Exception:
            pass
    return msg


def _get(jwt, path, params=None, tentativas=3):
    q = ('?' + urllib.parse.urlencode(params)) if params else ''
    t, relogin = 1, 0
    while True:
        rq = urllib.request.Request(B + path + q, headers={'Authorization': 'Bearer ' + _token(jwt),
                                                            'Content-Type': 'application/json'})
        try:
            t0 = time.time()
            d = json.loads(urllib.request.urlopen(rq, timeout=TIMEOUT_S).read().decode('utf-8-sig'))
            if time.time() - t0 > 60:
                print(f'   lento: {path} levou {time.time() - t0:.0f}s', flush=True)
            if not d.get('Ok'):
                raise RuntimeError(f'API nao-OK em {path}: {str(d)[:200]}')
            return d['Result']
        except (OSError, RuntimeError, json.JSONDecodeError, http.client.HTTPException) as e:
            # OSError cobre TimeoutError, ConnectionError e urllib.error.URLError/HTTPError
            if isinstance(e, urllib.error.HTTPError) and e.code == 401 and relogin < 2:
                relogin += 1
                print(f'   401 em {path}: entrando de novo no F360 e repetindo', flush=True)
                login()
                continue
            det = _detalhe(e)
            if t == tentativas:
                print(f'   falhou em {path}: {det[:500]}', flush=True)
                raise
            print(f'   retry {t}/{tentativas} em {path}: {det[:300]}', flush=True)
            time.sleep(20 * t)
            t += 1


def _post(jwt, path, corpo, tentativas=3):
    t, relogin = 1, 0
    while True:
        rq = urllib.request.Request(B + path, data=json.dumps(corpo).encode(),
                                    headers={'Authorization': 'Bearer ' + _token(jwt),
                                             'Content-Type': 'application/json'})
        try:
            t0 = time.time()
            d = json.loads(urllib.request.urlopen(rq, timeout=TIMEOUT_S).read().decode('utf-8-sig'))
            if time.time() - t0 > 60:
                print(f'   lento: {path} levou {time.time() - t0:.0f}s', flush=True)
            if d.get('Ok') is False or not isinstance(d.get('Result'), dict):
                raise RuntimeError(f'API nao-OK/sem Result em {path}: {str(d)[:200]}')
            return d['Result']
        except (OSError, RuntimeError, json.JSONDecodeError, http.client.HTTPException) as e:
            if isinstance(e, urllib.error.HTTPError) and e.code == 401 and relogin < 2:
                relogin += 1
                print(f'   401 em {path}: entrando de novo no F360 e repetindo', flush=True)
                login()
                continue
            det = _detalhe(e)
            if t == tentativas:
                print(f'   falhou em {path}: {det[:500]}', flush=True)
                raise
            print(f'   retry {t}/{tentativas} em {path}: {det[:300]}', flush=True)
            time.sleep(20 * t)
            t += 1


def extrato_vazio(res, pag, ini, fim):
    """Resposta do F360 para conta sem movimento na janela (ex.: loja ainda não aberta):
    página 1, Extratos = [], SEM QuantidadeDePaginas, Filtros com as datas pedidas."""
    f = res.get('Filtros')
    return (pag == 1 and res.get('Pagina') == 1 and res.get('Extratos') == []
            and 'QuantidadeDePaginas' not in res and isinstance(f, dict)
            and f.get('DataInicio') == ini and f.get('DataFim') == fim)


def listar_extrato(jwt, cnpj, ini, fim):
    """Todas as páginas da janela, na ordem da API. Qualquer falha propaga: janela incompleta não é enviada.
    Devolve None quando o F360 responde 'sem movimento' (extrato_vazio)."""
    out, pag = [], 1
    while True:
        res = _post(jwt, '/ExtratoBancarioPublicAPI/ObterExtratoBancario',
                    {'DataInicio': ini, 'DataFim': fim, 'CNPJEmpresas': [cnpj], 'Status': 'Todos',
                     'ModeloRelatorio': 'Sintetico', 'Pagina': pag})
        if extrato_vazio(res, pag, ini, fim):
            return None
        if not isinstance(res.get('Extratos'), list) or 'QuantidadeDePaginas' not in res:
            raise RuntimeError(f'resposta sem Extratos/QuantidadeDePaginas na pagina {pag}: {str(res)[:200]}')
        out += res['Extratos']
        if pag >= res['QuantidadeDePaginas']:
            break
        pag += 1
        time.sleep(PAUSA)
    return out


def listar_parcelas(jwt, tipo, ini, fim, tipo_datas):
    out, pag = [], 1
    while True:
        res = _get(jwt, '/ParcelasDeTituloPublicAPI/ListarParcelasDeTitulos',
                   {'pagina': pag, 'tipo': tipo, 'inicio': ini, 'fim': fim,
                    'tipoDatas': tipo_datas, 'status': 'Todos'})
        out += res['Parcelas']
        if pag >= res['QuantidadeDePaginas']:
            break
        pag += 1
        time.sleep(PAUSA)
    return out


def listar_parcelas_por_dia(jwt, ini, fim, tipo_datas):
    """Despesas e receitas de ini a fim, um dia por chamada (janela d..d+1). Sem repetir ParcelaId."""
    vistos, out, chamadas, falhas = set(), [], 0, 0
    d, f = dt.date.fromisoformat(ini), dt.date.fromisoformat(fim)
    while d <= f:
        a, b = d.isoformat(), min(d + dt.timedelta(days=1), f).isoformat()
        for tipo in ('Despesa', 'Receita'):
            chamadas += 1
            try:
                lote = listar_parcelas(jwt, tipo, a, b, tipo_datas)
            except (OSError, RuntimeError, json.JSONDecodeError, http.client.HTTPException) as e:
                falhas += 1
                PULADOS.append(f'títulos {tipo} {a}..{b} ({tipo_datas}): {type(e).__name__}')
                print(f'   ⚠️  títulos {tipo} {a}..{b}: falhou nas 3 tentativas, dia PULADO — {type(e).__name__}', flush=True)
                continue
            for p in lote:
                k = str(p.get('ParcelaId'))
                if k not in vistos:
                    vistos.add(k)
                    out.append(p)
            time.sleep(PAUSA)
        d += dt.timedelta(days=1)
    if chamadas and falhas == chamadas:
        raise RuntimeError(f'títulos: todas as {chamadas} chamadas falharam ({ini}..{fim})')
    print(f'   parcelas por dia {ini}..{fim}: {len(out)} distintas ({falhas} de {chamadas} chamadas puladas)', flush=True)
    return out


def listar_cartoes_por_dia(jwt, ini, fim, tipo_datas):
    """14/12/2026: cartões um dia por chamada (como os títulos), pulando o dia que falhar. Sem repetir ParcelaId."""
    vistos, out, chamadas, falhas = set(), [], 0, 0
    d, f = dt.date.fromisoformat(ini), dt.date.fromisoformat(fim)
    while d <= f:
        a, b = d.isoformat(), min(d + dt.timedelta(days=1), f).isoformat()
        chamadas += 1
        try:
            lote = listar_cartoes(jwt, a, b, tipo_datas)
        except (OSError, json.JSONDecodeError, http.client.HTTPException) as e:
            falhas += 1
            PULADOS.append(f'cartões {a}..{b} ({tipo_datas}): {type(e).__name__}')
            print(f'   ⚠️  cartões {a}..{b}: falhou nas 3 tentativas, dia PULADO — {type(e).__name__}', flush=True)
            d += dt.timedelta(days=1)
            continue
        for p in lote:
            k = str(p.get('ParcelaId'))
            if k not in vistos:
                vistos.add(k)
                out.append(p)
        time.sleep(PAUSA)
        d += dt.timedelta(days=1)
    if chamadas and falhas == chamadas:
        raise OSError(f'cartões: todas as {chamadas} chamadas falharam ({ini}..{fim})')
    print(f'   cartões por dia {ini}..{fim}: {len(out)} distintos ({falhas} de {chamadas} chamadas puladas)', flush=True)
    return out


def listar_abertos(jwt, ini, fim):
    """Despesas em aberto por vencimento, todas as páginas. Devolve (parcelas, chamadas).
    Qualquer falha propaga: lista incompleta NUNCA vai para a conferência."""
    out, pag = [], 1
    while True:
        res = _get(jwt, '/ParcelasDeTituloPublicAPI/ListarParcelasDeTitulos',
                   {'pagina': pag, 'tipo': 'Despesa', 'inicio': ini, 'fim': fim,
                    'tipoDatas': 'Vencimento', 'status': STATUS_ABERTOS})
        out += res['Parcelas']
        if pag >= res['QuantidadeDePaginas']:
            return out, pag
        pag += 1
        time.sleep(PAUSA)


def listar_cartoes(jwt, ini, fim, tipo_datas):
    out, pag = [], 1
    while True:
        res = _get(jwt, '/ParcelasDeCartoesPublicAPI/ListarParcelasDeCartoes',
                   {'pagina': pag, 'tipo': 'ambos', 'inicio': ini, 'fim': fim, 'tipoDatas': tipo_datas})
        out += res['Parcelas']
        if pag >= res['QuantidadeDePaginas']:
            break
        pag += 1
        time.sleep(PAUSA)
    return out


def cadastros(jwt):
    return (_get(jwt, '/PlanoDeContasPublicAPI/ListarPlanosContas'),
            _get(jwt, '/CentroDeCustoPublicAPI/ListarCentrosDeCusto'),
            _get(jwt, '/ContaBancariaPublicAPI/ListarContasBancarias'))


# ----------------------------------------------------------------------------- BANCO
def conectar():
    con = psycopg2.connect(os.environ['FINANCEIRO_DATABASE_URL'], sslmode='require')
    con.autocommit = True
    return con


def sync(cur, rpc, camada, tipo_datas, ini, fim, itens):
    tot, rej = collections.Counter(), []
    for i in range(0, len(itens), LOTE):
        cur.execute(f'select financeiro.{rpc}(%s,%s,%s,%s,%s)',
                    (camada, tipo_datas, ini, fim, psycopg2.extras.Json(itens[i:i + LOTE])))
        r = cur.fetchone()[0]
        for k in ('parcelas_gravadas', 'rateios_gravados', 'vendas_upsert'):
            tot[k] += r.get(k, 0)
        rej += r.get('rejeitadas', [])
    return tot, rej


def sync_cadastros(cur, jwt):
    planos, centros, contas = cadastros(jwt)
    cur.execute('select financeiro.f360_sync_cadastros(%s,%s,%s)',
                (psycopg2.extras.Json(planos), psycopg2.extras.Json(centros), psycopg2.extras.Json(contas)))
    r = cur.fetchone()[0]
    novos = r.get('planos_novos') or []
    if novos:
        print(f'⚠️  PLANOS DE CONTAS NOVOS NA F360 ({len(novos)}): {novos}', flush=True)
        print('    → precisam de linha no DRE (dre_linha_plano) ou marca fora_por_desenho', flush=True)
    else:
        print('   cadastros: sem plano novo', flush=True)
    return r


def pos_sync(cur):
    cur.execute('select financeiro.f360_resolver_de_para()')
    print('   de-para:', json.dumps(cur.fetchone()[0], ensure_ascii=False), flush=True)
    cur.execute('select plano_contas, valor_com_sinal from financeiro.dre_planos_orfaos()')
    orf = cur.fetchall()
    if orf:
        print(f'⚠️  PLANOS COM MOVIMENTO E SEM LINHA NO DRE ({len(orf)}):', flush=True)
        for nome, v in orf:
            print(f'      {v:>12,.2f}  {nome}', flush=True)
    cur.execute('select financeiro.f360_rejeicoes_pendentes()')
    print(f'   rejeicoes: {cur.fetchone()[0]}', flush=True)

    # ---- trava do DRE: os meses fechados continuam iguais ao que foram fechados? ----
    cur.execute('select financeiro.dre_auditar()')
    a = cur.fetchone()[0]
    if a['fechamentos_conferidos'] == 0:
        print('   dre: nenhum mes fechado ainda', flush=True)
    elif a['divergentes'] > 0:
        print(f"\u26a0\ufe0f  DRE FECHADO MUDOU \u2014 {a['divergentes']} de {a['fechamentos_conferidos']} fechamentos:", flush=True)
        for d in a['detalhe']:
            print(f"      loja {d['loja']} \u00b7 {d['competencia']} \u00b7 resultado "
                  f"{d['resultado_no_fechamento']} \u2192 {d['resultado_agora']}", flush=True)
            for x in d['linhas_que_mudaram']:
                print(f"         linha {x['linha']}: {x['no_fechamento']} \u2192 {x['agora']} ({x['diferenca']:+.2f})", flush=True)
    else:
        msg = f"   dre: {a['fechamentos_conferidos']} fechamentos conferidos, nenhum mudou"
        if a['voltaram_ao_normal']: msg += f" ({a['voltaram_ao_normal']} voltaram ao normal)"
        print(msg, flush=True)

    # ---- lancamento que caiu em mes JA FECHADO ----
    cur.execute('select financeiro.dre_retroativos_contagem(7)')
    r = cur.fetchone()[0]
    if r['lancamentos']:
        print(f"\u26a0\ufe0f  {r['lancamentos']} lancamentos entraram em MES JA FECHADO nos ultimos 7 dias "
              f"({r['lojas']} lojas, {r['competencias_afetadas']} competencias, R$ {r['valor']:,.2f})", flush=True)
        print('      detalhe: select * from financeiro.dre_retroativos_em_mes_fechado(7)', flush=True)


# ----------------------------------------------------------------------------- JANELAS
def hoje_brt():
    return dt.datetime.now(BRT).date()


def mes_ini_fim(ano, mes):
    return f'{ano}-{mes:02d}-01', f'{ano}-{mes:02d}-{calendar.monthrange(ano, mes)[1]:02d}'


def ultimas_competencias(n):
    h = hoje_brt()
    out = []
    for k in range(n):
        m = (h.month - 1 - k) % 12 + 1
        a = h.year + ((h.month - 1 - k) // 12)
        out.append((a, m))
    return out  # da mais recente para a mais antiga


# ----------------------------------------------------------------------------- CAMADAS
def camada_incremental(cur, dias=7):
    fim = hoje_brt()
    ini = fim - dt.timedelta(days=dias)
    ini, fim = ini.isoformat(), fim.isoformat()
    print(f'== INCREMENTAL {ini}..{fim} (tipoDatas=Atualização)', flush=True)
    jwt = login()
    sync_cadastros(cur, jwt)

    # 05/12/2026: a janela de 7 dias numa chamada só passou a estourar o tempo do F360 (TimeoutError em 04 e 05/12,
    # depois da reabertura das lojas 16/30). Agora pede um dia por vez (janelas d..d+1, sobrepostas) e tira repetidos.
    parc = listar_parcelas_por_dia(jwt, ini, fim, 'Atualização')
    tot, rej = sync(cur, 'f360_sync_parcelas', 'incremental', 'Atualização', ini, fim, parc)
    print(f'   parcelas: {len(parc)} recebidas | {dict(tot)} | rejeitadas {len(rej)}', flush=True)

    try:
        cart = listar_cartoes_por_dia(jwt, ini, fim, 'Atualização')
        tot, rej = sync(cur, 'f360_sync_cartoes', 'incremental', 'Atualização', ini, fim, cart)
        print(f'   cartoes:  {len(cart)} recebidas | {dict(tot)} | rejeitadas {len(rej)}', flush=True)
    except RuntimeError as e:
        # tipoDatas=Atualização em cartões ainda nao foi confirmado na API — fallback por data de venda (45 dias)
        print(f'   cartoes por Atualização falhou ({str(e)[:100]}); usando tipoDatas=Venda, 45 dias', flush=True)
        ini2 = (hoje_brt() - dt.timedelta(days=45)).isoformat()
        cart = listar_cartoes(jwt, ini2, fim, 'Venda')
        tot, rej = sync(cur, 'f360_sync_cartoes', 'incremental', 'Venda', ini2, fim, cart)
        print(f'   cartoes:  {len(cart)} recebidas | {dict(tot)} | rejeitadas {len(rej)}', flush=True)
    # depois da carga do dia (editados/baixados já atualizados) e antes do pos_sync; nunca derruba o incremental
    conferir_abertos(cur)
    pos_sync(cur)


def recarga_competencias(cur, camada, meses):
    for ano, mes in meses:
        ini, fim = mes_ini_fim(ano, mes)
        print(f'== {camada.upper()} {ano}-{mes:02d}', flush=True)
        jwt = login()
        parc = listar_parcelas(jwt, 'Despesa', ini, fim, 'Competência') + \
               listar_parcelas(jwt, 'Receita', ini, fim, 'Competência')
        tot, rej = sync(cur, 'f360_sync_parcelas', camada, 'Competência', ini, fim, parc)
        print(f'   parcelas: {len(parc)} | {dict(tot)} | rejeitadas {len(rej)}', flush=True)
        cart = listar_cartoes(jwt, ini, fim, 'Venda')
        tot, rej = sync(cur, 'f360_sync_cartoes', camada, 'Venda', ini, fim, cart)
        print(f'   cartoes:  {len(cart)} | {dict(tot)} | rejeitadas {len(rej)}', flush=True)
        # reconciliação de contagem (exclusão é invisível ao incremental)
        cur.execute("select financeiro.f360_reconciliar_competencia(%s)", (f'{ano}-{mes:02d}',))
        no_banco = cur.fetchone()[0]
        ids_api = {p['ParcelaId'] for p in parc}
        print(f'   reconciliacao {ano}-{mes:02d}: {len(ids_api)} parcelas na API x {no_banco} no banco com rateio nesta competencia', flush=True)
    jwt = login()
    sync_cadastros(cur, jwt)
    pos_sync(cur)


# ----------------------------------------------------------------------------- EXTRATO BANCÁRIO
# Carga por substituição de janela: f360_sync_extrato APAGA a conta na janela e grava o que vier.
# Por isso só se envia janela completa (todas as páginas OK), uma chamada por conta+janela.
def extrato_contas(cur):
    cur.execute('select cnpj, conta, cod_prefixo from financeiro.f360_extrato_contas() order by cod_prefixo')
    return cur.fetchall()


def sync_extrato_janela(cur, jwt, cnpj, conta, ini, fim, resumo):
    try:
        todos = listar_extrato(jwt, cnpj, ini, fim)
    except Exception as e:
        resumo['erros'] += 1
        print(f'   ⚠️  {conta} {ini}..{fim}: download falhou, janela NAO enviada — {type(e).__name__}: {str(e)[:150]}', flush=True)
        return
    if todos is None:
        resumo['vazias'] += 1
        print(f'   {conta} {ini}..{fim}: sem movimento no F360 (janela nao enviada)', flush=True)
        return
    itens = [x for x in todos if x.get('Conta') == conta]
    try:
        cur.execute('select financeiro.f360_sync_extrato(%s,%s,%s,%s)',
                    (cnpj, ini, fim, psycopg2.extras.Json(itens)))
        r = cur.fetchone()[0]
    except Exception as e:
        resumo['erros'] += 1
        print(f'   ⚠️  {conta} {ini}..{fim}: f360_sync_extrato falhou — {type(e).__name__}: {str(e)[:200]}', flush=True)
        return
    resumo['janelas'] += 1
    resumo['gravados'] += len(itens)
    print(f'   {conta} {ini}..{fim}: api {len(todos)} | desta conta {len(itens)} | banco {json.dumps(r, ensure_ascii=False)}', flush=True)


def extrato_rodar(cur, janelas):
    contas = extrato_contas(cur)
    resumos = []
    for cnpj, conta, cod in contas:
        resumo = collections.Counter()
        jwt = login()
        for i, (ini, fim) in enumerate(janelas):
            if i:
                time.sleep(PAUSA)
            sync_extrato_janela(cur, jwt, cnpj, conta, ini, fim, resumo)
        resumos.append((conta, resumo))
    print('== RESUMO EXTRATO', flush=True)
    print(f"   {'conta':<28} {'janelas':>8} {'lancamentos':>12} {'erros':>6} {'vazias':>7}", flush=True)
    for conta, r in resumos:
        print(f"   {conta:<28} {r['janelas']:>8} {r['gravados']:>12} {r['erros']:>6} {r['vazias']:>7}"
              f"{'  ⚠️' if r['erros'] else ''}", flush=True)
    return sum(r['erros'] for _, r in resumos)


def camada_extrato_diario(cur, dias=60):
    # 16/12/2026 (MOT-09): relê 60 dias (antes 10). Depois de 10 dias o status de conciliação ficava
    # congelado no banco. Janelas de até 31 dias por conta (o F360 não aceita período maior numa chamada).
    fim = hoje_brt()
    ini = fim - dt.timedelta(days=dias)
    janelas = janelas_31(ini, fim)
    print(f'== EXTRATO DIARIO {ini}..{fim} · {len(janelas)} janelas por conta', flush=True)
    return extrato_rodar(cur, janelas)


def janelas_mensais(ini, fim):
    out, a, m = [], ini.year, ini.month
    while (a, m) <= (fim.year, fim.month):
        mi, mf = mes_ini_fim(a, m)
        out.append((max(mi, ini.isoformat()), min(mf, fim.isoformat())))
        a, m = (a + 1, 1) if m == 12 else (a, m + 1)
    return out


def camada_extrato_carga(cur):
    ini = dt.date.fromisoformat(os.environ.get('EXTRATO_INI') or '2025-01-01')
    fim = dt.date.fromisoformat(os.environ.get('EXTRATO_FIM') or hoje_brt().isoformat())
    janelas = janelas_mensais(ini, fim)
    print(f'== EXTRATO CARGA {ini}..{fim} · {len(janelas)} janelas mensais por conta', flush=True)
    erros = extrato_rodar(cur, janelas)
    if erros:
        print(f'⚠️  {erros} janelas com erro — rode de novo o periodo para reenviar', flush=True)
        sys.exit(1)


# ----------------------------------------------------------------------------- CONFERÊNCIA DE ABERTOS
def resumo_job(linha):
    """Acrescenta uma linha ao resumo do job do GitHub Actions (quando existir)."""
    arq = os.environ.get('GITHUB_STEP_SUMMARY')
    if arq:
        try:
            with open(arq, 'a', encoding='utf-8') as f:
                f.write(linha + '\n\n')
        except OSError:
            pass


def brl(v):
    try:
        return f'{float(v or 0):,.2f}'.replace(',', '_').replace('.', ',').replace('_', '.')
    except (TypeError, ValueError):
        return str(v)


def janelas_31(ini, fim):
    """[ini..fim] em janelas de no máximo 31 dias (limite da API), datas inclusivas."""
    out, a = [], ini
    while a <= fim:
        b = min(a + dt.timedelta(days=30), fim)
        out.append((a.isoformat(), b.isoformat()))
        a = b + dt.timedelta(days=1)
    return out


def conferir_abertos(cur):
    """Lê TODAS as despesas em aberto do F360 (vencimento hoje-30 .. CONF_ABERTOS_FIM), grava pela
    f360_sync_parcelas e chama f360_conferir_abertos UMA vez com todos os ParcelaId.
    Se qualquer página falhar, pula a conferência do dia. Nunca levanta exceção (devolve False)."""
    t0, chamadas = time.time(), 0
    ini = hoje_brt() - dt.timedelta(days=CONF_ABERTOS_DIAS)
    fim = dt.date.fromisoformat(CONF_ABERTOS_FIM)
    janelas = janelas_31(ini, fim)
    print(f'== CONFERIR ABERTOS {ini}..{fim} · {len(janelas)} janelas · status={STATUS_ABERTOS}', flush=True)
    try:
        ids, gravadas = set(), collections.Counter()
        for wi, wf in janelas:
            jwt = login()                    # token renovado a cada janela
            chamadas += 1
            parc, n = listar_abertos(jwt, wi, wf)
            chamadas += n
            fora = collections.Counter(p.get('Status') for p in parc
                                       if not str(p.get('Status') or '').startswith('Aberto'))
            if fora:
                raise RuntimeError(f'filtro status={STATUS_ABERTOS} devolveu outros status em {wi}..{wf}: {dict(fora)}')
            tot, rej = sync(cur, 'f360_sync_parcelas', 'abertos', 'Vencimento', wi, wf, parc)
            gravadas.update(tot)
            ids.update(str(p['ParcelaId']) for p in parc)
            print(f'   {wi}..{wf}: {len(parc)} abertas | {n} pag | {dict(tot)} | rejeitadas {len(rej)}', flush=True)
            time.sleep(PAUSA)
    except Exception as e:
        msg = (f'⚠️ Conferência de títulos em aberto NÃO rodou hoje: leitura/gravação incompleta '
               f'({type(e).__name__}: {str(e)[:200]}). Nada foi conferido.')
        print('   ' + msg, flush=True)
        resumo_job(msg)
        return False

    try:
        cur.execute('select financeiro.f360_conferir_abertos(%s::text[], %s::date, %s::date)',
                    (sorted(ids), ini.isoformat(), fim.isoformat()))
        r = cur.fetchone()[0]
    except Exception as e:
        msg = f'⚠️ Conferência de títulos em aberto falhou no banco: {type(e).__name__}: {str(e)[:200]}'
        print('   ' + msg, flush=True)
        resumo_job(msg)
        return False

    seg = time.time() - t0
    sit = r.get('situacao')
    linha = (f"Conferência de títulos em aberto: F360 {r.get('abertos_f360')} · banco {r.get('abertos_banco')} · "
             f"ausentes hoje {r.get('ausentes_hoje')} · marcados como excluídos {r.get('marcadas_como_excluidas')} "
             f"(R$ {brl(r.get('valor_marcado'))}) · reapareceram {r.get('reapareceram')} · situação {sit}")
    if sit != 'ok':
        linha = f"⚠️ {linha} — {r.get('obs')}"
    print('   ' + linha, flush=True)
    print(f'   ({len(ids)} ParcelaId distintos · {chamadas} chamadas à API · {seg:.0f}s · gravação {dict(gravadas)})',
          flush=True)
    resumo_job(linha + f'  \n_{chamadas} chamadas à API · {seg:.0f}s_')
    return True


def camada_conferir_abertos(cur):
    """Modo avulso: só a conferência, sem a carga incremental. Falha aqui deixa o job vermelho."""
    if not conferir_abertos(cur):
        sys.exit(1)


def camada_recarga_curta(cur):
    recarga_competencias(cur, 'recarga_curta', ultimas_competencias(3))


def camada_recarga_longa(cur):
    # 16/12/2026 (FIN-11): últimos 12 meses, do mais recente para o mais antigo. Antes era só o ano corrente:
    # em janeiro a recarga relia só janeiro e o ano anterior ficava sem conferência de exclusões.
    recarga_competencias(cur, 'recarga_longa', ultimas_competencias(12))


# ----------------------------------------------------------------------------- MAIN
if __name__ == '__main__':
    camada = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get('CAMADA', 'incremental')).strip()
    t0 = time.time()
    print(f'MOTOR F360 · camada={camada} · {dt.datetime.now(BRT):%Y-%m-%d %H:%M} BRT', flush=True)
    con = conectar()
    cur = con.cursor()
    try:
        {'incremental': camada_incremental,
         'recarga_curta': camada_recarga_curta,
         'recarga_longa': camada_recarga_longa,
         'extrato_diario': camada_extrato_diario,
         'extrato_carga': camada_extrato_carga,
         'conferir_abertos': camada_conferir_abertos}[camada](cur)
        if camada == 'incremental':
            # extrato roda DEPOIS de títulos/cartões; falha aqui só avisa, não derruba o motor
            try:
                camada_extrato_diario(cur)
            except Exception as e:
                print(f'⚠️  EXTRATO DIARIO falhou: {type(e).__name__}: {str(e)[:200]}', flush=True)
    finally:
        con.close()
    print(f'FIM · {(time.time() - t0)/60:.1f} min', flush=True)
    if PULADOS:
        print(f'⚠️  {len(PULADOS)} chamada(s) PULADA(S) — dados gravados, mas incompletos até a próxima rodada:', flush=True)
        for x in PULADOS:
            print(f'   - {x}', flush=True)
        sys.exit(1)
