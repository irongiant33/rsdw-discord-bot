import asyncio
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
GUILD_ID = int(os.environ["GUILD_ID"])
STATUS_CHANNEL_ID = int(os.environ["STATUS_CHANNEL_ID"])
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
BACKUP_SCRIPT = os.environ.get(
    "BACKUP_SCRIPT", "/opt/dragonwilds/scripts/update-dragonwilds.sh"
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
        # Read the last 256 KB to keep polling cheap
        with SERVER_LOG_PATH.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(size - 262144, 0))
            tail = f.read().decode("utf-8", errors="ignore")
        matches = pattern.findall(tail)
        return matches[-1] if matches else None
    except OSError:
        return None


def build_status_embed() -> discord.Embed:
    state = get_service_state()
    join_code = get_log_value(JOIN_CODE_RE) or "Unavailable"
    slot_name = get_log_value(SLOT_NAME_RE) or "RuneSquad"
    is_up = state == "active"

    embed = discord.Embed(
        title="RuneScape: Dragonwilds Server",
        color=discord.Color.green() if is_up else discord.Color.red(),
    )
    embed.add_field(name="Status", value=f"`{state}`", inline=True)
    embed.add_field(name="World", value=f"`{slot_name}`", inline=True)
    embed.add_field(name="Join Code", value=f"`{join_code}`", inline=True)
    embed.set_footer(text="No LD_PRELOAD • Monitored via RSDragonwilds.log & systemd")
    return embed


def is_admin(interaction: discord.Interaction) -> bool:
    return interaction.user.id in ADMIN_USER_IDS


class RSDWBot(commands.Bot):
    def __init__(self) -> None:
        # Guilds intent is enough for slash commands; no Message Content intent required
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.status_message_id: Optional[int] = None
        self.last_snapshot: Optional[tuple[str, Optional[str]]] = None

    async def setup_hook(self) -> None:
        guild = discord.Object(id=GUILD_ID)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        self.status_loop.start()

    @tasks.loop(seconds=STATUS_POLL_SECONDS)
    async def status_loop(self) -> None:
        state = get_service_state()
        join_code = get_log_value(JOIN_CODE_RE)
        snapshot = (state, join_code)
        if snapshot == self.last_snapshot:
            return
        self.last_snapshot = snapshot

        channel = self.get_channel(STATUS_CHANNEL_ID)
        if channel is None:
            return

        embed = build_status_embed()
        if self.status_message_id:
            try:
                msg = await channel.fetch_message(self.status_message_id)
                await msg.edit(embed=embed)
                return
            except discord.NotFound:
                self.status_message_id = None

        msg = await channel.send(embed=embed)
        self.status_message_id = msg.id

    @status_loop.before_loop
    async def before_status_loop(self) -> None:
        await self.wait_until_ready()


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
        timeout=300,
    )
    if res.returncode == 0:
        await interaction.followup.send("Backup/update script completed.", ephemeral=True)
    else:
        await interaction.followup.send(
            f"Backup/update failed: `{res.stderr.strip() or res.returncode}`", ephemeral=True
        )


if __name__ == "__main__":
    bot.run(DISCORD_TOKEN)