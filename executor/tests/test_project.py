"""The project a folder belongs to (docs/spec.md, Admission)."""
import subprocess
import tempfile
import unittest
from pathlib import Path

import support

project = support.load_module("project", support.EXECUTOR / "project.py")


def git(folder: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   check=True, capture_output=True)


class ProjectTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name).resolve()

    def checkout(self, name: str) -> Path:
        made = self.dir / name
        made.mkdir()
        git(made, "init", "-q")
        git(made, "commit", "-q", "--allow-empty", "-m", "first")
        return made

    def test_a_worktree_has_the_main_checkouts_name_and_its_own_root(self) -> None:
        main = self.checkout("shop-app")
        git(main, "worktree", "add", "-q", str(self.dir / "8671"), "-b", "one")
        (self.dir / "8671/deep").mkdir()
        self.assertEqual(project.of(main), project.Project("shop-app", str(main)))
        self.assertEqual(project.of(self.dir / "8671/deep"), project.Project("shop-app", str(self.dir / "8671")))

    def test_another_checkout_is_another_project(self) -> None:
        self.assertNotEqual(project.of(self.checkout("one")).name, project.of(self.checkout("two")).name)

    def test_a_worktree_of_a_bare_repository_takes_its_name(self) -> None:
        main = self.checkout("main")
        git(self.dir, "clone", "-q", "--bare", str(main), "tools.git")
        git(self.dir / "tools.git", "worktree", "add", "-q", str(self.dir / "copy"), "-b", "two")
        self.assertEqual(project.of(self.dir / "copy").name, "tools")

    def test_no_checkout_has_no_name(self) -> None:
        self.assertEqual(project.of(self.dir), project.Project(None, str(self.dir)))


if __name__ == "__main__":
    unittest.main()
