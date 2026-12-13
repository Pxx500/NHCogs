from types import SimpleNamespace
from unittest import mock

from tests.harness import _Bot


class FakeSanctions:
    class Unconfirmed(Exception):
        pass

    class Rejected(Exception):
        pass

    def __init__(self):
        self.case_number = 1
        self.enabled = mock.Mock(return_value=True)
        self.completed_case = mock.AsyncMock(side_effect=self._completed_case)
        self.operation_state = mock.AsyncMock(side_effect=self._operation_state)
        self.execute = mock.AsyncMock(side_effect=self._execute)
        self._completed = {}

    async def _completed_case(self, guild_id, request_id, target_id):
        return self._completed.get((guild_id, request_id, target_id))

    async def _operation_state(self, guild_id, request_id, target_id):
        return "done" if (guild_id, request_id, target_id) in self._completed else None

    async def _execute(self, *, guild, target, actor, action, request_id, reason=None, days=0, **kwargs):
        key = (guild.id, request_id, target.id)
        if key in self._completed:
            return self._completed[key]
        if action == "kick":
            await target.kick(reason=reason)
        elif action == "ban":
            delete_seconds = days * 86400
            if hasattr(target, "ban"):
                await target.ban(reason=reason, delete_message_seconds=delete_seconds)
            else:
                await guild.ban(target, reason=reason, delete_message_seconds=delete_seconds)
        self._completed[key] = self.case_number
        return self.case_number


class SanctionBot(_Bot):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.test_sanctions = FakeSanctions()

    def get_cog(self, name):
        if name == "NHModeration":
            return SimpleNamespace(sanctions=self.test_sanctions)
        return super().get_cog(name)


def unknown_member(discord):
    error = discord.NotFound("Unknown Member")
    error.code = 10007
    return error
