"""executor/ stands alone: its modules load nothing outside the folder but the standard library (docs/spec.md, Parts)."""
import ast
import sys
import unittest
from typing import Iterator, List, Set

import support

STDLIB = set(sys.stdlib_module_names) | {"compression"}  # compression: from Python 3.14, tried and not needed
LOADERS = {"load_module", "import_module", "__import__"}


def names_loaded(source: str) -> Iterator[str]:
    """The top-level name of each import in `source`, deferred ones and those a loader is given by a literal name included."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield "." * node.level + (node.module or "").split(".")[0]
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            if (node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)) in LOADERS:
                yield node.args[0].value.split(".")[0]


def outside(source: str, own: Set[str]) -> List[str]:
    return sorted(set(names_loaded(source)) - own - STDLIB)


class ImportsTest(unittest.TestCase):
    def test_no_module_loads_one_from_outside_the_folder(self) -> None:
        files = [path for path in support.EXECUTOR.rglob("*.py") if "tests" not in path.relative_to(support.EXECUTOR).parts]
        self.assertGreater(len(files), 10)
        for path in files:
            with self.subTest(module=str(path.relative_to(support.EXECUTOR))):
                own = {one.stem for folder in {path.parent, support.EXECUTOR} for one in folder.glob("*.py")}
                self.assertEqual(outside(path.read_text(), own), [])

    def test_each_way_to_load_a_module_is_seen(self) -> None:
        source = ("import json, repo_config\nfrom factory_core import x\nfrom . import near\n"
                  "def later():\n    import dashboard\n    load_module('pack_provider')\n    importlib.import_module('ci_gate.sub')\n")
        self.assertEqual(outside(source, set()), [".", "ci_gate", "dashboard", "factory_core", "pack_provider", "repo_config"])
