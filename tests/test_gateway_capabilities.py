import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace


def load_capabilities():
    path = Path(__file__).resolve().parents[1] / "NHCogs" / "gateway_capabilities.py"
    spec = importlib.util.spec_from_file_location("gateway_capabilities_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GatewayCapabilitiesTests(unittest.TestCase):
    def setUp(self):
        self.module = load_capabilities()
        self.flags = SimpleNamespace(
            gateway_guild_members=True, gateway_guild_members_limited=False,
            gateway_presence=True, gateway_presence_limited=False,
            gateway_message_content=True, gateway_message_content_limited=False,
        )
        self.bot = SimpleNamespace(
            intents=SimpleNamespace(members=True, presences=True, message_content=True),
            application_flags=self.flags,
        )

    def test_unknown_or_disabled_data_does_not_allow_work(self):
        for capability in self.module.GRANT_FLAGS:
            with self.subTest(capability=capability):
                self.assertTrue(self.module.available(self.bot, capability))
                self.assertFalse(self.module.available(SimpleNamespace(), capability))
                self.assertFalse(self.module.available(
                    SimpleNamespace(intents=self.bot.intents), capability,
                ))
                setattr(self.bot.intents, capability, False)
                self.assertFalse(self.module.available(self.bot, capability))
                with self.assertRaises(self.module.GatewayCapabilityUnavailable):
                    self.module.require(self.bot, capability)
                setattr(self.bot.intents, capability, True)

    def test_fresh_denial_overrides_cache_and_restore_cannot_override_disabled_mask(self):
        denied = SimpleNamespace(
            gateway_guild_members=False, gateway_guild_members_limited=False,
            gateway_presence=False, gateway_presence_limited=False,
            gateway_message_content=False, gateway_message_content_limited=False,
        )
        self.module.update_grants(self.bot, denied)
        self.assertFalse(self.module.available(self.bot, "members"))
        self.module.update_grants(self.bot, SimpleNamespace())
        self.assertFalse(self.module.available(self.bot, "members"))
        self.module.update_grants(self.bot, self.flags)
        self.assertTrue(self.module.available(self.bot, "members"))
        self.bot.intents.members = False
        self.assertFalse(self.module.available(self.bot, "members"))

    def test_unknown_capability_is_rejected_without_enabling_it(self):
        with self.assertRaises(ValueError):
            self.module.available(self.bot, "unknown")

    def test_complete_guild_members_accepts_fresh_chunk_despite_count_drift(self):
        chunked = [SimpleNamespace(id=idx, tag="old") for idx in range(1, 11)]
        updated_last = SimpleNamespace(id=10, tag="new")
        guild = SimpleNamespace(
            unavailable=False,
            chunked=False,
            member_count=11,
            members=[*chunked, SimpleNamespace(id=999)],
        )
        resolved = self.module.complete_guild_members(guild, [*chunked, updated_last])
        self.assertEqual([member.id for member in resolved], list(range(1, 11)))
        self.assertEqual(resolved[-1].tag, "new")

        # Upward drift (more chunked members than reported) is accepted.
        guild.member_count = 9
        self.assertEqual(len(self.module.complete_guild_members(guild, chunked)), 10)

        # Small guild (5..9) allows a 1-member deficit; tiny guild (<5) requires exact.
        self.assertTrue(self.module.member_count_within_drift(8, 9))
        self.assertFalse(self.module.member_count_within_drift(7, 9))
        self.assertFalse(self.module.member_count_within_drift(1, 2))
        self.assertFalse(self.module.member_count_within_drift(3, 4))
        self.assertTrue(self.module.member_count_within_drift(4, 5))

        # Large guild caps deficit at 1% (not 10%).
        self.assertTrue(self.module.member_count_within_drift(89_100, 90_000))
        self.assertFalse(self.module.member_count_within_drift(89_099, 90_000))
        self.assertFalse(self.module.member_count_within_drift(81_000, 90_000))

        # Cache-only path accepts chunked guilds with or without member_count.
        exact = SimpleNamespace(unavailable=False, chunked=True, members=chunked, member_count=10)
        self.assertEqual(len(self.module.complete_guild_members(exact)), 10)
        no_count = SimpleNamespace(unavailable=False, chunked=True, members=chunked)
        self.assertEqual(len(self.module.complete_guild_members(no_count)), 10)

    def test_complete_guild_members_rejects_truncated_chunk_or_incomplete_cache(self):
        guild = SimpleNamespace(
            unavailable=False,
            chunked=False,
            member_count=10,
            members=[SimpleNamespace(id=1)],
        )
        self.assertIsNone(self.module.complete_guild_members(guild, [SimpleNamespace(id=1)]))
        self.assertIsNone(
            self.module.complete_guild_members(guild, [SimpleNamespace(id=idx) for idx in range(8)])
        )
        self.assertIsNone(self.module.complete_guild_members(guild, []))
        self.assertIsNone(self.module.complete_guild_members(guild, None))
        guild.unavailable = True
        self.assertIsNone(
            self.module.complete_guild_members(guild, [SimpleNamespace(id=idx) for idx in range(10)])
        )
        guild.unavailable = False
        guild.member_count = None
        self.assertIsNone(
            self.module.complete_guild_members(guild, [SimpleNamespace(id=idx) for idx in range(10)])
        )

    def test_describe_incomplete_member_cache_reports_specific_reason(self):
        guild = SimpleNamespace(
            unavailable=False,
            chunked=False,
            member_count=90_000,
            members=[SimpleNamespace(id=1)],
        )
        self.assertIn(
            "1/90,000 members (chunked: no)",
            self.module.describe_incomplete_member_cache(guild),
        )
        self.assertIn(
            "returned 2 members while reporting 90,000",
            self.module.describe_incomplete_member_cache(
                guild, [SimpleNamespace(id=1), SimpleNamespace(id=2)]
            ),
        )
        guild.member_count = None
        self.assertIn(
            "did not report the server member count",
            self.module.describe_incomplete_member_cache(guild),
        )
        guild.unavailable = True
        self.assertIn(
            "unavailable",
            self.module.describe_incomplete_member_cache(guild),
        )


if __name__ == "__main__":
    unittest.main()
