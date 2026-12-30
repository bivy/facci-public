# How I got my coding agents to share one Mac

On the night of 7 November 2026 my Mac Mini was inside the limit I had set for it: four units of heavy work at once. In four minutes its load average went from 75 to 542. The extra load came from builds that coding agents had started on their own, which the limit could not see. About four hours later the Mac crashed, with a kernel panic in macOS's window server. I never proved the cause. I only know what came before it.

If you run several coding agents on one Mac, each can start tests, type checks, builds and simulators without knowing what the others are running. Together they overload the machine, and an overloaded machine finishes less work. On my Mac Mini in October 2026, two builds running together each took 2.4 times as long as one build alone. Running them one after the other would have finished both sooner.

Now every build and test in my software factory goes through one queue on that Mac. Getting the agents I work with on my laptop to use it has been harder. Here is how an agent submits a command:

```sh
python3 ~/.facci/runner/executor/code/heavy_slots.py run --type python-tests -- pytest
```

The job waits until the Mac has room, runs, streams its log and returns the command's exit code. One code is the queue's own: 75 means "still queued, wait again", so a script must not take it for a failed test.

```mermaid
flowchart LR
  A[Agent or script] -->|one command| Q[Queue]
  Q --> R{Room for what this kind<br/>of job usually needs?}
  M[CPU and memory of the<br/>whole Mac, every 15 s] --> R
  R -- no, with the reason --> Q
  R -- yes --> J[Job, in its own folders]
  J -->|log and exit code| A
  J -->|CPU and memory used| L[(Past runs)]
  L --> R
```

This is the executor. I took it out of that factory, facci, in which AI agents build, review and merge the tickets of a mobile product (Android, iOS and a backend). There it has run every build, test and device run since mid-November 2026, about 24,000 jobs in its first two weeks. It is the first part of facci to be open sourced, and the rest will follow.

The factory began on GitHub Actions and moved to one Mac Mini (M4 Pro, 14 cores, 64 GB) when the hosted minutes ran out. From its early runs I estimated that its jobs would cost $4,000 to $6,000 a month on GitHub. A later sum gives about $6,300: 170 CPU-hours of jobs a day in late November 2026, on the 3-core macOS runner at $0.062 a minute.

## Measure the machine, not the jobs

On the Mac Mini the factory's checks ran on self-hosted GitHub Actions runners: 2 on 19 October 2026, 13 in the end. A runner knows nothing about the machine, so the next day I added a limit: 3 units of heavy work at once, a build counting one and a run on devices two. I raised it to 4, then to 5, and took the 5 back the same day, because it allowed a mix of jobs that needed 70.5 GB on a 64 GB machine. Two days later came the night above. No number fits every mix of jobs, and the limit saw only the work that asked it. On 14 November 2026 the executor replaced the 13 runners and the limit.

It reads the whole Mac every 15 seconds, including everything it did not start. A job starts when these fit:

- **CPU:** the cores busy now, plus the cores this job needs, stay under 80% of all cores.
- **Memory:** the memory used now, plus what this job needs, stays under a line. There are two: about 77% of the memory for a new job, and about 80% for a job that a running job started, so that work already begun can finish.
- **Devices:** anything that exists in a fixed number, such as an emulator, a simulator or a test phone, has its own count.

Jobs that started seconds ago do not show in the reading yet, so the executor adds their needs itself. Without that, one quiet moment starts the whole queue.

I left the load average out. On 13 November 2026 a booting simulator pushed it to 146.7 while only 56% of the cores were busy.

At first, jobs started strictly in order, so that a stream of small jobs could not keep a large one waiting. Then I looked at the last check of a pull request, which runs for about 25 seconds. In the 24 hours to 25 November 2026, 28 of these checks waited 16.4 hours in all and used 0.1 CPU-hours. Today a job that needs one core or less may pass a job that waits for CPU. A large job still holds back the rest, and when nothing is running the first job starts whatever its size.

## What a job needs

Nobody, agent or human, knows how much memory a test run takes, so the caller gives only a type, such as `python-tests`. The executor records the CPU and the peak memory of each run, and plans the next one from the last 20 runs of that type in that project that passed: the 90th percentile, never above the second-largest run, so that one spike never decides. Until there are five such runs it uses the type's figures from all projects, and before that what the caller declares, or 4 cores and 6 GB.

Failed runs do not count. A build that fails in five seconds uses almost nothing, and a few of those would teach the queue that builds are free. The first version of this code learned from them too.

I also run the executor on my MacBook Air (10 cores, 32 GB), the laptop I work on beside the agents. On 30 December 2026 I replayed its job history: 581 runs that passed and were measured.

| Sum over the 581 runs | Declared by the caller | Planned from past runs | Really used |
| --- | --- | --- | --- |
| Memory | 982 GB | 713 GB | 374 GB |
| Cores | 1,075 | 1,490 | 855 |

Planned memory moved closer to real use. Planned cores moved further from it than what the callers declared. Part of that is on purpose: each job is planned at its 90th percentile, so the plans add up to more than was used. Too low a plan overloads the Mac, and too high a plan leaves part of it idle. These sums cannot show how often a single plan was too low, and I have not measured that yet.

## Waiting

To an agent, a command that waits in silence looks the same as one that hangs. Agents also have time limits: by default Claude Code gives a shell command two minutes, and ten at most. A queue can easily take longer, so the executor answers before the limit:

```text
executor: job 816 queued: iphone-build, key debug; 6 cores, 12 GB declared; usually 7 min
executor: job 816 waits, 1st in the queue: needs 8 GB, 5 GB is free
executor: job 816 still waits after 100 s and keeps its place; nothing failed (exit 75). With no waiter for 15 min it is cancelled
executor: wait again with: python3 ~/.facci/runner/executor/code/heavy_slots.py attach 816
```

