"""Motor: varredura, índice canônico, fases origem/extras/reserva e inventário."""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import stat as _stat
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path

from . import metadata, regras, seguranca
from .config import Config, Volume
from .estado import Estado, ErroEsquema
from .progresso import Progresso
from .regras import (BUF, CLASSE_CANONICO, CLASSE_IGNORAR, CLASSE_REVISAR, PASTA_DUPLICATAS, PASTA_ENTRADA,
                     PASTA_LIXEIRA, PASTA_STAGING, RESERVADAS_TOPO, fmt_bytes, nome_livre, nome_ignorado)

FASES = ("inventario", "origem", "extras", "reserva", "tudo")
CONTADORES: Counter = Counter()  # varreduras_canonico, hash_canonico, hash_origem, copias…
MSG_SEM_RESERVA = "Reserva não configurada neste trabalho."
NOTA_SEM_RESERVA = "Reserva não configurada: fases extras e reserva não executadas."
ACOES_PRESERVADAS = frozenset({"copiado_canonico", "lixeira_pendente", "copiado_reserva", "na_lixeira",
                               "na_duplicata", "removido_canonico"})
NOTA_PLANO_RESERVA ="O plano da fase reserva é calculado sobre o estado atual e não antecipa o efeito de extras."
LIMITE_ITENS_PLANO = 2000


class Parada(Exception):
    """Sinal de parada segura (SIGINT/SIGTERM)."""


class ParadaEspaco(Exception):
    pass


class ErroIndice(Exception):
    pass


class ErroTrava(Exception):
    pass


class ErroItem(Exception):
    pass


@dataclass
class Item:
    caminho: str
    rel: str
    size: int
    mtime: float
    mtime_ns: int
    atime_ns: int
    sha: str | None = None


# ------------------------------------------------------------------ varredura

def _dev_do_entry(entry: os.DirEntry) -> int:
    return entry.stat(follow_symlinks=False).st_dev


def varrer(raiz: Path, extensoes, dev: int | None = None, incluir_nao_midia: bool = False):
    """Gera (caminho, rel, stat, eh_midia). Sem symlink, sem outro st_dev, sem pastas reservadas/ocultas."""
    raiz = Path(raiz)
    if dev is None:
        dev = os.stat(raiz).st_dev
    pilha = [(str(raiz), "")]
    while pilha:
        atual, prefixo = pilha.pop()
        try:
            with os.scandir(atual) as it:
                entradas = list(it)
        except OSError:
            continue
        for e in entradas:
            nome = e.name
            if nome_ignorado(nome) or (not prefixo and nome in RESERVADAS_TOPO):
                continue
            try:
                if e.is_symlink():
                    continue
                if _dev_do_entry(e) != dev:
                    continue
                rel = prefixo + nome
                if e.is_dir(follow_symlinks=False):
                    pilha.append((e.path, rel + "/"))
                elif e.is_file(follow_symlinks=False):
                    st = e.stat(follow_symlinks=False)
                    midia = os.path.splitext(nome)[1].lower() in extensoes
                    if midia or incluir_nao_midia:
                        yield e.path, rel, st, midia
            except OSError:
                continue


def sha256_arquivo(caminho, parar: threading.Event | None = None) -> str:
    h = hashlib.sha256()
    with open(caminho, "rb") as fh:
        while True:
            if parar is not None and parar.is_set():
                raise Parada()
            bloco = fh.read(BUF)
            if not bloco:
                break
            h.update(bloco)
    return h.hexdigest()


def limpar_pastas_vazias(raiz: Path) -> int:
    """Remove pastas vazias de baixo para cima (só origem/reserva). Nunca toca na raiz,
    nem em Duplicatas/Lixeira/Entrada/staging, nem em nomes iniciados por '.'."""
    raiz = Path(raiz)
    removidas = 0

    def descer(pasta: Path, topo: bool) -> bool:
        """True se a pasta ficou vazia."""
        vazia = True
        try:
            filhos = list(os.scandir(pasta))
        except OSError:
            return False
        for e in filhos:
            if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                vazia = False
                continue
            if e.name.startswith(".") or (topo and e.name in RESERVADAS_TOPO):
                vazia = False
                continue
            if descer(Path(e.path), False):
                try:
                    os.rmdir(e.path)
                    nonlocal removidas
                    removidas += 1
                except OSError:
                    vazia = False
            else:
                vazia = False
        return vazia

    descer(raiz, True)
    return removidas


# ------------------------------------------------------------ índice canônico

