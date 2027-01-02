"""Tests for skipping `docker pull` of images the boot disk already has.

Why: the VM is stopped nightly on the same boot disk, so a registry outage must
not stop a boot whose images are all there. A mutable tag must still be pulled,
or the VM would run a stale image for weeks.
"""

import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")

needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")

DIGEST = "0123abcd" + "e" * 56
UPSTREAM = f"docker.io/n8nio/n8n:2.50.21@sha256:{DIGEST}"
MIRROR = "ar.example/n8n-docker/n8n:2.50.21-0123abcd"
SIDECAR = "ar.example/n8n-docker/healthz-sidecar:"


def _read(*parts: str) -> str:
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def _render(pattern: str) -> str:
    m = re.search(pattern, _read("scripts", "startup_cos.sh"), re.DOTALL | re.MULTILINE)
    assert m is not None, f"not found in startup_cos.sh: {pattern}"
    return m.group(0).replace("$${", "${")


def _run(tmp_path, body: str, present=(), pull_rc: int = 0):
    """Run body with the boot script's functions and a fake docker.

    Returns (exit code, output, docker calls, timeout values).
    """
    calls, limits, images = tmp_path / "calls", tmp_path / "limits", tmp_path / "images"
    images.write_text("".join(f"{ref}\n" for ref in present))
    functions = _render(r"^is_pinned\(\) \{.*?^\}\n.*?^pull_image\(\) \{.*?^\}\n")
    script = f"""set -e -o pipefail
log_step() {{ echo "$1"; }}
sleep() {{ :; }}
timeout() {{ echo "$1" >> "{limits}"; shift; "$@"; }}
docker() {{
  echo "$*" >> "{calls}"
  case "$1 $2" in
    "image inspect") grep -qxF -- "$3" "{images}" ;;
    "pull "*) return {pull_rc} ;;
  esac
}}
{functions}
{body}
"""
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    def lines(path):
        return path.read_text().splitlines() if path.exists() else []

    return proc.returncode, proc.stdout + proc.stderr, lines(calls), lines(limits)


def _pull(tmp_path, primary=MIRROR, fallback=UPSTREAM, **kwargs):
    body = f'pull_image n8n "{primary}" "{fallback}" 600 || exit 1\necho "SELECTED=$PULLED_IMAGE"'
    rc, out, calls, limits = _run(tmp_path, body, **kwargs)
    selected = re.search(r"^SELECTED=(.*)$", out, re.MULTILINE)
    pulls = [c.removeprefix("pull ") for c in calls if c.startswith("pull ")]
    return rc, selected and selected.group(1), pulls, limits


@needs_bash
@pytest.mark.parametrize(
    "present, expected",
    [([MIRROR], MIRROR), ([UPSTREAM], UPSTREAM), ([UPSTREAM, MIRROR], MIRROR)],
    ids=["mirror", "previous-boot-used-fallback", "both"],
)
def test_present_pinned_image_is_not_pulled(tmp_path, present, expected):
    assert _pull(tmp_path, present=present, pull_rc=1) == (0, expected, [], [])


@needs_bash
def test_present_digest_ref_without_fallback_is_not_pulled(tmp_path):
    assert _pull(tmp_path, primary=UPSTREAM, fallback="", present=[UPSTREAM], pull_rc=1) == (0, UPSTREAM, [], [])


@needs_bash
def test_absent_image_is_pulled(tmp_path):
    assert _pull(tmp_path) == (0, MIRROR, [MIRROR], ["600"])


@needs_bash
@pytest.mark.parametrize(
    "primary",
    [
        "ar.example/n8n:latest",
        "ar.example/n8n:2.50.21",
        # main.tf builds this suffix from a ref that has no digest
        "ar.example/n8n:2.50.21-docker.i",
        # looks like a digest suffix, but is not the digest of the fallback
        "ar.example/n8n:2.50.21-deadbeef",
    ],
)
def test_mutable_tag_is_pulled_even_when_present(tmp_path, primary):
    assert _pull(tmp_path, primary=primary, present=[primary, UPSTREAM])[:3] == (0, primary, [primary])


@needs_bash
def test_mutable_fallback_is_not_taken_from_disk(tmp_path):
    fallback = "docker.io/n8nio/n8n:latest"
    for primary in (MIRROR, UPSTREAM):
        pulled = _pull(tmp_path, primary=primary, fallback=fallback, present=[fallback])[:3]
        assert pulled[:2] == (0, primary) and pulled[2][-1] == primary


@needs_bash
def test_failing_registry_is_retried_on_both_refs(tmp_path):
    rc, _, pulls, _ = _pull(tmp_path, pull_rc=1)
    assert rc == 1 and pulls == [MIRROR] * 3 + [UPSTREAM] * 3


@needs_bash
def test_timeout_is_not_retried(tmp_path):
    rc, _, pulls, _ = _pull(tmp_path, pull_rc=124)
    assert rc == 1 and pulls == [MIRROR, UPSTREAM]


@needs_bash
def test_every_default_image_is_recognised_as_pinned(tmp_path):
    refs = re.findall(r'default\s*=\s*"([^"]+@sha256:[^"]+)"', _read("terraform", "variables.tf"))
    assert len(refs) == 3
    refs.append(re.search(r'^PG15_IMAGE="([^"]+)"', _read("scripts", "startup_cos.sh"), re.MULTILINE).group(1))
    for ref in refs:
        mirror = f"ar.example/x:1-{ref.split('@sha256:')[1][:8]}"
        rc, out, _, _ = _run(tmp_path, f'is_pinned "{ref}" ""; is_pinned "{mirror}" "{ref}"')
        assert rc == 0, f"{ref}: {out}"


@needs_bash
@pytest.mark.parametrize(
    "tag, present, pull_rc, builds",
    [
        ("0123456789ab", True, 0, False),
        ("0123456789ab", True, 1, False),
        ("0123456789ab", False, 1, True),
        ("latest", True, 1, True),
    ],
    ids=["registry-ok", "outage-with-copy", "outage-without-copy", "outage-latest"],
)
def test_sidecar_is_always_pulled_and_uses_a_local_copy_only_for_a_source_hash_tag(
    tmp_path, tag, present, pull_rc, builds
):
    ref = SIDECAR + tag
    step = _render(r'^if ! timeout 600 docker pull "\$SIDECAR_TARGET"; then.*?^fi\n')
    rc, out, calls, _ = _run(
        tmp_path,
        f'SIDECAR_TARGET="{ref}"; COMPOSE_DIR=/x\n{step}',
        present=[ref] if present else [],
        pull_rc=pull_rc,
    )
    assert rc == 0, out
    assert calls[0] == f"pull {ref}"
    assert any(c.startswith("build ") for c in calls) is builds
