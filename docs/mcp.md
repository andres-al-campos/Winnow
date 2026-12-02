# Connecting Claude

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
