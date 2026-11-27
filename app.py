"""
Remanejamento de Estoque: Painel Executivo v3.
Interface Streamlit para planejamento, recomposição de grade e auditoria de transferências.
"""
from __future__ import annotations

from datetime import datetime
from functools import partial
from html import escape
import json
import logging
from pathlib import Path
import re
import time
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

from auditoria import mostrar_auditoria, resumir_pendencias_auditoria
from auth import (
    MIN_SENHA_LEN,
    ThrottleError,
    aprovar_cadastro,
    autenticar_painel,
    cadastros_pendentes,
    cancelar_recuperacao,
    criar_sessao,
    emitir_senha_temporaria,
    exigir_sessao_ativa,
    marcar_guia_visto,
    recuperacoes_pendentes,
    recusar_cadastro,
    registrar_evento_seguranca,
    revogar_sessao,
    solicitar_cadastro,
    solicitar_recuperacao,
    tocar_sessao,
    trocar_senha,
    validar_sessao,
)
from guia import VERSAO_GUIA, etapas_para
from real_data import (
    READ_ONLY,
    buscar_grade_unificada,
    calcular_concentracao_pontas,
    calcular_distribuicao_cadenciada,
    candidatos_busca_catalogo,
    carregar_dados_do_banco,
    carregar_dados_para_editor,
    carregar_estoque_relatorio,
    carregar_solicitacoes_relatorio,
    gerar_relatorio_excel,
    gerar_transferencia_concentracao,
    gravar_novas_solicitacoes,
    obter_ultima_atualizacao_banco,
    opcoes_produtos,
)
from session_bridge import COOKIE, acompanhar_navegador, ensure_bridge

logger_app = logging.getLogger("portfolio.app")

st.set_page_config(
    page_title="Remanejamento · Operações",
    page_icon=":material/sync_alt:",
    layout="wide",
    initial_sidebar_state="collapsed",
)

_CSS_NAME_RE = re.compile(r"[A-Za-z0-9._-]+\.css\Z", re.ASCII)


@st.cache_resource(show_spinner=False)
def _carregar_recursos_css() -> tuple[str, list[str]]:
    blocos_css: list[str] = []
    nomes_lazy: list[str] = []
    css_local = Path(__file__).parent / "antigravity.css"
    if css_local.exists():
        blocos_css.append(css_local.read_text(encoding="utf-8"))
    st_css_dir = Path(st.__file__).parent / "static" / "static" / "css"
    if st_css_dir.exists():
        for arq in sorted(st_css_dir.glob("*.css")):
            if not arq.name.startswith("index.") and _CSS_NAME_RE.fullmatch(arq.name):
                blocos_css.append(arq.read_text(encoding="utf-8"))
                nomes_lazy.append(arq.name)
    return "\n".join(blocos_css), nomes_lazy


css_combinado, css_lazy_nomes = _carregar_recursos_css()
if css_combinado:
    st.markdown(f"<style>{css_combinado}</style>", unsafe_allow_html=True)

st.html(
    f"""
    <style>
    div[data-testid="stHtml"]:has(#vite-css-preload-guard) {{
        display: none !important;
        margin: 0 !important;
        padding: 0 !important;
        height: 0 !important;
    }}
    </style>
    <script id="vite-css-preload-guard">
    (function() {{
        if (!window._vitePreloadGuardBound) {{
            window._vitePreloadGuardBound = true;
            window.addEventListener("vite:preloadError", function(event) {{
                event.preventDefault();
            }});
        }}
        var cssFiles = {json.dumps(css_lazy_nomes)};
        cssFiles.forEach(function(name) {{
            var href = new URL("/static/css/" + name, window.location.origin).href;
            var exists = false;
            var links = document.getElementsByTagName("link");
            for (var i = 0; i < links.length; i++) {{
                if (links[i].href === href && links[i].rel === "stylesheet") {{
                    exists = true;
                    break;
                }}
            }}
            if (!exists) {{
                var link = document.createElement("link");
                link.rel = "stylesheet";
                link.crossOrigin = "";
                link.href = href;
                document.head.appendChild(link);
            }}
        }});
    }})();
    </script>
    """,
    unsafe_allow_javascript=True,
)

ensure_bridge()
for chave, padrao in {
    "usuario_id": None,
    "versao_senha": None,
    "usuario_nome": None,
    "tipo_acesso": None,
    "auth_token": None,
    "cookie_pending": False,
    "chave_editor": 0,
    "df_catalogo": pd.DataFrame(),
    "sugestoes_temp": None,
    "sugestoes_pontas_temp": None,
    "confirmacao_solicitacao": None,
    "mostrar_dialogo_confirmacao": False,
}.items():
    if chave not in st.session_state:
        st.session_state[chave] = padrao


def _encerrar_sessao_segura() -> None:
    """Revoga a sessão no banco e limpa estado/cookie local."""
    token_atual = st.session_state.get("auth_token")
    try:
        if token_atual:
            revogar_sessao(token_atual)
    except Exception:
        logger_app.exception("Falha ao revogar sessão durante desconexão.")
    finally:
        st.session_state.clear()
        st.session_state["_forcar_limpeza_cookie"] = True


forcar_limpeza_cookie = bool(st.session_state.pop("_forcar_limpeza_cookie", False))

if not st.session_state["auth_token"] and not forcar_limpeza_cookie:
    token_cookie = st.context.cookies.get(COOKIE)
    if token_cookie:
        try:
            conta = validar_sessao(token_cookie)
        except Exception:
            st.error("Não foi possível validar sua sessão no banco local.")
            st.stop()
        if conta:
            st.session_state["auth_token"] = token_cookie
            st.session_state["usuario_id"] = conta["id"]
            st.session_state["versao_senha"] = conta["versao_senha"]

conta = None


def _renovar_atividade_sessao() -> None:
    """Renova a atividade da sessão no banco no máximo a cada 45s de uso real."""
    token = st.session_state.get("auth_token")
    if not token:
        return
    agora = time.monotonic()
    if (agora - st.session_state.get("_ultimo_touch_ts", 0.0)) < 45:
        return
    try:
        ativa = tocar_sessao(token)
    except Exception:
        return
    if not ativa:
        st.session_state.clear()
        st.session_state["_forcar_limpeza_cookie"] = True
        st.rerun(scope="app")
    st.session_state["_ultimo_touch_ts"] = agora


if st.session_state["auth_token"]:
    agora_ts = time.monotonic()
    conta_cache = st.session_state.get("_conta_cache")
    ultima_validacao = st.session_state.get("_ultima_validacao_ts", 0.0)
    if conta_cache and (agora_ts - ultima_validacao) < 15:
        conta = conta_cache
    else:
        try:
            conta = validar_sessao(st.session_state["auth_token"])
        except Exception:
            st.error("Não foi possível validar sua sessão no banco local.")
            st.stop()
        if not conta:
            st.session_state.clear()
            st.session_state["_forcar_limpeza_cookie"] = True
            st.rerun()
        st.session_state["_conta_cache"] = conta
        st.session_state["_ultima_validacao_ts"] = agora_ts

    _renovar_atividade_sessao()
    st.session_state["usuario_id"] = conta["id"]
    st.session_state["versao_senha"] = conta["versao_senha"]
    st.session_state["usuario_nome"] = conta["username"]
    st.session_state["tipo_acesso"] = conta["perfil"]
else:
    st.session_state["usuario_id"] = None
    st.session_state["usuario_nome"] = None
    st.session_state["tipo_acesso"] = None

