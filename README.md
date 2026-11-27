# Remanejamento de estoque entre filiais

Aplicação em Python e Streamlit para planejar transferências de mercadorias, recompor grades quebradas e auditar a execução entre lojas. Esta versão de portfólio utiliza SQLite e uma massa de dados sintética para execução local ou em nuvem sem dependência de infraestrutura externa.

## Problema operacional

Redes de varejo físico acumulam dois desequilíbrios frequentes no estoque das lojas:
1. Ruptura de produtos de giro rápido em algumas filiais enquanto outras acumulam excesso do mesmo SKU.
2. Grades de vestuário e calçados furadas (com um ou dois tamanhos restantes e poucas peças), que perdem conversão na área de vendas.

Quando o remanejamento depende de planilhas avulsas, o comprador gasta horas cruzando saldos, erra quantidades disponíveis e perde o rastreamento do que foi solicitado contra o que de fato saiu das lojas. Este painel centraliza a consulta de estoque, o cálculo das sugestões, o registro das solicitações e a auditoria pós-emissão.

## Telas da aplicação

O fluxo de trabalho está organizado em uma tela de autenticação e três módulos operacionais:

### Acesso e autenticação
Controle de sessão com perfis distintos (`Admin` e `Compras`), solicitação de cadastro com aprovação obrigatória por administrador, recuperação de senha com senha temporária, throttling progressivo contra força bruta e botões de acesso rápido com 1 clique para explorar o ambiente de demonstração sem digitar credenciais.

![Tela de login](midia_demonstracao/01_tela_login.png)

### 01. Planejamento de transferências
Visão consolidada do catálogo com indicadores da rede, filtros avançados por setor/categoria/subgrupo/marca, busca inteligente com sugestões ao vivo, seleção acumulada de múltiplos modelos/SKUs em chips (`st.pills`) e consulta de saldo por filial para simular transferências manuais, por concentração ou por distribuição cadenciada.

![Aba Transferências](midia_demonstracao/03_aba_transferencias_inicial.png)

### 02. Transferência de pontas de grade (Admin)
Módulo restrito ao perfil administrador para varredura automática de modelos que ficaram com grade incompleta nas lojas (até dois tamanhos e três peças disponíveis), sugerindo a filial de destino com base no maior giro dos últimos 60 dias.

![Aba Transferência de Pontas](midia_demonstracao/08_aba_transferencia_pontas.png)

### 03. Auditoria de execução
Painel analítico completo para acompanhar solicitações comparadas às transferências fiscais emitidas na janela de `-2` a `+10` dias:
- **6 indicadores executivos:** `Qtd Solicitada`, `Qtd Atendida`, `Qtd Pendente`, `% Realizado`, `Leadtime Médio` e média semanal (`Por Semana`).
- **Rankings de Lojas (Altair):** lojas que mais atenderam (`%`), maiores pendências e maiores recebedoras.
- **Evolução Mensal (Altair eixo duplo):** volume solicitado vs. atendido e curva de `% Atendimento`.
- **Desempenho Mercadológico:** alternância por `Setor`, `Categoria` e `Subgrupo` com gráfico empilhado e tabela consolidada.
- **Base de Dados Detalhada:** busca interna, badges de status (`Realizado`, `Parcial`, `Não Realizado`), número da NF, leadtime e paginação vetorizada (50 registros por página).

![Aba Auditoria](midia_demonstracao/09_aba_auditoria.png)

## Motor analítico e regras de decisão

Os módulos `calculos.py` e `auditoria.py` implementam três estratégias de movimentação e a conciliação de auditoria:

### 1. Distribuição cadenciada por cobertura (`calcular_distribuicao_cadenciada`)

Equilibra o estoque entre as filiais participantes a partir do histórico de vendas dos últimos 60 dias:
- Calcula a venda diária de cada SKU por filial: $\text{Venda Diária} = \frac{\text{Vendas}_{60\text{d}}}{60}$.
- Projeta os dias de cobertura do saldo atual: $\text{Dias de Cobertura} = \frac{\text{Estoque Atual}}{\text{Venda Diária}}$.
- Filtra como recebedoras as lojas cuja cobertura caiu abaixo do gatilho de alerta (`dias_alerta`, padrão de 10 dias) e dimensiona a necessidade para atingir a meta de abastecimento (`dias_alvo`, padrão de 25 dias).
- Filtra como doadoras as lojas com saldo acima da trava de exposição na prateleira (`estoque_min_visual`, padrão de 4 peças) e transfere apenas quando o excedente atinge o lote mínimo de transporte (`lote_minimo`, padrão de 2 peças), priorizando as maiores necessidades e os maiores saldos.

### 2. Recomposição de pontas de grade (`calcular_concentracao_pontas`)

Identifica produtos de grade (mesmo modelo pai e cor com múltiplos tamanhos) que ficaram fragmentados na rede:
- Marca como doadoras as filiais que possuem no máximo 2 tamanhos distintos em estoque e volume total igual ou inferior a 3 peças daquela grade.
- Seleciona como filial de destino a loja de maior giro nos últimos 60 dias que, após receber as peças, passe a ter ao menos 2 tamanhos disponíveis. Em caso de empate no volume de vendas, utiliza uma ordem de prioridade entre as filiais.

### 3. Concentração de estoque (`gerar_transferencia_concentracao`)

