# Guia de publicação e demonstração

## Verificações antes de publicar atualizações

1. Confirme que o arquivo `dados/portfolio.sqlite3`, logs locais (`*.log`) e ambientes virtuais (`.venv/`) não estão listados no `git status`.
2. Execute a suíte de testes completa:
   ```powershell
   .\.venv\Scripts\python.exe -m unittest discover -s tests -v
   ```
3. Inicie o aplicativo localmente e teste o acesso rápido com as contas `ADMINDEMO` e `COMPRASDEMO`, validando busca multi-SKU, registro de transferências, aba Auditoria e aprovação de cadastros.

## Execução local vs. hospedagem em nuvem

| Aspecto | Execução local (`127.0.0.1`) | Hospedagem em nuvem (Streamlit Community Cloud) |
| --- | --- | --- |
| Banco de dados | `dados/portfolio.sqlite3` persistido no disco local | SQLite criado automaticamente no container da aplicação |
| Sessão após `F5` | Conservada pelo cookie same-origin (`st.components.v2`) | Conservada pelo cookie same-origin (`st.components.v2`, com `Secure` sob HTTPS) |
| Contas iniciais | `ADMINDEMO` e `COMPRASDEMO` criadas na inicialização | `ADMINDEMO` e `COMPRASDEMO` criadas na inicialização |

## Separação entre portfólio e ambiente corporativo

Este repositório mantém a mesma arquitetura de interface, regras de cálculo de estoque, painel analítico de auditoria, governança de acesso e formato de exportação Excel do sistema de produção em nuvem (Streamlit Community Cloud + PostgreSQL/Supabase), substituindo a camada de banco corporativo pelo adaptador SQLite (`banco_local.py`) e pela massa sintética (`dados_demo.py`). Nenhum dado de clientes, filiais reais, servidores internos ou credenciais de trabalho faz parte deste código.
