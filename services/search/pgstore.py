"""PostgreSQL/PostGIS store for the search index — the production target behind the same API contract as the
SQLite FTS5 index (see ADR 0008). One row mapping (`build_index.iter_rows`) feeds both stores, so they cannot
drift in meaning; scoring tiers mirror `server._search_v2` and are parity-tested against the SQLite store.

Why PostGIS (measured/recorded in ADR 0008): incremental OSM-diff loads instead of whole-file republication,
native nearest/bbox spatial queries (reverse geocoding, locality by settlement catchment) instead of bbox scans
plus in-process grids, concurrent writers for the future entrances/moderation registry, and ordinary database
operations (backups, pooling, read replicas) instead of re-downloading a ~155 MB file per instance.

The DSN is a secret: it comes from the environment (`MAPS_SEARCH_DSN`) and is never logged. psycopg is imported
lazily so SQLite-only deployments and tests need no driver installed.
"""
import math
import re

import addresses
import categories
import places as places_api
import textnorm
from build_index import iter_rows

COLUMNS = ("id, osm_id, name, name_ru, name_kk, name_en, alt, kind, category, subtype, lat, lon, "
           "street, housenumber, city, address, phone, website, hours, brand, quality, importance, "
           "skel_text, core_text")

SCHEMA_SQL = """
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE TABLE IF NOT EXISTS places (
  id bigserial PRIMARY KEY,
  osm_id text NOT NULL DEFAULT '',
  name text NOT NULL DEFAULT '', name_ru text NOT NULL DEFAULT '', name_kk text NOT NULL DEFAULT '',
  name_en text NOT NULL DEFAULT '', alt text NOT NULL DEFAULT '',
  kind text NOT NULL DEFAULT '', category text NOT NULL DEFAULT '', subtype text NOT NULL DEFAULT '',
  lat double precision NOT NULL, lon double precision NOT NULL,
  geom geography(Point, 4326) NOT NULL,
  street text NOT NULL DEFAULT '', housenumber text NOT NULL DEFAULT '', city text NOT NULL DEFAULT '',
  address text NOT NULL DEFAULT '', phone text NOT NULL DEFAULT '', website text NOT NULL DEFAULT '',
  hours text NOT NULL DEFAULT '', brand text NOT NULL DEFAULT '',
  quality integer NOT NULL DEFAULT 0, importance integer NOT NULL DEFAULT 0,
  skel_text text NOT NULL DEFAULT '', core_text text NOT NULL DEFAULT '',
  skel_tsv tsvector NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS places_skel_gin ON places USING gin (skel_tsv);
CREATE INDEX IF NOT EXISTS places_geom_gist ON places USING gist (geom);
CREATE INDEX IF NOT EXISTS places_importance ON places (importance DESC, id);
CREATE INDEX IF NOT EXISTS places_osm_id ON places (osm_id) WHERE osm_id != '';
CREATE INDEX IF NOT EXISTS places_latlon ON places (lat, lon);
"""

INSERT_SQL = """
INSERT INTO places (osm_id, name, name_ru, name_kk, name_en, alt, kind, category, subtype, lat, lon, geom,
                    street, housenumber, city, address, phone, website, hours, brand, quality, importance,
                    skel_text, core_text, skel_tsv)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, ST_SetSRID(ST_MakePoint(%s,%s),4326)::geography,
        %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, to_tsvector('simple', %s))
"""

# Retrieval/scoring constants intentionally mirror the SQLite store (server.py): same pools, same tiers,
# same proximity reach — parity is enforced by test_pgstore, not by copy-paste faith.
CANDIDATES = 150
ADDRESS_CANDIDATES = 1500
GEO_RADIUS_M = 60_000                    # geo retrieval pool reach (~+/-0.5 deg in the SQLite bbox)
LOCALITY_MAX_KM = 30.0


def connect(dsn):
    import psycopg
    from psycopg.rows import dict_row
    return psycopg.connect(dsn, connect_timeout=10, row_factory=dict_row)


def migrate(conn):
    """Idempotent schema creation (safe to run on every deploy; additive only, never drops data)."""
    with conn.cursor() as cur:
        cur.execute(SCHEMA_SQL)
    conn.commit()


def load(conn, source, truncate=True):
    """Load GeoJSONL into PostGIS from the shared row mapping. Rebuild = truncate + batched inserts in one
    transaction per batch; indexes already exist, ANALYZE keeps planner stats honest."""
    migrate(conn)
    count = 0
    with conn.cursor() as cur:
        if truncate:
            cur.execute("TRUNCATE places RESTART IDENTITY")
        batch = []
        for row in iter_rows(source):
            batch.append((
                row["osm_id"], row["name"], row["name_ru"], row["name_kk"], row["name_en"], row["alt"],
                row["kind"], row["category"], row["subtype"], row["lat"], row["lon"], row["lon"], row["lat"],
                row["street"], row["housenumber"], row["city"], row["address"], row["phone"], row["website"],
                row["hours"], row["brand"], row["quality"], row["importance"], row["skel"],
                addresses.core(row["skel"]), row["skel"],
            ))
            if len(batch) >= 1000:
                cur.executemany(INSERT_SQL, batch)
                count += len(batch)
                batch = []
                conn.commit()
        if batch:
            cur.executemany(INSERT_SQL, batch)
            count += len(batch)
        conn.commit()
        cur.execute("ANALYZE places")
    return count


