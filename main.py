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
KELLY_FRACTION = 0.25  # Use 25% of the full Kelly stake for safety

API_HOST = "api.football-data.org"
DB_NAME = "football_data.db"
COMPETITION_ID = "PL"
SEASON = 2023

HEADERS = {'X-Auth-Token': API_TOKEN}

# ==========================================
# 2. TELEGRAM NOTIFIER
# ==========================================
def send_telegram_message(text):
    if TELEGRAM_TOKEN == "YOUR_TELEGRAM_TOKEN" or TELEGRAM_CHAT_ID == "YOUR_CHAT_ID":
        print("Telegram credentials missing. Skipping notification.")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "Markdown"}
    try:
        response = requests.post(url, json=payload, timeout=10)
        response.raise_for_status()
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
    print("Database initialized.")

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
            if cursor.rowcount > 0:
                added += 1
    conn.commit()
    conn.close()
    print(f"Saved {added} new matches to database.")

# ==========================================
# 4. DATA FETCHING
# ==========================================
def fetch_historical_data():
    print(f"Fetching historical data for {COMPETITION_ID}, Season {SEASON}...")
    url = f"https://{API_HOST}/v4/competitions/{COMPETITION_ID}/matches"
    params = {"season": SEASON, "status": "FINISHED"}
    try:
        response = requests.get(url, headers=HEADERS, params=params, timeout=15)
        response.raise_for_status()
        save_matches_to_db(response.json().get("matches", []))
    except Exception as e:
        print(f"Failed to fetch historical data: {e}")

def fetch_upcoming_fixtures(days_ahead=14):
    print(f"Fetching upcoming fixtures for the next {days_ahead} days...")
    now = datetime.now(timezone.utc)
    date_from = now.strftime('%Y-%m-%d')
    date_to = (now + timedelta(days=days_ahead)).strftime('%Y-%m-%d')
    url = f"https://{API_HOST}/v4/competitions/{COMPETITION_ID}/matches"
    params = {"status": "SCHEDULED", "dateFrom": date_from, "dateTo": date_to}
    try:
        response = requests.get(url, headers=HEADERS, params=params, timeout=15)
        response.raise_for_status()
        fixtures = response.json().get("matches", [])
        print(f"Found {len(fixtures)} upcoming matches.")
        return fixtures
    except Exception as e:
        print(f"Failed to fetch upcoming fixtures: {e}")
        return []

def fetch_odds():
    """Fetches live Over/Under odds from The Odds API."""
    print("Fetching live odds from The Odds API...")
    url = "https://api.the-odds-api.com/v4/sports/soccer_epl/odds"
    params = {
        "api_key": ODDS_API_KEY,
        "regions": "uk",
        "markets": "totals",
        "oddsFormat": "decimal"
    }
    try:
        response = requests.get(url, params=params, timeout=15)
        response.raise_for_status()
        return response.json()
    except Exception as e:
        print(f"Failed to fetch odds: {e}")
        return []

# ==========================================
# 5. FEATURE ENGINEERING & MODELING
# ==========================================
def calculate_team_strength(team_name, conn):
    cursor = conn.cursor()
    cursor.execute('''
        SELECT 
            SUM(CASE WHEN home_team = ? THEN home_goals ELSE away_goals END) as goals_for,
            SUM(CASE WHEN home_team = ? THEN away_goals ELSE home_goals END) as goals_against,
            COUNT(*) as matches_played
        FROM matches WHERE home_team = ? OR away_team = ?
    ''', (team_name, team_name, team_name, team_name))
    row = cursor.fetchone()
    if row[2] == 0: return 1.0, 1.0
    return row[0] / row[2], row[1] / row[2]

def predict_match(home_team, away_team, conn):
    home_scored, home_conceded = calculate_team_strength(home_team, conn)
    away_scored, away_conceded = calculate_team_strength(away_team, conn)
    home_xg = (home_scored + away_conceded) / 2 * 1.15
    away_xg = (away_scored + home_conceded) / 2 * 0.95
    
    max_goals = 5
    prob_under_1_5 = 0
    for h in range(max_goals + 1):
        for a in range(max_goals + 1):
            if (h + a) <= 1.5:
                prob_under_1_5 += poisson.pmf(h, home_xg) * poisson.pmf(a, away_xg)
    return 1 - prob_under_1_5

# ==========================================
# 6. DE-VIG & KELLY CRITERION FUNCTIONS
# ==========================================
def de_vig(over_odds, under_odds):
    """
    Removes the bookmaker's margin to find fair probability.
    Uses the proportional de-vigging method.
    """
    over_implied = 1 / over_odds
    under_implied = 1 / under_odds
    total_implied = over_implied + under_implied
    return over_implied / total_implied

def calculate_kelly_stake(model_prob, odds):
    """
    Calculates the optimal stake using the Fractional Kelly Criterion.
    """
    b = odds - 1
    p = model_prob
    q = 1 - p
    kelly_f = (b * p - q) / b
    
    if kelly_f <= 0:
        return 0.0  # No edge, no bet
    
    stake = kelly_f * BANKROLL * KELLY_FRACTION
    return round(max(0, stake), 2)

