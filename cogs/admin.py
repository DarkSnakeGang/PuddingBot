import asyncio
import os
import subprocess
import sys
import tempfile
from typing import Awaitable, Callable, Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

RESTART_EXIT_CODE = 42
GIT_BRANCH = os.getenv("GIT_BRANCH", "main")
APP_DIR = os.getenv("APP_DIR", "/app")
AUTO_UPDATE_ENABLED = os.getenv("AUTO_UPDATE_ENABLED", "1").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)
try:
    AUTO_UPDATE_MINUTES = max(1, int(os.getenv("AUTO_UPDATE_MINUTES", "30")))
except ValueError:
    AUTO_UPDATE_MINUTES = 30

StatusCallback = Callable[[str], Awaitable[None]]


def _get_owner_id() -> Optional[int]:
    owner_id = os.getenv("BOT_OWNER_ID")
    if not owner_id:
        return None
    try:
        return int(owner_id)
    except ValueError:
        return None


def _run_command(args: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=APP_DIR,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )


async def _run_command_async(args: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    return await asyncio.to_thread(_run_command, args, timeout)


async def _log_status(text: str) -> None:
    print(f"[auto-update] {text.replace(chr(10), ' | ')}")


async def _git_short(ref: str = "HEAD") -> str:
    result = await _run_command_async(["git", "rev-parse", "--short", ref], 10)
    return (result.stdout or "").strip() or "unknown"


async def _git_full(ref: str = "HEAD") -> str:
    result = await _run_command_async(["git", "rev-parse", ref], 10)
    return (result.stdout or "").strip()


async def _apply_repo_update(set_status: StatusCallback) -> tuple[bool, bool, str]:
    """
    Fetch, install the incoming deps, then hard-reset to origin/branch.

    Returns (success, should_restart, message).
    Caller restarts the process when should_restart is True.
    """
    before_hash = await _git_short("HEAD")

    await set_status(f"Updating from GitHub…\n- Fetching `origin/{GIT_BRANCH}`")
    fetch_result = await _run_command_async(
        ["git", "fetch", "origin", GIT_BRANCH],
        timeout=120,
    )
    if fetch_result.returncode != 0:
        error_output = (fetch_result.stderr or fetch_result.stdout or "Unknown error").strip()
        return False, False, f"Update failed during fetch:\n```\n{error_output[:1500]}\n```"

    remote_ref = f"origin/{GIT_BRANCH}"
    local_full = await _git_full("HEAD")
    remote_full = await _git_full(remote_ref)
    if local_full and remote_full and local_full == remote_full:
        return True, False, (
            f"Already up to date on `{before_hash}` (`origin/{GIT_BRANCH}`)."
        )

    # Install deps and the model for the *incoming* code before touching the
    # working tree, so a failure leaves the old code + deps fully intact
    await set_status(
        f"Updating from GitHub…\n"
        f"- Fetched `origin/{GIT_BRANCH}`\n"
        f"- Installing dependencies"
    )
    requirements = await _run_command_async(["git", "show", f"{remote_ref}:requirements.txt"], 30)
    if requirements.returncode != 0:
        return False, False, "Update failed: could not read the new requirements.txt."
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as handle:
        handle.write(requirements.stdout)
        requirements_path = handle.name
    try:
        pip_result = await _run_command_async(
            [sys.executable, "-m", "pip", "install", "--no-cache-dir", "-r", requirements_path],
            timeout=300,
        )
    finally:
        os.unlink(requirements_path)
    if pip_result.returncode != 0:
        error_output = (pip_result.stderr or pip_result.stdout or "Unknown error").strip()
        return False, False, (
            "Dependency install failed; code was not changed "
            "(bot was not restarted):\n"
            f"```\n{error_output[:1500]}\n```"
        )

    await set_status(
        f"Updating from GitHub…\n"
        f"- Dependencies installed\n"
        f"- Resetting working tree (was `{before_hash}`)"
    )

    reset_result = await _run_command_async(
        ["git", "reset", "--hard", remote_ref],
        timeout=60,
    )
    if reset_result.returncode != 0:
        error_output = (reset_result.stderr or reset_result.stdout or "Unknown error").strip()
        return False, False, f"Update failed during reset:\n```\n{error_output[:1500]}\n```"

    clean_result = await _run_command_async(
        [
            "git",
            "clean",
            "-fd",
            "-e",
            ".env",
            "-e",
            ".env.*",
            "-e",
            "emoji_map.json",
            "-e",
            "repo_watch_state.json",
            "-e",
            "wr_watch_state.json",
            "-e",
            "random_image_state.json",
            "-e",
            "llm_models",
            "-e",
            "llm_runtime",
        ],
        timeout=60,
    )
    if clean_result.returncode != 0:
        error_output = (clean_result.stderr or clean_result.stdout or "Unknown error").strip()
        return False, False, f"Update failed during clean:\n```\n{error_output[:1500]}\n```"

    after_hash = await _git_short("HEAD")
    reset_line = (reset_result.stdout or "").strip()
    message = (
        f"Update complete.\n"
        f"- `{before_hash}` → `{after_hash}`\n"
        f"- {reset_line or 'Working tree matches origin/' + GIT_BRANCH}\n"
        f"- Dependencies installed\n\n"
        f"Restarting bot now — I will be back in a few seconds."
    )
    return True, True, message


class Admin(commands.Cog):
    """Owner-only administration commands."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._update_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        try:
            from chat.host_specs import detect_host_specs, format_host_summary

            print(f"[llm] {format_host_summary(detect_host_specs())}", flush=True)
        except Exception as error:
            print(f"[llm] host spec detection failed: {error}", flush=True)
        if AUTO_UPDATE_ENABLED:
            if not self.auto_update_task.is_running():
                self.auto_update_task.start()
            print(
                f"[auto-update] Enabled — checking origin/{GIT_BRANCH} "
                f"every {AUTO_UPDATE_MINUTES} minutes"
            )
        else:
            print("[auto-update] Disabled (AUTO_UPDATE_ENABLED=0)")

    async def cog_unload(self) -> None:
        if self.auto_update_task.is_running():
            self.auto_update_task.cancel()

    def _is_owner(self, user_id: int) -> bool:
        owner_id = _get_owner_id()
        return owner_id is not None and user_id == owner_id

    async def _restart_after_update(self) -> None:
        await asyncio.sleep(2)
        await self.bot.close()
        sys.exit(RESTART_EXIT_CODE)

    @tasks.loop(minutes=AUTO_UPDATE_MINUTES)
    async def auto_update_task(self) -> None:
        if self._update_lock.locked():
            print("[auto-update] Skipped — an update is already in progress")
            return

        async with self._update_lock:
            try:
                print(f"[auto-update] Checking origin/{GIT_BRANCH}…")
                fetch_result = await _run_command_async(
                    ["git", "fetch", "origin", GIT_BRANCH],
                    timeout=120,
                )
                if fetch_result.returncode != 0:
                    error_output = (
                        fetch_result.stderr or fetch_result.stdout or "Unknown error"
                    ).strip()
                    print(f"[auto-update] Fetch failed: {error_output[:500]}")
                    return

                local_full = await _git_full("HEAD")
                remote_full = await _git_full(f"origin/{GIT_BRANCH}")
                if not local_full or not remote_full:
                    print("[auto-update] Could not resolve local/remote HEAD")
                    return
                if local_full == remote_full:
                    print(
                        f"[auto-update] Up to date at {await _git_short('HEAD')}"
                    )
                    return

                before = await _git_short("HEAD")
                after = await _git_short(f"origin/{GIT_BRANCH}")
                print(
                    f"[auto-update] New commits on origin/{GIT_BRANCH}: "
                    f"{before} → {after}. Applying update…"
                )

                ok, should_restart, message = await _apply_repo_update(_log_status)
                print(f"[auto-update] {message.replace(chr(10), ' | ')}")
                if ok and should_restart:
                    await self._restart_after_update()
            except subprocess.TimeoutExpired:
                print("[auto-update] Timed out — bot was not restarted")
            except Exception as error:
                print(f"[auto-update] Failed: {error}")

    @auto_update_task.before_loop
    async def before_auto_update_task(self) -> None:
        await self.bot.wait_until_ready()
        # Avoid racing startup command sync / emoji refresh
        await asyncio.sleep(60)

    @app_commands.command(
        name="sync-icons",
        description="Refresh setting icon emoji map from this server (admin only)",
    )
    @app_commands.default_permissions(administrator=True)
    async def sync_icons_command(self, interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message(
                "Run this in the server that has the setting emojis.",
                ephemeral=True,
            )
            return

        is_admin = (
            isinstance(interaction.user, discord.Member)
            and interaction.user.guild_permissions.administrator
        )
        if not (self._is_owner(interaction.user.id) or is_admin):
            await interaction.response.send_message(
                "You need the **Administrator** permission to run this command.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        import data_management as dm

        mapped = dm.refresh_emoji_map_from_guild(interaction.guild)
        expected = sum(
            1
            for family in (dm.APPLE_AMOUNTS, dm.SPEEDS, dm.SIZES, dm.GAMEMODES)
            for meta in family.values()
            if meta.get("id")
        )
        missing = expected - mapped
        await interaction.followup.send(
            f"Refreshed icons from this server.\n"
            f"- Mapped: **{mapped}** / {expected}\n"
            f"- Missing: **{missing}**\n"
            f"(Also runs automatically on bot startup.)",
            ephemeral=True,
        )

    @app_commands.command(
        name="llm-status",
        description="Show host specs and local LLM status (admin only)",
    )
    @app_commands.default_permissions(administrator=True)
    async def llm_status_command(self, interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message(
                "Run this in the server.",
                ephemeral=True,
            )
            return

        is_admin = (
            isinstance(interaction.user, discord.Member)
            and interaction.user.guild_permissions.administrator
        )
        if not (self._is_owner(interaction.user.id) or is_admin):
            await interaction.response.send_message(
                "You need the **Administrator** permission to run this command.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        from chat.llm_status import collect_llm_status

        try:
            text = await asyncio.to_thread(collect_llm_status)
        except Exception as error:
            text = f"Could not read LLM status: {error}"
        await interaction.followup.send(text, ephemeral=True)

    @app_commands.command(
        name="llm-errors",
        description="Show recent local LLM errors (admin only)",
    )
    @app_commands.default_permissions(administrator=True)
    async def llm_errors_command(self, interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message(
                "Run this in the server.",
                ephemeral=True,
            )
            return

        is_admin = (
            isinstance(interaction.user, discord.Member)
            and interaction.user.guild_permissions.administrator
        )
        if not (self._is_owner(interaction.user.id) or is_admin):
            await interaction.response.send_message(
                "You need the **Administrator** permission to run this command.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        from chat.llm_errors import format_llm_errors

        try:
            text = await asyncio.to_thread(format_llm_errors)
        except Exception as error:
            text = f"Could not read LLM errors: {error}"
        if len(text) > 1900:
            text = text[:1897].rstrip() + "..."
        await interaction.followup.send(text, ephemeral=True)

    @app_commands.command(
        name="llm-bench",
        description="Benchmark local LLM reply speed (admin only)",
    )
    @app_commands.default_permissions(administrator=True)
    async def llm_bench_command(self, interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message(
                "Run this in the server.",
                ephemeral=True,
            )
            return

        is_admin = (
            isinstance(interaction.user, discord.Member)
            and interaction.user.guild_permissions.administrator
        )
        if not (self._is_owner(interaction.user.id) or is_admin):
            await interaction.response.send_message(
                "You need the **Administrator** permission to run this command.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        from chat.llm_bench import run_llm_bench

        try:
            text = await asyncio.to_thread(run_llm_bench)
        except Exception as error:
            text = f"Could not run LLM bench: {error}"
        await interaction.followup.send(text, ephemeral=True)

    @app_commands.command(
        name="update",
        description="Pull latest code and restart the bot",
    )
    async def update_command(self, interaction: discord.Interaction):
        if not self._is_owner(interaction.user.id):
            await interaction.response.send_message(
                "You are not authorized to run this command.",
                ephemeral=True,
            )
            return

        if self._update_lock.locked():
            await interaction.response.send_message(
                "An update is already in progress (manual or auto). Try again shortly.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "Updating from GitHub…\n- Fetching `origin/" + GIT_BRANCH + "`",
            ephemeral=True,
        )

        async def set_status(text: str) -> None:
            try:
                await interaction.edit_original_response(content=text)
            except Exception as e:
                print(f"Could not edit update status: {e}")

        async with self._update_lock:
            try:
                ok, should_restart, message = await _apply_repo_update(set_status)
                await set_status(message)
                if ok and should_restart:
                    await self._restart_after_update()
            except subprocess.TimeoutExpired:
                await set_status(
                    "Update timed out. Check container logs — bot was not restarted."
                )
            except Exception as error:
                await set_status(f"Update failed: {error}\nBot was not restarted.")


async def setup(bot: commands.Bot):
    await bot.add_cog(Admin(bot))
