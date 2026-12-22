<div align="center">

<img src="docs/icon.png" width="128" alt="">

# Winnow

**Find the employers whose ratings you can believe.**

<a href="#getting-started"><img src="docs/get-started.svg" height="52" alt="Get started"></a>

Open source · Python 3.11 or later

<p><img src="docs/demo.webp" alt="Winnow ranking companies on sample data by whether their reviews look organic"></p>

</div>

Many companies above 4.0 on Glassdoor have had a review push behind them, so the average alone proves little. Winnow scores many companies at once on whether their reviews look organic: the shape of the ratings, former employees against current ones, and how the score has moved over time.

> **Legal.** Winnow reads Glassdoor's undocumented internal API, which is against Glassdoor's Terms of Service. It's published as a write-up of a data-collection and scoring approach, not as a service to run. The license covers the code, not permission to use Glassdoor's API. Winnow isn't affiliated with or endorsed by Glassdoor. The repository holds no scraped data, and the demo above runs on invented companies.

## Why Winnow

A high Glassdoor average is easy to push up: a company asks its happiest staff for reviews. The usual advice is to read the reviews closely, one company at a time. Winnow does it for many at once.

- **It judges the shape of the reviews.** A high average is needed but isn't enough.
- **It listens to people who left.** A good company's former staff stay warm. A propped-up one shows a wide gap between them and current staff.
- **It won't guess.** A company with too few reviews or some missing isn't scored, and a trend is named only when the data supports one.

## Features

### Scoring

- **Naturalness.** Real ratings step evenly from one star count to the next. A push piles reviews onto one rating and makes jumps.
- **Five-star reviews.** Whether they're bunched in time or mostly from current staff, and how much their sub-ratings vary.
- **Word count.** Short five-star reviews against wordier middle ones.
- **Agreement.** Whether a review's stars match its answers on recommending the company, its CEO and its outlook.
- **Topics.** The words that stand out, and whether people who use them are happy.
- **Completeness.** A company whose reviews weren't all collected is refused.
- **Former against current staff.** Their averages, side by side.
- **Trend.** Whether the rating is rising or falling, recently and over the company's life. A trend is grayed out unless p is below 0.05, meaning it's unlikely to be chance.
- **One overall score.** Compares each company with the rest, with weights you can edit. Glassdoor's own rating is shown beside Winnow's when they differ.

### Finding companies

- **One filter file.** [`ref/filter.json`](ref/filter.json) holds company size, place, lowest rating, industries to skip, jobs you'd take, and how many reviews are needed and read.
- **Hiring first.** A company with no job you'd take is skipped before its reviews are read.
- **From job postings.** Winnow can also start from [Adzuna](https://developer.adzuna.com) postings, and read companies' own job boards. It counts Adzuna calls and stops at the limit you set.
- **Descriptions.** What each company does, from its website or Wikipedia.

### Reading the results

- **One page.** A ranked list, a panel for each company, and a full page with its reviews. You can search, sort, filter by stars or topic, and mark companies liked or disliked.
- **Runs.** Start a batch from the page and watch it go. A stopped batch carries on where it left off.
- **Hiring over time.** A separate tracker records which jobs each company has open, to show growth, freezes and jobs that look reposted. A posting doesn't say how many openings it stands for, so a second opening and a repost can look the same.

### Claude

- **Runs the pipeline.** An MCP server groups its tools by what they cost. Ask about a list of companies and Claude says which are scored, then collects the rest in the background if you want it to.

## Compatibility

- **Computer:** Python 3.11 or later with [uv](https://docs.astral.sh/uv/). Keys are kept in the Mac's Keychain, or in environment variables elsewhere. The daily hiring tracker's installer is Mac only.
- **The filter** is set up for my own search: US companies of a certain size, in certain time zones, hiring for certain jobs. Edit it for yours.
- **Glassdoor** can change or limit its API at any time, which would break the parts that read it.

## Getting Started

```bash
git clone https://github.com/andres-al-campos/Winnow.git
cd Winnow
./build.sh check   # the scoring, tested on made-up reviews, without Glassdoor
```

To run the whole pipeline, after reading the legal note above:

```bash
uv run python src/discover.py --graph --limit 60 --then-analyze   # finds and scores 60 companies
./build.sh                                                        # opens the page
./build.sh stop                                                   # stops its server
```

`--limit` is how many companies to find. Reading each is slow on purpose, so Winnow isn't blocked. `scripts/progress.sh watch` shows how a batch is doing.

## Optional Setup

- **Extra sources:** [`.env.example`](.env.example) lists the keys Winnow can use for job postings and company descriptions, and how to store each.
- **Claude:** see [connecting Claude](docs/mcp.md).

## Command Line

Each runs as `uv run python src/<name>.py`, and `--help` lists its options.

```bash
discover.py --graph --limit 60     # find companies that fit the filter
gather.py                          # find companies from job postings
boards.py --resolve                # find companies' own job boards
batch.py --limit 100 --html        # collect and score, then build the page
batch.py --coverage                # hiring for your jobs, not yet scored
batch.py --rescore-only --html     # score again, collecting nothing
winnow.py "Company"                # collect one company's reviews
analyze.py data/reviews/FILE.json  # score one company, with no network
track.py                           # record open jobs
diff.py                            # how hiring changed
```

## Project Structure

```
Winnow/
├── src/
│   ├── discover.py, gather.py, boards.py  # finding companies
│   ├── winnow.py      # collecting reviews
│   ├── analyze.py     # the scoring
│   ├── batch.py       # runs it all and builds the page
│   ├── track.py, diff.py  # hiring over time
│   └── mcp_server.py  # the MCP server for Claude
├── ref/             # the filter, and what to skip
├── scripts/         # progress, overnight runs, the tracker's installer
├── tests/           # the scoring, on made-up reviews
└── build.sh         # open the page, check
```

## License

[AGPL-3.0](LICENSE). The scoring math and the steps in detail are in [development](docs/development.md).
