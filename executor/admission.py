"""Which queued jobs start now and the one reason each other one waits: `admit` is the one call, `plan` its rules
(docs/spec.md, Admission). A pure decision: its caller reads the store, the host and the devices. Stdlib only, Python 3.9
import-safe."""
from __future__ import annotations

from collections import Counter, namedtuple

import job_devices
from host_budget import (
    CRITICAL_PRESSURE, STOP_LINE_PRIORITIES, cpu_reading, declares_docker, disk_wait, fresh, reading_full, trim_optional,
    unread, vm_note,
)
from job_needs import admitted, need_of, note_passes, passable, sized
from start_order import order_key, past_latest_start, start_order

YOUNG_SECONDS = 15  # a job started this long before the sample, or after it, is not yet in the measurement
READING_STARTS = 2  # one-job rule starts per READING_STARTS_SECONDS while the reading is at or above the CPU target

# start: job ids in start order; waits: {id: (kind, text)}; grants: {id: {device kind: count}} of the jobs that start
# with devices; fallback: {id: now} for each job first found able to start with one device of a fallback kind;
# one_job: the id the one-job rule started, or None; idle: the id the idle rule started, or None.
# counted: {id: (cores, GB)} admission counted for each job it starts, its devices included.
# passed: {id: the blocked job's id} for each start that passed a blocked job (passable).
Plan = namedtuple("Plan", "start waits grants fallback one_job counted idle notes passed",
                  defaults=({}, {}, None, {}, None, {}, {}))  # `notes`: admit's claim note of each start


def order_group(job: dict) -> tuple:
    """The part of order_key before the job's own age: only a job of a later group is held by a job ahead (plan, held_for)."""
    return order_key(job)[:3]


NO_PLACE_KINDS = frozenset({"dependency", "resource", "sample"})  # waits that hold back no one, so hold no place in line
DISK_KIND = "disk"
CLEANUP_ENTRY = "cleanup"  # the schedule entry whose job the hold starts first


def spares(first: dict, job: dict) -> bool:
    """A job on the target line never holds back a stop-line job that is a child (`child`, or a child of a running job), so
    started work finishes behind older new work; a raised one never holds back an unraised stop-line job."""
    if job["priority"] not in STOP_LINE_PRIORITIES or first["priority"] in STOP_LINE_PRIORITIES:
        return False
    return job["priority"] == "child" or job.get("parent") is not None or bool(first.get("raised") and not job.get("raised"))


def held_line(reason, first, own, raised=False):
    """A wait line for a job held for job `first` ahead: the ahead job's reason with its need named as
    that job's, then the held job's own need (`own` is (cores, GB)), so the two needs are told apart."""
    kind, text = reason
    for what, unit, index in (("memory", "GB", 1), ("cpu", "cores", 0)):
        join = next((j for j in (", needs ", "; needs ") if j in text), None)  # the disk wait text joins its need with `; `
        if kind == what and join:
            text = "%s; this job needs %g %s" % (text.replace(join, "%sjob %d needs " % (join[:2], first["id"]), 1), own[index], unit)
    return "%s; held for %sjob %d ahead" % (text, "raised " if raised else "", first["id"])


def is_cleanup(job):
    """The schedule's `cleanup` entry's job."""
    return job["priority"] == "maintenance" and (job.get("meta") or {}).get("schedule") == CLEANUP_ENTRY


def starts_new_work(job, states):
    """Whether the disk hold holds `job`: a new root, whose own start would begin new work. Started work is not held: a
    `maintenance` job, a child (class `child`, or a job with a parent), and a job whose dependency has already begun
    (running or finished)."""
    if job["priority"] in ("maintenance", "child") or job.get("parent") is not None:
        return False
    return not any(states.get(d) not in (None, "queued") for d in job.get("after") or [])


PRESSURED = "critical memory pressure requeued it"  # a wait that carries this: the idle rule started the job twice and pressure queued it again
IDLE_PRESSURE_REQUEUES = 2  # the idle rule starts a job at most this many times after memory pressure queued it again


