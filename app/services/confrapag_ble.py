"""Situacao das placas sem Wi-Fi (Bluetooth via maquininha PAX): quem caiu, placa ou PAX.

Usado pelo painel (GET /confrapag/ble/status) e pelos avisos de maquina offline no WhatsApp,
que para essas maquinas dizem a causa em vez de mandar conferir o Wi-Fi.
"""
from datetime import datetime

from sqlalchemy.orm import Session

from app.models.confrapag import TerminalConfrapag
from app.models.confrapag_ble import ChaveBlePlaca, EstadoBlePlaca
from app.models.models import Maquina
from app.services import confrapag as svc


def _qualidade_rssi(rssi: int | None) -> int | None:
    """RSSI do Bluetooth em %: -50 dBm ou melhor = 100, -100 dBm = 0."""
    if rssi is None:
        return None
    return max(0, min(100, int(round((rssi + 100) * 2))))


def situacao_bluetooth(db: Session, maquina: Maquina, estado: EstadoBlePlaca | None, terminal: TerminalConfrapag | None) -> dict:
    agora = datetime.utcnow()
    placa_online = svc.maquina_online(maquina)
    if terminal is not None:
        pax_visto_em = terminal.ultimo_uso_em
        pax_online = bool(pax_visto_em and agora - pax_visto_em < svc.PAX_ONLINE_JANELA)
    else:
        # App sem o aviso de estado (1.1.0): usa a PAX vinculada a maquina.
        pax_visto_em = None
        pax_online = svc.status_terminal_maquina(db, maquina)["online"]
    # O sinal "online" da placa so chega pela PAX conectada a ela por Bluetooth.
    pax_online = pax_online or placa_online
    # Sem aviso de estado, conectada = a placa mandou sinal recente.
    conectada = bool(estado.conectada) if estado is not None else placa_online
    if conectada and placa_online:
        situacao, descricao = "ok", "Placa conectada por Bluetooth a maquininha"
    elif not pax_online:
        situacao, descricao = "pax_sem_contato", "Maquininha sem contato com o sistema (desligada ou sem internet)"
    elif (estado is not None and not estado.conectada) or (estado is None and maquina.ultimo_sinal is not None):
        situacao, descricao = "placa_desconectada", "Placa desligada ou fora do alcance do Bluetooth (maquininha funcionando)"
    else:
        situacao, descricao = "aguardando", "Aguardando a maquininha conectar na placa"
    return {
        "maquina_id": maquina.id_hardware,
        "situacao": situacao,
        "descricao": descricao,
        "conectada": conectada,
        "rssi": estado.rssi if estado and conectada else None,
        "qualidade": _qualidade_rssi(estado.rssi) if estado and conectada else None,
        "firmware": estado.firmware if estado else None,
        "desde": estado.desde if estado else None,
        "motivo": estado.motivo if estado else None,
        "pax_online": pax_online,
        "pax_visto_em": pax_visto_em,
    }


DIAGNOSTICO_ALERTA = {
    "placa_desconectada": "placa desligada ou fora do alcance da maquininha (Bluetooth)",
    "pax_sem_contato": "maquininha desligada ou sem internet (placa por Bluetooth)",
    "aguardando": "maquininha procurando a placa (Bluetooth)",
}


def diagnosticos_para_alerta(db: Session, maquinas: list[Maquina]) -> dict[str, str]:
    """maquina_id -> causa provavel, so para as maquinas que usam o modo Bluetooth."""
    ids = [m.id_hardware for m in maquinas if m.banco_pagamento == svc.BANCO_CONFRAPAG]
    if not ids:
        return {}
    com_ble = {m for (m,) in db.query(ChaveBlePlaca.maquina_id).filter(ChaveBlePlaca.maquina_id.in_(ids))}
    com_ble |= {m for (m,) in db.query(EstadoBlePlaca.maquina_id).filter(EstadoBlePlaca.maquina_id.in_(ids))}
    if not com_ble:
        return {}
    estados = {e.maquina_id: e for e in db.query(EstadoBlePlaca).filter(EstadoBlePlaca.maquina_id.in_(com_ble))}
    terminal_ids = {e.terminal_id for e in estados.values() if e.terminal_id}
    terminais = (
        {t.id: t for t in db.query(TerminalConfrapag).filter(TerminalConfrapag.id.in_(terminal_ids))}
        if terminal_ids
        else {}
    )
    resultado = {}
    for maquina in maquinas:
        if maquina.id_hardware not in com_ble:
            continue
        estado = estados.get(maquina.id_hardware)
        terminal = terminais.get(estado.terminal_id) if estado and estado.terminal_id else None
        situacao = situacao_bluetooth(db, maquina, estado, terminal)["situacao"]
        if situacao in DIAGNOSTICO_ALERTA:
            resultado[maquina.id_hardware] = DIAGNOSTICO_ALERTA[situacao]
    return resultado
