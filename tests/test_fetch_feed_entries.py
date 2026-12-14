from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest import mock

import pytest
import requests

import main

FEED_URL = "https://example.com/changelog/feed.xml"
NOW = datetime(2026, 10, 22, 12, 0, 0, tzinfo=timezone.utc)


def rss_feed(items):
    """Build an RSS 2.0 document shaped like sentry.io/changelog/feed.xml."""
    rendered = []
    for item in items:
        fields = [f"<title>{item['title']}</title>"]
        if "guid" in item:
            fields.append(f"<guid>{item['guid']}</guid>")
        if "link" in item:
            fields.append(f"<link>{item['link']}</link>")
        if "description" in item:
            fields.append(f"<description>{item['description']}</description>")
        if "published" in item:
            fields.append(f"<pubDate>{format_datetime(item['published'])}</pubDate>")
        rendered.append("<item>" + "".join(fields) + "</item>")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel>'
        "<title>Sentry Changelog</title>"
        "<link>https://sentry.io/changelog/</link>"
        "<description>What's new in Sentry</description>"
        + "".join(rendered)
        + "</channel></rss>"
    ).encode()


def atom_feed(entries):
    rendered = []
    for entry in entries:
        rendered.append(
            "<entry>"
            f"<title>{entry['title']}</title>"
            f"<link href=\"{entry['link']}\"/>"
            f"<id>{entry['link']}</id>"
            f"<updated>{entry['updated'].isoformat()}</updated>"
            f"<summary>{entry['summary']}</summary>"
            "</entry>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        "<title>Sentry Changelog</title>"
        f"<updated>{NOW.isoformat()}</updated>"
        + "".join(rendered)
        + "</feed>"
    ).encode()


def http_response(content, status_code=200):
    response = requests.Response()
    response.status_code = status_code
    response.reason = "OK" if status_code < 400 else "Error"
    response.url = FEED_URL
    response._content = content
    return response


@pytest.fixture
def frozen_now(monkeypatch):
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz is None else NOW.astimezone(tz)

    monkeypatch.setattr(main, "datetime", FrozenDatetime)
    return NOW


@pytest.fixture
def rss_session(monkeypatch):
    session = mock.MagicMock(spec=requests.Session)
    session.__enter__.return_value = session
    monkeypatch.setattr(main, "build_rss_session", lambda: session)
    return session


def test_returns_every_entry_in_feed_order_whatever_its_date(
    frozen_now: datetime, rss_session: mock.MagicMock
) -> None:
    # Markdown entries are dated midnight and often merge days later, so the
    # publish date must not decide whether an entry is returned.
    rss_session.get.return_value = http_response(
        rss_feed(
            [
                {
                    "title": "Newer",
                    "guid": "https://sentry.io/changelog/newer",
                    "link": "https://sentry.io/changelog/newer",
                    "description": "Published 30 minutes ago",
                    "published": frozen_now - timedelta(minutes=30),
                },
                {
                    "title": "Older",
                    "guid": "https://sentry.io/changelog/older",
                    "link": "https://sentry.io/changelog/older",
                    "description": "Dated two days ago",
                    "published": frozen_now - timedelta(days=2),
                },
            ]
        )
    )

    assert main.fetch_feed_entries(FEED_URL) == [
        {
            "guid": "https://sentry.io/changelog/newer",
            "title": "Newer",
            "description": "Published 30 minutes ago",
            "link": "https://sentry.io/changelog/newer",
        },
        {
            "guid": "https://sentry.io/changelog/older",
            "title": "Older",
            "description": "Dated two days ago",
            "link": "https://sentry.io/changelog/older",
        },
    ]


def test_guid_falls_back_to_the_link(frozen_now: datetime, rss_session: mock.MagicMock) -> None:
    rss_session.get.return_value = http_response(
        rss_feed([{"title": "No guid", "link": "https://sentry.io/changelog/no-guid/"}])
    )

    [entry] = main.fetch_feed_entries(FEED_URL)

    assert entry["guid"] == "https://sentry.io/changelog/no-guid/"


def test_skips_entries_without_a_guid_or_link(
    frozen_now: datetime, rss_session: mock.MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    rss_session.get.return_value = http_response(
        rss_feed(
            [
                {"title": "Anonymous", "description": "x"},
                {"title": "Linked", "link": "https://sentry.io/changelog/linked/"},
            ]
        )
    )

    titles = [entry["title"] for entry in main.fetch_feed_entries(FEED_URL)]

    assert titles == ["Linked"]
    assert "Skipping feed entry without a guid or link: Anonymous" in caplog.text


def test_reads_atom_feeds(frozen_now: datetime, rss_session: mock.MagicMock) -> None:
    rss_session.get.return_value = http_response(
        atom_feed(
            [
                {
                    "title": "Atom entry",
                    "link": "https://sentry.io/changelog/atom/",
                    "summary": "From an Atom feed",
                    "updated": frozen_now - timedelta(days=1),
                },
            ]
        )
    )

    assert main.fetch_feed_entries(FEED_URL) == [
        {
            "guid": "https://sentry.io/changelog/atom/",
            "title": "Atom entry",
            "description": "From an Atom feed",
            "link": "https://sentry.io/changelog/atom/",
        }
    ]


def test_missing_optional_fields_default_to_empty_strings(
    frozen_now: datetime, rss_session: mock.MagicMock
) -> None:
    rss_session.get.return_value = http_response(
        rss_feed([{"title": "Bare", "link": "https://sentry.io/changelog/bare"}])
    )

    assert main.fetch_feed_entries(FEED_URL) == [
        {
            "guid": "https://sentry.io/changelog/bare",
            "title": "Bare",
            "description": "",
            "link": "https://sentry.io/changelog/bare",
        }
    ]


def test_empty_feed_returns_no_entries(frozen_now: datetime, rss_session: mock.MagicMock) -> None:
    rss_session.get.return_value = http_response(rss_feed([]))

    assert main.fetch_feed_entries(FEED_URL) == []


def test_fetches_feed_url_with_timeout_and_cache_buster(frozen_now, rss_session):
    rss_session.get.return_value = http_response(rss_feed([]))

    main.fetch_feed_entries(FEED_URL)

    rss_session.get.assert_called_once_with(
        FEED_URL,
        params={main.CACHE_BUST_PARAM: int(frozen_now.timestamp())},
        timeout=main.HTTP_TIMEOUT_SECONDS,
    )
    rss_session.__exit__.assert_called_once()


@pytest.mark.parametrize("status_code", [403, 404, 500, 503])
def test_raises_on_persistent_http_error(frozen_now, rss_session, status_code):
    rss_session.get.return_value = http_response(b"", status_code=status_code)

    with pytest.raises(requests.HTTPError) as excinfo:
        main.fetch_feed_entries(FEED_URL)

    assert excinfo.value.response.status_code == status_code


def test_propagates_connection_errors(frozen_now, rss_session):
    rss_session.get.side_effect = requests.ConnectionError("boom")

    with pytest.raises(requests.ConnectionError):
        main.fetch_feed_entries(FEED_URL)


def test_malformed_feed_logs_a_warning_and_returns_nothing(frozen_now, rss_session, caplog):
    # Mismatched tags: feedparser flags the document as "bozo" but still
    # returns whatever it could salvage instead of raising.
    rss_session.get.return_value = http_response(
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        b"<item><title>Broken</item></channel></rss>"
    )

    entries = main.fetch_feed_entries(FEED_URL)

    assert entries == []
    assert "RSS parse warning" in caplog.text
