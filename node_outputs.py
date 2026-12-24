#!/usr/bin/env python3
"""Canonical OSWM generated-output reset, validation, and staging contract."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from completeness_storage import HISTORY_DIR


INITIALIZATION_RESET_PATHS = (
    "data",
    "metadata",
    "stac",
    "hub",
    "quality_check",
    "statistics",
    "statistics_specs",
    "map.html",
    "webmap_params.json",
    "global_params.json",
    "run_log.txt",
    "run_log_full.txt",
    "oswm-build.json",
    "oswm_runtime",
)

DERIVED_RESET_PATHS = (
    "data/processed",
    "data/tiles",
    "data/data_quality",
    "data/routing",
    "data/hazard_analysis",
    "data/snapshots",
    "data/vrts",
    "metadata",
    "stac",
    "hub",
    "quality_check",
    "statistics",
    "statistics_specs",
    "map.html",
    "webmap_params.json",
    "global_params.json",
    "oswm-build.json",
    "oswm_runtime",
)

PRESERVED_DURING_DERIVED_RESET = ("quality_check/keys_without_wiki.json",)

VERSIONING_OUTPUTS = (
    "data/updates/versioning/sidewalks_versioning.json",
    "data/updates/versioning/crossings_versioning.json",
    "data/updates/versioning/kerbs_versioning.json",
    "data/updates/versioning/other_footways_versioning.json",
)

REQUIRED_DATA_OUTPUTS = (
    "data/index.json",
    "data/boundaries/infos.json",
    "data/boundaries/polygon.geojson",
    "data/boundaries/polygon.parquet",
    "data/raw/sidewalks.parquet",
    "data/raw/crossings.parquet",
    "data/raw/kerbs.parquet",
    "data/raw/other_footways.parquet",
    "data/processed/sidewalks.parquet",
    "data/processed/crossings.parquet",
    "data/processed/kerbs.parquet",
    "data/processed/other_footways.parquet",
    "data/tiles/sidewalks.pmtiles",
    "data/tiles/crossings.pmtiles",
    "data/tiles/kerbs.pmtiles",
    "data/tiles/tile_generation_report.json",
    "data/basemaps/light.pmtiles",
    "data/basemaps/dark.pmtiles",
    "data/basemaps/generation_report.json",
    "data/routing/network.parquet",
    "data/routing/network.oswmg",
    "data/routing/network.pmtiles",
    "data/routing/profiles.json",
    "data/routing/metadata.json",
    "data/routing/tile_generation_report.json",
    "data/hazard_analysis/profiles.json",
    "data/hazard_analysis/metadata.json",
    "data/hazard_analysis/terrain.json",
    "data/hazard_analysis/hazard.pmtiles",
    "data/snapshots/node_summary.json",
    "data/updates/index.html",
    "metadata/index.json",
    "statistics_specs/index.json",
    "global_params.json",
)

REQUIRED_QUALITY_OUTPUTS = (
    "quality_check/index.json",
    "quality_check/index.html",
    "quality_check/oswm_qc_main.html",
    "quality_check/oswm_qc_external.html",
    "quality_check/map.html",
    "quality_check/completeness/index.html",
    "quality_check/completeness/data.json",
)

REQUIRED_PUBLIC_PAGES = (
    "index.html",
    "map.html",
    "statistics/index.html",
    "hub/index.html",
    "hub/API/index.html",
    "hub/acquisition/index.html",
    "hub/watcher/index.html",
)

REQUIRED_HUB_OUTPUTS = (
    "hub/acquisition/results.json",
    "hub/watcher/feed.xml",
    "hub/watcher/changesets.xml",
)

# Canonical post-generation manifest used by runners, decisions, audits, and tests.
REQUIRED_OUTPUTS = (
    *REQUIRED_DATA_OUTPUTS,
    *REQUIRED_QUALITY_OUTPUTS,
    *REQUIRED_PUBLIC_PAGES,
    *REQUIRED_HUB_OUTPUTS,
    "webmap_params.json",
    "oswm-build.json",
    "oswm_runtime/runtime_manifest.json",
)

STAGE_PROFILES = {
    "setup": (
        ".github/workflows",
        ".oswm-managed-files.json",
        "README.md",
        "index.html",
        "metadata",
        "stac",
        "hub",
        "oswm_runtime",
    ),
    "daily": (
        "data",
        "metadata",
        "stac",
        "hub",
        "quality_check",
        "statistics",
        "statistics_specs",
        "README.md",
        "index.html",
        "map.html",
        "webmap_params.json",
        "global_params.json",
        "oswm-build.json",
        "oswm_runtime",
    ),
    "weekly": (
        "data/processed",
        "data/data_quality",
        "data/updates",
        "metadata",
        "stac",
        "hub",
        "quality_check",
        "statistics",
        "statistics_specs",
        "index.html",
    ),
    "special": (".github/workflows", ".oswm-managed-files.json"),
    "custom": (
        "data",
        "metadata",
        "stac",
        "hub",
        "quality_check",
        "statistics",
        "statistics_specs",
        "README.md",
        "index.html",
        "map.html",
        "webmap_params.json",
        "global_params.json",
        "oswm-build.json",
        "oswm_runtime",
    ),
}


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def validate_node_root(root: Path) -> None:
    if root == Path(root.anchor):
        raise RuntimeError("Refusing to operate on a filesystem root")
    missing = [
        str(path)
        for path in (root / "config.py", root / "oswm_codebase")
        if not path.exists()
    ]
    if missing:
        raise RuntimeError(
            "Refusing to reset a directory that is not an OSWM node: "
            + ", ".join(missing)
        )


def reset_initialization(root: Path, *, apply: bool) -> dict[str, object]:
    """Remove all generated template state; dry-run unless *apply* is true."""

    validate_node_root(root)
    targets = [root / relative for relative in INITIALIZATION_RESET_PATHS]
    existing = [path for path in targets if path.exists() or path.is_symlink()]
    if apply:
        for path in existing:
            _remove(path)
        registry = root / "data/updates/registry.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text("{}\n", encoding="utf-8")
    return {
        "mode": "apply" if apply else "dry-run",
        "paths": [str(path.relative_to(root)) for path in existing],
    }


def reset_derived(root: Path) -> list[str]:
    """Remove derived state before a complete regeneration."""

    validate_node_root(root)
    preserve_paths = PRESERVED_DURING_DERIVED_RESET
    if os.getenv("OSWM_REPLICATION_CHECKPOINT"):
        preserve_paths += (
            "quality_check/completeness/data.json",
            f"quality_check/completeness/{HISTORY_DIR}",
            "hub/watcher/changesets.xml",
            "global_params.json",
        )
    removed: list[str] = []
    with TemporaryDirectory(dir=root) as scratch:
        temporary = Path(scratch)
        preserved = [relative for relative in preserve_paths if (root / relative).exists()]
        try:
            for relative in preserved:
                target = temporary / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                (root / relative).rename(target)
            for relative in DERIVED_RESET_PATHS:
                path = root / relative
                if path.exists() or path.is_symlink():
                    _remove(path)
                    removed.append(relative)
        finally:
            for relative in preserved:
                source = temporary / relative
                if source.exists():
                    target = root / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source.rename(target)
    return removed


def terrain_raster_outputs(root: Path) -> tuple[str, ...]:
    """Return safe raster paths declared by an available terrain manifest."""

    manifest_path = root / "data/hazard_analysis/terrain.json"
    if not manifest_path.is_file():
        return ()
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Invalid terrain manifest: {manifest_path}") from exc
    if manifest.get("available") is not True:
        return ()
    profiles = manifest.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        raise RuntimeError("Available terrain manifest has no profiles")

    outputs: list[str] = []
    for profile_id, details in sorted(profiles.items()):
        relative = details.get("path") if isinstance(details, dict) else None
        expected = f"data/hazard_analysis/terrain_{profile_id}.png"
        if relative != expected:
            raise RuntimeError(
                f"Invalid terrain raster path for profile {profile_id!r}: {relative!r}"
            )
        outputs.append(relative)
    return tuple(outputs)


def required_outputs(root: Path) -> tuple[str, ...]:
    """Return fixed, terrain, and chart outputs required after generation."""
    outputs = list(REQUIRED_OUTPUTS)
    outputs.extend(terrain_raster_outputs(root))
    specs_root = root / "statistics_specs"
    if specs_root.is_dir():
        for spec in sorted(specs_root.rglob("*.json")):
            if spec.name == "index.json":
                continue
            chart = Path("statistics") / spec.relative_to(specs_root).with_suffix(".html")
            relative = chart.as_posix()
            if relative not in outputs:
                outputs.append(relative)
    return tuple(outputs)


def missing_required(root: Path) -> list[str]:
    return [
        relative
        for relative in required_outputs(root)
        if not (root / relative).is_file() or (root / relative).stat().st_size == 0
    ]


def missing_versioning(root: Path) -> list[str]:
    """Return missing or empty per-layer feature-versioning products."""
    return [
        relative
        for relative in VERSIONING_OUTPUTS
        if not (root / relative).is_file() or (root / relative).stat().st_size == 0
    ]


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=root, text=True, capture_output=True, check=check
    )


def stage_profile(root: Path, profile: str) -> list[str]:
    """Stage only existing or already tracked paths declared by *profile*."""

    if profile not in STAGE_PROFILES:
        raise ValueError(f"Unknown stage profile: {profile}")
    selected: list[str] = []
    for relative in STAGE_PROFILES[profile]:
        tracked = _git(root, "ls-files", "--", relative, check=False).stdout.strip()
        if (root / relative).exists() or tracked:
            selected.append(relative)
    if selected:
        _git(root, "add", "--", *selected)
    if profile == "weekly":
        # generate_api.py also rewrites indices outside the weekly data folders.
        # Include only those indices, not unrelated raw data or binary products.
        indices = {path.relative_to(root).as_posix()
                   for path in (root / "data").rglob("index.json")}
        indices.update(filter(None, _git(
            root, "ls-files", "-z", "--", "data/index.json",
            ":(glob)data/**/index.json",
        ).stdout.split("\0")))
        if indices:
            _git(root, "add", "--", *sorted(indices))
            selected.extend(sorted(indices))
    if profile in {"daily", "custom"}:
        basemap_outputs = [
            relative
            for relative in (
                "data/basemaps/light.pmtiles",
                "data/basemaps/dark.pmtiles",
                "data/basemaps/generation_report.json",
            )
            if (root / relative).is_file()
        ]
        if basemap_outputs:
            # Node templates may ignore generated binary data by default. These
            # size-validated archives and their report are public Webmap assets.
            _git(root, "add", "-f", "--", *basemap_outputs)
            selected.extend(basemap_outputs)
        terrain_rasters = [
            relative
            for relative in terrain_raster_outputs(root)
            if (root / relative).is_file()
        ]
        if terrain_rasters:
            # Node templates intentionally ignore generated rasters by default;
            # an available terrain layer is a declared deployable exception.
            _git(root, "add", "-f", "--", *terrain_rasters)
            selected.extend(terrain_rasters)
    return selected


def oversized_staged_files(root: Path, max_mib: float) -> list[dict[str, object]]:
    limit = int(max_mib * 1024 * 1024)
    result = _git(
        root,
        "diff",
        "--cached",
        "--name-only",
        "--diff-filter=ACMR",
        "-z",
    ).stdout
    oversized: list[dict[str, object]] = []
    for relative in (item for item in result.split("\0") if item):
        path = root / relative
        if path.is_file() and path.stat().st_size >= limit:
            oversized.append({"path": relative, "bytes": path.stat().st_size})
    return oversized


def _root(value: str) -> Path:
    return Path(value).resolve()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".", type=_root)
    subparsers = parser.add_subparsers(dest="command", required=True)
    reset_node = subparsers.add_parser("reset-node")
    reset_node.add_argument("--apply", action="store_true")
    subparsers.add_parser("reset-derived")
    subparsers.add_parser("manifest")
    subparsers.add_parser("require")
    subparsers.add_parser("require-versioning")
    stage = subparsers.add_parser("stage")
    stage.add_argument("profile", choices=sorted(STAGE_PROFILES))
    sizes = subparsers.add_parser("validate-sizes")
    sizes.add_argument("--max-mib", type=float, default=95)
    args = parser.parse_args(argv)

    if args.command == "reset-node":
        print(json.dumps(reset_initialization(args.root, apply=args.apply), indent=2))
    elif args.command == "reset-derived":
        print(json.dumps({"removed": reset_derived(args.root)}, indent=2))
    elif args.command == "manifest":
        print(json.dumps({"required_outputs": list(required_outputs(args.root))}, indent=2))
    elif args.command == "require":
        missing = missing_required(args.root)
        print(
            json.dumps(
                {
                    "required_outputs": list(required_outputs(args.root)),
                    "missing": missing,
                },
                indent=2,
            )
        )
        return 1 if missing else 0
    elif args.command == "require-versioning":
        missing = missing_versioning(args.root)
        print(
            json.dumps(
                {
                    "required_versioning_outputs": list(VERSIONING_OUTPUTS),
                    "missing": missing,
                },
                indent=2,
            )
        )
        return 1 if missing else 0
    elif args.command == "stage":
        print(json.dumps({"staged_paths": stage_profile(args.root, args.profile)}, indent=2))
    elif args.command == "validate-sizes":
        oversized = oversized_staged_files(args.root, args.max_mib)
        print(json.dumps({"limit_mib": args.max_mib, "oversized": oversized}, indent=2))
        return 1 if oversized else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
