from unittest import mock

import pytest

import main


def twitter_response(status_code, text=""):
    response = mock.Mock()
    response.status_code = status_code
    response.text = text
    return response


def test_posts_payload_to_tweets_endpoint():
    oauth = mock.Mock()
    oauth.post.return_value = twitter_response(201)

    main.post_to_twitter(oauth, {"text": "hello"})

    oauth.post.assert_called_once_with(
        "https://api.twitter.com/2/tweets",
        json={"text": "hello"},
        timeout=main.HTTP_TIMEOUT_SECONDS,
    )


@pytest.mark.parametrize("status_code", [200, 400, 401, 403, 429, 500])
def test_raises_when_twitter_does_not_return_201(status_code, caplog):
    oauth = mock.Mock()
    oauth.post.return_value = twitter_response(status_code, '{"detail": "nope"}')

    with pytest.raises(RuntimeError) as excinfo:
        main.post_to_twitter(oauth, {"text": "hello"})

    message = str(excinfo.value)
    assert str(status_code) in message
    assert '{"detail": "nope"}' in message
    assert "Twitter API error" in caplog.text

