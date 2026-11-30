"""
Global Football Bot v3 — SportyBet-native picking
Target: 256 MB container, Python 3.14

v3 CHANGES (on top of the SportyBet-curl merge):
  [ARCH]  Ticket is now built FROM SportyBet's own feed, not BSD. We fetch
          SportyBet events, compute model probabilities from the DB team
          stats, then pick the highest-probability markets that ALSO have a
          real SportyBet price in [MIN_ODDS, MAX_ODDS]. Every leg is
          guaranteed matchable, so the booking code always succeeds.
  [FIX]   normalize_team uses NFKD so accents collapse ("União" == "Uniao").
  [FIX]   _TEAM_STATS_NORM added: second-chance lookup by normalized name,
          so SportyBet's name spellings find the DB stats. Falls back to
          fuzzy, then (1.3, 1.3) if nothing hits.
  [FIX]   SB_MARKET_ID reduced to the 4 markets the model actually picks
          from (1,18,10,29). Dropped 11/26/36/14 — they were required to be
          present but never used.
  [FIX]   fetch_sportybet_events paginates until no new events arrive (dedupes
          by eventId), up to MAX_SB_PAGES (default 5).
  [FIX]   Market matching lenient on O/U specifiers — accepts "total=2.5",
          "total=2.5,xyz", or plain "2.5", without false-matching "total=12.5".
  [FIX]   check_past_results matches legs by normalized team names, not
          event_id (ids are now SportyBet-side, won't exist in BSD's list).
  [FIX]   format_date handles ms timestamps (SportyBet's estimateStartTime).
  [KEEP]  DIAGNOSE=1 health check with 1h sleep before exit.
  [KEEP]  run_bot + setup_done guard so transient boot failures retry.
"""
import os
import time
import math
import re
import json
import sqlite3
import subprocess
import unicodedata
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
MAX_SB_PAGES   = int(os.environ.get("MAX_SB_PAGES", "5"))
SB_PAGE_SIZE   = int(os.environ.get("SB_PAGE_SIZE", "100"))
SLEEP_HOURS    = int(os.environ.get("SLEEP_HOURS", "12"))

# Only the 4 markets the model actually picks from.
SB_SPORT_ID  = "sr:sport:1"
SB_MARKET_ID = "1,18,10,29"

LEAGUE_MAP        = {}
_TEAM_STATS       = {}    # {original_name: [scored, conceded, weight]}
_TEAM_STATS_NORM  = {}    # {normalized_name: [scored, conceded, weight]}
_LEAGUE_HOME      = 1.35
_LEAGUE_AWAY      = 1.15

SESSION = requests.Session()   # persistent pool (BSD, Telegram, booking)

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
    # SportyBet provides estimateStartTime as ms epoch
    if isinstance(date_val, (int, float)) and date_val > 1_000_000_000_000:
        try:
            return datetime.fromtimestamp(
                date_val / 1000, tz=timezone.utc
            ).strftime("%a, %d %b %H:%M UTC")
        except (OSError, ValueError, OverflowError):
            pass
    try:
        dt = datetime.fromisoformat(str(date_val).replace("Z", "+00:00"))
        return dt.strftime("%a, %d %b %H:%M UTC")
    except Exception:
        return str(date_val)[:16]


def normalize_team(name):
    if not name:
        return ""
    # NFKD decomposes accented chars ("União" → "Unia" + combining tilde).
    # Stripping combining marks makes "União" and "Uniao" the same string.
    name = unicodedata.normalize("NFKD", name)
    name = "".join(c for c in name if not unicodedata.combining(c))
    name = name.lower().strip()
    for token in [" fc", " afc", " cf", " sc", " ac", " as", " ss", " us",
                  " club", " calcio", " football club", " de futbol", " de futbol"]:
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
# 4. TEAM STRENGTH (with normalized index)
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
    global _TEAM_STATS, _TEAM_STATS_NORM, _LEAGUE_HOME, _LEAGUE_AWAY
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
    # Build the normalized lookup so SportyBet name spellings find the stats.
    norm = {}
    for team, s in stats.items():
        key = normalize_team(team)
        if not key:
            continue
        if key in norm:
            existing = norm[key]
            existing[0] += s[0]
            existing[1] += s[1]
            existing[2] += s[2]
        else:
            norm[key] = list(s)
    _TEAM_STATS_NORM = norm

    if tot_w > 0:
        _LEAGUE_HOME = tot_h / tot_w
        _LEAGUE_AWAY = tot_a / tot_w
    print(f"[i] Loaded {len(stats)} teams from {n} matches "
          f"({len(norm)} normalized keys). "
          f"League avg: H={_LEAGUE_HOME:.2f} A={_LEAGUE_AWAY:.2f}")
    return True


