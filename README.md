# Winnow

Find the company whose Glassdoor reviews are *real*.

A high average rating is cheap — almost anything north of 4.0 is propped up by HR-orchestrated
review pushes. Winnow treats the average as necessary but not sufficient. It feeds in many
companies, scores each on whether its review distribution looks **organically produced**, and lets
the genuine outlier fall out: high average *and* a trustworthy statistical signature.

![Winnow ranking companies on sample data by whether their reviews look organic](docs/demo.webp)

The name is the thesis. You don't pre-curate; you sift the whole pile.

The fakeness math is ported from [Momus](https://github.com/andres-al-campos/Momus) (a Google-Maps
review analyzer) and extended with signals only Glassdoor exposes — ex-employee vs.
current-employee sentiment, sub-rating coherence, and a rating trajectory over time.

Every endpoint is verified against live responses before it's trusted — Glassdoor's BFF is
undocumented and adversarially maintained. See [`docs/VERIFY.md`](docs/VERIFY.md) for what each
probe proved.

> **Legal.** Winnow reads Glassdoor's undocumented internal API, which is against Glassdoor's Terms
> of Service. It's published as a technical write-up of a data-collection and scoring approach, not
> as a service to run. The code is licensed under [AGPL-3.0](LICENSE); that license covers the code,
> not permission to use Glassdoor's API. No affiliation with or endorsement by Glassdoor.
>
> The repository holds no scraped data: reviews, scores and the dashboard are written to gitignored
> paths, and the demo above runs on invented companies.

## Setup

Install [uv](https://github.com/astral-sh/uv). `uv run` (used throughout below) creates the
environment and installs dependencies from `pyproject.toml`/`uv.lock` on first use, so there's no
separate install step. Keys for the optional sources (Adzuna, People Data Labs, OpenRouter) go in
the macOS Keychain; [`.env.example`](.env.example) lists each one and how to store it. The scripts import each other as plain sibling modules in `src/`, not as
an installed package.

## The pipeline

```
┌─────────────────────────────────────────────────────────────────────┐
│  ref/filter.json — the spine, what a candidate IS                   │
│  size band · US tz · rating floor · roles · review floor · depth    │
│  omega: {surplus_warmth: 0.60, perk_only_pct: -0.20,                │
│          negpos_ratio: 0.20, avg_floor: 3.7, terse_pctl: 10,       │
│          terse_dock: 0.5, invert_ratio: 1.0, invert_dock: 0.5}     │
└─────────────┬──────────────────────────────────┬────────────────────┘
   "what to look for"                     "who to keep + how deep"
              │                                   │
              ▼                                   ▼
discover.py  ───▶  candidates.json  ───▶  batch.py  ───▶  batch.csv + winnow.html
harvest employer   the pool               ① hiring gate    ranked table
ids off postings,                            (1 req; no core role → skip scrape)
gate size/tz/                                ② scrape  winnow.py  (~63s, newest
rating in code                               first; <120 reviews → skip on pg 1)
                                          ③ analyze  analyze.py  (0 network;
                                             floors + fakeness signature;
                                             stamps analyzed_at)
```

Scraped reviews go to `data/`, runtime files (candidate pool, caches, logs) to `var/`, and the
dashboard to `winnow.html` at the root. All three are gitignored and rebuilt by a re-scrape.

The filter that defines a candidate lives in one file, [`ref/filter.json`](ref/filter.json):
edit that, not the code. It's the single source of truth for both discovery (what to look for) and
analysis (review floor, scrape depth, Ω weights).

**One command, whole pipeline.** `--then-analyze` chains discovery straight into the scrape+analyze
pass, so a single run goes from the filter to the explorable dashboard: one input (the filter), one
output (`winnow.html`):

```bash
uv run python src/discover.py --graph --limit 60 --then-analyze   # filter → candidates → analysis
```

The steps below are the same pipeline run piecewise (useful for re-scoring or a scrape-only pass).

### 1. Discover — `discover.py`

Walk Glassdoor's company directory and keep only companies inside the filter: size band, US HQ in a
timezone range, rating floor, with excluded industries skipped.

```bash
uv run python src/discover.py --graph --limit 60     # 60 fresh candidates under ref/filter.json
uv run python src/discover.py --graph --min-rating 4.5
```

Writes `var/ledgers/candidates.json`. Glassdoor's server-side size and rating filters are *soft* (they leak
~20% out of band), so discovery re-checks size, timezone, and rating in code before keeping a
company.

### 2. Scrape + score the pool — `batch.py`

The main entry point. For each candidate: check it's **hiring a core role** (one cheap jobs call —
no core opening, no scrape), pull its reviews (`winnow.py`), score them (`analyze.py`), and emit one
comparable table across the whole pool. A final pass re-scores everything on disk and stamps
`analyzed_at`, so *scraped ⇒ analyzed* holds within a run.

