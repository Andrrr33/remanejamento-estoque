"""Estrutura e estado do guia inicial do aplicativo."""
from __future__ import annotations

VERSAO_GUIA = 1

ETAPAS_GERAIS: tuple[tuple[str, str], ...] = (
    ("Bem-vindo", "Este guia apresenta as telas principais. Use Próximo e Voltar para navegar."),
    ("Transferências", "Pesquise produtos (inclusive múltiplos códigos), selecione os SKUs e escolha um plano de transferência."),
    ("Auditoria", "Consulte solicitações, rankings de lojas, evolução mensal, desempenho mercadológico e a base detalhada."),
    ("Sua conta", "Use a barra lateral para alterar sua senha ou encerrar a sessão."),
)

ETAPA_PONTAS: tuple[str, str] = (
    "Transferência de Pontas",
    "Consulte as sugestões para recompor grades incompletas e confira antes de registrar.",
)

ETAPA_ADMIN: tuple[str, str] = (
    "Ferramentas do administrador",
    "Na barra lateral, aprove ou recuse novos cadastros, atenda pedidos de recuperação e baixe o relatório Excel por período.",
)


def etapas_para(perfil: str | None) -> tuple[tuple[str, str], ...]:
    if perfil == "admin":
        return (
            ETAPAS_GERAIS[0],
            ETAPAS_GERAIS[1],
            ETAPA_PONTAS,
            ETAPAS_GERAIS[2],
            ETAPAS_GERAIS[3],
            ETAPA_ADMIN,
        )
    return ETAPAS_GERAIS
