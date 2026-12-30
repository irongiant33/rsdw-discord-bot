# rsdw-discord-bot

Custom, lightweight Discord bot for managing a self-hosted **RuneScape: Dragonwilds** dedicated server on Linux (Debian 13) with **no `LD_PRELOAD` or unofficial game binaries**.

Monitors the server strictly through `systemd`, `RSDragonwilds.log`, and lightweight JSON state files, keeping all management isolated on the VM.

---

## Features

* **Live Status Board:** Maintains and edits a single pinned embed in your target channel with server state (`active`/`inactive`), world name, current `JoinCode`, and SteamCMD update availability.
* **Read-Only Slash Commands:** `/status` and `/joincode` for all server members.
* **Admin-Only Controls** (gated to `ADMIN_USER_IDS`):
  * `/restart` — restarts `dragonwilds.service`
  * `/backup` — runs the backup & SteamCMD update script
  * `/schedule-update <minutes>` — announces a maintenance window, sends a 1-minute warning, runs backup + SteamCMD update, and posts completion with the refreshed `JoinCode`
  * `/schedule-reboot <minutes>` — announces a VM reboot window and schedules `shutdown -r +<minutes>`
  * `/cancel-maintenance` — cancels a pending scheduled update or VM reboot
* **OS & Game Update Awareness:** Polls JSON state files written by `apt`/`unattended-upgrades` hooks and a periodic SteamCMD `buildid` check timer.

---

## 1. Discord Developer Portal Setup

### Create the Bot
1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) and create a **New Application**.
2. Open the **Bot** tab in the left sidebar:
   * Click **Reset Token** and copy the token (keep this secret—never commit it to Git).
   * Leave **Presence Intent**, **Server Members Intent**, and **Message Content Intent** all **OFF**.
   * *(Optional)* Toggle **Public Bot** **OFF** so only you can invite it.

### Invite the Bot (Least Privilege)
1. Go to **OAuth2 → URL Generator**.
2. Under **Scopes**, check:
   * `bot`
   * `applications.commands`
3. Under **Bot Permissions → Text Permissions**, check **only** these four (`permissions=84992`):
   * **View Channels**
   * **Send Messages**
   * **Embed Links**
   * **Read Message History**
4. Copy the generated URL at the bottom, open it in your browser, select your Discord server, and click **Authorize**.
   * *Private channels:* If your target status channel is private, explicitly add the bot/role under **Edit Channel → Permissions** with those same four permissions.

### Gather Numeric IDs (Snowflakes)
In Discord: **User Settings → Advanced → Developer Mode** (ON).
Right-click and copy the numeric IDs (digits only, no quotes or `#`/`@` prefixes):
* **Server Icon** → **Copy Server ID** → `GUILD_ID`
* **Target Text Channel** → **Copy Channel ID** → `STATUS_CHANNEL_ID`
* **Your Username** → **Copy User ID** → `ADMIN_USER_IDS` (comma-separated for multiple admins)

---

## 2. Backend Server Setup (Debian 13 VM)

### Repository & Python Environment (as `runescape`)
```bash
su - runescape
git clone [https://github.com/irongiant33/rsdw-discord-bot.git](https://github.com/irongiant33/rsdw-discord-bot.git) /opt/dragonwilds/rsdw-discord-bot
cd /opt/dragonwilds/rsdw-discord-bot
python3 -m venv venv
venv/bin/pip install -r requirements.txt
install -m 600 .env.example .env
nano .env
```

Example `.env`:
```ini
DISCORD_TOKEN=your-72-char-bot-token
GUILD_ID=1184920384756192837
STATUS_CHANNEL_ID=1184920384756192840
ADMIN_USER_IDS=294817263549102837
SERVER_LOG_PATH=/opt/dragonwilds/server/RSDragonwilds/Saved/Logs/RSDragonwilds.log
SERVICE_NAME=dragonwilds.service
STATUS_POLL_SECONDS=30
UPDATE_POLL_SECONDS=60
```

Smoke-test in the foreground before enabling `systemd`:
```bash
venv/bin/python bot.py
# Confirm Gateway connection and slash commands, then Ctrl+C
```

---

### `systemd` Service (as `root`)
Create `/etc/systemd/system/rsdw-bot.service`:
> **Note:** `NoNewPrivileges=false` is required on `rsdw-bot.service` so `sudo -n` can invoke the allowlisted `/restart`, `/backup`, and `/schedule-reboot` commands. Keep `NoNewPrivileges=true` on `dragonwilds.service` itself.

```ini
[Unit]
Description=RSDW Custom Discord Bot
After=network-online.target dragonwilds.service
Wants=network-online.target

[Service]
Type=simple
User=runescape
Group=runescape
WorkingDirectory=/opt/dragonwilds/rsdw-discord-bot
EnvironmentFile=/opt/dragonwilds/rsdw-discord-bot/.env
ExecStart=/opt/dragonwilds/rsdw-discord-bot/venv/bin/python /opt/dragonwilds/rsdw-discord-bot/bot.py
Restart=on-failure
RestartSec=10s
NoNewPrivileges=false

[Install]
WantedBy=multi-user.target
```

Enable and start:
```bash
chown root:root /etc/systemd/system/rsdw-bot.service
chmod 644 /etc/systemd/system/rsdw-bot.service
systemctl daemon-reload
systemctl enable --now rsdw-bot.service
```

---