resultado_cookie = acompanhar_navegador(
    action="set"
    if st.session_state["cookie_pending"]
    else ("watch" if st.session_state["auth_token"] else "clear"),
    token=st.session_state["auth_token"] if st.session_state["auth_token"] else None,
    logged_in=bool(st.session_state["auth_token"]),
)
if resultado_cookie.cookie_ready in (True, False):
    st.session_state["cookie_pending"] = False
if resultado_cookie.expired:
    st.session_state.clear()
    st.session_state["_forcar_limpeza_cookie"] = True
    st.rerun()


@st.cache_data(ttl=60, show_spinner=False)
def _listar_cadastros_pendentes(admin_id: int):
    return cadastros_pendentes(admin_id)


@st.cache_data(ttl=60, show_spinner=False)
def _listar_recuperacoes_pendentes(admin_id: int):
    return recuperacoes_pendentes(admin_id)


@st.fragment(run_every="60s")
def verificar_ociosidade():
    token = st.session_state.get("auth_token")
    if not token:
        return
    if (time.monotonic() - st.session_state.get("_ultima_validacao_ts", 0.0)) < 55:
        return
    conta_atual = validar_sessao(token)
    if not conta_atual:
        st.session_state.clear()
        st.session_state["_forcar_limpeza_cookie"] = True
        st.rerun(scope="app")
    st.session_state["_conta_cache"] = conta_atual
    st.session_state["_ultima_validacao_ts"] = time.monotonic()


if st.session_state["auth_token"]:
    verificar_ociosidade()


def _iniciar_sessao_conta(dados_conta: dict) -> None:
    st.session_state["auth_token"] = criar_sessao(dados_conta["id"], dados_conta["versao_senha"])
    st.session_state["cookie_pending"] = True
    st.session_state["usuario_id"] = dados_conta["id"]
    st.session_state["versao_senha"] = dados_conta["versao_senha"]
    st.session_state["usuario_nome"] = dados_conta["username"]
    st.session_state["tipo_acesso"] = dados_conta["perfil"]
    st.rerun()


if not st.session_state["usuario_id"]:
    st.html(
        """
        <div class="app-header"><div class="brand">
          <div class="brand-logo-frame">
            <span style="font-size:32px;color:#ea5e39" aria-label="Remanejamento">⇄</span>
          </div><div><span class="eyebrow">Portfólio</span>
          <h1>Remanejamento de estoque</h1>
          <span class="subtitle">Acesse sua conta para explorar os fluxos com dados sintéticos.</span></div>
        </div></div>
        """
    )
    _, coluna_login, _ = st.columns([1, 1.4, 1])
    with coluna_login:
        st.caption("Contas locais de demonstração: ADMINDEMO ou COMPRASDEMO (senha inicial: Portfolio2026!).")
        aba_entrar, aba_cadastro, aba_recuperar = st.tabs(
            ["Entrar", "Solicitar cadastro", "Esqueci a senha"]
        )
        with aba_entrar:
            with st.form("form_entrar", enter_to_submit=False):
                usuario = st.text_input("Nome de usuário", max_chars=32, autocomplete="username")
                senha = st.text_input("Senha", type="password", max_chars=128, autocomplete="current-password")
                entrar = st.form_submit_button("Acessar painel", type="primary", width="stretch")
            if entrar:
                try:
                    conta_login, status_login, espera_seg = autenticar_painel(usuario, senha)
                except ThrottleError as erro_thr:
                    st.warning(str(erro_thr))
                except Exception:
                    st.error("Não foi possível acessar o banco local. Tente novamente.")
                else:
                    if status_login == "ok" and conta_login:
                        _iniciar_sessao_conta(conta_login)
                    elif status_login == "pendente":
                        st.warning(
                            "Sua solicitação de cadastro ainda aguarda aprovação de um administrador."
                        )
                    elif status_login == "aguarde":
                        st.warning(
                            f"Muitas tentativas recentes. Aguarde {espera_seg}s antes de tentar novamente."
                        )
                    else:
                        st.error("Usuário ou senha inválidos. Se necessário, solicite a recuperação.")

            st.caption("Acesso rápido para demonstração:")
            col_demo_admin, col_demo_compras = st.columns(2)
            with col_demo_admin:
                if st.button("Entrar como Admin", key="btn_demo_admin", width="stretch"):
                    conta_demo, status_demo, _ = autenticar_painel("ADMINDEMO", "Portfolio2026!")
                    if status_demo == "ok" and conta_demo:
                        _iniciar_sessao_conta(conta_demo)
                    else:
                        st.info("A senha padrão de ADMINDEMO foi alterada. Use o formulário acima.")
            with col_demo_compras:
                if st.button("Entrar como Compras", key="btn_demo_compras", width="stretch"):
                    conta_demo, status_demo, _ = autenticar_painel("COMPRASDEMO", "Portfolio2026!")
                    if status_demo == "ok" and conta_demo:
                        _iniciar_sessao_conta(conta_demo)
                    else:
                        st.info("A senha padrão de COMPRASDEMO foi alterada. Use o formulário acima.")

        with aba_cadastro:
            st.caption(
                "Solicite seu acesso informando seus dados. Um administrador (como ADMINDEMO) "
                "aprova ou recusa o pedido diretamente na barra lateral."
            )
            with st.form("form_cadastro", enter_to_submit=False):
                nome_solicitante = st.text_input(
                    "Seu nome completo e filial/setor",
                    max_chars=100,
                    placeholder="Ex.: Maria Silva — Matriz / Compras",
                )
                novo_usuario = st.text_input(
                    "Escolha seu nome de usuário", max_chars=32, autocomplete="username"
                )
                nova_senha = st.text_input(
                    f"Crie uma senha (mínimo {MIN_SENHA_LEN} caracteres, letras e números)",
                    type="password",
                    max_chars=128,
                    autocomplete="new-password",
                )
                confirmar = st.text_input(
                    "Confirme a senha",
                    type="password",
                    max_chars=128,
                    autocomplete="new-password",
                )
                criar = st.form_submit_button(
                    "Enviar solicitação de cadastro", type="primary", width="stretch"
                )
            if criar:
                if nova_senha != confirmar:
                    st.error("As senhas não conferem.")
                else:
                    try:
                        solicitar_cadastro(novo_usuario, nome_solicitante, nova_senha)
                    except ThrottleError as erro_thr:
                        st.warning(str(erro_thr))
                    except ValueError as erro:
                        st.error(str(erro))
                    except Exception:
                        st.error("Não foi possível registrar sua solicitação no banco local.")
                    else:
                        _listar_cadastros_pendentes.clear()
                        st.success(
                            "Solicitação enviada! Entre como ADMINDEMO para aprovar na barra lateral."
                        )

        with aba_recuperar:
            st.caption(
                "Informe seu nome de usuário. Um administrador precisará confirmar sua identidade e liberar uma senha temporária."
            )
            with st.form("form_recuperar"):
                recuperar_usuario = st.text_input("Nome de usuário para recuperar", max_chars=32)
                solicitar = st.form_submit_button("Solicitar recuperação", width="stretch")
            if solicitar:
                try:
                    solicitar_recuperacao(recuperar_usuario)
                except ThrottleError as erro_thr:
                    st.warning(str(erro_thr))
                except Exception:
                    st.error("Não foi possível registrar o pedido agora.")
                else:
                    _listar_recuperacoes_pendentes.clear()
                    st.info("Se a conta existir, o pedido ficará disponível para um administrador.")
    st.stop()

