import asyncio
import importlib.util
import inspect
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

from tests.storage_loader import load_shared_storage

PACKAGE_PATH = Path(__file__).parents[1] / "NHCogs" / "custom_commands"


class _Command:
    def __init__(self, callback, *, parent=None, **attrs):
        self.callback = callback
        self.parent = parent
        self.name = attrs.get("name", callback.__name__)
        self.aliases = attrs.get("aliases", [])
        self.hidden = attrs.get("hidden", False)
        self.commands = []
        self.qualified_name = (
            f"{parent.qualified_name} {self.name}" if parent is not None else self.name
        )
        self.signature = ""
        doc = (callback.__doc__ or "").strip().splitlines()
        self.short_doc = doc[0] if doc else ""
        if parent is not None:
            parent.commands.append(self)

    def command(self, **attrs):
        return lambda callback: _Command(callback, parent=self, **attrs)

    def group(self, **attrs):
        return lambda callback: _Command(callback, parent=self, **attrs)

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
        callback = target.callback if isinstance(target, _Command) else target
        for name in names:
            setattr(callback, name, permissions)
        return target

    return decorator


def _tag(name, value=True):
    def decorator(target):
        callback = target.callback if isinstance(target, _Command) else target
        setattr(callback, name, value)
        return target

    return decorator


def load_cog_module():  # noqa: PLR0915
    root_name = "custom_commands_cog_subject"
    root = types.ModuleType(root_name)
    root.__path__ = [str(PACKAGE_PATH.parent)]
    sys.modules[root_name] = root
    package_name = f"{root_name}.custom_commands"
    package = types.ModuleType(package_name)
    package.__path__ = [str(PACKAGE_PATH)]
    sys.modules[package_name] = package

    discord = types.ModuleType("discord")

    class View:
        def __init__(self, *, timeout=None):
            self.timeout = timeout
            self.children = []
            self.refreshed_components = None

        def add_item(self, item):
            self.children.append(item)

        def clear_items(self):
            self.children.clear()

        def stop(self):
            self.stopped = True

        def is_finished(self):
            return getattr(self, "stopped", False)

        def _refresh(self, components):
            self.refreshed_components = components

    class Button:
        def __init__(self, *, label=None, emoji=None, style=None, row=None, disabled=False):
            self.label = label
            self.emoji = emoji
            self.style = style
            self.row = row
            self.disabled = disabled
            self.callback = None

    class ViewStore:
        @staticmethod
        def update_from_message(view, components):
            view._refresh(components)

    class Select:
        def __init__(self, *, placeholder, options, row=None):
            self.placeholder = placeholder
            self.options = options
            self.row = row
            self.values = []
            self.disabled = False
            self.callback = None

    class SelectOption:
        def __init__(self, *, label, value, default=False):
            self.label = label
            self.value = value
            self.default = default

    class TextInput:
        def __init__(self, *, default=None, **kwargs):
            self.default = default
            self.value = default or ""
            for key, value in kwargs.items():
                setattr(self, key, value)

    class Modal:
        def __init__(self, *, title, timeout=None):
            self.timeout = timeout
            self.title = title
            self.children = []

        def add_item(self, item):
            self.children.append(item)

    class File:
        def __init__(self, fp, *, filename):
            self.fp = fp
            self.filename = filename

    class Embed:
        def __init__(self, *, title=None, description=None, **_kwargs):
            self.title = title
            self.description = description
            self.fields = []

        def add_field(self, *, name, value, inline):
            self.fields.append(types.SimpleNamespace(name=name, value=value, inline=inline))

        def set_footer(self, *, text):
            self.footer = text

    discord.ui = types.SimpleNamespace(
        View=View,
        LayoutView=View,
        TextDisplay=lambda content: types.SimpleNamespace(content=content),
        Section=lambda text, *, accessory: types.SimpleNamespace(text=text, accessory=accessory),
        ActionRow=View,
        ViewStore=ViewStore,
        Button=Button,
        Select=Select,
        TextInput=TextInput,
        Label=types.SimpleNamespace,
        Modal=Modal,
    )
    discord.SelectOption = SelectOption
    def app_command(**attrs):
        def decorate(callback):
            command = _Command(callback, **attrs)
            command.autocomplete = lambda _name: lambda complete: complete
            return command
        return decorate

    discord.app_commands = types.SimpleNamespace(
        command=app_command, guild_only=lambda: lambda fn: fn,
        describe=lambda **_params: lambda fn: fn,
        Choice=types.SimpleNamespace,
    )
    discord.TextStyle = types.SimpleNamespace(paragraph=1, short=2)
    discord.ButtonStyle = types.SimpleNamespace(
        green=1,
        secondary=2,
        danger=3,
        primary=4,
    )
    discord.Embed = Embed
    discord.AllowedMentions = types.SimpleNamespace(none=lambda: None)
    discord.HTTPException = type("HTTPException", (Exception,), {})
    discord.PartialMessageable = type("PartialMessageable", (), {})
    discord.Interaction = object
    discord.Message = object
    discord.Thread = type("Thread", (types.SimpleNamespace,), {})
    discord.NotFound = type("NotFound", (Exception,), {})
    discord.Member = type("Member", (), {})
    discord.File = File
    discord.utils = types.SimpleNamespace(
        escape_markdown=lambda value: value.replace("*", r"\*"),
        format_dt=lambda value: value.isoformat(),
    )

    class Cog:
        @staticmethod
        def listener(_event=None):
            return _tag("listener")

    commands = types.ModuleType("redbot.core.commands")
    commands.Cog = Cog
    commands.Context = object
    commands.Parameter = inspect.Parameter
    commands.MemberConverter = object
    commands.UserFeedbackCheckFailure = type(
        "UserFeedbackCheckFailure",
        (Exception,),
        {},
    )
    commands.UserInputError = type("UserInputError", (Exception,), {})
    commands.RESERVED_COMMAND_NAMES = set()
    commands.command = lambda **attrs: lambda callback: _Command(callback, **attrs)
    commands.group = commands.command
    commands.guild_only = lambda: _tag("guild_only")
    commands.mod_or_permissions = lambda **permissions: _tag(
        "mod_or_permissions",
        permissions,
    )
    commands.admin_or_permissions = lambda **permissions: _tag(
        "admin_or_permissions",
        permissions,
    )
    commands.has_permissions = lambda **permissions: _tag_permissions(
        "has_permissions",
        "direct_permissions",
        permissions=permissions,
    )

    core = types.ModuleType("redbot.core")
    core.commands = commands
    core.Config = types.SimpleNamespace(get_conf=lambda *_args, **_kwargs: object())
    data_manager = types.ModuleType("redbot.core.data_manager")
    data_manager.cog_data_path = lambda **_kwargs: Path(".")
    menus = types.ModuleType("redbot.core.utils.menus")
    menus.menu = mock.AsyncMock()
    utils = types.ModuleType("redbot.core.utils")
    utils.menus = menus
    formatting = types.ModuleType("redbot.core.utils.chat_formatting")
    formatting.pagify = lambda text, **_kwargs: (text,)

    def humanize_list(values):
        return " and ".join(values)

    formatting.humanize_list = humanize_list

    rapidfuzz = types.ModuleType("rapidfuzz")
    rapidfuzz.process = types.SimpleNamespace(extract=lambda *_args, **_kwargs: [])
    rapidfuzz.utils = types.SimpleNamespace(default_process=lambda value: value)
    temporary = {
        "discord": discord,
        "rapidfuzz": rapidfuzz,
        "redbot": types.ModuleType("redbot"),
        "redbot.core": core,
        "redbot.core.commands": commands,
        "redbot.core.data_manager": data_manager,
        "redbot.core.utils": utils,
        "redbot.core.utils.menus": menus,
        "redbot.core.utils.chat_formatting": formatting,
    }
    previous = {name: sys.modules.get(name) for name in temporary}
    sys.modules.update(temporary)
    load_shared_storage()
    try:
        for module_name in (
            "arguments",
            "migration_state",
            "catalog",
            "runtime",
            "workflows",
            "cog",
            "migration",
            "lifecycle",
            "migration_controller",
        ):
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
        sys.modules[f"{package_name}.cog"],
        sys.modules[f"{package_name}.migration_controller"],
    )


cog, migration_controller = load_cog_module()
AccessRules = sys.modules[f"{cog.__package__}.catalog"].AccessRules


class CustomCommandsPrivacyRequesterTests(unittest.IsolatedAsyncioTestCase):
    async def test_runtime_and_migration_redact_all_requesters_with_access_scope(self):
        for module, component in (
            (cog, cog.CustomCommands),
            (migration_controller, migration_controller.CustomCommandsMigration),
        ):
            for requester in ("owner", "user", "user_strict", "discord_deleted_user"):
                with self.subTest(component=component.__name__, requester=requester):
                    subject = object.__new__(component)
                    subject.catalog = object()
                    subject._legacy_config = object()
                    subject._data_root = Path("privacy-test-data")
                    with mock.patch.object(
                        module, "redact_custom_command_user_data", new=mock.AsyncMock(),
                    ) as redact:
                        await subject.red_delete_data_for_user(requester=requester, user_id=42)
                    redact.assert_awaited_once_with(
                        subject.catalog, subject._legacy_config, mock.ANY, 42,
                        redact_access=requester == "discord_deleted_user",
                    )


def _not_found(code):
    error = cog.discord.NotFound(f"error code: {code}")
    error.code = code
    return error


async def _two_expired_next_clicks(next_button):
    release = asyncio.Event()
    first_started = asyncio.Event()
    second_started = asyncio.Event()

    async def first_edit(**_kwargs):
        first_started.set()
        await second_started.wait()
        await release.wait()
        raise _not_found(10062)

    async def second_edit(**_kwargs):
        second_started.set()
        await release.wait()
        raise _not_found(10062)

    first = asyncio.create_task(
        next_button.callback(
            types.SimpleNamespace(
                response=types.SimpleNamespace(edit_message=first_edit)
            )
        )
    )
    await first_started.wait()
    second = asyncio.create_task(
        next_button.callback(
            types.SimpleNamespace(
                response=types.SimpleNamespace(edit_message=second_edit)
            )
        )
    )
    await second_started.wait()
    release.set()
    await first
    await second


