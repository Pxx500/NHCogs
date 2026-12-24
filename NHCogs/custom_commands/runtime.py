from __future__ import annotations

import random
import re
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import quote_plus

import discord
from redbot.core import commands
from redbot.core.commands import Parameter
from redbot.core.utils.chat_formatting import humanize_list

from NHCogs.command_reply import send_followup, send_reply
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as msg

from ..slash_response import slash_response_header
from .arguments import (
    MAX_ARGUMENT_INDEX,
    PLACEHOLDER_PATTERN,
    normalized_converter_name,
    numeric_placeholders,
)
from .catalog import MAX_RESPONSE_LENGTH, CustomCommand, CustomCommandCatalog, CustomResponse

MIN_PREFIX_MESSAGE_LENGTH = 2
INVOCATION_CHANNEL_COOLDOWN_SECONDS = 5
# Discord.py errors can quote the whole invalid argument
MAX_ARGUMENT_ERROR_LENGTH = 500


class RuntimeArgumentError(ValueError):
    pass


class InvalidStoredResponse(ValueError):
    pass


class CustomCommandOnCooldown(Exception):
    def __init__(self, retry_after: float):
        self.retry_after = retry_after
        super().__init__(msg("custom_commands.runtime.cooldown", retry_after=retry_after))


class CustomCommandRuntime:
    """Resolve, parse, render, throttle, and send custom command responses."""

    def __init__(
        self,
        bot: Any,
        catalog: CustomCommandCatalog,
        operational_errors: Any,
        *,
        random_index: Callable[[int], int] = random.randrange,
        logger: Any,
    ):
        self._bot = bot
        self._catalog = catalog
        self._operational_errors = operational_errors
        self._random_index = random_index
        self._logger = logger
        self._cooldown_deadlines: dict[tuple[str, int, str, int], float] = {}

    @staticmethod
    def select_response(command: CustomCommand, boundary: int) -> CustomResponse:
        total = sum(response.weight for response in command.responses)
        if not 0 <= boundary < total:
            raise ValueError(msg("custom_commands.runtime.invalid_weight_boundary"))
        upper_bound = 0
        for response in command.responses:
            upper_bound += response.weight
            if boundary < upper_bound:
                return response
        raise RuntimeError(msg("custom_commands.runtime.selection_failed"))

    def choose_response(self, command: CustomCommand) -> CustomResponse:
        total = sum(response.weight for response in command.responses)
        if total <= 0:
            raise InvalidStoredResponse(msg("custom_commands.runtime.no_positive_weights"))
        return self.select_response(command, self._random_index(total))

    @staticmethod
    def prepare_args(raw_response: str) -> Mapping[str, Any]:
        placeholders = numeric_placeholders(raw_response)
        if not placeholders:
            return {}

        converter_types = {
            "bool": bool,
            "complex": complex,
            "float": float,
            "frozenset": frozenset,
            "int": int,
            "list": list,
            "set": set,
            "str": str,
            "tuple": tuple,
            "query": quote_plus,
        }
        first_index = min(item.index for item in placeholders)
        positions = {item.index - first_index for item in placeholders}
        final_position = max(positions)
        if final_position > MAX_ARGUMENT_INDEX:
            raise RuntimeArgumentError(msg("custom_commands.runtime.too_many_arguments"))
        missing = set(range(final_position + 1)) - positions
        if missing:
            rendered = ", ".join(
                str(position + first_index) for position in sorted(missing)
            )
            raise RuntimeArgumentError(
                msg("custom_commands.runtime.missing_arguments", rendered=rendered)
            )

        annotations: list[Any] = [Parameter.empty] * (final_position + 1)
        for placeholder in placeholders:
            converter_name = normalized_converter_name(placeholder.converter)
            if converter_name is None:
                continue
            annotation = converter_types.get(converter_name)
            if annotation is None:
                annotation = next(
                    (
                        value
                        for name, value in vars(discord).items()
                        if name.casefold() == converter_name
                        and isinstance(value, type)
                    ),
                    Parameter.empty,
                )
            position = placeholder.index - first_index
            current = annotations[position]
            if (
                annotation is not Parameter.empty
                and current is not Parameter.empty
                and annotation != current
            ):
                raise RuntimeArgumentError(
                    msg("custom_commands.runtime.conflicting_converters", index=placeholder.index)
                )
            if annotation is not Parameter.empty:
                annotations[position] = annotation

        parameters = {}
        for position, annotation in enumerate(annotations):
            prefix = "text" if annotation is Parameter.empty else annotation.__name__.lower()
            suffix: int | str = position if position < final_position else "final"
            name = f"{prefix}_{suffix}"
            kind = (
                Parameter.KEYWORD_ONLY
                if position == final_position
                else Parameter.POSITIONAL_OR_KEYWORD
            )
            parameters[name] = Parameter(name, kind, annotation=annotation)
        return parameters

    @classmethod
    def render_response(
        cls,
        message: Any,
        raw_response: str,
        arguments: Sequence[Any],
    ) -> str:
        numeric = numeric_placeholders(raw_response)
        first_index = min((item.index for item in numeric), default=0)
        numeric_by_token = {item.token: item for item in numeric}
        context = {
            "message": message,
            "author": message.author,
            "channel": message.channel,
            "guild": message.guild,
            "server": message.guild,
        }

        def replace(match: re.Match[str]) -> str:
            token = match.group(1)
            placeholder = numeric_by_token.get(token)
            if placeholder is not None:
                value = arguments[placeholder.index - first_index]
                return cls._render_value(token, placeholder.attribute, value)
            return cls._render_context(token, context)

        return PLACEHOLDER_PATTERN.sub(replace, raw_response)

    @staticmethod
    def _stringify_value(value: Any) -> str:
        if isinstance(value, str):
            return value
        try:
            rendered_items = tuple(str(item) for item in value)
        except TypeError:
            return str(value)
        return humanize_list(rendered_items)

    @classmethod
    def _render_value(cls, token: str, attribute: str | None, value: Any) -> str:
        if attribute is None:
            return cls._stringify_value(value)
        name = attribute.removeprefix(".")
        original = "{" + token + "}"
        if not name or name.startswith("_") or "." in name:
            return original
        return cls._stringify_value(getattr(value, name, original))

    @staticmethod
    def _render_context(token: str, context: Mapping[str, Any]) -> str:
        if token in context:
            return str(context[token])
        owner, separator, attribute = token.partition(".")
        original = "{" + token + "}"
        if (
            not separator
            or owner not in context
            or not attribute
            or attribute.startswith("_")
            or "." in attribute
        ):
            return original
        return str(getattr(context[owner], attribute, original))

    @staticmethod
    def _cooldown_key(command: CustomCommand, ctx: Any, scope: str) -> tuple[str, int, str, int]:
        subject_id = {
            "guild": ctx.guild.id,
            "channel": ctx.channel.id,
            "member": ctx.author.id,
        }[scope]
        return command.name, command.guild_id, scope, subject_id

    def check_cooldowns(self, command: CustomCommand, ctx: Any) -> None:
        now = time.monotonic()
        keys = tuple(
            (self._cooldown_key(command, ctx, scope), seconds)
            for scope, seconds in command.cooldowns.items()
        )
        remaining = tuple(
            deadline - now
            for key, _seconds in keys
            if (deadline := self._cooldown_deadlines.get(key, 0.0)) > now
        )
        if remaining:
            raise CustomCommandOnCooldown(max(remaining))
        for key, seconds in keys:
            self._cooldown_deadlines[key] = now + seconds

    @staticmethod
    def _invocation_channel_key(
        command: CustomCommand, ctx: Any
    ) -> tuple[str, int, str, int]:
        return command.name, command.guild_id, "invocation_channel", ctx.channel.id

    async def handle_message(self, message: Any) -> None:  # noqa: PLR0911, PLR0912
        if (
            message.guild is None
            or message.author.bot
            or len(message.content) < MIN_PREFIX_MESSAGE_LENGTH
            or isinstance(message.channel, discord.PartialMessageable)
        ):
            return
        ctx = await self._bot.get_context(message)
        if ctx.prefix is None or not ctx.invoked_with:
            return
        if ctx.invoked_with != ctx.invoked_with.casefold():
            return
        try:
            command = await self._catalog.get(message.guild.id, ctx.invoked_with)
        except Exception as error:
            await self._report(ctx, "read stored custom command", error)
            return
        if (command is not None and self.can_use(command, ctx.guild, ctx.author, ctx.channel)
                and await self._bot.message_eligible_as_command(message)):
            await self.execute(ctx, command)

    async def execute(self, ctx, command: CustomCommand, *, ping: discord.Member | None = None) -> bool:
        if not self.can_use(command, ctx.guild, ctx.author, ctx.channel):
            if ctx.interaction is not None:
                await self.send_private_feedback(
                    ctx.interaction, msg("custom_commands.runtime.no_match")
                )
            return False
        response = self.choose_response(command)
        if not await self._parse_invocation(ctx, self.prepare_args(response.content)):
            return False
        now = time.monotonic()
        channel_key = self._invocation_channel_key(command, ctx)
        if self._cooldown_deadlines.get(channel_key, 0.0) > now:
            # Stay quiet in chat so repeated messages can't make the bot flood the channel
            if ctx.interaction is not None:
                await self.send_private_feedback(
                    ctx.interaction, msg("custom_commands.runtime.recent_use")
                )
            return False
        try:
            self.check_cooldowns(command, ctx)
        except CustomCommandOnCooldown as error:
            await self._send_cooldown_feedback(ctx, error.retry_after)
            return False
        self._cooldown_deadlines[channel_key] = now + INVOCATION_CHANNEL_COOLDOWN_SECONDS
        return await self._send_response(ctx, command, response, ping=ping)

    async def _parse_invocation(self, ctx, parameters) -> bool:
        fake_command = commands.command(name=ctx.invoked_with)(self._callback)
        fake_command.params = parameters
        fake_command.requires.ready_event.set()
        ctx.command = fake_command
        try:
            if not await self._bot.can_run(ctx, call_once=True):
                raise commands.CheckFailure()
            await fake_command.invoke(ctx)
        except commands.UserInputError as error:
            clipped = str(error)
            if len(clipped) > MAX_ARGUMENT_ERROR_LENGTH:
                clipped = clipped[: MAX_ARGUMENT_ERROR_LENGTH - 1] + "…"
            prefix = "/cc " if ctx.interaction is not None else ctx.clean_prefix
            await self._send_feedback(
                ctx,
                msg(
                    "custom_commands.runtime.usage",
                    error=clipped,
                    invocation=f"{prefix}{ctx.invoked_with}",
                    signature=fake_command.signature,
                ),
            )
            return False
        except commands.CheckFailure:
            if ctx.interaction is not None:
                await self.send_private_feedback(
                    ctx.interaction, msg("custom_commands.runtime.forbidden")
                )
            return False
        return not ctx.command_failed

    async def _send_response(self, ctx, command, response, *, ping=None) -> bool:
        arguments = (*ctx.args[1:], *ctx.kwargs.values())
        rendered = self.render_response(ctx.message, response.content, arguments)
        if not rendered:
            raise InvalidStoredResponse(msg("custom_commands.runtime.empty_response"))
        await self._deliver_response(ctx, command.name, rendered, ping)
        try:
            await self._catalog.record_usage(ctx.guild.id, ctx.channel.id, command.name)
        except Exception as error:
            await self._report(ctx, "record custom command usage", error)
        return True

    @staticmethod
    async def _deliver_response(ctx, name: str, rendered: str, ping: discord.Member | None) -> None:
        content = rendered
        options = {}
        if ping is not None:
            content = f"{ping.mention}\n{content}"
            options["allowed_mentions"] = discord.AllowedMentions(users=[ping], roles=False, everyone=False, replied_user=False)
        from_message = ctx.interaction is None
        direct = not from_message and ctx.interaction.type == discord.InteractionType.application_command
        if not from_message and not direct:
            header = slash_response_header("/cc", ctx.author, name)
            content = f"{header}\n{content}"
        if len(content.encode("utf-16-le")) <= 2 * MAX_RESPONSE_LENGTH:
            options["content"] = content
        else:
            view = discord.ui.LayoutView(timeout=None)
            view.add_item(discord.ui.TextDisplay(content))
            options["view"] = view
        if from_message:
            await send_reply(ctx, **options)
        elif direct:
            await ctx.interaction.edit_original_response(**options)
        else:
            await for_bot(ctx.bot).send_message(Priority.REPLY, ctx.channel, **options)

    @staticmethod
    def access_facts(guild, author, channel, *, check_private=True):
        private = check_private and (
            (isinstance(channel, discord.Thread) and channel.is_private())
            or not channel.permissions_for(guild.default_role).view_channel
        )
        return {
            "user_id": author.id,
            "role_ids": {role.id for role in author.roles},
            "channel_id": channel.id,
            "private": private,
        }

    @classmethod
    def can_use(cls, command, guild, author, channel) -> bool:
        access = command.access
        return not access.restricted or access.allows(
            **cls.access_facts(guild, author, channel, check_private=access.private_only)
        )

    async def _send_feedback(self, ctx, content: str) -> None:
        if ctx.interaction is None:
            # Separate from the invocation cooldown so a corrected command can run immediately
            key = (ctx.invoked_with, ctx.guild.id, "feedback_channel", ctx.channel.id)
            now = time.monotonic()
            if self._cooldown_deadlines.get(key, 0.0) > now:
                return
            self._cooldown_deadlines[key] = now + INVOCATION_CHANNEL_COOLDOWN_SECONDS
            await send_reply(ctx, content, allowed_mentions=discord.AllowedMentions.none())
        else:
            await self.send_private_feedback(ctx.interaction, content)

    @staticmethod
    async def send_private_feedback(interaction: discord.Interaction, content: str) -> None:
        if not interaction.is_expired():
            if interaction.type == discord.InteractionType.application_command:
                # A first follow-up can inherit the public deferral until its original response is edited
                await interaction.edit_original_response(
                    content=msg("custom_commands.runtime.running")
                )
            await send_followup(
                interaction,
                content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )

    async def _send_cooldown_feedback(self, ctx: Any, retry_after: float) -> None:
        seconds = max(1, int(retry_after + 0.999))
        unit = (
            msg("custom_commands.runtime.second")
            if seconds == 1
            else msg("custom_commands.runtime.seconds")
        )
        try:
            content = msg("custom_commands.runtime.retry", seconds=seconds, unit=unit)
            await self._send_feedback(ctx, content)
        except Exception as error:
            await self._report(ctx, "send custom command cooldown", error)

    async def _report(self, ctx: Any, action: str, error: BaseException) -> None:
        guild = getattr(ctx, "guild", None)
        if guild is None:
            self._logger.error(
                "CustomCommands error occurred without a guild: %s",
                action,
                exc_info=error,
            )
            return
        channel = getattr(ctx, "channel", None)
        thread_id = (
            getattr(channel, "id", None)
            if getattr(channel, "parent", None) is not None
            else None
        )
        try:
            await self._operational_errors.report(
                guild_id=guild.id,
                source="CustomCommands",
                action=action,
                error=error,
                channel_id=getattr(channel, "id", None),
                thread_id=thread_id,
                message_id=getattr(getattr(ctx, "message", None), "id", None),
            )
        except Exception:
            self._logger.exception("Failed to report CustomCommands operational error")

    @staticmethod
    async def _callback(*_args: Any, **_kwargs: Any) -> None:
        return None