def _point_geog(lat, lon):
    return f"ST_SetSRID(ST_MakePoint({lon!r},{lat!r}),4326)::geography"


def _tsquery(tokens):
    safe = [t for t in tokens if re.fullmatch(r"[^\s&|!()*:]+", t)]
    return " & ".join(t + ":*" for t in safe)


def _fetch_pool(cur, tokens, pool, center):
    query = _tsquery(tokens)
    if not query:
        return []
    cur.execute(
        f"SELECT {COLUMNS} FROM places WHERE skel_tsv @@ to_tsquery('simple', %s) "
        "ORDER BY importance DESC, id LIMIT %s", (query, pool))
    rows = list(cur.fetchall())
    if center is not None:
        cur.execute(
            f"SELECT {COLUMNS} FROM places WHERE skel_tsv @@ to_tsquery('simple', %s) "
            f"AND ST_DWithin(geom, {_point_geog(center[0], center[1])}, %s) "
            "ORDER BY importance DESC, id LIMIT %s", (query, GEO_RADIUS_M, pool))
        seen = {r["id"] for r in rows}
        for row in cur.fetchall():
            if row["id"] not in seen:
                rows.append(row)
    return rows


def _distance_km(a_lat, a_lon, b_lat, b_lon):
    dx = (a_lon - b_lon) * math.cos(math.radians((a_lat + b_lat) / 2)) * 111.32
    dy = (a_lat - b_lat) * 110.57
    return math.hypot(dx, dy)


def locality(conn, lat, lon, lang):
    """Nearest settlement name within its catchment — same limits/weights as addresses.locality (SQLite grid)."""
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT name, name_ru, name_kk, name_en, kind, "
            f"ST_Distance(geom, {_point_geog(lat, lon)}) / 1000.0 AS dist_km FROM places "
            "WHERE kind IN ('city','town','village') AND name != '' "
            f"AND ST_DWithin(geom, {_point_geog(lat, lon)}, %s) ORDER BY dist_km LIMIT 10",
            (LOCALITY_MAX_KM * 1000,))
        best = None
        for row in cur.fetchall():
            if row["dist_km"] > addresses.LIMIT_KM[row["kind"]]:
                continue
            rank = row["dist_km"] / addresses.WEIGHT[row["kind"]]
            if best is None or rank < best[0]:
                name = {"ru": row["name_ru"], "kk": row["name_kk"], "en": row["name_en"]}.get(lang) or row["name"]
                best = (rank, name)
        return best[1] if best else None


_IDENT = re.compile(r"^[a-z_]+$")


def search(conn, query, limit=10, lang="ru", center=None):
    """Address/place search with the same tiers and response shape as the SQLite store (server._search_v2)."""
    query = " ".join(str(query).split()).strip()
    if len(query) < 2 or len(query) > 100:
        return []
    tokens = textnorm.skeleton_tokens(query)[:8]
    if not tokens:
        return []
    full = " ".join(tokens)
    search_tokens = addresses.core_tokens(tokens)
    core_full = " ".join(search_tokens)
    pool = ADDRESS_CANDIDATES if any(any(ch.isdigit() for ch in t) for t in tokens) else CANDIDATES
    with conn.cursor() as cur:
        rows = _fetch_pool(cur, search_tokens, pool, center)
        if not rows and len(search_tokens) > 2:
            # City-token fallback (mirrors the SQLite store): retry without one non-numeric token.
            droppable = [i for i, t in enumerate(search_tokens) if not any(ch.isdigit() for ch in t)]
            for index in droppable[::-1][:3]:
                reduced = search_tokens[:index] + search_tokens[index + 1:]
                if not reduced:
                    continue
                rows = _fetch_pool(cur, reduced, pool, center)
                if rows:
                    search_tokens = reduced
                    full = " ".join(reduced)
                    core_full = " ".join(addresses.core_tokens(reduced))
                    break
    names_of = lambda r: [r["name"], r["name_ru"], r["name_kk"], r["name_en"]] + (r["alt"] or "").split(";")
    ranked = []
    for row in rows:
        skeletons = [sk for sk in (textnorm.skeleton(n) for n in names_of(row) if n) if sk]
        # plus the indexed skeleton (includes brand/address/city tokens the name variants lack)
        if row.get("skel_text"):
            skeletons.append(row["skel_text"])
        exact = full in skeletons
        exact_core = not exact and any(addresses.core(sk) == core_full for sk in skeletons)
        prefix = any(sk.startswith(full) for sk in skeletons)
        score = (10000 if exact else 9900 if exact_core else 4000 if prefix else 0) + row["importance"]
        own = {"ru": row["name_ru"], "kk": row["name_kk"], "en": row["name_en"]}.get(lang)
        if exact and own and textnorm.skeleton(own) == full:
            score += 80
        if center is not None:
            score += 250 * max(0.0, 1.0 - _distance_km(center[0], center[1], row["lat"], row["lon"]) / 150.0)
        ranked.append((score, row["id"], row))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    results = []
    for _, _, row in ranked[:limit]:
        item = {k: row[k] for k in ("id", "name", "name_ru", "name_kk", "name_en", "kind", "lat", "lon")}
        item["place_id"] = row["osm_id"] or None
        item["category"] = row["category"] or None
        if row["kind"] == "address":
            place = locality(conn, row["lat"], row["lon"], lang)
            if place:
                item["locality"] = place
        results.append(item)
    return results


