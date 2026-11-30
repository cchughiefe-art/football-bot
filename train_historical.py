import sqlite3
import csv
import requests
import io

DB_NAME = "football_data.db"

LEAGUE_CODES = ["E0", "SP1", "I1", "D1", "F1", "N1"]
SEASONS = ["2223", "2324", "2425"]

def init_db():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    # CRITICAL FIX: Drop the old table to correct the schema mismatch
    cursor.execute('DROP TABLE IF EXISTS matches')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS matches (
            fixture_id TEXT PRIMARY KEY,
            date TEXT,
            home_team TEXT,
            away_team TEXT,
            home_goals INTEGER,
            away_goals INTEGER
        )
    ''')
    conn.commit()
    conn.close()

def download_and_import():
    init_db()
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    total_added = 0

    for season in SEASONS:
        for league in LEAGUE_CODES:
            url = f"https://www.football-data.co.uk/mmz4281/{season}/{league}.csv"
            print(f"Downloading {league} {season}...")
            try:
                res = requests.get(url, timeout=30)
                if res.status_code != 200:
                    continue
                
                csv_data = csv.DictReader(io.StringIO(res.text))
                added = 0
                for row in csv_data:
                    home_team = row.get('HomeTeam', '').strip()
                    away_team = row.get('AwayTeam', '').strip()
                    fthg = row.get('FTHG', '').strip()
                    ftag = row.get('FTAG', '').strip()
                    date_val = row.get('Date', '').strip()
                    
                    if not home_team or not away_team or not fthg or not ftag or not date_val:
                        continue
                    
                    try:
                        home_goals = int(fthg)
                        away_goals = int(ftag)
                    except ValueError:
                        continue
                    
                    fixture_id = f"{date_val}_{home_team}_{away_team}"
                    
                    cursor.execute('''
                        INSERT OR IGNORE INTO matches (fixture_id, date, home_team, away_team, home_goals, away_goals)
                        VALUES (?, ?, ?, ?, ?, ?)
                    ''', (fixture_id, date_val, home_team, away_team, home_goals, away_goals))
                    if cursor.rowcount > 0:
                        added += 1
                        total_added += 1
                conn.commit()
                print(f"  -> Added {added} matches.")
            except Exception as e:
                print(f"  -> Error: {e}")

    conn.close()
    print(f"Historical data import complete. Total: {total_added} matches.")

if __name__ == "__main__":
    download_and_import()
