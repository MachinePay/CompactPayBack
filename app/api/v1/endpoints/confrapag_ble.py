"""Placa CP0001 sem Wi-Fi: a maquininha PAX (app ConfraPag, modo Bluetooth) e' a ponte.

    placa (firmware CP0001_BLE_PAX) <--BLE--> PAX (4G) <--HTTPS--> estas rotas

- GET  /confrapag/ble/maquinas/{id}          PAX: chave da placa (criada na 1a vez) + config de pulso
                                             + atualizacao de firmware pedida no painel (se houver)
- POST /confrapag/ble/maquinas/{id}/eventos  PAX: mensagens que a placa publicaria no MQTT
- DELETE /confrapag/ble/maquinas/{id}/chave  painel: troca a chave (placa precisa parear de novo)
- POST /confrapag/ble/maquinas/{id}/estado   PAX: placa conectada/desconectada + sinal (RSSI)
- GET  /confrapag/ble/status                 painel: maquinas via Bluetooth e quem caiu (placa ou PAX)

O pagamento continua em POST /confrapag/pagamentos (mesmas validacoes, mesmo TID unico): o
backend grava a venda e cria o comando; o MQTT dele nao chega em ninguem (placa sem Wi-Fi) e a
PAX entrega o pulso por BLE usando o command_id como referencia. A placa devolve os mesmos
STATUS (CMD_RECEBIDO, PULSOS_CONCLUIDOS... com cmd=) e eles entram aqui pelo mesmo
processamento do mqtt_worker, entao painel, fila de comandos e relatorios nao mudam.

Arquivo novo: nao altera rotas/fluxos existentes.
"""
import secrets
from datetime import datetime, timedelta
from types import SimpleNamespace

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.v1.endpoints.confrapag import get_db, get_terminal
from app.core.dependencies import get_current_user
from app.core.escopo import eh_admin
from app.models.confrapag import TerminalConfrapag
from app.models.confrapag_ble import ChaveBlePlaca, EstadoBlePlaca
from app.models.models import HistoricoOperacao, Maquina
from app.services import confrapag as svc
from app.services.auditoria import registrar_auditoria

router = APIRouter(prefix="/confrapag/ble", tags=["confrapag"])

# Mesmos campos que o painel manda no "@config|" da versao Wi-Fi.
CAMPOS_CONFIG = ("pulse_value", "pulse_quantity", "pulse_credit", "pulse_gap_ms", "pulse_coin", "pulse_out", "coin_debounce_us")
EVENTOS_FISICOS = {"MOEDA DETECTADA (IN)", "PELUCIA ENTREGUE (OUT)"}
EVENTO_TAMANHO_MAX = 300
EVENTOS_POR_LOTE = 200


def _config_da_maquina(maquina: Maquina) -> dict:
    config = {}
    for campo in CAMPOS_CONFIG:
        valor = (getattr(maquina, campo, None) or "").strip()
        if valor:
            config[campo] = valor
    return config


def _chave_da_placa(db: Session, maquina: Maquina) -> ChaveBlePlaca:
    registro = db.query(ChaveBlePlaca).filter(ChaveBlePlaca.maquina_id == maquina.id_hardware).first()
    if registro and registro.cliente_id != maquina.cliente_id:
        # Maquina trocou de cliente: a chave antiga nao vale para o novo dono.
        db.delete(registro)
        db.flush()
        registro = None
    if not registro:
        registro = ChaveBlePlaca(
            maquina_id=maquina.id_hardware,
            cliente_id=maquina.cliente_id,
            chave_hex=secrets.token_hex(32),
        )
        db.add(registro)
    registro.entregue_em = datetime.utcnow()
    db.commit()
    return registro


# Atualizacao de firmware: o painel usa o mesmo botao/rota das placas Wi-Fi
# (POST /maquinas/{id}/atualizacao grava url, versao e command_id; o MQTT nao chega numa placa
# sem Wi-Fi). A PAX ve o pedido aqui, baixa o .bin e passa para a placa por Bluetooth; o
# progresso volta pelos mesmos STATUS UPDATE_* (rota de eventos), entao o painel acompanha igual.
ATUALIZACAO_PENDENTE = {"sent", "downloading"}
ATUALIZACAO_VALIDADE = timedelta(hours=24)


