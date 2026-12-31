"""Pair a Victron device with the Home Assistant host, using the device's PIN.

The encryption key only decodes what the device broadcasts. Reading and changing
its settings needs a paired connection, and the device asks for its PIN when
pairing. The PIN is used once and never stored: BlueZ keeps the bond.
"""

# No `from __future__ import annotations`: dbus_fast reads the D-Bus signatures
# from the annotations when the class is created.
import asyncio
import contextlib
import logging
import time
from collections.abc import Callable

from bleak.exc import BleakError
from dbus_fast import BusType
from dbus_fast.aio import MessageBus
from dbus_fast.service import ServiceInterface, dbus_method
from habluetooth import BluetoothScannerDevice, get_manager
from habluetooth.wrappers import HaBleakClientWrapper, _get_device_address_type

_LOGGER = logging.getLogger(__name__)

AGENT_PATH = "/org/victron_ble_control/agent"
CONNECT_TIMEOUT = 25
PAIR_TRIES = 6
# A weak link misses more than the 420 ms Linux allows before it hangs up.
# Interval in 1.25 ms, timeout in 10 ms: 30-50 ms and 6 s.
MIN_INTERVAL, MAX_INTERVAL, LATENCY, SUPERVISION_TIMEOUT = 24, 40, 0, 600
PAIR_TIMEOUT = 40
PAIR_TOTAL = 180  # no new attempt after this long: someone is waiting at the form
MUCH_BETTER = 15  # dB a proxy must gain on this host to be worth trying first
NOT_HEARD = -120


# BlueZ paths this process has seen paired: one of a host's adapters may be, others not.
_paired_paths: set[str] = set()


class PairingError(Exception):
    """Pairing failed; `reason` is a key in the config flow's errors."""

    def __init__(self, reason: str, detail: str = "") -> None:
        """Remember the reason."""
        super().__init__(detail or reason)
        self.reason = reason


class _PinAgent(ServiceInterface):
    """Answers BlueZ when the device asks for its PIN."""

    def __init__(self, pin: str) -> None:
        super().__init__("org.bluez.Agent1")
        self._pin = pin

    @dbus_method()
    def Release(self):
        pass

    @dbus_method()
    def RequestPasskey(self, device: "o") -> "u":  # noqa: F821
        return int(self._pin)

    @dbus_method()
    def RequestPinCode(self, device: "o") -> "s":  # noqa: F821
        return self._pin

    @dbus_method()
    def Cancel(self):
        pass


def _is_bluez(device: BluetoothScannerDevice) -> bool:
    details = device.ble_device.details
    return (
        isinstance(details, dict)
        and str(details.get("path", "")).startswith("/org/bluez/")
        # BlueZ keeps paired devices it no longer hears, at -127
        and device.advertisement.rssi > NOT_HEARD
    )


def _preference(device: BluetoothScannerDevice) -> tuple[bool, int]:
    """Sort key: an adapter that is paired beats one that hears the device better."""
    return device.ble_device.details["path"] in _paired_paths, device.advertisement.rssi


def _host_devices(address: str) -> list:
    """Return the device as heard by this host's adapters, best first."""
    return sorted(
        (
            device
            for device in get_manager().async_scanner_devices_by_address(address, True)
            if _is_bluez(device)
        ),
        key=_preference,
        reverse=True,
    )


def host_is_far(address: str) -> bool:
    """Return whether a proxy hears the device much better than this host does."""
    host = _host_devices(address)
    proxies = [
        device.advertisement.rssi
        for device in get_manager().async_scanner_devices_by_address(address, True)
        if not str((device.ble_device.details or {}).get("path", "")).startswith(
            "/org/bluez/"
        )
    ]
    return (
        bool(host and proxies)
        and max(proxies) - host[0].advertisement.rssi >= MUCH_BETTER
    )


def tolerate_weak_link(scanner, ble_device) -> bool:
    """Have this host hold connections to the device through short silences."""
    control = get_manager().get_bluez_mgmt_ctl()
    if control is None or scanner.adapter_idx is None:
        return False
    return control.load_conn_params_explicit(
        scanner.adapter_idx,
        ble_device.address,
        _get_device_address_type(ble_device),
        MIN_INTERVAL,
        MAX_INTERVAL,
        LATENCY,
        SUPERVISION_TIMEOUT,
    )


