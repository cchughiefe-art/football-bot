"""
Global Football Bot v2 — merged with curl-based SportyBet fetch
Target: 256 MB container, Python 3.14

MERGE NOTES (vs Global Football Bot v2):
  [FIX]  SportyBet pcUpcomingEvents now fetched via curl (GET primary, POST
         fallback) instead of requests.Session(). CloudFront serves curl
         normally but returns an empty 202 to plain requests/urllib traffic.
         This is the behavior proven in the standalone curl main.py.
  [FIX]  pcUpcomingEvents params corrected to match what the API actually
         accepts: sportId + marketId + option=1 + pageSize + pageNum.
         Dropped productId / timeline / order / 60100 — script 1 proved the
         minimal set returns 200 (diagnostic with the old set was 422 "Invalid").
  [FIX]  SB_PAGE_SIZE default 100 (script 1 confirmed pageSize=100 works;
         v2's "50 cap" comment was stale).
  [KEEP] DIAGNOSE=1 is a health check: exercises the SportyBet pipeline
         (fetch → select → booking code) in isolation and reports the
         result to Telegram. Does not touch BSD, the model, or the DB.
         Sleeps 1h before exiting so a forgotten env var can't hot-loop
         if the supervisor restarts the process.
  [KEEP] Everything else from v2: BSD, Dixon-Coles, time decay, DB,
         Telegram, booking-code POST, main loop.
  [NEW]  run_bot(): one-time setup guarded by setup_done so a transient
         boot failure (DB not writable, network down) retries on the next
         cycle instead of killing the process.
"""
import os
import time
import math
import re
import json
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from difflib import get_close_matches
from urllib.parse import urlencode
import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ==========================================
# 1. CONFIGURATION
# ==========================================
TELEGRAM_TOKEN   = os.environ.get("TELEGRAM_TOKEN", "YOUR_TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID")
BSD_API_KEY      = os.environ.get("BSD_API_KEY", "YOUR_BSD_KEY")

SPORTYBET_REGION = os.environ.get("SPORTYBET_REGION", "ng").lower()
ENABLE_SPORTYBET = os.environ.get("ENABLE_SPORTYBET", "true").lower() == "true"

# Anonymous session cookies only. NEVER paste accessToken / refreshToken / userId / phone.
SPORTYBET_COOKIE = os.environ.get("SPORTYBET_COOKIE", "").strip()

DB_NAME     = "football_data.db"
BSD_HEADERS = {"Authorization": f"Token {BSD_API_KEY}"}

# Model / behaviour tuning
MIN_ODDS       = float(os.environ.get("MIN_ODDS", "1.18"))
MAX_ODDS       = float(os.environ.get("MAX_ODDS", "2.50"))
MIN_PROB       = float(os.environ.get("MIN_PROB", "0.55"))
TICKET_SIZE    = int(os.environ.get("TICKET_SIZE", "10"))
DAYS_AHEAD     = int(os.environ.get("DAYS_AHEAD", "7"))
DIXON_RHO      = float(os.environ.get("DIXON_RHO", "-0.13"))
HALFLIFE_DAYS  = float(os.environ.get("HALFLIFE_DAYS", "180"))
MAX_SB_PAGES   = int(os.environ.get("MAX_SB_PAGES", "3"))
SB_PAGE_SIZE   = int(os.environ.get("SB_PAGE_SIZE", "100"))
SLEEP_HOURS    = int(os.environ.get("SLEEP_HOURS", "12"))

# Params that pcUpcomingEvents actually accepts (validated against script 1
# and against the API: bad params → 422 "Invalid", missing option → 422).
SB_SPORT_ID  = "sr:sport:1"
SB_MARKET_ID = "1,18,10,29,11,26,36,14"

LEAGUE_MAP   = {}
_TEAM_STATS  = {}         # {team: [weighted_scored, weighted_conceded, total_weight]}
_LEAGUE_HOME = 1.35       # fallback until preload runs
_LEAGUE_AWAY = 1.15

SESSION = requests.Session()   # persistent connection pool (BSD, Telegram, booking)

# ==========================================
# 2. CORE HELPERS
# ==========================================
def poisson_pmf(k, lam):
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return (math.exp(-lam) * (lam ** k)) / math.factorial(k)


def send_telegram_message(text):
    if TELEGRAM_TOKEN == "YOUR_TELEGRAM_TOKEN" or TELEGRAM_CHAT_ID == "YOUR_CHAT_ID":
        print("[!] Telegram not configured. Preview:", text[:300])
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for i in range(0, len(text), 4000):
        chunk = text[i:i + 4000]
        try:
            SESSION.post(url, json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": chunk,
                "parse_mode": "Markdown",
            }, timeout=15)
        except Exception as e:
            print(f"Telegram Error: {e}")
        time.sleep(0.3)


