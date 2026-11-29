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
MIN_EDGE = 0.02 # 2% minimum edge to qualify as a value bet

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
    if TELEGRAM_TOKEN == "YOUR_TELEGRAM_TOKEN" or TELEGRAM_CHAT_ID == "YOUR_CHAT_ID":
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "Markdown"}
    try:
        requests.post(url, json=payload, timeout=10)
        print("Telegram notification sent successfully!")
    except Exception as e:
        print(f"Failed to send Telegram message: {e}")

# ==========================================
# 3. DATABASE SETUP
# ==========================================
def init_db():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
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
    conn.commit()
    conn.close()

def save_matches_to_db(matches):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    added = 0
    for m in matches:
        if m.get('status') == 'FINISHED' and m.get('score', {}).get('fullTime', {}).get('home') is not None:
            cursor.execute('''
                INSERT OR IGNORE INTO matches (fixture_id, date, home_team, away_team, home_goals, away_goals)
                VALUES (?, ?, ?, ?, ?, ?)
            ''', (m['id'], m['utcDate'], m['homeTeam']['name'], m['awayTeam']['name'],
                  m['score']['fullTime']['home'], m['score']['fullTime']['away']))
            if cursor.rowcount > 0: added += 1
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
    date_from = now.strftime('%Y-%m-%d')
    date_to = (now + timedelta(days=days_ahead)).strftime('%Y-%m-%d')
    url = f"https://{API_HOST}/v4/competitions/{COMPETITION_ID}/matches"
    params = {"status": "SCHEDULED", "dateFrom": date_from, "dateTo": date_to}
    try:
        response = requests.get(url, headers=HEADERS, params=params, timeout=15)
        response.raise_for_status()
        return response.json().get("matches", [])
    except Exception as e:
        return []

def fetch_odds():
    print("Fetching live odds (1X2 & Totals)...")
    url = "https://api.the-odds-api.com/v4/sports/soccer_epl/odds"
    # We now ask for BOTH h2h (1X2) and totals (Over/Under)
    params = {"api_key": ODDS_API_KEY, "regions": "uk", "markets": "h2h,totals", "oddsFormat": "decimal"}
    try:
        response = requests.get(url, params=params, timeout=15)
        response.raise_for_status()
        return response.json()
    except Exception as e:
        print(f"Failed to fetch odds: {e}")
        return []

# ==========================================
# 5. THE ALL-MARKETS POISSON MODEL
# ==========================================
def calculate_team_strength(team_name, conn):
    cursor = conn.cursor()
    cursor.execute('''
        SELECT SUM(CASE WHEN home_team = ? THEN home_goals ELSE away_goals END),
               SUM(CASE WHEN home_team = ? THEN away_goals ELSE home_goals END),
               COUNT(*) FROM matches WHERE home_team = ? OR away_team = ?
    ''', (team_name, team_name, team_name, team_name))
    row = cursor.fetchone()
    if row[2] == 0: return 1.0, 1.0
    return row[0] / row[2], row[1] / row[2]

def predict_all_markets(home_team, away_team, conn):
    """Calculates probabilities for 1X2, Over/Under 2.5, and GG/NG."""
    home_scored, home_conceded = calculate_team_strength(home_team, conn)
    away_scored, away_conceded = calculate_team_strength(away_team, conn)
    
    home_xg = (home_scored + away_conceded) / 2 * 1.15
    away_xg = (away_scored + home_conceded) / 2 * 0.95
    
    max_goals = 5
    markets = {
        "Home Win": 0, "Draw": 0, "Away Win": 0,
        "Over 2.5 Goals": 0, "Under 2.5 Goals": 0,
        "GG (Yes)": 0, "NG (No)": 0
    }
    
    for h in range(max_goals + 1):
        for a in range(max_goals + 1):
            prob = poisson.pmf(h, home_xg) * poisson.pmf(a, away_xg)
            
            # 1X2
            if h > a: markets["Home Win"] += prob
            elif h == a: markets["Draw"] += prob
            else: markets["Away Win"] += prob
            
            # Totals
            if (h + a) > 2.5: markets["Over 2.5 Goals"] += prob
            else: markets["Under 2.5 Goals"] += prob
            
            # GG/NG (Both Teams to Score)
            if h > 0 and a > 0: markets["GG (Yes)"] += prob
            else: markets["NG (No)"] += prob

    return markets

