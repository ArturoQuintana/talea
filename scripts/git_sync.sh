# shellcheck shell=bash
# Read by server_tick.sh and weekly_maintenance.sh: how the server's clone takes in GitHub's main,
# with a time limit (register T-68). Before a tick no receipt is written until this ends.
#
# ONLY THE NETWORK PART HAS THE LIMIT. The fetch changes no file and moves none of the refs that later
# calls need (the weekly run's push does move origin/main, at its very end). A fetch killed while it
# moves origin/main leaves a .lock; until a person removes it, every fetch that must move that ref fails.
# So it writes to a ref of this run's own name, and not to FETCH_HEAD, which other fetches here share.
#
# Then as before: ff-only first; if local history has DIVERGED (an earlier push was rejected while
# ERCOT/JP Actions pushed to main), rebase our unpushed Data commits onto GitHub's main rather than
# staying stuck forever (incident 2026-11-03..09: a bare --ff-only failed every tick for 6 days;
# ES/DE/GB never reached origin and ERCOT never reached the mirror). The paths are no longer disjoint
# (the weekly run also commits the ots/ proofs of ERCOT and JP), so the rebase is not conflict-free
# by construction; no case is known where both change one file. On a conflict the rebase is aborted
# and the caller continues on local state. Never a force-push; published history is never rewritten.
# Deliberately NOT --autostash: on a dirty tree it can exit 0 with conflict markers left in a data
# file (which `git add Data` would then commit). A dirty tree makes the rebase refuse instead.
NET=(timeout -k 10 120)         # seconds: TERM to git and all it started, KILL only if git itself stays

no_answer() {   # $1: the journal's tag; $2: the exit code. True: git was stopped, and nobody knows how far it got
  case "$2" in
    124) echo "[$1] no answer from GitHub in 120 s (exit 124)";;
    137) echo "[$1] no answer from GitHub: git was killed, by the limit or from outside (exit 137)";;
    127) echo "[$1] GitHub was not asked: timeout or git is missing (exit 127)"; return 1;;
    *) return 1;;
  esac
}

sync_main() {   # $1: the journal's tag. Exit 0: GitHub's main is in; 1: it is not, the journal says why
  local own="refs/sync/$$" got main
  "${NET[@]}" git fetch -q --no-tags --no-auto-maintenance --no-write-fetch-head --refmap= origin "+refs/heads/main:$own"; got=$?
  no_answer "$1" "$got"
  main="$(git rev-parse -q --verify "$own^{commit}")" && git update-ref -d "$own"
  if [ "$got" -eq 0 ] && [ -n "$main" ]; then
    if [ "$(git rev-parse -q --verify refs/remotes/origin/main)" != "$main" ] && ! git update-ref refs/remotes/origin/main "$main"; then
      echo "[$1] GitHub's main was fetched, but origin/main cannot be moved (git's words are above)"
    elif [ "$(git symbolic-ref -q HEAD)" = refs/heads/main ]; then     # as a pull: never off the branch
      git merge --ff-only "$main" || git rebase "$main" && return 0
    fi
  fi
  git rebase --abort 2>/dev/null
  return 1
}
