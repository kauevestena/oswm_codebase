"""Stage and validate a daily city checkpoint or a scheduled regional refresh."""

import argparse
from contextlib import nullcontext
import csv
from datetime import date, datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import osmium
from osmium.replication import ReplicationHeader, ReplicationServer

from city_replication import (
    CHECKPOINT, DEFAULT_BUFFER_METRES, POLYGON, ReplicationError, apply_replication,
    buffered_bounds, checkpoint_matches, crop_snapshot, load_polygon, missing_references,
    replication_feed_url, source_state,
)
from time_utils import isoformat_utc


class RegionalRefreshRequired(ReplicationError):
    """A full regional input is needed before the checkpoint can advance."""

    def __init__(self, reason, minimum_timestamp=None):
        super().__init__(reason)
        self.minimum_timestamp = minimum_timestamp


def load_refresh_day(path, node_id):
    with path.open(newline="", encoding="utf-8") as source:
        reader = csv.DictReader(source)
        if reader.fieldnames != ["node_id", "day_of_month"]:
            raise ValueError("Expected the node_id,day_of_month refresh table")
        days, assigned = {}, set()
        for row in reader:
            name = row["node_id"]
            raw_day = row["day_of_month"]
            day = int(raw_day or "0")
            if (not name or None in row or name in days or day in assigned
                    or raw_day != str(day) or not 1 <= day <= 28):
                raise ValueError("Refresh table requires a unique day from 1 to 28 for every node")
            days[name] = day
            assigned.add(day)
    if node_id not in days:
        raise ValueError(f"Refresh table has no entry for {node_id}")
    return days[node_id]


