"""Placa CP0001 sem Wi-Fi (firmware CP0001_BLE_PAX): rotas /confrapag/ble usadas pela PAX como ponte.

- a chave da placa so sai para PAX do mesmo cliente, e e' sempre a mesma ate o painel trocar;
- os eventos que a PAX traz passam pelo mesmo processamento do MQTT (ficha, pelucia, STATUS);
- lixo nos eventos e' ignorado.
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/compactpay-test-ble.db")
os.environ["START_MQTT_WORKER"] = "false"
os.environ["START_COMMAND_QUEUE_WORKER"] = "false"
os.environ["START_RETENTION_WORKER"] = "false"
os.environ.setdefault("SECRET_KEY", "test-secret-key")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient

from app.core.security import get_password_hash
from app.db.base import Base
from app.db.session import SessionLocal, engine
from app.main import app
from app.models.confrapag import TerminalConfrapag
from app.models.confrapag_ble import ChaveBlePlaca, EstadoBlePlaca
from app.models.models import Cliente, EventoTipo, HistoricoOperacao, Maquina, Transacao, UserRole, Usuario, VendaPagamento

Base.metadata.create_all(bind=engine)

IDS = {}


def _setup():
    db = SessionLocal()
    try:
        a = Cliente(nome_empresa="BLE A", email_contato="a@ble.test", api_key="k-ble-a", cnpj="12.345.678/0001-90")
        b = Cliente(nome_empresa="BLE B", email_contato="b@ble.test", api_key="k-ble-b", cnpj="98.765.432/0001-10")
        db.add_all([a, b])
        db.commit()
        db.add_all([
            Maquina(id_hardware="BLE-1", nome_local="Grua BLE", cliente_id=a.id, banco_pagamento="confrapag_sdk",
                    pulse_value="2", pulse_quantity="1", pulse_credit="150", ultimo_sinal=None),
            Maquina(id_hardware="BLE-B", nome_local="Grua B", cliente_id=b.id, banco_pagamento="confrapag_sdk"),
        ])
        db.add(Usuario(email="admin@ble.test", hashed_password=get_password_hash("123456"), role=UserRole.admin))
        db.commit()
        IDS["a"], IDS["b"] = a.id, b.id
    finally:
        db.close()


@pytest.fixture(scope="module", autouse=True)
def dados():
    _setup()
    yield


def _login(client, email="admin@ble.test"):
    token = client.post("/api/v1/login", data={"username": email, "password": "123456"}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def _terminal(client, cliente):
    resp = client.post("/api/v1/confrapag/terminais", json={"nome": "PAX BLE", "cliente_id": IDS[cliente]},
                       headers=_login(client))
    assert resp.status_code == 200, resp.text
    return {"X-Terminal-Key": resp.json()["chave"]}


def test_chave_estavel_e_config_do_painel():
    with TestClient(app) as client:
        pax = _terminal(client, "a")
        r1 = client.get("/api/v1/confrapag/ble/maquinas/BLE-1", headers=pax)
        assert r1.status_code == 200, r1.text
        dados = r1.json()
        assert len(dados["chave"]) == 64
        assert dados["config"] == {"pulse_value": "2", "pulse_quantity": "1", "pulse_credit": "150"}
        # Outra PAX do mesmo cliente recebe a mesma chave (a placa so tem uma).
        r2 = client.get("/api/v1/confrapag/ble/maquinas/BLE-1", headers=_terminal(client, "a"))
        assert r2.json()["chave"] == dados["chave"]


def test_pax_de_outro_cliente_nao_ve_a_chave():
    with TestClient(app) as client:
        assert client.get("/api/v1/confrapag/ble/maquinas/BLE-1", headers=_terminal(client, "b")).status_code == 404
        assert client.get("/api/v1/confrapag/ble/maquinas/BLE-1").status_code == 401


def test_painel_troca_a_chave():
    with TestClient(app) as client:
        pax = _terminal(client, "a")
        antiga = client.get("/api/v1/confrapag/ble/maquinas/BLE-1", headers=pax).json()["chave"]
        resp = client.delete("/api/v1/confrapag/ble/maquinas/BLE-1/chave", headers=_login(client))
        assert resp.status_code == 200 and resp.json()["apagada"] is True
        nova = client.get("/api/v1/confrapag/ble/maquinas/BLE-1", headers=pax).json()["chave"]
        assert nova != antiga


def test_eventos_passam_pelo_processamento_do_mqtt():
    with TestClient(app) as client:
        pax = _terminal(client, "a")
        resp = client.post(
            "/api/v1/confrapag/ble/maquinas/BLE-1/eventos",
            json={"eventos": [
                "STATUS|ONLINE|fw=ble_pax_1.0.0|bt=1",
                # OUT antes das fichas: logo depois de uma ficha o filtro anti-ruido o ignoraria.
                "PELUCIA ENTREGUE (OUT)",
                "MOEDA DETECTADA (IN)",
                "MOEDA DETECTADA (IN)",
                "qualquer coisa",
                "STATUS|X\nY",
            ]},
            headers=pax,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["processados"] == 4
        assert resp.json()["ignorados"] == 2
        db = SessionLocal()
        try:
            maquina = db.query(Maquina).filter(Maquina.id_hardware == "BLE-1").first()
            assert maquina.firmware_version == "ble_pax_1.0.0"
            assert maquina.ultimo_sinal and (datetime.utcnow() - maquina.ultimo_sinal).total_seconds() < 60
            entradas = db.query(Transacao).filter(Transacao.maquina_id == "BLE-1", Transacao.valor == 1.0).count()
            saidas = db.query(Transacao).filter(Transacao.maquina_id == "BLE-1", Transacao.valor == 0.0).count()
            assert entradas == 2
            assert saidas == 1
        finally:
            db.close()


def test_pax_nao_manda_evento_para_maquina_de_outro_cliente():
    with TestClient(app) as client:
        resp = client.post("/api/v1/confrapag/ble/maquinas/BLE-B/eventos",
                           json={"eventos": ["MOEDA DETECTADA (IN)"]}, headers=_terminal(client, "a"))
        assert resp.status_code == 404
        db = SessionLocal()
        try:
            assert db.query(HistoricoOperacao).filter(HistoricoOperacao.maquina_id == "BLE-B").count() == 0
            assert db.query(ChaveBlePlaca).filter(ChaveBlePlaca.maquina_id == "BLE-B").count() == 0
        finally:
            db.close()


def test_estado_bluetooth_registra_troca_e_diz_quem_caiu():
    with TestClient(app) as client:
        pax = _terminal(client, "a")
        admin = _login(client)
        url = "/api/v1/confrapag/ble/maquinas/BLE-1/estado"

        r = client.post(url, json={"conectada": True, "rssi": -60, "firmware": "ble_pax_1.0.0"}, headers=pax)
        assert r.status_code == 200, r.text
        assert r.json()["mudou"] is True
        # Mesmo estado de novo (a cada minuto): nao enche o historico.
        assert client.post(url, json={"conectada": True, "rssi": -70}, headers=pax).json()["mudou"] is False

        # Placa online (sinal recente) + PAX falando + conectada = ok.
        client.post("/api/v1/confrapag/ble/maquinas/BLE-1/eventos",
                    json={"eventos": ["STATUS|ONLINE|fw=ble_pax_1.0.0|bt=1"]}, headers=pax)
        status = {s["maquina_id"]: s for s in client.get(
            f"/api/v1/confrapag/ble/status?cliente_id={IDS['a']}", headers=admin).json()}
        assert status["BLE-1"]["situacao"] == "ok"
        assert status["BLE-1"]["rssi"] == -70 and status["BLE-1"]["qualidade"] == 60

        # Bluetooth caiu com a PAX funcionando: culpa da placa.
        assert client.post(url, json={"conectada": False, "motivo": "conexão caiu"}, headers=pax).json()["mudou"] is True
        status = {s["maquina_id"]: s for s in client.get(
            f"/api/v1/confrapag/ble/status?cliente_id={IDS['a']}", headers=admin).json()}
        assert status["BLE-1"]["situacao"] == "placa_desconectada"
        assert status["BLE-1"]["rssi"] is None

        db = SessionLocal()
        try:
            descricoes = [h.descricao for h in db.query(HistoricoOperacao)
                          .filter(HistoricoOperacao.maquina_id == "BLE-1", HistoricoOperacao.descricao.like("Bluetooth:%"))]
            assert len(descricoes) == 2
            assert "desconectada" in descricoes[-1]
            # PAX sumiu (ultimo contato velho): culpa da PAX, nao da placa.
            terminal = db.query(TerminalConfrapag).filter(TerminalConfrapag.chave_hash.isnot(None)).order_by(TerminalConfrapag.id.desc()).first()
            terminal.ultimo_uso_em = datetime(2020, 1, 1)
            db.query(Maquina).filter(Maquina.id_hardware == "BLE-1").one().ultimo_sinal = datetime(2020, 1, 1)
            db.commit()
        finally:
            db.close()
        status = {s["maquina_id"]: s for s in client.get(
            f"/api/v1/confrapag/ble/status?cliente_id={IDS['a']}", headers=admin).json()}
        assert status["BLE-1"]["situacao"] == "pax_sem_contato"


def test_status_bluetooth_so_do_proprio_cliente():
    with TestClient(app) as client:
        client.get("/api/v1/confrapag/ble/maquinas/BLE-B", headers=_terminal(client, "b"))
        lista = client.get(f"/api/v1/confrapag/ble/status?cliente_id={IDS['a']}", headers=_login(client)).json()
        assert all(s["maquina_id"] != "BLE-B" for s in lista)


def test_status_sem_aviso_de_estado_usa_sinal_da_placa():
    """App 1.1.0 nao manda /estado: placa online pela PAX = conectada, nao "maquininha sem contato"."""
    db = SessionLocal()
    try:
        db.query(EstadoBlePlaca).filter(EstadoBlePlaca.maquina_id == "BLE-1").delete()
        db.commit()
    finally:
        db.close()
    with TestClient(app) as client:
        pax = _terminal(client, "a")
        client.post("/api/v1/confrapag/ble/maquinas/BLE-1/eventos",
                    json={"eventos": ["STATUS|ONLINE|fw=ble_pax_1.0.0|bt=1"]}, headers=pax)
        status = {s["maquina_id"]: s for s in client.get(
            f"/api/v1/confrapag/ble/status?cliente_id={IDS['a']}", headers=_login(client)).json()}
        assert status["BLE-1"]["situacao"] == "ok"
        assert status["BLE-1"]["conectada"] is True


def test_atualizacao_de_firmware_vai_pela_pax():
    """Pedido do painel (mesmos campos da rota /atualizacao) chega na PAX; o progresso volta
    pelos STATUS UPDATE_* e a versao nova no ONLINE conclui."""
    db = SessionLocal()
    try:
        maquina = db.query(Maquina).filter(Maquina.id_hardware == "BLE-1").one()
        maquina.firmware_version = "ble_pax_1.1.0"
        maquina.firmware_update_status = "sent"
        maquina.firmware_update_url = "https://exemplo/firmware-files/ble_pax_1.2.0.bin"
        maquina.firmware_update_command_id = "cmd-ota-1"
        maquina.firmware_target_version = "BLE 1.2.0"
        maquina.firmware_update_requested_at = datetime.utcnow()
        db.commit()
    finally:
        db.close()
    with TestClient(app) as client:
        pax = _terminal(client, "a")
        dados = client.get("/api/v1/confrapag/ble/maquinas/BLE-1?ota=1", headers=pax).json()
        assert dados["atualizacao"] == {
            "command_id": "cmd-ota-1",
            "url": "https://exemplo/firmware-files/ble_pax_1.2.0.bin",
            "versao": "BLE 1.2.0",
        }
        url = "/api/v1/confrapag/ble/maquinas/BLE-1/eventos"
        client.post(url, json={"eventos": ["STATUS|UPDATE_INICIADO|cmd=cmd-ota-1|url=https://exemplo/x.bin"]}, headers=pax)
        client.post(url, json={"eventos": ["STATUS|UPDATE_PROGRESSO|cmd=cmd-ota-1|percent=40"]}, headers=pax)
        db = SessionLocal()
        try:
            maquina = db.query(Maquina).filter(Maquina.id_hardware == "BLE-1").one()
            assert maquina.firmware_update_status == "downloading"
            assert maquina.firmware_update_progress == 40
        finally:
            db.close()
        # Ainda pendente (PAX reiniciou no meio): continua sendo entregue para tentar de novo.
        assert client.get("/api/v1/confrapag/ble/maquinas/BLE-1?ota=1", headers=pax).json()["atualizacao"] is not None

        client.post(url, json={"eventos": ["STATUS|UPDATE_OK|cmd=cmd-ota-1"]}, headers=pax)
        client.post(url, json={"eventos": ["STATUS|ONLINE|fw=ble_pax_1.2.0|bt=1"]}, headers=pax)
        db = SessionLocal()
        try:
            maquina = db.query(Maquina).filter(Maquina.id_hardware == "BLE-1").one()
            assert maquina.firmware_update_status == "updated"
            assert maquina.firmware_version == "ble_pax_1.2.0"
        finally:
            db.close()
        assert client.get("/api/v1/confrapag/ble/maquinas/BLE-1?ota=1", headers=pax).json()["atualizacao"] is None


def test_aviso_whatsapp_diz_a_causa_nas_placas_bluetooth():
    from app.services.confrapag_ble import diagnosticos_para_alerta
    from app.services.whatsapp_alertas import valores_grupo

    db = SessionLocal()
    try:
        db.query(EstadoBlePlaca).filter(EstadoBlePlaca.maquina_id == "BLE-1").delete()
        db.commit()
    finally:
        db.close()
    with TestClient(app) as client:
        pax = _terminal(client, "a")
        client.get("/api/v1/confrapag/ble/maquinas/BLE-1", headers=pax)  # cria a chave (placa Bluetooth)
        # PAX conta que a placa caiu e continua falando com o sistema.
        client.post("/api/v1/confrapag/ble/maquinas/BLE-1/estado", json={"conectada": False}, headers=pax)
    db = SessionLocal()
    try:
        maquina = db.query(Maquina).filter(Maquina.id_hardware == "BLE-1").one()
        maquina.ultimo_sinal = datetime.utcnow() - timedelta(hours=2)
        db.commit()
        causas = diagnosticos_para_alerta(db, [maquina])
        assert "placa desligada" in causas["BLE-1"]
        texto = valores_grupo(None, [(maquina, maquina.ultimo_sinal)], datetime.utcnow(), "offline", causas)["maquinas"]
        assert "placa desligada ou fora do alcance da maquininha" in texto
        # Sem causas (outras maquinas): linha igual a de antes.
        assert "Bluetooth" not in valores_grupo(None, [(maquina, maquina.ultimo_sinal)], datetime.utcnow(), "offline")["maquinas"]
    finally:
        db.close()


def test_atualizacao_com_app_antigo_falha_na_hora():
    db = SessionLocal()
    try:
        maquina = db.query(Maquina).filter(Maquina.id_hardware == "BLE-1").one()
        maquina.firmware_update_status = "sent"
        maquina.firmware_update_url = "https://exemplo/firmware-files/ble.bin"
        maquina.firmware_update_command_id = "cmd-ota-antigo"
        maquina.firmware_update_requested_at = datetime.utcnow()
        maquina.firmware_update_error = None
        db.commit()
    finally:
        db.close()
    with TestClient(app) as client:
        # App 1.1.0: GET sem ota=1.
        dados = client.get("/api/v1/confrapag/ble/maquinas/BLE-1", headers=_terminal(client, "a")).json()
        assert dados["atualizacao"] is None
    db = SessionLocal()
    try:
        maquina = db.query(Maquina).filter(Maquina.id_hardware == "BLE-1").one()
        assert maquina.firmware_update_status == "failed"
        assert "1.1.1" in maquina.firmware_update_error
    finally:
        db.close()


def test_fichas_guardadas_entram_com_o_horario_real():
    db = SessionLocal()
    try:
        # Fichas de outros testes acabaram de marcar credito: o filtro ignoraria a pelucia.
        db.query(Maquina).filter(Maquina.id_hardware == "BLE-1").one().credito_liberado_em = None
        db.commit()
    finally:
        db.close()
    with TestClient(app) as client:
        pax = _terminal(client, "a")
        r = client.post(
            "/api/v1/confrapag/ble/maquinas/BLE-1/eventos",
            json={
                "eventos": ["PELUCIA ENTREGUE (OUT)", "MOEDA DETECTADA (IN)", "MOEDA DETECTADA (IN)"],
                "idades": [3600, 7200, 5],
            },
            headers=pax,
        )
        assert r.json()["processados"] == 3
    db = SessionLocal()
    try:
        agora = datetime.utcnow()
        fichas = (
            db.query(Transacao)
            .filter(Transacao.maquina_id == "BLE-1", Transacao.tipo == EventoTipo.in_flux)
            .order_by(Transacao.id.desc())
            .limit(2)
            .all()
        )
        recente, antiga = fichas[0], fichas[1]
        assert abs((agora - antiga.data_hora).total_seconds() - 7200) < 60
        assert (agora - recente.data_hora).total_seconds() < 60  # 5 s: fica com a hora da chegada
        venda = db.query(VendaPagamento).filter(VendaPagamento.transacao_id == antiga.id).one()
        assert venda.created_at == antiga.data_hora
        pelucia = (
            db.query(Transacao)
            .filter(Transacao.maquina_id == "BLE-1", Transacao.tipo == EventoTipo.out_flux)
            .order_by(Transacao.id.desc())
            .first()
        )
        assert abs((agora - pelucia.data_hora).total_seconds() - 3600) < 60
    finally:
        db.close()
