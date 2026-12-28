from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Generic, Literal, TypeVar
from urllib.parse import quote, urlencode

import aiohttp
import jwt

_API_ROOT = "https://api.github.com"
_OAUTH_ROOT = "https://github.com"
_DEFAULT_VERIFICATION_URI = "https://github.com/login/device"
_DEVICE_CODE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
_DEVICE_FLOW_DEFAULT_EXPIRES_IN = 900
_DEVICE_FLOW_MIN_EXPIRES_IN = 60
_DEVICE_FLOW_MIN_INTERVAL = 5
_API_VERSION = "2022-11-28"
_ACCEPT = "application/vnd.github+json"
_USER_AGENT = "NHCogs-GitHubTickets"
_JWT_BACKDATE = timedelta(seconds=60)
_JWT_LIFETIME = timedelta(minutes=9)
_TOKEN_REFRESH_MARGIN = timedelta(minutes=1)
_HTTP_SUCCESS_MIN = 200
_HTTP_REDIRECT_MIN = 300
_HTTP_NOT_MODIFIED = 304
_HTTP_UNAUTHORIZED = 401
_HTTP_FORBIDDEN = 403
_HTTP_NOT_FOUND = 404
_HTTP_UNPROCESSABLE = 422
_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_SERVER_ERROR_MIN = 500
_TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=10)
_MAX_SEARCH_PAGES = 5
_MAX_TIMELINE_PAGES = 100
_PAGE_SIZE = 100
_SECONDARY_RATE_LIMIT_FLOOR_SECONDS = 60.0
_RATE_LIMIT_403_PHRASES = (
    "rate limit",
    "abuse",
    "wait a few minutes",
)

