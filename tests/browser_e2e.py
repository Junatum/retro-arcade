#!/usr/bin/env python3
"""Real HTTP+Chromium smoke test; requires Playwright only in developer/CI tests.

No copyrighted game assets, no frontend build, and no access to external hosts.
"""
from __future__ import annotations
import functools
import io
import http.server
import os
from pathlib import Path
import shutil
import threading
import zipfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / 'web'


class SilentHandler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map,
                      '.js': 'text/javascript', '.wasm': 'application/wasm'}

    def log_message(self, *_args):
        pass


def synthetic_nes_rom():
    # Original no-op ROM, created in memory. JMP $8000 with reset vector $8000.
    header = bytearray(b'NES\x1a') + bytearray([1, 1, 2, 0]) + bytearray(8)
    prg = bytearray(16384)
    prg[:3] = b'\x4c\x00\x80'
    prg[0x3FFA:0x4000] = b'\x00\x80\x00\x80\x00\x80'
    return bytes(header + prg + bytearray(8192))


class BrowserSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError('Install playwright to run real browser E2E') from exc
        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(SilentHandler, directory=str(WEB)))
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f'http://127.0.0.1:{cls.server.server_port}/'
        cls.pl = sync_playwright().start()
        executable = os.environ.get('CHROMIUM_PATH') or shutil.which('chromium') or shutil.which('chromium-browser')
        kwargs = {'headless': True, 'args': ['--no-sandbox']}
        if executable:
            kwargs['executable_path'] = executable
        cls.browser = cls.pl.chromium.launch(**kwargs)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pl.stop()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)

    def choose_platform(self, page, system_id):
        """Select a stable platform ID instead of a reorderable list position."""
        button = page.locator(f'#systems button[data-system="{system_id}"]')
        self.assertEqual(button.count(), 1, f'Expected one {system_id} platform')
        button.click()
        self.assertEqual(button.get_attribute('aria-pressed'), 'true')

    def test_footer_uses_browser_year_on_page_load(self):
        page = self.browser.new_page(timezone_id='Asia/Seoul')
        try:
            for instant, year in [('2029-12-31T14:59:59Z', 2029), ('2029-12-31T15:00:00Z', 2030)]:
                page.clock.set_fixed_time(instant)
                page.goto(self.url)
                self.assertIn(f'© {year} SmartSafeHub contributors · GPL-3.0-or-later',
                              page.locator('footer').inner_text())
        finally:
            page.close()

    def test_initialization_and_demo_in_desktop_and_mobile(self):
        for width in (1280, 390, 320):
            with self.subTest(width=width):
                page = self.browser.new_page(viewport={'width': width, 'height': 840})
                failures = []
                page.on('pageerror', lambda error: failures.append(str(error)))
                page.on('request', lambda req: failures.append(f'external request: {req.url}') if not req.url.startswith(self.url) else None)
                try:
                    page.goto(self.url, wait_until='networkidle')
                    self.assertEqual(page.locator('#systems button').count(), 10)
                    guide = page.locator('#control-help')
                    self.assertGreaterEqual(guide.evaluate('el => parseFloat(getComputedStyle(el).fontSize)'), 16)
                    self.assertIn('W / S', guide.inner_text())
                    self.assertLessEqual(guide.evaluate('el => el.scrollWidth - el.clientWidth'), 0)
                    self.assertEqual(page.locator('#demo').is_visible(), True)
                    self.choose_platform(page, 'nes')
                    self.assertIn('Enter(START)', guide.inner_text())
                    self.assertEqual(page.locator('#demo').is_visible(), False)
                    self.choose_platform(page, 'chip8')
                    page.locator('#demo').click()
                    self.assertTrue(page.locator('#player-section').is_visible())
                    self.assertEqual(page.locator('#game canvas').count(), 1)
                    self.assertFalse(page.evaluate('document.documentElement.scrollWidth > window.innerWidth + 2'))
                    self.assertEqual(failures, [], f'{width}px console/network failures')
                finally:
                    page.close()

    def test_arcade_accepts_compiled_machine_ids_only_before_loading(self):
        # No game assets, emulator JS or WASM are required for this UI contract.
        page = self.browser.new_page(viewport={'width': 390, 'height': 844})
        try:
            page.goto(self.url, wait_until='networkidle')
            self.choose_platform(page, 'mame')
            self.assertIn('호환되는 .zip', page.locator('#rom-help').inner_text())
            page.locator('#rom-file').set_input_files({
                'name': 'tetris.zip', 'mimeType': 'application/zip',
                'buffer': b'PK\x03\x04' + bytes(64),
            })
            self.assertFalse(page.locator('#play').is_enabled())
            self.assertIn('지원하지 않는', page.locator('#notice').inner_text())
            self.assertEqual(page.locator('iframe').count(), 0)
            page.locator('#rom-file').set_input_files({
                'name': 'mooncrst.zip', 'mimeType': 'application/zip',
                'buffer': b'PK\x03\x04' + bytes(64),
            })
            self.assertTrue(page.locator('#play').is_enabled())
            self.assertEqual(page.locator('iframe').count(), 0)
        finally:
            page.close()

    def test_mame_real_wasm_initializes_without_copyrighted_rom(self):
        """Run the actual bundled MAME JS/WASM in Chromium without game assets.

        A self-authored ZIP is mounted through the production ROM filesystem
        helper.  MAME's ROM-independent -listfull command then exercises its
        compiled machine registry.  This is NOT a gameplay/video/audio test.
        """
        with io.BytesIO() as memory:
            with zipfile.ZipFile(memory, 'w', zipfile.ZIP_STORED) as archive:
                archive.writestr('ci-diagnostic.txt', b'Retro Arcade original CI fixture; no game ROMs.\n')
            diagnostic_zip = list(memory.getvalue())

        page = self.browser.new_page(viewport={'width': 1024, 'height': 768})
        errors = []
        forbidden_requests = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.on('request', lambda request: forbidden_requests.append(request.url)
                if not request.url.startswith(self.url) else None)
        try:
            # Use the shipped CSP and actual bundled scripts; do not bypass CSP,
            # stub the WASM, or download binaries/drivers from a CDN.
            page.goto(self.url + 'mame/runner.html', wait_until='load')
            page.evaluate(r"""async (zipBytes) => {
                const { installRom } = await import('./runner.js');
                const output = document.createElement('output');
                output.id = 'mame-ci-result';
                output.textContent = 'MAME ROM-free smoke running';
                document.body.appendChild(output);
                let initialized = false;
                let mounted = false;
                const printed = [];
                const diagnostics = [];
                function update() {
                    if (initialized && mounted &&
                        /\bpacman\b/i.test(printed.join('\n')) &&
                        /\bgalaxian\b/i.test(printed.join('\n'))) {
                        output.dataset.result = 'pass';
                        output.textContent = 'MAME WASM initialized, local FS works, driver registry queried';
                    }
                }
                window.__mameCiDiagnostics = diagnostics;
                window.__mameCiOutput = printed;
                window.Module = {
                    arguments: ['-listfull'],
                    locateFile: name => new URL(name.endsWith('.wasm') ? './mame.wasm' : './' + name, location.href).href,
                    preRun: [function() {
                        installRom(window.Module, 'galaxian', new Uint8Array(zipBytes));
                        mounted = true;
                    }],
                    onRuntimeInitialized: () => { initialized = true; update(); },
                    onAbort: error => diagnostics.push('MAME abort: ' + String(error)),
                    print: line => { printed.push(String(line)); update(); },
                    printErr: line => diagnostics.push(String(line)),
                };
                const script = document.createElement('script');
                script.src = './mame.js';
                script.onerror = () => diagnostics.push('Unable to load local MAME JS');
                document.head.appendChild(script);
            }""", diagnostic_zip)
            try:
                page.locator('#mame-ci-result[data-result="pass"]').wait_for(state='attached', timeout=60000)
            except Exception as exc:
                stdout = page.evaluate('window.__mameCiOutput || []')
                stderr = page.evaluate('window.__mameCiDiagnostics || []')
                raise AssertionError(
                    f'Bundled MAME ROM-free WASM smoke failed; '
                    f'stdout={stdout[-12:]!r}; stderr={stderr[-12:]!r}; '
                    f'pageerrors={errors[-4:]!r}'
                ) from exc
            self.assertEqual(forbidden_requests, [], 'MAME must run fully offline')
            # A clean MAME command-line exit can generate an ExitStatus(0)
            # rejection in older Emscripten glue; no other JS errors are valid.
            unexpected = [error for error in errors
                          if not ('ExitStatus' in error and ('status: 0' in error or 'exit(0)' in error))]
            self.assertEqual(unexpected, [], f'Unexpected MAME browser errors: {unexpected}')
        finally:
            page.close()

    def test_blocked_browser_storage_displays_warning(self):
        context = self.browser.new_context()
        context.add_init_script("Object.defineProperty(window, 'indexedDB', {get(){throw new Error('blocked')}})")
        page = context.new_page()
        try:
            page.goto(self.url, wait_until='networkidle')
            self.choose_platform(page, 'nes')
            page.locator('#rom-file').set_input_files({'name':'blocked.nes','mimeType':'application/octet-stream','buffer':synthetic_nes_rom()})
            page.locator('#play').click()
            page.locator('#save-status.save-status--error').wait_for(timeout=12000)
            self.assertTrue(page.locator('#save-status').is_visible())
        finally:
            context.close()

    def test_nes_audio_is_visible_and_browser_blocking_is_actionable(self):
        # A blocked AudioContext must not prevent the game from launching.
        # The user must see a retry button next to the game title.
        context = self.browser.new_context()
        context.add_init_script("""
          Object.defineProperty(window, 'AudioContext', {value: undefined, configurable: true});
          Object.defineProperty(window, 'webkitAudioContext', {value: undefined, configurable: true});
        """)
        page = context.new_page()
        try:
            page.goto(self.url, wait_until='networkidle')
            self.choose_platform(page, 'nes')
            page.locator('#rom-file').set_input_files({
                'name': 'silent.nes', 'mimeType': 'application/octet-stream',
                'buffer': synthetic_nes_rom(),
            })
            page.locator('#play').click()
            page.locator('#player-section').wait_for(state='visible', timeout=12000)
            page.locator('#sound.sound-button--attention').wait_for(state='visible', timeout=12000)
            self.assertIn('소리 켜기', page.locator('#sound').inner_text())
            self.assertIn('브라우저가', page.locator('#sound-status').text_content())
            self.assertIn('브라우저가', page.locator('#sound').get_attribute('title'))
            # Descriptive status is still announced to assistive technology,
            # but never consumes a row between the header and canvas.
            self.assertLessEqual(page.locator('#sound-status').evaluate('(el) => el.getBoundingClientRect().height'), 1)
            self.assertEqual(page.locator('#game canvas').evaluate('(c)=>[c.width,c.height]'), [256, 240])
        finally:
            context.close()

    def test_http_nes_rom_and_local_runtime(self):
        page = self.browser.new_page(viewport={'width': 1280, 'height': 850})
        failures = []
        page.on('pageerror', lambda error: failures.append(str(error)))
        try:
            page.goto(self.url, wait_until='networkidle')
            self.choose_platform(page, 'nes')
            page.locator('#rom-file').set_input_files({'name': 'smoke.nes', 'mimeType': 'application/octet-stream', 'buffer': synthetic_nes_rom()})
            self.assertTrue(page.locator('#play').is_enabled())
            page.locator('#play').click()
            # A locator waits for a real DOM visibility transition without
            # evaluating JavaScript strings blocked by the app's strict CSP.
            page.locator('#player-section').wait_for(state='visible', timeout=12000)
            self.assertEqual(page.locator('#game canvas').evaluate('(c) => [c.width, c.height]'), [256, 240])
            page.locator('#toggle').click()
            self.assertIn('계속', page.locator('#toggle').inner_text())
            # Browser must also be able to initialize the existing mGBA WASM runtime.
            self.assertTrue(page.evaluate("""async () => {
              const {MgbaPlayer} = await import('./mgba-player.js');
              const canvas = document.createElement('canvas');
              const player = await MgbaPlayer.create(canvas);
              player.destroy();
              return true;
            }"""))
            self.assertEqual(failures, [])
        finally:
            page.close()


if __name__ == '__main__':
    unittest.main()
