"""Shopping list written by the local model from the ingredients of the uncooked meals.

The model merges what is the same product, leaves out what the household always has and writes
in the household's language. By default it lists the total amounts in g, ml or pieces
("Kokosmilch: 480 ml"); with pack sizes on it rounds up to products as they are sold
("Kokosmilch: 2 Dosen à 400 ml"). Its answer is checked strictly; a broken answer is rejected
with a reason.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import re
from typing import Any

from .llm import LANGUAGES, Rejected, split_lines
from .models import Ingredient, nice_quantity

DEFAULT_PANTRY = "Wasser, Salz, Pfeffer, Speiseöl, Essig, Mehl, Zucker, getrocknete Gewürze"

_EXAMPLES = {
    "de": "'Kokosmilch | 2 Dosen à 400 ml', 'Petersilie | 1 Bund', 'Kartoffeln | 1,5 kg',"
    " 'Eier | 1 Packung (10 Stück)'",
    "en": "'Coconut milk | 2 cans of 400 ml', 'Parsley | 1 bunch', 'Potatoes | 1.5 kg', 'Eggs | 1 box of 10'",
}
_TOTAL_EXAMPLES = {
    "de": "'Kokosmilch | 480 ml', 'Zwiebeln | 3 Stück', 'Kartoffeln | 1200 g'",
    "en": "'Coconut milk | 480 ml', 'Onions | 3 pcs', 'Potatoes | 1200 g'",
}
_PIECES = {"de": "Stück", "en": "pcs"}
_DIGIT = re.compile(r"\d")


def _total_amount(language: str) -> re.Pattern[str]:
    """A plain total: a number and g, ml or the word for pieces, e.g. '480 ml' or '2,5 Stück'."""
    pieces = re.escape(_PIECES.get(language, _PIECES["en"]))
    return re.compile(rf"\d+(?:[.,]\d+)? (?:g|ml|{pieces})")


@dataclass(frozen=True, slots=True)
class ShoppingItem:
    name: str
    amount: str

    def display(self) -> str:
        """E.g. 'Kokosmilch: 2 Dosen à 400 ml'; name first so the list reads by product."""
        return f"{self.name}: {self.amount}"


def build_shopping_instructions(
    ingredients: Iterable[Ingredient], pantry: str, language: str, pack_sizes: bool = False
) -> str:
    """Instructions to turn the summed recipe ingredients into a shopping list."""
    needed = "\n".join(
        f"- {nice_quantity(i.quantity):g} {i.unit} {i.name}" if i.quantity else f"- {i.name}"
        for i in ingredients
    )
    lines = [
        "Write a shopping list for a supermarket in Central Europe for the ingredients below"
        " (total amounts of all meals).",
        f"Write it in {LANGUAGES.get(language, 'English')}.",
        "Merge ingredients that are the same product, e.g. different spellings or kinds of onions.",
    ]
    if pack_sizes:
        examples = _EXAMPLES.get(language, _EXAMPLES["en"])
        lines.append(
            "Give every product as it is sold, with the package size, and round up so there is enough:"
            f" whole pieces, packs, cans, jars, bottles or bunches, e.g. {examples}."
        )
    else:
        pieces = _PIECES.get(language, _PIECES["en"])
        lines.append(
            "Give every product with the total amount needed, as a number and g, ml or"
            f" '{pieces}' for pieces. Add up merged amounts. Do not round to package sizes."
            f" E.g. {_TOTAL_EXAMPLES.get(language, _TOTAL_EXAMPLES['en'])}."
        )
    if pantry.strip():
        lines.append(f"Leave out what the household always has at home: {pantry.strip()}.")
    lines += [
        "Answer with:",
        "- items: one product per line, formatted 'product | amount'. Nothing else: no headings,"
        " no sections, no comments. Answers in any other format are rejected.",
        "Ingredients:",
        needed,
    ]
    return "\n".join(lines)


def parse_shopping_list(
    data: Any, ingredients: list[Ingredient], language: str = "en", pack_sizes: bool = False
) -> list[ShoppingItem]:
    """The model's shopping list, or raise Rejected with the reason."""
    total = None if pack_sizes else _total_amount(language)
    if not isinstance(data, dict):
        raise Rejected("the answer is not a shopping list")
    items: list[ShoppingItem] = []
    malformed: list[str] = []
    for line in split_lines(data.get("items")):
        parts = [p.strip() for p in line.split("|")]
        amount = " ".join(parts[1].split()) if len(parts) == 2 else ""
        valid = total.fullmatch(amount) if total else _DIGIT.search(amount)
        if len(parts) != 2 or not parts[0] or not valid:
            malformed.append(line)
        else:
            items.append(ShoppingItem(" ".join(parts[0].split()), amount))
    if malformed:
        pieces = _PIECES.get(language, _PIECES["en"])
        expected = "with a number" if total is None else f"with an amount in g, ml or {pieces}"
        raise Rejected(f"lines not written as 'product | amount' {expected}: {'; '.join(malformed)}")
    if ingredients and not items:
        raise Rejected("the list is empty")
    if len(items) > len(ingredients):
        raise Rejected("the list has more products than there are ingredients")
    names = [i.name.casefold() for i in items]
    if duplicates := sorted({n for n in names if names.count(n) > 1}):
        raise Rejected(f"products listed more than once (merge them): {', '.join(duplicates)}")
    return items
