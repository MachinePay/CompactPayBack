from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import re

from sqlalchemy import func, or_
from sqlalchemy.orm import Session, aliased

from app.models.models import (
    AuditoriaOperacao,
    EscutaTerminal,
    EventoTipo,
    FechamentoMaquina,
    HistoricoOperacao,
    Maquina,
    MetodoPagamento,
    SumupTransacaoPendente,
    Transacao,
    VendaPagamento,
)
from app.services.horario_fechado import maquina_fechada
from app.services.mercado_pago import get_active_terminal_for_machine
from app.services.pagamentos_helpers import should_allow_refund
from app.services.vending import campos_vending

OTA_TIMEOUT = timedelta(minutes=3)
OTA_ACTIVE_STATUSES = {"sent", "downloading", "restarting"}
PHYSICAL_PAYMENT_GROUP_WINDOW = timedelta(seconds=8)


def transacao_tipo_in_filter():
    return Transacao.tipo.in_([EventoTipo.in_flux, EventoTipo.in_flux.name, EventoTipo.in_flux.value, "IN"])


def transacao_tipo_out_filter():
    return Transacao.tipo.in_([EventoTipo.out_flux, EventoTipo.out_flux.name, EventoTipo.out_flux.value, "OUT"])


def transacao_metodo_fisico_filter():
    return Transacao.metodo.in_([MetodoPagamento.fisico, MetodoPagamento.fisico.name, MetodoPagamento.fisico.value, "FISICO"])


def transacao_tipo_value(tipo) -> str:
    value = getattr(tipo, "value", tipo)
    if value in {EventoTipo.in_flux.name, EventoTipo.in_flux.value, "IN"}:
        return "IN"
    if value in {EventoTipo.out_flux.name, EventoTipo.out_flux.value, "OUT"}:
        return "OUT"
    return str(value or "")


# Offset fixo UTC-3: o Brasil aboliu o horario de verao em 2019, entao nao
# ha' necessidade (nem risco de faltar o pacote tzdata no ambiente) de usar
# zoneinfo com o fuso "America/Sao_Paulo" completo.
BRASILIA_TZ = timezone(timedelta(hours=-3))


def _brasilia_hoje() -> date:
    return datetime.now(BRASILIA_TZ).date()


def _brasilia_local_to_utc_naive(value: datetime) -> datetime:
    """Recebe um datetime "de parede" em horario de Brasilia (sem tzinfo) e
    devolve o equivalente em UTC, tambem sem tzinfo (para comparar com as
    colunas datetime que o banco guarda em UTC via datetime.utcnow())."""
    aware = value.replace(tzinfo=BRASILIA_TZ)
    return aware.astimezone(timezone.utc).replace(tzinfo=None)


def apply_transacao_periodo(
    query,
    periodo: str | None = None,
    data_inicio: str | None = None,
    data_fim: str | None = None,
):
    dt_inicio, dt_fim = resolve_date_window(periodo, data_inicio, data_fim)
    return query.filter(
        Transacao.data_hora >= dt_inicio,
        Transacao.data_hora <= dt_fim,
    )


def resolve_date_window(
    periodo: str | None = None,
    data_inicio: str | None = None,
    data_fim: str | None = None,
):
    """As colunas de data no banco (data_hora, created_at) sao gravadas com
    datetime.utcnow(). "periodo"/"data_inicio"/"data_fim" chegam pensados no
    calendario de Brasilia (e' o que o usuario ve na tela). Se comparassemos
    esses limites direto contra as colunas em UTC, qualquer evento entre
    ~21h e meia-noite (horario de Brasilia) cairia no dia seguinte em UTC e
    sumiria do periodo "hoje"/"ultimos X dias" que o usuario esperava ver -
    por isso toda a janela e' calculada em horario de Brasilia e so depois
    convertida para UTC no fim."""
    hoje = _brasilia_hoje()
    if data_inicio or data_fim:
        # Aceita so a data ("2026-10-19", dia inteiro) ou data + hora
        # ("2026-10-19T14:30", filtro de horario da tela). Com hora, o fim
        # inclui o minuto inteiro (14:30 vai ate 14:30:59.999999).
        # So o "ate" preenchido = desde o ultimo fechamento ate ali (inicio
        # sem limite, o clamp por ultimo fechamento da maquina corta - igual
        # periodo="fechamento"). So o "de" preenchido = dali ate hoje.
        start_local = datetime.fromisoformat(data_inicio) if data_inicio else datetime(2000, 1, 1)
        if not data_fim:
            end_local = datetime.combine(hoje, datetime.max.time())
        elif "T" in data_fim:
            end_local = datetime.fromisoformat(data_fim).replace(second=0, microsecond=0)
            end_local += timedelta(minutes=1) - timedelta(microseconds=1)
        else:
            end_local = (
                datetime.fromisoformat(data_fim) + timedelta(days=1) - timedelta(microseconds=1)
            )
        return (
            _brasilia_local_to_utc_naive(start_local),
            _brasilia_local_to_utc_naive(end_local),
        )

    if periodo == "30dias":
        end_local = datetime.combine(hoje, datetime.max.time())
        start_local = datetime.combine(hoje - timedelta(days=30), datetime.min.time())
        return (
            _brasilia_local_to_utc_naive(start_local),
            _brasilia_local_to_utc_naive(end_local),
        )

    if periodo == "dia":
        start_local = datetime.combine(hoje, datetime.min.time())
        end_local = datetime.combine(hoje, datetime.max.time())
        return (
            _brasilia_local_to_utc_naive(start_local),
            _brasilia_local_to_utc_naive(end_local),
        )

    if periodo == "mes":
        start_local = datetime.combine(hoje.replace(day=1), datetime.min.time())
        end_local = datetime.combine(hoje, datetime.max.time())
        return (
            _brasilia_local_to_utc_naive(start_local),
            _brasilia_local_to_utc_naive(end_local),
        )

    if periodo == "fechamento":
        # Sem limite de calendario - o clamp por "ultimo fechamento de cada
        # maquina" (serialize_machine_summary/serialize_machines_summary_batch)
        # e' quem de fato corta o inicio. Maquina com fechamento recente mostra
        # so o que veio depois dele; maquina sem nenhum fechamento ainda mostra
        # tudo desde sempre, em vez de ficar preso a um mes de calendario que
        # nao tem nada a ver com o ciclo real de fechamento do operador.
        start_local = datetime(2000, 1, 1)
        end_local = datetime.combine(hoje, datetime.max.time())
        return (
            _brasilia_local_to_utc_naive(start_local),
            _brasilia_local_to_utc_naive(end_local),
        )

    end_local = datetime.combine(hoje, datetime.max.time())
    start_local = end_local - timedelta(days=6)
    return (
        _brasilia_local_to_utc_naive(start_local),
        _brasilia_local_to_utc_naive(end_local),
    )


def real_payment_history_query(db: Session, machine_ids: list[str], start_dt: datetime, end_dt: datetime):
    query = db.query(HistoricoOperacao).filter(
        HistoricoOperacao.categoria == "PAGAMENTO",
        HistoricoOperacao.created_at >= start_dt,
        HistoricoOperacao.created_at <= end_dt,
    )
    if not machine_ids:
        return query.filter(HistoricoOperacao.id.is_(None))
    return query.filter(
        HistoricoOperacao.maquina_id.in_(machine_ids),
        or_(HistoricoOperacao.provider.is_(None), HistoricoOperacao.provider != "manual"),
        ~HistoricoOperacao.descricao.ilike("%lancado pelo painel%"),
    )


def real_revenue_totals(db: Session, machine_ids: list[str], start_dt: datetime, end_dt: datetime) -> tuple[float, int]:
    breakdown = real_revenue_breakdown(db, machine_ids, start_dt, end_dt)
    return float(breakdown["total"]), int(breakdown["count"])


def real_revenue_breakdown(db: Session, machine_ids: list[str], start_dt: datetime, end_dt: datetime) -> dict:
    if not machine_ids:
        return {"total": 0.0, "digital": 0.0, "fisico": 0.0, "fisico_quantidade": 0, "count": 0, "devolvido": 0.0}

    vendas_base_query = db.query(VendaPagamento).filter(
        VendaPagamento.maquina_id.in_(machine_ids),
        VendaPagamento.created_at >= start_dt,
        VendaPagamento.created_at <= end_dt,
        VendaPagamento.conta_faturamento.is_(True),
    )
    # O total (e o digital/fisico/count derivados dele) so soma vendas que
    # NAO foram devolvidas - estorno tem que descontar do faturamento, nao
    # continuar contando como se o dinheiro ainda estivesse com a gente.
    vendas_query = vendas_base_query.filter(VendaPagamento.refunded_at.is_(None))
    vendas_total = float(vendas_query.with_entities(func.sum(VendaPagamento.valor_liquido)).scalar() or 0.0)
    vendas_fisicas_query = vendas_query.filter(or_(VendaPagamento.origem == "fisico", VendaPagamento.provider == "fisico"))
    vendas_fisicas = float(vendas_fisicas_query.with_entities(func.sum(VendaPagamento.valor_liquido)).scalar() or 0.0)
    # Quantidade de entradas fisicas (em maquina de ficha = fichas que entraram).
    vendas_fisicas_quantidade = vendas_fisicas_query.with_entities(func.count(VendaPagamento.id)).scalar() or 0
    vendas_digitais = max(0.0, vendas_total - vendas_fisicas)
    vendas_count = (
        vendas_query.filter(VendaPagamento.conta_ticket_medio.is_(True))
        .with_entities(func.count(VendaPagamento.id))
        .scalar()
        or 0
    )
    vendas_devolvidas = float(
        vendas_base_query.filter(VendaPagamento.refunded_at.isnot(None))
        .with_entities(func.sum(VendaPagamento.valor_liquido))
        .scalar()
        or 0.0
    )

    historicos_com_venda = db.query(VendaPagamento.historico_id).filter(VendaPagamento.historico_id.isnot(None))
    digital_legado_query = real_payment_history_query(db, machine_ids, start_dt, end_dt).filter(
        ~HistoricoOperacao.id.in_(historicos_com_venda),
        HistoricoOperacao.refunded_at.is_(None),
    )
    digital_legado = float(digital_legado_query.with_entities(func.sum(HistoricoOperacao.valor)).scalar() or 0.0)
    digital_legado_count = digital_legado_query.with_entities(func.count(HistoricoOperacao.id)).scalar() or 0
    digital_legado_devolvido = float(
        real_payment_history_query(db, machine_ids, start_dt, end_dt)
        .filter(
            ~HistoricoOperacao.id.in_(historicos_com_venda),
            HistoricoOperacao.refunded_at.isnot(None),
        )
        .with_entities(func.sum(HistoricoOperacao.valor))
        .scalar()
        or 0.0
    )

    transacoes_com_venda = db.query(VendaPagamento.transacao_id).filter(VendaPagamento.transacao_id.isnot(None))
    fisico_legado_query = db.query(Transacao).filter(
        Transacao.maquina_id.in_(machine_ids),
        transacao_tipo_in_filter(),
        transacao_metodo_fisico_filter(),
        Transacao.data_hora >= start_dt,
        Transacao.data_hora <= end_dt,
        ~Transacao.id.in_(transacoes_com_venda),
    )
    fisico_legado = float(fisico_legado_query.with_entities(func.sum(Transacao.valor)).scalar() or 0.0)
    fisico_legado_count = fisico_legado_query.with_entities(func.count(Transacao.id)).scalar() or 0

    total_digital = vendas_digitais + digital_legado
    total_fisico = vendas_fisicas + fisico_legado
    return {
        "total": total_digital + total_fisico,
        "digital": total_digital,
        "fisico": total_fisico,
        "fisico_quantidade": int(vendas_fisicas_quantidade or 0) + int(fisico_legado_count or 0),
        "count": int(vendas_count or 0) + int(digital_legado_count or 0) + int(fisico_legado_count or 0),
        "devolvido": vendas_devolvidas + digital_legado_devolvido,
    }


def real_revenue_breakdown_fechamento_aware(
    db: Session, machine_ids: list[str], start_dt: datetime, end_dt: datetime
) -> dict:
    """Como real_revenue_breakdown, mas cada maquina usa seu proprio "inicio
    efetivo" (max(start_dt, fim do ultimo fechamento dela)) - pagamento que ja
    entrou num fechamento nao pode ser contado de novo no total corrente."""
    if not machine_ids:
        return {"total": 0.0, "digital": 0.0, "fisico": 0.0, "fisico_quantidade": 0, "count": 0, "devolvido": 0.0}

    ultimos_fechamentos = _ultimo_fechamento_fim_por_maquina(db, machine_ids)
    grupos: dict[datetime, list[str]] = {}
    for machine_id in machine_ids:
        fim = ultimos_fechamentos.get(machine_id)
        effective_start = max(start_dt, fim) if fim else start_dt
        grupos.setdefault(effective_start, []).append(machine_id)

    total = digital = fisico = devolvido = 0.0
    count = fisico_quantidade = 0
    for effective_start, ids_do_grupo in grupos.items():
        breakdown = real_revenue_breakdown(db, ids_do_grupo, effective_start, end_dt)
        total += breakdown["total"]
        digital += breakdown["digital"]
        fisico += breakdown["fisico"]
        fisico_quantidade += breakdown.get("fisico_quantidade", 0)
        devolvido += breakdown["devolvido"]
        count += breakdown["count"]
    return {
        "total": total,
        "digital": digital,
        "fisico": fisico,
        "fisico_quantidade": fisico_quantidade,
        "count": count,
        "devolvido": devolvido,
    }


