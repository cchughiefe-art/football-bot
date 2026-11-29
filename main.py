import os
import time
import sqlite3
import requests
import numpy as np
import pandas as pd
from scipy.stats import poisson
import json

# ==========================================
# 1. CONFIGURATION (FOOTBALL-DATA.ORG)
# ==========================================
API_TOKEN = os.environ.get("FOOTBALL_API_KEY", "YOUR_TOKEN_HERE")
API_HOST = "api.football-data.org"
DB_NAME = "football_data.db"

# Premier League ID in football-data.org is "PL"
COMPETITION_ID = "PL"
SEASON = 2023

HEADERS = {
    'X-Auth-Token': API_TOKEN
}

# ==========================================
# 2. DATABASE SETUP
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
        # Check if the match is finished and has a score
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
# 3. DATA FETCHING
# ==========================================
def fetch_historical_data():
    print(f"Fetching historical data for {COMPETITION_ID}, Season {SEASON}...")
    url = f"https://{API_HOST}/v4/competitions/{COMPETITION_ID}/matches"
    params = {"season": SEASON}
    
    try:
        # Note: The email mentioned rate limits. Football-data.org free tier allows 10 requests/minute.
        # We only make 1 request here, so we are safe.
        response = requests.get(url, headers=HEADERS, params=params, timeout=15)
        response.raise_for_status()
        data = response.json()
        
        matches = data.get("matches", [])
        save_matches_to_db(matches)
        
    except Exception as e:
        print(f"Failed to fetch data: {e}")

# ==========================================
# 4. FEATURE ENGINEERING & MODELING
# ==========================================
def calculate_team_strength(team_name, conn):
    """Calculates average goals scored and conceded by a team."""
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
    """Uses Poisson distribution to predict Over 1.5 goals."""
    home_scored, home_conceded = calculate_team_strength(home_team, conn)
    away_scored, away_conceded = calculate_team_strength(away_team, conn)
    
    # Simple expected goals calculation (xG)
    home_xg = (home_scored + away_conceded) / 2 * 1.15 
    away_xg = (away_scored + home_conceded) / 2 * 0.95
    
    max_goals = 5
    prob_under_1_5 = 0
    for h in range(max_goals + 1):
        for a in range(max_goals + 1):
            if (h + a) <= 1.5:
                prob = poisson.pmf(h, home_xg) * poisson.pmf(a, away_xg)
                prob_under_1_5 += prob
                
    prob_over_1_5 = 1 - prob_under_1_5
    return prob_over_1_5

# ==========================================
# 5. TICKET GENERATION
# ==========================================
def generate_ticket():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    
    # Get unique teams
    cursor.execute("SELECT DISTINCT home_team FROM matches LIMIT 10")
    teams = [row[0] for row in cursor.fetchall()]
    
    if len(teams) < 2:
        print("Not enough data to generate a ticket.")
        conn.close()
        return

    candidates = []
    
    # Create mock fixtures from the teams we downloaded
    for i in range(0, len(teams)-1, 2):
        home = teams[i]
        away = teams[i+1]
        
        prob = predict_match(home, away, conn)
        
        if prob >= 0.75: # Lowered threshold slightly for demo purposes
            candidates.append({
                "match": f"{home} vs {away}",
                "market": "Over 1.5 Goals",
                "model_prob": round(prob, 4)
            })
            
    conn.close()
    
    # Sort by highest probability and pick top 3 legs
    candidates.sort(key=lambda x: x["model_prob"], reverse=True)
    ticket_legs = candidates[:3]
    
    if not ticket_legs:
        print("No high-probability value bets found today.")
        return

    # Calculate Joint Probability
    joint_prob = 1.0
    for leg in ticket_legs:
        joint_prob *= leg["model_prob"]

    ticket = {
        "ticket_name": "BEST TICKET",
        "ticket_id": f"BP{int(time.time())}-BEST1",
        "legs": ticket_legs,
        "joint_probability": round(joint_prob, 4)
    }
    
    print("\n" + "="*40)
    print("🏆 GENERATED TICKET")
    print("="*40)
    print(json.dumps(ticket, indent=2))
    print("="*40)

    with open("generated_ticket.json", "w") as f:
        json.dump(ticket, f, indent=4)

# ==========================================
# 6. MAIN LOOP
# ==========================================
if __name__ == "__main__":
    init_db()
    
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM matches")
    count = cursor.fetchone()[0]
    conn.close()
    
    if count == 0:
        print("Database empty. Fetching initial data...")
        fetch_historical_data()
    
    print("Generating predictions...")
    generate_ticket()
    
    print("Bot cycle complete. Sleeping for 24 hours...")
    time.sleep(86400)
