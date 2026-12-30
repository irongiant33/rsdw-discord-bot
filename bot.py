import asyncio
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()

DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
GUILD_IDS = [
    int(gid.strip())
    for gid in os.environ.get("GUILD_ID", "").split(",")
    if gid.strip()
]
STATUS_CHANNEL_IDS = [
    int(cid.strip())
    for cid in os.environ.get("STATUS_CHANNEL_ID", "").split(",")
    if cid.strip()
]
ADMIN_USER_IDS = {
    int(uid.strip())
    for uid in os.environ.get("ADMIN_USER_IDS", "").split(",")
    if uid.strip()
}
SERVER_LOG_PATH = Path(
    os.environ.get(
        "SERVER_LOG_PATH",
        "/opt/dragonwilds/server/RSDragonwilds/Saved/Logs/RSDragonwilds.log",
    )
)
SERVICE_NAME = os.environ.get("SERVICE_NAME", "dragonwilds.service")
STATUS_POLL_SECONDS = int(os.environ.get("STATUS_POLL_SECONDS", "30"))
UPDATE_POLL_SECONDS = int(os.environ.get("UPDATE_POLL_SECONDS", "60"))
BACKUP_SCRIPT = os.environ.get(
    "BACKUP_SCRIPT", "/opt/dragonwilds/scripts/update-dragonwilds.sh"
)
CHECK_STEAM_SCRIPT = os.environ.get(
    "CHECK_STEAM_SCRIPT", "/opt/dragonwilds/scripts/check-steam-update.sh"
)
DEBIAN_STATE_PATH = Path(
    os.environ.get("DEBIAN_STATE_PATH", "/opt/dragonwilds/state/debian-update.json")
)
STEAM_STATE_PATH = Path(
    os.environ.get("STEAM_STATE_PATH", "/opt/dragonwilds/state/steam-update.json")
)

JOIN_CODE_RE = re.compile(r'Setting \["JoinCode"\] written with key\[xz\] value\[([^]]*)\]')
SLOT_NAME_RE = re.compile(r'Setting \["SlotName"\] written with key\[xs\] value\[([^]]*)\]')


def get_service_state() -> str:
    try:
        res = subprocess.run(
            ["systemctl", "is-active", SERVICE_NAME],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return res.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def get_log_value(pattern: re.Pattern) -> Optional[str]:
    if not SERVER_LOG_PATH.exists():
        return None
    try:
        with SERVER_LOG_PATH.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(size - 262144, 0))
            tail = f.read().decode("utf-8", errors="ignore")
        matches = pattern.findall(tail)
        return matches[-1] if matches else None
    except OSError:
        return None


