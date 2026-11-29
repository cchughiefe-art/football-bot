import os
import time
import sqlite3
import math
from datetime import datetime, timedelta, timezone
import requests
import json

# ==========================================
# 1. CONFIGURATION
# ==========================================
API_TOKEN = os.environ.get("FOOTBALL_API_KEY", "YOUR_TOKEN_HERE")
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "YOUR_TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID")
ODDS_API_KEY = os.environ.get("ODDS_API_KEY", "YOUR_ODDS_API_KEY")

BANKROLL = float(os.environ.get("BANKROLL", 1000.0))
KELLY_FRACTION = 0.25  
MIN_EDGE = 0.02 # 2% minimum edge for a value bet

API_HOST = "api.football-data.org"
DB_NAME = "football_data.db"
COMPETITION_ID = "PL"

HEADERS = {'X-Auth-Token': API_TOKEN}

# ==========================================
# 2. HELPER FUNCTIONS
# ==========================================
def poisson_pmf(k, lam):
    """Pure Python Poisson Probability Mass Function."""
    if lam <= 0: return 1.0 if k == 0 else 0.0
    return (math.exp(-lam) * (lam**k)) / math.factorial(k)

def normalize_name(name):
    """Normalizes team names so Football-Data and The Odds API match perfectly."""
    if not name: return ""
    name = name.lower()
    name = name.replace(" fc", "").replace("afc ", "").replace(" and ", " & ")
    name = name.replace(".", "").replace("-", " ").replace("'", "").strip()
    # Common alias fixes
    name = name.replace("manchester utd", "manchester united")
    name = name.replace("man utd", "manchester united")
    name = name.replace("man city", "manchester city")
    name = name.replace("wolves", "wolverhampton wanderers")
    return name

def send_telegram_message(text):
    if TELEGRAM_TOKEN == "YOUR_TELEGRAM_TOKEN" or TELEGRAM_CHAT_ID == "YOUR_CHAT_ID": return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for i in range(0, len(text), 4000):
        chunk = text[i:i+4000]
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": chunk, "parse_mode": "Markdown"}
        try:
            requests.post(url, json=payload, timeout=10)
        except Exception as e:
            print(f"Telegram error: {e}")

# ==========================================
# 3. DATABASE SETUP
# ==========================================
def init_db():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    # Table for training data
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS matches (
            fixture_id INTEGER PRIMARY KEY, date TEXT, home_team TEXT, 
            away_team TEXT, home_goals INTEGER, away_goals INTEGER
        )
    ''')
    # Table for tracking our bets
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS pending_bets (
            bet_id INTEGER PRIMARY KEY AUTOINCREMENT, fixture_id INTEGER, date TEXT,
            home_team TEXT, away_team TEXT, market TEXT, odds REAL, stake REAL, status TEXT DEFAULT 'PENDING'
        )
    ''')
    conn.commit()
    conn.close()

def save_matches_to_db(matches):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    for m in matches:
        if m.get('status') == 'FINISHED' and m.get('score', {}).get('fullTime', {}).get('home') is not None:
            cursor.execute('''
                INSERT OR IGNORE INTO matches (fixture_id, date, home_team, away_team, home_goals, away_goals)
                VALUES (?, ?, ?, ?, ?, ?)
            ''', (m['id'], m['utcDate'], m['homeTeam']['name'], m['awayTeam']['name'],
                  m['score']['fullTime']['home'], m['score']['fullTime']['away']))
    conn.commit()
    conn.close()

# ==========================================
# 4. DATA FETCHING
# ==========================================
def fetch_historical_data():
    print("Fetching historical data for training...")
    url = f"https://{API_HOST}/v4/competitions/{COMPETITION_ID}/matches"
    params = {"season": 2023, "status": "FINISHED"}
    try:
        res = requests.get(url, headers=HEADERS, params=params, timeout=15)
        if res.status_code == 200: save_matches_to_db(res.json().get("matches", []))
    except Exception as e: print(f"Error fetching history: {e}")

def fetch_upcoming_fixtures(days_ahead=4):
    """Fetches matches for the next N days."""
    now = datetime.now(timezone.utc)
    url = f"https://{API_HOST}/v4/competitions/{COMPETITION_ID}/matches"
    params = {"status": "SCHEDULED", "dateFrom": now.strftime('%Y-%m-%d'), 
              "dateTo": (now + timedelta(days=days_ahead)).strftime('%Y-%m-%d')}
    try:
        res = requests.get(url, headers=HEADERS, params=params, timeout=15)
        return res.json().get("matches", [])
    except Exception: return []

def fetch_finished_matches():
    """Fetches matches finished in the last 4 days to check our bets."""
    now = datetime.now(timezone.utc)
    url = f"https://{API_HOST}/v4/competitions/{COMPETITION_ID}/matches"
    params = {"status": "FINISHED", "dateFrom": (now - timedelta(days=4)).strftime('%Y-%m-%d'), 
              "dateTo": now.strftime('%Y-%m-%d')}
    try:
        res = requests.get(url, headers=HEADERS, params=params, timeout=15)
        return res.json().get("matches", [])
    except Exception: return []

