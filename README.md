# Winnow

Company-research data collection over Glassdoor's undocumented BFF JSON endpoints — no login, no
Selenium. Two things it does:

1. **Reviews** — given a company, pull *all* of its Glassdoor reviews and prove completeness against
   the company's own stated total. One clean Glassdoor-native JSON file per company.
2. **Hiring discovery + velocity** — find companies hiring for a role, gate them by size/HQ, then
   track how their hiring changes over time (ramping up? freezing? churning?).

Every endpoint shape is verified against live responses before it's trusted — Glassdoor's BFF is
undocumented and adversarially maintained. See [`VERIFY.md`](VERIFY.md) for what each probe proved.

## Setup

```bash
uv venv
uv pip install -e .
```

## Pipeline

```
discover.py  →  candidates.json  →  (you curate)  →  watchlist.json
     │                                                     │
     │ winnow.py per company                               │ track.py (collect, repeat)
     ▼                                                     ▼
data/<company>.json  (full reviews)               intervals/  (hiring over time)
                                                           │ diff.py (analyze)
                                                           ▼
                                                  velocity report / --json
```

### 1. Discover companies — `discover.py`

Find companies hiring for a role and gate to a target size band, with a human checkpoint.

```bash
uv run python discover.py                          # SWE roles in Austin (default)
uv run python discover.py --national --us-only     # nationwide, US-HQ companies only
uv run python discover.py --hq-in "Austin, TX"     # true-local (HQ, not just "hiring here")
uv run python discover.py --sort tz                # earlier-than-Central timezones first
```

Writes `candidates.json` with each company's size, HQ, sector, open roles, and a description.
Review it, drop what you don't want.

### 2. Collect reviews — `winnow.py`

```bash
uv run python winnow.py "Indeed"
uv run python winnow.py --employer-id 100561 --name Indeed
```

Paginates the reviews BFF with dedup + completeness/throttle/resume logic, writes
`data/<slug>.json` with an honest `collection{}` self-report.

### 3. Track hiring velocity — `track.py` → `diff.py`

Curate a `watchlist.json` (a list of `{employerId, name}` from `candidates.json` — see
`watchlist.example.json`), then run `track.py` repeatedly. It folds each company's current open
roles into a compressed interval store; `diff.py` derives the trends.

```bash
uv run python track.py                  # fold the watchlist into intervals/
uv run python diff.py                   # per-category + company-wide velocity
uv run python diff.py --json            # structured output (for a future dashboard)
```

To run it on a schedule: `uv run python install_schedule.py` generates a launchd plist (paths
filled for your machine), then load it as the command prints.

## How the velocity tracking works (and what it can't know)

Three layers, each ignorant of the one above — so a dashboard can be added later without touching
collection or analysis:

- **Collect (`track.py`)** — the only thing that hits Glassdoor. Stores *facts*: which posting was
  open, when. Date-range compressed (one record per posting with `openedOn`/`endedOn`, not a copy
  per run).
- **Analyze (`diff.py`)** — never touches the network. *Derives* every metric (open count, average
  posting age, opened/closed, 7-day moving average) at three scopes: per job category, company-wide,
  and an optional "compatible" subset.
- **Present** — a dashboard over `diff.py --json`. Not built yet; the structured output is the seam.

**What it answers:** is a company ramping up (open count rising), filling roles (count falling), or
ghost-churning (count flat but postings reposting — flagged via the avg-age reset).

**What no public data can answer:** how many *seats* sit behind one posting. There is no
"number of openings" field in Glassdoor's data or even LinkedIn's structured schema —
`jobRequisitionId` there is a *dedup* key, not a count. So a real second seat and a reposted
duplicate look identical. The tracker surfaces the evidence (count, age, sponsored flag) and lets
you judge per company; it never fakes a verdict it can't support. Details in
[`VERIFY.md`](VERIFY.md).

## Files

| File | Role |
| --- | --- |
| `winnow.py` | Reviews collector + shared session/decoding helpers |
| `discover.py` | Stage A (jobs) + Stage B (size/HQ gate) discovery → `candidates.json` |
| `enrich.py` | Keyless company descriptions (website + Wikipedia chain) |
| `track.py` | Hiring-velocity collection → interval store |
| `diff.py` | Hiring-velocity analysis (derives metrics from the store) |
| `install_schedule.py` | Generates the launchd plist for scheduled tracking |
| `probe.py` | Throwaway diagnostic — walks the endpoint chain vs. the spec |

`SPEC.md` is the original specification; `VERIFY.md` records what's been confirmed against live
data (trust it over the spec where they differ).

## Status

Reviews collection, discovery, enrichment, and velocity tracking are built and verified live.
Deferred: the "compatible roles" allowlist (built from real `normalized` values once data accrues),
a scheduled cadence (the plist exists; wire after manual runs prove the store out), and a
presentation dashboard.
