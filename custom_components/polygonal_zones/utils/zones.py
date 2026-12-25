"""Zone-related utility functions for the polygonal_zones integration."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import math
from typing import Any

from homeassistant.core import HomeAssistant
from shapely.affinity import scale
from shapely.errors import GEOSException
from shapely.geometry import Point, shape
from shapely.geometry.polygon import Polygon

from ..const import MAX_SUPPORTED_SCHEMA_VERSION
from .general import load_data, redact_text, redact_uri
from .geometry import (
    get_distance_to_centroid,
    get_distance_to_exterior_points,
    haversine_distances,
)
from .limits import (
    MAX_FEATURES_PER_COLLECTION,
    MAX_TOTAL_VERTICES_PER_COLLECTION,
    SUPPORTED_GEOMETRY_TYPES,
    count_geometry_vertices,
)

__all__ = [
    "UnsupportedSchemaVersion",
    "Zone",
    "ZoneFileCorrupt",
    "ZoneLoadResult",
    "get_distance_to_centroid",
    "get_distance_to_exterior_points",
    "get_locations_zone",
    "get_zones",
    "haversine_distances",
    "load_zones",
    "validate_zone_document",
    "zone_id",
    "zone_key",
]

_LOGGER = logging.getLogger(__name__)


class UnsupportedSchemaVersion(ValueError):
    """Raised when a zone file declares a schema_version this integration can't read."""


class ZoneFileCorrupt(ValueError):
    """Raised when a zone file can be fetched/parsed as JSON but fails structural checks.

    Covers: top-level not a FeatureCollection, ``features`` missing or not a list,
    a feature missing ``geometry`` / ``properties`` / ``properties.name``, or an
    unparseable geometry.
    """


@dataclass
class Zone:
    """A single named polygonal zone with optional priority + extra properties."""

    name: str
    geometry: Polygon
    priority: int = 0
    properties: dict[str, Any] = field(default_factory=dict)


def zone_id(zone: Zone) -> str | None:
    """The producer-stamped ``properties.id``, when it is a usable one."""
    value = zone.properties.get("id")
    return value if isinstance(value, str) and value else None


def zone_key(zone: Zone) -> str:
    """Return the stable identifier for a zone.

    Its ``properties.id`` (the editor add-on's stable per-zone UUID, see
    docs/ZONES_FORMAT.md) when the producer stamped one, else its ``name``.
    Used to match a config-designated "home zone" that survives a rename when
    the producer sets ``id`` — matching by name alone fails silently (no
    error, permanently unmatched) if the zone is later renamed.
    """
    return zone_id(zone) or zone.name


@dataclass
class ZoneLoadResult:
    """Outcome of a multi-URI zone load.

    ``zones`` is the union of every feature successfully parsed.
    ``failures`` records per-URI failures as ``(uri, message)`` tuples; callers
    that want graceful degradation use it to surface the failure list in
    diagnostics without aborting the whole load.
    """

    zones: list[Zone] = field(default_factory=list)
    failures: list[tuple[str, str]] = field(default_factory=list)


