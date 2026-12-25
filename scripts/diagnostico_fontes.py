"""Diagnostico v2 (parser estruturado de tabelas) para Gerir PEC.

Usa apenas biblioteca padrao (html.parser) para listar cabecalhos, datas
e linhas exatas das tabelas de Scot Boi, Reposicao, Graos e Mercado Futuro,
sem gravar nada no historico.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Tuple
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


def baixar(url: str) -> Tuple[int, str]:
    req = urllib.request.Request(url, headers=dict(HEADERS), method="GET")
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEG) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.status, raw.decode(charset, errors="replace")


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


def linha_casa(row: List[Dict[str, object]], termos_exatos: List[str], padroes_regex: List[str]) -> bool:
    cells = row_cells(row)
    low_cells = {c.lower() for c in cells}
    if any(t.lower() in low_cells for t in termos_exatos):
        return True
    rt = " | ".join(cells)
    return any(re.search(pat, rt, flags=re.I) for pat in padroes_regex)


def expandir_linhas_rowspan(tbl: List[List[Dict[str, object]]]) -> List[List[str]]:
    """Expande rowspan/colspan em grade retangular para inspecionar indices reais."""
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
    info: Dict[str, object] = {"fonte": nome, "url": url, "tabelas": []}
    try:
        status, body = baixar(url)
        info["http_status"] = status
        info["bytes"] = len(body.encode("utf-8", errors="ignore"))
        parser = TableParser()
        parser.feed(body)
        print(f"HTTP={status} | bytes={info['bytes']} | total_tabelas={len(parser.tables)}")

        if checar_milho_futuro:
            sem_tags = re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", body, flags=re.I | re.S))
            texto_pagina = re.sub(r"\s+", " ", html.unescape(sem_tags))
            tem_ccm = bool(re.search(r"\bCCM[FGHJKMNQUVXZ]\d{2}\b|\bmilho\b", texto_pagina, flags=re.I))
            print(f"Menciona CCM/Milho no texto da pagina: {tem_ccm}")

        for ti, tbl in enumerate(parser.tables):
            if len(tbl) < 2:
                continue
            joined = " ".join(" | ".join(row_cells(r)) for r in tbl)
            low_joined = joined.lower()
            if not any(re.search(p, low_joined, flags=re.I) for p in termos_tabela):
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
                    casa = linha_casa(r, termos_exatos, padroes_linha)
                    if ri >= 0 and (casa or incluir_proxima):
                        matched_fmt.append(f"L{ri} RAW: {fmt_row(r)}")
                        matched_fmt.append(f"L{ri} EXP: {' | '.join(grid[ri])}")
                        if contexto_apos_uf and any(
                            int(c["rowspan"]) > 1 and str(c["text"]).strip() in ("GO", "SP", "MG", "PR", "MS")
                            for c in r
                        ):
                            incluir_proxima = True
                        else:
                            incluir_proxima = False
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
    except urllib.error.HTTPError as exc:
        info["http_status"] = exc.code
        info["erro"] = f"HTTPError: {exc.reason}"
        print(f"ERRO HTTP {exc.code}: {exc.reason}")
    except Exception as exc:
        info["http_status"] = None
        info["erro"] = f"{type(exc).__name__}: {exc}"
        print(f"ERRO: {info['erro']}")
    return info


def main() -> int:
    parser = argparse.ArgumentParser(description="Diagnostico v2 de tabelas Gerir PEC")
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
    print("=== DIAGNOSTICO V2 (TABELAS HTML) — GERIR PEC ===")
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

    fontes.append(inspecionar_pagina(
        "scot_boi",
        "https://www.scotconsultoria.com.br/cotacoes/boi-gordo/",
        termos_tabela=[r"boi gordo", r"goi[âa]nia", r"barretos"],
        termos_exatos=[],
        padroes_linha=[r"goi[âa]nia", r"reg\.\s*sul", r"barretos", r"tri[âa]ngulo"],
        max_header_rows=3,
        max_match_rows=8,
    ))
    fontes.append(inspecionar_pagina(
        "scot_reposicao",
        "https://www.scotconsultoria.com.br/cotacoes/reposicao/",
        termos_tabela=[r"195\s*kg", r"desmama"],
        termos_exatos=["MS", "GO", "MG"],
        padroes_linha=[r"mato grosso do sul", r"^goi[áa]s", r"minas gerais", r"195\s*kg", r"desmama"],
        max_header_rows=3,
        max_match_rows=12,
    ))
    fontes.append(inspecionar_pagina(
        "scot_graos",
        "https://www.scotconsultoria.com.br/cotacoes/graos/",
        termos_tabela=[r"milho\s*-", r"soja\s*-", r"agrural", r"paranagu[áa]", r"campinas"],
        termos_exatos=["Paranaguá", "Campinas", "Itumbiara", "Rio Verde"],
        padroes_linha=[r"\bparanagu[áa]\b", r"\bcampinas\b", r"\bitumbiara\b", r"(?<!lucas do )\brio verde\b", r"fonte:"],
        max_header_rows=2,
        max_match_rows=12,
        contexto_apos_uf=True,
    ))
    fontes.append(inspecionar_pagina(
        "scot_futuro",
        "https://www.scotconsultoria.com.br/cotacoes/mercado-futuro/",
        termos_tabela=[r"mar/27", r"vencimento", r"ajuste", r"fechamento"],
        termos_exatos=[],
        padroes_linha=[r"mar/27", r"\bbgi", r"\bccm"],
        max_header_rows=3,
        max_match_rows=20,
        mostrar_todas_se_pequena=True,
        checar_milho_futuro=True,
    ))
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
        "## Diagnostico v2 (Tabelas) — Gerir PEC",
        f"- Execucao: `{agora_br:%Y-%m-%d %H:%M:%S %Z}` | D-1 esperado: `{d_ref:%d/%m/%Y}`",
        "",
        "| Fonte | HTTP | Tabelas relevantes |",
        "| :--- | :---: | :---: |",
    ]
    for f_item in fontes:
        tabs = f_item.get("tabelas") or []
        resumo.append(f"| `{f_item['fonte']}` | {f_item.get('http_status')} | {len(tabs)} |")
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(resumo) + "\n")

    Path(args.saida).write_text(json.dumps(relatorio, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nRelatorio JSON salvo em: {args.saida}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