def fetch_odds():
    print("Fetching live odds...")
    url = "https://api.the-odds-api.com/v4/sports/soccer_epl/odds"
    params = {"api_key": ODDS_API_KEY, "regions": "uk", "markets": "h2h,totals", "oddsFormat": "decimal"}
    try:
        res = requests.get(url, params=params, timeout=15)
        return res.json() if res.status_code == 200 else []
    except Exception: return []

# ==========================================
# 5. MATH & MODEL
# ==========================================
def get_team_strength(team_name, conn):
    cursor = conn.cursor()
    cursor.execute('''
        SELECT SUM(CASE WHEN home_team = ? THEN home_goals ELSE away_goals END),
               SUM(CASE WHEN home_team = ? THEN away_goals ELSE home_goals END),
               COUNT(*) FROM matches WHERE home_team = ? OR away_team = ?
    ''', (team_name, team_name, team_name, team_name))
    row = cursor.fetchone()
    return (1.0, 1.0) if row[2] == 0 else (row[0] / row[2], row[1] / row[2])

def predict_all_markets(home_team, away_team, conn):
    h_scored, h_conceded = get_team_strength(home_team, conn)
    a_scored, a_conceded = get_team_strength(away_team, conn)
    
    h_xg = (h_scored + a_conceded) / 2 * 1.15
    a_xg = (a_scored + h_conceded) / 2 * 0.95
    
    markets = {"Home Win": 0, "Draw": 0, "Away Win": 0, "Over 2.5": 0, "Under 2.5": 0, "GG": 0, "NG": 0}
    for h in range(6):
        for a in range(6):
            prob = poisson_pmf(h, h_xg) * poisson_pmf(a, a_xg)
            if h > a: markets["Home Win"] += prob
            elif h == a: markets["Draw"] += prob
            else: markets["Away Win"] += prob
            if (h + a) > 2.5: markets["Over 2.5"] += prob
            else: markets["Under 2.5"] += prob
            if h > 0 and a > 0: markets["GG"] += prob
            else: markets["NG"] += prob
    return {k: round(v, 4) for k, v in markets.items()}

def de_vig_3way(oh, od, oa):
    ih, id, ia = 1/oh, 1/od, 1/oa
    tot = ih + id + ia
    return ih/tot, id/tot, ia/tot

def de_vig_2way(oa, ob):
    ia, ib = 1/oa, 1/ob
    return ia / (ia + ib)

def calculate_kelly_stake(prob, odds):
    b = odds - 1
    k = (b * prob - (1 - prob)) / b
    return round(k * BANKROLL * KELLY_FRACTION, 2) if k > 0 else 0.0

# ==========================================
# 6. RESULT CHECKER (SETTLEMENT ENGINE)
# ==========================================
def check_past_results():
    print("Checking pending bets for results...")
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT bet_id, fixture_id, home_team, away_team, market, odds, stake FROM pending_bets WHERE status = 'PENDING'")
    bets = cursor.fetchall()
    
    if not bets:
        conn.close()
        return

    finished = fetch_finished_matches()
    
    for bet in bets:
        bet_id, f_id, h_team, a_team, market, odds, stake = bet
        match = next((m for m in finished if m['id'] == f_id), None)
        
        if not match: continue
            
        hg = match['score']['fullTime']['home']
        ag = match['score']['fullTime']['away']
        total = hg + ag
        
        won = False
        if market == "Home Win" and hg > ag: won = True
        elif market == "Away Win" and ag > hg: won = True
        elif market == "Draw" and hg == ag: won = True
        elif market == "Over 2.5" and total > 2.5: won = True
        elif market == "Under 2.5" and total < 2.5: won = True
        elif market == "GG" and hg > 0 and ag > 0: won = True
        elif market == "NG" and (hg == 0 or ag == 0): won = True
        
        status = "WON" if won else "LOST"
        profit = (stake * odds) - stake if won else -stake
        
        cursor.execute("UPDATE pending_bets SET status = ? WHERE bet_id = ?", (status, bet_id))
        
        emoji = "✅" if won else "❌"
        msg = f"{emoji} *BET {status}*\n🏟️ {h_team} {hg} - {ag} {a_team}\n🎯 Market: {market}\n💵 Stake: ${stake:.2f} | Odds: {odds:.2f}\n📊 Profit: *{'$' if profit > 0 else '-$'}{abs(profit):.2f}*"
        send_telegram_message(msg)
        print(f"Result: {h_team} vs {a_team} -> {status}")

    conn.commit()
    conn.close()

