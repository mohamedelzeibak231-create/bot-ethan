"""
SkullixBot — a single-file Discord bot (discord.py 2.x)

Features: Giveaways, User utility (avatar/message stats/AFK), Economy/Credits,
Shop, Welcome/Goodbye, Message-role milestones, Channel lock/unlock,
Server lockdown, Counting game, YouTube command, Embed creator, Ticket
system, Role management, Ban command with appeal-DM.

Persistence: SQLite (skullixbot.db) — survives restarts.

Run:
    pip install -r requirements.txt
    cp .env.example .env   # fill in DISCORD_TOKEN etc.
    python main.py
"""

import os
import re
import json
import sqlite3
import random
import asyncio
import logging
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("GUILD_ID")  # optional: for instant (guild-scoped) slash sync
DEFAULT_BAN_APPEAL_URL = os.getenv("BAN_APPEAL_URL", "https://your-appeal-site.com")
DB_PATH = os.getenv("DB_PATH", "skullixbot.db")

BLACK = 0x000000
PREFIXES = ("e.", ".")

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s: %(message)s")
log = logging.getLogger("SkullixBot")

if not TOKEN:
    raise SystemExit(
        "DISCORD_TOKEN is not set. Copy .env.example to .env and fill it in."
    )

# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #

_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row
_db_lock = asyncio.Lock()


def _executescript(script: str):
    _conn.executescript(script)
    _conn.commit()


_executescript(
    """
    CREATE TABLE IF NOT EXISTS credits (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        balance INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id)
    );

    CREATE TABLE IF NOT EXISTS message_counts (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        total_count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id)
    );

    CREATE TABLE IF NOT EXISTS message_log (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        ts REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_msglog_guild_user ON message_log(guild_id, user_id);
    CREATE INDEX IF NOT EXISTS idx_msglog_ts ON message_log(ts);

    CREATE TABLE IF NOT EXISTS afk (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        reason TEXT,
        original_nick TEXT,
        renamed INTEGER NOT NULL DEFAULT 0,
        set_at REAL NOT NULL,
        PRIMARY KEY (guild_id, user_id)
    );

    CREATE TABLE IF NOT EXISTS shop_items (
        item_id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        price INTEGER NOT NULL,
        role_id INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS purchased_roles (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        role_id INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id, role_id)
    );

    CREATE TABLE IF NOT EXISTS giveaways (
        message_id INTEGER PRIMARY KEY,
        guild_id INTEGER NOT NULL,
        channel_id INTEGER NOT NULL,
        prize TEXT NOT NULL,
        winners_count INTEGER NOT NULL,
        end_time REAL NOT NULL,
        host_id INTEGER NOT NULL,
        ended INTEGER NOT NULL DEFAULT 0,
        entries TEXT NOT NULL DEFAULT '[]'
    );

    CREATE TABLE IF NOT EXISTS welcome_goodbye (
        guild_id INTEGER PRIMARY KEY,
        channel_id INTEGER NOT NULL,
        welcome_msg TEXT,
        goodbye_msg TEXT
    );

    CREATE TABLE IF NOT EXISTS message_roles (
        guild_id INTEGER NOT NULL,
        milestone INTEGER NOT NULL,
        role_id INTEGER NOT NULL,
        PRIMARY KEY (guild_id, milestone)
    );

    CREATE TABLE IF NOT EXISTS levels (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        xp INTEGER NOT NULL DEFAULT 0,
        level INTEGER NOT NULL DEFAULT 0,
        last_xp_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id)
    );

    CREATE TABLE IF NOT EXISTS level_roles (
        guild_id INTEGER NOT NULL,
        milestone INTEGER NOT NULL,
        role_id INTEGER NOT NULL,
        PRIMARY KEY (guild_id, milestone)
    );

    CREATE TABLE IF NOT EXISTS level_settings (
        guild_id INTEGER PRIMARY KEY,
        channel_id INTEGER
    );

    CREATE TABLE IF NOT EXISTS counting (
        guild_id INTEGER PRIMARY KEY,
        channel_id INTEGER NOT NULL,
        current_count INTEGER NOT NULL DEFAULT 0,
        last_user_id INTEGER,
        last_message_id INTEGER,
        highest_count INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS lock_channels (
        channel_id INTEGER PRIMARY KEY,
        guild_id INTEGER NOT NULL,
        previous_value TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS lockdown (
        guild_id INTEGER PRIMARY KEY,
        active INTEGER NOT NULL DEFAULT 0,
        data TEXT NOT NULL DEFAULT '{}'
    );

    CREATE TABLE IF NOT EXISTS tickets_config (
        guild_id INTEGER PRIMARY KEY,
        panel_channel_id INTEGER,
        category_id INTEGER,
        staff_role_id INTEGER,
        log_channel_id INTEGER
    );

    CREATE TABLE IF NOT EXISTS tickets (
        channel_id INTEGER PRIMARY KEY,
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'open',
        created_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS guild_settings (
        guild_id INTEGER PRIMARY KEY,
        log_channel_id INTEGER,
        ban_appeal_url TEXT
    );
    """
)


def q(query: str, params: tuple = ()):
    """Fetch all rows."""
    cur = _conn.execute(query, params)
    return cur.fetchall()


def q1(query: str, params: tuple = ()):
    """Fetch one row."""
    cur = _conn.execute(query, params)
    return cur.fetchone()


def ex(query: str, params: tuple = ()):
    """Execute + commit (write)."""
    cur = _conn.execute(query, params)
    _conn.commit()
    return cur


# --------------------------------------------------------------------------- #
# Embed / misc helpers
# --------------------------------------------------------------------------- #


def black_embed(title: str = None, description: str = None, **kwargs) -> discord.Embed:
    e = discord.Embed(title=title, description=description, color=BLACK, **kwargs)
    return e


def error_embed(message: str) -> discord.Embed:
    return black_embed(title="❌ Error", description=message)


def success_embed(message: str) -> discord.Embed:
    return black_embed(title="✅ Success", description=message)


def get_balance(guild_id: int, user_id: int) -> int:
    row = q1("SELECT balance FROM credits WHERE guild_id=? AND user_id=?", (guild_id, user_id))
    return row["balance"] if row else 0


def set_balance(guild_id: int, user_id: int, amount: int):
    ex(
        """INSERT INTO credits (guild_id, user_id, balance) VALUES (?,?,?)
           ON CONFLICT(guild_id, user_id) DO UPDATE SET balance=excluded.balance""",
        (guild_id, user_id, amount),
    )


def add_balance(guild_id: int, user_id: int, delta: int):
    set_balance(guild_id, user_id, get_balance(guild_id, user_id) + delta)


def get_log_channel_id(guild_id: int):
    row = q1("SELECT log_channel_id FROM guild_settings WHERE guild_id=?", (guild_id,))
    return row["log_channel_id"] if row and row["log_channel_id"] else None


def get_ban_appeal_url(guild_id: int) -> str:
    row = q1("SELECT ban_appeal_url FROM guild_settings WHERE guild_id=?", (guild_id,))
    if row and row["ban_appeal_url"]:
        return row["ban_appeal_url"]
    return DEFAULT_BAN_APPEAL_URL


def fmt_placeholders(text: str, member: discord.Member) -> str:
    if not text:
        return text
    return (
        text.replace("{user}", member.mention)
        .replace("{username}", member.display_name)
        .replace("{server}", member.guild.name)
        .replace("{membercount}", str(member.guild.member_count))
    )


# --------------------------------------------------------------------------- #
# Leveling system helpers
# --------------------------------------------------------------------------- #

XP_MIN = 15
XP_MAX = 25
XP_COOLDOWN_SECONDS = 60
_xp_cooldowns = {}  # (guild_id, user_id) -> last award timestamp (in-memory, resets on restart)


def xp_for_level(level: int) -> int:
    """Total cumulative XP required to reach this level."""
    if level <= 0:
        return 0
    return 5 * (level ** 2) + 50 * level + 100


def level_from_xp(xp: int) -> int:
    level = 0
    while xp >= xp_for_level(level + 1):
        level += 1
    return level


def get_level_channel_id(guild_id: int):
    row = q1("SELECT channel_id FROM level_settings WHERE guild_id=?", (guild_id,))
    return row["channel_id"] if row and row["channel_id"] else None


async def award_xp(message: discord.Message):
    """Award XP for a message, respecting a per-user cooldown. Handles level-ups."""
    guild_id = message.guild.id
    user_id = message.author.id
    now = datetime.now(timezone.utc).timestamp()

    key = (guild_id, user_id)
    last = _xp_cooldowns.get(key, 0)
    if now - last < XP_COOLDOWN_SECONDS:
        return
    _xp_cooldowns[key] = now

    row = q1("SELECT xp, level FROM levels WHERE guild_id=? AND user_id=?", (guild_id, user_id))
    old_xp = row["xp"] if row else 0
    old_level = row["level"] if row else 0

    new_xp = old_xp + random.randint(XP_MIN, XP_MAX)
    new_level = level_from_xp(new_xp)

    ex(
        """INSERT INTO levels (guild_id, user_id, xp, level, last_xp_at) VALUES (?,?,?,?,?)
           ON CONFLICT(guild_id, user_id) DO UPDATE SET xp=excluded.xp, level=excluded.level, last_xp_at=excluded.last_xp_at""",
        (guild_id, user_id, new_xp, new_level, now),
    )

    if new_level > old_level:
        await handle_level_up(message, new_level)


async def handle_level_up(message: discord.Message, new_level: int):
    channel_id = get_level_channel_id(message.guild.id)
    channel = message.guild.get_channel(channel_id) if channel_id else None
    if channel is None:
        channel = message.channel

    embed = black_embed(
        title="⬆️ Level Up!",
        description=f"{message.author.mention} just reached **Level {new_level}**! 🎉",
    )
    try:
        await channel.send(embed=embed)
    except discord.Forbidden:
        pass

    role_rows = q("SELECT * FROM level_roles WHERE guild_id=? AND milestone<=?", (message.guild.id, new_level))
    for r in role_rows:
        role = message.guild.get_role(r["role_id"])
        if role and role not in message.author.roles:
            try:
                await message.author.add_roles(role, reason=f"Reached level {r['milestone']}")
            except (discord.Forbidden, discord.HTTPException):
                pass


