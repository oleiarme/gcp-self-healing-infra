"""Contract and runtime tests for boot-time guards in scripts/startup_cos.sh.

Why: startup_cos.sh runs on every VM boot (MIG autoheal, standby start).
- If blkid did not report ext4 (damaged superblock, read error), the script
  ran mkfs.ext4 and wiped the live Postgres disk.
- Postgres ignores POSTGRES_PASSWORD on an existing data directory, so
  rotating n8n-db-secret left n8n unable to log in: MIG recreate loop.
- On COS nothing ships /var/log/startup.log, so "CRITICAL: startup failed"
  never reached the startup_critical alert: failed boots did not page.
- The backup VM role is objectCreator (cannot overwrite), so a retry under
  the same object name after a lost response failed with 403.

The script is a Terraform templatefile; _render() applies its two escapes
("$${" -> "${", "%%{" -> "%{") so the bash blocks can be run directly.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
STARTUP_COS = os.path.join(ROOT, "scripts", "startup_cos.sh")
MONITORING_TF = os.path.join(ROOT, "terraform", "monitoring.tf")

needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")


def _read_startup() -> str:
    with open(STARTUP_COS, encoding="utf-8") as f:
        return f.read()


def _render(text: str) -> str:
    return text.replace("$${", "${").replace("%%{", "%{")


def _block(text: str, start: str, end: str) -> str:
    m = re.search(start + r".*?" + end, text, re.DOTALL | re.MULTILINE)
    assert m is not None, f"block {start!r} not found in startup_cos.sh"
    return m.group(0)


def _startup_failed_fn(text: str) -> str:
    return _block(text, r"^startup_failed\(\) \{", r"\n\}\n")


def _disk_guard(text: str) -> str:
    return _block(text, r'FS_TYPE=\$\(blkid', r'\nfi\n(?=\s*\nmkdir -p "\$DATA_DIR")')


def _stub(bin_dir: str, name: str, body: str) -> None:
    path = os.path.join(bin_dir, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write("#!/bin/bash\n" + body)
    os.chmod(path, 0o755)


def _run(script: str, bin_dir: str):
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
    proc = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=False)
    return proc.returncode, proc.stdout + proc.stderr


# --- startup_failed: pages through the Logging API ---


def test_startup_failed_writes_what_the_alert_matches():
    text = _read_startup()
    fn = _startup_failed_fn(text)
    with open(MONITORING_TF, encoding="utf-8") as f:
        monitoring = f.read()
    assert 'logs/startup_log\\"' in monitoring and 'textPayload:\\"CRITICAL: startup failed\\"' in monitoring
    assert "logs/startup_log" in fn
    assert "logging.googleapis.com/v2/entries:write" in fn
    # Every boot-stopping path added for these guards goes through it.
    assert text.count("startup_failed \"") >= 3
    assert "echo \"❌ CRITICAL: startup failed\"" not in text


def _logging_curl_stub(tmp: str, token: str = "fresh") -> tuple[str, str]:
    """curl stub: answers metadata (id, zone, token); the Logging POST saves
    its -d body and Authorization header. Returns (payload, auth) paths."""
    payload, auth = os.path.join(tmp, "payload.json"), os.path.join(tmp, "auth")
    _stub(tmp, "curl", f"""
for a in "$@"; do case "$a" in
  */instance/id) echo 123; exit 0;;
  */instance/zone) echo projects/1/zones/us-central1-a; exit 0;;
  */default/token) [ -n "{token}" ] && echo '{{"access_token":"{token}","expires_in":3599}}'; exit 0;;
esac; done
while [ $# -gt 0 ]; do
  [ "$1" = "-d" ] && printf '%s' "$2" > "{payload}"
  [ "$1" = "-H" ] && case "$2" in Authorization*) printf '%s' "$2" > "{auth}";; esac
  shift
