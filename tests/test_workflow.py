import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import numpy as np
import rasterio
from rasterio.transform import from_origin

from monitor import config, store, weekly
from monitor.model import reflectance
from monitor.web import app


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        for module, attribute in ((store, "DATA"), (store, "DEMO"), (config, "DATA")):
            mocked = patch.object(module, attribute, self.root if attribute == "DATA" else self.root / "demo")
            mocked.start()
            self.addCleanup(mocked.stop)
        store.initialize()
        self.client = app.test_client()

    def create(self):
        response = self.client.post("/api/zones", json={
            "name": "Проверка Балхаша", "bbox": [73.63, 45.93, 73.67, 45.97],
            "kind": "inland", "start_date": config.now().date().isoformat(),
        })
        self.assertEqual(response.status_code, 201)
        return response.json["id"]

    def test_hidden_and_paused_are_independent(self):
        zone = self.create()
        self.assertTrue(self.client.patch(f"/api/zones/{zone}", json={"visible": False}).json["enabled"])
        job = store.claim()
        self.assertEqual(job["zone"], zone)
        result = self.client.patch(f"/api/zones/{zone}", json={"enabled": False}).json
        self.assertFalse(result["enabled"])
        self.assertFalse(result["visible"])
        with self.assertRaises(store.Superseded):
            store.finish(job, "x", {"water_ha": 1})
        self.assertIsNone(store.claim())
        self.client.patch(f"/api/zones/{zone}", json={"enabled": True})
        restarted = store.claim()
        self.assertNotEqual(job["token"], restarted["token"])
        self.assertFalse(restarted["spec"]["visible"])
        store.finish(restarted, "real", {"days": ["2026-12-09"]})
        with store.db() as conn:
            self.assertEqual(store.latest(conn, zone, 1, restarted["week"])["sequence"], 1)

    def test_geometry_edit_supersedes_running_job(self):
        zone = self.create()
        running = store.claim()
        data = self.client.patch(f"/api/zones/{zone}", json={"bbox": [73.6, 45.9, 73.7, 46]}).json
        self.assertEqual(data["revision"], 2)
        with self.assertRaises(store.Superseded):
            store.heartbeat(running)
        self.assertEqual(store.claim()["revision"], 2)

    def raster(self, name, grid, date):
        path = self.root / name
        with rasterio.open(path, "w", driver="GTiff", width=grid.shape[1], height=grid.shape[0],
                           count=1, dtype="uint8", transform=from_origin(300000, 5000000, 10, 10),
                           crs="EPSG:32643", nodata=255) as dst:
            dst.write(grid, 1)
        return {"mask": name, "week": date, "zone_pixels": grid.size, "partial": False,
                "coverage": float(np.mean(grid != 255)), "water_ha": float(np.count_nonzero(grid == 1) * .01),
                "days": [date]}

    def test_loss_signals_and_clouds(self):
        original = np.zeros((40, 40), np.uint8)
        original[:, :25] = 1
        receded = original.copy()
        receded[:, 17:25] = 0
        cloudy = original.copy()
        cloudy[:, :8] = 255
        a = self.raster("a.tif", original, "2025-08-04")
        b = self.raster("b.tif", receded, "2025-08-11")
        c = self.raster("c.tif", receded, "2025-08-18")
        d = self.raster("d.tif", cloudy, "2025-08-18")
        restored = self.raster("e.tif", original, "2025-08-18")
        self.assertEqual(weekly.pair(a, b)["delta_ha"], -3.2)
        self.assertFalse(weekly.pair(a, d)["ok"])
        found = weekly.signals(a, b, c, self.root / "temporary.tif")
        self.assertEqual([x["area_ha"] for x in found], [3.2])
        self.assertEqual(weekly.signals(a, b, restored, self.root / "temporary.tif"), [])
        self.assertEqual(weekly.signals(a, b, d, self.root / "temporary.tif"), [])

    def test_same_reflectance_with_different_storage_offset(self):
        old = reflectance(np.array([2500]), .0001, 0)
        new = reflectance(np.array([3500]), .0001, -.1)
        np.testing.assert_allclose(old, new, atol=1e-6)

    def test_unsupported_rectangle_rejected(self):
        response = self.client.post("/api/zones", json={
            "name": "Пересечение 180°", "bbox": [178, 45, -176, 46],
            "kind": "inland", "start_date": "2025-08-04",
        })
        self.assertEqual(response.status_code, 400)

    def test_empty_new_week_preserves_latest_available_image_and_navigation(self):
        zone = self.create()
        current = config.monday(config.now().date())
        old = current - timedelta(weeks=1)
        path = self.root / "zones" / str(zone) / "rgb.png"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"fixture")
        observed = {"days": [str(old)], "coverage": 0.96, "water_ha": 23.45,
                    "rgb": f"zones/{zone}/rgb.png", "scenes": []}
        empty = {"days": [], "coverage": 0.0, "water_ha": None, "candidates": 0, "scenes": []}
        with store.db() as conn:
            for when, result in ((old, observed), (current, empty)):
                conn.execute("INSERT INTO results VALUES(?,1,?,?,?,1)",
                             (zone, str(when), str(when), json.dumps(result)))
        self.assertEqual(self.client.get("/api/overview").json["week"], str(old))
        page = self.client.get(f"/zones/{zone}?week={current}&signal=1")
        self.assertEqual(page.status_code, 200)
        self.assertIn(f'/products/zones/{zone}/rgb.png', page.text)
        self.assertIn("Доступный кадр за другую неделю", page.text)
        self.assertNotIn("23,5", page.text)
        overview = self.client.get("/").text
        self.assertIn(f"/zones/{zone}?week={old}", overview)
        self.assertNotIn('id="overview-map"', overview)
        for route, title in (("/map", "Карта наблюдений"), ("/compare", "Недельное сравнение"),
                             ("/signals", "Сигналы для проверки")):
            separate = self.client.get(route)
            self.assertEqual(separate.status_code, 200)
            self.assertIn(title, separate.text)


if __name__ == "__main__":
    unittest.main()
