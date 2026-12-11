import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from tests.storage_loader import load_shared_storage

ROOT_PACKAGE_NAME = "nhmisc_forum_autopin_test_root"
PACKAGE_NAME = f"{ROOT_PACKAGE_NAME}.nhmisc"
ROOT_PACKAGE_PATH = Path(__file__).parents[1] / "NHCogs"
PACKAGE_PATH = ROOT_PACKAGE_PATH / "nhmisc"


class UserFeedbackCheckFailure(Exception):
    pass


class FakeCommand:
    def __init__(self, callback, parent=None, **attrs):
        self.callback = callback
        self.parent = parent
        self.attrs = attrs

    def command(self, **attrs):
        return lambda callback: FakeCommand(callback, parent=self, **attrs)

    def group(self, **attrs):
        return lambda callback: FakeCommand(callback, parent=self, **attrs)

    async def can_run(self, ctx):
        return await _can_run(self, ctx)


async def _can_run(command, ctx):
    while command is not None:
        callback = command.callback
        direct_permissions = _installed_direct_permissions(callback)
        if direct_permissions is not None and not _passes_permissions(
            ctx, direct_permissions
        ):
            return False
        mod_permissions = getattr(callback, "mod_or_permissions", None)
        if mod_permissions is not None and not _passes_permissions(
            ctx,
            mod_permissions,
            "is_red_mod",
            "is_red_admin",
        ):
            return False
        admin_permissions = getattr(callback, "admin_or_permissions", None)
        if admin_permissions is not None and not _passes_permissions(
            ctx,
            admin_permissions,
            "is_red_admin",
        ):
            return False
        command = getattr(command, "parent", None)
    return True


def _installed_direct_permissions(callback):
    for name in ("has_permissions", "direct_permissions", "required_permissions"):
        payload = getattr(callback, name, None)
        if payload is not None:
            return payload
    return None


def _passes_permissions(ctx, permissions, *privilege_flags):
    if any(getattr(ctx, flag, False) for flag in privilege_flags):
        return True
    guild_permissions = ctx.author.guild_permissions
    return all(
        getattr(guild_permissions, name, False) is required
        for name, required in permissions.items()
    )


def _tag_permissions(*names, permissions):
    def decorator(target):
        callback = target.callback if isinstance(target, FakeCommand) else target
        for name in names:
            setattr(callback, name, permissions)
        return target

    return decorator


def _tag(name, value=True):
    def decorator(target):
        callback = target.callback if isinstance(target, FakeCommand) else target
        setattr(callback, name, value)
        return target

    return decorator


def _command(**attrs):
    return lambda callback: FakeCommand(callback, **attrs)


class FakeCog:
    @staticmethod
    def listener(event_name=None):
        return _tag("listener_event", event_name)


class FakeTextChannel:
    def __init__(self, channel_id=555, *, public=False):
        self.id = channel_id
        self.mention = f"<#{channel_id}>"
        self.public = public
        self.sent = []
        self.allowed_mentions = []

    def permissions_for(self, _target):
        return types.SimpleNamespace(view_channel=self.public)

    async def send(self, content, allowed_mentions=None):
        self.sent.append(content)
        self.allowed_mentions.append(allowed_mentions)
        return types.SimpleNamespace(id=1)


class FakeForumChannel:
    def __init__(self, channel_id, *, guild=None, permissions=None, name="forum"):
        self.id = channel_id
        self.name = name
        self.guild = guild
        self.mention = f"<#{channel_id}>"
        self._permissions = permissions

    def permissions_for(self, target):
        return self._permissions


ALLOWED_MENTIONS_NONE = object()


