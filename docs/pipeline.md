# Data pipeline (for whoever maintains the dataset)

Everything runs on ganymede2 from `/titan/frodrigues/scint_labeler`:

```
/titan/frodrigues/scint_labeler/
  code/        git clone of this repository (pull, never edit here)
  env/         Python 3.11 env: scintkit (GitHub main), flask, plotly, pyyaml
  inventory/   files.parquet, receivers.csv, coverage.parquet (raw archive scan)
  ref/         kp_ap_f107.txt (GFZ Kp, ap, F10.7)
  days.csv     the chosen receiver-days and why each was chosen
  products/<receiver>/<YYYYMMDD>/   minute, second, highrate parquet + meta.json
  events/      events.parquet (and dated copies of earlier indexes)
  labels/      <user>.jsonl label logs, settings/<user>.json
  exports/     merged label tables written by `scintlab export`
  logs/        SLURM and setup logs
```

Commands below use `S=/titan/frodrigues/scint_labeler/env/bin/scintlab` and run
from `/titan/frodrigues/scint_labeler`.

## 1. Update the code

GitHub (`qwsae10/scintpi-labeler`) is the only shared remote. Push to `main`
(small fixes) or open a pull request (larger changes) from a laptop. Once the
change is on `main`, pull it on ganymede:

```bash
git -C code pull --ff-only
```

`code/` pulls from GitHub over HTTPS, so it needs no GitHub login. Its git
directory is group-writable, so any `uars` member can run the pull.
`core.fileMode` is off there, because group permission changes would otherwise
show up as local edits and block the pull. Restart any running `scintlab serve`
to load the new code.

## 2. Inventory the raw archive

```bash
$S inventory
```

This scans `/mfs/io/groups/uars/scintpi/sc*` for ScintPi 2/3 files
(`scintpi{2,3}_YYYYMMDD_HHMM_<lon>_<lat>_v<fw>.bin[.zip]`) and ScintPi 4 SBF files
(`scNNN/YYYYMMDD/<prefix><doy><h><mm>.<yy>_`). It also assigns each file a
receiver code from scintkit's station registry, by coordinates (ScintPi 2/3) or
by SBF prefix (ScintPi 4). It takes about 20 minutes.

- Receivers are often tested at UTD before deployment, so their first files
  carry Dallas coordinates and match US-TX1. Each receiver keeps only the
  files in its main station folder.
- Receivers missing from the registry get `<folder>-<type>` codes (for
  example `sc015-sc2`, the Taiwan ScintPi 2). They are kept only if they have
  nonzero coordinates, at least 60 files, and no larger same-type receiver
  within 3 km.
- `sc004` (solar receiver) and `solarScintPi` are excluded in the config.

## 3. Choose days

```bash
$S fetch-indices            # GFZ Kp/F10.7 into ref/
$S select-days              # writes days.csv (refuses to overwrite without --overwrite)
```

Each receiver gets 8 days, as consecutive pairs (the sidereal-repeat tab needs
the neighbouring day):

1. 2024-05-10/11 and 2024-10-10/11 when the receiver has data (`forced`).
2. Low-latitude receivers (|dipole magnetic latitude| < 30°) get two pairs in
   their sector's plasma-bubble season with F10.7 ≥ 120 (`season`) and one
   pair with daily max Kp ≥ 6 (`storm`). Mid-latitude receivers get two storm
   pairs.
3. Random pairs fill the rest (`random`).

The draw is seeded (`sampling.seed`). A day is eligible with at least 20 h of
nominal file coverage. The first run gave 342 days on 43 receivers.

## 4. Process

```bash
N=$(($(wc -l < days.csv) - 1))
sbatch -p rodrigues -c 2 --mem=40G --array=0-$((N-1))%12 -J scintlab code/cluster/process_days.sbatch $N
```

One task per day. Finished days (with `meta.json`) are skipped on reruns. To
redo one day:
`sbatch -p rodrigues -c 2 --mem=40G code/cluster/process_one.sbatch TE-HO3 2024-10-10 --overwrite`.

Per receiver-day:

- **ScintPi 3 and 4**: scintkit's chain (raw → lvl0 → receiver epochs →
  signals → cycle-slip repair → 6th-order 0.1 Hz Butterworth high-pass →
  receiver clock = median over satellites above 10° → minute products). Files
  are joined into blocks (4 h ScintPi 3, 2 h ScintPi 4) before filtering, so
  15-minute SBF files do not get a filter edge every 15 minutes.
