import os
import logging
import posixpath
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal

import requests
import yaml
from werkzeug.wrappers import Request
from requests_oauthlib import OAuth1Session
import sentry_sdk
from sentry_sdk.integrations.gcp import GcpIntegration

HTTP_TIMEOUT_SECONDS = 10
USER_AGENT = "sentry-changelog-twitter-bot (+https://github.com/getsentry/changelog-twitter-bot)"

# An entry goes live when the Vercel production deploy that adds its file
# succeeds, whatever the `date` in its frontmatter says. Each run posts the
# entries added by the production deploys that succeeded in its window.
CHANGELOG_REPO = "getsentry/sentry-changelog"
CHANGELOG_DIR = "content/changelog"
CHANGELOG_URL = "https://sentry.io/changelog"
GITHUB_API_URL = "https://api.github.com"
GITHUB_RAW_URL = "https://raw.githubusercontent.com"
PRODUCTION_ENVIRONMENT = "Production"
# Anyone with write access to the repository can create a deployment with any
# sha and mark it successful, bypassing the review that main requires. Only
# trust production deployments that Vercel created for a commit on main.
TRUSTED_DEPLOYER = "vercel[bot]"
PRODUCTION_BRANCH = "main"
DEPLOYMENTS_PAGE_SIZE = 100

# The function runs hourly. Each run covers the hour before its scheduled
# time, shifted back by WINDOW_LAG so that a deploy that succeeds just before
# the run is already visible in the GitHub API. Cloud Scheduler sends the same
# schedule time on every retry, so consecutive windows neither overlap nor
# leave gaps.
WINDOW = timedelta(hours=1)
WINDOW_LAG = timedelta(minutes=5)
SCHEDULE_TIME_HEADER = "X-CloudScheduler-ScheduleTime"

# An added file dated further back than this is a backfill, not news.
MAX_ENTRY_AGE = timedelta(days=7)
# Matches sentry-changelog's own slug check; the slug becomes the tweeted URL.
SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
FRONTMATTER_RE = re.compile(r"---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", re.DOTALL)

