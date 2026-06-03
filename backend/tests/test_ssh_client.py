from __future__ import annotations

import gzip

import pytest

from app.collector.ssh_client import AsyncSSHClient
from app.config import settings


@pytest.mark.asyncio
async def test_read_file_uses_gzip_when_enabled(monkeypatch):
    raw = b'{"ok": true}\n'
    commands: list[str] = []
    client = AsyncSSHClient()

    async def fake_run(cmd: str) -> bytes:
        commands.append(cmd)
        return gzip.compress(raw)

    monkeypatch.setattr(settings, "ssh_compress_file_reads", True)
    monkeypatch.setattr(client, "_run", fake_run)

    assert await client.read_file("/tmp/pnls.json") == raw
    assert commands == ["gzip -c '/tmp/pnls.json'"]


@pytest.mark.asyncio
async def test_read_file_falls_back_to_cat_when_gzip_fails(monkeypatch):
    raw = b'{"ok": true}\n'
    commands: list[str] = []
    client = AsyncSSHClient()

    async def fake_run(cmd: str) -> bytes:
        commands.append(cmd)
        if cmd.startswith("gzip"):
            raise RuntimeError("gzip missing")
        return raw

    monkeypatch.setattr(settings, "ssh_compress_file_reads", True)
    monkeypatch.setattr(client, "_run", fake_run)

    assert await client.read_file("/tmp/pnls.json") == raw
    assert commands == ["gzip -c '/tmp/pnls.json'", "cat '/tmp/pnls.json'"]


@pytest.mark.asyncio
async def test_read_file_skips_gzip_when_disabled(monkeypatch):
    raw = b'{"ok": true}\n'
    commands: list[str] = []
    client = AsyncSSHClient()

    async def fake_run(cmd: str) -> bytes:
        commands.append(cmd)
        return raw

    monkeypatch.setattr(settings, "ssh_compress_file_reads", False)
    monkeypatch.setattr(client, "_run", fake_run)

    assert await client.read_file("/tmp/pnls.json") == raw
    assert commands == ["cat '/tmp/pnls.json'"]
