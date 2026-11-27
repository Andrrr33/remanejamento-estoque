"""Autenticação, autorização, throttling progressivo e aprovação de cadastros no SQLite."""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import sqlite3
import threading
import time
from typing import Any

from banco_local import conectar

logger_seguranca = logging.getLogger("portfolio.security")
if not logger_seguranca.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("[SECURITY] %(asctime)s %(message)s"))
    logger_seguranca.addHandler(_handler)
    logger_seguranca.setLevel(logging.INFO)

USERNAME_RE = re.compile(r"[A-Za-z0-9]{3,32}\Z", re.ASCII)
ITERATIONS = 600_000
MIN_SENHA_LEN = 10
MAX_SENHA_LEN = 128
MAX_SENHA_BYTES = 256
MAX_CADASTROS_PENDENTES = 50
_DUMMY_HASH = "00" * 16 + "$" + "00" * 32

_SENHAS_BANIDAS = frozenset(
    {
        "planejamento",
        "remanejamento",
        "1234567890",
        "12345678901",
        "0123456789",
        "qwertyuiop",
        "qwerty1234",
        "senha12345",
        "mudar12345",
        "admin12345",
    }
)

_PBKDF2_SEM = threading.BoundedSemaphore(3)
_RATE_LOCK = threading.Lock()
_JANELAS_TAXA: dict[str, deque[float]] = {}
_THROTTLE_MEMORIA: dict[str, tuple[int, float]] = {}


class ThrottleError(ValueError):
    """Indica contenção temporária por excesso de tentativas (throttling progressivo)."""


def registrar_evento_seguranca(
    evento: str,
    *,
    username: str | None = None,
    usuario_id: int | None = None,
    detalhe: str = "",
) -> None:
    """Registra trilha estruturada de auditoria de segurança (sem expor senhas ou tokens)."""
    payload = {
        "evento": str(evento)[:60],
        "username": str(username)[:32] if username else None,
        "usuario_id": int(usuario_id) if usuario_id is not None else None,
        "detalhe": str(detalhe)[:200] if detalhe else None,
        "ts_utc": datetime.now(timezone.utc).isoformat(),
    }
    try:
        logger_seguranca.info(json.dumps(payload, ensure_ascii=False))
    except Exception:
        pass


def _verificar_limite_taxa(chave: str, limite: int, janela_segundos: float) -> None:
    agora = time.monotonic()
    with _RATE_LOCK:
        dq = _JANELAS_TAXA.get(chave)
        if dq is None:
            dq = deque()
            _JANELAS_TAXA[chave] = dq
        corte = agora - janela_segundos
        while dq and dq[0] < corte:
            dq.popleft()
        if len(dq) >= limite:
            raise ThrottleError(
                "Muitas tentativas em sequência. Aguarde alguns segundos antes de tentar novamente."
            )
        dq.append(agora)


def _calcular_atraso_progressivo(falhas: int) -> int:
    if falhas < 4:
        return 0
    if falhas == 4:
        return 5
    if falhas == 5:
        return 15
    if falhas == 6:
        return 30
    return 60


def _checar_throttle_memoria(username_key: str) -> int:
    if not username_key:
        return 0
    agora = time.monotonic()
    with _RATE_LOCK:
        item = _THROTTLE_MEMORIA.get(username_key)
        if not item:
            return 0
        _, bloqueado_ate = item
        if bloqueado_ate > agora:
            return max(1, int(math.ceil(bloqueado_ate - agora)))
        return 0


def _registrar_falha_memoria(username_key: str) -> int:
    if not username_key:
        return 0
    agora = time.monotonic()
    with _RATE_LOCK:
        falhas_ant, _ = _THROTTLE_MEMORIA.get(username_key, (0, 0.0))
        falhas = falhas_ant + 1
        atraso = _calcular_atraso_progressivo(falhas)
        ate = (agora + atraso) if atraso > 0 else 0.0
        _THROTTLE_MEMORIA[username_key] = (falhas, ate)
        return atraso


def _limpar_falha_memoria(username_key: str) -> None:
    if not username_key:
        return
    with _RATE_LOCK:
        _THROTTLE_MEMORIA.pop(username_key, None)


def limpar_estado_seguranca_memoria() -> None:
    """Limpa contadores em memória (auxiliar para testes automatizados)."""
    with _RATE_LOCK:
        _JANELAS_TAXA.clear()
        _THROTTLE_MEMORIA.clear()


