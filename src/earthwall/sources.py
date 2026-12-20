from __future__ import annotations

import hashlib
import http.client
import io
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import certifi
from PIL import Image

from .config import (
    BASE_LAYER,
    GIBS_CAPABILITIES,
    GIBS_ENDPOINT,
    IR_LAYER,
    LIGHTS_LAYER,
    TERRAIN_LAYER,
    VISIBLE_LAYER,
)


@dataclass(frozen=True)
class SurfaceLayer:
    name: str
    source: str
    day: date
    path: Path


@dataclass(frozen=True)
class Observation:
    timestamp: datetime
    visible: Path
    infrared: Path
    geocolor: Path | None
    base: Path
    lights: Path
    status: str
    source: str = "CIRA SLIDER / KMA GK2A"
    satellite_longitude: float = 140.7
    terrain: Path | None = None
    water_mask: Path | None = None
    visible_layer: str = VISIBLE_LAYER
    infrared_layer: str = IR_LAYER
    elevation: Path | None = None
    brightness_temperature: Path | None = None
    surface_layers: tuple[SurfaceLayer, ...] = ()


def _request(url: str, timeout: int = 90) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "earthwall/0.1"})
    context = ssl.create_default_context(cafile=certifi.where())
    deadline = time.monotonic() + timeout
    for attempt in range(3):
        try:
            remaining = max(0.1, deadline - time.monotonic())
            with urllib.request.urlopen(request, timeout=min(30, remaining), context=context) as response:
                # Socket timeouts alone do not bound a slowly streaming body.
                # Check the overall budget between reads as well.
                chunks, size = [], 0
                expected = response.headers.get("Content-Length", "")
                while True:
                    if time.monotonic() >= deadline:
                        raise OSError("download exceeded its time budget")
                    chunk = response.read1(256 * 1024)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    size += len(chunk)
                if isinstance(expected, str) and expected.isdigit() and size != int(expected):
                    raise OSError("truncated HTTP response")
                return b"".join(chunks)
        except urllib.error.HTTPError as error:
            if error.code not in {408, 429, 500, 502, 503, 504}:
                raise
            failure = error
        except (OSError, http.client.HTTPException) as error:
            # IncompleteRead is not an OSError. Normalise protocol failures so
            # callers can retain a valid same-observation 4K/cache fallback.
            failure = error if isinstance(error, OSError) else OSError(str(error))
        delay = 0.5 * (attempt + 1)
        if attempt == 2 or time.monotonic() + delay >= deadline:
            raise failure
        time.sleep(delay)
    raise RuntimeError("request retries exhausted")


def _atomic_download(url: str, destination: Path, expected_size=(4096, 2048)) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_suffix(destination.suffix + ".tmp")
    tmp.write_bytes(_request(url))
    with Image.open(tmp) as image:
        image.verify()
    with Image.open(tmp) as image:
        if image.size != expected_size:
            raise ValueError(f"unexpected image size {image.size} from {url}")
    tmp.replace(destination)


def _wms_url(layer: str, *, timestamp: datetime | None, image_format: str) -> str:
    params = {
        "SERVICE": "WMS",
        "REQUEST": "GetMap",
        "VERSION": "1.1.1",
        "LAYERS": layer,
        "STYLES": "",
        "FORMAT": image_format,
        "TRANSPARENT": "true" if image_format == "image/png" else "false",
        "SRS": "EPSG:4326",
        "BBOX": "-180,-90,180,90",
        "WIDTH": "4096",
        "HEIGHT": "2048",
    }
    if timestamp is not None:
        params["TIME"] = timestamp.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = urllib.parse.urlencode(params, safe="/:,")
    return f"{GIBS_ENDPOINT}?{query}"


def _layer_default_time(capabilities: str, layer: str) -> datetime:
    pattern = rf"<Name>{re.escape(layer)}</Name>.*?<Dimension[^>]+default=\"([^\"]+)\""
    match = re.search(pattern, capabilities, re.DOTALL)
    if not match:
        raise ValueError(f"no default time for {layer}")
    return datetime.fromisoformat(match.group(1).replace("Z", "+00:00"))


