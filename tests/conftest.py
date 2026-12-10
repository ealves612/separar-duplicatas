import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from separar_duplicatas import config as cfgmod  # noqa: E402
from separar_duplicatas import motor  # noqa: E402


class Cenario:
    def __init__(self, base: Path, reserva: bool = False):
        self.base = base
        self.canon = base / "vol" / "canonico"
        self.orig = base / "vol" / "origem"
        self.reserva = base / "vol" / "reserva"
        self.estado = base / "estado"
        for p in (self.canon, self.orig):
            p.mkdir(parents=True)
        if reserva:
            self.reserva.mkdir(parents=True)
        self.com_reserva = reserva

    def cfg(self, **extra):
        dados = {"nome": "Teste", "estado": str(self.estado),
                 "seguranca": {"permitir_disco_do_sistema": True},
                 "canonico": {"caminho": str(self.canon)},
                 "origens": [{"caminho": str(self.orig)}]}
        if self.com_reserva:
            dados["reserva"] = {"caminho": str(self.reserva)}
        dados.update(extra)
        arq = self.base / "trabalho.toml"
        cfgmod.escrever(arq, dados)
        return cfgmod.carregar(arq)

    def executar(self, fase="tudo", aplicar=True, **kw):
        saida = []
        kw.setdefault("saida", saida.append)
        return motor.executar(self.cfg(), fase=fase, aplicar=aplicar, **kw)

    def banco(self):
        import sqlite3
        return sqlite3.connect(str(self.estado / "estado.sqlite"))


def escrever(caminho: Path, conteudo: bytes, mtime: float = 1_500_000_000.0):
    caminho.parent.mkdir(parents=True, exist_ok=True)
    caminho.write_bytes(conteudo)
    os.utime(caminho, (mtime, mtime))
    return caminho


def arvore(raiz: Path):
    saida = []
    for d, ds, fs in os.walk(raiz):
        for n in ds:
            saida.append(("d", os.path.relpath(os.path.join(d, n), raiz)))
        for n in fs:
            st = os.stat(os.path.join(d, n))
            saida.append(("f", os.path.relpath(os.path.join(d, n), raiz), st.st_size, st.st_mtime_ns))
    return sorted(saida)


@pytest.fixture
def cen(tmp_path):
    return Cenario(tmp_path)


@pytest.fixture
def cen_reserva(tmp_path):
    return Cenario(tmp_path, reserva=True)
