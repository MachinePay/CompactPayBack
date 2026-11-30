from typing import List

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.dependencies import get_current_user
from app.core.security import get_password_hash
from app.db.session import SessionLocal
from app.models.models import Maquina, UserRole, Usuario
from app.api.v1.endpoints.maquinas import excluir_maquina_cascata
from app.schemas.usuario import UsuarioCreate, UsuarioOut, UsuarioUpdate
from app.services.auditoria import registrar_auditoria
from app.services.excluir_cliente import cliente_sem_usuarios, excluir_cliente_cascata
from app.services.usuarios_helpers import (
    create_cliente_for_user,
    resolve_user_role,
    serialize_usuario,
    sync_cliente_from_usuario,
    sync_db_usuario_fields,
    validate_cliente_id,
    validate_stone_secret_key,
)

router = APIRouter()
PROTECTED_ADMIN_EMAILS = {"admin@compactpay.com.br"}
SENHA_MIN_CARACTERES = 10


def validar_senha(senha: str) -> None:
    if len(senha or "") < SENHA_MIN_CARACTERES:
        raise HTTPException(status_code=400, detail=f"A senha precisa ter no minimo {SENHA_MIN_CARACTERES} caracteres")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@router.post("/usuarios", response_model=UsuarioOut)
def criar_usuario(
    usuario: UsuarioCreate,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    _, role, _ = user
    if role != "admin":
        raise HTTPException(status_code=403, detail="Apenas admin pode criar usuarios")
    if db.query(Usuario).filter(Usuario.email == usuario.email).first():
        raise HTTPException(status_code=400, detail="Email ja cadastrado")
    validar_senha(usuario.password)

    user_role = resolve_user_role(usuario.role)
    if usuario.cliente_stone:
        validate_stone_secret_key(usuario.stone_secret_key, usuario.stone_service_referer_name)
    cliente_id = validate_cliente_id(db, user_role, usuario.cliente_id)
    if user_role == UserRole.cliente and cliente_id is None:
        cliente_id = create_cliente_for_user(db, usuario).id
    elif user_role == UserRole.cliente:
        sync_cliente_from_usuario(db, usuario, cliente_id)

    db_usuario = Usuario(
        email=usuario.email,
        hashed_password=get_password_hash(usuario.password),
        role=user_role,
        cliente_id=cliente_id,
    )
    sync_db_usuario_fields(db_usuario, usuario)
    db.add(db_usuario)
    try:
        db.flush()
        registrar_auditoria(
            db,
            user,
            acao="USUARIO_CRIADO",
            entidade_tipo="usuario",
            entidade_id=db_usuario.id,
            descricao=f"Usuario criado email={usuario.email} role={user_role.value}",
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail="Nao foi possivel criar o usuario com os dados informados") from exc
    db.refresh(db_usuario)
    return serialize_usuario(db_usuario)


@router.get("/usuarios", response_model=List[UsuarioOut])
def listar_usuarios(db: Session = Depends(get_db), user=Depends(get_current_user)):
    _, role, cliente_id = user
    if role == "admin":
        usuarios = db.query(Usuario).all()
    else:
        usuarios = db.query(Usuario).filter(Usuario.cliente_id == cliente_id).all()
    return [serialize_usuario(item) for item in usuarios]


@router.put("/usuarios/{usuario_id}", response_model=UsuarioOut)
def atualizar_usuario(
    usuario_id: int,
    usuario: UsuarioUpdate,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    _, role, _ = user
    if role != "admin":
        raise HTTPException(status_code=403, detail="Apenas admin pode atualizar usuarios")

    db_usuario = db.query(Usuario).filter(Usuario.id == usuario_id).first()
    if not db_usuario:
        raise HTTPException(status_code=404, detail="Usuario nao encontrado")

    user_role = resolve_user_role(usuario.role)
    if usuario.cliente_stone:
        validate_stone_secret_key(usuario.stone_secret_key, usuario.stone_service_referer_name)
    cliente_id = validate_cliente_id(db, user_role, usuario.cliente_id)
    if user_role == UserRole.cliente and cliente_id is None:
        cliente_id = db_usuario.cliente_id
        if cliente_id is None:
            cliente_id = create_cliente_for_user(db, usuario).id
    if user_role == UserRole.cliente:
        sync_cliente_from_usuario(db, usuario, cliente_id)

    sync_db_usuario_fields(db_usuario, usuario)
    db_usuario.role = user_role
    db_usuario.cliente_id = cliente_id
    if usuario.password:
        validar_senha(usuario.password)
        db_usuario.hashed_password = get_password_hash(usuario.password)
    registrar_auditoria(
        db,
        user,
        acao="USUARIO_ATUALIZADO",
        entidade_tipo="usuario",
        entidade_id=usuario_id,
        descricao=(
            f"Usuario atualizado email={usuario.email} role={user_role.value} "
            f"cliente_id={cliente_id} senha_alterada={bool(usuario.password)} "
            f"mp_habilitado={bool(usuario.cliente_mercado_pago)} pagbank={bool(usuario.cliente_pagbank)} "
            f"s6pay={bool(usuario.cliente_s6pay)} token_play={bool(usuario.cliente_token_play)} "
            f"sumup={bool(usuario.cliente_sumup)} stone={bool(usuario.cliente_stone)} confrapag={bool(usuario.cliente_confrapag)}"
        ),
    )

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail="Nao foi possivel atualizar o usuario com os dados informados") from exc
    db.refresh(db_usuario)
    return serialize_usuario(db_usuario)


@router.delete("/usuarios/{usuario_id}")
def deletar_usuario(
    usuario_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    _, role, _ = user
    if role != "admin":
        raise HTTPException(status_code=403, detail="Apenas admin pode deletar usuarios")

    db_usuario = db.query(Usuario).filter(Usuario.id == usuario_id).first()
    if not db_usuario:
        raise HTTPException(status_code=404, detail="Usuario nao encontrado")
    if (db_usuario.email or "").strip().lower() in PROTECTED_ADMIN_EMAILS:
        raise HTTPException(
            status_code=409,
            detail="Esta conta administrativa e protegida e nao pode ser excluida",
        )

    email = db_usuario.email
    role_value = db_usuario.role.value if hasattr(db_usuario.role, "value") else str(db_usuario.role)
    cliente_id = db_usuario.cliente_id

    # Exclui tambem as maquinas do cliente desse usuario - senao elas ficam
    # "orfas" (cliente_id aponta pra um cliente sem login nenhum, nao aparecem
    # em nenhum filtro por cliente no painel, mas continuam contando na Saude
    # das maquinas como se fossem reais).
    maquinas_excluidas = []
    if cliente_id is not None:
        maquinas_do_cliente = db.query(Maquina).filter(Maquina.cliente_id == cliente_id).all()
        for maquina in maquinas_do_cliente:
            excluir_maquina_cascata(db, maquina, user)
            maquinas_excluidas.append(maquina.id_hardware)

    registrar_auditoria(
        db,
        user,
        acao="USUARIO_EXCLUIDO",
        entidade_tipo="usuario",
        entidade_id=usuario_id,
        descricao=(
            f"Usuario excluido email={email} role={role_value} cliente_id={cliente_id} "
            f"maquinas_excluidas={','.join(maquinas_excluidas) if maquinas_excluidas else 'nenhuma'}"
        ),
    )
    db.delete(db_usuario)
    db.flush()

    # Se era o ultimo usuario do cliente, apaga o cliente tambem (senao ele
    # continua aparecendo nos seletores "Escolha o cliente").
    cliente_excluido = None
    if cliente_id is not None and cliente_sem_usuarios(db, cliente_id):
        cliente_excluido = excluir_cliente_cascata(db, cliente_id, user)
        registrar_auditoria(
            db,
            user,
            acao="CLIENTE_EXCLUIDO",
            entidade_tipo="cliente",
            entidade_id=cliente_id,
            descricao=f"Cliente excluido junto com o ultimo usuario: {cliente_excluido}",
        )

    db.commit()
    return {"ok": True, "maquinas_excluidas": maquinas_excluidas, "cliente_excluido": bool(cliente_excluido)}
