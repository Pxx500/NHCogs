import asyncio
import importlib.util
import inspect
import sys
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

PACKAGE_PATH = Path(__file__).parents[1] / "NHCogs" / "custom_commands"


def load_runtime_modules():
    root_name = "custom_commands_runtime_subject"
    root = types.ModuleType(root_name)
    root.__path__ = [str(PACKAGE_PATH.parent)]
    sys.modules[root_name] = root
    package_name = f"{root_name}.custom_commands"
    package = types.ModuleType(package_name)
    package.__path__ = [str(PACKAGE_PATH)]
    sys.modules[package_name] = package
    discord = types.ModuleType("discord")
    discord.utils = SimpleNamespace(escape_markdown=lambda value, **kwargs: value,
                                    escape_mentions=lambda value: value)
    discord.ui = SimpleNamespace(LayoutView=mock.Mock, TextDisplay=lambda content: content)
    class AllowedMentions(SimpleNamespace):
        @staticmethod
        def none():
            return mock.sentinel.no_mentions

    discord.AllowedMentions = AllowedMentions
    discord.member = types.ModuleType("discord.member")
    for name in ("Member", "PartialEmoji", "Role"):
        setattr(discord, name, type(name, (), {}))
    discord.InteractionType = SimpleNamespace(application_command=2, component=3)
    discord.PartialMessageable = type("PartialMessageable", (), {})
    discord.Thread = type("Thread", (), {})
    commands = types.ModuleType("redbot.core.commands")
    commands.Parameter = inspect.Parameter
    commands.UserInputError = type("UserInputError", (Exception,), {})

    class DynamicCommand:
        def __init__(self, callback):
            self.callback = callback
            self.params = {}
            self.requires = SimpleNamespace(
                ready_event=SimpleNamespace(set=lambda: None)
            )

    def command_decorator(**_attrs):
        def decorate(callback):
            return DynamicCommand(callback)

        return decorate

    commands.command = command_decorator
    core = types.ModuleType("redbot.core")
    core.commands = commands
    formatting = types.ModuleType("redbot.core.utils.chat_formatting")

    def humanize_list(values):
        return " and ".join(values)

    formatting.humanize_list = humanize_list
    temporary_modules = {
        "discord": discord,
        "redbot": types.ModuleType("redbot"),
        "redbot.core": core,
        "redbot.core.commands": commands,
        "redbot.core.utils": types.ModuleType("redbot.core.utils"),
        "redbot.core.utils.chat_formatting": formatting,
    }
    previous = {name: sys.modules.get(name) for name in temporary_modules}
    sys.modules.update(temporary_modules)
    try:
        for module_name in ("arguments", "catalog", "runtime"):
            qualified_name = f"{package_name}.{module_name}"
            spec = importlib.util.spec_from_file_location(
                qualified_name,
                PACKAGE_PATH / f"{module_name}.py",
            )
            assert spec is not None
            assert spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            sys.modules[qualified_name] = module
            spec.loader.exec_module(module)
    finally:
        for name, old_module in previous.items():
            if old_module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_module
    return (
        sys.modules[f"{package_name}.catalog"],
        sys.modules[f"{package_name}.runtime"],
    )


catalog, runtime = load_runtime_modules()


def command_with_weights(*weights):
    now = datetime.now(timezone.utc)
    return catalog.CustomCommand(
        guild_id=100,
        name="weighted",
        author_id=200,
        author_name="Creator",
        created_at=now,
        edited_at=None,
        revision=1,
        responses=tuple(
            catalog.CustomResponse(
                response_id=f"response-{index}",
                display_order=index,
                content=f"response {index}",
                weight=weight,
            )
            for index, weight in enumerate(weights)
        ),
        cooldowns={},
        editors=(),
    )


class CustomCommandWhitespaceRoundTripTests(unittest.IsolatedAsyncioTestCase):
    async def test_sqlite_read_back_and_runtime_keep_response_whitespace_exact(self):
        content = "  leading   spaces\nsecond line  "
        with TemporaryDirectory() as directory:
            store = catalog.CustomCommandCatalog(Path(directory) / "commands.sqlite")
            await store.initialize()
            await store.create(
                guild_id=100,
                name="spacing",
                author_id=200,
                author_name="Creator",
                responses=(catalog.ResponseDraft(content),),
                cooldowns={},
            )
            stored = await store.get(100, "spacing")

        rendered = runtime.CustomCommandRuntime.render_response(
            SimpleNamespace(
                author=SimpleNamespace(),
                channel=SimpleNamespace(),
                guild=SimpleNamespace(),
            ),
            stored.responses[0].content,
            (),
        )

        self.assertEqual(stored.responses[0].content, content)
        self.assertEqual(rendered, content)