def get_team_strength(team_name):
    if not team_name:
        return (1.3, 1.3)
    # 1. Exact original-name match
    if team_name in _TEAM_STATS:
        s = _TEAM_STATS[team_name]
        if s[2] > 0:
            return (s[0] / s[2], s[1] / s[2])
    # 2. Normalized exact match (handles BSD vs SportyBet spellings)
    norm = normalize_team(team_name)
    if norm and norm in _TEAM_STATS_NORM:
        s = _TEAM_STATS_NORM[norm]
        if s[2] > 0:
            return (s[0] / s[2], s[1] / s[2])
    # 3. Fuzzy on original
    close = get_close_matches(team_name, _TEAM_STATS.keys(), n=1, cutoff=0.6)
    if close:
        s = _TEAM_STATS[close[0]]
        if s[2] > 0:
            return (s[0] / s[2], s[1] / s[2])
    # 4. Fuzzy on normalized
    if norm:
        close = get_close_matches(norm, _TEAM_STATS_NORM.keys(), n=1, cutoff=0.6)
        if close:
            s = _TEAM_STATS_NORM[close[0]]
            if s[2] > 0:
                return (s[0] / s[2], s[1] / s[2])
    return (1.3, 1.3)


# ==========================================
# 5. DIXON-COLES
# ==========================================
def _tau(x, y, lh, la, rho):
    if x == 0 and y == 0: return 1.0 - lh * la * rho
    if x == 0 and y == 1: return 1.0 + lh * rho
    if x == 1 and y == 0: return 1.0 + la * rho
    if x == 1 and y == 1: return 1.0 - rho
    return 1.0


def research_all_markets(home, away):
    """Return {market_name: probability} for every market the model scores."""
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

    return m


def research_match(home, away):
    """Single best market. Kept for compatibility; ticket uses research_all_markets."""
    m = research_all_markets(home, away)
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
# 6. SPORTYBET — curl transport + feed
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
    """Execute an HTTP request via curl and return (status, body, err)."""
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
    seen_ids = set()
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

        new_events = []
        for ev in events:
            eid = ev.get("eventId") or ev.get("id")
            if eid and eid in seen_ids:
                continue
            if eid:
                seen_ids.add(eid)
            new_events.append(ev)

        if not new_events:
            print(f"  Page {page}: no new events, stopping.")
            break

        all_events.extend(new_events)
        print(f"  Page {page}: {len(new_events)} new events (total {len(all_events)})")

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
                spec = m_spec or o_spec
                oid = str(oc.get("id"))
                markets[(mid, spec, oid)] = {
                    "odds": oc.get("odds"),
                    "desc": oc.get("desc", ""),
                }

        lookup[(home, away)] = {
            "eventId":   event_id,
            "home_name": ev.get("homeTeamName") or ev.get("homeTeam", {}).get("name"),
            "away_name": ev.get("awayTeamName") or ev.get("awayTeam", {}).get("name"),
            "startTime": ev.get("estimateStartTime"),
            "markets":   markets,
        }
    print(f"Built lookup for {len(lookup)} SportyBet events.")
    return lookup


def _market_matches(key, mid, oid, spec):
    """Match a (marketId, specifier, outcomeId) tuple against expected values."""
    if key[0] != mid or key[2] != oid:
        return False
    if not spec:
        return True
    # O/U specifiers vary across API versions. Accept "total=2.5",
    # "total=2.5,xyz", or plain "2.5" — but not "total=12.5".
    if spec.startswith("total="):
        target = spec.replace("total=", "")
        return (key[1] == spec
                or key[1].startswith(spec + ",")
                or key[1].startswith(spec + ";")
                or key[1] == target)
    return key[1] == spec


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
# 7. SPORTYBET BOOKING CODE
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


