# StreamMark para Windows

Extraia ou copie a pasta **StreamMark** inteira e abra `StreamMark.exe`.
A pasta `_internal` contém Python, Qt WebEngine e os recursos carregados pelo executável.
O usuário final pode abrir o programa sem instalar Python ou Conda.

Configure o OBS pelo menu **Configurações**. Para habilitar o botão de conexão da Twitch,
forneça o Client ID público em `STREAMMARK_TWITCH_CLIENT_ID` no ambiente do processo ou
em um arquivo `.env` ao lado do executável. Senhas e tokens são armazenados no cofre do
sistema. Distribua a pasta completa com os avisos e licenças das dependências.

## Build local com configuração embutida

Defina `STREAMMARK_EMBED_LOCAL_ENV=1` antes de rodar o PyInstaller para incorporar
`STREAMMARK_TWITCH_CLIENT_ID` e `STREAMMARK_STEAM_WEB_API_KEY` do `.env` da raiz.
Variáveis de ambiente e valores do `.env` ao lado do executável têm precedência.
O binário resultante permite extrair os valores embutidos. O build padrão, sem essa
variável, mantém as credenciais fora do executável.

O banco e as preferências ficam nos diretórios do usuário. Faça uma cópia do banco
antes de substituir uma versão existente e encerre o StreamMark pela bandeja antes
de atualizar.

## Verificação do pacote

No PowerShell, execute a partir da pasta do executável:

```powershell
$teste = Start-Process .\StreamMark.exe -ArgumentList '--self-test' -WindowStyle Hidden -Wait -PassThru
$teste.ExitCode
```

O código 0 confirma que a migração SQLite e o carregamento do HTML pelo Qt WebEngine
funcionaram com um banco temporário. A validação de OBS, Twitch, Keyring e atalho global
deve ser feita separadamente em um Windows limpo.

Os avisos e textos de licença do Qt ficam em `_internal/licenses/qt`. O arquivo
`NOTICES.md` identifica as versões, as atribuições e as referências de código-fonte.
Inclua esses avisos junto ao executável.
