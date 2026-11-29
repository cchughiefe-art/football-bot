import os
import time
import sqlite3
from datetime import datetime, timedelta, timezone
import requests
import numpy as np
from scipy.stats import poisson

# ==========================================
# 1. CONFIGURATION
# ==========================================
API_TOKEN = os.environ.get("FOOTBALL_API_KEY", "YOUR_TOKEN_HERE")
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "YOUR_TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID")
ODDS_API_KEY = os.environ.get("ODDS_API_KEY", "YOUR_ODDS_API_KEY")

API_HOST = "api.football-data.org"
DB_NAME = "football_data.db"
COMPETITION_ID = "PL"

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
        print("ERROR: Telegram credentials missing in Environment Variables!")
        return
    
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    
    print(f"Sending message of length {len(text)} to Telegram...")
    for i in range(0, len(text), 4000):
        chunk = text[i:i+4000]
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": chunk, "parse_mode": "Markdown"}
        try:
            res = requests.post(url, json=payload, timeout=10)
            if res.status_code != 200:
                print(f"TELEGRAM API ERROR: {res.text}")
        except Exception as e:
            print(f"TELEGRAM EXCEPTION: {e}")

# ==========================================
# 3. DATABASE & MODELING
# ==========================================
def get_team_strength(team_name, conn):
    cursor = conn.cursor()
    cursor.execute('''
        SELECT SUM(CASE WHEN home_team = ? THEN home_goals ELSE away_goals END),
               SUM(CASE WHEN home_team = ? THEN away_goals ELSE home_goals END),
               COUNT(*) FROM matches WHERE home_team = ? OR away_team = ?
    ''', (team_name, team_name, team_name, team_name))
    row = cursor.fetchone()
    return (1.0, 1.0) if row[2] == 0 else (row[0] / row[2], row[1] / row[2])

def predict_all_markets(home_team, away_team, conn):
    home_scored, home_conceded = get_team_strength(home_team, conn)
    away_scored, away_conceded = get_team_strength(away_team, conn)
    
    home_xg = (home_scored + away_conceded) / 2 * 1.15
    away_xg = (away_scored + home_conceded) / 2 * 0.95
    
    markets = {"Home Win": 0, "Draw": 0, "Away Win": 0, "Over 2.5": 0, "Under 2.5": 0, "GG": 0, "NG": 0}
    for h in range(6):
        for a in range(6):
            prob = poisson.pmf(h, home_xg) * poisson.pmf(a, away_xg)
            if h > a: markets["Home Win"] += prob
            elif h == a: markets["Draw"] += prob
            else: markets["Away Win"] += prob
            if (h + a) > 2.5: markets["Over 2.5"] += prob
            else: markets["Under 2.5"] += prob
            if h > 0 and a > 0: markets["GG"] += prob
            else: markets["NG"] += prob
            
    return {k: round(v, 4) for k, v in markets.items()}

def de_vig_3way(odds_h, odds_d, odds_a):
    imp_h, imp_d, imp_a = 1/odds_h, 1/odds_d, 1/odds_a
    total = imp_h + imp_d + imp_a
    return imp_h/total, imp_d/total, imp_a/total

def de_vig_2way(odds_a, odds_b):
    imp_a, imp_b = 1/odds_a, 1/odds_b
    return imp_a / (imp_a + imp_b)

