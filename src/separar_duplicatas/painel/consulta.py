"""Regras do painel em JSON puro (sem HTTP). Chame configurar() antes das demais funções."""
from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

from .. import config as cfgmod
from .. import estado as estmod
from .. import seguranca
from ..regras import fmt_data

FASES_VALIDAS = ("inventario", "origem", "extras", "reserva", "tudo")
_ID_RE = re.compile(r"^[a-z0-9-]{1,45}$")

_cfg = {"dados": Path("~/.local/state/separar_duplicatas").expanduser(), "raizes": None,
        "permitir_disco_do_sistema": False, "exigir_montagem": False}
_filhos: dict = {}


class ErroPainel(Exception):
    def __init__(self, status_http: int, mensagem: str):
        super().__init__(mensagem)
        self.status_http = status_http
        self.mensagem = mensagem


def configurar(dados, raizes=None, *, permitir_disco_do_sistema: bool = False, exigir_montagem: bool = False) -> None:
    _cfg["dados"] = Path(dados).expanduser()
    _cfg["raizes"] = [Path(r).expanduser().resolve() for r in raizes] if raizes else None
    _cfg["permitir_disco_do_sistema"] = permitir_disco_do_sistema
    _cfg["exigir_montagem"] = exigir_montagem


def _base() -> Path:
    return _cfg["dados"] / "trabalhos"


def _dir(id_: str) -> Path:
    if not isinstance(id_, str) or not _ID_RE.match(id_) or not (_base() / id_ / "trabalho.toml").is_file():
        raise ErroPainel(404, "Trabalho não encontrado.")
    return _base() / id_


# ---------------------------------------------------------------- situação

