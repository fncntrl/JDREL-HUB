# JDREL HUB — Suporte IA

Plataforma web que apoia o técnico de suporte durante o atendimento remoto. O site captura a tela e o áudio da conversa, transcreve em tempo real separando cliente e técnico e, ao final, usa o Google Gemini para analisar o caso, encontrar o procedimento correspondente na base de conhecimento e gerar o registro do atendimento, escrito como uma resposta do técnico ao cliente.

## Funcionalidades

- **Captura do atendimento:** tela, janela ou guia pelo próprio navegador (`getDisplayMedia`), com o áudio do cliente e o microfone do técnico gravados separadamente.
- **Transcrição ao vivo** em português pelo Gemini Live, separada por quem fala. Se a transmissão ao vivo falhar, os trechos de áudio salvos são transcritos depois.
- **Análise com IA:** o Gemini combina a transcrição, quadros da tela e as notas do técnico, separando o que foi feito do que foi só orientado.
- **Registro do atendimento gerado automaticamente**, em versões normal, mais curta e mais didática, com edição, cópia e validação assistida.
- **Base de Procedimentos:** histórico da equipe em cards, organizado por fila, com o registro e a gravação da tela, para consultar como um caso parecido foi resolvido.
- **Base de conhecimento:** importação de artigos (JSON, TXT ou Markdown) com busca de texto completo.
- **Contas e acesso:** cadastro com e-mail corporativo, login com Google, recuperação de senha por e-mail, perfis de técnico e administrador e boas-vindas no primeiro acesso.
- **Painel do administrador:** usuários, perfis, filas e integrações. As chaves de API ficam criptografadas no banco.

## Tecnologias

| Parte | Tecnologia |
|---|---|
| Backend | Python 3.12, FastAPI, Uvicorn |
| Frontend | HTML, CSS e JavaScript puro (sem build) |
| Banco de dados | SQLite (modo WAL, busca FTS5) |
| IA | Google Gemini (análise, geração de texto e transcrição ao vivo) |
| Publicação | Docker, com deploy automático a partir do GitHub |
| Testes | pytest |

## Como rodar localmente

Requisitos: Python 3.11 ou superior e um navegador baseado em Chromium (Chrome ou Edge).

**Windows**

1. Clone o repositório e execute `run_dev.bat`.
2. Na primeira execução, o arquivo `.env` é criado a partir de `.env.example` e aberto no Bloco de Notas. Defina uma senha forte em `ADMIN_PASSWORD`, salve e execute `run_dev.bat` de novo.
3. O script cria o ambiente Python, instala as dependências e inicia o servidor com recarga automática.
4. Acesse `http://127.0.0.1:8000` e entre com o usuário definido em `ADMIN_USERNAME`.

**Linux:** execute `./run_linux.sh`.

**Manualmente**

```bash
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt   # Linux: .venv/bin/python
.venv\Scripts\python -m uvicorn app:app --reload --host 127.0.0.1 --port 8000
```

Em desenvolvimento, a documentação interativa da API fica em `http://127.0.0.1:8000/docs`. Em produção ela é desativada.

## Configuração

Todas as opções estão comentadas em [`.env.example`](.env.example). As principais:

- `ADMIN_USERNAME` e `ADMIN_PASSWORD`: administrador inicial.
- `ALLOWED_EMAIL_DOMAIN`: domínio de e-mail que pode criar conta.
- `GEMINI_API_KEY`: chave do Google Gemini. Também pode ser cadastrada pelo painel do administrador, que tem prioridade sobre o `.env`.
- `SETTINGS_ENCRYPTION_KEY`: chave que criptografa os segredos salvos no banco. Em produção, defina uma chave fixa e guarde uma cópia em local seguro.
- Login com Google e envio de e-mail (API do Gmail ou SMTP): configuráveis pelo painel do administrador ou pelo `.env`.

Sem a chave do Gemini, o site continua salvando as gravações, mas não gera transcrições nem registros.

## Publicação

O repositório inclui um `Dockerfile`. Em produção:

- defina `APP_ENV=production` e as variáveis da seção acima;
- use HTTPS, que o navegador exige para captura de tela e microfone;
- monte um volume persistente para o banco e as gravações (`APP_DATA_DIR` e `APP_STORAGE_DIR`) e faça backup periódico dele.

## Testes

```bash
.venv\Scripts\python -m pytest
```

Os testes usam um banco temporário e simulam o Gemini e os serviços externos, então não acessam a internet nem tocam no banco real.

## Estrutura do projeto

```
app.py                   Ponto de entrada (uvicorn app:app)
jdrel/                   Backend (FastAPI)
  main.py                Cria a aplicação, cabeçalhos de segurança e registra as rotas
  config.py              Caminhos, variáveis de ambiente e constantes
  database.py            Conexão SQLite e migrações
  security.py            Senhas e criptografia dos segredos salvos
  deps.py                Usuário logado e permissões
  schemas.py             Formato dos dados aceitos por cada rota
  routes/                Rotas da API, uma por assunto (login, atendimentos, captura,
                         análise, base de conhecimento, administração, boas-vindas)
  services/              Regras de negócio
    gemini.py            Chamadas ao Gemini com troca automática de modelo
    sgd.py               Instruções que orientam a IA a escrever o registro
    transcription.py     Transcrição ao vivo e de reserva
    central.py           Busca de artigos na base de conhecimento
    modules.py           Módulos e filas da Base de Procedimentos
    accounts.py          Contas, e-mail corporativo e login com Google
    mailer.py            Envio de e-mail (API do Gmail ou SMTP)
static/                  Frontend (index.html, css/ e js/ por assunto)
tests/                   Testes automáticos (pytest)
scripts/                 Ferramentas de manutenção
```

## Privacidade

O site grava conversas e telas de atendimentos. Antes de usar com clientes reais:

- informe os participantes sobre a gravação e o processamento por IA, conforme a LGPD e as políticas da empresa;
- use um plano pago da API do Gemini, porque no plano gratuito o Google pode usar o conteúdo enviado para melhorar os produtos;
- defina por quanto tempo as gravações ficam guardadas e quem pode acessá-las.

`.env`, o banco (`data/`) e as gravações (`storage/`) nunca vão para o Git.
