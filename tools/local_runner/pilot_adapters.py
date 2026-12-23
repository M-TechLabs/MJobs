"""Concrete host adapters for the B1 supervisor contracts.

These objects do not start a pilot themselves. Callers must provide already
approved Documents to ``run_window``; this module has no entry point.
"""
from __future__ import annotations

import base64
import contextlib
import ctypes
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from tools.local_runner import pilot_gates as gates
from tools.local_runner import pilot_supervisor as pilot
from tools.local_runner.activation_receipts import ReceiptRefused

REPOSITORY = "M-TechLabs/MJobs"
API = f"repos/{REPOSITORY}"
MAX_JSON = 8 * 1024 * 1024
MAX_RAW = 32 * 1024 * 1024
_ID = re.compile(r"[0-9a-f]{64}\Z")
_IMAGE = re.compile(r"sha256:[0-9a-f]{64}\Z")


def _refuse(condition: bool, message: str) -> None:
    if condition:
        raise ReceiptRefused(message)


def _object(value, subject):
    _refuse(not isinstance(value, dict), f"{subject} malformed")
    return value


def _array(value, subject):
    _refuse(not isinstance(value, list) or any(not isinstance(row, dict) for row in value),
            f"{subject} malformed")
    return value


def _secure_open(path, access, *, creation="existing", append=False, mode=0o600):
    """Open a final path component without following a reparse point or symlink."""
    path = Path(path)
    if os.name != "nt":
        flags = access | getattr(os, "O_NOFOLLOW", 0)
        if access == os.O_RDONLY:
            flags |= getattr(os, "O_NONBLOCK", 0)
        if creation == "new":
            flags |= os.O_CREAT | os.O_EXCL
        elif creation == "open_always":
            flags |= os.O_CREAT
        elif creation != "existing":
            raise ValueError("invalid secure open mode")
        if append:
            flags |= os.O_APPEND
        return os.open(path, flags, mode)
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    desired = 0x80000000 | (0x40000000 if access == os.O_RDWR else 0)
    disposition = {"new": 1, "open_always": 4, "existing": 3}.get(creation)
    if disposition is None:
        raise ValueError("invalid secure open mode")
    handle = create_file(str(path), desired, 0x1 | 0x2, None, disposition,
                         0x00200000, None)  # OPEN_REPARSE_POINT, no delete sharing
    invalid = wintypes.HANDLE(-1).value
    if handle == invalid:
        raise OSError(ctypes.get_last_error(), "secure file open failed")
    import msvcrt
    flags = os.O_BINARY | (os.O_RDWR if access == os.O_RDWR else os.O_RDONLY)
    if append:
        flags |= os.O_APPEND
    try:
        return msvcrt.open_osfhandle(handle, flags)
    except OSError:
        kernel32.CloseHandle(handle)
        raise


def _bounded_process(argv, *, input_data=b"", env=None, timeout=60, limit=MAX_RAW,
                     popen=None):
    """Drain bounded pipes and fail closed if the process tree retains a pipe."""
    try:
        if popen is None and os.name == "nt":
            process = _spawn_windows_job(argv, env=env)
        else:
            launch_options = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE,
                              "stderr": subprocess.PIPE, "env": env, "shell": False}
            if os.name == "nt":
                launch_options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                launch_options["start_new_session"] = True
            process = (popen or subprocess.Popen)(argv, **launch_options)
    except (OSError, subprocess.SubprocessError):
        raise ReceiptRefused("subprocess unavailable") from None
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    overflow = threading.Event()

    def drain(name, stream):
        target = buffers[name]
        while True:
            chunk = stream.read(65536)
            if not chunk:
                return
            available = limit + 1 - len(target)
            if available > 0:
                target.extend(chunk[:available])
            if len(chunk) > available:
                overflow.set()
            if len(target) > limit:
                overflow.set()

    readers = [threading.Thread(target=drain, args=(name, getattr(process, name)), daemon=True)
               for name in ("stdout", "stderr")]
    for thread in readers:
        thread.start()

    write_error = []
    def send_input():
        try:
            if input_data:
                process.stdin.write(input_data)
                process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            write_error.append(type(exc).__name__)
        finally:
            try:
                process.stdin.close()
            except (OSError, ValueError):
                pass

    writer = threading.Thread(target=send_input, daemon=True)
    writer.start()
    deadline = time.monotonic() + timeout
    timed_out = False
    try:
        process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate_tree(process)
    except (OSError, subprocess.SubprocessError):
        _terminate_tree(process)
        try:
            process.wait(timeout=1)
        except (OSError, subprocess.SubprocessError):
            pass
        for thread in [*readers, writer]:
            thread.join(timeout=0.25)
        raise ReceiptRefused("subprocess wait failed") from None

    for thread in readers:
        thread.join(timeout=max(0, deadline - time.monotonic()))
    writer.join(timeout=max(0, deadline - time.monotonic()))
    if timed_out or any(thread.is_alive() for thread in readers) or writer.is_alive():
        if not timed_out:
            _terminate_tree(process)
        # Every wait is bounded, including the pipe-owner descendants' cleanup.
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
                process.wait(timeout=1)
            except (OSError, subprocess.SubprocessError):
                pass
        for thread in [*readers, writer]:
            thread.join(timeout=0.25)
        if any(thread.is_alive() for thread in readers) or writer.is_alive():
            raise ReceiptRefused("subprocess pipe owners did not stop") from None
        if timed_out:
            raise ReceiptRefused("subprocess timed out") from None
        raise ReceiptRefused("subprocess pipe did not close") from None
    if overflow.is_set():
        _close_job(process)
        raise ReceiptRefused("subprocess output exceeds bound")
    if write_error:
        _close_job(process)
        raise ReceiptRefused("subprocess input failed")
    result = subprocess.CompletedProcess(argv, process.returncode, bytes(buffers["stdout"]),
                                         bytes(buffers["stderr"]))
    _close_job(process)
    return result


