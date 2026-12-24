# 长期运行与部署

[English](../en/deployment.md) | 中文 · [← README](../../README.md)

- **能连续跑很多天**：启动时把能同时打开的文件数从 macOS 默认的 256 调到 10240；每分钟的检测、分钟线采集、看门狗都有时间上限，
  某个请求挂住只会放弃那一轮；连续失败会推提醒（见[推送什么、什么时候](usage.md#推送什么什么时候)）。
- **只能开一个 `tsen run`**：同一个数据库已经有一个在跑时，第二个直接退出并写明对方的 pid（两个一起跑会每条异动推两遍）。
  锁文件在数据库旁边（`data/tickersentinel.sqlite3.run.lock`），进程退出（含崩溃）时自动释放，不用手工删。
- **更新代码后**：`git pull` 之后重启 `tsen run`（代码不会热更新；网页的静态文件带版本号，刷新页面就是新的）。
  重启时从数据库恢复冷却状态，当天推过的异动不会重推；依赖有变化时先重新 `uv pip install -e ".[dev,web,feishu]"`。
- **Mac 上开机自动运行**（用 macOS app 时不用管，app 已经这样托管；从源码运行时可选，下面是一个 launchd 示例，路径换成你自己的；放在 `~/Library/LaunchAgents/` 下，
  用 `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/tickersentinel.plist` 加载）：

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

- **部署到别的机器**（VPS 或家里的小主机）：那里没有本机的大模型，把 `llm.tasks` 改成 `[anthropic]` 或 `[openai]`（并填对应密钥），
  或者把 `llm.providers.local.base_url` 指向能访问到的服务并删掉 `lmstudio` 那一段。网页用 SSH 端口转发看。用 systemd 守护：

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
