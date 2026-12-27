import asyncio
import importlib
import sqlite3
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from enum import Enum
from types import SimpleNamespace
from unittest import mock

from tests.test_nhmoderation_cog import loaded_nhmoderation

NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)
GUILD_ID = 100
TARGET_ID = 200
BOT_ID = 300
MUTE_ROLE = 41
VOICE_ROLE = 42


class AuditAction(Enum):
    ban = "ban"
    unban = "unban"
    kick = "kick"
    member_update = "member_update"
    member_role_update = "member_role_update"


def _roles(ids):
    return [SimpleNamespace(id=role_id) for role_id in ids]


class _Fixture:
    def __init__(self, module):
        self.module = module
        self.guild = SimpleNamespace(id=GUILD_ID, me=SimpleNamespace(id=BOT_ID))
        config = {"mute_role_id": MUTE_ROLE, "voice_role_id": VOICE_ROLE, "voice_mute_role_id": 43}
        self.cog = SimpleNamespace(
            bot=SimpleNamespace(cog_disabled_in_guild=mock.AsyncMock(return_value=False)),
            config=SimpleNamespace(guild=lambda guild: SimpleNamespace(
                get_raw=mock.AsyncMock(side_effect=lambda key, *, default: config.get(key, default)),
            )),
            _report_background_error=mock.AsyncMock(),
        )
        self.sanctions = SimpleNamespace(
            cog=self.cog,
            observe=mock.AsyncMock(),
            active_role_ids=mock.AsyncMock(return_value={}),
            confirm_bot_event=mock.AsyncMock(),
            enabled=mock.Mock(return_value=True),
        )
        self.events = self.sanctions.events = module.SanctionEvents(self.sanctions)
        self.cog.sanctions = self.sanctions

    def member(self, roles=(), *, timeout=None):
        return SimpleNamespace(
            guild=self.guild, id=TARGET_ID, roles=_roles(roles), timed_out_until=timeout,
        )

    def entry(self, entry_id, action, actor, *, before=None, after=None, target_id=TARGET_ID, at=NOW):
        return SimpleNamespace(
            id=entry_id, guild=self.guild, target=SimpleNamespace(id=target_id), action=action,
            created_at=at, before=before, after=after, user_id=actor, reason=f"reason-{actor}",
        )

    def role_entry(self, entry_id, actor, *, added=(), removed=(), at=NOW, target_id=TARGET_ID):
        return self.entry(
            entry_id, AuditAction.member_role_update, actor, at=at, target_id=target_id,
            before=SimpleNamespace(roles=_roles(removed)), after=SimpleNamespace(roles=_roles(added)),
        )

    def timeout_entry(self, entry_id, actor, before, after):
        return self.entry(
            entry_id, AuditAction.member_update, actor,
            before=SimpleNamespace(timed_out_until=before), after=SimpleNamespace(timed_out_until=after),
        )

    def observed(self):
        return [call.kwargs for call in self.sanctions.observe.await_args_list]


@contextmanager
def _event_fixture():
    with loaded_nhmoderation():
        module = importlib.import_module("NHCogs.nhmoderation.sanction_events")
        with (
            mock.patch.object(module.discord, "AuditLogAction", AuditAction, create=True),
            mock.patch.object(module, "time", return_value=NOW.timestamp()),
        ):
            yield _Fixture(module)


class SanctionEventTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_exact_role_delta_and_target_can_correct_an_unknown_actor(self):
        with _event_fixture() as fixture:
            events = fixture.events
            await events.member_update(fixture.member([9]), fixture.member([MUTE_ROLE, 7]))
            original, = fixture.observed()
            self.assertIsNone(original["actor_id"])
            self.assertEqual(original["action"], "smute")
            self.assertEqual(original["role_id"], MUTE_ROLE)

            await events.observe_entry(fixture.role_entry(1, 21, added=[MUTE_ROLE, 8], removed=[9]))
            await events.observe_entry(fixture.role_entry(2, 22, added=[9], removed=[MUTE_ROLE, 7]))
            await events.observe_entry(fixture.role_entry(3, 23, added=[MUTE_ROLE, 7], removed=[9], target_id=201))
            await events.observe_entry(fixture.role_entry(
                4, 24, added=[MUTE_ROLE, 7], removed=[9], at=NOW - timedelta(minutes=10),
            ))
            self.assertEqual(len(fixture.observed()), 1)

            exact = fixture.role_entry(5, 25, added=[7, MUTE_ROLE], removed=[9], at=NOW - timedelta(seconds=1))
            await events.observe_entry(exact)
            await events.observe_entry(exact)
            initial, correction = fixture.observed()
            self.assertEqual(initial["request_id"], correction["request_id"])
            self.assertEqual(correction["actor_id"], 25)
            self.assertEqual(correction["reason"], "reason-25")
            self.assertEqual(correction["occurred_at"], exact.created_at.timestamp())

    async def test_voice_mute_manual_grant_and_removal_have_separate_attribution(self):
        with _event_fixture() as fixture:
            await fixture.events.observe_entry(fixture.role_entry(1, 21, added=[43]))
            await fixture.events.member_update(fixture.member(), fixture.member([43]))
            await fixture.events.observe_entry(fixture.role_entry(2, 22, removed=[43]))
            await fixture.events.member_update(fixture.member([43]), fixture.member())
            self.assertEqual([(r["action"], r["actor_id"]) for r in fixture.observed()],
                             [("voicemute", 21), ("voiceunmute", 22)])

    async def test_two_exact_candidates_leave_actor_unknown(self):
        with _event_fixture() as fixture:
            await fixture.events.observe_entry(fixture.role_entry(1, 21, added=[VOICE_ROLE]))
            await fixture.events.observe_entry(fixture.role_entry(2, 22, added=[VOICE_ROLE]))
            await fixture.events.member_update(fixture.member(), fixture.member([VOICE_ROLE]))
            observed, = fixture.observed()
            self.assertEqual(observed["action"], "voiceban")
            self.assertIsNone(observed["actor_id"])

    async def test_role_changes_in_one_update_can_have_separate_attributions(self):
        with _event_fixture() as fixture:
            await fixture.events.observe_entry(fixture.role_entry(1, 21, added=[MUTE_ROLE]))
            await fixture.events.observe_entry(fixture.role_entry(2, 22, removed=[VOICE_ROLE]))
            await fixture.events.member_update(fixture.member([VOICE_ROLE]), fixture.member([MUTE_ROLE]))
            self.assertEqual(
                [(row["action"], row["actor_id"]) for row in fixture.observed()],
                [("smute", 21), ("voiceunban", 22)],
            )

    async def test_bot_actions_and_unattributed_sticky_restore_do_not_duplicate_cases(self):
        with _event_fixture() as fixture:
            events = fixture.events
            member = fixture.member()
            muted = fixture.member([MUTE_ROLE, VOICE_ROLE])
            with events.sticky_restore(member, MUTE_ROLE):
                with events.sticky_restore(member, VOICE_ROLE):
                    pass
                await events.member_update(member, muted)
            fixture.sanctions.observe.assert_not_called()
            fixture.sanctions.active_role_ids.assert_not_called()
            own_entry = fixture.role_entry(1, BOT_ID, added=[VOICE_ROLE, MUTE_ROLE])
            await events.observe_entry(own_entry)
            fixture.sanctions.observe.assert_not_called()
            self.assertEqual(fixture.sanctions.confirm_bot_event.await_args_list, [
                mock.call(fixture.guild, TARGET_ID, "smute", own_entry, MUTE_ROLE),
                mock.call(fixture.guild, TARGET_ID, "voiceban", own_entry, VOICE_ROLE),
            ])
            await events.observe_entry(fixture.role_entry(2, 21, removed=[MUTE_ROLE, VOICE_ROLE]))
            await events.member_update(muted, member)
            await events.member_update(muted, member)
            self.assertEqual(
                [(row["action"], row["actor_id"]) for row in fixture.observed()],
                [("sunmute", 21), ("voiceunban", 21)],
            )
            # New manual grants still count after both sticky restores have been consumed
            await events.observe_entry(fixture.role_entry(3, 22, added=[VOICE_ROLE, MUTE_ROLE]))
            await events.member_update(member, muted)
            self.assertEqual(
                [(row["action"], row["actor_id"]) for row in fixture.observed()[2:]],
                [("smute", 22), ("voiceban", 22)],
            )

    async def test_failed_sticky_restore_does_not_hide_a_manual_grant(self):
        with _event_fixture() as fixture:
            member = fixture.member()
            with self.assertRaises(PermissionError):
                with fixture.events.sticky_restore(member, MUTE_ROLE):
                    raise PermissionError
            await fixture.events.member_update(member, fixture.member([MUTE_ROLE]))
            observed, = fixture.observed()
            self.assertEqual(observed["action"], "smute")

    async def test_old_role_removal_closes_the_case_for_that_role(self):
        with _event_fixture() as fixture:
            old_role = 88
            fixture.sanctions.active_role_ids.return_value = {"smute": old_role}
            await fixture.events.member_update(fixture.member([87]), fixture.member())
            fixture.sanctions.observe.assert_not_awaited()
            await fixture.events.observe_entry(fixture.role_entry(1, 21, removed=[old_role]))
            await fixture.events.member_update(fixture.member([old_role]), fixture.member())
            observed, = fixture.observed()
            self.assertEqual((observed["action"], observed["role_id"], observed["actor_id"]), ("sunmute", old_role, 21))

    async def test_stale_timeout_matches_missing_old_deadline_and_past_update_stays_inactive(self):
        with _event_fixture() as fixture:
            expired = NOW - timedelta(seconds=1)
            future = NOW + timedelta(hours=2)
            await fixture.events.member_update(fixture.member(), fixture.member(timeout=expired))
            fixture.sanctions.observe.assert_not_awaited()
            await fixture.events.observe_entry(fixture.timeout_entry(1, 21, None, future))
            await fixture.events.member_update(fixture.member(timeout=expired), fixture.member(timeout=future))
            observed, = fixture.observed()
            self.assertEqual((observed["action"], observed["actor_id"], observed["expires_at"]),
                             ("timeout", 21, future.timestamp()))

    async def test_timeout_start_extension_reduction_and_removal_match_deadlines(self):
        with _event_fixture() as fixture:
            dates = [NOW + timedelta(hours=hours) for hours in (2, 5, 1)]
            transitions = list(zip([None, *dates], [*dates, None], strict=True))
            for entry_id, (old, new) in enumerate(transitions, start=1):
                entry = fixture.timeout_entry(entry_id, entry_id + 20, old, new)
                await fixture.events.observe_entry(entry)
                await fixture.events.member_update(fixture.member(timeout=old), fixture.member(timeout=new))
            self.assertEqual(
                [(row["action"], row["actor_id"], row["expires_at"]) for row in fixture.observed()],
                [
                    ("timeout", 21, dates[0].timestamp()),
                    ("timeout", 22, dates[1].timestamp()),
                    ("timeout", 23, dates[2].timestamp()),
                    ("untimeout", 24, None),
                ],
            )

    async def test_permission_lookup_cannot_reorder_changes_for_one_member(self):
        with _event_fixture() as fixture:
            permission_check_started = asyncio.Event()
            release_permission_check = asyncio.Event()

            async def delayed_check(*_):
                if not permission_check_started.is_set():
                    permission_check_started.set()
                    await release_permission_check.wait()
                return False

            fixture.cog.bot.cog_disabled_in_guild.side_effect = delayed_check
            member = fixture.member()
            muted = fixture.member([MUTE_ROLE])
            apply = asyncio.create_task(fixture.events.member_update(member, muted))
            await permission_check_started.wait()
            lift = asyncio.create_task(fixture.events.member_update(muted, member))
            await asyncio.sleep(0)
            release_permission_check.set()
            await asyncio.gather(apply, lift)
            self.assertEqual([row["action"] for row in fixture.observed()], ["smute", "sunmute"])

    async def test_ban_unban_and_kick_use_correct_source_and_honor_inactive_guild(self):
        with _event_fixture() as fixture:
            events = fixture.events
            member = fixture.member()
            guild = fixture.guild
            fixture.sanctions.enabled.return_value = False
            await events.member_ban(guild, member)
            await events.observe_entry(fixture.entry(1, AuditAction.kick, 21))
            fixture.sanctions.observe.assert_not_called()
            fixture.sanctions.enabled.return_value = True
            fixture.cog.bot.cog_disabled_in_guild.return_value = True
            await events.member_ban(guild, member)
            fixture.sanctions.observe.assert_not_called()

            fixture.cog.bot.cog_disabled_in_guild.return_value = False
            await events.member_ban(guild, member)
            await events.observe_entry(fixture.entry(2, AuditAction.ban, 22))
            await events.observe_entry(fixture.entry(3, AuditAction.unban, 23))
            await events.member_unban(guild, member)
            await events.member_unban(guild, member)
            kick = fixture.entry(4, AuditAction.kick, 24)
            await events.observe_entry(kick)
            await events.observe_entry(kick)
            bot_kick = fixture.entry(5, AuditAction.kick, BOT_ID)
            await events.observe_entry(bot_kick)
            await events.observe_entry(bot_kick)
            fixture.sanctions.confirm_bot_event.assert_awaited_once_with(guild, TARGET_ID, "kick", bot_kick, None)
            observed = fixture.observed()
            self.assertEqual(
                [(row["action"], row["actor_id"]) for row in observed],
                [("ban", None), ("ban", 22), ("unban", 23), ("kick", 24)],
            )
            self.assertEqual(observed[0]["request_id"], observed[1]["request_id"])
            self.assertEqual(observed[-1]["request_id"], "discord-audit:4:kick")

    async def test_audit_lookup_can_supply_late_attribution_without_a_second_request(self):
        with _event_fixture() as fixture:
            audit_module = importlib.import_module("NHCogs.nhmoderation.audit")
            audit = object.__new__(audit_module.AuditLog)
            audit.cog = fixture.cog
            fixture.guild.audit_logs = mock.Mock(side_effect=AssertionError("unexpected duplicate lookup"))
            await fixture.events.member_update(fixture.member(), fixture.member([MUTE_ROLE]))
            exact = fixture.role_entry(1, 21, added=[MUTE_ROLE])
            self.assertIs(await audit._share_sanction_attribution(exact), exact)
            initial, correction = fixture.observed()
            self.assertEqual(correction["request_id"], initial["request_id"])
            self.assertEqual(correction["actor_id"], 21)
            fixture.guild.audit_logs.assert_not_called()

    async def test_ledger_failure_preserves_audit_attribution(self):
        with _event_fixture() as fixture:
            audit_module = importlib.import_module("NHCogs.nhmoderation.audit")
            audit = object.__new__(audit_module.AuditLog)
            audit.cog = fixture.cog
            exact = fixture.role_entry(1, 21, added=[MUTE_ROLE])
            error = sqlite3.OperationalError("ledger locked")
            with mock.patch.object(fixture.events, "observe_entry", side_effect=error):
                self.assertIs(await audit._share_sanction_attribution(exact), exact)
            fixture.cog._report_background_error.assert_awaited_once_with(
                fixture.guild, "attribute moderation event", error,
            )
