"""Reverse geocode coordinates to an ISO country/state pair with a cached lookup.

Used by the ``downloader/`` scripts to stamp ``geocode_country`` /
``geocode_state`` onto every source record, so GEO_ETL reads them straight
from the source CSV instead of querying an API at ETL time. The endpoint
(Nominatim / OpenStreetMap, keyless) is queried only for coordinates missing
from the lookup file, which is written back after every run::

    data/reverse_geocode.csv    latitude, longitude, country_code, state_province

Coordinates are keyed at 4 decimal places (~11 m), so a point is queried once
and reused by every later run. Which points of a download need an answer is
each downloader's decision (see ``stamp_geocode``): a coordinate the file
already covers never reaches the API.

Nominatim's usage policy allows at most one request per second from an
identifiable client, so every request waits :data:`REQUEST_DELAY_SECONDS`
first and a file lock (``<lookup>.lock``) serializes the whole lookup across the
parallel Airflow download tasks — three sources fetching at the same time used
to exceed the limit and get the IP blocked with HTTP 403/429/629. The cache is
re-read under the lock and written atomically, so a task only fetches points
another task has not already filled in. A transient failure — rate limiting
(429/629), a gateway error or a network blip — is retried with a doubling
backoff (:data:`MAX_FETCH_ATTEMPTS`) instead of failing the coordinate; when
the endpoint keeps rate limiting, the remaining points of that run are skipped
instead of hammering the block. A coordinate the API answers with no country
(open ocean) is cached as an empty ``country_code`` — that is a real answer,
and the ETL turns it into its fallback ``ZZ``. Requests that keep failing are
*not* cached: they are retried on the next run, and when nothing could be
fetched the download fails instead of silently leaving holes in the lookup.
"""

from __future__ import annotations

import contextlib
import csv
import json
import logging
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl
    fcntl = None  # type: ignore[assignment]

DEFAULT_API_URL = "https://nominatim.openstreetmap.org/reverse"
DEFAULT_REVERSE_GEOCODE_FILE = str(Path(__file__).resolve().parent / "data" / "reverse_geocode.csv")
OUTPUT_FIELDS = ["latitude", "longitude", "country_code", "state_province"]
GEOCODE_COLUMNS = ("geocode_country", "geocode_state")
KEY_DECIMALS = 4
USER_AGENT = "GEO_Download/1.0"
REQUEST_DELAY_SECONDS = 1.1
# Transient endpoint failures (Nominatim rate limiting, gateway hiccups) are retried with a
# doubling backoff instead of failing the coordinate — a large catch-up run can briefly exceed
# the 1 req/s policy, and the data is already downloaded by the time geocoding runs.
# 629 is the non-standard status the OpenStreetMap Varnish/Fastly front returns when it blocks
# a client for exceeding the usage policy (the same condition as 429), and 509 was returned
# during the February 2026 Nominatim overload.
MAX_FETCH_ATTEMPTS = 5
RETRY_BACKOFF_SECONDS = 2.0
RETRY_BACKOFF_MAX_SECONDS = 60.0
TRANSIENT_HTTP_STATUS = frozenset({429, 500, 502, 503, 504, 509, 629})
# Statuses meaning the endpoint is throttling or blocking the client — retrying the remaining
# coordinates of a run would only prolong the block, so geocode_map stops and leaves them for
# the next run. 403 is Nominatim's "Access blocked" page; 509 is Bandwidth Limit Exceeded.
RATE_LIMIT_HTTP_STATUS = frozenset({403, 429, 509, 629})


def _retry_delay(attempt: int, error: urllib.error.HTTPError | None) -> float:
    """Backoff before retrying *attempt* (0-based) — honors a `Retry-After` hint when present.

    Args:
        attempt: Zero-based index of the attempt that just failed.
        error: The HTTP error being retried, or ``None`` for a network error.

    Returns:
        Seconds to wait: the endpoint's `Retry-After` (capped) when supplied on a
        transient HTTP error, otherwise an exponential backoff capped at
        :data:`RETRY_BACKOFF_MAX_SECONDS`. A non-positive `Retry-After` (Nominatim
        sends ``0`` on 429) is ignored so it cannot turn a retry into a tight loop.
    """
    if isinstance(error, urllib.error.HTTPError) and error.code in TRANSIENT_HTTP_STATUS:
        retry_after = error.headers.get("Retry-After") if error.headers else None
        if retry_after:
            try:
                retry_after_seconds = float(retry_after)
            except ValueError:
                pass
            else:
                if retry_after_seconds > 0:
                    return min(retry_after_seconds, RETRY_BACKOFF_MAX_SECONDS)
    return min(RETRY_BACKOFF_SECONDS * (2**attempt), RETRY_BACKOFF_MAX_SECONDS)


