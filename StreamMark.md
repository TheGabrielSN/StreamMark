# StreamMark — Especificação técnica e plano de desenvolvimento

> **Mark the moment.**

**Versão do documento:** 1.0  
**Plataforma inicial:** Windows 11  
**Linguagem:** Python 3.12 (proposta inicial)

## 1. Visão geral

O StreamMark é uma aplicação desktop para criadores de conteúdo registrarem e organizarem momentos relevantes de transmissões de jogos. Durante uma live, o usuário pressiona um atalho global e a aplicação salva a posição temporal da transmissão, o jogo em execução e a data do registro, sem exigir que o usuário saia do jogo.

Os momentos são armazenados localmente e disponibilizados em uma biblioteca de jogos. Cada jogo pode conter registros de diferentes transmissões, permitindo localizar posteriormente trechos para cortes, compilações e vídeos.

A aplicação será independente do OBS, comunicando-se com ele pelo OBS WebSocket e com a Twitch pela API Helix. Não será necessário desenvolver ou instalar um plugin nativo do OBS.

## 2. Objetivos e escopo

### 2.1 Requisitos funcionais

- RF01 — Configurar e testar a conexão com o OBS WebSocket.
- RF02 — Identificar quando uma transmissão está ativa ou encerrada.
- RF03 — Registrar um momento ao pressionar um atalho global configurável (F9 por padrão).
- RF04 — Capturar o timestamp do OBS e a data/hora do acionamento.
- RF05 — Identificar a categoria/jogo atual pela Twitch, com opção de seleção manual.
- RF06 — Cadastrar automaticamente jogos e armazenar suas capas quando disponíveis.
- RF07 — Persistir jogos, transmissões e marcadores no SQLite.
- RF08 — Apresentar uma biblioteca com pesquisa, capa, quantidade de marcadores e último registro por jogo.
- RF09 — Apresentar os marcadores de cada jogo agrupados por sessão de transmissão e exibidos com sua data de registro.
- RF10 — Permitir copiar, editar anotações, excluir e exportar marcadores em CSV ou JSON.
- RF11 — Executar na bandeja do sistema, mantendo os atalhos ativos com a janela minimizada.
- RF12 — Emitir confirmação sonora ou visual após a persistência efetiva do marcador.
- RF13 — Configurar credenciais, atalhos e preferências pela interface.

### 2.2 Requisitos não funcionais

- Interface responsiva, inclusive durante falhas de rede.
- Baixo consumo de CPU e memória durante jogos e transmissões.
- Persistência local independente da disponibilidade da Twitch.
- Credenciais protegidas e não incluídas em logs, exportações ou repositórios.
- Separação entre interface, regras de negócio, integrações e persistência.
- Distribuição inicial como aplicação Windows, sem exigir Python ou Conda do usuário final.

### 2.3 Fora do MVP

Criação automática de Twitch Stream Markers, geração de links para VODs, Replay Buffer, sincronização em nuvem, múltiplas plataformas de streaming, edição de vídeo e estatísticas avançadas. Esses recursos podem ser implementados posteriormente.

## 3. Arquitetura

```mermaid
flowchart TD
    H[Atalho global] --> C[Serviço de captura]
    UI[Interface PySide6 / QML] --> C
    C --> O[Cliente OBS WebSocket]
    C --> T[Serviço Twitch Helix / cache]
    C --> S[Serviço de sessões e marcadores]
    O --> OBS[OBS Studio]
    T --> TW[Twitch API]
    S --> R[Repositórios SQLAlchemy]
    R --> DB[(SQLite)]
    S --> N[Notificação]
    R --> V[ViewModels Qt]
    V --> UI
```

| Camada | Responsabilidade |
|---|---|
| Interface | Telas QML, componentes visuais, navegação e bandeja do sistema. |
| ViewModels | Propriedades, sinais e ações Qt que conectam a interface à aplicação. |
| Serviços de aplicação | Orquestração da captura, sessões, jogos, exportação e configurações. |
| Domínio | Entidades e regras de negócio independentes de OBS, Twitch e Qt. |
| Integrações | Adaptadores para OBS WebSocket, Twitch Helix e atalhos globais. |
| Persistência | Modelos SQLAlchemy, repositórios, transações e migrações Alembic. |

