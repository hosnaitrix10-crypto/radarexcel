#!/usr/bin/env python3
"""
Coletor do Radar - gera dados/dados.json, dados/dados.csv e dados/dados_en.csv

Estratégia (versão corrigida):
  1) UMA requisição ao Fundamentus traz o mercado inteiro e TODAS as ações
     com preço > 0 entram no CSV (sem pré-seleção de 150). Único filtro de
     sanidade: ticker presente e preço > 0; duplicatas do mesmo ticker são
     removidas mantendo a de maior liquidez.
  2) Dividendos, setor e tendência (MM200/variação 12m) vêm do Yahoo Finance
     para todas, com CACHE e RODÍZIO: a cada rodada atualiza no máximo
     MAX_YAHOO_POR_RODADA papéis, os de cache mais antigo primeiro (quem
     nunca foi buscado vai na frente; carteira própria tem prioridade).
     Assim cabe no timeout de 30 min do GitHub Actions; na primeira rodada
     completa (~700-1000 papéis) o cache enche em ~3-4 dias úteis, e depois
     o rodízio mantém tudo fresco (dividendos/tendência a cada 7 dias,
     setor a cada 90).
  3) Selic vem da API do BCB (série 432) e gera a taxa_exigida usada pela
     planilha: Selic - 3 p.p. (prêmio de risco de ~2 p.p. menos crescimento
     nominal do dividendo de ~5 p.p.), piso de 8% e teto de 12%.
     Com Selic a 13,75%, taxa = 10,75% —
     bem mais realista que os 6% fixos antigos, que inflavam o preço teto.

Rodar localmente:  python coletor/coletor.py
"""
import csv
import io
import json
import math
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import requests
from lxml import html as lh

# ----------------------------------------------------------------- Configuração
MAX_YAHOO_POR_RODADA = int(os.environ.get("RADAR_MAX_YAHOO", "250"))  # teto por rodada (rodízio)
MAX_TEMPO_YAHOO_SEG = int(os.environ.get("RADAR_TEMPO_YAHOO", "1200"))  # orçamento de tempo do Yahoo (20 min)
REFRESH_DIV_DIAS = 7        # rebusca dividendos/tendência a cada X dias
REFRESH_SETOR_DIAS = 90     # rebusca setor a cada X dias
PAUSA_YAHOO = 0.5           # segundos entre chamadas ao Yahoo
MAX_FALHAS_SEGUIDAS = 8     # se o Yahoo falhar tanto, para e usa o cache
# Taxa exigida (modelo de Gordon): DY exigido = custo de capital - crescimento
# do dividendo. Custo de capital ~= Selic + 2 p.p. de prêmio de risco de ação;
# crescimento nominal do dividendo ~= 5 p.p. (inflação + crescimento real
# moderado). Líquido: Selic - 3 p.p. Piso/teto evitam extremos.
CRESC_DIV_PP = 0.03
TAXA_MIN, TAXA_MAX = 0.08, 0.12
SELIC_FALLBACK = 0.1375     # usado só se a API do BCB falhar e não houver cache

PASTA_SAIDA = "dados"
AQUI = os.path.dirname(os.path.abspath(__file__))
ARQ_CARTEIRA = os.path.join(AQUI, "carteira.txt")
URL_FUNDAMENTUS = "https://www.fundamentus.com.br/resultado.php"

# coluna do Fundamentus (normalizada) -> campo no dados.json
MAPA = {
    "papel": "ticker", "cotacao": "preco", "pl": "pl", "pvp": "pvp", "psr": "psr",
    "divyield": "dy", "pativo": "p_ativo", "pcapgiro": "p_cap_giro", "pebit": "p_ebit",
    "evebit": "ev_ebit", "evebitda": "ev_ebitda", "mrgebit": "mrg_ebit",
    "mrgliq": "mrg_liq", "liqcorr": "liq_corr", "roic": "roic", "roe": "roe",
    "liq2meses": "liq_2m", "patrimliq": "patrim_liq",
    "divbrutpatrim": "div_bruta_patrim", "crescrec5a": "cresc_rec_5a",
}

