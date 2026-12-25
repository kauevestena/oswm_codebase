#!/usr/bin/env bash
set -euo pipefail

OSWM_NODE_URL=https://github.com/kauevestena/opensidewalkmap_beta.git
OSWM_CORE_URL=https://github.com/kauevestena/oswm_codebase.git

if (( $# > 1 )); then
    printf 'Usage: %s [node-directory]\n' "$0" >&2
    exit 2
fi
if (( $# == 1 )); then
    cd -- "$1"
elif [[ ! -f config.py ]]; then
    if [[ ! -d opensidewalkmap_beta ]]; then
        git clone "$OSWM_NODE_URL" opensidewalkmap_beta
    fi
    cd opensidewalkmap_beta
fi
if [[ ! -f config.py ]]; then
    printf 'OSWM node configuration is missing in %s\n' "$PWD" >&2
    exit 2
fi

core_entry=$(git ls-files --stage -- oswm_codebase)
if [[ "$core_entry" == "160000 "* ]]; then
    # Materialize the exact gitlink recorded by legacy nodes.
    git submodule sync --recursive
    git submodule update --init --recursive -- oswm_codebase
elif [[ ! -e oswm_codebase ]]; then
    git clone --branch "${OSWM_CORE_REF:-main}" "$OSWM_CORE_URL" oswm_codebase
fi
if [[ ! -f oswm_codebase/requirements.txt ]]; then
    printf 'OSWM build engine is incomplete at %s/oswm_codebase\n' "$PWD" >&2
    exit 2
fi

"${PYTHON:-python3}" -m venv .venv
.venv/bin/python -m pip install -r oswm_codebase/requirements.txt
printf 'OSWM is ready in %s. Activate with:\n  source %q\n' "$PWD" "$PWD/.venv/bin/activate"
