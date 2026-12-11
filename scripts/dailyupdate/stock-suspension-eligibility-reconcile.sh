#!/usr/bin/env bash
set -Eeuo pipefail
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ "${script_dir##*/}" == scripts ]]; then
    default_root="${script_dir%/*}"
else
    default_root="${MARKETHUB_CODE_ROOT:-$(cd "$script_dir/../../.." && pwd)}/runtime"
fi
export MARKETHUB_ENV_PATH="${MARKETHUB_ENV_PATH:-${MARKETHUB_RUNTIME_ROOT:-$default_root}/env/markethub.env}"
# Read only the launcher settings as literal assignments. The Python worker
# loads the rest of the same file and preserves process overrides.
while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    case "$line" in
        MARKETHUB_RUNTIME_ROOT=*|MARKETHUB_PYTHON=*|MARKETHUB_SUSPENSION_RECONCILE_SCRIPT=*)
            key="${line%%=*}"
            if [[ "$key" == MARKETHUB_RUNTIME_ROOT && -n "${MARKETHUB_RUNTIME_ROOT:-}" && "${line#*=}" != "$MARKETHUB_RUNTIME_ROOT" ]]; then
                echo "Conflicting MARKETHUB_RUNTIME_ROOT in $MARKETHUB_ENV_PATH" >&2
                exit 64
            fi
            if [[ -z "${!key:-}" ]]; then
                export "$key=${line#*=}"
            fi
            ;;
    esac
done < "$MARKETHUB_ENV_PATH"
export MARKETHUB_RUNTIME_ROOT="${MARKETHUB_RUNTIME_ROOT:-$default_root}"
exec "${MARKETHUB_PYTHON:-$MARKETHUB_RUNTIME_ROOT/.venv/bin/python}" \
    "${MARKETHUB_SUSPENSION_RECONCILE_SCRIPT:-$MARKETHUB_RUNTIME_ROOT/scripts/reconcile-stock-intraday-suspensions.py}" "$@"
