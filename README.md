# JDREL HUB — Suporte IA

Primeira versão funcional (MVP) da plataforma descrita no briefing. O projeto contém frontend, backend, autenticação, banco SQLite, armazenamento local privado, captura de tela/áudio no navegador e integração real com o Google Gemini quando a credencial for configurada.

## O que já está implementado

- Login com usuário/senha, sessão HTTP-only e perfis `admin` e `tecnico`.
- Painel escuro responsivo inspirado na imagem de referência.
- Captura nativa de tela/monitor/janela/guia via `getDisplayMedia`.
- Captura independente do áudio compartilhado (cliente) e do microfone (técnico).
- Transcrição ao vivo em português pelo Gemini Live (`gemini-3.5-transcribe-live`), separada por fonte (cliente e técnico); se o ao vivo falhar, os trechos de áudio salvos são transcritos em lote pelo Gemini.
- Prévia local das gravações de áudio; vídeo de tela opcional.
- Amostragem de até 12 quadros da tela por atendimento, salvamento no backend e análise visual pelo Gemini.
- Análise contextual com separação entre evidência, ação observada, orientação falada e resultado não confirmado.
- Geração de registro SGD, modos mais curto/mais didático, edição, cópia, salvamento do texto editado e validação assistida.
- Histórico de atendimentos.
- Administração de chaves/modelos e usuários; chaves armazenadas criptografadas no backend.
- Importação de artigos TXT, Markdown ou JSON para uma base de conhecimento local e pesquisa por relevância lexical.

## O que depende de configuração ou ainda não está conectado

1. **Gemini:** requer uma chave de API válida para a transcrição (ao vivo e em lote), a análise, a leitura dos quadros e a geração/validação do SGD. Sem a chave, a aplicação ainda salva os trechos de áudio, mas não inventa transcrições.
2. **Privacidade:** no plano gratuito da API do Gemini, o Google pode usar o conteúdo enviado para melhorar os produtos. Com dados reais de clientes, use o plano pago.
3. **Central de Soluções:** o endereço está cadastrado como referência, mas esta versão não faz scraping nem afirma possuir acesso à base oficial. A busca funciona sobre documentos reais que um administrador importar (por exemplo, exportação autorizada em JSON/TXT/Markdown). A ligação direta requer uma API, exportação ou mecanismo de sincronização autorizado pela empresa responsável pelo portal.
4. **Monitoramento visual:** o navegador apresenta o seletor nativo; o código não consegue escolher o monitor automaticamente. O áudio do sistema depende do navegador, sistema operacional e tipo de compartilhamento. O técnico pode prosseguir mesmo sem essa faixa de áudio.
5. **Vídeo:** a gravação de tela é opcional e desligada por padrão para evitar consumo excessivo de disco. A análise visual desta versão usa quadros amostrados (máximo de 12), não análise contínua de todos os frames.
6. **Armazenamento:** arquivos e banco ficam no disco local do servidor. Para uso multiusuário/produção, migre para armazenamento privado de objetos e banco gerenciado, com backup, controle de acesso e retenção definidos.

## Requisitos

- Python 3.10 ou superior (recomendado 3.11+).
- Navegador atualizado baseado em Chromium (Chrome ou Edge recomendado).
- HTTPS para uso fora de `localhost`, pois o navegador exige contexto seguro para captura de tela e microfone.
- Acesso de rede ao Google Gemini (HTTPS e WebSocket).

## Instalação no Windows

1. Extraia a pasta do projeto.
2. Execute `run_windows.bat`.
3. Na primeira execução, o arquivo `.env` será criado e aberto no Bloco de Notas.
4. Troque `ADMIN_PASSWORD` por uma senha forte, salve e feche o arquivo.
5. Execute `run_windows.bat` novamente. O instalador cria o ambiente Python, instala as dependências e inicia o servidor.
6. Acesse `http://127.0.0.1:8000`.
7. Entre com o usuário inicial `admin` e a senha definida em `ADMIN_PASSWORD`.

No Linux, execute `./run_linux.sh` e acesse o mesmo endereço local.

## Publicação em Railway (uso por outras pessoas)

