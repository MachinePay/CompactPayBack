from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
import re
import time
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.dependencies import get_current_user
from app.core.escopo import obter_maquina_do_usuario
from app.db.session import SessionLocal
from app.models.models import AuditoriaOperacao, FirmwareVersion, HistoricoOperacao, Maquina, VendaPagamento
from app.services.auditoria import registrar_auditoria
from app.services.mercado_pago import mp_request
from app.services.mqtt_commands import (
    publish_machine_credit,
    publish_machine_device_config,
    publish_machine_ping,
    publish_machine_update,
)
from app.services.pagamentos_helpers import (
    calcular_pulsos_por_valor,
    extract_provider_payment_id,
    should_allow_refund,
    should_use_sumup_refund,
)
from app.services.stone import STONE_SEM_ESTORNO_API
from app.services.sumup import create_sumup_refund
from app.services.command_queue import get_command_status, machine_has_pending_credit
from app.services.pulse_tracking import update_pulse_status
from app.services.quedas_diagnostico import (
    EVENTO_ANTES_DA_QUEDA,
    ID_DUPLICADO_JANELA,
    Evento,
    diagnosticar_queda,
    diagnosticar_reinicio_forcado,
    forced_restart_tecnico,
)

router = APIRouter()

FIRMWARE_UPDATE_IN_FLIGHT_STATUSES = {"sent", "downloading", "restarting"}
FIRMWARE_UPDATE_LOCK_TIMEOUT = timedelta(minutes=10)

# Tabelas de motivos (Wi-Fi, reset, reinicio forcado) e a logica que explica
# cada queda ficam em app/services/quedas_diagnostico.py.


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _get_maquina_visivel(db: Session, machine_id: str, role: str, cliente_id):
    # Regra central de acesso (app/core/escopo.py): cliente so as proprias.
    return obter_maquina_do_usuario(db, (None, role, cliente_id), machine_id)


def _get_user_email(user) -> str:
    token_data, _, _ = user
    return token_data.email


@router.post("/maquinas/{machine_id}/credito-teste")
def enviar_credito_teste(
    machine_id: str,
    payload: dict,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    _, role, cliente_id = user
    _get_maquina_visivel(db, machine_id, role, cliente_id)

    try:
        valor = round(float(payload.get("valor")), 2)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="Informe um valor valido") from None
    if valor <= 0:
        raise HTTPException(status_code=422, detail="O valor deve ser maior que zero")
    if valor > 10000:
        raise HTTPException(status_code=422, detail="O valor maximo para teste e R$ 10.000,00")

    command_id = str(uuid4())
    descricao = f"Pagamento de teste enviado pelo painel no valor de R$ {valor:.2f}"

    db.add(
        HistoricoOperacao(
            maquina_id=machine_id,
            categoria="TESTE",
            descricao=descricao,
            valor=valor,
            command_id=command_id,
            pulse_status="pendente",
            created_at=datetime.utcnow(),
        )
    )
    db.add(
        AuditoriaOperacao(
            maquina_id=machine_id,
            acao="TESTE_CREDITO",
            descricao=descricao,
            executado_por_email=_get_user_email(user),
            created_at=datetime.utcnow(),
        )
    )
    registrar_auditoria(
        db,
        user,
        acao="TESTE_CREDITO",
        entidade_tipo="maquina",
        entidade_id=machine_id,
        descricao=f"{descricao} command_id={command_id}",
    )
    db.commit()

    try:
        update_pulse_status(command_id, "comando_enviado")
        mqtt_payload = publish_machine_credit(
            machine_id,
            action="paid",
            command_id=command_id,
            amount=valor,
        )
    except Exception as exc:
        update_pulse_status(command_id, "falha_publicacao")
        raise HTTPException(status_code=502, detail="Falha ao enviar comando MQTT para a maquina") from exc

    # Nao fica mais travado esperando a maquina confirmar (cada pulso fisico
    # leva segundos, e um teste maior podia estourar o tempo de resposta do
    # HTTP). O comando pode ter ido direto (status "enviado") ou ter entrado
    # na fila se a maquina ja estava processando outro pagamento (status
    # "na_fila") - o painel acompanha o resultado consultando
    # GET /comandos-maquinas/{command_id}.
    command_status = get_command_status(command_id) or "pendente"

    return {
        "ok": True,
        "machine_id": machine_id,
        "topic": f"/TEF/{machine_id}/cmd",
        "payload": mqtt_payload,
        "valor": valor,
        "pulsos": calcular_pulsos_por_valor(valor),
        "command_id": command_id,
        "command_status": command_status,
    }


