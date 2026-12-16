"""Advance the configured daily checkpoint and identify unpublished acquisitions."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from shapely.geometry import box

from city_checkpoint import RegionalRefreshRequired, load_refresh_day, maintain_checkpoint
from city_replication import DEFAULT_BUFFER_METRES, POLYGON, buffered_bounds, load_polygon, source_state
from pbf_acquisition import checkpoint_checksum, regional_snapshot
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
    checkpoint = Path(os.environ["OSWM_REPLICATION_CHECKPOINT"])
    polygon = load_polygon(POLYGON)
    day = load_refresh_day(Path(os.environ["OSWM_REPLICATION_SCHEDULE"]), os.environ["OSWM_REPLICATION_NODE"])
    today = datetime.now(timezone.utc).date()
    metres = float(os.environ.get("OSWM_REPLICATION_BUFFER_METRES", DEFAULT_BUFFER_METRES))
    try:
        result = maintain_checkpoint(checkpoint, polygon, day, today, metres=metres)
    except RegionalRefreshRequired as error:
        print(f"Full regional checkpoint refresh requested: {error}", flush=True)
        region, _ = regional_snapshot(
            box(*buffered_bounds(polygon, metres)),
            minimum_timestamp=error.minimum_timestamp,
            download_deadline_seconds=REGIONAL_REFRESH_DOWNLOAD_DEADLINE_SECONDS,
        )
        result = maintain_checkpoint(checkpoint, polygon, day, today, regional=region, metres=metres)

    state = source_state(checkpoint)
    publication = saved_json("data/updates/acquisition.json")
    for timestamp in (publication.get("snapshot_timestamp"),
                      saved_json("data/updates/registry.json").get("Data Fetching")):
        previous = parse_timestamp(timestamp)
        if previous is not None and state.timestamp < previous:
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
