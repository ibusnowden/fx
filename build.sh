#!/usr/bin/env bash
# Build the vendored fx tree with our local-only patches.
#
# The Zig cache must live on local disk: its atomic installs use
# renameat2(RENAME_NOREPLACE), which NFS rejects with EINVAL, so a cache on
# /home or /project fails the build with a syscall panic rather than an error.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ZIG="${ZIG:-${HOME}/.local/src/zig-x86_64-linux-0.16.0/zig}"
BUILD_ROOT="${FXLOCAL_BUILD_ROOT:-/tmp/fx-local-build-${USER}}"

if [ ! -x "${ZIG}" ]; then
    printf 'Zig 0.16 not found at %s (set ZIG=/path/to/zig)\n' "${ZIG}" >&2
    exit 1
fi

if [ ! -d "${DIR}/fx" ]; then
    "${DIR}/vendor.sh"
fi

python3 "${DIR}/localize.py"

mkdir -p "${BUILD_ROOT}/cache" "${BUILD_ROOT}/global" "${BUILD_ROOT}/out"
cd "${DIR}/fx"
"${ZIG}" build -Doptimize=ReleaseSafe \
    --cache-dir "${BUILD_ROOT}/cache" \
    --global-cache-dir "${BUILD_ROOT}/global" \
    -p "${BUILD_ROOT}/out"

mkdir -p "${DIR}/bin"
install -m 0755 "${BUILD_ROOT}/out/bin/fx" "${DIR}/bin/fx"
printf 'built %s\n' "${DIR}/bin/fx"
"${DIR}/bin/fx" --version