def _spawn_windows_job(argv, *, env, assign_process=None):
    """Start a gated wrapper, assign it to a kill-on-close Job, then release it."""
    from ctypes import wintypes

    class BasicLimit(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong), ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in
                    ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                     "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class ExtendedLimit(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BasicLimit), ("IoInfo", IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateEventW.restype = wintypes.HANDLE
    kernel32.SetEvent.restype = wintypes.BOOL
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                  ctypes.c_void_p, wintypes.DWORD]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel32.CreateJobObjectW(None, None)
    event = kernel32.CreateEventW(None, True, False, None)
    process = None
    if not job or not event:
        if event:
            kernel32.CloseHandle(event)
        if job:
            kernel32.CloseHandle(job)
        raise ReceiptRefused("Windows process job unavailable")
    try:
        limits = ExtendedLimit()
        limits.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
        _refuse(not ok, "Windows process job configuration failed")
        event_handle = int(event)
        os.set_handle_inheritable(event_handle, True)
        startup = subprocess.STARTUPINFO()
        startup.lpAttributeList = {"handle_list": [event_handle]}
        try:
            process = subprocess.Popen([sys.executable, "-I", "-c", _WINDOWS_BOOTSTRAP,
                                        json.dumps(argv, separators=(",", ":")), str(event_handle)],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, env=env, shell=False,
                                       startupinfo=startup,
                                       creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        finally:
            os.set_handle_inheritable(event_handle, False)
        assign = assign_process or kernel32.AssignProcessToJobObject
        _refuse(not assign(job, process._handle),
                "Windows process job assignment failed")
        process._mjobs_job_handle = job
        job = None
        _refuse(not kernel32.SetEvent(event), "Windows process gate release failed")
        return process
    except BaseException:
        if process is not None:
            if getattr(process, "_mjobs_job_handle", None):
                _terminate_tree(process)
            else:
                try:
                    process.kill()
                except OSError:
                    pass
            try:
                process.wait(timeout=1)
            except (OSError, subprocess.SubprocessError):
                pass
        raise
    finally:
        if event:
            kernel32.CloseHandle(event)
        if job:
            kernel32.CloseHandle(job)


_WINDOWS_BOOTSTRAP = r'''import ctypes,json,subprocess,sys
k=ctypes.WinDLL("kernel32",use_last_error=True)
k.WaitForSingleObject.argtypes=[ctypes.c_void_p,ctypes.c_uint32]
k.CloseHandle.argtypes=[ctypes.c_void_p]
e=int(sys.argv[2])
wait_result=k.WaitForSingleObject(e,0xffffffff)
k.CloseHandle(e)
if wait_result != 0: raise SystemExit(126)
args=json.loads(sys.argv[1])
p=subprocess.Popen(args,stdin=sys.stdin.buffer,stdout=sys.stdout.buffer,stderr=sys.stderr.buffer,shell=False)
raise SystemExit(p.wait())
'''


def _close_job(process):
    handle = getattr(process, "_mjobs_job_handle", None)
    if handle:
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        closed = kernel32.CloseHandle(handle)
        if closed:
            process._mjobs_job_handle = None
        else:
            _terminate_tree(process)
            raise ReceiptRefused("Windows process job close failed")


def _terminate_tree(process):
    """Terminate only the process group created by _bounded_process."""
    if os.name == "nt":
        job = getattr(process, "_mjobs_job_handle", None)
        if job:
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            closed = kernel32.CloseHandle(job)
            if closed:
                process._mjobs_job_handle = None
            try:
                process.kill()
            except (OSError, ProcessLookupError):
                pass
            if closed:
                return
        try:
            killer = subprocess.Popen(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL,
                                      creationflags=subprocess.CREATE_NO_WINDOW, shell=False)
            killer.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                killer.kill()
                killer.wait(timeout=1)
            except (OSError, subprocess.SubprocessError):
                pass
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            pass
    try:
        process.kill()
    except (OSError, ProcessLookupError):
        pass


def _invoke(popen, argv, *, input_data=b"", env=None, timeout=60, limit=MAX_RAW):
    return _bounded_process(argv, input_data=input_data, env=env, timeout=timeout,
                            limit=limit, popen=popen)


class _DockerCli:
    def __init__(self, popen=None, *, executable="docker", env=None):
        self._popen = popen
        self._executable = executable
        self._env = env

    def call(self, operation: str, args: list[str], *, timeout=60, data=b"", check=True):
        try:
            result = _invoke(self._popen, [self._executable, *args], input_data=data,
                             env=self._env, timeout=timeout, limit=MAX_RAW)
        except (OSError, subprocess.SubprocessError):
            raise ReceiptRefused(f"Docker {operation} unavailable") from None
        if check and result.returncode:
            raise ReceiptRefused(f"Docker {operation} failed")
        return result

    def json(self, operation: str, args: list[str]):
        try:
            return json.loads(self.call(operation, args).stdout)
        except (ValueError, RecursionError):
            raise ReceiptRefused(f"Docker {operation} returned malformed data") from None


class Docker(_DockerCli):
    """Docker CLI implementation of ``pilot_supervisor.Docker``."""
    def _container(self, ident):
        _refuse(not isinstance(ident, str) or not _ID.fullmatch(ident), "exact container ID required")
        rows = self.json("container inspect", ["inspect", "--type", "container", ident])
        _refuse(not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
                or rows[0].get("Id") != ident,
                "container inspect mismatch")
        return rows[0]

    def inspect_container(self, container_id):
        return self._container(container_id)

    def inspect_network(self, network_id):
        _refuse(not isinstance(network_id, str) or not _ID.fullmatch(network_id), "exact network ID required")
        rows = self.json("network inspect", ["network", "inspect", network_id])
        _refuse(not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
                or rows[0].get("Id") != network_id,
                "network inspect mismatch")
        return rows[0]

    def capacity(self):
        info = self.json("capacity", ["info", "--format", "{{json .}}"])
        ids = self.call("inventory", ["ps", "-q", "--no-trunc"]).stdout.decode("ascii").split()
        _refuse(any(not _ID.fullmatch(x) for x in ids), "container inventory malformed")
        rows = self.json("inventory inspect", ["inspect", *ids]) if ids else []
        verify = self.call("inventory", ["ps", "-q", "--no-trunc"]).stdout.decode("ascii").split()
        _refuse(sorted(ids) != sorted(verify) or not isinstance(rows, list) or len(rows) != len(ids),
                "container inventory changed")
        _object(info, "Docker info")
        _array(rows, "Docker inventory")
        cpus = info.get("NCPU")
        memory = info.get("MemTotal")
        _refuse(type(cpus) is not int or type(memory) is not int, "Docker capacity malformed")
        try:
            import psutil
            host_cpu = psutil.cpu_percent(interval=0.1)
            free_memory = psutil.virtual_memory().available
        except (ImportError, OSError, RuntimeError):
            # Missing host telemetry fails closed rather than inventing capacity.
            host_cpu, free_memory = float("inf"), 0
        return {"containers": rows, "cpus": cpus, "memory": memory,
                "host_cpu_percent": host_cpu, "free_memory": free_memory}

    def fast_lane_containers(self):
        raw = self.call("fast-lane inventory", ["ps", "-a", "-q", "--no-trunc",
                          "--filter", "label=io.mjobs.runner.lane=fast"]).stdout
        try:
            rows = raw.decode("ascii").split()
        except UnicodeDecodeError:
            raise ReceiptRefused("Docker inventory malformed") from None
        _refuse(any(not _ID.fullmatch(item) for item in rows) or len(set(rows)) != len(rows),
                "Docker inventory malformed")
        return len(rows)

    def image_id(self, image_id):
        _refuse(not isinstance(image_id, str) or not _IMAGE.fullmatch(image_id), "immutable image ID required")
        rows = self.json("image inspect", ["image", "inspect", image_id])
        _refuse(not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
                or rows[0].get("Id") != image_id,
                "Docker image readback mismatch")
        return rows[0]["Id"]

    def create_container(self, *, role, name, image_id, network_id, labels):
        _refuse(role not in pilot.ROLES or not _IMAGE.fullmatch(image_id), "container plan refused")
        _refuse(not _ID.fullmatch(network_id) or not isinstance(name, str)
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name), "container identity refused")
        command, cpu, memory = pilot.ROLES[role]
        argv = ["create", "--pull=never", "--name", name, "--network", network_id,
                "--read-only", "--restart=no", "--user", "1001:1001", "--entrypoint",
                pilot.ENTRYPOINT[0], "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
                "--cpus", str(cpu / 1_000_000_000), "--memory", str(memory), "--memory-swap", str(memory),
                "--pids-limit", "512", "--log-driver", "none", "--interactive"]
        for key, value in sorted(labels.items()):
            argv += ["--label", f"{key}={value}"]
        argv += [image_id, *pilot.ENTRYPOINT[1:], command]
        result = self.call("create", argv)
        ident = result.stdout.decode("ascii", "strict").strip()
        _refuse(not _ID.fullmatch(ident), "Docker create returned malformed ID")
        return ident

    def find_container_candidates(self, *, name, labels):
        _refuse(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name)
                or not isinstance(labels, dict), "container reconciliation query refused")
        args = ["ps", "-a", "-q", "--no-trunc", "--filter", "name=^/" + name + "$" ]
        for key, value in sorted(labels.items()):
            _refuse(not isinstance(key, str) or not isinstance(value, str)
                    or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", key)
                    or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value),
                    "container reconciliation labels refused")
            args += ["--filter", f"label={key}={value}"]
        try:
            rows = self.call("create reconciliation", args).stdout.decode("ascii").split()
        except UnicodeDecodeError:
            raise ReceiptRefused("Docker reconciliation malformed") from None
        _refuse(any(not _ID.fullmatch(item) for item in rows) or len(set(rows)) != len(rows),
                "Docker reconciliation malformed")
        exact = []
        for ident in rows:
            row = self._container(ident)
            if (row.get("Name") == "/" + name
                    and all((row.get("Config", {}).get("Labels") or {}).get(key) == value
                            for key, value in labels.items())):
                exact.append(ident)
        return exact

    def _start(self, ident, payload):
        _refuse(not _ID.fullmatch(ident), "exact container ID required")
        try:
            kwargs = {"stdin": subprocess.PIPE, "stdout": subprocess.DEVNULL,
                      "stderr": subprocess.DEVNULL, "env": self._env}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            p = (self._popen or subprocess.Popen)(
                [self._executable, "start", "--attach", "--interactive", ident], **kwargs)
            p.stdin.write(payload)
            p.stdin.close()
        except (OSError, ValueError, AttributeError):
            raise ReceiptRefused("Docker stdin handoff failed") from None

    def start_listener(self, container_id, stdin):
        self._start(container_id, stdin.reveal().encode("ascii"))

    def start_executor(self, container_id, stdin):
        _refuse(not isinstance(stdin, bytes) or len(stdin) > pilot.MAX_REQUEST_BYTES, "executor request refused")
        self._start(container_id, stdin)

    def container_state(self, container_id):
        row = self._container(container_id)
        state = row.get("State") or {}
        return {"Id": row["Id"], "Running": state.get("Running"),
                "ExitCode": state.get("ExitCode"), "OOMKilled": state.get("OOMKilled")}

    def observe_checkout(self, container_id):
        # The supervisor validates the returned observation against the lease.
        raw = self.copy_file(container_id, "/evidence/checkout.json", 1024 * 1024)
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError):
            raise ReceiptRefused("checkout observation malformed") from None
        _refuse(not isinstance(value, dict), "checkout observation malformed")
        return value

    def copy_file(self, container_id, path, max_bytes):
        _refuse(not _ID.fullmatch(container_id) or not isinstance(path, str)
                or not path.startswith("/") or "\0" in path or type(max_bytes) is not int
                or not 0 < max_bytes <= pilot.MAX_OUTCOME_BYTES, "file read refused")
        script = ("import base64,os,stat,sys; p=sys.argv[1]; limit=int(sys.argv[2]); "
                  "fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW); s=os.fstat(fd); "
                  "assert stat.S_ISREG(s.st_mode) and s.st_size<=limit; "
                  "data=os.read(fd,limit+1); os.close(fd); assert len(data)<=limit; "
                  "sys.stdout.write(base64.b64encode(data).decode('ascii'))")
        result = self.call("file read", ["exec", container_id, "python", "-I", "-c", script,
                                         path, str(max_bytes)])
        try:
            data = base64.b64decode(result.stdout, validate=True)
        except ValueError:
            raise ReceiptRefused("container file read malformed") from None
        _refuse(len(data) > max_bytes, "container file exceeds bound")
        return data

    def saved_log_sha256(self, container_id):
        import hashlib
        _refuse(not _ID.fullmatch(container_id), "exact container ID required")
        result = self.call("saved log read", ["logs", container_id])
        return hashlib.sha256(result.stdout + result.stderr).hexdigest()

    def remove_container(self, container_id):
        _refuse(not _ID.fullmatch(container_id), "exact container ID required")
        self.call("remove", ["rm", "-f", container_id])

    def container_exists(self, container_id):
        _refuse(not _ID.fullmatch(container_id), "exact container ID required")
        raw = self.call("container presence", ["ps", "-a", "-q", "--no-trunc", "--filter",
                          "id=" + container_id], check=False).stdout
        try:
            rows = raw.decode("ascii").split()
        except UnicodeDecodeError:
            raise ReceiptRefused("Docker presence read malformed") from None
        _refuse(len(rows) > 1 or any(not _ID.fullmatch(item) for item in rows),
                "Docker presence read malformed")
        return rows == [container_id]


