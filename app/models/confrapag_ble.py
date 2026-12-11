import datetime

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String

from app.db.base import Base


class ChaveBlePlaca(Base):
    """Chave da placa CP0001 sem Wi-Fi (firmware CP0001_BLE_PAX), banco "confrapag_sdk".

    A maquininha PAX conversa com a placa por Bluetooth e assina cada pulso com esta chave
    (HMAC-SHA256). A placa recebe a mesma chave no pareamento feito pela PAX. Uma chave por
    placa; apagar (painel) obriga a parear de novo."""
    __tablename__ = "chaves_ble_placa"
    id = Column(Integer, primary_key=True)
    maquina_id = Column(String, ForeignKey("maquinas.id_hardware"), unique=True, index=True, nullable=False)
    cliente_id = Column(Integer, ForeignKey("clientes.id"), index=True, nullable=False)
    chave_hex = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    entregue_em = Column(DateTime, nullable=True)  # ultima vez que uma PAX buscou


class EstadoBlePlaca(Base):
    """Situacao da conexao Bluetooth placa <-> PAX, contada pela propria PAX.

    Separado do ultimo_sinal da maquina: aqui fica se a placa esta conectada a maquininha,
    o sinal (RSSI) e desde quando. Junto com o ultimo contato da PAX (terminal.ultimo_uso_em)
    o painel diz quem caiu: a placa (PAX falando, Bluetooth caido) ou a PAX (sem contato)."""
    __tablename__ = "estados_ble_placa"
    id = Column(Integer, primary_key=True)
    maquina_id = Column(String, ForeignKey("maquinas.id_hardware"), unique=True, index=True, nullable=False)
    terminal_id = Column(Integer, ForeignKey("terminais_confrapag.id"), nullable=True)
    conectada = Column(Boolean, default=False, nullable=False)
    rssi = Column(Integer, nullable=True)
    firmware = Column(String, nullable=True)
    motivo = Column(String, nullable=True)
    desde = Column(DateTime, nullable=True)  # desde quando esta conectada/desconectada
    atualizado_em = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
