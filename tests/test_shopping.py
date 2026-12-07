"""Shopping list written by the model: prompt and strict checking of the answer."""

from __future__ import annotations

import pytest

from custom_components.meal_manager.core.llm import Rejected
from custom_components.meal_manager.core.models import Ingredient
from custom_components.meal_manager.core.shopping import (
    ShoppingItem,
    build_shopping_instructions,
    parse_shopping_list,
)

NEEDED = [Ingredient("Kokosmilch", 480, "ml"), Ingredient("Zwiebel", 2.5, "pcs"), Ingredient("Salz", 3, "g")]


def test_prompt_has_amounts_language_and_pantry() -> None:
    text = build_shopping_instructions(NEEDED, "Salz, Pfeffer", "de")
    assert "- 480 ml Kokosmilch" in text and "- 2.5 pcs Zwiebel" in text
    assert "Write it in German." in text
    assert "always has at home: Salz, Pfeffer." in text


def test_prompt_asks_for_totals_by_default() -> None:
    text = build_shopping_instructions(NEEDED, "", "de")
    assert "Do not round to package sizes" in text and "'Stück' for pieces" in text
    assert "'Kokosmilch | 480 ml'" in text
    assert "package size, and round up" not in text and "Dosen" not in text


def test_prompt_asks_for_pack_sizes_when_on() -> None:
    text = build_shopping_instructions(NEEDED, "", "de", pack_sizes=True)
    assert "package size, and round up" in text and "'Kokosmilch | 2 Dosen à 400 ml'" in text
    assert "Do not round to package sizes" not in text


def test_parses_totals() -> None:
    answer = {"items": "- Kokosmilch | 480 ml\nZwiebeln | 2,5 Stück\nReis | 300 g"}
    items = parse_shopping_list(answer, NEEDED, "de")
    assert items == [
        ShoppingItem("Kokosmilch", "480 ml"),
        ShoppingItem("Zwiebeln", "2,5 Stück"),
        ShoppingItem("Reis", "300 g"),
    ]
    assert parse_shopping_list({"items": "Onions | 3 pcs"}, NEEDED, "en") == [ShoppingItem("Onions", "3 pcs")]


@pytest.mark.parametrize("amount", ["2 Dosen à 400 ml", "1 Bund", "3 pcs", "etwa 300 g", "1,5 kg"])
def test_rejects_pack_sizes_when_off(amount: str) -> None:
    with pytest.raises(Rejected, match="amount in g, ml or Stück"):
        parse_shopping_list({"items": f"Kokosmilch | {amount}"}, NEEDED, "de")


def test_parses_products() -> None:
    items = parse_shopping_list(
        {"items": "- Kokosmilch | 2 Dosen à 400 ml\n2. Zwiebeln | 3 Stück"}, NEEDED, "de", pack_sizes=True
    )
    assert items == [ShoppingItem("Kokosmilch", "2 Dosen à 400 ml"), ShoppingItem("Zwiebeln", "3 Stück")]
    assert items[0].display() == "Kokosmilch: 2 Dosen à 400 ml"


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ({"items": "Gemüse:\nKokosmilch | 2 Dosen"}, "not written as 'product | amount'.*Gemüse:"),
        ({"items": "Zwiebeln | etwas"}, "with a number: Zwiebeln | etwas"),
        ({"items": ""}, "the list is empty"),
        ({"items": "Zwiebeln | 2 Stück\nzwiebeln | 1 Stück"}, "more than once.*zwiebeln"),
        ({"items": "A | 1\nB | 1\nC | 1\nD | 1"}, "more products than there are ingredients"),
        ("Kokosmilch", "not a shopping list"),
    ],
)
def test_rejects_broken_answers_with_a_reason(answer, reason: str) -> None:
    with pytest.raises(Rejected, match=reason):
        parse_shopping_list(answer, NEEDED, "de", pack_sizes=True)
