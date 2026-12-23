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
    def test_ticket_embed_uses_every_variant_and_colors(self):
        presentation = load_presentation_module()
        base = {
            "title": "Fix shader cache invalidation",
            "url": "https://github.com/GTNewHorizons/GT5-Unofficial/pull/5261",
            "author_mention": "@Mira",
            "repository_full_name": "GTNewHorizons/GT5-Unofficial",
            "pr_number": 5261,
        }

        claimed_full = presentation.ticket_embed(
            **base,
            teams=("Rendering Review", "Performance Review"),
            reviewer_mention="@Nova",
            reviewer_github="nova-dev",
            claimed=True,
        )
        self.assertEqual(
            claimed_full,
            presentation.TicketEmbed(
                author_name="GT5-Unofficial #5261 · Rendering Review, Performance Review",
                title="Fix shader cache invalidation",
                url=base["url"],
                description="By @Mira · Reviewer: @Nova (`nova-dev`)",
                color=presentation.TICKET_CLAIMED_COLOR,
            ),
        )
        self.assertEqual(presentation.TICKET_OPEN_COLOR, 0xF0B232)
        self.assertEqual(presentation.TICKET_CLAIMED_COLOR, 0x23A55A)

        claimed_no_github = presentation.ticket_embed(
            **base,
            teams=("Performance Review",),
            reviewer_mention="@Nova",
        )
        self.assertEqual(claimed_no_github.color, presentation.TICKET_CLAIMED_COLOR)
        self.assertEqual(claimed_no_github.author_name, "GT5-Unofficial #5261 · Performance Review")
        self.assertEqual(claimed_no_github.description, "By @Mira · Reviewer: @Nova")

        open_with_teams = presentation.ticket_embed(
            **base,
            teams=("Rendering Review", "Performance Review"),
        )
        self.assertEqual(open_with_teams.color, presentation.TICKET_OPEN_COLOR)
        self.assertEqual(open_with_teams.description, "By @Mira")
        self.assertEqual(
            open_with_teams.author_name,
            "GT5-Unofficial #5261 · Rendering Review, Performance Review",
        )

        open_no_teams = presentation.ticket_embed(**base)
        self.assertEqual(open_no_teams.color, presentation.TICKET_OPEN_COLOR)
        self.assertEqual(open_no_teams.author_name, "GT5-Unofficial #5261")
        self.assertEqual(open_no_teams.description, "By @Mira")

        claimed_flag_only = presentation.ticket_embed(**base, claimed=True)
        self.assertEqual(claimed_flag_only.color, presentation.TICKET_CLAIMED_COLOR)
        self.assertEqual(claimed_flag_only.description, "By @Mira")

    def test_ticket_embed_fallbacks_sanitization_and_truncation(self):
        presentation = load_presentation_module()

        self.assertEqual(
            presentation.repository_short_name(
                "GTNewHorizons/GT5-Unofficial",
                "https://github.com/Other/Fallback/pull/1",
            ),
            "GT5-Unofficial",
        )
        self.assertEqual(
            presentation.repository_short_name(
                " ",
                "https://github.com/GTNewHorizons/GT5-Unofficial/pull/5261?tab=files",
            ),
            "GT5-Unofficial",
        )
        self.assertIsNone(presentation.repository_short_name("", "not-a-github-url"))

        fallback = presentation.ticket_embed(
            title="Fix **bold** _em_ ~strike~ [link](https://evil.test)\nline two",
            url="https://github.com/GTNewHorizons/GT5-Unofficial/pull/5261",
            author_mention="@Mira",
            reviewer_mention="@Nova",
            reviewer_github="nova`dev\n@here",
        )
        self.assertEqual(fallback.author_name, "GT5-Unofficial #5261")
        self.assertEqual(
            fallback.title,
            r"Fix \*\*bold\*\* \_em\_ \~strike\~ \[link\](https://evil.test) line two",
        )
        self.assertEqual(
            fallback.description,
            "By @Mira · Reviewer: @Nova (`novadev @\u200bhere`)",
        )

        empty_sanitized_github = presentation.ticket_embed(
            title="Test",
            url="not-a-url",
            author_mention="@Mira",
            reviewer_mention="@Nova",
            reviewer_github=" ` \n ` ",
        )
        self.assertIsNone(empty_sanitized_github.author_name)
        self.assertEqual(empty_sanitized_github.description, "By @Mira · Reviewer: @Nova")

        teams_only = presentation.ticket_embed(
            title="Test",
            url="not-a-url",
            author_mention="@Mira",
            teams=("  Rendering\nReview  ", "   "),
        )
        self.assertEqual(teams_only.author_name, "Rendering Review")

        repo_only_no_number = presentation.ticket_embed(
            title="Test",
            url="not-a-url",
            author_mention="@Mira",
            repository_full_name="org/MyRepo",
        )
        self.assertEqual(repo_only_no_number.author_name, "MyRepo")

        long_author = presentation.ticket_embed(
            title="Test",
            url="https://github.com/GTNewHorizons/GT5-Unofficial/pull/5261",
            author_mention="@Mira",
            repository_full_name="GTNewHorizons/GT5-Unofficial",
            pr_number=5261,
            teams=tuple(f"Team-{i}-" + "x" * 60 for i in range(6)),
        )
        assert long_author.author_name is not None
        self.assertLessEqual(
            len(long_author.author_name), presentation.DISCORD_EMBED_AUTHOR_LIMIT
        )
        self.assertTrue(long_author.author_name.startswith("GT5-Unofficial #5261 · "))
        self.assertTrue(long_author.author_name.endswith("..."))

        long_repo = presentation.ticket_embed(
            title="Test",
            url="not-a-url",
            author_mention="@Mira",
            repository_full_name="org/" + "r" * 280,
            pr_number=42,
            teams=("Rendering Review",),
        )
        assert long_repo.author_name is not None
        self.assertLessEqual(
            len(long_repo.author_name), presentation.DISCORD_EMBED_AUTHOR_LIMIT
        )
        self.assertTrue(long_repo.author_name.endswith("..."))

        # Odd cut hits backslash in \* -> trim the dangling backslash
        odd_title = "a" * 252 + "*bcd"
        truncated_odd = presentation.ticket_embed(
            title=odd_title,
            url="not-a-url",
            author_mention="@Mira",
        )
        self.assertLessEqual(len(truncated_odd.title), presentation.MAX_PR_TITLE_LENGTH)
        self.assertTrue(truncated_odd.title.endswith("..."))
        prefix_odd = truncated_odd.title[:-3]
        self.assertEqual((len(prefix_odd) - len(prefix_odd.rstrip("\\"))) % 2, 0)
        self.assertEqual(prefix_odd, "a" * 252)

        # Even cut keeps literal escaped backslash pair \\
        even_title = "a" * 251 + "\\" + "bcde"
        truncated_even = presentation.ticket_embed(
            title=even_title,
            url="not-a-url",
            author_mention="@Mira",
        )
        self.assertEqual(truncated_even.title, "a" * 251 + r"\\...")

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

    def test_github_verification_summary_handles_zero_and_breakdown(self):
        presentation = load_presentation_module()

        self.assertEqual(
            presentation.github_verification_summary(total=0, verified=0),
            "GitHub account verification\n"
            "Total participants: 0\n"
            "Verified: 0 (0.0%)\n"
            "Unverified: 0 (0.0%)\n"
            "Unverified link: 0 · Not linked: 0",
        )
        self.assertEqual(
            presentation.github_verification_summary(
                total=5, verified=2, unverified_linked=2
            ),
            "GitHub account verification\n"
            "Total participants: 5\n"
            "Verified: 2 (40.0%)\n"
            "Unverified: 3 (60.0%)\n"
            "Unverified link: 2 · Not linked: 1",
        )
        # Defensive clamp so not_linked never goes negative if caller over-reports
        self.assertIn(
            "Unverified link: 5 · Not linked: 0",
            presentation.github_verification_summary(
                total=3, verified=1, unverified_linked=5
            ),
        )

    def test_github_verification_pages_handle_empty_single_and_multi_page(self):
        presentation = load_presentation_module()

        empty_verified = presentation.github_verification_pages(verified=True, users=[])
        self.assertEqual(empty_verified, ("Verified GitHub accounts: 0\nNo users found",))
        empty_unverified = presentation.github_verification_pages(
            verified=False, users=[]
        )
        self.assertEqual(
            empty_unverified, ("Unverified GitHub accounts: 0\nNo users found",)
        )

        single = presentation.github_verification_pages(
            verified=True, users=["<@1> | Alice | alice-gh"]
        )
        self.assertEqual(len(single), 1)
        self.assertIn("Verified GitHub accounts: 1", single[0])
        self.assertNotIn("Page ", single[0])

        multi = presentation.github_verification_pages(
            verified=False,
            users=[f"<@{i}> | user{i:03} | gh{i:03} (unverified)" for i in range(100)],
        )
        self.assertGreater(len(multi), 1)
        self.assertTrue(all(len(page) <= presentation.DISCORD_MESSAGE_LIMIT for page in multi))
        self.assertTrue(multi[0].startswith("Unverified GitHub accounts: 100\n"))
        self.assertTrue(multi[0].endswith(f"Page 1 of {len(multi)}"))
        self.assertTrue(multi[-1].endswith(f"Page {len(multi)} of {len(multi)}"))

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

    def test_thread_name_prefixes_repo_normalizes_newlines_and_truncates(self):
        presentation = load_presentation_module()

        self.assertEqual(
            presentation.thread_name("Fix shader cache invalidation"),
            "Fix shader cache invalidation",
        )
        self.assertEqual(
            presentation.thread_name(
                "  Fix shader\ncache invalidation  ",
                repository_full_name="GTNewHorizons/GT5-Unofficial",
            ),
            "[GT5-Unofficial] Fix shader cache invalidation",
        )
        self.assertEqual(
            presentation.thread_name(
                "Fix shader cache invalidation",
                pr_url="https://github.com/GTNewHorizons/GT5-Unofficial/pull/5261",
            ),
            "[GT5-Unofficial] Fix shader cache invalidation",
        )
        long_title = "x" * 120
        self.assertEqual(presentation.thread_name(long_title), "x" * 100)
        prefixed_long = presentation.thread_name(
            long_title, repository_full_name="GTNewHorizons/GT5-Unofficial"
        )
        self.assertEqual(len(prefixed_long), 100)
        self.assertTrue(prefixed_long.startswith("[GT5-Unofficial] xxx"))
        self.assertFalse(prefixed_long.endswith("..."))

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
            "Maximum automatic pings: 3\n"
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
        self.assertIn("Maximum automatic pings: 0", overview)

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
            "Maximum automatic pings set to 3",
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
            "Pings: Automatic review assignments, PR approvals and change requests, "
            "PR review comments, Author pushes on claimed PRs",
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
            "Pings: Automatic review assignments, PR approvals and change requests, "
            "PR review comments, Author pushes on claimed PRs",
        )

    def test_profile_dashboard_summary_respects_custom_max_length_for_intro(self):
        presentation = load_presentation_module()
        intro = (
            "You now have access to GitHub Tickets on Alpha Guild. "
            "Link your GitHub account and choose your ping notifications below. "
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