```bash
uv run python src/batch.py --limit 100 --html        # scrape + score 100, write the dashboard
uv run python src/batch.py --coverage                # who's core-hiring but not yet analyzed
uv run python src/batch.py --rescore-only --html     # no scraping; rebuild the table from data/reviews/
uv run python src/batch.py --sort leaver_gap         # rank by the trust signal, not the average
```

- **`var/state/batch.csv`** — the ranked table.
- **`winnow.html`** — a self-contained dashboard (ranked list, per-company drill-down panel, and a
  full insights page per company with its review browser). Scores are baked in as JSON; it never
  calls Glassdoor. The review browser fetches `data/reviews/employer-*.json` on demand, so open it
  via `scripts/dashboard.sh` rather than double-clicking the file — browsers block `fetch()` over `file://`.

```bash
scripts/dashboard.sh         # serve + open winnow.html (plug and play)
scripts/dashboard.sh stop    # stop the local server
```

A thin company (below the review floor) is detected on page 1 and skipped after a single request,
so the scrape budget goes to review-rich companies first. The table gates on Glassdoor's
**published** rating, so a sub-floor company that leaked through the soft server filter never
reaches the artifact.

#### Watching a run

A backgrounded scrape writes a heartbeat (`var/logs/batch_progress.log`, `var/state/batch_status.json`). `progress.sh`
turns that into a live view — so you can tell *working* from *waiting on the rate limit* from *dead*
at a glance:

```bash
scripts/progress.sh          # follow the raw feed (tail -f)
scripts/progress.sh watch    # auto-refreshing summary panel
scripts/progress.sh once     # one snapshot
```

### 3. Score one company — `winnow.py` → `analyze.py`

```bash
uv run python src/winnow.py "FamilySearch"                          # → data/reviews/<slug>.json (full reviews)
uv run python src/analyze.py data/reviews/employer-239352-familysearch-org.json   # → the six-axis report
```

`winnow.py` paginates the reviews endpoint with dedup, completeness self-reporting, and
rate-limit-aware resume. `analyze.py` makes **zero** network calls — it reads the file and scores
it, so analysis is decoupled from collection and survives Glassdoor changing.

## How the scoring works

`analyze.py` scores each company on six axes. The thesis runs through all of them: a high average is
cheap, so the rare signal is whether the *shape* of the reviews looks like it came from real people.

| Axis | What it catches |
| --- | --- |
| **Naturalness** | Jaggedness of the star-count curve × low-star %. Orchestrated pushes produce an unnaturally smooth, low-star-starved distribution. The core fakeness tell. |
| **5-star panel** | Time-clustering of the 5-star reviews, current-employee skew, sub-rating variance — campaigns cluster in time and over-weight current staff. |
| **Word count** | Short glowing 5s vs. a wordier honest middle (padding tell). |
| **Coherence** | Per-review agreement between the star and the recommend/CEO/outlook dropdowns, plus the spread between those rates. |
| **Keyword sentiment** | Top salient terms colored by the star rating of the reviews they appear in. |
| **Gate** | Refuses any company without a complete scrape — a partial histogram would false-flag a real company. |

### The two trust signals that do the heavy lifting

Beyond the static axes, two signals from per-reviewer metadata caught what every average hides:

- **Leaver-gap** — the average from *ex-employees* vs. *current* employees. A company that's
  genuinely good keeps its leavers warm; a propped-up one shows a wide gap (current staff rate it
  high, departures tell the truth).
- **Trajectory** — an OLS regression of rating over time (stars/year), gated by its p-value. Where
  the trend isn't statistically established, it's shown greyed rather than asserted — the engine
  only claims a direction the data can support. Two windows: the recent headline (where it's heading
  now) and the lifetime arc.

The dashboard leads with Glassdoor's **published** rating (what the filter gates on) and shows
Winnow's recomputed window average alongside only when they diverge — that divergence is itself a
signal.

### Tests

The scoring core is pure computation — no network — so it's tested directly against distributions
whose authenticity is known *by construction*: a smooth monotone taper (organic) vs. a
padded-and-bombed U-curve (manipulated). The tests assert the engine ranks them the right way —
lower jaggedness and higher authenticity for the natural curve — and pin the edges: the
completeness gate refusing a partial scrape, the leaver-gap sign, the analyzed-window cap, and the
degenerate perfectly-geometric curve that reads as undefined rather than infinitely authentic.

```bash
uv run pytest
```

## Secondary: hiring-velocity tracking

A separate, older capability lives alongside the analysis engine: tracking how a company's *hiring*
changes over time (ramping up, freezing, ghost-churning). Three layers, each ignorant of the one
above, so a dashboard can be added without touching collection.

```bash
uv run python src/track.py     # fold a var/ledgers/watchlist.json into the interval store
uv run python src/diff.py      # per-category + company-wide velocity (--json for structured output)
```