_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")
_PROFILE_URL_PATTERN = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/([^/?#\s]+)(?:/.*)?$",
    re.ASCII | re.IGNORECASE,
)
_PR_LINK_PATTERN = re.compile(
    r"https://github\.com/([a-z0-9_.-]+)/([a-z0-9_.-]+)/pull/([1-9][0-9]{0,17})"
    r"(?:/(?:files|changes|checks|commits(?:/[a-f0-9]+)?))?/?(?:[?#]\S*)?",
    re.ASCII | re.IGNORECASE,
)

T = TypeVar("T")


def normalize_github_username(raw: str) -> str | None:
    """Extract and validate a GitHub login from a username, @handle, or profile URL."""
    text = raw.strip()
    if not text:
        return None
    url_match = _PROFILE_URL_PATTERN.fullmatch(text)
    if url_match is not None:
        text = url_match.group(1)
    if text.startswith("@"):
        text = text[1:]
    if not _USERNAME_PATTERN.fullmatch(text) or "--" in text:
        return None
    return text


def normalize_github_search_query(raw: str) -> str:
    """Normalize a looser lookup query by trimming whitespace, @handle, or GitHub URL."""
    text = raw.strip()
    if not text:
        return ""
    url_match = _PROFILE_URL_PATTERN.fullmatch(text)
    if url_match is not None:
        text = url_match.group(1)
    if text.startswith("@"):
        text = text[1:]
    return text.strip()


@dataclass(frozen=True, slots=True)
class PullRequest:
    owner: str
    repo: str
    number: int

    @classmethod
    def parse(cls, url: str, *, organization: str = "GTNewHorizons") -> PullRequest | None:
        match = _PR_LINK_PATTERN.fullmatch(url.strip())
        if match is None:
            return None
        owner, repo, number_text = match.group(1), match.group(2), match.group(3)
        if owner in (".", "..") or repo in (".", ".."):
            return None
        if owner.casefold() != organization.casefold():
            return None
        return cls(owner=organization, repo=repo, number=int(number_text))

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def link(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}/pull/{self.number}"


@dataclass(frozen=True, slots=True)
class GitHubAppCredentials:
    organization: str
    app_id: int
    installation_id: int
    private_key: bytes = field(repr=False)
    client_id: str | None = None

    @property
    def jwt_issuer(self) -> str:
        return self.client_id or str(self.app_id)


@dataclass(frozen=True, slots=True)
class GitHubUser:
    user_id: int
    login: str
    is_bot: bool = False


@dataclass(frozen=True, slots=True)
class DeviceFlowSession:
    device_code: str = field(repr=False)
    user_code: str
    verification_uri: str
    expires_at: datetime
    interval_seconds: int


@dataclass(frozen=True, slots=True)
class DeviceFlowPollResult:
    status: Literal["pending", "authorized", "expired", "denied", "error"]
    access_token: str | None = field(default=None, repr=False)
    interval_seconds: int | None = None


@dataclass(frozen=True, slots=True)
class GitHubTeam:
    team_id: int
    slug: str
    name: str
    parent_team_id: int | None = None


@dataclass(frozen=True, slots=True)
class PullRequestSnapshot:
    repository_id: int
    pr_number: int
    github_pr_id: int
    repository_full_name: str
    title: str
    url: str
    state: str
    draft: bool
    merged: bool
    author: GitHubUser
    updated_at: datetime
    labels: tuple[str, ...]
    assignees: tuple[GitHubUser, ...]
    requested_teams: tuple[GitHubTeam, ...]
    etag: str | None = None
    is_public: bool = True
    head_sha: str | None = None
    requested_reviewers: tuple[GitHubUser, ...] = ()
    # None while GitHub is still checking
    mergeable: bool | None = None

    @property
    def is_open(self) -> bool:
        return self.state.casefold() == "open" and not self.merged

    def has_label(self, label: str) -> bool:
        target = label.casefold()
        return any(existing.casefold() == target for existing in self.labels)


@dataclass(frozen=True, slots=True)
class SearchPullRequestItem:
    repository_full_name: str
    pr_number: int
    url: str
    title: str
    draft: bool
    updated_at: datetime
    labels: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TimelineEvent:
    kind: Literal[
        "assigned",
        "unassigned",
        "reviewed",
        "review_requested",
        "review_request_removed",
        "review_dismissed",
        "head_ref_force_pushed",
        "committed",
    ]
    actor: GitHubUser | None
    occurred_at: datetime
    event_id: str
    review_state: str | None = None
    team: GitHubTeam | None = None
    review_id: str | None = None
    html_url: str | None = None
    parent_shas: tuple[str, ...] = ()
    lists_conflicts: bool = False
    requested_by_bot: bool = False
    assigned_by_other: bool = False


@dataclass(frozen=True, slots=True)
class ConditionalResult(Generic[T]):
    modified: bool
    value: T | None
    etag: str | None = None
    last_page: int = 1
    not_found: bool = False
    truncated: bool = False


class GitHubRequestError(RuntimeError):
    def __init__(
        self,
        operation: str,
        status: int | None = None,
        *,
        retryable: bool = False,
        rate_limited: bool = False,
        retry_at: datetime | None = None,
    ) -> None:
        self.operation = operation
        self.status = status
        self.retryable = retryable
        self.rate_limited = rate_limited
        self.retry_at = retry_at
        suffix = "" if status is None else f" with status {status}"
        super().__init__(f"GitHub {operation} failed{suffix}")


class GitHubAssigneeUnavailable(RuntimeError):
    def __init__(self, login: str) -> None:
        self.login = login
        super().__init__(f"GitHub did not assign {login}")


class ParentTeamNotFoundError(LookupError):
    def __init__(self, parent_slug: str) -> None:
        self.parent_slug = parent_slug
        super().__init__(f"Parent GitHub team {parent_slug!r} was not found")


def select_leaf_child_teams(
    teams: Sequence[GitHubTeam],
    parent_slug: str,
    *,
    raise_if_missing: bool = False,
) -> tuple[GitHubTeam, ...]:
    """Return leaf descendant teams strictly underneath parent_slug."""
    target = parent_slug.strip().casefold()
    if not target:
        if raise_if_missing:
            raise ParentTeamNotFoundError(parent_slug)
        return ()
    parent = next(
        (
            team
            for team in teams
            if team.slug.casefold() == target or team.name.casefold() == target
        ),
        None,
    )
    if parent is None:
        if raise_if_missing:
            raise ParentTeamNotFoundError(parent_slug)
        return ()

    children_by_parent: dict[int, list[GitHubTeam]] = {}
    for team in teams:
        if team.parent_team_id is not None:
            children_by_parent.setdefault(team.parent_team_id, []).append(team)

    visited: set[int] = {parent.team_id}
    stack: list[GitHubTeam] = list(children_by_parent.get(parent.team_id, ()))
    leaves: list[GitHubTeam] = []
    while stack:
        current = stack.pop()
        if current.team_id in visited:
            continue
        visited.add(current.team_id)
        children = children_by_parent.get(current.team_id)
        if children:
            stack.extend(children)
        else:
            leaves.append(current)
    leaves.sort(key=lambda team: (team.name.casefold(), team.team_id))
    return tuple(leaves)


class GitHubAppClient:
    def __init__(
        self,
        credentials: GitHubAppCredentials,
        session: Any | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        oauth_base: str = _OAUTH_ROOT,
    ) -> None:
        self._credentials = credentials
        self._session = session
        self._owns_session = session is None
        self._clock = clock or (lambda: datetime.now(tz=timezone.utc))
        self._api_base = _API_ROOT
        self._oauth_base = oauth_base.rstrip("/")
        self._cached_client_id: str | None = None
        self._token: str | None = None
        self._token_expires_at: datetime | None = None
        self._token_permissions: dict[str, str] = {}
        self._token_lock = asyncio.Lock()
        self._core_retry_at: datetime | None = None
        self._search_retry_at: datetime | None = None

    @property
    def organization(self) -> str:
        return self._credentials.organization

    @property
    def core_retry_at(self) -> datetime | None:
        return self._core_retry_at

    @property
    def search_retry_at(self) -> datetime | None:
        return self._search_retry_at

    async def close(self) -> None:
        if self._owns_session and self._session is not None:
            session = self._session
            self._session = None
            await session.close()

    async def get_client_id(self) -> str:
        if self._credentials.client_id:
            return self._credentials.client_id
        if self._cached_client_id:
            return self._cached_client_id
        status, headers, payload = await self._send(
            "GET",
            "/app",
            headers=_headers(self._app_jwt()),
            operation="read app metadata",
            read_json=True,
        )
        if not _HTTP_SUCCESS_MIN <= status < _HTTP_REDIRECT_MIN:
            raise _response_error(
                "read app metadata",
                status,
                headers,
                self._clock(),
                error_payload=payload,
            )
        raw_client_id = _mapping(payload).get("client_id")
        if not isinstance(raw_client_id, str) or not raw_client_id.strip():
            raise GitHubRequestError("read app metadata")
        client_id = raw_client_id.strip()
        self._cached_client_id = client_id
        return client_id

    async def start_device_flow(self) -> DeviceFlowSession:
        client_id = await self.get_client_id()
        status, _headers, payload = await self._send(
            "POST",
            "/login/device/code",
            headers={"Accept": "application/json", "User-Agent": _USER_AGENT},
            operation="start device flow",
            read_json=True,
            json={"client_id": client_id},
            base_url=self._oauth_base,
        )
        if not _HTTP_SUCCESS_MIN <= status < _HTTP_REDIRECT_MIN:
            raise GitHubRequestError("start device flow", status=status)
        body = _mapping(payload)
        if body.get("error"):
            raise GitHubRequestError("start device flow", status=status)
        device_code = body.get("device_code")
        user_code = body.get("user_code")
        if (
            not isinstance(device_code, str)
            or not device_code.strip()
            or not isinstance(user_code, str)
            or not user_code.strip()
        ):
            raise GitHubRequestError("start device flow", status=status)
        raw_uri = body.get("verification_uri")
        verification_uri = (
            raw_uri.strip()
            if isinstance(raw_uri, str) and raw_uri.strip()
            else _DEFAULT_VERIFICATION_URI
        )
        raw_expires_in = body.get("expires_in")
        expires_in = (
            max(_DEVICE_FLOW_MIN_EXPIRES_IN, raw_expires_in)
            if isinstance(raw_expires_in, int) and not isinstance(raw_expires_in, bool)
            else _DEVICE_FLOW_DEFAULT_EXPIRES_IN
        )
        raw_interval = body.get("interval")
        interval_seconds = (
            max(_DEVICE_FLOW_MIN_INTERVAL, raw_interval)
            if isinstance(raw_interval, int) and not isinstance(raw_interval, bool)
            else _DEVICE_FLOW_MIN_INTERVAL
        )
        return DeviceFlowSession(
            device_code=device_code.strip(),
            user_code=user_code.strip(),
            verification_uri=verification_uri,
            expires_at=self._clock() + timedelta(seconds=expires_in),
            interval_seconds=interval_seconds,
        )

    async def poll_device_flow_token(
        self,
        device_code: str,
        *,
        current_interval: int = _DEVICE_FLOW_MIN_INTERVAL,
    ) -> DeviceFlowPollResult:
        client_id = await self.get_client_id()
        status, headers, payload = await self._send(
            "POST",
            "/login/oauth/access_token",
            headers={"Accept": "application/json", "User-Agent": _USER_AGENT},
            operation="poll device flow token",
            read_json=True,
            json={
                "client_id": client_id,
                "device_code": device_code,
                "grant_type": _DEVICE_CODE_GRANT_TYPE,
            },
            base_url=self._oauth_base,
        )
        if status == _HTTP_TOO_MANY_REQUESTS or status >= _HTTP_SERVER_ERROR_MIN:
            raise _response_error(
                "poll device flow token",
                status,
                headers,
                self._clock(),
                error_payload=payload,
            )
        if not _HTTP_SUCCESS_MIN <= status < _HTTP_REDIRECT_MIN or not isinstance(
            payload, Mapping
        ):
            return DeviceFlowPollResult("error")
        return _decode_device_flow_poll_result(payload, current_interval)

    async def get_authenticated_user(self, user_access_token: str) -> GitHubUser:
        status, headers, payload = await self._send(
            "GET",
            "/user",
            headers=_headers(user_access_token),
            operation="read authenticated user",
            read_json=True,
        )
        if not _HTTP_SUCCESS_MIN <= status < _HTTP_REDIRECT_MIN:
            raise _response_error(
                "read authenticated user",
                status,
                headers,
                self._clock(),
                error_payload=payload,
            )
        return _decode_user(payload)

    async def get_user(self, login: str) -> GitHubUser | None:
        """Look up a personal account, treating organizations and bots as missing."""
        normalized = normalize_github_username(login)
        if normalized is None:
            return None
        status, _headers, payload = await self._installation_request(
            "GET",
            f"/users/{quote(normalized, safe='')}",
            operation="read user",
            allow_statuses=frozenset({_HTTP_NOT_FOUND}),
        )
        if status == _HTTP_NOT_FOUND:
            return None
        if _mapping(payload).get("type") != "User":
            return None
        return _decode_user(payload)

    async def is_org_member(self, login: str) -> bool:
        normalized = normalize_github_username(login)
        if normalized is None:
            return False
        status, _headers, _payload = await self._installation_request(
            "GET",
            f"/orgs/{quote(self._credentials.organization, safe='')}/members/{quote(normalized, safe='')}",
            operation="check organization membership",
            allow_statuses=frozenset({_HTTP_NOT_FOUND}),
            read_json=False,
        )
        return status != _HTTP_NOT_FOUND

    async def get_pull_request(
        self,
        owner: str,
        repository: str,
        number: int,
        *,
        etag: str | None = None,
    ) -> ConditionalResult[PullRequestSnapshot]:
        status, headers, payload = await self._installation_request(
            "GET",
            f"/repos/{quote(owner, safe='')}/{quote(repository, safe='')}/pulls/{number}",
            operation="read pull request",
            etag=etag,
            allow_statuses=frozenset({_HTTP_NOT_MODIFIED, _HTTP_NOT_FOUND}),
        )
        response_etag = headers.get("etag")
        if status == _HTTP_NOT_MODIFIED:
            return ConditionalResult(modified=False, value=None, etag=response_etag or etag)
        if status == _HTTP_NOT_FOUND:
            return ConditionalResult(modified=True, value=None, etag=None)
        return ConditionalResult(
            modified=True,
            value=_decode_pull_request_snapshot(payload, etag=response_etag),
            etag=response_etag,
        )

    async def search_labeled_pull_requests(
        self,
        label: str,
        *,
        etag: str | None = None,
    ) -> ConditionalResult[tuple[SearchPullRequestItem, ...]]:
        query = f'org:{self._credentials.organization} is:public is:pr is:open label:"{label}"'
        items: list[SearchPullRequestItem] = []
        first_etag: str | None = None
        for page in range(1, _MAX_SEARCH_PAGES + 1):
            params = urlencode(
                {
                    "q": query,
                    "sort": "updated",
                    "order": "desc",
                    "per_page": 100,
                    "page": page,
                }
            )
            status, headers, payload = await self._installation_request(
                "GET",
                f"/search/issues?{params}",
                operation="search pull requests",
                etag=etag if page == 1 else None,
                allow_statuses=frozenset({_HTTP_NOT_MODIFIED}) if page == 1 else frozenset(),
                search=True,
            )
            if page == 1:
                first_etag = headers.get("etag")
                if status == _HTTP_NOT_MODIFIED:
                    return ConditionalResult(
                        modified=False,
                        value=None,
                        etag=first_etag or etag,
                    )
            body = _mapping(payload)
            batch = _sequence(body.get("items"))
            for raw_item in batch:
                decoded = _decode_search_item(raw_item, self._credentials.organization)
                if decoded is not None:
                    items.append(decoded)
            if len(batch) < _PAGE_SIZE:
                break
        return ConditionalResult(modified=True, value=tuple(items), etag=first_etag)

    async def list_issue_timeline(
        self,
        owner: str,
        repository: str,
        number: int,
        *,
        etag: str | None = None,
        start_page: int = 1,
    ) -> ConditionalResult[tuple[TimelineEvent, ...]]:
        events: list[TimelineEvent] = []
        first_page = max(1, start_page)
        page = first_page
        last_page = first_page
        last_etag: str | None = etag
        truncated = False
        while page < first_page + _MAX_TIMELINE_PAGES:
            status, headers, payload = await self._installation_request(
                "GET",
                f"/repos/{quote(owner, safe='')}/{quote(repository, safe='')}/issues/{number}/timeline?per_page=100&page={page}",
                operation="read pull request timeline",
                etag=etag if page == first_page else None,
                allow_statuses=frozenset({_HTTP_NOT_MODIFIED, _HTTP_NOT_FOUND})
                if page == first_page
                else frozenset({_HTTP_NOT_FOUND}),
            )
            page_etag = headers.get("etag")
            if page == first_page and status == _HTTP_NOT_MODIFIED:
                return ConditionalResult(
                    modified=False,
                    value=None,
                    etag=page_etag or etag,
                    last_page=first_page,
                )
            if status == _HTTP_NOT_FOUND:
                return ConditionalResult(
                    modified=True,
                    value=(),
                    etag=None,
                    last_page=first_page,
                    not_found=True,
                )
            last_page = page
            last_etag = page_etag
            batch = _sequence(payload)
            for raw_event in batch:
                decoded = _decode_timeline_event(raw_event)
                if decoded is not None:
                    events.append(decoded)
            if len(batch) < _PAGE_SIZE:
                break
            page += 1
        else:
            truncated = True
        return ConditionalResult(
            modified=True,
            value=tuple(events),
            etag=last_etag,
            last_page=last_page,
            truncated=truncated,
        )

    async def list_org_teams(self) -> tuple[GitHubTeam, ...]:
        teams: list[GitHubTeam] = []
        page = 1
        while True:
            _status, _headers, payload = await self._installation_request(
                "GET",
                f"/orgs/{quote(self._credentials.organization, safe='')}/teams?per_page=100&page={page}",
                operation="list organization teams",
            )
            batch = _sequence(payload)
            for raw_team in batch:
                teams.append(_decode_team(raw_team))
            if len(batch) < _PAGE_SIZE:
                return tuple(teams)
            page += 1

    async def list_team_members(self, team_slug: str) -> tuple[GitHubUser, ...]:
        members: list[GitHubUser] = []
        page = 1
        while True:
            status, _headers, payload = await self._installation_request(
                "GET",
                f"/orgs/{quote(self._credentials.organization, safe='')}/teams/{quote(team_slug, safe='')}/members?per_page=100&page={page}",
                operation="list team members",
                allow_statuses=frozenset({_HTTP_NOT_FOUND}),
            )
            if status == _HTTP_NOT_FOUND:
                return ()
            batch = _sequence(payload)
            for raw_member in batch:
                members.append(_decode_user(raw_member))
            if len(batch) < _PAGE_SIZE:
                return tuple(members)
            page += 1

    async def add_label(
        self,
        owner: str,
        repository: str,
        number: int,
        label: str,
    ) -> datetime:
        """Add a label and return GitHub's own time of the change."""
        _status, headers, _payload = await self._installation_request(
            "POST",
            f"/repos/{quote(owner, safe='')}/{quote(repository, safe='')}/issues/{number}/labels",
            operation="add label",
            json={"labels": [label]},
        )
        return _response_time(headers)

    async def remove_label(
        self,
        owner: str,
        repository: str,
        number: int,
        label: str,
    ) -> datetime:
        """Remove a label and return GitHub's own time of the removal."""
        _status, headers, _payload = await self._installation_request(
            "DELETE",
            f"/repos/{quote(owner, safe='')}/{quote(repository, safe='')}/issues/{number}/labels/{quote(label, safe='')}",
            operation="remove label",
            allow_statuses=frozenset({_HTTP_NOT_FOUND}),
            read_json=False,
        )
        return _response_time(headers)

    async def request_team_reviewers(
        self,
        owner: str,
        repository: str,
        number: int,
        team_slugs: Sequence[str],
    ) -> None:
        slugs = tuple(dict.fromkeys(slug.strip() for slug in team_slugs if slug.strip()))
        if not slugs:
            return
        path = (
            f"/repos/{quote(owner, safe='')}/{quote(repository, safe='')}"
            f"/pulls/{number}/requested_reviewers"
        )
        try:
            await self._installation_request(
                "POST",
                path,
                operation="request team reviewers",
                json={"team_reviewers": list(slugs)},
            )
        except GitHubRequestError as error:
            if error.status != _HTTP_UNPROCESSABLE or len(slugs) <= 1:
                raise
            succeeded = False
            last_error: GitHubRequestError | None = None
            for slug in slugs:
                try:
                    await self._installation_request(
                        "POST",
                        path,
                        operation="request team reviewers",
                        json={"team_reviewers": [slug]},
                    )
                    succeeded = True
                except GitHubRequestError as single_error:
                    if single_error.status != _HTTP_UNPROCESSABLE:
                        raise
                    last_error = single_error
            if not succeeded and last_error is not None:
                raise last_error from None

    async def has_reviewed(
        self, owner: str, repository: str, number: int, login: str
    ) -> bool:
        """Check all submitted reviews, including comments and dismissed reviews."""
        path = f"/repos/{quote(owner, safe='')}/{quote(repository, safe='')}/pulls/{number}/reviews"
        page = 1
        while True:
            _, _, payload = await self._installation_request(
                "GET", f"{path}?per_page={_PAGE_SIZE}&page={page}", operation="read pull request reviews"
            )
            batch = _sequence(payload)
            for raw in batch:
                review = _mapping(raw)
                user = review.get("user")
                if (
                    review.get("submitted_at") and isinstance(user, Mapping)
                    and str(user.get("login", "")).casefold() == login.casefold()
                ):
                    return True
            if len(batch) < _PAGE_SIZE:
                return False
            page += 1

    async def set_review_request(
        self, owner: str, repository: str, number: int, login: str, *, requested: bool
    ) -> None:
        await self._installation_request(
            "POST" if requested else "DELETE",
            f"/repos/{quote(owner, safe='')}/{quote(repository, safe='')}/pulls/{number}/requested_reviewers",
            operation="request reviewer" if requested else "remove review request",
            json={"reviewers": [login]},
        )

    async def add_assignee(
        self,
        owner: str,
        repository: str,
        number: int,
        login: str,
    ) -> None:
        _status, _headers, payload = await self._installation_request(
            "POST",
            f"/repos/{quote(owner, safe='')}/{quote(repository, safe='')}/issues/{number}/assignees",
            operation="add assignee",
            json={"assignees": [login]},
        )
        assignees = _assignee_logins(_mapping(payload))
        if login.casefold() not in {candidate.casefold() for candidate in assignees}:
            raise GitHubAssigneeUnavailable(login)

    async def remove_assignee(
        self,
        owner: str,
        repository: str,
        number: int,
        login: str,
    ) -> datetime:
        """Remove an assignee and return GitHub's own time of the change."""
        _status, headers, payload = await self._installation_request(
            "DELETE",
            f"/repos/{quote(owner, safe='')}/{quote(repository, safe='')}/issues/{number}/assignees",
            operation="remove assignee",
            json={"assignees": [login]},
        )
        assignees = _assignee_logins(_mapping(payload))
        if login.casefold() in {candidate.casefold() for candidate in assignees}:
            raise GitHubRequestError("remove assignee")
        return _response_time(headers)

    def invalidate_installation_token(self) -> None:
        self._token = None
        self._token_expires_at = None
        self._token_permissions = {}

    async def verify_installation(self) -> None:
        await self._installation_token()
        perms = self._token_permissions
        if (
            perms.get("issues") != "write"
            or perms.get("pull_requests") != "write"
            or perms.get("members") not in ("read", "write")
        ):
            raise GitHubRequestError("verify installation", _HTTP_FORBIDDEN)
        await self._installation_request(
            "GET",
            f"/orgs/{quote(self._credentials.organization, safe='')}/teams?per_page=1",
            operation="verify installation",
        )

    async def _installation_request(
        self,
        method: str,
        path: str,
        *,
        operation: str,
        json: Mapping[str, object] | None = None,
        etag: str | None = None,
        allow_statuses: frozenset[int] = frozenset(),
        read_json: bool = True,
        search: bool = False,
    ) -> tuple[int, Mapping[str, str], object]:
        now = self._clock()
        retry_at = self._search_retry_at if search else self._core_retry_at
        if retry_at is not None and retry_at > now:
            raise GitHubRequestError(
                operation,
                _HTTP_TOO_MANY_REQUESTS,
                retryable=True,
                rate_limited=True,
                retry_at=retry_at,
            )

        for attempt in range(2):
            token = await self._installation_token()
            headers = _headers(token)
            if etag:
                headers["If-None-Match"] = etag
            status, response_headers, payload = await self._send(
                method,
                path,
                headers=headers,
                operation=operation,
                read_json=read_json,
                json=json,
            )
            self._record_rate_limit(response_headers, search=search)
            if status == _HTTP_UNAUTHORIZED and attempt == 0:
                self._invalidate_token(token)
                continue
            if status in allow_statuses or _HTTP_SUCCESS_MIN <= status < _HTTP_REDIRECT_MIN:
                return status, response_headers, payload
            error = _response_error(
                operation,
                status,
                response_headers,
                self._clock(),
                error_payload=payload,
            )
            if error.rate_limited and error.retry_at is not None:
                if search:
                    self._search_retry_at = error.retry_at
                else:
                    self._core_retry_at = error.retry_at
            raise error
        raise GitHubRequestError(operation)

    async def _installation_token(self) -> str:
        now = self._clock()
        if self._token_valid(now):
            return self._token or ""
        async with self._token_lock:
            now = self._clock()
            if self._token_valid(now):
                return self._token or ""
            path = f"/app/installations/{self._credentials.installation_id}/access_tokens"
            status, headers, raw_payload = await self._send(
                "POST",
                path,
                headers=_headers(self._app_jwt()),
                operation="installation token",
                read_json=True,
            )
            if not _HTTP_SUCCESS_MIN <= status < _HTTP_REDIRECT_MIN:
                raise _response_error(
                    "installation token",
                    status,
                    headers,
                    self._clock(),
                    error_payload=raw_payload,
                )
            payload = _mapping(raw_payload)
            self._token = str(payload["token"])
            self._token_expires_at = _parse_datetime(payload["expires_at"])
            raw_perms = payload.get("permissions")
            self._token_permissions = (
                {str(k).casefold(): str(v).casefold() for k, v in raw_perms.items()}
                if isinstance(raw_perms, Mapping)
                else {}
            )
            return self._token

    async def _send(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str],
        operation: str,
        read_json: bool,
        json: Mapping[str, object] | None = None,
        base_url: str | None = None,
    ) -> tuple[int, Mapping[str, str], object]:
        session = self._ensure_session()
        root = self._api_base if base_url is None else base_url
        try:
            async with session.request(
                method,
                f"{root}{path}",
                headers=headers,
                json=json,
                timeout=_REQUEST_TIMEOUT,
            ) as response:
                response_headers = {
                    str(name).casefold(): str(value) for name, value in response.headers.items()
                }
                status = int(response.status)
                if read_json and _HTTP_SUCCESS_MIN <= status < _HTTP_REDIRECT_MIN:
                    payload = await response.json(content_type=None)
                elif status == _HTTP_FORBIDDEN:
                    try:
                        payload = await response.json(content_type=None)
                    except Exception:
                        payload = None
                else:
                    payload = None
                return status, response_headers, payload
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            raise GitHubRequestError(operation, retryable=True) from None

    def _ensure_session(self) -> Any:
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT)
            self._owns_session = True
        return self._session

    def _record_rate_limit(self, headers: Mapping[str, str], *, search: bool) -> None:
        if headers.get("x-ratelimit-remaining") != "0":
            return
        retry_at = _retry_at(None, headers.get("x-ratelimit-reset"), self._clock())
        if retry_at is None:
            return
        if search:
            self._search_retry_at = retry_at
        else:
            self._core_retry_at = retry_at

    def _app_jwt(self) -> str:
        now = self._clock()
        return jwt.encode(
            {
                "iat": int((now - _JWT_BACKDATE).timestamp()),
                "exp": int((now + _JWT_LIFETIME).timestamp()),
                "iss": self._credentials.jwt_issuer,
            },
            self._credentials.private_key,
            algorithm="RS256",
        )

    def _token_valid(self, now: datetime) -> bool:
        return (
            self._token is not None
            and self._token_expires_at is not None
            and now < self._token_expires_at - _TOKEN_REFRESH_MARGIN
        )

    def _invalidate_token(self, rejected_token: str) -> None:
        if self._token == rejected_token:
            self._token = None
            self._token_expires_at = None