COLUNAS = [
    "ticker", "preco", "pl", "pvp", "psr", "dy", "p_ativo", "p_cap_giro", "p_ebit",
    "ev_ebit", "ev_ebitda", "mrg_ebit", "mrg_liq", "liq_corr", "roic", "roe", "liq_2m",
    "patrim_liq", "div_bruta_patrim", "cresc_rec_5a", "lpa", "vpa",
    "dpa_12m", "dpa_5a", "anos_dividendos", "setor", "industria", "setor_best",
    # --- colunas novas (ao final, sem quebrar as existentes) ---
    # dy_real/payout/distancia_mm200/variacao_12m em pontos percentuais;
    # selic/taxa_exigida como fração decimal (0.1375 = 13,75%).
    "dy_real", "payout", "selic", "taxa_exigida", "distancia_mm200", "variacao_12m",
    # --- realidade Brasil (31/12/2026), sempre AO FINAL ---
    # ipca_12m/juro_real em fração decimal; dolar_ptax em R$; controle e
    # sensibilidade_juros são texto qualitativo documentado abaixo.
    "ipca_12m", "dolar_ptax", "juro_real", "controle", "sensibilidade_juros",
]

SETORES_PT = {
    "Financial Services": "Financeiro", "Utilities": "Utilidade pública",
    "Energy": "Petróleo e energia", "Basic Materials": "Materiais básicos",
    "Consumer Cyclical": "Consumo cíclico", "Consumer Defensive": "Consumo defensivo",
    "Healthcare": "Saúde", "Industrials": "Industriais", "Real Estate": "Imobiliário",
    "Technology": "Tecnologia", "Communication Services": "Comunicação",
}
def campo_para(nome):
    """Casa o cabeçalho do Fundamentus com o campo; tolera variações de nome."""
    if nome in MAPA:
        return MAPA[nome]
    if nome.startswith("div") and "patrim" in nome:   # 'Dív.Brut/ Patrim.' ou 'Div Br/ Patrim'
        return "div_bruta_patrim"
    return None


# aproximação dos setores "BEST" do Barsi (bancos, energia, saneamento, seguros, telecom)
BEST_PALAVRAS = ("Banks", "Insurance", "Utilities", "Telecom")

# Controle estatal: lista CURADA por prefixo de ticker (revisada em
# 31/12/2026). Só entra quem tem controle público conhecido:
# federais: Petrobras, Banco do Brasil, BB Seguridade (controlada pelo BB),
# Caixa Seguridade (controlada pela Caixa), Banco do Nordeste, Banco da
# Amazônia, Telebras. Estaduais: Cemig (MG), Sanepar (PR), Banrisul (RS),
# Celesc (SC), Casan (SC), Banese (SE), Banestes (ES), BRB/Banco de
# Brasília (DF). Privatizadas NÃO entram: Eletrobras/Axia (2022), Copel
# (2023), Sabesp (2024), Copasa (2026). Quem não está na lista sai como
# "Privada" — é classificação por ausência nesta lista curada, não
# garantia; revise a lista se houver privatização/estatização nova.
PREFIXOS_ESTATAIS = (
    "PETR", "BBAS", "BBSE", "CXSE", "BNBR", "BAZA", "TELB",
    "CMIG", "SAPR", "BRSR", "CLSC", "CASN", "BGIP", "BEES", "BSLI",
)
# Prefixos cuja situação mudou recentemente ou é ambígua: marcados
# "Verificar" em vez de chutar (Copasa privatizada em 2026 segundo a
# imprensa; manter em observação até a próxima revisão da lista).
PREFIXOS_VERIFICAR = ("CSMG",)


def controle_de(ticker):
    pref = (ticker or "")[:4].upper()
    if pref in PREFIXOS_ESTATAIS:
        return "Estatal"
    if pref in PREFIXOS_VERIFICAR:
        return "Verificar"
    return "Privada"


def sensibilidade_juros(setor, industria):
    """Sensibilidade qualitativa a juros altos (Selic), por setor/indústria.

    Regra documentada, não é medição estatística:
    - Favorável: bancos/seguradoras (ganham com float e spread em juro
      alto) e exportadoras de commodity (receita em dólar).
    - Alta: consumo cíclico, imobiliário/construção (crédito caro mata
      demanda e financiamento).
    - Baixa: utilidade pública regulada e consumo defensivo (demanda
      essencial, receita previsível; dívida alta é tratada à parte).
    - Média: o resto / sem setor conhecido.
    """
    texto = f"{setor or ''} {industria or ''}"
    if any(p in texto for p in ("Banks", "Insurance", "Financeiro")):
        return "Favorável"
    if any(p in texto for p in ("Oil", "Gas", "Mining", "Steel", "Paper",
                                "Pulp", "Agricultural", "Petróleo")):
        return "Favorável"
    if setor in ("Consumo cíclico", "Imobiliário"):
        return "Alta"
    if setor in ("Utilidade pública", "Consumo defensivo"):
        return "Baixa"
    return "Média"


