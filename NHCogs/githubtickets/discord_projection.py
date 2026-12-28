from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from datetime import timedelta
from typing import Any

import discord

from ..discord_admission import DeletionReason, Priority, for_bot
from ..storage import finish_worker
from .models import ReviewProgress, Ticket
from .presentation import (
    UNKNOWN_AUTHOR,
    TicketStatus,
    automatic_review_notification,
    direct_review_notification,
    requested_status,
    thread_name,
    ticket_embed,
    ticket_status,
)
from .projection import ProjectionNotFound, ProjectionUnavailable

RECOVERY_LOOKBACK = timedelta(seconds=5)
HISTORY_PAGE_SIZE = 100


def _author_mention(ticket: Ticket) -> str:
    if ticket.author_id is not None:
        return f"<@{ticket.author_id}>"
    if ticket.github_author_login:
        return discord.utils.escape_mentions(
            discord.utils.escape_markdown(ticket.github_author_login)
        )
    return UNKNOWN_AUTHOR


def ticket_status_of(ticket: Ticket, *, viewer_id: int | None = None, author: bool = False) -> TicketStatus:
    reviewer = ticket.reviewer(viewer_id) if viewer_id is not None and not author else None
    request = ticket.request(viewer_id) if viewer_id is not None and not author else None
    if request:
        return requested_status(request.requested_at, has_conflicts=ticket.has_conflicts)
    reviewer = reviewer or ticket.overall_reviewer
    return ticket_status(
        author_mention=_author_mention(ticket),
        reviewer_mention=f"<@{reviewer.user_id}>" if reviewer else None,
        progress=reviewer.progress if reviewer else ReviewProgress(),
        since=(reviewer.progress.since or reviewer.assigned_at) if reviewer else ticket.status_since,
        has_conflicts=viewer_id is not None and ticket.has_conflicts,
    )


