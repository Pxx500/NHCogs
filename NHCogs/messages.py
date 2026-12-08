"""English copy shipped with the NHCogs extension."""

import json
from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import TypeVar

_Documented = TypeVar("_Documented")


@cache
def _catalog(name: str) -> dict[str, str]:
    path = Path(__file__).parent / "locales" / "en-US" / f"{name}.json"
    with path.open(encoding="utf-8") as source:
        return json.load(source)


def message(key: str, /, **fields: object) -> str:
    """Read an English message and substitute the supplied Discord display values."""
    catalog, entry = key.split(".", 1)
    template = _catalog(catalog)[entry]
    return template.format(**fields) if fields else template


def message_doc(key: str) -> Callable[[_Documented], _Documented]:
    """Supply help before Red or discord.py inspects the callback's docstring."""

    def decorate(callback: _Documented) -> _Documented:
        callback.__doc__ = message(key)
        return callback

    return decorate