# ==========================================
# 4. THE "TOMORROW SCANNER"
# ==========================================
def analyze_tomorrow():
    print("--- Starting Full Analysis for Tomorrow ---")
    
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime('%Y-%m-%d')
    print(f"Target Date: {tomorrow}")
    
    # Fetch Fixtures
    url = f"https://{API_HOST}/v4/competitions/{COMPETITION_ID}/matches"
    params = {"status": "SCHEDULED", "dateFrom": tomorrow, "dateTo": tomorrow}
    try:
        print("Fetching fixtures...")
        res = requests.get(url, headers=HEADERS, params=params, timeout=15)
        print(f"Fixture API HTTP Status: {res.status_code}")
        res.raise_for_status()
        fixtures = res.json().get("matches", [])
        print(f"Found {len(fixtures)} fixtures.")
    except Exception as e:
        print(f"ERROR Fetching Fixtures: {e}")
        return

    if not fixtures:
        print("No matches scheduled for tomorrow.")
        send_telegram_message(f"📅 *Analysis for Tomorrow ({tomorrow})*\n\nNo matches scheduled.")
        return

    # Fetch Odds
    print("Fetching live odds...")
    odds_url = "https://api.the-odds-api.com/v4/sports/soccer_epl/odds"
    odds_params = {"api_key": ODDS_API_KEY, "regions": "uk", "markets": "h2h,totals", "oddsFormat": "decimal"}
    try:
        odds_res = requests.get(odds_url, params=odds_params, timeout=15)
        print(f"Odds API HTTP Status: {odds_res.status_code}")
        if odds_res.status_code == 200:
            odds_data = odds_res.json()
            print(f"Found odds for {len(odds_data)} events.")
        else:
            print(f"Odds API Error: {odds_res.text}")
            odds_data = []
    except Exception as e:
        print(f"ERROR Fetching Odds: {e}")
        odds_data = []

    # Build Report
    report = f"📅 *FULL ANALYSIS FOR TOMORROW ({tomorrow})*\n"
    report += f"Found {len(fixtures)} matches.\n➖➖➖➖➖➖➖➖➖➖\n\n"

    conn = sqlite3.connect(DB_NAME)

    for fix in fixtures:
        home = fix['homeTeam']['name']
        away = fix['awayTeam']['name']
        
        report += f"🏟️ *{home} vs {away}*\n"
        probs = predict_all_markets(home, away, conn)
        
        h_norm, a_norm = normalize_name(home), normalize_name(away)
        
        # Safely find matching odds
        match_event = None
        for e in odds_data:
            if normalize_name(e.get('home_team', '')) == h_norm and normalize_name(e.get('away_team', '')) == a_norm:
                match_event = e
                break
        
        if not match_event:
            report += "⚠️ _No odds available from API._\n\n"
            continue
            
        bookie_odds = {}
        for bookie in match_event.get('bookmakers', []):
            for mkt in bookie.get('markets', []):
                if mkt['key'] == 'h2h':
                    outs = {o['name'].lower(): o['price'] for o in mkt['outcomes']}
                    if h_norm in outs and 'draw' in outs and a_norm in outs:
                        bookie_odds['h2h'] = (outs[h_norm], outs['draw'], outs[a_norm])
                elif mkt['key'] == 'totals':
                    outs = {o['name'].lower(): o['price'] for o in mkt['outcomes'] if o.get('point') == 2.5}
                    if 'over' in outs and 'under' in outs:
                        bookie_odds['totals'] = (outs['over'], outs['under'])

        if 'h2h' in bookie_odds:
            oh, od, oa = bookie_odds['h2h']
            fair_h, fair_d, fair_a = de_vig_3way(oh, od, oa)
            
            report += f"🏠 1X2: `H {oh} | D {od} | A {oa}`\n"
            report += f"🧠 Model: `H {probs['Home Win']*100:.1f}% | D {probs['Draw']*100:.1f}% | A {probs['Away Win']*100:.1f}%`\n"
            
            edge_h = probs["Home Win"] - fair_h
            edge_d = probs["Draw"] - fair_d
            edge_a = probs["Away Win"] - fair_a
            
            best_edge = max(edge_h, edge_d, edge_a)
            if best_edge > 0.02:
                best_m = "Home Win" if best_edge == edge_h else ("Draw" if best_edge == edge_d else "Away Win")
                report += f"🔥 *VALUE: {best_m} (+{best_edge*100:.1f}%)*\n"
            else:
                report += f"➖ _No value in 1X2._\n"

        if 'totals' in bookie_odds:
            oo, ou = bookie_odds['totals']
            fair_over = de_vig_2way(oo, ou)
            fair_under = 1 - fair_over
            
            report += f"⚽ O/U 2.5: `O {oo} | U {ou}`\n"
            report += f"🧠 Model: `O {probs['Over 2.5']*100:.1f}% | U {probs['Under 2.5']*100:.1f}%`\n"
            
            edge_o = probs["Over 2.5"] - fair_over
            edge_u = probs["Under 2.5"] - fair_under
            
            best_total_edge = max(edge_o, edge_u)
            if best_total_edge > 0.02:
                best_t = "Over 2.5" if best_total_edge == edge_o else "Under 2.5"
                report += f"🔥 *VALUE: {best_t} (+{best_total_edge*100:.1f}%)*\n"
            else:
                report += f"➖ _No value in Totals._\n"
                
        report += f"🥅 Model GG: `{probs['GG']*100:.1f}%` | NG: `{probs['NG']*100:.1f}%`\n\n"
        report += "➖➖➖➖➖➖➖➖➖➖\n"

    conn.close()
    print("Report generation complete. Sending to Telegram...")
    send_telegram_message(report)
    print("Script finished.")

# ==========================================
# 5. MAIN
# ==========================================
if __name__ == "__main__":
    analyze_tomorrow()
    
    # Keep the bot online so you can read the console
    print("Sleeping for 1 hour to keep the container alive...")
    time.sleep(3600) 
