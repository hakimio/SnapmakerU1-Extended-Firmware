#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-PackageHomePage: https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12

"""Test how Ace Mod handles ACE 2 errors, tags, inserted spools and lost
connections.

Loads the real `ace_device.py` and `ace2_protocol.py` with a small stand-in
for the Klipper printer. The connection test also runs the real threads
against a fake serial port that answers like an ACE 2. Stdlib only.

    ace_device_test.py
"""
import contextlib
import importlib
import logging
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

DEVICE_DIR = os.environ.get("ACE_DEVICE_DIR") or os.path.join(
    os.path.dirname(os.path.realpath(__file__)),
    "../root/usr/local/share/ace_device")
ACE1 = "/dev/serial/by-id/usb-ANYCUBIC_ACE_1-if00"
ACE2 = "/dev/serial/by-id/usb-1a86_USB_Single_Serial_TEST-if00"

sys.dont_write_bytecode = True
sys.modules["serial"] = mock.MagicMock()
package = types.ModuleType("extras")
package.__path__ = [DEVICE_DIR]
package.filament_protocol = types.ModuleType("extras.filament_protocol")
package.filament_protocol.FILAMENT_INFO_STRUCT = {}
sys.modules["extras"] = package
sys.modules["extras.filament_protocol"] = package.filament_protocol
protocol = importlib.import_module("extras.ace2_protocol")
ace_device = importlib.import_module("extras.ace_device")

# Slot and filament states of the ACE 2
READY, FEEDING, ROLLBACK, ASSISTING, PRELOADING = 0, 1, 2, 3, 5
ASSIST_ERROR, PRELOAD_ERROR, STUCK = 131, 132, 133
EMPTY, UNKNOWN, IDENTIFIED, IDENTIFYING = 0, 1, 2, 3


def message(field, payload):
    return (protocol.pb_varint(field << 3 | 2)
            + protocol.pb_varint(len(payload)) + payload)


def status_payload(*slots):
    """GET_STATUS reply. The slots that are not given are ready."""
    slots = list(slots) + [READY] * (4 - len(slots))
    slots = [s if isinstance(s, tuple) else (s, UNKNOWN) for s in slots]
    return b"".join(
        message(9, protocol.pb_uint32(1, state) + protocol.pb_uint32(2, fil))
        for state, fil in slots)


class Reactor:
    NOW, NEVER = 0., 9999999999999999.

    def __init__(self):
        self.now = 1000.
        self.real_time = False
        self.timers = []
        self.async_callbacks = []

    def monotonic(self):
        return time.monotonic() if self.real_time else self.now

    def register_timer(self, callback, waketime=NEVER):
        self.timers.append(callback)
        return callback

    def unregister_timer(self, timer):
        self.timers.remove(timer)

    def register_async_callback(self, callback):
        self.async_callbacks.append(callback)

    def register_callback(self, callback, waketime=NOW):
        self.async_callbacks.append(callback)

    def pause(self, waketime):
        self.now = max(self.now, waketime)
        return self.now