def compute_financial_summary(db: Session, machine_ids: list[str], start_dt: datetime, end_dt: datetime) -> dict:
    breakdown = real_revenue_breakdown_fechamento_aware(db, machine_ids, start_dt, end_dt)
    zero_summary = {
        "faturamento_total": 0.0,
        "faturamento_fisico": 0.0,
        "fisico_quantidade": 0,
        "faturamento_digital": 0.0,
        "ticket_medio": 0.0,
        "vendas_count": 0,
        "testes_count": 0,
        "testes_valor": 0.0,
        "estornos_count": 0,
        "estornos_valor": 0.0,
        "pulsos_ausentes": 0,
    }
    if not machine_ids:
        return zero_summary

    # Creditos de teste (botao "Credito" de teste) sao gravados so em HistoricoOperacao
    # (categoria=TESTE), nunca em VendaPagamento - por isso a contagem vem de la.
    # Mesmo clamp de fechamento por maquina do faturamento acima - teste feito
    # antes do fechamento nao pode continuar contando no periodo corrente.
    ultimos_fechamentos = _ultimo_fechamento_fim_por_maquina(db, machine_ids)

    def _effective_start(machine_id: str) -> datetime:
        fim = ultimos_fechamentos.get(machine_id)
        return max(start_dt, fim) if fim else start_dt

    testes_rows = (
        db.query(HistoricoOperacao.maquina_id, HistoricoOperacao.valor, HistoricoOperacao.created_at)
        .filter(
            HistoricoOperacao.maquina_id.in_(machine_ids),
            HistoricoOperacao.categoria == "TESTE",
            HistoricoOperacao.created_at >= start_dt,
            HistoricoOperacao.created_at <= end_dt,
        )
        .all()
    )
    testes_count = 0
    testes_valor = 0.0
    for maquina_id, valor, created_at in testes_rows:
        if created_at < _effective_start(maquina_id):
            continue
        testes_count += 1
        testes_valor += float(valor or 0.0)

    estornos_query = db.query(VendaPagamento).filter(
        VendaPagamento.maquina_id.in_(machine_ids),
        VendaPagamento.refunded_at.isnot(None),
        VendaPagamento.refunded_at >= start_dt,
        VendaPagamento.refunded_at <= end_dt,
    )
    estornos_count = estornos_query.with_entities(func.count(VendaPagamento.id)).scalar() or 0
    estornos_valor = float(estornos_query.with_entities(func.sum(VendaPagamento.valor_liquido)).scalar() or 0.0)

    pulsos_ausentes = (
        db.query(func.count(VendaPagamento.id))
        .filter(
            VendaPagamento.maquina_id.in_(machine_ids),
            VendaPagamento.created_at >= start_dt,
            VendaPagamento.created_at <= end_dt,
            VendaPagamento.status_pulso.in_(PULSE_ABSENT_STATUSES),
        )
        .scalar()
        or 0
    )

    vendas_count = int(breakdown["count"])
    return {
        "faturamento_total": float(breakdown["total"]),
        "faturamento_fisico": float(breakdown["fisico"]),
        "fisico_quantidade": int(breakdown.get("fisico_quantidade", 0)),
        "faturamento_digital": float(breakdown["digital"]),
        "ticket_medio": float(breakdown["total"]) / vendas_count if vendas_count else 0.0,
        "vendas_count": vendas_count,
        "testes_count": int(testes_count),
        "testes_valor": testes_valor,
        "estornos_count": int(estornos_count),
        "estornos_valor": estornos_valor,
        "pulsos_ausentes": int(pulsos_ausentes),
    }


def _zero_financial_summary() -> dict:
    return {
        "faturamento_total": 0.0,
        "faturamento_fisico": 0.0,
        "fisico_quantidade": 0,
        "faturamento_digital": 0.0,
        "ticket_medio": 0.0,
        "vendas_count": 0,
        "testes_count": 0,
        "testes_valor": 0.0,
        "estornos_count": 0,
        "estornos_valor": 0.0,
        "pulsos_ausentes": 0,
    }


def compute_financial_summary_by_machine(
    db: Session, machine_ids: list[str], start_dt: datetime, end_dt: datetime
) -> dict[str, dict]:
    """Mesma quebra de compute_financial_summary, mas para todas as maquinas de uma
    vez. Busca cada fonte de dado em uma unica query (em vez de uma query por
    maquina) e soma tudo em memoria, evitando N+1 quando ha muitas maquinas."""
    if not machine_ids:
        return {}

    raw = {
        machine_id: {
            "digital": 0.0,
            "fisico": 0.0,
            "fisico_quantidade": 0,
            "count": 0,
            "testes_count": 0,
            "testes_valor": 0.0,
            "estornos_count": 0,
            "estornos_valor": 0.0,
            "pulsos_ausentes": 0,
        }
        for machine_id in machine_ids
    }

    # Cada maquina pode ter seu proprio ultimo fechamento - pagamento/teste
    # anterior a esse corte nao pode continuar contando no total corrente
    # (senao "Faturamento hoje/mes" do dashboard nao desconta o fechamento).
    ultimos_fechamentos = _ultimo_fechamento_fim_por_maquina(db, machine_ids)

    def _effective_start(machine_id: str) -> datetime:
        fim = ultimos_fechamentos.get(machine_id)
        return max(start_dt, fim) if fim else start_dt

    vendas_rows = (
        db.query(
            VendaPagamento.maquina_id,
            VendaPagamento.origem,
            VendaPagamento.provider,
            VendaPagamento.valor_liquido,
            VendaPagamento.conta_ticket_medio,
            VendaPagamento.created_at,
        )
        .filter(
            VendaPagamento.maquina_id.in_(machine_ids),
            VendaPagamento.created_at >= start_dt,
            VendaPagamento.created_at <= end_dt,
            VendaPagamento.conta_faturamento.is_(True),
            # Venda devolvida nao entra no faturamento - o valor ja saiu da
            # nossa mao. O total estornado continua contabilizado a parte
            # (estornos_valor), so nao soma aqui.
            VendaPagamento.refunded_at.is_(None),
        )
        .all()
    )
    for maquina_id, origem, provider, valor_liquido, conta_ticket_medio, created_at in vendas_rows:
        if created_at < _effective_start(maquina_id):
            continue
        bucket = raw[maquina_id]
        valor = float(valor_liquido or 0.0)
        if origem == "fisico" or provider == "fisico":
            bucket["fisico"] += valor
            bucket["fisico_quantidade"] += 1
        else:
            bucket["digital"] += valor
        if conta_ticket_medio:
            bucket["count"] += 1

    historicos_com_venda = db.query(VendaPagamento.historico_id).filter(VendaPagamento.historico_id.isnot(None))
    digital_legado_rows = (
        real_payment_history_query(db, machine_ids, start_dt, end_dt)
        .filter(
            ~HistoricoOperacao.id.in_(historicos_com_venda),
            HistoricoOperacao.refunded_at.is_(None),
        )
        .with_entities(HistoricoOperacao.maquina_id, HistoricoOperacao.valor, HistoricoOperacao.created_at)
        .all()
    )
    for maquina_id, valor, created_at in digital_legado_rows:
        bucket = raw.get(maquina_id)
        if bucket is None or created_at < _effective_start(maquina_id):
            continue
        bucket["digital"] += float(valor or 0.0)
        bucket["count"] += 1

    transacoes_com_venda = db.query(VendaPagamento.transacao_id).filter(VendaPagamento.transacao_id.isnot(None))
    fisico_legado_rows = (
        db.query(Transacao.maquina_id, Transacao.valor, Transacao.data_hora)
        .filter(
            Transacao.maquina_id.in_(machine_ids),
            transacao_tipo_in_filter(),
            transacao_metodo_fisico_filter(),
            Transacao.data_hora >= start_dt,
            Transacao.data_hora <= end_dt,
            ~Transacao.id.in_(transacoes_com_venda),
        )
        .all()
    )
    for maquina_id, valor, data_hora in fisico_legado_rows:
        bucket = raw.get(maquina_id)
        if bucket is None or data_hora < _effective_start(maquina_id):
            continue
        bucket["fisico"] += float(valor or 0.0)
        bucket["fisico_quantidade"] += 1
        bucket["count"] += 1

    testes_rows = (
        db.query(HistoricoOperacao.maquina_id, HistoricoOperacao.valor, HistoricoOperacao.created_at)
        .filter(
            HistoricoOperacao.maquina_id.in_(machine_ids),
            HistoricoOperacao.categoria == "TESTE",
            HistoricoOperacao.created_at >= start_dt,
            HistoricoOperacao.created_at <= end_dt,
        )
        .all()
    )
    for maquina_id, valor, created_at in testes_rows:
        if created_at < _effective_start(maquina_id):
            continue
        bucket = raw[maquina_id]
        bucket["testes_count"] += 1
        bucket["testes_valor"] += float(valor or 0.0)

    estornos_rows = (
        db.query(VendaPagamento.maquina_id, VendaPagamento.valor_liquido)
        .filter(
            VendaPagamento.maquina_id.in_(machine_ids),
            VendaPagamento.refunded_at.isnot(None),
            VendaPagamento.refunded_at >= start_dt,
            VendaPagamento.refunded_at <= end_dt,
        )
        .all()
    )
    for maquina_id, valor_liquido in estornos_rows:
        bucket = raw[maquina_id]
        bucket["estornos_count"] += 1
        bucket["estornos_valor"] += float(valor_liquido or 0.0)

    pulsos_rows = (
        db.query(VendaPagamento.maquina_id)
        .filter(
            VendaPagamento.maquina_id.in_(machine_ids),
            VendaPagamento.created_at >= start_dt,
            VendaPagamento.created_at <= end_dt,
            VendaPagamento.status_pulso.in_(PULSE_ABSENT_STATUSES),
        )
        .all()
    )
    for (maquina_id,) in pulsos_rows:
        raw[maquina_id]["pulsos_ausentes"] += 1

    result = {}
    for machine_id, bucket in raw.items():
        # O bucket "digital" e somado diretamente (nao por subtracao), entao um
        # valor_liquido negativo isolado nao pode deixar o total negativo aqui -
        # mantem o mesmo espirito do clamp em real_revenue_breakdown.
        digital = max(0.0, bucket["digital"])
        total = digital + bucket["fisico"]
        summary = _zero_financial_summary()
        summary["faturamento_total"] = total
        summary["faturamento_fisico"] = bucket["fisico"]
        summary["fisico_quantidade"] = bucket["fisico_quantidade"]
        summary["faturamento_digital"] = digital
        summary["vendas_count"] = bucket["count"]
        summary["ticket_medio"] = total / bucket["count"] if bucket["count"] else 0.0
        summary["testes_count"] = bucket["testes_count"]
        summary["testes_valor"] = bucket["testes_valor"]
        summary["estornos_count"] = bucket["estornos_count"]
        summary["estornos_valor"] = bucket["estornos_valor"]
        summary["pulsos_ausentes"] = bucket["pulsos_ausentes"]
        result[machine_id] = summary
    return result


def sum_financial_summaries(summaries: list[dict]) -> dict:
    """Combina varios resumos (ex.: das maquinas de um cliente) em um so total.
    Ticket medio nao e uma media das medias - e recalculado a partir dos totais
    somados, senao maquinas com poucas vendas distorceriam o resultado."""
    combined = _zero_financial_summary()
    for summary in summaries:
        combined["faturamento_total"] += summary["faturamento_total"]
        combined["faturamento_fisico"] += summary["faturamento_fisico"]
        combined["fisico_quantidade"] = combined.get("fisico_quantidade", 0) + summary.get("fisico_quantidade", 0)
        combined["faturamento_digital"] += summary["faturamento_digital"]
        combined["vendas_count"] += summary["vendas_count"]
        combined["testes_count"] += summary["testes_count"]
        combined["testes_valor"] += summary["testes_valor"]
        combined["estornos_count"] += summary["estornos_count"]
        combined["estornos_valor"] += summary["estornos_valor"]
        combined["pulsos_ausentes"] += summary["pulsos_ausentes"]
    combined["ticket_medio"] = (
        combined["faturamento_total"] / combined["vendas_count"] if combined["vendas_count"] else 0.0
    )
    return combined


def latest_activity_by_machine(db: Session, machine_ids: list[str]) -> dict:
    if not machine_ids:
        return {}
    rows = (
        db.query(Transacao.maquina_id, func.max(Transacao.data_hora))
        .filter(Transacao.maquina_id.in_(machine_ids))
        .group_by(Transacao.maquina_id)
        .all()
    )
    return dict(rows)


def movement_counts_by_machine(db: Session, machine_ids: list[str], start_dt: datetime, end_dt: datetime) -> dict:
    if not machine_ids:
        return {}
    rows = (
        db.query(Transacao.maquina_id, func.count(Transacao.id))
        .filter(
            Transacao.maquina_id.in_(machine_ids),
            Transacao.data_hora >= start_dt,
            Transacao.data_hora <= end_dt,
        )
        .group_by(Transacao.maquina_id)
        .all()
    )
    return dict(rows)


def latest_payment_by_machine(db: Session, machine_ids: list[str]) -> dict[str, dict]:
    """Ultimo VendaPagamento de cada maquina, buscando tudo numa unica query (via
    ROW_NUMBER) em vez de uma consulta 'ORDER BY ... LIMIT 1' por maquina."""
    if not machine_ids:
        return {}
    row_number = (
        func.row_number()
        .over(partition_by=VendaPagamento.maquina_id, order_by=VendaPagamento.created_at.desc())
        .label("rn")
    )
    subq = (
        db.query(VendaPagamento, row_number)
        .filter(VendaPagamento.maquina_id.in_(machine_ids))
        .subquery()
    )
    venda_alias = aliased(VendaPagamento, subq)
    rows = db.query(venda_alias).filter(subq.c.rn == 1).all()
    result = {}
    for venda in rows:
        result[venda.maquina_id] = {
            "data": venda.created_at,
            "valor": float(venda.valor_liquido or venda.valor_bruto or 0),
            "origem": venda.origem,
            "provider": venda.provider,
            "payment_type": venda.tipo_pagamento,
            "pulse_status": venda.status_pulso,
            "is_teste": bool(venda.is_teste),
        }
    return result


def latest_transacao_in_by_machine(db: Session, machine_ids: list[str]) -> dict[str, dict]:
    """Fallback do faturamento legado (Transacao IN) para maquinas sem nenhuma
    VendaPagamento ainda, tambem buscado em lote."""
    if not machine_ids:
        return {}
    row_number = (
        func.row_number()
        .over(partition_by=Transacao.maquina_id, order_by=Transacao.data_hora.desc())
        .label("rn")
    )
    subq = (
        db.query(Transacao, row_number)
        .filter(Transacao.maquina_id.in_(machine_ids), transacao_tipo_in_filter())
        .subquery()
    )
    transacao_alias = aliased(Transacao, subq)
    rows = db.query(transacao_alias).filter(subq.c.rn == 1).all()
    result = {}
    for transacao in rows:
        metodo = transacao.metodo.value if hasattr(transacao.metodo, "value") else str(transacao.metodo)
        result[transacao.maquina_id] = {
            "data": transacao.data_hora,
            "valor": float(transacao.valor or 0),
            "origem": metodo.lower(),
            "provider": metodo.lower(),
            "payment_type": metodo,
            "pulse_status": "fisico",
            "is_teste": False,
        }
    return result


def latest_pulse_by_machine(db: Session, machine_ids: list[str]) -> dict[str, dict]:
    if not machine_ids:
        return {}
    row_number = (
        func.row_number()
        .over(partition_by=HistoricoOperacao.maquina_id, order_by=HistoricoOperacao.created_at.desc())
        .label("rn")
    )
    subq = (
        db.query(HistoricoOperacao, row_number)
        .filter(
            HistoricoOperacao.maquina_id.in_(machine_ids),
            HistoricoOperacao.pulse_status.isnot(None),
            # Cada evento bruto da placa (categoria=DISPOSITIVO, ex.: um
            # PULSO_NAO_CONFIRMADO por-pulso) grava sua PROPRIA linha com seu
            # proprio pulse_status, sem passar pela trava de finalidade que
            # protege o pagamento/teste em si (update_pulse_status). Incluir
            # essas linhas aqui fazia esta consulta as vezes escolher um
            # evento tecnico tardio e nao-final em vez do resultado final
            # real do pagamento/teste - a placa respondia certo, so essa
            # tela mostrava o evento errado.
            HistoricoOperacao.categoria != "DISPOSITIVO",
        )
        .subquery()
    )
    historico_alias = aliased(HistoricoOperacao, subq)
    rows = db.query(historico_alias).filter(subq.c.rn == 1).all()
    result = {}
    for historico in rows:
        result[historico.maquina_id] = {
            "data": historico.created_at,
            "status": historico.pulse_status,
            "categoria": historico.categoria,
            "descricao": historico.descricao,
            "command_id": historico.command_id,
        }
    return result


