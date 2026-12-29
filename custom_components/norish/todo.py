"""Todo platform for Norish shopping lists and pantry.

Creates one TodoListEntity per store (+ one for unsorted items).
Add, rename, check/uncheck and delete are synced back to the Norish API.
The pantry is a separate list that only supports add and delete.
"""
from __future__ import annotations

import logging
import re

from homeassistant.components.todo import (
    TodoItem,
    TodoItemStatus,
    TodoListEntity,
    TodoListEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import NorishCoordinator

_LOGGER = logging.getLogger(__name__)

_UNSORTED_NAME = "Unsorted"


def _slugify(name: str) -> str:
    """Turn a store name into a safe entity-id component."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Norish todo lists — one per store + unsorted items + pantry."""
    coordinator: NorishCoordinator = hass.data[DOMAIN][entry.entry_id]

    # Build the initial set of entities from coordinator data
    entities = _build_entities(coordinator, entry)
    async_add_entities(entities)

    # When coordinator data updates (new stores added), add new entities
    known_store_ids: set[str | None] = {e.store_id for e in entities}

    def _on_coordinator_update() -> None:
        """Add new store entities discovered after initial setup."""
        new_entities = [
            e
            for e in _build_entities(coordinator, entry)
            if e.store_id not in known_store_ids
        ]
        if new_entities:
            for e in new_entities:
                known_store_ids.add(e.store_id)
            async_add_entities(new_entities)

    entry.async_on_unload(
        coordinator.async_add_listener(_on_coordinator_update)
    )

    pantry_added = False

    def _add_pantry() -> None:
        """Add the pantry once Norish returns one (older versions have none)."""
        nonlocal pantry_added
        if pantry_added or (coordinator.data or {}).get("pantry") is None:
            return
        pantry_added = True
        async_add_entities([NorishPantryList(coordinator, entry)])

    _add_pantry()
    entry.async_on_unload(coordinator.async_add_listener(_add_pantry))


def _build_entities(
    coordinator: NorishCoordinator,
    entry: ConfigEntry,
) -> list[NorishStoreList]:
    """Build one entity per store from current coordinator data."""
    stores: dict[str, str] = coordinator.data.get("stores", {}) if coordinator.data else {}

    entities: list[NorishStoreList] = []

    # Always include the "Unsorted" list (items with storeId = None)
    entities.append(NorishStoreList(coordinator, entry, store_id=None, store_name=_UNSORTED_NAME))

    # One entity per known store
    for store_id, store_name in stores.items():
        entities.append(NorishStoreList(coordinator, entry, store_id=store_id, store_name=store_name))

    return entities


def _grocery_to_todo_item(grocery: dict) -> TodoItem:
    """Convert a Norish grocery dict to a HA TodoItem."""
    item_id: str = grocery.get("id", "")
    name: str = grocery.get("name") or grocery.get("ingredient") or "Unknown"
    is_done: bool = (
        grocery.get("isDone", False)
        or grocery.get("checked", False)
        or grocery.get("completed", False)
    )
    amount = grocery.get("amount")
    unit: str = grocery.get("unit", "")

    if amount and unit:
        summary = f"{amount}{unit} {name}"
    elif amount:
        summary = f"{amount}× {name}"
    else:
        summary = name

    return TodoItem(
        uid=item_id,
        summary=summary,
        status=TodoItemStatus.COMPLETED if is_done else TodoItemStatus.NEEDS_ACTION,
    )


class NorishStoreList(CoordinatorEntity, TodoListEntity):
    """One Norish shopping list per store.

    store_id=None  → "Unsorted" (items with no store assigned)
    store_id=<id>  → items assigned to that store
    """

    def __init__(
        self,
        coordinator: NorishCoordinator,
        entry: ConfigEntry,
        store_id: str | None,
        store_name: str,
    ) -> None:
        """Initialize the store list entity."""
        super().__init__(coordinator)
        self._entry = entry
        self.store_id = store_id
        self._store_name = store_name

        if store_id is None:
            self._attr_name = f"Norish {store_name}"
            self._attr_unique_id = f"{entry.entry_id}_shopping_unsorted"
        else:
            self._attr_name = f"Norish {store_name}"
            self._attr_unique_id = f"{entry.entry_id}_shopping_{_slugify(store_name)}"

        self._attr_supported_features = (
            TodoListEntityFeature.CREATE_TODO_ITEM
            | TodoListEntityFeature.UPDATE_TODO_ITEM
            | TodoListEntityFeature.DELETE_TODO_ITEM
        )

    @property
    def todo_items(self) -> list[TodoItem]:
        """Return items for this store (or unsorted items if store_id is None)."""
        if not self.coordinator.data:
            return []

        groceries: list[dict] = self.coordinator.data.get("groceries", [])

        if self.store_id is None:
            # Unsorted: items with no store assigned
            filtered = [g for g in groceries if not g.get("storeId")]
        else:
            filtered = [g for g in groceries if g.get("storeId") == self.store_id]

        return [_grocery_to_todo_item(g) for g in filtered]

    async def async_create_todo_item(self, item: TodoItem) -> None:
        """Add a new item to this store's list in Norish.

        Norish parses amount and unit from the text, e.g. "2 kg flour".
        """
        if not item.summary:
            return
        _LOGGER.debug("Norish: create '%s' in store %s", item.summary, self.store_id)
        await self.coordinator.async_create_grocery(item.summary, self.store_id)

    async def async_update_todo_item(self, item: TodoItem) -> None:
        """Rename and/or toggle an item — syncs back to Norish immediately."""
        if not item.uid:
            return
        current = next(
            (t for t in self.todo_items if t.uid == item.uid), None
        )

        if item.summary and current is not None and item.summary != current.summary:
            _LOGGER.debug("Norish: rename %s → '%s'", item.uid, item.summary)
            await self.coordinator.async_rename_grocery(item.uid, item.summary)

        if current is None or item.status != current.status:
            is_done = item.status == TodoItemStatus.COMPLETED
            _LOGGER.debug("Norish: toggle %s → isDone=%s", item.uid, is_done)
            await self.coordinator.async_toggle_grocery(item.uid, is_done)

    async def async_delete_todo_items(self, uids: list[str]) -> None:
        """Delete items — syncs back to Norish immediately."""
        _LOGGER.debug("Norish: delete items %s", uids)
        await self.coordinator.async_delete_groceries(list(uids))


class NorishPantryList(CoordinatorEntity, TodoListEntity):
    """The household's Norish pantry: foods without amount or done state."""

    _attr_supported_features = (
        TodoListEntityFeature.CREATE_TODO_ITEM
        | TodoListEntityFeature.DELETE_TODO_ITEM
    )

    def __init__(self, coordinator: NorishCoordinator, entry: ConfigEntry) -> None:
        """Initialize the pantry list entity."""
        super().__init__(coordinator)
        self._attr_name = "Norish Pantry"
        self._attr_unique_id = f"{entry.entry_id}_pantry"

    @property
    def _pantry(self) -> list[dict] | None:
        """Return the raw pantry items, or None if Norish has no pantry."""
        return (self.coordinator.data or {}).get("pantry")

    @property
    def available(self) -> bool:
        """Return False if the server no longer offers a pantry."""
        return super().available and self._pantry is not None

    @property
    def todo_items(self) -> list[TodoItem]:
        """Return the pantry foods, named in Home Assistant's language."""
        # Norish keys the names by base language ("de", not "de-CH")
        language = self.hass.config.language.split("-")[0].lower()
        return [
            TodoItem(
                uid=item["id"],
                summary=(item.get("localeNames") or {}).get(language) or item["name"],
                status=TodoItemStatus.NEEDS_ACTION,
            )
            for item in self._pantry or []
        ]

    async def async_create_todo_item(self, item: TodoItem) -> None:
        """Add a food to the pantry in Norish."""
        if not item.summary:
            return
        _LOGGER.debug("Norish: add '%s' to pantry", item.summary)
        await self.coordinator.async_add_pantry_item(item.summary)

    async def async_delete_todo_items(self, uids: list[str]) -> None:
        """Remove foods from the pantry in Norish."""
        _LOGGER.debug("Norish: remove pantry items %s", uids)
        await self.coordinator.async_remove_pantry_items(list(uids))
