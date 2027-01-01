import base64
import functools
import http.server
import json
import os
import re
import socketserver
import struct
import threading
import time
import unittest
import urllib.request
import zlib
from pathlib import Path

from playwright.sync_api import sync_playwright

DASHBOARD_DIR = Path("/usr/local/google/home/zorr/sf-housing-dashboard").resolve()
FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures_listings.json"
REAL_LISTINGS_PATH = DASHBOARD_DIR / "data" / "listings.json"

SHARED_STATE_HOST = "textdb.dev"
REAL_SHARED_BUCKET = "sfh_shared_35326e6c765ce93bc828a66a"


def _make_1x1_png():
    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(tag, data):
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
    idat = chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00\xff"))
    iend = chunk(b"IEND", b"")
    return sig + ihdr + idat + iend


# Valid 1x1 PNG for stubbed tiles and listing photos
TINY_PNG = _make_1x1_png()

UNPKG_ASSETS = {
    "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css": "text/css; charset=utf-8",
    "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js": "application/javascript; charset=utf-8",
    "https://unpkg.com/leaflet.markercluster@1.5.3/dist/MarkerCluster.css": "text/css; charset=utf-8",
    "https://unpkg.com/leaflet.markercluster@1.5.3/dist/leaflet.markercluster.js": "application/javascript; charset=utf-8",
}


class QuietThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def fetch_unpkg_cache():
    cache = {}
    for url, ctype in UNPKG_ASSETS.items():
        req = urllib.request.Request(url, headers={"User-Agent": "sf-housing-e2e/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Failed to fetch {url}: HTTP {resp.status}")
            cache[url] = (resp.read(), ctype)
    return cache


class TestSFHousingDashboardE2E(unittest.TestCase):
    server = None
    server_thread = None
    base_url = None
    playwright = None
    browser = None
    unpkg_cache = None
    fixture_data = None
    real_data = None

    @classmethod
    def setUpClass(cls):
        cls.fixture_data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        cls.real_data = json.loads(REAL_LISTINGS_PATH.read_text(encoding="utf-8"))
        cls.unpkg_cache = fetch_unpkg_cache()

        handler = functools.partial(QuietHandler, directory=str(DASHBOARD_DIR))
        cls.server = QuietThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = cls.server.server_address[1]
        cls.base_url = f"http://127.0.0.1:{port}"
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()

        cls.playwright = sync_playwright().start()
        chrome_exec = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        if chrome_exec:
            cls.browser = cls.playwright.chromium.launch(headless=True, executable_path=chrome_exec)
        else:
            try:
                cls.browser = cls.playwright.chromium.launch(headless=True)
            except Exception:
                if os.path.exists("/usr/bin/google-chrome"):
                    cls.browser = cls.playwright.chromium.launch(
                        headless=True, executable_path="/usr/bin/google-chrome"
                    )
                else:
                    raise

    @classmethod
    def tearDownClass(cls):
        if cls.browser:
            cls.browser.close()
        if cls.playwright:
            cls.playwright.stop()
        if cls.server:
            cls.server.shutdown()
            cls.server.server_close()

    def setUp(self):
        self.textdb_state = {"saved": [], "hidden": [], "comments": {}, "updated_at": 0}
        self.textdb_gets = []
        self.textdb_posts = []
        self.textdb_status = 200
        self.textdb_raw_get_body = None
        self.textdb_post_handler = None
        self.listings_status = 200
        self.listings_override = json.dumps(self.fixture_data)
        self.seen_baseline_override = None
        self.console_errors = []
        self.page_errors = []
        self.failed_local_requests = []
        self.observed_textdb_requests = []
        self.contexts = []

    def tearDown(self):
        intercepted_count = len(self.textdb_gets) + len(self.textdb_posts)
        self.assertEqual(
            len(self.observed_textdb_requests),
            intercepted_count,
            f"SAFETY VIOLATION: unintercepted textdb.dev requests! observed={self.observed_textdb_requests}, intercepted={intercepted_count}",
        )
        for ctx in self.contexts:
            ctx.unroute_all(behavior="ignoreErrors")
            ctx.close()

    def new_page(self, viewport=None, grant_clipboard=False, initial_textdb=None, listings_payload=None, has_touch=False):
        if initial_textdb is not None:
            self.textdb_state = dict(initial_textdb)
        if listings_payload is not None:
            self.listings_override = (
                listings_payload if isinstance(listings_payload, str) else json.dumps(listings_payload)
            )

        ctx_kwargs = {
            "viewport": viewport or {"width": 1520, "height": 940},
            "reduced_motion": "reduce",
        }
        if has_touch:
            ctx_kwargs["has_touch"] = True
        if grant_clipboard:
            ctx_kwargs["permissions"] = ["clipboard-read", "clipboard-write"]

        ctx = self.browser.new_context(**ctx_kwargs)
        self.contexts.append(ctx)

        def handle_route(route):
            req = route.request
            url = req.url

            # 1. CRITICAL SAFETY GUARD: intercept EVERY request to textdb.dev in memory
            if SHARED_STATE_HOST in url or REAL_SHARED_BUCKET in url:
                if req.method == "POST":
                    raw = req.post_data or "{}"
                    try:
                        parsed = json.loads(raw)
                    except Exception:
                        parsed = {"raw": raw}
                    self.textdb_posts.append(parsed)
                    if self.textdb_post_handler is not None:
                        self.textdb_post_handler(route, parsed)
                        return
                    if self.textdb_status == 200 and isinstance(parsed, dict):
                        self.textdb_state = {
                            "saved": list(parsed.get("saved", [])),
                            "hidden": list(parsed.get("hidden", [])),
                            "comments": dict(parsed.get("comments", {})) if isinstance(parsed.get("comments"), dict) else {},
                            "updated_at": parsed.get("updated_at", 0),
                        }
                        route.fulfill(
                            status=200,
                            content_type="text/plain; charset=utf-8",
                            body="ok",
                        )
                    else:
                        route.fulfill(status=self.textdb_status, content_type="text/plain", body="error")
                else:
                    self.textdb_gets.append(url)
                    if self.textdb_status == 200:
                        body = (
                            self.textdb_raw_get_body
                            if self.textdb_raw_get_body is not None
                            else json.dumps(self.textdb_state)
                        )
                        route.fulfill(
                            status=200,
                            content_type="text/plain; charset=utf-8",
                            body=body,
                        )
                    else:
                        route.fulfill(status=self.textdb_status, content_type="text/plain", body="error")
                return

            # 2. Local server routes (and optional listings.json fixture override)
            if url.startswith(self.base_url):
                path_no_qs = url.split("?", 1)[0]
                if path_no_qs.endswith("/data/seen_baseline.json"):
                    if self.seen_baseline_override is not None:
                        body = (
                            self.seen_baseline_override
                            if isinstance(self.seen_baseline_override, str)
                            else json.dumps(self.seen_baseline_override)
                        )
                        route.fulfill(
                            status=200,
                            content_type="application/json; charset=utf-8",
                            body=body,
                        )
                    else:
                        route.fulfill(status=200, content_type="application/json; charset=utf-8", body="{}")
                    return
                if path_no_qs.endswith("/data/listings.json"):
                    if self.listings_status != 200:
                        route.fulfill(
                            status=self.listings_status,
                            content_type="text/plain; charset=utf-8",
                            body="Internal Server Error",
                        )
                        return
                    if self.listings_override is not None:
                        route.fulfill(
                            status=200,
                            content_type="application/json; charset=utf-8",
                            body=self.listings_override,
                        )
                        return
                route.continue_()
                return

            # 3. Cached unpkg Leaflet CSS/JS
            if url in self.unpkg_cache:
                body, ctype = self.unpkg_cache[url]
                route.fulfill(
                    status=200,
                    content_type=ctype,
                    headers={"Access-Control-Allow-Origin": "*"},
                    body=body,
                )
                return

            # 4. Stub Google Fonts
            if "fonts.googleapis.com" in url:
                route.fulfill(status=200, content_type="text/css; charset=utf-8", body="")
                return
            if "fonts.gstatic.com" in url:
                route.fulfill(status=200, content_type="font/woff2", body=b"")
                return

            # 5. Explicit broken image URL for fallback tests
            if "broken.test" in url:
                route.fulfill(status=404, content_type="text/plain", body="not found")
                return

            # 6. Stub map tiles & external listing photos with 1x1 PNG
            if any(
                host in url
                for host in (
                    "arcgisonline.com",
                    "tile.openstreetmap.org",
                    "img.test",
                    "images.cdn.appfolio.com",
                    "zillowstatic.com",
                    "cloudfront.net",
                    "amazonaws.com",
                    "googleusercontent.com",
                    "apartments.com",
                    "craigslist.org",
                )
            ) or re.search(r"\.(?:jpg|jpeg|png|webp|gif)(?:\?|$)", url, re.I):
                route.fulfill(status=200, content_type="image/png", body=TINY_PNG)
                return

            # Fallback stub for any other external URL so zero external network traffic escapes
            route.fulfill(status=200, content_type="image/png", body=TINY_PNG)

        ctx.route("**/*", handle_route)

        page = ctx.new_page()
        page.set_default_timeout(5000)
        self.active_page = page
        page.on(
            "console",
            lambda msg: self.console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda err: self.page_errors.append(str(err)))
        page.on(
            "requestfailed",
            lambda req: self.failed_local_requests.append((req.url, req.failure))
            if req.url.startswith(self.base_url)
            else None,
        )
        page.on(
            "request",
            lambda req: self.observed_textdb_requests.append((req.method, req.url))
            if (SHARED_STATE_HOST in req.url or REAL_SHARED_BUCKET in req.url)
            else None,
        )

        page.goto(f"{self.base_url}/index.html", wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        # Wait for initial pullSharedState GET to settle (and applyFilters to finish) when status is 200
        self.wait_until(
            lambda: len(self.textdb_gets) >= 1 or self.textdb_status != 200 or self.listings_status != 200,
            timeout=3.0,
        )
        if self.textdb_status == 200 and self.listings_status == 200:
            page.wait_for_function("() => typeof pullInFlight === 'undefined' || !pullInFlight")
        return page

    def wait_until(self, predicate, timeout=5.0, interval=0.05):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            val = predicate()
            if val:
                return val
            if getattr(self, "active_page", None) is not None:
                self.active_page.wait_for_timeout(int(interval * 1000))
            else:
                time.sleep(interval)
        return predicate()

    def wait_animation_frames(self, page, frames=2):
        page.evaluate(
            f"""() => new Promise((resolve) => {{
              let left = {int(frames)};
              const step = () => {{
                left -= 1;
                if (left <= 0) resolve();
                else requestAnimationFrame(step);
              }};
              requestAnimationFrame(step);
            }})"""
        )

    def flush_sync_queues(self, page):
        page.evaluate("() => sharedWriteQueue")
        self.wait_until(
            lambda: page.evaluate("() => !pullInFlight && sharedPendingOpsCount === 0"),
            timeout=3.0,
        )

    def assert_clean_runtime(self):
        self.assertEqual(self.console_errors, [], f"Console errors: {self.console_errors}")
        self.assertEqual(self.page_errors, [], f"Uncaught page errors: {self.page_errors}")
        self.assertEqual(self.failed_local_requests, [], f"Failed local requests: {self.failed_local_requests}")

    def card_ids(self, page):
        return page.eval_on_selector_all(".card[data-id]", "els => els.map(e => e.dataset.id)")

    def pin_texts(self, page):
        return page.eval_on_selector_all(".sf-pin", "els => els.map(e => e.textContent.trim())")

    def toggle_new_only(self, page, desired_on: bool):
        btn = page.locator("#new-only-btn")
        pressed = btn.get_attribute("aria-pressed") == "true"
        if pressed != desired_on:
            btn.click()

    # =========================================================================
    # ITERATION 10: Core Render, Map Pins, $X.XK Formatting, Real-Data & Errors
    # =========================================================================

    def test_10_01_desktop_layout_clean_boot(self):
        page = self.new_page(viewport={"width": 1520, "height": 940})
        self.assertTrue(page.locator("#workspace.view-split").is_visible())
        self.assertTrue(page.locator(".feed-pane").is_visible())
        self.assertTrue(page.locator(".map-pane").is_visible())
        self.assertEqual(page.locator("#new-only-btn").get_attribute("aria-pressed"), "false")
        self.assertEqual(page.locator(".card").count(), 10)
        self.assertGreaterEqual(page.locator(".sf-pin").count(), 10)
        self.assert_clean_runtime()

    def test_10_02_mobile_layout_clean_boot(self):
        page = self.new_page(viewport={"width": 390, "height": 844})
        self.assertTrue(page.locator("#workspace.view-list").is_visible())
        self.assertTrue(page.locator(".feed-pane").is_visible())
        self.assertFalse(page.locator(".map-pane").is_visible())
        self.assertFalse(page.locator("#view-toggle button[data-view='split']").is_visible())
        self.assertTrue(
            page.locator("#view-toggle button[data-view='list']").evaluate("el => el.classList.contains('active')")
        )
        self.assertEqual(page.locator(".card").count(), 10)
        has_overflow = page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
        self.assertFalse(has_overflow, "Mobile layout should not overflow horizontally")
        self.assert_clean_runtime()

    def test_10_03_pin_price_format_strict_k(self):
        page = self.new_page()
        self.toggle_new_only(page, False)
        pins = self.pin_texts(page)
        self.assertEqual(len(pins), 10)
        for label in pins:
            self.assertRegex(label, r"^\$\d+\.\dK$", f"Pin label '{label}' does not match $X.XK")
            self.assertNotIn(",", label)
        self.assertIn("$4.5K", pins)
        self.assertIn("$3.7K", pins)
        self.assertIn("$5.0K", pins)
        self.assert_clean_runtime()

    def test_10_04_pin_tier_classes_and_computed_styles(self):
        page = self.new_page()
        styles = page.evaluate(
            """() => {
              const out = {};
              for (const t of ['tier-1', 'tier-2', 'tier-3', 'tier-4']) {
                const el = document.querySelector(`.sf-pin.${t}`);
                if (!el) continue;
                const cs = getComputedStyle(el);
                out[t] = { bg: cs.backgroundColor, color: cs.color, border: cs.borderColor };
              }
              return out;
            }"""
        )
        self.assertEqual(set(styles.keys()), {"tier-1", "tier-2", "tier-3", "tier-4"})
        bgs = {v["bg"] for v in styles.values()}
        self.assertEqual(len(bgs), 4, f"Expected 4 distinct tier background colors, got {styles}")
        self.assert_clean_runtime()

    def test_10_05_header_meta_and_badge_counts(self):
        page = self.new_page()
        summary = page.locator("#result-summary").text_content().strip()
        self.assertEqual(summary, "10 apartments · Updated 2026-12-03")
        self.assertEqual(page.locator("#new-only-btn").get_attribute("aria-pressed"), "false")
        self.assertEqual(page.locator("#new-only-count").text_content().strip(), "(6)")
        self.assertTrue(page.locator("#new-only-count").is_visible())
        self.assertTrue(page.locator("#starred-count").evaluate("el => el.classList.contains('hidden')"))
        self.toggle_new_only(page, True)
        self.assertEqual(
            page.locator("#result-summary").text_content().strip(),
            "6 new from last scan (10 total) · Updated 2026-12-03",
        )
        self.assert_clean_runtime()

    def test_10_06_real_data_listings_json_smoke(self):
        page = self.new_page(listings_payload=json.dumps(self.real_data))
        expected_total = len(self.real_data["listings"])
        self.assertGreaterEqual(expected_total, 80)

        # Verify all real coordinates fall inside SF bounds
        for item in self.real_data["listings"]:
            lat, lng = float(item["lat"]), float(item["lng"])
            self.assertTrue(37.70 <= lat <= 37.82, f"Out-of-bounds lat {lat} on {item.get('id')}")
            self.assertTrue(-122.52 <= lng <= -122.35, f"Out-of-bounds lng {lng} on {item.get('id')}")

        self.toggle_new_only(page, False)
        page.wait_for_function(
            f"""() => {{
              const visible = document.querySelectorAll('.card').length;
              const collapsed = Array.from(document.querySelectorAll('.sibling-toggle[aria-expanded="false"] .sibling-toggle-label'))
                .reduce((acc, el) => {{
                  const m = String(el.textContent || '').trim().match(/^\\+\\s*(\\d+)\\s+more\\b/i);
                  return acc + (m ? Number(m[1]) : 0);
                }}, 0);
              return visible > 0 && visible + collapsed === {expected_total};
            }}"""
        )
        counts = page.evaluate(
            """() => {
              const visible = document.querySelectorAll('.card').length;
              const toggles = Array.from(document.querySelectorAll('.sibling-toggle[aria-expanded="false"]'));
              let collapsed = 0;
              const firstBadgeCount = (() => {
                if (!toggles.length) return 0;
                const lbl = toggles[0].querySelector('.sibling-toggle-label');
                const m = String(lbl ? lbl.textContent : '').trim().match(/^\\+\\s*(\\d+)\\s+more\\b/i);
                return m ? Number(m[1]) : 0;
              })();
              for (const t of toggles) {
                const lbl = t.querySelector('.sibling-toggle-label');
                const m = String(lbl ? lbl.textContent : '').trim().match(/^\\+\\s*(\\d+)\\s+more\\b/i);
                if (m) collapsed += Number(m[1]);
              }
              return { visible, collapsed, toggleCount: toggles.length, firstBadgeCount };
            }"""
        )
        self.assertLessEqual(counts["visible"], expected_total)
        self.assertEqual(counts["visible"] + counts["collapsed"], expected_total)

        # Clicking a collapsed sibling toggle expands its hidden siblings cleanly
        if counts["toggleCount"] > 0:
            self.assertGreater(counts["firstBadgeCount"], 0)
            first_toggle = page.locator('.sibling-toggle[aria-expanded="false"]').first
            group_key = first_toggle.get_attribute("data-group-key")
            first_toggle.click()
            group_loc = page.locator(f'.card-group[data-group-key="{group_key}"]')
            self.assertEqual(group_loc.get_attribute("data-expanded"), "true")
            self.assertEqual(group_loc.locator(".card-sibling").count(), counts["firstBadgeCount"])
            self.assertEqual(page.locator(".card").count(), counts["visible"] + counts["firstBadgeCount"])
            # Clicking again collapses back
            group_loc.locator(".sibling-toggle").click()
            self.assertEqual(group_loc.get_attribute("data-expanded"), "false")
            self.assertEqual(page.locator(".card").count(), counts["visible"])

        # Verify rendered pins format strictly as $X.XK (or '?') and cluster + pin counts match expected_total
        marker_totals = page.evaluate(
            """() => {
              const pins = Array.from(document.querySelectorAll('.sf-pin')).map(e => e.textContent.trim());
              const clusters = Array.from(document.querySelectorAll('.sf-cluster')).map(e => Number(e.textContent.trim()));
              return { pins, clusters };
            }"""
        )
        for label in marker_totals["pins"]:
            self.assertRegex(label, r"^(?:\$\d+\.\dK|\?)$", f"Bad real-data pin label: {label}")
        self.assertEqual(len(marker_totals["pins"]) + sum(marker_totals["clusters"]), expected_total)
        self.assert_clean_runtime()

    def test_10_07_xss_payloads_escaped_everywhere(self):
        page = self.new_page()
        self.assertIsNone(page.evaluate("() => window.__xss_hit"))

        xss_card = page.locator(".card[data-id='fix-t1-new-xss']")
        self.assertEqual(xss_card.count(), 1)
        # Ensure literal text appears escaped and no injected script/img/svg elements exist inside card-info
        self.assertIn('<img src=x onerror="window.__xss_hit=2">', xss_card.locator(".card-line-2").text_content())
        self.assertIn("<script>window.__xss_hit=8</script>", xss_card.locator(".card-ext-link").text_content())
        self.assertEqual(xss_card.locator(".card-info script, .card-info img, .card-info svg").count(), 0)

        # Open drawer and inspect escaped summary/watchout/source links
        xss_card.click()
        drawer = page.locator("#detail-drawer")
        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))
        self.assertIn("<script>window.__xss_hit=4</script>", drawer.text_content())
        self.assertIn("<img src=x onerror=window.__xss_hit=5>", drawer.text_content())
        self.assertEqual(drawer.locator("#drawer-body script, #drawer-body iframe, .drawer-section svg").count(), 0)
        self.assertIsNone(page.evaluate("() => window.__xss_hit"))
        self.assert_clean_runtime()

    def test_10_07b_drawer_neighborhood_xss_escaped(self):
        page = self.new_page()
        page.locator(".card[data-id='fix-t1-new-xss']").click()
        sub = page.locator("#drawer-body .drawer-sub")
        self.assertEqual(page.locator("#drawer-body .drawer-sub svg").count(), 0)
        self.assertIn('Russian Hill <svg onload="window.__xss_hit=3">', sub.text_content())
        self.assertIsNone(page.evaluate("() => window.__xss_hit"))
        self.assert_clean_runtime()

    def test_10_08_degraded_empty_listings(self):
        page = self.new_page(listings_payload={"updated_date": "2026-12-03", "listings": []})
        self.assertEqual(page.locator(".card").count(), 0)
        self.assertEqual(page.locator(".sf-pin").count(), 0)
        self.assertFalse(page.locator("#empty-state").evaluate("el => el.classList.contains('hidden')"))
        self.assertIn("No apartments match these filters.", page.locator(".empty-title").text_content())
        self.assert_clean_runtime()

    def test_10_09_degraded_missing_images_and_optional_fields(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "minimal-no-img",
                    "status": "NEW",
                    "is_new_today": True,
                    "first_seen": "2026-12-03",
                    "score": 70,
                    "title": "Minimal Studio Unit",
                    "address": "100 Main St, San Francisco, CA 94105",
                    "neighborhood": "SoMa",
                    "neighborhood_tier": "Tier 4",
                    "price": 3200,
                    "beds": 1,
                    "baths": 1,
                    "images": [],
                    "lat": 37.789,
                    "lng": -122.394,
                },
                {
                    "id": "broken-img-fallback",
                    "status": "NEW",
                    "is_new_today": True,
                    "first_seen": "2026-12-03",
                    "score": 72,
                    "title": "Broken Then Valid Photo",
                    "address": "200 Main St, San Francisco, CA 94105",
                    "neighborhood": "SoMa",
                    "neighborhood_tier": "Tier 2",
                    "price": 3600,
                    "beds": 1,
                    "baths": 1,
                    "images": ["https://broken.test/404.jpg", "https://img.test/valid.jpg"],
                    "lat": 37.780,
                    "lng": -122.410,
                },
            ],
        }
        page = self.new_page(listings_payload=payload)
        no_img_card = page.locator(".card[data-id='minimal-no-img']")
        self.assertEqual(no_img_card.locator(".photo-empty").text_content().strip(), "No photos")
        no_img_card.click()
        self.assertFalse(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        page.locator("#drawer-close").click()

        # Verify broken image auto-advances to the working second image
        fallback_img = page.locator(".card[data-id='broken-img-fallback'] img[data-card-img]")
        self.wait_until(lambda: fallback_img.get_attribute("src") == "https://img.test/valid.jpg", timeout=3.0)
        self.assertEqual(fallback_img.get_attribute("src"), "https://img.test/valid.jpg")
        self.assertEqual(self.page_errors, [])

    def test_10_10_textdb_500_graceful_degradation(self):
        self.textdb_status = 500
        page = self.new_page()
        self.assertEqual(page.locator(".card").count(), 10)
        # Optimistic save still works locally even when textdb.dev returns 500
        page.locator(".card[data-id='fix-t1-new-1bd'] button[data-action='save']").click()
        self.assertEqual(page.locator("#starred-count").text_content().strip(), "(1)")
        saved_ls = json.loads(page.evaluate("() => localStorage.getItem('sf_housing_starred_v1')"))
        self.assertEqual(saved_ls, ["fix-t1-new-1bd"])
        self.assertEqual(self.page_errors, [])

    # =========================================================================
    # ITERATION 11: Every Filter, Search, Map Bounds, View Mode & Sorting Path
    # =========================================================================

    def test_11_01_new_only_toggle_syncs_cards_and_pins(self):
        page = self.new_page()
        self.assertEqual(page.locator("#new-only-btn").get_attribute("aria-pressed"), "false")
        self.assertEqual(page.locator(".card").count(), 10)
        self.assertEqual(page.locator(".sf-pin").count(), 10)

        page.locator("#new-only-btn").click()
        self.assertEqual(page.locator("#new-only-btn").get_attribute("aria-pressed"), "true")
        self.assertEqual(page.locator(".card").count(), 6)
        self.assertEqual(page.locator(".sf-pin").count(), 6)

        page.locator("#new-only-btn").click()
        self.assertEqual(page.locator("#new-only-btn").get_attribute("aria-pressed"), "false")
        self.assertEqual(page.locator(".card").count(), 10)
        self.assertEqual(page.locator(".sf-pin").count(), 10)
        self.assert_clean_runtime()

    def test_11_02_price_dropdown_all_brackets(self):
        page = self.new_page()
        self.toggle_new_only(page, False)

        expected_counts = {"5500": 10, "5000": 9, "4500": 6, "4000": 3}
        for val, count in expected_counts.items():
            page.locator("#price-select").select_option(val)
            self.assertEqual(page.locator(".card").count(), count, f"Card count mismatch at maxPrice={val}")
            self.assertEqual(page.locator(".sf-pin").count(), count, f"Pin count mismatch at maxPrice={val}")
        self.assert_clean_runtime()

    def test_11_03_bedroom_pills_any_1bd_2bd(self):
        page = self.new_page()
        self.toggle_new_only(page, False)

        self.assertEqual(page.locator(".card").count(), 10)
        page.locator("#beds-filter button[data-beds='1']").click()
        self.assertEqual(page.locator(".card").count(), 6)
        self.assertEqual(page.locator(".sf-pin").count(), 6)
        self.assertIn("fix-t1-new-xss", self.card_ids(page))  # 1-2 bd matches 1 bd

        page.locator("#beds-filter button[data-beds='2']").click()
        self.assertEqual(page.locator(".card").count(), 5)
        self.assertEqual(page.locator(".sf-pin").count(), 5)
        self.assertIn("fix-t1-new-xss", self.card_ids(page))  # 1-2 bd matches 2 bd

        page.locator("#beds-filter button[data-beds='all']").click()
        self.assertEqual(page.locator(".card").count(), 10)
        self.assert_clean_runtime()

    def test_11_04_filters_popover_rent_control(self):
        page = self.new_page()
        self.toggle_new_only(page, False)

        page.locator("#filters-btn").click()
        page.locator("input[data-filter='rent_control']").check()
        self.assertEqual(page.locator("#filters-count").text_content().strip(), "(1)")
        ids = set(self.card_ids(page))
        self.assertEqual(
            ids,
            {
                "fix-t1-new-1bd",
                "fix-t3-new-1bd-cheap",
                "fix-t1-new-xss",
                "fix-t2-active-2bd",
                "fix-t3-active-1bd",
                "fix-t2-active-1bd-mid",
            },
        )
        self.assertNotIn("fix-t2-drop-2bd", ids)      # "Likely pre-1979" must not pass strict RC filter
        self.assertNotIn("fix-t4-new-2bd-high", ids)
        self.assertNotIn("fix-t1-new-nophotos", ids)  # "Verify" must not pass
        self.assertNotIn("fix-t4-active-2bd-nonrc", ids)
        self.assert_clean_runtime()

    def test_11_05_filters_popover_in_unit_laundry(self):
        page = self.new_page()
        self.toggle_new_only(page, False)

        page.locator("#filters-btn").click()
        page.locator("input[data-filter='in_unit_laundry']").check()
        ids = set(self.card_ids(page))
        self.assertEqual(
            ids,
            {
                "fix-t1-new-1bd",
                "fix-t2-drop-2bd",
                "fix-t4-new-2bd-high",
                "fix-t1-new-xss",
                "fix-t3-active-1bd",
                "fix-t4-active-2bd-nonrc",
            },
        )
        self.assertEqual(page.locator(".sf-pin").count(), 6)
        self.assert_clean_runtime()

    def test_11_06_filters_popover_parking_1_and_2_spaces(self):
        page = self.new_page()
        self.toggle_new_only(page, False)

        page.locator("#filters-btn").click()
        page.locator("input[data-filter='parking']").check()
        ids = set(self.card_ids(page))
        # Verifies FIX-015: both '1 parking space' and '2 parking spaces' match
        self.assertIn("fix-t1-new-1bd", ids)       # 1 parking space included
        self.assertIn("fix-t2-drop-2bd", ids)      # 2 parking spaces in garage
        self.assertIn("fix-t3-active-1bd", ids)    # 2 parking spaces
        self.assertIn("fix-t4-new-2bd-high", ids)  # Dedicated garage spot
        self.assertNotIn("fix-t3-new-1bd-cheap", ids)  # Street parking only
        self.assertNotIn("fix-t1-new-nophotos", ids)   # No parking
        self.assertNotIn("fix-t2-active-1bd-mid", ids) # None
        self.assertEqual(len(ids), 6)
        self.assert_clean_runtime()

    def test_11_07_filters_popover_price_drop_tier_neighborhood_source(self):
        page = self.new_page()
        self.toggle_new_only(page, False)

        page.locator("#filters-btn").click()
        page.locator("input[data-filter='price_drop']").check()
        self.assertEqual(self.card_ids(page), ["fix-t2-drop-2bd"])
        page.locator("input[data-filter='price_drop']").uncheck()

        page.locator("#tier-select").select_option("Tier 1")
        self.assertEqual(len(self.card_ids(page)), 3)
        page.locator("#tier-select").select_option("Tier 2")
        self.assertEqual(len(self.card_ids(page)), 6)
        page.locator("#tier-select").select_option("all")

        page.locator("#neighborhood-select").select_option("Inner Sunset")
        self.assertEqual(self.card_ids(page), ["fix-t3-new-1bd-cheap"])
        page.locator("#neighborhood-select").select_option("all")

        page.locator("#source-select").select_option("Apartments.com")
        self.assertEqual(set(self.card_ids(page)), {"fix-t4-new-2bd-high", "fix-t4-active-2bd-nonrc"})
        self.assert_clean_runtime()

    def test_11_08_filters_clear_all_resets_state(self):
        page = self.new_page()
        page.locator("#price-select").select_option("4500")
        page.locator("#beds-filter button[data-beds='1']").click()
        page.locator("#filters-btn").click()
        page.locator("input[data-filter='parking']").check()
        page.locator("#tier-select").select_option("Tier 1")
        self.assertEqual(self.card_ids(page), ["fix-t1-new-1bd"])

        page.locator("#reset-filters-btn").click()
        self.assertEqual(page.locator(".card").count(), 10)
        self.assertEqual(page.locator("#price-select").input_value(), "5500")
        self.assertEqual(page.locator("#tier-select").input_value(), "all")
        self.assertTrue(page.locator("#filters-count").evaluate("el => el.classList.contains('hidden')"))
        self.assert_clean_runtime()

    def test_11_09_search_street_neighborhood_case_insensitive_and_empty(self):
        page = self.new_page()
        self.toggle_new_only(page, False)

        search = page.locator("#search-input")
        search.fill("JACKSON")
        page.wait_for_function("() => document.querySelectorAll('.card').length === 1")
        self.assertEqual(self.card_ids(page), ["fix-t1-new-1bd"])

        search.fill("lower haight")
        page.wait_for_function("() => !!document.querySelector(\".card[data-id='fix-t2-drop-2bd']\") && document.querySelectorAll('.card').length === 1")
        self.assertEqual(self.card_ids(page), ["fix-t2-drop-2bd"])

        search.fill("no_such_street_xyz")
        page.wait_for_function("() => document.querySelectorAll('.card').length === 0")
        self.assertFalse(page.locator("#empty-state").evaluate("el => el.classList.contains('hidden')"))
        self.assertIn("No apartments match these filters.", page.locator(".empty-title").text_content())

        search.fill("")
        page.wait_for_function("() => document.querySelectorAll('.card').length === 10")
        self.assert_clean_runtime()

    def test_11_10_view_switcher_split_list_map(self):
        page = self.new_page()
        ws = page.locator("#workspace")

        page.locator("#view-toggle button[data-view='list']").click()
        self.assertTrue(ws.evaluate("el => el.classList.contains('view-list')"))
        self.assertFalse(page.locator(".map-pane").is_visible())
        self.assertTrue(page.locator(".feed-pane").is_visible())

        page.locator("#view-toggle button[data-view='map']").click()
        self.assertTrue(ws.evaluate("el => el.classList.contains('view-map')"))
        self.assertFalse(page.locator(".feed-pane").is_visible())
        self.assertTrue(page.locator(".map-pane").is_visible())

        page.locator("#view-toggle button[data-view='split']").click()
        self.assertTrue(ws.evaluate("el => el.classList.contains('view-split')"))
        self.assertTrue(page.locator(".feed-pane").is_visible())
        self.assertTrue(page.locator(".map-pane").is_visible())
        self.assert_clean_runtime()

    def test_11_11_map_bounds_search_this_area_and_reset(self):
        page = self.new_page()
        self.toggle_new_only(page, False)
        self.assertEqual(page.locator(".card").count(), 10)

        page.locator("#map-bounds-checkbox").check()
        # Zoom in twice on map center so outer neighborhoods fall outside viewport bounds
        page.locator(".leaflet-control-zoom-in").click()
        page.locator(".leaflet-control-zoom-in").click()
        self.wait_until(lambda: page.locator(".card").count() < 10, timeout=3.0)
        zoomed_count = page.locator(".card").count()
        self.assertLess(zoomed_count, 10)
        self.assertGreater(zoomed_count, 0)

        page.locator("#fit-bounds-btn").click()
        self.assertFalse(page.locator("#map-bounds-checkbox").is_checked())
        self.assertEqual(page.locator(".card").count(), 10)
        self.assert_clean_runtime()

    def test_11_12_sorting_score_price_newest_sqft(self):
        page = self.new_page()
        self.toggle_new_only(page, False)
        page.locator("#filters-btn").click()

        # Score descending (default)
        self.assertEqual(self.card_ids(page)[0], "fix-t1-new-1bd")  # score 96
        self.assertEqual(self.card_ids(page)[-1], "fix-t4-active-2bd-nonrc")  # score 75

        # Lowest price first
        page.locator("#sort-select").select_option("price_asc")
        ids_price = self.card_ids(page)
        self.assertEqual(ids_price[0], "fix-t3-active-1bd")  # $3,500
        self.assertEqual(ids_price[-1], "fix-t1-new-xss")    # $5,400

        # Newest first_seen
        page.locator("#sort-select").select_option("newest")
        ids_newest = self.card_ids(page)
        self.assertEqual(ids_newest[-1], "fix-t4-active-2bd-nonrc")  # 2026-11-18

        # Largest sqft
        page.locator("#sort-select").select_option("sqft_desc")
        ids_sqft = self.card_ids(page)
        self.assertEqual(ids_sqft[0], "fix-t4-new-2bd-high")   # 1250 sf
        self.assertEqual(ids_sqft[-1], "fix-t1-new-nophotos")  # null sqft -> 0
        self.assert_clean_runtime()

    def test_11_13_show_hidden_checkbox_and_restore(self):
        page = self.new_page()
        page.locator(".card[data-id='fix-t1-new-1bd'] button[data-action='hide']").click()
        self.assertEqual(page.locator(".card").count(), 9)

        page.locator("#filters-btn").click()
        self.assertEqual(page.locator("#dismissed-count").text_content().strip(), "1")
        page.locator("input[data-filter='show_dismissed']").check()
        self.assertEqual(page.locator(".card").count(), 10)
        hidden_card = page.locator(".card[data-id='fix-t1-new-1bd']")
        self.assertTrue(hidden_card.evaluate("el => el.classList.contains('is-hidden-item')"))

        # Restore unit via card button
        hidden_card.locator("button[data-action='hide']").click()
        self.assertFalse(hidden_card.evaluate("el => el.classList.contains('is-hidden-item')"))
        self.assertEqual(page.locator("#dismissed-count").text_content().strip(), "0")
        self.assert_clean_runtime()

    def test_11_14_popover_close_via_done_escape_and_outside_click(self):
        page = self.new_page()
        popover = page.locator("#filters-popover")
        btn = page.locator("#filters-btn")

        btn.click()
        self.assertFalse(popover.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(btn.get_attribute("aria-expanded"), "true")
        page.locator("#close-filters-btn").click()
        self.assertTrue(popover.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(btn.get_attribute("aria-expanded"), "false")

        btn.click()
        page.keyboard.press("Escape")
        self.assertTrue(popover.evaluate("el => el.classList.contains('hidden')"))

        btn.click()
        page.locator(".wordmark").click()
        self.assertTrue(popover.evaluate("el => el.classList.contains('hidden')"))
        self.assert_clean_runtime()

    # =========================================================================
    # ITERATION 12: Viewed State, Save/Hide Sync, Drawer, Carousel, Lightbox
    # =========================================================================

    def test_12_01_viewed_state_card_click_and_reload_persistence(self):
        page = self.new_page()
        pin = page.locator(".sf-pin", has_text="$4.5K")
        unviewed_bg = pin.evaluate("el => getComputedStyle(el).backgroundColor")
        self.assertFalse(pin.evaluate("el => el.classList.contains('is-viewed')"))

        # Click card -> opens drawer and marks unit viewed
        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        self.assertTrue(pin.evaluate("el => el.classList.contains('is-viewed')"))
        viewed_ls = json.loads(page.evaluate("() => localStorage.getItem('sf_housing_viewed_v1')"))
        self.assertIn("fix-t1-new-1bd", viewed_ls)

        # Close drawer so .is-active clears, revealing .is-viewed muted gray background
        page.locator("#drawer-close").click()
        self.wait_until(
            lambda: pin.evaluate("el => getComputedStyle(el).backgroundColor") == "rgb(226, 229, 234)",
            timeout=2.0,
        )
        viewed_bg = pin.evaluate("el => getComputedStyle(el).backgroundColor")
        self.assertNotEqual(unviewed_bg, viewed_bg)
        self.assertEqual(viewed_bg, "rgb(226, 229, 234)")

        # Full page reload -> viewed state and color persist
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.querySelectorAll('.sf-pin').length >= 6")
        reloaded_pin = page.locator(".sf-pin", has_text="$4.5K")
        self.assertTrue(reloaded_pin.evaluate("el => el.classList.contains('is-viewed')"))
        self.assertEqual(reloaded_pin.evaluate("el => getComputedStyle(el).backgroundColor"), "rgb(226, 229, 234)")
        self.assert_clean_runtime()

    def test_12_02_viewed_state_map_pin_click(self):
        page = self.new_page()
        pin = page.locator(".sf-pin", has_text="$3.7K")
        self.assertFalse(pin.evaluate("el => el.classList.contains('is-viewed')"))

        pin.click()
        self.assertTrue(pin.evaluate("el => el.classList.contains('is-viewed')"))
        self.assertTrue(page.locator(".card[data-id='fix-t3-new-1bd-cheap']").evaluate("el => el.classList.contains('is-selected')"))
        popup = page.locator(".leaflet-popup-content")
        popup.wait_for(state="visible", timeout=3000)
        self.assertTrue(popup.is_visible())
        viewed_ls = json.loads(page.evaluate("() => localStorage.getItem('sf_housing_viewed_v1')"))
        self.assertIn("fix-t3-new-1bd-cheap", viewed_ls)
        self.assert_clean_runtime()

    def test_12_03_save_star_syncs_textdb_and_persists_reload(self):
        page = self.new_page()
        save_btn = page.locator(".card[data-id='fix-t1-new-1bd'] button[data-action='save']")
        save_btn.click()

        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        self.assertEqual(len(self.textdb_posts), 1)
        self.assertEqual(self.textdb_posts[0]["saved"], ["fix-t1-new-1bd"])
        self.assertEqual(self.textdb_posts[0]["hidden"], [])
        self.assertTrue(save_btn.evaluate("el => el.classList.contains('is-saved')"))
        self.assertEqual(page.locator("#starred-count").text_content().strip(), "(1)")

        # Filter to Saved only
        page.locator("#starred-btn").click()
        self.assertEqual(self.card_ids(page), ["fix-t1-new-1bd"])

        # Reload page -> mocked textdb.dev returns saved unit and restores UI
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('starred-count').textContent.trim() === '(1)'")
        self.assertTrue(
            page.locator(".card[data-id='fix-t1-new-1bd'] button[data-action='save']").evaluate(
                "el => el.classList.contains('is-saved')"
            )
        )
        self.assertTrue(page.locator(".sf-pin", has_text="$4.5K").evaluate("el => el.classList.contains('is-saved')"))
        self.assert_clean_runtime()

    def test_12_04_hide_button_removes_unit_and_syncs_textdb(self):
        page = self.new_page()
        page.locator(".card[data-id='fix-t1-new-1bd'] button[data-action='hide']").click()
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)

        self.assertEqual(self.textdb_posts[0]["hidden"], ["fix-t1-new-1bd"])
        self.assertEqual(self.textdb_posts[0]["saved"], [])
        self.assertNotIn("fix-t1-new-1bd", self.card_ids(page))
        self.assertEqual(page.locator("#new-only-count").text_content().strip(), "(5)")

        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        self.wait_until(lambda: "fix-t1-new-1bd" not in self.card_ids(page), timeout=3.0)
        self.assertNotIn("fix-t1-new-1bd", self.card_ids(page))
        self.assert_clean_runtime()

    def test_12_05_copy_saved_links_clipboard(self):
        page = self.new_page(grant_clipboard=True)
        page.locator(".card[data-id='fix-t1-new-1bd'] button[data-action='save']").click()
        page.locator(".card[data-id='fix-t2-drop-2bd'] button[data-action='save']").click()
        self.wait_until(lambda: len(self.textdb_posts) >= 2, timeout=3.0)

        copy_btn = page.locator("#copy-starred-btn")
        self.assertFalse(copy_btn.evaluate("el => el.classList.contains('hidden')"))
        copy_btn.click()

        self.wait_until(lambda: "Copied 2 saved links" in page.locator("#toast").text_content(), timeout=3.0)
        clip_text = page.evaluate("() => navigator.clipboard.readText()")
        self.assertIn("2240 Jackson St #4", clip_text)
        self.assertIn("https://example.test/listings/fix-t1-new-1bd", clip_text)
        self.assertIn("419 Pierce St #2", clip_text)
        self.assertIn("https://example.test/listings/fix-t2-drop-2bd", clip_text)
        self.assert_clean_runtime()

    def test_12_06_drawer_opens_with_full_details_and_closes(self):
        page = self.new_page()
        page.locator(".card[data-id='fix-t1-new-1bd']").click()

        drawer = page.locator("#detail-drawer")
        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(drawer.locator(".drawer-price").text_content().strip(), "$4,495/mo")
        self.assertEqual(drawer.locator(".drawer-score").text_content().strip(), "Match 96/100")
        self.assertIn("2240 Jackson St #4", drawer.locator(".drawer-address").text_content())
        self.assertIn("1 bd · 1 ba · 820 sq ft · Pacific Heights", drawer.locator(".drawer-sub").text_content())
        self.assertIn("Top-floor curved bay windows", drawer.text_content())
        self.assertIn("Top floor walk-up (3 flights)", drawer.text_content())
        self.assertIn("1 parking space included", drawer.text_content())
        self.assertEqual(drawer.locator(".gallery-count").text_content().strip(), "1 / 3")

        ext_link = drawer.locator(".drawer-primary-link")
        self.assertEqual(ext_link.get_attribute("target"), "_blank")
        self.assertEqual(ext_link.get_attribute("href"), "https://example.test/listings/fix-t1-new-1bd")

        # Close with X button
        page.locator("#drawer-close").click()
        self.assertTrue(drawer.evaluate("el => el.classList.contains('hidden')"))

        # Reopen and close with Escape
        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))
        page.keyboard.press("Escape")
        self.assertTrue(drawer.evaluate("el => el.classList.contains('hidden')"))
        self.assert_clean_runtime()

    def test_12_07_drawer_save_and_hide_buttons_sync(self):
        page = self.new_page()
        page.locator(".card[data-id='fix-t2-drop-2bd']").click()

        star_btn = page.locator("#drawer-star")
        self.assertEqual(star_btn.text_content().strip(), "Save")
        star_btn.click()
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        self.assertEqual(star_btn.text_content().strip(), "Saved")
        self.assertEqual(star_btn.get_attribute("aria-pressed"), "true")
        self.assertEqual(self.textdb_posts[-1]["saved"], ["fix-t2-drop-2bd"])

        # Hide from drawer closes drawer and updates textdb
        page.locator("#drawer-hide").click()
        self.wait_until(lambda: len(self.textdb_posts) >= 2, timeout=3.0)
        self.assertTrue(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(self.textdb_posts[-1]["hidden"], ["fix-t2-drop-2bd"])
        self.assertEqual(self.textdb_posts[-1]["saved"], [])
        self.assert_clean_runtime()

    def test_12_08_drawer_gallery_carousel_next_prev_wrap_and_thumbs(self):
        page = self.new_page()
        page.locator(".card[data-id='fix-t1-new-1bd']").click()

        main_img = page.locator("#drawer-main-img")
        count_el = page.locator("#drawer-body .gallery-count")
        self.assertEqual(count_el.text_content().strip(), "1 / 3")
        self.assertEqual(main_img.get_attribute("src"), "https://img.test/t1-1.jpg")

        page.locator("#d-next").click()
        self.assertEqual(count_el.text_content().strip(), "2 / 3")
        self.assertEqual(main_img.get_attribute("src"), "https://img.test/t1-2.jpg")

        page.locator("#d-next").click()
        self.assertEqual(count_el.text_content().strip(), "3 / 3")
        self.assertEqual(main_img.get_attribute("src"), "https://img.test/t1-3.jpg")

        # Wrap forward 3 -> 1
        page.locator("#d-next").click()
        self.assertEqual(count_el.text_content().strip(), "1 / 3")
        self.assertEqual(main_img.get_attribute("src"), "https://img.test/t1-1.jpg")

        # Wrap backward 1 -> 3
        page.locator("#d-prev").click()
        self.assertEqual(count_el.text_content().strip(), "3 / 3")
        self.assertEqual(main_img.get_attribute("src"), "https://img.test/t1-3.jpg")

        # Click thumbnail index 1 (2nd photo)
        page.locator("#drawer-body .gallery-thumb[data-thumb='1']").click()
        self.assertEqual(count_el.text_content().strip(), "2 / 3")
        self.assertEqual(main_img.get_attribute("src"), "https://img.test/t1-2.jpg")
        self.assert_clean_runtime()

    def test_12_09_card_inline_photo_carousel(self):
        page = self.new_page()
        card = page.locator(".card[data-id='fix-t1-new-1bd']")
        img = card.locator("img[data-card-img]")
        self.assertEqual(img.get_attribute("src"), "https://img.test/t1-1.jpg")

        card.locator("button[data-action='next']").click(force=True)
        self.assertEqual(img.get_attribute("src"), "https://img.test/t1-2.jpg")
        self.assertTrue(card.locator(".photo-dot").nth(1).evaluate("el => el.classList.contains('active')"))
        # Drawer must NOT have opened
        self.assertTrue(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))

        card.locator("button[data-action='prev']").click(force=True)
        self.assertEqual(img.get_attribute("src"), "https://img.test/t1-1.jpg")
        self.assert_clean_runtime()

    def test_12_10_fullscreen_lightbox_navigation_zoom_and_escape(self):
        page = self.new_page()
        page.locator(".card[data-id='fix-t1-new-1bd']").click()

        page.locator("#d-expand").click()
        lb = page.locator("#lightbox")
        lb_img = page.locator("#lightbox-img")
        lb_count = page.locator("#lightbox-count")
        self.assertFalse(lb.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(lb_count.text_content().strip(), "1 / 3")
        self.assertEqual(lb_img.get_attribute("src"), "https://img.test/t1-1.jpg")

        page.keyboard.press("ArrowRight")
        self.assertEqual(lb_count.text_content().strip(), "2 / 3")
        self.assertEqual(lb_img.get_attribute("src"), "https://img.test/t1-2.jpg")

        page.keyboard.press("ArrowLeft")
        self.assertEqual(lb_count.text_content().strip(), "1 / 3")
        self.assertEqual(lb_img.get_attribute("src"), "https://img.test/t1-1.jpg")

        lb_img.click()
        self.assertTrue(lb_img.evaluate("el => el.classList.contains('is-zoomed')"))

        # First Escape closes lightbox only, leaving drawer open
        page.keyboard.press("Escape")
        self.assertTrue(lb.evaluate("el => el.classList.contains('hidden')"))
        self.assertFalse(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))

        # Second Escape closes drawer
        page.keyboard.press("Escape")
        self.assertTrue(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assert_clean_runtime()

    def test_12_11_hover_card_activates_map_beacon_and_pin(self):
        page = self.new_page()
        card = page.locator(".card[data-id='fix-t1-new-1bd']")
        box = card.bounding_box()
        self.assertIsNotNone(box)

        # Move pointer across card to trigger grid pointermove listener
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        beacon = page.locator("#map .sf-beacon")
        self.wait_until(lambda: beacon.count() == 1, timeout=2.0)
        self.assertEqual(beacon.text_content().strip(), "$4.5K")
        self.assertTrue(page.locator(".sf-pin", has_text="$4.5K").evaluate("el => el.classList.contains('is-active')"))

        # Move pointer outside grid -> clears beacon
        page.mouse.move(10, 10)
        self.wait_until(lambda: beacon.count() == 0, timeout=2.0)
        self.assertEqual(beacon.count(), 0)
        self.assert_clean_runtime()

    # =========================================================================
    # ITERATION 13: Round 2 Fixes (legacy_ids, Zoom 20, textdb Sync, UX Polish)
    # =========================================================================

    def test_13_01_legacy_ids_saved_matching_and_untoggle(self):
        legacy_key = "url:https://towerrents.appfolio.com/listings/detail/8232d4ab-1be3-45ee-86d7-66ba36fe59af"
        canonical_key = "addr:20-24a cumberland st #24"
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": canonical_key,
                    "dedup_key": canonical_key,
                    "legacy_ids": [legacy_key],
                    "status": "ACTIVE",
                    "is_new_today": False,
                    "first_seen": "2026-11-28",
                    "score": 95,
                    "title": "Mission Dolores 20-24A Cumberland St #24",
                    "address": "20-24A Cumberland St #24, San Francisco, CA 94110",
                    "neighborhood": "Mission Dolores",
                    "neighborhood_tier": "Tier 1",
                    "price": 4650,
                    "beds": 2,
                    "baths": 1,
                    "images": ["https://img.test/cumberland.jpg"],
                    "lat": 37.7585,
                    "lng": -122.4265,
                }
            ],
        }
        page = self.new_page(
            initial_textdb={"saved": [legacy_key], "hidden": [], "updated_at": 1000},
            listings_payload=payload,
        )

        # Saved via legacy_id resolves seamlessly on card, pin, header badge, and Saved filter
        self.assertEqual(page.locator("#starred-count").text_content().strip(), "(1)")
        save_btn = page.locator(f".card[data-id='{canonical_key}'] button[data-action='save']")
        self.assertTrue(save_btn.evaluate("el => el.classList.contains('is-saved')"))
        self.assertTrue(page.locator(".sf-pin", has_text="$4.7K").evaluate("el => el.classList.contains('is-saved')"))

        page.locator("#starred-btn").click()
        self.assertEqual(self.card_ids(page), [canonical_key])

        # Untoggling removes BOTH canonical_key and legacy_key cleanly from textdb.dev
        save_btn.click()
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        self.assertEqual(self.textdb_posts[-1]["saved"], [])
        self.assertTrue(page.locator("#starred-count").evaluate("el => el.classList.contains('hidden')"))
        self.assert_clean_runtime()

    def test_13_02_price_drop_pill_drawer_badge_verify_and_multi_url_chips(self):
        page = self.new_page()
        drop_card = page.locator(".card[data-id='fix-t2-drop-2bd']")
        self.assertEqual(drop_card.locator(".price-drop-pill").text_content().strip(), "-$300")

        # Multi-URL listing shows secondary link chip on card
        t1_card = page.locator(".card[data-id='fix-t1-new-1bd']")
        self.assertEqual(t1_card.locator(".card-ext-chip").count(), 1)
        self.assertIn("Craigslist", t1_card.locator(".card-ext-chip").text_content())

        # Drawer shows PRICE_DROP badge and all_in_note
        drop_card.click()
        drawer = page.locator("#detail-drawer")
        self.assertEqual(drawer.locator(".price-drop-badge").text_content().strip(), "Price drop -$300")
        self.assertIn("$4,800/mo after $300 reduction", drawer.text_content())
        page.locator("#drawer-close").click()

        # Drawer preserves Verify caution rows with subtle muted badge instead of stripping them
        page.locator(".card[data-id='fix-t1-new-nophotos']").click()
        self.assertIn("Rent control", drawer.text_content())
        self.assertEqual(drawer.locator(".fact-badge-verify").text_content().strip(), "Verify")
        self.assert_clean_runtime()

    def test_13_03_zoom20_colocated_same_building_pins_no_overlap(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": f"950-franklin-{u}",
                    "status": "ACTIVE",
                    "score": 90 - i,
                    "title": f"950 Franklin St #{u}",
                    "address": f"950 Franklin St #{u}, San Francisco, CA 94109",
                    "neighborhood": "Cathedral Hill",
                    "neighborhood_tier": "Tier 2",
                    "price": 3800 + i * 200,
                    "beds": 1,
                    "baths": 1,
                    "images": [f"https://img.test/f{i}.jpg"],
                    "lat": 37.7840,
                    "lng": -122.4230,
                }
                for i, u in enumerate(["301", "402", "505"])
            ],
        }
        page = self.new_page(listings_payload=payload)

        # At Zoom 17, co-located units group into a single building cluster badge (0 overlapping pins)
        page.evaluate("() => map.setView([37.7840, -122.4230], 17, { animate: false })")
        self.wait_until(lambda: page.locator(".sf-cluster").count() == 1, timeout=3.0)
        self.assertEqual(page.locator(".sf-cluster").text_content().strip(), "3")
        self.assertEqual(page.locator(".sf-pin").count(), 0)

        # At Zoom 20, all 3 co-located pins uncluster and have zero bounding-box overlap
        page.evaluate("() => map.setView([37.7840, -122.4230], 20, { animate: false })")
        self.wait_until(lambda: page.locator(".sf-pin").count() == 3, timeout=3.0)
        boxes = page.evaluate(
            """() => Array.from(document.querySelectorAll('.sf-pin')).map(el => {
                const r = el.getBoundingClientRect();
                return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, text: el.textContent.trim() };
            })"""
        )
        self.assertEqual(len(boxes), 3)
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                ix = max(0, min(a["right"], b["right"]) - max(a["left"], b["left"]))
                iy = max(0, min(a["bottom"], b["bottom"]) - max(a["top"], b["top"]))
                self.assertEqual(ix * iy, 0, f"Overlapping Zoom 20 pins: {a} vs {b}")

        # Verify every co-located pin at Zoom 20 is clickable
        for price_label in ("$3.8K", "$4.0K", "$4.2K"):
            page.locator(".sf-pin", has_text=price_label).click()
            page.locator(".leaflet-popup-content").wait_for(state="visible", timeout=2000)
            page.locator(".leaflet-popup-close-button").click()
            page.locator(".leaflet-popup-content").wait_for(state="hidden", timeout=2000)
        self.assert_clean_runtime()

    def test_13_04_textdb_transient_get_failure_never_clobbers_and_serializes(self):
        # Remote bucket already has Zach & Trileen's existing saved unit
        self.textdb_status = 500
        page = self.new_page(
            initial_textdb={"saved": ["existing-saved-unit"], "hidden": [], "updated_at": 5000}
        )

        # While GET/POST returns 500, saving locally must NEVER issue a clobbering POST
        page.locator(".card[data-id='fix-t1-new-1bd'] button[data-action='save']").click()
        self.flush_sync_queues(page)
        self.assertEqual(len(self.textdb_posts), 0)
        self.assertEqual(self.textdb_state["saved"], ["existing-saved-unit"])
        self.assertEqual(page.locator("#starred-count").text_content().strip(), "(1)")

        # Recover textdb.dev to 200 and trigger focus sync -> merges pending op onto remote saved set
        self.textdb_status = 200
        page.evaluate("() => window.dispatchEvent(new Event('focus'))")
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        self.assertEqual(set(self.textdb_posts[-1]["saved"]), {"existing-saved-unit", "fix-t1-new-1bd"})

        # Rapid 3-click save sequence serializes cleanly with zero lost updates
        page.locator(".card[data-id='fix-t2-drop-2bd'] button[data-action='save']").click()
        page.locator(".card[data-id='fix-t3-new-1bd-cheap'] button[data-action='save']").click()
        page.locator(".card[data-id='fix-t2-active-2bd'] button[data-action='save']").click()
        self.wait_until(lambda: len(self.textdb_state["saved"]) == 5, timeout=4.0)
        self.assertEqual(
            set(self.textdb_state["saved"]),
            {
                "existing-saved-unit",
                "fix-t1-new-1bd",
                "fix-t2-drop-2bd",
                "fix-t3-new-1bd-cheap",
                "fix-t2-active-2bd",
            },
        )
        self.assertEqual(self.page_errors, [])
        self.assertEqual(self.failed_local_requests, [])

    def test_13_05_lightbox_broken_image_fallback_and_tablet_arrows(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "lb-fallback-unit",
                    "status": "NEW",
                    "score": 90,
                    "title": "Lightbox Fallback Test",
                    "address": "100 Market St, San Francisco, CA 94105",
                    "neighborhood": "SoMa",
                    "neighborhood_tier": "Tier 2",
                    "price": 4000,
                    "beds": 1,
                    "baths": 1,
                    "images": [
                        "https://img.test/ok-1.jpg",
                        "https://broken.test/lb-404.jpg",
                        "https://img.test/ok-3.jpg",
                    ],
                    "lat": 37.789,
                    "lng": -122.394,
                }
            ],
        }
        page = self.new_page(
            viewport={"width": 1024, "height": 768},
            has_touch=True,
            listings_payload=payload,
        )

        # >860px touch tablet shows card photo arrows without requiring hover
        card = page.locator(".card[data-id='lb-fallback-unit']")
        prev_opacity = float(card.locator(".photo-prev").evaluate("el => getComputedStyle(el).opacity"))
        self.assertGreater(prev_opacity, 0.5)

        card.click()
        page.locator("#d-expand").click()
        lb_img = page.locator("#lightbox-img")
        self.assertEqual(lb_img.get_attribute("src"), "https://img.test/ok-1.jpg")

        # Next photo hits broken.test -> auto-advances smoothly to ok-3.jpg
        page.locator("#lightbox-next").click()
        self.wait_until(lambda: lb_img.get_attribute("src") == "https://img.test/ok-3.jpg", timeout=3.0)
        self.assertEqual(lb_img.get_attribute("src"), "https://img.test/ok-3.jpg")
        self.assertFalse(page.locator("#lightbox").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(self.page_errors, [])

    def test_13_06_desktop_drawer_backdrop_click_closes(self):
        page = self.new_page(viewport={"width": 1520, "height": 940})
        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        drawer = page.locator("#detail-drawer")
        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))

        # In split view on desktop, right-hand clicks pass through to the live map without closing drawer
        page.mouse.click(1350, 500)
        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))

        # In list view (no map on RHS), clicking the right-hand backdrop closes the drawer
        page.locator("#view-toggle button[data-view='list']").click()
        page.mouse.click(1350, 500)
        self.assertTrue(drawer.evaluate("el => el.classList.contains('hidden')"))
        self.assert_clean_runtime()

    # =========================================================================
    # ITERATION 14 (UX v12): Drawer Prev/Next, Keyboard Triage, $/sf, Outdoor
    # =========================================================================

    def test_14_01_drawer_prev_next_buttons_and_position_counter(self):
        page = self.new_page(viewport={"width": 1520, "height": 940})
        ids = self.card_ids(page)
        self.assertEqual(len(ids), 10)

        page.locator(f".card[data-id='{ids[0]}']").click()
        drawer = page.locator("#detail-drawer")
        prev_btn = page.locator("#drawer-prev")
        next_btn = page.locator("#drawer-next")
        pos_el = page.locator("#drawer-pos")

        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(pos_el.text_content().strip(), "1 / 10")
        self.assertTrue(prev_btn.is_disabled())
        self.assertFalse(next_btn.is_disabled())

        # Scroll drawer down, then step next -> resets scrollTop to 0 and updates position + active card
        page.evaluate("() => { document.getElementById('drawer-body').scrollTop = 250; }")
        next_btn.click()
        self.assertEqual(pos_el.text_content().strip(), "2 / 10")
        self.assertFalse(prev_btn.is_disabled())
        self.assertEqual(page.evaluate("() => document.getElementById('drawer-body').scrollTop"), 0)
        self.assertIn(ids[1], page.locator(".card.is-selected").get_attribute("data-id"))

        # Step to last listing -> next becomes disabled
        for _ in range(8):
            next_btn.click()
        self.assertEqual(pos_el.text_content().strip(), "10 / 10")
        self.assertTrue(next_btn.is_disabled())
        self.assertFalse(prev_btn.is_disabled())

        prev_btn.click()
        self.assertEqual(pos_el.text_content().strip(), "9 / 10")
        self.assertFalse(next_btn.is_disabled())
        self.assert_clean_runtime()

        # Verify 390px mobile drawer header has no wrapping or horizontal overflow
        mobile = self.new_page(viewport={"width": 390, "height": 844})
        mobile.locator(f".card[data-id='{ids[0]}']").click()
        self.assertEqual(mobile.locator("#drawer-pos").text_content().strip(), "1 / 10")
        head_ok = mobile.evaluate(
            """() => {
              const h = document.querySelector('.drawer-head');
              return h.scrollWidth <= h.clientWidth && document.documentElement.scrollWidth <= window.innerWidth;
            }"""
        )
        self.assertTrue(head_ok, "Mobile drawer header must not overflow horizontally")
        self.assert_clean_runtime()

    def test_14_02_keyboard_triage_and_input_guard(self):
        page = self.new_page(viewport={"width": 1520, "height": 940})
        ids = self.card_ids(page)

        page.locator(f".card[data-id='{ids[0]}']").click()
        self.assertTrue(page.locator(".drawer-kbd-hint").is_visible())
        self.assertIn("J/K next/prev", page.locator(".drawer-kbd-hint").text_content())
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "1 / 10")

        # J / ArrowDown step forward; K / ArrowUp step backward
        page.keyboard.press("j")
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "2 / 10")
        page.keyboard.press("ArrowDown")
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "3 / 10")
        page.keyboard.press("k")
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "2 / 10")
        page.keyboard.press("ArrowUp")
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "1 / 10")

        # S toggles save on current listing
        page.keyboard.press("s")
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        self.assertEqual(page.locator("#drawer-star").text_content().strip(), "Saved")
        self.assertEqual(page.locator("#starred-count").text_content().strip(), "(1)")

        # Modifier keys (Ctrl+K / Meta+S) and typing inside focused #search-input must NEVER trigger triage
        page.keyboard.press("Control+k")
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "1 / 10")

        search = page.locator("#search-input")
        search.focus()
        page.keyboard.type("jks")
        self.assertEqual(search.input_value(), "jks")
        self.assertEqual(page.locator("#drawer-star").text_content().strip(), "Saved")
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "1 / 10")
        search.fill("")
        page.evaluate("() => document.activeElement && document.activeElement.blur()")
        page.wait_for_function("() => document.querySelectorAll('.card').length === 10")

        # H hides current listing and advances to next listing cleanly
        page.keyboard.press("h")
        self.wait_until(lambda: len(self.textdb_posts) >= 2, timeout=3.0)
        self.assertFalse(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "1 / 9")
        self.assertNotIn(ids[0], self.card_ids(page))

        # Jump to last listing and press H -> steps back to previous listing (8 / 8)
        for _ in range(8):
            page.keyboard.press("j")
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "9 / 9")
        page.keyboard.press("h")
        self.wait_until(lambda: len(self.textdb_posts) >= 3, timeout=3.0)
        self.assertFalse(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "8 / 8")
        self.assert_clean_runtime()

    def test_14_03_ppsf_asc_sort_and_drawer_spec(self):
        page = self.new_page()
        page.locator("#filters-btn").click()
        page.locator("#sort-select").select_option("ppsf_asc")

        ids_ppsf = self.card_ids(page)
        # 4600/1180=$3.90/sf < 4200/1050=$4.00/sf (score 90) < 5000/1250=$4.00/sf (score 84) < ... < null sqft
        self.assertEqual(ids_ppsf[0], "fix-t4-active-2bd-nonrc")
        self.assertEqual(ids_ppsf[1], "fix-t2-active-2bd")
        self.assertEqual(ids_ppsf[2], "fix-t4-new-2bd-high")
        self.assertEqual(ids_ppsf[-1], "fix-t1-new-nophotos")

        # Drawer specs line includes $/sf when price & sqft are valid
        page.locator(".card[data-id='fix-t4-active-2bd-nonrc']").click()
        sub_text = page.locator("#drawer-body .drawer-sub").text_content()
        self.assertIn("1,180 sq ft", sub_text)
        self.assertIn("$3.90/sf", sub_text)

        # Missing sqft listing omits $/sf cleanly
        page.locator("#drawer-close").click()
        page.locator(".card[data-id='fix-t1-new-nophotos']").click()
        no_sqft_sub = page.locator("#drawer-body .drawer-sub").text_content()
        self.assertNotIn("/sf", no_sqft_sub)
        self.assert_clean_runtime()

    def test_14_04_outdoor_space_filter(self):
        page = self.new_page()
        page.locator("#filters-btn").click()
        outdoor_cb = page.locator("input[data-filter='outdoor']")
        outdoor_cb.check()

        # In fixture data, fix-t3-new-1bd-cheap ("Garden") and fix-t2-active-1bd-mid ("Sunroom") match
        self.assertEqual(set(self.card_ids(page)), {"fix-t3-new-1bd-cheap", "fix-t2-active-1bd-mid"})
        self.assertEqual(page.locator(".sf-pin").count(), 2)
        outdoor_cb.uncheck()
        self.assertEqual(page.locator(".card").count(), 10)
        self.assert_clean_runtime()

        # Verify deck/patio/balcony/yard/terrace/courtyard keywords match on custom payload
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {"id": "out-deck", "score": 90, "title": "Unit with private deck", "price": 4000, "beds": 1, "baths": 1, "lat": 37.78, "lng": -122.42, "images": []},
                {"id": "out-patio", "score": 89, "title": "Bright 1BR", "why_ranked_here": "Includes sunny patio", "price": 4000, "beds": 1, "baths": 1, "lat": 37.781, "lng": -122.421, "images": []},
                {"id": "out-balcony", "score": 88, "title": "Modern flat", "light_and_character": "Walk-out balcony", "price": 4000, "beds": 1, "baths": 1, "lat": 37.782, "lng": -122.422, "images": []},
                {"id": "out-yard", "score": 87, "title": "Cottage", "notes": "Shared backyard", "price": 4000, "beds": 1, "baths": 1, "lat": 37.783, "lng": -122.423, "images": []},
                {"id": "out-terrace", "score": 86, "title": "Penthouse", "pros": ["Private terrace"], "price": 4000, "beds": 1, "baths": 1, "lat": 37.784, "lng": -122.424, "images": []},
                {"id": "out-courtyard", "score": 85, "title": "Loft", "all_in_note": "Quiet courtyard access", "price": 4000, "beds": 1, "baths": 1, "lat": 37.785, "lng": -122.425, "images": []},
                {"id": "no-outdoor", "score": 84, "title": "Interior studio", "why_ranked_here": "Near transit", "price": 3500, "beds": 1, "baths": 1, "lat": 37.786, "lng": -122.426, "images": []},
            ],
        }
        p2 = self.new_page(listings_payload=payload)
        p2.locator("#filters-btn").click()
        p2.locator("input[data-filter='outdoor']").check()
        self.assertEqual(
            set(self.card_ids(p2)),
            {"out-deck", "out-patio", "out-balcony", "out-yard", "out-terrace", "out-courtyard"},
        )
        self.assert_clean_runtime()

    def test_14_05_card_photo_dots_show_all_photos_without_5_cap(self):
        photos_18 = [f"https://example.com/photo-{i}.jpg" for i in range(18)]
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "many-photos",
                    "score": 92,
                    "title": "18-photo test unit",
                    "address": "100 Main St, San Francisco, CA 94114",
                    "price": 4200,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.76,
                    "lng": -122.43,
                    "images": photos_18,
                }
            ],
        }
        page = self.new_page(listings_payload=payload)
        card = page.locator(".card[data-id='many-photos']")
        dots = card.locator(".photo-dot")
        self.assertEqual(dots.count(), 18)
        self.assertTrue("is-dense" in (card.locator(".photo-dots").get_attribute("class") or ""))
        self.assertEqual(card.locator(".photo-dot.active").get_attribute("data-photo-idx"), "0")
        # Step 6 times (past the old 5-dot cap) and verify active dot is index 6, not wrapped to 1
        next_btn = card.locator(".photo-next")
        for _ in range(6):
            next_btn.click(force=True)
        self.assertEqual(card.locator(".photo-dot.active").get_attribute("data-photo-idx"), "6")
        self.assert_clean_runtime()

    def test_14_06_map_single_wheel_notch_zooms_by_one_level(self):
        page = self.new_page()
        page.wait_for_selector("#map .leaflet-control-zoom-in")
        box = page.locator("#map").bounding_box()
        self.assertIsNotNone(box)
        zoom_before = page.evaluate("() => map.getZoom()")
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        # Standard single discrete mouse-wheel notch (deltaY = -120) zooms by a smooth fine fractional step (~0.24)
        page.mouse.wheel(0, -120)
        self.wait_until(
            lambda: page.evaluate(f"() => map.getZoom() > {zoom_before} && !map._animatingZoom"),
            timeout=3.0,
        )
        self.wait_animation_frames(page, 2)
        zoom_after = page.evaluate("() => map.getZoom()")
        self.assertGreater(zoom_after - zoom_before, 0.1)
        self.assertLessEqual(zoom_after - zoom_before, 0.35)
        self.assert_clean_runtime()

    def test_14_07_not_seen_filter_excludes_viewed_saved_and_interacted(self):
        page = self.new_page()
        unseen_btn = page.locator("#unseen-only-btn")
        self.assertTrue(unseen_btn.is_visible())
        # Initially 10 active fixtures; none viewed or saved yet
        self.assertEqual(page.locator("#unseen-only-count").text_content(), "(10)")

        ids = self.card_ids(page)
        id_opened, id_photos, id_saved = ids[0], ids[1], ids[2]

        # 1. Open drawer on first card -> marks viewed
        page.locator(f".card[data-id='{id_opened}']").click()
        page.locator("#drawer-close").click()
        # 2. Step photo on second card -> marks viewed
        next_btn = page.locator(f".card[data-id='{id_photos}'] .photo-next")
        if next_btn.count():
            next_btn.click(force=True)
        else:
            page.locator(f".card[data-id='{id_photos}']").click()
            page.locator("#drawer-close").click()
        # 3. Save third card -> marks saved + viewed
        page.locator(f".card[data-id='{id_saved}'] .tool-icon[data-action='save']").click()

        self.assertEqual(page.locator("#unseen-only-count").text_content(), "(7)")

        # Toggle Not seen ON -> excludes all 3 interacted cards
        unseen_btn.click()
        self.assertEqual(unseen_btn.get_attribute("aria-pressed"), "true")
        remaining = set(self.card_ids(page))
        self.assertEqual(len(remaining), 7)
        self.assertNotIn(id_opened, remaining)
        self.assertNotIn(id_photos, remaining)
        self.assertNotIn(id_saved, remaining)

        # Clicking a remaining card while Not seen is ON keeps drawer open and ticks badge down
        fourth_id = self.card_ids(page)[0]
        page.locator(f".card[data-id='{fourth_id}']").click()
        self.assertTrue(page.locator("#detail-drawer").is_visible())
        self.assertEqual(page.locator("#unseen-only-count").text_content(), "(6)")
        page.locator("#drawer-close").click()

        # Clear all resets Not seen
        page.locator("#filters-btn").click()
        page.locator("#reset-filters-btn").click()
        self.assertEqual(unseen_btn.get_attribute("aria-pressed"), "false")
        self.assertEqual(page.locator(".card").count(), 10)
        self.assert_clean_runtime()

    def test_14_08_card_links_dedup_same_source_and_never_overflow(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "golden-gate-12",
                    "status": "ACTIVE",
                    "score": 94,
                    "title": "1763 Golden Gate Ave #12",
                    "address": "1763 Golden Gate Ave #12, San Francisco, CA 94115",
                    "neighborhood": "Lower Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 4300,
                    "beds": 2,
                    "baths": 1,
                    "sqft": 950,
                    "laundry": "In-unit laundry",
                    "move_in_date": "Now",
                    "images": ["https://img.test/gg1.jpg"],
                    "lat": 37.7785,
                    "lng": -122.4395,
                    "urls": [
                        {"source": "Barsha Properties", "url": "https://barsha.test/unit-12-a"},
                        {"source": "barsha properties", "url": "https://barsha.test/unit-12-b"},
                        {"source": "Barsha Properties", "url": "https://barsha.test/unit-12-c"},
                        {"source": "Craigslist SF", "url": "https://sfbay.craigslist.org/sfc/apa/123.html"},
                        {"source": "Zillow", "url": "https://zillow.com/homedetails/123"},
                        {"source": "Apartments.com", "url": "https://apartments.com/1763-golden-gate/12"},
                    ],
                },
                {
                    "id": "neighbor-card",
                    "status": "ACTIVE",
                    "score": 90,
                    "title": "1800 Sutter St #4",
                    "address": "1800 Sutter St #4, San Francisco, CA 94115",
                    "neighborhood": "Lower Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "images": ["https://img.test/sutter1.jpg"],
                    "lat": 37.7860,
                    "lng": -122.4300,
                    "urls": [
                        {"source": "Meridian Management Group", "url": "https://meridian.test/1"},
                        {"source": "Craigslist", "url": "https://sfbay.craigslist.org/sfc/apa/456.html"},
                        {"source": "Corcoran SF Rentals", "url": "https://corcoran.test/456"},
                    ],
                },
            ],
        }
        page = self.new_page(viewport={"width": 1180, "height": 900}, listings_payload=payload)
        card = page.locator(".card[data-id='golden-gate-12']")
        self.assertEqual(card.count(), 1)

        # Card shows 1 primary link + at most 2 distinct extra chips (3 links total), no duplicate sources
        card_links = card.locator(".card-links a")
        self.assertEqual(card_links.count(), 3)
        link_texts = [t.strip() for t in card_links.all_text_contents()]
        barsha_links = [t for t in link_texts if "barsha properties" in t.lower()]
        self.assertEqual(len(barsha_links), 1, f"Expected exactly 1 Barsha Properties link, got {link_texts}")
        self.assertEqual(
            card.locator(".card-ext-link").get_attribute("href"),
            "https://barsha.test/unit-12-a",
        )
        self.assertEqual(card.locator(".card-ext-chip").count(), 2)

        # Every .card-links bounding box stays strictly inside its parent .card bounding box
        for cid in ("golden-gate-12", "neighbor-card"):
            c = page.locator(f".card[data-id='{cid}']")
            card_box = c.bounding_box()
            links_box = c.locator(".card-links").bounding_box()
            self.assertIsNotNone(card_box)
            self.assertIsNotNone(links_box)
            self.assertLessEqual(
                links_box["x"] + links_box["width"],
                card_box["x"] + card_box["width"] + 1,
                f"Card links overflowed parent card for {cid}: links={links_box}, card={card_box}",
            )

        # Drawer CTA links also deduplicate repeated same-source URLs
        card.click()
        drawer_links = page.locator("#detail-drawer .drawer-cta-row a")
        drawer_texts = [t.strip() for t in drawer_links.all_text_contents()]
        drawer_barsha = [t for t in drawer_texts if "barsha properties" in t.lower()]
        self.assertEqual(len(drawer_barsha), 1, f"Expected 1 Barsha CTA in drawer, got {drawer_texts}")
        self.assertEqual(drawer_links.count(), 4)
        self.assert_clean_runtime()

    # =========================================================================
    # ITERATION 15: Cycle 21 Stability, Sync, Map, Drawer, Lightbox & Responsive
    # =========================================================================

    def test_15_01_search_this_area_switch_to_list_preserves_cards(self):
        page = self.new_page(viewport={"width": 1520, "height": 940})
        self.assertEqual(page.locator(".card").count(), 10)

        zoom_before = page.evaluate("() => map.getZoom()")
        page.locator("#map-bounds-checkbox").check()
        page.locator(".leaflet-control-zoom-in").click()
        self.wait_until(lambda: page.evaluate("() => map.getZoom()") == zoom_before + 1, timeout=3.0)
        page.locator(".leaflet-control-zoom-in").click()
        self.wait_until(lambda: page.evaluate("() => map.getZoom()") == zoom_before + 2, timeout=3.0)
        self.wait_until(lambda: page.locator(".card").count() < 10, timeout=3.0)
        self.wait_until(lambda: page.evaluate("() => !map._animatingZoom && !suppressMapFilter"), timeout=3.0)
        self.wait_animation_frames(page, 2)
        zoomed_ids = self.card_ids(page)
        self.assertGreater(len(zoomed_ids), 0)
        self.assertLess(len(zoomed_ids), 10)

        # Switching Split -> List hides .map-pane (0x0); ResizeObserver must NOT wipe cards to 0
        page.locator("#view-toggle button[data-view='list']").click()
        self.wait_until(
            lambda: page.evaluate("() => document.querySelector('.map-pane').offsetWidth === 0 && !suppressMapFilter"),
            timeout=3.0,
        )
        self.wait_animation_frames(page, 2)
        self.assertEqual(self.card_ids(page), zoomed_ids)

        # Applying another filter/sort in List view keeps using lastValidMapBounds
        page.locator("#filters-btn").click()
        page.locator("#sort-select").select_option("price_asc")
        self.assertEqual(set(self.card_ids(page)), set(zoomed_ids))

        # Switching back to Split keeps the same filtered cards
        page.locator("#view-toggle button[data-view='split']").click()
        self.wait_until(
            lambda: page.evaluate(
                "() => { const el = document.getElementById('map'); const sz = map.getSize(); return el.clientWidth > 0 && sz.x === el.clientWidth && !suppressMapFilter; }"
            ),
            timeout=3.0,
        )
        self.wait_animation_frames(page, 2)
        self.assertEqual(set(self.card_ids(page)), set(zoomed_ids))
        self.assert_clean_runtime()

    def test_15_02_not_seen_and_saved_drawer_save_preserves_jk_navigation_and_beacon(self):
        page = self.new_page(viewport={"width": 1520, "height": 940})
        page.locator("#unseen-only-btn").click()
        unseen_ids = self.card_ids(page)
        self.assertEqual(len(unseen_ids), 10)

        # Open 2nd unseen listing (index 1 -> "2 / 10")
        page.locator(f".card[data-id='{unseen_ids[1]}']").click()
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "2 / 10")
        self.assertEqual(page.locator("#map .sf-beacon").count(), 1)

        # Press S to save -> listing removed from Not seen list, drawer stays open with beacon & anchor intact
        page.keyboard.press("s")
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        self.assertFalse(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.locator("#drawer-star").text_content().strip(), "Saved")
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "Saved · 9")
        self.assertEqual(page.locator("#map .sf-beacon").count(), 1)
        self.assertFalse(page.locator("#drawer-prev").is_disabled())
        self.assertFalse(page.locator("#drawer-next").is_disabled())

        # Press J -> must advance to TRUE next unseen listing (unseen_ids[2] at "2 / 9"), NEVER jump to 1 / 9
        page.keyboard.press("j")
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "2 / 9")
        self.assertEqual(page.evaluate("() => state.drawerId"), unseen_ids[2])

        # Press K -> steps back to unseen_ids[0] ("1 / 9")
        page.keyboard.press("k")
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "1 / 9")
        self.assertEqual(page.evaluate("() => state.drawerId"), unseen_ids[0])
        page.locator("#drawer-close").click()

        # Also verify Saved filter: save 2 more listings (total 3 saved), open 2nd, unsave with S, J advances to 3rd
        page.locator("#unseen-only-btn").click()
        page.locator(f".card[data-id='{unseen_ids[2]}'] button[data-action='save']").click()
        page.locator(f".card[data-id='{unseen_ids[3]}'] button[data-action='save']").click()
        self.wait_until(lambda: len(self.textdb_posts) >= 3, timeout=3.0)

        page.locator("#starred-btn").click()
        saved_order = self.card_ids(page)
        self.assertEqual(len(saved_order), 3)
        page.locator(f".card[data-id='{saved_order[1]}']").click()
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "2 / 3")

        page.keyboard.press("s")  # Unsave middle item
        self.wait_until(lambda: len(self.textdb_posts) >= 4, timeout=3.0)
        self.assertEqual(page.locator("#drawer-star").text_content().strip(), "Save")
        page.keyboard.press("j")
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "2 / 2")
        self.assertEqual(page.evaluate("() => state.drawerId"), saved_order[2])
        self.assert_clean_runtime()

    def test_15_03_concurrent_saves_delayed_push_non_object_json_and_reload_flush(self):
        # 1. Remote bucket containing primitive "null" JSON must boot cleanly with zero errors
        self.textdb_raw_get_body = "null"
        p_null = self.new_page()
        self.assertEqual(p_null.locator(".card").count(), 10)
        self.assert_clean_runtime()
        self.textdb_raw_get_body = None

        # 2. Hold first POST in-flight while user saves a second listing and network then fails (500)
        deferred = []

        def post_handler(route, parsed):
            if len(deferred) == 0:
                deferred.append((route, parsed))
                return
            route.fulfill(status=500, content_type="text/plain", body="error")

        self.textdb_post_handler = post_handler
        page = self.new_page()

        # Click Save on listing A -> first POST is held in-flight
        page.locator(".card[data-id='fix-t1-new-1bd'] button[data-action='save']").click()
        self.wait_until(lambda: len(deferred) == 1, timeout=3.0)

        # While A's POST is still in-flight, click Save on listing B and turn textdb offline (500)
        self.textdb_status = 500
        page.locator(".card[data-id='fix-t2-drop-2bd'] button[data-action='save']").click()
        self.assertEqual(page.locator("#starred-count").text_content().strip(), "(2)")

        # Now resolve A's delayed POST (containing only A); B must NOT be clobbered!
        first_route, first_parsed = deferred[0]
        self.textdb_state = {
            "saved": list(first_parsed.get("saved", [])),
            "hidden": list(first_parsed.get("hidden", [])),
            "updated_at": first_parsed.get("updated_at", 1),
        }
        first_route.fulfill(status=200, content_type="text/plain; charset=utf-8", body="ok")

        # Wait for queued second write (B) to finish failing against 500
        self.wait_until(
            lambda: page.evaluate("() => sharedPendingOpsCount === 0"),
            timeout=3.0,
        )
        self.assertEqual(page.locator("#starred-count").text_content().strip(), "(2)")
        saved_ls = set(json.loads(page.evaluate("() => localStorage.getItem('sf_housing_starred_v1')")))
        self.assertEqual(saved_ls, {"fix-t1-new-1bd", "fix-t2-drop-2bd"})
        pending_ls = json.loads(page.evaluate("() => localStorage.getItem('sf_housing_pending_ops_v1')"))
        self.assertTrue(any(op.get("id") == "fix-t2-drop-2bd" for op in pending_ls))

        # Reload page while still offline -> pending op survives reload; then recover to 200 and flush
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        self.assertEqual(page.locator("#starred-count").text_content().strip(), "(2)")

        self.textdb_post_handler = None
        self.textdb_status = 200
        posts_before = len(self.textdb_posts)
        page.evaluate("() => window.dispatchEvent(new Event('focus'))")
        self.wait_until(lambda: len(self.textdb_posts) > posts_before, timeout=3.0)
        self.assertEqual(set(self.textdb_state["saved"]), {"fix-t1-new-1bd", "fix-t2-drop-2bd"})
        self.assertEqual(json.loads(page.evaluate("() => localStorage.getItem('sf_housing_pending_ops_v1')")), [])
        self.assertEqual(self.page_errors, [])
        self.assertEqual(self.failed_local_requests, [])

    def test_15_04_legacy_ids_hidden_viewed_not_seen_and_dedup_key_promotion(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "old-raw-id-hidden",
                    "dedup_key": "addr:101 hidden st #1",
                    "legacy_ids": ["legacy-hidden-key"],
                    "status": "ACTIVE",
                    "score": 90,
                    "title": "Hidden Legacy Unit",
                    "address": "101 Hidden St #1, San Francisco, CA 94115",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 4200,
                    "beds": 1,
                    "baths": 1,
                    "images": ["https://img.test/h1.jpg"],
                    "lat": 37.791,
                    "lng": -122.435,
                },
                {
                    "id": "old-raw-id-viewed",
                    "dedup_key": "addr:202 viewed st #2",
                    "legacy_ids": ["legacy-viewed-key"],
                    "status": "ACTIVE",
                    "score": 88,
                    "title": "Viewed Legacy Unit",
                    "address": "202 Viewed St #2, San Francisco, CA 94115",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 4300,
                    "beds": 1,
                    "baths": 1,
                    "images": ["https://img.test/v1.jpg"],
                    "lat": 37.785,
                    "lng": -122.430,
                },
                {
                    "id": "old-raw-id-fresh",
                    "dedup_key": "addr:303 fresh st #3",
                    "legacy_ids": [],
                    "status": "NEW",
                    "is_new_today": True,
                    "score": 86,
                    "title": "Fresh Promoted Unit",
                    "address": "303 Fresh St #3, San Francisco, CA 94115",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 4400,
                    "beds": 1,
                    "baths": 1,
                    "images": ["https://img.test/f1.jpg"],
                    "lat": 37.780,
                    "lng": -122.425,
                },
            ],
        }
        page = self.new_page(
            initial_textdb={"saved": ["old-raw-id-fresh"], "hidden": ["legacy-hidden-key"], "updated_at": 1000},
            listings_payload=payload,
        )
        # Seed legacy_viewed_key in localStorage and reload so boot() matches it via legacy_ids
        page.evaluate("() => localStorage.setItem('sf_housing_viewed_v1', JSON.stringify(['legacy-viewed-key']))")
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        self.wait_until(lambda: page.locator(".card").count() == 2, timeout=3.0)

        # Hidden unit excluded via legacy_ids; dedup_key promoted to card data-id
        ids = set(self.card_ids(page))
        self.assertEqual(ids, {"addr:202 viewed st #2", "addr:303 fresh st #3"})

        # Old item.id promoted into legacy_ids matches saved set
        self.assertEqual(page.locator("#starred-count").text_content().strip(), "(1)")
        self.assertTrue(
            page.locator(".card[data-id='addr:303 fresh st #3'] button[data-action='save']").evaluate(
                "el => el.classList.contains('is-saved')"
            )
        )

        # Viewed unit matched via legacy_ids shows .is-viewed pin and is excluded by Not seen
        self.assertTrue(page.locator(".sf-pin", has_text="$4.3K").evaluate("el => el.classList.contains('is-viewed')"))
        page.locator("#unseen-only-btn").click()
        self.assertEqual(self.card_ids(page), [])  # 1 hidden, 1 viewed via legacy_id, 1 saved via old raw id

        # Reset Not seen, enable Show hidden, restore hidden legacy unit -> clears legacy_hidden_key from textdb
        page.locator("#unseen-only-btn").click()
        page.locator("#filters-btn").click()
        page.locator("input[data-filter='show_dismissed']").check()
        self.assertEqual(page.locator(".card").count(), 3)
        hidden_card = page.locator(".card[data-id='addr:101 hidden st #1']")
        self.assertTrue(hidden_card.evaluate("el => el.classList.contains('is-hidden-item')"))
        hidden_card.locator("button[data-action='hide']").click()
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        self.assertEqual(self.textdb_posts[-1]["hidden"], [])
        self.assert_clean_runtime()

    def test_15_05_map_edge_popup_survives_search_this_area_and_beacon_zindex(self):
        custom = json.loads(json.dumps(self.fixture_data))
        custom["listings"][0]["urls"][0]["source"] = "Craigslist SF"
        page = self.new_page(viewport={"width": 1520, "height": 940}, listings_payload=custom)
        page.locator("#map-bounds-checkbox").check()

        # Pan map so fix-t1-new-1bd sits inside the map near the top edge, forcing Leaflet autoPan on click
        page.evaluate(
            """() => {
              const entry = markersById.get('fix-t1-new-1bd');
              const ll = entry.marker.getLatLng();
              map.setView([ll.lat, ll.lng], 15, { animate: false });
              const b = map.getBounds();
              const halfLat = (b.getNorth() - b.getSouth()) / 2;
              map.setView([ll.lat - halfLat * 0.82, ll.lng], 15, { animate: false });
            }"""
        )
        self.wait_until(lambda: page.locator(".sf-pin", has_text="$4.5K").count() == 1, timeout=3.0)

        center_before = page.evaluate("() => ({ lat: map.getCenter().lat, lng: map.getCenter().lng })")
        # Click the edge pin -> autoPan pans the map and fires moveend, but popup MUST stay open and visible
        page.locator(".sf-pin", has_text="$4.5K").click()
        popup = page.locator(".leaflet-popup-content")
        popup.wait_for(state="visible", timeout=2000)
        self.wait_until(lambda: page.evaluate("() => map.getCenter().lat") > center_before["lat"], timeout=3.0)
        center_after = page.evaluate("() => ({ lat: map.getCenter().lat, lng: map.getCenter().lng })")
        self.assertGreater(center_after["lat"], center_before["lat"], "Expected Leaflet autoPan to pan north for top-edge pin")
        self.assertTrue(popup.is_visible(), "Edge pin popup must not be destroyed by Search this area autoPan")

        # Verify popup external link uses normalized source label ("Craigslist", not raw "Craigslist SF")
        popup_link_text = popup.locator(".popup-links a").text_content().strip()
        self.assertEqual(popup_link_text, "Craigslist ↗")

        # Clicking "Photos & notes" inside popup opens drawer
        popup.locator("button[data-open-drawer='fix-t1-new-1bd']").click()
        self.assertFalse(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))

        # Bug #7: With drawer open on fix-t1-new-1bd, stale state.activeId gets filtered out -> drawer beacon stays!
        page.evaluate(
            """() => {
              state.filterByMap = false;
              document.getElementById('map-bounds-checkbox').checked = false;
              applyFilters(true);
              highlightListing('fix-t1-new-xss', false);
              state.maxPrice = 4500;
              document.getElementById('price-select').value = '4500';
              applyFilters(false);
            }"""
        )
        self.assertEqual(page.locator("#map .sf-beacon").count(), 1)
        self.assertEqual(page.locator("#map .sf-beacon").text_content().strip(), "$4.5K")

        # Bug #8: Un-highlighting a tier-2 marker restores zIndexOffset to 60 (matching renderMarkers)
        page.locator("#drawer-close").click()
        page.locator("#price-select").select_option("5500")
        z_after = page.evaluate(
            """() => {
              highlightListing('fix-t2-active-2bd', false);
              highlightListing(null, false);
              return markersById.get('fix-t2-active-2bd').marker.options.zIndexOffset;
            }"""
        )
        self.assertEqual(z_after, 60)
        self.assert_clean_runtime()

    def test_15_06_40_photo_dots_zero_clipping_at_1140px_split_and_390px_mobile(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "photos-40",
                    "score": 95,
                    "title": "40-photo test unit",
                    "address": "100 Main St, San Francisco, CA 94114",
                    "neighborhood": "Noe Valley",
                    "neighborhood_tier": "Tier 1",
                    "price": 4500,
                    "beds": 2,
                    "baths": 1,
                    "lat": 37.752,
                    "lng": -122.431,
                    "images": [f"https://img.test/p40-{i}.jpg" for i in range(40)],
                },
                {
                    "id": "photos-25",
                    "score": 90,
                    "title": "25-photo test unit",
                    "address": "200 Main St, San Francisco, CA 94114",
                    "neighborhood": "Noe Valley",
                    "neighborhood_tier": "Tier 1",
                    "price": 4200,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.754,
                    "lng": -122.433,
                    "images": [f"https://img.test/p25-{i}.jpg" for i in range(25)],
                },
            ],
        }
        for vp in ({"width": 1140, "height": 900}, {"width": 390, "height": 844}):
            page = self.new_page(viewport=vp, listings_payload=payload)
            for cid, expected_count in (("photos-40", 40), ("photos-25", 25)):
                card = page.locator(f".card[data-id='{cid}']")
                self.assertEqual(card.locator(".photo-dot").count(), expected_count)
                clipped = card.evaluate(
                    """(el) => {
                      const frame = el.querySelector('.photo-frame').getBoundingClientRect();
                      const dots = Array.from(el.querySelectorAll('.photo-dot'));
                      return dots
                        .map((d, i) => ({ i, r: d.getBoundingClientRect() }))
                        .filter(({ r }) =>
                          r.left < frame.left + 1 ||
                          r.right > frame.right - 1 ||
                          r.top < frame.top + 1 ||
                          r.bottom > frame.bottom - 1
                        )
                        .map(({ i }) => i);
                    }"""
                )
                self.assertEqual(clipped, [], f"Clipped photo dots on {cid} at {vp}: {clipped}")
            has_overflow = page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
            self.assertFalse(has_overflow, f"Horizontal overflow at {vp}")
            self.assert_clean_runtime()

    def test_15_07_narrow_desktop_header_search_input_usable_at_900px_and_1024px(self):
        for width in (900, 1024):
            page = self.new_page(viewport={"width": width, "height": 800})
            search = page.locator("#search-input")
            box = search.bounding_box()
            self.assertIsNotNone(box)
            self.assertGreaterEqual(
                box["width"],
                140,
                f"#search-input collapsed to {box['width']}px at {width}px viewport",
            )
            has_overflow = page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
            self.assertFalse(has_overflow, f"Header overflowed at {width}px viewport")

            search.fill("JACKSON")
            page.wait_for_function("() => document.querySelectorAll('.card').length === 1")
            self.assertEqual(self.card_ids(page), ["fix-t1-new-1bd"])
            self.assert_clean_runtime()

    def test_15_08_lightbox_tried_idx_isolation_drawer_sync_zoom_scroll_and_arrows(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "unit-a",
                    "score": 95,
                    "title": "Unit A",
                    "address": "100 Alpha St, San Francisco, CA 94115",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 4500,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.79,
                    "lng": -122.43,
                    "images": [
                        "https://img.test/a-0.jpg",
                        "https://broken.test/a-1.jpg",
                        "https://img.test/a-2.jpg",
                    ],
                },
                {
                    "id": "unit-b",
                    "score": 90,
                    "title": "Unit B",
                    "address": "200 Beta St, San Francisco, CA 94115",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 4200,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.785,
                    "lng": -122.425,
                    "images": [
                        "https://img.test/b-0.jpg",
                        "https://img.test/b-1.jpg",
                        "https://broken.test/b-2.jpg",
                    ],
                },
            ],
        }
        page = self.new_page(viewport={"width": 1280, "height": 800}, listings_payload=payload)

        # Open Unit A -> Lightbox -> step to broken index 1 -> auto-advances to a-2 AND syncs drawer underneath
        page.locator(".card[data-id='unit-a']").click()
        page.locator("#d-expand").click()
        lb_img = page.locator("#lightbox-img")
        page.locator("#lightbox-next").click()
        self.wait_until(lambda: lb_img.get_attribute("src") == "https://img.test/a-2.jpg", timeout=3.0)
        self.assertEqual(page.locator("#drawer-main-img").get_attribute("src"), "https://img.test/a-2.jpg")
        self.assertEqual(page.locator("#drawer-body .gallery-count").text_content().strip(), "2 / 2")

        # Close lightbox, step to Unit B, open lightbox -> Unit A's _triedIdx (index 1) MUST NOT leak into Unit B!
        page.keyboard.press("Escape")
        page.keyboard.press("j")
        self.assertEqual(page.evaluate("() => state.drawerId"), "unit-b")
        page.locator("#d-expand").click()
        self.assertEqual(lb_img.get_attribute("src"), "https://img.test/b-0.jpg")
        # Step to index 2 (broken) -> wraps to 0 or 1; let's go back from 0 to 2 (broken) -> must skip to b-1 (index 1)!
        page.locator("#lightbox-prev").click()
        self.wait_until(lambda: lb_img.get_attribute("src") in ("https://img.test/b-0.jpg", "https://img.test/b-1.jpg"), timeout=3.0)
        # Verify _triedIdx does NOT contain index 1 from Unit A
        tried_has_1 = page.evaluate("() => Boolean(document.getElementById('lightbox-img')._triedIdx?.has(1))")
        self.assertFalse(tried_has_1, "_triedIdx leaked index 1 from Unit A into Unit B")

        # Zoom image in lightbox -> top/left edges stay inside stage at scroll 0,0 (no negative-flex clipping)
        lb_img.click()
        self.assertTrue(lb_img.evaluate("el => el.classList.contains('is-zoomed')"))
        scroll_metrics = page.evaluate(
            """() => {
              const stage = document.querySelector('.lightbox-stage');
              const img = document.getElementById('lightbox-img');
              stage.scrollLeft = 0;
              stage.scrollTop = 0;
              const sr = stage.getBoundingClientRect();
              const ir = img.getBoundingClientRect();
              return {
                scrollW: stage.scrollWidth,
                clientW: stage.clientWidth,
                imgLeft: ir.left,
                stageLeft: sr.left,
                imgTop: ir.top,
                stageTop: sr.top,
              };
            }"""
        )
        self.assertGreater(scroll_metrics["scrollW"], scroll_metrics["clientW"])
        self.assertGreaterEqual(scroll_metrics["imgLeft"], scroll_metrics["stageLeft"] - 1)
        self.assertGreaterEqual(scroll_metrics["imgTop"], scroll_metrics["stageTop"] - 1)

        # ArrowRight calls e.preventDefault() and steps photo cleanly
        prev_default = page.evaluate(
            """() => {
              let prevented = false;
              const handler = (e) => { if (e.key === 'ArrowRight') prevented = e.defaultPrevented; };
              document.addEventListener('keydown', handler, false);
              const ev = new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true, cancelable: true });
              document.dispatchEvent(ev);
              document.removeEventListener('keydown', handler, false);
              return prevented;
            }"""
        )
        self.assertTrue(prev_default, "ArrowRight must call e.preventDefault() when lightbox/drawer is open")
        self.assertEqual(self.page_errors, [])

    def test_15_09_all_broken_drawer_hides_expand_and_safe_href_blocks_javascript(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "all-broken-js-url",
                    "score": 85,
                    "title": "All Broken Photos & Bad URL",
                    "address": "500 Broken Way, San Francisco, CA 94107",
                    "neighborhood": "SoMa",
                    "neighborhood_tier": "Tier 3",
                    "price": 3800,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.775,
                    "lng": -122.405,
                    "images": ["https://broken.test/fail-1.jpg", "https://broken.test/fail-2.jpg"],
                    "urls": [
                        {"source": "Evil", "url": "javascript:window.__xss_hit=99"},
                        {"source": "Zillow", "url": "https://zillow.test/valid-unit"},
                    ],
                }
            ],
        }
        page = self.new_page(listings_payload=payload)
        card = page.locator(".card[data-id='all-broken-js-url']")

        # Card javascript: URL must be filtered out by dedupListingLinks while safeHref sanitizes it to "#"
        self.assertEqual(page.evaluate("() => safeHref('javascript:window.__xss_hit=99')"), "#")
        self.assertEqual(card.locator(".card-ext-link").get_attribute("href"), "https://zillow.test/valid-unit")
        self.assertEqual(card.locator(".card-ext-chip").count(), 0)
        self.assertNotIn("Evil", card.locator(".card-links").text_content())

        # Open drawer -> when all photos fail, #d-expand must be hidden alongside arrows/count
        # Reset failedPhotos for drawer test so #drawer-main-img actually runs the all-failed fallback path
        page.evaluate("() => state.failedPhotos.clear()")
        card.click()
        self.wait_until(
            lambda: page.locator("#d-expand").evaluate("el => el.classList.contains('hidden')"),
            timeout=3.0,
        )
        self.assertFalse(page.locator("#drawer-body .photo-empty").evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(page.locator("#d-expand").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.locator("#drawer-body .drawer-primary-link").get_attribute("href"), "https://zillow.test/valid-unit")
        self.assertNotIn("Evil", page.locator("#drawer-body .drawer-cta-row").text_content())
        self.assertIsNone(page.evaluate("() => window.__xss_hit"))
        self.assertEqual(self.page_errors, [])

    def test_15_10_copy_saved_links_missing_fields_and_clipboard_rejection(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "minimal-title-only",
                    "score": 88,
                    "title": "Sunny Loft Near Park",
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.772,
                    "lng": -122.435,
                    "images": [],
                },
                {
                    "id": "minimal-bare",
                    "score": 82,
                    "price": 3900,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.776,
                    "lng": -122.431,
                    "images": [],
                },
            ],
        }
        page = self.new_page(grant_clipboard=True, listings_payload=payload)
        page.locator(".card[data-id='minimal-title-only'] button[data-action='save']").click()
        page.locator(".card[data-id='minimal-bare'] button[data-action='save']").click()
        self.wait_until(lambda: len(self.textdb_posts) >= 2, timeout=3.0)

        page.locator("#copy-starred-btn").click()
        self.wait_until(lambda: "Copied 2 saved links" in page.locator("#toast").text_content(), timeout=3.0)
        clip = page.evaluate("() => navigator.clipboard.readText()")
        self.assertNotIn("undefined", clip)
        self.assertIn("Sunny Loft Near Park ($4,100)", clip)
        self.assertIn("SF Listing ($3,900)", clip)

        # Simulate clipboard.writeText rejection -> execCommand('copy') fallback succeeds cleanly
        page.evaluate(
            "() => { Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: () => Promise.reject(new Error('denied')) } }); }"
        )
        page.locator("#copy-starred-btn").click()
        self.wait_until(lambda: "Copied 2 saved links" in page.locator("#toast").text_content(), timeout=3.0)
        self.assertIn("Copied 2 saved links", page.locator("#toast").text_content())

        # Simulate BOTH clipboard.writeText rejection AND execCommand failure -> shows "Clipboard unavailable"
        page.evaluate(
            "() => { document.execCommand = () => false; }"
        )
        page.locator("#copy-starred-btn").click()
        self.wait_until(lambda: "Clipboard unavailable" in page.locator("#toast").text_content(), timeout=3.0)
        self.assertIn("Clipboard unavailable", page.locator("#toast").text_content())
        self.assert_clean_runtime()

    def test_15_11_listings_json_http_500_error_state(self):
        self.listings_status = 500
        page = self.new_page()
        self.assertEqual(page.locator("#result-summary").text_content().strip(), "Could not load listings")
        self.assertIn("HTTP 500", page.locator("#cards-grid .empty-title").text_content())
        self.assertEqual(self.page_errors, [])
        self.assertEqual(self.failed_local_requests, [])

    def test_15_12_not_seen_combined_with_new_only_and_reload_persistence(self):
        page = self.new_page()
        ids = self.card_ids(page)
        # Mark first (NEW) listing viewed via drawer
        page.locator(f".card[data-id='{ids[0]}']").click()
        page.locator("#drawer-close").click()

        # Reload page so viewed state restores from localStorage
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")

        # Combine New only + Not seen -> 6 new total minus 1 viewed = 5 new & not seen
        page.locator("#new-only-btn").click()
        page.locator("#unseen-only-btn").click()
        self.assertEqual(page.locator(".card").count(), 5)
        self.assertNotIn(ids[0], self.card_ids(page))
        self.assertIn("5 new & not seen (10 total)", page.locator("#result-summary").text_content())
        self.assert_clean_runtime()

    def test_15_13_null_tier_renders_tier2_pin_and_matches_top_and_nearby_filter(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "tier-1-item",
                    "score": 94,
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "address": "2240 Jackson St #4, San Francisco, CA 94115",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "lat": 37.7925,
                    "lng": -122.4355,
                    "images": [],
                },
                {
                    "id": "tier-null-item",
                    "score": 90,
                    "price": 4200,
                    "beds": 1,
                    "baths": 1,
                    "address": "441 Hoffman Ave, San Francisco, CA 94114",
                    "neighborhood": "Noe Valley",
                    "neighborhood_tier": None,
                    "lat": 37.7535,
                    "lng": -122.4395,
                    "images": [],
                },
                {
                    "id": "tier-3-item",
                    "score": 82,
                    "price": 3800,
                    "beds": 1,
                    "baths": 1,
                    "address": "1420 9th Ave, San Francisco, CA 94122",
                    "neighborhood": "Inner Sunset",
                    "neighborhood_tier": "Tier 3",
                    "lat": 37.7615,
                    "lng": -122.4665,
                    "images": [],
                },
            ],
        }
        page = self.new_page(listings_payload=payload)

        null_pin = page.locator(".sf-pin", has_text="$4.2K")
        self.assertEqual(null_pin.count(), 1)
        self.assertTrue(null_pin.evaluate("el => el.classList.contains('tier-2')"))

        page.locator("#filters-btn").click()
        page.locator("#tier-select").select_option("Tier 2")
        self.assertEqual(self.card_ids(page), ["tier-1-item", "tier-null-item"])
        self.assertEqual(page.locator(".sf-pin.tier-2", has_text="$4.2K").count(), 1)
        self.assertEqual(page.locator(".sf-pin", has_text="$3.8K").count(), 0)

        page.locator("#tier-select").select_option("Tier 1")
        self.assertEqual(self.card_ids(page), ["tier-1-item"])
        self.assertEqual(page.locator(".sf-pin", has_text="$4.2K").count(), 0)

        page.locator("#tier-select").select_option("all")
        self.assertEqual(set(self.card_ids(page)), {"tier-1-item", "tier-null-item", "tier-3-item"})
        self.assert_clean_runtime()

    def test_15_14_drawer_watchouts_empty_array_and_null_guard(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "watchout-empty-arr",
                    "score": 92,
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "address": "100 Steiner St, San Francisco, CA 94117",
                    "neighborhood": "Lower Haight",
                    "neighborhood_tier": "Tier 2",
                    "why_ranked_here": "Bright corner unit",
                    "watchouts": [],
                    "lat": 37.771,
                    "lng": -122.432,
                    "images": [],
                },
                {
                    "id": "watchout-null",
                    "score": 89,
                    "price": 4200,
                    "beds": 1,
                    "baths": 1,
                    "address": "200 Page St, San Francisco, CA 94102",
                    "neighborhood": "Lower Haight",
                    "neighborhood_tier": "Tier 2",
                    "why_ranked_here": "Quiet rear unit",
                    "watchouts": None,
                    "lat": 37.773,
                    "lng": -122.426,
                    "images": [],
                },
                {
                    "id": "watchout-nonempty-arr",
                    "score": 86,
                    "price": 4300,
                    "beds": 1,
                    "baths": 1,
                    "address": "300 Fell St, San Francisco, CA 94102",
                    "neighborhood": "Hayes Valley",
                    "neighborhood_tier": "Tier 1",
                    "why_ranked_here": "Near Alamo Square",
                    "watchouts": ["Top floor walk-up", "Street parking"],
                    "lat": 37.776,
                    "lng": -122.424,
                    "images": [],
                },
            ],
        }
        page = self.new_page(listings_payload=payload)

        page.locator(".card[data-id='watchout-empty-arr']").click()
        self.assertFalse(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.locator("#drawer-body .drawer-section h2", has_text="Watchout").count(), 0)
        self.assertEqual(page.locator("#drawer-body .drawer-section h2", has_text="Summary").count(), 1)
        page.locator("#drawer-close").click()

        page.locator(".card[data-id='watchout-null']").click()
        self.assertFalse(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.locator("#drawer-body .drawer-section h2", has_text="Watchout").count(), 0)
        page.locator("#drawer-close").click()

        page.locator(".card[data-id='watchout-nonempty-arr']").click()
        watchout_heading = page.locator("#drawer-body .drawer-section h2", has_text="Watchout")
        self.assertEqual(watchout_heading.count(), 1)
        watchout_text = page.locator("#drawer-body .drawer-section", has=page.locator("h2", has_text="Watchout")).locator("p").text_content()
        self.assertIn("Top floor walk-up", watchout_text)
        self.assertIn("Street parking", watchout_text)
        self.assert_clean_runtime()

    def test_15_15_new_only_saved_toggle_transitions_cleanly(self):
        page = self.new_page()
        page.locator(".card[data-id='fix-t2-drop-2bd'] button[data-action='save']").click()
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)

        new_btn = page.locator("#new-only-btn")
        saved_btn = page.locator("#starred-btn")

        # New only -> Saved -> New only must enter New only (6 new cards), NOT All (10)
        new_btn.click()
        self.assertEqual(new_btn.get_attribute("aria-pressed"), "true")
        self.assertEqual(page.locator(".card").count(), 6)

        saved_btn.click()
        self.assertEqual(saved_btn.get_attribute("aria-pressed"), "true")
        self.assertEqual(new_btn.get_attribute("aria-pressed"), "false")
        self.assertEqual(self.card_ids(page), ["fix-t2-drop-2bd"])

        new_btn.click()
        self.assertEqual(saved_btn.get_attribute("aria-pressed"), "false")
        self.assertEqual(new_btn.get_attribute("aria-pressed"), "true")
        self.assertEqual(page.locator(".card").count(), 6)

        # New only -> Saved -> unclick Saved must land on All (10), NOT silently re-enable New only
        saved_btn.click()
        self.assertEqual(saved_btn.get_attribute("aria-pressed"), "true")
        self.assertEqual(new_btn.get_attribute("aria-pressed"), "false")
        self.assertEqual(self.card_ids(page), ["fix-t2-drop-2bd"])

        saved_btn.click()
        self.assertEqual(saved_btn.get_attribute("aria-pressed"), "false")
        self.assertEqual(new_btn.get_attribute("aria-pressed"), "false")
        self.assertEqual(page.locator(".card").count(), 10)
        self.assert_clean_runtime()

    def test_15_16_not_seen_saved_toggle_transitions_cleanly(self):
        page = self.new_page()
        # Save one listing (marks it saved + viewed) and open another (marks viewed) -> 8 unseen
        page.locator(".card[data-id='fix-t2-drop-2bd'] button[data-action='save']").click()
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        page.locator("#drawer-close").click()

        unseen_btn = page.locator("#unseen-only-btn")
        saved_btn = page.locator("#starred-btn")

        # Not seen -> Saved -> Not seen must enter Not seen (8 cards), NOT All (10)
        unseen_btn.click()
        self.assertEqual(unseen_btn.get_attribute("aria-pressed"), "true")
        self.assertEqual(page.locator(".card").count(), 8)

        saved_btn.click()
        self.assertEqual(saved_btn.get_attribute("aria-pressed"), "true")
        self.assertEqual(unseen_btn.get_attribute("aria-pressed"), "false")
        self.assertEqual(self.card_ids(page), ["fix-t2-drop-2bd"])

        unseen_btn.click()
        self.assertEqual(saved_btn.get_attribute("aria-pressed"), "false")
        self.assertEqual(unseen_btn.get_attribute("aria-pressed"), "true")
        self.assertEqual(page.locator(".card").count(), 8)

        # Not seen -> Saved -> unclick Saved must land on All (10), NOT silently re-enable Not seen
        saved_btn.click()
        self.assertEqual(saved_btn.get_attribute("aria-pressed"), "true")
        self.assertEqual(unseen_btn.get_attribute("aria-pressed"), "false")
        self.assertEqual(self.card_ids(page), ["fix-t2-drop-2bd"])

        saved_btn.click()
        self.assertEqual(saved_btn.get_attribute("aria-pressed"), "false")
        self.assertEqual(unseen_btn.get_attribute("aria-pressed"), "false")
        self.assertEqual(page.locator(".card").count(), 10)
        self.assert_clean_runtime()

    def test_15_17_broken_gallery_thumb_updates_counter_and_hides_arrows(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "thumb-fail-unit",
                    "score": 91,
                    "title": "One Working Photo Plus Broken Thumb",
                    "address": "100 Gough St, San Francisco, CA 94102",
                    "neighborhood": "Hayes Valley",
                    "neighborhood_tier": "Tier 2",
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.775,
                    "lng": -122.422,
                    "images": [
                        "https://img.test/working-1.jpg",
                        "https://broken.test/thumb-404.jpg",
                    ],
                }
            ],
        }
        page = self.new_page(listings_payload=payload)
        page.locator(".card[data-id='thumb-fail-unit']").click()

        count_el = page.locator("#drawer-body .gallery-count")
        broken_thumb = page.locator("#drawer-body .gallery-thumb[data-thumb='1']")
        self.wait_until(lambda: count_el.text_content().strip() == "1 / 1", timeout=3.0)
        self.assertEqual(count_el.text_content().strip(), "1 / 1")
        self.assertTrue(broken_thumb.evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(page.locator("#d-prev").evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(page.locator("#d-next").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(self.page_errors, [])
        self.assertEqual(self.failed_local_requests, [])

    def test_15_18_tablet_filters_popover_inside_viewport_at_920px_and_1024px(self):
        for width in (920, 1024):
            page = self.new_page(viewport={"width": width, "height": 800})
            page.locator("#filters-btn").click()
            popover = page.locator("#filters-popover")
            self.assertFalse(popover.evaluate("el => el.classList.contains('hidden')"))
            rect = popover.evaluate(
                """(el) => {
                  const r = el.getBoundingClientRect();
                  return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width };
                }"""
            )
            self.assertGreaterEqual(rect["left"], 8, f"Popover clipped on left at {width}px: {rect}")
            self.assertLessEqual(rect["right"], width - 8, f"Popover clipped on right at {width}px: {rect}")
            self.assert_clean_runtime()

    def test_15_19_matches_beds_whitespace_strict_price_excludes_unlisted_and_empty_state_excludes_hidden(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "beds-space-dash",
                    "status": "ACTIVE",
                    "is_new_today": False,
                    "score": 94,
                    "title": "Flexible 1 - 2 BR",
                    "address": "101 Pine St, San Francisco, CA 94111",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 4200,
                    "beds": "1 - 2",
                    "baths": 1,
                    "lat": 37.791,
                    "lng": -122.435,
                    "images": [],
                },
                {
                    "id": "beds-comma-zero-price",
                    "status": "ACTIVE",
                    "is_new_today": False,
                    "score": 90,
                    "title": "Flexible 1, 2 BR Unlisted Zero",
                    "address": "202 Pine St, San Francisco, CA 94111",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 0,
                    "beds": "1, 2",
                    "baths": 1,
                    "lat": 37.788,
                    "lng": -122.432,
                    "images": [],
                },
                {
                    "id": "unlisted-null-price",
                    "status": "ACTIVE",
                    "is_new_today": False,
                    "score": 86,
                    "title": "Unlisted Null Price 1BR",
                    "address": "303 Pine St, San Francisco, CA 94111",
                    "neighborhood": "Noe Valley",
                    "neighborhood_tier": "Tier 2",
                    "price": None,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.752,
                    "lng": -122.431,
                    "images": [],
                },
                {
                    "id": "new-2bd-item",
                    "status": "NEW",
                    "is_new_today": True,
                    "score": 82,
                    "title": "New 2BR Unit",
                    "address": "404 Pine St, San Francisco, CA 94111",
                    "neighborhood": "Hayes Valley",
                    "neighborhood_tier": "Tier 2",
                    "price": 4800,
                    "beds": 2,
                    "baths": 1,
                    "lat": 37.776,
                    "lng": -122.423,
                    "images": [],
                },
            ],
        }
        page = self.new_page(listings_payload=payload)
        self.assertEqual(page.locator(".card").count(), 4)

        # 1 bd filter matches "1 - 2", "1, 2", and 1
        page.locator("#beds-filter button[data-beds='1']").click()
        self.assertEqual(set(self.card_ids(page)), {"beds-space-dash", "beds-comma-zero-price", "unlisted-null-price"})

        # 2 bd filter matches "1 - 2", "1, 2", and 2
        page.locator("#beds-filter button[data-beds='2']").click()
        self.assertEqual(set(self.card_ids(page)), {"beds-space-dash", "beds-comma-zero-price", "new-2bd-item"})

        # Reset beds to Any -> lowering price cap below 5500 excludes price: 0 and price: null
        page.locator("#beds-filter button[data-beds='all']").click()
        page.locator("#price-select").select_option("5000")
        self.assertEqual(set(self.card_ids(page)), {"beds-space-dash", "new-2bd-item"})

        # Reset price to 5500, hide the only NEW listing, then toggle New only -> empty-state counts 3 visible (not 4)
        page.locator("#price-select").select_option("5500")
        page.locator(".card[data-id='new-2bd-item'] button[data-action='hide']").click()
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        page.locator("#new-only-btn").click()
        self.assertFalse(page.locator("#empty-state").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.locator("#empty-reset-btn").text_content().strip(), "Show all 3 apartments")
        self.assert_clean_runtime()

    def test_15_20_open_drawer_blurs_search_input_so_drawer_shortcuts_work(self):
        page = self.new_page()
        search_input = page.locator("#search-input")
        search_input.focus()
        search_input.fill("Jackson")
        page.wait_for_function("() => document.querySelectorAll('.card').length === 1")
        self.assertEqual(self.card_ids(page), ["fix-t1-new-1bd"])
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "search-input")

        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        drawer = page.locator("#detail-drawer")
        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))
        active_id = page.evaluate("() => document.activeElement?.id")
        self.assertNotEqual(active_id, "search-input")
        self.assertEqual(active_id, "drawer-close")

        count_el = page.locator("#drawer-body .gallery-count")
        self.assertEqual(count_el.text_content().strip(), "1 / 3")

        page.keyboard.press("ArrowRight")
        self.assertEqual(count_el.text_content().strip(), "2 / 3")

        # Opening lightbox also moves focus off background inputs onto #lightbox-close
        page.locator("#d-expand").click()
        self.assertFalse(page.locator("#lightbox").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "lightbox-close")
        page.keyboard.press("ArrowRight")
        self.assertEqual(page.locator("#lightbox-count").text_content().strip(), "3 / 3")
        page.keyboard.press("Escape")
        self.assertTrue(page.locator("#lightbox").evaluate("el => el.classList.contains('hidden')"))

        page.keyboard.press("s")
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        self.assertEqual(page.locator("#drawer-star").text_content().strip(), "Saved")
        self.assertEqual(search_input.input_value(), "Jackson")

        page.keyboard.press("Escape")
        self.assertTrue(drawer.evaluate("el => el.classList.contains('hidden')"))
        self.assert_clean_runtime()

    def test_15_21_copy_saved_links_excludes_hidden_and_uses_valid_safe_urls(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "saved-valid-fallback",
                    "score": 95,
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "address": "100 Pine St, San Francisco, CA 94111",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "lat": 37.791,
                    "lng": -122.435,
                    "urls": [
                        {"source": "Empty", "url": ""},
                        {"source": "Evil", "url": "javascript:alert(1)"},
                        {"source": "Zillow", "url": "https://example.test/valid-zillow"},
                    ],
                    "images": [],
                },
                {
                    "id": "saved-unsafe-only",
                    "score": 88,
                    "price": 3950,
                    "beds": 1,
                    "baths": 1,
                    "address": "200 Pine St, San Francisco, CA 94111",
                    "neighborhood": "Noe Valley",
                    "neighborhood_tier": "Tier 2",
                    "lat": 37.752,
                    "lng": -122.431,
                    "urls": [{"source": "EvilOnly", "url": "javascript:alert(2)"}],
                    "images": [],
                },
                {
                    "id": "saved-and-hidden",
                    "score": 99,
                    "price": 4300,
                    "beds": 2,
                    "baths": 1,
                    "address": "300 Pine St, San Francisco, CA 94111",
                    "neighborhood": "Hayes Valley",
                    "neighborhood_tier": "Tier 1",
                    "lat": 37.776,
                    "lng": -122.423,
                    "urls": [{"source": "Craigslist", "url": "https://example.test/hidden-cl"}],
                    "images": [],
                },
            ],
        }
        page = self.new_page(
            initial_textdb={
                "saved": ["saved-and-hidden"],
                "hidden": ["saved-and-hidden"],
                "updated_at": 1000,
            },
            listings_payload=payload,
        )
        page.locator(".card[data-id='saved-valid-fallback'] button[data-action='save']").click()
        page.locator(".card[data-id='saved-unsafe-only'] button[data-action='save']").click()
        self.wait_until(lambda: len(self.textdb_posts) >= 2, timeout=3.0)

        page.evaluate(
            """() => {
              window.__copiedTexts = [];
              Object.defineProperty(navigator, 'clipboard', {
                configurable: true,
                value: {
                  writeText: (txt) => {
                    window.__copiedTexts.push(txt);
                    return Promise.resolve();
                  },
                },
              });
            }"""
        )

        page.locator("#copy-starred-btn").click()
        self.wait_until(lambda: "Copied 2 saved links" in page.locator("#toast").text_content(), timeout=3.0)

        copied = page.evaluate("() => window.__copiedTexts")
        self.assertEqual(len(copied), 1)
        clip = copied[0]
        self.assertIn("100 Pine St ($4,100, Pacific Heights) - https://example.test/valid-zillow", clip)
        self.assertIn("200 Pine St ($3,950, Noe Valley)", clip)
        self.assertNotIn("300 Pine St", clip)
        self.assertNotIn("https://example.test/hidden-cl", clip)
        self.assertNotIn("undefined", clip)
        self.assertNotIn("javascript:", clip)
        self.assertNotIn("#", clip)
        self.assert_clean_runtime()

    def test_15_22_unseen_filter_result_summary_stays_synced_on_drawer_open(self):
        page = self.new_page()
        page.locator("#unseen-only-btn").click()
        ids = self.card_ids(page)
        self.assertEqual(len(ids), 10)
        self.assertEqual(page.locator("#unseen-only-count").text_content(), "(10)")
        self.assertTrue(page.locator("#result-summary").text_content().startswith("10 not seen (10 total)"))

        # Opening a card in drawer marks it viewed: both #unseen-only-count and #result-summary decrement to 9
        # while keeping cards in DOM so J/K drawer navigation continues smoothly
        page.locator(f".card[data-id='{ids[0]}']").click()
        self.assertFalse(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "1 / 10")
        self.assertEqual(page.locator(".card").count(), 10)
        self.assertEqual(page.locator("#unseen-only-count").text_content(), "(9)")
        self.assertTrue(page.locator("#result-summary").text_content().startswith("9 not seen (10 total)"))

        # J advances to next listing and ticks both counters down to 8
        page.keyboard.press("j")
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "2 / 10")
        self.assertEqual(page.evaluate("() => state.drawerId"), ids[1])
        self.assertEqual(page.locator("#unseen-only-count").text_content(), "(8)")
        self.assertTrue(page.locator("#result-summary").text_content().startswith("8 not seen (10 total)"))

        # K returns to first listing cleanly without losing position
        page.keyboard.press("k")
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "1 / 10")
        self.assertEqual(page.evaluate("() => state.drawerId"), ids[0])
        self.assertEqual(page.locator("#unseen-only-count").text_content(), "(8)")
        self.assertTrue(page.locator("#result-summary").text_content().startswith("8 not seen (10 total)"))

        page.locator("#drawer-close").click()
        self.assert_clean_runtime()

    def test_15_23_unseen_filter_zero_remaining_shows_reset_all_apartments_button(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "unseen-a",
                    "status": "ACTIVE",
                    "is_new_today": False,
                    "score": 92,
                    "title": "Unit A",
                    "address": "101 Pine St, San Francisco, CA 94111",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.791,
                    "lng": -122.435,
                    "images": [],
                },
                {
                    "id": "unseen-b",
                    "status": "ACTIVE",
                    "is_new_today": False,
                    "score": 88,
                    "title": "Unit B",
                    "address": "202 Pine St, San Francisco, CA 94111",
                    "neighborhood": "Noe Valley",
                    "neighborhood_tier": "Tier 2",
                    "price": 3950,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.752,
                    "lng": -122.431,
                    "images": [],
                },
                {
                    "id": "hidden-c",
                    "status": "ACTIVE",
                    "is_new_today": False,
                    "score": 85,
                    "title": "Hidden Unit C",
                    "address": "303 Pine St, San Francisco, CA 94111",
                    "neighborhood": "Hayes Valley",
                    "neighborhood_tier": "Tier 2",
                    "price": 4050,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.776,
                    "lng": -122.423,
                    "images": [],
                },
            ],
        }
        page = self.new_page(
            initial_textdb={"saved": [], "hidden": ["hidden-c"], "updated_at": 1000},
            listings_payload=payload,
        )
        self.assertEqual(set(self.card_ids(page)), {"unseen-a", "unseen-b"})

        # Mark both visible apartments as seen (one viewed via drawer, one saved)
        page.locator(".card[data-id='unseen-a']").click()
        page.locator("#drawer-close").click()
        page.locator(".card[data-id='unseen-b'] button[data-action='save']").click()
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)

        # Toggle Not seen ON -> 0 remaining unseen -> actionable empty-state & button counting 2 visible
        page.locator("#unseen-only-btn").click()
        self.assertEqual(page.locator("#unseen-only-btn").get_attribute("aria-pressed"), "true")
        self.assertEqual(page.locator(".card").count(), 0)
        self.assertFalse(page.locator("#empty-state").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(
            page.locator("#empty-state .empty-title").text_content().strip(),
            "You've seen all matching apartments.",
        )
        self.assertEqual(page.locator("#empty-reset-btn").text_content().strip(), "Show all 2 apartments")

        # Clicking the reset button clears Not seen and shows all 2 visible apartments
        page.locator("#empty-reset-btn").click()
        self.assertEqual(page.locator("#unseen-only-btn").get_attribute("aria-pressed"), "false")
        self.assertTrue(page.locator("#empty-state").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(set(self.card_ids(page)), {"unseen-a", "unseen-b"})
        self.assert_clean_runtime()

    def test_15_24_corrupt_non_array_localstorage_does_not_brick_boot(self):
        page = self.new_page()
        page.evaluate(
            """() => {
              localStorage.setItem('sf_housing_starred_v1', '{}');
              localStorage.setItem('sf_housing_dismissed_v1', '123');
              localStorage.setItem('sf_housing_viewed_v1', 'null');
              localStorage.setItem('sf_housing_pending_ops_v1', '{"bad":true}');
            }"""
        )
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        self.assertEqual(page.locator(".card").count(), 10)
        self.assert_clean_runtime()

    def test_15_25_empty_200_textdb_poll_never_wipes_saved_state(self):
        page = self.new_page(
            initial_textdb={
                "saved": ["fix-t1-new-1bd"],
                "hidden": ["fix-t2-drop-2bd"],
                "updated_at": 1000,
            }
        )
        self.assertEqual(page.locator("#starred-count").text_content().strip(), "(1)")
        self.assertEqual(
            json.loads(page.evaluate("() => localStorage.getItem('sf_housing_starred_v1')")),
            ["fix-t1-new-1bd"],
        )

        # 1. Transient empty 200 OK ("") on background focus & visibility poll must NEVER wipe local state
        self.textdb_raw_get_body = ""
        gets_before = len(self.textdb_gets)
        page.evaluate("() => window.dispatchEvent(new Event('focus'))")
        self.wait_until(lambda: len(self.textdb_gets) > gets_before, timeout=3.0)
        self.flush_sync_queues(page)
        self.assertEqual(page.locator("#starred-count").text_content().strip(), "(1)")
        self.assertEqual(
            json.loads(page.evaluate("() => localStorage.getItem('sf_housing_starred_v1')")),
            ["fix-t1-new-1bd"],
        )
        self.assertEqual(
            json.loads(page.evaluate("() => localStorage.getItem('sf_housing_dismissed_v1')")),
            ["fix-t2-drop-2bd"],
        )

        # 2. Uninitialized JSON ({saved:[], hidden:[], updated_at:0}) on poll also must NOT wipe local state
        self.textdb_raw_get_body = json.dumps({"saved": [], "hidden": [], "updated_at": 0})
        gets_before = len(self.textdb_gets)
        page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
        self.wait_until(lambda: len(self.textdb_gets) > gets_before, timeout=3.0)
        self.flush_sync_queues(page)
        self.assertEqual(page.locator("#starred-count").text_content().strip(), "(1)")
        self.assertEqual(
            json.loads(page.evaluate("() => localStorage.getItem('sf_housing_starred_v1')")),
            ["fix-t1-new-1bd"],
        )

        # 3. Intentional remote clear with newer updated_at > localUpdatedAt DOES apply cleanly
        self.textdb_raw_get_body = json.dumps({"saved": [], "hidden": [], "updated_at": 2000})
        gets_before = len(self.textdb_gets)
        page.evaluate("() => window.dispatchEvent(new Event('focus'))")
        self.wait_until(lambda: len(self.textdb_gets) > gets_before, timeout=3.0)
        self.wait_until(
            lambda: page.locator("#starred-count").evaluate("el => el.classList.contains('hidden')"),
            timeout=3.0,
        )
        self.assertEqual(
            json.loads(page.evaluate("() => localStorage.getItem('sf_housing_starred_v1')")),
            [],
        )
        self.assert_clean_runtime()

    def test_15_26_clicking_map_closes_open_filters_popover(self):
        page = self.new_page(viewport={"width": 1520, "height": 940})
        filters_btn = page.locator("#filters-btn")
        popover = page.locator("#filters-popover")

        filters_btn.click()
        self.assertFalse(popover.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(filters_btn.get_attribute("aria-expanded"), "true")

        box = page.locator("#map").bounding_box()
        self.assertIsNotNone(box)
        # Click #map well below #filters-popover (which overlays the upper-center of #map)
        click_x = box["x"] + box["width"] * 0.5
        click_y = box["y"] + box["height"] * 0.75
        page.mouse.click(click_x, click_y)

        self.assertTrue(popover.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(filters_btn.get_attribute("aria-expanded"), "false")
        self.assert_clean_runtime()

    def test_15_27_mutate_after_failed_boot_pull_and_empty_200_never_clobbers_remote(self):
        # 1. Hydrate from remote with partner's saved item -> persists localUpdatedAt to localStorage
        page = self.new_page(
            initial_textdb={
                "saved": ["fix-t2-drop-2bd"],
                "hidden": [],
                "updated_at": 5000,
            }
        )
        self.assertEqual(
            json.loads(page.evaluate("() => localStorage.getItem('sf_housing_shared_updated_at_v1')")),
            5000,
        )

        # 2. Reload while boot pull fails (HTTP 500) -> localUpdatedAt survives reload
        self.textdb_status = 500
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        self.assertEqual(page.evaluate("() => localUpdatedAt"), 5000)

        # 3. textdb.dev now returns transient empty 200 OK "{}" -> clicking Save must queue offline, NOT clobber remote
        self.textdb_status = 200
        self.textdb_raw_get_body = "{}"
        page.locator(".card[data-id='fix-t1-new-1bd'] button[data-action='save']").click()
        self.wait_until(lambda: page.evaluate("() => sharedPendingOpsCount === 0"), timeout=3.0)
        self.assertEqual(len(self.textdb_posts), 0)
        self.assertEqual(self.textdb_state["saved"], ["fix-t2-drop-2bd"])
        pending_ls = json.loads(page.evaluate("() => localStorage.getItem('sf_housing_pending_ops_v1')"))
        self.assertTrue(any(op.get("id") == "fix-t1-new-1bd" for op in pending_ls))

        # 4. Also verify legacy pre-existing localStorage (no shared_updated_at) + failed boot + empty 200 "" never clobbers
        page.evaluate(
            """() => {
              localStorage.removeItem('sf_housing_shared_updated_at_v1');
              localStorage.setItem('sf_housing_starred_v1', JSON.stringify(['fix-t2-drop-2bd']));
              localStorage.setItem('sf_housing_pending_ops_v1', JSON.stringify([]));
            }"""
        )
        self.textdb_status = 500
        self.textdb_raw_get_body = None
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        self.assertEqual(page.evaluate("() => localUpdatedAt"), 0)

        self.textdb_status = 200
        self.textdb_raw_get_body = ""
        page.locator(".card[data-id='fix-t1-new-1bd'] button[data-action='save']").click()
        self.wait_until(lambda: page.evaluate("() => sharedPendingOpsCount === 0"), timeout=3.0)
        self.assertEqual(len(self.textdb_posts), 0)
        self.assertEqual(self.textdb_state["saved"], ["fix-t2-drop-2bd"])

        # 5. Once remote recovers with real JSON, focus sync merges cleanly without losing partner save
        self.textdb_raw_get_body = None
        posts_before = len(self.textdb_posts)
        page.evaluate("() => window.dispatchEvent(new Event('focus'))")
        self.wait_until(lambda: len(self.textdb_posts) > posts_before, timeout=3.0)
        self.assertEqual(set(self.textdb_state["saved"]), {"fix-t2-drop-2bd", "fix-t1-new-1bd"})
        self.assertEqual(json.loads(page.evaluate("() => localStorage.getItem('sf_housing_pending_ops_v1')")), [])
        self.assertEqual(self.page_errors, [])
        self.assertEqual(self.failed_local_requests, [])

    def test_15_28_pull_flushes_pending_ops_on_genuinely_new_empty_bucket_without_wiping_hydrated_saves(self):
        # Part A: Corrupt HTML 200 OK must fail closed even with localUpdatedAt === 0 and pendingSyncOps
        self.textdb_raw_get_body = "<html>502 Bad Gateway</html>"
        page = self.new_page()
        page.evaluate(
            """() => {
              localStorage.setItem('sf_housing_starred_v1', JSON.stringify(['fix-t1-new-1bd']));
              localStorage.setItem('sf_housing_pending_ops_v1', JSON.stringify([
                { field: 'saved', id: 'fix-t1-new-1bd', keys: ['fix-t1-new-1bd'], add: true, ts: 100 }
              ]));
              localStorage.removeItem('sf_housing_shared_updated_at_v1');
            }"""
        )
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        self.wait_until(lambda: len(self.textdb_gets) >= 2, timeout=3.0)
        self.flush_sync_queues(page)
        self.assertEqual(len(self.textdb_posts), 0)
        self.assertEqual(
            json.loads(page.evaluate("() => localStorage.getItem('sf_housing_starred_v1')")),
            ["fix-t1-new-1bd"],
        )

        # Part B: Genuinely new/empty bucket ("{}") with localUpdatedAt === 0 flushes pendingSyncOps cleanly
        self.textdb_raw_get_body = "{}"
        posts_before = len(self.textdb_posts)
        page.evaluate("() => window.dispatchEvent(new Event('focus'))")
        self.wait_until(lambda: len(self.textdb_posts) > posts_before, timeout=3.0)
        self.assertEqual(self.textdb_posts[-1]["saved"], ["fix-t1-new-1bd"])
        self.assertEqual(json.loads(page.evaluate("() => localStorage.getItem('sf_housing_pending_ops_v1')")), [])
        self.assertGreater(
            json.loads(page.evaluate("() => localStorage.getItem('sf_housing_shared_updated_at_v1')")),
            0,
        )
        self.assert_clean_runtime()

        # Part C: Hydrated saves (localUpdatedAt > 0) + pending op must NEVER be wiped by transient "" or "{}"
        self.textdb_raw_get_body = None
        page2 = self.new_page(
            initial_textdb={
                "saved": ["fix-t1-new-1bd"],
                "hidden": [],
                "updated_at": 1000,
            }
        )
        self.textdb_status = 500
        page2.locator(".card[data-id='fix-t2-drop-2bd'] button[data-action='save']").click()
        self.wait_until(lambda: page2.evaluate("() => sharedPendingOpsCount === 0"), timeout=3.0)
        self.assertEqual(page2.locator("#starred-count").text_content().strip(), "(2)")

        self.textdb_status = 200
        self.textdb_raw_get_body = ""
        posts_before2 = len(self.textdb_posts)
        page2.reload(wait_until="domcontentloaded")
        page2.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        gets_before2 = len(self.textdb_gets)
        page2.evaluate("() => window.dispatchEvent(new Event('focus'))")
        self.wait_until(lambda: len(self.textdb_gets) > gets_before2, timeout=3.0)
        self.flush_sync_queues(page2)

        self.assertEqual(len(self.textdb_posts), posts_before2)
        self.assertEqual(page2.locator("#starred-count").text_content().strip(), "(2)")
        self.assertEqual(
            set(json.loads(page2.evaluate("() => localStorage.getItem('sf_housing_starred_v1')"))),
            {"fix-t1-new-1bd", "fix-t2-drop-2bd"},
        )
        self.assertEqual(self.page_errors, [])
        self.assertEqual(self.failed_local_requests, [])

    def test_15_29_drawer_keyboard_h_restore_in_show_hidden_stays_on_card(self):
        page = self.new_page(
            initial_textdb={
                "saved": [],
                "hidden": ["fix-t1-new-1bd"],
                "updated_at": 1000,
            }
        )
        self.assertNotIn("fix-t1-new-1bd", self.card_ids(page))

        page.locator("#filters-btn").click()
        page.locator("input[data-filter='show_dismissed']").check()
        self.assertIn("fix-t1-new-1bd", self.card_ids(page))
        hidden_card = page.locator(".card[data-id='fix-t1-new-1bd']")
        self.assertTrue(hidden_card.evaluate("el => el.classList.contains('is-hidden-item')"))

        # Open drawer on hidden card -> header button shows "Restore"
        hidden_card.click()
        self.assertFalse(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => state.drawerId"), "fix-t1-new-1bd")
        self.assertEqual(page.locator("#drawer-hide").text_content().strip(), "Restore")

        # Press 'h' to restore -> card stays in filtered list and drawer stays on the restored card
        page.keyboard.press("h")
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        self.assertEqual(self.textdb_state["hidden"], [])
        self.assertFalse(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => state.drawerId"), "fix-t1-new-1bd")
        self.assertEqual(page.locator("#drawer-hide").text_content().strip(), "Hide")
        self.assertIn("fix-t1-new-1bd", self.card_ids(page))
        self.assertFalse(hidden_card.evaluate("el => el.classList.contains('is-hidden-item')"))
        self.assert_clean_runtime()

    def test_15_30_pull_empty_bucket_with_pending_ops_preserves_preexisting_local_saves(self):
        self.textdb_raw_get_body = "{}"
        page = self.new_page()
        page.evaluate(
            """() => {
              localStorage.setItem('sf_housing_starred_v1', JSON.stringify(['fix-t1-new-1bd', 'fix-t2-drop-2bd']));
              localStorage.setItem('sf_housing_dismissed_v1', JSON.stringify(['fix-t3-new-1bd-cheap']));
              localStorage.setItem('sf_housing_pending_ops_v1', JSON.stringify([
                { field: 'saved', id: 'fix-t2-drop-2bd', keys: ['fix-t2-drop-2bd'], add: true, ts: 100 }
              ]));
              localStorage.removeItem('sf_housing_shared_updated_at_v1');
            }"""
        )
        posts_before = len(self.textdb_posts)
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        self.wait_until(lambda: len(self.textdb_posts) > posts_before, timeout=3.0)

        self.assertEqual(
            set(self.textdb_posts[-1]["saved"]),
            {"fix-t1-new-1bd", "fix-t2-drop-2bd"},
        )
        self.assertEqual(self.textdb_posts[-1]["hidden"], ["fix-t3-new-1bd-cheap"])
        self.assertEqual(
            set(json.loads(page.evaluate("() => localStorage.getItem('sf_housing_starred_v1')"))),
            {"fix-t1-new-1bd", "fix-t2-drop-2bd"},
        )
        self.assertEqual(
            json.loads(page.evaluate("() => localStorage.getItem('sf_housing_dismissed_v1')")),
            ["fix-t3-new-1bd-cheap"],
        )
        self.assert_clean_runtime()

    def test_15_31_resize_observer_and_centered_focus_marker_preserve_map_filter_and_pan(self):
        page = self.new_page(viewport={"width": 1520, "height": 940})
        page.locator("#map-bounds-checkbox").check()

        # Center map tightly on fix-t1-new-1bd so only a subset of listings is in bounds
        page.evaluate(
            """() => {
              const ll = markersById.get('fix-t1-new-1bd').marker.getLatLng();
              map.setView([ll.lat, ll.lng], 15, { animate: false });
            }"""
        )
        self.wait_until(lambda: page.locator(".card").count() < 10, timeout=3.0)
        count_in_bounds = page.locator(".card").count()

        # Trigger ResizeObserver by shrinking/expanding viewport while Search this area is checked
        page.set_viewport_size({"width": 1240, "height": 820})
        self.wait_until(
            lambda: page.evaluate(
                "() => { const el = document.getElementById('map'); const sz = map.getSize(); return el.clientWidth > 0 && sz.x === el.clientWidth && !suppressMapFilter; }"
            ),
            timeout=3.0,
        )
        self.wait_animation_frames(page, 2)
        self.assertEqual(page.locator("#map-bounds-checkbox").is_checked(), True)
        self.assertFalse(page.evaluate("() => suppressMapFilter"))

        # Re-center on fix-t1-new-1bd (< 2px from center) and open drawer -> focusMarker must NOT leave suppressMapFilter armed
        page.evaluate(
            """() => {
              const ll = markersById.get('fix-t1-new-1bd').marker.getLatLng();
              map.setView([ll.lat, ll.lng], 15, { animate: false });
            }"""
        )
        self.wait_until(lambda: page.locator(".card[data-id='fix-t1-new-1bd']").count() == 1, timeout=3.0)
        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        self.assertFalse(page.evaluate("() => suppressMapFilter"))

        # Immediate user pan away must filter immediately (not swallowed by lingering 700ms suppression)
        page.evaluate("() => map.panBy([1600, 1600], { animate: false })")
        self.wait_until(lambda: page.locator(".card").count() != count_in_bounds, timeout=3.0)
        self.assertEqual(page.locator(".card[data-id='fix-t1-new-1bd']").count(), 0)
        self.assert_clean_runtime()

    def test_15_32_mutate_shared_state_identical_merge_keeps_open_leaflet_popup(self):
        page = self.new_page(viewport={"width": 1520, "height": 940})
        # Delay textdb POST in the browser so we can open a Leaflet popup before mutateSharedState resolves
        page.evaluate(
            """() => {
              const origFetch = window.fetch;
              window.__releaseSyncPost = null;
              window.__syncPostStarted = false;
              window.fetch = function(url, opts) {
                if (String(url).includes('textdb.dev') && opts && opts.method === 'POST') {
                  window.__syncPostStarted = true;
                  return new Promise((resolve) => {
                    window.__releaseSyncPost = () => resolve(origFetch(url, opts));
                  });
                }
                return origFetch(url, opts);
              };
            }"""
        )

        # Save fix-t1-new-1bd -> starts async mutateSharedState
        page.locator(".card[data-id='fix-t1-new-1bd'] button[data-action='save']").click()
        self.wait_until(lambda: page.evaluate("() => window.__syncPostStarted"), timeout=3.0)

        # Open a Leaflet marker popup for fix-t2-drop-2bd while mutateSharedState is still in flight
        page.evaluate("() => markersById.get('fix-t2-drop-2bd').marker.openPopup()")
        popup = page.locator(".leaflet-popup-content")
        popup.wait_for(state="visible", timeout=2000)

        # Let mutateSharedState finish with identical merged state -> popup MUST remain open!
        page.evaluate("() => window.__releaseSyncPost()")
        self.flush_sync_queues(page)
        self.assertTrue(popup.is_visible(), "Identical merge in mutateSharedState must not destroy open Leaflet popup")
        self.assertEqual(self.textdb_state["saved"], ["fix-t1-new-1bd"])
        self.assert_clean_runtime()

    def test_15_33_saved_hidden_overlap_and_orphan_empty_multikey_evicted_ids(self):
        payload = json.loads(json.dumps(self.fixture_data))
        payload["evicted_delisted_ids"] = [
            "addr:1763 golden gate ave",
            "addr:1763 golden gate ave #12",
        ]
        page = self.new_page(
            initial_textdb={
                "saved": [
                    "fix-t1-new-1bd",
                    "",
                    "   ",
                    "addr:1763 golden gate ave",
                    "addr:1763 golden gate ave #12",
                    "url:https://showmojo.com/l/abc",
                    "url:https://showmojo.com/l/abc?g=2",
                ],
                "hidden": ["fix-t1-new-1bd", ""],
                "updated_at": 1000,
            },
            listings_payload=payload,
        )
        # Boot must store evictedDelistedIds without mutating textdb.dev
        self.assertEqual(len(self.textdb_posts), 0)
        self.assertEqual(
            set(page.evaluate("() => Array.from(state.evictedDelistedIds)")),
            {"addr:1763 golden gate ave", "addr:1763 golden gate ave #12"},
        )
        # Empty/whitespace strings stripped from state.saved and state.hidden
        saved_list = page.evaluate("() => Array.from(state.saved)")
        hidden_list = page.evaluate("() => Array.from(state.hidden)")
        self.assertNotIn("", saved_list)
        self.assertNotIn("   ", saved_list)
        self.assertNotIn("", hidden_list)

        # fix-t1-new-1bd is in both saved & hidden -> activeSavedCount and Copy button MUST both be 0 / hidden
        self.assertTrue(page.locator("#starred-count").evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(page.locator("#copy-starred-btn").evaluate("el => el.classList.contains('hidden')"))

        # countOrphanSavedIds ignores empty strings & avoids double-counting addr/url multi-keys (expect 2, not 4)
        self.assertEqual(page.evaluate("() => countOrphanSavedIds()"), 2)
        self.assertEqual(
            page.locator("#starred-btn").get_attribute("title"),
            "0 active saved (2 delisted)",
        )
        self.assert_clean_runtime()

    def test_15_34_broken_thumb_lightbox_sync_photo_idx_zoom_and_h_key_no_flash(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "unit-thumb-lb",
                    "score": 95,
                    "title": "Thumb Lightbox Sync",
                    "address": "100 Gough St, San Francisco, CA 94102",
                    "neighborhood": "Hayes Valley",
                    "neighborhood_tier": "Tier 2",
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.775,
                    "lng": -122.422,
                    "images": [
                        "https://img.test/working-1.jpg",
                        "https://img.test/thumb-later-err.jpg",
                    ],
                },
                {
                    "id": "unit-multi-photo",
                    "score": 90,
                    "title": "Multi Photo Persist",
                    "address": "200 Gough St, San Francisco, CA 94102",
                    "neighborhood": "Hayes Valley",
                    "neighborhood_tier": "Tier 2",
                    "price": 4300,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.776,
                    "lng": -122.423,
                    "images": [
                        "https://img.test/m-0.jpg",
                        "https://img.test/m-1.jpg",
                        "https://img.test/m-2.jpg",
                    ],
                },
            ],
        }
        page = self.new_page(listings_payload=payload)

        # 1. Open drawer on unit-thumb-lb, open lightbox, then simulate broken .gallery-thumb error
        page.locator(".card[data-id='unit-thumb-lb']").click()
        page.locator("#d-expand").click()
        self.assertEqual(page.locator("#lightbox-count").text_content().strip(), "1 / 2")
        self.assertFalse(page.locator("#lightbox-next").evaluate("el => el.classList.contains('hidden')"))

        page.evaluate(
            """() => {
              const thumb = document.querySelector("#drawer-body .gallery-thumb[data-thumb='1']");
              handleBrokenImage(thumb);
            }"""
        )
        self.assertEqual(page.locator("#lightbox-count").text_content().strip(), "1 / 1")
        self.assertTrue(page.locator("#lightbox-prev").evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(page.locator("#lightbox-next").evaluate("el => el.classList.contains('hidden')"))

        # 2. Zoom 1-photo lightbox and press ArrowRight/ArrowLeft -> zoom MUST NOT be reset
        lb_img = page.locator("#lightbox-img")
        lb_img.click()
        self.assertTrue(lb_img.evaluate("el => el.classList.contains('is-zoomed')"))
        page.keyboard.press("ArrowRight")
        page.keyboard.press("ArrowLeft")
        self.assertTrue(lb_img.evaluate("el => el.classList.contains('is-zoomed')"))
        page.keyboard.press("Escape")
        page.locator("#drawer-close").click()

        # 3. Clicking thumb 2 persists state.photoIdx across close/reopen
        page.locator(".card[data-id='unit-multi-photo']").click()
        page.locator("#drawer-body .gallery-thumb[data-thumb='2']").click()
        self.assertEqual(page.evaluate("() => state.photoIdx.get('unit-multi-photo')"), 2)
        page.locator("#drawer-close").click()
        page.locator(".card[data-id='unit-multi-photo']").click()
        self.assertEqual(page.locator("#drawer-main-img").get_attribute("data-img-idx"), "2")
        self.assertEqual(page.locator("#drawer-body .gallery-count").text_content().strip(), "3 / 3")

        # 4. Pressing 'h' in drawer advances without adding .hidden flash to #detail-drawer
        page.locator("#drawer-close").click()
        page.locator(".card[data-id='unit-thumb-lb']").click()
        page.evaluate(
            """() => {
              window.__drawerHiddenFlashes = 0;
              const el = document.getElementById('detail-drawer');
              window.__drawerObs = new MutationObserver(() => {
                if (el.classList.contains('hidden')) window.__drawerHiddenFlashes += 1;
              });
              window.__drawerObs.observe(el, { attributes: true, attributeFilter: ['class'] });
            }"""
        )
        page.keyboard.press("h")
        self.assertEqual(page.evaluate("() => state.drawerId"), "unit-multi-photo")
        self.assertEqual(page.evaluate("() => window.__drawerHiddenFlashes"), 0)
        page.evaluate("() => window.__drawerObs.disconnect()")

        # Hiding last remaining listing via 'h' closes drawer cleanly
        page.keyboard.press("h")
        self.assertIsNone(page.evaluate("() => state.drawerId"))
        self.assertTrue(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assert_clean_runtime()

    # =========================================================================
    # ITERATION 16: Cycle 68 Mobile Layout, Escape Stack, Dedup/Copy & Filters
    # =========================================================================

    def test_16_01_mobile_390_popover_no_header_overlap_and_card_specs_no_overflow(self):
        page = self.new_page(viewport={"width": 390, "height": 844})
        page.locator("#filters-btn").click()
        popover = page.locator("#filters-popover")
        self.assertFalse(popover.evaluate("el => el.classList.contains('hidden')"))

        layout = page.evaluate(
            """() => {
              const hdr = document.querySelector('.header').getBoundingClientRect();
              const pop = document.getElementById('filters-popover').getBoundingClientRect();
              const card = document.querySelector(".card[data-id='fix-t2-drop-2bd']");
              const info = card.querySelector('.card-info').getBoundingClientRect();
              const specs = card.querySelector('.card-specs').getBoundingClientRect();
              const specsCs = getComputedStyle(card.querySelector('.card-specs'));
              return {
                hdrBottom: hdr.bottom,
                popTop: pop.top,
                popBottom: pop.bottom,
                vh: window.innerHeight,
                infoRight: info.right,
                specsRight: specs.right,
                specsOverflow: specsCs.overflow,
                specsEllipsis: specsCs.textOverflow,
                docOverflow: document.documentElement.scrollWidth > window.innerWidth,
              };
            }"""
        )
        self.assertGreaterEqual(layout["popTop"], layout["hdrBottom"] - 0.5, f"Popover overlapped header: {layout}")
        self.assertLessEqual(layout["popBottom"], layout["vh"], f"Popover overflowed viewport bottom: {layout}")
        self.assertLessEqual(layout["specsRight"], layout["infoRight"] + 1.0, f"Card specs overflowed card-info: {layout}")
        self.assertEqual(layout["specsOverflow"], "hidden")
        self.assertEqual(layout["specsEllipsis"], "ellipsis")
        self.assertFalse(layout["docOverflow"])

        # Resizing to desktop clears mobile inline top/maxHeight cleanly
        page.set_viewport_size({"width": 1520, "height": 940})
        self.wait_until(
            lambda: page.evaluate("() => document.getElementById('filters-popover').style.top") == "",
            timeout=3.0,
        )
        self.assertEqual(page.evaluate("() => document.getElementById('filters-popover').style.top"), "")
        self.assert_clean_runtime()

    def test_16_02_lightbox_zoomed_all_four_edges_scrollable(self):
        page = self.new_page(viewport={"width": 390, "height": 844})
        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        page.locator("#d-expand").click()
        lb_img = page.locator("#lightbox-img")
        lb_img.click()
        self.assertTrue(lb_img.evaluate("el => el.classList.contains('is-zoomed')"))

        top_left = page.evaluate(
            """() => {
              const stage = document.querySelector('.lightbox-stage');
              const sRect = stage.getBoundingClientRect();
              const iRect = document.getElementById('lightbox-img').getBoundingClientRect();
              return {
                scrollTop: stage.scrollTop,
                scrollLeft: stage.scrollLeft,
                scrollWidth: stage.scrollWidth,
                clientWidth: stage.clientWidth,
                scrollHeight: stage.scrollHeight,
                clientHeight: stage.clientHeight,
                imgTop: iRect.top,
                imgLeft: iRect.left,
                stageTop: sRect.top,
                stageLeft: sRect.left,
              };
            }"""
        )
        self.assertEqual(top_left["scrollTop"], 0)
        self.assertEqual(top_left["scrollLeft"], 0)
        self.assertGreaterEqual(top_left["imgTop"], top_left["stageTop"] - 0.5)
        self.assertGreaterEqual(top_left["imgLeft"], top_left["stageLeft"] - 0.5)
        self.assertGreater(top_left["scrollWidth"], top_left["clientWidth"])

        bottom_right = page.evaluate(
            """() => {
              const stage = document.querySelector('.lightbox-stage');
              stage.scrollLeft = stage.scrollWidth;
              stage.scrollTop = stage.scrollHeight;
              const sRect = stage.getBoundingClientRect();
              const iRect = document.getElementById('lightbox-img').getBoundingClientRect();
              return {
                scrollLeft: stage.scrollLeft,
                scrollTop: stage.scrollTop,
                imgRight: iRect.right,
                stageRight: sRect.right,
                imgBottom: iRect.bottom,
                stageBottom: sRect.bottom,
              };
            }"""
        )
        self.assertGreater(bottom_right["scrollLeft"], 0)
        self.assertLessEqual(bottom_right["imgRight"], bottom_right["stageRight"] + 2.0)
        self.assertLessEqual(bottom_right["imgBottom"], bottom_right["stageBottom"] + 2.0)
        self.assert_clean_runtime()

    def test_16_03_escape_topmost_layer_precedence_and_focus_restoration(self):
        page = self.new_page()
        # Open a Leaflet marker popup and click its focusable "Photos & notes" button to open the drawer
        page.evaluate("() => markersById.get('fix-t1-new-1bd').marker.openPopup()")
        popup_btn = page.locator(".leaflet-popup-content button[data-open-drawer='fix-t1-new-1bd']")
        popup_btn.wait_for(state="visible", timeout=2000)
        popup_btn.click()
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "drawer-close")

        # Open lightbox from #d-expand, and also ensure filters popover is open underneath
        page.locator("#d-expand").focus()
        page.locator("#d-expand").click()
        page.evaluate("() => { document.getElementById('filters-popover').classList.remove('hidden'); positionFiltersPopover(); }")
        self.assertFalse(page.locator("#filters-popover").evaluate("el => el.classList.contains('hidden')"))
        self.assertFalse(page.locator("#lightbox").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "lightbox-close")

        # 1st Escape: closes ONLY lightbox, restores focus to #d-expand; popover & drawer stay open
        page.keyboard.press("Escape")
        self.assertTrue(page.locator("#lightbox").evaluate("el => el.classList.contains('hidden')"))
        self.assertFalse(page.locator("#filters-popover").evaluate("el => el.classList.contains('hidden')"))
        self.assertFalse(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "d-expand")

        # 2nd Escape: closes ONLY filters-popover; drawer stays open
        page.keyboard.press("Escape")
        self.assertTrue(page.locator("#filters-popover").evaluate("el => el.classList.contains('hidden')"))
        self.assertFalse(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))

        # 3rd Escape: closes drawer and restores focus to the popup trigger button
        page.keyboard.press("Escape")
        self.assertTrue(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(
            page.evaluate("() => document.activeElement?.dataset?.openDrawer"),
            "fix-t1-new-1bd",
        )
        self.assert_clean_runtime()

    def test_16_04_dedup_listing_links_malformed_first_url_and_execcommand_copy_fallback(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "malformed-then-valid-cl",
                    "score": 92,
                    "title": "Valid CL After Malformed CL",
                    "address": "777 Baker St, San Francisco, CA 94115",
                    "neighborhood": "NoPa",
                    "neighborhood_tier": "Tier 1",
                    "price": 4200,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.778,
                    "lng": -122.441,
                    "images": [],
                    "urls": [
                        {"source": "Craigslist SF", "url": "javascript:alert(1)"},
                        {"source": "Craigslist", "url": "https://sfbay.craigslist.org/sfc/apa/12345.html"},
                    ],
                }
            ],
        }
        page = self.new_page(listings_payload=payload)
        card = page.locator(".card[data-id='malformed-then-valid-cl']")
        self.assertEqual(
            card.locator(".card-ext-link").get_attribute("href"),
            "https://sfbay.craigslist.org/sfc/apa/12345.html",
        )

        # Save listing, remove navigator.clipboard completely (simulating non-HTTPS HTTP origin), verify execCommand fallback
        card.locator("button[data-action='save']").click()
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        page.evaluate(
            """() => {
              Object.defineProperty(navigator, 'clipboard', { configurable: true, value: undefined });
              const orig = document.execCommand.bind(document);
              window.__execCalls = [];
              document.execCommand = (cmd) => {
                window.__execCalls.push(cmd);
                return orig(cmd);
              };
            }"""
        )
        page.locator("#copy-starred-btn").click()
        self.wait_until(lambda: "Copied 1 saved link" in page.locator("#toast").text_content(), timeout=3.0)
        self.assertEqual(page.evaluate("() => window.__execCalls"), ["copy"])
        self.assertEqual(page.locator("textarea").count(), 0)
        self.assert_clean_runtime()

    def test_16_05_empty_state_new_unseen_preserves_user_filters_and_show_hidden_summary_consistent(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "new-mission-exp",
                    "is_new_today": True,
                    "score": 90,
                    "title": "Expensive New Mission",
                    "address": "100 Valencia St, San Francisco, CA 94103",
                    "neighborhood": "Mission",
                    "neighborhood_tier": "Tier 1",
                    "price": 5200,
                    "beds": 2,
                    "baths": 1,
                    "lat": 37.768,
                    "lng": -122.421,
                    "images": [],
                },
                {
                    "id": "old-mission-cheap",
                    "is_new_today": False,
                    "score": 85,
                    "title": "Affordable Active Mission",
                    "address": "200 Valencia St, San Francisco, CA 94103",
                    "neighborhood": "Mission",
                    "neighborhood_tier": "Tier 1",
                    "price": 3800,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.767,
                    "lng": -122.421,
                    "images": [],
                },
                {
                    "id": "new-pac-cheap",
                    "is_new_today": True,
                    "score": 88,
                    "title": "Affordable New Pac Heights",
                    "address": "300 Jackson St, San Francisco, CA 94115",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 3900,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.791,
                    "lng": -122.435,
                    "images": [],
                },
            ],
        }
        page = self.new_page(listings_payload=payload)

        # User sets maxPrice=4000 and neighborhood="Mission", then clicks "New only" -> 0 results, but 1 Mission <=4000 exists!
        page.locator("#price-select").select_option("4000")
        page.locator("#filters-btn").click()
        page.locator("#neighborhood-select").select_option("Mission")
        page.locator("#close-filters-btn").click()
        page.locator("#new-only-btn").click()

        self.assertFalse(page.locator("#empty-state").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.locator("#empty-reset-btn").text_content().strip(), "Show all 1 apartment")
        page.locator("#empty-reset-btn").click()

        # Price and neighborhood MUST be preserved, only newOnly cleared
        self.assertEqual(page.locator("#price-select").input_value(), "4000")
        self.assertEqual(page.locator("#neighborhood-select").input_value(), "Mission")
        self.assertEqual(page.locator("#new-only-btn").get_attribute("aria-pressed"), "false")
        self.assertEqual(self.card_ids(page), ["old-mission-cheap"])

        # Summary consistency when show_dismissed + newOnly are both active
        page.locator("#filters-btn").click()
        page.locator("#reset-filters-btn").click()
        page.locator("#close-filters-btn").click()
        page.locator(".card[data-id='new-mission-exp'] button[data-action='hide']").click()
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        page.locator("#filters-btn").click()
        page.locator("input[data-filter='show_dismissed']").check()
        page.locator("#close-filters-btn").click()
        page.locator("#new-only-btn").click()
        summary = page.locator("#result-summary").text_content().strip()
        # 2 new items (1 hidden + 1 active) out of 3 total -> filtered (2) <= totalVisible (3), never "2 new ... (2 total)" with wrong cap or "3 new (2 total)"
        self.assertTrue(summary.startswith("2 new from last scan (3 total)"), f"Unexpected summary: {summary}")
        self.assert_clean_runtime()

    def test_16_06_focus_marker_list_view_guard_and_drawer_delegation(self):
        page = self.new_page()
        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        page.locator("#drawer-body .gallery-thumb[data-thumb='1']").click()
        self.assertEqual(page.locator("#drawer-main-img").get_attribute("data-img-idx"), "1")
        page.locator("#drawer-close").click()

        # Switch to list view and simulate focusMarker with clustered/zoomToShowLayer path -> guarded cleanly
        page.locator("#view-toggle button[data-view='list']").click()
        res = page.evaluate(
            """() => {
              let cbCalled = false;
              const entry = markersById.get('fix-t1-new-1bd');
              const origGetParent = markersLayer.getVisibleParent;
              const origZoom = markersLayer.zoomToShowLayer;
              markersLayer.getVisibleParent = () => ({ fakeCluster: true });
              markersLayer.zoomToShowLayer = (_m, cb) => {
                cbCalled = true;
                setTimeout(cb, 20);
              };
              focusMarker('fix-t1-new-1bd');
              markersLayer.getVisibleParent = origGetParent;
              markersLayer.zoomToShowLayer = origZoom;
              return { cbCalled, suppressMapFilter };
            }"""
        )
        self.assertFalse(res["cbCalled"])
        self.assertFalse(res["suppressMapFilter"])
        self.assert_clean_runtime()

    # =========================================================================
    # ITERATION 17: Cycle 70 Quota Recovery, Scroll, Online Flush & Coalescing
    # =========================================================================

    def test_17_01_quota_exceeded_prunes_viewed_and_persists_pending_sync_ops(self):
        page = self.new_page()
        self.textdb_status = 500

        # Part A: Seed stale IDs + 1 active ID in state.viewed & localStorage; simulate QuotaExceededError until viewed shrinks
        page.evaluate(
            """() => {
              const stale = Array.from({ length: 120 }, (_, i) => `stale-evicted-${i}`);
              stale.push('fix-t1-new-1bd');
              state.viewed = new Set(stale);
              localStorage.setItem('sf_housing_viewed_v1', JSON.stringify(stale));

              const origSetItem = Storage.prototype.setItem;
              window.__origSetItem = origSetItem;
              window.__quotaFailures = 0;
              Storage.prototype.setItem = function(k, v) {
                const viewedRaw = localStorage.getItem('sf_housing_viewed_v1') || '[]';
                const viewedArr = JSON.parse(viewedRaw);
                if (k === 'sf_housing_pending_ops_v1' && viewedArr.length > 10) {
                  window.__quotaFailures += 1;
                  throw new DOMException('Quota exceeded', 'QuotaExceededError');
                }
                return origSetItem.call(this, k, v);
              };
            }"""
        )

        page.locator(".card[data-id='fix-t2-drop-2bd'] button[data-action='save']").click()
        self.wait_until(lambda: page.evaluate("() => sharedPendingOpsCount === 0"), timeout=3.0)

        res = page.evaluate(
            """() => {
              Storage.prototype.setItem = window.__origSetItem;
              return {
                quotaFailures: window.__quotaFailures,
                viewedState: Array.from(state.viewed),
                viewedLs: JSON.parse(localStorage.getItem('sf_housing_viewed_v1') || '[]'),
                pendingLs: JSON.parse(localStorage.getItem('sf_housing_pending_ops_v1') || '[]'),
                savedLs: JSON.parse(localStorage.getItem('sf_housing_starred_v1') || '[]'),
              };
            }"""
        )
        self.assertGreaterEqual(res["quotaFailures"], 1)
        self.assertEqual(set(res["viewedState"]), {"fix-t1-new-1bd", "fix-t2-drop-2bd"})
        self.assertEqual(set(res["viewedLs"]), {"fix-t1-new-1bd", "fix-t2-drop-2bd"})
        self.assertTrue(any(op.get("id") == "fix-t2-drop-2bd" for op in res["pendingLs"]))
        self.assertIn("fix-t2-drop-2bd", res["savedLs"])

        # Part B: If still full with only active IDs in state.viewed, safeLocalStorageSet trims oldest half and retries
        part_b = page.evaluate(
            """() => {
              state.viewed = new Set(['fix-t1-new-1bd', 'fix-t2-drop-2bd', 'fix-t3-new-1bd-cheap', 'fix-t2-active-2bd']);
              localStorage.setItem('sf_housing_viewed_v1', JSON.stringify(Array.from(state.viewed)));
              let thrown = false;
              const origSetItem = Storage.prototype.setItem;
              Storage.prototype.setItem = function(k, v) {
                const viewedLen = JSON.parse(localStorage.getItem('sf_housing_viewed_v1') || '[]').length;
                if (k === 'sf_housing_pending_ops_v1' && viewedLen > 2 && !thrown) {
                  thrown = true;
                  throw new DOMException('Quota exceeded', 'QuotaExceededError');
                }
                return origSetItem.call(this, k, v);
              };
              const ok = safeLocalStorageSet('sf_housing_pending_ops_v1', JSON.stringify(pendingSyncOps));
              Storage.prototype.setItem = origSetItem;
              return {
                ok,
                thrown,
                viewedAfter: Array.from(state.viewed),
                pendingAfter: JSON.parse(localStorage.getItem('sf_housing_pending_ops_v1') || '[]'),
              };
            }"""
        )
        self.assertTrue(part_b["thrown"])
        self.assertTrue(part_b["ok"])
        self.assertEqual(part_b["viewedAfter"], ["fix-t3-new-1bd-cheap", "fix-t2-active-2bd"])
        self.assertTrue(any(op.get("id") == "fix-t2-drop-2bd" for op in part_b["pendingAfter"]))
        self.assertEqual(self.page_errors, [])
        self.assertEqual(self.failed_local_requests, [])

    def test_17_02_scroll_preserved_across_split_map_split_and_list_map_list(self):
        page = self.new_page(viewport={"width": 1280, "height": 540})
        scroll_info = page.evaluate(
            """() => {
              const fp = document.querySelector('.feed-pane');
              fp.scrollTop = 260;
              return { scrollTop: fp.scrollTop, scrollHeight: fp.scrollHeight, clientHeight: fp.clientHeight };
            }"""
        )
        self.assertGreater(scroll_info["scrollHeight"], scroll_info["clientHeight"])
        self.assertGreater(scroll_info["scrollTop"], 100)
        target_split_top = scroll_info["scrollTop"]

        # Split -> Map -> Split restores .feed-pane.scrollTop via requestAnimationFrame
        page.locator("#view-toggle button[data-view='map']").click()
        self.assertEqual(
            page.evaluate("() => getComputedStyle(document.querySelector('.feed-pane')).display"),
            "none",
        )
        page.locator("#view-toggle button[data-view='split']").click()
        self.wait_until(
            lambda: abs(page.evaluate("() => document.querySelector('.feed-pane').scrollTop") - target_split_top) <= 2,
            timeout=3.0,
        )
        restored_split_top = page.evaluate("() => document.querySelector('.feed-pane').scrollTop")
        self.assertLessEqual(abs(restored_split_top - target_split_top), 2)

        # List -> Map -> List also restores .feed-pane.scrollTop
        page.locator("#view-toggle button[data-view='list']").click()
        target_list_top = page.evaluate(
            """() => {
              const fp = document.querySelector('.feed-pane');
              fp.scrollTop = 180;
              return fp.scrollTop;
            }"""
        )
        self.assertGreater(target_list_top, 100)
        page.locator("#view-toggle button[data-view='map']").click()
        page.locator("#view-toggle button[data-view='list']").click()
        self.wait_until(
            lambda: abs(page.evaluate("() => document.querySelector('.feed-pane').scrollTop") - target_list_top) <= 2,
            timeout=3.0,
        )
        restored_list_top = page.evaluate("() => document.querySelector('.feed-pane').scrollTop")
        self.assertLessEqual(abs(restored_list_top - target_list_top), 2)
        self.assert_clean_runtime()

    def test_17_03_online_event_flushes_pending_ops_and_clears_failed_photos(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "unit-online-1",
                    "score": 95,
                    "title": "Online Recovery Unit",
                    "address": "101 Steiner St, San Francisco, CA 94117",
                    "neighborhood": "Lower Haight",
                    "neighborhood_tier": "Tier 1",
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.771,
                    "lng": -122.432,
                    "images": ["https://img.test/flaky-online-1.jpg"],
                }
            ],
        }
        photo_offline = {"fail": True}
        page = self.new_page(listings_payload=payload)

        def flaky_route(route):
            if photo_offline["fail"]:
                route.fulfill(status=500, content_type="text/plain", body="offline")
            else:
                route.fulfill(status=200, content_type="image/png", body=TINY_PNG)

        page.route("**/flaky-online-1.jpg", flaky_route)
        # Reload with flaky image route active and textdb offline (500)
        self.textdb_status = 500
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")

        card = page.locator(".card[data-id='unit-online-1']")
        self.wait_until(
            lambda: page.evaluate("() => (state.failedPhotos.get('unit-online-1')?.size || 0) > 0"),
            timeout=3.0,
        )
        self.assertFalse(card.locator(".photo-empty").evaluate("el => el.classList.contains('hidden')"))

        # Save listing while offline -> queued in pendingSyncOps, zero textdb POSTs
        card.locator("button[data-action='save']").click()
        self.wait_until(lambda: page.evaluate("() => sharedPendingOpsCount === 0"), timeout=3.0)
        self.assertEqual(len(self.textdb_posts), 0)
        pending_ls = json.loads(page.evaluate("() => localStorage.getItem('sf_housing_pending_ops_v1')"))
        self.assertEqual(len(pending_ls), 1)

        # Recover connectivity and fire 'online' event -> immediately flushes pendingSyncOps & reloads photo!
        photo_offline["fail"] = False
        self.textdb_status = 200
        posts_before = len(self.textdb_posts)
        page.evaluate("() => window.dispatchEvent(new Event('online'))")

        self.wait_until(lambda: len(self.textdb_posts) > posts_before, timeout=3.0)
        self.assertEqual(self.textdb_state["saved"], ["unit-online-1"])
        self.assertEqual(json.loads(page.evaluate("() => localStorage.getItem('sf_housing_pending_ops_v1')")), [])
        self.assertEqual(page.evaluate("() => state.failedPhotos.size"), 0)
        self.wait_until(
            lambda: page.evaluate(
                "() => { const img = document.querySelector(\".card[data-id='unit-online-1'] img[data-card-img]\"); return Boolean(img && img.complete && img.naturalWidth > 0); }"
            ),
            timeout=3.0,
        )
        self.assertTrue(card.locator(".photo-empty").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(self.page_errors, [])
        self.assertEqual(self.failed_local_requests, [])

    def test_17_04_rapid_multiclick_coalescing_and_setview_pan_not_swallowed(self):
        page = self.new_page(viewport={"width": 1520, "height": 940})

        # Part A: Rapid burst of 5 Save/Unsave/Hide clicks coalesces into a single GET+POST cycle with exact final state
        gets_before = len(self.textdb_gets)
        posts_before = len(self.textdb_posts)
        page.evaluate(
            """() => {
              document.querySelector(".card[data-id='fix-t1-new-1bd'] button[data-action='save']").click();
              document.querySelector(".card[data-id='fix-t1-new-1bd'] button[data-action='save']").click();
              document.querySelector(".card[data-id='fix-t1-new-1bd'] button[data-action='save']").click();
              document.querySelector(".card[data-id='fix-t2-drop-2bd'] button[data-action='save']").click();
              document.querySelector(".card[data-id='fix-t3-new-1bd-cheap'] button[data-action='hide']").click();
            }"""
        )
        self.wait_until(
            lambda: page.evaluate("() => sharedPendingOpsCount === 0") and len(self.textdb_posts) > posts_before,
            timeout=3.0,
        )
        self.flush_sync_queues(page)

        self.assertEqual(len(self.textdb_gets) - gets_before, 1)
        self.assertEqual(len(self.textdb_posts) - posts_before, 1)
        self.assertEqual(set(self.textdb_state["saved"]), {"fix-t1-new-1bd", "fix-t2-drop-2bd"})
        self.assertEqual(self.textdb_state["hidden"], ["fix-t3-new-1bd-cheap"])

        # Part B: setView('map') / setView('split') must NOT leave suppressMapFilter armed after ResizeObserver runs
        page.locator("#map-bounds-checkbox").check()
        page.evaluate(
            """() => {
              const ll = markersById.get('fix-t1-new-1bd').marker.getLatLng();
              map.setView([ll.lat, ll.lng], 15, { animate: false });
            }"""
        )
        self.wait_until(lambda: page.locator(".card").count() < 10, timeout=3.0)
        count_in_bounds = page.locator(".card").count()

        page.locator("#view-toggle button[data-view='map']").click()
        self.wait_until(
            lambda: page.evaluate(
                "() => { const el = document.getElementById('map'); const sz = map.getSize(); return el.clientWidth > 0 && sz.x === el.clientWidth && !suppressMapFilter; }"
            ),
            timeout=3.0,
        )
        self.wait_animation_frames(page, 2)
        self.assertFalse(page.evaluate("() => suppressMapFilter"))

        page.locator("#view-toggle button[data-view='split']").click()
        self.wait_until(
            lambda: page.evaluate(
                "() => { const el = document.getElementById('map'); const sz = map.getSize(); return el.clientWidth > 0 && sz.x === el.clientWidth && !suppressMapFilter; }"
            ),
            timeout=3.0,
        )
        self.wait_animation_frames(page, 2)
        self.assertFalse(page.evaluate("() => suppressMapFilter"))

        # Immediate pan away within the old 500ms window must filter immediately
        page.evaluate("() => map.panBy([1600, 1600], { animate: false })")
        self.wait_until(lambda: page.locator(".card").count() != count_in_bounds, timeout=3.0)
        self.assertEqual(page.locator(".card[data-id='fix-t1-new-1bd']").count(), 0)
        self.assert_clean_runtime()

    # =========================================================================
    # ITERATION 18: Cycle 72 In-Place DOM/Marker Sync, Map Nulls & Modal Traps
    # =========================================================================

    def test_18_01_inplace_card_and_marker_update_preserves_dom_nodes_scroll_and_popup(self):
        page = self.new_page(viewport={"width": 1520, "height": 540})
        ids = self.card_ids(page)
        mid_id = ids[2]
        scroll_top = page.evaluate(
            f"""() => {{
              const fp = document.querySelector('.feed-pane');
              const midCard = document.querySelector(".card[data-id='{mid_id}']");
              fp.scrollTop = 180;
              window.__origCard = document.querySelector(".card[data-id='fix-t1-new-1bd']");
              window.__origImg = window.__origCard.querySelector("img[data-card-img]");
              window.__midCard = midCard;
              window.__midImg = midCard.querySelector("img[data-card-img]");
              markersById.get('fix-t2-drop-2bd').marker.openPopup();
              return fp.scrollTop;
            }}"""
        )
        self.assertGreater(scroll_top, 100)
        popup = page.locator(".leaflet-popup-content")
        popup.wait_for(state="visible", timeout=2000)

        # 1. Local Save updates card/marker in place without replacing DOM nodes, losing scroll, or closing popup
        page.locator(f".card[data-id='{mid_id}'] button[data-action='save']").click()
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        self.flush_sync_queues(page)

        state_after_save = page.evaluate(
            f"""() => {{
              const card = document.querySelector(".card[data-id='{mid_id}']");
              const img = card.querySelector("img[data-card-img]");
              const saveBtn = card.querySelector("button[data-action='save']");
              return {{
                sameCard: card === window.__midCard,
                sameFirstCard: document.querySelector(".card[data-id='fix-t1-new-1bd']") === window.__origCard,
                sameImg: !window.__midImg || img === window.__midImg,
                scrollTop: document.querySelector('.feed-pane').scrollTop,
                savePressed: saveBtn.getAttribute('aria-pressed'),
                saveLabel: saveBtn.getAttribute('aria-label'),
                saveHasClass: saveBtn.classList.contains('is-saved'),
              }};
            }}"""
        )
        self.assertTrue(state_after_save["sameCard"], "renderCards() replaced <article> node on Save")
        self.assertTrue(state_after_save["sameFirstCard"], "renderCards() replaced sibling <article> node on Save")
        self.assertTrue(state_after_save["sameImg"], "renderCards() replaced <img> node on Save")
        self.assertLessEqual(abs(state_after_save["scrollTop"] - scroll_top), 6)
        self.assertEqual(state_after_save["savePressed"], "true")
        self.assertEqual(state_after_save["saveLabel"], "Unsave")
        self.assertTrue(state_after_save["saveHasClass"])
        self.assertTrue(popup.is_visible(), "renderMarkers() destroyed open Leaflet popup on Save")

        # 2. Remote pullSharedState delta also patches in place and preserves open popup + exact scrollTop + DOM identity
        scroll_before_pull = state_after_save["scrollTop"]
        self.textdb_state = {
            "saved": [mid_id, "fix-t1-new-1bd", "fix-t2-drop-2bd"],
            "hidden": [],
            "updated_at": int(time.time() * 1000) + 10000,
        }
        gets_before = len(self.textdb_gets)
        page.evaluate("() => window.dispatchEvent(new Event('focus'))")
        self.wait_until(lambda: len(self.textdb_gets) > gets_before, timeout=3.0)
        self.flush_sync_queues(page)

        self.assertEqual(page.locator("#starred-count").text_content().strip(), "(3)")
        self.assertEqual(page.evaluate("() => document.querySelector('.feed-pane').scrollTop"), scroll_before_pull)
        self.assertTrue(page.evaluate("() => document.querySelector(\".card[data-id='fix-t1-new-1bd']\") === window.__origCard"))
        self.assertTrue(page.evaluate("() => document.querySelector(\".card[data-id='fix-t1-new-1bd'] img[data-card-img]\") === window.__origImg"))
        self.assertTrue(popup.is_visible(), "pullSharedState() destroyed open Leaflet popup on partner sync")
        self.assertTrue(page.locator(".sf-pin", has_text="$4.5K").evaluate("el => el.classList.contains('is-saved')"))
        self.assertTrue(page.locator(".sf-pin", has_text="$4.8K").evaluate("el => el.classList.contains('is-saved')"))

        # 3. Toggling Hide while show_dismissed is active preserves DOM nodes and updates aria-pressed/label in place
        page.locator("#filters-btn").click()
        page.locator("input[data-filter='show_dismissed']").check()
        page.locator("#close-filters-btn").click()
        page.locator(".card[data-id='fix-t1-new-1bd'] button[data-action='hide']").click()
        self.flush_sync_queues(page)

        hide_res = page.evaluate(
            """() => {
              const card = document.querySelector(".card[data-id='fix-t1-new-1bd']");
              const hideBtn = card.querySelector("button[data-action='hide']");
              return {
                sameCard: card === window.__origCard,
                isHiddenItem: card.classList.contains('is-hidden-item'),
                hidePressed: hideBtn.getAttribute('aria-pressed'),
                hideLabel: hideBtn.getAttribute('aria-label'),
              };
            }"""
        )
        self.assertTrue(hide_res["sameCard"])
        self.assertTrue(hide_res["isHiddenItem"])
        self.assertEqual(hide_res["hidePressed"], "true")
        self.assertEqual(hide_res["hideLabel"], "Restore")
        self.assert_clean_runtime()

    def test_18_02_search_this_area_excludes_missing_coord_listings(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "has-coords",
                    "score": 95,
                    "title": "Mapped Pacific Heights Unit",
                    "address": "2240 Jackson St #4, San Francisco, CA 94115",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 4400,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.7925,
                    "lng": -122.4355,
                    "images": [],
                },
                {
                    "id": "missing-coords-null",
                    "score": 92,
                    "title": "Ungeocoded Null Lat/Lng",
                    "address": "1550 Mission St, San Francisco, CA 94103",
                    "neighborhood": "SoMa",
                    "neighborhood_tier": "Tier 2",
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "lat": None,
                    "lng": None,
                    "images": [],
                },
                {
                    "id": "missing-coords-omitted",
                    "score": 88,
                    "title": "Ungeocoded Omitted Coords",
                    "address": "971 Eddy St, San Francisco, CA 94109",
                    "neighborhood": "Cathedral Hill",
                    "neighborhood_tier": "Tier 2",
                    "price": 3900,
                    "beds": 1,
                    "baths": 1,
                    "images": [],
                },
            ],
        }
        page = self.new_page(listings_payload=payload)
        self.assertEqual(set(self.card_ids(page)), {"has-coords", "missing-coords-null", "missing-coords-omitted"})

        # Enabling Search this area must immediately exclude lat:null and missing-coord items
        page.locator("#map-bounds-checkbox").check()
        self.assertEqual(self.card_ids(page), ["has-coords"])

        # Disabling Search this area restores all 3 cards
        page.locator("#map-bounds-checkbox").uncheck()
        self.assertEqual(set(self.card_ids(page)), {"has-coords", "missing-coords-null", "missing-coords-omitted"})
        self.assert_clean_runtime()

    def test_18_03_open_drawer_closes_open_filters_popover(self):
        page = self.new_page(viewport={"width": 1520, "height": 940})
        filters_btn = page.locator("#filters-btn")
        popover = page.locator("#filters-popover")
        drawer = page.locator("#detail-drawer")

        filters_btn.click()
        self.assertFalse(popover.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(filters_btn.get_attribute("aria-expanded"), "true")

        # Open drawer via openDrawer -> popover must close automatically
        page.evaluate("() => openDrawer('fix-t1-new-1bd')")
        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(popover.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(filters_btn.get_attribute("aria-expanded"), "false")

        # Re-open popover programmatically while drawer is open and step next via #drawer-next -> also closes popover
        page.evaluate("() => { document.getElementById('filters-popover').classList.remove('hidden'); positionFiltersPopover(); document.getElementById('filters-btn').setAttribute('aria-expanded', 'true'); }")
        self.assertFalse(popover.evaluate("el => el.classList.contains('hidden')"))
        page.locator("#drawer-next").click()
        self.assertTrue(popover.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(filters_btn.get_attribute("aria-expanded"), "false")
        self.assert_clean_runtime()

    def test_18_04_tab_focus_trapping_inside_detail_drawer_and_lightbox(self):
        page = self.new_page(viewport={"width": 1520, "height": 940})
        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        drawer = page.locator("#detail-drawer")
        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "drawer-close")

        # Shift+Tab from first focusable (#drawer-close) wraps to last focusable inside #detail-drawer
        page.keyboard.press("Shift+Tab")
        shift_wrap = page.evaluate(
            """() => {
              const drawer = document.getElementById('detail-drawer');
              const active = document.activeElement;
              return { inDrawer: drawer.contains(active), id: active?.id || '', tag: active?.tagName || '' };
            }"""
        )
        self.assertTrue(shift_wrap["inDrawer"], f"Shift+Tab escaped drawer: {shift_wrap}")
        self.assertNotEqual(shift_wrap["id"], "drawer-close")

        # Tab from last wraps back to #drawer-close, and 25 sequential Tabs never escape #detail-drawer
        page.keyboard.press("Tab")
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "drawer-close")
        for _ in range(25):
            page.keyboard.press("Tab")
            in_drawer = page.evaluate("() => document.getElementById('detail-drawer').contains(document.activeElement)")
            self.assertTrue(in_drawer, "Tab escaped #detail-drawer")

        # Open #lightbox -> Tab / Shift+Tab cycle strictly across visible controls inside #lightbox
        page.locator("#d-expand").click()
        self.assertFalse(page.locator("#lightbox").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "lightbox-close")

        visited_lb_ids = []
        for _ in range(4):
            page.keyboard.press("Tab")
            info = page.evaluate(
                """() => ({
                  inLightbox: document.getElementById('lightbox').contains(document.activeElement),
                  id: document.activeElement?.id || '',
                })"""
            )
            self.assertTrue(info["inLightbox"], f"Tab escaped #lightbox: {info}")
            visited_lb_ids.append(info["id"])
        self.assertEqual(visited_lb_ids, ["lightbox-prev", "lightbox-next", "lightbox-close", "lightbox-prev"])

        page.keyboard.press("Shift+Tab")
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "lightbox-close")
        page.keyboard.press("Shift+Tab")
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "lightbox-next")

        page.keyboard.press("Escape")
        self.assertTrue(page.locator("#lightbox").evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(page.evaluate("() => document.getElementById('detail-drawer').contains(document.activeElement)"))
        self.assert_clean_runtime()

    def test_18_05_drawer_photo_error_recovery_restores_counter_and_arrows(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "recover-unit",
                    "score": 93,
                    "title": "Recoverable Multi-Photo Unit",
                    "address": "120 Steiner St, San Francisco, CA 94117",
                    "neighborhood": "Lower Haight",
                    "neighborhood_tier": "Tier 2",
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.771,
                    "lng": -122.432,
                    "images": [
                        "https://img.test/rec-0.jpg",
                        "https://img.test/rec-1.jpg",
                        "https://img.test/rec-2.jpg",
                    ],
                }
            ],
        }
        page = self.new_page(listings_payload=payload)
        page.locator(".card[data-id='recover-unit']").click()

        count_el = page.locator("#drawer-body .gallery-count")
        prev_btn = page.locator("#d-prev")
        next_btn = page.locator("#d-next")
        expand_btn = page.locator("#d-expand")
        empty_el = page.locator("#drawer-body .photo-empty")

        self.assertEqual(count_el.text_content().strip(), "1 / 3")
        self.assertFalse(count_el.evaluate("el => el.classList.contains('hidden')"))
        self.assertFalse(prev_btn.evaluate("el => el.classList.contains('hidden')"))
        self.assertFalse(next_btn.evaluate("el => el.classList.contains('hidden')"))

        # Simulate all-photo error branch on #drawer-main-img (hides arrows, counter, and #d-expand)
        page.evaluate(
            """() => {
              const img = document.getElementById('drawer-main-img');
              img._triedIdx = new Set([1, 2]);
              handleBrokenImage(img);
            }"""
        )
        self.assertTrue(count_el.evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(prev_btn.evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(next_btn.evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(expand_btn.evaluate("el => el.classList.contains('hidden')"))
        self.assertFalse(empty_el.evaluate("el => el.classList.contains('hidden')"))

        # Selecting a working thumbnail restores .gallery-count, .photo-arrow, and #d-expand
        page.locator("#drawer-body .gallery-thumb[data-thumb='1']").click()
        self.assertEqual(page.locator("#drawer-main-img").get_attribute("src"), "https://img.test/rec-1.jpg")
        self.assertTrue(empty_el.evaluate("el => el.classList.contains('hidden')"))
        self.assertFalse(expand_btn.evaluate("el => el.classList.contains('hidden')"))
        self.assertFalse(count_el.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(count_el.text_content().strip(), "1 / 2")
        self.assertFalse(prev_btn.evaluate("el => el.classList.contains('hidden')"))
        self.assertFalse(next_btn.evaluate("el => el.classList.contains('hidden')"))

        # If only 1 working photo remains, selecting it keeps .gallery-count visible and .photo-arrow hidden
        page.evaluate("() => { state.failedPhotos.get('recover-unit').add(2); updateDrawerPhoto(1); }")
        self.assertFalse(count_el.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(count_el.text_content().strip(), "1 / 1")
        self.assertTrue(prev_btn.evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(next_btn.evaluate("el => el.classList.contains('hidden')"))
        self.assert_clean_runtime()

    def test_18_06_lightbox_last_photo_failure_hides_expand_and_moves_focus_to_drawer_close(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "lb-last-fail",
                    "score": 92,
                    "title": "Lightbox Last Photo Failure",
                    "address": "250 Page St, San Francisco, CA 94102",
                    "neighborhood": "Lower Haight",
                    "neighborhood_tier": "Tier 2",
                    "price": 4050,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.773,
                    "lng": -122.425,
                    "images": [
                        "https://img.test/only-working.jpg",
                        "https://broken.test/thumb-404.jpg",
                    ],
                }
            ],
        }
        page = self.new_page(listings_payload=payload)
        page.locator(".card[data-id='lb-last-fail']").click()

        count_el = page.locator("#drawer-body .gallery-count")
        self.wait_until(lambda: count_el.text_content().strip() == "1 / 1", timeout=3.0)

        # Open lightbox from #d-expand so lastLightboxFocusEl is #d-expand
        expand_btn = page.locator("#d-expand")
        expand_btn.focus()
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "d-expand")
        expand_btn.click()
        self.assertFalse(page.locator("#lightbox").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "lightbox-close")

        # Fail the last remaining photo inside #lightbox-img
        page.evaluate("() => handleBrokenImage(document.getElementById('lightbox-img'))")

        self.assertTrue(page.locator("#lightbox").evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(expand_btn.evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(count_el.evaluate("el => el.classList.contains('hidden')"))
        self.assertFalse(page.locator("#drawer-body .photo-empty").evaluate("el => el.classList.contains('hidden')"))

        # Focus must move cleanly to #drawer-close, never stranded on hidden #d-expand
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "drawer-close")
        page.keyboard.press("Tab")
        self.assertTrue(
            page.evaluate(
                "() => { const d = document.getElementById('detail-drawer'); const a = document.activeElement; return d.contains(a) && !a.disabled && getComputedStyle(a).display !== 'none'; }"
            )
        )
        self.assertEqual(self.page_errors, [])
        self.assertEqual(self.failed_local_requests, [])
        non_404_console = [e for e in self.console_errors if "404" not in e]
        self.assertEqual(non_404_console, [])

    def test_18_07_inplace_render_cards_syncs_card_thumbnail_and_dots_from_drawer(self):
        payload = {
            "updated_date": "2026-12-03",
            "listings": [
                {
                    "id": "sync-thumb-unit",
                    "score": 94,
                    "title": "Thumbnail Sync Unit",
                    "address": "310 Octavia St, San Francisco, CA 94102",
                    "neighborhood": "Hayes Valley",
                    "neighborhood_tier": "Tier 1",
                    "price": 4300,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.775,
                    "lng": -122.424,
                    "images": [
                        "https://img.test/s-0.jpg",
                        "https://img.test/s-1.jpg",
                        "https://img.test/s-2.jpg",
                    ],
                }
            ],
        }
        page = self.new_page(listings_payload=payload)
        page.evaluate(
            """() => {
              const card = document.querySelector(".card[data-id='sync-thumb-unit']");
              window.__origCard = card;
              window.__origImg = card.querySelector("img[data-card-img]");
            }"""
        )
        self.assertEqual(page.locator(".card[data-id='sync-thumb-unit'] img[data-card-img]").get_attribute("data-img-idx"), "0")
        self.assertTrue(
            page.locator(".card[data-id='sync-thumb-unit'] .photo-dot[data-photo-idx='0']").evaluate(
                "el => el.classList.contains('active')"
            )
        )

        # Open drawer, step to photo #2, and close drawer
        page.locator(".card[data-id='sync-thumb-unit']").click()
        page.keyboard.press("ArrowRight")
        self.assertEqual(page.locator("#drawer-body .gallery-count").text_content().strip(), "2 / 3")
        page.locator("#drawer-close").click()

        # Click Save on card -> triggers in-place renderCards(false) patch
        page.locator(".card[data-id='sync-thumb-unit'] button[data-action='save']").click()
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        self.flush_sync_queues(page)

        synced = page.evaluate(
            """() => {
              const card = document.querySelector(".card[data-id='sync-thumb-unit']");
              const img = card.querySelector("img[data-card-img]");
              const d0 = card.querySelector(".photo-dot[data-photo-idx='0']");
              const d1 = card.querySelector(".photo-dot[data-photo-idx='1']");
              const d2 = card.querySelector(".photo-dot[data-photo-idx='2']");
              return {
                sameCard: card === window.__origCard,
                sameImg: img === window.__origImg,
                imgIdx: img.dataset.imgIdx,
                src: img.getAttribute('src'),
                d0Active: d0.classList.contains('active'),
                d1Active: d1.classList.contains('active'),
                d2Active: d2.classList.contains('active'),
              };
            }"""
        )
        self.assertTrue(synced["sameCard"])
        self.assertTrue(synced["sameImg"])
        self.assertEqual(synced["imgIdx"], "1")
        self.assertEqual(synced["src"], "https://img.test/s-1.jpg")
        self.assertFalse(synced["d0Active"])
        self.assertTrue(synced["d1Active"])
        self.assertFalse(synced["d2Active"])
        self.assert_clean_runtime()

    def test_18_08_drawer_prev_next_disabled_moves_focus_and_preserves_tab_trap(self):
        page = self.new_page(viewport={"width": 1520, "height": 940})
        ids = self.card_ids(page)
        self.assertGreaterEqual(len(ids), 3)

        # 1. Step from second-to-last listing to last listing via focused #drawer-next -> #drawer-next becomes disabled
        page.locator(f".card[data-id='{ids[-2]}']").click()
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), f"{len(ids) - 1} / {len(ids)}")

        next_btn = page.locator("#drawer-next")
        next_btn.focus()
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "drawer-next")
        page.keyboard.press("Enter")

        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), f"{len(ids)} / {len(ids)}")
        self.assertTrue(next_btn.is_disabled())
        end_focus = page.evaluate(
            """() => {
              const drawer = document.getElementById('detail-drawer');
              const active = document.activeElement;
              return {
                id: active?.id || '',
                disabled: Boolean(active?.disabled),
                inDrawer: drawer.contains(active),
              };
            }"""
        )
        self.assertTrue(end_focus["inDrawer"])
        self.assertFalse(end_focus["disabled"])
        self.assertNotEqual(end_focus["id"], "drawer-next")
        self.assertEqual(end_focus["id"], "drawer-close")

        for _ in range(15):
            page.keyboard.press("Tab")
            self.assertTrue(
                page.evaluate("() => document.getElementById('detail-drawer').contains(document.activeElement)"),
                "Tab escaped #detail-drawer after #drawer-next became disabled",
            )

        # 2. Step from second listing to first listing via focused #drawer-prev -> #drawer-prev becomes disabled
        page.evaluate(f"() => openDrawer({json.dumps(ids[1])})")
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), f"2 / {len(ids)}")

        prev_btn = page.locator("#drawer-prev")
        prev_btn.focus()
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "drawer-prev")
        page.keyboard.press("Enter")

        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), f"1 / {len(ids)}")
        self.assertTrue(prev_btn.is_disabled())
        start_focus = page.evaluate(
            """() => {
              const drawer = document.getElementById('detail-drawer');
              const active = document.activeElement;
              return {
                id: active?.id || '',
                disabled: Boolean(active?.disabled),
                inDrawer: drawer.contains(active),
              };
            }"""
        )
        self.assertTrue(start_focus["inDrawer"])
        self.assertFalse(start_focus["disabled"])
        self.assertNotEqual(start_focus["id"], "drawer-prev")
        self.assertEqual(start_focus["id"], "drawer-close")

        for _ in range(10):
            page.keyboard.press("Shift+Tab")
            self.assertTrue(
                page.evaluate("() => document.getElementById('detail-drawer').contains(document.activeElement)"),
                "Shift+Tab escaped #detail-drawer after #drawer-prev became disabled",
            )
        self.assert_clean_runtime()

    def test_18_09_inplace_hidden_photo_dot_does_not_keep_arrows_visible_after_subsequent_error(self):
        payload = {
            "updated_date": "2026-12-04",
            "listings": [
                {
                    "id": "three-photo-unit",
                    "score": 95,
                    "title": "Three Photo In-Place Unit",
                    "address": "110 Page St, San Francisco, CA 94102",
                    "neighborhood": "Hayes Valley",
                    "neighborhood_tier": "Tier 1",
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.774,
                    "lng": -122.423,
                    "images": [
                        "https://img.test/p3-0.jpg",
                        "https://img.test/p3-1.jpg",
                        "https://img.test/p3-2.jpg",
                    ],
                },
                {
                    "id": "sixteen-photo-unit",
                    "score": 90,
                    "title": "Sixteen Photo Dense Dot Unit",
                    "address": "220 Page St, San Francisco, CA 94102",
                    "neighborhood": "Hayes Valley",
                    "neighborhood_tier": "Tier 1",
                    "price": 4300,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.775,
                    "lng": -122.424,
                    "images": [f"https://img.test/p16-{i}.jpg" for i in range(16)],
                },
            ],
        }
        page = self.new_page(listings_payload=payload)

        # Part A: 3-photo card -> fail photo 0 in drawer, trigger canPatchInPlace via Save (1 .photo-dot gets .hidden),
        # then fail photo 1 on the card -> only 1 working photo remains, so .photo-arrow and .photo-dots must hide.
        card3 = page.locator(".card[data-id='three-photo-unit']")
        card3.click()
        page.evaluate(
            """() => {
              const thumb = document.querySelector("#drawer-body .gallery-thumb[data-thumb='0']");
              thumb.dispatchEvent(new Event('error'));
            }"""
        )
        page.locator("#drawer-close").click()

        card3.locator("button[data-action='save']").click()
        page.wait_for_function(
            """() => {
              const c = document.querySelector(".card[data-id='three-photo-unit']");
              return c && c.querySelectorAll(".photo-dot.hidden").length === 1;
            }"""
        )
        self.assertEqual(card3.locator(".photo-dot:not(.hidden)").count(), 2)
        self.assertFalse(card3.locator(".photo-dots").evaluate("el => el.classList.contains('hidden')"))
        self.assertFalse(card3.locator(".photo-arrow").first.evaluate("el => el.classList.contains('hidden')"))

        # Current card img is at idx 1; fail it so only idx 2 remains
        self.assertEqual(card3.locator("img[data-card-img]").get_attribute("data-img-idx"), "1")
        page.evaluate(
            """() => {
              const img = document.querySelector(".card[data-id='three-photo-unit'] img[data-card-img]");
              img.dispatchEvent(new Event('error'));
            }"""
        )
        self.assertEqual(card3.locator("img[data-card-img]").get_attribute("data-img-idx"), "2")
        self.assertEqual(card3.locator("img[data-card-img]").get_attribute("src"), "https://img.test/p3-2.jpg")
        self.assertEqual(card3.locator(".photo-dot:not(.hidden)").count(), 1)
        self.assertTrue(card3.locator(".photo-dots").evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(
            card3.locator(".photo-arrow").evaluate_all("els => els.every(el => el.classList.contains('hidden'))")
        )

        # Part B: 16-photo card -> fail photo 0 in drawer, trigger canPatchInPlace via Save (15 visible -> is-dense true),
        # then fail photo 1 on the card -> 14 visible dots remain (15 total in DOM including .hidden), so is-dense must clear.
        card16 = page.locator(".card[data-id='sixteen-photo-unit']")
        self.assertTrue(card16.locator(".photo-dots").evaluate("el => el.classList.contains('is-dense')"))
        card16.click()
        page.evaluate(
            """() => {
              const thumb = document.querySelector("#drawer-body .gallery-thumb[data-thumb='0']");
              thumb.dispatchEvent(new Event('error'));
            }"""
        )
        page.locator("#drawer-close").click()

        card16.locator("button[data-action='save']").click()
        page.wait_for_function(
            """() => {
              const c = document.querySelector(".card[data-id='sixteen-photo-unit']");
              return c && c.querySelectorAll(".photo-dot.hidden").length === 1;
            }"""
        )
        self.assertEqual(card16.locator(".photo-dot:not(.hidden)").count(), 15)
        self.assertTrue(card16.locator(".photo-dots").evaluate("el => el.classList.contains('is-dense')"))

        self.assertEqual(card16.locator("img[data-card-img]").get_attribute("data-img-idx"), "1")
        page.evaluate(
            """() => {
              const img = document.querySelector(".card[data-id='sixteen-photo-unit'] img[data-card-img]");
              img.dispatchEvent(new Event('error'));
            }"""
        )
        self.assertEqual(card16.locator("img[data-card-img]").get_attribute("data-img-idx"), "2")
        self.assertEqual(card16.locator(".photo-dot:not(.hidden)").count(), 14)
        self.assertEqual(card16.locator(".photo-dot.hidden").count(), 1)
        self.assertFalse(card16.locator(".photo-dots").evaluate("el => el.classList.contains('is-dense')"))

        page.wait_for_function("() => !pullInFlight && sharedPendingOpsCount === 0")
        self.assert_clean_runtime()

    def test_18_10_cluster_recolors_grey_and_drops_blue_after_zoomed_in_views(self):
        payload = {
            "updated_date": "2026-12-05",
            "listings": [
                {
                    "id": "ca-1",
                    "score": 96,
                    "title": "Cluster A Unit 1",
                    "address": "2240 Jackson St #1, San Francisco, CA 94115",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.7920,
                    "lng": -122.4350,
                    "images": [],
                },
                {
                    "id": "ca-2",
                    "score": 95,
                    "title": "Cluster A Unit 2",
                    "address": "2240 Jackson St #2, San Francisco, CA 94115",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 4200,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.7920,
                    "lng": -122.4350,
                    "images": [],
                },
                {
                    "id": "ca-3",
                    "score": 94,
                    "title": "Cluster A Unit 3",
                    "address": "2240 Jackson St #3, San Francisco, CA 94115",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 4300,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.7920,
                    "lng": -122.4350,
                    "images": [],
                },
                {
                    "id": "cb-1",
                    "score": 92,
                    "title": "Cluster B Tier 1",
                    "address": "441 Hoffman Ave #1, San Francisco, CA 94114",
                    "neighborhood": "Noe Valley",
                    "neighborhood_tier": "Tier 1",
                    "price": 4500,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.7520,
                    "lng": -122.4350,
                    "images": [],
                },
                {
                    "id": "cb-2",
                    "score": 88,
                    "title": "Cluster B Tier 2",
                    "address": "441 Hoffman Ave #2, San Francisco, CA 94114",
                    "neighborhood": "Noe Valley",
                    "neighborhood_tier": "Tier 2",
                    "price": 3800,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.7520,
                    "lng": -122.4350,
                    "images": [],
                },
            ],
        }
        page = self.new_page(listings_payload=payload)

        # Zoomed-out overview: Cluster A (3) and Cluster B (2) both start blue (.tier-1)
        page.evaluate("() => map.setView([37.7720, -122.4350], 13, { animate: false })")
        self.wait_until(lambda: page.locator(".sf-cluster").count() == 2, timeout=3.0)
        cluster_a = page.locator(".sf-cluster", has_text="3")
        cluster_b = page.locator(".sf-cluster", has_text="2")
        self.assertTrue(cluster_a.evaluate("el => el.classList.contains('tier-1') && !el.classList.contains('is-viewed')"))
        self.assertTrue(cluster_b.evaluate("el => el.classList.contains('tier-1') && !el.classList.contains('is-viewed')"))

        # Zoom IN so Cluster A's 3 pins uncluster (live pinEl) and click all 3
        page.evaluate("() => map.setView([37.7920, -122.4350], 20, { animate: false })")
        self.wait_until(lambda: page.locator(".sf-pin").count() == 3, timeout=3.0)
        for price_label in ("$4.1K", "$4.2K", "$4.3K"):
            pin = page.locator(".sf-pin", has_text=price_label)
            pin.click()
            popup = page.locator(".leaflet-popup-content")
            popup.wait_for(state="visible", timeout=2000)
            self.wait_animation_frames(page, 1)
            self.assertTrue(popup.is_visible())
            self.assertTrue(pin.evaluate("el => el.classList.contains('is-viewed')"))
            page.locator(".leaflet-popup-close-button").click()
            popup.wait_for(state="hidden", timeout=2000)

        # Zoom back OUT: Cluster A must now be grey (.is-viewed), NOT blue (.tier-1)
        page.evaluate("() => map.setView([37.7720, -122.4350], 13, { animate: false })")
        self.wait_until(lambda: page.locator(".sf-cluster").count() == 2, timeout=3.0)
        cluster_a = page.locator(".sf-cluster", has_text="3")
        cluster_b = page.locator(".sf-cluster", has_text="2")
        self.assertTrue(cluster_a.evaluate("el => el.classList.contains('is-viewed') && !el.classList.contains('tier-1')"))
        self.assertTrue(cluster_b.evaluate("el => el.classList.contains('tier-1') && !el.classList.contains('is-viewed')"))

        # Zoom IN on Cluster B and click ONLY the Tier-1 pin ($4.5K)
        page.evaluate("() => map.setView([37.7520, -122.4350], 20, { animate: false })")
        self.wait_until(lambda: page.locator(".sf-pin").count() == 2, timeout=3.0)
        t1_pin = page.locator(".sf-pin", has_text="$4.5K")
        t1_pin.click()
        popup = page.locator(".leaflet-popup-content")
        popup.wait_for(state="visible", timeout=2000)
        self.wait_animation_frames(page, 1)
        self.assertTrue(popup.is_visible())
        self.assertTrue(t1_pin.evaluate("el => el.classList.contains('is-viewed')"))

        # Zoom back OUT: Cluster B must now drop to .tier-2 (neither .tier-1 blue nor .is-viewed grey)
        page.evaluate("() => map.setView([37.7720, -122.4350], 13, { animate: false })")
        self.wait_until(lambda: page.locator(".sf-cluster").count() == 2, timeout=3.0)
        cluster_a = page.locator(".sf-cluster", has_text="3")
        cluster_b = page.locator(".sf-cluster", has_text="2")
        self.assertTrue(cluster_a.evaluate("el => el.classList.contains('is-viewed') && !el.classList.contains('tier-1')"))
        self.assertTrue(
            cluster_b.evaluate(
                "el => el.classList.contains('tier-2') && !el.classList.contains('tier-1') && !el.classList.contains('is-viewed')"
            )
        )
        self.assert_clean_runtime()

    def test_18_11_instant_zoom_disables_animations_and_preserves_1x_wheel(self):
        page = self.new_page()
        page.wait_for_selector("#map .leaflet-control-zoom-in")

        opts = page.evaluate(
            """() => ({
              zoomAnimation: map.options.zoomAnimation,
              fadeAnimation: map.options.fadeAnimation,
              markerZoomAnimation: map.options.markerZoomAnimation,
              scrollWheelZoom: map.options.scrollWheelZoom,
              clusterAnimate: markersLayer.options.animate,
              clusterAnimateAdd: markersLayer.options.animateAddingMarkers,
            })"""
        )
        self.assertIs(opts["zoomAnimation"], False)
        self.assertIs(opts["fadeAnimation"], False)
        self.assertIs(opts["markerZoomAnimation"], False)
        self.assertIs(opts["scrollWheelZoom"], False)
        self.assertIs(opts["clusterAnimate"], False)
        self.assertIs(opts["clusterAnimateAdd"], False)

        zoom_in = page.locator("#map .leaflet-control-zoom-in")
        zoom_out = page.locator("#map .leaflet-control-zoom-out")
        z0 = page.evaluate("() => map.getZoom()")

        zoom_in.click()
        self.assertAlmostEqual(page.evaluate("() => map.getZoom()"), z0 + 0.5, places=3)
        self.assertFalse(page.evaluate("() => Boolean(map._animatingZoom)"))

        zoom_in.click()
        self.assertAlmostEqual(page.evaluate("() => map.getZoom()"), z0 + 1.0, places=3)
        self.assertFalse(page.evaluate("() => Boolean(map._animatingZoom)"))

        zoom_out.click()
        self.assertAlmostEqual(page.evaluate("() => map.getZoom()"), z0 + 0.5, places=3)
        self.assertFalse(page.evaluate("() => Boolean(map._animatingZoom)"))

        box = page.locator("#map").bounding_box()
        self.assertIsNotNone(box)
        zoom_before = page.evaluate("() => map.getZoom()")
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.wheel(0, -120)
        self.wait_until(
            lambda: page.evaluate(f"() => map.getZoom() > {zoom_before} && !map._animatingZoom"),
            timeout=3.0,
        )
        self.wait_animation_frames(page, 2)
        zoom_after = page.evaluate("() => map.getZoom()")
        self.assertAlmostEqual(zoom_after - zoom_before, 0.24, places=2)
        self.assertEqual(page.evaluate("() => map.options.zoomSnap"), 0)
        self.assertFalse(page.evaluate("() => Boolean(map._animatingZoom)"))
        self.assert_clean_runtime()

    def test_18_12_active_pin_survives_cluster_collapse_and_reexpand(self):
        payload = {
            "updated_date": "2026-12-05",
            "listings": [
                {
                    "id": "ca-1",
                    "score": 96,
                    "title": "Cluster Unit 1",
                    "address": "2240 Jackson St #1, San Francisco, CA 94115",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.7920,
                    "lng": -122.4350,
                    "images": [],
                },
                {
                    "id": "ca-2",
                    "score": 94,
                    "title": "Cluster Unit 2",
                    "address": "2240 Jackson St #2, San Francisco, CA 94115",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 4200,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.7920,
                    "lng": -122.4350,
                    "images": [],
                },
                {
                    "id": "solo-3",
                    "score": 88,
                    "title": "Solo Unit 3",
                    "address": "441 Hoffman Ave, San Francisco, CA 94114",
                    "neighborhood": "Noe Valley",
                    "neighborhood_tier": "Tier 2",
                    "price": 3900,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.7520,
                    "lng": -122.4350,
                    "images": [],
                },
            ],
        }
        page = self.new_page(listings_payload=payload)

        # Zoom in so cluster A's two pins are expanded, then highlight ca-1
        page.evaluate("() => map.setView([37.7920, -122.4350], 20, { animate: false })")
        page.wait_for_function("() => document.querySelectorAll('.sf-pin').length === 2")
        page.evaluate("() => highlightListing('ca-1', false)")
        self.assertTrue(page.locator(".sf-pin", has_text="$4.1K").evaluate("el => el.classList.contains('is-active')"))
        self.assertIn("is-active", page.evaluate("() => markersById.get('ca-1').marker.options.icon.options.html"))

        # Collapse into cluster at zoom 13, then re-expand at zoom 20 -> .is-active must persist
        page.evaluate("() => map.setView([37.7720, -122.4350], 13, { animate: false })")
        page.wait_for_function("() => document.querySelectorAll('.sf-cluster').length === 1")
        self.assertTrue(page.locator(".sf-cluster").evaluate("el => el.classList.contains('is-active')"))

        page.evaluate("() => map.setView([37.7920, -122.4350], 20, { animate: false })")
        page.wait_for_function("() => document.querySelectorAll('.sf-pin').length === 2")
        self.assertTrue(page.locator(".sf-pin", has_text="$4.1K").evaluate("el => el.classList.contains('is-active')"))
        self.assertFalse(page.locator(".sf-pin", has_text="$4.2K").evaluate("el => el.classList.contains('is-active')"))

        # Open drawer on ca-1, collapse into cluster, close drawer while clustered, then re-expand -> must NOT resurrect .is-active
        page.locator(".card[data-id='ca-1']").click()
        page.evaluate("() => map.setView([37.7720, -122.4350], 13, { animate: false })")
        page.wait_for_function("() => document.querySelectorAll('.sf-cluster').length === 1")
        page.locator("#drawer-close").click()
        self.assertNotIn("is-active", page.evaluate("() => markersById.get('ca-1').marker.options.icon.options.html"))

        page.evaluate("() => map.setView([37.7920, -122.4350], 20, { animate: false })")
        page.wait_for_function("() => document.querySelectorAll('.sf-pin').length === 2")
        self.assertFalse(page.locator(".sf-pin", has_text="$4.1K").evaluate("el => el.classList.contains('is-active')"))

        # Highlighting ca-2 while clustered at zoom 13 must show .is-active upon zoom-in
        page.evaluate("() => map.setView([37.7720, -122.4350], 13, { animate: false })")
        page.wait_for_function("() => document.querySelectorAll('.sf-cluster').length === 1")
        page.evaluate("() => highlightListing('ca-2', false)")
        self.assertIn("is-active", page.evaluate("() => markersById.get('ca-2').marker.options.icon.options.html"))
        page.evaluate("() => map.setView([37.7920, -122.4350], 20, { animate: false })")
        page.wait_for_function("() => document.querySelectorAll('.sf-pin').length === 2")
        self.assertTrue(page.locator(".sf-pin", has_text="$4.2K").evaluate("el => el.classList.contains('is-active')"))
        self.assert_clean_runtime()

    def test_18_13_broken_image_hiding_nav_buttons_rescues_stranded_focus(self):
        payload = {
            "updated_date": "2026-12-05",
            "listings": [
                {
                    "id": "focus-nav-unit",
                    "score": 95,
                    "title": "Two Photo Nav Focus Unit",
                    "address": "150 Steiner St, San Francisco, CA 94117",
                    "neighborhood": "Lower Haight",
                    "neighborhood_tier": "Tier 1",
                    "price": 4200,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.772,
                    "lng": -122.432,
                    "images": [
                        "https://img.test/ok-1.jpg",
                        "https://img.test/ok-2.jpg",
                    ],
                }
            ],
        }
        page = self.new_page(listings_payload=payload)
        page.locator(".card[data-id='focus-nav-unit']").click()

        # Part A: In lightbox, focus #lightbox-next and fail photo 1 -> #lightbox-next hides and focus moves to #lightbox-close
        page.locator("#d-expand").click()
        lb_next = page.locator("#lightbox-next")
        lb_next.click()
        lb_next.focus()
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "lightbox-next")
        page.evaluate("() => document.getElementById('lightbox-img').dispatchEvent(new Event('error'))")
        self.assertTrue(lb_next.evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(page.locator("#lightbox-prev").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "lightbox-close")

        # Part B: Reset failedPhotos and reopen drawer -> test #d-next and #d-expand focus rescue
        page.keyboard.press("Escape")
        page.locator("#drawer-close").click()
        page.evaluate("() => state.failedPhotos.clear()")
        page.locator(".card[data-id='focus-nav-unit']").click()

        d_next = page.locator("#d-next")
        d_next.click()
        d_next.focus()
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "d-next")
        page.evaluate("() => document.getElementById('drawer-main-img').dispatchEvent(new Event('error'))")
        self.assertTrue(d_next.evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(page.locator("#d-prev").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "drawer-close")

        # Fail the last remaining photo while #d-expand is focused -> focus moves to #drawer-close
        d_expand = page.locator("#d-expand")
        d_expand.focus()
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "d-expand")
        page.evaluate("() => document.getElementById('drawer-main-img').dispatchEvent(new Event('error'))")
        self.assertTrue(d_expand.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "drawer-close")
        self.assert_clean_runtime()

    def test_18_14_toggle_hide_from_open_drawer_preserves_keyboard_focus(self):
        payload = {
            "updated_date": "2026-12-05",
            "listings": [
                {
                    "id": "hide-1",
                    "score": 95,
                    "title": "Hide Test 1",
                    "address": "100 Main St, San Francisco, CA 94114",
                    "neighborhood": "Noe Valley",
                    "neighborhood_tier": "Tier 1",
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.752,
                    "lng": -122.431,
                    "images": [],
                },
                {
                    "id": "hide-2",
                    "score": 90,
                    "title": "Hide Test 2",
                    "address": "200 Main St, San Francisco, CA 94114",
                    "neighborhood": "Noe Valley",
                    "neighborhood_tier": "Tier 1",
                    "price": 4200,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.753,
                    "lng": -122.432,
                    "images": [],
                },
                {
                    "id": "hide-3",
                    "score": 85,
                    "title": "Hide Test 3",
                    "address": "300 Main St, San Francisco, CA 94114",
                    "neighborhood": "Noe Valley",
                    "neighborhood_tier": "Tier 1",
                    "price": 4300,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.754,
                    "lng": -122.433,
                    "images": [],
                },
            ],
        }
        page = self.new_page(listings_payload=payload)

        # Open drawer on hide-1 with lastDrawerFocusEl inside hide-1's card -> hide via #drawer-hide
        page.locator(".card[data-id='hide-1'] button[data-action='save']").focus()
        page.evaluate("() => openDrawer('hide-1')")
        page.locator("#drawer-hide").focus()
        page.keyboard.press("Enter")

        self.assertTrue(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(self.card_ids(page), ["hide-2", "hide-3"])
        focus_after_first = page.evaluate(
            """() => ({
              tag: document.activeElement?.tagName || '',
              isBody: document.activeElement === document.body,
              connected: Boolean(document.activeElement?.isConnected),
              cardId: document.activeElement?.closest?.('.card')?.dataset?.id || '',
            })"""
        )
        self.assertFalse(focus_after_first["isBody"])
        self.assertTrue(focus_after_first["connected"])
        self.assertEqual(focus_after_first["cardId"], "hide-2")

        # Hide the last card (hide-3) from drawer -> focus lands on remaining card hide-2
        page.locator(".card[data-id='hide-3']").click()
        page.locator("#drawer-hide").focus()
        page.keyboard.press("Enter")
        self.assertEqual(self.card_ids(page), ["hide-2"])
        self.assertEqual(
            page.evaluate("() => document.activeElement?.closest?.('.card')?.dataset?.id || ''"),
            "hide-2",
        )

        # Hide the final remaining card (hide-2) -> 0 cards left -> focus lands on #search-input
        page.locator(".card[data-id='hide-2']").click()
        page.locator("#drawer-hide").focus()
        page.keyboard.press("Enter")
        self.assertEqual(self.card_ids(page), [])
        self.assertFalse(page.locator("#empty-state").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "search-input")

        page.wait_for_function("() => !pullInFlight && sharedPendingOpsCount === 0")
        self.assert_clean_runtime()

    def test_18_15_zero_bedroom_studio_filtering_and_rendering(self):
        payload = {
            "updated_date": "2026-12-05",
            "listings": [
                {
                    "id": "studio-zero",
                    "score": 92,
                    "title": "Bright Zero-Bed Studio",
                    "address": "101 Pine St, San Francisco, CA 94111",
                    "neighborhood": "Pacific Heights",
                    "neighborhood_tier": "Tier 1",
                    "price": 3100,
                    "beds": 0,
                    "baths": 1,
                    "sqft": 450,
                    "lat": 37.788,
                    "lng": -122.435,
                    "images": [],
                },
                {
                    "id": "one-bed",
                    "score": 88,
                    "title": "Classic 1BR",
                    "address": "202 Pine St, San Francisco, CA 94111",
                    "neighborhood": "Noe Valley",
                    "neighborhood_tier": "Tier 2",
                    "price": 3800,
                    "beds": 1,
                    "baths": 1,
                    "sqft": 720,
                    "lat": 37.752,
                    "lng": -122.431,
                    "images": [],
                },
            ],
        }
        page = self.new_page(listings_payload=payload)
        self.assertEqual(set(self.card_ids(page)), {"studio-zero", "one-bed"})

        # Card specs must render "0 bd", not drop numeric 0
        studio_specs = page.locator(".card[data-id='studio-zero'] .card-specs").text_content().strip()
        self.assertIn("0 bd", studio_specs)
        self.assertEqual(studio_specs, "0 bd · 1 ba · 450 sf")

        # Map popup must render "0 bd", not "? bd"
        page.evaluate("() => markersById.get('studio-zero').marker.openPopup()")
        popup_price = page.locator(".leaflet-popup-content .popup-price").text_content().strip()
        self.assertEqual(popup_price, "$3,100 · 0 bd")
        page.locator(".leaflet-popup-close-button").click()

        # Drawer subtitle must render "0 bd"
        page.locator(".card[data-id='studio-zero']").click()
        drawer_sub = page.locator("#drawer-body .drawer-sub").text_content().strip()
        self.assertTrue(drawer_sub.startswith("0 bd · 1 ba · 450 sq ft"), f"Unexpected drawer_sub: {drawer_sub}")
        page.locator("#drawer-close").click()

        # Bedroom filters 1 bd and 2 bd exclude 0 bd; Any includes it
        page.locator("#beds-filter button[data-beds='1']").click()
        self.assertEqual(self.card_ids(page), ["one-bed"])
        page.locator("#beds-filter button[data-beds='2']").click()
        self.assertEqual(self.card_ids(page), [])
        page.locator("#beds-filter button[data-beds='all']").click()
        self.assertEqual(set(self.card_ids(page)), {"studio-zero", "one-bed"})
        self.assert_clean_runtime()

    def test_18_16_rapid_trackpad_wheel_burst_throttles_to_single_zoom_step(self):
        # 1. Rapid trackpad burst: 16 synchronous ticks of deltaY = -30 inside one 120ms window stays capped <= 0.65
        wheel_payload = {
            "updated_date": "2026-12-06",
            "listings": [
                {
                    "id": "w-1",
                    "score": 90,
                    "title": "Hayes Unit",
                    "address": "412 Hayes St #1, San Francisco, CA 94102",
                    "neighborhood": "Hayes Valley",
                    "neighborhood_tier": "Tier 1",
                    "price": 3900,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.7769,
                    "lng": -122.4232,
                    "images": [],
                },
                {
                    "id": "w-2",
                    "score": 88,
                    "title": "Noe Unit",
                    "address": "441 Hoffman Ave, San Francisco, CA 94114",
                    "neighborhood": "Noe Valley",
                    "neighborhood_tier": "Tier 2",
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "lat": 37.7520,
                    "lng": -122.4350,
                    "images": [],
                },
            ],
        }
        page = self.new_page(listings_payload=wheel_payload)
        page.wait_for_selector("#map .leaflet-control-zoom-in")
        box = page.locator("#map").bounding_box()
        self.assertIsNotNone(box)
        z_burst_before = page.evaluate("() => map.getZoom()")
        cx = box["x"] + box["width"] / 2
        cy = box["y"] + box["height"] / 2
        page.evaluate(
            """([cx, cy]) => {
              const el = document.getElementById("map");
              for (let i = 0; i < 16; i++) {
                el.dispatchEvent(new WheelEvent("wheel", {
                  deltaY: -30, deltaMode: 0, clientX: cx, clientY: cy, bubbles: true, cancelable: true
                }));
              }
            }""",
            [cx, cy],
        )
        self.wait_animation_frames(page, 2)
        z_burst_after = page.evaluate("() => map.getZoom()")
        self.assertGreater(z_burst_after - z_burst_before, 0.2)
        self.assertLessEqual(z_burst_after - z_burst_before, 0.66)
        self.assertFalse(page.evaluate("() => Boolean(map._animatingZoom)"))
        self.assert_clean_runtime()

        # 2. Single discrete wheel notch (deltaY = -120) zooms smoothly by +0.24 around cursor instantaneously
        page2 = self.new_page(listings_payload=wheel_payload)
        page2.wait_for_selector("#map .leaflet-control-zoom-in")
        box2 = page2.locator("#map").bounding_box()
        self.assertIsNotNone(box2)
        z_notch_before = page2.evaluate("() => map.getZoom()")
        center_before = page2.evaluate("() => ({ lat: map.getCenter().lat, lng: map.getCenter().lng })")
        target_x = box2["x"] + box2["width"] * 0.75
        target_y = box2["y"] + box2["height"] * 0.25
        page2.mouse.move(target_x, target_y)
        page2.mouse.wheel(0, -120)
        self.wait_until(
            lambda: page2.evaluate(f"() => map.getZoom() > {z_notch_before} && !map._animatingZoom"),
            timeout=2.0,
        )
        self.assertAlmostEqual(page2.evaluate("() => map.getZoom()") - z_notch_before, 0.24, places=2)
        center_after = page2.evaluate("() => ({ lat: map.getCenter().lat, lng: map.getCenter().lng })")
        # Cursor was in NE quadrant (x=75%, y=25%), so center must shift north (+lat) and east (+lng)
        self.assertGreater(center_after["lat"], center_before["lat"])
        self.assertGreater(center_after["lng"], center_before["lng"])
        self.assert_clean_runtime()

    def test_18_17_zoom_map_while_active_on_lhs_feed_and_open_drawer(self):
        page = self.new_page(viewport={"width": 1520, "height": 940})
        page.wait_for_selector("#map .leaflet-control-zoom-in")
        first_card = page.locator(".card").first
        first_card.focus()

        z0 = page.evaluate("() => map.getZoom()")
        page.keyboard.press("=")
        self.assertAlmostEqual(page.evaluate("() => map.getZoom()"), z0 + 0.5, places=3)
        self.assertFalse(page.evaluate("() => Boolean(map._animatingZoom)"))

        page.keyboard.press("+")
        self.assertAlmostEqual(page.evaluate("() => map.getZoom()"), z0 + 1.0, places=3)
        self.assertFalse(page.evaluate("() => Boolean(map._animatingZoom)"))

        page.keyboard.press("-")
        self.assertAlmostEqual(page.evaluate("() => map.getZoom()"), z0 + 0.5, places=3)
        self.assertFalse(page.evaluate("() => Boolean(map._animatingZoom)"))

        # Open #detail-drawer on the LHS -> map on RHS remains interactive and drawer stays open
        first_card.click()
        drawer = page.locator("#detail-drawer")
        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))

        # Wheel directly over #map (RHS) zooms smoothly without closing drawer
        box = page.locator("#map").bounding_box()
        self.assertIsNotNone(box)
        z_before_wheel = page.evaluate("() => map.getZoom()")
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.wheel(0, -120)
        self.wait_until(
            lambda: page.evaluate(f"() => map.getZoom() > {z_before_wheel}"),
            timeout=2.0,
        )
        self.assertAlmostEqual(page.evaluate("() => map.getZoom()") - z_before_wheel, 0.24, places=2)
        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))

        # Clicking #map .leaflet-control-zoom-in is not blocked by .drawer-backdrop and keeps drawer open
        z_before_click = page.evaluate("() => map.getZoom()")
        page.locator("#map .leaflet-control-zoom-in").click()
        self.assertAlmostEqual(page.evaluate("() => map.getZoom()"), z_before_click + 0.5, places=3)
        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))

        # Pressing + and - while focus is inside #detail-drawer zooms map cleanly
        page.locator("#drawer-star").focus()
        z_before_kbd = page.evaluate("() => map.getZoom()")
        page.keyboard.press("+")
        self.assertAlmostEqual(page.evaluate("() => map.getZoom()"), z_before_kbd + 0.5, places=3)
        page.keyboard.press("-")
        self.assertAlmostEqual(page.evaluate("() => map.getZoom()"), z_before_kbd, places=3)
        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))

        # Close drawer and verify typing + / - inside #search-input does NOT zoom map
        page.locator("#drawer-close").click()
        self.assertTrue(drawer.evaluate("el => el.classList.contains('hidden')"))
        z_before_input = page.evaluate("() => map.getZoom()")
        search = page.locator("#search-input")
        search.click()
        page.keyboard.type("+-")
        self.assertEqual(search.input_value(), "+-")
        self.assertEqual(page.evaluate("() => map.getZoom()"), z_before_input)
        self.assert_clean_runtime()

    def test_18_18_wheel_zoom_at_max_boundary_allows_immediate_reverse_and_48px_notch(self):
        # 1. At maxZoom, scrolling further in must allow immediate reverse zoom-out
        page = self.new_page()
        page.wait_for_selector("#map .leaflet-control-zoom-in")
        box = page.locator("#map").bounding_box()
        self.assertIsNotNone(box)
        max_z = page.evaluate("() => map.getMaxZoom()")
        min_z = page.evaluate("() => map.getMinZoom()")
        page.evaluate(f"() => map.setZoom({max_z}, {{ animate: false }})")
        self.assertEqual(page.evaluate("() => map.getZoom()"), max_z)

        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.wheel(0, -120)
        self.assertEqual(page.evaluate("() => map.getZoom()"), max_z)
        page.mouse.wheel(0, 120)
        self.wait_until(
            lambda: page.evaluate(f"() => map.getZoom() < {max_z} && !map._animatingZoom"),
            timeout=2.0,
        )
        self.assertAlmostEqual(max_z - page.evaluate("() => map.getZoom()"), 0.24, places=2)

        # At minZoom, scrolling further out must allow immediate zoom-in
        page2 = self.new_page()
        page2.wait_for_selector("#map .leaflet-control-zoom-in")
        box2 = page2.locator("#map").bounding_box()
        self.assertIsNotNone(box2)
        page2.evaluate(f"() => map.setZoom({min_z}, {{ animate: false }})")
        self.assertEqual(page2.evaluate("() => map.getZoom()"), min_z)
        page2.mouse.move(box2["x"] + box2["width"] / 2, box2["y"] + box2["height"] / 2)
        page2.mouse.wheel(0, 120)
        self.assertEqual(page2.evaluate("() => map.getZoom()"), min_z)
        page2.mouse.wheel(0, -120)
        self.wait_until(
            lambda: page2.evaluate(f"() => map.getZoom() > {min_z} && !map._animatingZoom"),
            timeout=2.0,
        )
        self.assertAlmostEqual(page2.evaluate("() => map.getZoom()") - min_z, 0.24, places=2)

        # 2. Small trackpad ticks respond smoothly immediately with fine fractional steps (no big integer jump)
        page3 = self.new_page()
        page3.wait_for_selector("#map .leaflet-control-zoom-in")
        box3 = page3.locator("#map").bounding_box()
        self.assertIsNotNone(box3)
        z3 = page3.evaluate("() => map.getZoom()")
        page3.mouse.move(box3["x"] + box3["width"] / 2, box3["y"] + box3["height"] / 2)
        page3.mouse.wheel(0, -40)
        z3_a = page3.evaluate("() => map.getZoom()")
        self.assertGreater(z3_a, z3)
        self.assertLess(z3_a - z3, 0.2)
        page3.mouse.wheel(0, -40)
        z3_b = page3.evaluate("() => map.getZoom()")
        self.assertGreater(z3_b, z3_a)
        self.assertLess(z3_b - z3, 0.4)

        # 48px discrete notch zooms smoothly by a small step (~0.096)
        page4 = self.new_page()
        page4.wait_for_selector("#map .leaflet-control-zoom-in")
        box4 = page4.locator("#map").bounding_box()
        self.assertIsNotNone(box4)
        z4 = page4.evaluate("() => map.getZoom()")
        page4.mouse.move(box4["x"] + box4["width"] / 2, box4["y"] + box4["height"] / 2)
        page4.mouse.wheel(0, -48)
        self.wait_until(
            lambda: page4.evaluate(f"() => map.getZoom() > {z4} && !map._animatingZoom"),
            timeout=2.0,
        )
        self.assertLess(page4.evaluate("() => map.getZoom()") - z4, 0.2)
        self.assert_clean_runtime()

    def test_18_19_list_view_drawer_backdrop_covers_viewport_at_tablet_width(self):
        page = self.new_page(viewport={"width": 960, "height": 800})

        # Split view at tablet width: backdrop stays transparent and pointer-events: none
        page.locator(".card").first.click()
        drawer = page.locator("#detail-drawer")
        backdrop = page.locator("#drawer-backdrop")
        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))
        split_styles = backdrop.evaluate(
            "el => { const cs = getComputedStyle(el); return { pe: cs.pointerEvents, bg: cs.backgroundColor }; }"
        )
        self.assertEqual(split_styles["pe"], "none")
        self.assertEqual(split_styles["bg"], "rgba(0, 0, 0, 0)")
        page.locator("#drawer-close").click()
        self.assertTrue(drawer.evaluate("el => el.classList.contains('hidden')"))

        # List view at 960x800: drawer & backdrop both cover full viewport starting at y=0 (no 60px top gap)
        page.locator("#view-toggle button[data-view='list']").click()
        page.locator(".card").first.click()
        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))

        drawer_box = drawer.bounding_box()
        backdrop_box = backdrop.bounding_box()
        self.assertIsNotNone(drawer_box)
        self.assertIsNotNone(backdrop_box)
        self.assertEqual(drawer_box["y"], 0)
        self.assertEqual(backdrop_box["x"], 0)
        self.assertEqual(backdrop_box["y"], 0)
        self.assertEqual(backdrop_box["width"], 960)
        self.assertEqual(backdrop_box["height"], 800)

        list_styles = backdrop.evaluate(
            "el => { const cs = getComputedStyle(el); return { pe: cs.pointerEvents, bg: cs.backgroundColor }; }"
        )
        self.assertEqual(list_styles["pe"], "auto")
        self.assertNotEqual(list_styles["bg"], "rgba(0, 0, 0, 0)")

        # Clicking in the top strip (y=20) to the right of the drawer closes the drawer via backdrop
        page.mouse.click(940, 20)
        self.assertTrue(drawer.evaluate("el => el.classList.contains('hidden')"))

        # Desktop 1520x940 list view keeps top: 60px below single-line header
        page.set_viewport_size({"width": 1520, "height": 940})
        page.locator(".card").first.click()
        self.assertFalse(drawer.evaluate("el => el.classList.contains('hidden')"))
        desktop_drawer_box = drawer.bounding_box()
        desktop_backdrop_box = backdrop.bounding_box()
        self.assertEqual(desktop_drawer_box["y"], 60)
        self.assertEqual(desktop_backdrop_box["y"], 60)
        self.assert_clean_runtime()

    def test_18_20_online_recovery_resets_lightbox_tried_idx_and_reloads_open_lightbox(self):
        payload = {
            "updated_date": "2026-12-05",
            "listings": [
                {
                    "id": "lb-online-1",
                    "score": 95,
                    "title": "Lightbox Online Recovery Unit",
                    "address": "222 Steiner St, San Francisco, CA 94117",
                    "neighborhood": "Lower Haight",
                    "neighborhood_tier": "Tier 1",
                    "price": 4200,
                    "beds": 2,
                    "baths": 1,
                    "lat": 37.772,
                    "lng": -122.432,
                    "images": [
                        "https://img.test/lb-flaky-0.jpg",
                        "https://img.test/lb-ok-1.jpg",
                    ],
                }
            ],
        }
        photo_offline = {"fail": True}
        page = self.new_page(listings_payload=payload)

        def flaky_route(route):
            if photo_offline["fail"]:
                route.fulfill(status=500, content_type="text/plain", body="offline")
            else:
                route.fulfill(status=200, content_type="image/png", body=TINY_PNG)

        page.route("**/lb-flaky-0.jpg", flaky_route)
        page.route("**/lb-ok-1.jpg", lambda route: route.fulfill(status=200, content_type="image/png", body=TINY_PNG))
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")

        self.wait_until(
            lambda: page.evaluate("() => Boolean(state.failedPhotos.get('lb-online-1')?.has(0))"),
            timeout=3.0,
        )

        # Open drawer -> expand lightbox while photo 0 is offline (shows 1 / 1 with prev/next hidden)
        page.locator(".card[data-id='lb-online-1']").click()
        page.locator("#d-expand").click()
        self.assertFalse(page.locator("#lightbox").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.locator("#lightbox-count").text_content().strip(), "1 / 1")
        self.assertTrue(page.locator("#lightbox-prev").evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(page.locator("#lightbox-next").evaluate("el => el.classList.contains('hidden')"))

        # Seed _triedIdx on singleton #lightbox-img (simulating prior lightbox error before recovery)
        page.evaluate("() => { document.getElementById('lightbox-img')._triedIdx = new Set([0]); }")

        # Recover connectivity while lightbox stays open -> clears _triedIdx, re-renders lightbox (2 / 2), and loads photo 0
        photo_offline["fail"] = False
        page.evaluate("() => window.dispatchEvent(new Event('online'))")
        self.wait_until(
            lambda: page.evaluate(
                "() => state.lightboxOpen && state.failedPhotos.size === 0 && (document.getElementById('lightbox-img')?._triedIdx?.size || 0) === 0"
            ),
            timeout=3.0,
        )
        self.assertEqual(page.locator("#lightbox-count").text_content().strip(), "2 / 2")
        self.assertFalse(page.locator("#lightbox-prev").evaluate("el => el.classList.contains('hidden')"))
        self.assertFalse(page.locator("#lightbox-next").evaluate("el => el.classList.contains('hidden')"))

        page.locator("#lightbox-prev").click()
        self.assertEqual(page.locator("#lightbox-count").text_content().strip(), "1 / 2")
        self.wait_until(
            lambda: page.evaluate(
                "() => { const img = document.getElementById('lightbox-img'); return Boolean(img && img.src.includes('lb-flaky-0.jpg') && img.complete && img.naturalWidth > 0); }"
            ),
            timeout=3.0,
        )
        self.assertEqual(self.page_errors, [])
        self.assertEqual(self.failed_local_requests, [])
        self.assertTrue(all("500" in err for err in self.console_errors), f"Unexpected console errors: {self.console_errors}")

    def test_18_21_card_keyboard_enter_and_space_open_drawer_without_hijacking_child_controls(self):
        payload = {
            "updated_date": "2026-12-05",
            "listings": [
                {
                    "id": f"kb-card-{i}",
                    "score": 95 - i,
                    "title": f"Keyboard Unit {i}",
                    "address": f"{100 + i} Sanchez St, San Francisco, CA 94114",
                    "neighborhood": "Castro",
                    "neighborhood_tier": "Tier 1",
                    "price": 4000 + i * 50,
                    "beds": 2,
                    "baths": 1,
                    "lat": 37.764 + i * 0.001,
                    "lng": -122.431,
                    "images": [],
                    "urls": [{"label": "Craigslist", "url": f"https://sfbay.craigslist.org/{i}.html"}],
                }
                for i in range(1, 5)
            ],
        }
        page = self.new_page(listings_payload=payload)
        card = page.locator(".card[data-id='kb-card-1']")
        self.assertEqual(card.get_attribute("tabindex"), "0")

        # Enter on focused card opens drawer; Escape returns focus to card
        card.focus()
        page.keyboard.press("Enter")
        self.assertFalse(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => state.drawerId"), "kb-card-1")
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "drawer-close")
        page.keyboard.press("Escape")
        self.assertTrue(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => document.activeElement?.dataset?.id"), "kb-card-1")

        # Space on focused card opens drawer without scrolling feed-pane
        scroll_before = page.evaluate("() => document.querySelector('.feed-pane')?.scrollTop || 0")
        page.keyboard.press(" ")
        self.assertFalse(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => state.drawerId"), "kb-card-1")
        scroll_after = page.evaluate("() => document.querySelector('.feed-pane')?.scrollTop || 0")
        self.assertEqual(scroll_after, scroll_before)
        page.keyboard.press("Escape")
        self.assertTrue(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))

        # Space / Enter on nested save button toggles save WITHOUT opening drawer
        save_btn = card.locator("button[data-action='save']")
        save_btn.focus()
        page.keyboard.press(" ")
        self.assertEqual(save_btn.get_attribute("aria-pressed"), "true")
        self.assertTrue(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertIsNone(page.evaluate("() => state.drawerId"))

        save_btn.focus()
        page.keyboard.press("Enter")
        self.assertEqual(save_btn.get_attribute("aria-pressed"), "false")
        self.assertTrue(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.assertIsNone(page.evaluate("() => state.drawerId"))
        self.assert_clean_runtime()

    def test_18_22_xss_image_schemes_filtered_and_malformed_numbers_no_nan(self):
        data_png = "data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")
        payload = {
            "updated_date": "2026-12-05",
            "listings": [
                {
                    "id": "xss-nan-guard",
                    "score": "oops",
                    "status": "PRICE_DROP",
                    "price_drop_amount": "bad",
                    "sqft": "TBD",
                    "title": "Sanitized Listing",
                    "address": "415 Steiner St, San Francisco, CA 94117",
                    "neighborhood": "Lower Haight",
                    "neighborhood_tier": "Tier 1",
                    "price": 4150,
                    "beds": 2,
                    "baths": 1,
                    "lat": 37.772,
                    "lng": -122.432,
                    "images": [
                        "javascript:alert(1)",
                        "java\tscript:alert(2)",
                        "data:image/svg+xml;base64,PHN2Zz4=",
                        "//evil.example.com/leak.jpg",
                        "   ",
                        data_png,
                    ],
                    "urls": [{"label": "Craigslist", "url": "https://sfbay.craigslist.org/xss.html"}],
                }
            ],
        }
        page = self.new_page(listings_payload=payload)
        card = page.locator(".card[data-id='xss-nan-guard']")
        self.assertEqual(card.count(), 1)
        imgs = card.locator("img")
        self.assertEqual(imgs.count(), 1)
        self.assertEqual(imgs.first.get_attribute("src"), data_png)

        card_text = card.inner_text()
        self.assertNotIn("NaN", card_text)
        self.assertNotIn(" sf", card_text)

        card.click()
        drawer_text = page.locator("#detail-drawer").inner_text()
        self.assertNotIn("NaN", drawer_text)
        self.assertNotIn("sq ft", drawer_text)
        self.assertIn("Match --/100", drawer_text)
        self.assertEqual(page.locator("#drawer-body .gallery-strip img").count(), 0)
        self.assertEqual(page.locator("#drawer-main-img").get_attribute("src"), data_png)
        self.assert_clean_runtime()

    def test_18_23_filters_popover_focus_restores_on_escape_and_done_without_stealing_outside_click(self):
        page = self.new_page()
        filters_btn = page.locator("#filters-btn")
        popover = page.locator("#filters-popover")

        # 1. Close via #close-filters-btn while focus is inside -> restores focus to #filters-btn
        filters_btn.click()
        self.assertFalse(popover.evaluate("el => el.classList.contains('hidden')"))
        done_btn = page.locator("#close-filters-btn")
        done_btn.click()
        self.assertTrue(popover.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "filters-btn")

        # 2. Close via Escape while focus is inside -> restores focus to #filters-btn
        filters_btn.click()
        page.locator("#tier-select").focus()
        page.keyboard.press("Escape")
        self.assertTrue(popover.evaluate("el => el.classList.contains('hidden')"))
        self.assertEqual(page.evaluate("() => document.activeElement?.id"), "filters-btn")

        # 3. Click outside on another control -> closes popover WITHOUT stealing focus back to #filters-btn
        filters_btn.click()
        page.locator("#search-input").focus()
        page.locator("#map").click(position={"x": 20, "y": 20})
        self.assertTrue(popover.evaluate("el => el.classList.contains('hidden')"))
        self.assertNotEqual(page.evaluate("() => document.activeElement?.id"), "filters-btn")
        self.assert_clean_runtime()

    def test_18_24_href_and_backslash_photo_url_sanitized(self):
        data_png = "data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")
        payload = {
            "updated_date": "2026-12-05",
            "listings": [
                {
                    "id": "url-sink-guard",
                    "score": 91,
                    "title": "URL Sink Hardening",
                    "address": "417 Steiner St, San Francisco, CA 94117",
                    "neighborhood": "Lower Haight",
                    "neighborhood_tier": "Tier 1",
                    "price": 4200,
                    "beds": 2,
                    "baths": 1,
                    "lat": 37.7725,
                    "lng": -122.4325,
                    "images": [
                        "/\\evil.example.com/slash-backslash.jpg",
                        "\\\\evil.example.com\\unc.jpg",
                        "https://",
                        "https:///nohost.jpg",
                        data_png,
                    ],
                    "urls": [
                        {"label": "BadCtrl", "url": "java\tscript:alert(1)"},
                        {"label": "BareScheme", "url": "https://"},
                        {"label": "TripleSlash", "url": "https:///evil.com"},
                        {"label": "Craigslist", "url": "https://sfbay.craigslist.org/valid.html"},
                    ],
                }
            ],
        }
        page = self.new_page(listings_payload=payload)
        card = page.locator(".card[data-id='url-sink-guard']")
        self.assertEqual(card.count(), 1)
        imgs = card.locator("img")
        self.assertEqual(imgs.count(), 1)
        self.assertEqual(imgs.first.get_attribute("src"), data_png)

        card_hrefs = card.locator("a").evaluate_all("els => els.map(e => e.getAttribute('href'))")
        self.assertEqual(card_hrefs, ["https://sfbay.craigslist.org/valid.html"])

        card.click()
        drawer_hrefs = page.locator("#drawer-body .drawer-cta-row a").evaluate_all(
            "els => els.map(e => e.getAttribute('href'))"
        )
        self.assertEqual(drawer_hrefs, ["https://sfbay.craigslist.org/valid.html"])
        direct_checks = page.evaluate(
            """() => ({
                ctrlHref: safeHref("java\\tscript:alert(1)"),
                bareHref: safeHref("https://"),
                tripleHref: safeHref("https:///evil.com"),
                okHref: safeHref("https://sfbay.craigslist.org/valid.html"),
                slashBackPhoto: safePhotoSrc("/\\\\evil.example.com/a.jpg"),
                uncPhoto: safePhotoSrc("\\\\\\\\evil.example.com\\\\b.jpg"),
                barePhoto: safePhotoSrc("https://"),
            })"""
        )
        self.assertEqual(direct_checks["ctrlHref"], "#")
        self.assertEqual(direct_checks["bareHref"], "#")
        self.assertEqual(direct_checks["tripleHref"], "#")
        self.assertEqual(direct_checks["okHref"], "https://sfbay.craigslist.org/valid.html")
        self.assertEqual(direct_checks["slashBackPhoto"], "")
        self.assertEqual(direct_checks["uncPhoto"], "")
        self.assertEqual(direct_checks["barePhoto"], "")
        self.assertEqual(page.locator("#drawer-main-img").get_attribute("src"), data_png)
        self.assertEqual(page.locator("#drawer-body .gallery-strip img").count(), 0)
        self.assert_clean_runtime()

    def test_21_01_not_seen_survives_id_rename_without_legacy_and_remote_saved_price_drop(self):
        # 1. User views a card with a unit-unique PM URL plus a shared building container URL
        #    When canonical id later mutates AND old id drops from legacy_ids, it MUST remain seen
        #    while a sibling unit sharing only the building URL MUST stay unseen.
        initial_payload = {
            "updated_date": "2026-12-09",
            "listings": [
                {
                    "id": "addr:950 franklin st #76",
                    "dedup_key": "addr:950 franklin st #76",
                    "legacy_ids": [],
                    "status": "ALREADY_SEEN",
                    "is_new_today": False,
                    "score": 85,
                    "title": "950 Franklin St #76",
                    "address": "950 Franklin St #76, San Francisco, CA 94109",
                    "neighborhood": "Cathedral Hill",
                    "neighborhood_tier": "Tier 1",
                    "price": 4440,
                    "beds": 1,
                    "baths": 1,
                    "images": ["https://img.test/f76.jpg"],
                    "lat": 37.7830,
                    "lng": -122.4225,
                    "urls": [
                        {"source": "Brick + Timber", "url": "https://rentbt.com/listing/950-franklin-street-unit-76"},
                        {"source": "Rent.com", "url": "https://www.rent.com/apartment/950-franklin-street-san-francisco-ca-lc5919182"},
                    ],
                },
                {
                    "id": "addr:950 franklin st #59",
                    "dedup_key": "addr:950 franklin st #59",
                    "legacy_ids": [],
                    "status": "ALREADY_SEEN",
                    "is_new_today": False,
                    "score": 82,
                    "title": "950 Franklin St #59",
                    "address": "950 Franklin St #59, San Francisco, CA 94109",
                    "neighborhood": "Cathedral Hill",
                    "neighborhood_tier": "Tier 1",
                    "price": 4300,
                    "beds": 1,
                    "baths": 1,
                    "images": ["https://img.test/f59.jpg"],
                    "lat": 37.7831,
                    "lng": -122.4226,
                    "urls": [
                        {"source": "Brick + Timber", "url": "https://rentbt.com/listing/950-franklin-street-unit-59"},
                        {"source": "Rent.com", "url": "https://www.rent.com/apartment/950-franklin-street-san-francisco-ca-lc5919182"},
                    ],
                },
                {
                    "id": "addr:2185 hayes st #5",
                    "dedup_key": "addr:2185 hayes st #5",
                    "legacy_ids": [],
                    "status": "PRICE_DROP",
                    "price_drop_amount": 300,
                    "is_new_today": True,
                    "score": 90,
                    "title": "2185 Hayes St #5",
                    "address": "2185 Hayes St #5, San Francisco, CA 94117",
                    "neighborhood": "NoPa",
                    "neighborhood_tier": "Tier 1",
                    "price": 4495,
                    "beds": 1,
                    "baths": 1,
                    "images": ["https://img.test/h5.jpg"],
                    "lat": 37.7730,
                    "lng": -122.4520,
                    "urls": [{"source": "Zillow", "url": "https://www.zillow.com/homedetails/2185-Hayes-St-5/12345_zpid/"}],
                },
            ],
        }
        # 2185 Hayes St #5 was already saved remotely (e.g. phone / partner) while already at its dropped price
        page = self.new_page(
            initial_textdb={"saved": ["addr:2185 hayes st #5"], "hidden": [], "updated_at": 2000},
            listings_payload=initial_payload,
        )
        self.wait_until(
            lambda: page.locator("#starred-count").text_content().strip() == "(1)",
            timeout=3.0,
        )
        # Click #76 to mark viewed
        page.locator(".card[data-id='addr:950 franklin st #76']").click()
        page.locator("#drawer-close").click()
        # Switch to Not seen: #76 is viewed, #5 is already saved remotely -> ONLY #59 remains unseen
        page.locator("#unseen-only-btn").click()
        self.assertEqual(self.card_ids(page), ["addr:950 franklin st #59"])

        # Simulate a later publish where #76 gets renamed to bare addr:950 franklin st AND drops #76 from legacy_ids
        renamed_payload = json.loads(json.dumps(initial_payload))
        renamed_payload["listings"][0]["id"] = "addr:950 franklin st"
        renamed_payload["listings"][0]["dedup_key"] = "addr:950 franklin st"
        renamed_payload["listings"][0]["legacy_ids"] = []
        self.listings_override = json.dumps(renamed_payload)
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        self.wait_until(lambda: page.locator("#starred-count").text_content().strip() == "(1)", timeout=3.0)
        page.locator("#unseen-only-btn").click()
        # Renamed #76 stays seen via unit-unique rentbt URL; #59 stays unseen; saved #5 stays seen
        self.assertEqual(self.card_ids(page), ["addr:950 franklin st #59"])
        # Backfilled new id into localStorage so future URL changes also stay seen
        viewed_ls = json.loads(page.evaluate("() => localStorage.getItem('sf_housing_viewed_v1')"))
        self.assertIn("addr:950 franklin st", viewed_ls)

        # If #5 later drops further ($4,495 -> $4,295), it MUST resurface in Not seen!
        dropped_again = json.loads(json.dumps(renamed_payload))
        dropped_again["listings"][2]["price"] = 4295
        dropped_again["listings"][2]["price_drop_amount"] = 200
        self.listings_override = json.dumps(dropped_again)
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        self.wait_until(lambda: page.locator("#starred-count").text_content().strip() == "(1)", timeout=3.0)
        page.locator("#unseen-only-btn").click()
        self.assertEqual(set(self.card_ids(page)), {"addr:950 franklin st #59", "addr:2185 hayes st #5"})
        self.assert_clean_runtime()

    # =========================================================================
    # ITERATION 19: Mobile List Default & 1x1 Scroll-Past Seen State
    # =========================================================================

    def test_19_01_mobile_defaults_to_list_hides_split_and_toggles_full_height_map(self):
        page = self.new_page(viewport={"width": 390, "height": 844})
        ws = page.locator("#workspace")
        split_btn = page.locator("#view-toggle button[data-view='split']")
        list_btn = page.locator("#view-toggle button[data-view='list']")
        map_btn = page.locator("#view-toggle button[data-view='map']")

        # Mobile boots directly into 1x1 list view with map hidden and Split hidden
        self.assertTrue(ws.evaluate("el => el.classList.contains('view-list')"))
        self.assertFalse(page.locator(".map-pane").is_visible())
        self.assertTrue(page.locator(".feed-pane").is_visible())
        self.assertFalse(split_btn.is_visible())
        self.assertTrue(list_btn.is_visible())
        self.assertTrue(map_btn.is_visible())
        self.assertTrue(list_btn.evaluate("el => el.classList.contains('active')"))

        cols = page.evaluate(
            "() => getComputedStyle(document.getElementById('cards-grid')).gridTemplateColumns.trim().split(/\\s+/).length"
        )
        self.assertEqual(cols, 1)

        # Switch to Map -> map fills workspace height, feed hidden, Leaflet size synced
        map_btn.click()
        self.assertTrue(ws.evaluate("el => el.classList.contains('view-map')"))
        self.assertFalse(page.locator(".feed-pane").is_visible())
        self.assertTrue(page.locator(".map-pane").is_visible())
        self.wait_until(
            lambda: page.evaluate(
                "() => { const el = document.getElementById('map'); const sz = map.getSize(); return el.clientHeight > 600 && sz.x === el.clientWidth && sz.y === el.clientHeight; }"
            ),
            timeout=3.0,
        )
        map_metrics = page.evaluate(
            """() => {
              const ws = document.getElementById('workspace').getBoundingClientRect();
              const mp = document.querySelector('.map-pane').getBoundingClientRect();
              return { wsH: ws.height, mpH: mp.height, pins: document.querySelectorAll('.sf-pin, .sf-cluster').length };
            }"""
        )
        self.assertAlmostEqual(map_metrics["mpH"], map_metrics["wsH"], delta=2.0)
        self.assertGreater(map_metrics["pins"], 0)

        # Switch back to List -> list restored cleanly, map hidden
        list_btn.click()
        self.assertTrue(ws.evaluate("el => el.classList.contains('view-list')"))
        self.assertTrue(page.locator(".feed-pane").is_visible())
        self.assertFalse(page.locator(".map-pane").is_visible())
        self.assert_clean_runtime()

    def test_19_02_desktop_defaults_to_split_and_resizing_to_mobile_switches_to_list(self):
        page = self.new_page(viewport={"width": 1440, "height": 900})
        ws = page.locator("#workspace")
        split_btn = page.locator("#view-toggle button[data-view='split']")

        self.assertTrue(ws.evaluate("el => el.classList.contains('view-split')"))
        self.assertTrue(split_btn.is_visible())
        self.assertTrue(split_btn.evaluate("el => el.classList.contains('active')"))
        self.assertTrue(page.locator(".feed-pane").is_visible())
        self.assertTrue(page.locator(".map-pane").is_visible())

        # Resize into mobile <= 860px while in split -> switches cleanly to list with map hidden
        page.set_viewport_size({"width": 390, "height": 844})
        self.wait_until(lambda: ws.evaluate("el => el.classList.contains('view-list')"), timeout=3.0)
        self.assertFalse(page.locator(".map-pane").is_visible())
        self.assertFalse(split_btn.is_visible())
        self.assertTrue(
            page.locator("#view-toggle button[data-view='list']").evaluate("el => el.classList.contains('active')")
        )
        self.assert_clean_runtime()

    def test_19_03_single_column_scroll_past_marks_viewed_deferred_until_reload(self):
        page = self.new_page(viewport={"width": 390, "height": 844})
        # Turn on Not seen filter
        page.locator("#unseen-only-btn").click()
        initial_ids = self.card_ids(page)
        self.assertEqual(len(initial_ids), 10)
        self.assertEqual(page.locator("#unseen-only-count").text_content().strip(), "(10)")

        # Let initial IntersectionObserver deliver initial visibility for top cards
        self.wait_animation_frames(page, 4)
        self.wait_until(
            lambda: page.evaluate("() => scrollSeenVisibleIds.has(state.filtered[0].id)"),
            timeout=3.0,
        )
        first_id = initial_ids[0]
        second_id = initial_ids[1]

        # At scrollTop = 0, nothing has been marked viewed yet
        self.assertEqual(
            json.loads(page.evaluate("() => localStorage.getItem('sf_housing_viewed_v1') || '[]'")),
            [],
        )

        # Scroll down smoothly past first card so it exits above top of .feed-pane
        page.evaluate(
            """() => {
              const fp = document.querySelector('.feed-pane');
              const card0 = document.querySelectorAll('.card[data-id]')[0];
              const card1 = document.querySelectorAll('.card[data-id]')[1];
              const fpRect = fp.getBoundingClientRect();
              const c0Rect = card0.getBoundingClientRect();
              // Scroll just past card 0 (while card 1 is still in view)
              fp.scrollTop = Math.ceil(c0Rect.bottom - fpRect.top + 24);
              void card1;
            }"""
        )
        self.wait_until(
            lambda: first_id in json.loads(page.evaluate("() => localStorage.getItem('sf_housing_viewed_v1') || '[]'")),
            timeout=3.0,
        )

        # First card is persisted to localStorage, added to sessionScrollSeenIds,
        # header Not seen badge ticks down, AND card stays visible in Not seen feed during this session!
        state_mid = page.evaluate(
            """() => ({
              viewedLs: JSON.parse(localStorage.getItem('sf_housing_viewed_v1') || '[]'),
              sessionScrollSeen: Array.from(state.sessionScrollSeenIds),
              badge: document.getElementById('unseen-only-count').textContent.trim(),
            })"""
        )
        self.assertIn(first_id, state_mid["viewedLs"])
        self.assertIn(first_id, state_mid["sessionScrollSeen"])
        self.assertNotIn(second_id, state_mid["viewedLs"])
        self.assertEqual(state_mid["badge"], "(9)")
        self.assertIn(first_id, self.card_ids(page))
        self.assertEqual(len(self.card_ids(page)), 10)

        # Calling applyFilters(false) (e.g. from 20s pullSharedState poll) must NOT yank the card mid-session
        page.evaluate("() => applyFilters(false)")
        self.assertIn(first_id, self.card_ids(page))
        self.assertEqual(len(self.card_ids(page)), 10)

        # Hard refresh / page reload clears sessionScrollSeenIds -> Not seen now excludes scroll-seen card!
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        self.assertEqual(page.locator("#unseen-only-count").text_content().strip(), "(9)")
        page.locator("#unseen-only-btn").click()
        reloaded_unseen_ids = self.card_ids(page)
        self.assertNotIn(first_id, reloaded_unseen_ids)
        self.assertIn(second_id, reloaded_unseen_ids)
        self.assertEqual(len(reloaded_unseen_ids), 9)
        self.assert_clean_runtime()

    def test_19_04_multi_column_desktop_scroll_marks_viewed_deferred_until_reload(self):
        page = self.new_page(viewport={"width": 1440, "height": 700})
        cols = page.evaluate(
            "() => getComputedStyle(document.getElementById('cards-grid')).gridTemplateColumns.trim().split(/\\s+/).length"
        )
        self.assertGreaterEqual(cols, 2)
        page.locator("#unseen-only-btn").click()
        initial_ids = self.card_ids(page)
        self.assertEqual(len(initial_ids), 10)
        self.wait_animation_frames(page, 4)

        # Scroll down past the first row of cards in 2-column desktop split view
        page.evaluate(
            """() => {
              const fp = document.querySelector('.feed-pane');
              const card0 = document.querySelectorAll('.card[data-id]')[0];
              const fpRect = fp.getBoundingClientRect();
              const c0Rect = card0.getBoundingClientRect();
              fp.scrollTop = Math.ceil(c0Rect.bottom - fpRect.top + 36);
            }"""
        )
        first_id = initial_ids[0]
        second_id = initial_ids[1]
        self.wait_until(
            lambda: first_id in json.loads(page.evaluate("() => localStorage.getItem('sf_housing_viewed_v1') || '[]'"))
            and second_id in json.loads(page.evaluate("() => localStorage.getItem('sf_housing_viewed_v1') || '[]'")),
            timeout=3.0,
        )

        # Mid-session: scrolled-past top row stays visible in Not seen feed (deferred until reload)
        self.assertIn(first_id, self.card_ids(page))
        self.assertIn(second_id, self.card_ids(page))
        self.assertEqual(len(self.card_ids(page)), 10)

        # Reload: scrolled-past top row is now excluded from Not seen
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        page.locator("#unseen-only-btn").click()
        reloaded_ids = self.card_ids(page)
        self.assertNotIn(first_id, reloaded_ids)
        self.assertNotIn(second_id, reloaded_ids)
        self.assertEqual(len(reloaded_ids), 8)
        self.assert_clean_runtime()

    def test_20_01_drawer_comment_autosave_syncs_and_renders_only_when_present(self):
        page = self.new_page()
        # Zero clutter on uncommented cards
        self.assertEqual(page.locator(".card-user-note").count(), 0)

        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        note_input = page.locator("#drawer-note-input")
        self.assertEqual(note_input.count(), 1)
        self.assertEqual(note_input.input_value(), "")
        self.assertTrue(page.locator("#drawer-note-clear").evaluate("el => el.classList.contains('hidden')"))
        self.assertTrue(page.locator("#drawer-note-save").evaluate("el => el.classList.contains('hidden')"))

        # Type a comment -> Save/Clear appear, debounced autosave posts to textdb.dev and updates card in place
        note_input.fill("Love the deck - book tour for Thu")
        self.assertFalse(page.locator("#drawer-note-save").evaluate("el => el.classList.contains('hidden')"))
        self.assertFalse(page.locator("#drawer-note-clear").evaluate("el => el.classList.contains('hidden')"))

        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        self.assertEqual(
            self.textdb_posts[-1]["comments"]["fix-t1-new-1bd"]["text"],
            "Love the deck - book tour for Thu",
        )
        self.assertEqual(page.locator(".card-user-note").count(), 1)
        self.assertEqual(
            page.locator(".card[data-id='fix-t1-new-1bd'] .card-user-note").text_content().strip(),
            "Love the deck - book tour for Thu",
        )

        # Reload -> hydrates from textdb.dev onto both card and drawer
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        self.wait_until(lambda: page.locator(".card[data-id='fix-t1-new-1bd'] .card-user-note").count() == 1, timeout=3.0)
        self.assertEqual(
            page.locator(".card[data-id='fix-t1-new-1bd'] .card-user-note").text_content().strip(),
            "Love the deck - book tour for Thu",
        )
        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        self.assertEqual(page.locator("#drawer-note-input").input_value(), "Love the deck - book tour for Thu")

        # Clear note -> removes from card & textdb.dev
        posts_before = len(self.textdb_posts)
        page.locator("#drawer-note-clear").click()
        self.wait_until(lambda: len(self.textdb_posts) > posts_before, timeout=3.0)
        self.assertEqual(self.textdb_posts[-1]["comments"], {})
        self.assertEqual(page.locator(".card-user-note").count(), 0)
        self.assertEqual(page.locator("#drawer-note-input").input_value(), "")
        self.assert_clean_runtime()

    def test_20_02_comment_keyboard_isolation_and_flush_on_escape_and_step(self):
        page = self.new_page()
        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        note_input = page.locator("#drawer-note-input")
        note_input.click()
        # Typing j/k/s/h inside textarea must NOT navigate, save, or hide
        page.keyboard.type("jksh check sunny kitchen")
        self.assertEqual(page.evaluate("() => state.drawerId"), "fix-t1-new-1bd")
        self.assertFalse(page.evaluate("() => state.saved.has('fix-t1-new-1bd')"))
        self.assertFalse(page.evaluate("() => state.hidden.has('fix-t1-new-1bd')"))

        # Press Escape immediately before debounce -> flushes comment and closes drawer
        page.keyboard.press("Escape")
        self.assertTrue(page.locator("#detail-drawer").evaluate("el => el.classList.contains('hidden')"))
        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        self.assertEqual(
            self.textdb_posts[-1]["comments"]["fix-t1-new-1bd"]["text"],
            "jksh check sunny kitchen",
        )

        # Re-open, edit note, and immediately step to next listing -> flushes before switching
        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        posts_before = len(self.textdb_posts)
        page.locator("#drawer-note-input").fill("Updated before stepping")
        page.locator("#drawer-next").click()
        self.wait_until(lambda: len(self.textdb_posts) > posts_before, timeout=3.0)
        self.assertEqual(
            self.textdb_posts[-1]["comments"]["fix-t1-new-1bd"]["text"],
            "Updated before stepping",
        )
        self.assertNotEqual(page.evaluate("() => state.drawerId"), "fix-t1-new-1bd")
        self.assertEqual(page.locator("#drawer-note-input").input_value(), "")
        self.assert_clean_runtime()

    def test_20_03_comment_xss_escaped_and_searchable(self):
        page = self.new_page()
        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        payload = '<img src=x onerror="window.__xss_hit=99"><script>window.__xss_hit=100</script> roofdeck99'
        note_input = page.locator("#drawer-note-input")
        note_input.fill(payload)
        note_input.press("Control+Enter")

        self.wait_until(lambda: len(self.textdb_posts) >= 1, timeout=3.0)
        self.assertIsNone(page.evaluate("() => window.__xss_hit"))
        card_note = page.locator(".card[data-id='fix-t1-new-1bd'] .card-user-note")
        self.assertEqual(card_note.text_content().strip(), payload)
        self.assertEqual(card_note.locator("img, script, svg").count(), 0)
        self.assertEqual(page.locator("#drawer-body .drawer-section svg").count(), 0)

        # Search by comment text finds only the commented listing
        page.locator("#drawer-close").click()
        page.locator("#search-input").fill("roofdeck99")
        self.wait_until(lambda: self.card_ids(page) == ["fix-t1-new-1bd"], timeout=3.0)
        self.assert_clean_runtime()

    def test_20_04_commented_sibling_auto_expands_group(self):
        payload = {
            "updated_date": "2026-12-31",
            "listings": [
                {
                    "id": "addr:1200 valencia st #101",
                    "dedup_key": "addr:1200 valencia st #101",
                    "building_key": "1200 valencia st",
                    "status": "NEW",
                    "is_new_today": True,
                    "first_seen": "2026-12-31",
                    "score": 88,
                    "title": "1200 Valencia St #101",
                    "address": "1200 Valencia St #101, San Francisco, CA 94110",
                    "neighborhood": "Mission",
                    "neighborhood_tier": "Tier 1",
                    "price": 4100,
                    "beds": 1,
                    "baths": 1,
                    "sqft": 720,
                    "lat": 37.7535,
                    "lng": -122.4211,
                    "images": [],
                    "urls": [{"source": "RentCafe", "url": "https://example.test/1200-101"}],
                },
                {
                    "id": "addr:1200 valencia st #204",
                    "dedup_key": "addr:1200 valencia st #204",
                    "building_key": "1200 valencia st",
                    "status": "NEW",
                    "is_new_today": True,
                    "first_seen": "2026-12-31",
                    "score": 84,
                    "title": "1200 Valencia St #204",
                    "address": "1200 Valencia St #204, San Francisco, CA 94110",
                    "neighborhood": "Mission",
                    "neighborhood_tier": "Tier 1",
                    "price": 4250,
                    "beds": 1,
                    "baths": 1,
                    "sqft": 740,
                    "lat": 37.7535,
                    "lng": -122.4211,
                    "images": [],
                    "urls": [{"source": "RentCafe", "url": "https://example.test/1200-204"}],
                },
            ],
        }
        page = self.new_page(
            listings_payload=payload,
            initial_textdb={
                "saved": [],
                "hidden": [],
                "comments": {
                    "addr:1200 valencia st #204": {
                        "text": "Ask about top floor light",
                        "updated_at": 1798743500000,
                    }
                },
                "updated_at": 1798743500000,
            },
        )
        self.wait_until(
            lambda: page.locator(".card-sibling[data-id='addr:1200 valencia st #204'] .card-user-note").count() == 1,
            timeout=3.0,
        )
        self.assertEqual(
            page.locator(".card-sibling[data-id='addr:1200 valencia st #204'] .card-user-note").text_content().strip(),
            "Ask about top floor light",
        )
        self.assert_clean_runtime()

    def test_20_05_comment_offline_queue_and_poll_preserves_active_typing(self):
        page = self.new_page(
            initial_textdb={
                "saved": ["fix-t2-drop-2bd"],
                "hidden": [],
                "comments": {
                    "fix-t2-drop-2bd": {"text": "Existing remote note", "updated_at": 1700000000000}
                },
                "updated_at": 1700000000000,
            }
        )
        self.wait_until(
            lambda: page.locator(".card[data-id='fix-t2-drop-2bd'] .card-user-note").count() == 1,
            timeout=3.0,
        )

        # Go offline, add a comment on another listing
        self.textdb_status = 500
        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        page.locator("#drawer-note-input").fill("Offline note")
        page.locator("#drawer-note-save").click()
        self.wait_until(
            lambda: page.locator(".card[data-id='fix-t1-new-1bd'] .card-user-note").count() == 1,
            timeout=3.0,
        )
        self.wait_until(
            lambda: page.evaluate("() => sharedPendingOpsCount === 0 && pendingSyncOps.length === 1"),
            timeout=3.0,
        )

        # Reconnect -> merges cleanly without clobbering existing saved or remote comment
        self.textdb_status = 200
        posts_before = len(self.textdb_posts)
        page.evaluate("() => pullSharedState(false)")
        self.wait_until(lambda: len(self.textdb_posts) > posts_before, timeout=3.0)
        self.assertEqual(self.textdb_state["saved"], ["fix-t2-drop-2bd"])
        self.assertEqual(self.textdb_state["comments"]["fix-t2-drop-2bd"]["text"], "Existing remote note")
        self.assertEqual(self.textdb_state["comments"]["fix-t1-new-1bd"]["text"], "Offline note")

        # While actively typing in #drawer-note-input, background pullSharedState must NOT clobber draft
        note_input = page.locator("#drawer-note-input")
        note_input.click()
        note_input.fill("Mid-sentence typing...")
        self.textdb_state = {
            "saved": ["fix-t2-drop-2bd"],
            "hidden": [],
            "comments": {
                "fix-t2-drop-2bd": {"text": "Existing remote note", "updated_at": 1700000000000},
                "fix-t1-new-1bd": {"text": "Other device edit", "updated_at": 1799999999999},
            },
            "updated_at": 1799999999999,
        }
        page.evaluate("() => pullSharedState(false)")
        page.wait_for_timeout(120)
        self.assertEqual(note_input.input_value(), "Mid-sentence typing...")
        self.assertEqual(self.page_errors, [])
        self.assertEqual(self.failed_local_requests, [])
        self.assertTrue(all("status of 500" in e for e in self.console_errors), self.console_errors)

    def test_20_06_comment_then_hide_preserves_both_ops(self):
        page = self.new_page()
        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        page.locator("#drawer-note-input").fill("Passed - noisy street")
        # Immediately click Hide before debounce fires -> comment must flush AND hide must NOT coalesce away comment
        page.locator("#drawer-hide").click()
        self.wait_until(
            lambda: "fix-t1-new-1bd" in self.textdb_state.get("hidden", [])
            and self.textdb_state.get("comments", {}).get("fix-t1-new-1bd", {}).get("text") == "Passed - noisy street",
            timeout=3.0,
        )
        self.assert_clean_runtime()

    def test_21_02_seen_baseline_marks_all_current_seen_and_preserves_future_new_and_drops(self):
        all_ids = [item["id"] for item in self.fixture_data["listings"]]
        all_prices = {item["id"]: item["price"] for item in self.fixture_data["listings"] if item.get("price")}
        self.seen_baseline_override = {
            "version": "2026-12-31T22:05:00Z",
            "ids": all_ids,
            "prices": all_prices,
        }
        page = self.new_page()
        # Every current listing is marked seen immediately (Not seen badge hidden / 0)
        self.assertTrue(page.locator("#unseen-only-count").evaluate("el => el.classList.contains('hidden')"))

        # Later scan adds 1 brand-new listing and drops price on fix-t1-new-1bd -> BOTH surface in Not seen!
        next_payload = json.loads(json.dumps(self.fixture_data))
        next_payload["listings"][0]["price"] = next_payload["listings"][0]["price"] - 200
        next_payload["listings"][0]["status"] = "PRICE_DROP"
        next_payload["listings"][0]["price_drop_amount"] = 200
        next_payload["listings"].append(
            {
                "id": "addr:999 brand new st #1",
                "dedup_key": "addr:999 brand new st #1",
                "status": "NEW",
                "is_new_today": True,
                "first_seen": "2027-01-01",
                "score": 91,
                "title": "999 Brand New St #1",
                "address": "999 Brand New St #1, San Francisco, CA 94117",
                "neighborhood": "NoPa",
                "neighborhood_tier": "Tier 1",
                "price": 4300,
                "beds": 1,
                "baths": 1,
                "sqft": 800,
                "lat": 37.775,
                "lng": -122.442,
                "images": ["https://img.test/new.jpg"],
                "urls": [{"source": "Craigslist SF", "url": "https://example.test/999-new"}],
            }
        )
        self.listings_override = json.dumps(next_payload)
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        self.assertEqual(page.locator("#unseen-only-count").text_content().strip(), "(2)")
        page.locator("#unseen-only-btn").click()
        self.assertEqual(set(self.card_ids(page)), {next_payload["listings"][0]["id"], "addr:999 brand new st #1"})
        self.assert_clean_runtime()

    def test_21_03_focus_marker_uses_neighborhood_context_zoom(self):
        page = self.new_page()
        page.evaluate("() => map.setZoom(12, { animate: false })")
        page.locator(".card[data-id='fix-t1-new-1bd']").click()
        z_after = page.evaluate("() => map.getZoom()")
        self.assertGreaterEqual(z_after, 13.5)
        self.assertLessEqual(z_after, 15.0)
        self.assert_clean_runtime()

    def test_21_04_building_grouping_lumps_across_beds_with_one_click_expand(self):
        payload = {
            "updated_date": "2026-12-31",
            "listings": [
                {
                    "id": "addr:900 folsom st #9-147",
                    "dedup_key": "addr:900 folsom st #9-147",
                    "building_key": "addr:900 folsom st",
                    "status": "NEW",
                    "is_new_today": True,
                    "first_seen": "2026-12-31",
                    "score": 70,
                    "title": "900 Folsom St #9-147",
                    "address": "900 Folsom St #9-147, San Francisco, CA 94107",
                    "neighborhood": "SoMa",
                    "neighborhood_tier": "Tier 1",
                    "price": 4509,
                    "beds": 1,
                    "baths": 1.5,
                    "sqft": 1124,
                    "lat": 37.7805,
                    "lng": -122.4029,
                    "images": [],
                    "urls": [{"source": "Trulia SF", "url": "https://example.test/900-147"}],
                },
                {
                    "id": "addr:900 folsom st #9-163",
                    "dedup_key": "addr:900 folsom st #9-163",
                    "building_key": "addr:900 folsom st",
                    "status": "NEW",
                    "is_new_today": True,
                    "first_seen": "2026-12-31",
                    "score": 66,
                    "title": "900 Folsom St #9-163",
                    "address": "900 Folsom St #9-163, San Francisco, CA 94107",
                    "neighborhood": "SoMa",
                    "neighborhood_tier": "Tier 1",
                    "price": 5458,
                    "beds": 2,
                    "baths": 1.5,
                    "sqft": 940,
                    "lat": 37.7805,
                    "lng": -122.4029,
                    "images": [],
                    "urls": [{"source": "Trulia SF", "url": "https://example.test/900-163"}],
                },
            ],
        }
        page = self.new_page(listings_payload=payload)
        # 1bd and 2bd at 900 Folsom St lump into ONE feed group with a mixed-bed toggle
        self.assertEqual(page.locator(".card-group").count(), 1)
        self.assertEqual(page.locator(".card").count(), 1)
        toggle_txt = page.locator(".sibling-toggle-label").text_content().strip()
        self.assertIn("+ 1 more unit at 900 Folsom St", toggle_txt)
        self.assertIn("1-2 bd", toggle_txt)
        # Clicking reveals the 2bd unit right below
        page.locator(".sibling-toggle").click()
        self.assertEqual(page.locator(".card").count(), 2)
        self.assertEqual(page.locator(".card-sibling[data-id='addr:900 folsom st #9-163']").count(), 1)
        self.assert_clean_runtime()

    def test_21_05_drawer_next_skips_collapsed_building_siblings(self):
        payload = {
            "updated_date": "2027-01-01",
            "listings": [
                {
                    "id": "addr:975 bryant st #227",
                    "dedup_key": "addr:975 bryant st #227",
                    "building_key": "addr:975 bryant st",
                    "status": "NEW",
                    "is_new_today": True,
                    "first_seen": "2027-01-01",
                    "score": 80,
                    "title": "975 Bryant St #227",
                    "address": "975 Bryant St #227, San Francisco, CA",
                    "neighborhood": "SoMa",
                    "neighborhood_tier": "Tier 1",
                    "price": 4519,
                    "beds": 1,
                    "baths": 1,
                    "sqft": 720,
                    "lat": 37.773,
                    "lng": -122.406,
                    "images": [],
                    "urls": [{"source": "Trulia SF", "url": "https://example.test/975-227"}],
                },
                {
                    "id": "addr:975 bryant st #427",
                    "dedup_key": "addr:975 bryant st #427",
                    "building_key": "addr:975 bryant st",
                    "status": "NEW",
                    "is_new_today": True,
                    "first_seen": "2027-01-01",
                    "score": 78,
                    "title": "975 Bryant St #427",
                    "address": "975 Bryant St #427, San Francisco, CA",
                    "neighborhood": "SoMa",
                    "neighborhood_tier": "Tier 1",
                    "price": 4636,
                    "beds": 1,
                    "baths": 1,
                    "sqft": 720,
                    "lat": 37.773,
                    "lng": -122.406,
                    "images": [],
                    "urls": [{"source": "Trulia SF", "url": "https://example.test/975-427"}],
                },
                {
                    "id": "addr:1121 bush st #12",
                    "dedup_key": "addr:1121 bush st #12",
                    "building_key": "addr:1121 bush st",
                    "status": "NEW",
                    "is_new_today": True,
                    "first_seen": "2027-01-01",
                    "score": 75,
                    "title": "1121 Bush St #12",
                    "address": "1121 Bush St #12, San Francisco, CA",
                    "neighborhood": "Nob Hill",
                    "neighborhood_tier": "Tier 1",
                    "price": 3995,
                    "beds": 1,
                    "baths": 1,
                    "sqft": 700,
                    "lat": 37.789,
                    "lng": -122.416,
                    "images": [],
                    "urls": [{"source": "Trulia SF", "url": "https://example.test/1121-12"}],
                },
            ],
        }
        page = self.new_page(listings_payload=payload)
        page.locator(".card[data-id='addr:975 bryant st #227']").click()
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "1 / 2")
        # Pressing Next skips collapsed sibling #427 and lands straight on 1121 Bush St #12
        page.locator("#drawer-next").click()
        self.assertEqual(page.evaluate("() => state.drawerId"), "addr:1121 bush st #12")
        self.assertEqual(page.locator("#drawer-pos").text_content().strip(), "2 / 2")
        self.assert_clean_runtime()

    def test_21_06_scroll_past_collapsed_building_marks_all_siblings_seen(self):
        listings = [
            {
                "id": "addr:975 bryant st #227",
                "dedup_key": "addr:975 bryant st #227",
                "building_key": "addr:975 bryant st",
                "status": "NEW",
                "is_new_today": True,
                "first_seen": "2027-01-01",
                "score": 95,
                "title": "975 Bryant St #227",
                "address": "975 Bryant St #227, San Francisco, CA",
                "neighborhood": "SoMa",
                "neighborhood_tier": "Tier 1",
                "price": 4519,
                "beds": 1,
                "baths": 1,
                "sqft": 720,
                "lat": 37.773,
                "lng": -122.406,
                "images": [],
                "urls": [{"source": "Trulia SF", "url": "https://example.test/975-227"}],
            },
            {
                "id": "addr:975 bryant st #427",
                "dedup_key": "addr:975 bryant st #427",
                "building_key": "addr:975 bryant st",
                "status": "NEW",
                "is_new_today": True,
                "first_seen": "2027-01-01",
                "score": 94,
                "title": "975 Bryant St #427",
                "address": "975 Bryant St #427, San Francisco, CA",
                "neighborhood": "SoMa",
                "neighborhood_tier": "Tier 1",
                "price": 4636,
                "beds": 1,
                "baths": 1,
                "sqft": 720,
                "lat": 37.773,
                "lng": -122.406,
                "images": [],
                "urls": [{"source": "Trulia SF", "url": "https://example.test/975-427"}],
            },
        ]
        for idx in range(1, 10):
            listings.append(
                {
                    "id": f"addr:{100 + idx} pine st #1",
                    "dedup_key": f"addr:{100 + idx} pine st #1",
                    "building_key": f"addr:{100 + idx} pine st",
                    "status": "NEW",
                    "is_new_today": True,
                    "first_seen": "2027-01-01",
                    "score": 90 - idx,
                    "title": f"{100 + idx} Pine St #1",
                    "address": f"{100 + idx} Pine St #1, San Francisco, CA",
                    "neighborhood": "Nob Hill",
                    "neighborhood_tier": "Tier 1",
                    "price": 4000,
                    "beds": 1,
                    "baths": 1,
                    "sqft": 750,
                    "lat": 37.79,
                    "lng": -122.41,
                    "images": [],
                    "urls": [{"source": "Trulia SF", "url": f"https://example.test/pine-{idx}"}],
                }
            )
        page = self.new_page(listings_payload={"updated_date": "2027-01-01", "listings": listings})
        page.evaluate("() => { const fp = document.querySelector('.feed-pane'); fp.scrollTop = 900; fp.dispatchEvent(new Event('scroll')); }")
        self.wait_until(
            lambda: page.evaluate("() => state.viewed.has('addr:975 bryant st #227') && state.viewed.has('addr:975 bryant st #427')"),
            timeout=3.0,
        )
        # Reload -> both collapsed units stay seen so 975 Bryant does NOT pop back up in Not seen
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('result-summary').textContent !== 'Loading...'")
        page.locator("#unseen-only-btn").click()
        ids_unseen = set(self.card_ids(page))
        self.assertNotIn("addr:975 bryant st #227", ids_unseen)
        self.assertNotIn("addr:975 bryant st #427", ids_unseen)
        self.assert_clean_runtime()


if __name__ == "__main__":
    unittest.main(verbosity=2)