def normalizar_usuario(username: str) -> str:
    if not isinstance(username, str):
        raise ValueError("Use de 3 a 32 letras sem acento ou números no nome de usuário.")
    limpo = username.strip()
    if not USERNAME_RE.fullmatch(limpo):
        raise ValueError("Use de 3 a 32 letras sem acento ou números no nome de usuário.")
    return limpo.upper()


def _senha_dentro_limites_bytes(senha: object) -> bool:
    if not isinstance(senha, str) or not (1 <= len(senha) <= MAX_SENHA_LEN):
        return False
    try:
        return len(senha.encode("utf-8")) <= MAX_SENHA_BYTES
    except UnicodeEncodeError:
        return False


def validar_senha(senha: str, username: str = "") -> None:
    if not isinstance(senha, str) or not (MIN_SENHA_LEN <= len(senha) <= MAX_SENHA_LEN) or not senha.strip():
        raise ValueError(
            f"A senha precisa ter de {MIN_SENHA_LEN} a {MAX_SENHA_LEN} caracteres, incluindo letras e números."
        )
    if not _senha_dentro_limites_bytes(senha):
        raise ValueError("A senha informada excede o limite permitido.")
    tem_letra = any(ch.isalpha() for ch in senha)
    tem_num_ou_simbolo = any((not ch.isalpha() and not ch.isspace()) for ch in senha)
    if not (tem_letra and tem_num_ou_simbolo):
        raise ValueError("A senha precisa conter pelo menos uma letra e um número (ou símbolo).")
    senha_lower = senha.strip().lower()
    if len(set(senha_lower)) < 4 or senha_lower in _SENHAS_BANIDAS:
        raise ValueError("Escolha uma senha menos previsível (evite sequências ou palavras padrão).")
    user_clean = str(username or "").strip().lower()
    if len(user_clean) >= 3 and user_clean in senha_lower:
        raise ValueError("A senha não pode conter seu próprio nome de usuário.")


def _pbkdf2_protegido(senha_bytes: bytes, salt: bytes, iteracoes: int) -> bytes:
    adquirido = _PBKDF2_SEM.acquire(timeout=5.0)
    if not adquirido:
        raise ThrottleError("Servidor ocupado validando acessos. Tente novamente em instantes.")
    try:
        return hashlib.pbkdf2_hmac("sha256", senha_bytes, salt, iteracoes)
    finally:
        _PBKDF2_SEM.release()


def hash_senha(senha: str) -> str:
    if not _senha_dentro_limites_bytes(senha):
        raise ValueError("Senha fora dos limites permitidos.")
    salt = secrets.token_hex(16)
    chave = _pbkdf2_protegido(senha.encode("utf-8"), bytes.fromhex(salt), ITERATIONS)
    return f"{salt}${chave.hex()}"


def verificar_senha(senha: str, armazenado: str) -> bool:
    if not _senha_dentro_limites_bytes(senha) or not isinstance(armazenado, str) or "$" not in armazenado:
        return False
    salt, chave = armazenado.split("$", 1)
    calculado = _pbkdf2_protegido(senha.encode("utf-8"), bytes.fromhex(salt), ITERATIONS)
    return hmac.compare_digest(calculado.hex(), chave)


def _conta(row: sqlite3.Row) -> dict[str, Any]:
    chaves = ("id", "username", "perfil", "trocar_senha", "versao_senha", "versao_guia")
    return {chave: row[chave] for chave in chaves}


def cadastrar(username: str, senha: str) -> None:
    """Cadastro direto de conta com perfil padrão 'usuario'."""
    usuario = normalizar_usuario(username)
    validar_senha(senha, username=usuario)
    senha_hash = hash_senha(senha)
    with conectar() as db:
        if db.execute("SELECT 1 FROM usuarios WHERE username = ?", (usuario,)).fetchone():
            raise ValueError("Este nome de usuário já está em uso.")
        db.execute(
            "INSERT INTO usuarios (username, senha_hash) VALUES (?, ?)",
            (usuario, senha_hash),
        )


