from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from io import BytesIO
from typing import Literal

import aiohttp
import discord
import rapidfuzz
from redbot.core import commands
from redbot.core.data_manager import cog_data_path
from redbot.core.utils import menus
from redbot.core.utils.chat_formatting import pagify

from NHCogs.approved_guilds import is_approved
from NHCogs.command_reply import (
    INTERACTIVE_VIEW_TIMEOUT_SECONDS,
    send_followup,
    send_interaction_reply,
    send_private_reply,
    send_reply,
)
from NHCogs.discord_admission import DeletionReason, Priority, for_bot
from NHCogs.messages import message as msg
from NHCogs.messages import message_doc
from NHCogs.storage import close_sqlite_async

from ..command_overview import send_group_overview
from ..ranked_donut_chart import render_ranked_donut_chart
from .catalog import (
    DELETED_USER_ID,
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
COOLDOWN_READ_USAGE = msg("custom_commands.usage.cooldown_read")
COOLDOWN_WRITE_USAGE = msg("custom_commands.usage.cooldown_write", name=COOLDOWN_READ_USAGE)
COOLDOWN_READ_HELP = msg("custom_commands.help.cooldown_read")
COOLDOWN_WRITE_HELP = msg("custom_commands.help.cooldown_write")
COMMAND_NOT_FOUND_MESSAGE = msg("custom_commands.cog.not_found")
DISCORD_SNOWFLAKE_MIN_DIGITS = 15
UNKNOWN_INTERACTION_CODE = 10062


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
            label=msg("custom_commands.cog.previous"),
            style=discord.ButtonStyle.secondary,
        )
        self._close_button = discord.ui.Button(
            label=msg("custom_commands.cog.close"),
            style=discord.ButtonStyle.danger,
        )
        self._next_button = discord.ui.Button(
            label=msg("custom_commands.cog.next"),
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
            msg("custom_commands.cog.not_requester"),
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
            await for_bot(self._cog.bot).delete_message(
                Priority.REPLY, self.message, reason=DeletionReason.TEMPORARY,
            )
        self.stop()

    async def _next(self, interaction: discord.Interaction) -> None:
        await _turn_pager_page(self, interaction, page=self._page + 1)

    def _update_navigation_buttons(self) -> None:
        self._previous_button.disabled = self._page == 0
        self._next_button.disabled = self._page == len(self._pages) - 1

    async def on_timeout(self) -> None:
        if self.message is not None:
            try:
                await for_bot(self._cog.bot).run(Priority.REPLY, self.message.edit, view=None)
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
                await send_followup(
                    interaction,
                    msg("custom_commands.cog.list_update_failed"),
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    msg("custom_commands.cog.list_update_failed"),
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
            label=msg("custom_commands.cog.previous"),
            style=discord.ButtonStyle.secondary,
        )
        self._next_button = discord.ui.Button(
            label=msg("custom_commands.cog.next"),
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
            msg("custom_commands.cog.not_requester"),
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
                await for_bot(self._cog.bot).run(Priority.REPLY, self.message.edit, view=self)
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
                await send_followup(
                    interaction,
                    msg("custom_commands.cog.page_change_failed"),
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    msg("custom_commands.cog.page_change_failed"),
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
        confirm = discord.ui.Button(
            label=msg("custom_commands.cog.delete"), style=discord.ButtonStyle.danger
        )
        cancel = discord.ui.Button(
            label=msg("custom_commands.cog.cancel"), style=discord.ButtonStyle.secondary
        )
        confirm.callback = self._confirm
        cancel.callback = self._cancel
        self.add_item(confirm)
        self.add_item(cancel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self._opener_id:
            return True
        await interaction.response.send_message(
            msg("custom_commands.cog.not_prompt_owner"),
            ephemeral=True,
        )
        return False

    async def _confirm(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        try:
            await self._cog.catalog.delete(expected=self._command)
        except StaleRevision:
            await send_followup(
                interaction,
                msg("custom_commands.cog.stale_prompt"),
                ephemeral=True,
            )
            return
        await self._cog._log_moderation_action(
            interaction.guild,
            msg("custom_commands.cog.deletion_log", user=interaction.user, name=self._command.name),
        )
        await self._finish(msg("custom_commands.cog.deleted"))

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self._finish(msg("custom_commands.cog.cancelled"))

    async def _finish(self, status: str) -> None:
        if self.message is not None:
            embed = discord.Embed(
                title=status,
                description=msg("custom_commands.cog.quoted_name", name=self._command.name),
            )
            await for_bot(self._cog.bot).run(Priority.REPLY, self.message.edit, embed=embed, view=None)
        self.stop()

    async def on_timeout(self) -> None:
        try:
            await self._finish(msg("custom_commands.cog.timed_out"))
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
        message = msg("custom_commands.cog.delete_failed")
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
                message = msg("custom_commands.cog.delete_error_reported")
        try:
            if interaction.response.is_done():
                await send_followup(interaction, message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except Exception:
            log.exception("Failed to send CustomCommands delete error feedback")


class CustomCommands(commands.Cog):
    __doc__ = msg("custom_commands.cog.description")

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
        self.runtime = CustomCommandRuntime(
            bot,
            self.catalog,
            support.operational_errors,
            logger=log,
        )
        self.workflows = WorkflowManager(self.catalog, support, bot=bot, available=self.cc_available, logger=log)

    async def cog_load(self) -> None:
        self.catalog.open()
        await self.catalog.initialize()

    async def cog_unload(self) -> None:
        try:
            await self.workflows.close_all()
        finally:
            await close_sqlite_async(self.catalog.close)

    async def cc_available(self, interaction) -> bool:
        if (interaction.guild is not None and is_approved(interaction.guild.id) and isinstance(interaction.user, discord.Member)
                and interaction.channel is not None and not isinstance(interaction.channel, discord.PartialMessageable)
                and self.bot.get_cog(self.qualified_name) is self
                and not await self.bot.cog_disabled_in_guild(self, interaction.guild)):
            return True
        if interaction.type != discord.InteractionType.autocomplete:
            await send_interaction_reply(interaction, msg("custom_commands.cog.unavailable"), ephemeral=True)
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

    @discord.app_commands.command(
        name="cc", description=msg("custom_commands.cog.slash_description")
    )
    @discord.app_commands.guild_only()
    @discord.app_commands.describe(
        name=msg("custom_commands.cog.slash_name_description"),
        ping=msg("custom_commands.cog.slash_ping_description"),
    )
    async def slash_cc(
        self, interaction: discord.Interaction, name: str, ping: discord.Member | None = None
    ):
        try:
            if not await self.cc_available(interaction):
                return
            words = name.strip().split(maxsplit=1)
            query = words[0].casefold() if words else ""
            arguments = words[1] if len(words) > 1 else ""
            if not query or len(query) > MAX_NAME_LENGTH:
                await interaction.response.send_message(
                    msg("custom_commands.cog.no_matches"), ephemeral=True
                )
                return
            if query == "list":
                if arguments:
                    await interaction.response.send_message(
                        msg("custom_commands.cog.list_usage"), ephemeral=True
                    )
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
                await interaction.edit_original_response(
                    content=msg("custom_commands.cog.no_matches")
                )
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
            choices.insert(
                index,
                discord.app_commands.Choice(
                    name=msg("custom_commands.cog.browse_choice"), value="list"
                ),
            )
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
                await interaction.response.send_message(
                    msg("custom_commands.cog.execution_failed"), ephemeral=True
                )
            elif public_defer:
                try:
                    await self.runtime.send_private_feedback(
                        interaction, msg("custom_commands.cog.execution_failed")
                    )
                finally:
                    await self.remove_cc_message(interaction)
            elif interaction.type == discord.InteractionType.application_command:
                await interaction.edit_original_response(
                    content=msg("custom_commands.cog.execution_failed")
                )
            else:
                await send_followup(
                    interaction,
                    msg("custom_commands.cog.execution_failed"), ephemeral=True
                )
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

    async def cog_command_error(
        self,
        ctx: commands.Context,
        error: commands.CommandError,
    ) -> None:
        if isinstance(error, commands.MissingRequiredArgument) and ctx.command is self.cc_cooldown:
            await send_reply(
                ctx, ctx.command.format_help_for_context(ctx),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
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
    @message_doc("custom_commands.help.customcom")
    async def customcom(self, ctx: commands.Context) -> None:
        await send_group_overview(ctx, title=msg("custom_commands.cog.overview"))

    @commands.command(name="commands")
    @commands.guild_only()
    @message_doc("custom_commands.help.public_commands")
    async def public_commands(self, ctx: commands.Context) -> None:
        await self._show_all_commands(ctx)

    @commands.command(
        name="comchart",
        usage=msg("custom_commands.usage.comchart"),
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("custom_commands.help.comchart")
    async def comchart(
        self,
        ctx: commands.Context,
        target_or_days: str | None = None,
        days: int | None = None,
    ) -> None:
        if target_or_days is None:
            await ctx.send_help(ctx.command)
            return
        target, days = self._resolve_comchart_request(ctx, target_or_days, days)
        send = send_reply if ctx.channel.permissions_for(ctx.guild.default_role).view_channel else send_private_reply
        await self._check_comchart_access(ctx, target)
        today = datetime.now(timezone.utc).date()
        rows = await self.catalog.usage_counts(
            ctx.guild.id,
            channel_id=target.id if target is not None else None,
            start_day=today - timedelta(days=days - 1),
            end_day=today + timedelta(days=1),
        )
        if not rows:
            await send(
                ctx, msg("custom_commands.cog.empty_chart"),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        scope = (
            msg("custom_commands.cog.channel_name", name=target.name)
            if target is not None
            else msg("custom_commands.cog.server")
        )
        period = (
            msg("custom_commands.cog.last_day")
            if days == 1
            else msg("custom_commands.cog.last_days", days=days)
        )
        chart = await asyncio.to_thread(
            render_ranked_donut_chart,
            rows[:10],
            other_count=sum(count for _, count in rows[10:]),
            title=msg("custom_commands.cog.chart_title", scope=scope, period=period),
            context_label=ctx.guild.name,
            center_unit=msg("custom_commands.cog.chart_unit"),
            donut_title=msg("custom_commands.cog.donut_title"),
            filename="comchart.png",
        )
        await send(ctx, file=chart, allowed_mentions=discord.AllowedMentions.none())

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
                    msg("custom_commands.cog.invalid_chart_channel")
                )
        else:
            if days is not None or not token.isdecimal():
                raise commands.UserFeedbackCheckFailure(
                    msg("custom_commands.cog.invalid_chart_arguments")
                )
            days = int(token)
        today = datetime.now(timezone.utc).date()
        if days is None or not 1 <= days <= today.toordinal():
            raise commands.UserFeedbackCheckFailure(msg("custom_commands.cog.invalid_days"))
        return target, days

    @staticmethod
    async def _check_comchart_access(ctx, target) -> None:
        output_public = ctx.channel.permissions_for(ctx.guild.default_role).view_channel
        if target is None:
            if output_public:
                raise commands.UserFeedbackCheckFailure(
                    msg("custom_commands.cog.private_server_report")
                )
            return
        permissions = target.permissions_for(ctx.author)
        if not permissions.view_channel:
            raise commands.UserFeedbackCheckFailure(msg("custom_commands.cog.inaccessible_channel"))
        private_thread = isinstance(target, discord.Thread) and target.is_private()
        if output_public and (
            private_thread or not target.permissions_for(ctx.guild.default_role).view_channel
        ):
            raise commands.UserFeedbackCheckFailure(
                msg("custom_commands.cog.private_channel_report")
            )
        if private_thread and not permissions.manage_threads:
            try:
                await for_bot(ctx.bot).run(Priority.REPLY, target.fetch_member, ctx.author.id)
            except discord.NotFound as error:
                raise commands.UserFeedbackCheckFailure(
                    msg("custom_commands.cog.inaccessible_thread")
                ) from error

    @customcom.command(name="raw")
    @message_doc("custom_commands.help.cc_raw")
    async def cc_raw(self, ctx: commands.Context, command: str) -> None:
        stored = await self.catalog.get(ctx.guild.id, command)
        if stored is None or not CustomCommandRuntime.can_use(
            stored, ctx.guild, ctx.author, ctx.channel,
        ):
            await send_reply(ctx, COMMAND_NOT_FOUND_MESSAGE)
            return
        presentations = tuple(
            present_exact_response(response.content) for response in stored.responses
        )
        if any(item.attachment is not None for item in presentations):
            transcript = build_response_transcript(
                tuple(response.content for response in stored.responses)
            )
            await send_reply(
                ctx, file=discord.File(
                    BytesIO(transcript),
                    filename=f"{stored.name}-responses.txt",
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        pages = tuple(
            discord.Embed(
                title=msg(
                    "custom_commands.cog.response_page",
                    index=index,
                    responses_count=len(stored.responses),
                ),
                description=presentation.description,
            )
            for index, presentation in enumerate(presentations, start=1)
        )
        view = RawResponseView(
            self,
            requester_id=ctx.author.id,
            pages=pages,
        )
        view.message = await send_reply(
            ctx, embed=pages[0],
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @customcom.command(name="search")
    @message_doc("custom_commands.help.cc_search")
    async def cc_search(self, ctx: commands.Context, *, query: str) -> None:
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
            await send_reply(ctx, msg("custom_commands.cog.no_close_matches"))
            return
        await self._send_command_list(
            ctx, accepted, title=msg("custom_commands.cog.search_results")
        )

    @customcom.command(name="list")
    @message_doc("custom_commands.help.cc_list")
    async def cc_list(self, ctx: commands.Context) -> None:
        await self._show_all_commands(ctx)

    async def _show_all_commands(self, ctx: commands.Context) -> None:
        stored = await self.catalog.list_commands(ctx.guild.id)
        if not stored:
            await send_reply(ctx, msg("custom_commands.cog.empty_catalog", clean_prefix=ctx.clean_prefix))
            return
        visible = self._listed_commands(ctx, stored)
        if not visible:
            await send_reply(ctx, msg("custom_commands.cog.empty_list"))
            return
        await self._send_command_list(ctx, visible, title=msg("custom_commands.cog.list_title"))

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
                preview = msg("custom_commands.cog.redacted")
            else:
                preview = " ".join(command.responses[0].content.split())
                if len(preview) > PREVIEW_LENGTH:
                    preview = preview[: PREVIEW_LENGTH - 3] + "..."
                preview = discord.utils.escape_markdown(preview)
            name = discord.utils.escape_markdown(f"/cc {command.name}")
            line = msg("custom_commands.cog.list_name", name=name)
            if preview:
                line = msg("custom_commands.cog.list_preview", line=line, preview=preview)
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
            embed.set_footer(
                text=msg("custom_commands.cog.page", index=index, page_lines_count=len(page_lines))
            )
            embeds.append(embed)
        pages = tuple(embeds)
        view = CommandListView(
            self,
            requester_id=ctx.author.id,
            pages=pages,
        )
        view.message = await send_reply(
            ctx, embed=pages[0],
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @customcom.command(name="show")
    @message_doc("custom_commands.help.cc_show")
    async def cc_show(self, ctx: commands.Context, command_name: str) -> None:
        command = await self.catalog.get(ctx.guild.id, command_name)
        if command is None or not CustomCommandRuntime.can_use(
            command, ctx.guild, ctx.author, ctx.channel,
        ):
            await send_reply(ctx, COMMAND_NOT_FOUND_MESSAGE)
            return
        member = ctx.guild.get_member(command.author_id)
        if member is not None:
            author = str(member)
        elif command.author_id == DELETED_USER_ID:
            author = msg("custom_commands.cog.deleted_user")
        else:
            author = command.author_name
        total_weight = sum(response.weight for response in command.responses)
        response_lines = []
        for index, response in enumerate(command.responses, start=1):
            probability = response.weight / total_weight
            response_lines.append(
                msg(
                    "custom_commands.cog.response_weight",
                    index=index,
                    weight=response.weight,
                    probability=probability,
                    content=response.content,
                )
            )
        header = msg(
            "custom_commands.cog.details",
            author=author,
            created_at=discord.utils.format_dt(command.created_at),
            edited_time_label=self._edited_time_label(command),
            revision=command.revision,
            cooldown_label=self._cooldown_label(command),
        )
        pages = tuple(
            pagify(
                header + "\n\n".join(response_lines),
                page_length=EMBED_PAGE_LENGTH,
            )
        )
        embeds = [
            discord.Embed(
                title=msg("custom_commands.cog.command_title", name=command.name),
                description=page,
            )
            for page in pages
        ]
        await menus.menu(ctx, embeds)

    @staticmethod
    def _cooldown_label(command: CustomCommand) -> str:
        return ", ".join(
            msg("custom_commands.cog.cooldown_interval", scope=scope, seconds=seconds)
            for scope, seconds in sorted(command.cooldowns.items())
        ) or msg("custom_commands.cog.none")

    @staticmethod
    def _edited_time_label(command: CustomCommand) -> str:
        if command.edited_at is None:
            return msg("custom_commands.cog.never")
        return discord.utils.format_dt(command.edited_at)

    @customcom.group(
        name="create",
        aliases=["add"],
        invoke_without_command=True,
        usage=msg("custom_commands.usage.cc_create"),
    )
    @commands.has_permissions(manage_messages=True)
    @message_doc("custom_commands.help.cc_create")
    async def cc_create(
        self,
        ctx: commands.Context,
        command: str | None = None,
        *,
        text: str | None = None,
    ) -> None:
        if command is None:
            await send_group_overview(ctx, title=msg("custom_commands.cog.create_title"))
            return
        await self._open_create_workflow(ctx, command, text)

    @cc_create.command(name="simple", usage=msg("custom_commands.usage.cc_create_simple"))
    @commands.has_permissions(manage_messages=True)
    @message_doc("custom_commands.help.cc_create_simple")
    async def cc_create_simple(
        self,
        ctx: commands.Context,
        command: str,
        *,
        text: str | None = None,
    ) -> None:
        await self._open_create_workflow(ctx, command, text)

    @cc_create.command(name="random", usage=msg("custom_commands.usage.cc_create_random"))
    @commands.has_permissions(manage_messages=True)
    @message_doc("custom_commands.help.cc_create_random")
    async def cc_create_random(
        self,
        ctx: commands.Context,
        command: str,
    ) -> None:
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
            await send_reply(ctx, msg("custom_commands.cog.name_reserved"))
            return
        if await self.catalog.get(ctx.guild.id, normalized) is not None:
            await send_reply(
                ctx, msg(
                    "custom_commands.cog.name_exists",
                    clean_prefix=ctx.clean_prefix,
                    normalized=normalized,
                )
            )
            return
        draft = WorkflowDraft(name=normalized)
        if text is not None:
            draft.responses.append(ResponseDraft(text))
        await self.workflows.open(ctx, draft)

    @customcom.command(name="edit")
    @commands.has_permissions(manage_messages=True)
    @message_doc("custom_commands.help.cc_edit")
    async def cc_edit(
        self,
        ctx: commands.Context,
        command: str,
        *,
        text: str | None = None,
    ) -> None:
        stored = await self.catalog.get(ctx.guild.id, command)
        if stored is None:
            await send_reply(ctx, COMMAND_NOT_FOUND_MESSAGE)
            return
        draft = WorkflowDraft.from_command(stored)
        if text is not None:
            response_id = stored.responses[0].response_id if stored.responses else None
            draft.responses = [ResponseDraft(text, response_id=response_id)]
        await self.workflows.open(ctx, draft)

    @customcom.command(
        name="cooldown",
        usage=COOLDOWN_WRITE_USAGE,
        brief=COOLDOWN_WRITE_HELP,
        extras={"read_usage": COOLDOWN_READ_USAGE, "read_help": COOLDOWN_READ_HELP},
        help=msg(
            "custom_commands.help.cc_cooldown",
            read_usage=COOLDOWN_READ_USAGE,
            read_help=COOLDOWN_READ_HELP,
            write_usage=COOLDOWN_WRITE_USAGE,
            write_help=COOLDOWN_WRITE_HELP,
        ),
    )
    @commands.has_permissions(manage_messages=True)
    async def cc_cooldown(
        self,
        ctx: commands.Context,
        command: str,
        cooldown: int | None = None,
        *,
        per: str = "member",
    ) -> None:
        stored = await self.catalog.get(ctx.guild.id, command)
        if stored is None:
            await send_reply(ctx, COMMAND_NOT_FOUND_MESSAGE)
            return
        if cooldown is None:
            await send_reply(
                ctx,
                msg(
                    "custom_commands.cog.cooldowns",
                    cooldown_label=self._cooldown_label(stored),
                    prefix=ctx.clean_prefix,
                    command=ctx.command.qualified_name,
                    usage=msg("custom_commands.usage.cooldown_write", name=stored.name),
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        normalized_scope = per.casefold()
        scope = {"server": "guild", "user": "member"}.get(
            normalized_scope,
            normalized_scope,
        )
        if scope not in {"member", "channel", "guild"}:
            await send_reply(ctx, msg("custom_commands.cog.invalid_cooldown_scope"))
            return
        cooldowns = dict(stored.cooldowns)
        if cooldown <= 0:
            cooldowns.pop(scope, None)
        else:
            cooldowns[scope] = cooldown
        try:
            updated = await self.catalog.edit(
                expected=stored,
                editor_id=ctx.author.id,
                editor_name=str(ctx.author),
                cooldowns=cooldowns,
            )
        except StaleRevision as error:
            raise commands.UserFeedbackCheckFailure(
                msg("custom_commands.cog.stale_cooldown")
            ) from error
        await self._log_moderation_action(
            ctx.guild,
            msg("custom_commands.cog.cooldown_log", author=ctx.author, name=updated.name),
        )

    @customcom.command(name="delete", aliases=["del", "remove"])
    @commands.has_permissions(manage_messages=True)
    @message_doc("custom_commands.help.cc_delete")
    async def cc_delete(self, ctx: commands.Context, command: str) -> None:
        stored = await self.catalog.get(ctx.guild.id, command)
        if stored is None:
            await send_reply(ctx, COMMAND_NOT_FOUND_MESSAGE)
            return
        embed = discord.Embed(
            title=msg("custom_commands.cog.delete_title"),
            description=(
                msg(
                    "custom_commands.cog.delete_confirmation",
                    name=stored.name,
                    responses_count=len(stored.responses),
                )
            ),
        )
        view = DeleteConfirmationView(
            self,
            command=stored,
            opener_id=ctx.author.id,
        )
        view.message = await send_reply(
            ctx, embed=embed,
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
