#!/usr/bin/env bash
# Nightly: update a project's clone, rebuild its agent, delete the agent's old templates.
# Usage: nightly.sh <agent> <clone>     e.g. nightly.sh my-coder ~/my-project
# The clone must have the branch to build checked out, without local commits.
# A failed build deletes nothing: new actors go on using the last ready template.
#
# crontab, 21:00 from Sunday to Thursday:
#   0 21 * * 0-4 $HOME/tarkan/bin/nightly.sh my-coder $HOME/my-project >> $HOME/.tarkan/var/nightly.log 2>&1
set -euo pipefail
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

AGENT=${1:?usage: nightly.sh <agent> <clone>}
CLONE=${2:?usage: nightly.sh <agent> <clone>}
TARKAN_HOME=${TARKAN_HOME:-$HOME/.tarkan}
export TARKAN_HOME KUBECONFIG=$TARKAN_HOME/var/kubeconfig

log() { echo "$(date '+%F %T') $*"; }

exec 9>"/tmp/tarkan-nightly-$AGENT.lock"
flock -n 9 || { log "already running"; exit 1; }
trap 'log "end, exit code $?"' EXIT

SPACE=$(awk '$1 == "space:" {print $2}' "$TARKAN_HOME/agents/$AGENT/agent.yaml")
[[ -n $SPACE ]] || { log "no space in the agent.yaml of $AGENT"; exit 1; }

BRANCH=$(git -C "$CLONE" symbolic-ref --short HEAD)
log "update $CLONE, branch $BRANCH"
# cron has no passphrase for an SSH key, so fetch over HTTPS with the token the
# agent uses. Environment variables keep it out of ps and logs.
URL=$(git -C "$CLONE" remote get-url origin | sed -E 's#^(ssh://)?git@[^:/]+[:/]#https://github.com/#')
BASIC=$(kubectl get secret -n "$SPACE-secrets" github -o jsonpath='{.data.basic}' | base64 -d)
GIT_TERMINAL_PROMPT=0 GIT_CONFIG_COUNT=1 \
GIT_CONFIG_KEY_0="http.https://github.com/.extraHeader" \
GIT_CONFIG_VALUE_0="Authorization: Basic $BASIC" \
  git -C "$CLONE" fetch -q "$URL" "$BRANCH"
unset BASIC
git -C "$CLONE" merge -q --ff-only FETCH_HEAD
log "at $(git -C "$CLONE" log -1 --format='%h, %cd')"

log "build $AGENT"
BUILT=$(tarkan build "$AGENT" | tee /dev/stderr | awk '$1 == "Built" {sub(/\.$/, "", $2); print $2}')
[[ $BUILT == "$AGENT"-* ]] || { log "tarkan build named no template"; exit 1; }

log "delete old templates without actors"
# Substrate would delete a template in use, so stop if an actor's template is unknown.
USED=$(kubectl ate get actors -a "$SPACE" -o json \
  | jq -r '.actors[]? | .actorTemplate.name // error("an actor has no template")')
TEMPLATES=$(kubectl ate get actor-templates -a "$SPACE" -o json \
  | jq -r --arg agent "$AGENT" '.actorTemplates[]?.metadata.name
      | select(startswith($agent + "-") and (ltrimstr($agent + "-") | test("^[0-9]{8}-[0-9]{4,6}$")))')
for template in $TEMPLATES; do
  # Names end in a timestamp: leave the new one and anything built after it.
  [[ $template < $BUILT ]] || continue
  if grep -qxF "$template" <<<"$USED"; then
    log "  keep $template, it has actors"
  else
    kubectl ate delete actor-template "$template" -a "$SPACE"
    rm -rf "$TARKAN_HOME/var/builds/$AGENT/$template"
  fi
done

# Every build leaves the image before it without a tag.
docker image prune -f
