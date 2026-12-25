# Pedestrian Network Completeness Analysis

This module measures pedestrian-network completeness relative to the road network on Web Mercator tiles (Z12–Z17). Daily builds use the city's Geofabrik checkpoint and local GeoParquet.

## Methodology

1. **Spatial Grid:** The analysis divides the city boundary into standard Web Mercator tiles for zoom levels 12 through 17.
2. **Length Ratios:** For each tile, it sums the length of roads, footways, and sidewalks and calculates their ratios.
3. **Temporal Tracking:** Each build adds the current snapshot and preserves previously published dates. New nodes start with their first snapshot.

## Components

*   `completeness_runner.py`: The main orchestration script. It handles timestamp generation, triggers the spatial analysis, manages incremental data updates, and generates the final output files. It supports automated execution via the `--silent` flag.
*   `completeness_lib.py`: Calculates the tiled metrics and generates the MapLibre GL JS report.

## Execution

The daily runner calls this command automatically. To regenerate the report from node data:

```bash
# Standard interactive execution with progress bars
python oswm_codebase/data_quality/completeness/completeness_runner.py

# Automated background execution (no console output)
python oswm_codebase/data_quality/completeness/completeness_runner.py --silent
```

## Outputs

The module generates artifacts in the standard OSWM Data Quality output directory (`quality_check/completeness/`):

1.  **`data.json`** contains the multi-zoom results and complete timestamp history up to 80 MiB. Above that size it holds an `oswm-completeness-gzip-v1` index. Its `archive` identifies a subdirectory of `history/` and `parts` is the number of zero-based, six-digit `.bin` files. Concatenate those files in order and decompress the gzip stream to recover the same JSON schema.
2.  **`index.html`** displays the interactive MapLibre GL JS choropleth and timestamp slider. Small reports embed the dataset. Larger reports fetch it when the page opens and need to be served over HTTP or HTTPS.
