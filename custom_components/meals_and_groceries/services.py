"""Catalog services (products/dishes) with responses.

Mirror the panel's websocket commands so automations, scripts and tools that
only speak HA services (e.g. an MCP server) can read and extend the catalog.
Products and dishes are referenced by name or id; names are matched
case-insensitively.
"""

from __future__ import annotations

import dataclasses

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .const import (
    DISH_KINDS,
    DOMAIN,
    GLOBAL_DATA_KEY,
    SUBENTRY_TYPE_SHOPPING_LIST,
)
from .models import Dish, Product, ShoppingCategory

GET_CATALOG_SCHEMA = vol.Schema({})

ADD_PRODUCT_SCHEMA = vol.Schema(
    {
        vol.Required("name"): cv.string,
        vol.Required("store"): cv.string,
        vol.Optional("category"): cv.string,
    }
)

ADD_DISH_SCHEMA = vol.Schema(
    {
        vol.Required("name"): cv.string,
        vol.Optional("kind", default="dish"): vol.In(DISH_KINDS),
        vol.Optional("notes"): cv.string,
        vol.Optional("ingredients", default=list): vol.All(cv.ensure_list, [cv.string]),
    }
)

UPDATE_DISH_SCHEMA = vol.Schema(
    {
        vol.Required("dish"): cv.string,
        vol.Optional("name"): cv.string,
        vol.Optional("kind"): vol.In(DISH_KINDS),
        vol.Optional("notes"): vol.Any(cv.string, None),
        vol.Optional("add_ingredients", default=list): vol.All(
            cv.ensure_list, [cv.string]
        ),
        vol.Optional("remove_ingredients", default=list): vol.All(
            cv.ensure_list, [cv.string]
        ),
    }
)


def _global_data(hass: HomeAssistant) -> dict:
    return hass.data[DOMAIN][GLOBAL_DATA_KEY]


def _norm(value: str) -> str:
    return value.strip().casefold()


def _stores(hass: HomeAssistant) -> dict[str, str]:
    """Shopping-list subentry id -> title."""
    entry = _global_data(hass)["entry"]
    return {
        subentry_id: subentry.title
        for subentry_id, subentry in entry.subentries.items()
        if subentry.subentry_type == SUBENTRY_TYPE_SHOPPING_LIST
    }


def _categories(hass: HomeAssistant, subentry_id: str) -> list[ShoppingCategory]:
    list_data = hass.data[DOMAIN].get(subentry_id)
    if not list_data:
        return []
    return list(list_data["categories"].categories)


def _resolve_store(hass: HomeAssistant, ref: str) -> str:
    stores = _stores(hass)
    if ref in stores:
        return ref
    matches = [sid for sid, title in stores.items() if _norm(title) == _norm(ref)]
    if len(matches) != 1:
        raise ServiceValidationError(
            f"Unknown shopping list '{ref}' (known: {', '.join(stores.values())})"
        )
    return matches[0]


def _resolve_category(hass: HomeAssistant, subentry_id: str, ref: str) -> str:
    categories = _categories(hass, subentry_id)
    for category in categories:
        if category.id == ref or _norm(category.name) == _norm(ref):
            return category.id
    raise ServiceValidationError(
        f"Unknown category '{ref}' (known: {', '.join(c.name for c in categories)})"
    )


def _resolve_product(hass: HomeAssistant, ref: str) -> Product:
    products: list[Product] = _global_data(hass)["products"].products
    for product in products:
        if product.id == ref:
            return product
    matches = [p for p in products if _norm(p.name) == _norm(ref)]
    if not matches:
        raise ServiceValidationError(f"Unknown product '{ref}'")
    if len(matches) > 1:
        raise ServiceValidationError(
            f"Product name '{ref}' is ambiguous, use one of the ids: "
            + ", ".join(p.id for p in matches)
        )
    return matches[0]


def _resolve_dish(hass: HomeAssistant, ref: str) -> Dish:
    dishes: list[Dish] = _global_data(hass)["dishes"].dishes
    for dish in dishes:
        if dish.id == ref:
            return dish
    matches = [d for d in dishes if _norm(d.name) == _norm(ref)]
    if len(matches) != 1:
        raise ServiceValidationError(
            f"Unknown dish '{ref}'" if not matches else f"Dish name '{ref}' is ambiguous"
        )
    return matches[0]


