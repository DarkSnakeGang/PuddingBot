"""Per-user opt-out for surprise meme images.

Default is on (today's behavior). Only users who turn images off are stored.
The file lives next to the other runtime state and is kept across self-updates.
"""

from __future__ import annotations

import json
import os
import random
import shutil
from typing import Dict, List, Optional, Set

import discord
from discord import app_commands
from discord.ext import commands

STATE_FILENAME = "random_image_state.json"
STATE_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), STATE_FILENAME)

STATUS_ON = (
    "Random images are **on** for you. "
    "I'll sometimes send a meme when your message hits one. "
    "Use `/random-images` and pick **Off** to stop them."
)
STATUS_OFF = (
    "Random images are **off** for you. "
    "I won't send meme images triggered by your messages. "
    "Use `/random-images` and pick **On** to turn them back on."
)
TURNED_ON = "Random images are **on** again for you."
TURNED_OFF = (
    "Random images are now **off** for you. "
    "I won't send meme images triggered by your messages. "
    "Everything else stays the same. This sticks across restarts."
)
ALREADY_ON = "Random images are already **on** for you."
ALREADY_OFF = "Random images are already **off** for you."
SAVE_FAILED = (
    "I couldn't save that setting. Random images are unchanged. Try again in a moment."
)
INVALID_SETTING = "Pick **On** or **Off**, or leave it empty to check your setting."


def _empty_state() -> Dict[str, List[int]]:
    return {"disabled": []}


def load_state() -> Dict[str, List[int]]:
    """Users who opted out. Missing or unreadable state means nobody opted out."""
    if not os.path.isfile(STATE_PATH):
        return _empty_state()
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception as error:
        _backup_corrupt(error)
        return _empty_state()

    if not isinstance(data, dict):
        _backup_corrupt("state file is not an object")
        return _empty_state()

    raw = data.get("disabled", [])
    if not isinstance(raw, list):
        _backup_corrupt("disabled list is missing")
        return _empty_state()

    disabled: List[int] = []
    for item in raw:
        try:
            disabled.append(int(item))
        except (TypeError, ValueError):
            continue
    return {"disabled": disabled}


def _backup_corrupt(error: object) -> None:
    backup = f"{STATE_PATH}.corrupt"
    print(f"[random-images] Could not read state ({error}); leaving it in place")
    if os.path.exists(backup):
        return
    try:
        shutil.copyfile(STATE_PATH, backup)
        print(f"[random-images] Saved a copy to {backup}")
    except OSError:
        pass


def save_state(state: Dict[str, List[int]]) -> None:
    disabled = sorted({int(user_id) for user_id in state.get("disabled") or []})
    payload = {"disabled": disabled}
    tmp_path = f"{STATE_PATH}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")
    os.replace(tmp_path, STATE_PATH)


def _disabled_ids() -> Set[int]:
    return set(load_state()["disabled"])


def allows_random_images(user_id: int) -> bool:
    """True unless this user stored an opt-out. Unknown ids stay on."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return True
    return uid not in _disabled_ids()


def set_random_images_enabled(user_id: int, enabled: bool) -> bool:
    """Persist on/off for one user. Returns False if the file could not be written."""
    uid = int(user_id)
    disabled = _disabled_ids()
    if enabled:
        disabled.discard(uid)
    else:
        disabled.add(uid)
    try:
        save_state({"disabled": sorted(disabled)})
    except OSError as error:
        print(f"[random-images] Could not write state: {error}")
        return False
    return True


def inhuman_joke_instead_of_board(user_id: int) -> bool:
    """1-in-25 /unheld Inhuman meme. Opted-out users get the real board list."""
    if not allows_random_images(user_id):
        return False
    return random.randint(1, 25) == 1


def apply_random_images_choice(user_id: int, setting: Optional[str]) -> str:
    """Status when setting is empty, otherwise turn images on or off for this user."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return SAVE_FAILED

    if setting is None or setting.strip() == "":
        return STATUS_ON if allows_random_images(uid) else STATUS_OFF

    normalized = setting.strip().lower()
    if normalized not in ("on", "off"):
        return INVALID_SETTING

    want_enabled = normalized == "on"
    if allows_random_images(uid) == want_enabled:
        return ALREADY_ON if want_enabled else ALREADY_OFF
    if not set_random_images_enabled(uid, want_enabled):
        return SAVE_FAILED
    return TURNED_ON if want_enabled else TURNED_OFF


class RandomImages(commands.Cog):
    """Let each person turn surprise meme images off for themselves."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="random-images",
        description="Turn random meme images on or off for yourself",
    )
    @app_commands.describe(
        setting="On or off. Leave empty to see your current setting.",
    )
    @app_commands.choices(
        setting=[
            app_commands.Choice(name="On", value="on"),
            app_commands.Choice(name="Off", value="off"),
        ]
    )
    async def random_images_command(
        self,
        interaction: discord.Interaction,
        setting: Optional[app_commands.Choice[str]] = None,
    ) -> None:
        choice = setting.value if setting is not None else None
        await interaction.response.send_message(
            apply_random_images_choice(interaction.user.id, choice),
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(RandomImages(bot))
