#!/usr/bin/env python3
"""
Instagram Saves → Notion Sync

Fetches saved posts from Instagram's web API and syncs new ones
to a Notion database. Designed to run 1-2x daily via launchd.

Uses Instagram's web REST API (same as the browser) rather than
the mobile/private API, so a web session cookie is sufficient.
"""

import json
import base64
import os
import sys
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from notion_client import Client as NotionClient

# Paths
SCRIPT_DIR = Path(__file__).parent
CONFIG_FILE = SCRIPT_DIR / "config.json"
STATE_FILE = SCRIPT_DIR / "state.json"
LOG_FILE = SCRIPT_DIR / "sync.log"

# Instagram web API constants
IG_BASE = "https://www.instagram.com"
IG_APP_ID = "936619743392459"
IG_TIMEOUT = 30  # seconds per HTTP request; a hung request should not stall a scheduled run
IG_FEED_ATTEMPTS = 3

# Logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger(__name__)


# Environment variable fallback (used by the GitHub Actions cloud sync,
# where there is no config.json). Each maps to the same-named config key.
ENV_KEYS = {
    "ig_session_id": "IG_SESSION_ID",
    "ig_csrftoken": "IG_CSRFTOKEN",
    "ig_user_id": "IG_USER_ID",
    "notion_token": "NOTION_TOKEN",
    "notion_database_id": "NOTION_DATABASE_ID",
}


def _clean(config):
    """Strip stray whitespace/newlines that sneak in when values are pasted."""
    return {k: (v.strip() if isinstance(v, str) else v) for k, v in config.items()}


def load_config():
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE) as f:
            return _clean(json.load(f))

    config = {key: os.environ.get(env, "") for key, env in ENV_KEYS.items()}
    config = _clean(config)
    missing = [env for key, env in ENV_KEYS.items() if not config[key]]
    if missing:
        log.error(f"Config file not found: {CONFIG_FILE}")
        log.error("Copy config.example.json to config.json and fill in your credentials,")
        log.error(f"or set environment variables: {', '.join(ENV_KEYS.values())}")
        log.error(f"Missing: {', '.join(missing)}")
        sys.exit(1)

    raw_filter = os.environ.get("COLLECTIONS_FILTER", "").strip()
    try:
        config["collections_filter"] = json.loads(raw_filter) if raw_filter else []
    except json.JSONDecodeError:
        log.error('COLLECTIONS_FILTER must be a JSON array, e.g. ["Inspo","Tools"]')
        sys.exit(1)
    raw_ids = os.environ.get("COLLECTION_IDS", "").strip()
    try:
        config["collection_ids"] = json.loads(raw_ids) if raw_ids else {}
    except json.JSONDecodeError:
        log.error('COLLECTION_IDS must be a JSON object, e.g. {"Inspo": "1784...", "Tools": "1790..."}')
        sys.exit(1)
    log.info("Loaded config from environment variables")
    return config


def load_state():
    if STATE_FILE.exists():
        with open(STATE_FILE) as f:
            return json.load(f)
    return {"synced_media_ids": [], "last_sync": None}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def make_ig_session(config):
    """Create a requests session with Instagram web API headers."""
    session = requests.Session()
    session.cookies.set("sessionid", config["ig_session_id"], domain=".instagram.com")
    session.cookies.set("csrftoken", config["ig_csrftoken"], domain=".instagram.com")
    session.cookies.set("ds_user_id", config.get("ig_user_id", ""), domain=".instagram.com")
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "X-CSRFToken": config["ig_csrftoken"],
        "X-IG-App-ID": IG_APP_ID,
        "X-Requested-With": "XMLHttpRequest",
        "Referer": "https://www.instagram.com/",
        "Accept": "*/*",
    })
    return session


