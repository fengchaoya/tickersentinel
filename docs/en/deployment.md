# Long-term running and deployment

English | [中文](../zh/deployment.md) · [← README](../../README.en.md)

- **Runs for days on end**: at startup it raises the open-file limit from macOS's default 256 to 10240; the per-minute checks, minute-bar
  collection and the watchdog all have time limits, so a hung request only abandons that round; consecutive failures trigger reminders
  (see [What gets pushed, and when](usage.md#what-gets-pushed-and-when)).
- **Only one `tsen run` at a time**: if one is already running on the same database, a second one exits right away and names the other
  process's pid (two running together would push every alert twice). The lock file sits next to the database
  (`data/tickersentinel.sqlite3.run.lock`) and is released automatically when the process exits, crashes included.
- **After updating the code**: restart `tsen run` after `git pull` (code doesn't hot-reload; the web UI's static files are versioned, so a
  page refresh gets the new ones). On restart the cooldown state is restored from the database, so alerts already pushed today aren't
  repeated; if dependencies changed, run `uv pip install -e ".[dev,web,feishu]"` again first.
- **Auto-start at login on a Mac** (the macOS app already does this for you; when running from source it's optional — below is a launchd example — replace the paths with yours, put it under
  `~/Library/LaunchAgents/`, and load it with `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/tickersentinel.plist`):

  ```xml
  <?xml version="1.0" encoding="UTF-8"?>
  <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
  <plist version="1.0">
  <dict>
    <key>Label</key><string>tickersentinel</string>
    <key>ProgramArguments</key>
    <array>
      <string>/usr/bin/caffeinate</string><string>-is</string>
      <string>/path/to/tickersentinel/.venv/bin/tsen</string><string>run</string>
    </array>
    <key>WorkingDirectory</key><string>/path/to/tickersentinel</string>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>StandardErrorPath</key><string>/path/to/tickersentinel/data/tsen.log</string>
  </dict>
  </plist>
  ```

- **Deploying to another machine** (a VPS or a small home server): there's no local LLM there, so set `llm.tasks` to `[anthropic]` or
  `[openai]` (and fill the matching key), or point `llm.providers.local.base_url` at a reachable service and delete the `lmstudio` block.
  View the web UI through SSH port forwarding. Supervise it with systemd:

  ```ini
  # /etc/systemd/system/tickersentinel.service
  [Unit]
  Description=tickersentinel
  After=network-online.target

  [Service]
  WorkingDirectory=/opt/tickersentinel
  ExecStart=/opt/tickersentinel/.venv/bin/tsen run
  Restart=always
  RestartSec=30

  [Install]
  WantedBy=multi-user.target
  ```