# --------------------------------------------------------------------------- #
# Bot setup
# --------------------------------------------------------------------------- #

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True


async def get_prefix(bot_: commands.Bot, message: discord.Message):
    return commands.when_mentioned_or(*PREFIXES)(bot_, message)


bot = commands.Bot(command_prefix=get_prefix, intents=intents, help_command=None)


async def log_action(guild: discord.Guild, description: str, title: str = "📝 Log"):
    """Send a log line to the guild's configured log channel, if any."""
    if guild is None:
        return
    chan_id = get_log_channel_id(guild.id)
    if not chan_id:
        log.info(f"[{guild.name}] {title}: {description}")
        return
    channel = guild.get_channel(chan_id)
    if channel is None:
        return
    try:
        await channel.send(embed=black_embed(title=title, description=description, timestamp=discord.utils.utcnow()))
    except discord.Forbidden:
        pass


# --------------------------------------------------------------------------- #
# Permission check helpers
# --------------------------------------------------------------------------- #


def has_manage_guild(interaction: discord.Interaction) -> bool:
    perms = interaction.user.guild_permissions
    return perms.administrator or perms.manage_guild


def has_manage_channels(interaction: discord.Interaction) -> bool:
    perms = interaction.user.guild_permissions
    return perms.administrator or perms.manage_channels


def has_manage_roles(interaction: discord.Interaction) -> bool:
    perms = interaction.user.guild_permissions
    return perms.administrator or perms.manage_roles


def has_manage_messages(interaction: discord.Interaction) -> bool:
    perms = interaction.user.guild_permissions
    return perms.administrator or perms.manage_messages or perms.manage_guild


def has_ban_members(interaction: discord.Interaction) -> bool:
    perms = interaction.user.guild_permissions
    return perms.administrator or perms.ban_members


async def deny(interaction: discord.Interaction, msg: str = "You don't have permission to use this command."):
    embed = error_embed(msg)
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        await deny(interaction)
        return
    if isinstance(error, app_commands.CheckFailure):
        await deny(interaction)
        return
    log.exception("Unhandled app command error", exc_info=error)
    embed = error_embed("Something went wrong while running that command.")
    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
    except discord.HTTPException:
        pass


# --------------------------------------------------------------------------- #
# Events
# --------------------------------------------------------------------------- #

MILESTONE_CHECK_CACHE = {}  # (guild_id, user_id) -> last known total, to avoid extra queries


@bot.event
async def on_ready():
    log.info(f"Logged in as {bot.user} ({bot.user.id})")

    # Register persistent views so buttons keep working after a restart.
    bot.add_view(GiveawayEnterView())
    bot.add_view(TicketPanelView())
    bot.add_view(TicketControlView())

    try:
        if GUILD_ID:
            guild_obj = discord.Object(id=int(GUILD_ID))
            bot.tree.copy_global_to(guild=guild_obj)
            synced = await bot.tree.sync(guild=guild_obj)
        else:
            synced = await bot.tree.sync()
        log.info(f"Synced {len(synced)} slash commands.")
    except Exception as e:
        log.exception(f"Failed to sync commands: {e}")

    if not giveaway_checker.is_running():
        giveaway_checker.start()
    if not message_log_cleanup.is_running():
        message_log_cleanup.start()


@bot.event
async def on_member_join(member: discord.Member):
    row = q1("SELECT * FROM welcome_goodbye WHERE guild_id=?", (member.guild.id,))
    if not row or not row["channel_id"]:
        return
    channel = member.guild.get_channel(row["channel_id"])
    if channel is None:
        return
    text = row["welcome_msg"] or "Welcome {user} to {server}! We're now at {membercount} members."
    embed = black_embed(title="👋 Welcome!", description=fmt_placeholders(text, member))
    embed.set_thumbnail(url=member.display_avatar.url)
    try:
        await channel.send(embed=embed)
    except discord.Forbidden:
        pass


@bot.event
async def on_member_remove(member: discord.Member):
    row = q1("SELECT * FROM welcome_goodbye WHERE guild_id=?", (member.guild.id,))
    if not row or not row["channel_id"]:
        return
    channel = member.guild.get_channel(row["channel_id"])
    if channel is None:
        return
    text = row["goodbye_msg"] or "{username} has left {server}. We're now at {membercount} members."
    embed = black_embed(title="👋 Goodbye", description=fmt_placeholders(text, member))
    embed.set_thumbnail(url=member.display_avatar.url)
    try:
        await channel.send(embed=embed)
    except discord.Forbidden:
        pass


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or message.guild is None:
        return

    guild_id = message.guild.id
    user_id = message.author.id

    # ---- AFK: clear AFK status when the (previously AFK) user speaks again ----
    afk_row = q1("SELECT * FROM afk WHERE guild_id=? AND user_id=?", (guild_id, user_id))
    if afk_row:
        ex("DELETE FROM afk WHERE guild_id=? AND user_id=?", (guild_id, user_id))
        if afk_row["renamed"] and afk_row["original_nick"] is not None:
            try:
                await message.author.edit(nick=afk_row["original_nick"] or None)
            except (discord.Forbidden, discord.HTTPException):
                pass
        try:
            await message.channel.send(
                embed=black_embed(description=f"👋 Welcome back {message.author.mention}, I removed your AFK status."),
                delete_after=8,
            )
        except discord.Forbidden:
            pass

    # ---- AFK: notify if this message mentions an AFK user ----
    if message.mentions:
        notices = []
        for mentioned in message.mentions:
            m_row = q1("SELECT * FROM afk WHERE guild_id=? AND user_id=?", (guild_id, mentioned.id))
            if m_row:
                reason = m_row["reason"] or "AFK"
                notices.append(f"💤 {mentioned.display_name} is AFK: {reason}")
        if notices:
            try:
                await message.channel.send(embed=black_embed(description="\n".join(notices)))
            except discord.Forbidden:
                pass

    # ---- Message stats: total count + 24h log ----
    ex(
        """INSERT INTO message_counts (guild_id, user_id, total_count) VALUES (?,?,1)
           ON CONFLICT(guild_id, user_id) DO UPDATE SET total_count = total_count + 1""",
        (guild_id, user_id),
    )
    ex("INSERT INTO message_log (guild_id, user_id, ts) VALUES (?,?,?)", (guild_id, user_id, datetime.now(timezone.utc).timestamp()))

    # ---- Message-role milestones ----
    total_row = q1("SELECT total_count FROM message_counts WHERE guild_id=? AND user_id=?", (guild_id, user_id))
    total = total_row["total_count"] if total_row else 0
    milestone_rows = q("SELECT * FROM message_roles WHERE guild_id=? AND milestone<=?", (guild_id, total))
    for m in milestone_rows:
        role = message.guild.get_role(m["role_id"])
        if role and role not in message.author.roles:
            try:
                await message.author.add_roles(role, reason=f"Reached {m['milestone']} messages")
            except (discord.Forbidden, discord.HTTPException):
                pass

    # ---- Leveling: award XP (cooldown-limited) and handle level-ups ----
    await award_xp(message)

    # ---- Counting game ----
    c_row = q1("SELECT * FROM counting WHERE guild_id=?", (guild_id,))
    if c_row and c_row["channel_id"] == message.channel.id:
        await handle_counting_message(message, c_row)
        # Counting channel messages shouldn't also trigger prefix commands parsing issues,
        # but we still allow it — return after processing to avoid double side effects.
        return

    await bot.process_commands(message)


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    if after.author.bot or after.guild is None:
        return
    c_row = q1("SELECT * FROM counting WHERE guild_id=?", (after.guild.id,))
    if c_row and c_row["channel_id"] == after.channel.id and c_row["last_message_id"] == before.id:
        # The message that set the current count was edited -> invalidate it.
        await reset_count(after.guild, c_row, reason=f"{after.author.mention} edited their counting message.")


async def handle_counting_message(message: discord.Message, c_row: sqlite3.Row):
    content = message.content.strip()
    guild = message.guild

    if not re.fullmatch(r"\d+", content):
        await reset_count(guild, c_row, reason=f"{message.author.mention} broke the count with an invalid entry.")
        return

    number = int(content)
    expected = c_row["current_count"] + 1

    if c_row["last_user_id"] == message.author.id:
        await reset_count(guild, c_row, reason=f"{message.author.mention} tried to count twice in a row.")
        return

    if number != expected:
        await reset_count(guild, c_row, reason=f"{message.author.mention} said {number} instead of {expected}.")
        return

    highest = max(c_row["highest_count"], number)
    ex(
        "UPDATE counting SET current_count=?, last_user_id=?, last_message_id=?, highest_count=? WHERE guild_id=?",
        (number, message.author.id, message.id, highest, guild.id),
    )
    try:
        await message.add_reaction("✅")
    except discord.Forbidden:
        pass


async def reset_count(guild: discord.Guild, c_row: sqlite3.Row, reason: str):
    ex(
        "UPDATE counting SET current_count=0, last_user_id=NULL, last_message_id=NULL WHERE guild_id=?",
        (guild.id,),
    )
    channel = guild.get_channel(c_row["channel_id"])
    if channel:
        try:
            await channel.send(
                embed=black_embed(
                    title="🔢 Count Reset!",
                    description=f"{reason}\nThe count has been reset to **0**. Highest reached: **{c_row['highest_count']}**.",
                )
            )
        except discord.Forbidden:
            pass


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    pass


# --------------------------------------------------------------------------- #
# Background tasks
# --------------------------------------------------------------------------- #


