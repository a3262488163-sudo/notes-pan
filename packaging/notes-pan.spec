# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for the notes-pan portable Windows desktop build.
# Build from the repo root:
#   python -m PyInstaller packaging/notes-pan.spec --distpath dist --workpath build --noconfirm --clean
import os
from PyInstaller.utils.hooks import collect_all

ROOT = os.path.dirname(SPECPATH)

datas = [
    (os.path.join(ROOT, "notespan", "static"), os.path.join("notespan", "static")),
    (os.path.join(ROOT, "models", "ner"), os.path.join("models", "ner")),
]
binaries = []
hiddenimports = ["notespan.ner_features"]

# Optional local NER dependencies (fall back to rules when absent).
for pkg in ("jieba", "pycrfsuite"):
    try:
        pkg_datas, pkg_binaries, pkg_hidden = collect_all(pkg)
        datas += pkg_datas
        binaries += pkg_binaries
        hiddenimports += pkg_hidden
    except Exception as exc:  # pragma: no cover - build-time diagnostics
        print(f"[notes-pan.spec] skip optional package {pkg}: {exc}")

a = Analysis(
    [os.path.join(SPECPATH, "notes_pan_entry.py")],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "numpy", "scipy", "PIL", "pytest"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="NotesPan",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