def read_json_state(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def build_status_embed() -> discord.Embed:
    state = get_service_state()
    join_code = get_log_value(JOIN_CODE_RE) or "Unavailable"
    slot_name = get_log_value(SLOT_NAME_RE) or "RuneSquad"
    steam_state = read_json_state(STEAM_STATE_PATH) or {}
    update_avail = "Yes" if steam_state.get("update_available") else "No"

    is_up = state == "active"
    embed = discord.Embed(
        title="RuneScape: Dragonwilds Server",
        color=discord.Color.green() if is_up else discord.Color.red(),
    )
    embed.add_field(name="Status", value=f"`{state}`", inline=True)
    embed.add_field(name="World", value=f"`{slot_name}`", inline=True)
    embed.add_field(name="Join Code", value=f"`{join_code}`", inline=True)
    embed.add_field(name="Steam Update", value=f"`{update_avail}`", inline=True)
    embed.set_footer(text="No LD_PRELOAD • Monitored via RSDragonwilds.log & systemd")
    return embed


def is_admin(interaction: discord.Interaction) -> bool:
    return interaction.user.id in ADMIN_USER_IDS


def admin_ping_prefix() -> str:
    first_admin = next(iter(sorted(ADMIN_USER_IDS)), None)
    return f"<@{first_admin}> " if first_admin else ""


class RSDWBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.status_message_ids: dict[int, int] = {}
        self.last_snapshot: Optional[tuple[str, Optional[str], bool]] = None
        self.last_debian_alert_key: Optional[tuple[str, str, bool]] = None
        self.last_steam_alert_build: Optional[str] = None
        self.pending_update_task: Optional[asyncio.Task] = None

    async def setup_hook(self) -> None:
        for gid in GUILD_IDS:
            guild = discord.Object(id=gid)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        self.status_loop.start()
        self.update_poll_loop.start()

    async def broadcast(self, content: str) -> None:
        for cid in STATUS_CHANNEL_IDS:
            channel = self.get_channel(cid)
            if channel is None:
                continue
            try:
                await channel.send(content)
            except discord.DiscordException:
                continue

    @tasks.loop(seconds=STATUS_POLL_SECONDS)
    async def status_loop(self) -> None:
        state = get_service_state()
        join_code = get_log_value(JOIN_CODE_RE)
        steam_state = read_json_state(STEAM_STATE_PATH) or {}
        update_avail = bool(steam_state.get("update_available", False))

        snapshot = (state, join_code, update_avail)
        if snapshot == self.last_snapshot:
            return
        self.last_snapshot = snapshot

        embed = build_status_embed()
        for cid in STATUS_CHANNEL_IDS:
            channel = self.get_channel(cid)
            if channel is None:
                continue

            msg_id = self.status_message_ids.get(cid)
            if msg_id:
                try:
                    msg = await channel.fetch_message(msg_id)
                    await msg.edit(embed=embed)
                    continue
                except discord.NotFound:
                    self.status_message_ids.pop(cid, None)
                except discord.DiscordException:
                    continue

            try:
                msg = await channel.send(embed=embed)
                self.status_message_ids[cid] = msg.id
            except discord.DiscordException:
                continue

    @status_loop.before_loop
    async def before_status_loop(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(seconds=UPDATE_POLL_SECONDS)
    async def update_poll_loop(self) -> None:
        # 1. Check Debian OS update status
        deb = read_json_state(DEBIAN_STATE_PATH)
        if deb:
            ts = str(deb.get("timestamp", ""))
            status = str(deb.get("status", "unknown"))
            reboot_req = bool(deb.get("reboot_required", False))
            key = (ts, status, reboot_req)
            if key != self.last_debian_alert_key and (
                status == "failed" or reboot_req
            ):
                self.last_debian_alert_key = key
                prefix = admin_ping_prefix()
                if status == "failed":
                    await self.broadcast(
                        f"{prefix}Debian OS update **failed** at `{ts}`. Check `/var/log/unattended-upgrades/`."
                    )
                elif reboot_req:
                    await self.broadcast(
                        f"{prefix}Debian OS updates installed at `{ts}` and a **reboot is required**. Use `/schedule-reboot <minutes>` when ready."
                    )

        # 2. Check SteamCMD update availability
        steam = read_json_state(STEAM_STATE_PATH)
        if steam and steam.get("update_available"):
            latest = str(steam.get("latest_buildid", ""))
            installed = str(steam.get("installed_buildid", ""))
            if latest and latest != self.last_steam_alert_build:
                self.last_steam_alert_build = latest
                prefix = admin_ping_prefix()
                await self.broadcast(
                    f"{prefix}SteamCMD update available for Dragonwilds (`{installed}` -> `{latest}`). Use `/schedule-update <minutes>` to announce and apply."
                )

    @update_poll_loop.before_loop
    async def before_update_poll_loop(self) -> None:
        await self.wait_until_ready()

    async def run_scheduled_update(self, minutes: int) -> None:
        try:
            await self.broadcast(
                f"Maintenance notice: RuneScape: Dragonwilds will restart for a server update in **{minutes}** minute(s)."
            )

            if minutes > 1:
                await asyncio.sleep((minutes - 1) * 60)
                await self.broadcast(
                    "Reminder: RuneScape: Dragonwilds server update starts in **1 minute**."
                )
                await asyncio.sleep(60)
            else:
                await asyncio.sleep(minutes * 60)

            await self.broadcast(
                "Starting backup & SteamCMD update now. Server will briefly go offline."
            )

            res = await asyncio.to_thread(
                subprocess.run,
                ["sudo", "-n", BACKUP_SCRIPT],
                capture_output=True,
                text=True,
                timeout=900,
            )

            # Refresh buildid state after update
            await asyncio.to_thread(
                subprocess.run,
                [CHECK_STEAM_SCRIPT],
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.last_snapshot = None

            if res.returncode == 0:
                join_code = get_log_value(JOIN_CODE_RE) or "Pending / check /joincode"
                await self.broadcast(
                    f"Update complete! Server is back online. Current Join Code: `{join_code}`"
                )
            else:
                err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
                await self.broadcast(
                    f"{admin_ping_prefix()}Server update **failed**: `{err[:500]}`"
                )
        except asyncio.CancelledError:
            await self.broadcast("Scheduled server update was **cancelled**.")
            raise
        finally:
            self.pending_update_task = None


bot = RSDWBot()


@bot.tree.command(name="status", description="Show live Dragonwilds server status and join code.")
async def cmd_status(interaction: discord.Interaction) -> None:
    await interaction.response.send_message(embed=build_status_embed(), ephemeral=False)


@bot.tree.command(name="joincode", description="Show the current Dragonwilds invite code.")
async def cmd_joincode(interaction: discord.Interaction) -> None:
    code = get_log_value(JOIN_CODE_RE) or "Unavailable (server starting or log missing)"
    await interaction.response.send_message(f"Current Join Code: `{code}`", ephemeral=False)


@bot.tree.command(name="restart", description="Admin only: restart the Dragonwilds systemd service.")
async def cmd_restart(interaction: discord.Interaction) -> None:
    if not is_admin(interaction):
        await interaction.response.send_message("Not authorized.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    res = await asyncio.to_thread(
        subprocess.run,
        ["sudo", "-n", "/usr/bin/systemctl", "restart", SERVICE_NAME],
        capture_output=True,
        text=True,
        timeout=60,
    )
    bot.last_snapshot = None
    if res.returncode == 0:
        await interaction.followup.send(f"Restarted `{SERVICE_NAME}`.", ephemeral=True)
    else:
        await interaction.followup.send(
            f"Restart failed: `{res.stderr.strip() or res.returncode}`", ephemeral=True
        )


@bot.tree.command(name="backup", description="Admin only: run the backup & update script.")
async def cmd_backup(interaction: discord.Interaction) -> None:
    if not is_admin(interaction):
        await interaction.response.send_message("Not authorized.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    res = await asyncio.to_thread(
        subprocess.run,
        ["sudo", "-n", BACKUP_SCRIPT],
        capture_output=True,
        text=True,
        timeout=900,
    )
    bot.last_snapshot = None
    if res.returncode == 0:
        await interaction.followup.send("Backup/update script completed.", ephemeral=True)
    else:
        await interaction.followup.send(
            f"Backup/update failed: `{res.stderr.strip() or res.returncode}`", ephemeral=True
        )


@bot.tree.command(
    name="schedule-update",
    description="Admin only: announce and schedule a SteamCMD server update.",
)
@app_commands.describe(minutes="Minutes before starting backup & update (1-180)")
async def cmd_schedule_update(
    interaction: discord.Interaction, minutes: app_commands.Range[int, 1, 180]
) -> None:
    if not is_admin(interaction):
        await interaction.response.send_message("Not authorized.", ephemeral=True)
        return
    if bot.pending_update_task and not bot.pending_update_task.done():
        await interaction.response.send_message(
            "An update is already scheduled. Use `/cancel-maintenance` first.",
            ephemeral=True,
        )
        return

    bot.pending_update_task = asyncio.create_task(bot.run_scheduled_update(minutes))
    await interaction.response.send_message(
        f"Scheduled server update in **{minutes}** minute(s).", ephemeral=True
    )


@bot.tree.command(
    name="schedule-reboot",
    description="Admin only: announce and schedule a Debian VM reboot.",
)
@app_commands.describe(minutes="Minutes before VM reboot (1-180)")
async def cmd_schedule_reboot(
    interaction: discord.Interaction, minutes: app_commands.Range[int, 1, 180]
) -> None:
    if not is_admin(interaction):
        await interaction.response.send_message("Not authorized.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)

    res = await asyncio.to_thread(
        subprocess.run,
        ["sudo", "-n", "/usr/sbin/shutdown", "-r", f"+{minutes}"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if res.returncode == 0:
        await bot.broadcast(
            f"Maintenance notice: The server VM will reboot for Debian OS updates in **{minutes}** minute(s)."
        )
        await interaction.followup.send(
            f"VM reboot scheduled in **{minutes}** minute(s).", ephemeral=True
        )
    else:
        await interaction.followup.send(
            f"Reboot schedule failed: `{res.stderr.strip() or res.returncode}`",
            ephemeral=True,
        )


@bot.tree.command(
    name="cancel-maintenance",
    description="Admin only: cancel a pending scheduled update or VM reboot.",
)
async def cmd_cancel_maintenance(interaction: discord.Interaction) -> None:
    if not is_admin(interaction):
        await interaction.response.send_message("Not authorized.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)

    cancelled = []
    if bot.pending_update_task and not bot.pending_update_task.done():
        bot.pending_update_task.cancel()
        cancelled.append("pending server update")

    res = await asyncio.to_thread(
        subprocess.run,
        ["sudo", "-n", "/usr/sbin/shutdown", "-c"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if res.returncode == 0:
        cancelled.append("scheduled VM reboot")

    if cancelled:
        await interaction.followup.send(
            f"Cancelled: {', '.join(cancelled)}.", ephemeral=True
        )
    else:
        await interaction.followup.send("No pending maintenance found.", ephemeral=True)


if __name__ == "__main__":
    bot.run(DISCORD_TOKEN)