# ==========================================
# 7. TICKET GENERATION (VALUE BETTING ENGINE)
# ==========================================
def generate_ticket():
    upcoming_fixtures = fetch_upcoming_fixtures(days_ahead=14)
    if not upcoming_fixtures:
        print("No upcoming fixtures found.")
        return

    live_odds_data = fetch_odds()
    if not live_odds_data:
        print("No live odds available. Cannot calculate value.")
        return

    # Build a lookup dictionary for odds based on team names
    odds_lookup = {}
    for event in live_odds_data:
        home = event.get('home_team')
        away = event.get('away_team')
        if not home or not away: continue
        
        for bookmaker in event.get('bookmakers', []):
            for market in bookmaker.get('markets', []):
                if market['key'] == 'totals':
                    for outcome in market.get('outcomes', []):
                        if outcome.get('point') == 1.5 and outcome.get('name') == 'Over':
                            key = (home.lower(), away.lower())
                            if key not in odds_lookup:
                                odds_lookup[key] = outcome['price']
                            else:
                                # Keep the best available odds
                                odds_lookup[key] = max(odds_lookup[key], outcome['price'])

    conn = sqlite3.connect(DB_NAME)
    candidates = []
    
    for fix in upcoming_fixtures:
        home = fix['homeTeam']['name']
        away = fix['awayTeam']['name']
        
        # Predict probability using our model
        model_prob = predict_match(home, away, conn)
        
        # Find matching odds
        match_key = (home.lower(), away.lower())
        over_odds = odds_lookup.get(match_key)
        
        if not over_odds:
            continue
            
        # Calculate fair probability (de-vigged)
        # We need both Over and Under to de-vig, but The Odds API might only have Over.
        # For simplicity, we assume a standard margin if Under is missing, or we fetch both.
        # Here, we'll use a placeholder Under odds if not found for the de-vig calculation.
        # A more robust implementation would fetch both.
        under_odds = 1.90  # Placeholder average for Under 1.5
        fair_prob = de_vig(over_odds, under_odds)
        
        # Calculate Edge
        edge = model_prob - fair_prob
        
        # Calculate Kelly Stake
        stake = calculate_kelly_stake(model_prob, over_odds)
        
        # Filter for VALUE bets only (Edge > 2% and Stake > 0)
        if edge > 0.02 and stake > 0:
            candidates.append({
                "home": home,
                "away": away,
                "match": f"{home} vs {away}",
                "market": "Over 1.5 Goals",
                "model_prob": round(model_prob, 4),
                "fair_prob": round(fair_prob, 4),
                "edge": round(edge, 4),
                "odds": over_odds,
                "stake": stake,
                "utc_date": fix['utcDate']
            })

    conn.close()
    
    # Sort by highest edge
    candidates.sort(key=lambda x: x["edge"], reverse=True)
    
    # Build ticket (preventing duplicate teams)
    ticket_legs = []
    used_teams = set()
    for cand in candidates:
        if cand['home'] in used_teams or cand['away'] in used_teams:
            continue
        ticket_legs.append(cand)
        used_teams.add(cand['home'])
        used_teams.add(cand['away'])
        if len(ticket_legs) == 3:
            break

    if not ticket_legs:
        print("No value bets found today. The bookmakers have priced the market efficiently.")
        return

    # Calculate Joint Probability and Joint Odds
    joint_prob = 1.0
    joint_odds = 1.0
    total_stake = 0.0
    for leg in ticket_legs:
        joint_prob *= leg["model_prob"]
        joint_odds *= leg["odds"]
        total_stake += leg["stake"]

    ticket = {
        "ticket_name": "VALUE BET TICKET",
        "ticket_id": f"BP{int(time.time())}-VALUE1",
        "legs": ticket_legs,
        "joint_probability": round(joint_prob, 4),
        "joint_odds": round(joint_odds, 2),
        "total_stake": round(total_stake, 2)
    }
    
    with open("generated_ticket.json", "w") as f:
        json.dump(ticket, f, indent=4)

    # --- FORMAT TELEGRAM MESSAGE ---
    telegram_msg = f"🏆 *{ticket['ticket_name']}* 🏆\n"
    telegram_msg += f"🎟️ ID: `{ticket['ticket_id']}`\n"
    telegram_msg += f"📊 Joint Probability: *{ticket['joint_probability']*100:.1f}%*\n"
    telegram_msg += f"💰 Joint Odds: *{ticket['joint_odds']:.2f}*\n"
    telegram_msg += f"💵 Total Stake: *${ticket['total_stake']:.2f}*\n"
    telegram_msg += "➖➖➖➖➖➖➖➖➖➖\n\n"

    for i, leg in enumerate(ticket['legs'], 1):
        match_date = datetime.fromisoformat(leg['utc_date'].replace('Z', '+00:00')).strftime('%a, %d %b %H:%M UTC')
        telegram_msg += f"{i}️⃣ *{leg['match']}*\n"
        telegram_msg += f"📅 _{match_date}_\n"
        telegram_msg += f"➡️ {leg['market']} @ *{leg['odds']:.2f}*\n"
        telegram_msg += f"📈 Edge: *+{leg['edge']*100:.1f}%*\n"
        telegram_msg += f"💵 Stake: *${leg['stake']:.2f}*\n\n"

    telegram_msg += "✅ _Generated by your AI Bot_"
    send_telegram_message(telegram_msg)
    print("Value bet ticket generated and sent to Telegram.")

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
        print("Database empty. Fetching historical data...")
        fetch_historical_data()
    
    generate_ticket()
    
    print("Bot cycle complete. Sleeping for 24 hours...")
    time.sleep(86400)
