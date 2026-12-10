"""Constantes, classes do canônico, nome livre e formatação em português."""
from __future__ import annotations

import os
import re
import time
from pathlib import Path, PurePosixPath
from typing import Iterable

PASTA_DUPLICATAS = "Duplicatas"
PASTA_LIXEIRA = "Lixeira"
PASTA_ENTRADA = "Entrada"
PASTA_LIXEIRA_REVISAR = "_Lixeira_revisar"
PASTA_STAGING = ".separar_duplicatas_staging"
PASTA_SEM_DATA = "Sem data"

# Pastas que o programa cria e que nunca entram em varredura (primeiro nível).
RESERVADAS_TOPO = frozenset({PASTA_DUPLICATAS, PASTA_LIXEIRA, PASTA_ENTRADA, PASTA_STAGING})

EXTENSOES_PADRAO = (
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".tif", ".tiff", ".bmp",
    ".nef", ".arw", ".cr2", ".dng", ".mp4", ".mov", ".mts",
    ".gif", ".webp", ".m4v", ".avi", ".mkv", ".3gp",
)

NOMES_IGNORADOS = frozenset({
    "Thumbs.db", "System Volume Information", "$RECYCLE.BIN", "$Recycle.Bin", "@eaDir",
})

BUF = 8 * 1024 * 1024
MARGEM_ESPACO = 1.05

CLASSE_CANONICO = "canonico"
CLASSE_REVISAR = "lixeira_revisar"
CLASSE_FORA = "fora_do_padrao"
CLASSE_IGNORAR = "ignorar"


def nome_ignorado(nome: str) -> bool:
    """Nomes iniciados por '.' (inclui .Trash*) e lixo de sistema."""
    return nome.startswith(".") or nome in NOMES_IGNORADOS


def classe_canonica(rel: str) -> str:
    partes = PurePosixPath(rel.replace(os.sep, "/")).parts
    if not partes:
        return CLASSE_IGNORAR
    p0 = partes[0]
    if p0.startswith(".") or p0 in RESERVADAS_TOPO:
        return CLASSE_IGNORAR
    if p0 == PASTA_LIXEIRA_REVISAR:
        return CLASSE_REVISAR
    if p0 == PASTA_SEM_DATA:
        return CLASSE_CANONICO if len(partes) >= 2 else CLASSE_FORA
    if len(partes) >= 4 and re.fullmatch(r"\d{4}", p0):
        if re.fullmatch(r"(0[1-9]|1[0-2])", partes[1]) and re.fullmatch(r"(0[1-9]|[12]\d|3[01])", partes[2]):
            return CLASSE_CANONICO
    return CLASSE_FORA


def pasta_data(meta: dict) -> str:
    """'AAAA/MM/DD' para data confiável; senão 'Sem data'."""
    data = meta.get("data")
    if data is None or int(meta.get("confiavel") or 0) != 1:
        return PASTA_SEM_DATA
    return "%04d/%02d/%02d" % (data.year, data.month, data.day)


def nome_livre(pasta: Path, nome: str, reservados: Iterable[str] = ()) -> Path:
    """Primeiro nome, nome_1, nome_2… que não existe nem está reservado."""
    reservados = set(reservados)
    stem, suf = os.path.splitext(nome)
    i = 0
    while True:
        cand = pasta / (nome if i == 0 else "%s_%d%s" % (stem, i, suf))
        if str(cand) not in reservados and not os.path.lexists(cand):
            return cand
        i += 1


# ---------------------------------------------------------------- formatação

def fmt_bytes(n: float) -> str:
    n = float(n or 0)
    if n < 1000:
        return "%d B" % n
    for un in ("KB", "MB", "GB", "TB", "PB"):
        n /= 1000.0
        if n < 1000 or un == "PB":
            return ("%.1f %s" % (n, un)).replace(".", ",")
    return "%d B" % n  # inalcançável


def fmt_duracao(s: float | None) -> str:
    if s is None:
        return ""
    s = int(max(0, s))
    if s < 60:
        return "%d s" % s
    if s < 3600:
        return "%d min" % (s // 60)
    if s < 86400:
        h, m = s // 3600, (s % 3600) // 60
        return "%d h" % h if not m else "%d h %d min" % (h, m)
    d, h = s // 86400, (s % 86400) // 3600
    return "%d d" % d if not h else "%d d %d h" % (d, h)


def fmt_data(ts: float | None, com_hora: bool = True) -> str:
    if not ts:
        return ""
    return time.strftime("%d/%m/%Y %H:%M:%S" if com_hora else "%d/%m/%Y", time.localtime(ts))
