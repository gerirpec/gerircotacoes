"""Diagnostico v3 (curl + retry + espacamento + parser de tabelas) — Gerir PEC.

Identifica se o timeout em scotconsultoria.com.br vem de lentidao transitoria,
fingerprint TLS do urllib ou bloqueio/tarpit de IP no GitHub Actions, e extrai
a estrutura exata (headers + rowspan/colspan) das tabelas que responderem HTTP 200.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from feriados_br import avaliar_janela  # noqa: E402

TZ_BR = ZoneInfo("America/Sao_Paulo")
TIMEOUT_SEG = 25
MAX_TENTATIVAS = 2
PAUSA_BACKOFF_SEG = 6
PAUSA_ENTRE_SCOT_SEG = 5
MAX_URLS_SCOT_FALHA_SEGUIDA = 2

UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}


class TableParser(HTMLParser):
    """Extrai todas as tabelas HTML preservando atributos colspan/rowspan."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: List[List[List[Dict[str, object]]]] = []
        self._in_table = 0
        self._in_row = False
        self._in_cell = False
        self._skip = 0
        self._cur_table: List[List[Dict[str, object]]] = []
        self._cur_row: List[Dict[str, object]] = []
        self._cur_text: List[str] = []
        self._cur_tag = ""
        self._cur_cs = 1
        self._cur_rs = 1

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in ("script", "style"):
            self._skip += 1
            return
        if self._skip:
            return
        if t == "table":
            if self._in_table == 0:
                self._cur_table = []
            self._in_table += 1
        elif t == "tr" and self._in_table == 1:
            self._in_row = True
            self._cur_row = []
        elif t in ("td", "th") and self._in_row and self._in_table == 1:
            ad = {k.lower(): (v or "") for k, v in attrs}
            self._in_cell = True
            self._cur_tag = t
            self._cur_text = []
            try:
                self._cur_cs = max(1, int(re.sub(r"\D", "", ad.get("colspan", "")) or "1"))
            except ValueError:
                self._cur_cs = 1
            try:
                self._cur_rs = max(1, int(re.sub(r"\D", "", ad.get("rowspan", "")) or "1"))
            except ValueError:
                self._cur_rs = 1

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style") and self._skip:
            self._skip -= 1
            return
        if self._skip:
            return
        if t in ("td", "th") and self._in_cell:
            txt = re.sub(r"\s+", " ", html.unescape("".join(self._cur_text))).strip()
            self._cur_row.append({
                "tag": self._cur_tag,
                "text": txt,
                "colspan": self._cur_cs,
                "rowspan": self._cur_rs,
            })
            self._in_cell = False
        elif t == "tr" and self._in_row:
            if any(str(c["text"]) for c in self._cur_row):
                self._cur_table.append(self._cur_row)
            self._in_row = False
        elif t == "table" and self._in_table > 0:
            self._in_table -= 1
            if self._in_table == 0 and self._cur_table:
                self.tables.append(self._cur_table)

    def handle_data(self, data: str) -> None:
        if self._in_cell and not self._skip:
            self._cur_text.append(data)


def baixar_via_curl(url: str, timeout: int = TIMEOUT_SEG) -> Tuple[Optional[int], str, Dict[str, str], Optional[str]]:
    """Usa curl com telemetria detalhada (DNS, TCP, TLS, TTFB, total, IP remoto)."""
    curl_bin = shutil.which("curl")
    if not curl_bin:
        return None, "", {}, "curl nao encontrado no sistema"

    marker = "\n__GERIR_META__"
    fmt = (
        f"{marker}"
        "http=%{http_code}|dns=%{time_namelookup}|tcp=%{time_connect}|"
        "tls=%{time_appconnect}|ttfb=%{time_starttransfer}|total=%{time_total}|"
        "bytes=%{size_download}|ip=%{remote_ip}|ver=%{http_version}"
    )
    cmd = [
        curl_bin,
        "-sS",
        "-L",
        "--compressed",
        "--connect-timeout", "10",
        "--max-time", str(timeout),
        "-A", UA,
        "-H", f"Accept: {HEADERS['Accept']}",
        "-H", f"Accept-Language: {HEADERS['Accept-Language']}",
        "-H", "Cache-Control: no-cache",
        "-w", fmt,
        url,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout + 8)
    raw = proc.stdout or ""
    meta: Dict[str, str] = {}
    body = raw
    if "__GERIR_META__" in raw:
        body, meta_str = raw.rsplit("__GERIR_META__", 1)
        for part in meta_str.strip().split("|"):
            if "=" in part:
                k, v = part.split("=", 1)
                meta[k] = v

    http_code = int(meta["http"]) if meta.get("http", "").isdigit() and int(meta["http"]) > 0 else None
    if proc.returncode != 0:
        err = (proc.stderr or "").strip() or f"curl exit={proc.returncode}"
        return http_code, body, meta, err
    return http_code, body, meta, None


