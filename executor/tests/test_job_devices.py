"""Devices the job executor boots for a job: admission with device needs, the cap, the pool's locks,
the two-simulator fallback, and shutdown on every exit path."""
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
import unittest.mock
from pathlib import Path

RUNNER = Path(__file__).resolve().parents[1]
SCRIPT = RUNNER / "job_executor.py"
spec = importlib.util.spec_from_file_location("job_executor", SCRIPT)
jx = importlib.util.module_from_spec(spec)
sys.modules["job_executor"] = jx
spec.loader.exec_module(jx)
import admission  # noqa: E402
import host_budget  # noqa: E402
import job_store  # noqa: E402
import supervisor  # noqa: E402
jd = jx.job_devices
# A device provider's kinds, as docs/spec.md (Admission) words them: the settings of a pool of emulators and simulators.
PROVIDER = types.SimpleNamespace(
    device_kinds=lambda: {"emulator": {"cap": 2, "cores": 2, "mem_gb": 4, "fallback": False, "platform": "android"},
                          "simulator": {"cap": 2, "cores": 2, "mem_gb": 8, "fallback": True, "platform": "ios"},
                          "phone": {"cap": 1, "cores": 0, "mem_gb": 0, "optional": True, "platform": "android"}},
    device_driver=lambda kind, store_dir, job: (kind.name, job))
SET_PROVIDER = jd.provider  # the real one, for ProviderTest
jd.provider = lambda: PROVIDER

NOW = 1_800_000_000.0


def kinds(**more):
    data = {"emulator": {"cap": 2, "cores": 2, "mem_gb": 4}, "simulator": {"cap": 2, "cores": 2, "mem_gb": 8}}
    data.update(more)
    return jd.kinds(data)


def budget(**more):
    return host_budget.Budget(cpu_count=10, cpu_target_pct=80, target_line_gb=49, stop_line_gb=51, resources={"phone": 1},
                     devices=kinds(**more))


def job(id, cls="checks", cores=1, mem_gb=1, queued_at=NOW - 60, devices=None, **more):
    return dict({"id": id, "priority": cls, "cores": cores, "mem_gb": mem_gb, "resources": {}, "after": [],
                 "queued_at": queued_at, "started_at": None, "devices": devices or {}}, **more)


