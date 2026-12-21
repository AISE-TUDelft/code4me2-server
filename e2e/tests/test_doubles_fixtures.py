"""The fixture library refuses anything that does not match its manifest."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from doubles import fixtures


def _write(directory: Path, name: str, data: bytes) -> None:
    (directory / name).parent.mkdir(parents=True, exist_ok=True)
    (directory / name).write_bytes(data)


def _descriptor(identifier: str, **changes: object) -> bytes:
    value = {"id": identifier, "status": 429, "headers": {"Retry-After": "7"}, "body": {"error": {"code": 429}},
             "provenance": {"kind": "constructed", "source": "unit test", "date": "2026-12-19"}}
    value.update(changes)
    return json.dumps({key: item for key, item in value.items() if item is not None}).encode()


class FixtureLibraryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        self.group = self.root / "g"
        self.group.mkdir()

    def manifest(self) -> None:
        fixtures.append_to_manifest("g", self.root)

    def test_loads_json_text_and_file_bodies(self) -> None:
        _write(self.group, "a.json", _descriptor("a"))
        _write(self.group, "b.json", _descriptor("b", body="error code: 1010", status=403))
        _write(self.group, "page.html", b"<html>524</html>")
        _write(self.group, "c.json", _descriptor("c", body=None, body_file="page.html", status=524))
        self.manifest()
        loaded = fixtures.load("g", self.root)
        self.assertEqual({"a", "b", "c"}, set(loaded))
        self.assertEqual({"error": {"code": 429}}, json.loads(loaded["a"].body))
        self.assertEqual("7", loaded["a"].header("retry-after"))
        self.assertEqual(b"error code: 1010", loaded["b"].body)
        self.assertEqual(b"<html>524</html>", loaded["c"].body)
        self.assertEqual(524, fixtures.get("g/c", self.root).status)

    def test_unlisted_changed_and_missing_files_are_refused(self) -> None:
        _write(self.group, "a.json", _descriptor("a"))
        self.assertTrue(any("not listed" in item for item in fixtures.verify("g", self.root)))
        self.manifest()
        self.assertEqual([], fixtures.verify("g", self.root))
        _write(self.group, "a.json", _descriptor("a", status=500))
        self.assertTrue(any("add-only" in item for item in fixtures.verify("g", self.root)))
        with self.assertRaises(fixtures.FixtureError):
            fixtures.load("g", self.root)
        with self.assertRaises(fixtures.FixtureError):
            fixtures.append_to_manifest("g", self.root)
        (self.group / "a.json").unlink()
        self.assertTrue(any("missing" in item for item in fixtures.verify("g", self.root)))

    def test_append_never_rewrites_an_existing_line(self) -> None:
        _write(self.group, "a.json", _descriptor("a"))
        self.manifest()
        before = (self.group / fixtures.MANIFEST).read_text()
        _write(self.group, "b.json", _descriptor("b"))
        self.assertEqual(["b.json"], fixtures.append_to_manifest("g", self.root))
        after = (self.group / fixtures.MANIFEST).read_text()
        self.assertTrue(after.startswith(before))
        self.assertIn(hashlib.sha256((self.group / "b.json").read_bytes()).hexdigest(), after)

    def test_invalid_descriptors_are_named(self) -> None:
        cases = {
            "wrong-id.json": _descriptor("other"),
            "no-kind.json": _descriptor("no-kind", provenance={"kind": "real", "source": "x", "date": "2026-12-19"}),
            "two-bodies.json": _descriptor("two-bodies", body_file="page.html"),
            "escape.json": _descriptor("escape", body=None, body_file="../outside"),
            "status.json": _descriptor("status", status=99),
        }
        for name, data in cases.items():
            _write(self.group, name, data)
        self.manifest()
        problems = "\n".join(fixtures.verify("g", self.root))
        for name in cases:
            self.assertIn(name, problems)

    def test_unknown_reference_and_group_names(self) -> None:
        _write(self.group, "a.json", _descriptor("a"))
        self.manifest()
        with self.assertRaises(fixtures.FixtureError):
            fixtures.get("g/missing", self.root)
        with self.assertRaises(fixtures.FixtureError):
            fixtures.get("no-separator", self.root)
        with self.assertRaises(fixtures.FixtureError):
            fixtures.load("../g", self.root)


class ShippedFixturesTest(unittest.TestCase):
    """The groups in the repository match their manifests and never change."""

    GROUPS = ("provider", "edge")

    def test_groups_match_their_manifests(self) -> None:
        for group in self.GROUPS:
            with self.subTest(group=group):
                self.assertEqual([], fixtures.verify(group))

    def test_committed_fixtures_are_unchanged(self) -> None:
        unknown = []
        for group in self.GROUPS:
            changed = fixtures.changed_since_commit(group)
            if changed is None:
                unknown.append(group)
                continue
            with self.subTest(group=group):
                self.assertEqual([], changed, "fixtures are add-only: add a new id instead of editing one")
        if unknown:
            self.skipTest("no committed manifest to compare with for: " + ", ".join(unknown))


if __name__ == "__main__":
    unittest.main()
