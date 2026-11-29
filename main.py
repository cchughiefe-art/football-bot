import os
import time
import math
from datetime import datetime, timedelta, timezone
import requests
import sqlite3

# ==========================================
# 1. CONFIGURATION
# ==========================================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "YOUR_TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID")
API_TOKEN = os.environ.get("FOOTBALL_API_KEY", "YOUR_TOKEN_HERE")

API_HOST = "api.football-data.org"
DB_NAME = "football_data.db"
HEADERS = {'X-Auth-Token': API_TOKEN}

COMPETITIONS = {
    "PL": "Premier League (England)",
    "PD": "La Liga (Spain)",
    "SA": "Serie A (Italy)",
    "BL1": "Bundesliga (Germany)",
    "FL1": "Ligue 1 (France)",
    "DED": "Eredivisie (Netherlands)"
}

# ==========================================
# 2. HELPER FUNCTIONS
# ==========================================
def poisson_pmf(k, lam):
    if lam <= 0: return 1.0 if k == 0 else 0.0
    return (math.exp(-lam) * (lam**k)) / math.factorial(k)

def send_telegram_message(text):
    if TELEGRAM_TOKEN == "YOUR_TELEGRAM_TOKEN": return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "Markdown"}
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as e: 
        print(f"Telegram Error: {e}")

