import datetime
import json
import os
import requests
import pronotepy
import pronotepy.ent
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


def get_ent_handler():
    """Finds the Hauts-de-Seine ENT handler in the installed pronotepy version."""
    for name in ("enc_hauts_de_seine", "ent_hauts_de_seine", "oze_ent"):
        handler = getattr(pronotepy.ent, name, None)
        if handler:
            print(f"Using ENT handler: pronotepy.ent.{name}", flush=True)
            return handler
    available = [attr for attr in dir(pronotepy.ent) if not attr.startswith("_")]
    raise RuntimeError(f"Hauts-de-Seine ENT handler not found. Available: {available}")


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
    ent_func = get_ent_handler()

    # 1. Connect to Pronote via Mon Collège Hauts-de-Seine ENT
    client = pronotepy.ParentClient(
        PRONOTE_URL,
        username=PRONOTE_USER,
        password=PRONOTE_PASS,
        ent=ent_func,
    )
    if not client.logged_in:
        raise RuntimeError("Failed to log into Mon Collège Hauts-de-Seine. Check ENT username/password.")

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

        new_state[lesson_id] = {
            "fingerprint": fingerprint,
            "summary": summary,
            "start": start_iso,
        }

        # Check for changes (skip alerts on very first run)
        when = lesson.start.strftime("%a %d %b %H:%M")
        if lesson_id not in old_state:
            if old_state:
                changes.append(f"Added: {summary} ({when})")
        elif old_state[lesson_id]["fingerprint"] != fingerprint:
            changes.append(f"Updated: {summary} ({when}) - {status}")

        # Sanitize Pronote ID to meet Google Calendar event ID rules (lowercase alphanumeric a-v, 0-9)
        clean_id = "prn" + "".join(c for c in lesson_id.lower() if c in "0123456789abcdefghijklmnopqrstuv")
        event_body = {
            "id": clean_id[:1024],
            "summary": summary,
            "location": room,
            "description": f"Teacher: {lesson.teacher_name or 'N/A'}\nStatus: {status}",
            "start": {"dateTime": start_iso, "timeZone": "Europe/Paris"},
            "end": {"dateTime": end_iso, "timeZone": "Europe/Paris"},
            "colorId": "11" if lesson.canceled else "9",  # Red = canceled, Blue = normal
        }

        try:
            cal_service.events().update(
                calendarId=CALENDAR_ID, eventId=event_body["id"], body=event_body
            ).execute()
        except Exception:
            cal_service.events().insert(calendarId=CALENDAR_ID, body=event_body).execute()

    # 4. Save state & alert phone if anything changed
    with open(STATE_FILE, "w") as f:
        json.dump(new_state, f, indent=2)

    if changes:
        body = "\n".join(changes[:6])
        if len(changes) > 6:
            body += f"\n...and {len(changes) - 6} more changes."
        send_phone_alert(f"Pronote Update - {child.name}", body)
        print("Sent alert:\n", body, flush=True)
    else:
        print(f"Sync complete ({len(lessons)} lessons synced). No changes detected.", flush=True)


if __name__ == "__main__":
    sync()
