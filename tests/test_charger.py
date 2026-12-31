"""Reading and writing against a simulated charger."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from bleak.backends.device import BLEDevice

from victron_ble_control import (
    Charger,
    PairingError,
    VictronNotPaired,
    VictronSmartError,
)
from victron_ble_control import charger as module
from victron_ble_control import protocol as p
from victron_ble_control import registers as r
from victron_ble_control.client import Session
from victron_ble_control.pairing import HostClient

from .conftest import ADDRESS, FakeClient


@pytest.fixture
def charger(mppt):
    with (
        patch.object(
            Charger, "ble_device", lambda _self: BLEDevice(ADDRESS, "Array1", {})
        ),
        patch.object(module, "async_paired_here", AsyncMock(return_value=False)),
    ):
        yield Charger(ADDRESS)


async def test_read_and_change_the_limit(charger, mppt):
    with pytest.raises(VictronSmartError):
        await charger.set_charge_current_limit(20)  # not read yet
    await charger.read()
    assert (charger.charge_current_limit, charger.max_charge_current) == (70, 70)
    assert charger.data.serial == "HQ2222XXXXX"
    await charger.set_charge_current_limit(15)
    assert charger.charge_current_limit == 15
    assert mppt.writes == [(0xEDF0, (150).to_bytes(2, "little"))]
    await charger.set_charge_current_limit(15)  # already right: nothing written
    assert len(mppt.writes) == 1
    with pytest.raises(VictronSmartError, match="wait"):
        await charger.set_charge_current_limit(16)


@pytest.mark.parametrize("value", [0, -5, 71])
async def test_limits_are_checked(charger, mppt, value):
    await charger.read()
    with pytest.raises(ValueError):
        await charger.set_charge_current_limit(value)
    assert not mppt.writes


async def test_refused_write(charger, mppt):
    await charger.read()
    mppt.refuse.add(0xEDF0)
    with pytest.raises(VictronSmartError, match="refused"):
        await charger.set_charge_current_limit(15)
    assert charger.charge_current_limit == 70


async def test_pushed_old_value_is_not_taken_for_the_reply(charger, mppt):
    handle = FakeClient._handle

    def push_first(self, msg):
        old = mppt.registers[0x0200]
        replies = handle(self, msg)
        if msg[0] == p.OP_SET_VALUE:
            replies.insert(0, p.cbor_encode_seq(p.OP_VALUE, msg[1], 0x0200, old))
        return replies

    await charger.read()
    with patch.object(FakeClient, "_handle", push_first):
        await charger.write(r.BY_VREG[0x0200], 4)
    assert mppt.registers[0x0200] == b"\x04"


async def test_change_made_in_the_app_does_not_hide_a_command(charger, mppt):
    await charger.read()
    mppt.registers[0xEDF0] = (200).to_bytes(2, "little")
    await charger.set_charge_current_limit(70)
    assert mppt.registers[0xEDF0] == (700).to_bytes(2, "little")


async def test_a_link_that_drops_early_still_gets_everything(charger):
    real, sent = Session.send, {}

    async def send(self, payload):
        sent[self] = sent.get(self, 0) + 1
        if sent[self] > 5:
            await asyncio.sleep(0)
            raise VictronSmartError("write failed: disconnected")
        await real(self, payload)
        await asyncio.sleep(0.01)

    with patch.object(Session, "send", send):
        for _ in range(12):
            try:
                await charger.read()
            except VictronSmartError:
                pass
    assert charger.charge_current_limit == 70
    assert charger.data.serial == "HQ2222XXXXX"


async def test_weak_link_is_asked_for_a_little_at_a_time(charger, mppt):
    def largest():
        return max(len(m[2]) for m in mppt.requests if m[0] == p.OP_GET_VALUES)

    await charger.read()
    with patch.object(charger, "_poll", side_effect=VictronSmartError("dropped")):
        await charger.read()
    mppt.requests.clear()
    await charger.read()
    assert largest() == 6
    mppt.requests.clear()
    await charger.read()
    assert largest() > 6


async def test_last_reading_is_held_only_for_a_while(charger):
    await charger.read()
    with patch.object(charger, "_poll", side_effect=VictronSmartError("no")):
        assert (await charger.read()).values
        charger.data.updated -= 601
        with pytest.raises(VictronSmartError):
            await charger.read()


async def test_timeout_while_writing(charger):
    with (
        patch.object(
            FakeClient, "write_gatt_char", AsyncMock(side_effect=TimeoutError)
        ),
        pytest.raises(VictronSmartError),
    ):
        await charger.read()


async def routes(charger, results):
    """Return True per try that went through this host."""
    with (
        patch.object(module, "async_paired_here", AsyncMock(return_value=True)),
        patch.object(module, "host_is_far", return_value=True),
        patch.object(Session, "open", side_effect=results) as opened,
    ):
        try:
            await charger.open_session()
        except VictronSmartError:
            pass
    return [c.kwargs.get("client_class") is HostClient for c in opened.call_args_list]


async def test_routes(charger):
    lost, refused = VictronSmartError("timeout"), VictronNotPaired("no")
    assert await routes(charger, ["session"]) == [False]
    assert await routes(charger, [lost, "session"]) == [False, True]
    assert await routes(charger, ["session"]) == [True]
    assert await routes(charger, [lost, "session"]) == [True, False]
    assert await routes(charger, [refused, lost]) == [False, True]
    assert await routes(charger, ["session"]) == [True]


async def test_connect(charger, mppt):
    with patch.object(module, "async_pair", AsyncMock()) as pair:
        await charger.connect()
        pair.assert_not_called()
        await charger.connect("123456")
        pair.assert_awaited_once_with(ADDRESS, "123456")
        pair.side_effect = PairingError("invalid_pin")
        with pytest.raises(PairingError):
            await charger.connect("123456")


async def test_connect_refused_then_unreachable_means_not_paired(charger):
    results = [VictronNotPaired("no"), VictronSmartError("out of range")]
    with (
        patch.object(Session, "open", side_effect=results),
        pytest.raises(VictronNotPaired),
    ):
        await charger.connect()


async def test_connect_out_of_range(charger):
    with (
        patch.object(Session, "open", side_effect=VictronSmartError("no")),
        pytest.raises(VictronSmartError) as err,
    ):
        await charger.connect()
    assert not isinstance(err.value, VictronNotPaired)
