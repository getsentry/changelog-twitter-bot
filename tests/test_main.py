from unittest import mock

import pytest

import main
from conftest import FakeBucket

# Feed order is newest first.
NEWER = main.FeedEntry(
    guid="https://sentry.io/changelog/session-replay-mobile",
    title="Session Replay for Mobile",
    description="Replay is now available on iOS and Android.",
    link="https://sentry.io/changelog/session-replay-mobile",
)
OLDER = main.FeedEntry(
    guid="https://sentry.io/changelog/new-alert-rules",
    title="New Alert Rules",
    description="Alert on anything.",
    link="https://sentry.io/changelog/new-alert-rules",
)
INVALID = main.FeedEntry(
    guid="https://sentry.io/changelog/untitled",
    title="",
    description="No title here",
    link="https://sentry.io/changelog/untitled",
)


def stored_guids(bucket: FakeBucket) -> set[str]:
    state = main.load_posted_guids(bucket)
    assert state is not None
    return state[0]


@pytest.fixture
def fetch_feed_entries(monkeypatch: pytest.MonkeyPatch) -> mock.Mock:
    fetch = mock.Mock(return_value=[])
    monkeypatch.setattr(main, "fetch_feed_entries", fetch)
    return fetch


@pytest.fixture
def oauth_session(monkeypatch: pytest.MonkeyPatch) -> mock.Mock:
    oauth_cls = mock.Mock()
    monkeypatch.setattr(main, "OAuth1Session", oauth_cls)
    return oauth_cls


@pytest.fixture
def post_to_twitter(monkeypatch: pytest.MonkeyPatch) -> mock.Mock:
    post = mock.Mock(return_value=None)
    monkeypatch.setattr(main, "post_to_twitter", post)
    return post


@pytest.fixture
def capture_exception(monkeypatch: pytest.MonkeyPatch) -> mock.Mock:
    capture = mock.Mock()
    monkeypatch.setattr(main.sentry_sdk, "capture_exception", capture)
    return capture


@pytest.fixture
def seeded(state_bucket: FakeBucket) -> FakeBucket:
    main.save_posted_guids(state_bucket, set(), 0)
    return state_bucket


def test_fetches_the_configured_feed(
    fetch_feed_entries: mock.Mock, seeded: FakeBucket, post_to_twitter: mock.Mock
) -> None:
    main.main(None)

    fetch_feed_entries.assert_called_once_with(main.rss_feed_url)


def test_first_run_records_the_feed_without_posting(
    fetch_feed_entries: mock.Mock,
    state_bucket: FakeBucket,
    oauth_session: mock.Mock,
    post_to_twitter: mock.Mock,
) -> None:
    fetch_feed_entries.return_value = [NEWER, OLDER]

    result = main.main(None)

    assert result == ("Seeded state with 2 existing entries", 200)
    assert stored_guids(state_bucket) == {NEWER["guid"], OLDER["guid"]}
    post_to_twitter.assert_not_called()


def test_posts_unposted_entries_oldest_first_and_records_them(
    fetch_feed_entries: mock.Mock,
    seeded: FakeBucket,
    oauth_session: mock.Mock,
    post_to_twitter: mock.Mock,
) -> None:
    fetch_feed_entries.return_value = [NEWER, OLDER]

    result = main.main(None)

    assert result == ("Posted 2 tweets, 0 failed", 200)
    oauth = oauth_session.return_value
    assert post_to_twitter.call_args_list == [
        mock.call(oauth, {"text": main.validate_component(OLDER)}),
        mock.call(oauth, {"text": main.validate_component(NEWER)}),
    ]
    assert stored_guids(seeded) == {NEWER["guid"], OLDER["guid"]}


def test_skips_entries_already_posted(
    fetch_feed_entries: mock.Mock,
    state_bucket: FakeBucket,
    oauth_session: mock.Mock,
    post_to_twitter: mock.Mock,
) -> None:
    main.save_posted_guids(state_bucket, {OLDER["guid"]}, 0)
    fetch_feed_entries.return_value = [NEWER, OLDER]

    result = main.main(None)

    assert result == ("Posted 1 tweets, 0 failed", 200)
    post_to_twitter.assert_called_once_with(
        oauth_session.return_value, {"text": main.validate_component(NEWER)}
    )