### Scoped `sudoers` Allowlist (as `root`)
Ensure `sudo` is installed (`apt update && apt install -y sudo` on minimal Debian 13), and lock down the update script so `runescape` cannot modify it:
```bash
chown root:root /opt/dragonwilds/scripts/update-dragonwilds.sh
chmod 755 /opt/dragonwilds/scripts/update-dragonwilds.sh
```

Create `/etc/sudoers.d/dragonwilds-ctl` (via `/usr/sbin/visudo -f /etc/sudoers.d/dragonwilds-ctl` or `nano`):
```text
runescape ALL=(root) NOPASSWD: /usr/bin/systemctl restart dragonwilds.service, /opt/dragonwilds/scripts/update-dragonwilds.sh, /usr/sbin/shutdown -r *, /usr/sbin/shutdown -c
```

Set strict permissions and validate:
```bash
chown root:root /etc/sudoers.d/dragonwilds-ctl
chmod 440 /etc/sudoers.d/dragonwilds-ctl
/usr/sbin/visudo -cf /etc/sudoers.d/dragonwilds-ctl
sudo -l -U runescape
```

---

## 3. Update Awareness Hooks & Timers

### Shared State Directory (as `root`)
```bash
mkdir -p /opt/dragonwilds/state
chown root:runescape /opt/dragonwilds/state
chmod 775 /opt/dragonwilds/state
```

### Debian OS Update Hook (`apt` / `unattended-upgrades`)
Create `/opt/dragonwilds/scripts/report-debian-status.sh` (`root:root`, `chmod 755`):
```bash
#!/usr/bin/env bash
set -euo pipefail
STATE_FILE="/opt/dragonwilds/state/debian-update.json"
STATUS="${1:-success}"
REBOOT_REQ="false"
[ -f /var/run/reboot-required ] && REBOOT_REQ="true"
TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

cat <<JSON> "$STATE_FILE.tmp"
{
  "timestamp": "$TS",
  "status": "$STATUS",
  "reboot_required": $REBOOT_REQ
}
JSON
chown root:runescape "$STATE_FILE.tmp"
chmod 644 "$STATE_FILE.tmp"
mv "$STATE_FILE.tmp" "$STATE_FILE"
```

Register in `/etc/apt/apt.conf.d/99-rsdw-notify`:
```text
DPkg::Post-Invoke { "/opt/dragonwilds/scripts/report-debian-status.sh success || true"; };
```

### SteamCMD Periodic Update Checker (App ID `4019830`)
Create `/opt/dragonwilds/scripts/check-steam-update.sh` (`runescape:runescape`, `chmod 755`):
```bash
#!/usr/bin/env bash
set -euo pipefail
APP_ID="4019830"
MANIFEST="/opt/dragonwilds/server/steamapps/appmanifest_${APP_ID}.acf"
STATE_FILE="/opt/dragonwilds/state/steam-update.json"

INSTALLED="$(grep -oE '"buildid"\s+"[0-9]+"' "$MANIFEST" | head -n1 | grep -oE '[0-9]+' || echo "0")"
LATEST="$(/opt/dragonwilds/steamcmd/steamcmd.sh +login anonymous +app_info_update 1 +app_info_print "$APP_ID" +quit 2>/dev/null \
  | awk '/"public"/{f=1} f && /"buildid"/{gsub(/"/,"",$2); print $2; exit}' || echo "0")"

AVAIL="false"
if [ "$LATEST" != "0" ] && [ "$INSTALLED" != "0" ] && [ "$LATEST" != "$INSTALLED" ]; then
  AVAIL="true"
fi

TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
cat <<JSON> "$STATE_FILE.tmp"
{
  "timestamp": "$TS",
  "installed_buildid": "$INSTALLED",
  "latest_buildid": "$LATEST",
  "update_available": $AVAIL
}
JSON
chmod 644 "$STATE_FILE.tmp"
mv "$STATE_FILE.tmp" "$STATE_FILE"
```

Schedule with `/etc/systemd/system/rsdw-update-check.service` and `.timer` (every 4 hours):
```bash
cat <<'EOF' > /etc/systemd/system/rsdw-update-check.service
[Unit]
Description=Check SteamCMD for Dragonwilds Updates

[Service]
Type=oneshot
User=runescape
Group=runescape
ExecStart=/opt/dragonwilds/scripts/check-steam-update.sh
EOF

cat <<'EOF' > /etc/systemd/system/rsdw-update-check.timer
[Unit]
Description=Run Dragonwilds SteamCMD Update Check Every 4 Hours

[Timer]
OnBootSec=5min
OnUnitActiveSec=4h
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now rsdw-update-check.timer
```

---

## 4. Slash Commands Reference

| Command | Access | Description |
| :--- | :--- | :--- |
| `/status` | Everyone | Shows live server state, world name, join code, and update status |
| `/joincode` | Everyone | Prints the current `XXXX-XXXX` invite code |
| `/restart` | Admin only | Restarts `dragonwilds.service` |
| `/backup` | Admin only | Runs `update-dragonwilds.sh` (stop, snapshot, update, start) |
| `/schedule-update <minutes>` | Admin only | Announces maintenance, warns at 1 min, runs update, posts new join code |
| `/schedule-reboot <minutes>` | Admin only | Announces maintenance and schedules `shutdown -r +<minutes>` |
| `/cancel-maintenance` | Admin only | Cancels a pending scheduled update or VM reboot |

---

## 5. Updating the Bot
```bash
su - runescape -c "cd /opt/dragonwilds/rsdw-discord-bot && git pull"
systemctl restart rsdw-bot.service
journalctl -u rsdw-bot.service -n 20 --no-pager
```