REQUIRED_ENV_VARS = [
    "sentrychangelog_twitter_consumer_key",
    "sentrychangelog_twitter_consumer_secret",
    "sentrychangelog_twitter_access_token",
    "sentrychangelog_twitter_access_token_secret",
    "sentrychangelog_github_token",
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
sentrychangelog_github_token = os.environ["sentrychangelog_github_token"]


TWEET_MAX_LENGTH = 280
SEPARATOR = "\n\n"


@dataclass(frozen=True)
class Deploy:
    sha: str
    succeeded_at: datetime


@dataclass(frozen=True)
class Entry:
    path: str
    title: str
    description: str
    link: str
    published: date


def validate_component(request_json: dict[str, str]) -> str | Literal[False]:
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
    if description and len(full_message) <= TWEET_MAX_LENGTH:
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


def build_github_session() -> requests.Session:
    # The repository is public, but GitHub limits requests without a token by IP
    # address, and Cloud Functions share theirs with other customers. A failed
    # request raises, and Cloud Scheduler retries the run with the same window.
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    session.headers["Authorization"] = f"Bearer {sentrychangelog_github_token}"
    session.headers["Accept"] = "application/vnd.github+json"
    session.headers["X-GitHub-Api-Version"] = "2022-11-28"
    return session


def github_get(session: requests.Session, path: str, params: dict[str, str | int] | None = None) -> object:
    response = session.get(f"{GITHUB_API_URL}{path}", params=params, timeout=HTTP_TIMEOUT_SECONDS)
    response.raise_for_status()
    data: object = response.json()
    return data


def parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def get_window(request: Request | None) -> tuple[datetime, datetime]:
    """Return the [start, end) window of deploy times that this run covers."""
    header = request.headers.get(SCHEDULE_TIME_HEADER) if request is not None else None
    # Manual runs may omit the header; fall back to the current time.
    scheduled = parse_timestamp(header) if header else datetime.now(timezone.utc)
    end = scheduled.replace(minute=0, second=0, microsecond=0) - WINDOW_LAG
    return end - WINDOW, end


def find_success_time(session: requests.Session, deployment_id: int) -> datetime | None:
    statuses = github_get(session, f"/repos/{CHANGELOG_REPO}/deployments/{deployment_id}/statuses")
    if not isinstance(statuses, list):
        raise ValueError(f"Unexpected statuses response for deployment {deployment_id}")
    # A deployment that a newer one replaced also has a later "inactive"
    # status, so look for the success anywhere in its history.
    for status in statuses:
        if isinstance(status, dict) and status.get("state") == "success":
            created_at = status.get("created_at")
            if not isinstance(created_at, str):
                raise ValueError(f"Deployment {deployment_id} success status has no created_at")
            return parse_timestamp(created_at)
    return None


def find_deploys(session: requests.Session, start: datetime, end: datetime) -> tuple[Deploy, Deploy | None]:
    """Return the last production deploy that succeeded before `start`, and
    the last one that succeeded in [start, end), if any."""
    deployments = github_get(
        session,
        f"/repos/{CHANGELOG_REPO}/deployments",
        {"environment": PRODUCTION_ENVIRONMENT, "per_page": DEPLOYMENTS_PAGE_SIZE},
    )
    if not isinstance(deployments, list):
        raise ValueError("Unexpected deployments response")

    latest_in_window: Deploy | None = None
    # Deployments are listed newest first.
    for deployment in deployments:
        if not isinstance(deployment, dict):
            raise ValueError("Unexpected deployment in response")
        deployment_id = deployment.get("id")
        sha = deployment.get("sha")
        if not isinstance(deployment_id, int) or not isinstance(sha, str):
            raise ValueError("Deployment without an id or sha")
        creator = deployment.get("creator")
        login = creator.get("login") if isinstance(creator, dict) else None
        if login != TRUSTED_DEPLOYER:
            logging.warning("Ignoring deployment %s of %s created by %r", deployment_id, sha, login)
            continue
        succeeded_at = find_success_time(session, deployment_id)
        if succeeded_at is None or succeeded_at >= end:
            continue
        deploy = Deploy(sha=sha, succeeded_at=succeeded_at)
        if succeeded_at < start:
            return deploy, latest_in_window
        if latest_in_window is None or succeeded_at > latest_in_window.succeeded_at:
            latest_in_window = deploy

    raise RuntimeError(
        f"No production deploy before {start.isoformat()} in the last {DEPLOYMENTS_PAGE_SIZE} deployments"
    )


def ensure_on_production_branch(session: requests.Session, sha: str) -> None:
    """Raise unless `sha` is reachable from the production branch."""
    comparison = github_get(session, f"/repos/{CHANGELOG_REPO}/compare/{PRODUCTION_BRANCH}...{sha}")
    status = comparison.get("status") if isinstance(comparison, dict) else None
    # "identical" or "behind" means every commit in `sha` is already on the branch.
    if status not in ("identical", "behind"):
        raise RuntimeError(f"Deployed sha {sha} is not on {PRODUCTION_BRANCH} (status {status!r})")


def is_entry_file(path: str) -> bool:
    """Mirror sentry-changelog's rule for which files are entries."""
    name = posixpath.basename(path)
    return (
        posixpath.dirname(path) == CHANGELOG_DIR
        and name.endswith((".md", ".mdx"))
        and not name.startswith(("_", "."))
        and name.lower() != "readme.md"
    )


def find_added_entry_files(session: requests.Session, base: str, head: str) -> list[str]:
    comparison = github_get(session, f"/repos/{CHANGELOG_REPO}/compare/{base}...{head}")
    if not isinstance(comparison, dict) or not isinstance(files := comparison.get("files", []), list):
        raise ValueError(f"Unexpected compare response for {base}...{head}")
    added: list[str] = []
    for file in files:
        if not isinstance(file, dict):
            raise ValueError("Unexpected file in compare response")
        filename = file.get("filename")
        # Edits come back as "modified" and renames as "renamed"; neither is new.
        if file.get("status") == "added" and isinstance(filename, str) and is_entry_file(filename):
            added.append(filename)
    return sorted(added)


def to_date(value: object) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value).date()
    raise ValueError(f"Invalid date: {value!r}")


