"""CAPTCHA questions and bounded, off-loop image preparation."""

from __future__ import annotations

import asyncio
import io
import random
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import timedelta

from PIL import Image, ImageDraw, ImageFont

from NHCogs.messages import message as discord_text

from . import captcha_hell

QUESTION_TIMEOUT = timedelta(minutes=20)
TEST_MODES = {captcha_hell.FLAG: captcha_hell}

SHAPES = ("triangles", "circles", "squares")


@dataclass(frozen=True, slots=True)
class CaptchaQuestion:
    prompt: str
    image_webp: bytes = field(repr=False)


def generate_challenge() -> dict:
    """Generate compact descriptors with exactly one matching tile."""
    rng = random.SystemRandom()
    target = rng.choice(SHAPES)
    count = rng.randint(1, 5)
    answer = rng.randrange(6)
    tiles = []
    for index in range(6):
        target_count = (
            count
            if index == answer
            else rng.choice([number for number in range(6) if number != count])
        )
        figures = [target] * target_count
        figures.extend(
            rng.choice([shape for shape in SHAPES if shape != target])
            for _ in range(rng.randint(3, 6))
        )
        rng.shuffle(figures)
        tiles.append(figures)
    return {"target": target, "count": count, "answer": answer, "tiles": tiles}


def mode_for(descriptor):
    if "tiles" in descriptor:
        return None
    return next((mode for mode in TEST_MODES.values() if mode.matches(descriptor)), None)


async def test_challenges(mode, *, previous=None, count=2):
    if mode is None:
        return [generate_challenge() for _ in range(count)]
    return await asyncio.to_thread(mode.generate, previous, count)


def question_index(entry):
    """Custom tests keep a rolling pair. Shape checks store a fixed pair per round."""
    return 0 if entry.get("test") and mode_for(entry["challenge"][0]) else entry["stage"]


async def advance_test(current, *, last):
    """Promote the prepared question, retaining at most one future question."""
    upcoming = current[1]
    if last:
        return [upcoming]
    following = await test_challenges(mode_for(upcoming), previous=upcoming, count=1)
    return [upcoming, *following]


def render_challenge(descriptor: dict) -> CaptchaQuestion:
    if mode := mode_for(descriptor):
        return CaptchaQuestion(*mode.render(descriptor))
    image = Image.new("RGB", (900, 620), "#f4f6fa")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=30)
    for index, figures in enumerate(descriptor["tiles"]):
        left = 12 + (index % 3) * 298
        top = 12 + (index // 3) * 304
        draw.rounded_rectangle(
            (left, top, left + 280, top + 288), 12, fill="white", outline="#596579", width=3
        )
        draw.text((left + 15, top + 8), str(index + 1), fill="#172235", font=font)
        for position, shape in enumerate(figures):
            x = left + 23 + (position % 4) * 64
            y = top + 65 + (position // 4) * 67
            if shape == "triangles":
                draw.polygon(
                    ((x + 22, y), (x, y + 42), (x + 44, y + 42)),
                    fill="#334c81",
                    outline="#172235",
                    width=2,
                )
            elif shape == "circles":
                draw.ellipse((x, y, x + 44, y + 44), fill="#334c81", outline="#172235", width=2)
            else:
                draw.rectangle((x, y, x + 42, y + 42), fill="#334c81", outline="#172235", width=2)
    output = io.BytesIO()
    image.save(output, format="WEBP", lossless=True)
    target = descriptor["target"]
    prompt = discord_text(
        "honeypot_captcha.challenge.which_tile_contains_exactly",
        count=descriptor["count"], target=target.removesuffix("s") if descriptor["count"] == 1 else target,
    )
    return CaptchaQuestion(prompt, output.getvalue())


def _render_batch(descriptors, first):
    if first is None:
        return tuple(render_challenge(item) for item in descriptors)
    return (first, *(render_challenge(item) for item in descriptors[1:]))


class CaptchaPreparation:
    """A fixed worker pool with bounded queued work and ready-image cache."""

    def __init__(self, *, workers: int = 2, capacity: int = 32, cache_size: int = 128):
        self._queue = asyncio.PriorityQueue(maxsize=capacity)
        self._worker_count = workers
        self._workers: list[asyncio.Task] = []
        self._pending: dict[tuple, asyncio.Event] = {}
        self._ready: OrderedDict[tuple, tuple[CaptchaQuestion, ...]] = OrderedDict()
        self._errors: set[tuple] = set()
        self._discarded: set[tuple] = set()
        self._cache_size = cache_size
        self._sequence = 0
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def request(self, key: tuple, descriptors: list[dict], *, priority: int = 1, first: CaptchaQuestion | None = None) -> bool:
        if self._closed:
            return False
        if first is not None:
            # The displayed board stays available even if prefetch cannot run.
            self._remember(key, (first,))
            if len(descriptors) == 1:
                return True
        elif key in self._ready:
            return True
        if key in self._pending:
            return True
        if self._queue.full():
            return False
        if not self._workers:
            self._workers = [asyncio.create_task(self._work()) for _ in range(self._worker_count)]
        self._sequence += 1
        self._errors.discard(key)
        self._pending[key] = asyncio.Event()
        self._queue.put_nowait((priority, self._sequence, key, descriptors, first))
        return True

    def _remember(self, key: tuple, questions: tuple[CaptchaQuestion, ...]) -> None:
        self._ready[key] = questions
        self._ready.move_to_end(key)
        while len(self._ready) > self._cache_size:
            self._ready.popitem(last=False)

    def get(self, key: tuple) -> tuple[CaptchaQuestion, ...] | None:
        value = self._ready.get(key)
        if value is not None:
            self._ready.move_to_end(key)
        return value

    def failed(self, key: tuple) -> bool:
        return key in self._errors

    async def wait(self) -> None:
        """Wait for already queued preparation, used by controlled enrollment."""
        await self._queue.join()

    async def wait_for(self, key: tuple) -> None:
        """Resume a participant as soon as their own images are ready."""
        if pending := self._pending.get(key):
            await pending.wait()

    def forget(self, key: tuple) -> None:
        self._ready.pop(key, None)
        self._errors.discard(key)
        if key in self._pending:
            self._discarded.add(key)

    async def _work(self) -> None:
        while True:
            _, _, key, descriptors, first = await self._queue.get()
            try:
                rendered = await asyncio.to_thread(
                    _render_batch, descriptors, first
                )
                if key in self._discarded:
                    continue
                self._remember(key, rendered)
            except Exception:
                if key not in self._discarded:
                    self._errors.add(key)
            finally:
                self._pending.pop(key).set()
                self._discarded.discard(key)
                self._queue.task_done()

    async def close(self) -> None:
        self._closed = True
        for worker in self._workers:
            worker.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        for pending in self._pending.values():
            pending.set()
        self._pending.clear()
        self._ready.clear()
        self._errors.clear()
        self._discarded.clear()
