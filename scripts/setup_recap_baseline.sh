#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
WORKSPACE_ROOT="$(cd "${REPO_ROOT}/.." && pwd)"

RECAP_SCRATCH="${RECAP_SCRATCH:-${WORKSPACE_ROOT}/.tmp/recap-bounded}"
RECAP_REPO_DIR="${RECAP_REPO_DIR:-${RECAP_SCRATCH}/upstream-ReCAP}"
RECAP_VENV="${RECAP_VENV:-${RECAP_SCRATCH}/venv}"
RECAP_PIP_CACHE="${RECAP_PIP_CACHE:-${RECAP_SCRATCH}/pip-cache}"
RECAP_GIT_URL="${RECAP_GIT_URL:-https://github.com/northeastern-datalab/ReCAP.git}"
RECAP_COMMIT="225f94b643a6dbba9f582d9d21eb1b3091daaee5"
DUCKDB_VERSION="${DUCKDB_VERSION:-1.4.4}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

mkdir -p "${RECAP_SCRATCH}" "${RECAP_PIP_CACHE}" "${RECAP_SCRATCH}/pytest-upstream"

export TMPDIR="${RECAP_SCRATCH}"
export TMP="${RECAP_SCRATCH}"
export TEMP="${RECAP_SCRATCH}"
export GOTMPDIR="${RECAP_SCRATCH}"
export SQLITE_TMPDIR="${RECAP_SCRATCH}"
export PIP_CACHE_DIR="${RECAP_PIP_CACHE}"
export PYTHONDONTWRITEBYTECODE=1

echo "[setup_recap] Scratch dir: ${RECAP_SCRATCH}"
echo "[setup_recap] Pinned ReCAP commit: ${RECAP_COMMIT}"

if [[ ! -d "${RECAP_REPO_DIR}/.git" ]]; then
    echo "[setup_recap] Cloning ${RECAP_GIT_URL} -> ${RECAP_REPO_DIR}"
    git clone --no-checkout "${RECAP_GIT_URL}" "${RECAP_REPO_DIR}"
fi

CURRENT_HEAD="$(git -C "${RECAP_REPO_DIR}" rev-parse HEAD 2>/dev/null || true)"
if [[ "${CURRENT_HEAD}" != "${RECAP_COMMIT}" || ! -f "${RECAP_REPO_DIR}/compiler/pyproject.toml" ]]; then
    if ! git -C "${RECAP_REPO_DIR}" cat-file -e "${RECAP_COMMIT}^{commit}" 2>/dev/null; then
        echo "[setup_recap] Fetching pinned commit ${RECAP_COMMIT}"
        git -C "${RECAP_REPO_DIR}" fetch --depth=1 origin "${RECAP_COMMIT}" || git -C "${RECAP_REPO_DIR}" fetch origin
    fi
    git -C "${RECAP_REPO_DIR}" checkout --force --detach "${RECAP_COMMIT}"
fi

ACTUAL_HEAD="$(git -C "${RECAP_REPO_DIR}" rev-parse HEAD)"
if [[ "${ACTUAL_HEAD}" != "${RECAP_COMMIT}" ]]; then
    echo "[setup_recap] FATAL: expected HEAD=${RECAP_COMMIT}, got ${ACTUAL_HEAD}" >&2
    exit 1
fi
echo "[setup_recap] Verified upstream ReCAP HEAD: ${ACTUAL_HEAD}"

if [[ ! -x "${RECAP_VENV}/bin/python" ]]; then
    echo "[setup_recap] Creating virtualenv at ${RECAP_VENV}"
    "${PYTHON_BIN}" -m venv "${RECAP_VENV}"
fi

VENV_PY="${RECAP_VENV}/bin/python"
echo "[setup_recap] Installing dependencies (duckdb==${DUCKDB_VERSION}, pandas, pyformlang, sqlglot, pytest)"
"${VENV_PY}" -m pip install --cache-dir "${RECAP_PIP_CACHE}" --upgrade pip
"${VENV_PY}" -m pip install --cache-dir "${RECAP_PIP_CACHE}" \
    "duckdb==${DUCKDB_VERSION}" \
    "pandas" \
    "pyformlang" \
    "sqlglot" \
    "pytest"

echo "[setup_recap] Installing upstream ReCAP compiler editable (--no-deps)"
"${VENV_PY}" -m pip install --cache-dir "${RECAP_PIP_CACHE}" --no-deps --no-build-isolation \
    -e "${RECAP_REPO_DIR}/compiler" || \
"${VENV_PY}" -m pip install --cache-dir "${RECAP_PIP_CACHE}" --no-deps \
    -e "${RECAP_REPO_DIR}/compiler"

echo "[setup_recap] Installed package versions:"
"${VENV_PY}" -c "
import duckdb, pandas, pyformlang, sqlglot, pytest, recap_compiler
print('  duckdb:', duckdb.__version__)
print('  pandas:', pandas.__version__)
print('  pyformlang:', getattr(pyformlang, '__version__', 'installed'))
print('  sqlglot:', sqlglot.__version__)
print('  pytest:', pytest.__version__)
print('  recap_compiler:', recap_compiler.__file__)
"

echo "[setup_recap] Running upstream ReCAP compiler tests..."
"${VENV_PY}" -m pytest -q "${RECAP_REPO_DIR}/compiler/tests" \
    --basetemp="${RECAP_SCRATCH}/pytest-upstream"

echo "[setup_recap] SUCCESS"
