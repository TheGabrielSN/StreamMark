# PyInstaller Windows x64 bundle for the Qt WebEngine desktop application.
from importlib.metadata import distributions
from os import getenv
from pathlib import Path
from struct import pack
from sys import base_prefix

import pefile
from dotenv import dotenv_values
from PyInstaller.building.api import COLLECT, EXE, PYZ
from PyInstaller.building.build_main import Analysis
from PyInstaller.config import CONF
from PyInstaller.utils.hooks import copy_metadata
from PySide6.QtCore import QBuffer, QIODevice, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

root = Path(CONF["specpath"])
source = root / "src"
package = source / "streammark"


def build_windows_icon(svg_path, ico_path):
    """Render the shared brand SVG into the sizes used by Windows Explorer."""
    renderer = QSvgRenderer(str(svg_path))
    if not renderer.isValid():
        raise ValueError(f"Invalid StreamMark icon: {svg_path}")
    sizes = (16, 24, 32, 48, 64, 128, 256)
    header = pack("<HHH", 0, 1, len(sizes))
    directory = bytearray()
    images = bytearray()
    for size in sizes:
        image = QImage(size, size, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        renderer.render(painter)
        painter.end()
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        if not image.save(buffer, "PNG"):
            raise RuntimeError("Could not encode the StreamMark icon")
        png = bytes(buffer.data())
        offset = len(header) + 16 * len(sizes) + len(images)
        directory.extend(pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(png), offset))
        images.extend(png)
    ico_path.write_bytes(header + directory + images)


icon_path = Path(CONF["workpath"]) / "streammark.ico"
build_windows_icon(package / "ui" / "web" / "streammark.svg", icon_path)

environment_imports = []
if getenv("STREAMMARK_EMBED_LOCAL_ENV") == "1":
    keys = ("STREAMMARK_TWITCH_CLIENT_ID", "STREAMMARK_STEAM_WEB_API_KEY")
    values = dotenv_values(root / ".env", interpolate=False)
    embedded = {key: (values.get(key) or "").strip() for key in keys}
    if not all(embedded.values()):
        raise ValueError("Missing Twitch Client ID or Steam Web API key in the build .env")
    module = Path(CONF["workpath"]) / "_streammark_build_environment.py"
    module.write_text(f"VALUES = {embedded!r}\n", encoding="utf-8")
    environment_imports.append(module.stem)


def widget_runtime(binaries, datas):
    """Keep Qt Widgets/WebEngine and their dependencies without the QML plugin catalog."""
    plugins = {
        "iconengines/qsvgicon.dll",
        "imageformats/qgif.dll",
        "imageformats/qico.dll",
        "imageformats/qjpeg.dll",
        "imageformats/qsvg.dll",
        "imageformats/qwebp.dll",
        "networkinformation/qnetworklistmanager.dll",
        "platforms/qwindows.dll",
        "styles/qmodernwindowsstyle.dll",
        "tls/qcertonlybackend.dll",
        "tls/qopensslbackend.dll",
        "tls/qschannelbackend.dll",
    }

    def include(entry):
        name = entry[0].replace("\\", "/").lower()
        return not (
            name.startswith("pyside6/qml/")
            or name.startswith("pyside6/plugins/")
            and name.removeprefix("pyside6/plugins/") not in plugins
            or name.startswith(("pyside6/resources/", "pyside6/translations/"))
            and (name.endswith(".debug.pak") or name.endswith(".debug.bin"))
        )

    # WebEngine Widgets links against several Qt Quick libraries even with no QML UI.
    # Follow both ordinary and delayed PE imports from the retained Qt entry points.
    libraries = {}
    kept = []
    for entry in filter(include, binaries):
        name = entry[0].replace("\\", "/").lower()
        if name.startswith("pyside6/qt6") and name.endswith(".dll"):
            libraries[name.removeprefix("pyside6/")] = entry
        else:
            kept.append(entry)

    pending = [entry for entry in kept if entry[0].lower().startswith("pyside6")]
    while pending:
        _, source_path, _ = pending.pop()
        with pefile.PE(source_path, fast_load=True) as image:
            image.parse_data_directories(directories=[1, 13])
            for table in ("DIRECTORY_ENTRY_IMPORT", "DIRECTORY_ENTRY_DELAY_IMPORT"):
                for imported in getattr(image, table, ()):
                    entry = libraries.pop(imported.dll.decode("ascii").lower(), None)
                    if entry is not None:
                        kept.append(entry)
                        pending.append(entry)
    return kept, list(filter(include, datas))


runtime_packages = {
    "alembic", "annotated-types", "anyio", "certifi", "greenlet", "h11", "httpcore",
    "httpx", "idna", "jaraco.classes", "jaraco.context", "jaraco.functools", "keyring",
    "loguru", "mako", "markupsafe", "more-itertools", "obsws-python", "platformdirs",
    "pydantic", "pydantic-core", "pydantic-settings", "pynput", "pyside6",
    "pyside6-addons", "pyside6-essentials", "pyside6-webengine", "python-dotenv", "pywin32-ctypes",
    "shiboken6", "six", "sqlalchemy", "typing-extensions", "typing-inspection",
    "websocket-client", "win32-setctime",
}
notices = []
for dependency in distributions():
    name = dependency.metadata["Name"].lower().replace("_", "-")
    if name not in runtime_packages:
        continue
    for file in dependency.files or ():
        if file.name.lower().startswith(("license", "copying", "notice")):
            full_path = dependency.locate_file(file)
            if full_path.is_file():
                notices.append((str(full_path), f"licenses/{name}"))
python_license = Path(base_prefix) / "LICENSE_PYTHON.txt"
if python_license.is_file():
    notices.append((str(python_license), "licenses/python"))

analysis = Analysis(
    [str(package / "__main__.py")],
    pathex=[str(source), *([CONF["workpath"]] if environment_imports else [])],
    datas=[
        (str(package / "ui" / "web"), "streammark/ui/web"),
        (str(package / "database" / "migrations"), "streammark/database/migrations"),
        (str(root / "docs" / "windows-distribution.md"), "."),
        (str(root / "LICENSE"), "licenses/streammark"),
        (str(root / "docs" / "licenses" / "qt"), "licenses/qt"),
        *copy_metadata("keyring"),
        *notices,
    ],
    hiddenimports=[
        "keyring.backends.Windows",
        "logging.config",  # Alembic loads the bundled env.py dynamically.
        "pynput.keyboard._win32",
        "pynput.mouse._win32",
        "sqlalchemy.dialects.sqlite.pysqlite",
        *environment_imports,
    ],
    excludes=["tkinter"],
)
windows_binaries, windows_datas = widget_runtime(analysis.binaries, analysis.datas)
archive = PYZ(analysis.pure)
executable = EXE(
    archive,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="StreamMark",
    icon=str(icon_path),
    console=False,
    upx=False,
)
bundle = COLLECT(
    executable,
    windows_binaries,
    windows_datas,
    name="StreamMark",
    upx=False,
)