def reverse(conn, lat, lon, lang="ru"):
    """Nearest indexed address within 3 km (PostGIS `<->` KNN), shaped like the SQLite store's reverse."""
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT id, name, name_ru, name_kk, name_en, kind, lat, lon, address FROM places "
            f"WHERE kind = 'address' AND ST_DWithin(geom, {_point_geog(lat, lon)}, 3000) "
            f"ORDER BY geom <-> {_point_geog(lat, lon)} LIMIT 1")
        row = cur.fetchone()
    if not row:
        return None
    item = {k: row[k] for k in ("id", "name", "name_ru", "name_kk", "name_en", "kind", "lat", "lon")}
    if row["address"]:
        item["address"] = row["address"]
    place = locality(conn, row["lat"], row["lon"], lang)
    if place:
        item["locality"] = place
    return item


def _place_rows(cur, where, args, limit):
    cur.execute(f"SELECT {places_api.COLUMNS.replace('p.', '')} FROM places WHERE {where} "
                "ORDER BY quality DESC, id LIMIT %s", (*args, limit))
    return cur.fetchall()


def in_viewport(conn, box, cats, limit, center=None):
    min_lon, min_lat, max_lon, max_lat = box
    where = "category != '' AND lat BETWEEN %s AND %s AND lon BETWEEN %s AND %s"
    args = [min_lat, max_lat, min_lon, max_lon]
    if cats:
        where += " AND category IN (" + ",".join(["%s"] * len(cats)) + ")"
        args += cats
    with conn.cursor() as cur:
        rows = _place_rows(cur, where, args, places_api.CANDIDATES)
    c_lat, c_lon = center if center else ((min_lat + max_lat) / 2, (min_lon + max_lon) / 2)
    half_diag = max(1.0, places_api.distance_m(min_lat, min_lon, max_lat, max_lon) / 2)
    scored = []
    for row in rows:
        closeness = 1 - min(1.0, places_api.distance_m(c_lat, c_lon, row["lat"], row["lon"]) / half_diag)
        scored.append((row["quality"] + 2 * closeness, row))
    scored.sort(key=lambda item: -item[0])
    return [places_api.to_place(row) for _, row in scored[:limit]], len(rows) >= places_api.CANDIDATES


def nearby(conn, lat, lon, radius, cats, limit):
    where = "category != '' AND ST_DWithin(geom, %s::geography, %s)"
    args = [f"SRID=4326;POINT({lon} {lat})", radius]
    if cats:
        where += " AND category IN (" + ",".join(["%s"] * len(cats)) + ")"
        args += cats
    with conn.cursor() as cur:
        rows = _place_rows(cur, where, args, places_api.CANDIDATES)
    scored = []
    for row in rows:
        dist = places_api.distance_m(lat, lon, row["lat"], row["lon"])
        if dist > radius:
            continue
        rank = dist - 40 * min(row["quality"], 7) + (150 if not row["name"] else 0)
        scored.append((rank, dist, row))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [places_api.to_place(row, dist) for _, dist, row in scored[:limit]], len(rows) >= places_api.CANDIDATES


def by_id(conn, code):
    if not places_api.OSM_CODE.match(code or ""):
        raise places_api.ParamError("invalid_place_id")
    with conn.cursor() as cur:
        cur.execute(f"SELECT {places_api.COLUMNS.replace('p.', '')} FROM places "
                    "WHERE osm_id = %s AND category != '' LIMIT 1", (code,))
        row = cur.fetchone()
    return places_api.to_place(row) if row else None


def category_info(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT category, count(*) AS n FROM places WHERE category != '' GROUP BY category")
        counts = {r["category"]: r["n"] for r in cur.fetchall()}
    return [{"id": cid, "count": counts.get(cid, 0),
             "osm": sorted({f"{key}={value}" for key, values in rules for value in (values or {"*"})})}
            for cid, rules in categories.CATEGORIES.items()]


def ready(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM places")
        return cur.fetchone()["n"] > 0


if __name__ == "__main__":
    import os
    import sys
    if len(sys.argv) == 4 and sys.argv[1] == "load":
        dsn, source = sys.argv[2], sys.argv[3]
        conn = connect(dsn)
        try:
            print("Loaded", load(conn, source), "places")
        finally:
            conn.close()
    elif len(sys.argv) == 3 and sys.argv[1] == "migrate":
        conn = connect(sys.argv[2])
        try:
            migrate(conn)
            print("Schema ready")
        finally:
            conn.close()
    else:
        raise SystemExit("Usage: pgstore.py load <dsn> <points.geojsonl> | pgstore.py migrate <dsn>")
