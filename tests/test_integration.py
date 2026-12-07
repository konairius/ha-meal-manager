"""Integration tests against a real Home Assistant core."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.meal_manager.config_flow import default_options
from custom_components.meal_manager.const import DOMAIN, OPT_DEFAULTS, OPT_GENERAL


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Enable loading custom_components."""
    return


class FakeAiTask:
    """Stands in for ai_task.async_generate_data: scripted answers first, then good ones."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.scripted: list[dict | Exception] = []
        self._dish = 0

    async def __call__(self, hass, **kwargs):
        self.calls.append(kwargs)
        if self.scripted:
            answer = self.scripted.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return SimpleNamespace(data=answer)
        if "shopping" in kwargs["task_name"]:
            lines = [
                line[2:]
                for line in kwargs["instructions"].splitlines()
                if line.startswith("- ") and "|" not in line
            ]
            products = {line.split(" ", 2)[2].capitalize(): line.split(" ", 2)[0] for line in lines}
            return SimpleNamespace(
                data={"items": "\n".join(f"{name} | {amount} Stück" for name, amount in products.items())}
            )
        self._dish += 1
        return SimpleNamespace(
            data={
                "title": f"Gericht {self._dish}",
                "minutes": 30,
                "kcal": 600,
                "health": 3,
                "ingredients": f"0.5 | pcs | Zwiebel\n100 | g | Zutat {self._dish}",
                "steps": "Kochen.",
            }
        )


@pytest.fixture(autouse=True)
def model():
    fake = FakeAiTask()
    with patch("custom_components.meal_manager.adapters.generate_data", fake):
        yield fake


async def setup(hass: HomeAssistant, **overrides) -> MockConfigEntry:
    options = default_options()
    options.update(overrides)
    entry = MockConfigEntry(domain=DOMAIN, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_config_flow_single_instance(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    again = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert again["type"] is FlowResultType.ABORT


async def test_full_cycle(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.kcal", "2200")
    entry = await setup(
        hass,
        **{OPT_DEFAULTS: {"calories": {"entity_id": "sensor.kcal", "value": 2000}, "portions": {"value": 3}}},
    )
    response = await hass.services.async_call(
        DOMAIN, "generate_plan", {"days": 2}, blocking=True, return_response=True
    )
    assert response["meals"] == 6
    await hass.services.async_call(DOMAIN, "accept_plan", {}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.meal_manager_plan_status").state == "active"

    plan = entry.runtime_data.planner.state.active
    assert {m.portions for m in plan.meals} == {3}
    assert sum(m.kcal_target for m in plan.meals if m.day == plan.start) == pytest.approx(2200, abs=2)

    today_dinner = hass.states.get("sensor.meal_manager_today_dinner")
    assert today_dinner.state == next(
        m.recipe.title for m in plan.meals if m.slot == "dinner" and m.day == plan.start
    )

    first = plan.meals[0]
    await hass.services.async_call(DOMAIN, "decline_meal", {"meal_id": first.id}, blocking=True)
    title = plan.meals[1].recipe.title
    await hass.services.async_call(DOMAIN, "ban_meal", {"meal_id": plan.meals[1].id}, blocking=True)
    assert title not in {m.recipe.title for m in plan.meals}

    events = []
    hass.bus.async_listen("meal_manager_draft_ready", events.append)
    for meal in list(plan.meals):
        await hass.services.async_call(DOMAIN, "mark_cooked", {"meal_id": meal.id}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.meal_manager_plan_status").state == "completed"
    assert events, "a new plan is offered when everything is cooked"
    assert hass.states.get("sensor.meal_manager_plan_status").attributes["draft_pending"] is True


async def test_mark_cooked_by_slot_and_errors(hass: HomeAssistant) -> None:
    await setup(hass)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "accept_plan", {}, blocking=True)
    await hass.services.async_call(DOMAIN, "generate_plan", {"days": 1}, blocking=True)
    await hass.services.async_call(DOMAIN, "accept_plan", {}, blocking=True)
    await hass.services.async_call(DOMAIN, "mark_cooked", {"slot": "lunch"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.meal_manager_plan_status").attributes["cooked"] == 1


async def test_shopping_list_to_todo(hass: HomeAssistant, model: FakeAiTask) -> None:
    """The model writes the list; sending it again replaces what was added before."""
    todo: dict[str, dict] = {
        "Klopapier": {"summary": "Klopapier", "uid": "Klopapier", "status": "needs_action"}
    }

    async def add_item(call):
        todo[call.data["item"]] = {
            "summary": call.data["item"],
            "uid": call.data["item"],
            "status": "needs_action",
        }

    async def remove_item(call):
        for uid in call.data["item"]:
            todo.pop(uid)

    async def get_items(call):
        return {"todo.shopping": {"items": [i for i in todo.values() if i["status"] in call.data["status"]]}}

    hass.services.async_register("todo", "add_item", add_item)
    hass.services.async_register("todo", "remove_item", remove_item)
    hass.services.async_register("todo", "get_items", get_items, supports_response=SupportsResponse.ONLY)
    await setup(hass, **{OPT_GENERAL: {**default_options()[OPT_GENERAL], "shopping_list": "todo.shopping"}})
    await hass.services.async_call(DOMAIN, "generate_plan", {"days": 3}, blocking=True)
    await hass.services.async_call(DOMAIN, "accept_plan", {}, blocking=True)
    response = await hass.services.async_call(
        DOMAIN, "add_to_shopping_list", {}, blocking=True, return_response=True
    )
    assert response["entity_id"] == "todo.shopping"
    assert response["items"] and set(response["items"]) | {"Klopapier"} == set(todo)
    assert any(i.startswith("Zwiebel: ") for i in response["items"])
    prompt = model.calls[-1]["instructions"]
    assert "Write it in German" in prompt and "Salz" in prompt  # language and pantry
    assert "Do not round to package sizes" in prompt  # pack sizes are off by default

    again = await hass.services.async_call(
        DOMAIN, "add_to_shopping_list", {}, blocking=True, return_response=True
    )
    assert again["items"] == response["items"]
    assert len(todo) == len(response["items"]) + 1  # nothing duplicated, own item kept


async def test_calendar_events(hass: HomeAssistant) -> None:
    await setup(hass)
    await hass.services.async_call(DOMAIN, "generate_plan", {"days": 1}, blocking=True)
    await hass.services.async_call(DOMAIN, "accept_plan", {}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("calendar.meal_manager_meal_plan") is not None


async def test_websocket_subscription(hass: HomeAssistant, hass_ws_client) -> None:
    await setup(hass)
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "meal_manager/subscribe"})
    assert (await client.receive_json())["success"]
    view = (await client.receive_json())["event"]
    assert view["loaded"] and view["active"] is None and len(view["preview"]) == 7

    await hass.services.async_call(DOMAIN, "generate_plan", {"days": 1}, blocking=True)
    while True:
        view = (await client.receive_json())["event"]
        if view["draft"]:
            break
    assert view["draft"]["total"] == 3
    assert view["draft"]["meals"][0]["slot"] == "breakfast"


async def test_rejected_answers_are_asked_again_with_the_reason(
    hass: HomeAssistant, model: FakeAiTask
) -> None:
    model.scripted = [
        {"title": "Zitronenlachs", "minutes": 30, "ingredients": "5 | unit | Zitrone"},
        {"title": "Zitronenlachs", "minutes": 30, "ingredients": "150 | g | Lachs\n0.5 | pcs | Zitrone"},
    ]
    entry = await setup(hass)
    await hass.services.async_call(DOMAIN, "generate_plan", {"days": 1}, blocking=True)
    draft = entry.runtime_data.planner.state.draft
    assert draft.meals[0].recipe.title == "Zitronenlachs"
    assert (
        "rejected: ingredients not written as 'quantity | g/ml/pcs | name': 5 | unit | Zitrone"
        in (model.calls[1]["instructions"])
    )
    assert "Write the title, ingredient names and steps in German" in model.calls[0]["instructions"]
    assert model.calls[0]["entity_id"] is None  # the preferred AI Task entity


async def test_no_usable_answer_fails_generation(hass: HomeAssistant, model: FakeAiTask) -> None:
    from homeassistant.exceptions import HomeAssistantError  # noqa: PLC0415

    model.scripted = [HomeAssistantError("model offline")]
    await setup(hass)
    events = []
    hass.bus.async_listen("meal_manager_generation_failed", events.append)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "generate_plan", {"days": 1}, blocking=True)
    await hass.async_block_till_done()
    assert events


async def test_options_flow_override(hass: HomeAssistant) -> None:
    entry = await setup(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "add_override"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"setting": "calories", "weekday": "sat", "slot": "dinner"}
    )
    assert result["errors"] == {"slot": "day_scoped"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"setting": "portions", "weekday": "sat", "slot": "dinner"}
    )
    assert result["step_id"] == "override_value"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "value_required"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"value": 4, "entity_id": "zone.home"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["overrides"] == [
        {"setting": "portions", "weekday": 5, "slot": "dinner", "value": 4, "entity_id": "zone.home"}
    ]


async def test_options_flow_defaults(hass: HomeAssistant) -> None:
    entry = await setup(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "defaults"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "portions": {"value": 2},
            "effort": {"value": "1"},
            "health": {},
            "calories": {"entity_id": "sensor.kcal", "value": 1800},
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["defaults"]["calories"] == {"value": 1800, "entity_id": "sensor.kcal"}
    assert "health" not in entry.options["defaults"]


async def test_options_flow_one_meal_per_day(hass: HomeAssistant) -> None:
    entry = await setup(hass)

    async def submit(data):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "slots"}
        )
        assert result["type"] is FlowResultType.FORM
        return await hass.config_entries.options.async_configure(result["flow_id"], data)

    def meal(enabled: bool, time: str, priority: int) -> dict:
        return {"enabled": enabled, "time": time, "share": 25, "priority": priority}

    off = {
        "meals_per_day": {},
        "breakfast": meal(False, "07:30:00", 3),
        "lunch": meal(False, "12:30:00", 2),
        "dinner": meal(False, "18:30:00", 1),
        "snack": meal(False, "15:30:00", 4),
    }
    result = await submit(off)
    assert result["errors"] == {"base": "no_meal_enabled"}

    result = await submit({**off, "dinner": meal(True, "19:00:00", 1)})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    response = await hass.services.async_call(
        DOMAIN, "generate_plan", {"days": 3}, blocking=True, return_response=True
    )
    assert response["meals"] == 3
    draft = entry.runtime_data.planner.state.draft
    assert {m.slot for m in draft.meals} == {"dinner"}

    # Meals per day on the same page, here from an entity with a fallback.
    hass.states.async_set("input_number.meals", "2")
    result = await submit(
        {
            **off,
            "meals_per_day": {"entity_id": "input_number.meals", "value": 1},
            "lunch": meal(True, "12:30:00", 2),
            "dinner": meal(True, "18:30:00", 1),
            "breakfast": meal(True, "07:30:00", 3),
        }
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["defaults"]["meals_per_day"] == {"value": 1, "entity_id": "input_number.meals"}
    response = await hass.services.async_call(
        DOMAIN, "generate_plan", {"days": 1}, blocking=True, return_response=True
    )
    assert response["meals"] == 2


async def test_shopping_list_with_pack_sizes(hass: HomeAssistant, model: FakeAiTask) -> None:
    await setup(hass, **{OPT_GENERAL: {**default_options()[OPT_GENERAL], "pack_sizes": True}})
    await hass.services.async_call(DOMAIN, "generate_plan", {"days": 1}, blocking=True)
    await hass.services.async_call(DOMAIN, "accept_plan", {}, blocking=True)
    await hass.services.async_call(DOMAIN, "add_to_shopping_list", {}, blocking=True, return_response=True)
    assert "package size, and round up" in model.calls[-1]["instructions"]
