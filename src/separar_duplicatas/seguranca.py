"""Recusas de disco de sistema, papéis de volume e estado fora da mídia."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from .config import Config
from .regras import MARGEM_ESPACO

PROIBIDAS = ("/", "/boot", "/boot/efi", "/home")
_MARCAS_WINDOWS = {"windows", "program files", "pagefile.sys", "hiberfil.sys"}


class ErroSeguranca(Exception):
    pass


def _dev(caminho: Path) -> int:
    """st_dev do caminho ou do ancestral existente mais próximo."""
    p = Path(caminho)
    while True:
        try:
            return os.stat(p).st_dev
        except OSError:
            if p.parent == p:
                raise
            p = p.parent


def info_montagem(caminho: Path) -> dict:
    """{'dispositivo','ponto','rotulo'} via findmnt; vazio se indisponível."""
    try:
        out = subprocess.run(
            ["findmnt", "-J", "-o", "SOURCE,TARGET,LABEL", "-T", str(caminho)],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout
        fs = json.loads(out)["filesystems"][0]
        return {"dispositivo": fs.get("source") or "", "ponto": fs.get("target") or "",
                "rotulo": fs.get("label") or ""}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError):
        return {}


def _norm_rotulo(s: str) -> str:
    return " ".join(s.split()).casefold()


def validar_raiz(caminho, *, rotulo: str | None = None, exigir_montagem: bool = False,
                 permitir_disco_do_sistema: bool = False) -> Path:
    """Devolve o caminho resolvido ou levanta ErroSeguranca."""
    p = Path(caminho).expanduser().resolve()
    for proib in PROIBIDAS:
        alvo = Path(proib).resolve()
        if p == alvo or p in alvo.parents:
            raise ErroSeguranca("Caminho recusado (disco ou pasta do sistema): %s." % p)
    if not p.is_dir():
        raise ErroSeguranca("O caminho não existe ou não é um diretório: %s." % p)
    try:
        nomes = {n.lower() for n in os.listdir(p)}
    except OSError as exc:
        raise ErroSeguranca("Não foi possível ler %s: %s." % (p, exc.strerror or exc))
    if len(nomes & _MARCAS_WINDOWS) >= 2:
        raise ErroSeguranca("O volume parece um disco do Windows: %s." % p)
    if not permitir_disco_do_sistema and os.stat(p).st_dev == os.stat("/").st_dev:
        raise ErroSeguranca("O volume está no mesmo dispositivo do sistema (/): %s." % p)
    if exigir_montagem and not (os.path.ismount(p) or os.path.ismount(p.parent)):
        raise ErroSeguranca("O volume não é um ponto de montagem: %s." % p)
    if rotulo:
        atual = info_montagem(p).get("rotulo", "")
        if _norm_rotulo(atual) != _norm_rotulo(rotulo):
            raise ErroSeguranca("O rótulo do volume %s é '%s', esperado '%s'." % (p, atual, rotulo))
    return p


def validar_papeis(volumes: list[tuple[str, Path]]) -> None:
    """volumes: [(papel, caminho)]. Raízes iguais ou aninhadas são bloqueio."""
    res = [(papel, Path(c).resolve()) for papel, c in volumes]
    for i, (pa, a) in enumerate(res):
        for pb, b in res[i + 1:]:
            if a == b or a in b.parents or b in a.parents:
                raise ErroSeguranca("Os volumes %s (%s) e %s (%s) são iguais ou aninhados." % (pa, a, pb, b))


def validar_estado(estado, raizes: list[Path]) -> Path:
    e = Path(estado).expanduser().resolve()
    devs_vol = []
    for r in raizes:
        r = Path(r).resolve()
        if e == r or r in e.parents:
            raise ErroSeguranca("O diretório de estado não pode ficar dentro de um volume: %s." % e)
        devs_vol.append(_dev(r))
    dev_raiz = os.stat("/").st_dev
    dev_e = _dev(e)
    if any(d != dev_raiz and d == dev_e for d in devs_vol):
        raise ErroSeguranca("O diretório de estado está no mesmo dispositivo de um volume de mídia: %s." % e)
    return e


def raizes_da_config(cfg: Config) -> list[tuple[str, Path]]:
    r = [("canônico", cfg.canonico.caminho)]
    r += [("origem", o.caminho) for o in cfg.origens]
    if cfg.reserva:
        r.append(("reserva", cfg.reserva.caminho))
    return r


def bloqueios_volumes(cfg: Config) -> list[str]:
    out: list[str] = []
    vols = [cfg.canonico] + list(cfg.origens) + ([cfg.reserva] if cfg.reserva else [])
    for v in vols:
        try:
            validar_raiz(v.caminho, rotulo=v.rotulo, exigir_montagem=cfg.exigir_montagem,
                         permitir_disco_do_sistema=cfg.permitir_disco_do_sistema)
        except ErroSeguranca as exc:
            out.append(str(exc))
    try:
        validar_papeis(raizes_da_config(cfg))
    except ErroSeguranca as exc:
        out.append(str(exc))
    return out


def bloqueios_estado(cfg: Config) -> list[str]:
    try:
        validar_estado(cfg.estado, [c for _, c in raizes_da_config(cfg)])
    except (ErroSeguranca, OSError) as exc:
        return [str(exc)]
    return []


def espaco_livre(caminho) -> int:
    st = os.statvfs(caminho)
    return st.f_bavail * st.f_frsize


def espaco_suficiente(livre: int, bytes_a_copiar: int) -> bool:
    return livre >= bytes_a_copiar * MARGEM_ESPACO