def test_nothing_new_posts_nothing(
    fetch_feed_entries: mock.Mock,
    state_bucket: FakeBucket,
    oauth_session: mock.Mock,
    post_to_twitter: mock.Mock,
) -> None:
    main.save_posted_guids(state_bucket, {NEWER["guid"]}, 0)
    fetch_feed_entries.return_value = [NEWER]

    result = main.main(None)

    assert result == ("No updates found", 200)
    oauth_session.assert_not_called()
    post_to_twitter.assert_not_called()


def test_invalid_entries_are_recorded_but_not_posted(
    fetch_feed_entries: mock.Mock,
    seeded: FakeBucket,
    oauth_session: mock.Mock,
    post_to_twitter: mock.Mock,
) -> None:
    fetch_feed_entries.return_value = [NEWER, INVALID]

    result = main.main(None)

    assert result == ("Posted 1 tweets, 0 failed", 200)
    post_to_twitter.assert_called_once_with(
        oauth_session.return_value, {"text": main.validate_component(NEWER)}
    )
    assert stored_guids(seeded) == {NEWER["guid"], INVALID["guid"]}


def test_a_failed_post_is_reported_and_retried_on_the_next_run(
    fetch_feed_entries: mock.Mock,
    seeded: FakeBucket,
    oauth_session: mock.Mock,
    post_to_twitter: mock.Mock,
    capture_exception: mock.Mock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fetch_feed_entries.return_value = [NEWER, OLDER]
    post_to_twitter.side_effect = [RuntimeError("Twitter API error: 503"), None]

    result = main.main(None)

    assert result == ("Posted 1 tweets, 1 failed", 200)
    capture_exception.assert_called_once()
    assert "Failed to post tweet for: New Alert Rules" in caplog.text
    assert stored_guids(seeded) == {NEWER["guid"]}

    post_to_twitter.side_effect = None
    post_to_twitter.reset_mock()

    assert main.main(None) == ("Posted 1 tweets, 0 failed", 200)
    post_to_twitter.assert_called_once_with(
        oauth_session.return_value, {"text": main.validate_component(OLDER)}
    )


def test_refuses_to_post_more_than_the_per_run_limit(
    fetch_feed_entries: mock.Mock,
    seeded: FakeBucket,
    oauth_session: mock.Mock,
    post_to_twitter: mock.Mock,
) -> None:
    fetch_feed_entries.return_value = [
        main.FeedEntry(guid=f"g{i}", title=f"t{i}", description="", link=f"https://sentry.io/{i}")
        for i in range(main.MAX_POSTS_PER_RUN + 1)
    ]

    with pytest.raises(RuntimeError, match="unposted feed entries"):
        main.main(None)

    post_to_twitter.assert_not_called()
    assert stored_guids(seeded) == set()


def test_authenticates_with_the_configured_credentials(
    fetch_feed_entries: mock.Mock,
    seeded: FakeBucket,
    oauth_session: mock.Mock,
    post_to_twitter: mock.Mock,
) -> None:
    fetch_feed_entries.return_value = [NEWER]

    main.main(None)

    oauth_session.assert_called_once_with(
        main.sentrychangelog_twitter_consumer_key,
        client_secret=main.sentrychangelog_twitter_consumer_secret,
        resource_owner_key=main.sentrychangelog_twitter_access_token,
        resource_owner_secret=main.sentrychangelog_twitter_access_token_secret,
    )


def test_feed_fetch_failure_propagates(
    fetch_feed_entries: mock.Mock, seeded: FakeBucket, oauth_session: mock.Mock
) -> None:
    fetch_feed_entries.side_effect = RuntimeError("feed down")

    with pytest.raises(RuntimeError, match="feed down"):
        main.main(None)

    oauth_session.assert_not_called()