def baixar_via_urllib(url: str, timeout: int = TIMEOUT_SEG) -> Tuple[Optional[int], str, Dict[str, str], Optional[str]]:
    req = urllib.request.Request(url, headers=dict(HEADERS), method="GET")
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
            body = raw.decode(charset, errors="replace")
            elapsed = round(time.monotonic() - t0, 2)
            return resp.status, body, {"http": str(resp.status), "total": str(elapsed), "bytes": str(len(raw))}, None
    except urllib.error.HTTPError as exc:
        elapsed = round(time.monotonic() - t0, 2)
        return exc.code, "", {"http": str(exc.code), "total": str(elapsed)}, f"HTTPError {exc.code}: {exc.reason}"
    except Exception as exc:
        elapsed = round(time.monotonic() - t0, 2)
        return None, "", {"total": str(elapsed)}, f"{type(exc).__name__}: {exc}"


def baixar_resiliente(url: str) -> Tuple[Optional[int], str, Dict[str, str], str, List[str]]:
    """Tenta curl primeiro; na 2a tentativa cai para urllib caso necessario."""
    historico_erros: List[str] = []
    for tent in range(1, MAX_TENTATIVAS + 1):
        metodo = "curl" if tent == 1 else "urllib"
        if metodo == "curl":
            status, body, meta, erro = baixar_via_curl(url, timeout=TIMEOUT_SEG)
            if erro and "nao encontrado" in erro:
                metodo = "urllib"
                status, body, meta, erro = baixar_via_urllib(url, timeout=TIMEOUT_SEG)
        else:
            status, body, meta, erro = baixar_via_urllib(url, timeout=TIMEOUT_SEG)

        if status == 200 and not erro and body:
            return status, body, meta, metodo, historico_erros

        historico_erros.append(f"t{tent}({metodo}): status={status} meta={meta} erro={erro}")
        if tent < MAX_TENTATIVAS:
            time.sleep(PAUSA_BACKOFF_SEG)

    return None, "", {}, "falhou", historico_erros


def fmt_row(row: List[Dict[str, object]]) -> str:
    partes = []
    for c in row:
        meta = ""
        if c["colspan"] != 1:
            meta += f"cs={c['colspan']}"
        if c["rowspan"] != 1:
            meta += f",rs={c['rowspan']}" if meta else f"rs={c['rowspan']}"
        suf = f"({meta})" if meta else ""
        partes.append(f"{c['text']}{suf}")
    return " | ".join(partes)


def row_cells(row: List[Dict[str, object]]) -> List[str]:
    return [str(c["text"]).strip() for c in row]


def expandir_linhas_rowspan(tbl: List[List[Dict[str, object]]]) -> List[List[str]]:
    grid: List[List[str]] = []
    spans: Dict[int, Tuple[str, int]] = {}
    for row in tbl:
        out: List[str] = []
        col = 0
        idx = 0
        while idx < len(row) or col in spans:
            if col in spans:
                val, rem = spans[col]
                out.append(val)
                if rem <= 1:
                    del spans[col]
                else:
                    spans[col] = (val, rem - 1)
                col += 1
                continue
            cell = row[idx]
            idx += 1
            txt = str(cell["text"]).strip()
            cs = int(cell["colspan"])
            rs = int(cell["rowspan"])
            for _ in range(cs):
                out.append(txt)
                if rs > 1:
                    spans[col] = (txt, rs - 1)
                col += 1
        grid.append(out)
    return grid


def linha_casa(row: List[Dict[str, object]], termos_exatos: List[str], padroes_regex: List[str]) -> bool:
    cells = row_cells(row)
    low_cells = {c.lower() for c in cells}
    if any(t.lower() in low_cells for t in termos_exatos):
        return True
    rt = " | ".join(cells)
    return any(re.search(pat, rt, flags=re.I) for pat in padroes_regex)


