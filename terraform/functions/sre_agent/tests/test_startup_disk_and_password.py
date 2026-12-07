"""Contract tests for scripts/startup_cos.sh boot-time disk and DB password guards.

Why: startup_cos.sh runs on every VM boot (including MIG autoheal and standby
stop/start). Two silent failure modes existed:
- If blkid failed to detect ext4 (e.g. damaged primary superblock or transient
  read error), the script ran mkfs.ext4 and wiped the live Postgres data disk.
- Postgres ignores POSTGRES_PASSWORD when the data directory already exists, so
  rotating n8n-db-secret left the old password in Postgres and broke n8n /
  healthz-sidecar in a reboot loop.
"""

import os
import re
import shutil
import subprocess
import tempfile

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
STARTUP_COS = os.path.join(ROOT, "scripts", "startup_cos.sh")


def _read_startup() -> str:
    with open(STARTUP_COS, encoding="utf-8") as f:
        return f.read()


def _extract_disk_guard_block(text: str) -> str:
    m = re.search(
        r'(if ! blkid "\$DATA_DISK" \| grep -q \'TYPE="ext4"\'; then.*?\nfi)\s*\n\s*mkdir -p "\$DATA_DIR"',
        text,
        re.DOTALL,
    )
    assert m is not None, "Could not locate disk format guard block in startup_cos.sh"
    return m.group(1)


def test_mkfs_ext4_appears_once_and_is_guarded():
    text = _read_startup()
    assert len(re.findall(r"\bmkfs\.ext4\b", text)) == 1

    block = _extract_disk_guard_block(text)
    assert re.search(r'\bblkid\s+-p\s+"\$DATA_DISK"', block), "Must probe disk with blkid -p"
    assert re.search(r"-eq\s+2\b", block), "Must require blkid -p exit code 2 (no signature)"
    assert (
        r"""head -c 4194304 "$DATA_DISK" | tr -d '\000' | wc -c""" in block
    ), "Must verify first 4 MiB are zeros before formatting"
    assert not re.search(r"^\s*[^#\n]*\bcmp\s", block, re.M), "cmp may be missing on COS"


def test_non_blank_non_ext4_disk_exits_with_critical():
    block = _extract_disk_guard_block(_read_startup())
    assert re.search(r"\belse\b", block), "Must have an else branch for non-blank non-ext4 disk"
    assert "CRITICAL:" in block
    assert re.search(r"\bexit\s+1\b", block)


def test_postgres_password_synced_on_boot():
    text = _read_startup()
    wait_pos = text.find("=== Waiting for Postgres ===")
    alter_pos = text.find("ALTER USER")
    n8n_pos = text.find("$COMPOSE_CMD up -d n8n")

    assert wait_pos != -1
    assert alter_pos != -1, "Missing ALTER USER password sync in startup_cos.sh"
    assert n8n_pos != -1
    assert wait_pos < alter_pos < n8n_pos, (
        "ALTER USER must run after Postgres is ready and before n8n starts"
    )

    # Inspect the sync snippet around ALTER USER
    snippet = text[max(0, alter_pos - 200) : min(len(text), alter_pos + 400)]
    assert "$POSTGRES_PASSWORD" in snippet, "Must use container env POSTGRES_PASSWORD"
    assert "DB_PASSWORD" not in snippet, "Must not pass host DB_PASSWORD on command line"
    assert "ON_ERROR_STOP=1" in snippet
    assert "Could not sync Postgres password" in snippet
    assert re.search(r"\bexit\s+1\b", snippet)


def test_disk_guard_runtime_behavior():
    if shutil.which("bash") is None:
        pytest.skip("bash not available")

    block = _extract_disk_guard_block(_read_startup())

    def run_guard(disk_path: str, blkid_plain_rc: int, blkid_plain_out: str, blkid_p_rc: int):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = os.path.join(tmp, "bin")
            os.makedirs(bin_dir)
            mkfs_marker = os.path.join(tmp, "mkfs_called")

            blkid_stub = os.path.join(bin_dir, "blkid")
            with open(blkid_stub, "w", encoding="utf-8") as f:
                f.write(
                    "#!/bin/bash\n"
                    'if [ "$1" = "-p" ]; then\n'
                    f"  exit {blkid_p_rc}\n"
                    "fi\n"
                    f"printf '%s\\n' '{blkid_plain_out}'\n"
                    f"exit {blkid_plain_rc}\n"
                )
            os.chmod(blkid_stub, 0o755)

            mkfs_stub = os.path.join(bin_dir, "mkfs.ext4")
            with open(mkfs_stub, "w", encoding="utf-8") as f:
                f.write(f'#!/bin/bash\ntouch "{mkfs_marker}"\n')
            os.chmod(mkfs_stub, 0o755)

            script = f'set -euo pipefail\nDATA_DISK="{disk_path}"\n{block}\n'
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
            proc = subprocess.run(
                ["bash", "-c", script],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            return proc.returncode, proc.stdout + proc.stderr, os.path.exists(mkfs_marker)

    with tempfile.TemporaryDirectory() as disk_dir:
        zero_disk = os.path.join(disk_dir, "zero.img")
        with open(zero_disk, "wb") as f:
            f.truncate(4194304)

        dirty_disk = os.path.join(disk_dir, "dirty.img")
        with open(dirty_disk, "wb") as f:
            f.write(b"\xde\xad\xbe\xef")
            f.truncate(4194304)

        # 1. Provably blank disk -> formats
        rc, out, mkfs_called = run_guard(zero_disk, 2, "", 2)
        assert rc == 0, out
        assert mkfs_called is True

        # 2. Non-zero disk even with blkid -p exit 2 -> refuses and exits 1
        rc, out, mkfs_called = run_guard(dirty_disk, 2, "", 2)
        assert rc == 1
        # Exact text the startup_critical log metric matches, so the owner is paged.
        assert "CRITICAL: startup failed" in out
        assert mkfs_called is False

        # 3. Zero-head disk but blkid -p sees a signature (rc=0) -> refuses and exits 1
        rc, out, mkfs_called = run_guard(zero_disk, 2, "", 0)
        assert rc == 1
        assert "CRITICAL" in out
        assert mkfs_called is False

        # 4. Existing ext4 disk -> skips formatting
        rc, out, mkfs_called = run_guard(dirty_disk, 0, 'TYPE="ext4"', 0)
        assert rc == 0, out
        assert mkfs_called is False
