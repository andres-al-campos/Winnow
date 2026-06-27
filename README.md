# Winnow

Company-review data collection. Given a company, Winnow reliably pulls **all** of its
Glassdoor reviews via Glassdoor's undocumented BFF JSON endpoints (no login, no Selenium),
proves completeness against the company's stated total review count, and emits one clean,
Glassdoor-native JSON file per company.

Winnow is the data-collection layer only. The analysis/scoring engine is a separate concern
that consumes Winnow's output through a thin adapter — the schema is faithful to Glassdoor's
data on its own terms, not pre-shaped for any consumer.

See [`SPEC.md`](SPEC.md) for the full specification.

## Status

Pre-MVP. The first job is to verify that Glassdoor's BFF endpoints actually behave as the
spec assumes — everything downstream depends on it.

```bash
uv venv
uv pip install -e .
uv run python probe.py "Indeed"     # any well-known company with a Glassdoor page
```

`probe.py` is a throwaway diagnostic. It walks the full acquisition chain against the live
endpoints and reports, for each step, whether reality matches the spec. Read its output
against [`VERIFY.md`](VERIFY.md) before trusting any of the schema/endpoint details in the spec.

## Build order

1. Session bootstrap + `curl_cffi` setup — confirm cookies + a typeahead `employerId`.
2. Overview-page parser — `dynamicProfileId`, `expectedTotalReviews`, headcount, sector, etc.
3. **Reviews paginator** with `reviewId` dedup + completeness/throttle/resume logic. Riskiest; build first.
4. JSON emitter in the Glassdoor-native schema with an honest `collection{}` self-report.
5. (v1.1) Stage A jobs-endpoint discovery + human approval checkpoint.
