# StreamMark

> **Mark the moment.**

O StreamMark é uma aplicação desktop independente para Windows que registra momentos
relevantes de uma transmissão por meio de um atalho global, sem interromper o gameplay.
Os registros serão associados a sessões e jogos e organizados em uma biblioteca local.

## Demonstração

![Demonstração do StreamMark registrando um momento, selecionando eventos e navegando pela Biblioteca por jogo e por live](assets/streammark-demo.gif)

O GIF mostra a interface do StreamMark com dados fictícios. Em **Transmissão**, use
**Marcar momento** ou pressione **F9**. Na **Biblioteca**, consulte os registros por
jogo ou por live e use **Selecionar Itens** para escolher o que exportar.

## Requisitos de desenvolvimento

- Windows 11 x64;
- Conda;
- Python 3.12;
- Poetry 2.5.1.

## Preparação do ambiente

No Anaconda Prompt ou em um PowerShell com Conda inicializado:

```powershell
conda env create -f environment.yml
conda activate streammark
poetry config virtualenvs.create false --local
poetry env info
poetry install --with dev,build
```

Antes de instalar, confirme que o Python pertence ao ambiente `streammark`:

```powershell
python -c "import sys; print(sys.executable)"
poetry run python -c "import sys; print(sys.executable)"
```

O Conda fornece apenas o Python, o `pip` e o Poetry. As bibliotecas da aplicação são
resolvidas exclusivamente pelo Poetry e fixadas em `poetry.lock`.

## Execução

```powershell
poetry run python -m streammark
```

O comando aplica as migrações e abre uma janela local do StreamMark. O HTML é renderizado pelo
Qt WebEngine dentro da aplicação; o navegador padrão não é aberto:

```powershell
poetry run python -m streammark
poetry run python -m streammark --version
```

Internamente, a janela usa uma porta temporária em `127.0.0.1`, que não é exposta na rede local.
O mesmo HTML e CSS é renderizado em Windows, Linux e macOS, mas a integração completa com atalho
global, OBS e empacotamento ainda requer validação por sistema operacional.

## Distribuição Windows

No ambiente Conda `streammark`, com o grupo de dependências `build` instalado, execute:

```powershell
poetry run pyinstaller --noconfirm --clean streammark.spec
```

O executável fica em `dist/StreamMark/StreamMark.exe`. Copie ou compacte a pasta
`dist/StreamMark` inteira, incluindo `_internal`. A instalação usa os diretórios de dados
do usuário e permite fornecer um Client ID público da Twitch em um `.env` ao lado do
executável. Consulte o [guia da distribuição](docs/windows-distribution.md).

## Persistência

O banco é armazenado fora da instalação, no diretório de dados do usuário resolvido por
`platformdirs`. A aplicação deve executar `upgrade_database()` durante sua composição para
aplicar as migrações empacotadas antes de abrir os serviços.

Repositórios recebem uma sessão SQLAlchemy criada por `Database` e não executam commit.
Operações compostas devem usar um único limite transacional:

```python
with database.transaction() as session:
    GameRepository(session).add(game)
    StreamRepository(session).add(stream)
    MarkerRepository(session).add(marker)
```

Se qualquer gravação falhar, toda a operação é revertida.

## OBS e sessões locais

`ObsConnectionManager` reutiliza uma conexão `obsws-python`, aplica timeout e informa os
estados `disconnected`, `connecting`, `connected` e `backoff`. O backoff não bloqueia a
thread com esperas; uma tentativa antecipada recebe o tempo restante para nova conexão.

O adaptador é síncrono e não deve ser chamado pela thread gráfica. O pipeline de captura o
executa no worker responsável pela fila de eventos.

`StreamSessionService` cria uma sessão local quando encontra um output ativo, mantém a
sessão enquanto a duração avança e encerra quando o output fica inativo. Uma redução da
duração fora de reconexão representa um novo output e cria outra sessão. Durante
`outputReconnecting`, a sessão existente é preservada.

Após reiniciar o aplicativo, não existe evidência local suficiente para afirmar que o
output ativo é a mesma sessão anterior. Nesse caso, a sessão local antiga é encerrada e
uma nova é criada. A integração Twitch reconcilia essa ambiguidade por meio do ID confiável
da transmissão, movendo os marcadores para a sessão previamente conhecida quando necessário.

A senha OBS não faz parte das configurações persistidas. A composição deve recuperá-la do
Keyring e entregá-la diretamente ao adaptador. O namespace de logs do `obsws-python` é
limitado a avisos/erros porque a versão usada inclui a senha em sua mensagem informativa
de conexão.

