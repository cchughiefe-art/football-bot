import os
import time
import math
from datetime import datetime, timedelta, timezone
from difflib import get_close_matches
import requests
import sqlite3

# ==========================================
# 1. CONFIGURATION
# ==========================================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "YOUR_TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID")
BSD_API_KEY = os.environ.get("BSD_API_KEY", "YOUR_BSD_KEY")

DB_NAME = "football_data.db"
BSD_HEADERS = {"Authorization": f"Token {BSD_API_KEY}"}
TSDB_BASE = "https://www.thesportsdb.com/api/v1/json/123"

# Wider ranges = more picks available
MIN_ODDS = 1.18      # ~80% probability (very safe)
MAX_ODDS = 2.50      # ~40% probability (good value)
TICKET_SIZE = 10
DAYS_AHEAD = 7       # Scan 7 days to get enough fixtures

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
    """Turn BSD ISO date into a clean display string."""
    if not date_val: return "TBD"
    try:
        dt = datetime.fromisoformat(str(date_val).replace('Z', '+00:00'))
        return dt.strftime('%a, %d %b %H:%M UTC')
    except Exception:
        return str(date_val)[:16]

def load_league_map():
    """Loads league names, paginating to get as many as possible."""
    global LEAGUE_MAP
    print("Loading league names from BSD...")
    for offset in range(0, 1000, 100):
        url = "https://sports.bzzoiro.com/api/v2/leagues/"
        params = {"limit": 100, "offset": offset}
        try:
            res = requests.get(url, headers=BSD_HEADERS, params=params, timeout=20)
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
            print(f"League map error at offset {offset}: {e}")
            break
    print(f"Loaded {len(LEAGUE_MAP)} league names.")

def get_league_name(league_id):
    if not league_id:
        return "Global League"
    try:
        return LEAGUE_MAP.get(int(league_id), f"League #{league_id}")
    except (ValueError, TypeError):
        return "Global League"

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
# 5. DATA FETCHING
# ==========================================
def fetch_bsd_fixtures(date_from, date_to):
    print(f"Fetching fixtures via BSD ({date_from} → {date_to})...")
    url = "https://sports.bzzoiro.com/api/v2/events/"
    params = {"date_from": date_from, "date_to": date_to}
    try:
        res = requests.get(url, headers=BSD_HEADERS, params=params, timeout=20)
        if res.status_code == 200:
            data = res.json().get("results", [])
            print(f"BSD returned {len(data)} events.")
            return data
        print(f"BSD Status: {res.status_code}")
    except Exception as e:
        print(f"BSD Error: {e}")
    return []

def fetch_tsdb_fixtures(date_str):
    url = f"{TSDB_BASE}/eventsday.php?d={date_str}&s=Soccer"
    try:
        res = requests.get(url, timeout=15)
        if res.status_code == 200:
            return res.json().get("events") or []
    except Exception:
        pass
    return []

# ==========================================
# 6. RESULT CHECKER
# ==========================================
def check_past_results():
    print("Checking pending bets for results...")
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT DISTINCT ticket_id FROM pending_bets WHERE status = 'PENDING'")
    ticket_ids = [row[0] for row in cursor.fetchall()]
    if not ticket_ids:
        print("No pending tickets found.")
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

    if not finished_events:
        for i in range(1, 4):
            d = (now - timedelta(days=i)).strftime('%Y-%m-%d')
            for ev in fetch_tsdb_fixtures(d):
                finished_events[str(ev.get("idEvent"))] = ev

    for t_id in ticket_ids:
        cursor.execute("SELECT bet_id, event_id, home_team, away_team, market FROM pending_bets WHERE ticket_id = ?", (t_id,))
        legs = cursor.fetchall()
        legs_won, legs_processed = 0, 0
        results_text = ""

        for leg in legs:
            bet_id, ev_id, h_team, a_team, market = leg
            ev = finished_events.get(str(ev_id))
            if not ev: continue
            hg = ev.get("home_score", ev.get("intHomeScore"))
            ag = ev.get("away_score", ev.get("intAwayScore"))
            if hg is None or ag is None: continue
            try: hg, ag = int(hg), int(ag)
            except (ValueError, TypeError): continue

            total = hg + ag
            won = False
            if market == "Home Win" and hg > ag: won = True
            elif market == "Away Win" and ag > hg: won = True
            elif market == "Draw" and hg == ag: won = True
            elif market == "1X (Home or Draw)" and hg >= ag: won = True
            elif market == "X2 (Draw or Away)" and ag >= hg: won = True
            elif market == "12 (Home or Away)" and hg != ag: won = True
            elif market == "Over 1.5" and total > 1.5: won = True
            elif market == "Under 1.5" and total < 1.5: won = True
            elif market == "Over 2.5" and total > 2.5: won = True
            elif market == "Under 2.5" and total < 2.5: won = True
            elif market == "Over 3.5" and total > 3.5: won = True
            elif market == "Under 3.5" and total < 3.5: won = True
            elif market == "GG (Yes)" and hg > 0 and ag > 0: won = True
            elif market == "NG (No)" and (hg == 0 or ag == 0): won = True

            status = "WON" if won else "LOST"
            cursor.execute("UPDATE pending_bets SET status = ? WHERE bet_id = ?", (status, bet_id))
            legs_processed += 1
            if won:
                legs_won += 1
                results_text += f"✅ {h_team} {hg}-{ag} {a_team} ({market})\n"
            else:
                results_text += f"❌ {h_team} {hg}-{ag} {a_team} ({market})\n"

        if legs_processed == len(legs) and legs_processed > 0:
            header = "🏆 *PARLAY WON!* 🏆" if legs_won == len(legs) else "❌ *PARLAY LOST* ❌"
            msg = f"{header}\n🎟️ Ticket: `{t_id}`\n📊 Legs Won: *{legs_won}/{len(legs)}*\n"
            msg += "➖➖➖➖➖➖➖➖➖➖\n" + results_text
            send_telegram_message(msg)
            print(f"Sent results for ticket {t_id}")

    conn.commit()
    conn.close()

