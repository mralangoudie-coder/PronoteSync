import datetime
import json
import os
import re
import time
from zoneinfo import ZoneInfo
import requests
import pronotepy
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

print("--- Starting Pronote Sync ---", flush=True)

# --- CONFIGURATION ---
PRONOTE_URL = "https://0920877d.index-education.net/pronote/parent.html"
PRONOTE_USER = os.environ.get("PRONOTE_USER", "")
PRONOTE_PASS = os.environ.get("PRONOTE_PASS", "")
CALENDAR_ID = os.environ.get("CALENDAR_ID", "")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")

GOOGLE_TOKEN_FILE = "google_token.json"
STATE_FILE = "schedule_state.json"
PARIS_TZ = ZoneInfo("Europe/Paris")
DAYS_AHEAD = 21


def enc_hauts_de_seine_login(
    username: str, password: str, pronote_url: str = PRONOTE_URL
) -> requests.cookies.RequestsCookieJar:
    """Custom ENT handler for Mon Collège Hauts-de-Seine (Keycloak CAS)."""
    print("Connecting to Pronote / ENT...", flush=True)
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    })

    resp = session.get(pronote_url, timeout=15)
    match = re.search(r'<form[^>]+id="kc-form-login"[^>]+action="([^"]+)"', resp.text)
    if not match:
        match = re.search(r'<form[^>]+action="([^"]+)"', resp.text)
    if not match:
        raise RuntimeError(f"Could not find login form on {resp.url}")

    login_action = match.group(1).replace("&amp;", "&")
    login_resp = session.post(
        login_action,
        data={"username": username, "password": password, "credentialId": ""},
        timeout=15,
    )

    if "index-education.net" not in login_resp.url:
        raise RuntimeError(
            f"ENT login failed (stayed on {login_resp.url}). "
            "Check PRONOTE_USER and PRONOTE_PASS secrets."
        )

    return session.cookies


def send_phone_alert(title: str, message: str):
    """Sends an instant push notification to your phone via ntfy.sh."""
    if not NTFY_TOPIC:
        return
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
    if not os.path.exists(GOOGLE_TOKEN_FILE):
        raise FileNotFoundError("google_token.json is missing from the repository root.")
    creds = Credentials.from_authorized_user_file(
        GOOGLE_TOKEN_FILE, ["https://www.googleapis.com/auth/calendar"]
    )
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        with open(GOOGLE_TOKEN_FILE, "w") as token_file:
            token_file.write(creds.to_json())
    return build("calendar", "v3", credentials=creds)


def make_gcal_id(lesson_id: str) -> str:
    clean = "".join(c for c in lesson_id.lower() if c in "0123456789abcdefghijklmnopqrstuv")
    return f"prn{clean}"[:1024]


def call_with_retry(fn):
    """Executes a Google Calendar API request with exponential backoff on rate limits."""
    for attempt in range(6):
        try:
            return fn()
        except HttpError as err:
            if err.resp.status in (403, 429) and "rateLimitExceeded" in str(err):
                wait = 2 ** attempt
                print(f"Rate limited by Google Calendar, waiting {wait}s...", flush=True)
                time.sleep(wait)
            else:
                raise


def upsert_event(cal_service, calendar_id: str, event_body: dict, exists_in_gcal: bool):
    """Updates an existing event or inserts a missing one."""
    if exists_in_gcal:
        call_with_retry(
            lambda: cal_service.events().update(
                calendarId=calendar_id, eventId=event_body["id"], body=event_body
            ).execute()
        )
    else:
        try:
            call_with_retry(
                lambda: cal_service.events().insert(
                    calendarId=calendar_id, body=event_body
                ).execute()
            )
        except HttpError as err:
            if err.resp.status == 409:
                call_with_retry(
                    lambda: cal_service.events().update(
                        calendarId=calendar_id, eventId=event_body["id"], body=event_body
                    ).execute()
                )
            else:
                raise


def deduplicate_lessons(lessons):
    """
    Removes only exact duplicates (same start, end, subject, room, and canceled state),
    and hides a [CANCELED] entry only if an identical subject has an active replacement
    in the exact same time slot.
    """
    by_slot = {}
    for lesson in lessons:
        slot_key = (lesson.start.isoformat(), lesson.end.isoformat())
        by_slot.setdefault(slot_key, []).append(lesson)

    cleaned = []
    for _, slot_lessons in sorted(by_slot.items()):
        active_subjects = {
            (l.subject.name if l.subject else "") for l in slot_lessons if not l.canceled
        }
        seen = set()
        for l in slot_lessons:
            subj = l.subject.name if l.subject else "Unknown Subject"
            if l.canceled and subj in active_subjects:
                continue
            sig = (subj, l.classroom or "", l.start.isoformat(), l.end.isoformat(), l.canceled)
            if sig in seen:
                continue
            seen.add(sig)
            cleaned.append(l)

    return cleaned


def fetch_existing_gcal_events(cal_service, calendar_id: str, time_min: str, time_max: str) -> dict:
    """Fetches all existing prn* events in the target window from Google Calendar."""
    events_by_id = {}
    page_token = None
    while True:
        resp = call_with_retry(
            lambda: cal_service.events().list(
                calendarId=calendar_id,
                timeMin=time_min,
                timeMax=time_max,
                singleEvents=True,
                maxResults=250,
                pageToken=page_token,
            ).execute()
        )
        for ev in resp.get("items", []):
            ev_id = ev.get("id", "")
            if ev_id.startswith("prn"):
                events_by_id[ev_id] = ev
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return events_by_id


