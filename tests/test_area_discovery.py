from __future__ import annotations

import pytest
from haversine import Unit, haversine

from utils.area_discovery import discover_area, distance_km, grid_centers, in_area, make_area

WOODLAND_HILLS = (34.1683, -118.6059)


def _area(**options):
    return make_area("Woodland Hills", "CA", *WOODLAND_HILLS, 10, **options)


def test_radius_is_converted_from_miles():
    assert _area()["radius_km"] == 16.093


def test_grid_centers_cover_the_area_at_the_given_spacing():
    area = _area()
    centers = grid_centers(area)
    assert centers[0] == WOODLAND_HILLS
    # 半径 16.093 km、间距 5 km：方格点 (i, j) 满足 hypot(i, j) * 5 <= 16.093
    assert len(centers) == 37
    assert all(haversine(WOODLAND_HILLS, c, unit=Unit.KILOMETERS) <= area["radius_km"] + 1e-6 for c in centers)
    nearest = sorted(haversine(WOODLAND_HILLS, c, unit=Unit.KILOMETERS) for c in centers[1:5])
    assert all(abs(d - 5) < 1e-6 for d in nearest)


def test_in_area_uses_the_distance_to_the_center():
    area = _area()
    tarzana = {"google_place_id": "T", "latitude": 34.1722, "longitude": -118.5536}
    santa_monica = {"google_place_id": "S", "latitude": 34.0195, "longitude": -118.4912}
    assert in_area(area, tarzana) and not in_area(area, santa_monica)
    with pytest.raises(ValueError, match="place_without_coordinates"):
        distance_km(area, {"google_place_id": "X", "latitude": None, "longitude": None})


class _Client:
    """按中心点返回固定地点的 scraper 客户端，记录调用参数。"""

    def __init__(self, places):
        self.places, self.calls = places, []

    def discover(self, name, keywords, **options):
        self.calls.append((name, list(keywords), options))
        return self.places


def test_discover_area_caches_each_center_and_drops_places_outside_the_radius(tmp_path):
    area = _area(spacing_km=10)
    inside = {"google_place_id": "IN", "latitude": 34.1722, "longitude": -118.5536}
    outside = {"google_place_id": "OUT", "latitude": 34.0195, "longitude": -118.4912}
    client = _Client([inside, outside])
    assert discover_area(client, area, tmp_path) == [inside]
    centers = grid_centers(area)
    assert len(client.calls) == len(centers) == len(list(tmp_path.iterdir()))
    name, keywords, options = client.calls[0]
    assert keywords == ["med spa", "aesthetic clinic", "botox"]
    assert options["center"] == centers[0] and options["zoom"] == 14 and options["depth"] == 1
    # 中断后重新运行：已缓存的中心点不再抓取
    again = _Client([])
    assert discover_area(again, area, tmp_path) == [inside] and again.calls == []
