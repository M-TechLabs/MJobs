"""Drop a dedicated pseudoterminal after an acknowledged synthetic checkpoint."""
import os
import pty
import signal
import subprocess
import sys


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions required")
    pid, master = pty.fork()
    if not pid:
        subprocess.run([sys.executable, "journal_retry.py", "check", "10"], check=True)
        print("TERMINAL_READY", flush=True)
        signal.pause()
        os._exit(1)
    data = b""
    while b"TERMINAL_READY" not in data:
        chunk = os.read(master, 4096)
        assert chunk
        data += chunk
    os.close(master)
    child, status = os.waitpid(pid, 0)
    assert child == pid and os.waitstatus_to_exitcode(status) == -signal.SIGHUP
    print("PTY hangup SIGHUP after vm-010")
