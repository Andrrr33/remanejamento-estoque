# Arquitetura da aplicação

## Fluxo de execução e camadas

A aplicação separa a interface Streamlit (isolada por `@st.fragment`) das regras de cálculo, auditoria, persistência e autenticação:

```mermaid
flowchart LR
    U["Navegador do usuário"] -->|"HTTP / HTTPS"| APP["app.py (Interface Streamlit)"]
    U -->|"Cookie Same-Origin (st.components.v2)"| BRIDGE["session_bridge.py"]
    APP --> AUTH["auth.py (Identidade, throttling e sessão)"]
    APP --> DATA["real_data.py (Consultas, caches e Excel)"]
    APP --> AUD["auditoria.py (KPIs, Altair e base paginada)"]
    DATA --> CALC["calculos.py (Algoritmos de estoque)"]
    CALC --> DEMO["dados_demo.py (Catálogo, saldos e vendas 60d)"]
    DATA --> DEMO
    AUD --> DEMO
    DATA --> DB[("banco_local.py (SQLite)")]
    AUD --> DB
    AUTH --> DB
```

## Ciclo de uma solicitação de transferência

```mermaid
sequenceDiagram
    participant Usuario as Usuário
    participant Tela as app.py (Streamlit)
    participant Calculo as calculos.py
    participant Dados as real_data.py
    participant Auth as auth.py
    participant SQLite as portfolio.sqlite3

    Usuario->>Tela: Filtra catálogo (ou acumula múltiplos SKUs) e escolhe estratégia
    Tela->>Calculo: Calcula sugestões (Concentrar, Distribuir ou Pontas)
    Calculo-->>Tela: Lista de transferências sugeridas por origem e destino
    Usuario->>Tela: Confirma o registro do plano
    Tela->>Dados: gravar_novas_solicitacoes(sugestoes)
    Dados->>Auth: exigir_sessao_ativa() valida token ativo e perfil
    Auth-->>Dados: Conta autenticada
    Dados->>SQLite: BEGIN IMMEDIATE, confere duplicatas pendentes e grava
    Dados-->>Tela: Quantidade registrada, ignorada e invalidação de caches
    Tela-->>Usuario: Exibe confirmação e atualiza indicadores
```

## Decisões técnicas

### Persistência híbrida na demonstração

O catálogo de produtos, os saldos de estoque e as vendas dos últimos 60 dias vêm de funções determinísticas em `dados_demo.py`, garantindo cenários de excesso, ruptura, grade furada e histórico multi-mês prontos para avaliação. Já as contas de usuário, solicitações de cadastro pendentes, sessões, recuperações de senha e novas solicitações de transferência são persistidos em `dados/portfolio.sqlite3` por `banco_local.py`.

### Isolamento de renderização e caches

As três abas principais (`painel_transferencias`, `painel_pontas`, `painel_auditoria`), o painel administrativo da barra lateral (`painel_pendencias_admin`) e os blocos internos da Auditoria (`renderizar_desempenho_mercadologico` e `renderizar_base_detalhada`) rodam em `@st.fragment`, evitando reexecuções desnecessárias da página inteira em interações locais. Consultas de catálogo, opções de filtros, planos calculados e indicadores de auditoria usam `@st.cache_data` e são invalidados automaticamente em `limpar_cache_dados()` após novas gravações.

### Continuidade da sessão sem porta paralela

O módulo `session_bridge.py` utiliza `st.components.v2` para gerenciar um cookie same-origin (`SameSite=Strict`, `Max-Age=300`, `Secure` sob HTTPS) diretamente no navegador, sem subir servidor HTTP secundário e sem disparar reruns durante rolagem ou digitação. Isso garante funcionamento consistente tanto em execução local quanto em nuvem (Streamlit Community Cloud).
