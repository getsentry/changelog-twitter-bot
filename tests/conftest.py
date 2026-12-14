import os
import sys

import pytest
from google.api_core.exceptions import PreconditionFailed

# Terraform zips terraform/changelog-twitter-poster wholesale into the
# function's source archive, so a __pycache__ written there by importing
# main.py would change the source hash and trigger a spurious deploy. This
# runs before any test module imports main; test_startup.py passes the
# equivalent env var to its subprocesses.
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

# main.py validates these at import time, so they have to exist before any
# test module imports it. Leaving SENTRY_DSN unset keeps the Sentry SDK
# disabled for the whole run.
TEST_ENV = {
    "sentrychangelog_twitter_consumer_key": "test-consumer-key",
    "sentrychangelog_twitter_consumer_secret": "test-consumer-secret",
    "sentrychangelog_twitter_access_token": "test-access-token",
    "sentrychangelog_twitter_access_token_secret": "test-access-token-secret",
    "RSS_FEED_URL": "https://example.com/changelog/feed.xml",
    "STATE_BUCKET": "test-state-bucket",
}

for _key, _value in TEST_ENV.items():
    os.environ.setdefault(_key, _value)
os.environ.pop("SENTRY_DSN", None)


class FakeBlob:
    """The part of google.cloud.storage.Blob that main.py uses, with GCS's generation preconditions."""

    def __init__(self, bucket: "FakeBucket", name: str, generation: int | None) -> None:
        self.bucket = bucket
        self.name = name
        self.generation = generation

    def download_as_bytes(self, if_generation_match: int) -> bytes:
        data, generation = self.bucket.objects[self.name]
        if generation != if_generation_match:
            raise PreconditionFailed(f"{self.name} is at generation {generation}")
        return data

    def upload_from_string(self, data: str, content_type: str, if_generation_match: int) -> None:
        current = self.bucket.objects.get(self.name, (b"", 0))[1]
        if current != if_generation_match:
            raise PreconditionFailed(f"{self.name} is at generation {current}")
        self.generation = current + 1
        self.bucket.objects[self.name] = (data.encode(), self.generation)


class FakeBucket:
    def __init__(self) -> None:
        # Object name to (content, generation). Generation 0 means "does not exist" in GCS.
        self.objects: dict[str, tuple[bytes, int]] = {}

    def get_blob(self, name: str) -> FakeBlob | None:
        if name not in self.objects:
            return None
        return FakeBlob(self, name, self.objects[name][1])

    def blob(self, name: str) -> FakeBlob:
        return FakeBlob(self, name, None)


@pytest.fixture
def state_bucket(monkeypatch: pytest.MonkeyPatch) -> FakeBucket:
    import main

    bucket = FakeBucket()
    monkeypatch.setattr(main, "get_state_bucket", lambda: bucket)
    return bucket
