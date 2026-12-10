"""Data da mídia: EXIF → sidecar Google Takeout → nome do arquivo → mtime.

Fuso fixo America/Recife (UTC-3, sem horário de verão), sem tzdata.
Só EXIF, sidecar e nome são datas confiáveis; mtime vai para 'Sem data'.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

try:  # Pillow é opcional e importado uma única vez.
    from PIL import Image
except ImportError:  # pragma: no cover - depende do ambiente
    Image = None

PILLOW_DISPONIVEL = Image is not None
AVISO_SEM_PILLOW = "Pillow ausente: datas por EXIF desativadas."

TZ = timezone(timedelta(hours=-3), name="America/Recife")

TAG_DATETIME_ORIGINAL = 36867
TAG_DATETIME_DIGITIZED = 36868
TAG_DATETIME = 306
TAG_IFD_EXIF = 0x8769

EXT_RAW = frozenset({".nef", ".arw", ".cr2", ".dng"})
EXT_VIDEO = frozenset({".mp4", ".mov", ".mts", ".m4v", ".avi", ".mkv", ".3gp"})

_EPOCH_SENTINELA = {0, 1, -1}
ANO_MIN, ANO_MAX = 1900, 2100

_NOME_DATA = [
    (re.compile(r"^WP_(\d{4})(\d{2})(\d{2})_\d{3,}$", re.IGNORECASE), "data"),
    (re.compile(r"^WP_(\d{4})(\d{2})(\d{2})_(\d{2})_(\d{2})_(\d{2})", re.IGNORECASE), "hora"),
    (re.compile(r"^IMG_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", re.IGNORECASE), "hora"),
    (re.compile(r"^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})"), "hora"),
]


def _ano_ok(dt: Optional[datetime]) -> Optional[datetime]:
    return dt if dt is not None and ANO_MIN <= dt.year <= ANO_MAX else None


def carregar_sidecar(caminho: str) -> Optional[dict]:
    for sufixo in (".json", ".JSON"):
        alvo = caminho + sufixo
        try:
            if not os.path.isfile(alvo):
                continue
            with open(alvo, "r", encoding="utf-8") as fh:
                dados = json.load(fh)
            return dados if isinstance(dados, dict) else None
        except (OSError, ValueError):
            return None
    return None


def data_do_sidecar(sidecar: Optional[dict]) -> Optional[datetime]:
    if not sidecar:
        return None
    bloco = sidecar.get("photoTakenTime")
    if not isinstance(bloco, dict):
        return None
    try:
        epoch = int(str(bloco.get("timestamp")).strip())
    except (TypeError, ValueError):
        return None
    if epoch in _EPOCH_SENTINELA or epoch < 0:
        return None
    try:
        return _ano_ok(datetime.fromtimestamp(epoch, tz=TZ).replace(tzinfo=None))
    except (OverflowError, OSError, ValueError):
        return None


def _parse_exif_dt(texto) -> Optional[datetime]:
    if not texto:
        return None
    if isinstance(texto, bytes):
        texto = texto.decode("latin-1", "ignore")
    limpo = str(texto).strip().strip("\x00").strip()
    if not limpo or limpo.startswith("0000"):
        return None
    for formato in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d %H:%M"):
        try:
            return _ano_ok(datetime.strptime(limpo[:19], formato))
        except ValueError:
            continue
    return None


def data_do_nome(nome: str) -> Optional[datetime]:
    raiz = os.path.splitext(os.path.basename(nome))[0]
    for padrao, tipo in _NOME_DATA:
        achado = padrao.match(raiz)
        if not achado:
            continue
        g = [int(x) for x in achado.groups()]
        try:
            if tipo == "data":
                return _ano_ok(datetime(g[0], g[1], g[2], 12, 0, 0))
            return _ano_ok(datetime(*g[:6]))
        except ValueError:
            continue
    return None


def data_do_exif(caminho: str) -> tuple[Optional[datetime], Optional[str]]:
    """Devolve (data, erro). Pillow ausente → (None, None)."""
    if Image is None:
        return None, None
    try:
        with Image.open(caminho) as im:
            exif = im.getexif()
            if not exif:
                return None, None
            try:
                sub = exif.get_ifd(TAG_IFD_EXIF) or {}
            except Exception:
                sub = {}
            for tag in (TAG_DATETIME_ORIGINAL, TAG_DATETIME_DIGITIZED):
                dt = _parse_exif_dt(sub.get(tag))
                if dt:
                    return dt, None
            return _parse_exif_dt(exif.get(TAG_DATETIME)), None
    except Exception as exc:  # imagem ilegível não derruba a varredura
        return None, "EXIF: %s" % exc


def extrair(caminho: str, mtime: Optional[float] = None) -> dict:
    """Devolve {data, fonte, confiavel, erro}; data é naive no horário de Recife."""
    nome = os.path.basename(caminho)
    ext = os.path.splitext(nome)[1].lower()
    res = {"data": None, "fonte": None, "confiavel": 0, "erro": None}

    dt = None
    if ext not in EXT_RAW and ext not in EXT_VIDEO:
        dt, res["erro"] = data_do_exif(caminho)
    if dt is not None:
        res.update(data=dt, fonte="exif", confiavel=1)
        return res
    dt = data_do_sidecar(carregar_sidecar(caminho))
    if dt is not None:
        res.update(data=dt, fonte="sidecar", confiavel=1)
        return res
    dt = data_do_nome(nome)
    if dt is not None:
        res.update(data=dt, fonte="nome", confiavel=1)
        return res
    if mtime is None:
        try:
            mtime = os.path.getmtime(caminho)
        except OSError:
            mtime = None
    if mtime is not None:
        try:
            res.update(data=datetime.fromtimestamp(mtime, tz=TZ).replace(tzinfo=None), fonte="mtime", confiavel=0)
        except (OverflowError, OSError, ValueError):
            pass
    return res
