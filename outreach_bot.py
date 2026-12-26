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
#