def _parse_feature(feature: Any, default_priority: int) -> Zone:
    """Validate a single GeoJSON Feature and convert it to a ``Zone``.

    Raises ``ZoneFileCorrupt`` with an actionable message when any expected
    field is missing or malformed, so callers get a typed failure instead of
    a raw KeyError/TypeError escaping from deep inside the parse loop.
    """
    if not isinstance(feature, dict):
        raise ZoneFileCorrupt("feature is not an object")
    properties = feature.get("properties")
    if not isinstance(properties, dict):
        raise ZoneFileCorrupt("feature has no 'properties' object")
    name = properties.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ZoneFileCorrupt("feature 'properties.name' is missing or not a non-empty string")
    geometry_data = feature.get("geometry")
    if not isinstance(geometry_data, dict):
        raise ZoneFileCorrupt(f"feature {name!r} has no 'geometry' object")
    # Restrict to Polygon/MultiPolygon at the boundary, matching the mutation
    # validator. Without this a non-Polygon geometry (a) counts as 0 vertices,
    # slipping past MAX_TOTAL_VERTICES_PER_COLLECTION, and (b) later crashes the
    # tie-break which assumes ``.exterior``. Reject the type before shape().
    geom_type = geometry_data.get("type")
    if geom_type not in SUPPORTED_GEOMETRY_TYPES:
        raise ZoneFileCorrupt(
            f"feature {name!r} has unsupported geometry type {geom_type!r}; "
            f"expected one of {sorted(SUPPORTED_GEOMETRY_TYPES)}"
        )

    if "priority" in properties:
        raw_priority = properties["priority"]
        if not isinstance(raw_priority, int | str):
            raise ZoneFileCorrupt(
                f"feature {name!r} has non-integer priority of type {type(raw_priority).__name__}"
            )
        try:
            priority = int(raw_priority)
        except (TypeError, ValueError) as err:
            raise ZoneFileCorrupt(
                f"feature {name!r} has non-integer priority {raw_priority!r}"
            ) from err
    else:
        priority = default_priority

    try:
        geometry = shape(geometry_data)
    except (GEOSException, TypeError, ValueError, KeyError) as err:
        raise ZoneFileCorrupt(f"feature {name!r} has unparseable geometry: {err}") from err

    return Zone(
        name=name,
        geometry=geometry,
        priority=priority,
        properties=dict(properties),
    )


def _parse_zone_document(raw: str, idx: int, prioritize: bool, uri: str) -> list[Zone]:
    """Parse + validate one zone document into ``Zone`` objects (CPU-only).

    Runs in an executor (see :func:`_load_zones_from_uri`): ``json.loads`` on a
    multi-MiB file and shapely geometry construction for up to
    ``MAX_TOTAL_VERTICES_PER_COLLECTION`` vertices can each take tens to hundreds
    of milliseconds, which must not block the event loop on every reload.
    """
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as err:
        # RecursionError: a deeply-nested adversarial JSON payload. Catch it for
        # parity with the mutation-service parsers (services/helpers.py) so it
        # surfaces as a typed ZoneFileCorrupt, not a raw traceback.
        raise ZoneFileCorrupt(f"not valid JSON: {err}") from err
    if not isinstance(data, dict):
        raise ZoneFileCorrupt("top-level payload is not an object")

    # Be at least as strict as the mutation-service validator, which rejects a
    # non-FeatureCollection. Without this, a payload missing the type member
    # (e.g. ``{"features": [...]}``) was silently accepted on the load path.
    if data.get("type") != "FeatureCollection":
        raise ZoneFileCorrupt("top-level 'type' must be 'FeatureCollection'")

    pz = data.get("polygonal_zones")
    if isinstance(pz, dict):
        declared_version = pz.get("schema_version", 1)
        if isinstance(declared_version, int) and declared_version > MAX_SUPPORTED_SCHEMA_VERSION:
            raise UnsupportedSchemaVersion(
                f"Zone file {redact_uri(uri)!r} declares schema_version={declared_version}; "
                f"this integration supports up to {MAX_SUPPORTED_SCHEMA_VERSION}. "
                "See docs/ZONES_FORMAT.md."
            )

    features = data.get("features")
    if not isinstance(features, list):
        raise ZoneFileCorrupt("'features' is missing or not a list")

    # Read-time caps. A remote/file producer is not bound by the mutation
    # service's validator, so enforce the same bounds here — otherwise a large
    # (or adversarial) zones.json makes every state_changed event run shapely
    # over an unbounded vertex set on the event loop.
    if len(features) > MAX_FEATURES_PER_COLLECTION:
        raise ZoneFileCorrupt(
            f"zone file has {len(features)} features; limit is {MAX_FEATURES_PER_COLLECTION}"
        )
    total_vertices = sum(
        count_geometry_vertices(feature["geometry"])
        for feature in features
        if isinstance(feature, dict) and isinstance(feature.get("geometry"), dict)
    )
    if total_vertices > MAX_TOTAL_VERTICES_PER_COLLECTION:
        raise ZoneFileCorrupt(
            f"zone file has {total_vertices} vertices; limit is {MAX_TOTAL_VERTICES_PER_COLLECTION}"
        )

    default_priority = idx if prioritize else 0
    return [_parse_feature(feature, default_priority) for feature in features]