def solicitar_cadastro(username: str, nome_solicitante: str, senha: str) -> None:
    """Registra pedido de cadastro pendente de aprovação por administrador."""
    _verificar_limite_taxa("solicitar_cadastro", limite=15, janela_segundos=60.0)
    usuario = normalizar_usuario(username)
    nome_limpo = str(nome_solicitante or "").strip()[:100]
    if len(nome_limpo) < 3:
        raise ValueError("Informe seu nome completo e filial/setor para identificação.")
    validar_senha(senha, username=usuario)
    senha_hash = hash_senha(senha)
    with conectar() as db:
        qtd_pendentes = db.execute(
            "SELECT COUNT(*) FROM solicitacoes_cadastro WHERE status = 'pendente'"
        ).fetchone()[0]
        if qtd_pendentes >= MAX_CADASTROS_PENDENTES:
            raise ValueError("Limite de solicitações pendentes atingido. Aguarde a análise de um administrador.")
        if db.execute("SELECT 1 FROM usuarios WHERE username = ?", (usuario,)).fetchone():
            raise ValueError("Este nome de usuário já está em uso.")
        if db.execute(
            "SELECT 1 FROM solicitacoes_cadastro WHERE username = ? AND status = 'pendente'",
            (usuario,),
        ).fetchone():
            raise ValueError("Já existe uma solicitação pendente para este nome de usuário.")
        db.execute(
            """
            INSERT INTO solicitacoes_cadastro (username, nome_solicitante, senha_hash, status, criado_em)
            VALUES (?, ?, ?, 'pendente', ?)
            """,
            (usuario, nome_limpo, senha_hash, datetime.now(timezone.utc).isoformat()),
        )
    registrar_evento_seguranca("CADASTRO_SOLICITADO", username=usuario)


def cadastros_pendentes(admin_id: int | None = None) -> list[tuple[int, str, str, datetime]]:
    exigir_usuario(admin=True, usuario_id=admin_id)
    with conectar() as db:
        rows = db.execute(
            """
            SELECT id, username, nome_solicitante, criado_em
            FROM solicitacoes_cadastro
            WHERE status = 'pendente'
            ORDER BY id
            """
        ).fetchall()
    return [
        (r["id"], r["username"], r["nome_solicitante"], datetime.fromisoformat(r["criado_em"]))
        for r in rows
    ]


def aprovar_cadastro(solicitacao_id: int, admin_id: int) -> str | None:
    conta_admin = exigir_usuario(admin=True, usuario_id=admin_id)
    with conectar() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM solicitacoes_cadastro WHERE id = ? AND status = 'pendente'",
            (solicitacao_id,),
        ).fetchone()
        if not row:
            return None
        if db.execute("SELECT 1 FROM usuarios WHERE username = ?", (row["username"],)).fetchone():
            db.execute(
                "UPDATE solicitacoes_cadastro SET status = 'recusado', analisado_em = ?, analisado_por = ? WHERE id = ?",
                (datetime.now(timezone.utc).isoformat(), admin_id, solicitacao_id),
            )
            raise ValueError("Este nome de usuário já foi cadastrado.")
        db.execute(
            "INSERT INTO usuarios (username, senha_hash, perfil) VALUES (?, ?, 'usuario')",
            (row["username"], row["senha_hash"]),
        )
        db.execute(
            "UPDATE solicitacoes_cadastro SET status = 'aprovado', analisado_em = ?, analisado_por = ? WHERE id = ?",
            (datetime.now(timezone.utc).isoformat(), admin_id, solicitacao_id),
        )
    registrar_evento_seguranca(
        "CADASTRO_APROVADO",
        username=conta_admin["username"],
        usuario_id=admin_id,
        detalhe=f"aprovado={row['username']}",
    )
    return str(row["username"])


def recusar_cadastro(solicitacao_id: int, admin_id: int) -> str | None:
    conta_admin = exigir_usuario(admin=True, usuario_id=admin_id)
    with conectar() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT id, username FROM solicitacoes_cadastro WHERE id = ? AND status = 'pendente'",
            (solicitacao_id,),
        ).fetchone()
        if not row:
            return None
        db.execute(
            "UPDATE solicitacoes_cadastro SET status = 'recusado', analisado_em = ?, analisado_por = ? WHERE id = ?",
            (datetime.now(timezone.utc).isoformat(), admin_id, solicitacao_id),
        )
    registrar_evento_seguranca(
        "CADASTRO_RECUSADO",
        username=conta_admin["username"],
        usuario_id=admin_id,
        detalhe=f"recusado={row['username']}",
    )
    return str(row["username"])


