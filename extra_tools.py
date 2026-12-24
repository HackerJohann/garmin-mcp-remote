"""Starts the upstream garmin-mcp server with two extra read-only tools.

lookup_barcode reads a product from Open Food Facts (ODbL,
https://world.openfoodfacts.org); only the barcode is sent there.
get_weather reads a forecast from Open-Meteo (CC BY 4.0, free for
non-commercial use, https://open-meteo.com); only the coordinates are sent there.
"""

import json
import re

import garmin_mcp
import httpx
from garmin_mcp import nutrition
from mcp.types import ToolAnnotations

URL = "https://world.openfoodfacts.org/api/v2/product/{}.json"
FIELDS = "product_name,product_name_de,brands,quantity,serving_quantity,nutriments"
HEADERS = {"User-Agent": "garmin-mcp-remote/barcode (https://github.com/HackerJohann/garmin-mcp-remote)"}

# our name -> (Open Food Facts name, factor). Open Food Facts stores grams per 100 g.
NUTRIENTS = {
    "kcal": ("energy-kcal", 1),
    "protein": ("proteins", 1),
    "carbs": ("carbohydrates", 1),
    "fat": ("fat", 1),
    "fiber": ("fiber", 1),
    "salt": ("salt", 1),
    "omega3": ("omega-3-fat", 1),
    "calcium": ("calcium", 1000),
    "iron": ("iron", 1000),
    "zinc": ("zinc", 1000),
    "magnesium": ("magnesium", 1000),
    "vit_c": ("vitamin-c", 1000),
    "vit_e": ("vitamin-e", 1000),
    "vit_d": ("vitamin-d", 1_000_000),
    "b12": ("vitamin-b12", 1_000_000),
    "iodine": ("iodine", 1_000_000),
}


WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
DAILY = (
    "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
    "precipitation_sum,snowfall_sum,wind_speed_10m_max,sunrise,sunset"
)
HOURLY = "temperature_2m,precipitation_probability,precipitation,wind_speed_10m"


async def get_weather(latitude: float, longitude: float, days: int = 4) -> str:
    """Daily and hourly weather forecast for a place, from Open-Meteo.

    Times are local to Europe/Berlin. Temperatures in °C, rain in mm, snow in cm,
    wind in km/h, probability in percent.

    Args:
        latitude: Latitude in degrees
        longitude: Longitude in degrees
        days: Number of forecast days, 1 to 7
    """
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return json.dumps({"error": "coordinates out of range"})
    params = {
        "latitude": latitude,
        "longitude": longitude,
        "forecast_days": max(1, min(int(days), 7)),
        "timezone": "Europe/Berlin",
        "daily": DAILY,
        "hourly": HOURLY,
    }
    try:
        async with httpx.AsyncClient(timeout=15, headers=HEADERS) as client:
            response = await client.get(WEATHER_URL, params=params)
        response.raise_for_status()
        data = response.json()
        return json.dumps({"daily": data.get("daily"), "hourly": data.get("hourly")})
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps({"error": f"Open-Meteo request failed: {type(exc).__name__}"})


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_product(code, payload):
    product = payload.get("product") if payload.get("status") == 1 else None
    if not product:
        return {"found": False, "barcode": code}
    values = product.get("nutriments") or {}
    per_100g = {}
    for name, (source, factor) in NUTRIENTS.items():
        amount = _number(values.get(source + "_100g"))
        if amount is not None:
            per_100g[name] = round(amount * factor, 3)
    return {
        "found": True,
        "barcode": code,
        "name": product.get("product_name_de") or product.get("product_name") or "",
        "brand": product.get("brands") or "",
        "quantity": product.get("quantity") or "",
        "serving_g": _number(product.get("serving_quantity")),
        "per_100g": per_100g,
    }


async def lookup_barcode(barcode: str) -> str:
    """Look up a packaged food by its EAN/UPC barcode in Open Food Facts.

    Returns name, brand, package size and nutrients per 100 g (kcal; protein,
    carbs, fat, fiber, salt, omega3 in g; minerals and vitamins C and E in mg;
    vit_d, b12, iodine in µg). Missing nutrients are omitted.

    Args:
        barcode: The digits printed under the barcode (8 to 14 digits)
    """
    code = re.sub(r"\s", "", barcode)
    if not re.fullmatch(r"\d{8,14}", code):
        return json.dumps({"error": "barcode must be 8 to 14 digits"})
    try:
        async with httpx.AsyncClient(timeout=15, headers=HEADERS, follow_redirects=True) as client:
            response = await client.get(URL.format(code), params={"fields": FIELDS})
        if response.status_code == 404:
            return json.dumps({"found": False, "barcode": code})
        response.raise_for_status()
        return json.dumps(parse_product(code, response.json()), ensure_ascii=False)
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps({"error": f"Open Food Facts request failed: {type(exc).__name__}"})


_register_nutrition = nutrition.register_tools


def _register_with_extras(app):
    app = _register_nutrition(app)
    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
    app.tool(annotations=read_only)(lookup_barcode)
    app.tool(annotations=read_only)(get_weather)
    return app


nutrition.register_tools = _register_with_extras

if __name__ == "__main__":
    garmin_mcp.main()