def make_ig_mobile_session(config):
    """Create a mobile feed session from the same account's existing cookies."""
    user_id = str(config.get("ig_user_id", ""))
    session_id = config["ig_session_id"]
    if not user_id or not session_id:
        raise ValueError("Instagram user ID and session ID are required for the mobile feed")
    token_data = json.dumps({"ds_user_id": user_id, "sessionid": session_id}, separators=(",", ":"))
    token = base64.b64encode(token_data.encode()).decode()
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Instagram 361.0.0.35.82 (iPad13,8; iOS 18_0; en_US; en-US; scale=2.00; 2048x2732; 674117118) AppleWebKit/420+",
        "x-ig-app-id": "124024574287414",
        "x-ig-capabilities": "36r/F/8=",
        "x-ig-connection-type": "WiFi",
        "x-ig-app-locale": "en-US",
        "x-ig-device-locale": "en-US",
        "x-ig-www-claim": "0",
        "ig-intended-user-id": user_id,
        "ig-u-ds-user-id": user_id,
        "authorization": f"Bearer IGT:2:{token}",
    })
    return session


def test_session(session):
    """Verify the Instagram web session before any Notion access."""
    resp = session.get(f"{IG_BASE}/api/v1/accounts/edit/web_form_data/", timeout=IG_TIMEOUT)
    # Never log the URL, headers, response body, or exception from the JSON parser.
    path = resp.url.split("?", 1)[0].lower()
    if any(marker in path for marker in ("/challenge", "/checkpoint")):
        raise RuntimeError("Instagram web sign-in check: verification requested.")
    if resp.status_code == 401 or "/accounts/login" in path:
        raise RuntimeError("Instagram web sign-in check: login required.")
    if resp.status_code == 403:
        raise RuntimeError("Instagram web sign-in check: access refused (HTTP 403).")
    if resp.status_code == 429:
        raise RuntimeError("Instagram web sign-in check: rate limited (HTTP 429).")
    if resp.status_code != 200:
        raise RuntimeError(f"Instagram web sign-in check: unexpected HTTP {resp.status_code}.")

    try:
        data = resp.json()
    except ValueError:
        media_type = resp.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        kind = {"text/html": "HTML", "application/json": "invalid JSON"}.get(media_type, "non-JSON content")
        raise RuntimeError(f"Instagram web sign-in check: unexpected {kind} (HTTP 200).") from None

    if isinstance(data, dict):
        message = data.get("message")
        if message in ("challenge_required", "checkpoint_required"):
            raise RuntimeError("Instagram web sign-in check: verification requested.")
        if message == "login_required" or data.get("require_login"):
            raise RuntimeError("Instagram web sign-in check: login required.")
        form = data.get("form_data")
        if isinstance(form, dict):
            username = form.get("username")
            if isinstance(username, str) and username.strip():
                return username
    raise RuntimeError("Instagram web sign-in check: unexpected account response (HTTP 200).")


class UnexpectedInstagramResponse(RuntimeError):
    """Instagram sent an unexpected web response instead of a saved feed."""