O fluxo de dependências deve evitar que serviços de negócio dependam diretamente de componentes QML. Operações de rede e banco devem ser executadas fora da thread gráfica, por exemplo, em workers Qt ou uma fila de trabalho. Resultados chegam à interface por sinais Qt. Sessões SQLAlchemy não devem ser compartilhadas entre threads.

## 4. Funcionamento da aplicação

### 4.1 Inicialização

1. Carregar configurações e recuperar credenciais do armazenamento seguro.
2. Criar o diretório de dados e executar as migrações necessárias.
3. Iniciar a interface, a bandeja do sistema e o listener de atalhos.
4. Conectar ao OBS e consultar o estado atual da transmissão.
5. Caso exista uma live ativa, recuperar ou criar a sessão local correspondente.
6. Consultar a Twitch em segundo plano, atualizar o jogo atual e carregar a biblioteca.

A aplicação deve funcionar mesmo quando iniciada após o começo da live. Caso o OBS esteja fechado, a biblioteca permanece acessível e a conexão pode ser restabelecida automaticamente com espera progressiva.

### 4.2 Registro de um momento

```mermaid
sequenceDiagram
    participant U as Usuário
    participant H as Listener de atalhos
    participant S as Serviço de captura
    participant O as OBS
    participant T as Cache Twitch
    participant D as SQLite
    U->>H: Pressiona F9
    H->>S: Enfileira evento com horário UTC
    S->>O: GetStreamStatus
    O-->>S: Estado e duração
    S->>T: Obtém categoria conhecida
    T-->>S: Jogo e origem da informação
    S->>D: Persiste sessão e marcador
    D-->>S: Commit confirmado
    S-->>U: Confirmação sonora/visual
```

A callback do atalho deve registrar imediatamente a hora UTC e enfileirar o evento, sem fazer chamadas de rede bloqueantes. O worker captura o estado do OBS assim que possível. A consulta à Twitch não deve atrasar a gravação: utilizar cache com horário de atualização e reconciliar metadados posteriormente quando necessário.

Se não houver transmissão ativa, a aplicação informa que o marcador não foi criado. Se a categoria estiver indisponível, salva o momento como jogo desconhecido ou com o jogo selecionado manualmente; o usuário poderá corrigir depois. Se a gravação falhar, apresentar erro, nunca confirmação de sucesso.

Aplicar debounce configurável para evitar múltiplos registros causados pela repetição da tecla. Testar a compatibilidade de atalhos em jogos de tela cheia e com anti-cheat; não tentar contornar mecanismos de proteção.

### 4.3 Biblioteca de jogos

A Biblioteca exibe jogos com pelo menos um momento registrado. Ao excluir ou mover o
último momento, o jogo sai da Biblioteca e continua disponível para seleção manual.
As capas usam os metadados da Twitch ou, para jogos vinculados, a arte pública da
Steam. Quando nenhuma fonte disponibiliza uma imagem, a interface exibe a inicial do jogo.
O modo por live divide a sequência de momentos sempre que o jogo muda. No detalhe,
o modo de seleção permite abrir o TXT ou excluir os momentos marcados. O CSV também
pode exportar todo o detalhe quando nenhum momento estiver selecionado.

```text
Biblioteca
├── Finding Polka
│   └── Live de 29/07/2026
│       ├── 00:23:15 — registrado em 29/07/2026
│       └── 01:32:08 — registrado em 29/07/2026
└── The Outlast Trials
    ├── Live de 27/11/2026
    │   └── 00:32:17 — registrado em 27/11/2026
    └── Live de 28/11/2026
        ├── 00:15:34 — registrado em 28/11/2026
        └── 01:45:23 — registrado em 29/11/2026
```

Dados ilustrativos. O agrupamento real deve usar o identificador da sessão, não somente a data: duas lives podem ocorrer no mesmo dia e uma live pode atravessar a meia-noite. Uma transmissão pode conter vários jogos; a relação com o jogo pertence ao marcador, não exclusivamente à sessão.

## 5. Integrações externas

### 5.1 OBS WebSocket

Configuração inicial no OBS Studio: **Ferramentas > Configurações do servidor WebSocket**. Habilitar o servidor e autenticação, mantendo preferencialmente a conexão local (`127.0.0.1`, porta padrão `4455`). Não expor a porta à internet.