class HostClient(HaBleakClientWrapper):
    """Connects through this host's own adapter, which holds the bond.

    Home Assistant otherwise picks an adapter or proxy by signal, and the device
    refuses the ones it is not paired with.
    """

    def _async_get_best_available_backend_and_device(self, manager):
        devices = manager.async_scanner_devices_by_address(self._address, True)
        for device in sorted(filter(_is_bluez, devices), key=_preference, reverse=True):
            if backend := self._async_get_backend_for_ble_device(
                manager, device.scanner, device.ble_device
            ):
                return backend
        raise BleakError("this host's Bluetooth cannot reach the device right now")

    def _load_conn_params(self, scanner, device, *_args) -> None:
        # replaces Home Assistant's presets, which suit a strong signal
        tolerate_weak_link(scanner, device)

    def __init__(self, address_or_ble_device, *args, **kwargs) -> None:
        super().__init__(address_or_ble_device, *args, **kwargs)
        self._address = getattr(address_or_ble_device, "address", address_or_ble_device)


async def async_paired_here(address: str) -> bool:
    """Return whether this host is paired with the device and hears it."""
    if not (found := _host_devices(address)):
        return False
    from bleak.backends.bluezdbus.manager import (  # noqa: PLC0415 - Linux only
        get_global_bluez_manager,
    )

    try:
        manager = await get_global_bluez_manager()
        paths = {device.ble_device.details["path"] for device in found}
        paired = {path for path in paths if manager.is_paired(path)}
    except Exception as err:  # noqa: BLE001 - fall back to Home Assistant's choice
        _LOGGER.debug("Cannot tell whether %s is paired: %r", address, err)
        return False
    _paired_paths.difference_update(paths)
    _paired_paths.update(paired)
    return bool(paired)


async def async_pair(address: str, pin: str) -> None:
    """Pair with the device, or raise PairingError."""
    if not (found := _host_devices(address)):
        raise PairingError("not_in_range")
    ble_device = found[0].ble_device
    path = ble_device.details["path"]

    def before_connect() -> None:
        held = tolerate_weak_link(found[0].scanner, ble_device)
        _LOGGER.debug("Longer link timeout for %s set: %s", address, held)

    try:
        bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    except Exception as err:
        raise PairingError("pairing_failed", f"no D-Bus: {err!r}") from err
    try:
        await _pair(bus, path, pin, before_connect)
    except PairingError:
        raise
    except Exception as err:
        raise PairingError("pairing_failed", repr(err)) from err
    finally:
        bus.disconnect()


async def _connect_and_pair(device, before_connect: Callable[[], None]) -> None:
    # Connect first: Pair gives up sooner than a weak link takes to come up.
    before_connect()
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            await device.call_connect()
    except Exception as err:
        raise PairingError("cannot_connect", repr(err)) from err
    try:
        async with asyncio.timeout(PAIR_TIMEOUT):
            await device.call_pair()
    except Exception as err:
        if "Authentication Failed" in str(err) or "AuthenticationFailed" in str(err):
            raise PairingError("invalid_pin", repr(err)) from err
        raise PairingError("link_lost", repr(err)) from err


async def _pair(
    bus: MessageBus, path: str, pin: str, before_connect: Callable[[], None]
) -> None:
    node = await bus.introspect("org.bluez", path)
    device = bus.get_proxy_object("org.bluez", path, node).get_interface(
        "org.bluez.Device1"
    )
    if await device.get_paired():
        return
    root = await bus.introspect("org.bluez", "/org/bluez")
    manager = bus.get_proxy_object("org.bluez", "/org/bluez", root).get_interface(
        "org.bluez.AgentManager1"
    )
    bus.export(AGENT_PATH, _PinAgent(pin))
    # BlueZ uses the agent of whoever calls Pair, so the host's default agent stays as it is.
    await manager.call_register_agent(AGENT_PATH, "KeyboardOnly")
    started = time.monotonic()
    try:
        for attempt in range(1, PAIR_TRIES + 1):
            try:
                await _connect_and_pair(device, before_connect)
                break
            except PairingError as err:
                _LOGGER.debug("Pairing attempt %d with %s: %s", attempt, path, err)
                # BlueZ goes on by itself after a timeout here, and may have finished
                if err.reason != "invalid_pin" and await device.get_paired():
                    break
                # a wrong PIN stays wrong, and the device may lock out guesses
                if err.reason == "invalid_pin" or attempt == PAIR_TRIES:
                    raise
                if time.monotonic() - started > PAIR_TOTAL:
                    raise
                # clear what is left of this attempt, or the next one is "in progress"
                for stop in (device.call_cancel_pairing, device.call_disconnect):
                    with contextlib.suppress(Exception):
                        async with asyncio.timeout(5):
                            await stop()
            await asyncio.sleep(1)
        await device.set_trusted(True)
        _LOGGER.debug("Paired with %s", path)
    finally:
        with contextlib.suppress(Exception):
            async with asyncio.timeout(5):
                await device.call_disconnect()
        with contextlib.suppress(Exception):
            await manager.call_unregister_agent(AGENT_PATH)
