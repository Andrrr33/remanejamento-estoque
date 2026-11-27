"""Consulta, auditoria, rankings e gráficos executivos de solicitações e transferências."""
from __future__ import annotations

from datetime import date, timedelta
from html import escape
import logging

import altair as alt
import pandas as pd
import streamlit as st

from banco_local import conectar
from dados_demo import FILIAIS, produtos, realizadas

logger = logging.getLogger("portfolio.auditoria")

LOJAS_PADRAO = ["Matriz", "Centro", "Sul", "Norte"]
MAPA_LOJAS_SIMPLES = {
    "01-MATRIZ": "Matriz",
    "02-LOJA CENTRO": "Centro",
    "03-LOJA SUL": "Sul",
    "04-LOJA NORTE": "Norte",
}

MESES_PT = {
    1: "Janeiro",
    2: "Fevereiro",
    3: "Março",
    4: "Abril",
    5: "Maio",
    6: "Junho",
    7: "Julho",
    8: "Agosto",
    9: "Setembro",
    10: "Outubro",
    11: "Novembro",
    12: "Dezembro",
}


@st.cache_data(ttl=60, show_spinner=False)
def ultima_data_solicitacao() -> date | None:
    with conectar() as db:
        row = db.execute("SELECT MAX(Data_sugestao) FROM solicitacoes").fetchone()
    ultima = row[0] if row else None
    return pd.Timestamp(ultima).date() if ultima is not None else None


def conciliar_solicitacoes(sugestoes: pd.DataFrame, reais: pd.DataFrame) -> pd.DataFrame:
    """Concilia solicitações com NFs na janela de -2 a +10 dias da solicitação."""
    if sugestoes is None or sugestoes.empty:
        return pd.DataFrame()

    base = sugestoes.copy()
    base["SKU"] = base["SKU"].astype(str).str.strip().str.zfill(14)
    base["Data"] = pd.to_datetime(base["Data"])
    base["Peças solicitadas"] = (
        pd.to_numeric(base["Peças solicitadas"], errors="coerce").fillna(0).astype(int)
    )
    base["_item_idx"] = range(len(base))

    if reais is not None and not reais.empty:
        reais_norm = reais.copy()
        reais_norm["SKU"] = reais_norm["SKU"].astype(str).str.strip().str.zfill(14)
        reais_norm["Data_emissao"] = pd.to_datetime(reais_norm["Data_emissao"])
        if "Numero_NF" not in reais_norm.columns:
            reais_norm["Numero_NF"] = None

        merged = pd.merge(
            base,
            reais_norm,
            on=["SKU", "Filial_origem_ID", "Filial_destino_ID"],
            how="left",
        )

        valido = (
            merged["Data_emissao"].notna()
            & (merged["Data_emissao"] >= (merged["Data"] - pd.Timedelta(days=2)))
            & (merged["Data_emissao"] <= (merged["Data"] + pd.Timedelta(days=10)))
        )

        merged.loc[~valido, "Data_emissao"] = pd.NaT
        merged.loc[~valido, "Quantidade_realizada"] = 0
        merged.loc[~valido, "Numero_NF"] = None

        cols_group = list(base.columns)
        dados = (
            merged.sort_values("Data_emissao")
            .groupby(cols_group, as_index=False, dropna=False)
            .agg(
                {
                    "Data_emissao": "last",
                    "Quantidade_realizada": "sum",
                    "Numero_NF": "last",
                }
            )
        )
    else:
        dados = base.copy()
        dados["Data_emissao"] = pd.NaT
        dados["Quantidade_realizada"] = 0
        dados["Numero_NF"] = None

    dados = dados.drop(columns=["_item_idx"], errors="ignore")
    dados["Peças atendidas"] = (
        pd.to_numeric(dados["Quantidade_realizada"], errors="coerce").fillna(0).astype(int)
    )
    dados["Peças pendentes"] = (dados["Peças solicitadas"] - dados["Peças atendidas"]).clip(lower=0)

    dados["Status"] = "Não Realizado"
    dados.loc[dados["Peças atendidas"] >= dados["Peças solicitadas"], "Status"] = "Realizado"
    dados.loc[
        (dados["Peças atendidas"] > 0) & (dados["Peças atendidas"] < dados["Peças solicitadas"]),
        "Status",
    ] = "Transferido Parcialmente"

    dados["Leadtime"] = (dados["Data_emissao"] - dados["Data"]).dt.days
    return dados


@st.cache_data(ttl=300, show_spinner=False)
def resumir_pendencias_auditoria(df_sugestoes: pd.DataFrame, df_reais: pd.DataFrame) -> dict[str, int]:
    """Resume solicitações e pendências segundo a regra oficial da aba Auditoria."""
    if df_sugestoes is None or df_sugestoes.empty:
        return {"tot_linhas": 0, "tot_pecas": 0, "pend_linhas": 0, "pend_pecas": 0}

    sug = df_sugestoes.rename(
        columns={
            "Data_sugestao": "Data",
            "Quantidade_sugerida": "Peças solicitadas",
        }
    )
    dados = conciliar_solicitacoes(sug, df_reais)
    tot_sol = int(dados["Peças solicitadas"].sum())
    tot_atend = int(dados["Peças atendidas"].sum())
    return {
        "tot_linhas": len(dados),
        "tot_pecas": tot_sol,
        "pend_linhas": int((dados["Status"] != "Realizado").sum()),
        "pend_pecas": max(0, tot_sol - tot_atend),
    }


@st.cache_data(ttl=300, show_spinner="Consultando auditoria e transferências fiscais…")
def carregar_auditoria(data_inicial: date, data_final: date) -> pd.DataFrame:
    if data_inicial > data_final:
        raise ValueError("A data inicial deve ser anterior ou igual à final.")

    with conectar() as db:
        sugestoes = pd.read_sql_query(
            """
            SELECT id AS SugestaoID,
                   Data_sugestao AS Data,
                   Execucao_ID AS "Usuário",
                   SKU,
                   Prod_pai AS Modelo,
                   Cor,
                   Filial_origem_ID,
                   Filial_destino_ID,
                   Quantidade_sugerida AS "Peças solicitadas",
                   Status AS Status_Original,
                   Observacoes AS "Observações"
            FROM solicitacoes
            ORDER BY Data_sugestao DESC, SKU
            """,
            db,
            parse_dates=["Data"],
        )

    if sugestoes.empty:
        return pd.DataFrame()

    sugestoes = sugestoes[sugestoes["Data"].dt.date.between(data_inicial, data_final)].copy()
    if sugestoes.empty:
        return pd.DataFrame()

    df_prod = produtos()[["SKU", "Desc_prod", "Secao", "Categoria", "Subgrupo", "Marca", "Tamanho"]]
    sugestoes = sugestoes.merge(df_prod, on="SKU", how="left").rename(
        columns={"Desc_prod": "Produto", "Secao": "Setor"}
    )
    sugestoes["Origem"] = sugestoes["Filial_origem_ID"].map(FILIAIS)
    sugestoes["Destino"] = sugestoes["Filial_destino_ID"].map(FILIAIS)

    df_reais = realizadas()
    if not df_reais.empty:
        janela_ini = data_inicial - timedelta(days=2)
        janela_fim = data_final + timedelta(days=10)
        df_reais = df_reais[pd.to_datetime(df_reais["Data_emissao"]).dt.date.between(janela_ini, janela_fim)]

    dados = conciliar_solicitacoes(sugestoes, df_reais)

    for coluna in ("Setor", "Categoria", "Subgrupo", "Marca", "Usuário"):
        dados[coluna] = dados[coluna].fillna("").astype(str).str.strip().replace("", "Não informado")
    for coluna in ("SKU", "Modelo"):
        dados[coluna] = dados[coluna].fillna("").astype(str).str.strip()
    dados["Produto"] = dados["Produto"].fillna(dados["SKU"])
    dados["Nota fiscal"] = dados["Numero_NF"].fillna("-").astype(str)

    for rotulo, coluna in (("Origem", "Filial_origem_ID"), ("Destino", "Filial_destino_ID")):
        dados[rotulo] = dados[coluna].map(FILIAIS).fillna(dados[rotulo]).fillna("Não informada")

    return dados


