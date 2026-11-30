import os
import time
import math
from datetime import datetime, timedelta, timezone
from difflib import get_close_matches
import requests
import sqlite3
import re

# ==========================================
# 1. CONFIGURATION
# ==========================================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "YOUR_TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID")
BSD_API_KEY = os.environ.get("BSD_API_KEY", "YOUR_BSD_KEY")

# SportyBet region: "ng" (Nigeria), "gh" (Ghana), "ke" (Kenya), "ug" (Uganda), etc.
SPORTYBET_REGION = os.environ.get("SPORTYBET_REGION", "ng")
ENABLE_SPORTYBET = os.environ.get("ENABLE_SPORTYBET", "true").lower() == "true"

DB_NAME = "football_data.db"
BSD_HEADERS = {"Authorization": f"Token {BSD_API_KEY}"}
TSDB_BASE = "https://www.thesportsdb.com/api/v1/json/123"

SPORTYBET_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Current-Country": SPORTYBET_REGION.upper(),
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

# Wider odds range = more picks available
MIN_ODDS = 1.18
MAX_ODDS = 2.50
TICKET_SIZE = 10
DAYS_AHEAD = 7

LEAGUE_MAP = {}

# ==========================================
# 2. HELPER FUNCTIONS
# ==========================================
def poisson_pmf(k, lam):
    if lam <= 0: return 1.0 if k == 0 else 0.0
    return (math.exp(-lam) * (lam**k)) / math.factorial(k)

def send_telegram_message(text):
    if TELEGRAM_TOKEN == "YOUR_TELEGRAM_TOKEN": return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for i in range(0, len(text), 4000):
        chunk = text[i:i+4000]
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": chunk, "parse_mode": "Markdown"}
        try:
            requests.post(url, json=payload, timeout=10)
        except Exception as e:
            print(f"Telegram Error: {e}")

def format_date(date_val):
    if not date_val: return "TBD"
    try:
        dt = datetime.fromisoformat(str(date_val).replace('Z', '+00:00'))
        return dt.strftime('%a, %d %b %H:%M UTC')
    except Exception:
        return str(date_val)[:16]

def normalize_team(name):
    """Aggressive normalization for cross-API team name matching."""
    if not name: return ""
    name = name.lower().strip()
    # Remove common club suffixes/prefixes
    for token in [" fc", " afc", " cf", " sc", " ac", " as", " ss", " us", " club",
                  " calcio", " football club", " de futbol", " de fútbol"]:
        name = name.replace(token, "")
    # Handle common abbreviations
    replacements = {
        "man utd": "manchester united", "man united": "manchester united",
        "man city": "manchester city", "newcastle utd": "newcastle",
        "tottenham hotspur": "tottenham", "wolverhampton": "wolves",
        "nottingham forest": "nottm forest", "sheffield utd": "sheffield united",
        "sheffield wed": "sheffield wednesday", "west brom": "west bromwich albion",
        "west ham utd": "west ham", "brighton": "brighton",
        "atletico madrid": "atl madrid", "athletic bilbao": "ath bilbao",
        "real betis": "betis", "real sociedad": "sociedad",
        "borussia dortmund": "dortmund", "borussia monchengladbach": "mgladbach",
        "bayern munich": "bayern munchen", "psg": "paris saint germain",
        "inter": "internazionale", "ac milan": "milan",
    }
    for old, new in replacements.items():
        if name == old: return new
    # Remove punctuation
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
            res = requests.get(url, headers=BSD_HEADERS, params=params, timeout=20)
            if res.status_code != 200: break
            data = res.json()
            leagues = data.get("results", []) if isinstance(data, dict) else data
            if not leagues: break
            for lg in leagues:
                lid = lg.get("id")
                name = lg.get("name") or lg.get("title") or f"League {lid}"
                if lid: LEAGUE_MAP[int(lid)] = name
        except Exception as e:
            print(f"League map error: {e}")
            break
    print(f"Loaded {len(LEAGUE_MAP)} league names.")

def get_league_name(league_id):
    if not league_id: return "Global League"
    try: return LEAGUE_MAP.get(int(league_id), f"League #{league_id}")
    except: return "Global League"

def init_db():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS matches (
            fixture_id TEXT PRIMARY KEY, date TEXT, home_team TEXT,
            away_team TEXT, home_goals INTEGER, away_goals INTEGER
        )
    ''')
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='pending_bets'")
    if cursor.fetchone():
        cursor.execute("PRAGMA table_info(pending_bets)")
        cols = [row[1] for row in cursor.fetchall()]
        if 'event_id' not in cols:
            cursor.execute('DROP TABLE pending_bets')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS pending_bets (
            bet_id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id TEXT, event_id TEXT,
            home_team TEXT, away_team TEXT,
            market TEXT, status TEXT DEFAULT 'PENDING'
        )
    ''')
    conn.commit()
    conn.close()

