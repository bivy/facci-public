"""The page and its parts in a real browser, over the sample data: each state in words, a part alone on an empty page, the
width of a phone, and the buttons. It needs Playwright's headless shell, which this Mac may have, and skips without it."""
import html
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

EXECUTOR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(EXECUTOR))
import web  # noqa: E402

HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)  # run.py gives a test a scratch HOME; the browser is in the person's own
SHELLS = sorted(HOME.glob("Library/Caches/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"))

# Opens `address` in a frame as wide as a phone or a window, runs `script` in it, and leaves what it returns in the page.
# In a script, part(name) is an element, text(name) the words it shows, and until(test) waits for test() to hold.
HARNESS = """<!doctype html><title>test</title><iframe id="frame" style="border:0;height:900px;width:%(width)dpx"></iframe><pre id="result"></pre>
<script type="module">
const frame = document.getElementById('frame'), out = document.getElementById('result');
const until = async test => { for (let i = 0; i < 200; i++) { try { const got = test(); if (got) return got; } catch {} await new Promise(done => setTimeout(done, 20)); } throw new Error('never: ' + test); };
await new Promise(done => { frame.onload = done; frame.src = %(address)s; });
const page = frame.contentDocument, part = name => page.querySelector('executor-' + name), root = name => part(name).shadowRoot;
const text = name => root(name).firstChild.innerText.replace(/\\s+/g, ' ');
const wide = () => { const found = [], look = node => { for (const each of node.querySelectorAll('*')) { const box = each.getBoundingClientRect(); if (box.width && box.right > %(width)d + 1) found.push(each.tagName + ' ' + each.className); if (each.shadowRoot) look(each.shadowRoot); } }; look(page); return found; };
try { out.textContent = JSON.stringify(await (async () => { %(script)s })()); } catch (error) { out.textContent = JSON.stringify({ failed: String(error) }); }
</script>"""
READ = "await until(() => ['status', 'load', 'running', 'queue', 'recent'].every(name => text(name) && !/Reading/.test(text(name))));"


class Taken(web.Samples):
    """The samples, with a pause and a cancel that work."""

    paused = False
    cancelled = None
    changes: list = []

    def state(self):
        return web.Samples("paused").state() if self.paused else super().state()

    def pause(self, change):
        self.paused = change["paused"]

    def change_settings(self, change):
        self.changes = self.changes + [change]
        if "capacity" in change:
            raise ValueError("the CPU target is at most 150 percent")

    def cancel(self, number):
        self.cancelled = number
        raise ValueError("job %d <b>ended</b> already" % number)


