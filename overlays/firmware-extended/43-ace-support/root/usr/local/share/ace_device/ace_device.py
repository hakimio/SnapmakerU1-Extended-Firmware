# https://github.com/DnG-Crafts/U1-Ace
import serial, threading, time, logging, json, struct, queue, traceback, glob, copy, random, configparser, os, re
from datetime import datetime
from . import filament_protocol
from . import ace2_protocol

ACE1_GLOB = '/dev/serial/by-id/usb-ANYCUBIC*'
ACE2_GLOB = '/dev/serial/by-id/usb-1a86_USB_Single_Serial_*'
ACE1_DEFAULT_SERIAL = '/dev/serial/by-id/usb-ANYCUBIC_ACE_1-if00'

# Slot status strings the v2 backend emits for hard error codes
# (FEED_ERROR / ROLLBACK_ERROR / PRELOAD_ERROR / STUCK_ERROR /
# TANGLED_ERROR / MOTOR_ERROR). 'error' is kept as a generic catch-all.
# assist_error is intentionally excluded: it is a transient ACE watchdog
# timeout handled by _handle_assist_error (log + re-arm, no print abort).
ACE_ERROR_STATUSES = {
    'feed_error', 'rollback_error', 'preload_error',
    'stuck', 'tangled', 'motor_error', 'error',
}

# Slot statuses that are mutually exclusive with FEED_ASSIST / UNWIND_ASSIST
# mode. If the device reports one of these while our _assist_active_slots
# claims the slot is still assisting, our local state is stale and must be
# cleared so the watchdog can re-arm.
_STATES_INCOMPATIBLE_WITH_ASSIST = {
    'ready', 'feeding', 'unwinding', 'preload', 'empty',
}


# The highest dryer temperature of each model
ACE1_MAX_DRYER_TEMP = 55
ACE2_MAX_DRYER_TEMP = 65

# No status report for this long counts as a lost ACE in get_status().
ACE_REPORT_TIMEOUT = 10.0

# How often to check for a lost connection and to look for the ACE
CONNECTION_CHECK_INTERVAL = 1.0

# Seconds to wait for the ACE 2 to answer after the port is opened
HANDSHAKE_TIMEOUT = 5.0

# Requests that are still sent after a reconnect. The ACE may have kept
# running if only the connection was lost.
STOP_METHODS = {'stop_feed_filament', 'stop_feed_assist', 'drying_stop'}

# How often to ask the ACE 2 for its firmware version, 5 s apart
INFO_REQUESTS = 5

# Seconds before start_feed_assist is sent to the ACE 2 again
ASSIST_RETRY_DELAY = 2.0    # after a refusal
ASSIST_REPLY_TIMEOUT = 4.0  # without an answer

# Dryer states of both protocols in which the dryer is off.
# Seat press before the load extrudes, see seat_press
SEAT_PRESS_SPEED = 20.    # ACE feed, mm/s
SEAT_PRESS_EXTRUDE_RATE = 300  # extruder, mm/min

DRYER_OFF_STATUSES = {'stop', 'free', 'stopping', 'ptc_error', 'ntc_error'}


def _parse_ace2_tag(sku, f_type):
    """Return the vendor, type and subtype of a tag read by the ACE 2.

    The ACE 2 does not report the brand. The product code does not tell it
    either: tags of other brands need an Anycubic code such as AHPLBK-101 to
    be accepted, and modified ACE 2 firmware reports the codes of other
    brands, such as A19-W00 on a Bambu Lab spool. The tag format gives a
    rough brand, which only the web page shows. The type can include the
    subtype, such as "PLA Matte".
    """
    f_type, _, subtype = f_type.strip().partition(' ')
    if f_type.endswith('+'):
        f_type, subtype = f_type[:-1], ('Plus ' + subtype).strip()
    if not sku or any(c.isdigit() for c in sku):
        sku = 'Generic'
    return sku, f_type, subtype.strip()


def _tag_key(tag):
    """What tells two tags apart, from a get_filament_info result."""
    return (tag.get('format'), tag.get('sku'), tag.get('type'),
            tuple(tag.get('color') or ()))


def _guess_version_from_path(path):
    if not path:
        return None
    if 'ANYCUBIC' in path:
        return 'ace1'
    if '1a86' in path or 'wch' in path.lower():
        return 'ace2'
    return None