def autenticar_painel(username: str, senha: str) -> tuple[dict[str, Any] | None, str, int]:
    """Autentica com proteção contra força bruta e informa se há cadastro pendente."""
    try:
        usuario = normalizar_usuario(username)
    except ValueError:
        return None, "invalido", 0

    espera_mem = _checar_throttle_memoria(usuario)
    if espera_mem > 0:
        return None, "aguarde", espera_mem

    with conectar() as db:
        row = db.execute("SELECT * FROM usuarios WHERE username = ?", (usuario,)).fetchone()
        if not row:
            pendente = db.execute(
                "SELECT 1 FROM solicitacoes_cadastro WHERE username = ? AND status = 'pendente'",
                (usuario,),
            ).fetchone()
            verificar_senha(senha, _DUMMY_HASH)
            if pendente:
                return None, "pendente", 0
            _registrar_falha_memoria(usuario)
            return None, "invalido", 0

        agora = time.time()
        if row["bloqueado_ate"] > agora:
            espera = max(1, int(math.ceil(row["bloqueado_ate"] - agora)))
            return None, "aguarde", espera

        if not verificar_senha(senha, row["senha_hash"]):
            falhas = row["falhas"] + 1
            bloqueio = agora + 900 if falhas >= 5 else 0
            db.execute(
                "UPDATE usuarios SET falhas = ?, bloqueado_ate = ? WHERE id = ?",
                (0 if falhas >= 5 else falhas, bloqueio, row["id"]),
            )
            atraso = _registrar_falha_memoria(usuario)
            if bloqueio > agora:
                return None, "aguarde", 900
            if atraso > 0:
                return None, "aguarde", atraso
            return None, "invalido", 0

        db.execute("UPDATE usuarios SET falhas = 0, bloqueado_ate = 0 WHERE id = ?", (row["id"],))
        _limpar_falha_memoria(usuario)
        return _conta(row), "ok", 0


def autenticar(username: str, senha: str) -> dict[str, Any] | None:
    conta, status, _ = autenticar_painel(username, senha)
    return conta if status == "ok" else None


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def criar_sessao(usuario_id: int, versao_senha: int) -> str:
    token = secrets.token_urlsafe(32)
    agora = time.time()
    with conectar() as db:
        db.execute("DELETE FROM sessoes WHERE atividade < ?", (agora - 300,))
        db.execute(
            "INSERT INTO sessoes VALUES (?, ?, ?, ?)",
            (_hash_token(token), usuario_id, versao_senha, agora),
        )
    return token


def validar_sessao(token: str | None) -> dict[str, Any] | None:
    if not isinstance(token, str) or not 20 <= len(token) <= 128:
        return None
    with conectar() as db:
        row = db.execute(
            """
            SELECT u.*
            FROM usuarios u
            JOIN sessoes s ON s.usuario_id = u.id
            WHERE s.token_hash = ?
              AND s.atividade > ?
              AND s.versao_senha = u.versao_senha
            """,
            (_hash_token(token), time.time() - 300),
        ).fetchone()
    return _conta(row) if row else None


def tocar_sessao(token: str | None) -> bool:
    if not validar_sessao(token) or token is None:
        return False
    agora = time.time()
    with conectar() as db:
        db.execute(
            "UPDATE sessoes SET atividade = ? WHERE token_hash = ? AND atividade > ?",
            (agora, _hash_token(token), agora - 300),
        )
    return True


def revogar_sessao(token: str | None) -> None:
    if token:
        with conectar() as db:
            db.execute("DELETE FROM sessoes WHERE token_hash = ?", (_hash_token(token),))


def exigir_sessao_ativa(token: str | None, exigir_admin: bool = False) -> dict[str, Any]:
    conta = validar_sessao(token)
    if not conta or (exigir_admin and conta["perfil"] != "admin"):
        raise PermissionError("Sua sessão não permite esta operação.")
    return conta


def exigir_usuario(admin: bool = False, usuario_id: int | None = None) -> dict[str, Any]:
    import streamlit as st

    conta = validar_sessao(st.session_state.get("auth_token"))
    if (
        not conta
        or (admin and conta["perfil"] != "admin")
        or (usuario_id is not None and conta["id"] != usuario_id)
    ):
        raise PermissionError("Sua sessão não permite esta operação.")
    return conta