# ==========================================
# 3. TEAM STRENGTH
# ==========================================
def get_team_strength(team_name):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT SUM(CASE WHEN home_team = ? THEN home_goals ELSE away_goals END),
               SUM(CASE WHEN home_team = ? THEN away_goals ELSE home_goals END),
               COUNT(*) FROM matches WHERE home_team = ? OR away_team = ?
    ''', (team_name, team_name, team_name, team_name))
    row = cursor.fetchone()
    if row[2] == 0:
        cursor.execute("SELECT DISTINCT home_team FROM matches UNION SELECT DISTINCT away_team FROM matches")
        all_teams = [r[0] for r in cursor.fetchall() if r[0]]
        close = get_close_matches(team_name, all_teams, n=1, cutoff=0.6)
        if close:
            fuzzy = close[0]
            cursor.execute('''
                SELECT SUM(CASE WHEN home_team = ? THEN home_goals ELSE away_goals END),
                       SUM(CASE WHEN home_team = ? THEN away_goals ELSE home_goals END),
                       COUNT(*) FROM matches WHERE home_team = ? OR away_team = ?
            ''', (fuzzy, fuzzy, fuzzy, fuzzy))
            row = cursor.fetchone()
    conn.close()
    return (1.3, 1.3) if row[2] == 0 else (row[0] / row[2], row[1] / row[2])

# ==========================================
# 4. RESEARCH ENGINE
# ==========================================
def research_match(home, away):
    h_scored, h_conceded = get_team_strength(home)
    a_scored, a_conceded = get_team_strength(away)
    h_xg = (h_scored + a_conceded) / 2 * 1.15
    a_xg = (a_scored + h_conceded) / 2 * 0.95

    m = {
        "Home Win": 0, "Draw": 0, "Away Win": 0,
        "1X (Home or Draw)": 0, "X2 (Draw or Away)": 0, "12 (Home or Away)": 0,
        "Over 1.5": 0, "Under 1.5": 0,
        "Over 2.5": 0, "Under 2.5": 0,
        "Over 3.5": 0, "Under 3.5": 0,
        "GG (Yes)": 0, "NG (No)": 0
    }

    for h in range(6):
        for a in range(6):
            p = poisson_pmf(h, h_xg) * poisson_pmf(a, a_xg)
            if h > a: m["Home Win"] += p
            if h == a: m["Draw"] += p
            if a > h: m["Away Win"] += p
            if h >= a: m["1X (Home or Draw)"] += p
            if a >= h: m["X2 (Draw or Away)"] += p
            if h != a: m["12 (Home or Away)"] += p
            total = h + a
            if total > 1.5: m["Over 1.5"] += p
            else: m["Under 1.5"] += p
            if total > 2.5: m["Over 2.5"] += p
            else: m["Under 2.5"] += p
            if total > 3.5: m["Over 3.5"] += p
            else: m["Under 3.5"] += p
            if h > 0 and a > 0: m["GG (Yes)"] += p
            else: m["NG (No)"] += p

    best_market, best_prob, best_odds = None, 0, 0
    for market_name, prob in m.items():
        estimated_odds = round((1 / prob) * 0.95, 2) if prob > 0 else 99.0
        if MIN_ODDS <= estimated_odds <= MAX_ODDS:
            if prob > best_prob:
                best_prob, best_market, best_odds = prob, market_name, estimated_odds
    if not best_market:
        best_market = max(m, key=m.get)
        best_prob = m[best_market]
        best_odds = round((1 / best_prob) * 0.95, 2)
    return best_market, best_prob, best_odds

# ==========================================
# 5. SPORTYBET: FETCH FIXTURES & BUILD LOOKUP
# ==========================================
def fetch_sportybet_events(max_pages=10):
    """Paginate SportyBet's upcoming events endpoint to get all available markets."""
    print("Fetching SportyBet fixtures...")
    all_events = []
    url = f"https://www.sportybet.com/api/{SPORTYBET_REGION}/factsCenter/pcUpcomingEvents"
    
    for page in range(1, max_pages + 1):
        params = {
            "sportId": "sr:sport:1",       # Football
            "marketId": "1,10,18,29",      # 1X2, Double Chance, Over/Under, BTTS
            "pageSize": 100,
            "pageNum": page,
            "option": 1
        }
        try:
            res = requests.get(url, headers=SPORTYBET_HEADERS, params=params, timeout=20)
            if res.status_code != 200:
                print(f"SportyBet page {page} HTTP {res.status_code}")
                break
            data = res.json()
            if data.get("bizCode") != 10000:
                print(f"SportyBet error: {data.get('message')}")
                break
            events = data.get("data", {}).get("events", []) or data.get("data", {}).get("tournaments", [])
            
            # The response structure can vary. Try both formats.
            if not events:
                # Some versions return tournaments -> events
                tournaments = data.get("data", {}).get("tournaments", [])
                for t in tournaments:
                    events.extend(t.get("events", []))
            
            if not events:
                break
            all_events.extend(events)
            print(f"  Page {page}: got {len(events)} events (total {len(all_events)})")
            if len(events) < 100:
                break
        except Exception as e:
            print(f"SportyBet fetch error: {e}")
            break
    
    print(f"Total SportyBet events: {len(all_events)}")
    return all_events

def build_sportybet_lookup(events):
    """Build (home_norm, away_norm) -> {eventId, markets} dictionary."""
    lookup = {}
    for ev in events:
        home = normalize_team(ev.get("homeTeamName") or ev.get("homeTeam", {}).get("name", ""))
        away = normalize_team(ev.get("awayTeamName") or ev.get("awayTeam", {}).get("name", ""))
        if not home or not away: continue
        
        event_id = ev.get("eventId") or ev.get("id")
        if not event_id: continue
        
        # Extract markets
        markets = {}
        for mkt in ev.get("markets", []):
            market_id = str(mkt.get("id"))
            for outcome in mkt.get("outcomes", []):
                specifier = outcome.get("specifier", "")
                outcome_id = str(outcome.get("id"))
                key = (market_id, specifier, outcome_id)
                markets[key] = {
                    "odds": outcome.get("odds"),
                    "desc": outcome.get("desc", "")
                }
        
        lookup[(home, away)] = {
            "eventId": event_id,
            "home_name": ev.get("homeTeamName") or ev.get("homeTeam", {}).get("name"),
            "away_name": ev.get("awayTeamName") or ev.get("awayTeam", {}).get("name"),
            "markets": markets
        }
    print(f"Built lookup for {len(lookup)} SportyBet events.")
    return lookup

# ==========================================
# 6. SPORTYBET: MAP OUR MARKET -> THEIR IDs
# ==========================================
def map_market_to_sportybet(market_name):
    """
    Converts our internal market name to SportyBet's (marketId, outcomeId, specifier).
    Returns None if no mapping exists.
    """
    mapping = {
        # 1X2 (marketId=1, outcomes: 1=Home, 2=Draw, 3=Away)
        "Home Win":           ("1", "1", ""),
        "Draw":               ("1", "2", ""),
        "Away Win":           ("1", "3", ""),
        
        # Double Chance (marketId=10, outcomes: 1=1X, 2=12, 3=X2)
        "1X (Home or Draw)":  ("10", "1", ""),
        "12 (Home or Away)":  ("10", "2", ""),
        "X2 (Draw or Away)":  ("10", "3", ""),
        
        # Over/Under (marketId=18, outcomes: 12=Over, 13=Under, specifier=total=X.5)
        "Over 1.5":           ("18", "12", "total=1.5"),
        "Under 1.5":          ("18", "13", "total=1.5"),
        "Over 2.5":           ("18", "12", "total=2.5"),
        "Under 2.5":          ("18", "13", "total=2.5"),
        "Over 3.5":           ("18", "12", "total=3.5"),
        "Under 3.5":          ("18", "13", "total=3.5"),
        
        # BTTS (marketId=29, outcomes: 12=Yes, 13=No)
        "GG (Yes)":           ("29", "12", ""),
        "NG (No)":            ("29", "13", ""),
    }
    return mapping.get(market_name)

# ==========================================
# 7. SPORTYBET: CREATE BOOKING CODE
# ==========================================
def create_sportybet_booking_code(selections):
    """POST to SportyBet share endpoint. Returns dict with success/code/url."""
    if not selections:
        return {"success": False, "error": "No selections"}
    
    url = f"https://www.sportybet.com/api/{SPORTYBET_REGION}/orders/share"
    payload = {"selections": selections}
    
    print(f"Requesting SportyBet booking code for {len(selections)} selections...")
    try:
        res = requests.post(url, headers=SPORTYBET_HEADERS, json=payload, timeout=15)
        data = res.json()
        
        if data.get("bizCode") == 10000:
            bd = data.get("data", {})
            code = bd.get("shareCode")
            share_url = bd.get("shareURL")
            print(f"✅ Booking code: {code}")
            return {"success": True, "shareCode": code, "shareURL": share_url}
        else:
            msg = data.get("message", "Unknown error")
            print(f"❌ SportyBet error: {msg}")
            return {"success": False, "error": msg}
    except Exception as e:
        print(f"❌ SportyBet request failed: {e}")
        return {"success": False, "error": str(e)}

def build_sportybet_code_for_ticket(top_picks, sb_lookup):
    """Try to build a booking code for our ticket. Returns (code, url) or (None, None)."""
    selections = []
    unmatched = []
    
    for pick in top_picks:
        home_norm = normalize_team(pick["home_team"])
        away_norm = normalize_team(pick["away_team"])
        
        # Try exact match first
        sb_event = sb_lookup.get((home_norm, away_norm))
        
        # Fuzzy fallback: find closest event
        if not sb_event:
            all_keys = list(sb_lookup.keys())
            match = get_close_matches(f"{home_norm} {away_norm}", 
                                      [f"{k[0]} {k[1]}" for k in all_keys], 
                                      n=1, cutoff=0.7)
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
        
        # Verify the market exists in SportyBet's data for this event
        found = False
        for key, val in sb_event["markets"].items():
            if key[0] == market_id and key[2] == outcome_id:
                if not specifier or key[1] == specifier:
                    found = True
                    break
        
        if not found:
            print(f"  ⚠️ Market not found on SportyBet for {pick['match']} ({pick['market']})")
            unmatched.append(f"{pick['match']} ({pick['market']})")
            continue
        
        sel = {
            "eventId": sb_event["eventId"],
            "marketId": market_id,
            "outcomeId": outcome_id,
        }
        if specifier:
            sel["specifier"] = specifier
        
        selections.append(sel)
        print(f"  ✓ Mapped: {pick['match']} ({pick['market']})")
    
    if unmatched:
        print(f"⚠️ Unmatched picks: {unmatched}")
    
    if not selections:
        return None, None
    
    print(f"Building code from {len(selections)}/{len(top_picks)} mapped picks...")
    result = create_sportybet_booking_code(selections)
    
    if result["success"]:
        return result["shareCode"], result["shareURL"]
    return None, None

# ==========================================
# 8. BSD + TSDB DATA FETCHING
# ==========================================
def fetch_bsd_fixtures(date_from, date_to):
    print(f"Fetching BSD fixtures ({date_from} → {date_to})...")
    url = "https://sports.bzzoiro.com/api/v2/events/"
    params = {"date_from": date_from, "date_to": date_to}
    try:
        res = requests.get(url, headers=BSD_HEADERS, params=params, timeout=20)
        if res.status_code == 200:
            data = res.json().get("results", [])
            print(f"BSD returned {len(data)} events.")
            return data
    except Exception as e:
        print(f"BSD Error: {e}")
    return []

# ==========================================
# 9. RESULT CHECKER
# ==========================================
def check_past_results():
    print("Checking pending bets...")
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT DISTINCT ticket_id FROM pending_bets WHERE status = 'PENDING'")
    ticket_ids = [row[0] for row in cursor.fetchall()]
    if not ticket_ids:
        print("No pending tickets.")
        conn.close()
        return

    now = datetime.now(timezone.utc)
    date_from = (now - timedelta(days=3)).strftime('%Y-%m-%d')
    date_to = now.strftime('%Y-%m-%d')

    finished_events = {}
    url = "https://sports.bzzoiro.com/api/v2/events/"
    params = {"date_from": date_from, "date_to": date_to, "status": "finished"}
    try:
        res = requests.get(url, headers=BSD_HEADERS, params=params, timeout=20)
        if res.status_code == 200:
            for ev in res.json().get("results", []):
                finished_events[str(ev.get("id"))] = ev
    except Exception as e:
        print(f"Result fetch error: {e}")

    for t_id in ticket_ids:
        cursor.execute("SELECT bet_id, event_id, home_team, away_team, market FROM pending_bets WHERE ticket_id = ?", (t_id,))
        legs = cursor.fetchall()
        legs_won, legs_processed = 0, 0
        results_text = ""

        for leg in legs:
            bet_id, ev_id, h_team, a_team, market = leg
            ev = finished_events.get(str(ev_id))
            if not ev: continue
            hg = ev.get("home_score")
            ag = ev.get("away_score")
            if hg is None or ag is None: continue
            try: hg, ag = int(hg), int(ag)
            except: continue

            total = hg + ag
            won = False
            if market == "Home Win" and hg > ag: won = True
            elif market == "Away Win" and ag > hg: won = True
            elif market == "Draw" and hg == ag: won = True
            elif market == "1X (Home or D
