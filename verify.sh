#!/usr/bin/env bash
# Check that this fx is genuinely local: no Vercel endpoints compiled in, no
# sign-in screen at startup, and a real answer from our own model.
set -uo pipefail

DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
BIN="${DIR}/bin/fx"
fail=0

check() { if [ "$1" = 0 ]; then printf '  ok    %s\n' "$2"; else printf '  FAIL  %s\n' "$2"; fail=1; fi; }

printf 'compiled-in endpoints\n'
dump="$(strings "${BIN}")"

hits="$(printf '%s\n' "${dump}" | grep -cE 'ai-gateway\.vercel\.sh|api\.vercel\.com|releases\.fx\.sh' || true)"
[ "${hits}" = 0 ]; check $? "no Vercel or fx.sh endpoints in the binary (found ${hits})"

bridge="$(printf '%s\n' "${dump}" | grep -c '127\.0\.0\.1:43117' || true)"
[ "${bridge}" -gt 0 ]; check $? "bridge URL is compiled in (${bridge} refs)"

printf 'startup screen\n'
python3 "${DIR}/tests/startup_screen.py" "${DIR}/fx-local"; check $? "no sign-in or welcome prompt"

printf 'local web search\n'
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' \
  | timeout 30 python3 "${DIR}/mcp/web_server.py" \
  | grep -q '"web_search"'; check $? "MCP search server advertises web_search"

printf 'one-shot turn\n'
out="$("${DIR}/fx-local" ask 'Reply with exactly: LOCAL OK' 2>&1 < /dev/null)"
printf '%s' "${out}" | grep -q 'LOCAL OK'; check $? "model answered through the bridge"

printf '\n'
if [ "${fail}" = 0 ]; then printf 'all checks passed\n'; else printf 'some checks FAILED\n'; fi
exit "${fail}"