def noise_counts_by_machine(db: Session, machine_ids: list[str], since: datetime) -> dict[str, int]:
    if not machine_ids:
        return {}
    rows = (
        db.query(HistoricoOperacao.maquina_id, func.count(HistoricoOperacao.id))
        .filter(
            HistoricoOperacao.maquina_id.in_(machine_ids),
            HistoricoOperacao.categoria == "DISPOSITIVO",
            HistoricoOperacao.created_at >= since,
            or_(
                HistoricoOperacao.descricao.ilike("%PULSE_CURTO%"),
                HistoricoOperacao.descricao.ilike("%CURTO_IGNORADO%"),
                HistoricoOperacao.descricao.ilike("%COIN_RETURN_IGNORADO%"),
            ),
        )
        .group_by(HistoricoOperacao.maquina_id)
        .all()
    )
    return dict(rows)


def quedas_counts_by_machine(db: Session, machine_ids: list[str], since: datetime) -> dict[str, int]:
    """Conta quedas de conexao (MQTT last will) e reinicios forcados por
    maquina desde `since` - mesmo criterio usado no Historico de quedas
    (GET /maquinas/quedas), reaproveitado aqui pra alertar sozinho quando uma
    maquina esta flapando (varias quedas num intervalo curto), sem precisar
    abrir aquela tela pra perceber."""
    if not machine_ids:
        return {}
    rows = (
        db.query(HistoricoOperacao.maquina_id, func.count(HistoricoOperacao.id))
        .filter(
            HistoricoOperacao.maquina_id.in_(machine_ids),
            HistoricoOperacao.categoria == "DISPOSITIVO",
            HistoricoOperacao.created_at >= since,
            or_(
                HistoricoOperacao.descricao.ilike("Maquina caiu%"),
                HistoricoOperacao.descricao.ilike("Maquina se reiniciou sozinha%"),
            ),
        )
        .group_by(HistoricoOperacao.maquina_id)
        .all()
    )
    return dict(rows)


def pagamentos_sem_credito_by_machine(db: Session, machine_ids: list[str], now: datetime) -> dict[str, dict]:
    """Pagamentos digitais (nao teste, nao estornados) que passaram de
    PAGAMENTO_SEM_CREDITO_APOS sem confirmacao nem falha da maquina, nos
    ultimos PAGAMENTO_SEM_CREDITO_JANELA - todos, nao so o ultimo."""
    if not machine_ids:
        return {}
    rows = (
        db.query(
            VendaPagamento.maquina_id,
            func.count(VendaPagamento.id),
            func.coalesce(func.sum(VendaPagamento.valor_bruto), 0.0),
            func.min(VendaPagamento.created_at),
            func.max(VendaPagamento.created_at),
        )
        .filter(
            VendaPagamento.maquina_id.in_(machine_ids),
            VendaPagamento.origem != "fisico",
            VendaPagamento.is_teste.is_(False),
            VendaPagamento.refunded_at.is_(None),
            VendaPagamento.status_pulso.in_(PAYMENT_PENDING_PULSE_STATUSES),
            VendaPagamento.created_at >= now - PAGAMENTO_SEM_CREDITO_JANELA,
            VendaPagamento.created_at <= now - PAGAMENTO_SEM_CREDITO_APOS,
        )
        .group_by(VendaPagamento.maquina_id)
        .all()
    )
    return {
        maquina_id: {"quantidade": qtd, "valor_total": float(total or 0), "mais_antigo": mais_antigo, "mais_recente": mais_recente}
        for maquina_id, qtd, total, mais_antigo, mais_recente in rows
    }


def _tempo_desde(now: datetime, momento: datetime) -> str:
    segundos = max(0, int((now - momento).total_seconds()))
    if segundos < 3600:
        return f"{max(1, segundos // 60)} min"
    if segundos < 86400:
        return f"{segundos // 3600} h"
    return f"{segundos // 86400} dia(s)"


def rajadas_id_duplicado_by_machine(db: Session, machine_ids: list[str], since: datetime) -> dict[str, dict]:
    """Rajadas de quedas de segundos = duas placas com o mesmo ID se derrubando
    na AWS IoT (ela so aceita uma conexao por client id). Mesma regra que o
    Historico de quedas usa pra classificar a queda como "ID duplicado"
    (quedas_diagnostico.py): queda que voltou em ate ID_DUPLICADO_MAX_OFFLINE_S
    com pelo menos ID_DUPLICADO_MIN_QUEDAS quedas na janela de
    ID_DUPLICADO_JANELA em volta. Caso real: 1007 em 08/10/2026."""
    from app.services.quedas_diagnostico import (
        ID_DUPLICADO_JANELA,
        ID_DUPLICADO_MAX_OFFLINE_S,
        ID_DUPLICADO_MIN_QUEDAS,
    )

    if not machine_ids:
        return {}
    eventos_por_maquina: dict[str, list[tuple[datetime, bool]]] = defaultdict(list)
    for maquina_id, created_at, descricao in (
        db.query(HistoricoOperacao.maquina_id, HistoricoOperacao.created_at, HistoricoOperacao.descricao)
        .filter(
            HistoricoOperacao.maquina_id.in_(machine_ids),
            HistoricoOperacao.categoria == "DISPOSITIVO",
            HistoricoOperacao.created_at >= since,
        )
        .order_by(HistoricoOperacao.created_at.asc())
        .all()
    ):
        eventos_por_maquina[maquina_id].append((created_at, (descricao or "").startswith("Maquina caiu")))

    janela_s = ID_DUPLICADO_JANELA.total_seconds()
    resultado: dict[str, dict] = {}
    for maquina_id, eventos in eventos_por_maquina.items():
        quedas = [i for i, (_, is_queda) in enumerate(eventos) if is_queda]
        if len(quedas) < ID_DUPLICADO_MIN_QUEDAS:
            continue
        horarios_quedas = [eventos[i][0] for i in quedas]
        membros: list[datetime] = []
        for i in quedas:
            queda_em = eventos[i][0]
            if i + 1 >= len(eventos):
                continue
            if (eventos[i + 1][0] - queda_em).total_seconds() > ID_DUPLICADO_MAX_OFFLINE_S:
                continue
            vizinhas = sum(1 for h in horarios_quedas if abs((h - queda_em).total_seconds()) <= janela_s)
            if vizinhas >= ID_DUPLICADO_MIN_QUEDAS:
                membros.append(queda_em)
        if membros:
            resultado[maquina_id] = {"quedas": len(membros), "inicio": membros[0], "fim": membros[-1]}
    return resultado


OFFLINE_ALERT_AFTER = timedelta(minutes=5)
NO_PAYMENT_ALERT_AFTER = timedelta(days=7)
NOISE_ALERT_WINDOW = timedelta(hours=24)
NOISE_ALERT_THRESHOLD = 10
QUEDA_ALERT_WINDOW = timedelta(hours=2)
QUEDA_ALERT_THRESHOLD = 3
# Alerta de ID duplicado fica ativo durante a rajada e mais este tempo depois
# da ultima queda dela, pra quem abrir a tela logo depois ainda ver.
ID_DUPLICADO_ALERT_ATIVO_POR = timedelta(minutes=30)


def latest_payment_map(db: Session, machine_ids: list[str]) -> dict[str, dict]:
    pagamentos = latest_payment_by_machine(db, machine_ids)
    legado = latest_transacao_in_by_machine(db, machine_ids)
    return {machine_id: pagamentos.get(machine_id) or legado.get(machine_id) for machine_id in machine_ids}


def wifi_health(quality) -> str:
    if quality is None:
        return "sem_leitura"
    if quality >= 70:
        return "otimo"
    if quality >= 40:
        return "bom"
    return "ruim"


def machine_health_status(
    status_online: bool, wifi_status: str, firmware_alert: bool, pulse_alert: bool, ponto_fechado: bool = False
) -> str:
    if not status_online:
        return "fechado" if ponto_fechado else "offline"
    if wifi_status == "ruim" or firmware_alert or pulse_alert:
        return "atencao"
    return "online"


def serialize_health_machine(maquina: Maquina, now: datetime, ultimo_pagamento: dict | None, ultimo_pulso: dict | None) -> dict:
    status_online = bool(maquina.ultimo_sinal and (now - maquina.ultimo_sinal) < ONLINE_SIGNAL_WINDOW)
    wifi_status = wifi_health(maquina.wifi_quality)
    firmware_update_status = maquina.firmware_update_status or ""
    firmware_alert = (
        firmware_update_status in OTA_ACTIVE_STATUSES
        or firmware_update_status == "failed"
        or bool(maquina.firmware_target_version and maquina.firmware_target_version != maquina.firmware_version)
    )
    pulse_status = str((ultimo_pulso or {}).get("status") or "").lower()
    pulse_alert = pulse_status.startswith("falha") or pulse_status in PULSE_ABSENT_STATUSES
    ponto_fechado = maquina_fechada(maquina, status_online, now)
    health_status = machine_health_status(status_online, wifi_status, firmware_alert, pulse_alert, ponto_fechado)

    return {
        "id_hardware": maquina.id_hardware,
        "cliente_id": maquina.cliente_id,
        "cliente_nome": maquina.dono.nome_empresa if getattr(maquina, "dono", None) else None,
        "nome": maquina.nome_local,
        "localizacao": maquina.localizacao,
        "health_status": health_status,
        "status_online": status_online,
        "ponto_fechado": ponto_fechado,
        "mqtt_status": "conectado" if status_online else "sem_sinal",
        "ultimo_sinal": maquina.ultimo_sinal,
        "wifi_quality": maquina.wifi_quality,
        "wifi_rssi": maquina.wifi_rssi,
        "ip_local": maquina.ip_local,
        "latitude": maquina.latitude,
        "longitude": maquina.longitude,
        "maquina_ficha": bool(maquina.maquina_ficha),
        "valor_ficha": maquina.valor_ficha,
        **campos_vending(maquina),
        "localizacao_origem": maquina.localizacao_origem,
        "localizacao_atualizada_em": maquina.localizacao_atualizada_em,
        "wifi_ssid": maquina.wifi_ssid,
        "wifi_status": wifi_status,
        "firmware_version": maquina.firmware_version,
        "firmware_target_version": maquina.firmware_target_version,
        "firmware_update_status": firmware_update_status,
        "firmware_alert": firmware_alert,
        "ultimo_pagamento": ultimo_pagamento,
        "ultimo_pulso": ultimo_pulso,
        "pulse_alert": pulse_alert,
        "uptime_seconds": maquina.uptime_seconds,
        "free_heap_bytes": maquina.free_heap_bytes,
        "last_reset_reason": maquina.last_reset_reason,
        "wifi_reconnect_count": maquina.wifi_reconnect_count,
        "mqtt_reconnect_count": maquina.mqtt_reconnect_count,
        "short_pulse_count": maquina.short_pulse_count,
        "wifi_disconnect_reason": maquina.wifi_disconnect_reason,
        "wifi_disconnect_count": maquina.wifi_disconnect_count,
        "last_forced_restart_reason": maquina.last_forced_restart_reason,
        "last_forced_restart_at": maquina.last_forced_restart_at,
    }


def compute_all_machines_health(db: Session, maquinas: list[Maquina], now: datetime | None = None) -> list[dict]:
    """Serializa a saude de todas as maquinas buscando os dados em lote (evita
    N+1 quando ha muitas maquinas)."""
    now = now or datetime.utcnow()
    machine_ids = [maquina.id_hardware for maquina in maquinas]
    pagamentos_por_maquina = latest_payment_map(db, machine_ids)
    pulsos_por_maquina = latest_pulse_by_machine(db, machine_ids)
    return [
        serialize_health_machine(
            maquina, now, pagamentos_por_maquina.get(maquina.id_hardware), pulsos_por_maquina.get(maquina.id_hardware)
        )
        for maquina in maquinas
    ]


def make_alert(machine: dict, tipo: str, severidade: str, titulo: str, mensagem: str, detected_at, extra: dict | None = None) -> dict:
    return {
        "id": f"{machine['id_hardware']}:{tipo}",
        "tipo": tipo,
        "severidade": severidade,
        "titulo": titulo,
        "mensagem": mensagem,
        "detected_at": detected_at,
        "maquina": {
            "id_hardware": machine["id_hardware"],
            "nome": machine["nome"],
            "cliente_nome": machine["cliente_nome"],
            "localizacao": machine["localizacao"],
        },
        "extra": extra or {},
    }


