#!/usr/bin/env bash
# Put our local fx on PATH as `fx`, keeping the stock binary aside.
#
# `fx` becomes a symlink to the launcher (not to bin/fx directly) so that
# typing `fx` also brings the bridge up if it is not already running.
set -euo pipefail

DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
TARGET="${FX_INSTALL_DIR:-${HOME}/.local/bin}/fx"

if [ ! -x "${DIR}/bin/fx" ]; then
    printf 'No local build yet: run %s/build.sh first\n' "${DIR}" >&2
    exit 1
fi

mkdir -p "$(dirname "${TARGET}")"

# A real file here is the stock binary from fx.sh; keep it rather than delete
# it, so the two can be compared if a patch ever needs re-checking.
if [ -e "${TARGET}" ] && [ ! -L "${TARGET}" ]; then
    backup="${TARGET}.vercel-stock"
    if [ -e "${backup}" ]; then
        backup="${backup}.$(date +%Y%m%dT%H%M%S)"
    fi
    mv "${TARGET}" "${backup}"
    printf 'stock binary moved to %s\n' "${backup}"
fi

ln -sfn "${DIR}/fx-local" "${TARGET}"
printf 'fx -> %s\n' "$(readlink -f "${TARGET}")"

case ":${PATH}:" in
    *":$(dirname "${TARGET}"):"*) ;;
    *) printf 'note: %s is not on PATH\n' "$(dirname "${TARGET}")" >&2 ;;
esac
