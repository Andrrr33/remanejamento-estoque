# Estrutura e responsabilidades dos módulos

| Arquivo ou pasta | Responsabilidade | O que não deve conter |
| --- | --- | --- |
| `app.py` | Telas, busca multi-SKU com sugestões ao vivo, tabelas editáveis, diálogos, navegação por perfil e barra lateral Admin | Consultas SQL ou lógica de cálculo de estoque |
| `auditoria.py` | Conciliação de solicitações com NFs (`-2` a `+10` dias), 6 KPIs, gráficos Altair (rankings, evolução mensal, mercadológico) e base detalhada paginada | Regras de autenticação ou gravação de solicitações |
| `calculos.py` | Regras de distribuição cadenciada, concentração, pontas de grade e auditoria | Dependência de sessão do Streamlit ou escrita no banco |
| `real_data.py` | Leitura de dados com cache, busca multi-SKU, validação transacional de solicitações e geração de planilha Excel sanitizada | Componentes visuais |
| `dados_demo.py` | Massa sintética determinística de produtos, saldos, giro de 60 dias, solicitações multi-mês e NFs simuladas | Credenciais ou dados de operação real |
| `banco_local.py` | Gerenciador de contexto do SQLite e criação das tabelas (`usuarios`, `sessoes`, `solicitacoes_cadastro`, `recuperacoes`, `solicitacoes`, `metadados`) | Regras de interface |
| `auth.py` | Hash `PBKDF2-HMAC-SHA256`, throttling progressivo, fluxo de aprovação de cadastros, tokens de sessão e recuperação de conta | Renderização de telas |
| `session_bridge.py` | Componente `st.components.v2` para cookie same-origin e detecção de ociosidade no navegador sem reruns no scroll | Acesso direto a tabelas de negócio |
| `guia.py` | Textos e passos do guia de introdução conforme o perfil do usuário (`admin` vs `usuario`) | Estado de sessão ou banco |
| `tests/test_fluxos.py` | Testes unitários e de integração da interface com `unittest` e `Streamlit AppTest` | Dependência de banco externo |
