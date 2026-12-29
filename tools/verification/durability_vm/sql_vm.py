"""Synthetic guest-only SQL crash probe, using a private peer-authenticated DB."""
from pathlib import Path
import sqlite3
import subprocess
import sys
import time


def pg(sql):
    return subprocess.check_output(
        ["psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-d", "mjobs_test_008", "-c", sql],
        text=True, timeout=15,
    ).strip()


def rows(db):
    return db.execute("select id from proof order by id").fetchall()


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions required")
    mode = sys.argv[1]
    path = Path("proof.db")
    if mode == "write":
        assert not path.exists()
        assert pg("show fsync") == pg("show synchronous_commit") == "on"
        pg("create table proof(id integer primary key); insert into proof values(1)")
        db = sqlite3.connect(path)
        assert db.execute("pragma journal_mode=WAL").fetchone() == ("wal",)
        db.execute("pragma synchronous=FULL")
        db.execute("create table proof(id integer primary key)")
        db.execute("insert into proof values(1)")
        db.commit()
        assert rows(db) == [(1,)] and pg("select id from proof") == "1"
        db.execute("pragma cache_size=8")
        db.execute("insert into proof values(2)")
        db.execute("create table workload(payload blob)")
        with subprocess.Popen(["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "mjobs_test_008"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            proc.stdin.write("begin; insert into proof values(2); select count(*) from proof;\n")
            proc.stdin.flush()
            assert proc.stdout.readline().strip() == "2"
            assert pg("select id from proof") == "1"
            print("HOLD both transactions open; 1 committed, 2 uncommitted", flush=True)
            for _ in range(600):
                db.execute("insert into workload values(randomblob(65536))")
                proc.stdin.write("update proof set id=2 where id=2;\n")
                proc.stdin.flush()
                time.sleep(0.05)
            raise TimeoutError("missed cut")
    elif mode == "read":
        assert path.is_file()
        db = sqlite3.connect(path)
        assert db.execute("pragma integrity_check").fetchall() == [("ok",)]
        assert rows(db) == [(1,)]
        assert db.execute("pragma wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        assert pg("select id from proof order by id") == "1"
        subprocess.run(["pg_amcheck", "--database=mjobs_test_008", "--install-missing"],
                       check=True, timeout=30)
        print("SQLite integrity and checkpoint OK, pg_amcheck OK, only 1 visible in both")
    else:
        raise ValueError(mode)
