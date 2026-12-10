"""Estado em SQLite (WAL). SQL de cache só por mapa fechado."""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

VERSAO_ESQUEMA = 1
LOTE_ITENS = 500
LOTE_SEGUNDOS = 5.0

ESQUEMA = """
CREATE TABLE IF NOT EXISTS feito(
  fase TEXT NOT NULL CHECK (fase IN ('origem','extras','reserva')),
  origem TEXT NOT NULL, volume TEXT NOT NULL, bytes INTEGER NOT NULL, sha TEXT,
  acao TEXT NOT NULL, destino TEXT NOT NULL DEFAULT '', erro TEXT NOT NULL DEFAULT '',
  ts REAL NOT NULL, PRIMARY KEY (fase, origem));
CREATE TABLE IF NOT EXISTS sha_cache(
  caminho TEXT PRIMARY KEY, bytes INTEGER NOT NULL, mtime REAL NOT NULL, sha TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_cache_sha ON sha_cache(sha);
CREATE TABLE IF NOT EXISTS dest_arq(
  rel TEXT PRIMARY KEY, bytes INTEGER NOT NULL, mtime REAL NOT NULL, sha TEXT NOT NULL,
  classe TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_dest_sha ON dest_arq(sha);
CREATE TABLE IF NOT EXISTS catalogo(
  sha TEXT PRIMARY KEY, bytes INTEGER NOT NULL, rel TEXT NOT NULL, mtime REAL NOT NULL,
  copias INTEGER NOT NULL);
"""

# Mapa fechado: tabela -> (SELECT, UPSERT). Nenhum identificador SQL vem de fora.
SQL_CACHE = {
    "sha_cache": (
        "SELECT bytes, mtime, sha FROM sha_cache WHERE caminho = ?",
        "INSERT INTO sha_cache(caminho, bytes, mtime, sha) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(caminho) DO UPDATE SET bytes = excluded.bytes, mtime = excluded.mtime, sha = excluded.sha",
    ),
    "dest_arq": (
        "SELECT bytes, mtime, sha, classe FROM dest_arq WHERE rel = ?",
        "INSERT INTO dest_arq(rel, bytes, mtime, sha, classe) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(rel) DO UPDATE SET bytes = excluded.bytes, mtime = excluded.mtime, "
        "sha = excluded.sha, classe = excluded.classe",
    ),
}

ACOES_SUCESSO = {"copiado_canonico", "na_lixeira", "na_duplicata", "copiado_reserva", "removido_canonico"}
ACOES_COM_ERRO = {"erro", "lixeira_pendente"}


class ErroEsquema(Exception):
    pass


def sql_cache(tabela: str) -> tuple[str, str]:
    try:
        return SQL_CACHE[tabela]
    except (KeyError, TypeError):
        raise ValueError("Tabela de cache desconhecida: %r." % (tabela,)) from None


def _ro_uri(arquivo: Path) -> str:
    return "%s?mode=ro" % Path(arquivo).resolve().as_uri()


