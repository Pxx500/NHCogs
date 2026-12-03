from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from typing import Any, Literal

import aiohttp
import discord
import rapidfuzz
from redbot.core import Config, commands
from redbot.core.data_manager import cog_data_path
from redbot.core.utils import menus
from redbot.core.utils.chat_formatting import pagify

from NHCogs.storage import close_sqlite_async

from ..command_overview import send_group_overview
from ..ranked_donut_chart import render_ranked_donut_chart
from .catalog import (
    DELETED_USER_ID,
    DELETED_USER_NAME,
    MAX_NAME_LENGTH,
    CatalogError,
    CustomCommand,
    CustomCommandCatalog,
    ResponseDraft,
    StaleRevision,
)
from .presentation import build_response_transcript, present_exact_response
from .runtime import CustomCommandRuntime
from .slash import CommandResults
from .workflows import WorkflowDraft, WorkflowManager

log = logging.getLogger("red.NHCogs.CustomCommands")
PREVIEW_LENGTH = 52
COMMANDS_PER_PAGE = 15
EMBED_PAGE_LENGTH = 3_800
FUZZY_MATCH_THRESHOLD = 60
INTERACTIVE_VIEW_TIMEOUT_SECONDS = 30
COMMAND_NOT_FOUND_MESSAGE = "That custom command doesn't exist"
DISCORD_SNOWFLAKE_MIN_DIGITS = 15
UNKNOWN_INTERACTION_CODE = 10062
LEGACY_CONFIG_IDENTIFIER = 414589031223512


