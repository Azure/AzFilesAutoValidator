#!/usr/bin/env bash
# Who gets the e-mail from a test run (a run on any branch but master).
#
# Prints `to=<comma-separated addresses>` for $GITHUB_OUTPUT; empty means send
# nothing. In order:
#   1. NOTIFY_RECIPIENTS_TEST, when set, is used as is;
#   2. otherwise the person who started the run (the e-mail on their latest
#      commit in this repo) and the branch owner (the author of the checked-out
#      branch's latest commit).
# Only addresses in ALLOWED_DOMAIN are kept, so a private "noreply" address or
# an outside one is never mailed.
#
# Env: NOTIFY_RECIPIENTS_TEST, ACTOR (github.triggering_actor), GITHUB_REPOSITORY,
#      GH_TOKEN, ALLOWED_DOMAIN (default microsoft.com).
set -uo pipefail

if [ -n "${NOTIFY_RECIPIENTS_TEST:-}" ]; then
  echo "to=${NOTIFY_RECIPIENTS_TEST}"
  exit 0
fi

domain="$(printf '%s' "${ALLOWED_DOMAIN:-microsoft.com}" | tr '[:upper:]' '[:lower:]')"
candidates=()

if [ -n "${ACTOR:-}" ] && [ -n "${GITHUB_REPOSITORY:-}" ]; then
  actor_email="$(gh api "repos/${GITHUB_REPOSITORY}/commits?author=${ACTOR}&per_page=1" \
    --jq '.[0].commit.author.email // empty' 2>/dev/null || true)"
  candidates+=("$actor_email")
fi
candidates+=("$(git log -1 --format=%ae 2>/dev/null || true)")

recipients=()
for email in "${candidates[@]}"; do
  email="$(printf '%s' "$email" | tr '[:upper:]' '[:lower:]')"
  case "$email" in
    *"@${domain}") ;;
    *) continue ;;
  esac
  for seen in "${recipients[@]:-}"; do
    [ "$seen" = "$email" ] && continue 2
  done
  recipients+=("$email")
done

if [ "${#recipients[@]}" -eq 0 ]; then
  echo "No @${domain} address found for '${ACTOR:-?}' or the branch owner; this test run sends no e-mail." >&2
  echo "to="
  exit 0
fi
(IFS=,; echo "to=${recipients[*]}")
