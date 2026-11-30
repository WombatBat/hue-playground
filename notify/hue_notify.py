"""
Hue Notify - flashes your Hue lights when Discord or Claude want your attention.

Two ways events come in:
  1. Windows notifications (toasts) from Discord and the Claude app are watched
     and matched against the "rules" in hue-notify.json.
  2. Anything can ping http://127.0.0.1:<port>/flash/<event>  (used by the
     Claude Code hooks, see README.md).

Create hue-notify.json with the Alerts tab of Hue Playground
(https://wombatbat.github.io/hue-playground/) and put it next to this file.

Usage:
  python hue_notify.py                 run (Ctrl+C to quit)
  python hue_notify.py --verbose       also print every notification seen (to tune keywords)
  python hue_notify.py --test discord  flash one event and exit
  python hue_notify.py --autostart     start silently with Windows (run again with --no-autostart to undo)
"""

import argparse
import asyncio
import json
import os
import queue
import re
import ssl
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "hue-notify.json")
DEDUPE_SECONDS = 4.0  # same event from a hook and a toast within this window flashes once

VERBOSE = False


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- config

def load_config():
    if not os.path.exists(CONFIG_PATH):
        sys.exit(f"Missing {CONFIG_PATH}\nOpen Hue Playground -> Alerts tab -> 'Download helper config' and save it next to this script.")
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.setdefault("port", 7843)
    cfg.setdefault("target", {"group": "0"})
    cfg.setdefault("flash", {})
    cfg["flash"].setdefault("count", 2)
    cfg["flash"].setdefault("on_ms", 350)
    cfg["flash"].setdefault("off_ms", 250)
    cfg["flash"].setdefault("brightness", 254)
    cfg.setdefault("events", {})
    cfg.setdefault("rules", [])
    return cfg


# ---------------------------------------------------------------- colour

def hex_to_xy(hex_color):
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    lin = lambda c: ((c + 0.055) / 1.055) ** 2.4 if c > 0.04045 else c / 12.92
    r, g, b = lin(r), lin(g), lin(b)
    X = r * 0.664511 + g * 0.154324 + b * 0.162028
    Y = r * 0.283881 + g * 0.668433 + b * 0.047685
    Z = r * 0.000088 + g * 0.072310 + b * 0.986039
    s = X + Y + Z
    if s == 0:
        return [0.3227, 0.329]
    return [round(X / s, 4), round(Y / s, 4)]  # the bridge clamps to each lamp's gamut


# ---------------------------------------------------------------- bridge

class Bridge:
    def __init__(self, ip, user):
        self.ip, self.user = ip, user
        self.scheme = "http"
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE  # the bridge uses a self-signed certificate

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        for attempt in range(2):
            url = f"{self.scheme}://{self.ip}/api/{self.user}{path}"
            req = urllib.request.Request(url, data=data, method=method)
            try:
                with urllib.request.urlopen(req, timeout=4, context=self.ctx if self.scheme == "https" else None) as r:
                    return json.loads(r.read().decode())
            except OSError:
                if attempt == 0:
                    self.scheme = "https" if self.scheme == "http" else "http"
                    continue
                raise

    def put(self, path, body):
        res = self.call("PUT", path, body)
        if isinstance(res, list):
            for r in res:
                err = isinstance(r, dict) and r.get("error")
                if err and err.get("type") not in (201, 6, 7):  # 201 device off, 6/7 unsupported param (white lamps)
                    log("Bridge:", err.get("description"))
        return res


