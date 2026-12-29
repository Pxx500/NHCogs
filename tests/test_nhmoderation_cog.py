import asyncio
import importlib
import sqlite3
import sys
import unittest
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.harness import (
    _isolated_honeypot_modules,
    _operational_support,
    _OverviewEmbed,
    moderator_context,
)


@contextmanager
def loaded_nhmoderation():
    with TemporaryDirectory() as directory:
        with _isolated_honeypot_modules(Path(directory)):
            names = [
                name
                for name in sys.modules
                if name.startswith("NHCogs.nhmoderation")
                or name in {"NHCogs.operational_errors", "NHCogs.ranked_donut_chart"}
            ]
            previous = {name: sys.modules[name] for name in names}
            for name in names:
                sys.modules.pop(name, None)
            try:
                yield importlib.import_module("NHCogs.nhmoderation.nhmoderation")
            finally:
                for name in list(sys.modules):
                    if name.startswith("NHCogs.nhmoderation") or name in {
                        "NHCogs.operational_errors",
                        "NHCogs.ranked_donut_chart",
                    }:
                        sys.modules.pop(name, None)
                sys.modules.update(previous)


class NHModerationCogTests(unittest.IsolatedAsyncioTestCase):
    async def test_runtime_shares_and_releases_the_case_database(self):
        with loaded_nhmoderation() as module:
            bot = SimpleNamespace(wait_until_red_ready=asyncio.Event().wait)
            cog = module.NHModeration(bot, _operational_support())
            cog._weekly_scheduler = mock.AsyncMock()
            cog._startup_catchup = mock.AsyncMock()
            database = cog.history.database
            for _ in range(2):
                await cog.cog_load()
                try:
                    self.assertTrue(database.is_persistent)
                    self.assertIs(cog.history.ledger.database, database)
                    self.assertIs(cog.profiles.database, database)
                    self.assertIs(cog.reports.store.database, database)
                    with database.connection() as connection:
                        pass
                    await cog.history.pending_publications()
                    with database.connection() as current:
                        self.assertIs(connection, current)
                finally:
                    await cog.cog_unload()
                with self.assertRaises(sqlite3.ProgrammingError):
                    connection.execute("SELECT 1")

    async def test_history_sync_releases_admission_between_pages(self):
        with loaded_nhmoderation() as module:
            guild = SimpleNamespace(id=20)
            subject = module.NHModeration(SimpleNamespace(), _operational_support())

            async def entries():
                for index in range(7):
                    yield index

            gate = module.for_bot(subject.bot)
            with (mock.patch.object(module, "AUDIT_BATCH_SIZE", 3),
                  mock.patch.object(gate, "run_scoped", wraps=gate.run_scoped) as run):
                pages = [page async for page in subject._history_pages(guild, "audit-log", entries())]
            self.assertEqual(pages, [[0, 1, 2], [3, 4, 5], [6]])
            self.assertEqual([call.args[:2] for call in run.await_args_list],
                             [(module.Priority.BACKGROUND, ("audit-log", guild.id))] * 3)

    async def test_data_deletion_forwards_red_requester_without_erasing_semantics(self):
        with loaded_nhmoderation() as module:
            subject = object.__new__(module.NHModeration)
            subject.reports = mock.AsyncMock()
            subject.sanctions = mock.Mock()
            subject.config = SimpleNamespace(all_guilds=mock.AsyncMock(return_value={}))
            subject.history = SimpleNamespace(delete_user_data=mock.AsyncMock())
            subject.audit = SimpleNamespace(outbox=SimpleNamespace(io=mock.AsyncMock(), forget_user=mock.Mock()))
            for requester in ("user", "user_strict", "owner", "discord_deleted_user"):
                await subject.red_delete_data_for_user(requester=requester, user_id=100)
                subject.history.delete_user_data.assert_awaited_with(100, requester=requester)
                subject.reports.delete_user.assert_awaited_with(100, requester=requester)
                subject.audit.outbox.io.assert_awaited_with(subject.audit.outbox.forget_user, 100)
            self.assertEqual(subject.sanctions.forget_voice.call_args_list, [mock.call(target_id=100)] * 2)

    async def test_gateway_ban_retains_profile_and_available_activity(self):
        with loaded_nhmoderation() as module:
            with TemporaryDirectory() as directory:
                activity = {"messages": 5, "active_days": 2, "distinct_channels": 1,
                            "availability": "observed", "coverage": "unknown"}
                nhmisc = SimpleNamespace(get_member_activity_summary=mock.AsyncMock(return_value=activity))
                subject = module.NHModeration(
                    SimpleNamespace(get_cog=lambda name: nhmisc if name == "NHMisc" else None),
                    _operational_support(),
                )
                subject.history = module.NHModerationHistory(Path(directory) / "moderation.sqlite")
                await subject.history.initialize()
                subject._mark_operational_recovered = mock.AsyncMock()
                subject._report_background_error = mock.AsyncMock()
                guild = SimpleNamespace(id=10)
                user = SimpleNamespace(id=175928847299117063, name="captured-name", nick="member-name")
                await subject.on_member_ban(guild, user)
                exported = await subject.history.export_history(10)
                retained = exported["observations"][0]
                self.assertEqual(retained["account_snapshot"]["nickname"], "member-name")
                self.assertEqual(retained["activity_summary"], activity)
                nhmisc.get_member_activity_summary.side_effect = RuntimeError("store unavailable")
                await subject.on_member_ban(guild, user)
                exported = await subject.history.export_history(10)
                self.assertEqual(len(exported["observations"]), 2)
                self.assertIsNone(exported["observations"][1]["activity_summary"])
                self.assertEqual(exported["observations"][1]["activity_availability"], "unavailable")
                subject._report_background_error.assert_awaited_once()

    async def test_maintenance_commands_inherit_manage_messages_permission(self):
        with loaded_nhmoderation() as module:

            def context(*, red_mod=False, manage_messages=False):
                return SimpleNamespace(
                    is_red_mod=red_mod,
                    is_red_admin=False,
                    author=SimpleNamespace(
                        guild_permissions=SimpleNamespace(
                            manage_messages=manage_messages,
                            administrator=False,
                        )
                    ),
                )

            red_moderator = context(red_mod=True)
            manage_messages = context(manage_messages=True)
            unauthorized = context()
            for command_name in (
                "nhmod_transparency",
                "nhmod_mute_voicesync",
                "reason",
                "nhmod_gallery",
                "nhmod_gallery_add",
                "nhmod_gallery_remove",
                "nhmod_gallery_role",
                "nhmod_gallery_time",
                "nhmod_reactions",
                "nhmod_reactions_toggle",
                "nhmod_reactions_alert",
                "nhmod_reactions_alert_channel",
                "nhmod_reactions_alert_threshold",
                "nhmod_reactions_alert_emoji",
                "nhmod_reactions_alert_repost",
                "nhmod_reactions_alert_repost_channel",
                "nhmod_reactions_alert_repost_threshold",
                "nhmod_reactions_channel",
                "nhmod_reactions_channel_add",
                "nhmod_reactions_channel_remove",
                "nhmod_reactions_emoji",
                "nhmod_reactions_emoji_set",
                "nhmod_reactions_emoji_list",
                "nhmod_reactions_emoji_clear",
                "nhmod_filter_add",
                "nhmod_filter_remove",
                "nhmod_filter_list",
                "nhmod_filter_create",
                "nhmod_filter_delete",
                "nhmod_filter_show",
                "nhmod_filter_mode",
                "nhmod_filter_channels_add",
                "nhmod_filter_channels_remove",
                "nhmod_migrate_run",
                "nhmod_sync",
                "nhmod_repair",
            ):
                command = getattr(module.NHModeration, command_name)
                self.assertFalse(await command.can_run(red_moderator))
                self.assertTrue(await command.can_run(manage_messages))
                self.assertFalse(await command.can_run(unauthorized))

    async def test_bare_nhmod_groups_use_runtime_overviews(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            subject._mark_operational_recovered = mock.AsyncMock()
            guild = SimpleNamespace(id=10, default_role=object())
            channel = SimpleNamespace(
                permissions_for=lambda _: SimpleNamespace(manage_messages=True, view_channel=False),
            )
            ctx = moderator_context(
                guild=guild, channel=channel, command=module.NHModeration.nhmod,
                send=mock.AsyncMock(), clean_prefix="!",
            )
            overview_discord = module.send_group_overview.__globals__["discord"]
            with mock.patch.object(overview_discord, "Embed", _OverviewEmbed):
                await module.NHModeration.nhmod.callback(subject, ctx)
            nhmod_embed = ctx.send.await_args.kwargs["embed"]
            self.assertEqual(nhmod_embed.title, "Nhmod")
            self.assertEqual(nhmod_embed.fields[0].name, "Transparency channel")
            self.assertEqual(nhmod_embed.fields[0].value, "Not configured")
            overview = "\n".join(field.value for field in nhmod_embed.fields)
            self.assertIn("!nhmod status", overview)
            self.assertIn("!nhmod transparency <channel|clear>", overview)
            self.assertEqual(overview.count("!nhmod transparency"), 2)
            self.assertIn("Run a category below", nhmod_embed.description)

            ctx.send.reset_mock()
            ctx.command = module.NHModeration.nhmod_migrate
            with mock.patch.object(overview_discord, "Embed", _OverviewEmbed):
                await module.NHModeration.nhmod_migrate.callback(subject, ctx)
            migrate_embed = ctx.send.await_args.kwargs["embed"]
            self.assertEqual(migrate_embed.title, "Migrate")
            rendered = "\n".join(field.value for field in migrate_embed.fields)
            self.assertIn("!nhmod migrate plan", rendered)
            self.assertIn("!nhmod migrate run", rendered)

    async def test_audit_overview_shows_one_row_per_event_and_ignored_mentions(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            channel = SimpleNamespace(mention="<#20>", permissions_for=lambda _: SimpleNamespace(view_channel=False))
            guild = SimpleNamespace(id=10, name="Test Guild", default_role=object(), get_channel={20: channel}.get)
            ctx = moderator_context(guild=guild, channel=channel, command=module.NHModeration.nhmod_audit,
                                  clean_prefix="!", send=mock.AsyncMock())
            discord = module.overview_embeds.__globals__["discord"]
            with (
                mock.patch.object(discord, "Embed", _OverviewEmbed),
                mock.patch.object(module.discord, "Embed", _OverviewEmbed),
                mock.patch.object(module.modlog, "get_modlog_channel", mock.AsyncMock(return_value=channel), create=True),
            ):
                await ctx.command.callback(subject, ctx)
                fresh = ctx.send.await_args_list[0].kwargs["embed"].description
                rows = fresh.splitlines()
                self.assertIn("Audit settings for Test Guild", rows)
                self.assertIn("Red ModLog channel: <#20>", rows)
                self.assertEqual(sum(row.endswith("**False**") for row in rows), 21)
                self.assertEqual(rows[3], "Message edits: **False**")
                await subject.config.guild(guild).set_raw("audit_events", value={
                    "message_edit": {"channel": 20, "embeds": False, "color": 0, "bots": True},
                    "message_delete": {"channel": 20},
                    "user_join": {"channel": 20, "enabled": True},
                })
                await subject.config.guild(guild).set_raw("audit_ignored_channels", value=[31, 32])
                ctx.send.reset_mock()
                await ctx.command.callback(subject, ctx)
                rows = ctx.send.await_args_list[0].kwargs["embed"].description.splitlines()
                self.assertIn("Member joins: **True** <#20>", rows)
                self.assertIn("Member left: **False**", rows)
                self.assertIn("Message edits: **False** <#20> (plain text, includes bots, #000000)", rows)
                self.assertIn("Message deletions: **False** <#20>", rows)
                self.assertEqual(rows[-1], "Ignored channels: <#31>, <#32>")
                subject.history.imported_guilds.add(guild.id)
                await subject.config.guild(guild).set_raw("transparency_channel_id", value=20)
                ctx.send.reset_mock()
                module.modlog.get_modlog_channel.reset_mock()
                await ctx.command.callback(subject, ctx)
                self.assertIn("Transparency channel: <#20>", ctx.send.await_args_list[0].kwargs["embed"].description)
                module.modlog.get_modlog_channel.assert_not_awaited()

    async def test_filter_commands_normalize_persist_list_and_remove_phrases(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            subject._require_private_channel = mock.Mock()
            subject._mark_operational_recovered = mock.AsyncMock()
            guild = SimpleNamespace(id=10)
            ctx = moderator_context(guild=guild, send=mock.AsyncMock())
            with mock.patch.object(module, "overview_embeds", return_value=[object()]):
                await module.NHModeration.nhmod_filter_create.callback(subject, ctx, "default")

            with mock.patch.object(
                module,
                "overview_embeds",
                return_value=[object()],
            ):
                await module.NHModeration.nhmod_filter_add.callback(
                    subject,
                    ctx,
                    group="default",
                    phrase="  Mixed CASE Phrase  ",
                )

            stored = (await subject.config.guild(guild).get_raw("message_filter_groups"))["default"]["phrases"]
            self.assertEqual(stored, ["mixed case phrase"])
            self.assertEqual(subject._message_filter_groups[10]["default"]["phrases"], ["mixed case phrase"])
            self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].everyone)

            with self.assertRaisesRegex(Exception, "already configured"):
                await module.NHModeration.nhmod_filter_add.callback(
                    subject,
                    ctx,
                    group="default",
                    phrase="MIXED CASE PHRASE",
                )

            ctx.send.reset_mock()
            embed = object()
            with mock.patch.object(
                module,
                "overview_embeds",
                return_value=[embed],
            ) as renderer:
                await module.NHModeration.nhmod_filter_list.callback(subject, ctx)
            self.assertIn(
                "default: all, 1 phrases",
                renderer.call_args.args[2][0][1],
            )
            self.assertEqual(ctx.send.await_args.args, ())
            self.assertIs(ctx.send.await_args.kwargs["embed"], embed)
            self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].everyone)

            with mock.patch.object(
                module,
                "overview_embeds",
                return_value=[object()],
            ):
                await module.NHModeration.nhmod_filter_remove.callback(
                    subject,
                    ctx,
                    group="default",
                    phrase="MIXED CASE PHRASE",
                )

            stored = (await subject.config.guild(guild).get_raw("message_filter_groups"))["default"]["phrases"]
            self.assertEqual(stored, [])
            self.assertEqual(subject._message_filter_groups[10]["default"]["phrases"], [])

            with self.assertRaisesRegex(Exception, "cannot be empty"):
                await module.NHModeration.nhmod_filter_add.callback(
                    subject,
                    ctx,
                    group="default",
                    phrase="   ",
                )

    async def test_bare_filter_group_shows_overview_and_current_configuration(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            subject._message_filter_groups = {10: {"default": {"phrases": ["blocked phrase"], "mode": "all", "channels": []}}}
            subject._require_private_channel = mock.Mock()
            subject._mark_operational_recovered = mock.AsyncMock()
            ctx = moderator_context(
                guild=SimpleNamespace(id=10),
                send=mock.AsyncMock(),
            )

            async def render_overview(_ctx, config_sender):
                await config_sender()

            embed = object()
            with (
                mock.patch.object(
                    module,
                    "send_group_overview",
                    new=mock.AsyncMock(side_effect=render_overview),
                ) as overview,
                mock.patch.object(
                    module,
                    "overview_embeds",
                    return_value=[embed],
                ) as renderer,
            ):
                await module.NHModeration.nhmod_filter.callback(subject, ctx)

            overview.assert_awaited_once()
            self.assertIn("default: all, 1 phrases", renderer.call_args.args[2][0][1])
            self.assertEqual(ctx.send.await_args.args, ())
            self.assertIs(ctx.send.await_args.kwargs["embed"], embed)
            self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].everyone)
            subject._require_private_channel.assert_called_once_with(ctx)

    async def test_gallery_role_read_keeps_the_exemption_until_cleared(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            await subject._settings_store.initialize()
            guild = SimpleNamespace(id=10)
            ctx = SimpleNamespace(bot=SimpleNamespace(), guild=guild, clean_prefix="?", send=mock.AsyncMock())
            role = SimpleNamespace(id=42, mention="<@&42>", guild=guild)
            command = subject.nhmod_gallery_role.callback
            await command(subject, ctx, role=role)
            await command(subject, ctx)
            self.assertIn("<@&42>", ctx.send.await_args.args[0])
            self.assertIn("?nhmod gallery role <role|clear>", ctx.send.await_args.args[0])
            self.assertEqual((await subject._settings_store.load_galleries())[10].role_id, 42)
            await command(subject, ctx, role="clear")
            await command(subject, ctx)
            self.assertIn("Exempt gallery role: none", ctx.send.await_args.args[0])

    async def test_gallery_commands_work_from_a_public_channel(self):
        with loaded_nhmoderation() as module:
            guild = SimpleNamespace(id=10, me=object(), default_role=object())
            gallery = SimpleNamespace(
                id=20,
                guild=guild,
                mention="<#20>",
                permissions_for=lambda member: SimpleNamespace(view_channel=True, manage_messages=member is guild.me),
            )
            guild.get_channel = lambda channel_id: gallery if channel_id == gallery.id else None
            ctx = SimpleNamespace(
                bot=SimpleNamespace(),
                guild=guild,
                channel=SimpleNamespace(permissions_for=lambda role: SimpleNamespace(view_channel=True)),
                send=mock.AsyncMock(),
                command=module.NHModeration.nhmod_gallery,
                clean_prefix="!",
            )
            bot = SimpleNamespace(
                user=SimpleNamespace(id=50),
                intents=SimpleNamespace(message_content=True),
                application_flags=SimpleNamespace(gateway_message_content=True),
            )
            subject = module.NHModeration(bot, _operational_support())
            subject._mark_operational_recovered = mock.AsyncMock()
            config = subject.config.guild(guild)
            await config.set_raw("message_filter_groups", value={"ads": {"phrases": ["spam"]}})
            overview_discord = module.send_group_overview.__globals__["discord"]
            with (
                mock.patch.object(overview_discord, "Embed", _OverviewEmbed),
                mock.patch.object(type(config), "all", side_effect=AssertionError("gallery read unrelated settings")),
            ):
                await subject.nhmod_gallery.callback(subject, ctx)
            ctx.send.assert_awaited_once()
            fields = {field.name: field.value for field in ctx.send.await_args.kwargs["embed"].fields}
            self.assertIn("No gallery channels configured", fields["Gallery channels"])
            for subcommand in ("add", "remove", "role", "time"):
                self.assertIn(f"!nhmod gallery {subcommand}", fields["Commands"])
            self.assertIn("none", fields["Exempt role"])
            self.assertEqual(fields["Deletion delay"], "0s")

            await subject._settings_store.initialize()
            await subject.nhmod_gallery_role.callback(subject, ctx, role=SimpleNamespace(id=42, mention="<@&42>", guild=guild))
            await subject.nhmod_gallery_time.callback(subject, ctx, 7)
            await subject.nhmod_gallery_add.callback(subject, ctx, gallery)

            ctx.send.reset_mock()
            with mock.patch.object(overview_discord, "Embed", _OverviewEmbed):
                await subject.nhmod_gallery.callback(subject, ctx)
            fields = {field.name: field.value for field in ctx.send.await_args.kwargs["embed"].fields}
            self.assertEqual(fields["Gallery channels"], "<#20>")
            self.assertEqual(fields["Exempt role"], "<@&42>")
            self.assertEqual(fields["Deletion delay"], "7s")
            await subject.nhmod_gallery_role.callback(subject, ctx, role="clear")
            await subject.nhmod_gallery_time.callback(subject, ctx, 0)

            for channel, attachments, deleted in (
                (gallery, (), True),
                (gallery, (SimpleNamespace(filename="photo.png"),), False),
                (SimpleNamespace(id=21, parent_id=gallery.id), (), False),
            ):
                with self.subTest(channel=channel.id, attachments=attachments):
                    message = SimpleNamespace(
                        id=70,
                        guild=guild, channel=channel, attachments=attachments, content="photo caption",
                        author=SimpleNamespace(id=60, bot=True), webhook_id=None,
                        is_system=lambda: False, delete=mock.AsyncMock(),
                    )
                    await subject.on_message(message)
                    self.assertEqual(message.delete.await_count, int(deleted))

            # The channel disappears while the bot is offline
            guild.get_channel = lambda channel_id: None
            ctx.send.reset_mock()
            with mock.patch.object(overview_discord, "Embed", _OverviewEmbed):
                await subject.nhmod_gallery.callback(subject, ctx)
            fields = {field.name: field.value for field in ctx.send.await_args.kwargs["embed"].fields}
            self.assertEqual(fields["Gallery channels"], "Unavailable channel: 20")
            with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                await subject.nhmod_gallery_remove.callback(subject, ctx, 999)
            await subject.nhmod_gallery_remove.callback(subject, ctx, gallery.id)
            self.assertEqual(await subject._settings_store.load_galleries(), {})
            message = SimpleNamespace(guild=guild, channel=gallery, author=SimpleNamespace(id=60),
                                      attachments=(), delete=mock.AsyncMock())
            await subject.on_message(message)
            message.delete.assert_not_awaited()

    async def test_gallery_settings_survive_reload_and_cleanup_is_scoped_to_the_guild(self):
        with loaded_nhmoderation() as module:
            guild = SimpleNamespace(id=10)
            ctx = SimpleNamespace(bot=SimpleNamespace(), guild=guild, send=mock.AsyncMock())
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            await subject._settings_store.initialize()
            await asyncio.gather(
                subject._set_gallery_channel(guild, 20, enabled=True),
                subject.nhmod_gallery_role.callback(subject, ctx, role=SimpleNamespace(id=30, guild=guild, mention="<@&30>")),
                subject.nhmod_gallery_time.callback(subject, ctx, 15),
            )
            await subject._set_gallery_channel(SimpleNamespace(id=11), 21, enabled=True)

            restarted = module.NHModeration(SimpleNamespace(wait_until_red_ready=asyncio.Event().wait), _operational_support())
            restarted._weekly_scheduler = mock.AsyncMock()
            restarted._startup_catchup = mock.AsyncMock()
            await restarted.cog_load()
            try:
                self.assertEqual(restarted._galleries[10], module.GallerySettings(frozenset({20}), 30, 15))
                await restarted.on_guild_remove(guild)
                self.assertEqual(await restarted._settings_store.load_galleries(), {
                    11: module.GallerySettings(frozenset({21})),
                })
            finally:
                await restarted.cog_unload()

    async def test_saved_gallery_pauses_when_message_content_grant_is_lost(self):
        with loaded_nhmoderation() as module:
            update_grants = importlib.import_module("NHCogs.gateway_capabilities").update_grants

            flags = SimpleNamespace(gateway_message_content=True)
            bot = SimpleNamespace(
                wait_until_red_ready=asyncio.Event().wait,
                user=SimpleNamespace(id=50),
                intents=SimpleNamespace(message_content=True),
                application_flags=flags,
            )
            subject = module.NHModeration(bot, _operational_support())
            await subject._settings_store.initialize()
            await subject._settings_store.save_gallery(10, module.GallerySettings(frozenset({20})))
            subject.history.initialize = mock.AsyncMock()
            subject.history.pending_role_batches = mock.AsyncMock(return_value={})
            subject._weekly_scheduler = mock.AsyncMock()
            subject._startup_catchup = mock.AsyncMock()
            subject._mark_operational_recovered = mock.AsyncMock()
            await subject.cog_load()
            try:
                message = SimpleNamespace(
                    id=70,
                    guild=SimpleNamespace(id=10),
                    channel=SimpleNamespace(id=20, permissions_for=lambda member: SimpleNamespace(manage_messages=False)),
                    author=SimpleNamespace(id=60, bot=True), webhook_id=None,
                    attachments=[],
                    is_system=lambda: False,
                    content="just text",
                    embeds=[], components=[], poll=None,
                    delete=mock.AsyncMock(),
                )
                update_grants(bot, flags)
                await subject.on_message(message)
                message.delete.assert_awaited_once()

                # Empty intent-protected fields look identical to a redacted upload
                message.content = ""
                message.delete.reset_mock()
                await subject.on_message(message)
                message.delete.assert_not_awaited()
                message.embeds = [object()]
                await subject.on_message(message)
                message.delete.assert_awaited_once()

                message.is_system = lambda: True
                message.delete.reset_mock()
                await subject.on_message(message)
                message.delete.assert_not_awaited()
                message.is_system = lambda: False
                flags.gateway_message_content = False
                update_grants(bot, flags)
                await subject.on_message(message)
                message.delete.assert_not_awaited()
            finally:
                await subject.cog_unload()

    def test_gallery_recognizes_one_media_link_in_message_text(self):
        with loaded_nhmoderation() as module:
            for content, accepted in (
                ("caption https://a/video.WEBM#clip", True),
                ("http://media.test/photo.tiff?dl=1", True),
                ("https://media.test/document.pdf", False),
                ("https://a/photo.gif https://b/", False),
                ("[photo](https://a/photo.png)", False),
                ("<https://a/photo.png>", False),
                ("https://a/photo.png,", False),
                ("https://[bad/photo.png", False),
                ("<https://cdn.test/photo.png?v=1>caption", False),
            ):
                with self.subTest(content=content):
                    self.assertEqual(module.has_gallery_link(content), accepted)

            for suffix in ("", "?v=1", "#clip", "?v=1#clip"):
                url = f"https://cdn.test/photo.png{suffix}"
                for content in (f"||{url}||", f"<{url}>", f"[photo]({url})", f"{url},", f"({url})"):
                    with self.subTest(content=content):
                        self.assertFalse(module.has_gallery_link(content))
                self.assertTrue(module.has_gallery_link(f"my photo {url} caption"))

    async def test_gallery_delay_rejects_out_of_range_values_without_changing_settings(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            ctx = SimpleNamespace(bot=SimpleNamespace(), guild=SimpleNamespace(id=10), send=mock.AsyncMock())
            await subject._settings_store.initialize()
            for seconds in (0, 3600):
                await subject.nhmod_gallery_time.callback(subject, ctx, seconds)
                self.assertEqual((await subject._settings_store.load_galleries()).get(10, module.GallerySettings()).delay, seconds)
            for seconds in (-1, 3601, 123456789012345678):
                with self.subTest(seconds=seconds):
                    with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                        await subject.nhmod_gallery_time.callback(subject, ctx, seconds)
                    self.assertEqual((await subject._settings_store.load_galleries()).get(10, module.GallerySettings()).delay, 3600)

    async def test_gallery_checks_the_body_of_our_signed_slash_responses(self):
        with loaded_nhmoderation() as module:
            bot = SimpleNamespace(user=SimpleNamespace(id=50), intents=SimpleNamespace(message_content=True),
                                  application_flags=SimpleNamespace(gateway_message_content=True))
            subject = module.NHModeration(bot, _operational_support())
            guild = SimpleNamespace(id=10)
            await subject._settings_store.initialize()
            await subject._set_gallery_channel(guild, 20, enabled=True)
            subject._delete_moderated_message = mock.AsyncMock()
            slash_response_header = importlib.import_module("NHCogs.slash_response").slash_response_header
            user = SimpleNamespace(id=60, name="member")
            media = "https://media.test/cat.png"
            for author_id, component, body, accepted in (
                (50, False, media, True),
                (50, True, "x" * 1950 + " " + media, True),
                (50, False, media + " https://other.test", False),
                (50, True, "plain text", False),
                (61, False, media, True),
                (61, True, media, False),
            ):
                with self.subTest(author=author_id, component=component, body=body):
                    signed = f"{slash_response_header('/cc', user, 'cat')}\n{body}"
                    message = SimpleNamespace(
                        author=SimpleNamespace(id=author_id), guild=guild,
                        channel=SimpleNamespace(id=20, permissions_for=lambda member: SimpleNamespace(manage_messages=False)),
                        is_system=lambda: False, attachments=[], embeds=[],
                        content="" if component else signed,
                        components=[SimpleNamespace(content=signed)] if component else [],
                    )
                    subject._delete_moderated_message.reset_mock()
                    with mock.patch.object(module.discord, "TextDisplay", SimpleNamespace, create=True):
                        await subject.on_message(message)
                    self.assertEqual(subject._delete_moderated_message.await_count, int(not accepted))

    async def test_gallery_judges_each_message_and_keeps_filtering_phrases(self):
        with loaded_nhmoderation() as module:
            class Member(SimpleNamespace):
                def get_role(self, role_id):
                    return self.id == 63 and role_id == 80

            bot = SimpleNamespace(
                user=SimpleNamespace(id=50), intents=SimpleNamespace(message_content=True),
                application_flags=SimpleNamespace(gateway_message_content=True),
            )
            subject = module.NHModeration(bot, _operational_support())
            subject._mark_operational_recovered = mock.AsyncMock()
            guild = SimpleNamespace(id=10)
            await subject._settings_store.initialize()
            await subject._set_gallery_channel(guild, 20, enabled=True)
            ctx = SimpleNamespace(bot=SimpleNamespace(), guild=guild, send=mock.AsyncMock())
            await subject.nhmod_gallery_role.callback(subject, ctx, role=SimpleNamespace(id=80, guild=guild, mention="<@&80>"))
            subject._message_filter_groups = {10: {"default": {"phrases": ["blocked"], "mode": "all", "channels": []}}}
            channel = SimpleNamespace(id=20, permissions_for=lambda author: SimpleNamespace(manage_messages=author.id == 60))
            with mock.patch.object(module.discord, "Member", Member):
                for author, webhook, content, attachments, action in (
                    (Member(id=50, bot=True), None, "gallery enabled", (), "delete message without gallery media"),
                    (Member(id=60, bot=False), None, "!nhmod gallery", (), None),
                    (Member(id=63, bot=False), None, "!nhmod gallery", (), None),
                    (Member(id=63, bot=False), None, "blocked", (), "delete filtered message"),
                    (Member(id=62, bot=True), None, "other bot", (), "delete message without gallery media"),
                    (Member(id=62, bot=True), None, "other bot", ("file.zip",), None),
                    (SimpleNamespace(id=60, bot=True), 60, "webhook", (), "delete message without gallery media"),
                    (Member(id=61, bot=False), None, "caption https://img.test/a.JPG?key=123", (), None),
                    (Member(id=61, bot=False), None, "https://x.test/a.png https://x.test/b.png", (), "delete message without gallery media"),
                    (Member(id=60, bot=False), None, "blocked", (), "delete filtered message"),
                    (Member(id=61, bot=False), None, "blocked", ("photo",), "delete filtered message"),
                ):
                    with self.subTest(author=author.id, content=content):
                        message = SimpleNamespace(
                            id=70,
                            guild=SimpleNamespace(id=10), channel=channel, author=author, webhook_id=webhook,
                            interaction_metadata=None,
                            content=content, attachments=attachments, embeds=[], components=[], is_system=lambda: False,
                            delete=mock.AsyncMock(),
                        )
                        subject._mark_operational_recovered.reset_mock()
                        self.assertTrue(subject.blocks_trigger(message))
                        await subject.on_message(message)
                        if action:
                            message.delete.assert_awaited_once()
                            subject._mark_operational_recovered.assert_awaited_once_with(message.guild, action)
                            reason = await module.for_bot(bot).deletions.reason(message.id)
                            expected = "Blocked by the message filter" if action == "delete filtered message" else "Media required in this channel"
                            self.assertEqual(reason, expected)
                        else:
                            message.delete.assert_not_awaited()

            await subject.nhmod_gallery_role.callback(subject, ctx, role="clear")
            self.assertIsNone((await subject._settings_store.load_galleries())[10].role_id)
            await subject.nhmod_gallery_time.callback(subject, ctx, 5)
            guild.get_channel = lambda channel_id: channel
            guild.get_member = lambda member_id: None
            message = SimpleNamespace(id=70, guild=guild, channel=channel, author=Member(id=63, bot=False),
                                      content="plain text", embeds=[], components=[], attachments=[], is_system=lambda: False,
                                      delete=mock.AsyncMock())
            with mock.patch.object(module.asyncio, "sleep", new_callable=mock.AsyncMock) as sleep:
                await subject.on_message(message)
                sleep.assert_awaited_once_with(5)
                message.delete.assert_awaited_once()

            # A role granted during the delay is visible on the cached member
            guild.get_member = lambda member_id: Member(id=member_id, can_manage=True)
            channel.permissions_for = lambda member: SimpleNamespace(manage_messages=member.can_manage)
            message.author = Member(id=61, bot=False, can_manage=False)
            message.delete.reset_mock()
            with mock.patch.object(module.discord, "Member", Member), mock.patch.object(module.asyncio, "sleep", new_callable=mock.AsyncMock) as sleep:
                await subject.on_message(message)
                sleep.assert_awaited_once_with(5)
                message.delete.assert_not_awaited()

    async def test_message_filter_deletes_case_insensitive_substring_matches(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            subject._message_filter_groups = {10: {"default": {"phrases": ["blocked phrase"], "mode": "all", "channels": []}}}
            subject.report_operational_error = mock.AsyncMock()
            subject._mark_operational_recovered = mock.AsyncMock()
            message = SimpleNamespace(
                id=30,
                guild=SimpleNamespace(id=10),
                channel=SimpleNamespace(id=20),
                content="prefixBLOCKED PHRASEsuffix",
                components=(), embeds=(),
                author=SimpleNamespace(bot=True),
                webhook_id=40,
                delete=mock.AsyncMock(),
            )

            self.assertTrue(subject.blocks_trigger(message))
            await module.NHModeration.on_message(subject, message)
            message.content = "allowed phrase"
            self.assertFalse(subject.blocks_trigger(message))

            message.delete.assert_awaited_once_with()
            subject.report_operational_error.assert_not_awaited()
            subject._mark_operational_recovered.assert_awaited_once_with(
                message.guild,
                "delete filtered message",
            )

    async def test_message_filter_checks_every_supported_embed_text_part(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(user=SimpleNamespace(id=50)), _operational_support())
            subject._message_filter_groups = {10: {"default": {"phrases": ["blocked"], "mode": "all", "channels": []}}}
            subject.report_operational_error = mock.AsyncMock()
            subject._mark_operational_recovered = mock.AsyncMock()
            empty_embed = {
                "title": None,
                "description": None,
                "fields": (),
                "author": SimpleNamespace(name=None),
                "footer": SimpleNamespace(text=None),
            }
            cases = {
                "title": {"title": "prefix BLOCKED suffix"},
                "description": {"description": "prefix BLOCKED suffix"},
                "field name": {
                    "fields": (SimpleNamespace(name="BLOCKED", value="allowed"),)
                },
                "field value": {
                    "fields": (SimpleNamespace(name="allowed", value="BLOCKED"),)
                },
                "author name": {"author": SimpleNamespace(name="BLOCKED")},
                "footer text": {"footer": SimpleNamespace(text="BLOCKED")},
            }

            for label, overrides in cases.items():
                with self.subTest(part=label):
                    embed = SimpleNamespace(**(empty_embed | overrides))
                    message = SimpleNamespace(
                        id=30,
                        guild=SimpleNamespace(id=10),
                        channel=SimpleNamespace(id=20),
                        content="",
                        components=(), embeds=(embed,),
                        author=SimpleNamespace(id=60, bot=True),
                        webhook_id=40,
                        delete=mock.AsyncMock(),
                    )

                    await module.NHModeration.on_message(subject, message)

                    message.delete.assert_awaited_once_with()

    async def test_message_filter_checks_embeds_added_by_message_edit(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            subject._message_filter_groups = {10: {"default": {"phrases": ["blocked"], "mode": "all", "channels": []}}}
            subject.report_operational_error = mock.AsyncMock()
            subject._mark_operational_recovered = mock.AsyncMock()
            before = SimpleNamespace(content="allowed", embeds=())
            after = SimpleNamespace(
                id=30,
                guild=SimpleNamespace(id=10),
                channel=SimpleNamespace(id=20),
                content="allowed",
                components=(),
                embeds=(
                    SimpleNamespace(
                        title=None,
                        description="BLOCKED",
                        fields=(),
                        author=SimpleNamespace(name=None),
                        footer=SimpleNamespace(text=None),
                    ),
                ),
                delete=mock.AsyncMock(),
            )

            await module.NHModeration.on_message_edit(subject, before, after)

            after.delete.assert_awaited_once_with()

    async def test_message_filter_checks_top_level_and_nested_text_displays(self):
        class TextDisplay(SimpleNamespace):
            pass

        with loaded_nhmoderation() as module, mock.patch.object(module.discord, "TextDisplay", TextDisplay, create=True):
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            subject._message_filter_groups = {10: {"default": {"phrases": ["blocked"], "mode": "all", "channels": []}}}
            subject._delete_moderated_message = mock.AsyncMock()
            text = TextDisplay(content="-# member used /cc example\n" + "x" * 2000 + "BLOCKED")
            message = SimpleNamespace(guild=SimpleNamespace(id=10), channel=SimpleNamespace(id=20),
                                      content="", embeds=[], components=[text])
            await subject.on_message(message)
            subject._delete_moderated_message.assert_awaited_once_with(message, "delete filtered message", module.DeletionReason.FILTER)

            subject._delete_moderated_message.reset_mock()
            message.components = [SimpleNamespace(children=[SimpleNamespace(children=[text])])]
            await subject.on_message_edit(None, message)
            subject._delete_moderated_message.assert_awaited_once_with(message, "delete filtered message", module.DeletionReason.FILTER)

            subject._delete_moderated_message.reset_mock()
            message.components = [SimpleNamespace(custom_id="blocked"), TextDisplay(content="allowed")]
            await subject.on_message_edit(None, message)
            subject._delete_moderated_message.assert_not_awaited()

    async def test_message_filter_preserves_its_own_configuration_embed(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(user=SimpleNamespace(id=50)), _operational_support())
            subject._message_filter_groups = {10: {"default": {"phrases": ["blocked"], "mode": "all", "channels": []}}}
            subject.report_operational_error = mock.AsyncMock()
            subject._mark_operational_recovered = mock.AsyncMock()
            message = SimpleNamespace(
                id=30,
                guild=SimpleNamespace(id=10),
                channel=SimpleNamespace(id=20),
                content="",
                author=SimpleNamespace(id=50),
                components=(),
                embeds=(
                    SimpleNamespace(
                        title="Message filter",
                        description="1. blocked",
                        fields=(),
                        author=SimpleNamespace(name=None),
                        footer=SimpleNamespace(text=None),
                    ),
                ),
                delete=mock.AsyncMock(),
            )

            await module.NHModeration.on_message(subject, message)

            message.delete.assert_not_awaited()

    async def test_filter_command_confirmation_is_preserved_by_message_filter(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(user=SimpleNamespace(id=50)), _operational_support())
            subject._require_private_channel = mock.Mock()
            subject._mark_operational_recovered = mock.AsyncMock()
            guild = SimpleNamespace(id=10)
            ctx = moderator_context(guild=guild, send=mock.AsyncMock())
            def render_confirmation(title, description, fields):
                return [
                    SimpleNamespace(
                        title=title,
                        description=description,
                        fields=fields,
                        author=SimpleNamespace(name=None),
                        footer=SimpleNamespace(text=None),
                    )
                ]

            with mock.patch.object(
                module,
                "overview_embeds",
                side_effect=render_confirmation,
            ):
                await module.NHModeration.nhmod_filter_create.callback(subject, ctx, "default")
                await module.NHModeration.nhmod_filter_add.callback(
                    subject,
                    ctx,
                    group="default",
                    phrase="blocked",
                )

            confirmation_embed = ctx.send.await_args.kwargs["embed"]
            sent_message = SimpleNamespace(
                id=30,
                guild=guild,
                channel=SimpleNamespace(id=20),
                content="",
                author=SimpleNamespace(id=50),
                embeds=(confirmation_embed,),
                delete=mock.AsyncMock(),
            )
            await module.NHModeration.on_message(subject, sent_message)

            sent_message.delete.assert_not_awaited()

    async def test_message_filter_reports_discord_delete_failures(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            subject._message_filter_groups = {10: {"default": {"phrases": ["blocked"], "mode": "all", "channels": []}}}
            subject.report_operational_error = mock.AsyncMock()
            subject._mark_operational_recovered = mock.AsyncMock()
            error = module.discord.Forbidden()
            message = SimpleNamespace(
                id=30,
                guild=SimpleNamespace(id=10),
                channel=SimpleNamespace(id=20),
                content="blocked",
                components=(), embeds=(),
                delete=mock.AsyncMock(side_effect=error),
            )

            await module.NHModeration.on_message(subject, message)

            subject.report_operational_error.assert_awaited_once_with(
                guild_id=10,
                action="delete filtered message",
                error=error,
                channel_id=20,
                message_id=30,
            )

    async def test_message_filter_ignores_dms_nonmatches_and_already_gone_messages(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            subject._message_filter_groups = {10: {"default": {"phrases": ["blocked"], "mode": "all", "channels": []}}}
            subject.report_operational_error = mock.AsyncMock()
            subject._mark_operational_recovered = mock.AsyncMock()
            dm = SimpleNamespace(
                guild=None,
                content="blocked",
                delete=mock.AsyncMock(),
            )
            nonmatch = SimpleNamespace(
                guild=SimpleNamespace(id=10),
                channel=SimpleNamespace(id=20),
                content="allowed",
                components=(),
                embeds=(
                    SimpleNamespace(
                        title="allowed",
                        description="still allowed",
                        fields=(
                            SimpleNamespace(name="allowed", value="also allowed"),
                        ),
                        author=SimpleNamespace(name="allowed"),
                        footer=SimpleNamespace(text="allowed"),
                    ),
                ),
                delete=mock.AsyncMock(),
            )
            already_gone = SimpleNamespace(
                id=30,
                guild=SimpleNamespace(id=10),
                channel=SimpleNamespace(id=20),
                content="blocked",
                components=(), embeds=(),
                delete=mock.AsyncMock(side_effect=module.discord.NotFound()),
            )

            await module.NHModeration.on_message(subject, dm)
            await module.NHModeration.on_message(subject, nonmatch)
            await module.NHModeration.on_message(subject, already_gone)

            dm.delete.assert_not_awaited()
            nonmatch.delete.assert_not_awaited()
            already_gone.delete.assert_awaited_once_with()
            subject.report_operational_error.assert_not_awaited()
            subject._mark_operational_recovered.assert_awaited_once_with(
                already_gone.guild,
                "delete filtered message",
            )

    async def test_message_filter_cache_is_restored_during_cog_load(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(wait_until_red_ready=asyncio.Event().wait), _operational_support())
            await subject.config.guild_from_id(10).set_raw(
                "message_filter_phrases",
                value=["first phrase", "second phrase"],
            )
            subject.history.initialize = mock.AsyncMock()
            subject.history.pending_role_batches = mock.AsyncMock(return_value={})
            subject._weekly_scheduler = mock.AsyncMock()
            subject._startup_catchup = mock.AsyncMock()

            await module.NHModeration.cog_load(subject)
            try:
                self.assertEqual(
                    tuple(subject._message_filter_groups[10]["default"]["phrases"]),
                    ("first phrase", "second phrase"),
                )
            finally:
                await module.NHModeration.cog_unload(subject)

            await subject.config.guild_from_id(10).set_raw("message_filter_groups", value={})
            await subject.cog_load()
            try:
                self.assertEqual(subject._message_filter_groups[10], {})
            finally:
                await subject.cog_unload()

    async def test_filter_nested_overview_and_private_boundary(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            subject._mark_operational_recovered = mock.AsyncMock()
            subject._require_private_channel = mock.Mock()
            ctx = SimpleNamespace(guild=SimpleNamespace(id=10))
            with mock.patch.object(module, "send_group_overview", new=mock.AsyncMock()) as overview:
                await subject.nhmod_filter_channels.callback(subject, ctx)
                overview.assert_awaited_once()
                self.assertTrue(callable(overview.await_args.args[1]))
            subject._require_private_channel.side_effect = Exception("private channel required")
            with mock.patch.object(subject, "_filter_group") as read:
                with self.assertRaisesRegex(Exception, "private channel"):
                    await subject.nhmod_filter_show.callback(subject, ctx, "ads")
                read.assert_not_called()

    async def test_filter_show_paginates_and_resolves_channel_names(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            subject._require_private_channel = mock.Mock()
            subject._mark_operational_recovered = mock.AsyncMock()
            phrases = [f"phrase-{index}-" + "x" * 100 for index in range(30)]
            subject._message_filter_groups = {10: {"ads": {
                "phrases": phrases, "mode": "blacklist", "channels": [20],
            }}}
            guild = SimpleNamespace(id=10, get_channel_or_thread=lambda _: SimpleNamespace(name="trade"))
            ctx = moderator_context(guild=guild, send=mock.AsyncMock())
            overview_discord = module.overview_embeds.__globals__["discord"]
            with mock.patch.object(overview_discord, "Embed", _OverviewEmbed):
                await subject.nhmod_filter_show.callback(subject, ctx, "ads")
            fields = [
                (field.name, field.value)
                for call in ctx.send.await_args_list
                for field in call.kwargs["embed"].fields
            ]
            self.assertTrue(all(len(value) <= module.MAX_FIELD_VALUE_LENGTH for _, value in fields))
            self.assertIn(("Channels", "#trade"), fields)
            rendered = "\n".join(value for title, value in fields if title.startswith("Phrases"))
            for phrase in phrases:
                self.assertIn(phrase, rendered)

    async def test_group_channel_modes_and_thread_inheritance(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            subject._mark_operational_recovered = mock.AsyncMock()
            for mode, channels, channel_id, parent_id, expected in (
                ("all", [], 20, None, True),
                ("whitelist", [], 20, None, False),
                ("blacklist", [], 20, None, True),
                ("whitelist", [20], 20, None, True),
                ("whitelist", [20], 21, None, False),
                ("whitelist", [20], 21, 20, True),
                ("blacklist", [20], 21, 20, False),
                ("blacklist", [20], 21, 22, True),
            ):
                with self.subTest(mode=mode, channels=channels, parent=parent_id):
                    subject._message_filter_groups = {10: {"test": {
                        "phrases": ["blocked"], "mode": mode, "channels": channels,
                    }}}
                    message = SimpleNamespace(
                        id=70,
                        guild=SimpleNamespace(id=10),
                        channel=SimpleNamespace(id=channel_id, parent_id=parent_id),
                        content="BLOCKED", components=(), embeds=(), delete=mock.AsyncMock(),
                    )
                    await subject.on_message(message)
                    self.assertEqual(message.delete.await_count, int(expected))
            subject._message_filter_groups[10]["second"] = {
                "phrases": ["blocked"], "mode": "all", "channels": [],
            }
            message.delete.reset_mock()
            await subject.on_message(message)
            message.delete.assert_awaited_once()

    async def test_group_configuration_lifecycle_and_failed_save(self):
        with loaded_nhmoderation() as module:
            subject = module.NHModeration(SimpleNamespace(), _operational_support())
            subject._require_private_channel = mock.Mock()
            subject._send_filter_output = mock.AsyncMock()
            subject._mark_operational_recovered = mock.AsyncMock()
            ctx = SimpleNamespace(guild=SimpleNamespace(id=10))
            await subject.nhmod_filter_create.callback(subject, ctx, "Ads")
            await subject.nhmod_filter_mode.callback(subject, ctx, "ADS", "whitelist")
            channel = SimpleNamespace(id=20, guild=ctx.guild)
            with mock.patch.object(module.discord, "CategoryChannel", type("Category", (), {}), create=True):
                await subject.nhmod_filter_channels_add.callback(subject, ctx, "ads", channel)
                self.assertEqual(subject._message_filter_groups[10]["ads"]["channels"], [20])
                await subject.nhmod_filter_channels_remove.callback(subject, ctx, "ads", channel)
            with self.assertRaisesRegex(Exception, "already exists"):
                await subject.nhmod_filter_create.callback(subject, ctx, "ads")
            with mock.patch.object(type(subject.config.guild(ctx.guild)), "set_raw", new=mock.AsyncMock(side_effect=RuntimeError("write failed"))):
                with self.assertRaisesRegex(RuntimeError, "write failed"):
                    await subject.nhmod_filter_mode.callback(subject, ctx, "ads", "blacklist")
            self.assertEqual(subject._message_filter_groups[10]["ads"]["mode"], "whitelist")
            await subject.nhmod_filter_delete.callback(subject, ctx, "ads")
            self.assertEqual(subject._message_filter_groups[10], {})
            self.assertEqual(await subject.config.guild(ctx.guild).get_raw("message_filter_groups"), {})

    async def test_banchart_reads_history_and_sends_shared_chart(self):
        with loaded_nhmoderation() as module:
            subject = object.__new__(module.NHModeration)
            subject._mark_operational_recovered = mock.AsyncMock()
            subject.history = SimpleNamespace(
                status=mock.AsyncMock(
                    return_value=SimpleNamespace(migration_state="complete")
                ),
                get_ban_chart=mock.AsyncMock(
                    return_value=SimpleNamespace(
                        rows=(SimpleNamespace(label=None, moderator_user_id=55, count=3),),
                        other_count=0,
                        total_count=3,
                    )
                )
            )
            guild = SimpleNamespace(
                id=10,
                name="Test guild",
                get_member=lambda user_id: SimpleNamespace(display_name="Moderator"),
            )
            for arguments, days, amount, automation in (
                ("", 30, 10, False),
                ("7 5", 7, 5, False),
                ("all 15 --automation", None, 15, True),
            ):
                with self.subTest(arguments=arguments), mock.patch.object(module, "render_ranked_donut_chart") as render:
                    ctx = SimpleNamespace(bot=SimpleNamespace(), guild=guild, channel=object(), send=mock.AsyncMock())
                    subject.history.get_ban_chart.reset_mock()
                    subject._mark_operational_recovered.reset_mock()
                    before = datetime.now(timezone.utc)
                    await subject.banchart(ctx, arguments=arguments)

                    subject.history.get_ban_chart.assert_awaited_once()
                    query = subject.history.get_ban_chart.await_args.args[0]
                    self.assertEqual(query.guild_id, 10)
                    self.assertEqual(query.amount, amount)
                    self.assertEqual(query.include_automation, automation)
                    if days is None:
                        self.assertIsNone(query.since)
                    else:
                        self.assertLessEqual(before, query.since + timedelta(days=days))
                        self.assertLessEqual(query.since + timedelta(days=days), datetime.now(timezone.utc))
                    render.assert_called_once()
                    ctx.send.assert_awaited_once()
                    self.assertIs(ctx.send.await_args.kwargs["file"], render.return_value)
                    subject._mark_operational_recovered.assert_awaited_once_with(guild, "banchart")

    async def test_invalid_banchart_arguments_stop_before_querying_history(self):
        with loaded_nhmoderation() as module:
            subject = object.__new__(module.NHModeration)
            subject.history = SimpleNamespace(
                status=mock.AsyncMock(return_value=SimpleNamespace(migration_state="complete")),
                get_ban_chart=mock.AsyncMock(),
            )
            ctx = SimpleNamespace(guild=SimpleNamespace(id=10))
            for arguments, detail in (("30 10 --source", "--source"), ("0", "Days"), ("30 21", "Amount")):
                with self.subTest(arguments=arguments), self.assertRaisesRegex(module.commands.UserFeedbackCheckFailure, detail):
                    await subject.banchart(ctx, arguments=arguments)
            subject.history.get_ban_chart.assert_not_awaited()

    async def test_banchart_rejects_running_and_pending_migrations(self):
        with loaded_nhmoderation() as module:
            for state, expected in (
                (
                    "running",
                    "Initial migration is running, try banchart again when it finishes",
                ),
                (
                    "pending",
                    "Run `!nhmod migrate run` before using banchart",
                ),
            ):
                with self.subTest(state=state):
                    subject = object.__new__(module.NHModeration)
                    subject._mark_operational_recovered = mock.AsyncMock()
                    subject.history = SimpleNamespace(
                        status=mock.AsyncMock(
                            return_value=SimpleNamespace(migration_state=state)
                        ),
                        get_ban_chart=mock.AsyncMock(
                            return_value=SimpleNamespace(
                                rows=(
                                    SimpleNamespace(
                                        label=None, moderator_user_id=55, count=3
                                    ),
                                ),
                                other_count=0,
                                total_count=3,
                            )
                        ),
                    )
                    ctx = SimpleNamespace(
                        bot=SimpleNamespace(),
                        guild=SimpleNamespace(id=10, name="Test guild"),
                        channel=object(),
                        clean_prefix="!",
                        send=mock.AsyncMock(),
                    )

                    await module.NHModeration.banchart.callback(subject, ctx)

                    self.assertEqual(ctx.send.await_args.args[0], expected)
                    self.assertNotIn("file", ctx.send.await_args.kwargs)
                    subject.history.get_ban_chart.assert_not_awaited()

    async def test_migrate_plan_reports_cached_source_and_command_readiness(self):
        with loaded_nhmoderation() as module:
            subject = object.__new__(module.NHModeration)
            subject._require_private_channel = mock.Mock()
            subject._mark_operational_recovered = mock.AsyncMock()
            subject.history = SimpleNamespace(
                status=mock.AsyncMock(
                    return_value=SimpleNamespace(migration_state="running")
                )
            )
            subject.bot = SimpleNamespace(
                get_command=mock.Mock(
                    return_value=SimpleNamespace(cog=SimpleNamespace(qualified_name="OtherCog"))
                )
            )
            guild = SimpleNamespace(
                id=10,
                me=SimpleNamespace(
                    guild_permissions=SimpleNamespace(
                        view_audit_log=False,
                        ban_members=True,
                    )
                ),
            )
            ctx = moderator_context(guild=guild, send=mock.AsyncMock())

            with mock.patch.object(module.modlog, "get_all_cases", None, create=True):
                await module.NHModeration.nhmod_migrate_plan.callback(subject, ctx)

            self.assertEqual(
                ctx.send.await_args.args[0],
                "\n".join(
                    (
                        "Migration: running",
                        "Database: ready",
                        "Discord audit history: missing View Audit Log",
                        "Active ban snapshot: ready",
                        "Red ModLog: unavailable",
                        "BanChart command: conflict with OtherCog",
                    )
                ),
            )
            subject._mark_operational_recovered.assert_awaited_once_with(
                guild,
                "nhmod migrate plan",
            )

    async def test_migrate_run_reports_when_initial_import_is_already_complete(self):
        with loaded_nhmoderation() as module:
            subject = object.__new__(module.NHModeration)
            subject._require_private_channel = mock.Mock()
            subject._mark_operational_recovered = mock.AsyncMock()
            subject.history = SimpleNamespace(
                status=mock.AsyncMock(
                    return_value=SimpleNamespace(migration_state="complete")
                )
            )
            subject._run_sync = mock.AsyncMock()
            ctx = moderator_context(
                guild=SimpleNamespace(id=10),
                send=mock.AsyncMock(),
            )

            await module.NHModeration.nhmod_migrate_run.callback(subject, ctx)

            subject._run_sync.assert_not_awaited()
            self.assertEqual(
                ctx.send.await_args.args[0],
                "Initial migration is already complete",
            )
            subject._mark_operational_recovered.assert_awaited_once_with(
                ctx.guild,
                "nhmod migrate run",
            )

    async def test_migrate_run_acknowledges_start_before_waiting_for_import(self):
        with loaded_nhmoderation() as module:
            subject = object.__new__(module.NHModeration)
            subject._require_private_channel = mock.Mock()
            subject._mark_operational_recovered = mock.AsyncMock()
            subject.history = SimpleNamespace(
                status=mock.AsyncMock(
                    return_value=SimpleNamespace(migration_state="pending")
                )
            )
            import_started = asyncio.Event()
            finish_import = asyncio.Event()

            async def run_sync(*_args):
                import_started.set()
                await finish_import.wait()
                return SimpleNamespace(inserted_observations=4)

            subject._run_sync = mock.AsyncMock(side_effect=run_sync)
            ctx = moderator_context(
                guild=SimpleNamespace(id=10),
                send=mock.AsyncMock(),
            )

            task = asyncio.create_task(
                module.NHModeration.nhmod_migrate_run.callback(subject, ctx)
            )
            try:
                await asyncio.wait_for(import_started.wait(), timeout=1)
                self.assertEqual(ctx.send.await_count, 1)
                self.assertEqual(
                    ctx.send.await_args.args[0],
                    "Migration started, I'll post the result here when it's done",
                )
            finally:
                finish_import.set()
                await task

            self.assertEqual(ctx.send.await_count, 2)
            self.assertEqual(
                ctx.send.await_args_list[1].args[0],
                "Migration complete, imported 4 new observations",
            )

    async def test_status_shows_discord_timestamps_and_omits_the_historical_gap(self):
        with loaded_nhmoderation() as module:
            subject = object.__new__(module.NHModeration)
            subject._require_private_channel = mock.Mock()
            subject._sync_tasks = {}
            subject._mark_operational_recovered = mock.AsyncMock()
            subject.history = SimpleNamespace(
                status=mock.AsyncMock(
                    return_value=SimpleNamespace(
                        migration_state="complete",
                        last_sync_at=module.datetime.fromtimestamp(1800000000, module.timezone.utc),
                        last_reconciliation_at=None,
                        historical_gap=True,
                    )
                )
            )
            ctx = moderator_context(
                guild=SimpleNamespace(id=10),
                send=mock.AsyncMock(),
            )

            class Embed:
                def __init__(self, **_kwargs):
                    self.fields = []

                def add_field(self, *, name, value, inline):
                    self.fields.append(
                        SimpleNamespace(name=name, value=value, inline=inline)
                    )

            with mock.patch.object(module.discord, "Embed", Embed):
                await module.NHModeration.nhmod_status.callback(subject, ctx)

            embed = ctx.send.await_args.kwargs["embed"]
            fields = {field.name: field.value for field in embed.fields}
            self.assertNotIn("Historical coverage gap", fields)
            self.assertEqual(fields["Last sync"], "<t:1800000000:f>")
            self.assertEqual(fields["Last weekly reconciliation"], "never")
            self.assertRegex(fields["Next weekly reconciliation"], r"^<t:\d+:f>$")
            subject._mark_operational_recovered.assert_awaited_once_with(
                ctx.guild,
                "nhmod status",
            )

    async def test_successful_migration_sync_and_repair_recover_command_failures(self):
        with loaded_nhmoderation() as module:
            subject = object.__new__(module.NHModeration)
            subject._require_private_channel = mock.Mock()
            subject._mark_operational_recovered = mock.AsyncMock()
            subject._run_sync = mock.AsyncMock(
                return_value=SimpleNamespace(inserted_observations=2)
            )
            subject.history = SimpleNamespace(
                status=mock.AsyncMock(
                    return_value=SimpleNamespace(migration_state="pending")
                )
            )
            ctx = moderator_context(
                guild=SimpleNamespace(id=10),
                clean_prefix="!",
                send=mock.AsyncMock(),
            )

            await module.NHModeration.nhmod_migrate_run.callback(subject, ctx)
            await module.NHModeration.nhmod_sync.callback(subject, ctx)
            await module.NHModeration.nhmod_repair.callback(
                subject,
                ctx,
                confirmation="confirm",
            )

            self.assertEqual(
                subject._mark_operational_recovered.await_args_list,
                [
                    mock.call(ctx.guild, "nhmod migrate run"),
                    mock.call(ctx.guild, "nhmod sync"),
                    mock.call(ctx.guild, "nhmod repair"),
                ],
            )

    async def test_unexpected_command_error_is_reported_and_acknowledged(self):
        with loaded_nhmoderation() as module:
            subject = object.__new__(module.NHModeration)
            subject.report_operational_error = mock.AsyncMock()
            ctx = SimpleNamespace(
                bot=SimpleNamespace(),
                guild=SimpleNamespace(id=10),
                channel=SimpleNamespace(id=20),
                message=SimpleNamespace(id=30),
                command=SimpleNamespace(qualified_name="banchart"),
                send=mock.AsyncMock(),
            )
            error = RuntimeError("render failed")

            await module.NHModeration.cog_command_error(subject, ctx, error)

            subject.report_operational_error.assert_awaited_once()
            ctx.send.assert_awaited_once()
            self.assertEqual(
                ctx.send.await_args.args[0],
                "Something went wrong while running this command and the error was logged",
            )

    async def test_denied_ban_jokes_only_for_a_local_check_with_a_target(self):
        class CheckFailure(Exception):
            pass

        with loaded_nhmoderation() as module, mock.patch.multiple(
            module.commands, CheckFailure=CheckFailure, MissingRequiredArgument=ValueError, create=True,
        ):
            subject = object.__new__(module.NHModeration)
            subject.denial_cooldown = mock.Mock(update_rate_limit=mock.Mock(return_value=None))
            ctx = SimpleNamespace(
                bot=SimpleNamespace(), guild=SimpleNamespace(id=10), channel=SimpleNamespace(id=20),
                author=SimpleNamespace(id=125000000000000001), command=SimpleNamespace(qualified_name="ban"),
                permissions=SimpleNamespace(manage_messages=False), send=mock.AsyncMock(),
                view=SimpleNamespace(buffer="!ban <@125000000000000002> private note", index=4),
            )
            await subject.cog_command_error(ctx, CheckFailure("The global check functions for command ban failed."))
            ctx.send.assert_not_awaited()
            await subject.cog_command_error(ctx, CheckFailure("The check functions for command ban failed."))
            ctx.send.assert_awaited_once()
            replies = module.removal_commands.message_variants("nhmoderation.cases.denied_target.ban")
            self.assertIn(ctx.send.await_args.args[0], replies)
            subject.denial_cooldown.update_rate_limit.assert_called_once_with(ctx)

    async def test_permission_check_failure_returns_user_feedback(self):
        class CheckFailure(Exception):
            pass

        with loaded_nhmoderation() as module:
            subject = object.__new__(module.NHModeration)
            subject.report_operational_error = mock.AsyncMock()
            ctx = SimpleNamespace(
                bot=SimpleNamespace(),
                guild=SimpleNamespace(id=10),
                channel=SimpleNamespace(id=20),
                message=SimpleNamespace(id=30),
                command=SimpleNamespace(qualified_name="nhmod migrate run"),
                send=mock.AsyncMock(),
            )

            with mock.patch.object(
                module.commands,
                "CheckFailure",
                CheckFailure,
                create=True,
            ):
                await module.NHModeration.cog_command_error(
                    subject,
                    ctx,
                    CheckFailure(),
                )

            subject.report_operational_error.assert_not_awaited()
            self.assertEqual(
                ctx.send.await_args.args[0],
                "You do not have permission to use this command",
            )

    async def test_expected_command_error_is_sent_to_the_user(self):
        class CheckFailure(Exception):
            pass

        class UserFeedbackCheckFailure(CheckFailure):
            pass

        with loaded_nhmoderation() as module:
            subject = object.__new__(module.NHModeration)
            subject.report_operational_error = mock.AsyncMock()
            bot = SimpleNamespace(on_command_error=mock.AsyncMock())
            ctx = SimpleNamespace(
                bot=bot,
                guild=SimpleNamespace(id=10),
                channel=SimpleNamespace(id=20),
                message=SimpleNamespace(id=30),
                command=SimpleNamespace(qualified_name="nhmod repair"),
                send=mock.AsyncMock(),
            )
            error = UserFeedbackCheckFailure("Run this command in a private channel")

            with (
                mock.patch.object(
                    module.commands,
                    "CheckFailure",
                    CheckFailure,
                    create=True,
                ),
                mock.patch.object(
                    module.commands,
                    "UserFeedbackCheckFailure",
                    UserFeedbackCheckFailure,
                ),
            ):
                await module.NHModeration.cog_command_error(subject, ctx, error)

            bot.on_command_error.assert_not_awaited()
            subject.report_operational_error.assert_not_awaited()
            self.assertEqual(
                ctx.send.await_args.args[0],
                "Run this command in a private channel",
            )

    async def test_operational_error_is_written_to_python_logger(self):
        with loaded_nhmoderation() as module:
            subject = object.__new__(module.NHModeration)
            subject._operational_errors = SimpleNamespace(
                report=mock.AsyncMock(return_value=object())
            )
            error = RuntimeError("sync failed")

            with mock.patch.object(module.log, "error") as logger:
                result = await module.NHModeration.report_operational_error(
                    subject,
                    guild_id=10,
                    action="weekly reconciliation",
                    error=error,
                )

            self.assertIsNotNone(result)
            logger.assert_called_once()
            self.assertEqual(logger.call_args.kwargs["exc_info"][1], error)

    async def test_successful_startup_sync_marks_prior_failures_recovered(self):
        with loaded_nhmoderation() as module:
            subject = object.__new__(module.NHModeration)
            guild = SimpleNamespace(id=10)
            subject.bot = SimpleNamespace(
                wait_until_red_ready=mock.AsyncMock(),
                guilds=(guild,),
                get_cog=lambda name: None,
            )
            subject.history = SimpleNamespace(
                status=mock.AsyncMock(
                    return_value=SimpleNamespace(migration_state="complete")
                )
            )
            subject._run_sync = mock.AsyncMock()
            subject._operational_errors = SimpleNamespace(
                mark_action_recovered=mock.AsyncMock(return_value=1)
            )

            subject.notices = module.ChannelNotices(subject.bot, None)
            subject._maintain_roles = mock.AsyncMock()
            await module.NHModeration._startup_catchup(subject)
            subject._maintain_roles.assert_awaited_once_with(guild)

            subject._operational_errors.mark_action_recovered.assert_awaited_once_with(
                guild_id=10,
                source="NHModeration",
                action="startup sync",
            )

    async def test_ready_event_runs_debounced_incremental_catchup(self):
        with loaded_nhmoderation() as module:
            subject = object.__new__(module.NHModeration)
            guild = SimpleNamespace(id=10)
            subject.bot = SimpleNamespace(guilds=(guild,))
            subject.history = SimpleNamespace(
                status=mock.AsyncMock(
                    return_value=SimpleNamespace(migration_state="complete")
                )
            )
            subject._run_sync = mock.AsyncMock()
            subject._operational_errors = SimpleNamespace(
                mark_action_recovered=mock.AsyncMock(return_value=0)
            )
            subject._gateway_catchup_task = None
            subject.sanctions = SimpleNamespace(recover_returns=mock.AsyncMock())
            subject._maintain_roles = mock.AsyncMock()

            with mock.patch.object(module.asyncio, "sleep", new=mock.AsyncMock()):
                await module.NHModeration.on_ready(subject)
                await subject._gateway_catchup_task
            subject.sanctions.recover_returns.assert_awaited_once_with(guild, "voicemute")
            subject._maintain_roles.assert_awaited_once_with(guild)

            subject._run_sync.assert_awaited_once_with(
                guild,
                module.SyncMode.INCREMENTAL,
            )
            subject._operational_errors.mark_action_recovered.assert_awaited_once_with(
                guild_id=10,
                source="NHModeration",
                action="gateway catch-up",
            )

    async def test_cog_unload_cancels_and_awaits_every_owned_task(self):
        with loaded_nhmoderation() as module:
            subject = object.__new__(module.NHModeration)
            subject.history = mock.Mock()
            subject.audit = SimpleNamespace(stop_delivery=mock.AsyncMock())
            subject.reports = mock.AsyncMock()
            subject.sanctions = mock.Mock()
            review_view = subject._reaction_review_view = mock.Mock()
            subject._expiry_task = None
            subject.bot = SimpleNamespace()
            subject.notices = module.ChannelNotices(subject.bot, None)
            started = asyncio.Event()
            finished = asyncio.Event()

            async def work():
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    finished.set()

            scheduler = asyncio.create_task(work())
            cleanup = asyncio.create_task(work())
            startup = asyncio.create_task(work())
            gateway_catchup = asyncio.create_task(work())
            invite_refresh = asyncio.create_task(work())
            sync = asyncio.create_task(work())
            await started.wait()
            subject._scheduler_task = scheduler
            subject._reaction_cleanup_task = cleanup
            subject._startup_task = startup
            subject._gateway_catchup_task = gateway_catchup
            subject._audit_invites_task = invite_refresh
            subject._sync_tasks = {10: sync}
            subject._gallery_waiters = {asyncio.create_task(work())}

            await module.NHModeration.cog_unload(subject)

            review_view.stop.assert_called_once_with()
            self.assertTrue(finished.is_set())
            self.assertTrue(
                all(
                    task.done()
                    for task in (scheduler, cleanup, startup, gateway_catchup, invite_refresh, sync)
                )
            )
            self.assertEqual(subject._sync_tasks, {})
            self.assertTrue(all(task.cancelled() for task in subject._gallery_waiters))
            self.assertIsNone(subject._scheduler_task)
            self.assertIsNone(subject._reaction_cleanup_task)
            self.assertIsNone(subject._startup_task)
            self.assertIsNone(subject._gateway_catchup_task)
            self.assertIsNone(subject._audit_invites_task)

    async def test_shared_reporting_owns_guild_error_cleanup(self):
        with loaded_nhmoderation() as module:
            support = _operational_support()
            subject = module.NHModeration(SimpleNamespace(wait_until_red_ready=asyncio.Event().wait), support)

            self.assertIs(subject._operational_errors, support.operational_errors)
            subject.history.initialize = mock.AsyncMock()
            subject.history.pending_role_batches = mock.AsyncMock(return_value={})
            subject.history.delete_guild_data = mock.AsyncMock()
            subject.reports.delete_guild = mock.AsyncMock()
            subject._weekly_scheduler = mock.AsyncMock()
            subject._startup_catchup = mock.AsyncMock()
            await subject.cog_load()
            try:
                await subject.on_guild_remove(SimpleNamespace(id=10))
                subject.reports.delete_guild.assert_awaited_once_with(10)
                support.operational_errors.delete_guild.assert_not_awaited()
            finally:
                await subject.cog_unload()

    async def test_moderation_store_initialize_drops_legacy_operational_failures_table(self):
        with loaded_nhmoderation() as module:
            with TemporaryDirectory() as directory:
                db_path = Path(directory) / "moderation.sqlite"
                with closing(sqlite3.connect(db_path)) as conn, conn:
                    conn.execute(
                        "CREATE TABLE operational_failures (failure_id INTEGER PRIMARY KEY)"
                    )
                history = module.NHModerationHistory(db_path)
                await history.initialize()
                with closing(sqlite3.connect(db_path)) as conn:
                    row = conn.execute(
                        """SELECT name FROM sqlite_master
                           WHERE type = 'table' AND name = 'operational_failures'"""
                    ).fetchone()
                self.assertIsNone(row)
