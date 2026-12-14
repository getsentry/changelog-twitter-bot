import json
import os
import logging
from datetime import datetime, timezone
from typing import TypedDict

import requests
import feedparser
from google.cloud import storage
from requests.adapters import HTTPAdapter
from requests_oauthlib import OAuth1Session
from urllib3.util.retry import Retry
import sentry_sdk
from sentry_sdk.integrations.gcp import GcpIntegration

HTTP_TIMEOUT_SECONDS = 10

# A failed fetch delays posting until the next hourly run. Retry transient
# failures, including the intermittent 403s returned by sentry.io's edge. The
# worst case is about 52s, below the 120s timeout.
RSS_FETCH_RETRIES = 3
RSS_FETCH_BACKOFF_FACTOR = 2
RSS_FETCH_RETRY_STATUSES = (403, 429, 500, 502, 503, 504)
USER_AGENT = "sentry-changelog-twitter-bot (+https://github.com/getsentry/changelog-twitter-bot)"
# The sentry.io edge caches feed.xml for up to about an hour, ignoring the
# origin's max-age=0 and request no-cache headers. A copy that stale delays new
# entries by a run. The edge cache key includes the query string, so a per-run
# value always reaches the origin.
CACHE_BUST_PARAM = "_"

# The guids of entries already posted, as a JSON list, in the STATE_BUCKET bucket.
STATE_OBJECT_NAME = "posted-guids.json"
# A real run finds one or two new entries. Many more means the feed's guids
# changed or the state was lost, and posting them would flood the account.
MAX_POSTS_PER_RUN = 10

REQUIRED_ENV_VARS = [
    "sentrychangelog_twitter_consumer_key",
    "sentrychangelog_twitter_consumer_secret",
    "sentrychangelog_twitter_access_token",
    "sentrychangelog_twitter_access_token_secret",
    "RSS_FEED_URL",
    "STATE_BUCKET",
]

for _var in REQUIRED_ENV_VARS:
    if not os.environ.get(_var):
        raise EnvironmentError(f"Missing required environment variable: {_var}")

sentry_sdk.init(
    dsn=os.environ.get("SENTRY_DSN"),
    integrations=[
        GcpIntegration(timeout_warning=True),
    ],
    # Set traces_sample_rate to 1.0 to capture 100%
    # of transactions for tracing.
    traces_sample_rate=1.0,
)

sentrychangelog_twitter_consumer_key = os.environ["sentrychangelog_twitter_consumer_key"]
sentrychangelog_twitter_consumer_secret = os.environ["sentrychangelog_twitter_consumer_secret"]
sentrychangelog_twitter_access_token = os.environ["sentrychangelog_twitter_access_token"]
sentrychangelog_twitter_access_token_secret = os.environ["sentrychangelog_twitter_access_token_secret"]
rss_feed_url = os.environ["RSS_FEED_URL"]
state_bucket_name = os.environ["STATE_BUCKET"]


TWEET_MAX_LENGTH = 280
SEPARATOR = "\n\n"


class FeedEntry(TypedDict):
    guid: str
    title: str
    description: str
    link: str


def validate_component(request_json):
    """Validate required fields and build a tweet that fits within the character limit."""
    required_keys = ("title", "description", "link")
    if not all(k in request_json for k in required_keys):
        logging.error("Component Validation: incorrect formatted webhook json")
        return False

    title = request_json["title"].strip()
    description = request_json["description"].strip()
    link = request_json["link"].strip()

    if not title or not link:
        logging.error("Component Validation: title or link is empty")
        return False

    full_message = f"{title}{SEPARATOR}{description} {link}"
    if len(full_message) <= TWEET_MAX_LENGTH:
        return full_message

    short_message = f"{title}{SEPARATOR}{link}"
    if len(short_message) <= TWEET_MAX_LENGTH:
        return short_message

    logging.warning("Tweet too long even without description (%d chars), skipping", len(short_message))
    return False


def post_to_twitter(oauth, payload):
    response = oauth.post(
        "https://api.twitter.com/2/tweets",
        json=payload,
        timeout=HTTP_TIMEOUT_SECONDS,
    )

    if response.status_code != 201:
        error_msg = f"Twitter API error: {response.status_code} {response.text}"
        logging.error(error_msg)
        raise RuntimeError(error_msg)


