# OpenSidewalkMap shared codebase

`oswm_codebase` contains the shared source code, templates, workflows, and identity assets used by [OpenSidewalkMap (OSWM)](https://github.com/kauevestena/opensidewalkmap) nodes.

OSWM is a decentralized, modular, GitHub-hosted ecosystem for inventorying, visualizing, analysing, routing over, monitoring, and distributing pedestrian-network data. It primarily transforms OpenStreetMap data into static maps, reports, dashboards, quality checks, and downloadable datasets that can be published with GitHub Pages.

## Role of this repository

City and regional nodes own their configuration and published data. They check out the shared build engine as `oswm_codebase/` through a reusable workflow or use a pinned submodule in legacy setups.

The responsibilities are intentionally separated:

| Location | Responsibility |
|---|---|
| OSWM project repositories/organization | Project coordination, supporting material, and the collection of nodes |
| `oswm_codebase` | Reusable Python, HTML, JavaScript, CSS, assets, generators, runner scripts, and workflow templates |
| A node repository | Area-specific `config.py`, pinned codebase commit, generated datasets, reports, and GitHub Pages site |
| GitHub Pages | Static publication of the node homepage, Webmap, dashboard, quality reports, routing demo, feeds, and data hub |

[`kauevestena/opensidewalkmap_beta`](https://github.com/kauevestena/opensidewalkmap_beta) is the current reference node. It is a working model, not a claim that every future node must be an exact copy.

## Global-launch node contract

The fleet-safe path is documented in
[`GLOBAL_LAUNCH_READINESS.md`](GLOBAL_LAUNCH_READINESS.md). The key contracts
are executable:

- `node_outputs.py reset-node` inventories inherited generated state and
  removes it only with `--apply`; `reset-derived` reconciles obsolete derived
  products before a complete rebuild.
- `config.py` may pin `OSM_RELATION_ID` and must assign per-node
  `NODE_DAILY_CRON` and `NODE_WEEKLY_CRON` values. Codebase synchronization is
  derived automatically as two hours before `NODE_DAILY_CRON`; an optional
  `NODE_CODEBASE_SYNC_CRON` value overrides it. `special_updates.py` reads
  those assignments without executing the config and renders them into the
  managed workflow copies.
- `special_updates.py` owns only the files declared in
  `workflows/manifest.json`; node-specific workflows and `.gitignore` remain
  untouched.
- Writer workflows share one repository-wide concurrency group, stage only
  declared products, reject staged files at 95 MiB, create normal commits,
  rebase, and use a non-force push. Pages deployment is explicit and separate.
- Scheduled jobs materialize the exact codebase gitlink committed by the node.
  Moving to a new core revision is a deliberate operation that accepts an
  exact main-reachable commit SHA.
- Registry timestamps are UTC ISO-8601 values. Legacy local timestamps remain
  readable using the node timezone and are migrated as jobs succeed.

## Fleet management

`fleet/registry.toml` is the authoritative allowlist for active OSWM nodes.
Node schedules remain in each node's `config.py`; the fleet registry adds only
control-plane properties such as role, enabled state, rollout wave, branch,
and Pages URL.

The `Fleet status` workflow runs independently of node writers. It compares
the registered nodes with the current core revision, reads their managed-file
state, checks required workflow state and recent runs, evaluates the literal
daily and weekly schedules with a grace period, probes GitHub Pages, and
uploads `fleet/status.json` as an Actions artifact. It is intentionally
read-only and can inspect the current public fleet without a cross-repository
credential:

```bash
python -m fleet.reconcile \
  --registry fleet/registry.toml \
  --desired-sha "$(git rev-parse HEAD)" \
  --output fleet/status.json
```

Fleet rollout is pull-based and requires no PAT, GitHub App, repository secret,
or cross-organization credential. Each node's scheduled
`update_codebase.yml` wrapper calls the public reusable
`.github/workflows/node_codebase_sync.yml` workflow from core. The called job
runs in the node's context and uses only GitHub's short-lived, automatically
issued `GITHUB_TOKEN` to update that same node. It accepts either an exact
main-reachable SHA for manual recovery or the latest `oswm_codebase/main` SHA
for scheduled convergence.

The node schedule remains the rollout control: it is derived two hours before
that node's daily processing unless explicitly overridden. The reference node
can therefore remain the first observation wave and production nodes can use
later staggered schedules. Core `main` is the promotion channel, so its branch
protection must require `core_ci` before merge. Changes to node wrapper files
remain an explicit managed-workflow migration, but future updater logic changes
take effect centrally through the reusable workflow.

Runtime dependencies are locked for Python 3.12 in `requirements.txt` from
the human-maintained `requirements.in`. Development and CI use the parallel
`requirements-dev.in` / `requirements-dev.txt` pair.

## Node-scoped raster basemaps

Each complete node build renders **Positron-based** and **Dark Matter-based**
context maps from OpenFreeMap's OpenMapTiles source and publishes them as
`data/basemaps/light.pmtiles` and `data/basemaps/dark.pmtiles`. The filenames
remain stable for compatibility, while their style provenance is explicit in
the generation report. The Webmap offers these self-hosted raster archives
first, followed by live **OpenFreeMap Dark Matter** and **OpenFreeMap Positron**
vector styles as its final two basemap choices. Every raster zoom is rendered
separately for appropriate multiscale labels.
Labels use glyph-aware font selection with Noto Sans CJK as the Japanese,
Chinese, and Korean fallback, so names are rasterized as real glyphs rather
than missing-character boxes.
Generation starts at z16 and automatically steps down until both files satisfy
the fleet-wide 95 MiB safety limit; the chosen zoom and pinned source URL are
recorded in `data/basemaps/generation_report.json`.
Valid archives are preserved across ordinary daily derived-data resets to avoid
adding tens of megabytes of unchanged binaries to Git history. They regenerate
when the node boundary or renderer contract changes, when an archive is
missing or invalid, or explicitly with `OSWM_FORCE_BASEMAP_REGEN=true`.

## Webmap theme charts

The MapLibre Webmap includes a lower-left analysis control for every theme in
its style selector. Whole-node charts use the exact summary generated alongside
the PMTiles, while the optional **Visible area** scope estimates the current
viewport directly from rendered vector-tile features. Apache ECharts renders
the responsive SVG charts in the browser; no GeoJSON analytical source and no
Dashboard or Hazard Analysis dependency is introduced.

## Accessibility-aware routing

The static routing module supports a first-class shortest-distance baseline
plus wheelchair, blind/low-vision and elderly profiles, with optional
side-by-side route comparison. Profile judgments are maintained as plain
Python dictionaries and precomputed during node generation. The browser uses
a compact typed-array graph in a Web Worker for routing and PMTiles for network
rendering. A compact GeoParquet network remains available for expert scrutiny
without making GeoJSON part of the pipeline. See
[`routing/README.md`](routing/README.md) for the architecture, slope-source
hierarchy and calibration workflow.

## Pedestrian hazard analysis

The Hazard Analysis webmap evaluates the same normalized pedestrian network
for general pedestrians, wheelchair users, blind/low-vision pedestrians, and
older/reduced-mobility pedestrians. It publishes directional, evidence-backed
severity rather than collapsing missing information into a safety claim.
Global terrain context comes from the Copernicus GLO-30 and GLO-90 Cloud
Optimized GeoTIFFs in the AWS Open Data Registry. See
[`hazard_analysis/README.md`](hazard_analysis/README.md).

## Architecture

```text
OpenSidewalkMap project
├── oswm_codebase                    shared source submodule (this repository)
│   ├── assets/                      styles, symbols, homepage media, and branding
│   ├── dashboard/                   statistics and chart generators
│   ├── data_quality/                validation and completeness analysis
│   ├── datahub/                     static API, acquisition, and watcher/RSS
│   ├── generation/                  PMTiles, VRT, and routing-data generators
│   ├── hazard_analysis/             hazard policy, terrain overlays, and webmap
│   ├── metadata/                    ISO-aligned JSON profile and global generator
│   ├── routing/                     static routing demonstration
│   ├── runners/                     setup, daily, weekly, and custom pipelines
│   ├── webmap/                      MapLibre Webmap and scrutiny snapshots
│   ├── workflows/                   workflow templates copied into nodes
│   └── tests/                       lightweight automated validation
└── node repository
    ├── config.py                    node-specific area and tag configuration
    ├── oswm_codebase/               pinned Git submodule
    ├── data/                        generated raw/processed data and PMTiles
    ├── metadata/                    generated catalogue mirroring data/ structure
    ├── hub/, quality_check/         generated module outputs
    ├── statistics/                  generated dashboards
    ├── index.html, map.html          published entry pages
    └── .github/workflows/           node automation and Pages deployment
```

Generators run from the node root. They import shared code through the `oswm_codebase` submodule and write node-specific outputs beside it. A node therefore deploys a reproducible combination of its own commit and an explicitly pinned codebase commit.

## Current modules

| Module | Current role | Status |
|---|---|---|
| Webmap and scrutiny snapshots | MapLibre/PMTiles visualization, thematic styles, viewport-aware charts, legends, popups, and printable A4 analytical snapshots | Active |
| Dashboard/statistics | Altair/Vega charts for individual pedestrian layers and aggregated data | Active |
| Data quality | Tag-value checks, geometry checks, report tables, QA maps, and external-provider links | Active |
| Completeness | Multi-scale and temporal footway/sidewalk-to-road completeness analysis | Active; computationally and API intensive |
| Routing demo | Static route exploration & deprecated Streamlit prototype (`deprecated/streamlit_routing`) | Experimental / Deprecated |
| Hazard Analysis | Profile-specific pedestrian hazard screening and global terrain context | Experimental |
| Metadata catalogue | Deterministic ISO-aligned JSON catalogue and per-resource records in a sibling `metadata/` tree | Active |
| Data hub and static API | Human-readable hub plus serverless metadata, JSON, GeoParquet, PMTiles, VRT, and chart-spec endpoints | Active |
| Change watcher and RSS | Detects relevant OSM changes, helps skip unnecessary pipeline runs, and emits HTML/RSS/Atom-style outputs | Active |
| Acquisition | Discovers relevant mapping projects from supported third-party platforms | Active, dependent on external services |

`demos/`, `other/prototypes/`, and `other/for_future/` contain exploratory work. `deprecated/` contains frozen legacy implementations and generated snapshots; it is not part of an active node pipeline.

## Branding assets

Shared identity resources live under `assets/branding/`:

```text
assets/branding/
├── favicon_homepage.png
├── manifest.json
├── branding.js
├── banners/
└── logos/
    ├── page_logo.png
    ├── page_logo_clean.png
    ├── page_logo_dark_clean.png
    ├── project_logo.png
    └── project_logo_100px.png
```

`manifest.json` is the canonical registry. Its paths are relative to the root of this repository, and consumers address them by semantic keys such as `favicon`, `logos.page_clean`, `logos.page_dark_clean`, and `logos.project` rather than duplicating filenames.

- Python generators use `branding.py` to resolve keys while generating a page. The generated HTML may contain the final relative URL.
- Browser-only pages use the static `assets/branding/branding.js` module, which fetches the same manifest and resolves paths relative to the codebase itself. No application server is required.
- The clean light page logo is used for printable output. The clean dark variant is used on the dark Webmap and routing surfaces. Project-logo variants serve compact headings and module cards.
- `banners` is reserved for clean shared banners; it is currently empty because no separate `*_clean` banner files exist on `main`.

Do not add a second path registry. Add or rename a shared identity asset in `manifest.json`, update consumers to use its semantic key, and run the manifest test. Paths must continue to work when this repository is mounted exactly as `oswm_codebase` inside any node.

The identical `assets/homepage/favicon_homepage.png` and the non-clean `assets/page_logo_dark.png` are retained only as unregistered legacy compatibility assets. Active code does not use them.

## Local development

### Prerequisites

- Git with submodule support;
- Python 3 and `venv`/`pip`;
- the Python packages in `requirements.txt`;
- GDAL command-line tools, including `ogr2ogr`, for tile/VRT and full pipeline work;
- Noto CJK fonts (`fonts-noto-cjk` on Debian/Ubuntu) for Japanese, Chinese,
  and Korean raster-basemap labels;
- Node.js 22+ and npm for the JavaScript tests (ECharts is a test-only dependency);
- a local HTTP server for browser smoke tests (Python's standard library is sufficient).

For integration work, start with a node so relative paths and generated outputs are exercised in their real topology. From a checkout of this codebase:

```bash
git clone https://github.com/kauevestena/opensidewalkmap_beta.git
bash local_setup.sh opensidewalkmap_beta
cd opensidewalkmap_beta
source .venv/bin/activate
bash oswm_codebase/runners/daily.sh
```

The setup script reuses an existing build-engine checkout. For a thin node it clones core `main` by default. Set `OSWM_CORE_REF` to a branch or tag before running it to select another revision. For a legacy node it uses the recorded submodule commit. Use Python 3.12 with the locked requirements.

The daily runner creates the boundary when needed, seeds the city checkpoint from Geofabrik, and applies regional diffs on later runs. Keep `data/replication/city.osm.pbf` and its refresh receipt between runs. A local build uses a 90-day full-refresh interval by default. Set `OSWM_REPLICATION_SCHEDULE` to a local copy of the index map's `data/regional_refresh.csv` to mirror the hosted quarterly slot.

### First build for a new node

1. Create the node from the [reference template](https://github.com/kauevestena/opensidewalkmap_beta), install the local build engine, and edit `config.py` for the city. Set `CITY_SHORTNAME` to the ID you will register in the index map, and set the city boundary and GitHub repository details.
2. From the new node root, review `python oswm_codebase/node_outputs.py --root . reset-node`, then run it with `--apply` to clear the template's generated products and checkpoint. Commit the configured node and removal of inherited data before running hosted builds.
3. Run `bash oswm_codebase/runners/daily.sh` for a local preview. To publish through GitHub Actions, register the node and an unused refresh day in the [index map](https://github.com/kauevestena/opensidewalkmap), enable GitHub Actions as the Pages source, and run **data_daily_updating**. It finds the configured `CITY_SHORTNAME` in the refresh table and dispatches Pages after a successful publication commit.

To develop this repository from within a node, create or check out the desired branch inside `oswm_codebase/`, but run generators from the node root because their inputs and outputs are node-relative:

```bash
git -C oswm_codebase switch -c my-codebase-branch

python oswm_codebase/webmap/create_webmap_new.py --development
python oswm_codebase/webmap/snapshot/generate_snapshot_summary.py
python oswm_codebase/metadata/metadata_generation.py
python oswm_codebase/datahub/datahub_index_generator.py
```

The full runners are available when the node data and external dependencies are configured:

```bash
bash oswm_codebase/runners/setup.sh
bash oswm_codebase/runners/daily.sh
bash oswm_codebase/runners/weekly.sh
```

These pipelines can download data and rewrite many committed node outputs. Review the node diff before committing.

## Testing and validation

From a standalone `oswm_codebase` checkout:

```bash
python tests/test_branding_manifest.py
python -m unittest tests.test_metadata_generation
python -m unittest discover -s tests/webmap_snapshot -p 'test_*.py'
python -m unittest discover -s tests/webmap_theme_charts -p 'test_*.py'
npm ci --ignore-scripts
npm test
git diff --check
```

The branding test rejects duplicate JSON keys, unsafe or duplicate paths, missing files, an incomplete logo contract, and requested assets left at their former locations.

The chart-control tests load the official ECharts ESM artifact selected by the
Webmap template from the locked npm package. They check real SVG bars and labels
for exact dataset totals and live viewport updates, using an SSR renderer and a
small map/DOM fixture. Keep the official `dist/echarts.esm.min.js` browser import:
the CDN-generated `+esm` module splits ZRender class identities and can produce
empty SVGs even when chart initialization and data loading succeed. After a node
rebuild, also check both chart scopes and pan/zoom updates in a WebGL2 browser.

For static smoke testing, serve the node root—not the submodule directory—so the same relative URLs used by GitHub Pages are exercised:

```bash
python3 -m http.server 8000
```

Then inspect at least:

- `http://localhost:8000/` — node homepage;
- `http://localhost:8000/map.html` — Webmap and snapshot composer;
- `http://localhost:8000/oswm_codebase/routing/routing_demo.html` — routing page;
- `http://localhost:8000/statistics/index.html` — dashboard;
- `http://localhost:8000/quality_check/oswm_qc_main.html` — data-quality entry point;
- `http://localhost:8000/hub/index.html` — data hub.

Use browser developer tools to confirm that `assets/branding/manifest.json`, both light and dark page logos, project logos, favicon, and any registered banners return HTTP 200.

## Creating or updating a node

The reference node's [README](https://github.com/kauevestena/opensidewalkmap_beta#readme) documents recursive cloning, configuration, generation, publication, troubleshooting, and deliberate submodule pinning. The essential update pattern is:

```bash
git submodule sync --recursive
git submodule update --init oswm_codebase
git -C oswm_codebase fetch origin
git -C oswm_codebase checkout <tested-codebase-commit>
git add oswm_codebase
git commit -m "chore: update oswm_codebase"
```

Do not leave the submodule on an unrecorded local branch and assume a node clone will reproduce it. The gitlink stored by the node is the contract.

## Contributing

- Open changes against the shared codebase for reusable logic and assets; keep node-specific configuration and outputs in the node.
- Change committed generated pages through their generators whenever possible, then regenerate and review the result.
- Preserve static hosting and submodule-relative paths.
- Add focused tests or smoke checks for behavior you change.
- Keep prototypes and deprecated implementations clearly labelled.

Project links:

- [Main OpenSidewalkMap repository](https://github.com/kauevestena/opensidewalkmap)
- [OpenSidewalkMap GitHub organization](https://github.com/opensidewalkmap)
- [Reference node](https://github.com/kauevestena/opensidewalkmap_beta)
- [Issues for this codebase](https://github.com/kauevestena/oswm_codebase/issues)

This repository is distributed under the terms in [LICENSE](LICENSE).
