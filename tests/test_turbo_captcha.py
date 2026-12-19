"""Cross-check puzzle answers against independent rules and the real verification flow."""

import asyncio
import copy
import importlib
import io
import json
import random
import threading
import unittest
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from PIL import Image

from tests.harness import _isolated_honeypot_modules, moderator_context
from tests.test_captcha_views import interaction
from tests.test_joinwatch_verification import _question, _runtime

FLAG = "--TURBO-HELL-MODE"


def _solutions(p):  # noqa: PLR0911, PLR0912, PLR0915 - independent solver for each board
    kind = p["kind"]
    if kind == "rats":
        count = [bin(x).count("1") for x in p["pens"]] * 2
        scores = [2 * count[i] + 6 - count[i + 1] - count[i + 3] for i in range(6)]
        return [i for i, v in enumerate(scores) if sum(w > v for w in scores) == p["rank"] - 1]
    if kind == "wiring":
        row = p["start"]
        for turn in range(3):
            if turn:
                row = p["jump"][row]
            for crossings in p["links"]:
                if row in crossings:
                    row += 1
                elif row - 1 in crossings:
                    row -= 1
        return [row]
    if kind == "chickens":
        v = sum(b for b in (1, 2, 4, 8) if sum(bool(a & b) for a in p["parents"]) >= 2)
        return [i for i, a in enumerate(p["options"]) if a == (v ^ 2 if v & 1 else v)]
    if kind == "ink":
        color = p["start"]
        for i, step in enumerate(p["steps"]):
            table = dict(enumerate(p["tables"][i % 2]))
            if step < 0:
                table = {ink: word for word, ink in table.items()}
            color = table[color]
        return [i for i, v in enumerate(p["options"]) if v == color]
    if kind == "belts":
        station, upper = p["start"], True
        for _ in range(8):
            move = p["cells"][station][0 if upper else 1]
            station = (station + move) % 6
            upper = upper != (move < 0)
        return [station]
    if kind == "robots":
        return [
            i
            for i, v in enumerate(p["options"])
            if [sum(bool(v & b) != bool(a & b) for b in (1, 2, 4, 8, 16)) for a in p["parents"]]
            == [2, 3]
        ]
    if kind == "machines":
        scores = {}
        for i, (v, a, red, fans, warning, serial) in enumerate(p["machines"]):
            if warning and serial % 2:
                continue
            scores[i] = v * a * (0.5 if red else 1) + (32 if fans in (1, 3) else 0)
        return [i for i, s in scores.items() if sum(x > s for x in scores.values()) == 1]
    if kind == "frogs":
        result = []
        for mask in product((False, True), repeat=6):
            if sum(mask) != p["honest"]:
                continue
            claims = tuple(
                mask[a] == mask[b] if same else mask[a] != mask[b] for a, b, same in p["clues"]
            )
            if mask == claims:
                order = list(range(6)) * 2
                liars = [i for i in order[p["start"] : p["start"] + 6] if not mask[i]]
                result.append(liars[p["rank"] - 1])
        return result
    if kind == "pasta":
        a, b = p["parents"]
        target = [bool(a & (32 >> i)) != bool(b & (1 << i)) for i in range(6)]
        if p["swap"]:
            target = target[3:] + target[:3]
        return [
            i
            for i, v in enumerate(p["options"])
            if [bool(v & (1 << j)) for j in range(6)] == target
        ]
    if kind == "logistics":
        row, c = p["start"], p["initial"]
        for step, col in enumerate(p["cells"]):
            c = {"+1": c + 1, "+2": c + 2, "+3": c + 3, "+5": c + 5, "x2": c * 2, "x3": c * 3}[
                col[row]
            ]
            if c >= 11:
                c = int(c / 2)
            distance = p["moves"][step]
            row = (row - distance if c % 2 == 0 else row + distance) % 6
        return [row]
    raise AssertionError(kind)


