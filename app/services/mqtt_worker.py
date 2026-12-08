import paho.mqtt.client as mqtt
import ipaddress
import json
from app.core.config import mqtt_tls_kwargs, settings
from app.db.session import SessionLocal
from app.models.models import HistoricoOperacao, Maquina, Transacao, EventoTipo, MetodoPagamento
from app.models.logs import Logs
from app.services.command_queue import update_command_from_device_status
from app.services.pulse_tracking import device_event_description, update_pulse_status
from app.services.vendas import registrar_venda_pagamento
from app.services.vending import eh_vending
from sqlalchemy.orm import Session
from datetime import datetime, timedelta

TOPIC = "/TEF/+/attrs"
ONLINE_HEARTBEAT_STATUS = "ONLINE"
ONLINE_HEARTBEAT_GAP_THRESHOLD = timedelta(seconds=90)
NOISY_STATUSES_NOT_LOGGED = {"UPDATE_PROGRESSO"}
# Janela apos o inicio da liberacao de credito (PULSO_INICIADO) dentro da qual
# um "PELUCIA ENTREGUE (OUT)" e tratado como ruido/interferencia eletrica do
# driver de credito no sensor OUT, e nao uma entrega real - so quando o
# filtro maquina.ignorar_saida_pos_credito estiver ativo para a maquina.
OUT_POS_CREDITO_IGNORE_WINDOW = timedelta(seconds=5)


def _parse_status_payload(payload: str) -> tuple[str | None, dict[str, str]]:
    if not payload.startswith("STATUS|"):
        return None, {}
    parts = payload.split("|")
    status = parts[1] if len(parts) > 1 else ""
    fields = {}
    for part in parts[2:]:
        if "=" in part:
            key, value = part.split("=", 1)
            fields[key.strip()] = value.strip()
    return status, fields


def _status_to_pulse_status(status: str) -> str | None:
    return {
        "CMD_RECEBIDO": "cmd_recebido",
        "CMD_DUPLICADO": "cmd_duplicado",
        "PULSO_INICIADO": "pulso_iniciado",
        "LIBERADO": "pulso_enviado",
        "PULSO_CONFIRMADO": "pulso_unitario",
        "PULSOS_CONCLUIDOS": "pulso_confirmado",
        "PULSOS_ENVIADOS_SEM_RETORNO": "pulso_confirmado",
        "PULSO_NAO_CONFIRMADO": "pulso_sem_retorno",
        "SALDO_PENDENTE": "saldo_pendente",
        "UPDATE_INICIADO": "update_iniciado",
        "UPDATE_OK": "update_ok",
        "UPDATE_SEM_NOVIDADE": "update_sem_novidade",
        "UPDATE_FALHOU": "update_falhou",
        "CMD_IGNORADO": "falha_cmd_ignorado",
        "PULSO_BLOQUEADO_SEGURANCA": "falha_bloqueado",
    }.get(status)


def _parse_int_field(fields: dict[str, str], key: str) -> int | None:
    value = fields.get(key)
    if value is None:
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _parse_ipv4_field(fields: dict[str, str], key: str) -> str | None:
    """IPv4 valido e diferente de 0.0.0.0 (placa sem IP); senao None."""
    value = (fields.get(key) or "").strip()
    try:
        ip = ipaddress.IPv4Address(value)
    except ValueError:
        return None
    return None if ip.is_unspecified else str(ip)

UNKNOWN_ID_WARNING_INTERVAL = timedelta(minutes=10)
_ultimo_aviso_id_nao_cadastrado: dict[str, datetime] = {}


def _avisar_id_nao_cadastrado(machine_id: str) -> None:
    """Loga no maximo uma vez a cada 10 min por ID (a placa manda varias
    mensagens por minuto)."""
    agora = datetime.utcnow()
    ultimo = _ultimo_aviso_id_nao_cadastrado.get(machine_id)
    if ultimo and agora - ultimo < UNKNOWN_ID_WARNING_INTERVAL:
        return
    _ultimo_aviso_id_nao_cadastrado[machine_id] = agora
    print(f"Mensagem MQTT ignorada: maquina {machine_id!r} nao esta cadastrada no painel")


