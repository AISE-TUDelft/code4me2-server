"""Chain test: where every shipped PE file comes from (e2e/chain/provenance.py)."""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

E2E = Path(__file__).resolve().parents[1]
if str(E2E) not in sys.path:
    sys.path.insert(0, str(E2E))

from chain import provenance  # noqa: E402


def pe_bytes(tag: bytes, *, certificate: bytes = b"") -> bytes:
    """A minimal PE32+ image: MZ, e_lfanew, PE signature, optional-header magic, security directory."""
    header = bytearray(0x200)
    header[0:2] = b"MZ"
    struct.pack_into("<I", header, 0x3C, 0x80)
    header[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<H", header, 0x98, 0x20B)
    body = bytes(header) + tag
    if certificate:
        struct.pack_into("<II", header, 0x98 + 112 + 32, len(body), len(certificate))
        body = bytes(header) + tag + certificate
    return body


class PeDetectionTest(unittest.TestCase):
    def test_pe_header_needs_mz_and_the_pe_signature(self):
        self.assertTrue(provenance.is_pe_header(pe_bytes(b"x")))
        self.assertFalse(provenance.is_pe_header(b"MZ" + b"\0" * 100))
        self.assertFalse(provenance.is_pe_header(b"PK\3\4" + b"\0" * 100))
        self.assertFalse(provenance.is_pe_header(b"MZ"))

    def test_pe_signature_beyond_the_first_read_is_found(self):
        data = bytearray(pe_bytes(b"x"))
        struct.pack_into("<I", data, 0x3C, 0x2000)
        data += b"\0" * (0x2000 - len(data)) + b"PE\0\0" + b"\0" * 64
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "far.dll"
            path.write_bytes(bytes(data))
            self.assertTrue(provenance.is_pe_file(path))


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.runtime = self.temp / "runtime"
        self.proxy = self.temp / "proxy"
        (self.runtime / "lib" / "cffi").mkdir(parents=True)
        (self.proxy / "platforms" / "windows-x64").mkdir(parents=True)
        self.launcher = self.runtime / "code4me2-agent.exe"
        self.launcher.write_bytes(pe_bytes(b"launcher", certificate=b"CERT" * 4))
        self.cffi = self.runtime / "lib" / "_cffi_backend.cp313-win_amd64.pyd"
        self.cffi.write_bytes(pe_bytes(b"cffi"))
        self.copy_beside_exe = self.runtime / "pywintypes313.dll"
        self.copy_beside_exe.write_bytes(pe_bytes(b"pywintypes"))
        self.system32 = self.runtime / "lib" / "pywin32_system32" / "pywintypes313.dll"
        self.system32.parent.mkdir(parents=True)
        self.system32.write_bytes(pe_bytes(b"pywintypes"))
        (self.runtime / "notes.txt").write_text("not a PE", encoding="utf-8")
        (self.runtime / "lib" / "fake.pyd").write_bytes(b"MZ" + b"\0" * 200)
        self.core = self.proxy / "platforms" / "windows-x64" / "_pydantic_core.cp313-win_amd64.pyd"
        self.core.write_bytes(pe_bytes(b"pydantic-core"))
        self.wheels = self.temp / "wheels"
        self.wheels.mkdir()
        self.wheel("cffi-2.1.1-cp313-cp313-win_amd64.whl", {"_cffi_backend.cp313-win_amd64.pyd": pe_bytes(b"cffi")})
        self.wheel("pywin32-312-cp313-cp313-win_amd64.whl",
                   {"pywin32_system32/pywintypes313.dll": pe_bytes(b"pywintypes"), "win32/readme.txt": b"text"})
        self.wheel("pydantic_core-2.46.5-cp313-cp313-win_amd64.whl",
                   {"pydantic_core/_pydantic_core.cp313-win_amd64.pyd": pe_bytes(b"pydantic-core")})
        self.roots = [("runtime", self.runtime), ("proxy", self.proxy)]

    def wheel(self, name, members):
        with zipfile.ZipFile(self.wheels / name, "w") as archive:
            for member, data in members.items():
                archive.writestr(member, data)

    def signatures(self, **overrides):
        records = {str(path): "NotSigned" for _, path in provenance.pe_files(self.roots)}
        records[str(self.launcher)] = "Valid"
        records.update(overrides)
        return {provenance.path_key(path): {"path": path, "status": status, "signer": "CN=Python Software Foundation"
                                            if status == "Valid" else None}
                for path, status in records.items() if status is not None}

    def test_only_pe_files_are_listed(self):
        listed = sorted(path.name for _, path in provenance.pe_files(self.roots))
        self.assertEqual(listed, ["_cffi_backend.cp313-win_amd64.pyd", "_pydantic_core.cp313-win_amd64.pyd",
                                  "code4me2-agent.exe", "pywintypes313.dll", "pywintypes313.dll"])

    def test_signed_and_wheel_identical_files_pass(self):
        result = provenance.check(self.roots, self.signatures(), self.wheels)
        self.assertTrue(result["ok"])
        verdicts = {entry["relative"]: (entry["verdict"], entry["wheel"]) for entry in result["files"]}
        self.assertEqual(verdicts["code4me2-agent.exe"], ("launcher", None))
        self.assertEqual(verdicts["lib/_cffi_backend.cp313-win_amd64.pyd"],
                         ("wheel", "cffi-2.1.1-cp313-cp313-win_amd64.whl"))
        self.assertEqual(verdicts["pywintypes313.dll"], ("wheel", "pywin32-312-cp313-cp313-win_amd64.whl"))
        self.assertEqual(verdicts["platforms/windows-x64/_pydantic_core.cp313-win_amd64.pyd"][0], "wheel")
        self.assertEqual(result["counts"], {"launcher": 1, "wheel": 4})
        self.assertEqual({item["wheel"]: item["pe_members"] for item in result["wheels"]}["pywin32-312-cp313-cp313-win_amd64.whl"], 1)

    def test_a_modified_unsigned_file_fails(self):
        self.cffi.write_bytes(pe_bytes(b"cffi") + b"patched")
        result = provenance.check(self.roots, self.signatures(), self.wheels)
        self.assertFalse(result["ok"])
        bad = [entry for entry in result["files"] if entry["verdict"] == provenance.UNMATCHED]
        self.assertEqual([entry["relative"] for entry in bad], ["lib/_cffi_backend.cp313-win_amd64.pyd"])
        self.assertTrue(any(line.startswith("::error::unmatched") for line in provenance.summary_lines(result)))

    def test_a_pe_without_a_signature_record_fails(self):
        result = provenance.check(self.roots, self.signatures(**{str(self.core): None}), self.wheels)
        self.assertFalse(result["ok"])
        self.assertIn(provenance.NO_RECORD, {entry["verdict"] for entry in result["files"]})

    def test_a_bad_signature_is_not_signed(self):
        # HashMismatch (a tampered signed file) must match a wheel like any unsigned file.
        result = provenance.check(self.roots, self.signatures(**{str(self.launcher): "HashMismatch"}), self.wheels)
        self.assertFalse(result["ok"])

    def test_pins_are_distinct_wheel_files_named_for_the_scanner(self):
        result = provenance.check(self.roots, self.signatures(), self.wheels)
        pins = provenance.write_pins(result, self.temp / "pins")
        self.assertEqual(len(pins), 3)  # pywintypes313.dll ships twice with one hash
        names = sorted(path.name for path in (self.temp / "pins").iterdir())
        self.assertIn("pins.json", names)
        self.assertTrue(all(name.endswith((".dll", ".exe", ".json")) for name in names))
        self.assertTrue(any(name.endswith(".pyd.dll") for name in names))
        pywintypes = next(pin for pin in pins if pin["wheel"].startswith("pywin32"))
        self.assertEqual(sorted(pywintypes["shipped"]),
                         ["runtime:lib/pywin32_system32/pywintypes313.dll", "runtime:pywintypes313.dll"])
        self.assertNotIn("code4me2-agent", " ".join(names))  # signed files are never pinned

    def test_signed_archive_files_are_pinned_but_launchers_never(self):
        # libffi-8.dll of python.org 3.13.15: PSF-signed (timestamped, certificate expired 2025-01-15);
        # the Smart App Control template without ISG refused it, so a byte-identical copy is pinned.
        libffi = self.runtime / "libffi-8.dll"
        libffi.write_bytes(pe_bytes(b"libffi", certificate=b"PSF!" * 4))
        records = self.signatures(**{str(libffi): "Valid"})
        result = provenance.check(self.roots, records, self.wheels)
        self.assertEqual(provenance.lookup(result, str(libffi))["verdict"], provenance.SIGNED)  # in no archive
        embeddable = self.temp / "python-3.13.15-embed-amd64.zip"
        with zipfile.ZipFile(embeddable, "w") as archive:
            archive.writestr("libffi-8.dll", libffi.read_bytes())
            archive.writestr("python.exe", self.launcher.read_bytes())  # the launcher is a renamed python.exe
        result = provenance.check(self.roots, records, self.wheels, [embeddable])
        self.assertTrue(result["ok"])
        entry = provenance.lookup(result, str(libffi))
        self.assertEqual((entry["verdict"], entry["wheel"]), (provenance.SIGNED_ARCHIVE, embeddable.name))
        self.assertEqual(provenance.lookup(result, str(self.launcher))["verdict"], provenance.LAUNCHER)
        pins = provenance.write_pins(result, self.temp / "pins")
        self.assertIn(provenance.SIGNED_ARCHIVE, {pin["verdict"] for pin in pins})
        self.assertNotIn(provenance.sha256_file(self.launcher), {pin["sha256"] for pin in pins})

    def test_a_launcher_must_be_validly_signed(self):
        result = provenance.check(self.roots, self.signatures(**{str(self.launcher): "NotSigned"}), self.wheels)
        self.assertEqual(provenance.lookup(result, str(self.launcher))["verdict"], provenance.LAUNCHER_UNSIGNED)
        self.assertFalse(result["ok"])
        # No launcher at all proves nothing either.
        renamed = provenance.check(self.roots, self.signatures(), self.wheels, launchers=("other.exe",))
        self.assertFalse(renamed["ok"])

    def test_the_embeddable_package_must_match_its_pin(self):
        embeddable = self.temp / "python-3.13.15-embed-amd64.zip"
        with zipfile.ZipFile(embeddable, "w") as archive:
            archive.writestr("python313._pth", b"x")
        signatures = self.temp / "s.json"
        signatures.write_text("[]", encoding="utf-8")
        argv = ["check", "--root", f"runtime={self.runtime}", "--signatures", str(signatures), "--wheels",
                str(self.wheels), "--out", str(self.temp / "o.json"), "--embeddable", str(embeddable)]
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(provenance.main(argv + ["--embeddable-sha256", "00" * 32]), 2)
            self.assertEqual(provenance.main(argv), 2)
            self.assertEqual(provenance.main(argv + ["--embeddable-sha256", provenance.sha256_file(embeddable)]), 1)

    def test_a_pinned_copy_of_a_launcher_fails(self):
        # A python.exe shipped under another name would be pinned by hash, and that rule would
        # admit the launcher too: the pinned stage's "trusted by its signature" would be false.
        copy = self.runtime / "python.exe"
        copy.write_bytes(self.launcher.read_bytes())
        embeddable = self.temp / "python-3.13.15-embed-amd64.zip"
        with zipfile.ZipFile(embeddable, "w") as archive:
            archive.writestr("python.exe", self.launcher.read_bytes())
        result = provenance.check(self.roots, self.signatures(**{str(copy): "Valid"}), self.wheels, [embeddable])
        self.assertEqual(provenance.lookup(result, str(copy))["verdict"], provenance.LAUNCHER_COPY)
        self.assertEqual(provenance.lookup(result, str(self.launcher))["verdict"], provenance.LAUNCHER)
        self.assertFalse(result["ok"])
        self.assertTrue(any(line.startswith("::error::launcher-copy") for line in provenance.summary_lines(result)))
        pins = provenance.write_pins(result, self.temp / "pins")
        self.assertNotIn(provenance.sha256_file(self.launcher), {pin["sha256"] for pin in pins})

    def test_each_embeddable_package_needs_its_own_pin(self):
        # A published runtime and this commit's proxy may be assembled from different embeddable packages.
        first, second = self.temp / "python-3.13.15-embed-amd64.zip", self.temp / "python-3.13.16-embed-amd64.zip"
        for path, member in ((first, b"a"), (second, b"b")):
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("python313._pth", member)
        signatures = self.temp / "s.json"
        signatures.write_text(json.dumps([{"path": str(path), "status": "Valid" if path.name.endswith(".exe")
                                           else "NotSigned"} for _, path in provenance.pe_files(self.roots)]),
                              encoding="utf-8")
        argv = ["check", "--root", f"runtime={self.runtime}", "--root", f"proxy={self.proxy}", "--signatures",
                str(signatures), "--wheels", str(self.wheels), "--out", str(self.temp / "o.json"),
                "--embeddable", str(first), "--embeddable-sha256", provenance.sha256_file(first),
                "--embeddable", str(second)]
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(provenance.main(argv), 2)  # one pin for two packages
            self.assertEqual(provenance.main(argv + ["--embeddable-sha256", "00" * 32]), 2)
            self.assertEqual(provenance.main(argv + ["--embeddable-sha256", provenance.sha256_file(second)]), 0)
        document = json.loads((self.temp / "o.json").read_text(encoding="utf-8"))
        self.assertEqual({item["wheel"] for item in document["wheels"]} & {first.name, second.name},
                         {first.name, second.name})

    def test_the_embeddable_pin_is_read_from_the_assembler(self):
        assembler = E2E.parent / "packaging" / "build_embedded_windows.py"
        version, digest = provenance.embed_pin(assembler.read_text(encoding="utf-8"))
        self.assertRegex(version, r"^3\.13\.\d+$")
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(provenance.main(["embed-pin", "--assembler", str(assembler)]), 0)
        self.assertEqual(stdout.getvalue().split(), [version, digest])
        with self.assertRaises(ValueError):
            provenance.embed_pin("EMBED_VERSION = 3")

    def test_lookup_ignores_case_and_separators(self):
        result = provenance.check(self.roots, self.signatures(), self.wheels)
        entry = provenance.lookup(result, str(self.cffi).upper())
        self.assertIsNotNone(entry)
        self.assertEqual(entry["wheel"], "cffi-2.1.1-cp313-cp313-win_amd64.whl")
        self.assertIsNone(provenance.lookup(result, str(self.temp / "other.dll")))
        self.assertIsNone(provenance.lookup(None, str(self.cffi)))

    def test_cli_list_and_check(self):
        listing = self.temp / "out" / "pe-files.txt"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(provenance.main(["list-pe", "--root", f"runtime={self.runtime}", "--root",
                                              f"proxy={self.proxy}", "--out", str(listing)]), 0)
        paths = listing.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(paths), 5)
        signatures = self.temp / "out" / "signatures.json"
        signatures.write_text(json.dumps([{"path": path, "status": "Valid" if path.endswith(".exe") else "NotSigned"}
                                          for path in paths]), encoding="utf-8")
        out = self.temp / "out" / "pe-provenance.json"
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = provenance.main(["check", "--root", f"runtime={self.runtime}", "--root", f"proxy={self.proxy}",
                                    "--signatures", str(signatures), "--wheels", str(self.wheels), "--out", str(out),
                                    "--pin-dir", str(self.temp / "pins")])
        self.assertEqual(code, 0, stdout.getvalue())
        self.assertIn("provenance: OK", stdout.getvalue())
        document = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(len(document["pins"]), 3)

    def test_cli_rejects_missing_wheels_and_bad_roots(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(provenance.main(["list-pe", "--root", "nolabel", "--out", str(self.temp / "x")]), 2)
            empty = self.temp / "empty"
            empty.mkdir()
            signatures = self.temp / "s.json"
            signatures.write_text("[]", encoding="utf-8")
            self.assertEqual(provenance.main(["check", "--root", f"runtime={self.runtime}", "--signatures",
                                              str(signatures), "--wheels", str(empty), "--out",
                                              str(self.temp / "o.json")]), 2)


if __name__ == "__main__":
    unittest.main()