@tasks.loop(seconds=20)
async def giveaway_checker():
    now = datetime.now(timezone.utc).timestamp()
    due = q("SELECT * FROM giveaways WHERE ended=0 AND end_time<=?", (now,))
    for row in due:
        await end_giveaway(row)


@tasks.loop(hours=1)
async def message_log_cleanup():
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=25)).timestamp()
    ex("DELETE FROM message_log WHERE ts < ?", (cutoff,))


async def end_giveaway(row: sqlite3.Row):
    ex("UPDATE giveaways SET ended=1 WHERE message_id=?", (row["message_id"],))
    guild = bot.get_guild(row["guild_id"])
    if guild is None:
        return
    channel = guild.get_channel(row["channel_id"])
    if channel is None:
        return
    try:
        message = await channel.fetch_message(row["message_id"])
    except (discord.NotFound, discord.Forbidden):
        message = None

    entries = json.loads(row["entries"])
    winners_count = row["winners_count"]

    if not entries:
        result_embed = black_embed(
            title="🎉 Giveaway Ended",
            description=f"**Prize:** {row['prize']}\nNo one entered, so no winner could be selected.",
        )
        if message:
            try:
                await message.edit(embed=result_embed, view=None)
            except discord.HTTPException:
                pass
        await channel.send(embed=result_embed)
        return

    winners = random.sample(entries, k=min(winners_count, len(entries)))
    mentions = ", ".join(f"<@{w}>" for w in winners)

    result_embed = black_embed(
        title="🎉 Giveaway Ended",
        description=f"**Prize:** {row['prize']}\n**Winner(s):** {mentions}\n\nCongratulations!",
    )
    if message:
        try:
            await message.edit(embed=result_embed, view=None)
        except discord.HTTPException:
            pass
    await channel.send(content=mentions, embed=result_embed)
    await log_action(guild, f"Giveaway for **{row['prize']}** ended. Winners: {mentions}", title="🎁 Giveaway Ended")


# --------------------------------------------------------------------------- #
# Views: Giveaway
# --------------------------------------------------------------------------- #


class GiveawayEnterView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🎉 Enter Giveaway", style=discord.ButtonStyle.secondary, custom_id="giveaway_enter")
    async def enter(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = q1("SELECT * FROM giveaways WHERE message_id=?", (interaction.message.id,))
        if not row or row["ended"]:
            await interaction.response.send_message(embed=error_embed("This giveaway has already ended."), ephemeral=True)
            return

        entries = json.loads(row["entries"])
        if interaction.user.id in entries:
            entries.remove(interaction.user.id)
            action = "left"
        else:
            entries.append(interaction.user.id)
            action = "entered"

        ex("UPDATE giveaways SET entries=? WHERE message_id=?", (json.dumps(entries), row["message_id"]))
        await interaction.response.send_message(
            embed=success_embed(f"You have **{action}** the giveaway for **{row['prize']}**."), ephemeral=True
        )

        try:
            embed = interaction.message.embeds[0]
            embed.set_field_at(
                0, name="Participants", value=str(len(entries)), inline=True
            ) if embed.fields else embed.add_field(name="Participants", value=str(len(entries)), inline=True)
            await interaction.message.edit(embed=embed)
        except (IndexError, discord.HTTPException):
            pass


def parse_duration(duration: str) -> int:
    """Parse a duration like '10m', '2h', '1d' into seconds. Raises ValueError."""
    match = re.fullmatch(r"(\d+)\s*([smhd])", duration.strip().lower())
    if not match:
        raise ValueError("Invalid duration format. Use formats like 30s, 10m, 2h, 1d.")
    amount, unit = int(match.group(1)), match.group(2)
    multiplier = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return amount * multiplier


# --------------------------------------------------------------------------- #
# Views: Tickets
# --------------------------------------------------------------------------- #


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="📩 Open Ticket", style=discord.ButtonStyle.secondary, custom_id="ticket_open")
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        cfg = q1("SELECT * FROM tickets_config WHERE guild_id=?", (guild.id,))
        if not cfg:
            await interaction.response.send_message(embed=error_embed("The ticket system isn't configured."), ephemeral=True)
            return

        existing = q1(
            "SELECT * FROM tickets WHERE guild_id=? AND user_id=? AND status='open'", (guild.id, interaction.user.id)
        )
        if existing:
            channel = guild.get_channel(existing["channel_id"])
            if channel:
                await interaction.response.send_message(
                    embed=error_embed(f"You already have an open ticket: {channel.mention}"), ephemeral=True
                )
                return
            else:
                ex("DELETE FROM tickets WHERE channel_id=?", (existing["channel_id"],))

        await interaction.response.defer(ephemeral=True)

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
        }
        staff_role = guild.get_role(cfg["staff_role_id"]) if cfg["staff_role_id"] else None
        if staff_role:
            overwrites[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

        category = guild.get_channel(cfg["category_id"]) if cfg["category_id"] else None

        safe_name = re.sub(r"[^a-z0-9-]", "", interaction.user.name.lower().replace(" ", "-"))[:20] or "user"
        try:
            channel = await guild.create_text_channel(
                name=f"ticket-{safe_name}",
                overwrites=overwrites,
                category=category if isinstance(category, discord.CategoryChannel) else None,
                reason=f"Ticket opened by {interaction.user}",
            )
        except discord.Forbidden:
            await interaction.followup.send(embed=error_embed("I don't have permission to create ticket channels."), ephemeral=True)
            return

        ex(
            "INSERT INTO tickets (channel_id, guild_id, user_id, status, created_at) VALUES (?,?,?,'open',?)",
            (channel.id, guild.id, interaction.user.id, datetime.now(timezone.utc).timestamp()),
        )

        embed = black_embed(
            title="🎫 Support Ticket",
            description=(
                f"Hello {interaction.user.mention}, thanks for reaching out.\n"
                "Staff will be with you shortly. Use the buttons below to manage this ticket."
            ),
            timestamp=discord.utils.utcnow(),
        )
        await channel.send(content=interaction.user.mention, embed=embed, view=TicketControlView())
        await interaction.followup.send(embed=success_embed(f"Your ticket has been created: {channel.mention}"), ephemeral=True)
        await log_action(guild, f"🎫 Ticket opened by {interaction.user.mention}: {channel.mention}", title="Ticket Opened")


def _is_ticket_staff(interaction: discord.Interaction, cfg: sqlite3.Row) -> bool:
    if interaction.user.guild_permissions.administrator or interaction.user.guild_permissions.manage_channels:
        return True
    if cfg and cfg["staff_role_id"]:
        role = interaction.guild.get_role(cfg["staff_role_id"])
        if role and role in interaction.user.roles:
            return True
    return False


class TicketControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🔒 Close", style=discord.ButtonStyle.secondary, custom_id="ticket_close")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        ticket = q1("SELECT * FROM tickets WHERE channel_id=?", (interaction.channel.id,))
        if not ticket:
            await interaction.response.send_message(embed=error_embed("This isn't a ticket channel."), ephemeral=True)
            return
        cfg = q1("SELECT * FROM tickets_config WHERE guild_id=?", (interaction.guild.id,))
        if not (interaction.user.id == ticket["user_id"] or _is_ticket_staff(interaction, cfg)):
            await deny(interaction)
            return
        if ticket["status"] == "closed":
            await interaction.response.send_message(embed=error_embed("This ticket is already closed."), ephemeral=True)
            return

        ex("UPDATE tickets SET status='closed' WHERE channel_id=?", (interaction.channel.id,))
        opener = interaction.guild.get_member(ticket["user_id"])
        try:
            overwrite = interaction.channel.overwrites_for(opener) if opener else discord.PermissionOverwrite()
            overwrite.send_messages = False
            if opener:
                await interaction.channel.set_permissions(opener, overwrite=overwrite)
        except (discord.Forbidden, discord.HTTPException):
            pass

        await interaction.response.send_message(embed=black_embed(title="🔒 Ticket Closed", description=f"Closed by {interaction.user.mention}."))
        await log_action(interaction.guild, f"🔒 Ticket {interaction.channel.mention} closed by {interaction.user.mention}", title="Ticket Closed")

    @discord.ui.button(label="🔓 Reopen", style=discord.ButtonStyle.secondary, custom_id="ticket_reopen")
    async def reopen_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        ticket = q1("SELECT * FROM tickets WHERE channel_id=?", (interaction.channel.id,))
        if not ticket:
            await interaction.response.send_message(embed=error_embed("This isn't a ticket channel."), ephemeral=True)
            return
        cfg = q1("SELECT * FROM tickets_config WHERE guild_id=?", (interaction.guild.id,))
        if not _is_ticket_staff(interaction, cfg):
            await deny(interaction)
            return
        if ticket["status"] == "open":
            await interaction.response.send_message(embed=error_embed("This ticket is already open."), ephemeral=True)
            return

        ex("UPDATE tickets SET status='open' WHERE channel_id=?", (interaction.channel.id,))
        opener = interaction.guild.get_member(ticket["user_id"])
        try:
            if opener:
                await interaction.channel.set_permissions(
                    opener, overwrite=discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
                )
        except (discord.Forbidden, discord.HTTPException):
            pass

        await interaction.response.send_message(embed=black_embed(title="🔓 Ticket Reopened", description=f"Reopened by {interaction.user.mention}."))
        await log_action(interaction.guild, f"🔓 Ticket {interaction.channel.mention} reopened by {interaction.user.mention}", title="Ticket Reopened")

    @discord.ui.button(label="🗑️ Delete", style=discord.ButtonStyle.danger, custom_id="ticket_delete")
    async def delete_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        ticket = q1("SELECT * FROM tickets WHERE channel_id=?", (interaction.channel.id,))
        cfg = q1("SELECT * FROM tickets_config WHERE guild_id=?", (interaction.guild.id,))
        if ticket and not _is_ticket_staff(interaction, cfg):
            await deny(interaction)
            return

        await interaction.response.send_message(embed=black_embed(title="🗑️ Deleting Ticket", description="This channel will be deleted in 5 seconds."))
        await log_action(interaction.guild, f"🗑️ Ticket #{interaction.channel.name} deleted by {interaction.user.mention}", title="Ticket Deleted")
        if ticket:
            ex("DELETE FROM tickets WHERE channel_id=?", (interaction.channel.id,))
        await asyncio.sleep(5)
        try:
            await interaction.channel.delete(reason=f"Ticket deleted by {interaction.user}")
        except (discord.Forbidden, discord.HTTPException):
            pass


# --------------------------------------------------------------------------- #
# Views: Shop
# --------------------------------------------------------------------------- #


class ShopItemModal(discord.ui.Modal):
    def __init__(self, guild_id: int, edit_item_id: int = None):
        super().__init__(title="Edit Shop Item" if edit_item_id else "Add Shop Item")
        self.guild_id = guild_id
        self.edit_item_id = edit_item_id

        existing = None
        if edit_item_id:
            existing = q1("SELECT * FROM shop_items WHERE item_id=?", (edit_item_id,))

        self.name = discord.ui.TextInput(
            label="Item name", default=existing["name"] if existing else None, max_length=100
        )
        self.price = discord.ui.TextInput(
            label="Price (credits)", default=str(existing["price"]) if existing else None, max_length=10
        )
        self.role_id = discord.ui.TextInput(
            label="Role ID to give on purchase", default=str(existing["role_id"]) if existing else None, max_length=25
        )
        self.add_item(self.name)
        self.add_item(self.price)
        self.add_item(self.role_id)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            price = int(self.price.value)
            role_id = int(self.role_id.value)
            if price < 0:
                raise ValueError
        except ValueError:
            await interaction.response.send_message(embed=error_embed("Price and Role ID must be valid numbers."), ephemeral=True)
            return

        role = interaction.guild.get_role(role_id)
        if role is None:
            await interaction.response.send_message(embed=error_embed("I couldn't find a role with that ID."), ephemeral=True)
            return

        if self.edit_item_id:
            ex(
                "UPDATE shop_items SET name=?, price=?, role_id=? WHERE item_id=?",
                (self.name.value, price, role_id, self.edit_item_id),
            )
            msg = f"Updated **{self.name.value}** — {price} credits → {role.mention}"
        else:
            ex(
                "INSERT INTO shop_items (guild_id, name, price, role_id) VALUES (?,?,?,?)",
                (self.guild_id, self.name.value, price, role_id),
            )
            msg = f"Added **{self.name.value}** — {price} credits → {role.mention}"

        await interaction.response.send_message(embed=success_embed(msg), ephemeral=True)


class ShopManageView(discord.ui.View):
    def __init__(self, guild_id: int, owner_id: int):
        super().__init__(timeout=180)
        self.guild_id = guild_id
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                embed=error_embed("Only the person who opened this menu can use it."), ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="➕ Add Item", style=discord.ButtonStyle.secondary)
    async def add_item_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ShopItemModal(self.guild_id))

    @discord.ui.button(label="✏️ Edit Item", style=discord.ButtonStyle.secondary)
    async def edit_item(self, interaction: discord.Interaction, button: discord.ui.Button):
        items = q("SELECT * FROM shop_items WHERE guild_id=?", (self.guild_id,))
        if not items:
            await interaction.response.send_message(embed=error_embed("There are no items to edit."), ephemeral=True)
            return
        await interaction.response.send_message(
            "Pick an item to edit:", view=ItemSelectView(items, "edit", self.guild_id, self.owner_id), ephemeral=True
        )

    @discord.ui.button(label="🗑️ Remove Item", style=discord.ButtonStyle.danger)
    async def remove_item(self, interaction: discord.Interaction, button: discord.ui.Button):
        items = q("SELECT * FROM shop_items WHERE guild_id=?", (self.guild_id,))
        if not items:
            await interaction.response.send_message(embed=error_embed("There are no items to remove."), ephemeral=True)
            return
        await interaction.response.send_message(
            "Pick an item to remove:", view=ItemSelectView(items, "remove", self.guild_id, self.owner_id), ephemeral=True
        )

    @discord.ui.button(label="📋 View Items", style=discord.ButtonStyle.secondary)
    async def view_items(self, interaction: discord.Interaction, button: discord.ui.Button):
        items = q("SELECT * FROM shop_items WHERE guild_id=?", (self.guild_id,))
        if not items:
            await interaction.response.send_message(embed=error_embed("The shop is empty."), ephemeral=True)
            return
        embed = black_embed(title="🛒 Shop Items")
        for item in items:
            role = interaction.guild.get_role(item["role_id"])
            embed.add_field(
                name=f"#{item['item_id']} — {item['name']}",
                value=f"💰 {item['price']} credits\n🎭 {role.mention if role else '`deleted role`'}",
                inline=True,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)


