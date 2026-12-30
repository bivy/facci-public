"""The job executor: admission, order, wait reasons, restart and cancel."""
import contextlib
import dataclasses
import importlib.util
import threading
import fcntl
import io
import json
import os
import multiprocessing
import shlex
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import unittest.mock
import urllib.parse
from pathlib import Path
from typing import Any
import support

support.private_facci_root()  # a job's run slot is under the root: each test has its own

HERE = Path(__file__).resolve().parent
RUNNER = HERE.parent
SCRIPT = RUNNER / "job_executor.py"
spec = importlib.util.spec_from_file_location("job_executor", SCRIPT)
jx = importlib.util.module_from_spec(spec)
sys.modules["job_executor"] = jx
spec.loader.exec_module(jx)
import admission  # noqa: E402
import executor_loop  # noqa: E402
import facci_util  # noqa: E402
import host_budget  # noqa: E402
import job_env  # noqa: E402
import job_logs  # noqa: E402
import job_needs  # noqa: E402
import job_sample  # noqa: E402
import job_store  # noqa: E402
import start_order  # noqa: E402
import supervisor  # noqa: E402

def race_one(folder, barrier, results, index):
    """One racing process: wait at the barrier, then submit or read on the shared new store."""
    store = jx.Store(folder)
    barrier.wait()
    try:
        if index % 2:
            store.jobs()
        else:
            store.submit(["true"], priority="checks")
        results.put("ok")
    except Exception as exc:  # noqa: BLE001 - the test reports every failure kind
        results.put("%s: %s" % (type(exc).__name__, exc))


class OnceLockedStore:
    """A store whose `method` raises "database is locked" on its first `times` calls, as a busy store would; `seen`
    keeps each refused call's arguments."""

    def __init__(self, store, method, times=1):
        self.store, self.method, self.times, self.raised, self.seen = store, method, times, [], []

    def __getattr__(self, name):
        real = getattr(self.store, name)
        if name != self.method:
            return real

        def once(*args, **kwargs):
            if len(self.raised) < self.times:
                self.raised.append(name)
                self.seen.append(args)
                raise sqlite3.OperationalError("database is locked")
            return real(*args, **kwargs)
        return once


NOW = 1_800_000_000.0
END_WAIT_SECONDS = 10.0  # StoreCase's bound on ending the processes a test started
KINDS = {"emulator": jx.job_devices.DeviceKind("emulator", cap=2, cores=2, mem_gb=4),
         "simulator": jx.job_devices.DeviceKind("simulator", cap=2, cores=2, mem_gb=8, fallback=True)}
BUDGET = host_budget.Budget(cpu_count=10, cpu_target_pct=80, target_line_gb=49, stop_line_gb=51, resources={"phone": 1}, devices=KINDS)


def job(id, cls="checks", cores=1, mem_gb=1, queued_at=NOW - 60, **more):
    return dict({"id": id, "priority": cls, "cores": cores, "mem_gb": mem_gb, "resources": {}, "after": [],
                 "queued_at": queued_at, "started_at": None}, **more)


def host(cpu=50.0, mem=40.0, pressure=1, at=NOW - 5, load1=None, runnable=None, sys=None, xfrs=None):
    return host_budget.Host(at=at, cpu_busy_pct=cpu, mem_used_gb=mem, pressure=pressure, load1=load1, runnable=runnable,
                   cpu_sys=sys, disk_xfrs=xfrs)


LIVE_DISK = (  # (sys %, disk transfers a second): 60 readings of a real Mac, 4 s apart
    (21.37, 1322), (29.51, 1842), (28.49, 1421), (30.88, 1870), (35.66, 2146), (25.89, 2571), (29.97, 2043),
    (27.43, 3336), (28.42, 2111), (31.31, 3361), (25.41, 1964), (37.83, 1967), (22.69, 1049), (28.82, 1872),
    (24.84, 4504), (24.38, 1595), (25.22, 617), (24.44, 498), (25.97, 1392), (23.51, 1664), (18.74, 863),
    (21.71, 934), (20.58, 522), (24.33, 1482), (26.15, 1971), (21.36, 10794), (19.17, 9635), (30.66, 1777),
    (20.13, 8683), (27.85, 5816), (31.6, 6361), (23.56, 4474), (21.1, 2352), (22.21, 1403), (23.22, 2799),
    (27.76, 1320), (31.49, 4066), (28.6, 1087), (26.96, 4457), (24.39, 6721), (23.69, 7945), (28.19, 1136),
    (16.23, 3966), (23.94, 1177), (14.97, 324), (14.35, 1520), (17.7, 592), (13.39, 1793), (14.8, 687), (13.36, 616),
    (16.76, 2516), (18.9, 575), (21.15, 1513), (29.1, 722), (13.62, 359), (25.7, 1634), (23.16, 1625), (14.41, 478),
    (22.54, 2172), (28.1, 2734),
)


# A running job inside the measurement: it declares cores, so the one-job rule does not start a job.
RUNNING = job(99, cores=1, started_at=NOW - 600)
# A running job that declares nothing: work (the idle rule does not start a job) that leaves the one-job rule open.
QUIET = job(97, cores=0, mem_gb=0, started_at=NOW - 600)


