"""Renew one connector's upstream token using an operator-configured identity client."""
import asyncio
import base64
import json
import math
import os
from pathlib import Path
import re
import signal
import time


class ProviderSignInRequired(Exception):
    pass


class ProviderCredential:
    def __init__(self, command, env_name, output="oauth_json"):
        if (not isinstance(command, list) or not command or
                not all(isinstance(arg, str) and arg for arg in command) or
                not Path(command[0]).is_absolute() or
                not re.fullmatch(r"[A-Z][A-Z0-9_]*_TOKEN", env_name) or
                output not in {"oauth_json", "jwt"}):
            raise ValueError("Invalid workstation credential provider")
        self.command = command
        self.env_name = env_name
        self.output = output
        self.token = None
        self.expires = 0.0
        self.refresh_at = 0.0
        self.retry_at = 0.0
        self.lock = asyncio.Lock()

    async def clear(self):
        async with self.lock:
            self.token = None
            self.expires = self.refresh_at = self.retry_at = 0.0

    async def _acquire(self):
        process = await asyncio.create_subprocess_exec(
            *self.command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=65536, start_new_session=True)
        try:
            async with asyncio.timeout(20):
                try:
                    raw = await process.stdout.readuntil(b"\n")
                except asyncio.IncompleteReadError as error:
                    raw = error.partial
                # One line is the complete credential response.
                if await process.stdout.read(1) or await process.wait():
                    raise ValueError
        finally:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await process.stdout.read()
                await process.wait()
        if self.output == "jwt":
            token = raw.decode().strip()
            # The provider verifies the credential. exp only schedules replacement.
            _, payload, _ = token.split(".")
            data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            ttl = data["exp"] - time.time()
        else:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError
            token, ttl = data["access_token"], data["expires_in"]
        if (not isinstance(token, str) or not token or not token.isascii() or
                not token.isprintable() or any(c.isspace() for c in token) or
                type(ttl) not in (int, float) or not math.isfinite(ttl) or ttl <= 1):
            raise ValueError
        return token, ttl

    async def current(self):
        async with self.lock:
            now = time.monotonic()
            if now >= max(self.refresh_at, self.retry_at):
                try:
                    token, ttl = await self._acquire()
                except (OSError, ValueError, TypeError, KeyError, TimeoutError,
                        asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                    self.retry_at = time.monotonic() + 15
                else:
                    self.token = token
                    self.expires = now + ttl
                    self.refresh_at = self.expires - min(120, ttl / 4)
                    self.retry_at = 0
            if time.monotonic() >= self.expires or not self.token:
                self.token = None
                raise ProviderSignInRequired
            return self.token
