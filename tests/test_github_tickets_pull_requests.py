import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from tests.githubtickets_loader import isolated_githubtickets_modules


class PullRequestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        loader = isolated_githubtickets_modules(Path(temp.name))
        self.api = loader.__enter__().pull_requests
        self.addCleanup(loader.__exit__, None, None, None)

    def test_only_links_to_gtnh_pull_requests_are_accepted(self):
        api = self.api
        url = "https://github.com/GTNewHorizons/Test/pull/42"
        for link in (
            url.replace("github.com", "github.com.example"),
            url.replace("GTNewHorizons", "GTNewHorizons-contrib"),
            url.replace("Test", ".."), url.replace("Test", "other/Test"),
            url.replace("pull", "issues"), url + "extra", url + "/../../other",
        ):
            self.assertIsNone(api.PullRequest.parse(link))
        pull = api.PullRequest.parse(url.replace("GTNewHorizons", "gtnewhorizons") + "/files#diff")
        self.assertEqual(pull.link, url)

    async def test_github_checks_base_repo_and_number_and_reserves_interactive_quota(self):
        api = self.api
        pulls = api.PullRequests()
        pull = api.PullRequest("Test", 42)
        with mock.patch.object(api.aiohttp, "ClientSession") as factory:
            get = mock.MagicMock()
            factory.return_value.__aenter__.return_value.get = get
            response = get.return_value.__aenter__.return_value
            response.status = 200
            response.headers = {}
            response.json = mock.AsyncMock()
            for name, number, state, expected in (
                ("GTNewHorizons/Test", 42, "open", api.PullState.OPEN),
                ("Other/Test", 42, "closed", api.PullState.UNAVAILABLE),
                ("GTNewHorizons/Other", 42, "closed", api.PullState.UNAVAILABLE),
                ("GTNewHorizons/Test", 41, "closed", api.PullState.UNAVAILABLE),
                ("GTNewHorizons/Test", 42, "closed", api.PullState.CLOSED),
            ):
                response.json.return_value = {
                    "base": {"repo": {"full_name": name}}, "head": {"repo": {"full_name": "Fork/Test"}},
                    "number": number, "state": state, "draft": True,
                }
                self.assertIs(await pulls.check(pull), expected)
            get.assert_called_with("https://api.github.com/repos/GTNewHorizons/Test/pulls/42", allow_redirects=False)
            response.json.side_effect = TimeoutError()
            self.assertIs(await pulls.check(pull), api.PullState.UNAVAILABLE)
            for status, expected in ((301, api.PullState.UNAVAILABLE), (500, api.PullState.UNAVAILABLE),
                                     (404, api.PullState.NOT_FOUND)):
                response.status = status
                self.assertIs(await pulls.check(pull), expected)
            response.headers = {"X-RateLimit-Remaining": "10"}
            self.assertIs(await pulls.check(pull), api.PullState.NOT_FOUND)
            get.reset_mock()
            self.assertIs(await pulls.check(pull, background=True), api.PullState.RATE_LIMITED)
            get.assert_not_called()
            response.status = 429
            response.headers = {"Retry-After": "30"}
            self.assertIs(await pulls.check(pull), api.PullState.RATE_LIMITED)
            self.assertIs(await pulls.check(pull), api.PullState.RATE_LIMITED)
            get.assert_called_once()
