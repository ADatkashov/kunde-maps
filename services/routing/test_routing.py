"""Routing API tests against a stub Valhalla (canned responses in Valhalla's real JSON shape) and the graph provisioner."""
import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "search"))  # shared protection.py / apikeys.py / provision_index.py

import apikeys  # noqa: E402
import polyline  # noqa: E402
import provision_graph  # noqa: E402
import route_server as server  # noqa: E402
from protection import TokenBuckets  # noqa: E402

# Republic Square -> Green Bazaar-like line with a dense straight section that simplification must collapse
SHAPE = [(43.2380 + i * 0.0001, 76.9456 + i * 0.00005) for i in range(200)] + [(43.2580 + i * 0.0005, 76.9556) for i in range(5)]
STUB_RESPONSE = {"trip": {"summary": {"length": 3.51, "time": 312.4}, "legs": [{
    "shape": polyline.encode(SHAPE),
    "maneuvers": [
        {"instruction": "Head north on Dostyk Avenue.", "type": 1, "street_names": ["Dostyk Avenue"], "length": 3.2, "time": 280.0, "begin_shape_index": 0},
        {"instruction": "Your destination is on the right.", "type": 5, "length": 0.0, "time": 0.0, "begin_shape_index": len(SHAPE) - 1}]}]}}


class Stub(BaseHTTPRequestHandler):
    mode = "ok"
    last_request = None

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Stub.last_request = body
        status, payload = 200, STUB_RESPONSE
        if Stub.mode == "no_path":
            status, payload = 400, {"error_code": 442, "error": "No path could be found for input"}
        elif Stub.mode == "no_road":
            status, payload = 400, {"error_code": 171, "error": "No suitable edges near location"}
        elif Stub.mode == "too_long":
            status, payload = 400, {"error_code": 154, "error": "Path distance exceeds the max distance limit"}
        elif Stub.mode == "broken":
            status, payload = 500, {"error": "boom"}
        elif Stub.mode == "garbage":
            payload = {"trip": {}}
        if Stub.mode == "ok" and self.path.endswith("/isochrone"):
            ring = [[76.89, 43.24], [76.95, 43.24], [76.95, 43.27], [76.89, 43.27], [76.89, 43.24]]
            payload = {"type": "FeatureCollection", "features": [
                {"type": "Feature", "properties": {"contour": 1}, "geometry": {"type": "Polygon", "coordinates": [ring]}},
                {"type": "Feature", "properties": {"contour": 0}, "geometry": {"type": "Polygon", "coordinates": [ring]}}]}
        elif Stub.mode == "ok" and self.path.endswith("/sources_to_targets"):
            payload = {"sources": [{"lon": 76.9456, "lat": 43.238}], "targets": [{"lon": 76.9567, "lat": 43.261}],
                       "durations": [[312.4]], "distances": [[3.51]]}
        elif Stub.mode == "ok" and body.get("alternates"):
            alt = json.loads(json.dumps(STUB_RESPONSE))
            alt["trip"]["summary"] = {"length": 4.2, "time": 400.0}
            payload = {**STUB_RESPONSE, "alternates": [alt][: body["alternates"]]}
        data = json.dumps(payload).encode()
        self.send_response(status); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data)))
        self.end_headers(); self.wfile.write(data)


class RoutingApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        threading.Thread(target=cls.stub.serve_forever, daemon=True).start()
        cls.saved = (server.VALHALLA_URL, server.LIMITER, server.KEYRING, server.KEY_LIMITERS)
        server.VALHALLA_URL = f"http://127.0.0.1:{cls.stub.server_port}"
        cls.api = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.api.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.api.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.api.shutdown(); cls.stub.shutdown()
        server.VALHALLA_URL, server.LIMITER, server.KEYRING, server.KEY_LIMITERS = cls.saved

    def setUp(self):
        Stub.mode = "ok"
        server.LIMITER = TokenBuckets(6000, 1000)

    def get(self, query, headers=None):
        try:
            with urlopen(Request(self.base + query, headers=headers or {})) as response:
                return response.status, json.load(response), response.headers
        except HTTPError as err:
            return err.code, json.load(err), err.headers

    GOOD = "/v1/route?from=43.2380,76.9456&to=43.2610,76.9567"

    def test_isochrone_returns_sorted_contours(self):
        status, body, _ = self.get("/v1/isochrone?from=43.2380,76.9456&minutes=30,15&mode=car")
        self.assertEqual(status, 200)
        self.assertEqual([c["minutes"] for c in body["contours"]], [15, 30])
        self.assertEqual(body["contours"][0]["geometry"]["type"], "Polygon")
        self.assertEqual(Stub.last_request["contours"], [{"time": 15}, {"time": 30}])
        self.assertEqual(Stub.last_request["costing"], "auto")

    def test_isochrone_rejects_bad_minutes_and_mode(self):
        for query, code in (("minutes=0", "minutes_must_be_1_to_120"), ("minutes=abc", "minutes_must_be_numbers"),
                            ("minutes=1,2,3,4,5,6", "minutes_must_be_1_to_5_values")):
            status, body, _ = self.get("/v1/isochrone?from=43.2380,76.9456&" + query)
            self.assertEqual((status, body["error"]), (400, code), query)
        status, body, _ = self.get("/v1/isochrone?from=43.2380,76.9456&minutes=15&mode=plane")
        self.assertEqual((status, body["error"]), (400, "mode_must_be_car_foot_or_bike"))

    def test_matrix_returns_single_pair_times(self):
        status, body, _ = self.get("/v1/matrix?from=43.2380,76.9456&to=43.2610,76.9567&mode=foot")
        self.assertEqual(status, 200)
        self.assertEqual((body["distance_m"], body["duration_s"]), (3510, 312))
        self.assertEqual(Stub.last_request["costing"], "pedestrian")
        status, body, _ = self.get("/v1/matrix?from=43.2380,76.9456&to=43.2610,76.9567&mode=plane")
        self.assertEqual(status, 400)

    def test_route_reply_is_normalized_and_simplified(self):
        status, body, headers = self.get(self.GOOD + "&mode=bike&lang=en")
        self.assertEqual(status, 200)
        self.assertEqual((body["mode"], body["distance_m"], body["duration_s"]), ("bike", 3510, 312))
        self.assertEqual(Stub.last_request["costing"], "bicycle")
        self.assertEqual(Stub.last_request["language"], "en-US")
        self.assertEqual(Stub.last_request["directions_type"], "instructions")  # "maneuvers" would return no instruction text
        coords = body["geometry"]["coordinates"]
        self.assertLess(len(coords), 12)  # 205 shape points collapsed by simplification
        self.assertEqual(coords[0], [76.9456, 43.238])
        self.assertEqual(coords[-1], [round(SHAPE[-1][1], 6), round(SHAPE[-1][0], 6)])  # endpoints kept
        self.assertEqual([s["type"] for s in body["steps"]], [1, 5])
        self.assertEqual(body["steps"][0]["street"], "Dostyk Avenue")
        self.assertEqual(body["steps"][0]["location"], [76.9456, 43.238])  # maneuver position comes from the original shape
        self.assertIn("no traffic", body["note"])
        self.assertIn("OpenStreetMap", body["attribution"])
        self.assertEqual(body["instruction_language"], "en")
        self.assertEqual(headers["Cache-Control"], "no-store")

    def post(self, body, headers=None):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        request = Request(self.base + "/v1/routes", raw, {"Content-Type": "application/json", **(headers or {})}, method="POST")
        try:
            with urlopen(request) as response:
                return response.status, json.load(response)
        except HTTPError as err:
            return err.code, json.load(err)

    def test_alternatives_and_data_version(self):
        status, body, _ = self.get(self.GOOD + "&alternatives=1")
        self.assertEqual(status, 200)
        self.assertEqual(Stub.last_request["alternates"], 2)
        self.assertEqual([a["distance_m"] for a in body["alternatives"]], [4200])
        self.assertEqual(body["alternatives"][0]["geometry"]["type"], "LineString")
        self.assertEqual(body["start"], [76.9456, 43.238])
        self.assertIn("data_version", body)
        _, plain, _ = self.get(self.GOOD)
        self.assertEqual(plain["alternatives"], [])
        self.assertNotIn("alternates", Stub.last_request)

    def test_post_routes_uses_the_documented_vocabulary(self):
        status, body = self.post({"origin": {"lat": 43.2389, "lon": 76.8897}, "destination": {"lat": 43.2567, "lon": 76.9286},
                                  "mode": "walking", "alternatives": True, "language": "en"})
        self.assertEqual((status, body["mode"], len(body["alternatives"])), (200, "foot", 1))
        self.assertEqual(Stub.last_request["costing"], "pedestrian")
        bad = [({"origin": {"lat": 43.2, "lon": 76.9}, "destination": {"lat": 43.25, "lon": 76.9}, "mode": "flying"}, "mode_must_be_driving_walking_or_cycling"),
               ({"origin": {"lat": True, "lon": 76.9}, "destination": {"lat": 43.25, "lon": 76.9}}, "from_must_be_lat,lon"),
               ({"origin": {"lat": 43.2, "lon": 76.9}}, "to_must_be_lat,lon"),
               ({"origin": {"lat": 48.85, "lon": 2.35}, "destination": {"lat": 43.25, "lon": 76.9}}, "outside_coverage"),
               (b"not json", "invalid_json"), (b"[1,2]", "invalid_json")]
        for payload, code in bad:
            status, body = self.post(payload)
            self.assertEqual((status, body["error"]), (400, code), payload)
        status, _ = self.post(b"x" * 5000)
        self.assertEqual(status, 413)
        request = Request(self.base + "/v1/nothing", b"{}", method="POST")
        with self.assertRaises(HTTPError) as missing:
            urlopen(request)
        self.assertEqual(missing.exception.code, 404)

    def test_post_shares_quota_and_keys(self):
        server.LIMITER = TokenBuckets(60, 1)
        good = {"origin": {"lat": 43.238, "lon": 76.9456}, "destination": {"lat": 43.261, "lon": 76.9567}}
        self.assertEqual([self.post(good)[0] for _ in range(2)], [200, 429])
        self.assertEqual(self.post(good, {"X-API-Key": "kmk_wrong"})[0], 401)

    def test_kazakh_falls_back_to_russian_narrative_and_says_so(self):
        status, body, _ = self.get(self.GOOD + "&lang=kk")
        self.assertEqual((status, body["instruction_language"]), (200, "ru"))
        self.assertEqual(Stub.last_request["language"], "ru-RU")

    def test_validation(self):
        for query, code in [
            ("/v1/route?to=43.2,76.9", "from_must_be_lat,lon"),
            ("/v1/route?from=a,b&to=43.2,76.9", "from_must_be_lat,lon"),
            ("/v1/route?from=95,76&to=43.2,76.9", "from_out_of_range"),
            ("/v1/route?from=nan,76&to=43.2,76.9", "from_out_of_range"),
            ("/v1/route?from=48.85,2.35&to=43.2,76.9", "outside_coverage"),  # Paris: graph covers Kazakhstan only
            (self.GOOD + "&mode=plane", "mode_must_be_car_foot_or_bike"),
            (self.GOOD + "&lang=de", "lang_must_be_ru_kk_or_en"),
            ("/v1/route?from=43.2380,76.9456&to=43.23801,76.94561", "points_too_close"),
        ]:
            status, body, _ = self.get(query)
            self.assertEqual((status, body["error"]), (400, code), query)

    def test_engine_errors_are_mapped_not_leaked(self):
        for mode, status, code in [("no_path", 404, "no_route"), ("no_road", 404, "no_road_near_point"),
                                   ("too_long", 400, "route_too_long"), ("broken", 502, "routing_unavailable"),
                                   ("garbage", 502, "routing_unavailable")]:
            Stub.mode = mode
            got, body, headers = self.get(self.GOOD)
            self.assertEqual((got, body["error"]), (status, code), mode)
            self.assertNotIn("boom", json.dumps(body))
            if status == 502:
                self.assertEqual(headers["Retry-After"], "5")

    def test_engine_down_is_502(self):
        saved = server.VALHALLA_URL
        server.VALHALLA_URL = "http://127.0.0.1:1"
        try:
            status, body, _ = self.get(self.GOOD)
            self.assertEqual((status, body["error"]), (502, "routing_unavailable"))
        finally:
            server.VALHALLA_URL = saved

    def test_rate_limit_keys_and_cors(self):
        server.LIMITER = TokenBuckets(60, 2)
        self.assertEqual([self.get(self.GOOD)[0] for _ in range(3)], [200, 200, 429])
        status, body, headers = self.get(self.GOOD)
        self.assertEqual((status, body["error"]), (429, "rate_limited"))
        self.assertTrue(int(headers["Retry-After"]) >= 1)
        secret, entry = apikeys.generate("partner", 600)
        server.KEYRING = apikeys.KeyRing(apikeys.parse(entry))
        server.KEY_LIMITERS = {"partner": TokenBuckets(600, 20)}
        self.assertEqual(self.get(self.GOOD, {"X-API-Key": secret})[0], 200)  # own quota while anonymous is exhausted
        self.assertEqual(self.get(self.GOOD, {"X-API-Key": "kmk_nope"})[0], 401)
        server.KEYRING, server.KEY_LIMITERS = apikeys.KeyRing({}), {}
        server.LIMITER = TokenBuckets(6000, 1000)
        _, _, headers = self.get(self.GOOD, {"Origin": "https://kunde-maps-web-dev.onrender.com"})
        self.assertEqual(headers["Access-Control-Allow-Origin"], "https://kunde-maps-web-dev.onrender.com")
        _, _, headers = self.get(self.GOOD, {"Origin": "https://evil.example"})
        self.assertIsNone(headers["Access-Control-Allow-Origin"])

    def test_health_metrics_and_privacy(self):
        status, body, _ = self.get("/health")
        self.assertEqual((status, body["engine_ready"]), (200, True))
        self.assertEqual(self.get("/metrics")[0], 404)  # no token configured -> not exposed
        self.assertEqual(self.get("/nothing")[0], 404)
        server.METRICS.render()  # renders without coordinates: labels are route and status class only
        self.assertNotIn("43.2", server.METRICS.render())