def _vivo(estado: Path) -> bool:
    arq = estado / "trava"
    try:
        fd = os.open(arq, os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _ler_prog(estado: Path) -> dict:
    try:
        d = json.loads((estado / "progresso.json").read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _situacao(prog: dict, vivo: bool) -> str:
    if vivo:
        if prog.get("parando"):
            return "parando"
        return "aplicando" if prog.get("modo") == "aplicar" else "simulando"
    if not prog:
        return "parado"
    return {0: "concluido", 1: "concluido_com_erros", 2: "bloqueado"}.get(prog.get("codigo_saida"), "interrompido")


def _erros_do_estado(estado: Path):
    con = estmod.abrir_somente_leitura(estado)
    if con is None:
        return None
    try:
        return con.execute("SELECT COUNT(*) FROM feito WHERE acao IN ('erro','lixeira_pendente')").fetchone()[0]
    except Exception:  # noqa: BLE001
        return None
    finally:
        con.close()


def _completo(id_: str, estado: Path) -> dict:
    prog = _ler_prog(estado)
    vivo = _vivo(estado)
    contagens = {k: 0 for k in ("para_canonico", "lixeira", "duplicatas", "extras", "erros", "pulados")}
    contagens.update(prog.get("contagens") or {})
    erros = _erros_do_estado(estado)
    if erros is not None:
        contagens["erros"] = max(contagens["erros"], erros)
    return {
        "id": id_, "situacao": _situacao(prog, vivo), "vivo": vivo,
        "fase": prog.get("fase"), "etapa": prog.get("etapa", ""), "volume": prog.get("volume", ""),
        "ultimo": prog.get("ultimo", ""),
        "feitos_un": prog.get("feitos_un", 0), "total_un": prog.get("total_un", 0),
        "feitos_bytes": prog.get("feitos_bytes", 0), "total_bytes": prog.get("total_bytes", 0),
        "pct": prog.get("pct", 0.0), "mb_s": prog.get("mb_s", 0.0), "un_s": prog.get("un_s", 0.0),
        "eta_s": prog.get("eta_s"), "eta": prog.get("eta", ""),
        "contagens": contagens, "bytes": prog.get("bytes", {}),
        "notas": prog.get("notas", []), "codigo_saida": prog.get("codigo_saida"),
        "atualizado": prog.get("atualizado", ""), "atualizado_ts": prog.get("atualizado_ts", 0.0),
    }


def progresso(id_: str) -> dict:
    return _completo(id_, _dir(id_))


def listar_trabalhos() -> dict:
    out = []
    base = _base()
    if base.is_dir():
        for d in sorted(base.iterdir()):
            if not (d / "trabalho.toml").is_file():
                continue
            try:
                nome = cfgmod.carregar(d / "trabalho.toml").nome
            except cfgmod.ErroConfig:
                nome = d.name
            p = _completo(d.name, d)
            out.append({"id": d.name, "nome": nome, "situacao": p["situacao"], "fase": p["fase"],
                        "pct": p["pct"], "atualizado": p["atualizado"]})
    return {"trabalhos": out}


# ------------------------------------------------------------------ criação

def _slug(nome: str) -> str:
    s = unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40].strip("-")
    return s or "trabalho"


def _validar_caminho(valor, rotulo: str) -> Path:
    if not isinstance(valor, str) or not valor.strip():
        raise ErroPainel(400, "Informe o caminho %s." % rotulo)
    bruto = Path(valor).expanduser()
    if not bruto.exists():
        raise ErroPainel(400, "O caminho %s não existe: %s." % (rotulo, valor))
    if bruto.is_symlink():
        raise ErroPainel(400, "O caminho %s não pode ser um link simbólico." % rotulo)
    if not bruto.is_dir():
        raise ErroPainel(400, "O caminho %s não é um diretório." % rotulo)
    p = bruto.resolve()
    raizes = _cfg["raizes"]
    if raizes and not any(p == r or r in p.parents for r in raizes):
        raise ErroPainel(400, "O caminho %s está fora das raízes permitidas." % rotulo)
    try:
        seguranca.validar_raiz(p, exigir_montagem=_cfg["exigir_montagem"],
                               permitir_disco_do_sistema=_cfg["permitir_disco_do_sistema"])
    except seguranca.ErroSeguranca as exc:
        raise ErroPainel(400, str(exc))
    return p


def _inteiro(corpo: dict, chave: str, minimo: int, maximo: int | None, rotulo: str):
    if corpo.get(chave) is None:
        return None
    v = corpo[chave]
    if isinstance(v, bool) or not isinstance(v, int) or v < minimo or (maximo is not None and v > maximo):
        raise ErroPainel(400, "%s inválido." % rotulo)
    return v


def criar_trabalho(corpo: dict) -> dict:
    if not isinstance(corpo, dict):
        raise ErroPainel(400, "Corpo inválido.")
    nome = corpo.get("nome")
    if not isinstance(nome, str) or not 1 <= len(nome.strip()) <= 80:
        raise ErroPainel(400, "O nome deve ter de 1 a 80 caracteres.")
    nome = nome.strip()
    origens = corpo.get("origens")
    if not isinstance(origens, list) or not origens:
        raise ErroPainel(400, "Informe ao menos uma origem.")
    canon = _validar_caminho(corpo.get("canonico"), "do canônico")
    origs = [_validar_caminho(o, "da origem") for o in origens]
    reserva = _validar_caminho(corpo["reserva"], "da reserva") if corpo.get("reserva") else None
    papeis = [("canônico", canon)] + [("origem", o) for o in origs] + ([("reserva", reserva)] if reserva else [])
    try:
        seguranca.validar_papeis(papeis)
    except seguranca.ErroSeguranca as exc:
        raise ErroPainel(400, str(exc))
    workers = _inteiro(corpo, "workers", 1, 32, "Workers")
    limite = _inteiro(corpo, "limite_ensaio", 0, None, "Limite de ensaio")

    base = _base()
    id_ = _slug(nome)
    n = 2
    while (base / id_).exists():
        id_ = "%s-%d" % (_slug(nome)[:36], n)
        n += 1
    destino = base / id_
    try:
        seguranca.validar_estado(destino, [c for _, c in papeis])
    except (seguranca.ErroSeguranca, OSError) as exc:
        raise ErroPainel(400, str(exc))
    dados = {"nome": nome, "estado": str(destino), "workers": workers or 4, "limite_ensaio": limite or 0,
             "seguranca": {"exigir_montagem": _cfg["exigir_montagem"],
                           "permitir_disco_do_sistema": _cfg["permitir_disco_do_sistema"]},
             "canonico": {"caminho": str(canon)},
             "origens": [{"caminho": str(o)} for o in origs]}
    if reserva:
        dados["reserva"] = {"caminho": str(reserva)}
    try:
        destino.mkdir(parents=True, exist_ok=False)
        cfgmod.escrever(destino / "trabalho.toml", dados)
        cfgmod.carregar(destino / "trabalho.toml")
    except (OSError, cfgmod.ErroConfig) as exc:
        raise ErroPainel(400, "Não foi possível gravar o trabalho: %s" % exc)
    return {"id": id_, "nome": nome, "situacao": "parado", "fase": None, "pct": 0.0, "atualizado": ""}


# ---------------------------------------------------------------- execução

def _sobrepoe(a: cfgmod.Config, b: cfgmod.Config) -> bool:
    ra = [a.canonico.caminho] + [o.caminho for o in a.origens] + ([a.reserva.caminho] if a.reserva else [])
    rb = [b.canonico.caminho] + [o.caminho for o in b.origens] + ([b.reserva.caminho] if b.reserva else [])
    return any(x == y or x in y.parents or y in x.parents for x in ra for y in rb)


def _iniciar(id_: str, fase, aplicar: bool) -> dict:
    fase = fase or "tudo"
    if fase not in FASES_VALIDAS:
        raise ErroPainel(400, "Fase inválida.")
    d = _dir(id_)
    toml = d / "trabalho.toml"
    try:
        cfg = cfgmod.carregar(toml)
    except cfgmod.ErroConfig as exc:
        raise ErroPainel(400, str(exc))
    if fase in ("extras", "reserva") and not cfg.reserva:
        raise ErroPainel(400, "Reserva não configurada neste trabalho.")
    if _vivo(d):
        raise ErroPainel(409, "O trabalho já está em execução.")
    for outro in _base().iterdir():
        if outro.name == id_ or not (outro / "trabalho.toml").is_file() or not _vivo(outro):
            continue
        try:
            if _sobrepoe(cfg, cfgmod.carregar(outro / "trabalho.toml")):
                raise ErroPainel(409, "Outro trabalho em execução usa os mesmos volumes (%s)." % outro.name)
        except cfgmod.ErroConfig:
            continue
    cmd = [sys.executable, "-m", "separar_duplicatas", "executar", "--config", str(toml), "--fase", fase]
    if aplicar:
        cmd.append("--aplicar")
    env = dict(os.environ)
    src = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "execucao.log", "ab") as log:
        proc = subprocess.Popen(cmd, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                                start_new_session=True, env=env)
    for k in [k for k, p in _filhos.items() if p.poll() is not None]:
        _filhos.pop(k, None)
    _filhos[id_] = proc
    limite = time.monotonic() + 3.0
    while time.monotonic() < limite and proc.poll() is None and not _vivo(d):
        time.sleep(0.05)
    return {"id": id_, "situacao": "aplicando" if aplicar else "simulando"}


