from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TypeAlias

from NHCogs.messages import message as discord_text


class RoleExpressionSyntaxError(ValueError):
    """Raised when a role expression cannot be parsed."""


class RoleExpressionLimitError(RoleExpressionSyntaxError):
    """Raised when a role expression exceeds a complexity limit."""


@dataclass(frozen=True, slots=True)
class Role:
    role_id: int


@dataclass(frozen=True, slots=True)
class Not:
    operand: Expression


@dataclass(frozen=True, slots=True)
class And:
    left: Expression
    right: Expression


@dataclass(frozen=True, slots=True)
class Or:
    left: Expression
    right: Expression


Expression: TypeAlias = Role | Not | And | Or

MAX_EXPRESSION_LENGTH = 1_000
MAX_EXPRESSION_TOKENS = 64
MAX_EXPRESSION_ROLES = 20
MAX_EXPRESSION_NESTING_DEPTH = 16


_TOKEN_RE = re.compile(
    r"\s*(?:"
    r"(?P<mention><@&(?P<mention_id>[0-9]+)>)|"
    r"(?P<number>[0-9]+)|"
    r"(?P<lparen>\()|"
    r"(?P<rparen>\))|"
    r"(?P<word>[A-Za-z]+)|"
    r"(?P<invalid>\S)"
    r")"
)


def _tokenize(text: str) -> list[tuple[str, int | str | None]]:
    tokens: list[tuple[str, int | str | None]] = []
    position = 0
    while position < len(text):
        match = _TOKEN_RE.match(text, position)
        if match is None:
            if text[position:].isspace():
                break
            raise RoleExpressionSyntaxError(discord_text('nhmisc_role_analytics.role_expression.invalid_role_expression'))
        position = match.end()
        kind = match.lastgroup
        if kind == "mention":
            tokens.append(("ROLE", int(match.group("mention_id"))))
        elif kind == "number":
            tokens.append(("ROLE", int(match.group("number"))))
        elif kind == "word":
            operator = match.group("word").upper()
            if operator not in {"NOT", "AND", "OR"}:
                raise RoleExpressionSyntaxError(discord_text('nhmisc_role_analytics.role_expression.unknown_operator'))
            tokens.append((operator, None))
        elif kind == "invalid":
            raise RoleExpressionSyntaxError(discord_text('nhmisc_role_analytics.role_expression.invalid_token'))
        else:
            tokens.append((kind.upper(), None))
    return tokens


class _Parser:
    def __init__(self, tokens: list[tuple[str, int | str | None]]) -> None:
        self._tokens = tokens
        self._position = 0
        self._nesting_depth = 0

    def parse(self) -> Expression:
        if not self._tokens:
            raise RoleExpressionSyntaxError(discord_text('nhmisc_role_analytics.role_expression.expression_is_empty'))
        expression = self._parse_or()
        if self._peek() is not None:
            raise RoleExpressionSyntaxError(discord_text('nhmisc_role_analytics.role_expression.unexpected_trailing_token'))
        return expression

    def _parse_or(self) -> Expression:
        expression = self._parse_and()
        while self._accept("OR"):
            expression = Or(expression, self._parse_and())
        return expression

    def _parse_and(self) -> Expression:
        expression = self._parse_unary()
        while self._accept("AND"):
            expression = And(expression, self._parse_unary())
        return expression

    def _parse_unary(self) -> Expression:
        if self._accept("NOT"):
            return Not(self._parse_unary())
        return self._parse_primary()

    def _parse_primary(self) -> Expression:
        token = self._peek()
        if token is None:
            raise RoleExpressionSyntaxError(discord_text('nhmisc_role_analytics.role_expression.missing_operand'))
        if token[0] == "ROLE":
            self._position += 1
            return Role(int(token[1]))
        if self._accept("LPAREN"):
            self._nesting_depth += 1
            if self._nesting_depth > MAX_EXPRESSION_NESTING_DEPTH:
                raise RoleExpressionLimitError(
                    discord_text(
                        'nhmisc_role_analytics.role_expression.expression_nesting_is_deeper_than_levels',
                        MAX_EXPRESSION_NESTING_DEPTH=MAX_EXPRESSION_NESTING_DEPTH,
                    )
                )
            expression = self._parse_or()
            if not self._accept("RPAREN"):
                raise RoleExpressionSyntaxError(discord_text('nhmisc_role_analytics.role_expression.unmatched_parenthesis'))
            self._nesting_depth -= 1
            return expression
        raise RoleExpressionSyntaxError(discord_text('nhmisc_role_analytics.role_expression.expected_role_or_parenthesized_expression'))

    def _peek(self) -> tuple[str, int | str | None] | None:
        if self._position >= len(self._tokens):
            return None
        return self._tokens[self._position]

    def _accept(self, kind: str) -> bool:
        token = self._peek()
        if token is None or token[0] != kind:
            return False
        self._position += 1
        return True