def host(cpu=10.0, mem=30.0, pressure=1, at=NOW - 5):
    return host_budget.Host(at=at, cpu_busy_pct=cpu, mem_used_gb=mem, pressure=pressure)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class DeviceAdmissionTest(unittest.TestCase):
    """plan() with devices: a device job's test is its own needs plus its devices' declared needs."""

    def plan(self, queued, running=(), reading=None, pool=None, plan_budget=None):
        return admission.plan(list(queued), list(running), reading or host(), plan_budget or budget(), NOW, {}, pool)

    def test_two_device_jobs_start_together_when_the_budget_has_room(self):
        result = self.plan([job(1, mem_gb=2, devices={"emulator": 1}), job(2, mem_gb=2, devices={"emulator": 1})])
        self.assertEqual(result.start, [1, 2])
        self.assertEqual(result.grants, {1: {"emulator": 1}, 2: {"emulator": 1}})

    def test_the_second_device_job_waits_with_a_memory_reason_when_the_budget_has_no_room(self):
        # 40 GB used: the first needs 2 + 4 for its emulator (46 GB), the second's 6 GB would pass the 49 GB line.
        result = self.plan([job(1, mem_gb=2, devices={"emulator": 1}), job(2, mem_gb=2, devices={"emulator": 1})],
                           reading=host(mem=40))
        self.assertEqual(result.start, [1])
        self.assertEqual(result.waits[2], ("memory", "memory: 46.0 GB used, needs 6 GB, target line 49 GB"))

    def test_a_device_counts_by_its_declared_needs_until_it_is_up_and_measured(self):
        started = NOW - 120
        booting = job(9, started_at=started, launched_at=None, devices={"emulator": 1}, devices_granted={"emulator": 1},
                      device_rows=[{"kind": "emulator", "state": "booting", "up_at": None}])
        measured = dict(booting, launched_at=started + 20,
                        device_rows=[{"kind": "emulator", "state": "up", "up_at": started + 20}])
        queued = [job(1, mem_gb=6)]
        # 40 + 1 (the booting job, young until its command starts) + 4 (its emulator) + 6 > 49.
        self.assertEqual(self.plan(queued, running=[booting], reading=host(mem=40)).waits[1][0], "memory")
        self.assertEqual(self.plan(queued, running=[measured], reading=host(mem=40)).start, [1])

    def test_a_device_jobs_own_needs_count_until_a_sample_after_its_command_starts(self):
        # Claimed 180 s ago, its command launched 1 s after the sample, after a long boot. Its own
        # 10 GB is not yet in the 30 GB measured, so a 12 GB job would pass the 49 GB line (30 + 10 + 12 = 52).
        launched = job(9, mem_gb=10, started_at=NOW - 180, launched_at=NOW - 4, devices_granted={"simulator": 1},
                       device_rows=[{"kind": "simulator", "state": "up", "up_at": NOW - 120}])
        result = self.plan([job(1, mem_gb=12)], running=[launched], reading=host(mem=30, at=NOW - 5))
        self.assertEqual(result.waits[1][0], "memory")

    def test_a_raised_job_waiting_on_a_device_holds_back_no_normal_job(self):
        raised = job(1, cls="worker", devices={"emulator": 1}, raised=True)
        result = self.plan([raised, job(2, cls="maintenance"), job(3, cls="landing")], pool={"emulator": 0})
        self.assertEqual(result.start, [3, 2])  # a `landing` job has place 1, ahead of the main job
        self.assertEqual(result.waits[1][0], "resource")

    def test_a_device_kind_is_held_up_to_its_cap_and_its_wait_holds_back_no_one(self):
        holder = job(9, started_at=NOW - 300, launched_at=NOW - 280, devices_granted={"emulator": 1},
                     device_rows=[{"kind": "emulator", "state": "up", "up_at": NOW - 280}])
        result = self.plan([job(1, cls="checks", devices={"emulator": 1}), job(2, cls="maintenance")],
                           running=[holder], plan_budget=budget(emulator={"cap": 1, "cores": 2, "mem_gb": 4}))
        self.assertEqual(result.start, [2])
        self.assertEqual(result.waits[1], ("resource", "device emulator: 0 of 1 free (cap 1, 1 held by jobs)"))

    def test_a_pool_device_another_run_holds_is_not_free(self):
        result = self.plan([job(1, devices={"emulator": 1})], pool={"emulator": 0})
        self.assertEqual(result.waits[1],
                         ("resource", "device emulator: 0 of 1 free (cap 2, 0 held by jobs; 0 free in the pool)"))

    def test_a_granted_device_not_yet_locked_is_not_granted_twice(self):
        claimed = job(9, started_at=NOW - 1, devices_granted={"emulator": 1}, device_rows=[])
        result = self.plan([job(1, devices={"emulator": 1})], running=[claimed], pool={"emulator": 1})
        self.assertEqual(result.waits[1][0], "resource")

    def test_a_job_wanting_two_simulators_waits_10_minutes_for_both_then_starts_with_one(self):
        first = self.plan([job(1, devices={"simulator": 2})], pool={"simulator": 1})
        self.assertEqual(first.start, [])
        self.assertEqual(first.fallback, {1: NOW})
        self.assertEqual(first.waits[1], ("resource", "device simulator: 1 of 2 free (cap 2, 0 held by jobs; 1 free in "
                                                      "the pool); starts with 1 simulator in 600 s"))
        later = self.plan([job(1, devices={"simulator": 2}, fallback_since=NOW - 599)], pool={"simulator": 1})
        self.assertEqual(later.start, [])
        self.assertEqual(later.fallback, {})
        due = self.plan([job(1, devices={"simulator": 2}, fallback_since=NOW - 600)], pool={"simulator": 1})
        self.assertEqual((due.start, due.grants), ([1], {1: {"simulator": 1}}))

    def test_a_gate_job_in_the_same_state_starts_with_one_simulator(self):
        gate = job(1, devices={"simulator": 2}, meta={"job_type": "ios"}, queued_at=NOW - 3600,
                   fallback_since=NOW - 3000)
        result = self.plan([gate], pool={"simulator": 1})
        self.assertEqual((result.start, result.grants), ([1], {1: {"simulator": 1}}))

    def test_the_fallback_clock_starts_when_the_budget_has_room_for_one_simulator_not_two(self):
        # 30 + 4 + 2 x 8 = 50 > 49, 30 + 4 + 8 = 42 fits: both simulators are free, memory has room for one.
        working = [job(9, started_at=NOW - 300)]  # with nothing running the idle rule starts the job with both
        result = self.plan([job(1, mem_gb=4, devices={"simulator": 2})], running=working)
        self.assertEqual(result.fallback, {1: NOW})
        self.assertEqual(result.waits[1][0], "memory")
        self.assertIn("starts with 1 simulator in 600 s", result.waits[1][1])
        # No room even for one: the clock does not start.
        self.assertEqual(self.plan([job(1, mem_gb=4, devices={"simulator": 2})], running=working, reading=host(mem=40)).fallback, {})
        idle = self.plan([job(1, mem_gb=4, devices={"simulator": 2})])
        self.assertEqual((idle.start, idle.idle, idle.fallback), ([1], 1, {}))

    def test_a_job_wanting_more_simulators_than_the_cap_starts_with_the_cap_by_the_usual_tests(self) -> None:
        """On a Mac with a cap of 1 a job that wanted 2 simulators waited with no fallback clock,
        since memory never had room by the target line and a job short of a device never starts by the idle rule."""
        one = budget(simulator={"cap": 1, "cores": 2, "mem_gb": 8, "fallback": True})
        idle = self.plan([job(1, mem_gb=6, devices={"simulator": 2})], reading=host(mem=40), plan_budget=one)
        self.assertEqual((idle.start, idle.grants, idle.idle), ([1], {1: {"simulator": 1}}, 1))
        room = self.plan([job(1, mem_gb=6, devices={"simulator": 2})], running=[job(9, started_at=NOW - 300)],
                         plan_budget=one)
        self.assertEqual((room.start, room.grants, room.fallback), ([1], {1: {"simulator": 1}}, {}))

    def test_both_simulators_start_at_once_when_they_fit(self):
        result = self.plan([job(1, mem_gb=4, devices={"simulator": 2}, fallback_since=NOW - 30)], reading=host(mem=20))
        self.assertEqual(result.grants, {1: {"simulator": 2}})

    def test_an_emulator_job_does_not_fall_back(self):
        result = self.plan([job(1, devices={"emulator": 2})], pool={"emulator": 1})
        self.assertEqual((result.start, result.fallback), ([], {}))

    def test_a_job_that_cannot_fit_its_devices_never_fits_and_an_unknown_kind_says_so(self):
        result = self.plan([job(1, devices={"emulator": 3}), job(2, devices={"tablet": 1}),
                            job(3, mem_gb=46, devices={"emulator": 1})])
        self.assertEqual(result.waits[1], ("resource", "never fits: needs 3 emulator; the cap is 2"))
        self.assertEqual(result.waits[2], ("resource", "device tablet: no such device kind in the budget"))
        # a job over its memory line no longer "never fits": with nothing running it starts by the idle rule
        self.assertEqual((result.start, result.idle), ([3], 3))
        busy = self.plan([job(3, mem_gb=46, devices={"emulator": 1})], running=[job(9, started_at=NOW - 300)])
        self.assertEqual(busy.waits[3][0], "memory")
        self.assertIn("needs 50 GB, target line 49 GB", busy.waits[3][1])

    def test_the_phone_is_a_device_kind_that_counts_no_cores_or_memory(self):
        phone = jd.kinds(None)["phone"]
        self.assertEqual((phone.cap, phone.cores, phone.mem_gb, phone.optional), (1, 0, 0, True))
        self.assertNotIn("phone", host_budget.Budget().resources, "the phone is no named resource any more")
        # 40 GB used: 1 + 4 (emulator) fits the 49 GB line; a phone that counted an emulator's 4 GB would not fit twice
        result = self.plan([job(1, mem_gb=4, devices={"emulator": 1, "phone": 1})], reading=host(mem=40),
                           pool={"emulator": 2, "phone": 1})
        self.assertEqual((result.start, result.grants), ([1], {1: {"emulator": 1, "phone": 1}}))

    def test_the_phone_goes_to_one_job_at_a_time_and_the_second_starts_without_it(self):
        result = self.plan([job(1, devices={"emulator": 1, "phone": 1}), job(2, devices={"emulator": 1, "phone": 1})],
                           pool={"emulator": 2, "phone": 1})
        self.assertEqual((result.start, result.grants), ([1, 2], {1: {"emulator": 1, "phone": 1}, 2: {"emulator": 1}}))
        holder = job(9, started_at=NOW - 300, launched_at=NOW - 280, devices_granted={"phone": 1},
                     device_rows=[{"kind": "phone", "state": "up", "up_at": NOW - 280}])
        held = self.plan([job(1, devices={"emulator": 1, "phone": 1})], running=[holder], pool={"emulator": 2, "phone": 1})
        self.assertEqual(held.grants, {1: {"emulator": 1}})

    def test_an_absent_or_unreadable_phone_is_skipped_without_waiting(self):
        for pool in ({"emulator": 2, "phone": 0}, {"emulator": 2, "phone": "its devices cannot be read: adb failed"}):
            with self.subTest(pool=pool):
                result = self.plan([job(1, devices={"emulator": 2, "phone": 1})], pool=pool)
                self.assertEqual((result.start, result.grants, result.waits), ([1], {1: {"emulator": 2}}, {}))
        # the emulators still decide the wait: a job short of an emulator waits for it, not for the phone
        short = self.plan([job(1, devices={"emulator": 2, "phone": 1})], pool={"emulator": 1, "phone": 1})
        self.assertEqual((short.start, short.waits[1][0]), ([], "resource"))
        self.assertIn("device emulator", short.waits[1][1])

    def test_a_hand_submitted_job_cannot_ask_for_the_phone(self):
        for text in ("phone", "phone=1"):
            with self.subTest(text=text), self.assertRaisesRegex(jx.argparse.ArgumentTypeError, "cannot ask for the phone"):
                jx.parse_device(text)
        self.assertEqual(jx.parse_device("emulator=2"), ("emulator", 2))

    def test_a_named_resource_still_counts_one_at_a_time(self):
        result = self.plan([job(1, resources={"bench": 1}, devices={"emulator": 2}),
                            job(2, resources={"bench": 1}, devices={"emulator": 1})], reading=host(mem=10))
        self.assertEqual(result.start, [1])
        self.assertEqual(result.waits[2], ("resource", "resource bench: 1 of 1 held"))


