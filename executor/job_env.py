"""The names of the job environment and of the job artifact files the executor keeps, defined once, and the
variables a session's job stores. Stdlib only, Python 3.9 import-safe."""
from __future__ import annotations

import os

from facci_util import site_setting

# The job's identity: the executor sets them for the job's process, and a command reads them back to find its own job, store and artifact folder.
FACCI_JOB_ID = "FACCI_JOB_ID"  # the job's number
FACCI_JOB_ARTIFACTS = "FACCI_JOB_ARTIFACTS"  # the job's artifact folder
FACCI_JOB_CORES = "FACCI_JOB_CORES"  # the cores the job holds, `%g`
FACCI_JOB_ATTEMPT = "FACCI_JOB_ATTEMPT"  # the attempt number, 1 for the first
FACCI_JOB_STORE = "FACCI_JOB_STORE"  # the job store folder
FACCI_JOB_TICKET = "FACCI_JOB_TICKET"  # the ticket (owner/repo#N) a build works for
FACCI_ROOT = "FACCI_ROOT"  # the folder that holds the run slots' temporary folders (default ~/.facci)

# What a caller sets for `heavy_slots.py run`, and the test runs' own.
FACCI_JOBS = "FACCI_JOBS"  # the test runner's worker count
FACCI_LEASE_AT_LIMIT = "FACCI_LEASE_AT_LIMIT"  # `cancel`: a build still queued when its wait ran out is cancelled
FACCI_SERVICE_RUN = "FACCI_SERVICE_RUN"  # `1`: the run goes ahead of the sessions' runs (start_order.place)
FACCI_HELPER_RUN = "FACCI_HELPER_RUN"  # set for a test run: it never opens the default job store for writing

FACCI_JOB_DEVICES = "FACCI_JOB_DEVICES"  # the devices a job holds
# A device provider reads these here; the executor sets none of them
FACCI_DEVICE_JOB = "FACCI_DEVICE_JOB"
FACCI_JOB_CACHE = "FACCI_JOB_CACHE"
RECEIPT_FILE = "receipt.json"

# Job artifact file names, in a job's artifacts folder
RESULT_FILE = "result.json"  # a job's result, in its artifacts folder
RECEIPTS_FILE = "receipts.json"  # a job's list of the files later jobs read
STEPS_FILE = "steps.json"  # a job's step outcomes
OUTCOMES_FILE = "outcomes.json"  # a hand run's step outcomes
FAILED_EVIDENCE_FILE = "failed-evidence.json"  # a job's red cases

# --- the environment a session's job stores ---------------------------------------------------------

# The job store keeps a job's environment, values included, until the job ends, and the executor runs the job with the
# stored environment alone. A job a session submits therefore stores only the variables named here, the ones this
# installation's site file lists in `session_env` (docs/spec.md, Site file) and a caller's `extra` names, never the
# session's whole environment. A name that can hold a credential (*_TOKEN, *_KEY, *_SECRET, SSH_AUTH_SOCK) is never added;
# a command that needs one reads it from a file or a keyring itself.
SESSION_ENV = frozenset((
    "HOME", "PATH", "USER", "LOGNAME", "SHELL",  # every tool; git and Gradle find the user's files by them
    "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TERM",  # temp folder, locale and terminal of build tools and test runners
    "JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT", "ANDROID_AVD_HOME", "ANDROID_USER_HOME",
    "ANDROID_EMULATOR_HOME",  # the JDK and the Android SDK, AVDs
    "DEVELOPER_DIR", "SDKROOT", "CPATH", "LIBRARY_PATH", "MANPATH",  # which Xcode, and the paths its command shims set
    "PYTHONPATH", "GRADLE_USER_HOME",
    "HEAVY_LEASE_HELD", FACCI_JOBS, FACCI_JOB_STORE, FACCI_JOB_TICKET, FACCI_ROOT,  # the executor's own
))


def listed_env():
    """The names this installation adds to SESSION_ENV: `session_env` of its site file."""
    return tuple(site_setting("session_env", []))


def secret_env():
    """The variables that hold a secret a build needs: `secret_env` of the site file. `heavy_slots.py run` runs a build whose
    environment holds one in place, outside the job queue, so the store never keeps it."""
    return tuple(site_setting("secret_env", []))


def session_env(environ=None, extra=()):
    """`environ` (default this process's) cut to SESSION_ENV's, the site file's and the `extra` names: what a job a session
    submits stores, so no secret of the session's environment reaches the job store."""
    names = SESSION_ENV.union(listed_env(), extra)
    return {name: value for name, value in (os.environ if environ is None else environ).items() if name in names}


def account_env():
    """{USER, LOGNAME} of the account this process runs as, read from the password database: a job a launchd agent or
    the schedule starts has neither in its environment, and xcodegen and git stop with "Couldn't find current
    username" without them."""
    import pwd
    name = pwd.getpwuid(os.getuid()).pw_name
    return {"USER": name, "LOGNAME": name}