class Flasher:
    def __init__(self, cfg):
        self.cfg = cfg
        b = cfg["bridge"]
        self.bridge = Bridge(b["ip"], b["user"])
        self.q = queue.Queue(maxsize=5)
        self.last = {}
        self.lock = threading.Lock()
        threading.Thread(target=self._worker, daemon=True).start()

    def request(self, event, source=""):
        ev = self.cfg["events"].get(event)
        if not ev:
            log(f"Unknown event '{event}' ({source})")
            return False
        if not ev.get("enabled", True):
            log(f"{event} is switched off ({source})")
            return True
        with self.lock:
            now = time.monotonic()
            if now - self.last.get(event, -99) < DEDUPE_SECONDS:
                if VERBOSE:
                    log(f"{event} ignored (duplicate, {source})")
                return True
            self.last[event] = now
        log(f"Flash: {ev.get('name', event)} ({source})")
        try:
            self.q.put_nowait(event)
        except queue.Full:
            pass
        return True

    def _worker(self):
        while True:
            event = self.q.get()
            try:
                self.flash(self.cfg["events"][event])
            except Exception as e:  # noqa: BLE001 - keep the helper alive
                log("Flash failed:", e)
            time.sleep(0.3)

    def _target_lights(self, all_lights):
        t = self.cfg["target"]
        if "lights" in t:
            return [i for i in map(str, t["lights"]) if i in all_lights]
        gid = str(t.get("group", "0"))
        if gid == "0":
            return list(all_lights)
        g = self.bridge.call("GET", f"/groups/{gid}")
        return [i for i in g.get("lights", []) if i in all_lights]

    def _send(self, ids, body):
        t = self.cfg["target"]
        if "lights" not in t:
            self.bridge.put(f"/groups/{t.get('group', '0')}/action", body)
            return
        threads = [threading.Thread(target=self.bridge.put, args=(f"/lights/{i}/state", body)) for i in ids]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

    def flash(self, ev):
        f = self.cfg["flash"]
        all_lights = self.bridge.call("GET", "/lights")
        if not isinstance(all_lights, dict):
            raise RuntimeError(f"bridge said {all_lights}")
        ids = self._target_lights(all_lights)
        if not ids:
            raise RuntimeError("no target lights found")
        snap = {i: dict(all_lights[i].get("state", {})) for i in ids}

        on = {"on": True, "bri": int(f["brightness"]), "xy": hex_to_xy(ev["color"]), "transitiontime": 0}
        off = {"on": False, "transitiontime": 0}
        for n in range(int(f["count"])):
            self._send(ids, on)
            time.sleep(f["on_ms"] / 1000)
            self._send(ids, off)
            time.sleep(f["off_ms"] / 1000)

        # put every light back the way it was
        for i, s in snap.items():
            if not s.get("on"):
                continue  # already off after the last flash
            body = {"on": True, "transitiontime": 2}
            if "bri" in s:
                body["bri"] = s["bri"]
            mode = s.get("colormode")
            if mode == "xy" and "xy" in s:
                body["xy"] = s["xy"]
            elif mode == "ct" and "ct" in s:
                body["ct"] = s["ct"]
            elif mode == "hs" and "hue" in s:
                body["hue"], body["sat"] = s["hue"], s.get("sat", 254)
            self.bridge.put(f"/lights/{i}/state", body)
            time.sleep(0.1)  # stay under ~10 commands/s


# ---------------------------------------------------------------- matching

def match_rule(rules, app, text):
    a, t = app.lower(), text.lower()
    for r in rules:
        if r.get("app", "").lower() not in a:
            continue
        kws = [k.strip().lower() for k in r.get("keywords", []) if k.strip()]
        if kws and not any(re.search(r"\b" + re.escape(k), t) for k in kws):
            continue
        return r["event"]
    return None


# ---------------------------------------------------------------- local endpoint (for Claude Code hooks)

def serve(flasher, port):
    class H(BaseHTTPRequestHandler):
        def _go(self):
            m = re.fullmatch(r"/flash/([\w.-]+)/?", self.path.split("?")[0])
            ok = bool(m) and flasher.request(m.group(1), "hook")
            self.send_response(200 if ok else 404)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok\n" if ok else b"unknown event\n")

        do_GET = do_POST = _go

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"Listening for hooks on http://127.0.0.1:{port}/flash/<event>")


# ---------------------------------------------------------------- Windows notification watcher

def import_winrt():
    try:  # current pywinrt packages
        from winrt.windows.ui.notifications.management import UserNotificationListener, UserNotificationListenerAccessStatus
        from winrt.windows.ui.notifications import NotificationKinds, KnownNotificationBindings
        import winrt.windows.foundation.collections  # noqa: F401  (needed to iterate results)
        import winrt.windows.applicationmodel  # noqa: F401  (app names)
        return UserNotificationListener, UserNotificationListenerAccessStatus, NotificationKinds, KnownNotificationBindings
    except ImportError:
        pass
    from winsdk.windows.ui.notifications.management import UserNotificationListener, UserNotificationListenerAccessStatus  # older package
    from winsdk.windows.ui.notifications import NotificationKinds, KnownNotificationBindings
    return UserNotificationListener, UserNotificationListenerAccessStatus, NotificationKinds, KnownNotificationBindings


