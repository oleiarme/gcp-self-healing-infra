"""scripts/refresh-digests.sh must leave an outdated tag, not only its digest.

n8n stayed on 1.123.42 for seven months because the weekly job only
re-resolved the digest of the tag that was already pinned.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "refresh-digests.sh"
OLD = "a" * 64
NEW = "b" * 64

pytestmark = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None, reason="needs a POSIX bash"
)

VARS = f"""\
variable "n8n_image" {{
  default     = "docker.io/n8nio/n8n:1.123.42@sha256:{OLD}"
}}

variable "cloudflared_image" {{
  default     = "cloudflare/cloudflared:2026.3.0@sha256:{OLD}"
}}

variable "postgres_image" {{
  default     = "docker.io/library/postgres:15-alpine@sha256:{OLD}"
}}

variable "postgres_image_tag" {{
  default     = "15-alpine"
}}

variable "n8n_image_tag" {{
  default     = "1.123.42"
}}

variable "cloudflared_image_tag" {{
  default     = "2026.3.0"
}}
"""

# Tags the script must not pick: other minors/majors, pre-releases, arch
# suffixes, floating names, and 1.123.9, which a plain text sort puts last.
TAGS = {
    "docker.io/n8nio/n8n": "1.123.9 1.123.42 1.123.111 1.123.112-exp.0 1.124.0 2.50.17 1x123.999 latest",
    "cloudflare/cloudflared": "2026.3.0 2026.9.1 2026.12.2 2026.12.3-amd64 latest",
}


def _run(tmp_path: Path, tags: dict[str, str], digest: str = NEW) -> tuple[int, str]:
    cases = "\n".join(f'    "{repo}") printf "%s\\n" {t} ;;' for repo, t in tags.items())
    crane = tmp_path / "crane"
    crane.write_text(
        "#!/bin/bash\n"
        'if [[ "$1" == "ls" ]]; then\n'
        f'  case "$2" in\n{cases}\n    *) exit 1 ;;\n  esac\n'
        f'else echo "sha256:{digest}"; fi\n'
    )
    crane.chmod(0o755)
    vars_file = tmp_path / "variables.tf"
    vars_file.write_text(VARS)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "TF_VARS_FILE": str(vars_file)}
    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False)
    return proc.returncode, vars_file.read_text()


def test_moves_to_newest_allowed_version_and_syncs_tag_vars(tmp_path):
    rc, out = _run(tmp_path, TAGS)
    assert rc == 0
    expected = (
        VARS.replace("1.123.42", "1.123.111").replace("2026.3.0", "2026.12.2").replace(OLD, NEW)
    )
    assert out == expected


def test_never_downgrades_when_registry_lists_only_older_tags(tmp_path):
    older = {"docker.io/n8nio/n8n": "1.123.9", "cloudflare/cloudflared": "2025.11.1"}
    rc, out = _run(tmp_path, older, digest=OLD)
    assert rc == 0
    assert out == VARS


def test_tag_listing_failure_fails_the_job(tmp_path):
    rc, out = _run(tmp_path, {"cloudflare/cloudflared": "2026.3.0"})
    assert rc == 1
    assert "n8n:1.123.42@" in out
