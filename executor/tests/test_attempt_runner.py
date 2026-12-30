"""The attempt runner: one attempt's limit, stop reason, grace and reaping, with real children."""
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import attempt_runner as ar  # noqa: E402

POLL = 0.05


class Recorder:
    """A meter that counts its polls and keeps the rusage it was handed; its figures are that child's CPU seconds."""

    def __init__(self):
        self.polls, self.rusages = 0, []

    def poll(self):
        self.polls += 1

    def reaped(self, rusage):
        self.rusages.append(rusage)
        return {"cpu_seconds": rusage.ru_utime + rusage.ru_stime}


def start(code):
    """A Python child in its own process group, as the supervisor starts a job's command."""
    return subprocess.Popen([sys.executable, "-c", code], start_new_session=True)


class AttemptRunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_child_past_its_limit_gets_sigterm_then_sigkill_after_the_grace(self):
        note = Path(self.tmp.name) / "term.note"
        code = ("import signal, time\n"
                "signal.signal(signal.SIGTERM, lambda *_: open(%r, 'a').write('%%f\\n' %% time.time()))\n"
                "while True: time.sleep(0.01)\n" % str(note))
        meter = Recorder()
        ended = ar.run(start(code), 1.0, lambda: None, 0.5, meter, poll=POLL)
        killed_at = time.time()
        self.assertEqual(ended.by, ar.LIMIT)
        self.assertEqual(ended.code, -9, "the child ignored SIGTERM, so SIGKILL ended it")
        self.assertEqual(ended.exit_code, 137)
        terms = note.read_text().split()
        self.assertEqual(len(terms), 1, "one SIGTERM")
        self.assertGreaterEqual(killed_at - float(terms[0]), 0.5, "SIGKILL comes after the grace")
        self.assertEqual(len(meter.rusages), 1)
        self.assertGreater(meter.polls, 0)

    def test_should_ends_reason_ends_the_attempt(self):
        calls = []

        def should_end():
            calls.append(1)
            return ar.CANCEL if len(calls) >= 3 else None

        ended = ar.run(start("import time; time.sleep(30)"), None, should_end, 5.0, Recorder(), poll=POLL)
        self.assertEqual(ended.by, ar.CANCEL)
        self.assertEqual(ended.code, -15, "the child ended on the SIGTERM")
        self.assertEqual(ended.exit_code, 143)
        self.assertEqual(len(calls), 3)

    def test_a_child_that_exits_before_any_signal_keeps_its_own_exit_code(self):
        meter = Recorder()
        ended = ar.run(start("raise SystemExit(3)"), 30.0, lambda: None, 5.0, meter, poll=POLL)
        self.assertEqual((ended.by, ended.code, ended.exit_code), (ar.EXIT, 3, 3))
        self.assertIsNotNone(meter.rusages[0])

    def test_a_reason_after_the_limit_keeps_the_limit_as_the_end(self):
        began = time.monotonic()
        ended = ar.run(start("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"),
                       0.2, lambda: ar.REQUEUE if time.monotonic() > began + 0.4 else None, 0.6, Recorder(), poll=POLL)
        self.assertEqual((ended.by, ended.code), (ar.LIMIT, -9))

    def test_two_children_beside_each_other_each_count_only_their_own_cpu(self):
        burn = "import time\nend = time.process_time() + 1.0\nwhile time.process_time() < end: pass\n"
        idle = "import time; time.sleep(2.5)"
        meters = {"burn": Recorder(), "idle": Recorder()}
        ends = {}

        def attempt(name, code):
            ends[name] = ar.run(start(code), 30.0, lambda: None, 5.0, meters[name], poll=POLL)

        threads = [threading.Thread(target=attempt, args=item) for item in (("burn", burn), ("idle", idle))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual({name: end.code for name, end in ends.items()}, {"burn": 0, "idle": 0})
        self.assertGreaterEqual(ends["burn"].figures["cpu_seconds"], 0.9)
        self.assertLess(ends["idle"].figures["cpu_seconds"], 0.5, "the burning child's CPU does not leak in")


if __name__ == "__main__":
    unittest.main()
