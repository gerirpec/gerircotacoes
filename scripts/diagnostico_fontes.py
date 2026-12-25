"""Diagnostico somente-leitura das fontes de cotacoes no GitHub Actions.

Testa HTTP status, latencia, bloqueios anti-bot, datas/horarios exibidos
e trechos proximos aos termos-chave de cada fonte, sem gravar no historico.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Tuple
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from feriados_br import avaliar_janela  # noqa: E402

TZ_BR = ZoneInfo("America/Sao_Paulo")
TIMEOUT_SEG = 20

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}

ANTIBOT_MARKERS = (
    "cloudflare",
    "just a moment",
    "cf-challenge",
    "attention required",
    "captcha",
    "access denied",
    "enable javascript and cookies",
)

SHEET_CSV_URL = (
    "https://docs.google.com/spreadsheets/d/e/"
    "2PACX-1vRU-pkJoeo75Lvr2x_dHqSRIGu--jrKmUwo91gw5bjRVGEZKHznn-gxav_YjORAG97dt6J7qFeHZryV"
    "/pub?gid=0&single=true&output=csv"
)


def limpar_texto(raw_html: str) -> str:
    sem_scripts = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.I | re.S)
    sem_tags = re.sub(r"<[^>]+>", " ", sem_scripts)
    return re.sub(r"\s+", " ", html.unescape(sem_tags)).strip()


def baixar(url: str, accept_json: bool = False) -> Tuple[int, str, float, str, Dict[str, str]]:
    hdrs = dict(HEADERS)
    if accept_json:
        hdrs["Accept"] = "application/json,text/plain,*/*"
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEG) as resp:
        raw = resp.read()
        elapsed = time.monotonic() - t0
        charset = resp.headers.get_content_charset() or "utf-8"
        body = raw.decode(charset, errors="replace")
        return resp.status, body, elapsed, resp.headers.get("Content-Type", ""), dict(resp.headers)


def extrair_trechos(texto: str, termos: List[str], raio: int = 80) -> Dict[str, str]:
    achados: Dict[str, str] = {}
    low = texto.lower()
    for termo in termos:
        idx = low.find(termo.lower())
        if idx != -1:
            ini = max(0, idx - 25)
            fim = min(len(texto), idx + len(termo) + raio)
            achados[termo] = texto[ini:fim]
    return achados


def testar_fonte(nome: str, url: str, termos: List[str], accept_json: bool = False) -> Dict[str, object]:
    res: Dict[str, object] = {"fonte": nome, "url": url}
    try:
        status, body, elapsed, content_type, resp_headers = baixar(url, accept_json=accept_json)
        res["http_status"] = status
        res["latencia_s"] = round(elapsed, 2)
        res["bytes"] = len(body.encode("utf-8", errors="ignore"))
        res["content_type"] = content_type
        res["server"] = resp_headers.get("Server") or resp_headers.get("server") or ""

        low_body = body.lower()
        res["possiveis_bloqueios"] = [m for m in ANTIBOT_MARKERS if m in low_body]

        if accept_json:
            try:
                res["json_valido"] = True
                res["amostra_json"] = json.loads(body)
            except json.JSONDecodeError as exc:
                res["json_valido"] = False
                res["erro_json"] = str(exc)
                res["amostra_texto"] = body[:250]
        else:
            txt = limpar_texto(body)
            res["datas_encontradas"] = sorted(set(re.findall(r"\b\d{2}/\d{2}/202\d\b", txt)))[:8]
            res["horas_encontradas"] = sorted(set(re.findall(r"\b\d{2}[h:]\d{2}\b", txt)))[:8]
            achados = extrair_trechos(txt, termos)
            res["termos_encontrados"] = list(achados.keys())
            res["termos_ausentes"] = [t for t in termos if t not in achados]
            res["trechos"] = achados
    except urllib.error.HTTPError as exc:
        res["http_status"] = exc.code
        res["erro"] = f"HTTPError: {exc.reason}"
        try:
            res["amostra_erro"] = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
    except Exception as exc:
        res["http_status"] = None
        res["erro"] = f"{type(exc).__name__}: {exc}"
    return res


def montar_url_ptax(data_fim: date) -> str:
    ini = (data_fim - timedelta(days=7)).strftime("%m-%d-%Y")
    fim = data_fim.strftime("%m-%d-%Y")
    return (
        "https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/"
        "CotacaoDolarPeriodo(dataInicial=@dataInicial,dataFinalCotacao=@dataFinalCotacao)"
        f"?@dataInicial='{ini}'&@dataFinalCotacao='{fim}'"
        "&$format=json&$orderby=dataHoraCotacao%20desc&$top=3"
    )


def gravar_resumo_github(linhas: List[str]) -> None:
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(linhas) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Diagnostico das fontes Gerir PEC")
    parser.add_argument(
        "--forcar",
        action="store_true",
        default=os.getenv("FORCAR", "false").lower() == "true",
        help="Ignora calendario de feriados/fim de semana",
    )
    parser.add_argument(
        "--b3-url",
        default=os.getenv("B3_TEST_URL", ""),
        help="URL extra opcional da B3 ou agregador",
    )
    parser.add_argument(
        "--saida",
        default="diagnostico_relatorio.json",
        help="Arquivo JSON de saida",
    )
    args = parser.parse_args()

    agora_br = datetime.now(TZ_BR)
    acao, d_ref, motivo = avaliar_janela(agora_br.date())

    print("=== DIAGNOSTICO GERIR PEC ===")
    print(f"Agora (America/Sao_Paulo): {agora_br:%Y-%m-%d %H:%M:%S %Z}")
    print(f"Janela D-1: {acao} | d_ref_esperada={d_ref:%Y-%m-%d} | {motivo}")

    if acao in ("PULAR_FIM_DE_SEMANA", "PULAR_FERIADO") and not args.forcar:
        print("Execucao pulada pelo calendario (ative forcar=true para testar agora).")
        return 0

    alvos = [
        ("scot_boi", "https://www.scotconsultoria.com.br/cotacoes/boi-gordo/", ["Goiânia", "Sul", "Barretos", "Triângulo"]),
        ("scot_reposicao", "https://www.scotconsultoria.com.br/cotacoes/reposicao/", ["Mato Grosso do Sul", "Goiás", "Minas Gerais", "195"]),
        ("scot_graos", "https://www.scotconsultoria.com.br/cotacoes/graos/", ["Paranaguá", "Rio Verde", "Campinas", "Itumbiara", "AgRural", "CEPEA"]),
        ("scot_futuro_cand", "https://www.scotconsultoria.com.br/cotacoes/mercado-futuro/", ["BGI", "CCM", "mar/27"]),
        ("milkpoint_spot", "https://www.milkpoint.com.br/preco-do-leite/spot/", ["spot", "quinzena"]),
        ("cepea_leite", "https://www.cepea.org.br/br/indicador/leite.aspx", ["Goiás", "Minas", "Brasil"]),
        ("sheets_csv_publico", SHEET_CSV_URL, ["data_coleta", "boi_gyn", "soja_rv"]),
    ]
    if args.b3_url.strip():
        alvos.append(("b3_url_extra", args.b3_url.strip(), ["BGIH27", "CCMH27", "mar/27", "Ajuste", "Fechamento"]))

    relatorio = {
        "executado_em_br": agora_br.isoformat(),
        "acao_calendario": acao,
        "d_ref_esperada": d_ref.isoformat(),
        "motivo_calendario": motivo,
        "forcar": args.forcar,
        "fontes": [],
    }
    resumo_md = [
        "## Diagnostico de Fontes — Gerir PEC",
        f"- Execucao: `{agora_br:%Y-%m-%d %H:%M:%S %Z}` | Janela D-1: `{acao}` (`{d_ref:%d/%m/%Y}`)",
        "",
        "| Fonte | HTTP | Bytes | Bloqueios | Datas | Termos OK |",
        "| :--- | :---: | :---: | :--- | :--- | :--- |",
    ]

    for nome, url, termos in alvos:
        r = testar_fonte(nome, url, termos, accept_json=False)
        relatorio["fontes"].append(r)
        bloq = r.get("possiveis_bloqueios") or []
        datas = r.get("datas_encontradas") or []
        termos_ok = r.get("termos_encontrados") or []
        ok = r.get("http_status") == 200 and not bloq
        print(
            f"[{'OK' if ok else 'ATENCAO'}] {nome:20s} | HTTP={r.get('http_status')} | "
            f"{r.get('bytes', 0)} bytes | bloq={bloq} | datas={datas[:3]} | ok={termos_ok}"
        )
        if r.get("erro"):
            print(f"    erro: {r['erro']}")
        for tk, tv in (r.get("trechos") or {}).items():
            print(f"    [{tk}] {tv}")
        resumo_md.append(
            f"| `{nome}` | {r.get('http_status')} | {r.get('bytes', 0)} | "
            f"{', '.join(bloq) or 'nenhum'} | {', '.join(datas[:2]) or '-'} | "
            f"{', '.join(termos_ok) or '-'} |"
        )

    url_ptax = montar_url_ptax(d_ref)
    r_ptax = testar_fonte("bcb_ptax_odata_cand", url_ptax, [], accept_json=True)
    relatorio["fontes"].append(r_ptax)
    ok_ptax = r_ptax.get("http_status") == 200 and r_ptax.get("json_valido") is True
    print(
        f"[{'OK' if ok_ptax else 'ATENCAO'}] {'bcb_ptax_odata_cand':20s} | "
        f"HTTP={r_ptax.get('http_status')} | json_valido={r_ptax.get('json_valido')}"
    )
    if ok_ptax:
        print(f"    amostra: {json.dumps(r_ptax.get('amostra_json'), ensure_ascii=False)[:350]}")
    elif r_ptax.get("erro"):
        print(f"    erro: {r_ptax['erro']}")
    resumo_md.append(
        f"| `bcb_ptax_odata_cand` | {r_ptax.get('http_status')} | {r_ptax.get('bytes', 0)} | "
        f"{', '.join(r_ptax.get('possiveis_bloqueios') or []) or 'nenhum'} | json={r_ptax.get('json_valido')} | - |"
    )

    Path(args.saida).write_text(json.dumps(relatorio, ensure_ascii=False, indent=2), encoding="utf-8")
    gravar_resumo_github(resumo_md)
    print(f"\nRelatorio salvo em: {args.saida}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