def _atualizacao_pendente(maquina: Maquina) -> dict | None:
    if maquina.firmware_update_status not in ATUALIZACAO_PENDENTE:
        return None
    if not maquina.firmware_update_url or not maquina.firmware_update_command_id:
        return None
    pedido_em = maquina.firmware_update_requested_at
    if not pedido_em or datetime.utcnow() - pedido_em > ATUALIZACAO_VALIDADE:
        return None
    return {
        "command_id": maquina.firmware_update_command_id,
        "url": maquina.firmware_update_url,
        "versao": maquina.firmware_target_version,
    }


@router.get("/maquinas/{machine_id}")
def dados_ble(machine_id: str, db: Session = Depends(get_db), terminal=Depends(get_terminal)):
    """Chave (para assinar os comandos e parear a placa), configuracao de pulso do painel e a
    atualizacao de firmware pedida no painel (null se nao houver)."""
    maquina = svc.maquina_do_terminal(db, terminal, machine_id)
    registro = _chave_da_placa(db, maquina)
    return {
        "placa_id": maquina.id_hardware,
        "chave": registro.chave_hex,
        "config": _config_da_maquina(maquina),
        "atualizacao": _atualizacao_pendente(maquina),
    }


class EventosPlaca(BaseModel):
    eventos: list[str] = Field(default_factory=list, max_length=EVENTOS_POR_LOTE)


def _evento_valido(msg: str) -> bool:
    if not msg or len(msg) > EVENTO_TAMANHO_MAX or not msg.isprintable():
        return False
    return msg in EVENTOS_FISICOS or msg.startswith("STATUS|")


@router.post("/maquinas/{machine_id}/eventos")
def receber_eventos(machine_id: str, dados: EventosPlaca, db: Session = Depends(get_db), terminal=Depends(get_terminal)):
    """Mensagens da placa trazidas pela PAX, na ordem. Mesmo tratamento do MQTT (/TEF/<id>/attrs).

    A PAX so confirma (ACK) para a placa depois deste 200: se cair no meio, reenvia o lote."""
    maquina = svc.maquina_do_terminal(db, terminal, machine_id)
    from app.services.mqtt_worker import on_message

    topico = f"/TEF/{maquina.id_hardware}/attrs"
    processados = 0
    ignorados = 0
    for msg in dados.eventos:
        if not _evento_valido(msg):
            ignorados += 1
            continue
        on_message(None, None, SimpleNamespace(topic=topico, payload=msg.encode("utf-8")))
        processados += 1
    if ignorados:
        print(f"[ConfraPag BLE] eventos ignorados machine={machine_id} terminal_app={terminal.id} qtd={ignorados}")
    return {"maquina_id": maquina.id_hardware, "processados": processados, "ignorados": ignorados}


