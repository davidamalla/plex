#!/usr/bin/env python3
"""
Plex Free Live TV – M3U + XMLTV generator (Solo España)
Repo: https://github.com
"""

import argparse
import gzip
import json
import logging
import os
import random
import re
import shutil
import time
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

OUTPUT_DIR          = "playlists"
CHANNELS_CACHE_FILE = "channels.json"
CACHE_MAX_AGE_HOURS = 24
MAX_WORKERS         = 6
EPG_DAYS            = 2
REQUEST_TIMEOUT     = 30

REPO_RAW_BASE = (
    "https://githubusercontent.com"
)

GEO_IPS = {
    "es": "88.26.241.248",
}

REGION_NAMES = {
    "es": "Spain",
}

BASE_HEADERS = {
    "Accept":              "application/json, text/plain, */*",
    "Accept-Language":     "en",
    "Connection":          "keep-alive",
    "Origin":              "https://plex.tv",
    "Referer":             "https://plex.tv/",
    "Sec-Fetch-Dest":      "empty",
    "Sec-Fetch-Mode":      "cors",
    "Sec-Fetch-Site":      "same-site",
    "User-Agent":          (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Safari/537.36"
    ),
    "sec-ch-ua":           '"Not A(Brand";v="8", "Chromium";v="132", "Google Chrome";v="132"',
    "sec-ch-ua-mobile":    "?0",
    "sec-ch-ua-platform":  '"Windows"',
}

BASE_PARAMS = {
    "X-Plex-Product":                  "Plex Web",
    "X-Plex-Version":                  "4.145.1",
    "X-Plex-Platform":                 "Chrome",
    "X-Plex-Platform-Version":         "132.0",
    "X-Plex-Features":                 "external-media,indirect-media,hub-style-list",
    "X-Plex-Model":                    "standalone",
    "X-Plex-Device":                   "Windows",
    "X-Plex-Device-Screen-Resolution": "1920x1080",
    "X-Plex-Provider-Version":         "7.2",
    "X-Plex-Text-Format":              "plain",
    "X-Plex-Language":                 "en",
}

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("plex-gen")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_session(retries: int = 3, backoff: float = 2.0) -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=retries,
        backoff_factor=backoff,
        status_forcelist=[429, 500, 502, 503, 504],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _new_client_id() -> str:
    return str(uuid.uuid4()).replace("-", "")


def _sanitize(text: str) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text or "")


def cleanup_output_dir():
    if os.path.exists(OUTPUT_DIR):
        logger.info("Cleaning %s …", OUTPUT_DIR)
        for name in os.listdir(OUTPUT_DIR):
            fp = os.path.join(OUTPUT_DIR, name)
            try:
                if os.path.isfile(fp) or os.path.islink(fp):
                    os.unlink(fp)
                elif os.path.isdir(fp):
                    shutil.rmtree(fp)
            except Exception as exc:
                logger.warning("Could not delete %s: %s", fp, exc)
    else:
        os.makedirs(OUTPUT_DIR)


def write_playlist(filename: str, content: str):
    if filename.endswith(".xml"):
        filepath = os.path.join(OUTPUT_DIR, filename + ".gz")
        with gzip.open(filepath, "wt", encoding="utf-8") as fh:
            fh.write(content)
        logger.info("Wrote playlists/%s.gz (%d bytes)", filename, os.path.getsize(filepath))
    else:
        filepath = os.path.join(OUTPUT_DIR, filename)
        with open(filepath, "w", encoding="utf-8") as fh:
            fh.write(content)
        logger.info("Wrote playlists/%s (%d bytes)", filename, len(content))


# ---------------------------------------------------------------------------
# channels.json cache
# ---------------------------------------------------------------------------

def _cache_is_fresh() -> bool:
    if not os.path.exists(CHANNELS_CACHE_FILE):
        return False
    age_seconds = time.time() - os.path.getmtime(CHANNELS_CACHE_FILE)
    return age_seconds < CACHE_MAX_AGE_HOURS * 3600


