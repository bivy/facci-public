---
name: run-heavy-work
description: Run heavy commands as executor jobs. Use before a test, type check, build, evaluation, container build, simulator or emulator that may take over 30 s, and when one exits 75.
---

# Run heavy work

On a Mac with the executor (`~/.facci/runner/executor/code` exists), run from the command's own folder:

```sh
python3 ~/.facci/runner/executor/code/heavy_slots.py run --type <type> --session "<what this session is about>" -- <command>
```

`<type>` is the kind of work: `python-tests`, `web-tests`, `swift-tests`, `android-build`, `iphone-build`,
`container-build`, `evaluation`, `simulator`, `emulator`, `script`, or a word of your own. Jobs of one type and project
learn their needs together, so use the same word each time. When runs of one type differ much in size, name the
size too: `--resource-key full`, `--resource-key one-file`.

It prints `job N queued` on stderr, streams the command's output and exits with the command's exit code.
Put a pipeline or `&&` inside the job: `-- bash -o pipefail -c '<commands>'`.
Leave `run` itself unpiped: a pipe hides its exit code.

Stopping `run` cancels the job. Start `run` and `attach` in your tool's background mode or with its longest
timeout: waiting for room counts too.

A job declares 4 cores and 6 GB until 5 runs are measured. For a small command, such as one test file, add
`--cores 1 --mem 2`: it waits less.

**Exit 75** means still queued. Run the `attach N` command it printed, again after each 75, until another code.
A queued job nobody waits for is cancelled after 15 minutes. A second `run` would queue a second job.

A script that calls `run` itself can run inside your job: its command runs there and queues no second job.

## What a job cannot reach

- Exported variables: a job keeps only basic shell, Android, Xcode and Python settings, with no tokens and no SSH agent. Pass a
  non-secret one as `-- env NAME=value <command>`. A command that needs an exported secret or the SSH agent runs directly.
- Input: stdin is empty.
- Lasting temporary files: `$TMPDIR` is deleted when the job ends. A result goes in the project or in `$FACCI_JOB_OUTPUT`, which is
  kept for a day; the last lines name that folder.

After a line `also wrote outside its folders`, tell the user which places it names.

In a sandbox of your own (Codex has one), run the command with escalated permissions: without them it warns that it runs
outside a job, and takes no place in the queue.
