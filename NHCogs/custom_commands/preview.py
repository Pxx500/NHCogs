"""Link spans in normalized, single-line custom-command previews."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

# Prefer the author's link over a bare address at the same position.
_LINK_START = re.compile(
    r"\[(?P<label>(?:\\.|\[(?:\\.|[^\[\]\\])*\]|[^\]\\\[])+)\]\((?P<wrapped><)?(?=https?://)"
    r"|<(?=https?://)|https?://", re.IGNORECASE,
)
_URL_END = re.compile(r"[\s<>]")


@dataclass(frozen=True)
class PreviewLink:
    start: int
    end: int
    label: str
    target: str
    authored: bool


def destination_end(text, start, end):
    depth = 0
    for index in range(start, end):
        if text[index] == "(":
            depth += 1
        elif text[index] == ")":
            if depth == 0:
                return index
            depth -= 1
    return end


def preview_links(text: str) -> Iterator[PreviewLink]:
    pos = 0
    while match := _LINK_START.search(text, pos):
        authored = match["label"] is not None
        wrapped = match["wrapped"] or match[0] == "<"
        start = match.end() if authored or wrapped else match.start()
        stop = _URL_END.search(text, start)
        end = stop.start() if stop else len(text)
        pos = match.end()
        if wrapped:
            closing = ">)" if authored else ">"
            if not text.startswith(closing, end):
                continue
            pos = end + len(closing)
        else:
            if authored or match.start() > 0:
                end = destination_end(text, start, end)
            if authored:
                if text[end:end + 1] != ")":
                    continue
                pos = end + 1
            else:
                if match.start() > 0 or end < len(text):
                    end = start + len(text[start:end].rstrip(".,!;:"))
                pos = end
        target = text[start:end]
        try:
            url = urlsplit(target)
            if not url.hostname:
                continue
        except ValueError:
            continue
        filename = unquote(url.path.rstrip("/").rsplit("/", 1)[-1])
        label = match["label"] if authored else " ".join(filename.split()) or url.hostname
        yield PreviewLink(match.start(), pos, label, target, authored)
