# macOS app

English | [中文](../zh/macos-app.md) · [← README](../../README.en.md)

Requires a Mac with Apple Silicon (M-series chip) and macOS 14 or later. Python and every dependency ship inside the app.

## Installation and first-run setup

1. **Download and install**: grab `TickerSentinel-<version>-arm64.dmg` from [Releases](https://github.com/fengchaoya/tickersentinel/releases),
   open it, drag **TickerSentinel** into Applications, and **launch it from Applications**. If you open it straight from the disk image, it
   refuses to start monitoring (the background service would lose track of the app once the disk image is ejected).
2. **If macOS blocks the first launch**: the app is ad-hoc signed and not notarized by Apple, so the first launch is blocked with a message
   that macOS cannot verify it. Open **System Settings → Privacy & Security**, scroll down to the TickerSentinel entry, click **Open Anyway**,
   and confirm. macOS won't ask again. Alternatively, remove the quarantine flag that the download added:

   ```bash
   xattr -dr com.apple.quarantine /Applications/TickerSentinel.app
   ```

3. **First-run setup**: the window explains where your data will live (`~/Library/Application Support/TickerSentinel` by default; you can pick
   another folder first). Click **Initialize** to create the data folder from the example configuration; the **first-run wizard** follows:
   Basics (time zone, up/down colors) → My stocks → LLM → Notifications (you can bind Feishu right in the page) → Data sources (optional keys) →
   Check and start. Every step can be skipped and changed later; with no changes at all it still runs: the example config holds LITE, and
   pushes show up in the message feed on the web UI's overview page. If you already use the command-line version, click
   **Choose Folder to Import…** instead (see [Migrating from a source checkout](#migrating-from-a-source-checkout) below).
4. **Changing the configuration later**: do it in the app, no file editing needed. Settings live under **Monitor Settings…** in the menu
   (⌘⇧,; this is the web UI's settings page: LLMs, push channel, data-source keys, schedules…), holdings and sector linkage on the web UI's
   Holdings page, alert thresholds on the Sensitivity page. Most settings take effect as soon as you save; for the ones that need a restart,
   the page shows a "Restart now" banner. If a config file gets broken (monitoring won't start), the window opens the config repair page:
   undo the last change, or edit the broken file directly.
   You can still edit the files by hand (menu bar icon → **Open Config Folder**; formats in [Configuration](configuration.md)): changes to `assets.yaml`
   and `themes/` take effect within a minute, most items in `settings.yaml` and `.env` are picked up automatically too, and the ones that need
   a restart are flagged in the web UI the same way.
5. **Start monitoring**: the last wizard step, or **Start Monitoring** in the "⋯" menu at the bottom left of the page (also in the **Monitoring** app menu). From then on the system (launchd) runs it in the background: it
   keeps going when you close the window or quit the app, starts again after you log in, and restarts itself after a crash. Use
   **Stop Monitoring** (or **Stop Monitoring and Quit** in the menu) to stop it. The window shows the local web UI (or use **Open in Browser**).

The menu bar icon also gives you the status and last heartbeat, **View Log**, **Install Command-Line Tool…**, **Check for Updates…**, and
**Settings…** (language, data folder, prevent idle sleep while monitoring, open window at login). The app is available in English and
Chinese; it follows the system language by default, can be switched in Settings, and stays in sync with the 中 / EN switch in the web UI.

## Where your data lives, and how to move it

The data folder is laid out exactly like a source checkout:

| Path | Contents |
|---|---|
| `config/` | `settings.yaml`, `assets.yaml`, `themes/` (copied from the example at setup; from then on it's your own configuration) |
| `.env` | Keys (permissions 600; see [Secrets](configuration.md#secrets-env)) |
| `data/` | The main database, the minute-bar database, etc. (see [Data and storage](data.md#data-and-storage)) |
| `logs/` | `tsen.log` (the run log, rotated at 5 MB × 5) and `launchd.log` (warnings, errors and crash tracebacks only) |

To use a different folder: Settings → General → Data Folder → **Change…** (stop monitoring first). This switches folders; it does not move
your data. To take your data along, stop monitoring, move the whole folder in Finder, then select it in Settings. Picking an empty folder takes
you through first-run setup again. **Use Default** switches back to the default location. Stick with the default location if you can: avoid
folders inside Documents, Desktop, Downloads, iCloud Drive, cloud-storage providers or external volumes. The background service needs separate
permission to use those, and because the app is ad-hoc signed the permission has to be granted again after every update; until then monitoring
keeps crashing (the app warns you when you pick such a folder). If you installed the command-line tool, `tsen` follows the new folder too.

## Migrating from a source checkout

First stop the old `tsen run` (including any launchd job you set up yourself, otherwise both would push
every alert), then click **Choose Folder to Import…** during first-run setup and pick the old project directory (or, from the command line,
`tsen migrate --from ~/path/to/tickersentinel`). This copies `.env`, `config.local/` (and `config/` if you edited it) and `data/`. Databases are
copied as consistent snapshots; the old directory is only read, never modified. `data/scope_history/` is skipped because it records paths
inside the old directory. A `TICKERSENTINEL_SETTINGS=config.local/settings.yaml` line in `.env` keeps working after the move. If the data folder
already has a main database, the import is refused rather than overwriting it. From then on, the app's data folder is the only live one: the
source checkout just holds code, and its `data/` stops updating (keep it as a backup). Point your terminal's `tsen` at the app (see
[Command-line tool](#command-line-tool) below), and don't run `tsen run` or `tsen web` in the checkout any more: it would push every alert a second time and fight
the app for port 8765 (while the app's service is running, `tsen run` in the checkout refuses to start and `tsen web` prints a warning). If you keep working on the code, see "正式运行在 app 时：开发与上线" in [packaging/README.md](../../packaging/README.md)
(in Chinese) for how to develop against and deploy to the app.

## Command-line tool

**Install Command-Line Tool…** writes a small `~/.local/bin/tsen` script that runs the app's own Python against the
app's data folder, so commands such as `tsen check`, `tsen replay` and `tsen scope add` keep working (`~/.local/bin` must be on your PATH).
If a different `tsen` is already there (say, a symlink into a source checkout's `.venv`), it is left alone; remove it yourself first. After
migrating from a source checkout this matters: such a symlink still reads and writes the checkout's old data. If `ls -l ~/.local/bin/tsen`
shows `-> …/.venv/bin/tsen`, run `rm ~/.local/bin/tsen` and then **Install Command-Line Tool…**. When working on the code, use the checkout's
`.venv/bin/tsen` or `python -m tickersentinel` instead. If you move the app, open it once more and the script is updated to the new location.

## Updating

**Check for Updates…** compares your version with the latest GitHub release and offers to open the Releases page (it never
downloads anything itself). Click **Stop Monitoring and Quit**, replace the app in Applications with the one from the new DMG, then open it
and start monitoring again. Your data folder is not touched. If you replaced the app without stopping first, the window shows "Monitoring is
still running the old version…"; click **Restart Monitoring** to switch to the new one.

## Uninstalling

**Stop Monitoring and Quit**, then move the app to the Trash. Whether to keep the data folder is up to you.
