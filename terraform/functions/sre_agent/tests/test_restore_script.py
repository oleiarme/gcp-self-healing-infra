"""scripts/restore_n8n_db.sh must never lose the live database.

Why: the old restore commands ran psql without ON_ERROR_STOP, so a broken
restore looked like a good one, and nothing checked the n8n version before the
swap: n8n 2 would upgrade a restored n8n 1 database at once.
`docker` and `systemctl` are replaced by stubs that write down every call.
"""

import gzip
import os
import subprocess
from pathlib import Path

import pytest

# POSIX only: there is no flock on Windows.
fcntl = pytest.importorskip("fcntl")

SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "restore_n8n_db.sh"

DOCKER = r"""#!/bin/bash
echo "docker $*" >> "$CALLS"
case "$*" in
  inspect*org.opencontainers.image.version*) echo "$VERSION" ;;
  inspect*) echo "repo/n8n:1.123.113-6370393e" ;;
  *"datname = 'n8n_restored'"*) echo "$HAS_RESTORED" ;;
  *"datname = 'n8n_before_restore'"*) echo "$HAS_PREVIOUS" ;;
  *"-d n8n_loading") cat > "$RESTORED_SQL"; exit "$RESTORE_RC" ;;
esac
"""
SYSTEMCTL = '#!/bin/bash\n[ "$2" = "$BUSY_UNIT" ] && echo activating || echo inactive\n'

DUMP = r"""CREATE ROLE n8n;
\connect template1
SELECT 'template1';
\connect n8n
CREATE TABLE public.workflow_entity (name text);
COPY public.workflow_entity (name) FROM stdin;
\\connect postgres
\.
\connect postgres
SELECT 'postgres';
-- PostgreSQL database cluster dump complete
"""


@pytest.fixture
def run(tmp_path):
    for name, body in (("docker", DOCKER), ("systemctl", SYSTEMCTL)):
        (tmp_path / name).write_text(body, encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    calls = tmp_path / "calls"
    calls.write_text("", encoding="utf-8")

    def _run(*args, restore_rc=0, version="1.123.113", busy_unit="", restored=0, previous=0):
        env = {
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(calls),
            "RESTORED_SQL": str(tmp_path / "restored.sql"),
            "RESTORE_RC": str(restore_rc),
            "VERSION": version,
            "RESTORE_LOCK": str(tmp_path / "lock"),
            "BUSY_UNIT": busy_unit,
            "HAS_RESTORED": str(restored),
            "HAS_PREVIOUS": str(previous),
        }
        proc = subprocess.run(
            ["bash", str(SCRIPT), *map(str, args)], env=env, capture_output=True, text=True, check=False
        )
        return proc, calls.read_text(encoding="utf-8")

    return _run


@pytest.fixture
def dump(tmp_path):
    path = tmp_path / "backup.sql.gz"
    path.write_bytes(gzip.compress(DUMP.encode()))
    return path


def test_load_restores_only_the_n8n_part_and_leaves_the_live_database(run, dump, tmp_path):
    proc, calls = run("load", dump)
    assert proc.returncode == 0, proc.stderr
    sql = (tmp_path / "restored.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE public.workflow_entity" in sql
    assert "\\\\connect postgres" in sql, "a data row was taken for a command"
    assert "ROLE" not in sql and "template1" not in sql and "SELECT 'postgres'" not in sql
    assert "RENAME TO n8n_restored" in calls
    assert "ON_ERROR_STOP=1" in calls
    assert "ALTER DATABASE n8n RENAME" not in calls and "docker stop" not in calls


def test_failed_load_is_not_marked_as_restored(run, dump):
    proc, calls = run("load", dump, restore_rc=3)
    assert proc.returncode != 0
    assert "RENAME" not in calls
    assert calls.rstrip().endswith("DROP DATABASE IF EXISTS n8n_loading"), "the partial copy is left behind"


def test_incomplete_dump_is_refused_before_any_sql(run, tmp_path):
    path = tmp_path / "cut.sql.gz"
    path.write_bytes(gzip.compress(DUMP.rsplit("--", 1)[0].encode()))
    proc, calls = run("load", path)
    assert proc.returncode != 0
    assert calls == ""


@pytest.mark.parametrize(
    "kwargs",
    [
        {"version": "2.50.21"},  # the image tag still says 1.123.113
        {"version": ""},
        {"busy_unit": "cloud-final.service"},
        {"restored": 0},
        {"previous": 1},
    ],
)
def test_swap_refuses_without_touching_anything(run, kwargs):
    proc, calls = run("swap", "1.123.113", **{"restored": 1, **kwargs})
    assert proc.returncode != 0
    assert "RENAME" not in calls and "docker stop" not in calls and "docker start" not in calls


def test_swap_keeps_the_previous_database(run):
    proc, calls = run("swap", "1.123.113", restored=1)
    assert proc.returncode == 0, proc.stderr
    # Both names in one SQL string: psql runs it as one transaction.
    rename = "ALTER DATABASE n8n RENAME TO n8n_before_restore; ALTER DATABASE n8n_restored RENAME TO n8n"
    steps = ("docker stop", rename, "docker start")
    order = [calls.index(step) for step in steps]
    assert order == sorted(order)
    assert "DROP" not in calls


def test_swap_again_after_a_failed_start_only_starts_n8n(run):
    proc, calls = run("swap", "1.123.113", restored=0, previous=1)
    assert proc.returncode == 0, proc.stderr
    assert "docker start" in calls and "RENAME" not in calls


@pytest.mark.parametrize("state", [{"previous": 1}, {"restored": 1}])
def test_load_refuses_while_another_copy_is_kept(run, dump, state):
    proc, calls = run("load", dump, **state)
    assert proc.returncode != 0
    assert "DROP" not in calls and "CREATE" not in calls


def test_cancel_keeps_the_previous_database_and_clean_keeps_the_loaded_one(run):
    _, calls = run("cancel")
    assert "DROP DATABASE IF EXISTS n8n_restored" in calls and "n8n_before_restore" not in calls
    _, calls = run("clean")
    assert calls.count("DROP DATABASE IF EXISTS n8n_restored") == 1
    assert "DROP DATABASE IF EXISTS n8n_before_restore" in calls


def test_only_one_restore_runs_at_a_time(run, tmp_path):
    with (tmp_path / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        proc, calls = run("swap", "1.123.113")
    assert proc.returncode != 0
    assert calls == ""
