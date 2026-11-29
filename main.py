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
    "FL1": "Ligue 1 (France)"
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
    # Default baseline of 1.3 goals for teams not in our local database
    return (1.3, 1.3) if row[2] == 0 else (row[0] / row[2], row[1] / row[2])

# ==========================================
# 3. THE DEEP RESEARCH ENGINE (ALL 14 MARKETS)
# ==========================================
def research_match(home, away):
    """Analyzes every possible market for a match and returns the best pick."""
    h_scored, h_conceded = get_team_strength(home)
    a_scored, a_conceded = get_team_strength(away)
    
    h_xg = (h_scored + a_conceded) / 2 * 1.15
    a_xg = (a_scored + h_conceded) / 2 * 0.95
    
    # Calculate probabilities for all 14 major markets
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

    # Find the "Sweet Spot": Highest probability where estimated odds are > 1.40
    best_market = None
    best_prob = 0
    best_odds = 0

    for market_name, prob in m.items():
        estimated_odds = round((1 / prob) * 0.95, 2) if prob > 0 else 99.0
        
        # We want odds between 1.40 and 2.20 (Probability roughly 45% - 70%)
        if 1.40 <= estimated_odds <= 2.20:
            if prob > best_prob:
                best_prob = prob
                best_market = market_name
                best_odds = estimated_odds

    # If no market fits the sweet spot, fallback to the single most probable outcome
    # (as long as it's not a completely useless 1.05 odds)
    if not best_market:
        best_market = max(m, key=m.get)
        best_prob = m[best_market]
        best_odds = round((1 / best_prob) * 0.95, 2)

    return best_market, best_prob, best_odds

def generate_tipster_ticket():
    print("Starting Deep Research across all matches...")
    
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
            
            # The bot researches this specific match
            market, prob, odds = research_match(home, away)
            
            all_researched_picks.append({
                "league": comp_name,
                "match": f"{home} vs {away}",
                "market": market,
                "prob": prob,
                "odds": odds,
                "date": fix['utcDate']
            })

    if not all_researched_picks:
        print("No matches found.")
        return

    # Sort all researched picks by highest probability (safest first)
    all_researched_picks.sort(key=lambda x: x["prob"], reverse=True)
    
    # Take the top 5 picks across Europe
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
    print("Deep Research Mega Parlay sent!")

# ==========================================
# 4. MAIN LOOP
# ==========================================
if __name__ == "__main__":
    while True:
        generate_tipster_ticket()
        print("Sleeping for 12 hours...")
        time.sleep(43200)
