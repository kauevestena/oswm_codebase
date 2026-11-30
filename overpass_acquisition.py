"""Bounded provider failover for OSMnx/Overpass and regional PBF acquisitions."""

from __future__ import annotations

import gzip
import json
import logging
import math
import re
import signal
import threading
import time
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager
from collections.abc import Callable, Iterable
from typing import Any


import requests

from time_utils import isoformat_utc, parse_timestamp

LOGGER = logging.getLogger(__name__)
DEFAULT_OVERPASS_ENDPOINTS = (
    "https://overpass-api.de/api",
    "https://overpass.private.coffee/api",
)


class OverpassAcquisitionError(RuntimeError):
    """Raised after every configured provider and retry is exhausted."""


class _OverpassBudgetExpired(RuntimeError):
    pass


@contextmanager
def _overpass_deadline(seconds: float):
    """Bound OSMnx's internal retries in the Linux CLI without changing its code."""
    if (not hasattr(signal, "setitimer") or threading.current_thread() is not threading.main_thread()
            or signal.getitimer(signal.ITIMER_REAL) != (0.0, 0.0)):
        yield
        return
    previous = signal.getsignal(signal.SIGALRM)

    def expire(*_args):
        raise _OverpassBudgetExpired("Overpass elapsed-time budget exhausted")

    signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


class _EndpointUnavailable(RuntimeError):
    """Do not retry a busy endpoint in the current failover cycle."""


def _queries(polygon, tags, timeout):
    from osmnx._overpass import _make_overpass_polygon_coord_strs

    # For a small municipality a rectangle keeps the request compact. OSMnx
    # still intersects the returned geometries with the exact input polygon.
    w, s, e, n = polygon.bounds
    if (e - w) * (n - s) <= 0.02:
        regions = [f"({s},{w},{n},{e})"]
    else:
        regions = [f'(poly:"{coords}")' for coords in _make_overpass_polygon_coord_strs(polygon)]
    selectors = []
    for key, values in tags.items():
        k = json.dumps(key, ensure_ascii=False)
        if values is True:
            selectors.append(f"nwr[{k}]")
        elif isinstance(values, str) or len(values) == 1:
            value = values if isinstance(values, str) else values[0]
            selectors.append(f"nwr[{k}={json.dumps(value, ensure_ascii=False)}]")
        elif values:
            # Escape POSIX ERE metacharacters, then quote the whole QL string.
            literals = [re.sub(r'([.\\^$|?*+(){}\[\]])', r'\\\1', value) for value in values]
            pattern = "^(" + "|".join(literals) + ")$"
            selectors.append(f"nwr[{k}~{json.dumps(pattern, ensure_ascii=False)}]")
    for region in regions:
        roots = "".join(f"{selector}{region};" for selector in selectors)
        # Recurse once after the union. The spatial filter applies to roots only.
        yield f"[out:json][timeout:{timeout}];({roots});(._;>;);out body;"


