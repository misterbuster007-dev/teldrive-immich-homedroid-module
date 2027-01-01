"""Forward encrypted storage messages without handling their payloads."""

from contextlib import closing
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request

import telegram_common


class ReplicationError(RuntimeError):
    """A safe diagnostic that never includes a bot token or API URL."""


class ForwardOutcomeUnknown(ReplicationError):
    """Some messages may have been posted. Reconcile before retrying."""


class ForwardCooldown(ReplicationError):
    def __init__(self, seconds, *, reported):
        self.seconds = seconds
        detail = "Telegram retry_after" if reported else "forwarding cooldown"
        super().__init__(f"{detail}: wait {seconds} seconds.")


def forward_with_receipt(database, source, destination, message_ids, *, request=None,
                         source_is_backup=False, provision=None):
    """Persist the mapping before indexing and prevent blind retries after a crash."""
    ids = list(message_ids)
    batch = json.dumps([source, destination, ids], separators=(",", ":"))
    with closing(sqlite3.connect(database, timeout=10)) as receipts, receipts:
        receipts.execute("""
            CREATE TABLE IF NOT EXISTS forwards (
                batch TEXT PRIMARY KEY, destination_ids TEXT
            )
        """)
        receipts.execute("CREATE TABLE IF NOT EXISTS forward_cooldown (id INTEGER PRIMARY KEY, until REAL)")
        cooldown = receipts.execute("SELECT until FROM forward_cooldown WHERE id=1").fetchone()
        if cooldown and cooldown[0] > time.time():
            raise ForwardCooldown(int(cooldown[0] - time.time()) + 1, reported=False)
        # Claim before making the outbound request. A NULL receipt is deliberately
        # retained if Telegram's outcome is unknown or the process is interrupted.
        inserted = receipts.execute(
            "INSERT OR IGNORE INTO forwards(batch) VALUES (?)", (batch,),
        ).rowcount
        if not inserted:
            row = receipts.execute(
                "SELECT destination_ids FROM forwards WHERE batch = ?", (batch,),
            ).fetchone()
            destination_ids = row[0] if row else None
            if destination_ids is None:
                raise ForwardOutcomeUnknown("Reconcile the previous forward before retrying.")
            return dict(zip(ids, json.loads(destination_ids)))

    try:
        mapping = forward_parts(source, destination, ids, request=request,
                                source_is_backup=source_is_backup, provision=provision)
    except ForwardOutcomeUnknown:
        raise
    except ReplicationError as error:
        with closing(sqlite3.connect(database, timeout=10)) as receipts, receipts:
            receipts.execute("DELETE FROM forwards WHERE batch = ?", (batch,))
            if isinstance(error, ForwardCooldown):
                receipts.execute("""
                    INSERT INTO forward_cooldown VALUES (1, ?)
                    ON CONFLICT(id) DO UPDATE SET until=max(until, excluded.until)
                """, (time.time() + error.seconds,))
        raise

    try:
        with closing(sqlite3.connect(database, timeout=10)) as receipts, receipts:
            receipts.execute(
                "UPDATE forwards SET destination_ids = ? WHERE batch = ?",
                (json.dumps(list(mapping.values())), batch),
            )
    except sqlite3.Error:
        raise ForwardOutcomeUnknown("Telegram forwarded the batch, but its receipt could not be saved.") from None
    return mapping


def _call(request, method, token, params, *, posts_messages=False):
    try:
        response = request(method, token, params, timeout=30)
    except urllib.error.HTTPError as error:
        if error.code == 429:
            try:
                delay = json.load(error).get("parameters", {}).get("retry_after")
            except (OSError, ValueError, AttributeError):
                delay = None
            finally:
                error.close()
            reported = type(delay) is int and delay > 0
            raise ForwardCooldown(delay if reported else 300, reported=reported) from None
        if error.code >= 500 and posts_messages:
            raise ForwardOutcomeUnknown("Telegram did not confirm the forward.") from None
        raise ReplicationError(f"Telegram rejected {method} (HTTP {error.code}).") from None
    except (OSError, ValueError):
        error_type = ForwardOutcomeUnknown if posts_messages else ReplicationError
        raise error_type(f"Telegram did not confirm {method}.") from None
    if not isinstance(response, dict) or response.get("ok") is not True:
        error_type = ForwardOutcomeUnknown if posts_messages else ReplicationError
        raise error_type(f"Telegram did not confirm {method}.")
    return response.get("result")


