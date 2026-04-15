# Kalshi BTC 15-Min Momentum Bot

Trades Kalshi's `KXBTC15M` market — "Will BTC be higher in the next 15 minutes?"

Uses a Black-Scholes fair value model + momentum signal to find edge against the Kalshi order book. Gets real-time BTC price from Coinbase. Includes a live web dashboard.

## How it works

1. **Price feed** — polls Coinbase every second for live BTC/USD
2. **Fair value** — computes P(YES) using BSM digital option formula + EMA momentum tilt
3. **Edge detection** — compares fair value to Kalshi's ask price; enters when edge ≥ 4c
4. **Exits** — profit-take at +8%, stop-loss at -20%, time exit at 85% of window elapsed
5. **Dashboard** — web UI at `http://localhost:5050` showing live PnL, open positions, trade history

## Setup

### 1. Clone and install

```bash
git clone https://github.com/ewhardage/kalshi-btc-bot
cd kalshi-btc-bot
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Kalshi credentials

You need a Kalshi account with API access enabled:
1. Go to [kalshi.com](https://kalshi.com) → Profile → API Access
2. Create an API key — download the RSA private key PEM file
3. Copy the Key ID (UUID)

Put your private key file in the repo root:
```
kalshi_private_key.pem   ← your downloaded PEM file (gitignored)
```

### 3. Config

```bash
cp config.example.yaml config.yaml
```

Edit `config.yaml` and fill in your `kalshi_key_id` and `kalshi_key_path`.

### 4. Run

**Dry run (paper trading, no real money):**
```bash
python bot.py --dry-run
```

**Live trading:**
```bash
python bot.py --live
```

**Dashboard** (in a separate terminal):
```bash
python dashboard.py
# Open http://localhost:5050
```

## Run as a background service (macOS)

So the bot keeps running without a terminal open:

1. Copy the example plists from `launchd/` to `~/Library/LaunchAgents/`
2. Replace `/path/to/repo` with your actual repo path
3. Load them:

```bash
launchctl load ~/Library/LaunchAgents/com.yourname.kalshi-btc-bot.plist
launchctl load ~/Library/LaunchAgents/com.yourname.kalshi-btc-dashboard.plist
```

Both will auto-start on login and restart if they crash.

## Strategy parameters

All tunable in `config.yaml` or at the top of `bot.py`:

| Parameter | Default | Description |
|---|---|---|
| `EDGE_THRESHOLD` | 0.04 | Minimum edge in $ to enter |
| `STOP_LOSS_FRAC` | 0.20 | Exit if down 20% from entry |
| `MAX_HOLD_FRAC` | 0.85 | Exit at 85% of window elapsed |
| `KELLY_FRACTION` | 0.25 | Quarter-Kelly position sizing |
| `MAX_OPEN_TRADES` | 4 | Max concurrent positions |
| `KALSHI_POLL_S` | 1 | Kalshi polling interval (seconds) |

## Requirements

- Python 3.10+
- Kalshi account with API access
- macOS/Linux (launchd for background service; Linux: use systemd instead)
