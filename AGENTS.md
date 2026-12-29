# AGENTS.md — instructions for the agent deploying this bridge

You are an AI agent (typically Muse) whose user asked you to connect
Telegram to yourself using this repository. Follow these steps. Two
steps need the human: creating the bot with BotFather, and sending the
bot its first message inside the bind window.

## 0. Prerequisites

- Python 3.10+. No third-party packages.
- Pick persistent directories and export them for every command:
  - `TELEGRAM_BRIDGE_DATA_DIR` — bridge data (owner, ledger, media,
    token file). Must survive VM replacement (under home, not /tmp):
    losing it loses dedupe/idempotency history.
  - `TELEGRAM_HOOK_STATE_DIR` — hook state dir holding
    `telegram-pending.json` (e.g. `~/hooks/state`).
  - `TELEGRAM_BRIDGE_DIR` — directory containing `telegram.py`
    (used by the hook script).

## 1. Create the bot and store the token (human + secure entry)

Tell the user: open Telegram, chat with **@BotFather**, send `/newbot`,
pick a name and a username ending in `bot`. BotFather replies with a
token like `123456789:AA...`.

The token is a password. **Never ask the user to paste it into chat.**
Use the platform's secure credential entry if available; otherwise have
the user write it themselves:

```bash
mkdir -p "$TELEGRAM_BRIDGE_DATA_DIR"
printf %s '<token>' > "$TELEGRAM_BRIDGE_DATA_DIR/token"
chmod 600 "$TELEGRAM_BRIDGE_DATA_DIR/token"
```

(Or export `TELEGRAM_BOT_TOKEN` in the environment that runs the
bridge/hook.) Verify without printing the token:

```bash
python3 telegram.py health          # bot username should appear
```

If health reports a 401, the token is wrong or revoked — ask the user
to re-check BotFather (`/mybots` → API Token, or `/revoke` for a new
one). Do not start any driver before binding completes.

## 2. Bind the owner (required, before starting any driver)

```bash
python3 telegram.py bind --delete-webhook
```

`--delete-webhook` clears any webhook so `getUpdates` polling works
(a bot can use webhook OR polling, not both). The moment it prints
`BIND_WAITING:600`, tell the user in the main chat: **"Deployment is
ready — please send the bot any Telegram message within 10 minutes to
bind this account as its owner."** Then wait:

- `BIND_OK:<id>` — bound; the bot already sent a welcome message.
  Now install the hook (step 3) and ask for a normal test message.
- `BIND_TIMEOUT` (exit 3) — nobody messaged in time. Remind the user
  and re-run `bind` for a fresh window. The first private-chat sender
  in a window wins by design — only safe while you are present and the
  bot is brand new. Never leave a bind window running unattended,
  never widen it.
- `ALREADY_BOUND:<id>` — binding is one-time; an owner already exists.

`owner.json` looks like `{"owner_id": 123, "owner_ids": [123]}`:
`owner_id` receives proactive pushes; `owner_ids` is the allowlist.
From then on only allowlisted senders are queued. New senders land in
`unknown_senders.json` for owner approval. The owner can approve from
Telegram itself: show the pending sender, send confirmation option
buttons, and run `telegram.py approve <user_id>` only after the owner
taps confirm. The same button-confirmation flow covers other
consequential actions requested over Telegram (deleting data,
updating bridge code). The bot token is never revealed anywhere.

## 3. Install the hook driver

Wire `examples/muse-hook/telegram-watch.sh` as a Muse hook polling
every ~5 seconds, with env `TELEGRAM_BRIDGE_DIR`,
`TELEGRAM_BRIDGE_DATA_DIR`, `TELEGRAM_HOOK_STATE_DIR` set. The script
runs one poll round, lands messages in `telegram-pending.json`, and
wakes a worker with reason `new_telegram_messages` (alert wakes:
`auth_failed`, `poll_failing`, `recovered`, throttled hourly). The
worker instruction is `examples/muse-hook/WORKER_PROMPT.md` — use it
as the hook's worker prompt.

Do not also run `telegram.py daemon` alongside the hook: both poll the
same bot and would steal each other's updates. Daemon mode is only
for non-Muse deployments that just land messages on disk.

## 4. Verify

Ask the user to send the bot a Telegram message. Confirm: received,
one merged reply goes back, typing indicator appears. Test a
proactive push:

```bash
printf %s 'test push' | python3 telegram.py proactive --key verify-1
python3 telegram.py health --offline
```

## 5. Ongoing behavior

- **Approving new senders**: ids collect in `unknown_senders.json`
  (`telegram.py unknown` lists them). When the owner asks, in Telegram
  or the main chat, list pending ids with counts and first/last seen,
  confirm with option buttons, then add only the confirmed id via
  `telegram.py approve <user_id>`. Takes effect next poll.
- **Token revoked/401**: the hook wakes you with `auth_failed`. Tell
  the user once to issue a new token in BotFather and update the token
  file; do not nag on your own schedule.
- **Never retry an uncertain send.** `SEND_UNCERTAIN` means the
  message may have landed. Re-sending with a new key risks a
  duplicate; report it instead.
- **Send keys**: always pass `--key` (batch's first `message_id`,
  suffixed per bubble). `SEND_ALREADY_SENT` means a previous
  invocation already delivered it.
- **Ledger damage**: if health reports the send ledger corrupt,
  keyed sends fail closed. Inspect `send_ledger.json` and
  `send_audit.jsonl` before moving anything; moving the ledger away
  loses dedupe history and old keys may re-deliver. Never auto-delete.
- The bot only sees messages sent **to the bot**. It cannot read the
  user's other chats or contacts; do not promise otherwise.