def load_nhmisc_modules():
    load_shared_storage()
    discord = types.ModuleType("discord")
    discord.HTTPException = type("HTTPException", (Exception,), {})
    # Mirror the real discord.py hierarchy so except ordering is exercised.
    discord.Forbidden = type("Forbidden", (discord.HTTPException,), {})
    discord.NotFound = type("NotFound", (discord.HTTPException,), {})
    discord.File = object
    discord.AllowedMentions = types.SimpleNamespace(
        none=lambda: ALLOWED_MENTIONS_NONE
    )
    discord.MessageType = types.SimpleNamespace(default=0, reply=1)
    discord.Color = types.SimpleNamespace(
        blue=lambda: 0, green=lambda: 0, orange=lambda: 0, red=lambda: 0
    )
    discord.Embed = object
    discord.TextChannel = FakeTextChannel
    discord.ForumChannel = FakeForumChannel

    commands = types.ModuleType("redbot.core.commands")
    commands.Cog = FakeCog
    commands.Context = object
    commands.UserFeedbackCheckFailure = UserFeedbackCheckFailure
    commands.BucketType = types.SimpleNamespace(user="user", guild="guild")
    commands.command = _command
    commands.group = _command
    commands.guild_only = lambda: _tag("guild_only")
    commands.admin_or_permissions = lambda **permissions: _tag(
        "admin_or_permissions", permissions
    )
    commands.mod_or_permissions = lambda **permissions: _tag(
        "mod_or_permissions", permissions
    )
    commands.has_permissions = lambda **permissions: _tag_permissions(
        "has_permissions",
        "required_permissions",
        permissions=permissions,
    )
    commands.cooldown = lambda rate, per, bucket: _tag(
        "cooldown", (rate, per, bucket)
    )

    class FakeConfig:
        @staticmethod
        def get_conf(*args, **kwargs):
            raise AssertionError("Config should not be constructed in unit tests")

    redbot = types.ModuleType("redbot")
    core = types.ModuleType("redbot.core")
    core.Config = FakeConfig
    core.commands = commands
    data_manager = types.ModuleType("redbot.core.data_manager")
    data_manager.cog_data_path = lambda cog: Path(".")

    root_package = types.ModuleType(ROOT_PACKAGE_NAME)
    root_package.__path__ = [str(ROOT_PACKAGE_PATH)]
    package = types.ModuleType(PACKAGE_NAME)
    package.__path__ = [str(PACKAGE_PATH)]
    module_names = (
        "discord",
        "redbot",
        "redbot.core",
        "redbot.core.commands",
        "redbot.core.data_manager",
        ROOT_PACKAGE_NAME,
        PACKAGE_NAME,
        f"{PACKAGE_NAME}.nhmisc",
        f"{PACKAGE_NAME}.forum_autopin",
    )
    previous = {name: sys.modules.get(name) for name in module_names}
    sys.modules.update(
        {
            "discord": discord,
            "redbot": redbot,
            "redbot.core": core,
            "redbot.core.commands": commands,
            "redbot.core.data_manager": data_manager,
            ROOT_PACKAGE_NAME: root_package,
            PACKAGE_NAME: package,
        }
    )
    try:
        qualified_name = f"{PACKAGE_NAME}.nhmisc"
        spec = importlib.util.spec_from_file_location(
            qualified_name, PACKAGE_PATH / "nhmisc.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[qualified_name] = module
        spec.loader.exec_module(module)
        return module, sys.modules[f"{PACKAGE_NAME}.forum_autopin"], discord
    finally:
        for name, old_module in previous.items():
            if old_module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_module


nhmisc, forum_autopin, discord = load_nhmisc_modules()


def make_permissions(
    *, view_channel=True, read_message_history=True, pin_messages=True
):
    return types.SimpleNamespace(
        view_channel=view_channel,
        read_message_history=read_message_history,
        pin_messages=pin_messages,
    )


class FakeConfigValue:
    def __init__(self, store, key):
        self._store = store
        self._key = key

    async def __call__(self):
        return self._store[self._key]

    async def set(self, value):
        self._store[self._key] = value

    async def clear(self):
        self._store[self._key] = None


class FakeGuildConfig:
    def __init__(self, store):
        self._store = store

    def __getattr__(self, name):
        return FakeConfigValue(self._store, name)


class FakeConfigRoot:
    def __init__(self):
        self.stores = {}
        self.defaults = {"forum_autopin_channel_ids": [], "alert_channel": None}

    def register_guild(self, **defaults):
        self.defaults.update(defaults)

    def register_global(self, **defaults):
        if not hasattr(self, "global_values"):
            self.global_values = {}
        for key, value in defaults.items():
            self.global_values.setdefault(key, value)
            setattr(self, key, FakeConfigValue(self.global_values, key))

    def store_for(self, guild):
        return self.stores.setdefault(
            guild.id, self.defaults.copy()
        )

    def guild(self, guild):
        return FakeGuildConfig(self.store_for(guild))

    def guild_from_id(self, guild_id):
        return self.guild(types.SimpleNamespace(id=guild_id))

    async def all(self):
        return dict(getattr(self, "global_values", {}))

    async def all_guilds(self):
        return self.stores


_TEMP_SUPPORT_DIRS: list[tempfile.TemporaryDirectory] = []


def make_support(
    bot, config, data_path=None, *, module=nhmisc, error_config=None
):
    if data_path is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="nhcogs-support-test-")
        _TEMP_SUPPORT_DIRS.append(temp_dir)
        data_path = Path(temp_dir.name)
    namespace = module.OperationalSupport.__init__.__globals__
    error_config = error_config if error_config is not None else FakeConfigRoot()
    with (
        mock.patch.object(
            namespace["Config"], "get_conf",
            side_effect=lambda *_args, **kwargs: (
                config if kwargs.get("cog_name") == "NHMisc" else error_config
            ),
        ),
        mock.patch.dict(namespace, {"cog_data_path": lambda **_kwargs: data_path}),
        mock.patch.object(
            config, "register_guild", getattr(config, "register_guild", mock.Mock()), create=True
        ),
    ):
        return module.OperationalSupport(bot)


