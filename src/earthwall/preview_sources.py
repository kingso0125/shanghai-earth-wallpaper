from __future__ import annotations

import urllib.parse
import logging
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image

from .config import (
    BASE_LAYER,
    GIBS_ENDPOINT,
    IR_LAYER,
    LIGHTS_LAYER,
    TERRAIN_LAYER,
    VISIBLE_LAYER,
)
from .sources import Observation, _request, _valid_cloud_image
from .elevation import ELEVATION
from .himawari import acquire_temperature
from .seasonal import acquire_surface


PREVIEW_SIZE = (8192, 4096)


def _wms_url(layer: str, timestamp: datetime | None) -> str:
    params = {
        "SERVICE": "WMS",
        "REQUEST": "GetMap",
        "VERSION": "1.1.1",
        "LAYERS": layer,
        "STYLES": "",
        "FORMAT": "image/png",
        "TRANSPARENT": "true",
        "SRS": "EPSG:4326",
        "BBOX": "-180,-90,180,90",
        "WIDTH": str(PREVIEW_SIZE[0]),
        "HEIGHT": str(PREVIEW_SIZE[1]),
    }
    if timestamp is not None:
        params["TIME"] = timestamp.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return f"{GIBS_ENDPOINT}?{urllib.parse.urlencode(params, safe='/:,')}"


def _valid(path: Path) -> bool:
    try:
        with Image.open(path) as image:
            if image.size != PREVIEW_SIZE:
                return False
            image.verify()
            return True
    except (FileNotFoundError, OSError):
        return False


def _download(layer: str, timestamp: datetime | None, destination: Path, *, cloud: bool = False) -> Path:
    if _valid(destination) and (not cloud or _valid_cloud_image(destination, PREVIEW_SIZE)):
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_bytes(_request(_wms_url(layer, timestamp), timeout=240))
    with Image.open(temporary) as image:
        image.verify()
    with Image.open(temporary) as image:
        if image.size != PREVIEW_SIZE:
            raise ValueError(f"unexpected preview asset size {image.size}")
    if cloud and not _valid_cloud_image(temporary, PREVIEW_SIZE):
        temporary.unlink(missing_ok=True)
        raise ValueError(f"empty 8K cloud observation: {layer}")
    temporary.replace(destination)
    return destination


def upgrade_v2_observation(cache: Path, observation: Observation, *, require_calibrated: bool = False) -> Observation:
    """Upgrade an observation to the approved 8K V2 rendering assets."""
    v2_cache = cache / "cinematic-v2"
    base = _download(BASE_LAYER, None, v2_cache / "blue-marble-8k.png")
    lights = _download(LIGHTS_LAYER, None, v2_cache / "city-lights-8k.png")
    terrain = _download(TERRAIN_LAYER, None, v2_cache / "terrain-relief-8k.png")
    water_mask = _download("MODIS_Water_Mask", None, v2_cache / "water-mask-8k.png")
    observation = replace(observation, water_mask=water_mask,
                          elevation=ELEVATION if ELEVATION.exists() else None)
    temperature = None
    primary_himawari = (
        observation.source.startswith("NASA GIBS / JMA") and observation.infrared_layer == IR_LAYER
    )
    cira_himawari = (
        observation.geocolor is not None and observation.source.startswith("CIRA SLIDER / JMA Himawari-9")
    )
    if primary_himawari or cira_himawari:
        try:
            temperature = acquire_temperature(v2_cache, observation.timestamp)
        except (OSError, ValueError, EOFError) as error:
            # Keep the paired, same-instant browse observation if the raw
            # archive is unavailable; the manifest identifies this fallback.
            logging.getLogger(__name__).warning("Himawari temperature unavailable at %s: %s", observation.timestamp, error)
            if require_calibrated and primary_himawari:
                raise OSError("calibrated cloud data unavailable; keep the last verified wallpaper") from error
    surface = acquire_surface(v2_cache / "surface", observation.timestamp)
    observation = replace(observation, surface_layers=surface)
    if observation.geocolor is not None or observation.source.startswith("EUMETSAT"):
        return replace(observation, base=base, lights=lights, terrain=terrain,
                       brightness_temperature=temperature)

    stamp = observation.timestamp.astimezone(UTC).strftime("%Y%m%dT%H%MZ")
    prefix = observation.visible.name.split(stamp)[0].rstrip("-")
    try:
        visible = _download(
            observation.visible_layer, observation.timestamp,
            v2_cache / f"{prefix}-{stamp}-visible-8k.png", cloud=True,
        )
        infrared = _download(
            observation.infrared_layer, observation.timestamp,
            v2_cache / f"{prefix}-{stamp}-infrared-8k.png", cloud=True,
        )
    except (OSError, ValueError):
        # Preserve the same observed instant if the 8K endpoint is lagging.
        # Native-resolution output is retained; only the cloud input falls back.
        if not all(_valid_cloud_image(p) for p in (observation.visible, observation.infrared)):
            raise
        visible, infrared = observation.visible, observation.infrared
    return replace(
        observation,
        visible=visible,
        infrared=infrared,
        base=base,
        lights=lights,
        terrain=terrain,
        brightness_temperature=temperature,
    )


def upgrade_preview_observation(cache: Path, observation: Observation) -> Observation:
    return upgrade_v2_observation(cache, observation)
