"""Excluir o ultimo usuario de um cliente apaga o cliente tambem (some do
seletor "Escolha o cliente"). Se o cliente ainda tem outro usuario, fica."""
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/compactpay-test.db"
os.environ["START_MQTT_WORKER"] = "false"
os.environ["START_COMMAND_QUEUE_WORKER"] = "false"
os.environ["START_RETENTION_WORKER"] = "false"
os.environ["SECRET_KEY"] = "test-secret-key"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app.core.security import get_password_hash
from app.db.base import Base
from app.db.session import SessionLocal, engine
from app.models.models import Cliente, Maquina, UserRole, Usuario
from app.models.pontos import PontoGrupo
from app.models.whatsapp import WhatsappCliente
from app.main import app

Base.metadata.create_all(bind=engine)


def _setup():
    db = SessionLocal()
    try:
        so = Cliente(nome_empresa="So Um Usuario", email_contato="so@exc.test", api_key="k-exc-so")
        dois = Cliente(nome_empresa="Dois Usuarios", email_contato="dois@exc.test", api_key="k-exc-dois")
        db.add_all([so, dois])
        db.commit()
        db.add(Maquina(id_hardware="EXC-1", nome_local="Maq", cliente_id=so.id, ultimo_sinal=datetime.utcnow()))
        db.add(PontoGrupo(cliente_id=so.id, nome="Ponto"))
        db.add(WhatsappCliente(cliente_id=so.id, ativo=False))
        db.add(Usuario(email="admin@exc.test", hashed_password=get_password_hash("123456"), role=UserRole.admin))
        u_so = Usuario(email="u1@exc.test", hashed_password=get_password_hash("123456"),
                       role=UserRole.cliente, cliente_id=so.id)
        u_d1 = Usuario(email="d1@exc.test", hashed_password=get_password_hash("123456"),
                       role=UserRole.cliente, cliente_id=dois.id)
        u_d2 = Usuario(email="d2@exc.test", hashed_password=get_password_hash("123456"),
                       role=UserRole.cliente, cliente_id=dois.id)
        db.add_all([u_so, u_d1, u_d2])
        db.commit()
        return so.id, dois.id, u_so.id, u_d1.id
    finally:
        db.close()


def test_excluir_ultimo_usuario_apaga_cliente():
    so_id, dois_id, u_so, u_d1 = _setup()
    with TestClient(app) as client:
        token = client.post("/api/v1/login", data={"username": "admin@exc.test", "password": "123456"}).json()
        h = {"Authorization": f"Bearer {token['access_token']}"}

        r = client.delete(f"/api/v1/usuarios/{u_so}", headers=h)
        assert r.status_code == 200, r.text
        assert r.json()["cliente_excluido"] is True

        r = client.delete(f"/api/v1/usuarios/{u_d1}", headers=h)
        assert r.status_code == 200, r.text
        assert r.json()["cliente_excluido"] is False

        nomes = {c["nome_empresa"] for c in client.get("/api/v1/clientes", headers=h).json()}
        assert "So Um Usuario" not in nomes
        assert "Dois Usuarios" in nomes

    db = SessionLocal()
    try:
        assert db.get(Cliente, so_id) is None
        assert db.get(Cliente, dois_id) is not None
        assert db.query(Maquina).filter(Maquina.cliente_id == so_id).count() == 0
        assert db.query(PontoGrupo).filter(PontoGrupo.cliente_id == so_id).count() == 0
        assert db.get(WhatsappCliente, so_id) is None
    finally:
        db.close()


def test_toda_tabela_que_aponta_pro_cliente_esta_na_exclusao():
    """Tabela nova com ForeignKey("clientes.id") tem que entrar em
    TABELAS_DO_CLIENTE, senao excluir o cliente estoura IntegrityError."""
    from app.services.excluir_cliente import TABELAS_DO_CLIENTE

    tratadas = {modelo.__tablename__ for modelo in TABELAS_DO_CLIENTE} | {"usuarios", "maquinas"}
    faltando = sorted(
        tabela.name
        for tabela in Base.metadata.sorted_tables
        if tabela.name != "clientes"
        and any(fk.column.table.name == "clientes" for fk in tabela.foreign_keys)
        and tabela.name not in tratadas
    )
    assert faltando == []
