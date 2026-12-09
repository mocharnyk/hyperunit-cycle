# HyperUnit

Software for the wallet cycle: Bitget → Unit → Hyperliquid → Bitget.
The repository is MIT-licensed, talks to public APIs, and does not use a builder fee.

## Locally

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
.venv/bin/python -m uvicorn hu.main:create_app --factory --host 127.0.0.1 --port 8820
```

Open `http://127.0.0.1:8820`.

`HU_MASTER_KEY` is created on first start and appended to `.env`. Encrypted keys cannot be recovered without it. `.env` is gitignored. Keep a separate copy.

For a local run, `.env` must include `HU_REQUIRE_PANEL_USER=0`. What that means is in Security below.

Enter Bitget and Telegram keys in the UI, under Settings. They are encrypted and never shown again.

## Security

The UI has no login of its own.

Run only with `--host 127.0.0.1`. Never expose the port to the internet.

`HU_REQUIRE_PANEL_USER=0` means anyone who can reach the port can control wallets and keys.

The `X-Panel-User` header is easy to spoof, so `HU_REQUIRE_PANEL_USER=1` only helps behind a reverse proxy with its own login that sets this header and strips it from incoming requests.

Do not commit `.env` (including `HU_MASTER_KEY`). Keep a backup copy.

## Bitget

Key permissions: Spot (read and trade) and Withdraw. Whitelist the public IP of the machine that sends requests. Add every wallet address to the withdrawal whitelist, network ETH (ERC-20). “Return address” is the Bitget ETH deposit address.

## Tests

```bash
python -m pytest tests
```