def _processar_wifi_info(db, maquina, machine_id: str, fields: dict[str, str]) -> None:
    """STATUS|WIFI_INFO: rede/senha atuais da placa (so quando mudam, ou a
    pedido do painel). A senha vai criptografada para o historico de redes e
    NUNCA para historico_operacoes nem para os logs."""
    from app.services.wifi_credenciais import decodificar_hex, registrar_wifi_info

    ssid = decodificar_hex(fields.get("ssid_hex"), 32)
    senha = decodificar_hex(fields.get("pass_hex"), 64)
    command_id = fields.get("cmd")
    if not ssid or senha is None:
        print(f"WIFI_INFO invalido ignorado para maquina {machine_id}")
    else:
        hash_anterior = maquina.wifi_credencial_hash
        registrar_wifi_info(db, maquina, ssid, senha)
        if maquina.wifi_credencial_hash != hash_anterior:
            db.add(
                HistoricoOperacao(
                    maquina_id=machine_id,
                    categoria="DISPOSITIVO",
                    descricao=f"Rede Wi-Fi da placa: {ssid}",
                    valor=None,
                    command_id=command_id,
                    pulse_status=None,
                    created_at=datetime.utcnow(),
                )
            )
        db.commit()
        print(f"WIFI_INFO registrado para maquina {machine_id}: rede={ssid!r}")
    if command_id:
        update_command_from_device_status(command_id, "WIFI_INFO")


PORTAL_VOLTA_MAXIMA = timedelta(minutes=30)  # portal fica no ar no maximo 8 min + reinicio


def _marcar_configuracao_no_local(maquina, status: str | None, fields: dict[str, str], agora: datetime) -> None:
    """Marca que alguem configurou a placa no local (portal dos 5 cliques).
    Funciona com qualquer firmware: RESET_WIFI_BOTAO chega antes do portal
    abrir e a primeira mensagem depois dele significa que a placa voltou.
    CONFIG_SALVA (2.8.4+) e WIFI_PORTAL_TENTATIVA r=1 (2.8.2+) tambem contam."""
    if status == "RESET_WIFI_BOTAO":
        maquina.portal_aberto_em = agora
        return
    if status == "CONFIG_SALVA" or (status == "WIFI_PORTAL_TENTATIVA" and fields.get("r") == "1"):
        maquina.portal_configurada_em = agora
        maquina.portal_aberto_em = None
        return
    aberto = maquina.portal_aberto_em
    if aberto and agora - aberto >= timedelta(seconds=5):
        if agora - aberto <= PORTAL_VOLTA_MAXIMA:
            maquina.portal_configurada_em = agora
        maquina.portal_aberto_em = None


def on_connect(client, userdata, flags, rc):
    print(f"MQTT conectado com código {rc}")
    client.subscribe(TOPIC)

