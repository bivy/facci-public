import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import support

load_reader = support.load_module("load_reader", support.EXECUTOR / "load_reader.py")

VM = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 10.\nPages active:  65536.\nPages wired down: 131072.\n"
      "Pages occupied by compressor: 65536.\n")
PS = "USER PID TT %CPU STAT PRI\nme     1 ??  0.0 S    31T\nme     2 ??  9.0 R    31T\nme     3 ??  9.0 R    31T\nme     4 ??  9.0 R    31T\n"
DISK = "   disk0       disk4\n KB/t tps MB/s KB/t tps MB/s\n 20.0 100 2.0 1.0 1 0.0\n 20.0 40 2.0 1.0 2.6 0.0\n"
ANSWERS = {"vm_stat": VM, "sysctl": "2\n", "ps": PS, "iostat": DISK}


def machine(**changed: str) -> Any:
    def command(args: List[str]) -> str:
        text = {**ANSWERS, **changed}[args[0]]
        if text == "refused":
            raise ValueError("%s refused" % args[0])
        return text
    return command


def shares() -> Dict[str, float]:
    return {"cpu_busy": 15.75, "cpu_sys": 5.25}


def refused() -> Dict[str, float]:
    raise ValueError("cpu refused")


def load() -> Any:
    return (1.5, 1.0, 1.0)


class FiguresTest(unittest.TestCase):
    def test_each_figure_of_one_reading(self) -> None:
        with mock.patch("shutil.disk_usage", return_value=mock.Mock(free=277.04 * 2 ** 30)):
            found = load_reader.figures(machine(), load, cpu=shares)
        self.assertEqual(found, {"cpu_busy": 15.75, "cpu_sys": 5.25, "mem_used_gb": 4.0, "pressure": 2, "load1": 1.5, "runnable": 2,
                                 "disk_xfrs": 43, "disk_free_gb": 277.0})

    def test_what_cannot_be_read_is_null_with_a_warning_and_the_rest_stands(self) -> None:
        for tool, lost in (("cpu", {"cpu_busy", "cpu_sys"}), ("vm_stat", {"mem_used_gb"}), ("sysctl", {"pressure"}),
                           ("ps", {"runnable"}), ("iostat", {"disk_xfrs"})):
            with self.subTest(tool=tool):
                said: List[str] = []
                found = load_reader.figures(machine(**{tool: "refused"}), load, said.append,
                                            refused if tool == "cpu" else shares)
                self.assertEqual({key for key, value in found.items() if value is None}, lost)
                self.assertEqual(said, [tool + " refused"])

    def test_this_mac_answers_every_figure(self) -> None:
        self.assertNotIn(None, load_reader.figures().values())


class CpuShareTest(unittest.TestCase):
    def test_the_figures_are_the_mean_since_the_call_before_over_counters_that_wrap_and_nice_is_busy(self) -> None:
        ticks = iter([[2 ** 32 - 10, 100, 500, 0], [20, 120, 540, 10], [20, 120, 640, 10]])  # user, system, idle, nice
        slept: List[float] = []
        cpu = load_reader.CpuShare(lambda: next(ticks), slept.append)
        self.assertEqual(cpu(), {"cpu_sys": 20.0, "cpu_busy": 60.0})  # the first: a span of its own
        self.assertEqual(cpu(), {"cpu_sys": 0.0, "cpu_busy": 0.0})  # then from the reading before, with no wait
        self.assertEqual(slept, [load_reader.FIRST_SPAN_SECONDS])


class ReaderTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder, self.now, self.disk = Path(folder.name) / "load", 1_800_000_000.0, 0
        self.reader = load_reader.Reader(self.folder, self.read, lambda: self.now)

    def read(self, warn: Any) -> Dict[str, Any]:
        self.disk += 1
        return {**dict.fromkeys(load_reader.KEYS, 1.0), "disk_xfrs": self.disk}

    def lines(self, name: str = "load.jsonl") -> List[Dict[str, Any]]:
        return [json.loads(line) for line in (self.folder / name).read_text().splitlines()]

    def test_the_reader_keeps_one_cpu_share_from_reading_to_reading(self) -> None:
        share = mock.Mock(side_effect=shares)
        with mock.patch.object(load_reader, "CpuShare", return_value=share) as built:
            reader = load_reader.Reader(self.folder)
            with mock.patch("subprocess.run", side_effect=OSError("not in a test")), mock.patch("sys.stderr"):
                reader.write()
                reader.write()
        self.assertEqual((built.call_count, share.call_count), (1, 2))

    def test_the_reading_is_replaced_each_time_and_logged_each_minute(self) -> None:
        for _ in range(9):  # two minutes of ticks
            self.reader.write()
            self.now += 15
        now = json.loads((self.folder / "load-now.json").read_text())
        self.assertEqual((now["at"], now["disk_xfrs"]), ("2027-01-15T08:02:00+00:00", 9))
        self.assertEqual([one["disk_xfrs"] for one in self.lines()], [1, 5, 9])

    def test_the_disk_window_holds_the_last_four_readings_and_starts_again_after_a_gap(self) -> None:
        for _ in range(6):
            sample = self.reader.write()
            self.now += 15
        self.assertEqual(sample["disk_recent"], [[1.0, 3], [1.0, 4], [1.0, 5], [1.0, 6]])
        self.now += 300
        self.assertEqual(self.reader.write()["disk_recent"], [[1.0, 7]])

    def test_a_full_log_moves_aside(self) -> None:
        self.folder.mkdir()
        (self.folder / "load.jsonl").write_text('{"old": 1}\n' + " " * load_reader.LOG_BYTES)
        self.reader.write()
        self.assertEqual(len(self.lines()), 1)
        self.assertIn('"old"', (self.folder / "load.jsonl.1").read_text())

    def test_the_executor_reads_what_is_written(self) -> None:
        import job_executor
        self.reader.write()
        host = job_executor.read_host(self.folder / "load.jsonl")
        self.assertEqual((host.at, host.cpu_busy_pct, host.disk_xfrs), (self.now, 1.0, 1))


if __name__ == "__main__":
    unittest.main()
