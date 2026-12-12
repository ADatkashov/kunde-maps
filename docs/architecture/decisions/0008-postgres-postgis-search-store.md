# ADR 0008 — PostgreSQL/PostGIS as the search store

Status: accepted for implementation (owner directive 2026-12-13: kunde-maps is not in production yet, so build
the store properly now instead of retrofitting later). Scope: `services/search` only; the HTTP contract,
the routing service and the clients do not change.

## Context

Verified facts about the current SQLite FTS5 store (2026-12-13):

- The index is one read-only file (~1.45M rows) built offline from the Kazakhstan extract and re-downloaded
  by every new instance (~155 MB on Render Free; cold starts recorded in `docs/development/project-state.md`).
- Updates mean whole-file republication (`build-search-index` → R2 → provision). There is no incremental path.
- Spatial operations are application-side workarounds: locality is an in-memory settlement grid rebuilt per
  process; reverse geocoding (added 2026-12-13) bbox-scans the places table; the places viewport uses a
  point R-tree copy.
- Full-text ranking depends on a hand-rolled Latin "skeleton" in FTS5. It works and is benchmarked
  (top-1 1.000 on the 36-place relevance set), but two live defects came from the retrieval layer around it
  (geo-blind pool ordering; city tokens absent on address rows) — both fixed at the retrieval layer, not by
  the index technology.
- The platform architecture (`docs/architecture.md`) already targets "PostgreSQL/PostGIS with stable geo IDs"
  for the spatial registry, and the roadmap's entrances/moderation registry (EP-MAP-002) needs concurrent
  writers, which a single-writer file cannot offer.

## Decision

1. **PostgreSQL + PostGIS becomes the production store** (`pgstore.py`), selected by `MAPS_SEARCH_DSN`.
   Unset, the SQLite FTS5 store serves byte-for-byte as today (DEV, tests, fallback). One row mapping
   (`build_index.iter_rows`) feeds both stores, so row meaning cannot drift between them.
2. **The HTTP contract is identical in both modes**: `/v1/search`, `/v1/reverse`, `/v1/places`,
   `/v1/places/{id}`, `/v1/categories`, `/health`, same response shapes, same quotas/API keys/protection.
   Clients and the Flutter SDK need no change to move between stores; ZANGAR (ADR-010 there) consumes the
   same endpoints either way.
3. **Spatial primitives replace workarounds**: reverse geocoding is a KNN (`<->`) + `ST_DWithin` query;
   locality is a nearest-settlement query with the same catchment limits/weights as the SQLite grid;
   viewport/nearby use the GiST `geography` index. Full-text stays skeleton-based (`skel_tsv`, GIN) so the
   measured cross-script behaviour (RU/KK/transliteration, doubled-letter collapse) is preserved rather than
   re-invented on `tsvector` dictionaries that do not cover Kazakh stemming.
4. **Loads are explicit and auditable**: `python pgstore.py load <dsn> <points.geojsonl>` truncates and
   reloads in committed batches, then `ANALYZE`. Schema creation is idempotent (`migrate`, additive only).
   The DSN is a secret from the environment and is never logged (errors log the exception class only).
5. **Parity is tested, not asserted**: `test_pgstore.py` loads one fixture into ephemeral PostGIS (Docker)
   and into SQLite and requires the same top hit for canonical queries, plus the 1600-same-name geo-pool
   case, reverse/locality, and all places endpoints over HTTP with `MAPS_SEARCH_DSN` set.

## Alternatives considered

- **Stay on SQLite indefinitely** — simplest and cheapest at today's read-only scale, but blocks incremental
  updates, concurrent writers (entrances/moderation), and ordinary backup/pooling operations; every instance
  pays the file download. Rejected as the end state, kept as the DEV/fallback mode.
- **Pelias + OpenSearch** (named in `docs/architecture.md` for evaluation) — operationally the heaviest option
  (JVM services, multi-GB RAM) for a 1.45M-row index whose ranking we already control; revisit only if
  multilingual analysis quality becomes the bottleneck.
- **Replace skeleton search with `pg_trgm`/`tsvector` dictionaries** — Kazakh morphology support in bundled
  dictionaries is weak, and the skeleton's transliteration folding is precisely what the relevance benchmark
  validated. PostGIS is adopted for space and operations; text ranking stays as measured. Trigram indexes can
  be added later behind the same contract if fuzzy-name quality demands it.

## Consequences and risks

- Deployments gain a database to provision and back up (Neon or equivalent); the search container image gains
  the `psycopg[binary]` driver and a glibc base. SQLite deployments are unaffected.
- The provision-on-start flow (download index file) applies only in SQLite mode; PostGIS mode expects the
  load job to have run (`pgstore.py load`), documented in `docs/search-prototype.md`.
- Scoring tiers are implemented twice (SQLite in `server.py`, PostGIS in `pgstore.py`) by necessity of the
  two query engines; the parity tests are the contract that keeps them honest. Any ranking change must land
  in both places plus the parity fixtures.
- Real admin boundaries are still not modelled: locality remains a nearest-settlement hint in both stores.
  PostGIS makes boundary polygons a drop-in upgrade later (the extract already carries the relations).

## Verification

- `test_pgstore.py` (ephemeral `postgis/postgis:16-3.4` via Docker; skipped without Docker/driver):
  search parity vs SQLite, geo-pool case, reverse + locality, places viewport/nearby/details/categories,
  and HTTP endpoints with `MAPS_SEARCH_DSN` — see the PR test report for the executed counts.
- Existing SQLite suite (`test_search`, `test_http`, `test_places`, …) must stay green with `MAPS_SEARCH_DSN`
  unset, proving the fallback path is unchanged.
