# Hue Notify (Windows helper)

Flashes your Hue lights when:

| Event | Default colour | Comes from |
|---|---|---|
| `discord` | Discord blurple | any Discord notification |
| `claude-input` | orange | the Claude app (or Claude Code) needs your input / permission |
| `claude-done` | green | Claude has finished a task |

The web app can't see your notifications, so this small script runs on your PC next to it.

## Setup (once)

1. Install Python 3.10+ (tick *Add python.exe to PATH*).
2. Open **Hue Playground → 🔔 Alerts**, pick colours and lights, press **Test** to try them, then **Download helper config**. Save `hue-notify.json` into this `notify` folder.
3. In this folder:
   ```
   pip install -r requirements.txt
   python hue_notify.py --verbose
   ```
4. If it says Windows won't share notifications: *Settings → Privacy & security → Notifications → Let apps access your notifications* → On, then start it again.
5. When it works: `python hue_notify.py --autostart` makes it start hidden with Windows (log goes to `hue-notify.log`). Undo with `--no-autostart`.

Test without waiting for a message: `python hue_notify.py --test discord` (or `claude-input`, `claude-done`).

## Make sure the notifications exist

The helper reacts to Windows notifications, so they have to be turned on:

- **Discord**: User Settings → Notifications → *Enable Desktop Notifications*. Discord doesn't send them while its window is focused, so no flash then either.
- **Claude app**: allow its notifications in the app and in Windows' notification settings.
- Do Not Disturb is fine: notifications still arrive silently and the lights still flash.

## Telling "needs input" from "done"

Claude app notifications are sorted by text: if the notification contains one of the *needs input* keywords (permission, approve, waiting, input, question, …) it's `claude-input`, otherwise `claude-done`. Run with `--verbose` to see every notification and how it was sorted, and change the keywords in the Alerts tab (then download the config again).

## Claude Code (optional, exact)

Claude Code can tell the helper directly instead of relying on notification text. Merge the contents of [`claude-hooks.json`](claude-hooks.json) into `%USERPROFILE%\.claude\settings.json` (the Alerts tab shows the same snippet with your port). Permission prompts and questions flash `claude-input`, finishing a reply flashes `claude-done`. If both a hook and a notification report the same event within 4 seconds, the lights flash only once.

Anything else can trigger a flash too: `curl http://127.0.0.1:7843/flash/discord`.