O adaptador utiliza `obsws-python` para consultar `GetStreamStatus` e acompanhar eventos de mudança de estado, como `StreamStateChanged`. As informações relevantes são:

| Campo do protocolo | Uso |
|---|---|
| `outputActive` | Verificar transmissão ativa. |
| `outputDuration` | Duração do output em milissegundos. |
| `outputTimecode` | Representação textual da duração. |
| `outputReconnecting` | Identificar reconexão. |

Exemplo isolado (senha fornecida pelo armazenamento seguro):

```python
import obsws_python as obs


def read_stream_status(password: str):
    client = obs.ReqClient(host="127.0.0.1", port=4455, password=password)
    return client.get_stream_status()
```

Na aplicação real, reutilizar a conexão gerenciada, definir timeouts, tratar falhas e reconectar. O exemplo não representa o gerenciamento completo do ciclo de vida do cliente.

Referência: https://github.com/obsproject/obs-websocket/blob/master/docs/generated/protocol.md

### 5.2 Twitch Helix API

Registrar uma aplicação no console de desenvolvedores Twitch. Configurar um fluxo de autenticação adequado a aplicações desktop; não distribuir um `client_secret` embutido no executável. Para desenvolvimento pessoal, credenciais locais podem ser usadas; para distribuição, avaliar Device Code Grant ou outro fluxo suportado para clientes públicos, conforme os requisitos do endpoint. Validar tokens, renovação e escopos antes da implementação final.

| Endpoint | Finalidade |
|---|---|
| `GET /helix/streams` | Obter ID da live, início, jogo e título. |
| `GET /helix/games` | Obter nome e URL de capa a partir do ID do jogo. |
| `GET /helix/videos` | Associar VODs após a transmissão, em versão posterior. |
| `POST /helix/streams/markers` | Criar marcador oficial da Twitch, em versão posterior. |

O último endpoint exige token de usuário com autorização apropriada, incluindo o escopo `channel:manage:broadcast` e condições de elegibilidade da Twitch. Para o MVP, não é obrigatório criar marcadores na plataforma.

Consultar o estado da categoria periodicamente (intervalo inicial sugerido: 30 segundos), respeitar limites de requisição e usar cache. O nome retornado pela Twitch corresponde à categoria configurada pelo streamer, não necessariamente ao processo do jogo aberto no Windows. Disponibilizar ajuste manual e indicar quando o cache estiver desatualizado. Capas devem ser baixadas em segundo plano e armazenadas em cache local.

Referências:
- https://dev.twitch.tv/docs/api/reference/
- https://dev.twitch.tv/docs/authentication/

### 5.3 Precisão temporal e reconexões

- Armazenar a duração do OBS em milissegundos, a hora do acionamento em UTC e a hora da consulta ao OBS.
- Exibir o horário local do usuário na interface, com data e fuso quando necessário.
- A duração retornada pelo OBS representa o instante da consulta, não necessariamente o instante exato do pressionamento. Medir a latência e, se necessário, estimar a duração no instante do acionamento a partir de uma amostra recente e relógio monotônico, registrando a origem da estimativa.
- Não assumir que a duração do OBS corresponde à posição do VOD, especialmente após reconexões, reinícios e interrupções. Guardar eventual posição oficial da Twitch em campo separado e anulável.
- Utilizar o ID da transmissão Twitch para reconciliar reconexões; quando indisponível, utilizar um identificador local e sinalizar sessões ambíguas para revisão. Não fundir sessões apenas porque ocorreram na mesma data.

## 6. Persistência e modelo de dados

O SQLite será utilizado desde o MVP. SQLAlchemy abstrai a persistência e Alembic controla a evolução do esquema. Habilitar chaves estrangeiras em cada conexão e avaliar WAL e timeout de escrita. Realizar backups antes de migrações destrutivas.

```mermaid
erDiagram
    GAMES ||--o{ MARKERS : possui
    STREAMS ||--o{ MARKERS : contem
    GAMES {
        string id PK
        string twitch_game_id UK
        string name
        string cover_url
        datetime created_at
    }
    STREAMS {
        string id PK
        string twitch_stream_id UK
        datetime started_at
        datetime ended_at
        string vod_id
        string status
    }
    MARKERS {
        string id PK
        string game_id FK
        string stream_id FK
        int obs_duration_ms
        datetime created_at
        datetime obs_sampled_at
        int twitch_position_seconds
        string game_source
        string note
    }
```

