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

## Connection

Ace Mod looks for the ACE every second. You can plug it in or switch it on
after the printer has started. With `device_version: auto` it finds both ACE
models. If several ACE units are connected, set `serial` in `ace_device.cfg` to
the one to use.

If the ACE restarts or loses the connection during a print, Ace Mod connects
again and starts feed assist when the extruder next pushes filament. Until then
the extruder pulls the filament without help. A load, unload or retract that was
interrupted does not continue, so start it again.

## Load a spool

When you insert a spool with an RFID tag the ACE can read, Ace Mod sends the
filament details to the printer and starts the same load as **Load filament**
on the screen. The printer homes, heats, feeds the filament to the toolhead and
purges. With an ACE 2 the load starts about a second after you insert the
spool, while the ACE still pulls the filament in. Ace Mod stops the ACE before
it feeds the filament to the toolhead, and does not report the failed preload
of the ACE as an error.

The ACE 2 keeps the tag of the last spool in each slot, and can report it
early in the preload of the next spool. Ace Mod does not use a tag read
during the preload if it is the same as the last tag of that slot. It waits
until the ACE ends the preload, about 35 seconds. So a spool inserted again
in the slot it was taken from loads later. With ACE2-Open firmware, Ace Mod
makes the ACE forget the tag when the slot is empty, and every spool loads
early.

Ace Mod starts the load only when:

- No print is running or paused, and the printer is idle
- Auto load is on for that extruder
- The printer does not report filament loaded in that extruder

For a spool without a readable tag, choose the filament on the screen and
select **Load filament**. To turn off the automatic load, set
`auto_load_on_insert: False` in `ace_device.cfg`. It has no effect when
`enable_feeder_mode` is on.

### How the load checks the filament

The ACE stops feeding when the toolhead sensor triggers, which leaves the
filament tip above the extruder gears. After heating, Ace Mod feeds
`seat_press_length` mm, 20 by default, while the extruder turns, so the tip
reaches the gears. Set it to `0` to turn this off.

The printer then pushes 20 mm at a time until the nozzle sensor shows that
filament comes out, and then purges. With the ACE, the nozzle sensor can
confirm the first push. If the first two pushes are not confirmed, the
printer pushes again without first wiping the nozzle and pushing 40 mm. These
changes apply to every load from the ACE, not only on insert, and not when
`enable_feeder_mode` is on.

## Web page

Open `http://<printer-ip>/ace/`, or use the **Anycubic ACE** link in Firmware
Config. The link is shown only when Ace Mod is enabled. The page refreshes
every 2 seconds. It starts in the light or dark mode of the browser. The button
at the top right switches the mode, and the browser remembers your choice.

It shows:

- The state, temperature and humidity of the ACE
- The state of each slot
- The filament in each slot with an RFID tag the ACE can identify
- The dryer state, target temperature and time left

The ACE 2 forgets the tag of a spool once Ace Mod stops its preload to load
the spool. Ace Mod saves the tag details in `config/snapmaker/ace_tags.json`
and shows them until the slot is empty. If you swap a spool while the printer
is off, the page shows the previous spool until you take the new one out and
insert it again.

Values the ACE does not report are shown as **Unavailable**. The ACE 2 does not
report the brand of a spool, so the printer uses `Generic`. The ACE 1 has no
humidity reading. The box, heater and environment temperatures are read from
the ACE 2 only.

The brand on the page comes from the format of the tag, not from the spool:

| Tag format | Brand shown |
|---|---|
| Anycubic, including tags you write in that format | Anycubic |
| Bambu Lab, read by ACE2-Open firmware | Bambu Lab |
| OpenSpool, Spoolman, Prusament or Creality, read by ACE2-Open firmware | OpenSpool |

Other modified ACE 2 firmware, such as OpenCubic, reports a Bambu Lab tag in the
Anycubic format, so the page shows Anycubic. ACE2-Open reports a tag it cannot
decode by its UID only. Ace Mod shows it as a tag without known filament and
does not load the spool on insert.

ACE2-Open V1.1.63O reports the wrong colour for Bambu Lab tags. It also
reports nozzle temperatures that are not real, such as 1000 °C. Ace Mod
ignores nozzle temperatures outside 150 to 350 °C and bed temperatures above
150 °C, and the page shows them as **Unavailable**.

When Ace Mod is disabled, or the ACE is disconnected or stops responding, the
page says so and hides the last values.

### Filament drying

Choose a temperature and a duration, then select **Start drying**. Select
**Stop drying** to end it early. Check which temperature your filament
tolerates first, because all four spools are heated.

The highest temperature is 55 °C for the ACE 1 and 65 °C for the ACE 2. Klipper
refuses a higher one, whether it comes from the page or from a G-code command.
To set a lower limit, change `max_dryer_temperature` (ACE 1) or
`max_dryer_temperature_ace2` (ACE 2) in `ace_device.cfg`.

An `ace_device.cfg` from an older firmware has no `max_dryer_temperature_ace2`.
The ACE 2 limit is then 65 °C, unless `max_dryer_temperature` was changed from
55. The `Start_Ace_Dryer` macro in an older file still stops at 55 °C. To
replace the file, set **Ace Mod** to **Disabled** and then to **Enabled**. This
resets the Ace Mod options.

## G-code commands

| Command | Description |
|---|---|
| `ACE_GET_STATUS` | Print the state of the ACE, its firmware version, its slots and the dryer |
| `ACE_GET_TEMP` | Print the ACE 2 temperatures and humidity |
| `ACE_START_DRYING TEMPERATURE=45 DURATION=240` | Start drying. `DURATION` is in minutes, 240 by default |
| `ACE_STOP_DRYING` | Stop drying |

## Moonraker

The page reads the `ace_device` Klipper object, which other tools can query too:

```
http://<printer-ip>/printer/objects/query?ace_device
```

A value the ACE does not report is `null`.
