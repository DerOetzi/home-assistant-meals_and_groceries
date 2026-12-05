from __future__ import annotations

import os
from datetime import datetime

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store

from . import panel, services, websocket_api
from .barcode import SCAN_BARCODE_SCHEMA, async_handle_scan_barcode
from .const import (
    DOMAIN,
    EVENT_PANEL_TAB_SELECTED,
    EVENT_SHOPPING_LIST_SELECTED,
    GLOBAL_DATA_KEY,
    PANEL_TAB_SHOPPINGLIST,
    PANEL_TABS,
    PLATFORMS,
    SERVICE_ADD_DISH,
    SERVICE_ADD_PRODUCT,
    SERVICE_GET_CATALOG,
    SERVICE_SCAN_BARCODE,
    SERVICE_SELECT_PANEL_TAB,
    SERVICE_SELECT_SHOPPING_LIST,
    SERVICE_SET_DAY_MEAL,
    SERVICE_UPDATE_DISH,
    STORAGE_VERSION,
    SUBENTRY_TYPE_SHOPPING_LIST,
)
from .mealplan import (
    SET_DAY_MEAL_SCHEMA,
    async_handle_midnight_reset,
    async_handle_set_day_meal,
)
from .store import (
    CategoryStore,
    DishStore,
    GroupStore,
    MealPlanStore,
    ProductStore,
    TabStore,
    TodoItemStore,
)

_FRONTEND_REGISTERED_KEY = "_frontend_registered"

SELECT_SHOPPING_LIST_SCHEMA = vol.Schema({vol.Required("entity_id"): cv.entity_id})
SELECT_PANEL_TAB_SCHEMA = vol.Schema({vol.Required("tab"): vol.In(PANEL_TABS)})


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data.setdefault(DOMAIN, {})

    product_store = ProductStore(hass)
    await product_store.async_load()

    dish_store = DishStore(hass)
    await dish_store.async_load()

    mealplan_store = MealPlanStore(hass)
    await mealplan_store.async_load()

    group_store = GroupStore(hass)
    await group_store.async_load()

    tab_store = TabStore(hass)
    await tab_store.async_load()

    async def _handle_scan_barcode(call: ServiceCall) -> None:
        await async_handle_scan_barcode(hass, call)

    async def _handle_set_day_meal(call: ServiceCall) -> None:
        await async_handle_set_day_meal(hass, call)

    async def _handle_select_shopping_list(call: ServiceCall) -> None:
        _async_select_shopping_list(hass, call.data["entity_id"])

    async def _handle_select_panel_tab(call: ServiceCall) -> None:
        _async_select_panel_tab(hass, call.data["tab"])

    async def _handle_midnight(now: datetime) -> None:
        await async_handle_midnight_reset(hass, now)

    hass.services.async_register(
        DOMAIN, SERVICE_SCAN_BARCODE, _handle_scan_barcode, schema=SCAN_BARCODE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_DAY_MEAL, _handle_set_day_meal, schema=SET_DAY_MEAL_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SELECT_SHOPPING_LIST,
        _handle_select_shopping_list,
        schema=SELECT_SHOPPING_LIST_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SELECT_PANEL_TAB,
        _handle_select_panel_tab,
        schema=SELECT_PANEL_TAB_SCHEMA,
    )

    _catalog_services = (
        (SERVICE_GET_CATALOG, services.async_handle_get_catalog, services.GET_CATALOG_SCHEMA, SupportsResponse.ONLY),
        (SERVICE_ADD_PRODUCT, services.async_handle_add_product, services.ADD_PRODUCT_SCHEMA, SupportsResponse.OPTIONAL),
        (SERVICE_ADD_DISH, services.async_handle_add_dish, services.ADD_DISH_SCHEMA, SupportsResponse.OPTIONAL),
        (SERVICE_UPDATE_DISH, services.async_handle_update_dish, services.UPDATE_DISH_SCHEMA, SupportsResponse.OPTIONAL),
    )
    for service, handler, schema, supports_response in _catalog_services:

        async def _handle(call: ServiceCall, _handler=handler):
            return await _handler(hass, call)

        hass.services.async_register(
            DOMAIN, service, _handle, schema=schema, supports_response=supports_response
        )

    midnight_unsub = async_track_time_change(
        hass, _handle_midnight, hour=0, minute=10, second=0
    )

    hass.data[DOMAIN][GLOBAL_DATA_KEY] = {
        "entry": entry,
        "products": product_store,
        "dishes": dish_store,
        "mealplan": mealplan_store,
        "groups": group_store,
        "tabs": tab_store,
        "midnight_unsub": midnight_unsub,
    }

    if not hass.data[DOMAIN].get(_FRONTEND_REGISTERED_KEY):
        websocket_api.async_setup(hass)
        await panel.async_setup(hass)
        hass.data[DOMAIN][_FRONTEND_REGISTERED_KEY] = True

    for subentry_id, subentry in entry.subentries.items():
        if subentry.subentry_type != SUBENTRY_TYPE_SHOPPING_LIST:
            continue
        category_store = CategoryStore(hass, subentry_id)
        await category_store.async_load()

        todo_store = TodoItemStore(hass, subentry_id)
        await todo_store.async_load()

        hass.data[DOMAIN][subentry_id] = {
            "categories": category_store,
            "todo_items": todo_store,
        }

    await _async_cleanup_orphaned_stores(hass, entry)
    await _async_cleanup_dangling_refs(hass, entry)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))

    return True