def filtrar_auditoria(dados: pd.DataFrame, filtros: dict[str, list[str]], termo: str = "") -> pd.DataFrame:
    resultado = dados
    for coluna, valores in filtros.items():
        if valores and coluna in resultado.columns:
            resultado = resultado.loc[resultado[coluna].isin(valores)]
    if termo and termo.strip():
        t = termo.strip().lower()
        cols = [c for c in ["SKU", "Produto", "Nota fiscal", "Modelo"] if c in resultado.columns]
        if cols:
            mascara = pd.Series(False, index=resultado.index)
            for c in cols:
                mascara |= resultado[c].astype(str).str.lower().str.contains(t, na=False, regex=False)
            resultado = resultado.loc[mascara]
    return resultado


def calcular_semana_mes(data_dt: pd.Timestamp) -> int:
    dia = data_dt.day
    wd = data_dt.replace(day=1).weekday()
    if wd == 0:
        return (dia - 1) // 7 + 1
    if wd in (1, 2, 3, 4):
        dia_primeira_seg = (7 - wd) + 1
        if dia < dia_primeira_seg:
            return 1
        return (dia - dia_primeira_seg) // 7 + 2
    dia_primeira_seg = (7 - wd) + 1
    if dia < dia_primeira_seg:
        return 1
    return (dia - dia_primeira_seg) // 7 + 1


def calcular_kpis(dados: pd.DataFrame) -> dict[str, object]:
    if dados.empty:
        return {
            "tot_sol": 0,
            "tot_atend": 0,
            "tot_excesso": 0,
            "tot_pend": 0,
            "pct_real": 0.0,
            "avg_lt": 0.0,
            "count_lt": 0,
            "avg_weekly": 0,
            "breakdown": "Sem dados",
            "tot_linhas": 0,
        }

    tot_sol = int(dados["Peças solicitadas"].sum())
    tot_atend = int(dados["Peças atendidas"].sum())
    tot_atend_capped = int(dados[["Peças solicitadas", "Peças atendidas"]].min(axis=1).sum())
    tot_excesso = max(0, tot_atend - tot_atend_capped)
    tot_pend = max(0, tot_sol - tot_atend)
    pct_real = (tot_atend_capped / tot_sol * 100) if tot_sol > 0 else 0.0

    lt_validos = dados[dados["Data_emissao"].notna() & (dados["Leadtime"] >= 0)]["Leadtime"]
    avg_lt = float(lt_validos.mean()) if not lt_validos.empty else 0.0

    semanas = [calcular_semana_mes(d) for d in dados["Data"]]
    week_sol = {w: 0 for w in range(1, 6)}
    week_atend = {w: 0 for w in range(1, 6)}
    for w, sol, atend in zip(semanas, dados["Peças solicitadas"], dados["Peças atendidas"]):
        if 1 <= w <= 5:
            week_sol[w] += sol
            week_atend[w] += atend

    active_weeks = [w for w in range(1, 6) if week_sol[w] > 0]
    avg_weekly = round(tot_atend / len(active_weeks)) if active_weeks else 0
    breakdown_parts = [
        f"S{w}: {week_atend[w]:,.0f}".replace(",", ".")
        for w in sorted(active_weeks)
        if week_atend[w] > 0
    ]
    breakdown = " · ".join(breakdown_parts) if breakdown_parts else "Sem transferências"

    return {
        "tot_sol": tot_sol,
        "tot_atend": tot_atend,
        "tot_excesso": tot_excesso,
        "tot_pend": tot_pend,
        "pct_real": pct_real,
        "avg_lt": avg_lt,
        "count_lt": len(lt_validos),
        "avg_weekly": avg_weekly,
        "breakdown": breakdown,
        "tot_linhas": len(dados),
    }


def definir_periodo_auditoria(ini: date, fim: date) -> None:
    st.session_state["aud_data_inicial"] = ini
    st.session_state["aud_data_final"] = fim


def limpar_filtros_auditoria() -> None:
    for chave in ["aud_setor", "aud_categoria", "aud_marca", "aud_usuario", "aud_origem", "aud_destino", "aud_status"]:
        st.session_state[chave] = []
    st.session_state["busca_auditoria"] = ""


def renderizar_cards_kpi(kpis: dict[str, object]) -> None:
    tot_sol_str = f"{kpis['tot_sol']:,}".replace(",", ".")
    tot_atend_str = f"{kpis['tot_atend']:,}".replace(",", ".")
    tot_pend_str = f"{kpis['tot_pend']:,}".replace(",", ".")
    pct_real_str = f"{kpis['pct_real']:.1f}%".replace(".", ",")
    lt_val = f"{kpis['avg_lt']:.1f}".replace(".", ",")
    weekly_val = f"{kpis['avg_weekly']:,}".replace(",", ".")

    excesso = int(kpis["tot_excesso"])
    sub_atend = (
        f"{excesso:,} peças transferidas a mais".replace(",", ".")
        if excesso > 0
        else "Total de peças transferidas"
    )
    sub_atend_esc = escape(str(sub_atend), quote=True)
    breakdown_esc = escape(str(kpis["breakdown"]), quote=True)

    html = f"""
    <style>
        .kpi-grid-auditoria {{
            display: grid;
            grid-template-columns: repeat(6, minmax(0, 1fr));
            gap: 14px;
            margin: 0 0 23px;
        }}
        .kpi-grid-auditoria .kpi-card .unit {{
            font-size: 15px;
            font-weight: 700;
            color: var(--subtle);
            letter-spacing: normal;
            margin-left: 3px;
        }}
        .kpi-grid-auditoria .kpi-card .delta {{
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }}
        @media (max-width: 1250px) {{
            .kpi-grid-auditoria {{ grid-template-columns: repeat(3, minmax(0, 1fr)); }}
        }}
        @media (max-width: 760px) {{
            .kpi-grid-auditoria {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
        }}
        @media (max-width: 520px) {{
            .kpi-grid-auditoria {{ grid-template-columns: 1fr; gap: 9px; }}
            .kpi-grid-auditoria .kpi-card {{ padding: 15px 13px; border-radius: 16px; }}
            .kpi-grid-auditoria .kpi-card .label {{ font-size: 9px; }}
            .kpi-grid-auditoria .kpi-card .value {{ font-size: 25px; }}
            .kpi-grid-auditoria .kpi-card .delta {{ font-size: 10px; }}
        }}
    </style>

    <div class="kpi-grid-auditoria">
        <div class="kpi-card">
            <div class="label">Qtd Solicitada</div>
            <div class="value">{tot_sol_str}</div>
            <div class="delta">Total de peças solicitadas</div>
        </div>
        <div class="kpi-card">
            <div class="label">Qtd Atendida</div>
            <div class="value">{tot_atend_str}</div>
            <div class="delta" title="{sub_atend_esc}">{sub_atend_esc}</div>
        </div>
        <div class="kpi-card">
            <div class="label">Qtd Pendente</div>
            <div class="value">{tot_pend_str}</div>
            <div class="delta">Peças pendentes de atendimento</div>
        </div>
        <div class="kpi-card">
            <div class="label">% Realizado</div>
            <div class="value">{pct_real_str}</div>
            <div class="delta">Taxa global de sucesso</div>
        </div>
        <div class="kpi-card">
            <div class="label">Leadtime Médio</div>
            <div class="value">{lt_val}<span class="unit">dias</span></div>
            <div class="delta">Tempo até emissão NF</div>
        </div>
        <div class="kpi-card">
            <div class="label">Por Semana</div>
            <div class="value">{weekly_val}<span class="unit">pçs/sem</span></div>
            <div class="delta" title="{breakdown_esc}">{breakdown_esc}</div>
        </div>
    </div>
    """
    st.html(html)