class Indice:
    def __init__(self):
        self.por_rel: dict[str, tuple[int, float, str, str]] = {}  # rel -> (bytes, mtime, sha, classe)
        self.por_sha: dict[str, set[str]] = {}
        self.trava = threading.RLock()

    def adicionar(self, rel, bytes_, mtime, sha, classe):
        with self.trava:
            self.por_rel[rel] = (bytes_, mtime, sha, classe)
            self.por_sha.setdefault(sha, set()).add(rel)

    def remover(self, rel):
        with self.trava:
            ent = self.por_rel.pop(rel, None)
            if ent:
                s = self.por_sha.get(ent[2])
                if s:
                    s.discard(rel)
                    if not s:
                        del self.por_sha[ent[2]]

    def canonicos(self, sha: str) -> list[str]:
        with self.trava:
            return sorted(r for r in self.por_sha.get(sha, ()) if self.por_rel[r][3] == CLASSE_CANONICO)

    def tem_canonico(self, sha: str) -> bool:
        return bool(self.canonicos(sha))

    def linhas_catalogo(self):
        for sha in list(self.por_sha):
            c = self.canonicos(sha)
            if c:
                b, m, _, _ = self.por_rel[c[0]]
                yield (sha, b, c[0], m, len(c))


def _paralelo(itens, fn, workers: int, parar: threading.Event):
    """Gera (item, resultado, exceção) com janela deslizante. Para de submeter ao ver 'parar'."""
    it = iter(itens)
    vivos: dict = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        def encher():
            while len(vivos) < workers * 2 and not parar.is_set():
                try:
                    item = next(it)
                except StopIteration:
                    return
                vivos[ex.submit(fn, item)] = item
        encher()
        while vivos:
            feitos, _ = wait(list(vivos), return_when=FIRST_COMPLETED)
            for f in feitos:
                item = vivos.pop(f)
                try:
                    yield item, f.result(), None
                except Exception as exc:  # noqa: BLE001
                    yield item, None, exc
            encher()


def _item_de(caminho: str, rel: str, st) -> Item:
    return Item(caminho, rel, st.st_size, st.st_mtime, st.st_mtime_ns, st.st_atime_ns)


def indexar_canonico(raiz: Path, extensoes, estado: Estado, workers: int,
                     parar: threading.Event, prog: Progresso) -> Indice:
    """Varre o canônico uma única vez. Reaproveita dest_arq quando bytes e mtime conferem."""
    CONTADORES["varreduras_canonico"] += 1
    raiz = Path(raiz)
    prog.etapa("indice", "indexando o canônico", str(raiz))
    arquivos = []
    for caminho, rel, st, _ in varrer(raiz, extensoes):
        classe = regras.classe_canonica(rel)
        if classe != CLASSE_IGNORAR:
            arquivos.append((_item_de(caminho, rel, st), classe))
    prog.etapa("indice", "indexando o canônico", str(raiz), len(arquivos), sum(a.size for a, _ in arquivos))
    idx = Indice()
    pendentes = []
    for it, classe in arquivos:
        c = estado.cache_obter("dest_arq", it.rel)
        if c and c[0] == it.size and abs(c[1] - it.mtime) <= 1e-4 and c[3] == classe:
            idx.adicionar(it.rel, it.size, it.mtime, c[2], classe)
            prog.avancar(1, it.size)
        else:
            pendentes.append((it, classe))

    def calcular(par):
        it, _ = par
        CONTADORES["hash_canonico"] += 1
        return sha256_arquivo(it.caminho, parar)

    for (it, classe), sha, exc in _paralelo(pendentes, calcular, workers, parar):
        if isinstance(exc, Parada):
            continue
        if exc is not None:
            raise ErroIndice("Não foi possível ler %s: %s." % (it.caminho, exc))
        idx.adicionar(it.rel, it.size, it.mtime, sha, classe)
        estado.cache_gravar("dest_arq", it.rel, it.size, it.mtime, sha, classe)
        prog.avancar(1, it.size, it.rel)
    if parar.is_set():
        raise Parada()
    for rel in set(estado.dest_rels()) - set(idx.por_rel):
        estado.dest_remover(rel)
    estado.catalogo_regravar(list(idx.linhas_catalogo()))
    return idx


# ---------------------------------------------------------- operações de arquivo

