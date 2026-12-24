#!/usr/bin/env bash
# Pulls the `live` branch and rebuilds when it moves. Run every minute by the
# binjamin-update systemd timer (deploy/README.md, "Auto-deploy"). GitHub only moves `live`
# after the tests pass on main, so nothing has to log in to this server to deploy.
set -euo pipefail

# Run from a copy: the reset below rewrites this file while bash is still reading it.
if [ -z "${BINJAMIN_UPDATE_COPY:-}" ]; then
  cp "$0" /tmp/binjamin-autoupdate.sh
  BINJAMIN_UPDATE_COPY=1 exec bash /tmp/binjamin-autoupdate.sh "$@"
fi

cd "$HOME/binbot"
# One run at a time: a slow build must never overlap the next timer tick (two overlapping
# deploys once left Caddy created but never started, and the site was down).
exec 9>/tmp/binjamin-autoupdate.lock
flock -n 9 || exit 0

C="docker compose -f deploy/docker-compose.prod.yml"
ENV=deploy/.env.production
ALERTED=/tmp/binjamin-down-alerted

# Nothing, not an error, when it isn't there: with pipefail that would stop the whole script.
envval() { { grep -E "^$1=" "$ENV" 2>/dev/null || true; } | tail -1 | cut -d= -f2- | tr -d "\"'"; }

# A setting, or its default when the file doesn't have it at all (there but empty means off).
setting() { if grep -qE "^$1=" "$ENV" 2>/dev/null; then envval "$1"; else echo "$2"; fi; }

# A message to the team's alerts channel in Slack (SLACK_ALERTS_CHANNEL, with SLACK_ALERT_MENTION).
# The defaults are the app's own (app/core/config.py).
alert() {
  local token channel mention
  token=$(envval SLACK_BOT_TOKEN)
  channel=$(setting SLACK_ALERTS_CHANNEL binjamin-inbox)
  mention=$(setting SLACK_ALERT_MENTION "<@U0C2FMB5RHD>")
  [ -n "$token" ] && [ -n "$channel" ] || return 0
  python3 - "$token" "$channel" "$mention $1" <<'PY' || true
import json, sys, urllib.request
token, channel, text = sys.argv[1:4]
req = urllib.request.Request("https://slack.com/api/chat.postMessage",
    data=json.dumps({"channel": channel, "text": text.strip(), "unfurl_links": False}).encode(),
    headers={"Authorization": "Bearer " + token, "Content-Type": "application/json; charset=utf-8"})
said = json.load(urllib.request.urlopen(req, timeout=10))
if not said.get("ok"):  # Slack answers 200 even when it refuses
    sys.exit(f"Slack didn't take the alert: {said.get('error')}")
PY
}

# Services that should be running but aren't (Created, Exited, missing).
down() {
  comm -23 <($C config --services | sort) <($C ps --services --status running | sort)
}

# Said once when the disk is nearly full, while there's still time to clear it: a full one stops the
# database.
disk() {
  local used said=/tmp/binjamin-disk-said
  used=$(df --output=pcent / | tail -1 | tr -dc 0-9)
  if [ "${used:-0}" -ge 88 ] && [ ! -f "$said" ]; then
    touch "$said"
    alert ":floppy_disk: The server's disk is ${used}% full. On the server: docker system df says what's using it."
  elif [ "${used:-0}" -lt 80 ]; then
    rm -f "$said"
  fi
}

# Every container up and the site answering through Caddy. Checked on every run, deploy or
# not, so a container that stops for any reason is restarted within a couple of minutes.
check_all() {
  local missing domain
  disk || true
  missing=$(down)
  if [ -n "$missing" ]; then
    echo "not running: $(echo $missing); starting them" >&2
    $C up -d >/dev/null 2>&1 || true
    sleep 10
    missing=$(down)
  fi
  domain=$(envval DOMAIN)
  if [ -z "$missing" ] && { [ -z "$domain" ] || curl -fsS -o /dev/null --max-time 15 "https://$domain/api/health"; }; then
    if [ -f "$ALERTED" ]; then
      rm -f "$ALERTED"
      alert ":white_check_mark: binjamin.uk is back: every container is running and the site answers."
    fi
    return 0
  fi
  if [ ! -f "$ALERTED" ]; then  # once per outage, not every 2 minutes
    touch "$ALERTED"
    alert ":rotating_light: binjamin.uk needs a look: ${missing:+not running: $(echo $missing). }${domain:+$(curl -fsS -o /dev/null --max-time 15 "https://$domain/api/health" 2>/dev/null || echo "the site isn't answering. ")}Tried restarting once. On the server: docker ps -a, then flock /tmp/binjamin-autoupdate.lock docker compose -f deploy/docker-compose.prod.yml up -d"
  fi
  return 1
}