- **ScintPi 4** needs `bin2asc` from `module load rxtools/25.0.0` (Apptainer).
  The batch scripts load it. Stations whose SBF files lack the SatVisibility1
  block get elevation and azimuth from TECbase SP3 orbits
  (`/titan/frodrigues/tecbase/nav`) before the clock estimate.
- **ScintPi 2**: `scintlab.sc2` reads the 20-byte records (scintkit has no
  ScintPi 2 reader). L1 C/N₀ only, so S4, τ and C/N₀ but no phase, σφ, L2 or TEC.
- **τ (tau1e)**: first lag where the normalized autocorrelation of the linear
  intensity 10^(C/N₀/10) falls below 1/e, linearly interpolated between lags,
  per satellite-minute with at least 50 s of samples. scintkit's own `tau`
  (0.5 level) is also stored.
- **Candidates**: S4 on channel 1 > 0.2, elevation > 5°, S4 quality flag 0.
  The full-rate C/N₀ and clock-removed phase of candidate satellites are
  kept from 30 min before to 30 min after their candidate minutes.

## 5. Build the event index

```bash
$S build-events
```

Candidate minutes of one receiver and satellite form one event when at most
5 minutes are missing between them (`candidates.bridge_gap_minutes`, chosen
2026-11-11; this roughly halves the count by merging fragments of one pass).
`n_minutes` counts candidate minutes, `span_minutes` the whole event, and
`candidate_minutes` lists them; the minute export marks bridged minutes with
`is_candidate = false`.
Each event gets a stable random `queue_rank` and a `stratum` (receiver ×
peak-S4 bin 0.2/0.3/0.5 × max-elevation bin 10/20/30°). The default queue
order (`strat_rank`) gives the receivers equal turns, and each receiver takes
one event from each of its strata in turn. Every site is therefore sampled
about equally however many events it has (until 2026-12-04 the strata used
receiver type, and one multipath-heavy site took 23% of the labels). Weak,
low-elevation events (about 70% of all events) do not use up the
labeling time, and the export carries `stratum_weight` = events in stratum /
events labeled in stratum, for unbiased class fractions and scores. Rebuilding keeps the old index as
`events_<time>.parquet`. Event ids depend only on receiver, satellite, start
and end, so labels stay attached as long as the candidate rule is unchanged.
`scintlab requeue` recomputes only the order and strata of the installed
index (no rebuild). Labels made under an earlier order stay valid: within a
stratum they are a prefix of the same random order, so a receiver that is
already well labeled comes back only once the others have caught up.
After rebuilding, press nothing: running apps reload on restart (or POST
`/api/reload`).

Consecutive processed days of a receiver are grouped together, so an event
running over UTC midnight is one event (`crosses_midnight`). An event within a
bridge gap of midnight whose neighbouring day is not processed is marked
`cut_at_day_edge`: it may continue there unseen. (Indexes built before
2026-11-16 cut every such event at midnight into two.)

### Rebuild with data quality (one job)

```bash
sbatch -p rodrigues -c 8 --mem=40G -J audit code/cluster/audit_events.sbatch
```

`scintlab audit-events --install` (what the job runs) rebuilds the index with
events joined over midnight, measures every event's 1 s data, installs both,
and writes a report. Restart running `scintlab serve` processes afterwards.
Add `--no-install` to the sbatch line to get only the report.

Installed in `events/`:

- `events.parquet`, the rebuilt index (the previous one is kept, dated).
- `quality.parquet`, per event: `frac_snr1`, `frac_snr2`, `frac_tec` (share
  of the event's seconds with L1 C/N₀, channel-2 C/N₀, TEC), `max_gap_s`,
  `ends_in_loss_of_lock` and `starts_after_gap` (the satellite's data stops
  or starts within 2 min of the edge, for 2 min, while ≥ 3 other satellites
  are tracked and it is not setting). The app joins it to the index.
- `id_map.csv`, old id → current id for events merged over midnight. Label
  lines keep the id they were saved with; the app reads them through this
  map, so a decision on half of a merged event shows on the merged event.
  Maps of earlier rebuilds are carried forward.

In `events/audit_<time>/`: `report.txt` (ids kept and merged, the labels on
merged events, how many events have 1–3 candidate minutes, low coverage, long
gaps, a second band, TEC or a loss of lock, and for a grid of rules how many
events each leaves and what decisions the hidden ones have), `id_map.csv`,
`labels_affected.csv`, `quality.parquet`, `events_rebuilt.parquet`.

The queue's **Data quality** filters (minimum candidate minutes, L1 coverage,
longest gap, loss of lock at the edge, 2nd band, TEC, cut at a day edge) use
these columns; events not measured pass them. Their defaults are
`queue_filters` in the config (2 minutes and 80 % L1 coverage); the progress
bar counts only the events the data filters leave.