class AdmissionTest(unittest.TestCase):
    """plan(): which queued jobs start now, and the one reason each other queued job waits."""

    def plan(self, queued, running=None, reading=None, states=None, budget=BUDGET):
        # a host with work running unless a test says otherwise: with none, the idle rule starts the head job
        return admission.plan(list(queued), list([RUNNING] if running is None else running), reading if reading is not None else host(), budget, NOW,
                       states or {})

    def test_a_job_that_fits_starts(self):
        self.assertEqual(self.plan([job(1, cores=2, mem_gb=4)]).start, [1])

    def test_a_job_over_the_cpu_target_waits_with_the_limit_and_its_value(self):
        # 10 cores at 80% is a target of 8; 85% busy is 8.5 cores, over it before the job's own cores count.
        result = self.plan([job(1, cores=2)], running=[RUNNING], reading=host(cpu=85))
        self.assertEqual(result.start, [])
        self.assertEqual(result.waits[1], ("cpu", "CPU: 8.5 of 8.0 cores busy, needs 2 (80% of 10)"))
        self.assertEqual(self.plan([job(1, cores=2)], reading=host(cpu=60)).start, [1])  # 6 + 2 = 8, within the target

    def test_a_job_starts_only_when_busy_cores_plus_its_own_fit_under_the_cpu_target(self):
        big = host_budget.Budget(cpu_count=14, cpu_target_pct=80, target_line_gb=49, stop_line_gb=51)  # a target of 11.2 cores
        reading = host(cpu=9.5 / 14 * 100)  # 9.5 busy cores, fresh
        old = [job(9, cores=1, started_at=NOW - 600)]  # running, past its young window: only the reading counts it
        two = self.plan([job(1, cores=2)], running=old, reading=reading, budget=big)
        self.assertEqual(two.start, [])
        self.assertEqual(two.waits[1], ("cpu", "CPU: 9.5 of 11.2 cores busy, needs 2 (80% of 14)"))
        self.assertEqual(self.plan([job(1, cores=1)], running=old, reading=reading, budget=big).start, [1])  # 10.5 fits
        self.assertEqual(self.plan([job(1, cores=1.7)], running=old, reading=reading, budget=big).start, [1])  # the target
        lone = self.plan([job(1, cores=2)], running=[], reading=reading, budget=big)  # nothing running: the one-job rule
        self.assertEqual((lone.start, lone.one_job), ([1], 1))

    def test_a_reading_at_the_target_holds_a_job_that_declares_no_cores(self):
        full = host_budget.Budget(cpu_count=10, cpu_target_pct=100, target_line_gb=49, stop_line_gb=51)
        result = self.plan([job(1, cores=0, mem_gb=2)], running=[RUNNING], reading=host(cpu=100), budget=full)
        self.assertEqual((result.start, result.waits[1][0]), ([], "cpu"))

    def test_a_simulator_boot_holds_no_job_above_a_100_percent_target(self):
        """Seen on a real Mac at a target of 125%: a job's simulators lifted the load average to 146 while 56% of the
        cores were busy, and every start waited on `load average 146.7 of 17.5 cores`. The busy cores are the reading."""
        big = host_budget.Budget(cpu_count=14, cpu_target_pct=125, target_line_gb=49, stop_line_gb=51)  # a target of 17.5 cores
        old = [job(9, cores=1, started_at=NOW - 600)]
        for runnable in (None, 9.0):
            with self.subTest(runnable=runnable):
                reading = host(cpu=56, load1=146.7, runnable=runnable)
                self.assertEqual(self.plan([job(1, cores=1.23)], running=old, reading=reading, budget=big).start, [1])
                self.assertFalse(host_budget.reading_full(reading, big, NOW))

    def test_above_100_percent_a_job_counts_its_need_up_to_the_share_while_cores_are_free(self):
        big = host_budget.Budget(cpu_count=14, cpu_target_pct=125, target_line_gb=49, stop_line_gb=51)
        old = [job(9, cores=1, started_at=NOW - 600)]
        self.assertEqual(self.plan([job(1, cores=4.5)], running=old, reading=host(cpu=90, runnable=13), budget=big).start, [1],
                         "12.6 busy cores and 4.5 counted: 17.1 of 17.5")
        held = self.plan([job(1, cores=4.5)], running=old, reading=host(cpu=94, runnable=13), budget=big)
        self.assertEqual(held.waits[1], ("cpu", "CPU: 13.2 of 17.5 cores busy, needs 4.5 (125% of 14)"))

    def test_with_every_core_busy_runnable_work_beyond_the_target_holds_jobs(self):
        self.assertEqual(host_budget.SATURATED_PCT, 95)
        big = host_budget.Budget(cpu_count=14, cpu_target_pct=125, target_line_gb=49, stop_line_gb=51)
        old = [job(9, cores=1, started_at=NOW - 600)]
        held = self.plan([job(1, cores=1)], running=old, reading=host(cpu=99, load1=60, runnable=50), budget=big)
        self.assertEqual(held.waits[1], ("cpu", "CPU: 50.0 runnable threads of 17.5 cores, needs 1 (125% of 14)"))
        self.assertTrue(host_budget.reading_full(host(cpu=99, runnable=50), big, NOW))
        self.assertEqual(self.plan([job(1, cores=1)], running=old, reading=host(cpu=99, runnable=16), budget=big).start, [1],
                         "14 busy cores and 16 runnable threads: 16 and 1 is within 17.5")
        self.assertEqual(self.plan([job(1, cores=1)], running=old, reading=host(cpu=94, runnable=50), budget=big).start, [1],
                         "under 95% busy the cores are not all taken, and the runnable count is not read")
        held = self.plan([job(1, cores=1)], running=old, reading=host(cpu=99), budget=big)
        self.assertEqual(held.waits[1], ("cpu", "CPU: 13.9 of 14 cores busy and no runnable count, so no more than the cores,"
                                                " needs 1 (125% of 14)"), "no runnable count on a busy host: the 100% rule")
        self.assertTrue(host_budget.reading_full(host(cpu=100), big, NOW))
        self.assertFalse(host_budget.reading_full(host(cpu=99), big, NOW))
        self.assertEqual(self.plan([job(1, cores=0.1)], running=old, reading=host(cpu=99), budget=big).start, [1],
                         "13.86 busy and 0.1 counted fit in the 14 cores")
        self.assertEqual(self.plan([job(1, cores=3)], running=old, reading=host(cpu=90), budget=big).start, [1],
                         "under 95% busy a missing count changes nothing: 12.6 and 3 within 17.5")

    def test_the_busy_cores_hold_at_a_target_of_100_percent_or_below(self):
        old = [job(9, cores=1, started_at=NOW - 600)]
        for pct in (95, 100):
            budget = host_budget.Budget(cpu_count=14, cpu_target_pct=pct, target_line_gb=49, stop_line_gb=51)
            with self.subTest(pct=pct):
                self.assertEqual(self.plan([job(1, cores=1)], running=old, reading=host(cpu=50, load1=42), budget=budget).start, [1])
                self.assertFalse(host_budget.reading_full(host(cpu=50, load1=42), budget, NOW))
                busy = self.plan([job(1, cores=1)], running=old, reading=host(cpu=100, load1=42), budget=budget)
                self.assertEqual(busy.waits[1][0], "cpu")
                self.assertIn("14.0 of", busy.waits[1][1])
                self.assertIn("cores busy", busy.waits[1][1], "the busy reading holds it, and says so")

    def test_the_one_job_rule_still_starts_a_job_the_runnable_reading_holds(self):
        big = host_budget.Budget(cpu_count=14, cpu_target_pct=110, target_line_gb=49, stop_line_gb=51)
        reading = host(cpu=100, runnable=42)
        started = self.plan([job(1, cores=1)], running=[], reading=reading, budget=big)
        self.assertEqual((started.start, started.one_job), ([1], 1))
        held = admission.plan([job(1, cores=1)], [QUIET], reading, big, NOW, {}, spent=admission.READING_STARTS)
        self.assertEqual(held.start, [])
        self.assertIn("started in the last minute", held.waits[1][1])

    def test_the_disk_line_is_8000_transfers_a_second_a_trial(self):
        self.assertEqual(host_budget.DISK_BOUND_XFRS, 8000)
        for xfrs, bound in ((8000, True), (7999, False), (5000, False), (None, False)):
            with self.subTest(xfrs=xfrs):
                self.assertIs(host_budget.disk_bound(host(cpu=99, sys=5, xfrs=xfrs)), bound)

    def test_a_disk_bound_host_reads_its_busy_cores_not_its_runnable_threads_and_its_wait_says_disk(self):
        """Seen on a real Mac: 81% busy, 297 runnable threads and about 5,900 disk transfers a second; most R threads were
        not waiting for a core. Disk-bound is DISK_BOUND_XFRS transfers a second, the mean of the sampler's last readings.
        The kernel share is no test: on 60 live readings it was 20% or more on 47."""
        big = host_budget.Budget(cpu_count=14, cpu_target_pct=100, target_line_gb=49, stop_line_gb=51, disk_bound_xfrs=3000)
        for xfrs, bound in ((3000, True), (2999, False), (None, False)):
            with self.subTest(xfrs=xfrs):
                self.assertIs(host_budget.disk_bound(host(cpu=99, sys=5, xfrs=xfrs), big.disk_bound_xfrs), bound)
        old = [job(9, cores=1, started_at=NOW - 600)]
        reading = host(cpu=99, runnable=297, sys=24, xfrs=5900)
        self.assertEqual(host_budget.cpu_reading(reading, big, NOW), (99 * 14 / 100, "disk"))
        held = self.plan([job(1, cores=1)], running=old, reading=reading, budget=big)
        self.assertEqual(held.waits[1], ("cpu", "Disk: 13.9 of 14.0 cores counted, 13.9 busy, 5900 disk transfers a second (line 3000), so more "
                                                "cores or a higher CPU target would not help; needs 1 (100% of 14)"))
        self.assertEqual(host_budget.cpu_reading(host(cpu=99, runnable=297), big, NOW)[1], "runnable", "no disk figures: as before")
        over = host_budget.Budget(cpu_count=14, cpu_target_pct=125, target_line_gb=49, stop_line_gb=51, disk_bound_xfrs=3000)
        self.assertEqual(host_budget.cpu_reading(reading, over, NOW), (99 * 14 / 100 + 3.5, "disk"), "the cores plus the target's share above them")
        self.assertEqual(host_budget.cpu_reading(host(cpu=99, runnable=16), over, NOW), (16, "runnable"), "runnable 16 is below 17.5: the paths differ")
        self.assertEqual(self.plan([job(1, cores=1)], running=old, reading=reading, budget=over).start, [],
                         "a disk-bound host with every core busy admits no more than the cores, as with no runnable count")

    def test_the_disk_line_is_the_budget_setting_disk_bound_xfrs_8000_by_default(self):
        """With no field a host at 5,000 transfers a second is not disk-bound (on main, at 3,000, it was); the field at 3,000
        restores that; a value that is not a positive number keeps 8,000; the wait text prints the line in use."""
        with tempfile.TemporaryDirectory() as tmp:
            store = jx.Store(Path(tmp))
            reading = host(cpu=99, runnable=297, sys=24, xfrs=5000)
            self.assertEqual(store.budget().disk_bound_xfrs, 8000, "no budget.json")
            (Path(tmp) / "budget.json").write_text(json.dumps({"cpu_target_pct": 100}))
            self.assertEqual(store.budget().disk_bound_xfrs, 8000, "no field")
            self.assertIsNot(host_budget.cpu_reading(reading, store.budget(), NOW)[1], "disk")
            self.assertIs(host_budget.disk_bound(host(cpu=99, xfrs=7999), store.budget().disk_bound_xfrs), False)
            self.assertIs(host_budget.disk_bound(host(cpu=99, xfrs=8000), store.budget().disk_bound_xfrs), True)
            (Path(tmp) / "budget.json").write_text(json.dumps({"cpu_count": 14, "cpu_target_pct": 100, "disk_bound_xfrs": 3000}))
            budget = store.budget()
            self.assertEqual(budget.disk_bound_xfrs, 3000)
            self.assertEqual(host_budget.cpu_reading(reading, budget, NOW)[1], "disk")
            held = self.plan([job(1, cores=1)], running=[job(9, cores=1, started_at=NOW - 600)], reading=reading, budget=budget)
            self.assertIn("5000 disk transfers a second (line 3000)", held.waits[1][1], "the wait text prints the line in use")
            for bad in (0, -5, "3000", None, True, [3000]):
                with self.subTest(bad=bad):
                    (Path(tmp) / "budget.json").write_text(json.dumps({"disk_bound_xfrs": bad}))
                    self.assertEqual(store.budget().disk_bound_xfrs, 8000)

    def test_the_budget_change_sets_the_disk_line_from_1000_to_50000(self):
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(job_store, "host_memory_gb", return_value=64.0):  # not the machine running the test
            store = jx.Store(Path(tmp))
            self.assertEqual(store.set_budget({"disk_bound_xfrs": 3000}), {"disk_bound_xfrs": [8000, 3000]})
            self.assertEqual(store.budget().disk_bound_xfrs, 3000)
            self.assertEqual(store.set_budget({"disk_bound_xfrs": 50000}), {"disk_bound_xfrs": [3000, 50000]})
            for bad in (999, 50001, "8000", True):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    store.set_budget({"disk_bound_xfrs": bad})
            self.assertEqual(store.budget().disk_bound_xfrs, 50000, "a refused change writes nothing")

    def test_an_unsaturated_disk_bound_host_held_by_a_young_job_names_the_young_cores_and_does_not_say_it_would_not_help(self):
        big = host_budget.Budget(cpu_count=10, cpu_target_pct=100, target_line_gb=49, stop_line_gb=51, disk_bound_xfrs=3000)
        young = job(8, cores=3, started_at=NOW - 2)  # started after the sample: the measurement does not hold it yet
        held = self.plan([job(1, cores=2)], running=[RUNNING, young], reading=host(cpu=60, sys=30, xfrs=5000), budget=big)
        self.assertEqual(held.waits[1], ("cpu", "Disk: 9.0 of 10.0 cores counted, 6.0 busy, 5000 disk transfers a second (line 3000), and 3.0 "
                                                "cores of jobs just started; needs 2 (100% of 10)"))

    def test_the_disk_figures_are_the_mean_of_the_samplers_last_readings_so_one_second_does_not_flip_the_host(self):
        def at(series):
            return host_budget.host_of({"at": jx.iso(NOW), "cpu_busy": 99, "cpu_sys": series[-1][0], "disk_xfrs": series[-1][1],
                               "disk_recent": [list(pair) for pair in series]})
        alternating = [(25, 5000), (25, 500)] * 4  # 2750 a second on average
        raw = [host_budget.disk_bound(at(alternating[i:i + 1]), 3000) for i in range(8)]
        smooth = [host_budget.disk_bound(at(alternating[max(0, i - 3):i + 1]), 3000) for i in range(8)]
        self.assertEqual(raw, [True, False] * 4, "one reading alone flips every time")
        self.assertEqual(smooth[3:], [False] * 5, "the window of four does not")
        alternating = alternating[:4]
        self.assertEqual(at(alternating).disk_xfrs, 2750)
        self.assertIs(host_budget.disk_bound(at([(25, 4000), (25, 2500)] * 2), 3000), True, "a steady 3250 stays disk-bound, whatever the order")
        raw = [xfrs >= 3000 for _, xfrs in LIVE_DISK]
        smooth = [host_budget.disk_bound(at(LIVE_DISK[max(0, i - 3):i + 1]), 3000) for i in range(len(LIVE_DISK))]
        count = lambda series: sum(a != b for a, b in zip(series, series[1:]))
        self.assertEqual((sum(raw), count(raw), count(smooth)), (14, 16, 4), "60 real readings: 16 flips down to 4")

    def test_a_host_reading_parses_the_load_now_figures_and_a_malformed_window_falls_back_to_the_current_ones(self):
        data = {"at": jx.iso(NOW), "cpu_busy": 99, "load1": 5, "cpu_sys": 22.5, "disk_xfrs": 3100, "disk_recent": [[20, 2000], [25, 4000]]}
        parsed = host_budget.host_of(data)
        self.assertEqual((parsed.cpu_sys, parsed.disk_xfrs), (22.5, 3000.0))
        for bad in ("x", [[1]], [["a", 2]], [[True, 2]]):
            with self.subTest(bad=bad):
                parsed = host_budget.host_of(dict(data, disk_recent=bad))
                self.assertEqual((parsed.cpu_sys, parsed.disk_xfrs), (22.5, 3100))
        self.assertEqual(host_budget.host_of({"at": jx.iso(NOW), "cpu_busy": 99}).disk_xfrs, None)

    def test_a_reading_is_full_when_the_runnable_threads_of_a_busy_host_reach_the_target(self):
        big = host_budget.Budget(cpu_count=14, cpu_target_pct=110, target_line_gb=49, stop_line_gb=51)
        self.assertTrue(host_budget.reading_full(host(cpu=96, runnable=15.4), big, NOW))
        self.assertFalse(host_budget.reading_full(host(cpu=96, runnable=15.3), big, NOW))
        self.assertFalse(host_budget.reading_full(host(cpu=50, load1=15.4, runnable=30), big, NOW))

    def test_the_cpu_need_includes_the_cores_of_the_devices_the_job_is_granted(self):
        budget = host_budget.Budget(cpu_count=14, cpu_target_pct=80, target_line_gb=49, stop_line_gb=51,
                           devices={"emulator": jx.job_devices.DeviceKind("emulator", cap=2, cores=2, mem_gb=1)})
        reading = host(cpu=9.5 / 14 * 100)
        old = [job(9, cores=1, started_at=NOW - 600)]
        with_device = self.plan([job(1, cores=1, devices={"emulator": 1})], running=old, reading=reading, budget=budget)
        self.assertEqual(with_device.start, [])
        self.assertEqual(with_device.waits[1], ("cpu", "CPU: 9.5 of 11.2 cores busy, needs 3 (80% of 14)"))

    def test_a_job_needing_more_cores_than_the_target_starts_when_nothing_else_holds_the_cpu(self):
        reading = host(cpu=20)  # 2 busy cores of a target of 8, no job running
        self.assertEqual(self.plan([job(1, cores=14)], running=[], reading=reading).start, [1])
        self.assertEqual(self.plan([job(1, cores=14)], running=[], reading=reading).one_job, 1)
        held = self.plan([job(1, cores=14)], running=[RUNNING], reading=reading)  # a running job holds the CPU
        self.assertEqual(held.start, [])
        self.assertEqual(held.waits[1][0], "cpu")

    def test_a_job_that_declares_no_cores_memory_or_device_starts_without_the_cpu_test(self):
        held = job(1, cls="landing", cores=4, mem_gb=60)  # never fits: it holds back no one
        busy = job(2, cls="landing", cores=2)  # does not fit the CPU: it holds back the lower classes
        for reading in (host(cpu=100, mem=50), host(cpu=100, mem=40, pressure=2)):
            with self.subTest(reading=reading):
                result = self.plan([held, busy, job(3, cls="checks", cores=0, mem_gb=0)], running=[RUNNING],
                                   reading=reading)
                self.assertEqual(result.start, [3])
        # With no sample a `checks` job with needs waits for one; this one does not.
        self.assertEqual(self.plan([job(3, cls="checks", cores=0, mem_gb=0)], reading=jx.NO_HOST).start, [3])
        critical = self.plan([job(3, cores=0, mem_gb=0)], reading=host(cpu=10, pressure=4))
        self.assertEqual(critical.waits[3][0], "memory")  # at the critical step nothing starts
        above = self.plan([job(3, cores=0, mem_gb=0)], reading=host(cpu=10, mem=51.5))
        self.assertIn("stop line", above.waits[3][1])  # above the stop line nothing starts
        self.assertEqual(self.plan([job(3, cores=0, mem_gb=0, after=[7])], states={7: "running"}).waits[3][0],
                         "dependency")
        self.assertEqual(self.plan([job(3, cores=0, mem_gb=0, resources={"phone": 1})],
                                   running=[job(4, resources={"phone": 1}, started_at=NOW - 60)]).waits[3][0], "resource")
        self.assertEqual(self.plan([job(3, cores=0, mem_gb=1)], running=[RUNNING], reading=host(cpu=100)).waits[3][0],
                         "cpu")
        # A job that wants a device takes the device's budget, so it is not a zero-needs job.
        self.assertNotIn(3, self.plan([job(3, cores=0, mem_gb=0, devices={"emulator": 1})], running=[RUNNING],
                                      reading=host(cpu=100)).start)

    def test_a_just_started_job_counts_its_declared_cores_until_the_measurement_shows_it(self):
        young = job(9, cores=3, started_at=NOW - 2)  # after the sample at NOW - 5
        old = job(8, cores=3, started_at=NOW - 600)  # already inside the measured 50%
        result = self.plan([job(1, cores=1)], running=[young, old], reading=host(cpu=50))
        # 5 measured + 3 young = 8, not under 8; the old job's cores are not counted twice.
        self.assertEqual(result.waits[1][0], "cpu")
        self.assertIn("8.0 of 8.0 cores busy", result.waits[1][1])
        self.assertEqual(self.plan([job(1, cores=1)], running=[old], reading=host(cpu=50)).start, [1])

    def test_new_work_waits_at_the_target_line_and_finishing_work_goes_to_the_stop_line(self):
        reading = host(mem=46)
        new = self.plan([job(1, cls="checks", mem_gb=4)], reading=reading)
        self.assertEqual(new.waits[1][0], "memory")
        self.assertIn("46.0 GB used", new.waits[1][1])
        self.assertIn("target line 49 GB", new.waits[1][1])
        for cls in ("landing", "child"):
            with self.subTest(priority=cls):
                self.assertEqual(self.plan([job(1, cls=cls, mem_gb=4)], reading=reading).start, [1])
        for cls in ("worker", "maintenance"):
            with self.subTest(priority=cls):
                self.assertEqual(self.plan([job(1, cls=cls, mem_gb=4)], reading=reading).waits[1][0], "memory")

    def test_above_the_stop_line_nothing_starts(self):
        result = self.plan([job(1, cls="landing", cores=0, mem_gb=0)], reading=host(mem=51.5))
        self.assertEqual(result.start, [])
        self.assertIn("stop line 51 GB", result.waits[1][1])

    def test_one_whole_suite_runs_at_a_time_and_the_observed_overload_mix_stays_under_the_target(self):
        # A mix that overloaded a Mac: a whole suite, two small suites and three test jobs at once, 18 declared
        # cores on a target of 14. Whole suites hold `whole-suite` (count 1); small ones declare their measured 1.5.
        big = host_budget.Budget(cpu_count=14, cpu_target_pct=100, target_line_gb=49, stop_line_gb=51)
        self.assertEqual(big.count("whole-suite"), 1)
        mix = [job(1, cores=4, mem_gb=6, resources={"whole-suite": 1}), job(2, cores=4, mem_gb=6, resources={"whole-suite": 1}),
               job(3, cores=1.5), job(4, cores=1.5), job(5, cores=4), job(6, cores=4), job(7, cores=4)]
        result = self.plan(mix, running=[], reading=host(cpu=0), budget=big)
        self.assertEqual(sum(1 for n in result.start if n in (1, 2)), 1)
        self.assertLessEqual(sum(next(j for j in mix if j["id"] == n)["cores"] for n in result.start), 14)
        self.assertEqual(result.waits[2][0], "resource")
        self.assertIn("whole-suite", result.waits[2][1])

    def test_a_named_resource_is_held_up_to_its_count(self):
        holder = job(9, resources={"phone": 1}, started_at=NOW - 600)
        result = self.plan([job(1, resources={"phone": 1})], running=[holder])
        self.assertEqual(result.waits[1], ("resource", "resource phone: 1 of 1 held"))
        both = self.plan([job(1, resources={"phone": 1}, queued_at=NOW - 70), job(2, resources={"phone": 1})])
        self.assertEqual(both.start, [1])
        self.assertEqual(both.waits[2][0], "resource")

    def test_a_job_waits_until_every_job_it_comes_after_has_succeeded(self):
        result = self.plan([job(2, after=[1])], states={1: "running"})
        self.assertEqual(result.waits[2], ("dependency", "dependency: after job 1, which is running"))
        failed = self.plan([job(2, after=[1])], states={1: "failed"})
        self.assertEqual(failed.waits[2], ("dependency", "dependency: after job 1, which is failed"))
        self.assertEqual(self.plan([job(2, after=[1])], states={1: "succeeded"}).start, [2])

    def test_jobs_of_one_place_start_oldest_first_whatever_their_class(self):
        queued = [job(1, cls="maintenance", queued_at=NOW - 900), job(2, cls="worker", queued_at=NOW - 800),
                  job(3, cls="checks", queued_at=NOW - 30), job(4, cls="checks", queued_at=NOW - 700),
                  job(5, cls="child", queued_at=NOW - 10), job(6, cls="worker", queued_at=NOW - 5),
                  job(7, cls="checks", queued_at=NOW - 1)]
        self.assertEqual(self.plan(queued, reading=host(cpu=0, mem=0)).start, [1, 2, 4, 3, 5, 6, 7])

    def test_the_start_order_is_the_place_then_the_raised_mark_then_the_age(self):
        session = {"kind": "interactive"}
        queued = [job(1, meta=session, queued_at=NOW - 900), job(2, meta=session, queued_at=NOW - 800, raised=True),
                  job(3, cls="maintenance", queued_at=NOW - 700), job(4, cls="checks", queued_at=NOW - 600, raised=True),
                  job(5, cls="worker", queued_at=NOW - 500, raised=True), job(6, cls="landing", queued_at=NOW - 5),
                  job(7, meta=dict(session, service=True), queued_at=NOW - 400),
                  job(8, meta=dict(session, unattended=True), queued_at=NOW - 300)]
        self.assertEqual([start_order.place(j) for j in queued], [3, 3, 2, 2, 2, 1, 2, 2])
        self.assertEqual(self.plan(queued, reading=host(cpu=0, mem=0)).start, [6, 4, 5, 3, 7, 8, 2, 1])

    def test_a_ticket_and_the_caller_s_own_labels_change_no_place(self):
        plain = [job(1, queued_at=NOW - 60), job(2, queued_at=NOW - 50), job(3, queued_at=NOW - 40, meta={"kind": "interactive"})]
        labelled = [dict(plain[0], ticket="o/r#9"), dict(plain[1], ticket="o/r#1", meta={"graph": "gate", "branch": "ticket/1-x"}),
                    dict(plain[2], ticket="o/r#1")]
        self.assertEqual([start_order.order_key(j) for j in labelled], [start_order.order_key(j) for j in plain])

    def test_a_raised_job_that_does_not_fit_holds_back_normal_jobs_of_every_class_with_its_reason(self):
        big = job(1, cls="worker", mem_gb=6, raised=True, queued_at=NOW - 30)
        normal = [job(2, cls="landing", mem_gb=1), job(3, cls="child", mem_gb=1), job(4, cls="checks", mem_gb=1)]
        result = self.plan([big] + normal, reading=host(mem=46))  # worker line 49: 46 + 6 is over, 46 + 1 would fit
        self.assertEqual(result.start, [2, 3], "stop-line jobs fit and are not held by a target-line raised job")
        self.assertEqual(result.waits[1][0], "memory")
        self.assertEqual(result.waits[4][0], "memory")
        self.assertTrue(result.waits[4][1].endswith("; held for raised job 1 ahead"), result.waits[4])
        # a raised job behind it keeps the plain wording
        free = self.plan([big, job(6, cls="checks", mem_gb=1, raised=True)], reading=host(mem=46))
        self.assertEqual(free.start, [6])
        self.assertTrue(free.waits[1][1].startswith("memory:"))

    def test_a_raised_job_on_the_target_line_never_holds_back_a_normal_stop_line_job(self):
        # 47 GB used, a raised maintenance job needing 3 GB (target line 49) waits; a normal child of a
        # running job (stop line 51) fits and must start, or a worker waiting on its child deadlocks the queue.
        raised = job(1, cls="maintenance", mem_gb=3, raised=True, queued_at=NOW - 30)
        child, landing, checks = job(2, cls="child", mem_gb=1), job(3, cls="landing", mem_gb=1), job(4, cls="checks", mem_gb=1)
        result = self.plan([raised, child, landing, checks], reading=host(mem=47))
        self.assertEqual(result.start, [3, 2])  # the `landing` job is place 1; the child is spared
        self.assertTrue(result.waits[4][1].endswith("held for raised job 1 ahead"), result.waits[4])

    def test_an_older_target_line_job_waiting_on_memory_never_holds_back_a_younger_child(self):
        # Older new work is ahead of a younger child of a running job; the child (stop line 51) must
        # start so started work finishes, and the younger new work stays held
        older = job(1, cls="checks", mem_gb=3, queued_at=NOW - 30)  # 47 + 3 is over the target line 49
        child = job(2, cls="child", mem_gb=1, parent=50, queued_at=NOW - 20)
        landing_child = job(3, cls="landing", mem_gb=1, parent=51, queued_at=NOW - 15)
        new_work = job(4, cls="checks", mem_gb=1, queued_at=NOW - 10)
        result = self.plan([older, child, landing_child, new_work], reading=host(mem=47))
        self.assertEqual(result.start, [3, 2], "a `landing` job is place 1")
        self.assertEqual(result.waits[1][0], "memory")
        self.assertTrue(result.waits[4][1].endswith("held for job 1 ahead"), result.waits[4])

    def test_spared_stop_line_jobs_keep_their_own_order_while_a_raised_target_line_job_waits(self):
        raised = job(1, cls="maintenance", mem_gb=3, raised=True, queued_at=NOW - 30)
        big = job(2, cls="child", mem_gb=5, queued_at=NOW - 20)  # 47 + 5 is over the stop line 51
        small = job(3, cls="child", mem_gb=1, queued_at=NOW - 10)
        result = self.plan([raised, big, small], reading=host(mem=47))
        self.assertEqual(result.start, [])
        self.assertTrue(result.waits[3][1].endswith("held for job 2 ahead"), result.waits[3])
        # among them no smaller job passes a larger one, young or aged
        later = job(3, cls="child", mem_gb=1, queued_at=NOW - 10)
        for queued in (NOW - 700, NOW - 20):
            result = self.plan([raised, job(2, cls="child", mem_gb=5, queued_at=queued), later], reading=host(mem=47))
            self.assertEqual(result.start, [])
            self.assertTrue(result.waits[3][1].endswith("held for job 2 ahead"), result.waits[3])

    def test_a_raised_stop_line_job_that_does_not_fit_still_holds_back_a_normal_child(self):
        raised = job(1, cls="landing", mem_gb=6, raised=True, queued_at=NOW - 30)
        result = self.plan([raised, job(2, cls="child", mem_gb=1), job(3, cls="checks", mem_gb=1)], reading=host(mem=46))
        self.assertEqual(result.start, [])
        for number in (2, 3):
            self.assertTrue(result.waits[number][1].endswith("held for raised job 1 ahead"), result.waits[number])

    def test_a_raised_job_keeps_its_class_memory_line_and_obeys_the_budget(self):
        waiting = self.plan([job(1, cls="worker", mem_gb=4, raised=True)], reading=host(mem=46))
        self.assertIn("target line 49 GB", waiting.waits[1][1])
        busy = self.plan([job(1, cls="worker", raised=True)], running=[RUNNING], reading=host(cpu=85))
        self.assertEqual(busy.waits[1][0], "cpu")

    def test_a_job_that_does_not_fit_holds_back_every_lower_class(self):
        big = job(1, cls="landing", mem_gb=6)
        small = job(2, cls="checks", mem_gb=1)
        result = self.plan([big, small], reading=host(mem=46))  # 46 + 6 > the stop line 51; 46 + 1 would fit 49
        self.assertEqual(result.start, [])
        self.assertEqual(result.waits[2][0], "memory")
        self.assertIn("held for job 1 ahead", result.waits[2][1])

    def test_a_smaller_job_never_passes_a_larger_one_of_its_class_that_does_not_fit_yet(self):
        small = job(2, mem_gb=1, queued_at=NOW - 30)
        for waited in (0, 599, 600, 3600):  # the 10-minute rule is gone: the larger one holds the smaller at any age
            with self.subTest(waited=waited):
                result = self.plan([job(1, mem_gb=10, queued_at=NOW - waited - 100), small], reading=host(mem=40))
                self.assertEqual(result.start, [])
                self.assertIn("held for job 1 ahead", result.waits[2][1])
        # once the larger one runs, the smaller one joins when it fits
        joined = self.plan([small], running=[job(1, cores=1, mem_gb=10, started_at=NOW - 2), RUNNING], reading=host(mem=30))
        self.assertEqual(joined.start, [2])

    def test_a_job_counting_1_core_starts_past_a_job_waiting_on_cpu_at_any_age(self) -> None:
        for name, small in (("declares 1", job(2, cores=1, queued_at=NOW - 30)),
                            ("declares 2, counts 1 (release-backend)", job(2, cores=2, need=(1, 1), queued_at=NOW - 30))):
            for waited in (60, 7200):  # 6 of 8 cores busy: the 8-core job waits on CPU, the small job fits
                with self.subTest(name, waited=waited):
                    result = self.plan([job(1, cores=8, queued_at=NOW - waited), small], reading=host(cpu=60))
                    self.assertEqual((result.start, result.passed), ([2], {2: 1}))
                    self.assertEqual(result.waits[1][0], "cpu")
                    self.assertTrue(result.waits[1][1].endswith("; job 2 passed it (the 1-core pass)"), result.waits[1])

    def test_a_job_counting_2_cores_does_not_start_past_a_job_waiting_on_cpu(self) -> None:
        for small in (job(2, cores=2, queued_at=NOW - 30), job(2, cores=4, need=(2, 1), queued_at=NOW - 30)):
            result = self.plan([job(1, cores=8, queued_at=NOW - 7200), small], reading=host(cpu=60))
            self.assertEqual((result.start, result.passed), ([], {}))
            self.assertIn("held for job 1 ahead", result.waits[2][1])

    def test_a_job_of_1_core_does_not_start_past_a_job_waiting_on_memory(self) -> None:
        result = self.plan([job(1, cores=1, mem_gb=12, queued_at=NOW - 7200), job(2, cores=1, queued_at=NOW - 30)],
                           running=[QUIET], reading=host(cpu=10, mem=40))
        self.assertEqual(result.waits[1][0], "memory")
        self.assertEqual((result.start, result.passed), ([], {}))
        self.assertIn("held for job 1 ahead", result.waits[2][1])


    def test_a_job_waiting_for_a_resource_or_a_dependency_holds_back_no_one(self):
        holder = job(9, resources={"phone": 1}, started_at=NOW - 600)
        queued = [job(1, cls="landing", resources={"phone": 1}), job(2, cls="landing", after=[5]),
                  job(3, cls="maintenance")]
        self.assertEqual(self.plan(queued, running=[holder], states={5: "queued"}).start, [3])

    def test_a_job_larger_than_its_memory_line_waits_its_turn_and_holds_back_every_job_after_it(self):
        big = job(1, cls="landing", mem_gb=52)
        result = self.plan([big, job(2, cls="maintenance")], reading=host(cpu=0, mem=0))
        self.assertEqual(result.start, [])
        self.assertEqual(result.waits[1], ("memory", "memory: 0.0 GB used, needs 52 GB, stop line 51 GB"))
        self.assertIn("held for job 1 ahead", result.waits[2][1])
        self.assertEqual(self.plan([big, job(2, cls="maintenance")], running=[], reading=host(cpu=0, mem=0)).start, [1])

    def test_a_job_declaring_more_cores_than_the_target_waits_while_a_young_job_runs(self):
        young = job(9, cores=2, started_at=NOW - 2)  # a running job that declares cores ends the one-job rule
        waiting = self.plan([job(1, cores=14)], running=[young], reading=host(cpu=50))  # 5 + 2 measured and young
        self.assertEqual(waiting.waits[1], ("cpu", "CPU: 7.0 of 8.0 cores busy, needs 14 (80% of 10)"))

    def test_a_started_jobs_declared_cores_hold_back_the_next_job_while_it_is_young(self):
        started = self.plan([job(1, cores=14, queued_at=NOW - 2), job(2, cores=1, queued_at=NOW - 1)],
                            running=[], reading=host(cpu=10))
        self.assertEqual(started.start, [1])  # 1 + 14 is over 8 once job 1 counts
        self.assertEqual(started.waits[2][0], "cpu")
        running = job(1, cores=14, started_at=NOW - 2)  # after the sample at NOW - 5: young
        self.assertEqual(self.plan([job(2, cores=1)], running=[running], reading=host(cpu=10)).waits[2][0], "cpu")
        shown = dict(running, started_at=NOW - 600)  # inside the measured 10% now
        self.assertEqual(self.plan([job(2, cores=1)], running=[shown], reading=host(cpu=10)).start, [2])

    def test_jobs_started_in_one_pass_count_against_the_next(self):
        queued = [job(1, cores=3, queued_at=NOW - 3), job(2, cores=3, queued_at=NOW - 2),
                  job(3, cores=3, queued_at=NOW - 1)]
        result = self.plan(queued, reading=host(cpu=20))  # 2 + 3, then 5 + 3 = 8, fit; after the second it is 8 and a third needs 3 more
        self.assertEqual(result.start, [1, 2])
        self.assertEqual(result.waits[3][0], "cpu")

    def test_a_job_past_its_latest_start_goes_ahead_of_a_busy_host_and_one_before_it_waits(self):
        busy = host(cpu=100.0)
        before = self.plan([job(1, latest_start=NOW + 60)], running=[RUNNING], reading=busy)
        self.assertEqual((before.start, before.waits[1][0]), ([], "cpu"))
        for latest in (NOW, NOW - 600):
            self.assertEqual(self.plan([job(1, latest_start=latest)], reading=busy).start, [1])

    def test_a_job_past_its_latest_start_still_waits_at_critical_pressure_and_at_the_stop_line(self):
        late = job(1, cls="maintenance", mem_gb=2, latest_start=NOW - 1)
        critical = self.plan([late], reading=host(cpu=10, mem=20, pressure=4))
        self.assertEqual((critical.start, critical.waits[1][0]), ([], "memory"))
        above = self.plan([late], reading=host(cpu=10, mem=51))
        self.assertEqual((above.start, above.waits[1][0]), ([], "memory"))
        over = self.plan([late], reading=host(cpu=10, mem=50))  # 50 + 2 is over the stop line 51
        self.assertEqual((over.start, over.waits[1][0]), ([], "memory"))
        self.assertEqual(self.plan([late], reading=host(cpu=10, mem=49)).start, [1])  # 49 + 2 reaches 51 exactly

    def test_a_late_job_that_waits_on_memory_holds_no_one_back(self):
        late = job(1, cls="maintenance", mem_gb=5, latest_start=NOW - 1, queued_at=NOW - 900)
        small = job(2, cls="maintenance", mem_gb=0.5, queued_at=NOW - 5)
        result = self.plan([late, small], reading=host(cpu=10, mem=47))  # 47 + 5 passes the stop line; 47.5 fits the target line
        self.assertEqual((result.start, result.waits[1][0]), ([2], "memory"))

    def test_a_late_scheduled_job_is_not_held_behind_a_raised_job_that_waits_on_cpu_and_keeps_its_class(self):
        raised = job(1, cls="checks", mem_gb=1, raised=True, queued_at=NOW - 900)
        on_time = job(2, cls="maintenance", mem_gb=1, latest_start=NOW + 600, queued_at=NOW - 800)
        late = job(3, cls="maintenance", mem_gb=1, latest_start=NOW - 1, queued_at=NOW - 700)
        result = self.plan([raised, on_time, late], running=[RUNNING], reading=host(cpu=85, mem=45))  # CPU alone
        self.assertEqual(result.start, [3])
        self.assertIn("held for raised job 1 ahead", result.waits[2][1])
        self.assertEqual(result.waits[1][0], "cpu")
        # the late job is still a maintenance job: a raised job of its own kind behind it is not held by it
        raised_late = job(4, cls="maintenance", mem_gb=5, latest_start=NOW - 1, raised=True, queued_at=NOW - 600)
        again = self.plan([raised_late, job(5, cls="maintenance", mem_gb=1, queued_at=NOW - 500)], reading=host(cpu=10, mem=47))
        self.assertEqual(again.waits[4][0], "memory")  # 47 + 5 passes the stop line
        self.assertEqual(again.start, [5])  # a waiting late job, raised or not, holds no one back

    def test_a_late_scheduled_job_and_a_job_that_declares_nothing_both_skip_the_cpu_test_and_both_wait_at_the_stop_line(self):
        late = job(1, cls="maintenance", cores=2, mem_gb=1, latest_start=NOW - 1, queued_at=NOW - 800)
        bare = job(2, cls="maintenance", cores=0, mem_gb=0, queued_at=NOW - 700)  # declares no cores, memory or device
        busy = self.plan([late, bare], reading=host(cpu=100, mem=40))  # 100% CPU: neither is tested on it
        self.assertEqual(busy.start, [1, 2])
        for reading in (host(cpu=100, mem=51), host(cpu=10, mem=20, pressure=4)):  # at the stop line; at critical pressure
            waiting = self.plan([late, bare], reading=reading)
            self.assertEqual((waiting.start, waiting.waits[1][0], waiting.waits[2][0]), ([], "memory", "memory"))
        fix = job(3, cls="landing", mem_gb=4, queued_at=NOW - 900)  # a higher job waiting on memory holds the late job only
        held = self.plan([fix, late, bare], reading=host(cpu=10, mem=48))
        self.assertEqual((held.start, held.waits[1][0]), ([2], "memory"))

    def test_a_late_job_starts_ahead_of_a_main_job_that_waits_on_cpu(self):
        fix = job(1, cls="checks", mem_gb=1, queued_at=NOW - 900)
        late = job(2, cls="maintenance", mem_gb=1, latest_start=NOW - 1, queued_at=NOW - 800)
        result = self.plan([fix, late], running=[RUNNING], reading=host(cpu=85, mem=40))
        self.assertEqual((result.start, result.waits[1][0]), ([2], "cpu"))

    def test_on_a_cpu_full_host_over_the_target_line_a_higher_job_waiting_on_memory_holds_the_late_job(self):
        landing = job(1, cls="landing", mem_gb=2, queued_at=NOW - 900)  # 49.5 + 2 passes the stop line 51
        late = job(2, cls="maintenance", mem_gb=1, latest_start=NOW - 1, queued_at=NOW - 800)  # 49.5 + 1 would fit
        result = self.plan([landing, late], running=[RUNNING], reading=host(cpu=100, mem=49.5))
        self.assertEqual(result.start, [])
        self.assertEqual(result.waits[1][0], "memory", "memory is tested first, so the landing job says what holds it")
        self.assertIn("held for job 1 ahead", result.waits[2][1])

    def test_a_late_job_waits_for_a_higher_job_that_waits_on_memory_it_would_take(self):
        fix = job(1, cls="landing", mem_gb=4, queued_at=NOW - 900)  # 48 + 4 passes the stop line 51
        late = job(2, cls="maintenance", mem_gb=1, latest_start=NOW - 1, queued_at=NOW - 800)  # 48 + 1 would fit
        result = self.plan([fix, late], reading=host(cpu=10, mem=48))
        self.assertEqual(result.start, [])
        self.assertEqual(result.waits[2][0], "memory")
        self.assertIn("held for job 1 ahead", result.waits[2][1])
        raised = job(3, cls="checks", mem_gb=5, raised=True, queued_at=NOW - 900)  # a raised job over the target line too
        self.assertEqual(self.plan([raised, late], reading=host(cpu=10, mem=46)).waits[2][0], "memory")
        # a waiting job of its own class does not hold it: only the larger-job hold of the class is skipped
        peer = job(4, cls="maintenance", mem_gb=4, queued_at=NOW - 900)
        self.assertEqual(self.plan([peer, late], reading=host(cpu=10, mem=48)).start, [2])

    def test_a_late_job_waits_for_a_higher_job_that_waits_on_a_named_resource_it_also_declares(self):
        budget = host_budget.Budget(cpu_count=10, cpu_target_pct=80, target_line_gb=49, stop_line_gb=51, resources={"phone": 2})
        holder = job(9, resources={"phone": 1}, started_at=NOW - 600)
        fix = job(1, cls="checks", resources={"phone": 2}, queued_at=NOW - 900, raised=True)  # one of two held: it waits for both
        late = job(2, cls="maintenance", resources={"phone": 1}, latest_start=NOW - 1, queued_at=NOW - 800)
        other = job(3, cls="maintenance", latest_start=NOW - 1, queued_at=NOW - 700)
        result = self.plan([fix, late, other], running=[holder], reading=host(cpu=10), budget=budget)
        self.assertEqual(result.start, [3])  # the one that declares no phone is not held
        self.assertEqual(result.waits[2][0], "resource")
        self.assertIn("held for job 1 ahead", result.waits[2][1])

    def test_a_job_past_its_latest_start_starts_without_a_host_sample_but_not_before_its_dependency(self):
        self.assertEqual(self.plan([job(1, latest_start=NOW - 1)], reading=jx.NO_HOST).start, [1])
        waiting = self.plan([job(2, latest_start=NOW - 1, after=[1])], reading=jx.NO_HOST, states={1: "running"})
        self.assertEqual((waiting.start, waiting.waits[2][0]), ([], "dependency"))

    def test_a_job_past_its_latest_start_counts_in_the_totals_and_holds_no_one_back(self):
        busy = host(cpu=0.0)
        result = self.plan([job(1, cls="maintenance", cores=9, latest_start=NOW - 1, queued_at=NOW - 10),
                            job(2, cls="maintenance", cores=1, queued_at=NOW - 5)], reading=busy)
        self.assertEqual(result.start, [1])
        self.assertEqual(result.waits[2][0], "cpu")

    def test_with_no_fresh_sample_only_finishing_work_starts_by_its_declared_needs(self):
        stale = host(cpu=0, mem=0, at=NOW - 3600)
        full = [job(9, cores=8, started_at=NOW - 3000)]
        self.assertEqual(self.plan([job(1, cls="landing")], running=full, reading=stale).waits[1][0], "cpu")
        running = [job(9, cores=4, started_at=NOW - 3000)]
        self.assertEqual(self.plan([job(1, cls="landing", cores=4)], running=running, reading=stale).start, [1])
        self.assertEqual(self.plan([job(1, cls="child", cores=1)], running=running, reading=jx.NO_HOST).start, [1])
        new = self.plan([job(1, cls="checks", cores=1)], running=running, reading=stale)
        self.assertEqual(new.start, [])
        self.assertEqual(new.waits[1], ("sample", "no host sample for 3600 s"))
        self.assertEqual(self.plan([job(1, cls="worker")], reading=jx.NO_HOST).waits[1], ("sample", "no host sample"))

    def test_a_fresh_sample_without_a_cpu_or_memory_figure_holds_new_work_as_no_sample_does(self):
        queued = [job(1, cls="checks"), job(2, cls="landing"), job(3, cls="child"),
                  job(4, latest_start=NOW - 1), job(5, cores=0, mem_gb=0)]
        for figure, reading in (("CPU", host(cpu=None)), ("memory", host(mem=None))):
            with self.subTest(figure):
                result = self.plan(queued, reading=reading)
                self.assertEqual(result.waits, {1: ("sample", "the host sample has no %s figure" % figure)})
                self.assertEqual(sorted(result.start), [2, 3, 4, 5])

    def test_at_critical_pressure_nothing_starts(self):
        result = self.plan([job(1, cls="landing", cores=0, mem_gb=0)], reading=host(pressure=4))
        self.assertEqual(result.start, [])
        self.assertEqual(result.waits[1][0], "memory")
        self.assertIn("critical", result.waits[1][1])

    # With no work running the next job starts whatever its size; no job passes an earlier one.
    def test_with_no_work_running_the_head_job_starts_over_its_memory_line_the_stop_line_and_the_cpu_target(self):
        for label, queued, reading in (
                ("over the target line", job(1, cls="checks", mem_gb=10), host(mem=45)),
                ("larger than any line", job(1, cls="landing", mem_gb=60), host(mem=0)),
                ("over the stop line", job(1, cls="checks", mem_gb=2), host(mem=52)),
                ("over the CPU target", job(1, cls="checks", cores=14), host(cpu=100))):
            with self.subTest(label):
                result = self.plan([queued, job(2, cls="checks")], running=[], reading=reading)
                self.assertEqual(result.start[0], 1)
                self.assertTrue(result.idle == 1 or result.one_job == 1, (result.idle, result.one_job))
        memory = self.plan([job(1, cls="landing", mem_gb=60)], running=[], reading=host(mem=0))
        self.assertEqual((memory.start, memory.idle, memory.one_job), ([1], 1, None))

    def test_a_job_marked_waits_for_jobs_is_not_work(self):
        sessions = [job(90, cls="worker", cores=0, mem_gb=0, meta={"waits_for_jobs": True}, started_at=NOW - 600),
                    job(92, cls="maintenance", cores=1, mem_gb=1, meta={"schedule": "device-main", "waits_for_jobs": True},
                        started_at=NOW - 600)]
        big = job(1, cls="landing", mem_gb=60)
        result = self.plan([big], running=sessions, reading=host(mem=10))
        self.assertEqual((result.start, result.idle), ([1], 1))
        # work that declares nothing is still work, and so is a maintenance job that is not marked as a waiting slot
        for work in (job(93, cls="checks", cores=0, mem_gb=0, started_at=NOW - 600),
                     job(94, cls="maintenance", cores=1, mem_gb=1, meta={"schedule": "device-main"}, started_at=NOW - 600)):
            held = self.plan([big], running=sessions + [work], reading=host(mem=10))
            self.assertEqual((held.start, held.idle), ([], None))
            self.assertEqual(held.waits[1][0], "memory")

    def test_the_idle_rule_skips_a_head_job_that_waits_for_a_dependency_a_resource_a_device_or_a_sample(self):
        for head, states in ((job(1, after=[7]), {7: "running"}),
                             (job(1, resources={"phone": 2}), {}),
                             (job(1, devices={"no-such-device": 1}), {})):
            with self.subTest(head=head):
                result = self.plan([head, job(2, cls="landing", mem_gb=60, queued_at=NOW - 30)], running=[], states=states,
                                   reading=host(mem=10))
                self.assertEqual((result.start, result.idle), ([2], 2))
                self.assertIn(result.waits[1][0], ("dependency", "resource"))
        sample = self.plan([job(1, cls="checks", mem_gb=60)], running=[], reading=jx.NO_HOST)
        self.assertEqual((sample.start, sample.waits[1][0]), ([], "sample"))

    def test_the_idle_rule_does_not_fire_at_critical_pressure(self):
        result = self.plan([job(1, cls="landing", mem_gb=1)], running=[], reading=host(mem=10, pressure=4))
        self.assertEqual((result.start, result.idle), ([], None))
        self.assertIn("critical", result.waits[1][1])

    def test_a_job_that_does_not_fit_holds_back_every_job_after_it_in_its_own_class_too(self):
        big = job(1, cls="checks", mem_gb=20, queued_at=NOW - 900)
        later = [job(2, cls="checks", mem_gb=1, queued_at=NOW - 30), job(3, cls="worker", mem_gb=1, queued_at=NOW - 20)]
        result = self.plan([big] + later, reading=host(mem=40))
        self.assertEqual(result.start, [])
        self.assertEqual([result.waits[n][1].endswith("held for job 1 ahead") for n in (2, 3)], [True, True])
        # a raised job on the target line still does not hold a stop-line class job (class rules stay)
        raised = job(4, cls="maintenance", mem_gb=12, raised=True, queued_at=NOW - 900)
        spared = self.plan([raised, job(5, cls="child", mem_gb=1)], reading=host(mem=40))
        self.assertEqual(spared.start, [5])

    def test_once_the_large_job_runs_the_jobs_after_it_join_in_order_when_they_fit(self):
        queued = [job(2, cls="checks", mem_gb=2, queued_at=NOW - 20), job(3, cls="checks", mem_gb=20, queued_at=NOW - 10),
                  job(4, cls="checks", mem_gb=1, queued_at=NOW - 5)]
        running = [job(1, cores=1, mem_gb=30, started_at=NOW - 2)]  # the large job, young: its 30 GB count
        result = self.plan(queued, running=running, reading=host(mem=10))
        self.assertEqual(result.start, [2])  # 10 + 30 + 2 fits; job 3 does not and holds job 4
        self.assertIn("held for job 3 ahead", result.waits[4][1])
        self.assertIsNone(result.idle)

    def test_a_parent_that_only_waits_for_its_queued_child_is_not_work_so_an_oversized_child_starts(self):
        parent = job(5, cls="checks", cores=4, mem_gb=2, started_at=NOW - 600)
        child = job(6, cls="child", mem_gb=11, parent=5, queued_at=NOW - 30)
        other = job(7, cls="checks", mem_gb=1, queued_at=NOW - 20)
        result = self.plan([child, other], running=[parent], reading=host(mem=45))  # 45 + 11 is over the stop line 51
        self.assertEqual((result.start, result.idle), ([6], 6))
        elsewhere = self.plan([child, other], running=[parent, job(8, cls="checks", started_at=NOW - 600)], reading=host(mem=45))
        self.assertEqual((elsewhere.start, elsewhere.idle), ([], None), "another working job keeps the rule off")

    def test_after_two_pressure_requeues_the_idle_rule_stops_starting_the_job_and_it_holds_back_no_one(self):
        big = job(1, cls="checks", mem_gb=60, queued_at=NOW - 900)
        small = job(2, cls="checks", mem_gb=1, queued_at=NOW - 30)
        for requeues, starts in ((0, [1]), (1, [1]), (2, [2]), (5, [2])):
            with self.subTest(requeues=requeues):
                result = self.plan([dict(big, pressure_requeues=requeues), small], running=[], reading=host(mem=10))
                self.assertEqual(result.start, starts)
        waits = self.plan([dict(big, pressure_requeues=2), small], running=[], reading=host(mem=10)).waits[1]
        self.assertEqual(waits[0], "memory")
        self.assertTrue(waits[1].endswith("critical memory pressure requeued it 2 times after the idle rule started it; it starts when it fits"), waits)
        self.assertFalse(jx.holds_place(*waits))
        fits = self.plan([dict(job(3, mem_gb=2), pressure_requeues=3)], running=[], reading=host(mem=10))
        self.assertEqual((fits.start, fits.idle), ([3], None), "it starts when it fits, by the usual tests")

    def test_a_late_job_and_the_stop_line_class_rules_that_are_not_about_size_stay(self):
        late = job(1, cls="maintenance", mem_gb=20, latest_start=NOW - 1, queued_at=NOW - 900)
        result = self.plan([late, job(2, cls="maintenance", mem_gb=1, queued_at=NOW - 30)], reading=host(mem=40))
        self.assertEqual(result.start, [2], "a late job that waits holds no one back")


def cleanup_job(id, **more):
    """The schedule's `cleanup` entry as a queued job: class maintenance, 1 core, 1 GB."""
    return job(id, cls="maintenance", meta={"schedule": "cleanup"}, **more)


class HeldLineTest(unittest.TestCase):
    """The wait line of a job held for a job ahead tells the two needs apart."""

    def plan(self, queued, reading=None, running=(RUNNING,)):
        return admission.plan(list(queued), list(running), reading or host(cpu=100.0), BUDGET, NOW, {})

    def test_a_held_job_s_wait_line_tells_its_own_need_from_the_job_ahead(self):
        ahead = job(1, cls="checks", cores=4, mem_gb=8, queued_at=NOW - 3000)
        result = self.plan([ahead, job(2, cls="checks", mem_gb=1, queued_at=NOW - 2000)], reading=host(cpu=10, mem=44))
        line = result.waits[2][1]
        self.assertIn("job 1 needs 8 GB", line)
        self.assertIn("this job needs 1 GB", line)
        self.assertTrue(line.endswith("held for job 1 ahead"), line)
        self.assertNotIn(", needs ", line)

    def test_a_held_line_rewrites_a_disk_wait_need_joined_by_a_semicolon(self):
        line = admission.held_line(("cpu", "Disk: 3.0 of 4.0 cores counted; needs 2 (80% of 14)"), {"id": 1}, (2, 1))
        self.assertEqual(line, "Disk: 3.0 of 4.0 cores counted; job 1 needs 2 (80% of 14); this job needs 2 cores; held for job 1 ahead")


class DiskHoldPlanTest(unittest.TestCase):
    """While the disk hold lasts, build jobs wait and the queued cleanup starts first."""
    HELD = "disk: 24.0 GB free, held below 25 GB; build jobs start at 35 GB"

    def plan(self, queued, reading=None, disk=HELD):
        return admission.plan(list(queued), [RUNNING], reading or host(), BUDGET, NOW, {}, disk=disk)

    def test_at_24_gb_a_build_waits_and_cleanup_starts_ahead_of_a_queued_landing_job_and_a_raised_worker(self):
        fix = job(1, cls="landing", queued_at=NOW - 900)
        worker = job(2, cls="worker", raised=True, queued_at=NOW - 800)
        result = self.plan([fix, worker, cleanup_job(3)], reading=host(cpu=100))  # the CPU at its target holds no cleanup
        self.assertEqual(result.start, [3])
        self.assertEqual(result.waits[1], ("disk", self.HELD))
        self.assertEqual(result.waits[2], ("disk", self.HELD))

    def test_the_cleanup_goes_ahead_of_an_older_maintenance_job_that_is_still_admitted(self):
        older = job(1, cls="maintenance", meta={"schedule": "git-gc"}, queued_at=NOW - 900)
        result = self.plan([older, cleanup_job(2)], reading=host(mem=47.5))  # room on the target line for one of the two
        self.assertEqual(result.start, [2])
        self.assertEqual(result.waits[1][0], "memory")
        free = self.plan([older, cleanup_job(2)], reading=host(mem=47.5), disk=None)
        self.assertEqual(free.start, [1], "with no hold the cleanup keeps its place by age")

    def test_a_maintenance_job_that_fits_still_starts_and_a_check_waits(self):
        check = job(1, cls="checks", cores=0, mem_gb=0)
        result = self.plan([check, job(2, cls="maintenance")])
        self.assertEqual(result.start, [2])
        self.assertEqual(result.waits[1], ("disk", self.HELD))

    def test_a_child_of_a_running_landing_starts_and_a_new_checks_root_waits(self):
        landing = job(50, cls="landing", started_at=NOW - 600)
        child = job(1, cls="landing", parent=50, queued_at=NOW - 900)  # a child takes its parent's class
        root = job(2, cls="checks", queued_at=NOW - 950)
        result = admission.plan([child, root], [RUNNING, landing], host(), BUDGET, NOW, {}, disk=self.HELD)
        self.assertEqual(result.start, [1])
        self.assertEqual(result.waits[2], ("disk", self.HELD))

    def test_a_job_whose_dependency_has_begun_starts(self):
        result = admission.plan([job(1, after=[60]), job(2)], [RUNNING], host(), BUDGET, NOW, {60: "succeeded"}, disk=self.HELD)
        self.assertEqual((result.start, result.waits[2]), ([1], ("disk", self.HELD)))

    def test_the_idle_rule_starts_no_build_while_held(self):
        result = admission.plan([job(1, cls="checks", mem_gb=60)], [], host(), BUDGET, NOW, {}, disk=self.HELD)
        self.assertEqual((result.start, result.idle, result.waits[1][0]), ([], None, "disk"))