O repositório inclui `Dockerfile` e `Procfile`. O Railway detecta o Dockerfile sozinho.

1. Em railway.app: **New Project → Deploy from GitHub repo** e escolha este repositório.
2. No serviço, adicione **um Volume** montado em `/data`. O banco (`/data/db`), a chave de criptografia e as gravações (`/data/storage`) ficam nele. Sem volume, tudo se perde a cada deploy.
3. Em **Variables**, configure:
   - `APP_ENV=production`
   - `APP_DATA_DIR=/data/db`
   - `APP_STORAGE_DIR=/data/storage`
   - `RAILWAY_RUN_UID=0` (o volume é montado como root; sem isso o app não consegue gravar nele)
   - `ADMIN_USERNAME=admin` (ou outro usuário inicial)
   - `ADMIN_PASSWORD` com senha forte
   - `SETTINGS_ENCRYPTION_KEY` — gere com `python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"` e guarde em local seguro
   - `GEMINI_API_KEY` (ou configure depois pelo painel)
4. Em **Settings → Networking**, clique em **Generate Domain**. O endereço gerado já usa HTTPS, que o navegador exige para captura de tela e microfone.
5. Acesse o endereço, entre como admin e crie um usuário `tecnico` para cada testador. Cada técnico vê apenas os próprios atendimentos.

O site fica acessível pela internet, protegido apenas pelo login: use senhas fortes. Todas as chamadas ao Gemini usam a chave configurada pelo administrador. Faça backup periódico de `/data/db/app.db` (por exemplo, com `railway ssh`).

## Configurar as integrações

Entre como administrador e abra **Chaves API & Conta**.

- Cole a chave do Google Gemini (crie em aistudio.google.com/apikey) e clique em **Testar**. O modelo padrão de análise é `gemini-3.8-flash`; a transcrição ao vivo usa `gemini-3.5-transcribe-live` (variável opcional `GEMINI_LIVE_MODEL`).
- Salve. Os campos de chave ficam vazios depois de salvar porque o backend nunca devolve o segredo ao frontend.

Também é possível configurar `GEMINI_API_KEY` no `.env`. Variáveis de ambiente têm prioridade sobre os valores salvos na tela administrativa.

## Importar procedimentos reais

Na seção **Chaves API & Conta**, importe um arquivo `.json`, `.txt` ou `.md` exportado/obtido com autorização.

Formato JSON aceito:

```json
{
  "articles": [
    {
      "title": "Título do procedimento",
      "body": "Descrição e passos reais do procedimento",
      "url": "https://link-original-do-artigo"
    }
  ]
}
```

Para Markdown, utilize títulos `#`, `##` ou `###` para separar artigos. Os artigos candidatos são pré-selecionados localmente e o Gemini faz a seleção contextual/semântica dos candidatos antes de recomendar; a pontuação é uma estimativa de relevância da IA, não uma garantia de que o procedimento se aplica ao caso.

## Fluxo de atendimento

1. Clique em **Iniciar atendimento**.
2. Na janela nativa do navegador, escolha monitor, janela ou guia e marque o compartilhamento de áudio quando disponível.
3. Conceda acesso ao microfone.
4. O sistema cria gravações separadas: áudio do sistema para o cliente e microfone para o técnico. As falas aparecem na transcrição ao vivo enquanto são ditas; o áudio também é salvo em trechos de 10 segundos como reserva.
5. Encerre o atendimento. Os últimos trechos são enviados, os quadros capturados são salvos e os arquivos de tela opcionais são armazenados.
6. Inclua notas complementares confirmadas e clique em **Analisar atendimento**.
7. Confira a análise e os artigos realmente encontrados na base importada.
8. Clique em **Gerar Registro SGD**, revise e edite o resultado e copie para o SGD oficial.

## Endpoints principais

- `POST /api/login`, `POST /api/logout`, `GET /api/me`
- `POST /api/attendances`, `POST /api/attendances/{id}/finish`
- `POST /api/attendances/{id}/transcribe`
- `POST /api/attendances/{id}/frames`
- `POST /api/attendances/{id}/analyze`
- `POST /api/attendances/{id}/generate`
- `POST /api/attendances/{id}/validate`
- `GET /api/attendances`, `GET /api/attendances/{id}`, `PUT /api/attendances/{id}/sgd`
- `GET/POST /api/admin/settings`
- `POST /api/admin/users/create`
- `POST /api/admin/knowledge/import`, `GET /api/knowledge`

