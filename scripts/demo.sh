#!/usr/bin/env bash
# Transaction-guarantee demo on real PostgreSQL 17 + Python 3.12, in a throwaway Docker Compose stack.
#
#   scripts/demo.sh            # $100 balance vs two $80 orders (deterministic + free race), with invariants
#   scripts/demo.sh --full     # the whole test suite
#   scripts/demo.sh --isolation "repeatable read"   # the whole suite at another isolation level
#   scripts/demo.sh -- ARGS    # any pytest arguments
#
# Needs only Docker with Compose v2. Uses a unique Compose project: no published ports, no named
# volumes, an internal network without internet, the in-process Stripe mock and no real keys.
# DATABASE_URL / TEST_DATABASE_URL of the host are never read. Everything it created is removed on
# exit, and the exit code is pytest's (non-zero if the database never became ready).
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

isolation="read committed"
case "${1:-}" in
  "") pytest_args=(tests/test_orders_race.py -k two_80 -v -s) ;;
  --full) pytest_args=(-q) ;;
  --isolation) isolation="${2:?an isolation level is required}"; pytest_args=(-q) ;;
  --) shift; pytest_args=("$@") ;;
  *) echo "usage: $0 [--full | --isolation LEVEL | -- PYTEST_ARGS...]" >&2; exit 2 ;;
esac

if ! docker compose version >/dev/null 2>&1; then
  echo "error: Docker with Compose v2 is required (docker compose version failed)" >&2
  exit 2
fi
if ! docker info >/dev/null 2>&1; then
  echo "error: the Docker daemon is not reachable" >&2
  exit 2
fi

project="wallet-demo-$(date +%s)-$$"
compose=(docker compose --project-name "$project" --file scripts/demo/compose.yml)

# shellcheck disable=SC2329  # invoked by the EXIT trap
cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  echo "== removing throwaway stack $project" >&2
  "${compose[@]}" down --volumes --remove-orphans --rmi local --timeout 5 >/dev/null 2>&1 || true
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "== building test image (project $project)" >&2
"${compose[@]}" build --quiet tests

echo "== starting PostgreSQL 17 and waiting until it is ready" >&2
set +e
"${compose[@]}" run --rm --env TEST_ISOLATION="$isolation" tests "${pytest_args[@]}"
rc=$?
set -e

if [ "$rc" -eq 0 ]; then echo "== PASSED" >&2; else echo "== FAILED (exit code $rc)" >&2; fi
exit "$rc"
