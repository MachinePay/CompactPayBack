"""Placa CP0001 sem Wi-Fi: a maquininha PAX (app ConfraPag, modo Bluetooth) e' a ponte.

    placa (firmware CP0001_BLE_PAX) <--BLE--> PAX (4G) <--HTTPS--> estas rotas

- GET  /confrapag/ble/maquinas/{id}          PAX: chave da placa (criada na 1a vez) + config de pulso
- POST /confrapag/ble/maquinas/{id}/eventos  PAX: mensagens que a placa publicaria no MQTT
- DELETE /confrapag/ble/maquinas/{id}/chave  painel: troca a chave (placa precisa parear de novo)

O pagamento continua em POST /confrapag/pagamentos (mesmas validacoes, mesmo TID unico): o
backend grava a venda e cria o comando; o MQTT dele nao chega em ninguem (placa sem Wi-Fi) e a
PAX entrega o pulso por BLE usando o command_id como referencia. A placa devolve os mesmos
STATUS (CMD_RECEBIDO, PULSOS_CONCLUIDOS... com cmd=) e eles entram aqui pelo mesmo
processamento do mqtt_worker, entao painel, fila de comandos e relatorios nao mudam.

Arquivo novo: nao altera rotas/fluxos existentes.
"""
import secrets
from datetime import datetime
from types import SimpleNamespace

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.v1.endpoints.confrapag import get_db, get_terminal
from app.core.dependencies import get_current_user
from app.core.escopo import eh_admin
from app.models.confrapag_ble import ChaveBlePlaca
from app.models.models import Maquina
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


@router.get("/maquinas/{machine_id}")
def dados_ble(machine_id: str, db: Session = Depends(get_db), terminal=Depends(get_terminal)):
    """Chave (para assinar os comandos e parear a placa) e a configuracao de pulso do painel."""
    maquina = svc.maquina_do_terminal(db, terminal, machine_id)
    registro = _chave_da_placa(db, maquina)
    return {
        "placa_id": maquina.id_hardware,
        "chave": registro.chave_hex,
        "config": _config_da_maquina(maquina),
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