@router.post("/maquinas/{machine_id}/filtro-saida-pos-credito")
def alternar_filtro_saida_pos_credito(
    machine_id: str,
    payload: dict,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Liga/desliga, so para esta maquina, o filtro que ignora um
    'PELUCIA ENTREGUE (OUT)' quando ele chega poucos segundos depois de uma
    liberacao de credito - usado em maquinas com interferencia eletrica do
    driver de credito no sensor OUT (falso positivo de entrega)."""
    _, role, _ = user
    if role != "admin":
        raise HTTPException(status_code=403, detail="Apenas admin pode alterar esse filtro")

    maquina = db.query(Maquina).filter(Maquina.id_hardware == machine_id).first()
    if not maquina:
        raise HTTPException(status_code=404, detail="Maquina nao encontrada")

    ativo = bool(payload.get("ativo"))
    anterior = bool(maquina.ignorar_saida_pos_credito)
    maquina.ignorar_saida_pos_credito = ativo
    registrar_auditoria(
        db,
        user,
        acao="FILTRO_SAIDA_POS_CREDITO",
        entidade_tipo="maquina",
        entidade_id=machine_id,
        descricao=f"Filtro de saida pos-credito alterado de {anterior} para {ativo}",
    )
    db.commit()

    return {"ok": True, "machine_id": machine_id, "ignorar_saida_pos_credito": ativo}


# Limites de seguranca pros tempos de reconexao, espelhando os do firmware
# (WIFI_RECONNECT_TIMING_MIN_MS/MAX_MS) - evita salvar um valor que faria a
# placa entrar num loop de reboot ou demorar horas pra reagir a uma queda.
WIFI_RECONNECT_TIMING_MIN_MS = 10_000
WIFI_RECONNECT_TIMING_MAX_MS = 10 * 60_000

# Campos de texto livre (espelham 1:1 os campos do portal fisico de Wi-Fi,
# exceto SSID/senha) - so limitamos tamanho pra nao mandar lixo gigante pro
# buffer fixo da placa (char[10]/char[12] no firmware).
DEVICE_CONFIG_TEXT_FIELDS = [
    "pulse_coin",
    "pulse_out",
    "pulse_credit",
    "pulse_value",
    "pulse_quantity",
    "coin_debounce_us",
]
# "coin_release_ms" (Liberacao IN) saiu na 2.7.6: o firmware nunca usava o valor.
# Se chegar no payload (frontend antigo), e' ignorado.
DEVICE_CONFIG_TEXT_FIELD_MAX_LEN = 11

# A mensagem MQTT "@config|" so existe a partir desta versao do firmware -
# numa placa mais antiga ela cai no "else" do mqtt_callback (CMD_IGNORADO),
# entao o admin acharia que configurou algo que na real nunca chegou a
# aplicar. Bloqueamos aqui em vez de deixar enviar e falhar silenciosamente.
MIN_FIRMWARE_VERSION_FOR_DEVICE_CONFIG = (2, 1, 0)
# Intervalo entre pulsos de credito (ms): mesmos limites que o firmware aplica
# (parseBoundedUnsignedLong em liberarCredito). Placa anterior a 2.7.6 ignora
# o campo e continua com 250 fixo.
PULSE_GAP_MS_MIN = 20
PULSE_GAP_MS_MAX = 5000
_FIRMWARE_VERSION_RE = re.compile(r"version_(\d+)\.(\d+)\.(\d+)")


def _firmware_version_tuple(firmware_version: str | None) -> tuple[int, int, int] | None:
    if not firmware_version:
        return None
    match = _FIRMWARE_VERSION_RE.search(firmware_version)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


@router.post("/maquinas/{machine_id}/config-dispositivo")
def configurar_dispositivo_remotamente(
    machine_id: str,
    payload: dict,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Ajusta, so para esta maquina, toda a configuracao que hoje so dava pra
    mudar reabrindo o portal fisico de Wi-Fi (pulso/moeda, debounce/liberacao
    do IN, tempos da escada de reconexao) - EXCETO SSID/senha de Wi-Fi, que
    continuam so pelo portal fisico. Cada campo so e' alterado se vier
    explicitamente no payload; os dois campos de tempo de reconexao usam
    null pra voltar ao padrao do firmware, os demais campos de texto so sao
    mudados se vierem preenchidos (nao tem "resetar pro padrao de fabrica")."""
    _, role, _ = user
    if role != "admin":
        raise HTTPException(status_code=403, detail="Apenas admin pode alterar essa configuracao")

    maquina = db.query(Maquina).filter(Maquina.id_hardware == machine_id).first()
    if not maquina:
        raise HTTPException(status_code=404, detail="Maquina nao encontrada")

    versao_atual = _firmware_version_tuple(maquina.firmware_version)
    if versao_atual is None or versao_atual < MIN_FIRMWARE_VERSION_FOR_DEVICE_CONFIG:
        minima = ".".join(str(part) for part in MIN_FIRMWARE_VERSION_FOR_DEVICE_CONFIG)
        raise HTTPException(
            status_code=409,
            detail=(
                f"Esta maquina esta com firmware {maquina.firmware_version or 'desconhecido'}, "
                f"que nao suporta configuracao remota. Atualize para a versao {minima} ou mais "
                "recente (Atualizar firmware) antes de usar esse ajuste."
            ),
        )

    def _valida_tempo_reconexao(campo: str):
        valor = payload.get(campo)
        if valor is None:
            return None
        try:
            valor_int = int(valor)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail=f"{campo} deve ser um numero inteiro (ms)") from None
        if valor_int < WIFI_RECONNECT_TIMING_MIN_MS or valor_int > WIFI_RECONNECT_TIMING_MAX_MS:
            raise HTTPException(
                status_code=422,
                detail=f"{campo} deve estar entre {WIFI_RECONNECT_TIMING_MIN_MS} e {WIFI_RECONNECT_TIMING_MAX_MS} ms",
            )
        return valor_int

    if "wifi_hard_reset_ms" in payload:
        maquina.wifi_hard_reset_ms = _valida_tempo_reconexao("wifi_hard_reset_ms")
    if "wifi_full_restart_ms" in payload:
        maquina.wifi_full_restart_ms = _valida_tempo_reconexao("wifi_full_restart_ms")

    gap_alterado = False
    gap_texto = str(payload.get("pulse_gap_ms") or "").strip()
    if gap_texto:
        try:
            gap = int(gap_texto)
        except ValueError:
            raise HTTPException(status_code=422, detail="Intervalo entre pulsos deve ser um numero inteiro (ms)") from None
        if gap < PULSE_GAP_MS_MIN or gap > PULSE_GAP_MS_MAX:
            raise HTTPException(
                status_code=422,
                detail=f"Intervalo entre pulsos deve estar entre {PULSE_GAP_MS_MIN} e {PULSE_GAP_MS_MAX} ms",
            )
        maquina.pulse_gap_ms = str(gap)
        gap_alterado = True

    campos_alterados = []
    for campo in DEVICE_CONFIG_TEXT_FIELDS:
        if campo not in payload:
            continue
        valor = str(payload.get(campo) or "").strip()
        if not valor:
            continue
        if len(valor) > DEVICE_CONFIG_TEXT_FIELD_MAX_LEN:
            raise HTTPException(status_code=422, detail=f"{campo} e' longo demais (max {DEVICE_CONFIG_TEXT_FIELD_MAX_LEN} caracteres)")
        setattr(maquina, campo, valor)
        campos_alterados.append(campo)

    registrar_auditoria(
        db,
        user,
        acao="CONFIG_DISPOSITIVO",
        entidade_tipo="maquina",
        entidade_id=machine_id,
        descricao=(
            f"Configuracao remota da placa ajustada - campos: {', '.join(campos_alterados + (['pulse_gap_ms'] if gap_alterado else [])) or '(nenhum campo de texto)'}; "
            f"wifi_hard_reset_ms={maquina.wifi_hard_reset_ms} wifi_full_restart_ms={maquina.wifi_full_restart_ms}"
        ),
    )
    db.commit()

    # Manda o ESTADO ATUAL COMPLETO (nao so o que mudou agora) pra placa -
    # como MQTT nao e retido, se uma mensagem anterior se perder (placa
    # offline no momento), a proxima configuracao enviada ja resincroniza
    # tudo de uma vez, em vez de deixar campos "esquecidos" pra tras.
    command_id = str(uuid4())
    enviado = True
    try:
        publish_machine_device_config(
            machine_id,
            command_id,
            pulse_coin=maquina.pulse_coin,
            pulse_out=maquina.pulse_out,
            pulse_credit=maquina.pulse_credit,
            pulse_value=maquina.pulse_value,
            pulse_quantity=maquina.pulse_quantity,
            pulse_gap_ms=maquina.pulse_gap_ms,
            coin_debounce_us=maquina.coin_debounce_us,
            wifi_hard_reset_ms=maquina.wifi_hard_reset_ms,
            wifi_full_restart_ms=maquina.wifi_full_restart_ms,
        )
    except Exception:
        enviado = False

    return {
        "ok": True,
        "machine_id": machine_id,
        "wifi_hard_reset_ms": maquina.wifi_hard_reset_ms,
        "wifi_full_restart_ms": maquina.wifi_full_restart_ms,
        "pulse_coin": maquina.pulse_coin,
        "pulse_out": maquina.pulse_out,
        "pulse_credit": maquina.pulse_credit,
        "pulse_value": maquina.pulse_value,
        "pulse_quantity": maquina.pulse_quantity,
        "pulse_gap_ms": maquina.pulse_gap_ms,
        "coin_debounce_us": maquina.coin_debounce_us,
        "command_id": command_id,
        "enviado": enviado,
    }


