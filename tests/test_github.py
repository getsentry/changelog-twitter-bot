import json
from unittest import mock
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Self, override

import pytest
import requests
from requests.adapters import BaseAdapter
from werkzeug.wrappers import Request

import main

REPO_API = f"{main.GITHUB_API_URL}/repos/{main.CHANGELOG_REPO}"
WINDOW_START = datetime(2026, 12, 14, 9, 55, tzinfo=timezone.utc)
WINDOW_END = WINDOW_START + main.WINDOW


class FakeTransport(BaseAdapter):
    """Answers requests from registered routes instead of the network."""

    def __init__(self) -> None:
        super().__init__()
        self.routes: dict[str, tuple[int, bytes]] = {}
        self.requested: list[str] = []

    def add_json(self, url: str, body: object, status: int = 200) -> None:
        self.routes[url] = (status, json.dumps(body).encode())

    def add_text(self, url: str, text: str) -> None:
        self.routes[url] = (200, text.encode())

    @override
    def send(self, request: requests.PreparedRequest, *args: object, **kwargs: object) -> requests.Response:
        self.requested.append(request.url or "")
        status, body = self.routes.get((request.url or "").split("?", 1)[0], (404, b"Not Found"))
        response = requests.Response()
        response.status_code = status
        response.reason = "OK" if status < 400 else "Error"
        response.url = request.url or ""
        response.request = request
        response._content = body
        return response

    @override
    def close(self) -> None:
        pass


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeTransport:
    transport = FakeTransport()
    build = main.build_github_session

    def build_with_transport() -> requests.Session:
        session = build()
        session.mount("https://", transport)
        return session

    monkeypatch.setattr(main, "build_github_session", build_with_transport)
    return transport


def add_deploys(
    transport: FakeTransport,
    deploys: list[tuple[int, str, list[dict[str, str]]]],
    creators: dict[int, str] | None = None,
) -> None:
    """Register production deployments, newest first, with their statuses.
    Vercel creates each one unless `creators` names someone else."""
    creators = creators or {}
    transport.add_json(
        f"{REPO_API}/deployments",
        [
            {"id": id_, "sha": sha, "creator": {"login": creators.get(id_, main.TRUSTED_DEPLOYER)}}
            for id_, sha, _ in deploys
        ],
    )
    for id_, _, statuses in deploys:
        transport.add_json(f"{REPO_API}/deployments/{id_}/statuses", statuses)


def on_main(transport: FakeTransport, sha: str, status: str = "behind") -> None:
    transport.add_json(f"{REPO_API}/compare/{main.PRODUCTION_BRANCH}...{sha}", {"status": status})


def success(at: datetime) -> dict[str, str]:
    return {"state": "success", "created_at": at.isoformat().replace("+00:00", "Z")}


def changelog_file(title: str, date_line: str, extra: str = "") -> str:
    return f"---\ntitle: '{title}'\n{extra}{date_line}\n---\n\nBody text.\n\n---\n\nMore body.\n"


# --- get_window ---


def test_window_is_the_hour_before_the_schedule_time_shifted_by_the_lag() -> None:
    request = Request.from_values(headers={main.SCHEDULE_TIME_HEADER: "2026-12-14T11:00:00Z"})

    assert main.get_window(request) == (WINDOW_START, WINDOW_END)


def test_window_ignores_seconds_and_converts_offsets_to_utc() -> None:
    request = Request.from_values(headers={main.SCHEDULE_TIME_HEADER: "2026-12-14T03:00:04-08:00"})

    assert main.get_window(request) == (WINDOW_START, WINDOW_END)


def test_window_without_the_header_uses_the_current_time(monkeypatch: pytest.MonkeyPatch) -> None:
    class FrozenDatetime(datetime):
        @classmethod
        @override
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls(2026, 12, 14, 11, 7, 30, tzinfo=timezone.utc)

    monkeypatch.setattr(main, "datetime", FrozenDatetime)

    assert main.get_window(None) == (WINDOW_START, WINDOW_END)


