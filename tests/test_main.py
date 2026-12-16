from datetime import date, datetime, timezone
from typing import Literal
from unittest import mock

import pytest
from werkzeug.wrappers import Request

import main


def entry(title: str, description: str, link: str) -> main.Entry:
    return main.Entry(
        path="content/changelog/x.md",
        title=title,
        description=description,
        link=link,
        published=date(2026, 12, 14),
    )


VALID_UPDATE = entry(
    "Session Replay for Mobile",
    "Replay is now available on iOS and Android.",
    "https://sentry.io/changelog/session-replay-mobile",
)
ANOTHER_UPDATE = entry("New Alert Rules", "Alert on anything.", "https://sentry.io/changelog/new-alert-rules")
INVALID_UPDATE = entry("", "No title here", "https://sentry.io/changelog/x")


def message(update: main.Entry) -> str | Literal[False]:
    return main.validate_component({"title": update.title, "description": update.description, "link": update.link})


@pytest.fixture
def fetch_new_entries(monkeypatch: pytest.MonkeyPatch) -> mock.Mock:
    fetch = mock.Mock(return_value=[])
    monkeypatch.setattr(main, "fetch_new_entries", fetch)
    return fetch


@pytest.fixture
def oauth_session(monkeypatch):
    oauth_cls = mock.Mock()
    monkeypatch.setattr(main, "OAuth1Session", oauth_cls)
    return oauth_cls


@pytest.fixture
def post_to_twitter(monkeypatch):
    post = mock.Mock(return_value=None)
    monkeypatch.setattr(main, "post_to_twitter", post)
    return post


@pytest.fixture
def capture_exception(monkeypatch):
    capture = mock.Mock()
    monkeypatch.setattr(main.sentry_sdk, "capture_exception", capture)
    return capture


def test_fetches_entries_for_the_scheduled_window(fetch_new_entries, oauth_session, post_to_twitter):
    request = Request.from_values(headers={main.SCHEDULE_TIME_HEADER: "2026-12-14T11:00:00Z"})

    main.main(request)

    fetch_new_entries.assert_called_once_with(
        datetime(2026, 12, 14, 9, 55, tzinfo=timezone.utc),
        datetime(2026, 12, 14, 10, 55, tzinfo=timezone.utc),
    )


def test_no_updates_posts_nothing(fetch_new_entries, oauth_session, post_to_twitter):
    result = main.main(None)

    assert result == ("No updates found", 200)
    oauth_session.assert_not_called()
    post_to_twitter.assert_not_called()


def test_posts_each_valid_update(fetch_new_entries, oauth_session, post_to_twitter):
    fetch_new_entries.return_value = [VALID_UPDATE, ANOTHER_UPDATE]

    result = main.main(None)

    assert result == ("Posted 2 tweets, 0 failed", 200)
    oauth = oauth_session.return_value
    assert post_to_twitter.call_args_list == [
        mock.call(oauth, {"text": message(VALID_UPDATE)}),
        mock.call(oauth, {"text": message(ANOTHER_UPDATE)}),
    ]


def test_skips_updates_that_fail_validation(fetch_new_entries, oauth_session, post_to_twitter):
    fetch_new_entries.return_value = [INVALID_UPDATE, VALID_UPDATE]

    result = main.main(None)

    assert result == ("Posted 1 tweets, 0 failed", 200)
    post_to_twitter.assert_called_once_with(
        oauth_session.return_value, {"text": message(VALID_UPDATE)}
    )


def test_only_invalid_updates_posts_nothing(fetch_new_entries, oauth_session, post_to_twitter):
    fetch_new_entries.return_value = [INVALID_UPDATE]

    result = main.main(None)

    assert result == ("Posted 0 tweets, 0 failed", 200)
    post_to_twitter.assert_not_called()


def test_a_failed_post_is_reported_and_does_not_stop_the_rest(
    fetch_new_entries, oauth_session, post_to_twitter, capture_exception, caplog
):
    fetch_new_entries.return_value = [VALID_UPDATE, ANOTHER_UPDATE]
    post_to_twitter.side_effect = [RuntimeError("Twitter API error: 403 forbidden"), None]

    result = main.main(None)

    assert result == ("Posted 1 tweets, 1 failed", 200)
    assert post_to_twitter.call_count == 2
    capture_exception.assert_called_once()
    assert "Failed to post tweet for: Session Replay for Mobile" in caplog.text
    assert "Posted 1 tweets, 1 failed" in caplog.text


def test_authenticates_with_the_configured_credentials(
    fetch_new_entries, oauth_session, post_to_twitter
):
    fetch_new_entries.return_value = [VALID_UPDATE]

    main.main(None)

    oauth_session.assert_called_once_with(
        main.sentrychangelog_twitter_consumer_key,
        client_secret=main.sentrychangelog_twitter_consumer_secret,
        resource_owner_key=main.sentrychangelog_twitter_access_token,
        resource_owner_secret=main.sentrychangelog_twitter_access_token_secret,
    )


def test_fetch_failure_propagates_before_posting(fetch_new_entries, oauth_session, post_to_twitter):
    fetch_new_entries.side_effect = RuntimeError("github down")

    with pytest.raises(RuntimeError, match="github down"):
        main.main(None)

    oauth_session.assert_not_called()