def _fetch_current(osmnx, endpoint, polygon, tags, seconds, metrics, minimum_timestamp=None):
    timeout = max(1, int(seconds) - 2)
    cutoffs = []

    def responses():
        for query in _queries(polygon, tags, timeout):
            url = endpoint + "/interpreter"
            params = {"data": query}
            headers = {"Accept-Encoding": "gzip", "User-Agent": "OpenSidewalkMap/1.0 (github.com/kauevestena/oswm_codebase)"}
            # Prefer a compact GET; retain POST for large subdivided polygons.
            get = len(requests.Request("GET", url, params=params).prepare().url) <= 7500
            with requests.request("GET" if get else "POST", url,
                                  params=params if get else None, data=None if get else params,
                                  headers=headers, stream=True, timeout=(min(10, seconds), seconds)) as response:
                body = response.raw.read()  # urllib3 stream, before content decoding
                metrics["response_body_bytes"] += len(body)
                LOGGER.warning("Overpass %s HTTP %s, %d response bytes",
                               endpoint, response.status_code, len(body))
                if response.status_code in {429, 502, 503, 504}:
                    raise _EndpointUnavailable(f"HTTP {response.status_code}")
                response.raise_for_status()
                encoding = response.headers.get("Content-Encoding", "identity").lower()
                if encoding == "gzip":
                    body = gzip.decompress(body)
                elif encoding != "identity":
                    raise _EndpointUnavailable(f"Unsupported response encoding {encoding}")
                payload = json.loads(body)
            if payload.get("remark"):
                raise _EndpointUnavailable(str(payload["remark"]))
            cutoff = parse_timestamp(payload.get("osm3s", {}).get("timestamp_osm_base"))
            now = datetime.now(timezone.utc)
            if (cutoff is None or cutoff > now + timedelta(minutes=5)
                    or now - cutoff > timedelta(hours=72)
                    or (minimum_timestamp is not None and cutoff < minimum_timestamp)):
                raise _EndpointUnavailable(f"Invalid or stale Overpass snapshot timestamp: {cutoff}")
            cutoffs.append(cutoff)
            yield payload

    # Same pinned parser and tag/geometry filtering as features_from_polygon.
    features = osmnx.features._create_gdf(responses(), polygon, tags)
    features.attrs["oswm_acquisition"] = {
        "provider": "overpass", "endpoint": endpoint, "acquired_at": isoformat_utc(),
        "snapshot_timestamp": isoformat_utc(min(cutoffs)), **metrics,
    }
    return features


def features_from_polygon_with_failover(
    osmnx: Any,
    polygon: Any,
    tags: dict[str, Any],
    *,
    endpoints: Iterable[str] = DEFAULT_OVERPASS_ENDPOINTS,
    attempts_per_endpoint: int = 2,
    backoff_seconds: float = 5,
    sleep: Callable[[float], None] = time.sleep,
    pbf_options: dict[str, Any] | None = None,
    budget_seconds: float = 90,
) -> Any:
    """Try Overpass endpoints, then an optional independent Geofabrik snapshot."""

    configured = tuple(str(item).rstrip("/") for item in endpoints if str(item))
    if not configured:
        raise ValueError("At least one Overpass endpoint must be configured")

    if not math.isfinite(budget_seconds) or budget_seconds <= 0:
        raise ValueError("Overpass budget must be positive")
    started = time.monotonic()
    metrics = {"response_body_bytes": 0}
    failures: list[str] = []
    endpoint_seconds = budget_seconds / len(configured)
    for endpoint in configured:
        endpoint_start = time.monotonic()
        try:
            with _overpass_deadline(endpoint_seconds):
                for attempt in range(max(1, attempts_per_endpoint)):
                    LOGGER.warning("Overpass %s attempt %d (%.1f s provider budget)",
                                   endpoint, attempt + 1, endpoint_seconds)
                    try:
                        features = _fetch_current(osmnx, endpoint, polygon, tags, endpoint_seconds,
                                                  metrics, (pbf_options or {}).get("minimum_timestamp"))
                        features.attrs["oswm_acquisition"]["elapsed_seconds"] = round(time.monotonic() - started, 3)
                        return features
                    except (_OverpassBudgetExpired, _EndpointUnavailable):
                        raise
                    except Exception as exc:
                        reason = f"{endpoint} attempt {attempt + 1}: {type(exc).__name__}: {exc}"
                        LOGGER.warning("%s", reason)
                        failures.append(reason)
                        if attempt + 1 < attempts_per_endpoint:
                            sleep(backoff_seconds * (2**attempt))
        except (_OverpassBudgetExpired, _EndpointUnavailable) as exc:
            reason = f"{endpoint}: {exc} after {time.monotonic() - endpoint_start:.2f} s"
            LOGGER.warning("%s", reason)
            failures.append(reason)
    if pbf_options is not None:
        from pbf_acquisition import features_from_polygon_pbf

        try:
            return features_from_polygon_pbf(osmnx, polygon, tags, **pbf_options)
        except Exception as exc:
            failures.append(f"Geofabrik PBF: {type(exc).__name__}: {exc}")
    raise OverpassAcquisitionError("; ".join(failures))