def test_consecutive_windows_do_not_overlap_or_leave_gaps() -> None:
    first = main.get_window(Request.from_values(headers={main.SCHEDULE_TIME_HEADER: "2026-12-14T11:00:00Z"}))
    second = main.get_window(Request.from_values(headers={main.SCHEDULE_TIME_HEADER: "2026-12-14T12:00:00Z"}))

    assert first[1] == second[0]


# --- find_deploys ---


def test_finds_the_base_before_the_window_and_the_latest_deploy_in_it(github: FakeTransport) -> None:
    add_deploys(
        github,
        [
            (5, "after", [success(WINDOW_END + timedelta(minutes=1))]),
            (4, "latest", [success(WINDOW_START + timedelta(minutes=40))]),
            (3, "failed", [{"state": "failure", "created_at": "2026-12-14T10:20:00Z"}]),
            (2, "earlier", [success(WINDOW_START + timedelta(minutes=2))]),
            (1, "base", [{"state": "inactive", "created_at": "2026-12-14T10:00:00Z"}, success(WINDOW_START - timedelta(hours=3))]),
            (0, "older", [success(WINDOW_START - timedelta(days=1))]),
        ],
    )

    base, head = main.find_deploys(main.build_github_session(), WINDOW_START, WINDOW_END)

    assert base.sha == "base"
    assert head is not None and head.sha == "latest"
    # It stops at the base and doesn't look further back.
    assert f"{REPO_API}/deployments/0/statuses" not in github.requested


def test_a_deploy_at_the_window_start_counts_in_this_window(github: FakeTransport) -> None:
    add_deploys(
        github,
        [
            (2, "at-start", [success(WINDOW_START)]),
            (1, "base", [success(WINDOW_START - timedelta(seconds=1))]),
        ],
    )

    base, head = main.find_deploys(main.build_github_session(), WINDOW_START, WINDOW_END)

    assert base.sha == "base"
    assert head is not None and head.sha == "at-start"


def test_no_deploy_in_the_window(github: FakeTransport) -> None:
    add_deploys(github, [(1, "base", [success(WINDOW_START - timedelta(hours=5))])])

    base, head = main.find_deploys(main.build_github_session(), WINDOW_START, WINDOW_END)

    assert base.sha == "base"
    assert head is None


def test_raises_when_no_deploy_precedes_the_window(github: FakeTransport) -> None:
    add_deploys(github, [(1, "only", [success(WINDOW_START + timedelta(minutes=5))])])

    with pytest.raises(RuntimeError, match="No production deploy before"):
        main.find_deploys(main.build_github_session(), WINDOW_START, WINDOW_END)


def test_ignores_deployments_that_vercel_did_not_create(github: FakeTransport) -> None:
    # Anyone with write access can create a "successful" production deployment
    # for an unreviewed commit; it must not decide what gets tweeted.
    add_deploys(
        github,
        [
            (3, "forged", [success(WINDOW_START + timedelta(minutes=50))]),
            (2, "latest", [success(WINDOW_START + timedelta(minutes=10))]),
            (1, "forged-base", [success(WINDOW_START - timedelta(minutes=1))]),
            (0, "base", [success(WINDOW_START - timedelta(hours=2))]),
        ],
        creators={3: "someone", 1: "github-actions[bot]"},
    )

    base, head = main.find_deploys(main.build_github_session(), WINDOW_START, WINDOW_END)

    assert base.sha == "base"
    assert head is not None and head.sha == "latest"
    assert f"{REPO_API}/deployments/3/statuses" not in github.requested
    assert f"{REPO_API}/deployments/1/statuses" not in github.requested


def test_lists_only_production_deployments(github: FakeTransport) -> None:
    add_deploys(github, [(1, "base", [success(WINDOW_START - timedelta(hours=1))])])

    main.find_deploys(main.build_github_session(), WINDOW_START, WINDOW_END)

    assert github.requested[0] == f"{REPO_API}/deployments?environment=Production&per_page={main.DEPLOYMENTS_PAGE_SIZE}"


def test_github_errors_propagate(github: FakeTransport) -> None:
    github.add_json(f"{REPO_API}/deployments", {"message": "API rate limit exceeded"}, status=403)

    with pytest.raises(requests.HTTPError):
        main.find_deploys(main.build_github_session(), WINDOW_START, WINDOW_END)


