# Política de segurança

## Relato de vulnerabilidades

Se você identificar uma falha de segurança neste repositório, não abra uma issue pública com detalhes de exploração. Envie um relato privado pelo recurso de *Security Advisories* do GitHub contendo os passos de reprodução e o impacto observado.

## Escopo coberto pelo projeto

- Autenticação de usuários, derivação de senhas (`PBKDF2-HMAC-SHA256`), semáforo contra exaustão de CPU, throttling progressivo e aprovação administrativa de cadastros (`auth.py`).
- Validação de sessão e autorização por perfil no servidor antes de leituras, gravações, recomposição de pontas e ações administrativas (`auth.py` e `real_data.py`).
- Gestão de sessão via cookie same-origin (`SameSite=Strict`, `Secure` sob HTTPS) com expiração por inatividade (`session_bridge.py`).
- Prevenção de CSV/Excel Formula Injection (CWE-1236) na exportação de relatórios Excel (`real_data.py`).
- Isolamento de dados sintéticos sem exposição de credenciais ou infraestrutura privada.
