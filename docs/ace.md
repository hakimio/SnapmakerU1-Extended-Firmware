---
title: Anycubic ACE (Ace Mod)
---

# Anycubic ACE (Ace Mod)

Ace Mod connects an Anycubic ACE Pro (ACE 1) or ACE 2 Pro to the U1 over USB.
It is based on [U1-Ace](https://github.com/DnG-Crafts/U1-Ace). It is separate
from the [multiACE](multiace.md) integration. Do not enable both.

## Enable it

1. Connect the ACE to the printer and turn it on.
2. Open **Firmware Config** and find **Ace Mod** in the settings.
3. Set **Ace Mod** to **Enabled**. The printer restarts.

The options are stored in `extended/mods/ace_device.cfg`.

## Web page

Open `http://<printer-ip>/ace/`, or use the **Anycubic ACE** link in Firmware
Config. The link is shown only when Ace Mod is enabled. The page refreshes
every 2 seconds.

It shows:

- The state, temperature and humidity of the ACE
- The state of each slot
- The filament in each slot with an RFID tag the ACE can identify
- The dryer state, target temperature and time left

Values the ACE does not report are shown as **Unavailable**. The ACE 1 has no
humidity reading. The box, heater and environment temperatures are read from
the ACE 2 only.

When Ace Mod is disabled, or the ACE is disconnected or stops responding, the
page says so and hides the last values.

### Filament drying

Choose a temperature and a duration, then select **Start drying**. Select
**Stop drying** to end it early. Check which temperature your filament
tolerates first, because all four spools are heated.

The highest temperature is `max_dryer_temperature` in `ace_device.cfg`, 55 °C
by default. Klipper refuses a higher one, whether it comes from the page or
from a G-code command.

## G-code commands

| Command | Description |
|---|---|
| `ACE_GET_STATUS` | Print the state of the ACE, its slots and the dryer |
| `ACE_GET_TEMP` | Print the ACE 2 temperatures and humidity |
| `ACE_START_DRYING TEMPERATURE=45 DURATION=240` | Start drying. `DURATION` is in minutes, 240 by default |
| `ACE_STOP_DRYING` | Stop drying |

## Moonraker

The page reads the `ace_device` Klipper object, which other tools can query too:

```
http://<printer-ip>/printer/objects/query?ace_device
```

A value the ACE does not report is `null`.