# --- find_added_entry_files ---


def test_returns_only_added_entry_files(github: FakeTransport) -> None:
    github.add_json(
        f"{REPO_API}/compare/base...head",
        {
            "files": [
                {"filename": "content/changelog/2026-12-b.md", "status": "added"},
                {"filename": "content/changelog/2026-12-a.mdx", "status": "added"},
                {"filename": "content/changelog/2026-11-edited.md", "status": "modified"},
                {"filename": "content/changelog/2026-11-moved.md", "status": "renamed"},
                {"filename": "content/changelog/2026-11-gone.md", "status": "removed"},
                {"filename": "content/changelog/_template.md", "status": "added"},
                {"filename": "content/changelog/README.md", "status": "added"},
                {"filename": "content/changelog/legacy-ids.json", "status": "added"},
                {"filename": "content/changelog/drafts/2026-12-c.md", "status": "added"},
                {"filename": "src/app/page.md", "status": "added"},
            ]
        },
    )

    files = main.find_added_entry_files(main.build_github_session(), "base", "head")

    assert files == ["content/changelog/2026-12-a.mdx", "content/changelog/2026-12-b.md"]


# --- parse_entry ---


def test_parses_title_summary_slug_and_date() -> None:
    text = changelog_file(
        "Trace view: Cached pages",
        "date: 2026-12-14",
        extra="slug: trace-view-cached-pages-cache-lifecycle\nsummary: The trace view now shows cached pages.\n",
    )

    entry = main.parse_entry("content/changelog/2026-12-trace-view-cached-pages.md", text)

    assert entry == main.Entry(
        path="content/changelog/2026-12-trace-view-cached-pages.md",
        title="Trace view: Cached pages",
        description="The trace view now shows cached pages.",
        link="https://sentry.io/changelog/trace-view-cached-pages-cache-lifecycle",
        published=date(2026, 12, 14),
    )


def test_slug_defaults_to_the_filename_and_summary_to_empty() -> None:
    entry = main.parse_entry("content/changelog/2026-12-new-thing.mdx", changelog_file("New thing", "date: 2026-12-14"))

    assert entry.link == "https://sentry.io/changelog/2026-12-new-thing"
    assert entry.description == ""


@pytest.mark.parametrize(
    "date_line",
    ["date: '2026-12-14'", "date: 2026-12-14T08:00:00Z", "publishedAt: 2026-12-14"],
    ids=["quoted", "datetime", "publishedAt"],
)
def test_accepts_the_date_formats_sentry_changelog_accepts(date_line: str) -> None:
    entry = main.parse_entry("content/changelog/x.md", changelog_file("X", date_line))

    assert entry.published == date(2026, 12, 14)


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("no frontmatter here\n", "has no frontmatter"),
        ("---\n- a\n- b\n---\n", "not a mapping"),
        ("---\ndate: 2026-12-14\n---\n", "has no title"),
        ("---\ntitle: X\nslug: '../evil'\ndate: 2026-12-14\n---\n", "invalid slug"),
        ("---\ntitle: X\nsummary: [1]\ndate: 2026-12-14\n---\n", '"summary" must be a string'),
        ("---\ntitle: X\n---\n", "Invalid date"),
    ],
    ids=["no-frontmatter", "not-mapping", "no-title", "bad-slug", "bad-summary", "no-date"],
)
def test_rejects_malformed_entries(text: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        main.parse_entry("content/changelog/x.md", text)


# --- fetch_new_entries ---


def add_entry_file(transport: FakeTransport, sha: str, path: str, text: str) -> None:
    transport.add_text(f"{main.GITHUB_RAW_URL}/{main.CHANGELOG_REPO}/{sha}/{path}", text)


def test_posts_an_entry_deployed_in_the_window_whatever_its_date(github: FakeTransport) -> None:
    # The case that the publish-date window missed: dated midnight, live at 09:57.
    add_deploys(
        github,
        [
            (2, "head", [success(datetime(2026, 12, 14, 9, 57, tzinfo=timezone.utc))]),
            (1, "base", [success(datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc))]),
        ],
    )
    on_main(github, "head")
    github.add_json(
        f"{REPO_API}/compare/base...head",
        {
            "files": [
                {"filename": "content/changelog/a-today.md", "status": "added"},
                {"filename": "content/changelog/b-yesterday.md", "status": "added"},
                {"filename": "content/changelog/c-backfill.md", "status": "added"},
            ]
        },
    )
    add_entry_file(github, "head", "content/changelog/a-today.md", changelog_file("Today", "date: 2026-12-14"))
    add_entry_file(github, "head", "content/changelog/b-yesterday.md", changelog_file("Yesterday", "date: 2026-12-13"))
    add_entry_file(github, "head", "content/changelog/c-backfill.md", changelog_file("Backfill", "date: 2026-11-01"))

    entries = main.fetch_new_entries(WINDOW_START, WINDOW_END)

    # Oldest first; the backfill is skipped.
    assert [entry.title for entry in entries] == ["Yesterday", "Today"]


