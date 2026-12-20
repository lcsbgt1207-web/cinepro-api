#!/usr/bin/env bash
# Déploiement automatique sur omen.
# Lancé par systemd (timer, toutes les 2 minutes). Il :
#   1. regarde si la branche suivie a un nouveau commit sur GitHub ;
#   2. refuse de déployer seul si le commit touche à des fichiers "système" (Dockerfile, compose, deploy/, .github/) ;
#   3. attend que la CI GitHub soit verte sur ce commit ;
#   4. tire, reconstruit, relance, et vérifie que l'appli répond ;
#   5. si elle ne répond pas, revient à la version précédente ;
#   6. envoie une notification (ntfy) si l'URL est configurée.
# Aucun jeton n'est nécessaire : les dépôts sont publics et omen ne fait que lire.
set -uo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR" || exit 1
# shellcheck source=/dev/null
source "$REPO_DIR/deploy/auto-deploy.conf"
: "${OWNER_REPO:?OWNER_REPO manquant}" "${HEALTH_URL:?HEALTH_URL manquant}"
BRANCH="${BRANCH:-main}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-90}"
NTFY_FILE="${NTFY_FILE:-$HOME/.config/deploy/ntfy-url}"
GIT_DIR_PATH="$(git rev-parse --git-dir)"
STATE="$GIT_DIR_PATH/auto-deploy-state"
SYSTEM_REGEX='(^|/)Dockerfile[^/]*$|(^|/)docker-compose[^/]*\.ya?ml$|^deploy/|^\.github/|(^|/)\.dockerignore$'

log() { echo "[auto-deploy $OWNER_REPO] $*"; }

notify() {
  log "$*"
  if [[ -r "$NTFY_FILE" ]]; then
    curl -fsS -m 10 -H "Title: $OWNER_REPO" -d "$*" "$(cat "$NTFY_FILE")" >/dev/null 2>&1 || true
  fi
}

# Une seule exécution à la fois.
exec 9>"$GIT_DIR_PATH/auto-deploy.lock"
flock -n 9 || exit 0

if ! git fetch -q origin "$BRANCH"; then
  log "git fetch a échoué (réseau ?), nouvel essai au prochain passage."
  exit 0
fi

LOCAL="$(git rev-parse HEAD)"
REMOTE="$(git rev-parse "origin/$BRANCH")"
[[ "$LOCAL" == "$REMOTE" ]] && exit 0

# Ne prévenir qu'une fois par commit et par raison.
already() {
  local reason="$1"
  grep -qxF -- "$REMOTE:$reason" "$STATE" 2>/dev/null
}
mark() {
  local reason="$1"
  echo "$REMOTE:$reason" >> "$STATE"
}

SHORT="$(git rev-parse --short "$REMOTE")"
SUBJECT="$(git log -1 --format=%s "$REMOTE")"

# --- Garde-fou : fichiers système = déploiement manuel -----------------------
if git diff --name-only "$LOCAL" "$REMOTE" | grep -Eq "$SYSTEM_REGEX"; then
  if ! already manual; then
    notify "Commit $SHORT ($SUBJECT) touche à des fichiers système : déploiement manuel requis (git pull puis docker compose up -d --build)."
    mark manual
  fi
  exit 0
fi

# --- CI GitHub ---------------------------------------------------------------
CI_JSON="$(curl -fsS -m 20 -H 'Accept: application/vnd.github+json' \
  "https://api.github.com/repos/$OWNER_REPO/commits/$REMOTE/check-runs?per_page=100")" || {
  log "API GitHub injoignable, nouvel essai au prochain passage."
  exit 0
}
CI="$(printf '%s' "$CI_JSON" | python3 -c '
import json, sys
runs = json.load(sys.stdin).get("check_runs", [])
if not runs:
    print("none")
elif any(r["status"] != "completed" for r in runs):
    print("pending")
elif all(r["conclusion"] in ("success", "skipped", "neutral") for r in runs):
    print("success")
else:
    print("failure")
')"
case "$CI" in
  success) ;;
  none|pending) log "CI $CI pour $SHORT, j'attends."; exit 0 ;;
  *)
    if ! already ci-failed; then
      notify "CI en échec sur $SHORT ($SUBJECT) : pas de déploiement."
      mark ci-failed
    fi
    exit 0 ;;
esac

# --- Déploiement -------------------------------------------------------------
# Un commit qui a déjà échoué n'est pas retenté en boucle : il faut un nouveau commit.
if already deploy-failed; then
  exit 0
fi

wait_healthy() {
  local waited=0
  while [[ "$waited" -lt "$HEALTH_TIMEOUT" ]]; do
    if curl -fsS -m 5 -o /dev/null "$HEALTH_URL"; then return 0; fi
    sleep 3
    waited=$((waited + 3))
  done
  return 1
}

deploy() {
  docker compose up -d --build && wait_healthy
}

PREV="$LOCAL"
log "Déploiement de $SHORT ($SUBJECT)."
if ! git merge --ff-only -q "$REMOTE"; then
  notify "Fusion impossible (historique divergent) pour $SHORT : intervention manuelle."
  exit 1
fi

if deploy; then
  notify "En ligne : $SHORT ($SUBJECT)."
  exit 0
fi

# --- Retour arrière ----------------------------------------------------------
log "Échec du déploiement de $SHORT, retour à $(git rev-parse --short "$PREV")."
git reset -q --hard "$PREV"
if docker compose up -d --build && wait_healthy; then
  notify "ÉCHEC du déploiement de $SHORT ($SUBJECT). Retour automatique à la version précédente. Regarde : docker compose logs --tail 50"
  mark deploy-failed
else
  notify "ÉCHEC du déploiement de $SHORT ET du retour arrière. Intervention manuelle nécessaire."
  mark deploy-failed
fi
exit 1
