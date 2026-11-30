"""Exclusao completa de um cliente (tabela "clientes") e de tudo que aponta pra ele.

Usado quando o ultimo usuario de um cliente e' excluido (ver deletar_usuario):
antes so o usuario e as maquinas sumiam e o registro em "clientes" ficava
orfao, continuando a aparecer nos seletores "Escolha o cliente" do painel.

Precisa cobrir TODA tabela com ForeignKey("clientes.id"), senao o delete do
cliente estoura IntegrityError. As maquinas sao apagadas antes por
excluir_maquina_cascata (que ja limpa o que aponta pra maquina).
"""

from sqlalchemy.orm import Session

from app.models.confrapag import CobrancaPixConfrapag, TerminalConfrapag, VinculoConfrapag
from app.models.mensalidade import MensalidadeCliente, MensalidadeFaixa
from app.models.models import Cliente, Maquina, SumupTransacaoPendente, Usuario
from app.models.pontos import PontoGrupo
from app.models.smartapp import TerminalSmartApp
from app.models.tela_point import TelaPoint, VideoTela
from app.models.totem import TotemMidia, TotemVending
from app.models.whatsapp import WhatsappCliente, WhatsappEnvio, WhatsappOfflineAviso

# Ordem importa: cobrancas e vinculos apontam pra terminais_confrapag.
TABELAS_DO_CLIENTE = (
    CobrancaPixConfrapag,
    VinculoConfrapag,
    TerminalConfrapag,
    TerminalSmartApp,
    TelaPoint,
    VideoTela,
    TotemVending,
    TotemMidia,
    PontoGrupo,
    MensalidadeFaixa,
    MensalidadeCliente,
    SumupTransacaoPendente,
    WhatsappCliente,
    WhatsappEnvio,
    WhatsappOfflineAviso,
)


def cliente_sem_usuarios(db: Session, cliente_id: int) -> bool:
    return db.query(Usuario.id).filter(Usuario.cliente_id == cliente_id).first() is None


def excluir_cliente_cascata(db: Session, cliente_id: int, user) -> dict:
    """Apaga maquinas, registros ligados e o proprio cliente. Nao faz commit."""
    # import aqui pra evitar import circular (maquinas importa services).
    from app.api.v1.endpoints.maquinas import excluir_maquina_cascata

    maquinas = []
    for maquina in db.query(Maquina).filter(Maquina.cliente_id == cliente_id).all():
        excluir_maquina_cascata(db, maquina, user)
        maquinas.append(maquina.id_hardware)

    contagens = {}
    for modelo in TABELAS_DO_CLIENTE:
        contagens[modelo.__tablename__] = (
            db.query(modelo).filter(modelo.cliente_id == cliente_id).delete(synchronize_session=False)
        )

    cliente = db.get(Cliente, cliente_id)
    nome = cliente.nome_empresa if cliente else None
    if cliente:
        db.delete(cliente)
    return {"cliente": nome, "maquinas": maquinas, **contagens}