class PolylineTest(unittest.TestCase):
    def test_roundtrip_and_simplify(self):
        pts = [(43.238, 76.9456), (43.239, 76.947), (-12.5, -70.25)]
        self.assertEqual(polyline.decode(polyline.encode(pts)), pts)
        with self.assertRaises(ValueError):
            polyline.decode("_p~iF~ps|U_")  # truncated
        line = [(i * 0.001, 0.0) for i in range(100)]  # perfectly straight
        self.assertEqual(polyline.simplify(line, 0.00001), [0, 99])
        bend = [(0.0, 0.0), (0.0, 0.01), (0.01, 0.01)]
        self.assertEqual(polyline.simplify(bend, 0.0001), [0, 1, 2])


class ProvisionTest(unittest.TestCase):
    def test_provision_download_verify_reuse_and_reject(self):
        with tempfile.TemporaryDirectory() as folder:
            tar_path = Path(folder) / "g.tar"
            with tarfile.open(tar_path, "w") as archive:
                info = tarfile.TarInfo("0/000/000.gph"); data = b"x" * 4096; info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            digest = hashlib.sha256(tar_path.read_bytes()).hexdigest()
            (Path(folder) / "g.sha256").write_text(digest + "  g.tar\n")

            class Files(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_GET(self):
                    path = Path(folder) / self.path.lstrip("/")
                    if not path.is_file():
                        self.send_response(404); self.end_headers(); return
                    data = path.read_bytes()
                    self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
            files = ThreadingHTTPServer(("127.0.0.1", 0), Files)
            threading.Thread(target=files.serve_forever, daemon=True).start()
            dest = Path(folder) / "out" / "valhalla-tiles.tar"
            env = {"MAPS_ROUTING_GRAPH_URL": f"http://127.0.0.1:{files.server_port}/g.tar", "MAPS_ROUTING_GRAPH": str(dest),
                   "MAPS_ROUTING_MIN_BYTES": "1000"}
            try:
                self.assertEqual(provision_graph.provision(env), dest)
                self.assertEqual(hashlib.sha256(dest.read_bytes()).hexdigest(), digest)
                mtime = dest.stat().st_mtime_ns
                provision_graph.provision(env)  # verified copy is reused, not downloaded again
                self.assertEqual(dest.stat().st_mtime_ns, mtime)
                dest.write_bytes(b"corrupt")
                provision_graph.provision(env)  # corrupt local copy is replaced
                self.assertEqual(hashlib.sha256(dest.read_bytes()).hexdigest(), digest)
                (Path(folder) / "g.sha256").write_text("0" * 64 + "\n")
                dest.unlink()
                with self.assertRaises(SystemExit) as failed:
                    provision_graph.provision(env)  # checksum mismatch: nothing is installed
                self.assertIn("SHA256 mismatch", str(failed.exception))
                self.assertFalse(dest.exists())
                with self.assertRaises(SystemExit):
                    provision_graph.provision({**env, "MAPS_ROUTING_MIN_BYTES": "999999999"})
                with self.assertRaises(SystemExit):
                    provision_graph.provision({"MAPS_ROUTING_GRAPH_URL": "http://example.com/g.tar"})  # plain http to a remote host
            finally:
                files.shutdown()


if __name__ == "__main__":
    unittest.main()
