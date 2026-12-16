import os, sys, time, signal, threading, datetime, logging
import yaml
import pandas as pd
import xlwings as xw

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from api_helper import NorenApiPy

logging.basicConfig(level=logging.INFO)

# ---------------- config ----------------
EXCH         = "MCX"                        
tradingsymbol = "NATURALGAS23DEC26C560"   # any option symbol of the same expiry
CENTER_STRIKE = "337.80"                 # chain is built around this strike
COUNT        = "10"                      # strikes each side
REFRESH_SEC  = 1
EXCEL_FILE   = os.path.abspath("option_chain.xlsx")

# ---------------- shared state ----------------
TICKS = {}                 # "MCX|586593" -> latest merged fields
TOKEN_MAP = {}             # "MCX|586593" -> (strike(float), "CE"/"PE", tsym)
LOCK = threading.Lock()
socket_opened = False

FIELDS = ["lp", "pc", "o", "h", "l", "c", "v", "oi", "bp1", "sp1", "bq1", "sq1", "ltq", "ap"]


class ProgramKilled(Exception):
    pass

def signal_handler(signum, frame):
    raise ProgramKilled


# ---------------- websocket callbacks ----------------
def event_handler_order_update(message):
    print("order event:", message)

def event_handler_quote_update(msg):
    # 'tk' = first touchline snapshot, 'tf' = incremental updates
    if msg.get("t") not in ("tk", "tf"):
        return
    key = f"{msg['e']}|{msg['tk']}"
    if key not in TOKEN_MAP:
        return
    upd = {f: msg[f] for f in FIELDS if f in msg}
    if "ft" in msg:
        upd["ft"] = datetime.datetime.fromtimestamp(int(msg["ft"])).strftime("%H:%M:%S")
    with LOCK:
        TICKS.setdefault(key, {}).update(upd)

def open_callback():
    global socket_opened
    socket_opened = True
    print("websocket connected, subscribing", len(TOKEN_MAP), "tokens")
    api.subscribe(list(TOKEN_MAP.keys()), feed_type="t")   # touchline: lp, pc, oi, v, bp1, sp1...


# ---------------- build chain ----------------
def load_chain():
    ret = api.get_option_chain(exchange=EXCH, tradingsymbol=tradingsymbol,
                               strikeprice=CENTER_STRIKE, count=COUNT)
    if not ret or ret.get("stat") != "Ok":
        raise RuntimeError(f"GetOptionChain failed: {ret}")
    for r in ret["values"]:
        TOKEN_MAP[f"{r['exch']}|{r['token']}"] = (float(r["strprc"]), r["optt"], r["tsym"])
    print(f"Loaded {len(TOKEN_MAP)} contracts")


COLS = ["OI", "Volume", "Chg%", "Bid", "Ask", "LTP"]
SRC  = ["oi", "v",      "pc",   "bp1", "sp1", "lp"]
HEADER = [f"CE {c}" for c in COLS] + ["STRIKE"] + [f"PE {c}" for c in reversed(COLS)]

def build_rows():
    with LOCK:
        snap = {k: dict(v) for k, v in TICKS.items()}
    by_strike = {}
    for key, (strike, side, _) in TOKEN_MAP.items():
        by_strike.setdefault(strike, {})[side] = snap.get(key, {})
    rows = []
    for strike in sorted(by_strike):
        ce = by_strike[strike].get("CE", {})
        pe = by_strike[strike].get("PE", {})
        ce_vals = [pd.to_numeric(ce.get(s), errors="coerce") for s in SRC]
        pe_vals = [pd.to_numeric(pe.get(s), errors="coerce") for s in reversed(SRC)]
        row = ce_vals + [strike] + pe_vals
        rows.append([None if pd.isna(x) else float(x) for x in row])
    return rows


# ---------------- excel ----------------
def open_excel():
    if os.path.exists(EXCEL_FILE):
        wb = xw.Book(EXCEL_FILE)
    else:
        wb = xw.Book()
        wb.save(EXCEL_FILE)
    try:
        sht = wb.sheets["Live"]
    except Exception:
        sht = wb.sheets.add("Live")
    return wb, sht


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    api = NorenApiPy()
    with open("../cred.yml") as f:
        cred = yaml.load(f, Loader=yaml.FullLoader)

    ret = api.injectOAuthHeader(cred["Access_token"], cred["UID"], cred["Account_ID"])
    if ret is None:
        sys.exit("OAuth header injection failed")
    api.set_credentials(cred["Access_token"], cred["UID"], cred["Account_ID"])

    load_chain()                                   # REST first, so tokens are ready for subscribe

    wb, sht = open_excel()
    sht.range("A1").value = HEADER

    api.start_websocket(order_update_callback=event_handler_order_update,
                        subscribe_callback=event_handler_quote_update,
                        socket_open_callback=open_callback)

    while not socket_opened:
        time.sleep(0.2)

    try:
        while True:
            time.sleep(REFRESH_SEC)
            rows = build_rows()
            try:
                sht.range("A2").value = rows       # one bulk write = fast
            except Exception as e:
                print("excel write error:", e)
    except ProgramKilled:
        print("Stopping...")
        try:
            api.close_websocket()
        except Exception:
            pass
