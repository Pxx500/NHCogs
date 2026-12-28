from __future__ import annotations

import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from NHCogs import approved_guilds
from tests.githubtickets_loader import isolated_githubtickets_modules


def _generate_test_pem() -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


class FakeHTTPResponse:
    def __init__(self, status: int, payload: object = None, headers: dict[str, str] | None = None):
        self.status = status
        self._payload = payload
        self.headers = headers or {}

    async def json(self, content_type=None):
        del content_type
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeHTTPSession:
    def __init__(self, handler):
        self._handler = handler
        self.requests: list[tuple[str, str, dict[str, str], object]] = []

    def request(self, method: str, url: str, *, headers=None, json=None, timeout=None):
        del timeout
        self.requests.append((method, url, dict(headers or {}), json))
        return self._handler(method, url, headers or {}, json)

    async def close(self):
        return None


class FakeSupport:
    def __init__(self):
        self.operational_errors: list[dict[str, object]] = []
        self.global_errors: list[dict[str, object]] = []

    async def report_operational_error(self, **kwargs):
        self.operational_errors.append(kwargs)

    async def report_global_error(self, **kwargs):
        self.global_errors.append(kwargs)


class FakeProjection:
    def __init__(self):
        self.next_id = 100
        self.sent: list[tuple[int, object]] = []
        self.edits: list[tuple[int, object]] = []
        self.deleted_messages: list[tuple[int, int]] = []
        self.deleted_threads: list[int] = []

    async def send_ticket(self, ticket, *, reviewer_github=None):
        self.next_id += 1
        self.sent.append((self.next_id, ticket))
        return self.next_id

    async def create_thread(self, ticket, message_id):
        self.next_id += 1
        return self.next_id

    async def edit_ticket(self, ticket, *, reviewer_github=None):
        self.edits.append((ticket.ticket_id, ticket))

    async def ping_reviewer(self, thread_id, target_user_id, automatic):
        return None

    async def find_ping(self, thread_id, target_user_id, automatic, reserved_at):
        return None

    async def delete_message(self, channel_id, message_id):
        self.deleted_messages.append((channel_id, message_id))

    async def delete_thread(self, thread_id):
        self.deleted_threads.append(thread_id)


class GitHubAppAndSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_credentials_loader_supports_optional_client_id_and_validates(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            pem = _generate_test_pem()
            secret_path = data_path / "secrets" / "github-app.pem"
            secret_path.parent.mkdir(parents=True, exist_ok=True)
            secret_path.write_bytes(pem)

            with isolated_githubtickets_modules(data_path) as mods:
                bot = SimpleNamespace(
                    get_shared_api_tokens=lambda service: self._async_value({})
                )
                self.assertIsNone(
                    await mods.credentials.load_github_app_credentials(bot, data_path)
                )

                bot_ok = SimpleNamespace(
                    get_shared_api_tokens=lambda service: self._async_value(
                        {
                            "organization": "GTNewHorizons",
                            "app_id": "12345",
                            "installation_id": 67890,
                        }
                    )
                )
                creds = await mods.credentials.load_github_app_credentials(
                    bot_ok, data_path
                )
                self.assertIsNotNone(creds)
                assert creds is not None
                self.assertEqual(creds.organization, "GTNewHorizons")
                self.assertEqual(creds.jwt_issuer, "12345")

                bot_with_client = SimpleNamespace(
                    get_shared_api_tokens=lambda service: self._async_value(
                        {
                            "organization": "GTNewHorizons",
                            "app_id": 12345,
                            "client_id": "Iv23liExample",
                            "installation_id": 67890,
                        }
                    )
                )
                creds2 = await mods.credentials.load_github_app_credentials(
                    bot_with_client, data_path
                )
                assert creds2 is not None
                self.assertEqual(creds2.jwt_issuer, "Iv23liExample")

                secret_path.unlink()
                with self.assertRaises(mods.credentials.InvalidGitHubAppCredentials):
                    await mods.credentials.load_github_app_credentials(bot_ok, data_path)

    async def test_leaf_team_selection_username_normalization_and_client_etags(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            pem = _generate_test_pem()
            with isolated_githubtickets_modules(data_path) as mods:
                gh = mods.github_app
                self.assertEqual(gh.normalize_github_username("@Pxx500"), "Pxx500")
                self.assertEqual(
                    gh.normalize_github_username("https://github.com/Pxx500/"),
                    "Pxx500",
                )
                self.assertIsNone(gh.normalize_github_username("-bad-name"))
                self.assertEqual(gh.normalize_github_username("legacy-"), "legacy-")
                self.assertIsNone(gh.normalize_github_username("bad--name"))
                self.assertEqual(
                    gh.normalize_github_search_query("https://github.com/@Pxx50"),
                    "Pxx50",
                )

                teams = (
                    gh.GitHubTeam(1, "developers", "Developers", None),
                    gh.GitHubTeam(2, "admins", "Admins", None),
                    gh.GitHubTeam(3, "rendering-review", "Rendering Review", 1),
                    gh.GitHubTeam(4, "mod-specific-review", "Mod Specific Review", 1),
                    gh.GitHubTeam(5, "ae2-review", "AE2 Review", 4),
                    gh.GitHubTeam(6, "nei-review", "NEI Review", 4),
                )
                leaves = gh.select_leaf_child_teams(teams, "developers")
                self.assertEqual(
                    [team.slug for team in leaves],
                    ["ae2-review", "nei-review", "rendering-review"],
                )

                now = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
                token_expires = (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
                pr_calls = 0

                def handler(method, url, headers, body):
                    nonlocal pr_calls
                    if url.endswith("/access_tokens"):
                        return FakeHTTPResponse(
                            201, {"token": "ghs_test", "expires_at": token_expires}
                        )
                    if url.endswith("/repos/GTNewHorizons/GT5-Unofficial/pulls/42"):
                        pr_calls += 1
                        if headers.get("If-None-Match") == '"etag-1"':
                            return FakeHTTPResponse(304, None, {"ETag": '"etag-1"'})
                        return FakeHTTPResponse(
                            200,
                            {
                                "id": 999,
                                "number": 42,
                                "title": "Fix multiblock",
                                "html_url": "https://github.com/GTNewHorizons/GT5-Unofficial/pull/42",
                                "state": "open",
                                "draft": False,
                                "merged": False,
                                "updated_at": "2026-12-22T00:00:00Z",
                                "user": {"id": 501, "login": "author-dev"},
                                "base": {
                                    "repo": {
                                        "id": 77,
                                        "full_name": "GTNewHorizons/GT5-Unofficial",
                                    }
                                },
                                "labels": [{"name": "Discord Ticket"}],
                                "assignees": [{"id": 502, "login": "rev-dev"}],
                                "requested_teams": [
                                    {"id": 3, "slug": "rendering-review", "name": "Rendering Review"}
                                ],
                            },
                            {"ETag": '"etag-1"'},
                        )
                    if "/issues/42/timeline" in url:
                        return FakeHTTPResponse(
                            200,
                            [
                                {
                                    "id": 1001,
                                    "event": "assigned",
                                    "assignee": {"id": 502, "login": "rev-dev"},
                                    "created_at": "2026-12-22T00:01:00Z",
                                },
                                {
                                    "id": 1002,
                                    "event": "reviewed",
                                    "user": {"id": 503, "login": "other-dev"},
                                    "state": "APPROVED",
                                    "submitted_at": "2026-12-22T00:02:00Z",
                                },
                                {
                                    "id": 1003,
                                    "event": "assigned",
                                    "assignee": None,
                                    "created_at": "2026-12-22T00:03:00Z",
                                },
                            ],
                            {"ETag": '"tl-1"'},
                        )
                    return FakeHTTPResponse(404)

                session = FakeHTTPSession(handler)
                creds = gh.GitHubAppCredentials(
                    organization="GTNewHorizons",
                    app_id=10,
                    installation_id=20,
                    private_key=pem,
                )
                client = gh.GitHubAppClient(creds, session=session, clock=lambda: now)

                first = await client.get_pull_request("GTNewHorizons", "GT5-Unofficial", 42)
                self.assertTrue(first.modified)
                assert first.value is not None
                self.assertEqual(first.etag, '"etag-1"')
                self.assertEqual(first.value.title, "Fix multiblock")
                self.assertEqual(first.value.requested_teams[0].slug, "rendering-review")

                second = await client.get_pull_request(
                    "GTNewHorizons", "GT5-Unofficial", 42, etag=first.etag
                )
                self.assertFalse(second.modified)
                self.assertIsNone(second.value)
                self.assertEqual(pr_calls, 2)

                tl = await client.list_issue_timeline("GTNewHorizons", "GT5-Unofficial", 42)
                self.assertTrue(tl.modified)
                assert tl.value is not None
                self.assertEqual(len(tl.value), 2)
                self.assertEqual(tl.value[0].kind, "assigned")
                self.assertEqual(tl.value[1].kind, "reviewed")
                self.assertEqual(tl.value[1].review_state, "approved")

    def test_assignment_events_tell_apart_who_assigned(self):
        with isolated_githubtickets_modules(Path("unused")) as mods:
            for actor, expected in (
                ({"id": 7, "login": "author", "type": "User"}, True),
                ({"id": 502, "login": "rev-dev", "type": "User"}, False),
                ({"id": 9, "login": "tickets[bot]", "type": "Bot"}, False),
                (None, False),
            ):
                event = mods.github_app._decode_timeline_event({
                    "id": 1, "event": "assigned", "actor": actor,
                    "assignee": {"id": 502, "login": "rev-dev"},
                    "created_at": "2026-12-22T00:01:00Z",
                })
                self.assertIs(event.assigned_by_other, expected)

    async def test_review_request_api_checks_all_pages_and_sends_only_one_login(self):
        with isolated_githubtickets_modules(Path("unused")) as mods:
            gh = mods.github_app
            client = object.__new__(gh.GitHubAppClient)
            calls = []

            async def request(method, path, **kwargs):
                calls.append((method, path, kwargs.get("json")))
                if method != "GET":
                    return 200, {}, {}
                if path.endswith("page=1"):
                    return 200, {}, [{"user": {"login": "dev"}, "submitted_at": None}] * 100
                return 200, {}, [{"user": {"login": "Dev"}, "submitted_at": "now", "state": "COMMENTED"}]

            client._installation_request = request
            self.assertTrue(await client.has_reviewed("a", "b", 1, "dev"))
            self.assertEqual(len(calls), 2)
            for requested in (True, False):
                await client.set_review_request("a", "b", 1, "dev", requested=requested)
            path = "/repos/a/b/pulls/1/requested_reviewers"
            self.assertEqual(calls[2:], [
                ("POST", path, {"reviewers": ["dev"]}), ("DELETE", path, {"reviewers": ["dev"]}),
            ])
            event = gh._decode_timeline_event({
                "event": "review_requested", "created_at": "2026-12-24T12:00:00Z",
                "requested_reviewer": {"id": 123, "login": "Dev"},
                "actor": {"type": "Bot", "login": "example[bot]"},
            })
            self.assertTrue(event.requested_by_bot)

    async def test_spaced_ticket_label_search_and_remove_encoding(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            pem = _generate_test_pem()
            with isolated_githubtickets_modules(data_path) as mods:
                gh = mods.github_app
                now = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
                token_expires = (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
                search_urls: list[str] = []
                delete_urls: list[str] = []

                def handler(method, url, headers, body):
                    if url.endswith("/access_tokens"):
                        return FakeHTTPResponse(
                            201, {"token": "ghs_test", "expires_at": token_expires}
                        )
                    if "/search/issues?" in url:
                        search_urls.append(url)
                        return FakeHTTPResponse(
                            200,
                            {
                                "items": [
                                    {
                                        "number": 42,
                                        "title": "Fix multiblock",
                                        "html_url": "https://github.com/GTNewHorizons/GT5-Unofficial/pull/42",
                                        "draft": False,
                                        "updated_at": "2026-12-22T00:00:00Z",
                                        "labels": [{"name": "Discord Ticket"}],
                                    }
                                ]
                            },
                            {"ETag": '"search-1"'},
                        )
                    if method == "DELETE" and "/issues/42/labels/" in url:
                        delete_urls.append(url)
                        return FakeHTTPResponse(204, None, {"Date": "Wed, 23 Dec 2026 17:36:45 GMT"})
                    if "/users/" in url:
                        login = url.rsplit("/", 1)[1]
                        kind = {"octocat": "User", "GTNewHorizons": "Organization"}.get(login)
                        if kind is not None:
                            return FakeHTTPResponse(
                                200, {"id": 5, "login": login, "type": kind}, {}
                            )
                    return FakeHTTPResponse(404)

                creds = gh.GitHubAppCredentials(
                    organization="GTNewHorizons",
                    app_id=10,
                    installation_id=20,
                    private_key=pem,
                )
                client = gh.GitHubAppClient(
                    creds,
                    session=FakeHTTPSession(handler),
                    clock=lambda: now,
                )

                found = await client.search_labeled_pull_requests(mods.models.TICKET_LABEL)
                self.assertTrue(found.modified)
                assert found.value is not None
                self.assertEqual(len(found.value), 1)
                self.assertEqual(found.value[0].labels, ("Discord Ticket",))
                self.assertIn("label%3A%22Discord+Ticket%22", search_urls[0])

                removed_at = await client.remove_label(
                    "GTNewHorizons", "GT5-Unofficial", 42, mods.models.TICKET_LABEL
                )
                self.assertEqual(
                    removed_at, datetime(2026, 12, 23, 17, 36, 45, tzinfo=timezone.utc)
                )
                self.assertTrue(delete_urls[0].endswith("/issues/42/labels/Discord%20Ticket"))

                self.assertEqual(
                    await client.get_user("@octocat"), gh.GitHubUser(5, "octocat")
                )
                self.assertIsNone(await client.get_user("GTNewHorizons"))
                self.assertIsNone(await client.get_user("missing"))

    async def test_store_v2_to_v3_clean_reset_and_team_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            db_path = data_path / "githubtickets.sqlite"
            now = datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc)

            with isolated_githubtickets_modules(data_path) as mods:
                conn = sqlite3.connect(db_path)
                try:
                    mods.store._create_schema_v1(conn)
                    conn.execute(
                        "INSERT INTO categories (guild_id, name, created_at) VALUES (1, 'oldcat', ?)",
                        (now.isoformat(),),
                    )
                    conn.execute(
                        "INSERT INTO profiles (guild_id, user_id, github_username, automatic_pings, updated_at) "
                        "VALUES (1, 10, 'Pxx500', 1, ?)",
                        (now.isoformat(),),
                    )
                    conn.execute(
                        "INSERT INTO tickets (public_token, guild_id, channel_id, author_id, pr_title, pr_url, "
                        "category_display, routing_mode, state, created_at, updated_at) "
                        "VALUES ('tok', 1, 2, 10, 'Old PR', 'https://example.com', 'oldcat', 'none', 'open', ?, ?)",
                        (now.isoformat(), now.isoformat()),
                    )
                    conn.execute("PRAGMA user_version = 2")
                    conn.commit()
                finally:
                    conn.close()

                store = mods.store.GitHubTicketsStore(db_path)
                store.runtime_guild_id = 1
                store.open()
                try:
                    await store.initialize()
                    self.assertEqual(await store.list_active_tickets(), ())
                    preserved = await store.get_profile(1, 10)
                    assert preserved is not None
                    self.assertEqual(preserved.github_username, "Pxx500")
                    self.assertIsNone(preserved.github_user_id)

                    gh = mods.github_app
                    team_render = gh.GitHubTeam(100, "rendering-review", "Rendering Review", 1)
                    team_leads = gh.GitHubTeam(101, "game-balance-leads", "Game Balance Leads", 1)
                    await store.sync_teams(
                        1,
                        [
                            (team_render, [gh.GitHubUser(7001, "Pxx500")]),
                            (team_leads, [gh.GitHubUser(7002, "BalanceLead")]),
                        ],
                        now,
                    )
                    backfilled = await store.get_profile(1, 10)
                    assert backfilled is not None
                    self.assertEqual(backfilled.github_user_id, 7001)

                    await store.set_team_excluded(1, 101, True)
                    await store.sync_teams(
                        1,
                        [
                            (team_render, [gh.GitHubUser(7001, "Pxx500Renamed")]),
                            (team_leads, [gh.GitHubUser(7002, "BalanceLead")]),
                        ],
                        now + timedelta(hours=1),
                    )
                    active_teams = await store.list_teams(1)
                    self.assertEqual([t.team_id for t in active_teams], [100])
                    renamed = await store.get_profile(1, 10)
                    assert renamed is not None
                    self.assertEqual(renamed.github_username, "Pxx500Renamed")
                finally:
                    store.close()

    async def test_store_duplicate_github_link_looser_search_and_outbox_superseding(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            db_path = data_path / "githubtickets.sqlite"
            now = datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc)

            with isolated_githubtickets_modules(data_path) as mods:
                store = mods.store.GitHubTicketsStore(db_path)
                store.runtime_guild_id = 1
                store.open()
                try:
                    await store.initialize()
                    await store.save_profile(
                        guild_id=1,
                        user_id=10,
                        github_user_id=7001,
                        github_username="Pxx500Renamed",
                        automatic_pings=True,
                        updated_at=now,
                    )
                    with self.assertRaises(mods.models.GitHubAccountAlreadyLinked):
                        await store.save_profile(
                            guild_id=1,
                            user_id=20,
                            github_user_id=7001,
                            github_username="Pxx500Renamed",
                            automatic_pings=True,
                            updated_at=now,
                        )

                    await store.save_profile(
                        guild_id=1,
                        user_id=21,
                        github_user_id=7003,
                        github_username="DreamMasterXXL",
                        automatic_pings=True,
                        updated_at=now,
                    )
                    self.assertEqual(
                        [p.user_id for p in await store.search_profiles_by_github_username(1, "master")],
                        [21],
                    )
                    self.assertEqual(
                        [p.user_id for p in await store.search_profiles_by_github_username(1, "@dream")],
                        [21],
                    )
                    self.assertEqual(
                        [
                            p.user_id
                            for p in await store.search_profiles_by_github_username(
                                1, "https://github.com/DreamMastrXXL"
                            )
                        ],
                        [21],
                    )

                    op = mods.models.GitHubOutboxOperation
                    await store.enqueue_outbox(
                        guild_id=1,
                        repository_id=77,
                        pr_number=5,
                        repository_full_name="GTNewHorizons/GT5-Unofficial",
                        operation=op.ADD_LABEL,
                        payload="Discord Ticket",
                        now=now,
                    )
                    await store.enqueue_outbox(
                        guild_id=1,
                        repository_id=77,
                        pr_number=5,
                        repository_full_name="GTNewHorizons/GT5-Unofficial",
                        operation=op.REMOVE_LABEL,
                        payload="Discord Ticket",
                        now=now,
                    )
                    due = await store.list_due_outbox(now + timedelta(seconds=1))
                    self.assertEqual(len(due), 1)
                    self.assertEqual(due[0].operation, op.REMOVE_LABEL)
                finally:
                    store.close()

    @staticmethod
    async def _build_sync_harness(mods, data_path: Path, now: datetime):
        gh = mods.github_app
        store = mods.store.GitHubTicketsStore(data_path / "tickets.sqlite")
        store.runtime_guild_id = 1
        store.open()
        await store.initialize()
        team_ae2 = gh.GitHubTeam(50, "ae2-review", "AE2 Review", 1)
        await store.sync_teams(
            1,
            [
                (
                    team_ae2,
                    [
                        gh.GitHubUser(801, "DevA"),
                        gh.GitHubUser(802, "DevB"),
                        gh.GitHubUser(803, "AuthorDev"),
                    ],
                )
            ],
            now,
        )
        for uid, gh_id, login in (
            (101, 801, "DevA"),
            (102, 802, "DevB"),
            (103, 803, "AuthorDev"),
        ):
            await store.save_profile(
                guild_id=1,
                user_id=uid,
                github_user_id=gh_id,
                github_username=login,
                automatic_pings=True,
                updated_at=now,
            )

        state = {
            "snapshot": gh.PullRequestSnapshot(
                repository_id=77,
                pr_number=99,
                github_pr_id=9900,
                repository_full_name="GTNewHorizons/Applied-Energistics-2-NH",
                title="Speed up crafting",
                url="https://github.com/GTNewHorizons/Applied-Energistics-2-NH/pull/99",
                state="open",
                draft=False,
                merged=False,
                author=gh.GitHubUser(803, "AuthorDev"),
                updated_at=now,
                labels=(),
                assignees=(),
                requested_teams=(team_ae2,),
                etag='"pr-1"',
                mergeable=True,
            ),
            "timeline": [],
            "calls": [],
        }

        class StubClient:
            organization = "GTNewHorizons"

            async def get_pull_request(self, owner, repo, number, *, etag=None):
                snap = state["snapshot"]
                if etag is not None and etag == snap.etag:
                    return gh.ConditionalResult(False, None, etag)
                return gh.ConditionalResult(True, snap, snap.etag)

            async def search_labeled_pull_requests(self, label, *, etag=None):
                snap = state["snapshot"]
                items = (
                    (
                        gh.SearchPullRequestItem(
                            repository_full_name=snap.repository_full_name,
                            pr_number=snap.pr_number,
                            url=snap.url,
                            title=snap.title,
                            draft=snap.draft,
                            updated_at=snap.updated_at,
                            labels=snap.labels,
                        ),
                    )
                    if snap.has_label(label)
                    else ()
                )
                return gh.ConditionalResult(True, items, '"search-1"')

            async def list_issue_timeline(
                self, owner, repo, number, *, etag=None, start_page=1
            ):
                del start_page
                events = tuple(state["timeline"])
                return gh.ConditionalResult(
                    True, events, f'"tl-{len(events)}"', last_page=1
                )

            async def add_label(self, owner, repo, number, label):
                state["calls"].append(("add_label", (owner, repo, number, label)))
                return state["clock"][0]

            async def remove_label(self, owner, repo, number, label):
                state["calls"].append(("remove_label", (owner, repo, number, label)))
                return state["clock"][0]

            async def request_team_reviewers(self, owner, repo, number, slugs):
                state["calls"].append(("request_teams", tuple(slugs)))

            async def has_reviewed(self, owner, repo, number, login):
                return any(
                    e.kind == "reviewed" and e.actor and e.actor.login == login
                    for e in state["timeline"]
                )

            async def set_review_request(self, owner, repo, number, login, *, requested):
                state["calls"].append(("request_reviewer" if requested else "remove_review_request", login))

            async def add_assignee(self, owner, repo, number, login):
                state["calls"].append(("add_assignee", login))

            async def remove_assignee(self, owner, repo, number, login):
                state["calls"].append(("remove_assignee", login))
                return state["clock"][0]

        client = StubClient()
        guild_settings = mods.settings.GuildSettings.from_mapping(
            {"ticket_channel_id": 500}
        )

        async def get_settings(_gid):
            return guild_settings

        async def get_candidates(_ticket):
            return ()

        clock_box = [now]
        coordinator = mods.coordinator.TicketCoordinator(
            store,
            FakeProjection(),
            support=FakeSupport(),
            get_settings=get_settings,
            get_candidates=get_candidates,
            wake_deadlines=lambda: None,
            get_github_client=lambda: client,
            clock=lambda: clock_box[0],
        )
        sync_service = mods.github_sync.GitHubSyncService(
            store,
            client,
            coordinator,
            support=FakeSupport(),
            get_guild_ids=lambda: (1,),
            get_settings=get_settings,
            is_eligible_member=lambda gid, uid: uid in {101, 102, 103},
            clock=lambda: clock_box[0],
        )
        state["clock"] = clock_box
        return store, coordinator, sync_service, state

    async def test_other_servers_never_write_to_github(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            now = datetime(2026, 12, 22, 2, 0, tzinfo=timezone.utc)
            with isolated_githubtickets_modules(data_path) as mods:
                store, coordinator, sync_service, state = await self._build_sync_harness(
                    mods, data_path, now
                )
                try:
                    created = await coordinator.create_ticket(
                        mods.coordinator.TicketRequest(
                            guild_id=1,
                            pr_url=state["snapshot"].url,
                            routing_mode=mods.models.RoutingMode.AUTOMATIC,
                            direct_target_id=None,
                            team_ids=(),
                        ),
                        mods.coordinator.TicketActor(103, True, False),
                    )
                    self.assertTrue(created.success, created.response)
                    self.assertTrue(await store.list_due_outbox(now))
                    state["calls"].clear()
                    with mock.patch.object(approved_guilds, "APPROVED_GUILD_IDS", frozenset({2})):
                        await sync_service.drain_outbox_once()
                    self.assertEqual(state["calls"], [])
                    self.assertFalse(await store.list_due_outbox(now))
                finally:
                    store.close()

    async def test_bidirectional_sync_timeline_ordering_and_review_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            now = datetime(2026, 12, 22, 2, 0, tzinfo=timezone.utc)
            with isolated_githubtickets_modules(data_path) as mods:
                gh = mods.github_app
                store, coordinator, sync_service, state = await self._build_sync_harness(
                    mods, data_path, now
                )
                try:
                    actor = mods.coordinator.TicketActor(103, True, False)
                    res = await coordinator.create_ticket(
                        mods.coordinator.TicketRequest(
                            guild_id=1,
                            pr_url=state["snapshot"].url,
                            routing_mode=mods.models.RoutingMode.AUTOMATIC,
                            direct_target_id=None,
                            team_ids=(),
                        ),
                        actor,
                    )
                    self.assertTrue(res.success, res.response)
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertEqual(ticket.team_ids, (50,))
                    self.assertEqual(ticket.team_display, "AE2 Review")

                    await sync_service.poll_active_tickets_once()
                    self.assertIsNotNone(await store.get_active_ticket_by_pr(1, 77, 99))

                    await sync_service.drain_outbox_once()
                    self.assertIn(
                        ("add_label", ("GTNewHorizons", "Applied-Energistics-2-NH", 99, "Discord Ticket")),
                        state["calls"],
                    )

                    state["snapshot"] = replace(
                        state["snapshot"],
                        labels=("Discord Ticket",),
                        etag='"pr-2"',
                    )
                    state["timeline"].append(
                        gh.TimelineEvent(
                            kind="reviewed",
                            actor=gh.GitHubUser(802, "DevB"),
                            occurred_at=now + timedelta(minutes=1),
                            event_id="rev-1",
                            review_state="approved",
                        )
                    )
                    await sync_service.poll_active_tickets_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertEqual(ticket.state, mods.models.TicketState.CLAIMED)
                    self.assertEqual([r.user_id for r in ticket.assigned], [102])
                    await sync_service.drain_outbox_once()
                    self.assertIn(("add_assignee", "DevB"), state["calls"])

                    state["snapshot"] = replace(
                        state["snapshot"],
                        assignees=(gh.GitHubUser(801, "DevA"),),
                        etag='"pr-3"',
                    )
                    state["timeline"].extend(
                        (
                            gh.TimelineEvent(
                                kind="assigned",
                                actor=gh.GitHubUser(801, "DevA"),
                                occurred_at=now + timedelta(minutes=2),
                                event_id="asg-1",
                            ),
                            gh.TimelineEvent(
                                kind="unassigned",
                                actor=gh.GitHubUser(802, "DevB"),
                                occurred_at=now + timedelta(minutes=3),
                                event_id="unasg-1",
                            ),
                        )
                    )
                    await sync_service.poll_active_tickets_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertEqual(ticket.state, mods.models.TicketState.CLAIMED)
                    self.assertEqual([r.user_id for r in ticket.assigned], [101])
                finally:
                    store.close()

    async def test_outdated_snapshots_do_not_undo_the_bots_own_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            now = datetime(2026, 12, 22, 2, 0, tzinfo=timezone.utc)
            with isolated_githubtickets_modules(data_path) as mods:
                gh = mods.github_app
                store, coordinator, sync_service, state = await self._build_sync_harness(
                    mods, data_path, now
                )
                repository = state["snapshot"].repository_full_name
                unlabeled = state["snapshot"]
                dev_a = gh.GitHubUser(801, "DevA")
                try:
                    actor = mods.coordinator.TicketActor(103, True, True)
                    created = await coordinator.create_ticket(
                        mods.coordinator.TicketRequest(
                            guild_id=1,
                            pr_url=unlabeled.url,
                            routing_mode=mods.models.RoutingMode.AUTOMATIC,
                            direct_target_id=None,
                            team_ids=(),
                        ),
                        actor,
                    )
                    self.assertTrue(created.success, created.response)
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    state["clock"][0] += timedelta(seconds=10)
                    await sync_service.drain_outbox_once()

                    # GitHub still serves the state from before the label was added
                    await sync_service.check_pull_request(repository, 99)
                    self.assertEqual(
                        (await store.get_active_ticket_by_pr(1, 77, 99)).ticket_id,
                        ticket.ticket_id,
                    )

                    assigned = replace(
                        unlabeled,
                        labels=("Discord Ticket",),
                        assignees=(dev_a,),
                        updated_at=state["clock"][0],
                        etag='"assigned"',
                    )
                    state["snapshot"] = assigned
                    await sync_service.check_pull_request(repository, 99)
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    self.assertEqual([r.user_id for r in ticket.assigned], [101])

                    released = await coordinator.unassign(ticket.ticket_id, actor)
                    self.assertTrue(released.success, released.response)
                    state["clock"][0] += timedelta(seconds=10)
                    await sync_service.drain_outbox_once()
                    self.assertIn(("remove_assignee", "DevA"), state["calls"])
                    state["snapshot"] = replace(assigned, etag='"outdated"')
                    await sync_service.check_pull_request(repository, 99)
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    self.assertFalse(ticket.assigned)

                    # Assigning the same person again on GitHub claims the ticket
                    state["clock"][0] += timedelta(seconds=10)
                    state["snapshot"] = replace(
                        assigned, updated_at=state["clock"][0], etag='"reassigned"'
                    )
                    await sync_service.check_pull_request(repository, 99)
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    self.assertEqual([r.user_id for r in ticket.assigned], [101])

                    # Removing the label on GitHub still finishes the ticket
                    state["clock"][0] += timedelta(seconds=10)
                    state["snapshot"] = replace(
                        unlabeled, updated_at=state["clock"][0], etag='"unlabeled"'
                    )
                    await sync_service.check_pull_request(repository, 99)
                    self.assertIsNone(await store.get_active_ticket_by_pr(1, 77, 99))
                finally:
                    store.close()

    async def test_polls_report_work_that_needs_a_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            now = datetime(2026, 12, 22, 2, 0, tzinfo=timezone.utc)
            with isolated_githubtickets_modules(data_path) as mods:
                store, _coordinator, sync_service, state = await self._build_sync_harness(
                    mods, data_path, now
                )
                client = sync_service._client
                state["snapshot"] = replace(state["snapshot"], labels=("Discord Ticket",))
                search, read = client.search_labeled_pull_requests, client.get_pull_request

                async def search_without_etag(label, *, etag=None):
                    return replace(await search(label, etag=etag), etag=None)

                async def read_during_outbox_delivery(*args, **kwargs):
                    sync_service._outbox_generation += 1
                    return await read(*args, **kwargs)

                try:
                    # GitHub search responses carry no ETag
                    client.search_labeled_pull_requests = search_without_etag
                    self.assertTrue(await sync_service.poll_labeled_pull_requests_once())
                    self.assertIsNotNone(await store.get_active_ticket_by_pr(1, 77, 99))
                    self.assertTrue(await sync_service.poll_active_tickets_once())

                    client.get_pull_request = read_during_outbox_delivery
                    self.assertFalse(await sync_service.poll_active_tickets_once())
                    client.get_pull_request = mock.AsyncMock(
                        side_effect=mods.github_app.GitHubRequestError(
                            "read", retryable=True
                        )
                    )
                    self.assertFalse(await sync_service.poll_active_tickets_once())
                finally:
                    store.close()

    async def test_event_check_creates_updates_and_closes_the_ticket(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            now = datetime(2026, 12, 22, 2, 0, tzinfo=timezone.utc)
            with isolated_githubtickets_modules(data_path) as mods:
                gh = mods.github_app
                store, _coordinator, sync_service, state = await self._build_sync_harness(
                    mods, data_path, now
                )
                repository = state["snapshot"].repository_full_name.casefold()
                try:
                    await sync_service.check_pull_request(repository, 99)
                    self.assertIsNone(await store.get_active_ticket_by_pr(1, 77, 99))

                    labeled = replace(state["snapshot"], labels=("Discord Ticket",))
                    state["snapshot"] = replace(labeled, draft=True, etag='"draft"')
                    await sync_service.check_pull_request(repository, 99)
                    self.assertIsNone(await store.get_active_ticket_by_pr(1, 77, 99))

                    state["snapshot"] = replace(labeled, etag='"labeled"')
                    await sync_service.check_pull_request(repository, 99)
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None

                    await sync_service.check_pull_request(repository, 99)
                    self.assertEqual(len(await store.list_active_tickets()), 1)

                    state["timeline"].append(
                        gh.TimelineEvent(
                            kind="reviewed",
                            actor=gh.GitHubUser(802, "DevB"),
                            occurred_at=now + timedelta(minutes=1),
                            event_id="rev-1",
                            review_state="approved",
                        )
                    )
                    await sync_service.check_pull_request(repository, 100)
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    self.assertFalse(ticket.assigned)
                    await sync_service.check_pull_request(repository, 99)
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    self.assertEqual([r.user_id for r in ticket.assigned], [102])

                    state["snapshot"] = replace(
                        state["snapshot"], state="closed", merged=True, etag='"merged"'
                    )
                    await sync_service.check_pull_request(repository, 99)
                    self.assertIsNone(await store.get_active_ticket_by_pr(1, 77, 99))
                finally:
                    store.close()

    async def test_bidirectional_label_parity_and_anti_resurrection(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            now = datetime(2026, 12, 22, 2, 0, tzinfo=timezone.utc)
            with isolated_githubtickets_modules(data_path) as mods:
                gh = mods.github_app
                store, coordinator, sync_service, state = await self._build_sync_harness(
                    mods, data_path, now
                )
                try:
                    state["snapshot"] = replace(
                        state["snapshot"],
                        labels=("Discord Ticket",),
                        assignees=(gh.GitHubUser(801, "DevA"),),
                    )
                    await sync_service.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertEqual([r.user_id for r in ticket.assigned], [101])

                    actor = mods.coordinator.TicketActor(103, True, False)
                    fin = await coordinator.mark_finished(ticket.ticket_id, actor)
                    self.assertTrue(fin.success)
                    self.assertIsNone(await store.get_active_ticket_by_pr(1, 77, 99))
                    state["clock"][0] += timedelta(seconds=30)

                    await sync_service.poll_labeled_pull_requests_once()
                    self.assertIsNone(await store.get_active_ticket_by_pr(1, 77, 99))

                    await sync_service.drain_outbox_once()
                    self.assertIn(
                        ("remove_label", ("GTNewHorizons", "Applied-Energistics-2-NH", 99, "Discord Ticket")),
                        state["calls"],
                    )

                    # A snapshot from before the removal never recreates the ticket.
                    state["clock"][0] += timedelta(minutes=3)
                    await sync_service.poll_labeled_pull_requests_once()
                    self.assertIsNone(await store.get_active_ticket_by_pr(1, 77, 99))

                    # Relabeling creates a new ticket on the next poll, even seconds after removal.
                    state["snapshot"] = replace(
                        state["snapshot"],
                        updated_at=now + timedelta(seconds=41),
                        etag='"pr-relabeled"',
                    )
                    await sync_service.poll_labeled_pull_requests_once()
                    recreated = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert recreated is not None
                    self.assertEqual([r.user_id for r in recreated.assigned], [101])

                    state["snapshot"] = replace(
                        state["snapshot"],
                        labels=(),
                        etag='"pr-4"',
                    )
                    await sync_service.poll_active_tickets_once()
                    self.assertIsNone(await store.get_active_ticket_by_pr(1, 77, 99))
                finally:
                    store.close()

    async def test_credentials_parse_save_load_and_clear_round_trip(self):
        pem_text = _generate_test_pem().decode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            with isolated_githubtickets_modules(data_path) as mods:
                creds_mod = mods.credentials
                parsed = creds_mod.parse_github_app_credentials(
                    organization="GTNewHorizons",
                    app_id="12345",
                    installation_id="67890",
                    private_key_pem=pem_text,
                )
                self.assertEqual(parsed.organization, "GTNewHorizons")
                self.assertEqual(parsed.app_id, 12345)
                self.assertEqual(parsed.installation_id, 67890)

                for bad_kwargs, expected_field in (
                    ({"organization": "bad/org", "app_id": "1", "installation_id": "2", "private_key_pem": pem_text}, "organization"),
                    ({"organization": "GTNewHorizons", "app_id": "abc", "installation_id": "2", "private_key_pem": pem_text}, "app_id"),
                    ({"organization": "GTNewHorizons", "app_id": "1", "installation_id": "0", "private_key_pem": pem_text}, "installation_id"),
                    ({"organization": "GTNewHorizons", "app_id": "1", "installation_id": "2", "private_key_pem": "not-a-key"}, "private_key"),
                ):
                    with self.assertRaises(creds_mod.InvalidGitHubAppCredentials) as ctx:
                        creds_mod.parse_github_app_credentials(**bad_kwargs)
                    self.assertEqual(ctx.exception.field, expected_field)

                stored_tokens: dict[str, dict[str, str]] = {}

                class TokenBot:
                    async def get_shared_api_tokens(self, service):
                        return dict(stored_tokens.get(service, {}))

                    async def set_shared_api_tokens(self, service, **tokens):
                        stored_tokens.setdefault(service, {}).update(tokens)

                    async def remove_shared_api_services(self, *services):
                        for service in services:
                            stored_tokens.pop(service, None)

                bot = TokenBot()
                await creds_mod.save_github_app_credentials(bot, data_path, parsed)
                loaded = await creds_mod.load_github_app_credentials(bot, data_path)
                self.assertEqual(loaded, parsed)
                self.assertTrue((data_path / "secrets" / "github-app.pem").exists())

                await creds_mod.clear_github_app_credentials(bot, data_path)
                self.assertIsNone(await creds_mod.load_github_app_credentials(bot, data_path))
                self.assertFalse((data_path / "secrets" / "github-app.pem").exists())

    async def test_app_command_owner_gate_modal_setup_and_clear(self):
        pem_text = _generate_test_pem().decode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            with isolated_githubtickets_modules(data_path) as mods:
                stored_tokens: dict[str, dict[str, str]] = {}

                class OwnerBot:
                    guilds = ()

                    async def is_owner(self, user):
                        return user.id == 1

                    async def get_shared_api_tokens(self, service):
                        return dict(stored_tokens.get(service, {}))

                    async def set_shared_api_tokens(self, service, **tokens):
                        stored_tokens.setdefault(service, {}).update(tokens)

                    async def remove_shared_api_services(self, *services):
                        for service in services:
                            stored_tokens.pop(service, None)

                bot = OwnerBot()
                cog = mods.githubtickets.GitHubTickets(bot, FakeSupport())
                cog.store.runtime_guild_id = 42
                try:
                    owner = SimpleNamespace(
                        id=1, guild_permissions=SimpleNamespace(manage_messages=True)
                    )
                    other = SimpleNamespace(
                        id=2, guild_permissions=SimpleNamespace(manage_messages=True)
                    )
                    self.assertTrue(
                        await mods.githubtickets.GitHubTickets.githubtickets_setupapp.can_run(
                            SimpleNamespace(bot=bot, author=owner)
                        )
                    )
                    self.assertFalse(
                        await mods.githubtickets.GitHubTickets.githubtickets_setupapp.can_run(
                            SimpleNamespace(bot=bot, author=other)
                        )
                    )

                    ctx = SimpleNamespace(
                        bot=bot,
                        author=owner,
                        guild=SimpleNamespace(id=42),
                        send=mock.AsyncMock(),
                    )
                    await cog.githubtickets_setupapp(ctx)
                    view = ctx.send.await_args.kwargs["view"]
                    self.assertIn("Not configured", ctx.send.await_args.args[0])

                    non_owner_click = SimpleNamespace(
                        user=other, response=mock.AsyncMock()
                    )
                    self.assertFalse(await view.interaction_check(non_owner_click))

                    owner_click = SimpleNamespace(
                        user=owner, response=mock.AsyncMock()
                    )
                    self.assertTrue(await view.interaction_check(owner_click))
                    await view.children[0].callback(owner_click)
                    modal = owner_click.response.send_modal.await_args.args[0]

                    modal.organization.value = "GTNewHorizons"
                    modal.app_id.value = "12345"
                    modal.installation_id.value = "67890"
                    modal.private_key.value = pem_text
                    submit_interaction = SimpleNamespace(
                        client=bot,
                        user=owner,
                        guild_id=42,
                        response=mock.AsyncMock(),
                        followup=SimpleNamespace(send=mock.AsyncMock()),
                    )
                    with mock.patch.object(
                        mods.github_app.GitHubAppClient,
                        "verify_installation",
                        new=mock.AsyncMock(),
                    ):
                        await modal.on_submit(submit_interaction)

                    self.assertIsNotNone(cog._github_client)
                    self.assertIn(
                        "GTNewHorizons",
                        submit_interaction.followup.send.await_args.args[0],
                    )
                    self.assertEqual(stored_tokens["githubtickets"]["app_id"], "12345")

                    await cog.githubtickets_setupapp(ctx)
                    connected_view = ctx.send.await_args.kwargs["view"]
                    clear_click = SimpleNamespace(
                        client=bot,
                        user=owner,
                        response=mock.AsyncMock(),
                        followup=SimpleNamespace(send=mock.AsyncMock()),
                    )
                    await connected_view.children[1].callback(clear_click)
                    self.assertIsNone(cog._github_client)
                    self.assertNotIn("githubtickets", stored_tokens)
                finally:
                    await cog.cog_unload()

    async def test_org_invite_commands_and_opt_in_request_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            with isolated_githubtickets_modules(data_path) as mods:
                gh = mods.github_app
                creds = gh.GitHubAppCredentials("GTNewHorizons", 1, 2, _generate_test_pem())
                now = datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc)

                def member_handler(method, url, _headers, _json):
                    if method == "POST" and url.endswith("/access_tokens"):
                        return FakeHTTPResponse(
                            201,
                            {"token": "inst-tok", "expires_at": "2026-12-22T17:00:00Z"},
                        )
                    if url.endswith("/orgs/GTNewHorizons/members/OrgDev"):
                        return FakeHTTPResponse(204)
                    if url.endswith("/orgs/GTNewHorizons/members/NewDev"):
                        return FakeHTTPResponse(404)
                    raise AssertionError(f"unexpected {method} {url}")

                client = gh.GitHubAppClient(
                    creds, session=FakeHTTPSession(member_handler), clock=lambda: now
                )
                self.assertTrue(await client.is_org_member("OrgDev"))
                self.assertFalse(await client.is_org_member("NewDev"))

                default_role = object()
                sent_messages: list[tuple[tuple[object, ...], dict[str, object]]] = []

                class FakeTextChannel(mods.githubtickets.discord.TextChannel):
                    def __init__(self, cid: int, *, private: bool):
                        self.id = cid
                        self.mention = f"<#{cid}>"
                        self._private = private

                    def permissions_for(self, target):
                        return SimpleNamespace(
                            view_channel=not self._private if target is default_role else True,
                            manage_messages=target is not default_role,
                        )

                    async def send(self, *args, **kwargs):
                        sent_messages.append((args, kwargs))

                public_ch = FakeTextChannel(10, private=False)
                private_ch = FakeTextChannel(11, private=True)
                ping_role = type("FakeRole", (mods.githubtickets.discord.Role,), {"id": 77, "mention": "<@&77>"})()
                guild = SimpleNamespace(
                    id=42,
                    default_role=default_role,
                    get_channel={10: public_ch, 11: private_ch}.get,
                    get_role={77: ping_role}.get,
                    get_member=lambda _uid: None,
                )
                bot = SimpleNamespace(guilds=(guild,), get_guild={42: guild}.get)
                cog = mods.githubtickets.GitHubTickets(bot, FakeSupport())
                await cog.store.initialize()
                cog._github_client = client
                try:
                    ctx = SimpleNamespace(
                        bot=bot, guild=guild, author=SimpleNamespace(id=1),
                        channel=private_ch, send=mock.AsyncMock(),
                    )
                    await cog.githubtickets_invite_channel(ctx, public_ch)
                    self.assertIn("hidden from `@everyone`", ctx.send.await_args.args[0])

                    await cog.githubtickets_invite_channel(ctx, private_ch)
                    await cog.githubtickets_invite_ping(ctx, ping_role)
                    self.assertIn("<@&77>", ctx.send.await_args.args[0])

                    await cog.store.save_profile(
                        guild_id=42, user_id=501, github_user_id=9002,
                        github_username="NewDev", automatic_pings=False, updated_at=now,
                    )
                    self.assertIsNone(
                        await cog._check_org_invite_eligibility(42, 500, 9001, "OrgDev")
                    )
                    self.assertEqual(
                        await cog._check_org_invite_eligibility(42, 501, 9002, "NewDev"),
                        "GTNewHorizons",
                    )
                    self.assertEqual(sent_messages, [])

                    outcome = await cog._send_org_invite_request(
                        42, 501, 9002, "NewDev", "GTNewHorizons"
                    )
                    self.assertIn("NewDev", outcome)
                    self.assertEqual(len(sent_messages), 1)
                    msg_text = str(sent_messages[0][0][0])
                    self.assertIn("<@&77>", msg_text)
                    self.assertIn("https://github.com/NewDev", msg_text)
                    self.assertEqual(sent_messages[0][1]["allowed_mentions"].roles, [ping_role])

                    self.assertIsNone(
                        await cog._check_org_invite_eligibility(42, 501, 9002, "NewDev")
                    )
                    self.assertIn(
                        "already requested",
                        await cog._send_org_invite_request(
                            42, 501, 9002, "NewDev", "GTNewHorizons"
                        ),
                    )
                    self.assertEqual(len(sent_messages), 1)
                finally:
                    await cog.cog_unload()

    async def test_device_flow_client_methods_and_client_id_caching(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            pem = _generate_test_pem()
            with isolated_githubtickets_modules(data_path) as mods:
                gh = mods.github_app
                now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
                app_calls = 0
                poll_responses = [
                    FakeHTTPResponse(200, {"error": "authorization_pending"}),
                    FakeHTTPResponse(200, {"error": "slow_down", "interval": 12}),
                    FakeHTTPResponse(200, {"access_token": "ghu_secret_token"}),
                ]

                def handler(method, url, headers, body):
                    nonlocal app_calls
                    if url == "https://api.github.com/app":
                        app_calls += 1
                        assert headers["Authorization"].startswith("Bearer ")
                        return FakeHTTPResponse(200, {"client_id": "Iv23liCached"})
                    if url == "https://oauth.example/login/device/code":
                        assert body == {"client_id": "Iv23liCached"}
                        assert headers["Accept"] == "application/json"
                        return FakeHTTPResponse(
                            200,
                            {
                                "device_code": "dev_code_123",
                                "user_code": "ABCD-EFGH",
                                "verification_uri": "https://github.com/login/device",
                                "expires_in": 900,
                                "interval": 5,
                            },
                        )
                    if url == "https://oauth.example/login/oauth/access_token":
                        assert body == {
                            "client_id": "Iv23liCached",
                            "device_code": "dev_code_123",
                            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                        }
                        return poll_responses.pop(0)
                    if url == "https://api.github.com/user":
                        assert headers["Authorization"] == "Bearer ghu_secret_token"
                        return FakeHTTPResponse(200, {"id": 9001, "login": "octocat"})
                    raise AssertionError(f"Unexpected request: {method} {url}")

                creds = gh.GitHubAppCredentials(
                    organization="GTNewHorizons",
                    app_id=123,
                    installation_id=456,
                    private_key=pem,
                )
                client = gh.GitHubAppClient(
                    creds,
                    session=FakeHTTPSession(handler),
                    clock=lambda: now,
                    oauth_base="https://oauth.example",
                )

                self.assertEqual(await client.get_client_id(), "Iv23liCached")
                self.assertEqual(await client.get_client_id(), "Iv23liCached")
                self.assertEqual(app_calls, 1)

                session = await client.start_device_flow()
                self.assertEqual(session.user_code, "ABCD-EFGH")
                self.assertEqual(session.expires_at, now + timedelta(seconds=900))
                self.assertNotIn("dev_code_123", repr(session))

                r1 = await client.poll_device_flow_token("dev_code_123", current_interval=5)
                self.assertEqual((r1.status, r1.interval_seconds), ("pending", 5))
                r2 = await client.poll_device_flow_token("dev_code_123", current_interval=5)
                self.assertEqual((r2.status, r2.interval_seconds), ("pending", 12))
                r3 = await client.poll_device_flow_token("dev_code_123", current_interval=12)
                self.assertEqual((r3.status, r3.access_token), ("authorized", "ghu_secret_token"))
                self.assertNotIn("ghu_secret_token", repr(r3))

                user = await client.get_authenticated_user(r3.access_token or "")
                self.assertEqual((user.user_id, user.login), (9001, "octocat"))

    async def test_device_flow_poll_error_statuses_and_explicit_client_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            pem = _generate_test_pem()
            with isolated_githubtickets_modules(data_path) as mods:
                gh = mods.github_app
                now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
                responses = [
                    FakeHTTPResponse(200, {"error": "expired_token"}),
                    FakeHTTPResponse(200, {"error": "access_denied"}),
                    FakeHTTPResponse(200, {"error": "unknown_error"}),
                    FakeHTTPResponse(400, None),
                ]
                creds = gh.GitHubAppCredentials(
                    organization="GTNewHorizons",
                    app_id=123,
                    installation_id=456,
                    private_key=pem,
                    client_id="Iv23liExplicit",
                )
                client = gh.GitHubAppClient(
                    creds,
                    session=FakeHTTPSession(lambda *_a: responses.pop(0)),
                    clock=lambda: now,
                    oauth_base="https://oauth.example",
                )
                self.assertEqual(await client.get_client_id(), "Iv23liExplicit")
                for expected in ("expired", "denied", "error", "error"):
                    self.assertEqual(
                        (await client.poll_device_flow_token("dev_code_123")).status,
                        expected,
                    )

                transient_responses = [
                    FakeHTTPResponse(429, None, {"Retry-After": "15"}),
                    FakeHTTPResponse(503, None),
                ]
                transient_client = gh.GitHubAppClient(
                    creds,
                    session=FakeHTTPSession(lambda *_a: transient_responses.pop(0)),
                    clock=lambda: now,
                    oauth_base="https://oauth.example",
                )
                with self.assertRaises(gh.GitHubRequestError) as ctx_429:
                    await transient_client.poll_device_flow_token("dev_code_123")
                self.assertTrue(ctx_429.exception.retryable)
                self.assertTrue(ctx_429.exception.rate_limited)
                self.assertEqual(ctx_429.exception.status, 429)
                self.assertEqual(ctx_429.exception.retry_at, now + timedelta(seconds=15))

                with self.assertRaises(gh.GitHubRequestError) as ctx_503:
                    await transient_client.poll_device_flow_token("dev_code_123")
                self.assertTrue(ctx_503.exception.retryable)
                self.assertFalse(ctx_503.exception.rate_limited)
                self.assertEqual(ctx_503.exception.status, 503)

    async def test_profile_clear_member_remove_and_redact_cancel_device_flows(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            with isolated_githubtickets_modules(data_path) as mods:
                bot = SimpleNamespace(guilds=(), get_guild=lambda _gid: None)
                cog = mods.githubtickets.GitHubTickets(bot, FakeSupport())
                await cog.store.initialize()
                try:
                    cog._device_flows.cancel = mock.AsyncMock()
                    cog._device_flows.cancel_user = mock.AsyncMock()

                    ctx = SimpleNamespace(
                        bot=bot,
                        guild=SimpleNamespace(id=42),
                        author=SimpleNamespace(id=1),
                        channel=SimpleNamespace(id=2),
                        send=mock.AsyncMock(),
                    )
                    await cog.githubtickets_profile_clear(ctx, "123")
                    cog._device_flows.cancel.assert_awaited_once_with(42, 123)

                    cog._device_flows.cancel.reset_mock()
                    member = SimpleNamespace(id=456, guild=SimpleNamespace(id=42))
                    await cog.on_member_remove(member)
                    cog._device_flows.cancel.assert_awaited_once_with(42, 456)

                    await cog.red_delete_data_for_user(requester="user", user_id=789)
                    cog._device_flows.cancel_user.assert_awaited_once_with(789)
                finally:
                    await cog.cog_unload()

    @staticmethod
    async def _async_value(value):
        return value


if __name__ == "__main__":
    unittest.main()
