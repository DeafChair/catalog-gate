# catalog-gate

**English** · [简体中文](README.md)

Local **TNS** and **VSX** catalogues, a cross-process rate limiter, and a
fail-closed freshness contract for transient pipelines.

A transient-vetting pipeline asks one question per candidate: *"is there a
known TNS object or VSX variable within N arcsec of this position?"* Asking the
live API per candidate does not scale: one night can queue tens of thousands of
questions, the shared limiter serialises them, and the API answers HTTP 429
long before the batch finishes.

The fields are fixed and the objects do not move, so the answer can be cached:
one cone search per observed field, one detail call per object, then every
candidate is a local great-circle test.

## Install

```bash
pip install -e .
pip install -e ".[test]"   # pytest
```

Python 3.10+, standard library only (no runtime dependencies).

## The fail-closed contract

The freshness rule is not assumed -- it is enforced by the API the caller uses:

```python
from catalog_gate import trusted_cone_search

rows, reason = trusted_cone_search(
    ra_deg, dec_deg,
    radius_arcsec=10.0,
    max_age_hours=36.0,
)

if rows is None:
    # The catalogue is NOT evidence for this position.
    # Ask the live TNS API, and fail closed if that fails too.
    rows = live_tns_query(...)
else:
    # A dated, covered answer. `reason` says which source answered.
    ...
```

`rows is None` means the catalogue cannot vouch for this position. Possible reasons:

- the position is outside every cached cone;
- that cone was never queried, or its data is older than `max_age_hours`;
- the database cannot be read.

In that case query the live TNS/VSX API. If the live query fails too, treat the
result as unknown and keep the reason. Do not conclude "no known object nearby"
just because the catalogue returned `None`. On success the reason string says
which source answered.

VSX has the same contract: `catalog_gate.vsx_catalogue.trusted_cone_search`.

## Cross-process rate limiting

Every process that talks to the same API can share one interval budget through
a small SQLite file:

```python
from catalog_gate import CrossProcessIntervalLimiter

limiter = CrossProcessIntervalLimiter()   # shared SQLite file by default
reservation = await limiter.acquire(
    "tns", min_interval_seconds=4.0, max_wait_seconds=120.0,
)
```

When several processes ask at once, only one gets the time slot: the
reservation is written to the same SQLite file, so two processes cannot both
believe they own the same interval. A caller that cannot get a slot before its
deadline gets an exception instead of continuing to hit the API.

## Paths and configuration

Nothing assumes a workspace layout. Environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `CATALOG_GATE_STATE_DIR` | `./runtime/state` | catalogue and limiter SQLite files |
| `CATALOG_RATE_LIMIT_DB` | `<state>/catalog_rate_limits.sqlite3` | limiter database override |
| `TNS_ENV_PATH` | `./.env` | file supplying `TNS_API_KEY` (the key is never stored in code) |

## Refreshing the TNS catalogue

`catalog_gate.tns_catalogue_sync.sync` is resumable and respects the shared
limiter plus TNS `Retry-After`:

```python
import asyncio
from catalog_gate.tns_catalogue_sync import sync

asyncio.run(sync(interval=10.0, log=print))
```

It reads `TNS_API_KEY` from the env file, performs one `/search` box query per
region, and one `/object` detail call per object that has no position yet.

## Tests

```bash
pytest
```

The suite covers:

- the TNS bounding-box prefilter against a point-by-point brute-force scan
  (including the RA=0 seam and both poles);
- refusal when the catalogue does not cover the position, is stale, or is
  unreadable;
- VSX response parsing;
- no double allocation when several processes request limiter slots at once.

## License

MIT. See [LICENSE](LICENSE).