BOOT = """#!/bin/bash
# A stand-in device: a sleeping process. Prints its pid and the id the job is handed.
name="$1"; dir="%(dir)s"
echo "$name" >> "$dir/boots"
[ -e "$dir/fail-$name" ] && { echo "cannot boot $name"; exit 4; }
while [ -e "$dir/hold-boot" ]; do sleep 0.1; done
sleep 300 >/dev/null 2>&1 &
echo $! > "$dir/$name.pid"
echo "pid $!"
echo "id serial-$name"
"""
STOP = """#!/bin/bash
name="$1"; dir="%(dir)s"
[ -e "$dir/$name.pid" ] && kill "$(cat "$dir/$name.pid")" 2>/dev/null
echo "$name" >> "$dir/stops"
"""


class DeviceJobCase(unittest.TestCase):
    """A store with a command device kind `fake`, whose boot and shutdown are small scripts, and real supervisors."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.dev = self.root / "dev"
        self.dev.mkdir()
        for name, text in (("boot.sh", BOOT), ("stop.sh", STOP)):
            path = self.root / name
            path.write_text(text % {"dir": self.dev})
            path.chmod(0o755)
        self.dir = self.root / "jobs"
        self.dir.mkdir()
        self.write_budget(cap=2)
        self.store = jx.Store(self.dir)
        self.reading = host_budget.Host(time.time(), 0.0, 0.0, 1)
        self.executors = []
        self.addCleanup(self.end_processes)

    def write_budget(self, cap):
        (self.dir / "budget.json").write_text(json.dumps({"cpu_count": 10, "devices": {"fake": {
            "cap": cap, "cores": 1, "mem_gb": 3, "fallback": True,
            "boot": [str(self.root / "boot.sh")], "shutdown": [str(self.root / "stop.sh")]}}}))

    def executor(self):
        one = jx.Executor(self.store, read=lambda: host_budget.Host(time.time(), 0.0, 0.0, 1))
        self.executors.append(one)
        return one

    def end_processes(self):
        for row in self.store.jobs():
            for pid in filter(None, (row.get("pgid"), row.get("pid"))):
                for kill in (os.killpg, os.kill):
                    try:
                        kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
        for pid_file in self.dev.glob("*.pid"):
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except (OSError, ValueError):
                pass
        for one in self.executors:
            one.close()

    def submit(self, command, **needs):
        needs.setdefault("priority", "checks")
        return self.store.submit(command, **needs)

    def lines(self, name):
        path = self.dev / name
        return path.read_text().split() if path.exists() else []

    def until(self, check, timeout=20.0, executor=None):
        end = time.time() + timeout
        while time.time() < end:
            if executor is not None:
                executor.pass_once()
            value = check()
            if value:
                return value
            time.sleep(0.1)
        self.fail("timed out")


class DeviceJobTest(DeviceJobCase):
    def test_a_device_job_gets_its_devices_and_they_are_shut_down_when_it_ends(self):
        seen = self.root / "seen"
        number = self.submit(["/bin/sh", "-c", 'echo "$FACCI_JOB_FAKES|$FACCI_JOB_DEVICES" > %s; sleep 6' % seen],
                             devices={"fake": 1})
        executor = self.executor()
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)
        listed, devices = seen.read_text().strip().split("|")
        self.assertEqual(listed, "serial-fake-1")
        self.assertEqual(json.loads(devices), [{"kind": "fake", "name": "fake-1", "id": "serial-fake-1"}])
        self.assertEqual(self.lines("stops"), ["fake-1"])
        row, = self.store.devices(job=number)
        self.assertEqual((row["state"], row["ident"]), ("down", "serial-fake-1"))
        self.assertIsNotNone(row["peak_mem_gb"])
        self.assertIsNotNone(row["cpu_seconds"])
        self.assertIn("devices fake 1 of 1", [e["detail"] for e in self.store.events(number) if e["kind"] == "claimed"][0])
        self.assertEqual(set(self.store.device_figures()), {"fake"})
        journal = [json.loads(line)["event"] for line in (self.dir / "journal.jsonl").read_text().splitlines()]
        self.assertEqual([e for e in journal if e.startswith("device")], ["device-up", "device-down"])

    def test_a_failing_jobs_devices_are_shut_down(self):
        number = self.submit(["/bin/sh", "-c", "exit 3"], devices={"fake": 1})
        self.until(lambda: self.store.job(number)["state"] == "failed", executor=self.executor())
        self.assertEqual(self.store.job(number)["exit_code"], 3)
        self.assertEqual(self.lines("stops"), ["fake-1"])

    def test_a_cancelled_jobs_devices_are_shut_down(self):
        number = self.submit(["sleep", "60"], devices={"fake": 1})
        executor = self.executor()
        self.until(lambda: self.store.job(number)["pgid"], executor=executor)
        device_pid = int((self.dev / "fake-1.pid").read_text())
        self.store.cancel(job_id=number)
        self.until(lambda: self.store.job(number)["state"] == "cancelled", executor=executor)
        self.assertEqual(self.lines("stops"), ["fake-1"])
        self.until(lambda: not alive(device_pid))
        self.assertEqual(self.store.devices(job=number)[0]["state"], "down")

    def test_a_job_cancelled_while_its_devices_boot_shuts_them_down(self):
        (self.dev / "hold-boot").write_text("")
        number = self.submit(["true"], devices={"fake": 1})
        executor = self.executor()
        self.until(lambda: self.lines("boots"), executor=executor)
        self.store.cancel(job_id=number)
        (self.dev / "hold-boot").unlink()
        self.until(lambda: self.store.job(number)["state"] == "cancelled", executor=executor)
        self.assertEqual(self.lines("stops"), ["fake-1"])
        self.assertIsNone(self.store.job(number)["pgid"], "the command started after the cancel")

    def test_a_job_queued_again_while_its_devices_boot_shuts_them_down_and_never_starts_its_command(self):
        # Critical pressure picks a booting job; its devices must not stay up for a doomed command.
        (self.dev / "hold-boot").write_text("")
        number = self.submit(["true"], devices={"fake": 1})
        executor = self.executor()
        self.until(lambda: self.lines("boots"), executor=executor)
        self.store.request_requeue(number, "memory pressure critical (4)")
        (self.dev / "hold-boot").unlink()
        self.until(lambda: self.store.job(number)["state"] == "queued")
        kinds = [e["kind"] for e in self.store.events(number)]
        self.assertIn("requeued", kinds)
        self.assertNotIn("started", kinds)
        self.assertEqual(self.lines("stops"), ["fake-1"])
        self.assertEqual([r["state"] for r in self.store.devices(job=number)], ["down"])

    def test_a_failed_boot_fails_the_job_with_the_reason_and_shuts_down_what_booted(self):
        (self.dev / "fail-fake-2").write_text("")
        number = self.submit(["true"], devices={"fake": 2})
        self.until(lambda: self.store.job(number)["state"] == "failed", executor=self.executor())
        failed = [e["detail"] for e in self.store.events(number) if e["kind"] == "failed"][0]
        self.assertIn("device boot failed: fake-2 boot failed (4): cannot boot fake-2", failed)
        self.assertEqual(sorted(self.lines("stops")), ["fake-1", "fake-2"])
        self.assertEqual({r["state"] for r in self.store.devices(job=number)}, {"down"})

    def test_a_boot_does_not_block_the_pass_and_the_record_shows_it_booting(self):
        (self.dev / "hold-boot").write_text("")
        booting = self.submit(["true"], devices={"fake": 1})
        executor = self.executor()
        self.until(lambda: self.store.devices(job=booting), executor=executor)
        other = self.submit(["true"])
        self.until(lambda: self.store.job(other)["state"] == "succeeded", executor=executor)
        self.assertEqual(self.store.devices(job=booting)[0]["state"], "booting")
        self.assertIn("booting its devices", jx.describe(self.store.job(booting), time.time()))
        (self.dev / "hold-boot").unlink()
        self.until(lambda: self.store.job(booting)["state"] == "succeeded", executor=executor)

    def test_two_device_jobs_run_together_and_a_third_waits_for_the_cap(self):
        numbers = [self.submit(["sleep", "4"], devices={"fake": 1}) for _ in range(3)]
        executor = self.executor()
        self.until(lambda: [self.store.job(n)["state"] for n in numbers[:2]] == ["running"] * 2, executor=executor)
        third = self.store.job(numbers[2])
        self.assertEqual((third["state"], third["wait_kind"]), ("queued", "resource"))
        self.assertTrue(third["wait_reason"].startswith("device fake: 0 of 1 free (cap 2, 2 held by jobs"))
        self.until(lambda: self.store.job(numbers[2])["state"] == "succeeded", timeout=30, executor=executor)

    def test_a_device_a_suite_holds_is_not_taken(self):
        self.write_budget(cap=1)
        suite = jd.PoolLock(self.dir / "device-locks", "fake-1", "suite-on-a-runner")
        self.assertTrue(suite.try_acquire())
        number = self.submit(["true"], devices={"fake": 1})
        executor = self.executor()
        executor.pass_once()
        self.assertIn("0 free in the pool", self.store.job(number)["wait_reason"])
        self.assertEqual(self.lines("boots"), [])
        suite.release()
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=executor)

    def test_a_device_taken_after_admission_requeues_the_attempt_with_nothing_booted(self):
        self.write_budget(cap=1)
        number = self.submit(["true"], devices={"fake": 1})
        attempt = self.store.claim(number, {"fake": 1})
        suite = jd.PoolLock(self.dir / "device-locks", "fake-1", "suite-on-a-runner")
        self.assertTrue(suite.try_acquire())
        settings = self.store.budget().devices
        done = subprocess.run([sys.executable, str(SCRIPT), "--store", str(self.dir), "supervise", str(number),
                               str(attempt), "--devices", json.dumps({"fake": settings["fake"].settings()})],
                              timeout=60)
        self.assertEqual(done.returncode, 0)
        self.assertEqual(self.store.job(number)["state"], "queued")
        self.assertEqual(self.lines("boots"), [])
        suite.release()

    def test_the_two_fake_device_job_starts_at_once_with_the_cap_of_one(self) -> None:  # no 10-minute wait
        self.write_budget(cap=1)
        number = self.submit(["/bin/sh", "-c", 'echo "$FACCI_JOB_FAKES" > %s' % (self.root / "seen")],
                             devices={"fake": 2})
        self.until(lambda: self.store.job(number)["state"] == "succeeded", executor=self.executor())
        self.assertIsNone(self.store.job(number)["fallback_since"])
        self.assertEqual(self.store.job(number)["devices_granted"], {"fake": 1})
        self.assertEqual((self.root / "seen").read_text().strip(), "serial-fake-1")
        self.assertIn("devices fake 1 of 2", [e["detail"] for e in self.store.events(number) if e["kind"] == "claimed"][0])


class ProviderTest(DeviceJobCase):
    """The device kinds come from the Python file the setting `device_provider` names; with none, or a broken one, only the
    device kinds are refused, and every job that takes no device runs."""

    def setting(self, text=None):
        """Set `device_provider` in the home's site file to a file holding `text`; None sets no provider."""
        home = self.root / "home"
        site = home / ".config" / "facci" / "site.json"
        site.parent.mkdir(parents=True)
        path = self.root / ("provider_%s.py" % self.id().rsplit(".", 1)[1])
        path.write_text(text or "")
        site.write_text(json.dumps({"device_provider": str(path)} if text is not None else {}))
        self.enterContext(unittest.mock.patch.dict(os.environ, {"HOME": str(home)}))
        self.enterContext(unittest.mock.patch.object(jd, "provider", SET_PROVIDER))

    def test_the_file_the_setting_names_gives_the_kinds_and_their_drivers(self):
        self.setting("def device_kinds():\n    return {'tablet': {'cap': 3, 'cores': 1, 'mem_gb': 2, 'platform': 'android'}}\n\n\n"
                     "def device_driver(kind, store_dir, job):\n    return (kind.name, store_dir, job)\n")
        found = jd.kinds({})
        self.assertEqual((list(found), found["tablet"].cap, found.refusal), (["tablet"], 3, ""))
        self.assertEqual(jd.driver(found["tablet"], "store", 7), ("tablet", "store", 7))

    def test_the_file_finds_its_neighbours_and_shares_the_executor_s_modules(self):
        """A provider imports modules of its own folder, and one named as the executor's is the executor's."""
        self.enterContext(unittest.mock.patch.object(sys, "path", list(sys.path)))
        (self.root / "provider_neighbour.py").write_text("CAP = 4\n")
        (self.root / "job_devices.py").write_text("raise ValueError('not this one')\n")
        self.setting("import job_devices\nimport provider_neighbour\n\n\ndef device_kinds():\n"
                     "    return {job_devices.__name__: {'cap': provider_neighbour.CAP, 'cores': 1, 'mem_gb': 2, 'platform': 'android'}}\n")
        self.assertEqual((jd.kinds({}).refusal, jd.kinds({})["job_devices"].cap), ("", 4))

    def test_with_no_provider_only_command_kinds_exist_and_another_kinds_driver_says_so(self):
        self.setting()
        self.assertEqual(sorted(self.store.budget().devices), ["fake"])
        self.assertIsInstance(jd.driver(self.store.budget().devices["fake"], self.dir, 7), jd.CommandDriver)
        with self.assertRaisesRegex(jd.DeviceError, "no device provider is set, so the emulator kind has no driver"):
            jd.driver(jd.DeviceKind("emulator", platform="android"))

    def test_a_broken_provider_refuses_its_kinds_with_the_reason_and_a_job_with_no_device_runs(self):
        self.setting("raise ValueError('no pool here')\n")
        plain = self.submit(["true"])
        device = self.submit(["true"], devices={"emulator": 1})
        command = self.submit(["true"], devices={"fake": 1})
        executor = self.executor()
        self.until(lambda: all(self.store.job(n)["state"] == "succeeded" for n in (plain, command)), executor=executor)
        executor.pass_once()
        waiting = self.store.job(device)
        self.assertEqual((waiting["state"], waiting["wait_kind"]), ("queued", "resource"))
        self.assertEqual(waiting["wait_reason"], "device emulator: no such device kind in the budget; "
                         "the device provider's kinds are unavailable: no pool here")


