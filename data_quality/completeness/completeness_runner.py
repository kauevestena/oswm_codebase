"""
Completeness analysis runner for OSWM.

Compute the current snapshot from local data and retain published history.

Output: quality_check/completeness/data.json
"""

import os
import sys
import argparse
from pathlib import Path

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from completeness_storage import load_completeness, save_completeness
from functions import get_boundaries_bbox, record_datetime
from completeness_lib import run_completeness_analysis, generate_completeness_map

# Output paths
OUTPUT_DIR = os.path.join("quality_check", "completeness")
DATA_JSON_PATH = Path(OUTPUT_DIR) / "data.json"


def main():
    parser = argparse.ArgumentParser(description="OSWM Completeness Analysis")
    parser.add_argument("--silent", action="store_true", help="Run in automated silent mode")
    parser.add_argument("--offline", action="store_true", default=True,
                        help="Use local data and retain published history (default)")
    args = parser.parse_args()

    def p(msg):
        if not args.silent:
            print(msg)

    p("=" * 60)
    p("OSWM Completeness Analysis")
    p("=" * 60)

    # 1. Get bounds
    bounds = get_boundaries_bbox()
    p(f"Bounds: {bounds}")

    # 2. Check for existing data.json
    existing_data = None
    if DATA_JSON_PATH.is_file():
        existing_data = load_completeness(DATA_JSON_PATH)
        existing_ts = existing_data.get("timestamps", [])
        p(f"Found existing data.json with {len(existing_ts)} timestamps: {existing_ts}")

    # 3. Run analysis
    import time
    t0 = time.time()

    results = run_completeness_analysis(
        bounds,
        existing_data=existing_data,
        silent=args.silent,
        offline=args.offline,
    )

    elapsed = time.time() - t0
    p(f"\n[completeness] Analysis completed in {elapsed:.1f}s ({elapsed/60:.1f} min)")

    # 4. Save JSON
    save_completeness(DATA_JSON_PATH, results)
    p(f"Data saved to {DATA_JSON_PATH}")

    # 5. Generate map
    generate_completeness_map(results, OUTPUT_DIR, silent=args.silent)

    # 6. Record timestamp
    record_datetime("Completeness Analysis")

    p("=" * 60)
    p("Completeness analysis finished!")
    p(f"  Timestamps: {results['timestamps']}")
    p(f"  JSON: {DATA_JSON_PATH}")
    p(f"  Map:  {OUTPUT_DIR}/index.html")
    p("=" * 60)


if __name__ == "__main__":
    main()