def sync():
    if not PRONOTE_USER or not PRONOTE_PASS:
        raise RuntimeError("PRONOTE_USER or PRONOTE_PASS secret is empty.")
    if not CALENDAR_ID:
        raise RuntimeError("CALENDAR_ID secret is empty.")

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
    print(f"Syncing timetable for: {child.name}", flush=True)

    today = datetime.datetime.now(PARIS_TZ).date()
    tomorrow = today + datetime.timedelta(days=1)
    week_start = today - datetime.timedelta(days=today.weekday())
    end_date = today + datetime.timedelta(days=DAYS_AHEAD)

    raw_lessons = client.lessons(week_start, end_date)
    lessons = deduplicate_lessons(raw_lessons)
    print(
        f"Fetched {len(raw_lessons)} raw lessons -> {len(lessons)} lessons "
        f"from {week_start} to {end_date}.",
        flush=True,
    )

    by_day = {}
    for l in lessons:
        d = l.start.date()
        by_day[d] = by_day.get(d, 0) + 1
    for d in sorted(by_day):
        tag = " <-- TODAY" if d == today else (" <-- TOMORROW" if d == tomorrow else "")
        print(f"  {d.strftime('%a %d %b')}: {by_day[d]} lessons{tag}", flush=True)

    old_state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r") as f:
            old_state = json.load(f)

    cal_service = get_calendar_service()
    time_min = datetime.datetime.combine(week_start, datetime.time.min, tzinfo=PARIS_TZ).isoformat()
    time_max = datetime.datetime.combine(
        end_date + datetime.timedelta(days=1), datetime.time.min, tzinfo=PARIS_TZ
    ).isoformat()

    # Check what is ACTUALLY on Google Calendar right now so missing events self-heal
    gcal_events = fetch_existing_gcal_events(cal_service, CALENDAR_ID, time_min, time_max)
    print(f"Found {len(gcal_events)} existing Pronote events on Google Calendar.", flush=True)

    new_state = {}
    valid_gcal_ids = set()
    changes = []
    writes = 0

    for lesson in lessons:
        lesson_id = str(lesson.id)
        gcal_id = make_gcal_id(lesson_id)
        valid_gcal_ids.add(gcal_id)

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

        when = lesson.start.strftime("%a %d %b %H:%M")
        is_new_in_state = lesson_id not in old_state
        is_changed_in_state = (not is_new_in_state) and (
            old_state[lesson_id]["fingerprint"] != fingerprint
        )

        if is_new_in_state and old_state:
            changes.append(f"Added: {summary} ({when})")
        elif is_changed_in_state:
            changes.append(f"Updated: {summary} ({when}) - {status}")

        # Verify against actual Google Calendar content, not just schedule_state.json
        existing_ev = gcal_events.get(gcal_id)
        expected_color = "11" if lesson.canceled else "9"
        needs_gcal_write = (
            existing_ev is None
            or existing_ev.get("summary") != summary
            or existing_ev.get("location", "") != room
            or existing_ev.get("colorId") != expected_color
            or existing_ev.get("start", {}).get("dateTime") != start_iso
            or existing_ev.get("end", {}).get("dateTime") != end_iso
        )

        if needs_gcal_write:
            event_body = {
                "id": gcal_id,
                "summary": summary,
                "location": room,
                "description": f"Teacher: {lesson.teacher_name or 'N/A'}\nStatus: {status}",
                "start": {"dateTime": start_iso, "timeZone": "Europe/Paris"},
                "end": {"dateTime": end_iso, "timeZone": "Europe/Paris"},
                "colorId": expected_color,
            }
            upsert_event(cal_service, CALENDAR_ID, event_body, exists_in_gcal=(existing_ev is not None))
            writes += 1
            time.sleep(0.25)

    # Delete orphaned prn* events on Google Calendar that are no longer in Pronote
    deleted_orphans = 0
    for ev_id in gcal_events:
        if ev_id not in valid_gcal_ids:
            try:
                call_with_retry(
                    lambda eid=ev_id: cal_service.events().delete(
                        calendarId=CALENDAR_ID, eventId=eid
                    ).execute()
                )
                deleted_orphans += 1
                time.sleep(0.25)
            except Exception:
                pass

    for old_id, old_info in old_state.items():
        if old_id not in new_state and old_info["start"][:10] >= week_start.isoformat():
            changes.append(f"Removed: {old_info['summary']} ({old_info['start'][:16]})")

    with open(STATE_FILE, "w") as f:
        json.dump(new_state, f, indent=2)

    print(
        f"Calendar writes (inserted/restored): {writes} | Orphans removed: {deleted_orphans}",
        flush=True,
    )
    if changes:
        body = "\n".join(changes[:6])
        if len(changes) > 6:
            body += f"\n...and {len(changes) - 6} more changes."
        send_phone_alert(f"Pronote Update - {child.name}", body)
        print("Sent alert:\n", body, flush=True)
    else:
        print(f"Sync complete ({len(lessons)} lessons verified). No changes detected.", flush=True)


if __name__ == "__main__":
    sync()