if conta["trocar_senha"]:
    st.subheader("Defina uma nova senha")
    st.write("Sua conta está usando uma senha temporária. Troque-a antes de acessar o painel.")
    with st.form("form_troca_obrigatoria", enter_to_submit=False):
        senha_atual = st.text_input("Senha atual ou temporária", type="password", max_chars=128)
        nova_senha = st.text_input(
            f"Nova senha (mínimo {MIN_SENHA_LEN} caracteres, letras e números)",
            type="password",
            max_chars=128,
        )
        confirmar = st.text_input("Confirme a nova senha", type="password", max_chars=128)
        salvar = st.form_submit_button("Salvar nova senha", type="primary")
    if salvar:
        if nova_senha != confirmar:
            st.error("As senhas não conferem.")
        else:
            try:
                alterada = trocar_senha(st.session_state["usuario_id"], senha_atual, nova_senha)
            except ValueError as erro:
                st.error(str(erro))
            except Exception:
                st.error("Não foi possível atualizar a senha.")
            else:
                if alterada:
                    revogar_sessao(st.session_state["auth_token"])
                    st.session_state["versao_senha"] += 1
                    st.session_state["auth_token"] = criar_sessao(
                        st.session_state["usuario_id"], st.session_state["versao_senha"]
                    )
                    st.session_state["cookie_pending"] = True
                    st.session_state.pop("_conta_cache", None)
                    st.rerun()
                else:
                    st.error("Senha atual incorreta.")
    if st.button("Desconectar", key="sair_troca_senha"):
        _encerrar_sessao_segura()
        st.rerun()
    st.stop()

df_sugestoes, df_reais, df_produtos, df_filiais, _ = carregar_dados_do_banco()
if df_filiais.empty:
    st.error("Não foi possível carregar as filiais do banco. Verifique a conexão e atualize a página.")
    st.stop()
MAPA_NOMES_FILIAIS = dict(zip(df_filiais["FilialID"].astype(int), df_filiais["Nome_filial"]))
opcoes_lojas = df_filiais["Nome_filial"].tolist()
id_por_nome = {nome: filial_id for filial_id, nome in MAPA_NOMES_FILIAIS.items()}


def filial_id(nome: str) -> int:
    return id_por_nome[nome]


def bytes_relatorio_periodo(data_inicial, data_final, token, filiais):
    conta_atual = exigir_sessao_ativa(token, exigir_admin=True)
    solicitacoes = carregar_solicitacoes_relatorio(data_inicial, data_final)
    kpis = carregar_estoque_relatorio()
    conteudo = gerar_relatorio_excel(solicitacoes, kpis, filiais).getvalue()
    registrar_evento_seguranca(
        "RELATORIO_EXPORTADO",
        username=conta_atual["username"],
        usuario_id=conta_atual["id"],
        detalhe=f"{data_inicial.isoformat()}..{data_final.isoformat()}",
    )
    return conteudo


def buscar_sugestoes_catalogo(termo: str, max_sugestoes: int = 5, ja_selecionados=None):
    if not termo or len(str(termo).strip()) < 3:
        return []
    termo_limpo = str(termo).strip()[:80].lower()
    ja_sel = set(ja_selecionados or [])
    candidatos = candidatos_busca_catalogo(termo_limpo, max_sugestoes + len(ja_sel))
    sugestoes = []
    for cand in candidatos:
        cod = cand["codigo"]
        if cod in ja_sel:
            continue
        desc_limpa = re.sub(r"^\d+\s*[-_]\s*", "", cand["descricao"])
        marca = cand["marca"]
        label_curto = f"{cod} — {desc_limpa[:32]}" + (f" ({marca})" if marca else "")
        sugestoes.append(
            {
                "codigo": cod,
                "descricao": desc_limpa,
                "marca": marca,
                "label": label_curto,
            }
        )
        if len(sugestoes) >= max_sugestoes:
            break
    return sugestoes


def adicionar_modelo_catalogo(codigo: str, label: str | None = None) -> None:
    codigo_str = str(codigo).strip()
    if "modelos_selecionados" not in st.session_state:
        st.session_state["modelos_selecionados"] = []
    if not any(item["codigo"] == codigo_str for item in st.session_state["modelos_selecionados"]):
        st.session_state["modelos_selecionados"].append(
            {"codigo": codigo_str, "label": label or codigo_str}
        )
    st.session_state.pop("pills_modelos_catalogo", None)
    st.session_state["busca_catalogo"] = ""


def limpar_busca_catalogo() -> None:
    st.session_state["df_catalogo"] = pd.DataFrame()
    st.session_state["modelos_selecionados"] = []
    st.session_state["busca_catalogo"] = ""
    st.session_state.pop("pills_modelos_catalogo", None)
    st.session_state["filtros_pesquisados"] = None
    st.session_state["chave_editor"] += 1


def limpar_selecao_modelos() -> None:
    st.session_state["modelos_selecionados"] = []
    st.session_state["df_catalogo"] = pd.DataFrame()
    st.session_state.pop("pills_modelos_catalogo", None)
    st.session_state["filtros_pesquisados"] = None
    st.session_state["chave_editor"] += 1


def definir_selecao_catalogo(selecionar: bool) -> None:
    catalogo = st.session_state["df_catalogo"].copy()
    if catalogo.empty:
        return
    if "Selecionar" in catalogo.columns:
        catalogo["Selecionar"] = selecionar
        catalogo = catalogo[["Selecionar", *[col for col in catalogo.columns if col != "Selecionar"]]]
    else:
        catalogo.insert(0, "Selecionar", selecionar)
    st.session_state["df_catalogo"] = catalogo
    st.session_state["chave_editor"] += 1


def registrar_solicitacoes(sugestoes) -> None:
    with st.spinner("Registrando solicitações..."):
        try:
            n, ignorados = gravar_novas_solicitacoes(
                sugestoes,
                st.session_state["usuario_nome"],
                df_produtos,
                token=st.session_state.get("auth_token"),
            )
        except Exception as erro:
            st.error(f"Não foi possível registrar: {erro}")
            st.stop()
        st.session_state["sugestoes_temp"] = None
        if n:
            definir_selecao_catalogo(False)
        st.session_state["confirmacao_solicitacao"] = {"registradas": n, "ignoradas": ignorados}
        st.session_state["mostrar_dialogo_confirmacao"] = True
    st.rerun()


def texto_confirmacao_solicitacao(resultado: dict) -> str:
    registradas = resultado["registradas"]
    ignoradas = resultado["ignoradas"]
    if registradas == 1:
        mensagem = "1 solicitação registrada com sucesso."
    elif registradas > 1:
        mensagem = f"{registradas} solicitações registradas com sucesso."
    elif ignoradas == 1:
        mensagem = "A transferência já está pendente. Nenhuma nova solicitação foi registrada."
    elif ignoradas > 1:
        mensagem = f"As {ignoradas} transferências já estão pendentes. Nenhuma nova solicitação foi registrada."
    else:
        mensagem = "Nenhuma solicitação foi registrada. Revise as quantidades e as filiais."
    if registradas and ignoradas == 1:
        mensagem += " Uma transferência já estava pendente e não foi registrada novamente."
    elif registradas and ignoradas > 1:
        mensagem += f" {ignoradas} transferências já estavam pendentes e não foram registradas novamente."
    return mensagem


@st.dialog("Resultado da solicitação")
def dialog_resultado_solicitacao(resultado):
    mensagem = texto_confirmacao_solicitacao(resultado)
    if resultado["registradas"]:
        st.success(mensagem, icon=":material/check_circle:")
    else:
        st.warning(mensagem, icon=":material/info:")
    if st.button("Entendi", type="primary", width="stretch"):
        st.rerun()