## Captura

O callback do hotkey executa somente operações em memória: captura `created_at` em UTC,
captura a referência monotônica, aplica debounce e tenta `put_nowait` em uma fila limitada.
OBS, rede e SQLite são acessados exclusivamente pelo worker.

Resultados imediatos do callback:

- `queued`: evento aceito;
- `debounced`: repetição dentro da janela configurada;
- `queue_full`: capacidade esgotada, sem descarte silencioso;
- `stopped`: pipeline não está aceitando eventos.

Resultados finais do worker distinguem sucesso, OBS indisponível, ausência de live,
reconexão, falha de persistência e erro interno. O resultado `saved` contém os IDs do
marcador e da sessão e só é entregue após o commit.

Na ausência de Twitch ou seleção manual, o marcador é salvo com jogo desconhecido. Um
provedor injetável usa seleção manual ou cache Twitch sem alterar o fluxo de captura.

## Twitch

Em **Configurações → Twitch**, clique em **Conectar com a Twitch** e autorize o StreamMark
no navegador. Volte à janela do aplicativo para acompanhar a confirmação. O canal é identificado
pela conta autorizada e fica disponível para consulta sem reiniciar o aplicativo.

Para preparar uma instalação de desenvolvimento, registre o StreamMark como cliente público
no console de desenvolvedores da Twitch e forneça o identificador público ao iniciar:

```powershell
$env:STREAMMARK_TWITCH_CLIENT_ID = "<Client ID público do StreamMark>"
poetry run python -m streammark
```

Também é possível definir `STREAMMARK_TWITCH_CLIENT_ID` no arquivo `.env` da pasta de execução.
A variável do processo tem prioridade, seguida pelo `.env` e pelo Client ID previamente salvo.
O aplicativo usa Device Code Grant e dispensa `client_secret`.

O par de tokens é gravado como um único segredo no Keyring do sistema, sem fallback para
arquivo em texto puro. `TwitchAuthManager` valida o token no primeiro uso e periodicamente,
renova o par em segundo plano quando necessário, persiste o refresh token rotacionado e
valida o novo acesso. Falhas temporárias preservam as credenciais para a próxima tentativa.
Se a Twitch rejeitar a renovação ou o novo acesso, o StreamMark remove a autorização
inválida do Keyring e solicita uma nova conexão na próxima abertura.

`TwitchMetadataService` consulta `/helix/streams` e `/helix/games` em uma thread própria, com
intervalo padrão de 30 segundos. O resultado em memória é lido instantaneamente pelo fluxo de
captura: uma indisponibilidade da Twitch mantém o último cache marcado como desatualizado e não
impede o marcador local. A captura desktop usa a categoria da Twitch automaticamente.
Quando o jogo fica desconhecido, a associação pode ser corrigida depois no marcador.

As capas são baixadas por HTTPS, têm tipo e tamanho validados e são gravadas atomicamente no
diretório de cache do usuário. A suíte automatizada usa respostas simuladas da Twitch.

### Steam (S1)