def on_message(client, userdata, msg):
    try:
        payload = msg.payload.decode()
        topic_parts = msg.topic.split('/')
        if len(topic_parts) >= 3:
            id_extraido = topic_parts[2]
        else:
            print("Tópico inválido")
            return
        db: Session = SessionLocal()
        maquina = db.query(Maquina).filter(Maquina.id_hardware == id_extraido).first()
        if not maquina:
            # Placa com ID que nao foi cadastrado no painel: ignora. Antes ela
            # era criada sozinha como "Desconhecido" (1008, 14/10/2026), o que
            # depois bloqueava o cadastro real desse ID ("Maquina ja
            # cadastrada") e um ID digitado errado empurrava o proximo ID
            # automatico. Para usar a placa, cadastre o ID no painel primeiro.
            _avisar_id_nao_cadastrado(id_extraido)
            db.close()
            return

        status, status_fields = _parse_status_payload(payload)

        # O Last Will do MQTT (STATUS|OFFLINE) e publicado PELO BROKER quando a
        # conexao TCP da maquina cai de forma suja (queda de energia, crash,
        # rede caindo sem desconexao limpa) - nao e um sinal de que ela esta
        # viva, entao NAO deve atualizar ultimo_sinal (isso faria o dashboard
        # mostrar a maquina como "acabou de ficar online" no exato momento em
        # que ela caiu). So registra o evento no historico para dar
        # visibilidade quase imediata da queda, sem esperar o timeout normal
        # de heartbeat (ate 5 min).
        if status == "OFFLINE":
            db.add(
                HistoricoOperacao(
                    maquina_id=id_extraido,
                    categoria="DISPOSITIVO",
                    descricao="Maquina caiu (MQTT last will - queda de energia, crash ou rede sem desconexao limpa)",
                    valor=None,
                    command_id=None,
                    pulse_status=None,
                    created_at=datetime.utcnow(),
                )
            )
            db.commit()
            print(f"Last Will recebido para maquina {id_extraido}: {payload}")
            db.close()
            return

        # Sempre que receber sinal (que nao seja o last will acima), atualiza
        # o timestamp do ultimo sinal
        agora = datetime.utcnow()
        sinal_anterior = maquina.ultimo_sinal
        maquina.ultimo_sinal = agora
        _marcar_configuracao_no_local(maquina, status, status_fields, agora)
        db.commit()
        if status == "WIFI_INFO":
            _processar_wifi_info(db, maquina, id_extraido, status_fields)
            db.close()
            return
        if status == "WIFI_PORTAL_TENTATIVA":
            from app.services.wifi_credenciais import motivo_legivel, registrar_tentativa_portal

            tentativa = registrar_tentativa_portal(db, id_extraido, status_fields)
            if tentativa:
                situacao = "conectou" if tentativa.resultado == "trocado" else motivo_legivel(tentativa.motivo)
                db.add(
                    HistoricoOperacao(
                        maquina_id=id_extraido,
                        categoria="DISPOSITIVO",
                        descricao=f"Tentativa de Wi-Fi no portal: rede {tentativa.ssid} - {situacao}",
                        valor=None,
                        command_id=None,
                        pulse_status=None,
                        created_at=datetime.utcnow(),
                    )
                )
            db.commit()
            db.close()
            return
        if status == "WIFI_LOCALIZACAO":
            # Consulta o Google fora do worker (nao atrasa pagamentos).
            from app.services.geolocalizacao_wifi import localizar_por_wifi_em_segundo_plano

            db.close()
            update_command_from_device_status(status_fields.get("cmd"), "WIFI_LOCALIZACAO")
            localizar_por_wifi_em_segundo_plano(id_extraido, status_fields.get("aps"))
            return
        if status == "WIFI_RODIZIO":
            # Rodizio de redes reserva (firmware 2.9.0+): a placa conectou numa
            # rede diferente da ultima avisada. ordem=0 e' a principal.
            from app.services.wifi_credenciais import decodificar_hex

            ordem = _parse_int_field(status_fields, "ordem")
            ssid = decodificar_hex(status_fields.get("ssid_hex"), 32) or "?"
            rede = "na rede principal" if ordem == 0 else f"na rede reserva {ordem}"
            db.add(
                HistoricoOperacao(
                    maquina_id=id_extraido,
                    categoria="DISPOSITIVO",
                    descricao=f"Wi-Fi: conectou {rede} ({ssid})",
                    valor=None,
                    command_id=None,
                    pulse_status=None,
                    created_at=datetime.utcnow(),
                )
            )
            db.commit()
            db.close()
            return
        if status == "WIFI_REDES":
            from app.services.wifi_credenciais import interpretar_redes

            maquina.wifi_redes_json = json.dumps(
                {
                    "redes": interpretar_redes(status_fields.get("redes")),
                    "total": _parse_int_field(status_fields, "total"),
                    "erro": status_fields.get("erro"),
                }
            )
            maquina.wifi_redes_em = datetime.utcnow()
            db.commit()
            db.close()
            update_command_from_device_status(status_fields.get("cmd"), "WIFI_REDES")
            return
        if status:
            command_id = status_fields.get("cmd")
            firmware_version = status_fields.get("fw")
            wifi_rssi = _parse_int_field(status_fields, "rssi")
            wifi_quality = _parse_int_field(status_fields, "wifi")
            if wifi_rssi is not None:
                maquina.wifi_rssi = wifi_rssi
            if wifi_quality is not None:
                maquina.wifi_quality = max(0, min(100, wifi_quality))
            ip_local = _parse_ipv4_field(status_fields, "ip")
            if ip_local:
                maquina.ip_local = ip_local
            uptime_seconds = _parse_int_field(status_fields, "uptime")
            free_heap_bytes = _parse_int_field(status_fields, "heap")
            wifi_reconnect_count = _parse_int_field(status_fields, "wifi_rc")
            mqtt_reconnect_count = _parse_int_field(status_fields, "mqtt_rc")
            short_pulse_count = _parse_int_field(status_fields, "pulsos_curtos")
            wifi_disconnect_reason = _parse_int_field(status_fields, "wifi_disc_reason")
            wifi_disconnect_count = _parse_int_field(status_fields, "wifi_disc_count")
            reset_reason = status_fields.get("reset")
            forced_restart_reason = status_fields.get("forced_restart")
            if uptime_seconds is not None:
                maquina.uptime_seconds = uptime_seconds
            if free_heap_bytes is not None:
                maquina.free_heap_bytes = free_heap_bytes
            if wifi_reconnect_count is not None:
                maquina.wifi_reconnect_count = wifi_reconnect_count
            if mqtt_reconnect_count is not None:
                maquina.mqtt_reconnect_count = mqtt_reconnect_count
            if short_pulse_count is not None:
                maquina.short_pulse_count = short_pulse_count
            if wifi_disconnect_reason is not None:
                maquina.wifi_disconnect_reason = wifi_disconnect_reason
            if wifi_disconnect_count is not None:
                maquina.wifi_disconnect_count = wifi_disconnect_count
            if reset_reason:
                maquina.last_reset_reason = reset_reason
            # forced_restart e "none" na maioria dos heartbeats; so vira algo
            # diferente na primeira sessao depois que a maquina se reiniciou
            # sozinha por ter ficado presa (escada de Wi-Fi ou watchdog de
            # MQTT em PONTOsalvioIOScerto.ino). So loga o evento quando o
            # motivo muda, senao repetiria a cada heartbeat de 10s enquanto
            # durar a sessao.
            if (
                forced_restart_reason
                and forced_restart_reason != "none"
                and forced_restart_reason != maquina.last_forced_restart_reason
            ):
                maquina.last_forced_restart_reason = forced_restart_reason
                maquina.last_forced_restart_at = datetime.utcnow()
                db.add(
                    HistoricoOperacao(
                        maquina_id=id_extraido,
                        categoria="DISPOSITIVO",
                        descricao=f"Maquina se reiniciou sozinha apos ficar presa (motivo: {forced_restart_reason})",
                        valor=None,
                        command_id=None,
                        pulse_status=None,
                        created_at=datetime.utcnow(),
                    )
                )
            if firmware_version:
                previous_firmware_version = maquina.firmware_version
                maquina.firmware_version = firmware_version
                maquina.firmware_updated_at = datetime.utcnow()
                # So considera "atualizado" se a versao realmente mudou. Antes
                # qualquer heartbeat depois de uma falha (ex.: 404 no .bin)
                # marcava "updated" com a placa ainda na versao antiga.
                version_changed = previous_firmware_version != firmware_version
                # "restarting" so' existe depois de UPDATE_OK (a placa gravou o
                # .bin com sucesso). Se ela voltou a falar, a atualizacao
                # terminou - mesmo regravando um .bin com o mesmo nome de versao
                # (1006, 13/10/2026: ficou preso em "Reiniciando" no painel).
                reiniciou_apos_update_ok = maquina.firmware_update_status == "restarting"
                if (version_changed or reiniciou_apos_update_ok) and maquina.firmware_update_status in {"sent", "downloading", "restarting", "failed", "no_update"}:
                    maquina.firmware_update_status = "updated"
                    maquina.firmware_update_finished_at = datetime.utcnow()
                    maquina.firmware_update_progress = 100
                    maquina.firmware_update_error = None
                    maquina.firmware_last_good_version = firmware_version
                    # O alvo e' cadastrado com o nome descritivo da versao no
                    # painel (ex.: "Reconect rapido Versao final"), nao com a
                    # string tecnica que a placa reporta (ex.: version_2.7.5-...).
                    # Comparar os dois nunca bate, e o alvo ficava preso pra
                    # sempre mesmo apos a atualizacao funcionar - a maquina
                    # nunca saia de "Atencao". A transicao pra "updated" ja' e'
                    # o sinal real de que a atualizacao concluiu, entao o alvo
                    # e' limpo aqui independente do nome.
                    maquina.firmware_target_version = None
                elif maquina.firmware_target_version and maquina.firmware_target_version == firmware_version:
                    maquina.firmware_target_version = None
            if status == "UPDATE_INICIADO":
                maquina.firmware_update_status = "downloading"
                maquina.firmware_update_started_at = datetime.utcnow()
                maquina.firmware_update_progress = 0
                maquina.firmware_update_error = None
                if command_id:
                    maquina.firmware_update_command_id = command_id
                if status_fields.get("url"):
                    maquina.firmware_update_url = status_fields.get("url")
            elif status == "UPDATE_PROGRESSO":
                progress = _parse_int_field(status_fields, "percent")
                if progress is not None:
                    maquina.firmware_update_progress = max(0, min(100, progress))
            elif status == "UPDATE_OK":
                maquina.firmware_update_status = "restarting"
                maquina.firmware_update_finished_at = datetime.utcnow()
                maquina.firmware_update_progress = 100
            elif status == "UPDATE_SEM_NOVIDADE":
                maquina.firmware_update_status = "no_update"
                maquina.firmware_update_finished_at = datetime.utcnow()
            elif status == "UPDATE_FALHOU":
                maquina.firmware_update_status = "failed"
                maquina.firmware_update_finished_at = datetime.utcnow()
                maquina.firmware_update_error = (status_fields.get("erro") or "falha_desconhecida")[:500]
            elif status == "PULSO_INICIADO":
                # Marca o inicio da liberacao de credito na linha moeda. Usado
                # para filtrar o falso positivo de "PELUCIA ENTREGUE (OUT)"
                # causado por interferencia eletrica do driver de credito no
                # sensor OUT em maquinas com o filtro ignorar_saida_pos_credito
                # ativado (ver processamento de pulso mais abaixo).
                maquina.credito_liberado_em = datetime.utcnow()
            pulse_status = _status_to_pulse_status(status)
            if status.startswith("WIFI_TROCA") or status.startswith("WIFI_TESTE") or status == "WIFI_TROCADO":
                from app.services.wifi_credenciais import atualizar_tentativa

                atualizar_tentativa(db, command_id, status, status_fields)
            if status in ("WIFI_RESERVAS_SALVAS", "WIFI_RESERVAS_RECUSADAS"):
                from app.services.wifi_reservas import concluir_envio

                concluir_envio(db, maquina, command_id)
            if command_id:
                update_command_from_device_status(command_id, status)
            if command_id and pulse_status:
                update_pulse_status(command_id, pulse_status)
            is_routine_heartbeat = (
                status == ONLINE_HEARTBEAT_STATUS
                and sinal_anterior is not None
                and (agora - sinal_anterior) < ONLINE_HEARTBEAT_GAP_THRESHOLD
            ) or status in NOISY_STATUSES_NOT_LOGGED
            if not is_routine_heartbeat:
                db.add(
                    HistoricoOperacao(
                        maquina_id=id_extraido,
                        categoria="DISPOSITIVO",
                        descricao=device_event_description(
                            status,
                            command_id,
                            " ".join(f"{key}={value}" for key, value in status_fields.items() if key != "cmd") or None,
                        ),
                        valor=None,
                        command_id=command_id,
                        pulse_status=pulse_status,
                        created_at=datetime.utcnow(),
                    )
                )
            # Commit sempre roda aqui, mesmo em heartbeat de rotina, para nao perder
            # a telemetria (wifi, uptime, heap, etc.) que foi atualizada em maquina acima.
            db.commit()
            if maquina.wifi_reservas_pendente and not status.startswith("WIFI_RESERVAS_"):
                # Redes reserva salvas com a maquina offline: vao agora.
                from app.services.wifi_reservas import enviar_reservas_pendentes

                enviar_reservas_pendentes(db, maquina)
            print(f"Status MQTT registrado para maquina {id_extraido}: {payload}")
            db.close()
            return
        # Processamento de pulso
        if payload == "MOEDA DETECTADA (IN)":
            # Maquina de ficha: cada pulso e' uma ficha e vale valor_ficha.
            eh_ficha = bool(maquina.maquina_ficha and maquina.valor_ficha)
            valor_entrada = float(maquina.valor_ficha) if eh_ficha else 1.00
            nova_transacao = Transacao(
                maquina_id=id_extraido,
                tipo=EventoTipo.in_flux,
                metodo=MetodoPagamento.fisico,
                valor=valor_entrada
            )
            db.add(nova_transacao)
            db.flush()
            registrar_venda_pagamento(
                db,
                maquina_id=id_extraido,
                valor=valor_entrada,
                origem="fisico",
                transacao_id=nova_transacao.id,
                provider="fisico",
                tipo_pagamento="ficha" if eh_ficha else "moeda_nota",
                status_pulso="fisico",
                created_at=nova_transacao.data_hora,
            )
            # Mesmo marcador que PULSO_INICIADO (credito via MQTT) usa pro
            # filtro ignorar_saida_pos_credito funcionar - sem isso, esse
            # filtro NUNCA suprimia ruido do sensor OUT apos pagamento FISICO
            # (so cobria credito digital), porque moeda/nota nunca passa pelo
            # fluxo de "PULSO_INICIADO" (so' libera o rele direto no hardware).
            maquina.credito_liberado_em = datetime.utcnow()
            db.commit()
            print(f"Transação FISICO IN registrada para máquina {id_extraido}")
        elif payload == "PELUCIA ENTREGUE (OUT)":
            credito_recente = (
                maquina.credito_liberado_em
                and (datetime.utcnow() - maquina.credito_liberado_em) < OUT_POS_CREDITO_IGNORE_WINDOW
            )
            if eh_vending(maquina):
                # Vending: os premios saem pelo valor que entra (services/vending.py);
                # o sensor nao conta, senao o premio seria contado duas vezes.
                db.add(
                    HistoricoOperacao(
                        maquina_id=id_extraido,
                        categoria="DISPOSITIVO",
                        descricao="Saida fisica (OUT) nao contada: maquina vending conta os premios pelo valor que entra",
                        valor=None,
                        command_id=None,
                        pulse_status=None,
                        created_at=datetime.utcnow(),
                    )
                )
                db.commit()
            elif maquina.ignorar_saida_pos_credito and credito_recente:
                db.add(
                    HistoricoOperacao(
                        maquina_id=id_extraido,
                        categoria="DISPOSITIVO",
                        descricao="Saida fisica (OUT) ignorada: ocorreu logo apos liberacao de credito e o filtro anti falso-positivo esta ativo para esta maquina",
                        valor=None,
                        command_id=None,
                        pulse_status=None,
                        created_at=datetime.utcnow(),
                    )
                )
                db.commit()
                print(f"Transação FISICO OUT IGNORADA (filtro pos-credito) para máquina {id_extraido}")
            else:
                nova_transacao = Transacao(
                    maquina_id=id_extraido,
                    tipo=EventoTipo.out_flux,
                    metodo=MetodoPagamento.fisico,
                    valor=0.0
                )
                db.add(nova_transacao)
                db.commit()
                print(f"Transação FISICO OUT registrada para máquina {id_extraido}")
        db.close()
    except Exception as e:
        print(f"Erro ao processar mensagem MQTT: {e}")
        # Grava erro no banco de dados (Logs). Se o banco estiver fora (ex.:
        # manutencao do Render em 08/12/2026), essa gravacao tambem falha; a
        # excecao nao pode escapar daqui, senao derruba o loop MQTT de vez.
        try:
            db = SessionLocal()
            log = Logs(
                message=str(e),
                level="ERROR"
            )
            db.add(log)
            db.commit()
            db.close()
        except Exception as log_error:
            print(f"Nao foi possivel gravar o erro MQTT no banco: {log_error}")

def start_mqtt_worker():
    # Supervisor: se o loop MQTT cair por qualquer motivo, reconecta sozinho
    # em vez de deixar todas as maquinas "offline" ate um restart manual.
    import time
    while True:
        try:
            _run_mqtt_client()
        except Exception as e:
            print(f"Worker MQTT caiu, reiniciando em 10s: {e}")
        time.sleep(10)

def _run_mqtt_client():
    client = mqtt.Client(client_id=settings.MQTT_CLIENT_ID)
    if getattr(settings, "MQTT_USERNAME", None):
        client.username_pw_set(settings.MQTT_USERNAME, settings.MQTT_PASSWORD)
    tls_kwargs = mqtt_tls_kwargs()
    if tls_kwargs:
        client.tls_set(**tls_kwargs)
    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(settings.MQTT_BROKER_URL, int(settings.MQTT_BROKER_PORT), 60)
    client.loop_forever()
