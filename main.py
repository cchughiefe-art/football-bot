import os
import time
import math
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from difflib import get_close_matches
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

# Paste the full `Cookie:` header from a working SportyBet browser session here.
# This is what bypasses the Cloudflare 202 / empty body issue.
SPORTYBET_COOKIE = os.environ.get("SPORTYBET_COOKIE", "").strip()

DB_NAME       = "football_data.db"
BSD_HEADERS   = {"Authorization": f"Token {BSD_API_KEY}"}

# Model tuning
MIN_ODDS     = float(os.environ.get("MIN_ODDS", "1.18"))
MAX_ODDS     = float(os.environ.get("MAX_ODDS", "2.50"))
TICKET_SIZE  = int(os.environ.get("TICKET_SIZE", "10"))
DAYS_AHEAD   = int(os.environ.get("DAYS_AHEAD", "7"))
MIN_PROB     = float(os.environ.get("MIN_PROB", "0.55"))
DIXON_RHO    = float(os.environ.get("DIXON_RHO", "-0.13"))
HALFLIFE_DAYS= float(os.environ.get("HALFLIFE_DAYS", "180"))
MAX_SB_PAGES = int(os.environ.get("MAX_SB_PAGES", "5"))
SLEEP_HOURS  = int(os.environ.get("SLEEP_HOURS", "12"))

LEAGUE_MAP = {}
_TEAM_STATS = {}           # {team_name: [weighted_scored, weighted_conceded, weight]}
_LEAGUE_HOME = 1.35        # fallback home-goals-per-match
_LEAGUE_AWAY = 1.15

# Single persistent session — reuses TCP/TLS, saves memory vs new session per call
SESSION = requests.Session()

# ==========================================
# 2. CORE HELPERS
# ==========================================
def poisson_pmf(k, lam):
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return (math.exp(-lam) * (lam ** k)) / math.factorial(k)


