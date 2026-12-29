#!/usr/bin/env bash
# Weekly maintenance (systemd esios-ots-upgrade.timer, Sun 12:00 Madrid):
#   1) refresh the token-route dataset — the independent source
#   2) cross-validate the two routes (a failure lands in git, loudly)
#   3) upgrade pending OpenTimestamps proofs to Bitcoin-anchored ones
#   4) commit whatever changed, then sync with origin and push (retrying)
set -uo pipefail
cd "$(dirname "$0")/.."
export PATH="$HOME/.local/bin:$PATH"
# GitHub's main first, as server_tick.sh does (scripts/git_sync.sh). The old
# `git pull --ff-only || true` hid six days of a diverged clone (incident 2026-11-03..09).
. scripts/git_sync.sh
sync_main weekly || echo "[weekly] pre-run pull failed (continuing on local state)"

PYTHONPATH=tools/esios-fetcher uv run --no-dev python -m esios_fetcher \
  || echo "[weekly] token-route refresh FAILED"

if ! uv run --no-dev python scripts/crosscheck_routes.py; then
  echo "$(date -u +%FT%TZ) cross-check failed or inconclusive" \
    >> Data/CROSSCHECK-ALERTS.log
fi

if ! uv run --no-dev python scripts/audit_ots_manifests.py; then
  echo "$(date -u +%FT%TZ) unstamped ots manifest(s) found" \
    >> Data/OTS-GAPS.log
fi

# Every market's OTS proofs (ES now at Data/es/ots; all markets covered uniformly,
# fixing the old es+de-only list). Data/<slug>/ots/*.txt.ots.
# A proof that already holds a Bitcoin block is skipped. The client would leave it
# as it is and ask no calendar about it, but starting the client once per old proof
# made the run longer each week. The bytes are OpenTimestamps' tag for a Bitcoin
# attestation (the same as BITCOIN_TAG in ots_block_lag.py); a proof that only
# waits on a calendar does not have them. If grep fails, the client is started.
# A damaged proof that still holds the tag is skipped without a word (before, the
# client printed an error for it each Sunday and repaired nothing).
BITCOIN_TAG=$'\x05\x88\x96\x0d\x73\xd7\x19\x01'
for f in Data/*/ots/*.txt.ots; do
  [ -e "$f" ] || continue
  LC_ALL=C grep -aqF -- "$BITCOIN_TAG" "$f" && continue
  uvx --from opentimestamps-client==0.7.2 ots upgrade "$f" || true   # pinned (see __main__.OTS_CLIENT)
done
rm -f Data/*/ots/*.bak

if [ -n "$(git status --porcelain Data)" ]; then
  git add Data
  git commit -m "data: weekly maintenance (route refresh + cross-check + ots upgrade)"
fi

# Sync, then push — the rebase-retry the ERCOT/JP Actions writers use (like
# theirs, without --autostash: a dirty tree must make the pull refuse). This
# run holds the checkout for minutes (the fetch, then one `ots upgrade` per proof
# still waiting for its block) from 12:00 Madrid, inside the ERCOT ladder's usual
# push window, so "origin moved since our pull" is the EXPECTED case here, not a
# rare race: a bare `git push` is
# rejected, and the unit failed exactly that way on 2026-11-08. Runs even when
# this pass committed nothing, so an earlier unpushed commit is flushed too.
# The paths are no longer disjoint (this run also commits the ots/ proofs of ERCOT
# and JP), so the rebase is not conflict-free by construction; no case is known
# where both change one file. A conflict aborts the rebase and leaves local state
# intact. Never a force-push.
said="PUSH-FAILED"
for attempt in 1 2 3; do
  if sync_main weekly; then      # a fresh fetch at each try: it says whether an earlier push arrived
    # the branch, not HEAD: while a tick beside this run rebases, HEAD stands at GitHub's own commit
    git merge-base --is-ancestor refs/heads/main refs/remotes/origin/main && { echo "[weekly] GitHub's main has every commit"; exit 0; }
    said="PUSH-FAILED"
    "${NET[@]}" git push; got=$?
    [ "$got" -ne 0 ] || exit 0
    ! no_answer weekly "$got" || said="NOT KNOWN whether the push arrived"
  fi
  echo "[weekly] $said (attempt $attempt/3)"
  sleep "${WEEKLY_PUSH_RETRY_SLEEP:-5}"
done
echo "[weekly] $said after 3 attempts (once its cause is gone, what still waits goes with the next tick that commits new data, or next Sunday's run)"
exit 1