def _is_transient(error: BaseException) -> bool:
    """Whether *error* is worth retrying (rate limiting, gateway errors, network blips).

    Args:
        error: The exception raised by a fetch attempt.

    Returns:
        ``True`` for transient HTTP statuses (:data:`TRANSIENT_HTTP_STATUS`) and for
        network-level :class:`urllib.error.URLError`; ``False`` for anything else
        (e.g. a 4xx that will not go away on its own).
    """
    if isinstance(error, urllib.error.HTTPError):
        return error.code in TRANSIENT_HTTP_STATUS
    return isinstance(error, urllib.error.URLError)


def _is_rate_limit_error(error: BaseException) -> bool:
    """Whether *error* means the endpoint is throttling or blocking this client.

    Args:
        error: The exception raised by a fetch attempt.

    Returns:
        ``True`` for an HTTP 403/429/509/629 (:data:`RATE_LIMIT_HTTP_STATUS`), after
        which querying further coordinates in the same run would only prolong the block.
    """
    return isinstance(error, urllib.error.HTTPError) and error.code in RATE_LIMIT_HTTP_STATUS


@contextlib.contextmanager
def _exclusive_lock(path: str) -> Iterator[None]:
    """Hold an exclusive inter-process lock on *path* for the duration of the block.

    Parallel download tasks run in separate processes sharing the data folder; the
    POSIX ``flock`` lock keeps their reverse-geocode requests and cache updates
    serialized without losing either task's fetched coordinates. The lock file is
    intentionally left in place (unlinking it would race with another process that
    already opened it). On platforms without ``fcntl`` this degrades to no locking.

    Args:
        path: Lock file path; its parent directory is created when missing.
    """
    if fcntl is None:  # pragma: no cover - Windows fallback
        yield
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def coord_key(latitude: float | str, longitude: float | str) -> str:
    """Lookup key of a coordinate: both values rounded to 4 decimals (~11 m).

    Args:
        latitude: Latitude in decimal degrees.
        longitude: Longitude in decimal degrees.

    Returns:
        ``"<latitude>,<longitude>"`` with both parts fixed to
        :data:`KEY_DECIMALS` decimals.
    """
    return f"{float(latitude):.{KEY_DECIMALS}f},{float(longitude):.{KEY_DECIMALS}f}"


def parse_response(data: dict) -> tuple[str, str]:
    """Turn a Nominatim reverse geocode response into a country/state pair.

    Args:
        data: JSON body of the endpoint (``address.country_code``,
            ``address.ISO3166-2-lvl4``, …).

    Returns:
        ``(country_code, state_province)`` — the ISO 3166-1 alpha-2 country
        and the subdivision part of the most specific ISO 3166-2 code the
        address carries (``US-TX`` → ``TX``); the state level (``lvl4``)
        wins over the district levels below it. Both are empty strings when
        the API found neither: open water has no address at all, and many
        countries' waters have no subdivision.
    """
    address = data.get("address") or {}
    country = str(address.get("country_code") or "").strip().upper()
    state = ""
    for level in ("lvl4", "lvl5", "lvl6"):
        subdivision = str(address.get(f"ISO3166-2-{level}") or "").strip()
        if "-" in subdivision:
            state = subdivision.rsplit("-", 1)[-1]
            break
    return country, state


