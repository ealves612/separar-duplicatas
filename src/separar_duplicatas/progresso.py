"""Progresso: janela móvel de 30 s e gravação atômica de progresso.json (≤ 2 s)."""
from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from pathlib import Path

from .regras import fmt_bytes, fmt_data, fmt_duracao  # noqa: F401  (reexportados)

JANELA_S = 30.0
INTERVALO_GRAVACAO_S = 2.0
CHAVES_CONTAGEM = ("para_canonico", "lixeira", "duplicatas", "extras", "erros", "pulados")


def estimar(amostras, agora: float, restante_bytes: float, restante_un: float):
    """amostras: [(t, un, bytes)] acumulados. Devolve (mb_s, un_s, eta_s|None)."""
    validas = [a for a in amostras if agora - a[0] <= JANELA_S]
    if len(validas) < 2:
        return 0.0, 0.0, None
    t0, u0, b0 = validas[0]
    t1, u1, b1 = validas[-1]
    dt = t1 - t0
    if dt <= 0:
        return 0.0, 0.0, None
    un_s = (u1 - u0) / dt
    bps = (b1 - b0) / dt
    eta = None
    if bps > 0 and restante_bytes > 0:
        eta = restante_bytes / bps
    elif un_s > 0 and restante_un > 0:
        eta = restante_un / un_s
    elif restante_bytes <= 0 and restante_un <= 0:
        eta = 0.0
    return bps / 1_000_000.0, un_s, eta


class Progresso:
    def __init__(self, caminho: Path | None, modo: str = "simular", parar: threading.Event | None = None):
        self.caminho = Path(caminho) if caminho else None
        self.modo = modo
        self.parar = parar
        self._lock = threading.RLock()
        self.fase = None
        self.etapa_txt = ""
        self.volume = ""
        self.ultimo = ""
        self.feitos_un = self.total_un = self.feitos_bytes = self.total_bytes = 0
        self.contagens = {k: 0 for k in CHAVES_CONTAGEM}
        self.bytes_cont: dict[str, int] = {}
        self.notas: list[str] = []
        self.codigo_saida = None
        self._amostras: deque = deque()
        self._t_amostra = 0.0
        self._t_gravacao = 0.0

    def etapa(self, fase: str | None, texto: str, volume: str = "", total_un: int = 0, total_bytes: int = 0) -> None:
        with self._lock:
            self.fase, self.etapa_txt, self.volume = fase, texto, volume
            self.feitos_un = self.feitos_bytes = 0
            self.total_un, self.total_bytes = total_un, total_bytes
            self._amostras.clear()
            self.ultimo = ""
        self.gravar(forcar=True)

    def avancar(self, un: int = 1, bytes_: int = 0, ultimo: str | None = None) -> None:
        with self._lock:
            self.feitos_un += un
            self.feitos_bytes += bytes_
            if ultimo is not None:
                self.ultimo = ultimo
            agora = time.monotonic()
            if agora - self._t_amostra >= 0.5:
                self._amostras.append((agora, self.feitos_un, self.feitos_bytes))
                self._t_amostra = agora
                while self._amostras and agora - self._amostras[0][0] > JANELA_S:
                    self._amostras.popleft()
        self.gravar()

    def contar(self, chave: str, n: int = 1, bytes_: int = 0) -> None:
        with self._lock:
            self.contagens[chave] = self.contagens.get(chave, 0) + n
            if bytes_:
                self.bytes_cont[chave] = self.bytes_cont.get(chave, 0) + bytes_

    def nota(self, texto: str) -> None:
        with self._lock:
            if texto not in self.notas:
                self.notas.append(texto)

    def _dados(self) -> dict:
        agora = time.monotonic()
        rest_b = max(0, self.total_bytes - self.feitos_bytes)
        rest_u = max(0, self.total_un - self.feitos_un)
        mb_s, un_s, eta = estimar(list(self._amostras), agora, rest_b, rest_u)
        if self.total_bytes > 0:
            pct = 100.0 * self.feitos_bytes / self.total_bytes
        elif self.total_un > 0:
            pct = 100.0 * self.feitos_un / self.total_un
        else:
            pct = 0.0
        ts = time.time()
        return {
            "fase": self.fase, "etapa": self.etapa_txt, "volume": self.volume, "ultimo": self.ultimo,
            "feitos_un": self.feitos_un, "total_un": self.total_un,
            "feitos_bytes": self.feitos_bytes, "total_bytes": self.total_bytes,
            "pct": round(min(pct, 100.0), 2), "mb_s": round(mb_s, 2), "un_s": round(un_s, 2),
            "eta_s": None if eta is None else int(eta), "eta": fmt_duracao(eta),
            "contagens": dict(self.contagens),
            "bytes": {k: fmt_bytes(v) for k, v in self.bytes_cont.items()},
            "notas": list(self.notas), "codigo_saida": self.codigo_saida,
            "modo": self.modo, "pid": os.getpid(),
            "parando": bool(self.parar is not None and self.parar.is_set()),
            "atualizado": fmt_data(ts), "atualizado_ts": ts,
        }

    def gravar(self, forcar: bool = False) -> None:
        if self.caminho is None:
            return
        with self._lock:
            agora = time.monotonic()
            if not forcar and agora - self._t_gravacao < INTERVALO_GRAVACAO_S:
                return
            self._t_gravacao = agora
            dados = self._dados()
            tmp = self.caminho.with_name(self.caminho.name + ".tmp")
            try:
                tmp.write_text(json.dumps(dados, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, self.caminho)
            except OSError:
                pass

    def finalizar(self, codigo: int) -> None:
        with self._lock:
            self.codigo_saida = codigo
            self.etapa_txt = "concluído" if codigo in (0, 1) else self.etapa_txt
        self.gravar(forcar=True)
