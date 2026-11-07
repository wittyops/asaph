"""Metadata and art resolution — embedded tags first, then on-demand
AcoustID/MusicBrainz/Cover-Art-Archive API calls. No local mirror, no
standing cache service (spec C1) — every lookup is a direct, timeout-bounded
HTTP call, acceptable because this runs in ephemeral workers, not inline in
Asaph.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass

import requests

ACOUSTID_API_KEY = os.environ.get("ACOUSTID_API_KEY", "")  # nosemgrep
ACOUSTID_MATCH_THRESHOLD = 0.85
HTTP_TIMEOUT_S = 10


@dataclass
class ResolvedMeta:
    artist: str
    album: str
    title: str
    release_type: str  # album | ep | single | non-album | ambiguous
    source: str         # embedded | acoustid | musicbrainz | ambiguous


def resolve_metadata(tags: dict, fingerprint: str | None) -> ResolvedMeta:
    artist = (tags.get("artist") or "").strip()
    album = (tags.get("album") or "").strip()
    title = (tags.get("title") or "").strip()

    if title and artist:
        release_type = "album" if album else "non-album"
        return ResolvedMeta(artist, album, title, release_type, "embedded")

    if fingerprint:
        # Caller resolves the fingerprint via acoustid_lookup() and
        # musicbrainz_release_type() separately, then calls this again with
        # the embedded-tag shape filled in from those results. This function
        # stays a pure classifier over whatever tags it's given.
        pass

    return ResolvedMeta(artist, album, title, "ambiguous", "ambiguous")


def _acoustid_api_call(fingerprint: str, duration: float) -> dict:
    r = requests.get(
        "https://api.acoustid.org/v2/lookup",
        params={
            "client": ACOUSTID_API_KEY,
            "fingerprint": fingerprint,
            "duration": int(duration),
            "meta": "recordings",
        },
        timeout=HTTP_TIMEOUT_S,
    )
    r.raise_for_status()
    return r.json()


def acoustid_lookup(fingerprint: str, duration: float) -> str | None:
    """Returns a MusicBrainz recording ID on a confident match, else None.
    A miss is a normal, expected outcome for underground/indie material
    (spec C2) — not an error."""
    try:
        data = _acoustid_api_call(fingerprint, duration)
    except Exception:
        return None
    best_score = 0.0
    best_recording_id = None
    for result in data.get("results", []):
        score = result.get("score", 0.0)
        recordings = result.get("recordings", [])
        if score > best_score and recordings:
            best_score = score
            best_recording_id = recordings[0].get("id")
    if best_score >= ACOUSTID_MATCH_THRESHOLD:
        return best_recording_id
    return None


def _cover_art_api_call(mb_release_id: str) -> bytes:
    r = requests.get(
        f"https://coverartarchive.org/release/{mb_release_id}/front",
        timeout=HTTP_TIMEOUT_S,
    )
    r.raise_for_status()
    return r.content


def fetch_cover_art(mb_release_id: str | None) -> bytes | None:
    if not mb_release_id:
        return None
    try:
        return _cover_art_api_call(mb_release_id)
    except Exception:
        return None


MUSICBRAINZ_USER_AGENT = "Asaph/2.0.0 (wittycomp-lab curator)"


MUSICBRAINZ_MAX_RETRIES = 3
MUSICBRAINZ_RETRY_BACKOFF_S = 2.0


def _musicbrainz_release_search_call(artist: str, album: str) -> dict:
    """Direct MusicBrainz release search (ws/2/release, fmt=json). Each
    result's "media" array already carries a track-count per medium
    (no separate release-detail fetch needed), so this one call is
    enough to get an album's total track count on demand.

    MusicBrainz enforces a ~1 req/sec rate limit and returns 503 (or,
    less often, 429) when exceeded -- confirmed live 2026-10-30: two
    calls a few seconds apart from separate processes was enough to
    trip it. usenet_poll.py's 5-minute cycle calls this once per
    'searching' row in a tight loop with no pacing between rows, so
    with 2+ rows pending this hit on every real cycle, not just under
    load. Retries a bounded number of times on 429/503, honoring the
    server's Retry-After header when present (falling back to a fixed
    backoff otherwise), before giving up and letting the error
    propagate -- callers already treat a genuine API failure here as
    a real error, not the ambiguous/not-found case, so a persistent
    outage still surfaces correctly after retries exhaust."""
    artist_escaped = artist.replace('"', '\\"')
    album_escaped = album.replace('"', '\\"')
    query = f'artist:"{artist_escaped}" AND release:"{album_escaped}"'

    backoff_s = MUSICBRAINZ_RETRY_BACKOFF_S
    last_exc = requests.exceptions.HTTPError("MusicBrainz rate-limited (no attempts made)")
    for attempt in range(MUSICBRAINZ_MAX_RETRIES):
        if attempt > 0:
            time.sleep(backoff_s)
        r = requests.get(
            "https://musicbrainz.org/ws/2/release/",
            params={"query": query, "fmt": "json"},
            headers={"User-Agent": MUSICBRAINZ_USER_AGENT},
            timeout=HTTP_TIMEOUT_S,
        )
        if r.status_code not in (429, 503):
            r.raise_for_status()
            return r.json()
        retry_after = r.headers.get("Retry-After")
        try:
            backoff_s = float(retry_after) if retry_after else MUSICBRAINZ_RETRY_BACKOFF_S
        except ValueError:
            backoff_s = MUSICBRAINZ_RETRY_BACKOFF_S
        last_exc = requests.exceptions.HTTPError(
            f"{r.status_code} rate-limited by MusicBrainz", response=r
        )
    raise last_exc


_AMPERSAND_RE = re.compile(r"\s*&\s*")
_WHITESPACE_RE = re.compile(r"\s+")


def _normalize_title(s: str) -> str:
    """Canonicalize '&' vs the word 'and' before comparing titles.

    Confirmed real case (review_items row #7, Donnie McClurkin): our
    stored album name uses 'and' while MusicBrainz's own release title
    uses '&' for the exact same album. An exact string compare treats
    these as different titles forever, permanently stranding the review
    row. Both are folded to ' and ' so either spelling matches."""
    s = s.strip().lower()
    s = _AMPERSAND_RE.sub(" and ", s)
    s = _WHITESPACE_RE.sub(" ", s)
    return s.strip()


def musicbrainz_track_count(artist: str, album: str) -> int | None:
    """Looks up an album's total track count on demand via MusicBrainz's
    release search (no local lookup table existed before this -- there
    was no pre-existing MusicBrainz track-count call path in this module
    to reuse; this is the first one). Returns None, never zero, when the
    search can't identify a single unambiguous release -- callers must
    treat None as 'leave it alone,' matching the same safety posture as
    acoustid_lookup()'s miss case.

    A genuine API failure (timeout, connection error, non-2xx) is NOT
    caught here -- it propagates to the caller so it can be counted as
    a real error outcome rather than folded into the ambiguous/not-found
    case."""
    data = _musicbrainz_release_search_call(artist, album)
    releases = data.get("releases", [])
    artist_l, album_l = artist.strip().lower(), _normalize_title(album)

    matches = []
    for release in releases:
        title = _normalize_title(release.get("title") or "")
        if title != album_l:
            continue
        credits = release.get("artist-credit", [])
        names = {(c.get("name") or "").strip().lower() for c in credits if isinstance(c, dict)}
        if artist_l in names:
            matches.append(release)

    if len(matches) != 1:
        return None

    media = matches[0].get("media", [])
    if not media:
        return None
    total = sum(m.get("track-count", 0) or 0 for m in media)
    return total or None
