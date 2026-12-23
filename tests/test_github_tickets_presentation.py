import importlib.util
import sys
import unittest
from pathlib import Path

PRESENTATION_PATH = (
    Path(__file__).parents[1] / "NHCogs" / "githubtickets" / "presentation.py"
)


def load_presentation_module():
    name = "githubtickets_presentation_test"
    spec = importlib.util.spec_from_file_location(name, PRESENTATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        return module
    finally:
        sys.modules.pop(name, None)


class GitHubTicketsPresentationTests(unittest.TestCase):
    def test_ticket_message_uses_every_accepted_compact_variant(self):
        presentation = load_presentation_module()
        base = {
            "title": "Fix shader cache invalidation",
            "url": "https://github.com/example/repository/pull/123",
            "author_mention": "@Mira",
        }

        self.assertEqual(
            presentation.ticket_message(
                **base,
                teams=("Rendering Review", "Performance Review"),
                reviewer_mention="@Nova",
                reviewer_github="nova-dev",
            ),
            "[Fix shader cache invalidation]"
            "(<https://github.com/example/repository/pull/123>)\n"
            "Author: @Mira | Rendering Review, Performance Review | Reviewer: @Nova | nova-dev",
        )
        self.assertEqual(
            presentation.ticket_message(
                **base,
                teams=("Rendering Review", "Performance Review"),
                reviewer_mention="@Nova",
            ).splitlines()[1],
            "Author: @Mira | Rendering Review, Performance Review | Reviewer: @Nova",
        )
        self.assertEqual(
            presentation.ticket_message(
                **base,
                teams=("Rendering Review", "Performance Review"),
            ).splitlines()[1],
            "Author: @Mira | Rendering Review, Performance Review",
        )
        self.assertEqual(
            presentation.ticket_message(**base).splitlines()[1],
            "Author: @Mira",
        )
        self.assertEqual(
            presentation.ticket_message(
                **base,
                reviewer_mention="@Nova",
                reviewer_github="nova-dev",
            ).splitlines()[1],
            "Author: @Mira | Reviewer: @Nova | nova-dev",
        )

    def test_routing_notifications_only_contain_the_target_mention(self):
        presentation = load_presentation_module()

        self.assertEqual(
            presentation.direct_review_notification("@Nova"),
            "@Nova was directly requested for review",
        )
        self.assertEqual(
            presentation.automatic_review_notification("@Nova"),
            "@Nova was automatically selected for review",
        )

    def test_developer_profile_uses_no_profile_and_optional_lines(self):
        presentation = load_presentation_module()

        self.assertEqual(
            presentation.developer_profile(
                mention="@Mira",
                has_profile=False,
            ),
            "No profile",
        )
        self.assertEqual(
            presentation.developer_profile(
                mention="@Mira",
                has_profile=True,
                github_username="mira-dev",
                teams=("Rendering Review", "Performance Review"),
            ),
            "@Mira | mira-dev\nRendering Review, Performance Review",
        )
        self.assertEqual(
            presentation.developer_profile(
                mention="@Mira",
                has_profile=True,
                github_username="mira-dev",
                github_verified=False,
                teams=("Rendering Review",),
            ),
            "@Mira | mira-dev (unverified)\nRendering Review",
        )
        self.assertEqual(
            presentation.developer_profile(
                mention="@Mira",
                has_profile=True,
                teams=("Rendering Review",),
            ),
            "@Mira\nRendering Review",
        )

    def test_ping_profiles_show_page_numbers_only_for_multiple_pages(self):
        presentation = load_presentation_module()
        for users in ([], ["Alice"]):
            pages = presentation.ping_profile_pages(enabled=True, users=users)
            self.assertEqual(len(pages), 1)
            self.assertNotIn("Page ", pages[0])
        pages = presentation.ping_profile_pages(
            enabled=True, users=["Alice" for _ in range(500)]
        )
        self.assertGreater(len(pages), 1)
        self.assertTrue(pages[0].endswith(f"Page 1 of {len(pages)}"))

    def test_team_page_is_flat_and_only_shows_pagination_when_needed(self):
        presentation = load_presentation_module()

        self.assertEqual(
            presentation.team_page(
                team="Rendering Review",
                users=("@Alice | alice-gh", "@Bob"),
                page=1,
                page_count=3,
            ),
            "Rendering Review\n@Alice | alice-gh\n@Bob\nPage 1 of 3",
        )
        self.assertEqual(
            presentation.team_page(
                team="Rendering Review",
                users=("@Bob",),
                page=1,
                page_count=1,
            ),
            "Rendering Review\n@Bob",
        )
        self.assertEqual(
            presentation.team_page(
                team="Rendering Review",
                users=(),
                page=1,
                page_count=1,
            ),
            "Rendering Review\nNo users found",
        )

    def test_thread_name_uses_title_and_truncates_without_an_ellipsis(self):
        presentation = load_presentation_module()

        self.assertEqual(
            presentation.thread_name("Fix shader cache invalidation"),
            "Fix shader cache invalidation",
        )
        long_title = "x" * 120
        self.assertEqual(presentation.thread_name(long_title), "x" * 100)

    def test_configuration_overview_uses_the_accepted_labels(self):
        presentation = load_presentation_module()

        overview = presentation.configuration_overview(
            github_organization="GTNewHorizons",
            parent_team_slug="developers",
            ticket_channel="#github-tickets",
            participant_roles=("@GT:NH Devs", "@GT:NH Contributor"),
            teams=("Rendering Review", "ASM / Mixins Review", "Performance Review"),
            excluded_teams=("Game Balance Leads",),
            max_pings=3,
            protection_seconds=10,
            volunteer_seconds=2 * 60 * 60,
            online_response_seconds=2 * 60 * 60,
            idle_response_seconds=4 * 60 * 60,
            dnd_response_seconds=6 * 60 * 60,
            offline_response_seconds=24 * 60 * 60,
            direct_response_seconds=24 * 60 * 60,
        )

        self.assertEqual(
            overview,
            "GitHub App: Connected (GTNewHorizons)\n"
            "Parent team: developers\n"
            "Ticket channel: #github-tickets\n"
            "Invite channel: Not set\n"
            "Invite ping: None\n"
            "Participant roles: @GT:NH Devs, @GT:NH Contributor\n"
            "Onboarding DMs: Disabled\n"
            "Review teams: Rendering Review, ASM / Mixins Review, Performance Review\n"
            "Excluded teams: Game Balance Leads\n"
            "Maximum pings: 3\n"
            "Protection period: 10 seconds\n"
            "Initial volunteer window: 2 hours\n"
            "Online response time: 2 hours\n"
            "Idle response time: 4 hours\n"
            "Do Not Disturb response time: 6 hours\n"
            "Offline response time: 24 hours\n"
            "Direct response time: 24 hours",
        )

    def test_configuration_overview_marks_missing_resources(self):
        presentation = load_presentation_module()

        overview = presentation.configuration_overview(
            github_organization=None,
            parent_team_slug="developers",
            ticket_channel=None,
            participant_roles=(),
            teams=(),
            max_pings=0,
            protection_seconds=0,
            volunteer_seconds=0,
            online_response_seconds=0,
            idle_response_seconds=0,
            dnd_response_seconds=0,
            offline_response_seconds=0,
            direct_response_seconds=0,
        )

        self.assertIn("GitHub App: Not configured", overview)
        self.assertIn("Parent team: developers", overview)
        self.assertIn("Ticket channel: Not set", overview)
        self.assertIn("Participant roles: None", overview)
        self.assertIn("Onboarding DMs: Disabled", overview)
        self.assertIn("Review teams: None", overview)
        self.assertIn("Maximum pings: 0", overview)

    def test_long_configuration_overview_splits_without_losing_content(self):
        presentation = load_presentation_module()
        overview = presentation.configuration_overview(
            github_organization="GTNewHorizons",
            parent_team_slug="developers",
            ticket_channel="#github-tickets",
            participant_roles=tuple(f"@role-{index}-" + "x" * 80 for index in range(50)),
            teams=tuple(f"team-{index}-" + "x" * 80 for index in range(25)),
            max_pings=3,
            protection_seconds=10,
            volunteer_seconds=7200,
            online_response_seconds=7200,
            idle_response_seconds=14400,
            dnd_response_seconds=21600,
            offline_response_seconds=86400,
            direct_response_seconds=86400,
        )

        chunks = presentation.message_chunks(overview)

        self.assertGreater(len(chunks), 1)
        self.assertTrue(
            all(len(chunk) <= presentation.DISCORD_MESSAGE_LIMIT for chunk in chunks)
        )
        self.assertEqual("".join(chunks), overview)

    def test_configuration_confirmations_use_the_resulting_value(self):
        presentation = load_presentation_module()

        self.assertEqual(
            presentation.ticket_channel_set("#github-tickets"),
            "Ticket channel set to #github-tickets",
        )
        self.assertEqual(
            presentation.participant_role_added("@GT:NH Devs"),
            "Participant role added: @GT:NH Devs",
        )
        self.assertEqual(
            presentation.maximum_pings_set(3),
            "Maximum pings set to 3",
        )
        self.assertEqual(
            presentation.timing_set("Protection period", 10),
            "Protection period set to 10 seconds",
        )
        self.assertEqual(
            presentation.profile_cleared(123456789),
            "Profile cleared: 123456789",
        )

    def test_profile_dashboard_summary_variants_and_truncation(self):
        presentation = load_presentation_module()

        self.assertEqual(
            presentation.profile_dashboard_summary(has_profile=False),
            "Developer Profile\n"
            "GitHub: Not linked\n"
            "Review teams: None\n"
            "Pings: None",
        )
        self.assertEqual(
            presentation.profile_dashboard_summary(
                has_profile=True,
                github_username="mira`dev\nname",
                github_verified=False,
                teams=(),
                automatic_pings=False,
                notify_pr_reviews=True,
                notify_pr_review_comments=True,
                notify_author_pushes=True,
            ),
            "Developer Profile\n"
            "GitHub: `miradev name` (unverified)\n"
            "Review teams: None\n"
            "Pings: PR approvals and change requests, PR review comments, Author pushes on claimed PRs",
        )
        self.assertEqual(
            presentation.profile_dashboard_summary(
                has_profile=True,
                github_username="Pxx500",
                github_verified=True,
                teams=("Performance Review", "Multiblock Review"),
                automatic_pings=True,
                notify_pr_reviews=True,
                notify_pr_review_comments=False,
                notify_author_pushes=True,
            ),
            "Developer Profile\n"
            "GitHub: `Pxx500` (verified)\n"
            "Review teams: Performance Review, Multiblock Review\n"
            "Pings: Automatic review assignments, PR approvals and change requests, Author pushes on claimed PRs",
        )
        self.assertEqual(
            presentation.profile_dashboard_summary(
                has_profile=True,
                github_username="Pxx500",
                github_verified=True,
                teams=("Rendering Review",),
                automatic_pings=False,
                notify_pr_reviews=False,
                notify_pr_review_comments=False,
                notify_author_pushes=False,
            ),
            "Developer Profile\n"
            "GitHub: `Pxx500` (verified)\n"
            "Review teams: Rendering Review\n"
            "Pings: None",
        )
        long_summary = presentation.profile_dashboard_summary(
            has_profile=True,
            github_username="Pxx500",
            github_verified=True,
            teams=tuple(f"Team-{index}-" + "x" * 80 for index in range(40)),
            automatic_pings=True,
        )
        self.assertLessEqual(len(long_summary), presentation.DISCORD_MESSAGE_LIMIT)
        self.assertIn("...", long_summary)
        self.assertTrue(long_summary.splitlines()[-1].startswith("Pings: "))

        guild_summary = presentation.profile_dashboard_summary(
            has_profile=False,
            guild_name="Alpha @here\nGuild",
        )
        self.assertEqual(
            guild_summary,
            "Developer Profile · Alpha @\u200bhere Guild\n"
            "GitHub: Not linked\n"
            "Review teams: None\n"
            "Pings: None",
        )

    def test_profile_dashboard_summary_respects_custom_max_length_for_intro(self):
        presentation = load_presentation_module()
        intro = (
            "You now have access to GitHub Tickets on Alpha Guild. "
            "Verify your GitHub account and choose your ping notifications below. "
            "You can return here anytime by messaging me in DMs or running "
            "`/developerprofile` on the server"
        )
        budget = max(1, presentation.DISCORD_MESSAGE_LIMIT - len(intro) - 2)
        summary = presentation.profile_dashboard_summary(
            has_profile=True,
            github_username="Pxx500",
            github_verified=True,
            teams=tuple(f"Team-{index:02d}-" + "x" * 80 for index in range(20)),
            automatic_pings=True,
            guild_name="Alpha Guild",
            max_length=budget,
        )
        combined = f"{intro}\n\n{summary}"
        self.assertLessEqual(len(combined), presentation.DISCORD_MESSAGE_LIMIT)
        self.assertTrue(combined.startswith(f"{intro}\n\n"))
        self.assertIn("GitHub: `Pxx500` (verified)", summary)
        self.assertTrue(summary.splitlines()[-1].startswith("Pings: "))
        self.assertIn("...", summary)


if __name__ == "__main__":
    unittest.main()
