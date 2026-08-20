#!/usr/bin/env bash
# Check that this fx is genuinely local: no Vercel endpoints compiled in, no
# sign-in screen at startup, and a real answer from our own model.
set -uo pipefail

DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
BIN="${DIR}/bin/fx"
fail=0

check() { if [ "$1" = 0 ]; then printf '  ok    %s\n' "$2"; else printf '  FAIL  %s\n' "$2"; fail=1; fi; }

printf 'compiled-in endpoints\n'
if [ ! -x "${BIN}" ]; then
    printf '  FAIL  binary missing: %s\n' "${BIN}"
    exit 1
fi
dump="$(strings "${BIN}")"

hits="$(printf '%s\n' "${dump}" | grep -cE 'ai-gateway\.vercel\.sh|api\.vercel\.com|releases\.fx\.sh' || true)"
[ "${hits}" = 0 ]; check $? "no Vercel API, AI Gateway, or release endpoints in the binary (found ${hits})"

bridge="$(printf '%s\n' "${dump}" | grep -c '127\.0\.0\.1:43117' || true)"
[ "${bridge}" -gt 0 ]; check $? "bridge URL is compiled in (${bridge} refs)"

printf 'startup screen\n'
python3 "${DIR}/tests/startup_screen.py" "${DIR}/fx-local"; check $? "no sign-in or welcome prompt"

printf 'local web tools\n'
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' \
  | timeout 30 python3 "${DIR}/mcp/web_server.py" \
  | grep -q '"web_search"'; check $? "MCP search server advertises web_search"
web_out="$(printf '%s\n' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"web_fetch","arguments":{"url":"https://example.com/","maxLength":2000}}}' \
  | timeout 30 python3 "${DIR}/mcp/web_server.py")"
printf '%s' "${web_out}" | grep -q 'Example Domain'; check $? "MCP web_fetch reads a live public page"
printf '%s' "${web_out}" | grep -q 'untrusted external content'; check $? "web_fetch labels public content as untrusted"

printf 'bridge access control\n'
code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 3 \
  "http://127.0.0.1:${FXGW_PORT:-43117}/coding-agent/v1/models" || true)"
[ "${code}" = 401 ]; check $? "model catalog rejects unauthenticated callers"

printf 'one-shot turn\n'
out="$(timeout 420 "${DIR}/fx-local" ask --no-save 'Reply with exactly: LOCAL OK' 2>&1 < /dev/null)"
printf '%s' "${out}" | grep -q 'LOCAL OK'; check $? "model answered through the bridge"

printf '\n'
if [ "${fail}" = 0 ]; then printf 'all checks passed\n'; else printf 'some checks FAILED\n'; fi
exit "${fail}"