def build_rss_session():
    retry = Retry(
        total=RSS_FETCH_RETRIES,
        backoff_factor=RSS_FETCH_BACKOFF_FACTOR,
        status_forcelist=RSS_FETCH_RETRY_STATUSES,
        allowed_methods=frozenset(["GET"]),
        # Keep the worst case bounded by the function timeout.
        respect_retry_after_header=False,
        raise_on_status=False,
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.mount("http://", HTTPAdapter(max_retries=retry))
    session.headers["User-Agent"] = USER_AGENT
    return session


def fetch_feed_entries(feed_url: str) -> list[FeedEntry]:
    """Fetch an RSS feed and return its entries in feed order, newest first."""
    with build_rss_session() as session:
        response = session.get(
            feed_url,
            params={CACHE_BUST_PARAM: int(datetime.now(timezone.utc).timestamp())},
            timeout=HTTP_TIMEOUT_SECONDS,
        )
    # Persistent failures should still raise so Sentry alerts on them.
    response.raise_for_status()
    feed = feedparser.parse(response.content)

    if feed.bozo:
        logging.warning("RSS parse warning for %s: %s", feed_url, feed.bozo_exception)

    entries: list[FeedEntry] = []
    for entry in feed.entries:
        link = str(entry.get("link", ""))
        guid = str(entry.get("id") or link)
        if not guid:
            logging.warning("Skipping feed entry without a guid or link: %s", entry.get("title", ""))
            continue
        entries.append(
            {
                "guid": guid,
                "title": str(entry.get("title", "")),
                "description": str(entry.get("summary", "")),
                "link": link,
            }
        )

    logging.info("RSS feed %s: found %d entries", feed_url, len(entries))
    return entries


def get_state_bucket() -> storage.Bucket:
    return storage.Client().bucket(state_bucket_name)


def load_posted_guids(bucket: storage.Bucket) -> tuple[set[str], int] | None:
    """Return the posted guids and their object generation, or None if none are stored yet."""
    blob = bucket.get_blob(STATE_OBJECT_NAME)
    if blob is None or blob.generation is None:
        return None
    data = json.loads(blob.download_as_bytes(if_generation_match=blob.generation))
    if not isinstance(data, list) or not all(isinstance(guid, str) for guid in data):
        raise ValueError(f"{STATE_OBJECT_NAME} must be a JSON list of strings")
    return set(data), blob.generation


def save_posted_guids(bucket: storage.Bucket, guids: set[str], generation: int) -> int:
    """Store the posted guids and return the new object generation.

    The write only succeeds if the object is still at `generation` (0 means it
    must not exist yet), so an overlapping run fails instead of dropping guids.
    """
    blob = bucket.blob(STATE_OBJECT_NAME)
    blob.upload_from_string(
        json.dumps(sorted(guids)),
        content_type="application/json",
        if_generation_match=generation,
    )
    if blob.generation is None:
        raise RuntimeError(f"GCS returned no generation for {STATE_OBJECT_NAME}")
    return blob.generation


def main(request: object) -> tuple[str, int]:
    entries = fetch_feed_entries(rss_feed_url)
    bucket = get_state_bucket()

    state = load_posted_guids(bucket)
    if state is None:
        # First run: count everything already in the feed as posted, so the
        # account doesn't get the whole changelog history at once.
        save_posted_guids(bucket, {entry["guid"] for entry in entries}, 0)
        summary = f"Seeded state with {len(entries)} existing entries"
        logging.warning(summary)
        return summary, 200
    posted_guids, generation = state

    # The feed lists newest first; post oldest first.
    pending = [entry for entry in reversed(entries) if entry["guid"] not in posted_guids]
    if not pending:
        return "No updates found", 200
    if len(pending) > MAX_POSTS_PER_RUN:
        raise RuntimeError(
            f"{len(pending)} unposted feed entries, more than {MAX_POSTS_PER_RUN}. "
            f"Not posting: the feed's guids may have changed or {STATE_OBJECT_NAME} may be stale."
        )

    oauth = OAuth1Session(
        sentrychangelog_twitter_consumer_key,
        client_secret=sentrychangelog_twitter_consumer_secret,
        resource_owner_key=sentrychangelog_twitter_access_token,
        resource_owner_secret=sentrychangelog_twitter_access_token_secret,
    )

    posted = 0
    errors = 0
    for entry in pending:
        message = validate_component(entry)
        if message:
            try:
                post_to_twitter(oauth, {"text": message})
            except Exception:
                # Not recorded, so the next run retries it.
                errors += 1
                logging.exception("Failed to post tweet for: %s", entry["title"])
                sentry_sdk.capture_exception()
                continue
            posted += 1
        # Entries that fail validation are recorded too, so they aren't retried every run.
        posted_guids.add(entry["guid"])
        # Save after each post, so a later failure can't cause a repost.
        generation = save_posted_guids(bucket, posted_guids, generation)

    summary = f"Posted {posted} tweets, {errors} failed"
    if errors:
        logging.warning(summary)
    return summary, 200


if __name__ == "__main__":
    main(None)
