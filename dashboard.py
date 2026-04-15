#!/usr/bin/env python3
"""
Momentum Bot Dashboard
======================
Reads paper_trade.log and serves a live-updating web dashboard.

Usage:
    python scripts/dashboard.py [--port 5050] [--log logs/paper_trade.log]
"""

import argparse
import json
import re
from datetime import datetime
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer

LOG_PATH = Path(__file__).parent / "logs" / "paper_trade.log"

# ---------------------------------------------------------------------------
# Log parser
# ---------------------------------------------------------------------------

OPEN_RE = re.compile(
    r"(\d{2}:\d{2}:\d{2}).*\[DRY-RUN\] OPEN #(\d+) (YES|NO) (\S+) \| "
    r"spot=\$([0-9,]+) strike=\$([0-9,]+) \(([^)]+)\) \| "
    r"entry=([\d.]+) fv=([\d.]+).*\| \$([0-9.]+) \(([\d.]+) contracts\) \| (.+)"
)
CLOSE_RE = re.compile(
    r"(\d{2}:\d{2}:\d{2}).*\[DRY-RUN\] CLOSE (YES|NO) (\S+) \| "
    r"entry=([\d.]+) exit=([\d.]+) pnl=\$([+-][0-9.]+) reason=(\w+) \| session_pnl=\$([+-][0-9.]+)"
)
SETTLED_RE = re.compile(
    r"(\d{2}:\d{2}:\d{2}).*\[DRY-RUN\] SETTLED (YES|NO) (\S+) \| "
    r"result=(\w+) won=(\w+) pnl=\$([+-][0-9.]+) \| session_pnl=\$([+-][0-9.]+)"
)


def parse_log(log_path: Path) -> dict:
    trades = []
    open_positions = {}
    session_pnl = 0.0
    total_trades = 0
    wins = 0
    gross_wins = 0.0
    gross_losses = 0.0

    if not log_path.exists():
        return {"trades": [], "open": [], "session_pnl": 0.0, "stats": {}}

    with open(log_path, "r") as f:
        lines = f.readlines()

    # Only parse the current session — find the last bot startup marker
    session_start = 0
    for i, line in enumerate(lines):
        if "Seeded price buffer" in line or "BTC 15-Min Momentum Bot" in line:
            session_start = i
    lines = lines[session_start:]

    for line in lines:
        m = OPEN_RE.search(line)
        if m:
            time_str, num, side, ticker, spot, strike, moneyness, entry, fv, bet, contracts, reason = m.groups()
            open_positions[ticker] = {
                "time": time_str,
                "num": int(num),
                "side": side,
                "ticker": ticker,
                "spot": spot.replace(",", ""),
                "strike": strike.replace(",", ""),
                "moneyness": moneyness,
                "entry": float(entry),
                "fv": float(fv),
                "bet": float(bet),
                "contracts": float(contracts),
                "reason": reason.strip(),
            }
            continue

        m = CLOSE_RE.search(line)
        if m:
            time_str, side, ticker, entry, exit_p, pnl, reason, sess_pnl = m.groups()
            pnl_f = float(pnl)
            session_pnl = float(sess_pnl)
            total_trades += 1
            if pnl_f > 0:
                wins += 1
                gross_wins += pnl_f
            else:
                gross_losses += abs(pnl_f)

            op = open_positions.pop(ticker, {})
            trades.append({
                "time": time_str,
                "side": side,
                "ticker": ticker,
                "entry": float(entry),
                "exit": float(exit_p),
                "pnl": pnl_f,
                "reason": reason,
                "session_pnl": session_pnl,
                "spot": op.get("spot", ""),
                "strike": op.get("strike", ""),
                "bet": op.get("bet", 0),
            })
            continue

        m = SETTLED_RE.search(line)
        if m:
            time_str, side, ticker, result, won, pnl, sess_pnl = m.groups()
            pnl_f = float(pnl)
            session_pnl = float(sess_pnl)
            total_trades += 1
            if won.lower() == "true":
                wins += 1
                gross_wins += pnl_f
            else:
                gross_losses += abs(pnl_f)

            op = open_positions.pop(ticker, {})
            trades.append({
                "time": time_str,
                "side": side,
                "ticker": ticker,
                "entry": op.get("entry", 0),
                "exit": None,
                "pnl": pnl_f,
                "reason": "settled",
                "session_pnl": session_pnl,
                "spot": op.get("spot", ""),
                "strike": op.get("strike", ""),
                "bet": op.get("bet", 0),
            })

    win_rate = wins / total_trades if total_trades else 0.0
    pf = gross_wins / max(gross_losses, 0.01)

    # Build PnL curve: start at 0, add each closed trade in order
    pnl_curve = [{"t": "start", "pnl": 0.0}]
    for t in trades:
        pnl_curve.append({"t": t["time"], "pnl": round(t["session_pnl"], 2)})

    return {
        "trades": list(reversed(trades[-50:])),  # last 50, newest first
        "open": list(open_positions.values()),
        "session_pnl": session_pnl,
        "pnl_curve": pnl_curve,
        "stats": {
            "total_trades": total_trades,
            "wins": wins,
            "losses": total_trades - wins,
            "win_rate": round(win_rate * 100, 1),
            "profit_factor": round(pf, 2),
            "gross_wins": round(gross_wins, 2),
            "gross_losses": round(gross_losses, 2),
        },
    }


