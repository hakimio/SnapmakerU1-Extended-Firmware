// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-PackageHomePage: https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware

'use strict';

const POLL_MS = 2000;
const START_TIMEOUT_MS = 15000;
const MIN_TEMP = 35;

const SLOT_STATUS = {
    ready: ['Ready', 'ok'],
    empty: ['Empty', ''],
    preload: ['Preloading', 'active'],
    feeding: ['Feeding', 'active'],
    unwinding: ['Rewinding', 'active'],
    assisting: ['Assisting', 'active'],
    feed_error: ['Feed error', 'error'],
    rollback_error: ['Rewind error', 'error'],
    assist_error: ['Assist error', 'error'],
    preload_error: ['Preload error', 'error'],
    stuck: ['Filament stuck', 'error'],
    tangled: ['Filament tangled', 'error'],
    motor_error: ['Motor error', 'error'],
    error: ['Error', 'error'],
};

const DRYER_STATUS = {
    stop: 'Off',
    free: 'Off',
    drying: 'Drying',
    starting: 'Heating up',
    keeping: 'Drying',
    stopping: 'Stopping',
    ptc_error: 'Heater error',
    ntc_error: 'Temperature sensor error',
};

const $ = (id) => document.getElementById(id);

let ws = null;
let requestId = 1;
const pending = new Map();
let pollTimer = null;
let polling = false;
let lastDryer = null;
let sending = false;
// Set while waiting for the ACE to act on a command: {active, until}
let expected = null;

// ── Moonraker ─────────────────────────────────────────────────────────────

// Fluidd keeps its login as `user-token-<instance>`
function getToken() {
    const key = `user-token-${location.host.replace(/[^a-zA-Z0-9]/g, '_')}`;
    const token = localStorage.getItem(key);
    if (token) return token;
    const other = Object.keys(localStorage).find((k) => k.startsWith('user-token-'));
    return other ? localStorage.getItem(other) : null;
}

function rpc(method, params, timeoutMs) {
    return new Promise((resolve, reject) => {
        if (!ws || ws.readyState !== WebSocket.OPEN) {
            reject(new Error('No connection to the printer'));
            return;
        }
        const id = requestId++;
        const timer = setTimeout(() => {
            pending.delete(id);
            const error = new Error('The printer did not answer');
            error.timeout = true;
            reject(error);
        }, timeoutMs);
        pending.set(id, { resolve, reject, timer });
        ws.send(JSON.stringify({ jsonrpc: '2.0', method, params, id }));
    });
}