def fetch_saved_page(session, params, page, base_url=IG_BASE):
    """Fetch a feed page without treating an HTML login or error as JSON.

    A successful account check does not guarantee the saved feed accepts the
    session. Never log response bodies or query strings: they can contain
    private account data. Only retry transient statuses and malformed bodies.
    """
    endpoint = f"{base_url}/api/v1/feed/saved/posts/"
    for attempt in range(1, IG_FEED_ATTEMPTS + 1):
        try:
            resp = session.get(endpoint, params=params, timeout=IG_TIMEOUT)
        except requests.RequestException as exc:
            if attempt == IG_FEED_ATTEMPTS:
                raise RuntimeError(f"Instagram saved feed request failed on page {page}; check connectivity.") from exc
            log.warning("Instagram saved feed request failed; retrying (%s/%s)", attempt, IG_FEED_ATTEMPTS)
            time.sleep(attempt * 2)
            continue

        # Redirects are followed by requests. A login/challenge landing page
        # can therefore have status 200 and must be checked before JSON parsing.
        final_path = resp.url.split("?", 1)[0].lower()
        if resp.status_code in (401, 403) or any(
            marker in final_path for marker in ("/accounts/login", "/challenge/", "/checkpoint/")
        ):
            raise RuntimeError(
                "Instagram rejected the saved-feed session or requested verification. "
                "Sign in to Instagram in your browser, complete any verification, "
                "and refresh the session cookies in the sync configuration."
            )

        if resp.status_code == 429 or 500 <= resp.status_code < 600:
            if attempt < IG_FEED_ATTEMPTS:
                log.warning("Instagram saved feed returned HTTP %s; retrying (%s/%s)", resp.status_code, attempt, IG_FEED_ATTEMPTS)
                time.sleep(attempt * 2)
                continue
            raise RuntimeError(f"Instagram saved feed returned HTTP {resp.status_code} after {attempt} attempts; try again later.")

        if resp.status_code != 200:
            raise RuntimeError(f"Instagram saved feed returned HTTP {resp.status_code} on page {page}; the endpoint or session may have changed.")

        try:
            data = resp.json()
        except ValueError as exc:
            if attempt < IG_FEED_ATTEMPTS:
                log.warning("Instagram saved feed returned non-JSON content; retrying (%s/%s)", attempt, IG_FEED_ATTEMPTS)
                time.sleep(attempt * 2)
                continue
            content_type = resp.headers.get("Content-Type", "unknown").split(";", 1)[0]
            body = resp.text.lower()
            hints = []
            if any(marker in body for marker in ("login_required", "log in to instagram", "accounts/login")):
                hints.append("login markers")
            if any(marker in body for marker in ("challenge_required", "/challenge/", "/checkpoint/")):
                hints.append("verification markers")
            if "<html" in body or "<!doctype html" in body:
                hints.append("HTML document")
            if final_path.rstrip("/") == endpoint.lower().rstrip("/"):
                hints.append("saved-feed URL unchanged")
            else:
                hints.append("redirected to another URL")
            log.info("Instagram response indicators: %s", ", ".join(hints))
            raise UnexpectedInstagramResponse(
                f"Instagram saved feed returned non-JSON content (HTTP 200, {content_type}) "
                f"after {attempt} attempts. The session may have expired, Instagram may "
                "require verification, or the endpoint may have changed. Check Instagram "
                "in a browser and refresh the sync's cookies if needed."
            ) from exc

        if isinstance(data, dict) and (data.get("message") in ("login_required", "challenge_required") or data.get("require_login")):
            raise RuntimeError("Instagram requires login or verification for the saved feed; refresh the sync's session cookies after signing in.")
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise RuntimeError("Instagram saved feed returned an unexpected JSON response; check the session and endpoint.")
        return data


def fetch_saved_posts(session, known_ids=None, max_pages=200, mobile_session=None):
    """Fetch saved posts using Instagram's web REST API.

    Instagram returns saves newest-first. When known_ids is given, stop as
    soon as a full page contains nothing new: everything older is already
    synced, so a routine daily run only fetches the first page or two.
    """
    all_items = []
    max_id = None
    known_ids = known_ids or set()
    base_url = IG_BASE

    for page in range(max_pages):
        params = {"count": "50"}
        if max_id:
            params["max_id"] = max_id

        try:
            data = fetch_saved_page(session, params, page + 1, base_url)
        except UnexpectedInstagramResponse:
            if mobile_session is None or base_url != IG_BASE:
                raise
            log.warning("Web saved feed returned a non-JSON page; trying Instagram's mobile feed")
            session = mobile_session
            base_url = "https://i.instagram.com"
            data = fetch_saved_page(session, params, page + 1, base_url)
        items = data.get("items", [])
        all_items.extend(items)
        log.info(f"  Page {page + 1}: {len(items)} items (total: {len(all_items)})")

        if not data.get("more_available", False):
            break

        if known_ids and items:
            page_ids = {
                str(item.get("media", item).get("pk", item.get("media", item).get("id", "")))
                for item in items
            }
            if page_ids <= known_ids:
                log.info("  Reached posts already in Notion; stopping pagination")
                break

        max_id = data.get("next_max_id")
        if not max_id:
            break

        time.sleep(1)  # Rate limit courtesy

    return all_items