## 6. Progress and export

```bash
$S stats            # progress for the current user
$S export           # exports/labels_<time>.csv|parquet and minute_labels_<time>.parquet
```

The export has one row per event and labeler. `final_label` is the reviewer's
label when there is one, otherwise the labeler's. The minute table expands
every event into minutes and applies segment labels, for scoring a
per-minute classifier.

`stratum_weight` describes the **population the queue offers by default**:
the events passing `queue_filters` in the config and the default elevation
mask (`display.elevation_mask_deg`), because that is what the labeled sample
is drawn from. Within it, weight = population events in the stratum ÷ events
the labeler labeled in it, so the weights of a labeler add up to the
population. `in_population` marks each row; rows labeled outside it (with
other filters) get no weight. `labels_<time>_population.json` records the
rules and the counts. Change `queue_filters` and the population changes with
it, so keep the config fixed while a labeled set is being built.

## Configuration

`scintlab/default_config.yaml` holds every threshold. Override keys in
`/titan/frodrigues/scint_labeler/config.yaml` (shared) or a file named by
`$SCINTLAB_CONFIG`. `$SCINTLAB_DATA_ROOT` points the tools at another project
folder (for example a local copy for development).

## Known limitations

- The ScintPi 2 time stamp is taken as UTC time of day. This was checked
  against the co-located ScintPi 3 at Tegucigalpa: subtracting 18 leap seconds
  left the ScintPi 2 data about 18 s early (see `scintlab/sc2.py`).
- SP3 geometry exists only up to the last TECbase orbit day (2026-10-25 at
  setup). Later ScintPi 4 days without SatVisibility1 have no elevation and
  therefore no candidates.
- The high-pass filter is causal and scintkit flags σφ within 180 s of an arc
  edge or gap. Flagged σφ is drawn as grey open circles.
- GLONASS σφ is always flagged by scintkit.

## Adding a labeler

1. They need a ganymede2 account and membership in the `uars` group
   (`/titan/frodrigues` is `drwxrws--- root:uars`). Ask CIRC or a `uars`
   group admin to add them.
2. `labels/` and `labels/settings/` are setgid and group-writable (`2775`),
   so their label file is created on first save.
3. Send them `docs/connecting.md` and `docs/labeling_guide.md`.
4. To make someone a reviewer, add their NetID to `labels.reviewers` in
   `/titan/frodrigues/scint_labeler/config.yaml`.

## Offline snapshots

To let someone try the labeler without a ganymede account:

```bash
srun -p rodrigues -c 1 --mem=16G -t 60 $S snapshot --n 50   # first 50 of the stratified queue above 10°
$S snapshot --n 30 --receiver TE-HO3 --receiver BR-RS1 --elev-mask 20 --out snapshots/demo_small
```

The snapshot is fully interactive for windows up to ±30 min. It includes all
satellites around each event, the same satellite on the neighbouring days
(sidereal tab), the event's 20 Hz data and the day's minute table (sky maps).
The Network tab has only the receivers in the snapshot. Copy the zip to the
laptop:

```bash
scp <netid>@ganymede2.utdallas.edu:/titan/frodrigues/scint_labeler/snapshots/<name>.zip .
```

The recipient unzips it and runs `bash run_mac_linux.sh` (macOS/Linux) or
`run_windows.bat`. The first run makes `.venv` and installs numpy, pandas,
pyarrow, pyyaml, flask and plotly (internet needed once). Their labels end up
in `labels/<their user>.jsonl` inside the snapshot. To merge, copy that file
to `/titan/frodrigues/scint_labeler/labels/` under a name that is not already
used.