def _pretty_json(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _redact_legacy_commands(commands_map: Any, user_id: int) -> int:
    if not isinstance(commands_map, dict):
        return 0
    changed = 0
    for record in commands_map.values():
        if not isinstance(record, dict):
            continue
        author = record.get("author")
        if isinstance(author, dict) and author.get("id") == user_id:
            author["id"] = DELETED_USER_ID
            author["name"] = DELETED_USER_NAME
            changed += 1
        editors = record.get("editors")
        if isinstance(editors, list) and user_id in editors:
            redacted = [DELETED_USER_ID if item == user_id else item for item in editors]
            record["editors"] = list(dict.fromkeys(redacted))
            changed += 1
    return changed


def _redact_report_target(report: Any, user_id: int) -> int:
    if not isinstance(report, dict) or not isinstance(report.get("target"), list):
        return 0
    changed = 0
    for command in report["target"]:
        if not isinstance(command, dict):
            continue
        author = command.get("author")
        if isinstance(author, dict) and author.get("id") == user_id:
            author["id"] = DELETED_USER_ID
            author["name"] = DELETED_USER_NAME
            changed += 1
        editors = command.get("editors")
        if not isinstance(editors, list):
            continue
        retained = []
        redacted_editor = None
        for editor in editors:
            if not isinstance(editor, dict) or editor.get("user_id") != user_id:
                retained.append(editor)
                continue
            redacted_editor = dict(editor)
            redacted_editor["user_id"] = DELETED_USER_ID
            redacted_editor["display_name"] = DELETED_USER_NAME
            changed += 1
        if redacted_editor is not None and not any(
            isinstance(editor, dict) and editor.get("user_id") == DELETED_USER_ID
            for editor in retained
        ):
            retained.append(redacted_editor)
        command["editors"] = retained
    if changed:
        report["privacy_redacted"] = True
    return changed


async def _redact_legacy_config(config: Any, user_id: int) -> int:
    guilds = await config.all_guilds()
    changed = 0
    for raw_guild_id, guild_data in guilds.items():
        if not isinstance(guild_data, Mapping):
            continue
        commands_map = deepcopy(guild_data.get("commands", {}))
        guild_changes = _redact_legacy_commands(commands_map, user_id)
        if not guild_changes:
            continue
        await config.guild_from_id(int(raw_guild_id)).commands.set(commands_map)
        changed += guild_changes
    return changed


def _redact_migration_artifacts(migration_root: Path, user_id: int) -> int:
    if not migration_root.exists():
        return 0
    changed = 0
    for backup_path in migration_root.glob("*/legacy-backup.json"):
        backup = json.loads(backup_path.read_text(encoding="utf-8"))
        backup_changes = 0
        if isinstance(backup, dict):
            for guild_data in backup.values():
                if isinstance(guild_data, dict):
                    backup_changes += _redact_legacy_commands(
                        guild_data.get("commands", {}),
                        user_id,
                    )
        if backup_changes:
            backup_path.write_bytes(_pretty_json(backup))
            changed += backup_changes
    for report_path in migration_root.glob("*/migration-report.json"):
        report = json.loads(report_path.read_text(encoding="utf-8"))
        report_changes = _redact_report_target(report, user_id)
        if report_changes:
            report_path.write_bytes(_pretty_json(report))
            changed += report_changes
    return changed


def _is_unknown_interaction(error: BaseException) -> bool:
    return (
        isinstance(error, discord.NotFound)
        and getattr(error, "code", None) == UNKNOWN_INTERACTION_CODE
    )


def _newer_turn_pending(view, turn: int) -> bool:
    return any(pending > turn for pending in view._inflight_turns)


async def _turn_pager_page(view, interaction: discord.Interaction, *, page: int) -> None:
    view._next_turn += 1
    turn = view._next_turn
    view._inflight_turns.add(turn)
    view._page = page
    view._update_navigation_buttons()
    try:
        await interaction.response.edit_message(
            embed=view._pages[page],
            view=view,
        )
    except Exception as error:
        view._inflight_turns.discard(turn)
        if not _newer_turn_pending(view, turn):
            view._page = view._accepted_page
            view._update_navigation_buttons()
        if not _is_unknown_interaction(error):
            raise
        return
    view._inflight_turns.discard(turn)
    if turn > view._accepted_turn:
        view._accepted_turn = turn
        view._accepted_page = page
    if not _newer_turn_pending(view, turn):
        view._page = view._accepted_page
        view._update_navigation_buttons()


class CommandListView(discord.ui.View):
    def __init__(
        self,
        cog: CustomCommands,
        *,
        requester_id: int,
        pages: tuple[discord.Embed, ...],
    ):
        super().__init__(timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)
        self._cog = cog
        self._requester_id = requester_id
        self._pages = pages
        self._page = 0
        self._accepted_page = 0
        self._accepted_turn = 0
        self._inflight_turns: set[int] = set()
        self._next_turn = 0
        self.message: discord.Message | None = None
        self._previous_button = discord.ui.Button(
            label="Previous",
            style=discord.ButtonStyle.secondary,
        )
        self._close_button = discord.ui.Button(
            label="X",
            style=discord.ButtonStyle.danger,
        )
        self._next_button = discord.ui.Button(
            label="Next",
            style=discord.ButtonStyle.secondary,
        )
        self._previous_button.callback = self._previous
        self._close_button.callback = self._close
        self._next_button.callback = self._next
        self.add_item(self._previous_button)
        self.add_item(self._close_button)
        self.add_item(self._next_button)
        self._update_navigation_buttons()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self._requester_id:
            return True
        await interaction.response.send_message(
            "Only the person who ran this command can use these controls",
            ephemeral=True,
        )
        return False

    async def _previous(self, interaction: discord.Interaction) -> None:
        await _turn_pager_page(self, interaction, page=self._page - 1)

    async def _close(self, interaction: discord.Interaction) -> None:
        try:
            await interaction.response.defer()
        except discord.NotFound as error:
            if _is_unknown_interaction(error):
                return
            raise
        if self.message is not None:
            await self.message.delete()
        self.stop()

    async def _next(self, interaction: discord.Interaction) -> None:
        await _turn_pager_page(self, interaction, page=self._page + 1)

    def _update_navigation_buttons(self) -> None:
        self._previous_button.disabled = self._page == 0
        self._next_button.disabled = self._page == len(self._pages) - 1

    async def on_timeout(self) -> None:
        if self.message is not None:
            try:
                await self.message.edit(view=None)
            except Exception as error:
                await self._cog._report_view_timeout_error(
                    self.message,
                    action="expire custom command list",
                    error=error,
                )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        _item: discord.ui.Item[CommandListView],
    ) -> None:
        if _is_unknown_interaction(error):
            return
        if interaction.guild is not None:
            await self._cog.support.report_operational_error(
                guild_id=interaction.guild.id,
                source="CustomCommands",
                action="browse custom command list",
                error=error,
                channel_id=getattr(interaction.channel, "id", None),
                message_id=getattr(self.message, "id", None),
            )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    "Could not update the command list. The error was reported",
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    "Could not update the command list. The error was reported",
                    ephemeral=True,
                )
        except Exception:
            log.exception("Failed to send CustomCommands list error feedback")