def _async_select_shopping_list(hass: HomeAssistant, entity_id: str) -> None:
    """Select the shopping list shown on the panel's shopping-list tab.

    Takes the todo entity of one of the integration's lists (its unique_id is
    the shopping-list subentry id), remembers the selection and pushes it to
    all connected panels via an event."""
    registry = er.async_get(hass)
    reg_entry = registry.async_get(entity_id)
    subentry_id = reg_entry.unique_id if reg_entry else None
    if (
        reg_entry is None
        or reg_entry.platform != DOMAIN
        or subentry_id not in hass.data[DOMAIN]
    ):
        raise ServiceValidationError(
            f"{entity_id} is not a Meals & Groceries shopping list"
        )
    hass.data[DOMAIN][GLOBAL_DATA_KEY]["selected_store_id"] = subentry_id
    hass.bus.async_fire(
        EVENT_SHOPPING_LIST_SELECTED,
        {"subentry_id": subentry_id, "entity_id": entity_id},
    )
    # Picking a list to shop from implies wanting to see it.
    _async_select_panel_tab(hass, PANEL_TAB_SHOPPINGLIST)


def _async_select_panel_tab(hass: HomeAssistant, tab: str) -> None:
    """Switch the daily tab (Wochenplan/Einkaufsliste) shown on the panel,
    e.g. from a zone automation ("arriving home" -> mealplan)."""
    hass.data[DOMAIN][GLOBAL_DATA_KEY]["selected_tab"] = tab
    hass.bus.async_fire(EVENT_PANEL_TAB_SELECTED, {"tab": tab})


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Adding/removing a shopping-list subentry does not reload the entry on
    its own — this listener does, so the todo/sensor platforms pick up the
    change (verified empirically; HA does not appear to auto-reload)."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN][GLOBAL_DATA_KEY]["midnight_unsub"]()
        hass.services.async_remove(DOMAIN, SERVICE_SCAN_BARCODE)
        hass.services.async_remove(DOMAIN, SERVICE_SET_DAY_MEAL)
        hass.services.async_remove(DOMAIN, SERVICE_SELECT_SHOPPING_LIST)
        hass.services.async_remove(DOMAIN, SERVICE_SELECT_PANEL_TAB)
        for service in (
            SERVICE_GET_CATALOG,
            SERVICE_ADD_PRODUCT,
            SERVICE_ADD_DISH,
            SERVICE_UPDATE_DISH,
        ):
            hass.services.async_remove(DOMAIN, service)
        hass.data[DOMAIN].pop(GLOBAL_DATA_KEY, None)
        for subentry_id in list(entry.subentries):
            hass.data[DOMAIN].pop(subentry_id, None)
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    panel.async_remove(hass)
    hass.data[DOMAIN].pop(_FRONTEND_REGISTERED_KEY, None)
    await ProductStore(hass).async_remove()
    await DishStore(hass).async_remove()
    await MealPlanStore(hass).async_remove()
    await GroupStore(hass).async_remove()
    await TabStore(hass).async_remove()
    for subentry_id in entry.subentries:
        await CategoryStore(hass, subentry_id).async_remove()
        await TodoItemStore(hass, subentry_id).async_remove()


async def _async_cleanup_dangling_refs(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop references to entities that no longer exist (e.g. groups deleted
    before delete-time cleanup existed, or edits made outside the UI)."""
    data = hass.data[DOMAIN][GLOBAL_DATA_KEY]
    product_store = data["products"]
    dish_store = data["dishes"]
    group_store = data["groups"]
    tab_store = data["tabs"]

    group_ids = {g.id for g in group_store.groups}
    product_ids = {p.id for p in product_store.products}
    category_ids_by_store = {
        subentry_id: {c.id for c in list_data["categories"].categories}
        for subentry_id, list_data in hass.data[DOMAIN].items()
        if isinstance(list_data, dict) and "categories" in list_data
    }

    changed = False
    for product in product_store.products:
        kept = [g for g in product.group_ids if g in group_ids]
        if len(kept) != len(product.group_ids):
            product.group_ids = kept
            changed = True
        valid_categories = category_ids_by_store.get(product.store_subentry_id, set())
        if product.category_id and product.category_id not in valid_categories:
            product.category_id = None
            changed = True
    if changed:
        await product_store.async_save()

    changed = False
    for dish in dish_store.dishes:
        kept = [i for i in dish.ingredients if i in product_ids]
        if len(kept) != len(dish.ingredients):
            dish.ingredients = kept
            changed = True
    if changed:
        await dish_store.async_save()

    changed = False
    for tab in tab_store.tabs:
        kept = [g for g in tab.group_ids if g in group_ids]
        if len(kept) != len(tab.group_ids):
            tab.group_ids = kept
            changed = True
    if changed:
        await tab_store.async_save()


async def _async_cleanup_orphaned_stores(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove storage files for shopping-list subentries that no longer exist."""
    current_ids = {
        subentry_id
        for subentry_id, subentry in entry.subentries.items()
        if subentry.subentry_type == SUBENTRY_TYPE_SHOPPING_LIST
    }
    storage_dir = hass.config.path(".storage")
    try:
        filenames = await hass.async_add_executor_job(os.listdir, storage_dir)
    except OSError:
        return

    for filename in filenames:
        for prefix in (f"{DOMAIN}.categories_", f"{DOMAIN}.todo_"):
            if filename.startswith(prefix) and filename[len(prefix) :] not in current_ids:
                await Store(hass, STORAGE_VERSION, filename).async_remove()
