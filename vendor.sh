#!/usr/bin/env bash
# Fetches fx from upstream at the pinned commit and applies our local-only
# patches. This is the one step in this repo that touches the network, and
# it happens once per machine (or whenever UPSTREAM_COMMIT below is bumped).
#
# fx/ is never committed here: it is Vercel's Apache-2.0 source, so this repo
# holds only the patch script and re-derives it fresh on demand instead of
# carrying a permanent copy of someone else's tree.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UPSTREAM_URL="https://github.com/vercel-labs/fx"
UPSTREAM_COMMIT="8a61ffa670d80729a2ff1e04d5605d8effae6170"

if [ -d "${DIR}/fx" ]; then
    printf '%s/fx already exists; remove it first to re-vendor.\n' "${DIR}" >&2
    exit 1
fi

git clone -q "${UPSTREAM_URL}" "${DIR}/fx"
git -C "${DIR}/fx" -c advice.detachedHead=false checkout -q "${UPSTREAM_COMMIT}"

{
    printf 'Vendored from %s\n' "${UPSTREAM_URL}"
    printf 'commit:   %s\n' "${UPSTREAM_COMMIT}"
    printf 'vendored: %s\n' "$(date -Iseconds)"
    printf '\n'
    printf 'The upstream remote is deliberately not configured: this tree is built\n'
    printf 'and run entirely locally and must never reach Vercel.\n'
} > "${DIR}/fx/UPSTREAM.txt"

# Re-init with no remote, so the vendored tree can never push or pull, and
# with a placeholder identity so this works on a machine with no git config.
rm -rf "${DIR}/fx/.git"
git -C "${DIR}/fx" init -q
git -C "${DIR}/fx" add -A
git -C "${DIR}/fx" -c user.name="fx-local vendor" -c user.email="fx-local@localhost" \
    commit -qm "Vendor fx source from upstream at ${UPSTREAM_COMMIT}"

printf 'vendored fx at %s into %s/fx (no remote)\n' "${UPSTREAM_COMMIT}" "${DIR}"
printf 'next: %s/build.sh\n' "${DIR}"