done
""")
    return payload, auth


@needs_bash
@pytest.mark.parametrize("fresh, expected", [("fresh", "Bearer fresh"), ("", "Bearer boot")])
def test_startup_failed_posts_valid_entry_and_exits(fresh, expected):
    """A fresh token is used (the boot one may have expired); boot token is the fallback."""
    fn = _render(_startup_failed_fn(_read_startup()))
    with tempfile.TemporaryDirectory() as tmp:
        payload, auth = _logging_curl_stub(tmp, fresh)
        rc, out = _run(f'set -euo pipefail\nACCESS_TOKEN=boot\nPROJECT_ID=p\n{fn}\nstartup_failed \'disk "x" bad\'\necho NOT_REACHED\n', tmp)
        assert rc == 1, out
        assert "NOT_REACHED" not in out
        entry = json.load(open(payload))["entries"][0]
        assert open(auth).read() == f"Authorization: {expected}"
    assert entry["logName"] == "projects/p/logs/startup_log"
    assert entry["severity"] == "CRITICAL"
    assert entry["textPayload"].startswith("CRITICAL: startup failed")
    assert entry["resource"]["labels"] == {"instance_id": "123", "zone": "us-central1-a"}


def test_startup_failed_curl_fails_on_http_errors_and_retries():
    fn = _startup_failed_fn(_read_startup())
    post = re.search(r"curl -sf[^\n]*--retry 3[^\n]*-X POST", fn)
    assert post, "the Logging POST must use -f (401/5xx = failure) and --retry"


# --- data disk guard ---


def test_mkfs_ext4_appears_once_and_is_guarded():
    text = _read_startup()
    assert len(re.findall(r"\bmkfs\.ext4\b", text)) == 1
    block = _disk_guard(text)
    assert "mkfs.ext4" in block
    assert re.search(r'\bblkid\s+-p\s+"\$DATA_DISK"', block)
    assert re.search(r"-eq\s+2\b", block)
    assert r"""head -c 4194304 "$DATA_DISK" | tr -d '\000' | wc -c""" in block
    assert not re.search(r"^\s*[^#\n]*\bcmp\s", block, re.M), "cmp may be missing on COS"
    assert not re.search(r"^\s*[^#\n]*blkid[^\n]*\|\s*grep", block, re.M), "pipe + pipefail can misread ext4"


@needs_bash
def test_disk_guard_runtime_behavior():
    text = _read_startup()
    script_body = _render(_startup_failed_fn(text)) + "\n" + _render(_disk_guard(text))

    def run_guard(disk_path, fs_type, blkid_p_rc):
        """Returns (rc, output, mkfs called, Logging API payload or None)."""
        with tempfile.TemporaryDirectory() as tmp:
            marker = os.path.join(tmp, "mkfs_called")
            _stub(tmp, "blkid", f'[ "$1" = "-p" ] && exit {blkid_p_rc}\nprintf "%s\\n" "{fs_type}"\n')
            _stub(tmp, "mkfs.ext4", f'touch "{marker}"\n')
            payload, _ = _logging_curl_stub(tmp)
            # Same variables the real script has set before this point.
            rc, out = _run(f'set -euo pipefail\nACCESS_TOKEN=boot\nPROJECT_ID=p\nDATA_DISK="{disk_path}"\n{script_body}\necho GUARD_DONE\n', tmp)
            posted = json.load(open(payload))["entries"][0] if os.path.exists(payload) else None
            return rc, out, os.path.exists(marker), posted

    with tempfile.TemporaryDirectory() as d:
        zero = os.path.join(d, "zero.img")
        with open(zero, "wb") as f:
            f.truncate(4194304)
        dirty = os.path.join(d, "dirty.img")
        with open(dirty, "wb") as f:
            f.write(b"\xde\xad\xbe\xef")
            f.truncate(4194304)
        missing = os.path.join(d, "unreadable.img")

        rc, out, mkfs, posted = run_guard(zero, "", 2)  # brand-new disk
        assert (rc, mkfs, posted) == (0, True, None), out

        for disk, p_rc in ((dirty, 2), (zero, 0), (missing, 2)):  # data / signature / read error
            rc, out, mkfs, posted = run_guard(disk, "", p_rc)
            assert rc == 1 and not mkfs, out
            assert "GUARD_DONE" not in out
            # The owner is paged: the entry really reached the Logging API.
            assert posted is not None, out
            assert posted["textPayload"].startswith("CRITICAL: startup failed")
            assert "refusing to format" in posted["textPayload"]

        rc, out, mkfs, posted = run_guard(dirty, "ext4", 0)  # healthy disk
        assert (rc, mkfs, posted) == (0, False, None), out
        assert "GUARD_DONE" in out


# --- Postgres password sync ---


def _password_block(text):
    return _block(text, r"\nPW_RC=0\n", r"Postgres password synced with Secret Manager\"")


def test_postgres_password_synced_on_boot_without_secret_on_command_line():
    text = _read_startup()
    block = _password_block(text)
    assert text.find("=== Waiting for Postgres ===") < text.find("\nPW_RC=0\n") < text.find("$COMPOSE_CMD up -d n8n")
    assert "\\getenv p POSTGRES_PASSWORD" in block and "ALTER USER" in block
    # The secret must not become an argument of any process (psql -v pw=...).
    assert "$POSTGRES_PASSWORD" not in block
    assert "DB_PASSWORD" not in block
    assert "ON_ERROR_STOP=1" in block
    assert 'startup_failed "could not sync the Postgres role password' in block


@needs_bash
@pytest.mark.skipif(shutil.which("sh") is None, reason="sh not available")
def test_password_sync_feeds_psql_exactly_these_lines():
    """Runs the real quoting (outer bash, inner sh -c, printf) with a psql stub."""
    block = _render(_password_block(_read_startup()))
    secret = "n3w\"p$w o'rd;\\x"
    with tempfile.TemporaryDirectory() as tmp:
        stdin_file, args_file = os.path.join(tmp, "stdin"), os.path.join(tmp, "args")
        _stub(tmp, "psql", f'printf "%s\\n" "$@" > "{args_file}"\ncat > "{stdin_file}"\n')
        script = (
            "set -euo pipefail\n"
            'fakecompose() { shift 3; "$@"; }\nCOMPOSE_CMD=fakecompose\n'
            'startup_failed() { echo "FAILED $1"; exit 1; }\n'
            f"{block}\n"
        )
        env_secret = {"POSTGRES_USER": "n8n", "POSTGRES_PASSWORD": secret}
        env = {**os.environ, **env_secret, "PATH": f"{tmp}:{os.environ.get('PATH', '')}"}
        proc = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        lines = open(stdin_file).read().splitlines()
        args = open(args_file).read()
    assert lines == [
        "\\getenv u POSTGRES_USER",
        "\\getenv p POSTGRES_PASSWORD",
        "ALTER USER :\"u\" WITH PASSWORD :'p';",
    ]
    assert secret not in args and "n3w" not in args


# --- GCS upload retries ---


@needs_bash
def test_upload_retries_under_new_names():
    text = _render(_read_startup())
    upload = _block(text, r"^upload\(\) \{", r"\n\}\n")
    with tempfile.TemporaryDirectory() as tmp:
        log = os.path.join(tmp, "names")
        count = os.path.join(tmp, "count")
        # First attempt: object stored but reply lost (curl prints 000);
        # the second attempt with the same name would get 403.
        _stub(tmp, "curl", f"""
