"""Replay successive dated Geofabrik extracts for a matrix of cities and buffers."""

import argparse
from contextlib import ExitStack
from functools import lru_cache
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from shapely.geometry import box

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from city_replication import (  # noqa: E402
    ReplicationError, ReplicationServer, audit, buffered_bounds, load_polygon,
    source_state, write_seed,
)


class BenchmarkServer(ReplicationServer):
    @lru_cache(maxsize=24)
    def get_diff_block(self, sequence):
        return super().get_diff_block(sequence)

    @lru_cache(maxsize=24)
    def get_state_info(self, sequence=None, retries=2):
        return super().get_state_info(sequence, retries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshots", type=Path, help="Directory with {region}-{YYMMDD}.osm.pbf")
    parser.add_argument("dates", nargs="+", help="Baseline followed by consecutive YYMMDD dates")
    parser.add_argument("--cases", type=Path, default=Path(__file__).with_name("city_replication_cases.json"))
    parser.add_argument("--buffers", nargs="+", type=float, default=[0, 250, 1000])
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--work-dir", type=Path, default=Path.cwd(),
                        help="Disk-backed location for temporary PBFs and geometry indexes")
    args = parser.parse_args()
    if len(args.dates) < 2:
        parser.error("Supply at least a baseline and a target date")
    cases = json.loads(args.cases.read_text())
    if not cases:
        parser.error("Supply at least one city case")

    results = []
    with TemporaryDirectory(dir=args.work_dir, prefix=".oswm-city-benchmark-") as temporary, ExitStack() as stack:
        servers = {}
        for index, case in enumerate(cases):
            case_polygon = case.get("polygon")
            polygon = load_polygon(args.cases.parent / case_polygon) if case_polygon else box(*case["bbox"])
            paths = [args.snapshots / f"{case['region']}-{date}.osm.pbf" for date in args.dates]
            for buffer_index, metres in enumerate(args.buffers):
                started = monotonic()
                result = {"city": case["name"], "region": case["region"], "buffer_metres": metres, "runs": []}
                results.append(result)
                seed = Path(temporary) / f"case-{index}-{buffer_index}.osm.pbf"
                try:
                    bounds = buffered_bounds(polygon, metres)
                    state = source_state(paths[0])
                    if state.url not in servers:
                        server = stack.enter_context(BenchmarkServer(state.url))
                        server.set_request_parameter("timeout", 30)
                        servers[state.url] = server
                    server = servers[state.url]
                    result["regional_bytes"] = paths[0].stat().st_size
                    write_seed(paths[0], seed, bounds)
                    result["seed_bytes"] = seed.stat().st_size
                    for reference in paths[1:]:
                        if source_state(reference).sequence != source_state(seed).sequence + 1:
                            raise ReplicationError("Benchmark inputs must be consecutive")
                        # Recover each failed interval from independent truth before testing the next.
                        run = audit(seed, reference, polygon, metres, server=server,
                                    advance=True, reseed_on_mismatch=True)
                        result["runs"].append(run)
                except (RuntimeError, OSError, ValueError) as error:
                    result["error"] = str(error)
                result["elapsed_seconds"] = round(monotonic() - started, 2)
                print(json.dumps(result), flush=True)

    args.report.write_text(json.dumps(results, indent=2) + "\n")
    failed = any("error" in case or any(
        not run["city"]["matches"] or not run["buffered"]["matches"] for run in case["runs"]
    ) for case in results)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
