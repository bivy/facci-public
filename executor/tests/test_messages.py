"""The text a session reads, against docs/sample/session.txt (docs/spec.md, Messages)."""
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import support

jx = support.load_module("job_executor", support.EXECUTOR / "job_executor.py")
hs = support.load_module("heavy_slots", support.EXECUTOR / "heavy_slots.py")
messages = hs.messages
SAMPLE = (support.EXECUTOR / "docs/sample/session.txt").read_text().splitlines()


def said(start: str) -> str:
    """The sample's line that starts so, without `executor: `."""
    [line] = [line for line in SAMPLE if line.startswith("executor: " + start)]
    return line[len("executor: "):]


class MessagesTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.now = time.mktime((2026, 12, 30, 18, 20, 0, 0, 0, -1))
        self.store = jx.Store(Path(folder.name) / "store", clock=lambda: self.now)

    def job(self, number: int, **change: Any) -> dict:
        """A submitted job recorded as job `number`, with `change` to its columns."""
        made = self.store.submit(["true"], priority="checks", env={}, type=change.pop("type", "android-build"),
                                 resource_key=change.pop("resource_key", "debug"), cores=4, mem_gb=12)
        with self.store.transaction() as con:
            for name, value in list(change.items()) + [("id", number)]:
                con.execute("UPDATE jobs SET %s = ? WHERE id = ?" % name, (value, made))
        return self.store.job(number)

    def ran(self, number: int, seconds: float, state: str = "succeeded", exit_code: int = 0, **change: Any) -> dict:
        return self.job(number, state=state, exit_code=exit_code, queued_at=self.now - seconds - 1,
                        started_at=self.now - seconds, finished_at=self.now, **change)

    def test_a_job_that_starts_at_once_and_wrote_elsewhere(self) -> None:
        for number in range(1, 6):
            self.ran(number, 360)
        job = self.job(812)
        self.assertEqual(messages.queued(self.store, job), [said("job 812 queued")])
        job = self.ran(813, 360)
        job = dict(job, id=812)
        self.assertEqual(messages.started(self.store, job), [said("job 812 started")])
        self.store.add_folder(813, "output", "/Users/x/.facci/runner/executor/out/812")
        self.store.note_folder("/Users/x/.facci/runner/executor/out/812", bytes=1_100_000_000,
                               delete_at=self.now + 86400)
        self.store.add_places(813, ["~/.android"])
        self.assertEqual(messages.ended(self.store, self.store.job(813)),
                         [said("job 812 passed").replace("812", "813"), said("output:"), said("also wrote")])

    def test_a_job_with_no_record_of_folders_or_places_says_only_how_it_ended(self) -> None:
        job = self.ran(808, 540, state="failed", exit_code=1)
        job["log"] = "/Users/x/.facci/runner/executor/data/logs/808/log"
        self.assertEqual(messages.ended(self.store, job), [said("job 808 failed")])

    def test_a_job_that_waits_past_its_limit(self) -> None:
        job = self.job(816, type="iphone-build", wait_kind="memory", wait_reason="memory: 44 GB used, needs 8 GB, target line 49 GB")
        self.assertEqual(messages.waiting(self.store, job, 60, ""),
                         ["job 816 waits, 1st in the queue: memory: 44 GB used, needs 8 GB, target line 49 GB"])
        again = "python3 /Users/x/.facci/runner/executor/code/heavy_slots.py attach 816"
        self.assertEqual(messages.waiting(self.store, job, 100.4, again), [said("job 816 still waits"), said("wait again")])

    def test_a_job_cancelled_in_the_queue_says_why(self) -> None:
        job = self.job(807)
        self.store.cancel(job_id=807, by="the executor: no waiter attached for 900 s")
        self.assertEqual(messages.ended(self.store, self.store.job(807)), [said("job 807 was cancelled")])
        self.assertEqual(messages.started(self.store, job), [])
        self.job(806)
        self.store.cancel(job_id=806, by="person")
        self.assertEqual(messages.ended(self.store, self.store.job(806)), ["job 806 was cancelled by person"])

    def test_low_disk_says_what_is_free_freed_and_held(self) -> None:
        job = self.job(818, wait_kind="disk", wait_reason="disk: 18.2 GB free, held below 25 GB; build jobs start at 35 GB")
        (self.store.dir / jx.DISK_HOLD_FILE).write_text(json.dumps(
            {"free_gb": 18.2, "cleanup": 3, "cleanup_free_gb": 15.1, "cleanup_done": True}))
        rows = json.loads((support.EXECUTOR / "docs/sample/disk.json").read_text())["largest"]
        with mock.patch.object(messages.folders, "holds", lambda store: rows):
            self.assertEqual(messages.waiting(self.store, job, 60, ""), [said("job 818 waits")])
        (self.store.dir / jx.DISK_HOLD_FILE).write_text(json.dumps({"free_gb": 18.2}))
        self.assertEqual(messages.waiting(self.store, job, 60, ""),
                         ["job 818 waits, 1st in the queue: 18.2 GB free, new jobs start at 35 GB"])

    def test_a_type_that_broke_under_the_watcher(self) -> None:
        job = self.ran(819, 60, state="failed", exit_code=1, type="web-tests")
        self.store.add_unwatched("web-tests", "web-tests has a sandbox of its own", job=819)
        self.assertEqual(messages.ended(self.store, job)[-1], said("job 819"))


class RunPrintsTest(unittest.TestCase):
    def test_run_prints_the_lines_on_stderr_and_waits_again_at_the_limit(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        clock = [1000.0]

        def sleep(seconds: float) -> None:
            clock[0] += seconds
            store = jx.Store(Path(folder.name), clock=lambda: clock[0])
            [job] = store.jobs(["queued"])
            store.set_waits({job["id"]: ("memory", "memory: 44 GB used, needs 6 GB, target line 49 GB")}, [job])

        err: list = []
        runner = hs.BuildRun(environ={"FACCI_JOB_STORE": folder.name, "PATH": "/bin"}, out=io.BytesIO(), clock=lambda: clock[0],
                             sleep=sleep, poll=10)
        runner.tell = runner.err = err.append
        self.assertEqual(runner.run(["true"], "interactive", type_name="python-tests"), 75)
        self.assertEqual(err[0], "job 1 queued: python-tests; 4 cores, 6 GB declared")
        self.assertEqual([line for line in err if "waits" in line.split(":")[0]][:1],
                         ["job 1 waits, 1st in the queue: memory: 44 GB used, needs 6 GB, target line 49 GB"])
        self.assertEqual(err[-2], "job 1 still waits after 100 s and keeps its place; nothing failed (exit 75). With no waiter "
                                  "for 15 min it is cancelled")
        self.assertIn("heavy_slots.py attach 1", err[-1])

    def test_a_job_that_ended_between_two_polls_prints_its_output_after_its_start_line(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = jx.Store(Path(folder.name))
        number = store.submit(["true"], priority="checks", env={})
        log = Path(store.job(number)["log"])
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_bytes(b"output\n")
        with store.transaction() as con:
            con.execute("UPDATE jobs SET state = 'succeeded', exit_code = 0, started_at = queued_at, finished_at = queued_at WHERE id = ?", (number,))
        printed: list = []
        runner = hs.BuildRun(environ={}, out=mock.Mock(write=lambda data: printed.append(data.decode().strip())))
        runner.tell = runner.err = printed.append
        self.assertEqual(runner.wait(store, number, 100), 0)
        self.assertEqual(printed, ["job 1 started after 0 s", "output", "job 1 passed in 0 s; exit 0"])


if __name__ == "__main__":
    unittest.main()