class CustomCommandRuntimeTests(unittest.TestCase):
    def test_cooldown_feedback_uses_concise_singular_and_plural_copy(self):
        async def run():
            engine = runtime.CustomCommandRuntime(
                object(),
                object(),
                object(),
                logger=mock.Mock(),
            )
            followup = mock.AsyncMock()
            ctx = SimpleNamespace(bot=SimpleNamespace(), interaction=SimpleNamespace(client=SimpleNamespace(), type=3,
                                                              followup=followup, is_expired=lambda: False))
            for delay, expected in ((0.1, "Try again in 1 second"), (14.1, "Try again in 15 seconds")):
                await engine._send_cooldown_feedback(ctx, delay)
                followup.send.assert_awaited_once_with(expected, ephemeral=True, allowed_mentions=mock.sentinel.no_mentions)
                followup.send.reset_mock()

        asyncio.run(run())

    def test_prepare_args_prefers_member_class_over_lowercase_module(self):
        parameters = runtime.CustomCommandRuntime.prepare_args("{1:Member}")

        self.assertEqual(tuple(parameters), ("member_final",))
        self.assertIs(parameters["member_final"].annotation, runtime.discord.Member)

    def test_weighted_selection_uses_exact_integer_boundaries(self):
        command = command_with_weights(99, 1)

        self.assertEqual(
            runtime.CustomCommandRuntime.select_response(command, 0).response_id,
            "response-0",
        )
        self.assertEqual(
            runtime.CustomCommandRuntime.select_response(command, 98).response_id,
            "response-0",
        )
        self.assertEqual(
            runtime.CustomCommandRuntime.select_response(command, 99).response_id,
            "response-1",
        )

    def test_prepare_args_preserves_red_converter_and_final_text_contract(self):
        parameters = runtime.CustomCommandRuntime.prepare_args(
            "{1:Member.name} {2:int} {3}"
        )

        self.assertEqual(
            tuple(parameters),
            ("member_0", "int_1", "text_final"),
        )
        self.assertEqual(parameters["member_0"].annotation.__name__, "Member")
        self.assertEqual(
            parameters["text_final"].kind,
            inspect.Parameter.KEYWORD_ONLY,
        )

    def test_prepare_args_rejects_gaps_and_more_than_ten_positions(self):
        with self.assertRaisesRegex(runtime.ArgumentSignatureError, "Missing"):
            runtime.CustomCommandRuntime.prepare_args("{1} {3}")
        with self.assertRaisesRegex(runtime.ArgumentSignatureError, "Too many"):
            runtime.CustomCommandRuntime.prepare_args("{1} {11}")

    def test_render_response_supports_context_attributes_and_collections(self):
        message = SimpleNamespace(
            author=SimpleNamespace(mention="@user"),
            channel=SimpleNamespace(name="general"),
            guild=SimpleNamespace(name="Guild"),
        )
        member = SimpleNamespace(display_name="Player")
        rendered = runtime.CustomCommandRuntime.render_response(
            message,
            "{author.mention}: {1.display_name:Member} used {2}",
            (member, ("one", "two")),
        )

        self.assertEqual(rendered, "@user: Player used one and two")

    def test_parser_supports_zero_based_converter_suffix_and_query(self):
        parameters = runtime.CustomCommandRuntime.prepare_args(
            "{0:MemberConverter.display_name} {1:query}"
        )

        self.assertEqual(tuple(parameters), ("member_0", "quote_plus_final"))
        self.assertEqual(parameters["member_0"].annotation.__name__, "Member")

    def test_renderer_preserves_unknown_placeholders(self):
        message = SimpleNamespace(
            author=SimpleNamespace(name="User"),
            channel=SimpleNamespace(name="general"),
            guild=SimpleNamespace(name="Guild"),
        )

        rendered = runtime.CustomCommandRuntime.render_response(
            message, "{server.name} {missing} {missing.name}", ()
        )

        self.assertEqual(rendered, "Guild {missing} {missing.name}")

    def test_unsupported_types_and_fields_are_rejected_everywhere(self):
        message = SimpleNamespace(
            author=mock.Mock(), channel=mock.Mock(), guild=mock.Mock()
        )
        for template in (
            "{0:Message}",
            "{0:Message.content}",
            "{0:message}",
            "{0:MessageConverter.content}",
            "{0.content:Message}",
            "{0:PartialMessage.jump_url}",
            "{0:Guild.text_channels}",
            "{0:TextChannel.topic}",
            "{0:Thread}",
            "{0:Invite.code}",
            "{0:Emoji.guild}",
            "{0:Unknown}",
            "{0:User}",
            "{0:Member.guild}",
            "{0:Member._state}",
            "{0:Member.guild.name}",
            "{0.guild} {0:Member}",
            "{0:Role.members}",
            "{0.upper}",
            "{0.real:int}",
        ):
            with self.subTest(template=template):
                with self.assertRaises(runtime.ArgumentSignatureError):
                    runtime.CustomCommandRuntime.prepare_args(template)
                with self.assertRaises(runtime.ArgumentSignatureError):
                    runtime.CustomCommandRuntime.render_response(message, template, (mock.Mock(),))
                with self.assertRaises(catalog.InvalidCommand):
                    catalog.CustomCommandCatalog._validated_responses(
                        (catalog.ResponseDraft(template),)
                    )

    def test_context_placeholders_render_only_supported_fields(self):
        message = mock.Mock(content="!hello", author=mock.Mock(), channel=mock.Mock(), guild=mock.Mock())
        message.author.mention = "<@1>"
        message.channel.mention = "<#2>"
        message.guild.member_count = 3
        for template in (
            "{message}",
            "{message.reference}",
            "{guild.text_channels}",
            "{server.properties}",
            "{channel.members}",
            "{author.guild}",
            "{author._secret}",
            "{author.guild.name}",
            "{author.}",
        ):
            with self.subTest(template=template):
                rendered = runtime.CustomCommandRuntime.render_response(message, template, ())
                self.assertEqual(rendered, template)
        self.assertEqual(
            runtime.CustomCommandRuntime.render_response(
                message, "{author.mention} {channel.mention} {guild.member_count} {message.content}", ()
            ),
            "<@1> <#2> 3 !hello",
        )

    def test_one_placeholder_can_set_the_type_for_another(self):
        template = "{0:Member.mention} is {0.name}"
        rendered = runtime.CustomCommandRuntime.render_response(
            SimpleNamespace(author=None, channel=None, guild=None),
            template,
            (SimpleNamespace(mention="<@1>", name="Bob"),),
        )
        self.assertEqual(rendered, "<@1> is Bob")

    def test_member_avatar_placeholder_renders(self):
        template = "{0.display_avatar:Member}"
        parameters = runtime.CustomCommandRuntime.prepare_args(template)
        rendered = runtime.CustomCommandRuntime.render_response(
            SimpleNamespace(author=None, channel=None, guild=None),
            template,
            (SimpleNamespace(display_avatar="https://cdn.example/avatar.png"),),
        )

        self.assertIs(parameters["member_final"].annotation, runtime.discord.Member)
        self.assertEqual(rendered, "https://cdn.example/avatar.png")

    def test_cooldown_scopes_are_evaluated_before_any_deadline_changes(self):
        command = command_with_weights(100)
        command = catalog.CustomCommand(
            **{
                **command.__dict__,
                "cooldowns": {"member": 10, "channel": 20},
            }
        )
        subject = SimpleNamespace(
            guild=SimpleNamespace(id=100),
            channel=SimpleNamespace(id=200),
            author=SimpleNamespace(id=300),
        )
        engine = runtime.CustomCommandRuntime(
            object(),
            object(),
            object(),
            logger=mock.Mock(),
        )
        with mock.patch.object(runtime.time, "monotonic", return_value=1_000):
            engine.check_cooldowns(command, subject)
        with mock.patch.object(runtime.time, "monotonic", return_value=1_005):
            with self.assertRaises(runtime.CustomCommandOnCooldown) as caught:
                engine.check_cooldowns(command, subject)

        self.assertEqual(int(caught.exception.retry_after), 15)


