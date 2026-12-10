"""Servidor HTTP local do painel (somente 127.0.0.1)."""

from __future__ import annotations

import hmac
import json
import re
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import consulta

_ESTATICO = Path(__file__).resolve().parent / "estatico"
_ARQUIVOS = {
    "/estatico/app.css": ("app.css", "text/css; charset=utf-8"),
    "/estatico/app.js": ("app.js", "application/javascript; charset=utf-8"),
}
_LIMITE_CORPO = 64 * 1024
_ID = r"([a-z0-9-]+)"
_ROTA_ACAO = re.compile(r"^/api/trabalhos/" + _ID + r"/(simular|aplicar|parar)$")
_ROTA_PROG = re.compile(r"^/api/trabalhos/" + _ID + r"/progresso$")


class _Servidor(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _fazer_handler(porta: int, token: str):
    hosts = {f"127.0.0.1:{porta}", f"localhost:{porta}"}
    origens = {f"http://127.0.0.1:{porta}", f"http://localhost:{porta}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "Painel"
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # silencioso
            pass

        # --- respostas ---
        def _enviar(self, status: int, corpo: bytes, tipo: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'")
            self.end_headers()
            self.wfile.write(corpo)

        def _json(self, status: int, dados: dict) -> None:
            corpo = json.dumps(dados, ensure_ascii=False).encode("utf-8")
            self._enviar(status, corpo, "application/json; charset=utf-8")

        def _erro(self, status: int, msg: str) -> None:
            self._json(status, {"erro": msg})

        def _origem_ok(self) -> bool:
            if self.headers.get("Host") not in hosts:
                return False
            origem = self.headers.get("Origin")
            return origem is None or origem in origens

        # --- despacho ---
        def _executar(self, fn):
            try:
                status, dados = fn()
                self._json(status, dados)
            except consulta.ErroPainel as e:
                self._erro(e.status_http, e.mensagem)
            except Exception:
                self._erro(500, "Erro interno.")

        def do_GET(self):
            if not self._origem_ok():
                return self._erro(403, "Origem não permitida.")
            caminho = self.path.split("?", 1)[0]
            if caminho == "/":
                try:
                    html = (_ESTATICO / "index.html").read_text(encoding="utf-8")
                except OSError:
                    return self._erro(500, "Erro interno.")
                corpo = html.replace("__TOKEN__", token).encode("utf-8")
                return self._enviar(200, corpo, "text/html; charset=utf-8")
            if caminho in _ARQUIVOS:
                nome, tipo = _ARQUIVOS[caminho]
                try:
                    corpo = (_ESTATICO / nome).read_bytes()
                except OSError:
                    return self._erro(404, "Não encontrado.")
                return self._enviar(200, corpo, tipo)
            if caminho == "/api/trabalhos":
                return self._executar(lambda: (200, consulta.listar_trabalhos()))
            m = _ROTA_PROG.match(caminho)
            if m:
                return self._executar(lambda: (200, consulta.progresso(m.group(1))))
            return self._erro(404, "Não encontrado.")

        def do_POST(self):
            if not self._origem_ok():
                return self._erro(403, "Origem não permitida.")
            caminho = self.path.split("?", 1)[0]
            m = _ROTA_ACAO.match(caminho)
            if caminho != "/api/trabalhos" and not m:
                return self._erro(404, "Não encontrado.")
            try:
                tam = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._erro(400, "Corpo inválido.")
            if tam < 0:
                return self._erro(400, "Corpo inválido.")
            if tam > _LIMITE_CORPO:
                self.close_connection = True
                return self._erro(413, "Corpo grande demais.")
            bruto = self.rfile.read(tam) if tam else b""
            try:
                corpo = json.loads(bruto.decode("utf-8")) if bruto else None
            except (ValueError, UnicodeDecodeError):
                return self._erro(400, "JSON inválido.")
            if not isinstance(corpo, dict):
                return self._erro(400, "JSON inválido.")
            enviado = corpo.get("token")
            if not isinstance(enviado, str) or not hmac.compare_digest(
                enviado.encode("utf-8"), token.encode("utf-8")
            ):
                return self._erro(403, "Token inválido.")
            if m is None:
                return self._executar(lambda: (201, consulta.criar_trabalho(corpo)))
            id_, acao = m.group(1), m.group(2)
            fase = corpo.get("fase")
            if acao == "simular":
                return self._executar(lambda: (202, consulta.simular(id_, fase)))
            if acao == "aplicar":
                return self._executar(
                    lambda: (202, consulta.aplicar(id_, corpo.get("confirmacao"), fase))
                )
            return self._executar(lambda: (202, consulta.parar(id_)))

    return Handler


def servir(porta: int, dados: Path, raizes: list[Path] | None, permitir_disco_do_sistema: bool = False) -> int:
    consulta.configurar(dados, raizes, permitir_disco_do_sistema=permitir_disco_do_sistema)
    token = secrets.token_urlsafe(32)
    try:
        httpd = _Servidor(("127.0.0.1", porta), _fazer_handler(porta, token))
    except OSError as e:
        print(f"Não foi possível abrir 127.0.0.1:{porta}: {e}", file=sys.stderr)
        return 2
    print(f"Painel em http://127.0.0.1:{porta}/ — token: {token}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
