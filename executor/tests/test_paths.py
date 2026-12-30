"""The runner folder under either of its names, and the executor's folders in it (paths.py)."""
import tempfile
import unittest
from pathlib import Path

import support

paths = support.load_module("paths", support.EXECUTOR / "paths.py")


class PathsTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()

    def test_a_home_with_neither_name_gets_the_new_one(self) -> None:
        self.assertEqual(paths.runner_folder(self.home), self.home / ".facci/runner")

    def test_the_old_name_alone_is_used(self) -> None:
        (self.home / "actions-runner").mkdir()
        self.assertEqual(paths.runner_folder(self.home), self.home / "actions-runner")

    def test_both_names_joined_by_a_link_give_one_path(self) -> None:
        real = support.link_runner_folder(self.home)
        self.assertEqual(paths.runner_folder(self.home), real)

    def test_a_link_at_the_new_name_gives_the_folder_it_leads_to(self) -> None:
        (self.home / "actions-runner").mkdir()
        (self.home / ".facci").mkdir()
        (self.home / ".facci/runner").symlink_to(self.home / "actions-runner")
        self.assertEqual(paths.runner_folder(self.home), self.home / "actions-runner")

    def test_what_the_executor_writes_is_in_its_own_folder(self) -> None:
        own = self.home / ".facci/runner/executor"
        self.assertEqual((paths.executor_folder(self.home), paths.data_folder(self.home), paths.load_folder(self.home)),
                         (own, own / "data", own / "load"))
