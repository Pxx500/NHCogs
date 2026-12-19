"""Cross-check puzzle answers against independent rules and the real verification flow."""

import asyncio
import copy
import importlib
import io
import json
import random
import sys
import threading
import unittest
from datetime import timedelta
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
            puzzles = importlib.import_module("NHCogs.honeypot.captcha_hell.puzzles")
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

    async def test_only_explicit_moderator_tests_load_the_puzzles(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            mode = importlib.import_module("NHCogs.honeypot.captcha_hell")
            self.assertIn(FLAG, hp.captcha_commands.TEST_USAGE)
            with self.assertRaises(ValueError):
                await rt.owner.prepare_enrollment(rt.member, source="raid", test_mode=mode)
            self.assertEqual((await _question(rt)).status, "question")
            rt.raw["joinwatch_pending_roles"].clear()
            rt.member.roles.clear()
            ctx = moderator_context(guild=rt.member.guild, send=mock.AsyncMock())
            await hp.Honeypot.captcha_test(rt.cog, ctx, rt.member)
            self.assertIn("CAPTCHA test ready", ctx.send.await_args.args[0])
            self.assertNotIn(f"{mode.__name__}.puzzles", sys.modules)
            self.assertNotIn(f"{mode.__name__}.art", sys.modules)
            self.assertEqual(mode.english.cache_info().currsize, 0)

    async def _turbo(self, hp, rounds):
        rt = _runtime(hp)
        self.addAsyncCleanup(rt.owner.close)
        rt.raw["joinwatch_pending_roles"].clear()
        rt.member.roles.clear()
        ctx = moderator_context(guild=rt.member.guild, send=mock.AsyncMock())
        await hp.Honeypot.captcha_test(rt.cog, ctx, rt.member, str(rounds), FLAG)
        return rt, await _question(rt)

    async def test_failed_turbo_test_preserves_independent_role_or_retries_removal(self):
        for retained in (True, False):
            with self.subTest(retained=retained), TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
                rt, current = await self._turbo(hp, 2)
                active = rt.raw["joinwatch_pending_roles"]
                if retained:
                    active["20"].update(manual_role_reasons=[rt.role.id])
                else:
                    rt.cog._missing_role_assignment_permission.return_value = "missing"
                for attempt in range(2):
                    wrong = (active["20"]["challenge"][0]["answer"] + 1) % 6
                    result = await rt.owner.submit(rt.member, current.session_id, 0, wrong)
                    if attempt == 0:
                        current = await _question(rt)
                self.assertTrue(result.test_failed)
                rt.member.remove_roles.assert_not_awaited()
                if retained:
                    self.assertEqual(result.status, "complete_restricted")
                    self.assertIn(rt.role, rt.member.roles)
                else:
                    self.assertEqual(result.status, "release_pending")
                    self.assertEqual(active["20"]["completion_outcome"], "failed")
                    rt.cog._missing_role_assignment_permission.return_value = None
                    retried = await rt.owner.start(rt.member)
                    self.assertTrue(retried.test_failed)
                    self.assertEqual(retried.status, "complete")
                    rt.member.remove_roles.assert_awaited_once()
                self.assertNotIn("20", active)
                self.assertNotIn("20", rt.raw["joinwatch_verified_members"])

    async def test_each_puzzle_gets_twenty_minutes_across_rounds(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt, current = await self._turbo(hp, 2)
            for i in range(4):
                answer = rt.raw["joinwatch_pending_roles"]["20"]["challenge"][0]["answer"]
                current = await rt.owner.submit(
                    rt.member, current.session_id, current.stage, answer,
                    now=rt.now + timedelta(minutes=19 * (i + 1)),
                )
                self.assertEqual(current.status, "question" if i < 3 else "complete")
            rt.member.remove_roles.assert_awaited_once()

    async def test_final_answer_needs_neither_a_queue_slot_nor_cached_images(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt, first = await self._turbo(hp, 1)
            owner, member = rt.owner, rt.member
            active = rt.raw["joinwatch_pending_roles"]
            a, b = active["20"]["challenge"]
            with mock.patch.object(owner.preparation._queue, "full", return_value=True):
                final = await owner.submit(member, first.session_id, 0, a["answer"])
                self.assertEqual(final.stage, 1)
                repeated = await owner.start(member)
                self.assertIs(repeated.question, final.question)
                owner.preparation.forget(owner._key(member, active["20"]))
                result = await owner.submit(member, final.session_id, 1, b["answer"])
            self.assertEqual(result.status, "complete")
            member.remove_roles.assert_awaited_once()

    async def test_current_question_and_wrong_answer_do_not_wait_for_prefetch(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt, first = await self._turbo(hp, 2)
            owner, member = rt.owner, rt.member
            a, b = rt.raw["joinwatch_pending_roles"]["20"]["challenge"]
            captcha = importlib.import_module("NHCogs.honeypot.captcha")
            render = captcha.render_challenge
            gate = threading.Event()
            entered = asyncio.Event()
            loop = asyncio.get_running_loop()

            def blocked(item):
                loop.call_soon_threadsafe(entered.set)
                gate.wait(5)
                return render(item)

            try:
                with mock.patch.object(captcha, "render_challenge", side_effect=blocked):
                    second = await owner.submit(member, first.session_id, 0, a["answer"])
                    await asyncio.wait_for(entered.wait(), 2)
                    repeated = await owner.start(member)
                    self.assertIs(repeated.question, second.question)
                    self.assertTrue((await owner.inspect(member))["ready"])
                    wrong = owner.submit(member, second.session_id, 1, (b["answer"] + 1) % 6)
                    self.assertEqual((await asyncio.wait_for(wrong, 2)).status, "incorrect")
            finally:
                gate.set()
                await owner.preparation.wait()
            self.assertEqual((await _question(rt)).attempts_remaining, 1)

    async def test_failed_prefetch_preserves_current_board_and_accepts_answer(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt, first = await self._turbo(hp, 2)
            owner, member = rt.owner, rt.member
            a, b = rt.raw["joinwatch_pending_roles"]["20"]["challenge"]
            captcha = importlib.import_module("NHCogs.honeypot.captcha")
            with mock.patch.object(captcha, "render_challenge", side_effect=OSError):
                second = await owner.submit(member, first.session_id, 0, a["answer"])
                await owner.preparation.wait()
            self.assertIs((await owner.start(member)).question, second.question)
            result = await owner.submit(member, second.session_id, 1, b["answer"])
            self.assertEqual((result.status, result.test_round, result.stage), ("question", 2, 0))

    async def test_practice_does_not_prefetch_for_undelivered_questions(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)):
            views = importlib.import_module("NHCogs.honeypot.captcha_views")
            mode = importlib.import_module("NHCogs.honeypot.captcha_hell")
            invitation = views.CaptchaPracticeView(object(), 10, 20, test_mode=mode)
            click = interaction()
            click.edit_original_response.side_effect = OSError("delivery failed")
            with self.assertLogs(views.log, level="ERROR"), self.assertRaises(OSError):
                await invitation.children[0].callback(click)
            unsent = click.edit_original_response.await_args.kwargs["view"]
            self.assertIsNone(unsent.upcoming)

    async def test_full_queue_does_not_confirm_a_test_that_never_started(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            rt.raw["joinwatch_pending_roles"].clear()
            rt.member.roles.clear()
            ctx = moderator_context(guild=rt.member.guild, send=mock.AsyncMock(), clean_prefix="?")
            with mock.patch.object(rt.owner.preparation._queue, "full", return_value=True):
                await hp.Honeypot.captcha_test(rt.cog, ctx, rt.member, FLAG)
            self.assertIn("try again", ctx.send.await_args.args[0])
            rt.member.add_roles.assert_not_awaited()
            self.assertIsNone(await rt.owner.inspect(rt.member))
            await hp.Honeypot.captcha_test(rt.cog, ctx, rt.member)
            rt.member.add_roles.assert_awaited_once()
            self.assertNotIn("kind", rt.raw["joinwatch_pending_roles"]["20"]["challenge"][0])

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

    async def test_no_shadowban_and_puzzle_flags_work_in_either_order(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            ctx = moderator_context(guild=rt.member.guild, send=mock.AsyncMock())
            practice = "--no-shadowban"
            for args, count in (((FLAG, practice), 1), (("2", practice, FLAG), 2)):
                await hp.Honeypot.captcha_test(rt.cog, ctx, rt.member, *args)
                invitation = ctx.send.await_args.kwargs["view"]
                click = interaction()
                await invitation.children[0].callback(click)
                board = click.edit_original_response.await_args.kwargs["view"]
                await board.on_timeout()
                self.assertEqual(board.test_count, count)
                self.assertIn("kind", board.question[0])
            rt.member.add_roles.assert_not_awaited()
            rt.member.remove_roles.assert_not_awaited()

    async def test_protected_practice_without_count_is_off_loop_and_non_punitive(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            rt.cog._is_protected_member.return_value = True
            ctx = moderator_context(guild=rt.member.guild, send=mock.AsyncMock())
            before = copy.deepcopy(rt.raw)
            await hp.Honeypot.captcha_test(rt.cog, ctx, rt.member, FLAG)
            view = ctx.send.await_args.kwargs["view"]
            puzzles = importlib.import_module("NHCogs.honeypot.captcha_hell.puzzles")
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