class DiscordTicketProjection:
    def __init__(
        self,
        bot,
        view_factory: Callable[[Ticket], discord.ui.View],
    ) -> None:
        self._bot = bot
        self._view_factory = view_factory
        self._sent_messages: dict[int, Any] = {}

    async def send_ticket(
        self,
        ticket: Ticket,
    ) -> int:
        channel = self._cached_channel(ticket.channel_id)
        embed = self._ticket_embed(ticket)
        view = self._ticket_view(ticket)

        async def publish():
            self._ensure_embed_links(channel)
            return await channel.send(
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        try:
            message = await for_bot(self._bot).run_message(
                Priority.BACKGROUND,
                ticket.channel_id,
                publish,
            )
        except discord.NotFound as error:
            raise ProjectionNotFound from error
        if self._has_empty_embeds(message):
            message_id = getattr(message, "id", None)
            if message_id is not None:
                try:
                    await self.delete_message(ticket.channel_id, message_id)
                except Exception:
                    pass
            raise ProjectionUnavailable("Discord response omitted the ticket embed")
        self._sent_messages[message.id] = message
        return message.id

    async def from_previous_bot(self, ticket: Ticket) -> bool:
        bot_user = self._bot.user
        if bot_user is None:
            raise ProjectionUnavailable("Discord bot user is unavailable")
        channel = self._cached_channel(ticket.channel_id)
        message = await for_bot(self._bot).run(Priority.BACKGROUND, channel.fetch_message, ticket.message_id)
        return message.author.bot and message.author.id != bot_user.id

    async def find_ticket_message(self, ticket: Ticket) -> int | None:
        channel = await self._recovery_channel(ticket.channel_id)
        prefix = f"githubtickets:{ticket.public_token}:"
        async for message in self._recent_messages(channel, ticket.created_at):
            if self._is_bot_authored(message) and self._has_custom_id(message, prefix):
                return int(message.id)
        return None

    async def find_ticket_thread(self, ticket: Ticket) -> int | None:
        if ticket.message_id is None:
            return None
        channel = await self._recovery_channel(ticket.channel_id)
        try:
            message = await for_bot(self._bot).run(Priority.BACKGROUND, channel.fetch_message, ticket.message_id)
        except discord.NotFound as error:
            raise ProjectionNotFound from error
        thread = getattr(message, "thread", None)
        if thread is not None:
            return int(thread.id)
        try:
            thread = await for_bot(self._bot).run(Priority.BACKGROUND, self._bot.fetch_channel, ticket.message_id)
        except discord.NotFound:
            return None
        return int(thread.id)

    async def create_thread(self, ticket: Ticket, message_id: int) -> int:
        message = self._sent_messages.get(message_id)
        if message is None:
            channel = self._cached_channel(ticket.channel_id)
            partial_message = getattr(channel, "get_partial_message", None)
            if not callable(partial_message):
                raise ProjectionUnavailable(
                    "Discord channel cannot create partial messages"
                )
            message = partial_message(message_id)
        try:
            thread = await for_bot(self._bot).run_scoped(
                Priority.BACKGROUND,
                ("threads", ticket.channel_id),
                message.create_thread,
                name=thread_name(
                    ticket.pr_title,
                    repository_full_name=ticket.repository_full_name,
                    pr_url=ticket.pr_url,
                ),
            )
        except discord.NotFound as error:
            raise ProjectionNotFound from error
        self._sent_messages.pop(message_id, None)
        return thread.id

    async def edit_ticket(
        self,
        ticket: Ticket,
    ) -> None:
        if ticket.message_id is None:
            raise ProjectionNotFound
        channel = self._cached_channel(ticket.channel_id)
        get_partial_message = getattr(channel, "get_partial_message", None)
        if not callable(get_partial_message):
            raise ProjectionUnavailable("Discord channel cannot create partial messages")
        message = get_partial_message(ticket.message_id)
        embed = self._ticket_embed(ticket)
        view = self._ticket_view(ticket)

        async def publish():
            self._ensure_embed_links(channel)
            return await message.edit(
                content=None,
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        try:
            result = await for_bot(self._bot).run_scoped(
                Priority.BACKGROUND,
                ("edit-message", ticket.channel_id),
                publish,
            )
        except discord.NotFound as error:
            raise ProjectionNotFound from error
        if self._has_empty_embeds(result):
            raise ProjectionUnavailable("Discord response omitted the ticket embed")

    async def ping_reviewer(
        self,
        thread_id: int,
        target_user_id: int,
        automatic: bool,
    ) -> None:
        partial_messageable = getattr(self._bot, "get_partial_messageable", None)
        if not callable(partial_messageable):
            raise ProjectionUnavailable("Discord partial messageable is unavailable")
        thread = partial_messageable(thread_id)
        target_mention = f"<@{target_user_id}>"
        content = (
            automatic_review_notification(target_mention)
            if automatic
            else direct_review_notification(target_mention)
        )
        allowed_mentions = discord.AllowedMentions(
            everyone=False,
            users=[discord.Object(id=target_user_id)],
            roles=False,
            replied_user=False,
        )
        admitted = None

        def start_ping(send):
            nonlocal admitted
            request = send(content, allowed_mentions=allowed_mentions)
            if not automatic:
                return request
            # Keep the same task the scheduler shields, only once admitted
            admitted = asyncio.create_task(request)
            return admitted

        try:
            await for_bot(self._bot).run_message(
                Priority.BACKGROUND if automatic else Priority.REPLY, thread_id,
                start_ping, thread.send,
            )
        except asyncio.CancelledError:
            if admitted is not None:
                # Recovery must see the final history even if the response was lost
                with suppress(Exception):
                    await finish_worker(admitted)
            raise
        except discord.NotFound as error:
            raise ProjectionNotFound from error

    async def send_thread_activity_ping(
        self,
        thread_id: int,
        target_user_id: int | tuple[int, ...] | None,
        content: str,
    ) -> None:
        """Post in the thread, pinging only the given user if there is one."""
        partial_messageable = getattr(self._bot, "get_partial_messageable", None)
        if not callable(partial_messageable):
            raise ProjectionUnavailable("Discord partial messageable is unavailable")
        thread = partial_messageable(thread_id)
        targets = (target_user_id,) if isinstance(target_user_id, int) else target_user_id
        allowed_mentions = discord.AllowedMentions(
            everyone=False,
            users=[discord.Object(id=uid) for uid in targets] if targets else False,
            roles=False,
            replied_user=False,
        )
        try:
            await for_bot(self._bot).run_message(
                Priority.BACKGROUND,
                thread_id,
                thread.send,
                content,
                allowed_mentions=allowed_mentions,
            )
        except discord.NotFound as error:
            raise ProjectionNotFound from error

    async def find_ping(
        self,
        thread_id: int,
        target_user_id: int,
        automatic: bool,
        reserved_at,
    ):
        thread = await self._recovery_channel(thread_id)
        # Recovery recognizes previous bot messages by the exact published text
        target_mention = f"<@{target_user_id}>"
        expected = (
            automatic_review_notification(target_mention)
            if automatic
            else direct_review_notification(target_mention)
        )
        async for message in self._recent_messages(thread, reserved_at):
            if self._is_bot_authored(message) and message.content == expected:
                return message.created_at
        return None

    async def _recent_messages(self, channel, since):
        if not callable(getattr(channel, "history", None)):
            raise ProjectionUnavailable("Discord history is unavailable")

        async def read_page(after):
            # Discord can return an empty list when Read Message History is missing
            me = getattr(getattr(channel, "guild", None), "me", None)
            permissions_for = getattr(channel, "permissions_for", None)
            permissions = permissions_for(me) if me is not None and callable(permissions_for) else None
            if not permissions or not permissions.view_channel or not permissions.read_message_history:
                raise ProjectionUnavailable("Discord history is unavailable")
            return [message async for message in channel.history(
                after=after, oldest_first=True, limit=HISTORY_PAGE_SIZE,
            )]

        after = since - RECOVERY_LOOKBACK
        while True:
            page = await for_bot(self._bot).run_scoped(
                Priority.BACKGROUND, ("history", channel.id), read_page, after,
            )
            for message in page:
                yield message
            if len(page) < HISTORY_PAGE_SIZE:
                return
            # A timestamp cursor would skip messages sent in the same millisecond
            after = discord.Object(id=page[-1].id)

    async def delete_message(self, channel_id: int, message_id: int) -> None:
        self._sent_messages.pop(message_id, None)
        message = self._partial_message(channel_id, message_id)
        try:
            await for_bot(self._bot).delete_message(Priority.BACKGROUND, message, reason=DeletionReason.OUTDATED)
        except discord.NotFound as error:
            raise ProjectionNotFound from error

    async def delete_thread(self, thread_id: int) -> None:
        thread = self._bot.get_channel(thread_id)
        if thread is None:
            try:
                thread = await for_bot(self._bot).run(Priority.BACKGROUND, self._bot.fetch_channel, thread_id)
            except discord.NotFound as error:
                raise ProjectionNotFound from error
        try:
            await for_bot(self._bot).run(Priority.BACKGROUND, thread.delete)
        except discord.NotFound as error:
            raise ProjectionNotFound from error

    def _cached_channel(self, channel_id: int):
        channel = self._bot.get_channel(channel_id)
        if channel is None:
            raise ProjectionUnavailable("Discord channel is not cached")
        return channel

    def _partial_message(self, channel_id: int, message_id: int):
        channel = self._cached_channel(channel_id)
        get_partial_message = getattr(channel, "get_partial_message", None)
        if not callable(get_partial_message):
            raise ProjectionUnavailable("Discord channel cannot create partial messages")
        return get_partial_message(message_id)

    async def _recovery_channel(self, channel_id: int):
        channel = self._bot.get_channel(channel_id)
        if channel is not None:
            return channel
        try:
            return await for_bot(self._bot).run(Priority.BACKGROUND, self._bot.fetch_channel, channel_id)
        except discord.NotFound as error:
            raise ProjectionNotFound from error

    @staticmethod
    def _ensure_embed_links(channel) -> None:
        guild = getattr(channel, "guild", None)
        me = getattr(guild, "me", None)
        permissions_for = getattr(channel, "permissions_for", None)
        if guild is None or me is None or not callable(permissions_for):
            return
        permissions = permissions_for(me)
        if not getattr(permissions, "embed_links", True):
            raise ProjectionUnavailable(
                "Discord channel is missing Embed Links permission"
            )

    @staticmethod
    def _has_empty_embeds(message) -> bool:
        embeds = getattr(message, "embeds", None)
        return isinstance(embeds, (list, tuple)) and len(embeds) == 0

    def _is_bot_authored(self, message) -> bool:
        bot_user = getattr(self._bot, "user", None)
        author = getattr(message, "author", None)
        return bot_user is not None and author is not None and author.id == bot_user.id

    @staticmethod
    def _has_custom_id(message, prefix: str) -> bool:
        return any(
            getattr(component, "custom_id", "").startswith(prefix)
            for row in getattr(message, "components", ())
            for component in getattr(row, "children", ())
        )

    def _ticket_view(self, ticket: Ticket) -> discord.ui.View:
        return self._view_factory(ticket)

    @staticmethod
    def _ticket_embed(
        ticket: Ticket,
    ) -> discord.Embed:
        teams = (ticket.team_display,) if ticket.team_display else ()
        author_mention = _author_mention(ticket)
        spec = ticket_embed(
            title=ticket.pr_title,
            url=ticket.pr_url,
            author_mention=author_mention,
            repository_full_name=ticket.repository_full_name,
            pr_number=ticket.pr_number,
            teams=teams,
            assigned=ticket.assigned,
            review_requests=ticket.review_requests,
            has_conflicts=ticket.has_conflicts,
            status=ticket_status_of(ticket),
        )
        embed = discord.Embed(
            title=spec.title,
            url=spec.url,
            description=spec.description,
            color=discord.Color(spec.color),
        )
        if spec.author_name:
            embed.set_author(name=spec.author_name)
        return embed
