# Qt e Chromium no StreamMark para Windows

O StreamMark usa bibliotecas compartilhadas do Qt. Este pacote inclui Qt 6.12.0, PySide6
e Shiboken6 6.12.0 e Qt WebEngine 6.140.0 (wheel PySide6-WebEngine 6.12.0.140).
Esses componentes são fornecidos pelo Qt Project, pela The Qt Company e pelos respectivos
contribuidores, sob suas licenças de código aberto. A parte do Qt e dos bindings usada
nesta distribuição adota a LGPL 3.0. O Chromium incorporado ao Qt WebEngine mantém as
licenças de seus autores, incluindo componentes sob LGPL 2.1.

Os textos da [LGPL 3.0](LGPL-3.0.txt), [GPL 3.0](GPL-3.0.txt) e [LGPL 2.1](LGPL-2.1.txt)
acompanham este aviso. A LGPL 3.0 incorpora a GPL 3.0 com permissões adicionais. Os
arquivos `*-THIRD-PARTY-NOTICES.txt` incluem avisos de direitos autorais e licenças
publicados pela Qt. Veja também os inventários completos dos fornecedores.

- [Licenças e avisos do Qt 6.12](https://doc.qt.io/qt-6.12/licenses-used-in-qt.html)
- [Licenças e avisos do Qt WebEngine e do Chromium](https://doc.qt.io/qtwebengine/qtwebengine-licensing.html)
- [Licenças e avisos do Qt for Python](https://doc.qt.io/qtforpython-6/licenses.html)

## Referências de código-fonte

- [Qt 6.12.0 e seus submódulos](https://download.qt.io/official_releases/qt/6.12/6.12.0/submodules/)
- [PySide6 e Shiboken6 6.12.0](https://github.com/pyside/pyside-setup/tree/v6.12.0)
- [Qt WebEngine 6.140.0-rc](https://download.qt.io/development_releases/qtwebengine/6.140.0-rc/)
- [Wheel original PySide6-WebEngine 6.12.0.140](https://pypi.org/project/PySide6-WebEngine/6.12.0.140/)

O binário WebEngine informa Chromium 140.0.7339.225 com correções de segurança até
152.0.7977.83. O wheel saiu antes da versão final do WebEngine. A correspondência
exata entre os binários e o código-fonte nativo ainda precisa ser confirmada.
[Discussão do Qt sobre esse wheel](https://forum.qt.io/topic/165231/corresponding-source-code-and-third-party-notices-for-pyside6-webengine-pdf-6-12-0-140-windows-wheels/4)

As DLLs do Qt e os módulos binários do PySide6 são arquivos separados em
`_internal/PySide6` e `_internal/shiboken6`. É possível substituí-los por builds
modificados com ABI compatível, mantendo as DLLs, os plugins e os recursos correspondentes.
Interrompa o aplicativo antes de trocar os arquivos. É permitida a engenharia reversa
necessária para depurar modificações nessas bibliotecas nos termos da LGPL.
