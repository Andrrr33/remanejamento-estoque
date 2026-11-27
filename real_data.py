"""Camada de acesso a dados locais, cache, gravação transacional e exportação Excel."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import io
import re
from typing import Any, Sequence
from uuid import uuid4

import pandas as pd
import streamlit as st

from auth import exigir_sessao_ativa, exigir_usuario
from banco_local import conectar
from calculos import (
    auditar_sugestoes as _auditar,
    calcular_concentracao_pontas as _calcular_concentracao_pontas,
    calcular_distribuicao_cadenciada as _calcular_distribuicao_cadenciada,
    gerar_transferencia_concentracao as _gerar_transferencia_concentracao,
)
from dados_demo import FILIAIS, data_base, estoque_vendas, produtos, realizadas

NOMES_FILIAIS = FILIAIS
READ_ONLY = False
MAX_QUANTIDADE_ITEM_SOLICITACAO = 10_000
_PREFIXOS_FORMULA_PERIGOSOS = ("=", "+", "-", "@", "\t", "\r")
_TTL_PLANO = 180


def sanitizar_celula_planilha(valor: Any) -> str:
    """Neutraliza CSV/Excel Formula Injection (CWE-1236) em células textuais exportadas."""
    texto = str("" if valor is None else valor)
    sem_espacos_esq = texto.lstrip(" ")
    if sem_espacos_esq.startswith(_PREFIXOS_FORMULA_PERIGOSOS):
        return f"'{texto}"
    return texto


def _chave_skus(sku_lista: Sequence[str]) -> tuple[str, ...]:
    return tuple(sorted({str(s) for s in sku_lista if s}))


def _solicitacoes() -> pd.DataFrame:
    with conectar() as db:
        return pd.read_sql_query(
            """
            SELECT id AS SugestaoID, Data_sugestao, Execucao_ID, SKU, Prod_pai, Cor,
                   Filial_origem_ID, Filial_destino_ID, Quantidade_sugerida,
                   Status, Observacoes
            FROM solicitacoes
            """,
            db,
            parse_dates=["Data_sugestao"],
        )


def obter_ultima_atualizacao_banco() -> datetime:
    return data_base()


def carregar_estoque_relatorio() -> pd.DataFrame:
    return estoque_vendas()[["SKU", "FilialID", "Secao", "Categoria", "Estoque"]].rename(
        columns={"Estoque": "Estoque_Atual"}
    )


def carregar_dados_do_banco() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    exigir_usuario()
    sugestoes = _solicitacoes()
    sugestoes = sugestoes[sugestoes.Data_sugestao >= datetime.now() - timedelta(days=30)]
    kpis = carregar_estoque_relatorio()
    filiais = pd.DataFrame([{"FilialID": i, "Nome_filial": nome} for i, nome in FILIAIS.items()])
    return sugestoes, realizadas(), produtos(), filiais, kpis


@st.cache_data(ttl=600, show_spinner=False)
def opcoes_produtos(coluna: str, secao: str = "Todos") -> list[str]:
    """Valores únicos ordenados de uma coluna do catálogo, opcionalmente filtrados por setor."""
    df_prod = produtos()
    if df_prod.empty or coluna not in df_prod.columns:
        return []
    base = df_prod if secao in (None, "Todos") else df_prod[df_prod["Secao"] == secao]
    return sorted(base[coluna].dropna().astype(str).unique().tolist())


@st.cache_data(ttl=600, show_spinner=False, max_entries=500)
def candidatos_busca_catalogo(termo_limpo: str, limite: int) -> list[dict[str, str]]:
    """Primeiros modelos (Prod_pai únicos) cujo código pai, SKU ou descrição contêm o termo."""
    df_base = produtos()
    if df_base.empty:
        return []
    mask = (
        df_base["Prod_pai"].astype(str).str.lower().str.contains(termo_limpo, na=False, regex=False)
        | df_base["Desc_prod"].astype(str).str.lower().str.contains(termo_limpo, na=False, regex=False)
        | df_base["SKU"].astype(str).str.lower().str.contains(termo_limpo, na=False, regex=False)
    )
    filtrados = df_base.loc[mask]
    if filtrados.empty:
        return []
    unicos = filtrados.drop_duplicates(subset=["Prod_pai"]).head(limite)
    return [
        {
            "codigo": str(cod).strip(),
            "descricao": str(desc if pd.notna(desc) else "").strip(),
            "marca": str(marca if pd.notna(marca) else "").strip(),
        }
        for cod, desc, marca in zip(unicos["Prod_pai"], unicos["Desc_prod"], unicos["Marca"])
    ]


@st.cache_data(ttl=_TTL_PLANO, show_spinner=False, max_entries=200)
def _concentracao_cache(
    skus: tuple[str, ...],
    id_loja_destino: int,
    id_loja_origem: int | None,
) -> list[dict[str, Any]]:
    return _gerar_transferencia_concentracao(list(skus), id_loja_destino, id_loja_origem)


def gerar_transferencia_concentracao(
    sku_lista: Sequence[str],
    id_loja_destino: int,
    id_loja_origem: int | None = None,
) -> list[dict[str, Any]]:
    skus = _chave_skus(sku_lista)
    if not skus:
        return []
    return _concentracao_cache(
        skus, int(id_loja_destino), None if id_loja_origem is None else int(id_loja_origem)
    )


@st.cache_data(ttl=_TTL_PLANO, show_spinner=False, max_entries=100)
def _distribuicao_cache(
    skus: tuple[str, ...],
    ids_lojas: tuple[int, ...],
    estoque_min_visual: int,
    dias_alerta: int,
    dias_alvo: int,
    lote_minimo: int,
    setor_alvo: str,
) -> list[dict[str, Any]]:
    return _calcular_distribuicao_cadenciada(
        list(skus),
        list(ids_lojas),
        estoque_min_visual,
        dias_alerta,
        dias_alvo,
        lote_minimo,
        setor_alvo,
    )


def calcular_distribuicao_cadenciada(
    sku_lista: Sequence[str],
    ids_lojas_participantes: Sequence[int],
    estoque_min_visual: int,
    dias_alerta: int,
    dias_alvo: int,
    lote_minimo: int,
    setor_alvo: str,
) -> list[dict[str, Any]]:
    skus = _chave_skus(sku_lista)
    if not skus or not ids_lojas_participantes:
        return []
    return _distribuicao_cache(
        skus,
        tuple(int(f) for f in ids_lojas_participantes),
        estoque_min_visual,
        dias_alerta,
        dias_alvo,
        lote_minimo,
        setor_alvo,
    )


@st.cache_data(ttl=_TTL_PLANO, show_spinner=False, max_entries=30)
def _pontas_cache(skus: tuple[str, ...]) -> list[dict[str, Any]]:
    return _calcular_concentracao_pontas(list(skus))


def calcular_concentracao_pontas(
    sku_lista: Sequence[str],
    *,
    token: str | None = None,
) -> list[dict[str, Any]]:
    if token is not None:
        exigir_sessao_ativa(token, exigir_admin=True)
    skus = _chave_skus(sku_lista)
    if not skus:
        return []
    return _pontas_cache(skus)


def _aplicar_filtro_termo(base: pd.DataFrame, termo_busca: str | Sequence[str]) -> pd.DataFrame:
    if isinstance(termo_busca, (list, tuple, set)):
        termos = [str(t).strip() for t in termo_busca if str(t).strip()]
        if not termos:
            return base
        mascara = pd.Series(False, index=base.index)
        for item in termos:
            codigo = re.match(r"^(\d{14}|\d{8})(?!\d)", item)
            if codigo:
                col = "SKU" if len(codigo[1]) == 14 else "Prod_pai"
                mascara |= base[col].eq(codigo[1])
            else:
                mascara |= base["Desc_prod"].str.contains(item, case=False, regex=False)
        return base.loc[mascara]

    termo = str(termo_busca or "").strip()
    if not termo:
        return base
    codigo = re.match(r"^(\d{14}|\d{8})(?!\d)", termo)
    if codigo:
        coluna = "SKU" if len(codigo[1]) == 14 else "Prod_pai"
        return base[base[coluna].eq(codigo[1])]
    return base[base["Desc_prod"].str.contains(termo, case=False, regex=False)]


def buscar_grade_unificada(
    setor: str = "Todos",
    categoria: str = "Todas",
    marca: str = "Todas",
    subgrupo: str = "Todos",
    termo_busca: str | Sequence[str] = "",
) -> pd.DataFrame:
    exigir_usuario()
    base = estoque_vendas()
    filtros = [
        ("Secao", setor, "Todos"),
        ("Categoria", categoria, "Todas"),
        ("Marca", marca, "Todas"),
        ("Subgrupo", subgrupo, "Todos"),
    ]
    for col, valor, padrao in filtros:
        if valor != padrao:
            base = base[base[col].eq(valor)]

    base = _aplicar_filtro_termo(base, termo_busca)
    if base.empty:
        return pd.DataFrame()

    grade = base.pivot(
        index=["SKU", "Prod_pai", "Desc_prod", "Cor", "Tamanho"],
        columns="FilialID",
        values="Estoque",
    ).reset_index()
    grade.columns.name = None
    grade = grade.rename(columns={**FILIAIS, "Prod_pai": "Modelo", "Desc_prod": "Produto"})
    grade["Estoque Total"] = grade[list(FILIAIS.values())].sum(axis=1)
    return grade.sort_values("Estoque Total", ascending=False).reset_index(drop=True)


def carregar_dados_para_editor(
    sku_lista: Sequence[str],
    id_origem: int,
    ids_destinos: Sequence[int],
) -> pd.DataFrame:
    exigir_usuario()
    base = estoque_vendas()
    base = base[base.SKU.isin(sku_lista)]
    if base.empty:
        return pd.DataFrame()

    grade = base.pivot(
        index=["SKU", "Desc_prod"],
        columns="FilialID",
        values="Estoque",
    ).reset_index()
    grade["Estoque Origem"] = grade[id_origem]
    cols = ["SKU", "Desc_prod", "Estoque Origem"]
    for fid in ids_destinos:
        grade[f"Estoque_{fid}"] = grade[fid]
        grade[f"Qtd_Destino_{fid}"] = 0
        cols.extend([f"Estoque_{fid}", f"Qtd_Destino_{fid}"])
    grade.columns.name = None
    return grade[cols].rename(columns={"Desc_prod": "Produto"})


def auditar_sugestoes(
    sugestoes: pd.DataFrame,
    reais: pd.DataFrame,
    df_produtos: pd.DataFrame,
) -> pd.DataFrame:
    cols = ["Desc_prod", "Secao", "Categoria", "Marca", "Subgrupo", "Ref_fornecedor"]
    faltantes = [col for col in cols if col not in sugestoes.columns]
    base = (
        sugestoes.merge(df_produtos[["SKU", *faltantes]], on="SKU", how="left")
        if faltantes and not df_produtos.empty
        else sugestoes.copy()
    )
    return _auditar(base, reais)


def limpar_cache_dados() -> None:
    """Invalida caches de catálogo, planos e auditoria após novas gravações."""
    for fn in (_concentracao_cache, _distribuicao_cache, _pontas_cache, opcoes_produtos, candidatos_busca_catalogo):
        try:
            fn.clear()
        except Exception:
            pass
    try:
        from auditoria import carregar_auditoria, resumir_pendencias_auditoria, ultima_data_solicitacao

        carregar_auditoria.clear()
        resumir_pendencias_auditoria.clear()
        ultima_data_solicitacao.clear()
    except Exception:
        pass


def gravar_novas_solicitacoes(
    sugestoes: Sequence[dict[str, Any]],
    usuario_nome: str,
    df_produtos: pd.DataFrame,
    pontas: bool = False,
    *,
    token: str | None = None,
) -> tuple[int, int]:
    if token is not None:
        conta = exigir_sessao_ativa(token, exigir_admin=bool(pontas))
    else:
        conta = exigir_usuario(admin=bool(pontas))
    if conta["trocar_senha"]:
        raise PermissionError("Defina sua nova senha antes de registrar solicitações.")

    saldo = estoque_vendas().set_index(["SKU", "FilialID"]).Estoque.to_dict()
    metadados = df_produtos.set_index("SKU").to_dict("index")
    agora = datetime.now()
    lote = str(uuid4())
    registros = 0
    ignorados = 0

    with conectar() as db:
        db.execute("BEGIN IMMEDIATE")
        limite = "" if pontas else " AND Data_sugestao >= ?"
        params = () if pontas else ((agora - timedelta(days=10)).isoformat(),)
        pendentes = {
            (r[0], r[1], r[2])
            for r in db.execute(
                "SELECT SKU, Filial_origem_ID, Filial_destino_ID "
                f"FROM solicitacoes WHERE Status = 'PENDENTE'{limite}",
                params,
            )
        }
        for item in sugestoes:
            sku = str(item["SKU"])
            origem = int(item["Filial_Origem_ID"])
            destino = int(item["Filial_Destino_ID"])
            quantidade = item["Quantidade"]
            qtd = int(quantidade)
            if quantidade != qtd or qtd < 0:
                raise ValueError("Informe quantidades inteiras e positivas.")
            if qtd > MAX_QUANTIDADE_ITEM_SOLICITACAO:
                raise ValueError(
                    f"Quantidade inválida para o SKU {sku} (máximo {MAX_QUANTIDADE_ITEM_SOLICITACAO:,})."
                )
            if origem not in FILIAIS or destino not in FILIAIS or origem == destino or sku not in metadados:
                raise ValueError("Produto ou filiais inválidos.")
            if qtd == 0:
                continue
            chave = (sku, origem, destino)
            if chave in pendentes:
                ignorados += 1
                continue
            if qtd > saldo[(sku, origem)]:
                raise ValueError("A quantidade solicitada ultrapassa o estoque da origem.")
            saldo[(sku, origem)] -= qtd
            info = metadados[sku]
            db.execute(
                """
                INSERT INTO solicitacoes (
                    Data_sugestao, Execucao_ID, SKU, Prod_pai, Cor,
                    Filial_origem_ID, Filial_destino_ID, Quantidade_sugerida,
                    Status, Observacoes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    agora.isoformat(),
                    conta["username"],
                    sku,
                    info["Prod_pai"],
                    info["Cor"],
                    origem,
                    destino,
                    qtd,
                    "PENDENTE",
                    f"{conta['username']} | {item.get('Motivo', 'Manual')} ({lote[:8]})",
                ),
            )
            pendentes.add(chave)
            registros += 1
    if registros:
        limpar_cache_dados()
    return registros, ignorados


