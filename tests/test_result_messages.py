import unittest

from NHCogs.messages import users_message, with_problem_counts


class ResultMessageTests(unittest.TestCase):
    def test_user_counts_appear_only_when_results_are_mixed(self):
        for key, verb, problem in (
            ("nhmoderation_mutes.done.smute", "muted", "Failed"),
            ("nhmoderation_mutes.done.sunmute", "unmuted", "Failed"),
            ("removal.massban_result", "banned", "Failed"),
            ("nhmoderation.cases.group_result", "warned", "Skipped"),
        ):
            for succeeded, total, expected in (
                (1, 1, f"User {verb}"),
                (3, 3, f"Users {verb}"),
                (0, 1, f"User not {verb}"),
                (0, 3, f"Users not {verb}"),
                (2, 3, f"{verb.capitalize()} 2 · {problem} 1"),
            ):
                with self.subTest(key=key, succeeded=succeeded, total=total):
                    self.assertEqual(users_message(key, succeeded, total), expected)

    def test_only_problems_that_occurred_are_listed(self):
        problems = {"cleanup.operations.already_missing": 0, "cleanup.operations.failed": 2}
        self.assertEqual(with_problem_counts("Done", problems), "Done · Failed 2")
        self.assertEqual(with_problem_counts("Done", dict.fromkeys(problems, 0)), "Done")
