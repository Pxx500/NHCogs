"""Server-owned message trigger configuration and matching."""

import re
import unicodedata
from dataclasses import asdict, dataclass, replace
from functools import cached_property

from NHCogs.messages import message as msg

MAX_SECONDS = 86400
COOLDOWN_ERROR = msg("trigger.rules.invalid_cooldowns")
MAX_RESPONSE = 2000
ID_DIGITS = 20
NAME = re.compile(r"[a-z0-9_-]+")


def normalize(text):
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def word_character(char):
    return char == "_" or char.isdecimal() or unicodedata.category(char)[0] in ("L", "M")


@dataclass(frozen=True)
class Rule:
    name: str = ""
    phrase: str = ""
    response: str = ""
    channels: tuple[int, ...] = ()
    enabled: bool = True
    id: int = 0
    revision: int = 0

    @cached_property
    def needle(self):
        return normalize(self.phrase)

    def matches(self, text):
        start = text.find(self.needle)
        while start >= 0:
            end = start + len(self.needle)
            if (start == 0 or not word_character(text[start - 1])) and (
                end == len(text) or not word_character(text[end])
            ):
                return True
            start = text.find(self.needle, start + 1)
        return False


class Catalog:
    def __init__(
        self, rules=(), *, next_id=1, whitelist=(), blacklist=(), any_reply=0, same_trigger=0
    ):
        self.rules = {rule.id: rule for rule in rules}
        self.next_id = next_id
        self.whitelist = set(whitelist)
        self.blacklist = set(blacklist)
        self.set_cooldowns(any_reply, same_trigger)

    def set_cooldowns(self, any_reply, same_trigger):
        if any(
            type(value) is not int or not 0 <= value <= MAX_SECONDS
            for value in (any_reply, same_trigger)
        ):
            raise ValueError(COOLDOWN_ERROR)
        self.any_reply = any_reply
        self.same_trigger = same_trigger

    def data(self):
        return {
            "rules": [asdict(rule) for rule in self.rules.values()],
            "next_id": self.next_id,
            "whitelist": sorted(self.whitelist),
            "blacklist": sorted(self.blacklist),
            "any_reply": self.any_reply,
            "same_trigger": self.same_trigger,
        }

    @classmethod
    def from_data(cls, data):
        return cls(
            **{
                **data,
                "rules": [
                    Rule(**{**item, "channels": tuple(item["channels"])})
                    for item in data.get("rules", [])
                ],
            }
        )

    def copy(self):
        return Catalog(
            self.rules.values(),
            next_id=self.next_id,
            whitelist=self.whitelist,
            blacklist=self.blacklist,
            any_reply=self.any_reply,
            same_trigger=self.same_trigger,
        )

    def resolve(self, reference):
        if reference.startswith("id:"):
            key = reference[3:]
            return (
                self.rules.get(int(key))
                if key.isascii() and key.isdecimal() and len(key) <= ID_DIGITS
                else None
            )
        return next((r for r in self.rules.values() if r.name == reference), None)

    def check_current(self, rule):
        if rule.id and self.rules.get(rule.id) != rule:
            raise ValueError(msg("trigger.rules.stale_rule"))

    def save(self, draft):
        current = self.rules.get(draft.id)
        if draft.id and (current is None or current.revision != draft.revision):
            raise ValueError(msg("trigger.rules.stale_rule"))
        if not NAME.fullmatch(draft.name):
            raise ValueError(msg("trigger.rules.invalid_name"))
        if not draft.needle or not draft.response.strip() or len(draft.response) > MAX_RESPONSE:
            raise ValueError(msg("trigger.rules.invalid_content"))
        channels = tuple(sorted(set(draft.channels)))
        for other in self.rules.values():
            if other.id == draft.id:
                continue
            if other.name == draft.name:
                raise ValueError(msg("trigger.rules.duplicate_name"))
            if other.channels == channels and other.needle == draft.needle:
                raise ValueError(msg("trigger.rules.duplicate_phrase"))
        saved = replace(
            draft, channels=channels, id=draft.id or self.next_id, revision=draft.revision + 1
        )
        self.rules[saved.id] = saved
        if not draft.id:
            self.next_id += 1
        return saved

    def delete(self, rule):
        self.check_current(rule)
        del self.rules[rule.id]

    def change_filter(self, mode, channel, *, add):
        selected, opposite = (
            (self.whitelist, self.blacklist)
            if mode == "whitelist"
            else (self.blacklist, self.whitelist)
        )
        if add and opposite:
            raise ValueError(msg("trigger.rules.conflicting_filter"))
        if add:
            selected.add(channel)
        elif channel in selected:
            selected.remove(channel)
        else:
            raise ValueError(msg("trigger.rules.missing_channel", mode=mode))

    def forget_channel(self, channel):
        self.blacklist.discard(channel)
        # A deleted whitelist entry keeps the server restricted until a moderator removes it
        disabled = []
        for rule in list(self.rules.values()):
            if channel not in rule.channels:
                continue
            channels = tuple(item for item in rule.channels if item != channel)
            # An empty whitelist means server-wide. Keep the last ID until an explicit scope edit
            if not channels and not rule.enabled:
                continue
            self.rules[rule.id] = replace(
                rule,
                channels=channels or rule.channels,
                revision=rule.revision + 1,
                enabled=rule.enabled and bool(channels),
            )
            if rule.enabled and not channels:
                disabled.append(rule)
        return disabled

    def winner(self, channel, content):
        if channel in self.blacklist or (self.whitelist and channel not in self.whitelist):
            return None
        text = normalize(content)
        matches = (
            r
            for r in self.rules.values()
            if r.enabled and (not r.channels or channel in r.channels) and r.matches(text)
        )
        return max(matches, key=lambda r: (bool(r.channels), len(r.needle), -r.id), default=None)