def simplificar_loja(nome: object) -> str:
    if not nome:
        return "Outros"
    nome_str = str(nome).strip()
    return MAPA_LOJAS_SIMPLES.get(nome_str, nome_str.split("-")[-1].strip().title())


def calcular_rankings_lojas(dados: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    if dados.empty:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    df_calc = dados.copy()
    df_calc["Loja_Origem"] = df_calc["Origem"].map(simplificar_loja)
    df_calc["Loja_Destino"] = df_calc["Destino"].map(simplificar_loja)

    origem_stats = []
    for loja in LOJAS_PADRAO:
        sub = df_calc[df_calc["Loja_Origem"] == loja]
        sol = int(sub["Peças solicitadas"].sum())
        atend = int(sub["Peças atendidas"].sum())
        pend = int(sub["Peças pendentes"].sum())
        pct = (atend / sol * 100) if sol > 0 else 0.0
        origem_stats.append(
            {
                "loja": loja,
                "sol": sol,
                "atend": atend,
                "pend": pend,
                "pct": round(pct, 1),
                "label_pct": f"{pct:.1f}%".replace(".", ","),
                "label_pend": f"{pend:,}".replace(",", "."),
            }
        )

    df_origem = pd.DataFrame(origem_stats)
    df_mais_atendeu = df_origem.sort_values("pct", ascending=False).reset_index(drop=True)
    df_maior_pend = df_origem.sort_values("pend", ascending=False).reset_index(drop=True)

    destino_stats = []
    for loja in LOJAS_PADRAO:
        sub = df_calc[df_calc["Loja_Destino"] == loja]
        sol = int(sub["Peças solicitadas"].sum())
        rec = int(sub["Peças atendidas"].sum())
        pct = (rec / sol * 100) if sol > 0 else 0.0
        destino_stats.append(
            {
                "loja": loja,
                "sol": sol,
                "recebido": rec,
                "pct": round(pct, 1),
                "label_rec": f"{rec:,}".replace(",", "."),
                "label_pct": f"{pct:.1f}%".replace(".", ","),
            }
        )

    df_mais_recebeu = pd.DataFrame(destino_stats).sort_values("recebido", ascending=False).reset_index(drop=True)
    return df_mais_atendeu, df_maior_pend, df_mais_recebeu


def criar_grafico_horizontal(df, x_col, y_col, label_col, cor, is_pct=False, tooltips=None):
    if df.empty:
        return None

    max_val = df[x_col].max() if not df.empty else 0
    if is_pct:
        domain = [0, 100]
        axis_x = alt.Axis(
            title=None,
            format="d",
            labelExpr="datum.value + '%'",
            grid=True,
            gridColor="#F1E9DF",
            domainColor="#E6DDD5",
            tickColor="#E6DDD5",
            labelColor="#736B64",
            labelFont="DM Sans",
            labelFontSize=11,
        )
    else:
        domain = [0, max(10, int(max_val * 1.22))]
        axis_x = alt.Axis(
            title=None,
            labelExpr="replace(format(datum.value, ',d'), ',', '.')",
            grid=True,
            gridColor="#F1E9DF",
            domainColor="#E6DDD5",
            tickColor="#E6DDD5",
            labelColor="#736B64",
            labelFont="DM Sans",
            labelFontSize=11,
        )

    axis_y = alt.Axis(
        title=None,
        tickSize=0,
        domainColor="#E6DDD5",
        labelColor="#211F1E",
        labelFont="DM Sans",
        labelFontSize=12,
        labelFontWeight=600,
    )

    bars = (
        alt.Chart(df)
        .mark_bar(cornerRadiusTopRight=6, cornerRadiusBottomRight=6, color=cor, height=22)
        .encode(
            x=alt.X(f"{x_col}:Q", scale=alt.Scale(domain=domain), axis=axis_x),
            y=alt.Y(f"{y_col}:N", sort="-x", axis=axis_y),
            tooltip=tooltips or [alt.Tooltip(f"{y_col}:N", title="Loja")],
        )
    )

    text = (
        alt.Chart(df)
        .mark_text(
            align="left",
            baseline="middle",
            dx=6,
            color="#211F1E",
            font="DM Sans",
            fontSize=11.5,
            fontWeight=700,
        )
        .encode(
            x=f"{x_col}:Q",
            y=alt.Y(f"{y_col}:N", sort="-x"),
            text=f"{label_col}:N",
        )
    )

    return (bars + text).properties(height=210).configure_view(strokeWidth=0)


def renderizar_graficos_rankings(dados: pd.DataFrame) -> None:
    df_mais_atendeu, df_maior_pend, df_mais_recebeu = calcular_rankings_lojas(dados)

    st.html('<div class="section-title">Rankings de Lojas</div>')
    c1, c2, c3 = st.columns(3)

    with c1:
        with st.container(border=True):
            st.html(
                """
                <div style="margin-bottom: 14px;">
                    <div style="font-family: var(--display); font-size: 14px; font-weight: 800; color: var(--ink); letter-spacing: -0.035em; line-height: 1.2;">Lojas que Mais Atenderam</div>
                    <div style="font-family: var(--font); font-size: 11.5px; color: var(--muted); margin-top: 3px;">Ranking por Taxa de Atendimento (%)</div>
                </div>
                """
            )
            ch1 = criar_grafico_horizontal(
                df_mais_atendeu,
                x_col="pct",
                y_col="loja",
                label_col="label_pct",
                cor="#3B82F6",
                is_pct=True,
                tooltips=[
                    alt.Tooltip("loja:N", title="Loja"),
                    alt.Tooltip("label_pct:N", title="% Atendimento"),
                    alt.Tooltip("atend:Q", title="Peças Atendidas", format=",d"),
                    alt.Tooltip("sol:Q", title="Peças Solicitadas", format=",d"),
                ],
            )
            if ch1:
                st.altair_chart(ch1, width="stretch")

    with c2:
        with st.container(border=True):
            st.html(
                """
                <div style="margin-bottom: 14px;">
                    <div style="font-family: var(--display); font-size: 14px; font-weight: 800; color: var(--ink); letter-spacing: -0.035em; line-height: 1.2;">Lojas com Maior Pendência</div>
                    <div style="font-family: var(--font); font-size: 11.5px; color: var(--muted); margin-top: 3px;">Ranking por Volume de Peças Pendentes</div>
                </div>
                """
            )
            ch2 = criar_grafico_horizontal(
                df_maior_pend,
                x_col="pend",
                y_col="loja",
                label_col="label_pend",
                cor="#EF4444",
                is_pct=False,
                tooltips=[
                    alt.Tooltip("loja:N", title="Loja"),
                    alt.Tooltip("label_pend:N", title="Peças Pendentes"),
                    alt.Tooltip("sol:Q", title="Peças Solicitadas", format=",d"),
                ],
            )
            if ch2:
                st.altair_chart(ch2, width="stretch")

    with c3:
        with st.container(border=True):
            st.html(
                """
                <div style="margin-bottom: 14px;">
                    <div style="font-family: var(--display); font-size: 14px; font-weight: 800; color: var(--ink); letter-spacing: -0.035em; line-height: 1.2;">Lojas que Mais Receberam</div>
                    <div style="font-family: var(--font); font-size: 11.5px; color: var(--muted); margin-top: 3px;">Ranking por Peças Recebidas no Destino</div>
                </div>
                """
            )
            ch3 = criar_grafico_horizontal(
                df_mais_recebeu,
                x_col="recebido",
                y_col="loja",
                label_col="label_rec",
                cor="#10B981",
                is_pct=False,
                tooltips=[
                    alt.Tooltip("loja:N", title="Loja"),
                    alt.Tooltip("label_rec:N", title="Peças Recebidas"),
                    alt.Tooltip("label_pct:N", title="% Recebido"),
                    alt.Tooltip("sol:Q", title="Peças Solicitadas", format=",d"),
                ],
            )
            if ch3:
                st.altair_chart(ch3, width="stretch")


def calcular_evolucao_mensal(dados: pd.DataFrame) -> pd.DataFrame:
    if dados.empty or "Data" not in dados.columns:
        return pd.DataFrame()

    df_calc = dados.copy()
    df_calc["Data"] = pd.to_datetime(df_calc["Data"], errors="coerce")
    df_calc = df_calc.dropna(subset=["Data"])
    if df_calc.empty:
        return pd.DataFrame()

    df_calc["ano"] = df_calc["Data"].dt.year
    df_calc["mes_num"] = df_calc["Data"].dt.month
    multi_ano = df_calc["ano"].nunique() > 1

    agrupado = (
        df_calc.groupby(["ano", "mes_num"], as_index=False)
        .agg(
            sol=("Peças solicitadas", "sum"),
            atend=("Peças atendidas", "sum"),
        )
        .sort_values(["ano", "mes_num"])
        .reset_index(drop=True)
    )
    agrupado = agrupado[agrupado["sol"] > 0].reset_index(drop=True)
    if agrupado.empty:
        return pd.DataFrame()

    agrupado["sol"] = agrupado["sol"].astype(int)
    agrupado["atend"] = agrupado["atend"].astype(int)
    agrupado["pct"] = (agrupado["atend"] / agrupado["sol"] * 100).round(1)
    agrupado["mes"] = agrupado.apply(
        lambda r: (
            f"{MESES_PT[int(r['mes_num'])]}/{str(int(r['ano']))[-2:]}"
            if multi_ano
            else MESES_PT[int(r["mes_num"])]
        ),
        axis=1,
    )
    agrupado["label_sol"] = agrupado["sol"].apply(lambda v: f"{v:,}".replace(",", ".") if v > 0 else "")
    agrupado["label_atend"] = agrupado["atend"].apply(lambda v: f"{v:,}".replace(",", ".") if v > 0 else "")
    agrupado["label_pct"] = agrupado["pct"].apply(lambda v: f"{v:.1f}%".replace(".", ","))
    return agrupado


def criar_grafico_evolucao_mensal(df_mes: pd.DataFrame):
    if df_mes.empty:
        return None

    ordem_meses = df_mes["mes"].tolist()
    max_qtd = max(10, int(df_mes["sol"].max() * 1.18))
    max_pct = max(100, int(df_mes["pct"].max() * 1.12))

    axis_x = alt.Axis(
        title=None,
        tickSize=0,
        labelAngle=0,
        domainColor="#E6DDD5",
        labelColor="#4D4742",
        labelFont="DM Sans",
        labelFontSize=11.5,
        labelFontWeight=600,
    )
    axis_y_qtd = alt.Axis(
        title="Peças",
        orient="left",
        titleColor="#736B64",
        titleFont="DM Sans",
        titleFontSize=11,
        titleFontWeight=700,
        titlePadding=10,
        labelExpr="replace(format(datum.value, ',d'), ',', '.')",
        grid=True,
        gridColor="#F1E9DF",
        domainColor="#E6DDD5",
        tickColor="#E6DDD5",
        labelColor="#736B64",
        labelFont="DM Sans",
        labelFontSize=11,
    )
    axis_y_pct = alt.Axis(
        title="% Atendimento",
        orient="right",
        titleColor="#736B64",
        titleFont="DM Sans",
        titleFontSize=11,
        titleFontWeight=700,
        titlePadding=10,
        format="d",
        labelExpr="datum.value + '%'",
        grid=False,
        domainColor="#E6DDD5",
        tickColor="#E6DDD5",
        labelColor="#736B64",
        labelFont="DM Sans",
        labelFontSize=11,
    )

    tooltips_mes = [
        alt.Tooltip("mes:N", title="Mês"),
        alt.Tooltip("label_sol:N", title="Qtd Solicitada"),
        alt.Tooltip("label_atend:N", title="Qtd Atendida"),
        alt.Tooltip("label_pct:N", title="% Atendimento"),
    ]

    bar_sol = (
        alt.Chart(df_mes)
        .mark_bar(xOffset=-15, size=26, color="#94A3B8", cornerRadiusTopLeft=4, cornerRadiusTopRight=4)
        .encode(
            x=alt.X("mes:N", sort=ordem_meses, axis=axis_x),
            y=alt.Y("sol:Q", scale=alt.Scale(domain=[0, max_qtd]), axis=axis_y_qtd),
            tooltip=tooltips_mes,
        )
    )

    label_sol = (
        alt.Chart(df_mes)
        .mark_text(dx=-15, baseline="bottom", dy=-4, color="#211F1E", font="DM Sans", fontSize=10.5, fontWeight=700)
        .encode(
            x=alt.X("mes:N", sort=ordem_meses),
            y=alt.Y("sol:Q", scale=alt.Scale(domain=[0, max_qtd])),
            text="label_sol:N",
        )
    )

    bar_atend = (
        alt.Chart(df_mes)
        .mark_bar(xOffset=15, size=26, color="#3B82F6", cornerRadiusTopLeft=4, cornerRadiusTopRight=4)
        .encode(
            x=alt.X("mes:N", sort=ordem_meses, axis=axis_x),
            y=alt.Y("atend:Q", scale=alt.Scale(domain=[0, max_qtd]), axis=axis_y_qtd),
            tooltip=tooltips_mes,
        )
    )

    label_atend = (
        alt.Chart(df_mes)
        .mark_text(dx=15, baseline="bottom", dy=-4, color="#1E40AF", font="DM Sans", fontSize=10.5, fontWeight=700)
        .encode(
            x=alt.X("mes:N", sort=ordem_meses),
            y=alt.Y("atend:Q", scale=alt.Scale(domain=[0, max_qtd])),
            text="label_atend:N",
        )
    )

    line = (
        alt.Chart(df_mes)
        .mark_line(interpolate="monotone", strokeWidth=3, color="#10B981")
        .encode(
            x=alt.X("mes:N", sort=ordem_meses),
            y=alt.Y("pct:Q", scale=alt.Scale(domain=[0, max_pct]), axis=axis_y_pct),
        )
    )

    points = (
        alt.Chart(df_mes)
        .mark_point(filled=True, fill="#FFFFFF", stroke="#10B981", strokeWidth=2.5, size=70)
        .encode(
            x=alt.X("mes:N", sort=ordem_meses),
            y=alt.Y("pct:Q", scale=alt.Scale(domain=[0, max_pct])),
            tooltip=tooltips_mes,
        )
    )

    pct_labels = (
        alt.Chart(df_mes)
        .mark_text(dy=-13, color="#047857", font="DM Sans", fontSize=11, fontWeight=700)
        .encode(
            x=alt.X("mes:N", sort=ordem_meses),
            y=alt.Y("pct:Q", scale=alt.Scale(domain=[0, max_pct])),
            text="label_pct:N",
        )
    )

    return (
        alt.layer(
            alt.layer(bar_sol, label_sol, bar_atend, label_atend),
            alt.layer(line, points, pct_labels),
        )
        .resolve_scale(y="independent")
        .properties(height=340)
        .configure_view(strokeWidth=0)
    )


def renderizar_grafico_evolucao_mensal(dados: pd.DataFrame) -> None:
    df_mes = calcular_evolucao_mensal(dados)
    if df_mes.empty:
        return

    st.html('<div class="section-title">Evolução Mensal</div>')
    with st.container(border=True):
        st.html(
            """
            <div style="margin-bottom: 10px;">
                <div style="font-family: var(--display); font-size: 14px; font-weight: 800; color: var(--ink); letter-spacing: -0.035em; line-height: 1.2;">Evolução Mês a Mês das Solicitações Atendidas</div>
                <div style="font-family: var(--font); font-size: 11.5px; color: var(--muted); margin-top: 3px;">Comparativo de Volume Solicitado vs Atendido e Taxa de Atendimento (%)</div>
            </div>
            <div style="display: flex; flex-wrap: wrap; justify-content: center; align-items: center; gap: 18px; margin: 4px 0 8px 0; font-family: var(--font); font-size: 12px; color: var(--text); font-weight: 600;">
                <span style="display: inline-flex; align-items: center; gap: 6px;">
                    <span style="width: 18px; height: 10px; border-radius: 3px; background: #94A3B8; display: inline-block;"></span>
                    Qtd Solicitada
                </span>
                <span style="display: inline-flex; align-items: center; gap: 6px;">
                    <span style="width: 18px; height: 10px; border-radius: 3px; background: #3B82F6; display: inline-block;"></span>
                    Qtd Atendida
                </span>
                <span style="display: inline-flex; align-items: center; gap: 6px;">
                    <span style="position: relative; width: 20px; height: 10px; display: inline-flex; align-items: center; justify-content: center;">
                        <span style="width: 20px; height: 2.5px; background: #10B981; display: block;"></span>
                        <span style="position: absolute; width: 8px; height: 8px; border-radius: 50%; background: #FFFFFF; border: 2px solid #10B981;"></span>
                    </span>
                    % Atendimento
                </span>
            </div>
            """
        )
        ch_evolucao = criar_grafico_evolucao_mensal(df_mes)
        if ch_evolucao:
            st.altair_chart(ch_evolucao, width="stretch")


def calcular_desempenho_mercadologico(dados: pd.DataFrame, coluna: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    if dados.empty or coluna not in dados.columns:
        return pd.DataFrame(), pd.DataFrame()

    df_calc = dados.copy()
    df_calc[coluna] = df_calc[coluna].fillna("").astype(str).str.strip()
    df_calc = df_calc[(df_calc[coluna] != "") & (~df_calc[coluna].isin(["Não informado", "Nao Informado"]))]
    if df_calc.empty:
        return pd.DataFrame(), pd.DataFrame()

    agrupado = df_calc.groupby(coluna, as_index=False).agg(
        sol=("Peças solicitadas", "sum"),
        atend=("Peças atendidas", "sum"),
    )
    agrupado["sol"] = agrupado["sol"].astype(int)
    agrupado["atend"] = agrupado["atend"].astype(int)
    agrupado = agrupado[agrupado["sol"] > 0].reset_index(drop=True)
    if agrupado.empty:
        return pd.DataFrame(), pd.DataFrame()

    agrupado["pend"] = (agrupado["sol"] - agrupado["atend"]).clip(lower=0).astype(int)
    agrupado["pct"] = (agrupado["atend"] / agrupado["sol"] * 100).round(1)
    agrupado = agrupado.rename(columns={coluna: "nome"})
    agrupado["nome_curto"] = agrupado["nome"].apply(lambda s: s[:25] + "..." if len(s) > 25 else s)
    agrupado["label_sol"] = agrupado["sol"].apply(lambda v: f"{v:,}".replace(",", "."))
    agrupado["label_atend"] = agrupado["atend"].apply(lambda v: f"{v:,}".replace(",", "."))
    agrupado["label_pend"] = agrupado["pend"].apply(lambda v: f"{v:,}".replace(",", "."))
    agrupado["label_pct"] = agrupado["pct"].apply(lambda v: f"{v:.1f}%".replace(".", ","))

    df_graf = agrupado.sort_values(["atend", "sol"], ascending=[False, False]).reset_index(drop=True)
    if coluna in ("Categoria", "Subgrupo"):
        df_graf = df_graf.head(12).reset_index(drop=True)

    df_tab = agrupado.sort_values(["pct", "atend"], ascending=[False, False]).reset_index(drop=True)
    if coluna in ("Categoria", "Subgrupo"):
        df_tab = df_tab.head(50).reset_index(drop=True)

    return df_graf, df_tab


def criar_grafico_mercadologico(df_graf: pd.DataFrame, dimensao: str, cor_atendido: str = "#3B82F6"):
    if df_graf.empty:
        return None

    ordem_y = df_graf["nome_curto"].tolist()
    df_stack = df_graf.melt(
        id_vars=["nome", "nome_curto", "label_sol", "label_atend", "label_pend", "label_pct"],
        value_vars=["atend", "pend"],
        var_name="tipo",
        value_name="qtd",
    )
    df_stack["serie"] = df_stack["tipo"].map({"atend": "Atendido", "pend": "Pendente"})
    df_stack["ordem_stack"] = df_stack["tipo"].map({"atend": 1, "pend": 2})

    max_total = max(10, int((df_graf["atend"] + df_graf["pend"]).max() * 1.08))
    altura = max(280, min(430, len(ordem_y) * 32 + 50))

    axis_x = alt.Axis(
        title=None,
        labelExpr="replace(format(datum.value, ',d'), ',', '.')",
        grid=True,
        gridColor="#F1E9DF",
        domainColor="#E6DDD5",
        tickColor="#E6DDD5",
        labelColor="#736B64",
        labelFont="DM Sans",
        labelFontSize=11,
    )
    axis_y = alt.Axis(
        title=None,
        tickSize=0,
        domainColor="#E6DDD5",
        labelColor="#211F1E",
        labelFont="DM Sans",
        labelFontSize=11,
        labelFontWeight=600,
        labelLimit=180,
    )

    return (
        alt.Chart(df_stack)
        .mark_bar(height=20)
        .encode(
            x=alt.X("qtd:Q", stack="zero", scale=alt.Scale(domain=[0, max_total]), axis=axis_x),
            y=alt.Y("nome_curto:N", sort=ordem_y, axis=axis_y),
            color=alt.Color(
                "serie:N",
                scale=alt.Scale(domain=["Atendido", "Pendente"], range=[cor_atendido, "#FCA5A5"]),
                legend=None,
            ),
            order=alt.Order("ordem_stack:Q", sort="ascending"),
            tooltip=[
                alt.Tooltip("nome:N", title=dimensao),
                alt.Tooltip("label_sol:N", title="Total Solicitado"),
                alt.Tooltip("label_atend:N", title="Atendido"),
                alt.Tooltip("label_pend:N", title="Pendente"),
                alt.Tooltip("label_pct:N", title="% Atendimento"),
            ],
        )
        .properties(height=altura)
        .configure_view(strokeWidth=0)
    )


@st.fragment
def renderizar_desempenho_mercadologico(dados: pd.DataFrame) -> None:
    st.html('<div class="section-title">Desempenho Mercadológico</div>')
    cores_dim = {"Setor": "#3B82F6", "Categoria": "#6366F1", "Subgrupo": "#8B5CF6"}

    with st.container(border=True):
        c_titulo, c_tabs = st.columns([2.4, 1.2], vertical_alignment="center")
        with c_titulo:
            st.html(
                """
                <div>
                    <div style="font-family: var(--display); font-size: 14px; font-weight: 800; color: var(--ink); letter-spacing: -0.035em; line-height: 1.2;">Desempenho por Setor, Categoria e Subgrupo</div>
                    <div style="font-family: var(--font); font-size: 11.5px; color: var(--muted); margin-top: 3px;">Análise de quais itens tiveram melhor desempenho de transferência</div>
                </div>
                """
            )
        with c_tabs:
            dimensao = st.segmented_control(
                "Dimensão",
                options=["Setor", "Categoria", "Subgrupo"],
                default="Setor",
                label_visibility="collapsed",
                key="aud_dim_mercadologico",
                width="stretch",
            ) or "Setor"

        df_graf, df_tab = calcular_desempenho_mercadologico(dados, dimensao)
        if df_graf.empty or df_tab.empty:
            st.info(f"Sem dados suficientes para exibir o desempenho por {dimensao.lower()}.")
            return

        cor_atend = cores_dim.get(dimensao, "#3B82F6")
        col_graf, col_tab = st.columns([1.35, 1], vertical_alignment="top")

        with col_graf:
            st.html(
                f"""
                <div style="display: flex; justify-content: center; align-items: center; gap: 18px; margin: 4px 0 6px 0; font-family: var(--font); font-size: 12px; color: var(--text); font-weight: 600;">
                    <span style="display: inline-flex; align-items: center; gap: 6px;">
                        <span style="width: 18px; height: 10px; border-radius: 3px; background: {cor_atend}; display: inline-block;"></span>
                        Atendido
                    </span>
                    <span style="display: inline-flex; align-items: center; gap: 6px;">
                        <span style="width: 18px; height: 10px; border-radius: 3px; background: #FCA5A5; display: inline-block;"></span>
                        Pendente
                    </span>
                </div>
                """
            )
            ch_merc = criar_grafico_mercadologico(df_graf, dimensao, cor_atendido=cor_atend)
            if ch_merc:
                st.altair_chart(ch_merc, width="stretch")

        with col_tab:
            linhas_html = []
            for _, r in df_tab.iterrows():
                nome_esc = escape(str(r["nome"]))
                linhas_html.append(
                    f'<tr style="border-bottom: 1px solid #F1E9DF;">'
                    f'<td style="padding: 8px 10px; font-weight: 600; color: #211F1E;" title="{nome_esc}">{nome_esc}</td>'
                    f'<td style="padding: 8px 10px; text-align: right; color: #4D4742; font-variant-numeric: tabular-nums;">{r["label_sol"]}</td>'
                    f'<td style="padding: 8px 10px; text-align: right; font-weight: 700; color: {cor_atend}; font-variant-numeric: tabular-nums;">{r["label_atend"]}</td>'
                    f'<td style="padding: 8px 10px; text-align: right; font-weight: 700; color: #E11D48; font-variant-numeric: tabular-nums;">{r["label_pend"]}</td>'
                    f'<td style="padding: 8px 10px; text-align: right; font-weight: 700; color: #059669; font-variant-numeric: tabular-nums;">{r["label_pct"]}</td>'
                    f"</tr>"
                )

            st.html(
                f"""
                <div style="max-height: 410px; overflow-y: auto; border: 1px solid var(--line, #E6DDD5); border-radius: 12px; background: #FFFFFF;">
                    <table style="width: 100%; border-collapse: collapse; font-family: var(--font, 'DM Sans', sans-serif); font-size: 11.5px; text-align: left;">
                        <thead style="position: sticky; top: 0; background: #F8EEE6; color: #736B64; text-transform: uppercase; font-size: 10.5px; font-weight: 800; letter-spacing: 0.04em; z-index: 1;">
                            <tr>
                                <th style="padding: 9px 10px;">{escape(dimensao.upper())}</th>
                                <th style="padding: 9px 10px; text-align: right;">Solicitado</th>
                                <th style="padding: 9px 10px; text-align: right;">Atendido</th>
                                <th style="padding: 9px 10px; text-align: right;">Pendente</th>
                                <th style="padding: 9px 10px; text-align: right;">% Atend.</th>
                            </tr>
                        </thead>
                        <tbody>{''.join(linhas_html)}</tbody>
                    </table>
                </div>
                """
            )


def _filtrar_base_detalhada(dados: pd.DataFrame, termo_tabela: str = "") -> pd.DataFrame:
    if dados.empty:
        return pd.DataFrame()
    termo_limpo = str(termo_tabela or "").strip().lower()
    if not termo_limpo:
        return dados
    cols_busca = [c for c in ("SKU", "Modelo", "Produto", "Nota fiscal", "Marca") if c in dados.columns]
    if not cols_busca:
        return dados
    mascara = pd.Series(False, index=dados.index)
    for col in cols_busca:
        mascara |= dados[col].astype(str).str.lower().str.contains(termo_limpo, na=False, regex=False)
    return dados.loc[mascara]


def _formatar_base_detalhada(df_fatia: pd.DataFrame) -> pd.DataFrame:
    if df_fatia.empty:
        return pd.DataFrame()

    df_base = df_fatia.copy()
    datas = pd.to_datetime(df_base["Data"], errors="coerce")
    df_base["DATA"] = datas.dt.strftime("%d/%m/%Y").fillna("-")
    df_base["MÊS"] = datas.dt.month.map(MESES_PT).fillna("-")
    df_base["SEÇÃO"] = df_base["Setor"].astype(str)
    df_base["CATEGORIA"] = df_base["Categoria"].astype(str)

    skus = df_base["SKU"].fillna("").astype(str).str.strip() if "SKU" in df_base.columns else [""] * len(df_base)
    prods = df_base["Produto"].fillna("").astype(str).str.strip() if "Produto" in df_base.columns else [""] * len(df_base)
    df_base["PRODUTO"] = [
        f"{s} - {p}" if s and p and not p.startswith(s) else (p or s or "-")
        for s, p in zip(skus, prods)
    ]
    df_base["ORIGEM"] = df_base["Origem"].astype(str)
    df_base["DESTINO"] = df_base["Destino"].astype(str)
    df_base["SOL."] = pd.to_numeric(df_base["Peças solicitadas"], errors="coerce").fillna(0).astype(int)
    df_base["ATEND."] = pd.to_numeric(df_base["Peças atendidas"], errors="coerce").fillna(0).astype(int)
    df_base["PEND."] = pd.to_numeric(df_base["Peças pendentes"], errors="coerce").fillna(0).astype(int)
    df_base["STATUS"] = df_base["Status"].astype(str)
    df_base["NF"] = df_base["Nota fiscal"].fillna("-").astype(str).replace({"": "-", "nan": "-", "None": "-"})
    df_base["LEADTIME"] = [
        f"{int(v)} d" if pd.notna(v) and float(v) >= 0 else "-"
        for v in df_base["Leadtime"]
    ]

    return df_base[
        [
            "DATA", "MÊS", "SEÇÃO", "CATEGORIA", "PRODUTO",
            "ORIGEM", "DESTINO", "SOL.", "ATEND.", "PEND.",
            "STATUS", "NF", "LEADTIME",
        ]
    ].reset_index(drop=True)


def preparar_base_detalhada(dados: pd.DataFrame, termo_tabela: str = "") -> pd.DataFrame:
    return _formatar_base_detalhada(_filtrar_base_detalhada(dados, termo_tabela))


def _badge_status_html(status: str) -> str:
    if status == "Realizado":
        return '<span style="display:inline-block;padding:2px 8px;border-radius:999px;font-size:10.5px;font-weight:700;background:#E9F6ED;color:#267046;white-space:nowrap;">Realizado</span>'
    if status == "Transferido Parcialmente":
        return '<span style="display:inline-block;padding:2px 8px;border-radius:999px;font-size:10.5px;font-weight:700;background:#FFF0D9;color:#A56623;white-space:nowrap;">Parcial</span>'
    return '<span style="display:inline-block;padding:2px 8px;border-radius:999px;font-size:10.5px;font-weight:700;background:#FFF0ED;color:#B9483F;white-space:nowrap;">Não Realizado</span>'


def _ir_para_pagina_auditoria(pagina: int) -> None:
    st.session_state["aud_tabela_pagina"] = pagina


@st.fragment
def renderizar_base_detalhada(dados: pd.DataFrame) -> None:
    st.html('<div class="section-title">Base de Dados Detalhada</div>')

    with st.container(border=True):
        c_titulo, c_busca = st.columns([2.2, 1], vertical_alignment="center")
        with c_titulo:
            st.html(
                """
                <div>
                    <div style="font-family: var(--display); font-size: 14px; font-weight: 800; color: var(--ink); letter-spacing: -0.035em; line-height: 1.2;">Base de Dados Detalhada</div>
                    <div style="font-family: var(--font); font-size: 11.5px; color: var(--muted); margin-top: 3px;">Consulta individual dos registros de remanejamento</div>
                </div>
                """
            )
        with c_busca:
            termo_tabela = st.text_input(
                "Buscar na base detalhada",
                placeholder="Buscar código, produto ou NF...",
                label_visibility="collapsed",
                key="aud_busca_tabela",
            )

        df_filtrado = _filtrar_base_detalhada(dados, termo_tabela)
        total = len(df_filtrado)
        if total == 0:
            st.info("Nenhum registro encontrado para a consulta.")
            return

        page_size = 50
        total_pages = max(1, (total + page_size - 1) // page_size)

        assinatura_filtro = (total, termo_tabela.strip().lower())
        if st.session_state.get("aud_tabela_assinatura") != assinatura_filtro:
            st.session_state["aud_tabela_assinatura"] = assinatura_filtro
            st.session_state["aud_tabela_pagina"] = 1

        pagina = max(1, min(st.session_state.get("aud_tabela_pagina", 1), total_pages))
        st.session_state["aud_tabela_pagina"] = pagina

        inicio = (pagina - 1) * page_size
        fim = min(inicio + page_size, total)
        df_pag = _formatar_base_detalhada(df_filtrado.iloc[inicio:fim])

        linhas_html = []
        for _, r in df_pag.iterrows():
            badge = _badge_status_html(r["STATUS"])
            prod_esc = escape(str(r["PRODUTO"]))
            linhas_html.append(
                f'<tr style="border-bottom: 1px solid #F1E9DF;">'
                f'<td style="padding: 8px 10px; font-family: var(--mono, monospace); font-size: 11px; white-space: nowrap; color: #4D4742;">{escape(str(r["DATA"]))}</td>'
                f'<td style="padding: 8px 10px; white-space: nowrap; color: #4D4742;">{escape(str(r["MÊS"]))}</td>'
                f'<td style="padding: 8px 10px; white-space: nowrap; font-weight: 600; color: #211F1E;">{escape(str(r["SEÇÃO"]))}</td>'
                f'<td style="padding: 8px 10px; white-space: nowrap; color: #4D4742;">{escape(str(r["CATEGORIA"]))}</td>'
                f'<td style="padding: 8px 10px; min-width: 280px; font-weight: 500; color: #211F1E;" title="{prod_esc}">{prod_esc}</td>'
                f'<td style="padding: 8px 10px; white-space: nowrap; font-weight: 600; color: #211F1E;">{escape(str(r["ORIGEM"]))}</td>'
                f'<td style="padding: 8px 10px; white-space: nowrap; color: #4D4742;">{escape(str(r["DESTINO"]))}</td>'
                f'<td style="padding: 8px 10px; text-align: center; font-weight: 700; color: #211F1E; font-variant-numeric: tabular-nums;">{r["SOL."]}</td>'
                f'<td style="padding: 8px 10px; text-align: center; font-weight: 700; color: #059669; font-variant-numeric: tabular-nums;">{r["ATEND."]}</td>'
                f'<td style="padding: 8px 10px; text-align: center; font-weight: 700; color: #E11D48; font-variant-numeric: tabular-nums;">{r["PEND."]}</td>'
                f'<td style="padding: 8px 10px; text-align: center;">{badge}</td>'
                f'<td style="padding: 8px 10px; text-align: center; font-family: var(--mono, monospace); font-size: 11px; color: #4D4742;">{escape(str(r["NF"]))}</td>'
                f'<td style="padding: 8px 10px; text-align: center; white-space: nowrap; color: #4D4742;">{escape(str(r["LEADTIME"]))}</td>'
                f"</tr>"
            )

        st.html(
            f"""
            <div style="overflow-x: auto; max-height: 520px; overflow-y: auto; border: 1px solid var(--line, #E6DDD5); border-radius: 12px; background: #FFFFFF; margin-top: 8px;">
                <table style="width: 100%; border-collapse: collapse; font-family: var(--font, 'DM Sans', sans-serif); font-size: 11.5px; text-align: left;">
                    <thead style="position: sticky; top: 0; background: #F8EEE6; color: #736B64; text-transform: uppercase; font-size: 10.5px; font-weight: 800; letter-spacing: 0.04em; z-index: 1;">
                        <tr>
                            <th style="padding: 10px;">DATA</th>
                            <th style="padding: 10px;">MÊS</th>
                            <th style="padding: 10px;">SEÇÃO</th>
                            <th style="padding: 10px;">CATEGORIA</th>
                            <th style="padding: 10px;">PRODUTO</th>
                            <th style="padding: 10px;">ORIGEM</th>
                            <th style="padding: 10px;">DESTINO</th>
                            <th style="padding: 10px; text-align: center;">SOL.</th>
                            <th style="padding: 10px; text-align: center;">ATEND.</th>
                            <th style="padding: 10px; text-align: center;">PEND.</th>
                            <th style="padding: 10px; text-align: center;">STATUS</th>
                            <th style="padding: 10px; text-align: center;">NF</th>
                            <th style="padding: 10px; text-align: center;">LEADTIME</th>
                        </tr>
                    </thead>
                    <tbody>{''.join(linhas_html)}</tbody>
                </table>
            </div>
            """
        )

        c_info, c_prev, c_pag, c_next = st.columns([3, 0.8, 1.1, 0.8], vertical_alignment="center")
        with c_info:
            st.caption(f"Mostrando **{inicio + 1}** a **{fim}** de **{total:,}** registros".replace(",", "."))
        with c_prev:
            st.button(
                "Anterior",
                key="aud_tab_prev",
                disabled=(pagina <= 1),
                width="stretch",
                on_click=_ir_para_pagina_auditoria,
                args=(pagina - 1,),
            )
        with c_pag:
            st.markdown(
                f"<div style='text-align:center;font-size:12px;color:#736B64;font-weight:600;'>Pág. {pagina} de {total_pages}</div>",
                unsafe_allow_html=True,
            )
        with c_next:
            st.button(
                "Próxima",
                key="aud_tab_next",
                disabled=(pagina >= total_pages),
                width="stretch",
                on_click=_ir_para_pagina_auditoria,
                args=(pagina + 1,),
            )


def mostrar_auditoria() -> None:
    st.html(
        """
        <div class="page-intro">
            <div class="eyebrow">03 / Acompanhamento</div>
            <h2>Auditoria</h2>
            <p>Acompanhe solicitações de remanejamento, atendimento por notas fiscais e indicadores operacionais.</p>
        </div>
        """
    )

    titulo, atualizar = st.columns([4, 1], vertical_alignment="center")
    with titulo:
        st.html('<div class="section-title">Painel de Auditoria</div>')
    with atualizar:
        if st.button("Atualizar", icon=":material/refresh:", width="stretch", key="aud_atualizar"):
            carregar_auditoria.clear()
            ultima_data_solicitacao.clear()

    try:
        ultima = ultima_data_solicitacao()
    except Exception:
        st.error("Não foi possível consultar as solicitações. Tente atualizar novamente.")
        return

    if ultima is None:
        st.info("Ainda não há solicitações registradas no banco de dados.")
        return

    st.caption(f"Último registro com solicitações: **{ultima:%d/%m/%Y}**. Selecione o período para análise:")

    if "aud_data_inicial" not in st.session_state:
        st.session_state["aud_data_inicial"] = ultima - timedelta(days=120)
    if "aud_data_final" not in st.session_state:
        st.session_state["aud_data_final"] = ultima

    with st.container(border=True):
        inicio, fim = st.columns(2)
        with inicio:
            data_inicial = st.date_input("Data inicial", format="DD/MM/YYYY", key="aud_data_inicial")
        with fim:
            data_final = st.date_input("Data final", format="DD/MM/YYYY", key="aud_data_final")

        btn1, btn2, btn3 = st.columns(3)
        with btn1:
            st.button(
                "Último dia registrado",
                on_click=definir_periodo_auditoria,
                args=(ultima, ultima),
                key="btn_aud_ultimo",
                width="stretch",
            )
        with btn2:
            st.button(
                "Mês do último registro",
                on_click=definir_periodo_auditoria,
                args=(ultima.replace(day=1), ultima),
                key="btn_aud_mes",
                width="stretch",
            )
        with btn3:
            st.button(
                f"Todo o período ({ultima.year})",
                on_click=definir_periodo_auditoria,
                args=(date(ultima.year, 1, 1), ultima),
                key="btn_aud_ano",
                width="stretch",
            )

    if data_inicial is None or data_final is None or data_inicial > data_final:
        st.warning("Escolha um período válido: a data inicial deve ser anterior ou igual à final.")
        return

    try:
        dados = carregar_auditoria(data_inicial, data_final)
    except Exception:
        logger.exception("Falha ao consultar auditoria do período selecionado.")
        st.error("Não foi possível consultar as solicitações desse período. Tente atualizar novamente.")
        return

    if dados.empty:
        renderizar_cards_kpi(calcular_kpis(dados))
        st.info("Não há solicitações registradas no período selecionado.")
        return

    st.html('<div class="section-title">Filtros</div>')

    filtros: dict[str, list[str]] = {}
    with st.expander("Filtros"):
        f_col1, f_col2, f_col3, f_col4 = st.columns(4)
        for container, coluna, chave in [
            (f_col1, "Setor", "aud_setor"),
            (f_col2, "Categoria", "aud_categoria"),
            (f_col3, "Marca", "aud_marca"),
            (f_col4, "Usuário", "aud_usuario"),
        ]:
            opcoes = sorted(dados[coluna].unique().tolist())
            if chave in st.session_state:
                atuais = st.session_state[chave]
                validos = [valor for valor in atuais if valor in opcoes]
                if validos != atuais:
                    st.session_state[chave] = validos
            with container:
                filtros[coluna] = st.multiselect(coluna, opcoes, placeholder="Todos", key=chave)

        f_col5, f_col6, f_col7 = st.columns(3)
        for container, coluna, chave in [
            (f_col5, "Origem", "aud_origem"),
            (f_col6, "Destino", "aud_destino"),
            (f_col7, "Status", "aud_status"),
        ]:
            opcoes = sorted(dados[coluna].unique().tolist())
            if chave in st.session_state:
                atuais = st.session_state[chave]
                validos = [valor for valor in atuais if valor in opcoes]
                if validos != atuais:
                    st.session_state[chave] = validos
            with container:
                filtros[coluna] = st.multiselect(coluna, opcoes, placeholder="Todos", key=chave)

    col_busca, col_limpar = st.columns([4, 1], vertical_alignment="bottom")
    with col_busca:
        termo = st.text_input(
            "Busca",
            placeholder="Busque por código SKU, produto, modelo ou nota fiscal...",
            label_visibility="collapsed",
            key="busca_auditoria",
        )
    with col_limpar:
        st.button(
            "Limpar filtros",
            on_click=limpar_filtros_auditoria,
            icon=":material/filter_alt_off:",
            width="stretch",
            key="btn_limpar_aud",
        )

    exibidos = filtrar_auditoria(dados, filtros, termo)
    kpis = calcular_kpis(exibidos)
    renderizar_cards_kpi(kpis)

    if exibidos.empty:
        st.info("Nenhuma solicitação corresponde aos filtros selecionados.")
        return

    st.caption(
        f"{len(exibidos):,} de {len(dados):,} solicitações · "
        f"{kpis['tot_sol']:,} peças pedidas · {kpis['tot_atend']:,} atendidas · "
        f"{kpis['tot_pend']:,} pendentes".replace(",", ".")
    )

    renderizar_graficos_rankings(exibidos)
    renderizar_grafico_evolucao_mensal(exibidos)
    renderizar_desempenho_mercadologico(exibidos)
    renderizar_base_detalhada(exibidos)