### 6.1 Entidades

| Entidade | Campos e regras |
|---|---|
| `games` | UUID local; ID Twitch único quando presente; nome; URL de capa opcional; data de criação. |
| `streams` | UUID local; ID Twitch único quando presente; início e fim UTC; status; ID de VOD opcional. |
| `markers` | UUID local; sessão obrigatória; jogo anulável até identificação; duração OBS não negativa; data UTC; instante de amostragem; posição Twitch opcional; origem do jogo; anotação opcional. |

Criar índices em `(game_id, created_at)` e `(stream_id, obs_duration_ms)`. Evitar exclusões em cascata não intencionais. O jogo desconhecido pode ser exibido como uma coleção virtual. Para jogos cadastrados manualmente, permitir posterior vinculação ao ID oficial sem perder marcadores.

Exemplo de registro exportado (valores ilustrativos):

```json
{
  "marker_id": "local-marker-001",
  "stream_id": "local-stream-001",
  "game_name": "Finding Polka",
  "obs_duration_ms": 1395000,
  "timestamp": "00:23:15",
  "created_at": "2026-07-29T22:23:15Z",
  "twitch_position_seconds": null,
  "game_source": "twitch_cache",
  "note": null
}
```

A representação formatada do timestamp pode ser derivada da duração numérica, sem duplicação obrigatória no banco. Exportar CSV com UTF-8 e datas ISO 8601.

## 7. Interface gráfica

Identidade proposta: preto, vermelho e branco, com estilo minimalista inspirado em bibliotecas de jogos. PySide6 e Qt Quick/QML permitem separar apresentação e lógica Python.

### 7.1 Tela de transmissão

- Indicadores de conexão OBS e Twitch.
- Estado da live, duração atual, jogo e capa.
- Botão de registro manual e indicação do atalho global.
- Lista dos marcadores da sessão corrente.
- Feedback de sucesso, falha ou identificação pendente.

### 7.2 Tela de biblioteca

- Grid de cards com capa, título, quantidade de momentos e último registro.
- Pesquisa por nome e ordenação por data ou quantidade de marcadores.
- Card clicável para abrir o histórico de um jogo.

### 7.3 Detalhe do jogo

- Capa e nome do jogo.
- Marcadores agrupados por sessão, com data de início e data/hora individual de registro.
- Ações de copiar timestamp, editar anotação, reclassificar jogo, excluir e exportar.
- Link para VOD quando existir e quando a posição correspondente for conhecida (versão posterior).

### 7.4 Configurações e bandeja

- Host, porta e senha OBS; autenticação Twitch; teste de conexão.
- Atalho configurável, som de confirmação e comportamento ao fechar a janela.
- Menu da bandeja: abrir, registrar momento, configurações e sair.
- Ao sair efetivamente, encerrar listeners, workers e conexões de forma ordenada.

## 8. Stack e dependências

### 8.1 Ambiente

| Tecnologia | Finalidade |
|---|---|
| Python 3.12 | Runtime inicial, sujeito a validação de compatibilidade. |
| Anaconda/Conda | Criação e gerenciamento do ambiente isolado. |
| Poetry | Resolução, lock e instalação de dependências e empacotamento Python. |
| Git/GitHub | Controle de versão e integração contínua. |
| SQLite | Banco local, com driver `sqlite3` da biblioteca padrão. |

### 8.2 Dependências de execução

| Pacote | Finalidade |
|---|---|
| `pyside6` | Interface, QML, sinais, workers e bandeja. |
| `obsws-python` | Cliente OBS WebSocket. |
| `httpx` | Cliente HTTP para Twitch e capas. |
| `pynput` | Listener de atalhos globais. |
| `sqlalchemy` | ORM e transações. |
| `alembic` | Migrações de banco. |
| `pydantic` | Validação de dados e contratos. |
| `pydantic-settings` | Configuração tipada. |
| `keyring` | Credenciais via armazenamento seguro do sistema. |
| `loguru` | Logs com rotação e diagnóstico. |
| `platformdirs` | Diretórios de dados e cache apropriados ao sistema. |

### 8.3 Desenvolvimento e distribuição