@st.dialog("Revisar transferências")
def dialog_confirmar(sugestoes):
    df_rev = pd.DataFrame(sugestoes)
    df_rev = df_rev.merge(df_produtos[["SKU", "Desc_prod"]], on="SKU", how="left")
    df_rev["Origem"] = df_rev["Filial_Origem_ID"].map(MAPA_NOMES_FILIAIS)
    df_rev["Destino"] = df_rev["Filial_Destino_ID"].map(MAPA_NOMES_FILIAIS)

    total = int(df_rev["Quantidade"].sum())
    st.write(f"Confira as {len(sugestoes)} transferências ({total} peças) antes de registrar.")
    if READ_ONLY:
        st.info("O registro está desativado neste ambiente.")

    st.dataframe(
        df_rev[["Desc_prod", "Origem", "Destino", "Quantidade", "Motivo"]].rename(
            columns={"Desc_prod": "Produto"}
        ),
        hide_index=True,
    )

    c1, c2 = st.columns(2)
    with c1:
        if st.button("Registrar solicitações", type="primary", icon=":material/check:", disabled=READ_ONLY):
            registrar_solicitacoes(sugestoes)
    with c2:
        if st.button("Voltar", icon=":material/arrow_back:"):
            st.rerun()


@st.dialog("Confirmar transferência de pontas")
def dialog_pontas(sugestoes):
    try:
        exigir_sessao_ativa(st.session_state.get("auth_token"), exigir_admin=True)
    except PermissionError as erro_perm:
        st.error(str(erro_perm))
        return
    total = sum(i["Quantidade"] for i in sugestoes)
    st.write(f"Serão registradas {len(sugestoes)} transferências de pontas, com {total} peças entre as filiais.")
    if READ_ONLY:
        st.info("O registro está desativado neste ambiente.")

    c1, c2 = st.columns(2)
    with c1:
        if st.button("Registrar transferências", type="primary", icon=":material/done_all:", disabled=READ_ONLY):
            with st.spinner("Registrando transferências..."):
                try:
                    n, ignorados = gravar_novas_solicitacoes(
                        sugestoes,
                        st.session_state["usuario_nome"],
                        df_produtos,
                        pontas=True,
                        token=st.session_state.get("auth_token"),
                    )
                except Exception as erro:
                    st.error(f"Não foi possível registrar: {erro}")
                    st.stop()
                st.session_state["sugestoes_pontas_temp"] = None
            st.toast(f"{n} solicitações registradas; {ignorados} já pendentes", icon=":material/check_circle:")
            st.rerun()
    with c2:
        if st.button("Descartar sugestões"):
            st.session_state["sugestoes_pontas_temp"] = None
            st.rerun()


perfil = "Admin" if st.session_state["tipo_acesso"] == "admin" else "Compras"
nome = escape(st.session_state["usuario_nome"].title())
ultima_att = obter_ultima_atualizacao_banco()
texto_status_banco = (
    f"Dados sintéticos · {ultima_att:%d/%m/%Y} às {ultima_att:%H:%M}"
    if isinstance(ultima_att, datetime)
    else "Dados sintéticos"
)
if READ_ONLY:
    texto_status_banco = f"Somente leitura · {texto_status_banco}"

st.html(
    f"""
    <div class="app-header">
        <div class="brand">
            <div class="brand-logo-frame">
                <span style="font-size:32px;color:#ea5e39" aria-label="Remanejamento">⇄</span>
            </div>
            <div>
                <span class="eyebrow">{len(df_filiais)} Filiais</span>
                <h1>Remanejamento de estoque</h1>
                <span class="subtitle">Planeje transferências, acompanhe solicitações e recomponha pontas de grade.</span>
            </div>
        </div>
        <div class="meta">
            <span class="demo-chip">Portfólio</span>
            <div class="status-chip"><span class="dot"></span> {escape(texto_status_banco)}</div>
            <div class="user-chip">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">
                    <circle cx="12" cy="8" r="3.5"/><path d="M5 20c.7-3.5 3.1-5.2 7-5.2s6.3 1.7 7 5.2"/>
                </svg>
                {nome} · {perfil}
            </div>
        </div>
    </div>
    """
)

is_admin = st.session_state["tipo_acesso"] == "admin"
opcoes_navegacao = (
    ["Transferências", "Transferência de Pontas", "Auditoria"]
    if is_admin
    else ["Transferências", "Auditoria"]
)
if st.session_state.get("nav_principal") not in (None, *opcoes_navegacao):
    st.session_state.pop("nav_principal", None)

aba = st.segmented_control(
    "nav",
    options=opcoes_navegacao,
    default="Transferências",
    label_visibility="collapsed",
    key="nav_principal",
)


def cabecalho_transferencias() -> None:
    st.html(
        """
        <div class="page-intro">
            <div class="eyebrow">01 / Planejamento</div>
            <h2>Planejar transferências</h2>
            <p>Selecione produtos na tabela para montar um plano de transferência entre filiais.</p>
        </div>
        """
    )

    confirmacao = st.session_state.get("confirmacao_solicitacao")
    if confirmacao:
        mensagem = texto_confirmacao_solicitacao(confirmacao)
        if confirmacao["registradas"]:
            st.success(mensagem, icon=":material/check_circle:")
        else:
            st.warning(mensagem, icon=":material/info:")
        if st.session_state.pop("mostrar_dialogo_confirmacao", False):
            dialog_resultado_solicitacao(confirmacao)

    resumo_aud = resumir_pendencias_auditoria(df_sugestoes, df_reais)
    fmt_int = lambda v: f"{v:,}".replace(",", ".")

    st.html(
        f"""
        <div class="kpi-grid">
            <div class="kpi-card">
                <div class="label">Total de SKUs</div>
                <div class="value">{len(df_produtos)}</div>
                <div class="delta">{len(opcoes_produtos("Secao"))} departamentos</div>
            </div>
            <div class="kpi-card">
                <div class="label">Filiais</div>
                <div class="value">{len(df_filiais)}</div>
                <div class="delta">Filiais ativas</div>
            </div>
            <div class="kpi-card">
                <div class="label">Solicitações registradas</div>
                <div class="value">{fmt_int(resumo_aud["tot_linhas"])}</div>
                <div class="delta">{fmt_int(resumo_aud["tot_linhas"])} itens ({fmt_int(resumo_aud["tot_pecas"])} peças) · últimos 30 dias</div>
            </div>
            <div class="kpi-card">
                <div class="label">Solicitações pendentes</div>
                <div class="value">{fmt_int(resumo_aud["pend_linhas"])}</div>
                <div class="delta">{fmt_int(resumo_aud["pend_linhas"])} itens ({fmt_int(resumo_aud["pend_pecas"])} peças) · últimos 30 dias</div>
            </div>
        </div>
        """
    )