def fetch_collection_map(session, config=None):
    """Return a collection ID -> name mapping.

    Instagram removed /api/v1/collections/list/ from the web API (it now
    returns 404), so the reliable source is the "collection_ids" mapping
    in config.json / COLLECTION_IDS, discovered with --discover-collections.
    The API call is still attempted as a best-effort refresh on top.
    """
    config = config or {}
    coll_map = {str(cid): name for name, cid in (config.get("collection_ids") or {}).items()}
    params = {
        "collection_types": '["ALL_MEDIA_AUTO_COLLECTION","PRODUCT_AUTO_COLLECTION","MEDIA"]',
        "get_cover_media_lists": "true",
        "include_public_only": "0",
    }
    resp = session.get(f"{IG_BASE}/api/v1/collections/list/", params=params, timeout=IG_TIMEOUT)
    if resp.status_code != 200:
        if coll_map:
            log.info(f"Collections API unavailable (HTTP {resp.status_code}); using {len(coll_map)} configured collection ids")
        else:
            log.warning(f"Collections API unavailable (HTTP {resp.status_code}) and no collection_ids configured; "
                        "Collection will be left empty. Run sync.py --discover-collections to fix.")
        return coll_map
    data = resp.json()
    for item in data.get("items", []):
        cid = str(item.get("collection_id", ""))
        cname = item.get("collection_name", "")
        if cid and cname:
            coll_map[cid] = cname
    return coll_map


def get_collection_names(media, collection_map):
    """Get collection names for a media item using saved_collection_ids."""
    coll_ids = media.get("saved_collection_ids", [])
    return [collection_map[str(cid)] for cid in coll_ids if str(cid) in collection_map]


def get_media_type(media):
    """Determine the content type from a media dict."""
    media_type = media.get("media_type", 1)
    product_type = media.get("product_type", "")

    if media_type == 8:
        return "Carousel"
    elif media_type == 2:
        if product_type == "clips":
            return "Reel"
        elif product_type == "igtv":
            return "IGTV"
        return "Reel"
    return "Post"


def get_media_url(media):
    """Build the Instagram URL for a media item."""
    code = media.get("code", "")
    media_type = get_media_type(media)
    if media_type == "Reel":
        return f"https://www.instagram.com/reel/{code}/"
    return f"https://www.instagram.com/p/{code}/"


def get_media_author(media):
    """Extract username from media dict."""
    user = media.get("user", {})
    return user.get("username", "unknown")


def get_media_caption(media):
    """Extract caption text from media dict."""
    caption = media.get("caption")
    if caption and isinstance(caption, dict):
        text = caption.get("text") or ""
    elif isinstance(caption, str):
        text = caption
    else:
        return ""
    return text[:1900]


def resolve_data_source_id(notion, database_id):
    """Return the data source id behind a database (Notion API 2025-09-03)."""
    db = notion.databases.retrieve(database_id=database_id)
    sources = db.get("data_sources") or []
    if not sources:
        log.error("Notion database has no data sources. Is the integration connected to it?")
        sys.exit(1)
    return sources[0]["id"]


def fetch_notion_media_ids(notion, data_source_id):
    """Read every Media ID already in the Notion database.

    This makes the sync safe to run from more than one machine (the Mac
    schedule and the cloud schedule) without creating duplicate pages.
    """
    ids = set()
    cursor = None
    while True:
        kwargs = {"data_source_id": data_source_id, "page_size": 100}
        if cursor:
            kwargs["start_cursor"] = cursor
        resp = notion.data_sources.query(**kwargs)
        for page in resp.get("results", []):
            rich = page.get("properties", {}).get("Media ID", {}).get("rich_text", [])
            text = "".join(part.get("plain_text", "") for part in rich).strip()
            if text:
                ids.add(text)
        if not resp.get("has_more"):
            break
        cursor = resp.get("next_cursor")
    return ids