class AlertRecorder:
    """Stands in for the cog's alert-channel transport."""

    def __init__(self, *, delivered=True):
        self.messages = []
        self.pings = []
        self.delivered = delivered

    async def __call__(self, guild, content, *, ping=False):
        self.messages.append(content)
        self.pings.append(ping)
        return self.delivered


class FakeGuild:
    def __init__(self, guild_id=123):
        self.id = guild_id
        self.me = object()
        self.default_role = object()
        self.channels = {}

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)


class FakeThread:
    def __init__(self, guild, parent_id, *, thread_id=777, results=()):
        self.id = thread_id
        self.guild = guild
        self.parent_id = parent_id
        self._results = list(results)
        self.fetch_calls = 0

    async def fetch_message(self, message_id):
        self.fetch_calls += 1
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class FakeMessage:
    def __init__(self, *, pin_error=None):
        self.pin_error = pin_error
        self.pin_reasons = []

    async def pin(self, reason=None):
        self.pin_reasons.append(reason)
        if self.pin_error is not None:
            raise self.pin_error


def make_service(*, alerts=None):
    config = FakeConfigRoot()
    alerts = alerts if alerts is not None else AlertRecorder()
    service = forum_autopin.ForumAutopinService(config, bot=types.SimpleNamespace(), alert_sender=alerts)
    return service, config, alerts


def make_context(guild):
    return types.SimpleNamespace(
        guild=guild,
        bot=types.SimpleNamespace(),
        author=types.SimpleNamespace(id=999),
        send=mock.AsyncMock(),
    )


