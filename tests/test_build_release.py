import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import build_release as br  # noqa: E402


def make_tree(root: Path) -> None:
    for name in br.ROOT_FILES:
        (root / name).write_text("内容 " + name + "\n", encoding="utf-8")
    for directory in br.DIRECTORIES:
        (root / directory).mkdir()
        (root / directory / "a.txt").write_text("x" + directory, encoding="utf-8")


class ArchiveDeterminismTest(unittest.TestCase):
    """skill.zip is checked in and CI rebuilds it on Linux: its bytes must not depend on the OS that built it."""

    def build_as(self, tree: Path, platform: str) -> bytes:
        target = tree / "skill.zip"
        with patch.object(br, "ROOT", tree), patch.object(sys, "platform", platform):
            br.build()
        data = target.read_bytes()
        target.unlink()
        return data

    def test_archive_bytes_do_not_depend_on_the_build_platform(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            make_tree(tree)
            builds = {p: self.build_as(tree, p) for p in ("linux", "win32", "darwin")}
        self.assertEqual(builds["linux"], builds["win32"])
        self.assertEqual(builds["linux"], builds["darwin"])

    def test_every_entry_has_fixed_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            make_tree(tree)
            data = self.build_as(tree, "win32")
            archive = tree / "check.zip"
            archive.write_bytes(data)
            with zipfile.ZipFile(archive) as z:
                infos = z.infolist()
        self.assertTrue(infos)
        for info in infos:
            self.assertEqual(info.create_system, 3, info.filename)               # Unix, whichever OS built it
            self.assertEqual(info.date_time, (2026, 11, 1, 0, 0, 0), info.filename)
            self.assertEqual(info.external_attr >> 16, 0o100644, info.filename)
        self.assertEqual([i.filename for i in infos], sorted(i.filename for i in infos))

    def test_building_twice_gives_identical_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            make_tree(tree)
            self.assertEqual(self.build_as(tree, "linux"), self.build_as(tree, "linux"))


if __name__ == "__main__":
    unittest.main()