def add_to_notion(notion, data_source_id, media, collection_name=None):
    """Create a new page in the Notion database for a saved post."""
    media_type = get_media_type(media)
    url = get_media_url(media)
    author = get_media_author(media)
    caption = get_media_caption(media)
    media_id = str(media.get("pk", media.get("id", "")))
    code = media.get("code", "")
    name = f"@{author}/{code}"
    now = datetime.now(timezone.utc).isoformat()

    properties = {
        "Name": {"title": [{"text": {"content": name}}]},
        "URL": {"url": url},
        "Type": {"select": {"name": media_type}},
        "Author": {"rich_text": [{"text": {"content": author}}]},
        "Status": {"select": {"name": "New"}},
        "Media ID": {"rich_text": [{"text": {"content": media_id}}]},
        "Saved": {"date": {"start": now}},
    }

    if caption:
        properties["Caption"] = {
            "rich_text": [{"text": {"content": caption}}]
        }

    if collection_name:
        properties["Collection"] = {
            "select": {"name": collection_name}
        }

    notion.pages.create(parent={"data_source_id": data_source_id}, properties=properties)


def sync():
    """Main sync: fetch Instagram saves → push new ones to Notion."""
    config = load_config()
    state = load_state()
    synced_ids = set(state.get("synced_media_ids", []))

    log.info("=" * 50)
    log.info("Instagram Saves → Notion Sync")
    log.info("=" * 50)

    # Create Instagram web session
    session = make_ig_session(config)

    # Test session
    username = test_session(session)
    if not username:
        log.error("Instagram session is invalid or expired.")
        log.error("Update ig_session_id and ig_csrftoken in config.json.")
        log.error("Get fresh values from Chrome DevTools → Application → Cookies → instagram.com")
        sys.exit(1)
    log.info(f"Logged in as @{username}")

    # Connect to Notion and learn what is already there
    notion = NotionClient(auth=config["notion_token"])
    database_id = config["notion_database_id"]
    data_source_id = resolve_data_source_id(notion, database_id)
    try:
        notion_ids = fetch_notion_media_ids(notion, data_source_id)
    except Exception as e:
        log.error(f"Could not read existing posts from Notion: {e}")
        log.error("Check notion_token and that the integration is connected to the database.")
        sys.exit(1)
    log.info(f"Notion already holds {len(notion_ids)} posts; local state knows {len(synced_ids)}")
    synced_ids |= notion_ids

    # Build collection filter
    filter_names = config.get("collections_filter", [])
    collection_map = fetch_collection_map(session, config)
    target_ids = None  # None = sync all

    if filter_names:
        # Resolve collection names to IDs
        name_to_id = {name: cid for cid, name in collection_map.items()}
        target_ids = set()
        for name in filter_names:
            if name in name_to_id:
                target_ids.add(name_to_id[name])
                log.info(f"Filtering to collection: {name} (id: {name_to_id[name]})")
            else:
                log.warning(f"Collection not found: '{name}' - available: {list(name_to_id.keys())}")
        if not target_ids:
            log.error("No matching collections found. Check collections_filter in config.json.")
            sys.exit(1)

    # Fetch saved posts. A normal run stops at the first page that is fully
    # synced. FULL_SYNC=1 walks the whole list, which is needed to finish a
    # backfill that was interrupted part-way through.
    full_sync = os.environ.get("FULL_SYNC", "").strip().lower() in ("1", "true", "yes")
    if full_sync:
        log.info("Fetching saved posts (full walk, FULL_SYNC set)...")
        all_items = fetch_saved_posts(session, mobile_session=make_ig_mobile_session(config))
    else:
        log.info("Fetching saved posts...")
        all_items = fetch_saved_posts(session, known_ids=synced_ids, mobile_session=make_ig_mobile_session(config))
    log.info(f"Total saved items: {len(all_items)}")

    new_count = 0
    skipped = 0
    errors = 0

    for item in all_items:
        media = item.get("media", item)
        media_id = str(media.get("pk", media.get("id", "")))
        if not media_id or media_id in synced_ids:
            continue

        # Filter by collection if configured
        if target_ids is not None:
            media_coll_ids = {str(cid) for cid in media.get("saved_collection_ids", [])}
            matched_ids = media_coll_ids & target_ids
            if not matched_ids:
                skipped += 1
                continue
            # Use first matched collection name
            coll_name = collection_map.get(next(iter(matched_ids)), "")
        else:
            # No filter - include collection names if available
            names = get_collection_names(media, collection_map)
            coll_name = ", ".join(names) if names else None

        try:
            add_to_notion(notion, data_source_id, media, coll_name)
            synced_ids.add(media_id)
            new_count += 1
            log.info(
                f"  + @{get_media_author(media)}/{media.get('code', '?')} "
                f"({get_media_type(media)}) → {coll_name or 'uncategorized'}"
            )
        except Exception as e:
            log.error(f"  Failed to sync {media.get('code', '?')}: {e}")
            errors += 1

    # Update state
    state["synced_media_ids"] = list(synced_ids)
    state["last_sync"] = datetime.now(timezone.utc).isoformat()
    state["total_synced"] = len(synced_ids)
    save_state(state)

    log.info("-" * 50)
    log.info(f"Sync results: {new_count} new | {skipped} skipped | {len(synced_ids)} total | {errors} errors")
    if errors:
        raise RuntimeError(f"{errors} Notion page(s) failed to sync; run a full sync after resolving the errors to recover missed saves.")
    log.info("Next sync: run this script again or wait for scheduled run")
    return new_count