def validate_zone_document(raw: str, uri: str = "<zone mutation>") -> None:
    """Raise ``ZoneFileCorrupt`` unless ``raw`` parses as a zone document.

    The mutation services call this on the exact bytes they are about to write,
    with the parser the loader uses, so a service call can never persist a file
    that stops every zone from loading on the next start.
    """
    _parse_zone_document(raw, 0, False, uri)


async def _load_zones_from_uri(
    uri: str,
    idx: int,
    prioritize: bool,
    hass: HomeAssistant,
    *,
    allow_private_urls: bool = False,
    token: str | None = None,
    trusted_host: bool = False,
) -> list[Zone]:
    """Fetch one zone file and parse it off the event loop.

    The network fetch stays on the loop; the CPU-heavy parse (``json.loads`` +
    shapely construction) is offloaded to the executor.
    """
    raw = await load_data(
        uri, hass, allow_private_urls=allow_private_urls, token=token, trusted_host=trusted_host
    )
    return await hass.async_add_executor_job(_parse_zone_document, raw, idx, prioritize, uri)


async def load_zones(
    uris: list[str],
    hass: HomeAssistant,
    prioritize: bool,
    *,
    allow_private_urls: bool = False,
    token: str | None = None,
    addon_url: str | None = None,
) -> ZoneLoadResult:
    """Load every URI independently; return successes plus per-URI failure records.

    Partial-success semantics: one flaky URI no longer kills the whole load.
    Each URI's failure is logged at WARNING (redacted URI, no stacktrace) and recorded on the
    returned result, so the entity can still resolve zones from healthy sources
    and the failing sources can be surfaced in diagnostics.

    ``allow_private_urls`` relaxes the SSRF resolver for RFC-1918 / ULA
    addresses so a user can point the integration at a LAN-installed source.
    ``token`` is only ever sent to the exact URL the add-on announced (when
    ``addon_url`` is set), or to a URI that classifies as a local add-on host
    on a hand-configured entry (see :func:`load_data`) — never to any other
    configured source.
    """
    result = ZoneLoadResult()
    for idx, uri in enumerate(uris):
        if addon_url is not None:
            uri_trusted = uri == addon_url
            uri_token = token if uri_trusted else None
        else:
            uri_trusted = False
            uri_token = token
        try:
            result.zones.extend(
                await _load_zones_from_uri(
                    uri,
                    idx,
                    prioritize,
                    hass,
                    allow_private_urls=allow_private_urls,
                    token=uri_token,
                    trusted_host=uri_trusted,
                )
            )
        except UnsupportedSchemaVersion:
            # Schema-version mismatch means the file format is ahead of this
            # integration. Propagate as a hard error so the user sees it clearly
            # instead of silently skipping the file.
            raise
        except Exception as err:
            # Log and record only the redacted URI. The raw one, and an error
            # string that embeds it, can carry credentials or a query token that
            # would end up in the HA log, in repair text and in pasted bug
            # reports. No traceback: it would print the raw exception text again.
            safe_uri = redact_uri(uri)
            message = redact_text(str(err))
            _LOGGER.warning(
                "Failed to load zones from %s: %s: %s", safe_uri, type(err).__name__, message
            )
            result.failures.append((safe_uri, message))
    return result


async def get_zones(
    uris: list[str],
    hass: HomeAssistant,
    prioritize: bool,
    *,
    allow_private_urls: bool = False,
    token: str | None = None,
    addon_url: str | None = None,
) -> list[Zone]:
    """Load every URI; return successful zones or raise if all URIs failed.

    Backward-compatible wrapper around :func:`load_zones` for callers that only
    care about the happy-path list (e.g. ``download_zones`` materialising a merge).
    When at least one URI returns zones, the failures are logged as WARNINGs and
    the union is returned. When every URI fails, ``ZoneFileCorrupt`` is raised
    with the first failure's message so existing retry/backoff logic keeps working.
    """
    result = await load_zones(
        uris,
        hass,
        prioritize,
        allow_private_urls=allow_private_urls,
        token=token,
        addon_url=addon_url,
    )
    if uris and not result.zones and result.failures:
        first_uri, first_msg = result.failures[0]
        raise ZoneFileCorrupt(
            f"All {len(result.failures)} zone URIs failed; first: {first_uri}: {first_msg}"
        )
    return result.zones