@st.fragment
def painel_transferencias() -> None:
    _renovar_atividade_sessao()
    st.html('<div class="section-title">Filtros</div>')

    with st.expander("Filtros avançados"):
        setores = opcoes_produtos("Secao")
        setor = st.selectbox("Setor", ["Todos"] + setores, key="filtro_setor_catalogo")
        cf1, cf2, cf3 = st.columns(3)
        with cf1:
            categoria = st.selectbox(
                "Categoria",
                ["Todas"] + opcoes_produtos("Categoria", setor),
                key="filtro_categoria_catalogo",
            )
        with cf2:
            subgrupo = st.selectbox(
                "Subgrupo",
                ["Todos"] + opcoes_produtos("Subgrupo", setor),
                key="filtro_subgrupo_catalogo",
            )
        with cf3:
            marca = st.selectbox(
                "Marca",
                ["Todas"] + opcoes_produtos("Marca", setor),
                key="filtro_marca_catalogo",
            )

    if "modelos_selecionados" not in st.session_state:
        st.session_state["modelos_selecionados"] = []

    col_busca, col_pesquisar, col_limpar = st.columns([3, 1, 1], vertical_alignment="bottom")
    with col_busca:
        termo = st.text_input(
            "Busca",
            placeholder="Digite o código pai, SKU, produto ou cole múltiplos códigos...",
            max_chars=2000,
            label_visibility="collapsed",
            key="busca_catalogo",
        )
    with col_pesquisar:
        pesquisar = st.button("Pesquisar", type="primary", icon=":material/search:", width="stretch")
    with col_limpar:
        st.button(
            "Limpar resultado",
            icon=":material/filter_alt_off:",
            width="stretch",
            on_click=limpar_busca_catalogo,
        )

    st.html(
        """
        <style>
        div[data-testid="stHtml"]:has(#live-search-script) {
            display: none !important;
            margin: 0 !important;
            padding: 0 !important;
            height: 0 !important;
        }
        </style>
        <script id="live-search-script">
        (function() {
            function bindLiveSearch() {
                const input = document.querySelector('input[aria-label="Busca"]');
                if (!input || input.dataset.liveSearchBound === "true") return;
                input.dataset.liveSearchBound = "true";

                let debounceTimer = null;
                let lastDispatched = input.value.trim();

                input.addEventListener('input', () => {
                    clearTimeout(debounceTimer);
                    const current = input.value.trim();
                    if (current.length >= 3 && current !== lastDispatched) {
                        debounceTimer = setTimeout(() => {
                            lastDispatched = current;
                            const evEnter = new KeyboardEvent('keydown', {
                                key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true
                            });
                            const evKeyPress = new KeyboardEvent('keypress', {
                                key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true
                            });
                            input.dispatchEvent(evEnter);
                            input.dispatchEvent(evKeyPress);
                            input.blur();
                            input.focus();
                        }, 400);
                    }
                });
            }

            bindLiveSearch();
            if (!window._liveSearchObserver) {
                window._liveSearchObserver = new MutationObserver(() => bindLiveSearch());
                window._liveSearchObserver.observe(document.body, { childList: true, subtree: true });
            }
        })();
        </script>
        """,
        unsafe_allow_javascript=True,
    )

    termo_digitado = st.session_state.get("busca_catalogo", "").strip()
    ja_sel = {item["codigo"] for item in st.session_state["modelos_selecionados"]}

    if len(termo_digitado) >= 3:
        sugestoes_cat = buscar_sugestoes_catalogo(
            termo_digitado, max_sugestoes=5, ja_selecionados=ja_sel
        )
        if sugestoes_cat:
            with st.container(border=True):
                st.caption("Sugestões encontradas (clique em Adicionar para acumular na pesquisa):")
                for idx, sug in enumerate(sugestoes_cat):
                    c_sug_info, c_sug_btn = st.columns([4.5, 1.3], vertical_alignment="center")
                    with c_sug_info:
                        st.markdown(
                            f"**{sug['codigo']}** — {sug['descricao']} "
                            + (f"*(Marca: {sug['marca']})*" if sug["marca"] else "")
                        )
                    with c_sug_btn:
                        st.button(
                            "Adicionar",
                            key=f"btn_add_sug_{sug['codigo']}_{idx}",
                            icon=":material/add_circle:",
                            width="stretch",
                            on_click=adicionar_modelo_catalogo,
                            args=(sug["codigo"], sug["label"]),
                        )

    if st.session_state["modelos_selecionados"]:
        col_lbl, _, col_clr = st.columns([3, 1, 1], vertical_alignment="center")
        with col_lbl:
            st.caption(f"**{len(st.session_state['modelos_selecionados'])} produto(s) na lista para pesquisa:**")
        with col_clr:
            st.button(
                "Limpar lista",
                icon=":material/close:",
                key="btn_limpar_sel_modelos",
                width="stretch",
                on_click=limpar_selecao_modelos,
            )

        opcoes_chips = [item["label"] for item in st.session_state["modelos_selecionados"]]
        restantes = st.pills(
            "Itens selecionados",
            options=opcoes_chips,
            default=opcoes_chips,
            selection_mode="multi",
            label_visibility="collapsed",
            key="pills_modelos_catalogo",
        )
        if restantes is not None and set(restantes) != set(opcoes_chips):
            st.session_state["modelos_selecionados"] = [
                item for item in st.session_state["modelos_selecionados"] if item["label"] in restantes
            ]
            st.session_state.pop("pills_modelos_catalogo", None)
            st.rerun(scope="fragment")

    codigos_acumulados = [item["codigo"] for item in st.session_state["modelos_selecionados"]]

    if pesquisar:
        termo_atual = termo.strip()
        termo_busca_final = list(codigos_acumulados)
        if termo_atual:
            tokens_digitados = [t.strip() for t in re.split(r"[\s,;\n]+", termo_atual) if t.strip()]
            for tok in tokens_digitados:
                if tok not in termo_busca_final:
                    termo_busca_final.append(tok)

        termo_param = termo_busca_final if termo_busca_final else ""
        with st.spinner("Consultando estoque atual..."):
            st.session_state["df_catalogo"] = buscar_grade_unificada(
                setor, categoria, marca, subgrupo, termo_param
            )
        st.session_state["filtros_pesquisados"] = (
            setor,
            categoria,
            marca,
            subgrupo,
            tuple(sorted(termo_busca_final if termo_busca_final else [termo_atual])),
        )
        st.session_state["chave_editor"] += 1

    df_cat = st.session_state["df_catalogo"].copy()
    if not df_cat.empty:
        if "Selecionar" not in df_cat.columns:
            df_cat.insert(0, "Selecionar", False)
        else:
            df_cat = df_cat[["Selecionar", *[col for col in df_cat.columns if col != "Selecionar"]]]

    st.html('<div class="section-title">Estoque por filial</div>')

    if df_cat.empty:
        mensagem = (
            "Nenhum produto encontrado com esses filtros."
            if st.session_state.get("filtros_pesquisados")
            else "Use Pesquisar para consultar o estoque atual."
        )
        st.info(mensagem, icon=":material/search:")
        skus_sel = []
    else:
        total_col, selecionar_col, desmarcar_col = st.columns(
            [3, 1.35, 1.35], vertical_alignment="center"
        )
        with total_col:
            st.caption(f"{len(df_cat)} SKUs no resultado")
        with selecionar_col:
            st.button(
                "Selecionar todos",
                icon=":material/check_box:",
                width="stretch",
                on_click=definir_selecao_catalogo,
                args=(True,),
            )
        with desmarcar_col:
            st.button(
                "Desmarcar todos",
                icon=":material/check_box_outline_blank:",
                width="stretch",
                on_click=definir_selecao_catalogo,
                args=(False,),
            )

        col_cfg = {
            "Selecionar": st.column_config.CheckboxColumn("", help="Marque para transferir"),
            "SKU": st.column_config.TextColumn("SKU", disabled=True),
            "Modelo": st.column_config.TextColumn("Modelo", disabled=True),
            "Produto": st.column_config.TextColumn("Produto", disabled=True, width="large"),
            "Cor": st.column_config.TextColumn("Cor", disabled=True),
            "Tamanho": st.column_config.TextColumn("Tam", disabled=True),
        }
        df_cat_visivel = df_cat.drop(columns=["Estoque Total"], errors="ignore")
        for lj in [c for c in df_cat_visivel.columns if c not in col_cfg and c != "Selecionar"]:
            col_cfg[lj] = st.column_config.NumberColumn(lj, format="%d", disabled=True)

        edited = st.data_editor(
            df_cat_visivel,
            column_config=col_cfg,
            disabled=[c for c in df_cat_visivel.columns if c != "Selecionar"],
            hide_index=True,
            height=340,
            key=f"grid_{st.session_state['chave_editor']}",
        )
        skus_sel = edited[edited["Selecionar"] == True]["SKU"].tolist()
        st.caption(f"{len(skus_sel)} de {len(df_cat)} SKUs selecionados")

    if not skus_sel:
        st.caption("Selecione produtos na tabela para planejar a transferência.")
    else:
        st.divider()
        st.html(f'<div class="section-title">Plano de transferência · {len(skus_sel)} SKUs selecionados</div>')

        estrategia = st.segmented_control(
            "Estratégia",
            ["Manual", "Concentrar", "Distribuir"],
            default="Concentrar",
            label_visibility="collapsed",
            key="estrategia_seg",
        )

        sugestoes = []
        erro = False

        if estrategia == "Concentrar":
            st.caption("Concentra o saldo na filial escolhida como polo de maior giro.")
            c1, c2 = st.columns(2)
            with c1:
                sel_or = st.selectbox("Origem", ["Toda a rede"] + opcoes_lojas, key="conc_origem")
                id_or = None if "Toda" in sel_or else filial_id(sel_or)
            with c2:
                sel_dest = st.selectbox("Destino", opcoes_lojas, key="conc_destino")
                id_dest = filial_id(sel_dest)

            if id_or and id_or == id_dest:
                st.error("Escolha filiais diferentes para origem e destino.", icon=":material/error:")
                erro = True
            else:
                sugestoes = gerar_transferencia_concentracao(skus_sel, id_dest, id_or)

        elif estrategia == "Distribuir":
            st.caption("Usa o giro dos últimos 60 dias e a cobertura em dias para equilibrar o estoque.")
            with st.expander("Parâmetros", expanded=True, icon=":material/tune:"):
                p1, p2 = st.columns(2)
                with p1:
                    est_min = st.number_input("Estoque Mínimo", min_value=0, value=4, key="dist_min")
                    dias_alerta = st.number_input(
                        "Alerta de falta (dias)", min_value=1, value=10, key="dist_alerta"
                    )
                with p2:
                    lote = st.number_input("Envio mínimo (peças)", min_value=1, value=2, key="dist_lote")
                    dias_alvo = st.number_input(
                        "Meta de abastecimento (dias)", min_value=1, value=25, key="dist_alvo"
                    )
                lojas = st.multiselect(
                    "Filiais participantes", opcoes_lojas, default=opcoes_lojas, key="dist_lojas"
                )

            ids_part = [filial_id(t) for t in lojas]
            if setor != "08-PERFUMARIA":
                st.warning(
                    "A distribuição cadenciada está habilitada para o setor 08-PERFUMARIA. Selecione-o no filtro Setor.",
                    icon=":material/warning:",
                )
                erro = True
            elif len(ids_part) < 2:
                st.warning("Selecione pelo menos duas filiais.", icon=":material/warning:")
                erro = True
            else:
                sugestoes = calcular_distribuicao_cadenciada(
                    skus_sel,
                    ids_part,
                    estoque_min_visual=est_min,
                    dias_alerta=dias_alerta,
                    dias_alvo=dias_alvo,
                    lote_minimo=lote,
                    setor_alvo=setor,
                )

        elif estrategia == "Manual":
            st.caption("Defina quantidades manualmente entre origem e destinos.")
            c1, c2 = st.columns(2)
            with c1:
                idx_padrao = opcoes_lojas.index("01-MATRIZ") if "01-MATRIZ" in opcoes_lojas else 0
                s_or = st.selectbox("Origem", opcoes_lojas, index=idx_padrao, key="man_or")
                i_or = filial_id(s_or)
            with c2:
                opts_d = [l for l in opcoes_lojas if filial_id(l) != i_or]
                s_dests = st.multiselect("Destinos", opts_d, default=[], key="man_dests")
                i_dests = [filial_id(t) for t in s_dests]

            if not i_dests:
                st.warning("Escolha uma filial de destino.", icon=":material/warning:")
                erro = True
            else:
                df_m = carregar_dados_para_editor(skus_sel, i_or, i_dests)
                if df_m.empty:
                    st.warning("Não há estoque disponível na origem para estes produtos.")
                    erro = True
                cfg_m = {
                    "SKU": st.column_config.TextColumn("SKU", disabled=True),
                    "Produto": st.column_config.TextColumn("Produto", disabled=True),
                    "Estoque Origem": st.column_config.NumberColumn("Saldo", disabled=True, format="%d"),
                }
                for fid in i_dests:
                    nm = MAPA_NOMES_FILIAIS.get(fid, f"Loja {fid}")
                    cfg_m[f"Estoque_{fid}"] = st.column_config.NumberColumn(
                        f"Est. {nm}", disabled=True, format="%d"
                    )
                    cfg_m[f"Qtd_Destino_{fid}"] = st.column_config.NumberColumn(
                        f"→ {nm}", min_value=0, max_value=1000, step=1
                    )

                df_ed = (
                    st.data_editor(
                        df_m,
                        column_config=cfg_m,
                        hide_index=True,
                        height=220,
                        key="manual_grid",
                    )
                    if not df_m.empty
                    else df_m
                )

                for _, row in df_ed.iterrows():
                    saldo = int(row["Estoque Origem"])
                    total_req = sum(int(row[f"Qtd_Destino_{f}"]) for f in i_dests)
                    if total_req > saldo:
                        st.error(
                            f"{row['Produto']}: quantidade solicitada ({total_req}) maior que o saldo ({saldo}).",
                            icon=":material/error:",
                        )
                        erro = True
                        break
                    if total_req > 0:
                        for fid in i_dests:
                            q = int(row[f"Qtd_Destino_{fid}"])
                            if q > 0:
                                sugestoes.append(
                                    {
                                        "SKU": str(row["SKU"]),
                                        "Filial_Origem_ID": i_or,
                                        "Filial_Destino_ID": fid,
                                        "Quantidade": q,
                                        "Motivo": "Manual",
                                    }
                                )

        if not erro:
            if not sugestoes:
                st.info(
                    "Nenhuma transferência sugerida para os produtos e parâmetros escolhidos.",
                    icon=":material/info:",
                )
            else:
                st.divider()
                df_tmp = pd.DataFrame(sugestoes)
                fluxos = (
                    df_tmp.groupby(["Filial_Origem_ID", "Filial_Destino_ID"])["Quantidade"]
                    .sum()
                    .reset_index()
                )

                cards_html = ""
                for _, r in fluxos.iterrows():
                    o = escape(str(MAPA_NOMES_FILIAIS.get(r["Filial_Origem_ID"], f"Loja {r['Filial_Origem_ID']}")))
                    d = escape(str(MAPA_NOMES_FILIAIS.get(r["Filial_Destino_ID"], f"Loja {r['Filial_Destino_ID']}")))
                    cards_html += f"""
                    <div class="flow-card">
                        <span class="node">{o}</span>
                        <span class="arrow">→</span>
                        <span class="badge">{int(r['Quantidade'])} pç</span>
                        <span class="arrow">→</span>
                        <span class="node">{d}</span>
                    </div>"""

                st.html(cards_html)

                acao_revisar, acao_direta = st.columns(2)
                with acao_revisar:
                    if st.button(
                        "Revisar transferências", type="primary", icon=":material/send:", width="stretch"
                    ):
                        dialog_confirmar(sugestoes)
                with acao_direta:
                    if st.button(
                        "Solicitar diretamente",
                        icon=":material/bolt:",
                        width="stretch",
                        disabled=READ_ONLY,
                    ):
                        registrar_solicitacoes(sugestoes)


