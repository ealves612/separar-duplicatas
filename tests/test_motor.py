import fcntl
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from conftest import arvore, escrever
from separar_duplicatas import estado as estmod
from separar_duplicatas import metadata, motor, regras, seguranca
from separar_duplicatas.config import ErroConfig, carregar

SRC = str(Path(__file__).resolve().parents[1] / "src")
T_2019 = 1_557_000_000.0  # 2019-05-04 (mtime; não confiável)


# 1 -------------------------------------------------------------------------
def test_importa_todos_os_modulos_sem_pillow():
    codigo = (
        "import sys, pkgutil, importlib\n"
        "sys.modules['PIL'] = None\n"
        "import separar_duplicatas as p\n"
        "for m in pkgutil.walk_packages(p.__path__, 'separar_duplicatas.'):\n"
        "    importlib.import_module(m.name)\n"
        "from separar_duplicatas import metadata\n"
        "assert not metadata.PILLOW_DISPONIVEL\n"
    )
    r = subprocess.run([sys.executable, "-c", codigo], env={**os.environ, "PYTHONPATH": SRC},
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# 2 -------------------------------------------------------------------------
def test_simulacao_nao_altera_nada(cen_reserva):
    escrever(cen_reserva.canon / "2019/05/04/a.jpg", b"AAA")
    escrever(cen_reserva.orig / "x/a.jpg", b"AAA")
    escrever(cen_reserva.orig / "x/novo.jpg", b"NOVO")
    escrever(cen_reserva.reserva / "r.jpg", b"R")
    antes = [arvore(p) for p in (cen_reserva.canon, cen_reserva.orig, cen_reserva.reserva)]
    assert cen_reserva.executar(aplicar=False) == 0
    depois = [arvore(p) for p in (cen_reserva.canon, cen_reserva.orig, cen_reserva.reserva)]
    assert antes == depois
    assert cen_reserva.banco().execute("SELECT COUNT(*) FROM feito").fetchone()[0] == 0
    assert (cen_reserva.estado / "plano.json").exists()


# 3 -------------------------------------------------------------------------
def test_duplicata_e_nova(cen):
    escrever(cen.canon / "2019/05/04/a.jpg", b"AAA")
    escrever(cen.orig / "pasta/a.jpg", b"AAA")
    escrever(cen.orig / "pasta/novo.jpg", b"NOVO-CONTEUDO", T_2019)
    assert cen.executar("origem") == 0
    assert (cen.orig / "Duplicatas/pasta/a.jpg").read_bytes() == b"AAA"
    assert (cen.orig / "Lixeira/pasta/novo.jpg").read_bytes() == b"NOVO-CONTEUDO"
    assert not (cen.orig / "pasta/novo.jpg").exists()
    assert (cen.canon / "Sem data/novo.jpg").read_bytes() == b"NOVO-CONTEUDO"
    assert not list((cen.canon / motor.PASTA_STAGING).glob("*.part"))


def test_data_do_nome_vai_para_pasta_datada(cen):
    escrever(cen.orig / "IMG_20200315_101010.jpg", b"X1")
    assert cen.executar("origem") == 0
    assert (cen.canon / "2020/03/15/IMG_20200315_101010.jpg").exists()


# 4 -------------------------------------------------------------------------
def test_colisao_de_nome(cen):
    escrever(cen.canon / "Sem data/f.jpg", b"EXISTENTE")
    escrever(cen.orig / "a/f.jpg", b"UM")
    escrever(cen.orig / "b/f.jpg", b"DOIS")
    assert cen.executar("origem", workers=1) == 0
    nomes = {p.name: p.read_bytes() for p in (cen.canon / "Sem data").iterdir()}
    assert nomes == {"f.jpg": b"EXISTENTE", "f_1.jpg": b"UM", "f_2.jpg": b"DOIS"}


# 5 -------------------------------------------------------------------------
def test_falha_na_lixeira_e_retomada(cen, monkeypatch):
    escrever(cen.orig / "p/novo.jpg", b"NOVO")
    real = motor.mover_no_volume

    def falha(raiz, pasta_nome, *a, **k):
        if pasta_nome == regras.PASTA_LIXEIRA:
            raise OSError(5, "Erro simulado")
        return real(raiz, pasta_nome, *a, **k)
    monkeypatch.setattr(motor, "mover_no_volume", falha)
    assert cen.executar("origem") == 1
    db = cen.banco()
    assert db.execute("SELECT acao, destino FROM feito").fetchall() == [("lixeira_pendente", "Sem data/novo.jpg")]
    assert (cen.orig / "p/novo.jpg").exists()
    monkeypatch.setattr(motor, "mover_no_volume", real)
    assert cen.executar("origem") == 0
    assert db.execute("SELECT acao FROM feito").fetchall() == [("na_lixeira",)]
    assert (cen.orig / "Lixeira/p/novo.jpg").exists()
    assert not (cen.orig / "Duplicatas").exists()
    assert db.execute("SELECT COUNT(*) FROM feito WHERE acao='copiado_canonico' AND erro<>''").fetchone()[0] == 0


# 6 -------------------------------------------------------------------------
def test_copia_corrompida(cen, monkeypatch):
    escrever(cen.orig / "novo.jpg", b"CONTEUDO")
    real = motor.sha256_arquivo

    def falso(caminho, parar=None):
        if motor.PASTA_STAGING in str(caminho):
            return "0" * 64
        return real(caminho, parar)
    monkeypatch.setattr(motor, "sha256_arquivo", falso)
    assert cen.executar("origem") == 1
    assert (cen.orig / "novo.jpg").read_bytes() == b"CONTEUDO"
    assert not list((cen.canon / motor.PASTA_STAGING).glob("*"))
    assert not (cen.canon / "Sem data").exists() or not list((cen.canon / "Sem data").iterdir())
    assert cen.banco().execute("SELECT acao FROM feito").fetchall() == [("erro",)]


# 7 -------------------------------------------------------------------------
def test_symlink_e_outro_dispositivo(cen, monkeypatch):
    escrever(cen.orig / "real.jpg", b"REAL")
    (cen.orig / "link.jpg").symlink_to(cen.orig / "real.jpg")
    escrever(cen.orig / "outro/disp.jpg", b"DISP")
    real = motor._dev_do_entry
    monkeypatch.setattr(motor, "_dev_do_entry",
                        lambda e: -1 if e.name in ("outro", "disp.jpg") else real(e))
    rels = sorted(r for _, r, _, _ in motor.varrer(cen.orig, frozenset({".jpg"})))
    assert rels == ["real.jpg"]


# 8 -------------------------------------------------------------------------
@pytest.mark.parametrize("p", ["/", "/boot", "/boot/efi", "/home"])
def test_validar_raiz_recusa_sistema(p):
    with pytest.raises(seguranca.ErroSeguranca):
        seguranca.validar_raiz(p, permitir_disco_do_sistema=True)


def test_validar_raiz_windows(tmp_path):
    (tmp_path / "Windows").mkdir()
    (tmp_path / "pagefile.sys").write_text("x")
    with pytest.raises(seguranca.ErroSeguranca):
        seguranca.validar_raiz(tmp_path, permitir_disco_do_sistema=True)


def test_validar_raiz_dispositivo_do_sistema(tmp_path):
    if os.stat(tmp_path).st_dev != os.stat("/").st_dev:
        pytest.skip("O diretório temporário não está no mesmo dispositivo de /.")
    with pytest.raises(seguranca.ErroSeguranca):
        seguranca.validar_raiz(tmp_path)  # padrão: recusa o mesmo st_dev de /
    assert seguranca.validar_raiz(tmp_path, permitir_disco_do_sistema=True) == tmp_path.resolve()


def test_estado_dentro_de_volume_codigo_2(cen):
    cfg = cen.cfg(estado=str(cen.canon / "estado"))
    assert motor.executar(cfg, aplicar=False, saida=lambda m: None) == 2
    assert not (cen.canon / "estado").exists()


def test_volumes_aninhados_codigo_2(cen):
    cfg = cen.cfg(origens=[{"caminho": str(cen.canon / "sub")}])
    (cen.canon / "sub").mkdir()
    assert motor.executar(cfg, aplicar=False, saida=lambda m: None) == 2


def test_config_chave_desconhecida(cen):
    with pytest.raises(ErroConfig):
        from separar_duplicatas.config import de_dicionario
        de_dicionario({"nome": "x", "estado": "/tmp/x", "canonicoo": {}})


# 9 -------------------------------------------------------------------------
def test_pastas_fora_do_indice(cen):
    for rel in ("_Lixeira_revisar/a.jpg", "Duplicatas/a.jpg", "Lixeira/a.jpg", "Entrada/a.jpg",
                ".separar_duplicatas_staging/a.jpg", ".oculto/a.jpg"):
        escrever(cen.canon / rel, b"MESMA")
    escrever(cen.orig / "a.jpg", b"MESMA")
    assert cen.executar("origem") == 0
    assert (cen.canon / "Sem data/a.jpg").read_bytes() == b"MESMA"
    assert not (cen.orig / "Duplicatas").exists()


def test_classe_canonica():
    c = regras.classe_canonica
    assert c("2019/05/03/x.jpg") == "canonico"
    assert c("Sem data/x/y.jpg") == "canonico"
    assert c("2019/13/03/x.jpg") == "fora_do_padrao"
    assert c("2019/05/x.jpg") == "fora_do_padrao"
    assert c("_Lixeira_revisar/a.jpg") == "lixeira_revisar"
    assert c("Entrada/2019/05/03/a.jpg") == "ignorar"
    assert c(".x/a.jpg") == "ignorar"


# 10 ------------------------------------------------------------------------
def test_extras(cen_reserva):
    for rel in ("2019/05/04/b.jpg", "2019/05/04/c.jpg", "2020/01/01/a.jpg"):
        escrever(cen_reserva.canon / rel, b"TRES")
    escrever(cen_reserva.canon / "_Lixeira_revisar/z.jpg", b"SO-REVISAR")
    assert cen_reserva.executar("extras") == 0
    assert (cen_reserva.canon / "2019/05/04/b.jpg").exists()
    assert not (cen_reserva.canon / "2019/05/04/c.jpg").exists()
    assert not (cen_reserva.canon / "2020/01/01/a.jpg").exists()
    assert (cen_reserva.reserva / "Entrada/2019/05/04/c.jpg").read_bytes() == b"TRES"
    assert (cen_reserva.reserva / "Entrada/2020/01/01/a.jpg").read_bytes() == b"TRES"
    assert (cen_reserva.canon / "_Lixeira_revisar/z.jpg").exists()
    assert (cen_reserva.canon / "2019").is_dir()


def test_extras_falha_na_remocao_preserva_copia_reservada(cen_reserva, monkeypatch):
    for rel in ("2019/05/04/b.jpg", "2019/05/04/c.jpg"):
        escrever(cen_reserva.canon / rel, b"TRES")
    real = os.remove

    def falha(p, *a, **k):
        if str(p).endswith("c.jpg"):
            raise OSError(5, "Erro simulado")
        return real(p, *a, **k)
    monkeypatch.setattr(motor.os, "remove", falha)
    assert cen_reserva.executar("extras") == 1
    db = cen_reserva.banco()
    assert db.execute("SELECT acao FROM feito WHERE fase='extras'").fetchall() == [("copiado_reserva",)]
    assert (cen_reserva.canon / "2019/05/04/c.jpg").exists()
    monkeypatch.setattr(motor.os, "remove", real)
    assert cen_reserva.executar("extras") == 0
    assert not (cen_reserva.canon / "2019/05/04/c.jpg").exists()
    assert (cen_reserva.reserva / "Entrada/2019/05/04/c.jpg").read_bytes() == b"TRES"
    assert not (cen_reserva.reserva / "Entrada/2019/05/04/c_1.jpg").exists()
    assert db.execute("SELECT acao FROM feito WHERE fase='extras'").fetchall() == [("removido_canonico",)]


def test_extras_sem_reserva_codigo_2(cen):
    assert cen.executar("extras") == 2


# 11 ------------------------------------------------------------------------
def test_espaco_insuficiente(cen, monkeypatch):
    escrever(cen.orig / "novo.jpg", b"X" * 1000)
    monkeypatch.setattr(seguranca, "espaco_livre", lambda p: 1040)  # < 1000 × 1,05
    assert cen.executar("origem") == 3
    assert (cen.orig / "novo.jpg").exists()
    assert not list(cen.canon.rglob("*.jpg"))


# 12 ------------------------------------------------------------------------
def test_parada_e_retomada(cen, monkeypatch):
    for i in range(4):
        escrever(cen.orig / ("n%d.jpg" % i), b"conteudo-%d" % i)
    parar = threading.Event()
    real = motor.copiar_atomico
    chamadas = []

    def espia(*a, **k):
        r = real(*a, **k)
        chamadas.append(a[0])
        parar.set()  # equivale ao SIGTERM
        return r
    monkeypatch.setattr(motor, "copiar_atomico", espia)
    assert cen.executar("origem", workers=1, parar=parar) == 3
    assert len(chamadas) == 1
    assert not list((cen.canon / motor.PASTA_STAGING).glob("*.part"))
    monkeypatch.setattr(motor, "copiar_atomico", lambda *a, **k: chamadas.append(a[0]) or real(*a, **k))
    assert cen.executar("origem", workers=1) == 0
    assert len(chamadas) == 4 and len(set(chamadas)) == 4  # nada recopiado
    assert len(list((cen.canon / "Sem data").iterdir())) == 4


def test_parada_no_meio_da_copia_apaga_part(cen, monkeypatch):
    escrever(cen.orig / "grande.jpg", b"G" * 5000)
    monkeypatch.setattr(motor, "BUF", 1000)
    parar = threading.Event()
    real = os.fsync

    n = {"i": 0}

    class Hook:
        pass
    orig_hash = motor.sha256_arquivo

    def hash_e_para(c, p=None):
        r = orig_hash(c, p)
        if motor.PASTA_STAGING not in str(c):
            parar.set()
        return r
    monkeypatch.setattr(motor, "sha256_arquivo", hash_e_para)
    assert cen.executar("origem", parar=parar) == 3
    assert (cen.orig / "grande.jpg").exists()
    assert not list((cen.canon / motor.PASTA_STAGING).glob("*.part"))


# 13 ------------------------------------------------------------------------
def test_trava_ocupada(cen):
    cen.estado.mkdir(parents=True)
    fd = os.open(cen.estado / "trava", os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        msgs = []
        assert motor.executar(cen.cfg(), aplicar=False, saida=msgs.append) == 3
        assert "Outro processo já usa este diretório de estado" in msgs[0]
    finally:
        os.close(fd)


def test_orfaos_do_staging_sao_apagados(cen):
    escrever(cen.canon / motor.PASTA_STAGING / "velho.part", b"x")
    assert cen.executar("origem") == 0
    assert not list((cen.canon / motor.PASTA_STAGING).glob("*.part"))


# 14 ------------------------------------------------------------------------
def test_tudo_indexa_canonico_uma_vez(cen_reserva, monkeypatch):
    escrever(cen_reserva.canon / "2019/05/04/a.jpg", b"AAA")
    escrever(cen_reserva.orig / "n.jpg", b"NOVO")
    escrever(cen_reserva.reserva / "r.jpg", b"RES")
    assert cen_reserva.executar("tudo") == 0
    assert motor.CONTADORES["varreduras_canonico"] == 1
    assert motor.CONTADORES["hash_canonico"] == 1  # só o a.jpg (os novos entram pelo índice em memória)
    # segunda execução: dest_arq reaproveitado, nenhum arquivo do canônico relido
    assert cen_reserva.executar("tudo") == 0
    assert motor.CONTADORES["varreduras_canonico"] == 1
    assert motor.CONTADORES["hash_canonico"] == 0


# 16 ------------------------------------------------------------------------
def test_limpar_pastas_vazias(cen_reserva, tmp_path):
    for raiz in (cen_reserva.orig, cen_reserva.reserva, cen_reserva.canon):
        (raiz / "vazia/aninhada").mkdir(parents=True)
        for n in ("Duplicatas", "Lixeira", "Entrada", ".separar_duplicatas_staging", ".oculta"):
            (raiz / n / "sub").mkdir(parents=True)
    assert motor.limpar_pastas_vazias(cen_reserva.orig) == 2
    assert motor.limpar_pastas_vazias(cen_reserva.reserva) == 2
    assert not (cen_reserva.orig / "vazia").exists() and not (cen_reserva.reserva / "vazia").exists()
    for n in ("Duplicatas", "Lixeira", "Entrada", ".separar_duplicatas_staging"):
        assert (cen_reserva.orig / n / "sub").is_dir()
    assert cen_reserva.orig.is_dir()


def test_execucao_limpa_origem_mas_nao_o_canonico(cen):
    escrever(cen.orig / "a/b/novo.jpg", b"N")
    (cen.canon / "2001/01/01").mkdir(parents=True)
    assert cen.executar("origem") == 0
    assert not (cen.orig / "a").exists()
    assert (cen.canon / "2001/01/01").is_dir()
    assert (cen.orig / "Lixeira/a/b/novo.jpg").exists()


# 17 ------------------------------------------------------------------------
def test_estado_sql_so_por_mapa(tmp_path):
    est = estmod.Estado(tmp_path)
    with pytest.raises(ValueError):
        est.cache_obter("feito; DROP TABLE feito", "x")
    with pytest.raises(ValueError):
        est.cache_gravar("catalogo", "x")
    with pytest.raises(ValueError):
        estmod.sql_cache("%s")
    est.cache_gravar("sha_cache", "/a", 1, 2.0, "ab")
    assert est.cache_obter("sha_cache", "/a") == (1, 2.0, "ab")
    with pytest.raises(ValueError):
        est.feito_gravar("origem", "/a", "/", 1, "ab", "copiado_canonico", "x", "erro indevido")
    est.fechar()


def test_versao_de_esquema_diferente(tmp_path):
    import sqlite3
    con = sqlite3.connect(tmp_path / "estado.sqlite")
    con.execute("PRAGMA user_version = 9")
    con.commit()
    con.close()
    with pytest.raises(estmod.ErroEsquema):
        estmod.Estado(tmp_path)


# 15 ------------------------------------------------------------------------
class _Exif(dict):
    def get_ifd(self, tag):
        return {36867: "2020:01:02 03:04:05"}


class _Img:
    def __init__(self, exif):
        self._exif = exif

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def getexif(self):
        return self._exif


class _FakePIL:
    def __init__(self, exif=None):
        self.abertos = []
        self.exif = exif if exif is not None else _Exif({306: "x"})

    def open(self, caminho):
        self.abertos.append(caminho)
        return _Img(self.exif)


def test_data_exif_sidecar_nome_mtime(tmp_path, monkeypatch):
    f = escrever(tmp_path / "IMG_20100101_000000.jpg", b"x", T_2019)
    (tmp_path / "IMG_20100101_000000.jpg.json").write_text(
        json.dumps({"photoTakenTime": {"timestamp": "1700000000"}}))
    monkeypatch.setattr(metadata, "Image", _FakePIL())
    m = metadata.extrair(str(f))
    assert (m["fonte"], m["data"].year) == ("exif", 2020)
    monkeypatch.setattr(metadata, "Image", None)
    m = metadata.extrair(str(f))
    assert m["fonte"] == "sidecar" and m["data"].strftime("%d/%m/%Y") == "14/11/2023"
    (tmp_path / "IMG_20100101_000000.jpg.json").unlink()
    m = metadata.extrair(str(f))
    assert m["fonte"] == "nome" and m["data"].year == 2010 and m["confiavel"] == 1
    g = escrever(tmp_path / "foto.jpg", b"y", T_2019)
    m = metadata.extrair(str(g))
    assert m["fonte"] == "mtime" and m["confiavel"] == 0
    assert regras.pasta_data(m) == "Sem data"


def test_sidecar_sentinela_e_datas_invalidas(tmp_path, monkeypatch):
    f = escrever(tmp_path / "a.jpg", b"x")
    for ts in ("0", "1", "-1", "-5", "abc"):
        (tmp_path / "a.jpg.json").write_text(json.dumps({"photoTakenTime": {"timestamp": ts}}))
        assert metadata.extrair(str(f))["fonte"] == "mtime"
    assert metadata.data_do_nome("IMG_20231301_101010.jpg") is None  # mês 13
    assert metadata.data_do_nome("DSC1234.JPG") is None
    assert metadata.data_do_nome("WP_20131003_001.jpg").day == 3
    assert metadata.data_do_nome("WP_20131003_22_44_06_Smart.jpg").hour == 22
    assert metadata._parse_exif_dt("0000:00:00 00:00:00") is None
    class _ExifInvalido(_Exif):
        def get_ifd(self, tag):
            return {36867: "2021:13:45 00:00:00"}
    monkeypatch.setattr(metadata, "Image", _FakePIL(_ExifInvalido({306: "0000:00:00 00:00:00"})))
    assert metadata.extrair(str(f))["fonte"] == "mtime"  # EXIF inválido passa à próxima fonte


def test_raw_e_video_nao_chamam_pillow(tmp_path, monkeypatch):
    fake = _FakePIL()
    monkeypatch.setattr(metadata, "Image", fake)
    for n in ("a.NEF", "b.MP4", "c.mov"):
        metadata.extrair(str(escrever(tmp_path / n, b"x")))
    assert fake.abertos == []
    metadata.extrair(str(escrever(tmp_path / "d.jpg", b"x")))
    assert len(fake.abertos) == 1


# 20 ------------------------------------------------------------------------
def test_formatacao():
    assert regras.fmt_bytes(1_500_000_000) == "1,5 GB"
    assert regras.fmt_bytes(820_000_000) == "820,0 MB"
    assert regras.fmt_bytes(512) == "512 B"
    assert regras.fmt_duracao(45) == "45 s"
    assert regras.fmt_duracao(720) == "12 min"
    assert regras.fmt_duracao(3 * 3600 + 300) == "3 h 5 min"
    assert regras.fmt_duracao(2 * 86400 + 4 * 3600) == "2 d 4 h"
    import time
    ts = time.mktime((2026, 12, 10, 14, 3, 22, 0, 0, -1))
    assert regras.fmt_data(ts) == "10/12/2026 14:03:22"
    assert regras.fmt_data(ts, com_hora=False) == "10/12/2026"


def test_inventario_texto_em_portugues(cen):
    escrever(cen.canon / "2019/05/04/a.jpg", b"A")
    escrever(cen.orig / "n.jpg", b"N")
    escrever(cen.orig / "leia.txt", b"t")
    rel = motor.inventariar(cen.cfg())
    assert rel["bloqueios"] == []
    orig = [v for v in rel["volumes"] if v["papel"] == "origem"][0]
    assert orig["midia"]["arquivos"] == 1 and orig["nao_midia"]["arquivos"] == 1
    assert "Inventário" in motor.formatar_inventario(rel)
    assert not (cen.estado / "estado.sqlite").exists()


# ---- fuga por link simbólico / canônico ausente ------------------------------
def test_duplicatas_link_para_fora_nao_move(cen, tmp_path):
    escrever(cen.canon / "2019/05/04/a.jpg", b"AAA")
    escrever(cen.orig / "pasta/a.jpg", b"AAA")
    fora = tmp_path / "fora"
    fora.mkdir()
    (cen.orig / "Duplicatas").symlink_to(fora)
    assert cen.executar("origem") == 1
    assert (cen.orig / "pasta/a.jpg").read_bytes() == b"AAA"
    assert not list(fora.rglob("*"))


def test_pasta_de_data_link_para_fora_nao_copia(cen, tmp_path):
    escrever(cen.orig / "IMG_20200315_101010.jpg", b"NOVO")
    fora = tmp_path / "fora"
    fora.mkdir()
    (cen.canon / "2020").symlink_to(fora)
    assert cen.executar("origem") == 1
    assert (cen.orig / "IMG_20200315_101010.jpg").read_bytes() == b"NOVO"
    assert not list(fora.rglob("*"))
    assert not list((cen.canon / motor.PASTA_STAGING).glob("*.part"))


def test_duplicata_sem_canonico_fica_na_origem(cen, monkeypatch):
    escrever(cen.orig / "a/um.jpg", b"IGUAL")
    escrever(cen.orig / "b/dois.jpg", b"IGUAL")

    def falha(*a, **k):
        raise motor.ErroItem("falha simulada")
    monkeypatch.setattr(motor, "copiar_atomico", falha)
    assert cen.executar("origem", workers=1) == 1
    assert (cen.orig / "a/um.jpg").exists() and (cen.orig / "b/dois.jpg").exists()
    assert not (cen.orig / "Duplicatas").exists()
