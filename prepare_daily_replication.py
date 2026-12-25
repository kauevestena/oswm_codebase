"""Advance the configured daily checkpoint and identify unpublished acquisitions."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from shapely.geometry import box

from city_checkpoint import RegionalRefreshRequired, load_refresh_day, maintain_checkpoint
from city_replication import DEFAULT_BUFFER_METRES, POLYGON, buffered_bounds, load_polygon, source_state
from pbf_acquisition import checkpoint_checksum, regional_snapshot, regional_snapshot_options
from time_utils import parse_timestamp


REGIONAL_REFRESH_DOWNLOAD_DEADLINE_SECONDS = 30 * 60


def saved_json(path):
    try:
        value = Path(path).read_text()
        data = json.loads(value)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def main():
    import constants as config

    checkpoint = Path(os.environ["OSWM_REPLICATION_CHECKPOINT"])
    schedule = os.environ.get("OSWM_REPLICATION_SCHEDULE")
    day = None
    if schedule:
        node_id = os.environ.get("OSWM_REPLICATION_NODE") or config.CITY_SHORTNAME
        day = load_refresh_day(Path(schedule), node_id)

    boundary_city = saved_json(config.boundaries_infos_path).get("name")
    if boundary_city and boundary_city != config.CITY_NAME:
        raise RuntimeError(
            f"Boundary data belongs to {boundary_city}, but config.py specifies {config.CITY_NAME}. "
            "For a new node created from the template, review and apply the reset-node command first."
        )
    if not POLYGON.exists():
        from functions import ensure_node_boundary
        ensure_node_boundary()
    polygon = load_polygon(POLYGON)
    today = datetime.now(timezone.utc).date()
    metres = float(os.environ.get("OSWM_REPLICATION_BUFFER_METRES", DEFAULT_BUFFER_METRES))
    publication = saved_json("data/updates/acquisition.json")
    previous_cutoffs = [
        timestamp for value in (
            publication.get("snapshot_timestamp"),
            saved_json("data/updates/registry.json").get("Data Fetching"),
        )
        if (timestamp := parse_timestamp(value, config.METADATA_TIMEZONE)) is not None
    ]
    try:
        result = maintain_checkpoint(checkpoint, polygon, day, today, metres=metres)
    except RegionalRefreshRequired as error:
        print(f"Full regional checkpoint refresh requested: {error}", flush=True)
        minimums = previous_cutoffs + ([error.minimum_timestamp] if error.minimum_timestamp else [])
        region, _ = regional_snapshot(
            box(*buffered_bounds(polygon, metres)),
            **regional_snapshot_options(config, minimum_timestamp=max(minimums, default=None)),
            download_deadline_seconds=REGIONAL_REFRESH_DOWNLOAD_DEADLINE_SECONDS,
        )
        result = maintain_checkpoint(checkpoint, polygon, day, today, regional=region, metres=metres)

    state = source_state(checkpoint)
    if any(state.timestamp < cutoff for cutoff in previous_cutoffs):
        raise RuntimeError("Replication checkpoint predates the last published data")
    print(json.dumps(result))
    if (publication.get("provider") != "geofabrik_city_replication"
            or publication.get("sequence") != state.sequence
            or publication.get("source_url") != state.url
            or publication.get("sha256") != checkpoint_checksum(checkpoint)):
        return 10
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
