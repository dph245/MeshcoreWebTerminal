"""Contact settings against simulated Companion TCP frames."""
import asyncio

import pytest
from fastapi import HTTPException
from meshcore import EventType, MeshCore

from server.app import Bridge, CompanionTCPConnection, ContactAutoAdd, ContactFavorite, Store


KEY = "ab" * 32


class SimulatedTransport:
    def __init__(self, connection, responses):
        self.connection = connection
        self.responses = iter(responses)
        self.commands = []

    def write(self, data):
        command = data[3:]
        self.commands.append(command)
        response = next(self.responses)
        wire = b">" + len(response).to_bytes(2, "little") + response
        self.connection.handle_rx(wire[:2])
        self.connection.handle_rx(wire[2:])


async def run_companion(responses, operation):
    connection = CompanionTCPConnection("unused", 0)
    bridge = Bridge(Store(":memory:"), "unused", 0)
    bridge.connection = connection
    bridge.radio = MeshCore(connection, default_timeout=.2)
    for event_type in EventType:
        bridge.radio.subscribe(event_type, bridge.on_event)
    transport = SimulatedTransport(connection, responses)
    connection.transport = transport
    bridge.radio.connection_manager._is_connected = bridge.ready = True
    await bridge.radio.dispatcher.start()
    try:
        await operation(bridge, transport.commands)
    finally:
        await bridge.radio.dispatcher.stop()
        bridge.store.db.close()


@pytest.mark.parametrize("favorite", [True, False])
def test_favorite_writes_only_the_flag_on_the_fresh_contact(favorite):
    key = bytes.fromhex(KEY)
    old_flags = 0xA4 | int(not favorite)
    new_flags = 0xA4 | int(favorite)
    # Two 2-byte hops, including zero bytes, and a name with a cut UTF-8 suffix.
    fields = (b"\x42" + b"\x00\x12\x34\x00".ljust(64, b"\0")
              + b"Relay".ljust(31, b"x") + b"\xc3" + bytes.fromhex("0102030432130000fedaffff"))
    lastmod = (42).to_bytes(4, "little")
    before = key + bytes([2, old_flags]) + fields
    after = key + bytes([2, new_flags]) + fields

    async def operation(bridge, commands):
        bridge.contacts[KEY] = {"flags": 0, "adv_name": "Stale"}
        state = await bridge.save_contact_favorite(ContactFavorite(target=KEY.upper(), favorite=favorite))
        assert commands == [b"\x1e" + key, b"\x09" + after, b"\x1e" + key]
        assert state["contacts"][KEY]["flags"] == new_flags
        assert bridge.store.get_meta("contacts", {})[KEY]["out_path"] == "00123400"

    asyncio.run(run_companion([b"\x03" + before + lastmod, b"\0", b"\x03" + after + lastmod], operation))


def test_favorite_does_not_add_a_contact_missing_on_the_companion():
    async def operation(bridge, commands):
        bridge.contacts[KEY] = {"flags": 0}
        with pytest.raises(RuntimeError, match="ERR_CODE_NOT_FOUND"):
            await bridge.save_contact_favorite(ContactFavorite(target=KEY, favorite=True))
        assert commands == [b"\x1e" + bytes.fromhex(KEY)]

    asyncio.run(run_companion([b"\x01\x02"], operation))


def self_info(mode):
    return b"\x05\x01" + bytes(42) + bytes([1, 2, 0x39, mode]) + bytes(10) + b"Node"


@pytest.mark.parametrize(("hops", "hop_byte"), [(None, 0), (0, 1), (63, 64)])
def test_auto_add_writes_and_rereads_firmware_values(hops, hop_byte):
    async def operation(bridge, commands):
        state = await bridge.save_contact_auto_add(ContactAutoAdd(
            all_types=False, chat=True, room=True, repeater=False, replace_oldest=True, max_hops=hops))
        assert [command for command in commands if command[0] != 1] == [
            b"\x3b", bytes([58, 0xBB, hop_byte]), b"\x26\x81", b"\x3b",
        ]
        assert state["contact_auto_add"] == {
            "all_types": False, "chat": True, "repeater": False, "room": True,
            "sensor": True, "replace_oldest": True, "hop_limit_supported": True, "max_hops": hops,
        }
        assert bridge.contact_mode() == 0x81
        assert state["info"]["multi_acks"] == 1

    asyncio.run(run_companion([
        self_info(0x80), b"\x19\xb4\x03", b"\0", b"\0",
        self_info(0x81), bytes([25, 0xBB, hop_byte]),
    ], operation))


def test_auto_add_old_firmware_omits_hops_and_can_save_types():
    async def operation(bridge, commands):
        with pytest.raises(HTTPException, match="unterstützt kein Hop-Limit"):
            await bridge.save_contact_auto_add(ContactAutoAdd(max_hops=0))
        assert [command[0] for command in commands] == [1, 59]
        state = await bridge.save_contact_auto_add(ContactAutoAdd(chat=True))
        assert b"\x3a\x02" in commands
        assert state["contact_auto_add"]["chat"] is True
        assert state["contact_auto_add"]["hop_limit_supported"] is False

    asyncio.run(run_companion([
        self_info(1), b"\x19\0", self_info(1), b"\x19\0", b"\0", self_info(1), b"\x19\x02",
    ], operation))


def test_auto_add_readback_mismatch_is_not_confirmed():
    async def operation(bridge, commands):
        with pytest.raises(HTTPException, match="nicht bestätigt"):
            await bridge.save_contact_auto_add(ContactAutoAdd(repeater=True))
        assert b"\x3a\x04" in commands
        assert bridge.snapshot()["contact_auto_add"]["repeater"] is False

    asyncio.run(run_companion([
        self_info(1), b"\x19\0\0", b"\0", self_info(1), b"\x19\0\0",
    ], operation))
