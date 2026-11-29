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

# Expanded to the Top 5 European Leagues
COMPETITIONS = {
    "PL": "Premier League",
    "PD": "La Liga",
    "SA": "Serie A",
    "BL1": "Bundesliga",
    "FL1": "Ligue 1"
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
    # If we don't have stats for a foreign team, use a realistic baseline of 1.3 goals scored, 1.3 conceded
    return (1.3, 1.3) if row[2] == 0 else (row[0] / row[2], row[1] / row[2])

# ==========================================
# 3. THE TIPSTER ENGINE (MEGA PARLAY)
# ==========================================
def generate_tipster_ticket():
    print("Scanning top 5 European Leagues for today's Mega Parlay...")
    
    # Look at the next 3 days to ensure we find enough games
    now = datetime.now(timezone.utc)
    date_from = now.strftime('%Y-%m-%d')
    date_to = (now + timedelta(days=3)).strftime('%Y-%m-%d')

    all_candidates = []

    for comp_id, comp_name in COMPETITIONS.items():
        print(f"Fetching {comp_name}...")
        url = f"https://{API_HOST}/v4/competitions/{comp_id}/matches"
        params = {"status": "SCHEDULED", "dateFrom": date_from, "dateTo": date_to}
        
        try:
            res = requests.get(url, headers=HEADERS, params=params, timeout=15)
            if res.status_code == 200:
                fixtures = res.json().get("matches", [])
                print(f"Found {len(fixtures)} matches in {comp_name}.")
            else:
                continue
        except Exception:
            continue

        for fix in fixtures:
            home = fix['homeTeam']['name']
            away = fix['awayTeam']['name']
            
            h_scored, h_conceded = get_team_strength(home)
            a_scored, a_conceded = get_team_strength(away)
            
            h_xg = (h_scored + a_conceded) / 2 * 1.15
            a_xg = (a_scored + h_conceded) / 2 * 0.95
            
            prob_home_or_draw = 0
            prob_away_or_draw = 0
            prob_over_1_5 = 0
            
            for h in range(6):
                for a in range(6):
                    p = poisson_pmf(h, h_xg) * poisson_pmf(a, a_xg)
                    if h >= a: prob_home_or_draw += p
                    if a >= h: prob_away_or_draw += p
                    if (h + a) > 1.5: prob_over_1_5 += p

            # We lowered the threshold to 70% to build a 5-6 leg parlay
            best_market = None
            best_prob = 0
            
            if prob_home_or_draw >= 0.70 and prob_home_or_draw > best_prob:
                best_market = f"{home} or Draw (1X)"
                best_prob = prob_home_or_draw
            if prob_away_or_draw >= 0.70 and prob_away_or_draw > best_prob:
                best_market = f"{away} or Draw (X2)"
                best_prob = prob_away_or_draw
            if prob_over_1_5 >= 0.70 and prob_over_1_5 > best_prob:
                best_market = "Over 1.5 Goals"
                best_prob = prob_over_1_5

            if best_market:
                # Calculate estimated odds (Fair odds = 1 / prob, then apply 5% bookie margin)
                fair_odds = 1 / best_prob
                estimated_bookie_odds = round(fair_odds * 0.95, 2)
                
                # Don't include odds below 1.10 (not worth it)
                if estimated_bookie_odds >= 1.10:
                    all_candidates.append({
                        "league": comp_name,
                        "match": f"{home} vs {away}",
                        "market": best_market,
                        "prob": best_prob,
                        "odds": estimated_bookie_odds,
                        "date": fix['utcDate']
                    })

    if not all_candidates:
        print("No qualifying games found for a parlay.")
        return

    # Sort by highest probability (safest first) and pick the Top 6
    all_candidates.sort(key=lambda x: x["prob"], reverse=True)
    top_picks = all_candidates[:6]

    # Calculate Joint Probability and Joint Odds
    joint_prob = math.prod([bet['prob'] for bet in top_picks])
    joint_odds = math.prod([bet['odds'] for bet in top_picks])

    # Format the Telegram Message
    msg = "🔥 *TODAY'S MEGA PARLAY* 🔥\n"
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
    print("Mega Parlay sent!")

# ==========================================
# 4. MAIN LOOP
# ==========================================
if __name__ == "__main__":
    # We need to ensure we have some baseline data. 
    # Since we expanded leagues, if a team isn't in the DB, it defaults to average.
    while True:
        generate_tipster_ticket()
        print("Sleeping for 12 hours...")
        time.sleep(43200)