def send_telegram_message(text):
    if TELEGRAM_TOKEN == "YOUR_TELEGRAM_TOKEN" or TELEGRAM_CHAT_ID == "YOUR_CHAT_ID":
        print("[!] Telegram not configured. Message preview:", text[:300])
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for i in range(0, len(text), 4000):
        chunk = text[i:i + 4000]
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": chunk, "parse_mode": "Markdown"}
        try:
            SESSION.post(url, json=payload, timeout=15)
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
    """Preserved from original — this actually works well."""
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
        params = {"limit": 100, "offset": offset}
        try:
            res = SESSION.get(url, headers=BSD_HEADERS, params=params, timeout=20)
            if res.status_code != 200:
                break
            data = res.json()
            leagues = data.get("results", []) if isinstance(data, dict) else data
            if not leagues:
                break
            for lg in leagues:
                lid = lg.get("id")
                name = lg.get("name") or lg.get("title") or f"League {lid}"
                if lid:
                    LEAGUE_MAP[int(lid)] = name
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
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS matches (
            fixture_id TEXT PRIMARY KEY,
            date TEXT,
            home_team TEXT,
            away_team TEXT,
            home_goals INTEGER,
            away_goals INTEGER
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_m_teams ON matches(home_team, away_team)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_m_date  ON matches(date)")

    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='pending_bets'")
    if cursor.fetchone():
        cursor.execute("PRAGMA table_info(pending_bets)")
        cols = [row[1] for row in cursor.fetchall()]
        if "event_id" not in cols:
            cursor.execute("DROP TABLE pending_bets")
    cursor.execute("""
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
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_pb_ticket ON pending_bets(ticket_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_pb_status ON pending_bets(status)")
    conn.commit()
    conn.close()


# ==========================================
# 4. TEAM STRENGTH — pre-load once per cycle (time-decay + league avg)
# ==========================================
def _time_weight(date_str, now, halflife_days):
    """Exponential decay: matches a season old count ~50% when half-life=180d."""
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
    """
    Load every historical match once, apply time-decay, aggregate.
    Memory: O(number of distinct teams) — a few hundred KB max.
    Also derives league-average home / away goals for real home advantage.
    """
    global _TEAM_STATS, _LEAGUE_HOME, _LEAGUE_AWAY
    if not os.path.exists(DB_NAME):
        print("[!] No DB file. Run train_historical.py first.")
        return False

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM matches")
    n = cursor.fetchone()[0]
    if not n or n < 20:
        conn.close()
        print(f"[!] Only {n or 0} historical matches. Need ≥20.")
        return False

    now = datetime.now(timezone.utc)
    stats = {}
    tot_h, tot_a, tot_w = 0.0, 0.0, 0.0

    cursor.execute("SELECT home_team, away_team, home_goals, away_goals, date FROM matches")
    for home, away, hg, ag, date_str in cursor:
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
    print(f"[i] Loaded {len(stats)} teams, {n} matches. "
          f"League avg: H={_LEAGUE_HOME:.2f} A={_LEAGUE_AWAY:.2f}")
    return True


def get_team_strength(team_name):
    if not team_name:
        return (1.3, 1.3)
    if team_name in _TEAM_STATS:
        s = _TEAM_STATS[team_name]
        if s[2] > 0:
            return (s[0] / s[2], s[1] / s[2])
    # fuzzy fallback — only runs for unknown team names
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
    """Dixon-Coles correction for low-scoring outcomes."""
    if x == 0 and y == 0: return 1.0 - lh * la * rho
    if x == 0 and y == 1: return 1.0 + lh * rho
    if x == 1 and y == 0: return 1.0 + la * rho
    if x == 1 and y == 1: return 1.0 - rho
    return 1.0


def research_match(home, away):
    h_scored, h_conceded = get_team_strength(home)
    a_scored, a_conceded = get_team_strength(away)

    # Data-driven home advantage (was hard-coded 1.15 / 0.95)
    avg_goals = (_LEAGUE_HOME + _LEAGUE_AWAY) / 2.0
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

    # Dixon-Coles weighted scoreline grid (0..5 × 0..5 = 36 entries)
    total_p = 0.0
    raw = {}
    for h in range(6):
        for a in range(6):
            p = poisson_pmf(h, h_xg) * poisson_pmf(a, a_xg) * _tau(h, a, h_xg, a_xg, DIXON_RHO)
            if p < 0:
                p = 0.0
            raw[(h, a)] = p
            total_p += p

    if total_p > 0:
        for (h, a), p in raw.items():
            p = p / total_p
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
    for market_name, prob in m.items():
        if prob < MIN_PROB:
            continue
        est_odds = round((1 / prob) * 0.95, 2) if prob > 0 else 99.0
        if not (MIN_ODDS <= est_odds <= MAX_ODDS):
            continue
        if prob > best_prob:
            best_prob = prob
            best_market = market_name
            best_odds = est_odds

    if not best_market:
        best_market = max(m, key=m.get)
        best_prob = m[best_market]
        best_odds = round((1 / best_prob) * 0.95, 2)

    return best_market, best_prob, best_odds


# ==========================================
# 6. BSD FIXTURES
# ==========================================
def fetch_bsd_fixtures(date_from, date_to):
    print(f"Fetching BSD fixtures ({date_from} → {date_to})...")
    url = "https://sports.bzzoiro.com/api/v2/events/"
    params = {"date_from": date_from, "date_to": date_to}
    try:
        res = SESSION.get(url, headers=BSD_HEADERS, params=params, timeout=25)
        if res.status_code == 200:
            data = res.json().get("results", [])
            print(f"BSD returned {len(data)} events.")
            return data
        print(f"BSD HTTP {res.status_code}: {res.text[:160]}")
    except Exception as e:
        print(f"BSD Error: {e}")
    return []


# ==========================================
# 7. SPORTYBET — FIXED HEADERS + COOKIE SUPPORT
# ==========================================
def _sb_headers():
    """
    Full browser-like header set. This is what fixes the 202 / empty-body
    issue on the fixtures endpoint. Cloudflare fingerprints the entire
    header block, not just User-Agent.
    """
    h = {
        "Accept":            "application/json, text/plain, */*",
        "Accept-Language":   "en-US,en;q=0.9",
        "Content-Type":      "application/json",
        "Current-Country":   SPORTYBET_REGION.upper(),
        "Origin":            "https://www.sportybet.com",
        "Referer":           f"https://www.sportybet.com/{SPORTYBET_REGION}/sport/football",
        "User-Agent":        ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                              "AppleWebKit/537.36 (KHTML, like Gecko) "
                              "Chrome/124.0.0.0 Safari/537.36"),
        "sec-ch-ua":         '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
        "sec-ch-ua-mobile":  "?0",
        "sec-ch-ua-platform":'"Windows"',
        "Sec-Fetch-Dest":    "empty",
        "Sec-Fetch-Mode":    "cors",
        "Sec-Fetch-Site":    "same-origin",
        "X-Requested-With":  "XMLHttpRequest",
    }
    if SPORTYBET_COOKIE:
        h["Cookie"] = SPORTYBET_COOKIE
    return h


def fetch_sportybet_events(max_pages=None):
    """
    Fetch upcoming fixtures from SportyBet.
    Tries GET first (matches original), falls back to POST if GET fails.
    Returns the raw list of event dicts.
    """
    if max_pages is None:
        max_pages = MAX_SB_PAGES
    print("Fetching SportyBet fixtures...")
    all_events = []
    timestamp = int(time.time() * 1000)
    url = f"https://www.sportybet.com/api/{SPORTYBET_REGION}/factsCenter/pcUpcomingEvents"

    base_params = {
        "sportId":    "sr:sport:1",
        "marketId":   "1,10,18,29",
        "pageSize":   50,          # 100 is often capped → 50 is safer
        "option":     1,
        "timeline":   168,         # hours ahead (7 days)
        "todayGames": "false",
        "productId":  3,
        "_t":         timestamp,
    }

    for page in range(1, max_pages + 1):
        params = dict(base_params, pageNum=page)
        try:
            res = SESSION.get(url, headers=_sb_headers(), params=params, timeout=25)
            print(f"  Page {page}: HTTP {res.status_code}")

            if res.status_code == 202 and not res.text.strip():
                # Cloudflare challenge — try POST variant
                print("  [202 + empty body] Trying POST fallback...")
                res = SESSION.post(url, headers=_sb_headers(), json=params, timeout=25)
                print(f"  POST fallback: HTTP {res.status_code}")

            if res.status_code != 200:
                print(f"  Body (first 300): {res.text[:300]!r}")
                break

            data = res.json()
            if data.get("bizCode") != 10000:
                print(f"  SportyBet error: {data.get('message', 'Unknown')}")
                break

            events = data.get("data", {}).get("events", [])
            if not events:
                for t in data.get("data", {}).get("tournaments", []):
                    events.extend(t.get("events", []))
            if not events:
                print(f"  Page {page}: no events.")
                break

            all_events.extend(events)
            print(f"  Page {page}: {len(events)} events (total {len(all_events)})")
            if len(events) < 50:
                break
        except Exception as e:
            print(f"  SportyBet fetch error: {e}")
            break

    print(f"Total SportyBet events: {len(all_events)}")
    return all_events


def build_sportybet_lookup(events):
    """
    FIXED: read specifier from MARKET (not outcome).
    This is why Over/Under markets never matched before.
    """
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
            market_id   = str(mkt.get("id"))
            market_spec = mkt.get("specifier", "") or ""
            for outcome in mkt.get("outcomes", []):
                outcome_spec = outcome.get("specifier", "") or ""
                spec = market_spec or outcome_spec       # prefer market, fall back to outcome
                outcome_id = str(outcome.get("id"))
                key = (market_id, spec, outcome_id)
                markets[key] = {
                    "odds": outcome.get("odds"),
                    "desc": outcome.get("desc", ""),
                }

        lookup[(home, away)] = {
            "eventId":    event_id,
            "home_name":  ev.get("homeTeamName") or ev.get("homeTeam", {}).get("name"),
            "away_name":  ev.get("awayTeamName") or ev.get("awayTeam", {}).get("name"),
            "markets":    markets,
        }
    print(f"Built lookup for {len(lookup)} SportyBet events.")
    return lookup


# ==========================================
# 8. SPORTYBET MARKET MAPPING (preserved)
# ==========================================
def map_market_to_sportybet(market_name):
    return {
        "Home Win": ("1",  "1",  ""),
        "Draw":     ("1",  "2",  ""),
        "Away Win": ("1",  "3",  ""),
        "1X (Home or Draw)": ("10", "1", ""),
        "12 (Home or Away)": ("10", "2", ""),
        "X2 (Draw or Away)": ("10", "3", ""),
        "Over 1.5":  ("18", "12", "total=1.5"),
        "Under 1.5": ("18", "13", "total=1.5"),
        "Over 2.5":  ("18", "12", "total=2.5"),
        "Under 2.5": ("18", "13", "total=2.5"),
        "Over 3.5":  ("18", "12", "total=3.5"),
        "Under 3.5": ("18", "13", "total=3.5"),
        "GG (Yes)":  ("29", "12", ""),
        "NG (No)":   ("29", "13", ""),
    }.get(market_name)


# ==========================================
# 9. SPORTYBET BOOKING CODE — FIXED
# ==========================================
def create_sportybet_booking_code(selections):
    if not selections:
        return {"success": False, "error": "No selections"}

    url = f"https://www.sportybet.com/api/{SPORTYBET_REGION}/orders/share"
    # Include specifier on every selection — even empty string
    cleaned = []
    for s in selections:
        cleaned.append({
            "eventId":   s["eventId"],
            "marketId":  s["marketId"],
            "specifier": s.get("specifier", ""),
            "outcomeId": s["outcomeId"],
        })
    payload = {"selections": cleaned}

    print(f"Requesting booking code for {len(cleaned)} selections...")
    try:
        res = SESSION.post(url, headers=_sb_headers(), json=payload, timeout=20)
        print(f"  HTTP {res.status_code}")
        if res.status_code != 200:
            print(f"  Body: {res.text[:300]!r}")
            return {"success": False, "error": f"HTTP {res.status_code}"}
        data = res.json()
        if data.get("bizCode") == 10000 or (data.get("data") or {}).get("shareCode"):
            bd = data.get("data", {})
            code = bd.get("shareCode") or data.get("shareCode")
            share_url = bd.get("shareURL") or bd.get("shareUrl")
            print(f"  [✓] Booking code: {code}")
            return {"success": True, "shareCode": code, "shareURL": share_url}
        msg = data.get("message", "Unknown error")
        print(f"  SportyBet error: {msg}")
        return {"success": False, "error": msg}
    except Exception as e:
        print(f"  SportyBet request failed: {e}")
        return {"success": False, "error": str(e)}


def build_sportybet_code_for_ticket(top_picks, sb_lookup):
    selections = []
    unmatched  = []

    for pick in top_picks:
        home_norm = normalize_team(pick["home_team"])
        away_norm = normalize_team(pick["away_team"])
        sb_event  = sb_lookup.get((home_norm, away_norm))

        # fuzzy match if not found directly
        if not sb_event:
            all_keys = list(sb_lookup.keys())
            target = f"{home_norm} {away_norm}"
            match = get_close_matches(target, [f"{k[0]} {k[1]}" for k in all_keys], n=1, cutoff=0.7)
            if match:
                for k in all_keys:
                    if f"{k[0]} {k[1]}" == match[0]:
                        sb_event = sb_lookup[k]
                        break

        if not sb_event:
            unmatched.append(pick["match"])
            continue

        mapping = map_market_to_sportybet(pick["market"])
        if not mapping:
            unmatched.append(f"{pick['match']} ({pick['market']})")
            continue

        market_id, outcome_id, specifier = mapping

        found = False
        for key in sb_event["markets"].keys():
            if key[0] == market_id and key[2] == outcome_id:
                if not specifier or key[1] == specifier:
                    found = True
                    break
        if not found:
            print(f"  Market not on SportyBet: {pick['match']} ({pick['market']})")
            unmatched.append(f"{pick['match']} ({pick['market']})")
            continue

        selections.append({
            "eventId":   sb_event["eventId"],
            "marketId":  market_id,
            "specifier": specifier,
            "outcomeId": outcome_id,
        })
        print(f"  Mapped: {pick['match']} ({pick['market']})")

    if unmatched:
        print(f"Unmatched: {len(unmatched)} — {unmatched[:5]}{'...' if len(unmatched) > 5 else ''}")

    if not selections:
        return None, None

    print(f"Building code from {len(selections)}/{len(top_picks)} legs...")
    result = create_sportybet_booking_code(selections)
    if result["success"]:
        return result["shareCode"], result.get("shareURL")
    return None, None


# ==========================================
# 10. RESULT CHECKER (preserved, capped for memory)
# ==========================================
def check_past_results():
    print("Checking pending bets...")
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT DISTINCT ticket_id FROM pending_bets WHERE status='PENDING' LIMIT 30"
    )
    ticket_ids = [row[0] for row in cursor.fetchall()]
    if not ticket_ids:
        print("No pending tickets.")
        conn.close()
        return

    now = datetime.now(timezone.utc)
    date_from = (now - timedelta(days=3)).strftime("%Y-%m-%d")
    date_to   = now.strftime("%Y-%m-%d")

    finished_events = {}
    url = "https://sports.bzzoiro.com/api/v2/events/"
    params = {"date_from": date_from, "date_to": date_to, "status": "finished"}
    try:
        res = SESSION.get(url, headers=BSD_HEADERS, params=params, timeout=20)
        if res.status_code == 200:
            for ev in res.json().get("results", []):
                finished_events[str(ev.get("id"))] = ev
    except Exception as e:
        print(f"Result fetch error: {e}")

    for t_id in ticket_ids:
        cursor.execute(
            "SELECT bet_id, event_id, home_team, away_team, market "
            "FROM pending_bets WHERE ticket_id = ?", (t_id,)
        )
        legs = cursor.fetchall()
        legs_won, legs_processed = 0, 0
        results_text = ""

        for bet_id, ev_id, h_team, a_team, market in legs:
            ev = finished_events.get(str(ev_id))
            if not ev:
                continue
            hg, ag = ev.get("home_score"), ev.get("away_score")
            if hg is None or ag is None:
                continue
            try:
                hg, ag = int(hg), int(ag)
            except (ValueError, TypeError):
                continue

            total = hg + ag
            won = (
                (market == "Home Win" and hg > ag) or
                (market == "Away Win" and ag > hg) or
                (market == "Draw"     and hg == ag) or
                (market == "1X (Home or Draw)" and hg >= ag) or
                (market == "X2 (Draw or Away)" and ag >= hg) or
                (market == "12 (Home or Away)" and hg != ag) or
                (market == "Over 1.5"  and total > 1.5) or
                (market == "Under 1.5" and total < 1.5) or
                (market == "Over 2.5"  and total > 2.5) or
                (market == "Under 2.5" and total < 2.5) or
                (market == "Over 3.5"  and total > 3.5) or
                (market == "Under 3.5" and total < 3.5) or
                (market == "GG (Yes)" and hg > 0 and ag > 0) or
                (market == "NG (No)"  and (hg == 0 or ag == 0))
            )
            status = "WON" if won else "LOST"
            cursor.execute("UPDATE pending_bets SET status = ? WHERE bet_id = ?", (status, bet_id))
            legs_processed += 1
            if won:
                legs_won += 1
                results_text += f"WIN {h_team} {hg}-{ag} {a_team} ({market})\n"
            else:
                results_text += f"LOST {h_team} {hg}-{ag} {a_team} ({market})\n"

        if legs_processed > 0 and legs_processed == len(legs):
            header = "PARLAY WON!" if legs_won == len(legs) else "PARLAY LOST"
            msg = (f"*{header}*\nTicket: `{t_id}`\nLegs: *{legs_won}/{len(legs)}*\n"
                   f"---------------------\n{results_text}")
            send_telegram_message(msg)
            print(f"Sent results for {t_id}")

    conn.commit()
    conn.close()


# ==========================================
# 11. TICKET GENERATOR
# ==========================================
def generate_tipster_ticket():
    print(f"Building {TICKET_SIZE}-leg ticket...")
    now = datetime.now(timezone.utc)
    date_from = now.strftime("%Y-%m-%d")
    date_to   = (now + timedelta(days=DAYS_AHEAD)).strftime("%Y-%m-%d")

    fixtures_raw = fetch_bsd_fixtures(date_from, date_to)
    fixtures = []
    for ev in fixtures_raw:
        fixtures.append({
            "event_id":  str(ev.get("id")),
            "home_team": ev.get("home_team"),
            "away_team": ev.get("away_team"),
            "event_date":ev.get("event_date") or ev.get("date"),
            "league":    get_league_name(ev.get("league_id")),
        })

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
    for pick in all_picks:                                    # first 4, unique markets
        if len(top_picks) >= 4:
            break
        if pick["home_team"] in used_teams or pick["away_team"] in used_teams:
            continue
        if pick["market"] in used_markets:
            continue
        top_picks.append(pick)
        used_markets.add(pick["market"])
        used_teams.update((pick["home_team"], pick["away_team"]))

    for pick in all_picks:                                    # fill to TICKET_SIZE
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
    cursor = conn.cursor()
    for pick in top_picks:
        cursor.execute(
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
# 12. DIAGNOSTIC (run once with DIAGNOSE=1 to debug SportyBet)
# ==========================================
def diagnose_sportybet():
    print("=" * 50)
    print("SPORTYBET DIAGNOSTICS")
    print("=" * 50)
    print(f"Region:       {SPORTYBET_REGION}")
    print(f"Cookie set:   {'YES' if SPORTYBET_COOKIE else 'NO'}")
    print(f"Headers sent:")
    for k, v in _sb_headers().items():
        val = v if k != "Cookie" else (v[:40] + "...")
        print(f"  {k}: {val}")
    print()

    url = f"https://www.sportybet.com/api/{SPORTYBET_REGION}/factsCenter/pcUpcomingEvents"
    params = {
        "sportId": "sr:sport:1", "marketId": "1,10,18,29",
        "pageSize": 10, "pageNum": 1, "option": 1,
        "timeline": 24, "todayGames": "true", "productId": 3,
    }
    try:
        r = SESSION.get(url, headers=_sb_headers(), params=params, timeout=20)
        print(f"GET response: HTTP {r.status_code}, {len(r.text)} bytes")
        print(f"Body (first 400): {r.text[:400]}")
    except Exception as e:
        print(f"GET failed: {e}")
    print("=" * 50)


# ==========================================
# 13. MAIN LOOP
# ==========================================
if __name__ == "__main__":
    print("Booting Global Football Bot v2...")
    print(f"SportyBet region: {SPORTYBET_REGION} | Booking codes: "
          f"{'ON' if ENABLE_SPORTYBET else 'OFF'}")

    if os.environ.get("DIAGNOSE") == "1":
        diagnose_sportybet()
        raise SystemExit(0)

    init_db()
    load_league_map()

    while True:
        try:
            preload_team_stats()          # refresh team cache once per cycle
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