class AceTestCase(unittest.TestCase):
    def setUp(self):
        config_dir = tempfile.TemporaryDirectory()
        self.addCleanup(config_dir.cleanup)
        self.config_dir = config_dir.name
        self.devices = [ACE2]
        self.velocity = 0.
        self.extruder = "extruder"
        for patch in (
                mock.patch.object(
                    ace_device.glob, "glob", lambda pattern: [
                        d for d in self.devices
                        if d.startswith(pattern.rstrip("*"))]),
                mock.patch.object(
                    ace_device.os.path, "exists",
                    lambda path: path in self.devices)):
            patch.start()
            self.addCleanup(patch.stop)

    def make_ace(self, **options):
        self.reactor = Reactor()
        self.gcode = mock.MagicMock()
        self.filament_detect = mock.MagicMock(filament_feed_objects=[])
        self.print_stats = mock.MagicMock(info_current_layer=1)
        self.print_stats.get_status.return_value = {"state": "standby"}
        motion_report, toolhead = mock.MagicMock(), mock.MagicMock()
        motion_report.get_status = lambda _: {
            "live_extruder_velocity": self.velocity}
        toolhead.get_status = lambda _: {"extruder": self.extruder}
        self.objects = objects = {
            "gcode": self.gcode, "print_stats": self.print_stats,
            "motion_report": motion_report, "toolhead": toolhead,
            "filament_detect": self.filament_detect}
        printer = mock.MagicMock()
        printer.get_snapmaker_config_dir.return_value = self.config_dir
        printer.get_reactor.return_value = self.reactor
        printer.lookup_object = lambda name, default=None: objects.get(
            name, default)
        config = mock.MagicMock()
        config.get_printer.return_value = printer
        for name in ("get", "getint", "getfloat", "getboolean"):
            setattr(config, name,
                    lambda key, default=None, **_: options.get(key, default))
        self.ace = ace_device.AceDevice(config)
        self.addCleanup(setattr, self.ace, "_connected", False)
        self.ace._connected = True
        self.ace.check_rfid_status = lambda: False
        return self.ace

    def start_print(self):
        self.ace._handle_start_print_job()
        self.print_stats.get_status.return_value = {"state": "printing"}

    def report(self, *slots):
        self.ace._handle_status_update(
            None, protocol._decode_status(status_payload(*slots)))

    def tick(self, seconds=0.25):
        for _ in range(round(seconds / 0.25)):
            self.reactor.now += 0.25
            self.ace._main_eval(self.reactor.now)
            self.ace._assist_loop_eval(self.reactor.now)

    def sent(self):
        """Take the queued requests as (method, slot)."""
        self.callbacks = []
        requests = []
        while not self.ace._queue.empty():
            request, callback = self.ace._queue.get()
            self.callbacks.append(callback)
            requests.append((request["method"],
                             request.get("params", {}).get("index")))
        return requests


class AssistTest(AceTestCase):
    def test_print_sends_one_start_per_tool_change(self):
        self.make_ace()
        self.start_print()
        self.velocity = 5.
        self.tick()
        self.assertEqual(self.sent(), [("start_feed_assist", 0)])
        self.callbacks[0](self.ace, {"code": 0})
        self.report(ASSISTING)
        for self.velocity in (5., 0., -30., 5.) * 30:
            self.tick()
        # The ACE 2 can report an armed slot as ready
        self.report(ASSISTING)
        self.tick(30)
        self.assertEqual(self.sent(), [])
        self.extruder = "extruder2"
        self.tick()
        self.assertEqual(self.sent(), [
            ("stop_feed_assist", 0), ("start_feed_assist", 2)])

    def test_assist_error_restarts_feed_while_printing(self):
        self.make_ace()
        self.start_print()
        self.velocity = 5.
        self.tick()
        self.sent()
        for self.velocity in (5., 0., -30.):
            self.report(ASSISTING)
            self.report(ASSIST_ERROR)
            self.assertEqual(self.sent(), [("start_feed_assist", 0)])

    def test_assist_error_keeps_direction_at_standstill(self):
        self.make_ace()
        self.velocity = -10.
        self.tick()
        self.assertEqual(self.sent(), [("unwind_assist", 0)])
        self.report(ASSISTING)
        self.velocity = 0.
        self.report(ASSIST_ERROR)
        self.assertEqual(self.sent(), [("unwind_assist", 0)])

    def test_idle_timeout_stops_assist_after_assist_errors(self):
        self.make_ace(feed_assist_idle_timeout=5.)
        self.velocity = 5.
        self.tick()
        self.velocity = 0.
        for _ in range(4):
            self.report(ASSISTING)
            self.report(ASSIST_ERROR)
            self.tick(1)
        self.sent()
        self.tick(2)
        self.assertEqual(self.sent(), [("stop_feed_assist", 0)])
        self.assertEqual(self.ace._assist_active_slots, set())

    def test_no_assist_during_rollback(self):
        self.make_ace()
        self.report(ROLLBACK)
        self.velocity = 5.
        self.tick()
        self.assertEqual(self.sent(), [])

    def start_assist(self):
        self.make_ace()
        self.report(READY)
        self.start_print()
        self.velocity = 5.
        self.tick()
        self.assertEqual(self.sent(), [("start_feed_assist", 0)])

    def test_refused_start_is_retried_every_2_seconds(self):
        self.start_assist()
        for _ in range(3):
            self.callbacks[-1](self.ace, {"code": 2})
            self.tick(1.75)
            self.assertEqual(self.sent(), [])
            self.tick()
            self.assertEqual(self.sent(), [("start_feed_assist", 0)])
        self.callbacks[-1](self.ace, {"code": 0})
        self.tick(30)
        self.assertEqual(self.sent(), [])

    def test_unanswered_start_is_retried(self):
        self.start_assist()
        self.tick(4)
        self.assertEqual(self.sent(), [("start_feed_assist", 0)])

    def test_refused_start_is_not_retried_when_not_needed(self):
        for state in (ASSISTING, (READY, EMPTY)):
            with self.subTest(state=state):
                self.start_assist()
                self.callbacks[-1](self.ace, {"code": 2})
                self.report(state)
                self.tick(10)
                self.assertEqual([request for request in self.sent()
                                  if request[0] != "clear_tag_cache"], [])


