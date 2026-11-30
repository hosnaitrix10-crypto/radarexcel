#!/usr/bin/env python3
"""
Coletor do Radar - gera dados/dados.json, dados/dados.csv e dados/dados_en.csv

Estratégia para gastar o mínimo de requisições:
  1) UMA requisição ao Fundamentus traz o mercado inteiro (preço, P/L, P/VP,
     dividend yield, ROE, ROIC, EV/EBIT, margens, dívida...).
  2) Um pré-filtro por nota simples escolhe as N melhores candidatas
     (mais as ações da sua carteira, listadas em coletor/carteira.txt).
  3) Só essas finalistas recebem chamadas ao Yahoo Finance (histórico de
     dividendos e setor), e com CACHE: o que já foi buscado há pouco tempo
     não é buscado de novo.

Rodar localmente:  python coletor/coletor.py
"""
import bisect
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
N_FINALISTAS = 150          # quantas ações recebem a análise completa
LIQ_MIN = 1_000_000         # liquidez mínima (R$ negociados por dia, média 2 meses)
REFRESH_DIV_DIAS = 7        # rebusca histórico de dividendos a cada X dias
REFRESH_SETOR_DIAS = 90     # rebusca setor a cada X dias
PAUSA_YAHOO = 0.5           # segundos entre chamadas ao Yahoo
MAX_FALHAS_SEGUIDAS = 8     # se o Yahoo falhar tanto, para e usa o cache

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


# ----------------------------------------------------------------- Pré-seleção
def _pct_rank(cands, campo, maior_melhor):
    validos = sorted(c[campo] for c in cands if c.get(campo) is not None)
    n = len(validos)
    for c in cands:
        v = c.get(campo)
        if v is None or n < 2:
            s = 0.5
        else:
            pos = bisect.bisect_left(validos, v) / (n - 1)
            s = pos if maior_melhor else 1 - pos
        c.setdefault("_notas", []).append(s)


def pre_selecionar(regs, n, sempre):
    cand = [
        r for r in regs
        if (r.get("preco") or 0) > 0 and (r.get("liq_2m") or 0) >= LIQ_MIN
        and (r.get("pl") or 0) > 0 and (r.get("pvp") or 0) > 0 and (r.get("roe") or 0) > 0
    ]
    # uma classe por empresa (a mais líquida): PETR3 x PETR4 -> fica a de maior liquidez
    por_raiz = {}
    for r in cand:
        k = r["ticker"][:4]
        if k not in por_raiz or r["liq_2m"] > por_raiz[k]["liq_2m"]:
            por_raiz[k] = r
    cand = list(por_raiz.values())

    for campo, maior in (("dy", True), ("roe", True), ("roic", True),
                         ("pl", False), ("pvp", False), ("div_bruta_patrim", False)):
        _pct_rank(cand, campo, maior)
    for c in cand:
        c["_score"] = sum(c["_notas"]) / len(c["_notas"])
    cand.sort(key=lambda c: c["_score"], reverse=True)
    escolhidas = {c["ticker"]: c for c in cand[:n]}

    por_ticker = {r["ticker"]: r for r in regs}
    for t in sempre:  # ações da carteira entram sempre, passando ou não pelo filtro
        if t in por_ticker and t not in escolhidas:
            escolhidas[t] = por_ticker[t]
    return list(escolhidas.values())


# ----------------------------------------------------------------- Yahoo Finance
def resumir_dividendos(serie):
    """serie: pandas.Series indexada por data (dividendos por ação, em R$)."""
    if serie is None or len(serie) == 0:
        return {"dpa_12m": 0.0, "dpa_5a": None, "anos_dividendos": 0}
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
    ultimos = [por_ano[a] for a in range(ano - 5, ano) if por_ano.get(a, 0) > 0]
    return {
        "dpa_12m": round(soma_12m, 4),
        "dpa_5a": round(sum(ultimos) / len(ultimos), 4) if ultimos else None,
        "anos_dividendos": len(ultimos),
    }


def consultar_yahoo(ticker, precisa_div, precisa_setor):
    import yfinance as yf  # importado aqui: só é necessário nesta etapa
    t = yf.Ticker(ticker + ".SA")
    saida = {}
    if precisa_div:
        saida.update(resumir_dividendos(t.dividends))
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
        "fonte": "Fundamentus (mercado inteiro) + Yahoo Finance (dividendos e setor das finalistas)",
        "total": len(acoes),
        "nota": ("dy, roe, roic, mrg_ebit, mrg_liq e cresc_rec_5a estão em pontos percentuais "
                 "(6.5 = 6,5%). lpa = preco/pl e vpa = preco/pvp. dpa_5a = média anual dos "
                 "dividendos dos últimos 5 anos fechados."),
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
def main():
    antigo = carregar_antigo()
    print("1/3 Baixando o mercado inteiro (Fundamentus)...")
    regs = parse_fundamentus(baixar_fundamentus())
    print(f"    {len(regs)} papéis lidos")
    if len(regs) < 200:
        sys.exit("Menos de 200 papéis lidos: o site mudou ou bloqueou. Dados antigos mantidos.")

    sempre = ler_carteira()
    finalistas = pre_selecionar(regs, N_FINALISTAS, sempre)
    print(f"2/3 {len(finalistas)} finalistas (carteira própria incluída: {len(sempre)})")

    print("3/3 Dividendos e setor (Yahoo), só do que está vencido no cache...")
    chamadas = falhas_seguidas = 0
    yahoo_ativo = True
    acoes = []
    for r in finalistas:
        t = r["ticker"]
        reg = {c: r.get(c) for c in COLUNAS if c in r}
        reg["lpa"] = round(r["preco"] / r["pl"], 4) if r.get("pl") and r.get("preco") else None
        reg["vpa"] = round(r["preco"] / r["pvp"], 4) if r.get("pvp") and r.get("preco") else None
        cache = antigo.get(t, {})
        # reaproveita o que já tínhamos
        for c in ("dpa_12m", "dpa_5a", "anos_dividendos", "setor", "industria", "setor_best",
                  "div_atualizado", "setor_atualizado"):
            if c in cache:
                reg[c] = cache[c]
        precisa_div = idade_dias(reg.get("div_atualizado")) >= REFRESH_DIV_DIAS
        precisa_setor = idade_dias(reg.get("setor_atualizado")) >= REFRESH_SETOR_DIAS
        if yahoo_ativo and (precisa_div or precisa_setor):
            try:
                reg.update(consultar_yahoo(t, precisa_div, precisa_setor))
                falhas_seguidas = 0
            except Exception as e:  # noqa: BLE001
                falhas_seguidas += 1
                print(f"    aviso: {t} sem dados do Yahoo ({type(e).__name__})")
                if falhas_seguidas >= MAX_FALHAS_SEGUIDAS:
                    print("    Yahoo falhou várias vezes seguidas: usando só o cache nesta rodada.")
                    yahoo_ativo = False
            chamadas += 1
            time.sleep(PAUSA_YAHOO)
        acoes.append(reg)

    acoes.sort(key=lambda a: a["ticker"])
    gravar(acoes, agora_utc().isoformat(timespec="seconds"))
    sem_div = sum(1 for a in acoes if a.get("dpa_5a") is None)
    print(f"Pronto: {len(acoes)} ações gravadas em '{PASTA_SAIDA}/'. "
          f"Chamadas ao Yahoo: {chamadas}. Sem histórico de dividendos: {sem_div}.")


if __name__ == "__main__":
    main()