class OneJobRuleTest(unittest.TestCase):
    """The one-job rule: when no job from the queue is running, the first job that only the CPU test holds starts anyway."""

    def plan(self, queued, running=(), reading=None, spent=0):
        return admission.plan(list(queued), list(running), reading if reading is not None else host(cpu=100), BUDGET, NOW,
                       {}, None, spent)

    def test_a_full_host_with_nothing_running_starts_the_first_job_and_the_next_waits(self):
        result = self.plan([job(2, queued_at=NOW - 30), job(1, queued_at=NOW - 900)])
        self.assertEqual((result.start, result.one_job), ([1], 1))
        self.assertEqual(result.waits[2][0], "cpu")

    def test_a_running_job_that_declares_memory_and_no_cores_ends_the_rule(self):
        running = job(9, cores=0, mem_gb=1, started_at=NOW - 600)
        self.assertEqual(self.plan([job(1)], running=[running]).start, [])
        started = self.plan([job(n, cores=0, mem_gb=1, queued_at=NOW - 100 + n) for n in (1, 2)])
        self.assertEqual(started.start, [1])

    def test_a_running_job_that_declares_cores_or_a_device_ends_the_rule(self):
        for running in (job(9, cores=1, started_at=NOW - 600),
                        job(9, cores=0, mem_gb=0, devices_granted={"emulator": 1}, started_at=NOW - 600)):
            with self.subTest(running=running):
                result = self.plan([job(1)], running=[running])
                self.assertEqual((result.start, result.one_job), ([], None))
                self.assertEqual(result.waits[1][0], "cpu")

    def test_a_running_worker_job_that_declares_no_cores_does_not_block_the_rule(self):
        worker = job(9, cls="worker", cores=0, mem_gb=0, started_at=NOW - 3000)
        self.assertEqual(self.plan([job(1)], running=[worker]).start, [1])

    def test_the_memory_lines_pressure_and_resources_still_hold_the_one_job(self):
        for reading, queued, running in (
                (host(cpu=100, mem=48.5), [job(1, mem_gb=1)], [QUIET]),  # 48.5 + 1 is over the target line 49
                (host(cpu=100, mem=51.5), [job(1, cls="landing")], [QUIET]),  # above the stop line
                (host(cpu=100, pressure=4), [job(1)], [QUIET]),
                (host(cpu=100), [job(1, resources={"phone": 1})],
                 [job(9, cores=0, mem_gb=0, resources={"phone": 1}, started_at=NOW - 600)])):
            with self.subTest(reading=reading, queued=queued):
                result = self.plan(queued, running=running, reading=reading)
                self.assertEqual((result.start, result.one_job), ([], None))

    def test_the_rule_starts_one_job_even_when_that_job_declares_no_cores(self):
        result = self.plan([job(n, cores=0, mem_gb=1, queued_at=NOW - 100 + n) for n in range(1, 6)])
        self.assertEqual((result.start, result.one_job), ([1], 1))
        self.assertEqual({result.waits[n][0] for n in range(2, 6)}, {"cpu"})

    def test_a_job_the_rule_would_start_waits_with_what_really_holds_it(self):
        result = self.plan([job(1, mem_gb=1)], running=[QUIET], reading=host(cpu=100, mem=48.5))
        self.assertEqual(result.waits[1][0], "memory")
        self.assertIn("target line 49 GB", result.waits[1][1])

    def test_a_job_held_for_one_ahead_is_not_the_one_job(self):
        big = job(1, cls="landing", mem_gb=12, queued_at=NOW - 900)  # 40 + 12 is over the stop line 51
        result = self.plan([big, job(2, cls="checks")], running=[QUIET])
        self.assertEqual(result.start, [])
        self.assertIn("held for job 1 ahead", result.waits[2][1])

    def test_at_or_above_the_target_the_rule_starts_no_third_job_in_one_minute(self):
        self.assertEqual(self.plan([job(1)], running=[QUIET], spent=1).start, [1])
        held = self.plan([job(1)], running=[QUIET], spent=2)
        self.assertEqual(held.start, [])
        self.assertEqual(held.waits[1], ("cpu", "CPU: 10.0 of 8.0 cores busy, needs 1 (80% of 10); 2 jobs started in the"
                                                " last minute, the next one may start a minute after the first"))


def finished_run(id, cores=4, mem_gb=2, cpu_seconds=100.0, run_s=100.0, peak=0.4, state="succeeded", finished_at=None,
                 type="helpers", devices=None):
    """A finished run of a job type in the store's record shape, newest at the highest id by default; its mean cores are
    cpu_seconds over run_s, from its claim."""
    finished_at = NOW - 1000 + id if finished_at is None else finished_at
    return job(id, cores=cores, mem_gb=mem_gb, meta={"type": type}, devices=devices or {},
               devices_granted=dict(devices or {}), state=state, attempt=1,
               cpu_seconds=cpu_seconds, peak_mem_gb=peak, started_at=finished_at - run_s,
               launched_at=finished_at - run_s + 1, finished_at=finished_at)


def newest_first(runs):
    return sorted(runs, key=lambda r: r["finished_at"], reverse=True)


def runs_at(cores_list, peak=0.5, **more):
    """Finished runs, newest first, whose mean cores are `cores_list` (100 s runs)."""
    return newest_first([finished_run(n + 1, cpu_seconds=c * 100, peak=peak, **more) for n, c in enumerate(cores_list)])


def every_run(run):
    return True


class MeasuredNeedTest(unittest.TestCase):
    """A job type is admitted at the 90th percentile of its last 20 counted runs within 7 days."""

    queued = job(100, cores=4, mem_gb=2, meta={"type": "helpers"})

    def needs(self, runs, on=True, counted=every_run):
        return job_needs.measured_needs(runs, KINDS, NOW, counted, on=on)

    def counted_cores(self, runs, on=True, cpu=60.0):
        """The cores admission counts for the queued job, read from its CPU wait reason on a full-enough reading."""
        sized = jx.sized(self.queued, self.needs(runs, on=on))
        result = admission.plan([sized], [RUNNING], host(cpu=99), BUDGET, NOW, {})
        return result.waits[100][1].split("needs ")[1].split(" ")[0]

    def test_with_20_runs_admission_counts_the_90th_percentile_in_place_of_the_declaration(self):
        runs = runs_at([1.0] * 10 + [2.0] * 7 + [2.5] + [2.6, 2.7])  # 18th of 20 is 2.5
        need = self.needs(runs)[("helpers", 4.0, 2.0, ())]
        self.assertEqual((need.declared, need.measured[0], need.used[0], need.runs), ((4.0, 2.0), 2.5, 2.5, 20))
        self.assertEqual(self.counted_cores(runs), "2.5")
        sized = jx.sized(self.queued, self.needs(runs))
        self.assertEqual(admission.plan([sized], [], host(cpu=40), BUDGET, NOW, {}).counted, {100: (2.5, 1.0)})

    def test_a_type_that_declares_no_cores_and_no_memory_has_no_class_to_divide_by_and_is_admitted_as_declared(self):
        light = job(100, cores=0, mem_gb=0, meta={"type": "context"})
        runs = runs_at([0.04] * 20, peak=0.2, cores=0, mem_gb=0, type="context")
        self.assertEqual(self.needs(runs), {}, "a class that declares nothing is left out of the measured needs")
        self.assertEqual(jx.sized(light, self.needs(runs)), light)  # the planner reads the record as it is
        result = admission.plan([light], [RUNNING], host(cpu=100), BUDGET, NOW, {})
        self.assertEqual((result.start, result.counted), ([100], {100: (0, 0)}))
        self.assertEqual(jx.declared_need(light, KINDS), (0, 0))

    def test_with_4_runs_admission_counts_the_declaration(self):
        runs = runs_at([2.5] * 4)
        self.assertIsNone(self.needs(runs)[("helpers", 4.0, 2.0, ())].used)
        self.assertEqual(self.counted_cores(runs), "4")

    def test_a_measured_need_stays_between_half_and_double_the_declaration(self):
        idle = runs_at([0.1] * 6, peak=0.01)
        self.assertEqual(self.needs(idle)[("helpers", 4.0, 2.0, ())].used, (2.0, 1.0))
        self.assertEqual(self.counted_cores(idle), "2")
        heavy = runs_at([12.0] * 6, peak=9.0)
        self.assertEqual(self.needs(heavy)[("helpers", 4.0, 2.0, ())].used, (8.0, 4.0))

    def test_with_measured_needs_off_admission_counts_the_declaration(self):
        runs = runs_at([2.5] * 20)
        need = self.needs(runs, on=False)[("helpers", 4.0, 2.0, ())]
        self.assertEqual((need.measured[0], need.used), (2.5, None), "the figure is still measured for the table")
        self.assertEqual(self.counted_cores(runs, on=False), "4")

    def test_one_outlying_run_never_decides_the_need(self):
        # an executor restart can count a daemon whole again: one run reads 40 cores and 49 GB among runs of about 1
        runs = runs_at([1.0, 1.1, 1.2, 1.0, 1.1])
        runs[0] = dict(runs[0], cpu_seconds=4000.0, peak_mem_gb=49.0)
        need = self.needs(runs)[("helpers", 4.0, 2.0, ())]
        self.assertEqual(need.measured, (1.2, 0.5))
        self.assertEqual(job_needs.upper([1, 2, 3, 4, 50]), 4)
        self.assertEqual(job_needs.upper([3]), 3)

    def test_only_counted_runs_of_the_last_7_days_and_the_class_last_20_count(self):
        key = ("helpers", 4.0, 2.0, ())
        old = finished_run(1, cpu_seconds=900, finished_at=NOW - 8 * 86400)  # finished 8 days ago
        self.assertNotIn(key, self.needs([old]))
        unsampled = finished_run(2, cpu_seconds=900)  # its sample predates the attribution fix
        self.assertEqual(self.needs([unsampled], counted=lambda r: False)[key].runs, 0)
        cancelled = finished_run(3, cpu_seconds=900, state="cancelled")
        self.assertEqual(self.needs([cancelled])[key].runs, 0)
        focused = finished_run(4, cores=2, mem_gb=1, cpu_seconds=900)  # another declaration: another class
        recent = [finished_run(10 + n, cpu_seconds=150) for n in range(20)]
        older = [finished_run(40 + n, cpu_seconds=500, finished_at=NOW - 2000 - n) for n in range(5)]  # 21st back and on
        needs = self.needs(newest_first([focused] + recent + older))
        self.assertEqual((needs[key].measured[0], needs[key].runs), (1.5, 20))
        self.assertEqual(needs[("helpers", 2.0, 1.0, ())].runs, 1)

    def test_a_job_that_declares_nothing_or_names_no_type_has_no_measured_need(self):
        runs = runs_at([2.0] * 6, cores=0, mem_gb=0, type="worker") + newest_first(
            [dict(finished_run(30 + n), meta={}) for n in range(6)])
        self.assertEqual(self.needs(runs), {})

    def test_a_device_jobs_need_holds_its_devices_and_a_fallback_start_leaves_out_the_ones_it_lacks(self):
        # 4 cores and 2 GB of its own plus two simulators at 2 cores and 8 GB each: 8 cores and 18 GB declared
        runs = runs_at([3.0] * 6, peak=10.0, devices={"simulator": 2})
        need = self.needs(runs)[("helpers", 4.0, 2.0, (("simulator", 2),))]
        self.assertEqual((need.declared, need.used), ((8.0, 18.0), (4.0, 10.0)))
        queued = jx.sized(dict(self.queued, devices={"simulator": 2}), self.needs(runs))
        full = admission.plan([queued], [], host(cpu=0, mem=0), BUDGET, NOW, {})
        self.assertEqual(full.counted, {100: (4.0, 10.0)}, "the devices are in the measured need, not added again")
        one = admission.plan([dict(queued, fallback_since=NOW - 3600)], [], host(cpu=0, mem=0), BUDGET, NOW, {},
                      pool={"simulator": 1})
        # less the missing simulator 4 - 2 cores and 10 - 8 GB, but never under half of what it holds: 4 + 2 cores, 2 + 8 GB
        self.assertEqual((one.grants, one.counted), ({100: {"simulator": 1}}, {100: (3.0, 5.0)}))
        small = jx.sized(dict(self.queued, cores=0.5, mem_gb=0.5, devices={"simulator": 2}),
                         self.needs(runs_at([0.1] * 6, peak=0.1, cores=0.5, mem_gb=0.5, devices={"simulator": 2})))
        alone = admission.plan([dict(small, fallback_since=NOW - 3600)], [], host(cpu=0, mem=0), BUDGET, NOW, {},
                        pool={"simulator": 1})
        self.assertEqual(alone.counted, {100: (1.25, 4.25)}, "half of 0.5 + 2 cores and 0.5 + 8 GB")

    def test_a_run_started_on_fewer_devices_than_it_wants_does_not_count_for_its_class(self):
        key = ("helpers", 4.0, 2.0, (("simulator", 2),))
        full = runs_at([3.0] * 5, peak=10.0, devices={"simulator": 2})
        fell_back = [dict(r, id=r["id"] + 50, devices_granted={"simulator": 1}, cpu_seconds=220.0, peak_mem_gb=5.0)
                     for r in runs_at([2.2] * 6, devices={"simulator": 2})]
        need = self.needs(newest_first(full + fell_back))[key]
        self.assertEqual((need.runs, need.measured), (5, (3.0, 10.0)))
        self.assertIsNone(self.needs(fell_back)[key].used)

    def test_a_young_running_job_counts_its_measured_need(self):
        runs = runs_at([1.0] * 6)
        young = jx.sized(dict(self.queued, id=9, started_at=NOW - 2), self.needs(runs))
        result = admission.plan([job(1, cores=1)], [young], host(cpu=50), BUDGET, NOW, {})
        self.assertEqual(result.start, [1], "5 busy + 2 counted (half of 4) + 1 is the target 8; the declared 4 is over")
        declared = admission.plan([job(1, cores=1)], [dict(young, need=None)], host(cpu=50), BUDGET, NOW, {})
        self.assertEqual(declared.start, [])

    def test_the_claim_note_names_the_measured_need_and_the_declaration(self):
        sized = jx.sized(self.queued, self.needs(runs_at([2.5] * 6)))
        self.assertEqual(job_needs.admitted(sized), "admitted at 2.5 cores and 1 GB, as learned from earlier runs (declared 4 cores, 2 GB)")
        self.assertIsNone(job_needs.admitted(self.queued))

    def test_a_whole_job_sample_carries_the_version_the_measurement_trusts(self):
        self.assertEqual(job_sample.JobSample.blank()["v"], job_store.SAMPLE_VERSION)


def docker_job(id, **more):
    """A job whose type declares the `docker` toolchain (meta.docker, set where the job is submitted)."""
    more.setdefault("meta", {"docker": True, "type": "check"})
    return job(id, **more)


class DockerReservationTest(unittest.TestCase):
    """The Docker VM's memory is reserved once while a docker job
    is admitted or running, apart from any job's own need."""

    VM = dataclasses.replace(BUDGET, docker_vm_gb=8)  # target line 49 GB

    def plan(self, queued, running, mem, budget=None):
        return admission.plan(list(queued), list(running), host(cpu=10, mem=mem), budget or self.VM, NOW, {})

    def old(self, id, **more):  # running past its young window, so only the reading counts its own memory
        return docker_job(id, started_at=NOW - 600, **more)

    def test_one_docker_job_reserves_the_vm_with_its_own_need(self):
        self.assertEqual(self.plan([job(1, mem_gb=1)], [RUNNING], 41).start, [1], "1 GB fits at 41 of 49")
        result = self.plan([docker_job(1, mem_gb=1)], [RUNNING], 41)
        self.assertEqual(result.start, [])
        self.assertEqual(result.waits[1], ("memory", "memory: 41.0 GB used, needs 9 GB, target line 49 GB (8 GB held for the Docker VM)"))
        self.assertEqual(self.plan([docker_job(1, mem_gb=1)], [RUNNING], 40).start, [1], "40 + 1 + 8 is the line")

    def test_two_docker_jobs_started_together_reserve_it_once(self):
        result = self.plan([docker_job(1), docker_job(2)], [RUNNING], 38)
        self.assertEqual(result.start, [1, 2], "38 + 1 + 8 + 1 = 48; reserved twice it would be 56")

    def test_a_docker_job_beside_a_running_one_adds_only_its_own_need(self):
        self.assertEqual(self.plan([docker_job(2)], [self.old(1)], 38).start, [2], "38 + 8 held + 1 = 47")
        result = self.plan([docker_job(2)], [self.old(1)], 41)
        self.assertEqual(result.waits[2], ("memory", "memory: 49.0 GB used, needs 1 GB, target line 49 GB (8 GB held for the Docker VM)"),
                         "41 + 8 held + 1 is over the line, and the wait counts the job's own need alone")

    def test_with_no_docker_job_nothing_is_reserved(self):
        self.assertEqual(self.plan([job(2, mem_gb=1)], [RUNNING], 41).start, [2])
        self.assertEqual(self.plan([job(1, mem_gb=1)], [RUNNING], 41, budget=BUDGET).start, [1], "no reservation set")

    def test_the_reservation_ends_with_the_last_docker_job(self):
        one, two = self.old(1), self.old(2)
        self.assertEqual(self.plan([job(3, mem_gb=1)], [one, two, RUNNING], 41).start, [])
        self.assertEqual(self.plan([job(3, mem_gb=1)], [two, RUNNING], 41).start, [], "one docker job still runs")
        self.assertEqual(self.plan([job(3, mem_gb=1)], [RUNNING], 41).start, [3], "the last one ended")

    def test_a_measured_need_does_not_shrink_the_reservation(self):
        measured = dict(self.old(1), need=(0.5, 0.5), declared_need=(1, 1))
        queued = dict(docker_job(2), need=(0.5, 0.5), declared_need=(1, 1))
        self.assertEqual(self.plan([queued], [RUNNING], 41, budget=BUDGET).start, [2], "0.5 GB measured fits at 41")
        self.assertEqual(self.plan([queued], [RUNNING], 41).start, [], "41 + 0.5 + 8 is over 49")
        self.assertEqual(self.plan([job(3, mem_gb=1)], [measured, RUNNING], 41).start, [],
                         "the running job's measured need leaves the 8 GB held")

    def test_a_memory_wait_that_counts_the_vm_says_so(self):
        VM = dataclasses.replace(BUDGET, docker_vm_gb=8.3)
        first = self.plan([docker_job(1, mem_gb=1)], [RUNNING], 41, budget=VM).waits[1][1]
        self.assertEqual(first, "memory: 41.0 GB used, needs 9.3 GB, target line 49 GB (8.3 GB held for the Docker VM)",
                         "the first docker job's need includes the VM")
        beside = self.plan([job(2, mem_gb=1)], [self.old(1)], 41, budget=VM).waits[2][1]
        self.assertEqual(beside, "memory: 49.3 GB used, needs 1 GB, target line 49 GB (8.3 GB held for the Docker VM)",
                         "the reading counts the VM a running docker job holds")
        plain = self.plan([job(2, mem_gb=9)], [RUNNING], 41, budget=VM).waits[2][1]
        self.assertEqual(plain, "memory: 41.0 GB used, needs 9 GB, target line 49 GB", "no docker job: nothing said")

    def test_a_docker_job_that_declares_nothing_brings_the_vm(self):
        quiet = docker_job(1, cores=0, mem_gb=0)
        self.assertEqual(self.plan([quiet, job(2, mem_gb=1)], [RUNNING], 41).start, [1],
                         "it starts at once, and the VM it brings leaves job 2 without room: 41 + 8 + 1 is over 49")
        self.assertEqual(self.plan([job(2, mem_gb=1)], [RUNNING], 41).start, [2])
        both = self.plan([quiet, docker_job(2, cores=0, mem_gb=0), docker_job(3, mem_gb=1)], [RUNNING], 38)
        self.assertEqual(both.start, [1, 2, 3], "38 + 8 (once) + 1 = 47")

    def test_this_job_needs_is_taken_after_the_device_trim_with_the_vm(self):
        kinds = dict(BUDGET.devices, phone2=jx.job_devices.DeviceKind("phone2", cap=1, cores=1, mem_gb=2, optional=True))
        budget = dataclasses.replace(self.VM, devices=kinds)
        ahead = job(1, mem_gb=8, queued_at=NOW - 300)
        queued = docker_job(2, mem_gb=1, devices={"phone2": 1})
        result = admission.plan([ahead, queued], [RUNNING], host(cpu=10, mem=42), budget, NOW, {}, pool={"phone2": 0})
        self.assertEqual(result.waits[1][0], "memory")
        self.assertIn("this job needs 9 GB;", result.waits[2][1] + ";", "1 GB, the VM's 8, and no phone it was not granted")

    def test_the_stop_line_class_counts_it_against_the_stop_line(self):
        landing = docker_job(1, cls="landing", mem_gb=1)
        self.assertEqual(self.plan([landing], [RUNNING], 42).start, [1], "42 + 9 is the stop line 51")
        self.assertEqual(self.plan([landing], [RUNNING], 43).start, [])


class AdmitTest(unittest.TestCase):
    """`admit` is the one admission call. It sizes the jobs by the measured needs it is given, plans
    and names each start's claim note."""

    def admit(self, queued, running=(), reading=None, budget=BUDGET, **more):
        return admission.admit(list(queued), list(running), reading if reading is not None else host(cpu=10, mem=45), budget,
                        NOW, {}, **more)

    def test_a_job_the_planner_starts_starts_with_the_plans_own_answer(self):
        queued = [job(1, cores=2, mem_gb=4)]
        planned = admission.plan(list(queued), [RUNNING], host(), BUDGET, NOW, {})
        result = admission.admit(list(queued), [RUNNING], host(), BUDGET, NOW, {})
        self.assertEqual((result.start, result.waits, result.grants, result.counted),
                         (planned.start, planned.waits, planned.grants, planned.counted))
        self.assertEqual(result.notes, {1: None})

    def test_each_start_carries_the_claim_note_of_the_rule_that_started_it(self) -> None:
        result = self.admit([job(1)], reading=host(cpu=100))  # nothing runs and the CPU is full: the one-job rule
        self.assertEqual((result.start, result.notes), ([1], {1: job_needs.ONE_JOB_NOTE}))
        result = self.admit([job(1, mem_gb=8)])  # 45 + 8 is over the target line 49: the idle rule starts it
        self.assertEqual((result.start, result.notes), ([1], {1: job_needs.IDLE_NOTE}))
        result = self.admit([job(1, cores=4), job(2, cores=1)], running=[RUNNING], reading=host(cpu=60))  # 6 of 8 cores busy, job 1 needs 4
        self.assertEqual((result.start, result.notes), ([2], {2: "passed blocked job 1 (the 1-core pass)"}))

    def test_jobs_are_sized_by_the_needs_given_and_the_note_names_the_measured_need(self):
        queued = [job(1, cores=4, mem_gb=2, meta={"type": "helper-tests"})]
        needs = {job_needs.need_class(queued[0]): job_needs.Need("helper-tests", (4, 2), (3, 3), (3.0, 3.0), 5)}
        result = self.admit(queued, running=[RUNNING], reading=host(cpu=10, mem=5), needs=needs)
        self.assertEqual(result.notes, {1: "admitted at 3 cores and 3 GB, as learned from earlier runs (declared 4 cores, 2 GB)"})

class DockerMetaTest(unittest.TestCase):
    """One helper derives `meta.docker`."""

    def test_the_docker_toolchain_or_the_mark_gives_the_meta(self):
        self.assertEqual(jx.docker_meta({"toolchains": {"docker": {"version": "29"}, "jdk": {}}}), {"docker": True})
        self.assertEqual(jx.docker_meta({"docker": True, "needs": {}}), {"docker": True})
        plain: list = [{}, {"toolchains": None}, {"toolchains": {"jdk": {}}}, {"docker": False}]
        for entry in plain:
            self.assertEqual(jx.docker_meta(entry), {}, entry)
        self.assertTrue(host_budget.declares_docker({"meta": jx.docker_meta({"docker": True})}))


class DockerVmReadTest(unittest.TestCase):
    """The Executor reads the VM's configured memory (`docker info`) and hands the planner a budget that holds it."""

    def read(self, out="8318976000\n", code=0):
        done = subprocess.CompletedProcess(["docker"], code, stdout=out, stderr="")
        return host_budget.read_docker_vm_gb(run=lambda *a, **k: done)

    def executor(self):
        self.now = NOW
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        one = jx.Executor(jx.Store(Path(folder.name) / "jobs"), read=lambda: host(), budget=BUDGET, clock=lambda: self.now)
        self.addCleanup(one.close)
        return one

    def test_docker_info_memtotal_is_read_in_gb(self):
        self.assertEqual(self.read(), 8.318976)
        for bad in (dict(out=""), dict(out="n/a"), dict(out="0"), dict(out="8318976000", code=1)):
            self.assertIsNone(self.read(**bad), bad)

    def test_a_missing_docker_or_a_timeout_reads_none(self):
        def broken(*args, **kwargs):
            raise FileNotFoundError("docker")

        def slow(*args, **kwargs):
            raise subprocess.TimeoutExpired("docker", 10)
        self.assertIsNone(host_budget.read_docker_vm_gb(run=broken))
        self.assertIsNone(host_budget.read_docker_vm_gb(run=slow))

    def test_the_budget_holds_the_vm_size_while_a_docker_job_is_live(self):
        executor = self.executor()
        with unittest.mock.patch.object(executor_loop, "read_docker_vm_gb", return_value=8.3) as read:
            self.assertEqual(executor.docker_budget([job(1)], BUDGET).docker_vm_gb, 0)
            read.assert_not_called()
            self.assertEqual(executor.docker_budget([job(1), docker_job(2)], BUDGET).docker_vm_gb, 8.3)
            self.assertEqual(executor.docker_budget([docker_job(2), docker_job(3)], BUDGET).docker_vm_gb, 8.3)
            self.assertEqual(read.call_count, 1, "read once, then kept until it is old")
            self.now += executor_loop.NEED_REFRESH_SECONDS
            executor.docker_budget([docker_job(2)], BUDGET)
            self.assertEqual(read.call_count, 2)

    def test_an_unreadable_size_warns_once_and_falls_back_to_the_declared_memory(self):
        executor = self.executor()
        err = io.StringIO()
        with unittest.mock.patch.object(executor_loop, "read_docker_vm_gb", return_value=None), contextlib.redirect_stderr(err):
            first = executor.docker_budget([docker_job(1, mem_gb=3), docker_job(2, mem_gb=5)], BUDGET)
            self.now += executor_loop.NEED_REFRESH_SECONDS
            again = executor.docker_budget([docker_job(1, mem_gb=3)], BUDGET)
        self.assertEqual((first.docker_vm_gb, again.docker_vm_gb), (5, 3), "the declared mem_gb of the docker jobs")
        lines = [line for line in err.getvalue().splitlines() if line]
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("warning", lines[0])
        self.assertIn("Docker", lines[0])

    def test_a_failure_after_a_good_read_warns_again(self):
        executor = self.executor()
        err = io.StringIO()
        reads = iter([None, 8.3, None])
        with unittest.mock.patch.object(executor_loop, "read_docker_vm_gb", side_effect=lambda: next(reads)), \
                contextlib.redirect_stderr(err):
            for _ in range(3):
                executor.docker_budget([docker_job(1)], BUDGET)
                self.now += executor_loop.NEED_REFRESH_SECONDS
        self.assertEqual(len([line for line in err.getvalue().splitlines() if line]), 2)


