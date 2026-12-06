def extract_lesson_parts(lesson):
    """
    Returns (title, status_label, color_id) for any Pronote lesson or special event:
    - Yellow ('5'): Special sessions (Session de conseil, Sortie, Examen, Brevet, Devoir)
    - Red ('11'): Canceled / Prof. absent / Classe absente
    - Orange ('6'): Room/schedule modification / Remplacement / Déplacé
    - Blue ('9'): Normal class
    """
    subj = (lesson.subject.name if lesson.subject else "").strip()
    group = (getattr(lesson, "group_name", None) or "").strip()
    memo = (getattr(lesson, "memo", None) or "").strip()
    raw_status = (lesson.status or "").strip()

    title = subj or group or memo or raw_status or "Événement Pronote"

    status_label = ""
    if raw_status and raw_status.lower() != "normal":
        status_label = raw_status
    elif lesson.canceled:
        status_label = "Annulé"

    if status_label and status_label.lower() == title.lower():
        status_label = ""

    combined = f"{status_label} {title}".lower()

    # Check active special sessions FIRST (Pronote sets canceled=True on Session de conseil)
    if any(
        kw in combined
        for kw in ("conseil", "sortie", "examen", "brevet", "devoir", "réunion", "reunion")
    ):
        color_id = "5"   # Yellow (Banana)
    elif lesson.canceled or any(
        kw in combined for kw in ("absent", "annul", "supprim", "dispens", "ferié", "férié")
    ):
        color_id = "11"  # Red (Tomato)
    elif any(
        kw in combined for kw in ("changement", "modifi", "remplac", "déplac", "deplac", "report")
    ):
        color_id = "6"   # Orange (Tangerine)
    elif status_label:
        color_id = "5"   # Yellow (Banana) for any other non-normal Pronote badge
    else:
        color_id = "9"   # Blue (Blueberry)

    return title, status_label, color_id