class SlotErrorTest(AceTestCase):
    def test_slot_error_during_main_loop(self):
        self.make_ace()
        self.ace._active_feeds = {0, 1}
        self.ace._feed_start_times = {0: self.reactor.now,
                                      1: self.reactor.now}

        def sensor(idx, _eventtime):
            # The reader thread handles an error in the middle of the loop
            self.ace._handle_slot_error(1 - idx, "stuck")
            return False
        self.ace.get_sensor_state = sensor
        self.ace._main_eval(self.reactor.now)

    def paused_after(self, slot, state):
        self.make_ace()
        self.start_print()
        states = [READY] * 4
        self.report(*states)
        states[slot] = state
        self.report(*states)
        for callback in self.reactor.async_callbacks:
            callback(self.reactor.now)
        return mock.call("PAUSE") in (
            self.gcode.run_script_from_command.call_args_list)

    def test_only_a_failed_preload_of_another_slot_does_not_pause(self):
        self.assertFalse(self.paused_after(3, PRELOAD_ERROR))
        self.assertTrue(self.paused_after(0, PRELOAD_ERROR))
        self.assertTrue(self.paused_after(3, STUCK))


class TagTest(AceTestCase):
    def filament(self, sku, f_type, tag_format=0):
        payload = b"".join((
            protocol.pb_uint32(2, tag_format),
            message(3, sku.encode()), message(4, f_type.encode()),
            message(5, protocol.pb_uint32(1, 0xFF8800FF))))
        self.ace.set_slot_rfid_info(0)
        self.sent()
        self.callbacks[-1](self.ace, protocol._decode_filament_info(payload))
        calls = self.filament_detect._filament_info_update.call_args_list
        if not calls:
            return None
        info = calls[-1][0][1]
        return info["VENDOR"], info["MAIN_TYPE"], info["SUB_TYPE"]

    def test_vendor_and_type(self):
        for tag, expected in (
                (("AHPLBK-105", "PLA"), ("Generic", "PLA", "")),
                (("HPL17-107", "PLA Basic"), ("Generic", "PLA", "")),
                (("AHPLBK-A106", "PLA+"), ("Generic", "PLA", "Plus")),
                (("A19-W00", "PLA Pure"), ("Generic", "PLA", "Pure")),
                (("Snapmaker", "PLA Matte"), ("Snapmaker", "PLA", "Matte")),
                (("", "TPU 95A"), ("Generic", "TPU", "95A")),
                (("Sunlu", "PETG-CF"), ("Sunlu", "PETG-CF", ""))):
            with self.subTest(tag=tag):
                self.make_ace()
                self.assertEqual(self.filament(*tag), expected)

    def test_tag_format(self):
        # Field 2, which ACE2-Open sets for more tag formats
        for tag_format, brand in ((101, "Anycubic"), (0x0102, "Bambu Lab"),
                                  (0x0101, "OpenSpool"), (0, "")):
            with self.subTest(tag_format=tag_format):
                self.make_ace()
                self.assertEqual(self.filament("SM1EF5E298", "PLA Matte",
                                               tag_format),
                                 ("Generic", "PLA", "Matte"))
                self.assertEqual(self.ace._saved_tags[0]["brand"], brand)
        # A tag UID without filament details is not sent to the printer, and
        # the web page shows the tag as unknown
        self.make_ace()
        self.assertIsNone(self.filament("04A1B2C3D4E5F6", "", 0x0201))
        self.ace._store_filament(0, protocol._decode_filament_info(
            protocol.pb_uint32(2, 0x0201) + message(3, b"04A1B2C3D4E5F6")))
        slot = self.ace._get_slot_status(0, {"status": "ready", "rfid": 2})
        self.assertEqual((slot["rfid"], slot["filament"]), (1, None))

    def test_temperatures_out_of_range_are_dropped(self):
        def limits(field, low, high):
            return message(field, protocol.pb_uint32(1, low)
                           + protocol.pb_uint32(2, high))
        tag = protocol._decode_filament_info(
            limits(6, 1000, 1000) + limits(7, 50, 60))["result"]
        self.assertEqual(tag["extruder_temp"], {"min": 0, "max": 0})
        self.assertEqual(tag["hotbed_temp"], {"min": 50, "max": 60})
        tag = protocol._decode_filament_info(limits(6, 190, 230))["result"]
        self.assertEqual(tag["extruder_temp"], {"min": 190, "max": 230})

    def test_dryer_state_ignores_the_rotation_bits(self):
        status = protocol._decode_status(message(2, protocol.pb_uint32(1, 0x82)))
        self.assertEqual(status["result"]["dryer_status"]["status"], "keeping")

    def test_remaining_length_is_in_metres(self):
        info = protocol._decode_filament_info(
            protocol.pb_uint32(9, 330) + protocol.pb_uint32(11, 222760))
        self.assertEqual((info["result"]["total"],
                          info["result"]["remainder"]), (330, 222.8))

    def test_tag_identified_after_the_preload(self):
        self.make_ace()
        self.report((READY, UNKNOWN))
        self.assertIsNone(self.filament("", ""))
        self.report((READY, UNKNOWN))
        self.assertEqual(self.sent(), [])
        for _ in range(3):
            self.report((READY, IDENTIFIED))
        self.assertEqual(self.sent(), [("get_filament_info", 0)])



