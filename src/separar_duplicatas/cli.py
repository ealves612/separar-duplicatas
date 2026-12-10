"""Linha de comando: inventariar, executar, painel."""
from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from pathlib import Path

from . import motor
from .config import ErroConfig, carregar

DADOS_PADRAO = "~/.local/state/separar_duplicatas"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="separar_duplicatas",
                                description="Separa mídias duplicadas entre um canônico e origens.")
    sub = p.add_subparsers(dest="comando", required=True)

    inv = sub.add_parser("inventariar", help="Relatório dos volumes, sem calcular SHA.")
    inv.add_argument("--config", required=True)
    inv.add_argument("--json", action="store_true", help="Saída em JSON.")

    ex = sub.add_parser("executar", help="Simula (padrão) ou aplica a separação.")
    ex.add_argument("--config", required=True)
    ex.add_argument("--fase", choices=motor.FASES, default="tudo")
    ex.add_argument("--aplicar", action="store_true", help="Move e copia de fato; sem isto, apenas simula.")
    ex.add_argument("--workers", type=int)
    ex.add_argument("--limite", type=int)

    pn = sub.add_parser("painel", help="Sobe o painel local em 127.0.0.1.")
    pn.add_argument("--porta", type=int, default=8766)
    pn.add_argument("--dados", default=DADOS_PADRAO)
    pn.add_argument("--raizes", nargs="+", default=None)
    pn.add_argument("--permitir-disco-do-sistema", action="store_true")
    return p


def _carregar(caminho: str):
    try:
        return carregar(caminho), None
    except ErroConfig as exc:
        return None, str(exc)


def _inventariar(args) -> int:
    cfg, erro = _carregar(args.config)
    if erro:
        print(erro, file=sys.stderr)
        return 2
    rel = motor.inventariar(cfg)
    print(json.dumps(rel, ensure_ascii=False, indent=2) if args.json else motor.formatar_inventario(rel))
    return 2 if rel["bloqueios"] else 0


def _executar(args) -> int:
    cfg, erro = _carregar(args.config)
    if erro:
        print(erro, file=sys.stderr)
        return 2
    if args.workers is not None and not 1 <= args.workers <= 32:
        print("--workers deve estar entre 1 e 32.", file=sys.stderr)
        return 2
    if args.limite is not None and args.limite < 0:
        print("--limite não pode ser negativo.", file=sys.stderr)
        return 2
    parar = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: parar.set())
    return motor.executar(cfg, fase=args.fase, aplicar=args.aplicar, workers=args.workers,
                          limite=args.limite, parar=parar)


def _painel(args) -> int:
    try:
        from .painel import servidor
    except ImportError as exc:
        print("O servidor do painel não está disponível: %s." % exc, file=sys.stderr)
        return 2
    raizes = [Path(r).expanduser() for r in args.raizes] if args.raizes else None
    return int(servidor.servir(porta=args.porta, dados=Path(args.dados).expanduser(), raizes=raizes,
                                  permitir_disco_do_sistema=args.permitir_disco_do_sistema) or 0)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return {"inventariar": _inventariar, "executar": _executar, "painel": _painel}[args.comando](args)
