import time

import pytest

from conftest import escrever
from separar_duplicatas.painel import consulta
from separar_duplicatas.painel.consulta import ErroPainel


@pytest.fixture
def painel(tmp_path):
    consulta.configurar(tmp_path / "dados", None, permitir_disco_do_sistema=True)
    canon = tmp_path / "v" / "canon"
    orig = tmp_path / "v" / "orig"
    canon.mkdir(parents=True)
    orig.mkdir(parents=True)
    return canon, orig


def _esperar(id_, alvo, prazo=20):
    fim = time.time() + prazo
    while time.time() < fim:
        p = consulta.progresso(id_)
        if not p["vivo"] and p["situacao"] in alvo:
            return p
        time.sleep(0.1)
    raise AssertionError(consulta.progresso(id_))


def test_criar_e_simular(painel):
    canon, orig = painel
    escrever(orig / "n.jpg", b"N")
    t = consulta.criar_trabalho({"nome": "Acervo de Fotos ção", "canonico": str(canon), "origens": [str(orig)]})
    assert t["id"] == "acervo-de-fotos-cao"
    assert consulta.criar_trabalho({"nome": "Acervo de Fotos ção", "canonico": str(canon),
                                    "origens": [str(orig)]})["id"].endswith("-2")
    assert [x["id"] for x in consulta.listar_trabalhos()["trabalhos"]][0] == "acervo-de-fotos-cao"
    assert consulta.simular(t["id"], "origem")["situacao"] == "simulando"
    p = _esperar(t["id"], ("concluido",))
    assert p["codigo_saida"] == 0 and (orig / "n.jpg").exists()


def test_aplicar_exige_confirmacao(painel, monkeypatch):
    canon, orig = painel
    t = consulta.criar_trabalho({"nome": "x", "canonico": str(canon), "origens": [str(orig)]})
    chamado = []
    monkeypatch.setattr(consulta.subprocess, "Popen", lambda *a, **k: chamado.append(1))
    with pytest.raises(ErroPainel) as e:
        consulta.aplicar(t["id"], "aplicar", "origem")
    assert e.value.status_http == 400 and e.value.mensagem == "Digite APLICAR para confirmar."
    assert chamado == []


def test_caminhos_invalidos(painel, tmp_path):
    canon, orig = painel
    for corpo in ({"canonico": str(tmp_path / "nao-existe")}, {"canonico": "/"}, {"canonico": "/home"}):
        with pytest.raises(ErroPainel) as e:
            consulta.criar_trabalho({"nome": "x", "origens": [str(orig)], **corpo})
        assert e.value.status_http == 400
    consulta.configurar(tmp_path / "dados", [orig], permitir_disco_do_sistema=True)
    with pytest.raises(ErroPainel) as e:
        consulta.criar_trabalho({"nome": "x", "canonico": str(canon), "origens": [str(orig)]})
    assert e.value.status_http == 400


def test_trabalho_inexistente_e_parar_sem_execucao(painel):
    canon, orig = painel
    with pytest.raises(ErroPainel) as e:
        consulta.progresso("nao-existe")
    assert e.value.status_http == 404
    t = consulta.criar_trabalho({"nome": "x", "canonico": str(canon), "origens": [str(orig)]})
    with pytest.raises(ErroPainel) as e:
        consulta.parar(t["id"])
    assert e.value.status_http == 409
    assert consulta.progresso(t["id"])["situacao"] == "parado"


def test_disco_do_sistema_so_com_permissao(painel, tmp_path):
    canon, orig = painel
    corpo = {"nome": "x", "canonico": str(canon), "origens": [str(orig)]}
    consulta.configurar(tmp_path / "dados", None, permitir_disco_do_sistema=True)
    assert consulta.criar_trabalho(corpo)["id"]
    consulta.configurar(tmp_path / "dados", None)
    with pytest.raises(ErroPainel) as e:
        consulta.criar_trabalho(corpo)
    assert e.value.status_http == 400
