import os, time, requests, json

SESSION = requests.Session()
REGION = os.environ.get("SPORTYBET_REGION", "ng")
COOKIE = os.environ.get("SPORTYBET_COOKIE", "")

def get_events():
    url = f"https://www.sportybet.com/api/{REGION}/factsCenter/pcUpcomingEvents"
    params = {"sportId": "sr:sport:1", "pageSize": 20, "pageNum": 1, "timeline": 24}
    headers = {"Cookie": COOKIE, "X-Requested-With": "XMLHttpRequest"}
    try:
        r = SESSION.get(url, headers=headers, params=params, timeout=10)
        r.raise_for_status() # This will throw an error if the request fails
        data = r.json()
        print(f"DEBUG: Fetched {len(data.get('data', {}).get('events', []))} events.")
        return data.get("data", {}).get("events", [])
    except Exception as e:
        print(f"DEBUG ERROR in get_events: {e}")
        return []

def run():
    print("Bot started. Don't fuck it up.")
    while True:
        print("DEBUG: Starting cycle...")
        events = get_events()
        if events:
            print(f"DEBUG: Found {len(events)} events, processing...")
            # Your logic here
        else:
            print("DEBUG: No events found or API error occurred.")
        
        print("DEBUG: Cycle complete. Sleeping for 3600 seconds.")
        time.sleep(3600)

if __name__ == "__main__":
    run()