_METRES_PER_DEGREE = 111320
# Past this latitude the east-west stretch below would be absurd (and 1/cos blows up).
_MIN_COS_LAT = 0.017


def _accuracy_circle(point: Point, acc: float):
    """The ``acc`` metre radius around ``point`` as a lat/lon polygon.

    A degree of longitude is ``cos(latitude)`` as long as a degree of latitude, so a
    buffer of ``acc`` metres in degrees on both axes is a circle only at the equator;
    at 60 degrees north it covers half the east-west distance. Stretch it to match.
    """
    circle = point.buffer(acc / _METRES_PER_DEGREE)
    # A non-finite latitude would raise in math.cos; it has no meaningful stretch.
    cos_lat = max(math.cos(math.radians(point.y)), _MIN_COS_LAT) if math.isfinite(point.y) else 1.0
    return scale(circle, xfact=1 / cos_lat, yfact=1, origin=point)


def get_locations_zone(lat: float, lon: float, acc: float | None, zones: list[Zone]) -> dict | None:
    """Resolve the GPS position to the highest-priority enclosing zone.

    Args:
        lat: latitude of the GPS fix in degrees.
        lon: longitude of the GPS fix in degrees.
        acc: accuracy radius in metres, used to inflate the search point. ``None``,
            zero, negative, NaN and infinity all mean "no usable accuracy figure"
            and search the exact point without inflation — none of them means
            "match nothing". A point lying exactly on a zone boundary counts as
            inside, matching the buffered behaviour.
        zones: list of ``Zone`` objects to search.

    Returns:
        ``{"name": ..., "distance_to_centroid": <metres>, "matched_zones": [...],
        "zone_key": ...}`` or ``None`` if the point falls outside every zone.

        ``matched_zones`` is the full list of zone names the buffered GPS point
        intersects (including the winner) — used for overlap-debugging in the
        mirror entity's attributes. ``zone_key`` is the winning zone's stable
        identifier (see :func:`zone_key`) — used to check it against a
        config-designated "home zone".
    """
    if not zones:
        return None

    gps_point = Point(lon, lat)
    # Point.buffer(0) is EMPTY and intersects nothing, and the caller only checks
    # that the gps_accuracy key is present (TrackerEntity types it ``float | None``):
    # None, 0 and NaN must all mean "no accuracy figure", not "outside everything".
    # isfinite also keeps infinity out of buffer(), which raises ValueError.
    search_area = (
        _accuracy_circle(gps_point, acc)
        if acc is not None and math.isfinite(acc) and acc > 0
        else gps_point
    )

    possible = [z for z in zones if search_area.intersects(z.geometry)]
    if not possible:
        return None

    matched_names = [z.name for z in possible]

    if len(possible) == 1:
        z = possible[0]
        return {
            "name": z.name,
            "distance_to_centroid": get_distance_to_centroid(z.geometry, gps_point),
            "matched_zones": matched_names,
            "zone_key": zone_key(z),
        }

    # Filter to the highest-priority candidates (lowest priority value wins)
    min_priority = min(z.priority for z in possible)
    candidates = [z for z in possible if z.priority == min_priority]

    # The accuracy circle can reach a neighbouring zone the reported position is not in.
    # A zone that holds the position itself wins over one the circle only touches.
    containing = [z for z in candidates if z.geometry.intersects(gps_point)]
    closest = min(
        containing or candidates,
        key=lambda z: get_distance_to_exterior_points(z.geometry, gps_point),
    )
    return {
        "name": closest.name,
        "distance_to_centroid": get_distance_to_centroid(closest.geometry, gps_point),
        "matched_zones": matched_names,
        "zone_key": zone_key(closest),
    }