class InsertTest(AceTestCase):
    """An inserted spool is loaded as Load filament on the screen does."""
    TAG = protocol._decode_filament_info(
        message(3, b"A19-W00") + message(4, b"PLA Pure"))
    NO_TAG = protocol._decode_filament_info(b"")
    LOAD = mock.call("FEED_AUTO MODULE=left CHANNEL=0 LOAD=1")

    def insert(self):
        self.make_ace()
        self.channel = mock.MagicMock(
            channel_state=["wait_insert", "wait_insert"], filament_ch=[0, 1],
            config={"auto_mode": [True, True], "load_finish": [False] * 2},
            module_name="left")
        self.channel._set_channel_state = (
            self.channel.channel_state.__setitem__)
        self.filament_detect.filament_feed_objects = [
            ("filament_feed left", self.channel)]
        self.report((READY, EMPTY))
        self.run_callbacks()
        self.report((PRELOADING, IDENTIFYING))

    def run_callbacks(self):
        while self.reactor.async_callbacks:
            self.reactor.async_callbacks.pop(0)(self.reactor.now)

    def answer_tag_requests(self, reply):
        for (method, _), callback in zip(self.sent(), self.callbacks):
            if method == "get_filament_info":
                callback(self.ace, reply)
        self.run_callbacks()

    def answer_poll(self, reply):
        request, callback = self.ace._next_poll()
        self.assertEqual(request["method"], "get_filament_info")
        callback(self.ace, reply)
        self.answer_tag_requests(reply)

    def test_load_starts_when_the_tag_is_known(self):
        self.insert()
        self.answer_poll(self.TAG)
        self.assertEqual(self.gcode.run_script.call_args_list, [self.LOAD])
        self.assertEqual(self.channel.channel_state[0], "preload_finish")
        info = self.filament_detect._filament_info_update.call_args[0][1]
        self.assertEqual((info["VENDOR"], info["MAIN_TYPE"], info["SUB_TYPE"]),
                         ("Generic", "PLA", "Pure"))
        # The preload of the ACE fails, which must not stop the load
        self.report((PRELOAD_ERROR, IDENTIFIED))
        self.answer_tag_requests(self.TAG)
        self.assertEqual(self.gcode.run_script.call_args_list, [self.LOAD])
        self.gcode.respond_raw.assert_not_called()

    def page_sku(self):
        slot = self.ace._get_slot_status(0, self.ace._info["slots"][0])
        return slot["filament"] and slot["filament"]["sku"]

    def test_web_page_keeps_a_tag_the_ace_forgets(self):
        self.insert()
        self.answer_poll(self.TAG)
        # Stopping the preload makes the ACE forget the tag
        self.report((READY, UNKNOWN))
        self.assertEqual(self.page_sku(), "A19-W00")
        # Also after a restart of Klipper
        self.make_ace()
        self.report((READY, UNKNOWN))
        self.assertEqual(self.page_sku(), "A19-W00")
        # Until the slot is empty
        self.report((READY, EMPTY))
        self.make_ace()
        self.report((READY, UNKNOWN))
        self.assertIsNone(self.page_sku())

    def test_load_starts_after_the_preload_without_an_early_tag(self):
        self.insert()
        self.answer_poll(self.NO_TAG)
        self.gcode.run_script.assert_not_called()
        self.report((PRELOAD_ERROR, IDENTIFIED))
        self.answer_tag_requests(self.TAG)
        self.assertEqual(self.gcode.run_script.call_args_list, [self.LOAD])
        self.gcode.respond_raw.assert_not_called()

    def reinsert(self, firmware, clear_reply=b""):
        """Load a spool, then remove it and insert another."""
        self.insert()
        if firmware is not None:
            self.ace._store_firmware(
                self.ace, protocol._decode_info(message(1, firmware)))
        self.answer_poll(self.TAG)
        self.gcode.run_script.reset_mock()
        self.channel.channel_state[0] = "wait_insert"
        self.report((READY, EMPTY))
        self.run_callbacks()
        requests = self.sent()
        for request, callback in zip(requests, self.callbacks):
            if request[0] == "clear_tag_cache":
                callback(self.ace,
                         protocol._decode_filament_info(clear_reply))
        self.reactor.now += 1
        self.report((PRELOADING, IDENTIFYING))
        return requests

    def test_tag_of_the_last_spool_is_not_loaded(self):
        requests = self.reinsert(b"V1.1.31")
        self.assertNotIn(("clear_tag_cache", 0), requests)
        # The ACE reports the tag of the removed spool early in the preload
        self.answer_poll(self.TAG)
        self.gcode.run_script.assert_not_called()
        self.assertIsNone(self.page_sku())
        # A tag that differs is the new spool's
        self.reactor.now += 1
        self.answer_poll(protocol._decode_filament_info(
            message(3, b"A00-R0") + message(4, b"PLA Basic")))
        self.assertEqual(self.gcode.run_script.call_args_list, [self.LOAD])

    def test_ace2_open_forgets_the_tag_of_an_empty_slot(self):
        requests = self.reinsert(b"V1.1.63O")
        self.assertIn(("clear_tag_cache", 0), requests)
        # So the same spool inserted again is loaded early
        self.answer_poll(self.TAG)
        self.assertEqual(self.gcode.run_script.call_args_list, [self.LOAD])
        cmd, payload, _ = protocol.encode_v1_request(
            {"method": "clear_tag_cache", "params": {"index": 2}})
        self.assertEqual((cmd, payload),
                         (68, protocol.pb_uint32(1, 0x81080200)))

    def test_other_firmware_rejects_the_clear_once(self):
        # Before the ACE reports its version
        requests = self.reinsert(None, protocol.pb_uint32(12, 1))
        self.assertIn(("clear_tag_cache", 0), requests)
        self.answer_poll(self.TAG)
        self.gcode.run_script.assert_not_called()
        self.report((READY, EMPTY))
        self.assertNotIn(("clear_tag_cache", 0), self.sent())

    def test_no_load_during_a_print(self):
        self.insert()
        self.start_print()
        self.answer_poll(self.TAG)
        self.filament_detect._filament_info_update.assert_called()
        self.gcode.run_script.assert_not_called()
        self.assertEqual(self.channel.channel_state[0], "wait_insert")
        self.report((PRELOAD_ERROR, IDENTIFIED))
        self.answer_tag_requests(self.TAG)
        self.gcode.run_script.assert_not_called()
        self.gcode.respond_raw.assert_called()

    def test_preload_is_stopped_before_feeding(self):
        self.insert()
        self.answer_poll(self.TAG)
        machine = self.objects["machine_state_manager"] = mock.MagicMock()
        machine.get_status.return_value = {"action_code": "IDLE"}
        self.tick()
        machine.get_status.return_value = {"action_code": "AUTO_LOADING"}
        self.channel.channel_state[0] = "load_feeding"

        def moves():
            return [request for request in self.sent()
                    if request[1] == 0 and request[0] != "get_filament_info"]
        moves()
        self.tick()
        self.assertEqual(moves(), [("stop_feed_filament", 0)])
        self.tick(5.5)
        self.assertEqual(moves(), [("stop_feed_filament", 0)])
        self.report((PRELOAD_ERROR, IDENTIFIED))
        self.run_callbacks()
        moves()
        self.tick()
        self.assertEqual(moves(), [("feed_filament", 0)])


