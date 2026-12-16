#!/usr/bin/env bash
set -euo pipefail
REPO_ROOT="$(git rev-parse --show-toplevel)"
git -C "${REPO_ROOT}" config core.hooksPath .githooks
chmod +x "${REPO_ROOT}"/.githooks/* "${REPO_ROOT}/scripts/verify" "${REPO_ROOT}/scripts/setup_hooks.sh"
echo "HOOKS_CONFIGURED core.hooksPath=.githooks"