def _decode_device_flow_poll_result(
    payload: Mapping[str, object],
    current_interval: int,
) -> DeviceFlowPollResult:
    access_token = payload.get("access_token")
    if isinstance(access_token, str) and access_token.strip():
        return DeviceFlowPollResult("authorized", access_token=access_token)
    error = str(payload.get("error") or "")
    if error == "authorization_pending":
        return DeviceFlowPollResult("pending", interval_seconds=current_interval)
    if error == "slow_down":
        raw_interval = payload.get("interval")
        server_interval = (
            raw_interval
            if isinstance(raw_interval, int) and not isinstance(raw_interval, bool)
            else 0
        )
        return DeviceFlowPollResult(
            "pending", interval_seconds=max(current_interval + 5, server_interval)
        )
    terminal: dict[str, Literal["expired", "denied"]] = {
        "expired_token": "expired",
        "access_denied": "denied",
    }
    status = terminal.get(error)
    return DeviceFlowPollResult(status) if status is not None else DeviceFlowPollResult("error")


def _headers(token: str) -> dict[str, str]:
    return {
        "Accept": _ACCEPT,
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": _API_VERSION,
        "User-Agent": _USER_AGENT,
    }


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise GitHubRequestError("decode response")
    return value


def _sequence(value: object) -> tuple[object, ...]:
    if not isinstance(value, list):
        raise GitHubRequestError("decode response")
    return tuple(value)


