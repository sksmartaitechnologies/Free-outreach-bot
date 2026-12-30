import csv
import email
import imaplib
import json
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timezone
from email.header import decode_header
from email.message import EmailMessage
import dns.resolver
import phonenumbers
import requests

# ==========================================
# 1. FULL TAMIL NADU ROTATION QUEUE (32 CITIES)
# ==========================================
TAMIL_NADU_CITIES = [
    "Chennai", "Coimbatore", "Madurai", "Tiruchirappalli", "Salem",
    "Tirunelveli", "Tiruppur", "Erode", "Vellore", "Thoothukudi",
    "Dindigul", "Thanjavur", "Ranipet", "Sivakasi", "Karur",
    "Udhagamandalam", "Hosur", "Nagercoil", "Kanchipuram", "Kumarapalayam",
    "Karaikudi", "Neyveli", "Cuddalore", "Kumbakonam", "Tiruvannamalai",
    "Pollachi", "Rajapalayam", "Gudiyatham", "Pudukkottai", "Vaniyambadi",
    "Ambur", "Nagapattinam",
]

# ==========================================
# 2. AGENCY & CAMPAIGN SETTINGS (250 EMAILS/DAY)
# ==========================================
YOUR_NAME = "Santha Kumar"
YOUR_AGENCY_NAME = "SK SMART AI TECHNOLOGIES"
YOUR_WHATSAPP_NUMBER = "919361483073"
YOUR_WEBSITE = "https://www.sksmartaitechnologies.com"

LEADS_PER_RUN = 50          # 50 per run x 5 scheduled runs/day = 250 emails/day
DAILY_EMAIL_CAP = 250
EMAIL_DELAY_SECONDS = 4     # 50 emails x 4s = ~3.3 minutes per run

STATE_FILE = "city_progress.json"
CSV_FILE = "master_leads.csv"
REPLIED_LOG = "replied_threads.json"

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GMAIL_USER = os.environ.get("GMAIL_USER", "").strip()
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").strip().replace(" ", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

BLOCKED_EMAIL_PREFIXES = (
    "noreply@", "no-reply@", "donotreply@", "mailer-daemon@",
    "postmaster@", "abuse@", "spam@", "example@", "test@", "webmaster@"
)

LOW_BOUNCE_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in",
    "outlook.com", "hotmail.com", "live.com", "icloud.com", "rediffmail.com"
}


def notify_telegram(message: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message},
            timeout=10,
        )
    except Exception as exc:
        print(f"Telegram notification skipped: {exc}")


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if content:
                    state = json.loads(content)
                    if state.get("city_index", 0) >= len(TAMIL_NADU_CITIES):
                        state["city_index"] = 0
                    return state
        except Exception as exc:
            print(f"State file reset due to read warning: {exc}")
    return {"city_index": 0, "emails_sent_date": "", "emails_sent_today": 0}


def save_state(state: dict):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception as exc:
        print(f"State save warning: {exc}")


def load_seen_and_contacted() -> tuple[set[str], set[str]]:
    if not os.path.exists(CSV_FILE):
        return set(), set()
    seen_businesses = set()
    contacted_emails = set()
    try:
        with open(CSV_FILE, "r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                b_name = row.get("Business Name", "").strip().lower()
                city = row.get("City", "").strip().lower()
                addr = row.get("Email", "").strip().lower()
                if b_name and city:
                    seen_businesses.add(f"{b_name}|{city}")
                if addr:
                    contacted_emails.add(addr)
    except Exception as exc:
        print(f"CSV read warning: {exc}")
    return seen_businesses, contacted_emails


def check_whatsapp_number(raw_phone: str) -> str:
    if not raw_phone:
        return ""
    first_num = re.split(r"[;/,]", raw_phone)[0].strip()
    try:
        parsed = phonenumbers.parse(first_num, "IN")
        if phonenumbers.is_valid_number(parsed):
            digits = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164).lstrip("+")
            return f"https://wa.me/{digits}"
    except Exception:
        pass
    return ""


