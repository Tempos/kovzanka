import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import Request

SUPPORTED_LOCALES: tuple[str, ...] = ("uk", "en")
DEFAULT_LOCALE: str = "uk"
LOCALE_COOKIE_NAME: str = "kovzanka_lang"
LOCALES_DIR: Path = Path(__file__).resolve().parent.parent / "locales"


def normalize_locale(value: str | None) -> str | None:
    if not value:
        return None
    # e.g. "en-US,en;q=0.9,uk;q=0.8" -> first primary subtag in SUPPORTED_LOCALES
    for part in value.split(","):
        tag = part.split(";", 1)[0].strip().lower()
        if not tag:
            continue
        if tag in SUPPORTED_LOCALES:
            return tag
        primary = tag.split("-", 1)[0]
        if primary in SUPPORTED_LOCALES:
            return primary
    return None


@lru_cache(maxsize=16)
def load_catalog(locale: str) -> dict[str, Any]:
    resolved = locale if locale in SUPPORTED_LOCALES else DEFAULT_LOCALE
    path = LOCALES_DIR / f"{resolved}.json"
    if not path.exists():
        path = LOCALES_DIR / f"{DEFAULT_LOCALE}.json"
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def resolve_locale(request: Request) -> str:
    if from_query := normalize_locale(request.query_params.get("lang")):
        return from_query
    if from_cookie := normalize_locale(request.cookies.get(LOCALE_COOKIE_NAME)):
        return from_cookie
    if from_header := normalize_locale(request.headers.get("accept-language")):
        return from_header
    return DEFAULT_LOCALE


def t(key: str, locale: str | None = None, **kwargs: Any) -> str:
    catalog = load_catalog(locale or DEFAULT_LOCALE)
    current: Any = catalog
    for segment in key.split("."):
        if isinstance(current, dict) and segment in current:
            current = current[segment]
        else:
            current = None
            break

    if not isinstance(current, str) and (locale or DEFAULT_LOCALE) != DEFAULT_LOCALE:
        fallback: Any = load_catalog(DEFAULT_LOCALE)
        for segment in key.split("."):
            if isinstance(fallback, dict) and segment in fallback:
                fallback = fallback[segment]
            else:
                fallback = None
                break
        current = fallback if isinstance(fallback, str) else key
    elif not isinstance(current, str):
        current = key

    if kwargs:
        try:
            return current.format(**kwargs)
        except (KeyError, ValueError):
            return current
    return current
