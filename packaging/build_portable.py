"""Build the Windows portable package for notes-pan.

Usage (from repo root):
    python packaging/build_portable.py [--with-alist]

Outputs:
    dist/NotesPan.exe
    dist/notes-pan-win64/NotesPan.exe + README.txt
    dist/notes-pan-win64.zip
    dist/notes-pan-win64-full.zip   (only with --with-alist)
"""
import argparse
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
NAME = "notes-pan-win64"


def run_pyinstaller():
    cmd = [
        sys.executable, "-m", "PyInstaller", str(ROOT / "packaging" / "notes-pan.spec"),
        "--distpath", str(DIST), "--workpath", str(ROOT / "build"),
        "--noconfirm", "--clean",
    ]
    subprocess.run(cmd, cwd=str(ROOT), check=True)


def zip_dir(src: Path, dest: Path):
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in sorted(src.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(src.parent).as_posix())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--with-alist", action="store_true",
                        help="also produce a zip with third-party tools/alist/alist.exe")
    args = parser.parse_args()

    run_pyinstaller()
    exe = DIST / "NotesPan.exe"
    if not exe.is_file():
        raise SystemExit(f"missing build output: {exe}")

    portable = DIST / NAME
    if portable.exists():
        shutil.rmtree(portable)
    portable.mkdir(parents=True)
    shutil.copy2(exe, portable / "NotesPan.exe")
    shutil.copy2(ROOT / "packaging" / "README-使用说明.txt", portable / "README.txt")
    zip_dir(portable, DIST / f"{NAME}.zip")
    print(f"built {DIST / f'{NAME}.zip'}")

    if args.with_alist:
        full = DIST / f"{NAME}-full"
        if full.exists():
            shutil.rmtree(full)
        shutil.copytree(portable, full)
        alist = ROOT / "tools" / "alist" / "alist.exe"
        if alist.is_file():
            (full / "tools" / "alist").mkdir(parents=True, exist_ok=True)
            shutil.copy2(alist, full / "tools" / "alist" / "alist.exe")
        zip_dir(full, DIST / f"{NAME}-full.zip")
        print(f"built {DIST / f'{NAME}-full.zip'}")


if __name__ == "__main__":
    main()