function connect() {
    const token = getToken();
    ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/websocket`);
    ws.onopen = () => {
        // Go on when this fails: an expired login does not matter on a trusted device
        rpc('server.connection.identify', {
            client_name: 'ace-ui',
            version: '1.0.0',
            type: 'web',
            url: location.href,
            ...(token && { access_token: token }),
        }, 10000).then(poll, poll);
    };
    ws.onmessage = (event) => {
        const message = JSON.parse(event.data);
        const request = pending.get(message.id);
        if (!request) return;
        pending.delete(message.id);
        clearTimeout(request.timer);
        if (message.error) request.reject(message.error);
        else request.resolve(message.result);
    };
    ws.onclose = () => {
        clearTimeout(pollTimer);
        for (const request of pending.values()) {
            clearTimeout(request.timer);
            request.reject(new Error('The connection to the printer was lost'));
        }
        pending.clear();
        showNotice('Offline', 'No connection to the printer. Trying again.', 'error');
        setTimeout(connect, 3000);
    };
}

async function poll() {
    clearTimeout(pollTimer);
    if (polling || document.hidden) return;
    polling = true;
    try {
        const result = await rpc('printer.objects.query',
            { objects: { ace_device: null, webhooks: null } }, 10000);
        render(result.status || {});
    } catch (error) {
        showQueryError(error);
    } finally {
        polling = false;
    }
    clearTimeout(pollTimer);
    if (ws.readyState === WebSocket.OPEN) pollTimer = setTimeout(poll, POLL_MS);
}

function errorText(error) {
    const text = String((error && error.message) || error);
    try {
        return JSON.parse(text).msg || text;
    } catch (_) {
        return text;
    }
}

// ── Page states ───────────────────────────────────────────────────────────

function setBadge(element, text, kind) {
    element.textContent = text;
    element.className = `badge ${kind || ''}`;
}

// Hides the ACE values, so old ones are never shown as current
function showNotice(state, text, kind) {
    setBadge($('state'), state, kind);
    $('notice').replaceChildren(...[].concat(text));
    $('notice').hidden = false;
    $('ace').hidden = true;
    lastDryer = null;
    expected = null;
    setMessage('');
}

function showQueryError(error) {
    if (ws.readyState !== WebSocket.OPEN) return;
    if (error.code === 401) {
        showNotice('Login required', 'Log in to Fluidd on this printer, then reload this page.', 'error');
    } else {
        showNotice('Unavailable', `The state cannot be read: ${errorText(error)}`, 'error');
    }
}

function render(status) {
    const ace = status.ace_device;
    const klipper = status.webhooks || {};
    if (!ace || !ace.state) {
        if (klipper.state && klipper.state !== 'ready') {
            showNotice('Klipper not ready', klipper.state_message || 'Klipper is starting.', 'error');
            return;
        }
        const link = document.createElement('a');
        link.href = '/firmware-config/';
        link.textContent = 'Firmware Config';
        showNotice('Disabled', ['Ace Mod is not enabled. Enable it in ', link, ' under Ace Mod.']);
        return;
    }
    if (ace.state === 'disconnected') {
        showNotice('Not connected', 'No ACE is connected. Check its power and USB cable. '
            + 'If you connected it after the printer started, restart Klipper.', 'error');
        return;
    }
    if (ace.state === 'not_responding') {
        showNotice('Not responding', 'The ACE is connected but has stopped sending its state.', 'error');
        return;
    }
    if (ace.state !== 'connected') {
        showNotice('Waiting', 'Waiting for the first report from the ACE.');
        return;
    }
    setBadge($('state'), 'Connected', 'ok');
    $('notice').hidden = true;
    $('ace').hidden = false;
    renderDevice(ace);
    renderDryer(ace.dryer);
    $('slots').replaceChildren(...[0, 1, 2, 3].map((i) => slotCard(i, ace.slots[i])));
}

// ── Values ────────────────────────────────────────────────────────────────

function unit(value, suffix) {
    return value === null || value === undefined ? null : `${value}${suffix}`;
}

function capitalize(text) {
    return text ? text[0].toUpperCase() + text.slice(1).replace(/_/g, ' ') : null;
}

function range(limits, suffix) {
    const { min, max } = limits || {};
    if (!min && !max) return null;
    return min && max && min !== max ? `${min}–${max}${suffix}` : `${min || max}${suffix}`;
}

function setValues(list, values) {
    list.replaceChildren(...values.map(([name, value]) => {
        const row = document.createElement('div');
        const dt = document.createElement('dt');
        const dd = document.createElement('dd');
        dt.textContent = name;
        dd.textContent = value ?? 'Unavailable';
        if (value === null || value === undefined) dd.className = 'none';
        row.append(dt, dd);
        return row;
    }));
}

function renderDevice(ace) {
    const t = ace.temperatures || {};
    $('model').textContent = ace.model;
    const values = [
        ['State', capitalize(ace.work_status)],
        ['Temperature', unit(ace.temperature, ' °C')],
        ['Humidity', unit(ace.humidity, ' %')],
        ['Feeder mode', ace.feeder_mode ? 'On' : 'Off'],
        ['Feed assist', ace.feed_assist ? 'On' : 'Off'],
    ];
    // Only the ACE 2 has these sensors
    if (ace.model === 'ACE 2 Pro') {
        values.push(
            ['Box 1', unit(t.box1_temp, ' °C')],
            ['Box 2', unit(t.box2_temp, ' °C')],
            ['Heater 1', unit(t.ptc1_temp, ' °C')],
            ['Heater 2', unit(t.ptc2_temp, ' °C')],
            ['Environment', unit(t.env_temp, ' °C')]);
    }
    setValues($('device'), values);
}

function slotCard(index, slot) {
    const card = document.createElement('div');
    card.className = 'slot';
    const title = document.createElement('h3');
    const badge = document.createElement('span');
    title.append(`Slot ${index + 1}`, badge);
    card.append(title);
    if (!slot) {
        setBadge(badge, 'Unavailable');
        return card;
    }
    const [label, kind] = SLOT_STATUS[slot.status] || [capitalize(slot.status) || 'Unavailable', ''];
    setBadge(badge, label, kind);

    const empty = slot.status === 'empty';
    const filament = slot.filament;
    const name = document.createElement('div');
    name.className = 'filament';
    if (filament) {
        if (filament.color) {
            const swatch = document.createElement('span');
            swatch.className = 'swatch';
            swatch.style.background = filament.color;
            swatch.title = filament.color;
            name.append(swatch);
        }
        name.append(filament.type || 'Unknown type');
    } else if (empty) {
        name.append('No filament');
    } else if (slot.rfid === 2) {
        name.append('Reading the filament details');
    } else if (slot.rfid === 3) {
        name.append('Reading the RFID tag');
    } else {
        name.append('Filament without a known RFID tag');
    }
    card.append(name);

    if (empty) return card;
    const values = [];
    if (filament) {
        values.push(
            ['Brand', filament.brand === 'AC' ? 'Anycubic' : filament.brand],
            ['SKU', filament.sku],
            ['Color', filament.color],
            ['Spool length', unit(filament.total, ' m')],
            ['Remaining', unit(filament.remainder, ' m')],
            ['Nozzle', range(filament.extruder_temp, ' °C')],
            ['Bed', range(filament.hotbed_temp, ' °C')]);
    }
    if (slot.assist) values.push(['Assist', slot.assist === 'unwind' ? 'Rewinding' : 'Feeding']);
    const list = document.createElement('dl');
    list.className = 'values';
    setValues(list, values);
    card.append(list);
    return card;
}

// ── Dryer ─────────────────────────────────────────────────────────────────

function remainingTime(seconds) {
    if (seconds === null || seconds === undefined) return null;
    const minutes = Math.ceil(seconds / 60);
    return minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

function setMessage(text, isError) {
    // Assigning the same text again would make screen readers repeat it
    if ($('dry-message').textContent !== text) $('dry-message').textContent = text;
    $('dry-message').className = isError ? 'error' : '';
}

function updateButtons() {
    const busy = sending || expected !== null;
    const running = lastDryer && (lastDryer.active || lastDryer.status === 'stopping');
    $('start').disabled = !lastDryer || busy || running;
    // Stays available when the state looks wrong, because it only turns heat off
    $('stop').disabled = !lastDryer || sending;
}

function renderDryer(dryer) {
    lastDryer = dryer;
    const failed = /_error$/.test(dryer.status || '');
    setBadge($('dryer-state'),
        DRYER_STATUS[dryer.status] || capitalize(dryer.status) || 'Unavailable',
        failed ? 'error' : dryer.active ? 'active' : '');
    $('dryer').hidden = !dryer.active;
    setValues($('dryer'), [
        ['Target', unit(dryer.target_temp, ' °C')],
        ['Time left', remainingTime(dryer.remain_time)],
    ]);

    const min = Math.min(MIN_TEMP, dryer.max_temp);
    for (const input of [$('temp'), $('temp-range')]) {
        if (Number(input.max) !== dryer.max_temp || Number(input.min) !== min) {
            input.min = min;
            input.max = dryer.max_temp;
            if (Number(input.value) > dryer.max_temp) input.value = dryer.max_temp;
        }
    }

    if (dryer.error && !sending) {
        expected = null;
        setMessage(`The ACE refused the command: ${dryer.error}`, true);
    } else if (expected) {
        if (dryer.active === expected.active) {
            expected = null;
            setMessage('');
        } else if (Date.now() > expected.until) {
            setMessage(expected.active ? 'The ACE did not start drying.'
                : 'The ACE still reports that it is drying.', true);
            expected = null;
        }
    }
    updateButtons();
}

async function sendDryerCommand(script, active, message) {
    sending = true;
    expected = null;
    setMessage(message);
    updateButtons();
    try {
        await rpc('printer.gcode.script', { script }, 30000);
        expected = { active, until: Date.now() + START_TIMEOUT_MS };
    } catch (error) {
        setMessage(error.timeout
            ? 'The printer is busy. It runs the command when it is free.'
            : errorText(error), true);
    }
    sending = false;
    updateButtons();
    poll();
}

$('temp-range').addEventListener('input', () => { $('temp').value = $('temp-range').value; });
$('temp').addEventListener('input', () => { $('temp-range').value = $('temp').value; });
$('dry-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const temperature = parseInt($('temp').value, 10);
    const duration = parseInt($('duration').value, 10);
    sendDryerCommand(`ACE_START_DRYING TEMPERATURE=${temperature} DURATION=${duration}`,
        true, `Starting the dryer at ${temperature} °C`);
});
$('stop').addEventListener('click', () => {
    sendDryerCommand('ACE_STOP_DRYING', false, 'Stopping the dryer');
});
document.addEventListener('visibilitychange', () => {
    if (!document.hidden && ws.readyState === WebSocket.OPEN) poll();
});

connect();
