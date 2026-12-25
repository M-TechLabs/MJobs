"""Narrow disposable-fixture admission and Linux process identity fencing."""
from dataclasses import dataclass
from itertools import islice
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from urllib.parse import urlsplit

from rq import Worker
from rq.exceptions import InvalidJobOperation, NoSuchJobError
from rq.executions import Execution


def frozen_browser_timeout_mechanism(error, exception, terminal_after_seconds, rq_timeout):
    """Classify only observed outcomes. An application deadline is not an RQ timeout."""
    if error in {"PLAYWRIGHT_TIMEOUT", "OPERATION_TIMEOUT"}:
        return "browser-or-operation-timeout"
    if terminal_after_seconds is None or terminal_after_seconds < rq_timeout:
        return "unclassified-failure"
    if error == "JobTimeoutException" or any(
            line.startswith("rq.timeouts.JobTimeoutException: ") for line in exception.splitlines()):
        return "rq-timeout-exception"
    if "Work-horse terminated unexpectedly" in exception and terminal_after_seconds >= rq_timeout + 60:
        return "horse-termination-in-rq-monitor-window"
    return "unclassified-failure"


def result_for_execution(job, execution):
    matches = [result for result in job.results() if result.execution_id == execution.id
               and result.worker_name == execution.worker_name]
    if len(matches) > 1:
        raise RuntimeError("Ambiguous RQ result for the original execution")
    return matches[0] if matches else None


def rq_job_binding(job, executions=()):
    """Small synthetic-fixture receipt for a mutable Redis/RQ job record."""
    return {
        "job_id": job.id, "timeout_seconds": job.timeout, "status": job.get_status(refresh=False),
        "created_at": job.created_at.isoformat() if job.created_at is not None else None,
        "enqueued_at": job.enqueued_at.isoformat() if job.enqueued_at is not None else None,
        "started_at": job.started_at.isoformat() if job.started_at is not None else None,
        "worker_name": job.worker_name,
        "executions": [{"job_id": item.job_id, "id": item.id, "worker_name": item.worker_name}
                       for item in executions],
    }


def assert_captured_rq_binding(queued, captured, refreshed, timeout):
    generation = tuple(queued[key] for key in ("job_id", "created_at", "enqueued_at"))
    if None in generation or any(
            tuple(binding[key] for key in ("job_id", "created_at", "enqueued_at")) != generation
            for binding in (captured, refreshed)):
        raise AssertionError("Captured RQ job generation differs from the queued job")
    if (queued["status"], captured["status"], refreshed["status"]) != ("queued", "started", "started"):
        raise AssertionError("Captured RQ job is no longer started before the signal")
    executions = captured["executions"]
    if (len(executions) != 1 or executions[0]["job_id"] != queued["job_id"]
            or not captured["worker_name"] or executions[0]["worker_name"] != captured["worker_name"]
            or not captured["started_at"] or refreshed["started_at"] != captured["started_at"]
            or refreshed["worker_name"] != captured["worker_name"] or refreshed["executions"] != executions):
        raise AssertionError("Captured RQ execution identity changed before the signal")
    for stage, binding in (("queued", queued), ("captured", captured), ("refreshed", refreshed)):
        actual = binding["timeout_seconds"]
        if actual != timeout:
            raise AssertionError(
                f"Captured execution changed its RQ timeout ({stage}: expected {timeout}, observed {actual})")


def redelivery_seconds(redis, job):
    """RQ 2.12 retains execution references for heartbeat TTL + 60 seconds.

    With the fixture's default 30-second monitor, heartbeat TTL is at most 90
    seconds. Read the remaining registry TTL; never shorten it to aid recovery.
    Allow another 30 seconds for the production two-second outbox and workhorse.
    """
    remaining = redis.pttl(job.execution_registry.key)
    if remaining == -2:  # Naturally absent; no reference grace remains.
        remaining = 0
    if not 0 <= remaining <= 150000:
        raise RuntimeError("Unexpected owned execution registry TTL; refusing unbounded wait")
    return remaining / 1000 + 30


