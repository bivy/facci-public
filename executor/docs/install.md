# Install the executor

`executor/install.sh` installs the executor for the user who runs it, from the downloaded folder. It needs macOS
and Python 3.9 or later, asks for no password, and writes only below the runner folder (`~/.facci/runner`, or
`~/actions-runner` where that exists) and in `~/Library/LaunchAgents`.

| Command | Does |
| --- | --- |
| `install.sh` or `install.sh install` | installs, or updates what is installed to this folder's version |
| `install.sh status` | the installation, its services and any other executor |
| `install.sh uninstall` | removes the services, the code, the caches and the jobs' work folders; keeps `data/` (jobs, logs, settings) and `out/` (results) and prints where they are |

Each exits 0 when done, or 1 with the reason. After `install`, 0 means that the load reader wrote a reading
and the executor completed a pass.

## Options

An update keeps what an earlier install was given.

| Option | Default | Sets |
| --- | --- | --- |
| `--python PATH` | the `python3` that runs the installer; `EXECUTOR_PYTHON` names another | the Python of the services |
| `--port N` | 8791 | the page's port, on this Mac only |
| `--device-provider FILE` | none | the Python file that names this Mac's device kinds ([Admission](spec.md#admission)) |
| `--no-icon` | the icon is built | no menu-bar icon |
| `--prefix NAME` | `org.facci.executor` | the services' name |

The icon needs Swift's compiler (`xcode-select --install`). Without it the installer prints one warning and goes on.

## What it sets up

- **Services**, which start at login and again when they stop: `<prefix>` (the executor), `<prefix>-load` (the load
  reader) and `<prefix>-page` (the page). `<prefix>-icon` starts at login and stays closed once quit. Their logs are in
  `<runner folder>/executor/logs/`.
- **Limits**, in `data/budget.json`, when there are none: every core with a CPU target of 80%, new jobs up to 76.6% of
  the memory, and nothing over 79.7%. An update never changes them; the page does.
- **Schedule**, in `data/schedule.json`, empty when there is none ([Schedule](spec.md#schedule)).

## Update

Run `install.sh` of the newer version. Running jobs go on: each has loaded its own code. Queued jobs keep their place. The limits, the schedule and
the [site file](spec.md#site-file) stay.

## One executor on a Mac

Two would each start jobs as if the other's did not run. So `install` refuses while another executor's service or lock is there,
and an installation keeps its prefix.

## Callers

A job must go to the executor that runs.

| Caller | Reaches it through |
| --- | --- |
| a command | `<runner folder>/executor/code/heavy_slots.py` or `job_executor.py` there |
| a program that has modules of the same names | `load(name)` of `service_library.py` there: it gives that module, with the program's own modules as before |
| a device provider ([Admission](spec.md#admission)) | loaded inside the executor's process: it takes `job_env` and `facci_util` from here, so a name it imports from them stays |