@st.fragment
def painel_pontas() -> None:
    _renovar_atividade_sessao()
    st.html(
        """
        <div class="page-intro">
            <div class="eyebrow">02 / Recomposição</div>
            <h2>Transferência de Pontas</h2>
            <p>Encontre grades incompletas e revise a filial de destino sugerida pelo giro dos últimos 60 dias.</p>
        </div>
        """
    )
    st.html('<div class="section-title">Escolha os produtos</div>')
    st.caption("A busca considera grades com até dois tamanhos e três peças por filial.")

    with st.container(border=True):
        c1, c2, c3 = st.columns(3)
        with c1:
            sec_p = st.selectbox("Setor", ["Todos"] + opcoes_produtos("Secao"), key="san_sec")
        with c2:
            cat_p = st.selectbox("Categoria", ["Todas"] + opcoes_produtos("Categoria"), key="san_cat")
        with c3:
            mar_p = st.selectbox("Marca", ["Todas"] + opcoes_produtos("Marca"), key="san_mar")

        if st.button("Buscar pontas de grade", type="primary", icon=":material/radar:", width="stretch"):
            with st.spinner("Buscando pontas no estoque..."):
                mascara = pd.Series(True, index=df_produtos.index)
                if sec_p != "Todos":
                    mascara &= df_produtos["Secao"] == sec_p
                if cat_p != "Todas":
                    mascara &= df_produtos["Categoria"] == cat_p
                if mar_p != "Todas":
                    mascara &= df_produtos["Marca"] == mar_p
                skus_alvo = df_produtos.loc[mascara, "SKU"].tolist()
                try:
                    st.session_state["sugestoes_pontas_temp"] = calcular_concentracao_pontas(
                        skus_alvo, token=st.session_state.get("auth_token")
                    )
                except PermissionError as erro_perm:
                    st.error(str(erro_perm))

    if st.session_state.get("sugestoes_pontas_temp"):
        pontas = st.session_state["sugestoes_pontas_temp"]
        st.divider()
        st.markdown(f"{len(pontas)} transferências sugeridas entre as filiais.")

        df_pv = pd.DataFrame(pontas)
        df_pv = df_pv.merge(df_produtos[["SKU", "Desc_prod", "Cor", "Tamanho"]], on="SKU", how="left")
        df_pv["Origem"] = df_pv["Filial_Origem_ID"].map(MAPA_NOMES_FILIAIS)
        df_pv["Destino"] = df_pv["Filial_Destino_ID"].map(MAPA_NOMES_FILIAIS)

        st.dataframe(
            df_pv[["Desc_prod", "Cor", "Tamanho", "Origem", "Destino", "Quantidade"]].rename(
                columns={"Desc_prod": "Produto"}
            ),
            hide_index=True,
            height=280,
        )

        c1, c2 = st.columns(2)
        with c1:
            if st.button(
                "Revisar transferências", type="primary", icon=":material/done_all:", width="stretch"
            ):
                dialog_pontas(pontas)
        with c2:
            if st.button("Descartar", icon=":material/close:", width="stretch"):
                st.session_state["sugestoes_pontas_temp"] = None
                st.rerun(scope="fragment")


