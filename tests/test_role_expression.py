import importlib.util
import sys
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).parents[1] / "NHCogs" / "nhmisc" / "role_expression.py"
SPEC = importlib.util.spec_from_file_location("nhmisc_role_expression_test", MODULE_PATH)
role_expression = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = role_expression
SPEC.loader.exec_module(role_expression)


class RoleExpressionTests(unittest.TestCase):
    def test_operator_precedence_is_not_then_and_then_or(self):
        expression = role_expression.parse_role_expression(
            "11 OR 22 AND NOT 33"
        )

        self.assertEqual(
            role_expression.render_role_expression(expression),
            "<@&11> OR <@&22> AND NOT <@&33>",
        )

    def test_expression_complexity_limits(self):
        for limit, expression in (
            ("length", "1" + " " * 1000),
            ("tokens", " OR ".join(["1"] * 33)),
            ("unique roles", " OR ".join(map(str, range(1, 22)))),
            ("nesting", "(" * 17 + "1" + ")" * 17),
        ):
            with self.subTest(limit=limit), self.assertRaises(role_expression.RoleExpressionLimitError):
                role_expression.parse_role_expression(expression)


if __name__ == "__main__":
    unittest.main()
