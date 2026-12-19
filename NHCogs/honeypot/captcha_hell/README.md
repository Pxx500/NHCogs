# CAPTCHA Hell Mode

For example, `[p]honeypot captcha test @Member 100 --TURBO-HELL-MODE` requires 100 rounds with two puzzles each. Omit the count for a single round. The flag is case-sensitive and applies only to this test, including protected-member practice. Each question randomly selects a different puzzle type from the previous question, even across rounds and retries. The ten types cover rat counts, cable tracing, chicken traits, ink colors, conveyors, robot comparisons, machine rankings, frog logic, pasta patterns and rat logistics. Each has one static image and six numbered choices. The bot prepares one question ahead in the background. Tests without the flag and all automatic checks use the usual shapes.

## Removing the add-on

1. Let active Hell Mode tests finish or end them with `[p]honeypot captcha resolve <member> <reason>` in a private moderator channel. Their saved questions require the puzzle renderer after a restart.
2. In [captcha.py](../captcha.py), remove `from . import captcha_hell` and set `TEST_MODES = {}`. The command's usage and argument validation follow this setting.
3. Delete this directory and [the Hell Mode tests](../../../tests/test_turbo_captcha.py). Remove the flag and this link from the [Honeypot command table](../README.md#captcha-and-historical-waves).
4. Run `python -m unittest tests.test_captcha_commands tests.test_captcha_views tests.test_joinwatch_verification` to check standard tests, protected practice and live verification.

JoinWatch owns role changes, attempts, timers, saved progress and the image queue. Removing the add-on requires no database changes.
