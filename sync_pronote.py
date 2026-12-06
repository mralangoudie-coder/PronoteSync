def get_calendar_service():
    """Authenticates with Google Calendar from GOOGLE_TOKEN_JSON secret or local file."""
    token_json = os.environ.get("GOOGLE_TOKEN_JSON", "").strip()
    if token_json:
        creds = Credentials.from_authorized_user_info(
            json.loads(token_json), ["https://www.googleapis.com/auth/calendar"]
        )
    elif os.path.exists(GOOGLE_TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(
            GOOGLE_TOKEN_FILE, ["https://www.googleapis.com/auth/calendar"]
        )
    else:
        raise FileNotFoundError("Neither GOOGLE_TOKEN_JSON secret nor google_token.json was found.")

    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return build("calendar", "v3", credentials=creds)
