# Catapult parameter search

This module optimizes control and slider parameters for a fixed-topology Besiege catapult. It reuses the repository's batch runner, so one optimizer population can share a game launch while retaining independent controls and telemetry.

## Temporary local fixed machine

Until the team's outer-search interface is available, generate the reproducible
27-part powered catapult candidate used for local small-search development:

```powershell
..\.venv\Scripts\python.exe -m optimization.catapult.fixed_machine `
  --flip-spinner --output datacache\catapult\fixed_compact
```

This writes the `.bsg`, authoritative build history, role/GUID manifest, and a
ready-to-run `experiment.json` under `datacache/catapult/fixed_compact`. The generated
files are local ignored artifacts; the generator is the source of truth. The
two search parameters are counterweight mass and the shared base ballast mass.
The candidate config requires an ascent above the starting height before first
ground contact. It measures range from confirmed separation from the cup to
first ground contact and rejects excessive base movement or missing landings.

Validate and run a small random search with:

```powershell
..\.venv\Scripts\python.exe -m optimization.catapult.runner validate `
  datacache\catapult\fixed_compact\experiment.json

..\.venv\Scripts\python.exe -m optimization.catapult.runner search `
  datacache\catapult\fixed_compact\experiment.json `
  --method random --evaluations 8 `
  --output datacache\catapult\random-001
```

The temporary generator is intentionally separate from the optimizer. When the
outer-search group publishes its interface, replace only the machine/manifest
provider and continue using the same experiment, evaluator, scoring, and search
pipeline.

## High-arc trebuchet analogue

The original compact cup machine can release after the arm apex and therefore
produce a long but downward shot.  Generate the separate, in-game high-arc
model without overwriting that baseline:

```powershell
..\.venv\Scripts\python.exe -m optimization.catapult.trebuchet_machine `
  --output datacache\catapult\trebuchet-high-arc-stable
```

This 47-block model uses a raised pivot, a two-log long arm, a short
counterweight arm, a rigid in-game release stop, and two layers of frame
ballast.  Its strict scorer also requires a positive release elevation,
continued ascent after separation, a minimum flight time, first landing/rest,
and bounded frame displacement.  These criteria prevent a downward strike or
post-impact rolling distance from winning the search.

```powershell
..\.venv\Scripts\python.exe -m optimization.catapult.runner search `
  datacache\catapult\trebuchet-high-arc-stable\experiment.json `
  --method random --evaluations 4 --seed 37 `
  --output datacache\catapult\trebuchet-high-arc-stable-search-002

..\.venv\Scripts\python.exe -m optimization.catapult.runner repeat `
  datacache\catapult\trebuchet-high-arc-stable\experiment.json `
  datacache\catapult\trebuchet-high-arc-stable-search-002\search_result.json `
  --count 3 --output datacache\catapult\trebuchet-high-arc-stable-repeat-001
```

The geometry is a Besiege research analogue, not a real-world construction
plan.  The powered axle and rigid stop substitute for dynamics that the allowed
game-part subset cannot reproduce as a true sling and release pin.

## Required machine information

Export the fixed machine as a `.bsg`, then identify the GUIDs for:

- the Boulder projectile;
- at least one stationary base block (normally the Starting Block);
- every controlled Spring, Spinning Block, Wheel, Suspension, or Ballast;
- optionally the Bomb Holder.

Inspect a machine from the control directory with:

```powershell
cd control
uv run python -m besiege_cli inspect-machine --bsg path\to\catapult.bsg --verbose
cd ..
```

Copy `experiment.example.json` to an untracked experiment directory under `datacache/`, replace the placeholder paths/GUIDs, and use the actual slider bounds published by the game. Do not guess slider limits.

## Validate and run

From the repository root:

```powershell
uv run python -m optimization.catapult.runner validate datacache\catapult\experiment.json
uv run python -m optimization.catapult.runner search datacache\catapult\experiment.json `
  --method random --evaluations 32 --output datacache\catapult\random-001
uv run python -m optimization.catapult.runner search datacache\catapult\experiment.json `
  --method cma-es --generations 10 --population 8 --output datacache\catapult\cma-001
```

Use the native `buildarena.search.Parameter` and `Template` lifecycle while
retaining CMA-ES for ordered numeric parameters with:

```powershell
uv run python -m optimization.catapult.runner search `
  datacache\catapult\trebuchet-high-arc-stable\experiment.json `
  --method template-cma --generations 10 --population 8 `
  --output datacache\catapult\template-cma-001
```

`template-cma` is now a compatibility wrapper around the repository-level
`buildarena.search.run_cma_search` implementation.  It declares this local
experiment's ranges as finite native parameter grids, snaps each continuous
CMA-ES proposal to the nearest legal value, and uses the standard
build/control/evaluate lifecycle.  The named telemetry extractor records
projectile, holder, and base feedback for every run.  Generic templates must
explicitly list the ordered numeric parameters passed to CMA-ES; topology and
categorical values remain fixed at defaults supplied by the outer search.

Each run writes `trials.csv`, `search_result.json`, and one directory per simulation candidate. Missing required telemetry produces an unscored trial, excluded from ranking and CMA updates. An observed task failure receives `scoring.failure_score`.

The scorer uses the projectile's first post-apex ground crossing, not its final rolling position. Its headline objective is forward range minus lateral-error and base-motion penalties. Keep all algorithms on the same machine, scoring configuration, simulation budget, and random-seed protocol for a fair comparison.

The generated high-arc development machine now records a native
`BuildArenaSuperflat.blv` path and per-candidate feedback tracks for the base,
projectile, holder, and powered axle.  `template-cma` forwards the native level
to the normal CLI, lets compatible candidates share one batch run, and returns
the extracted track preview in each trial's metrics.  This remains a temporary
small-search test fixture; replace its machine and parameter table when the
outer-search handoff format is ready.
