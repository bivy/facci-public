"""What README.md and docs/ promise: their links stay in this folder, and the example's declaration works."""
import re
import shutil
import tempfile
import unittest
from pathlib import Path

import support

jx = support.load_module("job_executor", support.EXECUTOR / "job_executor.py")
import folders  # noqa: E402 - from the folder load_module put on the path


class GuideTest(unittest.TestCase):
    def test_each_link_leads_to_a_file_of_this_folder(self) -> None:
        for page in (support.EXECUTOR / "README.md", *(support.EXECUTOR / "docs").glob("*.md")):
            links = re.findall(r"\]\(([^)#]+)", page.read_text())
            self.assertTrue(links)
            for link in links:
                path = (page.parent / link).resolve()
                self.assertTrue(path.exists() and support.EXECUTOR.resolve() in path.parents, "%s: %s" % (page.name, link))

    def test_the_example_s_declaration_gives_its_job_a_cache(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            copy = Path(folder).resolve() / "fractal"
            shutil.copytree(support.EXECUTOR / "examples/fractal", copy)
            store = jx.Store(Path(folder).resolve() / "store")
            number = store.submit(["./render.py"], cwd=str(copy), priority="checks", env={})
            ready = folders.prepare(store, store.job(number), store.claim(number), {"HOME": folder})
        assert ready is not None
        self.assertEqual(ready.env["RENDER_CACHE"], str(Path(folder).resolve() / "store/cache/render"))