def _integer(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise GitHubRequestError("decode response")
    return value


def _response_time(headers: Mapping[str, str]) -> datetime:
    return parsedate_to_datetime(headers["date"]).astimezone(timezone.utc)


def _parse_datetime(value: object) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _is_bot_user(data: Mapping[str, object], login: str) -> bool:
    return (
        str(data.get("type") or "").casefold() == "bot"
        or login.casefold().endswith("[bot]")
    )


def _decode_user(raw: object) -> GitHubUser:
    data = _mapping(raw)
    login = str(data["login"])
    return GitHubUser(
        user_id=_integer(data["id"]),
        login=login,
        is_bot=_is_bot_user(data, login),
    )


def _decode_team(raw: object) -> GitHubTeam:
    data = _mapping(raw)
    raw_parent = data.get("parent")
    parent_team_id = (
        _integer(_mapping(raw_parent)["id"])
        if isinstance(raw_parent, Mapping) and raw_parent.get("id") is not None
        else None
    )
    return GitHubTeam(
        team_id=_integer(data["id"]),
        slug=str(data["slug"]),
        name=str(data["name"]),
        parent_team_id=parent_team_id,
    )


def _decode_pull_request_snapshot(
    raw: object,
    *,
    etag: str | None = None,
) -> PullRequestSnapshot:
    payload = _mapping(raw)
    repository = _mapping(_mapping(payload["base"])["repo"])
    raw_teams = payload.get("requested_teams")
    requested_teams = (
        tuple(_decode_team(team) for team in _sequence(raw_teams))
        if isinstance(raw_teams, list)
        else ()
    )
    raw_mergeable = payload.get("mergeable")
    raw_reviewers = payload.get("requested_reviewers")
    requested_reviewers = (
        tuple(_decode_user(reviewer) for reviewer in _sequence(raw_reviewers))
        if isinstance(raw_reviewers, list)
        else ()
    )
    raw_assignees = payload.get("assignees")
    assignees = (
        tuple(_decode_user(assignee) for assignee in _sequence(raw_assignees))
        if isinstance(raw_assignees, list)
        else ()
    )
    raw_labels = payload.get("labels")
    labels = (
        tuple(str(_mapping(label)["name"]) for label in _sequence(raw_labels))
        if isinstance(raw_labels, list)
        else ()
    )
    head = payload.get("head")
    head_sha = (
        (str(head["sha"]).strip() or None)
        if isinstance(head, Mapping) and head.get("sha")
        else None
    )
    return PullRequestSnapshot(
        repository_id=_integer(repository["id"]),
        pr_number=_integer(payload["number"]),
        github_pr_id=_integer(payload["id"]),
        repository_full_name=str(repository["full_name"]),
        title=str(payload["title"]),
        url=str(payload["html_url"]),
        state=str(payload["state"]),
        draft=bool(payload.get("draft", False)),
        merged=bool(payload.get("merged", False)),
        author=_decode_user(payload["user"]),
        updated_at=_parse_datetime(payload["updated_at"]),
        labels=labels,
        assignees=assignees,
        requested_teams=requested_teams,
        etag=etag,
        is_public=not bool(repository.get("private", False)),
        head_sha=head_sha,
        requested_reviewers=requested_reviewers,
        mergeable=raw_mergeable if isinstance(raw_mergeable, bool) else None,
    )


def _decode_search_item(raw: object, organization: str) -> SearchPullRequestItem | None:
    if not isinstance(raw, Mapping):
        return None
    html_url = str(raw.get("html_url") or "")
    parsed = PullRequest.parse(html_url, organization=organization)
    if parsed is None:
        return None
    raw_labels = raw.get("labels")
    labels = (
        tuple(
            str(label["name"])
            for label in raw_labels
            if isinstance(label, Mapping) and label.get("name") is not None
        )
        if isinstance(raw_labels, list)
        else ()
    )
    updated_at_raw = raw.get("updated_at")
    if updated_at_raw is None:
        return None
    return SearchPullRequestItem(
        repository_full_name=parsed.full_name,
        pr_number=parsed.number,
        url=parsed.link,
        title=str(raw.get("title") or ""),
        draft=bool(raw.get("draft", False)),
        updated_at=_parse_datetime(updated_at_raw),
        labels=labels,
    )


def _decode_assignment_timeline_event(
    raw: Mapping[str, object],
    kind: Literal["assigned", "unassigned"],
) -> TimelineEvent | None:
    assignee = raw.get("assignee")
    created_at = raw.get("created_at")
    if (
        not isinstance(assignee, Mapping)
        or created_at is None
        or assignee.get("id") is None
        or assignee.get("login") is None
    ):
        return None
    actor = _decode_user(assignee)
    performer = raw.get("actor")
    occurred_at = _parse_datetime(created_at)
    raw_id = raw.get("id") or raw.get("node_id")
    event_id = (
        str(raw_id)
        if raw_id is not None
        else f"{kind}:{actor.user_id}:{occurred_at.isoformat()}"
    )
    return TimelineEvent(
        kind=kind,
        actor=actor,
        assigned_by_other=(
            kind == "assigned"
            and isinstance(performer, Mapping)
            and performer.get("id") != actor.user_id
            and not _is_bot_user(performer, str(performer.get("login", "")))
        ),
        occurred_at=occurred_at,
        event_id=event_id,
    )


def _decode_review_timeline_event(raw: Mapping[str, object]) -> TimelineEvent | None:
    user = raw.get("user")
    submitted_at = raw.get("submitted_at") or raw.get("created_at")
    state = raw.get("state")
    if (
        not isinstance(user, Mapping)
        or submitted_at is None
        or not isinstance(state, str)
        or user.get("id") is None
        or user.get("login") is None
    ):
        return None
    actor = _decode_user(user)
    occurred_at = _parse_datetime(submitted_at)
    raw_id = raw.get("id") or raw.get("node_id")
    event_id = (
        str(raw_id)
        if raw_id is not None
        else f"reviewed:{actor.user_id}:{occurred_at.isoformat()}"
    )
    raw_html_url = raw.get("html_url")
    html_url = raw_html_url if isinstance(raw_html_url, str) and raw_html_url else None
    return TimelineEvent(
        kind="reviewed",
        actor=actor,
        occurred_at=occurred_at,
        event_id=event_id,
        review_state=state.casefold(),
        html_url=html_url,
    )


def _decode_review_dismissed_timeline_event(
    raw: Mapping[str, object],
) -> TimelineEvent | None:
    created_at = raw.get("created_at")
    dismissed_review = raw.get("dismissed_review")
    if (
        created_at is None
        or not isinstance(dismissed_review, Mapping)
        or dismissed_review.get("review_id") is None
    ):
        return None
    review_id = str(dismissed_review["review_id"])
    raw_id = raw.get("id") or raw.get("node_id")
    return TimelineEvent(
        kind="review_dismissed",
        actor=None,
        occurred_at=_parse_datetime(created_at),
        event_id=str(raw_id) if raw_id is not None else f"review_dismissed:{review_id}",
        review_id=review_id,
    )


def _decode_commit_timeline_event(raw: Mapping[str, object]) -> TimelineEvent | None:
    sha = raw.get("sha")
    committer = raw.get("committer")
    parents = raw.get("parents")
    if (
        not isinstance(sha, str)
        or not isinstance(committer, Mapping)
        or committer.get("date") is None
        or not isinstance(parents, list)
    ):
        return None
    message = raw.get("message")
    return TimelineEvent(
        kind="committed",
        actor=None,
        occurred_at=_parse_datetime(committer["date"]),
        event_id=sha,
        parent_shas=tuple(
            str(parent["sha"])
            for parent in parents
            if isinstance(parent, Mapping) and parent.get("sha") is not None
        ),
        # Git can append this section to the message of a merge that had conflicts
        lists_conflicts=isinstance(message, str)
        and "# Conflicts:" in message.splitlines(),
    )


def _decode_force_push_timeline_event(
    raw: Mapping[str, object],
) -> TimelineEvent | None:
    created_at = raw.get("created_at")
    if created_at is None:
        return None
    raw_actor = raw.get("actor")
    actor = (
        _decode_user(raw_actor)
        if isinstance(raw_actor, Mapping)
        and raw_actor.get("id") is not None
        and raw_actor.get("login") is not None
        else None
    )
    occurred_at = _parse_datetime(created_at)
    raw_id = raw.get("id") or raw.get("node_id")
    actor_token = str(actor.user_id) if actor is not None else "unknown"
    event_id = (
        str(raw_id)
        if raw_id is not None
        else f"head_ref_force_pushed:{actor_token}:{occurred_at.isoformat()}"
    )
    return TimelineEvent(
        kind="head_ref_force_pushed",
        actor=actor,
        occurred_at=occurred_at,
        event_id=event_id,
    )


def _decode_review_request_timeline_event(
    raw: Mapping[str, object],
    kind: Literal["review_requested", "review_request_removed"],
) -> TimelineEvent | None:
    created_at = raw.get("created_at")
    if created_at is None:
        return None
    occurred_at = _parse_datetime(created_at)
    raw_id = raw.get("id") or raw.get("node_id")
    requested_team = raw.get("requested_team")
    if (
        isinstance(requested_team, Mapping)
        and requested_team.get("id") is not None
        and requested_team.get("slug") is not None
    ):
        team = _decode_team(requested_team)
        event_id = (
            str(raw_id)
            if raw_id is not None
            else f"{kind}:{team.team_id}:{occurred_at.isoformat()}"
        )
        return TimelineEvent(
            kind=kind,
            actor=None,
            occurred_at=occurred_at,
            event_id=event_id,
            team=team,
        )
    requested_reviewer = raw.get("requested_reviewer")
    if (
        isinstance(requested_reviewer, Mapping)
        and requested_reviewer.get("id") is not None
        and requested_reviewer.get("login") is not None
    ):
        reviewer = _decode_user(requested_reviewer)
        requester = raw.get("actor")
        event_id = (
            str(raw_id)
            if raw_id is not None
            else f"{kind}:user:{reviewer.user_id}:{occurred_at.isoformat()}"
        )
        return TimelineEvent(
            kind=kind,
            actor=reviewer,
            requested_by_bot=(
                isinstance(requester, Mapping)
                and _is_bot_user(requester, str(requester.get("login", "")))
            ),
            occurred_at=occurred_at,
            event_id=event_id,
            team=None,
        )
    return None


def _decode_timeline_event(raw: object) -> TimelineEvent | None:
    if not isinstance(raw, Mapping):
        return None
    event = raw.get("event")
    if event in ("assigned", "unassigned"):
        return _decode_assignment_timeline_event(raw, event)
    if event in ("review_requested", "review_request_removed"):
        return _decode_review_request_timeline_event(raw, event)
    decoder = {
        "reviewed": _decode_review_timeline_event,
        "review_dismissed": _decode_review_dismissed_timeline_event,
        "committed": _decode_commit_timeline_event,
        "head_ref_force_pushed": _decode_force_push_timeline_event,
    }.get(str(event))
    return decoder(raw) if decoder is not None else None


def _assignee_logins(payload: Mapping[str, object]) -> tuple[str, ...]:
    return tuple(
        str(_mapping(assignee)["login"]) for assignee in _sequence(payload["assignees"])
    )


def _error_message(error_payload: object) -> str:
    if isinstance(error_payload, Mapping):
        raw_message = error_payload.get("message")
        if isinstance(raw_message, str):
            return raw_message.casefold()
    return ""


def _response_error(
    operation: str,
    status: int,
    headers: Mapping[str, str],
    now: datetime,
    *,
    error_payload: object = None,
) -> GitHubRequestError:
    retry_after = headers.get("retry-after")
    rate_limit_reset = headers.get("x-ratelimit-reset")
    explicit_rate_limit = status == _HTTP_TOO_MANY_REQUESTS or (
        status == _HTTP_FORBIDDEN
        and (retry_after is not None or headers.get("x-ratelimit-remaining") == "0")
    )
    message = _error_message(error_payload)
    secondary_rate_limit = status == _HTTP_FORBIDDEN and any(
        phrase in message for phrase in _RATE_LIMIT_403_PHRASES
    )
    rate_limited = explicit_rate_limit or secondary_rate_limit
    retry_at = _retry_at(retry_after, rate_limit_reset, now) if rate_limited else None
    if secondary_rate_limit:
        floor = now + timedelta(seconds=_SECONDARY_RATE_LIMIT_FLOOR_SECONDS)
        if retry_at is None or retry_at < floor:
            retry_at = floor
    return GitHubRequestError(
        operation,
        status,
        retryable=(
            rate_limited
            or status in _TRANSIENT_STATUSES
            or status >= _HTTP_SERVER_ERROR_MIN
        ),
        rate_limited=rate_limited,
        retry_at=retry_at,
    )


def _retry_at(retry_after: object, rate_limit_reset: object, now: datetime) -> datetime | None:
    if retry_after is not None:
        text = str(retry_after).strip()
        try:
            return now + timedelta(seconds=max(0.0, float(text)))
        except ValueError:
            try:
                return max(now + timedelta(seconds=1), parsedate_to_datetime(text).astimezone(timezone.utc))
            except (ValueError, OverflowError, OSError):
                pass
    if rate_limit_reset is not None:
        try:
            return datetime.fromtimestamp(float(str(rate_limit_reset)), tz=timezone.utc)
        except ValueError:
            pass
    return None
