# Buffered city replication pilot

The pilot stores a city-sized OSM snapshot under
`data/replication/city.osm.pbf` in the node checkout. The PBF header stores the
Geofabrik feed URL, sequence, timestamp and crop extent together. The seed
contains support nodes throughout the buffered extent and retains complete
references for selected ways and pedestrian-related relations. Selection uses
envelopes, so a way can cross the extent without any vertex inside it. The
buffer is measured in metres and the seed uses its enclosing rectangle.

The audit applies the same regional diffs a daily run would receive. It then
compares the resulting inventory with a crop of an independently downloaded
regional PBF at the exact target sequence. It checks the city study extent and
the entire buffered checkpoint, reporting missing, extra and changed objects
and dangling references. Comparison includes OSM identity, versions, timestamps,
tags, coordinates, node references and relation membership. It excludes
generated OSWM tiles, routing and completeness products.

A cropped base can miss a way that moves into the city because an outlying node
was edited. The diff can contain the node with no parent way. A buffer makes
existing geometry and references available to more edits. Finite buffers still
need independent coverage validation or another way to discover unknown parent
objects. A regional baseline and independently dated regional references are
required for this pilot. The pilot has no dependency on an ohsome key.

## Set up a node checkpoint

From the node checkout with the core at `oswm_codebase/`:

```sh
python oswm_codebase/city_replication.py setup /tmp/nord-ovest-261206.osm.pbf \
  --reference /tmp/nord-ovest-261207.osm.pbf > /tmp/city-replication-setup.json
```

Setup starts with 1,000 m and tries 2,000 m, 4,000 m and 8,000 m as needed.
Supply additional `--reference` arguments in consecutive sequence order to
validate more daily updates. On a mismatch, the next trial starts again from
the original baseline. Setup installs the checkpoint at the last reference's
sequence once both inventories match for every supplied interval. The JSON
report records the audits and the selected buffer in `selected_buffer_metres`.

Use `--buffer-metres` to start above 1,000 m and `--max-buffer-metres` to change
the ceiling. If every trial fails, setup exits with code 1 and leaves the
checkpoint path empty. Missing diffs and invalid references stop setup with
code 2.

## Run a node audit

Use the selected buffer from setup for later audits. To test a fixed buffer
from a regional baseline manually, use `seed` and then `audit`:

```sh
python oswm_codebase/city_replication.py seed /tmp/nord-ovest-261206.osm.pbf
python oswm_codebase/city_replication.py audit /tmp/nord-ovest-261207.osm.pbf
```

Supply `--buffer-metres` on both commands to use a distance other than 1,000 m.
Use `--polygon` or `--checkpoint` for alternate pilot inputs. Use
`audit --advance` to advance the checkpoint atomically on exact parity.
Add `--reseed-on-mismatch` to rebuild it from the independent reference when
parity fails. A mismatch still exits with code 1 and is reported even after
reseeding. Exit code 2 means the audit could not finish, for example because a
diff was missing or the input coverage disagreed with the checkpoint.
Keep the regional files in temporary storage for the audit. The node-location
index for large extracts is disk-backed and temporary. Run the audit on a disk-backed filesystem
with space for that index. The file that
belongs in the node's data directory is the city checkpoint. The CLI uses
Unix file locking when advancing a checkpoint.

## Run the multi-city benchmark

From the core repository, download dated extracts into a scratch directory.
Use the names `{region}-{YYMMDD}.osm.pbf`. The default suite covers eight study
windows in Andorra, Liechtenstein, Monaco and Malta. The bounds are test windows.
They are independent of OSWM node registrations and administrative boundaries.

```sh
python benchmarks/city_replication.py /tmp/oswm-extracts 261205 261206 261207 \
  --buffers 0 250 1000 --report /tmp/oswm-city-replication.json
```

Use `--work-dir` to place the temporary PBFs and index on a disk-backed filesystem
when the working directory is RAM-backed. The benchmark tests consecutive snapshot pairs and resets a failed candidate
from the reference before testing the next interval. It reports seed size,
regional file size, elapsed time and both sets of differences. Use `--cases`
with a JSON array of `name`, `region` and `bbox` entries to extend the matrix.
For an actual OSWM node, replace `bbox` with `polygon` and point it to the
node's GeoJSON relative to the case manifest. A failing city, buffer or
interval gives a nonzero exit status.

