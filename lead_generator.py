import csv
import json
import os
import re
import smtplib
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from urllib.parse import urljoin, urlparse
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from google.genai.errors import APIError

# ==========================================
# 1. CONFIGURATION (CUSTOMIZE THESE)
# ==========================================
TARGET_CITY = "Chennai"
BUSINESS_TYPE = "restaurant"
MAX_LEADS_PER_RUN = 15           # Max businesses to process per daily run
MAX_EMAILS_PER_DAY = 10          # Safe daily cold email limit for standard Gmail
GEMINI_MODEL = "gemini-3.8-flash" # Free tier model on Google AI Studio
AI_DELAY_SECONDS = 12            # Delay between Gemini API calls (respects free RPM)
EMAIL_DELAY_SECONDS = 25         # Delay between outgoing SMTP emails (prevents spam flags)

YOUR_NAME = "Santha Kumar"
YOUR_AGENCY_NAME = "SK SMART AI TECHNOLOGIES"
YOUR_SERVICE_PITCH = (
    "We build fast, mobile-friendly restaurant websites with digital menus, "
    "online table booking, and direct WhatsApp ordering—with zero aggregator commissions."
)
OUTPUT_CSV = "outreach_leads.csv"

# ==========================================
# 2. INITIALIZE CLIENTS & CREDENTIALS
# ==========================================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
GMAIL_USER = os.environ.get("GMAIL_USER")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD")

if not GEMINI_API_KEY:
    raise ValueError("Missing GEMINI_API_KEY environment variable.")

client = genai.Client(api_key=GEMINI_API_KEY)

# ==========================================
# 3. LOAD PREVIOUSLY PROCESSED LEADS
# ==========================================
def load_existing_leads(filename: str) -> set[str]:
    if not os.path.exists(filename):
        return set()
    with open(filename, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        return {row["Business Name"].strip().lower() for row in reader if row.get("Business Name")}

# ==========================================
# 4. FETCH BUSINESSES FROM OPENSTREETMAP
# ==========================================
def fetch_new_osm_businesses(city: str, amenity: str, limit: int, seen_names: set[str]) -> list[dict]:
    overpass_url = "https://overpass-api.de/api/interpreter"
    query = f"""
    [out:json][timeout:30];
    area["name"="{city}"]["boundary"="administrative"]->.searchArea;
    (
      node["amenity"="{amenity}"](area.searchArea);
      way["amenity"="{amenity}"](area.searchArea);
    );
    out center tags;
    """
    resp = requests.post(overpass_url, data={"data": query}, timeout=35)
    resp.raise_for_status()
    elements = resp.json().get("elements", [])

    leads = []
    for el in elements:
        tags = el.get("tags", {})
        name = (tags.get("name") or "").strip()
        if not name or name.lower() in seen_names:
            continue

        seen_names.add(name.lower())
        website = tags.get("website") or tags.get("contact:website") or tags.get("url") or ""
        phone = tags.get("phone") or tags.get("contact:phone") or ""
        email = tags.get("email") or tags.get("contact:email") or ""
        address = ", ".join(filter(None, [tags.get("addr:street", ""), tags.get("addr:suburb", ""), city]))

        leads.append({
            "name": name,
            "address": address,
            "phone": phone,
            "email": email.strip(),
            "raw_website": website.strip(),
        })
        if len(leads) >= limit:
            break
    return leads

# ==========================================
# 5. AUDIT WEBSITE & EXTRACT PUBLIC EMAIL
# ==========================================
def extract_email_from_html(html: str) -> str:
    matches = re.findall(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", html)
    ignored = ("example.com", "sentry.io", "wixpress.com", ".png", ".jpg", ".svg", "domain.com")
    for m in matches:
        lower = m.lower()
        if not any(bad in lower for bad in ignored):
            return lower
    return ""

def audit_website(url: str, existing_email: str) -> dict:
    if not url:
        return {
            "status": "NO_WEBSITE",
            "signal": "No website listed on map directory",
            "found_email": existing_email,
            "page_snippet": ""
        }

    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    domain = urlparse(url).netloc.lower()
    if any(s in domain for s in ["instagram.com", "facebook.com", "zomato.com", "swiggy.com", "linktr.ee"]):
        return {
            "status": "SOCIAL_OR_AGGREGATOR_ONLY",
            "signal": f"Uses {domain} instead of an owned website",
            "found_email": existing_email,
            "page_snippet": ""
        }

    try:
        headers = {"User-Agent": "Mozilla/5.0 (compatible; LeadAuditBot/1.0)"}
        r = requests.get(url, headers=headers, timeout=10, allow_redirects=True)
        if r.status_code >= 400:
            return {
                "status": "BROKEN_WEBSITE",
                "signal": f"Website returned HTTP {r.status_code}",
                "found_email": existing_email,
                "page_snippet": ""
            }

        soup = BeautifulSoup(r.text, "html.parser")
        title = soup.title.string.strip() if soup.title and soup.title.string else "No title"
        has_viewport = bool(soup.find("meta", attrs={"name": re.compile("viewport", re.I)}))
        text_sample = " ".join(soup.get_text(" ", strip=True).split())[:400]

        found_email = existing_email or extract_email_from_html(r.text)
        # Check /contact page if no email found on homepage
        if not found_email:
            for link in soup.find_all("a", href=True):
                if "contact" in link["href"].lower():
                    try:
                        c_resp = requests.get(urljoin(url, link["href"]), headers=headers, timeout=7)
                        found_email = extract_email_from_html(c_resp.text)
                        if found_email:
                            break
                    except Exception:
                        pass

        signals = []
        if not r.url.startswith("https://"):
            signals.append("Not using HTTPS")
        if not has_viewport:
            signals.append("Not mobile-friendly")
        if "order" not in text_sample.lower() and "menu" not in text_sample.lower():
            signals.append("No online menu/ordering detected")

        return {
            "status": "ACTIVE_WEBSITE",
            "signal": "; ".join(signals) if signals else f"Active site ({title[:35]}) - pitch online ordering",
            "found_email": found_email,
            "page_snippet": f"Title: {title} | {text_sample[:200]}"
        }
    except Exception as exc:
        return {
            "status": "UNREACHABLE_WEBSITE",
            "signal": f"Site failed to load ({type(exc).__name__})",
            "found_email": existing_email,
            "page_snippet": ""
        }

# ==========================================
# 6. GENERATE STRUCTURED COPY WITH GEMINI
# ==========================================
def generate_outreach(lead: dict, audit: dict) -> dict:
    prompt = f"""
You are a B2B outreach specialist writing on behalf of {YOUR_NAME} at {YOUR_AGENCY_NAME}.
Our offer: {YOUR_SERVICE_PITCH}

Prospect:
- Business Name: {lead['name']}
- Location: {lead['address']}
- Website Status: {audit['status']}
- Audit Finding: {audit['signal']}

Return ONLY valid JSON with these exact 3 keys:
{{
  "subject": "Short, natural cold email subject line (under 55 chars)",
  "email_body": "3-4 sentence plain-text cold email tailored to the audit finding. Sign off as {YOUR_NAME}, {YOUR_AGENCY_NAME}. No placeholders.",
  "whatsapp_message": "Short conversational WhatsApp pitch under 60 words."
}}
"""
    for attempt in range(3):
        try:
            res = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.7,
                    response_mime_type="application/json",
                ),
            )
            return json.loads(res.text)
        except APIError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(30 * (attempt + 1))
            else:
                return {"subject": "", "email_body": f"API Error: {e.message}", "whatsapp_message": ""}
        except Exception as exc:
            return {"subject": "", "email_body": f"Parse Error: {exc}", "whatsapp_message": ""}
    return {"subject": "", "email_body": "Failed after retries.", "whatsapp_message": ""}