class RawResponseView(discord.ui.View):
    def __init__(
        self,
        cog: CustomCommands,
        *,
        requester_id: int,
        pages: tuple[discord.Embed, ...],
    ):
        super().__init__(timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)
        self._cog = cog
        self._requester_id = requester_id
        self._pages = pages
        self._page = 0
        self._accepted_page = 0
        self._accepted_turn = 0
        self._inflight_turns: set[int] = set()
        self._next_turn = 0
        self.message: discord.Message | None = None
        self._previous_button = discord.ui.Button(
            label="Previous",
            style=discord.ButtonStyle.secondary,
        )
        self._next_button = discord.ui.Button(
            label="Next",
            style=discord.ButtonStyle.secondary,
        )
        self._previous_button.callback = self._previous
        self._next_button.callback = self._next
        self.add_item(self._previous_button)
        self.add_item(self._next_button)
        self._update_navigation_buttons()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self._requester_id:
            return True
        await interaction.response.send_message(
            "Only the person who ran this command can use these controls",
            ephemeral=True,
        )
        return False

    async def _previous(self, interaction: discord.Interaction) -> None:
        await _turn_pager_page(self, interaction, page=self._page - 1)

    async def _next(self, interaction: discord.Interaction) -> None:
        await _turn_pager_page(self, interaction, page=self._page + 1)

    def _update_navigation_buttons(self) -> None:
        self._previous_button.disabled = self._page == 0
        self._next_button.disabled = self._page == len(self._pages) - 1

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception as error:
                await self._cog._report_view_timeout_error(
                    self.message,
                    action="expire raw custom command response browser",
                    error=error,
                )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        _item: discord.ui.Item[RawResponseView],
    ) -> None:
        if _is_unknown_interaction(error):
            return
        if interaction.guild is not None:
            await self._cog.support.report_operational_error(
                guild_id=interaction.guild.id,
                source="CustomCommands",
                action="browse raw custom command responses",
                error=error,
                channel_id=getattr(interaction.channel, "id", None),
                message_id=getattr(self.message, "id", None),
            )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    "Could not change the page. The error was reported",
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    "Could not change the page. The error was reported",
                    ephemeral=True,
                )
        except Exception:
            log.exception("Failed to send CustomCommands pagination error feedback")