class HostReadingTest(unittest.TestCase):
    def setUp(self):  # the default memory lines (49 and 51 GB) are checked against a host that holds them, not the machine running the test
        patch = unittest.mock.patch.object(job_store, "host_memory_gb", return_value=64.0)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_budget_change_checks_the_default_memory_lines_against_the_host(self):  # the production guard stays
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(job_store, "host_memory_gb", return_value=32.0):
            store = jx.Store(Path(tmp))
            with self.assertRaisesRegex(ValueError, "at most the host's memory, 32.0 GB"):
                store.set_budget({"cpu_target_pct": 90})
            self.assertEqual(store.set_budget({"cpu_target_pct": 90, "target_line_gb": 20, "stop_line_gb": 24})["cpu_target_pct"], [80, 90])

    def test_the_sample_carries_the_one_minute_load_average(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "load.jsonl"
            path.write_text('{"at":"2026-11-12T10:01:00+00:00","cpu_busy":99.5,"mem_used_gb":44.9,"pressure":2,"load1":26.5,"runnable":21.5}\n')
            self.assertEqual((jx.read_host(path).load1, jx.read_host(path).runnable), (26.5, 21.5))
            path.write_text('{"at":"2026-11-12T10:01:00+00:00","cpu_busy":99.5,"load1":"x"}\n')
            self.assertIsNone(jx.read_host(path).load1)

    def rows(self, path, ratios, cores=14, start="2026-11-13T10:00:00+00:00", step=60):
        t0 = jx.parse_stamp(start)
        path.write_text("".join(json.dumps({"at": jx.iso(t0 + i * step), "load1": 3 * r * cores, "cpu_busy": 100,
                                            "runnable": r * cores}) + "\n"
                                for i, r in enumerate(ratios)))
        return t0 + (len(ratios) - 1) * step

    def test_the_cpu_target_budget_reads_1_to_150_percent(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = jx.Store(Path(tmp))
            for stored, want in ((150, 150), (110, 110), (151, 80), (0, 80), (0.5, 80), (1, 1)):
                with self.subTest(stored=stored):
                    (Path(tmp) / "budget.json").write_text(json.dumps({"cpu_target_pct": stored}))
                    self.assertEqual(store.budget().cpu_target_pct, want)
            store.set_budget({"cpu_target_pct": 150})
            self.assertEqual(store.budget().cpu_target_pct, 150)
            with self.assertRaises(ValueError):
                store.set_budget({"cpu_target_pct": 151})

    def test_measured_needs_are_on_until_the_owner_switches_them_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = jx.Store(Path(tmp))
            self.assertTrue(store.budget().measured_needs)
            (Path(tmp) / "budget.json").write_text(json.dumps({"measured_needs": "no"}))
            self.assertTrue(store.budget().measured_needs, "a value that is not true or false is ignored")
            self.assertEqual(store.set_budget({"measured_needs": False}), {"measured_needs": [True, False]})
            self.assertFalse(store.budget().measured_needs)
            for bad in (0, "off", None):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    store.set_budget({"measured_needs": bad})

    def test_a_sample_with_the_top_cpu_key_is_read_as_before(self):  # admission reads it
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "load.jsonl"
            top = ',"top_cpu":[{"g":"backend","cpu":812.5,"n":14},{"g":"agent-sessions","cpu":93.2,"n":9}]'
            path.write_text('{"at":"2026-11-12T10:00:00+00:00","cpu_busy":10,"mem_used_gb":30,"pressure":1}\n'
                            '{"at":"2026-11-12T10:01:00+00:00","cpu_busy":99.5,"mem_used_gb":44.9,"pressure":2%s}\n' % top)
            reading = jx.read_host(path)
            self.assertEqual((reading.cpu_busy_pct, reading.mem_used_gb, reading.pressure), (99.5, 44.9, 2))
            self.assertEqual(reading.at, jx.parse_stamp("2026-11-12T10:01:00+00:00"))

    def test_the_last_load_sample_is_the_reading(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "load.jsonl"
            path.write_text('{"at":"2026-11-12T10:00:00+00:00","cpu_busy":10,"mem_used_gb":30,"pressure":1}\n'
                            '{"at":"2026-11-12T10:01:00+00:00","cpu_busy":99.5,"mem_used_gb":44.9,"pressure":2}\n')
            reading = jx.read_host(path)
            self.assertEqual((reading.cpu_busy_pct, reading.mem_used_gb, reading.pressure), (99.5, 44.9, 2))
            self.assertEqual(reading.at, jx.parse_stamp("2026-11-12T10:01:00+00:00"))

    def test_the_15_second_reading_beside_the_load_log_is_the_reading_while_it_is_the_newer(self):
        self.assertEqual(host_budget.READING_NAME, "load-now.json")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "load.jsonl"
            light = path.with_name(host_budget.READING_NAME)
            path.write_text('{"at":"2026-11-13T21:57:00+00:00","cpu_busy":77.1,"mem_used_gb":38,"pressure":1,"load1":16}\n')
            self.assertEqual(jx.read_host(path).cpu_busy_pct, 77.1, "with no reading file the minute sample reads as before")
            light.write_text('{"at":"2026-11-13T21:57:15+00:00","cpu_busy":56.4,"mem_used_gb":37.5,"pressure":2,"load1":12.5}')
            reading = jx.read_host(path)
            self.assertEqual((reading.at, reading.cpu_busy_pct, reading.mem_used_gb, reading.pressure, reading.load1),
                             (jx.parse_stamp("2026-11-13T21:57:15+00:00"), 56.4, 37.5, 2, 12.5))
            light.write_text('{"at":"2026-11-13T21:56:45+00:00","cpu_busy":10}')
            self.assertEqual(jx.read_host(path).cpu_busy_pct, 77.1, "an older reading loses to the newer minute sample")
            light.write_text('{"at":"2026-11-13T21:57:30+00:00","cpu_bu')
            self.assertEqual(jx.read_host(path).cpu_busy_pct, 77.1, "a torn reading file is no reading")
            path.unlink()
            light.write_text('{"at":"2026-11-13T21:57:30+00:00","cpu_busy":50}')
            self.assertEqual(jx.read_host(path).cpu_busy_pct, 50)

    def test_a_torn_last_line_falls_back_to_the_last_parseable_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "load.jsonl"
            path.write_text('{"at":"2026-11-12T10:01:00+00:00","cpu_busy":40,"mem_used_gb":44.9,"pressure":1}\n'
                            '{"at":"2026-11-12T10:02:00+00:00","cpu_bu')
            reading = jx.read_host(path)
            self.assertEqual((reading.cpu_busy_pct, reading.mem_used_gb), (40, 44.9))

    def test_a_missing_or_broken_sample_is_no_reading(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "load.jsonl"
            self.assertIs(jx.read_host(path), jx.NO_HOST)
            path.write_text("not json\n")
            self.assertIs(jx.read_host(path), jx.NO_HOST)


# Stands in for the python an Executor starts its supervisors and build holders with: the same job_executor.main, polling
# every 0.05 s instead of every second. argv[1] is the script the Executor passes, which it replaces.
SHORT_POLL = """#!%s
import sys
sys.path.insert(0, %r)
import job_executor
import supervisor
supervisor.SUPERVISOR_POLL_SECONDS = 0.05
sys.exit(job_executor.main(sys.argv[2:]))
"""


class StoreCase(unittest.TestCase):
    """A temporary store, an executor over it with a fixed reading, and real processes."""

    def setUp(self) -> None:
        patch = unittest.mock.patch.object(job_store, "host_memory_gb", return_value=64.0)  # not the machine running the test
        patch.start()
        self.addCleanup(patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "jobs"
        self.store = jx.Store(self.dir)
        self.reading = host(cpu=0, mem=0, at=time.time())
        support.hold_store(self, self.store)
        self.executors: list = []
        self.addCleanup(self.end_processes)
        self.short_poll = Path(self.tmp.name) / "short-poll"
        self.short_poll.write_text(SHORT_POLL % (sys.executable, str(RUNNER)))
        self.short_poll.chmod(0o700)

    def executor(self) -> Any:
        one = jx.Executor(self.store, read=lambda: self.reading, budget=BUDGET, python=str(self.short_poll))
        self.executors.append(one)
        return one

    def end_processes(self):
        """End every process the test started and wait for it, within END_WAIT_SECONDS, before the folder goes: a
        supervisor a pass started may not have recorded its pid yet, and one still running writes the store."""
        def kill_recorded():
            for row in self.store.jobs():
                for pid in filter(None, (row.get("pgid"), row.get("pid"))):
                    for kill in (os.killpg, os.kill):
                        with contextlib.suppress(OSError):
                            kill(pid, signal.SIGKILL)
        kill_recorded()
        supervisors = [child for one in self.executors for child in one.children]
        for child in supervisors:  # its own session: its pid is its group
            with contextlib.suppress(OSError):
                os.killpg(child.pid, signal.SIGKILL)
        end = time.time() + END_WAIT_SECONDS
        for child in supervisors:
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(max(end - time.time(), 0.1))
        kill_recorded()  # a command group its supervisor recorded before it was killed
        groups = {row["pgid"] for row in self.store.jobs() if row.get("pgid")}
        while groups and time.time() < end:
            groups = {g for g in groups if alive(g)}
            if groups:
                time.sleep(0.05)
        for one in self.executors:
            one.close()
        left = [child.pid for child in supervisors if child.poll() is None] + sorted(groups)
        self.assertEqual(left, [], "processes still run %g s after the kill, and would write the store" % END_WAIT_SECONDS)

    def occupy(self, executor):
        """Start a long job that declares a core, so the one-job rule starts no job. A reading taken 30 s ahead
        holds it in the measurement, so it is not young."""
        self.reading = host(cpu=0, mem=0, at=time.time())
        number = self.submit(["/bin/sh", "-c", "sleep 60"], cores=1, mem_gb=0)
        self.assertEqual(executor.pass_once(), [number])
        return number

    def submit(self, command, **needs):
        needs.setdefault("priority", "checks")
        needs.setdefault("cores", 1)
        needs.setdefault("mem_gb", 1)
        return self.store.submit(command, **needs)

    def until(self, check, timeout=15.0, executor=None):
        end = time.time() + timeout
        while time.time() < end:
            if executor is not None:
                executor.pass_once()
            value = check()
            if value:
                return value
            time.sleep(0.1)
        self.fail("timed out")


class DockerPassTest(StoreCase):
    def test_a_pass_plans_with_the_reservation_of_a_queued_docker_job(self):
        executor = self.executor()
        self.submit(["true"], cores=0, mem_gb=1, meta={"docker": True, "type": "check"})
        with unittest.mock.patch.object(executor_loop, "read_docker_vm_gb", return_value=8.0), \
                unittest.mock.patch.object(admission, "plan", wraps=admission.plan) as planned:
            executor.pass_once()
        self.assertEqual(planned.call_args.args[3].docker_vm_gb, 8.0)


class StoreConnectionTest(StoreCase):
    """A Store made with `keep` holds one connection per thread, so a pass rebuilds no `-shm`; any other closes after each call."""

    def setUp(self):
        super().setUp()
        self.store = jx.Store(self.dir, keep=True)
        self.addCleanup(self.store.close)

    def test_a_store_without_keep_leaves_no_connection_open_after_a_read_or_a_transaction(self):
        plain = jx.Store(self.dir)
        with unittest.mock.patch.object(jx.sqlite3, "connect", wraps=sqlite3.connect) as opened:
            with plain.reading() as read:
                read.execute("SELECT 1")
            with plain.transaction() as con:
                con.execute("SELECT 1")
        self.assertEqual(opened.call_count, 2)
        self.assertIsNone(getattr(plain.local, "con", None))
        with self.assertRaises(sqlite3.ProgrammingError):
            read.execute("SELECT 1")  # the read's connection is closed
        with self.assertRaises(sqlite3.ProgrammingError):
            con.execute("SELECT 1")  # the transaction's connection is closed

    def test_two_executor_passes_open_at_most_one_connection_on_this_thread(self):
        executor = self.executor()
        self.submit(["true"])
        with unittest.mock.patch.object(jx.sqlite3, "connect", wraps=sqlite3.connect) as opened:
            executor.pass_once()
            executor.pass_once()
        self.assertLessEqual(opened.call_count, 1)

    def test_a_second_process_writes_while_this_one_holds_its_connection(self):
        self.submit(["true"])
        subprocess.run([sys.executable, "-c", "import importlib.util, sys; spec = importlib.util.spec_from_file_location("
                        "'job_executor', sys.argv[1]); jx = sys.modules['job_executor'] = importlib.util.module_from_spec(spec); "
                        "spec.loader.exec_module(jx); "
                        "jx.Store(sys.argv[2]).submit(['true'], priority='checks', cores=1, mem_gb=1)", str(SCRIPT), str(self.dir)],
                       check=True, timeout=60)
        self.assertEqual(len(self.store.jobs()), 2)

    def test_two_threads_of_one_store_use_their_own_connections(self):
        seen = []

        def note():
            with self.store.reading() as con:
                seen.append(con)
        thread = threading.Thread(target=note)
        thread.start()
        thread.join()
        note()
        note()
        self.assertIsNot(seen[0], seen[1])
        self.assertIs(seen[1], seen[2])
        self.store.close()
        note()
        self.assertIsNot(seen[2], seen[3])

    @unittest.skipUnless(sys.platform == "darwin", "the process's disk bytes are read through macOS's libproc")
    def test_sorting_the_finished_runs_writes_no_temp_file(self):
        """The measured needs' ORDER BY over 7 days of finished runs spilled its sort to temp files once it
        outgrew sqlite's cache, about 21 GB an hour of the live daemon's own writes."""
        now = time.time()
        with self.store.transaction() as con:
            con.executemany("INSERT INTO jobs (command, cwd, env, priority, cores, mem_gb, resources, after, submitter, machine,"
                            " state, attempt, queued_at, started_at, finished_at, added_by, meta) VALUES ('[\"true\"]', '/', '{}',"
                            " 'checks', 1, 1, '{}', '[]', 'test', 'm', 'succeeded', 1, ?, ?, ?, '{}', ?)",
                            [(now - 100 - i, now - 90 - i, now - i, json.dumps({"pad": "x" * 8192})) for i in range(600)])
        reader = job_sample.LibProc()

        def written():
            reader.cpu(os.getpid())
            return reader.last_io[1]
        before = written()
        self.assertEqual(len(self.store.finished_runs(now - job_needs.NEED_DAYS * 86400)), 600)
        self.assertLess(written() - before, 1 << 20)  # the spilled sort wrote about the 5 MB of rows it sorted


class LiveStoreGuardTest(StoreCase):
    """A helper run never opens the default store."""

    def test_a_helper_run_refuses_to_open_the_default_store_for_writing(self):
        self.dir = Path(self.tmp.name) / "default"
        with unittest.mock.patch.dict(os.environ, {job_store.HELPER_RUN_ENV: "1"}), unittest.mock.patch.object(job_store, "STORE_DIR", self.dir):
            with self.assertRaises(jx.StoreError) as raised:
                jx.Store().jobs()
            self.assertIn("FACCI_JOB_STORE", str(raised.exception))
            jx.Store(Path(self.tmp.name) / "other").jobs()  # a store of its own is fine
        self.assertFalse((self.dir / "jobs.sqlite").exists())


class StoreTest(StoreCase):
    def test_a_submitted_job_is_queued_with_its_record(self):
        number = self.submit(["true"], priority="landing", cores=2, mem_gb=3, resources={"phone": 1}, cancel_key="pr-7@abc",
                             submitter="nightly", cwd="/tmp")
        record = self.store.job(number)
        self.assertEqual(record["state"], "queued")
        self.assertEqual((record["priority"], record["cores"], record["mem_gb"]), ("landing", 2, 3))
        self.assertEqual(record["resources"], {"phone": 1})
        self.assertEqual((record["cancel_key"], record["submitter"], record["cwd"]), ("pr-7@abc", "nightly", "/tmp"))
        self.assertEqual(record["command"], ["true"])
        self.assertIsNotNone(record["queued_at"])
        self.assertTrue(record["machine"])

    def test_a_submission_the_store_cannot_run_is_refused(self):
        for needs, words in ((dict(priority="urgent"), "class"), (dict(after=[999]), "999"),
                             (dict(cores=-1), "cores"), (dict(parent=999), "999")):
            with self.subTest(needs=needs), self.assertRaises(ValueError) as caught:
                self.submit(["true"], **needs)
            self.assertIn(words, str(caught.exception))

    def test_nesting_stops_at_two_levels(self):
        root = self.submit(["true"])
        child = self.store.submit(["true"], parent=root)
        self.assertEqual(self.store.job(child)["priority"], "child")
        with self.assertRaises(ValueError):
            self.submit(["true"], parent=child)

    def test_a_child_takes_the_higher_of_the_class_given_and_the_child_class(self):
        for parent_class in ("checks", "maintenance"):
            with self.subTest(parent=parent_class):
                parent = self.submit(["true"], priority=parent_class)
                self.assertEqual(self.store.job(self.store.submit(["true"], parent=parent))["priority"], "child")
        parent = self.submit(["true"], priority="worker")
        for given, expected in (("landing", "landing"), ("checks", "child"), ("maintenance", "child")):
            with self.subTest(given=given):
                child = self.store.submit(["true"], priority=given, parent=parent)
                self.assertEqual(self.store.job(child)["priority"], expected)

    def test_a_new_job_waits_for_the_executors_next_pass(self):
        record = self.store.job(self.submit(["true"]))
        self.assertEqual((record["wait_kind"], record["wait_reason"]), ("pending", "waiting for the executor's next pass"))

    def test_a_job_whose_start_fails_drops_its_old_reason_for_the_pending_one(self):
        executor = self.executor()
        self.occupy(executor)
        self.reading = host(cpu=85, at=time.time() + 30)
        number = self.submit(["true"])
        executor.pass_once()
        self.assertEqual(self.store.job(number)["wait_kind"], "cpu")
        self.reading = host(cpu=0, mem=0, at=time.time() + 30)
        self.store.make_dir(self.store.locks)
        fd = os.open(self.store.lock_path(number), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another holder: the start fails
        self.assertEqual(executor.pass_once(), [])
        record = self.store.job(number)
        self.assertEqual((record["state"], record["wait_kind"], record["wait_reason"]),
                         ("queued", "pending", "waiting for the executor's next pass"))

    def test_the_supervisor_outlives_a_store_error_and_records_the_finish(self):
        number = self.submit(["true"])
        attempt = self.store.claim(number)
        child = os.fork()  # the supervisor's own process, as the executor would start it
        if child == 0:
            code = 3
            try:
                store = OnceLockedStore(jx.Store(self.dir), "finish")
                code = 0 if jx.supervise(store, number, attempt) == 0 and store.raised == ["finish"] else 4
            finally:
                os._exit(code)
        self.assertEqual(os.waitpid(child, 0)[1], 0)
        self.assertEqual((self.store.job(number)["state"], self.store.job(number)["exit_code"]), ("succeeded", 0))

    def test_meta_is_kept_with_the_job(self):
        tags = {"job_type": "backend", "repo": "acme/shop", "head": "abc"}
        self.assertEqual(self.store.job(self.submit(["true"], meta=tags))["meta"], tags)
        self.assertEqual(self.store.job(self.submit(["true"]))["meta"], {})

    def test_a_reader_of_a_current_store_does_not_wait_for_a_writer(self):
        number = self.submit(["true"])
        writer = sqlite3.connect(str(self.dir / "jobs.sqlite"), isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        began = time.monotonic()
        self.assertEqual(jx.Store(self.dir).job(number)["state"], "queued")
        self.assertLess(time.monotonic() - began, 2)
        writer.execute("ROLLBACK")

    def test_a_dangling_symlink_store_fails_with_a_clear_message(self):
        link = Path(self.tmp.name) / "gone"
        link.symlink_to(Path(self.tmp.name) / "missing")
        out = subprocess.run([sys.executable, str(SCRIPT), "--store", str(link), "list"], capture_output=True,
                             text=True, timeout=30)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("error:", out.stderr)
        self.assertNotIn("Traceback", out.stderr)

    def test_no_public_read_or_file_holds_the_environment_and_a_finished_job_drops_it(self):
        secret = "this-value-is-never-shown"
        executor = self.executor()
        number = self.submit(["true"], env=dict(os.environ, JOB_SECRET=secret))
        self.assertNotIn(secret, json.dumps(self.store.job(number)))
        self.assertNotIn(secret, json.dumps(self.store.jobs()))
        self.assertIn("JOB_SECRET", self.store.job(number)["env_keys"])
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)
        for listing in (["list", "--all", "--json"], ["show", str(number), "--json"]):
            out = subprocess.run([sys.executable, str(SCRIPT), "--store", str(self.dir), *listing],
                                 capture_output=True, text=True, timeout=30)
            self.assertNotIn(secret, out.stdout + out.stderr)
        with self.store.reading() as con:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for path in self.dir.rglob("*"):
            if path.is_file():
                with self.subTest(path=path.name):
                    self.assertNotIn(secret.encode(), path.read_bytes())
                    self.assertEqual(path.stat().st_mode & 0o077, 0, oct(path.stat().st_mode))
        self.assertEqual(self.dir.stat().st_mode & 0o077, 0)


class OldStoreTest(StoreCase):
    """A store an earlier version of this executor wrote, with fields a caller may set (tests/store_1001.sql): a Mac holds such jobs when it is updated."""

    def test_its_jobs_are_listed_in_order_and_run(self):
        self.dir = Path(self.tmp.name) / "old"
        self.store = jx.Store(self.dir)
        self.store.make_dir(self.dir)
        with contextlib.closing(sqlite3.connect(str(self.dir / "jobs.sqlite"))) as con:
            con.executescript((HERE / "store_1001.sql").read_text())
        (self.dir / "budget.json").write_text(json.dumps({"cpu_count": 10, "workers_at_once": 3, "reviews_at_once": 2, "resources": {"worker": 5}}))
        self.assertEqual(self.store.budget().cpu_count, 10, "a setting an older version kept is passed over")
        rows = {row["id"]: row for row in self.store.jobs()}
        self.assertEqual([rows[n]["state"] for n in range(1, 9)], ["succeeded"] + ["queued"] * 5 + ["succeeded", "running"])
        self.assertEqual((rows[2]["ticket"], rows[5]["ticket"], rows[6]["ticket"]), ("o/r#7", "o/r#7", "o/r#8"))
        self.assertFalse(rows[6]["raised"], "a ticket's mark is read no more")
        self.assertEqual([job["id"] for job in jx.start_order([rows[n] for n in range(2, 7)])], [2, 3, 5, 6, 4])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for args in (["list", "--all"], ["show", "4", "--json"], ["show", "7"]):
                self.assertEqual(jx.main(["--store", str(self.dir)] + args), 0, args)
        self.assertIn("6 queued", out.getvalue())
        executor = self.executor()
        self.until(lambda: {job["state"] for job in self.store.jobs()} == {"succeeded"}, executor=executor)
        self.assertEqual(jx.job_log_text(self.store.job(4)["log"]), "ran\n")
        self.assertEqual([job["id"] for job in self.store.jobs()], list(range(1, 9)))


class RaisedTest(StoreCase):
    """The raised mark: at submit, by a job's id, on a child, lowered."""

    def raised(self, number):
        return self.store.job(number)["raised"]

    def test_a_job_is_normal_by_default_and_a_session_raises_it_at_submit(self):
        plain = self.submit(["true"])
        raised = self.submit(["true"], raised=True, submitter="session")
        self.assertFalse(self.raised(plain))
        record = self.store.job(raised)
        self.assertTrue(record["raised"])
        self.assertEqual(record["raised_by"], "session")
        self.assertIsNotNone(record["raised_at"])
        self.assertIn("raised", [e["kind"] for e in self.store.events(raised)])

    def test_a_mark_on_a_finished_job_is_refused(self):
        number = self.submit(["true"])
        self.store.cancel(job_id=number)
        with self.assertRaises(ValueError) as caught:
            self.store.mark(True, job_id=number)
        self.assertIn("finished", str(caught.exception))

    def test_a_child_goes_by_its_own_mark_then_by_its_parents(self):
        parent, plain = self.submit(["true"], raised=True), self.submit(["true"])
        children = [self.store.submit(["true"], parent=n) for n in (parent, plain)]
        self.assertEqual([self.raised(n) for n in children], [True, False])
        self.store.mark(True, job_id=plain)  # raised later: the existing child follows
        self.store.mark(False, job_id=parent)
        self.assertEqual([self.raised(n) for n in children], [False, True])
        self.assertTrue(self.raised(self.store.submit(["true"], parent=parent, raised=True)))

    def test_a_ticket_is_a_label_a_job_keeps_and_its_child_takes(self):
        parent = self.submit(["true"], ticket="acme/shop#7")
        child = self.store.submit(["true"], parent=parent)
        self.assertEqual([self.store.job(n)["ticket"] for n in (parent, child)], ["acme/shop#7"] * 2)
        self.store.mark(True, job_id=parent)
        self.assertFalse(self.raised(self.submit(["true"], ticket="acme/shop#7")), "a mark is one job's, never a ticket's")
        for bad in ("7", "#7", "repo#x", "a/b#0", "a b/c#1"):
            with self.subTest(ticket=bad), self.assertRaisesRegex(ValueError, "owner/repo#N"):
                self.submit(["true"], ticket=bad)

    def test_a_mark_on_a_missing_job_names_it(self):
        with self.assertRaisesRegex(ValueError, "99"):
            self.store.mark(True, job_id=99)

    def test_a_child_of_a_landing_job_is_in_its_parents_class(self):
        for parent_class in ("landing",):
            parent = self.submit(["true"], priority=parent_class)
            for given in (None, "checks", "worker"):
                with self.subTest(parent=parent_class, given=given):
                    child = self.store.submit(["true"], parent=parent, priority=given)
                    self.assertEqual(self.store.job(child)["priority"], parent_class)

    def test_lowering_a_job_returns_it_to_its_place_by_age(self):
        older = self.submit(["true"], priority="worker")
        raised = self.submit(["true"], priority="maintenance", raised=True)
        newer = self.submit(["true"], priority="checks")

        def order():
            return [j["id"] for j in sorted(self.store.jobs(states=("queued",)), key=start_order.order_key)]
        self.assertEqual(order(), [raised, older, newer])
        self.store.mark(False, job_id=raised, by="owner")
        self.assertEqual(order(), [older, raised, newer])
        record = self.store.job(raised)
        self.assertEqual((record["raised"], record["raised_by"]), (False, "owner"))
        self.assertEqual([e["kind"] for e in self.store.events(raised)][-1], "lowered")

    def test_the_executor_starts_a_raised_job_submitted_behind_waiting_normal_jobs_first(self):
        executor = self.executor()
        self.occupy(executor)
        self.reading = host(cpu=85, at=time.time() + 30)
        waiting = [self.submit(["/bin/sh", "-c", "sleep 30"], priority=cls, cores=1, mem_gb=0)
                   for cls in ("child", "checks", "worker")]  # a `landing` job would be place 1
        raised = self.submit(["/bin/sh", "-c", "sleep 30"], priority="maintenance", cores=1, mem_gb=0, raised=True)
        executor.pass_once()
        self.assertEqual([self.store.job(n)["state"] for n in waiting + [raised]], ["queued"] * 4)
        self.reading = host(cpu=65, at=time.time() + 30)  # 6.5 of 8 cores: room for one, whose own core then counts
        self.assertEqual(executor.pass_once(), [raised])


class AdmissionRulesTest(StoreCase):
    """The executor's pass with the one-job rule and test runs sized from their record."""

    def claimed(self, number):
        return [e["detail"] for e in self.store.events(number) if e["kind"] == "claimed"]

    def test_on_a_full_reading_the_one_job_rule_starts_two_jobs_a_minute_and_the_third_starts_by_the_idle_rule(self):
        # with nothing running the cap does not hold the next job
        self.assertEqual((admission.READING_STARTS, executor_loop.READING_STARTS_SECONDS), (2, 60))
        executor = jx.Executor(self.store, read=lambda: self.reading, budget=BUDGET)
        self.executors.append(executor)
        self.reading = host(cpu=100, at=time.time())
        numbers = [self.submit(["true"]) for _ in range(3)]
        states = lambda: [self.store.job(n)["state"] for n in numbers]  # noqa: E731
        self.until(lambda: states() == ["succeeded"] * 3, executor=executor)
        self.assertTrue(all("started by the one-job rule" in self.claimed(n)[0] for n in numbers[:2]))
        self.assertIn(job_needs.IDLE_NOTE, self.claimed(numbers[2])[0])
        self.assertNotIn("one-job rule", self.claimed(numbers[2])[0])

    def test_a_waiting_job_starts_at_the_next_15_second_reading_after_room_appears(self):
        """Seen on a real Mac: 7.9 of 14 cores busy, a job started since the sample counted on top of it (10.8), and a
        4-core job waited 96 s for the next minute sample. With a reading every 15 s it starts on the next one."""
        logs = Path(self.tmp.name) / "logs"
        logs.mkdir()
        load = logs / "load.jsonl"
        t = time.time()
        clock = [t]
        budget = host_budget.Budget(cpu_count=14, cpu_target_pct=100, target_line_gb=49, stop_line_gb=51)
        executor = jx.Executor(self.store, budget=budget, load_path=load, clock=lambda: clock[0])
        self.executors.append(executor)

        def sample(target, at, busy_cores):
            row = {"at": jx.iso(at), "cpu_busy": round(busy_cores / 14 * 100, 2), "mem_used_gb": 30, "pressure": 1}
            target.write_text(json.dumps(row) + "\n")
        sample(load, t - 10, 7.9)  # the minute sample
        young = self.submit(["/bin/sh", "-c", "sleep 60"], cores=2.9, mem_gb=0)
        self.assertEqual(executor.pass_once(), [young])
        waiting = self.submit(["/bin/sh", "-c", "sleep 60"], cores=4, mem_gb=0)
        clock[0] = t + 1
        self.assertEqual(executor.pass_once(), [])
        self.assertIn("CPU: 10.8 of 14.0 cores busy, needs 4", self.store.job(waiting)["wait_reason"])
        sample(load.with_name(host_budget.READING_NAME), t + 5, 7.9)  # 15 s on: the started job is still young
        clock[0] = t + 6
        self.assertEqual(executor.pass_once(), [])
        sample(load.with_name(host_budget.READING_NAME), t + 20, 9.0)  # the next reading measures the started job: room for 4
        clock[0] = t + 21
        self.assertEqual(executor.pass_once(), [waiting], "it starts on the reading after room appears, 15 s later")

    def test_with_only_the_minute_sample_the_job_waits_for_the_next_minute(self):  # the case above
        logs = Path(self.tmp.name) / "logs"
        logs.mkdir()
        load = logs / "load.jsonl"
        t = time.time()
        clock = [t]
        budget = host_budget.Budget(cpu_count=14, cpu_target_pct=100, target_line_gb=49, stop_line_gb=51)
        executor = jx.Executor(self.store, budget=budget, load_path=load, clock=lambda: clock[0])
        self.executors.append(executor)
        load.write_text(json.dumps({"at": jx.iso(t - 10), "cpu_busy": 56.43, "mem_used_gb": 30, "pressure": 1}) + "\n")
        young = self.submit(["/bin/sh", "-c", "sleep 60"], cores=2.9, mem_gb=0)
        self.assertEqual(executor.pass_once(), [young])
        waiting = self.submit(["/bin/sh", "-c", "sleep 60"], cores=4, mem_gb=0)
        clock[0] = t + 21
        self.assertEqual(executor.pass_once(), [], "the minute sample still counts the started job as young")
        self.assertEqual(self.store.job(waiting)["state"], "queued")

    def finished(self, count, cpu_seconds=120.0, peak=0.4, sampled=True, version=None, **needs):
        """`count` finished runs of the `helpers` type, 100 s each, whose whole-job sample is written by this code (or,
        without `sampled`, by code before the attribution fix; with `version`, by the code of that sample version)."""
        now = time.time()
        for n in range(count):
            number = self.submit(["true"], meta={"type": "helpers"}, **needs)
            with self.store.transaction() as con:
                con.execute("UPDATE jobs SET state = 'succeeded', attempt = 1, started_at = ?, launched_at = ?,"
                            " finished_at = ?, cpu_seconds = ?, peak_mem_gb = ? WHERE id = ?",
                            (now - 300 + n, now - 300 + n, now - 200 + n, cpu_seconds, peak, number))
            state = job_sample.JobSample.blank() if sampled else {"cpu_seconds": 0.0, "peak_bytes": 0, "seen": {}, "inside": []}
            if version is not None:
                state["v"] = version
            self.store.write_sample(number, 1, state)

    def test_a_job_type_is_admitted_at_its_measured_need_and_its_record_keeps_the_declaration(self):
        self.finished(5, cores=4, mem_gb=6)  # 1.2 cores and 0.4 GB each, planned as learned whatever is declared (learned_needs)
        executor = self.executor()
        self.reading = host(cpu=0, mem=44, at=time.time())  # 44 + 6 declared is over the target line 49
        number = self.submit(["true"], cores=4, mem_gb=6, meta={"type": "helpers"})
        self.assertEqual(executor.pass_once(), [number])
        self.assertIn("admitted at 1.2 cores and 0.4 GB, as learned from earlier runs (declared 4 cores, 6 GB)",
                      self.claimed(number)[0])
        record = self.store.job(number)
        self.assertEqual((record["cores"], record["mem_gb"]), (4, 6))

    def test_runs_whose_sample_predates_the_attribution_fix_do_not_count(self):
        self.finished(5, cores=4, mem_gb=6, sampled=False)
        self.assertEqual(self.store.needs(time.time(), BUDGET)[("helpers", 4.0, 6.0, ())].runs, 0)

    def test_runs_measured_by_summed_resident_size_do_not_count(self):
        self.finished(5, cores=4, mem_gb=6, version=2)  # version 2 summed each process's resident size
        self.assertEqual(self.store.needs(time.time(), BUDGET)[("helpers", 4.0, 6.0, ())].runs, 0)
        self.finished(5, cores=4, mem_gb=6)
        self.assertEqual(self.store.needs(time.time(), BUDGET)[("helpers", 4.0, 6.0, ())].runs, 5)

    def test_with_measured_needs_off_the_executor_admits_by_the_declaration(self):
        self.finished(5, cores=4, mem_gb=6)
        self.store.set_budget({"measured_needs": False})
        self.assertFalse(self.store.budget().measured_needs)
        executor = jx.Executor(self.store, read=lambda: self.reading)
        self.executors.append(executor)
        self.occupy(executor)
        self.reading = host(cpu=0, mem=44, at=time.time())
        number = self.submit(["true"], cores=4, mem_gb=6, meta={"type": "helpers"})
        self.assertEqual(executor.pass_once(), [])
        self.assertIn("needs 6 GB", self.store.job(number)["wait_reason"])

    def test_a_start_records_what_admission_counted_as_an_event(self):
        self.finished(5, cores=4, mem_gb=6)
        executor = self.executor()
        clock = [time.time()]  # every pass reads this clock, the occupying one too: no wall-clock gap joins the wait
        executor.clock = lambda: clock[0]
        self.occupy(executor)
        self.reading = host(cpu=75, mem=30, at=clock[0] + 30)  # 7.5 busy cores: the 1.2 counted cores do not fit
        number = self.submit(["true"], cores=4, mem_gb=6, meta={"type": "helpers"})
        executor.pass_once()
        clock[0] += 30
        executor.pass_once()
        self.assertEqual(self.store.job(number)["wait_kind"], "cpu")
        self.reading = host(cpu=40, mem=30, at=clock[0] + 30)
        clock[0] += 10
        self.assertEqual(executor.pass_once(), [number])
        [event] = [e for e in self.store.events(number) if e["kind"] == "admission"]
        self.assertEqual(json.loads(event["detail"]), {
            "cpu_cores": 4.0, "cpu_target": 8.0, "mem_used_gb": 30.0, "cores": 1.2, "mem_gb": 0.4, "need": "measured",
            "cpu_wait_s": 30.0, "mem_wait_s": 0.0, "idle_cpu_wait_s": 0.0, "ahead_wait_s": 0.0,
            "wait_kind": "cpu", "wait_reason": "CPU: 7.5 of 8.0 cores busy, needs 1.2 (80% of 10)"})
        self.assertEqual([(f["cores"], f["need"]) for _, n, f in self.store.admissions(0) if n == number], [(1.2, "measured")])

    def counted_after(self, number, waits_by_pass):
        """The admission figures of job `number` after passes of 20 s that gave it each wait in turn (kind, reason) or none."""
        executor = self.executors[0] if self.executors else self.executor()
        now = time.time()
        executor.waits_at = None
        for i, wait in enumerate(waits_by_pass):
            executor.add_waits({number: wait} if wait else {}, [{"id": number}], 5.0, BUDGET, now + 20 * i)
        return executor.counted({"id": number, "cores": 1, "mem_gb": 1}, None, host(cpu=0, mem=0, at=now), BUDGET, now)

    def test_a_job_held_behind_a_blocked_job_keeps_the_held_seconds_apart_from_its_own_wait(self):
        held = ("cpu", "cpu: 7.5 of 8 cores busy, job 2 needs 4; this job needs 1 cores; held for job 2 ahead")
        figures = self.counted_after(1, [("cpu", "cpu: 7.5 of 8 cores busy"), held, held])
        self.assertEqual((figures["cpu_wait_s"], figures["ahead_wait_s"], figures["wait_kind"]), (40.0, 40.0, "cpu"))
        self.assertIn("job 2", figures["wait_reason"])
        own = self.counted_after(3, [("cpu", "cpu: 7.5 of 8 cores busy"), ("cpu", "cpu: 7.5 of 8 cores busy")])
        self.assertEqual((own["cpu_wait_s"], own["ahead_wait_s"]), (20.0, 0.0))

    def test_a_job_that_never_waited_records_zeros_and_no_kind_and_a_memory_wait_is_as_before(self):
        figures = self.counted_after(1, [])
        self.assertEqual((figures["cpu_wait_s"], figures["ahead_wait_s"], figures["wait_kind"], figures["wait_reason"]), (0.0, 0.0, None, None))
        memory = self.counted_after(2, [("memory", "memory: 50 GB used"), ("memory", "memory: 50 GB used")])
        self.assertEqual((memory["mem_wait_s"], memory["ahead_wait_s"], memory["wait_kind"]), (20.0, 0.0, "memory"))

    def test_a_cpu_wait_under_70_percent_of_the_target_counts_as_capacity_left_idle(self):
        executor = self.executor()
        clock = [time.time()]  # every pass reads this clock, the occupying one too: no wall-clock gap joins the wait
        executor.clock = lambda: clock[0]
        self.occupy(executor)
        self.reading = host(cpu=50, mem=30, at=clock[0] + 30)  # 5 of 8 cores busy, under 70% (5.6), yet 4 do not fit
        number = self.submit(["true"], cores=4, mem_gb=1)
        executor.pass_once()
        clock[0] += 20
        executor.pass_once()
        self.reading = host(cpu=10, mem=30, at=clock[0] + 30)
        clock[0] += 5
        self.assertEqual(executor.pass_once(), [number])
        figures = [f for _, n, f in self.store.admissions(0) if n == number][0]
        self.assertEqual((figures["cpu_wait_s"], figures["idle_cpu_wait_s"], figures["need"]), (20.0, 20.0, "declared"))


class DiskHoldExecutorTest(StoreCase):
    """Each pass reads free space; below 25 GB build jobs wait until 35 GB."""

    def setUp(self):
        super().setUp()
        self.free_gb = [100.0]

    def executor(self) -> Any:
        one = jx.Executor(self.store, read=lambda: self.reading, budget=BUDGET, python=str(self.short_poll),
                          disk_free=lambda: self.free_gb[0] * jx.GIB)
        self.executors.append(one)
        return one

    def build(self):
        return self.submit(["true"], cores=0, mem_gb=0)

    def cleanup(self) -> int:
        return self.submit(self.cleanup_command(), priority="maintenance", meta={"schedule": "cleanup"})

    def cleanup_command(self) -> list:
        """Runs until finish_cleanup has set the free space (at most 30 s)."""
        release = Path(self.tmp.name) / "cleanup-release"
        return ["/bin/sh", "-c", "i=0; while [ ! -e %s ] && [ $i -lt 600 ]; do sleep 0.05; i=$((i+1)); done" % release]

    def finish_cleanup(self, executor: Any, number: int, free_after: float) -> None:
        """The cleanup frees space while it runs, as cleanup.py does; the pass after it ends sees the new figure."""
        self.until(lambda: self.store.job(number)["state"] in ("running", "succeeded"), executor=executor)
        self.free_gb[0] = free_after
        (Path(self.tmp.name) / "cleanup-release").touch()
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)
        executor.pass_once()

    def test_after_a_hold_a_build_waits_at_30_gb_and_starts_at_36_gb_and_a_restart_keeps_the_hold(self):
        self.free_gb[0] = 24
        number = self.build()
        first = self.executor()
        first.pass_once()
        record = self.store.job(number)
        self.assertEqual((record["state"], record["wait_kind"]), ("queued", "disk"))
        self.assertIn("24.0 GB free", record["wait_reason"])
        first.close()
        self.free_gb[0] = 30
        self.executor().pass_once()  # a second executor, as after a restart: the hold is in the store
        record = self.store.job(number)
        self.assertEqual((record["state"], record["wait_kind"]), ("queued", "disk"))
        self.assertIn("30.0 GB free", record["wait_reason"])
        self.free_gb[0] = 36
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=self.executors[-1])

    def test_between_25_and_35_gb_with_no_hold_builds_start(self):
        self.free_gb[0] = 30
        number = self.build()
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=self.executor())

    def test_a_hold_whose_cleanup_frees_3_gb_says_so_once_in_the_log_and_ends_at_36_gb(self):
        self.free_gb[0] = 24
        executor = self.executor()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.finish_cleanup(executor, self.cleanup(), 27)
            executor.pass_once()
            self.free_gb[0] = 30
            executor.pass_once()
        self.assertEqual(err.getvalue().count("the cleanup freed 3.0 GB"), 1, err.getvalue())
        self.free_gb[0] = 36
        executor.pass_once()
        self.assertFalse((self.dir / jx.DISK_HOLD_FILE).exists())

    def scheduled(self) -> Any:
        """An executor whose schedule has a `cleanup` entry, so a new hold queues that job itself."""
        schedule = Path(self.tmp.name) / "schedule.json"
        schedule.write_text(json.dumps([
            {"name": "cleanup", "daily": "04:00", "cores": 1, "mem_gb": 1, "time_limit_s": 600,
             "command": self.cleanup_command()}]))
        one = jx.Executor(self.store, read=lambda: self.reading, budget=BUDGET, disk_free=lambda: self.free_gb[0] * jx.GIB,
                          schedule_path=schedule, python=str(self.short_poll))
        self.executors.append(one)
        return one

    def held_cleanup(self, executor):
        self.free_gb[0] = 24
        executor.pass_once()
        (cleanup,) = self.store.jobs(meta={"schedule": "cleanup"})
        return cleanup["id"]

    def test_a_new_hold_queues_the_schedules_cleanup_once(self):
        one = self.scheduled()
        number = self.held_cleanup(one)
        self.assertEqual(self.store.job(number)["priority"], "maintenance")
        one.pass_once()
        self.assertEqual(len(self.store.jobs(meta={"schedule": "cleanup"})), 1, "a second pass queues none")
        self.assertEqual(json.loads((self.dir / jx.DISK_HOLD_FILE).read_text())["cleanup"], number)

    def test_an_unreadable_disk_keeps_the_last_hold(self):
        self.free_gb[0] = 24
        number = self.build()
        first = self.executor()
        first.pass_once()
        first.close()

        def broken():
            raise OSError("statvfs failed")
        one = jx.Executor(self.store, read=lambda: self.reading, budget=BUDGET, disk_free=broken)
        self.executors.append(one)
        with contextlib.redirect_stderr(io.StringIO()):
            one.pass_once()
        self.assertEqual(self.store.job(number)["wait_kind"], "disk")


class ExecutorTest(StoreCase):

    def test_each_completed_pass_touches_the_pass_file(self):  # what says that the executor is alive
        executor = self.executor()
        marker = self.dir / jx.PASS_FILE
        self.assertFalse(marker.exists())
        executor.pass_once()
        first = marker.stat().st_mtime
        os.utime(marker, (first - 600, first - 600))
        executor.pass_once()
        self.assertGreater(marker.stat().st_mtime, first - 1)

    def test_a_finished_job_keeps_its_times_exit_cpu_seconds_and_peak_memory(self):
        executor = self.executor()
        number = self.submit([sys.executable, "-c", "x = bytearray(30_000_000); sum(range(3_000_000))"])
        record = self.until(lambda: self.store.job(number)["state"] == "succeeded" and self.store.job(number),
                            executor=executor)
        self.assertEqual(record["exit_code"], 0)
        self.assertLessEqual(record["queued_at"], record["started_at"])
        self.assertLessEqual(record["started_at"], record["finished_at"])
        self.assertGreater(record["cpu_seconds"], 0)
        self.assertGreater(record["peak_mem_gb"], 0.02)
        self.assertTrue(Path(record["log"]).is_file())

    def test_a_failing_job_records_its_exit_and_its_log(self):
        executor = self.executor()
        number = self.submit(["/bin/sh", "-c", "echo boom; exit 3"])
        record = self.until(lambda: self.store.job(number)["state"] == "failed" and self.store.job(number),
                            executor=executor)
        self.assertEqual(record["exit_code"], 3)
        self.assertIn("boom", Path(record["log"]).read_text())

    def test_a_job_waits_with_its_reason_and_starts_when_it_clears(self):
        executor = self.executor()
        self.occupy(executor)
        self.reading = host(cpu=85, at=time.time() + 30)  # 8.5 of 8 cores busy
        number = self.submit(["true"], cores=2)
        executor.pass_once()
        record = self.store.job(number)
        self.assertEqual((record["state"], record["wait_kind"]), ("queued", "cpu"))
        self.assertIn("8.5 of 8.0 cores busy", record["wait_reason"])
        self.reading = host(cpu=10, at=time.time() + 30)
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)
        self.assertIsNone(self.store.job(number)["wait_reason"])

    # -- the log prune: Evidence goes after 1 day, the folder after 30 ---------------

    EVIDENCE = ("artifacts/big.bin", "artifacts/DerivedData/x", "artifacts/release/bundle/release/app-release.aab",
                "attempt-1/old.log", "waiter")
    RECORDS = ("log", "sample-1.json", "sample-2.json", "artifacts/result.json", "artifacts/steps.json",
               "artifacts/outcomes.json", "artifacts/receipts.json")
    PACKED = tuple("log.zst" if rel == "log" else rel for rel in RECORDS)  # the Evidence goes, and `log` is packed

    def finished_job(self, **submit):
        """A finished job whose folder holds Evidence and Records files; its record."""
        number = self.store.submit(["true"], priority="checks", cores=0, mem_gb=0, reused={"machine": "test"}, **submit)
        record = self.store.job(number)
        folder = Path(record["log"]).parent
        for rel in self.EVIDENCE + self.RECORDS:
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / rel).write_text("x")
        return record

    def files(self, record):
        folder = Path(record["log"]).parent
        return sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file()) if folder.exists() else None

    def prune_at(self, days, record):
        executor = self.executors[0] if self.executors else self.executor()  # one executor per store
        executor.clock = lambda: record["finished_at"] + days * 86400
        executor.prune_logs()

    def test_a_job_over_a_day_keeps_its_records_and_loses_the_rest(self):
        record = self.finished_job()
        self.prune_at(0.99, record)
        self.assertEqual(self.files(record), sorted(self.EVIDENCE + self.RECORDS), "under a day it is whole")
        self.prune_at(1.01, record)
        self.assertEqual(self.files(record), sorted(self.PACKED))
        self.assertEqual(sorted(p.name for p in (Path(record["log"]).parent / "artifacts").iterdir()),
                         ["outcomes.json", "receipts.json", "result.json", "steps.json"])

    # -- a log is packed into log.zst when its Evidence goes, and job_log_text reads either form ---------------------

    def written_log(self, record, text):
        Path(record["log"]).write_bytes(text)
        return text.decode("utf-8", "replace")

    def test_a_four_day_old_folder_has_log_zst_and_no_log_and_reads_the_same_lines(self):
        record = self.finished_job()
        text = self.written_log(record, b"".join(b"line %d\n" % n for n in range(50_000)) + b"\xff the end\n")
        folder = Path(record["log"]).parent
        plain = (jx.job_log_text(folder), jx.job_log_text(folder, tail=1000))
        self.prune_at(0.99, record)
        self.assertIn("log", self.files(record))
        self.prune_at(4, record)
        self.assertIn("log.zst", self.files(record))
        self.assertNotIn("log", self.files(record))
        self.assertEqual((jx.job_log_text(folder), jx.job_log_text(folder, tail=1000)), plain)
        self.assertEqual(jx.job_log_text(folder).splitlines(), text.splitlines())
        self.assertTrue(plain[1].endswith("\ufffd the end\n"))
        self.assertLess((folder / "log.zst").stat().st_size, len(text) / 5)
        self.assertEqual(jx.public(self.store, self.store.job(record["id"]))["log"], str(folder / "log.zst"))

    def test_a_folder_with_neither_log_raises_file_not_found(self):
        record = self.finished_job()
        Path(record["log"]).unlink()
        with self.assertRaises(FileNotFoundError):
            jx.job_log_text(Path(record["log"]).parent)

    def test_a_python_without_zstd_reads_a_plain_log_and_says_it_cannot_read_log_zst(self):
        record = self.finished_job()
        folder = Path(record["log"]).parent
        with unittest.mock.patch.object(job_logs, "zstd", None):
            self.assertEqual(jx.job_log_text(folder), "x")
        job_logs.pack_log(record["log"])
        with unittest.mock.patch.object(job_logs, "zstd", None), self.assertRaises(OSError) as raised:
            jx.job_log_text(folder)
        self.assertIn("log.zst cannot be read: this Python", str(raised.exception))
        self.assertIn("has no compression.zstd", str(raised.exception))

    @unittest.skipUnless(Path("/usr/bin/python3").exists(), "no system Python")
    def test_the_module_imports_under_the_system_python_and_reads_a_plain_log(self):  # Python 3.9 import-safe
        record = self.finished_job()
        out = subprocess.run(["/usr/bin/python3", "-I", "-c",
                              "import sys; sys.path.insert(0, sys.argv[1]); import job_executor; "
                              "print(job_executor.job_log_text(sys.argv[2]))", str(RUNNER), str(Path(record["log"]).parent)],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual((out.returncode, out.stdout), (0, "x\n"), out.stderr)

    def test_a_log_that_cannot_be_packed_stays_plain_with_one_warning(self):
        record = self.finished_job()
        err = io.StringIO()
        with unittest.mock.patch.object(executor_loop, "pack_log", side_effect=OSError("disk full")), \
                contextlib.redirect_stderr(err):
            self.prune_at(4, record)
        self.assertIn("log", self.files(record))
        self.assertIn("not packed: disk full", err.getvalue())

    def test_a_damaged_log_zst_is_a_failed_read(self):
        record = self.finished_job()
        self.written_log(record, b"".join(b"line %d\n" % n for n in range(20_000)))
        job_logs.pack_log(record["log"])
        packed = Path(record["log"]).parent / "log.zst"
        whole = packed.read_bytes()
        for name, data in (("truncated", whole[:len(whole) // 2]), ("empty", b""), ("no zstd", b"not zstd at all")):
            packed.write_bytes(data)
            for tail in (None, 100):
                with self.subTest(name=name, tail=tail), self.assertRaises(OSError) as raised:
                    jx.job_log_text(record["log"], tail=tail)
                self.assertIn("log.zst cannot be read", str(raised.exception))

    def test_a_pack_that_cannot_write_its_part_leaves_the_log_and_no_packed_file(self):
        record = self.finished_job()
        self.written_log(record, b"the whole log\n")
        folder = Path(record["log"]).parent
        (folder / "log.part").mkdir()  # the part file cannot be opened for writing
        with self.assertRaises(OSError):
            job_logs.pack_log(record["log"])
        self.assertEqual(Path(record["log"]).read_bytes(), b"the whole log\n")
        self.assertFalse((folder / "log.zst").exists())

    def test_a_prune_starts_no_pack_once_its_budget_has_passed(self):
        first, second = self.finished_job(), self.finished_job()
        executor = self.executor()
        executor.clock = lambda: second["finished_at"] + 4 * 86400
        ticks = iter([0.0, 0.0, executor_loop.PACK_SECONDS + 1.0, executor_loop.PACK_SECONDS + 1.0])
        executor.pack_logs(clock=lambda: next(ticks))
        packed = sorted(name for record in (first, second) for name in self.files(record) if name in ("log", "log.zst"))
        self.assertEqual(packed, ["log", "log.zst"], "one pack started, the second waits for the next prune")

    def test_a_log_part_a_crash_left_goes_at_the_next_prune(self):
        record = self.finished_job()
        (Path(record["log"]).parent / "log.part").write_bytes(b"half a pack")
        self.prune_at(4, record)
        self.assertIn("log.zst", self.files(record))
        self.assertNotIn("log.part", self.files(record))

    def test_with_the_zstd_import_failing_the_module_imports_reads_a_plain_log_and_packs_nothing_with_one_warning(self):
        with unittest.mock.patch.dict(sys.modules, {"compression": None}):
            for name in ("job_logs", "supervisor", "executor_loop"):
                del sys.modules[name]
            fresh, logs = importlib.import_module("executor_loop"), importlib.import_module("job_logs")
            self.assertIsNone(logs.zstd)
            store = jx.Store(Path(self.tmp.name) / "other-jobs")
            number = store.submit(["true"], priority="checks", cores=0, mem_gb=0, reused={"machine": "test"})
            record = store.job(number)
            Path(record["log"]).parent.mkdir(parents=True, exist_ok=True)
            Path(record["log"]).write_bytes(b"plain\n")
            self.assertEqual(logs.job_log_text(record["log"]), "plain\n")
            executor = fresh.Executor(store, read=lambda: self.reading, budget=BUDGET)
            try:
                executor.clock = lambda: record["finished_at"] + 4 * 86400
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    executor.prune_logs()
            finally:
                executor.close()
        self.assertEqual(err.getvalue().count("no log is packed"), 1, err.getvalue())
        self.assertEqual(sorted(p.name for p in Path(record["log"]).parent.iterdir()), ["log"])

    def test_a_supervised_job_past_the_cap_keeps_its_exit_record_and_its_last_line(self):
        # The real supervise, in a child as the executor starts it, with the cap at 100 KB + 100 KB for the test.
        script = ("import os, sys\nline = b'y' * 1023 + b'\\n'\nfor _ in range(1024): os.write(1, line)\n"
                  "os.write(1, b'LAST LINE\\n'); sys.exit(7)")
        number = self.submit([sys.executable, "-c", script], cores=0, mem_gb=0)
        attempt = self.store.claim(number)
        child = os.fork()
        if child == 0:
            code = 3
            try:
                with unittest.mock.patch.multiple(supervisor, LOG_HEAD_BYTES=100_000, LOG_TAIL_BYTES=100_000):
                    code = jx.supervise(jx.Store(self.dir), number, attempt)
            finally:
                os._exit(code)
        self.assertEqual(os.waitpid(child, 0)[1], 0)
        record = self.store.job(number)
        self.assertEqual((record["state"], record["exit_code"]), ("failed", 7))
        log = Path(record["log"])
        self.assertLessEqual(log.stat().st_size, 200_000 + 200)
        with open(log, "rb") as handle:
            handle.seek(100_000)
            self.assertIsNotNone(job_logs.LOG_CAP_LINE.match(handle.read(200)))
            handle.seek(-10, os.SEEK_END)
            self.assertEqual(handle.read(), b"LAST LINE\n")

    def test_evidence_is_held_one_day(self):
        self.assertEqual(job_logs.EVIDENCE_DAYS, 1)
        record = self.finished_job()
        self.assertEqual(job_logs.log_removals(self.store, record["finished_at"] + 0.99 * 86400), [])
        self.assertNotEqual(job_logs.log_removals(self.store, record["finished_at"] + 1.01 * 86400), [])

    def rows_of(self, record):
        """(jobs, events, attempts) row counts of one job."""
        with self.store.reading() as con:
            return tuple(con.execute("SELECT COUNT(*) FROM %s WHERE %s = ?" % (table, column), (record["id"],)).fetchone()[0]
                         for table, column in (("jobs", "id"), ("events", "job"), ("attempts", "job")))

    def test_a_thirty_one_day_job_folder_and_its_rows_are_gone(self):  # nothing is kept past 30 days
        record = self.finished_job()
        with self.store.transaction() as con:
            con.execute("INSERT INTO attempts (job, attempt, outcome) VALUES (?, 1, 'succeeded')", (record["id"],))
        self.assertEqual(job_logs.RECORDS_DAYS, 30)
        self.assertGreater(self.rows_of(record)[1], 0, "the submit left event rows")
        self.prune_at(29, record)
        self.assertEqual(self.files(record), sorted(self.PACKED))
        self.assertEqual(self.store.job(record["id"])["state"], "succeeded", "inside 30 days the row stays")
        self.prune_at(31, record)
        self.assertIsNone(self.files(record))
        self.assertEqual(self.rows_of(record), (0, 0, 0))

    def test_a_prune_spanning_several_slices_deletes_each_in_its_own_transaction(self):
        records = [self.finished_job() for _ in range(5)]
        with unittest.mock.patch.object(executor_loop, "FORGET_SLICE", 2), \
                unittest.mock.patch.object(jx.Store, "forget", autospec=True, side_effect=jx.Store.forget) as forget:
            self.prune_at(31, records[0])
        self.assertEqual([len(call.args[1]) for call in forget.call_args_list], [2, 2, 1])
        self.assertEqual([self.rows_of(r)[0] for r in records], [0] * 5)

    def test_a_job_row_stays_while_its_folder_cannot_be_removed(self):  # the next prune finds the folder by the row
        record = self.finished_job()
        with unittest.mock.patch.object(executor_loop, "remove_entry"):
            self.prune_at(31, record)
        self.assertEqual(self.rows_of(record)[0], 1)

    def test_a_running_job_row_is_never_pruned(self):
        number = self.submit(["true"])
        executor = self.executor()
        executor.clock = lambda: time.time() + 40 * 86400
        executor.prune_logs()
        self.assertEqual(self.store.job(number)["state"], "queued")

    def test_the_plan_lists_what_the_prune_would_remove_and_removes_nothing(self):
        record = self.finished_job()
        old = self.finished_job()
        plan = job_logs.log_removals(self.store, record["finished_at"] + 10 * 86400)
        self.assertEqual(self.files(record), sorted(self.EVIDENCE + self.RECORDS))
        folder = Path(record["log"]).parent
        self.assertEqual(sorted(str(p.relative_to(folder)) for p in plan if folder in p.parents),
                         ["artifacts/DerivedData", "artifacts/big.bin", "artifacts/release", "attempt-1", "waiter"])
        self.assertEqual(job_logs.log_removals(self.store, old["finished_at"] + 91 * 86400).count(Path(old["log"]).parent), 1)

    def test_a_second_plan_over_a_thinned_folder_lists_nothing(self):
        record = self.finished_job()
        self.prune_at(10, record)
        self.assertEqual(job_logs.log_removals(self.store, record["finished_at"] + 11 * 86400), [])

    def test_each_start_and_finish_is_a_journal_line(self):
        executor = self.executor()
        number = self.submit(["true"])
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)
        lines = [json.loads(line) for line in (self.dir / "journal.jsonl").read_text().splitlines()]
        self.assertEqual([(line["event"], line["job"]) for line in lines], [("job-start", number), ("job-finish", number)])
        self.assertEqual(lines[1]["state"], "succeeded")

    def test_the_job_sees_its_id_and_its_artifact_folder(self):
        executor = self.executor()
        number = self.submit(["/bin/sh", "-c", 'echo "$FACCI_JOB_ID" > "$FACCI_JOB_ARTIFACTS/id"'])
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)
        self.assertEqual((Path(self.store.job(number)["artifacts"]) / "id").read_text().strip(), str(number))

    def test_a_job_whose_folders_cannot_be_made_works_in_its_types_run_slot(self) -> None:  # no such declaration (docs/spec.md, Folders)
        root = Path(self.tmp.name) / "root"
        executor = self.executor()
        with unittest.mock.patch.dict(os.environ, {"FACCI_ROOT": str(root)}):
            number = self.submit(["/bin/sh", "-c", 'echo "$TMPDIR" > "$FACCI_JOB_ARTIFACTS/tmpdir"'], env={"TMPDIR": "/var/folders/T"},
                                 meta={"type": "main-nightly"}, folders={"declaration": "none"})
            self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)
        folder = root / "runs" / "main-nightly-0" / "tmp"
        self.assertEqual((Path(self.store.job(number)["artifacts"]) / "tmpdir").read_text().strip(), str(folder))
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual(self.store.job(number)["log"], str(self.dir / "logs" / str(number) / "log"),
                         "a no-ticket job's log stays in the store: its readers find its result files there")

    def test_a_tickets_job_keeps_its_log_in_the_store_as_any_other(self) -> None:
        root = Path(self.tmp.name) / "root"
        executor = self.executor()
        command = ["/bin/sh", "-c", 'echo "$TMPDIR" > "$FACCI_JOB_ARTIFACTS/tmpdir"; echo ran']
        with unittest.mock.patch.dict(os.environ, {"FACCI_ROOT": str(root)}):
            worker = self.submit(command, ticket="acme/shop#42")
            plain = self.submit(command)
            for number in (worker, plain):
                self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)
        for number in (worker, plain):
            record = self.store.job(number)
            self.assertEqual(record["log"], str(self.dir / "logs" / str(number) / "log"))
            self.assertIn("ran", jx.job_log_text(record["log"]))
        self.assertFalse((root / "tickets").exists())

    def test_two_concurrent_nightlies_use_two_slots(self) -> None:
        root = Path(self.tmp.name) / "root"
        with supervisor.run_slot(root, "main-nightly") as first, supervisor.run_slot(root, "main-nightly") as second:
            self.assertEqual((first, second), (root / "runs" / "main-nightly-0", root / "runs" / "main-nightly-1"))
        with supervisor.run_slot(root, "main-nightly") as again:
            self.assertEqual(again, root / "runs" / "main-nightly-0", "a slot is free again once its run ended")

    def test_a_nightlys_second_run_empties_the_first_runs_tmp_and_keeps_its_extract(self) -> None:
        root = Path(self.tmp.name) / "root"
        executor = self.executor()
        with unittest.mock.patch.dict(os.environ, {"FACCI_ROOT": str(root)}):
            first = self.submit(["/bin/sh", "-c", 'echo scratch > "$TMPDIR/left"; echo \'{"ok": true}\' > "$FACCI_JOB_ARTIFACTS/result.json"'],
                                meta={"type": "main-nightly"}, folders={"declaration": "none"})
            self.until(lambda: self.store.job(first)["state"] == "succeeded", executor=executor)
            self.assertTrue((root / "runs" / "main-nightly-0" / "tmp" / "left").is_file())
            second = self.submit(["/bin/sh", "-c", 'ls -A "$TMPDIR" > "$FACCI_JOB_ARTIFACTS/seen"; echo "$TMPDIR" >> "$FACCI_JOB_ARTIFACTS/seen"'],
                                 meta={"type": "main-nightly"}, folders={"declaration": "none"})
            self.until(lambda: self.store.job(second)["state"] == "succeeded", executor=executor)
        seen = (Path(self.store.job(second)["artifacts"]) / "seen").read_text().split()
        self.assertEqual(seen, [str(root / "runs" / "main-nightly-0" / "tmp")], "the first run's tmp/ is emptied")
        self.assertEqual(json.loads((Path(self.store.job(first)["artifacts"]) / "result.json").read_text()), {"ok": True},
                         "the first run's result file is kept")

    def test_the_cleanup_job_keeps_the_temp_folder_its_schedule_entry_names(self):  # it sweeps that `T` folder and Chrome's clones beside it
        root = Path(self.tmp.name) / "root"
        executor = self.executor()
        with unittest.mock.patch.dict(os.environ, {"FACCI_ROOT": str(root)}):
            number = self.submit(["/bin/sh", "-c", 'echo "$TMPDIR" > "$FACCI_JOB_ARTIFACTS/tmpdir"'], priority="maintenance",
                                 env={"TMPDIR": "/var/folders/T"}, meta={"schedule": admission.CLEANUP_ENTRY})
            self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)
        self.assertEqual((Path(self.store.job(number)["artifacts"]) / "tmpdir").read_text().strip(), "/var/folders/T")
        self.assertFalse((root / "tmp" / "j").exists())

    def test_the_job_sees_its_attempt_number(self):
        executor = self.executor()
        number = self.submit(["/bin/sh", "-c", 'echo "$FACCI_JOB_ATTEMPT" > "$FACCI_JOB_ARTIFACTS/attempt"'])
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)
        self.assertEqual((Path(self.store.job(number)["artifacts"]) / "attempt").read_text().strip(),
                         str(self.store.job(number)["attempt"]))

    def test_a_killed_executor_loses_no_job_and_its_restart_starts_none_twice(self):
        load = Path(self.tmp.name) / "load.jsonl"
        load.write_text(json.dumps({"at": jx.iso(time.time()), "cpu_busy": 0, "mem_used_gb": 0, "pressure": 1}))
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "budget.json").write_text(json.dumps({"cpu_count": 10}))
        marker = Path(self.tmp.name) / "starts"
        release = Path(self.tmp.name) / "release"  # each job runs until the test releases it (at most 60 s)
        wait = "i=0; while [ ! -e %s ] && [ $i -lt 600 ]; do sleep 0.1; i=$((i+1)); done" % release
        numbers = [self.submit(["/bin/sh", "-c", "echo x >> %s; %s" % (marker, wait)]) for _ in range(2)]
        command = [sys.executable, str(SCRIPT), "--store", str(self.dir), "executor", "--load", str(load)]
        first = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: first.poll() is None and first.kill())
        # Each command launched, not only claimed: a claim whose supervisor never started is queued again as attempt 2
        # which is not the case this test kills the executor in.
        self.until(lambda: all(self.store.job(n)["pgid"] for n in numbers))
        first.kill()  # SIGKILL: the executor records nothing more
        first.wait()
        second = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: second.poll() is None and second.kill())
        self.addCleanup(lambda: second.poll() is None or second.wait())
        self.until(lambda: all(any(e["kind"] == "adopted" for e in self.store.events(n)) for n in numbers))
        release.touch()  # both still run when the restarted executor adopts them, however slowly it came up
        self.until(lambda: all(self.store.job(n)["state"] == "succeeded" for n in numbers))
        second.terminate()
        second.wait()
        self.assertEqual(marker.read_text().count("x"), 2)
        self.assertEqual([self.store.job(n)["attempt"] for n in numbers], [1, 1])
        self.assertTrue(all(any(e["kind"] == "adopted" for e in self.store.events(n)) for n in numbers))

    def test_a_running_job_whose_lock_is_free_is_lost_and_not_run_again(self):
        executor = self.executor()
        number = self.submit(["sleep", "30"])
        record = self.until(lambda: self.store.job(number)["pgid"] and self.store.job(number), executor=executor)
        os.kill(record["pid"], signal.SIGKILL)  # the supervisor dies without recording a finish
        os.killpg(record["pgid"], signal.SIGKILL)
        self.until(lambda: self.store.job(number)["state"] == "lost", executor=executor)
        executor.pass_once()
        self.assertEqual(self.store.job(number)["attempt"], 1)

    def test_a_lost_jobs_process_group_ends_before_its_resource_goes_to_another_job(self):
        # A's supervisor SIGKILLed, A marked lost with its sleep alive, B took the phone.
        executor = self.executor()
        first = self.submit(["sleep", "60"], resources={"phone": 1})
        record = self.until(lambda: self.store.job(first)["pgid"] and self.store.job(first), executor=executor)
        os.kill(record["pid"], signal.SIGKILL)
        second = self.submit(["sleep", "60"], resources={"phone": 1})
        self.until(lambda: self.store.job(second)["state"] == "running", executor=executor)
        self.assertEqual(self.store.job(first)["state"], "lost")
        self.assertFalse(alive(record["pgid"]), "the lost job's command still runs beside the job that took its phone")

    def test_a_command_whose_group_id_cannot_be_recorded_is_killed(self) -> None:
        # A supervisor that dies between Popen and `launched` must not leave the command untracked.
        number = self.submit(["sleep", "600"])  # outlasts the old 60 s retry, so only a kill ends it in time
        attempt = self.store.claim(number)
        pgid_file = Path(self.tmp.name) / "pgid"
        child = os.fork()
        if child == 0:
            code = 3
            try:
                job_store.STORE_RETRY_SECONDS = 0.1
                store = OnceLockedStore(jx.Store(self.dir), "launched", times=1000)
                try:
                    jx.supervise(store, number, attempt)
                except sqlite3.Error:
                    code = 0
                pgid_file.write_text(str(store.seen[0][2]))
            finally:
                os._exit(code)
        self.assertEqual(os.waitpid(child, 0)[1], 0)
        pgid = int(pgid_file.read_text())
        self.addCleanup(lambda: alive(pgid) and os.killpg(pgid, signal.SIGKILL))
        self.until(lambda: not alive(pgid))
        self.assertIsNone(self.store.job(number)["pgid"])

    def test_a_claimed_job_that_never_launched_is_queued_again(self):
        number = self.submit(["true"])
        self.store.claim(number)  # an executor claimed it and died before its supervisor started
        executor = self.executor()
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)
        self.assertEqual(self.store.job(number)["attempt"], 2)

    def test_only_one_executor_runs_on_a_store(self) -> None:
        self.executor().pass_once()
        with unittest.mock.patch.object(executor_loop, "EXECUTOR_LOCK_SECONDS", 0.05), self.assertRaises(jx.ExecutorBusy):
            jx.Executor(self.store, read=lambda: self.reading, budget=BUDGET)


