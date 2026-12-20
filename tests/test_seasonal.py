import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np
from PIL import Image

from earthwall.seasonal import _acquire_one, apply_surface, decode_surface
from earthwall.sources import SurfaceLayer


class SeasonalTests(unittest.TestCase):
    def test_gibs_palettes_skip_transparent_and_unclassified_pixels(self):
        for name, color, expected in (
            ("snow", (240, 150, 128, 255), 62),
            ("vegetation", (241, 236, 236, 255), 1),
            ("sea_ice", (255, 255, 255, 255), 101),
        ):
            image = Image.new("RGBA", (3, 1))
            image.putdata([color, (*color[:3], 0), (1, 2, 3, 255)])
            np.testing.assert_array_equal(decode_surface(name, image), [[expected, 0, 0]])

    @patch("earthwall.seasonal.SIZE", (16, 8))
    @patch("earthwall.seasonal._request", side_effect=OSError("offline"))
    def test_recent_fallback_and_eight_day_vegetation_refresh(self, request):
        with TemporaryDirectory() as tmp:
            cache = Path(tmp)
            day = date(2026, 12, 19)
            for name in ("vegetation", "snow"):
                Image.new("L", (16, 8), 60).save(cache / f"{name}-{day}.png")
            self.assertEqual(_acquire_one(cache, day + timedelta(days=9), "vegetation").day, day)
            request.assert_not_called()
            self.assertEqual(_acquire_one(cache, day + timedelta(days=10), "vegetation").day, day)
            request.assert_called_once()
            self.assertEqual(_acquire_one(cache, day + timedelta(days=2), "snow").day, day)
            self.assertIsNone(_acquire_one(cache, day + timedelta(days=4), "snow"))

    def test_snow_and_ice_respect_shorelines_and_missing_data(self):
        ocean = np.array([[0., 1.]], dtype=np.float32)
        base = np.full((1, 2, 3), .20, dtype=np.float32)
        coords = np.zeros_like(ocean)
        for name, index in (("snow", 0), ("sea_ice", 1), ("vegetation", 0)):
            item = SurfaceLayer(name, "test", date(2026, 1, 1), Path("unused"))
            for value in (101, 0):
                with patch("earthwall.seasonal._read", return_value=np.full((8, 16), value, np.uint8)):
                    result, _, snow = apply_surface([item], base.copy(), ocean, coords, coords, coords)
                np.testing.assert_array_equal(result[0, 1-index], base[0, 1-index])
                if value:
                    self.assertGreater(result[0, index, 1], base[0, index, 1])
                    if name == "snow":
                        self.assertEqual(snow[0, 1], 0)
                        self.assertGreater(result[0, 0, 2] - result[0, 0, 0], .09)
                        self.assertLess(result[0, 0, 1], .55)
                else:
                    np.testing.assert_array_equal(result, base)
