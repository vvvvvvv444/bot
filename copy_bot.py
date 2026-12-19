"""
Copy Trading Bot (PAPER) - Solana
Segue alcuni wallet pubblici e ricrea le loro operazioni in SIMULAZIONE
(soldi finti, nessun wallet tuo collegato).
- Compra quando il wallet compra, vende quando il wallet vende
- Il prezzo e' quello del momento in cui il bot se ne accorge (ritardo reale)
- Costo simulato 5% per ogni acquisto e vendita
"""
import json
import os
import subprocess
import time
from pathlib import Path

import requests

# ================= CONFIG =================
WALLETS = {
    "Thokani": "2QrfK8gf3vBcFfuaCJbFxGk3w1JxwjamGE9aGwdQHFas",
    "Bishop_eth": "Bp1DVXsQ1NNb2vMNowPvwiU3bWaw5AepbS9t3cMAeuwX",
}
RPC_URL = os.getenv("RPC_URL") or "https://api.mainnet-beta.solana.com"
RUN_MINUTES = float(os.getenv("RUN_MINUTES", "0"))  # 0 = un solo giro
POLL_INTERVAL = 45     # secondi tra un controllo dei wallet e l'altro
MARK_EVERY = 60        # aggiorna i prezzi delle posizioni ogni 60 s
PUSH_EVERY = 600       # salva su GitHub ogni 10 minuti

BUDGET = 100           # capitale finto totale
COPY_SIZE = 10         # importo finto per ogni acquisto copiato
MAX_POSITIONS = 10
MIN_LIQUIDITY_USD = 10_000
STOP_LOSS = -0.30
MAX_HOLD_HOURS = 48
MAX_DAILY_LOSS = 30
SLIPPAGE = 0.05

STATE_FILE = Path("copy_state.json")
DEX = "https://api.dexscreener.com"
SOL_MINT = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
QUOTES = {SOL_MINT, USDC, USDT}
TG_TOKEN = os.getenv("TG_TOKEN")
TG_CHAT_ID = os.getenv("TG_CHAT_ID")
# ==========================================


def log(msg):
    print(time.strftime("[%H:%M:%S]"), msg, flush=True)


def notify(msg):
    log(msg)
    if TG_TOKEN and TG_CHAT_ID:
        try:
            requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={"chat_id": TG_CHAT_ID, "text": msg},
                timeout=10,
            )
        except requests.RequestException:
            pass


def get_json(url):
    try:
        r = requests.get(url, timeout=15, headers={"Accept": "application/json"})
        if r.status_code == 200:
            return r.json()
    except (requests.RequestException, ValueError):
        pass
    return None


def rpc(method, params):
    try:
        r = requests.post(RPC_URL, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                         "params": params}, timeout=20)
        if r.status_code == 200:
            return r.json().get("result")
        log(f"rpc {method}: errore HTTP {r.status_code}")
    except (requests.RequestException, ValueError) as e:
        log(f"rpc {method}: {e}")
    return None


# ---------- stato ----------
def fresh_state():
    return {"strategy": "copy1", "balance": BUDGET, "positions": {}, "history": [],
            "wallets": {}, "day": time.strftime("%Y-%m-%d"), "day_pnl": 0.0}


def load_state():
    s = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else fresh_state()
    for name, addr in WALLETS.items():
        w = s["wallets"].setdefault(name, {})
        if w.get("address") != addr:
            w.clear()
            w.update({"address": addr, "last_sig": None, "seen_tx": 0, "swaps": 0,
                      "copied": 0, "skipped": 0, "errors": 0, "fails": 0, "last_check": 0})
    return s


def save_state(s):
    s["meta"] = {"last_run": int(time.time()), "mode": "PAPER", "budget": BUDGET,
                 "copy_size": COPY_SIZE, "max_positions": MAX_POSITIONS,
                 "stop_loss": STOP_LOSS, "max_daily_loss": MAX_DAILY_LOSS}
    STATE_FILE.write_text(json.dumps(s, indent=2))


def git_push():
    def run(*a):
        return subprocess.run(a, capture_output=True, text=True)
    try:
        run("git", "add", "copy_state.json")
        if run("git", "commit", "-m", "copy stato").returncode != 0:
            return
        if run("git", "pull", "--rebase", "--autostash").returncode != 0:
            run("git", "rebase", "--abort")
        res = run("git", "push")
        if res.returncode != 0:
            log(f"push fallito: {res.stderr.strip()[:200]}")
    except Exception as e:
        log(f"git non disponibile: {e}")