Recolhe o saldo disponível de uma filial específica ou de toda a rede para uma loja destino escolhida pelo comprador, útil em ações promocionais, liquidações ou fechamento de coleção.

### 4. Conciliação e auditoria de execução (`conciliar_solicitacoes` / `auditar_sugestoes`)

Cruza as solicitações gravadas (`solicitacoes`) com as transferências emitidas (`realizadas`) usando a chave composta `(SKU, Filial_origem_ID, Filial_destino_ID)` na janela operacional de `-2` a `+10` dias, classificando o atendimento em `Realizado`, `Transferido Parcialmente` ou `Não Realizado`, além de apurar o leadtime em dias até a emissão da NF.

## Estrutura do projeto

```text
.
├── app.py                      # Interface Streamlit com isolamento por @st.fragment e barra lateral Admin
├── auditoria.py                # Painel analítico de auditoria, rankings, evolução mensal, mercadológico e tabela paginada
├── calculos.py                 # Algoritmos de distribuição, concentração, pontas de grade e auditoria
├── real_data.py                # Consultas locais, caches, busca multi-SKU, validação transacional e relatório Excel
├── dados_demo.py               # Massa sintética determinística de catálogo, saldos, vendas 60d e histórico multi-mês
├── banco_local.py              # Conexão e schema SQLite (usuarios, sessoes, solicitacoes_cadastro, recuperacoes, solicitacoes)
├── auth.py                     # PBKDF2-HMAC-SHA256, throttling progressivo, aprovação de cadastros e sessões
├── session_bridge.py           # Cookie same-origin via st.components.v2 (compatível com local e Streamlit Cloud)
├── guia.py                     # Etapas do guia interativo por perfil de acesso
├── antigravity.css             # Folha de estilos da interface
├── iniciar_portfolio.cmd       # Atalho de inicialização para Windows
├── requirements.txt            # Dependências fixadas (Streamlit, Altair, Pandas, NumPy, XlsxWriter)
├── midia_demonstracao/         # Capturas de tela das abas principais utilizadas no README
├── tests/
│   └── test_fluxos.py          # Testes automatizados de autenticação, cadastros, cálculos, auditoria, Excel e interface
└── docs/
    ├── ARQUITETURA.md          # Fluxo de execução, fragments, caches e separação de camadas
    ├── ESTRUTURA.md            # Responsabilidades de cada módulo
    ├── PUBLICACAO.md           # Cuidados para publicação local e em nuvem
    └── SEGURANCA.md            # Controles de autenticação, sessão, autorização e exportação
```

## Como executar localmente

É necessário ter o Python 3.11 ou superior instalado.

### Windows (PowerShell ou Prompt de Comando)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\iniciar_portfolio.cmd
```

### Linux ou macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
streamlit run app.py --server.port 8504 --server.address 127.0.0.1
```

Acesse `http://127.0.0.1:8504` no navegador. Na primeira execução, o aplicativo cria o banco `dados/portfolio.sqlite3` com as contas de demonstração e o histórico multi-mês de solicitações.

## Contas de demonstração

Na tela de login, você pode usar os botões de acesso rápido de 1 clique ou informar as credenciais abaixo:

| Usuário | Senha inicial | Perfil | Recursos disponíveis |
| --- | --- | --- | --- |
| `ADMINDEMO` | `Portfolio2026!` | Administrador | Planejamento, Pontas de Grade, Auditoria, aprovação de cadastros, recuperação de senhas e exportação Excel |
| `COMPRASDEMO` | `Portfolio2026!` | Compras | Planejamento, Auditoria e gestão da própria senha |

## Roteiro rápido para avaliação

1. Acesse com o botão `Entrar como Admin` na tela inicial e avance ou feche o guia de boas-vindas.
2. Na aba `Transferências`, digite `camiseta` ou `91000001` na busca para testar as sugestões ao vivo, adicione mais de um modelo à lista de chips e clique em `Pesquisar`.
3. Alterne entre as estratégias `Concentrar`, `Manual` e `Distribuir` (para testar `Distribuir`, selecione o setor `08-PERFUMARIA` nos filtros avançados e pesquise novamente).
4. Clique em `Revisar transferências` ou `Solicitar diretamente` para gravar o pedido no SQLite.
5. Abra a aba `Transferência de Pontas` (exclusiva de `Admin`) e clique em `Buscar pontas de grade` para listar itens com grade quebrada e a loja destino calculada pelo giro.
6. Abra a aba `Auditoria` para explorar os 6 KPIs, os rankings das 4 filiais, o gráfico de evolução mensal, o comparativo mercadológico (`Setor`/`Categoria`/`Subgrupo`) e a base detalhada com busca e paginação.
7. Na barra lateral esquerda, expanda `Solicitações de cadastro`, `Pedidos de recuperação` e `Baixar relatorio` para testar a governança administrativa e a exportação `.xlsx` por filial de origem.

## Executar os testes automatizados

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

A suíte valida cadastro com aprovação administrativa, política de senhas e throttling progressivo, revogação de sessão na troca de senha, expiração por ociosidade de 5 minutos, busca multi-SKU, restrição de Pontas a administradores, cálculos de distribuição/pontas, conciliação e gráficos da Auditoria, proteção contra Formula Injection (CWE-1236) no Excel e o fluxo completo de interface via `Streamlit AppTest`.
