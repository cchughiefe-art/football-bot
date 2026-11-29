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

# Top 6 European Leagues for maximum variety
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

# ==========================================
# 3. THE TIPSTER ENGINE (LEAGUE DIVERSIFIER)
# ==========================================
def generate_tipster_ticket():
    print("Scanning 6 European Leagues for a diverse Mega Parlay...")
    
    now = datetime.now(timezone.utc)
    date_from = now.strftime('%Y-%m-%d')
    date_to = (now + timedelta(days=3)).strftime('%Y-%m-%d')

    # Dictionary to hold the BEST pick from each league
    best_by_league = {}

    for comp_id, comp_name in COMPETITIONS.items():
        print(f"Scanning {comp_name}...")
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

        league_candidates = []

        for fix in fixtures:
            home = fix['homeTeam']['name']
            away = fix['awayTeam']['name']
            
            h_scored, h_conceded = get_team_strength(home)
            a_scored, a_conceded = get_team_strength(away)
            
            h_xg = (h_scored + a_conceded) / 2 * 1.15
            a_xg = (a_scored + h_conceded) / 2 * 0.95
            
            # Calculate probabilities for multiple markets
            markets = {
                "1X": 0, "X2": 0, "Over 1.5": 0, "Over 2.5": 0, "GG": 0
            }
            
            for h in range(6):
                for a in range(6):
                    p = poisson_pmf(h, h_xg) * poisson_pmf(a, a_xg)
                    if h >= a: markets["1X"] += p
                    if a >= h: markets["X2"] += p
                    if (h + a) > 1.5: markets["Over 1.5"] += p
                    if (h + a) > 2.5: markets["Over 2.5"] += p
                    if h > 0 and a > 0: markets["GG"] += p

            # Find the best market for this specific match (Threshold: 60%)
            best_market_name = None
            best_prob = 0
            
            for m_name, m_prob in markets.items():
                # We want a good balance of safety and odds. 
                # We'll look for probabilities between 60% and 85%
                if 0.60 <= m_prob <= 0.85 and m_prob > best_prob:
                    best_prob = m_prob
                    best_market_name = m_name

            if best_market_name:
                # Format the market name for the message
                if best_market_name == "1X":
                    display_market = f"{home} or Draw (1X)"
                elif best_market_name == "X2":
                    display_market = f"{away} or Draw (X2)"
                elif best_market_name == "GG":
                    display_market = "Both Teams to Score (GG)"
                else:
                    display_market = f"{best_market_name} Goals"

                # Calculate estimated odds (Fair odds = 1 / prob, add 5% margin)
                estimated_odds = round((1 / best_prob) * 0.95, 2)
                
                league_candidates.append({
                    "league": comp_name,
                    "match": f"{home} vs {away}",
                    "market": display_market,
                    "prob": best_prob,
                    "odds": estimated_odds,
                    "date": fix['utcDate']
                })

        # Sort the league's candidates by probability and take the top 1
        if league_candidates:
            league_candidates.sort(key=lambda x: x["prob"], reverse=True)
            best_by_league[comp_name] = league_candidates[0]

    # Convert dictionary to a list of the best picks
    top_picks = list(best_by_league.values())

    if len(top_picks) < 3:
        print("Not enough leagues had qualifying games today.")
        return

    # Calculate Joint Probability and Joint Odds
    joint_prob = math.prod([bet['prob'] for bet in top_picks])
    joint_odds = math.prod([bet['odds'] for bet in top_picks])

    # Format the Telegram Message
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
    print("Diverse Mega Parlay sent!")

# ==========================================
# 4. MAIN LOOP
# ==========================================
if __name__ == "__main__":
    while True:
        generate_tipster_ticket()
        print("Sleeping for 12 hours...")
        time.sleep(43200)