class ForumAutopinCommandTests(unittest.IsolatedAsyncioTestCase):
    def make_cog(self):
        cog = object.__new__(nhmisc.NHMisc)
        cog.bot = types.SimpleNamespace(guilds=[], get_channel=lambda _id: None)
        cog.config = FakeConfigRoot()
        cog._support = make_support(cog.bot, cog.config)
        cog._forum_autopin = forum_autopin.ForumAutopinService(
            cog.config, bot=cog.bot, alert_sender=AlertRecorder()
        )
        return cog

    async def test_group_rejects_members_without_manage_messages(self):
        command = nhmisc.NHMisc.nhmisc_forumautopin
        denied = types.SimpleNamespace(
            author=types.SimpleNamespace(
                guild_permissions=types.SimpleNamespace(manage_messages=False)
            )
        )
        allowed = types.SimpleNamespace(
            author=types.SimpleNamespace(
                guild_permissions=types.SimpleNamespace(manage_messages=True)
            )
        )

        self.assertFalse(await command.can_run(denied))
        self.assertTrue(await command.can_run(allowed))
        child = nhmisc.NHMisc.nhmisc_forumautopin_add
        self.assertIs(child.parent, command)
        self.assertFalse(await child.can_run(denied))
        self.assertTrue(await child.can_run(allowed))

    async def test_add_rejects_forum_without_pin_messages_permission(self):
        cog = self.make_cog()
        guild = FakeGuild()
        forum = FakeForumChannel(
            42, guild=guild, permissions=make_permissions(pin_messages=False)
        )
        ctx = make_context(guild)

        with self.assertRaises(UserFeedbackCheckFailure) as caught:
            await nhmisc.NHMisc.nhmisc_forumautopin_add.callback(cog, ctx, forum)

        self.assertIn("Pin Messages", str(caught.exception))
        self.assertEqual(cog.config.store_for(guild)["forum_autopin_channel_ids"], [])

    async def test_add_rejects_forum_without_read_message_history(self):
        cog = self.make_cog()
        guild = FakeGuild()
        forum = FakeForumChannel(
            42, guild=guild, permissions=make_permissions(read_message_history=False)
        )
        ctx = make_context(guild)

        with self.assertRaises(UserFeedbackCheckFailure) as caught:
            await nhmisc.NHMisc.nhmisc_forumautopin_add.callback(cog, ctx, forum)

        self.assertIn("Read Message History", str(caught.exception))

    async def test_add_stores_forum_and_is_idempotent(self):
        cog = self.make_cog()
        guild = FakeGuild()
        forum = FakeForumChannel(42, guild=guild, permissions=make_permissions())
        ctx = make_context(guild)

        await nhmisc.NHMisc.nhmisc_forumautopin_add.callback(cog, ctx, forum)
        self.assertEqual(
            cog.config.store_for(guild)["forum_autopin_channel_ids"], [42]
        )
        self.assertEqual(
            ctx.send.await_args_list[-1].args[0],
            "Forum autopin is now enabled for <#42>",
        )

        await nhmisc.NHMisc.nhmisc_forumautopin_add.callback(cog, ctx, forum)
        self.assertEqual(
            cog.config.store_for(guild)["forum_autopin_channel_ids"], [42]
        )
        self.assertEqual(
            ctx.send.await_args_list[-1].args[0],
            "Forum autopin is already enabled for <#42>",
        )

    async def test_remove_deletes_only_the_requested_forum(self):
        cog = self.make_cog()
        guild = FakeGuild()
        cog.config.store_for(guild)["forum_autopin_channel_ids"] = [11, 42]
        forum = FakeForumChannel(42, guild=guild, permissions=make_permissions())
        ctx = make_context(guild)

        await nhmisc.NHMisc.nhmisc_forumautopin_remove.callback(cog, ctx, forum)

        self.assertEqual(
            cog.config.store_for(guild)["forum_autopin_channel_ids"], [11]
        )
        self.assertEqual(
            ctx.send.await_args_list[-1].args[0],
            "Forum autopin is disabled for <#42>",
        )

    async def test_remove_reports_forum_that_was_not_configured(self):
        cog = self.make_cog()
        guild = FakeGuild()
        forum = FakeForumChannel(42, guild=guild, permissions=make_permissions())
        ctx = make_context(guild)

        await nhmisc.NHMisc.nhmisc_forumautopin_remove.callback(cog, ctx, forum)

        self.assertEqual(
            ctx.send.await_args_list[-1].args[0],
            "Forum autopin is not enabled for <#42>",
        )

    async def test_list_reports_when_nothing_is_configured(self):
        cog = self.make_cog()
        ctx = make_context(FakeGuild())

        await nhmisc.NHMisc.nhmisc_forumautopin_list.callback(cog, ctx)

        self.assertEqual(
            ctx.send.await_args.args[0],
            "No forums are configured for automatic starter-message pinning",
        )

    async def test_send_guild_alert_reports_missing_alert_channel(self):
        cog = self.make_cog()
        guild = FakeGuild()

        self.assertFalse(await cog._send_guild_alert(guild, "anything"))

        alert_channel = FakeTextChannel()
        guild.channels[alert_channel.id] = alert_channel
        await cog._support.log_config.guild(guild).alert_channel.set(alert_channel.id)

        self.assertTrue(await cog._send_guild_alert(guild, "delivered"))
        self.assertEqual(alert_channel.sent, ["delivered"])

    async def test_moderation_log_disables_all_mentions(self):
        cog = self.make_cog()
        guild = FakeGuild()
        channel = FakeTextChannel()
        guild.channels[channel.id] = channel
        await cog._support.log_config.guild(guild).moderation_log_channel.set(channel.id)

        self.assertTrue(
            await cog._send_moderation_log(
                guild,
                "Moderator: <@42>; Role: <@&123>",
            )
        )

        allowed_mentions = channel.allowed_mentions[-1]
        self.assertIs(allowed_mentions, ALLOWED_MENTIONS_NONE)

    def test_add_and_remove_use_the_forum_channel_converter(self):
        for callback in (
            nhmisc.NHMisc.nhmisc_forumautopin_add.callback,
            nhmisc.NHMisc.nhmisc_forumautopin_remove.callback,
        ):
            self.assertEqual(
                callback.__annotations__["channel"],
                "ForumChannelConverter",
            )

    async def test_add_names_every_missing_permission(self):
        cog = self.make_cog()
        guild = FakeGuild()
        forum = FakeForumChannel(
            42,
            guild=guild,
            permissions=make_permissions(
                view_channel=False,
                read_message_history=False,
                pin_messages=False,
            ),
        )

        with self.assertRaises(UserFeedbackCheckFailure) as caught:
            await nhmisc.NHMisc.nhmisc_forumautopin_add.callback(
                cog, make_context(guild), forum
            )

        message = str(caught.exception)
        self.assertIn("View Channel", message)
        self.assertIn("Read Message History", message)
        self.assertIn("Pin Messages", message)

    async def test_add_reports_when_permissions_cannot_be_checked(self):
        cog = self.make_cog()
        guild = FakeGuild()
        guild.me = None
        forum = FakeForumChannel(42, guild=guild, permissions=make_permissions())

        with self.assertRaises(UserFeedbackCheckFailure) as caught:
            await nhmisc.NHMisc.nhmisc_forumautopin_add.callback(
                cog, make_context(guild), forum
            )

        self.assertIn("cannot check permissions", str(caught.exception))

    async def test_list_labels_a_media_channel_that_is_not_a_forum_class(self):
        cog = self.make_cog()
        guild = FakeGuild()
        media = types.SimpleNamespace(
            id=16,
            mention="<#16>",
            type=types.SimpleNamespace(value=16, name="media"),
            guild=guild,
        )
        guild.channels[16] = media
        cog.config.store_for(guild)["forum_autopin_channel_ids"] = [16]

        ctx = make_context(guild)
        await nhmisc.NHMisc.nhmisc_forumautopin_list.callback(cog, ctx)

        self.assertIn("<#16>", ctx.send.await_args.args[0])
        self.assertNotIn("Missing forum", ctx.send.await_args.args[0])