def trocar_senha(usuario_id: int, senha_atual: str, nova_senha: str) -> bool:
    conta = exigir_usuario(usuario_id=usuario_id)
    validar_senha(nova_senha, username=conta["username"])
    with conectar() as db:
        row = db.execute("SELECT * FROM usuarios WHERE id = ?", (usuario_id,)).fetchone()
        if not row or not verificar_senha(senha_atual, row["senha_hash"]):
            return False
        db.execute(
            """
            UPDATE usuarios
            SET senha_hash = ?, trocar_senha = 0, versao_senha = versao_senha + 1,
                falhas = 0, bloqueado_ate = 0
            WHERE id = ?
            """,
            (hash_senha(nova_senha), usuario_id),
        )
        db.execute("DELETE FROM sessoes WHERE usuario_id = ?", (usuario_id,))
    registrar_evento_seguranca("SENHA_ALTERADA", username=conta["username"], usuario_id=usuario_id)
    return True


def solicitar_recuperacao(username: str) -> None:
    _verificar_limite_taxa("solicitar_recuperacao", limite=15, janela_segundos=60.0)
    try:
        usuario = normalizar_usuario(username)
    except ValueError:
        return
    with conectar() as db:
        row = db.execute("SELECT id FROM usuarios WHERE username = ?", (usuario,)).fetchone()
        if not row:
            return
        pendente = db.execute(
            "SELECT 1 FROM recuperacoes WHERE usuario_id = ? AND status = 'pendente'",
            (row["id"],),
        ).fetchone()
        if not pendente:
            db.execute(
                "INSERT INTO recuperacoes (usuario_id, data) VALUES (?, ?)",
                (row["id"], datetime.now().isoformat()),
            )


def recuperacoes_pendentes(admin_id: int | None = None) -> list[tuple[int, str, datetime]]:
    exigir_usuario(admin=True, usuario_id=admin_id)
    with conectar() as db:
        rows = db.execute(
            """
            SELECT r.id, u.username, r.data
            FROM recuperacoes r
            JOIN usuarios u ON u.id = r.usuario_id
            WHERE r.status = 'pendente'
            ORDER BY r.id
            """
        ).fetchall()
    return [(r["id"], r["username"], datetime.fromisoformat(r["data"])) for r in rows]


def emitir_senha_temporaria(pedido_id: int, admin_id: int) -> str | None:
    exigir_usuario(admin=True, usuario_id=admin_id)
    with conectar() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM recuperacoes WHERE id = ? AND status = 'pendente'",
            (pedido_id,),
        ).fetchone()
        if not row:
            return None
        senha = secrets.token_urlsafe(15)
        db.execute(
            """
            UPDATE usuarios
            SET senha_hash = ?, trocar_senha = 1, versao_senha = versao_senha + 1,
                falhas = 0, bloqueado_ate = 0
            WHERE id = ?
            """,
            (hash_senha(senha), row["usuario_id"]),
        )
        db.execute("DELETE FROM sessoes WHERE usuario_id = ?", (row["usuario_id"],))
        db.execute("UPDATE recuperacoes SET status = 'atendido' WHERE id = ?", (pedido_id,))
    return senha


def cancelar_recuperacao(pedido_id: int, admin_id: int) -> bool:
    exigir_usuario(admin=True, usuario_id=admin_id)
    with conectar() as db:
        cursor = db.execute(
            "UPDATE recuperacoes SET status = 'cancelado' WHERE id = ? AND status = 'pendente'",
            (pedido_id,),
        )
        return bool(cursor.rowcount)


def marcar_guia_visto(usuario_id: int, versao: int) -> None:
    exigir_usuario(usuario_id=usuario_id)
    with conectar() as db:
        db.execute("UPDATE usuarios SET versao_guia = ? WHERE id = ?", (versao, usuario_id))


def preparar_contas() -> None:
    contas_demo = [("ADMINDEMO", "admin"), ("COMPRASDEMO", "usuario")]
    with conectar() as db:
        for username, perfil in contas_demo:
            existe = db.execute("SELECT 1 FROM usuarios WHERE username = ?", (username,)).fetchone()
            if not existe:
                db.execute(
                    "INSERT INTO usuarios (username, senha_hash, perfil) VALUES (?, ?, ?)",
                    (username, hash_senha("Portfolio2026!"), perfil),
                )


preparar_contas()