def inspecionar_pagina(
    nome: str,
    url: str,
    termos_tabela: List[str],
    termos_exatos: List[str],
    padroes_linha: List[str],
    max_header_rows: int = 3,
    max_match_rows: int = 16,
    mostrar_todas_se_pequena: bool = False,
    contexto_apos_uf: bool = False,
    checar_milho_futuro: bool = False,
) -> Dict[str, object]:
    print(f"\n================ {nome} ================")
    status, body, meta, metodo, erros = baixar_resiliente(url)
    info: Dict[str, object] = {
        "fonte": nome,
        "url": url,
        "http_status": status,
        "metodo": metodo,
        "meta": meta,
        "erros": erros,
        "tabelas": [],
    }
    if status != 200 or not body:
        print(f"FALHA ({metodo}):")
        for e in erros:
            print(f"  - {e}")
        return info

    parser = TableParser()
    parser.feed(body)
    info["bytes"] = len(body.encode("utf-8", errors="ignore"))
    print(f"OK via {metodo} | HTTP={status} | bytes={info['bytes']} | meta={meta} | tabelas={len(parser.tables)}")

    if checar_milho_futuro:
        sem_tags = re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", body, flags=re.I | re.S))
        texto_pagina = re.sub(r"\s+", " ", html.unescape(sem_tags))
        tem_ccm = bool(re.search(r"\bCCM[FGHJKMNQUVXZ]\d{2}\b|\bmilho\b", texto_pagina, flags=re.I))
        print(f"Menciona CCM/Milho no texto da pagina: {tem_ccm}")

    for ti, tbl in enumerate(parser.tables):
        if len(tbl) < 2:
            continue
        joined = " ".join(" | ".join(row_cells(r)) for r in tbl)
        if not any(re.search(p, joined, flags=re.I) for p in termos_tabela):
            continue

        datas = sorted(set(re.findall(r"\b\d{2}/\d{2}/202\d\b", joined)))[:4]
        headers_fmt = [fmt_row(r) for r in tbl[:max_header_rows]]
        matched_fmt: List[str] = []

        if mostrar_todas_se_pequena and len(tbl) <= 22:
            matched_fmt = [f"L{ri}: {fmt_row(r)}" for ri, r in enumerate(tbl)]
        else:
            grid = expandir_linhas_rowspan(tbl)
            incluir_proxima = False
            for ri, r in enumerate(tbl):
                if linha_casa(r, termos_exatos, padroes_linha) or incluir_proxima:
                    matched_fmt.append(f"L{ri} RAW: {fmt_row(r)}")
                    matched_fmt.append(f"L{ri} EXP: {' | '.join(grid[ri])}")
                    incluir_proxima = bool(
                        contexto_apos_uf and any(
                            int(c["rowspan"]) > 1 and str(c["text"]).strip() in ("GO", "SP", "MG", "PR", "MS")
                            for c in r
                        )
                    )
                    if len(matched_fmt) >= max_match_rows * 2:
                        break
                else:
                    incluir_proxima = False

        print(f"\n--- Tabela #{ti} (linhas={len(tbl)}, datas={datas}) ---")
        for hi, h in enumerate(headers_fmt):
            print(f"  HEAD[{hi}]: {h[:320]}")
        for mf in matched_fmt:
            print(f"  {mf[:320]}")

        if len(tbl) > max_header_rows:
            rodape = fmt_row(tbl[-1])
            if re.search(r"fonte|agrural|cepea|b3|ajuste|fechamento", rodape, flags=re.I):
                print(f"  RODAPE: {rodape[:320]}")

        info["tabelas"].append({
            "indice": ti,
            "linhas": len(tbl),
            "datas": datas,
            "headers": headers_fmt,
            "matches": matched_fmt,
        })
    return info