class SeatPressTest(AceTestCase):
    def press(self, slot_status, **options):
        self.make_ace(**options)
        self.report((slot_status, IDENTIFIED))
        self.ace.seat_press(0)
        requests = []
        while not self.ace._queue.empty():
            request = self.ace._queue.get()[0]
            requests.append((request["method"], request["params"]))
        moves = [call.args[0] for call in
                 self.gcode.run_script_from_command.call_args_list]
        return requests, moves

    def test_ace_feeds_while_the_extruder_turns(self):
        requests, moves = self.press(FEEDING)
        self.assertEqual(requests, [
            ("feed_filament", {"index": 0, "length": 20, "speed": 20}),
            ("stop_feed_filament", {"index": 0})])
        self.assertEqual(moves, ["M83\nG1 E20 F300"])
        # The ACE already stopped at resistance
        requests, moves = self.press(READY)
        self.assertEqual([method for method, _ in requests], ["feed_filament"])
        # Turned off
        self.assertEqual(self.press(FEEDING, seat_press_length=0), ([], []))


class FakePort:
    """A serial port with an ACE 2 behind it."""
    online = True
    answers = True
    refusals = 0
    log = []
    threads = set()

    def __init__(self, port, baudrate, timeout):
        self.alive = True
        self.rx = bytearray()
        self.opened = (port, baudrate)
        FakePort.current = self

    def isOpen(self):
        return True

    def close(self):
        self.alive = False

    def flush(self):
        pass

    def reset_input_buffer(self):
        self.rx.clear()

    def check(self):
        if not self.alive:
            raise OSError(5, "Input/output error")

    @property
    def in_waiting(self):
        self.check()
        return len(self.rx)

    def read(self, count):
        self.check()
        data = bytes(self.rx[:count])
        del self.rx[:count]
        return data

    def write(self, data):
        self.check()
        cls = FakePort
        cls.threads.add(threading.current_thread())
        if not cls.answers:
            return
        # flags, sequence number (2), command, length, payload
        head, cmd = data[2:6], data[5]
        cls.log.append(cmd)
        payload = b""
        if cmd == protocol.CMD_GET_STATUS:
            payload = status_payload(READY)
        elif cmd == protocol.CMD_FEED_OR_ROLLBACK and cls.refusals:
            cls.refusals -= 1
            payload = protocol.pb_uint32(1, 2)
        elif cmd == protocol.CMD_GET_INFO:
            payload = message(1, b"V1.1.63O") + message(2, b"V1.0.2")
        elif cmd == protocol.CMD_DISCOVER_DEVICE:
            payload = b"".join(protocol.pb_uint32(i, i) for i in (1, 2, 3))
        body = (bytes([head[0] | protocol.FLAG_RESPONSE]) + head[1:]
                + bytes([len(payload)]) + payload)
        crc = protocol.crc16_kermit(body)
        self.rx += (protocol.PREAMBLE + body
                    + bytes([crc & 0xFF, crc >> 8, protocol.END_MARKER]))


