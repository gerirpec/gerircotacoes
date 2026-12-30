import os
import re
import json
import urllib.request
from playwright.sync_api import sync_playwright

URL = "https://www.noticiasagricolas.com.br/cotacoes/milho/milho-b3-prego-regular"
WEBHOOK_URL = os.environ["APPS_SCRIPT_WEBHOOK_URL"]
WEBHOOK_TOKEN = os.environ["GERIR_WEBHOOK_TOKEN"]

MES_MAP = {
    "janeiro": "f",
    "fevereiro": "g",
    "março": "h",
    "marco": "h",
    "abril": "j",
    "maio": "k",
    "junho": "m",
    "julho": "n",
    "agosto": "q",
    "setembro": "u",
    "outubro": "v",
    "novembro": "x",
    "dezembro": "z",
}

def parse_pt_br(txt: str):
    s = txt.replace("R$", "").strip()
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    return float(s)

def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            locale="pt-BR",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        # Bloqueia imagens, fontes e CSS para carregar muito mais rapido e evitar timeout
        page.route(
            "**/*.{png,jpg,jpeg,gif,webp,svg,woff,woff2,ttf,css}",
            lambda route: route.abort(),
        )

        resp = page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        print("HTTP status:", resp.status if resp else "sem resposta")

        try:
            page.wait_for_selector("table", timeout=15000)
        except Exception:
            pass

        texto = page.inner_text("body")
        browser.close()

    m_ref = re.search(r"Fechamento:\s*(\d{2}/\d{2})/(20\d{2})", texto, re.I)
    if not m_ref:
        print("Trecho recebido da pagina (debug):", texto[:500])
        raise RuntimeError("Data de fechamento nao encontrada na pagina.")

    data_ref = m_ref.group(1)          # ex.: 29/12
    data_ref_full = f"{data_ref}/{m_ref.group(2)}"

    padrao = re.compile(
        r"\b(Janeiro|Fevereiro|Mar[çc]o|Abril|Maio|Junho|Julho|Agosto|Setembro|Outubro|Novembro|Dezembro)/(20\d{2})\s+([\d.,]+)",
        re.I,
    )

    itens = []
    vistos = set()
    for m in padrao.finditer(texto):
        mes_nome = m.group(1).lower()
        ano = m.group(2)[-2:]
        letra = MES_MAP.get(mes_nome)
        if not letra:
            continue
        serie_id = f"milho_b3_{letra}{ano}"
        if serie_id in vistos:
            continue
        vistos.add(serie_id)

        valor = parse_pt_br(m.group(3))
        itens.append({
            "serieId": serie_id,
            "dataRef": data_ref,
            "valor": valor,
            "observacao": f"Notícias Agrícolas / B3 Pregão Regular ({data_ref_full})",
        })

    if not itens:
        print("Trecho recebido da pagina (debug):", texto[:500])
        raise RuntimeError(f"Nenhum contrato encontrado para ref {data_ref_full}.")

    print(f"Encontrados {len(itens)} contratos para {data_ref_full}: {[i['serieId'] for i in itens]}")

    payload = json.dumps({"token": WEBHOOK_TOKEN, "itens": itens}).encode("utf-8")
    req = urllib.request.Request(
        WEBHOOK_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp_post:
        print("Webhook status:", resp_post.status, resp_post.read().decode("utf-8"))

if __name__ == "__main__":
    main()
