#!/usr/bin/env bash
# Verify the candidate image on Modal before publishing the Biologix MCP app.
# The base image rebuilds only when a dependency input changes
# (see modal_app.py); code-only changes deploy in minutes.
#
#   scripts/deploy_modal.sh                 # verify runtime and CUDA, then deploy
#   scripts/deploy_modal.sh --skip-verify   # deploy only
#   BIOLOGIX_GPU=A10G scripts/deploy_modal.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

if [[ "${1:-}" != "--skip-verify" ]]; then
  modal run modal_app.py::verify_runtime
  modal run modal_app.py::verify_gpu
fi
modal deploy modal_app.py
