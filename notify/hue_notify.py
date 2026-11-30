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
  python hue_notify.py --dump          show the raw data of recent Claude notifications (buttons, link, tag…)
  python hue_notify.py --dump discord  same for another app
  python hue_notify.py --autostart     start silently with Windows (run again with --no-autostart to undo)
"""

import argparse
import asyncio
import json
import os
import queue
import re
import shutil
import sqlite3
import tempfile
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
    cfg["flash"].setdefault("on_ms", 200)
    cfg["flash"].setdefault("off_ms", 200)
    cfg["flash"].setdefault("fade_in_ms", 100)  # soft edges (Hue works in 100 ms steps)
    cfg["flash"].setdefault("fade_out_ms", 200)
    cfg["flash"].setdefault("brightness", 100)  # % for lights that are on
    cfg["flash"].setdefault("off_brightness", 30)  # % for lights that are off when the flash starts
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
        self.scene_ids = {}
        self.fresh = set()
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
                self.flash(self.cfg["events"][event], event)
            except Exception as e:  # noqa: BLE001 - keep the helper alive
                log("Flash failed:", e)
                self.scene_ids.clear()  # look the scenes up again next time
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

    # Two hidden bridge scenes per flash: "the lights as they are now" and "the flash".
    # Recalling a scene switches every light at once with one command, which keeps the
    # flash snappy and in sync. Scene contents are only rewritten where they changed.

    def _scene_id(self, key, ids):
        name = f"hue-notify {key}"[:32]
        sid = self.scene_ids.get(key)
        if sid is None:
            scenes = self.bridge.call("GET", "/scenes")
            sid = next((k for k, v in scenes.items() if v.get("name") == name), None) if isinstance(scenes, dict) else None
            if sid is None:
                res = self.bridge.call("POST", "/scenes", {"name": name, "type": "LightScene", "lights": ids, "recycle": False})
                sid = next((r["success"]["id"] for r in res if isinstance(r, dict) and "success" in r), None)
                if sid is None:
                    raise RuntimeError(f"couldn't create a scene: {res}")
                self.fresh.add(sid)  # the bridge filled it with its own fade times: rewrite all
            self.scene_ids[key] = sid
        return sid

    @staticmethod
    def _same(have, want):
        for k, v in want.items():
            h = have.get(k)
            if k == "xy":
                if not h or abs(h[0] - v[0]) > 0.0006 or abs(h[1] - v[1]) > 0.0006:
                    return False
            elif k == "transitiontime":
                continue  # not always echoed back
            elif h != v:
                return False
        return True

    def _write_scene(self, key, ids, states):
        sid = self._scene_id(key, ids)
        scene = self.bridge.call("GET", f"/scenes/{sid}")
        if not isinstance(scene, dict) or "lights" not in scene:
            self.scene_ids.pop(key, None)  # deleted meanwhile: make a new one
            sid = self._scene_id(key, ids)
            scene = self.bridge.call("GET", f"/scenes/{sid}")
        if sorted(scene.get("lights", [])) != sorted(ids):
            self.bridge.put(f"/scenes/{sid}", {"lights": ids})
            scene["lightstates"] = {}
        have = {} if sid in self.fresh else scene.get("lightstates", {})
        self.fresh.discard(sid)
        for i in ids:
            if not self._same(have.get(i, {}), states[i]):
                self.bridge.put(f"/scenes/{sid}/lightstates/{i}", states[i])
                time.sleep(0.05)
        return sid

    def flash(self, ev, key="test"):
        f = self.cfg["flash"]
        all_lights = self.bridge.call("GET", "/lights")
        if not isinstance(all_lights, dict):
            raise RuntimeError(f"bridge said {all_lights}")
        ids = self._target_lights(all_lights)
        if not ids:
            raise RuntimeError("no target lights found")

        xy = hex_to_xy(ev["color"])
        pct = lambda v: max(1, min(254, round(float(v) / 100 * 254)))
        on_bri, off_bri = pct(f["brightness"]), pct(f["off_brightness"])
        fade_in, fade_out = (max(0, round(f[k] / 100)) for k in ("fade_in_ms", "fade_out_ms"))
        now, flash = {}, {}
        for i in ids:
            s = all_lights[i].get("state", {})
            if s.get("on"):
                b = {"on": True}
                if "bri" in s:
                    b["bri"] = s["bri"]
                mode = s.get("colormode")
                if mode == "xy" and "xy" in s:
                    b["xy"] = [round(v, 4) for v in s["xy"]]
                elif mode == "ct" and "ct" in s:
                    b["ct"] = s["ct"]
                elif mode == "hs" and "hue" in s:
                    b["hue"], b["sat"] = s["hue"], s.get("sat", 254)
            else:
                b = {"on": False}
            b["transitiontime"] = fade_out
            now[i] = b
            fl = {"on": True, "transitiontime": fade_in}
            if "bri" in s:
                fl["bri"] = on_bri if s.get("on") else off_bri
            if "xy" in s:
                fl["xy"] = xy  # white-only lamps just light up
            flash[i] = fl

        # the fade time is part of the scene name, so changing it makes fresh scenes
        base_id = self._write_scene(f"now-{fade_out}", ids, now)
        flash_id = self._write_scene(f"{key}-{fade_in}", ids, flash)
        for n in range(int(f["count"])):
            self.bridge.put("/groups/0/action", {"scene": flash_id})
            time.sleep(f["on_ms"] / 1000)
            self.bridge.put("/groups/0/action", {"scene": base_id})
            if n < int(f["count"]) - 1:
                time.sleep(f["off_ms"] / 1000)


# ---------------------------------------------------------------- raw notification data (Windows' own database)
# The notification API only exposes the visible text. Windows also keeps the full toast XML
# (buttons, click-through link, tag/group) in wpndatabase.db, which we read for extra clues.

DB_PATH = os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Microsoft\Windows\Notifications\wpndatabase.db")
QUERY = """SELECT n.Id, h.PrimaryId, n.Payload, n.Tag, n."Group", n.ArrivalTime
           FROM Notification n JOIN NotificationHandler h ON n.HandlerId = h.RecordId
           ORDER BY n.ArrivalTime DESC LIMIT ?"""


def read_db(limit=60):
    if not os.path.exists(DB_PATH):
        return []
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=1)
        rows = con.execute(QUERY, (limit,)).fetchall()
        con.close()
    except sqlite3.Error:
        tmp = tempfile.mkdtemp()  # database busy: read a copy instead
        try:
            for ext in ("", "-wal", "-shm"):
                if os.path.exists(DB_PATH + ext):
                    shutil.copy2(DB_PATH + ext, os.path.join(tmp, "wpn.db" + ext))
            con = sqlite3.connect(os.path.join(tmp, "wpn.db"))
            rows = con.execute(QUERY, (limit,)).fetchall()
            con.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    out = []
    for nid, app_id, payload, tag, group, arrival in rows:
        xml = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else str(payload or "")
        out.append({"id": nid, "app_id": app_id or "", "xml": xml, "tag": tag or "", "group": group or "", "arrival": arrival})
    return out


def unescape(t):
    return t.replace("&quot;", '"').replace("&apos;", "'").replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def payload_info(row):
    xml = row["xml"]
    launch = re.search(r'<toast[^>]*\slaunch="([^"]*)"', xml)
    return {
        "texts": [unescape(t) for t in re.findall(r"<text[^>]*>(.*?)</text>", xml, re.S)],
        "buttons": [unescape(b) for b in re.findall(r'<action[^>]*\scontent="([^"]*)"', xml)],
        "args": [unescape(a) for a in re.findall(r'<action[^>]*\sarguments="([^"]*)"', xml)],
        "launch": unescape(launch.group(1)) if launch else "",
        "scenario": (re.search(r'<toast[^>]*\sscenario="([^"]*)"', xml) or [None, ""])[1],
        "tag": row["tag"], "group": row["group"], "app_id": row["app_id"],
    }


def extra_for(nid, text):
    """Raw extras of the notification the API just reported (matched by id, else by text)."""
    try:
        rows = read_db()
    except Exception:  # noqa: BLE001
        return None
    first = text.split(" | ")[0].strip()
    row = next((r for r in rows if r["id"] == nid), None)
    if row is None and first:
        row = next((r for r in rows if first in unescape(r["xml"])), None)
    return payload_info(row) if row else None


def extra_text(info):
    if not info:
        return ""
    parts = info["buttons"] + info["args"] + [info["launch"], info["tag"], info["group"], info["scenario"]]
    return " ".join(p for p in parts if p)


def filetime(ft):
    try:
        return time.strftime("%d.%m. %H:%M:%S", time.localtime(int(ft) / 1e7 - 11644473600))
    except Exception:  # noqa: BLE001
        return "?"


def dump(app_filter):
    try:
        rows = read_db(300)
    except Exception as e:  # noqa: BLE001
        sys.exit(f"Couldn't read {DB_PATH}: {e}")
    rows = [r for r in rows if app_filter.lower() in r["app_id"].lower()][:10]
    if not rows:
        sys.exit(f"No notifications from '{app_filter}' in Windows' notification list right now.\n"
                 "(Dismissed ones are gone - let Claude ask something / finish something and run this again.)")
    for r in rows:
        i = payload_info(r)
        print("=" * 70)
        print(f"{filetime(r['arrival'])}   app: {r['app_id']}")
        print("  text:    ", " | ".join(i["texts"]))
        print("  buttons: ", ", ".join(i["buttons"]) or "-")
        print("  button args:", ", ".join(i["args"]) or "-")
        print("  launch:  ", i["launch"] or "-")
        print("  tag/group:", i["tag"] or "-", "/", i["group"] or "-", "  scenario:", i["scenario"] or "-")
        print("  raw xml: ", r["xml"][:1500])
    print("=" * 70)
    print("Copy this output to Claude to set up exact rules.")


# ---------------------------------------------------------------- matching

def match_rule(rules, app, text, extra=""):
    """First matching rule wins. "keywords" are searched in the visible text and in the
    extras (button labels, click-through link, tag/group); "pattern" is a regex on the same."""
    a, t = app.lower(), (text + " " + extra).lower()
    for r in rules:
        if r.get("app", "").lower() not in a:
            continue
        kws = [k.strip().lower() for k in r.get("keywords", []) if k.strip()]
        if kws and not any(re.search(r"\b" + re.escape(k), t) for k in kws):
            continue
        if r.get("pattern") and not re.search(r["pattern"], text + " " + extra, re.I):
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
                extra = ""
                if any(r.get("app", "").lower() in app.lower() and (r.get("keywords") or r.get("pattern")) for r in rules):
                    extra = extra_text(extra_for(n.id, text))  # only needed where rules look beyond the app name
                event = match_rule(rules, app, text, extra)
                if VERBOSE or event:
                    log(f"Notification from {app}: {text[:120]!r}" + (f" [{extra[:160]}]" if extra else "") + f" -> {event or 'ignored'}")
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
    p.add_argument("--dump", nargs="?", const="claude", metavar="APP", help="show raw data of recent notifications from an app (default: claude)")
    p.add_argument("--autostart", action="store_true", help="start with Windows")
    p.add_argument("--no-autostart", action="store_true", help="stop starting with Windows")
    args = p.parse_args()
    VERBOSE = args.verbose

    if args.dump:
        dump(args.dump)
        return

    if args.autostart or args.no_autostart:
        set_autostart(args.autostart)
        return

    cfg = load_config()
    flasher = Flasher(cfg)

    if args.test:
        ev = cfg["events"].get(args.test)
        if not ev:
            sys.exit(f"Unknown event. Known: {', '.join(cfg['events'])}")
        flasher.flash(ev, args.test)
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