def _check_channel(request, token, bot_id, channel_id, *, destination):
    member = _call(request, "getChatMember", token, {
        "chat_id": channel_id, "user_id": bot_id,
    })
    if not isinstance(member, dict) or member.get("status") != "administrator":
        raise ReplicationError("The bot needs the administrator role on both storage channels.")
    optional = {
        name for name, enabled in member.items()
        if name.startswith("can_") and enabled is True
    } - {"can_manage_chat", "can_be_edited"}
    expected = {"can_post_messages"} if destination else set()
    if optional != expected:
        role = "destination" if destination else "source"
        raise ReplicationError(f"The bot has incorrect permissions on the {role} channel.")


def verify_bot_channel(token, bot_id, channel_id, *, backup):
    """Verify the exact forwarding permissions for a registered channel."""
    if type(channel_id) is not int or channel_id <= 0:
        raise ReplicationError("Teldrive returned an invalid Telegram channel.")
    _check_channel(telegram_common._request, token, bot_id,
                   -(10**12 + channel_id), destination=backup)

def provision_bot_channel(state, endpoint, api_key, channel_id, bot, *, backup):
    """Request a least-privilege grant from the patched loopback server."""
    if not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost):[0-9]{1,5}", endpoint):
        raise ReplicationError("Automatic grants require the local Teldrive server.")
    try:
        with open(os.path.join(state, "forward-provision-secret"), encoding="ascii") as handle:
            secret = handle.read().strip()
    except OSError:
        raise ReplicationError("Automatic bot grants are unavailable on this server.") from None
    if not re.fullmatch(r"[a-f0-9]{64}", secret):
        raise ReplicationError("Automatic bot grants are unavailable on this server.")
    payload = json.dumps({
        "channelId": channel_id, "botId": bot["id"], "botUsername": bot["username"],
        "role": "backup" if backup else "primary",
    }).encode()
    request = urllib.request.Request(
        endpoint + "/v1/homedroid/replication/grant", data=payload,
        headers={"Content-Type": "application/json", "X-API-Key": api_key,
                 "X-Homedroid-Replication": secret}, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            if reply.status != 204:
                raise ReplicationError("Teldrive did not confirm the permission grant.")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise ReplicationError("Automatic bot grants are unavailable for this channel.") from None
        if error.code == 409:
            raise ReplicationError("The channel owner session could not grant permissions.") from None
        raise ReplicationError(f"Teldrive rejected the permission grant (HTTP {error.code}).") from None
    except OSError:
        raise ReplicationError("Could not reach Teldrive to grant bot permissions.") from None


def forward_parts(source, destination, message_ids, *, request=None,
                  source_is_backup=False, provision=None):
    """Return original-to-forwarded IDs for one Telegram batch.

    The caller must persist the result before publishing any destination index
    and verify readable bytes before treating the copy as a replica.
    """
    if (type(source) is not int or type(destination) is not int or source == destination
            or any(not str(channel).startswith("-100") for channel in (source, destination))):
        raise ReplicationError("Choose two distinct Telegram storage channels.")
    ids = list(message_ids)
    if (not 1 <= len(ids) <= 100 or any(type(mid) is not int or mid <= 0 for mid in ids)
            or ids != sorted(set(ids))):
        raise ReplicationError("Provide 1 to 100 unique message IDs in increasing order.")
    token, _ = telegram_common.load_creds()
    if not token:
        raise ReplicationError("Configure the Homedroid bot before enabling replication.")
    request = request or telegram_common._request
    bot = _call(request, "getMe", token, {})
    if not isinstance(bot, dict) or type(bot.get("id")) is not int or bot.get("is_bot") is not True:
        raise ReplicationError("Could not verify the configured Homedroid bot.")
    for channel, backup in ((source, source_is_backup), (destination, True)):
        try:
            _check_channel(request, token, bot["id"], channel, destination=backup)
        except ReplicationError:
            if provision is None:
                raise
            provision(channel, bot, backup)
            _check_channel(request, token, bot["id"], channel, destination=backup)
    result = _call(request, "forwardMessages", token, {
        "from_chat_id": source, "chat_id": destination,
        "message_ids": json.dumps(ids), "disable_notification": True,
    }, posts_messages=True)
    if not isinstance(result, list) or len(result) != len(ids):
        raise ForwardOutcomeUnknown("Telegram may have skipped some storage messages.")
    forwarded = [part.get("message_id") if isinstance(part, dict) else None for part in result]
    if (any(type(mid) is not int or mid <= 0 for mid in forwarded)
            or forwarded != sorted(set(forwarded))):
        raise ForwardOutcomeUnknown("Telegram returned an invalid destination message mapping.")
    return dict(zip(ids, forwarded))