class NoteRunningTest(StoreCase):
    """A running job writes fields to its own meta (a helper-tests run's module counts), beside what
    its submitter set; a job that is not running takes none."""

    def test_a_running_jobs_meta_takes_the_fields_beside_what_it_had(self):
        number = self.submit(["true"], meta={"type": "helper-tests", "branch": "fix/7-slug"})
        self.assertFalse(self.store.note_running(number, module_counts={"reused": 1, "ran": 2}), "queued: refused")
        self.assertIsNotNone(self.store.claim(number))
        self.assertTrue(self.store.note_running(number, module_counts={"reused": 1, "ran": 2}))
        meta = self.store.job(number)["meta"]
        self.assertEqual(meta["module_counts"], {"reused": 1, "ran": 2})
        self.assertEqual((meta["type"], meta["branch"]), ("helper-tests", "fix/7-slug"))

    def test_a_finished_or_unknown_job_takes_none(self):
        number = self.submit(["true"])
        attempt = self.store.claim(number)
        self.store.finish(number, attempt, "succeeded", 0)
        self.assertFalse(self.store.note_running(number, module_counts={"reused": 0, "ran": 1}))
        self.assertNotIn("module_counts", self.store.job(number)["meta"] or {})
        self.assertFalse(self.store.note_running(4040, module_counts={}))


