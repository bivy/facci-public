"""What a class of jobs needed before (docs/spec.md, Admission)."""
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

import support

jx = support.load_module("job_executor", support.EXECUTOR / "job_executor.py")
learned_needs = support.load_module("learned_needs", support.EXECUTOR / "learned_needs.py")
import host_budget  # noqa: E402
import job_needs  # noqa: E402

NOW = 2_000_000.0


class Runs:
    """A store's finished runs, newest first."""

    def __init__(self) -> None:
        self.dir, self.runs = Path("/nowhere/%d" % id(self)), []  # type: ignore[var-annotated]

    def clock(self) -> float:
        return NOW

    def last_finish(self) -> int:
        return len(self.runs)

    def finished_runs(self, since: float, light: bool = False) -> List[Dict[str, Any]]:
        return [r for r in self.runs if r["finished_at"] >= since]

    def add(self, count: int, cores: float, gb: float, seconds: float = 100, state: str = "succeeded",
            key: Optional[str] = None, project: str = "shop", kind: str = "python-tests") -> None:
        for _ in range(count):
            end = NOW - 1000 + len(self.runs)
            self.runs.insert(0, {"type": kind, "resource_key": key, "project": project, "devices": {}, "devices_granted": {},
                                 "state": state, "started_at": end - seconds, "finished_at": end,
                                 "cpu_seconds": cores * seconds, "peak_mem_gb": gb})


def job(key: Optional[str] = None, project: str = "shop", cores: float = 4, gb: float = 12, kind: str = "python-tests") -> Dict[str, Any]:
    return {"id": 1, "type": kind, "resource_key": key, "project": project, "devices": {}, "cores": cores, "mem_gb": gb}


BUDGET = host_budget.Budget(cpu_count=10, cpu_target_pct=80, target_line_gb=49, stop_line_gb=51, resources={})


def need(store: Runs, one: Dict[str, Any]) -> Any:
    return learned_needs.planned(store, [one], BUDGET, NOW)[0].get("need")


class PlannedTest(unittest.TestCase):
    def test_five_runs_of_a_class_are_its_need_whatever_the_caller_declares(self) -> None:
        store = Runs()
        store.add(5, 2.0, 1.5)
        small, large = job(cores=1, gb=0.5), job(cores=8, gb=30)
        self.assertEqual((need(store, small), need(store, large)), ((2.0, 1.5), (2.0, 1.5)))
        self.assertEqual(learned_needs.planned(store, [small], BUDGET, NOW)[0]["declared_need"], (1.0, 0.5))

    def test_admission_counts_the_learned_need_and_not_a_part_of_the_declaration(self) -> None:
        store = Runs()
        store.add(5, 1.2, 0.4)
        for one in (job(cores=1, gb=0.5), job(cores=8, gb=30)):
            self.assertEqual(job_needs.need_of(learned_needs.planned(store, [one], BUDGET, NOW)[0], {}, BUDGET.devices), (1.2, 0.4))

    def test_runs_that_failed_teach_nothing_of_the_need(self) -> None:
        store = Runs()
        store.add(4, 4.0, 9.0, seconds=600, kind="android-build")
        store.add(8, 0.8, 0.2, seconds=4, state="failed", kind="android-build")
        self.assertIsNone(need(store, job(kind="android-build")))
        store.add(1, 4.0, 9.0, seconds=600, kind="android-build")
        self.assertEqual(need(store, job(kind="android-build")), (4.0, 9.0))

    def test_keys_learn_apart(self) -> None:
        store = Runs()
        store.add(5, 4.0, 3.0, key="full")
        store.add(5, 1.0, 0.5, key="200")
        self.assertEqual((need(store, job("full")), need(store, job("200"))), ((4.0, 3.0), (1.0, 0.5)))

    def test_under_five_runs_the_types_figures_count_then_the_declaration(self) -> None:
        store = Runs()
        store.add(4, 2.0, 1.0, project="shop")
        self.assertIsNone(need(store, job()))
        store.add(1, 2.0, 1.0, project="tools")
        self.assertEqual(need(store, job()), (2.0, 1.0))  # the type, over both projects
        self.assertIsNone(need(store, job(kind="android-build")))
        store.add(5, 3.0, 2.0, project="tools")
        self.assertEqual(need(store, job(project="tools")), (3.0, 2.0))

    def test_a_job_that_declares_nothing_or_names_no_type_stays_as_it_is(self) -> None:
        store = Runs()
        store.add(5, 2.0, 1.0)
        nothing, untyped = job(cores=0, gb=0), dict(job(), type=None)
        self.assertEqual(learned_needs.planned(store, [nothing, untyped], BUDGET, NOW), [nothing, untyped])

    def test_the_setting_off_leaves_the_jobs_to_their_declarations(self) -> None:
        budget = host_budget.Budget(cpu_count=10, cpu_target_pct=80, target_line_gb=49, stop_line_gb=51, resources={}, measured_needs=False)
        self.assertIsNone(learned_needs.planned(Runs(), [job()], budget, NOW))