# ==========================================
# 7. TICKET GENERATOR
# ==========================================
def generate_ticket():
    print("Scanning for new value bets...")
    fixtures = fetch_upcoming_fixtures(4)
    if not fixtures: 
        print("No upcoming matches found.")
        return
        
    odds_data = fetch_odds()
    if not odds_data:
        print("No odds data available.")
        return

    conn = sqlite3.connect(DB_NAME)
    candidates = []

    for fix in fixtures:
        home, away = fix['homeTeam']['name'], fix['awayTeam']['name']
        probs = predict_all_markets(home, away, conn)
        
        h_norm, a_norm = normalize_name(home), normalize_name(away)
        match_event = next((e for e in odds_data if normalize_name(e.get('home_team', '')) == h_norm and normalize_name(e.get('away_team', '')) == a_norm), None)
        
        if not match_event: continue

        bookie_odds = {}
        for bookie in match_event.get('bookmakers', []):
            for mkt in bookie.get('markets', []):
                if mkt['key'] == 'h2h':
                    outs = {o['name'].lower(): o['price'] for o in mkt['outcomes']}
                    if h_norm in outs and 'draw' in outs and a_norm in outs:
                        bookie_odds['h2h'] = (outs[h_norm], outs['draw'], outs[a_norm])
                elif mkt['key'] == 'totals':
                    outs = {o['name'].lower(): o['price'] for o in mkt['outcomes'] if o.get('point') == 2.5}
                    if 'over' in outs and 'under' in outs:
                        bookie_odds['totals'] = (outs['over'], outs['under'])

        # Evaluate 1X2
        if 'h2h' in bookie_odds:
            oh, od, oa = bookie_odds['h2h']
            fh, fd, fa = de_vig_3way(oh, od, oa)
            for m_name, m_prob, f_prob, odd in [("Home Win", probs["Home Win"], fh, oh), ("Draw", probs["Draw"], fd, od), ("Away Win", probs["Away Win"], fa, oa)]:
                edge = m_prob - f_prob
                if edge > MIN_EDGE and m_prob > 0.40: # Avoid crazy long shots
                    candidates.append({"fix_id": fix['id'], "home": home, "away": away, "match": f"{home} vs {away}", "market": m_name, "model_prob": round(m_prob, 4), "edge": round(edge, 4), "odds": odd, "stake": calculate_kelly_stake(m_prob, odd), "utc_date": fix['utcDate']})

        # Evaluate Totals
        if 'totals' in bookie_odds:
            oo, ou = bookie_odds['totals']
            fo = de_vig_2way(oo, ou)
            for m_name, m_prob, f_prob, odd in [("Over 2.5", probs["Over 2.5"], fo, oo), ("Under 2.5", probs["Under 2.5"], 1-fo, ou)]:
                edge = m_prob - f_prob
                if edge > MIN_EDGE and m_prob > 0.40:
                    candidates.append({"fix_id": fix['id'], "home": home, "away": away, "match": f"{home} vs {away}", "market": m_name, "model_prob": round(m_prob, 4), "edge": round(edge, 4), "odds": odd, "stake": calculate_kelly_stake(m_prob, odd), "utc_date": fix['utcDate']})

    if not candidates:
        print("No value bets found today.")
        conn.close()
        return

    # Build ticket (max 3 legs, no duplicate teams)
    candidates.sort(key=lambda x: x["edge"], reverse=True)
    ticket_legs, used_teams = [], set()
    for cand in candidates:
        if cand["home"] in used_teams or cand["away"] in used_teams: continue
        ticket_legs.append(cand)
        used_teams.add(cand["home"]); used_teams.add(cand["away"])
        if len(ticket_legs) == 3: break

    # Save to Database
    for leg in ticket_legs:
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO pending_bets (fixture_id, date, home_team, away_team, market, odds, stake)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (leg['fix_id'], leg['utc_date'], leg['home'], leg['away'], leg['market'], leg['odds'], leg['stake']))
    conn.commit()
    conn.close()

    # Send Telegram
    joint_prob = math.prod([leg['model_prob'] for leg in ticket_legs])
    joint_odds = math.prod([leg['odds'] for leg in ticket_legs])
    total_stake = sum([leg['stake'] for leg in ticket_legs])

    msg = f"🏆 *MULTI-MARKET VALUE TICKET* 🏆\n"
    msg += f"📊 Joint Prob: *{joint_prob*100:.1f}%* | 💰 Odds: *{joint_odds:.2f}*\n"
    msg += f"💵 Total Stake: *${total_stake:.2f}*\n➖➖➖➖➖➖➖➖➖➖\n\n"
    
    for i, leg in enumerate(ticket_legs, 1):
        match_date = datetime.fromisoformat(leg['utc_date'].replace('Z', '+00:00')).strftime('%a, %d %b %H:%M UTC')
        msg += f"{i}️⃣ *{leg['match']}*\n📅 _{match_date}_\n🎯 {leg['market']} @ *{leg['odds']:.2f}*\n📈 Edge: *+{leg['edge']*100:.1f}%*\n💵 Stake: *${leg['stake']:.2f}*\n\n"
    
    send_telegram_message(msg)
    print("Ticket generated and saved to database.")

# ==========================================
# 8. MAIN LOOP
# ==========================================
if __name__ == "__main__":
    init_db()
    
    # Check if we need to download historical training data
    conn = sqlite3.connect(DB_NAME)
    count = conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0]
    conn.close()
    if count == 0:
        fetch_historical_data()
    
    # Run the cycle
    check_past_results()  # 1. Check yesterday's bets
    generate_ticket()     # 2. Find today's value bets
    
    print("Bot cycle complete. Sleeping for 12 hours...")
    time.sleep(43200) # Sleep 12 hours, then check results and find new bets again
