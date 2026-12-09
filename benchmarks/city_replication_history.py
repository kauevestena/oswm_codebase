"""Replay a contiguous Geofabrik history from a city seed and audit the endpoint."""

import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from city_replication import (  # noqa: E402
    DEFAULT_BUFFER_METRES, MAX_DIFF_KIB, ReplicationError, ReplicationServer,
    buffered_bounds, compare_snapshots, crop_snapshot, load_polygon,
    replication_feed_url, source_state, write_seed,
)
from time_utils import isoformat_utc  # noqa: E402


class HistoryServer(ReplicationServer):
    def __init__(self, feed, diff_directory):
        super().__init__(feed)
        self.diff_directory = diff_directory
        self.set_request_parameter("timeout", 40)

    def get_diff_block(self, sequence):
        if self.diff_directory is None:
            return super().get_diff_block(sequence)
        return (self.diff_directory / f"{sequence}.osc.gz").read_bytes()


def replay_checkpoint(feed, checkpoint, candidate, target, bounds):
    """Apply bounded batches until the next scheduled city checkpoint."""
    current = checkpoint
    state = source_state(current)
    start_sequence = state.sequence
    while state.sequence < target:
        output = candidate.with_name(f"raw-{state.sequence + 1}.osm.pbf")
        result = feed.apply_diffs_to_file(
            str(current), str(output), state.sequence + 1, end_id=target, max_size=MAX_DIFF_KIB,
        )
        if not result or not state.sequence < result[0] <= target:
            raise ReplicationError(f"Replay could not continue at sequence {state.sequence + 1}")
        next_state = source_state(output)
        if next_state.sequence != result[0] or next_state.timestamp <= state.timestamp:
            raise ReplicationError(f"Invalid replay state at sequence {result[0]}")
        if current != checkpoint:
            current.unlink()
        current, state = output, next_state
    diagnostics = crop_snapshot(current, candidate, bounds)
    current.unlink()
    return {
        "first_diff": start_sequence + 1,
        "last_diff": state.sequence,
        "timestamp": isoformat_utc(state.timestamp),
        "checkpoint_bytes": candidate.stat().st_size,
        **diagnostics,
    }


def replay_history(baseline, reference, polygon, work_dir, *, metres=DEFAULT_BUFFER_METRES,
                   checkpoint_every=14, diff_directory=None, server=None):
    """Keep the city checkpoint between replay batches and check the independent endpoint."""
    start = source_state(baseline, require_regional=True)
    end = source_state(reference, require_regional=True)
    feed_url = replication_feed_url(start.url)
    if (feed_url != replication_feed_url(end.url) or end.sequence <= start.sequence
            or end.timestamp <= start.timestamp):
        raise ReplicationError("The endpoint must be newer and use the same regional feed")
    if checkpoint_every < 1:
        raise ReplicationError("The checkpoint interval must be at least one update")
    bounds = buffered_bounds(polygon, metres)
    report = {
        "feed": feed_url,
        "start_sequence": start.sequence,
        "end_sequence": end.sequence,
        "start_timestamp": isoformat_utc(start.timestamp),
        "end_timestamp": isoformat_utc(end.timestamp),
        "buffer_metres": metres,
        "checkpoint_every": checkpoint_every,
        "checkpoints": [],
    }
    connection = HistoryServer(feed_url, diff_directory) if server is None else nullcontext(server)
    with TemporaryDirectory(dir=work_dir, prefix=".city-replication-history-") as temporary, connection as feed:
        directory = Path(temporary)
        checkpoint = directory / "checkpoint.osm.pbf"
        write_seed(baseline, checkpoint, bounds)
        report["initial_checkpoint_bytes"] = checkpoint.stat().st_size
        sequence = start.sequence
        while sequence < end.sequence:
            target = min(sequence + checkpoint_every, end.sequence)
            candidate = directory / "candidate.osm.pbf"
            record = replay_checkpoint(feed, checkpoint, candidate, target, bounds)
            report["checkpoints"].append(record)
            candidate.replace(checkpoint)
            sequence = record["last_diff"]
            print(f"Replayed through sequence {sequence} of {end.sequence}", file=sys.stderr, flush=True)
        if source_state(checkpoint).timestamp != end.timestamp:
            raise ReplicationError("The replay endpoint is at a different cutoff from the independent reference")

        expected = directory / "expected.osm.pbf"
        crop_snapshot(reference, expected, bounds)
        report["buffered"] = compare_snapshots(checkpoint, expected)
        actual_city = directory / "actual-city.osm.pbf"
        expected_city = directory / "expected-city.osm.pbf"
        crop_snapshot(checkpoint, actual_city, polygon.bounds, keep_support_nodes=False)
        crop_snapshot(expected, expected_city, polygon.bounds, keep_support_nodes=False)
        report["city"] = compare_snapshots(actual_city, expected_city)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path, help="Dated full regional snapshot at the start")
    parser.add_argument("reference", type=Path, help="Independent dated full regional snapshot at the end")
    parser.add_argument("--polygon", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, default=Path.cwd(), help="Disk-backed workspace")
    parser.add_argument("--buffer-metres", type=float, default=DEFAULT_BUFFER_METRES)
    parser.add_argument("--checkpoint-every", type=int, default=14, help="Published diffs per city checkpoint")
    parser.add_argument("--diff-directory", type=Path, help="Use local files named {sequence}.osc.gz")
    args = parser.parse_args()
    try:
        report = replay_history(
            args.baseline, args.reference, load_polygon(args.polygon), args.work_dir,
            metres=args.buffer_metres, checkpoint_every=args.checkpoint_every, diff_directory=args.diff_directory,
        )
    except (RuntimeError, OSError, ValueError, KeyError) as error:
        parser.exit(2, f"City history replay: {error}\n")
    args.report.write_text(json.dumps(report, indent=2) + "\n")
    return int(not (report["city"]["matches"] and report["buffered"]["matches"]))


if __name__ == "__main__":
    raise SystemExit(main())