def describe(n, KnownNotificationBindings):
    try:
        app = n.app_info.display_info.display_name
    except Exception:  # noqa: BLE001
        app = "?"
    texts = []
    try:
        binding = n.notification.visual.get_binding(KnownNotificationBindings.toast_generic)
        if binding is not None:
            texts = [t.text for t in binding.get_text_elements()]
    except Exception:  # noqa: BLE001
        pass
    return app, " | ".join(t for t in texts if t)


async def watch_toasts(flasher, rules):
    try:
        Listener, Access, Kinds, Bindings = import_winrt()
    except ImportError:
        log("Windows notification watching is OFF: run  pip install -r requirements.txt  (hooks still work).")
        return
    listener = Listener.current
    try:
        status = await listener.request_access_async()
    except Exception:  # noqa: BLE001 - not allowed from some desktop processes
        status = listener.get_access_status()
    if status != Access.ALLOWED:
        log("Windows won't share notifications. Turn on Settings > Privacy & security > Notifications >"
            " 'Let apps access your notifications', then restart this helper.")
        return

    seen = set()
    first = True
    log("Watching Windows notifications (Discord, Claude)…")
    while True:
        try:
            items = await listener.get_notifications_async(Kinds.TOAST)
            current = set()
            for n in items:
                current.add(n.id)
                if n.id in seen:
                    continue
                seen.add(n.id)
                if first:
                    continue  # don't flash for whatever was already in the Action Center
                app, text = describe(n, Bindings)
                event = match_rule(rules, app, text)
                if VERBOSE or event:
                    log(f"Notification from {app}: {text[:120]!r} -> {event or 'ignored'}")
                if event:
                    flasher.request(event, app)
            seen = current  # ids are never reused, so dismissed ones can be forgotten
            first = False
        except Exception as e:  # noqa: BLE001
            log("Notification read failed:", e)
            await asyncio.sleep(3)
        await asyncio.sleep(0.5)


# ---------------------------------------------------------------- autostart

def startup_file():
    return os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup\hue-notify.vbs")


def set_autostart(on):
    path = startup_file()
    if not on:
        if os.path.exists(path):
            os.remove(path)
        print("Autostart removed.")
        return
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(pyw):
        pyw = sys.executable
    script = os.path.abspath(__file__)
    log_file = os.path.join(HERE, "hue-notify.log")
    cmd = f'cmd /c ""{pyw}" "{script}" > "{log_file}" 2>&1"'
    with open(path, "w", encoding="utf-8") as f:
        f.write('CreateObject("WScript.Shell").Run "' + cmd.replace('"', '""') + '", 0, False\n')
    print(f"Hue Notify will now start hidden when you log in (log: {log_file}).\nStartup file: {path}")


# ---------------------------------------------------------------- main

def main():
    global VERBOSE
    p = argparse.ArgumentParser(description="Flash Hue lights on Discord / Claude notifications.")
    p.add_argument("--verbose", action="store_true", help="print every notification seen")
    p.add_argument("--test", metavar="EVENT", help="flash one event (e.g. discord, claude-input, claude-done) and exit")
    p.add_argument("--autostart", action="store_true", help="start with Windows")
    p.add_argument("--no-autostart", action="store_true", help="stop starting with Windows")
    args = p.parse_args()
    VERBOSE = args.verbose

    if args.autostart or args.no_autostart:
        set_autostart(args.autostart)
        return

    cfg = load_config()
    flasher = Flasher(cfg)

    if args.test:
        ev = cfg["events"].get(args.test)
        if not ev:
            sys.exit(f"Unknown event. Known: {', '.join(cfg['events'])}")
        flasher.flash(ev)
        return

    try:
        serve(flasher, int(cfg["port"]))
    except OSError:
        sys.exit(f"Port {cfg['port']} is busy - is Hue Notify already running?")
    try:
        asyncio.run(watch_toasts(flasher, cfg["rules"]))
        while True:  # toast watching unavailable: keep serving hooks
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
