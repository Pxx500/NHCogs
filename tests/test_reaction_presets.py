import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from tests.harness import _operational_support, _OverviewEmbed, moderator_context
from tests.test_nhmoderation_cog import loaded_nhmoderation


class _GuildEmoji(SimpleNamespace):
    def __str__(self):
        return f"<a:{self.name}:{self.id}>"


class _Message:
    def __init__(self, guild, channel, *, author_id=60, system=False, content="caption"):
        self.id = 30
        self.guild = guild
        self.channel = channel
        self.author = SimpleNamespace(id=author_id, bot=False)
        self.attachments = ()
        self.embeds = []
        self.components = []
        self.poll = None
        self.webhook_id = None
        self._system = system
        self._content = content
        self.add_reaction = mock.AsyncMock()
        self.delete = mock.AsyncMock()

    def is_system(self):
        return self._system

    @property
    def content(self):
        if self._content is None:
            raise AssertionError("message content")
        return self._content


def _bot(*, content=True, user_id=50):
    return SimpleNamespace(
        wait_until_red_ready=asyncio.Event().wait,
        user=SimpleNamespace(id=user_id),
        intents=SimpleNamespace(message_content=content),
        application_flags=SimpleNamespace(gateway_message_content=content),
    )


def _permissions(*, add_reactions=True, view_channel=True, read_message_history=True, manage_messages=False):
    return SimpleNamespace(
        add_reactions=add_reactions,
        view_channel=view_channel,
        manage_messages=manage_messages,
        read_message_history=read_message_history,
    )