Em **Configurações → Steam**, clique em **Entrar com a Steam** e conclua o login no navegador.
O StreamMark verifica o retorno OpenID e salva o SteamID64 automaticamente.
A chave pessoal da [Steam Web API](https://steamcommunity.com/dev/apikey) pode ser provisionada
com `STREAMMARK_STEAM_WEB_API_KEY` no `.env` local ou no ambiente do processo. No login, o
StreamMark copia a chave para o Cofre de Credenciais do Windows, vinculada à conta confirmada.
O `.env` local permanece em texto simples e deve ficar fora do Git e da distribuição.

A S1 inclui um cliente de leitura testado com respostas simuladas. A tela Steam confirma
a identidade e salva a conexão.

### Conquistas automáticas da Steam

1. Vincule sua conta Steam com a chave Web API configurada.
2. Em **Configurações → Steam**, confirme que **Registrar conquistas Steam automaticamente**
   está marcado. Essa opção vem ativada por padrão.
3. Durante a transmissão, mantenha sua atividade de jogo visível na Steam. O StreamMark
   vincula o jogo quando o título da atividade coincide exatamente com o jogo identificado
   na live, ignorando diferenças de maiúsculas e espaços. Vínculos existentes são preservados.
4. Se o título divergir ou houver ambiguidade, use **Vincular jogo à Steam** na tela
   **Transmissão**. No detalhe, clique em **Vincular jogo aberto na Steam** para salvar o vínculo.

O primeiro retorno para cada conta e AppID estabelece a referência e pode recuperar
desbloqueios que já tenham amostras OBS válidas. A consulta periódica a cada 15 segundos
confere novas conquistas e usa amostras próximas do OBS para estimar a minutagem. Eventos
recebidos mais de cinco minutos depois do desbloqueio exigem amostras que identifiquem a
mesma conta e o mesmo AppID. A tela **Transmissão** mostra a última consulta bem-sucedida
e a última conquista registrada para o jogo atual. Eventos
sem amostras suficientes ficam pendentes no detalhe do jogo. Com o modo automático ativado,
o StreamMark reavalia pendências com horário conhecido usando amostras salvas, inclusive
após trocar de jogo ou reiniciar. Quando houver um único
marcador manual correspondente, o StreamMark adiciona a conquista ao registro existente.
O CSV inclui a origem e os campos Steam. A coluna `steam_achievements` contém uma
lista JSON para preservar uma linha por marcador.

#### Overlay de conquistas no OBS

Em **Configurações → Steam**, edite **Formato do overlay de conquistas** e clique em
**Como adicionar ao OBS** para copiar o caminho de `conquistas-steam.txt`.
No OBS, adicione **Texto (GDI+)**, marque **Ler do arquivo** e selecione esse TXT.
O padrão é `{nome} · Conquistas {obtidas}/{total}`.

Com o registro automático ligado e o jogo vinculado, o StreamMark conta também as
conquistas obtidas antes da live. O texto acompanha as consultas à Steam, conserva a
última contagem válida durante falhas temporárias do mesmo jogo e é limpo ao trocar de
jogo até que a nova contagem esteja disponível.

A Biblioteca agrupa os momentos por jogo ou por live. Na visualização por live, uma
mudança de jogo entre momentos inicia outro bloco. No detalhe, **Selecionar Itens** exibe
os checkboxes e permite abrir o TXT ou excluir os momentos marcados. **Salvar CSV** usa
a seleção quando houver e exporta todo o detalhe quando estiver vazia. O TXT abre no
editor padrão do sistema. Em
**Configurações → Comportamento**, o padrão TXT permite rearranjar `{nome}`,
`{timestemp}`, `{data}`, `{hora}` e `{conquista}`. O botão **?** explica os campos.
O padrão é `{timestemp} - {conquista} - {nome}`. Quando a Steam fornece um nome,
ele aparece no TXT. Registros antigos sem nome usam o identificador da conquista.

A solicitação da etapa 5 substituiu PySide6/QML por HTML, CSS e JavaScript para manter a mesma
apresentação visual entre sistemas. A decisão e seus impactos estão registrados em
[`docs/decisions/0001-local-web-ui.md`](docs/decisions/0001-local-web-ui.md).

`WebUiViewModel` transforma consultas de curta duração ao SQLite em contratos JSON.
`StreamMarkWindow` hospeda o frontend em um `QWebEngineView`, bloqueia navegação para origens
externas e encerra o servidor interno junto com a janela. O servidor HTTP aceita conexões apenas
pelo loopback e entrega assets do pacote sem depender do diretório corrente. O frontend atualiza
o estado a cada cinco segundos e imediatamente após uma solicitação de captura, permitindo
refletir commits sem recarregar a tela.

A tela de Transmissão apresenta conexões, jogo, duração, atalho e momentos da sessão. A
Biblioteca permite pesquisa e abre o detalhe agrupado pelo identificador da sessão. A tela de
Configurações permite testar o OBS, configurar o atalho e gerenciar a autorização da Twitch.
Ao iniciar, o assistente mostra as integrações que precisam ser configuradas. Ele inclui
instruções do WebSocket e aplica a conexão OBS assim que o teste é bem-sucedido. Use
**Configurar depois** para abrir a interface e concluir a configuração em outro momento.
As preferências são salvas automaticamente ao alterar um controle. Para campos de texto, o
salvamento ocorre ao sair do campo ou pressionar Enter. Use **Sair** na bandeja antes de abrir o aplicativo novamente para
aplicar alterações de conexão e atalho. Fechar a janela pode recolher o StreamMark à bandeja
e manter a captura ativa. Senhas e tokens ficam no Keyring.

Para instalar os hooks locais:

```powershell
poetry run pre-commit install
```

Testes automatizados não dependem de OBS, Twitch, credenciais ou acesso à internet. Os
testes de integração usam bancos SQLite temporários e migrações reais.