def carregar_solicitacoes_relatorio(data_inicial: date, data_final: date) -> pd.DataFrame:
    exigir_usuario(admin=True)
    if data_inicial > data_final:
        raise ValueError("A data inicial deve ser anterior ou igual à data final.")
    base = _solicitacoes()
    base = base[base.Data_sugestao.dt.date.between(data_inicial, data_final)]
    return base.merge(
        produtos()[["SKU", "Desc_prod", "Secao", "Ref_fornecedor"]],
        on="SKU",
        how="left",
    )


def gerar_relatorio_excel(
    auditado: pd.DataFrame,
    kpis: pd.DataFrame,
    filiais: pd.DataFrame,
) -> io.BytesIO:
    """Gera o relatório em Excel separado por filial de origem com proteção contra Formula Injection."""
    buffer = io.BytesIO()
    opcoes_xlsx = {"options": {"strings_to_formulas": False, "strings_to_urls": False}}
    with pd.ExcelWriter(buffer, engine="xlsxwriter", engine_kwargs=opcoes_xlsx) as writer:
        workbook = writer.book
        header = workbook.add_format(
            {
                "bold": True,
                "bg_color": "#231f1d",
                "font_color": "#ffffff",
                "align": "center",
                "border": 1,
            }
        )
        destino_fmt = workbook.add_format({"bg_color": "#fce8dc", "num_format": "#,##0"})
        for _, filial in filiais.sort_values("FilialID").iterrows():
            origem_id = int(filial["FilialID"])
            origem_nome = str(filial["Nome_filial"])
            destinos = [
                str(r["Nome_filial"])
                for _, r in filiais.iterrows()
                if int(r["FilialID"]) != origem_id
            ]
            colunas = ["Filial", "REF", "Produto", "Secao", "Estoque"] + destinos
            linhas = auditado[auditado["Filial_origem_ID"] == origem_id].copy()
            if not linhas.empty:
                estoque = kpis[kpis["FilialID"] == origem_id][["SKU", "Estoque_Atual"]]
                linhas = linhas.merge(estoque, on="SKU", how="left")
                linhas["Estoque_Atual"] = (
                    pd.to_numeric(linhas["Estoque_Atual"], errors="coerce")
                    .fillna(0)
                    .clip(lower=0)
                    .astype(int)
                )
                linhas["Ref_fornecedor"] = linhas["Ref_fornecedor"].fillna(linhas["SKU"]).map(sanitizar_celula_planilha)
                linhas["Desc_prod"] = linhas["Desc_prod"].fillna(linhas["SKU"]).map(sanitizar_celula_planilha)
                linhas["Secao"] = linhas["Secao"].fillna("").map(sanitizar_celula_planilha)
                mapa = dict(zip(filiais["FilialID"].astype(int), filiais["Nome_filial"]))
                linhas["Nome_Destino"] = linhas["Filial_destino_ID"].map(mapa)
                tabela = linhas.pivot_table(
                    index=["Ref_fornecedor", "Desc_prod", "Secao", "Estoque_Atual"],
                    columns="Nome_Destino",
                    values="Quantidade_sugerida",
                    aggfunc="sum",
                    fill_value=0,
                ).reset_index()
                tabela.columns.name = None
                for nome in destinos:
                    if nome not in tabela.columns:
                        tabela[nome] = 0
                tabela = tabela[tabela[destinos].sum(axis=1) > 0]
                tabela.insert(0, "Filial", sanitizar_celula_planilha(origem_nome))
                tabela = tabela.rename(
                    columns={
                        "Ref_fornecedor": "REF",
                        "Desc_prod": "Produto",
                        "Estoque_Atual": "Estoque",
                    }
                ).reindex(columns=colunas)
            else:
                tabela = pd.DataFrame(columns=colunas)

            aba_nome = origem_nome[:31]
            tabela.to_excel(writer, sheet_name=aba_nome, index=False, startrow=1)
            sheet = writer.sheets[aba_nome]
            sheet.merge_range(0, 5, 0, 7, f"{origem_nome} para destinos", header)
            for col, name in enumerate(colunas):
                sheet.write(1, col, name, header)
                sheet.set_column(col, col, 48 if name == "Produto" else 18)
                if col >= 5:
                    sheet.set_column(col, col, 20, destino_fmt)
            sheet.freeze_panes(2, 0)
    buffer.seek(0)
    return buffer
