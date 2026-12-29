"""Flag direct Discord REST calls before they bypass the shared scheduler."""

import ast
import unittest
from collections import Counter
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "NHCogs"

# Calls to these methods start work immediately. Lazy iterators such as
# guild.audit_logs() make requests when consumed and need separate review.
REST_METHODS = {
    "send", "reply", "edit", "delete", "delete_messages", "purge", "pin", "unpin",
    "add_reaction", "remove_reaction", "clear_reaction", "clear_reactions",
    "add_roles", "remove_roles", "ban", "unban", "bulk_ban", "kick", "timeout",
    "move_to", "set_permissions", "create_role", "create_thread", "create_invite",
    "create_text_channel", "create_voice_channel", "create_category", "create_webhook",
    "fetch_message", "fetch_member", "fetch_user", "fetch_channel", "fetch_guild",
    "fetch_roles", "fetch_ban", "fetch_invite", "fetch_webhook", "invites",
    "vanity_invite", "webhooks", "application_info",
}

# Each entry identifies a specific call and its multiplicity. A second send in
# an approved callback still needs review. Keep line numbers out of this list.
REVIEWED = {
    # These callbacks run after admission, including checks immediately before send.
    "command_reply.py:send_private_reply.publish:ctx.send": 1,
    "nhmisc/reminders.py:ReminderQueue._deliver.publish:live.send": 1,
    "consoledump/consoledump.py:ConsoleDump.console_dump.upload:ctx.send": 4,
    "editor_threads.py:_send_record_part.publish:channel.send": 1,
    "editor_threads.py:_edit_record.update:receipt.edit": 1,
    "nhmoderation/audit.py:AuditLog._publish_message.send:live.send": 2,
    "nhmoderation/sanctions.py:Sanctions._live_voice.change:member.move_to": 1,
    "nhmoderation/sanctions.py:Sanctions._live_voice.change:member.edit": 1,
    "nhmoderation/case_publications.py:CasePublications._send_claimed:channel.send": 1,
    "nhmoderation/case_publications.py:CasePublications._edit:message.edit": 1,
    "nhmoderation/profiles.py:deliver_names.publish:dm.send": 1,
    "nhmoderation/reports.py:Reports._publish_new.publish:destination.send": 1,
    "nhmoderation/reports.py:Reports._publish_new.create:summary.create_thread": 1,
    "nhmoderation/reports.py:Reports._send_thread_entry.reopen:thread.edit": 1,
    "nhmoderation/reports.py:Reports._send_thread_entry.publish:thread.send": 1,
    "nhmoderation/reports.py:Reports._send_dm.publish:channel.send": 1,
    "nhmoderation/reports.py:Reports._refresh_summary.edit:channel.get_partial_message.edit": 1,
    "nhmoderation/case_publications.py:DeleteCaseView._finish.edit:self.prompt.edit": 1,
    "nhmoderation/nhmoderation.py:NHModeration._publish_reaction_alert:destination.send": 1,
    "nhmoderation/reactions.py:_send_repost_notice:channel.send": 1,
    "nhmoderation/reaction_review.py:update_alert.update:alert.edit": 1,
    "operational_errors.py:OperationalErrorReporter.send_alert.publish:current.send": 1,
    "operational_support.py:OperationalSupport.send_configured_log_message.publish:live.send": 1,
    "operational_support.py:OperationalSupport.send_log_message.publish:channel.send": 1,
    "trigger/cog.py:MessageTriggers.respond.publish:channel.send": 1,
    # Character webhooks have their own transport.
    "nhmisc/bot_proxy.py:BotProxyPublisher._send_character:webhook.edit": 1,
    "nhmisc/bot_proxy.py:BotProxyPublisher._send_character:webhook.send": 1,
    # Local catalog operations and application methods with Discord-like names.
    "custom_commands/cog.py:DeleteConfirmationView._confirm:self._cog.catalog.delete": 1,
    "custom_commands/cog.py:CustomCommands.cc_cooldown:self.catalog.edit": 1,
    "custom_commands/workflows.py:WorkflowSession._write_draft:self._manager.catalog.edit": 1,
    "trigger/cog.py:DeletePrompt.confirm:catalog.delete": 1,
    "githubtickets/coordinator.py:TicketCoordinator._create_ticket_locked:self._projection.create_thread": 1,
    "githubtickets/coordinator.py:TicketCoordinator._replace_post:self._projection.create_thread": 1,
    "githubtickets/coordinator.py:TicketCoordinator._recover_creation:self._projection.create_thread": 1,
    "githubtickets/dashboard.py:GitHubTicketsDashboard.refresh.publish_dm:dm_message.edit": 1,
    "githubtickets/discord_projection.py:DiscordTicketProjection.send_ticket.publish:channel.send": 1,
    "githubtickets/discord_projection.py:DiscordTicketProjection.edit_ticket.publish:message.edit": 1,
    "githubtickets/githubtickets.py:GitHubTickets._open_profile_dashboard:self._build_dashboard.send": 1,
    "githubtickets/githubtickets.py:GitHubTickets._send_org_invite_request.publish:live_channel.send": 1,
    "githubtickets/githubtickets.py:GitHubTickets._send_onboarding_dm.publish:live_member.send": 1,
}


class DirectCalls(ast.NodeVisitor):
    def __init__(self, path):
        self.path = path
        self.scope = []
        self.calls = []

    def visit_FunctionDef(self, node):
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef

    def visit_Call(self, node):
        method = node.func
        if any(keyword.arg == "delete_after" for keyword in node.keywords):
            self.calls.append((f"{self.path}:use expire_message to track temporary messages", node.lineno))
        if (self.path != "discord_admission.py" and isinstance(method, ast.Attribute)
                and method.attr in {"run", "run_scoped", "run_message"}):
            for arg in node.args:
                if (isinstance(arg, ast.Attribute) and arg.attr in {"delete", "delete_messages"}
                        and ast.unparse(arg.value) not in {"thread", "self._thread"}):
                    self.calls.append((f"{self.path}:use delete_message or delete_batch for {ast.unparse(arg)}", node.lineno))
        if isinstance(method, ast.Attribute) and method.attr in REST_METHODS:
            receiver = method.value
            if isinstance(receiver, ast.Call):
                receiver = receiver.func
            operation = f"{ast.unparse(receiver)}.{method.attr}"
            # Destination.send adds an audit record to SQLite.
            if not (self.path == "nhmoderation/audit.py" and operation == "destination.send"):
                key = f"{self.path}:{'.'.join(self.scope)}:{operation}"
                self.calls.append((key, node.lineno))
        self.generic_visit(node)


class DiscordSchedulingTests(unittest.TestCase):
    def test_discord_requests_use_shared_scheduler(self):
        remaining = Counter(REVIEWED)
        failures = []
        for source in sorted(PACKAGE.rglob("*.py")):
            path = source.relative_to(PACKAGE).as_posix()
            visitor = DirectCalls(path)
            visitor.visit(ast.parse(source.read_bytes(), filename=str(source)))
            for key, line in visitor.calls:
                if remaining[key]:
                    remaining[key] -= 1
                else:
                    failures.append(f"NHCogs/{path}:{line}  {key.split(':', 1)[1]}")
        failures.extend(f"Remove stale exception: {key}" for key in +remaining)
        if failures:
            self.fail(
                "Use send_reply, send_private_reply or for_bot(bot) for Discord requests. "
                "See AGENTS.md for scheduling guidance.\n" + "\n".join(failures)
            )