# ----------------------------------------------------------------- Utilidades
def agora_utc():
    return datetime.now(timezone.utc)


def norm(texto):
    t = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", t)


def num(v):
    """Converte '1.234,56%' -> 1234.56 (percentuais ficam em pontos: 6,5% -> 6.5)."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return None if (isinstance(v, float) and math.isnan(v)) else float(v)
    s = str(v).strip().replace("%", "").replace("R$", "").strip()
    if s in ("", "-", "—"):
        return None
    s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def ler_carteira():
    if not os.path.exists(ARQ_CARTEIRA):
        return []
    saida = []
    with open(ARQ_CARTEIRA, encoding="utf-8") as f:
        for linha in f:
            t = linha.split("#")[0].strip().upper()
            if t:
                saida.append(t)
    return saida


def carregar_antigo():
    caminho = os.path.join(PASTA_SAIDA, "dados.json")
    if not os.path.exists(caminho):
        return {}
    try:
        with open(caminho, encoding="utf-8") as f:
            j = json.load(f)
        return {a["ticker"]: a for a in j.get("acoes", []) if a.get("ticker")}
    except Exception:
        return {}


def idade_dias(iso):
    if not iso:
        return 10 ** 6
    try:
        d = datetime.fromisoformat(iso)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return (agora_utc() - d).days
    except ValueError:
        return 10 ** 6


# ----------------------------------------------------------------- Fundamentus
def baixar_fundamentus():
    headers = {
        "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
        "Accept-Language": "pt-BR,pt;q=0.9",
        "Referer": "https://www.fundamentus.com.br/",
    }
    ultimo_erro = None
    for tentativa in range(3):
        try:
            r = requests.get(URL_FUNDAMENTUS, headers=headers, timeout=60)
            r.raise_for_status()
            for enc in ("utf-8", "latin-1"):
                try:
                    return r.content.decode(enc)
                except UnicodeDecodeError:
                    continue
        except Exception as e:  # noqa: BLE001
            ultimo_erro = e
            time.sleep(3 * (tentativa + 1))
    raise RuntimeError(f"Não consegui baixar o Fundamentus: {ultimo_erro}")


def parse_fundamentus(texto):
    arvore = lh.fromstring(texto)
    linhas = arvore.xpath("//table//tr")
    cab = None
    registros = []
    for tr in linhas:
        ths = [norm(th.text_content()) for th in tr.xpath("./th")]
        if ths and "papel" in ths:
            cab = ths
            nao_lidas = [h for h in ths if not campo_para(h)]
            print("    colunas não usadas:", ", ".join(nao_lidas) or "nenhuma")
            continue
        tds = [td.text_content().strip() for td in tr.xpath("./td")]
        if cab and tds and len(tds) == len(cab):
            reg = {}
            for nome, valor in zip(cab, tds):
                campo = campo_para(nome)
                if not campo:
                    continue
                reg[campo] = valor.upper() if campo == "ticker" else num(valor)
            if reg.get("ticker"):
                registros.append(reg)
    return registros


# ----------------------------------------------------------------- Selic (BCB)
def buscar_selic(cache_antigo):
    """Selic meta (% a.a.) da API do BCB, série 432. Fallback: cache, depois constante."""
    try:
        r = requests.get(
            "https://api.bcb.gov.br/dados/serie/bcdata.sgs.432/dados/ultimos/1?formato=json",
            timeout=30)
        r.raise_for_status()
        valor = float(r.json()[0]["valor"]) / 100.0
        if 0 < valor < 0.40:
            return valor
    except Exception as e:  # noqa: BLE001
        print(f"    aviso: BCB falhou ({type(e).__name__}); usando fallback da Selic")
    for a in cache_antigo.values():
        if a.get("selic"):
            return a["selic"]
    return SELIC_FALLBACK


def taxa_exigida(selic):
    return round(min(TAXA_MAX, max(TAXA_MIN, selic - CRESC_DIV_PP)), 4)


def buscar_macro(cache_antigo):
    """IPCA 12m (BCB série 433, composto dos últimos 12 meses) e dólar
    PTAX venda (BCB série 10813). Fallback: último valor do cache, senão
    None (a planilha usa o valor manual da Config; nunca inventamos)."""
    ipca = dolar = None
    try:
        r = requests.get(
            "https://api.bcb.gov.br/dados/serie/bcdata.sgs.433/dados/ultimos/12?formato=json",
            timeout=30)
        r.raise_for_status()
        meses = [float(x["valor"]) / 100.0 for x in r.json()]
        if len(meses) == 12:
            acumulado = 1.0
            for m in meses:
                acumulado *= 1.0 + m
            ipca = round(acumulado - 1.0, 6)
    except Exception as e:  # noqa: BLE001
        print(f"    aviso: IPCA do BCB falhou ({type(e).__name__})")
    try:
        r = requests.get(
            "https://api.bcb.gov.br/dados/serie/bcdata.sgs.10813/dados/ultimos/1?formato=json",
            timeout=30)
        r.raise_for_status()
        dolar = float(r.json()[0]["valor"])
    except Exception as e:  # noqa: BLE001
        print(f"    aviso: dólar PTAX do BCB falhou ({type(e).__name__})")
    if ipca is None or dolar is None:
        for a in cache_antigo.values():
            if ipca is None and a.get("ipca_12m") is not None:
                ipca = a["ipca_12m"]
            if dolar is None and a.get("dolar_ptax") is not None:
                dolar = a["dolar_ptax"]
            if ipca is not None and dolar is not None:
                break
    return ipca, dolar


# ----------------------------------------------------------------- Yahoo Finance
def resumir_dividendos(serie):
    """serie: pandas.Series indexada por data (dividendos por ação, em R$)."""
    if serie is None or len(serie) == 0:
        return {"dpa_12m": 0.0, "dpa_5a": 0.0, "anos_dividendos": 0}
    hoje = agora_utc()
    por_ano = {}
    soma_12m = 0.0
    for idx, valor in serie.items():
        d = idx.to_pydatetime() if hasattr(idx, "to_pydatetime") else idx
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        v = float(valor)
        por_ano[d.year] = por_ano.get(d.year, 0.0) + v
        if d >= hoje - timedelta(days=365):
            soma_12m += v
    ano = hoje.year
    # CORREÇÃO: média dos 5 anos fechados incluindo anos SEM dividendo como
    # zero (antes dividia só pelos anos pagos e inflava o dpa_5a).
    ultimos = [por_ano.get(a, 0.0) for a in range(ano - 5, ano)]
    return {
        "dpa_12m": round(soma_12m, 4),
        "dpa_5a": round(sum(ultimos) / 5.0, 4),
        "anos_dividendos": sum(1 for v in ultimos if v > 0),
    }


def consultar_yahoo(ticker, precisa_div, precisa_setor):
    import yfinance as yf  # importado aqui: só é necessário nesta etapa
    t = yf.Ticker(ticker + ".SA")
    saida = {}
    if precisa_div:
        saida.update(resumir_dividendos(t.dividends))
        # tendência: distância até a média móvel de 200 pregões e variação 12m
        try:
            hist = t.history(period="1y", auto_adjust=False)
            fech = [float(v) for v in hist["Close"].dropna().tolist()] if hist is not None else []
            if len(fech) >= 50:
                mm = sum(fech[-200:]) / len(fech[-200:])
                if mm > 0:
                    saida["distancia_mm200"] = round((fech[-1] / mm - 1) * 100, 2)
                if fech[0] > 0:
                    saida["variacao_12m"] = round((fech[-1] / fech[0] - 1) * 100, 2)
        except Exception:  # noqa: BLE001 - tendência é opcional, não derruba a rodada
            pass
        saida["div_atualizado"] = agora_utc().isoformat(timespec="seconds")
    if precisa_setor:
        info = t.info or {}
        setor_en = info.get("sector")
        industria = info.get("industry")
        saida["setor"] = SETORES_PT.get(setor_en, setor_en)
        saida["industria"] = industria
        texto = f"{setor_en or ''} {industria or ''}"
        saida["setor_best"] = "Sim" if any(p in texto for p in BEST_PALAVRAS) else "Não"
        saida["setor_atualizado"] = agora_utc().isoformat(timespec="seconds")
    return saida


# ----------------------------------------------------------------- Saída
def _fmt(v, decimal):
    if v is None:
        return ""
    if isinstance(v, float):
        s = format(round(v, 4), "f").rstrip("0").rstrip(".")
        return s.replace(".", decimal) if s else "0"
    return str(v)


def gravar(acoes, atualizado):
    os.makedirs(PASTA_SAIDA, exist_ok=True)
    pacote = {
        "atualizado": atualizado,
        "fonte": "Fundamentus (todas as ações) + Yahoo Finance (dividendos, setor e tendência, em rodízio) + BCB (Selic, IPCA, dólar PTAX)",
        "total": len(acoes),
        "nota": ("dy, roe, roic, mrg_ebit, mrg_liq, cresc_rec_5a, dy_real, payout, "
                 "distancia_mm200 e variacao_12m estão em pontos percentuais (6.5 = 6,5%). "
                 "selic e taxa_exigida são fração decimal (0.0875 = 8,75%). "
                 "dy é o do Fundamentus e pode divergir; dy_real = dpa_12m/preço. "
                 "dpa_5a = média dos 5 anos fechados incluindo anos sem dividendo como zero. "
                 "ipca_12m e juro_real são fração decimal; dolar_ptax em R$ (BCB). "
                 "controle: lista curada de estatais no coletor (revisada 31/12/2026). "
                 "sensibilidade_juros: regra qualitativa por setor, não medição."),
        "acoes": acoes,
    }
    with open(os.path.join(PASTA_SAIDA, "dados.json"), "w", encoding="utf-8") as f:
        json.dump(pacote, f, ensure_ascii=False, indent=1)

    data = atualizado[:10]
    for nome, sep, dec in (("dados.csv", ";", ","), ("dados_en.csv", ",", ".")):
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=sep, lineterminator="\n")
        w.writerow(["atualizado"] + COLUNAS)
        for a in acoes:
            w.writerow([data] + [_fmt(a.get(c), dec) for c in COLUNAS])
        with open(os.path.join(PASTA_SAIDA, nome), "w", encoding="utf-8", newline="") as f:
            f.write(buf.getvalue())


# ----------------------------------------------------------------- Principal
CAMPOS_CACHE = ("dpa_12m", "dpa_5a", "anos_dividendos", "setor", "industria",
                "setor_best", "distancia_mm200", "variacao_12m",
                "div_atualizado", "setor_atualizado")


def main():
    antigo = carregar_antigo()
    print("1/4 Baixando o mercado inteiro (Fundamentus)...")
    regs = parse_fundamentus(baixar_fundamentus())
    print(f"    {len(regs)} papéis lidos")
    if len(regs) < 200:
        sys.exit("Menos de 200 papéis lidos: o site mudou ou bloqueou. Dados antigos mantidos.")

    # TODAS as ações reais: preço > 0 E liquidez média de 2 meses > 0.
    # O Fundamentus mantém tickers "zumbis" (empresas que saíram da bolsa
    # há anos, ex.: BELG3, última cotação em 2005) com preço velho e
    # liquidez zero; esses são descartados. Exceção: ticker listado em
    # carteira.txt fica mesmo sem liquidez (posição do dono). Duplicata de
    # ticker: fica a de maior liquidez. Classes (PETR3/PETR4) ficam ambas.
    carteira = set(ler_carteira())
    por_ticker = {}
    for r in regs:
        if not r.get("ticker") or not (r.get("preco") or 0) > 0:
            continue
        if not (r.get("liq_2m") or 0) > 0 and r["ticker"] not in carteira:
            continue
        t = r["ticker"]
        if t not in por_ticker or (r.get("liq_2m") or 0) > (por_ticker[t].get("liq_2m") or 0):
            por_ticker[t] = r
    todos = list(por_ticker.values())
    print(f"2/4 {len(todos)} ações com preço > 0 entram no CSV (todas, sem corte de 150)")

    selic = buscar_selic(antigo)
    taxa = taxa_exigida(selic)
    ipca_12m, dolar_ptax = buscar_macro(antigo)
    juro_real = (round((1.0 + selic) / (1.0 + ipca_12m) - 1.0, 6)
                 if ipca_12m is not None else None)
    print(f"3/4 Selic {selic*100:.2f}% -> taxa exigida {taxa*100:.2f}% | "
          f"IPCA 12m {ipca_12m} | dólar PTAX {dolar_ptax} | juro real {juro_real}")

    acoes = []
    for r in todos:
        reg = {c: r.get(c) for c in COLUNAS if c in r}
        reg["lpa"] = round(r["preco"] / r["pl"], 4) if r.get("pl") and r.get("preco") else None
        reg["vpa"] = round(r["preco"] / r["pvp"], 4) if r.get("pvp") and r.get("preco") else None
        cache = antigo.get(r["ticker"], {})
        for c in CAMPOS_CACHE:
            if c in cache:
                reg[c] = cache[c]
        # ROIC/margem zerados (bancos/financeiras no Fundamentus) = sem dado,
        # não zero de verdade: vira vazio para não punir na planilha.
        for c in ("roic", "mrg_ebit", "mrg_liq", "ev_ebit", "ev_ebitda"):
            if reg.get(c) == 0:
                reg[c] = None
        reg["selic"] = selic
        reg["taxa_exigida"] = taxa
        reg["ipca_12m"] = ipca_12m
        reg["dolar_ptax"] = dolar_ptax
        reg["juro_real"] = juro_real
        reg["controle"] = controle_de(r["ticker"])
        acoes.append(reg)

    # Rodízio Yahoo: carteira primeiro, depois cache mais antigo (nunca
    # buscado = idade máxima, vai na frente). Teto por rodada p/ caber em 30 min.
    carteira = set(ler_carteira())
    def vencido(a):
        return (idade_dias(a.get("div_atualizado")) >= REFRESH_DIV_DIAS
                or idade_dias(a.get("setor_atualizado")) >= REFRESH_SETOR_DIAS)
    fila = [a for a in acoes if vencido(a)]
    # idade com teto: na primeira carga todos estão "nunca buscados", então
    # quem decide é a liquidez (papel negociado primeiro, resto no rodízio)
    fila.sort(key=lambda a: (a["ticker"] not in carteira,
                             -min(120, max(idade_dias(a.get("div_atualizado")),
                                           idade_dias(a.get("setor_atualizado")))),
                             -(a.get("liq_2m") or 0)))
    lote = fila[:MAX_YAHOO_POR_RODADA]
    print(f"4/4 Yahoo: {len(fila)} vencidos, atualizando {len(lote)} nesta rodada (rodízio)")
    chamadas = falhas_seguidas = 0
    inicio_yahoo = time.time()
    for reg in lote:
        if time.time() - inicio_yahoo > MAX_TEMPO_YAHOO_SEG:
            print("    orçamento de tempo do Yahoo atingido; resto fica para a próxima rodada.")
            break
        precisa_div = idade_dias(reg.get("div_atualizado")) >= REFRESH_DIV_DIAS
        precisa_setor = idade_dias(reg.get("setor_atualizado")) >= REFRESH_SETOR_DIAS
        try:
            reg.update(consultar_yahoo(reg["ticker"], precisa_div, precisa_setor))
            falhas_seguidas = 0
        except Exception as e:  # noqa: BLE001
            falhas_seguidas += 1
            print(f"    aviso: {reg['ticker']} sem dados do Yahoo ({type(e).__name__})")
            if falhas_seguidas >= MAX_FALHAS_SEGUIDAS:
                print("    Yahoo falhou várias vezes seguidas: parando e usando só o cache.")
                break
        chamadas += 1
        time.sleep(PAUSA_YAHOO)

    # colunas derivadas (depois do Yahoo, com o cache que houver)
    for reg in acoes:
        reg["sensibilidade_juros"] = sensibilidade_juros(reg.get("setor"), reg.get("industria"))
        preco, dpa, lpa = reg.get("preco"), reg.get("dpa_12m"), reg.get("lpa")
        reg["dy_real"] = round(dpa / preco * 100, 2) if (dpa is not None and preco) else None
        reg["payout"] = round(dpa / lpa * 100, 2) if (dpa is not None and lpa and lpa > 0) else None

    acoes.sort(key=lambda a: a["ticker"])
    gravar(acoes, agora_utc().isoformat(timespec="seconds"))
    com_div = sum(1 for a in acoes if a.get("dpa_12m") is not None)
    print(f"Pronto: {len(acoes)} ações gravadas em '{PASTA_SAIDA}/'. "
          f"Chamadas ao Yahoo: {chamadas}. Com histórico de dividendos: {com_div}.")


if __name__ == "__main__":
    main()
