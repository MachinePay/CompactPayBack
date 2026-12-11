import datetime

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String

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
