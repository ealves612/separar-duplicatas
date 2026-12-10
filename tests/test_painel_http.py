"""Contrato HTTP do painel, sem subir rede fora de 127.0.0.1."""
import io
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

from separar_duplicatas.painel import servidor


def _porta_livre() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def painel_http(tmp_path):
    canon = tmp_path / "canonico"
    origem = tmp_path / "origem"
    canon.mkdir()
    origem.mkdir()
    (origem / "foto.jpg").write_bytes(b"foto-nova")
    porta = _porta_livre()
    buf = io.StringIO()
    anterior = sys.stdout
    sys.stdout = buf

    def subir():
        servidor.servir(porta, tmp_path / "dados", [tmp_path], permitir_disco_do_sistema=True)

    fio = threading.Thread(target=subir, daemon=True)
    fio.start()
    token = ""
    try:
        for _ in range(50):
            texto = buf.getvalue()
            if "token:" in texto:
                token = texto.split("token:", 1)[1].strip().split()[0]
                break
            time.sleep(0.05)
    finally:
        sys.stdout = anterior
    if not token:
        pytest.fail("o painel não publicou o token")

    def pedir(metodo, caminho, corpo=None, host=None):
        dados = None
        cabecalhos = {}
        if host:
            cabecalhos["Host"] = host
        if corpo is not None:
            envio = dict(corpo)
            envio.setdefault("token", token)
            dados = json.dumps(envio).encode()
            cabecalhos["Content-Type"] = "application/json"
        pedido = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (porta, caminho),
            data=dados, headers=cabecalhos, method=metodo,
        )
        try:
            with urllib.request.urlopen(pedido, timeout=5) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    yield {"token": token, "porta": porta, "canon": canon, "origem": origem, "pedir": pedir}


def test_pagina_estaticos_e_token(painel_http):
    status, html = painel_http["pedir"]("GET", "/")
    assert status == 200
    assert painel_http["token"] in html
    assert "__TOKEN__" not in html
    assert painel_http["pedir"]("GET", "/estatico/app.css")[0] == 200
    assert painel_http["pedir"]("GET", "/estatico/app.js")[0] == 200
    assert painel_http["pedir"]("GET", "/estatico/../servidor.py")[0] == 404


def test_post_exige_token_e_confirmacao(painel_http):
    pedir = painel_http["pedir"]
    ruim = pedir("POST", "/api/trabalhos", {
        "token": "outro",
        "nome": "Ensaio",
        "canonico": str(painel_http["canon"]),
        "origens": [str(painel_http["origem"])],
    })
    assert ruim[0] == 403
    criado = pedir("POST", "/api/trabalhos", {
        "nome": "Ensaio",
        "canonico": str(painel_http["canon"]),
        "origens": [str(painel_http["origem"])],
    })
    assert criado[0] == 201
    id_ = json.loads(criado[1])["id"]
    antes = (painel_http["origem"] / "foto.jpg").read_bytes()
    recusado = pedir("POST", "/api/trabalhos/%s/aplicar" % id_, {"confirmacao": "sim"})
    assert recusado[0] == 400
    assert (painel_http["origem"] / "foto.jpg").read_bytes() == antes


def test_host_estranho_e_recusado(painel_http):
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", painel_http["porta"], timeout=5)
    conn.request("GET", "/", headers={"Host": "evil.example"})
    resp = conn.getresponse()
    assert resp.status == 403
    resp.read()
    conn.close()