def simular(id_: str, fase: str | None = None) -> dict:
    return _iniciar(id_, fase, False)


def aplicar(id_: str, confirmacao, fase: str | None = None) -> dict:
    if confirmacao != "APLICAR":
        raise ErroPainel(400, "Digite APLICAR para confirmar.")
    return _iniciar(id_, fase, True)


def _cmdline_confere(pid: int, toml: Path) -> bool:
    try:
        args = Path("/proc/%d/cmdline" % pid).read_bytes().split(b"\0")
    except OSError:
        return False
    a = [x.decode("utf-8", "replace") for x in args if x]
    if "separar_duplicatas" not in " ".join(a) or "executar" not in a:
        return False
    try:
        return a[a.index("--config") + 1] == str(toml)
    except (ValueError, IndexError):
        return False


def parar(id_: str) -> dict:
    d = _dir(id_)
    if not _vivo(d):
        raise ErroPainel(409, "O trabalho não está em execução.")
    try:
        pid = int((d / "pid").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        raise ErroPainel(409, "Não foi possível identificar o processo do trabalho.")
    if not _cmdline_confere(pid, d / "trabalho.toml"):
        raise ErroPainel(409, "O processo registrado não corresponde a este trabalho.")
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        raise ErroPainel(409, "Não foi possível enviar o sinal de parada: %s." % (exc.strerror or exc))
    return {"id": id_, "situacao": "parando"}
