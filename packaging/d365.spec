# PyInstaller spec for the desktop app (onedir).
#   macOS:   dist/D365 Data Tools.app
#   Windows: dist/D365DataTools/ with D365DataTools.exe (windowed) and d365.exe (console CLI)
# Run through packaging/build_macos.sh or packaging/build_windows.ps1.
# ruff: noqa
import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).resolve().parent
SRC = ROOT / "src"
ICONS = Path(SPECPATH) / "icons"
sys.path.insert(0, str(SRC))
from d365tool import __version__  # noqa: E402

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"
APP_NAME = "D365 Data Tools"
BUNDLE_ID = "io.github.albertcanfield.d365datatool"
# PEP 440 dev/pre tags are not valid CFBundleVersion values; keep the numeric part.
PLIST_VERSION = ".".join(p for p in __version__.split(".")[:3] if p.isdigit()) or "0.0.0"


def _optional(names):
    out = []
    for n in names:
        try:
            out += collect_submodules(n)
        except Exception:
            pass
    return out


hiddenimports = [
    *collect_submodules("d365tool"),
    *collect_submodules("uvicorn"),
    *collect_submodules("azure.identity"),
    *collect_submodules("msal"),
    *collect_submodules("msal_extensions"),
    *collect_submodules("keyring.backends"),
    *collect_submodules("sqlglot.dialects"),
    *collect_submodules("ruamel.yaml"),
    *collect_submodules("openpyxl"),
    *collect_submodules("h2"),
    *_optional(["mcp", "structlog", "jinja2", "multipart", "python_multipart"]),
    "webview",
]
if IS_MAC:
    hiddenimports += ["webview.platforms.cocoa", "PyObjCTools.AppHelper", "AppKit", "Foundation"]
    hiddenimports += _optional(["keyring.backends.macOS"])
elif IS_WIN:
    hiddenimports += [
        "webview.platforms.winforms",
        "webview.platforms.edgechromium",
        "clr",
        "win32ctypes.core",
    ]
    hiddenimports += _optional(["keyring.backends.Windows", "win32ctypes"])
else:
    hiddenimports += _optional(["webview.platforms.gtk", "webview.platforms.qt"])

datas = [
    *collect_data_files("d365tool"),
    *collect_data_files("sqlglot"),
    *collect_data_files("certifi"),
]
for dist in ("d365-data-tool", "keyring", "mcp", "azure-identity", "msal"):
    try:
        datas += copy_metadata(dist)
    except Exception:
        pass

a = Analysis(
    [str(SRC / "d365tool" / "desktop" / "__main__.py")],
    pathex=[str(SRC)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "pytest", "respx", "IPython", "matplotlib"],
    noarchive=False,
)
pyz = PYZ(a.pure)

icon = str(ICONS / ("d365.icns" if IS_MAC else "d365.ico"))
exe_name = APP_NAME if IS_MAC else "D365DataTools"
sign_identity = os.environ.get("MACOS_SIGN_IDENTITY") or None
entitlements = str(Path(SPECPATH) / "macos" / "entitlements.plist") if sign_identity else None

app_exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=exe_name,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=os.environ.get("D365_TARGET_ARCH") or None,
    codesign_identity=sign_identity,
    entitlements_file=entitlements,
    icon=icon,
)
exes = [app_exe]
if IS_WIN:
    # Console twin for terminal use (`d365 ...`); shares every file with the windowed app.
    exes.append(
        EXE(
            pyz,
            a.scripts,
            [],
            exclude_binaries=True,
            name="d365",
            console=True,
            icon=icon,
        )
    )

coll = COLLECT(
    *exes,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="D365DataTools" if IS_WIN else APP_NAME,
)

if IS_MAC:
    app = BUNDLE(
        coll,
        name=f"{APP_NAME}.app",
        icon=icon,
        bundle_identifier=BUNDLE_ID,
        version=PLIST_VERSION,
        info_plist={
            "CFBundleName": APP_NAME,
            "CFBundleDisplayName": APP_NAME,
            "CFBundleShortVersionString": __version__,
            "CFBundleVersion": PLIST_VERSION,
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "12.0",
            "LSApplicationCategoryType": "public.app-category.developer-tools",
            "NSHumanReadableCopyright": "Copyright Albert Canfield. GNU AGPL v3 or later.",
            "NSRequiresAquaSystemAppearance": False,
        },
    )
