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
# 1. EXPANDED PRIORITY CITY QUEUE (FOREIGN -> INDIA)
# ==========================================
CITY_QUEUE = [
    {"city": "London", "country": "GB", "region": "FOREIGN"},
    {"city": "Dubai", "country": "AE", "region": "FOREIGN"},
    {"city": "New York", "country": "US", "region": "FOREIGN"},
    {"city": "Toronto", "country": "CA", "region": "FOREIGN"},
    {"city": "Singapore", "country": "SG", "region": "FOREIGN"},
    {"city": "Sydney", "country": "AU", "region": "FOREIGN"},
    {"city": "Manchester", "country": "GB", "region": "FOREIGN"},
    {"city": "Birmingham", "country": "GB", "region": "FOREIGN"},
    {"city": "Chicago", "country": "US", "region": "FOREIGN"},
    {"city": "Los Angeles", "country": "US", "region": "FOREIGN"},
    {"city": "Vancouver", "country": "CA", "region": "FOREIGN"},
    {"city": "Melbourne", "country": "AU", "region": "FOREIGN"},
    {"city": "Auckland", "country": "NZ", "region": "FOREIGN"},
    {"city": "Dublin", "country": "IE", "region": "FOREIGN"},
    {"city": "Abu Dhabi", "country": "AE", "region": "FOREIGN"},
    {"city": "Doha", "country": "QA", "region": "FOREIGN"},
    {"city": "Kuala Lumpur", "country": "MY", "region": "FOREIGN"},
    {"city": "Chennai", "country": "IN", "region": "INDIA"},
    {"city": "Bengaluru", "country": "IN", "region": "INDIA"},
    {"city": "Hyderabad", "country": "IN", "region": "INDIA"},
    {"city": "Mumbai", "country": "IN", "region": "INDIA"},
    {"city": "Coimbatore", "country": "IN", "region": "INDIA"},
    {"city": "Madurai", "country": "IN", "region": "INDIA"},
    {"city": "Salem", "country": "IN", "region": "INDIA"},
    {"city": "Hosur", "country": "IN", "region": "INDIA"},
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
EMAIL_DELAY_SECONDS = 4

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
    "postmaster@", "abuse@", "spam@", "example@", "test@"
)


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
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
            if state.get("city_index", 0) >= len(CITY_QUEUE):
                state["city_index"] = 0
            return state
    return {"city_index": 0, "emails_sent_date": "", "emails_sent_today": 0}


def save_state(state: dict):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def load_seen_and_contacted() -> tuple[set[str], set[str]]:
    if not os.path.exists(CSV_FILE):
        return set(), set()
    seen_businesses = set()
    contacted_emails = set()
    with open(CSV_FILE, "r", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            b_name = row.get("Business Name", "").strip().lower()
            city = row.get("City", "").strip().lower()
            addr = row.get("Email", "").strip().lower()
            if b_name and city:
                seen_businesses.add(f"{b_name}|{city}")
            if addr:
                contacted_emails.add(addr)
    return seen_businesses, contacted_emails


def check_whatsapp_number(raw_phone: str, country_code: str) -> tuple[bool, str]:
    if not raw_phone:
        return False, ""
    first_num = re.split(r"[;/,]", raw_phone)[0].strip()
    try:
        parsed = phonenumbers.parse(first_num, country_code)
        if phonenumbers.is_valid_number(parsed):
            digits = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164).lstrip("+")
            return True, f"https://wa.me/{digits}"
    except Exception:
        pass
    return False, ""