def _product_dict(hass: HomeAssistant, product: Product) -> dict:
    stores = _stores(hass)
    category_names = {
        c.id: c.name for c in _categories(hass, product.store_subentry_id)
    }
    return {
        "id": product.id,
        "name": product.name,
        "store_subentry_id": product.store_subentry_id,
        "store": stores.get(product.store_subentry_id),
        "category_id": product.category_id,
        "category": category_names.get(product.category_id) if product.category_id else None,
    }


def _dish_dict(hass: HomeAssistant, dish: Dish) -> dict:
    product_store = _global_data(hass)["products"]
    ingredients = []
    for product_id in dish.ingredients:
        product = product_store.get(product_id)
        ingredients.append(
            {"id": product_id, "name": product.name if product else None}
        )
    data = dataclasses.asdict(dish)
    data["ingredients"] = ingredients
    return data


async def async_handle_get_catalog(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    data = _global_data(hass)
    stores = [
        {
            "subentry_id": subentry_id,
            "title": title,
            "categories": [
                {"id": c.id, "name": c.name}
                for c in sorted(_categories(hass, subentry_id), key=lambda c: c.sort_index)
            ],
        }
        for subentry_id, title in _stores(hass).items()
    ]
    return {
        "stores": stores,
        "products": [_product_dict(hass, p) for p in data["products"].products],
        "dishes": [_dish_dict(hass, d) for d in data["dishes"].dishes],
    }


async def async_handle_add_product(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    product_store = _global_data(hass)["products"]
    name = call.data["name"].strip()
    subentry_id = _resolve_store(hass, call.data["store"])
    category_id = (
        _resolve_category(hass, subentry_id, call.data["category"])
        if call.data.get("category")
        else None
    )

    for product in product_store.products:
        if product.store_subentry_id == subentry_id and _norm(product.name) == _norm(name):
            return {"created": False, "product": _product_dict(hass, product)}

    product = product_store.add(
        name, store_subentry_id=subentry_id, category_id=category_id
    )
    await product_store.async_save()
    return {"created": True, "product": _product_dict(hass, product)}


async def async_handle_add_dish(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    dish_store = _global_data(hass)["dishes"]
    name = call.data["name"].strip()
    if any(_norm(d.name) == _norm(name) for d in dish_store.dishes):
        raise ServiceValidationError(f"Dish '{name}' already exists")

    ingredient_ids: list[str] = []
    for ref in call.data["ingredients"]:
        product_id = _resolve_product(hass, ref).id
        if product_id not in ingredient_ids:
            ingredient_ids.append(product_id)

    dish = dish_store.add(
        name,
        kind=call.data["kind"],
        notes=call.data.get("notes"),
        ingredients=ingredient_ids,
    )
    await dish_store.async_save()
    return {"dish": _dish_dict(hass, dish)}


async def async_handle_update_dish(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    dish_store = _global_data(hass)["dishes"]
    dish = _resolve_dish(hass, call.data["dish"])

    name = call.data.get("name", dish.name).strip()
    if _norm(name) != _norm(dish.name) and any(
        _norm(d.name) == _norm(name) for d in dish_store.dishes
    ):
        raise ServiceValidationError(f"Dish '{name}' already exists")

    # Resolve everything before touching the dish so a bad reference changes nothing.
    to_add = [_resolve_product(hass, ref).id for ref in call.data["add_ingredients"]]
    to_remove = {_resolve_product(hass, ref).id for ref in call.data["remove_ingredients"]}

    ingredients = [i for i in dish.ingredients if i not in to_remove]
    for product_id in to_add:
        if product_id not in ingredients:
            ingredients.append(product_id)

    dish_store.update(
        dish.id,
        name=name,
        kind=call.data.get("kind", dish.kind),
        notes=call.data.get("notes", dish.notes),
        ingredients=ingredients,
    )
    await dish_store.async_save()
    return {"dish": _dish_dict(hass, dish)}
