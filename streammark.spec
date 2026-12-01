# PyInstaller Windows x64 bundle for the Qt WebEngine desktop application.
from pathlib import Path
from importlib.metadata import distributions
from sys import base_prefix
from struct import pack

from PyInstaller.utils.hooks import copy_metadata
from PySide6.QtCore import QBuffer, QIODevice, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

root = Path(SPECPATH)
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


icon_path = Path(workpath) / "streammark.ico"
build_windows_icon(package / "ui" / "web" / "streammark.svg", icon_path)

runtime_packages = {
    "alembic", "annotated-types", "anyio", "certifi", "greenlet", "h11", "httpcore",
    "httpx", "idna", "jaraco.classes", "jaraco.context", "jaraco.functools", "keyring",
    "loguru", "mako", "markupsafe", "more-itertools", "obsws-python", "platformdirs",
    "pydantic", "pydantic-core", "pydantic-settings", "pynput", "pyside6",
    "pyside6-addons", "pyside6-essentials", "python-dotenv", "pywin32-ctypes",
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
    pathex=[str(source)],
    datas=[
        (str(package / "ui" / "web"), "streammark/ui/web"),
        (str(package / "database" / "migrations"), "streammark/database/migrations"),
        (str(root / "docs" / "windows-distribution.md"), "."),
        *copy_metadata("keyring"),
        *notices,
    ],
    hiddenimports=[
        "keyring.backends.Windows",
        "logging.config",  # Alembic loads the bundled env.py dynamically.
        "pynput.keyboard._win32",
        "pynput.mouse._win32",
        "sqlalchemy.dialects.sqlite.pysqlite",
    ],
    excludes=["tkinter"],
)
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
    analysis.binaries,
    analysis.datas,
    name="StreamMark",
    upx=False,
)
