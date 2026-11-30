import asyncio
import copy
import os

import yaml

SETTINGS_PATH = os.path.join(os.environ.get("DATA_DIR", "/data"), "settings.yaml")

DEFAULT_SETTINGS = {
    "prowlarr": {
        "url": "",
        "api_key": "",
        # Indexer tag names; indexers carrying any of them are searched. Empty
        # means search every indexer.
        "tags": ["books"],
    },
    "downloaders": [],
    "audiobookshelf": {
        "url": "",
        "api_key": "",
        "library_id": [],
    },
    "hardcover": {
        "api_key": "",
        "preferred_language": "English",
    },
    "notifications": {
        "urls": "",
        "batch_window": 60,
    },
    "general": {
        "output_dir": "/output",
        "separate_type_dirs": True,
        "audiobook_prefix": "",
        "ebook_prefix": "",
        "merge_multifile_audiobooks": False,
        "public_url": "",
        "allowed_audiobook_formats": ["m4b", "mp3", "flac"],
        "allowed_ebook_formats": ["epub", "pdf", "mobi", "azw3"],
    },
    "schedule": {
        "library_sync": "0 2 * * *",
        "cache_refresh": "0 3 * * *",
        # An RSS watch wants to be frequent — the window for catching a fresh
        # post is short, and one feed call now replaces one search per wanted
        # title, so this is cheaper than the 6-hourly bulk search it replaced.
        # *arrs use 15-60 minutes. A blank entry still means disabled (ath-w03).
        "auto_search": "*/30 * * * *",
    },
    "auto_search": {
        # With no periodic bulk search, this is the only targeted search a new
        # request ever gets — off means the request is never actively looked for,
        # only passively watched. Hence the default flip (ath-vdd).
        "search_on_request": True,
        "min_seeders": 1,
        "min_feed_relevance": 85,
        # Start watching this many days before a book is due: releases reach the
        # indexers weeks ahead of publication, and the feed window is short
        # (ath-vdd).
        "watch_lead_days": 7,
        "ranking": [
            {"criterion": "format",  "enabled": True},
            {"criterion": "seeders", "enabled": True},
            {"criterion": "size",    "enabled": True,  "prefer": "larger"},
            {"criterion": "age",              "enabled": False, "prefer": "newer"},
            {"criterion": "indexer_priority", "enabled": False},
        ],
    },
    "auth": {
        "form_enabled": False,
        "oidc_enabled": False,
        "session_secret": "",
        "session_days": 30,
        "oidc_provider_url": "",
        "oidc_client_id": "",
        "oidc_client_secret": "",
        "oidc_scopes": "openid email profile",
    },
}

_settings_lock = asyncio.Lock()



def _deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


async def get_settings() -> dict:
    async with _settings_lock:
        try:
            with open(SETTINGS_PATH) as f:
                on_disk = yaml.safe_load(f) or {}
        except FileNotFoundError:
            on_disk = {}
        return _deep_merge(DEFAULT_SETTINGS, on_disk)


async def save_settings(partial: dict) -> None:
    async with _settings_lock:
        try:
            with open(SETTINGS_PATH) as f:
                current = yaml.safe_load(f) or {}
        except FileNotFoundError:
            current = {}

        merged = _deep_merge(current, partial)
        tmp_path = SETTINGS_PATH + ".tmp"
        with open(tmp_path, "w") as f:
            yaml.dump(merged, f, default_flow_style=False, allow_unicode=True)
        os.replace(tmp_path, SETTINGS_PATH)