# ---------- prezzi ----------
def pairs_for(addresses):
    out = []
    for i in range(0, len(addresses), 30):
        chunk = ",".join(addresses[i:i + 30])
        data = get_json(f"{DEX}/tokens/v1/solana/{chunk}") or []
        out.extend(data)
    return out


def best_pair(pairs, mint):
    mine = [p for p in pairs if p["baseToken"]["address"] == mint]
    return max(mine, key=lambda p: (p.get("liquidity") or {}).get("usd", 0), default=None)


# ---------- lettura transazioni ----------
def parse_tx(tx, wallet):
    """Ritorna lista di (side, mint, frazione_venduta) per gli scambi del wallet."""
    try:
        meta = tx["meta"]
        if meta is None or meta.get("err"):
            return []
        keys = tx["transaction"]["message"]["accountKeys"]
        pubs = [k["pubkey"] if isinstance(k, dict) else k for k in keys]
        sol = 0.0
        if wallet in pubs:
            i = pubs.index(wallet)
            sol = (meta["postBalances"][i] - meta["preBalances"][i]) / 1e9

        def bal(lst):
            d = {}
            for b in lst or []:
                if b.get("owner") == wallet:
                    amt = float((b.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                    d[b["mint"]] = d.get(b["mint"], 0.0) + amt
            return d

        pre, post = bal(meta.get("preTokenBalances")), bal(meta.get("postTokenBalances"))
        quote_sol = sol + post.get(SOL_MINT, 0) - pre.get(SOL_MINT, 0)
        quote_usd = (post.get(USDC, 0) - pre.get(USDC, 0)) + (post.get(USDT, 0) - pre.get(USDT, 0))
        events = []
        for mint in set(pre) | set(post):
            if mint in QUOTES:
                continue
            d = post.get(mint, 0) - pre.get(mint, 0)
            if d > 0 and (quote_sol < -0.005 or quote_usd < -1):
                events.append(("buy", mint, 0.0))
            elif d < 0 and (quote_sol > 0.005 or quote_usd > 1):
                before = pre.get(mint, 0)
                events.append(("sell", mint, min(1.0, -d / before) if before else 1.0))
        return events
    except (KeyError, TypeError, ValueError, IndexError):
        return []


# ---------- operazioni copiate ----------
def sell_fraction(s, key, price, frac):
    pos = s["positions"][key]
    qty = pos["qty"] * frac
    cost = pos["cost"] * frac
    value = qty * price * (1 - SLIPPAGE)
    pnl = value - cost
    pos["qty"] -= qty
    pos["cost"] -= cost
    pos["realized"] = pos.get("realized", 0.0) + pnl
    s["balance"] += value
    s["day_pnl"] += pnl
    notify(f"COPIA {pos['wallet']}: vendita parziale {pos['symbol']} ({frac:.0%}) | {pnl:+.2f}$")


def close_position(s, key, price, reason):
    pos = s["positions"].pop(key)
    value = pos["qty"] * price * (1 - SLIPPAGE)
    pnl = value - pos["cost"]
    total = pos.get("realized", 0.0) + pnl
    s["balance"] += value
    s["day_pnl"] += pnl
    s["history"].append({"wallet": pos["wallet"], "symbol": pos["symbol"],
                         "pnl": round(total, 2), "reason": reason, "ts": int(time.time())})
    notify(f"COPIA {pos['wallet']}: chiusa {pos['symbol']} | {reason} | {total:+.2f}$")


def handle_event(s, name, side, mint, frac):
    w = s["wallets"][name]
    key = f"{name}:{mint}"
    p = best_pair(pairs_for([mint]), mint)
    price = float(p["priceUsd"]) if p and p.get("priceUsd") else None

    if side == "buy":
        if key in s["positions"]:
            return
        liq = ((p or {}).get("liquidity") or {}).get("usd", 0)
        why = None
        if price is None:
            why = "prezzo non disponibile"
        elif liq < MIN_LIQUIDITY_USD:
            why = f"liquidita' bassa ({liq:.0f}$)"
        elif len(s["positions"]) >= MAX_POSITIONS or s["balance"] < COPY_SIZE:
            why = "budget o posizioni esaurite"
        elif s["day_pnl"] <= -MAX_DAILY_LOSS:
            why = "limite perdita giornaliera"
        if why:
            w["skipped"] += 1
            log(f"{name}: acquisto non copiato ({why})")
            return
        entry = price * (1 + SLIPPAGE)
        s["balance"] -= COPY_SIZE
        s["positions"][key] = {"wallet": name, "mint": mint, "symbol": p["baseToken"]["symbol"],
                               "entry": entry, "entry_mkt": price, "cost": COPY_SIZE,
                               "qty": COPY_SIZE / entry, "ts": time.time(), "last": price,
                               "last_seen": time.time(), "realized": 0.0}
        w["copied"] += 1
        notify(f"COPIA {name}: acquisto {p['baseToken']['symbol']} a {price} | {COPY_SIZE}$ finti")
    else:
        pos = s["positions"].get(key)
        if not pos:
            return
        px = price if price is not None else pos.get("last", pos["entry_mkt"])
        if frac >= 0.9:
            close_position(s, key, px, f"{name} ha venduto")
        else:
            sell_fraction(s, key, px, frac)


def poll_wallet(s, name):
    w = s["wallets"][name]
    params = {"limit": 20, "commitment": "confirmed"}
    if w["last_sig"]:
        params["until"] = w["last_sig"]
    else:
        params["limit"] = 1
    sigs = rpc("getSignaturesForAddress", [w["address"], params])
    if sigs is None:
        w["errors"] += 1
        return
    w["last_check"] = int(time.time())
    if not sigs:
        return
    if not w["last_sig"]:
        w["last_sig"] = sigs[0]["signature"]  # parto da adesso: nessuna copia del passato
        return
    last_ok = None
    for item in reversed(sigs):
        sig = item["signature"]
        if item.get("err"):
            last_ok = sig
            continue
        tx = rpc("getTransaction", [sig, {"encoding": "jsonParsed", "commitment": "confirmed",
                                          "maxSupportedTransactionVersion": 0}])
        if tx is None:
            w["fails"] += 1
            if w["fails"] >= 5:  # transazione illeggibile: la salto
                w["fails"] = 0
                last_ok = sig
                continue
            break
        w["fails"] = 0
        w["seen_tx"] += 1
        for side, mint, frac in parse_tx(tx, w["address"]):
            w["swaps"] += 1
            handle_event(s, name, side, mint, frac)
        last_ok = sig
        time.sleep(0.3)
    if last_ok:
        w["last_sig"] = last_ok


def mark_positions(s):
    if not s["positions"]:
        return
    pairs = pairs_for(sorted({p["mint"] for p in s["positions"].values()}))
    now = time.time()
    for key in list(s["positions"]):
        pos = s["positions"][key]
        p = best_pair(pairs, pos["mint"])
        if not p or not p.get("priceUsd"):
            if now - pos.get("last_seen", pos["ts"]) > 3600:
                close_position(s, key, 0.0, "token sparito (-100%)")
            continue
        price = float(p["priceUsd"])
        pos["last"] = price
        pos["last_seen"] = now
        change = price / pos["entry_mkt"] - 1
        if change <= STOP_LOSS:
            close_position(s, key, price, f"stop loss {change:+.0%}")
        elif (now - pos["ts"]) / 3600 >= MAX_HOLD_HOURS:
            close_position(s, key, price, f"tempo massimo ({change:+.0%})")


def main():
    s = load_state()
    deadline = time.time() + RUN_MINUTES * 60
    if RUN_MINUTES > 0:
        notify("Copy bot avviato (PAPER TRADING, nessun fondo reale)")
    last_mark = last_push = 0.0
    while True:
        try:
            today = time.strftime("%Y-%m-%d")
            if s["day"] != today:
                s["day"], s["day_pnl"] = today, 0.0
            for name in WALLETS:
                poll_wallet(s, name)
            if time.time() - last_mark >= MARK_EVERY:
                mark_positions(s)
                last_mark = time.time()
            save_state(s)
            if time.time() - last_push >= PUSH_EVERY:
                git_push()
                last_push = time.time()
        except Exception as e:
            log(f"errore: {e}")
        if RUN_MINUTES <= 0 or time.time() + POLL_INTERVAL >= deadline:
            break
        time.sleep(POLL_INTERVAL)
    try:
        save_state(s)
    except Exception as e:
        log(f"errore finale: {e}")
    git_push()


if __name__ == "__main__":
    main()