class ConnectionTest(AceTestCase):
    def setUp(self):
        super().setUp()
        FakePort.log, FakePort.threads = [], set()
        FakePort.answers, FakePort.refusals = True, 0
        patch = mock.patch.object(ace_device.serial, "Serial", FakePort)
        patch.start()
        self.addCleanup(patch.stop)

    def connect(self, **options):
        self.make_ace(**options)
        self.ace._connected = False
        self.reactor.real_time = True
        return self.ace

    def attempt(self):
        with mock.patch.object(ace_device.threading, "Thread"):
            self.ace._attempt_connection()
        return self.ace._connected and FakePort.current.opened

    def test_ace_plugged_in_after_startup(self):
        for version in ("auto", "ace2"):
            with self.subTest(version=version):
                self.devices = []
                self.connect(device_version=version, serial=ACE1)
                self.assertFalse(self.attempt())
                self.devices = [ACE2]
                self.assertEqual(self.attempt(), (ACE2, 230400))
                self.assertEqual(self.ace.max_dryer_temp, 65)

    def test_device_choice(self):
        other = ACE2.replace("TEST", "AAAA")
        for options, devices, expected in (
                ({}, [ACE1, ACE2], (ACE1, 115200)),
                ({"device_version": "ace2"}, [ACE1, ACE2], (ACE2, 230400)),
                ({"serial": ACE2}, [other, ACE2], (ACE2, 230400)),
                ({"serial": "/dev/ttyUSB0", "device_version": "ace2"},
                 [other, "/dev/ttyUSB0"], ("/dev/ttyUSB0", 230400))):
            with self.subTest(options=options):
                self.devices = devices
                self.connect(**options)
                self.assertEqual(self.attempt(), expected)

    def test_reconnect_drops_old_movements_only(self):
        self.connect()
        for method in ("feed_filament", "stop_feed_assist", "unwind_filament",
                       "start_feed_assist", "stop_feed_filament", "drying"):
            self.ace.send_request({"method": method, "params": {}}, None)
        self.attempt()
        self.assertEqual([method for method, _ in self.sent()], [
            "stop_feed_assist", "stop_feed_filament", "set_feed_check"])

    def run_reactor(self, until, timeout):
        """Run the timers in real time. Return the seconds until `until`."""
        start = time.monotonic()
        while not until():
            now = time.monotonic()
            self.assertLess(now - start, timeout, "timed out")
            if now >= self.next_check:
                self.next_check = self.ace._connection_timer(now)
            for timer in self.reactor.timers:
                timer(now)
            self.ace._assist_loop_eval(now)
            self.longest_call = max(self.longest_call, time.monotonic() - now)
            time.sleep(0.05)
        return time.monotonic() - start

    def test_ace_restart_during_a_print(self):
        self.connect()
        self.next_check, self.longest_call = 0., 0.
        self.start_print()
        self.velocity = 5.
        feeds = lambda: FakePort.log.count(protocol.CMD_FEED_OR_ROLLBACK)
        self.run_reactor(lambda: feeds() == 1, 4)

        self.devices = []
        FakePort.current.alive = False
        self.run_reactor(lambda: not self.ace._connected, 1)

        # The port is back before the ACE answers, then it refuses one start
        FakePort.log, FakePort.answers, FakePort.refusals = [], False, 1
        self.devices = [ACE2]
        self.run_reactor(lambda: self.ace._connected, 1.5)
        with contextlib.suppress(AssertionError):
            self.run_reactor(lambda: False, 1.5)
        FakePort.answers = True
        self.run_reactor(lambda: feeds() == 2, 6)
        self.assertIn(protocol.CMD_SET_FEED_CHECK, FakePort.log)
        # Asked again after the reconnect
        self.assertIn(protocol.CMD_GET_INFO, FakePort.log)
        self.assertEqual(self.ace._firmware, "V1.1.63O")
        self.assertEqual(self.reactor.timers, [self.ace._main_eval])
        self.assertNotIn(threading.current_thread(), FakePort.threads)
        self.assertLess(self.longest_call, 0.2)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    unittest.main()
