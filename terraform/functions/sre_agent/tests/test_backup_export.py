"""n8n-backup.sh reads the workflows with SQL and must never ship an incomplete set.

Why: the SQL names n8n's columns, so an upgrade, a dead Postgres or a short
answer has to end in the slower `n8n export:workflow`, not in a partial archive.
`docker`, `curl` and `awk` are replaced by stubs (COS runs mawk in sandbox mode,
where `> file` fails); bash, tar and flock are real.
"""

import os
import re
import subprocess
import tarfile
from pathlib import Path

import pytest

# POSIX only: there is no flock on Windows.
fcntl = pytest.importorskip("fcntl")

ROOT = Path(__file__).resolve().parents[4]
STARTUP = (ROOT / "scripts" / "startup_cos.sh").read_text(encoding="utf-8")

DOCKER = r"""#!/bin/bash
echo "docker $*" >> "$T/calls"
case "$*" in
  ps*service=postgres*) echo pg ;;
  ps*service=n8n*) echo "$N8N_ID" ;;
  *pg_dumpall*) echo "CREATE TABLE workflow_entity" ;;
  *psql*) cat > "$T/query.sql"; cat "$T/psql.out"; exit "$PSQL_RC" ;;
  *export:workflow*) printf 'from-cli'; exit "$CLI_RC" ;;
esac
"""
CURL = r"""#!/bin/bash
file="" data="" url="${!#}"
while [ $# -gt 0 ]; do
  case "$1" in -T) file=$2 ;; -d) data=$2 ;; esac
  shift
done
if [ -n "$file" ]; then cp "$file" "$T/up/${url##*name=}"; printf 200
elif [ -n "$data" ]; then echo "$data" >> "$T/log"
else echo '{"access_token":"t"}'; fi
"""
AWK = r"""#!/bin/bash
echo "awk: run time error: redirection not allowed in sandbox mode" >&2
exit 2
"""