def delete_owned_job(job, captured, workers):
    """Teardown only: remove exact captured references whose hashes expired.

    RQ 2.12 Job.delete() otherwise raises ValueError during its reference grace.
    No runtime repair is permitted. Unknown identities preserve the fixture.
    """
    for worker in workers:
        worker.assert_stopped()
    redis = job.connection
    key = job.execution_registry.key
    members = [value.decode() if isinstance(value, bytes) else value
               for value in redis.zrange(key, 0, -1)]
    if not set(members) <= captured:
        raise RuntimeError("Unknown owned-job execution reference; preserve fixture")
    started_key = job.started_job_registry.key
    composites = {f"{job.id}:{identifier}" for identifier in captured}
    # The shared started registry may retain a composite after the per-job
    # registry expires. Inspect only this exact job's members; never broaden
    # deletion to the queue or another operation. Refuse unknown identities.
    started = list(islice(redis.zscan_iter(started_key, match=f"{job.id}:*"), 9))
    if len(started) > 8 or any(
            (value.decode() if isinstance(value, bytes) else value) not in composites
            for value, _score in started):
        raise RuntimeError("Unknown owned-job started reference; preserve fixture")
    expired = []
    for identifier in members:
        ttl = redis.pttl(Execution(identifier, job.id, redis).key)
        if ttl == -2:
            expired.append(identifier)
        elif ttl < 0:
            raise RuntimeError("Unexpected owned execution TTL; preserve fixture")
    for identifier in expired:
        redis.zrem(key, identifier)
    for composite in sorted(composites):
        redis.zrem(started_key, composite)
    job.delete()


def admit_redis(url):
    if not isinstance(url, str) or not url:
        raise ValueError("Explicit disposable CI Redis URL required")
    target = urlsplit(url)
    database = target.path.lstrip("/")
    if not database.isdigit() or not 0 <= int(database) <= 15:
        raise ValueError("Requires disposable CI Redis database 0-15")
    if (target.scheme != "redis" or target.hostname != "127.0.0.1"
            or target.port != 6379 or target.username
            or target.password or target.query or target.fragment):
        raise ValueError("Requires disposable CI Redis at 127.0.0.1:6379/<database>")
    return url


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    parent: int
    group: int
    session: int
    started: int
    state: str = "S"


def process_identity(pid, *, proc=Path("/proc")):
    # comm can contain spaces and parentheses; fields after its final ')' are
    # state (3), ppid (4), pgrp (5), session (6), ... starttime (22).
    stat_path = proc / str(pid) / "stat"
    try:
        stat = stat_path.read_text()
    except ProcessLookupError as error:
        # A process can exit after its /proc entry is discovered but before
        # stat is opened. Normalize ESRCH to the same absent-process signal
        # used by callers when the proc entry has already disappeared.
        raise FileNotFoundError(stat_path) from error
    fields = stat.rsplit(")", 1)[1].split()
    return ProcessIdentity(pid, int(fields[1]), int(fields[2]), int(fields[3]), int(fields[19]), fields[0])


def running(owned):
    try:
        current = process_identity(owned.pid)
    except FileNotFoundError:
        return False
    return ((current.pid, current.group, current.session, current.started)
            == (owned.pid, owned.group, owned.session, owned.started)
            and current.state not in {"Z", "X"})


def signal_owned(owned, sig):
    try:
        descriptor = os.pidfd_open(owned.pid)
    except ProcessLookupError:
        return False
    try:
        try:
            current = process_identity(owned.pid)
        except (FileNotFoundError, ProcessLookupError):
            return False
        # Parent changes after our parent worker dies. Session, group and
        # starttime must retain their verified values. pidfd binds this signal
        # even if the process dies and its PID is reused after the check.
        if ((current.pid, current.group, current.session, current.started)
                != (owned.pid, owned.group, owned.session, owned.started)):
            raise RuntimeError("Owned test process identity changed; refusing signal")
        try:
            signal.pidfd_send_signal(descriptor, sig)
        except ProcessLookupError:
            return False
        return True
    finally:
        os.close(descriptor)