@router.get("/maquinas/{machine_id}/eventos-dispositivo")
def listar_eventos_dispositivo(
    machine_id: str,
    limit: int = 200,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Log tecnico bruto que a placa manda por MQTT (config de pulso/moeda,
    velocidade/largura do pulso do noteiro, wifi, reinicios, etc.) - a mesma
    informacao que hoje so da pra ver nos logs do Render, direto no painel
    para configurar uma maquina nova sem precisar abrir outra aba."""
    _, role, _ = user
    if role != "admin":
        raise HTTPException(status_code=403, detail="Apenas admin pode ver o diagnostico da placa")

    maquina = db.query(Maquina).filter(Maquina.id_hardware == machine_id).first()
    if not maquina:
        raise HTTPException(status_code=404, detail="Maquina nao encontrada")

    eventos = (
        db.query(HistoricoOperacao)
        .filter(HistoricoOperacao.maquina_id == machine_id, HistoricoOperacao.categoria == "DISPOSITIVO")
        .order_by(HistoricoOperacao.created_at.desc())
        .limit(min(max(limit, 1), 200))
        .all()
    )
    return {
        "machine_id": machine_id,
        "eventos": [
            {
                "id": item.id,
                "created_at": item.created_at,
                "descricao": item.descricao,
                "pulse_status": item.pulse_status,
                "command_id": item.command_id,
            }
            for item in eventos
        ],
    }


@router.get("/maquinas/quedas")
def listar_quedas(
    maquina_id: str | None = None,
    cliente_id: int | None = None,
    data_inicio: str | None = None,
    data_fim: str | None = None,
    limit: int = 300,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Historico consolidado de quedas (conexao caiu de forma suja ou a placa
    se reiniciou sozinha por ter travado) de todas as maquinas visiveis ao
    usuario, com filtro por maquina e por periodo - pra nao precisar abrir um
    diagnostico por maquina pra montar esse quadro na mao. Visivel pra
    qualquer papel (cada um ve so as maquinas que ja enxerga hoje); o filtro
    por cliente (cliente_id) so faz efeito pra admin, que enxerga todos."""
    _, role, user_cliente_id = user

    maquinas_query = db.query(Maquina)
    if role == "admin":
        if cliente_id is not None:
            maquinas_query = maquinas_query.filter(Maquina.cliente_id == cliente_id)
    else:
        maquinas_query = maquinas_query.filter(Maquina.cliente_id == user_cliente_id)
    if maquina_id:
        maquinas_query = maquinas_query.filter(Maquina.id_hardware == maquina_id)
    maquinas = {m.id_hardware: m for m in maquinas_query.all()}
    if not maquinas:
        return {"quedas": [], "total": 0}

    query = db.query(HistoricoOperacao).filter(
        HistoricoOperacao.maquina_id.in_(maquinas.keys()),
        HistoricoOperacao.categoria == "DISPOSITIVO",
        or_(
            HistoricoOperacao.descricao.ilike("Maquina caiu%"),
            HistoricoOperacao.descricao.ilike("Maquina se reiniciou sozinha%"),
        ),
    )
    if data_inicio:
        try:
            query = query.filter(HistoricoOperacao.created_at >= datetime.fromisoformat(data_inicio))
        except ValueError:
            raise HTTPException(status_code=422, detail="data_inicio invalida") from None
    if data_fim:
        try:
            query = query.filter(HistoricoOperacao.created_at <= datetime.fromisoformat(data_fim))
        except ValueError:
            raise HTTPException(status_code=422, detail="data_fim invalida") from None

    total = query.count()
    linhas = (
        query.order_by(HistoricoOperacao.created_at.desc())
        .limit(min(max(limit, 1), 500))
        .all()
    )

    # Historico em volta das quedas desta pagina, numa consulta so: o que a
    # placa mandou antes (atualizacao, botao de reset) e depois (heartbeat de
    # reconexao, diario de Wi-Fi) e' o que explica cada queda.
    resultado = []
    if linhas:
        inicio = min(l.created_at for l in linhas) - EVENTO_ANTES_DA_QUEDA - timedelta(hours=6)
        fim = max(l.created_at for l in linhas) + timedelta(days=1)
        eventos_por_maquina: dict[str, list[Evento]] = {}
        for ev in (
            db.query(HistoricoOperacao.maquina_id, HistoricoOperacao.created_at, HistoricoOperacao.descricao)
            .filter(
                HistoricoOperacao.maquina_id.in_({l.maquina_id for l in linhas}),
                HistoricoOperacao.categoria == "DISPOSITIVO",
                HistoricoOperacao.created_at >= inicio,
                HistoricoOperacao.created_at <= fim,
            )
            .order_by(HistoricoOperacao.created_at.asc())
            .all()
        ):
            eventos_por_maquina.setdefault(ev.maquina_id, []).append(Evento(ev.created_at, ev.descricao or ""))
    else:
        eventos_por_maquina = {}

    # Eventos ja vem ordenados por data: busca binaria em vez de varrer a
    # lista inteira da maquina para cada queda (ficava O(quedas x eventos)).
    tempos_por_maquina = {mid: [e.created_at for e in evs] for mid, evs in eventos_por_maquina.items()}

    for linha in linhas:
        maquina = maquinas.get(linha.maquina_id)
        eventos = eventos_por_maquina.get(linha.maquina_id, [])
        tempos = tempos_por_maquina.get(linha.maquina_id, [])
        is_reinicio = linha.descricao.startswith("Maquina se reiniciou sozinha")

        i_depois = bisect_right(tempos, linha.created_at)
        proximo = eventos[i_depois] if i_depois < len(eventos) else None
        reconectou_em = proximo.created_at if proximo else None
        inicio_estimado = linha.created_at

        if is_reinicio:
            tipo = "reinicio_forcado"
            motivo_tecnico = forced_restart_tecnico(linha.descricao)
            diagnostico = diagnosticar_reinicio_forcado(linha.descricao)
        else:
            tipo = "queda_conexao"
            motivo_tecnico = None
            depois = []
            for e in eventos[i_depois:]:
                if e.is_queda:
                    break
                depois.append(e)
            antes = eventos[
                bisect_left(tempos, linha.created_at - timedelta(hours=6)) : bisect_left(tempos, linha.created_at)
            ]
            # So o que aconteceu nos minutos antes conta como "causa" (atualizacao,
            # botao); o heartbeat mais antigo serve de base para o firmware velho.
            antes_recentes = [e for e in antes if e.created_at >= linha.created_at - EVENTO_ANTES_DA_QUEDA]
            antes_base = [e for e in antes if e.status() == "ONLINE"][-1:]
            vizinhas = sum(
                1
                for e in eventos[
                    bisect_left(tempos, linha.created_at - ID_DUPLICADO_JANELA) : bisect_right(
                        tempos, linha.created_at + ID_DUPLICADO_JANELA
                    )
                ]
                if e.is_queda
            )
            diagnostico = diagnosticar_queda(
                Evento(linha.created_at, linha.descricao),
                depois,
                antes_base + antes_recentes,
                vizinhas,
                reconectou_em,
                firmware_atual=maquina.firmware_version if maquina else None,
                # O aviso de queda chega ate 90s depois de a maquina parar de
                # falar (keepalive): inicio real e tempo offline sao estimados.
                ultimo_contato=antes[-1].created_at if antes else None,
            )
            inicio_estimado = diagnostico.inicio_estimado or linha.created_at

        resultado.append(
            {
                "id": linha.id,
                "maquina_id": linha.maquina_id,
                "maquina_nome": maquina.nome_local if maquina else linha.maquina_id,
                "created_at": linha.created_at,
                "tipo": tipo,
                "categoria": diagnostico.categoria,
                "categoria_label": diagnostico.categoria_label,
                "motivo": diagnostico.motivo,
                "detalhes": diagnostico.detalhes,
                "motivo_tecnico": motivo_tecnico,
                "wifi_disconnect_reason_code": diagnostico.wifi_reason_code,
                "wifi_disconnect_count": diagnostico.wifi_disc_count,
                "inicio_estimado": inicio_estimado,
                "ligou_em": diagnostico.ligou_em,
                "reconectou_em": reconectou_em,
                "duracao_offline_segundos": (
                    (reconectou_em - inicio_estimado).total_seconds() if reconectou_em else None
                ),
            }
        )

    return {"quedas": resultado, "total": total}


@router.get("/maquinas/{machine_id}/caixa")
def consultar_caixa_mercado_pago(
    machine_id: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Busca no Mercado Pago os dados atuais do caixa (POS) vinculado a essa
    maquina, incluindo o QR code fixo de Pix (imagem, PDF/PNG pra imprimir e
    o codigo copia-e-cola)."""
    _, role, cliente_id = user
    maquina = _get_maquina_visivel(db, machine_id, role, cliente_id)

    cliente = maquina.dono
    access_token = (getattr(cliente, "mp_access_token", None) or "").strip()
    pos_id = (maquina.mp_pos_id or "").strip()
    if not access_token:
        raise HTTPException(status_code=422, detail="Cliente sem Mercado Pago conectado")
    if not pos_id:
        raise HTTPException(status_code=422, detail="Esta maquina ainda nao tem caixa Mercado Pago vinculado")

    pos = mp_request("GET", f"https://api.mercadopago.com/pos/{pos_id}", access_token)
    qr = pos.get("qr") or {}
    return {
        "pos_id": str(pos.get("id") or pos_id),
        "external_id": pos.get("external_id"),
        "name": pos.get("name"),
        "store_id": pos.get("store_id"),
        "fixed_amount": pos.get("fixed_amount"),
        "category": pos.get("category"),
        "qr": {
            "status": qr.get("status"),
            "image": qr.get("image"),
            "template_image": qr.get("template_image"),
            "template_document": qr.get("template_document"),
            "qr_code": qr.get("qr_code"),
            "date_created": qr.get("date_created"),
            "date_last_updated": qr.get("date_last_updated"),
        },
    }


@router.post("/maquinas/{machine_id}/verificar-online")
def verificar_maquina_online(
    machine_id: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    _, role, cliente_id = user
    maquina = _get_maquina_visivel(db, machine_id, role, cliente_id)
    command_id = str(uuid4())

    try:
        publish_machine_ping(machine_id, command_id)
    except Exception as exc:
        maquina.ultimo_sinal = None
        db.commit()
        raise HTTPException(status_code=502, detail="Falha ao enviar verificacao para a placa") from exc

    deadline = time.monotonic() + 6
    responded = False
    while time.monotonic() < deadline:
        db.expire_all()
        response = (
            db.query(HistoricoOperacao)
            .filter(
                HistoricoOperacao.maquina_id == machine_id,
                HistoricoOperacao.categoria == "DISPOSITIVO",
                HistoricoOperacao.command_id == command_id,
                (
                    HistoricoOperacao.descricao.ilike("%status=PONG%")
                    | HistoricoOperacao.descricao.ilike("%status=CMD_RECEBIDO%")
                ),
            )
            .first()
        )
        if response:
            responded = True
            break
        time.sleep(0.25)

    db.refresh(maquina)
    maquina.ultimo_sinal = datetime.utcnow() if responded else None
    db.commit()

    return {
        "ok": True,
        "machine_id": machine_id,
        "online": responded,
        "command_id": command_id,
        "message": "Placa online" if responded else "Placa nao respondeu e foi marcada como offline",
    }


@router.post("/maquinas/{machine_id}/atualizacao")
def enviar_atualizacao_firmware(
    machine_id: str,
    payload: dict | None = None,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    _, role, cliente_id = user
    if role != "admin":
        raise HTTPException(status_code=403, detail="Apenas admin pode enviar atualizacao de firmware")
    maquina = _get_maquina_visivel(db, machine_id, role, cliente_id)

    if not maquina.ultimo_sinal or datetime.utcnow() - maquina.ultimo_sinal > timedelta(seconds=90):
        raise HTTPException(status_code=409, detail="Maquina offline. Aguarde ela ficar online para atualizar.")

    # Nao comeca a atualizacao no meio de um credito (ou com credito na fila):
    # a placa reinicia no fim e o credito podia se perder. A placa (2.8.3+)
    # tambem espera o credito terminar, mas aqui ja evita o problema.
    if machine_has_pending_credit(db, machine_id):
        raise HTTPException(
            status_code=409,
            detail="A maquina esta liberando um credito agora. Tente de novo em alguns segundos.",
        )

    if maquina.firmware_update_status in FIRMWARE_UPDATE_IN_FLIGHT_STATUSES:
        started_at = maquina.firmware_update_requested_at or maquina.firmware_update_started_at
        if started_at and datetime.utcnow() - started_at < FIRMWARE_UPDATE_LOCK_TIMEOUT:
            raise HTTPException(
                status_code=409,
                detail="Ja existe uma atualizacao de firmware em andamento para esta maquina. Aguarde ela terminar.",
            )
        # Trava presa ha mais tempo que o razoavel: provavelmente a placa nunca respondeu
        # a esse comando. Marca como falha por timeout para liberar um novo envio.
        maquina.firmware_update_status = "failed"
        maquina.firmware_update_error = "timeout_sem_resposta_da_placa"
        maquina.firmware_update_finished_at = datetime.utcnow()

    firmware_record = None
    firmware_version_id = (payload or {}).get("firmware_version_id")
    if firmware_version_id:
        try:
            firmware_version_id = int(firmware_version_id)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="Versao de firmware invalida") from exc
        firmware_record = (
            db.query(FirmwareVersion)
            .filter(FirmwareVersion.id == firmware_version_id, FirmwareVersion.ativo.is_(True))
            .first()
        )
        if not firmware_record:
            raise HTTPException(status_code=404, detail="Versao de firmware nao encontrada ou inativa")

    firmware_url = (
        (firmware_record.url_bin if firmware_record else None)
        or (payload or {}).get("url")
        or settings.OTA_FIRMWARE_URL
        or ""
    ).strip()
    firmware_version = (
        (firmware_record.nome if firmware_record else None)
        or (payload or {}).get("version")
        or ""
    ).strip()
    if not firmware_url:
        raise HTTPException(
            status_code=422,
            detail="Cadastre uma versao de firmware ou configure OTA_FIRMWARE_URL no backend",
        )

    command_id = str(uuid4())
    try:
        mqtt_payload = publish_machine_update(
            machine_id,
            firmware_url,
            firmware_version=firmware_version or None,
            command_id=command_id,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Falha ao enviar comando MQTT de atualizacao") from exc

    maquina.firmware_last_good_version = maquina.firmware_last_good_version or maquina.firmware_version
    maquina.firmware_target_version = firmware_version or None
    maquina.firmware_update_status = "sent"
    maquina.firmware_update_command_id = command_id
    maquina.firmware_update_url = firmware_url
    maquina.firmware_update_requested_at = datetime.utcnow()
    maquina.firmware_update_started_at = None
    maquina.firmware_update_finished_at = None
    maquina.firmware_update_progress = None
    maquina.firmware_update_error = None

    db.add(
        HistoricoOperacao(
            maquina_id=machine_id,
            categoria="DISPOSITIVO",
            descricao=f"Atualizacao OTA enviada url={firmware_url} version={firmware_version or 'n/a'}",
            valor=None,
            command_id=command_id,
            pulse_status="update_enviado",
            created_at=datetime.utcnow(),
        )
    )

    db.add(
        AuditoriaOperacao(
            maquina_id=machine_id,
            acao="ATUALIZACAO_FIRMWARE",
            descricao=f"Atualizacao OTA enviada command_id={command_id} version={firmware_version or 'n/a'} url={firmware_url}",
            executado_por_email=_get_user_email(user),
            created_at=datetime.utcnow(),
        )
    )
    registrar_auditoria(
        db,
        user,
        acao="ATUALIZACAO_FIRMWARE",
        entidade_tipo="maquina",
        entidade_id=machine_id,
        descricao=f"Atualizacao OTA enviada command_id={command_id} version={firmware_version or 'n/a'} url={firmware_url}",
    )
    db.commit()

    return {
        "ok": True,
        "machine_id": machine_id,
        "topic": f"/TEF/{machine_id}/cmd",
        "payload": mqtt_payload,
        "command_id": command_id,
        "firmware_version": firmware_version or None,
        "firmware_url": firmware_url,
    }


MAX_MAQUINAS_ATUALIZACAO_LOTE = 100


@router.post("/maquinas/atualizacao-lote")
def enviar_atualizacao_firmware_lote(
    payload: dict,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Manda a mesma versao de firmware para varias maquinas. Cada uma passa
    pelas mesmas regras da atualizacao individual (online, sem outra
    atualizacao em andamento...); as que nao podem sao puladas com o motivo,
    sem impedir as outras."""
    _, role, _ = user
    if role != "admin":
        raise HTTPException(status_code=403, detail="Apenas admin pode enviar atualizacao de firmware")
    if not (payload or {}).get("firmware_version_id"):
        raise HTTPException(status_code=422, detail="Escolha a versao de firmware")
    machine_ids = list(dict.fromkeys(str(item) for item in (payload.get("machine_ids") or []) if item))
    if not machine_ids:
        raise HTTPException(status_code=422, detail="Escolha pelo menos uma maquina")
    if len(machine_ids) > MAX_MAQUINAS_ATUALIZACAO_LOTE:
        raise HTTPException(
            status_code=422,
            detail=f"No maximo {MAX_MAQUINAS_ATUALIZACAO_LOTE} maquinas por vez",
        )

    resultados = []
    for machine_id in machine_ids:
        try:
            enviado = enviar_atualizacao_firmware(
                machine_id,
                {"firmware_version_id": payload["firmware_version_id"]},
                db=db,
                user=user,
            )
            resultados.append({"machine_id": machine_id, "enviado": True, "command_id": enviado["command_id"]})
        except HTTPException as exc:
            db.rollback()
            resultados.append({"machine_id": machine_id, "enviado": False, "motivo": exc.detail})
    enviados = sum(1 for item in resultados if item["enviado"])
    return {"enviados": enviados, "pulados": len(resultados) - enviados, "resultados": resultados}


@router.post("/maquinas/{machine_id}/observacoes")
def registrar_observacao_maquina(
    machine_id: str,
    payload: dict,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    _, role, cliente_id = user
    _get_maquina_visivel(db, machine_id, role, cliente_id)

    descricao = (payload.get("descricao") or "").strip()
    if not descricao:
        raise HTTPException(status_code=400, detail="Descricao da observacao e obrigatoria")

    historico = HistoricoOperacao(
        maquina_id=machine_id,
        categoria="MANUTENCAO",
        descricao=descricao,
        valor=None,
        created_at=datetime.utcnow(),
    )
    db.add(historico)
    db.add(
        AuditoriaOperacao(
            maquina_id=machine_id,
            acao="OBSERVACAO_REGISTRADA",
            descricao=descricao,
            executado_por_email=_get_user_email(user),
            created_at=datetime.utcnow(),
        )
    )
    registrar_auditoria(
        db,
        user,
        acao="OBSERVACAO_REGISTRADA",
        entidade_tipo="maquina",
        entidade_id=machine_id,
        descricao=f"Observacao registrada: {descricao}",
    )
    db.commit()
    db.refresh(historico)
    return {
        "id": historico.id,
        "maquina_id": historico.maquina_id,
        "categoria": historico.categoria,
        "descricao": historico.descricao,
        "valor": historico.valor,
        "created_at": historico.created_at,
    }


@router.post("/maquinas/{machine_id}/pagamentos/{historico_id}/extorno")
def estornar_pagamento_maquina(
    machine_id: str,
    historico_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    _, role, cliente_id = user
    maquina = _get_maquina_visivel(db, machine_id, role, cliente_id)
    historico = (
        db.query(HistoricoOperacao)
        .filter(
            HistoricoOperacao.id == historico_id,
            HistoricoOperacao.maquina_id == machine_id,
            HistoricoOperacao.categoria == "PAGAMENTO",
        )
        .first()
    )
    if not historico:
        raise HTTPException(status_code=404, detail="Pagamento nao encontrado")
    if historico.refunded_at:
        raise HTTPException(status_code=400, detail="Pagamento ja foi estornado")
    if str(historico.provider or "").strip().lower() == "confrapag":
        from app.services.confrapag import estornar_manual
        return estornar_manual(db, historico, machine_id, _get_user_email(user), user)
    payment_id = extract_provider_payment_id(historico)
    if str(historico.provider or "").strip().lower() == "stone":
        raise HTTPException(status_code=422, detail=STONE_SEM_ESTORNO_API)
    if not should_allow_refund(historico.pulse_status, historico.refunded_at, payment_id, historico.provider):
        raise HTTPException(status_code=422, detail="Extorno permitido apenas para pagamentos com identificador do Mercado Pago/SumUp e ainda nao estornados")
    if not payment_id:
        raise HTTPException(status_code=422, detail="Pagamento sem identificador do provedor para estorno automatico")

    if should_use_sumup_refund(historico):
        token = (maquina.dono.sumup_api_key if getattr(maquina, "dono", None) else "") or ""
        if not token:
            raise HTTPException(status_code=422, detail="Cliente sem API key SumUp para estorno")
        merchant_code = (getattr(maquina.dono, "sumup_merchant_code", None) or "").strip() or None
        create_sumup_refund(token.strip(), payment_id, merchant_code)
    else:
        token = (maquina.dono.mp_access_token if getattr(maquina, "dono", None) else "") or ""
        if not token:
            raise HTTPException(status_code=422, detail="Cliente sem token Mercado Pago para estorno")

        mp_request(
            "POST",
            f"https://api.mercadopago.com/v1/payments/{payment_id}/refunds",
            token.strip(),
            body={},
            headers={"X-Idempotency-Key": f"refund-{payment_id}-{historico_id}"},
        )
    refunded_at = datetime.utcnow()
    historico.refunded_at = refunded_at
    venda = db.query(VendaPagamento).filter(VendaPagamento.historico_id == historico.id).first()
    if venda:
        venda.refunded_at = refunded_at
    db.add(
        AuditoriaOperacao(
            maquina_id=machine_id,
            acao="EXTORNO",
            descricao=f"Extorno solicitado para payment_id={payment_id}",
            executado_por_email=_get_user_email(user),
        )
    )
    registrar_auditoria(
        db,
        user,
        acao="EXTORNO",
        entidade_tipo="pagamento",
        entidade_id=historico_id,
        descricao=f"Extorno Mercado Pago solicitado maquina_id={machine_id} payment_id={payment_id}",
    )
    db.commit()
    return {"ok": True, "payment_id": payment_id, "refunded_at": historico.refunded_at}