The deterministic PBF fixtures in `tests/test_city_replication.py` exercise
changed and removed tags, deletions, ways spanning the boundary, multipolygon
references, and a node-only edit that moves a previously unknown way into the
city. They also verify that an unavailable diff preserves the previous seed.

## Replay a long interval

Use `benchmarks/city_replication_history.py` to validate a city seed over a range
with two dated regional PBFs. The benchmark applies every published sequence
after the baseline through the reference cutoff. It keeps a cropped city
checkpoint every 14 updates by default. The final report compares both
inventories against the independent endpoint and lists sampled object IDs
for any differences. Use `--checkpoint-every 1` to crop after each daily update.

```sh
python benchmarks/city_replication_history.py \
  /tmp/nord-ovest-260901.osm.pbf /tmp/nord-ovest-261201.osm.pbf \
  --polygon /path/to/milan/data/boundaries/polygon.geojson \
  --report /tmp/milan-history.json
```

The replay uses the regional feed in the PBF headers and recognizes
Geofabrik's older `-updates` directory spelling. For repeated tests, pass
`--diff-directory` with compressed change files named `{sequence}.osc.gz`.
The benchmark stages all checkpoints in its work directory and writes a
report even when the endpoint comparison fails.

## Test the scheduled refresh policy

`city_checkpoint.py` tests daily advancement and regional refresh in an
isolated node checkout. Supply `data/regional_refresh.csv` from the
[OSWM index map repository](https://github.com/kauevestena/opensidewalkmap).
Each node uses its own UTC day in January, April, July and October. A node
that missed its slot refreshes the next time it runs. A receipt beside the
checkpoint records the last successful full refresh. Daily diffs preserve
that date.

```sh
python oswm_codebase/city_checkpoint.py --node milan \
  --schedule /path/to/opensidewalkmap/data/regional_refresh.csv
```

When a full refresh is due or a replay has dangling references, the command
reports `regional_refresh_required` and exits with code 3. Supply a current
full regional PBF using `--regional-snapshot` to attempt the rebuild. The
replacement must cover the required replication cutoff and pass reference
validation before it replaces the previous checkpoint.

This command is a checkpoint canary. It checks reference completeness during
daily advancement, and the quarterly full refresh restores objects that may
have entered the city without a detectable dependency in the observed diffs.
The endpoint benchmark remains the independent equality test.

## Test a complete daily publication

A thin node's reusable build call can set `mode: daily` and
`dry_run: true`. The workflow reads the index map's refresh table using the
node's `CITY_SHORTNAME`. Existing callers can override the ID with
`replication_node`. The workflow builds and
validates the products, and stages them on the runner for size checks. Dry runs
skip the generated-product commit, push and Pages dispatch.

For a local dry run from an isolated node checkout with the core at
`oswm_codebase/`:

```sh
export OSWM_THIN_NODE=1
export OSWM_REPLICATION_SCHEDULE=/path/to/opensidewalkmap/data/regional_refresh.csv
bash oswm_codebase/runners/daily.sh
python oswm_codebase/other/auxiliary_scripts/validate_tiles.py
python oswm_codebase/runtime_validation.py --root .
python oswm_codebase/node_outputs.py --root . stage daily
python oswm_codebase/node_outputs.py --root . validate-sizes --max-mib 95
```

The daily runner downloads a full covering regional extract when necessary to
bootstrap, refresh, or repair a checkpoint. Preserve `data/replication/city.osm.pbf`
and its adjacent refresh receipt between runs. The node reads both pedestrian
features and completeness roads from that checkpoint. The daily watcher
retains previously archived changeset statistics. Daily builds reuse the last
published tile zoom settings as starting points for size checks.
Local checkouts without a refresh table use a full refresh 90 days after the
last successful seed. Hosted builds require an assigned day in the shared table.
