"""One charger: reads and changes its settings over a paired connection."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from bleak.backends.device import BLEDevice
from habluetooth import get_manager

from . import registers as r
from .client import Session, VictronNotPaired, VictronSmartError
from .pairing import HostClient, async_pair, async_paired_here, host_is_far

_LOGGER = logging.getLogger(__name__)

CONNECT_PATHS = 3
HISTORY_REFRESH_SECONDS = 3600
# Settings live in the charger's non-volatile memory; refuse rapid-fire rewrites.
MIN_WRITE_INTERVAL = 10
WEAK_BATCH = 6  # registers per request, few enough for one packet
SILENT_LIMIT = (
    3  # after this many unanswered requests, ask for a register only now and then
)
CHECK_TIMEOUT = 60
KEEP_SECONDS = 600  # a weak link fails now and then; hold the last reading this long


@dataclass
class ChargerData:
    """Everything read from one charger."""

    values: dict[int, Any] = field(default_factory=dict)
    raw: dict[int, bytes] = field(default_factory=dict)
    total: dict[str, Any] | None = None
    days: dict[int, dict[str, Any]] = field(default_factory=dict)
    product_id: int | None = None
    firmware: str | None = None
    serial: str | None = None
    model: str | None = None
    custom_name: str | None = None
    instance: int = 0
    updated: float = 0.0


class Charger:
    """A charger that is paired with this host or with a Bluetooth proxy."""

    def __init__(self, address: str, name: str | None = None) -> None:
        self.name = name or address
        self.address = address
        self.lock = asyncio.Lock()
        self.refused = False
        self._prefer_host: bool | None = None  # the route that last worked, if known
        self._data = ChargerData()
        self._instance: int | None = None
        self._unsupported: set[int] = set()
        self._read_at: dict[int, float] = {}
        self._silent: dict[int, int] = {}
        self._weak = False  # the last connection did not deliver everything
        self._history_read: float | None = None
        self._last_write: dict[int, float] = {}

    @property
    def data(self) -> ChargerData:
        """The last readings."""
        return self._data

    @property
    def charge_current_limit(self) -> float | None:
        """The charge current limit in ampere, if the charger has one."""
        return self._data.values.get(r.CHARGE_CURRENT_LIMIT.vreg)

    @property
    def max_charge_current(self) -> float | None:
        """The most the charger can deliver, in ampere."""
        return self._data.values.get(r.MAX_CHARGER_CURRENT.vreg) or None

    async def set_charge_current_limit(self, value: float) -> None:
        """Change the charge current limit. The charger saves it."""
        if self.max_charge_current is None:
            raise VictronSmartError("the charger has not said what its limits are yet")
        if not 0 < value <= self.max_charge_current:
            raise ValueError(f"{value} A is outside 0-{self.max_charge_current} A")
        await self.write(r.CHARGE_CURRENT_LIMIT, round(value, 1))

    async def connect(self, pin: str | None = None) -> None:
        """Connect once to see that it works, pairing first if a PIN is given.

        Raises PairingError, VictronNotPaired or VictronSmartError.
        """
        async with self.lock:
            if pin:
                await async_pair(self.address, pin)
            try:
                async with asyncio.timeout(CHECK_TIMEOUT):
                    session = await self.open_session()
                await session.close()
            except VictronNotPaired:
                raise
            except (VictronSmartError, TimeoutError) as err:
                if self.refused and not pin:
                    raise VictronNotPaired(str(err)) from err
                raise VictronSmartError(str(err) or "timed out") from err

    async def write(
        self,
        register: r.Register,
        value: float | int,
        *,
        mask: int | None = None,
        keep: Callable[[bytes], bool] | None = None,
    ) -> None:
        """Write a setting to the charger, check the echo and update `data`.

        With `mask`, only those bits change. The charger's own current value
        decides whether anything is written: it is left alone when it is already
        right, or when `keep` accepts it.
        """
        if self._instance is None:
            raise VictronSmartError("the charger has not been read yet")
        raw = r.encode(register, value)
        now = time.monotonic()
        last = self._last_write.get(register.vreg)
        async with self.lock:
            session = await self.open_session()
            async with session:
                await session.subscribe(self._instance)
                # not the last reading: the app or the charger may have changed it since
                found, _errors = await session.get_values(
                    self._instance, [register.vreg]
                )
                current = found.get(register.vreg)
                if mask is not None:
                    if not current:
                        raise VictronSmartError(
                            "the charger did not say what this setting is now"
                        )
                    raw = bytes([current[0] & ~mask & 0xFF | int(value)]) + current[1:]
                if current is not None and (
                    current == raw or (keep is not None and keep(current))
                ):
                    echoed = raw = (
                        current  # unchanged: don't wear the charger's settings memory
                    )
                # Only the current limit is rate limited: it is the setting automations tend to
                # adjust repeatedly, and turning charging back on must never be blocked.
                elif (
                    register is r.CHARGE_CURRENT_LIMIT
                    and last is not None
                    and now - last < MIN_WRITE_INTERVAL
                ):
                    raise VictronSmartError(
                        f"this setting was changed {now - last:.0f} s ago; "
                        f"wait {MIN_WRITE_INTERVAL} s between changes"
                    )
                else:
                    echoed = await session.set_value(self._instance, register.vreg, raw)
                    self._last_write[register.vreg] = now
        if echoed != raw:
            raise VictronSmartError(
                f"charger kept 0x{register.vreg:04X} at {r.decode(register, echoed)} instead of {value}"
            )
        _LOGGER.info("%s set 0x%04X to %s", self.address, register.vreg, value)
        self._data.raw[register.vreg] = echoed
        self._data.values[register.vreg] = r.decode(register, echoed)
        self._read_at[register.vreg] = time.monotonic()

    def ble_device(self) -> BLEDevice | None:
        return get_manager().async_ble_device_from_address(self.address, True)

    async def open_session(self, **kwargs: Any) -> Session:
        ble_device = self.ble_device()
        if ble_device is None:
            raise VictronSmartError(
                f"{self.address} is not in range of a connectable Bluetooth adapter or proxy"
            )
        # Only some of the adapters and proxies that hear the charger may be paired
        # with it. One that is refused is penalized, so the next try takes another.
        routes: list[dict[str, Any]] = [{}]
        if await async_paired_here(self.address):
            routes = [{"client_class": HostClient}]
            # this host may be paired but barely hear a charger that is next to a proxy
            if host_is_far(self.address):
                routes.insert(1 if self._prefer_host else 0, {})
        self.refused = False
        for attempt in range(CONNECT_PATHS):
            route = routes[attempt % len(routes)]
            try:
                session = await Session.open(
                    ble_device,
                    name=self.name,
                    pair=True,
                    ble_device_callback=lambda: self.ble_device() or ble_device,
                    **route,
                    **kwargs,
                )
            except VictronNotPaired:
                self.refused = True
                if not route:
                    self._prefer_host = True
                if attempt == CONNECT_PATHS - 1:
                    raise
            except VictronSmartError:
                if attempt >= len(routes) - 1:
                    raise
            else:
                self._prefer_host = bool(route)
                return session
        raise AssertionError("unreachable")

    async def read(self) -> ChargerData:
        """Read everything; a link that drops keeps the last readings for a while."""
        async with self.lock:
            try:
                return await self._poll()
            except VictronSmartError as err:
                self._weak = True
                if time.time() - self._data.updated < KEEP_SECONDS:
                    _LOGGER.debug("%s keeps its last reading: %s", self.address, err)
                    return self._data
                raise

    async def _poll(self) -> ChargerData:
        data = self._data
        session = await self.open_session()
        async with session:
            if self._instance is None:
                devices = await session.get_devices()
                _LOGGER.debug("%s device list %s", self.address, devices)
                self._instance = await session.find_charger(
                    devices,
                    [
                        r.ERROR_CODE.vreg,
                        r.BATTERY_VOLTAGE.vreg,
                        r.BATTERY_VOLTAGE_SETTING.vreg,
                        r.BATTERY_TYPE.vreg,
                        r.MAX_CHARGER_CURRENT.vreg,
                    ],
                )
                if self._instance is None:
                    raise VictronSmartError(
                        f"no solar charger found in device list {devices}"
                    )
                _LOGGER.debug("%s charger is instance %s", self.address, self._instance)
            else:
                # GetValues is ignored until the instance is subscribed
                await session.subscribe(self._instance)
            instance = data.instance = self._instance

            vregs = [reg.vreg for reg in r.LIVE + r.SETTINGS]
            vregs += [reg.vreg for reg in r.IDENTITY if reg.vreg not in data.raw]
            vregs += [r.HISTORY_TOTAL, r.HISTORY_DAY0, r.HISTORY_DAY0 + 1]
            history_due = (
                self._history_read is None
                or time.monotonic() - self._history_read > HISTORY_REFRESH_SECONDS
            )
            if history_due:
                vregs += [r.HISTORY_DAY0 + d for d in range(2, r.HISTORY_DAYS)]
            if r.TRACKERS.vreg in vregs or (data.values.get(r.TRACKERS.vreg) or 0) > 1:
                vregs += [reg.vreg for reg in r.TRACKERS_LIVE]
            vregs = [
                v
                for v in vregs
                if v not in self._unsupported
                and (history_due or self._silent.get(v, 0) < SILENT_LIMIT)
            ]
            # What was read longest ago goes first, so that a link that drops early still
            # gets to everything. Registers that got no answer go last.
            vregs.sort(
                key=lambda v: (
                    self._silent.get(v, 0),
                    v not in r.BY_VREG,
                    self._read_at.get(v, 0.0),
                )
            )

            values, errors = await session.get_values(
                instance, vregs, batch=WEAK_BATCH if self._weak else None
            )
            self._weak = not {"timeout", "silent"}.isdisjoint(errors.values())
            # registers pushed after subscribing (uptime, mode, ...) count too
            values = {**session.latest.get(instance, {}), **values}

        if not values:
            raise VictronSmartError(
                f"no register values received ({len(errors)} errors)"
            )
        for vreg, err in errors.items():
            # missing history days come back as errors until they exist
            if err == "silent":
                self._silent[vreg] = self._silent.get(vreg, 0) + 1
            elif err != "timeout" and vreg in r.BY_VREG:
                self._unsupported.add(vreg)
        _LOGGER.debug(
            "%s read %d registers, %d unsupported, %d timed out",
            self.address,
            len(values),
            sum(1 for e in errors.values() if e not in ("timeout", "silent")),
            sum(1 for e in errors.values() if e in ("timeout", "silent")),
        )

        now = time.monotonic()
        for vreg, raw in values.items():
            data.raw[vreg] = raw
            self._read_at[vreg] = now
            self._silent.pop(vreg, None)
            if (reg := r.BY_VREG.get(vreg)) is not None:
                data.values[vreg] = r.decode(reg, raw)
        if r.PRODUCT_ID.vreg in values:
            data.product_id = r.product_id(values[r.PRODUCT_ID.vreg])
        if r.APP_VERSION.vreg in values:
            data.firmware = r.firmware_version(values[r.APP_VERSION.vreg])
        data.serial = data.values.get(r.SERIAL_NUMBER.vreg) or data.serial
        data.model = data.values.get(r.MODEL_NAME.vreg) or data.model
        data.custom_name = data.values.get(r.CUSTOM_NAME.vreg) or data.custom_name
        if r.HISTORY_TOTAL in values:
            data.total = r.decode_history_total(values[r.HISTORY_TOTAL])
        for day in range(r.HISTORY_DAYS):
            if (raw := values.get(r.HISTORY_DAY0 + day)) is not None:
                if (decoded := r.decode_history_day(raw)) is not None:
                    data.days[day] = decoded
        if history_due and any(
            r.HISTORY_DAY0 + d in values for d in range(2, r.HISTORY_DAYS)
        ):
            self._history_read = time.monotonic()
        # a partial reading must not keep an old measurement looking current
        for reg in r.LIVE + r.TRACKERS_LIVE:
            if (
                reg.vreg in data.values
                and now - self._read_at.get(reg.vreg, now) > KEEP_SECONDS
            ):
                data.values[reg.vreg] = None
        data.updated = time.time()
        return data