# ==========================================
# 8. RESULT CHECKER (matches by team names now)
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

    # Key finished events by normalized team pair so SportyBet names still match.
    finished_by_teams = {}
    try:
        res = SESSION.get("https://sports.bzzoiro.com/api/v2/events/",
                          headers=BSD_HEADERS,
                          params={"date_from": date_from, "date_to": date_to,
                                  "status": "finished"}, timeout=20)
        if res.status_code == 200:
            for ev in res.json().get("results", []):
                h = normalize_team(ev.get("home_team", ""))
                a = normalize_team(ev.get("away_team", ""))
                if h and a:
                    finished_by_teams[(h, a)] = ev
    except Exception as e:
        print(f"Result fetch error: {e}")

    for t_id in ticket_ids:
        cur.execute("SELECT bet_id, event_id, home_team, away_team, market "
                    "FROM pending_bets WHERE ticket_id = ?", (t_id,))
        legs = cur.fetchall()
        won_count, processed, results_text = 0, 0, ""

        for bet_id, ev_id, h_team, a_team, market in legs:
            h_n = normalize_team(h_team or "")
            a_n = normalize_team(a_team or "")
            ev = finished_by_teams.get((h_n, a_n))
            if not ev:
                # fuzzy fallback
                key = f"{h_n} {a_n}"
                m = get_close_matches(
                    key,
                    [f"{k[0]} {k[1]}" for k in finished_by_teams.keys()],
                    n=1, cutoff=0.7,
                )
                if m:
                    for k in finished_by_teams.keys():
                        if f"{k[0]} {k[1]}" == m[0]:
                            ev = finished_by_teams[k]
                            break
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
# 9. TICKET GENERATOR — picks directly from SportyBet
# ==========================================
def generate_tipster_ticket():
    print(f"Building {TICKET_SIZE}-leg ticket...")

    if not ENABLE_SPORTYBET:
        print("ENABLE_SPORTYBET=false — no picks (this build is SportyBet-native).")
        return

    # ---- 1. Fetch SportyBet feed ----
    sb_events = fetch_sportybet_events()
    if not sb_events:
        print("SportyBet returned no events. Skipping ticket.")
        return
    sb_lookup = build_sportybet_lookup(sb_events)
    if not sb_lookup:
        print("SportyBet lookup empty. Skipping ticket.")
        return

    # ---- 2. Model every SportyBet event, generate candidates ----
    candidates = []
    for (_, _), sb_ev in sb_lookup.items():
        home = sb_ev.get("home_name") or ""
        away = sb_ev.get("away_name") or ""
        if not home or not away:
            continue

        probs = research_all_markets(home, away)

        for market_name, prob in probs.items():
            if prob < MIN_PROB:
                continue
            mp = map_market_to_sportybet(market_name)
            if not mp:
                continue
            mid, oid, spec = mp

            found = None
            for key, m in sb_ev["markets"].items():
                if _market_matches(key, mid, oid, spec):
                    found = (key, m)
                    break
            if not found:
                continue

            key, m = found
            sb_odds_raw = m.get("odds")
            if sb_odds_raw is None:
                continue
            try:
                sb_odds = float(sb_odds_raw)
            except (ValueError, TypeError):
                continue
            if not (MIN_ODDS <= sb_odds <= MAX_ODDS):
                continue

            candidates.append({
                "event_id":  sb_ev["eventId"],
                "match":     f"{home} vs {away}",
                "home_team": home,
                "away_team": away,
                "market":    market_name,
                "prob":      prob,
                "odds":      sb_odds,
                "marketId":  key[0],
                "specifier": key[1],
                "outcomeId": key[2],
                "date":      sb_ev.get("startTime"),
            })

    if not candidates:
        print("No candidates from SportyBet feed.")
        send_telegram_message(
            "*No ticket this cycle*\n"
            f"SportyBet feed had {len(sb_lookup)} events but none passed "
            f"MIN_PROB={MIN_PROB} and odds in [{MIN_ODDS}, {MAX_ODDS}]."
        )
        return

    print(f"Candidates: {len(candidates)}")
    candidates.sort(key=lambda x: x["prob"], reverse=True)

    # ---- 3. Diverse selection (one leg per event, spread markets/teams) ----
    top_picks, used_events, used_teams, used_markets = [], set(), set(), set()

    # First 4: guarantee market diversity
    for pick in candidates:
        if len(top_picks) >= 4:
            break
        if pick["event_id"] in used_events:
            continue
        if pick["home_team"] in used_teams or pick["away_team"] in used_teams:
            continue
        if pick["market"] in used_markets:
            continue
        top_picks.append(pick)
        used_events.add(pick["event_id"])
        used_markets.add(pick["market"])
        used_teams.update((pick["home_team"], pick["away_team"]))

    # Fill to TICKET_SIZE: one leg per event, no shared teams
    for pick in candidates:
        if len(top_picks) >= TICKET_SIZE:
            break
        if pick["event_id"] in used_events:
            continue
        if pick["home_team"] in used_teams or pick["away_team"] in used_teams:
            continue
        top_picks.append(pick)
        used_events.add(pick["event_id"])
        used_teams.update((pick["home_team"], pick["away_team"]))

    if not top_picks:
        print("Could not build ticket.")
        return

    # ---- 4. Booking code ----
    selections = [{
        "eventId":   p["event_id"],
        "marketId":  p["marketId"],
        "specifier": p["specifier"],
        "outcomeId": p["outcomeId"],
    } for p in top_picks]

    r = create_sportybet_booking_code(selections)
    if not r.get("success"):
        print(f"Booking code failed: {r.get('error')}")
        send_telegram_message(
            f"*Booking code failed this cycle*\n"
            f"{len(top_picks)} legs built but no code generated.\n"
            f"Error: `{r.get('error')}`"
        )
        return

    booking_code = r["shareCode"]
    booking_url  = r.get("shareURL")

    # ---- 5. Save + notify ----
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
    msg += f"\n*SportyBet Booking Code: `{booking_code}`*\n"
    if booking_url:
        msg += f"[Load on SportyBet]({booking_url})\n"
    msg += "---------------------\n\n"
    for i, bet in enumerate(top_picks, 1):
        msg += f"{i}. *{bet['match']}*\n"
        msg += f"Date: _{format_date(bet['date'])}_\n"
        msg += f"Market: *{bet['market']}* @ {bet['odds']:.2f}\n"
        msg += f"Confidence: *{bet['prob'] * 100:.1f}%*\n\n"
    msg += "---------------------\n"
    msg += "_Bet responsibly. Join our VIP for premium single bets._"

    send_telegram_message(msg)
    print(f"Ticket {ticket_id} sent ({len(top_picks)} legs, code: {booking_code})")