def latest_refresh_slot(today, day):
    if not 1 <= day <= 28:
        raise ValueError("Refresh day must be from 1 to 28")
    slot = date(today.year, 1 + 3 * ((today.month - 1) // 3), day)
    if slot > today:
        preceding_month = slot.replace(day=1) - timedelta(days=1)
        slot = date(preceding_month.year, preceding_month.month - 2, day)
    return slot


def recorded_refresh(receipt, checkpoint, today):
    try:
        data = json.loads(receipt.read_text())
        refreshed = date.fromisoformat(data["refreshed_on"])
        if (data["feed"] == replication_feed_url(checkpoint.url)
                and 0 <= data["sequence"] <= checkpoint.sequence and refreshed <= today):
            return refreshed
    except (FileNotFoundError, ValueError, TypeError, KeyError):
        pass
    return None


def validate_checkpoint(path):
    present = {kind: set() for kind in "nwr"}
    for item in osmium.FileProcessor(path):
        present[item.type_str()].add(item.id)
    missing = missing_references(path, present)
    if not present["n"] or missing:
        raise ReplicationError(f"Checkpoint has {len(missing)} dangling references or no nodes")


def stage_replay(checkpoint, candidate, target, bounds, server):
    raw = candidate.with_name("replayed.osm.pbf")
    apply_replication(checkpoint, raw, target, server)
    diagnostics = crop_snapshot(raw, candidate, bounds)
    if diagnostics["unlocated_intersecting_ways"]:
        raise ReplicationError("Replay has intersecting ways with incomplete geometry")
    validate_checkpoint(candidate)


def refresh_checkpoint(regional, checkpoint, receipt, folder, bounds, today, minimum, reason):
    if regional is None:
        raise RegionalRefreshRequired(reason, minimum.timestamp if minimum else None)
    incoming = source_state(regional, require_regional=True)
    if (incoming.timestamp.date() > today or incoming.timestamp.date() < today - timedelta(days=3)):
        raise ReplicationError("Regional snapshot must have a recent UTC cutoff")
    if minimum and (replication_feed_url(incoming.url) != replication_feed_url(minimum.url)
                    or incoming.sequence < minimum.sequence or incoming.timestamp < minimum.timestamp):
        raise ReplicationError("Regional snapshot must cover the current feed and required cutoff")
    candidate = folder / "rebuilt.osm.pbf"
    diagnostics = crop_snapshot(regional, candidate, bounds)
    if diagnostics["unlocated_intersecting_ways"]:
        raise ReplicationError("Regional crop has intersecting ways with incomplete geometry")
    validate_checkpoint(candidate)
    metadata = {"refreshed_on": today.isoformat(),
                "feed": replication_feed_url(incoming.url), "sequence": incoming.sequence}
    staged_receipt = folder / "refresh.json"
    staged_receipt.write_text(json.dumps(metadata) + "\n")
    # A crash between replacements can trigger a repeat refresh. The installed
    # PBF is already validated and an older receipt will never postpone a refresh.
    os.replace(candidate, checkpoint)
    os.replace(staged_receipt, receipt)
    return {"action": "rebuilt", "reason": reason, "sequence": incoming.sequence,
            "refreshed_on": metadata["refreshed_on"]}


def maintain_checkpoint(checkpoint, polygon, day, today, *, regional=None,
                        metres=DEFAULT_BUFFER_METRES, server=None):
    bounds = buffered_bounds(polygon, metres)
    # Unregistered previews use a rolling interval. Fleet nodes use their
    # assigned quarterly slot from the index map.
    slot = today - timedelta(days=89) if day is None else latest_refresh_slot(today, day)
    receipt = checkpoint.with_suffix(checkpoint.suffix + ".refresh.json")
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    directory = os.open(checkpoint.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        with TemporaryDirectory(dir=checkpoint.parent, prefix=".city-maintain-") as temporary:
            folder = Path(temporary)
            if not checkpoint.exists():
                return refresh_checkpoint(regional, checkpoint, receipt, folder, bounds, today, None, "bootstrap")

            start = source_state(checkpoint)
            previous = recorded_refresh(receipt, start, today)
            if not checkpoint_matches(checkpoint, bounds):
                reason = "extent_changed"
            elif previous is None:
                reason = "unknown_seed_age"
            elif previous < slot:
                reason = "scheduled"
            else:
                reason = None
            if reason:
                return refresh_checkpoint(regional, checkpoint, receipt, folder, bounds, today, start, reason)

            feed_url = replication_feed_url(start.url)
            connection = ReplicationServer(feed_url) if server is None else nullcontext(server)
            with connection as feed:
                if server is None:
                    feed.set_request_parameter("timeout", 30)
                latest = feed.get_state_info()
                if latest is None or latest.sequence < start.sequence or latest.timestamp < start.timestamp:
                    raise ReplicationError("Regional replication state is missing or older than the checkpoint")
                target = ReplicationHeader(feed_url, latest.sequence, latest.timestamp)
                candidate = folder / "candidate.osm.pbf"
                try:
                    if latest.sequence == start.sequence:
                        if latest.timestamp != start.timestamp:
                            raise ReplicationError("Replication timestamp changed for the current sequence")
                        validate_checkpoint(checkpoint)
                        return {"action": "unchanged", "sequence": start.sequence}
                    stage_replay(checkpoint, candidate, target, bounds, feed)
                except (ReplicationError, OSError) as error:
                    return refresh_checkpoint(regional, checkpoint, receipt, folder, bounds, today,
                                              target, f"replay_failed: {error}")
                os.replace(candidate, checkpoint)
                return {"action": "advanced", "sequence": target.sequence,
                        "source_timestamp": isoformat_utc(target.timestamp)}
    finally:
        os.close(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", type=Path, required=True)
    parser.add_argument("--node", required=True)
    parser.add_argument("--checkpoint", type=Path, default=CHECKPOINT)
    parser.add_argument("--polygon", type=Path, default=POLYGON)
    parser.add_argument("--regional-snapshot", type=Path)
    parser.add_argument("--buffer-metres", type=float, default=DEFAULT_BUFFER_METRES)
    parser.add_argument("--date", type=date.fromisoformat, default=datetime.now(timezone.utc).date())
    args = parser.parse_args()
    try:
        report = maintain_checkpoint(
            args.checkpoint, load_polygon(args.polygon), load_refresh_day(args.schedule, args.node),
            args.date, regional=args.regional_snapshot, metres=args.buffer_metres,
        )
    except RegionalRefreshRequired as error:
        print(json.dumps({"action": "regional_refresh_required", "reason": str(error)}))
        return 3
    except (RuntimeError, OSError, ValueError, KeyError) as error:
        parser.exit(2, f"City checkpoint: {error}\n")
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
