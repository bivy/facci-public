# The executor

The executor runs heavy commands on your Mac as jobs, each when the machine has room for it.

Several coding agents on one Mac each start tests and builds without knowing of the others. Together they fill the
processor and the memory, and everything gets slow. With the executor each of them puts one line in front of its command. The
command waits in one queue, starts when enough cores and memory are free, and gives back its output and exit code as before.
You can use it from a terminal or a script in the same way.

It learns what each kind of job needs, gives each job its own temporary and output folder, and shows it all on a page on your Mac.

[What it needs](#what-it-needs) · [Install](#install) · [First job](#your-first-job) · [Waiting](#when-a-job-waits) ·
[Folders](#say-which-folders-a-job-uses) · [Page and icon](#the-page-and-the-icon) · [Settings](#settings) ·
[Coding agents](#coding-agents) · [Update](#update) · [Uninstall](#uninstall) · [More](#more)

## What it needs

- A Mac. Linux is not supported yet.
- Python 3.9 or later. Apple's Command Line Tools have it, and the Swift compiler that builds the menu-bar icon. If
  `python3 --version` prints no version, run `xcode-select --install`.
- More than 25 GB of free disk. Below that, new jobs wait until 35 GB are free.

It needs no password, no account and no other package.

## Install

Move the folder you downloaded, the one that holds this file, out of `Downloads`, `Desktop` and `Documents`, for example to your home
folder: macOS guards these three, and may refuse a job that runs there in the background. Open Terminal in it and run:

```sh
./install.sh
```

After some seconds the last line says where the executor runs and the address of its page. The menu bar shows `▶ 0  ⧗ 0`: jobs
that run, and jobs that wait. macOS may tell you that a background item was added.

The executor lives in `~/.facci/runner/executor`. If your home folder has a folder `actions-runner`, it lives in
`~/actions-runner/executor` instead: the last line of the install says which. Use that path in the commands below.

[docs/install.md](docs/install.md) has the options, such as another port or no icon, and what is set up.

## Your first job

Give the long command a short name for this Terminal window:

```sh
job=~/.facci/runner/executor/code/heavy_slots.py
```

Then run any command as a job. Everything after `--` is the command:

```sh
python3 $job run --type script --cores 1 --mem 1 -- sleep 5
```

You see:

```text
executor: job 1 queued: script; 1 cores, 1 GB declared
executor: job 1 started after 1 s
executor: job 1 passed in 5 s; exit 0
```

- The lines that start with `executor:` go to stderr. The command's own output goes to stdout.
- `run` ends with the exit code of the command, so a script can use it like the command itself.
- Ctrl-C cancels the job.
- `--type` says what kind of work it is, such as `python-tests` or `web-tests`. Use the same word for the same work: after 5
  runs that passed the executor plans that type with the cores and memory it really used. Until then it goes by `--cores` and `--mem`,
  or by 4 cores and 6 GB.
- To run a pipeline or two commands, put them in a shell: `-- bash -c 'make && make test'`.

A job gets only the basic variables of your shell, such as `PATH` and `HOME`, and no input. Give it another one with
`-- env NAME=value command`, or name it once for all jobs in the [site file](docs/spec.md#site-file). Do not pass a password either way: a job's
command is shown on the page, and its variables are stored until it ends.

Keep the projects you run jobs in outside `Downloads`, `Desktop` and `Documents` too.

## When a job waits

A job that does not fit yet says why, and says it again each minute. After 100 s `run` stops waiting and ends with **exit code
75**. Nothing failed: the job keeps its place in the queue, and the last line has the command that waits again. If nobody waits for it for 15 minutes, it is cancelled.

To see it, pause the executor, so that no new job starts, and wait only 5 s:

```sh
python3 ~/.facci/runner/executor/code/job_executor.py pause
python3 $job run --max-wait 5 --type script --cores 1 --mem 1 -- echo hello
```

You see:

```text
executor: job 2 queued: script; 1 cores, 1 GB declared
executor: job 2 waits, 1st in the queue: new jobs are paused (by you)
executor: job 2 still waits after 5 s and keeps its place; nothing failed (exit 75). With no waiter for 15 min it is cancelled
executor: wait again with: python3 /Users/<you>/.facci/runner/executor/code/heavy_slots.py attach 2
```

Instead of `<you>` it says your account name. Let jobs start again, and wait for this one:

```sh
python3 ~/.facci/runner/executor/code/job_executor.py resume
python3 $job attach 2
```

It prints `hello` and ends with the job's exit code. Use the number of your own job if it is not 2.

## Say which folders a job uses

Each job gets these without asking:

| Folder | The job finds it in | It goes |
| --- | --- | --- |
| temporary | `TMPDIR` | when the job ends |
| output | `FACCI_JOB_OUTPUT` | a day later, or as `--keep-output` says: `0`, `12h`, `3d` or `always` |

Gradle, Xcode, Python and npm also get shared caches or a build folder by themselves; Swift and pnpm keep their own
([declarations.json](declarations.json)). For anything else you say it, with options for one job or in a file for a project.

A job may write anywhere. When it writes outside its folders, it does not fail: the last lines name the place, so
that you know what fills your disk. Xcode, Swift, Gradle, Chromium and Codex jobs are not watched, so their other places are not named.

### With options

| Option | Says |
| --- | --- |
| `--output PATH` | the job writes its result there. The executor never deletes it |
| `--writes PATH` | another place the job writes, so it is not reported. Repeat it for more |
| `--cache NAME` | a shared cache, kept between jobs: the folder `$FACCI_JOB_CACHES/NAME` |

### With a file: the example

[examples/fractal](examples/fractal) is a small project that draws a picture. Its [.executor.json](examples/fractal/.executor.json) says that `render.py` keeps
a cache:

```json
{
 "render": {
  "tools": ["render.py"],
  "env": {"RENDER_CACHE": "{cache:render}"}
 }
}
```

- `render` is a name of your choice.
- `tools` are the commands it is for.
- `env` are variables to set for them. `{cache:render}` becomes the path of a shared cache named `render`.

Copy the project to your home folder and run it, from the folder you downloaded:

```sh
cp -R examples/fractal ~/fractal
cd ~/fractal
python3 $job run --type render --cores 2 --mem 1 -- ./render.py
```

You see `computing 600 rows with 2 workers`, and after some seconds:

```text
wrote /Users/<you>/.facci/runner/executor/out/3/fractal.png
executor: job 3 passed in 10 s; exit 0
executor: output: /Users/<you>/.facci/runner/executor/out/3, 0 MB, until Jan 1 18:20
```

With Apple's Python a last line may say `also wrote outside its folders: ~/Library/Caches/com.apple.python`: that is Python's own cache.

Open the picture with `open` and the path that your job printed. Run the job again: it takes its
rows from the cache and is done at once.

Put a `.executor.json` of your own at the top of your git repository. In a folder that is in no repository, it is read from the
folder you run the job in. The other keys, such as one build at a time, are in [docs/spec.md](docs/spec.md#folders).

### See and free what jobs hold

```sh
python3 ~/.facci/runner/executor/code/job_executor.py holds
python3 ~/.facci/runner/executor/code/job_executor.py free 3
```

`holds` lists the folders the executor made, largest first. `free 3` deletes the temporary and output folders of job 3 now.

Caches and build folders stay until you delete them. This lists those that no job used for 7 days; with `--apply` at the end it deletes them:

```sh
python3 ~/.facci/runner/executor/code/clean_folders.py
```

## The page and the icon

Open <http://127.0.0.1:8791>. Only this Mac can open it. It has no login: every account and program on this Mac can read the jobs' commands
and logs there, and can pause, cancel and change settings.

![The page: the load of the Mac, the running jobs, the queue and the jobs that ended](docs/sample-page.png)

- **Now**: the load, what runs, what waits and why, and what ended. Click a job for its log, its folders and a button to cancel it
  or to free its files.
- **Job types**: the usual time, memory and cores of each type.
- **Disk**: what the executor holds, and where jobs wrote outside their folders.
- **Settings**: the limits.

The menu-bar icon shows the same counts, or `Paused`, `Low disk` or `Off`. Its menu opens the page and pauses new jobs. On a full menu bar
macOS may hide it; hold ⌘ and drag it to another place.

To look at the page with sample data, run this in the folder you downloaded and open <http://127.0.0.1:8792>. Ctrl-C ends it.

```sh
python3 web.py --sample --port 8792
```

## Settings

The installer picks limits that fit your Mac. New jobs start while the processor is under 80% and the memory under about 77%. Nothing starts
above about 80% of the memory. Change them on the page, in **Settings**; they count at once, and an update keeps them.

Lower the CPU target if the Mac feels slow while jobs run. Raise it if jobs wait while the Mac is idle.

## Coding agents

An agent uses the executor when its instructions say so. Give it two texts: a short rule it always reads, and a skill with the
details that it loads when needed.

**The rule.** Add it to the instructions your agent reads in every project: `~/.claude/CLAUDE.md` for Claude Code,
`~/.codex/AGENTS.md` for Codex.

```markdown
## Heavy commands

Where `~/.facci/runner/executor/code` exists, tests, type checks, builds, evaluations, container builds, simulators and
emulators run as executor jobs, so they wait for room. Run one directly only when you expect it to end within 30 s; if
unsure, use the executor. For the command, load the `run-heavy-work` skill.
```

**The skill.** It is [docs/run-heavy-work/SKILL.md](docs/run-heavy-work/SKILL.md). Copy its folder to where your agent looks for skills, from the folder
you downloaded.

For Claude Code:

```sh
mkdir -p ~/.claude/skills
cp -R docs/run-heavy-work ~/.claude/skills/
```

For Codex:

```sh
mkdir -p ~/.agents/skills
cp -R docs/run-heavy-work ~/.agents/skills/
```

If your executor lives in `~/actions-runner/executor`, change the path in both texts.

Then ask an agent, in any project, to run the tests. Its job shows on the page with the agent's name.

## Update

Download the newer version and run its `./install.sh`. Jobs that run go on, jobs that wait keep their place, and your settings stay.

`./install.sh status` says what is installed and whether it runs.

## Uninstall

From the folder you downloaded:

```sh
./install.sh uninstall
```

It refuses while a job runs or waits. It removes the services, the icon, the code, the caches and the build folders. Your projects stay as they are. The job
history, the settings and the results stay too; the last line says where. To delete them:

```sh
rm -r ~/.facci/runner/executor
```

Take the rule out of your agent's instructions and delete the copied `run-heavy-work` folder. The agent then runs its commands directly
again.

## More

- [docs/install.md](docs/install.md): the installer's commands and options.
- [docs/spec.md](docs/spec.md): how the executor decides, all its fields and options, and the JSON behind the page.
- `python3 $job run --help`: every option of a job.