def init_db():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS matches (
            fixture_id INTEGER PRIMARY KEY, date TEXT, home_team TEXT, 
            away_team TEXT, home_goals INTEGER, away_goals INTEGER
        )
    ''')
    conn.commit()
    conn.close()

# ==========================================
# 3. HISTORICAL DATA DOWNLOADER
# ==========================================
def download_all_historical_data():
    """Downloads past match data for all competitions to train the model."""
    print("--- Downloading Historical Data for All Leagues ---")
    total_added = 0
    
    for comp_id, comp_name in COMPETITIONS.items():
        print(f"Fetching 2023 season for {comp_name}...")
        url = f"https://{API_HOST}/v4/competitions/{comp_id}/matches"
        params = {"season": 2023, "status": "FINISHED"}
        
        try:
            res = requests.get(url, headers=HEADERS, params=params, timeout=15)
            if res.status_code == 200:
                matches = res.json().get("matches", [])
                conn = sqlite3.connect(DB_NAME)
                cursor = conn.cursor()
                
                for m in matches:
                    if m.get('status') == 'FINISHED' and m.get('score', {}).get('fullTime', {}).get('home') is not None:
                        cursor.execute('''
                            INSERT OR IGNORE INTO matches (fixture_id, date, home_team, away_team, home_goals, away_goals)
                            VALUES (?, ?, ?, ?, ?, ?)
                        ''', (m['id'], m['utcDate'], m['homeTeam']['name'], m['awayTeam']['name'], 
                              m['score']['fullTime']['home'], m['score']['fullTime']['away']))
                        if cursor.rowcount > 0:
                            total_added += 1
                conn.commit()
                conn.close()
                print(f"  -> Successfully saved {len(matches)} matches for {comp_name}.")
            else:
                print(f"  -> Failed to fetch {comp_name}. Status: {res.status_code}")
        except Exception as e:
            print(f"  -> Error fetching {comp_name}: {e}")
            
        time.sleep(2) # Respect API rate limits (10 requests/minute)

    print(f"--- Download Complete. Total new matches added: {total_added} ---\n")

# ==========================================
# 4. FEATURE ENGINEERING & MATCH RESEARCH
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
    conn.close()
    return (1.3, 1.3) if row[2] == 0 else (row[0] / row[2], row[1] / row[2])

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
            
            total_goals = h + a
            if total_goals > 1.5: m["Over 1.5"] += p
            else: m["Under 1.5"] += p
            
            if total_goals > 2.5: m["Over 2.5"] += p
            else: m["Under 2.5"] += p
            
            if total_goals > 3.5: m["Over 3.5"] += p
            else: m["Under 3.5"] += p
            
            if h > 0 and a > 0: m["GG (Yes)"] += p
            else: m["NG (No)"] += p

    best_market = None
    best_prob = 0
    best_odds = 0

    for market_name, prob in m.items():
        estimated_odds = round((1 / prob) * 0.95, 2) if prob > 0 else 99.0
        
        # Sweet Spot: Odds between 1.40 and 2.20
        if 1.40 <= estimated_odds <= 2.20:
            if prob > best_prob:
                best_prob = prob
                best_market = market_name
                best_odds = estimated_odds

    if not best_market:
        best_market = max(m, key=m.get)
        best_prob = m[best_market]
        best_odds = round((1 / best_prob) * 0.95, 2)

    return best_market, best_prob, best_odds

# ==========================================
# 5. TICKET GENERATOR
# ==========================================
def generate_tipster_ticket():
    print("Starting Deep Research across all upcoming matches...")
    
    now = datetime.now(timezone.utc)
    date_from = now.strftime('%Y-%m-%d')
    date_to = (now + timedelta(days=3)).strftime('%Y-%m-%d')

    all_researched_picks = []

    for comp_id, comp_name in COMPETITIONS.items():
        url = f"https://{API_HOST}/v4/competitions/{comp_id}/matches"
        params = {"status": "SCHEDULED", "dateFrom": date_from, "dateTo": date_to}
        
        try:
            res = requests.get(url, headers=HEADERS, params=params, timeout=15)
            if res.status_code == 200:
                fixtures = res.json().get("matches", [])
            else:
                continue
        except Exception:
            continue

        for fix in fixtures:
            home = fix['homeTeam']['name']
            away = fix['awayTeam']['name']
            
            market, prob, odds = research_match(home, away)
            
            all_researched_picks.append({
                "league": comp_name,
                "match": f"{home} vs {away}",
                "market": market,
                "prob": prob,
                "odds": odds,
                "date": fix['utcDate']
            })
        time.sleep(1) # Rate limit protection

    if not all_researched_picks:
        print("No matches found for the next 3 days.")
        return

    # Sort by highest probability and pick top 5
    all_researched_picks.sort(key=lambda x: x["prob"], reverse=True)
    top_picks = all_researched_picks[:5]

    joint_prob = math.prod([bet['prob'] for bet in top_picks])
    joint_odds = math.prod([bet['odds'] for bet in top_picks])

    msg = "🔥 *TODAY'S EUROPEAN MEGA PARLAY* 🔥\n"
    msg += f"💰 *Estimated Odds: ~{joint_odds:.2f}*\n"
    msg += f"📊 Joint Probability: *{joint_prob*100:.1f}%*\n"
    msg += "➖➖➖➖➖➖➖➖➖➖\n\n"
    
    for i, bet in enumerate(top_picks, 1):
        match_date = datetime.fromisoformat(bet['date'].replace('Z', '+00:00')).strftime('%a, %d %b %H:%M')
        msg += f"{i}️⃣ *{bet['match']}*\n"
        msg += f"🏆 _{bet['league']}_ | 📅 {match_date}\n"
        msg += f"🎯 *{bet['market']}* @ ~{bet['odds']:.2f}\n"
        msg += f"📊 Confidence: *{bet['prob']*100:.1f}%*\n\n"

    msg += "➖➖➖➖➖➖➖➖➖➖\n"
    msg += "👉 _Bet responsibly. Join our VIP for premium single bets._"

    send_telegram_message(msg)
    print("Global Mega Parlay sent!")

# ==========================================
# 6. MAIN LOOP
# ==========================================
if __name__ == "__main__":
    print("Booting up the Master Bot...")
    init_db()
    
    # Check if we have enough data. If not, download it.
    conn = sqlite3.connect(DB_NAME)
    count = conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0]
    conn.close()
    
    if count < 1000:  # If we have fewer than 1000 matches, we need more data
        download_all_historical_data()
    else:
        print(f"Database already has {count} matches. Skipping historical download.")

    # Generate the first ticket
    generate_tipster_ticket()
    
    print("Cycle complete. Sleeping for 12 hours...")
    time.sleep(43200)