@st.fragment
def painel_auditoria() -> None:
    _renovar_atividade_sessao()
    mostrar_auditoria()


if aba == "Transferências":
    cabecalho_transferencias()
    painel_transferencias()
elif aba == "Transferência de Pontas" and is_admin:
    painel_pontas()
elif aba == "Auditoria":
    painel_auditoria()

with st.sidebar:
    st.caption("Sessão")
    st.write(
        f"**{st.session_state['usuario_nome'].title()}** · "
        f"{'Admin' if st.session_state['tipo_acesso'] == 'admin' else 'Compras'}"
    )
    st.caption("Portfólio")
    if READ_ONLY:
        st.info("Somente leitura. Solicitações bloqueadas.")
    st.divider()
    st.caption("Filiais")
    for _, filial in df_filiais.iterrows():
        st.write(f"· {filial['Nome_filial']}")
    st.divider()
    with st.expander("Alterar minha senha"):
        with st.form("form_troca_voluntaria", enter_to_submit=False):
            senha_atual = st.text_input("Senha atual", type="password", max_chars=128)
            nova_senha = st.text_input(
                f"Nova senha (mínimo {MIN_SENHA_LEN} caracteres, letras e números)",
                type="password",
                max_chars=128,
            )
            confirmar = st.text_input("Confirme a nova senha", type="password", max_chars=128)
            salvar_senha = st.form_submit_button("Atualizar senha")
        if salvar_senha:
            if nova_senha != confirmar:
                st.error("As senhas não conferem.")
            else:
                try:
                    alterada = trocar_senha(st.session_state["usuario_id"], senha_atual, nova_senha)
                except ValueError as erro:
                    st.error(str(erro))
                except Exception:
                    st.error("Não foi possível atualizar a senha.")
                else:
                    if alterada:
                        revogar_sessao(st.session_state["auth_token"])
                        st.session_state["versao_senha"] += 1
                        st.session_state["auth_token"] = criar_sessao(
                            st.session_state["usuario_id"], st.session_state["versao_senha"]
                        )
                        st.session_state["cookie_pending"] = True
                        st.session_state.pop("_conta_cache", None)
                        st.success("Senha atualizada.")
                        st.rerun()
                    else:
                        st.error("Senha atual incorreta.")

    if is_admin:

        @st.fragment(run_every="60s")
        def painel_pendencias_admin():
            admin_uid = st.session_state.get("usuario_id")
            if not admin_uid:
                return
            try:
                pendentes_cad = _listar_cadastros_pendentes(admin_uid)
                erro_cad = False
            except Exception:
                pendentes_cad = []
                erro_cad = True

            if pendentes_cad and not st.session_state.get("_aviso_cadastros_exibido"):
                st.session_state["_aviso_cadastros_exibido"] = True
                st.toast(
                    f"{len(pendentes_cad)} solicitação(ões) de cadastro aguardando aprovação na barra lateral.",
                    icon=":material/person_add:",
                )

            titulo_exp = (
                f"Solicitações de cadastro ({len(pendentes_cad)})"
                if pendentes_cad
                else "Solicitações de cadastro"
            )
            with st.expander(titulo_exp, expanded=bool(pendentes_cad)):
                feedback = st.session_state.pop("cadastro_feedback", None)
                if feedback:
                    st.success(feedback)
                if erro_cad:
                    st.error("Não foi possível consultar as solicitações de cadastro.")
                elif not pendentes_cad:
                    st.caption("Nenhuma solicitação pendente.")
                fuso_br = ZoneInfo("America/Sao_Paulo")
                for sol_id, user_sol, nome_sol, dt_sol in pendentes_cad:
                    dt_exib = dt_sol.astimezone(fuso_br) if getattr(dt_sol, "tzinfo", None) else dt_sol
                    st.write(f"**{user_sol}** · {dt_exib:%d/%m/%Y %H:%M}")
                    if nome_sol:
                        st.caption(f"Solicitante: {nome_sol}")
                    col_ap, col_rec = st.columns(2, gap="small")
                    with col_ap:
                        if st.button(
                            "Aprovar", key=f"aprovar_cad_{sol_id}", type="primary", width="stretch"
                        ):
                            try:
                                aprovado = aprovar_cadastro(sol_id, admin_uid)
                            except (ValueError, PermissionError) as erro:
                                st.error(str(erro))
                            except Exception:
                                st.error("Não foi possível aprovar o cadastro.")
                            else:
                                _listar_cadastros_pendentes.clear()
                                if aprovado:
                                    st.session_state["cadastro_feedback"] = f"Acesso de {aprovado} aprovado!"
                                    st.rerun(scope="fragment")
                                else:
                                    st.info("Essa solicitação já foi analisada.")
                    with col_rec:
                        if st.button("Recusar", key=f"recusar_cad_{sol_id}", width="stretch"):
                            try:
                                recusado = recusar_cadastro(sol_id, admin_uid)
                            except PermissionError as erro_perm:
                                st.error(str(erro_perm))
                            except Exception:
                                st.error("Não foi possível recusar o cadastro.")
                            else:
                                _listar_cadastros_pendentes.clear()
                                if recusado:
                                    st.session_state["cadastro_feedback"] = f"Solicitação de {recusado} recusada."
                                    st.rerun(scope="fragment")
                                else:
                                    st.info("Essa solicitação já foi analisada.")

            with st.expander("Pedidos de recuperação"):
                cancelada = st.session_state.pop("recuperacao_cancelada", None)
                if cancelada:
                    st.success(f"Solicitação de {cancelada} cancelada.")
                try:
                    pedidos = _listar_recuperacoes_pendentes(admin_uid)
                except Exception:
                    st.error("Não foi possível consultar os pedidos.")
                    pedidos = []
                if not pedidos:
                    st.caption("Nenhum pedido pendente.")
                for pedido_id, usuario_pedido, data_pedido in pedidos:
                    st.write(f"**{usuario_pedido}** · {data_pedido:%d/%m/%Y %H:%M}")
                    st.caption("Confirme a identidade da pessoa antes de liberar a senha.")
                    with st.container(key=f"recuperacao_acoes_{pedido_id}"):
                        gerar, excluir = st.columns(2, gap="small")
                        with gerar:
                            if st.button(
                                "Gerar senha temporária", key=f"reset_{pedido_id}", width="stretch"
                            ):
                                try:
                                    temporaria = emitir_senha_temporaria(pedido_id, admin_uid)
                                except Exception:
                                    st.error("Não foi possível atender o pedido.")
                                else:
                                    _listar_recuperacoes_pendentes.clear()
                                    if temporaria:
                                        st.session_state["senha_temporaria_exibida"] = (
                                            usuario_pedido,
                                            temporaria,
                                        )
                                        st.rerun(scope="fragment")
                                    else:
                                        st.info("Esse pedido já foi atendido.")
                        with excluir:
                            if st.button(
                                "Excluir solicitação", key=f"cancelar_{pedido_id}", width="stretch"
                            ):
                                try:
                                    cancelado = cancelar_recuperacao(pedido_id, admin_uid)
                                except Exception:
                                    st.error("Não foi possível cancelar a solicitação.")
                                else:
                                    _listar_recuperacoes_pendentes.clear()
                                    if cancelado:
                                        st.session_state["recuperacao_cancelada"] = usuario_pedido
                                        st.rerun(scope="fragment")
                                    else:
                                        st.info("Essa solicitação não está mais pendente.")
                pendente = st.session_state.get("senha_temporaria_exibida")
                if pendente:
                    st.warning(
                        f"Copie a senha de {pendente[0]} e entregue diretamente à pessoa. "
                        "Ela não ficará registrada em texto legível."
                    )
                    st.code(pendente[1])
                    if st.button("Ocultar senha temporária", key="ocultar_senha_temporaria"):
                        del st.session_state["senha_temporaria_exibida"]
                        st.rerun(scope="fragment")

        painel_pendencias_admin()

        with st.expander("Baixar relatorio"):
            hoje = datetime.now(ZoneInfo("America/Sao_Paulo")).date()
            data_inicial = st.date_input(
                "Data inicial",
                value=hoje,
                max_value=hoje,
                format="DD/MM/YYYY",
                key="relatorio_data_inicial",
            )
            data_final = st.date_input(
                "Data final",
                value=hoje,
                max_value=hoje,
                format="DD/MM/YYYY",
                key="relatorio_data_final",
            )
            periodo_valido = data_inicial <= data_final
            if not periodo_valido:
                st.warning("A data inicial deve ser anterior ou igual à data final.")
            st.download_button(
                "Baixar",
                data=partial(
                    bytes_relatorio_periodo,
                    data_inicial,
                    data_final,
                    st.session_state["auth_token"],
                    df_filiais,
                ),
                file_name=f"Remanejamento_{data_inicial:%d-%m-%Y}_a_{data_final:%d-%m-%Y}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                type="primary",
                icon=":material/download:",
                width="stretch",
                disabled=not periodo_valido,
                on_click="ignore",
            )
    st.divider()
    if st.button("Desconectar", icon=":material/logout:", width="stretch"):
        _encerrar_sessao_segura()
        st.rerun()