def optional_str(frontmatter: dict[object, object], key: str) -> str | None:
    value = frontmatter.get(key)
    if value is None or isinstance(value, str):
        return value
    raise ValueError(f'"{key}" must be a string')


def parse_entry(path: str, text: str) -> Entry:
    """Build an entry from a changelog file's YAML frontmatter."""
    match = FRONTMATTER_RE.match(text)
    if match is None:
        raise ValueError(f"{path} has no frontmatter")
    frontmatter: object = yaml.safe_load(match.group(1))
    if not isinstance(frontmatter, dict):
        raise ValueError(f"{path} frontmatter is not a mapping")

    title = optional_str(frontmatter, "title")
    if not title:
        raise ValueError(f"{path} has no title")
    filename = posixpath.basename(path)
    slug = optional_str(frontmatter, "slug") or filename.rsplit(".", 1)[0]
    if not SLUG_RE.fullmatch(slug):
        raise ValueError(f"{path} has an invalid slug: {slug!r}")
    published = frontmatter.get("date", frontmatter.get("publishedAt"))

    return Entry(
        path=path,
        title=title,
        description=optional_str(frontmatter, "summary") or "",
        link=f"{CHANGELOG_URL}/{slug}",
        published=to_date(published),
    )


def fetch_entry_text(session: requests.Session, sha: str, path: str) -> str:
    response = session.get(f"{GITHUB_RAW_URL}/{CHANGELOG_REPO}/{sha}/{path}", timeout=HTTP_TIMEOUT_SECONDS)
    response.raise_for_status()
    return response.text


def fetch_new_entries(start: datetime, end: datetime) -> list[Entry]:
    """Return the entries added by the production deploys that succeeded in [start, end)."""
    with build_github_session() as session:
        base, head = find_deploys(session, start, end)
        if head is None:
            logging.info("No production deploy succeeded between %s and %s", start, end)
            return []
        ensure_on_production_branch(session, head.sha)
        paths = find_added_entry_files(session, base.sha, head.sha)
        entries: list[Entry] = []
        for path in paths:
            # A failed read raises so the run is retried. A malformed file
            # won't parse on a retry either, so skip it and keep the others.
            text = fetch_entry_text(session, head.sha, path)
            try:
                entries.append(parse_entry(path, text))
            except (ValueError, yaml.YAMLError):
                logging.exception("Skipping malformed entry %s", path)
                sentry_sdk.capture_exception()

    logging.info("Deploys %s...%s added %d entries", base.sha, head.sha, len(entries))
    oldest = end.date() - MAX_ENTRY_AGE
    recent: list[Entry] = []
    for entry in entries:
        if entry.published < oldest:
            logging.warning("Skipping %s: dated %s, before %s", entry.path, entry.published, oldest)
        else:
            recent.append(entry)
    return sorted(recent, key=lambda entry: (entry.published, entry.path))


def main(request: Request | None) -> tuple[str, int]:
    start, end = get_window(request)
    # A failure here raises before anything is posted, so a retry is safe.
    entries = fetch_new_entries(start, end)

    if not entries:
        return "No updates found", 200

    oauth = OAuth1Session(
        sentrychangelog_twitter_consumer_key,
        client_secret=sentrychangelog_twitter_consumer_secret,
        resource_owner_key=sentrychangelog_twitter_access_token,
        resource_owner_secret=sentrychangelog_twitter_access_token_secret,
    )

    posted = 0
    errors = 0
    for entry in entries:
        message = validate_component({"title": entry.title, "description": entry.description, "link": entry.link})
        if not message:
            continue
        try:
            post_to_twitter(oauth, {"text": message})
            posted += 1
        except Exception:
            # Returning 200 keeps Cloud Scheduler from retrying and reposting
            # the entries that did go out; Sentry alerts on this one instead.
            errors += 1
            logging.exception("Failed to post tweet for: %s", entry.title)
            sentry_sdk.capture_exception()

    summary = f"Posted {posted} tweets, {errors} failed"
    if errors:
        logging.warning(summary)
    return summary, 200


if __name__ == "__main__":
    main(None)