def latest_common_time(capabilities: str) -> datetime:
    return min(
        _layer_default_time(capabilities, VISIBLE_LAYER),
        _layer_default_time(capabilities, IR_LAYER),
    )


def latest_gibs_time(visible_layer: str = VISIBLE_LAYER, infrared_layer: str = IR_LAYER) -> datetime:
    """WMTS publishes fresher timestamps than the separately cached WMS index."""
    try:
        root = ET.fromstring(_request("https://gibs.earthdata.nasa.gov/wmts/epsg4326/best/1.0.0/WMTSCapabilities.xml"))
        ns = {"w": "http://www.opengis.net/wmts/1.0", "o": "http://www.opengis.net/ows/1.1"}
        times = {}
        for layer in root.findall(".//w:Layer", ns):
            name = layer.findtext("o:Identifier", namespaces=ns)
            if name in (visible_layer, infrared_layer):
                value = layer.findtext("w:Dimension/w:Default", namespaces=ns)
                times[name] = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return min(times[visible_layer], times[infrared_layer])
    except (KeyError, ValueError, AttributeError, ET.ParseError, OSError):
        capabilities = _request(GIBS_CAPABILITIES).decode("utf-8")
        return min(_layer_default_time(capabilities, visible_layer), _layer_default_time(capabilities, infrared_layer))


def _valid_image(path: Path, expected_size=(4096, 2048)) -> bool:
    try:
        with Image.open(path) as image:
            if image.size != expected_size:
                return False
            image.verify()
            return True
    except (FileNotFoundError, OSError):
        return False


def _valid_cloud_image(path: Path, expected_size=(4096, 2048)) -> bool:
    """A correctly sized PNG may still be a completely empty WMS response."""
    if not _valid_image(path, expected_size):
        return False
    with Image.open(path) as image:
        alpha = image.convert("RGBA").getchannel("A").resize((256, 128))
        histogram = alpha.histogram()
    return sum(histogram[16:]) / sum(histogram) > 0.15


def _gibs_pair(cache: Path, timestamp: datetime) -> tuple[Path, Path]:
    stamp = timestamp.strftime("%Y%m%dT%H%MZ")
    visible = cache / f"himawari-{stamp}-visible.png"
    infrared = cache / f"himawari-{stamp}-infrared.png"
    for layer, path in ((VISIBLE_LAYER, visible), (IR_LAYER, infrared)):
        if not _valid_cloud_image(path):
            _atomic_download(_wms_url(layer, timestamp=timestamp, image_format="image/png"), path)
        if not _valid_cloud_image(path):
            path.unlink(missing_ok=True)
            raise ValueError(f"empty satellite coverage: {layer} at {stamp}")
    return visible, infrared


def _newest_cached_pair(cache: Path) -> tuple[datetime, Path, Path] | None:
    pairs = []
    for visible in cache.glob("himawari-*-visible.png"):
        stamp = visible.name.removeprefix("himawari-").removesuffix("-visible.png")
        infrared = cache / f"himawari-{stamp}-infrared.png"
        if _valid_cloud_image(visible) and _valid_cloud_image(infrared):
            try:
                timestamp = datetime.strptime(stamp, "%Y%m%dT%H%MZ").replace(tzinfo=UTC)
            except ValueError:
                continue
            pairs.append((timestamp, visible, infrared))
    return max(pairs, default=None, key=lambda item: item[0])


def _newest_cached_geocolor(cache: Path) -> tuple[datetime, Path, str] | None:
    candidates = []
    for path in cache.glob("cira-*-geocolor.png"):
        match = re.fullmatch(
            r"cira-(?:(gk2a|himawari)-)?(\d{8}T\d{4}Z)-geocolor\.png",
            path.name,
        )
        if match is None:
            continue
        satellite = match.group(1) or "himawari"
        stamp = match.group(2)
        if not _valid_image(path, expected_size=(2752, 2752)):
            continue
        try:
            timestamp = datetime.strptime(stamp, "%Y%m%dT%H%MZ").replace(tzinfo=UTC)
        except ValueError:
            continue
        candidates.append((timestamp, path, satellite))
    return max(
        candidates,
        default=None,
        key=lambda item: (item[0], item[2] == "himawari"),
    )


