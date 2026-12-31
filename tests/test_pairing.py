"""Pairing with a PIN, and choosing the adapter that is paired."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from bleak.exc import BleakError

from victron_ble_control import PairingError, pairing
from victron_ble_control.pairing import HostClient

from .conftest import ADDRESS


def host_client():
    with patch("habluetooth.wrappers.get_manager"):
        return HostClient(ADDRESS)


def scanner_device(path, rssi):
    return SimpleNamespace(
        scanner=path,
        ble_device=SimpleNamespace(
            details={"path": path} if path else {"source": "proxy"}
        ),
        advertisement=SimpleNamespace(rssi=rssi),
    )


async def test_host_client_uses_only_the_host_adapter():
    client = host_client()
    devices = [scanner_device(None, -40), scanner_device("/org/bluez/hci0/dev_X", -92)]
    manager = SimpleNamespace(async_scanner_devices_by_address=lambda *_: devices)
    with patch.object(
        client, "_async_get_backend_for_ble_device", lambda _m, scanner, _d: scanner
    ):
        assert (
            client._async_get_best_available_backend_and_device(manager)
            == "/org/bluez/hci0/dev_X"
        )
        devices[1] = scanner_device("/org/bluez/hci0/dev_X", -127)
        with pytest.raises(BleakError):
            client._async_get_best_available_backend_and_device(manager)


@pytest.mark.parametrize(
    ("host", "proxy", "far"),
    [(-94, -72, True), (-80, -72, False), (-94, None, False), (-127, -72, False)],
)
async def test_host_is_far_only_when_a_proxy_hears_much_better(host, proxy, far):
    devices = [scanner_device("/org/bluez/hci0/dev_X", host)]
    if proxy is not None:
        devices.append(scanner_device(None, proxy))
    with patch.object(
        pairing,
        "get_manager",
        return_value=SimpleNamespace(
            async_scanner_devices_by_address=lambda *_: devices
        ),
    ):
        assert pairing.host_is_far(ADDRESS) is far


class FakeBluez:
    """The parts of BlueZ's Device1 that pairing uses."""

    def __init__(self, *results):
        self.results = list(results)
        self.tries = 0
        self.paired_after = 99

    async def call_connect(self):
        pass

    async def call_pair(self):
        self.tries += 1
        if (result := self.results.pop(0)) is not None:
            raise result


async def pair_with(device):
    held = []
    manager = SimpleNamespace(
        call_register_agent=AsyncMock(), call_unregister_agent=AsyncMock()
    )
    device.get_paired = AsyncMock(
        side_effect=lambda: device.tries >= device.paired_after
    )
    device.set_trusted = AsyncMock()
    device.call_disconnect = AsyncMock()
    device.call_cancel_pairing = AsyncMock()
    interfaces = {"org.bluez.Device1": device, "org.bluez.AgentManager1": manager}
    bus = SimpleNamespace(
        introspect=AsyncMock(),
        export=lambda *_: None,
        get_proxy_object=lambda *_: SimpleNamespace(
            get_interface=interfaces.__getitem__
        ),
    )
    with patch("victron_ble_control.pairing.asyncio.sleep", AsyncMock()):
        await pairing._pair(
            bus, "/org/bluez/hci0/dev_X", "123456", lambda: held.append(1)
        )
    return held


async def test_pairing_survives_a_dropped_link():
    device = FakeBluez(
        Exception("Authentication Canceled"), Exception("Authentication Canceled"), None
    )
    assert len(await pair_with(device)) == 3
    device.set_trusted.assert_awaited_once()


async def test_wrong_pin_is_not_retried():
    device = FakeBluez(Exception("Authentication Failed"))
    with pytest.raises(PairingError) as err:
        await pair_with(device)
    assert (err.value.reason, device.tries) == ("invalid_pin", 1)


async def test_pairing_that_finishes_after_the_timeout_counts():
    device = FakeBluez(Exception("timeout"))
    device.paired_after = 1
    await pair_with(device)
    assert device.tries == 1
    device.set_trusted.assert_awaited_once()


async def test_paired_adapter_is_used_even_if_another_hears_better(monkeypatch):
    near, bonded = "/org/bluez/hci0/dev_X", "/org/bluez/hci1/dev_X"
    monkeypatch.setattr(pairing, "_paired_paths", set())
    devices = [scanner_device(near, -50), scanner_device(bonded, -80)]
    bluez = SimpleNamespace(is_paired=lambda path: path == bonded)
    with (
        patch.object(
            pairing,
            "get_manager",
            return_value=SimpleNamespace(
                async_scanner_devices_by_address=lambda *_: devices
            ),
        ),
        patch(
            "bleak.backends.bluezdbus.manager.get_global_bluez_manager",
            AsyncMock(return_value=bluez),
        ),
    ):
        assert await pairing.async_paired_here(ADDRESS)
    client = host_client()
    manager = SimpleNamespace(async_scanner_devices_by_address=lambda *_: devices)
    with patch.object(
        client, "_async_get_backend_for_ble_device", lambda _m, scanner, _d: scanner
    ):
        assert client._async_get_best_available_backend_and_device(manager) == bonded