class Estado:
    def __init__(self, diretorio: Path):
        self.arquivo = Path(diretorio) / "estado.sqlite"
        self._lock = threading.RLock()
        self.con = sqlite3.connect(str(self.arquivo), timeout=120, check_same_thread=False)
        try:
            self.con.execute("PRAGMA busy_timeout=120000")
            self.con.execute("PRAGMA journal_mode=WAL")
            versao = self.con.execute("PRAGMA user_version").fetchone()[0]
            if versao not in (0, VERSAO_ESQUEMA):
                raise ErroEsquema("Estado criado por outra versão do esquema.")
            if versao == 0:
                self.con.executescript(ESQUEMA)
                self.con.execute("PRAGMA user_version = %d" % VERSAO_ESQUEMA)
                self.con.commit()
        except BaseException:
            self.con.close()
            raise
        self._pend = 0
        self._ultimo = time.monotonic()

    # ------------------------------------------------------------ commits
    def _lote(self) -> None:
        self._pend += 1
        if self._pend >= LOTE_ITENS or time.monotonic() - self._ultimo >= LOTE_SEGUNDOS:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            self.con.commit()
            self._pend = 0
            self._ultimo = time.monotonic()

    def fechar(self) -> None:
        with self._lock:
            self.con.commit()
            self.con.close()

    # -------------------------------------------------------------- cache
    def cache_obter(self, tabela: str, chave: str):
        sel, _ = sql_cache(tabela)
        with self._lock:
            return self.con.execute(sel, (chave,)).fetchone()

    def cache_gravar(self, tabela: str, *valores) -> None:
        _, ups = sql_cache(tabela)
        with self._lock:
            self.con.execute(ups, valores)
            self._lote()

    def dest_rels(self) -> list[str]:
        with self._lock:
            return [r[0] for r in self.con.execute("SELECT rel FROM dest_arq")]

    def dest_remover(self, rel: str) -> None:
        with self._lock:
            self.con.execute("DELETE FROM dest_arq WHERE rel = ?", (rel,))
            self._lote()

    # ----------------------------------------------------------- catálogo
    def catalogo_regravar(self, linhas) -> None:
        with self._lock:
            self.con.execute("DELETE FROM catalogo")
            self.con.executemany("INSERT INTO catalogo(sha, bytes, rel, mtime, copias) VALUES (?, ?, ?, ?, ?)", linhas)
            self.flush()

    def catalogo_gravar(self, sha: str, bytes_: int, rel: str, mtime: float, copias: int) -> None:
        with self._lock:
            self.con.execute(
                "INSERT INTO catalogo(sha, bytes, rel, mtime, copias) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(sha) DO UPDATE SET bytes = excluded.bytes, rel = excluded.rel, "
                "mtime = excluded.mtime, copias = excluded.copias",
                (sha, bytes_, rel, mtime, copias))
            self._lote()

    def catalogo_remover(self, sha: str) -> None:
        with self._lock:
            self.con.execute("DELETE FROM catalogo WHERE sha = ?", (sha,))
            self._lote()

    # -------------------------------------------------------------- feito
    def feito_obter(self, fase: str, origem: str) -> dict | None:
        with self._lock:
            r = self.con.execute(
                "SELECT bytes, sha, acao, destino, erro, ts, volume FROM feito WHERE fase = ? AND origem = ?",
                (fase, origem)).fetchone()
        if r is None:
            return None
        return dict(zip(("bytes", "sha", "acao", "destino", "erro", "ts", "volume"), r))

    def feito_gravar(self, fase: str, origem: str, volume: str, bytes_: int, sha: str | None,
                     acao: str, destino: str = "", erro: str = "") -> None:
        """Commit imediato por item (passo irreversível)."""
        if acao in ACOES_SUCESSO and erro:
            raise ValueError("Ação de sucesso '%s' não pode ter erro." % acao)
        if acao in ACOES_COM_ERRO and not erro:
            erro = "Motivo não informado."
        with self._lock:
            self.con.execute(
                "INSERT INTO feito(fase, origem, volume, bytes, sha, acao, destino, erro, ts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(fase, origem) DO UPDATE SET "
                "volume = excluded.volume, bytes = excluded.bytes, sha = excluded.sha, acao = excluded.acao, "
                "destino = excluded.destino, erro = excluded.erro, ts = excluded.ts",
                (fase, origem, volume, bytes_, sha, acao, destino, erro, time.time()))
            self.flush()

    def feito_contar(self) -> dict[str, int]:
        with self._lock:
            return dict(self.con.execute("SELECT acao, COUNT(*) FROM feito GROUP BY acao").fetchall())


def abrir_somente_leitura(diretorio: Path):
    """Conexão ?mode=ro para o painel; None se o estado ainda não existe."""
    arq = Path(diretorio) / "estado.sqlite"
    if not arq.exists():
        return None
    try:
        return sqlite3.connect(_ro_uri(arq), uri=True, timeout=5)
    except sqlite3.Error:
        return None
