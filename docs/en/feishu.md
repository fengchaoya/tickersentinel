# Feishu: push, chat and sync

English | [中文](../zh/feishu.md) · [← README](../../README.en.md)

## Push: Feishu

Pushes and replies go through a Feishu bot that receives messages over a long connection — **no public address or server needed**.
One-time setup takes about 15 minutes. For how to ask questions and which commands exist once it is set up, see [Chat](usage.md#chat).

**Binding in the web UI** (the "Notifications" step of the first-run wizard, or "Bind chat" in the Notifications group of the settings page): the page lists
what to do in the Feishu console (steps 1–7 below, each with a link). Paste the App ID / App Secret and the page opens the long connection
itself (replacing `tsen feishu setup` in step 5); send the bot a message in Feishu, the page shows which chat it came from and who sent it,
and confirming writes `FEISHU_CHAT_ID` (plus your open_id in a one-on-one chat) and switches the push channel to Feishu (replacing steps 8
and 10). Group chats don't record you automatically: fill in "Feishu owner open_id" under Settings → Notifications, or bind a one-on-one chat first.
If monitoring is already using the same Feishu app, bind from the app's main window (it reuses the running connection) or stop monitoring first.
> Web binding has only been tested offline (against a simulated Feishu connection); watch the page's messages the first time you use it on
> real Feishu, and fall back to the command-line steps below if it doesn't work.

**Command-line steps**:

0. **Install the SDK**: `uv pip install -e ".[feishu]"`. For the international Lark, set `notify.feishu_domain` to `lark` (shared by push and calendar / Bitable sync).
1. **Create an app**: [Feishu Open Platform developer console](https://open.feishu.cn/app) (Lark: open.larksuite.com/app) → "Create custom app".
   You need to be in a Feishu organization / team where you have admin rights; if you don't have one, you can create a free team in the Feishu client.
2. **Enable the bot**: app details → "Add features" → "Bot".
3. **Get the credentials**: App ID and App Secret on the "Credentials & Basic Info" page go into `FEISHU_APP_ID` and `FEISHU_APP_SECRET` in `.env`.
4. **Grant permissions**: under "Permissions & Scopes" enable `im:message`, `im:message:send_as_bot`, `im:message.p2p_msg:readonly`
   (read direct messages users send to the bot) and `im:message.group_at_msg:readonly` (receive group messages that @ the bot).
5. **Open the long connection**: run `tsen feishu setup` in a terminal (needs only App ID and Secret); once it says it is connected
   ("已连接飞书"), **keep it running**.
6. **Subscribe to events**: "Events & Callbacks" → "Event configuration" → choose "Receive events through persistent connection" and save
   (the console checks the connection from step 5), then "Add event" → `im.message.receive_v1`.
7. **Publish**: "Version Management & Release" → create a version → set availability to yourself → submit for release.
   **Every later permission change only takes effect after publishing a new version.**
8. **Find the chat_id**: send the bot a message in Feishu (to use a group, add it to the group and @ it). The terminal from step 5 prints
   `FEISHU_CHAT_ID=oc_...`, and the bot replies with the same value. Put it in `.env`, then Ctrl+C. The "sender open_id" (`ou_...`) printed
   alongside is your own Feishu ID, which you may need for the calendar / Bitable setup.
9. **Verify**: `tsen feishu test` sends a test message and a reply threaded under it; `tsen check` shows the bot's name.
10. **Switch the channel**: `notify.provider: feishu` in `settings.yaml`. All pushes then go to this chat, and messages from other chats are ignored.
    If any of the three secrets is missing or the SDK isn't installed, it logs a single warning and falls back to terminal printing instead
    of crashing at startup; the "push channel" line of the startup message shows the channel actually in use.

## Feishu calendar and Bitable

Optional, off by default. Needs only `FEISHU_APP_ID` / `FEISHU_APP_SECRET`, regardless of whether Feishu is the push channel.

- **Event calendar → Feishu calendar**: earnings dates, proposed insider sales, lock-up expiries and macro events become Feishu events
  (30-minute events when there is an exact time, all-day events when there is only a date). Reschedules and confirmations update the
  same event; stale estimates are deleted; events older than `past_days` (7 days) are kept but no longer updated.
- **Alerts → Feishu Bitable**: one row per alert + attribution. The "label 真实原因" (true cause) and "notes 备注" (notes) columns are
  for you to fill in afterwards; the program pulls them back into `alerts.label / notes` in the database to evaluate attribution accuracy.

Both are created by the app under its own identity and then shared with you: you are a read-only member of the calendar (it mirrors the
event calendar, so edits made in Feishu are overwritten; to correct a date, use `events.manual`), and you get full access to the Bitable.

> This part has full offline tests (against a mocked Feishu API); the first time you set it up on real Feishu, watch the command output closely.

1. **Grant permissions**: enable `calendar:calendar` and `bitable:app` under "Permissions & Scopes", then **publish a new version**.
2. **Create the calendar**: `tsen feishu calendar-setup`. It finds your open_id, creates the calendar "tickersentinel · 事件日历", adds you
   as a member and syncs once. Then subscribe to it in Feishu Calendar (the "+" next to the calendar list → "Subscribe to calendar" → search
   for the calendar name; the app cannot subscribe on your behalf).
   If you'd rather not subscribe: set `notify.feishu_sync.invite_user: true` and events appear directly in your primary calendar as
   invitations (without notifications). Switching it back to `false` later does not remove events already added to your primary calendar.
3. **Create the Bitable**: `tsen feishu bitable-setup`. It creates "tickersentinel · 异动记录", prints the link and writes all existing alerts.
4. **Turn on the switches and restart**: `notify.feishu_sync.calendar: true`, `bitable: true`, then restart `tsen run`. From then on the
   calendar syncs after each event-calendar refresh; new alerts and freshly finished attributions are written to the Bitable in the
   background after each check; every 15 minutes everything is reconciled, and your labels are pulled back at most once an hour.
5. **Sync manually any time**: `tsen feishu sync`. Running it occasionally is fine, but don't keep it running alongside `tsen run` for long
   (e.g. in cron): the two processes will hit Feishu's concurrent-write conflicts.

Other options (all under `notify.feishu_sync`): `calendar_name`, `bitable_name`, `calendar_role` (`reader` | `writer`),
`event_minutes` (length of timed events, default 30), `past_days` (how far back to sync events, default 7).

- **Your open_id**: taken from `--open-id`, then `FEISHU_OWNER_OPEN_ID` in `.env`, then the saved one (recorded when `tsen feishu setup` /
  `tsen run` receives your message in a one-on-one chat); otherwise the setup commands look for it in the `FEISHU_CHAT_ID` chat, but only use it
  when it's certainly you: in a group chat (several people have spoken or there are several members), or when the member list can't be read,
  they won't guess, since that could share the Bitable with someone else. In that case specify it with `--open-id ou_xxx`; it is remembered after the first time.
- **Label columns**: the program only updates the columns it generates. Empty cells in Feishu never overwrite labels already in the database
  (so a re-created empty column after a rename or deletion can't wipe your labels); don't rename columns; rows you delete are not written back.
- **On errors**: when permissions are missing, the command lists the ones to enable and links to the console. While running continuously,
  a sync failure never affects pushes or monitoring; the failing part isn't retried for 30 minutes, and each streak of failures produces only one reminder.
