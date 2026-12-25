"""Calendario de feriados nacionais e dias sem pregao (B3/Scot) para coleta D-1."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Dict, Tuple
from zoneinfo import ZoneInfo


def calcular_pascoa(ano: int) -> date:
    """Algoritmo gregoriano (Meeus/Jones/Butcher) para o Domingo de Pascoa."""
    a = ano % 19
    b = ano // 100
    c = ano % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    mes = (h + ell - 7 * m + 114) // 31
    dia = ((h + ell - 7 * m + 114) % 31) + 1
    return date(ano, mes, dia)


def feriados_nacionais(ano: int) -> Dict[date, str]:
    """Feriados nacionais/bancarios integrais (sem pregao B3, BCB PTAX e Scot)."""
    pascoa = calcular_pascoa(ano)
    return {
        date(ano, 1, 1): "Confraternizacao Universal",
        pascoa - timedelta(days=48): "Carnaval (segunda)",
        pascoa - timedelta(days=47): "Carnaval (terca)",
        pascoa - timedelta(days=2): "Sexta-feira Santa",
        date(ano, 4, 21): "Tiradentes",
        date(ano, 5, 1): "Dia do Trabalho",
        pascoa + timedelta(days=60): "Corpus Christi",
        date(ano, 9, 7): "Independencia do Brasil",
        date(ano, 10, 12): "Nossa Senhora Aparecida",
        date(ano, 11, 2): "Finados",
        date(ano, 11, 15): "Proclamacao da Republica",
        date(ano, 11, 20): "Dia da Consciencia Negra",
        date(ano, 12, 25): "Natal",
    }


def sem_pregao_b3_extra(ano: int) -> Dict[date, str]:
    """Fechamentos de fim de ano (B3/Scot sem pregao; BCB pode ter PTAX reduzida)."""
    return {
        date(ano, 12, 24): "Vespera de Natal (sem pregao B3; checar apenas PTAX)",
        date(ano, 12, 31): "Vespera de Ano-Novo (sem pregao B3; checar apenas PTAX)",
    }


def avaliar_janela(data_coleta: date) -> Tuple[str, date, str]:
    """Avalia a janela matinal (terca a sabado) olhando para o dia anterior (D-1).

    Retorna (acao, d_ref_esperada, motivo):
    - EXECUTAR_COMPLETO: D-1 foi dia util normal -> coleta todas as fontes.
    - SOMENTE_PTAX: D-1 foi 24/12 ou 31/12 -> B3/Scot fechadas; checar apenas PTAX.
    - PULAR_FIM_DE_SEMANA: data_coleta caiu em domingo ou segunda.
    - PULAR_FERIADO: D-1 foi feriado nacional/bancario integral -> abortar sem erro.
    """
    d_ref = data_coleta - timedelta(days=1)

    if data_coleta.weekday() not in (1, 2, 3, 4, 5):
        return ("PULAR_FIM_DE_SEMANA", d_ref, f"Coleta ter-sab; D-1 ({d_ref:%d/%m/%Y}) foi fim de semana.")

    nacionais = feriados_nacionais(d_ref.year)
    if d_ref in nacionais:
        return ("PULAR_FERIADO", d_ref, f"D-1 ({d_ref:%d/%m/%Y}) foi feriado: {nacionais[d_ref]}.")

    extras = sem_pregao_b3_extra(d_ref.year)
    if d_ref in extras:
        return ("SOMENTE_PTAX", d_ref, f"D-1 ({d_ref:%d/%m/%Y}): {extras[d_ref]}.")

    return ("EXECUTAR_COMPLETO", d_ref, f"D-1 ({d_ref:%d/%m/%Y}) foi dia util normal.")


if __name__ == "__main__":
    hoje = datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    acao, d_ref, motivo = avaliar_janela(hoje)
    print(f"data_coleta={hoje} | d_ref_esperada={d_ref} | acao={acao} | {motivo}")
