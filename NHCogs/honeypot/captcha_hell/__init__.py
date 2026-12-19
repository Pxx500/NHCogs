"""Opt-in puzzles for the moderator CAPTCHA test."""

import io
import json
from functools import cache
from pathlib import Path

FLAG = "--TURBO-HELL-MODE"


@cache
def english():
    return json.loads(Path(__file__).with_name("en-US.json").read_text(encoding="utf-8"))


def matches(descriptor):
    return "kind" in descriptor


def generate(previous, count):
    from . import puzzles  # noqa: PLC0415 - load the generators on the test worker only

    return puzzles.generate(previous["kind"] if previous else None, count)


def render(descriptor):
    from .art import draw_puzzle  # noqa: PLC0415 - load artwork on the rendering worker only

    prompt, image = draw_puzzle(descriptor)
    output = io.BytesIO()
    image.save(output, format="WEBP", lossless=True, method=0)
    return prompt, output.getvalue()


def registered(count):
    return english()["registered"].format(count=count)
