import datetime
import json
import os
import re
import requests
import pronotepy
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build

# --- CONFIGURATION ---
PRONOTE_URL = "https://0920877d.index-education.net/pronote/parent.html"
PRONOTE_USER = os.environ.get("PRONOTE_USER", "YOUR_ENT_USERNAME")
PRONOTE_PASS = os.environ.get("PRONOTE_PASS", "YOUR_ENT_PASSWORD")
CALENDAR_ID = os.environ.get("CALENDAR_ID", "YOUR_CALENDAR_ID@group.calendar.google.com")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "pronote-alerts-change-me-991")

GOOGLE_TOKEN_FILE = "google_token.json"
STATE_FILE = "schedule_state.json"
DAYS_AHEAD = 14


def enc_hauts_de_seine_login(username: str, password: str) -> requests.cookies.RequestsCookieJar:
    """Custom ENT handler for Mon Collège Hauts-de-Seine (Keycloak CAS)."""
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    })

    # 1. Hit Pronote to be redirected to enc.hauts-de-seine.fr CAS login
    resp = session.get(PRONOTE_URL, timeout=15)

    # 2. Extract the Keycloak form action URL from the login HTML
    match = re.search(r'<form[^>]+id="kc-form-login"[^>]+action="([^"]+)"', resp.text)
    if not match:
        match = re.search(r'<form[^>]+action="([^"]+)"', resp.text)
    if not match:
        raise RuntimeError(f"Could not find login form on {resp.url}")

    login_action = match.group(1).replace("&amp;", "&")

    # 3. Submit ENT username and password
    login_resp = session.post(
        login_action,
        data={"username": username, "password": password, "credentialId": ""},
        timeout=15,
    )

    if "index-education.net" not in login_resp.url:
        raise RuntimeError(
            f"ENT login failed (stayed on {login_resp.url}). "
            "Verify PRONOTE_USER and PRONOTE_PASS are your Mon Collège Hauts-de-Seine credentials."
        )

    return session.cookies


def send_phone_alert(title: str, message: str):
    """Sends an instant push notification to your phone via ntfy.sh."""
    requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={
            "Title": title.encode("utf-8"),
            "Priority": "high",
            "Tags": "school,calendar",
        },
        timeout=10,
    )


def get_calendar_service():
    """Authenticates with Google Calendar and refreshes expired tokens automatically."""
    creds = Credentials.from_authorized_user_file(
        GOOGLE_TOKEN_FILE, ["https://www.googleapis.com/auth/calendar"]
    )
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        with open(GOOGLE_TOKEN_FILE, "w") as token_file:
            token_file.write(creds.to_json())
    return build("calendar", "v3", credentials=creds)


def sync():
    # 1. Connect to Pronote via custom Mon Collège Hauts-de-Seine handler
    client = pronotepy.ParentClient(
        PRONOTE_URL,
        username=PRONOTE_USER,
        password=PRONOTE_PASS,
        ent=enc_hauts_de_seine_login,
    )
    if not client.logged_in:
        raise RuntimeError("Failed to log into Pronote after ENT redirect.")

    child = client.children[0]
    client.set_child(child)
    print(f"Logged in successfully. Syncing timetable for: {child.name}", flush=True)

    today = datetime.date.today()
    end_date = today + datetime.timedelta(days=DAYS_AHEAD)
    lessons = client.lessons(today, end_date)

    # 2. Load previous schedule snapshot
    old_state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r") as f:
            old_state = json.load(f)

    new_state = {}
    changes = []
    cal_service = get_calendar_service()

    # 3. Process lessons & update Google Calendar
    for lesson in lessons:
        lesson_id = str(lesson.id)
        subject = lesson.subject.name if lesson.subject else "Unknown Subject"
        room = lesson.classroom or "No room"
        status = lesson.status or ("Canceled" if lesson.canceled else "Normal")
        start_iso = lesson.start.isoformat()
        end_iso = lesson.end.isoformat()

        prefix = "[CANCELED] " if lesson.canceled else ""
        summary = f"{prefix}{subject} ({room})"
        fingerprint = f"{summary}|{start_iso}|{end_iso}|{status}"

        new_state
