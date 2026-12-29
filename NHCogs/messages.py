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


@cache
def message_variants(prefix: str) -> tuple[str, ...]:
    """Collect alternative replies under one catalog key."""
    catalog, entry = prefix.split(".", 1)
    return tuple(value for key, value in _catalog(catalog).items() if key.startswith(entry + "."))


def with_problem_counts(text: str, problems: dict[str, int]) -> str:
    """Append a count for each problem that occurred. A clean result stays free of zeroes."""
    return " · ".join([text, *(message(key, count=count) for key, count in problems.items() if count)])


def users_message(key: str, succeeded: int, total: int) -> str:
    """Name the result for the selected users and show counts only when some of them failed."""
    if 0 < succeeded < total:
        return message(f"{key}.partial", succeeded=succeeded, failed=total - succeeded)
    variant = "one" if total == 1 else "many"
    return message(f"{key}.{variant}" if succeeded else f"{key}.none_{variant}")


def count_message(key: str, count: int) -> str:
    """Pick the wording for zero, one or several items."""
    return message(f"{key}.{'none' if not count else 'one' if count == 1 else 'many'}", count=count)


def message_doc(key: str) -> Callable[[_Documented], _Documented]:
    """Supply help before Red or discord.py inspects the callback's docstring."""

    def decorate(callback: _Documented) -> _Documented:
        callback.__doc__ = message(key)
        return callback

    return decorate