@st.dialog("Guia do aplicativo", width="large", dismissible=False)
def mostrar_guia():
    etapas = etapas_para(st.session_state["tipo_acesso"])
    indice = max(0, min(st.session_state.get("guia_etapa", 0), len(etapas) - 1))
    titulo, descricao = etapas[indice]
    st.caption(f"ETAPA {indice + 1} DE {len(etapas)}")
    st.progress((indice + 1) / len(etapas))
    st.subheader(titulo)
    st.write(descricao)

    voltar, proximo, fechar = st.columns([1, 1, 1.3], vertical_alignment="bottom")
    with voltar:
        if st.button(
            "Voltar",
            icon=":material/arrow_back:",
            disabled=indice == 0,
            width="stretch",
            key="guia_voltar",
        ):
            st.session_state["guia_etapa"] = indice - 1
            st.rerun(scope="fragment")
    with proximo:
        if indice < len(etapas) - 1 and st.button(
            "Próximo",
            icon=":material/arrow_forward:",
            type="primary",
            width="stretch",
            key="guia_proximo",
        ):
            st.session_state["guia_etapa"] = indice + 1
            st.rerun(scope="fragment")
    with fechar:
        rotulo = "Concluir" if indice == len(etapas) - 1 else "Fechar guia"
        if st.button(rotulo, width="stretch", key="guia_fechar"):
            try:
                marcar_guia_visto(st.session_state["usuario_id"], VERSAO_GUIA)
            except Exception:
                st.error("Não foi possível salvar que você viu o guia. Tente novamente.")
            else:
                st.session_state["guia_etapa"] = 0
                st.session_state.pop("_conta_cache", None)
                st.session_state["_ultima_validacao_ts"] = 0.0
                st.rerun()


with st.container(key="ajuda_flutuante"):
    abrir_guia = st.button(
        "Ajuda",
        icon=":material/help_outline:",
        help="Abrir o guia do aplicativo",
        key="abrir_guia",
    )

if abrir_guia:
    st.session_state["guia_etapa"] = 0
if abrir_guia or conta["versao_guia"] < VERSAO_GUIA:
    mostrar_guia()