def _acquire_gibs_layers(
    cache: Path,
    base: Path,
    lights: Path,
    terrain: Path | None,
) -> Observation:
    timestamp = latest_gibs_time()
    cached = _newest_cached_pair(cache)
    now = datetime.now(UTC)
    if (
        cached is not None
        and timestamp < cached[0] <= now
        and (now - cached[0]).total_seconds() <= 3 * 3600
    ):
        cached_timestamp, cached_visible, cached_infrared = cached
        return Observation(
            cached_timestamp,
            cached_visible,
            cached_infrared,
            None,
            base,
            lights,
            "fresh",
            "NASA GIBS / JMA Himawari-9",
            140.7,
            terrain,
        )
    try:
        visible, infrared = _gibs_pair(cache, timestamp)
    except (OSError, ValueError):
        # WMTS metadata can announce a frame before WMS has its pixels. Use
        # WMS's own latest common frame, and validate it too. Never publish a
        # transparent IR placeholder as a real, cloud-free observation.
        capabilities = _request(GIBS_CAPABILITIES).decode("utf-8")
        timestamp = latest_common_time(capabilities)
        if (cached is not None and timestamp < cached[0] <= now
                and (now - cached[0]).total_seconds() <= 3 * 3600):
            # WMS's fallback clock can lag a frame already validated locally.
            # Do not move the cloud field backwards after a newer WMTS miss.
            timestamp, visible, infrared = cached
        else:
            visible, infrared = _gibs_pair(cache, timestamp)
    return Observation(
        timestamp,
        visible,
        infrared,
        None,
        base,
        lights,
        "fresh",
        "NASA GIBS / JMA Himawari-9",
        140.7,
        terrain,
    )


CIRA_LATEST = "https://rammb-slider.cira.colostate.edu/data/json/{satellite}/full_disk/geocolor/latest_times.json"
CIRA_DATA = (
    "https://slider.cira.colostate.edu/data/rammb-slider6/slider/"
    "data_location_01"
)
CIRA_SOURCES = (
    ("himawari", "CIRA SLIDER / JMA Himawari-9", 140.69),
    ("gk2a", "CIRA SLIDER / KMA GK2A", 128.0),
)
EUMETSAT_CAPABILITIES = (
    "https://view.eumetsat.int/geoserver/wms?"
    "SERVICE=WMS&REQUEST=GetCapabilities&VERSION=1.3.0"
)
EUMETSAT_ENDPOINT = "https://view.eumetsat.int/geoserver/wms"
EUMETSAT_VISIBLE_LAYER = "mtg_fd:vis06_hrfi"
EUMETSAT_IR_LAYER = "mtg_fd:ir105_hrfi"


