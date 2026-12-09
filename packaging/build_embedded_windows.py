#!/usr/bin/env python3
"""Assemble a Windows runtime that launches through the PSF-signed embeddable Python.

Windows Smart App Control refuses unsigned executables it has no reputation for,
so the PyInstaller ``.exe`` cannot run on such hosts. The python.org embeddable
package is Authenticode-signed by the Python Software Foundation, and Windows
already trusts the unmodified PyPI wheels the lock pins. This script lays out:

    <output>/<exe-name>          renamed python.exe (the signature does not cover the name)
    <output>/python313._pth      isolated import path
    <output>/lib.zip             pure-Python packages, compiled (like PyInstaller's PYZ)
    <output>/lib/                packages that cannot live in a zip, compiled, no sources
    <output>/code4me-launch.json the arguments the plugin and proxy put first

Installs sit deep in the IDE's system directory and Windows limits paths to 260
characters unless long paths are enabled, so nothing ships under
``Lib/site-packages`` or ``__pycache__``: pure packages go into ``lib.zip``
(inner paths do not count), and the rest keep only short sourceless ``.pyc`` files.

Run it on Windows with the CPython minor version the embeddable package has, so
``pip`` selects Windows wheels and the compiled ``.pyc`` files match the interpreter.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import py_compile
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

EMBED_VERSION = "3.13.15"
EMBED_SHA256 = "d1f04d990aee1253d8569e8e5104e30fa9f5fa830899f14843448872d936a2cf"
EMBED_URL = (
    f"https://www.python.org/ftp/python/{EMBED_VERSION}/python-{EMBED_VERSION}-embed-amd64.zip"
)
LAUNCH_DESCRIPTOR = "code4me-launch.json"
NATIVE_SUFFIXES = (".pyd", ".dll", ".so")
# Packages that hand out paths to their data files, kept out of lib.zip: from a
# zip, certifi.where() copies cacert.pem to %TEMP% at every launch (and leaves
# it behind when the agent is killed).
ALWAYS_ON_DISK = frozenset({"certifi"})


def launch_descriptor(module: str) -> dict[str, object]:
    """``-I`` ignores the participant's ``PYTHON*`` variables, ``-B`` keeps the
    verified install unchanged, and ``-X utf8`` matches macOS/Linux stdio."""
    return {"schema_version": 1, "args": ["-I", "-B", "-X", "utf8", "-m", module]}


def pth_text(dll_stem: str, extra_paths: list[str]) -> str:
    # Paths are relative to the ._pth file. The extra paths come from the
    # packages' own .pth files, which site would not process for these dirs.
    lines = [f"{dll_stem}.zip", ".", "lib", "lib.zip", *extra_paths, "import site"]
    return "\n".join(lines) + "\n"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def embeddable_zip(explicit: Path | None, cache: Path) -> Path:
    """The pinned embeddable package: ``explicit``, else the cache, else a download.

    A download lands under a temporary name and enters the cache only once its
    SHA-256 matches; a cached file that no longer matches is deleted, so a bad
    download is never reused. An ``explicit`` file is checked but left alone.
    """
    if explicit is not None:
        actual = sha256_of(explicit)
        if actual != EMBED_SHA256:
            raise SystemExit(
                f"embeddable Python {explicit} has SHA-256 {actual}, expected {EMBED_SHA256}"
            )
        return explicit
    archive = cache / f"python-{EMBED_VERSION}-embed-amd64.zip"
    if archive.is_file():
        actual = sha256_of(archive)
        if actual == EMBED_SHA256:
            return archive
        archive.unlink()
        print(
            f"deleted cached {archive.name}: SHA-256 {actual} does not match; downloading again",
            file=sys.stderr,
        )
    cache.mkdir(parents=True, exist_ok=True)
    partial = archive.with_name(archive.name + ".part")
    try:
        with (
            urllib.request.urlopen(EMBED_URL, timeout=120) as response,
            partial.open("wb") as sink,
        ):
            shutil.copyfileobj(response, sink)
        actual = sha256_of(partial)
        if actual != EMBED_SHA256:
            raise SystemExit(
                f"downloaded {EMBED_URL} has SHA-256 {actual}, expected {EMBED_SHA256}; deleted it"
            )
        partial.replace(archive)
    finally:
        partial.unlink(missing_ok=True)
    return archive


def interpreter_dll_stem(root: Path) -> str:
    stems = sorted(p.stem for p in root.glob("python3*.dll") if p.stem != "python3")
    if len(stems) != 1:
        raise SystemExit(f"expected one versioned python DLL in {root}, found {stems}")
    return stems[0]


def stays_on_disk(entry: Path, keep: set[str]) -> bool:
    """Extension modules and namespace packages cannot be imported from a zip;
    ``keep`` names our own packages, which may read files next to their code."""
    if entry.is_file():
        return entry.suffix != ".py" or entry.stem in keep
    if entry.name.endswith(".dist-info"):
        return False
    return (
        entry.name in keep
        or not (entry / "__init__.py").is_file()
        or any(path.suffix.lower() in NATIVE_SUFFIXES for path in entry.rglob("*"))
    )


def compile_sourceless(root: Path) -> None:
    """Replace each ``.py`` under ``root`` with a ``.pyc`` beside it (the
    sourceless layout PyInstaller ships); a file that does not compile keeps its
    source, since importing it fails either way."""
    for cache in sorted(root.rglob("__pycache__"), reverse=True):
        shutil.rmtree(cache)
    for source in sorted(root.rglob("*.py")):
        try:
            py_compile.compile(
                str(source),
                cfile=str(source.with_suffix(".pyc")),
                dfile=source.relative_to(root).as_posix(),
                doraise=True,
                invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
            )
        except py_compile.PyCompileError as error:
            print(
                f"kept source that does not compile: {source.relative_to(root)} ({error.msg.strip()})",
                file=sys.stderr,
            )
            continue
        source.unlink()


def layout_site(site: Path, output: Path, keep: set[str]) -> list[str]:
    """Move an installed ``site`` tree into ``output/lib`` and ``output/lib.zip``.

    Returns the import paths its ``.pth`` files declare (as ``lib\\...``). The one
    ``.pth`` import pywin32 needs only adds its DLL directory, so the DLLs are
    copied beside the executable instead, where the loader finds them.
    ``keep`` names packages kept on disk besides ``ALWAYS_ON_DISK``.
    """
    keep = set(keep) | ALWAYS_ON_DISK
    shutil.rmtree(site / "bin", ignore_errors=True)
    extra_paths: list[str] = []
    dll_directories: list[str] = []
    for pth in sorted(site.glob("*.pth")):
        for line in pth.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line == "import pywin32_bootstrap":
                dll_directories.append("pywin32_system32")
            elif line.startswith("import"):
                raise SystemExit(f"{pth.name} runs unsupported startup code: {line}")
            elif (site / line).is_dir():
                extra_paths.append("lib\\" + line.replace("/", "\\"))
        pth.unlink()

    lib = output / "lib"
    lib.mkdir()
    zipped = site.parent / "zipped"
    zipped.mkdir()
    for entry in sorted(site.iterdir()):
        target = lib if stays_on_disk(entry, keep) else zipped
        shutil.move(str(entry), str(target / entry.name))
    compile_sourceless(lib)
    compile_sourceless(zipped)
    with zipfile.ZipFile(output / "lib.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(zipped.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(zipped).as_posix())
    for directory in dll_directories:
        for dll in sorted((lib / directory).glob("*.dll")):
            shutil.copy2(dll, output / dll.name)
    return extra_paths


def assemble(
    output: Path,
    *,
    exe_name: str,
    module: str,
    requirements: list[Path],
    install: list[Path],
    copy_packages: list[Path],
    keep: set[str],
    embed_zip: Path,
) -> None:
    if output.exists():
        shutil.rmtree(output)
    output.mkdir(parents=True)
    with zipfile.ZipFile(embed_zip) as archive:
        archive.extractall(output)
    (output / "python.exe").rename(output / exe_name)
    (output / "pythonw.exe").unlink(missing_ok=True)
    stem = interpreter_dll_stem(output)

    with tempfile.TemporaryDirectory(prefix="c4m-site-") as temporary:
        site = Path(temporary) / "site"
        site.mkdir()
        pip = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-deps",
            "--no-compile",
        ]
        subprocess.run(
            [
                *pip,
                "--only-binary=:all:",
                "--target",
                str(site),
                *(arg for lock in requirements for arg in ("-r", str(lock))),
            ],
            check=True,
        )
        if install:
            subprocess.run([*pip, "--target", str(site), *map(str, install)], check=True)
        for package in copy_packages:
            shutil.copytree(
                package, site / package.name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
            )
        extra_paths = layout_site(site, output, keep | {p.name for p in copy_packages})

    (output / f"{stem}._pth").write_text(
        pth_text(stem, extra_paths), encoding="ascii", newline="\n"
    )
    (output / LAUNCH_DESCRIPTOR).write_text(
        json.dumps(launch_descriptor(module), indent=2) + "\n", encoding="utf-8"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--exe-name", required=True, help="file name for the renamed python.exe")
    parser.add_argument("--module", required=True, help="module run with -m")
    parser.add_argument(
        "--requirements", type=Path, action="append", required=True, help="lock file (repeatable)"
    )
    parser.add_argument(
        "--install", type=Path, action="append", default=[], help="local project to pip install"
    )
    parser.add_argument(
        "--copy-package", type=Path, action="append", default=[], help="package directory to copy"
    )
    parser.add_argument(
        "--keep-on-disk", action="append", default=[], help="top-level package kept out of lib.zip"
    )
    parser.add_argument(
        "--embed-zip", type=Path, help="pre-downloaded embeddable package (still SHA-256 checked)"
    )
    parser.add_argument("--cache", type=Path, default=Path("build/embedded-python"))
    args = parser.parse_args()

    if sys.platform != "win32":
        raise SystemExit(
            "run on Windows, so pip selects Windows wheels and evaluates Windows markers"
        )
    minor = ".".join(EMBED_VERSION.split(".")[:2])
    if f"{sys.version_info.major}.{sys.version_info.minor}" != minor:
        raise SystemExit(f"run with Python {minor} to match the embeddable package")
    if not args.exe_name.endswith(".exe") or "/" in args.exe_name or "\\" in args.exe_name:
        raise SystemExit("--exe-name must be a plain .exe file name")
    assemble(
        args.output,
        exe_name=args.exe_name,
        module=args.module,
        requirements=args.requirements,
        install=args.install,
        copy_packages=args.copy_package,
        keep=set(args.keep_on_disk),
        embed_zip=embeddable_zip(args.embed_zip, args.cache),
    )
    print(
        f"assembled {args.output} ({args.exe_name} -m {args.module}) on embeddable Python {EMBED_VERSION}"
    )


if __name__ == "__main__":
    main()
