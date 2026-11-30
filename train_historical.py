import sqlite3
import csv
import requests
import io
import os

DB_NAME = "football_data.db"

# Football-Data.co.uk division codes: E0 (PL), SP1 (La Liga), I1 (Serie A), D1 (Bundesliga), F1 (Ligue 1), N1 (Eredivisie)
LEAGUE_CODES = ["E0", "SP1", "I1", "D1", "F1", "N1"]
SEASONS = ["2223", "2324", "2425"] # 2022/23, 2023/24, 2024/25

def init_db():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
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
                    # Skip incomplete rows
                    if not row.get('HomeTeam') or not row.get('FTHG'):
                        continue
                    
                    # Create a pseudo-unique ID from date and teams
                    fixture_id = f"{row['Date']}_{row['HomeTeam']}_{row['AwayTeam']}"
                    
                    cursor.execute('''
                        INSERT OR IGNORE INTO matches (fixture_id, date, home_team, away_team, home_goals, away_goals)
                        VALUES (?, ?, ?, ?, ?, ?)
                    ''', (
                        fixture_id, row['Date'], row['HomeTeam'], row['AwayTeam'],
                        int(row['FTHG']), int(row['FTAG'])
                    ))
                    if cursor.rowcount > 0:
                        added += 1
                conn.commit()
                print(f"  -> Added {added} matches.")
            except Exception as e:
                print(f"  -> Error: {e}")

    conn.close()
    print("Historical data import complete.")

if __name__ == "__main__":
    download_and_import()