@router.delete("/maquinas/{machine_id}/chave")
def trocar_chave(machine_id: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Painel: apaga a chave da placa. A PAX recebe uma nova e a placa precisa ser pareada de novo
    (5 cliques no botao S3 e "Parear placa" nas configuracoes da PAX)."""
    query = db.query(Maquina).filter(Maquina.id_hardware == machine_id, Maquina.banco_pagamento == svc.BANCO_CONFRAPAG)
    if not eh_admin(user):
        query = query.filter(Maquina.cliente_id == user[2])
    maquina = query.first()
    if not maquina:
        raise HTTPException(status_code=404, detail="Maquina ConfraPag nao encontrada")
    apagadas = db.query(ChaveBlePlaca).filter(ChaveBlePlaca.maquina_id == machine_id).delete()
    registrar_auditoria(
        db,
        user,
        acao="CONFRAPAG_BLE_CHAVE_TROCADA",
        entidade_tipo="maquina",
        entidade_id=machine_id,
        descricao=f"Chave Bluetooth da placa apagada maquina={machine_id}",
    )
    db.commit()
    return {"maquina_id": machine_id, "apagada": bool(apagadas)}


# ---- Estado da conexao Bluetooth (quem caiu) ----------------------------------

class EstadoConexao(BaseModel):
    conectada: bool
    rssi: int | None = Field(default=None, ge=-127, le=20)
    motivo: str | None = Field(default=None, max_length=120)
    firmware: str | None = Field(default=None, max_length=60)


def _qualidade_rssi(rssi: int | None) -> int | None:
    """RSSI do Bluetooth em %: -50 dBm ou melhor = 100, -100 dBm = 0."""
    if rssi is None:
        return None
    return max(0, min(100, int(round((rssi + 100) * 2))))


@router.post("/maquinas/{machine_id}/estado")
def informar_estado(machine_id: str, dados: EstadoConexao, db: Session = Depends(get_db), terminal=Depends(get_terminal)):
    """A PAX conta se a placa esta conectada a ela. Nao mexe no ultimo_sinal (o "online" da
    maquina continua vindo do sinal que a placa manda); so o historico registra a troca."""
    maquina = svc.maquina_do_terminal(db, terminal, machine_id)
    agora = datetime.utcnow()
    estado = db.query(EstadoBlePlaca).filter(EstadoBlePlaca.maquina_id == maquina.id_hardware).first()
    mudou = estado is None or estado.conectada != dados.conectada
    if estado is None:
        estado = EstadoBlePlaca(maquina_id=maquina.id_hardware)
        db.add(estado)
    if mudou:
        estado.desde = agora
        sinal = f", sinal {dados.rssi} dBm" if dados.rssi is not None else ""
        motivo = f" ({dados.motivo})" if dados.motivo else ""
        db.add(
            HistoricoOperacao(
                maquina_id=maquina.id_hardware,
                categoria="DISPOSITIVO",
                descricao=(
                    f"Bluetooth: placa conectada a maquininha{sinal}"
                    if dados.conectada
                    else f"Bluetooth: placa desconectada da maquininha{motivo} - placa desligada ou fora de alcance"
                ),
                valor=None,
                command_id=None,
                pulse_status=None,
                created_at=agora,
            )
        )
    estado.conectada = dados.conectada
    estado.terminal_id = terminal.id
    estado.rssi = dados.rssi if dados.conectada else None
    estado.motivo = None if dados.conectada else (dados.motivo or None)
    if dados.firmware:
        estado.firmware = dados.firmware
    estado.atualizado_em = agora
    db.commit()
    return {"maquina_id": maquina.id_hardware, "conectada": estado.conectada, "mudou": mudou}


def _situacao(db: Session, maquina: Maquina, estado: EstadoBlePlaca | None, terminal: TerminalConfrapag | None) -> dict:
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


@router.get("/status")
def status_bluetooth(cliente_id: int | None = None, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Painel: maquinas que ja usaram o modo Bluetooth (tem chave ou estado), com quem caiu."""
    alvo = cliente_id if eh_admin(user) else user[2]
    ids_ble = {m for (m,) in db.query(ChaveBlePlaca.maquina_id).all()} | {m for (m,) in db.query(EstadoBlePlaca.maquina_id).all()}
    if not ids_ble:
        return []
    query = db.query(Maquina).filter(Maquina.id_hardware.in_(ids_ble), Maquina.banco_pagamento == svc.BANCO_CONFRAPAG)
    if alvo is not None:
        query = query.filter(Maquina.cliente_id == alvo)
    maquinas = query.all()
    estados = {e.maquina_id: e for e in db.query(EstadoBlePlaca).filter(EstadoBlePlaca.maquina_id.in_([m.id_hardware for m in maquinas])).all()}
    terminal_ids = {e.terminal_id for e in estados.values() if e.terminal_id}
    terminais = {t.id: t for t in db.query(TerminalConfrapag).filter(TerminalConfrapag.id.in_(terminal_ids)).all()} if terminal_ids else {}
    resposta = []
    for maquina in maquinas:
        estado = estados.get(maquina.id_hardware)
        terminal = terminais.get(estado.terminal_id) if estado and estado.terminal_id else None
        resposta.append(_situacao(db, maquina, estado, terminal))
    return resposta
