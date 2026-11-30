import os
import time
import math
from datetime import datetime, timedelta, timezone
import requests
import sqlite3

# ==========================================
# CONFIGURATION
# ==========================================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "YOUR_TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID")
BSD_API_KEY = os.environ.get("BSD_API_KEY", "YOUR_BSD_KEY")

DB_NAME = "football_data.db"

# Bzzoiro Headers
BSD_HEADERS = {
    "Authorization": f"Token {BSD_API_KEY}"
}

# TheSportsDB Fallback Headers (No key needed for '123')
TSDB_BASE = "https://www.thesportsdb.com/api/v1/json/123"

# ==========================================
# HELPER FUNCTIONS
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

    best_market, best_prob, best_odds = None, 0, 0
    for market_name, prob in m.items():
        estimated_odds = round((1 / prob) * 0.95, 2) if prob > 0 else 99.0
        if 1.40 <= estimated_odds <= 2.20:
            if prob > best_prob:
                best_prob, best_market, best_odds = prob, market_name, estimated_odds

    if not best_market:
        best_market = max(m, key=m.get)
        best_prob = m[best_market]
        best_odds = round((1 / best_prob) * 0.95, 2)

    return best_market, best_prob, best_odds

# ==========================================
# DATA FETCHING (BSD + TheSportsDB Fallback)
# ==========================================
def fetch_bsd_fixtures(date_from, date_to):
    print("Fetching fixtures via BSD...")
    url = "https://sports.bzzoiro.com/api/v2/events/"
    params = {"date_from": date_from, "date_to": date_to}
    try:
        res = requests.get(url, headers=BSD_HEADERS, params=params, timeout=15)
        if res.status_code == 200:
            return res.json().get("results", [])
        elif res.status_code == 401:
            print("BSD Auth Error: Check your API key.")
    except Exception as e:
        print(f"BSD Error: {e}")
    return []

def fetch_tsdb_fixtures(date_str):
    print(f"Fetching fixtures via TheSportsDB for {date_str}...")
    url = f"{TSDB_BASE}/eventsday.php?d={date_str}&s=Soccer"
    try:
        res = requests.get(url, timeout=15)
        if res.status_code == 200:
            events = res.json().get("events", [])
            return events if events else []
    except Exception as e:
        print(f"TheSportsDB Error: {e}")
    return []

# ==========================================
# TICKET GENERATOR
# ==========================================
def generate_tipster_ticket():
    print("Starting Deep Research...")
    now = datetime.now(timezone.utc)
    date_from = now.strftime('%Y-%m-%d')
    date_to = (now + timedelta(days=2)).strftime('%Y-%m-%d')

    # 1. Try BSD first
    fixtures = fetch_bsd_fixtures(date_from, date_to)
    
    # 2. Fallback to TheSportsDB if BSD yields nothing
    if not fixtures:
        print("BSD returned no fixtures. Falling back to TheSportsDB...")
        tsdb_events = fetch_tsdb_fixtures(date_from)
        for ev in tsdb_events:
            fixtures.append({
                "home_team": ev.get("strHomeTeam"),
                "away_team": ev.get("strAwayTeam"),
                "event_date": ev.get("dateEvent"),
                "league": ev.get("strLeague"),
                # TheSportsDB free tier does not provide odds, our model will estimate
            })

    if not fixtures:
        print("No fixtures found from any source.")
        return

    all_researched_picks = []

    for fix in fixtures:
        home = fix.get("home_team")
        away = fix.get("away_team")
        
        if not home or not away: continue
        
        market, prob, odds = research_match(home, away)
        
        all_researched_picks.append({
            "league": fix.get("league", "Unknown League"),
            "match": f"{home} vs {away}",
            "market": market,
            "prob": prob,
            "odds": odds,
            "date": fix.get("event_date", date_from)
        })

    if not all_researched_picks:
        return

    all_researched_picks.sort(key=lambda x: x["prob"], reverse=True)
    top_picks = all_researched_picks[:5]

    joint_prob = math.prod([bet['prob'] for bet in top_picks])
    joint_odds = math.prod([bet['odds'] for bet in top_picks])

    msg = "🔥 *GLOBAL FOOTBALL PARLAY* 🔥\n"
    msg += f"💰 *Estimated Odds: ~{joint_odds:.2f}*\n"
    msg += f"📊 Joint Probability: *{joint_prob*100:.1f}%*\n"
    msg += "➖➖➖➖➖➖➖➖➖➖\n\n"
    
    for i, bet in enumerate(top_picks, 1):
        msg += f"{i}️⃣ *{bet['match']}*\n"
        msg += f"🏆 _{bet['league']}_\n"
        msg += f"🎯 *{bet['market']}* @ ~{bet['odds']:.2f}\n"
        msg += f"📊 Confidence: *{bet['prob']*100:.1f}%*\n\n"

    msg += "➖➖➖➖➖➖➖➖➖➖\n"
    msg += "👉 _Bet responsibly. Join our VIP for premium single bets._"

    send_telegram_message(msg)
    print("Ticket sent!")

# ==========================================
# MAIN LOOP
# ==========================================
if __name__ == "__main__":
    print("Booting Global Bot...")
    while True:
        generate_tipster_ticket()
        print("Sleeping for 12 hours...")
        time.sleep(43200)
