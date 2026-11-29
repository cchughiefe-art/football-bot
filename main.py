import os
import time
import sqlite3
from datetime import datetime, timedelta, timezone
import requests
import numpy as np
import pandas as pd
from scipy.stats import poisson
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
MIN_EDGE = 0.02 

API_HOST = "api.football-data.org"
DB_NAME = "football_data.db"
COMPETITION_ID = "PL"
SEASON = 2023

HEADERS = {'X-Auth-Token': API_TOKEN}

# ==========================================
# 2. HELPER FUNCTIONS
# ==========================================
def normalize_name(name):
    if not name: return ""
    name = name.lower()
    name = name.replace(" fc", "").replace("afc ", "").replace(" and ", " & ")
    name = name.replace(".", "").replace("-", " ").strip()
    return name

def send_telegram_message(text):
    if TELEGRAM_TOKEN == "YOUR_TELEGRAM_TOKEN" or TELEGRAM_CHAT_ID == "YOUR_CHAT_ID": return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "Markdown"}
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        print(f"Telegram error: {e}")

# ==========================================
# 3. DATABASE SETUP (UPDATED)
# ==========================================
def init_db():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    # Table for historical model training
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS matches (
            fixture_id INTEGER PRIMARY KEY,
            date TEXT,
            home_team TEXT,
            away_team TEXT,
            home_goals INTEGER,
            away_goals INTEGER
        )
    ''')
    # NEW: Table for tracking pending bets
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS pending_bets (
            bet_id INTEGER PRIMARY KEY AUTOINCREMENT,
            fixture_id INTEGER,
            date TEXT,
            home_team TEXT,
            away_team TEXT,
            market TEXT,
            odds REAL,
            stake REAL,
            status TEXT DEFAULT 'PENDING'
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
    url = f"https://{API_HOST}/v4/competitions/{COMPETITION_ID}/matches"
    params = {"season": SEASON, "status": "FINISHED"}
    try:
        response = requests.get(url, headers=HEADERS, params=params, timeout=15)
        response.raise_for_status()
        save_matches_to_db(response.json().get("matches", []))
    except Exception as e:
        print(f"Failed to fetch historical data: {e}")

def fetch_upcoming_fixtures(days_ahead=14):
    now = datetime.now(timezone.utc)
    url = f"https://{API_HOST}/v4/competitions/{COMPETITION_ID}/matches"
    params = {"status": "SCHEDULED", "dateFrom": now.strftime('%Y-%m-%d'), 
              "dateTo": (now + timedelta(days=days_ahead)).strftime('%Y-%m-%d')}
    try:
        response = requests.get(url, headers=HEADERS, params=params, timeout=15)
        return response.json().get("matches", [])
    except Exception:
        return []

def fetch_finished_matches_for_results():
    """Fetches matches that finished in the last 3 days to check our bets."""
    now = datetime.now(timezone.utc)
    date_from = (now - timedelta(days=3)).strftime('%Y-%m-%d')
    url = f"https://{API_HOST}/v4/competitions/{COMPETITION_ID}/matches"
    params = {"status": "FINISHED", "dateFrom": date_from, "dateTo": now.strftime('%Y-%m-%d')}
    try:
        response = requests.get(url, headers=HEADERS, params=params, timeout=15)
        return response.json().get("matches", [])
    except Exception:
        return []

def fetch_odds():
    url = "https://api.the-odds-api.com/v4/sports/soccer_epl/odds"
    params = {"api_key": ODDS_API_KEY, "regions": "uk", "markets": "h2h,totals", "oddsFormat": "decimal"}
    try:
        response = requests.get(url, params=params, timeout=15)
        return response.json() if response.status_code == 200 else []
    except Exception:
        return []

# ==========================================
# 5. FEATURE ENGINEERING & MODELING
# ==========================================
def calculate_team_strength(team_name, conn):
    cursor = conn.cursor()
    cursor.execute('''
        SELECT SUM(CASE WHEN home_team = ? THEN home_goals ELSE away_goals END),
               SUM(CASE WHEN home_team = ? THEN away_goals ELSE home_goals END),
               COUNT(*) FROM matches WHERE home_team = ? OR away_team = ?
    ''', (team_name, team_name, team_name, team_name))
    row = cursor.fetchone()
    return (1.0, 1.0) if row[2] == 0 else (row[0] / row[2], row[1] / row[2])

def predict_all_markets(home_team, away_team, conn):
    home_scored, home_conceded = calculate_team_strength(home_team, conn)
    away_scored, away_conceded = calculate_team_strength(away_team, conn)
    home_xg = (home_scored + away_conceded) / 2 * 1.15
    away_xg = (away_scored + home_conceded) / 2 * 0.95
    
    markets = {"Home Win": 0, "Draw": 0, "Away Win": 0, "Over 2.5 Goals": 0, "Under 2.5 Goals": 0, "GG (Yes)": 0, "NG (No)": 0}
    for h in range(6):
        for a in range(6):
            prob = poisson.pmf(h, home_xg) * poisson.pmf(a, away_xg)
            if h > a: markets["Home Win"] += prob
            elif h == a: markets["Draw"] += prob
            else: markets["Away Win"] += prob
            if (h + a) > 2.5: markets["Over 2.5 Goals"] += prob
            else: markets["Under 2.5 Goals"] += prob
            if h > 0 and a > 0: markets["GG (Yes)"] += prob
            else: markets["NG (No)"] += prob
    return markets

# ==========================================
# 6. DE-VIG & KELLY FUNCTIONS
# ==========================================
def de_vig_2way(odds_a, odds_b):
    imp_a, imp_b = 1 / odds_a, 1 / odds_b
    return imp_a / (imp_a + imp_b)

def de_vig_3way(odds_h, odds_d, odds_a):
    imp_h, imp_d, imp_a = 1/odds_h, 1/odds_d, 1/odds_a
    total = imp_h + imp_d + imp_a
    return imp_h/total, imp_d/total, imp_a/total

def calculate_kelly_stake(model_prob, odds):
    b = odds - 1
    kelly_f = (b * model_prob - (1 - model_prob)) / b
    return round(kelly_f * BANKROLL * KELLY_FRACTION, 2) if kelly_f > 0 else 0.0

# ==========================================
# 7. NEW: RESULT CHECKER (SETTLEMENT ENGINE)
# ==========================================
def check_past_results():
    print("Checking results for pending bets...")
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    
    # Get pending bets
    cursor.execute("SELECT bet_id, fixture_id, home_team, away_team, market, odds, stake FROM pending_bets WHERE status = 'PENDING'")
    pending_bets = cursor.fetchall()
    
    if not pending_bets:
        print("No pending bets to check.")
        conn.close()
        return

    finished_matches = fetch_finished_matches_for_results()
    
    for bet in pending_bets:
        bet_id, f_id, h_team, a_team, market, odds, stake = bet
        
        # Find the matching finished game
        match = next((m for m in finished_matches if m['id'] == f_id), None)
        
        if not match or match['status'] != 'FINISHED':
            continue # Match hasn't finished yet
            
        h_goals = match['score']['fullTime']['home']
        a_goals = match['score']['fullTime']['away']
        total_goals = h_goals + a_goals
        
        # Evaluate the bet
        won = False
        if market == "Home Win" and h_goals > a_goals: won = True
        elif market == "Away Win" and a_goals > h_goals: won = True
        elif market == "Draw" and h_goals == a_goals: won = True
        elif market == "Over 2.5 Goals" and total_goals > 2.5: won = True
        elif market == "Under 2.5 Goals" and total_goals < 2.5: won = True
        elif market == "GG (Yes)" and h_goals > 0 and a_goals > 0: won = True
        elif market == "NG (No)" and (h_goals == 0 or a_goals == 0): won = True
        
        status = "WON" if won else "LOST"
        profit = (stake * odds) - stake if won else -stake
        
        # Update Database
        cursor.execute("UPDATE pending_bets SET status = ? WHERE bet_id = ?", (status, bet_id))
        
        # Send Telegram Notification
        emoji = "✅" if won else "❌"
        result_msg = f"{emoji} *BET {status}*\n"
        result_msg += f"🏟️ {h_team} {h_goals} - {a_goals} {a_team}\n"
        result_msg += f"🎯 Market: {market}\n"
        result_msg += f"💵 Stake: ${stake:.2f} | Odds: {odds:.2f}\n"
        result_msg += f"📊 Profit: *{'$' if profit > 0 else '-$'}{abs(profit):.2f}*"
        
        send_telegram_message(result_msg)
        print(f"Result checked: {h_team} vs {a_team} ({market}) -> {status}")

    conn.commit()
    conn.close()

# ==========================================
# 8. TICKET GENERATION & SAVING PENDING BETS
# ==========================================
def generate_ticket():
    fixtures = fetch_upcoming_fixtures(14)
    odds_data = fetch_odds()
    if not fixtures or not odds_data: return

    conn = sqlite3.connect(DB_NAME)
    candidates = []

    for fix in fixtures:
        home, away = fix['homeTeam']['name'], fix['awayTeam']['name']
        model_probs = predict_all_markets(home, away, conn)
        
        h_norm, a_norm = normalize_name(home), normalize_name(away)
        match_event = next((e for e in odds_data if normalize_name(e['home_team']) == h_norm and normalize_name(e['away_team']) == a_norm), None)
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
            fair_h, fair_d, fair_a = de_vig_3way(oh, od, oa)
            for m_name, m_prob, f_prob, odd in [("Home Win", model_probs["Home Win"], fair_h, oh), ("Draw", model_probs["Draw"], fair_d, od), ("Away Win", model_probs["Away Win"], fair_a, oa)]:
                if m_prob - f_prob > MIN_EDGE:
                    candidates.append({"fix_id": fix['id'], "home": home, "away": away, "match": f"{home} vs {away}", "market": m_name, "model_prob": round(m_prob, 4), "edge": round(m_prob - f_prob, 4), "odds": odd, "stake": calculate_kelly_stake(m_prob, odd), "utc_date": fix['utcDate']})

        # Evaluate Totals
        if 'totals' in bookie_odds:
            oo, ou = bookie_odds['totals']
            fair_over = de_vig_2way(oo, ou)
            for m_name, m_prob, f_prob, odd in [("Over 2.5 Goals", model_probs["Over 2.5 Goals"], fair_over, oo), ("Under 2.5 Goals", model_probs["Under 2.5 Goals"], 1 - fair_over, ou)]:
                if m_prob - f_prob > MIN_EDGE:
                    candidates.append({"fix_id": fix['id'], "home": home, "away": away, "match": f"{home} vs {away}", "market": m_name, "model_prob": round(m_prob, 4), "edge": round(m_prob - f_prob, 4), "odds": odd, "stake": calculate_kelly_stake(m_prob, odd), "utc_date": fix['utcDate']})

    if not candidates:
        print("No value bets found.")
        conn.close()
        return

    # Build Ticket
    candidates.sort(key=lambda x: x["edge"], reverse=True)
    ticket_legs, used_teams = [], set()
    for cand in candidates:
        if cand["home"] in used_teams or cand["away"] in used_teams: continue
        ticket_legs.append(cand)
        used_teams.add(cand["home"]); used_teams.add(cand["away"])
        if len(ticket_legs) == 3: break

    # Save to Database as PENDING
    for leg in ticket_legs:
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO pending_bets (fixture_id, date, home_team, away_team, market, odds, stake)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (leg['fix_id'], leg['utc_date'], leg['home'], leg['away'], leg['market'], leg['odds'], leg['stake']))
    conn.commit()
    conn.close()

    # Send Telegram
    joint_prob = np.prod([leg['model_prob'] for leg in ticket_legs])
    joint_odds = np.prod([leg['odds'] for leg in ticket_legs])
    total_stake = sum([leg['stake'] for leg in ticket_legs])

    telegram_msg = f"🏆 *MULTI-MARKET VALUE TICKET* 🏆\n"
    telegram_msg += f"📊 Joint Prob: *{joint_prob*100:.1f}%* | 💰 Odds: *{joint_odds:.2f}*\n"
    telegram_msg += f"💵 Total Stake: *${total_stake:.2f}*\n➖➖➖➖➖➖➖➖➖➖\n\n"
    for i, leg in enumerate(ticket_legs, 1):
        telegram_msg += f"{i}️⃣ *{leg['match']}*\n🎯 {leg['market']} @ *{leg['odds']:.2f}*\n📈 Edge: *+{leg['edge']*100:.1f}%*\n\n"
    
    send_telegram_message(telegram_msg)
    print("Ticket generated and saved to pending bets.")

# ==========================================
# 9. MAIN LOOP
# ==========================================
if __name__ == "__main__":
    init_db()
    
    # 1. First, check if we have any pending bets that need settling
    check_past_results()
    
    # 2. Backfill data if empty
    conn = sqlite3.connect(DB_NAME)
    count = conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0]
    conn.close()
    if count == 0:
        fetch_historical_data()
    
    # 3. Generate new tickets
    generate_ticket()
    
    print("Bot cycle complete. Sleeping for 12 hours...")
    # Changed to 12 hours so the bot checks results faster (Twice a day)
    time.sleep(43200) 