class CustomCommandInvocationTests(unittest.IsolatedAsyncioTestCase):
    async def test_prefix_runs_only_an_eligible_stored_command(self):
        ctx, message = self.invocation_context()
        ctx.interaction = None
        bot = SimpleNamespace(get_context=mock.AsyncMock(return_value=ctx),
                              message_eligible_as_command=mock.AsyncMock(return_value=True))
        stored = command_with_weights(100)
        store = SimpleNamespace(get=mock.AsyncMock(side_effect=[None, stored, stored, stored]),
                                record_usage=mock.AsyncMock())
        engine = runtime.CustomCommandRuntime(bot, store, mock.Mock(), logger=mock.Mock())
        engine._parse_invocation = mock.AsyncMock(return_value=True)
        await engine.handle_message(message)
        ctx.send.assert_not_awaited()
        bot.message_eligible_as_command.return_value = False
        await engine.handle_message(message)
        ctx.send.assert_not_awaited()
        bot.message_eligible_as_command.return_value = True
        await engine.handle_message(message)
        ctx.send.assert_awaited_once_with(content="response 0")
        # A repeat inside the channel cooldown stays silent
        await engine.handle_message(message)
        ctx.send.assert_awaited_once()
        store.record_usage.assert_awaited_once_with(100, 200, "weighted")

    async def test_prefix_feedback_goes_to_chat_with_the_active_prefix(self):
        ctx, message = self.invocation_context()
        ctx.interaction = None
        ctx.clean_prefix = "!"
        stored = command_with_weights(100)
        stored = catalog.CustomCommand(**{**stored.__dict__, "cooldowns": {"guild": 60}})
        bot = SimpleNamespace(get_context=mock.AsyncMock(return_value=ctx), can_run=mock.AsyncMock(return_value=True),
                              message_eligible_as_command=mock.AsyncMock(return_value=True))
        store = SimpleNamespace(get=mock.AsyncMock(return_value=stored), record_usage=mock.AsyncMock())
        engine = runtime.CustomCommandRuntime(bot, store, mock.Mock(), logger=mock.Mock())
        parser = mock.Mock(signature="<member>")
        parser.invoke = mock.AsyncMock(side_effect=[runtime.commands.UserInputError("missing"), None, None])
        with (mock.patch.object(runtime.commands, "command", return_value=lambda callback: parser),
              mock.patch.object(runtime.time, "monotonic", side_effect=[1000, 1000, 1000, 1010, 1010, 1010])):
            await engine.handle_message(message)
            ctx.send.assert_awaited_once_with(
                "missing\nUsage: !weighted <member>", allowed_mentions=mock.sentinel.no_mentions,
            )
            await engine.handle_message(message)
            ctx.send.assert_awaited_with(content="response 0")
            await engine.handle_message(message)
            ctx.send.assert_awaited_with("Try again in 50 seconds", allowed_mentions=mock.sentinel.no_mentions)
        store.record_usage.assert_awaited_once()

    async def test_prefix_argument_errors_are_clipped_and_do_not_flood_the_channel(self):
        ctx, message = self.invocation_context()
        ctx.interaction = None
        ctx.clean_prefix = "!"
        bot = SimpleNamespace(get_context=mock.AsyncMock(return_value=ctx), can_run=mock.AsyncMock(return_value=True),
                              message_eligible_as_command=mock.AsyncMock(return_value=True))
        store = SimpleNamespace(get=mock.AsyncMock(return_value=command_with_weights(100)), record_usage=mock.AsyncMock())
        engine = runtime.CustomCommandRuntime(bot, store, mock.Mock(), logger=mock.Mock())
        parser = mock.Mock(signature="<member>")
        parser.invoke = mock.AsyncMock(side_effect=runtime.commands.UserInputError("x" * 2000))
        now = 1000
        with (mock.patch.object(runtime.commands, "command", return_value=lambda callback: parser),
              mock.patch.object(runtime.time, "monotonic", side_effect=lambda: now)):
            await asyncio.gather(*(engine.handle_message(message) for _ in range(5)))
            ctx.send.assert_awaited_once()
            content = ctx.send.await_args.args[0]
            self.assertLess(len(content), 2000)
            self.assertTrue(content.endswith("…\nUsage: !weighted <member>"))
            now = 1005
            await engine.handle_message(message)
            self.assertEqual(ctx.send.await_count, 2)
            # A corrected command runs without waiting for the feedback limit
            parser.invoke.side_effect = None
            await engine.handle_message(message)
            ctx.send.assert_awaited_with(content="response 0")

    async def test_long_prefix_response_uses_a_layout(self):
        ctx, _ = self.invocation_context()
        ctx.interaction = None
        await runtime.CustomCommandRuntime._deliver_response(ctx, "long", "a" * 2001, None)
        ctx.send.await_args.kwargs["view"].add_item.assert_called_once_with("a" * 2001)

    async def test_prefix_permission_denial_stays_silent(self):
        ctx, message = self.invocation_context()
        ctx.interaction = None
        bot = SimpleNamespace(get_context=mock.AsyncMock(return_value=ctx), can_run=mock.AsyncMock(return_value=False),
                              message_eligible_as_command=mock.AsyncMock(return_value=True))
        store = SimpleNamespace(get=mock.AsyncMock(return_value=command_with_weights(100)), record_usage=mock.AsyncMock())
        engine = runtime.CustomCommandRuntime(bot, store, mock.Mock(), logger=mock.Mock())
        with mock.patch.object(runtime.commands, "CheckFailure", type("CheckFailure", (Exception,), {}), create=True):
            await engine.handle_message(message)
        ctx.send.assert_not_awaited()
        store.record_usage.assert_not_awaited()

    async def test_public_slash_response_identifies_invoker_and_keeps_full_body(self):
        command = command_with_weights(100)
        ctx, _ = self.invocation_context(author_id=987)
        ctx.author.name = "player"
        store = SimpleNamespace(record_usage=mock.AsyncMock())
        engine = runtime.CustomCommandRuntime(mock.Mock(), store, mock.Mock(), logger=mock.Mock())
        ctx.invoked_with = "wei"
        ctx.message.content = "/cc wei private argument"
        header = "-# player (987) used /cc weighted"
        for body in ("💥 <@123>", "x" * 2000):
            with self.subTest(length=len(body)):
                response = catalog.CustomResponse("response", 0, body, 100)
                await engine._send_response(ctx, command, response)
                ctx.send.assert_not_awaited()
                expected = f"{header}\n{body}"
                if len(body) == 2000:
                    ctx.channel.send.assert_awaited_once_with(view=mock.ANY)
                    ctx.channel.send.await_args.kwargs["view"].add_item.assert_called_once_with(expected)
                else:
                    ctx.channel.send.assert_awaited_once_with(content=expected)
                store.record_usage.assert_awaited_once()
                ctx.channel.send.reset_mock()
                store.record_usage.reset_mock()

    async def test_ping_mentions_only_the_selected_member_in_public_text_and_layout(self):
        ctx, _ = self.invocation_context()
        member = SimpleNamespace(id=42, mention="<@42>")
        for padding in ("", "x" * 2000):
            body = f"@everyone <@123> {padding}"
            await runtime.CustomCommandRuntime._deliver_response(ctx, "rtft", body, member)
            kwargs = ctx.channel.send.await_args.kwargs
            allowed = kwargs["allowed_mentions"]
            self.assertEqual(allowed.users, [member])
            self.assertFalse(allowed.everyone)
            self.assertFalse(allowed.roles)
            content = kwargs["view"].add_item.call_args.args[0] if padding else kwargs["content"]
            self.assertTrue(content.endswith(f"\n<@42>\n{body}"))

    async def test_direct_command_replies_to_the_interaction_and_denials_are_private(self):
        ctx, _ = self.invocation_context()
        edit = mock.AsyncMock()
        ctx.interaction = SimpleNamespace(client=SimpleNamespace(), type=2, edit_original_response=edit, followup=mock.AsyncMock(), is_expired=lambda: False)
        engine = runtime.CustomCommandRuntime
        await engine._deliver_response(ctx, "boom", "boom!", None)
        edit.assert_awaited_once_with(content="boom!")
        member = SimpleNamespace(id=42, mention="<@42>")
        await engine._deliver_response(ctx, "long", "a" * 2000, member)
        options = edit.await_args.kwargs
        self.assertEqual(options["allowed_mentions"].users, [member])
        options["view"].add_item.assert_called_once_with("<@42>\n" + "a" * 2000)
        ctx.channel.send.assert_not_awaited()
        await engine.send_private_feedback(ctx.interaction, "cannot run")
        edit.assert_awaited_with(content="Running custom command…")
        ctx.interaction.followup.send.assert_awaited_once_with("cannot run", ephemeral=True, allowed_mentions=mock.sentinel.no_mentions)

    async def test_invalid_slash_arguments_do_not_block_a_corrected_invocation(self):
        ctx, _ = self.invocation_context()
        ctx.interaction.is_expired = lambda: False
        ctx.interaction.followup = mock.AsyncMock()
        store = SimpleNamespace(record_usage=mock.AsyncMock())
        engine = runtime.CustomCommandRuntime(mock.Mock(), store, mock.Mock(), logger=mock.Mock())
        command = command_with_weights(100)
        command = catalog.CustomCommand(**{**command.__dict__, "cooldowns": {"guild": 60}})
        with mock.patch.object(engine, "_parse_invocation", side_effect=[False, True, True]):
            self.assertFalse(await engine.execute(ctx, command))
            self.assertTrue(await engine.execute(ctx, command))
            self.assertFalse(await engine.execute(ctx, command))
        store.record_usage.assert_awaited_once()
        self.assertTrue(any(call.kwargs["content"].endswith("\nresponse 0") for call in ctx.channel.send.await_args_list))
        ctx.interaction.followup.send.assert_awaited_once()

    async def test_slash_argument_error_is_only_sent_through_a_live_private_followup(self):
        bot = SimpleNamespace(can_run=mock.AsyncMock(return_value=True))
        store = SimpleNamespace(record_usage=mock.AsyncMock())
        engine = runtime.CustomCommandRuntime(bot, store, mock.Mock(), logger=mock.Mock())
        parser = mock.Mock(signature="<member>")
        parser.invoke = mock.AsyncMock(side_effect=runtime.commands.UserInputError("private input"))
        for expired in (False, True):
            with self.subTest(expired=expired):
                ctx, _ = self.invocation_context()
                ctx.interaction.is_expired = mock.Mock(return_value=expired)
                ctx.interaction.followup = mock.AsyncMock()
                with mock.patch.object(runtime.commands, "command", return_value=lambda callback: parser):
                    self.assertFalse(await engine.execute(ctx, command_with_weights(100)))
                ctx.send.assert_not_awaited()
                if expired:
                    ctx.interaction.followup.send.assert_not_awaited()
                else:
                    ctx.interaction.followup.send.assert_awaited_once_with(
                        "private input\nUsage: /cc weighted <member>", ephemeral=True,
                        allowed_mentions=mock.sentinel.no_mentions,
                    )
                store.record_usage.assert_not_awaited()

    async def test_restricted_invocations_require_an_allowed_actor_and_channel(self):
        rules = catalog.AccessRules(user_ids=(300,), role_ids=(700,), channel_ids=(200,))
        for author_id, roles, channel_id, allowed in (
            (300, (), 200, True),
            (301, (700,), 200, True),
            (301, (), 200, False),
            (300, (), 201, False),
        ):
            with self.subTest(author_id=author_id, roles=roles, channel_id=channel_id):
                ctx, message = self.invocation_context(
                    author_id=author_id, channel_id=channel_id,
                )
                ctx.author.roles = [SimpleNamespace(id=role) for role in roles]
                stored = command_with_weights(100)
                stored = catalog.CustomCommand(**{**stored.__dict__, "access": rules})
                bot = SimpleNamespace(
                    get_context=mock.AsyncMock(return_value=ctx), message_eligible_as_command=mock.AsyncMock(return_value=True),
                )
                store = SimpleNamespace(
                    get=mock.AsyncMock(return_value=stored), record_usage=mock.AsyncMock(),
                )
                engine = runtime.CustomCommandRuntime(
                    bot, store, SimpleNamespace(report=mock.AsyncMock()), logger=mock.Mock(),
                )
                ctx.interaction = None
                engine._parse_invocation = mock.AsyncMock(return_value=True)
                await engine.handle_message(message)
                if allowed:
                    ctx.send.assert_awaited_once_with(content="response 0")
                    store.record_usage.assert_awaited_once()
                else:
                    ctx.send.assert_not_awaited()
                    bot.message_eligible_as_command.assert_not_awaited()
                    store.record_usage.assert_not_awaited()

    async def test_private_channel_rule_includes_private_threads(self):
        rules = catalog.AccessRules(private_only=True)
        for channel_private, thread_private, allowed in (
            (False, False, False), (True, False, True), (False, True, True),
        ):
            with self.subTest(channel_private=channel_private, thread_private=thread_private):
                ctx, message = self.invocation_context()
                ctx.guild.default_role = object()
                ctx.author.roles = []
                ctx.channel.permissions_for = lambda _, private=channel_private: SimpleNamespace(
                    view_channel=not private,
                )
                if thread_private:
                    ctx.channel = type("PrivateThread", (runtime.discord.Thread,), {
                        "is_private": lambda self: True,
                    })()
                    ctx.channel.id = 200
                    ctx.channel.permissions_for = lambda _: SimpleNamespace(view_channel=True)
                    message.channel = ctx.channel
                stored = command_with_weights(100)
                stored = catalog.CustomCommand(**{**stored.__dict__, "access": rules})
                store = SimpleNamespace(
                    get=mock.AsyncMock(return_value=stored), record_usage=mock.AsyncMock(),
                )
                bot = SimpleNamespace(
                    get_context=mock.AsyncMock(return_value=ctx), message_eligible_as_command=mock.AsyncMock(return_value=True),
                )
                engine = runtime.CustomCommandRuntime(
                    bot, store, SimpleNamespace(report=mock.AsyncMock()), logger=mock.Mock(),
                )
                ctx.interaction = None
                engine._parse_invocation = mock.AsyncMock(return_value=True)
                await engine.handle_message(message)
                self.assertEqual(ctx.send.await_count, int(allowed))

    async def test_accounting_failure_is_reported_without_resending_response(self):
        ctx, _ = self.invocation_context()
        failure = OSError("database unavailable")
        reporter = SimpleNamespace(report=mock.AsyncMock())
        engine = runtime.CustomCommandRuntime(
            mock.Mock(), SimpleNamespace(record_usage=mock.AsyncMock(side_effect=failure)), reporter, logger=mock.Mock(),
        )
        command = command_with_weights(100)
        await engine._send_response(ctx, command, command.responses[0])
        ctx.channel.send.assert_awaited_once()
        self.assertEqual(reporter.report.call_args.kwargs["action"], "record custom command usage")
        self.assertIs(reporter.report.call_args.kwargs["error"], failure)

    async def test_failed_public_send_does_not_count_usage(self):
        ctx, _ = self.invocation_context()
        ctx.channel.send.side_effect = OSError("send failed")
        store = SimpleNamespace(record_usage=mock.AsyncMock())
        engine = runtime.CustomCommandRuntime(mock.Mock(), store, mock.Mock(), logger=mock.Mock())
        command = command_with_weights(100)
        with self.assertRaises(OSError):
            await engine._send_response(ctx, command, command.responses[0])
        store.record_usage.assert_not_awaited()

    @staticmethod
    def invocation_context(
        *,
        command_name="weighted",
        channel_id=200,
        author_id=300,
    ):
        ctx = SimpleNamespace(
            bot=SimpleNamespace(),
            prefix="!",
            interaction=SimpleNamespace(client=SimpleNamespace(), type=3, is_expired=lambda: True),
            invoked_with=command_name,
            guild=SimpleNamespace(id=100),
            channel=SimpleNamespace(id=channel_id, send=mock.AsyncMock()),
            author=SimpleNamespace(id=author_id, name="invoker"),
            args=[],
            kwargs={},
            command_failed=False,
            send=mock.AsyncMock(),
        )
        message = SimpleNamespace(
            guild=ctx.guild,
            author=SimpleNamespace(bot=False),
            channel=ctx.channel,
            content=f"!{command_name}",
            id=400,
        )
        ctx.message = message
        ctx.args = [ctx]
        return ctx, message

    async def test_slash_cooldowns_are_scoped_to_command_channel_and_member(self):
        command = command_with_weights(100)
        command = catalog.CustomCommand(**{**command.__dict__, "cooldowns": {"member": 60}})
        other = catalog.CustomCommand(**{**command.__dict__, "name": "other"})
        store = SimpleNamespace(record_usage=mock.AsyncMock())
        engine = runtime.CustomCommandRuntime(mock.Mock(), store, mock.Mock(), logger=mock.Mock())
        for now, entry, channel, author, expected in (
            (1000, command, 200, 300, True),
            (1001, command, 200, 301, False),
            (1002, command, 201, 301, True),
            (1003, other, 200, 300, True),
            (1006, command, 200, 300, False),
            (1006, command, 200, 302, True),
        ):
            with self.subTest(now=now, command=entry.name, channel=channel, author=author):
                ctx, _ = self.invocation_context(channel_id=channel, author_id=author)
                ctx.interaction.is_expired = lambda: False
                ctx.interaction.followup = mock.AsyncMock()
                with mock.patch.object(runtime.time, "monotonic", return_value=now), mock.patch.object(
                    engine, "_parse_invocation", return_value=True
                ):
                    self.assertEqual(await engine.execute(ctx, entry), expected)
                self.assertEqual(ctx.channel.send.await_count, int(expected))
                self.assertEqual(ctx.interaction.followup.send.await_count, int(not expected))
        self.assertEqual(store.record_usage.await_count, 4)

    async def test_uppercase_invocation_does_not_match_lowercase_custom_command(self):
        store = SimpleNamespace(get=mock.AsyncMock())
        ctx = SimpleNamespace(bot=SimpleNamespace(), prefix="!", invoked_with="Weighted")
        bot = SimpleNamespace(get_context=mock.AsyncMock(return_value=ctx))
        engine = runtime.CustomCommandRuntime(
            bot,
            store,
            SimpleNamespace(report=mock.AsyncMock()),
            logger=mock.Mock(),
        )
        message = SimpleNamespace(
            guild=SimpleNamespace(id=100),
            author=SimpleNamespace(bot=False),
            channel=SimpleNamespace(id=200),
            content="!Weighted",
        )

        await engine.handle_message(message)

        store.get.assert_not_awaited()

    async def test_catalog_read_failure_is_reported_privately(self):
        ctx, message = self.invocation_context()
        store = SimpleNamespace(get=mock.AsyncMock(side_effect=OSError("sqlite failed")))
        reporter = SimpleNamespace(report=mock.AsyncMock())
        engine = runtime.CustomCommandRuntime(
            SimpleNamespace(get_context=mock.AsyncMock(return_value=ctx)),
            store,
            reporter,
            logger=mock.Mock(),
        )

        await engine.handle_message(message)

        reporter.report.assert_awaited_once()
        self.assertEqual(
            reporter.report.await_args.kwargs["action"],
            "read stored custom command",
        )

    async def test_stored_unsupported_placeholder_replies_with_reason_before_converting(self):
        ctx, _ = self.invocation_context()
        command = command_with_weights(100)
        response = catalog.CustomResponse("response-0", 0, "{0:Message.content}", 100)
        command = catalog.CustomCommand(**{**command.__dict__, "responses": (response,)})
        store = SimpleNamespace(record_usage=mock.AsyncMock())
        engine = runtime.CustomCommandRuntime(mock.Mock(), store, mock.Mock(), logger=mock.Mock())
        engine._parse_invocation = mock.AsyncMock()
        engine._send_feedback = mock.AsyncMock()

        self.assertFalse(await engine.execute(ctx, command))

        engine._parse_invocation.assert_not_awaited()
        engine._send_feedback.assert_awaited_once()
        self.assertIn("`Message`", engine._send_feedback.await_args.args[1])
        store.record_usage.assert_not_awaited()

    async def test_render_failure_does_not_publish_or_record_usage(self):
        ctx, _ = self.invocation_context()
        command = command_with_weights(100)
        response = catalog.CustomResponse("response-0", 0, "{1.name:Member}", 100)
        store = SimpleNamespace(record_usage=mock.AsyncMock())
        engine = runtime.CustomCommandRuntime(mock.Mock(), store, mock.Mock(), logger=mock.Mock())
        with self.assertRaises(IndexError):
            await engine._send_response(ctx, command, response)
        ctx.channel.send.assert_not_awaited()
        store.record_usage.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
