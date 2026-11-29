import os
import time
import math
from datetime import datetime, timedelta, timezone
import requests

# ==========================================
# 1. CONFIGURATION
# ==========================================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "YOUR_TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID")
API_TOKEN = os.environ.get("FOOTBALL_API_KEY", "YOUR_TOKEN_HERE")

API_HOST = "api.football-data.org"
DB_NAME = "football_data.db"
COMPETITION_ID = "PL"
HEADERS = {'X-Auth-Token': API_TOKEN}

# ==========================================
# 2. HELPER FUNCTIONS (LIGHTWEIGHT)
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
    except Exception: pass

def get_team_strength(team_name):
    # We will use a quick hardcoded baseline if the DB fails, but ideally
    # this pulls from your SQLite DB.
    import sqlite3
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT SUM(CASE WHEN home_team = ? THEN home_goals ELSE away_goals END),
               SUM(CASE WHEN home_team = ? THEN away_goals ELSE home_goals END),
               COUNT(*) FROM matches WHERE home_team = ? OR away_team = ?
    ''', (team_name, team_name, team_name, team_name))
    row = cursor.fetchone()
    conn.close()
    return (1.5, 1.0) if row[2] == 0 else (row[0] / row[2], row[1] / row[2])

# ==========================================
# 3. THE TIPSTER ENGINE (HIGH PROBABILITY)
# ==========================================
def generate_tipster_ticket():
    print("Scanning for today's most likely winners...")
    
    # Get matches for the next 2 days
    now = datetime.now(timezone.utc)
    url = f"https://{API_HOST}/v4/competitions/{COMPETITION_ID}/matches"
    params = {"status": "SCHEDULED", "dateFrom": now.strftime('%Y-%m-%d'), 
              "dateTo": (now + timedelta(days=2)).strftime('%Y-%m-%d')}
    
    try:
        res = requests.get(url, headers=HEADERS, params=params, timeout=15)
        fixtures = res.json().get("matches", [])
    except Exception:
        return

    safe_bets = []

    for fix in fixtures:
        home = fix['homeTeam']['name']
        away = fix['awayTeam']['name']
        
        h_scored, h_conceded = get_team_strength(home)
        a_scored, a_conceded = get_team_strength(away)
        
        h_xg = (h_scored + a_conceded) / 2 * 1.15
        a_xg = (a_scored + h_conceded) / 2 * 0.95
        
        # Calculate specific high-probability markets
        prob_home_or_draw = 0
        prob_away_or_draw = 0
        prob_over_1_5 = 0
        
        for h in range(6):
            for a in range(6):
                p = poisson_pmf(h, h_xg) * poisson_pmf(a, a_xg)
                if h >= a: prob_home_or_draw += p
                if a >= h: prob_away_or_draw += p
                if (h + a) > 1.5: prob_over_1_5 += p

        # 1. Check for 'Home or Draw' (1X) > 80% probability
        if prob_home_or_draw >= 0.80:
            safe_bets.append({
                "match": f"{home} vs {away}",
                "market": f"{home} or Draw (1X)",
                "prob": round(prob_home_or_draw * 100, 1),
                "date": fix['utcDate']
            })
            
        # 2. Check for 'Away or Draw' (X2) > 80% probability
        elif prob_away_or_draw >= 0.80:
            safe_bets.append({
                "match": f"{home} vs {away}",
                "market": f"{away} or Draw (X2)",
                "prob": round(prob_away_or_draw * 100, 1),
                "date": fix['utcDate']
            })
            
        # 3. Check for Over 1.5 Goals > 85% probability (Very safe)
        elif prob_over_1_5 >= 0.85:
            safe_bets.append({
                "match": f"{home} vs {away}",
                "market": "Over 1.5 Goals",
                "prob": round(prob_over_1_5 * 100, 1),
                "date": fix['utcDate']
            })

    if not safe_bets:
        print("No high-probability games found.")
        return

    # Sort by highest probability and pick the Top 2 or 3
    safe_bets.sort(key=lambda x: x["prob"], reverse=True)
    top_picks = safe_bets[:3]

    # Format the Telegram Message
    msg = "🔥 *TODAY'S BANKER PICKS* 🔥\n"
    msg += "_(High Probability Winners)_\n"
    msg += "➖➖➖➖➖➖➖➖➖➖\n\n"
    
    for i, bet in enumerate(top_picks, 1):
        match_date = datetime.fromisoformat(bet['date'].replace('Z', '+00:00')).strftime('%a, %d %b %H:%M')
        msg += f"{i}️⃣ *{bet['match']}*\n"
        msg += f"📅 _{match_date}_\n"
        msg += f"🎯 *{bet['market']}*\n"
        msg += f"📊 Confidence: *{bet['prob']}%*\n\n"

    msg += "➖➖➖➖➖➖➖➖➖➖\n"
    msg += "👉 _Bet responsibly. Join our VIP for premium odds._"

    send_telegram_message(msg)
    print("Tipster ticket sent!")

# ==========================================
# 4. MAIN LOOP
# ==========================================
if __name__ == "__main__":
    while True:
        generate_tipster_ticket()
        print("Sleeping for 12 hours...")
        time.sleep(43200)