def discover_collections():
    """Print the distinct collection IDs found in the saved feed.

    Instagram no longer lists collections through the web API, so this is
    how to find the ids: run it, match the sample authors to the collection
    names in the Instagram app, then add the mapping to config.json under
    "collection_ids" (or the COLLECTION_IDS repository variable).
    """
    config = load_config()
    session = make_ig_session(config)
    username = test_session(session)
    if not username:
        log.error("Instagram session is invalid or expired.")
        sys.exit(1)
    log.info(f"Logged in as @{username}")
    log.info("Scanning the newest saved posts for collection ids...")

    items = fetch_saved_posts(session, max_pages=10, mobile_session=make_ig_mobile_session(config))
    collections = {}
    for item in items:
        media = item.get("media", item)
        author = media.get("user", {}).get("username", "?")
        for cid in media.get("saved_collection_ids", []):
            collections.setdefault(str(cid), []).append(author)

    if not collections:
        log.info("No collections found in the newest saves; they may all be uncategorised.")
        return
    log.info(f"Found {len(collections)} collection id(s):")
    for cid, authors in sorted(collections.items(), key=lambda kv: -len(kv[1])):
        sample = ", ".join(f"@{a}" for a in authors[:3])
        log.info(f'  "{cid}"  ({len(authors)} saves, e.g. {sample})')
    log.info("Match each id to a collection name in the Instagram app, then add")
    log.info('{"collection_ids": {"Your Name": "id"}} to config.json, or set the')
    log.info("COLLECTION_IDS repository variable to that JSON object for the cloud sync.")


if __name__ == "__main__":
    try:
        if "--discover-collections" in sys.argv:
            discover_collections()
        else:
            sync()
    except KeyboardInterrupt:
        log.info("\nSync cancelled.")
    except Exception as e:
        log.error(f"Sync failed: {e}")
        sys.exit(1)