for a in "$@"; do case "$a" in *name=*) echo "${{a##*name=}}" >> "{log}";; esac; done
n=$(cat "{count}" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "{count}"
[ $n -eq 1 ] && {{ printf 000; exit 28; }}
printf 200
""")
        _stub(tmp, "sleep", "exit 0\n")
        rc, out = _run(
            f'set -euo pipefail\nBACKUP_BUCKET=b\nUPLOADED=""\ntoken() {{ echo t; }}\nfail() {{ echo "FAIL $*"; }}\n{upload}\n'
            'upload /dev/null backup-20261207T193000.sql.gz\nupload /dev/null workflows-20261207T193000.tar.gz\n'
            'echo "UPLOADED=$UPLOADED"\n',
            tmp,
        )
        assert rc == 0, out
        names = open(log).read().split()
    assert names == [
        "backup-20261207T193000.sql.gz",
        "backup-20261207T193000-retry2.sql.gz",
        "workflows-20261207T193000.tar.gz",
    ]
    # The "backup ok" log line names the objects that really exist.
    assert "UPLOADED=backup-20261207T193000-retry2.sql.gz, workflows-20261207T193000.tar.gz" in out
    assert 'log_result INFO "n8n backup ok: $${UPLOADED} (workflows via $${EXPORTED})"' in _read_startup()
    assert "--retry" not in upload, "curl must not retry under the same name"
