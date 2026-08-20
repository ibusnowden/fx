#!/usr/bin/env bash
# Complete deterministic local gate. Live model and public-web checks stay in verify.sh.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ZIG="${ZIG:-${HOME}/.local/src/zig-x86_64-linux-0.16.0/zig}"
BUILD_ROOT="${FXLOCAL_BUILD_ROOT:-/tmp/fx-local-build-${USER}}"
LOCAL_TEST_ROOT="${FXLOCAL_TEST_ROOT:-/var/tmp/fx-local-tests-${USER}}"
TEST_CWD="${LOCAL_TEST_ROOT}/cwd"
TEST_HOME="${LOCAL_TEST_ROOT}/home"

python3 -m compileall -q \
    "${DIR}/configure_mcp.py" "${DIR}/gateway_shim.py" \
    "${DIR}/localize.py" "${DIR}/webterm.py" \
    "${DIR}/mcp" "${DIR}/tests"
python3 -m unittest discover -s "${DIR}/tests" -p 'security_smoke.py'

for script in fx-local build.sh verify.sh vendor.sh install-path.sh serve-web test.sh; do
    bash -n "${DIR}/${script}"
done

if [ ! -x "${ZIG}" ]; then
    printf 'Zig 0.16 not found at %s (set ZIG=/path/to/zig)\n' "${ZIG}" >&2
    exit 1
fi
export PATH="$(dirname "${ZIG}"):${PATH}"

# Keep runtime test fixtures off /project's network filesystem. Source and
# corpus paths remain the exact vendored tree through read-only symlinks.
mkdir -p "${TEST_CWD}" "${TEST_HOME}"
chmod 0700 "${TEST_CWD}" "${TEST_HOME}"
for entry in src tests build.zig build.zig.zon; do
    ln -sfn "${DIR}/fx/${entry}" "${TEST_CWD}/${entry}"
done

python3 "${DIR}/localize.py"
"${DIR}/build.sh"
cd "${DIR}/fx"
"${ZIG}" fmt --check src/
HOME="${TEST_HOME}" "${ZIG}" build --seed 0 test \
    --cache-dir "${BUILD_ROOT}/cache" \
    --global-cache-dir "${BUILD_ROOT}/global" \
    -Dfx-test-cwd="${TEST_CWD}" \
    -p "${BUILD_ROOT}/test-out"

printf 'all deterministic local checks passed\n'