# ==========================================
# 7. SEND EMAIL VIA GMAIL SMTP
# ==========================================
def send_gmail_message(to_email: str, subject: str, body: str) -> str:
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        return "SKIPPED_NO_GMAIL_CREDS"
    if not to_email or "@" not in to_email:
        return "NO_EMAIL_FOUND"
    if not subject or not body:
        return "SKIPPED_EMPTY_DRAFT"

    msg = EmailMessage()
    msg["From"] = f"{YOUR_NAME} - {YOUR_AGENCY_NAME} <{GMAIL_USER}>"
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
            smtp.login(GMAIL_USER, GMAIL_APP_PASSWORD)
            smtp.send_message(msg)
        return f"SENT ({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')})"
    except Exception as exc:
        return f"SEND_FAILED: {type(exc).__name__}"

# ==========================================
# 8. MAIN PIPELINE
# ==========================================
def main():
    seen_names = load_existing_leads(OUTPUT_CSV)
    leads = fetch_new_osm_businesses(TARGET_CITY, BUSINESS_TYPE, MAX_LEADS_PER_RUN, seen_names)
    if not leads:
        print("No new leads found today.")
        return

    file_exists = os.path.exists(OUTPUT_CSV)
    fieldnames = [
        "Business Name", "Address", "Phone", "Email", "Website",
        "Website Status", "Buying Signal", "Email Status",
        "Email Subject", "Email Body", "WhatsApp Message"
    ]

    emails_sent_today = 0

    with open(OUTPUT_CSV, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()

        for idx, lead in enumerate(leads, start=1):
            print(f"[{idx}/{len(leads)}] Processing: {lead['name']}")
            audit = audit_website(lead["raw_website"], lead["email"])
            target_email = audit["found_email"]

            draft = generate_outreach(lead, audit)
            subject = draft.get("subject", "")
            email_body = draft.get("email_body", "")
            whatsapp_msg = draft.get("whatsapp_message", "")

            if not target_email:
                email_status = "NO_EMAIL_FOUND"
            elif emails_sent_today >= MAX_EMAILS_PER_DAY:
                email_status = "QUEUED_DAILY_CAP_REACHED"
            else:
                email_status = send_gmail_message(target_email, subject, email_body)
                if email_status.startswith("SENT"):
                    emails_sent_today += 1
                    print(f"      -> Email sent to {target_email} ({emails_sent_today}/{MAX_EMAILS_PER_DAY})")
                    time.sleep(EMAIL_DELAY_SECONDS)

            writer.writerow({
                "Business Name": lead["name"],
                "Address": lead["address"],
                "Phone": lead["phone"],
                "Email": target_email,
                "Website": lead["raw_website"],
                "Website Status": audit["status"],
                "Buying Signal": audit["signal"],
                "Email Status": email_status,
                "Email Subject": subject,
                "Email Body": email_body,
                "WhatsApp Message": whatsapp_msg,
            })
            f.flush()

            if idx < len(leads):
                time.sleep(AI_DELAY_SECONDS)

    print(f"Finished. Total emails sent this run: {emails_sent_today}")

if __name__ == "__main__":
    main()