class ReactionPresetTests(unittest.IsolatedAsyncioTestCase):
    def _world(self, module, *, add_reactions=True, content_intent=True):
        self.post_id = module.snowflake_boundary(datetime.now(timezone.utc) - timedelta(hours=1))
        channel = SimpleNamespace(id=20, mention="<#20>", name="memes")
        guild = SimpleNamespace(id=10, me=SimpleNamespace(id=50), emojis=())
        channel.guild = guild
        guild.get_channel = lambda channel_id: channel if channel_id == channel.id else None
        guild.get_emoji = lambda emoji_id: None

        def permissions_for(member):
            return _permissions(
                add_reactions=add_reactions,
                manage_messages=getattr(member, "id", None) == 60,
            )

        channel.permissions_for = permissions_for
        subject = module.NHModeration(_bot(content=content_intent), _operational_support())
        ctx = SimpleNamespace(
            bot=SimpleNamespace(),
            guild=guild,
            channel=SimpleNamespace(permissions_for=lambda role: SimpleNamespace(view_channel=True)),
            send=mock.AsyncMock(),
            clean_prefix="!",
            command=module.NHModeration.nhmod_reactions,
        )
        return subject, ctx, guild, channel

    async def test_repost_emoji_is_optional_and_cannot_double_as_a_flag(self):
        with loaded_nhmoderation() as module:
            subject, ctx, guild, _ = self._world(module)
            custom = _GuildEmoji(id=99, name="repost")
            guild.get_emoji = lambda key: custom if key == 99 else None
            repost = subject.nhmod_reactions_alert_repost.callback
            flag = subject.nhmod_reactions_alert_emoji.callback
            await flag(subject, ctx, "🚩")
            for bad in ("🚩", "🔁 🔂", "repost", "<:repost:98>"):
                with self.subTest(bad=bad), self.assertRaises(module.commands.UserFeedbackCheckFailure):
                    await repost(subject, ctx, emoji=bad)
            await repost(subject, ctx, emoji="<:old_name:99>")
            self.assertEqual(ctx.send.await_args.args, (f"Repost emoji: {custom}",))
            with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                await flag(subject, ctx, str(custom))
            settings = (await subject._settings_store.load_reaction_presets())[guild.id]
            self.assertEqual((settings.alert_emoji, settings.repost_emoji), ("🚩", str(custom)))
            await repost(subject, ctx, emoji="clear")
            settings = (await subject._settings_store.load_reaction_presets())[guild.id]
            self.assertEqual((settings.alert_emoji, settings.repost_emoji), ("🚩", None))
            self.assertEqual(ctx.send.await_args.args, ("Repost alerts are off",))

    async def test_repost_threshold_defaults_to_ten_and_is_independent_of_flags(self):
        with loaded_nhmoderation() as module:
            subject, ctx, guild, _ = self._world(module)
            ctx.command = subject.nhmod_reactions_alert_repost_threshold
            threshold = ctx.command.callback
            await subject.nhmod_reactions_alert_threshold.callback(subject, ctx, 4)
            await threshold(subject, ctx)
            self.assertEqual(ctx.send.await_args.args[0],
                             "Repost threshold: 10 people\n`!nhmod reactions alert repost-threshold [count]`")
            for count in (0, -1, 2 ** 63):
                with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                    await threshold(subject, ctx, count)
            await threshold(subject, ctx, 1)
            self.assertEqual(ctx.send.await_args.args[0], "Repost threshold: 1 person")
            current = subject._reaction_presets[guild.id]
            self.assertEqual((current.alert_threshold, current.repost_threshold), (4, 1))

    async def test_repost_emoji_appears_only_in_private_alert_overviews(self):
        with loaded_nhmoderation() as module:
            subject, ctx, guild, _ = self._world(module)
            guild.default_role = object()
            ctx.command = module.NHModeration.nhmod_reactions_alert
            subject._reaction_presets[10] = module.ReactionPresetSettings(repost_emoji="🔁")
            private = moderator_context(
                guild=guild, send=mock.AsyncMock(), command=ctx.command, clean_prefix="!",
                channel=SimpleNamespace(permissions_for=lambda _: _permissions(view_channel=False)),
            )
            with mock.patch.object(module.send_group_overview.__globals__["discord"], "Embed", _OverviewEmbed):
                for invocation in (ctx, private):
                    await ctx.command.callback(subject, invocation)
                    fields = {field.name: field.value for field in invocation.send.await_args.kwargs["embed"].fields}
                    self.assertIn("!nhmod reactions alert repost <emoji|clear>", fields["Commands"])
                    self.assertEqual(fields.get("Repost emoji"), "🔁" if invocation is private else None)

    async def test_three_day_cutoff_skips_discord_and_storage_for_both_alert_types(self):
        with loaded_nhmoderation() as module:
            subject, _, guild, channel = self._world(module)
            now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
            oldest = module.snowflake_boundary(now - timedelta(hours=72) + timedelta(milliseconds=1))
            subject._reaction_presets[10] = module.ReactionPresetSettings(
                enabled=True, channels=frozenset({20}), alert_channel=21, alert_emoji="🚩", repost_emoji="🔁",
            )
            subject.bot.get_guild = lambda _: guild
            subject._settings_store.has_reaction_alert = mock.AsyncMock(return_value=False)
            channel.fetch_message = mock.AsyncMock(return_value=SimpleNamespace(reactions=[]))
            event = SimpleNamespace(guild_id=10, channel_id=20, message_id=oldest - 1, member=None, burst=False)
            with mock.patch.object(module, "datetime") as clock:
                clock.now.return_value = now
                self.assertEqual(module.first_active_message_id(), oldest)
                for emoji in ("🚩", "🔁"):
                    event.emoji = emoji
                    await subject.on_raw_reaction_add(event)
                subject._settings_store.has_reaction_alert.assert_not_awaited()
                channel.fetch_message.assert_not_awaited()
                event.message_id = oldest
                await subject.on_raw_reaction_add(event)
                channel.fetch_message.assert_awaited_once_with(oldest)

    async def test_alert_expiring_while_queued_is_not_published(self):
        with loaded_nhmoderation() as module:
            subject, _, guild, channel = self._world(module)
            guild.default_role = object()
            destination = SimpleNamespace(permissions_for=lambda _: _permissions(view_channel=False), send=mock.AsyncMock())
            guild.get_channel = {20: channel, 21: destination}.get
            settings = module.ReactionPresetSettings(True, frozenset({20}), (), 21, "🚩")
            await subject._update_reactions(10, lambda _: settings)
            msg = SimpleNamespace(id=self.post_id, jump_url="link")
            with mock.patch.object(module, "first_active_message_id", side_effect=[msg.id, msg.id + 1]):
                await subject._publish_reaction_alert(guild, settings, msg)
            destination.send.assert_not_awaited()
            self.assertFalse(await subject._settings_store.has_reaction_alert(10, msg.id))

    async def test_repost_without_a_flag_emoji_waits_for_ten_people_and_a_private_channel(self):
        with loaded_nhmoderation() as module:
            subject, _, guild, channel = self._world(module)
            guild.default_role = object()
            perms = _permissions(view_channel=False)
            destination = SimpleNamespace(permissions_for=lambda _: perms, send=mock.AsyncMock())
            guild.get_channel = {20: channel, 21: destination}.get
            subject.bot.get_guild = lambda _: guild
            settings = module.ReactionPresetSettings(
                enabled=True, channels=frozenset({20}), alert_channel=21, alert_threshold=2, repost_emoji="🔁",
            )
            await subject._update_reactions(10, lambda _: settings)
            event = SimpleNamespace(guild_id=10, channel_id=20, message_id=self.post_id, emoji="🔁", member=None, burst=False)
            reaction = SimpleNamespace(emoji="🔁", normal_count=10, me=True, users=mock.Mock())
            msg = SimpleNamespace(id=self.post_id, jump_url="link", reactions=[reaction])
            channel.fetch_message = mock.AsyncMock(return_value=msg)
            store = subject._settings_store
            claim = store.claim_reaction_alert

            async def change_visibility(*args, **kwargs):
                perms.view_channel = True
                return await claim(*args, **kwargs)

            await subject.on_raw_reaction_add(event)
            destination.send.assert_not_awaited()
            reaction.users.assert_not_called()
            reaction.normal_count = 11
            with mock.patch.object(store, "claim_reaction_alert", side_effect=change_visibility):
                await subject.on_raw_reaction_add(event)
            destination.send.assert_not_awaited()
            self.assertFalse(await store.has_reaction_alert(10, self.post_id, repost=True))
            perms.view_channel = False
            await subject.on_raw_reaction_add(event)
            self.assertEqual(destination.send.await_args.args, ("🔁 10 people marked this message as a repost link",))
            reaction.users.assert_not_called()

    async def _repost_world(self, module):
        cog, ctx, guild, source = self._world(module)
        guild.default_role = object()
        guild.unavailable = False
        cog.bot.get_guild = {guild.id: guild}.get
        cog.bot.cog_disabled_in_guild = mock.AsyncMock(return_value=False)
        author = SimpleNamespace(id=60, mention="<@60>", bot=False)
        guild.get_member = {author.id: author}.get
        staff = SimpleNamespace(id=21, send=mock.AsyncMock(), permissions_for=lambda _: _permissions(view_channel=False))
        notices = SimpleNamespace(
            id=22, guild=guild, name="reposts", mention="<#22>",
            permissions_for=lambda _: SimpleNamespace(view_channel=True, send_messages=True),
            send=mock.AsyncMock(return_value=SimpleNamespace(created_at=datetime.now(timezone.utc))),
        )
        guild.get_channel = {20: source, 21: staff, 22: notices}.get
        settings = module.ReactionPresetSettings(
            enabled=True, channels=frozenset({20}), alert_channel=21, alert_emoji="F", alert_threshold=1,
            repost_emoji="R", repost_threshold=3,
        )
        await cog._update_reactions(10, lambda _: settings)
        await cog.nhmod_reactions_alert_repost_channel.callback(cog, ctx, channel=notices)
        event = SimpleNamespace(guild_id=10, channel_id=20, message_id=self.post_id, emoji="R", member=None, burst=False)
        post = _Message(guild, source)
        post.id, post.author, post.jump_url = self.post_id, author, f"https://discord.com/channels/10/20/{self.post_id}"
        post.reactions = [SimpleNamespace(emoji="R", normal_count=4, me=True)]
        source.fetch_message = mock.AsyncMock(return_value=post)
        return cog, event, post, notices, staff

    async def test_repost_notifies_once_and_escalates_after_restart_even_if_votes_disappear(self):
        with loaded_nhmoderation() as module:
            cog, event, post, notices, staff = await self._repost_world(module)
            post.reactions[0].normal_count = 3
            await cog.on_raw_reaction_add(event)
            notices.send.assert_not_awaited()
            post.reactions[0].normal_count = 4
            await asyncio.gather(cog.on_raw_reaction_add(event), cog.on_raw_reaction_add(event))
            notices.send.assert_awaited_once()
            ping = notices.send.await_args
            self.assertIn(post.author.mention, ping.args[0])
            self.assertIn(post.jump_url, ping.args[0])
            self.assertTrue(ping.kwargs["suppress_embeds"])
            mentions = ping.kwargs["allowed_mentions"]
            self.assertEqual(mentions.users, [post.author])
            self.assertFalse(mentions.roles or mentions.everyone)
            staff.send.assert_not_awaited()
            restarted = module.NHModeration(cog.bot, _operational_support())
            restarted._reaction_presets = await restarted._settings_store.load_reaction_presets()
            await restarted.on_raw_reaction_add(event)
            notices.send.assert_awaited_once()
            deadline = notices.send.return_value.created_at.timestamp() + 3600
            post.reactions.clear()
            post.channel.fetch_message.reset_mock()
            await module.reactions.process_reposts(restarted, deadline - 1)
            post.channel.fetch_message.assert_not_awaited()
            with mock.patch.object(module, "first_active_message_id", return_value=self.post_id + 1):
                await module.reactions.process_reposts(restarted, deadline)
                await module.reactions.process_reposts(restarted, deadline + 60)
            staff.send.assert_awaited_once()
            self.assertEqual(staff.send.await_args.args, (f"R 3 people marked this message as a repost {post.jump_url}",))
            self.assertFalse(staff.send.await_args.kwargs["allowed_mentions"].users)
            self.assertFalse(await restarted._repost_deadlines.guild(post.guild).all())

    async def test_failed_post_check_and_public_staff_channel_retry_without_a_second_ping(self):
        with loaded_nhmoderation() as module:
            cog, event, post, notices, staff = await self._repost_world(module)
            await cog.on_raw_reaction_add(event)
            deadline = notices.send.return_value.created_at.timestamp() + 3600
            cog.report_operational_error = mock.AsyncMock()
            post.channel.fetch_message.side_effect = [OSError("offline"), post, post]
            await module.reactions.process_reposts(cog, deadline)
            cog.report_operational_error.assert_awaited_once()
            staff.permissions_for = lambda _: _permissions(view_channel=True)
            await module.reactions.process_reposts(cog, deadline + 300)
            staff.send.assert_not_awaited()
            staff.permissions_for = lambda _: _permissions(view_channel=False)
            await module.reactions.process_reposts(cog, deadline + 600)
            await cog.on_raw_reaction_add(event)
            staff.send.assert_awaited_once()
            notices.send.assert_awaited_once()

    async def test_deleted_repost_drops_only_the_pending_repost(self):
        with loaded_nhmoderation() as module:
            cog, event, post, notices, staff = await self._repost_world(module)
            await cog.on_raw_reaction_add(event)
            post.reactions = [SimpleNamespace(emoji="F", normal_count=1, me=False)]
            event.emoji = "F"
            await cog.on_raw_reaction_add(event)
            self.assertIn("flagged", staff.send.await_args.args[0])
            post.channel.fetch_message.side_effect = module.discord.NotFound("gone")
            await module.reactions.process_reposts(cog, notices.send.return_value.created_at.timestamp() + 3600)
            staff.send.assert_awaited_once()
            self.assertFalse(await cog._repost_deadlines.guild(post.guild).all())

    async def test_unavailable_notice_goes_to_staff_without_leaking_a_private_post(self):
        for failure in ("private", "unreachable", "rejected"):
            with self.subTest(failure=failure), loaded_nhmoderation() as module:
                cog, event, post, notices, staff = await self._repost_world(module)
                if failure == "private":
                    post.channel.permissions_for = lambda _: _permissions(view_channel=False)
                elif failure == "unreachable":
                    notices.permissions_for = lambda target, author=post.author: SimpleNamespace(
                        view_channel=target is not author, send_messages=True,
                    )
                else:
                    notices.send.side_effect = module.discord.HTTPException("cannot post")
                await cog.on_raw_reaction_add(event)
                if failure != "rejected":
                    notices.send.assert_not_awaited()
                staff.send.assert_awaited_once()
                self.assertFalse(await cog._repost_deadlines.guild(post.guild).all())

    async def test_concurrent_reposts_and_flags_have_independent_alerts_after_restart(self):
        with loaded_nhmoderation() as module:
            subject, _, guild, channel = self._world(module)
            guild.default_role = object()
            destination = SimpleNamespace(permissions_for=lambda _: _permissions(view_channel=False), send=mock.AsyncMock())
            guild.get_channel = {20: channel, 21: destination}.get
            subject.bot.get_guild = lambda _: guild
            subject.sanctions = SimpleNamespace(enabled=lambda gid: True)
            settings = module.ReactionPresetSettings(
                enabled=True, channels=frozenset({20}), alert_channel=21, alert_emoji="🚩",
                alert_threshold=1, repost_emoji="<:repost:99>", repost_threshold=1,
            )
            await subject._update_reactions(10, lambda _: settings)
            flag = SimpleNamespace(guild_id=10, channel_id=20, message_id=self.post_id, emoji="🚩", member=None, burst=False)
            repost = SimpleNamespace(**(vars(flag) | {"emoji": "<:renamed:99>"}))

            reactions = [SimpleNamespace(emoji=event.emoji, normal_count=2, me=True) for event in (flag, repost)]
            link = f"https://discord.com/channels/10/20/{self.post_id}"
            channel.fetch_message = mock.AsyncMock(return_value=SimpleNamespace(id=self.post_id, jump_url=link, reactions=reactions))
            await asyncio.gather(*(subject.on_raw_reaction_add(event) for event in (flag, repost, repost, flag)))
            self.assertEqual(destination.send.await_count, 2)
            sent = {call.args[0]: call.kwargs for call in destination.send.await_args_list}
            self.assertIsNotNone(sent[f"🚩 1 person flagged a message {link}"]["view"])
            notice = sent[f"<:repost:99> 1 person marked this message as a repost {link}"]
            self.assertIsNone(notice["view"])
            self.assertFalse(notice["allowed_mentions"].users)
            restarted = module.NHModeration(subject.bot, _operational_support())
            restarted._reaction_presets = await restarted._settings_store.load_reaction_presets()
            self.assertEqual(restarted._reaction_presets[10], settings)
            channel.fetch_message.reset_mock()
            await restarted.on_raw_reaction_add(repost)
            await restarted.on_raw_reaction_add(flag)
            channel.fetch_message.assert_not_awaited()
            self.assertEqual(destination.send.await_count, 2)

    async def test_alert_uses_normal_count_without_user_lookup_and_survives_reload(self):
        with loaded_nhmoderation() as module:
            subject, ctx, guild, channel = self._world(module)
            guild.default_role = object()
            ctx = moderator_context(
                guild=guild, send=ctx.send,
                channel=SimpleNamespace(permissions_for=lambda _: SimpleNamespace(view_channel=False)),
            )
            destination = SimpleNamespace(id=21, name="auto-mod", guild=guild, mention="<#21>", send=mock.AsyncMock())
            destination.permissions_for = lambda role: SimpleNamespace(view_channel=role is guild.me, send_messages=True)
            ctx.guild.get_channel = {20: channel, 21: destination}.get
            subject.bot.get_guild = lambda _: guild
            await subject.nhmod_reactions_alert_channel.callback(subject, ctx, destination)
            await subject.nhmod_reactions_alert_emoji.callback(subject, ctx, "🚩")
            await subject._set_reaction_channel(guild, channel.id, enabled=True)
            await subject.nhmod_reactions_toggle.callback(subject, ctx, True)
            payload = SimpleNamespace(guild_id=10, channel_id=20, message_id=self.post_id, emoji="🚩",
                                      member=SimpleNamespace(bot=False), burst=False)
            reaction = SimpleNamespace(emoji="🚩", normal_count=10, me=True, count=11, burst_count=1, users=mock.Mock())
            url = f"https://discord.com/channels/10/20/{self.post_id}"
            channel.fetch_message = mock.AsyncMock(return_value=SimpleNamespace(id=self.post_id, jump_url=url, reactions=[reaction]))
            for other_channel, emoji in ((21, "🚩"), (22, "🚩"), (20, "👍")):
                await subject.on_raw_reaction_add(SimpleNamespace(**(vars(payload) | {"channel_id": other_channel, "emoji": emoji})))
            await subject.on_raw_reaction_add(SimpleNamespace(**(vars(payload) | {"burst": True})))
            channel.fetch_message.assert_not_awaited()
            await subject.on_raw_reaction_add(payload)
            destination.send.assert_not_awaited()
            reaction.normal_count += 1
            reaction.count += 1
            await asyncio.gather(subject.on_raw_reaction_add(payload), subject.on_raw_reaction_add(payload))
            destination.send.assert_awaited_once()
            reaction.users.assert_not_called()
            self.assertEqual(destination.send.await_args.args, (f"🚩 10 people flagged a message {url}",))
            mentions = destination.send.await_args.kwargs["allowed_mentions"]
            self.assertFalse(mentions.everyone or mentions.roles or mentions.users)
            restarted = module.NHModeration(subject.bot, _operational_support())
            restarted._reaction_presets = await restarted._settings_store.load_reaction_presets()
            channel.fetch_message.reset_mock()
            await restarted.on_raw_reaction_add(payload)
            channel.fetch_message.assert_not_awaited()
            self.assertEqual(destination.send.await_count, 1)
            await restarted.on_guild_channel_delete(destination)
            self.assertIsNone(restarted._reaction_presets[10].alert_channel)
            await restarted._settings_store.clear_reaction_alerts(guild.id)
            self.assertFalse(await restarted._settings_store.has_reaction_alert(guild.id, self.post_id))

    async def _review_world(self, module):
        cog, _, guild, channel = self._world(module)
        guild.default_role = object()
        guild.unavailable = False
        actor = SimpleNamespace(id=40, top_role=8)
        voter = SimpleNamespace(id=60, top_role=1, bot=False)
        guild.me.top_role = 10
        guild.owner_id = 123
        guild.get_member = {40: actor, 60: voter}.get
        perms = _permissions(manage_messages=False)
        staff = SimpleNamespace(id=21, send=mock.AsyncMock())
        staff.permissions_for = lambda role: perms if role is actor else _permissions(view_channel=False)
        guild.get_channel = {20: channel, 21: staff}.get
        guild.get_channel_or_thread = guild.get_channel
        cog.bot.get_cog = lambda name: cog
        cog.bot.get_guild = lambda key: guild
        cog.bot.cog_disabled_in_guild = mock.AsyncMock(return_value=False)
        cog.sanctions = SimpleNamespace(enabled=lambda gid: True, completed_case=mock.AsyncMock(return_value=None),
                                        warn_group=mock.AsyncMock())
        settings = module.ReactionPresetSettings(True, frozenset({20}), (), 21, "flag")
        await cog._update_reactions(10, lambda _: settings)

        async def users(**kwargs):
            yield voter

        reaction = SimpleNamespace(emoji="flag", normal_count=1, burst_count=0, users=users)
        post = SimpleNamespace(id=self.post_id, jump_url=f"https://discord.com/channels/10/20/{self.post_id}", reactions=[reaction])
        channel.fetch_message = mock.AsyncMock(return_value=post)
        alert = SimpleNamespace(id=31, author=cog.bot.user, webhook_id=None, edit=mock.AsyncMock())
        staff.send.return_value = alert
        staff.fetch_message = mock.AsyncMock(return_value=alert)
        interaction = SimpleNamespace(
            id=90, client=cog.bot, user=actor, guild_id=10, channel_id=21, message=alert,
            delete_original_response=mock.AsyncMock(),
            response=mock.AsyncMock(), followup=mock.AsyncMock(), edit_original_response=mock.AsyncMock(),
        )
        await cog._publish_reaction_alert(guild, settings, post)
        alert.content = staff.send.await_args.args[0]
        return cog, channel, staff, perms, interaction

    async def test_pruned_alert_cannot_start_a_warning_review(self):
        with loaded_nhmoderation() as module:
            subject, channel, staff, perms, interaction = await self._review_world(module)
            perms.manage_messages = True
            await subject._settings_store.prune_reaction_alerts(self.post_id + 1)
            await staff.send.await_args.kwargs["view"].children[1].callback(interaction)
            self.assertIn("no longer active", interaction.followup.send.await_args.args[0])
            channel.fetch_message.assert_not_awaited()
            interaction.message.edit.assert_not_awaited()

    async def test_private_alert_review_requires_manage_messages_and_separate_warning_confirmation(self):
        with loaded_nhmoderation() as module:
            cog, channel, staff, perms, interaction = await self._review_world(module)
            alert = interaction.message
            sent = staff.send.await_args.kwargs["view"]
            self.assertEqual([b.label for b in sent.children], ["Mark as valid", "Mark as false positive"])
            # Route a previous alert through a fresh view, as happens after a reload
            fresh = module.reaction_review.ReactionAlertView()
            await fresh.children[1].callback(interaction)
            alert.edit.assert_not_awaited()
            channel.fetch_message.assert_not_awaited()
            perms.manage_messages = True
            with mock.patch.object(module.discord, "ReactionType", SimpleNamespace(normal=0, burst=1), create=True):
                await fresh.children[1].callback(interaction)
                self.assertIn("False positive", alert.edit.await_args.kwargs["content"])
                response = interaction.followup.send.await_args
                self.assertTrue(response.kwargs["ephemeral"])
                self.assertIn("<@60>", response.args[0])
                await response.kwargs["view"].children[1].callback(interaction)
                interaction.delete_original_response.assert_awaited_once()
                interaction.response.edit_message.assert_not_awaited()
                cog.sanctions.warn_group.assert_not_awaited()

            alert.content = alert.edit.await_args.kwargs["content"]
            await fresh.children[0].callback(interaction)
            alert.edit.assert_awaited_once()
            self.assertIn("already been reviewed", interaction.followup.send.await_args.args[0])

    async def _warning_preview(self, module, members):
        cog, _, staff, perms, interaction = await self._review_world(module)
        perms.manage_messages = True
        alert = interaction.message
        with mock.patch.object(module.reaction_review, "eligible_members", return_value=members):
            await staff.send.await_args.kwargs["view"].children[1].callback(interaction)
        alert.content = alert.edit.await_args.kwargs["content"]
        prompt = interaction.followup.send.await_args.kwargs["view"]
        click = SimpleNamespace(
            id=91, user=interaction.user, guild_id=10, channel_id=21, message=prompt.prompt,
            response=mock.AsyncMock(), followup=mock.AsyncMock(), edit_original_response=mock.AsyncMock(),
            delete_original_response=mock.AsyncMock(),
        )
        return cog, alert, prompt, click

    async def test_warn_all_updates_original_alert_and_removes_private_preview(self):
        with loaded_nhmoderation() as module:
            members = list(range(125000000000000001, 125000000000000151))
            cog, alert, prompt, click = await self._warning_preview(module, members)
            self.assertTrue(prompt.earlier_pages)
            cog.sanctions.warn_group.return_value = (391, len(members))
            with mock.patch.object(module.reaction_review.FlaggedPost, "voters", return_value=set(members)):
                await prompt.children[0].callback(click)
            edit = alert.edit.await_args.kwargs
            self.assertEqual(edit["content"], f"{alert.content} · Warnings issued: 150")
            self.assertIsNone(edit["view"])
            self.assertIs(edit["allowed_mentions"], module.reaction_review.NO_MENTIONS)
            click.response.defer.assert_awaited_once_with()
            click.edit_original_response.assert_not_awaited()
            click.followup.send.assert_not_awaited()
            click.delete_original_response.assert_awaited_once()
            for page in prompt.earlier_pages:
                page.delete.assert_awaited()

    async def test_warn_all_counts_only_issued_warnings(self):
        with loaded_nhmoderation() as module:
            cog, alert, prompt, click = await self._warning_preview(module, [60, 61])
            cog.sanctions.warn_group.return_value = (391, 1)
            with mock.patch.object(module.reaction_review.FlaggedPost, "voters", return_value={60}):
                await prompt.children[0].callback(click)
            self.assertEqual(alert.edit.await_args.kwargs["content"], f"{alert.content} · Warnings issued: 1 · Skipped: 1")
            click.delete_original_response.assert_awaited_once()

    async def test_warn_all_rechecks_verdict(self):
        with loaded_nhmoderation() as module:
            cog, alert, prompt, click = await self._warning_preview(module, [60])
            alert.content = alert.content.splitlines()[0] + "\nValid report · <@41>"
            await prompt.children[0].callback(click)
            cog.sanctions.warn_group.assert_not_awaited()
            self.assertIn("already been reviewed", click.edit_original_response.await_args.kwargs["content"])

    async def test_warn_all_keeps_preview_for_zero_warnings_or_failed_alert_edit(self):
        for count in (0, 1):
            with self.subTest(count=count), loaded_nhmoderation() as module:
                cog, alert, prompt, click = await self._warning_preview(module, [60])
                cog.sanctions.warn_group.return_value = (391, count)
                alert.edit.side_effect = OSError("unreachable")
                with mock.patch.object(module.reaction_review.FlaggedPost, "voters", return_value={60}):
                    await prompt.children[0].callback(click)
                self.assertEqual(alert.edit.await_count, 1 + count)
                result = click.edit_original_response.await_args.kwargs
                self.assertIn("Warnings issued: 1" if count else "No one left", result["content"])
                self.assertIsNone(result["view"])
                click.delete_original_response.assert_not_awaited()
                click.followup.send.assert_not_awaited()

    async def test_long_false_positive_preview_only_attaches_buttons_to_last_followup(self):
        with loaded_nhmoderation() as module:
            cog, _, staff, perms, interaction = await self._review_world(module)
            perms.manage_messages = True
            review = module.reaction_review
            members = list(range(125000000000000001, 125000000000000151))
            with mock.patch.object(review, "eligible_members", return_value=members):
                await staff.send.await_args.kwargs["view"].children[1].callback(interaction)
            pages = interaction.followup.send.await_args_list
            self.assertGreater(len(pages), 1)
            self.assertTrue(all("view" not in page.kwargs for page in pages[:-1]))
            self.assertTrue(all(page.kwargs["ephemeral"] and len(page.args[0]) <= 2000 for page in pages))
            prompt = pages[-1].kwargs["view"]
            gate = mock.Mock(run_interaction_reply=mock.AsyncMock())
            with mock.patch.object(review, "for_bot", return_value=gate):
                await prompt.on_timeout()
            gate.run_interaction_reply.assert_awaited_once_with(
                interaction.followup.send.return_value.edit, content=review.text("expired"), view=None,
            )
            cog.sanctions.warn_group.assert_not_awaited()

    async def test_valid_report_closes_the_alert_without_reading_reactions(self):
        with loaded_nhmoderation() as module:
            cog, channel, _, perms, interaction = await self._review_world(module)
            perms.manage_messages = True
            alert = interaction.message
            fresh = module.reaction_review.ReactionAlertView()
            await fresh.children[0].callback(interaction)
            self.assertIn("Valid report", alert.edit.await_args.kwargs["content"])
            self.assertIsNone(alert.edit.await_args.kwargs["view"])
            channel.fetch_message.assert_not_awaited()
            cog.sanctions.warn_group.assert_not_awaited()

    async def test_alert_threshold_command_and_delivery(self):
        with loaded_nhmoderation() as module:
            subject, ctx, guild, channel = self._world(module)
            ctx.command = subject.nhmod_reactions_alert_threshold
            threshold = ctx.command.callback
            await threshold(subject, ctx)
            self.assertIn("Alert threshold: 10 people", ctx.send.await_args.args[0])
            self.assertIn("!nhmod reactions alert threshold [count]", ctx.send.await_args.args[0])
            await threshold(subject, ctx, 5)
            for invalid in (0, -1, 2 ** 63):
                with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                    await threshold(subject, ctx, invalid)
            self.assertEqual((await subject._settings_store.load_reaction_presets())[guild.id].alert_threshold, 5)

            guild.default_role = object()
            destination = SimpleNamespace(permissions_for=lambda _: SimpleNamespace(view_channel=False), send=mock.AsyncMock())
            guild.get_channel = {20: channel, 21: destination}.get
            subject.bot.get_guild = lambda _: guild
            await subject._update_reactions(10, lambda current: module.replace(
                current, enabled=True, channels=frozenset({20}), alert_channel=21, alert_emoji="🚩"
            ))
            payload = SimpleNamespace(guild_id=10, channel_id=20, message_id=self.post_id, emoji="🚩", member=None, burst=False)
            reaction = SimpleNamespace(emoji="🚩", me=False, normal_count=4, users=mock.Mock())
            msg = SimpleNamespace(id=self.post_id, jump_url="link", reactions=[reaction])
            channel.fetch_message = mock.AsyncMock(return_value=msg)
            await subject.on_raw_reaction_add(payload)
            destination.send.assert_not_awaited()
            reaction.normal_count = 5
            await subject.on_raw_reaction_add(payload)
            self.assertEqual(destination.send.await_args.args, ("🚩 5 people flagged a message link",))
            await threshold(subject, ctx, 1)
            msg.id = payload.message_id = self.post_id + 1
            reaction.normal_count = 1
            await subject.on_raw_reaction_add(payload)
            self.assertEqual(destination.send.await_args.args, ("🚩 1 person flagged a message link",))
            reaction.users.assert_not_called()

    async def test_alert_destination_must_be_private_and_rejected_sends_can_retry(self):
        with loaded_nhmoderation() as module:
            subject, ctx, guild, channel = self._world(module)
            subject.bot.get_guild = lambda _: guild
            guild.default_role = object()
            ctx.channel = SimpleNamespace(permissions_for=lambda _: SimpleNamespace(view_channel=False))
            destination = SimpleNamespace(id=21, name="auto-mod", guild=guild, mention="<#21>", send=mock.AsyncMock())
            destination.permissions_for = lambda _: SimpleNamespace(view_channel=True, send_messages=True)
            with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                await subject.nhmod_reactions_alert_channel.callback(subject, ctx, destination)
            with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                await subject.nhmod_reactions_alert_emoji.callback(subject, ctx, "🚩👍")
            guild.get_channel = {20: channel, 21: destination}.get
            await subject._update_reactions(10, lambda _: module.ReactionPresetSettings(
                True, frozenset({20}), (), 21, "🚩"
            ))
            payload = SimpleNamespace(guild_id=10, channel_id=20, message_id=self.post_id, emoji="🚩", member=None, burst=False)
            channel.fetch_message = mock.AsyncMock(return_value=SimpleNamespace(id=self.post_id, jump_url="link"))
            subject.report_operational_error = mock.AsyncMock()
            with mock.patch.object(module, "reached_alert_threshold", return_value=True):
                await subject.on_raw_reaction_add(payload)
                destination.send.assert_not_awaited()
                destination.permissions_for = lambda role: SimpleNamespace(view_channel=role is guild.me, send_messages=True)
                rejected = module.discord.HTTPException("rejected")
                rejected.status = 403
                destination.send.side_effect = [rejected, None]
                await subject.on_raw_reaction_add(payload)
                subject.report_operational_error.assert_awaited_once()
                await subject.on_raw_reaction_add(payload)
                self.assertEqual(destination.send.await_count, 2)
                self.assertTrue(await subject._settings_store.has_reaction_alert(10, self.post_id))

    async def test_set_replaces_the_order_atomically(self):
        with loaded_nhmoderation() as module:
            subject, ctx, guild, channel = self._world(module)
            custom = _GuildEmoji(id=99, name="wave")
            guild.get_emoji = lambda key: custom if key == 99 else None
            set_order = subject.nhmod_reactions_emoji_set.callback
            await set_order(subject, ctx, emojis="😂👍")
            await set_order(subject, ctx, emojis="❤️<:wave:99>🇺🇸 👍🏻1️⃣👩‍💻")
            order = ("❤️", str(custom), "🇺🇸", "👍🏻", "1️⃣", "👩‍💻")
            for invalid in ("", "word", "👍 word 🔥", "🔥 x", "🔥🔥", "❤❤️", "👍<:other:5>"):
                with self.subTest(invalid=invalid), self.assertRaises(module.commands.UserFeedbackCheckFailure):
                    await set_order(subject, ctx, emojis=invalid)
            saved = await subject._settings_store.load_reaction_presets()
            self.assertEqual(saved[guild.id].emojis, order)
            await set_order(subject, ctx, emojis="❤️👩‍💻<:wave:99>🇺🇸👍🏻1️⃣")
            await subject.nhmod_reactions_emoji_list.callback(subject, ctx)
            self.assertEqual(ctx.send.await_args.args[0], f"❤️ 👩‍💻 {custom} 🇺🇸 👍🏻 1️⃣")
            await subject._set_reaction_channel(guild, channel.id, enabled=True)
            await subject.nhmod_reactions_toggle.callback(subject, ctx, True)
            message = _Message(guild, channel)
            await subject.on_message(message)
            self.assertEqual(message.add_reaction.await_args_list, [
                mock.call(item) for item in ("❤️", "👩‍💻", custom, "🇺🇸", "👍🏻", "1️⃣")
            ])

    async def test_deleted_custom_emoji_does_not_block_the_next_reaction(self):
        with loaded_nhmoderation() as module:
            subject, ctx, guild, channel = self._world(module)
            custom = _GuildEmoji(id=99, name="wave")
            guild.get_emoji = lambda emoji_id: custom if emoji_id == 99 else None
            subject._reaction_presets[10] = module.ReactionPresetSettings(
                True, frozenset({20}), ("<:deleted:88>", "<a:old_name:99>", "👍")
            )
            message = _Message(guild, channel)
            await subject.on_message(message)
            self.assertEqual(message.add_reaction.await_args_list, [mock.call(custom), mock.call("👍")])

    async def test_channel_commands_limit_and_empty_settings_are_removed(self):
        with loaded_nhmoderation() as module:
            subject, ctx, guild, channel = self._world(module)
            await subject.nhmod_reactions_emoji_set.callback(subject, ctx, emojis="😂")
            await subject.nhmod_reactions_channel_add.callback(subject, ctx, channel)
            self.assertIn(channel.mention, ctx.send.await_args.args[0])
            self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].everyone)
            channel.permissions_for = lambda member: _permissions(add_reactions=False)
            with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                await subject.nhmod_reactions_channel_add.callback(subject, ctx, channel)
            channel.permissions_for = lambda member: _permissions(read_message_history=False)
            with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                await subject.nhmod_reactions_channel_add.callback(subject, ctx, channel)
            channel.permissions_for = lambda member: _permissions()
            guild.me = None
            with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                await subject.nhmod_reactions_channel_add.callback(
                    subject, ctx, SimpleNamespace(id=21, guild=guild, mention="<#21>", permissions_for=lambda member: None)
                )
            guild.me = SimpleNamespace(id=50)

            await subject.nhmod_reactions_toggle.callback(subject, ctx, True)
            self.assertEqual("Automatic reactions are on", ctx.send.await_args.args[0])
            stored = await subject._settings_store.load_reaction_presets()
            self.assertEqual(stored[10].channels, frozenset({20}))
            self.assertEqual(stored[10].emojis, ("😂",))
            self.assertTrue(stored[10].enabled)

            await subject.nhmod_reactions_emoji_clear.callback(subject, ctx)
            self.assertEqual(ctx.send.await_args.args[0], "Reaction list cleared")
            cleared = (await subject._settings_store.load_reaction_presets())[10]
            self.assertEqual(cleared.emojis, ())
            self.assertEqual(cleared.channels, frozenset({20}))
            self.assertTrue(cleared.enabled)

            full_list = "😂👍🔥⭐🎉😭🤔👀💀🫡😎🥳😡🤯😴🤝👏💯✨🚀"
            await subject.nhmod_reactions_emoji_set.callback(subject, ctx, emojis=full_list)
            with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                await subject.nhmod_reactions_emoji_set.callback(subject, ctx, emojis=full_list + "😺")
            self.assertEqual(len(subject._reaction_presets[10].emojis), 20)

            with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                await subject.nhmod_reactions_channel_remove.callback(subject, ctx, 999)
            await subject.nhmod_reactions_channel_remove.callback(subject, ctx, 20)
            kept = (await subject._settings_store.load_reaction_presets())[10]
            self.assertEqual(kept.channels, frozenset())
            self.assertTrue(kept.enabled)
            self.assertEqual(len(kept.emojis), 20)
            await subject.nhmod_reactions_emoji_clear.callback(subject, ctx)
            await subject.nhmod_reactions_toggle.callback(subject, ctx, False)
            self.assertNotIn(10, await subject._settings_store.load_reaction_presets())

    async def test_reactions_overview_lists_each_leaf_once(self):
        with loaded_nhmoderation() as module:
            subject, ctx, guild, channel = self._world(module)
            await subject.nhmod_reactions_channel_add.callback(subject, ctx, channel)
            await subject.nhmod_reactions_emoji_set.callback(subject, ctx, emojis="😂")
            overview_discord = module.send_group_overview.__globals__["discord"]
            ctx.command = module.NHModeration.nhmod_reactions
            with mock.patch.object(overview_discord, "Embed", _OverviewEmbed):
                await subject.nhmod_reactions.callback(subject, ctx)
            fields = {field.name: field.value for field in ctx.send.await_args.kwargs["embed"].fields}
            self.assertEqual(fields["Status"], "off")
            self.assertEqual(fields["Channels"], "1")
            self.assertEqual(fields["Emojis"], "1")
            self.assertNotIn("Channel permissions", fields)
            commands = "\n".join(
                field.value for field in ctx.send.await_args.kwargs["embed"].fields if field.name.startswith("Commands")
            )
            self.assertIn("!nhmod reactions toggle [on|off]", commands)
            self.assertIn("!nhmod reactions channel", commands)
            self.assertIn("!nhmod reactions emoji", commands)
            for leaf in ("channel add", "channel remove", "emoji set", "emoji list", "emoji clear",
                         "alert repost-channel`", "alert repost-channel <channel|clear>"):
                self.assertEqual(commands.count(f"!nhmod reactions {leaf}"), 1)
            self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].everyone)

            ctx.command = module.NHModeration.nhmod_reactions_channel
            ctx.send.reset_mock()
            with mock.patch.object(overview_discord, "Embed", _OverviewEmbed):
                await subject.nhmod_reactions_channel.callback(subject, ctx)
            rendered = "\n".join(field.value for field in ctx.send.await_args.kwargs["embed"].fields)
            self.assertIn("#memes", rendered)
            self.assertIn("!nhmod reactions channel add <channel or ID>", rendered)
            self.assertIn("!nhmod reactions channel remove <channel or ID>", rendered)

            ctx.command = module.NHModeration.nhmod_reactions_emoji
            ctx.send.reset_mock()
            with mock.patch.object(overview_discord, "Embed", _OverviewEmbed):
                await subject.nhmod_reactions_emoji.callback(subject, ctx)
            rendered = "\n".join(field.value for field in ctx.send.await_args.kwargs["embed"].fields)
            self.assertIn("😂", rendered)
            self.assertIn("!nhmod reactions emoji list", rendered)
            self.assertIn("!nhmod reactions emoji clear", rendered)

    async def test_settings_survive_reload_and_cleanup_is_scoped_to_the_guild(self):
        with loaded_nhmoderation() as module:
            subject, ctx, guild, channel = self._world(module)
            other = SimpleNamespace(id=11)
            await subject.nhmod_reactions_channel_add.callback(subject, ctx, channel)
            await subject.nhmod_reactions_emoji_set.callback(subject, ctx, emojis="😂")
            await subject.nhmod_reactions_toggle.callback(subject, ctx, True)
            await subject._set_reaction_channel(other, 21, enabled=True)
            await subject._settings_store.claim_reaction_alert(10, 30)
            await subject._settings_store.claim_reaction_alert(11, 40, repost=True)
            await subject._settings_store.claim_reaction_alert(11, self.post_id, repost=True)

            restarted = module.NHModeration(_bot(), _operational_support())
            restarted._weekly_scheduler = mock.AsyncMock()
            restarted._startup_catchup = mock.AsyncMock()
            await restarted.cog_load()
            try:
                self.assertFalse(await restarted._settings_store.has_reaction_alert(10, 30))
                self.assertFalse(await restarted._settings_store.has_reaction_alert(11, 40, repost=True))
                self.assertTrue(await restarted._settings_store.has_reaction_alert(11, self.post_id, repost=True))
                self.assertEqual(
                    restarted._reaction_presets[10],
                    module.ReactionPresetSettings(True, frozenset({20}), ("😂",)),
                )
                self.assertEqual(restarted._reaction_presets[11].channels, frozenset({21}))
                await restarted.on_guild_channel_delete(channel)
                self.assertEqual(restarted._reaction_presets[10].channels, frozenset())
                self.assertEqual(restarted._reaction_presets[10].emojis, ("😂",))
                await restarted.on_guild_remove(guild)
                self.assertEqual(
                    await restarted._settings_store.load_reaction_presets(),
                    {11: module.ReactionPresetSettings(channels=frozenset({21}))},
                )
            finally:
                await restarted.cog_unload()

    async def test_new_messages_receive_presets_without_reading_content_or_removing_reactions(self):
        with loaded_nhmoderation() as module:
            subject, ctx, guild, channel = self._world(module, content_intent=False)
            await subject._set_reaction_channel(guild, channel.id, enabled=True)
            await subject.nhmod_reactions_emoji_set.callback(subject, ctx, emojis="😂👍")
            message = _Message(guild, channel, content=None)
            await subject.on_message(message)
            message.add_reaction.assert_not_awaited()

            await subject.nhmod_reactions_toggle.callback(subject, ctx, True)
            await subject.on_message(message)
            self.assertEqual(
                [call.args[0] for call in message.add_reaction.await_args_list],
                ["😂", "👍"],
            )

            message.add_reaction.reset_mock()
            message.author = SimpleNamespace(id=50, bot=True)
            await subject.on_message(message)
            message.add_reaction.assert_not_awaited()

            message.author = SimpleNamespace(id=61, bot=True)
            await subject.on_message(message)
            message.add_reaction.assert_not_awaited()

            message.author = SimpleNamespace(id=60, bot=False)
            message._system = True
            await subject.on_message(message)
            message.add_reaction.assert_not_awaited()

            message._system = False
            other = SimpleNamespace(id=21, guild=guild, permissions_for=channel.permissions_for)
            message.channel = other
            await subject.on_message(message)
            message.add_reaction.assert_not_awaited()

    async def test_missing_permission_and_rate_limits_stop_without_punishing(self):
        with loaded_nhmoderation() as module:
            subject, ctx, guild, channel = self._world(module, add_reactions=False)
            subject.report_operational_error = mock.AsyncMock()
            await subject._set_reaction_channel(guild, channel.id, enabled=True)
            await subject.nhmod_reactions_emoji_set.callback(subject, ctx, emojis="😂👍")
            await subject.nhmod_reactions_toggle.callback(subject, ctx, True)
            message = _Message(guild, channel, content=None)
            await subject.on_message(message)
            await subject.on_message(message)
            message.add_reaction.assert_not_awaited()
            message.delete.assert_not_awaited()
            subject.report_operational_error.assert_not_awaited()
            self.assertIn(channel.id, subject._reaction_permission_notices)

            channel.permissions_for = lambda member: _permissions()
            message.add_reaction.side_effect = module.discord.Forbidden()
            await subject.on_message(message)
            message.add_reaction.assert_awaited_once()
            subject.report_operational_error.assert_not_awaited()

            message.add_reaction.reset_mock()
            message.add_reaction.side_effect = None
            await subject.on_message(message)
            self.assertNotIn(channel.id, subject._reaction_permission_notices)

    async def test_discord_errors_skip_the_emoji_or_stop_the_message(self):
        with loaded_nhmoderation() as module:
            subject, _, guild, channel = self._world(module)
            subject._reaction_presets[10] = module.ReactionPresetSettings(True, frozenset({20}), ("😂", "👍"))
            subject.report_operational_error = mock.AsyncMock()
            message = _Message(guild, channel)

            class _StatusError(module.discord.HTTPException):
                def __init__(self, status):
                    super().__init__("discord")
                    self.status = status


            message.add_reaction.reset_mock()
            message.add_reaction.side_effect = [_StatusError(400), None]
            await subject.on_message(message)
            self.assertEqual(message.add_reaction.await_count, 2)

            message.add_reaction.reset_mock()
            message.add_reaction.side_effect = [None, _StatusError(429)]
            await subject.on_message(message)
            self.assertEqual(message.add_reaction.await_count, 2)

            message.add_reaction.reset_mock()
            message.add_reaction.side_effect = module.discord.RateLimited()
            await subject.on_message(message)
            message.add_reaction.assert_awaited_once()

            message.add_reaction.reset_mock()
            unknown = module.discord.NotFound()
            unknown.code = 10014
            message.add_reaction.side_effect = [unknown, None]
            await subject.on_message(message)
            self.assertEqual(message.add_reaction.await_count, 2)

            message.add_reaction.reset_mock()
            unknown.code = 10008
            message.add_reaction.side_effect = unknown
            await subject.on_message(message)
            message.add_reaction.assert_awaited_once()
            subject.report_operational_error.assert_not_awaited()

            message.add_reaction.reset_mock()
            message.add_reaction.side_effect = RuntimeError("broken reaction")
            await subject.on_message(message)
            subject.report_operational_error.assert_awaited_once()
            self.assertEqual(
                subject.report_operational_error.await_args.kwargs["action"],
                "add preset reactions",
            )

    async def test_gallery_still_lets_channel_moderators_talk_while_presets_are_added(self):
        with loaded_nhmoderation() as module:
            subject, ctx, guild, channel = self._world(module)
            await subject._settings_store.initialize()
            await subject._set_gallery_channel(guild, channel.id, enabled=True)
            await subject._set_reaction_channel(guild, channel.id, enabled=True)
            await subject.nhmod_reactions_emoji_set.callback(subject, ctx, emojis="😂")
            await subject.nhmod_reactions_toggle.callback(subject, ctx, True)
            subject._message_filter_groups = {
                10: {"default": {"phrases": ["blocked"], "mode": "all", "channels": []}}
            }

            moderator = _Message(guild, channel, author_id=60, content="just talking")
            await subject.on_message(moderator)
            moderator.add_reaction.assert_awaited_once_with("😂")
            moderator.delete.assert_not_awaited()

            member = _Message(guild, channel, author_id=61, content="just talking")
            await subject.on_message(member)
            member.add_reaction.assert_not_awaited()
            member.delete.assert_awaited_once()

            blocked = _Message(guild, channel, author_id=61, content="blocked")
            await subject.on_message(blocked)
            blocked.add_reaction.assert_not_awaited()
            blocked.delete.assert_awaited_once()