class WakeTest(StoreCase):
    """A finished job starts the on-finish command, whose failure never harms the executor."""

    def waking(self, command):
        executor = self.executor()
        executor.on_finish = command
        return executor

    def finish_one(self, executor):
        number = self.submit(["true"], cores=0, mem_gb=0)
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)
        return number

    def test_the_store_names_each_finish_event_past_a_cursor(self):
        executor = self.executor()
        self.assertEqual(self.store.last_finish(), 0)
        first, second = self.finish_one(executor), self.finish_one(executor)
        found = self.store.finishes_since(0)
        self.assertEqual([(kind, job["id"]) for _, kind, _, job in found], [("succeeded", first), ("succeeded", second)])
        self.assertEqual(self.store.last_finish(), found[-1][0])
        self.assertEqual([job["id"] for _, _, _, job in self.store.finishes_since(found[0][0])], [second])

    def test_a_finish_starts_the_command_once_and_no_finish_starts_none(self):
        marker = Path(self.tmp.name) / "woken"
        executor = self.waking(["/bin/sh", "-c", "echo x >> %s" % marker])
        self.assertFalse(executor.wake())  # nothing ended yet
        self.finish_one(executor)
        self.assertTrue(executor.wake())
        self.until(lambda: marker.exists() and executor.waker.poll() is not None)
        self.assertFalse(executor.wake())  # the same finish wakes nobody twice
        self.finish_one(executor)
        self.assertTrue(executor.wake())
        self.until(lambda: marker.read_text().count("x") == 2)

    def test_a_hanging_command_delays_no_pass_and_no_second_one_starts_beside_it(self):
        marker = Path(self.tmp.name) / "woken"
        executor = self.waking(["/bin/sh", "-c", "echo x >> %s; sleep 60" % marker])
        self.finish_one(executor)
        self.assertTrue(executor.wake())
        self.addCleanup(lambda: executor.waker and executor.waker.poll() is None and os.killpg(executor.waker.pid, signal.SIGKILL))
        started = time.monotonic()
        number = self.finish_one(executor)  # passes go on and start jobs while the handler hangs
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(self.store.job(number)["state"], "succeeded")
        self.assertFalse(executor.wake())  # one child at a time
        self.until(lambda: marker.exists())
        self.assertEqual(marker.read_text().count("x"), 1)

    def test_a_command_over_its_limit_gets_sigterm_then_sigkill_and_the_next_finish_wakes_again(self) -> None:
        marker = Path(self.tmp.name) / "termed"
        ready = Path(self.tmp.name) / "handler-set"
        executor = self.waking([sys.executable, "-c", textwrap.dedent("""
            import signal, sys, time
            signal.signal(signal.SIGTERM, lambda *a: open(%r, "w").write("term"))
            open(%r, "w").close()
            time.sleep(60)
            time.sleep(60)
        """ % (str(marker), str(ready)))])
        self.finish_one(executor)
        self.assertTrue(executor.wake())
        hung = executor.waker
        self.until(ready.exists)  # the child has set its handler
        executor.woken_at -= executor_loop.WAKE_LIMIT_SECONDS + 1
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO):
            self.finish_one(executor)
            self.assertFalse(executor.wake())  # SIGTERM first: the child may end its step
            self.until(lambda: marker.exists())
            self.assertIsNone(hung.poll())  # it ignored it
            executor.termed_at -= executor_loop.WAKE_GRACE_SECONDS + 1
            self.assertTrue(executor.wake())  # SIGKILL, then the newer finish starts the next one
        self.assertIsNotNone(hung.poll())
        os.killpg(executor.waker.pid, signal.SIGKILL)

    def test_the_limit_exceeds_the_longest_wait_and_work_of_a_healthy_handler(self):
        self.assertGreater(executor_loop.WAKE_LIMIT_SECONDS, 300 + 300 + 5 + 218)

    def test_a_command_that_cannot_start_is_a_warning_and_the_pass_goes_on(self):
        executor = self.waking([str(Path(self.tmp.name) / "missing")])
        self.finish_one(executor)
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertFalse(executor.wake())
            self.assertFalse(executor.wake())  # the next pass with no newer finish: no second try, no second warning
        self.assertEqual(err.getvalue().count("did not start"), 1)
        self.finish_one(executor)  # the executor still admits and finishes jobs
        with unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertFalse(executor.wake())  # a newer finish tries once more
        self.assertEqual(err.getvalue().count("did not start"), 1)

    def test_the_command_output_goes_to_its_log(self):
        log = Path(self.tmp.name) / "wake.log"
        executor = self.waking(["/bin/sh", "-c", "echo handled"])
        executor.on_finish_log = log
        self.finish_one(executor)
        executor.wake()
        self.until(lambda: log.exists() and "handled" in log.read_text())


class OrphanGroupTest(unittest.TestCase):
    """end_orphan_group(): a lost job's group is killed only while its id still names the job's command."""

    def group(self):
        proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(proc.wait)
        self.addCleanup(lambda: alive(proc.pid) and os.killpg(proc.pid, signal.SIGKILL))
        return proc.pid

    def test_the_group_of_the_jobs_own_command_is_killed(self):
        pgid = self.group()
        job = {"pgid": pgid, "started_at": time.time()}
        self.assertEqual(supervisor.end_orphan_group(job, booted=lambda: 0), "its process group %d was killed" % pgid)
        self.assertEqual(os.waitpid(pgid, 0)[0], pgid)

    def test_a_group_whose_leader_started_long_after_the_job_is_not_killed(self):
        pgid = self.group()
        detail = supervisor.end_orphan_group({"pgid": pgid, "started_at": time.time() - 3600}, booted=lambda: 0)
        self.assertRegex(detail, r"^kill skipped: group leader %d started \+3[56]\d\d s from the job" % pgid)
        self.assertTrue(alive(pgid))

    def test_each_guard_that_cannot_hold_skips_the_kill_and_says_why(self):
        pgid = self.group()
        job = {"pgid": pgid, "started_at": time.time()}
        for booted, started, said in ((lambda: None, supervisor.process_started, "the boot time cannot be read"),
                                      (lambda: time.time() + 5, supervisor.process_started, "the host booted after the job"),
                                      (lambda: 0, lambda pid: None, "the start of group leader %d cannot be read" % pgid)):
            with self.subTest(said=said):
                self.assertIn("kill skipped: " + said, supervisor.end_orphan_group(job, booted=booted, started=started))
        self.assertTrue(alive(pgid))


class JobLogCapTest(unittest.TestCase):
    """The supervisor relays a job's output through a pipe into its log, capped at write. The
    cap here is 100 KB + 100 KB, a thousandth of the real 100 MB + 100 MB, so a job that prints 1 MB stands for 1 GB."""

    HEAD = TAIL = 100_000

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "log"

    def relayed(self, command, log):
        """Run `command` as its own group with its output relayed into `log`, as supervise does: (exit code, seconds the
        relay took to end after the leader ended)."""
        reader, writer = os.pipe()
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=writer, stderr=subprocess.STDOUT,
                                start_new_session=True)
        os.close(writer)
        relay = job_logs.LogRelay(log, reader)
        try:
            code = proc.wait(timeout=60)
        except subprocess.TimeoutExpired:  # a relay that stopped reading leaves the job blocked on its pipe
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            relay.end(proc.pid)
            self.fail("the job blocked on its pipe for 60 s")
        began = time.monotonic()
        relay.end(proc.pid)
        return code, time.monotonic() - began

    def test_a_job_that_prints_ten_times_the_cap_keeps_its_head_the_mark_and_its_last_output_and_its_exit(self):
        printed = b"".join(b"%07d\n" % n for n in range(125_000))  # 1,000,000 bytes, the job's output below
        script = "import sys\nfor n in range(125000):\n    sys.stdout.write('%07d\\n' % n)\nsys.stdout.flush()\nsys.exit(7)"
        with job_logs.JobLog(self.path, head=self.HEAD, tail=self.TAIL) as log:
            log.write(b"job-executor: earlier artifacts not moved: test\n")
            code, _ = self.relayed([sys.executable, "-c", script], log)
        self.assertEqual(code, 7, "the relay leaves the job's exit status as it was")
        text = self.path.read_bytes()
        line = b"job-executor: earlier artifacts not moved: test\n"
        mark = (job_logs.LOG_CAP_MARK % (len(printed) + len(line) - self.HEAD - self.TAIL)).encode()
        self.assertEqual(text, (line + printed)[:self.HEAD] + mark + printed[-self.TAIL:])
        self.assertEqual(text.count(b"reached its 200 MB cap"), 1)

    def test_output_under_the_cap_is_written_whole(self):
        with job_logs.JobLog(self.path, head=self.HEAD, tail=self.TAIL) as log:
            code, _ = self.relayed(["/bin/sh", "-c", "echo one; echo two >&2; exit 3"], log)
        self.assertEqual((code, self.path.read_text()), (3, "one\ntwo\n"))

    def test_an_executor_line_past_the_head_is_never_dropped(self):
        with job_logs.JobLog(self.path, head=100, tail=100) as log:
            log.output(b"a" * 150)
            log.write(b"job-executor: devices not taken: test\n")
            for _ in range(10):
                log.output(b"b" * 100)
        text = self.path.read_bytes()
        self.assertTrue(text.startswith(b"a" * 100 + b"\njob-executor: the log reached its 200 MB cap;"), text[:160])
        self.assertIn(b"job-executor: devices not taken: test\n", text)
        self.assertTrue(text.endswith(b"b" * 100))
        self.assertEqual(len(text), 100 + len(job_logs.LOG_CAP_MARK % 950) + 38 + 100)

    def test_the_relay_ends_with_the_group_while_a_process_that_left_it_holds_the_pipe(self):
        pid_file = Path(self.tmp.name) / "escaped.pid"
        escaped = ("import os, sys, time; os.setsid(); open(%r, 'w').write(str(os.getpid())); time.sleep(30)"
                   % str(pid_file))
        command = ["/bin/sh", "-c", "%s -c %s & echo leader done; while [ ! -s %s ]; do sleep 0.05; done"
                   % (sys.executable, shlex.quote(escaped), pid_file)]
        try:
            with job_logs.JobLog(self.path) as log:
                code, seconds = self.relayed(command, log)
        finally:
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
        self.assertEqual(code, 0)
        self.assertLess(seconds, job_logs.RELAY_LINGER_SECONDS, "it ends with the group, not when the escaped process does")
        self.assertIn("leader done", self.path.read_text())


    def test_a_log_that_cannot_be_written_leaves_the_job_unblocked_with_its_exit_and_names_the_dropped_output(self):
        store = AttemptStore()
        log = UnwritableLog(self.path)
        reader, writer = os.pipe()
        proc = subprocess.Popen([sys.executable, "-c", "import os, sys; os.write(1, b'x' * 5_000_000); sys.exit(6)"],
                                stdin=subprocess.DEVNULL, stdout=writer, stderr=subprocess.STDOUT, start_new_session=True)
        os.close(writer)
        with contextlib.redirect_stderr(io.StringIO()):
            supervisor.run_attempt(store, 1, 1, proc, None, 60, job_logs.LogRelay(log, reader))
        log.__exit__()
        self.assertEqual(store.finished, [("failed", 6, "log: output dropped: [Errno 28] No space left on device")])

    def test_a_relay_whose_log_write_raises_still_reads_the_pipe_to_its_end(self):
        log = UnwritableLog(self.path)
        with contextlib.redirect_stderr(io.StringIO()):
            code, _ = self.relayed([sys.executable, "-c", "import os\nfor _ in range(50): os.write(1, b'y' * 100_000)"],
                                   log)
        log.__exit__()
        self.assertEqual((code, log.offered), (0, 5_000_000))

    def test_a_closed_log_writes_nothing_even_to_a_descriptor_opened_since(self):
        log = job_logs.JobLog(self.path)
        log.__exit__()
        other = Path(self.tmp.name) / "other"
        fd = os.open(other, os.O_RDWR | os.O_CREAT, 0o600)  # likely the number the log's descriptor had
        try:
            log.output(b"late output\n")
            log.write(b"job-executor: late line\n")
        finally:
            os.close(fd)
        self.assertEqual((other.read_bytes(), self.path.read_bytes()), (b"", b""))

    def test_a_reattempt_keeps_the_earlier_attempts_executor_lines_and_counts_all_the_dropped_output(self):
        with job_logs.JobLog(self.path, head=100, tail=100) as log:
            log.output(b"a" * 150)
            log.write(b"job-executor: attempt 1 line\n")
            for _ in range(10):
                log.output(b"b" * 100)
        with job_logs.JobLog(self.path, head=100, tail=100) as log:
            log.write(b"job-executor: attempt 2 line\n")
            for _ in range(10):
                log.output(b"c" * 100)
        text = self.path.read_bytes()
        self.assertIn(b"job-executor: attempt 1 line\n", text)
        self.assertIn(b"job-executor: attempt 2 line\n", text)
        self.assertEqual(text.count(b"reached its 200 MB cap"), 1)
        # 2150 bytes of output in all; the first 100 and the last 100 stay
        self.assertIn((job_logs.LOG_CAP_MARK % 1950).encode(), text)
        self.assertTrue(text.startswith(b"a" * 100) and text.endswith(b"c" * 100))

    def test_a_second_end_leaves_a_file_now_on_the_freed_descriptor_open(self):
        reader, writer = os.pipe()
        os.close(writer)
        with job_logs.JobLog(self.path) as log:
            relay = job_logs.LogRelay(log, reader)
            relay.end(os.getpid())
            held = os.open(Path(self.tmp.name) / "victim", os.O_RDWR | os.O_CREAT, 0o600)
            os.dup2(held, reader)  # another file now holds the number the relay closed
            try:
                relay.end(os.getpid())
                os.fstat(reader)  # raises OSError when the second end closed it
            finally:
                for fd in (reader, held):
                    with contextlib.suppress(OSError):
                        os.close(fd)

    def test_a_reattempt_keeps_the_earlier_kept_block_and_none_of_the_jobs_own_executor_like_lines(self):
        with job_logs.JobLog(self.path, head=1000, tail=1000) as log:
            log.output(b"A" * 1100)
            log.write(b"job-executor: kept one\n")
            for _ in range(30):
                log.output(b"B" * 99 + b"\n")
            for n in range(200):  # the job's own output, a nested job's stream: not the executor's
                log.output(b"job-executor: warning: job output line %d\n" % n)
        with job_logs.JobLog(self.path, head=1000, tail=1000) as log:
            for _ in range(60):
                log.output(b"C" * 99 + b"\n")
        text = self.path.read_bytes()
        self.assertIn(b"\njob-executor: kept one\n", text)
        self.assertEqual(text.count(b"job output line"), 0)
        self.assertEqual(text.count(b"reached its 200 MB cap"), 1)
        self.assertLessEqual(len(text), 1000 + 100 + len(b"job-executor: kept one\n") + 1000, "the log stays at its cap")
        self.assertTrue(text.endswith(b"C" * 99 + b"\n"))

    def test_a_reattempt_after_an_executor_line_crossed_the_head_keeps_it_whole_with_one_cap_line(self):
        crossing = b"job-executor: a line across the head end\n"
        with job_logs.JobLog(self.path, head=1000, tail=1000) as log:
            log.output(b"A" * 990)
            log.write(crossing)  # it moves this attempt's head to its end, 1031
            for _ in range(30):
                log.output(b"B" * 99 + b"\n")
        with job_logs.JobLog(self.path, head=1000, tail=1000) as log:
            log.write(b"job-executor: attempt 2 line\n")
            for _ in range(30):
                log.output(b"C" * 99 + b"\n")
        text = self.path.read_bytes()
        self.assertTrue(text.startswith(b"A" * 990 + crossing), text[:1100])
        self.assertEqual(text.count(b"reached its 200 MB cap"), 1)
        # 6990 bytes of output in all: 990 stay in the head and 1000 in the tail
        self.assertIn((job_logs.LOG_CAP_MARK % 5000).encode(), text)
        self.assertIn(b"job-executor: attempt 2 line\n", text)

    def test_the_relay_ends_at_its_linger_while_a_group_member_is_left_behind(self):
        pid_file = Path(self.tmp.name) / "member.pid"
        try:
            with unittest.mock.patch.object(job_logs, "RELAY_LINGER_SECONDS", 1.0), job_logs.JobLog(self.path) as log:
                code, seconds = self.relayed(["/bin/sh", "-c", "sleep 30 & echo $! > %s; echo leader done" % pid_file],
                                             log)
        finally:
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
        self.assertEqual(code, 0)
        self.assertGreaterEqual(seconds, 0.9, "the member holds the group, so the relay waits for it")
        self.assertLess(seconds, 3.0, "and stops at the linger, not when the member ends")
        self.assertIn("leader done", self.path.read_text())

    def test_wait_for_streams_the_jobs_last_lines_written_just_before_the_final_compaction(self):
        log = job_logs.JobLog(self.path, head=1000, tail=1000)
        log.output(b"a" * 2500)
        states = iter(["running", "succeeded"])

        class Store:
            def job(self, number):
                state = next(states)
                if state == "succeeded":
                    log.output(b"SUMMARY: 3 passed\n")
                    log.settle()  # the file is now shorter than the stream's place
                return {"log": str(log_path), "state": state, "exit_code": 0}
        log_path, out = self.path, io.BytesIO()
        self.assertEqual(jx.wait_for(Store(), 1, log=out, poll=0), 0)
        log.__exit__()
        self.assertIn(b"[log capped]\n", out.getvalue())
        self.assertTrue(out.getvalue().endswith(b"SUMMARY: 3 passed\n"), out.getvalue()[-60:])


class AttemptStore:
    """The store calls run_attempt makes, recording each finish as (state, exit code, detail)."""

    def __init__(self):
        self.finished = []

    def launched(self, *_):
        pass

    def flags(self, number):
        return (False, False)

    def read_sample(self, number, attempt):
        return None

    def finish(self, number, attempt, state, exit_code=None, detail=None, **_):
        self.finished.append((state, exit_code, detail))

    def requeue(self, number, attempt, why, **_):
        self.finished.append(("requeued", None, why))


JobLogClass: Any = job_logs.JobLog  # the module is loaded from its file, so its classes are Any here


class UnwritableLog(JobLogClass):
    """A log whose disk is full: every output raises ENOSPC, and `offered` counts the bytes the relay handed it."""

    def __init__(self, path):
        super().__init__(path)
        self.offered = 0

    def output(self, data):
        self.offered += len(data)
        raise OSError(28, "No space left on device")


class LimitAndWritesTest(StoreCase):
    def test_a_job_over_its_time_limit_is_ended_with_its_group_and_recorded_failed_with_the_reason(self):
        executor = self.executor()
        child_pid = Path(self.tmp.name) / "limit-child.pid"
        number = self.submit(["/bin/sh", "-c", "sleep 60 & echo $! > %s; wait" % child_pid], time_limit=1)
        record = self.until(lambda: self.store.job(number)["state"] == "failed" and self.store.job(number),
                            executor=executor)
        self.assertEqual(record["time_limit"], 1)
        self.assertIn("time limit of 1 s exceeded", [e["detail"] for e in self.store.events(number)
                                                      if e["kind"] == "failed"][0])
        self.assertNotEqual(record["exit_code"], 0)
        self.assertEqual(self.store.attempts(number)[0]["outcome"], "failed")
        pid = int(child_pid.read_text())
        self.until(lambda: not alive(pid))

    def test_a_time_limit_or_cancel_reaches_the_job_as_sigterm_before_the_kill(self):
        executor = self.executor()
        note = Path(self.tmp.name) / "term.note"
        number = self.submit(["/bin/sh", "-c", "trap 'echo got-term > %s; exit 0' TERM; sleep 60 & wait" % note],
                             time_limit=1)
        record = self.until(lambda: self.store.job(number)["state"] == "failed" and self.store.job(number),
                            executor=executor)
        self.assertEqual(note.read_text().strip(), "got-term")
        self.assertLess(record["finished_at"] - record["started_at"], supervisor.CANCEL_GRACE_SECONDS)
        self.assertEqual(record["exit_code"], 124, "a job that exits 0 on the limit's SIGTERM is still failed")

    def test_a_job_ends_at_its_own_time_limit_whatever_its_type(self):
        executor = self.executor()
        number = self.submit(["sleep", "60"], time_limit=1, meta={"type": "python-tests"})
        record = self.until(lambda: self.store.job(number)["state"] == "failed" and self.store.job(number), executor=executor)
        self.assertEqual(record["time_limit"], 1)
        self.assertIn("time limit of 1 s exceeded", [e["detail"] for e in self.store.events(number) if e["kind"] == "failed"][0])

    def test_a_job_within_its_time_limit_succeeds(self):
        executor = self.executor()
        number = self.submit(["true"], time_limit=60)
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)

    def test_a_time_limit_or_latest_start_that_is_not_a_positive_number_is_refused(self):
        for name in ("time_limit", "latest_start"):
            for bad in (0, -1, "soon", True):
                with self.assertRaises(ValueError):
                    self.submit(["true"], **{name: bad})

    def test_a_finished_attempt_records_the_bytes_it_wrote_beside_its_cpu_and_time(self) -> None:
        executor = self.executor()
        target = Path(self.tmp.name) / "written.bin"
        # It stays 1.5 s after writing: the supervisor reads the bytes only while the job lives, and a loaded host delays it.
        code = ("import os; f = open(%r, 'wb'); f.write(os.urandom(1024) * 20480); f.flush(); os.fsync(f.fileno()); import time; time.sleep(1.5)"
                % str(target))
        number = self.submit([sys.executable, "-c", code])
        record = self.until(lambda: self.store.job(number)["state"] == "succeeded" and self.store.job(number),
                            executor=executor)
        attempt = self.store.attempts(number)[0]
        self.assertGreaterEqual(record["bytes_written"], 10_000_000)
        self.assertEqual(attempt["bytes_written"], record["bytes_written"])
        self.assertGreater(attempt["cpu_seconds"], 0)


def table(rows, cpu=None, age=3600.0):
    """A fake process table for the whole-job sample: rows of (pid, ppid, pgid, rss_kb, cwd, command); `cpu` gives
    each pid's CPU-seconds (10 when unnamed)."""
    cpu = cpu or {}
    return {r[0]: job_sample.Proc(r[0], r[1], r[2], r[3], cpu.get(r[0], 10.0), age, r[4], r[5]) for r in rows}


class NoProbe:
    """A libproc stand-in that reads no working directory and no CPU, so read_processes keeps `ps`'s figures."""

    def cwd(self, pid):
        return None

    def cpu(self, pid):
        return None


class JobMemoryTest(unittest.TestCase):
    """A job's memory is the physical footprint of each process, so the pages they share count once."""

    def test_a_jobs_peak_is_its_processes_unshared_memory_not_their_summed_resident_sizes(self):
        # Seen on a real Mac: summed resident sizes recorded peaks of 36 to 52 GB on a 64 GB host, because each
        # process of a build and its simulators counted the same shared pages.
        ps = "\n".join(["100 50 100 20000 0:01.00 10:00 python job_executor.py supervise 7 1",
                        "101 100 101 3000000 0:05.00 10:00 xcodebuild test",
                        "102 101 101 3000000 0:05.00 10:00 swift-frontend -frontend -c",
                        "103 101 101 3000000 0:05.00 10:00 swift-frontend -frontend -c"])
        footprint = {100: 10_000, 101: 400_000, 102: 300_000}  # 103 cannot be read: its resident size counts
        done = subprocess.CompletedProcess([], 0, stdout=ps + "\n", stderr="")
        with unittest.mock.patch.object(subprocess, "run", return_value=done), \
                unittest.mock.patch.object(job_sample.LibProc, "loaded", NoProbe()), \
                unittest.mock.patch.object(jx.job_devices, "footprint_kb", side_effect=footprint.get):
            procs = job_sample.read_processes()
        job = {"id": 7, "pid": 100, "pgid": 101, "cwd": "/runner/jobs", "started_at": NOW - 60}
        _, peak = job_sample.JobSample().take([job], {}, procs, NOW)[7]
        self.assertEqual(peak, (400_000 + 300_000 + 3_000_000) * 1024)


