// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-PackageHomePage: https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware

'use strict';

// Loaded in the head, so the page is not drawn in the wrong mode first
(() => {
    const KEY = 'ace-ui-theme';
    const browserDark = matchMedia('(prefers-color-scheme: dark)');
    const saved = () => localStorage.getItem(KEY) || 'auto';

    function apply() {
        const mode = saved();
        document.documentElement.dataset.theme =
            mode === 'auto' ? (browserDark.matches ? 'dark' : 'light') : mode;
    }

    apply();
    browserDark.addEventListener('change', apply);
    document.addEventListener('DOMContentLoaded', () => {
        const select = document.getElementById('theme');
        select.value = saved();
        select.addEventListener('change', () => {
            if (select.value === 'auto') localStorage.removeItem(KEY);
            else localStorage.setItem(KEY, select.value);
            apply();
        });
    });
})();