class ForumChannelResolutionTests(unittest.IsolatedAsyncioTestCase):
    def context(self, guild, *, fetch_result=None, fetch_error=None):
        async def fetch_channel(_channel_id):
            if fetch_error is not None:
                raise fetch_error
            return fetch_result

        return types.SimpleNamespace(
            guild=guild,
            bot=types.SimpleNamespace(
                get_channel=lambda _channel_id: None,
                fetch_channel=fetch_channel,
            ),
        )

    async def test_mention_and_id_resolve_a_cached_forum(self):
        guild = FakeGuild()
        forum = FakeForumChannel(1303124711202623550, guild=guild, name="areas-of-interest")
        guild.channels[forum.id] = forum
        ctx = self.context(guild)

        for argument in (forum.mention, str(forum.id)):
            channel, failure = await forum_autopin.resolve_forum_channel(ctx, argument)
            self.assertIs(channel, forum)
            self.assertIsNone(failure)

    async def test_channel_url_and_name_resolve_a_cached_forum(self):
        guild = FakeGuild()
        forum = FakeForumChannel(88, guild=guild, name="areas-of-interest")
        guild.channels[88] = forum
        ctx = self.context(guild)

        for argument in (
            f"https://discord.com/channels/{guild.id}/88",
            "areas-of-interest",
            "Areas-Of-Interest",
        ):
            channel, failure = await forum_autopin.resolve_forum_channel(ctx, argument)
            self.assertIs(channel, forum)
            self.assertIsNone(failure)

    async def test_uncached_type_value_is_accepted_after_fetch(self):
        guild = FakeGuild()
        fetched = types.SimpleNamespace(
            id=15,
            mention="<#15>",
            name="topics",
            guild=guild,
            type=types.SimpleNamespace(value=15, name="forum"),
        )
        ctx = self.context(guild, fetch_result=fetched)

        channel, failure = await forum_autopin.resolve_forum_channel(ctx, "15")

        self.assertIs(channel, fetched)
        self.assertIsNone(failure)

    async def test_text_channel_and_thread_are_rejected(self):
        guild = FakeGuild()
        text = FakeTextChannel(7)
        text.guild = guild
        thread = types.SimpleNamespace(
            id=9,
            mention="<#9>",
            guild=guild,
            type=types.SimpleNamespace(value=11, name="public_thread"),
        )
        guild.channels[7] = text
        guild.channels[9] = thread
        ctx = self.context(guild)

        _channel, text_failure = await forum_autopin.resolve_forum_channel(ctx, "<#7>")
        _channel, thread_failure = await forum_autopin.resolve_forum_channel(ctx, "9")

        self.assertIn("<#7> is not a forum channel", text_failure)
        self.assertIn("not a forum channel", thread_failure)
        self.assertIn("not a post", thread_failure)

    async def test_missing_view_channel_is_named_when_fetch_is_forbidden(self):
        guild = FakeGuild()
        ctx = self.context(guild, fetch_error=discord.Forbidden())

        channel, failure = await forum_autopin.resolve_forum_channel(ctx, "42")

        self.assertIsNone(channel)
        self.assertIn("View Channel", failure)

    async def test_wrong_guild_url_is_not_found(self):
        guild = FakeGuild()
        forum = FakeForumChannel(88, guild=guild, name="areas-of-interest")
        guild.channels[88] = forum
        ctx = self.context(guild)

        channel, failure = await forum_autopin.resolve_forum_channel(
            ctx, "https://discord.com/channels/999/88"
        )

        self.assertIsNone(channel)
        self.assertIn("could not find", failure)

    async def test_converter_raises_the_resolution_failure(self):
        guild = FakeGuild()
        text = FakeTextChannel(7)
        text.guild = guild
        guild.channels[7] = text

        with self.assertRaises(UserFeedbackCheckFailure) as caught:
            await forum_autopin.ForumChannelConverter().convert(self.context(guild), "<#7>")

        self.assertIn("is not a forum channel", str(caught.exception))


class ForumAutopinServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_unconfigured_forum_is_ignored_without_fetching(self):
        service, config, _ = make_service()
        guild = FakeGuild()
        config.store_for(guild)["forum_autopin_channel_ids"] = [99]
        thread = FakeThread(guild, parent_id=42)

        await service.handle_thread_create(thread)

        self.assertEqual(thread.fetch_calls, 0)

    async def test_starter_message_is_pinned_with_audit_reason(self):
        service, config, _ = make_service()
        guild = FakeGuild()
        config.store_for(guild)["forum_autopin_channel_ids"] = [42]
        message = FakeMessage()
        thread = FakeThread(guild, parent_id=42, results=[message])

        await service.handle_thread_create(thread)

        self.assertEqual(message.pin_reasons, [forum_autopin.AUDIT_REASON])

    async def test_missing_starter_message_is_retried_once_then_pinned(self):
        service, config, _ = make_service()
        guild = FakeGuild()
        config.store_for(guild)["forum_autopin_channel_ids"] = [42]
        message = FakeMessage()
        thread = FakeThread(
            guild, parent_id=42, results=[discord.NotFound(), message]
        )

        with mock.patch.object(
            forum_autopin.asyncio, "sleep", new=mock.AsyncMock()
        ) as sleep:
            await service.handle_thread_create(thread)

        sleep.assert_awaited_once_with(forum_autopin.RETRY_SECONDS)
        self.assertEqual(thread.fetch_calls, 2)
        self.assertEqual(message.pin_reasons, [forum_autopin.AUDIT_REASON])

    async def test_starter_message_missing_twice_gives_up(self):
        service, config, alerts = make_service()
        guild = FakeGuild()
        config.store_for(guild)["forum_autopin_channel_ids"] = [42]
        thread = FakeThread(
            guild, parent_id=42, results=[discord.NotFound(), discord.NotFound()]
        )

        with mock.patch.object(forum_autopin.asyncio, "sleep", new=mock.AsyncMock()):
            await service.handle_thread_create(thread)

        self.assertEqual(thread.fetch_calls, 2)
        self.assertEqual(alerts.messages, [])

    async def test_forbidden_pin_alerts_once_per_forum(self):
        service, config, alerts = make_service()
        guild = FakeGuild()
        config.store_for(guild)["forum_autopin_channel_ids"] = [42]
        forum = FakeForumChannel(42, guild=guild)
        guild.channels[42] = forum

        for _ in range(3):
            thread = FakeThread(
                guild,
                parent_id=42,
                results=[FakeMessage(pin_error=discord.Forbidden())],
            )
            await service.handle_thread_create(thread)

        self.assertEqual(len(alerts.messages), 1)
        self.assertIn("pin messages", alerts.messages[0])
        self.assertIn(forum.mention, alerts.messages[0])

    async def test_successful_pin_rearms_the_permission_alert(self):
        service, config, alerts = make_service()
        guild = FakeGuild()
        config.store_for(guild)["forum_autopin_channel_ids"] = [42]
        guild.channels[42] = FakeForumChannel(42, guild=guild)

        await service.handle_thread_create(
            FakeThread(
                guild,
                parent_id=42,
                results=[FakeMessage(pin_error=discord.Forbidden())],
            )
        )
        await service.handle_thread_create(
            FakeThread(guild, parent_id=42, results=[FakeMessage()])
        )
        await service.handle_thread_create(
            FakeThread(
                guild,
                parent_id=42,
                results=[FakeMessage(pin_error=discord.Forbidden())],
            )
        )

        self.assertEqual(len(alerts.messages), 2)

    async def test_forbidden_fetch_alerts_about_read_permissions(self):
        service, config, alerts = make_service()
        guild = FakeGuild()
        config.store_for(guild)["forum_autopin_channel_ids"] = [42]
        guild.channels[42] = FakeForumChannel(42, guild=guild)
        thread = FakeThread(guild, parent_id=42, results=[discord.Forbidden()])

        await service.handle_thread_create(thread)

        self.assertEqual(len(alerts.messages), 1)
        self.assertIn("Read Message History", alerts.messages[0])
        self.assertEqual(alerts.pings, [True])

    async def test_undelivered_alert_is_retried_on_the_next_failure(self):
        alerts = AlertRecorder(delivered=False)
        service, config, _ = make_service(alerts=alerts)
        guild = FakeGuild()
        config.store_for(guild)["forum_autopin_channel_ids"] = [42]

        for _ in range(2):
            await service.handle_thread_create(
                FakeThread(
                    guild,
                    parent_id=42,
                    results=[FakeMessage(pin_error=discord.Forbidden())],
                )
            )

        self.assertEqual(len(alerts.messages), 2)

    async def test_unknown_forum_is_labelled_by_id_in_the_alert(self):
        service, config, alerts = make_service()
        guild = FakeGuild()
        config.store_for(guild)["forum_autopin_channel_ids"] = [42]
        thread = FakeThread(guild, parent_id=42, results=[discord.Forbidden()])

        await service.handle_thread_create(thread)

        self.assertIn("`42`", alerts.messages[0])

    async def test_get_forum_ids_is_sorted_and_deduplicated(self):
        service, config, _ = make_service()
        guild = FakeGuild()
        config.store_for(guild)["forum_autopin_channel_ids"] = [42, 11, 42]

        self.assertEqual(await service.get_forum_ids(guild), [11, 42])