class WholeJobSampleTest(unittest.TestCase):
    """A job's sample counts the processes that work for it outside its process group."""

    def test_a_jobs_emulator_and_a_build_daemon_in_its_checkout_count_with_its_sample(self):
        job = {"id": 7, "pid": 100, "pgid": 101, "cwd": "/runner/jobs", "started_at": NOW - 60}
        rows = [(100, 50, 100, 20_000, "/runner/jobs", "python job_executor.py supervise 7 1"),
                (101, 100, 101, 80_000, "/ck/android", "java gradlew"),  # the command: the Gradle client, in the group
                (200, 100, 200, 4_000_000, "/", "qemu-system-aarch64-headless -avd ci-android-3"),  # its emulator
                (300, 1, 300, 1_000_000, "/ck/android", "java GradleDaemon"),  # an earlier build's daemon, now in its checkout
                (301, 300, 300, 500_000, "/ck/android/app", "java GradleWorkerMain"),
                (500, 1, 500, 300_000, "/ck/other", "java GradleDaemon")]  # another checkout's daemon
        sample = job_sample.JobSample()
        sample.take([job], {}, table(rows), NOW)  # the first reading: each older process counts from here
        later = table(rows, cpu={101: 12.0, 200: 25.0, 300: 40.0, 301: 13.0, 500: 99.0}, age=3605.0)
        cpu, peak = sample.take([job], {}, later, NOW + 5)[7]
        self.assertEqual(cpu, 15.0 + 30.0 + 3.0)  # the client's own time reaches the supervisor's count when it ends
        self.assertEqual(peak, (80_000 + 4_000_000 + 1_000_000 + 500_000) * 1024)

    def test_a_job_with_a_leader_and_no_supervisor_holds_it_inside_and_counts_its_daemon_outside(self):
        job = {"id": 7, "pid": None, "leader": 101, "pgid": 101, "cwd": "/runner/jobs", "started_at": NOW - 60}
        rows = [(101, 50, 101, 80_000, "/ck/android", "java gradlew"), (102, 101, 101, 10_000, "/ck/android", "sh"),
                (300, 1, 300, 1_000_000, "/ck/android", "java GradleDaemon")]
        held = job_sample.holders(table(rows), [job], {})
        self.assertEqual(held, {101: (7, True), 102: (7, True), 300: (7, False)})

    def test_a_jobs_own_folder_ties_no_process_to_it_when_the_store_is_reached_through_a_link(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            real = str(support.link_runner_folder(home) / "jobs")  # the process table names real paths
            job = {"id": 7, "pid": 100, "pgid": 101, "cwd": str(home / "actions-runner/jobs"), "started_at": NOW - 60}
            os.mkdir(real)
            rows = [(101, 100, 101, 80_000, real, "python gate_graph.py run"), (300, 1, 300, 1_000_000, real, "adb fork-server server")]
            self.assertEqual(set(job_sample.holders(table(rows), [job], {})), {101})

    def test_the_figures_are_the_reaped_commands_rusage_plus_the_samples_outside_cpu(self):
        usage = type("Rusage", (), {"ru_utime": 2.0, "ru_stime": 1.0, "ru_maxrss": 5 * 2 ** 30})()
        figures = supervisor.rusage_figures(usage, {"cpu_seconds": 4.0, "peak_bytes": 2 ** 30})
        self.assertEqual(figures["cpu_seconds"], 7.0)
        self.assertEqual(figures["peak_mem_gb"], 5.0 if sys.platform == "darwin" else 5 * 1024.0)
        self.assertEqual(supervisor.rusage_figures(usage, {"cpu_seconds": -3.0})["cpu_seconds"], 3.0, "a taken-back sample counts nothing")

    def test_a_process_two_jobs_could_claim_is_counted_once(self):
        first = {"id": 7, "pid": 100, "pgid": 101, "cwd": "/runner/jobs", "started_at": NOW - 120}
        second = {"id": 8, "pid": 110, "pgid": 111, "cwd": "/runner/jobs", "started_at": NOW - 60}
        rows = [(100, 50, 100, 20_000, "/runner/jobs", "supervise 7"),
                (101, 100, 101, 80_000, "/ck/a", "java gradlew"),
                (102, 101, 101, 10_000, "/ck/shared", "sh"),
                (110, 50, 110, 20_000, "/runner/jobs", "supervise 8"),
                (111, 110, 111, 80_000, "/ck/b", "java gradlew"),
                (112, 111, 111, 10_000, "/ck/shared", "sh"),
                (300, 101, 300, 1_000_000, "/ck/b", "java GradleDaemon"),  # the first job's daemon, in the second's checkout
                (310, 1, 310, 2_000_000, "/ck/shared", "java GradleDaemon")]  # in both jobs' checkout
        sample = job_sample.JobSample()
        sample.take([first, second], {}, table(rows), NOW)
        got = sample.take([first, second], {}, table(rows, cpu={300: 15.0, 310: 17.0}, age=3605.0), NOW + 5)
        self.assertEqual(got[7], (5.0 + 7.0, (80_000 + 10_000 + 1_000_000 + 2_000_000) * 1024))
        self.assertEqual(got[8], (0.0, (80_000 + 10_000) * 1024))

    def test_a_daemon_the_job_held_before_counts_only_its_new_cpu_when_held_again(self):
        job = {"id": 7, "pid": 100, "pgid": 101, "cwd": "/runner/jobs", "started_at": NOW - 60}
        watcher = (100, 50, 100, 20_000, "/runner/jobs", "supervise 7")
        client = (101, 100, 101, 80_000, "/ck/android", "java gradlew")
        sample = job_sample.JobSample()
        # The first client starts the daemon (held by descent), which then used 20 s.
        sample.take([job], {}, table([watcher, client, (300, 101, 300, 1_000_000, "/ck/android", "GradleDaemon")],
                                     cpu={300: 20.0}, age=5.0), NOW)
        # The client ended: launchd adopted the daemon and no process of the group works in its folder.
        sample.take([job], {}, table([watcher, (300, 1, 300, 1_000_000, "/ck/android", "GradleDaemon")],
                                     cpu={300: 22.0}, age=10.0), NOW + 5)
        # A second client in the same folder: the daemon is held again and used 3 s since the last reading.
        cpu, _ = sample.take([job], {}, table([watcher, (102, 100, 101, 80_000, "/ck/android", "java gradlew"),
                                               (300, 1, 300, 1_000_000, "/ck/android", "GradleDaemon")],
                                              cpu={300: 25.0}, age=15.0), NOW + 10)[7]
        self.assertEqual(cpu, 20.0 + 2.0 + 3.0)  # the 2 s were used in an interval that began with the job holding it

    def test_a_daemon_released_when_its_build_ends_keeps_the_cpu_of_the_builds_last_interval(self):
        # Seen on a real build: its Gradle daemon used 22 s between the last reading that found the client
        # alive and the next, after the build ended; the record left them out.
        job = {"id": 7, "pid": 100, "pgid": 101, "cwd": "/runner/jobs", "started_at": NOW - 60}
        other = {"id": 8, "pid": 110, "pgid": 111, "cwd": "/runner/jobs", "started_at": NOW - 30}
        supervisor, client = (100, 50, 100, 20_000, "/runner/jobs", "supervise 7"), (101, 100, 101, 80_000, "/ck/a", "gradlew")
        others = [(110, 50, 110, 20_000, "/runner/jobs", "supervise 8"), (111, 110, 111, 80_000, "/ck/a", "gradlew")]
        sample = job_sample.JobSample()
        sample.take([job, other], {}, table([supervisor, client] + others[:1] + [(300, 101, 300, 1_000_000, "/ck/a", "GradleDaemon")],
                                            cpu={300: 129.0}, age=20.0), NOW)
        # The build ended between readings; the next job's client in the same folder now holds the adopted daemon.
        got = sample.take([job, other], {}, table([supervisor] + others + [(300, 1, 300, 1_000_000, "/ck/a", "GradleDaemon")],
                                                  cpu={300: 151.0}, age=25.0), NOW + 5)
        self.assertEqual((got[7][0], got[8][0]), (151.0, 0.0))  # counted once, for the job that held it

    def test_a_daemon_whose_job_finished_counts_for_the_next_job_only_from_its_hand_over(self):
        first = {"id": 7, "pid": 100, "pgid": 101, "cwd": "/runner/jobs", "started_at": NOW - 60}
        second = {"id": 8, "pid": 110, "pgid": 111, "cwd": "/runner/jobs", "started_at": NOW - 30}
        others = [(110, 50, 110, 20_000, "/runner/jobs", "supervise 8"), (111, 110, 111, 80_000, "/ck/a", "gradlew")]
        sample = job_sample.JobSample()
        sample.take([first, second], {}, table([(100, 50, 100, 20_000, "/runner/jobs", "supervise 7"),
                                                (101, 100, 101, 80_000, "/ck/a", "gradlew"),
                                                (300, 101, 300, 1_000_000, "/ck/a", "GradleDaemon")] + others,
                                               cpu={300: 129.0}, age=20.0), NOW)
        del sample.state[(7, None)]  # the first job finished: the executor keeps no attempt that left running
        daemon = (300, 1, 300, 1_000_000, "/ck/a", "GradleDaemon")
        self.assertEqual(sample.take([second], {}, table(others + [daemon], cpu={300: 151.0}, age=25.0), NOW + 5)[8][0],
                         0.0)  # the first job's last interval, after its record was read, counts for no job
        self.assertEqual(sample.take([second], {}, table(others + [daemon], cpu={300: 160.0}, age=30.0), NOW + 10)[8][0],
                         9.0)

    def test_a_daemon_passed_between_two_jobs_counts_each_interval_once(self):
        a = {"id": 7, "pid": 100, "pgid": 101, "cwd": "/runner/jobs", "started_at": NOW - 120}
        b = {"id": 8, "pid": 110, "pgid": 111, "cwd": "/runner/jobs", "started_at": NOW - 60}
        sups = [(100, 50, 100, 20_000, "/runner/jobs", "supervise 7"), (110, 50, 110, 20_000, "/runner/jobs", "supervise 8")]
        a_in_s, b_in_s = (102, 100, 101, 10_000, "/ck/s", "sh"), (112, 110, 111, 10_000, "/ck/s", "sh")
        b_client = (111, 110, 111, 80_000, "/ck/b", "gradlew")
        started, adopted = (300, 111, 300, 1_000_000, "/ck/s", "GradleDaemon"), (300, 1, 300, 1_000_000, "/ck/s", "GradleDaemon")
        readings = [sups + [b_client, started],  # B's client started the daemon
                    sups + [b_client, a_in_s, b_in_s, adopted],  # adopted; both groups work in its folder: A holds it
                    sups + [b_client, b_in_s, adopted],  # A left the folder: B holds it
                    sups + [b_client, b_in_s, adopted]]
        sample = job_sample.JobSample()
        for n, rows in enumerate(readings):
            got = sample.take([a, b], {}, table(rows, cpu={300: 10.0 * n}, age=1.0 + 5 * n), NOW + 5 * n)
        self.assertEqual((got[7][0], got[8][0]), (10.0, 20.0))

    def test_a_session_working_in_the_jobs_gradle_folder_counts_for_no_job(self):
        job = {"id": 7, "pid": 100, "pgid": 101, "cwd": "/runner/jobs", "started_at": NOW - 60}
        rows = [(100, 50, 100, 20_000, "/runner/jobs", "supervise 7"),
                (101, 100, 101, 80_000, "/ck/android", "java gradlew"),
                (600, 1, 600, 5_000, "/Users/me", "login"),
                (601, 600, 601, 3_000, "/ck/android", "zsh"),  # a shell older than the job, in the job's folder
                (602, 601, 601, 400_000, "/ck/android", "claude")]
        sample = job_sample.JobSample()
        sample.take([job], {}, table(rows), NOW)
        self.assertEqual(sample.take([job], {}, table(rows, cpu={601: 20.0, 602: 70.0}, age=3605.0), NOW + 5)[7],
                         (0.0, 80_000 * 1024))

    def test_a_helper_the_supervisor_waits_for_is_taken_back_when_it_ends(self):
        job = {"id": 7, "pid": 100, "pgid": 101, "cwd": "/runner/jobs", "started_at": NOW - 60}
        base = [(100, 50, 100, 20_000, "/runner/jobs", "supervise 7"), (101, 100, 101, 80_000, "/ck", "suite")]
        helper = (150, 100, 150, 2_000, "/", "adb wait-for-device")  # the supervisor reaps it: its own count holds it
        sample = job_sample.JobSample()
        sample.take([job], {}, table(base + [helper], cpu={150: 1.0}, age=1.0), NOW)
        self.assertEqual(sample.take([job], {}, table(base + [helper], cpu={150: 4.0}, age=6.0), NOW + 5)[7][0], 4.0)
        self.assertEqual(sample.take([job], {}, table(base, age=3610.0), NOW + 10)[7][0], 0.0)

    def test_a_finished_job_records_the_cpu_of_a_daemon_that_left_its_session(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = jx.Store(Path(tmp.name) / "jobs")
        executor = jx.Executor(store, read=lambda: host(cpu=0, mem=0, at=time.time()), budget=BUDGET)
        self.addCleanup(executor.close)
        stop = Path(tmp.name) / "stop"
        self.addCleanup(stop.touch)  # a failed run still ends the daemon before tmp goes
        # It burns 1.5 CPU-seconds, then stays until the sample holds them: CPU used after the last reading before a
        # daemon ends is not counted, and on a loaded host readings are sparse.
        burn = ("import os, resource, time\nwhile resource.getrusage(resource.RUSAGE_SELF).ru_utime < 1.5: pass\n"
                "end = time.time() + 60\nwhile not os.path.exists(%r) and time.time() < end: time.sleep(0.05)" % str(stop))
        # The daemon starts through a parent that exits at once: launchd adopts it, in its own session.
        code = textwrap.dedent("""
            import os, subprocess, sys, time
            os.makedirs(sys.argv[1], exist_ok=True)
            os.chdir(sys.argv[1])
            start = "import subprocess, sys; print(subprocess.Popen([sys.executable, '-c', sys.argv[1]], start_new_session=True).pid)"
            pid = int(subprocess.run([sys.executable, "-c", start, sys.argv[2]], capture_output=True, text=True).stdout)
            while True:
                try:
                    os.kill(pid, 0)
                except OSError:
                    break
                time.sleep(0.1)
        """)
        number = store.submit([sys.executable, "-c", code, str(Path(tmp.name) / "checkout"), burn], priority="checks",
                              cores=1, mem_gb=1)
        with unittest.mock.patch.object(executor_loop, "SAMPLE_SECONDS", 0.1):
            end = time.time() + 60
            while store.job(number)["state"] not in jx.FINISHED and time.time() < end:
                executor.pass_once()
                sample = store.read_sample(number, store.job(number)["attempt"] or 0) or {}
                if sample.get("cpu_seconds", 0) > 1.0:
                    stop.touch()
                time.sleep(0.1)
        record = store.job(number)
        self.assertEqual(record["state"], "succeeded")
        self.assertTrue(stop.exists(), "the sample never held the daemon's CPU")
        self.assertGreater(record["cpu_seconds"], 1.0)


class CancelTest(StoreCase):
    def test_a_cancel_records_who_asked_in_its_event(self):
        queued = self.store.submit(["true"], priority="checks", cores=1, mem_gb=1)
        running = self.store.submit(["true"], priority="checks", cores=1, mem_gb=1)
        self.store.claim(running)
        self.store.cancel(job_id=queued, by=jx.PERSON)
        self.store.cancel(job_id=running)
        self.assertEqual([e["detail"] for e in self.store.events(queued) if e["kind"] == "cancelled"], ["while queued by person"])
        self.assertEqual([e["detail"] for e in self.store.events(running) if e["kind"] == "cancel-requested"], [None])

    def test_cancel_by_key_ends_queued_and_running_jobs_and_their_child_processes(self):
        executor = self.executor()
        child_pid = Path(self.tmp.name) / "child.pid"
        running = self.submit(["/bin/sh", "-c", "sleep 60 & echo $! > %s; wait" % child_pid], cancel_key="pr-1@a")
        self.until(lambda: child_pid.exists() and child_pid.read_text().strip(), executor=executor)
        waiting = self.submit(["true"], cancel_key="pr-1@a", after=[running])
        other = self.submit(["sleep", "60"], cancel_key="pr-2@b")
        self.until(lambda: self.store.job(other)["state"] == "running", executor=executor)
        self.assertEqual(self.store.cancel(key="pr-1@a"), {"queued": 1, "running": 1})
        self.until(lambda: self.store.job(running)["state"] == "cancelled", executor=executor)
        self.assertEqual(self.store.job(waiting)["state"], "cancelled")
        self.assertEqual(self.store.job(other)["state"], "running")
        pid = int(child_pid.read_text())
        self.until(lambda: not alive(pid))
        self.assertIsNotNone(self.store.job(running)["finished_at"])

    def test_critical_pressure_queues_the_newest_job_of_the_lowest_class_again(self):
        executor = self.executor()
        keep = self.submit(["sleep", "60"], priority="landing")
        older = self.submit(["sleep", "60"], priority="worker")
        self.until(lambda: self.store.job(older)["state"] == "running", executor=executor)
        newest = self.submit(["sleep", "60"], priority="worker")
        self.until(lambda: self.store.job(newest)["state"] == "running", executor=executor)
        self.reading = host(pressure=4, at=time.time())
        self.until(lambda: self.store.job(newest)["state"] == "queued", executor=executor)
        self.assertEqual([self.store.job(n)["state"] for n in (keep, older)], ["running", "running"])
        self.assertTrue(any(e["kind"] == "requeued" for e in self.store.events(newest)))

    def test_critical_pressure_queues_one_job_again_a_minute_whatever_the_readings_between(self):
        clock = [time.time()]
        executor = jx.Executor(self.store, read=lambda: self.reading, budget=BUDGET, clock=lambda: clock[0])
        self.executors.append(executor)
        numbers = [self.submit(["sleep", "60"], priority="worker") for _ in range(3)]
        for number in numbers:
            self.store.claim(number)
        requeued = lambda: [n for n in numbers if self.store.job(n)["requeue_requested"]]  # noqa: E731
        executor.relieve(host(pressure=4, at=clock[0]), self.store.jobs(states=("running",)))
        self.assertEqual(len(requeued()), 1)
        for step in (15, 15, 15):  # the 15-second readings of the same minute, all critical
            clock[0] += step
            executor.relieve(host(pressure=4, at=clock[0]), self.store.jobs(states=("running",)))
        self.assertEqual(len(requeued()), 1, "the readings of one minute queue one job again, as the minute sample did")
        clock[0] += host_budget.RELIEVE_SECONDS - 45
        executor.relieve(host(pressure=4, at=clock[0]), self.store.jobs(states=("running",)))
        self.assertEqual(len(requeued()), 2)

    def test_relief_queues_again_the_newest_job_of_the_lowest_class_that_declares(self):
        def job(number, priority, started, cores=4, **flags):
            return dict({"id": number, "priority": priority, "started_at": started, "cores": cores, "mem_gb": 0,
                         "cancel_requested": False, "requeue_requested": False}, **flags)
        running = [job(1, "worker", 10), job(2, "checks", 20), job(3, "worker", 30), job(4, "worker", 40, cores=0)]
        now, critical = time.time(), host(pressure=4, at=time.time())
        self.assertEqual(host_budget.relief(critical, running, now, None)["id"], 3, "the newest of the lowest class that declares")
        self.assertEqual(host_budget.relief(critical, running[:2], now, None)["id"], 1, "a lower class before a newer job")
        self.assertEqual(host_budget.relief(critical, [job(1, "worker", 10, requeue_requested=True)], now, None), None)
        self.assertEqual(host_budget.relief(critical, [job(1, "worker", 10, cancel_requested=True)], now, None), None)
        self.assertEqual(host_budget.relief(host(pressure=3, at=now), running, now, None), None, "only the critical step")
        self.assertEqual(host_budget.relief(host(pressure=4, at=now - 1000), running, now, None), None, "a stale reading")
        self.assertEqual(host_budget.relief(critical, running, now, now - host_budget.RELIEVE_SECONDS + 1), None, "once a minute")
        self.assertEqual(host_budget.relief(critical, running, now, now - host_budget.RELIEVE_SECONDS)["id"], 3)
        self.assertEqual(host_budget.relief(critical, [], now, None), None)

    def test_a_job_the_idle_rule_started_and_pressure_queued_again_waits_while_the_pressure_stands(self):
        executor = self.executor()
        claimed = lambda: [e["detail"] for e in self.store.events(big) if e["kind"] == "claimed"]  # noqa: E731
        self.reading = host(mem=55, at=time.time())  # over the stop line, nothing running
        big = self.submit(["sleep", "60"], priority="checks", mem_gb=60)
        self.until(lambda: self.store.job(big)["state"] == "running", executor=executor)
        self.assertIn(job_needs.IDLE_NOTE, claimed()[0])
        self.reading = host(mem=55, pressure=4, at=time.time())
        self.until(lambda: self.store.job(big)["state"] == "queued", executor=executor)
        for _ in range(3):  # the pressure stands: the idle rule does not start it again
            self.reading = host(mem=55, pressure=4, at=time.time())
            self.assertEqual(executor.pass_once(), [])
        self.assertEqual(self.store.job(big)["state"], "queued")
        self.assertIn("critical", self.store.job(big)["wait_reason"])
        self.reading = host(mem=55, pressure=2, at=time.time())  # the pressure eased
        self.until(lambda: self.store.job(big)["state"] == "running", executor=executor)
        self.assertEqual(len(claimed()), 2)

    def test_the_store_counts_only_the_pressure_requeues_of_a_job_the_idle_rule_started(self):
        usual, idle, other = (self.submit(["sleep", "60"], priority="checks") for _ in range(3))
        for number, note in ((usual, None), (idle, job_needs.IDLE_NOTE), (other, job_needs.IDLE_NOTE)):
            for _ in range(2):
                attempt = self.store.claim(number, note=note)
                self.store.requeue(number, attempt, "memory pressure critical")
        attempt = self.store.claim(other, note=job_needs.IDLE_NOTE)
        self.store.requeue(other, attempt, "devices not taken: gone")
        self.assertEqual(self.store.pressure_requeues([usual, idle, other]), {idle: 2, other: 2})
        attempt = self.store.claim(idle)  # claimed the usual way after: its next requeue is not the idle rule's
        self.store.requeue(idle, attempt, "memory pressure critical")
        self.assertEqual(self.store.pressure_requeues([idle]), {idle: 2})

    def test_a_job_pressure_queued_again_twice_through_relieve_is_no_longer_started_by_the_idle_rule(self):
        executor = self.executor()
        big = self.submit(["sleep", "60"], priority="checks", mem_gb=60)
        for _ in range(2):
            self.reading = host(mem=55, at=time.time())
            self.until(lambda: self.store.job(big)["state"] == "running", executor=executor)
            executor.relieved_at = None  # the minute between two relieves has passed
            self.reading = host(mem=55, pressure=4, at=time.time())
            self.until(lambda: self.store.job(big)["state"] == "queued", executor=executor)
        self.assertEqual(self.store.pressure_requeues([big]), {big: 2})
        small = self.submit(["sleep", "60"], priority="checks", mem_gb=1)
        self.reading = host(mem=30, at=time.time())  # the pressure eased; the big job is over its line
        self.assertEqual(executor.pass_once(), [small], "the small job passes: the big one holds back no one")
        self.assertEqual(self.store.job(big)["state"], "queued")
        self.assertIn("critical memory pressure requeued it 2 times after the idle rule started it",
                      self.store.job(big)["wait_reason"])

    def test_critical_pressure_passes_over_a_job_that_declared_no_cores_and_no_memory(self):
        """A worker job waiting for its child declares nothing, so requeuing it would free nothing declared."""
        executor = self.executor()
        build = self.submit(["sleep", "60"], priority="checks")
        self.until(lambda: self.store.job(build)["state"] == "running", executor=executor)
        seat = self.submit(["sleep", "60"], priority="worker", cores=0, mem_gb=0, resources={"worker": 1})
        self.until(lambda: self.store.job(seat)["state"] == "running", executor=executor)
        self.reading = host(pressure=4, at=time.time())
        self.until(lambda: self.store.job(build)["state"] == "queued", executor=executor)
        self.assertEqual(self.store.job(seat)["state"], "running")


class RerunTest(StoreCase):
    """A rerun in place is a new attempt of the same job, and a dependent waits for it."""

    def test_a_dependent_of_a_failed_job_is_ended_and_a_rerun_of_both_runs_them_in_order(self):
        executor = self.executor()
        flag = Path(self.tmp.name) / "pass"
        first = self.submit(["/bin/sh", "-c", "test -e %s" % flag], cancel_key="gate:x#1@a")
        after = self.submit(["true"], cancel_key="gate:x#1@a", after=[first])
        self.until(lambda: self.store.job(after)["state"] == "cancelled", executor=executor)
        self.assertEqual(self.store.job(first)["state"], "failed")
        self.assertIn(("cancelled", "dependency: after job %d, which is failed" % first),
                      [(e["kind"], e["detail"]) for e in self.store.events(after)])
        flag.write_text("")
        env = {"PATH": os.environ["PATH"]}
        self.assertTrue(self.store.rerun(first, "the job types ran again", env=env))
        self.assertTrue(self.store.rerun(after, "the job types ran again", env=env))
        executor.pass_once()
        self.assertEqual(self.store.job(after)["state"], "queued", "it waits for the first job's new attempt")
        self.until(lambda: self.store.job(after)["state"] == "succeeded", executor=executor)
        self.assertEqual(self.store.job(first)["attempt"], 2)
        self.assertEqual([a["outcome"] for a in self.store.attempts(first)], ["failed", "succeeded"])
        self.assertIn(("rerun", "the job types ran again"), [(e["kind"], e["detail"]) for e in self.store.events(first)])

    def test_a_dependency_rerun_before_the_ending_keeps_its_dependent_queued(self):
        first = self.submit(["true"])
        after = self.submit(["true"], after=[first])
        with self.store.transaction() as con:
            con.execute("UPDATE jobs SET state = 'failed', finished_at = 1 WHERE id = ?", (first,))
        self.assertTrue(self.store.rerun(first, "by hand", env={}))
        self.assertFalse(self.store.end_stranded(after, first, "failed"), "the stale reading of the dependency ends nothing")
        self.assertEqual(self.store.job(after)["state"], "queued")

    def test_a_job_behind_a_cancelled_dependency_is_ended_and_so_is_the_one_behind_it(self):
        executor = self.executor()
        first = self.submit(["true"], after=[self.submit(["sleep", "60"])])
        second = self.submit(["true"], after=[first])
        self.store.cancel(job_id=first)
        executor.pass_once()
        self.assertEqual([self.store.job(n)["state"] for n in (first, second)], ["cancelled", "cancelled"])
        self.assertIn(("cancelled", "dependency: after job %d, which is cancelled" % first),
                      [(e["kind"], e["detail"]) for e in self.store.events(second)])

    def test_a_job_behind_a_queued_running_or_lost_dependency_keeps_waiting(self):
        executor = self.executor()
        running = self.submit(["sleep", "60"])
        queued = self.submit(["true"], after=[running])
        lost = self.submit(["true"])
        behind_lost = self.submit(["true"], after=[lost])
        with self.store.transaction() as con:
            con.execute("UPDATE jobs SET state = 'lost', finished_at = 1 WHERE id = ?", (lost,))
        executor.pass_once()
        self.assertEqual(self.store.job(queued)["state"], "queued")
        self.assertEqual(self.store.job(behind_lost)["state"], "queued")
        self.assertEqual(self.store.job(behind_lost)["wait_reason"], "dependency: after job %d, which is lost" % lost)

    def test_a_rerun_attempt_starts_with_an_empty_artifacts_folder_and_the_earlier_files_sit_under_its_attempt_folder(self):
        # a second attempt wrote beside attempt 1's files, so its receipt hashed a folder it did not vouch for
        executor = self.executor()
        script = ('if [ "$FACCI_JOB_ATTEMPT" = 1 ]; then mkdir -p "$FACCI_JOB_ARTIFACTS/proof/shard" && echo one > "$FACCI_JOB_ARTIFACTS/proof/shard/a.log";'
                  ' else ls -A "$FACCI_JOB_ARTIFACTS" > "$FACCI_JOB_ARTIFACTS/../seen"; mkdir -p "$FACCI_JOB_ARTIFACTS/proof/shard" && echo two > "$FACCI_JOB_ARTIFACTS/proof/shard/b.log"; fi')
        number = self.submit(["/bin/sh", "-c", script])
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)
        folder = Path(self.store.job(number)["artifacts"])
        self.assertTrue(self.store.rerun(number, "again", env={"PATH": os.environ["PATH"]}))
        self.until(lambda: self.store.job(number)["state"] == "succeeded" and self.store.job(number)["attempt"] == 2, executor=executor)
        self.assertEqual((folder.parent / "seen").read_text(), "")
        self.assertEqual(sorted(p.name for p in (folder / "proof" / "shard").iterdir()), ["b.log"])
        self.assertEqual((folder.parent / "attempt-1" / "proof" / "shard" / "a.log").read_text(), "one\n")

    def test_a_rerun_attempts_folder_holds_its_own_files_alone(self):
        executor = self.executor()
        shard = '"$FACCI_JOB_ARTIFACTS/proof/android/android/shard-1-emulator-5570"'
        script = ('mkdir -p %s && if [ "$FACCI_JOB_ATTEMPT" = 1 ]; then echo warm > %s/warm-up-device-1.log; echo x > %s/infrastructure.xml;'
                  ' else echo ok > %s/case-1.log; fi' % ((shard,) * 4))
        number = self.submit(["/bin/sh", "-c", script])
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)
        self.assertTrue(self.store.rerun(number, "emulator timed out", env={"PATH": os.environ["PATH"]}))
        self.until(lambda: self.store.job(number)["state"] == "succeeded" and self.store.job(number)["attempt"] == 2, executor=executor)
        folder = Path(self.store.job(number)["artifacts"]) / "proof/android/android/shard-1-emulator-5570"
        self.assertEqual([p.name for p in folder.iterdir()], ["case-1.log"])

    def test_files_placed_in_a_reused_jobs_folder_move_to_attempt_0_when_it_is_rerun(self):
        executor = self.executor()
        number = self.submit(["/bin/sh", "-c", 'ls -A "$FACCI_JOB_ARTIFACTS" > "$FACCI_JOB_ARTIFACTS/../seen"'])
        folder = Path(self.store.job(number)["artifacts"])
        (folder / "receipts").mkdir(parents=True)  # a reused result's placed files, before any attempt
        (folder / "receipts" / "r.json").write_text("{}")
        with self.store.transaction() as con:
            con.execute("UPDATE jobs SET state = 'succeeded', exit_code = 0, finished_at = 1 WHERE id = ?", (number,))
        self.assertTrue(self.store.rerun(number, "again", env={"PATH": os.environ["PATH"]}))
        self.until(lambda: self.store.job(number)["state"] == "succeeded" and self.store.job(number)["attempt"] == 1, executor=executor)
        self.assertNotIn("receipts", (folder.parent / "seen").read_text())
        self.assertEqual((folder.parent / "attempt-0" / "receipts" / "r.json").read_text(), "{}")

    def test_a_move_that_fails_is_one_line_in_the_job_log_and_the_attempt_runs(self):
        with unittest.mock.patch.object(Path, "rename", side_effect=OSError("denied")):
            folder = Path(self.tmp.name) / "a"
            folder.mkdir()
            (folder / "x").write_text("1")
            self.assertEqual(supervisor.shelve_artifacts(folder, 2), (None, "denied"))
        self.assertEqual(supervisor.shelve_artifacts(Path(self.tmp.name) / "empty-none", 2)[0], None)

    def test_a_first_attempt_and_an_empty_folder_leave_no_attempt_folder(self):
        executor = self.executor()
        number = self.submit(["true"])
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)
        self.assertTrue(self.store.rerun(number, "again", env={"PATH": os.environ["PATH"]}))
        self.until(lambda: self.store.job(number)["attempt"] == 2 and self.store.job(number)["state"] == "succeeded", executor=executor)
        self.assertEqual([p.name for p in Path(self.store.job(number)["log"]).parent.glob("attempt-*")], [])

    def test_only_a_finished_job_is_rerun_and_its_environment_is_supplied_again(self):
        executor = self.executor()
        queued = self.submit(["true"], after=[self.submit(["sleep", "60"])])
        self.assertFalse(self.store.rerun(queued, "not finished"))
        self.assertFalse(self.store.rerun(9999, "no such job"))
        done = self.submit(["true"], env={"PATH": os.environ["PATH"], "TOKEN_X": "secret"})
        self.until(lambda: self.store.job(done)["state"] == "succeeded", executor=executor)
        self.assertEqual(self.store.env(done), {})
        self.assertTrue(self.store.rerun(done, "again", env={"ONLY": "1"}))
        self.assertEqual(self.store.env(done), {"ONLY": "1"})
        self.assertEqual(self.store.job(done)["env_keys"], ["ONLY"])

    def test_a_rerun_keeps_the_devices_a_job_declares_and_drops_its_last_grant(self):
        done = self.submit(["true"], devices={"emulator": 2})
        with self.store.transaction() as con:  # its last attempt ran with one device after a fallback wait
            con.execute("UPDATE jobs SET state = 'succeeded', exit_code = 0, finished_at = 1, launched_at = 1,"
                        " devices_granted = ?, fallback_since = 1 WHERE id = ?", (json.dumps({"emulator": 1}), done))
        self.assertTrue(self.store.rerun(done, "again", env={}))
        job = self.store.job(done)
        self.assertEqual((job["state"], job["devices"], job["devices_granted"], job["launched_at"], job["fallback_since"]),
                         ("queued", {"emulator": 2}, {}, None, None))

    def test_keyed_lists_a_keys_jobs(self):
        first, other, second = (self.submit(["true"], cancel_key=key) for key in ("a", "b", "a"))
        self.assertEqual([j["id"] for j in self.store.keyed("a")], [first, second])

    def test_jobs_filters_on_meta_in_the_store(self):
        nightly = self.submit(["true"], meta={"main_device": "nightly", "ref": "main"})
        self.submit(["true"], meta={"main_device": "four-hourly", "ref": "main"})
        self.submit(["true"])
        other = self.submit(["true"], meta={"main_device": "nightly", "ref": "ticket"})
        self.assertEqual([j["id"] for j in self.store.jobs(meta={"main_device": "nightly"})], [nightly, other])
        self.assertEqual([j["id"] for j in self.store.jobs(meta={"main_device": "nightly", "ref": "main"})], [nightly])
        self.assertEqual([j["id"] for j in self.store.jobs(("queued",), {"main_device": "nightly", "ref": "ticket"})], [other])
        self.assertEqual(len(self.store.jobs()), 4)


