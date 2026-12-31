# victron-ble-control

Reads and changes the settings of Victron SmartSolar and Blue Smart IP22
chargers over a paired Bluetooth connection. It has no Home Assistant code, but
expects a running `habluetooth` manager, as Home Assistant has.

```python
charger = Charger(address)
await charger.connect(pin="......")  # PIN only needed the first time, never stored
await charger.read()
await charger.set_charge_current_limit(15)
```

Tested on SmartSolar MPPT and Blue Smart IP22 chargers. Pairing with a PIN needs
Linux with BlueZ, because Bleak has no way to supply a PIN yet.

Not affiliated with Victron Energy.