class ItemSelectView(discord.ui.View):
    def __init__(self, items, action: str, guild_id: int, owner_id: int):
        super().__init__(timeout=60)
        self.action = action
        self.guild_id = guild_id
        self.owner_id = owner_id
        options = [
            discord.SelectOption(label=f"{i['name']} ({i['price']} cr)", value=str(i["item_id"]))
            for i in items[:25]
        ]
        self.select = discord.ui.Select(placeholder="Choose an item...", options=options)
        self.select.callback = self.on_select
        self.add_item(self.select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    async def on_select(self, interaction: discord.Interaction):
        item_id = int(self.select.values[0])
        if self.action == "remove":
            item = q1("SELECT * FROM shop_items WHERE item_id=?", (item_id,))
            ex("DELETE FROM shop_items WHERE item_id=?", (item_id,))
            await interaction.response.edit_message(content=None, embed=success_embed(f"Removed **{item['name']}** from the shop."), view=None)
        else:
            await interaction.response.send_modal(ShopItemModal(self.guild_id, edit_item_id=item_id))


class ShopPurchaseView(discord.ui.View):
    def __init__(self, items):
        super().__init__(timeout=120)
        options = [
            discord.SelectOption(label=f"{i['name']} — {i['price']} credits", value=str(i["item_id"]))
            for i in items[:25]
        ]
        self.select = discord.ui.Select(placeholder="Choose an item to purchase...", options=options)
        self.select.callback = self.on_select
        self.add_item(self.select)

    async def on_select(self, interaction: discord.Interaction):
        item_id = int(self.select.values[0])
        item = q1("SELECT * FROM shop_items WHERE item_id=?", (item_id,))
        if not item:
            await interaction.response.send_message(embed=error_embed("That item no longer exists."), ephemeral=True)
            return

        role = interaction.guild.get_role(item["role_id"])
        if role is None:
            await interaction.response.send_message(embed=error_embed("That item's role has been deleted. Contact an admin."), ephemeral=True)
            return

        if role in interaction.user.roles:
            await interaction.response.send_message(embed=error_embed("You already own this item."), ephemeral=True)
            return

        balance = get_balance(interaction.guild.id, interaction.user.id)
        if balance < item["price"]:
            await interaction.response.send_message(
                embed=error_embed(f"You need {item['price']} credits but only have {balance}."), ephemeral=True
            )
            return

        try:
            await interaction.user.add_roles(role, reason=f"Purchased {item['name']}")
        except discord.Forbidden:
            await interaction.response.send_message(embed=error_embed("I don't have permission to give that role."), ephemeral=True)
            return

        add_balance(interaction.guild.id, interaction.user.id, -item["price"])
        ex(
            "INSERT OR IGNORE INTO purchased_roles (guild_id, user_id, role_id) VALUES (?,?,?)",
            (interaction.guild.id, interaction.user.id, role.id),
        )
        await interaction.response.send_message(
            embed=success_embed(f"You purchased **{item['name']}** for {item['price']} credits and received {role.mention}!"),
            ephemeral=True,
        )
        await log_action(
            interaction.guild,
            f"🛒 {interaction.user.mention} purchased **{item['name']}** for {item['price']} credits.",
            title="Shop Purchase",
        )


# --------------------------------------------------------------------------- #
# Views: Embed Creator
# --------------------------------------------------------------------------- #


class EmbedCreatorModal(discord.ui.Modal, title="Create Embed"):
    def __init__(self, state: dict):
        super().__init__()
        self.state = state
        self.f_title = discord.ui.TextInput(label="Title", required=False, default=state.get("title"), max_length=256)
        self.f_desc = discord.ui.TextInput(
            label="Description", required=False, style=discord.TextStyle.paragraph, default=state.get("description"), max_length=4000
        )
        self.f_footer = discord.ui.TextInput(label="Footer", required=False, default=state.get("footer"), max_length=2048)
        self.f_thumb = discord.ui.TextInput(label="Thumbnail URL", required=False, default=state.get("thumbnail"), max_length=500)
        self.f_image = discord.ui.TextInput(label="Image URL", required=False, default=state.get("image"), max_length=500)
        for f in (self.f_title, self.f_desc, self.f_footer, self.f_thumb, self.f_image):
            self.add_item(f)

    async def on_submit(self, interaction: discord.Interaction):
        self.state["title"] = self.f_title.value or None
        self.state["description"] = self.f_desc.value or None
        self.state["footer"] = self.f_footer.value or None
        self.state["thumbnail"] = self.f_thumb.value or None
        self.state["image"] = self.f_image.value or None
        await interaction.response.edit_message(embed=build_embed_from_state(self.state), view=EmbedCreatorView(self.state))


class EmbedFieldModal(discord.ui.Modal, title="Add Field"):
    name = discord.ui.TextInput(label="Field name", max_length=256)
    value = discord.ui.TextInput(label="Field value", style=discord.TextStyle.paragraph, max_length=1024)
    inline = discord.ui.TextInput(label="Inline? (yes/no)", default="yes", max_length=3)

    def __init__(self, state: dict):
        super().__init__()
        self.state = state

    async def on_submit(self, interaction: discord.Interaction):
        self.state.setdefault("fields", []).append(
            {"name": self.name.value, "value": self.value.value, "inline": self.inline.value.lower().startswith("y")}
        )
        await interaction.response.edit_message(embed=build_embed_from_state(self.state), view=EmbedCreatorView(self.state))


class EmbedAuthorModal(discord.ui.Modal, title="Set Author"):
    author_name = discord.ui.TextInput(label="Author name", max_length=256)
    author_icon = discord.ui.TextInput(label="Author icon URL", required=False, max_length=500)

    def __init__(self, state: dict):
        super().__init__()
        self.state = state

    async def on_submit(self, interaction: discord.Interaction):
        self.state["author"] = self.author_name.value
        self.state["author_icon"] = self.author_icon.value or None
        await interaction.response.edit_message(embed=build_embed_from_state(self.state), view=EmbedCreatorView(self.state))


def build_embed_from_state(state: dict) -> discord.Embed:
    embed = black_embed(title=state.get("title"), description=state.get("description"))
    if state.get("footer"):
        embed.set_footer(text=state["footer"])
    if state.get("thumbnail"):
        embed.set_thumbnail(url=state["thumbnail"])
    if state.get("image"):
        embed.set_image(url=state["image"])
    if state.get("author"):
        icon = state.get("author_icon")
        if icon:
            embed.set_author(name=state["author"], icon_url=icon)
        else:
            embed.set_author(name=state["author"])
    if state.get("timestamp"):
        embed.timestamp = discord.utils.utcnow()
    for f in state.get("fields", []):
        embed.add_field(name=f["name"], value=f["value"], inline=f["inline"])
    if not embed.title and not embed.description and not state.get("fields"):
        embed.description = "*(empty — use the buttons below to add content)*"
    return embed


class EmbedCreatorView(discord.ui.View):
    def __init__(self, state: dict):
        super().__init__(timeout=300)
        self.state = state

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.state["owner_id"]

    @discord.ui.button(label="Edit Text", style=discord.ButtonStyle.secondary, row=0)
    async def edit_text(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(EmbedCreatorModal(self.state))

    @discord.ui.button(label="Set Author", style=discord.ButtonStyle.secondary, row=0)
    async def set_author(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(EmbedAuthorModal(self.state))

    @discord.ui.button(label="Add Field", style=discord.ButtonStyle.secondary, row=0)
    async def add_field(self, interaction: discord.Interaction, button: discord.ui.Button):
        if len(self.state.get("fields", [])) >= 25:
            await interaction.response.send_message(embed=error_embed("Max 25 fields."), ephemeral=True)
            return
        await interaction.response.send_modal(EmbedFieldModal(self.state))

    @discord.ui.button(label="Toggle Timestamp", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_ts(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.state["timestamp"] = not self.state.get("timestamp", False)
        await interaction.response.edit_message(embed=build_embed_from_state(self.state), view=self)

    @discord.ui.button(label="✅ Send", style=discord.ButtonStyle.success, row=1)
    async def send(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = interaction.guild.get_channel(self.state["channel_id"])
        if channel is None:
            await interaction.response.send_message(embed=error_embed("That channel no longer exists."), ephemeral=True)
            return
        try:
            await channel.send(embed=build_embed_from_state(self.state))
        except discord.Forbidden:
            await interaction.response.send_message(embed=error_embed("I can't send messages in that channel."), ephemeral=True)
            return
        await interaction.response.edit_message(content=f"✅ Sent to {channel.mention}.", embed=None, view=None)

    @discord.ui.button(label="❌ Cancel", style=discord.ButtonStyle.danger, row=1)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Cancelled.", embed=None, view=None)


# --------------------------------------------------------------------------- #
# Slash Commands: Giveaways
# --------------------------------------------------------------------------- #

giveaway_group = app_commands.Group(name="giveaway", description="Manage giveaways")


@giveaway_group.command(name="start", description="Start a giveaway")
@app_commands.describe(duration="e.g. 30s, 10m, 2h, 1d", prize="What are you giving away?", winners="Number of winners")
async def giveaway_start(interaction: discord.Interaction, duration: str, prize: str, winners: app_commands.Range[int, 1, 50]):
    if not has_manage_guild(interaction):
        await deny(interaction, "You need Manage Server permission to start giveaways.")
        return
    try:
        seconds = parse_duration(duration)
    except ValueError as e:
        await interaction.response.send_message(embed=error_embed(str(e)), ephemeral=True)
        return

    end_time = datetime.now(timezone.utc).timestamp() + seconds
    embed = black_embed(
        title="🎉 Giveaway!",
        description=f"**Prize:** {prize}\nClick the button below to enter!\nEnds: <t:{int(end_time)}:R>\nHosted by: {interaction.user.mention}",
    )
    embed.add_field(name="Participants", value="0", inline=True)
    embed.add_field(name="Winners", value=str(winners), inline=True)

    await interaction.response.send_message(embed=embed, view=GiveawayEnterView())
    message = await interaction.original_response()

    ex(
        "INSERT INTO giveaways (message_id, guild_id, channel_id, prize, winners_count, end_time, host_id) VALUES (?,?,?,?,?,?,?)",
        (message.id, interaction.guild.id, interaction.channel.id, prize, winners, end_time, interaction.user.id),
    )
    await log_action(interaction.guild, f"🎁 {interaction.user.mention} started a giveaway for **{prize}**.", title="Giveaway Started")


bot.tree.add_command(giveaway_group)


# --------------------------------------------------------------------------- #
# Slash Commands: User utility
# --------------------------------------------------------------------------- #


@bot.tree.command(name="avatar", description="Show a user's avatar")
@app_commands.describe(user="The user whose avatar to show (defaults to you)")
async def avatar_cmd(interaction: discord.Interaction, user: discord.Member = None):
    target = user or interaction.user
    avatar = target.display_avatar
    embed = black_embed(title=f"{target.display_name}'s Avatar")
    embed.set_image(url=avatar.url)

    view = discord.ui.View()
    for fmt in ("png", "jpg", "webp"):
        view.add_item(discord.ui.Button(label=fmt.upper(), url=avatar.replace(format=fmt, size=1024).url))
    if avatar.is_animated():
        view.add_item(discord.ui.Button(label="GIF", url=avatar.replace(format="gif", size=1024).url))

    await interaction.response.send_message(embed=embed, view=view)


# --------------------------------------------------------------------------- #
# Slash Commands: Economy
# --------------------------------------------------------------------------- #


@bot.tree.command(name="credit-balance", description="Show a member's credit balance")
@app_commands.describe(user="The member to check (defaults to you)")
async def credit_balance(interaction: discord.Interaction, user: discord.Member = None):
    target = user or interaction.user
    bal = get_balance(interaction.guild.id, target.id)
    await interaction.response.send_message(embed=black_embed(description=f"💰 {target.mention} has **{bal:,}** credits."))


@bot.tree.command(name="credits-transfer", description="Transfer credits to another member")
@app_commands.describe(recipient="Who to send credits to", amount="How many credits to send")
async def credits_transfer(interaction: discord.Interaction, recipient: discord.Member, amount: app_commands.Range[int, 1, None]):
    if recipient.bot:
        await interaction.response.send_message(embed=error_embed("You can't transfer credits to a bot."), ephemeral=True)
        return
    if recipient.id == interaction.user.id:
        await interaction.response.send_message(embed=error_embed("You can't transfer credits to yourself."), ephemeral=True)
        return

    sender_balance = get_balance(interaction.guild.id, interaction.user.id)
    if amount > sender_balance:
        await interaction.response.send_message(
            embed=error_embed(f"You only have {sender_balance:,} credits."), ephemeral=True
        )
        return

    add_balance(interaction.guild.id, interaction.user.id, -amount)
    add_balance(interaction.guild.id, recipient.id, amount)

    await interaction.response.send_message(
        embed=success_embed(f"{interaction.user.mention} transferred **{amount:,}** credits to {recipient.mention}.")
    )
    await log_action(
        interaction.guild,
        f"💸 {interaction.user.mention} transferred {amount:,} credits to {recipient.mention}.",
        title="Credit Transfer",
    )


credit_group = app_commands.Group(name="credit", description="Credit administration")


@credit_group.command(name="add", description="[Admin] Add credits to a member")
@app_commands.describe(user="Member to give credits to", amount="Amount of credits to add")
async def credit_add(interaction: discord.Interaction, user: discord.Member, amount: app_commands.Range[int, 1, None]):
    if not has_manage_guild(interaction):
        await deny(interaction, "You need Manage Server permission to add credits.")
        return

    add_balance(interaction.guild.id, user.id, amount)
    new_balance = get_balance(interaction.guild.id, user.id)
    await interaction.response.send_message(
        embed=success_embed(f"Added **{amount:,}** credits to {user.mention}. New balance: {new_balance:,}.")
    )
    await log_action(
        interaction.guild, f"🛠️ {interaction.user.mention} added {amount:,} credits to {user.mention}.", title="Admin Credit Add"
    )


bot.tree.add_command(credit_group)


# --------------------------------------------------------------------------- #
# Slash Commands: Shop
# --------------------------------------------------------------------------- #


@bot.tree.command(name="shop-manage", description="[Admin] Manage the server shop")
async def shop_manage(interaction: discord.Interaction):
    if not has_manage_guild(interaction):
        await deny(interaction, "You need Manage Server permission to manage the shop.")
        return
    await interaction.response.send_message(
        embed=black_embed(title="🛒 Shop Management", description="Use the buttons below to manage shop items."),
        view=ShopManageView(interaction.guild.id, interaction.user.id),
        ephemeral=True,
    )


@bot.tree.command(name="shop-view", description="View and purchase items from the shop")
async def shop_view(interaction: discord.Interaction):
    items = q("SELECT * FROM shop_items WHERE guild_id=?", (interaction.guild.id,))
    if not items:
        await interaction.response.send_message(embed=error_embed("The shop is currently empty."), ephemeral=True)
        return

    embed = black_embed(title="🛒 Server Shop", description="Select an item below to purchase it.")
    for item in items:
        role = interaction.guild.get_role(item["role_id"])
        embed.add_field(
            name=f"{item['name']} — {item['price']:,} credits",
            value=role.mention if role else "`role unavailable`",
            inline=True,
        )
    await interaction.response.send_message(embed=embed, view=ShopPurchaseView(items), ephemeral=True)


# --------------------------------------------------------------------------- #
# Slash Commands: Welcome / Goodbye
# --------------------------------------------------------------------------- #


@bot.tree.command(name="welcome-goodbye-message-set", description="[Admin] Configure welcome & goodbye messages")
@app_commands.describe(
    channel="Channel to send welcome/goodbye messages in",
    welcome_message="Welcome message. Placeholders: {user} {username} {server} {membercount}",
    goodbye_message="Goodbye message. Placeholders: {user} {username} {server} {membercount}",
)
async def welcome_goodbye_set(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    welcome_message: str = None,
    goodbye_message: str = None,
):
    if not has_manage_guild(interaction):
        await deny(interaction, "You need Manage Server permission to configure this.")
        return

    existing = q1("SELECT * FROM welcome_goodbye WHERE guild_id=?", (interaction.guild.id,))
    welcome_message = welcome_message or (existing["welcome_msg"] if existing else None)
    goodbye_message = goodbye_message or (existing["goodbye_msg"] if existing else None)

    ex(
        """INSERT INTO welcome_goodbye (guild_id, channel_id, welcome_msg, goodbye_msg) VALUES (?,?,?,?)
           ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id, welcome_msg=excluded.welcome_msg, goodbye_msg=excluded.goodbye_msg""",
        (interaction.guild.id, channel.id, welcome_message, goodbye_message),
    )
    await interaction.response.send_message(
        embed=success_embed(f"Welcome/goodbye messages will be sent in {channel.mention}."), ephemeral=True
    )
    await log_action(interaction.guild, f"⚙️ {interaction.user.mention} updated welcome/goodbye settings.", title="Config Change")


# --------------------------------------------------------------------------- #
# Slash Commands: Message-role milestones
# --------------------------------------------------------------------------- #


@bot.tree.command(name="message-role-set", description="[Admin] Configure message-count milestone roles")
@app_commands.describe(action="add, remove, or list", messages="Message count threshold", role="Role to grant")
@app_commands.choices(action=[
    app_commands.Choice(name="add", value="add"),
    app_commands.Choice(name="remove", value="remove"),
    app_commands.Choice(name="list", value="list"),
])
async def message_role_set(interaction: discord.Interaction, action: app_commands.Choice[str], messages: int = None, role: discord.Role = None):
    if not has_manage_guild(interaction):
        await deny(interaction, "You need Manage Server permission to configure this.")
        return

    if action.value == "list":
        rows = q("SELECT * FROM message_roles WHERE guild_id=? ORDER BY milestone ASC", (interaction.guild.id,))
        if not rows:
            await interaction.response.send_message(embed=error_embed("No message-role milestones configured."), ephemeral=True)
            return
        desc = "\n".join(f"**{r['milestone']:,}** messages → <@&{r['role_id']}>" for r in rows)
        await interaction.response.send_message(embed=black_embed(title="🎖️ Message-Role Milestones", description=desc))
        return

    if messages is None or messages <= 0:
        await interaction.response.send_message(embed=error_embed("Please provide a valid message count."), ephemeral=True)
        return

    if action.value == "add":
        if role is None:
            await interaction.response.send_message(embed=error_embed("Please specify a role to grant."), ephemeral=True)
            return
        ex(
            """INSERT INTO message_roles (guild_id, milestone, role_id) VALUES (?,?,?)
               ON CONFLICT(guild_id, milestone) DO UPDATE SET role_id=excluded.role_id""",
            (interaction.guild.id, messages, role.id),
        )
        await interaction.response.send_message(embed=success_embed(f"At **{messages:,}** messages, members will now receive {role.mention}."))
    else:
        ex("DELETE FROM message_roles WHERE guild_id=? AND milestone=?", (interaction.guild.id, messages))
        await interaction.response.send_message(embed=success_embed(f"Removed the milestone at **{messages:,}** messages."))

    await log_action(interaction.guild, f"⚙️ {interaction.user.mention} updated message-role milestones.", title="Config Change")


# --------------------------------------------------------------------------- #
# Slash Commands: Leveling system
# --------------------------------------------------------------------------- #

level_group = app_commands.Group(name="level", description="Leveling system")


@level_group.command(name="rank", description="Check your or another member's level and XP")
@app_commands.describe(member="The member to check (defaults to you)")
async def level_rank(interaction: discord.Interaction, member: discord.Member = None):
    target = member or interaction.user
    row = q1("SELECT xp, level FROM levels WHERE guild_id=? AND user_id=?", (interaction.guild.id, target.id))
    xp = row["xp"] if row else 0
    level = row["level"] if row else 0
    cur_floor = xp_for_level(level)
    next_floor = xp_for_level(level + 1)

    embed = black_embed(title=f"🏆 Rank — {target.display_name}")
    embed.add_field(name="Level", value=str(level), inline=True)
    embed.add_field(name="Total XP", value=f"{xp:,}", inline=True)
    embed.add_field(name="Progress to next level", value=f"{xp - cur_floor:,} / {next_floor - cur_floor:,} XP", inline=False)
    embed.set_thumbnail(url=target.display_avatar.url)
    await interaction.response.send_message(embed=embed)


@level_group.command(name="leaderboard", description="Show the server's XP leaderboard")
async def level_leaderboard(interaction: discord.Interaction):
    rows = q("SELECT * FROM levels WHERE guild_id=? ORDER BY xp DESC LIMIT 10", (interaction.guild.id,))
    if not rows:
        await interaction.response.send_message(embed=error_embed("No one has earned XP yet."), ephemeral=True)
        return
    lines = [f"**{i}.** <@{r['user_id']}> — Level {r['level']} ({r['xp']:,} XP)" for i, r in enumerate(rows, start=1)]
    await interaction.response.send_message(embed=black_embed(title="🏆 XP Leaderboard", description="\n".join(lines)))


@level_group.command(name="channel-messages", description="[Admin] Set the channel where level-up messages are sent")
@app_commands.describe(channel="Channel for level-up announcements (omit to announce in the channel the member leveled up in)")
async def level_channel_messages(interaction: discord.Interaction, channel: discord.TextChannel = None):
    if not has_manage_guild(interaction):
        await deny(interaction, "You need Manage Server permission to do that.")
        return
    ex(
        """INSERT INTO level_settings (guild_id, channel_id) VALUES (?,?)
           ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id""",
        (interaction.guild.id, channel.id if channel else None),
    )
    if channel:
        await interaction.response.send_message(embed=success_embed(f"Level-up messages will now be sent to {channel.mention}."), ephemeral=True)
    else:
        await interaction.response.send_message(
            embed=success_embed("Level-up messages will now be sent in whichever channel the member leveled up in."), ephemeral=True
        )
    await log_action(interaction.guild, f"⚙️ {interaction.user.mention} updated the level-up announcement channel.", title="Config Change")


bot.tree.add_command(level_group)


@bot.tree.command(name="level-role-milestone", description="[Admin] Configure level milestone roles")
@app_commands.describe(action="add, remove, or list", level="Level threshold", role="Role to grant")
@app_commands.choices(action=[
    app_commands.Choice(name="add", value="add"),
    app_commands.Choice(name="remove", value="remove"),
    app_commands.Choice(name="list", value="list"),
])
async def level_role_milestone(interaction: discord.Interaction, action: app_commands.Choice[str], level: int = None, role: discord.Role = None):
    if not has_manage_guild(interaction):
        await deny(interaction, "You need Manage Server permission to configure this.")
        return

    if action.value == "list":
        rows = q("SELECT * FROM level_roles WHERE guild_id=? ORDER BY milestone ASC", (interaction.guild.id,))
        if not rows:
            await interaction.response.send_message(embed=error_embed("No level milestones configured."), ephemeral=True)
            return
        desc = "\n".join(f"**Level {r['milestone']}** → <@&{r['role_id']}>" for r in rows)
        await interaction.response.send_message(embed=black_embed(title="🎖️ Level-Role Milestones", description=desc))
        return

    if level is None or level <= 0:
        await interaction.response.send_message(embed=error_embed("Please provide a valid level."), ephemeral=True)
        return

    if action.value == "add":
        if role is None:
            await interaction.response.send_message(embed=error_embed("Please specify a role to grant."), ephemeral=True)
            return
        ex(
            """INSERT INTO level_roles (guild_id, milestone, role_id) VALUES (?,?,?)
               ON CONFLICT(guild_id, milestone) DO UPDATE SET role_id=excluded.role_id""",
            (interaction.guild.id, level, role.id),
        )
        await interaction.response.send_message(embed=success_embed(f"At **Level {level}**, members will now receive {role.mention}."))
    else:
        ex("DELETE FROM level_roles WHERE guild_id=? AND milestone=?", (interaction.guild.id, level))
        await interaction.response.send_message(embed=success_embed(f"Removed the milestone at **Level {level}**."))

    await log_action(interaction.guild, f"⚙️ {interaction.user.mention} updated level-role milestones.", title="Config Change")


# --------------------------------------------------------------------------- #
# Slash Commands: Channel lock/unlock
# --------------------------------------------------------------------------- #


@bot.tree.command(name="lock", description="[Staff] Lock the current channel")
async def lock_cmd(interaction: discord.Interaction):
    if not has_manage_channels(interaction):
        await deny(interaction, "You need Manage Channels permission to lock channels.")
        return

    channel = interaction.channel
    everyone = interaction.guild.default_role
    overwrite = channel.overwrites_for(everyone)
    previous = overwrite.send_messages  # True / False / None

    ex(
        """INSERT INTO lock_channels (channel_id, guild_id, previous_value) VALUES (?,?,?)
           ON CONFLICT(channel_id) DO UPDATE SET previous_value=excluded.previous_value""",
        (channel.id, interaction.guild.id, json.dumps(previous)),
    )

    overwrite.send_messages = False
    try:
        await channel.set_permissions(everyone, overwrite=overwrite, reason=f"Locked by {interaction.user}")
    except discord.Forbidden:
        await interaction.response.send_message(embed=error_embed("I don't have permission to edit this channel."), ephemeral=True)
        return

    await interaction.response.send_message(
        embed=black_embed(title="🔒 Channel Locked", description=f"This channel has been locked by {interaction.user.mention}.")
    )
    await log_action(interaction.guild, f"🔒 {interaction.user.mention} locked {channel.mention}.", title="Channel Locked")


@bot.tree.command(name="unlock", description="[Staff] Unlock the current channel")
async def unlock_cmd(interaction: discord.Interaction):
    if not has_manage_channels(interaction):
        await deny(interaction, "You need Manage Channels permission to unlock channels.")
        return

    channel = interaction.channel
    everyone = interaction.guild.default_role
    overwrite = channel.overwrites_for(everyone)

    row = q1("SELECT * FROM lock_channels WHERE channel_id=?", (channel.id,))
    previous = json.loads(row["previous_value"]) if row else None
    overwrite.send_messages = previous

    try:
        await channel.set_permissions(everyone, overwrite=overwrite, reason=f"Unlocked by {interaction.user}")
    except discord.Forbidden:
        await interaction.response.send_message(embed=error_embed("I don't have permission to edit this channel."), ephemeral=True)
        return

    if row:
        ex("DELETE FROM lock_channels WHERE channel_id=?", (channel.id,))

    await interaction.response.send_message(
        embed=black_embed(title="🔓 Channel Unlocked", description=f"This channel has been unlocked by {interaction.user.mention}.")
    )
    await log_action(interaction.guild, f"🔓 {interaction.user.mention} unlocked {channel.mention}.", title="Channel Unlocked")


# --------------------------------------------------------------------------- #
# Slash Commands: Server lockdown
# --------------------------------------------------------------------------- #


class LockdownConfirmView(discord.ui.View):
    def __init__(self, owner_id: int):
        super().__init__(timeout=30)
        self.owner_id = owner_id
        self.confirmed = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    @discord.ui.button(label="Confirm Lockdown", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.confirmed = True
        self.stop()
        await interaction.response.edit_message(content="Locking down the server...", view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.confirmed = False
        self.stop()
        await interaction.response.edit_message(content="Cancelled.", view=None)


@bot.tree.command(name="lockdown-server", description="[Admin] Lock down the entire server")
async def lockdown_server(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        await deny(interaction, "You need Administrator permission to lock down the server.")
        return

    existing = q1("SELECT * FROM lockdown WHERE guild_id=?", (interaction.guild.id,))
    if existing and existing["active"]:
        await interaction.response.send_message(embed=error_embed("The server is already in lockdown."), ephemeral=True)
        return

    view = LockdownConfirmView(interaction.user.id)
    await interaction.response.send_message(
        embed=black_embed(title="⚠️ Confirm Server Lockdown", description="This will prevent normal members from sending messages in every text channel. Continue?"),
        view=view,
        ephemeral=True,
    )
    await view.wait()
    if not view.confirmed:
        return

    everyone = interaction.guild.default_role
    data = {}
    for channel in interaction.guild.text_channels:
        try:
            overwrite = channel.overwrites_for(everyone)
            data[str(channel.id)] = overwrite.send_messages
            overwrite.send_messages = False
            await channel.set_permissions(everyone, overwrite=overwrite, reason=f"Server lockdown by {interaction.user}")
        except (discord.Forbidden, discord.HTTPException):
            continue

    ex(
        """INSERT INTO lockdown (guild_id, active, data) VALUES (?,1,?)
           ON CONFLICT(guild_id) DO UPDATE SET active=1, data=excluded.data""",
        (interaction.guild.id, json.dumps(data)),
    )

    await interaction.followup.send(
        embed=black_embed(title="🚨 Server Lockdown Active", description=f"The server has been locked down by {interaction.user.mention}."),
        ephemeral=True,
    )
    await log_action(interaction.guild, f"🚨 {interaction.user.mention} activated a server-wide lockdown.", title="Server Lockdown")


@bot.tree.command(name="unlock-server", description="[Admin] Undo a server-wide lockdown")
async def unlock_server(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        await deny(interaction, "You need Administrator permission to unlock the server.")
        return

    row = q1("SELECT * FROM lockdown WHERE guild_id=?", (interaction.guild.id,))
    if not row or not row["active"]:
        await interaction.response.send_message(embed=error_embed("The server isn't currently in lockdown."), ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    data = json.loads(row["data"])
    everyone = interaction.guild.default_role
    for channel_id, previous in data.items():
        channel = interaction.guild.get_channel(int(channel_id))
        if channel is None:
            continue
        try:
            overwrite = channel.overwrites_for(everyone)
            overwrite.send_messages = previous
            await channel.set_permissions(everyone, overwrite=overwrite, reason=f"Lockdown lifted by {interaction.user}")
        except (discord.Forbidden, discord.HTTPException):
            continue

    ex("UPDATE lockdown SET active=0, data='{}' WHERE guild_id=?", (interaction.guild.id,))
    await interaction.followup.send(
        embed=black_embed(title="✅ Lockdown Lifted", description=f"The server lockdown has been lifted by {interaction.user.mention}."),
        ephemeral=True,
    )
    await log_action(interaction.guild, f"✅ {interaction.user.mention} lifted the server-wide lockdown.", title="Lockdown Lifted")


# --------------------------------------------------------------------------- #
# Slash Commands: Counting
# --------------------------------------------------------------------------- #

counting_group = app_commands.Group(name="counting", description="Configure the counting game")


@counting_group.command(name="set", description="[Admin] Set the counting channel")
@app_commands.describe(channel="The channel members will count in")
async def counting_set(interaction: discord.Interaction, channel: discord.TextChannel):
    if not has_manage_guild(interaction):
        await deny(interaction, "You need Manage Server permission to configure counting.")
        return

    ex(
        """INSERT INTO counting (guild_id, channel_id, current_count, last_user_id, last_message_id, highest_count)
           VALUES (?,?,0,NULL,NULL,0)
           ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id, current_count=0, last_user_id=NULL, last_message_id=NULL""",
        (interaction.guild.id, channel.id),
    )
    await interaction.response.send_message(embed=success_embed(f"Counting channel set to {channel.mention}. Start counting from **1**!"))
    await log_action(interaction.guild, f"🔢 {interaction.user.mention} set the counting channel to {channel.mention}.", title="Config Change")


bot.tree.add_command(counting_group)


# --------------------------------------------------------------------------- #
# Slash Commands: YouTube
# --------------------------------------------------------------------------- #


@bot.tree.command(name="youtube", description="Show the Skullix YouTube channel")
async def youtube_cmd(interaction: discord.Interaction):
    embed = black_embed(
        title="📺 Skullix7",
        description="Check out the channel for videos, highlights and more!",
    )
    embed.set_thumbnail(url="https://www.youtube.com/s/desktop/ee3d6a55/img/favicon_144x144.png")
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Visit YouTube Channel", url="https://www.youtube.com/@Skullix7", emoji="📺"))
    await interaction.response.send_message(embed=embed, view=view)


# --------------------------------------------------------------------------- #
# Slash Commands: Embed Creator
# --------------------------------------------------------------------------- #

embed_group = app_commands.Group(name="embed", description="Create custom embeds")


@embed_group.command(name="create", description="[Staff] Create a custom embed")
@app_commands.describe(channel="Channel to eventually send the embed in")
async def embed_create(interaction: discord.Interaction, channel: discord.TextChannel = None):
    if not has_manage_messages(interaction):
        await deny(interaction, "You need Manage Messages permission to create embeds.")
        return

    state = {"owner_id": interaction.user.id, "channel_id": (channel or interaction.channel).id, "fields": [], "timestamp": False}
    await interaction.response.send_message(
        embed=build_embed_from_state(state),
        view=EmbedCreatorView(state),
        ephemeral=True,
    )


bot.tree.add_command(embed_group)


# --------------------------------------------------------------------------- #
# Slash Commands: Tickets
# --------------------------------------------------------------------------- #

ticket_group = app_commands.Group(name="ticket", description="Support ticket system")


@ticket_group.command(name="setup", description="[Admin] Set up the support ticket system")
@app_commands.describe(
    channel="Channel to send the ticket panel in",
    staff_role="Role that can see and manage tickets",
    category="Category new ticket channels will be created under",
    log_channel="Channel to log ticket activity to",
)
async def ticket_setup(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    staff_role: discord.Role,
    category: discord.CategoryChannel = None,
    log_channel: discord.TextChannel = None,
):
    if not has_manage_guild(interaction):
        await deny(interaction, "You need Manage Server permission to set up tickets.")
        return

    ex(
        """INSERT INTO tickets_config (guild_id, panel_channel_id, category_id, staff_role_id, log_channel_id) VALUES (?,?,?,?,?)
           ON CONFLICT(guild_id) DO UPDATE SET panel_channel_id=excluded.panel_channel_id, category_id=excluded.category_id,
               staff_role_id=excluded.staff_role_id, log_channel_id=excluded.log_channel_id""",
        (interaction.guild.id, channel.id, category.id if category else None, staff_role.id, log_channel.id if log_channel else None),
    )

    embed = black_embed(
        title="🎫 Support Tickets",
        description="Need help? Click the button below to open a private ticket with our staff team.",
    )
    try:
        await channel.send(embed=embed, view=TicketPanelView())
    except discord.Forbidden:
        await interaction.response.send_message(embed=error_embed("I can't send messages in that channel."), ephemeral=True)
        return

    await interaction.response.send_message(embed=success_embed(f"Ticket panel sent in {channel.mention}."), ephemeral=True)
    await log_action(interaction.guild, f"⚙️ {interaction.user.mention} set up the ticket system.", title="Config Change")


bot.tree.add_command(ticket_group)


# --------------------------------------------------------------------------- #
# Slash Commands: Role management
# --------------------------------------------------------------------------- #

role_group = app_commands.Group(name="role", description="Role management")


@role_group.command(name="add", description="[Staff] Add a role to a member")
@app_commands.describe(user="The member to give the role to", role="The role to add")
async def role_add(interaction: discord.Interaction, user: discord.Member, role: discord.Role):
    if not has_manage_roles(interaction):
        await deny(interaction, "You need Manage Roles permission to do that.")
        return

    bot_top_role = interaction.guild.me.top_role
    if role.position >= bot_top_role.position:
        await interaction.response.send_message(
            embed=error_embed(f"I can't assign {role.mention} — it's higher than or equal to my highest role."), ephemeral=True
        )
        return

    if role.permissions.administrator and not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(
            embed=error_embed("You need Administrator permission to give an admin role."), ephemeral=True
        )
        return

    if role in user.roles:
        await interaction.response.send_message(embed=error_embed(f"{user.mention} already has {role.mention}."), ephemeral=True)
        return

    try:
        await user.add_roles(role, reason=f"Added by {interaction.user}")
    except discord.Forbidden:
        await interaction.response.send_message(embed=error_embed("I don't have permission to add that role."), ephemeral=True)
        return

    await interaction.response.send_message(embed=success_embed(f"Added {role.mention} to {user.mention}."))
    await log_action(interaction.guild, f"🎭 {interaction.user.mention} added {role.mention} to {user.mention}.", title="Role Added")


bot.tree.add_command(role_group)


# --------------------------------------------------------------------------- #
# Slash Commands: Ban (with appeal DM)
# --------------------------------------------------------------------------- #


@bot.tree.command(name="ban", description="[Staff] Ban a member (sends them a ban-appeal DM first)")
@app_commands.describe(user="Member to ban", reason="Reason for the ban")
async def ban_cmd(interaction: discord.Interaction, user: discord.Member, reason: str = None):
    if not has_ban_members(interaction):
        await deny(interaction, "You need Ban Members permission to do that.")
        return

    if user.top_role >= interaction.guild.me.top_role:
        await interaction.response.send_message(embed=error_embed("I can't ban that member — their role is too high."), ephemeral=True)
        return

    appeal_url = get_ban_appeal_url(interaction.guild.id)
    dm_embed = black_embed(
        title=f"You have been banned from {interaction.guild.name}",
        description=(
            f"**Reason:** {reason or 'No reason provided.'}\n\n"
            "If you believe this ban was a mistake or would like to appeal, use the button below."
        ),
    )
    dm_view = discord.ui.View()
    dm_view.add_item(discord.ui.Button(label="Submit Ban Appeal", url=appeal_url))

    try:
        await user.send(embed=dm_embed, view=dm_view)
    except (discord.Forbidden, discord.HTTPException):
        pass  # DMs closed — never block the ban because of this.

    try:
        await interaction.guild.ban(user, reason=reason or f"Banned by {interaction.user}", delete_message_days=0)
    except discord.Forbidden:
        await interaction.response.send_message(embed=error_embed("I don't have permission to ban that member."), ephemeral=True)
        return

    await interaction.response.send_message(embed=success_embed(f"Banned {user.mention}. Reason: {reason or 'No reason provided.'}"))
    await log_action(interaction.guild, f"🔨 {interaction.user.mention} banned {user.mention}. Reason: {reason or 'None'}", title="Member Banned")


# --------------------------------------------------------------------------- #
# Slash Commands: General settings
# --------------------------------------------------------------------------- #


@bot.tree.command(name="set-log-channel", description="[Admin] Set the channel used for bot logs")
@app_commands.describe(channel="Channel to send logs to")
async def set_log_channel(interaction: discord.Interaction, channel: discord.TextChannel):
    if not has_manage_guild(interaction):
        await deny(interaction, "You need Manage Server permission to do that.")
        return
    ex(
        """INSERT INTO guild_settings (guild_id, log_channel_id) VALUES (?,?)
           ON CONFLICT(guild_id) DO UPDATE SET log_channel_id=excluded.log_channel_id""",
        (interaction.guild.id, channel.id),
    )
    await interaction.response.send_message(embed=success_embed(f"Logs will now be sent to {channel.mention}."), ephemeral=True)


@bot.tree.command(name="set-ban-appeal-url", description="[Admin] Set the ban appeal website URL")
@app_commands.describe(url="The ban appeal website URL")
async def set_ban_appeal_url(interaction: discord.Interaction, url: str):
    if not interaction.user.guild_permissions.administrator:
        await deny(interaction, "You need Administrator permission to do that.")
        return
    if not (url.startswith("http://") or url.startswith("https://")):
        await interaction.response.send_message(embed=error_embed("Please provide a valid URL."), ephemeral=True)
        return
    ex(
        """INSERT INTO guild_settings (guild_id, ban_appeal_url) VALUES (?,?)
           ON CONFLICT(guild_id) DO UPDATE SET ban_appeal_url=excluded.ban_appeal_url""",
        (interaction.guild.id, url),
    )
    await interaction.response.send_message(embed=success_embed("Ban appeal URL updated."), ephemeral=True)


# --------------------------------------------------------------------------- #
# Prefix Commands
# --------------------------------------------------------------------------- #


@bot.command(name="m")
async def message_stats_cmd(ctx: commands.Context, member: discord.Member = None):
    target = member or ctx.author
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).timestamp()
    row = q1(
        "SELECT COUNT(*) as c FROM message_log WHERE guild_id=? AND user_id=? AND ts>=?",
        (ctx.guild.id, target.id, cutoff),
    )
    last_24h = row["c"] if row else 0

    total_row = q1("SELECT total_count FROM message_counts WHERE guild_id=? AND user_id=?", (ctx.guild.id, target.id))
    total = total_row["total_count"] if total_row else 0

    embed = black_embed(title="📊 Message Statistics", description=f"Stats for {target.mention}")
    embed.add_field(name="Messages in last 24 hours", value=f"{last_24h:,}", inline=True)
    embed.add_field(name="Messages since joining", value=f"{total:,}", inline=True)
    embed.set_thumbnail(url=target.display_avatar.url)
    await ctx.send(embed=embed)


@bot.command(name="afk")
async def afk_cmd(ctx: commands.Context, *, reason: str = "AFK"):
    existing = q1("SELECT * FROM afk WHERE guild_id=? AND user_id=?", (ctx.guild.id, ctx.author.id))
    if existing:
        await ctx.send(embed=error_embed("You're already AFK."))
        return

    original_nick = ctx.author.nick  # None if they had no custom nickname
    renamed = 0
    new_nick = f"(AFK) {ctx.author.display_name}"[:32]
    try:
        await ctx.author.edit(nick=new_nick)
        renamed = 1
    except (discord.Forbidden, discord.HTTPException):
        renamed = 0

    ex(
        "INSERT INTO afk (guild_id, user_id, reason, original_nick, renamed, set_at) VALUES (?,?,?,?,?,?)",
        (ctx.guild.id, ctx.author.id, reason, original_nick, renamed, datetime.now(timezone.utc).timestamp()),
    )
    await ctx.send(embed=black_embed(title="💤 AFK Set", description=f"{ctx.author.mention} is now AFK: {reason}"))


@bot.command(name="credits")
async def credits_cmd(ctx: commands.Context):
    bal = get_balance(ctx.guild.id, ctx.author.id)
    await ctx.send(embed=black_embed(description=f"💰 You have **{bal:,}** credits."))


@bot.command(name="rank")
async def rank_cmd(ctx: commands.Context, member: discord.Member = None):
    target = member or ctx.author
    row = q1("SELECT xp, level FROM levels WHERE guild_id=? AND user_id=?", (ctx.guild.id, target.id))
    xp = row["xp"] if row else 0
    level = row["level"] if row else 0
    cur_floor = xp_for_level(level)
    next_floor = xp_for_level(level + 1)

    embed = black_embed(title=f"🏆 Rank — {target.display_name}")
    embed.add_field(name="Level", value=str(level), inline=True)
    embed.add_field(name="Total XP", value=f"{xp:,}", inline=True)
    embed.add_field(name="Progress to next level", value=f"{xp - cur_floor:,} / {next_floor - cur_floor:,} XP", inline=False)
    embed.set_thumbnail(url=target.display_avatar.url)
    await ctx.send(embed=embed)


@bot.command(name="leaderboard", aliases=["lb"])
async def leaderboard_cmd(ctx: commands.Context):
    rows = q("SELECT * FROM levels WHERE guild_id=? ORDER BY xp DESC LIMIT 10", (ctx.guild.id,))
    if not rows:
        await ctx.send(embed=error_embed("No one has earned XP yet."))
        return
    lines = [f"**{i}.** <@{r['user_id']}> — Level {r['level']} ({r['xp']:,} XP)" for i, r in enumerate(rows, start=1)]
    await ctx.send(embed=black_embed(title="🏆 XP Leaderboard", description="\n".join(lines)))


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.MissingPermissions):
        await ctx.send(embed=error_embed("You don't have permission to use this command."))
        return
    if isinstance(error, commands.MemberNotFound):
        await ctx.send(embed=error_embed("I couldn't find that member."))
        return
    log.exception("Prefix command error", exc_info=error)
    await ctx.send(embed=error_embed("Something went wrong running that command."))


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    bot.run(TOKEN)
