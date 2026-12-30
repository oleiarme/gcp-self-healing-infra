"""Tests for the one-time Postgres 15 to 17 move in scripts/startup_cos.sh.

Why: Postgres 17 cannot open a Postgres 15 data directory. If the boot script
started 17 on an empty directory while the old data exists, n8n would come up
empty and the nightly backup would save that. If a half-finished or different
copy got the final name, the next boot would treat it as the real database.
"""

import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")

needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")


def _startup() -> str:
    with open(os.path.join(ROOT, "scripts", "startup_cos.sh"), encoding="utf-8") as f:
        return f.read()


def _step() -> str:
    """Step 9.6 as Terraform renders it."""
    m = re.search(r"^PG15_IMAGE=.*?(?=^# =+\n# 10\. Start services)", _startup(), re.DOTALL | re.MULTILINE)
    assert m is not None, "step 9.6 not found in startup_cos.sh"
    text = m.group(0).replace("$${", "${").replace("%%{", "%{")
    return text.replace("${db_user}", "n8n").replace("${db_name}", "n8n")


def _boot(tmp_path, stubs: str = ""):
    functions, main = re.split(r'(?=^if \[ ! -f "\$PG_NEW_DIR/PG_VERSION" \])', _step(), maxsplit=1, flags=re.MULTILINE)
    script = f"""set -e -o pipefail
DATA_DIR="{tmp_path}"; PG_OLD_DIR="$DATA_DIR/postgres"; PG_NEW_DIR="$DATA_DIR/postgres17"
DB_PASSWORD=x; POSTGRES_TARGET=postgres:17
log_step() {{ echo "$1"; }}
startup_failed() {{ echo "CRITICAL: startup failed: $1"; exit 1; }}
pull_image() {{ :; }}
docker() {{ :; }}
timeout() {{ :; }}
chown() {{ :; }}
{functions}
{stubs}
{main}
echo BOOT_CONTINUES
"""
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    return proc.returncode, proc.stdout + proc.stderr


def _old_data(tmp_path):
    (tmp_path / "postgres").mkdir()
    (tmp_path / "postgres" / "PG_VERSION").write_text("15\n")


SAME = "pg_move_snapshot() { echo 'public.workflow_entity|4|1'; }"
DIFFERENT = "pg_move_snapshot() { echo \"public.workflow_entity|4|$1\"; }"
UNREADABLE = "pg_move_snapshot() { return 1; }"
EMPTY = "pg_move_snapshot() { :; }"


@needs_bash
def test_matching_copy_gets_the_final_name_and_old_data_stays(tmp_path):
    _old_data(tmp_path)
    rc, out = _boot(tmp_path, SAME)
    assert rc == 0 and "BOOT_CONTINUES" in out, out
    assert (tmp_path / "postgres17").is_dir()
    assert (tmp_path / "postgres" / "PG_VERSION").read_text() == "15\n"


@needs_bash
@pytest.mark.parametrize("snapshot", [DIFFERENT, UNREADABLE, EMPTY], ids=["different", "unreadable", "empty"])
def test_unproven_copy_stops_the_boot_and_is_never_published(tmp_path, snapshot):
    _old_data(tmp_path)
    rc, out = _boot(tmp_path, snapshot)
    assert rc == 1 and "CRITICAL: startup failed" in out, out
    assert not (tmp_path / "postgres17").exists()
    assert (tmp_path / "postgres" / "PG_VERSION").exists()


@needs_bash
def test_failed_restore_stops_the_boot(tmp_path):
    _old_data(tmp_path)
    rc, out = _boot(tmp_path, SAME + "\ntimeout() { return 1; }")
    assert rc == 1 and "dump or restore failed" in out, out
    assert not (tmp_path / "postgres17").exists()


@needs_bash
@pytest.mark.parametrize("already_moved", [True, False], ids=["already-moved", "new-disk"])
def test_no_move_when_there_is_nothing_to_move(tmp_path, already_moved):
    if already_moved:
        _old_data(tmp_path)
        (tmp_path / "postgres17").mkdir()
        (tmp_path / "postgres17" / "PG_VERSION").write_text("17\n")
    rc, out = _boot(tmp_path, "pg_move() { echo MOVED; }")
    assert rc == 0 and "MOVED" not in out, out
    assert (tmp_path / "postgres17").is_dir()


def test_move_runs_before_postgres_starts():
    text = _startup()
    assert text.index("if ! pg_move; then") < text.index("$COMPOSE_CMD up -d postgres")


def test_move_never_deletes_directories():
    assert not re.search(r"^\s*[^#\n]*\b(rm\s+-|rmdir\b)", _step(), re.MULTILINE)


def test_old_image_is_pinned_and_both_compose_copies_use_the_new_directory():
    assert re.search(r'^PG15_IMAGE="docker\.io/library/postgres:15-alpine@sha256:[0-9a-f]{64}"$', _step(), re.MULTILINE)
    with open(os.path.join(ROOT, "scripts", "docker-compose.cos.yml"), encoding="utf-8") as f:
        compose = f.read()
    for text in (compose, _startup()):
        assert "{DATA_DIR}/postgres17:/var/lib/postgresql/data" in text
        assert "{DATA_DIR}/postgres:/var/lib/postgresql/data" not in text