class ForumAutopinChannelDeleteTests(unittest.IsolatedAsyncioTestCase):
    async def test_deleted_forum_is_dropped_from_configuration(self):
        service, config, alerts = make_service()
        guild = FakeGuild()
        config.store_for(guild)["forum_autopin_channel_ids"] = [11, 42]
        forum = FakeForumChannel(42, guild=guild, name="announcements")

        self.assertTrue(await service.handle_channel_delete(forum))

        self.assertEqual(config.store_for(guild)["forum_autopin_channel_ids"], [11])
        self.assertEqual(len(alerts.messages), 1)
        self.assertIn("announcements", alerts.messages[0])
        self.assertEqual(alerts.pings, [False])

    async def test_unconfigured_channel_delete_is_ignored(self):
        service, config, alerts = make_service()
        guild = FakeGuild()
        config.store_for(guild)["forum_autopin_channel_ids"] = [11]
        channel = FakeForumChannel(42, guild=guild)

        self.assertFalse(await service.handle_channel_delete(channel))

        self.assertEqual(config.store_for(guild)["forum_autopin_channel_ids"], [11])
        self.assertEqual(alerts.messages, [])

    async def test_deleting_a_forum_clears_its_pending_alert_state(self):
        service, config, alerts = make_service()
        guild = FakeGuild()
        config.store_for(guild)["forum_autopin_channel_ids"] = [42]
        guild.channels[42] = FakeForumChannel(42, guild=guild)

        await service.handle_thread_create(
            FakeThread(
                guild,
                parent_id=42,
                results=[FakeMessage(pin_error=discord.Forbidden())],
            )
        )
        await service.handle_channel_delete(FakeForumChannel(42, guild=guild))

        # Re-adding the same forum id must be able to alert again.
        await service.enable(guild, 42)
        await service.handle_thread_create(
            FakeThread(
                guild,
                parent_id=42,
                results=[FakeMessage(pin_error=discord.Forbidden())],
            )
        )

        permission_alerts = [m for m in alerts.messages if "cannot pin messages" in m]
        self.assertEqual(len(permission_alerts), 2)


if __name__ == "__main__":
    unittest.main()