After 100 seconds the command returns and the job keeps its place. The job of an agent that gave up is cancelled after 15 minutes, so it leaves nothing behind.

A local page and a menu-bar icon show me the same: what runs, what waits and why. Both can pause new jobs, for when I want the Mac to myself.

![The executor's page: CPU, memory and disk at the top, then the running, waiting and finished jobs](images/executor-page-sample.png)

*The executor's page, with sample data. The Android build declares 12 GB and is planned at 6.1 GB from its past runs.*

## Folders and disk

Agents usually work in separate copies of a project, so that they do not overwrite each other. Xcode makes a new build folder for each copy and keeps it after the copy is deleted. On 30 December 2026 Xcode's build folder on the Air held 119 GB. Of the 159 folders of one project, 132 belonged to copies that no longer existed. Nothing gives that disk back when a job ends.

The executor gives each job its folders and tells Gradle, Xcode, Python and npm to use them:

| Folder | Deleted |
| --- | --- |
| Temporary files | when the job ends |
| Output | a day later, or when the caller says |
| Build folder, one per project copy | never by the job; a cleanup can remove it once it is unused |
| Shared caches | the same |

Because build folders and caches stay, a repeat build reuses them. On the Air on 30 December 2026, one repeat Android build with nothing changed took 0.7 seconds instead of 301, and one iPhone simulator build 16 instead of 208. That is the tools' own caching; the executor only keeps Xcode's build folder and the shared caches in a place I can find.

A job may still write anywhere. When it writes outside its folders, the last lines of its output name the place, though not yet for some kinds of job, Xcode and Gradle builds among them. Below 25 GB of free disk, new jobs wait until there are 35 GB again.

## Getting the agents to use it

In the factory, scripts start the checks, and wrappers that the factory installs send its agents' builds through the queue. Agents that work beside me in a terminal are harder.

On the Air, in the 3 days to 30 December 2026, 76 of 338 heavy commands ran as jobs: 22%. I counted them from the agents' own session logs, by program name, taking the commands that ran longer than 30 seconds. Over the whole week to that day, what ran directly was mostly `npx vitest` and `npx tsc`, about 100 times each.

In that week the Air was overloaded for 34.5 of the 148.9 hours I have readings for. "Overloaded" is my own line: at least 8 of the 10 cores busy, or macOS reporting memory pressure, which was the case in most of those hours. For 26 of those hours the queue had nothing running. I could see when the Air was overloaded, but I could not tell how much of that time I could have saved by putting more commands through the queue.

So I added a rule to the instructions file that every agent on the machine reads. This is the form the executor's guide gives:

```md
## Heavy commands
Where `~/.facci/runner/executor/code` exists, tests, type checks, builds, evaluations, container builds, simulators and
emulators run as executor jobs, so they wait for room. Run one directly only when you expect it to end within 30 s; if
unsure, use the executor. For the command, load the `run-heavy-work` skill.
```

An agent can ignore a rule. Claude Code's own documentation calls such files context, not enforced configuration. Claude Code and Codex can both rewrite a command before it runs, through a hook, and that is my next step if the rule is not enough. My target is 80%, and I will add the reading here when I have it.

## What it does not fix

The queue does not make the Mac bigger. In the factory, over the 7 days to 5 December 2026, 225 pull requests were merged, and 42% of the time from an agent taking a ticket to its merge was spent waiting for the machine.

A job can use more than was planned, and macOS has no simple way to cap a process's CPU. A job is also not your shell: it gets no exported tokens and no SSH agent, so a command that needs them runs directly.

## Other tools

From their own pages, 30 December 2026:

| Tool | How it decides |
| --- | --- |
| [pueue](https://github.com/Nukesor/pueue) | You set how many tasks run at once, per group. Mature, on macOS, Linux and Windows |
| [qex](https://github.com/stephenc/qex) | Each job claims cores and memory from a budget, and free memory is checked before a start. Learns claims from earlier runs. macOS and Linux |
| [CPUPlumber](https://github.com/Wh-tjsxi/CPUPlumber) | Waits for measured idle CPU and free memory, and learns from earlier runs. macOS and Linux; calls itself young |
| [arbiter](https://github.com/reybahl/arbiter) | A shared build queue for coding agents on Apple silicon. Reads CPU and memory pressure, and learns from earlier runs |

If a fixed number of tasks is enough for you, start with pueue. If you want admission by measurement, look at the other three before you write your own. I wrote mine because I also wanted the folders, the disk and the page in one place.

## Try it

The executor is in this repository, in `executor/`. It needs a Mac, Python 3.9 or later and no password. Clone or download this repository into your home folder, not into `Downloads`, `Desktop` or `Documents`, which macOS guards. Then, in Terminal, from the repository's folder:

```sh
cd executor
./install.sh
```

`install.sh` puts the command at the path used above; its last line says where. To see a job wait, pause the executor and start a job that waits only 5 seconds:

```sh
job=~/.facci/runner/executor/code/heavy_slots.py
python3 ~/.facci/runner/executor/code/job_executor.py pause
python3 $job run --max-wait 5 --type script --cores 1 --mem 1 -- echo hello
```

The job says why it waits. After 5 seconds the command ends with exit code 75 and prints how to wait again. Let jobs start, and wait for yours. Replace `1` with your job's number:

```sh
python3 ~/.facci/runner/executor/code/job_executor.py resume
python3 $job attach 1
```

It prints `hello`. [Its guide](../../executor/README.md) has the rest, with the rule and the skill for your agents.