| Grupo Poetry | Pacote | Finalidade |
|---|---|---|
| dev | `pytest`, `pytest-cov` | Testes e cobertura. |
| dev | `pytest-qt` | Testes de integração Qt. |
| dev | `ruff` | Lint e formatação. |
| dev | `mypy` | Tipagem estática. |
| dev | `pre-commit` | Verificações antes do commit. |
| build | `pyinstaller` | Geração de distribuição Windows. |

As dependências são propostas, não versões previamente testadas. Fixar as versões resolvidas no `poetry.lock` após validar a instalação conjunta. Evitar duplicar dependências Python entre Conda e Poetry.

## 9. Preparação do ambiente de desenvolvimento

Utilizar Anaconda Prompt ou PowerShell com Conda inicializado no Windows. O Conda cria o ambiente (não é necessário executar `python -m venv` adicionalmente).

### 9.1 Criação do projeto

```powershell
conda create -n streammark python=3.12 -y
conda activate streammark
python -m pip install poetry
mkdir streammark
cd streammark
git init
poetry init
poetry config virtualenvs.create false --local
```

O comando local impede que Poetry crie outro ambiente. Sempre ativar o Conda antes de instalar dependências. Conferir que o Python utilizado por Poetry é o mesmo do ambiente ativo:

```powershell
python -c "import sys; print(sys.executable)"
poetry run python -c "import sys; print(sys.executable)"
poetry env info
```

### 9.2 Instalação

```powershell
poetry add pyside6 obsws-python httpx pynput
poetry add sqlalchemy alembic pydantic pydantic-settings
poetry add keyring loguru platformdirs
poetry add --group dev pytest pytest-cov pytest-qt ruff mypy pre-commit
poetry add --group build pyinstaller
```

### 9.3 Arquivo `environment.yml`

```yaml
name: streammark
dependencies:
  - python=3.12
  - pip
  - pip:
      - poetry
```

Em uma versão reproduzível, registrar também a versão do Poetry utilizada. Não incluir as bibliotecas da aplicação nesse YAML: o arquivo `poetry.lock` é a fonte de resolução das dependências Python.

Para outro desenvolvedor, depois de clonar o repositório e obter os arquivos do projeto:

```powershell
conda env create -f environment.yml
conda activate streammark
poetry config virtualenvs.create false --local
poetry install
```

### 9.4 Configuração do pacote

Trecho sugerido para complementar o `pyproject.toml` gerado pelo Poetry, sem sobrescrever as dependências instaladas:

```toml
[tool.poetry]
packages = [{ include = "streammark", from = "src" }]

[project.scripts]
streammark = "streammark.__main__:main"

[tool.pytest.ini_options]
testpaths = ["tests"]

[tool.ruff]
line-length = 100
target-version = "py312"
```

Definir no metadado do projeto a faixa Python inicial `>=3.12,<3.13`. Criar o pacote, README e função `main()` antes de instalar o próprio projeto. Se o pacote ainda não existir durante a configuração inicial, usar `poetry install --no-root` até sua criação.

## 10. Estrutura de diretórios

```text
streammark/
├── src/streammark/
│   ├── __init__.py
│   ├── __main__.py
│   ├── core/
│   │   ├── config.py
│   │   ├── paths.py
│   │   └── logging.py
│   ├── domain/
│   │   ├── entities.py
│   │   └── contracts.py
│   ├── services/
│   │   ├── capture.py
│   │   ├── sessions.py
│   │   ├── library.py
│   │   └── export.py
│   ├── integrations/
│   │   ├── obs.py
│   │   ├── twitch.py
│   │   └── hotkeys.py
│   ├── database/
│   │   ├── models.py
│   │   ├── session.py
│   │   └── migrations/
│   ├── repositories/
│   │   ├── games.py
│   │   ├── streams.py
│   │   └── markers.py
│   └── ui/
│       ├── viewmodels/
│       ├── qml/
│       │   ├── Main.qml
│       │   ├── components/
│       │   └── views/
│       └── assets/
├── tests/
│   ├── unit/
│   └── integration/
├── docs/
├── scripts/
├── alembic.ini
├── streammark.spec
├── environment.yml
├── pyproject.toml
├── poetry.lock
├── .gitignore
└── README.md
```

A estrutura é um ponto de partida. Adicionar módulos conforme as responsabilidades reais surgirem, evitando abstrações desnecessárias no MVP. Configurar Alembic para localizar as migrações empacotadas em `src/streammark/database/migrations` e não depender do diretório corrente.

