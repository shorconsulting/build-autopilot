#!/usr/bin/env bash
# Install (or update) the repair-rounds timer on this machine: a launchd agent on macOS, a systemd user timer on
# Linux. It runs scripts/repair-cron.sh every repair.every_minutes (20), whichever Claude account is signed in to the
# CLI here, so repairs never depend on one account's scheduled task. Idempotent: re-run it to change the settings.
#
#   REPOS="HPortHealth/app" bash scripts/install-repair-timer.sh            # writes ~/.build-autopilot/repair.env
#   REPAIR_EVERY_MIN=30 REPOS="o/a o/b" DRY_RUN=1 bash scripts/install-repair-timer.sh
#   bash scripts/install-repair-timer.sh --uninstall
#
# Run it from a git clone of build-autopilot (not the plugin cache), so the pass can update itself from origin/main.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
BASE="$HOME/.build-autopilot"
ENV_FILE="$BASE/repair.env"
EVERY="${REPAIR_EVERY_MIN:-20}"
LABEL="com.buildautopilot.repair"
mkdir -p -m 700 "$BASE"

case "${1:-}" in
  --uninstall)
    if [ "$(uname)" = Darwin ]; then
      launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
      rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
    else
      systemctl --user disable --now build-autopilot-repair.timer 2>/dev/null || true
      rm -f "$HOME/.config/systemd/user/build-autopilot-repair.service" "$HOME/.config/systemd/user/build-autopilot-repair.timer"
      systemctl --user daemon-reload 2>/dev/null || true
    fi
    echo "repair timer removed (settings kept in $ENV_FILE)"
    exit 0
    ;;
esac

if [ -n "${REPOS:-}" ] || [ ! -f "$ENV_FILE" ]; then
  {
    echo "# Build Autopilot repair rounds (scripts/repair-cron.sh reads this each pass)"
    echo "REPOS=\"${REPOS:-}\""
    echo "AGENT_CMD=\"${AGENT_CMD:-claude -p --permission-mode acceptEdits}\""
    echo "MAX_PER_PASS=\"${MAX_PER_PASS:-}\""
    echo "DRY_RUN=\"${DRY_RUN:-}\""
    echo "NO_AI=\"${NO_AI:-}\""
  } > "$ENV_FILE"
  chmod 600 "$ENV_FILE"
fi

if [ "$(uname)" = Darwin ]; then
  plist="$HOME/Library/LaunchAgents/$LABEL.plist"
  mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
  cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$HERE/repair-cron.sh</string></array>
  <key>StartInterval</key><integer>$((EVERY * 60))</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/build-autopilot-repair.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/build-autopilot-repair.log</string>
</dict>
</plist>
PLIST
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$plist"
  echo "repair timer installed: every $EVERY min; log ~/Library/Logs/build-autopilot-repair.log; settings $ENV_FILE"
else
  unit="$HOME/.config/systemd/user"
  mkdir -p "$unit"
  cat > "$unit/build-autopilot-repair.service" <<UNIT
[Unit]
Description=Build Autopilot repair rounds (one pass)

[Service]
Type=oneshot
ExecStart=/bin/bash $HERE/repair-cron.sh
TimeoutStartSec=3h
UNIT
  cat > "$unit/build-autopilot-repair.timer" <<UNIT
[Unit]
Description=Build Autopilot repair rounds every $EVERY minutes

[Timer]
OnBootSec=5min
OnUnitInactiveSec=${EVERY}min
Persistent=true

[Install]
WantedBy=timers.target
UNIT
  systemctl --user daemon-reload
  systemctl --user enable --now build-autopilot-repair.timer
  echo "repair timer installed: every $EVERY min; log: journalctl --user -u build-autopilot-repair; settings $ENV_FILE"
  echo "(run 'loginctl enable-linger $USER' once so it runs while you are logged out)"
fi