def montar_url_ptax(data_fim: date) -> str:
    ini = (data_fim - timedelta(days=7)).strftime("%m-%d-%Y")
    fim = data_fim.strftime("%m-%d-%Y")
    return (
        "https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/"
        "CotacaoDolarPeriodo(dataInicial=@dataInicial,dataFinalCotacao=@dataFinalCotacao)"
        f"?@dataInicial='{ini}'&@dataFinalCotacao='{fim}'"
        "&$format=json&$orderby=dataHoraCotacao%20desc&$top=2"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Diagnostico v3 Gerir PEC")
    parser.add_argument(
        "--forcar",
        action="store_true",
        default=os.getenv("FORCAR", "false").lower() == "true",
    )
    parser.add_argument("--b3-url", default=os.getenv("B3_TEST_URL", ""))
    parser.add_argument("--saida", default="diagnostico_relatorio.json")
    args = parser.parse_args()

    agora_br = datetime.now(TZ_BR)
    acao, d_ref, _ = avaliar_janela(agora_br.date())
    print("=== DIAGNOSTICO V3 (CURL + RETRY + TABELAS) — GERIR PEC ===")
    print(f"Agora (SP): {agora_br:%Y-%m-%d %H:%M:%S %Z} | Janela D-1: {acao} ({d_ref:%d/%m/%Y})")

    if acao in ("PULAR_FIM_DE_SEMANA", "PULAR_FERIADO") and not args.forcar:
        print("Execucao pulada pelo calendario (use forcar=true para testar).")
        return 0

    relatorio: Dict[str, object] = {
        "executado_em_br": agora_br.isoformat(),
        "acao_calendario": acao,
        "d_ref_esperada": d_ref.isoformat(),
        "fontes": [],
    }
    fontes = relatorio["fontes"]
    assert isinstance(fontes, list)

    # Canario rapido: BCB PTAX (confirma que a internet do runner esta ok)
    print("\n================ bcb_ptax_canario ================")
    st_p, body_p, meta_p, met_p, errs_p = baixar_resiliente(montar_url_ptax(d_ref))
    print(f"Status={st_p} via {met_p} | meta={meta_p} | amostra={body_p[:180].strip()}")
    fontes.append({"fonte": "bcb_ptax_canario", "http_status": st_p, "metodo": met_p, "meta": meta_p, "erros": errs_p})

    alvos_scot = [
        dict(
            nome="scot_boi",
            url="https://www.scotconsultoria.com.br/cotacoes/boi-gordo/",
            termos_tabela=[r"boi gordo", r"goi[âa]nia", r"barretos"],
            termos_exatos=[],
            padroes_linha=[r"goi[âa]nia", r"reg\.\s*sul", r"barretos", r"tri[âa]ngulo"],
            max_header_rows=3,
            max_match_rows=8,
        ),
        dict(
            nome="scot_reposicao",
            url="https://www.scotconsultoria.com.br/cotacoes/reposicao/",
            termos_tabela=[r"195\s*kg", r"desmama"],
            termos_exatos=["MS", "GO", "MG"],
            padroes_linha=[r"mato grosso do sul", r"^goi[áa]s", r"minas gerais", r"195\s*kg", r"desmama"],
            max_header_rows=3,
            max_match_rows=12,
        ),
        dict(
            nome="scot_graos",
            url="https://www.scotconsultoria.com.br/cotacoes/graos/",
            termos_tabela=[r"milho\s*-", r"soja\s*-", r"agrural", r"paranagu[áa]", r"campinas"],
            termos_exatos=["Paranaguá", "Campinas", "Itumbiara", "Rio Verde"],
            padroes_linha=[r"\bparanagu[áa]\b", r"\bcampinas\b", r"\bitumbiara\b", r"(?<!lucas do )\brio verde\b", r"fonte:"],
            max_header_rows=2,
            max_match_rows=12,
            contexto_apos_uf=True,
        ),
        dict(
            nome="scot_futuro",
            url="https://www.scotconsultoria.com.br/cotacoes/mercado-futuro/",
            termos_tabela=[r"mar/27", r"vencimento", r"ajuste", r"fechamento"],
            termos_exatos=[],
            padroes_linha=[r"mar/27", r"\bbgi", r"\bccm"],
            max_header_rows=3,
            max_match_rows=20,
            mostrar_todas_se_pequena=True,
            checar_milho_futuro=True,
        ),
    ]

    falhas_seguidas = 0
    for idx, cfg in enumerate(alvos_scot):
        if idx > 0:
            time.sleep(PAUSA_ENTRE_SCOT_SEG)
        item = inspecionar_pagina(**cfg)
        fontes.append(item)
        if item.get("http_status") == 200:
            falhas_seguidas = 0
        else:
            falhas_seguidas += 1
            if falhas_seguidas >= MAX_URLS_SCOT_FALHA_SEGUIDA:
                print(
                    f"\n[CORTE] {falhas_seguidas} URLs seguidas da Scot falharam — "
                    "abortando demais chamadas para evitar agravar rate-limit/bloqueio de IP."
                )
                break

    if args.b3_url.strip():
        fontes.append(inspecionar_pagina(
            "b3_url_extra",
            args.b3_url.strip(),
            termos_tabela=[r"bgih27", r"ccmh27", r"mar/27", r"ajuste", r"fechamento", r"\bboi\b", r"\bmilho\b"],
            termos_exatos=[],
            padroes_linha=[r"bgih27", r"ccmh27", r"mar/27", r"mar/2027", r"ajuste", r"fechamento"],
            max_header_rows=3,
            max_match_rows=16,
            checar_milho_futuro=True,
        ))

    resumo = [
        "## Diagnostico v3 (curl + retry + tabelas) — Gerir PEC",
        f"- Execucao: `{agora_br:%Y-%m-%d %H:%M:%S %Z}` | D-1 esperado: `{d_ref:%d/%m/%Y}`",
        "",
        "| Fonte | HTTP | Via | Total(s) | Tabelas |",
        "| :--- | :---: | :---: | :---: | :---: |",
    ]
    for f_item in fontes:
        tabs = f_item.get("tabelas") or []
        m = f_item.get("meta") or {}
        resumo.append(
            f"| `{f_item['fonte']}` | {f_item.get('http_status')} | {f_item.get('metodo')} | "
            f"{m.get('total', '-')} | {len(tabs) if 'tabelas' in f_item else '-'} |"
        )
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(resumo) + "\n")

    Path(args.saida).write_text(json.dumps(relatorio, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nRelatorio JSON salvo em: {args.saida}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