## 11. Configurações, segurança e dados locais

Utilizar `platformdirs` para determinar diretórios do usuário. Exemplo conceitual no Windows:

```text
%LOCALAPPDATA%/StreamMark/
├── data/streammark.db
├── config/settings.json
├── cache/covers/
└── logs/
```

O caminho exato depende da configuração de `platformdirs`. Guardar senha OBS e tokens Twitch no Keyring, verificando se existe backend seguro; não recorrer silenciosamente a armazenamento em texto puro. Configurações não sensíveis podem ser salvas em JSON. Não armazenar dados persistentes na pasta temporária do PyInstaller.

Incluir no `.gitignore`: `.env`, bancos locais, caches, logs, `__pycache__/`, `build/`, `dist/`, arquivos temporários e configurações pessoais. Versionar `poetry.lock`, migrações e o arquivo `.spec` de distribuição. Não registrar tokens, senhas ou cabeçalhos de autenticação nos logs.

## 12. Etapas de desenvolvimento

| Etapa | Atividades | Entregável / critério de conclusão |
|---|---|---|
| 0 — Fundação | Criar repositório, Conda, Poetry, estrutura e ferramentas de qualidade. | Instalação reproduzível; testes básicos executam. |
| 1 — Persistência | Modelos, repositórios, migrações e consultas agrupadas. | Criar e recuperar marcadores após reiniciar a aplicação. |
| 2 — OBS | Implementar adaptador, estado e gerenciamento de sessões. | Obter duração e detectar início, fim e reconexão. |
| 3 — Captura | Implementar listener, fila, serviço de captura e feedback. | F9 salva um marcador real sem trocar o foco do jogo. |
| 4 — Twitch | Autenticar, recuperar categoria, ID da sessão e capas; cache e fallback manual. | Jogos identificados e agrupados automaticamente quando disponíveis. |
| 5 — Interface | Criar ViewModels, telas QML, biblioteca e detalhe do jogo. | Navegação funcional e atualização após cada gravação. |
| 6 — Experiência desktop | Bandeja, configurações, exportação, edição e notificações. | Captura funciona com janela minimizada e dados são exportáveis. |
| 7 — Robustez | Testes, falhas de rede, segurança, concorrência e desempenho. | Critérios de aceitação atendidos e falhas previsíveis tratadas. |
| 8 — Distribuição | Empacotar, testar em Windows limpo, documentar e publicar. | Executável/distribuição funcional sem ambiente Python instalado. |

O primeiro MVP técnico corresponde às etapas 0–3; o MVP de produto com biblioteca gráfica corresponde às etapas 0–6. As etapas 7–8 são necessárias antes de uma distribuição estável. Testes devem acompanhar todas as etapas, não apenas a etapa 7.

## 13. Estratégia de testes