class DeleteConfirmationView(discord.ui.View):
    def __init__(
        self,
        cog: CustomCommands,
        *,
        command: CustomCommand,
        opener_id: int,
    ):
        super().__init__(timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)
        self._cog = cog
        self._command = command
        self._opener_id = opener_id
        self.message: discord.Message | None = None
        confirm = discord.ui.Button(label="Delete", style=discord.ButtonStyle.danger)
        cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
        confirm.callback = self._confirm
        cancel.callback = self._cancel
        self.add_item(confirm)
        self.add_item(cancel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self._opener_id:
            return True
        await interaction.response.send_message(
            "Only the moderator who opened this prompt can use it",
            ephemeral=True,
        )
        return False

    async def _confirm(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        try:
            await self._cog.catalog.delete(
                guild_id=self._command.guild_id,
                name=self._command.name,
                expected_revision=self._command.revision,
            )
        except StaleRevision:
            await interaction.followup.send(
                "This command changed after the prompt opened, start again",
                ephemeral=True,
            )
            return
        await self._cog._log_moderation_action(
            interaction.guild,
            f"{interaction.user} deleted custom command `{self._command.name}`",
        )
        await self._finish("Deleted")

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self._finish("Cancelled")

    async def _finish(self, status: str) -> None:
        if self.message is not None:
            embed = discord.Embed(
                title=status,
                description=f"`{self._command.name}`",
            )
            await self.message.edit(embed=embed, view=None)
        self.stop()

    async def on_timeout(self) -> None:
        try:
            await self._finish("Timed out")
        except Exception as error:
            if self.message is not None:
                await self._cog._report_view_timeout_error(
                    self.message,
                    action="expire custom command delete prompt",
                    error=error,
                )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        _item: discord.ui.Item[DeleteConfirmationView],
    ) -> None:
        message = "Delete failed"
        if interaction.guild is not None:
            failure = await self._cog.support.report_operational_error(
                guild_id=interaction.guild.id,
                source="CustomCommands",
                action="delete custom command",
                error=error,
                channel_id=getattr(interaction.channel, "id", None),
                message_id=getattr(interaction.message, "id", None),
            )
            if failure is not None:
                message = "Delete failed and the error was logged"
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except Exception:
            log.exception("Failed to send CustomCommands delete error feedback")


class CustomCommands(commands.Cog):
    """Create and run server-owned text commands."""

    def __init__(
        self,
        bot,
        support,
        *,
        catalog: CustomCommandCatalog | None = None,
    ):
        super().__init__()
        self.bot = bot
        self.support = support
        self._data_root = cog_data_path(raw_name="CustomCommands")
        self.catalog = catalog or CustomCommandCatalog(
            self._data_root / "custom_commands.sqlite"
        )
        self._legacy_config = Config.get_conf(
            None,
            identifier=LEGACY_CONFIG_IDENTIFIER,
            cog_name="CustomCommands",
        )
        self.runtime = CustomCommandRuntime(
            bot,
            self.catalog,
            support.operational_errors,
            logger=log,
        )
        self.workflows = WorkflowManager(self.catalog, support, logger=log)

    async def cog_load(self) -> None:
        self.catalog.open()
        await self.catalog.initialize()

    async def cog_unload(self) -> None:
        try:
            await self.workflows.close_all()
        finally:
            await close_sqlite_async(self.catalog.close)

    async def cc_available(self, interaction) -> bool:
        if (interaction.guild is not None and isinstance(interaction.user, discord.Member)
                and interaction.channel is not None and not isinstance(interaction.channel, discord.PartialMessageable)
                and self.bot.get_cog(self.qualified_name) is self
                and not await self.bot.cog_disabled_in_guild(self, interaction.guild)):
            return True
        if interaction.type != discord.InteractionType.autocomplete:
            send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
            await send("Custom commands are unavailable here", ephemeral=True)
        return False

    async def cc_names(self, interaction, query):
        return await self.catalog.matching_names(
            interaction.guild_id, query,
            **self.runtime.access_facts(interaction.guild, interaction.user, interaction.channel),
        )

    async def cc_entries(self, interaction, query, *, catalog):
        return await self.catalog.browse(
            interaction.guild_id, query, search_text=catalog,
            **self.runtime.access_facts(interaction.guild, interaction.user, interaction.channel),
        )

    @discord.app_commands.command(name="cc", description="Run a custom command, search by name, or type list to browse")
    @discord.app_commands.guild_only()
    @discord.app_commands.describe(name="Enter all or part of the command name, followed by any arguments",
                                   ping="Member to mention in the public response")
    async def slash_cc(self, interaction: discord.Interaction, name: str, ping: discord.Member | None = None):
        try:
            if not await self.cc_available(interaction):
                return
            words = name.strip().split(maxsplit=1)
            query = words[0].casefold() if words else ""
            arguments = words[1] if len(words) > 1 else ""
            if not query or len(query) > MAX_NAME_LENGTH:
                await interaction.response.send_message("No matching custom commands", ephemeral=True)
                return
            if query == "list":
                if arguments:
                    await interaction.response.send_message("Use list on its own to browse custom commands", ephemeral=True)
                    return
                query = ""
            else:
                command = await self.cc_lookup(interaction, query)
                if command is not None:
                    await interaction.response.defer()
                    try:
                        delivered = await self.run_cc(interaction, interaction, command, arguments, ping)
                    except Exception as error:
                        await self.cc_error(interaction, error, public_defer=True)
                        return
                    if not delivered:
                        await self.remove_cc_message(interaction)
                    return
            await interaction.response.defer(ephemeral=True)
            catalog = not query
            entries = await self.cc_entries(interaction, query, catalog=catalog)
            if entries:
                await interaction.edit_original_response(
                    view=CommandResults(self, interaction, query, entries, arguments, catalog=catalog, ping=ping),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await interaction.edit_original_response(content="No matching custom commands")
        except Exception as error:
            await self.cc_error(interaction, error)

    @slash_cc.autocomplete("name")
    async def cc_complete(self, interaction: discord.Interaction, current: str):
        query = current.casefold().lstrip()
        if not await self.cc_available(interaction) or any(char.isspace() for char in query):
            return []
        names = await self.cc_names(interaction, query)
        choices = [discord.app_commands.Choice(name=name, value=name) for name in names[:25]]
        if "list".startswith(query):
            index = 1 if names and query == names[0] else 0
            choices.insert(index, discord.app_commands.Choice(name="list · Browse commands", value="list"))
        return choices[:25]

    async def cc_lookup(self, interaction, name):
        command = await self.catalog.get(interaction.guild_id, name)
        if command and self.runtime.can_use(command, interaction.guild, interaction.user, interaction.channel):
            return command
        return None

    async def run_cc(self, interaction, origin, command, arguments, ping):
        # Component interactions point to the bot's results message. Use the invoking member's context
        ctx = await self.bot.get_context(origin)
        ctx.interaction = interaction
        ctx.message.author = interaction.user
        ctx.invoked_with = command.name
        ctx.view = type(ctx.view)(arguments)
        ctx.message.content = f"/cc {command.name} {arguments}".rstrip()
        return await self.runtime.execute(ctx, command, ping=ping)

    async def remove_cc_message(self, interaction):
        for attempt in range(2):
            try:
                await interaction.delete_original_response()
                return
            except discord.NotFound:
                return
            except (discord.HTTPException, aiohttp.ClientConnectionError, OSError) as error:
                if attempt == 0 and (
                    not isinstance(error, discord.HTTPException) or error.status >= HTTPStatus.INTERNAL_SERVER_ERROR
                ):
                    await asyncio.sleep(1)
                    continue
                await self.support.report_operational_error(
                    guild_id=interaction.guild_id, source="CustomCommands", action="remove private command message",
                    error=error, channel_id=interaction.channel_id,
                )
                return

    async def cc_error(self, interaction, error, *, public_defer=False):
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("Couldn't run this custom command", ephemeral=True)
            elif public_defer:
                try:
                    await self.runtime.send_private_feedback(interaction, "Couldn't run this custom command")
                finally:
                    await self.remove_cc_message(interaction)
            elif interaction.type == discord.InteractionType.application_command:
                await interaction.edit_original_response(content="Couldn't run this custom command")
            else:
                await interaction.followup.send("Couldn't run this custom command", ephemeral=True)
        except discord.HTTPException:
            log.debug("Unable to deliver slash command error feedback", exc_info=True)
        finally:
            if interaction.guild_id is None:
                log.error("Custom command interaction failed outside a guild", exc_info=error)
            else:
                await self.support.report_operational_error(
                    guild_id=interaction.guild_id, source="CustomCommands", action="use slash command",
                    error=error, channel_id=interaction.channel_id,
                )

    async def red_delete_data_for_user(
        self,
        *,
        requester: Literal["discord_deleted_user", "owner", "user", "user_strict"],
        user_id: int,
    ) -> None:
        await self.catalog.redact_user(
            user_id,
            redact_access=requester == "discord_deleted_user",
        )
        legacy_config = getattr(self, "_legacy_config", None)
        if legacy_config is not None and callable(getattr(legacy_config, "all_guilds", None)):
            await _redact_legacy_config(legacy_config, user_id)
        data_root = getattr(self, "_data_root", None)
        if data_root is not None:
            await asyncio.to_thread(
                _redact_migration_artifacts,
                data_root / "migration",
                user_id,
            )

    async def cog_command_error(
        self,
        ctx: commands.Context,
        error: commands.CommandError,
    ) -> None:
        await self.support.handle_command_error(ctx, error, source="CustomCommands")

    async def _log_moderation_action(self, guild, content: str) -> None:
        try:
            await self.support.send_moderation_log(guild, content)
        except Exception as error:
            await self.support.report_operational_error(
                guild_id=guild.id,
                source="CustomCommands",
                action="publish custom command moderator log",
                error=error,
            )

    async def _report_view_timeout_error(
        self,
        message: discord.Message,
        *,
        action: str,
        error: Exception,
    ) -> None:
        guild = getattr(message, "guild", None)
        if guild is None:
            log.error(
                "CustomCommands view timeout failed outside a guild",
                exc_info=(type(error), error, error.__traceback__),
            )
            return
        await self.support.report_operational_error(
            guild_id=guild.id,
            source="CustomCommands",
            action=action,
            error=error,
            channel_id=getattr(getattr(message, "channel", None), "id", None),
            message_id=getattr(message, "id", None),
        )

    @commands.group(name="customcom", aliases=["cc"], invoke_without_command=True)
    @commands.guild_only()
    async def customcom(self, ctx: commands.Context) -> None:
        """Create weighted text commands and inspect existing commands"""
        await send_group_overview(
            ctx, title="Custom Commands"
        )

    @commands.command(name="commands")
    @commands.guild_only()
    async def public_commands(self, ctx: commands.Context) -> None:
        """List all available custom commands"""
        await self._show_all_commands(ctx)

    @commands.command(
        name="comchart",
        usage="<days> | <channel_or_thread> <days> | server <days>",
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    async def comchart(
        self,
        ctx: commands.Context,
        target_or_days: str | None = None,
        days: int | None = None,
    ) -> None:
        """Chart successful custom command uses for a channel or the server

        Days include today and the preceding UTC calendar days. The default target
        is this channel. Channels accept mentions or IDs. Server reports require
        a private moderator channel. Shows the top 10 commands plus Other.
        """
        if target_or_days is None:
            await ctx.send_help(ctx.command)
            return
        target, days = self._resolve_comchart_request(ctx, target_or_days, days)
        await self._check_comchart_access(ctx, target)
        today = datetime.now(timezone.utc).date()
        rows = await self.catalog.usage_counts(
            ctx.guild.id,
            channel_id=target.id if target is not None else None,
            start_day=today - timedelta(days=days - 1),
            end_day=today + timedelta(days=1),
        )
        if not rows:
            await ctx.send(
                "No recorded custom command uses in this period",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        chart = await asyncio.to_thread(
            render_ranked_donut_chart,
            rows[:10],
            other_count=sum(count for _, count in rows[10:]),
            title=f"Custom commands | {days} days",
            context_label=ctx.guild.name if target is None else f"#{target.name}",
            center_unit="uses",
            donut_title="Command usage",
            filename="comchart.png",
        )
        await ctx.send(file=chart, allowed_mentions=discord.AllowedMentions.none())

    @staticmethod
    def _resolve_comchart_request(ctx, target_or_days: str, days: int | None):
        token = target_or_days.strip()
        target = ctx.channel
        if token.casefold() == "server":
            target = None
        elif token.startswith("<#") or (
            token.isdecimal() and len(token) >= DISCORD_SNOWFLAKE_MIN_DIGITS
        ):
            raw_id = token[2:-1] if token.startswith("<#") and token.endswith(">") else token
            target = ctx.guild.get_channel_or_thread(int(raw_id)) if raw_id.isdecimal() else None
            if target is None or not hasattr(target, "send"):
                raise commands.UserFeedbackCheckFailure(
                    "Choose a text channel or thread in this server"
                )
        else:
            if days is not None or not token.isdecimal():
                raise commands.UserFeedbackCheckFailure(
                    "Use a number of days, or a channel or server followed by days"
                )
            days = int(token)
        today = datetime.now(timezone.utc).date()
        if days is None or not 1 <= days <= today.toordinal():
            raise commands.UserFeedbackCheckFailure(
                "Provide a positive number of days within the calendar range"
            )
        return target, days

    @staticmethod
    async def _check_comchart_access(ctx, target) -> None:
        output_public = ctx.channel.permissions_for(ctx.guild.default_role).view_channel
        if target is None:
            if output_public:
                raise commands.UserFeedbackCheckFailure("Run server reports in a private moderator channel")
            return
        permissions = target.permissions_for(ctx.author)
        if not permissions.view_channel:
            raise commands.UserFeedbackCheckFailure("You can't view that channel")
        private_thread = isinstance(target, discord.Thread) and target.is_private()
        if output_public and (
            private_thread or not target.permissions_for(ctx.guild.default_role).view_channel
        ):
            raise commands.UserFeedbackCheckFailure(
                "Run private-channel reports in a private moderator channel"
            )
        if private_thread and not permissions.manage_threads:
            try:
                await target.fetch_member(ctx.author.id)
            except discord.NotFound as error:
                raise commands.UserFeedbackCheckFailure("You can't view that thread") from error

    @customcom.command(name="raw")
    async def cc_raw(self, ctx: commands.Context, command: str) -> None:
        """Show exact stored responses without triggering mentions"""
        stored = await self.catalog.get(ctx.guild.id, command)
        if stored is None or not CustomCommandRuntime.can_use(
            stored, ctx.guild, ctx.author, ctx.channel,
        ):
            await ctx.send(COMMAND_NOT_FOUND_MESSAGE)
            return
        presentations = tuple(
            present_exact_response(response.content) for response in stored.responses
        )
        if any(item.attachment is not None for item in presentations):
            transcript = build_response_transcript(
                tuple(response.content for response in stored.responses)
            )
            await ctx.send(
                file=discord.File(
                    BytesIO(transcript),
                    filename=f"{stored.name}-responses.txt",
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        pages = tuple(
            discord.Embed(
                title=f"Response {index}/{len(stored.responses)}",
                description=presentation.description,
            )
            for index, presentation in enumerate(presentations, start=1)
        )
        view = RawResponseView(
            self,
            requester_id=ctx.author.id,
            pages=pages,
        )
        view.message = await ctx.send(
            embed=pages[0],
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @customcom.command(name="search")
    async def cc_search(self, ctx: commands.Context, *, query: str) -> None:
        """Search custom command names with fuzzy matching"""
        stored = self._listed_commands(ctx, await self.catalog.list_commands(ctx.guild.id))
        by_name = {command.name: command for command in stored}
        matches = rapidfuzz.process.extract(
            query,
            tuple(by_name),
            processor=rapidfuzz.utils.default_process,
        )
        accepted = [
            by_name[name]
            for name, score, _index in matches
            if score > FUZZY_MATCH_THRESHOLD
        ]
        if not accepted:
            await ctx.send("No close matches were found")
            return
        await self._send_command_list(ctx, accepted, title="Search results")

    @customcom.command(name="list")
    async def cc_list(self, ctx: commands.Context) -> None:
        """List all available custom commands"""
        await self._show_all_commands(ctx)

    async def _show_all_commands(self, ctx: commands.Context) -> None:
        stored = await self.catalog.list_commands(ctx.guild.id)
        if not stored:
            await ctx.send(
                f"There are no custom commands. Use "
                f"`{ctx.clean_prefix}customcom create <name>` to add one"
            )
            return
        visible = self._listed_commands(ctx, stored)
        if not visible:
            await ctx.send("No custom commands are available here")
            return
        await self._send_command_list(ctx, visible, title="Custom Command List")

    @staticmethod
    def _listed_commands(ctx, stored):
        return tuple(
            command for command in stored
            if CustomCommandRuntime.can_use(
                command, ctx.guild, ctx.author, ctx.channel,
            )
        )

    async def _send_command_list(
        self,
        ctx: commands.Context,
        stored: list[CustomCommand] | tuple[CustomCommand, ...],
        *,
        title: str,
    ) -> None:
        lines = []
        for command in stored:
            if command.access.hide_preview:
                preview = "[redacted]"
            else:
                preview = " ".join(command.responses[0].content.split())
                if len(preview) > PREVIEW_LENGTH:
                    preview = preview[: PREVIEW_LENGTH - 3] + "..."
                preview = discord.utils.escape_markdown(preview)
            name = discord.utils.escape_markdown(f"/cc {command.name}")
            line = f"**{name}**"
            if preview:
                line = f"{line} - {preview}"
            lines.append(line)
        page_lines: list[tuple[str, ...]] = []
        current_page: list[str] = []
        current_length = 0
        for line in lines:
            added_length = len(line) + (1 if current_page else 0)
            if current_page and (
                len(current_page) == COMMANDS_PER_PAGE
                or current_length + added_length > EMBED_PAGE_LENGTH
            ):
                page_lines.append(tuple(current_page))
                current_page = []
                current_length = 0
                added_length = len(line)
            current_page.append(line)
            current_length += added_length
        if current_page:
            page_lines.append(tuple(current_page))
        embeds = []
        for index, page in enumerate(page_lines, start=1):
            embed = discord.Embed(title=title, description="\n".join(page))
            embed.set_footer(text=f"Page {index}/{len(page_lines)}")
            embeds.append(embed)
        pages = tuple(embeds)
        view = CommandListView(
            self,
            requester_id=ctx.author.id,
            pages=pages,
        )
        view.message = await ctx.send(
            embed=pages[0],
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @customcom.command(name="show")
    async def cc_show(self, ctx: commands.Context, command_name: str) -> None:
        """Show responses, weights, cooldowns, and metadata"""
        command = await self.catalog.get(ctx.guild.id, command_name)
        if command is None or not CustomCommandRuntime.can_use(
            command, ctx.guild, ctx.author, ctx.channel,
        ):
            await ctx.send(COMMAND_NOT_FOUND_MESSAGE)
            return
        member = ctx.guild.get_member(command.author_id)
        author = str(member) if member is not None else command.author_name
        total_weight = sum(response.weight for response in command.responses)
        response_lines = []
        for index, response in enumerate(command.responses, start=1):
            probability = response.weight / total_weight
            response_lines.append(
                f"{index}. weight {response.weight} ({probability:.1%})\n{response.content}"
            )
        header = (
            f"Author: {author}\n"
            f"Created: {discord.utils.format_dt(command.created_at)}\n"
            f"Edited: {self._edited_time_label(command)}\n"
            f"Revision: {command.revision}\n"
            f"Cooldowns: {self._cooldown_label(command)}\n\n"
        )
        pages = tuple(
            pagify(
                header + "\n\n".join(response_lines),
                page_length=EMBED_PAGE_LENGTH,
            )
        )
        embeds = [
            discord.Embed(
                title=f"Custom command: {command.name}",
                description=page,
            )
            for page in pages
        ]
        await menus.menu(ctx, embeds)

    @staticmethod
    def _cooldown_label(command: CustomCommand) -> str:
        return (
            ", ".join(
                f"{scope}: {seconds}s"
                for scope, seconds in sorted(command.cooldowns.items())
            )
            or "none"
        )

    @staticmethod
    def _edited_time_label(command: CustomCommand) -> str:
        if command.edited_at is None:
            return "never"
        return discord.utils.format_dt(command.edited_at)

    @customcom.group(
        name="create",
        aliases=["add"],
        invoke_without_command=True,
        usage="[name] [text]",
    )
    @commands.has_permissions(manage_messages=True)
    async def cc_create(
        self,
        ctx: commands.Context,
        command: str | None = None,
        *,
        text: str | None = None,
    ) -> None:
        """List simple and random creation, or pass a name to open a simple command"""
        if command is None:
            await send_group_overview(ctx, title="Create a custom command")
            return
        await self._open_create_workflow(ctx, command, text)

    @cc_create.command(name="simple", usage="<name> [text]")
    @commands.has_permissions(manage_messages=True)
    async def cc_create_simple(
        self,
        ctx: commands.Context,
        command: str,
        *,
        text: str | None = None,
    ) -> None:
        """Open a creation thread, optionally seeded with one response"""
        await self._open_create_workflow(ctx, command, text)

    @cc_create.command(name="random", usage="<name>")
    @commands.has_permissions(manage_messages=True)
    async def cc_create_random(
        self,
        ctx: commands.Context,
        command: str,
    ) -> None:
        """Open a creation thread for multiple weighted responses"""
        await self._open_create_workflow(ctx, command, None)

    async def _open_create_workflow(
        self,
        ctx: commands.Context,
        command: str,
        text: str | None,
    ) -> None:
        try:
            normalized = self.catalog.normalize_name(command)
        except CatalogError as error:
            raise commands.UserFeedbackCheckFailure(str(error)) from error
        if normalized in (*self.bot.all_commands, *commands.RESERVED_COMMAND_NAMES):
            await ctx.send("A bot command already uses that name")
            return
        if await self.catalog.get(ctx.guild.id, normalized) is not None:
            await ctx.send(
                f"This command already exists. Use "
                f"`{ctx.clean_prefix}customcom edit {normalized}`"
            )
            return
        draft = WorkflowDraft(name=normalized)
        if text is not None:
            draft.responses.append(ResponseDraft(text))
        await self.workflows.open(ctx, draft)

    @customcom.command(name="edit")
    @commands.has_permissions(manage_messages=True)
    async def cc_edit(
        self,
        ctx: commands.Context,
        command: str,
        *,
        text: str | None = None,
    ) -> None:
        """Open a thread to edit an existing custom command"""
        stored = await self.catalog.get(ctx.guild.id, command)
        if stored is None:
            await ctx.send(COMMAND_NOT_FOUND_MESSAGE)
            return
        draft = WorkflowDraft.from_command(stored)
        if text is not None:
            response_id = stored.responses[0].response_id if stored.responses else None
            draft.responses = [ResponseDraft(text, response_id=response_id)]
        await self.workflows.open(ctx, draft)

    @customcom.command(name="cooldown")
    @commands.has_permissions(manage_messages=True)
    async def cc_cooldown(
        self,
        ctx: commands.Context,
        command: str,
        cooldown: int | None = None,
        *,
        per: str = "member",
    ) -> None:
        """Show, set, or remove a member, channel, or guild cooldown"""
        stored = await self.catalog.get(ctx.guild.id, command)
        if stored is None:
            await ctx.send(COMMAND_NOT_FOUND_MESSAGE)
            return
        if cooldown is None:
            await ctx.send(f"Cooldowns: {self._cooldown_label(stored)}")
            return
        normalized_scope = per.casefold()
        scope = {"server": "guild", "user": "member"}.get(
            normalized_scope,
            normalized_scope,
        )
        if scope not in {"member", "channel", "guild"}:
            await ctx.send("Cooldown scope must be member, channel, or guild")
            return
        cooldowns = dict(stored.cooldowns)
        if cooldown <= 0:
            cooldowns.pop(scope, None)
        else:
            cooldowns[scope] = cooldown
        try:
            updated = await self.catalog.edit(
                guild_id=ctx.guild.id,
                name=stored.name,
                expected_revision=stored.revision,
                editor_id=ctx.author.id,
                editor_name=str(ctx.author),
                cooldowns=cooldowns,
            )
        except StaleRevision as error:
            raise commands.UserFeedbackCheckFailure(
                "This command changed while you were editing the cooldown, try again"
            ) from error
        await self._log_moderation_action(
            ctx.guild,
            f"{ctx.author} updated cooldowns for custom command `{updated.name}`",
        )

    @customcom.command(name="delete", aliases=["del", "remove"])
    @commands.has_permissions(manage_messages=True)
    async def cc_delete(self, ctx: commands.Context, command: str) -> None:
        """Review and delete a custom command"""
        stored = await self.catalog.get(ctx.guild.id, command)
        if stored is None:
            await ctx.send(COMMAND_NOT_FOUND_MESSAGE)
            return
        embed = discord.Embed(
            title="Delete custom command?",
            description=(
                f"Command: `{stored.name}`\nResponses: {len(stored.responses)}\n"
                "This cannot be undone"
            ),
        )
        view = DeleteConfirmationView(
            self,
            command=stored,
            opener_id=ctx.author.id,
        )
        view.message = await ctx.send(
            embed=embed,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.Cog.listener()
    async def on_message_without_command(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        try:
            if await self.bot.cog_disabled_in_guild(self, message.guild):
                return
            if await self.workflows.on_message(message):
                return
            await self.runtime.handle_message(message)
        except Exception as error:
            channel = message.channel
            await self.support.report_operational_error(
                guild_id=message.guild.id,
                source="CustomCommands",
                action="process custom command message",
                error=error,
                channel_id=getattr(channel, "id", None),
                thread_id=(
                    getattr(channel, "id", None)
                    if getattr(channel, "parent", None) is not None
                    else None
                ),
                message_id=message.id,
            )