class RootWriter:
    """Create/read bounded regular files as root inside an exact listener."""
    def __init__(self, popen=None, *, executable="docker", env=None):
        self._popen = popen
        self._executable = executable
        self._env = env

    def _read(self, file):
        _refuse(not _ID.fullmatch(file.container_id), "exact listener ID required")
        # File paths are fixed protocol constants; the script uses argv, never shell text.
        _refuse(file.path not in (pilot.ADMISSION_PATH, pilot.RESULT_PATH), "root file path refused")
        script = ("import base64,os,stat,sys; p=sys.argv[1]; fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW); "
                  "s=os.fstat(fd); assert stat.S_ISREG(s.st_mode) and (s.st_uid,s.st_gid,stat.S_IMODE(s.st_mode))==(0,0,0o444); "
                  "data=os.read(fd,4097); os.close(fd); assert len(data)<=4096; "
                  "sys.stdout.write(base64.b64encode(data).decode('ascii'))")
        argv = [self._executable, "exec", "--user", "0", "-i", file.container_id,
                "python", "-I", "-c", script, file.path]
        try:
            result = _invoke(self._popen, argv, env=self._env, timeout=30,
                             limit=pilot.MAX_RECORD_BYTES * 2)
        except (OSError, subprocess.SubprocessError):
            raise ReceiptRefused("root file operation unavailable") from None
        _refuse(result.returncode != 0 or len(result.stdout) > pilot.MAX_RECORD_BYTES * 2,
                "root file operation failed")
        return result.stdout

    def create(self, file):
        _refuse(not isinstance(file, pilot.RootFile), "root file contract refused")
        # Content goes through stdin; no record bytes enter argv or the environment.
        script = """import os,stat,sys,tempfile
p=sys.argv[1]
d=os.path.dirname(p)
st=os.lstat(d)
assert stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)
fd,tmp=tempfile.mkstemp(prefix='.b1-record-',dir=d)
try:
 os.fchown(fd,0,0)
 os.fchmod(fd,0o444)
 data=sys.stdin.buffer.read(4097)
 assert 0<len(data)<=4096
 view=memoryview(data)
 while view:
  written=os.write(fd,view)
  assert written>0
  view=view[written:]
 os.fsync(fd)
 os.close(fd)
 fd=-1
 os.link(tmp,p,follow_symlinks=False)
 dfd=os.open(d,os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
 try: os.fsync(dfd)
 finally: os.close(dfd)
finally:
 if fd>=0: os.close(fd)
 try: os.unlink(tmp)
 except FileNotFoundError: pass
"""
        argv = [self._executable, "exec", "--user", "0", "-i", file.container_id,
                "python", "-I", "-c", script, file.path]
        try:
            result = _invoke(self._popen, argv, input_data=file.content, env=self._env,
                             timeout=30, limit=pilot.MAX_RECORD_BYTES * 2)
        except (OSError, subprocess.SubprocessError):
            raise ReceiptRefused("root file create unavailable") from None
        _refuse(result.returncode != 0, "root file create failed")

    def read(self, container_id, path):
        file = pilot.RootFile(container_id, path, b"x")
        raw = self._read(file)
        try:
            content = base64.b64decode(raw, validate=True)
        except ValueError:
            raise ReceiptRefused("root file read malformed") from None
        return pilot.RootFile(container_id, path, content)