# ==========================================
# 10. DIAGNOSTIC — health check
# ==========================================
def diagnose_sportybet():
    print("=" * 60)
    print("SPORTYBET DIAGNOSTIC — full pipeline health check")
    print("=" * 60)
    print(f"Region:     {SPORTYBET_REGION}")
    print(f"Cookie set: {'YES' if SPORTYBET_COOKIE else 'NO'}")
    print(f"Telegram:   {'configured' if TELEGRAM_TOKEN != 'YOUR_TELEGRAM_TOKEN' and TELEGRAM_CHAT_ID != 'YOUR_CHAT_ID' else 'NOT configured (preview only)'}")
    print()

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

    lookup = build_sportybet_lookup(events)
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
        print("No Home Win selections available.")
        send_telegram_message("*DIAGNOSE FAILED*\nno Home Win selections in feed")
        print("=" * 60)
        return

    print(f"\nPicked {len(selections)} Home Win legs:")
    for h, a, odds in picked:
        print(f"  {h} vs {a}  @ {odds}")

    print()
    r = create_sportybet_booking_code(selections)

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
# 11. BOT LOOP + ENTRY POINT
# ==========================================
def run_bot():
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
    print("Booting Global Football Bot v3 (SportyBet-native picking)...")
    print(f"SportyBet region: {SPORTYBET_REGION} | Booking codes: "
          f"{'ON' if ENABLE_SPORTYBET else 'OFF'}")

    if os.environ.get("DIAGNOSE") == "1":
        diagnose_sportybet()
        print("[!] DIAGNOSE=1 — health check complete. Sleeping 1h before exit.")
        time.sleep(3600)
        raise SystemExit(0)

    run_bot()
