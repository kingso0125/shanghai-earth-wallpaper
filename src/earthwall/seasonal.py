"""Daily Earth surface observations from NASA GIBS, below the live cloud layer."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
import logging
from pathlib import Path
from tempfile import NamedTemporaryFile
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image, ImageFilter

from .geometry import sample_equirectangular
from .sources import SurfaceLayer, _request, _wms_url
from .style import smoothstep


# Layer, GIBS colormap v1.3, publication lag, refresh interval, maximum age (days).
PRODUCTS = {
    "snow": ("VIIRS_NOAA20_NDSI_Snow_Cover", "MODIS_NDSI_Snow_Cover", 1, 1, 3),
    "vegetation": ("VIIRS_NOAA20_NDVI_8Day", "MODIS_NDVI", 2, 8, 12),
    "sea_ice": ("GHRSST_L4_MUR_Sea_Ice_Concentration", "GHRSST_Sea_Ice_Concentration", 2, 1, 5),
}
SIZE = (4096, 2048)
LOGGER = logging.getLogger(__name__)


def decode_surface(name: str, image: Image.Image) -> np.ndarray:
    # Decode the native pixels before interpolation. Transparent, flagged and
    # unknown colours stay zero. Valid values 0..100 are stored as 1..101.
    palette = PRODUCTS[name][1]
    entries = ET.parse(Path(__file__).parent / "data" / (palette + ".xml"))
    lookup = np.zeros((256, 256, 256), dtype=np.uint8)
    for entry in entries.iter("ColorMapEntry"):
        if entry.get("transparent") == "true":
            continue
        bounds = list(map(float, entry.attrib["value"][1:-1].split(",")))
        value = sum(bounds) / len(bounds)
        if name == "vegetation":
            value *= 100
        lookup[tuple(map(int, entry.attrib["rgb"].split(",")))] = int(value) + 1
    red, green, blue, alpha = np.asarray(image.convert("RGBA")).transpose(2, 0, 1)
    values = lookup[red, green, blue]
    values[alpha != 255] = 0
    return values


def _read(path: Path) -> np.ndarray:
    with Image.open(path) as image:
        if image.size != SIZE or image.mode != "L":
            raise ValueError("invalid surface cache")
        values = np.asarray(image)
        if values.max() > 101 or np.count_nonzero(values) < values.size * .01:
            raise ValueError("invalid surface coverage")
        return values


def _acquire_one(cache: Path, today: date, name: str) -> SurfaceLayer | None:
    layer, _, lag, interval, max_age = PRODUCTS[name]
    latest = today - timedelta(days=lag)
    fallback = None
    for age in range(lag, max_age + 1):
        day = today - timedelta(days=age)
        path = cache / f"{name}-{day}.png"
        if not path.is_file():
            continue
        try:
            _read(path)
        except (OSError, ValueError):
            continue
        fallback = SurfaceLayer(name, layer, day, path)
        if (latest - day).days < interval:
            return fallback
        break

    # A delayed feed must not block cloud publication. Try one previous cycle
    # on cold start, otherwise reuse only a recent verified observation.
    for day in (latest, latest - timedelta(days=1)):
        if fallback and day <= fallback.day:
            break
        path = cache / f"{name}-{day}.png"
        stamp = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
        url = _wms_url(layer, timestamp=stamp, image_format="image/png")
        try:
            with Image.open(BytesIO(_request(url, timeout=28))) as image:
                if image.size != SIZE:
                    raise ValueError("unexpected GIBS dimensions")
                values = decode_surface(name, image)
            if np.count_nonzero(values) < values.size * .01:
                raise ValueError("empty or incomplete global surface data")
            with NamedTemporaryFile(dir=cache, delete=False) as tmp:
                temporary = Path(tmp.name)
            try:
                Image.fromarray(values).save(temporary, format="PNG")
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
            return SurfaceLayer(name, layer, day, path)
        except (OSError, ValueError, SyntaxError) as error:
            LOGGER.warning("%s %s unavailable: %s", layer, day, error)
            if fallback:
                break
    return fallback


def acquire_surface(cache: Path, timestamp: datetime) -> tuple[SurfaceLayer, ...]:
    today = timestamp.astimezone(UTC).date()
    cache.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [pool.submit(_acquire_one, cache, today, name) for name in PRODUCTS]
        layers = tuple(layer for job in jobs if (layer := job.result()) is not None)
    cutoff = (today - timedelta(days=14)).isoformat()
    for path in cache.glob("*-????-??-??.png"):
        if path.name.split("-")[0] in PRODUCTS and path.stem[-10:] < cutoff:
            path.unlink(missing_ok=True)
    return layers


def apply_surface(layers, albedo, ocean, latitude, longitude, solar_cos):
    """Apply vegetation first, then land snow and sea ice in geographic space."""
    snow = None
    for layer in sorted(layers, key=lambda item: item.name != "vegetation"):
        values = _read(layer.path)
        # NDVI zero is dormant cover. Missing NDVI instead has neutral weight.
        field = (values.astype(np.float32) - 1) / 100
        field[values == 0] = .45 if layer.name == "vegetation" else 0
        if layer.name == "snow":
            # Blend adjacent observed pixels at coarse zoom while keeping snow gaps.
            local = np.asarray(Image.fromarray(values).filter(ImageFilter.GaussianBlur(.95)))
            field = .64 * field + .36 * np.maximum(local.astype(np.float32) - 1, 0) / 100
        signal = sample_equirectangular(field[..., None], latitude, longitude)[..., 0]
        if layer.name == "vegetation":
            green = smoothstep(.0, .09, albedo[..., 1] - albedo[..., 0])
            dormant = (1 - smoothstep(.10, .45, signal)) * green * (1 - ocean)
            # Preserve terrain texture while shifting dormant vegetation to straw.
            brightness = albedo[..., 1] * .85 + .075
            straw = brightness[..., None] * np.array([1.12, .98, .68], dtype=np.float32)
            albedo += (straw - albedo) * (.82 * dormant[..., None])
            growth = smoothstep(.45, .82, signal) * (1 - ocean)
            albedo *= 1 + growth[..., None] * np.array([-.09, .12, -.05], dtype=np.float32)
        elif layer.name == "snow":
            # NDSI indicates snow presence, not measured depth or fractional cover.
            snow = smoothstep(.16, .80, signal) * (1 - ocean)
            # Leave the valley and canopy texture in the ground, with cool
            # highlights below the neutral white of the cloud tops.
            cover = snow * (.53 + .19 * smoothstep(-.15, .35, solar_cos))
            silver = np.array([.52, .625, .73], dtype=np.float32)
            albedo += (silver - albedo) * cover[..., None]
        else:
            ice = smoothstep(.10, .95, signal) * ocean
            ice *= .57 + .38 * smoothstep(-.15, .35, solar_cos)
            albedo += (np.array([.69, .80, .87], dtype=np.float32) - albedo) * ice[..., None]
            ocean = ocean - ice
    return albedo, ocean, snow