class GitHub:
    """Bounded gh API caller. Mutating methods exist only for explicit supervisor calls."""
    def __init__(self, auth_config: Path, popen=None, *, executable="gh", env=None):
        self.auth_config = self._auth_dir(auth_config)
        self._popen = popen
        self._executable = executable
        self._base_env = env

    @staticmethod
    def _auth_dir(path):
        requested = Path(path)
        _refuse(not requested.is_absolute(), "pinned GitHub auth directory must be absolute")
        junction = getattr(os.path, "isjunction", None)
        _refuse(any(part.is_symlink() or bool(junction and junction(part))
                    for part in (requested, *requested.parents)), "GitHub auth path refused")
        resolved = requested.resolve()
        _refuse(not resolved.is_dir() or resolved == Path.cwd().resolve()
                or resolved.is_relative_to(Path.cwd().resolve()), "pinned GitHub auth directory unavailable")
        return resolved

    def _environment(self):
        _refuse(self._auth_dir(self.auth_config) != self.auth_config,
                "pinned GitHub auth path changed")
        # gh reads credentials only from this explicitly supplied config directory.
        env = {"GH_CONFIG_DIR": str(self.auth_config), "GH_PROMPT_DISABLED": "1"}
        if self._base_env is not None:
            env.update(self._base_env)
        else:
            for key in ("PATH", "SYSTEMROOT", "WINDIR"):
                if key in os.environ:
                    env[key] = os.environ[key]
        return env

    def _call(self, operation, path, *, method="GET", body=None, raw=False, limit=MAX_JSON):
        argv = [self._executable, "api", "--hostname", "github.com", "--method", method, path]
        payload = b""
        if body is not None:
            argv += ["--input", "-"]
            payload = json.dumps(body, allow_nan=False, separators=(",", ":")).encode()
        try:
            result = _invoke(self._popen, argv, input_data=payload,
                             env=self._environment(), timeout=60, limit=limit)
        except (OSError, subprocess.SubprocessError):
            raise ReceiptRefused(f"GitHub {operation} unavailable") from None
        _refuse(result.returncode != 0 or len(result.stdout) > limit, f"GitHub {operation} failed")
        if raw:
            return result.stdout
        try:
            decoded = json.loads(result.stdout) if result.stdout.strip() else None
            if decoded is not None and not isinstance(decoded, (dict, list)):
                raise ValueError("unexpected root type")
            return decoded
        except (ValueError, RecursionError):
            raise ReceiptRefused(f"GitHub {operation} returned malformed data") from None

    def _pages(self, operation, path, field):
        found = []
        total = None
        sep = "&" if "?" in path else "?"
        for page in range(1, 6):
            body = self._call(operation, f"{path}{sep}per_page=100&page={page}")
            _refuse(not isinstance(body, dict) or not isinstance(body.get(field), list)
                    or any(not isinstance(row, dict) for row in body[field])
                    or type(body.get("total_count")) is not int, f"GitHub {operation} malformed")
            _refuse(body["total_count"] < 0 or (total is not None and total != body["total_count"]),
                    f"GitHub {operation} count changed")
            total = body["total_count"]
            found.extend(body[field])
            _refuse(len(found) > total, f"GitHub {operation} count inconsistent")
            if len(found) >= body["total_count"]:
                return found
            if not body[field]:
                break
        raise ReceiptRefused(f"GitHub {operation} listing incomplete")

    def main_sha(self):
        row = _object(self._call("main read", f"{API}/git/ref/heads/main"), "GitHub main read")
        obj = _object(row.get("object"), "GitHub main read object")
        sha = obj.get("sha")
        _refuse(not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha), "GitHub main read malformed")
        return sha

    def _runners(self):
        return self._pages("runner list", f"{API}/actions/runners", "runners")

    def fast_lane_runners(self):
        count = 0
        for runner in self._runners():
            _object(runner, "GitHub runner row")
            labels = runner.get("labels") or []
            _array(labels, "GitHub runner labels")
            names = [item.get("name") for item in labels]
            _refuse(any(not isinstance(name, str) for name in names), "GitHub runner label malformed")
            runner_name = runner.get("name")
            _refuse(not isinstance(runner_name, str), "GitHub runner name malformed")
            if "fast" in runner_name.lower() or any("fast" in item.lower() for item in names):
                count += 1
        return count

    def pilot_runners(self):
        count = 0
        for runner in self._runners():
            _object(runner, "GitHub runner row")
            labels = _array(runner.get("labels"), "GitHub runner labels")
            names = [label.get("name") for label in labels]
            _refuse(any(not isinstance(name, str) for name in names), "GitHub runner label malformed")
            count += int("mjobs-b1-pilot" in names)
        return count

    def run(self, run_id):
        _refuse(type(run_id) is not int or run_id <= 0, "run ID refused")
        return _object(self._call("run read", f"{API}/actions/runs/{run_id}"), "GitHub run")

    def file_at(self, path, ref):
        _refuse(path != gates.WORKFLOW_PATH or not re.fullmatch(r"[0-9a-f]{40}", ref), "workflow ref refused")
        encoded = "/".join(__import__("urllib.parse", fromlist=["quote"]).quote(p, safe="") for p in path.split("/"))
        body = _object(self._call("workflow read", f"{API}/contents/{encoded}?ref={ref}"),
                       "GitHub workflow response")
        try:
            content = body["content"]
            _refuse(not isinstance(content, str), "GitHub workflow content malformed")
            data = base64.b64decode("".join(content.split()), validate=True)
        except (KeyError, TypeError, ValueError):
            raise ReceiptRefused("GitHub workflow read malformed") from None
        return data

    def generate_jitconfig(self, *, name, runner_group_id, labels):
        _refuse(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name)
                or type(runner_group_id) is not int or runner_group_id <= 0
                or not isinstance(labels, list) or any(not isinstance(x, str) for x in labels),
                "runner registration refused")
        body = self._call("JIT registration", f"{API}/actions/runners/generate-jitconfig", method="POST",
                          body={"name": name, "runner_group_id": runner_group_id,
                                "labels": labels, "work_folder": "_work"})
        try:
            _object(body, "GitHub JIT response")
            runner = _object(body.get("runner"), "GitHub JIT runner")
            rid, secret = runner["id"], body["encoded_jit_config"]
        except (KeyError, TypeError):
            raise ReceiptRefused("GitHub JIT response malformed") from None
        _refuse(type(rid) is not int or rid <= 0 or runner.get("name") != name
                or not isinstance(secret, str) or not re.fullmatch(r"[A-Za-z0-9+/=]{16,65536}", secret),
                "GitHub JIT response malformed")
        return rid, pilot.Secret(secret)

    def runner(self, runner_id):
        _refuse(type(runner_id) is not int or runner_id <= 0, "runner ID refused")
        return _object(self._call("runner read", f"{API}/actions/runners/{runner_id}"),
                       "GitHub runner")

    def runners_named(self, name):
        _refuse(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name),
                "runner reconciliation query refused")
        rows = self._runners()
        exact = []
        for row in rows:
            _object(row, "GitHub runner row")
            if row.get("name") == name:
                _refuse(type(row.get("id")) is not int or row["id"] <= 0,
                        "GitHub runner reconciliation malformed")
                exact.append(row)
        return exact

    def jobs(self, run_id, run_attempt):
        _refuse(type(run_id) is not int or run_id <= 0 or type(run_attempt) is not int or run_attempt <= 0,
                "job identity refused")
        return self._pages("job list", f"{API}/actions/runs/{run_id}/attempts/{run_attempt}/jobs", "jobs")

    def artifacts(self, run_id, name):
        _refuse(type(run_id) is not int or run_id <= 0 or not isinstance(name, str), "artifact query refused")
        return {"artifacts": [x for x in self._pages("artifact list", f"{API}/actions/runs/{run_id}/artifacts", "artifacts")
                              if x.get("name") == name]}

    def download_artifact(self, artifact_id, max_bytes):
        _refuse(type(artifact_id) is not int or artifact_id <= 0 or type(max_bytes) is not int
                or not 0 < max_bytes <= MAX_RAW, "artifact download refused")
        return self._call("artifact download", f"{API}/actions/artifacts/{artifact_id}/zip", raw=True, limit=max_bytes)

    def job_log_sha256(self, job_id):
        import hashlib
        _refuse(type(job_id) is not int or job_id <= 0, "job ID refused")
        return hashlib.sha256(self._call("job log read", f"{API}/actions/jobs/{job_id}/logs", raw=True, limit=MAX_RAW)).hexdigest()

    def delete_runner(self, runner_id):
        _refuse(type(runner_id) is not int or runner_id <= 0, "runner ID refused")
        self._call("runner delete", f"{API}/actions/runners/{runner_id}", method="DELETE")

    def runner_status(self, runner_id):
        _refuse(type(runner_id) is not int or runner_id <= 0, "runner ID refused")
        argv = [self._executable, "api", "--hostname", "github.com", "--include", "--method", "GET",
                f"{API}/actions/runners/{runner_id}"]
        try:
            result = _invoke(self._popen, argv, env=self._environment(),
                             timeout=60, limit=8192)
        except (OSError, subprocess.SubprocessError):
            raise ReceiptRefused("GitHub runner status unavailable") from None
        match = re.search(rb"(?im)^HTTP/\d(?:\.\d)?\s+(\d{3})\b", result.stdout[:8192])
        _refuse(match is None, "GitHub runner status malformed")
        status = int(match.group(1))
        _refuse(status not in (200, 404), "GitHub runner status refused")
        _refuse((status == 200) != (result.returncode == 0), "GitHub runner status inconsistent")
        return status