def reverse_geocode(
    latitude: float,
    longitude: float,
    api_url: str = DEFAULT_API_URL,
    *,
    logger: logging.Logger | None = None,
) -> tuple[str, str]:
    """Query the endpoint for one coordinate, retrying transient failures.

    Transient errors (:data:`TRANSIENT_HTTP_STATUS` — e.g. Nominatim's 429 rate limit during a
    large catch-up — plus network :class:`urllib.error.URLError` blips) are retried up to
    :data:`MAX_FETCH_ATTEMPTS` times with a doubling backoff (honoring a `Retry-After` hint).
    A coordinate that is still failing afterwards raises, so it is retried on the next run.

    Args:
        latitude: Latitude in decimal degrees.
        longitude: Longitude in decimal degrees.
        api_url: Reverse geocode endpoint.
        logger: Logger for retry messages; defaults to the module logger.

    Returns:
        ``(country_code, state_province)`` from :func:`parse_response`.

    Raises:
        OSError: When the request keeps failing (no network, non-transient HTTP error, bad body).
    """
    log = logger or logging.getLogger(__name__)
    query = urllib.parse.urlencode(
        {
            "lat": float(latitude),
            "lon": float(longitude),
            "format": "jsonv2",
            "addressdetails": 1,
            "zoom": 14,
            "accept-language": "en",
        }
    )
    request = urllib.request.Request(f"{api_url}?{query}", headers={"User-Agent": USER_AGENT})

    for attempt in range(MAX_FETCH_ATTEMPTS):
        time.sleep(REQUEST_DELAY_SECONDS)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.load(response)
            return parse_response(data)
        except Exception as exc:
            if not _is_transient(exc) or attempt == MAX_FETCH_ATTEMPTS - 1:
                raise
            delay = _retry_delay(attempt, exc if isinstance(exc, urllib.error.HTTPError) else None)
            log.warning(
                f"Reverse geocode {latitude},{longitude} transient failure "
                f"({exc}) — retrying in {delay:.1f}s (attempt {attempt + 1}/{MAX_FETCH_ATTEMPTS})"
            )
            time.sleep(delay)

    raise OSError(f"reverse geocode failed for {latitude},{longitude}")  # pragma: no cover


def load_cache(path: str = DEFAULT_REVERSE_GEOCODE_FILE) -> dict[str, tuple[str, str]]:
    """Read the lookup CSV into ``coord_key -> (country_code, state_province)``.

    Args:
        path: Lookup file to read; a missing file yields an empty cache.

    Returns:
        One entry per stored coordinate; malformed rows keep empty answers.
    """
    if not os.path.exists(path):
        return {}
    with open(path, newline="") as handle:
        return {
            coord_key(row["latitude"], row["longitude"]): (
                (row["country_code"] or "").strip(),
                (row["state_province"] or "").strip(),
            )
            for row in csv.DictReader(handle)
        }