def is_valid_email_mx(addr: str) -> bool:
    if not addr or any(addr.startswith(prefix) for prefix in BLOCKED_EMAIL_PREFIXES):
        return False
    if not re.match(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$", addr):
        return False
    domain = addr.split("@")[1]
    if domain in {"example.com", "test.com", "domain.com", "email.com"}:
        return False
    try:
        return len(dns.resolver.resolve(domain, "MX", lifetime=5)) > 0
    except Exception:
        return False


def fetch_no_website_restaurants(city: str, country: str, seen: set[str]) -> list[dict]:
    query = f"""
    [out:json][timeout:45];
    area["name"="{city}"]["boundary"="administrative"]->.searchArea;
    (
      node["amenity"="restaurant"][!"website"][!"contact:website"][!"url"](area.searchArea);
      way["amenity"="restaurant"][!"website"][!"contact:website"][!"url"](area.searchArea);
    );
    out center tags;
    """
    headers = {
        "User-Agent": "SKSmartLeadDiscovery/1.0 (https://www.sksmartaitechnologies.com)",
        "Accept": "application/json",
    }
    mirrors = [
        "https://overpass-api.de/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter",
        "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    ]

    elements = None
    last_err = None
    for url in mirrors:
        try:
            print(f"Querying {url} for {city}...")
            resp = requests.post(url, data={"data": query}, headers=headers, timeout=55)
            resp.raise_for_status()
            elements = resp.json().get("elements", [])
            break
        except Exception as exc:
            print(f"Mirror failed ({url}): {exc}")
            last_err = exc
            time.sleep(3)

    if elements is None:
        raise RuntimeError(f"All Overpass mirrors failed for {city}: {last_err}")

    print(f"Found {len(elements)} raw restaurant listings without websites in {city}.")

    fresh_leads = []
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
        _, wa_link = check_whatsapp_number(raw_phone, country)

        if not is_valid_email_mx(first_email):
            seen.add(key)
            continue

        seen.add(key)
        address = ", ".join(filter(None, [tags.get("addr:street", ""), tags.get("addr:suburb", ""), city]))
        fresh_leads.append({
            "name": name,
            "city": city,
            "country": country,
            "address": address,
            "email": first_email,
            "wa_link": wa_link,
        })
    return fresh_leads


def build_custom_pitch(lead: dict) -> dict:
    subject = f"Custom Website for {lead['name']} | {YOUR_AGENCY_NAME}"
    email_body = (
        f"Hi {lead['name']} Team!\n\n"
        f"We are from {YOUR_AGENCY_NAME}. We create professional websites for businesses. "
        f"We would love to build a beautiful website to showcase your products online. Are you interested? 😊\n\n"
        f"Showcase your shop to the world with a beautiful, customised website! 🌍\n\n"
        f"At {YOUR_AGENCY_NAME}, we create professional websites with online ordering facilities "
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
        f"Hi {lead['name']}! We are from {YOUR_AGENCY_NAME}. We create professional websites "
        f"with online ordering facilities to help your business grow faster! 🚀 "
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
        print(f"SMTP send failed for {to_email}: {exc}")
        return f"FAILED:{type(exc).__name__}"


def generate_smart_reply(sender: str, body_text: str) -> str:
    fallback_reply = (
        f"Hi! Thank you for replying to {YOUR_AGENCY_NAME}. 😊\n\n"
        f"We would love to build a customised website with online ordering for your business. "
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
            f"You are {YOUR_NAME}, founder of {YOUR_AGENCY_NAME} ({YOUR_WEBSITE}). "
            f"A restaurant owner ({sender}) replied to our outreach email: {body_text[:600]}\n"
            f"Write a warm reply under 80 words inviting them to WhatsApp https://wa.me/{YOUR_WHATSAPP_NUMBER} "
            f"for a free website preview."
        )
        res = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
        text = (res.text or "").strip()
        return text if text else fallback_reply
    except Exception as exc:
        print(f"Gemini reply fallback used: {exc}")
        return fallback_reply


def process_inbound_replies(contacted_emails: set[str]):
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        print("Skipping inbox check (GMAIL_USER or GMAIL_APP_PASSWORD not set).")
        return

    if not contacted_emails:
        print("No contacted leads in master_leads.csv yet; skipping inbox auto-reply.")
        return

    replied_ids = set()
    if os.path.exists(REPLIED_LOG):
        with open(REPLIED_LOG, "r", encoding="utf-8") as f:
            replied_ids = set(json.load(f))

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

            # ONLY reply if the sender is an actual restaurant lead we emailed in master_leads.csv
            if sender not in contacted_emails:
                print(f"Ignoring non-lead email from: {sender}")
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
                f"CLIENT REPLIED!\nFrom: {sender}\nSubject: {subject}\n"
                f"Message: {body_text[:200]}\nAuto-Reply: {send_status}"
            )
            time.sleep(2)

        mail.logout()
        with open(REPLIED_LOG, "w", encoding="utf-8") as f:
            json.dump(list(replied_ids), f, indent=2)
    except Exception as exc:
        print(f"Inbox check error: {exc}")


def main():
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        raise RuntimeError("Missing GMAIL_USER or GMAIL_APP_PASSWORD in GitHub Settings -> Secrets -> Actions.")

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
        return

    collected_leads = []
    cities_checked = 0

    while len(collected_leads) < LEADS_PER_RUN and cities_checked < len(CITY_QUEUE):
        target = CITY_QUEUE[state["city_index"]]
        city_leads = fetch_no_website_restaurants(target["city"], target["country"], seen)
        cities_checked += 1

        if not city_leads:
            notify_telegram(f"Completed all email leads in {target['city']}! Moving to next city.")
            state["city_index"] = (state["city_index"] + 1) % len(CITY_QUEUE)
            save_state(state)
            continue

        needed = LEADS_PER_RUN - len(collected_leads)
        collected_leads.extend(city_leads[:needed])
        if len(city_leads) <= needed:
            state["city_index"] = (state["city_index"] + 1) % len(CITY_QUEUE)
            save_state(state)

    if not collected_leads:
        print("No new email leads found across any queued cities in this run.")
        return

    file_exists = os.path.exists(CSV_FILE)
    fieldnames = [
        "Date", "Region", "City", "Business Name", "Address",
        "Email", "WhatsApp Link", "Email Status", "Subject", "Email Body", "WhatsApp Pitch"
    ]

    with open(CSV_FILE, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()

        for idx, lead in enumerate(collected_leads, start=1):
            pitch = build_custom_pitch(lead)
            if state["emails_sent_today"] >= DAILY_EMAIL_CAP:
                status = "DAILY_CAP_REACHED"
            else:
                print(f"[{idx}/{len(collected_leads)}] Sending email to {lead['name']} ({lead['email']})...")
                status = send_email(lead["email"], pitch["subject"], pitch["email_body"])
                if status == "SENT":
                    state["emails_sent_today"] += 1
                    save_state(state)
                    time.sleep(EMAIL_DELAY_SECONDS)

            writer.writerow({
                "Date": today_str,
                "Region": "FOREIGN" if lead["country"] != "IN" else "INDIA",
                "City": lead["city"],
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

    save_state(state)
    notify_telegram(f"Batch complete! Emails sent today: {state['emails_sent_today']}/{DAILY_EMAIL_CAP}")
    print(f"Done! Total emails sent today: {state['emails_sent_today']}/{DAILY_EMAIL_CAP}")


if __name__ == "__main__":
    main()