class Journal:
    """Append-only, fsynced JSONL lease journal, stored outside the checkout."""
    def __init__(self, path: Path):
        requested = Path(path)
        _refuse(not requested.is_absolute(), "journal path must be absolute")
        junction = getattr(os.path, "isjunction", None)
        _refuse(any(part.is_symlink() or bool(junction and junction(part))
                    for part in (requested, *requested.parents)), "journal linked path refused")
        self.path = requested.resolve(strict=False)
        repository = Path.cwd().resolve()
        _refuse(self.path == repository or self.path.is_relative_to(repository), "journal must be outside repository")
        self._check_path()

    def _check_path(self):
        junction = getattr(os.path, "isjunction", None)
        for path in (self.path, self.path.with_name(self.path.name + ".lock"), *self.path.parents):
            _refuse(path.is_symlink() or bool(junction and junction(path)), "journal linked path refused")
        _refuse(self.path.resolve(strict=False) != self.path or not self.path.parent.is_dir(),
                "journal path changed or parent missing")

    @contextlib.contextmanager
    def _lock(self):
        self._check_path()
        lock_path = self.path.with_name(self.path.name + ".lock")
        fd = None
        try:
            fd = _secure_open(lock_path, os.O_RDWR, creation="open_always", mode=0o600)
            info = os.fstat(fd)
            _refuse(not stat.S_ISREG(info.st_mode), "journal lock is not regular")
            if info.st_size == 0:
                os.write(fd, b"\0")
                os.fsync(fd)
            os.lseek(fd, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt
                deadline = time.monotonic() + 30
                while True:
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.01)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX)
        except ReceiptRefused:
            if fd is not None:
                os.close(fd)
            raise
        except (OSError, ImportError):
            if fd is not None:
                os.close(fd)
            raise ReceiptRefused("journal lock unavailable") from None
        try:
            self._check_path()
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _open_existing(self):
        try:
            fd = _secure_open(self.path, os.O_RDONLY)
        except FileNotFoundError:
            return None
        except OSError:
            raise ReceiptRefused("journal open failed") from None
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            raise ReceiptRefused("journal is not regular")
        try:
            target = self.path.stat(follow_symlinks=False)
        except OSError:
            os.close(fd)
            raise ReceiptRefused("journal path changed") from None
        if (info.st_dev, info.st_ino) != (target.st_dev, target.st_ino):
            os.close(fd)
            raise ReceiptRefused("journal path changed")
        return fd

    def _read_locked(self):
        try:
            fd = self._open_existing()
        except OSError:
            raise ReceiptRefused("journal open failed") from None
        if fd is None:
            return []
        try:
            chunks = bytearray()
            while len(chunks) <= 16 * 1024 * 1024:
                data = os.read(fd, min(65536, 16 * 1024 * 1024 + 1 - len(chunks)))
                if not data:
                    break
                chunks.extend(data)
            raw = bytes(chunks)
            _refuse(len(raw) > 16 * 1024 * 1024, "journal too large")
            if raw and not raw.endswith(b"\n"):
                raise ValueError
            rows = [json.loads(line) for line in raw.splitlines()]
        except (OSError, ValueError, RecursionError):
            raise ReceiptRefused("journal unreadable or corrupt") from None
        finally:
            os.close(fd)
        _refuse(any(not isinstance(x, dict) or not isinstance(x.get("event"), str) for x in rows),
                "journal row malformed")
        return rows

    def unresolved(self):
        with self._lock():
            return self._unresolved_locked()

    def _unresolved_locked(self):
        opened = set()
        for row in self._read_locked():
            generation = row.get("generation")
            _refuse(not isinstance(generation, str), "journal generation missing")
            if row["event"] == "opened":
                _refuse(generation in opened, "duplicate open journal generation")
                opened.add(generation)
            elif row["event"] == "closed":
                _refuse(generation not in opened, "journal close without open")
                opened.remove(generation)
        return bool(opened)

    def append(self, event):
        _refuse(not isinstance(event, dict) or not isinstance(event.get("event"), str), "journal event refused")
        try:
            data = json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii") + b"\n"
            _refuse(len(data) > 8192, "journal event too large")
            with self._lock():
                if not self.path.exists():
                    self._create_durable(data)
                    return
                fd = _secure_open(self.path, os.O_RDWR, append=True)
                info = os.fstat(fd)
                try:
                    _refuse(not stat.S_ISREG(info.st_mode), "journal is not regular")
                    target = self.path.stat(follow_symlinks=False)
                    _refuse((info.st_dev, info.st_ino) != (target.st_dev, target.st_ino),
                            "journal path changed")
                except BaseException:
                    os.close(fd)
                    raise
                start = os.lseek(fd, 0, os.SEEK_END)
                try:
                    view = memoryview(data)
                    while view:
                        written = os.write(fd, view)
                        _refuse(written <= 0, "journal short write")
                        view = view[written:]
                    os.fsync(fd)
                except BaseException:
                    os.ftruncate(fd, start)
                    os.fsync(fd)
                    raise
                finally:
                    os.close(fd)
        except (OSError, TypeError, ValueError):
            raise ReceiptRefused("journal append failed") from None

    def _create_durable(self, data):
        fd, temporary = tempfile.mkstemp(prefix=".b1-journal-", dir=self.path.parent)
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                _refuse(written <= 0, "journal short write")
                view = view[written:]
            os.fsync(fd)
            os.close(fd)
            fd = -1
            if os.name == "nt":
                from ctypes import wintypes
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                move = kernel32.MoveFileExW
                move.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
                move.restype = wintypes.BOOL
                _refuse(not move(temporary, str(self.path), 0x8), "journal durable create failed")
                temporary = ""
            else:
                os.link(temporary, self.path, follow_symlinks=False)
                dir_fd = os.open(self.path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        finally:
            if fd >= 0:
                os.close(fd)
            if temporary:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass


class Clock:
    def now(self):
        return time.time()

    def sleep(self, seconds):
        time.sleep(seconds)
