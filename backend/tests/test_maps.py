"""Unit tests for app.util.maps — no network, no database."""

from unittest.mock import MagicMock, patch

import pytest
import requests

from app.util import maps


def _onemap_response(results):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"found": len(results), "results": results}
    return resp


def test_coord_prefers_exact_postal_match():
    results = [
        {"POSTAL": "560124", "LATITUDE": "1.0", "LONGITUDE": "103.0"},
        {"POSTAL": "560123", "LATITUDE": "1.37", "LONGITUDE": "103.84"},
    ]
    with patch.object(maps.requests, "get", return_value=_onemap_response(results)):
        assert maps.getCoordFromAddress("560123") == (1.37, 103.84)


def test_coord_none_when_not_found():
    with patch.object(maps.requests, "get", return_value=_onemap_response([])):
        assert maps.getCoordFromAddress("000000") is None
    assert maps.getCoordFromAddress("  ") is None


@pytest.fixture
def maps_log(caplog, monkeypatch):
    # alembic's fileConfig (run by the migration tests) disables existing
    # loggers; re-enable this one so log assertions don't depend on test order
    monkeypatch.setattr(maps.logger, "disabled", False)
    caplog.set_level("WARNING", logger=maps.logger.name)
    return caplog


def _raw_response(status_code, text, json_value=None, json_error=False):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    if json_error:
        resp.json.side_effect = ValueError("Expecting value: line 1 column 1")
    else:
        resp.json.return_value = json_value
    return resp


def test_coord_unavailable_when_onemap_unreachable():
    with patch.object(
        maps.requests, "get", side_effect=requests.ConnectionError("down")
    ):
        with pytest.raises(maps.GeocodingUnavailable):
            maps.getCoordFromAddress("560123")


def test_coord_unavailable_on_error_status(maps_log):
    resp = _raw_response(403, '{"error": "Forbidden"}', {"error": "Forbidden"})
    with patch.object(maps.requests, "get", return_value=resp):
        with pytest.raises(maps.GeocodingUnavailable):
            maps.getCoordFromAddress("560123")
    assert "403" in maps_log.text
    assert "560123" not in maps_log.text  # never log the user's address


def test_coord_unavailable_on_non_json_body(maps_log):
    html = "<html>" + "x" * 1000 + "</html>"
    resp = _raw_response(200, html, json_error=True)
    with patch.object(maps.requests, "get", return_value=resp):
        with pytest.raises(maps.GeocodingUnavailable):
            maps.getCoordFromAddress("560123")
    assert "non-JSON" in maps_log.text
    assert "x" * 300 not in maps_log.text  # body is truncated


def test_coord_unavailable_when_found_and_results_missing():
    resp = _raw_response(200, '{"error": "x"}', {"error": "x"})
    with patch.object(maps.requests, "get", return_value=resp):
        with pytest.raises(maps.GeocodingUnavailable):
            maps.getCoordFromAddress("560123")


def test_coord_ok_without_found_key():
    results = [{"POSTAL": "560123", "LATITUDE": "1.37", "LONGITUDE": "103.84"}]
    resp = _raw_response(200, "{}", {"results": results})
    with patch.object(maps.requests, "get", return_value=resp):
        assert maps.getCoordFromAddress("560123") == (1.37, 103.84)


def test_route_none_without_key(monkeypatch):
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    monkeypatch.setattr(maps, "_gmaps_client", None)
    assert maps.getRouteDistance((1.3, 103.8), (1.35, 103.85)) is None


def test_route_none_when_google_errors(monkeypatch):
    client = MagicMock()
    client.distance_matrix.side_effect = Exception("REQUEST_DENIED")
    monkeypatch.setattr(maps, "_gmaps_client", client)
    assert maps.getRouteDistance((1.3, 103.8), (1.35, 103.85), "transit") is None


def test_route_ok(monkeypatch):
    client = MagicMock()
    client.distance_matrix.return_value = {
        "rows": [
            {
                "elements": [
                    {
                        "status": "OK",
                        "distance": {"value": 4200},
                        "duration": {"value": 900},
                    }
                ]
            }
        ]
    }
    monkeypatch.setattr(maps, "_gmaps_client", client)
    route = maps.getRouteDistance((1.3, 103.8), (1.35, 103.85), "driving")
    assert route == maps.RouteDistance(distance=4200, duration=900)
    # Driving requests must not carry the transit-only parameter
    assert "transit_routing_preference" not in client.distance_matrix.call_args.kwargs