class Browser:
    """What the test classes share; run.py runs the classes side by side."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        for file in web.PAGE.iterdir():
            shutil.copy(file, self.folder)

    def run_page(self, script, source=None, width=1000, address="/"):
        """What `script` returns, run in the page at `address`."""
        (self.folder / "test.html").write_text(HARNESS % {"width": width, "address": json.dumps(address), "script": script})
        server = web.server(source or web.Samples(), port=0, page=self.folder)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            done = subprocess.run([str(SHELLS[-1]), "--user-data-dir=%s" % (self.folder / "profile"), "--virtual-time-budget=20000",
                                   "--window-size=1200,1000", "--dump-dom", "http://127.0.0.1:%d/page/test.html" % server.server_port],
                                  capture_output=True, text=True, timeout=60)
        finally:
            server.shutdown()
            server.server_close()
        found = re.search(r'<pre id="result">(.*?)</pre>', done.stdout, re.S)
        self.assertTrue(found and found[1], done.stderr[-2000:])
        result = json.loads(html.unescape(found[1]))
        self.assertFalse(isinstance(result, dict) and result.get("failed"), result)
        return result

    def words(self, name="", parts=("status", "load", "running", "queue", "recent")):
        return self.run_page(READ + """return { 'load:day': page.querySelector('#panel executor-load').shadowRoot.firstChild.innerText,
            ...Object.fromEntries(%s.map(name => [name, text(name)])) };""" % json.dumps(parts), web.Samples(name))

    def tabs(self, name=""):
        """The words of every part of the other three tabs."""
        return self.run_page("""const words = {};
            for (const [tab, parts] of Object.entries({ types: ['types'], disk: ['disk'], settings: ['capacity', 'guards', 'admission', 'schedule'] })) {
                page.location.hash = tab;
                for (const name of parts) { await until(() => text(name) && !/Reading/.test(text(name))); words[name] = text(name); }
            }
            return words;""", web.Samples(name))


@unittest.skipUnless(SHELLS, "no headless shell of Playwright on this Mac")
class StatesTest(Browser, unittest.TestCase):
    def test_the_now_tab_says_what_runs_waits_and_finished(self):
        got = self.words()
        self.assertIn("Executor is running", got["status"])
        self.assertIn("CPU 70% 7 of 10 cores, target 80% Memory 19.5 GB target 24.5, stop 25.5, of 32 GB Disk 277 GB free", got["load"])
        self.assertIn("Emulator: 1 of 1 in use, Android build (job 812) Simulator: 1 free", got["load"])
        self.assertIn("Android build key: debug started 1 job shop-app Ticket 8671 PR 8702 4 cores, 12 GB, emulator, class checks 4.2 min of about 6 min"
                      ' Claude, session "Fix login screen"; planned at 3.4 cores, 6.1 GB from its last runs; it declares 4 cores, 12 GB'
                      " Also wrote to ~/.android ↳ Python tests", got["running"])
        self.assertIn("The line waits for iPhone build, the first in it: needs 8 GB, 5 GB is free", got["queue"])
        self.assertIn('1 shop-app Ticket 8671 PR 8702 iPhone build key: debug goes first Claude, session "Fix login screen" 5.1 cores 8 GB simulator 7 min 2 min Put back', got["queue"])
        self.assertIn("2 tools Python tests key: 200 2.6 cores 0.8 GB 1 min 20 s Put first", got["queue"])
        self.assertIn('Script: import_photos.py Codex, session "Photo import" Failed 9 min 0 s 0.6 cores 0.4 GB exit code 1: OSError: [Errno 28] No space left on device'
                      " Also wrote to ~/.npm, ~/Pictures/import", got["recent"])
        self.assertIn("Passed 12 min +67% 3.5 min 4.3 cores 7.6 GB", got["recent"])

    def bars(self, name=""):
        """Each bar of the load strip and of the running jobs: the color of its fill, and how many marks it has."""
        return self.run_page(READ + """return ['load', 'running'].map(name => [...root(name).querySelectorAll('.tr')].map(bar =>
            [bar.querySelector('i')?.className ?? 'none', bar.querySelectorAll('u').length]));""", web.Samples(name))

    def test_a_bar_has_its_marks_and_takes_the_color_of_a_crossed_line(self):
        self.assertEqual([[["", 1], ["", 2], ["", 2]], [["", 0], ["over", 0]]], self.bars())  # the second job runs past its usual time
        self.assertEqual([["over", 1], ["over", 2], ["red", 2]], self.bars("low-disk")[0])

    def test_critical_memory_pressure_is_red(self):
        class Critical(web.Samples):
            def state(self):
                found = super().state()
                found["load"]["memory_pressure"] = 4
                return found
        self.assertEqual("red", self.run_page(READ + "return root('load').querySelectorAll('.tr i')[1].className;", Critical()))

    def test_each_other_state_shows_in_words(self):
        empty = self.words("empty")
        self.assertIn("No job is running.", empty["running"])
        self.assertIn("No job waits.", empty["queue"])
        self.assertIn("No job has finished in the last 7 days.", empty["recent"])
        stopped = self.words("stopped")
        self.assertIn("Executor is stopped", stopped["status"])
        self.assertIn("No job starts until it runs again", stopped["status"])
        self.assertIn("no reading", stopped["load"])
        self.assertIn("No load was read", empty["load:day"])
        low = self.words("low-disk")
        self.assertIn("Low disk: 18.2 GB free; new jobs wait until 35 GB", low["status"])
        self.assertIn("Warning Jobs wait for a core: there is 3.4 times more work than cores", low["load"])
        self.assertIn("Warning macOS is short of free memory", low["load"])
        self.assertNotIn("Warning", empty["load"])
        self.assertIn("Paused by this page", self.words("paused")["status"])


@unittest.skipUnless(SHELLS, "no headless shell of Playwright on this Mac")
class TabsTest(Browser, unittest.TestCase):
    def test_the_other_tabs_say_what_their_data_holds(self):
        got = self.tabs()
        self.assertIn("Python tests 41 runs, 2 failed; 64 CPU minutes in the last 24 hours 0 s 2 min 4 min 6 min 16 Dec 19 Dec", got["types"])
        self.assertIn("Last 24 hours: 7 runs, 1 failed; run time 3 min (slowest 10%: 3.8 min); memory 1.2 GB", got["types"])
        self.assertIn("full 19 3 min 1.2 GB 2.9", got["types"])
        self.assertIn("Held by the executor's folders, 17.9 GB", got["disk"])
        self.assertIn("Android build ~/.android 17", got["disk"])
        self.assertIn("CPU target new jobs wait above it; 1 to 150 Now: 70%", got["capacity"])
        self.assertIn("Emulators at once 1 to 16 Now: 1 in use", got["capacity"])
        self.assertIn("Low disk Clear New jobs wait under 25 GB free, until 35 GB; 277 GB is free", got["guards"])
        self.assertIn("Android build, debug shop-app 4 cores, 12 GB 3.4 cores, 6.1 GB 12", got["admission"])
        self.assertIn("Tue 29 Dec 31 5.9 h 65 min", got["admission"])
        self.assertIn("Daily cleanup this Mac every day 04:00 1 core, 1 GB Passed, ran 1.6 min, 14 h ago, 6.2 GB freed in 9 h", got["schedule"])
        self.assertIn("Link check this Mac every 6 h 0.5 cores, 0.5 GB Failed, ran 41 s, 2.2 h ago, exit code 1: 3 links do not answer", got["schedule"])

    def test_the_other_tabs_with_no_history_say_so(self):
        got = self.tabs("empty")
        for name, words in (("types", "No job type has a history yet"), ("disk", "The executor holds no folder"), ("disk", "No job wrote outside"),
                            ("admission", "No job of a known type has run"), ("admission", "No job has started"), ("schedule", "Nothing is scheduled")):
            self.assertIn(words, got[name])


@unittest.skipUnless(SHELLS, "no headless shell of Playwright on this Mac")
class JobsTest(Browser, unittest.TestCase):
    def test_a_job_opens_to_its_details_and_its_log(self):
        got = self.run_page(READ + """
            root('running').querySelector('button').click();
            const job = await until(() => root('running').querySelector('executor-job').shadowRoot);
            await until(() => job.querySelector('[data-act=log]')).then(button => button.click());
            const log = await until(() => /compileDebugKotlin/.test(job.querySelector('pre').textContent) && job.querySelector('pre').textContent);
            const words = job.firstChild.innerText.replace(/\\s+/g, ' ');
            root('running').querySelector('button').click();
            root('recent').querySelector('[data-job="809"]').click();
            const done = await until(() => root('recent').querySelector('executor-job').shadowRoot);
            const used = await until(() => /declared/.test(done.firstChild.innerText) && done.firstChild.innerText.replace(/\\s+/g, ' '));
            return { log, words, used, closed: !root('running').querySelector('executor-job') };""")
        for text in ('Added by Claude, session "Fix login screen"', "Type android build", "Resource key debug", "Usual time 6 min, from the last 12 runs",
                     "Passed time 4.2 min", "Waited 48 s", "Class checks", "Devices emulator",
                     "Cores: declared 4, planned at 3.4, use is known when it ends", "What happened, newest first", "Started: attempt 1", "Device up: emulator phone-1", "Output 1.1 GB, in the project",
                     "Cache gradle, 4.2 GB, shared", "Also wrote to ~/.android", "Cancel job"):
            self.assertIn(text, got["words"])
        self.assertIn("2.9 used of 4 declared", got["used"])
        self.assertIn("1.2 used of 6 GB declared", got["used"])
        self.assertTrue(got["closed"])

    def test_an_open_job_stays_when_the_list_around_it_changes(self):
        class Moves(web.Samples):
            step = 0

            def state(self):
                found = super().state()
                if self.step == 1:
                    found["running"].pop(0)
                if self.step == 2:
                    found["queued"].reverse()
                return found

            def pause(self, change):
                self.step += 1
        got = self.run_page(READ + """
            const details = job => /Job \\d+/.test(job.shadowRoot.firstChild.innerText) && job.shadowRoot.firstChild.innerText.replace(/\\s+/g, ' ');
            root('running').querySelector('[data-job="815"]').click();
            const running = await until(() => root('running').querySelector('executor-job'));
            (await until(() => running.shadowRoot.querySelector('[data-act=log]'))).click();
            await until(() => /compileDebugKotlin/.test(running.shadowRoot.querySelector('pre').textContent));
            root('status').querySelector('button').click();
            await until(() => /Running \\(1\\)/.test(text('running')));
            const kept = [details(running), running.shadowRoot.querySelector('pre').textContent];
            root('queue').querySelector('[data-job="817"]').click();
            const queued = await until(() => root('queue').querySelector('executor-job'));
            await until(() => details(queued));
            root('status').querySelector('button').click();
            await until(() => root('queue').querySelector('[data-job]').dataset.job === '817');
            return [...kept, await until(() => details(queued))];""", Moves())
        self.assertIn("Job 815", got[0])
        self.assertIn("compileDebugKotlin", got[1])
        self.assertIn("Job 817", got[2])

    def test_a_waiting_job_is_put_first_and_back(self):
        class Marks(web.Samples):
            asked: list = []

            def put_first(self, number):
                self.asked = self.asked + [("first", number)]

            def put_back(self, number):
                self.asked = self.asked + [("back", number)]
                raise ValueError("job %d is finished" % number)
        source = Marks()
        said = self.run_page(READ + """
            root('queue').querySelector('[data-job="817"] [data-act=raise]').click();
            await until(() => !root('queue').querySelector('[role=alert]'));
            root('queue').querySelector('[data-job="816"] [data-act=lower]').click();
            const said = (await until(() => root('queue').querySelector('[role=alert]'))).innerText;
            return [said, root('queue').querySelectorAll('executor-job').length];""", source)
        self.assertEqual(["job 816 is finished", 0], said)  # and a press of the button opens no job
        self.assertEqual([("first", 817), ("back", 816)], sorted(source.asked, reverse=True))

    def test_each_reason_to_wait_is_in_plain_words(self):
        class Waits(web.Samples):
            def state(self):
                found = super().state()
                lines, own = [("cpu", "CPU: 7.9 of 8.0 cores busy, needs 2 (80% of 10); 3 jobs started in the last minute"), ("cpu", "CPU: 14.0 runnable threads of 8.0 cores, needs 1 (80% of 10)"),
                              ("memory", "memory: 19.5 GB used, needs 8 GB, target line 24.5 GB; it starts when it fits"), ("paused", "new jobs are paused (by page)"),
                              ("pending", "waits for the executor")], [("dependency", "dependency: after job 812, which is running"),
                              ("folder", "job 812 comes first in the project copy /work/shop"), ("sample", "no host sample")]
                row = found["queued"][1]
                self.at = (getattr(self, "at", -1) + 1) % len(lines)
                found["queued"] = [dict(row, wait={"kind": lines[self.at][0], "reason": lines[self.at][1], "seconds": 5, "place": 1})] + [
                    dict(row, id=900 + i, wait={"kind": kind, "reason": reason, "seconds": 5, "place": None}) for i, (kind, reason) in enumerate(own)]
                return found
        got = self.run_page(READ + """const said = [], first = () => root('queue').querySelector('.pill').parentNode.innerText.replace(/\\s+/g, ' ');
            for (let i = 0; i < 5; i++) { said.push(first()); const now = said.at(-1); await until(() => first() !== now); }
            return [said, text('queue')];""", Waits())
        line = "The line waits for Python tests, the first in it: "
        self.assertEqual({"CPU " + line + "it needs 2 cores; 7.9 cores are busy, and new jobs may fill 8; 3 jobs started in the last minute",
                          "CPU " + line + "it needs 1 core; work for 14 cores is there, and new jobs may fill 8",
                          "Memory " + line + "it needs 8 GB; 19.5 GB is used, and new jobs may fill 24.5 GB; it starts when it fits",
                          "Paused " + line + "new jobs are paused (by page)",
                          "Next check " + line + "it starts at the next check if there is room"}, set(got[0]))
        for words in ("waits: after job 812, which is running", "waits: job 812 comes first in the project copy /work/shop", "waits: no host sample"):
            self.assertIn(words, got[1])

    def test_a_long_list_shows_ten_and_more_at_a_press_and_a_column_no_row_fills_is_hidden(self):
        class Many(web.Samples):
            def state(self):
                found = super().state()
                found["recent"] = [dict(found["recent"][4], id=number, labels=[]) for number in range(700, 725)]
                return found
        got = self.run_page(READ + """const rows = () => root('recent').querySelectorAll('tr[data-job]').length, press = name => root('recent').querySelector(`[data-act=${name}]`).click();
            const seen = [rows()], heads = [...root('recent').querySelectorAll('th')].filter(head => head.offsetWidth).map(head => head.innerText);
            press('more'); seen.push(rows()); press('more'); seen.push(rows()); press('less'); seen.push(rows());
            return [seen, heads];""", Many())
        self.assertEqual([10, 20, 25, 20], got[0])
        self.assertEqual(["Finished", "Project", "Job", "Result", "Ran for", "Waited", "CPU used", "Peak memory", "Note"], got[1])

    def test_the_graph_says_the_values_under_the_pointer(self):
        got = self.run_page("""
            const graph = await until(() => page.querySelector('#panel executor-load').shadowRoot.querySelector('.gr')), box = graph.getBoundingClientRect();
            graph.dispatchEvent(new PointerEvent('pointermove', { bubbles: true, clientX: box.right - 1, clientY: box.top + 5 }));
            const tip = graph.querySelector('.tip'), said = [tip.hidden, tip.innerText.replace(/\\s+/g, ' ')];
            graph.parentNode.parentNode.dispatchEvent(new PointerEvent('pointerleave'));
            return [...said, tip.hidden, graph.querySelectorAll('polyline').length];""")
        self.assertEqual([False, True, 3], [got[0], got[2], got[3]])
        self.assertRegex(got[1], r"^\d\d:20 CPU: 70% Memory: 19.5 GB Disk free: 277 GB$")

    def test_pause_shows_at_once_and_a_refused_cancel_says_why(self):
        source = Taken()
        got = self.run_page(READ + """
            root('status').querySelector('button').click();
            await until(() => /New jobs are paused/.test(text('status')) && /new jobs are paused/.test(text('queue')));
            const button = root('status').querySelector('button').innerText;
            root('running').querySelector('button').click();
            const job = await until(() => root('running').querySelector('executor-job').shadowRoot);
            (await until(() => job.querySelector('[data-act=cancel]'))).click();
            return { button, error: (await until(() => job.querySelector('[role=alert]'))).innerText };""", source)
        self.assertEqual({"button": "Resume new jobs", "error": "job 812 <b>ended</b> already"}, got)
        self.assertEqual(812, source.cancelled)

    def test_a_lost_reading_keeps_the_last_one_and_says_so(self):
        class Breaks(web.Samples):
            reads = 0

            def state(self):
                self.reads += 1
                if self.reads > 1:
                    raise OSError("the store is locked")
                return super().state()
        got = self.run_page(READ + "await until(() => /Not up to date/.test(text('status'))); return [text('status'), text('running')];", Breaks())
        self.assertIn("Not up to date: OSError: the store is locked", got[0])
        self.assertIn("Android build", got[1])

    def test_a_setting_is_sent_when_entered_and_a_refused_one_comes_back(self):
        source = Taken()
        got = self.run_page("""
            const field = () => root('capacity').querySelector('[data-name=cpu_target_pct]'), type = value => { field().value = value;
                field().dispatchEvent(new Event('input', { bubbles: true })); field().dispatchEvent(new Event('change', { bubbles: true })); };
            await until(field);
            root('capacity').querySelector('[data-k="cpu_target_pct+"]').click();
            await until(() => root('capacity').querySelector('.err'));
            type('900');
            await until(() => field().value === '80');
            const error = (await until(() => root('capacity').querySelector('.err'))).innerText, value = field().value;
            return { error, value };""", source, address="/#settings")
        self.assertEqual({"error": "the CPU target is at most 150 percent", "value": "80"}, got)
        self.assertEqual([{"capacity": {"cpu_target_pct": 85}}, {"capacity": {"cpu_target_pct": 900}}], source.changes)

    def test_a_saved_setting_shows_at_once_so_a_second_press_adds_to_it(self):
        class Kept(web.Samples):
            target = 80

            def settings(self):
                found = super().settings()
                next(row for row in found["capacity"] if row["name"] == "cpu_target_pct")["value"] = self.target
                return found

            def change_settings(self, change):
                self.target = change["capacity"]["cpu_target_pct"]
        source = Kept()
        got = self.run_page("""
            const press = () => root('capacity').querySelector('[data-k="cpu_target_pct+"]').click(), said = () => root('capacity').querySelector('[role=status]');
            await until(() => root('capacity').querySelector('[data-k="cpu_target_pct+"]'));
            press();
            await until(said);
            const value = root('capacity').querySelector('[data-name=cpu_target_pct]').value;
            press();
            await until(() => root('capacity').querySelector('[data-name=cpu_target_pct]').value === '90');
            return value;""", source, address="/#settings")
        self.assertEqual(("85", 90), (got, source.target))

    def test_a_type_that_used_no_cores_has_two_steps_on_its_axis(self):
        class Idle(web.Samples):
            def types(self):
                found = super().types()
                for day in found["types"][0]["days"]["cores"]:
                    day.update(median=0.0, high=0.0)
                return found
        got = self.run_page("""await until(() => root('types').querySelector('[data-act=cores]'));
            root('types').querySelector('[data-act=cores]').click();
            const steps = await until(() => /cores/.test(root('types').querySelector('.y').innerText) && root('types').querySelector('.gr').querySelectorAll('.y'));
            return [...steps].map(step => step.innerText);""", Idle(), address="/#types")
        self.assertEqual(["0 cores", "0.1 cores"], got)

    def test_a_callers_words_are_text_and_only_web_links_are_links(self):
        class Rude(web.Samples):
            def state(self):
                found = super().state()
                found["running"][0].update(title="<img src=x>", labels=[{"name": "a", "text": "<i>x</i>", "url": "javascript:alert(1)"}])
                return found
        got = self.run_page(READ + "return [root('running').querySelectorAll('img, i:not([style])').length, root('running').querySelectorAll('a').length, text('running')];", Rude())
        self.assertEqual([0, 0], got[:2])
        self.assertIn("<img src=x>", got[2])
        self.assertIn("<i>x</i>", got[2])


@unittest.skipUnless(SHELLS, "no headless shell of Playwright on this Mac")
class PartsTest(Browser, unittest.TestCase):
    PARTS = (("status", "state", "Executor is running"), ("load", "state", "7 of 10 cores"), ("load", "load", "Disk free 277 GB"),
             ("running", "state", "Android build"), ("queue", "state", "iPhone build"), ("recent", "state", "Web tests"),
             ("job", "jobs/812", "Job 812"), ("types", "types", "Python tests"), ("disk", "disk", "Largest first"),
             ("capacity", "settings", "CPU target"), ("guards", "settings", "Memory pressure"), ("admission", "settings", "is planned at"),
             ("schedule", "settings", "Daily cleanup"))

    def test_a_part_works_alone_on_an_empty_page(self):
        (self.folder / "alone.html").write_text("""<!doctype html><script type="module" src="/page/parts.js"></script><script>
            const [name, src] = location.search.slice(1).split(','), part = document.createElement('executor-' + name);
            part.setAttribute('src', '/api/' + src); document.documentElement.append(part);</script>""")
        got = self.run_page("""const found = [];
            for (const [name, src] of %s) {
                const own = document.body.appendChild(document.createElement('iframe'));
                own.src = '/page/alone.html?' + name + ',' + src;
                found.push(await until(() => { const words = own.contentDocument.querySelector('executor-' + name).shadowRoot.firstChild.innerText; return !/Reading/.test(words) && words; }));
                own.remove();
            }
            return found;""" % json.dumps(self.PARTS))
        for (name, src, words), shown in zip(self.PARTS, got):
            self.assertIn(words, shown, (name, src))

    def test_a_phones_width_needs_no_sideways_scroll(self):
        script = READ + """root('running').querySelector('button').click();
            await until(() => root('running').querySelector('executor-job').shadowRoot.querySelector('.kv'));
            const found = [[page.documentElement.scrollWidth, wide()]];
            for (const [tab, last] of [['types', 'types'], ['disk', 'disk'], ['settings', 'schedule']]) {
                page.location.hash = tab;
                await until(() => text(last) && !/Reading/.test(text(last)));
                found.push([page.documentElement.scrollWidth, wide()]);
            }
            return found;"""
        self.assertEqual([[375, []]] * 4, self.run_page(script, width=375))


if __name__ == "__main__":
    unittest.main()