def until(predicate, message, *, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(.05)
    raise AssertionError(message)


def freeze_process(owned):
    signal_owned(owned, signal.SIGSTOP)

    def stopped():
        try:
            current = process_identity(owned.pid)
        except FileNotFoundError:
            return "DEAD"
        if ((current.pid, current.group, current.session, current.started)
                != (owned.pid, owned.group, owned.session, owned.started)):
            raise RuntimeError("Process identity changed during tree freeze")
        if current.state in {"Z", "X"}:
            return "DEAD"
        return "STOPPED" if current.state in {"T", "t"} else None

    return until(stopped, "Owned process did not stop before tree inventory", seconds=2) == "STOPPED"


class IncompleteInventory(RuntimeError):
    """A process exited during inventory; retry without trusting its PID."""


def descendants(parent, *, proc=Path("/proc"), retain=None):
    """Admit a complete snapshot only while every captured parent stays owned."""
    if not isinstance(parent, ProcessIdentity):
        raise TypeError("Descendant inventory requires a captured process identity")

    def live(owned):
        try:
            current = process_identity(owned.pid)
        except FileNotFoundError:
            return False
        # A retained orphan may change PPID. The process itself must remain the
        # exact original; every newly acquired child still needs verified PPID.
        if ((current.pid, current.group, current.session, current.started)
                != (owned.pid, owned.group, owned.session, owned.started)):
            raise RuntimeError("Process identity changed during descendant inventory")
        return current.state not in {"Z", "X"}

    if not live(parent):
        return []  # Already exited: never enumerate a replacement PID's tree.
    found, traversed, pending = [], [], [parent]
    while pending:
        expected = pending.pop()
        if not live(expected):
            raise IncompleteInventory("Process disappeared during descendant inventory; snapshot incomplete")
        children = set()
        for path in (proc / str(expected.pid) / "task").glob("*/children"):
            try:
                children.update(int(value) for value in path.read_text().split())
            except FileNotFoundError:
                continue  # A thread may exit; its owning process is rechecked.
        if not live(expected):
            raise IncompleteInventory("Process disappeared during descendant inventory; snapshot incomplete")
        candidates = []
        for pid in sorted(children):
            try:
                child = process_identity(pid)
            except FileNotFoundError:
                continue
            if child.parent != expected.pid:
                raise RuntimeError("Descendant ancestry changed during fixture snapshot")
            if child.state not in {"Z", "X"}:
                candidates.append(child)
        if not live(expected):
            raise IncompleteInventory("Process disappeared during descendant inventory; snapshot incomplete")
        # Direct children are already ancestry-checked against this original
        # parent. Keep them for teardown even if a later branch exits. Only
        # the full snapshot may be used for fault admission.
        if retain is not None:
            retain(candidates)
        found.extend(candidates)
        pending.extend(candidates)
        traversed.append(expected)
    for expected in traversed:
        if not live(expected):
            raise IncompleteInventory("Process disappeared during descendant inventory; snapshot incomplete")
    return found


def stable_descendants(owned, *, attempts=10, delay=0.02):
    """Retry a bounded incomplete inventory when a child transitions or exits.

    RQ deliberately changes a workhorse's process group and Chromium detaches
    its session while the owning tree is being inventoried. A fresh complete
    snapshot is safe to trust only after those transitions settle; never trust
    or retain a partially checked snapshot.
    """
    transient = (
        "Process identity changed during descendant inventory",
        "Descendant ancestry changed during fixture snapshot",
    )
    last_error = None
    for attempt in range(attempts):
        try:
            return descendants(owned)
        except RuntimeError as error:
            if not (isinstance(error, IncompleteInventory) or str(error) in transient):
                raise
            last_error = error
            if attempt + 1 < attempts:
                time.sleep(delay)
    assert last_error is not None
    raise last_error


def process_snapshot(owned):
    """Small original-identity receipt; a reused PID is never a survivor."""
    value = {"pid": owned.pid, "group": owned.group, "session": owned.session,
             "started": owned.started, "alive": False, "state": "EXITED"}
    try:
        current = process_identity(owned.pid)
    except FileNotFoundError:
        return value
    if ((current.pid, current.group, current.session, current.started)
            != (owned.pid, owned.group, owned.session, owned.started)):
        value["state"] = "PID_REUSED"
    else:
        value.update(state=current.state, alive=current.state not in {"Z", "X"})
    return value


def observe_hard_monitor_transition(horse, observed_at, earliest_kill, witnessed_stop, first_runnable, first_exit):
    """Allow a brief fatal-signal wake-up only inside the monitor window."""
    if first_exit is not None:
        if horse["alive"]:
            raise AssertionError("Original horse appeared alive after exit")
        return first_runnable, first_exit
    if first_runnable is not None:
        if observed_at - first_runnable > 2:
            raise AssertionError("Runnable horse did not settle within two seconds")
        if horse["alive"] and horse["state"] != "R":
            raise AssertionError("Horse changed state after becoming runnable")
        return first_runnable, None if horse["alive"] else observed_at
    if not horse["alive"]:
        return None, observed_at
    if horse["state"] in {"T", "t"}:
        return None, None
    if horse["state"] != "R" or not witnessed_stop or observed_at < earliest_kill:
        raise AssertionError("Original horse resumed outside the qualified monitor window")
    return observed_at, None


def process_command(owned, *, proc=Path("/proc")):
    """Read bounded metadata only for an unchanged, still-parented descendant."""
    expected = (owned.pid, owned.parent, owned.group, owned.session, owned.started)
    before = process_identity(owned.pid)
    if (before.pid, before.parent, before.group, before.session, before.started) != expected:
        raise RuntimeError("Descendant identity changed before browser selection")
    if before.state in {"Z", "X"}:
        return None
    with (proc / str(owned.pid) / "cmdline").open("rb") as stream:
        command = stream.read(16385)
    executable = Path(os.readlink(proc / str(owned.pid) / "exe")).name
    after = process_identity(owned.pid)
    if (after.pid, after.parent, after.group, after.session, after.started) != expected:
        raise RuntimeError("Descendant identity changed during browser selection")
    if after.state in {"Z", "X"} or not command:
        return None
    if len(command) > 16384 or not command.endswith(b"\0"):
        raise RuntimeError("Browser command metadata exceeds the fixture bound")
    return executable, tuple(os.fsdecode(value) for value in command[:-1].split(b"\0"))


class OwnedWorker:
    """Actual production entry point, with signals limited to verified PIDs."""

    def __init__(self, store, redis, redis_url, origin, root, suffix, *, queue="mjobs-discovery", log_level="WARNING", retain_root_on_exit=False):
        self.store, self.redis = store, redis
        self.redis_url, self.origin, self.root = redis_url, origin, root
        self.log_path = root / f"worker-{suffix}.log"
        self.queue = queue
        self.log_level = log_level
        self.retain_root_on_exit = retain_root_on_exit
        self.root_exit_receipt = root / "retained-root-exit.txt"
        self.process = None
        self.identity = None
        self.horse = None
        self.browser = None
        self.browser_driver = None
        self.worker = None
        self.children = []
        self.owned = {}
        self.tree_sealed = False
        self.cleanup_verified = False

    def remember(self, identities):
        for owned in identities:
            self.owned[(owned.pid, owned.started)] = owned

    def freeze_tree(self):
        """Stop creation of new descendants before destroying any ancestor."""
        self.remember([self.identity])
        if self.horse is not None:
            self.remember([self.horse, *self.children])
        if self.tree_sealed:
            return
        if not freeze_process(self.identity):
            raise RuntimeError("Worker exited before its complete tree could be verified")
        frozen = {(self.identity.pid, self.identity.started)}
        seen = {owned.pid: owned.started for owned in self.owned.values()}

        def retain(identities):
            for owned in identities:
                if seen.setdefault(owned.pid, owned.started) != owned.started:
                    raise RuntimeError("Process identity changed during teardown inventory")
                self.remember([owned])

        # The root cannot fork while stopped. Freeze each discovered descendant
        # and rescan until every descendant is stopped too. Retain identities
        # before signals, including pre-capture and replacement-worker paths.
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            # A horse may normally exit between inventory and SIGSTOP. Its
            # retained children can then be orphaned. Rescan every retained
            # live identity, including those no longer beneath the root.
            incomplete = False
            for owned in list(self.owned.values()):
                if running(owned):
                    try:
                        descendants(owned, retain=retain)
                    except IncompleteInventory:
                        incomplete = True
            # Retained orphans themselves must stop too, not just the children
            # found beneath them. Rescan only after every retained identity is
            # settled, so none can fork between the final inventory and kill.
            new = [owned for owned in self.owned.values() if (owned.pid, owned.started) not in frozen]
            if not new and not incomplete:
                self.tree_sealed = True
                return
            for owned in new:
                # STOPPED and DEAD both cannot fork. Terminal descendants are
                # not failures, and their retained live children remain fenced.
                freeze_process(owned)
                frozen.add((owned.pid, owned.started))
        raise RuntimeError("Owned process tree did not quiesce within the fixture bound")

    def assert_stopped(self):
        if not self.cleanup_verified or any(running(owned) for owned in self.owned.values()):
            raise RuntimeError("Owned worker cleanup unverified; preserve fixture jobs and files")

    def __enter__(self):
        environment = {key: os.environ[key] for key in (
            "PATH", "HOME", "LANG", "TMPDIR", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
            if key in os.environ}
        environment.update(MJOBS_DATABASE_URL=self.store.url,
                           MJOBS_REDIS_URL=self.redis_url,
                           MJOBS_MOCK_ORIGIN=self.origin,
                           MJOBS_OUTPUT_DIR=str(self.root),
                           MJOBS_OPERATION_MODE="FIXTURE",
                           MJOBS_WORKER_QUEUE=self.queue,
                           MJOBS_WORKER_LOG_LEVEL=self.log_level,
                           MJOBS_OPERATION_TIMEOUT="30", PYTHONUNBUFFERED="1")
        self.log = self.log_path.open("w")
        try:
            argv = [sys.executable, "-m", "workers.main"]
            if self.retain_root_on_exit:
                if self.root_exit_receipt.exists() or self.root_exit_receipt.with_suffix(".tmp").exists():
                    raise RuntimeError("Retained root receipt is not fresh")
                argv = [sys.executable, "-m", "tests.integration.rq_retained_worker_root",
                        str(self.root_exit_receipt)]
            self.process = subprocess.Popen(
                argv,
                cwd=Path(__file__).resolve().parents[2], env=environment,
                stdout=self.log, stderr=self.log, start_new_session=True)
            self.identity = process_identity(self.process.pid)
            self.remember([self.identity])
            if (self.identity.group, self.identity.session) != (self.process.pid, self.process.pid):
                raise RuntimeError("Fresh worker does not own its process session")
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def registered(self):
        if self.process.poll() is not None:
            raise AssertionError("Owned production worker exited during startup")
        self.remember(stable_descendants(self.identity))
        for worker in Worker.all(connection=self.redis):
            if worker.pid == self.process.pid:
                if worker.queue_names() != [self.queue]:
                    raise AssertionError("Owned worker registered an unexpected queue")
                self.worker = worker
                return worker
        return None

    def idle_after_startup_maintenance(self):
        """Return the worker only once its first RQ maintenance cycle finished.

        RQ holds ``rq:clean_registries:<queue>`` for 899 seconds while cleaning
        registries, and only marks the worker idle after releasing that lock.
        Hard-killing an owned worker inside cleanup strands the lock and makes
        the next worker skip startup maintenance.
        """
        worker = self.registered()
        if worker is None:
            return None
        return worker if worker.get_state() == "idle" else None

    def capture_horse(self, job):
        worker = self.registered()
        if not worker:
            return None
        try:
            status = job.get_status(refresh=True)
            if status != "started":
                return None
            job.refresh()
        except (InvalidJobOperation, NoSuchJobError):
            # RQ can briefly remove the job hash while maintenance removes the
            # abandoned reference and redelivers it. Poll again until the
            # replacement execution appears or the caller's deadline expires.
            return None
        if job.worker_name != worker.name or worker.get_current_job_id() != job.id:
            raise AssertionError("RQ job is not owned by the spawned production worker")
        executions = job.get_executions()
        if len(executions) != 1 or executions[0].worker_name != worker.name:
            raise AssertionError("Expected one RQ execution bound to the owned worker")
        children = [child for child in stable_descendants(self.identity)
                    if child.parent == self.identity.pid]
        if len(children) != 1:
            raise AssertionError("Expected exactly one production RQ workhorse")
        horse = children[0]
        # RQ deliberately creates a new group for the horse with setpgrp().
        if ((horse.parent, horse.group, horse.session)
                != (self.process.pid, horse.pid, self.process.pid)):
            raise AssertionError("Workhorse ancestry/session is not owned by this fixture")
        children = stable_descendants(horse)
        self.horse = horse
        # A fixture browser may exist only beneath this verified workhorse.
        # Keep exact starttime-bound PIDs before killing their owning ancestor.
        self.children = children
        self.remember([horse, *self.children])
        return executions[0]

    def capture_browser(self, profile):
        """Select one exact detached Chromium root without signalling anything."""
        self.browser = self.browser_driver = None
        if (self.identity is None or self.horse is None or self.process.poll() is not None
                or not running(self.identity) or not running(self.horse)):
            raise RuntimeError("A live captured production workhorse is required")
        profile = Path(profile).resolve(strict=True)
        root = self.root.resolve(strict=True)
        if profile == root or not profile.is_relative_to(root) or not profile.is_dir():
            raise RuntimeError("Browser profile is outside the owned fixture directory")
        self.children = stable_descendants(self.horse)
        self.remember([self.horse, *self.children])
        matches = []
        for child in self.children:
            try:
                metadata = process_command(child)
            except (FileNotFoundError, ProcessLookupError):
                continue
            if metadata is None:
                continue
            executable, arguments = metadata
            profiles = [value for value in arguments if value.startswith("--user-data-dir=")]
            if (executable in {"chrome", "chromium", "headless_shell", "chrome-headless-shell"}
                    and profiles == [f"--user-data-dir={profile}"]
                    and "--user-data-dir" not in arguments
                    and [value for value in arguments if value.startswith("--remote-debugging-pipe")]
                    == ["--remote-debugging-pipe"]
                    and not any(value == "--type" or value.startswith("--type=")
                                for value in arguments)):
                matches.append(child)
        if len(matches) != 1:
            raise RuntimeError("Expected one exact owned Chromium root; refusing freeze")
        browser = matches[0]
        if (browser.group, browser.session) != (browser.pid, browser.pid):
            raise RuntimeError("Chromium root does not own the detached session under test")
        if not running(self.identity) or not running(self.horse):
            raise RuntimeError("Production timeout owner exited before browser freeze")
        self.browser = browser
        drivers = [child for child in self.children if child.pid == browser.parent]
        self.browser_driver = drivers[0] if len(drivers) == 1 else None
        return browser

    def freeze_browser(self, profile, *, before_freeze=None):
        """Freeze one exact Chromium root, leaving production timeout owners live."""
        browser = self.capture_browser(profile)
        if before_freeze is not None:
            before_freeze()  # Recheck the response gate immediately before the signal.
        if not freeze_process(browser):
            raise RuntimeError("Chromium exited before the frozen-browser fault was established")
        if not running(self.identity) or not running(self.horse):
            raise RuntimeError("Production timeout owner exited during browser freeze")
        return browser

    def freeze_horse(self, *, before_freeze):
        """Inject one stopped-horse fault while its parent/driver/browser stay live."""
        if not callable(before_freeze):
            raise RuntimeError("A browser readiness/admission guard is required")
        if (self.identity is None or self.horse is None or self.browser is None
                or self.browser_driver is None or self.process.poll() is not None):
            raise RuntimeError("Capture the production horse, browser and driver before interruption")

        def companions():
            for owned in (self.identity, self.browser_driver, self.browser):
                if self.owned.get((owned.pid, owned.started)) != owned:
                    raise RuntimeError("Timeout companion identity is not retained by this fixture")
                snapshot = process_snapshot(owned)
                if not snapshot["alive"] or snapshot["state"] in {"T", "t"}:
                    raise RuntimeError("Timeout parent, driver and browser must remain live and unstopped")

        def horse_ready():
            if self.owned.get((self.horse.pid, self.horse.started)) != self.horse:
                raise RuntimeError("Original workhorse identity is not retained by this fixture")
            snapshot = process_snapshot(self.horse)
            if not snapshot["alive"] or snapshot["state"] in {"T", "t"}:
                raise RuntimeError("Original workhorse must be live and unstopped before interruption")

        companions()
        horse_ready()
        before_freeze()
        companions()  # Admission work must not hide a lost/reused companion.
        horse_ready()
        if not freeze_process(self.horse):
            raise RuntimeError("Workhorse exited before the stopped-horse fault was established")
        companions()
        return self.horse

    def monitor_kill_logged(self):
        """Check the owned worker's bounded log for RQ's successful kill call."""
        marker = f"Worker {self.worker.name}: killed horse pid {self.horse.pid}".encode()
        with self.log_path.open("rb") as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - 65536))
            return any(line.endswith(marker) for line in log.read(65536).splitlines())

    def abandon(self):
        if self.horse is None:
            raise RuntimeError("Capture and verify the owned RQ workhorse before interruption")
        self.freeze_tree()
        # Parent must die first, otherwise its normal monitor handles the death
        # and this would not test abandoned-execution maintenance.
        signal_owned(self.identity, signal.SIGKILL)
        self.process.wait(timeout=5)
        signal_owned(self.horse, signal.SIGKILL)
        for child in reversed(list(self.owned.values())):
            if child.pid not in {self.identity.pid, self.horse.pid}:
                signal_owned(child, signal.SIGKILL)

    def __exit__(self, *_args):
        errors = []
        try:
            if self.identity is None:
                if self.process is not None:
                    raise RuntimeError("Worker identity unavailable; cleanup cannot be certified")
                self.cleanup_verified = True
                return
            try:
                self.freeze_tree()
            except Exception as error:
                errors.append(error)
            # This disposable fixture uses a hard interruption deliberately.
            # Kill the complete frozen tree, including uncaptured horses and
            # browser children, instead of RQ's unbounded warm shutdown.
            for owned in reversed(list(self.owned.values())):
                try:
                    signal_owned(owned, signal.SIGKILL)
                except Exception as error:
                    errors.append(error)
            self.process.wait(timeout=5)
            until(lambda: not any(running(owned) for owned in self.owned.values()),
                  "Owned worker descendants survived fixture teardown", seconds=5)
            if errors:
                raise RuntimeError("Owned tree cleanup could not be verified") from errors[0]
            if self.retain_root_on_exit:
                if self.root_exit_receipt.with_suffix(".tmp").exists():
                    raise RuntimeError("Incomplete retained root exit receipt")
                if (self.root_exit_receipt.exists()
                        and self.root_exit_receipt.read_text(encoding="utf-8")
                        not in {"RETURNED", "REDIS_ERROR"}):
                    raise RuntimeError("Unexpected retained worker exit; preserve fixture")
            self.cleanup_verified = True
            if self.worker is not None:
                self.worker.register_death()
        finally:
            self.log.close()
