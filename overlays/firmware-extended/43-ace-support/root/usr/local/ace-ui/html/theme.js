// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-PackageHomePage: https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware

'use strict';

// Loaded in the head, so the page is not drawn in the wrong mode first
(() => {
    const KEY = 'ace-ui-theme';
    const browserDark = matchMedia('(prefers-color-scheme: dark)');

    // The browser decides until the user picks a mode
    function current() {
        return localStorage.getItem(KEY) || (browserDark.matches ? 'dark' : 'light');
    }

    function other() {
        return current() === 'dark' ? 'light' : 'dark';
    }

    function apply() {
        document.documentElement.dataset.theme = current();
        const button = document.getElementById('theme');
        if (!button) return;
        button.title = `Switch to ${other()} mode`;
        button.setAttribute('aria-label', button.title);
    }

    apply();
    browserDark.addEventListener('change', apply);
    document.addEventListener('DOMContentLoaded', () => {
        apply();
        document.getElementById('theme').addEventListener('click', () => {
            localStorage.setItem(KEY, other());
            apply();
        });
    });
})();