# ---------------------------------------------------------------------------
# HTML template
# ---------------------------------------------------------------------------

HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>BTC Momentum Bot</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: #0d0d0d; color: #e0e0e0; font-family: 'SF Mono', 'Fira Code', monospace; font-size: 13px; }
  header { background: #111; border-bottom: 1px solid #222; padding: 16px 24px; display: flex; align-items: center; gap: 24px; }
  header h1 { font-size: 16px; color: #fff; font-weight: 600; letter-spacing: 0.5px; }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: #22c55e; animation: pulse 2s infinite; }
  @keyframes pulse { 0%,100%{opacity:1} 50%{opacity:.4} }
  .pnl { font-size: 22px; font-weight: 700; }
  .pnl.pos { color: #22c55e; }
  .pnl.neg { color: #ef4444; }
  .grid { display: grid; grid-template-columns: 1fr 1fr 1fr 1fr 1fr; gap: 12px; padding: 16px 24px; }
  .card { background: #111; border: 1px solid #222; border-radius: 8px; padding: 16px; }
  .card .label { color: #666; font-size: 11px; text-transform: uppercase; letter-spacing: 1px; margin-bottom: 6px; }
  .card .value { font-size: 20px; font-weight: 700; color: #fff; }
  .card .value.green { color: #22c55e; }
  .card .value.red { color: #ef4444; }
  .card .value.yellow { color: #f59e0b; }
  section { padding: 0 24px 20px; }
  section h2 { color: #888; font-size: 11px; text-transform: uppercase; letter-spacing: 1px; margin-bottom: 10px; margin-top: 20px; }
  table { width: 100%; border-collapse: collapse; }
  th { color: #555; font-size: 11px; text-align: left; padding: 6px 10px; border-bottom: 1px solid #1a1a1a; text-transform: uppercase; letter-spacing: 0.5px; }
  td { padding: 7px 10px; border-bottom: 1px solid #181818; }
  tr:hover td { background: #151515; }
  .badge { display: inline-block; padding: 2px 7px; border-radius: 4px; font-size: 11px; font-weight: 600; }
  .badge.YES { background: #1a3a2a; color: #22c55e; }
  .badge.NO  { background: #3a1a1a; color: #ef4444; }
  .badge.profit { background: #1a3a2a; color: #22c55e; }
  .badge.stop   { background: #3a1a1a; color: #ef4444; }
  .badge.settled{ background: #1a1a3a; color: #818cf8; }
  .badge.time   { background: #2a2a1a; color: #f59e0b; }
  .badge.open-pos { background: #1a2a3a; color: #38bdf8; }
  .pos-pnl { font-weight: 600; }
  .pos-pnl.pos { color: #22c55e; }
  .pos-pnl.neg { color: #ef4444; }
  #updated { color: #333; font-size: 11px; margin-left: auto; }
  .open-card { background: #111; border: 1px solid #1e3a5f; border-radius: 8px; padding: 14px 16px; margin-bottom: 8px; }
  .open-card .ticker { color: #38bdf8; font-weight: 600; font-size: 13px; }
  .open-card .meta { color: #555; margin-top: 4px; }
  .no-open { color: #333; font-style: italic; padding: 12px 0; }
  .chart-wrap { background: #111; border: 1px solid #222; border-radius: 8px; margin: 0 24px 0; padding: 16px; }
  canvas { display: block; width: 100%; }
</style>
</head>
<body>
<header>
  <div class="dot"></div>
  <h1>BTC Momentum Bot — DRY RUN</h1>
  <div id="pnl-header" class="pnl">$0.00</div>
  <div id="updated">&mdash;</div>
</header>

<div class="grid">
  <div class="card"><div class="label">Wallet Balance</div><div id="s-wallet" class="value">$200.00</div></div>
  <div class="card"><div class="label">Session PnL</div><div id="s-pnl" class="value">$0.00</div></div>
  <div class="card"><div class="label">Total Trades</div><div id="s-trades" class="value">0</div></div>
  <div class="card"><div class="label">Win Rate</div><div id="s-wr" class="value">—</div></div>
  <div class="card"><div class="label">Profit Factor</div><div id="s-pf" class="value">—</div></div>
</div>

<div class="chart-wrap">
  <div style="color:#555;font-size:11px;text-transform:uppercase;letter-spacing:1px;margin-bottom:10px">Session PnL</div>
  <canvas id="pnl-chart" height="120"></canvas>
</div>

<section>
  <h2>Open Positions</h2>
  <div id="open-positions"><div class="no-open">No open positions</div></div>

  <h2>Recent Trades</h2>
  <table>
    <thead>
      <tr>
        <th>Time</th><th>Side</th><th>Ticker</th><th>Entry</th><th>Exit</th>
        <th>PnL</th><th>Reason</th><th>Session PnL</th>
      </tr>
    </thead>
    <tbody id="trade-table"></tbody>
  </table>
</section>

<script>
function drawChart(curve) {
  const canvas = document.getElementById('pnl-chart');
  const dpr = window.devicePixelRatio || 1;
  const W = canvas.parentElement.clientWidth - 32;
  const H = 120;
  canvas.width = W * dpr;
  canvas.height = H * dpr;
  canvas.style.width = W + 'px';
  canvas.style.height = H + 'px';
  const ctx = canvas.getContext('2d');
  ctx.scale(dpr, dpr);

  if (curve.length < 2) {
    ctx.fillStyle = '#333';
    ctx.font = '12px monospace';
    ctx.fillText('Waiting for trades...', W/2 - 70, H/2);
    return;
  }

  const vals = curve.map(p => p.pnl);
  const times = curve.map(p => p.t);
  const minV = Math.min(...vals, 0);
  const maxV = Math.max(...vals, 0);
  const range = maxV - minV || 1;
  const pad = { top: 10, bottom: 24, left: 10, right: 10 };
  const cW = W - pad.left - pad.right;
  const cH = H - pad.top - pad.bottom;

  const xOf = i => pad.left + (i / (vals.length - 1)) * cW;
  const yOf = v => pad.top + (1 - (v - minV) / range) * cH;

  // Zero line
  const y0 = yOf(0);
  ctx.strokeStyle = '#2a2a2a';
  ctx.lineWidth = 1;
  ctx.setLineDash([4, 4]);
  ctx.beginPath(); ctx.moveTo(pad.left, y0); ctx.lineTo(pad.left + cW, y0); ctx.stroke();
  ctx.setLineDash([]);

  // Filled area
  const grad = ctx.createLinearGradient(0, pad.top, 0, pad.top + cH);
  const lastVal = vals[vals.length - 1];
  if (lastVal >= 0) {
    grad.addColorStop(0, 'rgba(34,197,94,0.25)');
    grad.addColorStop(1, 'rgba(34,197,94,0.02)');
  } else {
    grad.addColorStop(0, 'rgba(239,68,68,0.02)');
    grad.addColorStop(1, 'rgba(239,68,68,0.25)');
  }
  ctx.beginPath();
  ctx.moveTo(xOf(0), y0);
  vals.forEach((v, i) => ctx.lineTo(xOf(i), yOf(v)));
  ctx.lineTo(xOf(vals.length - 1), y0);
  ctx.closePath();
  ctx.fillStyle = grad;
  ctx.fill();

  // Line
  ctx.beginPath();
  ctx.strokeStyle = lastVal >= 0 ? '#22c55e' : '#ef4444';
  ctx.lineWidth = 2;
  ctx.lineJoin = 'round';
  vals.forEach((v, i) => i === 0 ? ctx.moveTo(xOf(i), yOf(v)) : ctx.lineTo(xOf(i), yOf(v)));
  ctx.stroke();

  // Y axis labels
  ctx.fillStyle = '#444';
  ctx.font = '10px monospace';
  ctx.textAlign = 'left';
  const fmt = v => (v >= 0 ? '+' : '') + '$' + v.toFixed(2);
  ctx.fillText(fmt(maxV), pad.left + 2, pad.top + 10);
  ctx.fillText(fmt(minV), pad.left + 2, pad.top + cH - 2);
  ctx.fillText('$0.00', pad.left + 2, y0 - 3);

  // Last value dot
  const lx = xOf(vals.length - 1), ly = yOf(lastVal);
  ctx.beginPath();
  ctx.arc(lx, ly, 4, 0, Math.PI * 2);
  ctx.fillStyle = lastVal >= 0 ? '#22c55e' : '#ef4444';
  ctx.fill();

  // Time labels
  ctx.fillStyle = '#333';
  ctx.textAlign = 'center';
  if (times.length > 1) {
    ctx.fillText(times[1], xOf(0), H - 6);
    ctx.fillText(times[times.length - 1], xOf(vals.length - 1), H - 6);
  }
}

async function refresh() {
  try {
    const r = await fetch('/api/data');
    const d = await r.json();

    const STARTING_WALLET = 200.00;
    const pnl = d.session_pnl;
    const wallet = STARTING_WALLET + pnl;
    const pnlStr = (pnl >= 0 ? '+' : '') + '$' + pnl.toFixed(2);
    const pnlClass = pnl >= 0 ? 'pos' : 'neg';

    document.getElementById('pnl-header').textContent = pnlStr;
    document.getElementById('pnl-header').className = 'pnl ' + pnlClass;
    document.getElementById('s-wallet').textContent = '$' + wallet.toFixed(2);
    document.getElementById('s-wallet').className = 'value ' + (wallet >= STARTING_WALLET ? 'green' : 'red');
    document.getElementById('s-pnl').textContent = pnlStr;
    document.getElementById('s-pnl').className = 'value ' + (pnl >= 0 ? 'green' : 'red');
    document.getElementById('s-trades').textContent = d.stats.total_trades;
    document.getElementById('s-wr').textContent = d.stats.win_rate + '%';
    document.getElementById('s-wr').className = 'value ' + (d.stats.win_rate >= 55 ? 'green' : 'yellow');
    document.getElementById('s-pf').textContent = d.stats.profit_factor.toFixed(2);
    document.getElementById('s-pf').className = 'value ' + (d.stats.profit_factor >= 1 ? 'green' : 'red');

    // Open positions
    const opDiv = document.getElementById('open-positions');
    if (d.open.length === 0) {
      opDiv.innerHTML = '<div class="no-open">No open positions</div>';
    } else {
      opDiv.innerHTML = d.open.map(p => `
        <div class="open-card">
          <span class="badge ${p.side}">${p.side}</span>
          <span class="ticker"> ${p.ticker}</span>
          <div class="meta">entry=${p.entry.toFixed(3)} &nbsp;|&nbsp; fv=${p.fv.toFixed(3)} &nbsp;|&nbsp; $${p.bet.toFixed(2)} (${p.contracts.toFixed(1)} contracts) &nbsp;|&nbsp; spot=$${Number(p.spot).toLocaleString()} strike=$${Number(p.strike).toLocaleString()} (${p.moneyness})</div>
          <div class="meta">${p.reason}</div>
        </div>
      `).join('');
    }

    // Trade table
    const tbody = document.getElementById('trade-table');
    tbody.innerHTML = d.trades.map(t => {
      const pnlC = t.pnl >= 0 ? 'pos' : 'neg';
      const pnlS = (t.pnl >= 0 ? '+' : '') + '$' + t.pnl.toFixed(2);
      const sessC = t.session_pnl >= 0 ? 'pos' : 'neg';
      const sessS = (t.session_pnl >= 0 ? '+' : '') + '$' + t.session_pnl.toFixed(2);
      const exitStr = t.exit !== null ? t.exit.toFixed(3) : '—';
      return `<tr>
        <td>${t.time}</td>
        <td><span class="badge ${t.side}">${t.side}</span></td>
        <td style="color:#888;font-size:11px">${t.ticker}</td>
        <td>${t.entry.toFixed(3)}</td>
        <td>${exitStr}</td>
        <td class="pos-pnl ${pnlC}">${pnlS}</td>
        <td><span class="badge ${t.reason}">${t.reason}</span></td>
        <td class="pos-pnl ${sessC}">${sessS}</td>
      </tr>`;
    }).join('');

    drawChart(d.pnl_curve);
    document.getElementById('updated').textContent = 'Updated ' + new Date().toLocaleTimeString();
  } catch(e) { console.error(e); }
}

refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    log_path: Path = LOG_PATH

    def do_GET(self):
        if self.path == "/api/data":
            data = parse_log(self.log_path)
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", len(body))
            self.end_headers()
            self.wfile.write(body)
        elif self.path in ("/", "/index.html"):
            body = HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", len(body))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass  # suppress request logs


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=5050)
    parser.add_argument("--log", type=Path, default=LOG_PATH)
    args = parser.parse_args()

    Handler.log_path = args.log
    server = HTTPServer(("0.0.0.0", args.port), Handler)
    print(f"Dashboard running at http://localhost:{args.port}")
    print(f"Reading log: {args.log}")
    print("Ctrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