def _eumetsat_wms_url(layer: str, timestamp: datetime) -> str:
    style = (
        "mtg_fd:mtg_fd_ir105_hrfi_grayscale"
        if layer == EUMETSAT_IR_LAYER
        else "raster"
    )
    params = {
        "SERVICE": "WMS",
        "REQUEST": "GetMap",
        "VERSION": "1.1.1",
        "LAYERS": layer,
        "STYLES": style,
        "FORMAT": "image/png",
        "TRANSPARENT": "true",
        "SRS": "EPSG:4326",
        "BBOX": "-180,-90,180,90",
        "WIDTH": "4096",
        "HEIGHT": "2048",
        "TIME": timestamp.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    return f"{EUMETSAT_ENDPOINT}?{urllib.parse.urlencode(params, safe=':,')}"


def _acquire_eumetsat_layers(cache: Path) -> tuple[datetime, Path, Path]:
    capabilities = _request(EUMETSAT_CAPABILITIES).decode("utf-8")
    timestamp = min(
        _layer_default_time(capabilities, EUMETSAT_VISIBLE_LAYER),
        _layer_default_time(capabilities, EUMETSAT_IR_LAYER),
    )
    now = datetime.now(UTC)
    if timestamp > now or (now - timestamp).total_seconds() > 3 * 3600:
        raise ValueError("no recent EUMETSAT Meteosat observation")
    stamp = timestamp.strftime("%Y%m%dT%H%MZ")
    visible = cache / f"meteosat-{stamp}-visible.png"
    infrared = cache / f"meteosat-{stamp}-infrared.png"
    if not _valid_image(visible):
        _atomic_download(_eumetsat_wms_url(EUMETSAT_VISIBLE_LAYER, timestamp), visible)
    if not _valid_image(infrared):
        _atomic_download(_eumetsat_wms_url(EUMETSAT_IR_LAYER, timestamp), infrared)
    for suffix in ("visible", "infrared"):
        old_files = sorted(
            cache.glob(f"meteosat-*-{suffix}.png"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for old in old_files[3:]:
            old.unlink(missing_ok=True)
    return timestamp, visible, infrared


def _acquire_cira_geocolor(cache: Path, satellite: str) -> tuple[datetime, Path]:
    payload = json.loads(_request(CIRA_LATEST.format(satellite=satellite)))
    now = datetime.now(UTC)
    last_error: Exception | None = None
    for raw_timestamp in payload["timestamps_int"][:12]:
        timestamp_text = str(raw_timestamp)
        timestamp = datetime.strptime(timestamp_text, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        if not (timestamp <= now and (now - timestamp).total_seconds() <= 3 * 3600):
            continue
        destination = cache / f"cira-{satellite}-{timestamp.strftime('%Y%m%dT%H%MZ')}-geocolor.png"
        if _valid_image(destination, expected_size=(2752, 2752)):
            return timestamp, destination

        date_path = timestamp.strftime("%Y/%m/%d")
        stamp = timestamp.strftime("%Y%m%d%H%M%S")
        canvas = Image.new("RGB", (2752, 2752))
        try:
            for row in range(4):
                for column in range(4):
                    url = (
                        f"{CIRA_DATA}/{date_path}/{satellite}/full_disk/geocolor/"
                        f"{stamp}/02/{row:03d}_{column:03d}.png"
                    )
                    tile = Image.open(io.BytesIO(_request(url))).convert("RGB")
                    if tile.size != (688, 688):
                        raise ValueError(f"unexpected CIRA tile size {tile.size}")
                    canvas.paste(tile, (column * 688, row * 688))
        except Exception as error:
            last_error = error
            continue

        tmp = destination.with_suffix(".tmp.png")
        canvas.save(tmp, optimize=True)
        tmp.replace(destination)
        old_files = sorted(
            cache.glob(f"cira-{satellite}-*-geocolor.png"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for old in old_files[3:]:
            old.unlink(missing_ok=True)
        return timestamp, destination

    if last_error is not None:
        raise last_error
    raise ValueError(f"no recent CIRA {satellite} observation")


def acquire_for_target(cache: Path, longitude: float) -> Observation:
    """Select a live geostationary cloud source that covers the target."""
    if not -180 <= longitude <= 180:
        raise ValueError("longitude must be between -180 and 180")
    if longitude > 65:
        return acquire(cache)
    base, lights, terrain = _acquire_static(cache)
    if longitude >= -35:
        timestamp, visible, infrared = _acquire_eumetsat_layers(cache)
        return Observation(timestamp, visible, infrared, None, base, lights, "fresh",
                           "EUMETSAT Meteosat Third Generation FCI", 0.0, terrain)
    region = "West" if longitude < -120 else "East"
    visible_layer = f"GOES-{region}_ABI_Band2_Red_Visible_1km"
    infrared_layer = f"GOES-{region}_ABI_Band13_Clean_Infrared"
    timestamp = latest_gibs_time(visible_layer, infrared_layer)
    age = (datetime.now(UTC) - timestamp).total_seconds()
    if not 0 <= age <= 3 * 3600:
        raise ValueError("no recent GOES observation; keep the last good wallpaper")
    stamp = timestamp.strftime("%Y%m%dT%H%MZ")
    visible = cache / f"goes-{region.lower()}-{stamp}-visible.png"
    infrared = cache / f"goes-{region.lower()}-{stamp}-infrared.png"
    for layer, path in ((visible_layer, visible), (infrared_layer, infrared)):
        if not _valid_image(path):
            _atomic_download(_wms_url(layer, timestamp=timestamp, image_format="image/png"), path)
    return Observation(
        timestamp=timestamp,
        visible=visible,
        infrared=infrared,
        geocolor=None,
        base=base,
        lights=lights,
        status="fresh",
        source=f"NASA GIBS / NOAA GOES-{region}",
        satellite_longitude=-137.2 if region == "West" else -75.2,
        terrain=terrain,
        visible_layer=visible_layer,
        infrared_layer=infrared_layer,
    )


def _acquire_static(cache: Path) -> tuple[Path, Path, Path | None]:
    cache.mkdir(parents=True, exist_ok=True)
    # Keep static surface layers lossless. JPEG block artifacts become obvious
    # in the Home close-up and make terrain/lights look like a painted texture.
    base = cache / "blue-marble.png"
    lights = cache / "city-lights.png"
    terrain = cache / "terrain-color-relief.png"
    if not _valid_image(base):
        _atomic_download(_wms_url(BASE_LAYER, timestamp=None, image_format="image/png"), base)
    if not _valid_image(lights):
        _atomic_download(_wms_url(LIGHTS_LAYER, timestamp=None, image_format="image/png"), lights)
    if not _valid_image(terrain):
        try:
            _atomic_download(
                _wms_url(TERRAIN_LAYER, timestamp=None, image_format="image/png"),
                terrain,
            )
        except Exception:
            terrain = None
    return base, lights, terrain


def acquire(cache: Path) -> Observation:
    base, lights, terrain = _acquire_static(cache)

    # Separate JMA visible/IR layers are the primary source. They let the
    # renderer put city emission below live cloud and avoid GeoColor's synthetic
    # night palette becoming a flat grey/purple cloud sheet.
    try:
        return _acquire_gibs_layers(cache, base, lights, terrain)
    except Exception:
        pass

    # CIRA remains the high-resolution fallback when NASA GIBS is unavailable.
    for satellite, source, satellite_longitude in CIRA_SOURCES:
        try:
            timestamp, geocolor = _acquire_cira_geocolor(cache, satellite)
            return Observation(
                timestamp=timestamp,
                visible=geocolor,
                infrared=geocolor,
                geocolor=geocolor,
                base=base,
                lights=lights,
                status="fresh",
                source=source,
                satellite_longitude=satellite_longitude,
                terrain=terrain,
            )
        except Exception:
            pass

    cached_geocolor = _newest_cached_geocolor(cache)
    if cached_geocolor is not None:
        timestamp, geocolor, satellite = cached_geocolor
        if 0 <= (datetime.now(UTC) - timestamp).total_seconds() <= 3 * 3600:
            return Observation(
                timestamp,
                geocolor,
                geocolor,
                geocolor,
                base,
                lights,
                "cached",
                f"CIRA SLIDER / {'KMA GK2A' if satellite == 'gk2a' else 'JMA Himawari-9'} (cached)",
                128.0 if satellite == "gk2a" else 140.69,
                terrain,
            )

    cached = _newest_cached_pair(cache)
    if cached is not None:
        timestamp, visible, infrared = cached
        return Observation(
            timestamp, visible, infrared, None, base, lights, "cached", "NASA GIBS / JMA Himawari-9 (cached)",
            terrain=terrain,
        )
    geocolor_cached = _newest_cached_geocolor(cache)
    if geocolor_cached is None:
        raise RuntimeError("no live or cached satellite observation is available")
    timestamp, geocolor, satellite = geocolor_cached
    return Observation(
        timestamp, geocolor, geocolor, geocolor, base, lights, "cached",
        f"CIRA SLIDER / {'KMA GK2A' if satellite == 'gk2a' else 'JMA Himawari-9'} (cached)",
        128.0 if satellite == "gk2a" else 140.69,
        terrain,
    )


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()
