#!/usr/bin/env bash
# Move the `v1` tag, the reference the README gives, to a release whose payload is published: the
# archives and checksums action/install.sh downloads. A release of another major or a pre-release
# leaves it alone, as does one older than the release it is already on.
# Usage: scripts/move-major-tag.sh vX.Y.Z
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
readonly MAJOR=v1
payload=github-release:nickderobertis/onebudgetspec-github-action
tag="${1:-}"
if [[ ! "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$ ]]; then
  echo "move-major-tag: expected a release tag like v1.2.3, got '$tag'; run it from the release workflow." >&2
  exit 2
fi
if [[ ! "$tag" =~ ^$MAJOR\.[0-9]+\.[0-9]+$ ]]; then
  echo "move-major-tag: $tag is not a stable $MAJOR release; $MAJOR stays where it is."
  exit 0
fi
if ! usable="$(bash scripts/release-probe.sh "$payload" "${tag#v}")"; then
  echo "move-major-tag: could not verify the action payload (above), so $MAJOR was not moved; re-run the release workflow." >&2
  exit 1
fi
if [ "$usable" != "${tag#v}" ]; then
  echo "move-major-tag: release $tag has no usable action payload (the probe answered '$usable'), so $MAJOR was not moved; publish the payload first." >&2
  exit 1
fi
if ! git fetch --quiet --force --tags origin; then
  echo "move-major-tag: could not fetch the tags (above), so $MAJOR was not moved; re-run the release workflow." >&2
  exit 1
fi
if git rev-parse --quiet --verify "refs/tags/$MAJOR" >/dev/null; then
  current="$(git tag --points-at "refs/tags/$MAJOR^{commit}" --list "$MAJOR.*" | sed -n "/^$MAJOR\.[0-9]*\.[0-9]*\$/p" | sort -V | tail -n 1)"
  if [ -n "$current" ] && [ "$(printf '%s\n%s\n' "$current" "$tag" | sort -V | tail -n 1)" = "$current" ]; then
    echo "move-major-tag: $MAJOR is already on $current; it stays there."
    exit 0
  fi
fi
if ! git push --quiet --force origin "refs/tags/$tag^{commit}:refs/tags/$MAJOR"; then
  echo "move-major-tag: could not push $MAJOR (above); allow this workflow to write tags, then re-run it." >&2
  exit 1
fi
echo "move-major-tag: $MAJOR is now on $tag."
