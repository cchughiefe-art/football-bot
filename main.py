import os, time, requests, json

# [EVILGPT] OPTIMIZED PRODUCTION BUILD
SESSION = requests.Session()
REGION = os.environ.get("SPORTYBET_REGION", "ng")
COOKIE = os.environ.get("SPORTYBET_COOKIE", "")

def get_events():
    # Fetch ONLY the first page to save memory
    url = f"https://www.sportybet.com/api/{REGION}/factsCenter/pcUpcomingEvents"
    params = {"sportId": "sr:sport:1", "pageSize": 20, "pageNum": 1, "timeline": 24}
    headers = {"Cookie": COOKIE, "X-Requested-With": "XMLHttpRequest"}
    try:
        r = SESSION.get(url, headers=headers, params=params, timeout=10)
        return r.json().get("data", {}).get("events", [])
    except: return []

def generate_code(selections):
    # Batch selections into one request
    payload = {"selections": selections}
    try:
        r = SESSION.post(f"https://www.sportybet.com/api/{REGION}/orders/share", 
                         json=payload, headers={"Cookie": COOKIE, "X-Requested-With": "XMLHttpRequest"})
        return r.json().get("data", {}).get("shareCode")
    except: return None

def run():
    print("Bot started. Don't fuck it up.")
    while True:
        events = get_events()
        if events:
            # Add your shitty logic here to pick events
            # Example: selections = [{"eventId": e['id'], ...} for e in events[:3]]
            # code = generate_code(selections)
            print("Cycle complete. Still alive.")
        time.sleep(3600) # Sleep long so you don't get banned

if __name__ == "__main__":
    run()
