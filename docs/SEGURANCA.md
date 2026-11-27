# Controles de segurança implementados

## Autenticação, senhas e aprovação de cadastro (`auth.py`)

- As senhas são derivadas com `PBKDF2-HMAC-SHA256`, 600.000 iterações e salt aleatório de 16 bytes por usuário, protegidas por semáforo de concorrência (`_PBKDF2_SEM`) contra exaustão de CPU.
- A verificação usa `hmac.compare_digest` e executa uma derivação contra um hash fixo quando o usuário informado não existe, reduzindo diferenças de tempo de resposta.
- Falhas consecutivas acionam atraso progressivo em memória (`5s`, `15s`, `30s`, `60s`) e bloqueio temporário persistido no banco após 5 tentativas.
- O cadastro exige nomes de usuário ASCII de 3 a 32 caracteres alfanuméricos e senhas de 10 a 128 caracteres contendo letras e números/símbolos, rejeitando senhas previsíveis ou que contenham o próprio nome de usuário.
- Novos pedidos na tela `Solicitar cadastro` ficam na tabela `solicitacoes_cadastro` com status `pendente` e só liberam acesso após aprovação explícita de um administrador na barra lateral.
- A recuperação de senha gera um pedido pendente para aprovação administrativa; ao emitir a senha temporária, todas as sessões anteriores da conta são invalidadas e a troca é exigida no próximo acesso.

## Sessão e autorização por operação (`auth.py`, `session_bridge.py` e `real_data.py`)

- O banco armazena apenas o hash `SHA-256` do token de sessão aleatório (`secrets.token_urlsafe(32)`).
- As sessões expiram após 5 minutos de inatividade (`300` segundos) ou imediatamente quando `versao_senha` é incrementada.
- O cookie same-origin recebe `SameSite=Strict`, `Path=/`, `Max-Age=300` e `Secure` quando executado sob HTTPS, sem expor porta paralela.
- Operações sensíveis (leitura, gravação de solicitações, `Transferência de Pontas`, aprovação de cadastros, recuperação de senhas e exportação Excel) validam a sessão e o perfil no servidor via `exigir_usuario()` / `exigir_sessao_ativa()`.
- Eventos críticos (solicitação/aprovação/recusa de cadastro, troca de senha e exportação de relatório) geram trilha estruturada JSON em log sem expor credenciais ou tokens.

## Integridade de dados, Streamlit e exportação (`banco_local.py`, `real_data.py` e `.streamlit/config.toml`)

- A tabela `solicitacoes` possui restrições `CHECK(Quantidade_sugerida > 0)` e `CHECK(Filial_origem_ID != Filial_destino_ID)` no schema do SQLite.
- A gravação de novas solicitações roda dentro de uma transação `BEGIN IMMEDIATE`, conferindo integridade de quantidade (incluindo teto por item), duplicidade pendente na janela operacional e saldo disponível na origem.
- O gerador de planilhas em `gerar_relatorio_excel` sanitiza células textuais com `sanitizar_celula_planilha` (prevenção de CSV/Excel Formula Injection — CWE-1236) e inicializa o `XlsxWriter` com `strings_to_formulas=False` e `strings_to_urls=False`.
- O arquivo `.streamlit/config.toml` mantém `enableCORS = true`, `enableXsrfProtection = true`, `maxUploadSize = 25`, `enableStaticServing = false` e `showErrorDetails = "none"`.