class PagerAcknowledgementTests(unittest.IsolatedAsyncioTestCase):
    async def test_older_success_cannot_rewind_a_newer_success(self):
        for view_type in (cog.CommandListView, cog.RawResponseView):
            with self.subTest(view=view_type.__name__):
                await self._reversed_acknowledgements(view_type)

    async def _reversed_acknowledgements(self, view_type):
        pages = tuple(cog.discord.Embed(title=f"page {index}") for index in range(4))
        view = view_type(types.SimpleNamespace(), requester_id=1, pages=pages)
        applied = asyncio.Event()
        release = asyncio.Event()
        displayed = []

        async def older_edit(*, embed, **_kwargs):
            displayed.append(embed)
            applied.set()
            await release.wait()

        async def newer_edit(*, embed, **_kwargs):
            displayed.append(embed)

        older = asyncio.create_task(view._next(types.SimpleNamespace(
            response=types.SimpleNamespace(edit_message=older_edit),
        )))
        try:
            await applied.wait()
            await view._next(types.SimpleNamespace(
                response=types.SimpleNamespace(edit_message=newer_edit),
            ))
        finally:
            release.set()
            await older

        self.assertIs(displayed[-1], pages[2])
        self.assertEqual(view._page, 2)
        self.assertEqual(view._accepted_page, 2)
        self.assertFalse(view._previous_button.disabled)
        self.assertFalse(view._next_button.disabled)
        await view._next(types.SimpleNamespace(
            response=types.SimpleNamespace(edit_message=newer_edit),
        ))
        self.assertIs(displayed[-1], pages[3])
        self.assertTrue(view._next_button.disabled)


class CommandUsageChartTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_thread_access_and_output_privacy(self):
        for public_output, manager, member, allowed in (
            (True, True, True, False),
            (False, False, False, False),
            (False, False, True, True),
            (False, True, False, True),
        ):
            with self.subTest(public_output=public_output, manager=manager, member=member):
                ctx = self.context(private=not public_output)
                ctx.author = types.SimpleNamespace(id=99)
                target = cog.discord.Thread(
                    id=20, name="private", send=mock.AsyncMock(),
                    is_private=lambda: True,
                    permissions_for=lambda _, manager=manager: types.SimpleNamespace(
                        view_channel=True, manage_threads=manager,
                    ),
                    fetch_member=mock.AsyncMock(
                        return_value=object(),
                        side_effect=None if member else cog.discord.NotFound(),
                    ),
                )
                ctx.guild.get_channel_or_thread = lambda _, target=target: target
                subject = object.__new__(cog.CustomCommands)
                subject.catalog = types.SimpleNamespace(usage_counts=mock.AsyncMock(return_value=[]))
                if allowed:
                    await cog.CustomCommands.comchart.callback(subject, ctx, "<#20>", 7)
                    subject.catalog.usage_counts.assert_awaited_once()
                else:
                    with self.assertRaises(cog.commands.UserFeedbackCheckFailure):
                        await cog.CustomCommands.comchart.callback(subject, ctx, "<#20>", 7)
                    subject.catalog.usage_counts.assert_not_awaited()

    async def test_command_rejects_members_without_manage_messages(self):
        command = cog.CustomCommands.comchart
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

        self.assertIsNone(command.parent)
        self.assertFalse(await command.can_run(denied))
        self.assertTrue(await command.can_run(allowed))
        self.assertTrue(command.callback.guild_only)
        listed = cog.CustomCommands.cc_list
        self.assertIs(listed.parent, cog.CustomCommands.customcom)
        self.assertTrue(await listed.can_run(denied))

    def context(self, *, private=True):
        channel = types.SimpleNamespace(
            id=10, name="general", send=mock.AsyncMock(),
            permissions_for=lambda member: types.SimpleNamespace(
                view_channel=member != "everyone" or not private,
            ),
        )
        return types.SimpleNamespace(
            guild=types.SimpleNamespace(id=1, name="Guild", default_role="everyone",
                                        get_channel_or_thread=lambda _: channel),
            channel=channel, author="moderator", send=mock.AsyncMock(),
            send_help=mock.AsyncMock(), command=cog.CustomCommands.comchart,
        )

    async def test_bare_command_shows_help_without_query(self):
        subject = object.__new__(cog.CustomCommands)
        ctx = self.context()
        await cog.CustomCommands.comchart.callback(subject, ctx)
        ctx.send_help.assert_awaited_once_with(ctx.command)

    async def test_channel_server_and_current_channel_use_shared_chart(self):
        for args, channel_id in ((('7',), 10), (('<#10>', 30), 10),
                                 (('123456789012345678', 7), 10), (('server', 30), None)):
            with self.subTest(args=args):
                subject = object.__new__(cog.CustomCommands)
                subject.catalog = types.SimpleNamespace(
                    usage_counts=mock.AsyncMock(return_value=[(str(i), 20-i) for i in range(12)]),
                )
                ctx = self.context()
                with mock.patch.object(cog, 'render_ranked_donut_chart', return_value='file') as render:
                    await cog.CustomCommands.comchart.callback(subject, ctx, *args)
                query = subject.catalog.usage_counts.call_args
                self.assertEqual(query.args, (1,))
                self.assertEqual(query.kwargs['channel_id'], channel_id)
                self.assertEqual((query.kwargs['end_day'] - query.kwargs['start_day']).days,
                                 30 if 30 in args else 7)
                self.assertEqual(len(render.call_args.args[0]), 10)
                self.assertEqual(render.call_args.kwargs['other_count'], 19)
                self.assertEqual(ctx.send.call_args.kwargs['file'], 'file')

    async def test_server_chart_does_not_expose_private_usage_in_public(self):
        subject = object.__new__(cog.CustomCommands)
        subject.catalog = types.SimpleNamespace(usage_counts=mock.AsyncMock())
        with self.assertRaises(cog.commands.UserFeedbackCheckFailure):
            await cog.CustomCommands.comchart.callback(subject, self.context(private=False), 'server', 7)
        subject.catalog.usage_counts.assert_not_awaited()


    async def test_empty_usage_has_feedback_and_does_not_render(self):
        subject = object.__new__(cog.CustomCommands)
        subject.catalog = types.SimpleNamespace(usage_counts=mock.AsyncMock(return_value=[]))
        ctx = self.context()
        with mock.patch.object(cog, "render_ranked_donut_chart") as render:
            await cog.CustomCommands.comchart.callback(subject, ctx, "7")
        render.assert_not_called()
        self.assertEqual(ctx.send.call_args.args, ("No recorded custom command uses in this period",))


class CustomCommandsStartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_reports_catalog_initialization_failure(self):
        failure = OSError("database is unavailable")
        bot = types.SimpleNamespace(guilds=[types.SimpleNamespace(id=100)])
        support = types.SimpleNamespace(report_operational_error=mock.AsyncMock())
        catalog = types.SimpleNamespace(
            initialize=mock.AsyncMock(side_effect=failure)
        )

        with mock.patch.object(
            migration_controller,
            "CustomCommandCatalog",
            return_value=catalog,
        ):
            with self.assertRaisesRegex(OSError, "database is unavailable"):
                await migration_controller.build_custom_commands_component(bot, support)

        support.report_operational_error.assert_awaited_once_with(
            guild_id=100,
            source="CustomCommands",
            action="activate replacement startup",
            error=failure,
        )

    async def test_startup_activates_replacement_without_reading_migration_state(self):
        bot = types.SimpleNamespace(guilds=[types.SimpleNamespace(id=100)])
        support = types.SimpleNamespace(report_operational_error=mock.AsyncMock())
        catalog = types.SimpleNamespace(initialize=mock.AsyncMock())
        runtime = object()
        activator = types.SimpleNamespace(activate=mock.AsyncMock(return_value=runtime))

        with (
            mock.patch.object(
                migration_controller,
                "CustomCommandCatalog",
                return_value=catalog,
            ),
            mock.patch.object(
                migration_controller,
                "MigrationStateStore",
                side_effect=AssertionError("migration state must not be read at startup"),
            ),
            mock.patch.object(
                migration_controller,
                "ReplacementActivator",
                return_value=activator,
                create=True,
            ),
        ):
            result = await migration_controller.build_custom_commands_component(
                bot,
                support,
            )

        self.assertIs(result, runtime)
        catalog.initialize.assert_awaited_once()
        activator.activate.assert_awaited_once()
        support.report_operational_error.assert_not_awaited()

    async def test_startup_reports_activation_failure_and_never_returns_migrator(self):
        failure = RuntimeError("replacement registration failed")
        bot = types.SimpleNamespace(guilds=[types.SimpleNamespace(id=100)])
        support = types.SimpleNamespace(report_operational_error=mock.AsyncMock())
        catalog = types.SimpleNamespace(initialize=mock.AsyncMock())
        activator = types.SimpleNamespace(
            activate=mock.AsyncMock(side_effect=failure)
        )

        with (
            mock.patch.object(
                migration_controller,
                "CustomCommandCatalog",
                return_value=catalog,
            ),
            mock.patch.object(
                migration_controller,
                "ReplacementActivator",
                return_value=activator,
                create=True,
            ),
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "replacement registration failed",
            ):
                await migration_controller.build_custom_commands_component(bot, support)

        support.report_operational_error.assert_awaited_once_with(
            guild_id=100,
            source="CustomCommands",
            action="activate replacement startup",
            error=failure,
        )


class CustomCommandSlashTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.subject = object.__new__(cog.CustomCommands)
        self.subject.cc_available = mock.AsyncMock(return_value=True)
        self.subject.cc_names = mock.AsyncMock(return_value=["pipes"])
        self.subject.cc_entries = mock.AsyncMock(return_value=[("pipes", "example")])
        self.subject.run_cc = mock.AsyncMock()
        self.pipes = types.SimpleNamespace(name="pipes")
        self.subject.cc_lookup = mock.AsyncMock(return_value=self.pipes)
        self.interaction = mock.AsyncMock()

    async def invoke(self, entry, **options):
        await self.subject.slash_cc.callback(self.subject, self.interaction, entry, **options)

    async def test_successful_use_removes_private_results_and_ignores_queued_click(self):
        origin = mock.AsyncMock()
        self.subject.run_cc.return_value = True
        view = cog.CommandResults(self.subject, origin, "", [("pipes", "one"), ("pump", "two")], "")
        first, second = (section.accessory for section in view.children[1:])
        click = mock.AsyncMock()
        await asyncio.gather(first.callback(click), second.callback(mock.AsyncMock()))
        self.assertEqual(self.subject.run_cc.await_count, 1)
        click.delete_original_response.assert_awaited_once()

    async def test_navigation_retires_old_buttons_and_timeout_removes_current_page(self):
        origin = mock.AsyncMock()
        names = [(f"pipes{i}", "preview") for i in range(10)]
        self.subject.cc_entries.return_value = names
        first = cog.CommandResults(self.subject, origin, "", names, "")
        click = mock.AsyncMock()
        await first.children[-1].children[1].callback(click)
        edit = click.edit_original_response.await_args.kwargs
        self.assertIn("allowed_mentions", edit)
        self.assertEqual(edit["view"].children[1].text, "**pipes6**\u2003preview")
        await first.children[1].accessory.callback(mock.AsyncMock())
        self.subject.run_cc.assert_not_awaited()
        await first.on_timeout()
        origin.delete_original_response.assert_not_awaited()
        await edit["view"].on_timeout()
        click.delete_original_response.assert_awaited_once()

    async def test_use_starts_closing_picker_while_lookup_is_pending(self):
        deleting = asyncio.Event()
        async def lookup(*_):
            await asyncio.wait_for(deleting.wait(), timeout=1)
            return self.pipes

        self.subject.cc_lookup.side_effect = lookup
        self.subject.run_cc.return_value = False
        view = cog.CommandResults(self.subject, self.interaction, "", [("pipes", "one")], "")
        click = mock.AsyncMock()
        click.delete_original_response.side_effect = deleting.set
        await view.children[1].accessory.callback(click)
        self.assertTrue(view.is_finished())
        self.subject.run_cc.assert_awaited_once()

    async def test_cleanup_retries_only_transient_failures(self):
        unavailable = cog.discord.HTTPException()
        unavailable.status = 503
        forbidden = cog.discord.HTTPException()
        forbidden.status = 403
        gone = cog.discord.NotFound()
        for failures, attempts, reported in (
            ([unavailable, None], 2, False),
            ([unavailable, unavailable], 2, True),
            ([unavailable, gone], 2, False),
            ([forbidden], 1, True),
            ([gone], 1, False),
        ):
            with self.subTest(failures=failures):
                click = mock.AsyncMock()
                click.delete_original_response.side_effect = failures
                self.subject.support = mock.AsyncMock()
                view = cog.CommandResults(self.subject, self.interaction, "", [("pipes", "one")], "")
                self.subject.run_cc.reset_mock()
                with mock.patch.object(asyncio, "sleep", new_callable=mock.AsyncMock):
                    await view.children[1].accessory.callback(click)
                    await view.children[1].accessory.callback(click)
                self.assertEqual(click.delete_original_response.await_count, attempts)
                self.subject.run_cc.assert_awaited_once()
                self.assertEqual(self.subject.support.report_operational_error.await_count, int(reported))

    async def test_error_is_reported_even_if_discord_rejects_private_feedback(self):
        error = RuntimeError("database read failed")
        self.subject.support = mock.AsyncMock()
        self.interaction.response.is_done = mock.Mock(return_value=False)
        self.interaction.response.send_message.side_effect = cog.discord.HTTPException()
        await self.subject.cc_error(self.interaction, error)
        reported = self.subject.support.report_operational_error.await_args.kwargs
        self.assertIs(reported["error"], error)

    async def test_exact_name_forwards_arguments_to_execution(self):
        await self.invoke("PIPES first second", ping=mock.sentinel.member)
        self.interaction.response.defer.assert_awaited_once_with()
        self.interaction.delete_original_response.assert_not_awaited()
        self.subject.run_cc.assert_awaited_once_with(
            self.interaction, self.interaction, self.pipes, "first second", mock.sentinel.member
        )
        self.subject.cc_names.assert_not_awaited()

    async def test_direct_command_cleans_up_public_placeholder_on_failure(self):
        self.subject.run_cc.return_value = False
        await self.invoke("pipes")
        self.interaction.delete_original_response.assert_awaited_once()

    async def test_partial_name_requires_click_even_with_only_one_result(self):
        self.subject.cc_lookup.side_effect = [None, self.pipes]
        await self.invoke("pip")
        self.subject.run_cc.assert_not_awaited()
        message = self.interaction.edit_original_response.await_args.kwargs
        self.interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        section = message["view"].children[1]
        self.assertEqual(section.text, "**pipes**\u2003example")
        click = mock.AsyncMock()
        await section.accessory.callback(click)
        self.subject.run_cc.assert_awaited_once_with(click, self.interaction, self.pipes, "", None)

    async def test_list_is_reserved_and_autocomplete_leaves_room_for_it(self):
        self.subject.cc_names.return_value = [f"list{i}" for i in range(300)]
        choices = await self.subject.cc_complete(self.interaction, "lis")
        self.assertEqual(choices[0].value, "list")
        self.assertEqual(len(choices), 25)
        await self.invoke("list")
        self.subject.cc_entries.assert_awaited_with(self.interaction, "", catalog=True)
        self.subject.run_cc.assert_not_awaited()

    async def test_search_from_replaced_page_gives_private_feedback(self):
        await self.invoke("list")
        view = self.interaction.edit_original_response.await_args.kwargs["view"]
        click = mock.AsyncMock()
        await view.search(click)
        modal = click.response.send_modal.await_args.args[0]
        await view.turn(click, page=0)
        submit = mock.AsyncMock()
        submit.user.id = self.interaction.user.id
        self.subject.bot = mock.AsyncMock()
        await modal.on_submit(submit)
        self.assertTrue(submit.response.send_message.await_args.kwargs["ephemeral"])
        submit.response.defer.assert_not_awaited()
        submit.edit_original_response.assert_not_awaited()

    async def test_full_catalog_page_keeps_labels_balanced_and_previews_visible(self):
        entries = [("🔥" * 98 + str(i), "*" * 56) for i in range(20)]
        view = cog.CommandResults(self.subject, self.interaction, "", entries, "", catalog=True)
        lines = view.children[1].content.splitlines()
        self.assertEqual(len(lines), 20)
        for line, option, (name, _) in zip(lines, view.select.options, entries, strict=True):
            self.assertIn("**\u2003" + r"\*", line)
            self.assertFalse(line.endswith("\\…"))
            self.assertEqual(option.value, name)
        displays = view.children[0].content + view.children[1].content
        self.assertLessEqual(len(displays.encode("utf-16-le")) // 2, 4000)

    async def test_catalog_clips_long_urls_as_text_with_both_ends_visible(self):
        url = "https://example.org/" + "path/" * 80 + "boiler.gif"
        entries = [(str(i), url) for i in range(20)]
        view = cog.CommandResults(self.subject, self.interaction, "", entries, "", catalog=True)
        lines = view.children[1].content.splitlines()
        self.assertEqual(len(lines), 20)
        self.assertTrue(lines[0].startswith("**0**\u2003`https://example.org/"))
        self.assertTrue(lines[0].endswith("boiler.gif`"))
        self.assertIn("\u2026", lines[0])
        displays = view.children[0].content + view.children[1].content
        self.assertLessEqual(len(displays.encode("utf-16-le")) // 2, 4000)

    async def test_catalog_pages_search_and_select_use_the_same_private_message(self):
        entries = [(f"cmd{i}", f"preview {i}") for i in range(21)]
        self.subject.cc_entries.return_value = entries
        await self.invoke("list", ping=mock.sentinel.member)
        first = self.interaction.edit_original_response.await_args.kwargs["view"]
        self.assertEqual(len(first.select.options), 20)
        self.assertIn("preview 19", first.children[1].content)
        navigation = first.children[-1].children
        self.assertEqual([button.label for button in navigation], ["Previous", "Search", "Next"])
        click = mock.AsyncMock()
        await navigation[2].callback(click)
        last = click.edit_original_response.await_args.kwargs["view"]
        self.assertEqual([option.value for option in last.select.options], ["cmd20"])
        await last.children[-1].children[1].callback(click)
        modal = click.response.send_modal.await_args.args[0]
        self.assertIsNotNone(modal.timeout)
        self.assertFalse(modal.term.required)
        modal.term.value = "unmatched"
        submit = mock.AsyncMock()
        submit.user.id = self.interaction.user.id
        self.subject.bot = mock.AsyncMock()
        self.subject.cc_entries.return_value = []
        await modal.on_submit(submit)
        self.subject.cc_entries.assert_awaited_with(submit, "unmatched", catalog=True)
        empty = submit.edit_original_response.await_args.kwargs["view"]
        self.assertIn("No matching", empty.children[0].content)
        self.subject.cc_entries.return_value = entries
        await empty.children[-1].children[-1].callback(click)
        reset = click.edit_original_response.await_args.kwargs["view"]
        self.assertEqual(reset.query, "")
        reset.select.values = ["cmd3"]
        await reset.select.callback(click)
        self.subject.cc_lookup.assert_awaited_once_with(click, "cmd3")
        self.subject.run_cc.assert_awaited_once_with(click, self.interaction, self.pipes, "", mock.sentinel.member)
        click.delete_original_response.assert_awaited_once()

    async def test_revoked_or_deleted_selection_stays_private(self):
        del self.subject.cc_lookup
        self.subject.catalog = types.SimpleNamespace(get=mock.AsyncMock())
        self.subject.runtime = types.SimpleNamespace(can_use=mock.Mock(return_value=False))
        self.subject.bot = types.SimpleNamespace(get_context=mock.AsyncMock())
        click = types.SimpleNamespace(
            guild_id=1, guild=object(), user=object(), channel=object(),
            response=mock.AsyncMock(),
            followup=types.SimpleNamespace(send=mock.AsyncMock()),
            delete_original_response=mock.AsyncMock(),
        )
        for current_record in (object(), None):
            self.subject.catalog.get.return_value = current_record
            view = cog.CommandResults(self.subject, self.interaction, "", [("pipes", "one")], "")
            await view.children[1].accessory.callback(click)
            self.assertTrue(click.followup.send.await_args.kwargs["ephemeral"])
            self.assertTrue(view.is_finished())
            click.delete_original_response.assert_awaited_once()
            click.delete_original_response.reset_mock()
        self.subject.bot.get_context.assert_not_awaited()


class CustomCommandsSurfaceTests(unittest.TestCase):
    def test_transient_views_expire_after_thirty_seconds(self):
        views = (
            cog.CommandListView(
                object(),
                requester_id=200,
                pages=(cog.discord.Embed(description="page"),),
            ),
            cog.RawResponseView(
                object(),
                requester_id=200,
                pages=(cog.discord.Embed(description="page"),),
            ),
            cog.DeleteConfirmationView(
                object(),
                command=types.SimpleNamespace(name="ben"),
                opener_id=200,
            ),
        )

        self.assertEqual([view.timeout for view in views], [30, 30, 30])

    def test_management_and_read_only_paths_preserve_customcom_interface(self):
        root = cog.CustomCommands.customcom
        self.assertEqual(root.name, "customcom")
        self.assertEqual(root.aliases, ["cc"])
        children = {command.name: command for command in root.commands}
        self.assertEqual(
            set(children),
            {
                "raw",
                "search",
                "list",
                "show",
                "create",
                "edit",
                "cooldown",
                "delete",
                "purgelegacy",
            },
        )
        self.assertEqual(
            {command.name for command in children["create"].commands},
            {"simple", "random"},
        )
        for name in ("create", "edit", "cooldown", "delete"):
            self.assertEqual(
                children[name].callback.direct_permissions,
                {"manage_messages": True},
            )
        self.assertTrue(children["purgelegacy"].hidden)
        self.assertTrue(children["purgelegacy"].callback.guild_only)
        self.assertEqual(
            children["purgelegacy"].callback.direct_permissions,
            {"manage_messages": True},
        )

    def test_migration_uses_a_separate_hidden_management_path(self):
        root = migration_controller.CustomCommandsMigration.nhcustomcom
        self.assertEqual(root.name, "nhcustomcom")
        self.assertTrue(root.hidden)
        migrate = next(command for command in root.commands if command.name == "migrate")
        self.assertEqual(
            {command.name for command in migrate.commands},
            {"plan", "apply", "forgetguild"},
        )


class CustomCommandsLegacyPurgeTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _subject():
        subject = object.__new__(cog.CustomCommands)
        subject._data_root = Path("custom-commands-data")
        subject._legacy_config = object()
        subject._log_moderation_action = mock.AsyncMock()
        command = types.SimpleNamespace(cog=subject)
        bot = types.SimpleNamespace(
            extensions={},
            _config=types.SimpleNamespace(
                packages=mock.AsyncMock(return_value=["NHCogs"])
            ),
        )
        bot.get_cog = lambda name: subject if name == "CustomCommands" else None
        bot.get_command = lambda name: command if name in {"customcom", "cc"} else None
        subject.bot = bot
        return subject

    @staticmethod
    def _ctx():
        return types.SimpleNamespace(
            clean_prefix="!",
            guild=types.SimpleNamespace(id=100),
            author=types.SimpleNamespace(id=200, __str__=lambda self: "Moderator"),
            send=mock.AsyncMock(),
        )

    async def test_plan_reports_targets_without_purging(self):
        subject = self._subject()
        ctx = self._ctx()
        status = types.SimpleNamespace(
            active_command_count=12,
            legacy_command_count=3,
            artifact_file_count=2,
            artifact_bytes=1536,
            migration_state_present=True,
            is_clean=False,
        )
        inspect = mock.AsyncMock(return_value=status)
        purge = mock.AsyncMock()

        with (
            mock.patch.object(cog, "inspect_legacy_data", inspect, create=True),
            mock.patch.object(cog, "purge_legacy_data", purge, create=True),
        ):
            await cog.CustomCommands.cc_purgelegacy.callback(subject, ctx, None)

        purge.assert_not_awaited()
        sent = ctx.send.await_args.kwargs
        description = sent["embed"].description
        self.assertIn("Active SQLite commands: 12", description)
        self.assertIn("Legacy Config commands: 3", description)
        self.assertIn("Migration artifact files: 2", description)
        self.assertIn("Migration state table: present", description)
        self.assertIn("!customcom purgelegacy confirm", description)

    async def test_confirmation_purges_and_logs_only_after_exact_token(self):
        subject = self._subject()
        ctx = self._ctx()
        clean = types.SimpleNamespace(
            active_command_count=12,
            legacy_command_count=0,
            artifact_file_count=0,
            artifact_bytes=0,
            migration_state_present=False,
            is_clean=True,
        )
        purge = mock.AsyncMock(return_value=clean)

        with mock.patch.object(cog, "purge_legacy_data", purge, create=True):
            with self.assertRaises(cog.commands.UserFeedbackCheckFailure):
                await cog.CustomCommands.cc_purgelegacy.callback(
                    subject,
                    ctx,
                    "CONFIRM",
                )
            await cog.CustomCommands.cc_purgelegacy.callback(
                subject,
                ctx,
                "confirm",
            )

        purge.assert_awaited_once_with(
            subject._legacy_config,
            subject._data_root,
            subject._data_root / "custom_commands.sqlite",
        )
        subject._log_moderation_action.assert_awaited_once()
        self.assertEqual(ctx.send.await_count, 1)
        self.assertEqual(
            ctx.send.await_args.kwargs["embed"].title,
            "Legacy CustomCom data removed",
        )

    async def test_confirmation_exposes_only_safety_refusal_as_user_feedback(self):
        subject = self._subject()
        ctx = self._ctx()
        safety_refusal = cog.LegacyCleanupPreconditionError(
            "active catalog is empty"
        )
        operational_failure = cog.LegacyCleanupError(
            "database failed its integrity check"
        )

        with mock.patch.object(
            cog,
            "purge_legacy_data",
            mock.AsyncMock(side_effect=safety_refusal),
            create=True,
        ):
            with self.assertRaisesRegex(
                cog.commands.UserFeedbackCheckFailure,
                "active catalog is empty",
            ):
                await cog.CustomCommands.cc_purgelegacy.callback(
                    subject,
                    ctx,
                    "confirm",
                )

        with mock.patch.object(
            cog,
            "purge_legacy_data",
            mock.AsyncMock(side_effect=operational_failure),
            create=True,
        ):
            with self.assertRaises(cog.LegacyCleanupError) as raised:
                await cog.CustomCommands.cc_purgelegacy.callback(
                    subject,
                    ctx,
                    "confirm",
                )

        self.assertIs(raised.exception, operational_failure)

    async def test_plan_refuses_when_replacement_does_not_own_both_commands(self):
        subject = self._subject()
        ctx = self._ctx()
        subject.bot.get_command = lambda name: types.SimpleNamespace(
            cog=subject if name == "customcom" else object()
        )
        inspect = mock.AsyncMock()

        with mock.patch.object(cog, "inspect_legacy_data", inspect, create=True):
            with self.assertRaisesRegex(
                cog.commands.UserFeedbackCheckFailure,
                "does not own the cc command",
            ):
                await cog.CustomCommands.cc_purgelegacy.callback(subject, ctx, None)

        inspect.assert_not_awaited()


class CustomCommandsCommandErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_command_error_is_delegated_to_operational_support(self):
        handler = cog.CustomCommands.cog_command_error
        subject = object.__new__(cog.CustomCommands)
        subject.support = types.SimpleNamespace(handle_command_error=mock.AsyncMock())
        ctx = types.SimpleNamespace()
        error = cog.commands.UserFeedbackCheckFailure("expected")

        await handler(subject, ctx, error)

        subject.support.handle_command_error.assert_awaited_once_with(
            ctx,
            error,
            source="CustomCommands",
        )


class CustomCommandsCopyTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_and_edit_open_workflows_in_any_channel(self):
        for view_channel in (True, False):
            with self.subTest(view_channel=view_channel):
                stored = types.SimpleNamespace(
                    name="existing", revision=1, cooldowns={}, access=AccessRules(user_ids=(200,)),
                    responses=(types.SimpleNamespace(content="response", weight=100, response_id="id"),),
                )
                subject = object.__new__(cog.CustomCommands)
                subject.catalog = types.SimpleNamespace(
                    normalize_name=lambda name: name,
                    get=mock.AsyncMock(side_effect=(None, stored)),
                )
                subject.bot = types.SimpleNamespace(all_commands={})
                subject.workflows = types.SimpleNamespace(open=mock.AsyncMock())
                ctx = types.SimpleNamespace(
                    guild=types.SimpleNamespace(id=100, default_role=object()),
                    channel=types.SimpleNamespace(
                        permissions_for=lambda _, public=view_channel: types.SimpleNamespace(
                            view_channel=public,
                        ),
                    ),
                    send=mock.AsyncMock(),
                )
                await cog.CustomCommands.cc_create.callback(subject, ctx, "new")
                await cog.CustomCommands.cc_edit.callback(subject, ctx, "existing")
                self.assertEqual(subject.workflows.open.await_count, 2)
                self.assertEqual(subject.workflows.open.await_args.args[1].access, stored.access)
                ctx.send.assert_not_awaited()

    async def test_response_previews_hide_commands_from_ineligible_members(self):
        command = types.SimpleNamespace(
            name="secret", access=AccessRules(user_ids=(999,)),
            responses=(types.SimpleNamespace(content="private response"),),
        )
        subject = object.__new__(cog.CustomCommands)
        subject.catalog = types.SimpleNamespace(get=mock.AsyncMock(return_value=command))
        ctx = types.SimpleNamespace(
            guild=types.SimpleNamespace(id=100),
            author=types.SimpleNamespace(id=200, roles=[]),
            channel=types.SimpleNamespace(id=10),
            send=mock.AsyncMock(),
        )
        for callback in (cog.CustomCommands.cc_show.callback,
                         cog.CustomCommands.cc_raw.callback):
            with self.subTest(callback=callback.__name__):
                ctx.send.reset_mock()
                await callback(subject, ctx, "secret")
                ctx.send.assert_awaited_once_with("That custom command doesn't exist")


    async def test_show_does_not_repeat_the_command_name_in_its_body(self):
        command = types.SimpleNamespace(
            name="spoodie",
            author_id=200,
            author_name="Moderator",
            created_at=types.SimpleNamespace(isoformat=lambda: "created"),
            edited_at=None,
            revision=3,
            cooldowns={},
            responses=(types.SimpleNamespace(weight=100, content="response"),),
            access=AccessRules(),
        )
        subject = object.__new__(cog.CustomCommands)
        subject.catalog = types.SimpleNamespace(get=mock.AsyncMock(return_value=command))
        ctx = types.SimpleNamespace(
            guild=types.SimpleNamespace(
                id=100,
                get_member=lambda _user_id: None,
            ),
            author=types.SimpleNamespace(id=200),
            channel=types.SimpleNamespace(id=10),
            send=mock.AsyncMock(),
        )
        cog.menus.menu.reset_mock()

        await cog.CustomCommands.cc_show.callback(subject, ctx, "spoodie")

        embed = cog.menus.menu.await_args.args[1][0]
        self.assertEqual(embed.title, "Custom command: spoodie")
        self.assertNotIn("Command: spoodie", embed.description)

    async def test_create_and_cooldown_validation_use_concise_copy(self):
        subject = object.__new__(cog.CustomCommands)
        subject.bot = types.SimpleNamespace(all_commands={"hello": object()})
        subject.catalog = types.SimpleNamespace(
            normalize_name=lambda _name: "hello",
            get=mock.AsyncMock(
                return_value=types.SimpleNamespace(cooldowns={})
            ),
        )
        subject.workflows = types.SimpleNamespace(open=mock.AsyncMock())
        ctx = types.SimpleNamespace(
            guild=types.SimpleNamespace(id=100, default_role=object()),
            channel=types.SimpleNamespace(
                permissions_for=lambda _: types.SimpleNamespace(view_channel=False),
            ),
            send=mock.AsyncMock(),
        )

        await subject._open_create_workflow(ctx, "hello", None)
        ctx.send.assert_awaited_once_with("A bot command already uses that name")

        ctx.send.reset_mock()
        await cog.CustomCommands.cc_cooldown.callback(
            subject,
            ctx,
            "hello",
            10,
            per="invalid",
        )
        ctx.send.assert_awaited_once_with(
            "Cooldown scope must be member, channel, or guild"
        )


class CustomCommandsListTests(unittest.IsolatedAsyncioTestCase):
    async def test_commands_lists_only_visible_and_usable_commands(self):
        restricted = AccessRules(user_ids=(200,), channel_ids=(10,))
        stored = (
            types.SimpleNamespace(name="open", responses=(types.SimpleNamespace(content="hello"),),
                                  access=AccessRules()),
            types.SimpleNamespace(name="allowed", responses=(types.SimpleNamespace(content="visible"),),
                                  access=restricted),
            types.SimpleNamespace(name="blocked", responses=(types.SimpleNamespace(content="secret"),),
                                  access=AccessRules(user_ids=(999,))),
            types.SimpleNamespace(name="hidden", responses=(types.SimpleNamespace(content="hidden"),),
                                  access=AccessRules(user_ids=(200,), hide_preview=True)),
        )
        subject, ctx, _message = self._subject_and_ctx(stored=stored)
        ctx.guild.default_role = object()
        ctx.author.roles = []
        ctx.channel = types.SimpleNamespace(
            id=10,
            permissions_for=lambda _: types.SimpleNamespace(view_channel=True),
        )
        await cog.CustomCommands.public_commands.callback(subject, ctx)
        description = ctx.send.call_args.kwargs["embed"].description
        self.assertIn("/cc open", description)
        self.assertIn("/cc allowed", description)
        self.assertNotIn("blocked", description)
        self.assertIn("/cc hidden** - [redacted]", description)
        self.assertNotIn("**/cc hidden** - hidden", description)
        ctx.send.reset_mock()
        ctx.channel.id = 11
        await cog.CustomCommands.public_commands.callback(subject, ctx)
        self.assertNotIn("/cc allowed", ctx.send.call_args.kwargs["embed"].description)

    @staticmethod
    def _subject_and_ctx(command_count=16, *, stored=None):
        if stored is None:
            stored = tuple(
                types.SimpleNamespace(
                    name=f"command{index:02}",
                    access=AccessRules(),
                    responses=(
                        types.SimpleNamespace(
                            content="**first**\n\tsecond   " + "x" * 80
                        ),
                    ),
                )
                for index in range(command_count)
            )
        subject = object.__new__(cog.CustomCommands)
        subject.catalog = types.SimpleNamespace(
            list_commands=mock.AsyncMock(return_value=stored)
        )
        message = types.SimpleNamespace(
            edit=mock.AsyncMock(),
            delete=mock.AsyncMock(),
        )
        ctx = types.SimpleNamespace(
            guild=types.SimpleNamespace(id=100),
            author=types.SimpleNamespace(id=200),
            channel=types.SimpleNamespace(id=10),
            clean_prefix="!",
            send=mock.AsyncMock(return_value=message),
        )
        return subject, ctx, message

    async def test_commands_is_a_standalone_public_list_command(self):
        command = getattr(cog.CustomCommands, "public_commands", None)
        self.assertIsNotNone(command)
        self.assertEqual(command.name, "commands")
        self.assertIsNone(command.parent)
        self.assertTrue(command.callback.guild_only)
        subject, ctx, message = self._subject_and_ctx()

        await command.callback(subject, ctx)

        subject.catalog.list_commands.assert_awaited_once_with(100)
        sent = ctx.send.await_args.kwargs
        self.assertEqual(sent["embed"].title, "Custom Command List")
        self.assertEqual(len(sent["embed"].description.splitlines()), 15)
        self.assertIs(sent["view"].message, message)

    async def test_list_sends_fifteen_single_line_entries_per_page(self):
        subject, ctx, message = self._subject_and_ctx()

        await cog.CustomCommands.cc_list.callback(subject, ctx)

        ctx.send.assert_awaited_once()
        sent = ctx.send.await_args.kwargs
        first_page = sent["embed"]
        self.assertEqual(first_page.title, "Custom Command List")
        self.assertEqual(len(first_page.description.splitlines()), 15)
        self.assertEqual(first_page.footer, "Page 1/2")
        self.assertTrue(
            first_page.description.startswith(
                r"**/cc command00** - \*\*first\*\* second "
            )
        )
        self.assertNotIn("simple", first_page.description)
        self.assertNotIn("random", first_page.description)
        self.assertNotIn("·", first_page.description)
        self.assertEqual(
            [(item.label, item.emoji) for item in sent["view"].children],
            [("Previous", None), ("X", None), ("Next", None)],
        )
        self.assertIs(sent["view"].message, message)
        self.assertIsNone(sent["allowed_mentions"])

    async def test_list_buttons_navigate_and_close_the_message(self):
        subject, ctx, message = self._subject_and_ctx()
        await cog.CustomCommands.cc_list.callback(subject, ctx)
        view = ctx.send.await_args.kwargs["view"]
        previous, close, next_button = view.children
        self.assertTrue(previous.disabled)
        self.assertFalse(close.disabled)
        self.assertFalse(next_button.disabled)
        interaction = types.SimpleNamespace(
            response=types.SimpleNamespace(
                defer=mock.AsyncMock(),
                edit_message=mock.AsyncMock(),
            )
        )

        await next_button.callback(interaction)

        edited = interaction.response.edit_message.await_args.kwargs
        self.assertEqual(edited["embed"].footer, "Page 2/2")
        self.assertEqual(len(edited["embed"].description.splitlines()), 1)
        self.assertFalse(previous.disabled)
        self.assertTrue(next_button.disabled)

        await close.callback(interaction)

        interaction.response.defer.assert_awaited_once()
        message.delete.assert_awaited_once()

    async def test_expired_list_click_keeps_the_current_page_and_stays_quiet(self):
        subject, ctx, message = self._subject_and_ctx()
        subject.support = types.SimpleNamespace(
            report_operational_error=mock.AsyncMock()
        )
        await cog.CustomCommands.cc_list.callback(subject, ctx)
        view = ctx.send.await_args.kwargs["view"]
        previous, close, next_button = view.children
        expired = _not_found(10062)
        failed = types.SimpleNamespace(
            is_done=lambda: False,
            edit_message=mock.AsyncMock(side_effect=expired),
            defer=mock.AsyncMock(side_effect=expired),
            send_message=mock.AsyncMock(),
        )
        interaction = types.SimpleNamespace(
            guild=types.SimpleNamespace(id=100),
            channel=types.SimpleNamespace(id=10),
            response=failed,
            followup=types.SimpleNamespace(send=mock.AsyncMock()),
        )

        await next_button.callback(interaction)
        await close.callback(interaction)
        await view.on_error(interaction, expired, next_button)

        self.assertTrue(previous.disabled)
        self.assertFalse(next_button.disabled)
        message.delete.assert_not_awaited()
        subject.support.report_operational_error.assert_not_awaited()
        failed.send_message.assert_not_awaited()
        interaction.followup.send.assert_not_awaited()

        failed.edit_message = mock.AsyncMock()
        await next_button.callback(interaction)
        self.assertEqual(
            failed.edit_message.await_args.kwargs["embed"].footer,
            "Page 2/2",
        )
        self.assertFalse(previous.disabled)
        self.assertTrue(next_button.disabled)

        failed.edit_message = mock.AsyncMock(side_effect=expired)
        await previous.callback(interaction)
        self.assertFalse(previous.disabled)
        self.assertTrue(next_button.disabled)

        failed.edit_message = mock.AsyncMock()
        await previous.callback(interaction)
        self.assertEqual(
            failed.edit_message.await_args.kwargs["embed"].footer,
            "Page 1/2",
        )

    async def test_older_expired_list_click_does_not_rewind_a_newer_page(self):
        subject, ctx, _message = self._subject_and_ctx(command_count=31)
        await cog.CustomCommands.cc_list.callback(subject, ctx)
        view = ctx.send.await_args.kwargs["view"]
        next_button = view.children[2]
        started = asyncio.Event()
        release = asyncio.Event()

        async def stale_edit(**_kwargs):
            started.set()
            await release.wait()
            raise _not_found(10062)

        stale = types.SimpleNamespace(
            response=types.SimpleNamespace(edit_message=stale_edit)
        )
        fresh = types.SimpleNamespace(
            response=types.SimpleNamespace(edit_message=mock.AsyncMock())
        )
        older = asyncio.create_task(next_button.callback(stale))
        await started.wait()
        await next_button.callback(fresh)
        release.set()
        await older

        self.assertEqual(
            fresh.response.edit_message.await_args.kwargs["embed"].footer,
            "Page 3/3",
        )
        self.assertFalse(view.children[0].disabled)
        self.assertTrue(next_button.disabled)

    async def test_two_overlapping_expired_next_clicks_stay_on_the_original_page(self):
        subject, ctx, _message = self._subject_and_ctx(command_count=31)
        await cog.CustomCommands.cc_list.callback(subject, ctx)
        view = ctx.send.await_args.kwargs["view"]

        await _two_expired_next_clicks(view.children[2])

        self.assertTrue(view.children[0].disabled)
        self.assertFalse(view.children[2].disabled)
        follow = types.SimpleNamespace(
            response=types.SimpleNamespace(edit_message=mock.AsyncMock())
        )
        await view.children[2].callback(follow)
        self.assertEqual(
            follow.response.edit_message.await_args.kwargs["embed"].footer,
            "Page 2/3",
        )

    async def test_two_overlapping_expired_next_clicks_stay_on_the_accepted_page(self):
        subject, ctx, _message = self._subject_and_ctx(command_count=60)
        await cog.CustomCommands.cc_list.callback(subject, ctx)
        view = ctx.send.await_args.kwargs["view"]
        accepted = types.SimpleNamespace(
            response=types.SimpleNamespace(edit_message=mock.AsyncMock())
        )
        await view.children[2].callback(accepted)
        self.assertEqual(
            accepted.response.edit_message.await_args.kwargs["embed"].footer,
            "Page 2/4",
        )

        await _two_expired_next_clicks(view.children[2])

        follow = types.SimpleNamespace(
            response=types.SimpleNamespace(edit_message=mock.AsyncMock())
        )
        await view.children[2].callback(follow)
        self.assertEqual(
            follow.response.edit_message.await_args.kwargs["embed"].footer,
            "Page 3/4",
        )

    async def test_older_success_after_a_newer_expired_click_stays_visible(self):
        subject, ctx, _message = self._subject_and_ctx(command_count=60)
        await cog.CustomCommands.cc_list.callback(subject, ctx)
        view = ctx.send.await_args.kwargs["view"]
        next_button = view.children[2]
        older_started = asyncio.Event()
        release_older = asyncio.Event()

        async def older_edit(**_kwargs):
            older_started.set()
            await release_older.wait()

        async def newer_edit(**_kwargs):
            raise _not_found(10062)

        older = asyncio.create_task(
            next_button.callback(
                types.SimpleNamespace(
                    response=types.SimpleNamespace(edit_message=older_edit)
                )
            )
        )
        await older_started.wait()
        newer = asyncio.create_task(
            next_button.callback(
                types.SimpleNamespace(
                    response=types.SimpleNamespace(edit_message=newer_edit)
                )
            )
        )
        await newer
        release_older.set()
        await older

        follow = types.SimpleNamespace(
            response=types.SimpleNamespace(edit_message=mock.AsyncMock())
        )
        await next_button.callback(follow)
        self.assertEqual(
            follow.response.edit_message.await_args.kwargs["embed"].footer,
            "Page 3/4",
        )

    async def test_unrelated_list_not_found_is_still_reported(self):
        subject, ctx, message = self._subject_and_ctx()
        subject.support = types.SimpleNamespace(
            report_operational_error=mock.AsyncMock()
        )
        message.id = 300
        await cog.CustomCommands.cc_list.callback(subject, ctx)
        view = ctx.send.await_args.kwargs["view"]
        missing = _not_found(10008)
        interaction = types.SimpleNamespace(
            guild=types.SimpleNamespace(id=100),
            channel=types.SimpleNamespace(id=10),
            response=types.SimpleNamespace(
                is_done=lambda: False,
                edit_message=mock.AsyncMock(side_effect=missing),
                defer=mock.AsyncMock(side_effect=missing),
                send_message=mock.AsyncMock(),
            ),
            followup=types.SimpleNamespace(send=mock.AsyncMock()),
        )

        with self.assertRaises(cog.discord.NotFound) as caught:
            await view.children[2].callback(interaction)
        self.assertIs(caught.exception, missing)
        self.assertTrue(view.children[0].disabled)
        self.assertFalse(view.children[2].disabled)

        with self.assertRaises(cog.discord.NotFound) as close_caught:
            await view.children[1].callback(interaction)
        self.assertIs(close_caught.exception, missing)
        message.delete.assert_not_awaited()

        await view.on_error(interaction, missing, view.children[2])

        subject.support.report_operational_error.assert_awaited_once_with(
            guild_id=100,
            source="CustomCommands",
            action="browse custom command list",
            error=missing,
            channel_id=10,
            message_id=300,
        )
        interaction.response.send_message.assert_awaited_once_with(
            "Could not update the command list. The error was reported",
            ephemeral=True,
        )

    async def test_list_controls_are_invoker_owned_and_disappear_on_timeout(self):
        subject, ctx, message = self._subject_and_ctx()
        subject._report_view_timeout_error = mock.AsyncMock()
        await cog.CustomCommands.cc_list.callback(subject, ctx)
        view = ctx.send.await_args.kwargs["view"]
        denied_response = types.SimpleNamespace(send_message=mock.AsyncMock())
        denied = types.SimpleNamespace(
            user=types.SimpleNamespace(id=201),
            response=denied_response,
        )

        self.assertFalse(await view.interaction_check(denied))
        denied_response.send_message.assert_awaited_once_with(
            "Only the person who ran this command can use these controls",
            ephemeral=True,
        )
        self.assertTrue(
            await view.interaction_check(
                types.SimpleNamespace(user=types.SimpleNamespace(id=200))
            )
        )

        await view.on_timeout()

        message.edit.assert_awaited_once_with(view=None)
        subject._report_view_timeout_error.assert_not_awaited()

    async def test_list_timeout_edit_failure_is_reported(self):
        subject, ctx, message = self._subject_and_ctx()
        failure = RuntimeError("message edit failed")
        message.edit.side_effect = failure
        subject._report_view_timeout_error = mock.AsyncMock()
        await cog.CustomCommands.cc_list.callback(subject, ctx)
        view = ctx.send.await_args.kwargs["view"]

        await view.on_timeout()

        subject._report_view_timeout_error.assert_awaited_once_with(
            message,
            action="expire custom command list",
            error=failure,
        )

    async def test_list_keeps_escaped_long_entries_within_embed_limits(self):
        stored = tuple(
            types.SimpleNamespace(
                name=f"cmd{index:02}" + "*" * 95,
                access=AccessRules(),
                responses=(types.SimpleNamespace(content="*" * 52),),
            )
            for index in range(30)
        )
        subject, ctx, _message = self._subject_and_ctx(stored=stored)
        await cog.CustomCommands.cc_list.callback(subject, ctx)
        sent = ctx.send.await_args.kwargs
        view = sent["view"]
        next_button = view.children[2]
        descriptions = [sent["embed"].description]
        interaction = types.SimpleNamespace(
            response=types.SimpleNamespace(edit_message=mock.AsyncMock())
        )

        while not next_button.disabled:
            await next_button.callback(interaction)
            descriptions.append(
                interaction.response.edit_message.await_args.kwargs[
                    "embed"
                ].description
            )

        self.assertTrue(all(len(page) <= 3_800 for page in descriptions))
        self.assertTrue(
            all(len(page.splitlines()) <= 15 for page in descriptions)
        )
        rendered = "\n".join(descriptions)
        for index in range(30):
            self.assertEqual(rendered.count(f"cmd{index:02}"), 1)


class CustomCommandsMessageListenerTests(unittest.IsolatedAsyncioTestCase):
    def _subject(self):
        subject = object.__new__(cog.CustomCommands)
        subject.bot = types.SimpleNamespace(
            cog_disabled_in_guild=mock.AsyncMock(return_value=False)
        )
        subject.support = types.SimpleNamespace(
            report_operational_error=mock.AsyncMock()
        )
        subject.workflows = types.SimpleNamespace(
            on_message=mock.AsyncMock(return_value=False)
        )
        subject.runtime = types.SimpleNamespace(handle_message=mock.AsyncMock())
        return subject

    @staticmethod
    def _message():
        return types.SimpleNamespace(
            id=300,
            guild=types.SimpleNamespace(id=100),
            channel=types.SimpleNamespace(id=200, parent=object()),
        )

    async def test_listener_reports_unexpected_workflow_dispatch_failure(self):
        subject = self._subject()
        message = self._message()
        failure = RuntimeError("workflow dispatch failed")
        subject.workflows.on_message.side_effect = failure

        await subject.on_message_without_command(message)

        subject.runtime.handle_message.assert_not_awaited()
        subject.support.report_operational_error.assert_awaited_once_with(
            guild_id=100,
            source="CustomCommands",
            action="process custom command message",
            error=failure,
            channel_id=200,
            thread_id=200,
            message_id=300,
        )

    async def test_listener_reports_unexpected_runtime_dispatch_failure(self):
        subject = self._subject()
        message = self._message()
        failure = RuntimeError("runtime dispatch failed")
        subject.runtime.handle_message.side_effect = failure

        await subject.on_message_without_command(message)

        subject.support.report_operational_error.assert_awaited_once_with(
            guild_id=100,
            source="CustomCommands",
            action="process custom command message",
            error=failure,
            channel_id=200,
            thread_id=200,
            message_id=300,
        )


class CustomCommandsRawTests(unittest.IsolatedAsyncioTestCase):
    async def test_raw_view_accepts_discord_message_component_updates(self):
        view = cog.RawResponseView(
            object(),
            requester_id=200,
            pages=(cog.discord.Embed(description="page"),),
        )
        components = [object()]

        cog.discord.ui.ViewStore.update_from_message(view, components)

        self.assertIs(view.refreshed_components, components)

    async def test_raw_uses_an_invoker_owned_button_view_and_exact_code_block(self):
        stored = types.SimpleNamespace(
            name="ben",
            access=AccessRules(),
            responses=(
                types.SimpleNamespace(content="first   response  "),
                types.SimpleNamespace(content="second response"),
            ),
        )
        subject = object.__new__(cog.CustomCommands)
        subject.catalog = types.SimpleNamespace(
            get=mock.AsyncMock(return_value=stored)
        )
        ctx = types.SimpleNamespace(
            guild=types.SimpleNamespace(id=100),
            author=types.SimpleNamespace(id=200),
            channel=types.SimpleNamespace(id=10),
            send=mock.AsyncMock(return_value=types.SimpleNamespace()),
        )

        await cog.CustomCommands.cc_raw.callback(subject, ctx, "ben")

        ctx.send.assert_awaited_once()
        call = ctx.send.await_args
        self.assertEqual(call.kwargs["embed"].description, "```\nfirst   response  \n```")
        self.assertEqual(
            [item.label for item in call.kwargs["view"].children],
            ["Previous", "Next"],
        )
        view = call.kwargs["view"]
        previous, next_button = view.children
        self.assertTrue(previous.disabled)
        self.assertFalse(next_button.disabled)
        interaction = types.SimpleNamespace(
            response=types.SimpleNamespace(edit_message=mock.AsyncMock())
        )

        await next_button.callback(interaction)

        edited = interaction.response.edit_message.await_args.kwargs
        self.assertEqual(edited["embed"].description, "```\nsecond response\n```")
        self.assertFalse(previous.disabled)
        self.assertTrue(next_button.disabled)

    async def test_raw_timeout_reports_a_failed_message_edit(self):
        subject = object.__new__(cog.CustomCommands)
        subject.support = types.SimpleNamespace(
            report_operational_error=mock.AsyncMock()
        )
        view = cog.RawResponseView(
            subject,
            requester_id=200,
            pages=(cog.discord.Embed(description="page"),),
        )
        failure = RuntimeError("message edit failed")
        view.message = types.SimpleNamespace(
            id=300,
            guild=types.SimpleNamespace(id=100),
            channel=types.SimpleNamespace(id=200),
            edit=mock.AsyncMock(side_effect=failure),
        )

        await view.on_timeout()

        subject.support.report_operational_error.assert_awaited_once_with(
            guild_id=100,
            source="CustomCommands",
            action="expire raw custom command response browser",
            error=failure,
            channel_id=200,
            message_id=300,
        )

    async def test_raw_pagination_error_is_reported_to_the_user(self):
        subject = object.__new__(cog.CustomCommands)
        subject.support = types.SimpleNamespace(
            report_operational_error=mock.AsyncMock()
        )
        view = cog.RawResponseView(
            subject,
            requester_id=200,
            pages=(cog.discord.Embed(description="page"),),
        )
        failure = RuntimeError("page failed")
        interaction = types.SimpleNamespace(
            guild=types.SimpleNamespace(id=100),
            channel=types.SimpleNamespace(id=200),
            response=types.SimpleNamespace(
                is_done=lambda: False,
                send_message=mock.AsyncMock(),
            ),
            followup=types.SimpleNamespace(send=mock.AsyncMock()),
        )

        await view.on_error(interaction, failure, object())

        interaction.response.send_message.assert_awaited_once_with(
            "Could not change the page. The error was reported",
            ephemeral=True,
        )

    async def test_expired_raw_page_click_keeps_the_page_and_stays_quiet(self):
        subject = object.__new__(cog.CustomCommands)
        subject.support = types.SimpleNamespace(
            report_operational_error=mock.AsyncMock()
        )
        view = cog.RawResponseView(
            subject,
            requester_id=200,
            pages=(
                cog.discord.Embed(description="first"),
                cog.discord.Embed(description="second"),
            ),
        )
        previous, next_button = view.children
        expired = _not_found(10062)
        interaction = types.SimpleNamespace(
            guild=types.SimpleNamespace(id=100),
            channel=types.SimpleNamespace(id=200),
            response=types.SimpleNamespace(
                is_done=lambda: False,
                edit_message=mock.AsyncMock(side_effect=expired),
                send_message=mock.AsyncMock(),
            ),
            followup=types.SimpleNamespace(send=mock.AsyncMock()),
        )

        await next_button.callback(interaction)
        await view.on_error(interaction, expired, next_button)

        self.assertTrue(previous.disabled)
        self.assertFalse(next_button.disabled)
        subject.support.report_operational_error.assert_not_awaited()
        interaction.response.send_message.assert_not_awaited()
        interaction.followup.send.assert_not_awaited()

        interaction.response.edit_message = mock.AsyncMock()
        await next_button.callback(interaction)
        self.assertEqual(
            interaction.response.edit_message.await_args.kwargs["embed"].description,
            "second",
        )

    async def test_raw_uses_one_exact_transcript_when_a_response_has_a_code_fence(self):
        responses = (
            types.SimpleNamespace(content="before  "),
            types.SimpleNamespace(content="```py\nvalue = 1\n```  "),
        )
        stored = types.SimpleNamespace(name="ben", responses=responses, access=AccessRules())
        subject = object.__new__(cog.CustomCommands)
        subject.catalog = types.SimpleNamespace(
            get=mock.AsyncMock(return_value=stored)
        )
        ctx = types.SimpleNamespace(
            guild=types.SimpleNamespace(id=100),
            author=types.SimpleNamespace(id=200),
            channel=types.SimpleNamespace(id=10),
            send=mock.AsyncMock(return_value=types.SimpleNamespace()),
        )

        await cog.CustomCommands.cc_raw.callback(subject, ctx, "ben")

        sent_file = ctx.send.await_args.kwargs["file"]
        self.assertEqual(sent_file.filename, "ben-responses.txt")
        transcript = sent_file.fp.getvalue()
        for index, response in enumerate(responses, start=1):
            encoded = response.content.encode()
            marker = f"===== Response {index}: {len(encoded)} bytes =====\n".encode()
            start = transcript.index(marker) + len(marker)
            self.assertEqual(transcript[start : start + len(encoded)], encoded)


class CustomCommandsDeleteViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_confirmed_delete_replaces_prompt_with_compact_result(self):
        subject = object.__new__(cog.CustomCommands)
        subject.catalog = types.SimpleNamespace(delete=mock.AsyncMock())
        subject._log_moderation_action = mock.AsyncMock()
        command = types.SimpleNamespace(
            guild_id=100,
            name="spoodie",
            revision=3,
        )
        view = cog.DeleteConfirmationView(subject, command=command, opener_id=200)
        view.message = types.SimpleNamespace(edit=mock.AsyncMock())
        interaction = types.SimpleNamespace(
            guild=types.SimpleNamespace(id=100),
            user="moderator",
            response=types.SimpleNamespace(defer=mock.AsyncMock()),
        )

        await view.children[0].callback(interaction)

        edited = view.message.edit.await_args.kwargs
        self.assertEqual(edited["embed"].title, "Deleted")
        self.assertEqual(edited["embed"].description, "`spoodie`")
        self.assertIsNone(edited["view"])

    async def test_cancelled_and_timed_out_delete_prompts_remove_controls(self):
        for status in ("Cancelled", "Timed out"):
            with self.subTest(status=status):
                command = types.SimpleNamespace(name="spoodie")
                view = cog.DeleteConfirmationView(
                    object(),
                    command=command,
                    opener_id=200,
                )
                view.message = types.SimpleNamespace(edit=mock.AsyncMock())

                if status == "Cancelled":
                    interaction = types.SimpleNamespace(
                        response=types.SimpleNamespace(defer=mock.AsyncMock())
                    )
                    await view.children[1].callback(interaction)
                else:
                    await view.on_timeout()

                edited = view.message.edit.await_args.kwargs
                self.assertEqual(edited["embed"].title, status)
                self.assertEqual(edited["embed"].description, "`spoodie`")
                self.assertIsNone(edited["view"])


class CustomCommandsDeleteTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_timeout_reports_a_failed_message_edit(self):
        subject = object.__new__(cog.CustomCommands)
        subject.support = types.SimpleNamespace(
            report_operational_error=mock.AsyncMock()
        )
        command = types.SimpleNamespace(name="ben")
        view = cog.DeleteConfirmationView(subject, command=command, opener_id=200)
        failure = RuntimeError("message edit failed")
        view.message = types.SimpleNamespace(
            id=300,
            guild=types.SimpleNamespace(id=100),
            channel=types.SimpleNamespace(id=200),
            edit=mock.AsyncMock(side_effect=failure),
        )

        await view.on_timeout()

        subject.support.report_operational_error.assert_awaited_once_with(
            guild_id=100,
            source="CustomCommands",
            action="expire custom command delete prompt",
            error=failure,
            channel_id=200,
            message_id=300,
        )


class CustomCommandsMigrationFlowTests(unittest.IsolatedAsyncioTestCase):
    def _forgetguild_subject(
        self,
        *,
        guilds,
        phase=migration_controller.MigrationPhase.PLANNED,
        connected_guild_ids=(),
    ):
        class GuildScope:
            def __init__(self, guild_id):
                self.guild_id = guild_id

            async def clear(self):
                guilds.pop(self.guild_id)

        migration_cog = object.__new__(migration_controller.CustomCommandsMigration)
        migration_cog._apply_lock = asyncio.Lock()
        migration_cog._require_private_migration_context = mock.AsyncMock()
        migration_cog.state_store = types.SimpleNamespace(
            get=mock.AsyncMock(
                return_value=migration_controller.MigrationState(
                    phase,
                    source_digest="source",
                    destination_digest="destination",
                )
            ),
            save=mock.AsyncMock(),
        )
        migration_cog._legacy_config = types.SimpleNamespace(
            all_guilds=mock.AsyncMock(return_value=guilds),
            guild_from_id=mock.Mock(side_effect=GuildScope),
        )
        migration_cog.bot = types.SimpleNamespace(
            get_guild=lambda guild_id: (
                object() if guild_id in connected_guild_ids else None
            )
        )
        ctx = types.SimpleNamespace(send=mock.AsyncMock(), clean_prefix="!")
        return migration_cog, ctx

    async def test_forgetguild_clears_only_orphaned_legacy_scope_and_invalidates_plan(self):
        guilds = {
            100: {"commands": {"active": {"response": "keep"}}},
            754: {
                "commands": {
                    "first": {"response": "remove"},
                    "second": {"response": "remove"},
                }
            },
        }
        migration_cog, ctx = self._forgetguild_subject(
            guilds=guilds,
            connected_guild_ids={100},
        )
        command = migration_controller.CustomCommandsMigration.nhcustomcom_migrate_forgetguild

        await command.callback(migration_cog, ctx, 754, "confirm")

        self.assertEqual(tuple(guilds), (100,))
        migration_cog.state_store.save.assert_awaited_once_with(
            migration_controller.MigrationPhase.NOT_PLANNED,
            source_digest=None,
            destination_digest=None,
        )
        self.assertIn("Forgot 2 legacy CustomCom commands", ctx.send.await_args.args[0])
        self.assertIn("migrate plan", ctx.send.await_args.args[0])

    async def test_forgetguild_rejects_a_guild_the_bot_is_still_connected_to(self):
        guilds = {754: {"commands": {"first": {"response": "keep"}}}}
        migration_cog, ctx = self._forgetguild_subject(
            guilds=guilds,
            connected_guild_ids={754},
        )
        command = migration_controller.CustomCommandsMigration.nhcustomcom_migrate_forgetguild

        with self.assertRaisesRegex(
            migration_controller.commands.UserFeedbackCheckFailure,
            "still connected",
        ):
            await command.callback(migration_cog, ctx, 754, "confirm")

        self.assertIn(754, guilds)
        migration_cog._legacy_config.guild_from_id.assert_not_called()
        migration_cog.state_store.save.assert_not_awaited()

    async def test_forgetguild_requires_a_current_migration_plan(self):
        guilds = {754: {"commands": {"first": {"response": "keep"}}}}
        migration_cog, ctx = self._forgetguild_subject(
            guilds=guilds,
            phase=migration_controller.MigrationPhase.NOT_PLANNED,
        )
        command = migration_controller.CustomCommandsMigration.nhcustomcom_migrate_forgetguild

        with self.assertRaisesRegex(
            migration_controller.commands.UserFeedbackCheckFailure,
            "Run the migration plan",
        ):
            await command.callback(migration_cog, ctx, 754, "confirm")

        self.assertIn(754, guilds)
        migration_cog._legacy_config.all_guilds.assert_not_awaited()
        migration_cog.state_store.save.assert_not_awaited()

    async def test_forgetguild_rejects_missing_or_empty_legacy_guild_data(self):
        command = migration_controller.CustomCommandsMigration.nhcustomcom_migrate_forgetguild
        for guilds in ({}, {754: {"commands": {}}}):
            with self.subTest(guilds=guilds):
                migration_cog, ctx = self._forgetguild_subject(guilds=guilds)

                with self.assertRaisesRegex(
                    migration_controller.commands.UserFeedbackCheckFailure,
                    "no active legacy CustomCom commands",
                ):
                    await command.callback(migration_cog, ctx, 754, "confirm")

                migration_cog._legacy_config.guild_from_id.assert_not_called()
                migration_cog.state_store.save.assert_not_awaited()

    async def test_forgetguild_requires_exact_confirmation(self):
        guilds = {754: {"commands": {"first": {"response": "keep"}}}}
        migration_cog, ctx = self._forgetguild_subject(guilds=guilds)
        command = migration_controller.CustomCommandsMigration.nhcustomcom_migrate_forgetguild

        with self.assertRaisesRegex(
            migration_controller.commands.UserFeedbackCheckFailure,
            "confirm",
        ):
            await command.callback(migration_cog, ctx, 754, "yes")

        self.assertIn(754, guilds)
        migration_cog.state_store.get.assert_not_awaited()
        migration_cog._legacy_config.all_guilds.assert_not_awaited()

    async def test_forgetguild_does_not_delete_when_plan_invalidation_fails(self):
        guilds = {754: {"commands": {"first": {"response": "keep"}}}}
        migration_cog, ctx = self._forgetguild_subject(guilds=guilds)
        migration_cog.state_store.save.side_effect = OSError("storage unavailable")
        command = migration_controller.CustomCommandsMigration.nhcustomcom_migrate_forgetguild

        with self.assertRaisesRegex(OSError, "storage unavailable"):
            await command.callback(migration_cog, ctx, 754, "confirm")

        self.assertIn(754, guilds)
        migration_cog._legacy_config.guild_from_id.assert_not_called()

    async def test_migration_mode_participates_in_user_data_deletion(self):
        migration_cog = object.__new__(migration_controller.CustomCommandsMigration)
        migration_cog.catalog = object()
        migration_cog._legacy_config = object()
        with mock.patch.object(
            migration_controller,
            "redact_custom_command_user_data",
            new=mock.AsyncMock(),
        ) as redact:
            await migration_cog.red_delete_data_for_user(
                requester="discord_deleted_user",
                user_id=42,
            )

        redact.assert_awaited_once_with(
            migration_cog.catalog,
            migration_cog._legacy_config,
            mock.ANY,
            42,
            redact_access=True,
        )

    async def test_verified_plan_imports_once_before_entering_cutover_state(self):
        plan = migration_controller.LegacyMigrationPlanner().plan(
            {
                100: {
                    "commands": {
                        "hello": {
                            "author": {"id": 200, "name": "Creator"},
                            "command": "hello",
                            "cooldowns": {},
                            "created_at": "20/08/2026 12:00:00",
                            "editors": [],
                            "response": "hello",
                        }
                    }
                }
            }
        )
        imported_state = migration_controller.MigrationState(
            migration_controller.MigrationPhase.IMPORTED_NOT_ACTIVE,
            source_digest=plan.source_digest,
            destination_digest=plan.destination_digest,
        )
        state_store = types.SimpleNamespace(
            get=mock.AsyncMock(return_value=imported_state)
        )
        catalog = types.SimpleNamespace(
            import_migration=mock.AsyncMock(),
            list_commands=mock.AsyncMock(return_value=plan.commands),
        )
        migration_cog = object.__new__(migration_controller.CustomCommandsMigration)
        migration_cog.catalog = catalog
        migration_cog.state_store = state_store
        migration_cog._build_plan = mock.AsyncMock(return_value=plan)
        planned_state = migration_controller.MigrationState(
            migration_controller.MigrationPhase.PLANNED,
            source_digest=plan.source_digest,
            destination_digest=plan.destination_digest,
        )

        result = await migration_cog._import_planned(planned_state)

        self.assertIs(result, imported_state)
        catalog.import_migration.assert_awaited_once_with(
            plan.commands,
            source_digest=plan.source_digest,
            destination_digest=plan.destination_digest,
        )
        state_store.get.assert_awaited_once()

    async def test_apply_quiesces_official_before_final_snapshot_import(self):
        planned = migration_controller.MigrationState(
            migration_controller.MigrationPhase.PLANNED,
            source_digest="source",
            destination_digest="destination",
        )
        imported = migration_controller.MigrationState(
            migration_controller.MigrationPhase.IMPORTED_NOT_ACTIVE,
            source_digest="source",
            destination_digest="destination",
        )
        calls = mock.Mock()
        controller = types.SimpleNamespace(
            quiesce_official=mock.AsyncMock(
                side_effect=lambda: calls("quiesce")
            ),
            activate_imported=mock.AsyncMock(
                side_effect=lambda: calls("activate")
            ),
            restore_official=mock.AsyncMock(),
        )
        migration_cog = object.__new__(migration_controller.CustomCommandsMigration)
        migration_cog.state_store = types.SimpleNamespace(
            get=mock.AsyncMock(return_value=planned)
        )
        migration_cog.controller = controller

        async def import_planned(_state):
            calls("import")
            return imported

        migration_cog._import_planned = import_planned
        migration_cog.bot = types.SimpleNamespace(remove_cog=mock.AsyncMock())
        migration_cog.__cog_name__ = "CustomCommandsMigration"
        migration_cog.support = types.SimpleNamespace(
            report_operational_error=mock.AsyncMock()
        )
        ctx = types.SimpleNamespace(
            guild=types.SimpleNamespace(id=100),
            channel=types.SimpleNamespace(id=200),
            message=types.SimpleNamespace(id=300),
            send=mock.AsyncMock(),
        )

        await migration_cog._apply_confirmed(ctx)

        self.assertEqual(
            calls.call_args_list,
            [mock.call("quiesce"), mock.call("import"), mock.call("activate")],
        )
        controller.restore_official.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