class UsualTest(unittest.TestCase):
    def test_only_runs_that_succeeded_count(self) -> None:
        store = Runs()
        store.add(5, 2.0, 1.0, seconds=100)
        store.add(3, 2.0, 1.0, seconds=5, state="failed")
        store.add(3, 2.0, 1.0, seconds=5, state="cancelled")
        self.assertEqual(learned_needs.usual(store, job()), {"seconds": 100, "runs": 5, "from": "key"})

    def test_a_key_with_few_runs_reads_its_types_time(self) -> None:
        store = Runs()
        store.add(5, 2.0, 1.0, seconds=60, key="full")
        self.assertEqual(learned_needs.usual(store, job("200")), {"seconds": 60, "runs": 5, "from": "type"})
        self.assertIsNone(learned_needs.usual(store, job(kind="android-build")))


class TypesTest(unittest.TestCase):
    def test_the_rows_have_the_samples_shape(self) -> None:
        import json
        store = Runs()
        store.add(2, 2.0, 1.0, seconds=60, key="200")
        store.add(3, 4.0, 3.0, seconds=180, key="full")
        store.add(1, 4.0, 12.0, kind="iphone-build")
        rows = learned_needs.classes(store, NOW)
        sample = json.loads((support.EXECUTOR / "docs/sample/types.json").read_text())["types"][0]
        self.assertEqual([(r["type"], r["title"], r["runs"]) for r in rows],
                         [("python-tests", "Python tests", 5), ("iphone-build", "iPhone build", 1)])
        self.assertEqual(set(rows[0]), set(sample))
        self.assertEqual(set(rows[0]["days"]), set(sample["days"]))
        self.assertEqual(set(rows[0]["days"]["cores"][0]), set(sample["days"]["cores"][0]))
        self.assertEqual(rows[0]["keys"][0], {"resource_key": "full", "runs": 3, "usual_seconds": 180, "memory_gb": 3.0, "cores": 4.0})


    def test_the_type_with_the_most_cpu_time_in_the_last_day_is_first(self) -> None:
        store = Runs()
        store.add(6, 1.0, 0.5, seconds=60)
        store.add(2, 4.0, 6.0, seconds=600, kind="android-build")
        store.add(1, 1.0, 6.0, seconds=60, state="failed", kind="android-build")
        old = dict(store.runs[0], started_at=NOW - 2 * 86400 - 60, finished_at=NOW - 2 * 86400, state="failed")
        store.runs += [old] * 9  # days ago: in the 14 days, not in the last one
        rows = {row["type"]: row for row in learned_needs.classes(store, NOW)}
        self.assertEqual(list(rows), ["android-build", "python-tests"])
        self.assertEqual((rows["android-build"]["runs"], rows["android-build"]["failed"]), (12, 10))
        self.assertEqual(rows["android-build"]["last_day"], {
            "runs": 3, "failed": 1, "cpu_minutes": 81, "seconds": {"median": 600, "high": 600},
            "memory_gb": {"median": 6.0, "high": 6.0}, "cores": {"median": 4.0, "high": 4.0}})

    def test_a_day_with_only_failures_has_no_usual_figures(self) -> None:
        store = Runs()
        store.add(1, 1.0, 1.0, state="failed")
        day = learned_needs.classes(store, NOW)[0]["last_day"]
        self.assertEqual((day["runs"], day["failed"], day["seconds"], day["memory_gb"], day["cores"]), (1, 1, None, None, None))


class StoreTest(unittest.TestCase):
    def test_the_stores_own_records_are_read(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        now = [1000.0]
        store = jx.Store(Path(folder.name) / "store", clock=lambda: now[0])
        for _ in range(5):
            number = store.submit(["true"], priority="checks", type="python-tests", resource_key="full", mem_gb=12, cwd=folder.name)
            with store.transaction() as con:
                con.execute("UPDATE jobs SET state = 'succeeded', started_at = 900, finished_at = 1000, cpu_seconds = 200,"
                            " peak_mem_gb = 1.5 WHERE id = ?", (number,))
        queued = store.submit(["true"], priority="checks", type="python-tests", resource_key="full", mem_gb=2, cwd=folder.name)
        [planned] = learned_needs.planned(store, [store.job(queued)], BUDGET, now[0])
        self.assertEqual((planned["need"], planned["declared_need"]), ((2.0, 1.5), (1.0, 2.0)))


if __name__ == "__main__":
    unittest.main()
