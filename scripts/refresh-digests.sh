#!/usr/bin/env bash
# =============================================================================
# scripts/refresh-digests.sh
#
# Resolve the current SHA256 digests for every container image whose pinned
# reference lives in terraform/variables.tf (format "<image>:<tag>@sha256:<digest>")
# and rewrite the file in-place when any digest has changed.
#
# Version bumps: a digest refresh alone never leaves the pinned tag, so n8n
# stayed on 1.123.42 for seven months while security fixes shipped in later
# patches. The script therefore also moves
#   * n8n         to the newest patch of the pinned major.minor line
#                 (a new minor or major stays a manual, reviewed decision);
#   * cloudflared to the newest release (calendar versioning).
# The matching *_image_tag variable is updated together with the image ref.
# postgres only gets digest refreshes: its tag "15-alpine" already floats.
#
# Intended usage:
#   * Called by .github/workflows/digest-refresh.yml (weekly cron + manual
#     dispatch). The workflow then runs peter-evans/create-pull-request on
#     the working-tree diff to open a review PR with the bumped digests.
#   * Runnable locally — `crane` + `sed` + `awk` are the only runtime deps.
#     Install crane via Homebrew (`brew install crane`) or Go
#     (`go install github.com/google/go-containerregistry/cmd/crane@latest`).
#
# Exit codes:
#   0 — success; may or may not have changed the file (diff it to tell)
#   1 — upstream query failed for at least one image (treat as CI failure
#       so we notice outages / name changes instead of silently skipping)
#
# The script is idempotent: calling it twice in a row on the same tree is a
# no-op the second time.
# =============================================================================

set -euo pipefail

TF_VARS_FILE="${TF_VARS_FILE:-terraform/variables.tf}"

if [[ ! -f "$TF_VARS_FILE" ]]; then
  echo "refresh-digests.sh: cannot find $TF_VARS_FILE from $(pwd)" >&2
  exit 1
fi

if ! command -v crane >/dev/null; then
  echo "refresh-digests.sh: 'crane' not on PATH. Install via:" >&2
  echo "  go install github.com/google/go-containerregistry/cmd/crane@latest" >&2
  echo "  brew install crane" >&2
  exit 1
fi

# Matches every uncommented `default = "<registry>/<repo>:<tag>@sha256:<hex64>"` line in
# variables.tf. The regex is anchored so commented lines are never rewritten.
IMAGE_LINE_RE='^[[:space:]]*default[[:space:]]*=[[:space:]]*"[^"@]+:[^"@]+@sha256:[0-9a-f]{64}"'

# Print the newest tag to pin for repo $1, currently pinned to tag $2.
# The current tag always takes part in the sort, so the result is never older.
newest_tag() {
  local repo="$1" tag="$2" pattern tags minor
  minor="${tag%.*}"
  case "$repo" in
    */n8n) pattern="^${minor//./\\.}\.[0-9]+$" ;;
    */cloudflared) pattern='^20[0-9]{2}\.[0-9]+\.[0-9]+$' ;;
    *) echo "$tag"; return 0 ;;
  esac
  tags="$(crane ls "$repo")" || return 1
  { echo "$tag"; grep -E "$pattern" <<<"$tags" || true; } | sort -V | tail -n 1
}

changed=0
failed=0

mapfile -t image_lines < <(grep -E "$IMAGE_LINE_RE" "$TF_VARS_FILE" || true)
if (( ${#image_lines[@]} == 0 )); then
  echo "refresh-digests.sh: no pinned image defaults found in $TF_VARS_FILE" >&2
  exit 1
fi

# Collect every "default = <image_ref>" occurrence.
for line in "${image_lines[@]}"; do
  current_ref="$(echo "$line" | sed -E 's/^.*default[[:space:]]*=[[:space:]]*"([^"]+)".*/\1/')"
  image_with_tag="${current_ref%@*}" # strip "@sha256:..."
  current_digest="${current_ref#*@}" # "sha256:..."

  repo="${image_with_tag%:*}"
  current_tag="${image_with_tag##*:}"
  if ! new_tag="$(newest_tag "$repo" "$current_tag")"; then
    echo "  ✗ crane ls failed for $repo" >&2
    failed=1
    continue
  fi
  image_with_tag="${repo}:${new_tag}"

  echo "→ resolving $image_with_tag (currently pinned to $current_tag, $current_digest)"

  if ! new_digest="$(crane digest "$image_with_tag")"; then
    echo "  ✗ crane digest failed for $image_with_tag" >&2
    failed=1
    continue
  fi

  if [[ ! "$new_digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "  ✗ invalid digest returned for $image_with_tag: $new_digest" >&2
    failed=1
    continue
  fi

  if [[ "$new_tag" == "$current_tag" && "$new_digest" == "$current_digest" ]]; then
    echo "  = already up to date"
    continue
  fi

  new_ref="${image_with_tag}@${new_digest}"
  echo "  ↑ bump: $current_tag $current_digest → $new_tag $new_digest"

  # Escape BRE metacharacters on the LHS of sed so image refs containing
  # dots ("docker.n8n.io", "2.16.1") don't become regex wildcards. The
  # classes cover: dots, square brackets, backslash, caret, dollar, star,
  # forward slash and ampersand — the full set of BRE metacharacters plus
  # the two sed delimiter/back-reference characters. The RHS only needs
  # slash + ampersand escaped because the replacement string is not a
  # regex.
  esc_current="$(printf '%s\n' "$current_ref" | sed 's/[][\\\/.^$*&]/\\&/g')"
  esc_new="$(printf '%s\n' "$new_ref" | sed 's/[\/&]/\\&/g')"
  tmp_file="$(mktemp)"
  sed "s/${esc_current}/${esc_new}/g" "$TF_VARS_FILE" > "$tmp_file"
  # deploy.yml mirrors to Artifact Registry under var.<name>_image_tag, so it
  # must move together with the image ref.
  if [[ "$new_tag" != "$current_tag" ]]; then
    tag_var="${repo##*/}_image_tag"
    sed -i "/^variable \"${tag_var}\"/,/^}/ s/^\([[:space:]]*default[[:space:]]*=[[:space:]]*\)\"[^\"]*\"/\1\"${new_tag}\"/" "$tmp_file"
  fi
  mv "$tmp_file" "$TF_VARS_FILE"
  changed=1
done

if (( failed )); then
  exit 1
fi

if (( changed )); then
  echo "refresh-digests.sh: $TF_VARS_FILE updated"
else
  echo "refresh-digests.sh: no changes"
fi
exit 0
