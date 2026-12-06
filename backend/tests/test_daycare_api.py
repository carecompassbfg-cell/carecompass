"""Daycare endpoint tests with a fake DB session — no network, no Postgres."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.main import app
from app.api.routes.services import dementia_daycare


def _centre(i, lat, lng):
    return SimpleNamespace(
        id=i, friendly_id=f"c{i}", name=f"Centre {i}", lat=lat, lng=lng,
        postal_code="560123", operating_hours=[], photos=[],
    )


@pytest.fixture
def fake_db():
    db = MagicMock()
    query = db.query.return_value
    query.all.return_value = [_centre(1, 1.30, 103.80), _centre(2, 1.40, 103.90)]
    query.filter.return_value.all.return_value = []  # no reviews
    query.offset.return_value.limit.return_value.all.return_value = []
    app.dependency_overrides[get_db] = lambda: db
    yield db
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def client(fake_db):
    return TestClient(app, raise_server_exceptions=False)


URL = "/services/dementia-daycare/recommendations"


def test_recommendations_503_when_geocoding_down(client):
    with patch.object(
        dementia_daycare, "getCoordFromAddress",
        side_effect=dementia_daycare.GeocodingUnavailable("down"),
    ):
        r = client.post(URL, json={"location": "560123"})
    assert r.status_code == 503
    assert "try again" in r.json()["detail"]


def test_recommendations_400_when_address_not_found(client):
    with patch.object(dementia_daycare, "getCoordFromAddress", return_value=None):
        r = client.post(URL, json={"location": "000000"})
    assert r.status_code == 400


def test_recommendations_ok_with_location_and_no_google(client):
    with patch.object(
        dementia_daycare, "getCoordFromAddress", return_value=(1.30, 103.80)
    ), patch.object(dementia_daycare, "getRouteDistance", return_value=None):
        r = client.post(URL, json={"location": "560123"})
    assert r.status_code == 200
    body = r.json()
    assert [c["id"] for c in body] == [1, 2]
    assert body[0]["distanceFromHome"] == 0


def test_recommendations_rejects_bad_limit(client):
    assert client.post(URL + "?limit=-1", json={}).status_code == 422
    assert client.post(URL + "?limit=0", json={}).status_code == 422


@pytest.mark.parametrize(
    "path",
    ["/services/dementia-daycare", "/reviews"],
)
@pytest.mark.parametrize("params", ["skip=-1", "limit=-1"])
def test_list_rejects_negative_pagination(client, fake_db, path, params):
    r = client.get(f"{path}?{params}")
    assert r.status_code == 422
    fake_db.query.assert_not_called()


def test_list_accepts_valid_pagination(client):
    assert client.get("/services/dementia-daycare?skip=0&limit=10").status_code == 200


# --- /geocode/postal ---------------------------------------------------------

from app.api.routes import geocode


@pytest.mark.parametrize(
    "outcome, status",
    [((1.37, 103.84), 200), (None, 404)],
)
def test_postal_lookup(client, outcome, status):
    with patch.object(geocode, "getCoordFromAddress", return_value=outcome):
        r = client.get("/geocode/postal/560123")
    assert r.status_code == status
    if status == 200:
        assert r.json() == {"lat": 1.37, "lng": 103.84}


def test_postal_lookup_503_when_onemap_down(client):
    with patch.object(
        geocode, "getCoordFromAddress",
        side_effect=geocode.GeocodingUnavailable("down"),
    ):
        r = client.get("/geocode/postal/560123")
    assert r.status_code == 503


@pytest.mark.parametrize("bad", ["56012", "abcdef", "5601234"])
def test_postal_lookup_rejects_non_postal(client, bad):
    with patch.object(geocode, "getCoordFromAddress") as lookup:
        r = client.get(f"/geocode/postal/{bad}")
    assert r.status_code == 422
    lookup.assert_not_called()
