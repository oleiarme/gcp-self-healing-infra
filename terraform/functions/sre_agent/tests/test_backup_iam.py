"""The VM may only create backups, never read or delete them.

Why: the VM service account had roles/storage.objectAdmin on the backup
bucket. Any container can fetch that account's token from the metadata
server, so taking over n8n or the VM was enough to read every database
dump and delete all backups. The backup job only uploads new, uniquely
named objects; restore runs from a workstation (Runbook §7.2).
"""

import os
import re

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")


def _binding():
    with open(os.path.join(ROOT, "terraform", "main.tf"), encoding="utf-8") as f:
        tf = f.read()
    match = re.search(
        r'resource "google_storage_bucket_iam_member" "backup_writer" \{(.*?)\n\}', tf, re.S
    )
    assert match, "backup_writer binding not found"
    return match.group(1)


def test_vm_backup_role_is_create_only():
    assert re.search(r'role\s*=\s*"roles/storage\.objectCreator"', _binding())


def test_backup_names_are_unique_per_run():
    """objectCreator cannot overwrite, so every upload needs a fresh name."""
    with open(os.path.join(ROOT, "scripts", "startup_cos.sh"), encoding="utf-8") as f:
        script = f.read()
    assert re.search(r"STAMP=\$\(date \+%Y%m%dT%H%M%S\)", script)
    assert "backup-$${STAMP}.sql.gz" in script
