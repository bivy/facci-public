# The executor

The executor runs any command as a job on one Mac, when the machine has room for it. It knows nothing of tickets,
GitHub, releases or agents: a caller's words about its job are stored and shown, never looked up.

This is its contract. The code owns exact values; this page owns names, shapes and which part may change what. To install and
use the executor, read [the guide](../README.md) first.

- [Parts](#parts): what each file does, and the calls between them
- [Folders on disk](#folders-on-disk), [Site file](#site-file), [Job record](#job-record), [Admission](#admission),
  [Schedule](#schedule), [Pause, cancel and free](#pause-cancel-and-free)
- [Folders](#folders), [Write watcher](#write-watcher), [Messages](#messages), [Load reader](#load-reader)
- [Page and data](#page-and-data), [Icon](#icon)
- [Tests](#tests)

## Parts

`executor/` is flat: modules load each other by bare name from this folder, and import nothing outside it but Python's
standard library (`tests/test_imports.py`).

| Files | Do | Described in |
| --- | --- | --- |
| `heavy_slots.py` | a session's command line: `run`, `attach`, `note`, and `status` of the boot token, which lets one job or test suite at a time start simulators | [Job record](#job-record), [Messages](#messages) |
| `job_executor.py` and the modules [below](#the-queues-modules) | the queue: its command line, and the names callers take | the sections up to Pause, cancel and free |
| `attempt_runner.py` | one attempt of a job's command, from its start to its end | |
| `job_devices.py` | the devices the executor starts for a job | [Admission](#admission) |
| `job_schedule.py` | timed work | [Schedule](#schedule) |
| `job_options.py`, `callers.py`, `project.py` | what a caller says about its job, and what is found out: who added it, its labels, its project | [Job record](#job-record) |
| `learned_needs.py` | what a class of jobs needed before | [Learned needs](#learned-needs) |
| `folders.py`, `clean_folders.py`, `declarations.json` | a job's folders and what it holds | [Folders](#folders) |
| `watcher.py` | what a job writes outside its folders | [Write watcher](#write-watcher) |
| `messages.py` | the text a session reads | [Messages](#messages) |
| `load_reader.py` | the machine's figures | [Load reader](#load-reader) |
| `data.py`, `web.py`, `page/`, `docs/sample/` | the page and its data | [Page and data](#page-and-data) |
| `icon/` | the menu-bar icon | [Icon](#icon) |
| `install.sh`, `service*.py` | the installer, the services, and `service_library.py` for a program that loads the executor's modules | [Install](install.md) |
| `paths.py`, `job_env.py`, `facci_util.py`, `hooks.py` | where things are, the names of the job's variables and files, the site file, and `asked`, which makes a call whose failure harms no job | |

### The queue's modules

Each imports only those above it.

| Module | Holds |
| --- | --- |
| `job_needs.py` | how much a job counts for: its type and class, declared and measured cores and memory |
| `host_budget.py` | the settings (`Budget`), the reading of the host, and what a change to a setting may be |
| `start_order.py` | the order queued jobs start in |
| `admission.py` | which queued jobs start now and why each other one waits: `admit`, a pure decision |
| `job_notes.py` | a caller's note of why its job runs, kept and shown |
| `job_store.py` | `Store`: the database and the settings files, every read and write |
| `job_logs.py` | a job's log and folder: the capped log, its readers, what the prune packs and removes |
| `job_sample.py` | the CPU, memory and disk use of all processes of a job |
| `supervisor.py` | the process that starts one job's command, ends it and records its end |
| `executor_loop.py` | `Executor`: the pass that starts, adopts, relieves and prunes |

A caller outside this folder takes names from `job_executor` alone ([Callers](install.md#callers)).

### Calls between the parts

`store` is `job_executor.Store`; `job` is a [job record](#job-record).

| Call | When, and in which process | It answers | When it raises |
| --- | --- | --- | --- |
| `project.of(cwd)` | at submit, the caller's | `Project(name, root)`: `root` is the project copy's top folder, `name` what all its worktrees share; in no git checkout `name` is null and `root` the folder | both null |
| `callers.who(environ, agent, session)` | at submit, the caller's | `{"agent", "session"}`, each text or null | the two options as given |
| `callers.labels(cwd, given)` | at submit, the caller's | the job's labels | `given` |
| `learned_needs.planned(store, jobs, budget, now)` | each pass, the executor's | the queued and running jobs, each with `need` and `declared_need` (cores, GB) where a class is known | planned by type |
| `learned_needs.usual(store, job)` | on reading | `{"seconds", "runs", "from"}`, or `None` with too few runs; `from` is `key` or `type` | the read fails |
| `learned_needs.classes(store, now)` | on reading | the rows of `/api/types` | the read fails |
| `folders.waits(store, queued, running)` | each pass, before planning | `{job id: (kind, reason)}` of jobs that wait for a folder another job uses. Of several queued jobs that want one folder, all but the first wait: they could start in one pass | no job waits for a folder |
| `folders.prepare(store, job, attempt, env)` | before the command starts, the supervisor's | `Prepared(env, command, allowed)`: variables to add, the command with the tool's own options, the paths the job may write | the command starts as given, watched, with a temporary folder of its own; it may write that, `cwd` and its artifact folder |
| `watcher.start(store, job, command, allowed)` | after `prepare`, the supervisor's | a watch: `.command` to start instead, `.finish(exit_code)`; `None` for a job that runs unwatched | the job runs unwatched |
| `folders.settle(store, job, attempt)` | the command ended, its end not yet recorded; the supervisor's | nothing: it measures, deletes and records | what it had not done is left to `sweep` |
| `folders.sweep(store)` | each pass, the executor's | nothing: it removes what a lost job left and what is past its time | the next pass tries again |
| `folders.holds(store)` | `holds`, `/api/disk` | rows of `/api/disk` `largest` | the read fails |
| `folders.free(store, number)` | `free N`, the page | bytes freed; `ValueError` says why not | the caller reads why |
| `messages.queued(store, job)`, `.waiting(...)`, `.started(...)`, `.ended(...)` | `run` and `attach`, the session's | lines to print | plain lines are printed |

The order at the end is: the command ends, `watch.finish`, `folders.settle`, then the job's end is recorded. So whoever
reads a finished job reads its places and folders too. `settle` is also called for an attempt that memory pressure stops
and queues again, which it cannot tell from an end, so `sweep` passes over the folders of a queued or running job.

A call that raises never changes a job's result: it is one line in the job's log (supervisor), the executor's log (pass) or
on stderr (the caller), and the job goes on as the last column says.

### Database writes

Only `Store` writes the database. The other parts call:

| Method | Writes |
| --- | --- |
| `add_folder(job, kind, path, name=None, project=None, project_root=None, shared=False)` | a folder the job uses, and that it uses it now |
| `note_folder(path, bytes=None, delete_at=None, freed_at=None)` | what a folder holds, when it goes, that it went; only the values given |
| `folder_rows(job=None, kind=None)` | reads them |
| `set_watched(job, text)` | `watched` |
| `add_places(job, places)` | the places a job wrote outside its list, each once |
| `place_counts(since)` | reads `[{"type", "place", "jobs"}]`, most jobs first |
| `add_unwatched(type, reason, job=None)`, `unwatched()` | the types that run unwatched |
| `pause(by)`, `resume(by)`, `paused()` | the pause |

## Folders on disk

`paths.executor_folder()` is `<runner folder>/executor`. `paths.runner_folder()` is `~/.facci/runner` when it exists, else
`~/actions-runner` when that exists, else `~/.facci/runner`; a link is followed, so both names give one path.

| Under it | Holds |
| --- | --- |
| `code/` | the installed files, and `site.json` ([Site file](#site-file)) |
| `data/` | the store: `jobs.sqlite`, `budget.json` (the settings), `pause.json`, `schedule.json`, `journal.jsonl`, `locks/`, `logs/<job>/` |
| `load/` | `load-now.json` and `load.jsonl`, from the load reader |
| `tmp/<job>`, `out/<job>`, `build/`, `cache/<name>` | what jobs hold ([Folders](#folders)). Short names: a socket path stays under 104 bytes |

`FACCI_JOB_STORE` or `--store` names another `data/` folder, as tests do.

The database has its own schema. Its version starts at 1001, above every version of an earlier executor, so neither opens the
other's file. A file with another version is refused with its path; there is no migration.
`data/executor.lock` is held by the running executor, and its time is when that executor started (`state.executor.since`).

## Site file

What belongs to one Mac or its projects, and not to the executor, is in a JSON object: `~/.config/facci/site.json`, then
`site.json` beside the installed code. Each key is read from the first of the two that has it with the right type. An update
keeps both files; uninstalling deletes the second with the code. With no file each list is empty and there is no device provider.

| Key | Value | Does |
| --- | --- | --- |
| `session_env` | a list of variable names | a job gets these from the session that submits it, beside the built-in ones |
| `secret_env` | a list of variable names | a build started with `heavy_slots.py run` whose environment holds one of these runs at once, outside the queue, with a warning, because the store would keep the value |
| `device_provider` | a path | the Python file that names this Mac's [device kinds](#admission); `install.sh --device-provider` writes it |

A job gets, of its caller's environment, only the names in `SESSION_ENV` (`job_env.py`) and in `session_env`: the ones any
Mac's shell, locale, Python, JDK, Android SDK, Xcode and Gradle use, and the executor's own. The store keeps a job's
environment until the job ends, so a name that holds a secret belongs in `secret_env`, never in `session_env`.

## Job record

`job_executor.py show N --json` prints it. What a caller gives is stored as given.

| Field | From | Meaning |
| --- | --- | --- |
| `id`, `state`, `attempt` | executor | `queued`, `running`, `succeeded`, `failed`, `cancelled`, `lost` |
| `command`, `cwd`, `env_keys` | caller | the environment's names; its values are never shown |
| `type` | `--type` | what kind of work: lower-case words joined by `-`. Known: `android-build`, `iphone-build`, `swift-tests`, `python-tests`, `web-tests`, `container-build`, `evaluation`, `simulator`, `emulator`, `script`. Any other is allowed |
| `resource_key` | `--resource-key` | splits a type whose runs need different room, such as `full` and `200` |
| `project`, `project_root` | `project.of(cwd)` | `project` is null when `cwd` is in no git checkout |
| `cores`, `mem_gb`, `devices`, `resources` | `--cores`, `--mem`, `--device`, `--resource` | declared |
| `cpu_seconds`, `peak_mem_gb` | executor | used, once the job ended |
| `added_by` | `--agent`, else `Codex` with `CODEX_THREAD_ID` set, else `Claude` with `CLAUDECODE` set; `--session` | `{"agent", "session"}`; null reads "not given". Neither agent gives its session's name in the environment, so only `--session` does |
| `labels` | `--label NAME=TEXT`, `--link NAME=URL`; `repository` and `branch` from the git of `cwd` | `[{"name", "text", "url"}]` in the order given; a link joins the label of its name, and alone its text is the URL. `repository` is the `origin` path, linked where its host is a site's name, with no user or password; `branch` has no link; neither is read over a given label of its name |
| `folders` | `--output PATH`, `--writes PATH`, `--cache NAME`, `--declaration NAME`, `--keep-output TIME` | the caller's declaration: `{"output", "writes", "caches", "declaration", "keep_output"}`, absent keys not given |
| `folder_rows` | executor | the folders the job used, as in `/api/jobs/<id>` |
| `watch` | `--no-watch` | false when the caller asked to go unwatched |
| `watched` | watcher | `watched`, once the command ended, or `not watched: <why>`; else null |
| `places` | watcher | the places written outside the list, each cut to its tool's folder |
| `queued_at`, `started_at`, `finished_at`, `exit_code`, `wait_kind`, `wait_reason`, `log` | executor | times are epoch seconds |

`keep_output` is seconds, `null` for not given (a day), or `"always"`; `TIME` is written `0`, `12h`, `3d` or `always`.

`run`, `submit` and `Store.submit` take the same names. `submit` also takes:

| Field | From | Meaning |
| --- | --- | --- |
| `priority` | `--priority` | the class: `landing`, `child`, `checks`, `worker` or `maintenance` ([Admission](#admission)) |
| `raised` | `--raise`, `raise N`, `lower N` | goes first in its place; a child follows its parent's mark until it has its own |
| `parent` | `--parent`, else `FACCI_JOB_ID` | the running job this one belongs to; a child's class is at least `child` |
| `after` | `--after N` | starts once those jobs have succeeded; cancelled when one ends otherwise |
| `cancel_key` | `--key` | a group: `cancel --key` ends every job of it |
| `time_limit`, `latest_start` | `Store.submit` and the schedule only | seconds an attempt may run; the time from which it starts without the CPU test |
| `ticket` | `--ticket`, `FACCI_JOB_TICKET` | a label, `owner/repo#N`, shown and never read by a rule; a child takes its parent's |
| `meta` | `--meta KEY=VALUE` | a JSON object the caller keeps on its job. The executor reads of it `type`, `job_type`, `schedule`, `kind`, `service`, `unattended`, `docker`, `waits_for_jobs`, `waiter`, `decision` and `reused`, no other key |

### Tables

| Table | One row for |
| --- | --- |
| `jobs` | a job, with the fields above |
| `attempts`, `attempt_bytes`, `attempt_reads` | an attempt: its times, end, use, and the bytes it wrote and read |
| `events` | what happened to a job, and when |
| `devices` | a device up for a job |
| `ticket_marks` | nothing: unused, kept so that every file of this version is alike |
| `folders` | a folder the executor made or a job named: `path` (key), `kind` (`work`, `temporary`, `output`, `build`, `cache`, `other`), `name`, `project`, `project_root`, `shared`, `bytes`, `measured_at`, `used_at`, `delete_at`, `freed_at` |
| `job_folders` | a job using a folder: `job`, `path` |
| `places` | a place a job wrote outside its list: `job`, `place` |
| `unwatched_types` | a type that runs unwatched: `type`, `reason`, `job`, `at` |

## Admission

A job starts when the jobs it comes after have succeeded, its named resources and devices are free, and it fits the budget:

- **CPU**: busy cores, plus the counted cores of jobs too young to show in the reading, plus its own, within the CPU target.
- **Memory**: used, plus the young jobs', plus its own, within its line: the stop line for the classes `landing` and `child`,
  the lower target line for the rest. At the stop line, or at critical memory pressure, nothing starts; at critical pressure
  the newest job of the lowest class is also queued again.

A reading with no `cpu_busy` or no `mem_used_gb` holds new work as no reading does, with the reason
`the host sample has no CPU figure` (or `no memory figure`): an unread figure is not taken for an idle Mac. The jobs that
start without a reading still start.

A job waits with one reason. The start order is, in turn:

1. the place: `landing` jobs, then all others, then the runs a session waits for (`run --kind interactive`; one with
   `FACCI_SERVICE_RUN=1` or `FACCI_LEASE_AT_LIMIT=cancel` goes with the others);
2. a raised job first;
3. the older job first.

No job starts ahead of an earlier one that waits for the budget, whatever its size, with these exceptions:

- A job that counts 1 core or less and fits passes one that waits on CPU.
- A child of a running job is not held by new work ahead of it, so what has started can finish.
- A job that waits for another job, a resource, a device or a reading holds back no one.
- With no job at work, the first job that waits only for the budget starts, whatever it needs. A running job with
  `waits_for_jobs` in its `meta` is not at work.
- When no running job holds cores, memory or a device, the first job that only the CPU holds starts.
- A job that declares nothing starts without the budget tests, except the stop line and critical pressure.
- A job past its `latest_start` starts without the CPU test and without a reading, up to the stop line.

Under 25 GB free new jobs wait, except a running job's children and maintenance, and the [schedule's](#schedule)
`cleanup` entry is started; they go on at 35 GB.
No message is sent anywhere: the reason is on the job and in the log.

Device kinds come from a provider: `device_provider` in the [site file](#site-file) names a Python file with `device_kinds() -> {kind: settings}` and
`device_driver(kind, store_dir, job)`. That file finds its neighbours in its own folder and shares this folder's modules of
the same names. With none, no device kind exists and every job without devices runs.

### Learned needs

A *class* is project, type, resource key and devices. `project` is the main checkout's folder name, the same in each of
its worktrees (`project.of`); a job in no git checkout has none. The shortest call names a type and a command:
`heavy_slots.py run --type python-tests -- <command>` declares 4 cores and 6 GB (`--units 1`).

| Figure | From | Which runs |
| --- | --- | --- |
| cores, memory | the 90th percentile (nearest rank, never above the second largest) of mean cores and of peak memory | succeeded, with every device asked for |
| usual time | the median of start to end | succeeded |

- Each figure reads the newest 20 runs of the class among the finished jobs the store keeps (30 days), and counts from 5 runs.
  A class with fewer reads its type's figure, over every project and key with the same devices, then, for cores and memory,
  the declaration.
- A learned need replaces the declaration whatever it was, so two callers that declare differently are planned alike. A job
  that declares nothing keeps starting without the budget tests. The setting `measured_needs` off plans every job at its
  declaration.
- The job keeps what it declared (`cores`, `mem_gb`) and what it used (`cpu_seconds`, `peak_mem_gb`).
- Time orders nothing.

`/api/types` covers the last 14 days: per type, each day's median and 90th percentile of time, memory and cores, and per
resource key the runs, the median time, and the 90th percentile of memory and cores.

## Schedule

`data/schedule.json` is a JSON list of timed work, empty after an install. The executor submits each entry that is due as a
job of the class `maintenance`, and reads the file again when it changes, with no restart.

```json
[
 {"name": "cleanup", "command": ["/usr/bin/python3", "/path/to/cleanup.py"], "daily": "04:00", "time_limit_s": 1800},
 {"name": "git-gc", "command": ["/usr/bin/git", "-C", "/path", "gc"], "every_s": 86400, "held": "until the disk is moved"}
]
```

| Key | Meaning |
| --- | --- |
| `name` | lower-case letters, digits and dashes; each once. `cleanup` is also started when the disk is low ([Admission](#admission)) |
| `command` | the command and its arguments, a list of texts |
| `every_s` or `daily` | exactly one: seconds since the last submit, or a local time `HH:MM` or a list of different ones |
| `cores`, `mem_gb` | what it declares; 1 and 1 when not given |
| `time_limit_s` | seconds an attempt may run; over it the job fails |
| `latest_start_s` | this many seconds after its due time it starts without the CPU test |
| `cwd` | the folder it runs in; the home folder when not given |
| `env` | variables to set. Beside them the job has `HOME`, `PATH`, `USER` and `LOGNAME`, and `FACCI_ROOT` and the names of `session_env` that the executor's own environment has |
| `waits_for_jobs` | `true` for a job that only waits for jobs it submits |
| `held` | why the entry does not run: it is shown with this reason and never submitted |

- An entry is not submitted while a job of it is queued or running.
- An `every_s` entry that never ran is submitted at once. A `daily` one waits for its next time. A time the Mac slept through is
  run once, when it wakes.
- An entry with an unknown key, or without a valid value, is refused with a warning in the executor's log; at a start the
  others still run. `cores`, `mem_gb` and `cwd` are checked only when its job is submitted. A changed file with any such entry is not taken: the last good schedule stays.

## Pause, cancel and free

| Command | Address | Effect |
| --- | --- | --- |
| `job_executor.py pause`, `resume` | `POST /api/pause` | no queued job starts; running ones go on. It lasts until resumed, through restarts of anything |
| `job_executor.py cancel N` | `POST /api/jobs/N/cancel` | a queued job ends at once; a running one's whole process group gets SIGTERM, then SIGKILL after 10 s |
| `job_executor.py free N` | `POST /api/jobs/N/free` | deletes one finished job's own temporary and output folders; refused for a job that has not ended |
| `job_executor.py holds` | `GET /api/disk` | what is held, largest first |

## Folders

A job's folders are where it works (its project copy), its temporary folder, its output, named shared caches and, for some
tools, the build folder of its project copy.

| Folder | Path | When it goes |
| --- | --- | --- |
| temporary | `tmp/<job>`, in `TMPDIR` | when the command ends, however it ends; within a minute for a job whose supervisor was lost |
| output | `out/<job>`, in `FACCI_JOB_OUTPUT` | a day after the end, or as `--keep-output` says; at once when empty |
| cache | `cache/<name>`; `FACCI_JOB_CACHES` is the folder that holds each `--cache NAME` | never by itself |
| build | `build/<project>-<hash of the copy's path>` | never by itself |

The executor deletes only these, each by a name it gave, and enters no link and no mounted volume. A path the caller or a
declaration names (`--output`, `--writes`, `writes`) is recorded and never deleted; `--output PATH` replaces `out/<job>`. With
another store (`--store`), the four folders are inside that store's folder. An `out/<job>` that this database has no record of is an
earlier database's: it is renamed `<job>.before-<time>` and stays.

**Declarations.** [`declarations.json`](../declarations.json) has one for Gradle, Xcode, Swift packages, Python, npm, pnpm and a
script. `--declaration NAME` picks one; else the first whose `tools` match the command's tool does, seen past `env NAME=value`,
`xcrun` and a shell that runs a script file; else `script`, which adds nothing. A project's `.executor.json`, at its root, has
the same shape: each key it gives replaces that key of the declaration of that name, or makes a new one.

| Key | Meaning |
| --- | --- |
| `tools` | names of the command's tool; `*` matches any text |
| `env` | variables to set; one the job already has stays as the caller set it |
| `env_add` | variables to add text to |
| `options` | options put right after the tool, each `[option, value]`; one the command already has is left out |
| `when` | words of which the command needs one before it gets `options` |
| `writes` | other paths the tool writes |
| `alone` | one such job at a time in a project copy |

A text names a folder as `{build}`, `{cache:NAME}`, `{home}` or `{project}`. A cache's name is lower-case.

- Jobs with `alone` (Gradle, Xcode, Swift) in one project copy run one after another, a running job's child first, then by job number, and the later ones wait
  with the kind `folder`. A job does not wait for its parent, nor when its command names its own build folder.
- Gradle's home is `cache/gradle`, so `~/.gradle/gradle.properties` is not read; a caller that needs it sets
  `GRADLE_USER_HOME`. Its daemon outlives the job, so its Java temporary folder is `cache/gradle-tmp`.
- pnpm and SwiftPM keep their own stores: pnpm refuses a copy whose modules came from another store.

**What is held.** At its end a job's temporary and output folders and its build folder are measured, as `du` counts them; a cache
is measured once a day. `holds` lists what the executor made and has not deleted; a build folder whose project copy is gone has
`unused_copy`. `free N` deletes the temporary and output folders of one ended job.

**Daily cleanup.** `clean_folders.py` lists the build folders and caches that no running job uses and none used for 7 days;
`--apply` deletes them. Nothing starts it: whoever keeps the Mac's cleanup adds it.

## Write watcher

A job runs in a macOS sandbox that allows everything and reports each write outside the job's `allowed` paths to the system log,
under a tag of the attempt's own. A thread of the supervisor reads those lines while the job runs, so the end of a long job costs
no more than that of a short one. A write is never refused and never fails the job: the session is told its place, and places
are counted per type by the number of jobs. `MacReports` in `watcher.py` holds every macOS call; `start` takes another in its place.

**A place** is the tool's folder, never a file: `~/.npm`, `~/.cache/uv`, `~/Library/Caches/org.swift.swiftpm`, `~/Pictures/import`,
`~/projects/shop/.git`, else the first two folders of the path (`/opt/homebrew`). A temporary folder (`/private/tmp`, the user's
`/private/var/folders/…/T`) is one place, since names in it are random. A setting file directly in the home folder is its own place.

**Places are a lower bound.** Missing from them:

- lines the system log drops: one process that wrote 20,000 files in 2.4 s lost none, four at once that wrote 80,000 in 4.3 s
  lost 12%;
- what a process writes that the job did not start (a daemon, Docker), and what a set-uid or set-gid program such as `ps` or `sudo` writes: macOS
  refuses those in any sandbox, so they run outside it;
- `/dev`, the store, and Apple's `xcrun_db`, which `git` rewrites: left out.

**Unwatched.** The job's `watched` says `not watched: <why>` when:

- its type is in `unwatched_types`, or its type or any word of its command, a shell's line included, names a tool of the types a
  store's list starts with (`UNWATCHED` in `watcher.py`): iPhone builds, Swift packages, Gradle builds, Chromium browsers and Codex.
  A word that only happens to be a tool's name, as in `rg codex`, counts too;
- its command is not found;
- the caller gave `--no-watch`;
- the system has no such sandbox, the job executor itself runs in one, or the log does not answer within 5 s;
- the log stopped answering during the job. The places seen until then stay.

**A type that breaks.** macOS starts no sandbox inside another. When a watched job fails and its output has macOS's refusal
(`sandbox_apply: Operation not permitted`, or Chromium's `sandbox initialization failed: Operation not permitted`), its type joins
`unwatched_types` with the job's number, and [the session is told](#messages) to run it again. The executor reruns nothing. A tool that
hides the refusal in its own words is not recognised: its jobs need `--no-watch`. A job given no `--type` has its tool's name as
type, so one refused `bash` script takes every untyped `bash` job off the watch. So does a failed job that only prints those words.
No command puts a type back.

## Messages

The text a session reads; `run` and `attach` print it on stderr, each line starting `executor: ` (a warning of the command itself starts `heavy_slots: `), and the job's own output
goes to stdout. [`sample/session.txt`](sample/session.txt) has each case.

| When | Lines |
| --- | --- |
| queued | the class, what the job declares, its class's usual time where known |
| waiting, once a pass gave a reason and then each minute | the place in the queue and the job's `wait_reason` as it is. A disk wait says instead how much is free, the 35 GB new jobs start at, what the cleanup freed and the two largest things held |
| started | how long it waited |
| `run` stops waiting | it keeps its place, is cancelled with no waiter for 15 min, and the command that waits again |
| ended | passed, failed with its log, or cancelled and why; each output folder with its size and when it is deleted; the places written outside its folders; a type that now runs unwatched |

A figure the store does not hold is left out. `run` exits with the command's exit code, and 75 when the job still waits after
100 s. With no waiter for 15 minutes a queued job is cancelled.

## Load reader

`load_reader.py run` writes the machine's figures in `paths.load_folder()`: `load-now.json` every 15 s,
replaced whole, and the same object as one line of `load.jsonl` each minute. The executor reads
`at` (ISO time, UTC), `cpu_busy` (percent of all cores), `mem_used_gb`, `pressure` (1, 2 or 4), `load1`, `runnable`,
`cpu_sys`, `disk_xfrs` and `disk_recent`; the page reads `disk_free_gb` too, the free space on the home folder's disk. An absent figure is null.

`cpu_busy` and `cpu_sys` (the kernel's share) are the means since the reading before, from the kernel's running tick
counters, so no program is started for them; nice time counts as busy. The first reading after a start, and
`load_reader.py once`, take one second of their own. `disk_xfrs` is one second's.

A reading older than 180 s is none, and queued jobs then wait with the reason `no host sample`, except a running job's children: a Mac whose load reader does not run starts no
session's job.

The installer keeps three processes: `job_executor.py executor`, `load_reader.py run` and `web.py`. The page is a process
of its own, so it can say that the executor stopped.

## Page and data

`web.py` serves the page and its data at `http://127.0.0.1:8791`, to this Mac only and without a login. `data.py` builds
each answer from a read-only `Store`. Every address answers JSON of the shape of its sample, and the samples are the test
data of the page and the icon. `web.py --sample [paused|low-disk|stopped|empty]` serves the samples themselves on another
`--port`, to look at the page without an executor.

| Address | Sample | For |
| --- | --- | --- |
| `GET /api/state` | [`state.json`](sample/state.json); also [`state-paused.json`](sample/state-paused.json), [`state-low-disk.json`](sample/state-low-disk.json), [`state-stopped.json`](sample/state-stopped.json), [`state-empty.json`](sample/state-empty.json) | Now tab, icon |
| `GET /api/load` | [`load.json`](sample/load.json) | the 24-hour graph |
| `GET /api/jobs/<id>` | [`job.json`](sample/job.json) | an open job |
| `GET /api/jobs/<id>/log?from=<byte>` | `{"text", "next", "ended"}`: at most 256 KB, and the byte to ask for next; `ended` when no more comes | its log; a negative `from` counts from the end |
| `GET /api/types` | [`types.json`](sample/types.json) | Job types tab |
| `GET /api/disk` | [`disk.json`](sample/disk.json) | Disk tab |
| `GET /api/settings` | [`settings.json`](sample/settings.json) | Settings tab |
| `POST /api/pause` | `{"paused": true}` | |
| `POST /api/jobs/<id>/cancel`, `/free` | `{}` | |
| `POST /api/jobs/<id>/raise`, `/lower` | `{}` | puts a waiting job first in its place, or back; as `raise N` and `lower N` do. A running job's mark counts for its waiting children |
| `POST /api/settings` | `{"capacity": {"cpu_target_pct": 70}}` or `{"devices": {"simulator": {"count": 2}}}` | |

- A sample's wait reason and kind are examples; an answer gives the executor's own. A running job's use is null.
- Times are epoch seconds, durations seconds, sizes bytes, except names ending `_gb`. An unknown figure is null.
- A write answers `{"ok": true}`, or status 400 with `{"error": "<words to show>"}`. It is taken only from this Mac, from the
  page's own address or a caller that sends no `Origin`, as `application/json`. An unknown address or job is 404, a read under
  another host name 403, a read that fails 500, each with `error`.
- `state.executor.state` is `running`, `paused` or `stopped`. Low disk is a guard, not a state: it is `guards.low_disk.active`.
- A job of the lists has its `class`, its `parent`, the job that started it, and `raised`, `{"by", "at"}` where it goes first. `cores` and `memory_gb`
  each have what it declares, what admission plans for it and what it used, its devices included: the mean cores and the peak memory.
- `detail` says why a job that did not pass ended: what the executor noted, who cancelled it, or the exit code and the last line of its log.
- `load.core_wait` is the work that wants a core over the cores there are, as admission reads it: `source` is `busy`, `runnable` or `disk`, and
  `level` is `warning` from 3 or `problem` from 6 once it has lasted 2 minutes, else null. `load.memory_pressure` is macOS's own level, 1, 2 or 4.
- `devices` has each device kind with its `count`, how many are `held` and the running jobs that hold them.
- A job's `events` are what happened to it, oldest first, without the two kinds that hold figures for programs.
- `types` has the type with the most CPU time in the last 24 hours first; `last_day` is those hours, a figure no run measured null.
- `recent` is the last 50 jobs that ended within 7 days, the cancelled ones too. A queued job whose wait holds back no one
  (another job, a named resource, no reading) has `wait.place` null and comes last. A job and the settings have `at`, the time of the answer.
- In `admission.days`, by local day of the start, `busy_seconds` is the time at least one job ran, and `wait_seconds` what the
  day's jobs waited in all. `last_runs` is newest first.

The page's parts are elements that work alone on an empty page: load `/page/parts.js` as a module and place them. Each takes
the address of its data in `src` and reads nothing else; its writes go to the addresses beside it. Parts with one `src` share
one reading. A part takes the page's `color-scheme`, and its colors are custom properties a page may set on it (`page/base.js`).

| Element | Data | Tab |
| --- | --- | --- |
| `executor-status` | state | above the tabs |
| `executor-load` | state (`load`, `devices`, `guards`): the three meters, what is short, the devices; load: the 24-hour graph | above the tabs, Now |
| `executor-running`, `executor-queue`, `executor-recent` | state (`running`, `queued`, `recent`) | Now |
| `executor-job` | job | in an open row |
| `executor-types` | types | Job types |
| `executor-disk` | disk | Disk |
| `executor-capacity`, `executor-guards`, `executor-admission`, `executor-schedule` | settings | Settings |

## Icon

A menu-bar app, `icon/main.swift`, that reads `GET /api/state` every 5 s and keeps nothing of its own: the pause is the
executor's. `FACCI_EXECUTOR_URL` names another address than `http://127.0.0.1:8791`.

Its title is the first that holds: "Off" (no answer, an answer that is not this data, or `stopped`), "Paused", "Low disk",
else the running and waiting counts, as `▶ 2  ⧗ 2`. Its menu shows the machine's CPU, memory and disk and up to 5 running
and 5 waiting jobs, or why it is off, and two buttons: "Pause new jobs" or "Resume new jobs" (`POST /api/pause`; disabled
while off) and "Open page".

The installer:

- builds with `icon/build.sh <folder>`, which needs `swiftc` and writes `<folder>/ExecutorIcon.app`;
- starts `ExecutorIcon.app/Contents/MacOS/ExecutorIcon` at login by a launch agent of the user's, with `RunAtLoad` and
  `LimitLoadToSessionType` `Aqua`, setting `FACCI_EXECUTOR_URL` only when the page has another address;
- restarts it after a new build, and on uninstall removes the agent and the app;
- can leave it out: no build and no agent. A Mac without `swiftc`, or a failed build, is one warning line, and the install
  goes on without the icon.

On a full menu bar macOS keeps a new item behind `«`; ⌘-drag moves it.

`python3 executor/icon/test_icon.py` builds it and reads each case from a local server of the samples, showing nothing.

## Tests

`python3 executor/tests/run.py` runs all but the icon's in scratch folders; `run.py test_folders` runs one module. They need Python 3.14 or later.