@pytest.fixture
def backup(tmp_path):
    body = re.search(r"<<'BACKUPSCRIPT'[^\n]*\n(.*?)\nBACKUPSCRIPT\n", STARTUP, re.S).group(1)
    body = re.sub(r"(?<!\$)\$\{(db_user|db_name|BACKUP_BUCKET_NAME)\}", "n8n", body)
    body = body.replace("$${", "${").replace("%%{", "%{")
    body = body.replace("/var/lib/docker/compose/n8n", str(tmp_path)).replace("/run/n8n-db.lock", str(tmp_path / "lock"))
    # Do not wait five minutes for a lock the test holds.
    body = body.replace("flock -w 300 9", "flock -n 9")
    (tmp_path / "backup.sh").write_text(body, encoding="utf-8")
    for name, stub in (("docker", DOCKER), ("curl", CURL), ("awk", AWK)):
        (tmp_path / name).write_text(stub, encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    (tmp_path / "up").mkdir()

    def _run(psql_out, psql_rc=0, cli_rc=0, n8n_id="app"):
        (tmp_path / "psql.out").write_text(psql_out, encoding="utf-8")
        env = {
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "T": str(tmp_path),
            "PSQL_RC": str(psql_rc),
            "CLI_RC": str(cli_rc),
            "N8N_ID": n8n_id,
        }
        proc = subprocess.run(
            ["bash", str(tmp_path / "backup.sh")], env=env, capture_output=True, text=True, check=False
        )
        archives = list((tmp_path / "up").glob("workflows-*.tar.gz"))
        return proc, archives, (tmp_path / "log").read_text(encoding="utf-8"), (tmp_path / "calls").read_text()

    return _run


def test_workflows_come_from_sql_byte_for_byte(backup):
    # Longer than the 8 KiB that some awk builds allow in printf.
    big = '{"code":"a\\n\\tb \\\\ \\" ёж 😀","pad":"' + "x" * 100_000 + '"}'
    names = ["wf1", "-rf", "имя с пробелом $(id) * 'q'", "a\\tb"]
    proc, archives, log, calls = backup(f"{len(names)}\n" + "".join(f"{n}\t{big}\n" for n in names))

    assert proc.returncode == 0, proc.stderr
    with tarfile.open(archives[0]) as tar:
        files = {m.name.removeprefix("./"): tar.extractfile(m).read() for m in tar if m.isfile()}
    assert files == {f"{n}.json": (big + "\n").encode() for n in names}
    assert "(workflows via SQL)" in log
    assert "export:workflow" not in calls


@pytest.mark.parametrize(
    ("psql_out", "psql_rc", "reason"),
    [
        ("", 0, "no output from psql"),  # changed schema: the query prints nothing
        ("0\n", 0, "zero workflows"),  # no workflows
        ("abc\na\t{}\n", 0, "non-numeric row count"),  # non-numeric count
        ("2\na\t{}\n", 2, "row count mismatch"),  # Postgres died half-way
        ("1\na\t{}\n", 3, "psql pipeline failed (workflows_sql=0, psql=3)"),  # SQL error with a complete-looking answer
        ("3\na\t{}\nb\t{}\n", 0, "row count mismatch"),  # fewer files than workflows
        ("1\na\t{}\nb\t{}\n", 0, "row count mismatch"),  # more files than workflows
        ("2\na\t{}\na\t{}\n", 0, "duplicate workflow name"),  # one file would overwrite another
        ("1\n../escape\t{}\n", 0, "unsafe workflow name"),  # a name must not leave the folder
        ("1\na/../../escape\t{}\n", 0, "unsafe workflow name"),  # slash guard independent of leading dot
        ("1\n.hidden\t{}\n", 0, "unsafe workflow name"),  # hidden file skipped by import
        ("1\n\t{}\n", 0, "unsafe workflow name"),  # empty name
        ("1\na\t\n", 0, "empty workflow body"),  # empty body
        ("1\nno-tab\n", 0, "missing tab separator"),
        ("1\na\t{}", 0, "truncated final line"),  # truncated line without trailing newline
        ("1\na\t{}\nextra", 0, "truncated final line"),  # trailing partial line after valid rows
    ],
)
def test_any_doubt_falls_back_to_the_n8n_export(backup, tmp_path, psql_out, psql_rc, reason):
    proc, archives, log, _ = backup(psql_out, psql_rc=psql_rc)

    assert proc.returncode == 0, proc.stderr
    assert [a.read_bytes() for a in archives] == [b"from-cli"]
    assert "(workflows via n8n CLI)" in log
    assert f"sql_export: {reason}" in proc.stderr
    assert not list(tmp_path.rglob("escape.json"))


def test_both_ways_failing_is_reported(backup):
    proc, archives, log, _ = backup("", psql_rc=2, cli_rc=1)

    assert proc.returncode == 1
    assert not archives
    assert "CRITICAL: n8n backup failed - n8n export:workflow failed" in log


def test_a_running_restore_keeps_sql_away_from_the_database(backup, tmp_path):
    with open(tmp_path / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        proc, _, log, calls = backup("1\na\t{}\n")

    assert proc.returncode == 1
    assert "psql" not in calls
    assert "a database restore is running" in log


def test_a_stopped_n8n_is_still_a_failure(backup):
    proc, archives, log, calls = backup("1\na\t{}\n", n8n_id="")

    assert proc.returncode == 1
    assert not archives
    assert "psql" not in calls
    assert "n8n container is not running" in log


def test_export_sql_allows_upgraded_is_disposable_and_warns_on_mismatch(backup, tmp_path):
    """Ensure the SQL keeps the upgraded-DB isDisposable:bool filter and warns on schema mismatch."""
    backup("1\na\t{}\n")
    sql = (tmp_path / "query.sql").read_text(encoding="utf-8")
    assert (
        "AND NOT (table_name = 'workflow_history' AND column_name = 'isDisposable' "
        "AND udt_schema = 'pg_catalog' AND udt_name = 'bool' AND domain_name IS NULL)"
    ) in sql
    assert "\\else\n\\warn sql_export: schema mismatch" in sql


def test_export_sql_was_checked_against_the_pinned_n8n():
    """A new n8n can export a new field without any column changing. Before
    changing this version, compare the SQL archive with `n8n export:workflow
    --all --separate` field by field, and update the SQL in startup_cos.sh."""
    variables = (ROOT / "terraform" / "variables.tf").read_text(encoding="utf-8")
    assert set(re.findall(r"n8nio/n8n:([\d.]+)@", variables)) == {"3.7.8"}