# ==========================================
# 7. TICKET GENERATOR (ROBUST 10-LEG BUILDER)
# ==========================================
def generate_tipster_ticket():
    print(f"Building {TICKET_SIZE}-leg ticket...")
    now = datetime.now(timezone.utc)
    date_from = now.strftime('%Y-%m-%d')
    date_to = (now + timedelta(days=DAYS_AHEAD)).strftime('%Y-%m-%d')

    fixtures_raw = fetch_bsd_fixtures(date_from, date_to)

    fixtures = []
    for ev in fixtures_raw:
        fixtures.append({
            "event_id": str(ev.get("id")),
            "home_team": ev.get("home_team"),
            "away_team": ev.get("away_team"),
            "event_date": ev.get("event_date") or ev.get("date"),
            "league": get_league_name(ev.get("league_id"))
        })

    if not fixtures:
        print("BSD returned no fixtures. Trying TheSportsDB...")
        for i in range(0, DAYS_AHEAD):
            d = (now + timedelta(days=i)).strftime('%Y-%m-%d')
            for ev in fetch_tsdb_fixtures(d):
                fixtures.append({
                    "event_id": str(ev.get("idEvent")),
                    "home_team": ev.get("strHomeTeam"),
                    "away_team": ev.get("strAwayTeam"),
                    "event_date": ev.get("dateEvent"),
                    "league": ev.get("strLeague") or "Global League"
                })
            time.sleep(1)

    if not fixtures:
        print("No fixtures found.")
        return

    # Research every match
    all_researched_picks = []
    for fix in fixtures:
        home, away = fix.get("home_team"), fix.get("away_team")
        if not home or not away: continue
        market, prob, odds = research_match(home, away)
        all_researched_picks.append({
            "event_id": fix.get("event_id"),
            "league": fix.get("league"),
            "match": f"{home} vs {away}",
            "home_team": home,
            "away_team": away,
            "market": market,
            "prob": prob,
            "odds": odds,
            "date": fix.get("event_date")
        })

    if not all_researched_picks:
        print("No qualifying picks found.")
        return

    all_researched_picks.sort(key=lambda x: x["prob"], reverse=True)
    print(f"Total qualified picks: {len(all_researched_picks)}")

    # ====== TWO-PASS TICKET BUILDER ======
    top_picks = []
    used_teams = set()

    # PASS 1: First 4 legs with UNIQUE markets
    used_markets = set()
    for pick in all_researched_picks:
        if len(top_picks) >= 4: break
        if pick["home_team"] in used_teams or pick["away_team"] in used_teams: continue
        if pick["market"] in used_markets: continue
        top_picks.append(pick)
        used_markets.add(pick["market"])
        used_teams.add(pick["home_team"])
        used_teams.add(pick["away_team"])

    # PASS 2: Fill the rest with best remaining (allow market repeat, no team repeat)
    for pick in all_researched_picks:
        if len(top_picks) >= TICKET_SIZE: break
        if pick in top_picks: continue
        if pick["home_team"] in used_teams or pick["away_team"] in used_teams: continue
        top_picks.append(pick)
        used_teams.add(pick["home_team"])
        used_teams.add(pick["away_team"])

    if len(top_picks) < TICKET_SIZE:
        print(f"⚠️ Only {len(top_picks)} legs available after filtering. Sending partial ticket.")

    if not top_picks:
        print("Could not build any ticket.")
        return

    ticket_id = f"TK-{int(time.time())}"

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    for pick in top_picks:
        cursor.execute('''
            INSERT INTO pending_bets (ticket_id, event_id, home_team, away_team, market)
            VALUES (?, ?, ?, ?, ?)
        ''', (ticket_id, pick['event_id'], pick['home_team'], pick['away_team'], pick['market']))
    conn.commit()
    conn.close()

    joint_prob = math.prod([bet['prob'] for bet in top_picks])
    joint_odds = math.prod([bet['odds'] for bet in top_picks])

    msg = f"🔥 *{len(top_picks)}-LEG GLOBAL PARLAY* 🔥\n"
    msg += f"🎟️ ID: `{ticket_id}`\n"
    msg += f"💰 *Estimated Odds: ~{joint_odds:.2f}*\n"
    msg += f"📊 Joint Probability: *{joint_prob*100:.2f}%*\n"
    msg += "➖➖➖➖➖➖➖➖➖➖\n\n"

    for i, bet in enumerate(top_picks, 1):
        msg += f"{i}️⃣ *{bet['match']}*\n"
        msg += f"📅 _{format_date(bet['date'])}_\n"
        msg += f"🏆 _{bet['league']}_\n"
        msg += f"🎯 *{bet['market']}* @ ~{bet['odds']:.2f}\n"
        msg += f"📊 Confidence: *{bet['prob']*100:.1f}%*\n\n"

    msg += "➖➖➖➖➖➖➖➖➖➖\n"
    msg += "👉 _Bet responsibly. Join our VIP for premium single bets._"

    send_telegram_message(msg)
    print(f"Ticket {ticket_id} sent with {len(top_picks)} legs.")

# ==========================================
# 8. MAIN LOOP
# ==========================================
if __name__ == "__main__":
    print("Booting Global Football Bot...")
    init_db()
    load_league_map()

    while True:
        try:
            check_past_results()
            generate_tipster_ticket()
        except Exception as e:
            print(f"Main loop error: {e}")

        print("Cycle complete. Sleeping for 12 hours...")
        time.sleep(43200)