def build_machine_alerts(
    machine: dict,
    now: datetime,
    noise_count: int,
    queda_count: int = 0,
    id_duplicado: dict | None = None,
    sem_credito: dict | None = None,
) -> list[dict]:
    alerts = []
    if sem_credito:
        qtd = sem_credito["quantidade"]
        valor = f"R$ {sem_credito['valor_total']:.2f}".replace(".", ",")
        alerts.append(
            make_alert(
                machine,
                "pagamento_sem_credito",
                "critico",
                "Pagamento sem credito confirmado",
                f"{qtd} pagamento(s) ({valor}) sem confirmacao nem falha da maquina ha mais de "
                f"{int(PAGAMENTO_SEM_CREDITO_APOS.total_seconds() // 60)} min - o mais antigo ha "
                f"{_tempo_desde(now, sem_credito['mais_antigo'])}. O cliente pagou e o credito pode nao ter "
                "chegado na maquina: confira o historico da maquina e a fila de comandos.",
                sem_credito["mais_antigo"],
                {
                    "quantidade": qtd,
                    "valor_total": sem_credito["valor_total"],
                    "mais_antigo": sem_credito["mais_antigo"],
                    "mais_recente": sem_credito["mais_recente"],
                },
            )
        )
    last_signal = machine.get("ultimo_sinal")
    # Ponto fechado (horario configurado na maquina) nao e' queda: sem alerta.
    if (
        not machine["status_online"]
        and not machine.get("ponto_fechado")
        and last_signal
        and now - last_signal >= OFFLINE_ALERT_AFTER
    ):
        minutes = int((now - last_signal).total_seconds() // 60)
        alerts.append(
            make_alert(
                machine,
                "offline",
                "critico",
                "Maquina offline",
                f"Sem sinal ha {minutes} minuto(s).",
                last_signal,
                {"offline_minutos": minutes},
            )
        )

    if machine["wifi_status"] == "ruim":
        alerts.append(
            make_alert(
                machine,
                "wifi_ruim",
                "aviso",
                "Wi-Fi ruim",
                f"Sinal em {machine.get('wifi_quality')}% ({machine.get('wifi_rssi')} dBm).",
                last_signal,
                {"wifi_quality": machine.get("wifi_quality"), "wifi_rssi": machine.get("wifi_rssi")},
            )
        )

    pulse = machine.get("ultimo_pulso")
    pulse_status = str((pulse or {}).get("status") or "").lower()
    if machine["pulse_alert"] and pulse:
        alerts.append(
            make_alert(
                machine,
                "pulso_ausente",
                "critico",
                "Pagamento com pulso ausente",
                f"Ultimo pulso registrado como {pulse_status}.",
                pulse.get("data"),
                {"pulse_status": pulse_status, "command_id": pulse.get("command_id")},
            )
        )

    if machine["firmware_alert"]:
        status = machine.get("firmware_update_status") or "pendente"
        severity = "critico" if status == "failed" else "aviso"
        alerts.append(
            make_alert(
                machine,
                "firmware",
                severity,
                "Firmware requer atencao",
                f"Versao atual {machine.get('firmware_version') or 'sem versao'}; alvo {machine.get('firmware_target_version') or 'nao definido'}; status {status}.",
                last_signal,
                {
                    "firmware_version": machine.get("firmware_version"),
                    "firmware_target_version": machine.get("firmware_target_version"),
                    "firmware_update_status": status,
                },
            )
        )

    payment = machine.get("ultimo_pagamento")
    if payment and payment.get("data") and now - payment["data"] >= NO_PAYMENT_ALERT_AFTER:
        days = int((now - payment["data"]).total_seconds() // 86400)
        alerts.append(
            make_alert(
                machine,
                "sem_pagamento_recente",
                "info",
                "Sem pagamento recente",
                f"Ultimo pagamento ha {days} dia(s).",
                payment["data"],
                {"dias": days, "valor": payment.get("valor")},
            )
        )

    if noise_count >= NOISE_ALERT_THRESHOLD:
        alerts.append(
            make_alert(
                machine,
                "ruido_contador",
                "aviso",
                "Ruido no contador",
                f"{noise_count} pulsos curtos/ignorados nas ultimas 24h.",
                now,
                {"eventos_24h": noise_count},
            )
        )

    if id_duplicado and now - id_duplicado["fim"] <= ID_DUPLICADO_ALERT_ATIVO_POR:
        machine_id = machine["id_hardware"]
        minutos = max(0, int((now - id_duplicado["fim"]).total_seconds() // 60))
        quando = "agora" if minutos == 0 else f"ha {minutos} min"
        alerts.append(
            make_alert(
                machine,
                "id_duplicado",
                "critico",
                f"ID duplicado: outra placa usando o ID {machine_id}",
                f"As duas placas se derrubam no servidor a cada poucos segundos ({id_duplicado['quedas']} quedas "
                f"em rajada, a ultima {quando}). Enquanto isso, mensagens desta maquina podem se perder. "
                f"Procure uma placa ligada configurada com o ID {machine_id} e troque o ID dela pelo portal.",
                id_duplicado["fim"],
                {
                    "quedas": id_duplicado["quedas"],
                    "inicio": id_duplicado["inicio"],
                    "fim": id_duplicado["fim"],
                },
            )
        )
    # Quedas da rajada de ID duplicado nao sao problema de roteador: sem isso,
    # o "Quedas frequentes" mandava olhar a rede do local (caso 1007).
    if id_duplicado:
        queda_count = max(0, queda_count - id_duplicado["quedas"])
    if queda_count >= QUEDA_ALERT_THRESHOLD:
        horas = int(QUEDA_ALERT_WINDOW.total_seconds() // 3600)
        alerts.append(
            make_alert(
                machine,
                "quedas_frequentes",
                "critico",
                "Quedas de conexao frequentes",
                f"{queda_count} quedas/reinicios nas ultimas {horas}h - normalmente e o roteador/rede do local, veja o Historico de quedas.",
                now,
                {"quedas": queda_count, "janela_horas": horas},
            )
        )

    return alerts


def build_sumup_pending_alerts(db: Session, machines: list[dict]) -> list[dict]:
    """Pagamentos SumUp feitos direto na maquininha (standalone) que o poller
    (sumup_poller.py) nao conseguiu casar com confianca a uma maquina - cliente
    tem mais de uma maquina na conta e o device_info da transacao nao bateu com
    nenhum reader conhecido. Fica visivel aqui ate um admin vincular manualmente
    (ver POST /pagamentos/sumup/pendencias/{id}/resolver)."""
    cliente_ids = {machine["cliente_id"] for machine in machines if machine.get("cliente_id")}
    if not cliente_ids:
        return []
    pendencias = (
        db.query(SumupTransacaoPendente)
        .filter(SumupTransacaoPendente.cliente_id.in_(cliente_ids), SumupTransacaoPendente.resolvido.is_(False))
        .all()
    )
    if not pendencias:
        return []

    machines_by_cliente: dict[int, list[dict]] = defaultdict(list)
    for machine in machines:
        if machine.get("cliente_id"):
            machines_by_cliente[machine["cliente_id"]].append(machine)

    alerts = []
    for pendencia in pendencias:
        candidatas = machines_by_cliente.get(pendencia.cliente_id, [])
        if not candidatas:
            continue
        representante = next((m for m in candidatas if m.get("banco_pagamento") == "sumup"), candidatas[0])
        alerts.append(
            {
                "id": f"sumup_pendente:{pendencia.id}",
                "tipo": "sumup_pendente",
                "severidade": "critico",
                "titulo": "Pagamento SumUp sem maquina identificada",
                "mensagem": (
                    f"Pagamento de R${pendencia.valor:.2f} recebido na conta SumUp, mas o cliente tem mais de "
                    "uma maquina vinculada e nao foi possivel identificar automaticamente qual delas recebeu."
                ),
                "detected_at": pendencia.created_at,
                "maquina": {
                    "id_hardware": representante["id_hardware"],
                    "nome": representante["nome"],
                    "cliente_nome": representante["cliente_nome"],
                    "localizacao": representante["localizacao"],
                },
                "extra": {
                    "pendencia_id": pendencia.id,
                    "valor": pendencia.valor,
                    "transaction_id": pendencia.transaction_id,
                    "maquinas_candidatas": [
                        {"id_hardware": m["id_hardware"], "nome": m["nome"]} for m in candidatas
                    ],
                },
            }
        )
    return alerts


def compute_active_alerts(db: Session, maquinas: list[Maquina], now: datetime | None = None) -> list[dict]:
    """Todos os alertas ativos das maquinas informadas, buscando os dados em lote.
    Usado tanto pelo painel de alertas quanto pelo notificador em background."""
    now = now or datetime.utcnow()
    machine_ids = [maquina.id_hardware for maquina in maquinas]
    machines = compute_all_machines_health(db, maquinas, now)
    ruido_por_maquina = noise_counts_by_machine(db, machine_ids, now - NOISE_ALERT_WINDOW)
    quedas_por_maquina = quedas_counts_by_machine(db, machine_ids, now - QUEDA_ALERT_WINDOW)
    # Mesma janela do "Quedas frequentes" (2h): cobre os 30 min do alerta de ID
    # duplicado e permite descontar as quedas da rajada daquele contador.
    id_duplicado_por_maquina = rajadas_id_duplicado_by_machine(db, machine_ids, now - QUEDA_ALERT_WINDOW)
    sem_credito_por_maquina = pagamentos_sem_credito_by_machine(db, machine_ids, now)
    alerts = []
    for machine in machines:
        alerts.extend(
            build_machine_alerts(
                machine,
                now,
                ruido_por_maquina.get(machine["id_hardware"], 0),
                quedas_por_maquina.get(machine["id_hardware"], 0),
                id_duplicado_por_maquina.get(machine["id_hardware"]),
                sem_credito_por_maquina.get(machine["id_hardware"]),
            )
        )
    alerts.extend(build_sumup_pending_alerts(db, machines))
    alerts.sort(key=lambda item: item.get("detected_at") or datetime.min, reverse=True)
    return alerts


def transacao_summary_by_machine(
    db: Session, machine_ids: list[str], start_dt: datetime, end_dt: datetime
) -> dict[str, dict]:
    """Para cada maquina: data do ultimo pagamento (IN), data da ultima saida (OUT)
    e quantidade de saidas no periodo - tudo numa unica query agrupada."""
    result = {
        machine_id: {"ultimo_pagamento_em": None, "ultima_saida_em": None, "quantidade_saidas": 0}
        for machine_id in machine_ids
    }
    if not machine_ids:
        return result

    rows = (
        db.query(
            Transacao.maquina_id,
            Transacao.tipo,
            func.max(Transacao.data_hora),
            func.count(Transacao.id),
        )
        .filter(
            Transacao.maquina_id.in_(machine_ids),
            Transacao.data_hora >= start_dt,
            Transacao.data_hora <= end_dt,
        )
        .group_by(Transacao.maquina_id, Transacao.tipo)
        .all()
    )
    for maquina_id, tipo, ultimo, count in rows:
        tipo_value = transacao_tipo_value(tipo)
        bucket = result[maquina_id]
        if tipo_value == "IN":
            bucket["ultimo_pagamento_em"] = ultimo
        elif tipo_value == "OUT":
            bucket["ultima_saida_em"] = ultimo
            bucket["quantidade_saidas"] = int(count or 0)
    return result


def latest_teste_at_by_machine(db: Session, machine_ids: list[str], start_dt: datetime, end_dt: datetime) -> dict:
    if not machine_ids:
        return {}
    rows = (
        db.query(HistoricoOperacao.maquina_id, func.max(HistoricoOperacao.created_at))
        .filter(
            HistoricoOperacao.maquina_id.in_(machine_ids),
            HistoricoOperacao.categoria == "TESTE",
            HistoricoOperacao.created_at >= start_dt,
            HistoricoOperacao.created_at <= end_dt,
        )
        .group_by(HistoricoOperacao.maquina_id)
        .all()
    )
    return dict(rows)


def daily_revenue_totals(db: Session, machine_ids: list[str], start_dt: datetime, end_dt: datetime) -> dict:
    """Faturamento real por dia, buscando cada fonte de dado uma unica vez para
    todo o periodo (em vez de uma consulta por dia)."""
    totals: dict = defaultdict(float)
    if not machine_ids:
        return totals

    vendas_rows = (
        db.query(VendaPagamento.created_at, VendaPagamento.valor_liquido)
        .filter(
            VendaPagamento.maquina_id.in_(machine_ids),
            VendaPagamento.created_at >= start_dt,
            VendaPagamento.created_at <= end_dt,
            VendaPagamento.conta_faturamento.is_(True),
        )
        .all()
    )
    for created_at, valor_liquido in vendas_rows:
        totals[created_at.date()] += float(valor_liquido or 0.0)

    historicos_com_venda = db.query(VendaPagamento.historico_id).filter(VendaPagamento.historico_id.isnot(None))
    digital_legado_rows = (
        real_payment_history_query(db, machine_ids, start_dt, end_dt)
        .filter(~HistoricoOperacao.id.in_(historicos_com_venda))
        .with_entities(HistoricoOperacao.created_at, HistoricoOperacao.valor)
        .all()
    )
    for created_at, valor in digital_legado_rows:
        totals[created_at.date()] += float(valor or 0.0)

    transacoes_com_venda = db.query(VendaPagamento.transacao_id).filter(VendaPagamento.transacao_id.isnot(None))
    fisico_legado_rows = (
        db.query(Transacao.data_hora, Transacao.valor)
        .filter(
            Transacao.maquina_id.in_(machine_ids),
            transacao_tipo_in_filter(),
            transacao_metodo_fisico_filter(),
            Transacao.data_hora >= start_dt,
            Transacao.data_hora <= end_dt,
            ~Transacao.id.in_(transacoes_com_venda),
        )
        .all()
    )
    for data_hora, valor in fisico_legado_rows:
        totals[data_hora.date()] += float(valor or 0.0)

    return totals


# 150s (2,5x o heartbeat de 60s do firmware) - antes era 90s pro heartbeat
# antigo de 10s. Precisa ficar bem acima do intervalo de heartbeat, senao
# variacao normal de rede/latencia faz maquina saudavel "piscar" como offline.
ONLINE_SIGNAL_WINDOW = timedelta(seconds=150)
TERMINAL_PAYMENT_ONLINE_WINDOW = timedelta(minutes=5)
PULSE_CONFIRMED_STATUSES = {
    "pulso_confirmado",
    "pulsos_confirmados",
    "pulso_enviado",
    "pulso_unitario",
    "liberado",
    "fisico",
}
PULSE_ABSENT_STATUSES = {
    "falha",
    "falha_timeout",
    "falha_sem_confirmacao",
    "falha_publicacao",
    "falha_cmd_ignorado",
    "falha_bloqueado",
    "falha_dispositivo_offline",
    "pulso_sem_retorno",
    "falha_fila_expirada",
}
# Pagamento que ainda nao teve nem confirmacao nem falha da maquina. Depois de
# PAGAMENTO_SEM_CREDITO_APOS nesse estado, algo deu errado no caminho (fila
# travada, placa sem resposta final) - caso real 1011 (08-10/10/2026): 18
# pagamentos ficaram "pendente" por 3 dias sem nenhum alerta, porque o
# "pulso ausente" so olha falhas e so do ultimo pagamento de cada maquina.
PAYMENT_PENDING_PULSE_STATUSES = {
    "pendente",
    "comando_enviado",
    "cmd_recebido",
    "cmd_duplicado",
    "pulso_iniciado",
}
PAGAMENTO_SEM_CREDITO_APOS = timedelta(minutes=2)
PAGAMENTO_SEM_CREDITO_JANELA = timedelta(days=7)


def _normalize_filter(value: str | None, default: str = "todos") -> str:
    return (value or default).strip().lower()


def _payment_method_conditions(forma: str):
    if forma == "todos":
        return []
    if forma == "pix":
        patterns = ["%pix%"]
    elif forma == "cartao":
        patterns = [
            "%card%",
            "%cartao%",
            "%credito%",
            "%credit%",
            "%debito%",
            "%debit%",
            "%visa%",
            "%master%",
            "%elo%",
            "%amex%",
            "%hiper%",
        ]
    elif forma == "credito":
        patterns = ["%credit%", "%credito%"]
    elif forma == "debito":
        patterns = ["%debit%", "%debito%"]
    else:
        return []
    fields = [
        HistoricoOperacao.payment_type,
        HistoricoOperacao.card_brand,
        HistoricoOperacao.bank_name,
        HistoricoOperacao.provider,
    ]
    return [field.ilike(pattern) for field in fields for pattern in patterns]


def _apply_history_sale_filters(query, origem: str, forma: str, pulso: str, busca: str):
    if origem == "fisico":
        return query.filter(HistoricoOperacao.id.is_(None))
    if origem == "app_agarra":
        query = query.filter(
            or_(
                HistoricoOperacao.provider == "agarramais_app",
                HistoricoOperacao.payment_type == "pagamento_app_agarra",
                HistoricoOperacao.descricao.ilike("%aplicativo Agarra%"),
            )
        )

    if pulso == "confirmados":
        query = query.filter(
            or_(
                HistoricoOperacao.pulse_status.is_(None),
                HistoricoOperacao.pulse_status.in_(PULSE_CONFIRMED_STATUSES),
            )
        )
    elif pulso == "ausentes":
        query = query.filter(
            or_(
                HistoricoOperacao.pulse_status.in_(PULSE_ABSENT_STATUSES),
                HistoricoOperacao.pulse_status.ilike("falha%"),
            )
        )

    method_conditions = _payment_method_conditions(forma)
    if method_conditions:
        query = query.filter(or_(*method_conditions))

    if busca:
        search = f"%{busca}%"
        query = query.filter(
            or_(
                HistoricoOperacao.descricao.ilike(search),
                HistoricoOperacao.provider_payment_id.ilike(search),
                HistoricoOperacao.payment_type.ilike(search),
                HistoricoOperacao.card_brand.ilike(search),
                HistoricoOperacao.bank_name.ilike(search),
                HistoricoOperacao.provider.ilike(search),
                HistoricoOperacao.pulse_status.ilike(search),
            )
        )
    return query


def _should_include_tests(registro: str, origem: str, forma: str, pulso: str, busca: str) -> bool:
    if registro == "reais":
        return False
    if origem != "todos" or forma != "todos" or pulso != "todos":
        return False
    return True


def _should_include_physical_sales(registro: str, origem: str, forma: str, pulso: str, busca: str) -> bool:
    if registro == "testes" or origem in {"digital", "app_agarra"} or forma != "todos" or pulso == "ausentes":
        return False
    if busca and not any(term in busca for term in ["fisico", "físico", "pagamento", "maquina", "máquina"]):
        return False
    return True


def recent_terminal_payment_status(db: Session, machine_id: str) -> dict:
    terminal_payment = (
        db.query(HistoricoOperacao)
        .filter(
            HistoricoOperacao.maquina_id == machine_id,
            HistoricoOperacao.categoria == "PAGAMENTO",
            HistoricoOperacao.descricao.ilike("%terminal_id=%"),
        )
        .order_by(HistoricoOperacao.created_at.desc())
        .first()
    )
    if not terminal_payment:
        return {"online": False, "terminal_id": None, "last_payment_at": None}

    match = re.search(
        r"terminal_id=([^,\)\s]+)",
        terminal_payment.descricao or "",
        flags=re.IGNORECASE,
    )
    terminal_id = match.group(1) if match else None
    # Pagamentos sem maquininha fisica (ex.: Pix via QR code) tem essa
    # descricao gravada com "terminal_id=n/a" (placeholder, nao um ID de
    # verdade) - nao pode aparecer como se fosse o ID da maquininha.
    if terminal_id and terminal_id.strip().lower() in {"n/a", "na", "null", "none", "undefined", "-"}:
        terminal_id = None
    is_recent = bool(
        terminal_payment.created_at
        and datetime.utcnow() - terminal_payment.created_at < TERMINAL_PAYMENT_ONLINE_WINDOW
    )
    return {
        "online": is_recent,
        "terminal_id": terminal_id,
        "last_payment_at": terminal_payment.created_at,
    }


def status_operacional(status_online: bool, ultima_atividade_em: datetime | None, ponto_fechado: bool = False) -> str:
    if not status_online:
        return "fechado" if ponto_fechado else "offline"
    if ultima_atividade_em is None:
        return "atencao"
    return "operando"


def _ultimo_fechamento_fim_por_maquina(db: Session, machine_ids: list[str]) -> dict[str, datetime]:
    """Data/hora do fim do fechamento mais recente de cada maquina (se houver
    algum). Usado para "zerar" os totais mostrados apos um fechamento: o
    periodo filtrado (dia/mes/intervalo) continua sendo respeitado, mas se um
    fechamento aconteceu dentro dele, os totais passam a contar so a partir
    dali - igual um fechamento de caixa de verdade. Os registros em si
    continuam no historico (so ficam marcados como ja fechados)."""
    if not machine_ids:
        return {}
    rows = (
        db.query(FechamentoMaquina.maquina_id, func.max(FechamentoMaquina.periodo_fim))
        .filter(FechamentoMaquina.maquina_id.in_(machine_ids))
        .group_by(FechamentoMaquina.maquina_id)
        .all()
    )
    return dict(rows)


def count_saidas_fechamento_aware(
    db: Session, machine_ids: list[str], start_dt: datetime, end_dt: datetime
) -> int:
    """Conta saidas (premios/pelucia entregue) no periodo, descontando o que
    ja entrou num fechamento - mesmo clamp de "inicio efetivo por maquina" ja
    usado pro faturamento e pros testes, so que aqui pra saida fisica
    (Transacao tipo=out_flux)."""
    if not machine_ids:
        return 0
    ultimos_fechamentos = _ultimo_fechamento_fim_por_maquina(db, machine_ids)
    saidas_rows = (
        db.query(Transacao.maquina_id, Transacao.data_hora)
        .filter(
            Transacao.maquina_id.in_(machine_ids),
            transacao_tipo_out_filter(),
            Transacao.data_hora >= start_dt,
            Transacao.data_hora <= end_dt,
        )
        .all()
    )
    total = 0
    for maquina_id, data_hora in saidas_rows:
        fim = ultimos_fechamentos.get(maquina_id)
        effective_start = max(start_dt, fim) if fim else start_dt
        if data_hora >= effective_start:
            total += 1
    return total


def count_saidas_by_machine_fechamento_aware(
    db: Session, machine_ids: list[str], start_dt: datetime, end_dt: datetime
) -> dict[str, int]:
    """Mesma contagem de count_saidas_fechamento_aware, separada por maquina
    (uma query so) - usada no ticket medio = faturamento / premios entregues."""
    resultado = {machine_id: 0 for machine_id in machine_ids}
    if not machine_ids:
        return resultado
    ultimos_fechamentos = _ultimo_fechamento_fim_por_maquina(db, machine_ids)
    saidas_rows = (
        db.query(Transacao.maquina_id, Transacao.data_hora)
        .filter(
            Transacao.maquina_id.in_(machine_ids),
            transacao_tipo_out_filter(),
            Transacao.data_hora >= start_dt,
            Transacao.data_hora <= end_dt,
        )
        .all()
    )
    for maquina_id, data_hora in saidas_rows:
        fim = ultimos_fechamentos.get(maquina_id)
        effective_start = max(start_dt, fim) if fim else start_dt
        if data_hora >= effective_start and maquina_id in resultado:
            resultado[maquina_id] += 1
    return resultado


def ticket_medio_por_premio(faturamento: float, premios: int) -> float:
    """Ticket medio = faturamento / premios entregues (quanto entra por
    premio que sai). Sem saida no periodo, fica 0."""
    return float(faturamento) / premios if premios else 0.0


def serialize_machine_summary(
    db: Session,
    maquina: Maquina,
    periodo: str = "mes",
    data_inicio: str = None,
    data_fim: str = None,
):
    agora = datetime.utcnow()
    status_online = bool(maquina.ultimo_sinal and (agora - maquina.ultimo_sinal) < ONLINE_SIGNAL_WINDOW)
    ponto_fechado = maquina_fechada(maquina, status_online, agora)
    start_dt, end_dt = resolve_date_window(periodo, data_inicio, data_fim)
    ultimo_fechamento_fim = _ultimo_fechamento_fim_por_maquina(db, [maquina.id_hardware]).get(maquina.id_hardware)
    effective_start_dt = max(start_dt, ultimo_fechamento_fim) if ultimo_fechamento_fim else start_dt
    breakdown = real_revenue_breakdown(db, [maquina.id_hardware], effective_start_dt, end_dt)
    faturamento = float(breakdown["total"])
    ultimo_pagamento_em = (
        db.query(func.max(Transacao.data_hora))
        .filter(
            Transacao.maquina_id == maquina.id_hardware,
            transacao_tipo_in_filter(),
            Transacao.data_hora >= start_dt,
            Transacao.data_hora <= end_dt,
        )
        .scalar()
    )
    ultima_saida_em = (
        db.query(func.max(Transacao.data_hora))
        .filter(
            Transacao.maquina_id == maquina.id_hardware,
            transacao_tipo_out_filter(),
            Transacao.data_hora >= start_dt,
            Transacao.data_hora <= end_dt,
        )
        .scalar()
    )
    quantidade_saidas = (
        db.query(func.count(Transacao.id))
        .filter(
            Transacao.maquina_id == maquina.id_hardware,
            transacao_tipo_out_filter(),
            Transacao.data_hora >= effective_start_dt,
            Transacao.data_hora <= end_dt,
        )
        .scalar()
        or 0
    )
    ultimo_teste_em = (
        db.query(func.max(HistoricoOperacao.created_at))
        .filter(
            HistoricoOperacao.maquina_id == maquina.id_hardware,
            HistoricoOperacao.categoria == "TESTE",
            HistoricoOperacao.created_at >= start_dt,
            HistoricoOperacao.created_at <= end_dt,
        )
        .scalar()
    )
    ultima_atividade_em = max(
        [item for item in [ultimo_pagamento_em, ultima_saida_em, ultimo_teste_em] if item is not None],
        default=None,
    )
    firmware_update_status = maquina.firmware_update_status
    update_started_at = maquina.firmware_update_started_at or maquina.firmware_update_requested_at
    if (
        firmware_update_status in OTA_ACTIVE_STATUSES
        and update_started_at
        and agora - update_started_at > OTA_TIMEOUT
    ):
        firmware_update_status = "failed"
        maquina.firmware_update_status = "failed"
        maquina.firmware_update_finished_at = agora
        db.commit()

    return {
        "id_hardware": maquina.id_hardware,
        "cliente_id": maquina.cliente_id,
        "cliente_nome": maquina.dono.nome_empresa if getattr(maquina, "dono", None) else None,
        "nome": maquina.nome_local,
        "localizacao": maquina.localizacao,
        "banco_pagamento": maquina.banco_pagamento or "mercado_pago",
        "sumup_reader_id": maquina.sumup_reader_id,
        "sumup_device_code": maquina.sumup_device_code,
        "sumup_usuario": maquina.sumup_usuario,
        "stone_serial_number": maquina.stone_serial_number,
        "mp_store_id": maquina.mp_store_id,
        "mp_store_external_id": maquina.mp_store_external_id,
        "mp_pos_id": maquina.mp_pos_id,
        "mp_pos_external_id": maquina.mp_pos_external_id,
        "mp_qr_image": maquina.mp_qr_image,
        "firmware_version": maquina.firmware_version,
        "firmware_target_version": maquina.firmware_target_version,
        "firmware_updated_at": maquina.firmware_updated_at,
        "firmware_update_status": firmware_update_status,
        "firmware_update_command_id": maquina.firmware_update_command_id,
        "firmware_update_url": maquina.firmware_update_url,
        "firmware_update_requested_at": maquina.firmware_update_requested_at,
        "firmware_update_started_at": maquina.firmware_update_started_at,
        "firmware_update_finished_at": maquina.firmware_update_finished_at,
        "ultimo_sinal": maquina.ultimo_sinal,
        "wifi_rssi": maquina.wifi_rssi,
        "wifi_quality": maquina.wifi_quality,
        "ip_local": maquina.ip_local,
        "latitude": maquina.latitude,
        "longitude": maquina.longitude,
        "maquina_ficha": bool(maquina.maquina_ficha),
        "valor_ficha": maquina.valor_ficha,
        **campos_vending(maquina),
        "localizacao_origem": maquina.localizacao_origem,
        "localizacao_atualizada_em": maquina.localizacao_atualizada_em,
        "wifi_ssid": maquina.wifi_ssid,
        "ultimo_pagamento_em": ultimo_pagamento_em,
        "ultimo_teste_em": ultimo_teste_em,
        "ultima_saida_em": ultima_saida_em,
        "ultima_atividade_em": ultima_atividade_em,
        "status_online": status_online,
        "status_operacional": status_operacional(status_online, ultima_atividade_em, ponto_fechado),
        "ponto_fechado": ponto_fechado,
        "faturamento": float(faturamento),
        "faturamento_fisico": float(breakdown["fisico"]),
        "fisico_quantidade": int(breakdown["fisico_quantidade"]),
        "quantidade_saidas": int(quantidade_saidas),
        "ignorar_saida_pos_credito": bool(maquina.ignorar_saida_pos_credito),
        "wifi_hard_reset_ms": maquina.wifi_hard_reset_ms,
        "wifi_full_restart_ms": maquina.wifi_full_restart_ms,
        "pulse_coin": maquina.pulse_coin,
        "pulse_out": maquina.pulse_out,
        "pulse_credit": maquina.pulse_credit,
        "pulse_value": maquina.pulse_value,
        "pulse_quantity": maquina.pulse_quantity,
        "pulse_gap_ms": maquina.pulse_gap_ms,
        "coin_debounce_us": maquina.coin_debounce_us,
    }


def serialize_machines_summary_batch(
    db: Session,
    maquinas: list[Maquina],
    periodo: str = "mes",
    data_inicio: str = None,
    data_fim: str = None,
) -> list[dict]:
    """Mesmo resultado de chamar serialize_machine_summary maquina por maquina, mas
    buscando os dados de todas de uma vez (poucas queries agregadas) - usado pela
    listagem principal de maquinas, que e a mais consultada do sistema."""
    agora = datetime.utcnow()
    start_dt, end_dt = resolve_date_window(periodo, data_inicio, data_fim)
    machine_ids = [maquina.id_hardware for maquina in maquinas]

    faturamento_por_maquina = compute_financial_summary_by_machine(db, machine_ids, start_dt, end_dt)
    transacoes_por_maquina = transacao_summary_by_machine(db, machine_ids, start_dt, end_dt)
    testes_por_maquina = latest_teste_at_by_machine(db, machine_ids, start_dt, end_dt)

    # Maquinas que tiveram um fechamento dentro do periodo filtrado: os
    # totais (faturamento, quantidade de saidas) passam a contar so a partir
    # do fim desse fechamento, nao do inicio do periodo. So refaz a consulta
    # para essas (geralmente poucas), nao para a listagem toda.
    ultimos_fechamentos = _ultimo_fechamento_fim_por_maquina(db, machine_ids)
    maquinas_com_fechamento_no_periodo = {
        maquina_id: fim
        for maquina_id, fim in ultimos_fechamentos.items()
        if fim and fim > start_dt
    }
    for maquina_id, fim in maquinas_com_fechamento_no_periodo.items():
        effective_start = max(start_dt, fim)
        faturamento_ajustado = compute_financial_summary_by_machine(db, [maquina_id], effective_start, end_dt)
        if maquina_id in faturamento_ajustado:
            faturamento_por_maquina[maquina_id] = faturamento_ajustado[maquina_id]
        transacoes_ajustadas = transacao_summary_by_machine(db, [maquina_id], effective_start, end_dt)
        if maquina_id in transacoes_ajustadas:
            transacoes_por_maquina.setdefault(
                maquina_id, {"ultimo_pagamento_em": None, "ultima_saida_em": None, "quantidade_saidas": 0}
            )["quantidade_saidas"] = transacoes_ajustadas[maquina_id]["quantidade_saidas"]

    houve_commit_pendente = False
    resultado = []
    for maquina in maquinas:
        status_online = bool(maquina.ultimo_sinal and (agora - maquina.ultimo_sinal) < ONLINE_SIGNAL_WINDOW)
        ponto_fechado = maquina_fechada(maquina, status_online, agora)
        transacoes = transacoes_por_maquina.get(
            maquina.id_hardware, {"ultimo_pagamento_em": None, "ultima_saida_em": None, "quantidade_saidas": 0}
        )
        ultimo_pagamento_em = transacoes["ultimo_pagamento_em"]
        ultima_saida_em = transacoes["ultima_saida_em"]
        quantidade_saidas = transacoes["quantidade_saidas"]
        ultimo_teste_em = testes_por_maquina.get(maquina.id_hardware)
        ultima_atividade_em = max(
            [item for item in [ultimo_pagamento_em, ultima_saida_em, ultimo_teste_em] if item is not None],
            default=None,
        )

        firmware_update_status = maquina.firmware_update_status
        update_started_at = maquina.firmware_update_started_at or maquina.firmware_update_requested_at
        if (
            firmware_update_status in OTA_ACTIVE_STATUSES
            and update_started_at
            and agora - update_started_at > OTA_TIMEOUT
        ):
            firmware_update_status = "failed"
            maquina.firmware_update_status = "failed"
            maquina.firmware_update_finished_at = agora
            houve_commit_pendente = True

        resumo_financeiro = faturamento_por_maquina.get(maquina.id_hardware, {})
        faturamento = resumo_financeiro.get("faturamento_total", 0.0)

        resultado.append(
            {
                "id_hardware": maquina.id_hardware,
                "cliente_id": maquina.cliente_id,
                "cliente_nome": maquina.dono.nome_empresa if getattr(maquina, "dono", None) else None,
                "nome": maquina.nome_local,
                "localizacao": maquina.localizacao,
                "banco_pagamento": maquina.banco_pagamento or "mercado_pago",
                "sumup_reader_id": maquina.sumup_reader_id,
                "sumup_device_code": maquina.sumup_device_code,
                "sumup_usuario": maquina.sumup_usuario,
                "stone_serial_number": maquina.stone_serial_number,
                "mp_store_id": maquina.mp_store_id,
                "mp_store_external_id": maquina.mp_store_external_id,
                "mp_pos_id": maquina.mp_pos_id,
                "mp_pos_external_id": maquina.mp_pos_external_id,
                "mp_qr_image": maquina.mp_qr_image,
                "firmware_version": maquina.firmware_version,
                "firmware_target_version": maquina.firmware_target_version,
                "firmware_updated_at": maquina.firmware_updated_at,
                "firmware_update_status": firmware_update_status,
                "firmware_update_command_id": maquina.firmware_update_command_id,
                "firmware_update_url": maquina.firmware_update_url,
                "firmware_update_requested_at": maquina.firmware_update_requested_at,
                "firmware_update_started_at": maquina.firmware_update_started_at,
                "firmware_update_finished_at": maquina.firmware_update_finished_at,
                "ultimo_sinal": maquina.ultimo_sinal,
                "wifi_rssi": maquina.wifi_rssi,
                "wifi_quality": maquina.wifi_quality,
                "ip_local": maquina.ip_local,
                "latitude": maquina.latitude,
                "longitude": maquina.longitude,
                "maquina_ficha": bool(maquina.maquina_ficha),
                "valor_ficha": maquina.valor_ficha,
                **campos_vending(maquina),
                "localizacao_origem": maquina.localizacao_origem,
                "localizacao_atualizada_em": maquina.localizacao_atualizada_em,
                "wifi_ssid": maquina.wifi_ssid,
                "ultimo_pagamento_em": ultimo_pagamento_em,
                "ultimo_teste_em": ultimo_teste_em,
                "ultima_saida_em": ultima_saida_em,
                "ultima_atividade_em": ultima_atividade_em,
                "status_online": status_online,
                "status_operacional": status_operacional(status_online, ultima_atividade_em, ponto_fechado),
                "ponto_fechado": ponto_fechado,
                "faturamento": float(faturamento),
                "faturamento_fisico": float(resumo_financeiro.get("faturamento_fisico", 0.0)),
                "fisico_quantidade": int(resumo_financeiro.get("fisico_quantidade", 0)),
                "quantidade_saidas": int(quantidade_saidas),
                "ignorar_saida_pos_credito": bool(maquina.ignorar_saida_pos_credito),
                "wifi_hard_reset_ms": maquina.wifi_hard_reset_ms,
                "wifi_full_restart_ms": maquina.wifi_full_restart_ms,
                "pulse_coin": maquina.pulse_coin,
                "pulse_out": maquina.pulse_out,
                "pulse_credit": maquina.pulse_credit,
                "pulse_value": maquina.pulse_value,
                "pulse_quantity": maquina.pulse_quantity,
                "pulse_gap_ms": maquina.pulse_gap_ms,
                "coin_debounce_us": maquina.coin_debounce_us,
            }
        )

    if houve_commit_pendente:
        db.commit()

    return resultado


def build_machine_history_payload(
    db: Session,
    maquina: Maquina,
    periodo: str = "mes",
    data_inicio: str = None,
    data_fim: str = None,
    registro: str = "todos",
    origem: str = "todos",
    forma: str = "todos",
    pulso: str = "todos",
    busca: str = "",
):
    machine_id = maquina.id_hardware
    registro_filter = _normalize_filter(registro)
    origem_filter = _normalize_filter(origem)
    forma_filter = _normalize_filter(forma)
    pulso_filter = _normalize_filter(pulso)
    busca_filter = (busca or "").strip().lower()
    transacoes_query = db.query(Transacao).filter(Transacao.maquina_id == machine_id)
    transacoes_query = apply_transacao_periodo(
        transacoes_query,
        periodo=periodo,
        data_inicio=data_inicio,
        data_fim=data_fim,
    )

    pagamentos = transacoes_query.filter(transacao_tipo_in_filter()).order_by(Transacao.data_hora.desc()).all()
    saidas = transacoes_query.filter(transacao_tipo_out_filter()).order_by(Transacao.data_hora.desc()).all()

    start_dt, end_dt = resolve_date_window(periodo, data_inicio, data_fim)
    ultimo_fechamento_fim = _ultimo_fechamento_fim_por_maquina(db, [machine_id]).get(machine_id)
    effective_start_dt = max(start_dt, ultimo_fechamento_fim) if ultimo_fechamento_fim else start_dt
    testes_query = db.query(HistoricoOperacao).filter(
        HistoricoOperacao.maquina_id == machine_id,
        HistoricoOperacao.categoria == "TESTE",
        HistoricoOperacao.created_at >= start_dt,
        HistoricoOperacao.created_at <= end_dt,
    )
    if busca_filter and "teste" not in busca_filter:
        testes_query = testes_query.filter(HistoricoOperacao.descricao.ilike(f"%{busca_filter}%"))
    testes = (
        db.query(HistoricoOperacao)
        .filter(
            HistoricoOperacao.maquina_id == machine_id,
            HistoricoOperacao.categoria == "TESTE",
            HistoricoOperacao.created_at >= start_dt,
            HistoricoOperacao.created_at <= end_dt,
        )
        .order_by(HistoricoOperacao.created_at.desc())
        .all()
    )
    testes_vendas = (
        testes_query.order_by(HistoricoOperacao.created_at.desc()).all()
        if _should_include_tests(registro_filter, origem_filter, forma_filter, pulso_filter, busca_filter)
        else []
    )
    pagamentos_historico_query = (
        db.query(HistoricoOperacao)
        .filter(
            HistoricoOperacao.maquina_id == machine_id,
            HistoricoOperacao.categoria == "PAGAMENTO",
            HistoricoOperacao.created_at >= start_dt,
            HistoricoOperacao.created_at <= end_dt,
        )
    )
    pagamentos_historico = (
        _apply_history_sale_filters(
            pagamentos_historico_query,
            origem_filter,
            forma_filter,
            pulso_filter,
            busca_filter,
        )
        .order_by(HistoricoOperacao.created_at.desc())
        .all()
        if registro_filter != "testes"
        else []
    )

    resumo_faturamento = real_revenue_breakdown(db, [machine_id], effective_start_dt, end_dt)
    total_pagamentos = resumo_faturamento["total"]
    total_digital = resumo_faturamento["digital"]
    total_fisico = resumo_faturamento["fisico"]
    total_devolvido = resumo_faturamento["devolvido"]
    quantidade_pagamentos_reais = resumo_faturamento["count"]
    # So maquina de ficha: fichas que entraram (cada entrada fisica = 1 ficha).
    quantidade_fichas = int(resumo_faturamento["fisico_quantidade"]) if maquina.maquina_ficha else None
    ultimo_pagamento = pagamentos[0] if pagamentos else None
    ultimo_teste = testes[0] if testes else None
    ultima_saida = saidas[0] if saidas else None
    saidas_pos_fechamento = [item for item in saidas if item.data_hora >= effective_start_dt]
    testes_pos_fechamento = [item for item in testes if item.created_at >= effective_start_dt]

    totais_por_dia = {}
    for pagamento in pagamentos:
        if pagamento.data_hora < effective_start_dt:
            continue
        dia = pagamento.data_hora.strftime("%d/%m/%Y")
        totais_por_dia[dia] = totais_por_dia.get(dia, 0.0) + float(pagamento.valor or 0)

    fechamentos = (
        db.query(FechamentoMaquina)
        .filter(FechamentoMaquina.maquina_id == machine_id)
        .order_by(FechamentoMaquina.created_at.desc())
        .limit(20)
        .all()
    )
    auditoria = (
        db.query(AuditoriaOperacao)
        .filter(AuditoriaOperacao.maquina_id == machine_id)
        .order_by(AuditoriaOperacao.created_at.desc())
        .limit(20)
        .all()
    )
    observacoes = (
        db.query(HistoricoOperacao)
        .filter(HistoricoOperacao.maquina_id == machine_id, HistoricoOperacao.categoria == "MANUTENCAO")
        .order_by(HistoricoOperacao.created_at.desc())
        .limit(20)
        .all()
    )
    eventos_dispositivo = (
        db.query(HistoricoOperacao)
        .filter(HistoricoOperacao.maquina_id == machine_id, HistoricoOperacao.categoria == "DISPOSITIVO")
        .order_by(HistoricoOperacao.created_at.desc())
        .limit(30)
        .all()
    )

    timeline = []
    for transacao in pagamentos:
        timeline.append(
            {
                "id": f"pagamento-{transacao.id}",
                "tipo": "pagamento",
                "titulo": "Pagamento registrado",
                "descricao": f"{transacao.metodo.value if hasattr(transacao.metodo, 'value') else str(transacao.metodo)} - R$ {float(transacao.valor):.2f}",
                "created_at": transacao.data_hora,
            }
        )
    for transacao in saidas:
        timeline.append(
            {
                "id": f"saida-{transacao.id}",
                "tipo": "saida",
                "titulo": "Saida registrada",
                "descricao": f"{transacao.metodo.value if hasattr(transacao.metodo, 'value') else str(transacao.metodo)} - R$ {float(transacao.valor):.2f}",
                "created_at": transacao.data_hora,
            }
        )
    for teste in testes:
        timeline.append(
            {
                "id": f"teste-{teste.id}",
                "tipo": "teste",
                "titulo": "Teste enviado",
                "descricao": teste.descricao,
                "created_at": teste.created_at,
            }
        )
    for observacao in observacoes:
        timeline.append(
            {
                "id": f"observacao-{observacao.id}",
                "tipo": "observacao",
                "titulo": "Observacao de manutencao",
                "descricao": observacao.descricao,
                "created_at": observacao.created_at,
            }
        )
    for fechamento in fechamentos:
        timeline.append(
            {
                "id": f"fechamento-{fechamento.id}",
                "tipo": "fechamento",
                "titulo": "Fechamento salvo",
                "descricao": f"Total R$ {float(fechamento.total_pagamentos):.2f}",
                "created_at": fechamento.created_at,
            }
        )
    timeline.sort(key=lambda item: item["created_at"], reverse=True)

    vendas = []
    for item in pagamentos_historico:
        provider_payment_id = item.provider_payment_id
        if not provider_payment_id:
            match = re.search(r"(?:payment_id|mp_order_id)=([^,\)\s]+)", item.descricao or "")
            provider_payment_id = match.group(1) if match else None
        pulse_status = item.pulse_status or "liberado"
        vendas.append(
            {
                "id": item.id,
                "kind": "pagamento",
                "is_test": False,
                "data": item.created_at,
                "valor": float(item.valor or 0),
                "taxa": None,
                "total": float(item.valor or 0),
                "ponto": maquina.nome_local,
                "provider": item.provider or (maquina.banco_pagamento or "mercado_pago"),
                "payment_type": item.payment_type or "digital",
                "card_brand": item.card_brand,
                "card_last_four": item.card_last_four,
                "bank_name": item.bank_name,
                "provider_payment_id": provider_payment_id,
                "pulse_status": pulse_status,
                "command_id": item.command_id,
                "situacao": "Extornado" if item.refunded_at else "Venda Aprovada",
                "refunded_at": item.refunded_at,
                "can_refund": should_allow_refund(
                    pulse_status,
                    item.refunded_at,
                    provider_payment_id,
                    item.provider,
                ) or _confrapag_pode_estornar(item, provider_payment_id),
                "descricao": item.descricao,
            }
        )
    if _should_include_physical_sales(registro_filter, origem_filter, forma_filter, pulso_filter, busca_filter):
        grouped_physical_payments = []
        current_physical_group = None
        for transacao in sorted(pagamentos, key=lambda item: item.data_hora):
            metodo = transacao.metodo.value if hasattr(transacao.metodo, "value") else str(transacao.metodo)
            if str(metodo).upper() != "FISICO":
                continue
            payment_at = transacao.data_hora.replace(microsecond=0)
            if (
                current_physical_group is None
                or str(current_physical_group["metodo"]).lower() != str(metodo).lower()
                or payment_at - current_physical_group["last_at"] > PHYSICAL_PAYMENT_GROUP_WINDOW
            ):
                current_physical_group = {
                    "ids": [],
                    "data": payment_at,
                    "last_at": payment_at,
                    "valor": 0.0,
                    "count": 0,
                    "metodo": metodo,
                }
                grouped_physical_payments.append(current_physical_group)
            current_physical_group["ids"].append(transacao.id)
            current_physical_group["last_at"] = payment_at
            current_physical_group["valor"] += float(transacao.valor or 0)
            current_physical_group["count"] += 1

        for group in grouped_physical_payments:
            pulse_count = int(group["count"] or 0)
            valor = float(group["valor"] or 0)
            vendas.append(
                {
                    "id": f"fisico-{'-'.join(str(item_id) for item_id in group['ids'])}",
                    "kind": "pagamento_fisico",
                    "is_test": False,
                    "data": group["data"],
                    "valor": valor,
                    "taxa": None,
                    "total": valor,
                    "ponto": maquina.nome_local,
                    "provider": "fisico",
                    "payment_type": "FISICO",
                    "card_brand": None,
                    "bank_name": None,
                    "provider_payment_id": None,
                    "pulse_status": "fisico",
                    "command_id": None,
                    "situacao": "Pagamento fisico",
                    "refunded_at": None,
                    "can_refund": False,
                    "pulse_count": pulse_count,
                    # Maquina de ficha: cada entrada fisica e' uma ficha.
                    "fichas": pulse_count if maquina.maquina_ficha else None,
                    "descricao": (
                        f"Pagamento fisico registrado pela maquina ({pulse_count} pulsos)"
                        if pulse_count > 1
                        else "Pagamento fisico registrado pela maquina"
                    ),
                }
            )
    for item in testes_vendas:
        vendas.append(
            {
                "id": item.id,
                "kind": "teste",
                "is_test": True,
                "data": item.created_at,
                "valor": float(item.valor or 0),
                "taxa": None,
                "total": float(item.valor or 0),
                "ponto": maquina.nome_local,
                "provider": "teste",
                "payment_type": "TESTE",
                "card_brand": None,
                "bank_name": None,
                "provider_payment_id": None,
                "pulse_status": item.pulse_status or "teste",
                "command_id": item.command_id,
                "situacao": "TESTE",
                "refunded_at": None,
                "can_refund": False,
                "descricao": item.descricao,
            }
        )
    # Cada saida fisica (sensor OUT, pelucia entregue) vira uma linha propria
    # na lista de vendas, igual um pagamento - so que representando a entrega,
    # nao a cobranca. Aparece no lugar certo da linha do tempo (ordenado por
    # data com o resto) em vez de ficar escondida dentro da linha do pagamento.
    # Sempre mostra, independente do filtro de forma/origem (isso e' sobre
    # metodo de pagamento, nao tem nada a ver com a saida fisica).
    #
    # Agrupa saidas muito proximas (mesma janela usada pra agrupar pulsos de
    # pagamento fisico) numa linha so' - uma maquina com varios pulsos de
    # credito pode acionar o sensor OUT varias vezes em poucos segundos
    # (entrega real pulso a pulso, ou ruido eletrico do driver quando o filtro
    # ignorar_saida_pos_credito nao pegou por algum motivo) - mostrar 10
    # linhas quase identicas nao ajuda ninguem a entender o que aconteceu.
    grupos_saida = []
    grupo_atual = None
    for saida in sorted(saidas, key=lambda item: item.data_hora):
        if grupo_atual is None or saida.data_hora - grupo_atual["ultima_em"] > PHYSICAL_PAYMENT_GROUP_WINDOW:
            grupo_atual = {"primeira_em": saida.data_hora, "ultima_em": saida.data_hora, "count": 0}
            grupos_saida.append(grupo_atual)
        grupo_atual["ultima_em"] = saida.data_hora
        grupo_atual["count"] += 1
    for idx, grupo in enumerate(grupos_saida):
        vendas.append(
            {
                "id": f"saida-{machine_id}-{idx}-{grupo['primeira_em'].isoformat()}",
                "kind": "saida_pelucia",
                "is_test": False,
                "data": grupo["primeira_em"],
                "valor": 0.0,
                "taxa": None,
                "total": 0.0,
                "ponto": maquina.nome_local,
                "provider": "saida_fisica",
                "payment_type": "SAIDA",
                "card_brand": None,
                "card_last_four": None,
                "bank_name": None,
                "provider_payment_id": None,
                "pulse_status": None,
                "command_id": None,
                "situacao": "Pelucia saiu",
                "refunded_at": None,
                "can_refund": False,
                "pulse_count": grupo["count"],
                "descricao": (
                    f"Pelucia entregue pela maquina (sensor de saida, {grupo['count']} acionamentos)"
                    if grupo["count"] > 1
                    else "Pelucia entregue pela maquina (sensor de saida)"
                ),
            }
        )

    vendas.sort(key=lambda item: item["data"], reverse=True)
    for venda in vendas:
        venda["fechado"] = bool(ultimo_fechamento_fim and venda["data"] <= ultimo_fechamento_fim)

    # periodo="fechamento" ("desde o ultimo fechamento") precisa mostrar SO o
    # que ainda nao foi fechado - quem quiser ver o que ja foi fechado escolhe
    # a data dele manualmente (outros periodos continuam mostrando tudo, com
    # "fechado" so' marcando visualmente pra referencia/auditoria).
    if periodo == "fechamento" and ultimo_fechamento_fim:
        vendas = [venda for venda in vendas if not venda["fechado"]]
        pagamentos = [item for item in pagamentos if item.data_hora > ultimo_fechamento_fim]
        saidas = [item for item in saidas if item.data_hora > ultimo_fechamento_fim]
        testes = [item for item in testes if item.created_at > ultimo_fechamento_fim]

    status_online = bool(maquina.ultimo_sinal and (datetime.utcnow() - maquina.ultimo_sinal) < ONLINE_SIGNAL_WINDOW)
    terminal_status = get_active_terminal_for_machine(
        getattr(maquina, "dono", None),
        maquina,
    )
    terminal_payment = recent_terminal_payment_status(db, machine_id)
    if terminal_payment["online"]:
        terminal_status = {
            **terminal_status,
            "status": "online",
            "online": True,
            "terminal_id": terminal_payment["terminal_id"] or terminal_status["terminal_id"],
        }
    elif not terminal_status.get("terminal_id"):
        # A janela de "online" acima dura so 5 minutos apos o pagamento, e a
        # consulta oficial ao Mercado Pago (get_active_terminal_for_machine)
        # pode estar bloqueada (ver 403 PA_UNAUTHORIZED_RESULT_FROM_POLICIES).
        # Como ultimo recurso, mostra o terminal_id que ja foi vinculado a
        # essa maquina (manualmente ou automatico, no primeiro pagamento
        # identificado por loja/caixa) mesmo sem saber se esta online agora.
        escuta = (
            db.query(EscutaTerminal)
            .filter(EscutaTerminal.maquina_id == machine_id, EscutaTerminal.ativo.is_(True))
            .order_by(EscutaTerminal.updated_at.desc())
            .first()
        )
        if escuta:
            terminal_status = {
                **terminal_status,
                "status": "linked",
                "terminal_id": escuta.terminal_id,
            }
    if maquina.banco_pagamento == "confrapag_sdk":
        # Maquininha PAX do banco ConfraPag: vinculada por codigo (app/services/confrapag.py).
        from app.services.confrapag import status_terminal_maquina

        terminal_status = status_terminal_maquina(db, maquina)
    ultima_atividade = max(
        [
            item
            for item in [
                ultimo_pagamento.data_hora if ultimo_pagamento else None,
                ultimo_teste.created_at if ultimo_teste else None,
                ultima_saida.data_hora if ultima_saida else None,
            ]
            if item is not None
        ],
        default=None,
    )

    return {
        # "inicio" e' o inicio bruto do periodo pedido (ex.: ano 2000 inteiro
        # pra periodo="fechamento", sem limite de calendario - ver
        # resolve_date_window). "inicio_efetivo" e' o que realmente delimita
        # os dados mostrados/contados (max(inicio, fim do ultimo fechamento
        # da maquina)) - quem for GRAVAR um novo fechamento (criar_fechamento_
        # maquina) tem que usar esse, senao salva periodo_inicio=ano 2000 e
        # todo fechamento seguinte vira erro 409 (sempre "sobrepõe" o anterior).
        "range": {"inicio": start_dt, "inicio_efetivo": effective_start_dt, "fim": end_dt},
        "maquina": {
            "id_hardware": maquina.id_hardware,
            "nome": maquina.nome_local,
            "localizacao": maquina.localizacao,
            "banco_pagamento": maquina.banco_pagamento or "mercado_pago",
            "sumup_reader_id": maquina.sumup_reader_id,
            "sumup_device_code": maquina.sumup_device_code,
            "sumup_usuario": maquina.sumup_usuario,
            "stone_serial_number": maquina.stone_serial_number,
            "mp_pos_id": maquina.mp_pos_id,
            "mp_pos_external_id": maquina.mp_pos_external_id,
            "terminal_id": terminal_status["terminal_id"],
            "terminal_online": terminal_status["online"],
            "terminal_status": terminal_status["status"],
            "terminal_last_payment_at": terminal_payment["last_payment_at"],
            "firmware_version": maquina.firmware_version,
            "firmware_target_version": maquina.firmware_target_version,
            "firmware_updated_at": maquina.firmware_updated_at,
            "firmware_update_status": maquina.firmware_update_status,
            "firmware_update_command_id": maquina.firmware_update_command_id,
            "firmware_update_url": maquina.firmware_update_url,
            "firmware_update_requested_at": maquina.firmware_update_requested_at,
            "firmware_update_started_at": maquina.firmware_update_started_at,
            "firmware_update_finished_at": maquina.firmware_update_finished_at,
            "cliente_nome": maquina.dono.nome_empresa if getattr(maquina, "dono", None) else None,
            "status_online": status_online,
            "ultimo_sinal": maquina.ultimo_sinal,
            "status_operacional": status_operacional(
                status_online, ultima_atividade, maquina_fechada(maquina, status_online)
            ),
        },
        "resumo": {
            "total_pagamentos": total_pagamentos,
            "total_digital": total_digital,
            "total_fisico": total_fisico,
            "total_devolvido": total_devolvido,
            "quantidade_pagamentos": quantidade_pagamentos_reais,
            "quantidade_testes": len(testes_pos_fechamento),
            "quantidade_saidas": len(saidas_pos_fechamento),
            "ultimo_pagamento_em": ultimo_pagamento.data_hora if ultimo_pagamento else None,
            "ultimo_teste_em": ultimo_teste.created_at if ultimo_teste else None,
            "ultima_saida_em": ultima_saida.data_hora if ultima_saida else None,
            "ultimo_fechamento_em": ultimo_fechamento_fim,
            "quantidade_fichas": quantidade_fichas,
        },
        "totais_por_dia": [
            {"dia": dia, "total": round(total, 2)}
            for dia, total in sorted(totais_por_dia.items(), key=lambda item: datetime.strptime(item[0], "%d/%m/%Y"))
        ],
        "pagamentos": [
            {
                "id": transacao.id,
                "maquina_id": transacao.maquina_id,
                "maquina_nome": maquina.nome_local,
                "tipo": transacao.tipo.value if hasattr(transacao.tipo, "value") else str(transacao.tipo),
                "metodo": transacao.metodo.value if hasattr(transacao.metodo, "value") else str(transacao.metodo),
                "valor": float(transacao.valor),
                "data_hora": transacao.data_hora,
                "fechado": bool(ultimo_fechamento_fim and transacao.data_hora <= ultimo_fechamento_fim),
            }
            for transacao in pagamentos
        ],
        "vendas": vendas,
        "saidas": [
            {
                "id": transacao.id,
                "maquina_id": transacao.maquina_id,
                "maquina_nome": maquina.nome_local,
                "tipo": transacao.tipo.value if hasattr(transacao.tipo, "value") else str(transacao.tipo),
                "metodo": transacao.metodo.value if hasattr(transacao.metodo, "value") else str(transacao.metodo),
                "valor": float(transacao.valor),
                "data_hora": transacao.data_hora,
                "fechado": bool(ultimo_fechamento_fim and transacao.data_hora <= ultimo_fechamento_fim),
            }
            for transacao in saidas
        ],
        "testes": [
            {
                "id": teste.id,
                "maquina_id": teste.maquina_id,
                "categoria": teste.categoria,
                "descricao": teste.descricao,
                "valor": teste.valor,
                "created_at": teste.created_at,
                "pulse_status": teste.pulse_status,
                "command_id": teste.command_id,
                "fechado": bool(ultimo_fechamento_fim and teste.created_at <= ultimo_fechamento_fim),
            }
            for teste in testes
        ],
        "observacoes": [
            {
                "id": item.id,
                "maquina_id": item.maquina_id,
                "categoria": item.categoria,
                "descricao": item.descricao,
                "valor": item.valor,
                "created_at": item.created_at,
            }
            for item in observacoes
        ],
        "eventos_dispositivo": [
            {
                "id": item.id,
                "maquina_id": item.maquina_id,
                "descricao": item.descricao,
                "pulse_status": item.pulse_status,
                "command_id": item.command_id,
                "created_at": item.created_at,
            }
            for item in eventos_dispositivo
        ],
        "fechamentos": [
            {
                "id": fechamento.id,
                "maquina_id": fechamento.maquina_id,
                "periodo_inicio": fechamento.periodo_inicio,
                "periodo_fim": fechamento.periodo_fim,
                "total_pagamentos": float(fechamento.total_pagamentos),
                "total_digital": float(fechamento.total_digital),
                "total_fisico": float(fechamento.total_fisico),
                "quantidade_pagamentos": fechamento.quantidade_pagamentos,
                "quantidade_testes": fechamento.quantidade_testes,
                "quantidade_saidas": fechamento.quantidade_saidas,
                "criado_por_email": fechamento.criado_por_email,
                "created_at": fechamento.created_at,
            }
            for fechamento in fechamentos
        ],
        "auditoria": [
            {
                "id": item.id,
                "maquina_id": item.maquina_id,
                "acao": item.acao,
                "descricao": item.descricao,
                "executado_por_email": item.executado_por_email,
                "created_at": item.created_at,
            }
            for item in auditoria
        ],
        "timeline": timeline[:50],
    }


def build_all_machines_history_payload(
    db: Session,
    maquinas: list[Maquina],
    periodo: str = "mes",
    data_inicio: str = None,
    data_fim: str = None,
    registro: str = "todos",
    origem: str = "todos",
    forma: str = "todos",
    pulso: str = "todos",
    busca: str = "",
):
    """Versao agregada de build_machine_history_payload para a opcao "Todas
    as maquinas" do relatorio: soma pagamentos/saidas/testes de varias
    maquinas de uma vez. Nao inclui nada que so faz sentido por maquina
    fisica (status da placa, firmware, maquininha MP, fechamentos,
    auditoria, linha do tempo) - essas secoes ficam vazias/None de
    proposito, e o frontend esconde os cards correspondentes nesse modo."""
    machine_ids = [m.id_hardware for m in maquinas]
    nomes = {m.id_hardware: (m.nome_local or m.id_hardware) for m in maquinas}
    ids_ficha = {m.id_hardware for m in maquinas if m.maquina_ficha}
    registro_filter = _normalize_filter(registro)
    origem_filter = _normalize_filter(origem)
    forma_filter = _normalize_filter(forma)
    pulso_filter = _normalize_filter(pulso)
    busca_filter = (busca or "").strip().lower()
    start_dt, end_dt = resolve_date_window(periodo, data_inicio, data_fim)

    empty_resumo = {
        "range": {"inicio": start_dt, "fim": end_dt},
        "maquina": None,
        "agregado": True,
        "quantidade_maquinas": len(machine_ids),
        "resumo": {
            "total_pagamentos": 0.0,
            "total_digital": 0.0,
            "total_fisico": 0.0,
            "total_devolvido": 0.0,
            "quantidade_pagamentos": 0,
            "quantidade_testes": 0,
            "quantidade_saidas": 0,
            "ultimo_pagamento_em": None,
            "ultimo_teste_em": None,
            "ultima_saida_em": None,
        },
        "totais_por_dia": [],
        "pagamentos": [],
        "vendas": [],
        "saidas": [],
        "testes": [],
        "observacoes": [],
        "eventos_dispositivo": [],
        "fechamentos": [],
        "auditoria": [],
        "timeline": [],
    }
    if not machine_ids:
        return empty_resumo

    transacoes_query = db.query(Transacao).filter(Transacao.maquina_id.in_(machine_ids))
    transacoes_query = apply_transacao_periodo(
        transacoes_query,
        periodo=periodo,
        data_inicio=data_inicio,
        data_fim=data_fim,
    )
    pagamentos = transacoes_query.filter(transacao_tipo_in_filter()).order_by(Transacao.data_hora.desc()).all()
    saidas = transacoes_query.filter(transacao_tipo_out_filter()).order_by(Transacao.data_hora.desc()).all()

    testes_query = db.query(HistoricoOperacao).filter(
        HistoricoOperacao.maquina_id.in_(machine_ids),
        HistoricoOperacao.categoria == "TESTE",
        HistoricoOperacao.created_at >= start_dt,
        HistoricoOperacao.created_at <= end_dt,
    )
    if busca_filter and "teste" not in busca_filter:
        testes_query = testes_query.filter(HistoricoOperacao.descricao.ilike(f"%{busca_filter}%"))
    testes = (
        db.query(HistoricoOperacao)
        .filter(
            HistoricoOperacao.maquina_id.in_(machine_ids),
            HistoricoOperacao.categoria == "TESTE",
            HistoricoOperacao.created_at >= start_dt,
            HistoricoOperacao.created_at <= end_dt,
        )
        .order_by(HistoricoOperacao.created_at.desc())
        .all()
    )
    testes_vendas = (
        testes_query.order_by(HistoricoOperacao.created_at.desc()).all()
        if _should_include_tests(registro_filter, origem_filter, forma_filter, pulso_filter, busca_filter)
        else []
    )
    pagamentos_historico_query = db.query(HistoricoOperacao).filter(
        HistoricoOperacao.maquina_id.in_(machine_ids),
        HistoricoOperacao.categoria == "PAGAMENTO",
        HistoricoOperacao.created_at >= start_dt,
        HistoricoOperacao.created_at <= end_dt,
    )
    pagamentos_historico = (
        _apply_history_sale_filters(
            pagamentos_historico_query,
            origem_filter,
            forma_filter,
            pulso_filter,
            busca_filter,
        )
        .order_by(HistoricoOperacao.created_at.desc())
        .all()
        if registro_filter != "testes"
        else []
    )

    # Cada maquina pode ter seu proprio ultimo fechamento - nao da pra usar um
    # unico "effective_start_dt" para todas. Agrupa as maquinas que
    # compartilham a mesma data de corte para nao fazer uma query por
    # maquina a toa.
    ultimos_fechamentos = _ultimo_fechamento_fim_por_maquina(db, machine_ids)

    def _effective_start_for(machine_id: str) -> datetime:
        fim = ultimos_fechamentos.get(machine_id)
        return max(start_dt, fim) if fim else start_dt

    def _is_fechado(machine_id: str, quando: datetime) -> bool:
        fim = ultimos_fechamentos.get(machine_id)
        return bool(fim and quando <= fim)

    grupos_por_effective_start: dict[datetime, list[str]] = {}
    for machine_id in machine_ids:
        grupos_por_effective_start.setdefault(_effective_start_for(machine_id), []).append(machine_id)

    total_pagamentos = 0.0
    total_digital = 0.0
    total_fisico = 0.0
    total_devolvido = 0.0
    quantidade_pagamentos_reais = 0
    quantidade_fichas = 0 if ids_ficha else None
    for effective_start, ids_do_grupo in grupos_por_effective_start.items():
        resumo_faturamento = real_revenue_breakdown(db, ids_do_grupo, effective_start, end_dt)
        total_pagamentos += resumo_faturamento["total"]
        total_digital += resumo_faturamento["digital"]
        total_fisico += resumo_faturamento["fisico"]
        total_devolvido += resumo_faturamento["devolvido"]
        quantidade_pagamentos_reais += resumo_faturamento["count"]
        ids_ficha_do_grupo = [machine_id for machine_id in ids_do_grupo if machine_id in ids_ficha]
        if ids_ficha_do_grupo:
            quantidade_fichas += int(
                real_revenue_breakdown(db, ids_ficha_do_grupo, effective_start, end_dt)["fisico_quantidade"]
            )

    ultimo_pagamento = pagamentos[0] if pagamentos else None
    ultimo_teste = testes[0] if testes else None
    ultima_saida = saidas[0] if saidas else None
    testes_pos_fechamento = [item for item in testes if item.created_at >= _effective_start_for(item.maquina_id)]
    saidas_pos_fechamento = [item for item in saidas if item.data_hora >= _effective_start_for(item.maquina_id)]

    totais_por_dia = {}
    for pagamento in pagamentos:
        if pagamento.data_hora < _effective_start_for(pagamento.maquina_id):
            continue
        dia = pagamento.data_hora.strftime("%d/%m/%Y")
        totais_por_dia[dia] = totais_por_dia.get(dia, 0.0) + float(pagamento.valor or 0)

    vendas = []
    for item in pagamentos_historico:
        provider_payment_id = item.provider_payment_id
        if not provider_payment_id:
            match = re.search(r"(?:payment_id|mp_order_id)=([^,\)\s]+)", item.descricao or "")
            provider_payment_id = match.group(1) if match else None
        pulse_status = item.pulse_status or "liberado"
        vendas.append(
            {
                "id": item.id,
                "kind": "pagamento",
                "is_test": False,
                "data": item.created_at,
                "valor": float(item.valor or 0),
                "taxa": None,
                "total": float(item.valor or 0),
                "ponto": nomes.get(item.maquina_id, item.maquina_id),
                "maquina_id": item.maquina_id,
                "provider": item.provider or "mercado_pago",
                "payment_type": item.payment_type or "digital",
                "card_brand": item.card_brand,
                "card_last_four": item.card_last_four,
                "bank_name": item.bank_name,
                "provider_payment_id": provider_payment_id,
                "pulse_status": pulse_status,
                "command_id": item.command_id,
                "situacao": "Extornado" if item.refunded_at else "Venda Aprovada",
                "refunded_at": item.refunded_at,
                "can_refund": should_allow_refund(
                    pulse_status,
                    item.refunded_at,
                    provider_payment_id,
                    item.provider,
                ) or _confrapag_pode_estornar(item, provider_payment_id),
                "descricao": item.descricao,
            }
        )
    if _should_include_physical_sales(registro_filter, origem_filter, forma_filter, pulso_filter, busca_filter):
        # Agrupa pulsos fisicos consecutivos da MESMA maquina (nao pode
        # misturar pulsos de maquinas diferentes num so grupo).
        grouped_physical_payments = []
        current_physical_group = None
        fisico_txs = sorted(
            (
                transacao
                for transacao in pagamentos
                if str(
                    transacao.metodo.value if hasattr(transacao.metodo, "value") else transacao.metodo
                ).upper()
                == "FISICO"
            ),
            key=lambda item: (item.maquina_id, item.data_hora),
        )
        for transacao in fisico_txs:
            metodo = transacao.metodo.value if hasattr(transacao.metodo, "value") else str(transacao.metodo)
            payment_at = transacao.data_hora.replace(microsecond=0)
            same_machine = (
                current_physical_group is not None
                and current_physical_group["maquina_id"] == transacao.maquina_id
            )
            if (
                current_physical_group is None
                or not same_machine
                or str(current_physical_group["metodo"]).lower() != str(metodo).lower()
                or payment_at - current_physical_group["last_at"] > PHYSICAL_PAYMENT_GROUP_WINDOW
            ):
                current_physical_group = {
                    "ids": [],
                    "data": payment_at,
                    "last_at": payment_at,
                    "valor": 0.0,
                    "count": 0,
                    "metodo": metodo,
                    "maquina_id": transacao.maquina_id,
                }
                grouped_physical_payments.append(current_physical_group)
            current_physical_group["ids"].append(transacao.id)
            current_physical_group["last_at"] = payment_at
            current_physical_group["valor"] += float(transacao.valor or 0)
            current_physical_group["count"] += 1

        for group in grouped_physical_payments:
            pulse_count = int(group["count"] or 0)
            valor = float(group["valor"] or 0)
            vendas.append(
                {
                    "id": f"fisico-{'-'.join(str(item_id) for item_id in group['ids'])}",
                    "kind": "pagamento_fisico",
                    "is_test": False,
                    "data": group["data"],
                    "valor": valor,
                    "taxa": None,
                    "total": valor,
                    "ponto": nomes.get(group["maquina_id"], group["maquina_id"]),
                    "maquina_id": group["maquina_id"],
                    "provider": "fisico",
                    "payment_type": "FISICO",
                    "card_brand": None,
                    "bank_name": None,
                    "provider_payment_id": None,
                    "pulse_status": "fisico",
                    "command_id": None,
                    "situacao": "Pagamento fisico",
                    "refunded_at": None,
                    "can_refund": False,
                    "pulse_count": pulse_count,
                    "fichas": pulse_count if group["maquina_id"] in ids_ficha else None,
                    "descricao": (
                        f"Pagamento fisico registrado pela maquina ({pulse_count} pulsos)"
                        if pulse_count > 1
                        else "Pagamento fisico registrado pela maquina"
                    ),
                }
            )
    for item in testes_vendas:
        vendas.append(
            {
                "id": item.id,
                "kind": "teste",
                "is_test": True,
                "data": item.created_at,
                "valor": float(item.valor or 0),
                "taxa": None,
                "total": float(item.valor or 0),
                "ponto": nomes.get(item.maquina_id, item.maquina_id),
                "maquina_id": item.maquina_id,
                "provider": "teste",
                "payment_type": "TESTE",
                "card_brand": None,
                "bank_name": None,
                "provider_payment_id": None,
                "pulse_status": item.pulse_status or "teste",
                "command_id": item.command_id,
                "situacao": "TESTE",
                "refunded_at": None,
                "can_refund": False,
                "descricao": item.descricao,
            }
        )
    # Cada saida fisica vira uma linha propria na lista de vendas, igual a
    # versao por maquina (ver build_machine_history_payload) - so que aqui com
    # varias maquinas misturadas, entao agrupa por maquina antes de agrupar
    # por proximidade de tempo (mesma janela da grupagem de pagamento fisico).
    # Sempre mostra, independente do filtro de forma/origem.
    saidas_por_maquina_grupo: dict[str, list] = {}
    for item in saidas:
        saidas_por_maquina_grupo.setdefault(item.maquina_id, []).append(item)
    for maquina_id_saida, itens in saidas_por_maquina_grupo.items():
        grupos_saida = []
        grupo_atual = None
        for saida in sorted(itens, key=lambda item: item.data_hora):
            if grupo_atual is None or saida.data_hora - grupo_atual["ultima_em"] > PHYSICAL_PAYMENT_GROUP_WINDOW:
                grupo_atual = {"primeira_em": saida.data_hora, "ultima_em": saida.data_hora, "count": 0}
                grupos_saida.append(grupo_atual)
            grupo_atual["ultima_em"] = saida.data_hora
            grupo_atual["count"] += 1
        for idx, grupo in enumerate(grupos_saida):
            vendas.append(
                {
                    "id": f"saida-{maquina_id_saida}-{idx}-{grupo['primeira_em'].isoformat()}",
                    "kind": "saida_pelucia",
                    "is_test": False,
                    "data": grupo["primeira_em"],
                    "valor": 0.0,
                    "taxa": None,
                    "total": 0.0,
                    "ponto": nomes.get(maquina_id_saida, maquina_id_saida),
                    "maquina_id": maquina_id_saida,
                    "provider": "saida_fisica",
                    "payment_type": "SAIDA",
                    "card_brand": None,
                    "bank_name": None,
                    "provider_payment_id": None,
                    "pulse_status": None,
                    "command_id": None,
                    "situacao": "Pelucia saiu",
                    "refunded_at": None,
                    "can_refund": False,
                    "pulse_count": grupo["count"],
                    "descricao": (
                        f"Pelucia entregue pela maquina (sensor de saida, {grupo['count']} acionamentos)"
                        if grupo["count"] > 1
                        else "Pelucia entregue pela maquina (sensor de saida)"
                    ),
                }
            )

    vendas.sort(key=lambda item: item["data"], reverse=True)
    for venda in vendas:
        venda["fechado"] = _is_fechado(venda["maquina_id"], venda["data"])

    # Mesma regra da versao por maquina: periodo="fechamento" mostra SO o que
    # ainda nao foi fechado (ver build_machine_history_payload).
    if periodo == "fechamento":
        vendas = [venda for venda in vendas if not venda["fechado"]]
        pagamentos = [item for item in pagamentos if not _is_fechado(item.maquina_id, item.data_hora)]
        saidas = [item for item in saidas if not _is_fechado(item.maquina_id, item.data_hora)]
        testes = [item for item in testes if not _is_fechado(item.maquina_id, item.created_at)]

    return {
        "range": {"inicio": start_dt, "fim": end_dt},
        "maquina": None,
        "agregado": True,
        "quantidade_maquinas": len(machine_ids),
        "resumo": {
            "total_pagamentos": total_pagamentos,
            "total_digital": total_digital,
            "total_fisico": total_fisico,
            "total_devolvido": total_devolvido,
            "quantidade_pagamentos": quantidade_pagamentos_reais,
            "quantidade_testes": len(testes_pos_fechamento),
            "quantidade_saidas": len(saidas_pos_fechamento),
            "ultimo_pagamento_em": ultimo_pagamento.data_hora if ultimo_pagamento else None,
            "ultimo_teste_em": ultimo_teste.created_at if ultimo_teste else None,
            "ultima_saida_em": ultima_saida.data_hora if ultima_saida else None,
            "quantidade_fichas": quantidade_fichas,
        },
        "totais_por_dia": [
            {"dia": dia, "total": round(total, 2)}
            for dia, total in sorted(totais_por_dia.items(), key=lambda item: datetime.strptime(item[0], "%d/%m/%Y"))
        ],
        "pagamentos": [
            {
                "id": transacao.id,
                "maquina_id": transacao.maquina_id,
                "maquina_nome": nomes.get(transacao.maquina_id, transacao.maquina_id),
                "tipo": transacao.tipo.value if hasattr(transacao.tipo, "value") else str(transacao.tipo),
                "metodo": transacao.metodo.value if hasattr(transacao.metodo, "value") else str(transacao.metodo),
                "valor": float(transacao.valor),
                "data_hora": transacao.data_hora,
                "fechado": _is_fechado(transacao.maquina_id, transacao.data_hora),
            }
            for transacao in pagamentos
        ],
        "vendas": vendas,
        "saidas": [
            {
                "id": transacao.id,
                "maquina_id": transacao.maquina_id,
                "maquina_nome": nomes.get(transacao.maquina_id, transacao.maquina_id),
                "tipo": transacao.tipo.value if hasattr(transacao.tipo, "value") else str(transacao.tipo),
                "metodo": transacao.metodo.value if hasattr(transacao.metodo, "value") else str(transacao.metodo),
                "valor": float(transacao.valor),
                "data_hora": transacao.data_hora,
                "fechado": _is_fechado(transacao.maquina_id, transacao.data_hora),
            }
            for transacao in saidas
        ],
        "testes": [
            {
                "id": teste.id,
                "maquina_id": teste.maquina_id,
                "maquina_nome": nomes.get(teste.maquina_id, teste.maquina_id),
                "categoria": teste.categoria,
                "descricao": teste.descricao,
                "valor": teste.valor,
                "created_at": teste.created_at,
                "pulse_status": teste.pulse_status,
                "command_id": teste.command_id,
                "fechado": _is_fechado(teste.maquina_id, teste.created_at),
            }
            for teste in testes
        ],
        "observacoes": [],
        "eventos_dispositivo": [],
        "fechamentos": [],
        "auditoria": [],
        "timeline": [],
    }



def _confrapag_pode_estornar(item, provider_payment_id) -> bool:
    from app.services.confrapag import pode_estornar_manual
    return pode_estornar_manual(
        getattr(item, "provider", None),
        getattr(item, "refunded_at", None),
        provider_payment_id,
        bool(getattr(item, "is_teste", False)),
    )