def holds_place(kind, text):
    """Whether a wait is a place in line: the job waits for the budget, in start order. A wait for a dependency, a named
    resource, a device or a host sample holds back no one, and a later job may start ahead of it; so does a memory wait
    or CPU wait of a job that critical pressure has queued again IDLE_PRESSURE_REQUEUES times (the idle rule no longer starts it)."""
    return kind not in NO_PLACE_KINDS and not (kind in ("memory", "cpu") and PRESSURED in str(text))


def works(job: dict) -> bool:
    """Whether a running job is work the idle rule counts: not one marked `waits_for_jobs` in its meta, which only waits for
    the jobs it submitted."""
    return not (job.get("meta") or {}).get("waits_for_jobs")


def plan(queued, running, host, budget, now, states, pool=None, spent=0, disk=None):
    """Which `queued` jobs start now, and why each other one waits.

    A job starts when the jobs it comes after have succeeded, its named resources and devices are free, and it fits the
    budget: measured busy CPU plus the counted cores of jobs too young to show in the measurement, plus its own
    counted cores, is within the CPU target (`cpu + need <= target`, the form
    of the memory test; its cores count for the jobs behind it once it runs, while it is young); used memory plus young
    jobs' declared memory plus its own stays within its line (the stop line for landing and child, the target
    line for the rest). Above the stop line, or at critical memory pressure, nothing starts. Jobs started in this pass
    count as young. With no fresh sample, or one without its CPU or memory figure (unread), only the stop-line classes
    start, the missing figure counted by needs alone; new work waits for a sample. A job's counted need (need_of) is its type's measured need, its devices included, when `sized` gave
    it one, else its declaration plus its granted devices' declared figures; `counted` in the Plan keeps it for
    each job that starts.

    Devices (job_devices): a job's own needs include each device it is granted, at its kind's declared cores and
    memory. A running job's device is young, and counts by its declared needs, until it is up and YOUNG_SECONDS older
    than the sample; after that the measurement holds it. A running device job is young itself until its command
    starts. A device kind is free up to its cap less the devices the executor's running jobs were granted, and no
    further than `pool` ({kind: free count, or the text of why it cannot be read}) has devices no other run holds. A
    job that wants several devices of a fallback kind and could start with one (every other test passing) starts with
    one once FALLBACK_SECONDS have passed since it first could; until then it waits with the reason it cannot have all.

    A job past its `latest_start` (a scheduled entry) skips the CPU test and the wait for a host sample,
    and uses the stop line: it starts once its dependencies have succeeded, its named resources and devices are free,
    pressure is not critical and its memory stays within the stop line. It keeps its place in the order, raised or not,
    and holds no one back when it waits. A job ahead that waits on CPU alone does not hold it; a job ahead that
    waits on what
    it could take, memory on either line, or a named resource or device it also declares, does.

    Jobs are taken in order_key order (start_order): by place (the disk hold's cleanup, `landing` jobs, sessions' runs last),
    then raised jobs first, then by age; a job's `raised` is its effective mark (Store.resolve). A job that does not fit the budget holds back every job after it in that order; but a raised job on
    the target line never holds back an unraised job of a stop-line class (a child of a running job could be the thing that
    frees its memory): no job starts ahead of an earlier one that waits on the budget, whatever its size. A job waiting
    for a dependency, a named resource, a device or a host sample holds back no one. A job
    counting 1 core or less that fits now passes a job waiting on CPU (passable); `passed` names each. A job
    that declares no cores, no memory and no device starts without the CPU test:
    once its dependencies and named resources allow, it starts with or without a sample and no job ahead
    holds it; with a fresh sample it still waits at the stop line and at the critical pressure step.

    `running` jobs carry `started_at`, and a device job `devices_granted`, `launched_at` and `device_rows` (its device
    records); `states` maps each `after` id to its state. Kinds: cpu, memory, resource, dependency, sample (no fresh
    host sample, or one without a figure).

    The idle rule: with no work running, the first job in order that waits for no
    dependency, named resource, device or host sample starts, whatever its size against its memory line, the stop line
    and the CPU target; the claim event says so. Work is every running job but one that only waits for the jobs it
    submitted (`waits_for_jobs` in its meta). The
    rule does not fire at critical memory pressure. A job it started and pressure queued again can start again once
    the pressure eases, but after IDLE_PRESSURE_REQUEUES such requeues (`pressure_requeues` on the job) the rule no
    longer starts it: it waits alone until it fits, with a reason that ends "critical memory pressure requeued it N times after the idle rule started it; it starts when it fits",
    and holds no place. A running parent that only waits for its queued child is not work, so the child at the head
    starts by this rule. Once the job runs, the jobs after it start beside it in order, each when it fits.

    The one-job rule: in a pass where no running job declares cores or memory, or holds a granted device, the
    first job in order that only the CPU test holds starts anyway, whatever the reading and its own need (no job waits for
    ever on CPU alone); every other test still holds it. While the reading is at or above the CPU target, the rule starts no
    job once `spent`, the jobs it started in the last READING_STARTS_SECONDS, reaches READING_STARTS.

    `disk`, the reason text while the disk hold lasts (Executor.disk_hold), holds each new root (starts_new_work) with a
    `disk` wait that holds no place, so neither the idle rule nor the one-job rule starts one; started work (children,
    maintenance) is admitted as usual. The queued `cleanup` job takes place 0, ahead of every
    other job, and starts as a late job does: without the CPU test, on the stop line."""
    is_fresh, no_reading = fresh(host, now), unread(host, now)
    if disk is not None:
        queued = [dict(j, disk_first=True) if is_cleanup(j) else j for j in queued]
    target = budget.cpu_target
    kinds = budget.devices
    pool = pool or {}

    def young(job, measured):
        if measured is None or job.get("started_at") is None:
            return True
        if job.get("devices_granted") and not job.get("launched_at"):
            return True  # its command waits for its devices, so the measurement cannot show it yet
        return (job.get("launched_at") or job["started_at"]) > host.at - YOUNG_SECONDS

    def device_young(row, measured):
        return measured is None or row.get("up_at") is None or row["up_at"] > host.at - YOUNG_SECONDS

    cpu_measured, cpu_source = cpu_reading(host, budget, now)  # busy cores, or on a busy host the runnable threads
    mem_measured = host.mem_used_gb if is_fresh and host.mem_used_gb is not None else None
    full = reading_full(host, budget, now)  # the reading itself is at the target
    lone = not any(j["cores"] or j["mem_gb"] or j.get("devices_granted") for j in running)  # the one-job rule may start one
    parents = {j.get("parent") for j in queued if j.get("parent") is not None}  # a parent that waits for its queued child
    idle = not any(works(j) and j["id"] not in parents for j in running)  # the idle rule may start one
    cpu, mem_used = cpu_measured or 0, mem_measured or 0
    reserved = budget.docker_vm_gb if any(declares_docker(j) for j in running) else 0  # the Docker VM, held once
    mem = mem_used + reserved
    for job in running:  # a job with a measured need counts it, its devices included, while it is young
        own = need_of(job, job.get("devices_granted") or {}, kinds) if job.get("need") is not None else (job["cores"], job["mem_gb"])
        cpu += own[0] if young(job, cpu_measured) else 0
        mem += own[1] if young(job, mem_measured) else 0
    granted, pending = Counter(), Counter()  # devices the executor's jobs were granted, and those not yet locked
    for job in running:
        grant = job.get("devices_granted") or {}
        rows = [r for r in job.get("device_rows") or [] if r.get("state") in ("booting", "up")]
        granted.update(grant)
        for name, count in grant.items():
            mine = [r for r in rows if r["kind"] == name]
            unlocked = 0 if job.get("launched_at") else max(count - len(mine), 0)
            pending[name] += unlocked
            setting = kinds.get(name)
            if setting is not None and job.get("need") is None:
                cpu += setting.cores * (unlocked + sum(1 for r in mine if device_young(r, cpu_measured)))
                mem += setting.mem_gb * (unlocked + sum(1 for r in mine if device_young(r, mem_measured)))
    critical, held = is_fresh and host.pressure == CRITICAL_PRESSURE, Counter()
    for job in running:
        held.update(job.get("resources") or {})

    def available(name):
        free, left = pool.get(name), kinds[name].cap - granted[name]
        if isinstance(free, int):
            left = min(left, free - pending[name])
        elif kinds[name].optional and name in pool:  # an optional kind whose devices cannot be read is not free
            left = 0
        return max(left, 0)

    def budget_reason(need, line_name, line, cpu_test=True, cpu_need=0, need_vm=0):
        """The first budget test the job fails, memory before CPU, so a job that memory holds always says so."""
        if critical:
            return ("memory", "memory: pressure is critical (%d); nothing starts" % CRITICAL_PRESSURE)
        if mem_used >= budget.stop_line_gb:
            return ("memory", "memory: %.1f GB used, at or above the stop line %g GB" % (mem_used, budget.stop_line_gb))
        if mem + need > line + 1e-9:
            return ("memory", "memory: %.1f GB used, needs %g GB, %s line %g GB%s" % (
                mem, need, line_name, line, vm_note(budget, reserved or need_vm)))
        if cpu_test and (cpu >= target - 1e-9 or cpu + cpu_need > target + 1e-9):  # a reading at the target holds every job
            if cpu_source == "disk":  # the busy cores are disk work, which more cores or a higher target do not serve
                return ("cpu", disk_wait(host, budget, cpu, cpu_need))
            if cpu_source == "unknown":  # a busy host with no runnable count: the 100% rule
                return ("cpu", "CPU: %.1f of %d cores busy and no runnable count, so no more than the cores, needs %g "
                        "(%g%% of %d)" % (cpu - (target - budget.cpu_count), budget.cpu_count, cpu_need,
                                          budget.cpu_target_pct, budget.cpu_count))
            what = "%.1f runnable threads" if cpu_source == "runnable" else "%.1f"  # which reading held the job
            return ("cpu", ("CPU: " + what + " of %.1f cores%s, needs %g (%g%% of %d)")
                    % (cpu, target, "" if cpu_source == "runnable" else " busy", cpu_need, budget.cpu_target_pct, budget.cpu_count))
        return None

    start, waits, grants, fallback, ahead, ahead_spared, one_job, counted, passed = [], {}, {}, {}, None, None, None, {}, {}
    idled, ordered = None, start_order(queued)
    memory_waiters, named_waiters = [], []  # higher jobs waiting on memory, and on a named resource or device, with its names

    def held_for(job, names, own):
        """The wait of a late job held by a higher job ahead on what it could take, or None."""
        for first, reason in memory_waiters:
            if order_group(job) > order_group(first) and not spares(first, job):
                return (reason[0], held_line(reason, first, own))
        for first, taken, why in named_waiters:
            if order_group(job) > order_group(first) and names & taken and not spares(first, job):
                return ("resource", "%s; held for job %d ahead" % (why, first["id"]))
        return None

    for job in ordered:
        number, cores, own = job["id"], job["cores"], job["mem_gb"]
        if disk is not None and starts_new_work(job, states):
            waits[number] = (DISK_KIND, disk)
            continue
        want = {k: int(n) for k, n in (job.get("devices") or {}).items() if int(n) > 0}
        late = job.get("disk_first") or past_latest_start(job, now)
        names = set(job.get("resources") or {}) | set(want)
        pressured = job.get("pressure_requeues", 0) >= IDLE_PRESSURE_REQUEUES
        dep = next((d for d in job.get("after") or [] if states.get(d) != "succeeded"), None)
        if dep is not None:
            waits[number] = ("dependency", "dependency: after job %d, which is %s" % (dep, states.get(dep, "unknown")))
            continue
        busy = next((name for name, n in sorted((job.get("resources") or {}).items())
                     if held[name] + n > budget.count(name)), None)
        if busy is not None:
            waits[number] = ("resource", "resource %s: %d of %d held" % (busy, held[busy], budget.count(busy)))
            if not late:
                named_waiters.append((job, names, waits[number][1]))
            continue
        unknown = next((k for k in sorted(want) if k not in kinds), None)
        if unknown is not None:
            waits[number] = ("resource", "device %s: no such device kind in the budget%s"
                             % (unknown, "; " + kinds.refusal if getattr(kinds, "refusal", "") else ""))
            continue
        optional = {k for k in want if kinds[k].optional}  # granted when free, never waited for (the phone)
        least = {k: (1 if kinds[k].fallback else n) for k, n in want.items() if k not in optional}
        over = next((k for k in sorted(least) if least[k] > kinds[k].cap), None)
        if over is not None:
            waits[number] = ("resource", "never fits: needs %d %s; the cap is %d" % (least[over], over, kinds[over].cap))
            continue
        # a fallback kind wanted past its cap is wanted at the cap, so the usual tests (idle included) start it
        want = {k: (min(n, kinds[k].cap) if least.get(k, n) < n else n) for k, n in want.items()}
        broken = next((k for k in sorted(want) if isinstance(pool.get(k), str) and k not in optional), None)
        if broken is not None:
            waits[number] = ("resource", "device %s: %s" % (broken, pool[broken]))
            continue
        if not cores and not own and not want:  # no CPU test; the stop line and critical step hold
            if critical:
                waits[number] = ("memory", "memory: pressure is critical (%d); nothing starts" % CRITICAL_PRESSURE)
                continue
            if mem_used >= budget.stop_line_gb:
                if not idle:
                    waits[number] = ("memory", "memory: %.1f GB used, at or above the stop line %g GB"
                                     % (mem_used, budget.stop_line_gb))
                    continue
                idled = number  # the idle rule starts it at the stop line
            idle = False
            start.append(number)
            counted[number] = (0, 0)
            held.update(job.get("resources") or {})
            if declares_docker(job) and not reserved:  # it brings the Docker VM, held once; no memory test, as for any such job
                mem, reserved = mem + budget.docker_vm_gb, budget.docker_vm_gb
            continue
        # Past its latest start a job skips the CPU test and uses the stop line; the other tests stay.
        # It keeps its class, so a higher job waiting on what it could take holds it (`held_for`). The return above is
        # for another case: a job that declares nothing takes nothing from a waiter, so no hold applies to it.
        line_name, line = ("stop", budget.stop_line_gb) if late or job["priority"] in STOP_LINE_PRIORITIES else (
            "target", budget.target_line_gb)
        vm = 0 if reserved or not declares_docker(job) else budget.docker_vm_gb  # the first docker job to start brings the VM
        smallest = need_of(job, least, kinds)[1] + vm
        want, least = trim_optional(want, least, optional, available) if optional else (want, least)
        trimmed = need_of(job, want, kinds)
        own_need = (trimmed[0], trimmed[1] + vm)  # what the job is tested at: after the device trim, the VM included
        if no_reading and not late and job["priority"] not in STOP_LINE_PRIORITIES:
            waits[number] = ("sample", no_reading)
            continue
        spared = spares(ahead[0], job) if ahead is not None else False
        if late:  # the CPU wait does not hold a late job; a higher job waiting on what it takes does
            held_wait = held_for(job, names, own_need)
            if held_wait is not None:
                waits[number] = held_wait
                continue
        short = next((k for k in sorted(want) if available(k) < want[k]), None)
        blocker = None if late else ahead_spared if spared else ahead  # the job ahead that waits on the budget, if it holds this one
        if blocker is not None and not (short is None and passable(blocker, trimmed[0]) and budget_reason(
                trimmed[1] + vm, line_name, line, cpu_need=trimmed[0], need_vm=vm) is None):  # only a job that fits now passes
            raised_ahead = not spared and bool(blocker[0].get("raised") and not job.get("raised"))
            waits[number] = (blocker[1][0], held_line(blocker[1], blocker[0], own_need, raised_ahead))
            continue
        if blocker is not None:
            passed[number] = blocker[0]["id"]
        if short is None:
            need_cores, need_mem = trimmed
            reason = budget_reason(need_mem + vm, line_name, line, cpu_test=not late, cpu_need=need_cores, need_vm=vm)
            grant = want if reason is None else None
            if lone and reason is not None and reason[0] == "cpu":  # memory came first, so only the CPU holds it
                if full and spent >= READING_STARTS:
                    reason = ("cpu", "%s; %d jobs started in the last minute, the next one may start a minute after the first"
                              % (reason[1], spent))
                else:
                    grant, one_job, lone = want, number, False  # one job, whatever it declares
            if grant is None and idle and not critical and not pressured:  # nothing runs: the next job starts whatever its size
                grant, idled = want, number
        else:
            free = pool.get(short)
            reason = ("resource", "device %s: %d of %d free (cap %d, %d held by jobs%s)" % (
                short, available(short), want[short], kinds[short].cap, granted[short],
                "; %d free in the pool" % free if isinstance(free, int) else ""))
            grant = None
            if not late:
                named_waiters.append((job, names, reason[1]))
        if grant is None and least != want and all(available(k) >= n for k, n in least.items()) \
                and budget_reason(smallest, line_name, line, cpu_test=not late,
                                                       cpu_need=need_of(job, least, kinds)[0], need_vm=vm) is None:
            since = job.get("fallback_since")
            if since is None:
                since = fallback[number] = now
            if now - since >= job_devices.FALLBACK_SECONDS - 1e-9:
                grant = least
            else:
                fewer = ", ".join("%d %s" % (least[k], k) for k in sorted(least) if least[k] != want[k])
                reason = (reason[0], "%s; starts with %s in %d s" % (
                    reason[1], fewer, round(job_devices.FALLBACK_SECONDS - (now - since))))
        if grant is None:
            if pressured and reason[0] in ("memory", "cpu"):  # it waits alone until it fits
                reason = (reason[0], "%s; %s %d times after the idle rule started it; it starts when it fits" % (reason[1], PRESSURED, job["pressure_requeues"]))
            waits[number] = reason
            if reason[0] == "memory" and short is None and not late and PRESSURED not in reason[1]:
                memory_waiters.append((job, reason))
            if late or PRESSURED in reason[1]:  # a late job, or one memory pressure keeps queuing again, holds no one back
                pass
            elif ahead is None and short is None:
                ahead = (job, reason)
            elif spared and ahead_spared is None and short is None:  # the spared jobs keep their own order, as with no raised job waiting
                ahead_spared = (job, reason)
            continue
        start.append(number)
        idle = False
        lone = lone and not (cores or own or grant)
        counted[number] = need_of(job, grant, kinds)
        cpu += counted[number][0]
        mem += counted[number][1] + vm
        reserved = reserved or vm
        held.update(job.get("resources") or {})
        if grant:
            grants[number] = grant
            granted.update(grant)
            pending.update(grant)
    return Plan(start, note_passes(waits, passed), grants, fallback, one_job, counted, idled, {}, passed)


def admit(queued, running, host, budget, now, states, needs=None, **plan_inputs):
    """The one admission call: which `queued` jobs start now, as `plan` answers, with `notes` added ({id: the claim note of
    each start, or None}). `budget.docker_vm_gb` is the Docker VM held for the pass, counted once from the first docker job;
    `plan_inputs` are `plan`'s `pool`, `spent` and `disk`. `needs` (measured needs by class, `measured_needs`) sizes each
    job first (`sized`); a caller that sized them already, as Executor.pass_once does, passes none."""
    if needs is not None:
        queued, running = [sized(j, needs) for j in queued], [sized(j, needs) for j in running]
    result = plan(queued, running, host, budget, now, states, **plan_inputs)
    by_id = {j["id"]: j for j in queued}
    return result._replace(notes={n: admitted(by_id[n], n == result.one_job, n == result.idle, result.passed.get(n)) for n in result.start if n in by_id})