class CommandTest(StoreCase):
    def setUp(self):
        super().setUp()
        # A suite run as a live job inherits FACCI_JOB_ID, which `submit` takes as its parent: none is in this store.
        saved = os.environ.pop("FACCI_JOB_ID", None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, "FACCI_JOB_ID", saved)

    def run_command(self, *args, env=None):
        return subprocess.run([sys.executable, str(SCRIPT), "--store", str(self.dir), *args],
                              capture_output=True, text=True, timeout=30, env=env)

    def test_submit_stores_only_named_variables_never_a_session_secret(self):
        secrets = {"GEMINI_API_KEY": "stand-in", "CLAUDE_CODE_MESSAGING_TOKEN": "stand-in", "SSH_AUTH_SOCK": "stand-in",
                   "UNKNOWN_SERVICE_TOKEN": "stand-in", "GH_TOKEN": "stand-in"}
        env = dict(secrets, PATH=os.environ["PATH"], HOME="/home/x")
        out = self.run_command("submit", "--priority", "checks", "--", "true", env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        shown = json.loads(self.run_command("show", out.stdout.split()[1], "--json").stdout)
        self.assertEqual(set(shown["env_keys"]) - {"LC_CTYPE"}, {"HOME", "PATH"})  # Python sets LC_CTYPE in a child

    def test_session_env_keeps_the_named_variables_and_the_callers_extra_names(self):
        environ = {"PATH": "/bin", "FACCI_X": "1", "SSH_AUTH_SOCK": "stand-in", "GITHUB_TOKEN": "stand-in"}
        self.assertEqual(jx.session_env(environ), {"PATH": "/bin"})
        self.assertEqual(jx.session_env(environ, extra=("FACCI_X",)), {"PATH": "/bin", "FACCI_X": "1"})
        for name in ("SSH_AUTH_SOCK", "GH_TOKEN", "GITHUB_TOKEN", "GEMINI_API_KEY", "CLAUDE_CODE_MESSAGING_TOKEN"):
            self.assertNotIn(name, job_env.SESSION_ENV)

    def test_the_session_names_are_those_that_mean_something_on_any_mac(self):
        own = {name for name in job_env.SESSION_ENV if name.startswith(("FACCI_", "HEAVY_"))}
        self.assertEqual(own, {"FACCI_ROOT", "FACCI_JOBS", "FACCI_JOB_STORE", "FACCI_JOB_TICKET", "HEAVY_LEASE_HELD"})
        self.assertEqual({name for name in job_env.SESSION_ENV if name.startswith("ANDROID_")},
                         {"ANDROID_HOME", "ANDROID_SDK_ROOT", "ANDROID_AVD_HOME", "ANDROID_USER_HOME", "ANDROID_EMULATOR_HOME"})

    def test_submit_list_show_and_cancel_from_the_command_line(self):
        out = self.run_command("submit", "--priority", "checks", "--cores", "2", "--mem", "3", "--key", "pr-9@h",
                               "--resource", "phone", "--", "echo", "hi")
        self.assertEqual(out.returncode, 0, out.stderr)
        number = int(out.stdout.split()[1])
        listed = self.run_command("list")
        self.assertIn("%d queued" % number, listed.stdout)
        shown = json.loads(self.run_command("show", str(number), "--json").stdout)
        self.assertEqual((shown["cores"], shown["mem_gb"], shown["resources"]), (2, 3, {"phone": 1}))
        self.assertEqual(shown["command"], ["echo", "hi"])
        self.assertNotIn("env", shown, "show never prints the environment's values")
        self.assertIn("PATH", shown["env_keys"])
        cancelled = self.run_command("cancel", "--key", "pr-9@h")
        self.assertIn("1 queued", cancelled.stdout)
        self.assertEqual(self.store.job(number)["state"], "cancelled")

    def test_list_shows_the_start_order(self):
        now = time.time()
        run, child, checks, landing = (self.store.submit(["true"], env={}, queued_at=now - age, **more) for age, more in (
            (900, dict(priority="checks", meta={"kind": "interactive"})), (60, dict(priority="child")),
            (600, dict(priority="checks")), (30, dict(priority="landing"))))
        listed = json.loads(self.run_command("list", "--json").stdout)
        self.assertEqual([j["id"] for j in listed if j["state"] == "queued"], [landing, checks, child, run])

    def test_raise_and_lower_and_the_submit_flags_from_the_command_line(self):
        out = self.run_command("submit", "--priority", "checks", "--raise", "--ticket", "acme/shop#9", "--", "true")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("RAISED by", self.run_command("list").stdout)
        shown = json.loads(self.run_command("show", "1", "--json").stdout)
        self.assertEqual((shown["raised"], shown["ticket"]), (True, "acme/shop#9"))
        lowered = self.run_command("lower", "1", "--by", "owner")
        self.assertEqual(lowered.returncode, 0, lowered.stderr)
        self.assertNotIn("RAISED", self.run_command("list").stdout)
        self.assertEqual(self.run_command("raise", "1", "--by", "owner").returncode, 0)
        self.assertEqual((self.store.job(1)["raised"], self.store.job(1)["raised_by"]), (True, "owner"))
        self.assertEqual(self.run_command("raise").returncode, 2)
        self.assertEqual(self.run_command("raise", "99").returncode, 1)

    def list_ids(self, *args):
        return sorted(j["id"] for j in json.loads(self.run_command("list", "--all", "--json", *args).stdout))  # list order is not under test

    def list_filter_jobs(self):
        """Four jobs: 1 a ticket's old finished one, 2 its recent queued one, 3 another ticket's, 4 of another type."""
        now = time.time()
        old = self.store.submit(["true"], env={}, priority="checks", cancel_key="acme/shop#50@aaa1111", queued_at=now - 7200,
                                meta={"job_type": "backend"})
        with self.store.transaction() as con:
            con.execute("UPDATE jobs SET state = 'succeeded', finished_at = ? WHERE id = ?", (now - 7000, old))
        new = self.store.submit(["true"], env={}, priority="checks", cancel_key="acme/shop#50@bbb2222", queued_at=now - 60,
                                meta={"job_type": "backend"})
        other = self.store.submit(["true"], env={}, priority="checks", cancel_key="acme/shop#51@ccc3333", queued_at=now - 30,
                                  meta={"job_type": "helpers"})
        typed = self.store.submit(["true"], env={}, priority="checks", queued_at=now - 20, meta={"job_type": "helpers"})
        return old, new, other, typed

    def test_list_key_narrows_to_the_jobs_whose_key_holds_the_text(self):
        old, new, other, typed = self.list_filter_jobs()
        self.assertEqual(self.list_ids("--key", "shop#50"), [old, new])
        self.assertEqual(self.list_ids("--key", "ccc3333"), [other])
        self.assertEqual(self.list_ids(), [old, new, other, typed])

    def test_list_since_takes_an_iso_time_or_hours_and_matches_finish_or_queue(self):
        old, new, other, typed = self.list_filter_jobs()
        self.assertEqual(self.list_ids("--since", "3h"), [old, new, other, typed])
        self.assertEqual(self.list_ids("--since", "1h"), [new, other, typed])
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 100))
        self.assertEqual(self.list_ids("--since", stamp), [new, other, typed])
        self.assertEqual(self.run_command("list", "--since", "soon").returncode, 2)

    def test_list_since_keeps_a_job_still_queued_or_running_whatever_its_queue_time(self):
        now = time.time()
        live = self.store.submit(["true"], env={}, priority="checks", queued_at=now - 7200)
        with self.store.transaction() as con:
            con.execute("UPDATE jobs SET state = 'running', started_at = ? WHERE id = ?", (now - 7000, live))
        self.assertEqual(self.list_ids("--since", "1h"), [live])

    def test_list_id_repeats_and_type_matches_meta_job_type(self):
        old, new, other, typed = self.list_filter_jobs()
        self.assertEqual(self.list_ids("--id", str(old), "--id", str(other)), [old, other])
        self.assertEqual(self.list_ids("--type", "helpers"), [other, typed])

    def test_list_filters_combine_with_and_and_work_without_all_or_json(self):
        old, new, other, typed = self.list_filter_jobs()
        self.assertEqual(self.list_ids("--key", "shop#50", "--since", "1h"), [new])
        self.assertEqual(self.list_ids("--key", "shop#5", "--type", "helpers"), [other])
        text = self.run_command("list", "--key", "shop#50").stdout  # no --all: the queued ones only
        self.assertIn("%d queued" % new, text)
        self.assertNotIn("%d queued" % other, text)
        self.assertNotIn("%d succeeded" % old, text)

    def test_processes_racing_on_a_new_store_all_submit_and_read(self):
        # Seen in a real run: a submit beside a starting executor failed with "database is locked".
        # 30 processes released at one instant on a fresh store, each submitting or reading, over several rounds.
        context = multiprocessing.get_context("fork")
        failures = []
        for round_ in range(4):
            folder = Path(self.tmp.name) / ("race-%d" % round_)
            barrier, results = context.Barrier(30), context.Queue()
            procs = [context.Process(target=race_one, args=(folder, barrier, results, i)) for i in range(30)]
            for proc in procs:
                proc.start()
            outcomes = [results.get(timeout=120) for _ in procs]
            for proc in procs:
                proc.join(60)
            failures += [o for o in outcomes if o != "ok"]
        self.assertEqual(failures, [])

    def test_submit_and_wait_streams_the_log_and_returns_the_exit(self):
        load = Path(self.tmp.name) / "load.jsonl"
        load.write_text(json.dumps({"at": jx.iso(time.time()), "cpu_busy": 0, "mem_used_gb": 0, "pressure": 1}))
        self.dir.mkdir(parents=True, exist_ok=True)
        executor = subprocess.Popen([sys.executable, str(SCRIPT), "--store", str(self.dir), "executor", "--load",
                                     str(load)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: executor.poll() is None and (executor.kill(), executor.wait()))
        log = io.BytesIO()
        code = jx.submit_and_wait(self.store, ["/bin/sh", "-c", "echo streamed; exit 5"], log=log,
                                  priority="checks", cores=0, mem_gb=0)
        self.assertEqual(code, 5)
        self.assertIn(b"streamed", log.getvalue())

    def test_submit_wait_runs_the_job_and_returns_its_exit(self):
        executor = self.executor()
        proc = subprocess.Popen([sys.executable, str(SCRIPT), "--store", str(self.dir), "submit", "--priority", "checks",
                                 "--wait", "--", "/bin/sh", "-c", "echo streamed; exit 4"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.until(lambda: proc.poll() is not None, executor=executor)
        self.assertEqual(proc.returncode, 4)
        self.assertIn("streamed", proc.stdout.read())
        proc.stdout.close()
        proc.stderr.close()


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # a zombie child of the test's own shell counts as ended
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


class ReaderAndSharedRulesTest(unittest.TestCase):
    """The read-only store, the shared freshness and place rules, the executor's lock retry."""

    def test_fresh_is_one_rule_for_a_sample(self):
        host = host_budget.Host(1000.0, 10, 10, 1)
        self.assertTrue(jx.fresh(host, 1000 + facci_util.HOST_STALE_SECONDS))
        self.assertFalse(jx.fresh(host, 1000 + facci_util.HOST_STALE_SECONDS + 1))
        self.assertFalse(jx.fresh(host, 1000 - 61))
        self.assertFalse(jx.fresh(jx.NO_HOST, 1000))

    def test_which_waits_hold_a_place(self):
        for kind, text, holds in (("cpu", "CPU: 9 of 8", True), ("memory", "memory: 50 GB used", True), ("pending", "next pass", True),
                                  ("dependency", "after 3", False), ("resource", "phone", False), ("sample", "no host sample", False),
                                  ("resource", "never fits: needs 3 emulator; the cap is 2", False)):
            self.assertEqual(jx.holds_place(kind, text), holds, (kind, text))

    def test_a_job_over_its_memory_line_holds_a_place(self):
        job = {"id": 1, "priority": "worker", "cores": 1, "mem_gb": 80, "queued_at": 0, "after": [], "resources": {}}
        busy = {"id": 9, "priority": "checks", "cores": 1, "mem_gb": 1, "queued_at": 0, "after": [], "resources": {},
                "started_at": 400.0}
        waits = admission.plan([job], [busy], host_budget.Host(1000.0, 10, 10, 1), BUDGET, 1000.0, {}).waits
        self.assertTrue(jx.holds_place(*waits[1]), "a job over its line waits its turn and holds a place")

    def test_a_read_only_store_reads_and_never_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "jobs"
            writer = jx.Store(folder)
            number = writer.submit(["true"], priority="checks", env={})
            before = (folder / "jobs.sqlite").read_bytes()
            reader = jx.Store(folder, readonly=True)
            self.assertEqual([j["id"] for j in reader.jobs(states=("queued",))], [number])
            with self.assertRaises(jx.StoreError):
                reader.submit(["true"], priority="checks")
            with self.assertRaises(jx.StoreError):
                reader.cancel(job_id=number)
            self.assertEqual(writer.job(number)["state"], "queued")
            self.assertEqual((folder / "jobs.sqlite").read_bytes(), before)

    @unittest.skipUnless(Path("/usr/bin/python3").exists(), "the launchd services run under /usr/bin/python3, absent here")
    def test_a_read_only_store_reads_a_wal_store_with_no_side_files_under_the_system_python(self):
        # The services' interpreter cannot open a WAL store read-only without its -wal and -shm files, and they are
        # absent whenever no writer holds the store.
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "jobs"
            number = jx.Store(folder).submit(["true"], priority="checks", env={})
            db = folder / "jobs.sqlite"
            con = sqlite3.connect(str(db))
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            con.close()
            for suffix in ("-wal", "-shm"):
                (folder / ("jobs.sqlite" + suffix)).unlink(missing_ok=True)
                self.assertFalse((folder / ("jobs.sqlite" + suffix)).exists(), suffix)
            code = ("import sys; sys.path.insert(0, %r); import job_executor as jx; "
                    "print([j['id'] for j in jx.Store(sys.argv[1], readonly=True).jobs()])" % str(RUNNER))
            out = subprocess.run(["/usr/bin/python3", "-B", "-c", code, str(folder)], capture_output=True, text=True, timeout=60)
            self.assertEqual((out.returncode, out.stdout.strip()), (0, "[%d]" % number), out.stderr)

    def test_a_read_only_connection_refuses_a_write_and_a_missing_store_stays_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "jobs"
            number = jx.Store(folder).submit(["true"], priority="checks", env={})
            con = jx.Store(folder, readonly=True).connect_readonly()
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    con.execute("UPDATE jobs SET state='cancelled'")
            finally:
                con.close()
            self.assertEqual(jx.Store(folder).job(number)["state"], "queued")
            empty = Path(tmp) / "empty"
            empty.mkdir()
            with self.assertRaises(jx.StoreError):
                jx.Store(empty, readonly=True).jobs()
            self.assertFalse((empty / "jobs.sqlite").exists())

    def test_a_read_only_store_refuses_a_missing_or_other_version_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(jx.StoreError):
                jx.Store(Path(tmp) / "none", readonly=True).jobs()
            self.assertFalse((Path(tmp) / "none").exists())
            folder = Path(tmp) / "jobs"
            jx.Store(folder).submit(["true"], priority="checks", env={})
            con = sqlite3.connect(str(folder / "jobs.sqlite"))
            con.execute("PRAGMA user_version = 9")
            con.commit()
            con.close()
            with self.assertRaises(jx.StoreError) as caught:
                jx.Store(folder, readonly=True).jobs()
            self.assertIn("schema version 9", str(caught.exception))

    def test_a_reader_reads_while_a_writer_holds_the_write_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "jobs"
            number = jx.Store(folder).submit(["true"], priority="checks", env={})
            holder = sqlite3.connect(str(folder / "jobs.sqlite"), isolation_level=None)
            holder.execute("BEGIN IMMEDIATE")
            try:
                self.assertEqual([j["id"] for j in jx.Store(folder, readonly=True).jobs()], [number])
            finally:
                holder.execute("ROLLBACK")
                holder.close()

    def test_an_executor_start_rides_out_a_probe_holding_the_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = jx.Store(Path(tmp) / "jobs")
            store.make_dir(store.dir)
            fd = os.open(store.dir / "executor.lock", os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            threading.Timer(0.3, lambda: (fcntl.flock(fd, fcntl.LOCK_UN), os.close(fd))).start()
            executor = jx.Executor(store, read=lambda: jx.NO_HOST, budget=BUDGET)
            executor.close()



class SupervisorMeterTest(unittest.TestCase):
    """The attempt's figures are the reaped leader's own rusage, not RUSAGE_CHILDREN's."""
    BURN = "import time\nt = time.time() + %s\nwhile time.time() < t: pass"

    class NoSample:
        def read_sample(self, number, attempt):
            return None

    def test_another_reaped_child_does_not_count_toward_the_attempts_cpu_seconds(self):
        leader = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        _, _, rusage = os.wait4(leader.pid, 0)
        subprocess.run([sys.executable, "-c", self.BURN % 1.0])  # a `ps` call or device command of the supervisor
        figures = supervisor.SupervisorMeter(self.NoSample(), 1, 1, leader.pid, None).reaped(rusage)
        self.assertLess(figures["cpu_seconds"], 0.5)
        self.assertAlmostEqual(figures["cpu_seconds"], round(rusage.ru_utime + rusage.ru_stime, 3), places=3)

    def test_a_leader_another_wait_reaped_falls_back_to_the_supervisors_children(self):
        subprocess.run([sys.executable, "-c", self.BURN % 0.3])
        figures = supervisor.SupervisorMeter(self.NoSample(), 1, 1, 0, None).reaped(None)
        self.assertGreater(figures["cpu_seconds"], 0.2)


class DiskIoTest(StoreCase):
    """The job store records each job's disk reads and writes, its whole tree included."""

    def running(self, **meta):
        number = self.submit(["true"], meta=meta) if meta else self.submit(["true"])
        raw = sqlite3.connect(str(self.dir / "jobs.sqlite"))
        raw.execute("UPDATE jobs SET state = 'running', attempt = 1, started_at = ? WHERE id = ?", (time.time() - 5, number))
        raw.commit()
        raw.close()
        return number

    def test_a_finished_or_requeued_attempt_records_its_bytes_read_beside_its_bytes_written(self):
        first, second = self.running(), self.running()
        self.assertTrue(self.store.finish(first, 1, "succeeded", exit_code=0, bytes_written=4096))
        self.store.record_reads(first, 1, 8192)
        self.assertTrue(self.store.requeue(second, 1, "pressure", bytes_written=10))
        self.store.record_reads(second, 1, 20)
        done = self.store.attempts(first)[0]
        self.assertEqual((done["bytes_read"], done["bytes_written"]), (8192, 4096))
        self.assertEqual((self.store.job(first)["bytes_read"], self.store.job(first)["bytes_written"]), (8192, 4096))
        again = self.store.attempts(second)[0]
        self.assertEqual((again["outcome"], again["bytes_read"], again["bytes_written"]), ("requeued", 20, 10))
        self.assertTrue(self.store.finish(first, 1, "succeeded", bytes_written=1) is False)  # no longer running

    def test_an_unmeasured_attempt_records_no_read_figure(self):
        number = self.running()
        self.store.finish(number, 1, "failed", exit_code=1)
        self.assertIsNone(self.store.job(number)["bytes_read"])
        self.assertIsNone(self.store.attempts(number)[0]["bytes_read"])

    def test_a_rusage_struct_reads_its_bytes_read_and_written_fields(self):
        if sys.platform != "darwin":
            self.skipTest("libproc is macOS's")
        import ctypes
        probe = job_sample.LibProc.__new__(job_sample.LibProc)
        probe.tick_s, probe.ctypes = 1e-9, ctypes
        probe.usage = (ctypes.c_uint64 * 40)()

        def fill(pid, flavor, buffer):
            words = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_uint64 * 40)).contents
            words[2 + 16], words[2 + 17] = 123, 456  # two words of the 16-byte uuid, then ri_diskio_bytesread and written
            return 0
        probe.lib = type("Lib", (), {"proc_pid_rusage": staticmethod(fill)})()
        probe.cpu(1)
        self.assertEqual(probe.last_io, (123, 456))
        probe.lib = type("Lib", (), {"proc_pid_rusage": staticmethod(lambda *a: -1)})()
        self.assertIsNone(probe.cpu(1))
        self.assertIsNone(probe.last_io)

    def test_read_processes_carries_each_processes_disk_figures_and_none_when_unread(self):
        ps = "100 1 100 1000 0:01.00 10:00 a\n101 1 101 1000 0:01.00 10:00 b\n"

        class Probe:
            last_io = None

            def cwd(self, pid):
                return "/x"

            def cpu(self, pid):
                self.last_io = (7, 9) if pid == 100 else None
                return 1.0 if pid == 100 else None
        done = subprocess.CompletedProcess([], 0, stdout=ps, stderr="")
        with unittest.mock.patch.object(subprocess, "run", return_value=done), \
                unittest.mock.patch.object(jx.sys, "platform", "darwin"), \
                unittest.mock.patch.object(job_sample.LibProc, "loaded", Probe()), \
                unittest.mock.patch.object(jx.job_devices, "footprint_kb", return_value=None):
            procs = job_sample.read_processes()
        self.assertEqual((procs[100].io_read, procs[100].io_written), (7, 9))
        self.assertEqual((procs[101].io_read, procs[101].io_written), (None, None))

    def test_a_group_member_started_in_its_own_group_is_read_by_the_live_reader(self):
        if sys.platform != "darwin":
            self.skipTest("libproc is macOS's")
        target = Path(self.tmp.name) / "big.bin"
        target.write_bytes(os.urandom(1024) * 4096)
        proc = subprocess.Popen([sys.executable, "-c", "import sys,time; sys.stdin.readline()"], stdin=subprocess.PIPE,
                                start_new_session=True)
        assert proc.stdin is not None
        stdin = proc.stdin
        self.addCleanup(proc.wait)
        self.addCleanup(stdin.close)
        found = supervisor.group_disk_io(proc.pid)
        self.assertEqual(list(found), [proc.pid])
        self.assertTrue(all(isinstance(n, int) and n >= 0 for n in found[proc.pid]))
        stdin.write(b"\n")
        stdin.flush()

    def figures(self, group_read, group_written, sampled=None, rusage_blocks=0):
        meter = supervisor.SupervisorMeter(unittest.mock.Mock(read_sample=lambda n, a: sampled), 1, 1, 77, None)
        io = {pid: (group_read[pid], group_written[pid]) for pid in group_read}
        usage = type("Rusage", (), {"ru_utime": 0.1, "ru_stime": 0.1, "ru_maxrss": 1, "ru_oublock": rusage_blocks})()
        with unittest.mock.patch.object(supervisor, "group_disk_io", return_value=io):
            meter.poll()
            return meter.reaped(usage)

    def test_a_child_processs_io_counts_under_its_job(self):
        got = self.figures({10: 1000, 11: 500}, {10: 200, 11: 50})
        self.assertEqual((got["bytes_read"], got["bytes_written"]), (1500, 250))

    def test_a_daemon_outside_the_group_adds_its_bytes_to_the_jobs(self):
        got = self.figures({10: 1000}, {10: 200}, sampled={"io_read": 4000, "io_written": 30})
        self.assertEqual((got["bytes_read"], got["bytes_written"]), (5000, 230))

    def test_an_attempt_nothing_could_read_records_no_read_figure(self):
        got = self.figures({}, {}, rusage_blocks=3)
        self.assertIsNone(got["bytes_read"])
        self.assertEqual(got["bytes_written"], 3 * supervisor.BLOCK_BYTES)

    def sample_job(self):
        return {"id": 7, "pid": 100, "pgid": 101, "cwd": "/runner/jobs", "started_at": NOW - 60}

    ROWS = [(100, 50, 100, 20_000, "/runner/jobs", "supervise 7"), (101, 100, 101, 80_000, "/ck/a", "java gradlew"),
            (300, 1, 300, 1_000_000, "/ck/a", "java GradleDaemon")]

    def io_table(self, io, age=3605.0):
        return {pid: proc._replace(io_read=io[pid][0], io_written=io[pid][1]) if pid in io else proc
                for pid, proc in table(self.ROWS, age=age).items()}

    def test_a_build_daemon_held_by_a_job_counts_only_the_io_since_the_job_held_it(self):
        sample, job = job_sample.JobSample(), self.sample_job()
        sample.take([job], {}, self.io_table({300: (1_000, 100)}), NOW)  # older than the job: counts from here
        sample.take([job], {}, self.io_table({300: (1_900, 150)}, age=3610.0), NOW + 5)
        sample.take([job], {}, self.io_table({300: (2_400, 170)}, age=3615.0), NOW + 10)
        state = sample.state[(7, None)]
        self.assertEqual((state["io_read"], state["io_written"]), (1_400, 70))

    def test_a_daemon_that_started_after_the_jobs_command_counts_whole(self):
        sample, job = job_sample.JobSample(), self.sample_job()
        sample.take([job], {}, self.io_table({300: (5_000, 400)}, age=10.0), NOW)
        state = sample.state[(7, None)]
        self.assertEqual((state["io_read"], state["io_written"]), (5_000, 400))

    def test_a_group_members_io_is_left_to_the_supervisors_poll(self):
        sample, job = job_sample.JobSample(), self.sample_job()
        sample.take([job], {}, self.io_table({101: (9_000, 900)}, age=10.0), NOW)
        state = sample.state[(7, None)]
        self.assertEqual((state["io_read"], state["io_written"]), (0, 0))

    def test_what_a_released_daemon_did_for_another_job_is_not_counted_when_held_again(self):
        sample, job = job_sample.JobSample(), self.sample_job()
        sample.take([job], {}, self.io_table({300: (1_000, 0)}), NOW)
        gone = {pid: p for pid, p in self.io_table({300: (50_000, 0)}, age=3610.0).items() if pid != 101}
        gone[300] = gone[300]._replace(cwd="/ck/other")  # not in the job's folder: held by no job
        sample.take([job], {}, gone, NOW + 5)
        sample.take([job], {}, self.io_table({300: (50_400, 0)}, age=3615.0), NOW + 10)
        self.assertEqual(sample.state[(7, None)]["io_read"], 400)

    def test_an_unreadable_process_counts_nothing_and_warns_once(self):
        sample, job = job_sample.JobSample(), self.sample_job()
        sample.take([job], {}, self.io_table({}, age=10.0), NOW)
        state = sample.state[(7, None)]
        self.assertEqual((state["io_read"], state["io_written"]), (0, 0))
        self.assertIn("were not read", sample.unread_warning())
        self.assertIsNone(sample.unread_warning(), "one warning only")
        sample.take([job], {}, self.io_table({}, age=10.0), NOW + 5)
        self.assertIsNone(sample.unread_warning())

    def test_a_daemon_one_job_held_and_another_holds_next_counts_only_the_delta_for_the_second(self):
        first = {"id": 7, "pid": 100, "pgid": 101, "cwd": "/runner/jobs", "started_at": NOW - 600, "attempt": 1}
        second = {"id": 8, "pid": 110, "pgid": 111, "cwd": "/runner/jobs", "started_at": NOW - 60, "attempt": 1}
        base = [(100, 50, 100, 20_000, "/runner/jobs", "supervise 7"), (101, 100, 101, 80_000, "/ck/a", "java gradlew"),
                (300, 1, 300, 1_000_000, "/ck/a", "java GradleDaemon")]
        other = [(110, 50, 110, 20_000, "/runner/jobs", "supervise 8"), (111, 110, 111, 80_000, "/ck/a", "java gradlew")]

        def at(rows, io, age):
            return {pid: p._replace(io_read=io[pid][0], io_written=io[pid][1]) if pid in io else p
                    for pid, p in table(rows, age=age).items()}
        sample = job_sample.JobSample()
        sample.take([first], {}, at(base, {300: (10_000, 0)}, 3600.0), NOW)  # job 7 first sees the daemon: counts from here
        sample.take([first], {}, at(base, {300: (10_500, 0)}, 3605.0), NOW + 5)  # job 7 held it: 500
        sample.take([second], {}, at(other + base[2:], {300: (10_900, 0)}, 3610.0), NOW + 10)  # job 7 ended; job 8 holds it
        self.assertEqual(sample.state[(7, 1)]["io_read"], 500)
        self.assertEqual(sample.state[(8, 1)]["io_read"], 400, "job 8 counts from the last reading, not the daemon's whole life")

    def test_a_restarted_executor_does_not_count_a_young_daemons_io_again(self):
        job = dict(self.sample_job(), attempt=1)
        sample = job_sample.JobSample()
        sample.take([job], {}, self.io_table({300: (5_000, 400)}, age=10.0), NOW)
        again = job_sample.JobSample()  # a restarted executor reads the sample file back
        again.state[(7, 1)] = json.loads(json.dumps(sample.state[(7, 1)]))
        again.take([job], {}, self.io_table({300: (5_300, 400)}, age=15.0), NOW + 5)
        self.assertEqual(again.state[(7, 1)]["io_read"], 5_300)

    def test_a_requeued_attempt_does_not_keep_the_reads_of_the_attempt_before(self):
        number = self.running()
        self.store.requeue(number, 1, "pressure")
        self.store.record_reads(number, 1, 77)
        raw = sqlite3.connect(str(self.dir / "jobs.sqlite"))
        raw.execute("UPDATE jobs SET state = 'running', attempt = 2 WHERE id = ?", (number,))
        raw.commit()
        raw.close()
        self.store.finish(number, 2, "failed", exit_code=1)
        self.assertIsNone(self.store.job(number)["bytes_read"])
        self.assertEqual(self.store.attempts(number)[0]["bytes_read"], 77)

    def test_the_disk_rows_read_only_the_recent_jobs_that_recorded_a_figure(self):
        done, bare = self.running(type="helper-tests"), self.running()
        self.store.finish(done, 1, "succeeded", exit_code=0, bytes_written=3)
        self.store.record_reads(done, 1, 4)
        self.store.finish(bare, 1, "succeeded", exit_code=0)
        rows = self.store.disk_rows(time.time() - 60)
        self.assertEqual([(r["meta"]["type"], r["bytes_read"], r["bytes_written"]) for r in rows], [("helper-tests", 4, 3)])
        self.assertEqual(self.store.disk_rows(time.time() + 60), [])

    def test_a_job_that_names_no_type_is_named_by_its_command_in_the_disk_rows(self):
        typed = self.running(job_type="android")
        plain = self.submit(["/bin/echo", "x"])
        raw = sqlite3.connect(str(self.dir / "jobs.sqlite"))
        raw.execute("UPDATE jobs SET state = 'running', attempt = 1 WHERE id = ?", (plain,))
        raw.commit()
        raw.close()
        for number in (typed, plain):
            self.store.finish(number, 1, "succeeded", exit_code=0, bytes_written=1)
        names = sorted(jx.job_type(r) or r["command"][0] for r in self.store.disk_rows(time.time() - 60))
        self.assertEqual(names, ["/bin/echo", "android"])

    def finished(self, kind, read, wrote, at=NOW - 60, **more):
        return dict({"id": 1, "command": ["x"], "meta": {"type": kind}, "finished_at": at, "bytes_read": read,
                     "bytes_written": wrote}, **more)

    def test_the_status_line_names_the_top_disk_users_of_the_last_hour(self):
        jobs = [self.finished("helper-tests", 2_000_000_000, 1_000_000_000), self.finished("helper-tests", 1_000_000_000, 0),
                self.finished("device-ios", 10, 20), self.finished("schedule", 500_000_000, 500_000_000),
                self.finished("worker", 100, 100), self.finished("old", 10 ** 12, 0, at=NOW - 7200),
                self.finished("unmeasured", None, None)]
        users = jx.top_disk_users(jobs, NOW)
        self.assertEqual([(u[0], u[1], u[2], u[3]) for u in users],
                         [("helper-tests", 3_000_000_000, 1_000_000_000, 2), ("schedule", 500_000_000, 500_000_000, 1),
                          ("worker", 100, 100, 1)])
        line = jx.disk_users_line(jobs, NOW)
        self.assertTrue(line.startswith("top disk users, last hour (lower bounds): helper-tests 3.0 GB read 1.0 GB written (2 jobs)"), line)
        self.assertEqual(jx.disk_users_line([], NOW), "top disk users, last hour: none recorded")

    def test_the_list_prints_the_top_disk_users_line_last(self):
        number = self.running()
        self.store.finish(number, 1, "succeeded", exit_code=0, bytes_written=2_000_000)
        self.store.record_reads(number, 1, 3_000_000)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            jx.main(["--store", str(self.dir), "list"])
        last = out.getvalue().strip().splitlines()[-1]
        self.assertIn("top disk users, last hour", last)
        self.assertIn("3.0 MB read 2.0 MB written (1 job)", last)


if __name__ == "__main__":
    unittest.main()