def _fsync_dir(pasta: Path) -> None:
    try:
        fd = os.open(pasta, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def pasta_segura(raiz: Path, pasta: Path) -> None:
    """Recusa pasta de trabalho que escape da raiz: fora da raiz resolvida, com componente
    existente que seja link simbólico, ou em outro st_dev. Erro do item (ErroItem).

    A checagem e o rename seguinte não são atômicos. Um processo de fora pode
    trocar uma pasta por um link nesse intervalo; a trava interna só vale neste processo.
    """
    raiz = Path(raiz)
    pasta = Path(pasta)
    try:
        rel = pasta.relative_to(raiz)
    except ValueError:
        raise ErroItem("Pasta de trabalho fora da raiz do volume: %s." % pasta) from None
    if ".." in rel.parts:
        raise ErroItem("Pasta de trabalho inválida: %s." % pasta)
    try:
        raiz_res = raiz.resolve()
        dev = os.stat(raiz_res).st_dev
        atual = raiz
        for parte in rel.parts:
            atual = atual / parte
            try:
                st = os.lstat(atual)
            except FileNotFoundError:
                break
            if _stat.S_ISLNK(st.st_mode):
                raise ErroItem("Link simbólico na pasta de trabalho: %s." % atual)
            if not _stat.S_ISDIR(st.st_mode):
                raise ErroItem("Componente não é pasta: %s." % atual)
            if st.st_dev != dev:
                raise ErroItem("Pasta de trabalho em outro dispositivo: %s." % atual)
        res = pasta.resolve()
        if res != raiz_res and raiz_res not in res.parents:
            raise ErroItem("Pasta de trabalho fora da raiz do volume: %s." % pasta)
    except OSError as exc:
        raise ErroItem("Pasta de trabalho não pôde ser validada: %s." % _msg(exc)) from exc


def copiar_atomico(origem: str, raiz_destino: Path, pasta: Path, nome: str, sha: str, size: int,
                   mtime_ns: int, atime_ns: int, parar: threading.Event,
                   trava: threading.Lock, reservas: set) -> Path:
    """Copia por .part no staging do volume de destino e publica sem sobrescrever."""
    staging = Path(raiz_destino) / PASTA_STAGING
    pasta_segura(raiz_destino, staging)
    pasta_segura(raiz_destino, pasta)
    staging.mkdir(exist_ok=True)
    pasta_segura(raiz_destino, staging)
    part = staging / ("%s.part" % uuid.uuid4().hex)
    with trava:
        alvo = nome_livre(pasta, nome, reservas)
        reservas.add(str(alvo))
    try:
        h = hashlib.sha256()
        n = 0
        with open(origem, "rb") as fi, open(part, "wb") as fo:
            while True:
                if parar.is_set():
                    raise Parada()
                bloco = fi.read(BUF)
                if not bloco:
                    break
                h.update(bloco)
                fo.write(bloco)
                n += len(bloco)
            fo.flush()
            os.fsync(fo.fileno())
        if n != size or h.hexdigest() != sha:
            raise ErroItem("O arquivo de origem mudou durante a cópia.")
        if os.stat(part).st_size != size or sha256_arquivo(part) != sha:
            raise ErroItem("A cópia não confere (tamanho ou SHA-256).")
        os.utime(part, ns=(atime_ns, mtime_ns))
        pasta_segura(raiz_destino, pasta)
        pasta.mkdir(parents=True, exist_ok=True)
        with trava:
            pasta_segura(raiz_destino, staging)
            pasta_segura(raiz_destino, pasta)
            if os.path.lexists(alvo):
                raise ErroItem("O destino passou a existir durante a cópia: %s." % alvo)
            os.replace(part, alvo)
        _fsync_dir(pasta)
        publicado = True
        try:
            if os.stat(alvo).st_size != size or sha256_arquivo(alvo) != sha:
                raise ErroItem("A cópia publicada não confere (tamanho ou SHA-256).")
        except BaseException:
            if publicado:
                try:
                    os.unlink(alvo)
                except OSError:
                    pass
            raise
        return alvo
    except BaseException:
        try:
            os.unlink(part)
        except OSError:
            pass
        raise
    finally:
        with trava:
            reservas.discard(str(alvo))


def mover_no_volume(raiz: Path, pasta_nome: str, rel: str, caminho: str,
                    trava: threading.Lock, reservas: set) -> Path:
    """os.rename para <raiz>/<pasta_nome>/<rel>, preservando o caminho relativo. EXDEV = erro."""
    rel_p = Path(rel)
    pasta = Path(raiz) / pasta_nome / rel_p.parent
    pasta_segura(raiz, pasta)
    with trava:
        alvo = nome_livre(pasta, rel_p.name, reservas)
        reservas.add(str(alvo))
    try:
        pasta_segura(raiz, pasta)
        pasta.mkdir(parents=True, exist_ok=True)
        with trava:
            pasta_segura(raiz, pasta)
            if os.path.lexists(alvo):
                raise ErroItem("O destino passou a existir: %s." % alvo)
            os.rename(caminho, alvo)
        return alvo
    finally:
        with trava:
            reservas.discard(str(alvo))


def _msg(exc: BaseException) -> str:
    if isinstance(exc, OSError) and exc.errno == errno.EXDEV:
        return "Movimento entre dispositivos diferentes não é permitido (EXDEV)."
    if isinstance(exc, OSError):
        return "%s: %s" % (exc.strerror or "Erro de E/S", exc.filename or "")
    return str(exc) or exc.__class__.__name__


# ------------------------------------------------------------------- execução

class Execucao:
    def __init__(self, cfg: Config, aplicar: bool, workers: int, limite: int,
                 parar: threading.Event, estado: Estado, prog: Progresso, dizer):
        self.cfg, self.aplicar, self.workers, self.limite = cfg, aplicar, workers, limite
        self.parar, self.estado, self.prog, self.dizer = parar, estado, prog, dizer
        self.extensoes = frozenset(cfg.extensoes)
        self.trava_nomes = threading.Lock()
        self.reservas: set[str] = set()
        self.trava_restante = threading.Lock()
        self.restante = 0
        self.indice: Indice | None = None
        self.erros = 0
        self.plano: dict = {"gerado": time.time(), "aplicar": aplicar, "fases": {}, "notas": []}

    # ---- utilidades
    def _indice(self) -> Indice:
        if self.indice is None:
            self.indice = indexar_canonico(self.cfg.canonico.caminho, self.extensoes, self.estado,
                                           self.workers, self.parar, self.prog)
        return self.indice

    def _checar_parada(self):
        if self.parar.is_set():
            raise Parada()

    def _checar_espaco(self, destino: Path, bytes_: int, rotulo: str):
        if bytes_ <= 0:
            return
        livre = seguranca.espaco_livre(destino)
        if not seguranca.espaco_suficiente(livre, bytes_):
            raise ParadaEspaco("Espaço insuficiente em %s: livre %s, necessário %s (com margem de 5 %%)." % (
                rotulo, fmt_bytes(livre), fmt_bytes(int(bytes_ * regras.MARGEM_ESPACO))))

    def _erro_item(self, fase, volume: str, it: Item, exc: BaseException):
        atual = self.estado.feito_obter(fase, it.caminho)
        if not (atual and atual["acao"] in ACOES_PRESERVADAS):
            self.estado.feito_gravar(fase, it.caminho, volume, it.size, it.sha, "erro", "", _msg(exc))
        self.erros += 1
        self.prog.contar("erros")

    def _seguro(self, fase, volume: str, it: Item, fn):
        self._checar_parada()
        try:
            fn()
        except (Parada, ParadaEspaco):
            raise
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                raise ParadaEspaco("Sem espaço no destino (ENOSPC).") from exc
            self._erro_item(fase, volume, it, exc)

    def _conferir_origem(self, it: Item):
        st = os.stat(it.caminho, follow_symlinks=False)
        if st.st_size != it.size or st.st_mtime_ns != it.mtime_ns:
            raise ErroItem("O arquivo de origem foi alterado durante a execução.")

    def _consumir(self, itens, fn):
        sinal = None
        for _, _, exc in _paralelo(itens, fn, self.workers, self.parar):
            if isinstance(exc, (Parada, ParadaEspaco)):
                sinal = sinal or exc
            elif exc is not None:
                raise exc
        if sinal:
            raise sinal
        self._checar_parada()

    # ---- fase origem/reserva
    def _listar(self, raiz: Path) -> list[Item]:
        itens = [_item_de(c, rel, st) for c, rel, st, _ in varrer(raiz, self.extensoes)]
        itens.sort(key=lambda i: i.rel)
        if self.limite > 0:
            self.prog.contar("pulados", max(0, len(itens) - self.limite))
            itens = itens[: self.limite]
        return itens

    def _hash_origem(self, fase: str, vol: str, itens: list[Item]) -> list[Item]:
        self.prog.etapa(fase, "calculando SHA-256", vol, len(itens), sum(i.size for i in itens))

        def calcular(it: Item):
            c = self.estado.cache_obter("sha_cache", it.caminho)
            if c and c[0] == it.size and abs(c[1] - it.mtime) <= 1e-4:
                return c[2]
            CONTADORES["hash_origem"] += 1
            sha = sha256_arquivo(it.caminho, self.parar)
            self.estado.cache_gravar("sha_cache", it.caminho, it.size, it.mtime, sha)
            return sha

        ok = []
        for it, sha, exc in _paralelo(itens, calcular, self.workers, self.parar):
            self.prog.avancar(1, it.size, it.rel)
            if isinstance(exc, Parada):
                continue
            if exc is not None:
                self._erro_item(fase, vol, it, exc)
                continue
            it.sha = sha
            ok.append(it)
        self._checar_parada()
        self.estado.flush()
        return ok

    def fase_separar(self, fase: str, volume: Volume):
        raiz = volume.caminho
        vol = str(raiz)
        idx = self._indice()
        self.prog.etapa(fase, "listando arquivos", vol)
        itens = self._hash_origem(fase, vol, self._listar(raiz))
        pend, dups, copias, grupos = [], [], [], {}
        for it in sorted(itens, key=lambda i: i.rel):
            row = self.estado.feito_obter(fase, it.caminho)
            if row and row["acao"] in ("copiado_canonico", "lixeira_pendente"):
                pend.append((it, row))
            elif idx.tem_canonico(it.sha):
                dups.append(it)
            else:
                grupos.setdefault(it.sha, []).append(it)
        for sha, lista in grupos.items():
            copias.append(lista[0])
            dups.extend(lista[1:])
        bytes_copia = sum(i.size for i in copias)
        self._checar_espaco(self.cfg.canonico.caminho, bytes_copia, "canônico")
        self.plano["fases"]["%s:%s" % (fase, vol)] = {
            "volume": vol, "duplicatas": len(dups), "para_canonico": len(copias),
            "bytes_para_canonico": bytes_copia, "lixeira_pendentes": len(pend),
            "itens": [{"rel": i.rel, "acao": "duplicata"} for i in dups[:LIMITE_ITENS_PLANO]]
                     + [{"rel": i.rel, "acao": "copiar_para_canonico"} for i in copias[:LIMITE_ITENS_PLANO]],
        }
        self.dizer("%s — %s: %d duplicata(s), %d nova(s) para o canônico (%s), %d pendente(s) da Lixeira." % (
            fase, vol, len(dups), len(copias), fmt_bytes(bytes_copia), len(pend)))
        if not self.aplicar:
            return
        total = len(pend) + len(copias) + len(dups)
        self.prog.etapa(fase, "movendo arquivos", vol, total, sum(i.size for i in itens))
        self.restante = bytes_copia
        self._consumir(pend, lambda p: self._seguro(fase, vol, p[0], lambda: self._pendente(fase, volume, *p)))
        self._consumir(copias, lambda it: self._seguro(fase, vol, it, lambda: self._copiar_nova(fase, volume, it)))
        self._consumir(dups, lambda it: self._seguro(fase, vol, it, lambda: self._duplicata(fase, volume, it)))
        removidas = limpar_pastas_vazias(raiz)
        if removidas:
            self.dizer("%s — %s: %d pasta(s) vazia(s) removida(s)." % (fase, vol, removidas))

    def _duplicata(self, fase, volume: Volume, it: Item):
        self._conferir_origem(it)
        if not self._indice().tem_canonico(it.sha):
            raise ErroItem("O canônico ainda não possui este conteúdo; o arquivo permanece na origem.")
        alvo = mover_no_volume(volume.caminho, PASTA_DUPLICATAS, it.rel, it.caminho, self.trava_nomes, self.reservas)
        self.estado.feito_gravar(fase, it.caminho, str(volume.caminho), it.size, it.sha, "na_duplicata", str(alvo))
        self.prog.contar("duplicatas", 1, it.size)
        self.prog.avancar(1, it.size, it.rel)

    def _copiar_nova(self, fase, volume: Volume, it: Item):
        canon = self.cfg.canonico.caminho
        self._conferir_origem(it)
        with self.trava_restante:
            self._checar_espaco(canon, self.restante, "canônico")
        meta = metadata.extrair(it.caminho, it.mtime)
        pasta = canon / regras.pasta_data(meta)
        CONTADORES["copias"] += 1
        alvo = copiar_atomico(it.caminho, canon, pasta, os.path.basename(it.caminho), it.sha, it.size,
                              it.mtime_ns, it.atime_ns, self.parar, self.trava_nomes, self.reservas)
        with self.trava_restante:
            self.restante -= it.size
        rel = alvo.relative_to(canon).as_posix()
        st = os.stat(alvo)
        idx = self._indice()
        idx.adicionar(rel, st.st_size, st.st_mtime, it.sha, CLASSE_CANONICO)
        self.estado.cache_gravar("dest_arq", rel, st.st_size, st.st_mtime, it.sha, CLASSE_CANONICO)
        self._catalogo(it.sha)
        # copiado_canonico: sempre com erro vazio (B2)
        self.estado.feito_gravar(fase, it.caminho, str(volume.caminho), it.size, it.sha, "copiado_canonico", rel)
        self.prog.contar("para_canonico", 1, it.size)
        self._lixeira(fase, volume, it, rel)

    def _lixeira(self, fase, volume: Volume, it: Item, rel_canonico: str):
        vol = str(volume.caminho)
        try:
            self._checar_parada()
            self._conferir_origem(it)
            alvo = mover_no_volume(volume.caminho, PASTA_LIXEIRA, it.rel, it.caminho, self.trava_nomes, self.reservas)
        except Parada:
            raise
        except Exception as exc:  # noqa: BLE001
            self.estado.feito_gravar(fase, it.caminho, vol, it.size, it.sha, "lixeira_pendente",
                                     rel_canonico, _msg(exc))
            self.erros += 1
            self.prog.contar("erros")
            return
        self.estado.feito_gravar(fase, it.caminho, vol, it.size, it.sha, "na_lixeira", str(alvo))
        self.prog.contar("lixeira", 1, it.size)
        self.prog.avancar(1, it.size, it.rel)

    def _pendente(self, fase, volume: Volume, it: Item, row: dict):
        """Retomada: copiado_canonico e lixeira_pendente só terminam em na_lixeira."""
        vol = str(volume.caminho)
        canon = self.cfg.canonico.caminho
        rel = row["destino"]
        motivo = None
        alvo = canon / rel
        try:
            if canon.resolve() not in alvo.resolve().parents:
                motivo = "Destino canônico inválido: %s." % rel
            elif os.stat(alvo).st_size != it.size:
                motivo = "A cópia no canônico tem tamanho diferente."
            elif sha256_arquivo(alvo, self.parar) != it.sha:
                motivo = "A cópia no canônico não confere (SHA-256)."
        except OSError as exc:
            motivo = "A cópia no canônico não pôde ser conferida: %s." % _msg(exc)
        if motivo:
            self.estado.feito_gravar(fase, it.caminho, vol, it.size, it.sha, "lixeira_pendente", rel, motivo)
            self.erros += 1
            self.prog.contar("erros")
            return
        self._lixeira(fase, volume, it, rel)

    def _catalogo(self, sha: str):
        idx = self._indice()
        c = idx.canonicos(sha)
        if c:
            b, m, _, _ = idx.por_rel[c[0]]
            self.estado.catalogo_gravar(sha, b, c[0], m, len(c))
        else:
            self.estado.catalogo_remover(sha)

    # ---- fase extras
    def fase_extras(self):
        reserva = self.cfg.reserva
        canon = self.cfg.canonico.caminho
        idx = self._indice()
        extras = []  # (rel, sha, rel_mantido)
        for sha in sorted(idx.por_sha):
            canonicos = idx.canonicos(sha)
            if not canonicos:
                continue
            mantido = canonicos[0]
            outros = canonicos[1:] + sorted(r for r in idx.por_sha[sha] if idx.por_rel[r][3] == CLASSE_REVISAR)
            extras += [(r, sha, mantido) for r in outros]
        extras.sort()
        bytes_ = sum(idx.por_rel[r][0] for r, _, _ in extras)
        self._checar_espaco(reserva.caminho, bytes_, "reserva")
        self.plano["fases"]["extras"] = {
            "volume": str(reserva.caminho), "extras": len(extras), "bytes": bytes_,
            "itens": [{"rel": r, "mantido": m} for r, _, m in extras[:LIMITE_ITENS_PLANO]]}
        self.dizer("extras — %d cópia(s) extra no canônico (%s)." % (len(extras), fmt_bytes(bytes_)))
        if not self.aplicar:
            return
        self.prog.etapa("extras", "enviando extras para a reserva", str(reserva.caminho), len(extras), bytes_)
        self.restante = bytes_

        def fazer(e):
            rel = e[0]
            ent = idx.por_rel[rel]
            it = Item(str(canon / rel), rel, ent[0], ent[1], 0, 0, ent[2])
            self._seguro("extras", str(canon), it, lambda: self._extra(it, e[2], reserva))
        self._consumir(extras, fazer)

    def _extra(self, it: Item, rel_mantido: str, reserva: Volume):
        canon = self.cfg.canonico.caminho
        idx = self._indice()
        vol = str(canon)
        st = os.stat(it.caminho, follow_symlinks=False)
        if st.st_size != it.size or abs(st.st_mtime - it.mtime) > 1e-4:
            raise ErroItem("O arquivo extra mudou desde a indexação.")
        row = self.estado.feito_obter("extras", it.caminho)
        destino = None
        if row and row["acao"] == "copiado_reserva":
            d = Path(row["destino"])
            try:
                if os.stat(d).st_size == it.size and sha256_arquivo(d, self.parar) == it.sha:
                    destino = d
            except OSError:
                destino = None
        if destino is None:
            with self.trava_restante:
                self._checar_espaco(reserva.caminho, self.restante, "reserva")
            pasta = reserva.caminho / PASTA_ENTRADA / Path(it.rel).parent
            destino = copiar_atomico(it.caminho, reserva.caminho, pasta, Path(it.rel).name, it.sha, it.size,
                                     st.st_mtime_ns, st.st_atime_ns, self.parar, self.trava_nomes, self.reservas)
            self.estado.feito_gravar("extras", it.caminho, vol, it.size, it.sha, "copiado_reserva", str(destino))
        with self.trava_restante:
            self.restante -= it.size
        # o mantido precisa continuar igual ao índice (invariante 9)
        mant = idx.por_rel.get(rel_mantido)
        try:
            sm = os.stat(canon / rel_mantido, follow_symlinks=False)
        except OSError:
            sm = None
        if (mant is None or mant[3] != CLASSE_CANONICO or sm is None or sm.st_size != mant[0]
                or abs(sm.st_mtime - mant[1]) > 1e-4):
            raise ErroItem("A cópia mantida no canônico não confere; o extra foi preservado.")
        os.remove(it.caminho)
        idx.remover(it.rel)
        self.estado.dest_remover(it.rel)
        self._catalogo(it.sha)
        self.estado.feito_gravar("extras", it.caminho, vol, it.size, it.sha, "removido_canonico", str(destino))
        self.prog.contar("extras", 1, it.size)
        self.prog.avancar(1, it.size, it.rel)


# --------------------------------------------------------------------- inventário

def inventariar(cfg: Config) -> dict:
    bloqueios = seguranca.bloqueios_volumes(cfg) + seguranca.bloqueios_estado(cfg)
    vols = [("canonico", cfg.canonico)] + [("origem", o) for o in cfg.origens]
    if cfg.reserva:
        vols.append(("reserva", cfg.reserva))
    extensoes = frozenset(cfg.extensoes)
    rel = {"nome": cfg.nome, "volumes": [], "bloqueios": bloqueios}
    for papel, v in vols:
        info = seguranca.info_montagem(v.caminho)
        d = {"papel": papel, "nome": v.nome, "caminho": str(v.caminho),
             "dispositivo": info.get("dispositivo", ""), "ponto_de_montagem": info.get("ponto", ""),
             "rotulo": info.get("rotulo", ""), "livre_bytes": None}
        try:
            d["livre_bytes"] = seguranca.espaco_livre(v.caminho)
        except OSError:
            pass
        bloqueado = False
        try:
            seguranca.validar_raiz(v.caminho, rotulo=v.rotulo, exigir_montagem=cfg.exigir_montagem,
                                   permitir_disco_do_sistema=cfg.permitir_disco_do_sistema)
        except seguranca.ErroSeguranca:
            bloqueado = True
        if bloqueado:
            d["varrido"] = False
            rel["volumes"].append(d)
            continue
        n_m = b_m = n_o = b_o = 0
        pastas: Counter = Counter()
        classes: Counter = Counter()
        for _, r, st, midia in varrer(v.caminho, extensoes, incluir_nao_midia=True):
            topo = r.split("/", 1)[0] if "/" in r else "(raiz)"
            pastas[topo] += st.st_size
            if midia:
                n_m += 1
                b_m += st.st_size
                if papel == "canonico":
                    classes[regras.classe_canonica(r)] += 1
            else:
                n_o += 1
                b_o += st.st_size
        d.update(varrido=True, midia={"arquivos": n_m, "bytes": b_m}, nao_midia={"arquivos": n_o, "bytes": b_o},
                 maiores_pastas=[{"pasta": p, "bytes": b} for p, b in pastas.most_common(12)])
        if papel == "canonico":
            d["classes"] = dict(classes)
        rel["volumes"].append(d)
    return rel


def formatar_inventario(rel: dict) -> str:
    L = ["Inventário — %s" % rel["nome"], ""]
    for v in rel["volumes"]:
        L.append("%s: %s" % (v["papel"].capitalize(), v["caminho"]))
        L.append("  Dispositivo: %s · Montagem: %s · Rótulo: %s" % (
            v["dispositivo"] or "—", v["ponto_de_montagem"] or "—", v["rotulo"] or "—"))
        if v["livre_bytes"] is not None:
            L.append("  Livre: %s" % fmt_bytes(v["livre_bytes"]))
        if not v.get("varrido"):
            L.append("  Volume não varrido por causa de bloqueio.")
            continue
        L.append("  Mídia: %d arquivo(s), %s" % (v["midia"]["arquivos"], fmt_bytes(v["midia"]["bytes"])))
        L.append("  Outros: %d arquivo(s), %s" % (v["nao_midia"]["arquivos"], fmt_bytes(v["nao_midia"]["bytes"])))
        for p in v["maiores_pastas"]:
            L.append("    %s — %s" % (p["pasta"], fmt_bytes(p["bytes"])))
        if "classes" in v:
            L.append("  Classes: " + ", ".join("%s=%d" % kv for kv in sorted(v["classes"].items())))
    if rel["bloqueios"]:
        L += ["", "Bloqueios:"] + ["  - %s" % b for b in rel["bloqueios"]]
    return "\n".join(L)


# -------------------------------------------------------------------- executar

def _obter_trava(estado_dir: Path) -> int:
    fd = os.open(estado_dir / "trava", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise ErroTrava("Outro processo já usa este diretório de estado: %s." % estado_dir) from None
    return fd


def _limpar_orfaos(*raizes: Path | None) -> None:
    for r in raizes:
        if r is None:
            continue
        stg = Path(r) / PASTA_STAGING
        try:
            pasta_segura(r, stg)
        except ErroItem:
            continue
        if stg.is_dir():
            for f in stg.glob("*.part"):
                try:
                    f.unlink()
                except OSError:
                    pass


def executar(cfg: Config, fase: str = "tudo", aplicar: bool = False, workers: int | None = None,
             limite: int | None = None, parar: threading.Event | None = None, saida=None) -> int:
    dizer = saida or (lambda m: print(m, flush=True))
    parar = parar or threading.Event()
    CONTADORES.clear()
    if fase not in FASES:
        dizer("Fase inválida: %s." % fase)
        return 2
    bloq_estado = seguranca.bloqueios_estado(cfg)
    bloqueios = seguranca.bloqueios_volumes(cfg) + bloq_estado
    if fase in ("extras", "reserva") and not cfg.reserva:
        bloqueios.append(MSG_SEM_RESERVA)
    if bloqueios:
        for b in bloqueios:
            dizer(b)
        if not bloq_estado:
            try:
                cfg.estado.mkdir(parents=True, exist_ok=True)
                p = Progresso(cfg.estado / "progresso.json", "aplicar" if aplicar else "simular")
                p.notas = list(bloqueios)
                p.finalizar(2)
            except OSError:
                pass
        return 2
    if fase == "inventario":
        dizer(formatar_inventario(inventariar(cfg)))
        return 0

    cfg.estado.mkdir(parents=True, exist_ok=True)
    try:
        fd = _obter_trava(cfg.estado)
    except ErroTrava as exc:
        dizer(str(exc))
        return 3
    pid_arq = cfg.estado / "pid"
    prog = Progresso(cfg.estado / "progresso.json", "aplicar" if aplicar else "simular", parar)
    codigo = 3  # qualquer saída inesperada conta como parada segura
    estado = None
    try:
        pid_arq.write_text(str(os.getpid()), encoding="utf-8")
        prog.gravar(forcar=True)
        try:
            estado = Estado(cfg.estado)
        except ErroEsquema as exc:
            dizer(str(exc))
            prog.nota(str(exc))
            codigo = 2
            return codigo
        if aplicar:
            _limpar_orfaos(cfg.canonico.caminho, cfg.reserva.caminho if cfg.reserva else None)
        if not metadata.PILLOW_DISPONIVEL:
            prog.nota(metadata.AVISO_SEM_PILLOW)
        ex = Execucao(cfg, aplicar, workers or cfg.workers,
                      cfg.limite_ensaio if limite is None else limite, parar, estado, prog, dizer)
        fases = ["origem", "extras", "reserva"] if fase == "tudo" else [fase]
        if fase == "tudo" and not cfg.reserva:
            fases = ["origem"]
            prog.nota(NOTA_SEM_RESERVA)
            ex.plano["notas"].append(NOTA_SEM_RESERVA)
            dizer(NOTA_SEM_RESERVA)
        if fase == "tudo" and cfg.reserva and not aplicar:
            prog.nota(NOTA_PLANO_RESERVA)
            ex.plano["notas"].append(NOTA_PLANO_RESERVA)
            dizer(NOTA_PLANO_RESERVA)
        try:
            for f in fases:
                if f == "origem":
                    for o in cfg.origens:
                        ex.fase_separar("origem", o)
                elif f == "extras":
                    ex.fase_extras()
                else:
                    ex.fase_separar("reserva", cfg.reserva)
            codigo = 1 if ex.erros else 0
        except Parada:
            dizer("Execução interrompida com segurança. Execute o mesmo comando para continuar.")
            codigo = 3
        except ParadaEspaco as exc:
            dizer(str(exc))
            prog.nota(str(exc))
            codigo = 3
        except ErroIndice as exc:
            dizer("Índice canônico ilegível: %s" % exc)
            prog.nota(str(exc))
            codigo = 3
        try:
            (cfg.estado / "plano.json").write_text(json.dumps(ex.plano, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass
        return codigo
    finally:
        if estado is not None:
            estado.fechar()
        prog.finalizar(codigo)
        try:
            pid_arq.unlink()
        except OSError:
            pass
        os.close(fd)