class TurboTests(unittest.IsolatedAsyncioTestCase):
    def test_solutions_and_static_attachments(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)):
            puzzles = importlib.import_module("NHCogs.honeypot.captcha_puzzles")
            captcha = importlib.import_module("NHCogs.honeypot.captcha")
            self.assertEqual(len(puzzles.GENERATORS), 10)
            rng = random.Random(652)
            for name, build in puzzles.GENERATORS.items():
                with self.subTest(kind=name):
                    for _ in range(50):
                        p = json.loads(json.dumps({"kind": name, **build(rng)}))
                        self.assertEqual(_solutions(p), [p["answer"]])
                        self.assertIn(p["answer"], range(6))
                        if "options" in p:
                            self.assertEqual(len(set(p["options"])), 6)
                    q = captcha.render_challenge(p)
                    self.assertNotIn("{", q.prompt)
                    with Image.open(io.BytesIO(q.image_webp)) as im:
                        self.assertEqual(im.format, "WEBP")
                        self.assertEqual(im.n_frames, 1)
                        self.assertEqual(im.width, 1320)

    async def test_flag_retry_prefetch_restart_and_final_release(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            cog, member = rt.cog, rt.member
            active = rt.raw["joinwatch_pending_roles"]
            active.clear()
            member.roles.clear()
            ctx = moderator_context(guild=member.guild, send=mock.AsyncMock(), clean_prefix="?")
            for args in (("2", "hard"), ("2", "--turbo-hell-mode"), (FLAG, FLAG), ("3.4",)):
                with self.assertRaisesRegex(
                    hp.commands.UserFeedbackCheckFailure, "[?]honeypot captcha test"
                ):
                    await hp.Honeypot.captcha_test(cog, ctx, member, *args)
            member.add_roles.assert_not_awaited()
            await hp.Honeypot.captcha_test(cog, ctx, member, "2", FLAG)
            self.assertIn("TURBO", ctx.send.await_args.args[0])
            first = await _question(rt)
            original = active["20"]["challenge"][0]
            failed = await rt.owner.submit(
                member, first.session_id, 0, (original["answer"] + 1) % 6
            )
            self.assertEqual(failed.status, "incorrect")
            current = await _question(rt)
            previous = original["kind"]
            for n in range(4):
                self.assertEqual((current.test_round, current.stage), (n // 2 + 1, n % 2))
                entry = active["20"]
                window = entry["challenge"]
                self.assertEqual(len(window), min(4 - n, 2))
                self.assertNotEqual(window[0]["kind"], previous)
                previous = window[0]["kind"]
                if n == 1:
                    await rt.owner.close()
                    rt.owner = cog._joinwatch_verification = rt.module.JoinwatchVerification(cog)
                    self.addAsyncCleanup(rt.owner.close)
                    resumed = await _question(rt)
                    self.assertEqual(resumed.question, current.question)
                    self.assertEqual(resumed.stage, 1)
                    current = resumed
                await rt.owner.preparation.wait()
                ready = rt.owner.preparation.get(rt.owner._key(member, entry))
                self.assertEqual(len(ready), len(window))
                self.assertEqual(current.question, ready[0])
                prior = current
                current = await rt.owner.submit(
                    member, prior.session_id, prior.stage, window[0]["answer"]
                )
                if n < 3:
                    self.assertIs(current.question, ready[1])
                    stale = await rt.owner.submit(member, prior.session_id, prior.stage, 0)
                    self.assertEqual(stale.status, "stale")
                    member.remove_roles.assert_not_awaited()
            self.assertEqual(current.status, "complete")
            member.remove_roles.assert_awaited_once()

    async def test_protected_practice_without_count_is_off_loop_and_non_punitive(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            rt.cog._is_protected_member.return_value = True
            ctx = moderator_context(guild=rt.member.guild, send=mock.AsyncMock())
            before = copy.deepcopy(rt.raw)
            await hp.Honeypot.captcha_test(rt.cog, ctx, rt.member, FLAG)
            view = ctx.send.await_args.kwargs["view"]
            puzzles = importlib.import_module("NHCogs.honeypot.captcha_puzzles")
            generate = puzzles.generate
            loop_thread = threading.get_ident()

            def check(*args):
                self.assertNotEqual(threading.get_ident(), loop_thread)
                return generate(*args)

            with mock.patch.object(puzzles, "generate", side_effect=check):
                click = interaction()
                await view.children[0].callback(click)
                first = click.edit_original_response.await_args.kwargs["view"]
                self.assertEqual(len(first.children), 6)
                second_item, _ = await asyncio.wait_for(first.upcoming, 5)
                self.assertNotEqual(first.question[0]["kind"], second_item["kind"])
                await first.children[first.question[0]["answer"]].callback(click)
                second = click.edit_original_response.await_args.kwargs["view"]
                self.assertIsNone(second.upcoming)
                await second.children[second_item["answer"]].callback(click)
                self.assertIn("passed", click.edit_original_response.await_args.kwargs["content"])
            self.assertEqual(rt.raw, before)
            rt.member.add_roles.assert_not_awaited()