class LockedOnce:
    """A store whose `method` answers "database is locked" once, as a busy store would."""

    def __init__(self, store, method):
        self.store, self.method, self.raised = store, method, 0

    def __getattr__(self, name):
        real = getattr(self.store, name)
        if name != self.method:
            return real

        def once(*args, **kwargs):
            if not self.raised:
                self.raised += 1
                raise jx.sqlite3.OperationalError("database is locked")
            return real(*args, **kwargs)
        return once


class JobDevicesTest(DeviceJobCase):
    """JobDevices in the supervisor."""

    def held(self, grant, store=None, make=jd.driver):
        number = self.submit(["true"], devices=grant)
        attempt = self.store.claim(number, grant)
        settings = {k: v.settings() for k, v in self.store.budget().devices.items()}
        return number, jd.JobDevices(store or self.store, number, attempt, grant, settings, make=make, retry=job_store.retrying)

    def test_a_kind_that_fails_to_take_releases_the_locks_taken_before_it(self):
        def make(kind, folder, job):
            if kind.name == "fake":
                return jd.driver(kind, folder, job)
            raise jd.DeviceError("the pool cannot be read")
        _, held = self.held({"fake": 1, "simulator": 1}, make=make)
        with self.assertRaises(jd.DeviceError):
            held.take()
        self.assertIsNone(jd.lock_state(self.dir / "device-locks", "fake-1"))

    def test_a_device_whose_processes_were_never_found_records_no_memory(self):
        number, held = self.held({"fake": 1})
        held.take()
        held.boot(stop=lambda: False)
        held.drivers["fake"].booted["fake-1"] = []  # its processes match nothing, as a missed simulator UDID would
        held.sample(rows=[])
        held.shutdown()
        row, = self.store.devices(job=number)
        self.assertEqual((row["state"], row["peak_mem_gb"], row["cpu_seconds"]), ("down", None, None))
        self.assertEqual(self.store.device_figures(), {})

    def test_a_briefly_locked_store_does_not_stop_a_device_write(self):
        for method in ("device_booting", "device_up", "device_down"):
            with self.subTest(method=method):
                number, held = self.held({"fake": 1}, store=LockedOnce(self.store, method))
                held.take()
                held.boot(stop=lambda: False)
                held.shutdown()
                self.assertEqual([r["state"] for r in self.store.devices(job=number)], ["down"])


