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

API_HOST = "api.football-data.org"
DB_NAME = "football_data.db"
COMPETITION_ID = "PL"
SEASON = 2023  # Season used for historical training data

HEADERS = {'X-Auth-Token': API_TOKEN}

# ==========================================
# 2. TELEGRAM NOTIFIER
# ==========================================
def send_telegram_message(text):
    if TELEGRAM_TOKEN == "YOUR_TELEGRAM_TOKEN" or TELEGRAM_CHAT_ID == "YOUR_CHAT_ID":
        print("Telegram credentials missing. Skipping notification.")
        return
        
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "Markdown"
    }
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
            ''', (
                m['id'], m['utcDate'], 
                m['homeTeam']['name'], m['awayTeam']['name'], 
                m['score']['fullTime']['home'], m['score']['fullTime']['away']
            ))
            if cursor.rowcount > 0:
                added += 1
    conn.commit()
    conn.close()
    print(f"Saved {added} new matches to database.")

# ==========================================
# 4. DATA FETCHING
# ==========================================
def fetch_historical_data():
    """Fetches past season data to train the model."""
    print(f"Fetching historical data for {COMPETITION_ID}, Season {SEASON}...")
    url = f"https://{API_HOST}/v4/competitions/{COMPETITION_ID}/matches"
    params = {"season": SEASON, "status": "FINISHED"}
    
    try:
        response = requests.get(url, headers=HEADERS, params=params, timeout=15)
        response.raise_for_status()
        data = response.json()
        save_matches_to_db(data.get("matches", []))
    except Exception as e:
        print(f"Failed to fetch historical data: {e}")

def fetch_upcoming_fixtures(days_ahead=7):
    """Fetches scheduled matches for the next N days."""
    print(f"Fetching upcoming fixtures for the next {days_ahead} days...")
    
    # Calculate date range in UTC format (YYYY-MM-DD)
    now = datetime.now(timezone.utc)
    date_from = now.strftime('%Y-%m-%d')
    date_to = (now + timedelta(days=days_ahead)).strftime('%Y-%m-%d')
    
    url = f"https://{API_HOST}/v4/competitions/{COMPETITION_ID}/matches"
    params = {
        "status": "SCHEDULED",
        "dateFrom": date_from,
        "dateTo": date_to
    }
    
    try:
        response = requests.get(url, headers=HEADERS, params=params, timeout=15)
        response.raise_for_status()
        data = response.json()
        fixtures = data.get("matches", [])
        print(f"Found {len(fixtures)} upcoming matches.")
        return fixtures
    except Exception as e:
        print(f"Failed to fetch upcoming fixtures: {e}")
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
        FROM matches 
        WHERE home_team = ? OR away_team = ?
    ''', (team_name, team_name, team_name, team_name))
    
    row = cursor.fetchone()
    if row[2] == 0: 
        return 1.0, 1.0 
    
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
                prob = poisson.pmf(h, home_xg) * poisson.pmf(a, away_xg)
                prob_under_1_5 += prob
                
    return 1 - prob_under_1_5

# ==========================================
# 6. TICKET GENERATION & TELEGRAM SENDING
# ==========================================
def generate_ticket():
    # 1. Get real upcoming fixtures
    fixtures = fetch_upcoming_fixtures(days_ahead=7)
    
    if not fixtures:
        print("No upcoming fixtures found. Skipping ticket generation.")
        return

    # 2. Connect to DB for model predictions
    conn = sqlite3.connect(DB_NAME)
    candidates = []
    
    for fix in fixtures:
        home = fix['homeTeam']['name']
        away = fix['awayTeam']['name']
        
        # Predict Over 1.5 Goals probability
        prob = predict_match(home, away, conn)
        
        # Filter for high-probability legs
        if prob >= 0.75:
            candidates.append({
                "match": f"{home} vs {away}",
                "market": "Over 1.5 Goals",
                "model_prob": round(prob, 4),
                "utc_date": fix['utcDate']  # Keep date for reference
            })
            
    conn.close()
    
    # 3. Sort by highest probability and build ticket
    candidates.sort(key=lambda x: x["model_prob"], reverse=True)
    ticket_legs = candidates[:3]
    
    if not ticket_legs:
        print("No high-probability value bets found in upcoming fixtures.")
        return

    # 4. Calculate Joint Probability
    joint_prob = 1.0
    for leg in ticket_legs:
        joint_prob *= leg["model_prob"]

    ticket = {
        "ticket_name": "BEST TICKET",
        "ticket_id": f"BP{int(time.time())}-BEST1",
        "legs": ticket_legs,
        "joint_probability": round(joint_prob, 4)
    }
    
    # Save locally
    with open("generated_ticket.json", "w") as f:
        json.dump(ticket, f, indent=4)

    # 5. Format and send Telegram message
    telegram_msg = f"🏆 *{ticket['ticket_name']}* 🏆\n"
    telegram_msg += f"🎟️ ID: `{ticket['ticket_id']}`\n"
    telegram_msg += f"📊 Joint Probability: *{ticket['joint_probability']*100:.1f}%*\n"
    telegram_msg += "➖➖➖➖➖➖➖➖➖➖\n\n"

    for i, leg in enumerate(ticket['legs'], 1):
        # Format date nicely
        match_date = datetime.fromisoformat(leg['utc_date'].replace('Z', '+00:00')).strftime('%a, %d %b %H:%M UTC')
        telegram_msg += f"{i}️⃣ *{leg['match']}*\n"
        telegram_msg += f"📅 _{match_date}_\n"
        telegram_msg += f"➡️ {leg['market']} — `{leg['model_prob']*100:.1f}%`\n\n"

    telegram_msg += "✅ _Generated by your AI Bot_"

    send_telegram_message(telegram_msg)
    print("Ticket generated from upcoming fixtures and sent to Telegram.")

# ==========================================
# 7. MAIN LOOP
# ==========================================
if __name__ == "__main__":
    init_db()
    
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM matches")
    count = cursor.fetchone()[0]
    conn.close()
    
    # Backfill historical data if DB is empty
    if count == 0:
        print("Database empty. Fetching initial historical data...")
        fetch_historical_data()
    
    generate_ticket()
    
    print("Bot cycle complete. Sleeping for 24 hours...")
    time.sleep(86400)