def save_cache(mapping: dict[str, tuple[str, str]], path: str = DEFAULT_REVERSE_GEOCODE_FILE) -> int:
    """Write ``coord_key -> (country_code, state_province)`` back to the lookup.

    Args:
        mapping: Full lookup contents (existing plus newly fetched entries).
        path: Lookup CSV to write; the parent directory is created when missing.

    Returns:
        The number of coordinates written.
    """
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    handle_fd, temp_path = tempfile.mkstemp(dir=directory, prefix=f"{os.path.basename(path)}.", suffix=".tmp")
    try:
        with os.fdopen(handle_fd, "w", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(OUTPUT_FIELDS)
            for key in sorted(mapping):
                latitude, longitude = key.split(",")
                country, state = mapping[key]
                writer.writerow([latitude, longitude, country, state])
        os.replace(temp_path, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp_path)
        raise
    return len(mapping)


def geocode_map(
    points: Iterable[tuple[float, float]],
    *,
    api_url: str = DEFAULT_API_URL,
    output: str = DEFAULT_REVERSE_GEOCODE_FILE,
    logger: logging.Logger | None = None,
) -> dict[str, tuple[str, str]]:
    """Resolve every coordinate in *points*, fetching only what the lookup misses.

    Args:
        points: ``(latitude, longitude)`` pairs as collected from the records.
        api_url: Reverse geocode endpoint.
        output: Lookup CSV to read and extend.
        logger: Logger for fetch messages; defaults to the module logger.

    Returns:
        ``coord_key -> (country_code, state_province)`` covering every point;
        answers fetched for this call are already persisted to *output*.

    Raises:
        RuntimeError: When one or more new coordinates could not be fetched.
            Successful answers are still cached, failed ones retry next run.
    """
    log = logger or logging.getLogger(__name__)
    point_keys = {coord_key(*point) for point in points}
    mapping = load_cache(output)
    missing = sorted(point_keys - mapping.keys())
    if not missing:
        return mapping

    # Serialize with the other download tasks: they share the lookup and the same
    # Nominatim client limit (1 req/s). Re-read the cache under the lock so points
    # fetched by the task that held it first are reused instead of queried again.
    with _exclusive_lock(f"{output}.lock"):
        mapping = load_cache(output)
        missing = sorted(point_keys - mapping.keys())
        if not missing:
            return mapping

        log.info(f"Reverse geocode: {len(missing)} coordinate(s) missing from {output} — querying the API...")
        failures: list[str] = []
        fetched = 0
        for index, key in enumerate(missing):
            latitude, longitude = (float(part) for part in key.split(","))
            try:
                mapping[key] = reverse_geocode(latitude, longitude, api_url, logger=log)
            except Exception as exc:
                failures.append(f"{key} ({exc})")
                if _is_rate_limit_error(exc):
                    skipped = missing[index + 1 :]
                    if skipped:
                        failures.extend(f"{skipped_key} (skipped: endpoint rate limited)" for skipped_key in skipped)
                        log.warning(
                            f"Reverse geocode stopped after a rate-limit error — "
                            f"{len(skipped)} coordinate(s) left for the next run"
                        )
                    break
            else:
                fetched += 1
        if fetched:
            save_cache(mapping, output)
            log.info(f"Reverse geocode lookup updated: {fetched} fetched, {len(mapping)} total → {output}")
    if failures:
        raise RuntimeError(
            f"reverse geocode failed for {len(failures)} of {len(missing)} new coordinate(s): "
            f"{'; '.join(failures[:3])}" + ("…" if len(failures) > 3 else "")
        )
    return mapping


def stamp_geocode(
    records: list[dict],
    *,
    output: str = DEFAULT_REVERSE_GEOCODE_FILE,
    latitude_key: str = "latitude",
    longitude_key: str = "longitude",
    columns: Sequence[str] = GEOCODE_COLUMNS,
    fetch_filter: Callable[[dict], bool] | None = None,
    embed_all: bool = False,
    api_url: str = DEFAULT_API_URL,
    logger: logging.Logger | None = None,
) -> None:
    """Stamp ``geocode_country``/``geocode_state`` onto every record of a download.

    The keys are appended in iteration order, so they land after the source
    columns of the CSV (``save_csv`` takes the field names from the first
    record). Only the points a download *needs* reach the API:

    Args:
        records: Record dicts as they will be written to the CSV; modified in
            place. An empty batch does nothing.
        output: Lookup CSV to read and extend.
        latitude_key: Record key carrying the latitude.
        longitude_key: Record key carrying the longitude.
        columns: Which of :data:`GEOCODE_COLUMNS` to stamp — the state-only
            sources pass ``("geocode_state",)``.
        fetch_filter: Predicate deciding which records need an API-backed
            answer (``None`` fetches every record with usable coordinates).
            Records outside the filter are stamped from the lookup only when
            *embed_all* is set, otherwise with empty strings — mirroring the
            ETL behaviour this replaces.
        embed_all: Stamp cached answers even for records the filter excludes
            (the shared lookup may already cover them).
        api_url: Reverse geocode endpoint.
        logger: Logger for fetch messages; defaults to the module logger.

    Raises:
        RuntimeError: When a needed coordinate could not be fetched — no
            record is written that day (same strict policy the ETL applied).
    """
    if not records:
        return
    invalid = set(columns) - set(GEOCODE_COLUMNS)
    if invalid:
        raise ValueError(f"unknown geocode column(s): {sorted(invalid)}")

    log = logger or logging.getLogger(__name__)

    def point_of(record: dict) -> tuple[float, float] | None:
        latitude = str(record.get(latitude_key) or "").strip()
        longitude = str(record.get(longitude_key) or "").strip()
        if not latitude or not longitude:
            return None
        try:
            return float(latitude), float(longitude)
        except ValueError:
            return None

    fetch_points = {
        point
        for record in records
        if (point := point_of(record)) is not None and (fetch_filter is None or fetch_filter(record))
    }
    mapping = geocode_map(fetch_points, api_url=api_url, output=output, logger=log)
    fetch_keys = {coord_key(*point) for point in fetch_points}

    for record in records:
        point = point_of(record)
        key = coord_key(*point) if point is not None else None
        country, state = ("", "")
        if key is not None and (key in fetch_keys or embed_all):
            country, state = mapping.get(key, ("", ""))
        if "geocode_country" in columns:
            record["geocode_country"] = country
        if "geocode_state" in columns:
            record["geocode_state"] = state

    log.info(
        f"  reverse geocode stamped {len(columns)} column(s) on {len(records)} record(s) "
        f"({len(fetch_keys)} distinct coordinate(s) ensured)"
    )
