import csv
import email
import imaplib
import json
import os
import re
import smtplib
import time
from datetime import datetime, timezone
from email.header import decode_header
from email.message import EmailMessage
import dns.resolver
import phonenumbers
import requests
from google import genai
from google.genai import types
from google.genai.errors import APIError

# ==========================================
# 1. PRIORITY CITY QUEUE (FOREIGN FIRST -> INDIA)
# ==========================================
CITY_QUEUE = [
    {"city": "London", "country": "GB", "region": "FOREIGN"},
    {"city": "Dubai", "country": "AE", "region": "FOREIGN"},
    {"city": "New York", "country": "US", "region": "FOREIGN"},
    {"city": "Toronto", "country": "CA", "region": "FOREIGN"},
    {"city": "Singapore", "country": "SG", "region": "FOREIGN"},
    {"city": "Sydney", "country": "AU", "region": "FOREIGN"},
    {"city": "Chennai", "country": "IN", "region": "INDIA"},
    {"city": "Madurai", "country": "IN", "region": "INDIA"},
    {"city": "Coimbatore", "country": "IN", "region": "INDIA"},
]

# ==========================================
# 2. AGENCY & PORTFOLIO DETAILS
# ==========================================
YOUR_NAME = "Santha Kumar"
YOUR_AGENCY_NAME = "SK SMART AI TECHNOLOGIES"
YOUR_WHATSAPP_NUMBER = "919361483073"

PORTFOLIO_LINKS = """
- Agency Portfolio: https://sksmartaitechnologies.github.io/
- Live Fine-Dining Demo: https://grand-chola.netlify.app/
- Live Restaurant Ordering Demo: https://namma-ooru-hotel.netlify.app/
"""

LEADS_PER_RUN = 10          # 10 per run x 5 runs/day = 50/day (increase to 25 then 50 after Week 1)
DAILY_EMAIL_CAP = 250
GEMINI_MODEL = "gemini-2.5-flash"
AI_DELAY_SECONDS = 12
EMAIL_DELAY_SECONDS = 25

STATE_FILE = "city_progress.json"
CSV_FILE = "master_leads.csv"
REPLIED_LOG = "replied_threads.json"

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GMAIL_USER = os.environ.get("GMAIL_USER", "").strip()
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").strip().replace(" ", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

if not GEMINI_API_KEY:
    raise RuntimeError("Missing GEMINI_API_KEY in GitHub Settings -> Secrets -> Actions.")

client = genai.Client(api_key=GEMINI_API_KEY)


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
            return json.load(f)
    return {"city_index": 0, "emails_sent_date": "", "emails_sent_today": 0}


def save_state(state: dict):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def load_seen_businesses() -> set[str]:
    if not os.path.exists(CSV_FILE):
        return set()
    with open(CSV_FILE, "r", encoding="utf-8-sig") as f:
        return {
            f"{row.get('Business Name', '').strip().lower()}|{row.get('City', '').strip().lower()}"
            for row in csv.DictReader(f)
        }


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
    if not addr or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", addr):
        return False
    try:
        return len(dns.resolver.resolve(addr.split("@")[1], "MX", lifetime=5)) > 0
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
        "User-Agent": "SKSmartLeadDiscovery/1.0 (https://sksmartaitechnologies.github.io/)",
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

        raw_email = (tags.get("email") or tags.get("contact:email") or "").strip().lower()
        raw_phone = (tags.get("phone") or tags.get("contact:phone") or "").strip()
        _, wa_link = check_whatsapp_number(raw_phone, country)
        has_email = is_valid_email_mx(raw_email)

        if not has_email:
            seen.add(key)
            continue

        seen.add(key)
        address = ", ".join(filter(None, [tags.get("addr:street", ""), tags.get("addr:suburb", ""), city]))
        fresh_leads.append({
            "name": name,
            "city": city,
            "country": country,
            "address": address,
            "email": raw_email,
            "wa_link": wa_link,
        })
    return fresh_leads


def generate_attractive_pitch(lead: dict) -> dict:
    prompt = f"""
You are a B2B web consultant at {YOUR_AGENCY_NAME} (founded by {YOUR_NAME}).
We build custom restaurant websites with online table booking, digital QR menus, and direct WhatsApp ordering (0% delivery app commission).

Restaurant: {lead['name']} in {lead['city']}, {lead['country']} ({lead['address']})
Problem: Listed on maps with NO official website.

Our Portfolio Links:
{PORTFOLIO_LINKS}

Return ONLY valid JSON:
{{
  "subject": "Short curiosity subject mentioning {lead['name']} (under 50 chars)",
  "email_body": "4-sentence plain-text cold email. Mention diners searching '{lead['name']} {lead['city']}' find no direct website, share our live restaurant demo links, and ask: 'Want me to send a free homepage preview for {lead['name']}?' Include WhatsApp link https://wa.me/{YOUR_WHATSAPP_NUMBER}. Sign off as {YOUR_NAME}, {YOUR_AGENCY_NAME}.",
  "whatsapp_message": "Friendly WhatsApp pitch under 60 words with one live demo link and a quick question."
}}
"""
    for attempt in range(3):
        try:
            res = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.75, response_mime_type="application/json"),
            )
            data = json.loads(res.text)
            if not data.get("subject", "").strip() or not data.get("email_body", "").strip():
                raise ValueError("Empty subject or body returned by Gemini")
            return {"ok": True, **data}
        except APIError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(30 * (attempt + 1))
            else:
                raise RuntimeError(f"Gemini API Error ({e.code}): {e.message}") from e
        except Exception as exc:
            if attempt == 2:
                raise RuntimeError(f"Pitch generation failed: {exc}") from exc
            time.sleep(5)
    raise RuntimeError("Pitch generation failed after retries")


