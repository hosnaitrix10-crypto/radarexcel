# Radar Excel — versão corrigida

Ferramenta de apoio à análise. **Não é recomendação de investimento e não promete rentabilidade.**

## O que mudou

### Coletor (`coletor/coletor.py`)
- **Todas as ações entram**: sai o corte de 150 finalistas. Entram todos os papéis do Fundamentus com preço > 0 (no teste de 29/12/2026: **964 ações**, contra 147 antes). Único filtro de sanidade: ticker presente e preço > 0; duplicata do mesmo ticker mantém a de maior liquidez. Classes diferentes (PETR3/PETR4) ficam ambas.
- **Dividendos/setor/tendência para todas, em rodízio**: Yahoo Finance com cache; a cada rodada atualiza no máximo 250 papéis (carteira primeiro, depois cache mais antigo, desempate por liquidez), com orçamento de 20 minutos para caber no timeout de 30 min do GitHub Actions. Na primeira carga completa o cache enche em ~4 dias úteis; depois o rodízio mantém dividendos/tendência frescos a cada 7 dias e setor a cada 90.
- **Selic automática**: API do Banco Central (série 432), com fallback para o cache e depois para constante. Gera a `taxa_exigida` = Selic − 3 p.p. (prêmio de risco de ação ~2 p.p. menos crescimento nominal do dividendo ~5 p.p., modelo de Gordon), com piso de 8% e teto de 12%. Com a Selic a 13,75%, a taxa exigida é **10,75%** — sai o 6% fixo que inflava o preço teto.
- **Colunas novas ao final do CSV** (sem quebrar as existentes): `dy_real` (dpa_12m ÷ preço — o `dy` do Fundamentus pode divergir, ex.: WIZC3 mostrava 24,16% contra ~11,1% real), `payout`, `selic`, `taxa_exigida`, `distancia_mm200`, `variacao_12m`. Percentuais em pontos (6,5 = 6,5%); `selic`/`taxa_exigida` como fração decimal (0,1075 = 10,75%).
- **`dpa_5a` corrigido**: média dos 5 anos fechados incluindo anos sem dividendo como zero (antes dividia só pelos anos pagos e inflava).
- **Banco não é mais punido por dado zerado**: ROIC/margens/EV-EBIT zerados (típico de bancos no Fundamentus) viram "sem dado" (vazio), não zero.

### Planilha (`planilha-corrigida.xlsx`)
- Aba **Análise expandida para 1.200 ações** (linha 1201) e todos os intervalos atualizados.
- **Taxa exigida automática** vinda dos Dados (Selic), na aba Config. Sai o 6% fixo.
- **Notas Barsi/Bazin/Graham em curva suave** `50 + 50×TANH(LN(teto/preço))`: teto = preço → 50; teto = 2× preço → 80; não satura mais em 100.
- **Pesos**: Buffett e Greenblatt 1,5; Graham 1,0; Barsi e Bazin 0,75 (barato não é contado 4 vezes).
- **Trava no Bazin**: dividendo de 12 meses limitado a 90% do LPA (payout) e a 1,5× o dividendo médio de 5 anos (extraordinário não vira teto permanente).
- **Sinal Comprar restrito**: nota ≥ 70, consenso ≥ 3 métodos, preço abaixo do preço ideal, liquidez ≥ R$ 1 milhão/dia e não estar mais de 25% abaixo da média de 200 pregões (faca caindo). Parâmetros na aba Config.
- **Ranking (Início/Setores) só com papel negociável**: liquidez ≥ R$ 1 milhão/dia e pelo menos 3 métodos aplicáveis — papel ilíquido/sem dado não lidera mais a lista.
- **Carteira recomendada**: só sinal Comprar, máximo de 2 por setor contando as selecionadas de verdade, consenso mínimo 3 e sem repetir a mesma empresa em outra classe (PETR3 × PETR4).
- Colunas novas na Análise: DY real, payout, distância da MM200, variação 12m, liquidez e dividendo ajustado do Bazin.

## Teste feito (29/12/2026, dados reais do dia)
- Coletor rodou de verdade: Fundamentus 998 papéis lidos → **964 ações** no CSV; Selic 13,75% (BCB) → taxa exigida 10,75%. Yahoo foi limitado a 15 papéis neste teste local (rede lenta aqui); o restante usou o cache anterior (162 com histórico de dividendos). Na sua conta do GitHub o rodízio completa em ~4 dias úteis.
- Planilha recalculada no LibreOffice com os 964 papéis: **Comprar: 5** (antes: 74 de 147). Esperar 267, Caro 158, Evitar 393, Analisar 141 (sem dado de dividendo ainda — cai conforme o rodízio enche o cache).
- Topo do ranking novo: PETR3, POMO3, PETR4, RIAA3, WIZC3, VULC3, PLPL3, POMO4, VIVA3, DIRR3.
- Preço teto das 5 antigas do topo (antes → agora): WIZC3 R$ 10,48 → **R$ 5,85** (Esperar); PETR4 R$ 101,03 → **R$ 73,26** (Comprar); VULC3 R$ 18,07 → **R$ 18,07** (Comprar; teto é o Graham, não mudou); BRSR6 R$ 22,37 → **R$ 12,49** (Esperar); PLPL3 R$ 8,40 → **R$ 4,69** (Esperar).
- Não testado: importação no Google Planilhas (fórmulas são compatíveis, mas confira o IMPORTDATA na aba Dados) e a rodada completa do Yahoo no GitHub Actions.

## Como instalar (passos só seus, Freed)
1. No seu repositório `radarexcel` no GitHub, substitua `coletor/coletor.py` pelo novo (o workflow `.github/workflows/coletor.yml` não muda; vai no zip só por completude). Mantenha `dados/dados.json` atual — ele é o cache que acelera a primeira carga.
2. Rode uma vez manualmente: aba **Actions → Coletor de dados → Run workflow**. Depois ele roda sozinho todo dia útil às 18:30.
3. Planilha: suba `planilha-corrigida.xlsx` no Google Drive e abra com o Planilhas Google (ou Arquivo → Importar). Na aba **Dados**, confira se a célula A1 está com a fórmula `=IMPORTDATA("https://raw.githubusercontent.com/hosnaitrix10-crypto/radarexcel/main/dados/dados.csv";";")` — se não estiver, cole essa fórmula em A1 apagando o conteúdo da aba antes.
4. Se você já comprou ações, liste os tickers em `coletor/carteira.txt` (um por linha): elas têm prioridade no rodízio do Yahoo.

## Limites honestos
- Fundamentus e Yahoo são fontes gratuitas: podem atrasar, falhar ou trazer papel antigo/ilíquido (o filtro de liquidez no sinal/ranking protege, mas a lista completa inclui papel que quase não negocia).
- Dividendo passado não garante dividendo futuro; as travas reduzem, não eliminam, esse risco.
- Graham/Barsi/Bazin usam lucro e dividendo passados: empresa cíclica no pico ainda pode parecer barata. O filtro de tendência e os pesos de qualidade ajudam, mas não substituem olhar a empresa.
- A taxa exigida é uma aproximação (Selic − 3 p.p.); ajuste os parâmetros na aba Config se discordar.