def format_date(date_val):
    if not date_val:
        return "TBD"
    try:
        dt = datetime.fromisoformat(str(date_val).replace("Z", "+00:00"))
        return dt.strftime("%a, %d %b %H:%M UTC")
    except Exception:
        return str(date_val)[:16]


def normalize_team(name):
    if not name:
        return ""
    name = name.lower().strip()
    for token in [" fc", " afc", " cf", " sc", " ac", " as", " ss", " us",
                  " club", " calcio", " football club", " de futbol", " de fútbol"]:
        name = name.replace(token, "")
    replacements = {
        "man utd": "manchester united",
        "man united": "manchester united",
        "man city": "manchester city",
        "newcastle utd": "newcastle",
        "tottenham hotspur": "tottenham",
        "wolverhampton": "wolves",
        "nottingham forest": "nottm forest",
        "sheffield utd": "sheffield united",
        "sheffield wed": "sheffield wednesday",
        "west brom": "west bromwich albion",
        "west ham utd": "west ham",
        "atletico madrid": "atl madrid",
        "athletic bilbao": "ath bilbao",
        "real betis": "betis",
        "real sociedad": "sociedad",
        "borussia dortmund": "dortmund",
        "borussia monchengladbach": "mgladbach",
        "bayern munich": "bayern munchen",
        "psg": "paris saint germain",
        "inter": "internazionale",
        "ac milan": "milan",
    }
    for old, new in replacements.items():
        if name == old:
            return new
    name = re.sub(r"[^a-z0-9 ]", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name


def load_league_map():
    global LEAGUE_MAP
    print("Loading league names from BSD...")
    for offset in range(0, 1000, 100):
        url = "https://sports.bzzoiro.com/api/v2/leagues/"
        try:
            res = SESSION.get(url, headers=BSD_HEADERS,
                              params={"limit": 100, "offset": offset}, timeout=20)
            if res.status_code != 200:
                break
            data = res.json()
            leagues = data.get("results", []) if isinstance(data, dict) else data
            if not leagues:
                break
            for lg in leagues:
                lid = lg.get("id")
                nm = lg.get("name") or lg.get("title") or f"League {lid}"
                if lid:
                    LEAGUE_MAP[int(lid)] = nm
        except Exception as e:
            print(f"League map error: {e}")
            break
    print(f"Loaded {len(LEAGUE_MAP)} league names.")


def get_league_name(league_id):
    if not league_id:
        return "Global League"
    try:
        return LEAGUE_MAP.get(int(league_id), f"League #{league_id}")
    except (ValueError, TypeError):
        return "Global League"


# ==========================================
# 3. DATABASE
# ==========================================
def init_db():
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS matches (
            fixture_id TEXT PRIMARY KEY,
            date TEXT,
            home_team TEXT,
            away_team TEXT,
            home_goals INTEGER,
            away_goals INTEGER
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_m_teams ON matches(home_team, away_team)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_m_date  ON matches(date)")

    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='pending_bets'")
    if cur.fetchone():
        cur.execute("PRAGMA table_info(pending_bets)")
        cols = [row[1] for row in cur.fetchall()]
        if "event_id" not in cols:
            cur.execute("DROP TABLE pending_bets")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS pending_bets (
            bet_id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id TEXT,
            event_id TEXT,
            home_team TEXT,
            away_team TEXT,
            market TEXT,
            status TEXT DEFAULT 'PENDING'
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_pb_ticket ON pending_bets(ticket_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_pb_status ON pending_bets(status)")
    conn.commit()
    conn.close()


# ==========================================
# 4. TEAM STRENGTH (time-decay, loaded once)
# ==========================================
def _time_weight(date_str, now, halflife_days):
    if not date_str:
        return 0.5
    try:
        dt = datetime.fromisoformat(str(date_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except Exception:
        try:
            dt = datetime.strptime(str(date_str)[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except Exception:
            return 0.5
    days = max(0.0, (now - dt).total_seconds() / 86400.0)
    return 0.5 ** (days / halflife_days)


def preload_team_stats():
    global _TEAM_STATS, _LEAGUE_HOME, _LEAGUE_AWAY
    if not os.path.exists(DB_NAME):
        print("[!] No DB file. Run train_historical.py first.")
        return False
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM matches")
    n = cur.fetchone()[0]
    if not n or n < 20:
        conn.close()
        print(f"[!] Only {n or 0} historical matches. Need >=20.")
        return False

    now = datetime.now(timezone.utc)
    stats, tot_h, tot_a, tot_w = {}, 0.0, 0.0, 0.0
    cur.execute("SELECT home_team, away_team, home_goals, away_goals, date FROM matches")
    for home, away, hg, ag, date_str in cur:
        if not home or not away or hg is None or ag is None:
            continue
        w = _time_weight(date_str, now, HALFLIFE_DAYS)
        if w <= 0:
            continue
        for team, gf, ga in ((home, hg, ag), (away, ag, hg)):
            s = stats.setdefault(team, [0.0, 0.0, 0.0])
            s[0] += gf * w
            s[1] += ga * w
            s[2] += w
        tot_h += hg * w
        tot_a += ag * w
        tot_w += w
    conn.close()

    _TEAM_STATS = stats
    if tot_w > 0:
        _LEAGUE_HOME = tot_h / tot_w
        _LEAGUE_AWAY = tot_a / tot_w
    print(f"[i] Loaded {len(stats)} teams from {n} matches. "
          f"League avg: H={_LEAGUE_HOME:.2f} A={_LEAGUE_AWAY:.2f}")
    return True


def get_team_strength(team_name):
    if not team_name:
        return (1.3, 1.3)
    if team_name in _TEAM_STATS:
        s = _TEAM_STATS[team_name]
        if s[2] > 0:
            return (s[0] / s[2], s[1] / s[2])
    close = get_close_matches(team_name, _TEAM_STATS.keys(), n=1, cutoff=0.6)
    if close:
        s = _TEAM_STATS[close[0]]
        if s[2] > 0:
            return (s[0] / s[2], s[1] / s[2])
    return (1.3, 1.3)


# ==========================================
# 5. DIXON-COLES RESEARCH ENGINE
# ==========================================
def _tau(x, y, lh, la, rho):
    if x == 0 and y == 0: return 1.0 - lh * la * rho
    if x == 0 and y == 1: return 1.0 + lh * rho
    if x == 1 and y == 0: return 1.0 + la * rho
    if x == 1 and y == 1: return 1.0 - rho
    return 1.0


def research_match(home, away):
    h_scored, h_conceded = get_team_strength(home)
    a_scored, a_conceded = get_team_strength(away)

    avg_goals  = (_LEAGUE_HOME + _LEAGUE_AWAY) / 2.0 or 1.25
    home_boost = _LEAGUE_HOME / avg_goals
    away_boost = _LEAGUE_AWAY / avg_goals

    h_xg = min(max((h_scored + a_conceded) / 2 * home_boost, 0.15), 5.0)
    a_xg = min(max((a_scored + h_conceded) / 2 * away_boost, 0.15), 5.0)

    m = {
        "Home Win": 0, "Draw": 0, "Away Win": 0,
        "1X (Home or Draw)": 0, "X2 (Draw or Away)": 0, "12 (Home or Away)": 0,
        "Over 1.5": 0, "Under 1.5": 0,
        "Over 2.5": 0, "Under 2.5": 0,
        "Over 3.5": 0, "Under 3.5": 0,
        "GG (Yes)": 0, "NG (No)": 0,
    }

    raw, total = {}, 0.0
    for h in range(6):
        for a in range(6):
            p = poisson_pmf(h, h_xg) * poisson_pmf(a, a_xg) * _tau(h, a, h_xg, a_xg, DIXON_RHO)
            if p < 0:
                p = 0.0
            raw[(h, a)] = p
            total += p

    if total > 0:
        for (h, a), p in raw.items():
            p = p / total
            if h > a:  m["Home Win"] += p
            if h == a: m["Draw"] += p
            if a > h:  m["Away Win"] += p
            if h >= a: m["1X (Home or Draw)"] += p
            if a >= h: m["X2 (Draw or Away)"] += p
            if h != a: m["12 (Home or Away)"] += p
            tot = h + a
            if tot > 1.5: m["Over 1.5"] += p
            else:         m["Under 1.5"] += p
            if tot > 2.5: m["Over 2.5"] += p
            else:         m["Under 2.5"] += p
            if tot > 3.5: m["Over 3.5"] += p
            else:         m["Under 3.5"] += p
            if h > 0 and a > 0: m["GG (Yes)"] += p
            else:               m["NG (No)"] += p

    best_market, best_prob, best_odds = None, 0, 0
    for name, prob in m.items():
        if prob < MIN_PROB:
            continue
        est = round((1 / prob) * 0.95, 2) if prob > 0 else 99.0
        if not (MIN_ODDS <= est <= MAX_ODDS):
            continue
        if prob > best_prob:
            best_prob, best_market, best_odds = prob, name, est

    if not best_market:
        best_market = max(m, key=m.get)
        best_prob   = m[best_market]
        best_odds   = round((1 / best_prob) * 0.95, 2)

    return best_market, best_prob, best_odds


# ==========================================
# 6. BSD FIXTURES
# ==========================================
def fetch_bsd_fixtures(date_from, date_to):
    print(f"Fetching BSD fixtures ({date_from} → {date_to})...")
    url = "https://sports.bzzoiro.com/api/v2/events/"
    try:
        res = SESSION.get(url, headers=BSD_HEADERS,
                          params={"date_from": date_from, "date_to": date_to}, timeout=25)
        if res.status_code == 200:
            data = res.json().get("results", [])
            print(f"BSD returned {len(data)} events.")
            return data
        print(f"BSD HTTP {res.status_code}: {res.text[:160]}")
    except Exception as e:
        print(f"BSD Error: {e}")
    return []


# ==========================================
# 7. SPORTYBET — curl transport, headers, fixtures, lookup
# ==========================================
def _sb_headers():
    h = {
        "Accept":             "application/json, text/plain, */*",
        "Accept-Language":    "en-US,en;q=0.9",
        "Content-Type":       "application/json",
        "Current-Country":    SPORTYBET_REGION.upper(),
        "Origin":             "https://www.sportybet.com",
        "Referer":            f"https://www.sportybet.com/{SPORTYBET_REGION}/sport/football",
        "User-Agent":         ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 (KHTML, like Gecko) "
                               "Chrome/124.0.0.0 Safari/537.36"),
        "sec-ch-ua":          '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
        "sec-ch-ua-mobile":   "?0",
        "sec-ch-ua-platform": '"Windows"',
        "Sec-Fetch-Dest":     "empty",
        "Sec-Fetch-Mode":     "cors",
        "Sec-Fetch-Site":     "same-origin",
        "X-Requested-With":   "XMLHttpRequest",
    }
    if SPORTYBET_COOKIE:
        h["Cookie"] = SPORTYBET_COOKIE
    return h


def _curl_http(method, url, params=None, json_body=None, headers=None, timeout=25):
    """
    Execute an HTTP request via curl and return (status, body, err).

    CloudFront answers plain requests/urllib traffic with an empty 202 on
    pcUpcomingEvents, but serves curl normally — so curl is the transport for
    this endpoint regardless of which Python HTTP client we have available.
    """
    cmd = ["curl", "-sS", "--max-time", str(timeout),
           "-X", method,
           "-w", "\n__HTTP_STATUS__%{http_code}"]
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    if json_body is not None:
        cmd += ["--data-raw", json.dumps(json_body)]
    if params:
        url = f"{url}?{urlencode(params)}"
    cmd.append(url)

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 5)
    except subprocess.TimeoutExpired:
        return 0, "", "curl timed out"
    if proc.returncode != 0:
        return 0, "", (proc.stderr or "curl failed").strip()

    marker = "__HTTP_STATUS__"
    if marker in proc.stdout:
        body, status_str = proc.stdout.rsplit(marker, 1)
        body = body.rstrip("\n")
        try:
            status = int(status_str.strip())
        except ValueError:
            status = 0
    else:
        body, status = proc.stdout, 0
    return status, body, ""


def _sb_upcoming_base(page=None):
    """The exact param set pcUpcomingEvents accepts. Validated against the API."""
    base = {
        "sportId":  SB_SPORT_ID,
        "marketId": SB_MARKET_ID,
        "pageSize": SB_PAGE_SIZE,
        "option":   1,
    }
    if page is not None:
        base["pageNum"] = page
    return base


def fetch_sportybet_events(max_pages=None):
    if max_pages is None:
        max_pages = MAX_SB_PAGES
    print("Fetching SportyBet fixtures (curl)...")
    all_events = []
    url = f"https://www.sportybet.com/api/{SPORTYBET_REGION}/factsCenter/pcUpcomingEvents"

    for page in range(1, max_pages + 1):
        params = _sb_upcoming_base(page)
        params["_t"] = int(time.time() * 1000)
        status, body, err = _curl_http("GET", url, params=params,
                                       headers=_sb_headers(), timeout=25)
        print(f"  Page {page}: GET(curl) → {status} ({len(body)}b)"
              + (f" err={err}" if err else ""))

        if status == 202 or not body.strip():
            post_body = _sb_upcoming_base(page)
            status, body, err = _curl_http("POST", url, json_body=post_body,
                                           headers=_sb_headers(), timeout=25)
            print(f"  Page {page}: POST(curl) → {status} ({len(body)}b)"
                  + (f" err={err}" if err else ""))

        if status != 200:
            print(f"  Body: {body[:300]!r}")
            break

        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            print(f"  Non-JSON response: {body[:300]!r}")
            break

        if data.get("bizCode") != 10000:
            print(f"  bizCode={data.get('bizCode')} msg={data.get('message')}")
            break

        data_block = data.get("data") or {}
        events = data_block.get("events") or []
        if not events:
            for t in data_block.get("tournaments") or []:
                events.extend(t.get("events") or [])
        if not events:
            print(f"  Page {page}: empty.")
            break

        all_events.extend(events)
        print(f"  Page {page}: {len(events)} events (total {len(all_events)})")
        if len(events) < SB_PAGE_SIZE:
            break

    print(f"Total SportyBet events: {len(all_events)}")
    return all_events


def build_sportybet_lookup(events):
    lookup = {}
    for ev in events:
        home = normalize_team(ev.get("homeTeamName") or ev.get("homeTeam", {}).get("name", ""))
        away = normalize_team(ev.get("awayTeamName") or ev.get("awayTeam", {}).get("name", ""))
        if not home or not away:
            continue
        event_id = ev.get("eventId") or ev.get("id")
        if not event_id:
            continue

        markets = {}
        for mkt in ev.get("markets", []):
            mid       = str(mkt.get("id"))
            m_spec    = mkt.get("specifier", "") or ""
            for oc in mkt.get("outcomes", []):
                o_spec = oc.get("specifier", "") or ""
                spec = m_spec or o_spec          # prefer market-level specifier
                oid = str(oc.get("id"))
                markets[(mid, spec, oid)] = {
                    "odds": oc.get("odds"),
                    "desc": oc.get("desc", ""),
                }

        lookup[(home, away)] = {
            "eventId":   event_id,
            "home_name": ev.get("homeTeamName") or ev.get("homeTeam", {}).get("name"),
            "away_name": ev.get("awayTeamName") or ev.get("awayTeam", {}).get("name"),
            "markets":   markets,
        }
    print(f"Built lookup for {len(lookup)} SportyBet events.")
    return lookup


def map_market_to_sportybet(market_name):
    return {
        "Home Win":           ("1",  "1",  ""),
        "Draw":               ("1",  "2",  ""),
        "Away Win":           ("1",  "3",  ""),
        "1X (Home or Draw)":  ("10", "1",  ""),
        "12 (Home or Away)":  ("10", "2",  ""),
        "X2 (Draw or Away)":  ("10", "3",  ""),
        "Over 1.5":           ("18", "12", "total=1.5"),
        "Under 1.5":          ("18", "13", "total=1.5"),
        "Over 2.5":           ("18", "12", "total=2.5"),
        "Under 2.5":          ("18", "13", "total=2.5"),
        "Over 3.5":           ("18", "12", "total=3.5"),
        "Under 3.5":          ("18", "13", "total=3.5"),
        "GG (Yes)":           ("29", "12", ""),
        "NG (No)":            ("29", "13", ""),
    }.get(market_name)


# ==========================================
# 8. SPORTYBET BOOKING CODE (unchanged — requests)
# ==========================================
def create_sportybet_booking_code(selections):
    if not selections:
        return {"success": False, "error": "No selections"}

    cleaned = [{
        "eventId":   s["eventId"],
        "marketId":  s["marketId"],
        "specifier": s.get("specifier", ""),
        "outcomeId": s["outcomeId"],
    } for s in selections]

    url = f"https://www.sportybet.com/api/{SPORTYBET_REGION}/orders/share"
    print(f"Requesting booking code for {len(cleaned)} selections...")
    try:
        res = SESSION.post(url, headers=_sb_headers(),
                           json={"selections": cleaned}, timeout=20)
        print(f"  HTTP {res.status_code}")
        if res.status_code != 200:
            print(f"  Body: {res.text[:300]!r}")
            return {"success": False, "error": f"HTTP {res.status_code}"}
        data = res.json()
        if data.get("bizCode") == 10000 or (data.get("data") or {}).get("shareCode"):
            bd = data.get("data") or {}
            code = bd.get("shareCode") or data.get("shareCode")
            link = bd.get("shareURL") or bd.get("shareUrl")
            print(f"  [✓] Booking code: {code}")
            return {"success": True, "shareCode": code, "shareURL": link}
        msg = data.get("message", "Unknown error")
        print(f"  SportyBet error: {msg}")
        return {"success": False, "error": msg}
    except Exception as e:
        print(f"  Request failed: {e}")
        return {"success": False, "error": str(e)}


def build_sportybet_code_for_ticket(top_picks, sb_lookup):
    selections, unmatched = [], []
    for pick in top_picks:
        h_norm = normalize_team(pick["home_team"])
        a_norm = normalize_team(pick["away_team"])
        sb_ev  = sb_lookup.get((h_norm, a_norm))

        if not sb_ev:
            keys = list(sb_lookup.keys())
            m = get_close_matches(f"{h_norm} {a_norm}",
                                  [f"{k[0]} {k[1]}" for k in keys], n=1, cutoff=0.7)
            if m:
                for k in keys:
                    if f"{k[0]} {k[1]}" == m[0]:
                        sb_ev = sb_lookup[k]
                        break

        if not sb_ev:
            unmatched.append(pick["match"])
            continue

        mp = map_market_to_sportybet(pick["market"])
        if not mp:
            unmatched.append(f"{pick['match']} ({pick['market']})")
            continue

        mid, oid, spec = mp
        found = False
        for key in sb_ev["markets"].keys():
            if key[0] == mid and key[2] == oid and (not spec or key[1] == spec):
                found = True
                break
        if not found:
            print(f"  Not on SportyBet: {pick['match']} ({pick['market']})")
            unmatched.append(f"{pick['match']} ({pick['market']})")
            continue

        selections.append({
            "eventId":   sb_ev["eventId"],
            "marketId":  mid,
            "specifier": spec,
            "outcomeId": oid,
        })
        print(f"  Mapped: {pick['match']} ({pick['market']})")

    if unmatched:
        print(f"Unmatched ({len(unmatched)}): {unmatched[:5]}")
    if not selections:
        return None, None

    print(f"Building code from {len(selections)}/{len(top_picks)} legs...")
    r = create_sportybet_booking_code(selections)
    if r["success"]:
        return r["shareCode"], r.get("shareURL")
    return None, None


# ==========================================
# 9. RESULT CHECKER
# ==========================================
def check_past_results():
    print("Checking pending bets...")
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("SELECT DISTINCT ticket_id FROM pending_bets WHERE status='PENDING' LIMIT 30")
    ticket_ids = [r[0] for r in cur.fetchall()]
    if not ticket_ids:
        print("No pending tickets.")
        conn.close()
        return

    now = datetime.now(timezone.utc)
    date_from = (now - timedelta(days=3)).strftime("%Y-%m-%d")
    date_to   = now.strftime("%Y-%m-%d")

    finished = {}
    try:
        res = SESSION.get("https://sports.bzzoiro.com/api/v2/events/",
                          headers=BSD_HEADERS,
                          params={"date_from": date_from, "date_to": date_to,
                                  "status": "finished"}, timeout=20)
        if res.status_code == 200:
            for ev in res.json().get("results", []):
                finished[str(ev.get("id"))] = ev
    except Exception as e:
        print(f"Result fetch error: {e}")

    for t_id in ticket_ids:
        cur.execute("SELECT bet_id, event_id, home_team, away_team, market "
                    "FROM pending_bets WHERE ticket_id = ?", (t_id,))
        legs = cur.fetchall()
        won_count, processed, results_text = 0, 0, ""

        for bet_id, ev_id, h_team, a_team, market in legs:
            ev = finished.get(str(ev_id))
            if not ev:
                continue
            hg, ag = ev.get("home_score"), ev.get("away_score")
            if hg is None or ag is None:
                continue
            try:
                hg, ag = int(hg), int(ag)
            except (ValueError, TypeError):
                continue

            tot = hg + ag
            won = (
                (market == "Home Win" and hg > ag) or
                (market == "Away Win" and ag > hg) or
                (market == "Draw"     and hg == ag) or
                (market == "1X (Home or Draw)" and hg >= ag) or
                (market == "X2 (Draw or Away)" and ag >= hg) or
                (market == "12 (Home or Away)" and hg != ag) or
                (market == "Over 1.5"  and tot > 1.5) or
                (market == "Under 1.5" and tot < 1.5) or
                (market == "Over 2.5"  and tot > 2.5) or
                (market == "Under 2.5" and tot < 2.5) or
                (market == "Over 3.5"  and tot > 3.5) or
                (market == "Under 3.5" and tot < 3.5) or
                (market == "GG (Yes)" and hg > 0 and ag > 0) or
                (market == "NG (No)"  and (hg == 0 or ag == 0))
            )
            cur.execute("UPDATE pending_bets SET status = ? WHERE bet_id = ?",
                        ("WON" if won else "LOST", bet_id))
            processed += 1
            if won:
                won_count += 1
                results_text += f"WIN {h_team} {hg}-{ag} {a_team} ({market})\n"
            else:
                results_text += f"LOST {h_team} {hg}-{ag} {a_team} ({market})\n"

        if processed > 0 and processed == len(legs):
            header = "PARLAY WON!" if won_count == len(legs) else "PARLAY LOST"
            msg = (f"*{header}*\nTicket: `{t_id}`\nLegs: *{won_count}/{len(legs)}*\n"
                   f"---------------------\n{results_text}")
            send_telegram_message(msg)
            print(f"Sent results for {t_id}")

    conn.commit()
    conn.close()


# ==========================================
# 10. TICKET GENERATOR
# ==========================================
def generate_tipster_ticket():
    print(f"Building {TICKET_SIZE}-leg ticket...")
    now = datetime.now(timezone.utc)
    date_from = now.strftime("%Y-%m-%d")
    date_to   = (now + timedelta(days=DAYS_AHEAD)).strftime("%Y-%m-%d")

    fixtures_raw = fetch_bsd_fixtures(date_from, date_to)
    fixtures = [{
        "event_id":   str(ev.get("id")),
        "home_team":  ev.get("home_team"),
        "away_team":  ev.get("away_team"),
        "event_date": ev.get("event_date") or ev.get("date"),
        "league":     get_league_name(ev.get("league_id")),
    } for ev in fixtures_raw]

    if not fixtures:
        print("No fixtures from BSD.")
        return

    all_picks = []
    for fix in fixtures:
        home, away = fix.get("home_team"), fix.get("away_team")
        if not home or not away:
            continue
        market, prob, odds = research_match(home, away)
        all_picks.append({
            "event_id":  fix.get("event_id"),
            "league":    fix.get("league"),
            "match":     f"{home} vs {away}",
            "home_team": home,
            "away_team": away,
            "market":    market,
            "prob":      prob,
            "odds":      odds,
            "date":      fix.get("event_date"),
        })

    if not all_picks:
        print("No qualifying picks.")
        return

    all_picks.sort(key=lambda x: x["prob"], reverse=True)
    print(f"Total qualified picks: {len(all_picks)}")

    top_picks, used_teams, used_markets = [], set(), set()
    for pick in all_picks:
        if len(top_picks) >= 4:
            break
        if pick["home_team"] in used_teams or pick["away_team"] in used_teams:
            continue
        if pick["market"] in used_markets:
            continue
        top_picks.append(pick)
        used_markets.add(pick["market"])
        used_teams.update((pick["home_team"], pick["away_team"]))

    for pick in all_picks:
        if len(top_picks) >= TICKET_SIZE:
            break
        if pick in top_picks:
            continue
        if pick["home_team"] in used_teams or pick["away_team"] in used_teams:
            continue
        top_picks.append(pick)
        used_teams.update((pick["home_team"], pick["away_team"]))

    if not top_picks:
        print("Could not build ticket.")
        return

    booking_code, booking_url = None, None
    if ENABLE_SPORTYBET:
        sb_events = fetch_sportybet_events()
        if sb_events:
            sb_lookup = build_sportybet_lookup(sb_events)
            booking_code, booking_url = build_sportybet_code_for_ticket(top_picks, sb_lookup)
        else:
            print("SportyBet returned no events. Skipping booking code.")

    ticket_id = f"TK-{int(time.time())}"
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    for pick in top_picks:
        cur.execute(
            "INSERT INTO pending_bets (ticket_id, event_id, home_team, away_team, market) "
            "VALUES (?, ?, ?, ?, ?)",
            (ticket_id, pick["event_id"], pick["home_team"], pick["away_team"], pick["market"]),
        )
    conn.commit()
    conn.close()

    joint_prob = math.prod([b["prob"] for b in top_picks])
    joint_odds = math.prod([b["odds"] for b in top_picks])

    msg = f"*{len(top_picks)}-LEG GLOBAL PARLAY*\n"
    msg += f"Ticket ID: `{ticket_id}`\n"
    msg += f"Estimated Odds: *~{joint_odds:.2f}*\n"
    msg += f"Joint Probability: *{joint_prob * 100:.2f}%*\n"
    if booking_code:
        msg += f"\n*SportyBet Booking Code: `{booking_code}`*\n"
        if booking_url:
            msg += f"[Load on SportyBet]({booking_url})\n"
    msg += "---------------------\n\n"
    for i, bet in enumerate(top_picks, 1):
        msg += f"{i}. *{bet['match']}*\n"
        msg += f"Date: _{format_date(bet['date'])}_\n"
        msg += f"League: _{bet['league']}_\n"
        msg += f"Market: *{bet['market']}* @ ~{bet['odds']:.2f}\n"
        msg += f"Confidence: *{bet['prob'] * 100:.1f}%*\n\n"
    msg += "---------------------\n"
    msg += "_Bet responsibly. Join our VIP for premium single bets._"

    send_telegram_message(msg)
    print(f"Ticket {ticket_id} sent ({len(top_picks)} legs, code: {booking_code})")


# ==========================================
# 11. DIAGNOSTIC — health check (fetch → select → booking code → Telegram)
# ==========================================
def diagnose_sportybet():
    print("=" * 60)
    print("SPORTYBET DIAGNOSTIC — full pipeline health check")
    print("=" * 60)
    print(f"Region:     {SPORTYBET_REGION}")
    print(f"Cookie set: {'YES' if SPORTYBET_COOKIE else 'NO'}")
    print(f"Telegram:   {'configured' if TELEGRAM_TOKEN != 'YOUR_TELEGRAM_TOKEN' and TELEGRAM_CHAT_ID != 'YOUR_CHAT_ID' else 'NOT configured (preview only)'}")
    print()

    # ---- 1. Fetch fixtures ----
    url = f"https://www.sportybet.com/api/{SPORTYBET_REGION}/factsCenter/pcUpcomingEvents"
    params = _sb_upcoming_base(page=1)
    print(f"Params: {params}")
    status, body, err = _curl_http("GET", url, params=params,
                                   headers=_sb_headers(), timeout=20)
    print(f"GET(curl) → HTTP {status}, {len(body)}b"
          + (f" err={err}" if err else ""))
    if status != 200 or not body.strip():
        print(f"Body: {body[:400]!r}")
        send_telegram_message(
            f"*DIAGNOSE FAILED*\nfetch returned HTTP {status}\nbody: `{body[:200]}`"
        )
        print("=" * 60)
        return

    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        print(f"Non-JSON response: {body[:300]!r}")
        send_telegram_message("*DIAGNOSE FAILED*\nfetch returned non-JSON")
        print("=" * 60)
        return

    if data.get("bizCode") != 10000:
        print(f"bizCode={data.get('bizCode')} msg={data.get('message')}")
        send_telegram_message(
            f"*DIAGNOSE FAILED*\nbizCode={data.get('bizCode')} msg=`{data.get('message')}`"
        )
        print("=" * 60)
        return

    data_block = data.get("data") or {}
    events = data_block.get("events") or []
    if not events:
        for t in data_block.get("tournaments") or []:
            events.extend(t.get("events") or [])
    print(f"[✓] Parsed {len(events)} events")
    if not events:
        send_telegram_message("*DIAGNOSE FAILED*\nfetch parsed 0 events")
        print("=" * 60)
        return

    # ---- 2. Build lookup (same function the real loop uses) ----
    lookup = build_sportybet_lookup(events)

    # ---- 3. Pick Home Win legs from the feed ----
    legs_n = int(os.environ.get("DIAGNOSE_LEGS", "3"))
    selections, picked = [], []
    for (home, away), sb_ev in lookup.items():
        if len(selections) >= legs_n:
            break
        home_win = next(
            ((key, m) for key, m in sb_ev["markets"].items()
             if key[0] == "1" and key[2] == "1"),
            None,
        )
        if not home_win:
            continue
        key, m = home_win
        selections.append({
            "eventId":   sb_ev["eventId"],
            "marketId":  "1",
            "specifier": key[1],
            "outcomeId": "1",
        })
        picked.append((sb_ev["home_name"], sb_ev["away_name"], m.get("odds")))

    if not selections:
        print("No Home Win selections available. Cannot test booking code.")
        send_telegram_message("*DIAGNOSE FAILED*\nno Home Win selections in feed")
        print("=" * 60)
        return

    print(f"\nPicked {len(selections)} Home Win legs:")
    for h, a, odds in picked:
        print(f"  {h} vs {a}  @ {odds}")

    # ---- 4. Create booking code (same function the real loop uses) ----
    print()
    r = create_sportybet_booking_code(selections)

    # ---- 5. Summary + Telegram ----
    print()
    leg_lines = "\n".join(f"  • {h} vs {a} @ {odds}" for h, a, odds in picked)
    if r.get("success"):
        code = r["shareCode"]
        link = r.get("shareURL") or ""
        print(f"[✓] BOOKING CODE: {code}")
        if link:
            print(f"    URL: {link}")
        msg = "*DIAGNOSE OK — SportyBet pipeline working*\n"
        msg += f"Fetched: *{len(events)}* events\n"
        msg += f"Legs: *{len(selections)}* Home Win\n{leg_lines}\n\n"
        msg += f"*Booking code:* `{code}`\n"
        if link:
            msg += f"[Load on SportyBet]({link})"
        send_telegram_message(msg)
    else:
        err_msg = r.get("error", "unknown")
        print(f"[X] Booking code failed: {err_msg}")
        msg = "*DIAGNOSE FAILED — booking code step*\n"
        msg += f"Fetched: *{len(events)}* events\n"
        msg += f"Legs: *{len(selections)}*\n{leg_lines}\n\n"
        msg += f"Error: `{err_msg}`"
        send_telegram_message(msg)
    print("=" * 60)


# ==========================================
# 12. BOT LOOP + ENTRY POINT
# ==========================================
def run_bot():
    """One-time setup guarded by setup_done, then the main cycle in a loop."""
    setup_done = False
    while True:
        try:
            if not setup_done:
                init_db()
                load_league_map()
                setup_done = True
            preload_team_stats()
            check_past_results()
            generate_tipster_ticket()
        except Exception as e:
            print(f"Main loop error: {e}")
            try:
                send_telegram_message(f"Bot error: `{e}`")
            except Exception:
                pass
        print(f"Cycle complete. Sleeping {SLEEP_HOURS}h...")
        time.sleep(SLEEP_HOURS * 3600)


if __name__ == "__main__":
    print("Booting Global Football Bot v2 (curl SportyBet transport)...")
    print(f"SportyBet region: {SPORTYBET_REGION} | Booking codes: "
          f"{'ON' if ENABLE_SPORTYBET else 'OFF'}")

    if os.environ.get("DIAGNOSE") == "1":
        diagnose_sportybet()
        print("[!] DIAGNOSE=1 — health check complete. Sleeping 1h before exit "
              "to avoid a restart loop. Unset DIAGNOSE to run the bot normally.")
        time.sleep(3600)
        raise SystemExit(0)

    run_bot()
