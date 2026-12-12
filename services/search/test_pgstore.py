"""PostgreSQL/PostGIS store against an ephemeral Docker database.

Skipped (not failed) when Docker or the psycopg driver is unavailable — CI runs this on the Ubuntu runner
(postgres image + `pip install psycopg[binary]`); SQLite parity is asserted against the same fixture.
"""
import json
import shutil
import subprocess
import tempfile
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

try:
    import psycopg  # noqa: F401
    HAVE_PSYCOPG = True
except ImportError:
    HAVE_PSYCOPG = False

import pgstore
import server
from build_index import build
from server import search as sqlite_search


def _records():
    return [
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [76.9251, 43.2366]},
         "properties": {"addr:street": "Сатпаева", "addr:housenumber": "24", "addr:city": "Алматы"}},
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [76.89, 43.25]},
         "properties": {"name": "Алматы", "place": "city", "osm_id": "node/10"}},
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [76.945, 43.238]},
         "properties": {"name": "Абай", "name:ru": "Абая", "name:kk": "Абай", "place": "suburb"}},
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [76.926, 43.237]},
         "properties": {"name": "Кофейня у парка", "amenity": "cafe", "osm_id": "node/123",
                        "phone": "+7 700 000 00 00"}},
    ]


def _run(*args):
    return subprocess.run(args, capture_output=True, text=True, timeout=120)


@unittest.skipUnless(HAVE_PSYCOPG and shutil.which("docker"), "needs psycopg and Docker (ephemeral PostGIS)")
class PgStoreTest(unittest.TestCase):
    container = None
    dsn = None
    conn = None
    source = None
    sqlite_db = None

    @classmethod
    def setUpClass(cls):
        cls.container = _run("docker", "run", "-d", "--rm", "-e", "POSTGRES_PASSWORD=testpw",
                             "-e", "POSTGRES_DB=maps_test", "-p", "127.0.0.1::5432",
                             "postgis/postgis:16-3.4").stdout.strip()
        if not cls.container:
            raise unittest.SkipTest("could not start PostGIS container")
        port = _run("docker", "port", cls.container, "5432/tcp").stdout.strip().rsplit(":", 1)[-1]
        cls.dsn = f"host=127.0.0.1 port={port} dbname=maps_test user=postgres password=testpw"
        deadline = time.time() + 60
        while True:
            try:
                cls.conn = pgstore.connect(cls.dsn)
                break
            except Exception:
                if time.time() > deadline:
                    raise
                time.sleep(1)
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        cls.source = root / "points.geojsonl"
        cls.source.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in _records()), encoding="utf-8")
        pgstore.load(cls.conn, cls.source)
        cls.sqlite_db = root / "s.sqlite3"
        build(cls.source, cls.sqlite_db)

    @classmethod
    def tearDownClass(cls):
        try:
            if cls.conn:
                cls.conn.close()
        finally:
            cls._tmp.cleanup()
            if cls.container:
                _run("docker", "rm", "-f", cls.container)

    def test_search_matches_sqlite_top_hit(self):
        for query in ("Сатпаева 24", "Сатпаева 24 Алматы", "Абая"):
            sqlite_top = sqlite_search(self.sqlite_db, query, lang="ru", center=(43.2389, 76.8897))
            pg_top = pgstore.search(self.conn, query, lang="ru", center=(43.2389, 76.8897))
            self.assertTrue(pg_top, query)
            self.assertEqual(pg_top[0]["kind"], sqlite_top[0]["kind"], query)
            self.assertAlmostEqual(pg_top[0]["lat"], sqlite_top[0]["lat"], places=6, msg=query)

    def test_geo_pool_surfaces_near_address(self):
        records = [{"type": "Feature", "geometry": {"type": "Point", "coordinates": [60.0 + (i % 100) * 0.15, 45.0 + (i // 100) * 0.4]},
                    "properties": {"addr:street": "Сатпаева", "addr:housenumber": "24"}} for i in range(1600)]
        records.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [76.9251, 43.2366]},
                        "properties": {"addr:street": "Сатпаева", "addr:housenumber": "24", "addr:city": "Алматы"}})
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "many.geojsonl"
            source.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records), encoding="utf-8")
            pgstore.load(self.conn, source)
            found = pgstore.search(self.conn, "Сатпаева 24", lang="ru", center=(43.2389, 76.8897))
            self.assertAlmostEqual(found[0]["lat"], 43.2366, places=3)
            pgstore.load(self.conn, self.source)  # restore the shared fixture for other tests

    def test_reverse_and_locality(self):
        place = pgstore.reverse(self.conn, 43.2370, 76.9255)
        self.assertIsNotNone(place)
        self.assertAlmostEqual(place["lat"], 43.2366, places=3)
        self.assertEqual(place.get("locality"), "Алматы")
        self.assertIsNone(pgstore.reverse(self.conn, 0.0, 0.0))

    def test_places_viewport_nearby_details_categories(self):
        viewport, _ = pgstore.in_viewport(self.conn, (76.92, 43.23, 76.93, 43.24), [], 10)
        self.assertTrue(any(p["name"] == "Кофейня у парка" for p in viewport))
        nearby, _ = pgstore.nearby(self.conn, 43.237, 76.926, 1000, [], 10)
        self.assertTrue(nearby and "distance_m" in nearby[0])
        detail = pgstore.by_id(self.conn, "n123")
        self.assertEqual(detail["name"], "Кофейня у парка")
        self.assertIsNone(pgstore.by_id(self.conn, "n999"))
        cats = {c["id"]: c["count"] for c in pgstore.category_info(self.conn)}
        self.assertGreaterEqual(cats.get("cafe", 0), 1)

    def test_http_endpoints_via_dsn(self):
        previous_dsn, previous_pool = server.SEARCH_DSN, server._PG_POOL
        server.SEARCH_DSN = self.dsn
        server._PG_POOL = None
        server._PG_POOL_DSN = None
        http = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        worker = __import__("threading").Thread(target=http.serve_forever, daemon=True)
        worker.start()
        try:
            base = "http://127.0.0.1:" + str(http.server_port)
            with urlopen(base + "/health") as response:
                self.assertEqual(response.status, 200)
            with urlopen(base + "/v1/search?q=%D0%A1%D0%B0%D1%82%D0%BF%D0%B0%D0%B5%D0%B2%D0%B0%2024&lat=43.239&lon=76.890") as response:
                results = json.load(response)["results"]
                self.assertTrue(results)
            with urlopen(base + "/v1/reverse?lat=43.2370&lon=76.9255") as response:
                self.assertEqual(json.load(response)["place"]["kind"], "address")
            with urlopen(base + "/v1/places?lat=43.237&lon=76.926&radius=1000") as response:
                self.assertGreaterEqual(json.load(response)["count"], 1)
        finally:
            http.shutdown()
            http.server_close()
            worker.join(timeout=5)
            if server._PG_POOL is not None:
                server._PG_POOL.close()
            server.SEARCH_DSN, server._PG_POOL = previous_dsn, previous_pool
            server._PG_POOL_DSN = None


if __name__ == "__main__":
    unittest.main()