def parse_role_expression(text: str) -> Expression:
    if len(text) > MAX_EXPRESSION_LENGTH:
        raise RoleExpressionLimitError(
            discord_text(
                'nhmisc_role_analytics.role_expression.expression_is_longer_than_characters',
                MAX_EXPRESSION_LENGTH=MAX_EXPRESSION_LENGTH,
            )
        )
    tokens = _tokenize(text)
    if len(tokens) > MAX_EXPRESSION_TOKENS:
        raise RoleExpressionLimitError(
            discord_text(
                'nhmisc_role_analytics.role_expression.expression_contains_more_than_tokens',
                MAX_EXPRESSION_TOKENS=MAX_EXPRESSION_TOKENS,
            )
        )
    expression = _Parser(tokens).parse()
    if len(role_ids(expression)) > MAX_EXPRESSION_ROLES:
        raise RoleExpressionLimitError(
            discord_text(
                'nhmisc_role_analytics.role_expression.expression_references_more_than_roles',
                MAX_EXPRESSION_ROLES=MAX_EXPRESSION_ROLES,
            )
        )
    return expression


def role_ids(expression: Expression) -> frozenset[int]:
    if isinstance(expression, Role):
        return frozenset((expression.role_id,))
    if isinstance(expression, Not):
        return role_ids(expression.operand)
    return role_ids(expression.left) | role_ids(expression.right)


_ROLE_EXISTS_SQL = (
    "EXISTS (SELECT 1 FROM role_analytics_memberships AS membership "
    "WHERE membership.guild_id = member.guild_id "
    "AND membership.generation = member.generation "
    "AND membership.user_id = member.user_id "
    "AND membership.role_id = ?)"
)


def compile_role_expression(expression: Expression) -> tuple[str, tuple[int, ...]]:
    if isinstance(expression, Role):
        return _ROLE_EXISTS_SQL, (expression.role_id,)
    if isinstance(expression, Not):
        sql, parameters = compile_role_expression(expression.operand)
        return f"(NOT {sql})", parameters

    left_sql, left_parameters = compile_role_expression(expression.left)
    right_sql, right_parameters = compile_role_expression(expression.right)
    operator = "AND" if isinstance(expression, And) else "OR"
    return (
        f"({left_sql} {operator} {right_sql})",
        left_parameters + right_parameters,
    )


def _precedence(expression: Expression) -> int:
    if isinstance(expression, Or):
        return 1
    if isinstance(expression, And):
        return 2
    if isinstance(expression, Not):
        return 3
    return 4


def _render(expression: Expression, parent_precedence: int) -> str:
    precedence = _precedence(expression)
    if isinstance(expression, Role):
        rendered = f"<@&{expression.role_id}>"
    elif isinstance(expression, Not):
        rendered = f"NOT {_render(expression.operand, precedence)}"
    elif isinstance(expression, And):
        rendered = (
            f"{_render(expression.left, precedence)} AND "
            f"{_render(expression.right, precedence)}"
        )
    else:
        rendered = (
            f"{_render(expression.left, precedence)} OR "
            f"{_render(expression.right, precedence)}"
        )
    if precedence < parent_precedence:
        return f"({rendered})"
    return rendered


def render_role_expression(expression: Expression) -> str:
    return _render(expression, 0)
