"""Synthetic Discord payloads used by the offline delivery replay."""

import discord

GUILD = 1100000000000000000
BOT, MOD, TARGET, SOURCE, EVIDENCE, MODLOG, AUDIT, BOT_ROLE, TIER = range(GUILD + 1, GUILD + 10)
INTERACTION = GUILD + 10
EV, IV, FEATURES, STONE, VSCODE = range(GUILD + 20, GUILD + 25)


def user(uid):
    return {
        "id": str(uid),
        "username": f"user-{uid % 1000}",
        "avatar": None,
        "discriminator": "0",
        "bot": uid == BOT,
    }


def member(uid, roles=()):
    return {"user": user(uid), "roles": list(map(str, roles)), "flags": 0}


def role(uid, position, permissions):
    return {
        "id": str(uid),
        "name": f"role-{position}",
        "position": position,
        "permissions": str(permissions.value),
        "managed": False,
        "mentionable": False,
        "hoist": False,
        "color": 0,
    }


def guild_payload():
    channels = []
    private = [
        {
            "id": str(GUILD),
            "type": 0,
            "deny": str(discord.Permissions(view_channel=True).value),
            "allow": "0",
        }
    ]
    for uid in (SOURCE, EVIDENCE, MODLOG, AUDIT):
        channels.append(
            {
                "id": str(uid),
                "type": 0,
                "name": f"channel-{uid % 1000}",
                "position": 0,
                "permission_overwrites": private if uid == EVIDENCE else [],
            }
        )
    return {
        "id": str(GUILD),
        "owner_id": str(MOD),
        "name": "Offline guild",
        "roles": [
            role(GUILD, 0, discord.Permissions.text()),
            role(TIER, 1, discord.Permissions.none()),
            role(BOT_ROLE, 10, discord.Permissions.all()),
            *(
                role(uid, position, discord.Permissions.none())
                for position, uid in enumerate((EV, IV, FEATURES, STONE, VSCODE), 2)
            ),
        ],
        "channels": channels,
        "members": [member(BOT, [BOT_ROLE]), member(MOD), member(TARGET)],
    }


def message(uid, channel, author, content=""):
    return {
        "id": str(uid),
        "channel_id": str(channel),
        "guild_id": str(GUILD),
        "type": 0,
        "content": content,
        "author": user(author),
        "attachments": [],
        "embeds": [],
        "mentions": [],
        "mention_roles": [],
        "pinned": False,
        "mention_everyone": False,
        "tts": False,
    }


async def role_sequences(cog, guild, *, first, stop, mark):
    clock = discord.utils.time_snowflake(discord.utils.utcnow())
    for i, (subject, old, new, action, changed) in enumerate(
        (
            (GUILD + 100, [EV], [], "$remove", EV),
            (GUILD + 100, [], [IV], "$add", IV),
            (GUILD + 101, [], [FEATURES], "$add", FEATURES),
            (GUILD + 101, [FEATURES], [FEATURES, STONE], "$add", STONE),
            (GUILD + 101, [FEATURES, STONE], [FEATURES, STONE, VSCODE], "$add", VSCODE),
        )
    ):
        if not first <= i < stop:
            continue
        data = {
            "id": str(clock + i),
            "action_type": discord.AuditLogAction.member_role_update.value,
            "user_id": str(MOD),
            "target_id": str(subject),
            "reason": "Synthetic role update",
            "changes": [{"key": action, "new_value": [{"id": str(changed), "name": "tier"}]}],
        }
        entry = discord.AuditLogEntry(
            data=data,
            guild=guild,
            users={},
            integrations={},
            app_commands={},
            automod_rules={},
            webhooks={},
        )
        await cog.on_audit_observed_entry(entry)
        before, after = (
            discord.Member(data=member(subject, roles), state=guild._state, guild=guild)
            for roles in (old, new)
        )
        mark("role-change-input", subject=subject, action=action, role=changed,
             wall_time=discord.utils.utcnow().timestamp())
        await cog.on_audit_member_update(before, after)


def interaction(state):
    return discord.Interaction(
        state=state,
        data={
            "id": str(INTERACTION),
            "application_id": str(BOT),
            "guild_id": str(GUILD),
            "channel": {"id": str(SOURCE), "type": 0},
            "token": "offline-only",
            "type": 5,
            "version": 1,
            "attachment_size_limit": 1024,
            "locale": "en-US",
            "member": {**member(MOD), "permissions": str(discord.Permissions.all().value)},
        },
    )
