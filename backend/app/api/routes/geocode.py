import re

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel

from app.util.maps import GeocodingUnavailable, getCoordFromAddress

router = APIRouter(prefix="/geocode", tags=["geocode"])

POSTAL_CODE = re.compile(r"^\d{6}$")


class Coordinates(BaseModel):
    lat: float
    lng: float


# Looks up a Singapore postal code via OneMap, so the frontend never needs a
# OneMap token of its own.
@router.get("/postal/{postal_code}", response_model=Coordinates)
def lookup_postal_code(postal_code: str):
    if not POSTAL_CODE.match(postal_code):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Postal code must be 6 digits",
        )
    try:
        coords = getCoordFromAddress(postal_code)
    except GeocodingUnavailable:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="We can't look up locations right now. Please try again shortly.",
        )
    if coords is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Postal code not found",
        )
    return Coordinates(lat=coords[0], lng=coords[1])