class AceDevice:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.printer.add_object('ace_device', self)
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object('gcode')

        # device_version: 'auto' | 'ace1' | 'ace2'. Auto picks whichever
        # of the two USB IDs actually shows up under /dev/serial/by-id.
        self.device_version = config.get('device_version', 'auto').lower()
        if self.device_version not in ('auto', 'ace1', 'ace2'):
            logging.warning("ACE: invalid device_version '%s', using auto",
                            self.device_version)
            self.device_version = 'auto'

        self.configured_serial = config.get('serial', ACE1_DEFAULT_SERIAL)
        self.configured_baud = config.getint('baud', 115200)
        self._read_dryer_limits(config)

        self.serial_name = None
        path, version = self._find_device()
        if path is None:
            logging.warning("ACE: no ACE found, waiting for it")
            path = self.configured_serial
            version = (self.device_version if self.device_version != 'auto'
                       else _guess_version_from_path(path) or 'ace1')
        self._set_device(path, version)
        self.feed_speed = config.getint('feed_speed', 90)
        self.load_speed = config.getint('load_speed', 100)
        self.retract_speed = config.getint('retract_speed', 100)
        self.feed_check_len = config.getint('feed_check_len', 100)
        self.feed_check_error_len = config.getint('feed_check_error_len', 90)
        if max(self.feed_check_len, self.feed_check_error_len) > 255:
            logging.warning("ACE: the ACE 2 feed check lengths are limited "
                            "to 255 mm")
        self.enable_feed_assist = config.getboolean('enable_feed_assist', True)
        # Direction-confirmation window: how long the opposite direction
        # must be sustained before we actually flip mode. Brief slicer
        # retracts (typically 50-250 ms) get filtered out and never
        # generate stop+start packets; only sustained reversals (real
        # unloads, manual long retracts) commit. The pending switch
        # is cleared if velocity returns to the original direction
        # before the window elapses.
        self.assist_mode_confirm_time = config.getfloat(
            'assist_mode_confirm_time', 1.0)
        self.assist_verbose_logging = config.getboolean(
            'assist_verbose_logging', False)
        # Stop feed assist after this many seconds without any commanded
        # extrusion. The watchdog re-arms it the moment the next move pushes
        # E forward, so this only matters between prints / during long pauses.
        # Stop assist this many seconds after live_extruder_velocity drops
        # below the threshold. ACE 2 emits ASSIST_ERROR ~1 s after the
        # toolhead stops pulling -- the motor keeps pushing filament into
        # the tube until it buckles -- so we have to stop assist faster
        # than that. 3 s is a balance: short enough to disarm before the
        # device errors, long enough to span typical layer-change pauses.
        self.feed_assist_idle_timeout = config.getfloat(
            'feed_assist_idle_timeout', 5.0)
        self.enable_feeder_mode = config.getboolean('enable_feeder_mode', False)
        self.disable_u1_rfid = config.getboolean('disable_u1_rfid', False)
        self.force_generic = config.getboolean('force_generic', False)
        self.auto_load_on_insert = config.getboolean(
            'auto_load_on_insert', True)
        self.seat_press_length = config.getint(
            'seat_press_length', 20, minval=0, maxval=100)
        

        
        self.feed_lengths = [
            config.getint('feed_length_slot1', 1000),
            config.getint('feed_length_slot2', 1000),
            config.getint('feed_length_slot3', 1000),
            config.getint('feed_length_slot4', 1000)
        ]

        self.load_lengths = [
            config.getint('load_length_slot1', 850),
            config.getint('load_length_slot2', 850),
            config.getint('load_length_slot3', 850),
            config.getint('load_length_slot4', 850)
        ]

        self.retract_lengths = [
            config.getint('retract_length_slot1', 3000),
            config.getint('retract_length_slot2', 3000),
            config.getint('retract_length_slot3', 3000),
            config.getint('retract_length_slot4', 3000)
        ]


        self._connected = False
        self._connect_error = None
        self._serial = None
        self.main_timer = None
        self._request_id = 0
        self._queue = queue.Queue()
        self._callback_map = {}
        # v2 transport state (ACE 2 Pro)
        self._v2_seq = 0
        self._v2_callback_map = {}   # seq -> (callback, response_decoder)
        self._info = {}
        self._feed_assist_index = -1
        self._last_filament_data = [("", "", [0, 0, 0])] * 4 
        self._virtual_uids = [[0]*7 for _ in range(4)]
        self._initialized = False
        self.port_sensor_hit = [False, False, False, False]
        self._last_filament_status = ['empty', 'empty', 'empty', 'empty']
        self._active_feeds = set()
        self._feed_start_times = {}
        self._timeout_threshold = 60.0
        self.auto_feed_step = [0, 0, 0, 0]
        self.feed_sent = [False, False, False, False]
        self._last_active_tool = None
        self._last_active_index = -1
        self._printing = False
        self._pending_start_index = -1
        self._next_cmd_time = 0
        # _assist_active_slots tracks which slots we have commanded into
        # FEED_ASSIST or UNWIND_ASSIST mode. The motion_report-driven
        # _assist_loop_eval uses it to avoid re-issuing start_*_assist on
        # every tick.
        self._assist_active_slots = set()
        # Per-slot assist mode tracking. 'feed' = FEED_ASSIST (mode 2),
        # 'unwind' = UNWIND_ASSIST (mode 3).
        self._assist_mode_per_slot = {}    # slot -> 'feed' | 'unwind'
        # Pending mode-switch confirmation: slot -> {'target', 'since'}.
        # Populated when _ensure_assist_mode wants to flip; only commits
        # the flip after the new direction has been sustained for
        # assist_mode_confirm_time seconds. Cleared when the slot's
        # observed direction returns to the current mode (e.g. after a
        # slicer retract un-retracts) or when assist is stopped.
        self._pending_mode_switch = {}
        # Per-slot idle-tracking: slot -> last eventtime we observed extruder
        # motion above the velocity threshold. After feed_assist_idle_timeout
        # seconds of quiet on a slot, _assist_loop_eval stops its assist.
        self._last_extrusion_times = {}
        # ACE 2: slot -> time to send start_feed_assist again. Removed when
        # the ACE confirms the start.
        self._assist_retry_at = {}
        # Slots that currently have a single long ROLLBACK in flight. Cleared
        # by _handle_status_update when the slot transitions to empty/ready.
        self._retract_in_progress = set()
        self._feed_states_restored = False
        # Data for get_status()
        self._info_time = None
        self._temps = {}
        self._next_temp_poll = 0.
        self._slot_filament = [None] * 4
        self._next_filament_poll = [0.] * 4
        self._dryer_error = None
        # Loading a newly inserted spool, see _start_auto_load
        self._insert_tag_wait = set()
        self._next_insert_poll = [0.] * 4
        self._loading_on_insert = [False] * 4
        self._feed_after_preload = {}
        # Tags read by Ace Mod, kept while the slot holds filament. The ACE
        # forgets a tag when Ace Mod stops its preload.
        self._tags_path = os.path.join(
            self.printer.get_snapmaker_config_dir(), 'ace_tags.json')
        self._saved_tags = self._load_tags()
        # Slots whose tag was not identified when the preload finished
        self._unread_tags = set()
        # The last tag the ACE reported for each slot. The ACE keeps it after
        # the spool is removed, and reports it early in the next preload.
        self._last_ace_tag = {i: _tag_key(tag)
                              for i, tag in self._saved_tags.items()}
        self._stale_tag_seen = set()
        # ACE2-Open firmware can clear that tag, see _clear_tag_cache
        self._firmware = None
        self._info_requests = 0
        self._next_info_poll = 0.
        self._can_clear_tag_cache = True
        self._tag_cache_cleared = [False] * 4

        self.printer.register_event_handler('klippy:ready', self._handle_ready)
        self.printer.register_event_handler('klippy:disconnect', self._handle_disconnect)
        self.printer.register_event_handler("filament_feed:port", self._feed_handler)
        self.printer.register_event_handler('print_stats:start', self._handle_start_print_job)
        self.printer.register_event_handler('print_stats:stop', self._handle_stop_print_job)
        self.printer.register_event_handler('idle_timeout:idle', self._handle_not_printing)
 
        self.gcode.register_command('ACE_START_DRYING', self.cmd_ACE_START_DRYING)
        self.gcode.register_command('ACE_STOP_DRYING', self.cmd_ACE_STOP_DRYING)
        self.gcode.register_command('ACE_GET_TEMP', self.cmd_ACE_GET_TEMP)
        self.gcode.register_command('ACE_GET_STATUS', self.cmd_ACE_GET_STATUS)
        self.gcode.register_command('SET_FILAMENT_CONFIG', self.cmd_SET_FILAMENT_CONFIG)


    def _find_device(self):
        """Return the port and the version of the ACE, or None, None.

        Runs on every connection attempt, so the ACE can be plugged in or
        switched on after Klipper has started.
        """
        wanted = self.device_version
        guess = _guess_version_from_path(self.configured_serial)
        if (os.path.exists(self.configured_serial)
                and (wanted == 'auto' or guess in (None, wanted))):
            return (self.configured_serial,
                    wanted if wanted != 'auto' else guess or 'ace1')
        for version, pattern in (('ace1', ACE1_GLOB), ('ace2', ACE2_GLOB)):
            if wanted not in ('auto', version):
                continue
            devices = sorted(glob.glob(pattern))
            if self.serial_name in devices:
                return self.serial_name, version
            if devices:
                return devices[0], version
        return None, None


    def _set_device(self, path, version):
        self.serial_name = path
        self._is_v2 = version == 'ace2'
        logging.info("ACE: using %s on %s",
                     'ACE 2 Pro' if self._is_v2 else 'ACE 1 Pro', path)
        # Honor the configured baud, but replace the ACE 1 default for an
        # ACE 2 so existing configs keep working.
        self.baud = self.configured_baud
        if self._is_v2 and self.baud == 115200:
            self.baud = 230400
        self.max_dryer_temp = self._get_max_dryer_temp()


    def _read_dryer_limits(self, config):
        limit = config.getint('max_dryer_temperature', ACE1_MAX_DRYER_TEMP)
        # Older configs set 55 for both models. Keep any other value.
        limit_v2 = (ACE2_MAX_DRYER_TEMP if limit == ACE1_MAX_DRYER_TEMP
                    else limit)
        # Klipper rejects options that are not read, so read it for the ACE 1 too
        limit_v2 = config.getint('max_dryer_temperature_ace2', limit_v2)
        self._dryer_limits = (limit, limit_v2)


    def _get_max_dryer_temp(self):
        limit, limit_v2 = self._dryer_limits
        model_limit = ACE1_MAX_DRYER_TEMP
        if self._is_v2:
            limit, model_limit = limit_v2, ACE2_MAX_DRYER_TEMP
        if limit > model_limit:
            logging.warning("ACE: lowering the dryer limit from %d to %d",
                            limit, model_limit)
        return min(limit, model_limit)


    def feeder_mode(self):
        return self.enable_feeder_mode

    def feed_assist(self):
        return self.enable_feed_assist

    def disable_rfid(self):
        return self.disable_u1_rfid


    def check_rfid_status(self):
        config = configparser.ConfigParser()
        try:
            config.read('/oem/printer_data/config/extended/extended2.cfg')
            rfid_value = config.get('components', 'rfid', fallback=None)
            if rfid_value == "openrfid-generic":
                return True
            else:
                return False
        except Exception:
            return False


    def _handle_start_print_job(self):
        logging.info("ACE: Print job started.")
        self._printing = True
        self._last_active_index = -1
        self._last_active_tool = None
        # Reset velocity-loop idle tracking so the new job starts fresh.
        self._last_extrusion_times.clear()



    def _handle_not_printing(self, _eventtime):
        logging.info("ACE: Printer is now IDLE/Ready.")
        self._printing = False
        if self._last_active_index != -1 and self.enable_feed_assist:
            for i in range(4):
                self._stop_feed_assist(i, why='printer_idle')
        self._last_active_index = -1
        self._last_active_tool = None
 

    def _handle_stop_print_job(self):
        logging.info("ACE: Print job stopped/completed.")
        self._printing = False
        if self._last_active_index != -1 and self.enable_feed_assist:
            for i in range(4):
                self._stop_feed_assist(i, why='print_stopped')
        self._last_active_index = -1
        self._last_active_tool = None


    # ---- Assist helpers (always log; callback surfaces device ack/err) ----

    def _assist_log_cb(self, label, idx):
        def _cb(_ace_ref, resp):
            if not resp:
                return
            code = resp.get('code')
            if code:
                logging.warning(
                    "ACE: %s slot=%d FAILED code=%s msg=%s",
                    label, idx, code, resp.get('msg', ''))
            else:
                logging.info("ACE: %s slot=%d ack", label, idx)
        return _cb

    def _start_feed_assist(self, idx, why=''):
        logging.info("ACE: -> start_feed_assist slot=%d (%s)", idx, why)
        self._assist_active_slots.add(idx)
        self._assist_mode_per_slot[idx] = 'feed'
        if self._is_v2:
            self._assist_retry_at[idx] = (
                self.reactor.monotonic() + ASSIST_REPLY_TIMEOUT)
        def _cb(_ace_ref, resp):
            if not resp:
                return
            code = resp.get('code')
            if code:
                logging.warning(
                    "ACE: start_feed_assist slot=%d FAILED code=%s msg=%s",
                    idx, code, resp.get('msg', ''))
                if idx in self._assist_retry_at:
                    self._assist_retry_at[idx] = (
                        self.reactor.monotonic() + ASSIST_RETRY_DELAY)
            else:
                self._assist_retry_at.pop(idx, None)
                logging.info("ACE: start_feed_assist slot=%d ack", idx)
        self.send_request(
            request={'method': 'start_feed_assist', 'params': {'index': idx}},
            callback=_cb)

    def _stop_feed_assist(self, idx, why=''):
        logging.info("ACE: -> stop_feed_assist slot=%d (%s)", idx, why)
        self._clear_assist_tracking(idx)
        self.send_request(
            request={'method': 'stop_feed_assist', 'params': {'index': idx}},
            callback=self._assist_log_cb('stop_feed_assist', idx))


    def _clear_assist_tracking(self, idx):
        """Drop local feed-assist bookkeeping for a slot without issuing
        another stop_feed_assist on the wire. Use this when something we
        already sent -- stop_feed_filament, feed_filament, unwind_filament,
        or an observed device-side mode change -- has implicitly cancelled
        assist mode for the slot. stop_feed_filament and stop_feed_assist
        share the same CMD_STOP_FEED_OR_ROLLBACK opcode, so any
        stop_feed_filament also stops assist on the device."""
        self._assist_active_slots.discard(idx)
        self._assist_mode_per_slot.pop(idx, None)
        self._pending_mode_switch.pop(idx, None)
        self._last_extrusion_times.pop(idx, None)
        self._assist_retry_at.pop(idx, None)


    def _start_unwind_assist(self, idx, why=''):
        logging.info("ACE: -> start_unwind_assist slot=%d (%s)", idx, why)
        self._assist_active_slots.add(idx)
        self._assist_mode_per_slot[idx] = 'unwind'
        self._assist_retry_at.pop(idx, None)
        def _cb(_ace_ref, resp):
            if not resp:
                return
            code = resp.get('code')
            if code:
                logging.warning(
                    "ACE: unwind_assist slot=%d FAILED code=%s msg=%s",
                    idx, code, resp.get('msg', ''))
            else:
                logging.info("ACE: unwind_assist slot=%d ack", idx)
        self.send_request(
            request={'method': 'unwind_assist', 'params': {'index': idx}},
            callback=_cb)


    def _resolve_active_extruder_index(self, eventtime):
        """Best-effort: figure out which extruder index (0-3) is active."""
        toolhead = self.printer.lookup_object('toolhead', None)
        if toolhead is None:
            return None
        try:
            active_name = toolhead.get_status(eventtime).get('extruder', '')
        except Exception:
            return None
        if not active_name or not active_name.startswith('extruder'):
            return None
        suffix = active_name[8:]
        if suffix == '':
            return 0
        if suffix.isdigit():
            return int(suffix)
        return None


    # Below this absolute velocity (mm/s) we treat motion_report as
    # "not moving". Anything below is floating-point noise / pressure-
    # advance trail-off rather than a real extrusion command. The
    # watchdog will not arm or update the loop's last-extrusion time
    # for sub-threshold velocities.
    _VELOCITY_IDLE_THRESHOLD = 0.001


    # filament_feed stages that count as "in-flight load/unload activity"
    # for the per-slot _filament_feed_active() check. Anything starting
    # with these prefixes AND not ending in _finish/_fail is active.
    _FF_ACTIVE_PREFIXES = ('load_', 'unload_', 'preload_', 'manual_sta_')


    def _filament_feed_active(self, idx=None):
        """True if filament_feed has an in-progress load / unload /
        preload / manual operation.

        When ``idx`` is None, returns True if ANY channel is active.
        When ``idx`` is a slot index (0-3), returns True only if the
        channel mapped to that extruder is active. The per-slot form
        is used by the idle-timeout check so that, e.g., a transient
        port-sensor blip on slot 2 doesn't prevent the timeout from
        stopping a stale assist on slot 1.

        Terminal stages (*_finish, *_fail) and idle stages (none,
        inited, wait_insert, test) do NOT count as active.
        """
        fd = self.printer.lookup_object('filament_detect', None)
        if fd is None:
            return False
        feed_objs = getattr(fd, 'filament_feed_objects', None) or []
        for _, f_obj in feed_objs:
            states = getattr(f_obj, 'channel_state', None) or []
            ch_count = len(states)
            for ch in range(ch_count):
                try:
                    if (idx is not None
                            and f_obj.filament_ch[ch] != idx):
                        continue
                    stage_str = str(states[ch])
                except Exception:
                    continue
                if not any(stage_str.startswith(p)
                           for p in self._FF_ACTIVE_PREFIXES):
                    continue
                if (stage_str.endswith('_finish')
                        or stage_str.endswith('_fail')):
                    continue
                return True
        return False


    def _calc_crc(self, buffer):
        _crc = 0xffff
        for byte in buffer:
            data = byte
            data ^= _crc & 0xff
            data ^= (data & 0x0f) << 4
            _crc = ((data << 8) | (_crc >> 8)) ^ (data >> 4) ^ (data << 3)
        return _crc & 0xffff


    def _send_request(self, request):
        if not self._connected or not self._serial:
            return
        try:
            payload = json.dumps(request).encode('utf-8')
            data = b"\xFF\xAA" + struct.pack('@H', len(payload)) + payload + \
                   struct.pack('@H', self._calc_crc(payload)) + b"\xFE"
            self._serial.write(data)
        except Exception as e:
            logging.error("ACE: Serial write failed, disconnecting: %s" % str(e))
            self._connected = False


    def _next_v2_seq(self):
        self._v2_seq = (self._v2_seq % 0xFFFE) + 1
        return self._v2_seq


    def _send_request_v2(self, request, callback):
        """Send a v1-style request through the ACE 2 Pro protobuf transport.

        The callback, if set, receives a v1-shaped response dict so that
        code paths shared with ACE 1 (e.g. _handle_status_update, the drying
        callbacks, set_slot_rfid_info) do not need to change.
        """
        if not self._connected or not self._serial:
            return
        encoded = ace2_protocol.encode_v1_request(request)
        if encoded is None:
            return
        cmd, payload, decoder = encoded
        seq = self._next_v2_seq()
        self._v2_callback_map[seq] = (callback, decoder)
        # Hex-dump every feed/assist command so we can see exactly what hits
        # the wire when something goes wrong. Status polls are skipped to
        # avoid drowning the log.
        if cmd in (ace2_protocol.CMD_FEED_OR_ROLLBACK,
                   ace2_protocol.CMD_STOP_FEED_OR_ROLLBACK):
            logging.info(
                "ACE2: tx cmd=0x%02X seq=%d method=%s params=%s payload=%s",
                cmd, seq, request.get('method'), request.get('params'),
                payload.hex() or '<empty>')
        try:
            self._serial.write(
                ace2_protocol.build_packet(cmd, payload, seq=seq))
        except Exception as e:
            logging.error("ACE: v2 serial write failed, disconnecting: %s",
                          str(e))
            self._v2_callback_map.pop(seq, None)
            self._connected = False


    def _v2_handshake(self, port):
        """Optional ACE 2 Pro discover + assign-device-id before polling.

        The ACE 2 Pro happily answers status requests without assignment in
        single-unit setups, but the official driver always discovers +
        assigns device id 1 first, so we mirror that to stay on the
        well-tested path. Failures here are non-fatal.
        """
        try:
            port.reset_input_buffer()
            buf = bytearray()
            # After a restart of the ACE the port can be back before the ACE
            # answers, and it would miss the settings sent after this.
            deadline = time.monotonic() + HANDSHAKE_TIMEOUT
            next_try = 0.
            uids = None
            while time.monotonic() < deadline and uids is None:
                if time.monotonic() >= next_try:
                    next_try = time.monotonic() + 1.0
                    port.write(ace2_protocol.build_discover_packet(seq=1))
                    port.flush()
                n = port.in_waiting
                if n:
                    buf.extend(port.read(n))
                    packets, buf = ace2_protocol.parse_stream(buf)
                    for p in packets:
                        if (p['is_resp']
                                and p['cmd'] == ace2_protocol.CMD_DISCOVER_DEVICE
                                and p['payload']):
                            uids = ace2_protocol.parse_discover_response(
                                p['payload'])
                            break
                else:
                    time.sleep(0.02)
            if uids is not None:
                logging.info(
                    "ACE: ACE 2 discovered uid 0x%08X-0x%08X-0x%08X",
                    uids[0], uids[1], uids[2])
                port.write(ace2_protocol.build_assign_id_packet(
                    uids[0], uids[1], uids[2], dev_id=1, seq=2))
                port.flush()
                time.sleep(0.2)
            else:
                logging.info(
                    "ACE: no ACE 2 discover response; proceeding anyway")
            port.reset_input_buffer()
        except Exception as e:
            logging.warning("ACE: v2 handshake failed (continuing): %s", e)


    def send_request(self, request, callback):
        if callback is None:
            callback = self._refusal_log_cb(request)
        self._queue.put([request, callback])


    def _refusal_log_cb(self, request):
        def _cb(_ace_ref, resp):
            if resp and resp.get('code'):
                logging.warning(
                    "ACE: %s %s FAILED code=%s msg=%s", request.get('method'),
                    request.get('params'), resp['code'], resp.get('msg', ''))
        return _cb


    def _handle_ready(self):
        self.connection_timer = self.reactor.register_timer(
            self._connection_timer, self.reactor.NOW)
        logging.info("ACE: Connection monitor started")
        # Velocity-driven assist control loop.
        self._assist_loop_timer = self.reactor.register_timer(
            self._assist_loop_eval, self.reactor.NOW)


    def _get_extruder_velocity(self):
        """Return current commanded extruder velocity in mm/s.

        Sourced from motion_report's live_extruder_velocity, which is the
        instantaneous interpolated rate including pressure advance and any
        other extruder-axis modifiers. Sign is meaningful: positive =
        extrusion, negative = retract. Returns 0.0 if motion_report is
        unavailable or raises.
        """
        motion_report = self.printer.lookup_object('motion_report', None)
        if motion_report is None:
            return 0.0
        try:
            status = motion_report.get_status(self.reactor.monotonic())
        except Exception as e:
            logging.error("ACE: motion_report.get_status failed: %s", e)
            return 0.0
        v = status.get('live_extruder_velocity', 0.0)
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0


    def _assist_loop_eval(self, eventtime):
        """Velocity-driven feed-assist control loop.

        Each tick:
          1. Read motion_report.live_extruder_velocity (signed mm/s).
          2. Resolve the active extruder slot.
          3. Decide target mode (feed when v>0, unwind when v<0); below
             the velocity threshold we leave assist alone and stop it
             after feed_assist_idle_timeout.
          4. Make sure the slot is in the target mode (with throttle so
             slicer retracts don't flip the mode every segment).
        """
        if not self._connected or not self.enable_feed_assist:
            return eventtime + 0.25

        velocity = self._get_extruder_velocity()
        abs_vel = abs(velocity)
        idx = self._resolve_active_extruder_index(eventtime)

        if idx is None or idx < 0 or idx > 3:
            return eventtime + 0.25

        # Per-slot idle timeout: check every tick so each slot times out on
        # its own clock regardless of which extruder is currently active.
        for s in list(self._assist_active_slots):
            last_t = self._last_extrusion_times.get(s, 0.0)
            if (not self._printing and last_t > 0
                    and eventtime - last_t > self.feed_assist_idle_timeout
                    and not self._filament_feed_active(s)):
                self._stop_feed_assist(
                    s, why='no_extrusion_%ds' % int(self.feed_assist_idle_timeout))

        if abs_vel < self._VELOCITY_IDLE_THRESHOLD:
            # If a direction-flip was pending, the blip that triggered
            # it has clearly resolved -- cancel it so it can't confirm
            # on the next non-zero tick that happens to be in the same
            # direction (but may be unrelated).
            if idx in self._pending_mode_switch:
                pending = self._pending_mode_switch.pop(idx)
                if self.assist_verbose_logging:
                    logging.info(
                        "ACE: pending switch slot=%d %s -> %s cancelled "
                        "(velocity dropped to zero after %.2fs)",
                        idx,
                        self._assist_mode_per_slot.get(idx),
                        pending['target'],
                        eventtime - pending['since'])
            return eventtime + 0.25


        self._last_extrusion_times[idx] = eventtime
        target_mode = 'feed' if velocity > 0 else 'unwind'
        # Unwind assist is suppressed during an active print job.
        if target_mode == 'unwind' and self._printing:
            target_mode = 'feed'

        self._ensure_assist_mode(idx, target_mode, abs_vel, eventtime)

        return eventtime + 0.25


    def _ensure_assist_mode(self, idx, target, target_velocity, eventtime):
        """Make sure slot ``idx`` is currently asserting in ``target`` mode
        ('feed' or 'unwind').

        Once we've sent start_*_assist and got an ack, we trust the device
        until either:
          - we see the slot enter an explicit error state (handled by
            _handle_slot_error elsewhere -- it stops the assist and pulls
            the slot out of _assist_active_slots, which makes the next
            tick re-arm cleanly), or
          - we want to flip to the other direction (feed <-> unwind).
        We do NOT re-arm just because the device reports the slot as
        'ready'. The ACE 2 toggles slot status 'assisting' <-> 'ready'
        depending on whether the toolhead is actively pulling on the
        filament right now -- 'ready' here means "armed but idle", and
        re-arming on that fires start_*_assist 4x/sec which the device
        eventually rejects with FORBIDDEN (code=2).
        """
        slots = (self._info or {}).get('slots') or []
        slot_status = (slots[idx].get('status')
                       if idx < len(slots) else None)
        # Don't touch assist while the device has an explicit feed/rollback
        # in flight, and don't try to assist an empty slot. Errors are
        # handled by _handle_slot_error -- nothing to do here.
        if slot_status in ('feeding', 'rollback', 'unwinding', 'empty'):
            return
        if slot_status in ACE_ERROR_STATUSES:
            return

        current_mode = self._assist_mode_per_slot.get(idx)
        in_set = idx in self._assist_active_slots

        if in_set and current_mode == target:
            # Already armed in the right mode. If we had a pending
            # opposite-direction switch in flight (slicer retract
            # blip), the velocity has returned to the current mode,
            # so abandon it -- no flip needed.
            if idx in self._pending_mode_switch:
                if self.assist_verbose_logging:
                    pending = self._pending_mode_switch[idx]
                    held = eventtime - pending['since']
                    logging.info(
                        "ACE: pending switch slot=%d %s -> %s "
                        "abandoned after %.2fs (direction returned to "
                        "%s before confirm window of %.2fs elapsed)",
                        idx, current_mode, pending['target'], held,
                        current_mode, self.assist_mode_confirm_time)
                self._pending_mode_switch.pop(idx, None)
            if eventtime >= self._assist_retry_at.get(idx, self.reactor.NEVER):
                # The ACE refused the last start or did not answer it
                if slot_status == 'assisting':
                    self._assist_retry_at.pop(idx, None)
                else:
                    self._start_feed_assist(idx, why='retry')
            return

        if in_set and current_mode is not None and current_mode != target:
            # Wrong mode -- normally we'd flip, but first gate on the
            # direction-confirmation window so brief reversals (slicer
            # retracts) don't generate spurious stop+start packets.
            pending = self._pending_mode_switch.get(idx)
            if pending is None or pending['target'] != target:
                # Start (or restart with the new target) the pending
                # timer. Don't flip yet -- wait for confirmation.
                self._pending_mode_switch[idx] = {
                    'target': target,
                    'since': eventtime,
                }
                if self.assist_verbose_logging:
                    logging.info(
                        "ACE: pending switch slot=%d %s -> %s started "
                        "(velocity=%.1f mm/s, will commit after %.2fs)",
                        idx, current_mode, target, target_velocity,
                        self.assist_mode_confirm_time)
                return
            held = eventtime - pending['since']
            if held < self.assist_mode_confirm_time:
                # Still inside the confirmation window; keep waiting.
                return
            logging.info(
                "ACE: pending switch slot=%d %s -> %s confirmed "
                "after %.2fs; flipping",
                idx, current_mode, target, held)
            self._stop_feed_assist(
                idx, why='switch_%s_to_%s' % (current_mode, target))
            self._pending_mode_switch.pop(idx, None)

        if target == 'feed':
            self._start_feed_assist(
                idx, why='loop_v=+%.1fmms' % target_velocity)
        else:
            self._start_unwind_assist(
                idx, why='loop_v=-%.1fmms' % target_velocity)


    def _start_retract(self, idx):
        """Issue a single long ROLLBACK for slot ``idx``.

        Length comes from retract_length_slot* (default 3 m -- enough to
        clear any reasonable PTFE tube in one shot). Completion is inferred
        in _handle_status_update when the slot transitions to empty/ready.
        """
        logging.info(
            "ACE: starting retract on slot %d (%dmm @ %dmm/s)",
            idx, self.retract_lengths[idx], self.retract_speed)
        self._retract_in_progress.add(idx)
        self.send_request(
            request={'method': 'unwind_filament',
                     'params': {'index': idx,
                                'length': self.retract_lengths[idx],
                                'speed': self.retract_speed}},
            callback=None)
        self._clear_assist_tracking(idx)


    def _connection_timer(self, eventtime):
        if not self._connected:
            self._attempt_connection()
        return eventtime + CONNECTION_CHECK_INTERVAL


    def _drop_stale_requests(self):
        """Drop feeds, retracts and starts queued before a reconnect."""
        stops = []
        while not self._queue.empty():
            task = self._queue.get()
            if task and task[0].get('method') in STOP_METHODS:
                stops.append(task)
        for task in stops:
            self._queue.put(task)


    def _feed_handler(self, channel, detect):
        self.port_sensor_hit[channel] = detect


    def update_sensors(self, eventtime):
        if self.enable_feeder_mode:
            return
        for i in range(4):
            sensor_name = 'filament_motion_sensor e%d_filament' % i
            s_obj = self.printer.lookup_object(sensor_name, None)
            if s_obj is not None:
                status = s_obj.get_status(eventtime)
                is_detected = status.get('filament_detected', False)
                self.port_sensor_hit[i] = is_detected
            else:
                self.port_sensor_hit[i] = False


    def get_sensor_state(self, index, eventtime):
        sensor_name = 'filament_motion_sensor e%d_filament' % index
        s_obj = self.printer.lookup_object(sensor_name, None)
        if s_obj is not None:
            status = s_obj.get_status(eventtime)
            is_detected = status.get('filament_detected', False)
            return is_detected
        else:
            return False


    def _attempt_connection(self):
        try:
            if self._serial:
                try: self._serial.close()
                except: pass

            path, version = self._find_device()
            if path is None:
                raise OSError('no ACE found')
            if (path != self.serial_name
                    or self._is_v2 != (version == 'ace2')):
                self._set_device(path, version)

            port = self._serial = serial.Serial(port=self.serial_name, baudrate=self.baud, timeout=0.2)
            if self._serial.isOpen():
                self._drop_stale_requests()
                self._info_time = None
                self._temps = {}
                self._slot_filament = [None] * 4
                self._next_filament_poll = [0.] * 4
                self._insert_tag_wait.clear()
                self._connected = True
                # The device forgets any in-flight assist on a reconnect, so
                # drop our local belief that those slots are still assisting.
                self._assist_active_slots.clear()
                self._assist_mode_per_slot.clear()
                self._pending_mode_switch.clear()
                self._last_extrusion_times.clear()
                self._assist_retry_at.clear()
                self._retract_in_progress.clear()
                if self._is_v2:
                    self._v2_callback_map = {}
                    self._v2_seq = 0
                    self._firmware = None
                    self._info_requests = 0
                    self._next_info_poll = 0.
                    self._can_clear_tag_cache = True
                    self._tag_cache_cleared = [False] * 4
                    self.send_request(
                        request={'method': 'set_feed_check',
                                 'params': {
                                     'check_len': min(self.feed_check_len, 255),
                                     'error_len': min(self.feed_check_error_len, 255)}},
                        callback=None)

                # The threads of an earlier connection stop by themselves
                # when self._serial is another port.
                ready = threading.Event()
                for target in (self._writer, self._reader):
                    threading.Thread(target=target, args=(port, ready),
                                     daemon=True).start()

                if self.main_timer is None:
                    self.main_timer = self.reactor.register_timer(self._main_eval, self.reactor.NOW)
                self._connect_error = None
                logging.info("ACE: Connected successfully")
        except Exception as e:
            self._connected = False
            # An attempt runs every second, so log each error once
            if str(e) != self._connect_error:
                self._connect_error = str(e)
                logging.error("ACE: Connection attempt failed: %s" % str(e))


    def _handle_disconnect(self):
        self._connected = False
        if self._serial:
            try: self._serial.close()
            except: pass
        self._serial = None
        if self.main_timer is not None:
            self.reactor.unregister_timer(self.main_timer)
            self.main_timer = None


    def _is_current_port(self, port):
        return self._connected and self._serial is port


    def _main_eval(self, eventtime):
    
        print_stats = self.printer.lookup_object('print_stats', None)
        if print_stats is not None:
            stats = print_stats.get_status(eventtime)
            current_state = stats.get('state')
            progress = 0.0
            current_layer = print_stats.info_current_layer
            if current_layer is None:
                vsd = self.printer.lookup_object('virtual_sdcard', None)
                if vsd:
                    vsd_status = vsd.get_status(eventtime)
                    if vsd_status:
                        progress = vsd_status.get('progress', 0)

            if current_layer is None:
                current_layer = 0

            if current_state == "printing" and (current_layer > 0 or progress > 0.00):
                # Track the active extruder so other handlers
                # (_handle_not_printing, _handle_stop_print_job) know which
                # slot was last used. Assist itself is driven by the
                # velocity loop, not by swap detection.
                toolhead = self.printer.lookup_object('toolhead', None)
                if toolhead:
                    th_status = toolhead.get_status(eventtime)
                    active_name = th_status.get('extruder')
                    new_idx = 0
                    if active_name and active_name.startswith('extruder'):
                        num_part = active_name[8:]
                        new_idx = int(num_part) if num_part.isdigit() else 0
                    if active_name != self._last_active_tool:
                        logging.info(
                            "ACE: Active extruder %s (Idx %s) -> %s (Idx %s)",
                            self._last_active_tool,
                            self._last_active_index,
                            active_name, new_idx)
                        self._last_active_tool = active_name
                        self._last_active_index = new_idx
                        if self.enable_feed_assist:
                            for s in list(self._assist_active_slots):
                                if s != new_idx:
                                    self._stop_feed_assist(
                                        s, why='extruder_switch_to_%d' % new_idx)
                            if new_idx not in self._assist_active_slots:
                                self._start_feed_assist(
                                    new_idx, why='extruder_switch')

                return eventtime + 0.25



        if not self.enable_feed_assist or not self.enable_feeder_mode:
            feeds_to_remove = []
            # The reader thread removes slots with an error
            for idx in list(self._active_feeds):
                if self.get_sensor_state(idx, eventtime):
                    logging.info("ACE: sensor hit, slot %d" % idx)
                    self.send_request(request={"method": "stop_feed_filament", "params": {"index": idx}}, callback=None)
                    self._clear_assist_tracking(idx)
                    feeds_to_remove.append(idx)
                elif eventtime > self._feed_start_times.get(idx, 0) + self._timeout_threshold:
                    logging.warning("ACE: Feed slot %d TIMEOUT. Stopping." % idx)
                    self.send_request(request={"method": "stop_feed_filament", "params": {"index": idx}}, callback=None)
                    self._clear_assist_tracking(idx)
                    feeds_to_remove.append(idx)
        
            for idx in feeds_to_remove:
                self._active_feeds.discard(idx)
                self._feed_start_times.pop(idx, None)

            for idx, since in list(self._feed_after_preload.items()):
                if self._slot_state(idx) == 'preload':
                    if eventtime - since > 5.:
                        self._stop_preload(idx, eventtime)
                    continue
                del self._feed_after_preload[idx]
                logging.info("ACE: slot %d preload ended, feeding", idx)
                self._feed_to_toolhead(idx, eventtime)


        self.update_sensors(eventtime)

        msm = self.printer.lookup_object('machine_state_manager', None)
        fd = self.printer.lookup_object('filament_detect', None)

        if msm is not None and fd is not None:
            msm_status = msm.get_status()
            action_code = msm_status.get('action_code') 
            
            if not hasattr(self, '_processed_extruders'):
                self._processed_extruders = set()
                self._last_f_stages = {}
                # Per-channel snapshot of the stage we observed
                # immediately BEFORE the current one. Used to detect
                # races like the U1's port event handler overwriting
                # UNLOAD_FINISH with PRELOAD_FINISH faster than our
                # _main_eval poll catches it (see the unload_doing ->
                # preload_finish branch below).
                self._prev_channel_stages = {}
                self._last_action = action_code
                self._allow_triggers = False
                logging.info("ACE: System initialized. Triggers locked until action change.")

            if action_code != self._last_action:
                logging.info("ACE: Action changed to %s.", action_code)
                self._allow_triggers = True
                self._last_action = action_code

            for obj_name, f_obj in getattr(fd, 'filament_feed_objects', []):
                for ch in range(2):
                    actual_stage = str(f_obj.channel_state[ch])
                    assigned_extruder = f_obj.filament_ch[ch]
                    state_key = f"{obj_name}_{ch}"

                    last_stage = self._last_f_stages.get(state_key)
                    if actual_stage != last_stage:
                        logging.info(
                            "ACE: %s Ch %d | Stage: %s -> %s | Extruder: %s",
                            obj_name, ch, last_stage, actual_stage,
                            assigned_extruder)
                        if assigned_extruder is not None:
                            old_gate_key = f"{int(assigned_extruder)}_{last_stage}"
                            if old_gate_key in self._processed_extruders:
                                self._processed_extruders.remove(old_gate_key)

                        # Snapshot the prior stage so the action handler
                        # below can detect cross-stage races such as
                        # unload_doing -> preload_finish.
                        self._prev_channel_stages[state_key] = last_stage
                        self._last_f_stages[state_key] = actual_stage
                    is_preload = actual_stage in ["preload_finish"]
                    if assigned_extruder is not None and (self._allow_triggers or is_preload):
                        idx = int(assigned_extruder)
                        gate_key = f"{idx}_{actual_stage}"

                        if gate_key not in self._processed_extruders:
                            if actual_stage == "unload_finish":
                                logging.info("ACE: [SERIAL] -> UNWIND_SLOT=%d", idx)
                                # Toolhead-side unwind is done;
                                # fire one long ACE-driven retract.
                                if idx in self._assist_active_slots:
                                    self._stop_feed_assist(
                                        idx, why='unload_finish')
                                self._start_retract(idx)
                                self._processed_extruders.add(gate_key)

                            elif actual_stage == "unload_fail":
                                logging.info(
                                    "ACE: [SERIAL] -> UNLOAD_FAIL_SLOT=%d",
                                    idx)
                                if idx in self._assist_active_slots:
                                    self._stop_feed_assist(
                                        idx, why='unload_fail')
                                self._retract_in_progress.discard(idx)
                                self._processed_extruders.add(gate_key)
                                
                            elif actual_stage == "load_feeding":
                                logging.info("ACE: [SERIAL] -> LOAD_SLOT=%d", idx)
                                if self.enable_feed_assist and self.enable_feeder_mode:
                                    self._start_feed_assist(idx, why='load_feeding')
                                elif self._slot_state(idx) == 'preload':
                                    # Loading on insert, see _start_auto_load
                                    self._stop_preload(idx, eventtime)
                                else:
                                    self._feed_to_toolhead(idx, eventtime)
                                self._processed_extruders.add(gate_key)

                            elif actual_stage == "load_fail":
                                logging.info("ACE: [SERIAL] -> FAILED_SLOT=%d", idx)
                                self._feed_after_preload.pop(idx, None)
                                if self.enable_feed_assist and self.enable_feeder_mode:
                                    self._stop_feed_assist(idx, why='load_fail')
                                else:
                                    self.send_request(request = {"method": "stop_feed_filament", "params": {"index": idx}}, callback = None)
                                    self._clear_assist_tracking(idx)
                                    self._active_feeds.discard(idx)
                                    self._feed_start_times.pop(idx, None)
                                self._processed_extruders.add(gate_key)

                            elif actual_stage == "load_finish":
                                logging.info("ACE: [SERIAL] -> LOAD_COMPLETE_SLOT=%d", idx)
                                if self.enable_feed_assist and self.enable_feeder_mode:
                                    self._stop_feed_assist(idx, why='load_finish')
                                else:
                                    self.send_request(request = {"method": "stop_feed_filament", "params": {"index": idx}}, callback = None)
                                    self._clear_assist_tracking(idx)
                                    self._active_feeds.discard(idx)
                                    self._feed_start_times.pop(idx, None)
                                self._processed_extruders.add(gate_key)
                                
                            elif actual_stage == "preload_finish":
                                # Race detection: U1's port event handler can
                                # fire FEED_ACT_REMOVE_FILAMENT immediately
                                # after the unload routine completes. That
                                # handler overwrites UNLOAD_FINISH with
                                # PRELOAD_FINISH at event-queue speed --
                                # faster than our 0.25 s _main_eval poll
                                # catches the intermediate state. So when
                                # we see preload_finish following an in-
                                # progress unload_* stage, treat it as a
                                # post-unload transition and run the chunked
                                # retract that unload_finish would have.
                                prev = (self._prev_channel_stages.get(
                                            state_key) or '')
                                is_post_unload = (
                                    prev.startswith('unload_')
                                    and not prev.endswith('_finish')
                                    and not prev.endswith('_fail'))
                                if is_post_unload:
                                    logging.info(
                                        "ACE: post-unload preload_finish "
                                        "(prev=%s) -> retract slot=%d",
                                        prev, idx)
                                    if idx in self._assist_active_slots:
                                        self._stop_feed_assist(
                                            idx, why='post_unload_preload')
                                    self._start_retract(idx)
                                else:
                                    logging.info(
                                        "ACE: PRELOAD_COMPLETE_SLOT=%d "
                                        "(prev=%s)", idx, prev)
                                    self.set_slot_rfid_info(idx)
                                self._processed_extruders.add(gate_key)
                                
        return eventtime + 0.25


    def _feed_to_toolhead(self, idx, eventtime):
        if not self.get_sensor_state(idx, eventtime):
            self.send_request(request = {"method": "feed_filament", "params": {"index": idx, "length": 3000, "speed": 60}}, callback = None)
            self._clear_assist_tracking(idx)
            self._feed_start_times[idx] = eventtime
            self._active_feeds.add(idx)
        else:
            logging.info("ACE: sensor hit %d (load feeding stage)" % idx)
            self.send_request(request = {"method": "stop_feed_filament", "params": {"index": idx}}, callback = None)
            self._clear_assist_tracking(idx)


    def _slot_state(self, idx):
        slots = (self._info or {}).get('slots') or []
        return slots[idx].get('status') if idx < len(slots) else None


    def _stop_preload(self, idx, eventtime):
        """Stop the preload of the ACE so that the load can feed.

        The ACE ignores a stop sent right at the start of its preload, so the
        stop is sent again every 5 s until the preload ends.
        """
        logging.info("ACE: slot %d is still in its preload, stopping it", idx)
        self.send_request(request={'method': 'stop_feed_filament',
                                   'params': {'index': idx}}, callback=None)
        self._feed_after_preload[idx] = eventtime


    def seat_press(self, idx):
        """Push the filament tip into the extruder gears.

        The ACE stops feeding when the toolhead sensor triggers, which leaves
        the tip above the gears. The first pushes of the load then turn the
        gears without moving filament. The load in filament_feed.py calls
        this after heating: the ACE feeds while the extruder turns, as in the
        seat press of multiACE. The ACE 2 stops feeding at resistance.
        """
        length = self.seat_press_length
        if not length:
            return
        logging.info("ACE: slot %d seat press %d mm", idx, length)
        self.send_request(request={'method': 'feed_filament', 'params': {
            'index': idx, 'length': length, 'speed': int(SEAT_PRESS_SPEED)}},
            callback=None)
        end = self.reactor.monotonic() + length / SEAT_PRESS_SPEED + 1.
        self.gcode.run_script_from_command(
            "M83\nG1 E%d F%d" % (length, SEAT_PRESS_EXTRUDE_RATE))
        self.printer.lookup_object('toolhead').wait_moves()
        self.reactor.pause(max(end, self.reactor.monotonic()))
        if self._slot_state(idx) == 'feeding':
            self.send_request(request={'method': 'stop_feed_filament',
                                       'params': {'index': idx}},
                              callback=None)


    def _feed_channel(self, idx):
        fd = self.printer.lookup_object('filament_detect', None)
        for _, f_obj in getattr(fd, 'filament_feed_objects', None) or []:
            for ch, extruder in enumerate(f_obj.filament_ch):
                if extruder == idx:
                    return f_obj, ch
        return None


    def _auto_load_blocker(self, idx):
        """Why a newly inserted spool cannot be loaded now, or None."""
        if not self.auto_load_on_insert:
            return 'auto_load_on_insert is off'
        if self.enable_feeder_mode:
            return 'feeder mode is on'
        found = self._feed_channel(idx)
        if found is None:
            return 'no filament_feed channel'
        f_obj, ch = found
        if not f_obj.config['auto_mode'][ch]:
            return 'auto load is off on the printer'
        state = str(f_obj.channel_state[ch])
        if state == 'load_finish':
            return 'the printer reports the filament as loaded'
        if not (state in ('inited', 'wait_insert')
                or state.endswith('_finish') or state.endswith('_fail')):
            return 'the channel is busy (%s)' % state
        print_stats = self.printer.lookup_object('print_stats', None)
        if print_stats is not None and print_stats.get_status(
                self.reactor.monotonic()).get('state') in ('printing',
                                                           'paused'):
            return 'a print is running'
        msm = self.printer.lookup_object('machine_state_manager', None)
        if msm is not None:
            main_state = str(msm.get_status().get('main_state'))
            if main_state != 'IDLE':
                return 'the printer is busy (%s)' % main_state
        return None


    def _start_auto_load(self, idx):
        """Load a newly inserted spool as Load filament on the screen does.

        Runs once the tag is known, which on the ACE 2 can be at the start of
        its preload. The preload of the ACE ends with preload_error when
        nothing stops it. The load homes and picks the tool meanwhile, and
        stops the preload before it feeds.
        """
        if self._loading_on_insert[idx]:
            return
        why = self._auto_load_blocker(idx)
        if why:
            logging.info("ACE: not loading slot %d on insert: %s", idx, why)
            return
        f_obj, ch = self._feed_channel(idx)
        if str(f_obj.channel_state[ch]) != 'preload_finish':
            f_obj._set_channel_state(ch, 'preload_finish')
        self._loading_on_insert[idx] = True
        command = 'FEED_AUTO MODULE=%s CHANNEL=%d LOAD=1' % (
            f_obj.module_name, ch)
        logging.info("ACE: loading slot %d on insert: %s", idx, command)

        def run(_eventtime):
            try:
                self.gcode.run_script(command)
            except Exception as e:
                logging.error("ACE: loading slot %d failed: %s", idx, e)
        self.reactor.register_callback(run)


    def _insert_tag_reply(self, idx, response):
        result = response.get('result') or {}
        if idx not in self._insert_tag_wait or result.get('rfid') != 2:
            return
        if _tag_key(result) == self._last_ace_tag.get(idx):
            # Most likely the spool that was in the slot before. The ACE
            # reports the new tag when it finishes the preload.
            if idx not in self._stale_tag_seen:
                self._stale_tag_seen.add(idx)
                logging.info("ACE: slot %d reports the tag of the last spool "
                             "(%s), waiting for the preload to end",
                             idx, result.get('sku'))
            return
        self._insert_tag_wait.discard(idx)
        logging.info("ACE: slot %d tag known during the preload", idx)
        self.set_slot_rfid_info(idx, load=True)


    def is_ready(self):
        return self._connected and bool(self._info)


    def get_filament_detect(self, index):
        if self._last_filament_status[index] == 'empty':
            return 0
        else:
            return 1


    def _check_auto_feed(self):
        slots = self._info.get('slots', [])
        if not slots: return
        ace_is_busy = any(s.get('status') in ['feeding', 'preload'] for s in slots)

        for i in range(min(len(slots), 4)):
            current_status = slots[i].get('status')
            
            if current_status == 'empty':
                if self._last_filament_status[i] != 'empty':
                    self.clear_slot_rfid_info(i)
                    logging.info("ACE: Slot %d empty." % i)
                self._loading_on_insert[i] = False
                self._feed_after_preload.pop(i, None)
                self.auto_feed_step[i] = 0
                self.feed_sent[i] = False
                self._last_filament_status[i] = 'empty'
                continue

            if self.auto_feed_step[i] == 0:
                prev_status = self._last_filament_status[i]
                if prev_status == 'preload' and current_status == 'ready':
                    if not self.enable_feeder_mode:
                        self.auto_feed_step[i] = 2
                        self.feed_sent[i] = True
                    else:
                        logging.info("ACE: Slot %d trigger. Entering Incremental Feed" % i)
                        self.auto_feed_step[i] = 1
                        self.feed_sent[i] = False
                elif (prev_status == 'preload'
                        and current_status in ACE_ERROR_STATUSES):
                    # The tag can be known although the preload failed
                    self.set_slot_rfid_info(
                        i, load=not self._loading_on_insert[i])

            elif self.auto_feed_step[i] == 1:
                if self.port_sensor_hit[i]:
                    logging.info("ACE: Slot %d SENSOR HIT! Moving to Seating" % i)
                    self.send_request(request = {"method": "stop_feed_filament", "params": {"index": i}}, callback = None)
                    self._clear_assist_tracking(i)
                    self.auto_feed_step[i] = 2
                    self.feed_sent[i] = False

                elif self.feed_sent[i] and current_status == 'ready' and not ace_is_busy:
                    logging.warning("ACE: Slot %d move completed. Advancing to seating." % i)
                    self.auto_feed_step[i] = 2
                    self.feed_sent[i] = False

                else:
                    if current_status == 'ready' and not self.feed_sent[i] and not ace_is_busy:
                        logging.info("ACE: Slot %d - Motor is free. Sending feed command." % i)
                        self.send_request(request = {"method": "feed_filament", "params": {"index": i, "length": self.feed_lengths[i], "speed": self.feed_speed}}, callback = None)
                        self._clear_assist_tracking(i)

                        if not self.enable_feeder_mode:
                            self.feed_sent[i] = True
                            ace_is_busy = True

            elif self.auto_feed_step[i] == 2:
                if not ace_is_busy:
                    logging.info("ACE: Slot %d performing final seating move." % i)
                    self._do_seating_move(i)
                    self.auto_feed_step[i] = 3
                    ace_is_busy = True

            elif self.auto_feed_step[i] == 3:
                if current_status == 'ready':
                     self.auto_feed_step[i] = 0
            
            self._last_filament_status[i] = current_status


    def _do_seating_move(self, i):
        if not self.enable_feeder_mode:
            logging.debug("ACE: Slot %d move finished" % i)
            self.set_slot_rfid_info(i, load=not self._loading_on_insert[i])
            return
        if self.port_sensor_hit[i]:
            logging.info("ACE: Slot %d sensor hit. Sending seating move at %d mm/s." % (i, self.load_speed))
            self.send_request(request = {"method": "feed_filament", "params": {"index": i, "length":  self.load_lengths[i], "speed": self.load_speed}}, callback = None)
            self._clear_assist_tracking(i)
        else:
            logging.warning("ACE: Slot %d primary move finished but Printer %d sensor is EMPTY." % (i, i))


    def _handle_status_update(self, _printer_instance, response):
        if 'result' in response:
            self._info = response['result']
            self._info_time = self.reactor.monotonic()
            # Log slot status transitions so it's clear when a slot enters or
            # leaves 'assisting' / 'feeding' / 'preload' / 'ready' on the wire.
            slots = self._info.get('slots') or []
            if not hasattr(self, '_last_logged_slot_status'):
                self._last_logged_slot_status = [None, None, None, None]
            for i, slot in enumerate(slots[:4]):
                rfid = slot.get('rfid')
                if rfid == 0:
                    self._insert_tag_wait.discard(i)
                    self._forget_tag(i)
                    if (self._may_clear_tag_cache()
                            and not self._tag_cache_cleared[i]):
                        self._tag_cache_cleared[i] = True
                        self._clear_tag_cache(i)
                elif rfid is not None:
                    self._tag_cache_cleared[i] = False
                if rfid != 2:
                    self._slot_filament[i] = None
                    self._next_filament_poll[i] = 0.
                if i in self._unread_tags and rfid != 1:
                    self._unread_tags.discard(i)
                    if rfid == 2:
                        self.set_slot_rfid_info(i)
                st = slot.get('status')
                prev = self._last_logged_slot_status[i]
                if st != prev:
                    logging.info(
                        "ACE: slot[%d] status %s -> %s (rfid=%s)",
                        i, prev, st, slot.get('rfid'))
                    self._last_logged_slot_status[i] = st
                    if prev == 'empty' and st == 'preload' and self._is_v2:
                        # The ACE 2 reports the tag as identified only when
                        # its preload ends, but can answer earlier
                        self._insert_tag_wait.add(i)
                        self._stale_tag_seen.discard(i)
                    if (i in self._retract_in_progress
                            and st in ('empty', 'ready')):
                        logging.info(
                            "ACE: slot %d retract complete (status=%s)",
                            i, st)
                        self._retract_in_progress.discard(i)
                    if st == 'assist_error' and prev != 'assist_error':
                        self._handle_assist_error(i)
                    elif (st in ACE_ERROR_STATUSES
                            and prev not in ACE_ERROR_STATUSES):
                        self._handle_slot_error(i, st)
                    elif (i in self._assist_active_slots
                            and st in _STATES_INCOMPATIBLE_WITH_ASSIST):
                        # Device-side mode change we didn't initiate
                        # (explicit feed/unwind, slot empty, ...).
                        # Drop stale assist bookkeeping so the watchdog
                        # can re-arm cleanly on the next tick.
                        logging.info(
                            "ACE: slot[%d] dropped assist (status=%s); "
                            "clearing local assist tracking", i, st)
                        self._clear_assist_tracking(i)
            self._check_auto_feed()
            if slots and not self._feed_states_restored:
                self._feed_states_restored = True
                # This runs in the reader thread
                self.reactor.register_async_callback(self._restore_feed_states)


    def _restore_feed_states(self, eventtime):
        """Correct the startup state of channels with filament in the ACE.

        filament_feed sets the state 0.6 s after startup. If the ACE has not
        reported by then, its slots look empty and the channels are left in
        wait_insert.
        """
        if self.enable_feeder_mode:
            return
        fd = self.printer.lookup_object('filament_detect', None)
        for _, f_obj in getattr(fd, 'filament_feed_objects', None) or []:
            for ch, idx in enumerate(f_obj.filament_ch):
                if (f_obj.channel_state[ch] != 'wait_insert'
                        or not f_obj.config['auto_mode'][ch]
                        or not self.get_filament_detect(idx)):
                    continue
                state = ('load_finish' if f_obj.config['load_finish'][ch]
                         else 'preload_finish')
                logging.info("ACE: slot %d has filament, restoring %s",
                             idx, state)
                f_obj._set_channel_state(ch, state)


    def _handle_assist_error(self, idx):
        """assist_error is a transient ACE watchdog timeout.

        Restart assist immediately -- sending stop_feed_assist to a slot in
        assist_error does not clear the error; only a new start_*_assist does.
        If printing, always restart feed assist. Otherwise follow the extruder,
        or keep the mode if the extruder is not moving.
        """
        prev_mode = self._assist_mode_per_slot.get(idx, 'feed')
        last_extrusion = self._last_extrusion_times.get(idx)
        self._clear_assist_tracking(idx)

        if self._printing:
            mode = 'feed'
        else:
            velocity = self._get_extruder_velocity()
            if abs(velocity) < self._VELOCITY_IDLE_THRESHOLD:
                mode = prev_mode
            else:
                mode = 'unwind' if velocity < 0 else 'feed'
            # Without this the idle timeout would never stop the assist
            self._last_extrusion_times[idx] = (
                last_extrusion or self.reactor.monotonic())

        logging.info("ACE: slot %d assist_error -- restarting as %s "
                     "(printing=%s)", idx, mode, self._printing)
        if mode == 'feed':
            self._start_feed_assist(idx, why='assist_error_restart')
        else:
            self._start_unwind_assist(idx, why='assist_error_restart')


    def _handle_slot_error(self, idx, kind):
        """React to FEED/ROLLBACK/ASSIST/PRELOAD/STUCK/TANGLED/MOTOR errors.

        Drops local assist/feed bookkeeping on the slot, tells the device to
        stop, and hops onto the reactor to abort the matching filament_feed
        channel and surface the error. Runs from the reader thread, so any
        printer-state mutation is deferred to register_async_callback.
        """
        msg = "ACE slot %d %s -- aborting operation" % (idx, kind)
        logging.error(msg)

        # Local bookkeeping: the device is errored, drop our cached "this
        # slot is assisting / feeding" state so the watchdog doesn't think
        # everything is fine.
        self._clear_assist_tracking(idx)
        self._active_feeds.discard(idx)
        self._feed_start_times.pop(idx, None)
        self._retract_in_progress.discard(idx)

        # Tell the device to stop whatever it was doing on this slot. These
        # are queued through the writer thread, so they're safe from here.
        self.send_request(
            request={'method': 'stop_feed_filament',
                     'params': {'index': idx}},
            callback=None)
        self.send_request(
            request={'method': 'stop_feed_assist',
                     'params': {'index': idx}},
            callback=None)

        # Anything below mutates gcode / filament_feed state, so it must run
        # on the reactor thread.
        self.reactor.register_async_callback(
            lambda e, m=msg, i=idx, k=kind:
                self._raise_ace_error_async(m, i, k))


    _FILAMENT_FAIL_PREFIXES = (
        ('load_',        'load_fail'),
        ('unload_',      'unload_fail'),
        ('preload_',     'preload_fail'),
        ('manual_sta_',  'manual_sta_fail'),
    )

    def _abort_filament_op(self, idx):
        """Force any in-flight load/unload/preload/manual operation on this
        slot's extruder into the matching _FAIL state, and pre-arm the
        filament_feed channel_error so cmd_FEED_AUTO surfaces the touch UI
        popup.

        Mechanism (verified against Snapmaker u1-klipper filament_feed.py):
          - cmd_FEED_AUTO wraps _do_feed in try/except; on except it calls
            ``gcmd.error(msg, action='pause', id=525)`` which is the U1
            fork's gcode-error format that the touch UI watches for popups.
          - _do_feed has a checkpoint at the end of the LOAD_FEEDING phase:
            ``if channel_error[ch] != FEED_OK: raise ValueError(...)``.
            Pre-setting channel_error from the outside is what makes
            _do_feed self-raise so cmd_FEED_AUTO's except block runs and
            the popup appears. (LOAD_EXTRUDING / LOAD_FLUSHING /
            UNLOAD_DOING phases have no such checkpoint, so for those we
            still rely on _do_feed's own natural failure -- which will
            happen because the ACE can't deliver filament -- but the
            popup still ends up correctly populated because we've staged
            channel_error / channel_error_state ahead of time.)
          - get_status() exposes channel_error / channel_error_state /
            channel_state to the UI, so polling-based listeners also see
            the failure even before the popup fires.
        """
        fd = self.printer.lookup_object('filament_detect', None)
        if fd is None:
            return False
        feed_objs = getattr(fd, 'filament_feed_objects', None) or []
        aborted = False
        for obj_name, f_obj in feed_objs:
            ch_count = len(getattr(f_obj, 'channel_state', []) or [])
            for ch in range(ch_count):
                try:
                    if f_obj.filament_ch[ch] != idx:
                        continue
                    stage = str(f_obj.channel_state[ch])
                except Exception:
                    continue
                fail_state = None
                for prefix, target in self._FILAMENT_FAIL_PREFIXES:
                    if stage.startswith(prefix) and not stage.endswith('_fail'):
                        fail_state = target
                        break
                if fail_state is None:
                    continue
                try:
                    # 1. Stage channel_error FIRST. _do_feed's LOAD_FEEDING
                    #    checkpoint reads it; cmd_FEED_AUTO's except path
                    #    preserves any non-OK value (only overwrites it
                    #    with 'general' when it was still 'ok').
                    if hasattr(f_obj, 'channel_error'):
                        cur_err = f_obj.channel_error[ch]
                        if cur_err in (None, '', 'ok'):
                            # 'general' is FEED_ERR -- the catch-all
                            # the UI knows how to render.
                            f_obj.channel_error[ch] = 'general'
                    # 2. Snapshot the state at which the error happened.
                    if hasattr(f_obj, 'channel_error_state'):
                        f_obj.channel_error_state[ch] = f_obj.channel_state[ch]
                    # 3. Optional: bump exception_code so the UI gets
                    #    something other than 0 if it cares.
                    if hasattr(f_obj, 'exception_code'):
                        try:
                            f_obj.exception_code[ch] = 99  # ACE-side error
                        except Exception:
                            pass
                    # 4. Flip the channel into the matching _fail state.
                    if hasattr(f_obj, '_set_channel_state'):
                        f_obj._set_channel_state(ch, fail_state, True)
                    else:
                        f_obj.channel_state[ch] = fail_state
                    aborted = True
                    ce = (f_obj.channel_error[ch]
                          if hasattr(f_obj, 'channel_error') else 'n/a')
                    logging.info(
                        "ACE: forced %s ch=%d into %s (was %s) for slot %d "
                        "channel_error=%s",
                        obj_name, ch, fail_state, stage, idx, ce)
                except Exception as e:
                    logging.error(
                        "ACE: failed forcing fail state on slot %d: %s",
                        idx, e)
        return aborted


    def _raise_ace_error_async(self, msg, idx, kind):
        """Reactor-thread half of slot error handling.

        Order matters: cancel the in-progress load/unload first (so the
        state machine stops driving the printer), then text overlays for
        the touch UI and the web UI, then a print pause if we were running
        a job.
        """
        slots = (self._info or {}).get('slots') or []
        if kind == 'preload_error' and (
                self._loading_on_insert[idx]
                or (idx < len(slots) and slots[idx].get('rfid') == 2
                    and self._auto_load_blocker(idx) is None)):
            # The preload of the ACE fails when nothing stops it. The spool
            # is loaded instead, see _start_auto_load.
            logging.info("ACE: slot %d preload_error, loading instead", idx)
            return

        # 1. Cancel any matching filament_feed operation. This is what makes
        #    the U1 touch screen pop the load-failed dialog.
        self._abort_filament_op(idx)

        # 2. Touchscreen-friendly short message via display_status.
        short = "ACE slot %d %s" % (idx, kind)
        ds = self.printer.lookup_object('display_status', None)
        if ds is not None:
            try:
                ds.message = short
            except Exception as e:
                logging.error("ACE: display_status.message set failed: %s", e)
        # M117 as a backup -- some UIs only watch the gcode stream.
        try:
            self.gcode.run_script_from_command("M117 %s" % short)
        except Exception:
            pass

        # 3. mainsail/fluidd error toast.
        try:
            self.gcode.respond_raw("!! %s" % msg)
        except Exception as e:
            logging.error("ACE: respond_raw failed: %s", e)

        # 4. Pause an active print so the operator can recover.
        print_stats = self.printer.lookup_object('print_stats', None)
        if print_stats is not None:
            try:
                state = print_stats.get_status(
                    self.reactor.monotonic()).get('state')
            except Exception:
                state = None
            active = self._resolve_active_extruder_index(
                self.reactor.monotonic())
            if state != 'printing':
                pass
            elif kind == 'preload_error' and active not in (None, idx):
                logging.info("ACE: not pausing, slot %d is not in use", idx)
            else:
                try:
                    self.gcode.run_script_from_command('PAUSE')
                    logging.info("ACE: paused print due to %s", msg)
                except Exception as e:
                    logging.error("ACE: failed to pause print: %s", e)


    def _next_poll(self):
        """Return the request to send when no command is queued.

        Mostly get_status. The filament details of identified slots and the
        ACE 2 temperatures are only read for get_status().
        """
        now = self.reactor.monotonic()
        slots = (self._info or {}).get('slots') or []
        for i in sorted(self._insert_tag_wait):
            if i >= len(slots) or slots[i].get('status') != 'preload':
                self._insert_tag_wait.discard(i)
            elif now >= self._next_insert_poll[i]:
                self._next_insert_poll[i] = now + 1.
                return ({'method': 'get_filament_info',
                         'params': {'index': i}},
                        lambda _ace, resp, i=i: self._insert_tag_reply(i, resp))
        for i, slot in enumerate(slots[:4]):
            if (slot.get('rfid') == 2 and self._slot_filament[i] is None
                    and slot.get('status') != 'preload'
                    and now >= self._next_filament_poll[i]):
                self._next_filament_poll[i] = now + 30.
                return ({'method': 'get_filament_info',
                         'params': {'index': i}},
                        lambda _ace, resp, i=i: self._store_filament(i, resp))
        if (self._is_v2 and self._firmware is None
                and self._info_requests <= INFO_REQUESTS
                and now >= self._next_info_poll):
            self._next_info_poll = now + 5.
            self._info_requests += 1
            if self._info_requests > INFO_REQUESTS:
                logging.warning("ACE: the ACE 2 did not report its firmware "
                                "version")
            else:
                if self._info_requests > 1:
                    logging.info("ACE: no firmware version from the ACE 2, "
                                 "asking again")
                return {'method': 'get_info'}, self._store_firmware
        if self._is_v2 and now >= self._next_temp_poll:
            self._next_temp_poll = now + 10.
            return {'method': 'get_temp'}, self._store_temps
        return {'method': 'get_status'}, self._handle_status_update


    def _store_firmware(self, _ace, response):
        result = response.get('result') or {}
        if not result.get('version'):
            logging.warning("ACE: get_info answer without a version: %s",
                            response)
            return
        self._firmware = result['version']
        logging.info("ACE: ACE 2 firmware %r, bootloader %r",
                     self._firmware, result.get('boot_version'))


    def _may_clear_tag_cache(self):
        # Also try when the version is not known yet. Other firmware rejects
        # the request, see _clear_tag_cache.
        return (self._is_v2 and self._can_clear_tag_cache
                and (self._firmware is None or self._firmware.endswith('O')))


    def _clear_tag_cache(self, idx):
        """Make the ACE2-Open firmware forget the tag of an empty slot.

        The ACE keeps the tag of the last spool, and reports it early in the
        preload of the next one.
        """
        def _callback(_ace, response):
            code = (response.get('result') or {}).get('code')
            if code == 0:
                self._last_ace_tag.pop(idx, None)
                logging.info("ACE: cleared the tag kept for slot %d", idx)
            elif self._can_clear_tag_cache:
                # Firmware other than ACE2-Open answers code 1
                self._can_clear_tag_cache = False
                logging.info("ACE: the ACE 2 firmware cannot clear the tag "
                             "kept for slot %d (code %s)", idx, code)
        self.send_request(request={'method': 'clear_tag_cache',
                                   'params': {'index': idx}},
                          callback=_callback)


    def _store_filament(self, idx, response):
        result = response.get('result') or {}
        if result.get('rfid') == 2:
            self._last_ace_tag[idx] = _tag_key(result)
            self._slot_filament[idx] = result
            self._save_tag(idx, result)
        elif result.get('format') in ace2_protocol.TAG_FORMATS_WITHOUT_DETAILS:
            # A tag without filament details, which reading again won't change
            self._slot_filament[idx] = result


    def _load_tags(self):
        try:
            with open(self._tags_path) as f:
                return {int(i): tag for i, tag in json.load(f).items()}
        except FileNotFoundError:
            return {}
        except Exception as e:
            logging.warning("ACE: cannot read %s: %s", self._tags_path, e)
            return {}


    def _write_tags(self):
        temp_path = self._tags_path + '.tmp'
        try:
            with open(temp_path, 'w') as f:
                json.dump(self._saved_tags, f)
            os.replace(temp_path, self._tags_path)
        except Exception as e:
            logging.warning("ACE: cannot write %s: %s", self._tags_path, e)


    def _save_tag(self, idx, details):
        # Compare as JSON, which is how a saved tag is read back
        details = json.loads(json.dumps(details))
        if self._saved_tags.get(idx) != details:
            self._saved_tags[idx] = details
            self._write_tags()


    def _forget_tag(self, idx):
        if self._saved_tags.pop(idx, None) is not None:
            self._write_tags()


    def _store_temps(self, _ace, response):
        self._temps = response.get('result') or {}


    def get_status(self, eventtime):
        """State for Moonraker. A value the ACE does not report is None."""
        info, info_time = self._info or {}, self._info_time
        if not self._connected:
            state = 'disconnected'
        elif info_time is None:
            state = 'waiting'
        elif eventtime - info_time > ACE_REPORT_TIMEOUT:
            state = 'not_responding'
        else:
            state = 'connected'
        online = state == 'connected'
        if not online:
            info = {}

        dryer = info.get('dryer_status') or info.get('dryer') or {}
        dryer_status = dryer.get('status')
        drying = (dryer_status is not None
                  and dryer_status not in DRYER_OFF_STATUSES)
        # The ACE 2 leaves out fields that are 0, so 0 means no reading
        temps = self._temps if online else {}
        return {
            'state': state,
            'model': (None if not online else
                      'ACE 2 Pro' if self._is_v2 else 'ACE 1 Pro'),
            'work_status': info.get('status'),
            'temperature': info.get('temp'),
            'humidity': info.get('humidity') or None,
            'temperatures': {
                name: round(temps[name], 1) if temps.get(name) else None
                for name in ('box1_temp', 'box2_temp', 'ptc1_temp',
                             'ptc2_temp', 'env_temp')},
            'dryer': {
                'status': dryer_status,
                'active': drying,
                'target_temp': dryer.get('target_temp') if drying else None,
                'remain_time': (dryer.get('remain_time', dryer.get('remain'))
                                if drying else None),
                'max_temp': self.max_dryer_temp,
                'error': self._dryer_error,
            },
            'feeder_mode': self.enable_feeder_mode,
            'feed_assist': self.enable_feed_assist,
            'slots': [self._get_slot_status(i, slot) for i, slot in
                      enumerate((info.get('slots') or [])[:4])],
        }


    def _get_slot_status(self, idx, slot):
        rfid = slot.get('rfid')
        filament = None
        details = self._slot_filament[idx] if rfid == 2 else None
        if details and details.get('rfid') != 2:
            # A tag without filament details, see _store_filament
            rfid, details = 1, None
        elif rfid and not details and slot.get('status') != 'preload':
            # A tag the ACE no longer reports, see _saved_tags
            details = self._saved_tags.get(idx)
        if details:
            color = details.get('color')
            filament = {
                'type': details.get('type') or None,
                'brand': details.get('brand') or None,
                'sku': details.get('sku') or None,
                'color': ('#%02X%02X%02X' % tuple(color[:3])
                          if color and len(color) >= 3 else None),
                'total': details.get('total') or None,
                'remainder': details.get('remainder') or None,
                'diameter': details.get('diameter') or None,
                'extruder_temp': dict(details.get('extruder_temp') or {}),
                'hotbed_temp': dict(details.get('hotbed_temp') or {}),
            }
        return {
            'status': slot.get('status'),
            'rfid': rfid,
            'assist': self._assist_mode_per_slot.get(idx),
            'filament': filament,
        }


    def _writer(self, port, ready):
        if self._is_v2:
            ready.wait()
            self._writer_v2(port)
            return
        while self._is_current_port(port):
            try:
                if not self._queue.empty():
                    task = self._queue.get()
                    if task:
                        req, cb = task
                        msg_id = self._request_id
                        self._request_id = (self._request_id + 1) % 300000
                        self._callback_map[msg_id] = cb
                        req['id'] = msg_id
                        self._send_request(req)
                else:
                    msg_id = self._request_id
                    self._request_id = (self._request_id + 1) % 300000
                    req, cb = self._next_poll()
                    self._callback_map[msg_id] = cb
                    req['id'] = msg_id
                    self._send_request(req)

                time.sleep(0.5)
            except Exception as e:
                logging.error("ACE Writer error: %s" % str(e))
                time.sleep(0.5)


    def _writer_v2(self, port):
        while self._is_current_port(port):
            try:
                if not self._queue.empty():
                    task = self._queue.get()
                    if task:
                        req, cb = task
                        self._send_request_v2(req, cb)
                    time.sleep(0.5)
                else:
                    self._send_request_v2(*self._next_poll())
                    # The ACE answers a poll in about 30 ms. Do not let a
                    # command, such as a stop, wait for the next poll.
                    deadline = time.monotonic() + 0.5
                    time.sleep(0.1)
                    while self._queue.empty() and time.monotonic() < deadline:
                        time.sleep(0.02)
            except Exception as e:
                logging.error("ACE v2 Writer error: %s", str(e))
                time.sleep(0.5)


    def _reader(self, port, ready):
        if self._is_v2:
            # The handshake can take more than a second, so it must not run
            # in the reactor. The writer waits for it.
            try:
                self._v2_handshake(port)
            finally:
                ready.set()
            self._reader_v2(port)
            return
        while self._is_current_port(port):
            try:
                header = port.read(2)
                if header != b"\xFF\xAA": continue
                len_bytes = port.read(2)
                if len(len_bytes) < 2: continue
                payload_len = struct.unpack('@H', len_bytes)[0]
                full_payload = port.read(payload_len + 3)
                json_str = full_payload[:payload_len].decode('utf-8', errors='ignore')

                response = json.loads(json_str)
                msg_id = response.get('id')
                if msg_id in self._callback_map:
                    callback = self._callback_map.pop(msg_id)
                    callback(self, response)
            except:
                time.sleep(0.1)


    def _reader_v2(self, port):
        rx_buf = bytearray()
        while self._is_current_port(port):
            try:
                n = port.in_waiting
                if n:
                    rx_buf.extend(port.read(n))
                else:
                    time.sleep(0.02)
                if not rx_buf:
                    continue
                packets, rx_buf = ace2_protocol.parse_stream(rx_buf)
                for p in packets:
                    if not p['is_resp']:
                        continue
                    entry = self._v2_callback_map.pop(p['seq'], None)
                    if not entry:
                        continue
                    callback, decoder = entry
                    try:
                        response = (decoder(p['payload'])
                                    if decoder else {'code': 0, 'msg': ''})
                    except Exception as e:
                        logging.error(
                            "ACE: v2 decode error for cmd 0x%02X: %s",
                            p['cmd'], e)
                        response = {'code': 0, 'msg': ''}
                    response['id'] = p['seq']
                    if callback:
                        try:
                            callback(self, response)
                        except Exception as e:
                            logging.error(
                                "ACE: v2 callback error: %s\n%s",
                                e, traceback.format_exc())
            except Exception as e:
                logging.error("ACE: v2 reader error: %s", e)
                time.sleep(0.1)


    def dwell(self, delay):
        toolhead = self.printer.lookup_object('toolhead')
        toolhead.dwell(delay)


    def set_slot_rfid_info(self, index, load=False):
        """Send the tag details to the printer, then load the spool if load
        is set and _start_auto_load allows it."""
        def _callback(_ace_ref, resp):
            if not resp or 'result' not in resp:
                return

            s = resp.get('result', {})

            # Surface the raw fields the MMU reported so users can sanity-check
            # them in klippy.log without enabling debug logging. Diameter is
            # the most common thing to verify (should read ~1.75 mm).
            logging.info(
                "ACE: filament_info slot=%d sku=%s type=%s brand=%s "
                "diameter=%s color=%s total=%s remainder=%s format=%s rfid=%s",
                index, s.get('sku'), s.get('type'), s.get('brand'),
                s.get('diameter'), s.get('color'), s.get('total'),
                s.get('remainder'), s.get('format'), s.get('rfid'))
            if s.get('unknown'):
                logging.info("ACE: filament_info slot=%d unknown fields: %s",
                             index, s['unknown'])

            if s.get('rfid', 1) != 2:
                slots = self._info.get('slots') or []
                if index < len(slots) and slots[index].get('rfid') == 1:
                    # Still reading the tag, or no tag
                    self._unread_tags.add(index)
                return
            self._last_ace_tag[index] = _tag_key(s)
            self._save_tag(index, s)

            sku = s.get('sku')
            f_type = s.get('type')
            brand = s.get('brand')
            if self._is_v2:
                sku, f_type, brand = _parse_ace2_tag(sku, f_type)
            color_list = s.get('color', [0, 0, 0])
        
            r, g, b = color_list[0], color_list[1], color_list[2]
            rgb_packed = "%02X%02X%02X" % (r, g, b)
            rgb_ipacked = (r << 16) | (g << 8) | b
            colors_raw = s.get('colors', [[0, 0, 0, 255]])
            alpha = colors_raw[0][3] if colors_raw and len(colors_raw[0]) > 3 else 255
            alpha_hex = "%02X" % alpha
            filament_detect = self.printer.lookup_object('filament_detect', None)

            if brand.lower() == "ac":
                filament_info = f_type.split(" ", 1)
                f_type = filament_info[0]
                brand = filament_info[1] if len(filament_info) > 1 else ""
                sku = "Anycubic"

            if self.force_generic or self.check_rfid_status():
                if sku.lower() != "snapmaker":
                    sku = "Generic"

            if sku.lower() != "snapmaker" and brand.lower() == "basic":
                brand = ""

            if filament_detect is None:
                command = (
                    f"SET_PRINT_FILAMENT_CONFIG "
                    f"CONFIG_EXTRUDER={index} "
                    f"VENDOR='{sku}' "
                    f"FILAMENT_TYPE='{f_type}' "
                    f"FILAMENT_SUBTYPE='{brand}' "
                    f"FILAMENT_COLOR_RGBA={rgb_packed}{alpha_hex}")
                self.gcode.run_script_from_command(command)
            else:
                length_map = {330:1000, 247:750, 198:600, 165:500, 82:250}
                total_len = s.get('total')
                info = copy.deepcopy(filament_protocol.FILAMENT_INFO_STRUCT)
                info['VERSION'] = 1
                info['VENDOR'] = sku
                info['MANUFACTURER'] = sku
                info['MAIN_TYPE'] = f_type
                info['SUB_TYPE'] = brand
                info['COLOR_NUMS'] = 1
                info['RGB_1'] = rgb_ipacked
                try:
                    info['ALPHA'] = max(0x00, min(0xFF, int(alpha)))
                except (ValueError, TypeError):
                    info['ALPHA'] = 0xFF
                info['ARGB_COLOR'] = info['ALPHA'] << 24 | info['RGB_1']
                info['OFFICIAL'] = True
                info['LENGTH'] = total_len
                try:
                    info['DIAMETER'] = int(round(float(s.get('diameter', 1.75)) * 100))
                except:
                    info['DIAMETER'] = 175
                try:
                    info['WEIGHT'] = int(length_map.get(total_len, 1000))
                except:
                    info['WEIGHT'] = 1000
                try:
                    info['HOTEND_MIN_TEMP'] = int(s.get('extruder_temp', {}).get('min', 190))
                    info['HOTEND_MAX_TEMP'] = int(s.get('extruder_temp', {}).get('max', 220))
                except:
                    info['HOTEND_MIN_TEMP'] = 0
                    info['HOTEND_MAX_TEMP'] = 0
                try:
                    bed_min_temp = int(s.get('hotbed_temp', {}).get('min', 50))
                    bed_max_temp = int(s.get('hotbed_temp', {}).get('max', 60))
                    info['BED_TEMP'] = bed_min_temp if bed_min_temp > 0 else bed_max_temp
                except:
                    info['BED_TEMP'] = 0
                info['FIRST_LAYER_TEMP'] = info['HOTEND_MIN_TEMP']
                info['OTHER_LAYER_TEMP'] = info['HOTEND_MIN_TEMP']
                info['MF_DATE'] = datetime.now().strftime("%Y%m%d")
                info['CARD_UID'] = [random.randint(0, 255) for _ in range(7)]
                filament_detect._filament_info_update(index, info, is_clear=True)
            if load:
                # This runs in the reader thread
                self.reactor.register_async_callback(
                    lambda e: self._start_auto_load(index))

        self.send_request(request={"method": "get_filament_info", "params": {"index": index}}, callback=_callback)
        

    def clear_slot_rfid_info(self, index):
        filament_detect = self.printer.lookup_object('filament_detect', None)
        if filament_detect is None:
            command = f"SET_PRINT_FILAMENT_CONFIG CONFIG_EXTRUDER={index} VENDOR='' FILAMENT_TYPE='' FILAMENT_SUBTYPE='' FILAMENT_COLOR_RGBA=000000FF"
            self.gcode.run_script_from_command(command)
        else:
            info = copy.deepcopy(filament_protocol.FILAMENT_INFO_STRUCT)
            filament_detect._filament_info_update(index, info, is_clear=True)


    def _check_dryer_connection(self, gcmd):
        # A queued request would start the dryer when the ACE comes back
        if not self._connected:
            raise gcmd.error('ACE not connected')


    def _report_dryer_error(self, response):
        # Runs in the reader thread, where raising gcmd.error reaches nobody
        if not response.get('code'):
            return False
        self._dryer_error = (response.get('msg')
                             or 'error code %s' % response['code'])
        self.gcode.respond_raw('!! ACE dryer: %s' % self._dryer_error)
        return True


    cmd_ACE_START_DRYING_help = 'Start ACE filament dryer'
    def cmd_ACE_START_DRYING(self, gcmd):
        temperature = gcmd.get_int('TEMPERATURE')
        duration = gcmd.get_int('DURATION', 240)
        if duration <= 0:
            raise gcmd.error('Wrong duration')
        if temperature <= 0 or temperature > self.max_dryer_temp:
            raise gcmd.error('Wrong temperature')
        self._check_dryer_connection(gcmd)
        self._dryer_error = None
        def callback(self, response):
            if self._report_dryer_error(response):
                return
            self.gcode.respond_info('Started ACE drying at %d°C for %d minutes' % (temperature, duration))
        self.send_request(request = {"method": "drying", "params": {"temp":temperature, "fan_speed": 7000, "duration": duration}}, callback = callback)


    cmd_ACE_STOP_DRYING_help = 'Stop ACE filament dryer'
    def cmd_ACE_STOP_DRYING(self, gcmd):
        self._check_dryer_connection(gcmd)
        self._dryer_error = None
        def callback(self, response):
            if self._report_dryer_error(response):
                return
            self.gcode.respond_info('Stopped ACE drying')
        self.send_request(request = {"method":"drying_stop"}, callback = callback)


    cmd_ACE_GET_TEMP_help = ('Read ACE 2 Pro internal temperatures and '
                             'humidity (ACE 1 Pro: not available)')
    def cmd_ACE_GET_TEMP(self, gcmd):
        if not self._is_v2:
            gcmd.respond_info("ACE_GET_TEMP: Not available on ACE 1 Pro")
            return
        if not self._connected:
            gcmd.respond_info("ACE_GET_TEMP: ACE not connected")
            return

        def callback(_ace, response):
            if not response or 'result' not in response:
                self.gcode.respond_info(
                    "ACE_GET_TEMP: no response from device")
                return
            r = response['result']
            self.gcode.respond_info(
                "ACE 2 Pro temperatures:\n"
                "  Box 1: %.1f C    Box 2: %.1f C\n"
                "  PTC 1: %.1f C    PTC 2: %.1f C\n"
                "  Env:   %.1f C    Humidity: %.1f %%"
                % (r.get('box1_temp', 0.0), r.get('box2_temp', 0.0),
                   r.get('ptc1_temp', 0.0), r.get('ptc2_temp', 0.0),
                   r.get('env_temp', 0.0), r.get('env_humidity', 0.0)))

        self.send_request(request={'method': 'get_temp'}, callback=callback)


    cmd_ACE_GET_STATUS_help = ('Snapshot of ACE connection / device / '
                               'slot / dryer / feed-assist state')
    def cmd_ACE_GET_STATUS(self, gcmd):
        # Header and connection state.
        version = 'ACE 2 Pro' if self._is_v2 else 'ACE 1 Pro'
        lines = [
            "ACE Status",
            "  Device:    %s on %s @ %d baud"
            % (version, self.serial_name, self.baud),
            "  Connected: %s" % ('yes' if self._connected else 'no'),
        ]
        if self._is_v2:
            lines.append("  Firmware:  %s" % (
                self._firmware or 'unknown, the ACE 2 did not report it'))

        if not self._connected:
            gcmd.respond_info("\n".join(lines))
            return

        # _info is populated by the regular get_status polling
        # (every ~0.5 s) via _handle_status_update; reading the cache
        # is fine here -- no need for an async round-trip.
        info = self._info or {}
        if not info:
            lines.append("  (no status data yet -- polling may "
                         "not have completed first round)")
            gcmd.respond_info("\n".join(lines))
            return

        # Work state + temps.
        lines.append("  Work:      %s" % info.get('status', '?'))
        temp = info.get('temp')
        humidity = info.get('humidity')
        lines.append(
            "  Box temp:  %s C    Humidity: %s %%"
            % (temp if temp is not None else '?',
               humidity if humidity is not None else '?'))

        # Dryer.
        dryer = info.get('dryer_status') or info.get('dryer') or {}
        if dryer:
            def _fmt_sec(val):
                try:
                    s = int(val)
                except (TypeError, ValueError):
                    return str(val)
                h, rem = divmod(s, 3600)
                m, sec = divmod(rem, 60)
                return "%02d:%02d:%02d" % (h, m, sec)
            lines.append(
                "  Dryer:     %s (target=%s C, duration=%s, remain=%s)"
                % (dryer.get('status', '?'),
                   dryer.get('target_temp', '?'),
                   _fmt_sec(dryer.get('duration', '?')),
                   _fmt_sec(dryer.get('remain_time',
                                      dryer.get('remain', '?')))))

        # Slot table.
        rfid_names = {
            0: 'empty', 1: 'unknown',
            2: 'identified', 3: 'identifying',
        }
        slots = info.get('slots') or []
        lines.append("")
        lines.append("Slots:")
        for i in range(4):
            slot = slots[i] if i < len(slots) else {}
            slot_status = slot.get('status', '-')
            rfid = slot.get('rfid')
            rfid_label = rfid_names.get(rfid, str(rfid))
            row = ("  %d: status=%-12s filament=%s"
                   % (i, slot_status, rfid_label))
            if i in self._assist_active_slots:
                row += "  assist=%s" % self._assist_mode_per_slot.get(i, '?')
            lines.append(row)

        # filament_feed channel state (the U1's per-channel state machine).
        fd = self.printer.lookup_object('filament_detect', None)
        feed_objs = (getattr(fd, 'filament_feed_objects', None) or []
                     if fd is not None else [])
        if feed_objs:
            lines.append("")
            lines.append("filament_feed channels:")
            for obj_name, f_obj in feed_objs:
                states = getattr(f_obj, 'channel_state', None) or []
                fchans = getattr(f_obj, 'filament_ch', None) or []
                for ch in range(len(states)):
                    extruder = (fchans[ch] if ch < len(fchans) else '?')
                    lines.append(
                        "  %s ch=%d  extruder=%s  stage=%s"
                        % (obj_name, ch, extruder, states[ch]))

        # Feed-assist control state.
        eventtime = self.reactor.monotonic()
        try:
            cur_velocity = self._get_extruder_velocity()
        except Exception:
            cur_velocity = 0.0
        lines.append("")
        lines.append("Feed assist:")
        lines.append(
            "  enabled=%s  idle_timeout=%ss  active_slots=%s"
            % (self.enable_feed_assist,
               self.feed_assist_idle_timeout,
               sorted(self._assist_active_slots) or '[]'))
        slot_ages = {
            s: '%.2fs' % (eventtime - t)
            for s, t in self._last_extrusion_times.items()
        }
        lines.append(
            "  toolhead_velocity=%+.3f mm/s  last_extrusion_ages=%s"
            % (cur_velocity, slot_ages or 'n/a'))

        gcmd.respond_info("\n".join(lines))


    cmd_SET_FILAMENT_CONFIG_help = 'Set filament information'
    def cmd_SET_FILAMENT_CONFIG(self, gcmd):
        channel = gcmd.get_int('CHANNEL')
        vendor = gcmd.get('VENDOR', '')
        filament_type = gcmd.get('TYPE', '')
        subtype = gcmd.get('SUBTYPE', '')
        color = gcmd.get('COLOR', '000000')
        alpha = gcmd.get('ALPHA', 'FF')
        official = gcmd.get('OFFICIAL', 'false').lower()
        length = gcmd.get_int('LENGTH', 330)
        diameter = gcmd.get_int('DIAMETER', 175)
        weight = gcmd.get_int('WEIGHT', 1000)
        extruder_temp_min = gcmd.get_int('EXT_TEMP_MIN', 190)
        extruder_temp_max = gcmd.get_int('EXT_TEMP_MAX', 220)
        hotbed_temp_min = gcmd.get_int('BED_TEMP_MIN', 50)
        hotbed_temp_max = gcmd.get_int('BED_TEMP_MAX', 60)
        
        if self.force_generic or self.check_rfid_status():
            if vendor.lower() != "snapmaker":
                vendor = "Generic"
        
        if vendor.lower() != "snapmaker" and subtype.lower() == "basic":
            subtype = ""

        if channel < 0 or channel >= 4:
            raise gcmd.error("ACE channel{} is out of range[0, 3]".format(channel))
 
        filament_detect = self.printer.lookup_object('filament_detect')
        if filament_detect is None:
            command = (
                f"SET_PRINT_FILAMENT_CONFIG "
                f"CONFIG_EXTRUDER={channel} "
                f"VENDOR='{vendor}' "
                f"FILAMENT_TYPE='{filament_type}' "
                f"FILAMENT_SUBTYPE='{subtype}' "
                f"FILAMENT_COLOR_RGBA={color}{alpha}")
            self.gcode.run_script_from_command(command)
        else:
            info = copy.deepcopy(filament_protocol.FILAMENT_INFO_STRUCT)
            info['VERSION'] = 1
            info['VENDOR'] = vendor
            info['MANUFACTURER'] = vendor
            info['MAIN_TYPE'] = filament_type
            info['SUB_TYPE'] = subtype
            info['COLOR_NUMS'] = 1
            info['RGB_1'] = int(color, 16)
            info['ALPHA'] = int(alpha, 16)
            info['ARGB_COLOR'] = (int(alpha, 16) << 24) | int(color, 16)
            info['OFFICIAL'] = official in ['true', '1', 'yes']
            info['LENGTH'] = length
            info['DIAMETER'] = diameter
            info['WEIGHT'] = weight
            info['HOTEND_MIN_TEMP'] = extruder_temp_min
            info['HOTEND_MAX_TEMP'] = extruder_temp_max
            info['BED_TEMP'] = hotbed_temp_min if hotbed_temp_min > 0 else hotbed_temp_max
            info['FIRST_LAYER_TEMP'] = info['HOTEND_MIN_TEMP']
            info['OTHER_LAYER_TEMP'] = info['HOTEND_MIN_TEMP']
            info['MF_DATE'] = datetime.now().strftime("%Y%m%d")
            info['CARD_UID'] = [random.randint(0, 255) for _ in range(7)]
            filament_detect._filament_info_update(channel, info, is_clear=True)
            self.gcode.respond_info(str(info))


def load_config(config):
    return AceDevice(config)
    