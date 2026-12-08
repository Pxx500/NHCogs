from dataclasses import dataclass

from NHCogs.messages import message as catalog_text

DEFAULT_DAYS = 30
DEFAULT_AMOUNT = 10
MAX_AMOUNT = 20
MAX_POSITIONAL_ARGUMENTS = 2


@dataclass(frozen=True)
class BanChartArguments:
    days: int | None
    amount: int
    include_automation: bool


def parse_banchart_arguments(arguments: str) -> BanChartArguments:
    tokens = arguments.split()
    include_automation = False
    positional: list[str] = []
    for token in tokens:
        if token == "--automation":
            if include_automation:
                raise ValueError(catalog_text("nhmoderation.parse_banchart_arguments.option_automation_may_be_used_only_once"))
            include_automation = True
        elif token.startswith("--"):
            raise ValueError(catalog_text("nhmoderation.parse_banchart_arguments.unknown_option", token=token))
        else:
            positional.append(token)
    if len(positional) > MAX_POSITIONAL_ARGUMENTS:
        raise ValueError(catalog_text("nhmoderation.parse_banchart_arguments.expected_at_most_days_and_amount"))
    days = _parse_days(positional[0]) if positional else DEFAULT_DAYS
    amount = _parse_amount(positional[1]) if len(positional) == MAX_POSITIONAL_ARGUMENTS else DEFAULT_AMOUNT
    return BanChartArguments(days, amount, include_automation)


def _parse_days(value: str) -> int | None:
    if value.casefold() == "all":
        return None
    try:
        days = int(value)
    except ValueError as error:
        raise ValueError(catalog_text("nhmoderation.parse_days.days_must_be_a_positive_number_or")) from error
    if days < 1:
        raise ValueError(catalog_text("nhmoderation.parse_days.days_must_be_at_least_1"))
    return days


def _parse_amount(value: str) -> int:
    try:
        amount = int(value)
    except ValueError as error:
        raise ValueError(catalog_text("nhmoderation.parse_amount.amount_must_be_a_number_between_1")) from error
    if not 1 <= amount <= MAX_AMOUNT:
        raise ValueError(catalog_text("nhmoderation.parse_amount.amount_must_be_between_1_and_20"))
    return amount