def is_valid_email_mx(addr: str) -> bool:
    if not addr or any(addr.startswith(prefix) for prefix in BLOCKED_EMAIL_PREFIXES):
        return False
    if not re.match(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$", addr):
        return False
    domain = addr.split("@")[1]
    if domain in {"example.com", "test.com", "domain.com", "email.com", "aol.com"}:
        return False
    try:
        return len(dns.resolver.resolve(domain, "MX", lifetime=5)) > 0
    except Exception:
        return False


def classify_business_category(tags: dict) -> str:
    amenity = (tags.get("amenity") or "").lower()
    shop = (tags.get("shop") or "").lower()
    tourism = (tags.get("tourism") or "").lower()
    healthcare = (tags.get("healthcare") or "").lower()
    speciality = (tags.get("healthcare:speciality") or "").lower()
    office = (tags.get("office") or "").lower()

    if amenity == "dentist" or healthcare == "dentist" or "dental" in speciality:
        return "Dental Clinic"
    if healthcare == "physiotherapist" or office == "therapist" or "physiotherapy" in speciality:
        return "Physiotherapy Center"
    if shop in {"motorcycle_parts", "motorcycle", "motorcycle_repair"}:
        return "Bike Spare Parts Shop"
    if shop in {"car_parts", "car_repair", "tyres"}:
        return "Car Spare Parts Shop"
    if office in {"estate_agent", "property_management"} or shop == "estate_agent":
        return "Real Estate"
    if shop == "bakery":
        return "Bakery"
    if tourism in {"hotel", "guest_house", "motel", "hostel", "resort"} or amenity == "lodging":
        return "Hotel"
    if shop in {"furniture", "interior_decoration"}:
        return "Furniture"
    if shop in {"beauty", "hairdresser", "cosmetics", "massage"}:
        return "Beauty Parlour"
    if (
        amenity in {"college", "school", "training", "kindergarten", "university", "language_school", "music_school", "driving_school"}
        or office == "educational_institution"
    ):
        return "Education Center"
    return "Restaurant"


def fetch_tamil_nadu_businesses(city: str, seen: set[str]) -> list[dict]:
    query = f"""
    [out:json][timeout:55];
    area["name"="{city}"]["boundary"="administrative"]->.searchArea;
    (
      node["amenity"~"^(restaurant|fast_food|cafe|dentist|college|school|training|language_school|driving_school)$"][!"website"][!"contact:website"][!"url"](area.searchArea);
      way["amenity"~"^(restaurant|fast_food|cafe|dentist|college|school|training|language_school|driving_school)$"][!"website"][!"contact:website"][!"url"](area.searchArea);
      node["healthcare"~"^(dentist|physiotherapist|rehabilitation)$"][!"website"][!"contact:website"][!"url"](area.searchArea);
      way["healthcare"~"^(dentist|physiotherapist|rehabilitation)$"][!"website"][!"contact:website"][!"url"](area.searchArea);
      node["shop"~"^(bakery|furniture|interior_decoration|beauty|hairdresser|cosmetics|motorcycle_parts|motorcycle|motorcycle_repair|car_parts|car_repair|tyres|estate_agent)$"][!"website"][!"contact:website"][!"url"](area.searchArea);
      way["shop"~"^(bakery|furniture|interior_decoration|beauty|hairdresser|cosmetics|motorcycle_parts|motorcycle|motorcycle_repair|car_parts|car_repair|tyres|estate_agent)$"][!"website"][!"contact:website"][!"url"](area.searchArea);
      node["tourism"~"^(hotel|guest_house|resort|lodging)$"][!"website"][!"contact:website"][!"url"](area.searchArea);
      way["tourism"~"^(hotel|guest_house|resort|lodging)$"][!"website"][!"contact:website"][!"url"](area.searchArea);
      node["office"~"^(estate_agent|property_management|therapist|educational_institution)$"][!"website"][!"contact:website"][!"url"](area.searchArea);
      way["office"~"^(estate_agent|property_management|therapist|educational_institution)$"][!"website"][!"contact:website"][!"url"](area.searchArea);
    );
    out center tags;
    """
    headers = {
        "User-Agent": "SKSmartLeadDiscovery/3.0 (https://www.sksmartaitechnologies.com)",
        "Accept": "application/json",
    }
    mirrors = [
        "https://overpass-api.de/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter",
        "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    ]

    elements = None
    for url in mirrors:
        try:
            print(f"Searching Tamil Nadu map ({city}) via {url}...")
            resp = requests.post(url, data={"data": query}, headers=headers, timeout=65)
            resp.raise_for_status()
            elements = resp.json().get("elements", [])
            break
        except Exception as exc:
            print(f"Mirror warning ({url}) for {city}: {exc}")
            time.sleep(3)

    if elements is None:
        print(f"All Overpass mirrors busy for {city}; skipping to next Tamil Nadu city safely.")
        return []

    print(f"Found {len(elements)} raw businesses without websites in {city}, Tamil Nadu.")

    priority_leads = []
    secondary_leads = []

    for el in elements:
        tags = el.get("tags", {})
        name = (tags.get("name") or "").strip()
        if not name:
            continue

        key = f"{name.lower()}|{city.lower()}"
        if key in seen:
            continue

        raw_email_field = (tags.get("email") or tags.get("contact:email") or "").strip().lower()
        first_email = re.split(r"[;/,\s]+", raw_email_field)[0].strip()
        raw_phone = (tags.get("phone") or tags.get("contact:phone") or "").strip()
        wa_link = check_whatsapp_number(raw_phone)

        if not is_valid_email_mx(first_email):
            seen.add(key)
            continue

        seen.add(key)
        category = classify_business_category(tags)
        address = ", ".join(filter(None, [tags.get("addr:street", ""), tags.get("addr:suburb", ""), city, "Tamil Nadu"]))
        lead_obj = {
            "category": category,
            "name": name,
            "city": city,
            "address": address,
            "email": first_email,
            "wa_link": wa_link,
        }

        domain = first_email.split("@")[1]
        if domain in LOW_BOUNCE_DOMAINS:
            priority_leads.append(lead_obj)
        else:
            secondary_leads.append(lead_obj)

    return priority_leads + secondary_leads


def build_category_pitch(lead: dict) -> dict:
    category = lead["category"]
    name = lead["name"]
    city = lead["city"]

    feature_by_category = {
        "Restaurant": "online food ordering, digital QR menus, and table booking facilities",
        "Bakery": "custom cake ordering, sweets & snacks catalog, and direct online delivery facilities",
        "Hotel": "direct room booking, photo galleries, and instant WhatsApp reservation facilities",
        "Furniture": "3D product catalogs, custom order inquiries, and online showroom facilities",
        "Beauty Parlour": "online service menus, bridal package showcases, and instant appointment booking facilities",
        "Education Center": "course catalogs, online student admission forms, and batch inquiry facilities",
        "Dental Clinic": "online dental appointment booking, treatment showcases, and patient consultation facilities",
        "Physiotherapy Center": "online therapy session booking, treatment plans, and clinic inquiry facilities",
        "Bike Spare Parts Shop": "online spare parts catalog, model-wise search, and direct order facilities",
        "Car Spare Parts Shop": "online auto parts catalog, part inquiry forms, and direct order facilities",
        "Real Estate": "property listings, virtual tours, site-visit booking, and buyer inquiry facilities",
    }
    feature_line = feature_by_category.get(
        category, "online ordering and customer booking facilities"
    )

    subject = f"Custom Website for {name} ({city}) | {YOUR_AGENCY_NAME}"
    email_body = (
        f"Hi {name} Team!\n\n"
        f"We are from {YOUR_AGENCY_NAME}. We create professional websites for businesses across Tamil Nadu. "
        f"We would love to build a beautiful website to showcase your {category.lower()} online. Are you interested? 😊\n\n"
        f"Showcase your {category.lower()} in {city} to the world with a beautiful, customised website! 🌍\n\n"
        f"At {YOUR_AGENCY_NAME}, we create professional websites with {feature_line} "
        f"to help your business reach more customers and grow faster.\n\n"
        f"\"Don't just grow your business, take it to the next level!\" 🚀\n\n"
        f"Let's take your business online!\n"
        f"Visit our website: {YOUR_WEBSITE}\n"
        f"Chat with us on WhatsApp: https://wa.me/{YOUR_WHATSAPP_NUMBER}\n\n"
        f"Best regards,\n"
        f"{YOUR_NAME}\n"
        f"{YOUR_AGENCY_NAME}"
    )
    whatsapp_message = (
        f"Hi {name}! We are from {YOUR_AGENCY_NAME}. We create professional websites with "
        f"{feature_line} to help your {category.lower()} in {city} grow faster! 🚀 "
        f"Visit our website: {YOUR_WEBSITE} — Are you interested? 😊"
    )
    return {
        "subject": subject,
        "email_body": email_body,
        "whatsapp_message": whatsapp_message,
    }


def send_email(to_email: str, subject: str, body: str, reply_to_msg_id: str = "") -> str:
    if not GMAIL_USER or not GMAIL_APP_PASSWORD or not to_email:
        return "SKIPPED"
    if not subject.strip() or not body.strip():
        return "BLOCKED_EMPTY_CONTENT"

    msg = EmailMessage()
    msg["From"] = f"{YOUR_NAME} | {YOUR_AGENCY_NAME} <{GMAIL_USER}>"
    msg["To"] = to_email
    msg["Subject"] = subject.strip()
    if reply_to_msg_id:
        msg["In-Reply-To"] = reply_to_msg_id
        msg["References"] = reply_to_msg_id
    msg.set_content(body.strip())

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
            smtp.login(GMAIL_USER, GMAIL_APP_PASSWORD)
            smtp.send_message(msg)
        return "SENT"
    except Exception as exc:
        print(f"SMTP send warning for {to_email}: {exc}")
        return f"FAILED:{type(exc).__name__}"


def generate_smart_reply(sender: str, body_text: str) -> str:
    fallback_reply = (
        f"Hi! Thank you for replying to {YOUR_AGENCY_NAME}. 😊\n\n"
        f"We would love to build a customised website for your business in Tamil Nadu. "
        f"You can explore our work at {YOUR_WEBSITE} or message us directly on WhatsApp at "
        f"https://wa.me/{YOUR_WHATSAPP_NUMBER} so we can share a free homepage preview!\n\n"
        f"Best regards,\n{YOUR_NAME}\n{YOUR_AGENCY_NAME}"
    )
    if not GEMINI_API_KEY:
        return fallback_reply
    try:
        from google import genai
        client = genai.Client(api_key=GEMINI_API_KEY)
        prompt = (
            f"You are {YOUR_NAME}, founder of {YOUR_AGENCY_NAME} ({YOUR_WEBSITE}) in Tamil Nadu. "
            f"A business owner ({sender}) replied to our outreach email: {body_text[:600]}\n"
            f"Write a warm, professional reply under 80 words inviting them to WhatsApp "
            f"https://wa.me/{YOUR_WHATSAPP_NUMBER} for a free website preview."
        )
        res = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
        text = (res.text or "").strip()
        return text if text else fallback_reply
    except Exception as exc:
        print(f"Gemini reply fallback used: {exc}")
        return fallback_reply


def process_inbound_replies(contacted_emails: set[str]):
    if not GMAIL_USER or not GMAIL_APP_PASSWORD or not contacted_emails:
        return

    replied_ids = set()
    if os.path.exists(REPLIED_LOG):
        try:
            with open(REPLIED_LOG, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if content:
                    replied_ids = set(json.loads(content))
        except Exception:
            replied_ids = set()

    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com")
        mail.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        mail.select("inbox")
        status, data = mail.search(None, "UNSEEN")
        if status != "OK" or not data[0]:
            mail.logout()
            return

        for num in data[0].split():
            _, msg_data = mail.fetch(num, "(BODY.PEEK[])")
            raw_msg = email.message_from_bytes(msg_data[0][1])
            msg_id = raw_msg.get("Message-ID", num.decode())
            if msg_id in replied_ids:
                continue

            sender = email.utils.parseaddr(raw_msg.get("From", ""))[1].lower()
            if sender not in contacted_emails:
                continue

            raw_subj = decode_header(raw_msg.get("Subject", ""))[0][0]
            subject = raw_subj.decode(errors="ignore") if isinstance(raw_subj, bytes) else str(raw_subj)

            body_text = ""
            if raw_msg.is_multipart():
                for part in raw_msg.walk():
                    if part.get_content_type() == "text/plain":
                        body_text = part.get_payload(decode=True).decode(errors="ignore")
                        break
            else:
                body_text = raw_msg.get_payload(decode=True).decode(errors="ignore")

            reply_body = generate_smart_reply(sender, body_text)
            re_subj = subject if subject.lower().startswith("re:") else f"Re: {subject}"
            send_status = send_email(sender, re_subj, reply_body, reply_to_msg_id=msg_id)

            mail.store(num, "+FLAGS", "\\Seen")
            replied_ids.add(msg_id)
            notify_telegram(
                f"TAMIL NADU CLIENT REPLIED!\nFrom: {sender}\nSubject: {subject}\n"
                f"Message: {body_text[:200]}\nAuto-Reply: {send_status}"
            )
            time.sleep(2)

        mail.logout()
        with open(REPLIED_LOG, "w", encoding="utf-8") as f:
            json.dump(list(replied_ids), f, indent=2)
    except Exception as exc:
        print(f"Inbox check warning: {exc}")


def main():
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        print("WARNING: Missing GMAIL_USER or GMAIL_APP_PASSWORD in GitHub Secrets. Exiting safely.")
        return

    seen, contacted_emails = load_seen_and_contacted()
    process_inbound_replies(contacted_emails)

    if "--replies-only" in sys.argv:
        print("Inbox reply check finished (--replies-only mode).")
        return

    state = load_state()
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if state.get("emails_sent_date") != today_str:
        state["emails_sent_date"] = today_str
        state["emails_sent_today"] = 0

    if state["emails_sent_today"] >= DAILY_EMAIL_CAP:
        print(f"Daily cap of {DAILY_EMAIL_CAP} emails already reached today.")
        save_state(state)
        return

    collected_leads = []
    cities_checked = 0

    while len(collected_leads) < LEADS_PER_RUN and cities_checked < len(TAMIL_NADU_CITIES):
        city = TAMIL_NADU_CITIES[state["city_index"]]
        city_leads = fetch_tamil_nadu_businesses(city, seen)
        cities_checked += 1

        if not city_leads:
            print(f"No remaining email leads in {city}, Tamil Nadu. Rotating to next city...")
            state["city_index"] = (state["city_index"] + 1) % len(TAMIL_NADU_CITIES)
            save_state(state)
            continue

        needed = LEADS_PER_RUN - len(collected_leads)
        collected_leads.extend(city_leads[:needed])
        if len(city_leads) <= needed:
            state["city_index"] = (state["city_index"] + 1) % len(TAMIL_NADU_CITIES)
            save_state(state)

    if not collected_leads:
        print("No new Tamil Nadu email leads found in this cycle. Will retry next cycle.")
        save_state(state)
        return

    file_exists = os.path.exists(CSV_FILE) and os.path.getsize(CSV_FILE) > 0
    fieldnames = [
        "Date", "State", "City", "Category", "Business Name", "Address",
        "Email", "WhatsApp Link", "Email Status", "Subject", "Email Body", "WhatsApp Pitch"
    ]

    try:
        with open(CSV_FILE, "a", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            if not file_exists:
                writer.writeheader()

            for idx, lead in enumerate(collected_leads, start=1):
                pitch = build_category_pitch(lead)
                if state["emails_sent_today"] >= DAILY_EMAIL_CAP:
                    status = "DAILY_CAP_REACHED"
                else:
                    print(f"[{idx}/{len(collected_leads)}] [{lead['category']}] Sending to {lead['name']} ({lead['city']}) -> {lead['email']}")
                    status = send_email(lead["email"], pitch["subject"], pitch["email_body"])
                    if status == "SENT":
                        state["emails_sent_today"] += 1
                        save_state(state)
                        time.sleep(EMAIL_DELAY_SECONDS)

                writer.writerow({
                    "Date": today_str,
                    "State": "Tamil Nadu",
                    "City": lead["city"],
                    "Category": lead["category"],
                    "Business Name": lead["name"],
                    "Address": lead["address"],
                    "Email": lead["email"],
                    "WhatsApp Link": lead["wa_link"],
                    "Email Status": status,
                    "Subject": pitch["subject"],
                    "Email Body": pitch["email_body"],
                    "WhatsApp Pitch": pitch["whatsapp_message"],
                })
                f.flush()
    except Exception as exc:
        print(f"CSV write warning: {exc}")

    save_state(state)
    notify_telegram(
        f"Tamil Nadu Outreach Complete!\n"
        f"Sent Today: {state['emails_sent_today']}/{DAILY_EMAIL_CAP}\n"
        f"Next City: {TAMIL_NADU_CITIES[state['city_index']]}"
    )
    print(f"Done! Total Tamil Nadu emails sent today: {state['emails_sent_today']}/{DAILY_EMAIL_CAP}")


if __name__ == "__main__":
    main()