# What Claude has read off councils' Christmas pages since the last deploy: entries added to
# app/data/christmas on a branch of its own, so a street's list doesn't wait for a deploy. They can
# let a list go out, when the council's calendar agrees; they never change a date
# (app/services/jobs.py). The app turns away an entry that isn't sound.
FACTS=claude/council-facts
facts() {
  local rev f
  git fetch -q origin "+refs/heads/$FACTS:refs/remotes/origin/$FACTS" 2>/dev/null || return 0
  rev=$(git rev-parse -q --verify "refs/remotes/origin/$FACTS") || return 0
  [ "$rev" != "$(cat /tmp/binjamin-facts 2>/dev/null)" ] || return 0
  for f in $(git diff --name-only --diff-filter=AM "HEAD...$rev" -- app/data/christmas | grep '/[a-z]\.json$' || true); do
    git show "$rev:$f" | $C exec -T worker python -m app.tools.ops add-page || return 0  # next run tries again
  done
  echo "$rev" > /tmp/binjamin-facts
}

git fetch -q origin live
new=$(git rev-parse origin/live)
old=$(git rev-parse HEAD)
if [ "$new" = "$old" ]; then facts || true; check_all || exit 1; exit 0; fi
# Forward only: if this server is already ahead of live (started by hand from a newer main),
# wait for live to catch up rather than going back to an older version.
if git merge-base --is-ancestor "$new" "$old"; then check_all || exit 1; exit 0; fi

# Reminders go out on the hour, 4pm to 9pm in London, which is 15:00 to 21:00 UTC across summer and winter.
# An update takes about three minutes and restarts the worker that sends them, so from ten to until five
# past those hours it waits. Nobody has to time a merge.
sending() {
  local h m
  h=$((10#$(date -u +%H))) m=$((10#$(date -u +%M)))
  if [ "$m" -ge 50 ]; then h=$((h + 1)); elif [ "$m" -ge 5 ]; then return 1; fi
  [ "$h" -ge 15 ] && [ "$h" -le 21 ]
}
# By hand, for something that can't wait: BINJAMIN_UPDATE_NOW=1 bash deploy/autoupdate.sh
if [ -z "${BINJAMIN_UPDATE_NOW:-}" ] && sending; then
  echo "${new:0:7} waits until the reminders have gone"
  check_all || exit 1
  exit 0
fi

healthy() {
  for _ in $(seq 1 30); do
    if $C exec -T api python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/api/health')" 2>/dev/null; then
      return 0
    fi
    sleep 3
  done
  return 1
}

echo "updating ${old:0:7} -> ${new:0:7}"
# Only hosted/ pages changed: copy them into the running api container (it reads them per request)
# instead of rebuilding, so a page edit is live within seconds of the server noticing it.
changed=$(git diff --name-only "$old" "$new")
if [ -n "$changed" ] && ! echo "$changed" | grep -qv '^hosted/'; then
  git reset -q --hard "$new"
  api=$($C ps -q api)
  if [ -n "$api" ] && docker cp hosted/. "$api":/srv/hosted/; then
    echo "live on ${new:0:7} (pages only, copied without a rebuild)"
    check_all || exit 1
    exit 0
  fi
  echo "couldn't copy the pages in; rebuilding instead" >&2
fi
git reset -q --hard "$new"
$C up -d --build
if healthy; then
  # Pick up a Caddyfile change. It's bind-mounted as a single file, and git replaces the file
  # rather than editing it, so the running container keeps reading the old copy: a reload isn't
  # enough, Caddy has to restart to see the new one.
  if git diff --name-only "$old" "$new" | grep -qx 'deploy/Caddyfile'; then
    $C restart caddy >/dev/null 2>&1 || true
  else
    $C exec -T caddy caddy reload --config /etc/caddy/Caddyfile >/dev/null 2>&1 || true
  fi
  echo "live on ${new:0:7}"
  docker image prune -f >/dev/null
  # Every build leaves its layers behind: 50 GB of an 80 GB disk by 22 Dec 2026. Keep the newest
  # few, which are what makes the next one quick.
  docker builder prune -f --max-used-space 8GB >/dev/null 2>&1 || docker builder prune -f --filter until=72h >/dev/null 2>&1 || true
  check_all || exit 1
  exit 0
fi

echo "the site didn't come back on ${new:0:7}; going back to ${old:0:7}" >&2
git reset -q --hard "$old"
$C up -d --build
healthy && echo "back on ${old:0:7}" >&2
alert ":warning: Deploy of ${new:0:7} didn't come up healthy, so the server went back to ${old:0:7}."
check_all || true
exit 1
