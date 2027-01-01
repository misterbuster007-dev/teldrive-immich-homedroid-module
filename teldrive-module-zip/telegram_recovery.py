"""Temporary Telegram user sign-in for locating encrypted recovery files."""

import asyncio
import base64
from pathlib import Path
import re
import sys
import threading


RECOVERY_NAME = re.compile(r"teldrive-bootstrap-[0-9]{8}(?:-[0-9]{6}(?:-[1-9][0-9]*)?)?\.enc")
MAX_BYTES = 5 * 1024 * 1024
LIFETIME = 600


class RecoveryError(ValueError):
    """A message safe to display in the wizard."""


def _client_library():
    bundle = str(Path(__file__).with_name("telegram-recovery-deps.zip"))
    if bundle not in sys.path:
        sys.path.insert(0, bundle)
    from telethon import TelegramClient, errors, types
    from telethon.crypto import libssl
    from telethon.sessions import MemorySession
    # Android can advertise libssl without exporting the optional AES-IGE symbols.
    # Use Telethon's bundled fallback on those devices.
    native = getattr(libssl, "_libssl", None)
    if native is not None and not all(hasattr(native, symbol) for symbol in
                                     ("AES_ige_encrypt", "AES_set_encrypt_key", "AES_set_decrypt_key")):
        libssl.encrypt_ige = libssl.decrypt_ige = None
    return TelegramClient, MemorySession, errors, types


class TelegramRecovery:
    def __init__(self, app_id, app_hash, phone):
        if (not re.fullmatch(r"[1-9][0-9]{0,9}", app_id)
                or int(app_id) > 2**31 - 1
                or not re.fullmatch(r"[0-9a-fA-F]{32}", app_hash)
                or not re.fullmatch(r"\+[1-9][0-9]{6,14}", phone)):
            raise RecoveryError("Enter a Telegram API ID, API hash, and phone number with country code.")
        self.Client, MemorySession, self.errors, self.types = _client_library()
        self.session = MemorySession()
        self.app_id, self.app_hash, self.phone = int(app_id), app_hash, phone
        self.step = "start"
        self.code_hash = None
        self.documents = {}
        self.authorized = False
        self.lock = threading.Lock()
        self.timer = threading.Timer(LIFETIME, self.close)
        self.timer.daemon = True
        self.timer.start()

    def _client(self):
        return self.Client(self.session, self.app_id, self.app_hash, device_model="Homedroid Recovery",
                           receive_updates=False, timeout=8, connection_retries=1,
                           request_retries=1, flood_sleep_threshold=0)

    async def _chat(self, client, value):
        if value.casefold() == "me":
            return await client.get_input_entity("me")
        if re.fullmatch(r"@[A-Za-z0-9_]{5,32}", value):
            return await client.get_input_entity(value)
        if re.fullmatch(r"-?[1-9][0-9]{0,18}", value):
            async for dialog in client.iter_dialogs(limit=200):
                if dialog.id == int(value):
                    return dialog.input_entity
            raise RecoveryError("That chat was not found. Try the backup bot’s @username.")
        raise RecoveryError("Enter the backup bot’s @username or the Telegram chat ID.")

    async def _perform(self, action, value):
        client = self._client()
        try:
            await client.connect()
            if action == "start":
                result = await client.send_code_request(self.phone)
                self.code_hash = result.phone_code_hash
                self.step = "code"
            elif action == "code":
                if not re.fullmatch(r"[0-9]{4,10}", value):
                    raise RecoveryError("Enter the sign-in code from Telegram.")
                try:
                    await client.sign_in(phone=self.phone, code=value, phone_code_hash=self.code_hash)
                except self.errors.SessionPasswordNeededError:
                    self.step = "password"
                else:
                    self.authorized = True
                    self.step = "chat"
            elif action == "password":
                if not value:
                    raise RecoveryError("Enter the Telegram two-step password.")
                await client.sign_in(password=value)
                self.authorized = True
                self.step = "chat"
            elif action == "list":
                self.documents.clear()
                chat = await self._chat(client, value)
                async for message in client.iter_messages(chat, filter=self.types.InputMessagesFilterDocument,
                                                          limit=120):
                    file = message.file
                    if (file and RECOVERY_NAME.fullmatch(file.name or "")
                            and isinstance(file.size, int) and 52 <= file.size <= MAX_BYTES):
                        self.documents[str(message.id)] = message
                        if len(self.documents) == 20:
                            break
                return {"ok": True, "step": "chat", "files": [
                    {"id": key, "name": item.file.name, "date": item.date.isoformat()}
                    for key, item in self.documents.items()
                ]}
            elif action == "select":
                message = self.documents.get(value)
                if not message:
                    raise RecoveryError("Choose a recovery file from the list.")
                content = bytearray()
                async for chunk in client.iter_download(message.media, file_size=message.file.size):
                    content.extend(chunk)
                    if len(content) > MAX_BYTES:
                        raise RecoveryError("The recovery file is too large.")
                if len(content) != message.file.size or not content.startswith(b"TDB1"):
                    raise RecoveryError("This is not a supported encrypted recovery file.")
                return {"ok": True, "step": "complete", "bootstrapEnc": base64.b64encode(content).decode("ascii")}
            elif action == "logout":
                await client.log_out()
            return {"ok": True, "step": self.step}
        finally:
            await client.disconnect()

    def _close(self):
        self.timer.cancel()
        try:
            if self.authorized:
                asyncio.run(asyncio.wait_for(self._perform("logout", ""), timeout=8))
        except Exception:
            pass
        finally:
            self.step = "closed"
            self.session = self.app_hash = self.phone = self.code_hash = None
            self.documents.clear()
            self.authorized = False

    def close(self):
        with self.lock:
            self._close()

    def handle(self, action, value=""):
        with self.lock:
            if action == "cancel":
                self._close()
                return {"ok": True, "step": "closed"}
            allowed = {"start": ("start",), "code": ("code",), "password": ("password",),
                       "chat": ("list", "select")}
            if action not in allowed.get(self.step, ()):
                raise RecoveryError("This Telegram step expired or is no longer available. Start sign-in again.")
            try:
                result = asyncio.run(asyncio.wait_for(self._perform(action, value), timeout=28))
            except self.errors.FloodWaitError as error:
                raise RecoveryError(f"Telegram asks you to wait {error.seconds} seconds before retrying.") from None
            except self.errors.PhoneCodeExpiredError:
                self._close()
                raise RecoveryError("The sign-in code expired. Start sign-in again.") from None
            except self.errors.PhoneCodeInvalidError:
                raise RecoveryError("Telegram rejected the sign-in code. Check it and try again.") from None
            except self.errors.PasswordHashInvalidError:
                raise RecoveryError("Telegram rejected the two-step password. Try again.") from None
            except (OSError, ValueError, self.errors.RPCError) as error:
                if isinstance(error, RecoveryError):
                    raise
                raise RecoveryError("Telegram could not complete this step. Check the sign-in or backup chat.") from None
            if action == "select":
                self._close()
            return result