# ==========================================
# 6. ODDS PARSING & DE-VIGGING
# ==========================================
def de_vig_2way(odds_a, odds_b):
    imp_a = 1 / odds_a
    imp_b = 1 / odds_b
    total = imp_a + imp_b
    return imp_a / total

def de_vig_3way(odds_h, odds_d, odds_a):
    imp_h, imp_d, imp_a = 1/odds_h, 1/odds_d, 1/odds_a
    total = imp_h + imp_d + imp_a
    return imp_h / total, imp_d / total, imp_a / total

def calculate_kelly_stake(model_prob, odds):
    b = odds - 1
    kelly_f = (b * model_prob - (1 - model_prob)) / b
    if kelly_f <= 0: return 0.0
    return round(kelly_f * BANKROLL * KELLY_FRACTION, 2)

# ==========================================
# 7. TICKET GENERATION (THE VALUE ENGINE)
# ==========================================
def generate_ticket():
    fixtures = fetch_upcoming_fixtures(14)
    if not fixtures: return
    odds_data = fetch_odds()
    if not odds_data: return

    conn = sqlite3.connect(DB_NAME)
    candidates = []

    for fix in fixtures:
        home = fix['homeTeam']['name']
        away = fix['awayTeam']['name']
        
        # 1. Get probabilities for all markets
        model_probs = predict_all_markets(home, away, conn)
        
        # 2. Find matching odds from The Odds API
        h_norm, a_norm = normalize_name(home), normalize_name(away)
        match_event = next((e for e in odds_data if normalize_name(e['home_team']) == h_norm and normalize_name(e['away_team']) == a_norm), None)
        
        if not match_event: continue

        # 3. Extract bookmaker odds
        bookie_odds = {}
        for bookie in match_event.get('bookmakers', []):
            for market in bookie.get('markets', []):
                if market['key'] == 'h2h':
                    outcomes = {o['name'].lower(): o['price'] for o in market['outcomes']}
                    if h_norm in outcomes and 'draw' in outcomes and a_norm in outcomes:
                        bookie_odds['h2h'] = (outcomes[h_norm], outcomes['draw'], outcomes[a_norm])
                elif market['key'] == 'totals':
                    outcomes = {o['name'].lower(): o['price'] for o in market['outcomes'] if o.get('point') == 2.5}
                    if 'over' in outcomes and 'under' in outcomes:
                        bookie_odds['totals'] = (outcomes['over'], outcomes['under'])

        # 4. Calculate Edges for available markets
        # Check 1X2
        if 'h2h' in bookie_odds:
            oh, od, oa = bookie_odds['h2h']
            fair_h, fair_d, fair_a = de_vig_3way(oh, od, oa)
            
            for market_name, m_prob, f_prob, odd in [
                ("Home Win", model_probs["Home Win"], fair_h, oh),
                ("Draw", model_probs["Draw"], fair_d, od),
                ("Away Win", model_probs["Away Win"], fair_a, oa)
            ]:
                edge = m_prob - f_prob
                if edge > MIN_EDGE:
                    candidates.append({
                        "match": f"{home} vs {away}", "market": market_name,
                        "model_prob": round(m_prob, 4), "fair_prob": round(f_prob, 4),
                        "edge": round(edge, 4), "odds": odd, 
                        "stake": calculate_kelly_stake(m_prob, odd), "utc_date": fix['utcDate']
                    })

        # Check Totals
        if 'totals' in bookie_odds:
            oo, ou = bookie_odds['totals']
            fair_over = de_vig_2way(oo, ou)
            fair_under = 1 - fair_over
            
            for market_name, m_prob, f_prob, odd in [
                ("Over 2.5 Goals", model_probs["Over 2.5 Goals"], fair_over, oo),
                ("Under 2.5 Goals", model_probs["Under 2.5 Goals"], fair_under, ou)
            ]:
                edge = m_prob - f_prob
                if edge > MIN_EDGE:
                    candidates.append({
                        "match": f"{home} vs {away}", "market": market_name,
                        "model_prob": round(m_prob, 4), "fair_prob": round(f_prob, 4),
                        "edge": round(edge, 4), "odds": odd, 
                        "stake": calculate_kelly_stake(m_prob, odd), "utc_date": fix['utcDate']
                    })

    conn.close()
    
    if not candidates:
        print("No value bets found across all markets today.")
        return

    # Sort by highest Edge and build ticket (no duplicate teams)
    candidates.sort(key=lambda x: x["edge"], reverse=True)
    ticket_legs = []
    used_teams = set()
    
    for cand in candidates:
        h, a = cand["match"].split(" vs ")
        if h in used_teams or a in used_teams: continue
        ticket_legs.append(cand)
        used_teams.add(h); used_teams.add(a)
        if len(ticket_legs) == 3: break

    joint_prob = np.prod([leg['model_prob'] for leg in ticket_legs])
    joint_odds = np.prod([leg['odds'] for leg in ticket_legs])
    total_stake = sum([leg['stake'] for leg in ticket_legs])

    ticket = {
        "ticket_name": "MULTI-MARKET VALUE TICKET",
        "ticket_id": f"BP{int(time.time())}-VALUE1",
        "legs": ticket_legs,
        "joint_probability": round(joint_prob, 4),
        "joint_odds": round(joint_odds, 2),
        "total_stake": round(total_stake, 2)
    }
    
    with open("generated_ticket.json", "w") as f:
        json.dump(ticket, f, indent=4)

    # FORMAT TELEGRAM
    telegram_msg = f"🏆 *{ticket['ticket_name']}* 🏆\n"
    telegram_msg += f"🎟️ ID: `{ticket['ticket_id']}`\n"
    telegram_msg += f"📊 Joint Prob: *{ticket['joint_probability']*100:.1f}%*\n"
    telegram_msg += f"💰 Joint Odds: *{ticket['joint_odds']:.2f}*\n"
    telegram_msg += f"💵 Total Stake: *${ticket['total_stake']:.2f}*\n"
    telegram_msg += "➖➖➖➖➖➖➖➖➖➖\n\n"

    for i, leg in enumerate(ticket['legs'], 1):
        match_date = datetime.fromisoformat(leg['utc_date'].replace('Z', '+00:00')).strftime('%a, %d %b %H:%M UTC')
        telegram_msg += f"{i}️⃣ *{leg['match']}*\n"
        telegram_msg += f"📅 _{match_date}_\n"
        telegram_msg += f"🎯 Market: *{leg['market']}*\n"
        telegram_msg += f"➡️ Odds: *{leg['odds']:.2f}* | Edge: *+{leg['edge']*100:.1f}%*\n"
        telegram_msg += f"💵 Stake: *${leg['stake']:.2f}*\n\n"

    telegram_msg += "✅ _Generated by your AI Bot_"
    send_telegram_message(telegram_msg)
    print("Multi-market value ticket generated and sent to Telegram.")

# ==========================================
# 8. MAIN LOOP
# ==========================================
if __name__ == "__main__":
    init_db()
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM matches")
    count = cursor.fetchone()[0]
    conn.close()
    
    if count == 0:
        fetch_historical_data()
    
    generate_ticket()
    
    print("Bot cycle complete. Sleeping for 24 hours...")
    time.sleep(86400)