def load_channels_cache() -> dict | None:
    if not os.path.exists(CHANNELS_CACHE_FILE):
        return None
    try:
        with open(CHANNELS_CACHE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        total = sum(len(v) for v in data.get("channels", {}).values())
        logger.info(
            "Loaded channels.json – %d regions, %d channels",
            len(data.get("channels", {})),
            total,
        )
        return data.get("channels", {})
    except Exception as exc:
        logger.warning("Could not read channels.json: %s", exc)
        return None


def save_channels_cache(channels_by_region: dict):
    payload = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "channels":  channels_by_region,
    }
    with open(CHANNELS_CACHE_FILE, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
    logger.info("Saved channels.json – %d regions", len(channels_by_region))


# ---------------------------------------------------------------------------
# Plex token
# ---------------------------------------------------------------------------

def get_anonymous_token(region: str = "es") -> tuple[str | None, str | None]:
    client_id = _new_client_id()
    headers   = {**BASE_HEADERS, "X-Forwarded-For": GEO_IPS.get(region, GEO_IPS["es"])}
    params    = {**BASE_PARAMS, "X-Plex-Client-Identifier": client_id}

    session = _make_session()
    for attempt in range(4):
        try:
            resp = session.post(
                "https://plex.tv",
                headers=headers,
                params=params,
                timeout=15,
            )
            if resp.status_code == 429:
                wait = (2 ** attempt) * 10 + random.uniform(0, 5)
                logger.warning("429 on token (attempt %d) – waiting %.0fs", attempt + 1, wait)
                time.sleep(wait)
                continue

            if resp.status_code not in (200, 201):
                logger.warning("Token HTTP %d (%s)", resp.status_code, region)
                time.sleep(5)
                continue

            content_type = resp.headers.get("Content-Type", "")
            token = None

            if "json" in content_type:
                try:
                    token = resp.json().get("authToken")
                except ValueError:
                    pass
            elif "xml" in content_type:
                try:
                    token = ET.fromstring(resp.text).attrib.get("authToken")
                except ET.ParseError:
                    logger.warning("Token attempt %d failed (%s): XML parse error", attempt + 1, region)
                    time.sleep(5)
                    continue
            else:
                try:
                    token = resp.json().get("authToken")
                except ValueError:
                    try:
                        token = ET.fromstring(resp.text).attrib.get("authToken")
                    except ET.ParseError:
                        logger.warning("Token attempt %d failed (%s): unrecognized body", attempt + 1, region)
                        time.sleep(5)
                        continue

            if token:
                logger.info("Token OK for region=%s", region)
                return token, client_id

            logger.warning("Token attempt %d failed (%s): no authToken", attempt + 1, region)
            time.sleep(5)
        except Exception as exc:
            logger.warning("Token attempt %d failed (%s): %s", attempt + 1, region, exc)
            time.sleep(5)

    session.close()
    logger.error("Could not get token for region=%s", region)
    return None, None


# ---------------------------------------------------------------------------
# Channel discovery
# ---------------------------------------------------------------------------

def _fetch_genres(token: str, client_id: str, ip: str) -> dict[str, str]:
    headers = {**BASE_HEADERS, "X-Forwarded-For": ip}
    params  = {**BASE_PARAMS, "X-Plex-Token": token, "X-Plex-Client-Identifier": client_id}
    session = _make_session()
    try:
        resp = session.get("https://plex.tv", headers=headers, params=params, timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            logger.warning("Genre API HTTP %d", resp.status_code)
            return {}
        genres: dict[str, str] = {}
        for feature in resp.json().get("MediaProvider", {}).get("Feature", []):
            if "GridChannelFilter" in feature:
                for g in feature["GridChannelFilter"]:
                    genres[g["identifier"]] = g["title"]
                break
        logger.info("  %d genre slugs found", len(genres))
        return genres
    except Exception as exc:
        logger.warning("Genre fetch error: %s", exc)
        return {}
    finally:
        session.close()


def _fetch_channels_for_genre(genre_slug: str, token: str, client_id: str, ip: str) -> list[dict]:

