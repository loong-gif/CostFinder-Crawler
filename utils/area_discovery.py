# 按坐标与半径发现诊所：区域内铺一组中心点，每个中心点以该点为地图中心在 Google Maps 搜索，
# 合并后按地点坐标与区域中心的距离截掉半径以外的地点。scraper 普通模式下坐标只决定地图中心，结果不按距离截断；
# Google Maps 每个关键词的列表有上限，一个中心点覆盖不了整片区域。
from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import Any, Mapping

from haversine import Unit, haversine, inverse_haversine

from utils.gmaps_scraper_client import GmapsClient
from utils.monitor_price_store import atomic_json, read_json

AREA_KEYWORDS = ("med spa", "aesthetic clinic", "botox")
DEFAULT_SPACING_KM = 5.0
# zoom 14 时 scraper 的地图视窗约 15 km × 8 km，与 5 km 的中心点间距相互重叠
DEFAULT_ZOOM = 14
KM_PER_MILE = 1.609344  # 国际英里的定义值
CENTER_MAX_TIME_S = 900
CENTER_WAIT_S = 1500


def make_area(name: str, state: str, lat: float, lon: float, radius_miles: float, *,
              spacing_km: float = DEFAULT_SPACING_KM, zoom: int = DEFAULT_ZOOM, depth: int = 1,
              keywords: list[str] | None = None) -> dict[str, Any]:
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError(f"invalid coordinates: {lat},{lon}")
    if radius_miles <= 0 or spacing_km <= 0:
        raise ValueError("radius and spacing must be positive")
    return {"name": name, "state": state, "lat": lat, "lon": lon,
            "radius_km": round(radius_miles * KM_PER_MILE, 3),
            "spacing_km": spacing_km, "zoom": zoom, "depth": depth, "keywords": list(keywords or AREA_KEYWORDS)}


def add_area_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--center", metavar="LAT,LON", help="area center for Google Maps discovery by distance")
    parser.add_argument("--radius-miles", type=float, help="area radius around --center")
    parser.add_argument("--spacing-km", type=float, default=DEFAULT_SPACING_KM,
                        help="distance between the Google Maps search centers inside the area")
    parser.add_argument("--zoom", type=int, default=DEFAULT_ZOOM, help="Google Maps zoom at each search center")
    parser.add_argument("--depth", type=int, default=1, help="scroll depth of each Google Maps search")
    parser.add_argument("--keyword", action="append",
                        help=f"Google Maps keyword at each search center, repeatable (default {list(AREA_KEYWORDS)})")


def area_from_args(args: argparse.Namespace, name: str | None, state: str | None) -> dict[str, Any] | None:
    """没有 --center 时返回 None（按城市发现）。"""
    if args.center is None:
        return None
    if args.radius_miles is None or not name or not state:
        raise SystemExit("--center needs --radius-miles, an area name and --state")
    lat, lon = (float(part) for part in args.center.split(","))
    return make_area(name, state, lat, lon, args.radius_miles, spacing_km=args.spacing_km, zoom=args.zoom,
                     depth=args.depth, keywords=args.keyword)


def grid_centers(area: Mapping[str, Any]) -> list[tuple[float, float]]:
    """以区域中心为原点、间距 spacing_km 的方格点中落在半径以内的点，按到中心的距离排列。"""
    radius, spacing = float(area["radius_km"]), float(area["spacing_km"])
    steps = int(radius // spacing)
    offsets = sorted(((east, north) for east in range(-steps, steps + 1) for north in range(-steps, steps + 1)
                      if math.hypot(east, north) * spacing <= radius),
                     key=lambda item: (math.hypot(*item), item))
    origin = (float(area["lat"]), float(area["lon"]))
    # 方位角从正北顺时针计（正东为 π/2）
    return [origin if (east, north) == (0, 0) else
            inverse_haversine(origin, math.hypot(east, north) * spacing, math.atan2(east, north), unit=Unit.KILOMETERS)
            for east, north in offsets]


def distance_km(area: Mapping[str, Any], place: Mapping[str, Any]) -> float:
    if place.get("latitude") is None or place.get("longitude") is None:
        raise ValueError(f"place_without_coordinates: {place.get('google_place_id')}")
    return haversine((float(area["lat"]), float(area["lon"])), (place["latitude"], place["longitude"]),
                     unit=Unit.KILOMETERS)


def in_area(area: Mapping[str, Any], place: Mapping[str, Any]) -> bool:
    return distance_km(area, place) <= float(area["radius_km"])


def discover_area(client: GmapsClient, area: Mapping[str, Any], cache_dir: Path) -> list[dict[str, Any]]:
    """逐个中心点抓取（每个中心点的结果存入 cache_dir，中断后从下一个中心点继续），返回半径以内的去重地点。"""
    places: dict[str, dict[str, Any]] = {}
    for index, center in enumerate(grid_centers(area)):
        path = cache_dir / f"{index:03d}.json"
        found = read_json(path)
        if found is None:
            found = client.discover(f"costfinder-area-{center[0]:.6f},{center[1]:.6f}", area["keywords"],
                                    depth=area["depth"], zoom=area["zoom"], center=center,
                                    max_time=CENTER_MAX_TIME_S, wait_timeout=CENTER_WAIT_S)
            cache_dir.mkdir(parents=True, exist_ok=True)
            atomic_json(path, found)
        for place in found:
            places.setdefault(place["google_place_id"], place)
    return [place for place in places.values() if in_area(area, place)]
