"""Configuração TOML de um trabalho (leitura com tomllib; escrita mínima)."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from .regras import EXTENSOES_PADRAO


class ErroConfig(Exception):
    pass


@dataclass(frozen=True)
class Volume:
    caminho: Path
    nome: str = ""
    rotulo: str | None = None


@dataclass(frozen=True)
class Config:
    nome: str
    estado: Path
    canonico: Volume
    origens: tuple[Volume, ...]
    reserva: Volume | None = None
    workers: int = 4
    limite_ensaio: int = 0
    extensoes: tuple[str, ...] = EXTENSOES_PADRAO
    exigir_montagem: bool = False
    permitir_disco_do_sistema: bool = False
    arquivo: Path | None = None


_TOPO = {"nome", "estado", "workers", "limite_ensaio", "extensoes", "seguranca",
         "canonico", "origens", "reserva"}
_SEG = {"exigir_montagem", "permitir_disco_do_sistema"}
_VOL = {"caminho", "rotulo", "nome"}


def _caminho(txt: str) -> Path:
    return Path(txt).expanduser().resolve()


def _inteiro(dados: dict, chave: str, padrao: int, minimo: int, maximo: int | None = None) -> int:
    v = dados.get(chave, padrao)
    if isinstance(v, bool) or not isinstance(v, int) or v < minimo or (maximo is not None and v > maximo):
        faixa = "%d–%d" % (minimo, maximo) if maximo is not None else "≥ %d" % minimo
        raise ErroConfig("'%s' deve ser um inteiro (%s)." % (chave, faixa))
    return v


def _bool(dados: dict, chave: str) -> bool:
    v = dados.get(chave, False)
    if not isinstance(v, bool):
        raise ErroConfig("'%s' deve ser verdadeiro ou falso." % chave)
    return v


def _volume(bloco, secao: str) -> Volume:
    if not isinstance(bloco, dict):
        raise ErroConfig("A seção [%s] é inválida." % secao)
    extra = set(bloco) - _VOL
    if extra:
        raise ErroConfig("Chave desconhecida em [%s]: %s." % (secao, ", ".join(sorted(extra))))
    cam = bloco.get("caminho")
    if not isinstance(cam, str) or not cam.strip():
        raise ErroConfig("A seção [%s] exige 'caminho'." % secao)
    rot = bloco.get("rotulo")
    nome = bloco.get("nome", "")
    if rot is not None and not isinstance(rot, str):
        raise ErroConfig("'rotulo' em [%s] deve ser texto." % secao)
    if not isinstance(nome, str):
        raise ErroConfig("'nome' em [%s] deve ser texto." % secao)
    return Volume(_caminho(cam), nome, rot or None)


def de_dicionario(dados: dict, arquivo: Path | None = None) -> Config:
    extra = set(dados) - _TOPO
    if extra:
        raise ErroConfig("Chave desconhecida: %s." % ", ".join(sorted(extra)))
    nome = dados.get("nome")
    if not isinstance(nome, str) or not 1 <= len(nome) <= 80:
        raise ErroConfig("'nome' é obrigatório (1 a 80 caracteres).")
    estado = dados.get("estado")
    if not isinstance(estado, str) or not estado.strip():
        raise ErroConfig("'estado' é obrigatório.")
    seg = dados.get("seguranca", {})
    if not isinstance(seg, dict):
        raise ErroConfig("A seção [seguranca] é inválida.")
    extra = set(seg) - _SEG
    if extra:
        raise ErroConfig("Chave desconhecida em [seguranca]: %s." % ", ".join(sorted(extra)))
    exts = dados.get("extensoes", list(EXTENSOES_PADRAO))
    if (not isinstance(exts, list) or not exts
            or any(not isinstance(e, str) or not e.startswith(".") or e != e.lower() for e in exts)):
        raise ErroConfig("'extensoes' deve ser lista de textos minúsculos iniciados por ponto.")
    if "canonico" not in dados:
        raise ErroConfig("A seção [canonico] é obrigatória.")
    origens_b = dados.get("origens")
    if not isinstance(origens_b, list) or not origens_b:
        raise ErroConfig("Declare ao menos uma [[origens]].")
    return Config(
        nome=nome,
        estado=_caminho(estado),
        canonico=_volume(dados["canonico"], "canonico"),
        origens=tuple(_volume(b, "origens") for b in origens_b),
        reserva=_volume(dados["reserva"], "reserva") if "reserva" in dados else None,
        workers=_inteiro(dados, "workers", 4, 1, 32),
        limite_ensaio=_inteiro(dados, "limite_ensaio", 0, 0),
        extensoes=tuple(exts),
        exigir_montagem=_bool(seg, "exigir_montagem"),
        permitir_disco_do_sistema=_bool(seg, "permitir_disco_do_sistema"),
        arquivo=arquivo,
    )


def carregar(arquivo: str | Path) -> Config:
    arquivo = Path(arquivo)
    try:
        with open(arquivo, "rb") as fh:
            dados = tomllib.load(fh)
    except OSError as exc:
        raise ErroConfig("Não foi possível ler %s: %s." % (arquivo, exc.strerror or exc))
    except tomllib.TOMLDecodeError as exc:
        raise ErroConfig("TOML inválido em %s: %s." % (arquivo, exc))
    return de_dicionario(dados, arquivo.resolve())


# --------------------------------------------------------------- escritor

def _str_toml(s: str) -> str:
    saida = ['"']
    for ch in s:
        o = ord(ch)
        if ch == "\\":
            saida.append("\\\\")
        elif ch == '"':
            saida.append('\\"')
        elif ch == "\n":
            saida.append("\\n")
        elif ch == "\t":
            saida.append("\\t")
        elif ch == "\r":
            saida.append("\\r")
        elif o < 0x20 or o == 0x7F:
            saida.append("\\u%04x" % o)
        else:
            saida.append(ch)
    saida.append('"')
    return "".join(saida)


def _valor(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, (str, Path)):
        return _str_toml(str(v))
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_valor(x) for x in v) + "]"
    raise TypeError("Tipo não suportado no TOML: %r" % type(v))


def gerar_toml(dados: dict) -> str:
    """Escritor mínimo: escalares, listas de escalares, tabelas e [[arrays]] de tabelas."""
    linhas: list[str] = []
    tabelas: list[tuple[str, object]] = []
    for k, v in dados.items():
        if v is None:
            continue
        if isinstance(v, dict) or (isinstance(v, (list, tuple)) and v and all(isinstance(x, dict) for x in v)):
            tabelas.append((k, v))
        else:
            linhas.append("%s = %s" % (k, _valor(v)))
    for k, v in tabelas:
        for bloco in (v if isinstance(v, (list, tuple)) else [v]):
            linhas.append("")
            linhas.append("[[%s]]" % k if isinstance(v, (list, tuple)) else "[%s]" % k)
            for kk, vv in bloco.items():
                if vv is not None:
                    linhas.append("%s = %s" % (kk, _valor(vv)))
    return "\n".join(linhas) + "\n"


def escrever(arquivo: Path, dados: dict) -> None:
    arquivo.write_text(gerar_toml(dados), encoding="utf-8")