class LockTests(unittest.TestCase):
    """The device locks a pool device is taken under; another program's suites take them too."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.locks = Path(self.temp.name) / "locks"

    def dead_pid(self):
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait()
        return process.pid

    def test_one_owner_per_device_until_release(self):
        first = jd.PoolLock(self.locks, "ci-android-1", "run-a")
        second = jd.PoolLock(self.locks, "ci-android-1", "run-b")
        self.assertTrue(first.try_acquire())
        self.assertFalse(second.try_acquire())
        self.assertTrue(jd.PoolLock(self.locks, "ci-android-2", "run-b").try_acquire())
        first.release()
        self.assertTrue(second.try_acquire())

    def test_lock_of_a_crashed_run_is_reclaimed_but_unknown_records_are_preserved(self):
        self.locks.mkdir()
        (self.locks / "ci-ios-1.lock").write_text(json.dumps({"pid": self.dead_pid(), "pid_start": "gone", "owner": "crashed"}))
        (self.locks / "ci-ios-2.lock").write_text("not json")
        self.assertEqual(jd.clear_stale_locks(self.locks, ["ci-ios-1", "ci-ios-2"]), ["ci-ios-1"])
        self.assertTrue(jd.PoolLock(self.locks, "ci-ios-1", "run").try_acquire())
        self.assertFalse(jd.PoolLock(self.locks, "ci-ios-2", "run").try_acquire())

    def test_live_lock_reports_its_owner(self):
        lock = jd.PoolLock(self.locks, "ci-ios-1", "run-a")
        self.assertTrue(lock.try_acquire())
        self.assertEqual(jd.lock_state(self.locks, "ci-ios-1")["owner"], "run-a")
        self.assertIsNone(jd.lock_state(self.locks, "ci-ios-2"))


class PoolFreeTest(unittest.TestCase):
    """The one read of the pool."""

    def test_it_counts_the_free_devices_of_the_wanted_known_kinds_and_names_a_kind_it_cannot_read(self):
        class Free:
            def __init__(self, kind, store_dir=None):
                self.kind = kind

            def free(self):
                if self.kind.name == "emulator":
                    raise jd.DeviceError("pool gone")
                return ["ci-ios-1", "ci-ios-2"]
        found = jd.pool_free(kinds(), {"simulator", "emulator", "hologram"}, Free)
        self.assertEqual(found, {"emulator": "its devices cannot be read: pool gone", "simulator": 2})


class DeviceMemoryTest(unittest.TestCase):
    """A device's memory is its processes' physical footprint, as the whole-job sample reads it."""

    def test_a_process_row_carries_its_physical_footprint_and_its_resident_size_when_that_cannot_be_read(self):
        ps = ("200 2000000 0:03.00 launchd_sim /Devices/UDID-1/data/var/run/launchd_bootstrap.plist\n"
              "201 1500000 0:02.00 /Devices/UDID-1/SpringBoard\n"
              "202 900000 0:01.00 /Devices/UDID-1/backboardd\n")
        done = subprocess.CompletedProcess([], 0, stdout=ps, stderr="")
        with unittest.mock.patch.object(jd.subprocess, "run", return_value=done), \
                unittest.mock.patch.object(jd, "footprint_kb", side_effect={200: 40_000, 201: 120_000}.get):
            rows = jd.ps_rows()
        self.assertEqual([row[:2] for row in rows], [(200, 40_000), (201, 120_000), (202, 900_000)])


class OrphanAfterBootTest(unittest.TestCase):
    def test_a_lost_device_jobs_command_is_killed_after_a_boot_longer_than_the_leader_window(self):
        # Claimed 90 s before its command started (a long boot); the leader is the job's own.
        proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(proc.wait)
        self.addCleanup(lambda: alive(proc.pid) and os.killpg(proc.pid, signal.SIGKILL))
        now = time.time()
        record = {"pgid": proc.pid, "started_at": now - 90, "launched_at": now}
        self.assertEqual(supervisor.end_orphan_group(record, booted=lambda: 0), "its process group %d was killed" % proc.pid)
        self.assertEqual(proc.wait(timeout=10), -signal.SIGKILL)


class DeviceRecoveryTest(DeviceJobCase):
    def test_a_lost_jobs_devices_are_shut_down_before_another_job_takes_them(self):
        self.write_budget(cap=1)
        executor = self.executor()
        first = self.submit(["sleep", "60"], devices={"fake": 1})
        record = self.until(lambda: self.store.job(first)["pgid"] and self.store.job(first), executor=executor)
        os.kill(record["pid"], signal.SIGKILL)  # the supervisor dies, leaving its command and its device up
        second = self.submit(["true"], devices={"fake": 1})
        self.until(lambda: self.store.job(second)["state"] == "succeeded", executor=executor)
        self.assertEqual(self.store.job(first)["state"], "lost")
        self.assertIn("devices: fake-1 shut down", [e["detail"] for e in self.store.events(first)
                                                    if e["kind"] == "lost"][0])
        self.assertEqual(self.lines("boots"), ["fake-1", "fake-1"])
        self.assertEqual(self.lines("stops"), ["fake-1", "fake-1"], "the lost job's device was not stopped first")
        self.assertEqual([r["state"] for r in self.store.devices(job=first)], ["down"])

    def test_a_restarted_executor_readopts_a_device_job_and_keeps_its_devices(self):
        load = self.root / "load.jsonl"
        release = self.root / "release"

        def sample():
            load.write_text(json.dumps({"at": jx.iso(time.time()), "cpu_busy": 0, "mem_used_gb": 0, "pressure": 1}))
        sample()
        number = self.submit(["/bin/sh", "-c", "while [ ! -e %s ]; do sleep 0.2; done" % release], devices={"fake": 1})
        command = [sys.executable, str(SCRIPT), "--store", str(self.dir), "executor", "--load", str(load)]
        first = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: first.poll() is None and first.kill())
        self.until(lambda: self.store.job(number)["pgid"])
        first.kill()
        first.wait()
        sample()
        second = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: second.poll() is None and second.kill())
        self.until(lambda: any(e["kind"] == "adopted" for e in self.store.events(number)))
        self.assertEqual(self.lines("stops"), [])
        self.assertEqual(self.store.devices(job=number)[0]["state"], "up")
        release.write_text("")
        self.until(lambda: self.store.job(number)["state"] == "succeeded")
        second.terminate()
        second.wait()
        self.assertEqual(self.lines("boots"), ["fake-1"])
        self.assertEqual(self.lines("stops"), ["fake-1"])


class SchemaTest(unittest.TestCase):

    def test_a_submission_with_a_bad_device_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = jx.Store(Path(tmp))
            for bad in ({"emulator": 0}, {"Emulator": 1}, {"emulator": "1"}):
                with self.assertRaises(ValueError):
                    store.submit(["true"], priority="checks", devices=bad)

    def test_a_kind_setting_that_is_not_valid_keeps_the_defaults(self):
        warnings = []
        found = jd.kinds({"emulator": {"cap": -1}, "tablet": {"cap": 1}}, warn=warnings.append)
        self.assertEqual(found["emulator"].cap, 2)  # the provider's value
        self.assertNotIn("tablet", found)
        self.assertEqual(len(warnings), 2)


# PROVIDER's kinds, written out.
TODAY = {"emulator": jd.DeviceKind("emulator", cap=2, cores=2, mem_gb=4, fallback=False, platform="android"),
         "simulator": jd.DeviceKind("simulator", cap=2, cores=2, mem_gb=8, fallback=True, platform="ios"),
         "phone": jd.DeviceKind("phone", cap=1, cores=0, mem_gb=0, optional=True, platform="android")}


class ProvidedKindsTest(unittest.TestCase):
    """The executor's device kinds are the provider's under budget.json's `devices`."""

    def test_kinds_equal_todays_table_with_no_overlay_and_with_one(self):
        self.assertEqual(dict(jd.kinds(None)), TODAY)
        self.assertEqual(dict(jd.kinds({})), TODAY)
        over = jd.kinds({"emulator": {"cap": 1, "mem_gb": 6}, "tablet": {"cap": 1, "boot": ["b"], "shutdown": ["s"]}})
        self.assertEqual((over["emulator"].cap, over["emulator"].mem_gb, over["emulator"].platform), (1, 6, "android"))
        self.assertEqual((over["simulator"], over["phone"]), (TODAY["simulator"], TODAY["phone"]))
        self.assertEqual((over["tablet"].boot, over["tablet"].platform), (["b"], None))

    def test_an_invalid_entry_warns_and_the_providers_values_apply(self):
        warnings: list = []
        found = jd.kinds({"simulator": {"cap": 1.5}, "phone": {"platform": "tv"}}, warn=warnings.append)
        self.assertEqual((found["simulator"], found["phone"]), (TODAY["simulator"], TODAY["phone"]))
        self.assertEqual(len(warnings), 2)
        self.assertTrue(all("the provider's values apply" in text for text in warnings), warnings)

    def test_a_broken_provider_refuses_device_kinds_with_one_warning_and_other_jobs_run(self):
        warnings: list = []
        broken = types.SimpleNamespace(device_kinds=unittest.mock.Mock(side_effect=ValueError("missing: x")))
        with unittest.mock.patch.object(jd, "provider", lambda: broken):
            found = jd.kinds({"tablet": {"cap": 1, "boot": ["b"], "shutdown": ["s"]}}, warn=warnings.append)
            jd.kinds(None, warn=warnings.append)
            self.assertEqual(sorted(found), ["tablet"])
            self.assertIn("missing: x", found.refusal)
            self.assertEqual(len(warnings), 1, "one warning for one reason, not one a pass")
            plain = admission.plan([job(1), job(2, devices={"emulator": 1}), job(3, devices={"tablet": 1})], [], host(),
                            host_budget.Budget(cpu_count=10, cpu_target_pct=80, target_line_gb=49, stop_line_gb=51, resources={},
                                      devices=found), NOW, {}, {})
        self.assertEqual(plain.start, [1, 3])
        self.assertIn("missing: x", plain.waits[2][1])

    def test_a_lost_job_still_shuts_down_the_devices_it_held_whatever_the_executor_passes(self):
        """The executor that finds the lost job may hold no settings for the kind (a budget read before the install, or
        one without the kind's platform): the provider's values fill in, and the pool's driver gets a kind with its platform."""
        made = []

        class Driver:
            def take_over(self, names, owner, dead_owner=None):
                return [(name, types.SimpleNamespace(release=lambda: None)) for name in names]

            def stop(self, names):
                return []

        def make(kind, store_dir, job):
            made.append((kind.name, kind.platform, kind.cap))
            return Driver()

        for settings in ({}, {"simulator": {"cap": 2, "cores": 2, "mem_gb": 8}}):
            with self.subTest(settings=settings), tempfile.TemporaryDirectory() as tmp:
                store = jx.Store(Path(tmp))
                number = store.submit(["true"], priority="checks", devices={"simulator": 1})
                store.device_booting(number, 1, "simulator", "ci-ios-1")
                made.clear()
                notes = jd.shut_down_orphans(store, {"id": number}, settings, make)
                self.assertEqual((made, notes), ([("simulator", "ios", 2)], ["ci-ios-1 shut down"]))

    def test_a_supervisor_started_by_an_executor_that_passes_no_platform_gets_it_from_the_provider(self):
        held = jd.JobDevices(types.SimpleNamespace(dir=Path("/x")), 5, 1, {"simulator": 1, "phone": 1},
                             {"simulator": {"cap": 2, "cores": 2, "mem_gb": 8}, "phone": {}})
        self.assertEqual((held.kinds["simulator"].platform, held.kinds["phone"].platform), ("ios", "android"))
        self.assertTrue(held.kinds["phone"].optional)


if __name__ == "__main__":
    unittest.main()