def send_email(to_email: str, subject: str, body: str, reply_to_msg_id: str = "") -> str:
    if not GMAIL_USER or not GMAIL_APP_PASSWORD or not to_email:
        return "SKIPPED"
    if not subject.strip() or not body.strip() or "API Error:" in body:
        return "BLOCKED_INVALID_CONTENT"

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


def process_inbound_replies():
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        print("Skipping inbox check (GMAIL_USER or GMAIL_APP_PASSWORD not set).")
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
            _, msg_data = mail.fetch(num, "(RFC822)")
            raw_msg = email.message_from_bytes(msg_data[0][1])
            msg_id = raw_msg.get("Message-ID", num.decode())
            if msg_id in replied_ids:
                continue

            sender = email.utils.parseaddr(raw_msg.get("From", ""))[1].lower()
            if (
                not sender
                or sender == GMAIL_USER.lower()
                or any(x in sender for x in ["mailer-daemon", "postmaster", "noreply", "no-reply", "googlemail.com", "google.com"])
            ):
                replied_ids.add(msg_id)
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

            if "Address not found" in body_text or "Delivery Status Notification" in subject:
                replied_ids.add(msg_id)
                continue

            reply_prompt = f"""
You are {YOUR_NAME}, founder of {YOUR_AGENCY_NAME}. A restaurant owner replied to your outreach email.
Client ({sender}) wrote: {body_text[:700]}

Portfolio Links:
{PORTFOLIO_LINKS}

Write a warm, helpful reply (under 85 words) answering their message, sharing our restaurant demos, and inviting them to chat on WhatsApp (https://wa.me/{YOUR_WHATSAPP_NUMBER}) for a free homepage preview.
"""
            ai_res = client.models.generate_content(model=GEMINI_MODEL, contents=reply_prompt)
            reply_body = (ai_res.text or "").strip()
            if not reply_body:
                continue

            re_subj = subject if subject.lower().startswith("re:") else f"Re: {subject}"
            send_status = send_email(sender, re_subj, reply_body, reply_to_msg_id=msg_id)

            replied_ids.add(msg_id)
            notify_telegram(
                f"CLIENT REPLIED!\nFrom: {sender}\nSubject: {subject}\n"
                f"Message: {body_text[:200]}\nAuto-Reply: {send_status}"
            )
            time.sleep(AI_DELAY_SECONDS)

        mail.logout()
        with open(REPLIED_LOG, "w", encoding="utf-8") as f:
            json.dump(list(replied_ids), f, indent=2)
    except Exception as exc:
        print(f"Inbox check error: {exc}")


def main():
    process_inbound_replies()
    state = load_state()
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if state.get("emails_sent_date") != today_str:
        state["emails_sent_date"] = today_str
        state["emails_sent_today"] = 0

    seen = load_seen_businesses()
    collected_leads = []

    while len(collected_leads) < LEADS_PER_RUN and state["city_index"] < len(CITY_QUEUE):
        target = CITY_QUEUE[state["city_index"]]
        city_leads = fetch_no_website_restaurants(target["city"], target["country"], seen)
        if not city_leads:
            notify_telegram(f"Completed all restaurants in {target['city']}! Switching to next city.")
            state["city_index"] += 1
            save_state(state)
            continue

        needed = LEADS_PER_RUN - len(collected_leads)
        collected_leads.extend(city_leads[:needed])
        if len(city_leads) <= needed:
            state["city_index"] += 1
            save_state(state)

    if not collected_leads:
        print("No new leads collected in this run.")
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
            print(f"[{idx}/{len(collected_leads)}] Generating pitch for {lead['name']} ({lead['city']})...")
            pitch = generate_attractive_pitch(lead)
            subj = pitch.get("subject", "").strip()
            body = pitch.get("email_body", "").strip()
            wa_msg = pitch.get("whatsapp_message", "").strip()

            if state["emails_sent_today"] >= DAILY_EMAIL_CAP:
                status = "DAILY_CAP_REACHED"
            else:
                status = send_email(lead["email"], subj, body)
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
                "Subject": subj,
                "Email Body": body,
                "WhatsApp Pitch": wa_msg,
            })
            f.flush()
            if idx < len(collected_leads):
                time.sleep(AI_DELAY_SECONDS)

    save_state(state)
    print(f"Done! Total emails sent today: {state['emails_sent_today']}")


if __name__ == "__main__":
    main()
