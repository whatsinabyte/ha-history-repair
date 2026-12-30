#!/bin/bash
# One-time development setup: everything a fresh checkout needs beyond `git clone`.
# Safe to re-run; every step acts only when its target is missing or out of date.
#
#   ./dev/setup.sh            set everything up
#   ./dev/setup.sh --check    report what is missing, changing nothing
#   ./dev/setup.sh --doctor   run lint, type check, static analysis and the tests
#
# What it does not do: install system packages (Python, Docker, shellcheck, uv, gh)
# or log in to GitHub. It names what is missing and how to check for it.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="setup"
case "${1:-}" in
    "") ;;
    --check) MODE="check" ;;
    --doctor) MODE="doctor" ;;
    *)
        echo "usage: $0 [--check | --doctor]" >&2
        exit 2
        ;;
esac

ok() { echo "  [ok]   $1"; }
todo() { echo "  [todo] $1"; }
info() { echo "==> $1"; }

cd "${REPO}"
VENV=".venv-check"
PY="${VENV}/bin/python"

if [ "${MODE}" = "doctor" ]; then
    if [ ! -x "${PY}" ]; then
        echo "  [FAIL] ${VENV} does not exist; run ./dev/setup.sh first." >&2
        exit 1
    fi
    failed=0
    run() {
        local label="$1"
        shift
        echo "--- ${label} ---"
        if "$@"; then
            ok "${label}"
        else
            echo "  [FAIL] ${label}"
            failed=1
        fi
        echo
    }
    info "Doctor: running every check for real"
    echo
    run "ruff check" "${PY}" -m ruff check app/ tests/
    run "ruff format" "${PY}" -m ruff format --check app/ tests/
    run "mypy" "${PY}" -m mypy app/
    run "vulture" "${PY}" -m vulture app/ --min-confidence 80
    # bandit logs one warning per annotated "# nosec" line; only findings matter here.
    run "bandit" bash -c "'${PY}' -m bandit -q -r app/ 2>&1 | grep -v ' WARNING '; exit \"\${PIPESTATUS[0]}\""
    run "pip check" "${VENV}/bin/pip" check
    if command -v shellcheck >/dev/null 2>&1; then
        run "shellcheck" shellcheck run.sh run-mutmut.sh dev/*.sh
    else
        echo "--- shellcheck ---"
        echo "shellcheck is not installed; skipping."
        echo
    fi
    run "pytest" "${PY}" -m pytest -q
    if [ "${failed}" -ne 0 ]; then
        echo "==> Doctor found problems; see the [FAIL] lines above."
        exit 1
    fi
    echo "==> Doctor: everything healthy."
    exit 0
fi

# ---------------------------------------------------------------------------
# 1. The Python environment. CI tests 3.14, the version the add-on image runs.
# ---------------------------------------------------------------------------
info "Python environment"

if [ ! -x "${PY}" ]; then
    if [ "${MODE}" = "check" ]; then
        todo "${VENV} does not exist (would run: python3 -m venv ${VENV})"
    else
        BASE_PYTHON="$(command -v python3.14 || command -v python3 || true)"
        if [ -z "${BASE_PYTHON}" ]; then
            echo "  [FAIL] python3 not found; install Python 3.14 or later." >&2
            exit 1
        fi
        version="$("${BASE_PYTHON}" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
        if ! "${BASE_PYTHON}" -c 'import sys; sys.exit(sys.version_info < (3, 14))'; then
            echo "  [FAIL] ${BASE_PYTHON} is Python ${version}; this project needs 3.14 or later." >&2
            exit 1
        fi
        "${BASE_PYTHON}" -m venv "${VENV}"
        ok "Created ${VENV} with Python ${version}"
    fi
else
    ok "${VENV} exists ($("${PY}" --version 2>&1))"
fi

if [ "${MODE}" = "setup" ] && [ -x "${PY}" ]; then
    info "Installing the Python dependencies"
    "${PY}" -m pip install -q --upgrade pip
    "${PY}" -m pip install -q -r requirements-dev.txt
    ok "Dependencies up to date"
elif [ -x "${PY}" ]; then
    if "${PY}" -m pip check >/dev/null 2>&1; then
        ok "Installed packages are consistent (pip check)"
    else
        todo "pip check reports a problem (re-run ./dev/setup.sh)"
    fi
fi

# ---------------------------------------------------------------------------
# 2. The git hook.
# ---------------------------------------------------------------------------
info "pre-commit hook"
if [ -f ".git/hooks/pre-commit" ] && grep -q "pre-commit" .git/hooks/pre-commit 2>/dev/null; then
    ok "hook installed"
elif [ "${MODE}" = "check" ] || [ ! -x "${VENV}/bin/pre-commit" ]; then
    todo "hook not installed (would run: ${VENV}/bin/pre-commit install)"
else
    "${VENV}/bin/pre-commit" install
    ok "hook installed"
fi

# ---------------------------------------------------------------------------
# 3. The browser tests need Playwright's browsers.
# ---------------------------------------------------------------------------
info "Playwright browsers"
has_browser() {
    # Playwright keeps its browsers in one cache directory per user.
    local dir
    for dir in "${PLAYWRIGHT_BROWSERS_PATH:-}" "${HOME}/Library/Caches/ms-playwright" "${HOME}/.cache/ms-playwright"; do
        if [ -n "${dir}" ] && compgen -G "${dir}/$1-*" >/dev/null; then
            return 0
        fi
    done
    return 1
}
if [ -x "${VENV}/bin/playwright" ]; then
    if [ "${MODE}" = "setup" ]; then
        "${VENV}/bin/playwright" install chromium webkit
        ok "chromium and webkit installed"
    else
        for browser in chromium webkit; do
            if has_browser "${browser}"; then
                ok "${browser} installed"
            else
                todo "${browser} missing (tests/test_browser.py needs it; ./dev/setup.sh installs it)"
            fi
        done
    fi
else
    todo "playwright is not installed yet"
fi

# ---------------------------------------------------------------------------
# 4. Optional tools. Reported, never installed.
# ---------------------------------------------------------------------------
info "Optional tools"
# On an Intel Mac Homebrew is not an option (it dropped Intel support), so the
# hints name MacPorts there. They are only printed; nothing is installed.
install_hint() {
    if [ "$(uname -s)" = "Darwin" ]; then
        echo " (MacPorts: sudo port install $1)"
    fi
}
for tool in shellcheck gh docker uv; do
    if command -v "${tool}" >/dev/null 2>&1; then
        ok "${tool} found"
    else
        case "${tool}" in
            shellcheck) todo "shellcheck not found; the pre-commit hook and doctor skip it$(install_hint shellcheck)" ;;
            gh) todo "gh not found (the GitHub CLI, for pull requests)$(install_hint gh)" ;;
            docker) todo "docker not found (the MariaDB, PostgreSQL and image checks in dev/)$(install_hint "docker colima docker-compose")" ;;
            uv) todo "uv not found (only needed for .venv-ha-schema, see CONTRIBUTING.md)$(install_hint uv)" ;;
        esac
    fi
done
if [ "$(uname -s)" = "Darwin" ] && command -v docker >/dev/null 2>&1; then
    # On macOS the Docker daemon runs in a Colima VM, which must be started first.
    if ! command -v colima >/dev/null 2>&1; then
        todo "colima not found; docker needs it on macOS$(install_hint colima)"
    elif colima status >/dev/null 2>&1; then
        ok "colima running"
    else
        todo "colima is stopped; start it before the database checks: colima start --cpu 4 --memory 4"
    fi
fi
if [ -d ".venv-ha-schema" ]; then
    ok ".venv-ha-schema exists"
else
    todo ".venv-ha-schema missing (only needed to build a test recorder schema, see CONTRIBUTING.md)"
fi

echo
info "Done. Run with --check to see the status without changing anything."