`track.py` is the only part that hits Glassdoor; `diff.py` derives every metric from the store with
no network. What no public data can answer: how many *seats* sit behind one posting — there's no
"number of openings" field anywhere, so a real second seat and a reposted duplicate look identical.
The tracker surfaces the evidence and lets you judge. Details in [`docs/VERIFY.md`](docs/VERIFY.md).

## Drive it from an MCP client — `mcp_server.py`

The whole pipeline is exposed as an MCP server, so a client (e.g. Claude Desktop) can drive
it end to end. The tools are grouped by **cost**, which is what a driver has to reason
about:

| Group | Tools | Cost |
| --- | --- | --- |
| free | `pipeline_status`, `budget_status`, `board_coverage`, `rank`, `list_openings`, `analyze_companies`, `scrape_batch_status` | read state files, no network |
| cheap | `resolve_boards`, `read_boards` | web fetches, rate-limited, no API quota |
| spendy | `gather_adzuna` (Adzuna budget), `scrape_reviews` (Glassdoor rate limit), `start_scrape` (background Glassdoor scrape) | a metered resource — cost is reported, hard caps honoured |
| compute | `score` | local recompute of Ω / surplus_warmth, free |

`pipeline_status` is the right first call — it shows postings on hand, scored companies,
board coverage, and Adzuna budget in one glance. Every tool returns a compact summary
(counts, top-N, file pointers), never a dump.

**"Here's a list, show me their scores."** Two tools, split by cost:

- `analyze_companies(names=[...])` — free, read-only. Resolves each name to an employerId
  (local corpus first — rename-proof and free — then the Glassdoor typeahead) and reports each
  as `already_scored` (with Ω / surplus_warmth), `scraped_but_unscorable` (on disk but below the
  floor), `needs_scrape` (no reviews yet), or `unresolved`. It never scrapes.
- `start_scrape(names=[...])` — spendy, **fire-and-forget**. A fresh company's scrape is slow
  (~1–2 min each, paced to dodge the rate limit) and can stall on a throttle — too long to block
  an MCP call on. So this launches a *detached* worker and returns immediately. The worker writes
  each company to disk as it lands and rescores the corpus when done. You don't wait and don't
  babysit it: come back later and call `analyze_companies` to read the scores, or
  `scrape_batch_status` for a progress snapshot. Resumable and crash-safe — a ban, network drop,
  or killed call loses only the company in flight; re-run the same names to finish the rest.

The spendy tools don't re-implement a confirmation gate: the driver is a human approving
each call in the client, and the tools already report what they'll cost and refuse to
overrun `budget_left()` / a live scrape batch.

Add to Claude Desktop's `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "winnow": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/Winnow", "python", "src/mcp_server.py"]
    }
  }
}
```

## Layout

| Path | Role |
| --- | --- |
| `src/` | All source; every command above runs as `uv run python src/<name>.py` |
| `src/mcp_server.py` | MCP server exposing the pipeline as cost-grouped tools |
| `src/scrape_batch.py` | Detached background worker for `start_scrape` — scrapes an explicit name list, then rescores |
| `src/winnow.py` | Reviews collector + shared session/decoding helpers |
| `src/analyze.py` | The fakeness-detection engine (six axes, zero network) |
| `src/discover.py` | Walk the directory, gate to the filter → `var/ledgers/candidates.json` |
| `src/batch.py` | Scrape + score the pool → `var/state/batch.csv` + `winnow.html` |
| `scripts/dashboard.sh` | Serve + open `winnow.html` (needed for the lazy-loaded review browser) |
| `scripts/progress.sh` | Live view of a running batch (working / waiting / dead) |
| `src/enrich.py` | Keyless company descriptions (website + Wikipedia chain) |
| `src/track.py`, `src/diff.py` | Hiring-velocity collection + analysis (secondary) |
| `track.sh` | The daily tracking pass that launchd runs |
| `scripts/install-tracker.sh` | Install the daily tracker as a launchd agent |
| `launchd/` | The generated, machine-specific plist (gitignored); template + installer live in `scripts/` |
| `tests/` | Scoring-core tests: `uv run pytest` (natural vs. faked distributions, no network) |
| `data/` | `reviews/` (scraped, parsed) + `raw/` (pre-parse API responses) + `postings/` (job-posting history store), all gitignored |
| `var/` | Generated/runtime files: candidate pool, scored output (`caches/analysis/`), heartbeat, logs (gitignored) |
| `ref/` | `filter.json` (the candidate definition), `industries.json`, `exclude_companies.json` (staffing agencies dropped at gather time) |
| `scripts/` | Standalone tools: tracker installer + plist template, and throwaway endpoint-shape probes (`probe*.py`) |
| `docs/` | `FINDINGS.md` (what the scoring found), `RESEARCH_LOG.md` (how it got there), `SPEC.md` (original spec), `VERIFY.md` (live-confirmed truth), `QUESTIONS.md` |

`docs/SPEC.md` is the original specification; `docs/VERIFY.md` records what's been confirmed against
live data — trust it over the spec where they differ.