A documentação interativa da API FastAPI fica em `http://127.0.0.1:8000/docs`.

## Segurança antes de produção

Este pacote é uma base de desenvolvimento, não uma autorização para gravar conversas de clientes sem governança. Antes do uso real:

- Obtenha aprovação da empresa e informe os participantes sobre gravação e processamento por terceiros, conforme políticas internas e LGPD.
- Publique atrás de HTTPS, reverse proxy e firewall; não exponha o Uvicorn diretamente à internet.
- Troque as senhas iniciais e restrinja o perfil administrador.
- Preserve o arquivo `data/.settings.key` (ou configure `SETTINGS_ENCRYPTION_KEY`) com backup seguro: sem essa chave, segredos armazenados não poderão ser descriptografados.
- Restrinja permissões do diretório `storage/`; ele contém dados de atendimento e não deve ficar dentro de uma pasta pública.
- Defina retenção/eliminação automática, criptografia de disco, backup e política de acesso aos áudios/vídeos.
- Avalie banco gerenciado, armazenamento de objetos privado, antivírus de uploads, logs centralizados e limitação de taxa.
- Valide termos, região de processamento, retenção e contratos dos fornecedores de IA antes de enviar áudio, imagem ou dados de clientes.

## Referências técnicas consultadas (11/12/2026)

- Gemini Live (transcrição ao vivo): https://ai.google.dev/gemini-api/docs/live-api/live-transcribe
- Gemini Ephemeral tokens: https://ai.google.dev/gemini-api/docs/live-api/ephemeral-tokens
- Gemini Audio understanding: https://ai.google.dev/gemini-api/docs/audio
- Gemini GenerateContent e conteúdo multimodal: https://ai.google.dev/api/generate-content
- Gemini Video Understanding: https://ai.google.dev/gemini-api/docs/video-understanding
- Ciclo de vida/modelos Gemini: https://ai.google.dev/gemini-api/docs/models
- Screen Capture API: https://developer.mozilla.org/en-US/docs/Web/API/Screen_Capture_API


## Trabalhar pelo Visual Studio Code

1. Extraia a pasta `jdrel-suporte-ia` e abra essa pasta (não apenas o ZIP) no VS Code: **File > Open Folder**.
2. Instale as extensões Python e Pylance recomendadas pelo VS Code.
3. Abra o terminal integrado (`Ctrl+Shift+\``) e crie o ambiente virtual:
   - Windows: `py -3 -m venv .venv` e depois `.venv\\Scripts\\activate`
   - macOS/Linux: `python3 -m venv .venv` e depois `source .venv/bin/activate`
4. Instale as dependências: `python -m pip install -r requirements.txt`.
5. Copie `.env.example` para `.env` (ou execute `run_windows.bat` no Windows) e configure uma senha de administrador forte.
6. No VS Code, abra **Run and Debug** e escolha **JDREL Suporte IA (Uvicorn)**. Também pode iniciar pelo terminal com `python -m uvicorn app:app --reload --host 127.0.0.1 --port 8000`.
7. Acesse `http://127.0.0.1:8000`.

### Onde editar cada parte

- `static/index.html`: estrutura das telas e textos da interface.
- `static/styles.css`: cores, tamanhos, espaçamentos, responsividade e aparência dos controles.
- `static/app.js`: interações do navegador, captura de tela/áudio, players, chamadas à API e atualização da transcrição.
- `app.py`: backend Python, autenticação, endpoints, banco de dados e integração com o Gemini.
- `.env`: configurações e segredos locais (não compartilhe nem envie ao Git).

O VS Code pode editar todos esses arquivos diretamente. Depois de salvar alterações em `static/`, atualize o navegador com `Ctrl+F5`. Alterações no backend com `--reload` reiniciam o servidor automaticamente. Não edite os arquivos dentro de `.venv`, `data` ou `storage`.