def test_no_deploy_in_the_window_fetches_no_diff(github: FakeTransport) -> None:
    add_deploys(github, [(1, "base", [success(WINDOW_START - timedelta(hours=2))])])

    assert main.fetch_new_entries(WINDOW_START, WINDOW_END) == []
    assert not any("/compare/" in url for url in github.requested)


def test_an_unreadable_entry_fails_the_run(github: FakeTransport) -> None:
    add_deploys(
        github,
        [
            (2, "head", [success(WINDOW_START + timedelta(minutes=1))]),
            (1, "base", [success(WINDOW_START - timedelta(minutes=1))]),
        ],
    )
    on_main(github, "head")
    github.add_json(
        f"{REPO_API}/compare/base...head",
        {"files": [{"filename": "content/changelog/missing.md", "status": "added"}]},
    )

    with pytest.raises(requests.HTTPError):
        main.fetch_new_entries(WINDOW_START, WINDOW_END)


@pytest.mark.parametrize("status", ["ahead", "diverged"])
def test_refuses_a_deployed_sha_that_is_not_on_main(github: FakeTransport, status: str) -> None:
    add_deploys(
        github,
        [
            (2, "head", [success(WINDOW_START + timedelta(minutes=1))]),
            (1, "base", [success(WINDOW_START - timedelta(minutes=1))]),
        ],
    )
    on_main(github, "head", status=status)

    with pytest.raises(RuntimeError, match="is not on main"):
        main.fetch_new_entries(WINDOW_START, WINDOW_END)

    assert f"{REPO_API}/compare/base...head" not in github.requested
    assert not any(url.startswith(main.GITHUB_RAW_URL) for url in github.requested)


def test_a_malformed_entry_is_reported_and_skipped(github: FakeTransport, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = mock.Mock()
    monkeypatch.setattr(main.sentry_sdk, "capture_exception", capture)
    add_deploys(
        github,
        [
            (2, "head", [success(WINDOW_START + timedelta(minutes=1))]),
            (1, "base", [success(WINDOW_START - timedelta(minutes=1))]),
        ],
    )
    on_main(github, "head")
    github.add_json(
        f"{REPO_API}/compare/base...head",
        {
            "files": [
                {"filename": "content/changelog/a-bad-slug.md", "status": "added"},
                {"filename": "content/changelog/b-bad-yaml.md", "status": "added"},
                {"filename": "content/changelog/c-good.md", "status": "added"},
            ]
        },
    )
    add_entry_file(
        github, "head", "content/changelog/a-bad-slug.md", changelog_file("Bad", "date: 2026-12-14", "slug: Not_A_Slug\n")
    )
    add_entry_file(github, "head", "content/changelog/b-bad-yaml.md", "---\ntitle: [unclosed\n---\n")
    add_entry_file(github, "head", "content/changelog/c-good.md", changelog_file("Good", "date: 2026-12-14"))

    entries = main.fetch_new_entries(WINDOW_START, WINDOW_END)

    assert [entry.title for entry in entries] == ["Good"]
    assert capture.call_count == 2


def test_sends_github_api_headers() -> None:
    session = main.build_github_session()

    assert session.headers["Accept"] == "application/vnd.github+json"
    assert "changelog-twitter-bot" in session.headers["User-Agent"]
    assert session.headers["Authorization"] == "Bearer test-github-token"

