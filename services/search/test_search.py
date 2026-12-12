import json
import tempfile
import unittest
from pathlib import Path

from build_index import build, features
from server import reverse, search


class SearchIndexTest(unittest.TestCase):
    def test_streams_jsonl_without_reading_entire_file(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "places.geojsonl"
            record = {"type": "Feature", "geometry": {"type": "Point", "coordinates": [76.9, 43.2]},
                      "properties": {"name": "Алматы"}}
            source.write_text("\n".join(json.dumps(record, ensure_ascii=False)
                                         for _ in range(5000)) + "\n", encoding="utf-8")
            self.assertEqual(sum(1 for _ in features(source)), 5000)

    def test_multilingual_names_and_addresses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "places.geojsonl"
            records = [
                {"type": "Feature", "geometry": {"type": "Point", "coordinates": [76.945, 43.238]},
                 "properties": {"name": "Абай", "name:ru": "Абая", "name:kk": "Абай", "place": "suburb"}},
                {"type": "Feature", "geometry": {"type": "Point", "coordinates": [76.9, 43.2]},
                 "properties": {"addr:street": "Абая", "addr:housenumber": "12"}},
                {"type": "Feature", "geometry": {"type": "Point", "coordinates": [999, 43]},
                 "properties": {"name": "invalid"}},
            ]
            source.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in records), encoding="utf-8")
            target = root / "search.sqlite3"
            self.assertEqual(build(source, target), 2)
            # Cross-script skeleton: "Абай" also reaches the genitive street name "Абая", exact match first.
            abay = search(target, "Абай")
            self.assertEqual([r["kind"] for r in abay], ["suburb", "address"])
            self.assertEqual(len(search(target, "Абая")), 2)
            self.assertEqual(len(search(target, "Абая 12")), 1)
            self.assertEqual(search(target, '" OR *'), [])

    def _index(self, directory, records, name="s.sqlite3"):
        source = Path(directory) / "places.geojsonl"
        source.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records), encoding="utf-8")
        target = Path(directory) / name
        build(source, target)
        return target

    @staticmethod
    def _address(lon, lat, street="Сатпаева", number="24", city=None):
        properties = {"addr:street": street, "addr:housenumber": number}
        if city:
            properties["addr:city"] = city
        return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]}, "properties": properties}

    def test_geo_pool_finds_near_address_among_many_same_name_rows(self):
        # 1600 identical far-away rows fill the global importance pool (1500) before the Almaty row, inserted last;
        # only the geo-restricted retrieval pool can surface it (DEV defect verified live, 2026-12-13).
        with tempfile.TemporaryDirectory() as directory:
            records = [self._address(60.0 + (i % 100) * 0.15, 45.0 + (i // 100) * 0.4) for i in range(1600)]
            records.append(self._address(76.9251, 43.2366))  # Алматы, Сатпаева 24
            target = self._index(directory, records)
            found = search(target, "Сатпаева 24", lang="ru", center=(43.2389, 76.8897))
            self.assertTrue(found)
            self.assertAlmostEqual(found[0]["lat"], 43.2366, places=3)
            self.assertAlmostEqual(found[0]["lon"], 76.9251, places=3)

    def test_city_name_in_query_matches_indexed_address(self):
        with tempfile.TemporaryDirectory() as directory:
            target = self._index(directory, [self._address(76.9251, 43.2366, city="Алматы")])
            found = search(target, "Сатпаева 24 Алматы")
            self.assertEqual(len(found), 1)

    def test_city_name_in_query_falls_back_when_city_not_indexed(self):
        with tempfile.TemporaryDirectory() as directory:
            target = self._index(directory, [self._address(76.9251, 43.2366)])  # no addr:city (old index shape)
            found = search(target, "Сатпаева 24 Алматы", center=(43.2389, 76.8897))
            self.assertEqual(len(found), 1)
            self.assertAlmostEqual(found[0]["lat"], 43.2366, places=3)

    def test_reverse_returns_nearest_address_and_locality(self):
        with tempfile.TemporaryDirectory() as directory:
            records = [
                self._address(76.9251, 43.2366),
                self._address(76.70, 43.10),
                {"type": "Feature", "geometry": {"type": "Point", "coordinates": [76.89, 43.25]},
                 "properties": {"name": "Алматы", "place": "city"}},
            ]
            target = self._index(directory, records)
            place = reverse(target, 43.2370, 76.9255)
            self.assertIsNotNone(place)
            self.assertAlmostEqual(place["lat"], 43.2366, places=3)
            self.assertEqual(place.get("locality"), "Алматы")
            self.assertIsNone(reverse(target, 0.0, 0.0))

    def test_settlements_outrank_pois_with_same_name(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "places.geojsonl"
            records = [
                {"type": "Feature", "geometry": {"type": "Point", "coordinates": [51.1, 43.6]},
                 "properties": {"name": "Шымкент", "amenity": "cafe"}},
                {"type": "Feature", "geometry": {"type": "Point", "coordinates": [69.6, 42.3]},
                 "properties": {"name": "Шымкент", "place": "city"}},
            ]
            source.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records), encoding="utf-8")
            target = root / "s.sqlite3"
            build(source, target)
            self.assertEqual(search(target, "Шымкент")[0]["kind"], "city")


if __name__ == "__main__":
    unittest.main()