A extensão opcional Steam segue o [AGENTS_Steam.md](AGENTS_Steam.md#13-extensão-autorizada--integração-steam-e-conquistas).
A S1 usa login OpenID na interface HTML para salvar o SteamID64 e importar a chave local para o cofre
do Windows. A captura automática opcional exige um AppID confirmado e coleta amostras OBS
durante a transmissão. Um worker consulta a Steam e só cria um marcador se puder estimar
a minutagem em um trecho contínuo. Os testes simulam o acesso à API e a gravação no SQLite.

| Cenário | Resultado esperado |
|---|---|
| Atalho durante live | Um registro persistido, com duração e hora válidas. |
| Atalho sem live | Nenhum marcador inválido criado; feedback apropriado. |
| OBS desconectado | Interface permanece responsiva; captura informa indisponibilidade. |
| Twitch indisponível | Marcador OBS salvo com metadados pendentes ou manuais. |
| Mudança de jogo na mesma live | Marcadores associados ao jogo correto ou sinalizados para revisão. |
| Duas lives no mesmo dia | Sessões distintas na biblioteca. |
| Live atravessa meia-noite | Mesma sessão; datas individuais corretas. |
| Reinício durante live | Recuperação de sessão quando identificável, sem duplicação indevida. |
| Reconexão do OBS | Preservação dos registros e distinção entre duração OBS e VOD. |
| Falha de escrita | Nenhuma confirmação de sucesso; erro recuperável. |
| Tecla mantida pressionada | Debounce impede duplicação acidental. |
| Janela minimizada | Captura funciona na bandeja e sem roubar foco. |
| Exportação | Arquivo válido com todos os registros selecionados. |
| Executável em Windows limpo | Interface, QML, banco, atalhos e integrações funcionam sem Conda. |

Utilizar mocks/fakes nos adaptadores OBS/Twitch em testes unitários; SQLite temporário nos testes de integração e OBS/Twitch reais em testes manuais controlados. Medir latência do acionamento até a amostragem e persistência, e consumo de recursos durante uma live. Definir metas quantitativas após coletar um baseline real.

```powershell
poetry run ruff check .
poetry run ruff format --check .
poetry run mypy src
poetry run pytest --cov=streammark --cov-report=term-missing
```

## 14. Geração da aplicação Windows

### 14.1 Executar em desenvolvimento

Após implementar o ponto de entrada e instalar o projeto:

```powershell
poetry run python -m streammark
```

O módulo `__main__.py` inicializa a janela Qt que renderiza os recursos HTML, CSS e JavaScript
empacotados no Qt WebEngine. A janela se comunica com os ViewModels pelo transporte local.

### 14.2 Empacotamento com PyInstaller

Execute o build no Windows x64 com o ambiente Conda ativo. O arquivo `streammark.spec`
configura a distribuição `onedir` em modo janela e inclui o frontend local e as migrações
Alembic. A saída é:

```text
dist/StreamMark/StreamMark.exe
```

Distribua a pasta `dist/StreamMark` completa, incluindo `_internal`. Para gerar o pacote:

```powershell
poetry run pyinstaller --noconfirm --clean streammark.spec
```

### 14.3 Validação e publicação

1. Executar testes e verificações estáticas.
2. Gerar build Windows x64 com versão identificada.
3. Testar em máquina/VM Windows sem Python, Anaconda ou Poetry.
4. Validar a interface Qt WebEngine, migrações, Keyring, conexão OBS, autenticação Twitch e atalhos.
5. Testar atualização preservando o banco e as configurações do usuário.
6. Compactar a distribuição em ZIP ou gerar instalador posteriormente (por exemplo, Inno Setup).
7. Publicar release versionada no GitHub com changelog, instruções de configuração e checksum.

Inicialmente, priorizar `onedir`. Avaliar `onefile` depois, considerando tempo de inicialização, extração de recursos e comportamento de antivírus. Para distribuição pública, avaliar assinatura digital e licenças das dependências, especialmente Qt/PySide6, e incluir os avisos exigidos.

## 15. Critérios de aceitação da primeira versão distribuível

- [ ] O usuário consegue configurar o OBS e registrar momentos por atalho global.
- [ ] Cada marcador contém posição temporal, data de registro e sessão identificável.
- [ ] O jogo é identificado automaticamente quando a Twitch fornece informação confiável, com correção manual disponível.
- [ ] A biblioteca agrupa marcadores por jogo e sessão, mesmo após reiniciar o programa.
- [ ] A aplicação permanece funcional na bandeja sem interromper o gameplay.
- [ ] A indisponibilidade da Twitch não impede a captura local via OBS.
- [ ] Credenciais não estão presentes no repositório, logs ou executável como segredos embutidos.
- [ ] O usuário consegue copiar, editar e exportar seus registros.
- [ ] A distribuição Windows foi testada em ambiente limpo.

## 16. Evolução futura

- Marcadores oficiais da Twitch e links de VOD com posição validada.
- Replay Buffer do OBS para salvar trechos de vídeo.
- Atalhos por categoria de momento, tags e status de utilização em cortes.
- Exportação para formatos de editores de vídeo.
- Estatísticas de transmissões e jogos.
- Suporte a outras plataformas por meio de adaptadores.

## 17. Premissas e decisões pendentes

Este documento descreve o planejamento, não uma aplicação já implementada. Windows 11, Python 3.12, F9, intervalo de atualização Twitch de 30 segundos, visual escuro e distribuição `onedir` são decisões iniciais propostas e ajustáveis. As versões exatas das dependências, a autenticação Twitch para distribuição pública, a precisão temporal, a compatibilidade dos atalhos e o empacotamento QML precisam ser validados durante o desenvolvimento. O fluxo deve evitar perder registros por falhas externas e não prometer equivalência entre o timestamp OBS e o VOD sem verificação.
