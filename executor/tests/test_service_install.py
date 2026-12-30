"""The installer's commands against a scratch home and a launchd of the test's own (launchd.py)."""
import contextlib
import io
import json
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import List, Tuple
from unittest import mock

import support

import launchd

service_install = support.load_module("service_install", support.EXECUTOR / "service_install.py")
service, service_setup = service_install.service, service_install.setup


class Home(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.runner = self.home / ".facci" / "runner"
        self.launchd = launchd.Launchd()
        for patch in (mock.patch.dict(os.environ, HOME=str(self.home)), mock.patch.object(service, "_launchctl", self.launchd),
                      mock.patch.object(service_setup, "PASS_SECONDS", 0), mock.patch.object(service, "LOAD_TRIES", 1),
                      mock.patch.object(service_setup, "build_icon", return_value=False)):
            patch.start()
            self.addCleanup(patch.stop)

    @property
    def folder(self) -> Path:
        return self.runner / "executor"

    def run_it(self, *args: str) -> Tuple[int, str]:
        """(exit code, all it printed)"""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = service_install.main(list(args))
        return code, out.getvalue()

    def ok(self, *args: str) -> str:
        code, text = self.run_it(*args)
        self.assertEqual(code, 0, text)
        return text

    def refused(self, *args: str) -> str:
        code, text = self.run_it(*args)
        self.assertEqual(code, 1, text)
        return text

    def add_job(self, store: Path, state: str = "succeeded", command: str = "make test") -> None:
        store.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(store / "jobs.sqlite")
        con.execute("CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, state, command, cwd, submitter)")
        con.execute("INSERT INTO jobs (state, command, cwd, submitter) VALUES (?, ?, '/work', 'pid 7')", (state, command))
        con.commit()
        con.close()


class InstallTest(Home):
    def test_an_empty_home_gets_the_files_limits_that_fit_and_three_services(self) -> None:
        with mock.patch.object(os, "cpu_count", return_value=10), \
                mock.patch.object(os, "sysconf", side_effect={"SC_PAGE_SIZE": 2 ** 14, "SC_PHYS_PAGES": 2 ** 21}.get):  # 32 GB
            self.ok("install")
        self.assertEqual(json.loads((self.folder / "data/budget.json").read_text()),
                         {"cpu_count": 10, "cpu_target_pct": 80, "target_line_gb": 24.5, "stop_line_gb": 25.5})
        self.assertTrue((self.folder / "code/job_executor.py").exists())
        self.assertEqual([name for name in ("tests", "docs", "examples", "README.md") if (self.folder / "code" / name).exists()], [])
        page = ["org.facci.executor-page"] if (support.EXECUTOR / "web.py").exists() else []
        self.assertEqual(sorted(self.launchd.loaded), ["org.facci.executor", "org.facci.executor-load", *page])

    def test_an_update_keeps_settings_and_drops_a_file_the_folder_no_longer_has(self) -> None:
        self.ok("install", "--prefix", "mine", "--port", "9000")
        (self.folder / "data/budget.json").write_text('{"cpu_count": 3}')
        (self.folder / "code/gone.py").write_text("")
        (self.folder / "code/site.json").write_text('{"device_provider": "/p.py"}')
        self.ok()
        self.assertEqual((self.folder / "data/budget.json").read_text(), '{"cpu_count": 3}')
        self.assertFalse((self.folder / "code/gone.py").exists())
        self.assertTrue((self.folder / "code/site.json").exists())
        self.assertEqual(json.loads((self.folder / "install.json").read_text())["port"], 9000)
        self.assertEqual({label.split("-")[0] for label in self.launchd.loaded}, {"mine"})

    def test_an_update_keeps_the_site_file_s_lists_also_when_it_names_a_device_provider(self) -> None:
        self.ok("install")
        site, lists = self.folder / "code/site.json", {"session_env": ["SHOP_URL"], "secret_env": ["SHOP_PASSWORD"]}
        site.write_text(json.dumps(lists))
        self.ok("install")
        self.assertEqual(json.loads(site.read_text()), lists)
        provider = self.home / "provider.py"
        provider.write_text("")
        self.ok("install", "--device-provider", str(provider))
        self.assertEqual(json.loads(site.read_text()), {**lists, "device_provider": str(provider)})

    def test_a_second_executor_is_refused_under_another_name(self) -> None:
        self.ok("install", "--prefix", "mine")
        self.assertIn("no second one", self.refused("install", "--prefix", "other"))
        self.assertEqual(self.launchd.loaded.keys() & {"other"}, set())

    def test_a_folder_without_the_take_over_has_the_other_commands_only(self) -> None:
        copy = self.home / "copy"
        copy.mkdir()
        for path in support.EXECUTOR.glob("*.py"):
            if path.name != "service_takeover.py":
                shutil.copy2(path, copy)

        def run(*args: str) -> "subprocess.CompletedProcess[str]":
            return subprocess.run([sys.executable, str(copy / "service_install.py"), *args], capture_output=True, text=True)
        self.assertNotRegex(run("--help").stdout, "take-over|back|abandon")
        self.assertIn("invalid choice", run("take-over").stderr)
        self.assertEqual((run("status").returncode, run("status").stdout), (0, "executor: not installed\n"))

    def test_a_home_with_another_executor_installs_none(self) -> None:
        agents = service.folder(self.home)
        agents.mkdir(parents=True)
        (agents / "old.plist").write_bytes(plistlib.dumps({"Label": "old", "ProgramArguments": ["py", "/r/job_executor.py", "executor"]}))
        self.assertIn("runs an executor already", self.refused("install"))
        self.assertFalse(self.folder.exists())

    def test_another_executor_with_no_launch_agent_is_seen_by_its_lock(self) -> None:
        (self.home / "actions-runner/jobs").mkdir(parents=True)
        self.launchd.run("by-hand", ["py", "x", "--store", str(self.home / "actions-runner/jobs"), "executor"])
        self.assertIn("executor.lock", self.refused("install"))

    def test_another_home_s_services_are_not_replaced(self) -> None:
        self.launchd.loaded["org.facci.executor"] = Path("/elsewhere/org.facci.executor.plist")
        self.assertIn("not this home's", self.refused("install"))
        self.assertIn("not this home's", self.refused("uninstall"))
        self.assertIn("org.facci.executor", self.launchd.loaded)

    def test_an_executor_that_completes_no_pass_fails_the_install(self) -> None:
        self.launchd.refused.add("org.facci.executor")
        self.assertIn("completed no pass", self.refused("install"))

    def test_uninstall_keeps_the_store_and_the_results(self) -> None:
        self.ok("install")
        (self.folder / "out/1").mkdir(parents=True)
        self.assertIn(str(self.folder / "out"), self.ok("uninstall"))
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()), ["data", "out"])
        self.assertEqual((self.launchd.loaded, list(service.folder(self.home).iterdir())), ({}, []))

    def test_uninstall_waits_for_the_jobs(self) -> None:
        self.ok("install")
        self.add_job(self.folder / "data", "running")
        self.assertIn("job 1 (running) `make test` in /work, by pid 7", self.refused("uninstall"))
        self.assertIn("org.facci.executor", self.launchd.loaded)


class IconTest(Home):
    def test_an_icon_that_does_not_build_is_a_warning(self) -> None:
        mock.patch.stopall()
        source = self.home / "source"
        (source / "icon").mkdir(parents=True)
        (source / "icon/build.sh").write_text("echo no compiler >&2\nexit 1\n")
        said: List[str] = []
        with mock.patch.object(service_setup, "SOURCE", source), mock.patch.object(service_setup, "warn", said.append):
            self.assertFalse(service_setup.build_icon(service_setup.Plan(self.home)))
        self.assertEqual(said, ["no menu-bar icon: icon/build.sh failed: no compiler"])

    def test_a_built_icon_starts_at_login_with_the_page_s_address(self) -> None:
        plan = service_setup.Plan(self.home, port=9000)
        (self.folder / service_setup.APP).mkdir(parents=True)
        body = service.content(service_setup.services(plan)[-1])
        self.assertEqual((body["LimitLoadToSessionType"], body["RunAtLoad"], body.get("KeepAlive")), ("Aqua", True, None))
        self.assertEqual(body["EnvironmentVariables"]["FACCI_EXECUTOR_URL"], "http://127.0.0.1:9000")


if __name__ == "__main__":
    unittest.main()
