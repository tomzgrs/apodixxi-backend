from fastapi import FastAPI, APIRouter, UploadFile, File, Form, HTTPException, Query, Body, Depends, Header
from fastapi.responses import HTMLResponse, StreamingResponse, FileResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import logging
import re
import uuid
import base64
import aiohttp
import math
import smtplib
import httpx
import io
import json
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from pathlib import Path
from urllib.parse import urlparse
from pydantic import BaseModel, Field, EmailStr
from typing import List, Optional
from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup
import xml.etree.ElementTree as ET
from jose import JWTError, jwt
from passlib.context import CryptContext
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
from openpyxl.utils import get_column_letter
try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ['DB_NAME']]

app = FastAPI()

# CORS must be added FIRST, before any routes
app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

api_router = APIRouter(prefix="/api")
# Create duplicate router without prefix for Coolify compatibility
root_router = APIRouter()

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# ============ JWT & AUTH CONFIGURATION ============

JWT_SECRET_KEY = os.environ.get("JWT_SECRET_KEY", "apodixxi-secret-key-change-me")
JWT_ALGORITHM = os.environ.get("JWT_ALGORITHM", "HS256")
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.environ.get("ACCESS_TOKEN_EXPIRE_MINUTES", "30"))
REFRESH_TOKEN_EXPIRE_DAYS = int(os.environ.get("REFRESH_TOKEN_EXPIRE_DAYS", "7"))

# ============ GOOGLE AUTH ============

GOOGLE_WEB_CLIENT_ID = os.environ.get(
    "GOOGLE_WEB_CLIENT_ID",
    "889769499922-mh96og0dig0nohhvgl6htv59qjqv147j.apps.googleusercontent.com"
)

try:
    from google.oauth2 import id_token as google_id_token
    from google.auth.transport import requests as google_requests
    GOOGLE_AUTH_AVAILABLE = True
except ImportError:
    GOOGLE_AUTH_AVAILABLE = False

# ============ SMTP CONFIGURATION ============

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("SMTP_FROM", "apodixxi@gmail.com")

# Password hashing
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
security = HTTPBearer(auto_error=False)

def hash_password(password: str) -> str:
    return pwd_context.hash(password)

def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return pwd_context.verify(plain_password, hashed_password)
    except Exception:
        return False

def create_access_token(user_id: str, email: str, expires_delta: Optional[timedelta] = None) -> str:
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    
    to_encode = {
        "sub": user_id,
        "email": email,
        "exp": expire,
        "iat": datetime.utcnow(),
        "type": "access"
    }
    return jwt.encode(to_encode, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)

def create_refresh_token(user_id: str) -> str:
    expire = datetime.utcnow() + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)
    to_encode = {
        "sub": user_id,
        "exp": expire,
        "type": "refresh"
    }
    return jwt.encode(to_encode, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)

def verify_token(token: str) -> dict:
    try:
        payload = jwt.decode(token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
        return payload
    except JWTError as e:
        raise HTTPException(status_code=401, detail=f"Invalid token: {str(e)}")

async def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    if not credentials:
        raise HTTPException(status_code=401, detail="Not authenticated")
    
    payload = verify_token(credentials.credentials)
    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token")
    
    user = await db.users.find_one({"_id": user_id})
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    
    return user

async def get_optional_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Get current user if token provided, otherwise return None"""
    if not credentials:
        return None
    try:
        payload = verify_token(credentials.credentials)
        user_id = payload.get("sub")
        if user_id:
            return await db.users.find_one({"_id": user_id})
    except:
        pass
    return None


def receipt_owner_query(user: dict) -> dict:
    """Scope a receipts query to the authenticated account.

    Receipts belong to an account (identified by user_id / user_email), NOT to
    the physical device. This prevents one account from seeing another account's
    receipts on a shared phone.
    """
    ors = []
    uid = user.get("_id") if user else None
    email = (user.get("email") or "").lower() if user else ""
    if uid:
        ors.append({"user_id": uid})
    if email:
        ors.append({"user_email": email})
    if not ors:
        # No identity -> match nothing rather than leaking everything
        return {"_id": "__no_owner__"}
    return {"$or": ors}

# ============ AUTH MODELS ============

class UserSignupRequest(BaseModel):
    email: str
    password: str
    name: str = ""

class UserLoginRequest(BaseModel):
    email: str
    password: str
    device_id: Optional[str] = None  # Client's device_id to link with user

class GoogleAuthRequest(BaseModel):
    id_token: str

class AppleAuthRequest(BaseModel):
    apple_id: Optional[str] = None
    identity_token: Optional[str] = None
    email: str
    name: str = ""

class FacebookAuthRequest(BaseModel):
    facebook_id: Optional[str] = None
    access_token: Optional[str] = None
    email: str
    name: str = ""
    picture: Optional[str] = None
    post_to_wall: bool = False

class PhoneOTPRequest(BaseModel):
    phone_number: str

class PhoneOTPVerifyRequest(BaseModel):
    phone_number: str
    otp: str

class FirebasePhoneVerifyRequest(BaseModel):
    phone_number: str
    firebase_uid: str

class PhoneCompleteRequest(BaseModel):
    phone_number: str
    email: str

class UpdatePhoneRequest(BaseModel):
    phone_number: str

class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    user: dict

class PromoCodeRequest(BaseModel):
    code: str

def safe_float(value, default=0.0):
    """Convert value to float, handling inf/nan and invalid values."""
    try:
        f = float(value)
        if math.isnan(f) or math.isinf(f):
            return default
        return f
    except (ValueError, TypeError):
        return default

def sanitize_receipt_data(data):
    """Sanitize all float values in receipt data to prevent JSON serialization errors."""
    if isinstance(data, dict):
        return {k: sanitize_receipt_data(v) for k, v in data.items()}
    elif isinstance(data, list):
        return [sanitize_receipt_data(item) for item in data]
    elif isinstance(data, float):
        if math.isnan(data) or math.isinf(data):
            return 0.0
        return data
    return data

# ── Models ──

class ProductItem(BaseModel):
    code: str = ""
    description: str = ""
    unit: str = ""
    quantity: float = 1.0
    unit_price: float = 0.0
    pre_discount_value: float = 0.0
    discount: float = 0.0
    vat_percent: float = 0.0
    total_value: float = 0.0
    mainCategory: str = ""
    subCategory: str = ""

class ReceiptData(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    device_id: str = ""
    user_email: str = ""  # Email of the user who scanned the receipt
    receipt_url: str = ""  # Original QR code URL
    store_name: str = ""
    store_address: str = ""
    store_vat: str = ""
    receipt_number: str = ""
    date: str = ""
    payment_method: str = ""
    items: List[ProductItem] = []
    subtotal: float = 0.0
    discount_total: float = 0.0
    total: float = 0.0
    vat_total: float = 0.0
    net_total: float = 0.0
    source_url: str = ""
    source_type: str = ""  # entersoft, impact, xml, manual
    provider: str = ""
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class ManualReceiptInput(BaseModel):
    device_id: str
    store_name: str
    date: str
    items: List[ProductItem]
    total: float
    payment_method: str = ""

class URLImportInput(BaseModel):
    device_id: str
    url: str
    force_import: bool = False  # If true, import even if duplicate

class DeviceRegister(BaseModel):
    device_id: str
    language: str = "el"

class ForgotPasswordRequest(BaseModel):
    email: str

class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str

class WebViewExtractedData(BaseModel):
    device_id: str
    url: str = ""
    raw_text: str = ""
    items: List[dict] = []
    store_name: str = ""
    store_vat: str = ""
    found_final_total: float = 0.0  # Final total with VAT found in raw text

class EpsilonPdfImportInput(BaseModel):
    device_id: str
    url: str
    pdf_base64: str

# ── Parsers ──

# VAT to Store Name mapping - Major Greek supermarket chains
STORE_VAT_MAPPING = {
    # 1. ΣΚΛΑΒΕΝΙΤΗΣ
    "800764388": "ΣΚΛΑΒΕΝΙΤΗΣ",
    
    # 2. ΑΒ ΒΑΣΙΛΟΠΟΥΛΟΣ
    "094025817": "ΑΒ ΒΑΣΙΛΟΠΟΥΛΟΣ",
    "094014249": "ΑΒ ΒΑΣΙΛΟΠΟΥΛΟΣ",  # Alternative VAT
    "094059506": "ΑΒ ΒΑΣΙΛΟΠΟΥΛΟΣ",  # Alternative VAT
    
    # 3. METRO
    "094062259": "METRO",
    
    # 4. ΜΑΣΟΥΤΗΣ
    "094063140": "ΜΑΣΟΥΤΗΣ",
    "094063169": "ΜΑΣΟΥΤΗΣ",  # Alternative VAT
    
    # 5. ΚΡΗΤΙΚΟΣ
    "094247924": "ΚΡΗΤΙΚΟΣ",
    
    # 6. ΓΑΛΑΞΙΑΣ (ΠΕΝΤΕ ΑΕ)
    "094116278": "ΓΑΛΑΞΙΑΣ",
    
    # 7. MARKET IN
    "998771189": "MARKET IN",
    "800469072": "MARKET IN",  # Alternative VAT
    
    # 8. BAZAAR
    "094384144": "BAZAAR",
    "094288618": "BAZAAR",  # Alternative VAT
    
    # 9. DISCOUNT MARKT
    "094357707": "DISCOUNT MARKT",
    
    # 10. ΣΥΝ.ΚΑ ΚΡΗΤΗΣ
    "996722071": "ΣΥΝ.ΚΑ ΚΡΗΤΗΣ",
    "096070396": "ΣΥΝ.ΚΑ ΚΡΗΤΗΣ",
    
    # Other known stores
    "800424460": "LIDL",
    "099326240": "JUMBO",
    "094281307": "MY MARKET",
    "094057041": "AVIN",
    
    # THE MART
    "094021972": "THE MART",
    
    # ΜΟΥΣΤΑΚΑΣ (Toy Store)
    "094150585": "ΜΟΥΣΤΑΚΑΣ",
}

# Admin-approved stores loaded from the database (VAT -> store name).
# Populated from db.approved_stores at startup and whenever a store review is approved,
# so the parser recognizes approved stores without a code change. Keys are normalized
# (digits-only) VAT numbers, just like STORE_VAT_MAPPING.
APPROVED_VAT_MAPPING: dict = {}

# Keywords to detect store brand from name (for franchises with different VAT)
STORE_BRAND_KEYWORDS = {
    "ΣΚΛΑΒΕΝΙΤ": "ΣΚΛΑΒΕΝΙΤΗΣ",
    "SKLAVENITIS": "ΣΚΛΑΒΕΝΙΤΗΣ",
    "ΒΑΣΙΛΟΠΟΥΛ": "ΑΒ ΒΑΣΙΛΟΠΟΥΛΟΣ",
    "ALFA VITA": "ΑΒ ΒΑΣΙΛΟΠΟΥΛΟΣ",
    "ΑΛΦΑ ΒΗΤΑ": "ΑΒ ΒΑΣΙΛΟΠΟΥΛΟΣ",
    "A.B.": "ΑΒ ΒΑΣΙΛΟΠΟΥΛΟΣ",
    "AB ": "ΑΒ ΒΑΣΙΛΟΠΟΥΛΟΣ",
    "METRO": "METRO",
    "ΜΕΤΡΟ": "METRO",
    "ΜΑΣΟΥΤ": "ΜΑΣΟΥΤΗΣ",
    "MASOUTIS": "ΜΑΣΟΥΤΗΣ",
    "ΚΡΗΤΙΚΟ": "ΚΡΗΤΙΚΟΣ",
    "ΚΡΗΤΙΚΌ": "ΚΡΗΤΙΚΟΣ",
    "KRITIKOS": "ΚΡΗΤΙΚΟΣ",
    "ΑΝΕΔΗΚ": "ΚΡΗΤΙΚΟΣ",
    "ANEDIK": "ΚΡΗΤΙΚΟΣ",
    "ΓΑΛΑΞΙΑ": "ΓΑΛΑΞΙΑΣ",
    "GALAXIAS": "ΓΑΛΑΞΙΑΣ",
    "ΠΕΝΤΕ": "ΓΑΛΑΞΙΑΣ",
    "MARKET IN": "MARKET IN",
    "MARKETIN": "MARKET IN",
    "BAZAAR": "BAZAAR",
    "ΜΠΑΖΑΡ": "BAZAAR",
    "DISCOUNT MARKT": "DISCOUNT MARKT",
    "DISCOUNT": "DISCOUNT MARKT",
    "ΝΤΙΣΚΑΟΥΝΤ": "DISCOUNT MARKT",
    "ΕΓΝΑΤΙΑ": "DISCOUNT MARKT",
    "EGNATIA": "DISCOUNT MARKT",
    "ΣΥΝ.ΚΑ": "ΣΥΝ.ΚΑ ΚΡΗΤΗΣ",
    "ΣΥΝΚΑ": "ΣΥΝ.ΚΑ ΚΡΗΤΗΣ",
    "LIDL": "LIDL",
    "ΛΙΝΤΛ": "LIDL",
    "JUMBO": "JUMBO",
    "ΤΖΑΜΠΟ": "JUMBO",
    "MY MARKET": "MY MARKET",
    "MYMARKET": "MY MARKET",
    "THE MART": "THE MART",
    "THEMART": "THE MART",
    "ΜΟΥΣΤΑΚΑΣ": "ΜΟΥΣΤΑΚΑΣ",
    "MOUSTAKAS": "ΜΟΥΣΤΑΚΑΣ",
}

def get_store_name_from_vat(vat: str, fallback: str = "") -> str:
    """Get clean store name from VAT number."""
    # Normalize VAT - remove EL prefix and any non-digit characters
    clean_vat = re.sub(r'\D', '', vat) if vat else ""
    if clean_vat and clean_vat in STORE_VAT_MAPPING:
        return STORE_VAT_MAPPING[clean_vat]
    if clean_vat and clean_vat in APPROVED_VAT_MAPPING:
        return APPROVED_VAT_MAPPING[clean_vat]
    return fallback


async def refresh_approved_stores():
    """Load admin-approved stores from the DB into APPROVED_VAT_MAPPING.

    Lets the parser recognize stores approved via the admin dashboard without a code
    change. Safe to call repeatedly (at startup and after each approval).
    """
    try:
        approved = await db.approved_stores.find({}, {"_id": 0}).to_list(length=None)
        mapping = {}
        for s in approved:
            clean_vat = re.sub(r'\D', '', s.get("vat", "") or "")
            name = (s.get("store_name") or "").strip()
            if re.fullmatch(r'[0-9]{9}', clean_vat):
                mapping[clean_vat] = name or f"ΑΦΜ {clean_vat}"
        APPROVED_VAT_MAPPING.clear()
        APPROVED_VAT_MAPPING.update(mapping)
        logger.info(f"Loaded {len(APPROVED_VAT_MAPPING)} approved store(s) into VAT mapping")
    except Exception as e:
        logger.error(f"Failed to refresh approved stores: {e}")


async def get_personal_vat_mapping(user_id: str) -> dict:
    """Load a single user's private VAT -> store-name mapping (apodixxi+ feature).

    Each user can add unsupported stores to their own private list so only their
    receipts from that store are recognized. Stored server-side in
    db.personal_stores. Keys are normalized (digits-only) VAT numbers.
    """
    mapping: dict = {}
    if not user_id:
        return mapping
    try:
        stores = await db.personal_stores.find({"user_id": user_id}, {"_id": 0}).to_list(1000)
        for s in stores:
            clean_vat = re.sub(r'\D', '', s.get("vat", "") or "")
            name = (s.get("store_name") or "").strip()
            if clean_vat and name:
                mapping[clean_vat] = name
    except Exception as e:
        logger.error(f"Failed to load personal stores for {user_id}: {e}")
    return mapping


async def apply_personal_store_mapping(receipt_data: dict, user: dict) -> None:
    """For apodixxi+ users, recognize a store from their private VAT mapping.

    Consulted in addition to the global STORE_VAT_MAPPING and the admin-approved
    APPROVED_VAT_MAPPING. Global/approved recognition always takes precedence: the
    personal name is only applied when the VAT is not already globally recognized.
    Mutates receipt_data["store_name"] in place. No-op for free accounts.
    """
    try:
        if not user or not check_user_is_paid(user):
            return
        vat = receipt_data.get("store_vat", "") if receipt_data else ""
        clean_vat = re.sub(r'\D', '', vat) if vat else ""
        if not clean_vat:
            return
        if clean_vat in STORE_VAT_MAPPING or clean_vat in APPROVED_VAT_MAPPING:
            return
        personal_mapping = await get_personal_vat_mapping(user.get("_id"))
        name = personal_mapping.get(clean_vat)
        if name:
            receipt_data["store_name"] = name
            logger.info(f"[store-mapping] Applied personal store mapping: {clean_vat} -> {name}")
    except Exception as e:
        logger.error(f"Failed to apply personal store mapping: {e}")


def detect_store_brand(store_name: str) -> str:
    """Detect store brand from name using keywords (for franchises)."""
    if not store_name:
        return ""
    name_upper = store_name.upper()
    for keyword, brand in STORE_BRAND_KEYWORDS.items():
        if keyword in name_upper:
            return brand
    return ""


def is_recognized_mymarket_name(store_name: str) -> bool:
    """Recognize My Market by issuer name when a branch VAT is not mapped."""
    return detect_store_brand(store_name) == "MY MARKET"


def get_clean_store_name(vat: str, raw_name: str) -> str:
    """
    Get the cleanest store name possible:
    1. First try VAT mapping (most reliable)
    2. Then try keyword detection from name (for franchises)
    3. Fallback to raw name
    """
    # Clean VAT - remove any non-digit characters
    clean_vat = re.sub(r'\D', '', vat) if vat else ""
    
    logger.info(f"[store-mapping] VAT: '{vat}' -> clean: '{clean_vat}', raw_name: '{raw_name}'")
    
    # Try VAT mapping first
    if clean_vat:
        mapped = get_store_name_from_vat(clean_vat)
        if mapped:
            logger.info(f"[store-mapping] Found VAT mapping: {clean_vat} -> {mapped}")
            return mapped
    
    # Try keyword detection for franchises
    if raw_name:
        brand = detect_store_brand(raw_name)
        if brand:
            logger.info(f"[store-mapping] Found keyword match: '{raw_name}' -> {brand}")
            return brand
    
    # Fallback to raw name (cleaned up)
    if raw_name:
        # Remove common suffixes like ΑΕ, ΑΕΒΕ, etc.
        cleaned = raw_name.strip()
        for suffix in [" ΑΝΩΝΥΜΗ ΕΤΑΙΡΕΙΑ", " ΜΟΝΟΠΡΟΣΩΠΗ", " ΑΕΒΕ", " Α.Ε.", " ΑΕ", " ΕΠΕ", " ΙΚΕ"]:
            if cleaned.upper().endswith(suffix):
                cleaned = cleaned[:-len(suffix)].strip()
        logger.info(f"[store-mapping] Using cleaned raw name: '{cleaned}'")
        return cleaned
    
    logger.warning(f"[store-mapping] No match found for VAT: {vat}, raw_name: {raw_name}")
    return "Άγνωστο Κατάστημα"


def find_known_store_vats(text: str) -> list[str]:
    """Find every mapped store VAT in receipt text, regardless of markup."""
    if not text:
        return []
    # Allow whitespace-separated digits, but do not join punctuation: decimal
    # amounts must not accidentally become a VAT number.
    compact = re.sub(r'(?<=\d)[ \u00a0](?=\d)', '', text)
    return [
        vat for vat in STORE_VAT_MAPPING
        if re.search(r'(?<!\d)' + re.escape(vat) + r'(?!\d)', compact)
    ]


def find_known_store_vat(text: str) -> str:
    """Return a known store VAT only when receipt text identifies one candidate."""
    matches = find_known_store_vats(text)
    return matches[0] if len(matches) == 1 else ""


def find_afm_in_text(text: str) -> str:
    """Return the first labelled 9-digit VAT found in unstructured receipt text."""
    if not text:
        return ""
    for match in re.finditer(
        r'(?:Α\.?Φ\.?Μ\.?|ΑΦΜ|AFM|VAT)\.?[:\s]*(?:EL|GR)?\s*(\d[\d\s\.]{7,13}\d)',
        text,
        re.IGNORECASE,
    ):
        digits = re.sub(r'\D', '', match.group(1))[:9]
        if len(digits) == 9:
            return digits
    return ""


def resolve_store_vat(text: str, current_vat: str) -> str:
    """Prefer one known VAT; leave multiple candidates unresolved unless labeled VAT identifies one."""
    known = find_known_store_vats(text)
    clean_current = re.sub(r'\D', '', current_vat or '')
    if len(known) == 1:
        return known[0]
    if len(known) > 1:
        return clean_current if clean_current in known else ""
    return clean_current or find_afm_in_text(text)


def parse_greek_number(text: str) -> float:
    """Parse Greek-formatted numbers (uses comma as decimal separator)."""
    if not text:
        return 0.0
    text = text.strip().replace('\xa0', '').replace('EUR', '').replace('€', '').strip()
    
    # Handle different number formats:
    # Greek: 1.234,56 or 1234,56
    # English: 1,234.56 or 1234.56
    
    # Count dots and commas
    dots = text.count('.')
    commas = text.count(',')
    
    if commas == 1 and dots == 0:
        # Format: 1234,56 - comma is decimal
        text = text.replace(',', '.')
    elif dots == 1 and commas == 0:
        # Format: 1234.56 - already correct
        pass
    elif dots >= 1 and commas == 1:
        # Format: 1.234,56 - dot is thousand separator, comma is decimal
        text = text.replace('.', '').replace(',', '.')
    elif commas >= 1 and dots == 1:
        # Format: 1,234.56 - comma is thousand separator, dot is decimal
        text = text.replace(',', '')
    else:
        # Just try to parse, removing non-numeric except decimal point
        text = text.replace('.', '').replace(',', '.')
    
    try:
        return float(text)
    except (ValueError, TypeError):
        return 0.0

async def fetch_html(url: str) -> str:
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'el-GR,el;q=0.9,en;q=0.8',
    }
    async with aiohttp.ClientSession(headers=headers) as session:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=60), ssl=False) as resp:
            if resp.status != 200:
                raise HTTPException(status_code=400, detail=f"Could not fetch URL: HTTP {resp.status}")
            return await resp.text()

async def fetch_entersoft_invoice(url: str) -> str:
    """Fetch Entersoft invoice by first getting the page, extracting iframe src, then fetching iframe content.
    Falls back to using the page HTML directly if no iframe is found (some stores serve the receipt directly)."""
    html = await fetch_html(url)
    soup = BeautifulSoup(html, 'lxml')
    iframe = soup.find('iframe', id='iframeContent')
    if iframe and iframe.get('src'):
        iframe_src = iframe['src']
        if iframe_src.startswith('/'):
            iframe_src = 'https://e-invoicing.gr' + iframe_src
        return await fetch_html(iframe_src)
    # No iframe found — the page itself may already be the receipt HTML
    logger.info(f"[entersoft] No iframe found at {url}, using page HTML directly")
    return html

def _entersoft_clean_text(raw_html: str) -> str:
    """Normalize Entersoft PDF-preview XHTML into newline-separated text fields."""
    s = re.sub(r'<style[\s\S]*?</style>', ' ', raw_html or '', flags=re.I)
    s = re.sub(r'<script[\s\S]*?</script>', ' ', s, flags=re.I)
    s = re.sub(r'<[^>]+>', ' ', s)
    s = s.replace('&nbsp;', ' ')
    s = re.sub(r'&#x([0-9a-fA-F]+);', lambda m: chr(int(m.group(1), 16)), s)
    s = re.sub(r'&#(\d+);', lambda m: chr(int(m.group(1))), s)
    s = s.replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>')
    s = re.sub(r'[ \t\u00a0]+', ' ', s)
    s = re.sub(r'\s*\n\s*', '\n', s)
    s = re.sub(r'\n{2,}', '\n', s)
    return s.strip()


_ENT_NUM_RE = re.compile(r'^\d{1,3}(?:\.\d{3})*,\d+$')
_ENT_VAT_RE = re.compile(r'^(\d{1,2})%$')


def _parse_entersoft_items_from_text(text: str) -> list:
    """Extract product rows from cleaned Entersoft PDF-preview text.

    Per-row columns: code, description, unit, quantity, unit price,
    pre-discount value, [discount], net value, VAT%. The discount column is
    omitted when zero (4 numbers), present when there is a discount (5 numbers).
    Anchored on the trailing VAT% token and scanned backwards, robust to the
    positional XHTML the new e-invoicing.gr PDF export produces.
    """
    lines = [l.strip() for l in text.split('\n') if l.strip()]
    try:
        start_i = lines.index('ΦΠΑ%')
    except ValueError:
        start_i = -1
    end_i = next((k for k, l in enumerate(lines) if 'ΑΝΑΛΥΣΗ ΦΠΑ' in l), len(lines))
    sec = lines[start_i + 1:end_i] if start_i >= 0 else lines[:end_i]

    items = []
    for i in range(len(sec)):
        vm = _ENT_VAT_RE.match(sec[i])
        if not vm:
            continue
        j = i - 1
        nums = []
        while j >= 0 and _ENT_NUM_RE.match(sec[j]):
            nums.insert(0, parse_greek_number(sec[j]))
            j -= 1
        if len(nums) < 4 or j - 2 < 0:
            continue
        unit = sec[j]
        desc = sec[j - 1]
        code = sec[j - 2]
        if ' ' in code or _ENT_NUM_RE.match(code) or _ENT_VAT_RE.match(code):
            continue
        qty = nums[0]
        unit_price = nums[1]
        pre = nums[2]
        if len(nums) >= 5:
            discount = nums[3]
            net = nums[4]
        else:
            discount = 0.0
            net = nums[3]
        items.append({
            "code": code,
            "description": desc,
            "unit": unit,
            "quantity": qty,
            "unit_price": unit_price,
            "pre_discount_value": pre,
            "discount": discount,
            "vat_percent": float(vm.group(1)),
            "total_value": net,
        })
    return items


def _entersoft_fill_header_from_text(text: str, data: dict) -> None:
    """Fill store/VAT/date/totals from cleaned text when DOM selectors miss."""
    lines = [l.strip() for l in text.split('\n') if l.strip()]

    def _after(label):
        for k, l in enumerate(lines):
            if l == label and k + 1 < len(lines):
                return lines[k + 1]
        return ''

    if not data.get("store_name"):
        for l in lines:
            if l and l != 'Document':
                data["store_name"] = l
                break
    if not data.get("store_vat"):
        for l in lines:
            mm = re.search(r'(?:Α\.?Φ\.?Μ\.?|ΑΦΜ)\.?:?\s*(?:EL)?(\d{9,12})', l)
            if mm:
                data["store_vat"] = re.sub(r'\D', '', mm.group(1))[:9]
                break
    if not data.get("receipt_number"):
        rn = _after('Αρ. Παραστατικού:')
        if rn:
            data["receipt_number"] = rn
    if not data.get("date"):
        dt = _after('Ημ/νία έκδοσης:')
        if dt:
            data["date"] = dt
    if not data.get("total"):
        data["total"] = parse_greek_number(_after('ΤΕΛΙΚΗ ΑΞΙΑ'))
    if not data.get("net_total"):
        data["net_total"] = parse_greek_number(_after('Καθαρή Αξία'))
    if not data.get("vat_total"):
        data["vat_total"] = parse_greek_number(_after('Φ.Π.Α'))
    if not data.get("subtotal"):
        data["subtotal"] = parse_greek_number(_after('Αξία προ έκπτωσης'))
    if not data.get("discount_total"):
        data["discount_total"] = parse_greek_number(_after('Έκπτωσεις/Κρατήσεις'))
    if not data.get("payment_method"):
        for k, l in enumerate(lines):
            if l == 'Τρόπος Πληρωμής':
                for cand in lines[k + 1:k + 4]:
                    if cand and cand != 'Ποσό Πληρωμής' and not _ENT_NUM_RE.match(cand):
                        data["payment_method"] = cand
                        break
                break


def _parse_mart_pdf_preview(text: str, source_url: str) -> Optional[dict]:
    """Handle The Mart's separate gross/net unit columns and bare VAT numbers.

    This layout is not the trailing-VAT% layout handled by the generic fallback.
    Require its issuer and column markers; never interpret another store's
    positional document with this column map.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    required = {'Περιγραφή Είδους', 'Τιμή Μον.', 'Τιμ.Μον.',
                'Σύνολα Ποσοτήτων:', 'Τελικό Πληρωτέο με ΦΠΑ:'}
    if not required.issubset(set(lines)):
        return None
    header_end = next((i for i, line in enumerate(lines)
                       if line.startswith('Στοιχεία Πελάτη')), None)
    if header_end is None:
        return None
    header = lines[:header_end]

    def after(label, scope=lines):
        for i, line in enumerate(scope[:-1]):
            if line == label:
                return scope[i + 1]
        return ''

    issuer_vat = re.sub(r'\D', '', after('Α.Φ.Μ.:', header))
    if issuer_vat != '094021972':
        return None
    # Header text wraps across multiple lines; the first long numeric code after
    # the description header starts the actual item section.
    begin = lines.index('Περιγραφή Είδους') + 1
    end = lines.index('Σύνολα Ποσοτήτων:')
    section = lines[begin:end]
    items = []
    i = 0
    while i < len(section):
        if not re.fullmatch(r'\d{6,}', section[i]):
            i += 1
            continue
        code = section[i]
        j = i + 1
        description = []
        while j < len(section) and not _ENT_NUM_RE.fullmatch(section[j]):
            # A second code before a price signals a broken row.
            if re.fullmatch(r'\d{6,}', section[j]):
                return None
            description.append(section[j])
            j += 1
        if not description or j + 6 >= len(section):
            return None
        # Discounted rows insert a trailing-minus net discount before net final.
        gross_s, net_unit_s, unit, qty_s, pre_s = section[j:j + 5]
        k = j + 5
        discount_s = None
        if section[k].endswith('-'):
            discount_s = section[k][:-1]
            if not _ENT_NUM_RE.fullmatch(discount_s):
                return None
            k += 1
        if k + 1 >= len(section):
            return None
        net_s, vat_s = section[k:k + 2]
        if not all(_ENT_NUM_RE.fullmatch(value)
                   for value in (gross_s, net_unit_s, qty_s, pre_s, net_s)):
            return None
        if not re.fullmatch(r'(?:0|6|13|24)', vat_s):
            return None
        gross_unit, qty, pre, net, vat = (
            parse_greek_number(gross_s), parse_greek_number(qty_s),
            parse_greek_number(pre_s), parse_greek_number(net_s), float(vat_s)
        )
        if qty <= 0 or pre < net or not all(
                math.isfinite(value) for value in (gross_unit, qty, pre, net)):
            return None
        if discount_s is not None:
            discount = parse_greek_number(discount_s)
            if (not math.isfinite(discount) or discount < 0
                    or abs(pre - discount - net) > 0.011):
                return None
        items.append({
            'code': code, 'description': ' '.join(description), 'unit': unit,
            'quantity': qty, 'unit_price': gross_unit,
            'pre_discount_value': pre, 'discount': round(pre - net, 2),
            'vat_percent': vat, 'total_value': round(net * (1 + vat / 100), 2),
        })
        i = k + 2

    total = parse_greek_number(after('Τελικό Πληρωτέο με ΦΠΑ:'))
    net_total = parse_greek_number(after('Σύνολο καθαρών αξιών:'))
    vat_total = parse_greek_number(after('Σύνολο αξίας ΦΠΑ:'))
    quantity_match = re.fullmatch(
        r'([\d.,]+)\s+Είδη', after('Σύνολα Ποσοτήτων:')
    )
    if not items or total <= 0 or not quantity_match:
        return None
    # Reject partial extraction rather than saving an apparently valid receipt
    # with missing products. Printed totals remain authoritative.
    if abs(sum(item['quantity'] for item in items)
           - parse_greek_number(quantity_match.group(1))) > 0.001:
        return None
    if (abs(sum(item['total_value'] for item in items) - total) > 0.02
            or abs(sum(item['pre_discount_value'] - item['discount']
                       for item in items) - net_total) > 0.02
            or abs(net_total + vat_total - total) > 0.02):
        return None
    return {
        'store_name': get_clean_store_name(issuer_vat, 'The Mart Α.Ε.'),
        'store_vat': issuer_vat, 'store_address': after('ΔΙΕΥΘ.:', header),
        'receipt_number': after('Σειρά/Αριθμός:', header),
        'date': after('Ημερομηνία/Ώρα Έκδοσης:', header),
        'payment_method': 'POS / e-POS' if 'POS / e-POS' in lines else '',
        'items': items, 'total': total, 'net_total': net_total,
        'vat_total': vat_total,
        'discount_total': round(sum(item['discount'] * (1 + item['vat_percent'] / 100)
                                    for item in items), 2),
        'subtotal': round(sum(item['pre_discount_value'] * (1 + item['vat_percent'] / 100)
                              for item in items), 2),
        'source_url': source_url, 'source_type': 'entersoft', 'provider': 'Entersoft',
    }


def parse_entersoft(html: str, source_url: str) -> dict:
    mart = _parse_mart_pdf_preview(_entersoft_clean_text(html), source_url)
    if mart is not None:
        return mart
    soup = BeautifulSoup(html, 'lxml')
    data = {
        "store_name": "",
        "store_address": "",
        "store_vat": "",
        "receipt_number": "",
        "date": "",
        "payment_method": "",
        "items": [],
        "subtotal": 0.0,
        "discount_total": 0.0,
        "total": 0.0,
        "vat_total": 0.0,
        "net_total": 0.0,
        "source_url": source_url,
        "source_type": "entersoft",
        "provider": "Entersoft"
    }
    header = (soup.find('div', class_='BoldBlueHeader fontSize12pt')
              or soup.find('div', class_='fontSize12pt BoldBlueHeader')
              or soup.find('div', class_='BoldBlueHeader'))
    if header:
        data["store_name"] = header.get_text(strip=True)

    # Fallback: try title/h1/h2 for store name
    if not data["store_name"]:
        for tag in ['title', 'h1', 'h2']:
            el = soup.find(tag)
            if el:
                t = el.get_text(strip=True)
                if t and len(t) < 80:
                    data["store_name"] = t
                    break

    for div in soup.find_all('div', class_='fontSize8pt'):
        txt = div.get_text(strip=True)
        if 'Α.Φ.Μ' in txt or 'ΑΦΜ' in txt:
            match = re.search(r'(?:Α\.?Φ\.?Μ\.?|ΑΦΜ)\.?:?\s*(?:EL)?(\d{9,12})', txt)
            if match:
                data["store_vat"] = re.sub(r'\D', '', match.group(1))[:9]
            if ',' in txt and 'Α.Φ.Μ' in txt:
                addr_part = txt.split('Α.Φ.Μ')[0].strip().rstrip(',')
                if not data["store_address"]:
                    data["store_address"] = addr_part
        elif txt.startswith('Αρ. Παραστατικού'):
            data["receipt_number"] = txt.replace('Αρ. Παραστατικού:', '').strip()
        elif txt.startswith('Ημ/νία έκδοσης'):
            data["date"] = txt.replace('Ημ/νία έκδοσης:', '').strip()

    # Fallback VAT scan: search ALL elements if not found in fontSize8pt divs
    if not data["store_vat"]:
        full_text = soup.get_text(separator=' ')
        vat_match = re.search(r'(?:Α\.?Φ\.?Μ\.?|ΑΦΜ)\.?:?\s*(?:EL)?(\d{9,12})', full_text)
        if vat_match:
            data["store_vat"] = re.sub(r'\D', '', vat_match.group(1))[:9]
            logger.info(f"[parse_entersoft] VAT found via full-page fallback: {data['store_vat']}")

    # Fallback receipt number / date: scan ALL divs if missing
    if not data["receipt_number"] or not data["date"]:
        for el in soup.find_all(['div', 'span', 'td', 'p']):
            txt = el.get_text(strip=True)
            if not data["receipt_number"] and txt.startswith('Αρ. Παραστατικού'):
                data["receipt_number"] = txt.replace('Αρ. Παραστατικού:', '').strip()
            if not data["date"] and txt.startswith('Ημ/νία έκδοσης'):
                data["date"] = txt.replace('Ημ/νία έκδοσης:', '').strip()

    # Try address from a specific div
    addr_divs = soup.find_all('div', class_='fontSize8pt')
    for d in addr_divs:
        t = d.get_text(strip=True)
        if t and not t.startswith('Α.Φ.Μ') and not t.startswith('Αρ.') and not t.startswith('Ημ/') and not t.startswith('Email') and not t.startswith('Πάροχος') and not t.startswith('Url') and not t.startswith('Άδεια') and not t.startswith('UID') and not t.startswith('M.AR') and not t.startswith('Auth') and t and ',' in t and any(c.isdigit() for c in t):
            if not data["store_address"] or len(t) < len(data["store_address"]):
                data["store_address"] = t
                break

    # Payment
    for div in soup.find_all('div', class_='fontSize8pt'):
        txt = div.get_text(strip=True)
        if txt in ['POS / e-POS', 'Μετρητά', 'Κάρτα']:
            data["payment_method"] = txt
            break

    table = soup.find('table', class_='table')
    if table:
        rows = table.find('tbody')
        if rows:
            for row in rows.find_all('tr'):
                cells = row.find_all('td')
                if len(cells) >= 9:
                    _qty = parse_greek_number(cells[3].get_text(strip=True)) or 1.0
                    _pre_disc = parse_greek_number(cells[5].get_text(strip=True))
                    # cells[4] = Τιμή τεμαχίου (unit price); cells[5] = Αξία προ έκπτ. (total pre-discount)
                    _unit_price_raw = parse_greek_number(cells[4].get_text(strip=True))
                    _unit_price = _unit_price_raw if _unit_price_raw > 0 else round(_pre_disc / _qty, 5)
                    item = {
                        "code": cells[0].get_text(strip=True),
                        "description": cells[1].get_text(strip=True),
                        "unit": cells[2].get_text(strip=True),
                        "quantity": _qty,
                        "unit_price": _unit_price,
                        "pre_discount_value": _pre_disc,
                        "discount": parse_greek_number(cells[6].get_text(strip=True)),
                        "vat_percent": parse_greek_number(cells[7].get_text(strip=True).replace('%', '')),
                        "total_value": parse_greek_number(cells[8].get_text(strip=True)),
                    }
                    data["items"].append(item)

    # Totals
    for div in soup.find_all('div', class_='fontSize8pt'):
        txt = div.get_text(strip=True)
        if 'Αξία προ έκπτωσης' in txt:
            sibling = div.find_next_sibling('div')
            if sibling:
                data["subtotal"] = parse_greek_number(sibling.get_text(strip=True))
        elif txt.strip() == 'Έκπτωση':
            sibling = div.find_next_sibling('div')
            if sibling:
                data["discount_total"] = parse_greek_number(sibling.get_text(strip=True))

    for div in soup.find_all('div', class_='backgrey'):
        txt = div.get_text(strip=True)
        if 'EUR' in txt and any(c.isdigit() for c in txt):
            val = parse_greek_number(txt)
            if val > 0:
                data["total"] = val
                break

    # Try ΤΕΛΙΚΗ ΑΞΙΑ
    for div in soup.find_all('div'):
        txt = div.get_text(strip=True)
        if 'ΤΕΛΙΚΗ ΑΞΙΑ' in txt or 'ΤΕΛΙΚΗ' in txt:
            next_div = div.find_next_sibling('div')
            if next_div:
                val = parse_greek_number(next_div.get_text(strip=True))
                if val > 0:
                    data["total"] = val

    for div in soup.find_all('div', class_='fontSize6pt'):
        txt = div.get_text(strip=True)
        if 'Καθαρή Αξία' in txt:
            sibling = div.find_next_sibling('div')
            if sibling:
                data["net_total"] = parse_greek_number(sibling.get_text(strip=True))
        elif 'Φ.Π.Α' in txt and 'ΑΝΑΛΥΣΗ' not in txt:
            sibling = div.find_next_sibling('div')
            if sibling:
                data["vat_total"] = parse_greek_number(sibling.get_text(strip=True))

    # Fallback: newer e-invoicing.gr receipts render as positional PDF-preview
    # XHTML (no <tbody>/.table/.fontSize8pt). Extract products from cleaned text.
    if not data["items"]:
        _ent_txt = _entersoft_clean_text(html)
        _ent_items = _parse_entersoft_items_from_text(_ent_txt)
        if _ent_items:
            logger.info(f"[parse_entersoft] DOM selectors found 0 items; text fallback extracted {len(_ent_items)}")
            data["items"] = _ent_items
            _entersoft_fill_header_from_text(_ent_txt, data)

    if not data["total"] and data["items"]:
        data["total"] = sum(i["total_value"] for i in data["items"])

    data["store_vat"] = resolve_store_vat(soup.get_text(separator=' ', strip=True), data["store_vat"])
    # Use clean store name (VAT mapping or keyword detection)
    data["store_name"] = get_clean_store_name(data["store_vat"], data["store_name"])

    # Sklavenitis, Masoutis, Jumbo: receipt shows unit_price WITHOUT VAT — add VAT
    _NET_UNIT_STORES_ENTERSOFT = {"ΣΚΛΑΒΕΝΙΤΗΣ", "ΜΑΣΟΥΤΗΣ", "JUMBO"}
    if data["store_name"] in _NET_UNIT_STORES_ENTERSOFT:
        for _item in data["items"]:
            _vat = _item.get("vat_percent", 0.0)
            _up = _item.get("unit_price", 0.0)
            if _vat > 0 and _up > 0:
                _item["unit_price"] = round(_up * (1.0 + _vat / 100.0), 5)

    return data


def extract_impact_vat_from_url(source_url: str) -> str:
    """Extract Impact's issuer VAT only from its public receipt URL format."""
    parsed = urlparse(source_url or "")
    host = (parsed.hostname or "").lower()
    if host not in {"einvoice.impact.gr", "www.einvoice.impact.gr"}:
        return ""
    match = re.fullmatch(
        r"/p/EL([0-9]{9})/[^/]+/[^/]+/?",
        parsed.path or "",
        re.IGNORECASE,
    )
    return match.group(1) if match else ""


def extract_s1ecos_vat_from_url(source_url: str) -> str:
    """Extract issuer VAT from the two public S1 eInvoice URL formats."""
    parsed = urlparse(source_url or "")
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if host == "einvoice-portal.s1ecos.gr":
        match = re.fullmatch(r"/v/EL([0-9]{9})-[A-Za-z0-9-]+/?", path, re.IGNORECASE)
    elif host == "einvoice.s1ecos.gr":
        match = re.fullmatch(r"/p/EL([0-9]{9})/[^/]+/[^/]+/?", path, re.IGNORECASE)
    else:
        return ""
    return match.group(1) if match else ""


def parse_impact(html: str, source_url: str) -> dict:
    soup = BeautifulSoup(html, 'lxml')
    source_host = (urlparse(source_url or "").hostname or "").lower()
    is_s1ecos_receipt = source_host in {"einvoice-portal.s1ecos.gr", "einvoice.s1ecos.gr"}
    data = {
        "store_name": "",
        "store_address": "",
        "store_vat": "",
        "receipt_number": "",
        "date": "",
        "payment_method": "",
        "items": [],
        "subtotal": 0.0,
        "discount_total": 0.0,
        "total": 0.0,
        "vat_total": 0.0,
        "net_total": 0.0,
        "source_url": source_url,
        "source_type": "impact",
        "provider": "S1 eInvoice" if is_s1ecos_receipt else "Impact/Entersoft One"
    }

    # Store name from issuer
    for span in soup.find_all('span', class_='value'):
        parent = span.find_parent('span', class_='field')
        if parent and 'field-IssuerName' in parent.get('class', []):
            data["store_name"] = span.get_text(strip=True)
        elif parent and 'field-IssuerVATNumber' in parent.get('class', []):
            data["store_vat"] = span.get_text(strip=True)

    # Current Impact and S1 pages expose the issuer in field-Vat.
    raw_vat = (data.get("store_vat") or "").strip()
    vat_match = re.fullmatch(r"(?:EL\s*)?([0-9]{9})", raw_vat, re.IGNORECASE)
    if not vat_match:
        issuer_vat = soup.select_one(
            "#invoiceHeader .company-info .field-Vat .value"
        )
        issuer_vat_text = issuer_vat.get_text(strip=True) if issuer_vat else ""
        vat_match = re.fullmatch(
            r"(?:EL\s*)?([0-9]{9})", issuer_vat_text, re.IGNORECASE
        )
    if vat_match:
        data["store_vat"] = vat_match.group(1)
    else:
        data["store_vat"] = (
            extract_impact_vat_from_url(source_url)
            or extract_s1ecos_vat_from_url(source_url)
        )

    # If no issuer name, try other patterns
    if not data["store_name"]:
        for span in soup.find_all('span', class_='field'):
            classes = span.get('class', [])
            if 'field-RegisteredName' in classes:
                val = span.find('span', class_='value')
                if val:
                    name = val.get_text(strip=True)
                    if name and name != 'Πελάτης Λιανικής':
                        data["store_name"] = name

    # Receipt number
    for span in soup.find_all('span', class_='field'):
        classes = span.get('class', [])
        if 'field-IssuerFormatedInvoiceSeriesNumber' in classes:
            val = span.find('span', class_='value')
            if val:
                data["receipt_number"] = val.get_text(strip=True)
        elif 'field-DateIssued' in classes:
            val = span.find('span', class_='value')
            if val:
                data["date"] = val.get_text(strip=True)

    # Items from table
    table = soup.find('table', class_='table')
    if table:
        tbody = table.find('tbody')
        if tbody:
            for row in tbody.find_all('tr'):
                cells = row.find_all('td')
                if len(cells) >= 7:
                    code_val = ""
                    desc_val = ""
                    qty_val = 0.0
                    unit_val = ""
                    price_val = 0.0
                    discount_val = 0.0
                    net_val = 0.0
                    vat_cat = 0.0
                    vat_total = 0.0
                    total_val = 0.0
                    discount_percent = 0.0

                    for cell in cells:
                        header = cell.get('data-header', '')
                        discount_header = header.lower().replace('έ', 'ε')
                        val_span = cell.find('span', class_='value')
                        val_text = val_span.get_text(strip=True) if val_span else cell.get_text(strip=True)

                        if 'Κωδικός' in header:
                            code_val = val_text
                        elif 'Περιγραφή' in header:
                            desc_val = val_text
                        elif 'Ποσότητα' in header:
                            qty_val = parse_greek_number(val_text)
                        elif 'M.M.' in header or 'Μ.Μ.' in header:
                            unit_val = val_text
                        elif 'Τιμή' in header:
                            price_val = parse_greek_number(val_text)
                        elif 'εκπτ' in discount_header and '%' in discount_header:
                            discount_percent = parse_greek_number(val_text)
                        elif 'εκπτ' in discount_header:
                            discount_val = parse_greek_number(val_text)
                        elif 'Καθαρή' in header:
                            net_val = parse_greek_number(val_text)
                        elif 'Κατηγορία' in header and 'Φ.Π.Α' in header:
                            vat_cat = parse_greek_number(val_text)
                        elif 'Σύνολο Φ.Π.Α' in header:
                            vat_total = parse_greek_number(val_text)
                        elif 'Τελικό' in header:
                            total_val = parse_greek_number(val_text)

                    if desc_val:
                        vat_rates = {1: 24, 2: 13, 3: 6, 4: 17, 5: 9}
                        vat_pct = (
                            float(vat_cat)
                            if vat_cat in {0, 6, 9, 13, 17, 24}
                            else vat_rates.get(int(vat_cat), 0)
                        )
                        pre_discount_value = net_val + vat_total if net_val else total_val
                        if discount_percent > 0 and net_val > 0:
                            if price_val > 0 and qty_val > 0 and vat_pct > 0:
                                pre_discount_value = round(
                                    price_val * qty_val / (1 + vat_pct / 100), 2
                                )
                            elif discount_percent < 100:
                                pre_discount_value = round(
                                    net_val / (1 - discount_percent / 100), 2
                                )
                            discount_val = max(
                                0.0, round(pre_discount_value - net_val, 2)
                            )
                        item = {
                            "code": code_val,
                            "description": desc_val,
                            "unit": unit_val,
                            "quantity": qty_val if qty_val else 1.0,
                            "unit_price": price_val,
                            "pre_discount_value": pre_discount_value,
                            "discount": discount_val,
                            "vat_percent": float(vat_pct),
                            "total_value": total_val,
                        }
                        data["items"].append(item)

    if data["items"]:
        data["total"] = sum(i["total_value"] for i in data["items"])
        # Calculate net_total properly (don't multiply by 100)
        net_sum = 0.0
        for i in data["items"]:
            pre_disc = i.get("pre_discount_value", 0) or 0
            disc = i.get("discount", 0) or 0
            if isinstance(pre_disc, str):
                pre_disc = parse_greek_number(pre_disc)
            if isinstance(disc, str):
                disc = parse_greek_number(disc)
            net_sum += (pre_disc - disc)
        data["net_total"] = round(net_sum, 2)

        if is_s1ecos_receipt:
            # S1 product rows show percentages and VAT amounts that do not
            # reconcile after discounts; invoice summary values are authoritative.
            for selector, key in (
                (".field-TotalNetAmount .value", "net_total"),
                (".field-TotalVATAmount .value", "vat_total"),
                (".field-TotalGrossValue .value", "total"),
            ):
                node = soup.select_one(selector)
                if node:
                    data[key] = parse_greek_number(node.get_text(strip=True))
            data["subtotal"] = round(
                sum(item["pre_discount_value"] * (1 + item["vat_percent"] / 100)
                    for item in data["items"]), 2
            )
            data["discount_total"] = round(
                max(0, data["subtotal"] - data["total"]), 2
            )

    data["store_vat"] = resolve_store_vat(soup.get_text(separator=' ', strip=True), data["store_vat"])
    # Use clean store name (VAT mapping or keyword detection)
    data["store_name"] = get_clean_store_name(data["store_vat"], data["store_name"])

    # Lidl: for packaged products (qty>1) the parser reads the line-total as unit_price
    # Fix: recalculate unit_price = total_value / quantity
    if data["store_name"] == "LIDL":
        for _item in data["items"]:
            _qty = _item.get("quantity", 1.0)
            _total = _item.get("total_value", 0.0)
            _up = _item.get("unit_price", 0.0)
            if _qty > 1.0 and abs(_up - _total) < 0.01:
                _item["unit_price"] = round(_total / _qty, 5)

    # Jumbo (if using Impact/Entersoft-One parser): unit_price is net (without VAT) — add VAT
    if data["store_name"] == "JUMBO":
        for _item in data["items"]:
            _vat = _item.get("vat_percent", 0.0)
            _up = _item.get("unit_price", 0.0)
            if _vat > 0 and _up > 0:
                _item["unit_price"] = round(_up * (1.0 + _vat / 100.0), 5)

    return data


def parse_mydata_xml(xml_content: str) -> dict:
    data = {
        "store_name": "",
        "store_address": "",
        "store_vat": "",
        "receipt_number": "",
        "date": "",
        "payment_method": "",
        "items": [],
        "subtotal": 0.0,
        "discount_total": 0.0,
        "total": 0.0,
        "vat_total": 0.0,
        "net_total": 0.0,
        "source_url": "",
        "source_type": "xml",
        "provider": "Epsilon Digital (myData XML)"
    }

    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError:
        raise HTTPException(status_code=400, detail="Invalid XML format")

    ns = {}
    for event, elem in ET.iterparse(__import__('io').StringIO(xml_content), events=['start-ns']):
        ns[elem[0]] = elem[1]

    def find_text(element, paths):
        for path in paths:
            found = element.find(path, ns) if ns else element.find(path)
            if found is not None and found.text:
                return found.text.strip()
        return ""

    # Try common myData XML structures
    issuer = root.find('.//{*}issuer') or root.find('.//issuer')
    if issuer is not None:
        data["store_vat"] = find_text(issuer, ['{*}vatNumber', 'vatNumber', '{*}afm', 'afm'])
        data["store_name"] = find_text(issuer, ['{*}name', 'name', '{*}registeredName', 'registeredName'])

    header = root.find('.//{*}invoiceHeader') or root.find('.//invoiceHeader')
    if header is not None:
        data["receipt_number"] = find_text(header, ['{*}invoiceSerialNumber', 'invoiceSerialNumber', '{*}aa', 'aa'])
        data["date"] = find_text(header, ['{*}issueDate', 'issueDate'])

    for detail in root.findall('.//{*}invoiceDetails') or root.findall('.//invoiceDetails') or root.findall('.//{*}InvoiceLine') or root.findall('.//InvoiceLine'):
        desc = find_text(detail, ['{*}itemDescr', 'itemDescr', '{*}description', 'description', '{*}name', 'name'])
        if not desc:
            continue
        qty_text = find_text(detail, ['{*}quantity', 'quantity'])
        net_text = find_text(detail, ['{*}netValue', 'netValue'])
        vat_text = find_text(detail, ['{*}vatAmount', 'vatAmount'])
        code_text = find_text(detail, ['{*}itemCode', 'itemCode', '{*}code', 'code'])

        qty = float(qty_text.replace(',', '.')) if qty_text else 1.0
        net_val = float(net_text.replace(',', '.')) if net_text else 0.0
        vat_val = float(vat_text.replace(',', '.')) if vat_text else 0.0
        total = net_val + vat_val

        item = {
            "code": code_text,
            "description": desc,
            "unit": find_text(detail, ['{*}measurementUnit', 'measurementUnit']) or "ΤΕΜ",
            "quantity": qty,
            "unit_price": round(net_val / qty, 5) if qty else net_val,
            "pre_discount_value": net_val,
            "discount": 0.0,
            "vat_percent": round((vat_val / net_val) * 100, 0) if net_val else 0.0,
            "total_value": total,
        }
        data["items"].append(item)

    # AB Vasilopoulos, Market In, Egnatia, Kretikos:
    # XML netValue is WITHOUT VAT — correct unit_price to include VAT = total_value / qty
    _AB_GROUP_VATS = {"094025817", "998771189", "094357707", "094247924"}
    if data.get("store_vat") in _AB_GROUP_VATS:
        for _item in data["items"]:
            _qty = _item.get("quantity", 1.0)
            _total = _item.get("total_value", 0.0)
            _item["unit_price"] = round(_total / _qty, 5) if _qty else _total

    if data["items"]:
        data["total"] = round(sum(i["total_value"] for i in data["items"]), 2)
        data["net_total"] = round(sum(i["pre_discount_value"] for i in data["items"]), 2)
        data["vat_total"] = round(data["total"] - data["net_total"], 2)

    summary = root.find('.//{*}invoiceSummary') or root.find('.//invoiceSummary')
    if summary is not None:
        t = find_text(summary, ['{*}totalGrossValue', 'totalGrossValue'])
        if t:
            data["total"] = float(t.replace(',', '.'))
        n = find_text(summary, ['{*}totalNetValue', 'totalNetValue'])
        if n:
            data["net_total"] = float(n.replace(',', '.'))
        v = find_text(summary, ['{*}totalVatAmount', 'totalVatAmount'])
        if v:
            data["vat_total"] = float(v.replace(',', '.'))

    data["store_name"] = get_clean_store_name(data["store_vat"], data["store_name"])
    return data



def parse_aade_receipt(html: str, source_url: str) -> dict:
    """Parse the public AADE cash-register receipt verification page.

    AADE's q1.php page exposes the receipt metadata as label/value rows in an
    ``info`` table.  It does not expose supermarket line items, so this parser
    intentionally imports the receipt-level fields that are available there.
    """
    import unicodedata

    soup = BeautifulSoup(html, 'lxml')
    data = {
        "store_name": "",
        "store_address": "",
        "store_vat": "",
        "receipt_number": "",
        "date": "",
        "payment_method": "",
        "items": [],
        "subtotal": 0.0,
        "discount_total": 0.0,
        "total": 0.0,
        "vat_total": 0.0,
        "net_total": 0.0,
        "source_url": source_url,
        "source_type": "aade",
        "provider": "AADE",
    }

    # The public page has both full receipt tables and restricted FIM tables
    # for receipts which have not been transmitted yet. Match field labels,
    # never positional cells or unrelated numbers (recipient VAT, FIM, etc.).
    info_tables = soup.select('table.info') or soup.find_all('table')
    for info_table in info_tables:
        for row in info_table.find_all('tr'):
            cells = row.find_all(['td', 'th'])
            if len(cells) < 2:
                continue
            label = ' '.join(cells[0].stripped_strings)
            value = ' '.join(cells[1].stripped_strings)
            normalized = ''.join(
                char for char in unicodedata.normalize('NFD', label.casefold())
                if unicodedata.category(char) != 'Mn'
            )
            normalized = re.sub(r'\s+', ' ', normalized.replace('.', '')).strip(' :')

            if normalized == 'συνολικη αξια':
                data["total"] = parse_greek_number(value)
            elif normalized == 'αφμ εκδοτη':
                vat_match = re.fullmatch(r'(?:EL\s*)?([0-9]{9})', value.strip(), re.IGNORECASE)
                if vat_match:
                    data["store_vat"] = vat_match.group(1)
            elif normalized == 'επωνυμια':
                data["store_name"] = value.strip()
            elif normalized == 'διευθυνση':
                data["store_address"] = value.strip()
            elif normalized == 'ημερομηνια, ωρα':
                data["date"] = value.strip()
            elif normalized == 'αριθμος παραστατικου':
                data["receipt_number"] = value.strip()
            elif normalized == 'ποσο πληρωμης με καρτα':
                data["payment_method"] = 'Κάρτα'

    # On the restricted page the issuer VAT is not a table row. AADE instead
    # identifies the registered FIM owner in a specific warning. Do not infer
    # VAT from SIG, arbitrary nine-digit numbers, or the recipient's VAT.
    if not data["store_vat"]:
        warning_text = ' '.join(
            node.get_text(' ', strip=True)
            for node in soup.select('.callout.warning, .callout.box-warning')
        )
        vat_match = re.search(
            r'δηλωμένη\s+στον\s+ΑΦΜ\s*[:：]?\s*([0-9]{9})(?![0-9])',
            warning_text,
            re.IGNORECASE,
        )
        if vat_match:
            data["store_vat"] = vat_match.group(1)

    # Defensive fallback for small AADE markup changes that remove the info
    # table while retaining the human-readable receipt summary.
    if not data["total"]:
        summary = soup.find('p', class_='receipt')
        summary_text = summary.get_text(' ', strip=True) if summary else ''
        match = re.search(r'Συνολικού ποσού\s*([\d.,]+)', summary_text, re.IGNORECASE)
        if match:
            data["total"] = parse_greek_number(match.group(1))

    return data


def parse_eskap_receipt(html: str, source_url: str) -> dict:
    """Parse the public ESKAP invoice page and its item table."""
    import unicodedata

    soup = BeautifulSoup(html, 'lxml')
    data = {
        "store_name": "",
        "store_address": "",
        "store_vat": "",
        "receipt_number": "",
        "date": "",
        "payment_method": "",
        "items": [],
        "subtotal": 0.0,
        "discount_total": 0.0,
        "total": 0.0,
        "vat_total": 0.0,
        "net_total": 0.0,
        "source_url": source_url,
        "source_type": "eskap",
        "provider": "ESKAP",
    }

    def normalize_label(value: str) -> str:
        folded = ''.join(
            char for char in unicodedata.normalize('NFD', value.lower())
            if unicodedata.category(char) != 'Mn'
        ).replace('ς', 'σ')
        return re.sub(r'[^a-z0-9α-ω]+', ' ', folded).strip()

    # Keep issuer fields scoped to the issuer section: the page also has a
    # customer ΑΦΜ, which must never be mistaken for the store's ΑΦΜ.
    issuer = soup.select_one('.issuer-details')
    if issuer:
        issuer_rows = issuer.select('ul.list-unstyled > li')
        for row in issuer_rows:
            spans = row.find_all('span', recursive=False)
            if len(spans) >= 2:
                label = normalize_label(spans[0].get_text(' ', strip=True))
                value = spans[1].get_text(' ', strip=True)
                if label == 'α φ μ' or label == 'αφμ':
                    vat_match = re.fullmatch(r'(?:EL|GR)?\s*([0-9]{9})', value, re.IGNORECASE)
                    if vat_match:
                        data["store_vat"] = vat_match.group(1)

        name_row = issuer.select_one('ul.list-unstyled > li.fw-semibold')
        if name_row:
            data["store_name"] = name_row.get_text(' ', strip=True)
        plain_details = [
            row.get_text(' ', strip=True)
            for row in issuer_rows
            if row.get('class') and 'fw-light' in row.get('class', [])
            and not row.find_all('span', recursive=False)
        ]
        if plain_details:
            data["store_address"] = plain_details[-1]

    # ESKAP renders labeled fields as adjacent "labels" and "values" lists.
    labeled_values = {}
    for label_list in soup.select('ul.labels'):
        value_list = label_list.find_next_sibling('ul', class_='values')
        if not value_list:
            continue
        labels = [item.get_text(' ', strip=True) for item in label_list.find_all('li', recursive=False)]
        values = [item.get_text(' ', strip=True) for item in value_list.find_all('li', recursive=False)]
        for label, value in zip(labels, values):
            labeled_values[normalize_label(label)] = value

    # The totals section uses two adjacent unclassified lists instead.
    for label_list in soup.find_all('ul'):
        labels = [item.get_text(' ', strip=True) for item in label_list.find_all('li', recursive=False)]
        if not labels or not all(label.endswith(':') for label in labels):
            continue
        value_list = label_list.find_next_sibling('ul')
        if not value_list:
            continue
        values = [item.get_text(' ', strip=True) for item in value_list.find_all('li', recursive=False)]
        for label, value in zip(labels, values):
            labeled_values[normalize_label(label)] = value

    issue_date = labeled_values.get(normalize_label('ημερομηνια εκδοσης'), '')
    date_match = re.search(r'(?<!\d)(\d{1,2})/(\d{1,2})/(\d{4})(?!\d)', issue_date)
    if date_match:
        day, month, year = date_match.groups()
        data["date"] = f"{year}-{int(month):02d}-{int(day):02d}"
    else:
        iso_date_match = re.search(r'(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)', issue_date)
        if iso_date_match:
            data["date"] = iso_date_match.group(1)

    series = labeled_values.get('σειρα παραστατικου', '').strip()
    number = labeled_values.get('α α παραστατικου', '').strip()
    data["receipt_number"] = ' '.join(part for part in (series, number) if part)

    data["payment_method"] = ''
    for row in soup.find_all('tr'):
        cells = row.find_all(['td', 'th'], recursive=False)
        if len(cells) >= 2 and normalize_label(cells[0].get_text(' ', strip=True)) == normalize_label('τροπος πληρωμης'):
            data["payment_method"] = cells[1].get_text(' ', strip=True)
            break

    data["net_total"] = parse_greek_number(labeled_values.get('καθαρη αξια', ''))
    data["subtotal"] = data["net_total"]
    data["vat_total"] = parse_greek_number(
        labeled_values.get('αξια φπα', '') or labeled_values.get('αξια φ π α', '')
    )
    data["total"] = (
        parse_greek_number(labeled_values.get('πληρωτεο', ''))
        or parse_greek_number(labeled_values.get('συνολικη αξια', ''))
    )

    product_table = soup.select_one('table.table-striped')
    if product_table:
        header_row = product_table.find('thead')
        header_cells = header_row.find_all(['th', 'td'], recursive=True) if header_row else []
        if not header_cells:
            first_row = product_table.find('tr')
            header_cells = first_row.find_all(['th', 'td'], recursive=False) if first_row else []
        headers = [normalize_label(cell.get_text(' ', strip=True)) for cell in header_cells]

        def column(*labels):
            normalized_labels = {normalize_label(label) for label in labels}
            return next((index for index, header in enumerate(headers) if header in normalized_labels), None)

        code_col = column('κωδικος')
        description_col = column('περιγραφη')
        unit_col = column('μ μ', 'μονάδα', 'μοναδα')
        quantity_col = column('ποσοτητα')
        unit_price_col = column('τιμη μοναδος')
        net_col = column('καθαρη αξια')
        vat_percent_col = column('φ πα', 'φ π α', 'φπα')
        total_col = column('συνολικη αξια')
        discount_col = column('αξια εκπτωσης')

        body = product_table.find('tbody') or product_table
        for row in body.find_all('tr'):
            cells = row.find_all('td', recursive=False)
            if len(cells) != len(headers):
                continue

            def cell_text(index, default=''):
                return cells[index].get_text(' ', strip=True) if index is not None and index < len(cells) else default

            description = cell_text(description_col)
            quantity = parse_greek_number(cell_text(quantity_col))
            total_value = parse_greek_number(cell_text(total_col))
            if not description or quantity <= 0 or total_value <= 0:
                continue

            vat_text = cell_text(vat_percent_col).replace('%', '').strip()
            item = {
                "code": cell_text(code_col),
                "description": description,
                "unit": cell_text(unit_col),
                "quantity": quantity,
                "unit_price": parse_greek_number(cell_text(unit_price_col)),
                "pre_discount_value": parse_greek_number(cell_text(net_col)),
                "discount": parse_greek_number(cell_text(discount_col)),
                "vat_percent": parse_greek_number(vat_text),
                "total_value": total_value,
            }
            data["discount_total"] += item["discount"]
            data["items"].append(item)

    return data


def detect_provider(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or '').lower()
    path = (parsed.path or '').lower()
    if host in {'aade.gr', 'www.aade.gr', 'www1.aade.gr', 'www1.gsis.gr'} and path.startswith('/tameiakes/myweb/'):
        return 'aade'
    if host in {'eskap.gr', 'www.eskap.gr'} and re.fullmatch(
        r'/invoice/[a-z0-9_-]{8,128}/?', parsed.path or '', re.IGNORECASE
    ):
        return 'eskap'
    if host == 'einvoice-portal.s1ecos.gr' and re.fullmatch(
        r'/v/el[0-9]{9}-[a-z0-9-]+/?', path, re.IGNORECASE
    ):
        return 'impact'
    if host == 'einvoice.s1ecos.gr' and re.fullmatch(
        r'/p/el[0-9]{9}/[^/]+/[^/]+/?', path, re.IGNORECASE
    ):
        return 'impact'
    if host in {'iview.gr', 'www.iview.gr'} and re.fullmatch(
        r'/el[0-9]{9}-[a-z0-9-]+', path, re.IGNORECASE
    ):
        return 'iview'
    if 'e-invoicing.gr' in url or 'entersoftone.gr' in url:
        # /edocuments/ViewInvoice/ URLs are PEPPOL format (confirmed from HTML structure)
        if 'ct=PEPPOL' in url or 'contentType=PEPPOL' in url or '/edocuments/ViewInvoice/' in url or '/edocuments/viewinvoice/' in url.lower():
            return 'peppol'
        return 'entersoft'
    elif 'einvoice.impact.gr' in url:
        return 'impact'
    elif 'epsilondigital' in url or 'epsilonnet.gr' in url:
        return 'epsilon_digital'
    return 'unknown'


def parse_iview_receipt(html: str, xml_content: str, source_url: str) -> dict:
    """Parse iView/Oxygen public receipt pages using their myDATA XML export."""
    data = parse_mydata_xml(xml_content)
    soup = BeautifulSoup(html, 'lxml')

    name_node = soup.find(id='company_name')
    vat_node = soup.find(id='company_afm')
    store_name = name_node.get_text(' ', strip=True) if name_node else ''
    page_vat = re.sub(r'\D', '', vat_node.get_text(' ', strip=True)) if vat_node else ''
    xml_vat = re.sub(r'\D', '', data.get('store_vat', '') or '')

    if page_vat and xml_vat and page_vat != xml_vat:
        raise HTTPException(status_code=422, detail="Issuer VAT in iView page and XML does not match")
    if not xml_vat:
        xml_vat = page_vat

    # The public HTML provides the legal issuer name; the XML is authoritative
    # for date, receipt lines, VAT and gross totals.
    data.update({
        "store_name": store_name,
        "store_vat": xml_vat,
        "source_url": source_url,
        "source_type": "iview",
        "provider": "iView (Oxygen / myDATA)",
    })
    data["store_name"] = get_clean_store_name(data["store_vat"], data["store_name"])

    try:
        xml_root = ET.fromstring(xml_content)
        header = xml_root.find('.//{*}invoiceHeader')
        if header is not None:
            series = header.findtext('{*}series', default='').strip()
            number = header.findtext('{*}aa', default='').strip()
            if series and number:
                data["receipt_number"] = f"{series} {number}"
    except ET.ParseError:
        # parse_mydata_xml already raises for malformed XML; this is defensive.
        pass

    return data


async def fetch_iview_invoice(url: str) -> dict:
    """Fetch the public iView page and its same-origin myDATA XML export."""
    parsed = urlparse(url)
    host = (parsed.hostname or '').lower()
    if host not in {'iview.gr', 'www.iview.gr'} or not re.fullmatch(
        r'/EL[0-9]{9}-[A-Za-z0-9-]+', parsed.path or '', re.IGNORECASE
    ):
        raise HTTPException(status_code=400, detail="Invalid iView receipt URL")

    xml_url = parsed._replace(
        path=parsed.path.rstrip('/') + '/xml',
        params='',
        query='',
        fragment='',
    ).geturl()
    html = await fetch_html(url)
    xml_content = await fetch_html(xml_url)
    return parse_iview_receipt(html, xml_content, url)


def parse_peppol_xml(xml_content: str, source_url: str) -> dict:
    """Parse PEPPOL UBL Invoice XML format (used by e-invoicing.gr for some receipts)."""
    data = {
        "store_name": "",
        "store_address": "",
        "store_vat": "",
        "receipt_number": "",
        "date": "",
        "payment_method": "",
        "items": [],
        "subtotal": 0.0,
        "discount_total": 0.0,
        "total": 0.0,
        "vat_total": 0.0,
        "net_total": 0.0,
        "source_url": source_url,
        "source_type": "peppol",
        "provider": "PEPPOL (e-invoicing.gr)"
    }
    
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError as e:
        logger.error(f"PEPPOL XML parse error: {e}")
        raise HTTPException(status_code=400, detail="Invalid PEPPOL XML format")
    
    # Define namespaces for PEPPOL UBL format
    namespaces = {
        'inv': 'urn:oasis:names:specification:ubl:schema:xsd:Invoice-2',
        'cbc': 'urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2',
        'cac': 'urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2',
    }
    
    # Try to find the Invoice element
    invoice = root.find('.//inv:Invoice', namespaces) or root.find('.//{urn:oasis:names:specification:ubl:schema:xsd:Invoice-2}Invoice')
    if invoice is None:
        # Maybe the root is the Invoice itself
        if 'Invoice' in root.tag:
            invoice = root
        else:
            logger.warning("Could not find Invoice element in PEPPOL XML")
            invoice = root
    
    # Extract basic info
    # Invoice ID format: VAT|DATE|SERIES|TYPE|CATEGORY|NUMBER
    id_elem = invoice.find('.//cbc:ID', namespaces) or invoice.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}ID')
    if id_elem is not None and id_elem.text:
        id_parts = id_elem.text.split('|')
        if len(id_parts) >= 6:
            data["store_vat"] = id_parts[0]
            data["receipt_number"] = id_parts[5] if len(id_parts) > 5 else id_parts[-1]
    
    # Issue Date
    date_elem = invoice.find('.//cbc:IssueDate', namespaces) or invoice.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}IssueDate')
    if date_elem is not None and date_elem.text:
        data["date"] = date_elem.text
    
    # Supplier/Issuer info
    supplier = invoice.find('.//cac:AccountingSupplierParty', namespaces) or invoice.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}AccountingSupplierParty')
    if supplier is not None:
        party = supplier.find('.//cac:Party', namespaces) or supplier.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}Party')
        if party is not None:
            # Party Name
            name_elem = party.find('.//cbc:Name', namespaces) or party.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}Name')
            if name_elem is not None and name_elem.text:
                data["store_name"] = name_elem.text
            
            # VAT from PartyTaxScheme
            vat_elem = party.find('.//cbc:CompanyID', namespaces) or party.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}CompanyID')
            if vat_elem is not None and vat_elem.text:
                vat_text = vat_elem.text.replace('EL', '').replace('GR', '').strip()
                if vat_text.isdigit():
                    data["store_vat"] = vat_text
            
            # Address
            address = party.find('.//cac:PostalAddress', namespaces) or party.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}PostalAddress')
            if address is not None:
                street = address.find('.//cbc:StreetName', namespaces) or address.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}StreetName')
                city = address.find('.//cbc:CityName', namespaces) or address.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}CityName')
                postal = address.find('.//cbc:PostalZone', namespaces) or address.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}PostalZone')
                addr_parts = []
                if street is not None and street.text:
                    addr_parts.append(street.text)
                if postal is not None and postal.text:
                    addr_parts.append(postal.text)
                if city is not None and city.text:
                    addr_parts.append(city.text)
                data["store_address"] = ", ".join(addr_parts)
    
    # Invoice Lines
    for line in invoice.findall('.//cac:InvoiceLine', namespaces) or invoice.findall('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}InvoiceLine'):
        item_data = {
            "code": "",
            "description": "",
            "unit": "ΤΕΜ",
            "quantity": 1.0,
            "unit_price": 0.0,
            "pre_discount_value": 0.0,
            "discount": 0.0,
            "vat_percent": 0.0,
            "total_value": 0.0,
        }
        
        # Item ID (code)
        item_id = line.find('.//cbc:ID', namespaces) or line.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}ID')
        if item_id is not None and item_id.text:
            item_data["code"] = item_id.text
        
        # Quantity
        qty = line.find('.//cbc:InvoicedQuantity', namespaces) or line.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}InvoicedQuantity')
        if qty is not None and qty.text:
            try:
                item_data["quantity"] = float(qty.text.replace(',', '.'))
            except ValueError:
                pass
            # Unit from attribute
            if qty.get('unitCode'):
                item_data["unit"] = qty.get('unitCode')
        
        # Line Extension Amount (net value)
        net_val = line.find('.//cbc:LineExtensionAmount', namespaces) or line.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}LineExtensionAmount')
        if net_val is not None and net_val.text:
            try:
                item_data["pre_discount_value"] = float(net_val.text.replace(',', '.'))
            except ValueError:
                pass
        
        # Item details
        item = line.find('.//cac:Item', namespaces) or line.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}Item')
        if item is not None:
            desc = item.find('.//cbc:Name', namespaces) or item.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}Name')
            if desc is not None and desc.text:
                item_data["description"] = desc.text
            
            # Seller's Item ID
            sellers_id = item.find('.//cac:SellersItemIdentification', namespaces)
            if sellers_id is not None:
                id_val = sellers_id.find('.//cbc:ID', namespaces) or sellers_id.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}ID')
                if id_val is not None and id_val.text:
                    item_data["code"] = id_val.text
            
            # VAT category
            tax = item.find('.//cac:ClassifiedTaxCategory', namespaces) or item.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}ClassifiedTaxCategory')
            if tax is not None:
                percent = tax.find('.//cbc:Percent', namespaces) or tax.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}Percent')
                if percent is not None and percent.text:
                    try:
                        item_data["vat_percent"] = float(percent.text.replace(',', '.'))
                    except ValueError:
                        pass
        
        # Price
        price = line.find('.//cac:Price', namespaces) or line.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}Price')
        if price is not None:
            price_amt = price.find('.//cbc:PriceAmount', namespaces) or price.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}PriceAmount')
            if price_amt is not None and price_amt.text:
                try:
                    item_data["unit_price"] = float(price_amt.text.replace(',', '.'))
                except ValueError:
                    pass
        
        # Calculate total with VAT
        if item_data["pre_discount_value"] > 0:
            vat_amount = item_data["pre_discount_value"] * (item_data["vat_percent"] / 100)
            item_data["total_value"] = round(item_data["pre_discount_value"] + vat_amount, 2)
        
        if item_data["description"]:
            data["items"].append(item_data)
    
    # Calculate totals
    if data["items"]:
        data["net_total"] = round(sum(i["pre_discount_value"] for i in data["items"]), 2)
        data["total"] = round(sum(i["total_value"] for i in data["items"]), 2)
        data["vat_total"] = round(data["total"] - data["net_total"], 2)
    
    # Try to get totals from LegalMonetaryTotal
    monetary = invoice.find('.//cac:LegalMonetaryTotal', namespaces) or invoice.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}LegalMonetaryTotal')
    if monetary is not None:
        payable = monetary.find('.//cbc:PayableAmount', namespaces) or monetary.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}PayableAmount')
        if payable is not None and payable.text:
            try:
                data["total"] = float(payable.text.replace(',', '.'))
            except ValueError:
                pass
        
        tax_excl = monetary.find('.//cbc:TaxExclusiveAmount', namespaces) or monetary.find('.//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}TaxExclusiveAmount')
        if tax_excl is not None and tax_excl.text:
            try:
                data["net_total"] = float(tax_excl.text.replace(',', '.'))
            except ValueError:
                pass
    
    # Use clean store name (VAT mapping or keyword detection)
    data["store_name"] = get_clean_store_name(data["store_vat"], data["store_name"])
    
    return data


async def fetch_peppol_invoice(url: str) -> str:
    """Fetch PEPPOL invoice - first get the iframe, then fetch the HTML content.
    
    Note: PEPPOL URLs from e-invoicing.gr return HTML (not raw XML) when isPreview=True,
    which is what the iframe contains. The HTML structure is similar to Entersoft format.
    """
    html = await fetch_html(url)
    soup = BeautifulSoup(html, 'lxml')
    
    # Find iframe
    iframe = soup.find('iframe', id='iframeContent')
    if not iframe or not iframe.get('src'):
        raise HTTPException(status_code=400, detail="Could not find invoice iframe in page")
    
    iframe_src = iframe['src']
    if iframe_src.startswith('/'):
        iframe_src = 'https://e-invoicing.gr' + iframe_src
    
    # Add isPreview=True if not present (ensures HTML format)
    if 'isPreview' not in iframe_src:
        iframe_src += '&isPreview=True'
    
    # Fetch the HTML content
    return await fetch_html(iframe_src)



def parse_peppol_html(html: str, source_url: str) -> dict:
    """Parse PEPPOL HTML (rendered preview from e-invoicing.gr).
    
    The HTML structure is similar to Entersoft but with some differences:
    - Store name in BoldBlueHeader div
    - VAT after store name in format "Α.Φ.Μ: XXXXXXXXX"
    - Products in table with classes table, table-sm, etc.
    """
    mart = _parse_mart_pdf_preview(_entersoft_clean_text(html), source_url)
    if mart is not None:
        mart['source_type'] = 'peppol'
        mart['provider'] = 'PEPPOL (e-invoicing.gr)'
        return mart
    soup = BeautifulSoup(html, 'lxml')
    data = {
        "store_name": "",
        "store_address": "",
        "store_vat": "",
        "receipt_number": "",
        "date": "",
        "payment_method": "",
        "items": [],
        "subtotal": 0.0,
        "discount_total": 0.0,
        "total": 0.0,
        "vat_total": 0.0,
        "net_total": 0.0,
        "source_url": source_url,
        "source_type": "peppol",
        "provider": "PEPPOL (e-invoicing.gr)"
    }
    
    # Store name from BoldBlueHeader
    header = soup.find('div', class_='BoldBlueHeader')
    if header:
        data["store_name"] = header.get_text(strip=True)
    
    # VAT and other info
    for div in soup.find_all('div'):
        txt = div.get_text(strip=True)
        if 'Α.Φ.Μ' in txt or 'ΑΦΜ' in txt:
            match = re.search(r'Α\.?Φ\.?Μ\.?:?\s*(\d[\d\s\.]{7,11}\d)', txt)
            if match:
                data["store_vat"] = re.sub(r'\D', '', match.group(1))[:9]
        elif 'Αρ. Παραστατικού' in txt or 'Αρ. Τιμολ' in txt:
            # Try to extract receipt number
            match = re.search(r'[\d]+$', txt.split(':')[-1].strip() if ':' in txt else txt)
            if match:
                data["receipt_number"] = match.group(0)
        elif 'Ημ/νία' in txt and not data["date"]:
            # Try to extract date
            match = re.search(r'(\d{1,2}[/\-\.]\d{1,2}[/\-\.]\d{2,4})', txt)
            if match:
                data["date"] = match.group(1)
    
    # Address - look for specific patterns
    for div in soup.find_all('div', class_='fontSize8pt'):
        txt = div.get_text(strip=True)
        # Look for address patterns (contains comma and numbers but not VAT)
        if txt and ',' in txt and any(c.isdigit() for c in txt) and 'Α.Φ.Μ' not in txt:
            if not data["store_address"] or len(txt) < len(data["store_address"]):
                data["store_address"] = txt
                break
    
    # Parse products table
    table = soup.find('table', class_='table')
    if table:
        tbody = table.find('tbody')
        if tbody:
            for row in tbody.find_all('tr'):
                cells = row.find_all('td')
                if len(cells) >= 9:
                    item = {
                        "code": cells[0].get_text(strip=True),
                        "description": cells[1].get_text(strip=True),
                        "unit": cells[2].get_text(strip=True),
                        "quantity": parse_greek_number(cells[3].get_text(strip=True)),
                        "unit_price": parse_greek_number(cells[4].get_text(strip=True)),
                        "pre_discount_value": parse_greek_number(cells[5].get_text(strip=True)),
                        "discount": parse_greek_number(cells[6].get_text(strip=True)),
                        "vat_percent": parse_greek_number(cells[7].get_text(strip=True).replace('%', '')),
                        "total_value": parse_greek_number(cells[8].get_text(strip=True)),
                    }
                    if item["description"]:  # Only add if has description
                        data["items"].append(item)
    
    # Calculate totals from items
    if data["items"]:
        data["total"] = round(sum(i["total_value"] for i in data["items"]), 2)
        data["net_total"] = round(sum(i["pre_discount_value"] for i in data["items"]), 2)
        data["vat_total"] = round(data["total"] - data["net_total"], 2)
        data["discount_total"] = round(sum(i["discount"] for i in data["items"]), 2)
    
    # Try to find explicit total from page (look for ΤΕΛΙΚΗ ΑΞΙΑ or similar)
    for div in soup.find_all('div'):
        txt = div.get_text(strip=True)
        if 'ΤΕΛΙΚΗ ΑΞΙΑ' in txt or 'ΣΥΝΟΛΟ ΠΛΗΡΩΤΕΟ' in txt:
            # Look for the value in next sibling or same line
            next_div = div.find_next_sibling('div')
            if next_div:
                val = parse_greek_number(next_div.get_text(strip=True))
                if val > 0:
                    data["total"] = val
    
    # Fallback: newer e-invoicing.gr receipts (contentType=PDF, e.g. the
    # delivery/διακίνηση variant with an extra "ΣΤΟΙΧΕΙΑ ΔΙΑΚΙΝΗΣΗΣ" section)
    # render as positional PDF-preview XHTML with no <tbody>/.table. Reuse the
    # Entersoft text extractor which anchors on the trailing ΦΠΑ% column.
    if not data["items"]:
        _txt = _entersoft_clean_text(html)
        _items = _parse_entersoft_items_from_text(_txt)
        if _items:
            logger.info(f"[parse_peppol_html] DOM found 0 items; text fallback extracted {len(_items)}")
            data["items"] = _items
            _entersoft_fill_header_from_text(_txt, data)
            if not data["total"]:
                data["total"] = round(sum(i["total_value"] for i in _items), 2)
            if not data["net_total"]:
                data["net_total"] = round(sum(i["pre_discount_value"] for i in _items), 2)
            if not data["vat_total"]:
                data["vat_total"] = round(data["total"] - data["net_total"], 2)
            if not data["discount_total"]:
                data["discount_total"] = round(sum(i["discount"] for i in _items), 2)

    data["store_vat"] = resolve_store_vat(soup.get_text(separator=' ', strip=True), data["store_vat"])
    # Use clean store name (VAT mapping or keyword detection)
    data["store_name"] = get_clean_store_name(data["store_vat"], data["store_name"])
    
    return data


def parse_webview_extracted(raw_text: str, items_from_dom: list, store_hint: str, source_url: str, found_final_total: float = 0.0, store_vat: str = "") -> dict:
    """Parse data extracted from WebView DOM injection (Epsilon Digital pages)."""
    
    # Determine store name from URL if not provided
    detected_store = store_hint or ""
    if source_url:
        url_lower = source_url.lower()
        if 'marketin' in url_lower or 'market-in' in url_lower:
            detected_store = "MARKET IN"
        elif 'abmarket' in url_lower or 'epsilondigital-ab' in url_lower:
            detected_store = "ΑΒ ΒΑΣΙΛΟΠΟΥΛΟΣ"
        elif 'bazaar' in url_lower:
            detected_store = "BAZAAR"
        elif 'sklavenitis' in url_lower:
            detected_store = "ΣΚΛΑΒΕΝΙΤΗΣ"
        elif 'discountmarkt' in url_lower:
            detected_store = "DISCOUNT MARKT"
        elif 'kritikos' in url_lower or 'kretikos' in url_lower:
            detected_store = "ΚΡΗΤΙΚΟΣ"
    
    data = {
        "store_name": detected_store,
        "store_address": "",
        "store_vat": "",
        "receipt_number": "",
        "date": "",
        "payment_method": "",
        "items": [],
        "subtotal": 0.0,
        "discount_total": 0.0,
        "total": 0.0,
        "vat_total": 0.0,
        "net_total": 0.0,
        "source_url": source_url,
        "source_type": "webview",
        "provider": "Epsilon Digital (WebView)"
    }

    lines = raw_text.split('\n') if raw_text else []

    clean_hint_vat = re.sub(r'\D', '', store_vat or '')
    if len(clean_hint_vat) == 9:
        data["store_vat"] = clean_hint_vat

    # Extract store info from raw text
    for line in lines:
        line = line.strip()
        if not line:
            continue
        # VAT
        if not data["store_vat"]:
            afm_match = re.search(r'(?:Α\.?Φ\.?Μ\.?|ΑΦΜ)\.?:?\s*(\d[\d\s\.]{7,11}\d)', line)
            if afm_match:
                data["store_vat"] = re.sub(r'\D', '', afm_match.group(1))[:9]
        # Date
        date_match = re.search(r'(\d{1,2}[/\-\.]\d{1,2}[/\-\.]\d{2,4})', line)
        if date_match and not data["date"]:
            data["date"] = date_match.group(1)
        # Receipt number
        if any(k in line for k in ['Αρ. Παραστατ', 'Αριθμός', 'Αρ. Τιμολ', 'Receipt']):
            num_match = re.search(r'[\d]+', line.split(':')[-1] if ':' in line else line)
            if num_match:
                data["receipt_number"] = num_match.group(0)
        # Payment
        if any(k in line for k in ['POS', 'Μετρητ', 'Κάρτα', 'ΠΛΗΡΩΜ']):
            data["payment_method"] = line.strip()

    # Fallback: if store name still empty, scan raw_text for known brand keywords
    if not data["store_name"] and raw_text:
        brand = detect_store_brand(raw_text[:3000])
        if brand:
            data["store_name"] = brand
            logger.info(f"[parse_webview_extracted] Store detected from raw_text: {brand}")

    data["store_vat"] = resolve_store_vat(raw_text or '', data["store_vat"])
    # Use clean store name (VAT mapping or keyword detection)
    data["store_name"] = get_clean_store_name(data["store_vat"], data["store_name"])

    # Process items from DOM extraction (structured data from JS)
    # Helper function to check if this is a total row
    def is_total_row(text):
        if not text:
            return False
        t = text.upper().strip()
        return t in ['ΣΥΝΟΛΟ', 'ΣΥΝΟΛΑ', 'ΤΕΛΙΚΟ', 'TOTAL', 'ΠΛΗΡΩΤΕΟ'] or \
               (len(t) < 8 and re.match(r'^\d+[,.]?\d*$', t))

    # Helper function to check if this is a payment method row
    def is_payment_row(text):
        if not text:
            return False
        t = text.upper().strip()
        payment_keywords = ['EFT-POS', 'EFT POS', 'EFTPOS', 'POS', 'ΜΕΤΡΗΤΑ', 'ΚΑΡΤΑ',
                          'CASH', 'CARD', 'ΠΛΗΡΩΜ', 'VISA', 'MASTERCARD', 'CREDIT',
                          'DEBIT', 'PAYMENT', 'ΑΠΟΔ', 'ΡΕΣΤΑ', 'CHANGE']
        return any(kw in t for kw in payment_keywords)

    if items_from_dom:
        for item_raw in items_from_dom:
            code = str(item_raw.get('code', '')).strip()
            desc = str(item_raw.get('description', '')).strip()
            if not desc:
                continue
            
            # Skip total rows and payment rows
            if is_total_row(desc) or is_total_row(code):
                continue
            if is_payment_row(desc) or is_payment_row(code):
                continue

            qty_str = str(item_raw.get('quantity', '1')).replace(',', '.')
            price_str = str(item_raw.get('unit_price', item_raw.get('total', '0'))).replace(',', '.').replace('€', '')
            total_str = str(item_raw.get('total', '0')).replace(',', '.').replace('€', '')

            try:
                qty = float(qty_str) if qty_str else 1.0
            except ValueError:
                qty = 1.0
            try:
                total_val = float(total_str) if total_str else 0.0
            except ValueError:
                total_val = 0.0
            try:
                unit_price = float(price_str) if price_str else (total_val / qty if qty else total_val)
            except ValueError:
                unit_price = total_val / qty if qty else total_val

            item = {
                "code": code,
                "description": desc,
                "unit": str(item_raw.get('unit', 'ΤΕΜ')).strip() or 'ΤΕΜ',
                "quantity": qty,
                "unit_price": round(unit_price, 5),
                "pre_discount_value": round(total_val, 2),
                "discount": 0.0,
                "vat_percent": 0.0,
                "total_value": round(total_val, 2),
            }
            # Epsilon Digital / Blazor: weight products may arrive with qty=1 and weight
            # embedded in description (e.g. "ΜΠΑΝΑΝΕΣ\n0,500 KG"). Extract actual weight.
            _unit_up = item["unit"].upper().strip()
            if _unit_up in ('ΚΙΛΑ', 'ΚΙΛΆ', 'KG', 'ΚΙΛΟ') and abs(item["quantity"] - 1.0) < 0.001 and item["total_value"] > 0:
                _wm = re.search(r'(\d+[,.]\d{1,3})\s*(?:KG|ΚΙΛΑ|ΚΙΛΆ|Κιλ)', item["description"], re.IGNORECASE)
                if _wm:
                    _wt = float(_wm.group(1).replace(',', '.'))
                    if 0.001 < _wt < 100:
                        item["description"] = re.sub(r'\s*\d+[,.]\d{1,3}\s*(?:KG|ΚΙΛΑ|ΚΙΛΆ|Κιλ[αάό]?)', '', item["description"], flags=re.IGNORECASE).strip()
                        item["quantity"] = _wt
                        item["unit_price"] = round(item["total_value"] / _wt, 5)
            data["items"].append(item)

    # If no items from DOM, try parsing raw text for tab/space-separated product lines
    if not data["items"] and raw_text:
        for line in lines:
            parts = re.split(r'\t+', line.strip())
            if len(parts) >= 4:
                # Try: code, description, qty, price pattern
                possible_code = parts[0].strip()
                if possible_code and re.match(r'^\d+$', possible_code):
                    desc = parts[1].strip()
                    try:
                        total_val = float(parts[-1].replace(',', '.').replace('€', ''))
                    except ValueError:
                        continue
                    item = {
                        "code": possible_code,
                        "description": desc,
                        "unit": "ΤΕΜ",
                        "quantity": 1.0,
                        "unit_price": total_val,
                        "pre_discount_value": total_val,
                        "discount": 0.0,
                        "vat_percent": 0.0,
                        "total_value": total_val,
                    }
                    data["items"].append(item)

    if data["items"]:
        calculated_total = round(sum(i["total_value"] for i in data["items"]), 2)
        data["net_total"] = calculated_total
        
        # Use found_final_total only if it's provided and reasonably close to calculated
        # (within 20% tolerance for VAT differences)
        if found_final_total > 0:
            # If found_final_total is close to calculated, use calculated (more accurate)
            diff = abs(found_final_total - calculated_total)
            if diff <= calculated_total * 0.25:  # 25% tolerance
                data["total"] = calculated_total
            elif found_final_total >= calculated_total:
                # Only use found_final_total if it's larger (includes VAT we didn't capture)
                data["total"] = found_final_total
            else:
                data["total"] = calculated_total
        else:
            data["total"] = calculated_total

    # For Epsilon Digital, trust the calculated total from items more than raw text parsing
    # because raw text may contain confusing numbers (e.g., VAT totals, payment amounts)
    # Skip the additional total parsing from raw text

    return data


def _parse_epsilon_pdf_items(text: str) -> list:
    """Read receipt rows from text-based Epsilon PDFs without guessing columns."""
    # Some Epsilon invoices use the same positional columns as Entersoft's
    # PDF-preview XHTML; keep that parser as the first, more structured choice.
    items = _parse_entersoft_items_from_text(text)
    if items:
        return items

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    amount = r"\d+(?:,\d{1,4}|\.\d{1,4})?"
    row_re = re.compile(
        rf"^(?P<description>.+)\s+(?P<quantity>{amount})\s+"
        rf"(?P<unit_price>{amount})\s+(?P<total>{amount})\s*(?:€)?$",
        re.IGNORECASE,
    )
    stop_words = ("ΣΥΝΟΛΟ", "ΠΛΗΡΩΤΕΟ", "ΤΕΛΙΚΗ ΑΞΙΑ", "ΦΠΑ", "ΠΛΗΡΩΜΗ")
    items = []
    for line in lines:
        if any(word in line.upper() for word in stop_words):
            continue
        match = row_re.match(line)
        if not match:
            continue
        description = match.group("description").strip(" -|")
        if len(description) < 3 or not re.search(r"[A-Za-zΑ-Ωα-ω]", description):
            continue
        quantity = parse_greek_number(match.group("quantity"))
        unit_price = parse_greek_number(match.group("unit_price"))
        total = parse_greek_number(match.group("total"))
        if quantity <= 0 or unit_price < 0 or total <= 0:
            continue
        if quantity > 10000 or unit_price > 100000 or total > 100000:
            continue
        items.append({
            "code": "",
            "description": description,
            "unit": "ΤΕΜ",
            "quantity": quantity,
            "unit_price": unit_price,
            "pre_discount_value": total,
            "discount": 0.0,
            "vat_percent": 0.0,
            "total_value": total,
        })
    return items


def parse_epsilon_pdf_receipt(pdf_bytes: bytes, source_url: str) -> dict:
    """Extract a supported text-based Epsilon PDF and normalize it as a receipt."""
    if not pdf_bytes.startswith(b"%PDF"):
        raise ValueError("The page did not provide a readable PDF document.")
    if PdfReader is None:
        raise ValueError("PDF text extraction is unavailable. Enter the receipt manually.")
    reader = PdfReader(io.BytesIO(pdf_bytes))
    if getattr(reader, "is_encrypted", False):
        raise ValueError("This PDF is password-protected and cannot be read.")
    if len(reader.pages) > 100:
        raise ValueError("This PDF has too many pages to process.")
    text = "\n".join((page.extract_text() or "") for page in reader.pages)
    if not text.strip():
        raise ValueError("This PDF contains no selectable text. Enter the receipt manually.")

    vat_match = re.search(
        r"(?:Α\.?Φ\.?Μ\.?|ΑΦΜ)\.?:?\s*(?:EL)?\s*(\d(?:[\d\s.]{7,11}\d))",
        text,
        re.IGNORECASE,
    )
    store_vat = re.sub(r"\D", "", vat_match.group(1))[:9] if vat_match else ""
    store_vat = resolve_store_vat(text, store_vat)

    total = 0.0
    for line in text.splitlines():
        normalized = line.upper()
        if any(label in normalized for label in (
            "ΤΕΛΙΚΗ ΑΞΙΑ", "ΣΥΝΟΛΟ ΠΛΗΡΩΤΕΟ", "ΠΛΗΡΩΤΕΟ ΠΟΣΟ",
            "ΠΟΣΟ ΠΛΗΡΩΜΗΣ",
        )):
            values = re.findall(r"(?<!\d)\d+(?:[.,]\d{2})(?!\d)", line)
            if values:
                total = parse_greek_number(values[-1])
                if total > 0:
                    break

    items = _parse_epsilon_pdf_items(text)
    if not items:
        raise ValueError(
            "The PDF opened, but its product rows could not be read. "
            "Enter the receipt manually."
        )
    if total <= 0:
        total = round(sum(item["total_value"] for item in items), 2)

    data = parse_webview_extracted(
        raw_text=text,
        items_from_dom=[
            {**item, "total": item.get("total_value", 0.0)}
            for item in items
        ],
        store_hint="",
        source_url=source_url,
        found_final_total=total,
        store_vat=store_vat,
    )
    if store_vat:
        data["store_vat"] = store_vat
        data["store_name"] = get_clean_store_name(store_vat, data.get("store_name", ""))
    return data


# ── API Routes ──

@api_router.get("/")
async def root():
    return {"message": "apodixxi API", "version": "1.0.0"}


# ============ AUTHENTICATION ENDPOINTS ============

@api_router.post("/auth/signup")
async def signup(request: UserSignupRequest):
    """Register a new user with email and password."""
    # Check if email already exists
    existing = await db.users.find_one({"email": request.email.lower()})
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")
    
    # Validate password
    if len(request.password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    
    # Create user
    user_id = str(uuid.uuid4())
    # Each account gets its OWN device_id; never adopt the client's shared one.
    user_device_id = f"dev_{uuid.uuid4().hex[:20]}"
    user = {
        "_id": user_id,
        "email": request.email.lower(),
        "name": request.name,
        "password_hash": hash_password(request.password),
        "phone": None,
        "auth_provider": "email",
        "account_type": "free",  # free or paid
        "subscription_expires_at": None,
        "is_email_verified": False,
        "device_id": user_device_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "last_login": datetime.now(timezone.utc).isoformat()
    }
    
    await db.users.insert_one(user)
    
    # Generate tokens
    access_token = create_access_token(user_id, user["email"])
    refresh_token = create_refresh_token(user_id)
    
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "device_id": user_device_id,
        "user": {
            "id": user_id,
            "email": user["email"],
            "name": user["name"],
            "phone": user["phone"],
            "auth_provider": user["auth_provider"],
            "account_type": user["account_type"],
            "is_email_verified": user["is_email_verified"],
            "device_id": user_device_id
        }
    }


@api_router.post("/auth/login")
async def login(request: UserLoginRequest):
    """Login with email and password."""
    user = await db.users.find_one({"email": request.email.lower()})
    
    if not user:
        raise HTTPException(status_code=401, detail="Invalid email or password")
    
    if not user.get("password_hash"):
        raise HTTPException(status_code=401, detail="Please use your social login method")
    
    if not verify_password(request.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    
    # Each account keeps its OWN device_id. Never adopt the client's (shared)
    # device_id and never merge receipts scanned by another account - receipts
    # are owned by the account, not the physical phone.
    user_device_id = user.get("device_id") or f"dev_{uuid.uuid4().hex[:20]}"
    
    # Update last login and device_id
    await db.users.update_one(
        {"_id": user["_id"]},
        {"$set": {
            "last_login": datetime.now(timezone.utc).isoformat(),
            "device_id": user_device_id
        }}
    )
    
    # Generate tokens
    access_token = create_access_token(user["_id"], user["email"])
    refresh_token = create_refresh_token(user["_id"])
    
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "device_id": user_device_id,
        "user": {
            "id": user["_id"],
            "email": user["email"],
            "name": user.get("name", ""),
            "phone": user.get("phone"),
            "auth_provider": user.get("auth_provider", "email"),
            "account_type": user.get("account_type", "free"),
            "is_email_verified": user.get("is_email_verified", False),
            "device_id": user_device_id
        }
    }


@api_router.post("/auth/google")
async def google_auth(request: GoogleAuthRequest):
    """
    Verify Google id_token on the server, then find or create the user.
    The frontend never sends raw user data — only the signed id_token.
    """
    # ── 1. Verify the id_token with Google ──────────────────────────────────
    if GOOGLE_AUTH_AVAILABLE:
        try:
            payload = google_id_token.verify_oauth2_token(
                request.id_token,
                google_requests.Request(),
                GOOGLE_WEB_CLIENT_ID
            )
        except Exception as e:
            logger.error(f"Google id_token verification failed: {e}")
            raise HTTPException(status_code=401, detail="Μη έγκυρο Google token")
    else:
        # Fallback: verify via Google's tokeninfo endpoint
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    "https://oauth2.googleapis.com/tokeninfo",
                    params={"id_token": request.id_token}
                )
            if resp.status_code != 200:
                raise HTTPException(status_code=401, detail="Μη έγκυρο Google token")
            payload = resp.json()
            if payload.get("aud") != GOOGLE_WEB_CLIENT_ID:
                raise HTTPException(status_code=401, detail="Token audience mismatch")
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Google tokeninfo fallback failed: {e}")
            raise HTTPException(status_code=401, detail="Αποτυχία επαλήθευσης Google token")

    # ── 2. Extract verified user data from payload ──────────────────────────
    google_email = payload.get("email", "").lower()
    google_name  = payload.get("name", "")
    google_pic   = payload.get("picture")
    google_sub   = payload.get("sub", "")

    if not google_email:
        raise HTTPException(status_code=400, detail="Δεν βρέθηκε email στο Google token")

    # ── 3. Find or create user ──────────────────────────────────────────────
    user_device_id = f"dev_{uuid.uuid4().hex[:20]}"
    user = await db.users.find_one({"email": google_email})

    if user:
        user_device_id = user.get("device_id", user_device_id)
        await db.users.update_one(
            {"_id": user["_id"]},
            {"$set": {
                "auth_provider": "google",
                "google_id": google_sub,
                "name": google_name or user.get("name", ""),
                "picture": google_pic or user.get("picture"),
                "device_id": user_device_id,
                "last_login": datetime.now(timezone.utc).isoformat()
            }}
        )
    else:
        # New user — set an unusable password_hash so they can only log in via Google
        user_id = str(uuid.uuid4())
        user = {
            "_id": user_id,
            "email": google_email,
            "name": google_name,
            "picture": google_pic,
            "google_id": google_sub,
            "password_hash": hash_password(uuid.uuid4().hex + uuid.uuid4().hex),
            "phone": None,
            "auth_provider": "google",
            "account_type": "free",
            "subscription_expires_at": None,
            "is_email_verified": True,
            "device_id": user_device_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "last_login": datetime.now(timezone.utc).isoformat()
        }
        await db.users.insert_one(user)

    # ── 4. Issue our own JWT ─────────────────────────────────────────────────
    access_token  = create_access_token(user["_id"], user["email"])
    refresh_token = create_refresh_token(user["_id"])

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "user": {
            "id": user["_id"],
            "email": user["email"],
            "name": user.get("name", ""),
            "phone": user.get("phone"),
            "auth_provider": "google",
            "account_type": user.get("account_type", "free"),
            "is_email_verified": True
        }
    }


@api_router.post("/auth/apple")
async def apple_auth(request: AppleAuthRequest):
    """
    Authenticate with Apple. The Apple identity_token (a signed JWT) is verified
    against Apple's public keys; the user's stable Apple id (sub) and email are
    taken from the VERIFIED token and never trusted from the client request body.
    """
    APPLE_BUNDLE_ID = "com.apodixxi.app"

    if not request.identity_token:
        raise HTTPException(status_code=400, detail="Λείπει το Apple identity token")

    # ── 1. Verify the identity_token with Apple ─────────────────────────────
    try:
        unverified_header = jwt.get_unverified_header(request.identity_token)
        kid = unverified_header.get("kid")
        async with httpx.AsyncClient(timeout=10) as client:
            keys_resp = await client.get("https://appleid.apple.com/auth/keys")
        keys_resp.raise_for_status()
        apple_keys = keys_resp.json().get("keys", [])
        apple_key = next((k for k in apple_keys if k.get("kid") == kid), None)
        if not apple_key:
            raise HTTPException(status_code=401, detail="Μη έγκυρο Apple token")
        claims = jwt.decode(
            request.identity_token,
            apple_key,
            algorithms=["RS256"],
            audience=APPLE_BUNDLE_ID,
            issuer="https://appleid.apple.com",
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Apple identity_token verification failed: {e}")
        raise HTTPException(status_code=401, detail="Μη έγκυρο Apple token")

    # ── 2. Extract verified user data from the token claims ─────────────────
    apple_sub = claims.get("sub", "")
    if not apple_sub:
        raise HTTPException(status_code=400, detail="Δεν βρέθηκε Apple user id στο token")
    # Apple only returns the email on the first authorization (or when shared).
    # Prefer the verified token email; fall back to the client value only when the
    # token omits it, and finally to a stable private-relay address from the sub.
    apple_email = (claims.get("email") or request.email or "").lower()
    if not apple_email:
        apple_email = f"{apple_sub}@privaterelay.appleid.com"

    # ── 3. Find or create user (match on apple_id first, then email) ────────
    user_device_id = f"dev_{uuid.uuid4().hex[:20]}"
    user = await db.users.find_one({"apple_id": apple_sub})
    if not user and apple_email:
        user = await db.users.find_one({"email": apple_email})

    if user:
        user_device_id = user.get("device_id", user_device_id)
        update = {
            "auth_provider": "apple",
            "apple_id": apple_sub,
            "device_id": user_device_id,
            "last_login": datetime.now(timezone.utc).isoformat(),
        }
        # Apple sends the name only on first sign-in; keep any existing name.
        if request.name and not user.get("name"):
            update["name"] = request.name
        await db.users.update_one({"_id": user["_id"]}, {"$set": update})
        user = await db.users.find_one({"_id": user["_id"]})
    else:
        user_id = str(uuid.uuid4())
        user = {
            "_id": user_id,
            "email": apple_email,
            "name": request.name,
            "password_hash": None,
            "phone": None,
            "auth_provider": "apple",
            "apple_id": apple_sub,
            "account_type": "free",
            "subscription_expires_at": None,
            "is_email_verified": True,
            "device_id": user_device_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "last_login": datetime.now(timezone.utc).isoformat(),
        }
        await db.users.insert_one(user)

    access_token = create_access_token(user["_id"], user["email"])
    refresh_token = create_refresh_token(user["_id"])

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "device_id": user_device_id,
        "user": {
            "id": user["_id"],
            "email": user["email"],
            "name": user.get("name", ""),
            "phone": user.get("phone"),
            "auth_provider": "apple",
            "account_type": user.get("account_type", "free"),
            "is_email_verified": True,
            "device_id": user_device_id,
        },
    }


@api_router.post("/auth/facebook")
async def facebook_auth(request: FacebookAuthRequest):
    """Authenticate with Facebook."""
    fb_email = request.email.lower()
    fb_name = request.name
    
    # If facebook_id is provided directly (from mobile app), use it
    if request.facebook_id:
        # The user is authenticated via Facebook OAuth on mobile
        fb_data = {
            "id": request.facebook_id,
            "email": fb_email,
            "name": fb_name,
            "picture": request.picture
        }
    elif request.access_token:
        # Verify Facebook access token (for web flow)
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    "https://graph.facebook.com/me",
                    params={
                        "access_token": request.access_token,
                        "fields": "id,email,name,picture"
                    }
                )
                if response.status_code != 200:
                    raise HTTPException(status_code=401, detail="Invalid Facebook token")
                
                fb_data = response.json()
                fb_email = fb_data.get("email", request.email).lower()
                fb_name = fb_data.get("name", request.name)
        except Exception as e:
            logger.error(f"Facebook token verification failed: {e}")
            fb_data = {"email": fb_email, "name": fb_name}
    else:
        raise HTTPException(status_code=400, detail="Either facebook_id or access_token is required")
    
    # Create device_id for user
    user_device_id = f"dev_{uuid.uuid4().hex[:20]}"
    
    # Check if user exists
    user = await db.users.find_one({"email": fb_email})
    
    if user:
        user_device_id = user.get("device_id", user_device_id)
        await db.users.update_one(
            {"_id": user["_id"]},
            {"$set": {
                "auth_provider": "facebook",
                "name": fb_name or user.get("name", ""),
                "picture": request.picture or user.get("picture"),
                "device_id": user_device_id,
                "last_login": datetime.now(timezone.utc).isoformat()
            }}
        )
    else:
        user_id = str(uuid.uuid4())
        user = {
            "_id": user_id,
            "email": fb_email,
            "name": fb_name,
            "picture": request.picture,
            "password_hash": None,
            "phone": None,
            "auth_provider": "facebook",
            "account_type": "free",
            "subscription_expires_at": None,
            "is_email_verified": True,  # Facebook emails are verified
            "device_id": user_device_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "last_login": datetime.now(timezone.utc).isoformat()
        }
        await db.users.insert_one(user)
    
    access_token = create_access_token(user["_id"], user["email"])
    refresh_token = create_refresh_token(user["_id"])
    
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "device_id": user_device_id,
        "user": {
            "id": user["_id"],
            "email": user["email"],
            "name": user.get("name", ""),
            "phone": user.get("phone"),
            "auth_provider": "facebook",
            "account_type": user.get("account_type", "free"),
            "is_email_verified": True,
            "device_id": user_device_id
        }
    }


@api_router.post("/auth/phone/request-otp")
async def request_phone_otp(request: PhoneOTPRequest):
    """Request OTP for phone authentication."""
    import random
    
    # Generate 6-digit OTP
    otp = "".join([str(random.randint(0, 9)) for _ in range(6)])
    
    # Store OTP in database (expires in 10 minutes)
    await db.phone_otps.delete_many({"phone_number": request.phone_number})  # Remove old OTPs
    await db.phone_otps.insert_one({
        "_id": str(uuid.uuid4()),
        "phone_number": request.phone_number,
        "otp": otp,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    })
    
    # TODO: Send SMS via Twilio in production
    # For now, log the OTP (MOCK)
    logger.info(f"📱 [MOCK SMS] OTP for {request.phone_number}: {otp}")
    
    return {
        "success": True,
        "message": "OTP sent successfully",
        "mock_otp": otp  # Remove in production!
    }


@api_router.post("/auth/phone/verify-otp")
async def verify_phone_otp(request: PhoneOTPVerifyRequest):
    """Verify phone OTP."""
    # Find valid OTP
    otp_record = await db.phone_otps.find_one({
        "phone_number": request.phone_number,
        "otp": request.otp
    })
    
    if not otp_record:
        raise HTTPException(status_code=400, detail="Invalid OTP")
    
    # Check expiration
    expires_at = datetime.fromisoformat(otp_record["expires_at"].replace("Z", "+00:00"))
    if datetime.now(timezone.utc) > expires_at:
        raise HTTPException(status_code=400, detail="OTP expired")
    
    # Mark as verified (store temporarily)
    await db.phone_otps.delete_one({"_id": otp_record["_id"]})
    await db.pending_phone_auth.delete_many({"phone_number": request.phone_number})
    await db.pending_phone_auth.insert_one({
        "_id": str(uuid.uuid4()),
        "phone_number": request.phone_number,
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
    })
    
    return {"success": True, "message": "OTP verified. Please provide your email."}


@api_router.post("/auth/phone/verify-firebase")
async def verify_firebase_phone(request: FirebasePhoneVerifyRequest):
    """Verify phone authentication via Firebase.
    
    This endpoint is called after Firebase phone auth succeeds.
    It marks the phone as verified in our system.
    """
    logger.info(f"🔥 Firebase phone verify: {request.phone_number} - UID: {request.firebase_uid}")
    
    # Store as verified (same as mock OTP flow)
    await db.pending_phone_auth.delete_many({"phone_number": request.phone_number})
    await db.pending_phone_auth.insert_one({
        "_id": str(uuid.uuid4()),
        "phone_number": request.phone_number,
        "firebase_uid": request.firebase_uid,
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
    })
    
    return {"success": True, "message": "Phone verified via Firebase. Please provide your email."}


@api_router.post("/auth/phone/complete")
async def complete_phone_auth(request: PhoneCompleteRequest):
    """Complete phone authentication by providing email."""
    # Check pending verification
    pending = await db.pending_phone_auth.find_one({
        "phone_number": request.phone_number
    })
    
    if not pending:
        raise HTTPException(status_code=400, detail="Phone not verified. Please request OTP first.")
    
    expires_at = datetime.fromisoformat(pending["expires_at"].replace("Z", "+00:00"))
    if datetime.now(timezone.utc) > expires_at:
        raise HTTPException(status_code=400, detail="Verification expired. Please try again.")
    
    # Check if user with this phone exists
    user = await db.users.find_one({"phone": request.phone_number})
    
    if user:
        # Update email if needed
        await db.users.update_one(
            {"_id": user["_id"]},
            {"$set": {
                "email": request.email.lower(),
                "is_email_verified": True,
                "last_login": datetime.now(timezone.utc).isoformat()
            }}
        )
    else:
        # Check if email already exists
        existing_email = await db.users.find_one({"email": request.email.lower()})
        if existing_email:
            # Link phone to existing account
            await db.users.update_one(
                {"_id": existing_email["_id"]},
                {"$set": {
                    "phone": request.phone_number,
                    "last_login": datetime.now(timezone.utc).isoformat()
                }}
            )
            user = existing_email
            user["phone"] = request.phone_number
        else:
            # Create new user
            user_id = str(uuid.uuid4())
            user = {
                "_id": user_id,
                "email": request.email.lower(),
                "name": "",
                "password_hash": None,
                "phone": request.phone_number,
                "auth_provider": "phone",
                "account_type": "free",
                "subscription_expires_at": None,
                "is_email_verified": True,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "last_login": datetime.now(timezone.utc).isoformat()
            }
            await db.users.insert_one(user)
    
    # Cleanup
    await db.pending_phone_auth.delete_one({"_id": pending["_id"]})
    
    access_token = create_access_token(user["_id"], user["email"])
    refresh_token = create_refresh_token(user["_id"])
    
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "user": {
            "id": user["_id"],
            "email": user["email"],
            "name": user.get("name", ""),
            "phone": user.get("phone"),
            "auth_provider": "phone",
            "account_type": user.get("account_type", "free"),
            "is_email_verified": True
        }
    }


@api_router.post("/auth/refresh")
async def refresh_token(refresh_token: str = Body(..., embed=True)):
    """Refresh access token."""
    try:
        payload = verify_token(refresh_token)
        if payload.get("type") != "refresh":
            raise HTTPException(status_code=401, detail="Invalid refresh token")
        
        user_id = payload.get("sub")
        user = await db.users.find_one({"_id": user_id})
        
        if not user:
            raise HTTPException(status_code=401, detail="User not found")
        
        new_access_token = create_access_token(user["_id"], user["email"])
        new_refresh_token = create_refresh_token(user["_id"])
        
        return {
            "access_token": new_access_token,
            "refresh_token": new_refresh_token,
            "token_type": "bearer"
        }
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid refresh token")


@api_router.get("/auth/me")
async def get_me(
    user: dict = Depends(get_current_user),
    device_id: Optional[str] = Query(None)
):
    """Get current user profile. Optionally link device_id to user."""
    
    # If device_id provided, link it to this user
    if device_id:
        current_device = user.get("device_id")
        if current_device != device_id:
            await db.users.update_one(
                {"_id": user["_id"]},
                {"$set": {"device_id": device_id}}
            )
            # Also update devices collection
            await db.devices.update_one(
                {"device_id": device_id},
                {"$set": {"user_email": user["email"], "user_id": user["_id"], "linked_at": datetime.now(timezone.utc).isoformat()}},
                upsert=True
            )
            logger.info(f"[auth/me] Auto-linked device {device_id} to user {user['email']}")
    
    # Check subscription status
    account_type = user.get("account_type", "free")
    subscription_expires = user.get("subscription_expires_at")
    
    if subscription_expires:
        expires_at = datetime.fromisoformat(subscription_expires.replace("Z", "+00:00"))
        if datetime.now(timezone.utc) > expires_at:
            account_type = "free"
            await db.users.update_one(
                {"_id": user["_id"]},
                {"$set": {"account_type": "free", "subscription_expires_at": None}}
            )
    
    is_premium = account_type == "paid"

    return {
        "id": user["_id"],
        "email": user["email"],
        "name": user.get("name", ""),
        "phone": user.get("phone"),
        "auth_provider": user.get("auth_provider", "email"),
        "account_type": account_type,
        "is_premium": is_premium,
        "subscription_expires_at": subscription_expires,
        "is_email_verified": user.get("is_email_verified", False),
        "created_at": user.get("created_at")
    }


@api_router.post("/auth/update-phone")
async def update_phone(request: UpdatePhoneRequest, user: dict = Depends(get_current_user)):
    """Add or update phone number for current user."""
    await db.users.update_one(
        {"_id": user["_id"]},
        {"$set": {"phone": request.phone_number}}
    )
    return {"success": True, "message": "Phone number updated"}


@api_router.post("/auth/logout")
async def logout(user: dict = Depends(get_current_user)):
    """Logout current user."""
    # In production, you might want to blacklist the token
    return {"success": True, "message": "Logged out successfully"}


# ============ FORGOT PASSWORD ============

def send_new_password_email(to_email: str, new_password: str, app_name: str = "apodixxi"):
    """Send email with new password - PLAIN TEXT ONLY."""
    if not SMTP_USER or not SMTP_PASSWORD:
        logger.error("SMTP credentials not configured")
        raise HTTPException(status_code=500, detail="Email service not configured")
    
    subject = f"Νέος Κωδικός - {app_name}"
    
    text_body = f"""apodixxi - Νέος Κωδικός

Ο νέος σας 6ψήφιος κωδικός είναι: {new_password}

Χρησιμοποιήστε τον για να συνδεθείτε στην εφαρμογή.

© 2025 apodixxi"""
    
    msg = MIMEText(text_body, 'plain', 'utf-8')
    msg['Subject'] = subject
    msg['From'] = SMTP_FROM
    msg['To'] = to_email
    
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(SMTP_FROM, to_email, msg.as_string())
        logger.info(f"New password email sent to {to_email}")
        return True
    except Exception as e:
        logger.error(f"Failed to send new password email: {e}")
        raise HTTPException(status_code=500, detail="Failed to send email")


@api_router.post("/auth/forgot-password")
async def forgot_password(request: ForgotPasswordRequest):
    """Generate a 6-digit OTP and send it via email so the user can reset their password."""
    import random
    email = request.email.lower().strip()

    user = await db.users.find_one({"email": email})
    if not user:
        return {"success": True, "message": "Αν υπάρχει ο λογαριασμός, θα λάβετε email με κωδικό επαναφοράς."}

    if user.get("auth_provider") in ["google", "apple", "phone"]:
        raise HTTPException(
            status_code=400,
            detail="Αυτός ο λογαριασμός χρησιμοποιεί Google/Apple login."
        )

    otp = str(random.randint(100000, 999999))
    expires_at = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()

    await db.users.update_one(
        {"_id": user["_id"]},
        {"$set": {"reset_otp": otp, "reset_otp_expires": expires_at}}
    )

    try:
        send_new_password_email(email, otp)
    except Exception as e:
        logger.error(f"Failed to send OTP email: {e}")

    return {"success": True, "message": "Κωδικός επαναφοράς στάλθηκε στο email σας."}


@api_router.post("/auth/reset-password")
async def reset_password(request: ResetPasswordRequest):
    """Verify the 6-digit OTP stored on the user and update their password."""
    otp = request.token.strip()
    new_password = request.new_password

    if len(new_password) < 8:
        raise HTTPException(status_code=400, detail="Ο κωδικός πρέπει να έχει τουλάχιστον 8 χαρακτήρες")

    now_iso = datetime.now(timezone.utc).isoformat()
    user = await db.users.find_one({
        "reset_otp": otp,
        "reset_otp_expires": {"$gt": now_iso}
    })

    if not user:
        raise HTTPException(status_code=400, detail="Μη έγκυρος ή ληγμένος κωδικός επαναφοράς")

    hashed_password = hash_password(new_password)

    await db.users.update_one(
        {"_id": user["_id"]},
        {
            "$set": {"password_hash": hashed_password, "updated_at": datetime.now(timezone.utc).isoformat()},
            "$unset": {"reset_otp": "", "reset_otp_expires": ""}
        }
    )

    logger.info(f"Password reset successful for {user['email']}")
    return {"success": True, "message": "Ο κωδικός σας άλλαξε επιτυχώς"}


@api_router.post("/auth/verify-reset-token")
async def verify_reset_token(token: str = Body(..., embed=True)):
    """Verify if a reset token is valid (for UI validation)."""
    token = token.upper().strip()
    
    reset_doc = await db.password_resets.find_one({
        "token": token,
        "used": False
    })
    
    if not reset_doc:
        return {"valid": False, "message": "Invalid reset code"}
    
    expires_at = datetime.fromisoformat(reset_doc["expires_at"].replace('Z', '+00:00'))
    if datetime.now(timezone.utc) > expires_at:
        return {"valid": False, "message": "Reset code has expired"}
    
    return {"valid": True, "email": reset_doc["email"]}


# ============ PROMO CODES ============

@api_router.post("/auth/apply-promo")
async def apply_promo_code(request: PromoCodeRequest, user: dict = Depends(get_current_user)):
    """Apply a promo code for free premium access."""
    code_upper = request.code.upper()
    
    # Find promo code
    promo = await db.promo_codes.find_one({
        "code": code_upper,
        "is_active": True
    })
    
    if not promo:
        raise HTTPException(status_code=400, detail="Invalid promo code")
    
    # Check if already used max times
    if promo.get("max_uses") and promo.get("used_count", 0) >= promo["max_uses"]:
        raise HTTPException(status_code=400, detail="Promo code has expired")
    
    # Check if user already used this code
    user_uses = await db.promo_code_uses.find_one({
        "user_id": user["_id"],
        "code": code_upper
    })
    if user_uses:
        raise HTTPException(status_code=400, detail="You have already used this promo code")
    
    # Calculate new subscription end date
    duration_days = promo.get("duration_days", 30)
    current_expires = user.get("subscription_expires_at")
    
    if current_expires:
        # Extend existing subscription
        base_date = datetime.fromisoformat(current_expires.replace("Z", "+00:00"))
        if base_date < datetime.now(timezone.utc):
            base_date = datetime.now(timezone.utc)
    else:
        base_date = datetime.now(timezone.utc)
    
    new_expires = base_date + timedelta(days=duration_days)
    
    # Update user
    await db.users.update_one(
        {"_id": user["_id"]},
        {"$set": {
            "account_type": "paid",
            "subscription_expires_at": new_expires.isoformat()
        }}
    )
    
    # Record promo use
    await db.promo_code_uses.insert_one({
        "_id": str(uuid.uuid4()),
        "user_id": user["_id"],
        "code": code_upper,
        "used_at": datetime.now(timezone.utc).isoformat()
    })
    
    # Increment used count
    await db.promo_codes.update_one(
        {"code": code_upper},
        {"$inc": {"used_count": 1}}
    )
    
    return {
        "success": True,
        "message": f"Promo code applied! You have {duration_days} days of premium access.",
        "account_type": "paid",
        "subscription_expires_at": new_expires.isoformat()
    }


@api_router.get("/subscription/status")
async def get_subscription_status(device_id: str = Query(None), authorization: str = Header(None)):
    """Get user subscription status. Returns free/premium status and expiry date."""
    
    user = None
    
    # Try to get user from JWT token first
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split(" ")[1]
        try:
            payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
            user_id = payload.get("sub")
            if user_id:
                user = await db.users.find_one({"_id": user_id})
        except:
            pass
    
    # Fallback to device_id
    if not user and device_id:
        user = await db.users.find_one({"device_id": device_id})
    
    if not user:
        return {
            "account_type": "free",
            "is_premium": False,
            "subscription_expires_at": None,
            "days_remaining": None,
            "app_name": "apodixxi"
        }
    
    account_type = user.get("account_type", "free")
    subscription_expires = user.get("subscription_expires_at")
    
    is_premium = False
    days_remaining = None
    
    if account_type == "paid" and subscription_expires:
        try:
            expires_dt = datetime.fromisoformat(subscription_expires.replace("Z", "+00:00"))
            now = datetime.now(timezone.utc)
            if expires_dt > now:
                is_premium = True
                days_remaining = (expires_dt - now).days
            else:
                # Subscription expired, downgrade to free
                await db.users.update_one(
                    {"_id": user["_id"]},
                    {"$set": {"account_type": "free"}}
                )
                account_type = "free"
        except:
            pass
    
    return {
        "account_type": account_type,
        "is_premium": is_premium,
        "subscription_expires_at": subscription_expires,
        "days_remaining": days_remaining,
        "app_name": "apodixxi+" if is_premium else "apodixxi"
    }


# ============ ADMIN - PROMO CODE MANAGEMENT ============

@api_router.post("/admin/promo-codes")
async def create_promo_code(
    code: str = Body(...),
    duration_days: int = Body(30),
    max_uses: Optional[int] = Body(None),
    admin_key: str = Query(None),
    admin_token: str = Query(None)
):
    """Create a new promo code (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    code_upper = code.upper()
    
    # Check if code exists
    existing = await db.promo_codes.find_one({"code": code_upper})
    if existing:
        raise HTTPException(status_code=400, detail="Promo code already exists")
    
    promo = {
        "_id": str(uuid.uuid4()),
        "code": code_upper,
        "duration_days": duration_days,
        "max_uses": max_uses,
        "used_count": 0,
        "is_active": True,
        "created_at": datetime.now(timezone.utc).isoformat()
    }
    
    await db.promo_codes.insert_one(promo)
    
    return {"success": True, "promo_code": promo}


@api_router.get("/admin/promo-codes")
async def list_promo_codes(
    admin_key: str = Query(None),
    admin_token: str = Query(None)
):
    """List all promo codes (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    codes = await db.promo_codes.find().to_list(100)
    return {"promo_codes": codes}


@api_router.delete("/admin/promo-codes/{code}")
async def delete_promo_code(
    code: str, 
    admin_key: str = Query(None),
    admin_token: str = Query(None)
):
    """Delete a promo code (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    result = await db.promo_codes.delete_one({"code": code.upper()})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Promo code not found")
    
    return {"success": True, "message": "Promo code deleted"}


@api_router.patch("/admin/promo-codes/{code}/toggle")
async def toggle_promo_code(
    code: str, 
    is_active: bool = Query(...), 
    admin_key: str = Query(None),
    admin_token: str = Query(None)
):
    """Toggle a promo code active/inactive (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    result = await db.promo_codes.update_one(
        {"code": code.upper()},
        {"$set": {"is_active": is_active}}
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Promo code not found")
    
    return {"success": True, "is_active": is_active}


@api_router.get("/admin/users")
async def list_users(admin_key: str = Query(None), admin_token: str = Query(None), skip: int = 0, limit: int = 200):
    """List all registered users with expiring_soon flag (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    users = await db.users.find().sort("created_at", -1).skip(skip).limit(limit).to_list(limit)
    now = datetime.now(timezone.utc)
    warning_threshold = now + timedelta(days=7)
    for u in users:
        expiry_str = u.get("subscription_expires_at")
        u["expiring_soon"] = False
        u["days_left"] = None
        if expiry_str and u.get("account_type") == "paid":
            try:
                expiry_dt = datetime.fromisoformat(expiry_str.replace("Z", "+00:00"))
                if expiry_dt > now:
                    delta = (expiry_dt - now).days
                    u["days_left"] = delta
                    u["expiring_soon"] = expiry_dt <= warning_threshold
            except Exception:
                pass
        device_id = u.get("device_id")
        u["receipt_count"] = await db.receipts.count_documents({"device_id": device_id}) if device_id else 0
    return {"users": users}


@api_router.post("/admin/users/{user_id}/upgrade")
async def upgrade_user(user_id: str, days: int = Body(..., embed=True), admin_key: str = Query(...)):
    """Upgrade a user to premium (Admin only)."""
    if admin_key != ADMIN_PASSWORD:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    user = await db.users.find_one({"_id": user_id})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    # Calculate new expiration
    current_expires = user.get("subscription_expires_at")
    if current_expires:
        base_date = datetime.fromisoformat(current_expires.replace("Z", "+00:00"))
        if base_date < datetime.now(timezone.utc):
            base_date = datetime.now(timezone.utc)
    else:
        base_date = datetime.now(timezone.utc)
    
    new_expires = base_date + timedelta(days=days)
    
    await db.users.update_one(
        {"_id": user_id},
        {"$set": {
            "account_type": "paid",
            "subscription_expires_at": new_expires.isoformat()
        }}
    )
    
    return {"success": True, "subscription_expires_at": new_expires.isoformat()}


@api_router.post("/admin/users/{user_id}/downgrade")
async def downgrade_user(user_id: str, admin_key: str = Query(None), admin_token: str = Query(None)):
    """Downgrade a user to free (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    result = await db.users.update_one(
        {"_id": user_id},
        {"$set": {
            "account_type": "free",
            "subscription_expires_at": None
        }}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="User not found")
    
    return {"success": True}


class GrantPremiumBody(BaseModel):
    start_date: str
    end_date: str


@api_router.post("/admin/users/{user_id}/grant-premium")
async def grant_premium(user_id: str, body: GrantPremiumBody, admin_key: str = Query(None), admin_token: str = Query(None)):
    """Grant premium with explicit start and end dates (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    user = await db.users.find_one({"_id": user_id})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    try:
        start_dt = datetime.fromisoformat(body.start_date.replace("Z", "+00:00"))
        end_dt   = datetime.fromisoformat(body.end_date.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD.")
    if end_dt <= start_dt:
        raise HTTPException(status_code=400, detail="end_date must be after start_date")
    await db.users.update_one(
        {"_id": user_id},
        {"$set": {"account_type": "paid", "premium_start_date": start_dt.isoformat(), "subscription_expires_at": end_dt.isoformat()}}
    )
    return {"success": True, "premium_start_date": start_dt.isoformat(), "subscription_expires_at": end_dt.isoformat()}


@api_router.post("/admin/users/{user_id}/revoke-premium")
async def revoke_premium(user_id: str, admin_key: str = Query(None), admin_token: str = Query(None)):
    """Revoke premium and clear all subscription dates (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    result = await db.users.update_one(
        {"_id": user_id},
        {"$set": {"account_type": "free", "premium_start_date": None, "subscription_expires_at": None}}
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="User not found")
    return {"success": True}



# ============ DATA EXPORT (PAID USERS ONLY) ============

def check_user_is_paid(user: dict) -> bool:
    """Check if user has active premium subscription."""
    if user.get("account_type") != "paid":
        return False
    
    # Check if subscription is still valid
    expires_at = user.get("subscription_expires_at")
    if expires_at:
        try:
            expires = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if datetime.now(timezone.utc) > expires:
                return False
        except:
            pass
    
    return True


@api_router.get("/export/receipts")
async def export_receipts_excel(user: dict = Depends(get_current_user)):
    """Export user's receipts as Excel file (Paid users only)."""
    
    # Check if user is paid
    if not check_user_is_paid(user):
        raise HTTPException(
            status_code=403, 
            detail="Η εξαγωγή δεδομένων είναι διαθέσιμη μόνο για συνδρομητές apodixxi+"
        )
    
    # Receipts are owned by the account, not the device
    query = receipt_owner_query(user)
    
    receipts = await db.receipts.find(query).sort("date", -1).to_list(1000)
    
    if not receipts:
        raise HTTPException(status_code=404, detail="Δεν βρέθηκαν αποδείξεις")
    
    # Create Excel workbook
    wb = Workbook()
    
    # ===== Sheet 1: Receipts Summary =====
    ws1 = wb.active
    ws1.title = "Αποδείξεις"
    
    # Header styling
    header_fill = PatternFill(start_color="0D9488", end_color="0D9488", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )
    
    # Headers
    headers = ["Ημερομηνία", "Κατάστημα", "ΑΦΜ", "Αρ. Απόδειξης", "Σύνολο (€)", "Αριθμός Προϊόντων"]
    for col, header in enumerate(headers, 1):
        cell = ws1.cell(row=1, column=col, value=header)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center')
        cell.border = border
    
    # Data rows
    for row, receipt in enumerate(receipts, 2):
        ws1.cell(row=row, column=1, value=receipt.get("date", "")).border = border
        ws1.cell(row=row, column=2, value=receipt.get("store_name", "")).border = border
        ws1.cell(row=row, column=3, value=receipt.get("store_vat", "")).border = border
        ws1.cell(row=row, column=4, value=receipt.get("receipt_number", "")).border = border
        total = receipt.get("total", 0)
        ws1.cell(row=row, column=5, value=float(total) if total else 0).border = border
        ws1.cell(row=row, column=5).number_format = '#,##0.00'
        items_count = len(receipt.get("items", []))
        ws1.cell(row=row, column=6, value=items_count).border = border
    
    # Adjust column widths
    ws1.column_dimensions['A'].width = 15
    ws1.column_dimensions['B'].width = 25
    ws1.column_dimensions['C'].width = 15
    ws1.column_dimensions['D'].width = 20
    ws1.column_dimensions['E'].width = 12
    ws1.column_dimensions['F'].width = 18
    
    # ===== Sheet 2: All Products =====
    ws2 = wb.create_sheet("Προϊόντα")
    
    # Headers
    product_headers = ["Ημερομηνία", "Κατάστημα", "Προϊόν", "Ποσότητα", "Τιμή Μονάδας (€)", "Σύνολο (€)"]
    for col, header in enumerate(product_headers, 1):
        cell = ws2.cell(row=1, column=col, value=header)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center')
        cell.border = border
    
    # Data rows
    row_num = 2
    for receipt in receipts:
        date = receipt.get("date", "")
        store = receipt.get("store_name", "")
        for item in receipt.get("items", []):
            ws2.cell(row=row_num, column=1, value=date).border = border
            ws2.cell(row=row_num, column=2, value=store).border = border
            ws2.cell(row=row_num, column=3, value=item.get("description", "")).border = border
            qty = item.get("quantity", 1)
            ws2.cell(row=row_num, column=4, value=float(qty) if qty else 1).border = border
            unit_price = item.get("unit_price", 0)
            ws2.cell(row=row_num, column=5, value=float(unit_price) if unit_price else 0).border = border
            ws2.cell(row=row_num, column=5).number_format = '#,##0.00'
            total_price = item.get("total_price", 0)
            ws2.cell(row=row_num, column=6, value=float(total_price) if total_price else 0).border = border
            ws2.cell(row=row_num, column=6).number_format = '#,##0.00'
            row_num += 1
    
    # Adjust column widths
    ws2.column_dimensions['A'].width = 15
    ws2.column_dimensions['B'].width = 25
    ws2.column_dimensions['C'].width = 40
    ws2.column_dimensions['D'].width = 12
    ws2.column_dimensions['E'].width = 18
    ws2.column_dimensions['F'].width = 12
    
    # ===== Sheet 3: Statistics =====
    ws3 = wb.create_sheet("Στατιστικά")
    
    # Calculate stats
    total_amount = sum(float(r.get("total", 0) or 0) for r in receipts)
    total_items = sum(len(r.get("items", [])) for r in receipts)
    
    # Store breakdown
    store_totals = {}
    for r in receipts:
        store = r.get("store_name", "Άγνωστο")
        amount = float(r.get("total", 0) or 0)
        if store in store_totals:
            store_totals[store]["count"] += 1
            store_totals[store]["amount"] += amount
        else:
            store_totals[store] = {"count": 1, "amount": amount}
    
    # Headers
    ws3.cell(row=1, column=1, value="Συνολικά Στατιστικά").font = Font(bold=True, size=14)
    ws3.cell(row=3, column=1, value="Σύνολο Αποδείξεων:")
    ws3.cell(row=3, column=2, value=len(receipts))
    ws3.cell(row=4, column=1, value="Σύνολο Προϊόντων:")
    ws3.cell(row=4, column=2, value=total_items)
    ws3.cell(row=5, column=1, value="Συνολικά Έξοδα:")
    ws3.cell(row=5, column=2, value=total_amount).number_format = '#,##0.00 €'
    
    ws3.cell(row=7, column=1, value="Ανάλυση ανά Κατάστημα").font = Font(bold=True, size=12)
    
    stat_headers = ["Κατάστημα", "Αριθμός Αποδείξεων", "Σύνολο (€)"]
    for col, header in enumerate(stat_headers, 1):
        cell = ws3.cell(row=8, column=col, value=header)
        cell.fill = header_fill
        cell.font = header_font
        cell.border = border
    
    row_num = 9
    for store, data in sorted(store_totals.items(), key=lambda x: x[1]["amount"], reverse=True):
        ws3.cell(row=row_num, column=1, value=store).border = border
        ws3.cell(row=row_num, column=2, value=data["count"]).border = border
        ws3.cell(row=row_num, column=3, value=data["amount"]).border = border
        ws3.cell(row=row_num, column=3).number_format = '#,##0.00'
        row_num += 1
    
    ws3.column_dimensions['A'].width = 30
    ws3.column_dimensions['B'].width = 20
    ws3.column_dimensions['C'].width = 15
    
    # Save to bytes buffer
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    
    # Generate filename with date
    filename = f"apodixxi_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


@api_router.get("/export/check-access")
async def check_export_access(user: dict = Depends(get_current_user)):
    """Check if user can access export feature."""
    is_paid = check_user_is_paid(user)
    
    return {
        "can_export": is_paid,
        "account_type": user.get("account_type", "free"),
        "subscription_expires_at": user.get("subscription_expires_at"),
        "message": None if is_paid else "Η εξαγωγή δεδομένων είναι διαθέσιμη μόνο για συνδρομητές apodixxi+"
    }



# ============ RECOMMENDATIONS SYSTEM ============

class PromotionCreate(BaseModel):
    title: str
    description: str = ""
    product_name: str = ""
    price: Optional[float] = None
    original_price: Optional[float] = None
    store_name: str = ""
    store_vat: str = ""
    image_url: str = ""
    barcode_code: str = ""
    barcode_image_url: str = ""
    url: str = ""  # External link (store offer page)
    target_categories: List[str] = []
    target_stores: List[str] = []
    target_all_users: bool = True
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    priority: int = 0  # Higher = shown first


@api_router.get("/recommendations")
async def get_recommendations(
    current_user: Optional[dict] = Depends(get_optional_user),
    limit: int = Query(5, ge=1, le=20),
    location: str = Query("dashboard")  # dashboard, after_save, compare
):
    """Get personalized recommendations for a user."""
    owner_q = receipt_owner_query(current_user)
    recommendations = []
    
    # 1. Get active admin promotions
    now = datetime.now(timezone.utc).isoformat()
    promotions = await db.promotions.find({
        "is_active": True,
        "$or": [
            {"start_date": {"$in": [None, ""]}},
            {"start_date": {"$exists": False}},
            {"start_date": {"$lte": now}}
        ]
    }).sort("priority", -1).to_list(None)

    # Collect user's purchased mainCategories for category-targeted promotions
    user_receipts = await db.receipts.find(
        owner_q,
        {"items.mainCategory": 1}
    ).to_list(200)
    user_categories: set = set()
    for receipt in user_receipts:
        for item in receipt.get("items", []):
            cat = item.get("mainCategory")
            if cat:
                user_categories.add(cat)
    
    # Split promotions into two buckets: matching (user's categories) and general
    # All promotions are shown to ALL users — matching ones appear first (higher priority)
    matching_promos = []
    general_promos = []
    for promo in promotions:
        # Check end date
        if promo.get("end_date") and promo["end_date"] < now:
            continue
        target_cats = promo.get("target_categories", [])
        # A promotion "matches" if it has specific categories and the user bought in them
        if target_cats and user_categories.intersection(set(target_cats)):
            matching_promos.append(promo)
        else:
            general_promos.append(promo)

    # Show matching promotions first, then general ones — all users see all promotions
    # Every qualifying, in-window promotion is shown (no cap); limit only caps the
    # auto-generated extras appended further below.
    for promo in matching_promos + general_promos:
        recommendations.append({
            "id": promo["_id"],
            "type": "promotion",
            "title": promo.get("title", ""),
            "description": promo.get("description", ""),
            "product_name": promo.get("product_name", ""),
            "price": promo.get("price"),
            "original_price": promo.get("original_price"),
            "store_name": promo.get("store_name", ""),
            "image_url": promo.get("image_url", ""),
            "barcode_code": promo.get("barcode_code", ""),
            "barcode_image_url": promo.get("barcode_image_url", ""),
            "url": promo.get("url", ""),
            "is_sponsored": True
        })
    
    # All admin promotions added so far must always survive; limit only caps the
    # auto-generated extras that follow, so many promotions never starve the extras.
    num_promotions = len(recommendations)
    auto_cap = num_promotions + limit

    # 2. Generate automatic recommendations based on purchase history
    if len(recommendations) < auto_cap:
        # Get user's frequent products
        pipeline = [
            {"$match": owner_q},
            {"$unwind": "$items"},
            {"$group": {
                "_id": {"$toUpper": "$items.description"},
                "count": {"$sum": 1},
                "avg_price": {"$avg": "$items.unit_price"},
                "last_store": {"$last": "$store_name"},
                "last_price": {"$last": "$items.unit_price"}
            }},
            {"$match": {"count": {"$gte": 2}}},  # Products bought at least twice
            {"$sort": {"count": -1}},
            {"$limit": 10}
        ]
        frequent_products = await db.receipts.aggregate(pipeline).to_list(10)
        
        # Find better prices for frequent products
        for product in frequent_products:
            if len(recommendations) >= auto_cap:
                break
            
            product_name = product["_id"]
            last_price = product.get("last_price", 0)
            last_store = product.get("last_store", "")
            
            # Search for this product in other receipts with lower price
            better_price = await db.receipts.find_one({
                "items.description": {"$regex": product_name[:20], "$options": "i"},
                "store_name": {"$ne": last_store}
            }, sort=[("items.unit_price", 1)])
            
            if better_price:
                for item in better_price.get("items", []):
                    if product_name[:15].upper() in item.get("description", "").upper():
                        item_price = item.get("unit_price", 0)
                        if item_price and item_price < last_price * 0.95:  # At least 5% cheaper
                            savings = round(last_price - item_price, 2)
                            recommendations.append({
                                "id": f"auto_{product_name[:10]}",
                                "type": "price_alert",
                                "title": f"Εξοικονόμηση €{savings}!",
                                "description": f"Το {product_name[:30]} είναι φθηνότερο στο {better_price.get('store_name', '')}",
                                "product_name": product_name,
                                "price": item_price,
                                "original_price": last_price,
                                "store_name": better_price.get("store_name", ""),
                                "is_sponsored": False
                            })
                            break
    
    # 3. Add store-based recommendations
    if len(recommendations) < auto_cap and location == "dashboard":
        # Get user's most visited store
        store_pipeline = [
            {"$match": owner_q},
            {"$group": {"_id": "$store_name", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 1}
        ]
        top_store = await db.receipts.aggregate(store_pipeline).to_list(1)
        
        if top_store:
            store_name = top_store[0]["_id"]
            visit_count = top_store[0]["count"]
            
            recommendations.append({
                "id": f"store_{store_name[:10]}",
                "type": "insight",
                "title": f"Τακτικός πελάτης {store_name}",
                "description": f"Έχετε {visit_count} επισκέψεις. Δείτε τις τελευταίες προσφορές!",
                "store_name": store_name,
                "is_sponsored": False
            })
    
    # Return every qualifying promotion plus the (capped) auto-generated extras.
    # Do NOT truncate to limit here, otherwise promotions would be cut again.
    return {
        "recommendations": recommendations,
        "total": len(recommendations)
    }


@api_router.get("/recommendations/after-save")
async def get_after_save_recommendations(
    receipt_id: str = Query(...),
    limit: int = Query(3),
    current_user: Optional[dict] = Depends(get_optional_user)
):
    """Get recommendations after saving a receipt."""
    recommendations = []
    
    # Get the saved receipt (must belong to the authenticated account)
    receipt = await db.receipts.find_one(
        {"$and": [receipt_owner_query(current_user), {"id": receipt_id}]}
    )
    if not receipt:
        return {"recommendations": [], "total": 0}
    
    store_name = receipt.get("store_name", "")
    items = receipt.get("items", [])
    
    # Find items that could be cheaper elsewhere
    for item in items[:5]:  # Check first 5 items
        item_desc = item.get("description", "")
        item_price = item.get("unit_price", 0)
        
        if not item_desc or not item_price:
            continue
        
        # Search for cheaper alternatives
        search_term = item_desc[:20].upper()
        
        pipeline = [
            {"$unwind": "$items"},
            {"$match": {
                "store_name": {"$ne": store_name},
                "items.description": {"$regex": search_term, "$options": "i"},
                "items.unit_price": {"$lt": item_price * 0.9}  # At least 10% cheaper
            }},
            {"$sort": {"items.unit_price": 1}},
            {"$limit": 1}
        ]
        
        cheaper = await db.receipts.aggregate(pipeline).to_list(1)
        
        if cheaper and len(recommendations) < limit:
            cheaper_item = cheaper[0]
            cheaper_price = cheaper_item["items"]["unit_price"]
            savings = round(item_price - cheaper_price, 2)
            
            recommendations.append({
                "id": f"save_{item_desc[:10]}",
                "type": "price_comparison",
                "title": f"Ήξερες ότι...",
                "description": f"Το \"{item_desc[:25]}\" είναι €{savings} φθηνότερο στο {cheaper_item.get('store_name', '')}",
                "product_name": item_desc,
                "price": cheaper_price,
                "original_price": item_price,
                "store_name": cheaper_item.get("store_name", ""),
                "savings": savings,
                "is_sponsored": False
            })
    
    return {
        "recommendations": recommendations,
        "total": len(recommendations)
    }


# ============ ADMIN PROMOTIONS MANAGEMENT ============

@api_router.post("/admin/promotions")
async def create_promotion(
    promo: PromotionCreate,
    admin_key: str = Query(None),
    admin_token: str = Query(None)
):
    """Create a new promotion (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    promotion = {
        "_id": str(uuid.uuid4()),
        "title": promo.title,
        "description": promo.description,
        "product_name": promo.product_name,
        "price": promo.price,
        "original_price": promo.original_price,
        "store_name": promo.store_name,
        "store_vat": promo.store_vat,
        "image_url": promo.image_url,
        "barcode_code": promo.barcode_code,
        "barcode_image_url": promo.barcode_image_url,
        "url": promo.url,
        "target_categories": promo.target_categories,
        "target_stores": promo.target_stores,
        "target_all_users": promo.target_all_users,
        "start_date": promo.start_date,
        "end_date": promo.end_date,
        "priority": promo.priority,
        "is_active": True,
        "views_count": 0,
        "clicks_count": 0,
        "created_at": datetime.now(timezone.utc).isoformat()
    }
    
    await db.promotions.insert_one(promotion)
    
    return {"success": True, "promotion": promotion}


@api_router.post("/admin/promotions/bulk-import")
async def bulk_import_promotions(
    file: UploadFile = File(...),
    admin_key: str = Query(None),
    admin_token: str = Query(None)
):
    """Bulk-import promotions from an uploaded .xlsx (Admin only).
    Upsert keyed on (product_name + store_name): existing -> update, new -> create.
    Per-row validation: invalid rows are skipped and reported."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")

    if not file.filename or not file.filename.lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Απαιτείται αρχείο .xlsx")

    from openpyxl import load_workbook
    contents = await file.read()
    try:
        wb = load_workbook(io.BytesIO(contents), data_only=True, read_only=True)
    except Exception:
        raise HTTPException(status_code=400, detail="Μη έγκυρο αρχείο Excel")
    ws = wb.active

    def _norm(s):
        return re.sub(r"[\s\(\)€:.\-_/]+", "", str(s or "").strip().lower())

    HEADER_MAP = {
        "τίτλοςπροώθησης": "title", "τίτλος": "title",
        "περιγραφή": "description",
        "όνομαπροϊόντος": "product_name", "προϊόν": "product_name",
        "τιμήπροσφοράς": "price", "τιμή": "price",
        "αρχικήτιμή": "original_price",
        "κατάστημα": "store_name",
        "urlεικόνας": "image_url", "εικόνα": "image_url",
        "urlπροσφορά": "url", "urlπροσφοράς": "url", "url": "url",
        "ημνίαέναρξης": "start_date", "ημερομηνίαέναρξης": "start_date",
        "ημνίαλήξης": "end_date", "ημερομηνίαλήξης": "end_date",
    }

    rows = ws.iter_rows(values_only=True)
    try:
        header_row = next(rows)
    except StopIteration:
        return {"success": True, "created": 0, "updated": 0, "skipped": 0, "errors": []}

    col_field = {}
    for idx, h in enumerate(header_row):
        key = _norm(h)
        if key in HEADER_MAP:
            col_field[idx] = HEADER_MAP[key]

    def _parse_price(v):
        if v is None or str(v).strip() == "":
            return None
        return round(float(str(v).strip().replace("€", "").replace(",", ".")), 2)

    created = updated = skipped = 0
    errors = []
    row_num = 1

    for row in rows:
        row_num += 1
        if row is None or all((c is None or str(c).strip() == "") for c in row):
            continue
        data = {field: (row[idx] if idx < len(row) else None) for idx, field in col_field.items()}

        title = str(data.get("title") or "").strip()
        product_name = str(data.get("product_name") or "").strip()
        store_name = str(data.get("store_name") or "").strip()

        if not title and not product_name:
            skipped += 1
            errors.append({"row": row_num, "reason": "Λείπει τίτλος και όνομα προϊόντος"})
            continue

        try:
            price = _parse_price(data.get("price"))
        except (ValueError, TypeError):
            skipped += 1
            errors.append({"row": row_num, "reason": "Μη έγκυρη τιμή προσφοράς"})
            continue
        try:
            original_price = _parse_price(data.get("original_price"))
        except (ValueError, TypeError):
            original_price = None

        fields = {
            "title": title or product_name,
            "description": str(data.get("description") or "").strip(),
            "product_name": product_name,
            "price": price,
            "original_price": original_price,
            "store_name": store_name,
            "store_vat": "",
            "image_url": str(data.get("image_url") or "").strip(),
            "barcode_code": "",
            "barcode_image_url": "",
            "url": str(data.get("url") or "").strip(),
            "target_categories": [],
            "target_stores": [],
            "target_all_users": True,
            "start_date": str(data.get("start_date")).strip() if data.get("start_date") not in (None, "") else None,
            "end_date": str(data.get("end_date")).strip() if data.get("end_date") not in (None, "") else None,
            "priority": 0,
            "is_active": True,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

        try:
            if product_name:
                result = await db.promotions.update_one(
                    {"product_name": product_name, "store_name": store_name},
                    {"$set": fields,
                     "$setOnInsert": {"_id": str(uuid.uuid4()), "views_count": 0,
                                      "clicks_count": 0,
                                      "created_at": datetime.now(timezone.utc).isoformat()}},
                    upsert=True,
                )
                if result.upserted_id is not None:
                    created += 1
                else:
                    updated += 1
            else:
                await db.promotions.insert_one({**fields, "_id": str(uuid.uuid4()),
                                                "views_count": 0, "clicks_count": 0,
                                                "created_at": datetime.now(timezone.utc).isoformat()})
                created += 1
        except Exception as e:
            skipped += 1
            errors.append({"row": row_num, "reason": f"Σφάλμα αποθήκευσης: {str(e)[:80]}"})

    return {"success": True, "created": created, "updated": updated,
            "skipped": skipped, "errors": errors}


@api_router.get("/admin/promotions")
async def list_promotions(
    admin_key: str = Query(None),
    admin_token: str = Query(None),
    status: str = Query("all", pattern="^(all|active|inactive)$"),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=200)
):
    """List all promotions (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    query = {}
    if status != "all":
        # Stored dates can be ISO dates or timestamps. Invalid/missing expiry
        # does not turn an otherwise enabled promotion into an expired one.
        expiry = {"$convert": {
            "input": "$end_date", "to": "date", "onError": None, "onNull": None
        }}
        expired = {"$and": [
            {"$ne": [expiry, None]},
            {"$lt": [expiry, datetime.now(timezone.utc)]},
        ]}
        active = {"$and": [{"$eq": ["$is_active", True]}, {"$not": [expired]}]}
        query = {"$expr": active if status == "active" else {"$not": [active]}}
    total = await db.promotions.count_documents(query)
    promotions = await db.promotions.find(query).sort(
        [("created_at", -1), ("_id", 1)]
    ).skip(skip).limit(limit).to_list(limit)
    return {"promotions": promotions, "total": total, "skip": skip, "limit": limit}


class PromotionBulkDelete(BaseModel):
    ids: List[str] = Field(..., min_length=1, max_length=500)


@api_router.post("/admin/promotions/bulk-delete")
async def delete_selected_promotions(
    body: PromotionBulkDelete,
    admin_key: str = Query(None),
    admin_token: str = Query(None)
):
    """Delete only explicitly selected promotion IDs, never an unbounded filter."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    ids = list(dict.fromkeys(body.ids))
    if any(not value.strip() or value != value.strip() or len(value) > 128 for value in ids):
        raise HTTPException(status_code=400, detail="Μη έγκυρη επιλογή προσφορών.")
    result = await db.promotions.delete_many({"_id": {"$in": ids}})
    return {
        "success": True, "requested": len(ids), "deleted": result.deleted_count,
        "not_found": len(ids) - result.deleted_count,
    }


@api_router.patch("/admin/promotions/{promo_id}")
async def update_promotion(
    promo_id: str,
    updates: dict = Body(...),
    admin_key: str = Query(None),
    admin_token: str = Query(None)
):
    """Update a promotion (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    # Remove _id from updates if present
    updates.pop("_id", None)
    updates["updated_at"] = datetime.now(timezone.utc).isoformat()
    
    result = await db.promotions.update_one(
        {"_id": promo_id},
        {"$set": updates}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Promotion not found")
    
    return {"success": True}


@api_router.delete("/admin/promotions/{promo_id}")
async def delete_promotion(
    promo_id: str, 
    admin_key: str = Query(None),
    admin_token: str = Query(None)
):
    """Delete a promotion (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    result = await db.promotions.delete_one({"_id": promo_id})
    
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Promotion not found")
    
    return {"success": True}


@api_router.delete("/admin/promotions-purge")
async def purge_promotions_bulk(
    store_name: str = Query("__ALL__"),
    keep_count: int = Query(10),
    admin_key: str = Query(None),
    admin_token: str = Query(None)
):
    """Bulk-delete excess promotions, keeping only the keep_count most recent per store.
    Pass store_name=__ALL__ to clean all stores in one shot."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")

    query = {} if store_name == "__ALL__" else {"store_name": store_name}
    all_promos = await db.promotions.find(
        query, {"_id": 1, "created_at": 1, "store_name": 1}
    ).sort("created_at", -1).to_list(None)

    by_store = {}
    for p in all_promos:
        s = p.get("store_name", "?")
        if s not in by_store:
            by_store[s] = []
        by_store[s].append(p["_id"])

    to_delete = []
    for s, ids in by_store.items():
        to_delete.extend(ids[keep_count:])

    if not to_delete:
        return {"success": True, "deleted": 0, "kept": {s: len(v) for s, v in by_store.items()}}

    result = await db.promotions.delete_many({"_id": {"$in": to_delete}})
    kept = {s: min(len(v), keep_count) for s, v in by_store.items()}
    return {"success": True, "deleted": result.deleted_count, "kept": kept}


@api_router.post("/recommendations/{rec_id}/click")
async def track_recommendation_click(rec_id: str):
    """Track when a user clicks on a recommendation."""
    await db.promotions.update_one(
        {"_id": rec_id},
        {"$inc": {"clicks_count": 1}}
    )
    return {"success": True}


@api_router.post("/recommendations/{rec_id}/view")
async def track_recommendation_view(rec_id: str):
    """Track when a recommendation is viewed."""
    await db.promotions.update_one(
        {"_id": rec_id},
        {"$inc": {"views_count": 1}}
    )
    return {"success": True}




@api_router.post("/devices/register")
async def register_device(
    input: DeviceRegister,
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    # Try to get user from JWT token
    user_email = ""
    user_id = None
    if credentials and credentials.credentials:
        try:
            payload = verify_token(credentials.credentials)
            user_email = payload.get("email", "")
            user_id = payload.get("sub")
            logger.info(f"[devices/register] User authenticated: {user_email}")
        except Exception as e:
            logger.debug(f"[devices/register] No valid token: {e}")
    
    existing = await db.devices.find_one({"device_id": input.device_id}, {"_id": 0})
    if existing:
        update_data = {"language": input.language, "last_seen": datetime.now(timezone.utc).isoformat()}
        if user_email:
            update_data["user_email"] = user_email
        if user_id:
            update_data["user_id"] = user_id
        await db.devices.update_one({"device_id": input.device_id}, {"$set": update_data})
        
        # Also update user's device_id if authenticated
        if user_email:
            await db.users.update_one(
                {"email": user_email.lower()},
                {"$set": {"device_id": input.device_id}}
            )
            logger.info(f"[devices/register] Linked device {input.device_id} to user {user_email}")
        
        return {"status": "updated", "device_id": input.device_id}
    
    doc = {
        "device_id": input.device_id,
        "language": input.language,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "last_seen": datetime.now(timezone.utc).isoformat()
    }
    if user_email:
        doc["user_email"] = user_email
    if user_id:
        doc["user_id"] = user_id
    await db.devices.insert_one(doc)
    
    # Also update user's device_id if authenticated
    if user_email:
        await db.users.update_one(
            {"email": user_email.lower()},
            {"$set": {"device_id": input.device_id}}
        )
        logger.info(f"[devices/register] Linked device {input.device_id} to user {user_email}")
    
    return {"status": "registered", "device_id": input.device_id}


@api_router.post("/receipts/import-url")
async def import_receipt_from_url(
    input: URLImportInput,
    current_user: dict = Depends(get_current_user)
):
    url = input.url.strip()
    provider = detect_provider(url)
    
    # Receipt belongs to the authenticated account (login is required to scan).
    user_email = (current_user.get("email") or "").lower()
    user_id = current_user.get("_id")
    
    logger.info(f"[import-url] Processing URL: {url[:50]}... | user_email: {user_email}")

    if provider == 'epsilon_digital':
        # Check for duplicates even for epsilon digital
        if not input.force_import:
            existing = await db.receipts.find_one({"source_url": url, "device_id": input.device_id})
            if existing:
                existing.pop("_id", None)
                return {
                    "status": "duplicate",
                    "message": "Αυτή η απόδειξη έχει ήδη εισαχθεί.",
                    "existing_receipt": existing,
                    "url": url
                }
        return {"status": "webview_required", "url": url, "message": "This receipt requires WebView import. Opening in-app browser..."}

    if provider == 'unknown':
        raise HTTPException(status_code=400, detail="Unknown receipt provider. Supported: aade.gr, eskap.gr, iview.gr, e-invoicing.gr, entersoftone.gr, einvoice.impact.gr, einvoice-portal.s1ecos.gr")

    # Check for duplicate receipt by URL
    if not input.force_import:
        existing = await db.receipts.find_one({"source_url": url, "device_id": input.device_id})
        if existing:
            existing.pop("_id", None)
            return {
                "status": "duplicate",
                "message": "Αυτή η απόδειξη έχει ήδη εισαχθεί.",
                "existing_receipt": existing,
                "url": url
            }

    try:
        if provider == 'entersoft':
            html = await fetch_entersoft_invoice(url)
            receipt_data = parse_entersoft(html, url)
        elif provider == 'peppol':
            html_content = await fetch_peppol_invoice(url)
            receipt_data = parse_peppol_html(html_content, url)
        elif provider == 'impact':
            html = await fetch_html(url)
            receipt_data = parse_impact(html, url)
        elif provider == 'aade':
            html = await fetch_html(url)
            receipt_data = parse_aade_receipt(html, url)
        elif provider == 'eskap':
            html = await fetch_html(url)
            receipt_data = parse_eskap_receipt(html, url)
        elif provider == 'iview':
            receipt_data = await fetch_iview_invoice(url)
        else:
            raise HTTPException(status_code=400, detail="Parser not available for this provider")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[import-url] Parser error for provider={provider}: {e}")
        raise HTTPException(status_code=422, detail=f"Σφάλμα ανάλυσης απόδειξης ({provider}): {str(e)}")

    if provider == 'aade':
        import math

        if (not receipt_data
                or not receipt_data.get("store_name", "").strip()
                or not re.fullmatch(r'[0-9]{9}', receipt_data.get("store_vat", ""))
                or not math.isfinite(receipt_data.get("total", 0))
                or receipt_data.get("total", 0) <= 0):
            raise HTTPException(
                status_code=400,
                detail="Δεν βρέθηκαν έγκυρα στοιχεία ΑΑΔΕ: επωνυμία, ΑΦΜ εκδότη και συνολικό ποσό.",
            )
    elif provider == 'iview':
        import math

        if (not receipt_data
                or not receipt_data.get("store_name", "").strip()
                or not re.fullmatch(r'[0-9]{9}', receipt_data.get("store_vat", ""))
                or not math.isfinite(receipt_data.get("total", 0))
                or receipt_data.get("total", 0) <= 0
                or not receipt_data.get("items")):
            raise HTTPException(
                status_code=400,
                detail="Δεν βρέθηκαν έγκυρα στοιχεία iView: επωνυμία, ΑΦΜ εκδότη, ποσό και προϊόντα.",
            )
    elif provider == 'eskap':
        import math

        if (not receipt_data
                or not receipt_data.get("store_name", "").strip()
                or not re.fullmatch(r'[0-9]{9}', receipt_data.get("store_vat", ""))
                or not math.isfinite(receipt_data.get("total", 0))
                or receipt_data.get("total", 0) <= 0
                or not receipt_data.get("items")):
            raise HTTPException(
                status_code=400,
                detail="Δεν βρέθηκαν έγκυρα στοιχεία ESKAP: επωνυμία, ΑΦΜ εκδότη, ποσό και προϊόντα.",
            )
    elif not receipt_data or not receipt_data.get("items"):
        raise HTTPException(status_code=400, detail="Could not parse any products from this receipt")

    # apodixxi+ premium: recognize the store from this user's private VAT list
    # Preserve AADE's legal issuer name verbatim rather than replacing it with
    # a user's private store nickname.
    if provider != 'aade':
        await apply_personal_store_mapping(receipt_data, current_user)

    # Signal to the app whether this store's VAT is recognized (global, approved,
    # or this user's personal mapping). If not, the app prompts the user to submit
    # the store for review instead of importing silently under a raw name.
    _clean_vat = re.sub(r'\D', '', receipt_data.get("store_vat", "") or "")
    store_recognized = False
    if _clean_vat:
        if _clean_vat in STORE_VAT_MAPPING or _clean_vat in APPROVED_VAT_MAPPING:
            store_recognized = True
        else:
            _personal = await get_personal_vat_mapping(user_id)
            if _clean_vat in _personal:
                store_recognized = True

    # My Market branches can issue receipts under VAT numbers not yet listed.
    # The parser already canonicalized the issuer name through known keywords.
    if not store_recognized and is_recognized_mymarket_name(
        receipt_data.get("store_name", "")
    ):
        receipt_data["store_name"] = "MY MARKET"
        store_recognized = True

    receipt_data["user_email"] = user_email
    receipt_data["receipt_url"] = url

    receipt = ReceiptData(device_id=input.device_id, **receipt_data)
    doc = receipt.dict()
    doc["user_id"] = user_id
    doc["user_email"] = user_email
    await db.receipts.insert_one(doc)

    enriched = await index_products_with_categories(
        items=receipt_data["items"],
        store_name=receipt_data["store_name"],
        store_vat=receipt_data["store_vat"],
        receipt_date=receipt_data["date"],
        receipt_id=doc["id"],
        user_email=user_email,
    )
    if enriched:
        await db.receipts.update_one({"id": doc["id"]}, {"$set": {"items": enriched}})

    doc.pop("_id", None)
    return {
        "status": "success",
        "receipt": doc,
        "store_recognized": store_recognized,
        "store_vat": _clean_vat,
        "store_name": receipt_data.get("store_name", ""),
    }


# ── Helper: index products into the products collection with AI categories ──

async def index_products_with_categories(
    items: list,
    store_name: str,
    store_vat: str,
    receipt_date: str,
    receipt_id: str,
    user_email: str = "",
) -> list:
    """Batch-classify all items and upsert them in the products collection.
    Returns the items list with mainCategory / subCategory filled in.
    """
    descriptions = [
        item.get("description", "") if isinstance(item, dict) else getattr(item, "description", "")
        for item in items
        if (item.get("description", "") if isinstance(item, dict) else getattr(item, "description", ""))
    ]

    # Batch AI classification (one call for up to 30 items)
    cat_map: dict = {}
    if descriptions and AI_AVAILABLE:
        try:
            cat_map = await batch_classify_products(descriptions)
        except Exception as e:
            logger.warning(f"Batch classification failed, using defaults: {e}")

    enriched_items: list = []
    for item in items:
        if isinstance(item, dict):
            desc = item.get("description", "")
            total_val = item.get("total_value", 0)
            unit_price_val = item.get("unit_price", 0)
            qty = item.get("quantity", 1)
            code = item.get("code", "")
            unit = item.get("unit", "")
            vat_pct = item.get("vat_percent", 0)
        else:
            desc = getattr(item, "description", "")
            total_val = getattr(item, "total_value", 0)
            unit_price_val = getattr(item, "unit_price", 0)
            qty = getattr(item, "quantity", 1)
            code = getattr(item, "code", "")
            unit = getattr(item, "unit", "")
            vat_pct = getattr(item, "vat_percent", 0)

        cats = cat_map.get(desc, {"mainCategory": DEFAULT_MAIN_CATEGORY, "subCategory": DEFAULT_SUB_CATEGORY})
        main_cat = cats.get("mainCategory", DEFAULT_MAIN_CATEGORY)
        sub_cat = cats.get("subCategory", DEFAULT_SUB_CATEGORY)

        # Write mainCategory/subCategory back into the item dict
        if isinstance(item, dict):
            item["mainCategory"] = main_cat
            item["subCategory"] = sub_cat
        else:
            item.mainCategory = main_cat
            item.subCategory = sub_cat

        enriched_items.append(item)

        # Upsert into products collection
        set_doc: dict = {
            "description": desc,
            "code": code,
            "store_name": store_name,
            "store_vat": store_vat,
            "last_price": total_val,
            "last_unit_price": unit_price_val,
            "last_date": receipt_date,
            "unit": unit,
            "vat_percent": vat_pct,
            "mainCategory": main_cat,
            "subCategory": sub_cat,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if user_email:
            set_doc["user_email"] = user_email

        await db.products.update_one(
            {"description": desc, "store_name": store_name},
            {
                "$set": set_doc,
                "$push": {
                    "price_history": {
                        "price": total_val,
                        "unit_price": unit_price_val,
                        "date": receipt_date,
                        "quantity": qty,
                        "receipt_id": receipt_id,
                    }
                },
            },
            upsert=True,
        )

    return enriched_items


@api_router.post("/receipts/import-xml")
async def import_receipt_from_xml(
    device_id: str = Form(...),
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user)
):
    content = await file.read()
    xml_str = content.decode('utf-8')
    receipt_data = parse_mydata_xml(xml_str)

    if not receipt_data["items"]:
        raise HTTPException(status_code=400, detail="Could not parse any products from this XML")

    # apodixxi+ premium: recognize the store from this user's private VAT list
    await apply_personal_store_mapping(receipt_data, current_user)

    receipt = ReceiptData(device_id=device_id, **receipt_data)
    doc = receipt.dict()
    doc["user_id"] = current_user.get("_id")
    doc["user_email"] = (current_user.get("email") or "").lower()
    await db.receipts.insert_one(doc)

    enriched = await index_products_with_categories(
        items=receipt_data["items"],
        store_name=receipt_data["store_name"],
        store_vat=receipt_data["store_vat"],
        receipt_date=receipt_data["date"],
        receipt_id=doc["id"],
    )
    if enriched:
        await db.receipts.update_one({"id": doc["id"]}, {"$set": {"items": enriched}})

    doc.pop("_id", None)
    return {"status": "success", "receipt": doc}


@api_router.post("/receipts/import-webview")
async def import_receipt_from_webview(
    input: WebViewExtractedData,
    current_user: dict = Depends(get_current_user)
):
    """Import receipt from WebView DOM extraction (Epsilon Digital stores)."""
    receipt_data = parse_webview_extracted(
        raw_text=input.raw_text,
        items_from_dom=input.items,
        store_hint=input.store_name,
        source_url=input.url,
        found_final_total=input.found_final_total,
        store_vat=input.store_vat,
    )

    if not receipt_data["items"]:
        raise HTTPException(status_code=400, detail="Could not parse any products from the extracted data")

    # apodixxi+ premium: recognize the store from this user's private VAT list
    await apply_personal_store_mapping(receipt_data, current_user)

    receipt = ReceiptData(device_id=input.device_id, **receipt_data)
    doc = receipt.dict()
    doc["user_id"] = current_user.get("_id")
    doc["user_email"] = (current_user.get("email") or "").lower()
    await db.receipts.insert_one(doc)

    enriched = await index_products_with_categories(
        items=receipt_data["items"],
        store_name=receipt_data["store_name"],
        store_vat=receipt_data["store_vat"],
        receipt_date=receipt_data["date"],
        receipt_id=doc["id"],
    )
    if enriched:
        await db.receipts.update_one({"id": doc["id"]}, {"$set": {"items": enriched}})

    doc.pop("_id", None)
    return {"status": "success", "receipt": doc}


@api_router.post("/receipts/import-epsilon-pdf")
async def import_receipt_from_epsilon_pdf(
    input: EpsilonPdfImportInput,
    current_user: dict = Depends(get_current_user)
):
    """Import a PDF read from the authenticated Epsilon WebView session."""
    if not input.url.startswith("https://"):
        raise HTTPException(status_code=400, detail="A secure source link is required.")
    try:
        pdf_bytes = base64.b64decode(input.pdf_base64, validate=True)
    except (ValueError, base64.binascii.Error):
        raise HTTPException(status_code=400, detail="The PDF upload was not valid.")
    if not pdf_bytes or len(pdf_bytes) > 8 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="This PDF is empty or larger than 8 MB.")
    try:
        receipt_data = parse_epsilon_pdf_receipt(pdf_bytes, input.url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    await apply_personal_store_mapping(receipt_data, current_user)
    receipt = ReceiptData(device_id=input.device_id, **receipt_data)
    doc = receipt.dict()
    doc["user_id"] = current_user.get("_id")
    doc["user_email"] = (current_user.get("email") or "").lower()
    await db.receipts.insert_one(doc)

    enriched = await index_products_with_categories(
        items=receipt_data["items"],
        store_name=receipt_data["store_name"],
        store_vat=receipt_data["store_vat"],
        receipt_date=receipt_data["date"],
        receipt_id=doc["id"],
    )
    if enriched:
        await db.receipts.update_one({"id": doc["id"]}, {"$set": {"items": enriched}})
    doc.pop("_id", None)
    return {"status": "success", "receipt": doc}


@api_router.post("/receipts/manual")
async def create_manual_receipt(
    input: ManualReceiptInput,
    current_user: dict = Depends(get_current_user)
):
    receipt_data = {
        "store_name": input.store_name,
        "store_address": "",
        "store_vat": "",
        "receipt_number": "",
        "date": input.date,
        "payment_method": input.payment_method,
        "items": [item.dict() for item in input.items],
        "subtotal": input.total,
        "discount_total": 0.0,
        "total": input.total,
        "vat_total": 0.0,
        "net_total": input.total,
        "source_url": "",
        "source_type": "manual",
        "provider": "Manual Entry"
    }
    receipt = ReceiptData(device_id=input.device_id, **receipt_data)
    doc = receipt.dict()
    doc["user_id"] = current_user.get("_id")
    doc["user_email"] = (current_user.get("email") or "").lower()
    await db.receipts.insert_one(doc)

    enriched = await index_products_with_categories(
        items=receipt_data["items"],
        store_name=input.store_name,
        store_vat="",
        receipt_date=input.date,
        receipt_id=doc["id"],
    )
    if enriched:
        await db.receipts.update_one({"id": doc["id"]}, {"$set": {"items": enriched}})

    doc.pop("_id", None)
    return {"status": "success", "receipt": doc}


@api_router.get("/receipts")
async def get_receipts(
    skip: int = 0,
    limit: int = 50,
    search: str = "",
    current_user: dict = Depends(get_current_user)
):
    query = receipt_owner_query(current_user)
    if search:
        query = {"$and": [query, {"$or": [
            {"store_name": {"$regex": search, "$options": "i"}},
            {"items.description": {"$regex": search, "$options": "i"}}
        ]}]}
    # Sort by the printed purchase date (`date`), falling back to the scan date
    # (`created_at`). `date` is a string in mixed formats, so parse it in Python
    # to get a correct chronological order, then paginate the sorted result.
    all_receipts = await db.receipts.find(query, {"_id": 0}).to_list(10000)

    def _receipt_sort_key(r):
        ds = (r.get("date") or "").strip()
        if ds:
            for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d.%m.%Y"):
                try:
                    return datetime.strptime(ds[:10], fmt)
                except Exception:
                    pass
        ca = (r.get("created_at") or "")
        if ca:
            try:
                return datetime.fromisoformat(ca.replace("Z", "+00:00")).replace(tzinfo=None)
            except Exception:
                pass
        return datetime.min

    all_receipts.sort(key=_receipt_sort_key, reverse=True)
    total = len(all_receipts)
    page = all_receipts[skip: skip + limit]
    # Sanitize all float values to prevent JSON serialization errors
    sanitized_receipts = [sanitize_receipt_data(r) for r in page]
    return {"receipts": sanitized_receipts, "total": total}


# IMPORTANT: This must come BEFORE /receipts/{receipt_id} to avoid path conflict
@api_router.get("/receipts/by-store")
async def get_receipts_by_store(
    store_name: str = Query(...),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    current_user: dict = Depends(get_current_user)
):
    """Get all receipts from a specific store."""
    query = {
        "$and": [
            receipt_owner_query(current_user),
            {"store_name": {"$regex": f"^{store_name}$", "$options": "i"}}
        ]
    }
    
    total = await db.receipts.count_documents(query)
    receipts = await db.receipts.find(query, {"_id": 0}).sort("created_at", -1).skip(skip).limit(limit).to_list(limit)
    sanitized_receipts = [sanitize_receipt_data(r) for r in receipts]
    
    return {
        "store_name": store_name,
        "total": total,
        "receipts": sanitized_receipts
    }


@api_router.get("/receipts/{receipt_id}")
async def get_receipt(receipt_id: str, current_user: dict = Depends(get_current_user)):
    receipt = await db.receipts.find_one(
        {"$and": [receipt_owner_query(current_user), {"id": receipt_id}]},
        {"_id": 0}
    )
    if not receipt:
        raise HTTPException(status_code=404, detail="Receipt not found")
    # Sanitize float values
    return sanitize_receipt_data(receipt)


@api_router.delete("/receipts/{receipt_id}")
async def delete_receipt(receipt_id: str, current_user: dict = Depends(get_current_user)):
    result = await db.receipts.delete_one(
        {"$and": [receipt_owner_query(current_user), {"id": receipt_id}]}
    )
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Receipt not found")
    return {"status": "deleted"}


@api_router.get("/products/search")
async def search_products(q: str = Query(..., min_length=2), device_id: str = Query("")):
    query = {"description": {"$regex": q, "$options": "i"}}
    products = await db.products.find(query, {"_id": 0}).limit(50).to_list(50)
    return {"products": products}


@api_router.get("/products/compare")
async def compare_product_prices(
    q: str = Query(..., min_length=2),
    current_user: Optional[dict] = Depends(get_optional_user),
):
    rx = {"$regex": re.escape(q), "$options": "i"}

    # Allow-list of approved supermarket VATs: the pre-loaded known-store mapping
    # plus any admin-approved store reviews. Products/receipts from custom or
    # user-added VATs are excluded so private stores never pollute comparison.
    approved_vats = set(STORE_VAT_MAPPING.keys())
    async for s in db.approved_stores.find({}, {"_id": 0, "vat": 1}):
        v = re.sub(r'\D', '', s.get("vat", "") or '')
        if v:
            approved_vats.add(v)

    def _is_approved(vat) -> bool:
        return re.sub(r'\D', '', (vat or '')) in approved_vats

    # Crowdsourced prices aggregated from ALL users' indexed products,
    # restricted to approved supermarket VATs.
    crowd_products = await db.products.find({"description": rx}, {"_id": 0}).to_list(100)
    crowd_products = [p for p in crowd_products if _is_approved(p.get("store_vat"))]

    # The signed-in user's OWN purchase history, sourced from their own receipts
    # so crowdsourced prices from other users never leak into their history.
    own_stores: dict = {}
    if current_user:
        owner_q = dict(receipt_owner_query(current_user))
        owner_q["items.description"] = rx
        own_receipts = await db.receipts.find(
            owner_q,
            {"_id": 0, "store_name": 1, "store_vat": 1, "date": 1, "id": 1, "items": 1},
        ).sort("date", -1).to_list(500)
        agg: dict = {}
        for r in own_receipts:
            if not _is_approved(r.get("store_vat")):
                continue
            store = r.get("store_name") or "Άγνωστο Κατάστημα"
            rdate = r.get("date", "")
            for it in r.get("items", []):
                desc = it.get("description", "")
                if not desc or not re.search(re.escape(q), desc, re.I):
                    continue
                entry = {
                    "price": it.get("total_value", 0),
                    "unit_price": it.get("unit_price", 0),
                    "date": rdate,
                    "quantity": it.get("quantity", 1),
                    "receipt_id": r.get("id", ""),
                }
                key = (store, desc)
                if key not in agg:
                    agg[key] = {
                        "description": desc,
                        "store_name": store,
                        "last_price": entry["price"],
                        "last_unit_price": entry["unit_price"],
                        "last_date": rdate,
                        "price_history": [],
                    }
                agg[key]["price_history"].append(entry)
        for (store, desc), prod in agg.items():
            prod["price_history"].sort(key=lambda e: e.get("date", ""), reverse=True)
            if prod["price_history"]:
                prod["last_price"] = prod["price_history"][0]["price"]
                prod["last_unit_price"] = prod["price_history"][0].get("unit_price", 0)
                prod["last_date"] = prod["price_history"][0]["date"]
            own_stores.setdefault(store, []).append(prod)

    # Exclude the user's own (store, description) rows from the crowd bucket
    # so their own purchases are not duplicated as "other users".
    own_keys = set()
    for store, prods in own_stores.items():
        for prod in prods:
            own_keys.add((store, prod["description"]))

    other_stores: dict = {}
    for p in crowd_products:
        store = p.get("store_name", "Unknown")
        if (store, p.get("description", "")) in own_keys:
            continue
        other_stores.setdefault(store, []).append({
            "description": p["description"],
            "store_name": store,
            "last_price": p.get("last_price", 0),
            "last_unit_price": p.get("last_unit_price", 0),
            "last_date": p.get("last_date", ""),
            "price_history": p.get("price_history", []),
        })

    # Backward-compatible merged view (own first, then crowd).
    merged: dict = {}
    for store, prods in own_stores.items():
        merged.setdefault(store, []).extend(prods)
    for store, prods in other_stores.items():
        merged.setdefault(store, []).extend(prods)

    return {
        "query": q,
        "own_stores": own_stores,
        "other_stores": other_stores,
        "stores": merged,
        "total_products": len(crowd_products),
    }


# ── Phase 2: Price Comparison API with Free / Paid tiers ──────────────────────

@api_router.get("/products/prices")
async def get_product_prices(
    description: str = Query(..., min_length=2),
    authorization: str = Header(None),
):
    """
    Free tier  → min_price, max_price over last 6 months (no store names, no dates).
    Paid tier  → full price history per store for last 3 months (store name + date).
    Auth is optional — unauthenticated = Free.
    """
    six_months_ago = (datetime.now(timezone.utc) - timedelta(days=182)).strftime("%Y-%m-%d")
    three_months_ago = (datetime.now(timezone.utc) - timedelta(days=91)).strftime("%Y-%m-%d")

    # Determine tier
    is_paid = False
    if authorization and authorization.startswith("Bearer "):
        token_str = authorization.split(" ", 1)[1]
        try:
            payload = verify_token(token_str)
            user_id = payload.get("sub")
            if user_id:
                user = await db.users.find_one({"_id": user_id}) or \
                       await db.users.find_one({"id": user_id})
                if user and check_user_is_paid(user):
                    is_paid = True
        except Exception:
            pass

    # Find matching products (fuzzy: case-insensitive contains)
    products = await db.products.find(
        {"description": {"$regex": re.escape(description), "$options": "i"}},
        {"_id": 0}
    ).to_list(200)

    if not products:
        return {
            "description": description,
            "tier": "paid" if is_paid else "free",
            "found": False,
            "results": [],
        }

    if is_paid:
        # Paid: full history per store, last 3 months
        store_map: dict = {}
        for p in products:
            store = p.get("store_name", "")
            if not store:
                continue
            history = [
                e for e in p.get("price_history", [])
                if e.get("date", "") >= three_months_ago
            ]
            if not history and p.get("last_date", "") >= three_months_ago:
                history = [{
                    "price": p.get("last_price", 0),
                    "unit_price": p.get("last_unit_price", 0),
                    "date": p.get("last_date", ""),
                    "quantity": 1,
                }]
            if not history:
                continue
            # Sort newest first
            history.sort(key=lambda e: e.get("date", ""), reverse=True)
            if store not in store_map:
                store_map[store] = {
                    "store_name": store,
                    "last_price": history[0]["price"],
                    "last_date": history[0]["date"],
                    "mainCategory": p.get("mainCategory", ""),
                    "subCategory": p.get("subCategory", ""),
                    "price_history": [],
                }
            store_map[store]["price_history"].extend([
                {"price": e["price"], "unit_price": e.get("unit_price", 0), "date": e["date"]}
                for e in history
            ])

        # Sort by last_price ascending (cheapest first)
        results = sorted(store_map.values(), key=lambda x: x["last_price"])
        return {
            "description": description,
            "tier": "paid",
            "found": True,
            "store_count": len(results),
            "results": results,
        }

    else:
        # Free: only min/max price over last 6 months — no store names
        all_prices: list[float] = []
        for p in products:
            for e in p.get("price_history", []):
                if e.get("date", "") >= six_months_ago and e.get("price", 0) > 0:
                    all_prices.append(float(e["price"]))
            # Also include last_price if within window
            if p.get("last_date", "") >= six_months_ago and p.get("last_price", 0) > 0:
                all_prices.append(float(p["last_price"]))

        if not all_prices:
            return {
                "description": description,
                "tier": "free",
                "found": False,
                "results": [],
            }

        return {
            "description": description,
            "tier": "free",
            "found": True,
            "min_price": round(min(all_prices), 2),
            "max_price": round(max(all_prices), 2),
            "sample_count": len(all_prices),
        }


@api_router.get("/stats")
async def get_stats(current_user: dict = Depends(get_current_user)):
    # Stats are scoped to the authenticated account, not the device.
    owner_q = receipt_owner_query(current_user)

    total_receipts = await db.receipts.count_documents(owner_q)
    total_products = await db.products.count_documents({})

    pipeline = [
        {"$match": owner_q},
        {"$group": {"_id": None, "total_spent": {"$sum": "$total"}, "avg_receipt": {"$avg": "$total"}}}
    ]
    result = await db.receipts.aggregate(pipeline).to_list(1)
    total_spent = result[0]["total_spent"] if result else 0
    avg_receipt = result[0]["avg_receipt"] if result else 0

    store_pipeline = [
        {"$match": owner_q},
        {"$group": {"_id": "$store_name", "count": {"$sum": 1}, "total": {"$sum": "$total"}}},
        {"$sort": {"count": -1}}
    ]
    stores = await db.receipts.aggregate(store_pipeline).to_list(20)

    recent = await db.receipts.find(owner_q, {"_id": 0, "id": 1, "store_name": 1, "total": 1, "date": 1, "created_at": 1}).sort("created_at", -1).limit(5).to_list(5)

    return {
        "total_receipts": total_receipts,
        "total_products": total_products,
        "total_spent": round(total_spent, 2),
        "avg_receipt": round(avg_receipt, 2),
        "stores": [{"name": s["_id"], "count": s["count"], "total": round(s["total"], 2)} for s in stores],
        "recent_receipts": recent
    }


@api_router.get("/stats/categories")
async def get_category_stats(
    device_id: str = Query(...),
    current_user: dict = Depends(get_current_user)
):
    """Return spending breakdown by mainCategory → subCategory for this account."""
    from collections import defaultdict

    # Receipts are scoped to the account; overrides remain per-device settings.
    receipts = await db.receipts.find(
        receipt_owner_query(current_user),
        {"_id": 0, "items": 1}
    ).to_list(10000)

    # Load overrides: item_name → {category, subcategory}
    overrides_list = await db.overrides.find(
        {"device_id": device_id}, {"_id": 0, "item_name": 1, "category": 1, "subcategory": 1}
    ).to_list(1000)
    overrides = {o["item_name"]: o for o in overrides_list}

    # main_cat → sub_cat → total
    tree: dict = defaultdict(lambda: defaultdict(float))

    for receipt in receipts:
        for item in receipt.get("items", []):
            name = (item.get("name") or item.get("description") or "").strip()
            if name in overrides:
                main = overrides[name].get("category") or "Τρόφιμα"
                sub = overrides[name].get("subcategory") or "Γενικά"
            else:
                main = item.get("mainCategory") or "Τρόφιμα"
                sub = item.get("subCategory") or "Γενικά"
            val = float(item.get("total_value", 0) or 0)
            if val <= 0:
                continue
            tree[main][sub] += val

    if not tree:
        return {"categories": [], "grand_total": 0}

    grand_total = sum(
        sum(subs.values()) for subs in tree.values()
    )

    # Palette for up to 15 main categories (same order as categories.py)
    PALETTE = [
        "#0D9488", "#6366F1", "#F59E0B", "#EF4444", "#10B981",
        "#8B5CF6", "#EC4899", "#3B82F6", "#F97316", "#14B8A6",
        "#A855F7", "#84CC16", "#06B6D4", "#F43F5E", "#64748B",
    ]
    SUB_PALETTE = [
        "#2DD4BF", "#818CF8", "#FCD34D", "#FCA5A5", "#6EE7B7",
        "#C4B5FD", "#F9A8D4", "#93C5FD", "#FDBA74", "#5EEAD4",
        "#D8B4FE", "#BEF264", "#67E8F9", "#FDA4AF", "#CBD5E1",
    ]

    sorted_main = sorted(tree.items(), key=lambda x: sum(x[1].values()), reverse=True)

    categories = []
    for idx, (main_cat, subs) in enumerate(sorted_main):
        main_total = sum(subs.values())
        main_pct = (main_total / grand_total * 100) if grand_total > 0 else 0
        color = PALETTE[idx % len(PALETTE)]

        sorted_subs = sorted(subs.items(), key=lambda x: x[1], reverse=True)
        subcategories = []
        for sidx, (sub_name, sub_total) in enumerate(sorted_subs):
            sub_pct = (sub_total / main_total * 100) if main_total > 0 else 0
            subcategories.append({
                "name": sub_name,
                "total": round(sub_total, 2),
                "percentage": round(sub_pct, 1),
                "color": SUB_PALETTE[sidx % len(SUB_PALETTE)],
            })

        categories.append({
            "name": main_cat,
            "total": round(main_total, 2),
            "percentage": round(main_pct, 1),
            "color": color,
            "subcategories": subcategories,
        })

    return {"categories": categories, "grand_total": round(grand_total, 2)}

@api_router.get("/stats/category-products")
async def get_category_products(
    device_id: str = Query(...),
    category: str = Query(...),
    subcategory: Optional[str] = Query(default=None),
    month: Optional[str] = Query(default=None),
    current_user: dict = Depends(get_current_user),
):
    """Return products for a given mainCategory / subCategory."""
    from collections import defaultdict

    # Receipts are scoped to the account; overrides remain per-device settings.
    receipts = await db.receipts.find(
        receipt_owner_query(current_user),
        {"_id": 0, "items": 1, "store_name": 1, "date": 1}
    ).to_list(10000)

    # Load overrides: item_name → {category, subcategory}
    overrides_list = await db.overrides.find(
        {"device_id": device_id}, {"_id": 0, "item_name": 1, "category": 1, "subcategory": 1}
    ).to_list(1000)
    overrides = {o["item_name"]: o for o in overrides_list}

    products: dict = defaultdict(lambda: {"count": 0, "total": 0.0, "stores": set(), "unit_price": 0.0})

    for receipt in receipts:
        # Optional month filter (YYYY-MM)
        if month:
            date_str = receipt.get("date", "") or ""
            receipt_month = None
            for fmt in ["%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d.%m.%Y"]:
                try:
                    receipt_month = datetime.strptime(date_str[:10], fmt).strftime("%Y-%m")
                    break
                except (ValueError, TypeError):
                    continue
            if receipt_month != month:
                continue

        store = receipt.get("store_name", "")

        for item in receipt.get("items", []):
            item_name_raw = (item.get("name") or item.get("description") or "Αγνωστο").strip()
            if item_name_raw in overrides:
                main = (overrides[item_name_raw].get("category") or "Τρόφιμα").strip()
                sub = (overrides[item_name_raw].get("subcategory") or "Γενικά").strip()
            else:
                main = (item.get("mainCategory") or "Τρόφιμα").strip()
                sub = (item.get("subCategory") or "Γενικά").strip()

            if main != category.strip():
                continue
            if subcategory and sub != subcategory.strip():
                continue

            name = item_name_raw
            val = float(item.get("total_value") or 0)
            unit = float(item.get("unit_price") or 0)

            products[name]["count"] += 1
            products[name]["total"] += val
            if store:
                products[name]["stores"].add(store)
            if unit > 0:
                products[name]["unit_price"] = unit

    if not products:
        raise HTTPException(status_code=404, detail="Not Found")

    result = [
        {
            "name": name,
            "count": d["count"],
            "total": round(d["total"], 2),
            "avg_price": round(d["total"] / max(d["count"], 1), 2),
            "stores": list(d["stores"]),
            "unit_price": round(d["unit_price"], 2),
        }
        for name, d in sorted(products.items(), key=lambda x: x[1]["total"], reverse=True)
    ]

    grand_total = round(sum(p["total"] for p in result), 2)
    return {"products": result, "category": category, "subcategory": subcategory or "", "total": grand_total}


@api_router.get("/overrides")
async def get_overrides(device_id: str = Query(...)):
    """Get all category overrides for a device."""
    overrides = await db.overrides.find(
        {"device_id": device_id},
        {"_id": 0, "item_name": 1, "category": 1, "subcategory": 1}
    ).to_list(10000)
    return {"overrides": overrides}


@api_router.put("/overrides")
async def set_override(
    device_id: str = Query(...),
    item_name: str = Query(...),
    category: str = Query(...),
    subcategory: str = Query(default=""),
):
    """Set or update a category override for a product."""
    await db.overrides.update_one(
        {"device_id": device_id, "item_name": item_name},
        {"$set": {"category": category, "subcategory": subcategory}},
        upsert=True
    )
    return {"ok": True}


@api_router.delete("/overrides")
async def delete_override(device_id: str = Query(...), item_name: str = Query(...)):
    """Delete a category override."""
    await db.overrides.delete_one({"device_id": device_id, "item_name": item_name})
    return {"ok": True}



# ── Custom Categories ──────────────────────────────────────────────
class CustomCategoryCreate(BaseModel):
    device_id: str
    name: str
    subcategories: list[str] = []

@api_router.get("/categories/custom")
async def get_custom_categories(device_id: str = Query(...)):
    """Get user's custom categories."""
    cats = await db.custom_categories.find(
        {"device_id": device_id},
        {"_id": 0, "device_id": 0}
    ).to_list(100)
    return {"categories": cats}

@api_router.post("/categories/custom")
async def add_custom_category(body: CustomCategoryCreate):
    """Add or update a custom category for a user."""
    existing = await db.custom_categories.find_one(
        {"device_id": body.device_id, "name": body.name}
    )
    if existing:
        await db.custom_categories.update_one(
            {"device_id": body.device_id, "name": body.name},
            {"$addToSet": {"subcategories": {"$each": body.subcategories}}}
        )
    else:
        await db.custom_categories.insert_one({
            "device_id": body.device_id,
            "name": body.name,
            "subcategories": body.subcategories,
            "created_at": datetime.now(timezone.utc).isoformat()
        })
    return {"ok": True}

@api_router.delete("/categories/custom/{cat_name}")
async def delete_custom_category(cat_name: str, device_id: str = Query(...)):
    """Delete a custom category."""
    result = await db.custom_categories.delete_one(
        {"device_id": device_id, "name": cat_name}
    )
    return {"ok": result.deleted_count > 0}


# ── Best Price from Shared Pool ────────────────────────────────────
@api_router.get("/products/best-price")
async def get_best_price(name: str = Query(..., min_length=2)):
    """Search all users' receipts for the best price of a product."""
    try:
        pattern = re.compile(re.escape(name), re.IGNORECASE)
    except re.error:
        raise HTTPException(status_code=400, detail="Invalid search term")

    pipeline = [
        {"$unwind": "$items"},
        {"$match": {
            "items.description": {"$regex": pattern},
            "items.unit_price": {"$gt": 0}
        }},
        {"$group": {
            "_id": "$store_name",
            "min_price": {"$min": "$items.unit_price"},
            "avg_price": {"$avg": "$items.unit_price"},
            "count": {"$sum": 1},
            "last_seen": {"$max": "$date"},
            "product_name": {"$first": "$items.description"}
        }},
        {"$sort": {"min_price": 1}},
        {"$limit": 5}
    ]
    results = await db.receipts.aggregate(pipeline).to_list(5)
    formatted = [
        {
            "store_name": r["_id"] or "Άγνωστο",
            "best_price": round(r["min_price"], 2),
            "avg_price": round(r["avg_price"], 2),
            "count": r["count"],
            "last_seen": r.get("last_seen", ""),
            "product_name": r.get("product_name", name)
        }
        for r in results
    ]
    return {"query": name, "results": formatted, "total": len(formatted)}






@api_router.get("/stats/analytics")
async def get_analytics(months: int = Query(default=6, ge=1, le=12), current_user: dict = Depends(get_current_user)):
    """Get spending analytics: monthly breakdown and store distribution."""
    
    # Scoped to the authenticated account, not the device
    receipts = await db.receipts.find(
        receipt_owner_query(current_user), 
        {"_id": 0, "date": 1, "total": 1, "store_name": 1, "items": 1, "created_at": 1}
    ).to_list(10000)
    
    if not receipts:
        return {
            "monthly_spending": [],
            "store_distribution": [],
            "top_products": [],
            "spending_trend": "neutral",
            "total_this_month": 0,
            "total_last_month": 0,
            "change_percent": 0
        }
    
    # Parse dates and organize by month
    from collections import defaultdict
    monthly_data = defaultdict(float)
    store_totals = defaultdict(float)
    current_month_store_totals = defaultdict(float)  # Store distribution for current month
    product_counts = defaultdict(lambda: {"count": 0, "total": 0.0, "description": ""})
    
    now = datetime.now(timezone.utc)
    current_month_key = now.strftime("%Y-%m")
    last_month = (now.replace(day=1) - __import__('datetime').timedelta(days=1))
    last_month_key = last_month.strftime("%Y-%m")
    
    for receipt in receipts:
        total = safe_float(receipt.get("total", 0))
        store = receipt.get("store_name", "Unknown")
        
        # Try to parse date from receipt
        date_str = receipt.get("date", "") or receipt.get("created_at", "")
        month_key = None
        
        if date_str:
            # Try different date formats
            for fmt in ["%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d.%m.%Y"]:
                try:
                    parsed = datetime.strptime(date_str[:10], fmt)
                    month_key = parsed.strftime("%Y-%m")
                    break
                except (ValueError, TypeError):
                    continue
            
            # Try ISO format for created_at
            if not month_key and "T" in date_str:
                try:
                    month_key = date_str[:7]  # YYYY-MM
                except:
                    pass
        
        if month_key:
            monthly_data[month_key] += total
            # Track current month store distribution
            if month_key == current_month_key:
                current_month_store_totals[store] += total
        
        store_totals[store] += total
        
        # Count products
        for item in receipt.get("items", []):
            desc = item.get("description", "")
            if desc:
                product_counts[desc]["count"] += 1
                product_counts[desc]["total"] += safe_float(item.get("total_value", 0))
                product_counts[desc]["description"] = desc
    
    # Generate last N months for chart
    month_labels_gr = {
        "01": "Ιαν", "02": "Φεβ", "03": "Μαρ", "04": "Απρ",
        "05": "Μάι", "06": "Ιουν", "07": "Ιουλ", "08": "Αυγ",
        "09": "Σεπ", "10": "Οκτ", "11": "Νοε", "12": "Δεκ"
    }
    
    monthly_spending = []
    for i in range(months - 1, -1, -1):
        target_date = now.replace(day=1)
        for _ in range(i):
            target_date = (target_date - __import__('datetime').timedelta(days=1)).replace(day=1)
        
        month_key = target_date.strftime("%Y-%m")
        month_num = target_date.strftime("%m")
        month_label = month_labels_gr.get(month_num, month_num)
        
        monthly_spending.append({
            "month": month_key,
            "label": month_label,
            "amount": round(monthly_data.get(month_key, 0), 2)
        })
    
    # Store distribution (top 5 + others)
    sorted_stores = sorted(store_totals.items(), key=lambda x: x[1], reverse=True)
    store_colors = ["#0D9488", "#6366F1", "#F59E0B", "#EF4444", "#10B981", "#8B5CF6", "#EC4899", "#3B82F6"]
    
    store_distribution = []
    total_all_stores = sum(store_totals.values())
    others_total = 0
    
    for i, (store, total) in enumerate(sorted_stores):
        if i < 5:
            percentage = (total / total_all_stores * 100) if total_all_stores > 0 else 0
            store_distribution.append({
                "name": store,
                "amount": round(total, 2),
                "percentage": round(percentage, 1),
                "color": store_colors[i % len(store_colors)]
            })
        else:
            others_total += total
    
    if others_total > 0:
        percentage = (others_total / total_all_stores * 100) if total_all_stores > 0 else 0
        store_distribution.append({
            "name": "Άλλα",
            "amount": round(others_total, 2),
            "percentage": round(percentage, 1),
            "color": "#94A3B8"
        })
    
    # Top products
    sorted_products = sorted(product_counts.values(), key=lambda x: x["count"], reverse=True)[:5]
    top_products = [
        {"description": p["description"], "count": p["count"], "total": round(p["total"], 2)}
        for p in sorted_products
    ]
    
    # Spending trend
    this_month_total = monthly_data.get(current_month_key, 0)
    last_month_total = monthly_data.get(last_month_key, 0)
    
    if last_month_total > 0:
        change_percent = ((this_month_total - last_month_total) / last_month_total) * 100
    else:
        change_percent = 0
    
    if change_percent > 5:
        trend = "up"
    elif change_percent < -5:
        trend = "down"
    else:
        trend = "neutral"
    
    # Current month store distribution
    sorted_current_month_stores = sorted(current_month_store_totals.items(), key=lambda x: x[1], reverse=True)
    current_month_store_distribution = []
    total_current_month_stores = sum(current_month_store_totals.values())
    current_month_others_total = 0
    
    for i, (store, total) in enumerate(sorted_current_month_stores):
        if i < 5:
            percentage = (total / total_current_month_stores * 100) if total_current_month_stores > 0 else 0
            current_month_store_distribution.append({
                "name": store,
                "amount": round(total, 2),
                "percentage": round(percentage, 1),
                "color": store_colors[i % len(store_colors)]
            })
        else:
            current_month_others_total += total
    
    if current_month_others_total > 0:
        percentage = (current_month_others_total / total_current_month_stores * 100) if total_current_month_stores > 0 else 0
        current_month_store_distribution.append({
            "name": "Άλλα",
            "amount": round(current_month_others_total, 2),
            "percentage": round(percentage, 1),
            "color": "#94A3B8"
        })
    
    return {
        "monthly_spending": monthly_spending,
        "store_distribution": store_distribution,
        "current_month_store_distribution": current_month_store_distribution,
        "top_products": top_products,
        "spending_trend": trend,
        "total_this_month": round(this_month_total, 2),
        "total_last_month": round(last_month_total, 2),
        "change_percent": round(change_percent, 1)
    }


@api_router.get("/backup/export")
async def export_data(current_user: dict = Depends(get_current_user)):
    receipts = await db.receipts.find(receipt_owner_query(current_user), {"_id": 0}).to_list(10000)
    return {
        "device_id": current_user.get("device_id"),
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "total_receipts": len(receipts),
        "receipts": receipts
    }


# Admin endpoint to delete products by store name
@api_router.delete("/admin/products/by-store")
async def delete_products_by_store(store_name: str = Query(...)):
    """Delete all products from a specific store."""
    result = await db.products.delete_many({"store_name": {"$regex": store_name, "$options": "i"}})
    return {"deleted_count": result.deleted_count, "store_name": store_name}


# Admin endpoint to delete receipts by store name
@api_router.delete("/admin/receipts/by-store")
async def delete_receipts_by_store(store_name: str = Query(...), device_id: str = Query(None), current_user: dict = Depends(get_current_user)):
    """Delete all receipts from a specific store for the authenticated account."""
    result = await db.receipts.delete_many({
        **receipt_owner_query(current_user),
        "store_name": {"$regex": store_name, "$options": "i"}
    })
    return {"deleted_count": result.deleted_count, "store_name": store_name}


# Admin endpoint to delete a single receipt by id, regardless of owner
@api_router.delete("/admin/receipts/{receipt_id}")
async def admin_delete_receipt(
    receipt_id: str,
    admin_key: str = Query(None),
    admin_token: str = Query(None),
):
    """Delete one receipt by id regardless of owner (Admin only).

    Also removes the receipt's contribution to the shared, crowdsourced products
    index: each product's price_history entry tagged with this receipt_id is
    pulled, and any product left with no remaining history is deleted. Products
    that still hold other users' history are preserved.
    """
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")

    result = await db.receipts.delete_one({"id": receipt_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Receipt not found")

    # Pull this receipt's price points from the shared products index, then drop
    # only the products that were affected by this receipt and now have no history.
    affected = await db.products.find(
        {"price_history.receipt_id": receipt_id}, {"_id": 1}
    ).to_list(1000)
    affected_ids = [p["_id"] for p in affected]
    if affected_ids:
        await db.products.update_many(
            {"_id": {"$in": affected_ids}},
            {"$pull": {"price_history": {"receipt_id": receipt_id}}},
        )
        await db.products.delete_many(
            {"_id": {"$in": affected_ids}, "price_history": {"$size": 0}}
        )

    return {"status": "deleted", "receipt_id": receipt_id}


async def find_approved_store(vat: str):
    """Read approval from shared storage, not a possibly stale worker cache.

    An approval is valid even when extraction did not supply a business name.
    The VAT label is only a display fallback, not an inferred legal name.
    """
    clean_vat = re.sub(r'\D', '', vat or "")
    if not re.fullmatch(r'[0-9]{9}', clean_vat):
        return None
    store = await db.approved_stores.find_one({
        "vat": {"$in": list(dict.fromkeys([clean_vat, vat, f"EL{clean_vat}"]))}
    }, {"_id": 0})
    if store is None:
        APPROVED_VAT_MAPPING.pop(clean_vat, None)
        return None
    name = (store.get("store_name") or "").strip() or f"ΑΦΜ {clean_vat}"
    APPROVED_VAT_MAPPING[clean_vat] = name
    return name


# VAT validation endpoint
@api_router.get("/stores/validate-vat")
async def validate_vat(vat: str = Query(...)):
    """Check if a VAT number is in our known stores list."""
    clean_vat = re.sub(r'\D', '', vat) if vat else ""
    store_name = STORE_VAT_MAPPING.get(clean_vat)
    if store_name is None:
        store_name = await find_approved_store(vat)
    return {
        "vat": vat,
        "is_known": store_name is not None,
        "store_name": store_name
    }


# Get list of all supported stores
@api_router.get("/stores/supported")
async def get_supported_stores():
    """Get list of all supported stores with their VAT numbers."""
    await refresh_approved_stores()
    stores = []
    seen = set()
    for vat, name in list(STORE_VAT_MAPPING.items()) + list(APPROVED_VAT_MAPPING.items()):
        if name not in seen:
            stores.append({"name": name, "vat": vat})
            seen.add(name)
    return {"stores": sorted(stores, key=lambda x: x["name"])}


# Endpoint to request store review
@api_router.post("/stores/request-review")
async def request_store_review(
    vat: str = Body(...),
    store_name: str = Body(""),
    receipt_url: str = Body(""),
    device_id: str = Body(...)
):
    """Submit a store for review to be added to the supported list."""
    clean_vat = re.sub(r'\D', '', vat or '')
    if not re.fullmatch(r'[0-9]{9}', clean_vat):
        clean_vat = (
            extract_impact_vat_from_url(receipt_url)
            or extract_s1ecos_vat_from_url(receipt_url)
        )
    if re.fullmatch(r'[0-9]{9}', clean_vat):
        vat = clean_vat
    else:
        review_provider = detect_provider(receipt_url)
        if review_provider in {'aade', 'eskap'}:
            try:
                html = await fetch_html(receipt_url)
                parsed_review = parse_aade_receipt(html, receipt_url) if review_provider == 'aade' else parse_eskap_receipt(html, receipt_url)
                clean_vat = re.sub(r'\D', '', parsed_review.get("store_vat", "") or "")
                if not store_name:
                    store_name = parsed_review.get("store_name", "") or ""
            except Exception as e:
                logger.warning(f"[store-review] Could not recover issuer details from {review_provider} receipt: {e}")
        if not re.fullmatch(r'[0-9]{9}', clean_vat):
            raise HTTPException(
                status_code=400,
                detail="Η αίτηση ελέγχου καταστήματος απαιτεί έγκυρο εννεαψήφιο ΑΦΜ.",
            )
        vat = clean_vat

    # 1. Already in the hardcoded VAT mapping → no review needed
    if clean_vat and clean_vat in STORE_VAT_MAPPING:
        known_name = STORE_VAT_MAPPING[clean_vat]
        logger.info(f"[store-review] Rejected duplicate: VAT {clean_vat} already known as '{known_name}'")
        return {"success": True, "message": "Store already supported", "already_known": True, "store_name": known_name}

    # 2. Store name matches a known brand keyword → no review needed
    if store_name:
        brand = detect_store_brand(store_name)
        if brand:
            logger.info(f"[store-review] Rejected by keyword: '{store_name}' matched brand '{brand}'")
            return {"success": True, "message": "Store already supported", "already_known": True, "store_name": brand}

    if clean_vat and await find_approved_store(vat) is not None:
        return {"success": True, "message": "Store already approved", "already_known": True}

    # 3. Already a pending or approved request for this VAT → avoid duplicate
    if clean_vat:
        existing = await db.store_review_requests.find_one(
            {"vat": clean_vat, "status": {"$in": ["pending", "approved"]}},
            {"_id": 0, "status": 1}
        )
        if existing:
            logger.info(f"[store-review] Rejected duplicate: VAT {clean_vat} already has a '{existing['status']}' request")
            return {"success": True, "message": "Review already requested", "already_pending": True}

    review_request = {
        "id": str(uuid.uuid4()),
        "vat": vat,
        "store_name": store_name,
        "receipt_url": receipt_url,
        "device_id": device_id,
        "status": "pending",
        "created_at": datetime.now(timezone.utc).isoformat()
    }
    await db.store_review_requests.insert_one(review_request)
    
    # Send email notification to admin (non-blocking)
    try:
        email_body = f"""
        <h2 style="color: #0D9488;">Νέα Αίτηση Καταστήματος</h2>
        <p>Υποβλήθηκε νέα αίτηση για προσθήκη καταστήματος:</p>
        <table style="width: 100%; border-collapse: collapse; margin: 20px 0;">
            <tr>
                <td style="padding: 10px; border-bottom: 1px solid #eee; font-weight: bold; width: 120px;">Κατάστημα:</td>
                <td style="padding: 10px; border-bottom: 1px solid #eee;">{store_name or 'Δεν δόθηκε'}</td>
            </tr>
            <tr>
                <td style="padding: 10px; border-bottom: 1px solid #eee; font-weight: bold;">ΑΦΜ:</td>
                <td style="padding: 10px; border-bottom: 1px solid #eee;">{vat}</td>
            </tr>
            <tr>
                <td style="padding: 10px; border-bottom: 1px solid #eee; font-weight: bold;">URL Απόδειξης:</td>
                <td style="padding: 10px; border-bottom: 1px solid #eee;">
                    <a href="{receipt_url}" style="color: #0D9488;">{receipt_url or 'Δεν δόθηκε'}</a>
                </td>
            </tr>
            <tr>
                <td style="padding: 10px; border-bottom: 1px solid #eee; font-weight: bold;">Device ID:</td>
                <td style="padding: 10px; border-bottom: 1px solid #eee; font-size: 12px; color: #666;">{device_id}</td>
            </tr>
        </table>
        <p style="margin-top: 20px;">
            <a href="{PUBLIC_API_URL}/api/admin/dashboard" style="display: inline-block; padding: 12px 24px; background: #0D9488; color: white; text-decoration: none; border-radius: 8px; font-weight: 500;">
                Διαχείριση Αιτήσεων
            </a>
        </p>
        """
        send_admin_notification(
            subject=f"🏪 Νέα Αίτηση Καταστήματος: {store_name or vat}",
            body=email_body
        )
    except Exception as e:
        logger.error(f"Failed to send notification email: {e}")
    
    return {"success": True, "message": "Request submitted for review", "request_id": review_request["id"]}


# ============ PERSONAL (PER-USER) STORES — apodixxi+ premium ============
# Each apodixxi+ user can keep a private list of unsupported stores (ΑΦΜ + name)
# so only THEIR receipts from that store are recognized, without waiting for the
# global admin review queue. Stored server-side in db.personal_stores.

PERSONAL_STORES_PAID_ONLY_MSG = (
    "Τα προσωπικά καταστήματα είναι διαθέσιμα μόνο για συνδρομητές apodixxi+"
)


@api_router.get("/stores/personal")
async def list_personal_stores(current_user: dict = Depends(get_current_user)):
    """List the signed-in user's private custom stores (apodixxi+ only)."""
    if not check_user_is_paid(current_user):
        raise HTTPException(status_code=403, detail=PERSONAL_STORES_PAID_ONLY_MSG)
    stores = await db.personal_stores.find(
        {"user_id": current_user.get("_id")}, {"_id": 0}
    ).sort("created_at", -1).to_list(1000)
    return {"stores": stores}


@api_router.post("/stores/personal")
async def add_personal_store(
    vat: str = Body(...),
    store_name: str = Body(...),
    current_user: dict = Depends(get_current_user)
):
    """Add or update a private custom store for the signed-in user (apodixxi+ only)."""
    if not check_user_is_paid(current_user):
        raise HTTPException(status_code=403, detail=PERSONAL_STORES_PAID_ONLY_MSG)
    clean_vat = re.sub(r'\D', '', vat) if vat else ""
    name = (store_name or "").strip()
    if not clean_vat:
        raise HTTPException(status_code=400, detail="Μη έγκυρο ΑΦΜ")
    if not name:
        raise HTTPException(status_code=400, detail="Το όνομα καταστήματος είναι υποχρεωτικό")
    user_id = current_user.get("_id")
    now = datetime.now(timezone.utc).isoformat()
    existing = await db.personal_stores.find_one({"user_id": user_id, "vat": clean_vat})
    if existing:
        await db.personal_stores.update_one(
            {"user_id": user_id, "vat": clean_vat},
            {"$set": {"store_name": name, "updated_at": now}}
        )
        store = {
            "id": existing.get("id"),
            "user_id": user_id,
            "vat": clean_vat,
            "store_name": name,
            "created_at": existing.get("created_at"),
            "updated_at": now,
        }
    else:
        store = {
            "id": str(uuid.uuid4()),
            "user_id": user_id,
            "vat": clean_vat,
            "store_name": name,
            "created_at": now,
            "updated_at": now,
        }
        await db.personal_stores.insert_one(dict(store))
    return {"success": True, "store": store}


@api_router.delete("/stores/personal/{vat}")
async def delete_personal_store(
    vat: str,
    current_user: dict = Depends(get_current_user)
):
    """Remove a private custom store for the signed-in user (apodixxi+ only)."""
    if not check_user_is_paid(current_user):
        raise HTTPException(status_code=403, detail=PERSONAL_STORES_PAID_ONLY_MSG)
    clean_vat = re.sub(r'\D', '', vat) if vat else ""
    result = await db.personal_stores.delete_one(
        {"user_id": current_user.get("_id"), "vat": clean_vat}
    )
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Το κατάστημα δεν βρέθηκε")
    return {"success": True, "deleted_count": result.deleted_count}


# ============ ADMIN ENDPOINTS ============

# Admin credentials - In production, use secure environment variables
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin2024!")

# ============ ADMIN AUTHENTICATION ============

class AdminLoginRequest(BaseModel):
    username: str
    password: str

@api_router.post("/admin/login")
async def admin_login(request: AdminLoginRequest):
    """Admin login with username/password."""
    if request.username != ADMIN_USERNAME or request.password != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    
    # Generate admin session token (simple JWT-like for admin)
    admin_token = jwt.encode(
        {
            "sub": "admin",
            "role": "admin",
            "exp": datetime.utcnow() + timedelta(hours=24),
            "iat": datetime.utcnow()
        },
        JWT_SECRET_KEY,
        algorithm=JWT_ALGORITHM
    )
    
    return {
        "success": True,
        "admin_token": admin_token,
        "expires_in": 86400  # 24 hours
    }

async def verify_admin_token(admin_token: str):
    """Verify admin token and return True if valid."""
    try:
        payload = jwt.decode(admin_token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
        return payload.get("role") == "admin"
    except JWTError:
        return False


def unknown_store_receipt_query(clean_vat: str) -> dict:
    """Match only receipts for this VAT that do not have a recognized store name."""
    return {
        "store_vat": clean_vat,
        "$or": [
            {"store_name": "Άγνωστο Κατάστημα"},
            {"store_name": ""},
            {"store_name": None},
        ],
    }


async def get_repair_store_name(clean_vat: str):
    """Resolve a VAT only when it belongs to a trusted, named store mapping."""
    store_name = STORE_VAT_MAPPING.get(clean_vat)
    if store_name:
        return store_name

    approved_name = await find_approved_store(clean_vat)
    if approved_name and approved_name != f"ΑΦΜ {clean_vat}":
        return approved_name
    return None


@api_router.get("/admin/receipts/known-store-repair/options")
async def get_known_store_repair_options(
    admin_key: str = Query(None),
    admin_token: str = Query(None),
):
    """List trusted named store mappings available for receipt repair (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")

    stores = {
        vat: name
        for vat, name in STORE_VAT_MAPPING.items()
        if re.fullmatch(r"[0-9]{9}", vat) and name
    }
    approved = await db.approved_stores.find({}, {"_id": 0, "vat": 1, "store_name": 1}).to_list(length=None)
    for store in approved:
        clean_vat = re.sub(r"\D", "", store.get("vat", "") or "")
        name = (store.get("store_name") or "").strip()
        if re.fullmatch(r"[0-9]{9}", clean_vat) and name and clean_vat not in stores:
            stores[clean_vat] = name

    return {
        "stores": [
            {"vat": vat, "store_name": name}
            for vat, name in sorted(stores.items(), key=lambda item: (item[1].casefold(), item[0]))
        ]
    }


@api_router.get("/admin/receipts/known-store-repair/preview")
async def preview_known_store_receipt_repair(
    vat: str = Query(...),
    admin_key: str = Query(None),
    admin_token: str = Query(None),
):
    """Preview unknown receipts for one trusted VAT mapping (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")

    clean_vat = re.sub(r"\D", "", vat or "")
    if not re.fullmatch(r"[0-9]{9}", clean_vat):
        raise HTTPException(status_code=400, detail="Invalid VAT number")
    store_name = await get_repair_store_name(clean_vat)
    if not store_name:
        raise HTTPException(status_code=400, detail="VAT is not mapped to a trusted named store")

    query = unknown_store_receipt_query(clean_vat)
    matching_count = await db.receipts.count_documents(query)
    sample_documents = await db.receipts.find(
        query,
        {"_id": 1, "id": 1, "date": 1, "total": 1, "items": 1},
    ).sort("date", -1).limit(10).to_list(10)
    matches = []
    for receipt in sample_documents:
        matches.append({
            "id": str(receipt.get("id") or receipt.get("_id") or ""),
            "date": receipt.get("date") or "",
            "total": receipt.get("total") or 0,
            "product_count": len(receipt.get("items") or []),
        })

    return {
        "vat": clean_vat,
        "store_name": store_name,
        "matching_count": matching_count,
        "sample_receipts": matches,
    }


@api_router.post("/admin/receipts/known-store-repair/apply")
async def apply_known_store_receipt_repair(
    vat: str = Query(...),
    admin_key: str = Query(None),
    admin_token: str = Query(None),
):
    """Correct only unknown store names for the selected exact VAT (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")

    clean_vat = re.sub(r"\D", "", vat or "")
    if not re.fullmatch(r"[0-9]{9}", clean_vat):
        raise HTTPException(status_code=400, detail="Invalid VAT number")
    store_name = await get_repair_store_name(clean_vat)
    if not store_name:
        raise HTTPException(status_code=400, detail="VAT is not mapped to a trusted named store")

    result = await db.receipts.update_many(
        unknown_store_receipt_query(clean_vat),
        {"$set": {"store_name": store_name}},
    )
    return {
        "vat": clean_vat,
        "store_name": store_name,
        "modified_count": result.modified_count,
    }

# ============ ADMIN RECEIPTS & PRODUCTS EXPORT ============

@api_router.get("/admin/receipts/all")
async def get_all_receipts(
    admin_key: str = Query(None),
    admin_token: str = Query(None),
    filter_store: str = Query(None),
    filter_user: str = Query(None),
    skip: int = 0,
    limit: int = 100
):
    """Get all receipts with filters (Admin only)."""
    # Verify admin access
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    query = {}
    if filter_store:
        query["store_name"] = {"$regex": filter_store, "$options": "i"}
    if filter_user:
        query["device_id"] = filter_user
    
    receipts_cursor = await db.receipts.find(query).sort("created_at", -1).skip(skip).limit(limit).to_list(limit)
    total = await db.receipts.count_documents(query)
    
    # Build user lookup map (device_id -> user info)
    device_ids = list(set(r.get("device_id") for r in receipts_cursor if r.get("device_id")))
    users = await db.users.find({"device_id": {"$in": device_ids}}).to_list(1000)
    user_map = {}
    for u in users:
        if u.get("device_id"):
            user_map[u["device_id"]] = {
                "email": u.get("email", ""),
                "phone": u.get("phone", ""),
                "name": u.get("name", ""),
                "auth_provider": u.get("auth_provider", "unknown")
            }
    
    # Convert ObjectId to string and add user info
    receipts = []
    for r in receipts_cursor:
        if "_id" in r:
            r["_id"] = str(r["_id"])
        # Add user info (prefer direct user_email from receipt, fallback to lookup)
        device_id = r.get("device_id", "")
        user_info = user_map.get(device_id, {})
        # Use user_email from receipt if available, otherwise lookup
        r["user_email"] = r.get("user_email") or user_info.get("email", "")
        r["user_phone"] = user_info.get("phone", "")
        r["user_name"] = user_info.get("name", "")
        r["auth_provider"] = user_info.get("auth_provider", "")
        # Ensure receipt_url is included
        r["receipt_url"] = r.get("receipt_url") or r.get("source_url", "")
        receipts.append(r)
    
    return {
        "receipts": receipts,
        "total": total,
        "skip": skip,
        "limit": limit
    }

@api_router.get("/admin/receipts/export-excel")
async def export_all_receipts_excel(
    admin_key: str = Query(None),
    admin_token: str = Query(None),
    filter_store: str = Query(None),
    filter_user: str = Query(None)
):
    """Export all receipts and products to Excel (Admin only)."""
    # Verify admin access
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    query = {}
    if filter_store:
        query["store_name"] = {"$regex": filter_store, "$options": "i"}
    if filter_user:
        query["device_id"] = filter_user
    
    receipts = await db.receipts.find(query).sort("created_at", -1).to_list(10000)
    
    # Create Excel workbook with multiple sheets
    wb = Workbook()
    
    # Sheet 1: Receipts Overview
    ws_receipts = wb.active
    ws_receipts.title = "Αποδείξεις"
    
    # Headers for receipts - UPDATED with more user details and receipt URL
    receipt_headers = ["ID Απόδειξης", "Device ID", "Email Χρήστη", "Τηλέφωνο", "Τρόπος Σύνδεσης", "Κατάστημα", "ΑΦΜ Καταστήματος", "Ημερομηνία", "Σύνολο €", "Τρόπος Πληρωμής", "Αρ. Προϊόντων", "Receipt URL"]
    
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="0D9488", end_color="0D9488", fill_type="solid")
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )
    
    for col, header in enumerate(receipt_headers, 1):
        cell = ws_receipts.cell(row=1, column=col, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.border = thin_border
        cell.alignment = Alignment(horizontal='center')
    
    # Get full user info for device_ids
    device_user_map = {}
    users = await db.users.find({}, {"device_id": 1, "email": 1, "phone": 1, "auth_provider": 1, "name": 1}).to_list(10000)
    for user in users:
        if user.get("device_id"):
            device_user_map[user["device_id"]] = {
                "email": user.get("email", ""),
                "phone": user.get("phone", ""),
                "auth_provider": user.get("auth_provider", "unknown"),
                "name": user.get("name", "")
            }
    
    # Auth provider display names
    auth_provider_names = {
        "email": "Email/Password",
        "google": "Google",
        "facebook": "Facebook",
        "apple": "Apple",
        "phone": "Phone SMS",
        "unknown": "Άγνωστο"
    }
    
    for row, receipt in enumerate(receipts, 2):
        device_id = receipt.get("device_id", "")
        user_info = device_user_map.get(device_id, {})
        
        # Use user_email from receipt if available, otherwise lookup
        user_email = receipt.get("user_email") or user_info.get("email", "Ανώνυμος")
        receipt_url = receipt.get("receipt_url") or receipt.get("source_url", "")
        
        ws_receipts.cell(row=row, column=1, value=str(receipt.get("id", receipt.get("_id", ""))))
        ws_receipts.cell(row=row, column=2, value=device_id)
        ws_receipts.cell(row=row, column=3, value=user_email)
        ws_receipts.cell(row=row, column=4, value=user_info.get("phone", "-"))
        ws_receipts.cell(row=row, column=5, value=auth_provider_names.get(user_info.get("auth_provider", "unknown"), "Άγνωστο"))
        ws_receipts.cell(row=row, column=6, value=receipt.get("store_name", ""))
        ws_receipts.cell(row=row, column=7, value=receipt.get("store_vat", ""))
        ws_receipts.cell(row=row, column=8, value=receipt.get("date", ""))
        ws_receipts.cell(row=row, column=9, value=receipt.get("total", 0))
        ws_receipts.cell(row=row, column=10, value=receipt.get("payment_method", ""))
        ws_receipts.cell(row=row, column=11, value=len(receipt.get("items", [])))
        ws_receipts.cell(row=row, column=12, value=receipt_url)
    
    # Adjust column widths for receipts sheet
    col_widths_receipts = [22, 18, 30, 15, 18, 20, 15, 12, 12, 15, 12, 60]
    for col, width in enumerate(col_widths_receipts, 1):
        ws_receipts.column_dimensions[get_column_letter(col)].width = width
    
    # Sheet 2: All Products
    ws_products = wb.create_sheet("Προϊόντα")
    
    product_headers = ["ID Απόδειξης", "Κατάστημα", "Ημερομηνία", "Κωδικός Προϊόντος", "Περιγραφή", "Ποσότητα", "Τιμή Μονάδας €", "Σύνολο €", "ΦΠΑ %"]
    
    for col, header in enumerate(product_headers, 1):
        cell = ws_products.cell(row=1, column=col, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.border = thin_border
        cell.alignment = Alignment(horizontal='center')
    
    product_row = 2
    for receipt in receipts:
        receipt_id = receipt.get("id", receipt.get("_id", ""))
        store_name = receipt.get("store_name", "")
        date = receipt.get("date", "")
        
        for item in receipt.get("items", []):
            ws_products.cell(row=product_row, column=1, value=receipt_id)
            ws_products.cell(row=product_row, column=2, value=store_name)
            ws_products.cell(row=product_row, column=3, value=date)
            ws_products.cell(row=product_row, column=4, value=item.get("code", ""))
            ws_products.cell(row=product_row, column=5, value=item.get("description", ""))
            ws_products.cell(row=product_row, column=6, value=item.get("quantity", 1))
            ws_products.cell(row=product_row, column=7, value=item.get("unit_price", 0))
            ws_products.cell(row=product_row, column=8, value=item.get("total_value", 0))
            ws_products.cell(row=product_row, column=9, value=item.get("vat_percent", 0))
            product_row += 1
    
    # Adjust column widths for products sheet
    col_widths = [20, 20, 12, 15, 40, 10, 15, 12, 10]
    for col, width in enumerate(col_widths, 1):
        ws_products.column_dimensions[get_column_letter(col)].width = width
    
    # Sheet 3: Product Codes by Store
    ws_codes = wb.create_sheet("Κωδικοί_ανά_Κατάστημα")
    
    codes_headers = ["Κατάστημα", "Κωδικός Προϊόντος", "Περιγραφή", "Πλήθος Αγορών", "Μέση Τιμή €"]
    
    for col, header in enumerate(codes_headers, 1):
        cell = ws_codes.cell(row=1, column=col, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.border = thin_border
        cell.alignment = Alignment(horizontal='center')
    
    # Aggregate product codes by store
    pipeline = [
        {"$unwind": "$items"},
        {"$match": {"items.code": {"$ne": ""}}},
        {"$group": {
            "_id": {"store": "$store_name", "code": "$items.code"},
            "description": {"$first": "$items.description"},
            "count": {"$sum": 1},
            "avg_price": {"$avg": "$items.unit_price"}
        }},
        {"$sort": {"_id.store": 1, "count": -1}}
    ]
    product_codes = await db.receipts.aggregate(pipeline).to_list(50000)
    
    for row, pc in enumerate(product_codes, 2):
        ws_codes.cell(row=row, column=1, value=pc["_id"].get("store", ""))
        ws_codes.cell(row=row, column=2, value=pc["_id"].get("code", ""))
        ws_codes.cell(row=row, column=3, value=pc.get("description", ""))
        ws_codes.cell(row=row, column=4, value=pc.get("count", 0))
        ws_codes.cell(row=row, column=5, value=round(pc.get("avg_price", 0), 2))
    
    # Adjust column widths for codes sheet
    codes_widths = [20, 15, 40, 15, 15]
    for col, width in enumerate(codes_widths, 1):
        ws_codes.column_dimensions[get_column_letter(col)].width = width
    
    # Save to BytesIO
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    
    filename = f"apodixxi_export_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )

@api_router.get("/admin/users/all")
async def get_all_users_detailed(
    admin_key: str = Query(None),
    admin_token: str = Query(None),
    skip: int = 0,
    limit: int = 100
):
    """Get all users with receipt counts (Admin only)."""
    # Verify admin access
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    users = await db.users.find().sort("created_at", -1).skip(skip).limit(limit).to_list(limit)
    total = await db.users.count_documents({})
    
    # Add receipt counts for each user
    for user in users:
        device_id = user.get("device_id")
        if device_id:
            receipt_count = await db.receipts.count_documents({"device_id": device_id})
            user["receipt_count"] = receipt_count
        else:
            user["receipt_count"] = 0
    
    return {
        "users": users,
        "total": total,
        "skip": skip,
        "limit": limit
    }


@api_router.post("/admin/link-device")
async def link_device_to_user(
    email: str = Query(...),
    device_id: str = Query(...),
    admin_key: str = Query(None),
    admin_token: str = Query(None)
):
    """Manually link a device_id to a user (Admin only). Use this to fix device-user associations."""
    # Verify admin access
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    # Find user by email
    user = await db.users.find_one({"email": email.lower()})
    if not user:
        raise HTTPException(status_code=404, detail=f"User not found: {email}")
    
    # Update user's device_id
    await db.users.update_one(
        {"email": email.lower()},
        {"$set": {"device_id": device_id}}
    )
    
    # Also update/create device record
    await db.devices.update_one(
        {"device_id": device_id},
        {"$set": {"user_email": email.lower(), "linked_at": datetime.now(timezone.utc).isoformat()}},
        upsert=True
    )
    
    logger.info(f"[admin/link-device] Linked device {device_id} to user {email}")
    
    return {
        "status": "success",
        "message": f"Device {device_id} linked to user {email}",
        "user_id": str(user.get("_id")),
        "email": email
    }


@api_router.get("/admin/products/existing")
async def get_existing_products(
    admin_key: str = Query(None),
    admin_token: str = Query(None),
    search: str = Query(None),
    store: str = Query(None),
    skip: int = 0,
    limit: int = 50
):
    """Get existing products from receipts for promotion selection (Admin only)."""
    # Verify admin access
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    match_stage = {}
    if store:
        match_stage["store_name"] = {"$regex": store, "$options": "i"}
    
    pipeline = [
        {"$match": match_stage} if match_stage else {"$match": {}},
        {"$unwind": "$items"},
        {"$group": {
            "_id": {"$toUpper": "$items.description"},
            "code": {"$first": "$items.code"},
            "avg_price": {"$avg": "$items.unit_price"},
            "min_price": {"$min": "$items.unit_price"},
            "max_price": {"$max": "$items.unit_price"},
            "purchase_count": {"$sum": 1},
            "stores": {"$addToSet": "$store_name"}
        }},
        {"$sort": {"purchase_count": -1}}
    ]
    
    if search:
        pipeline.insert(1, {"$match": {"items.description": {"$regex": search, "$options": "i"}}})
    
    pipeline.append({"$skip": skip})
    pipeline.append({"$limit": limit})
    
    products = await db.receipts.aggregate(pipeline).to_list(limit)
    
    return {
        "products": [
            {
                "name": p["_id"],
                "code": p.get("code", ""),
                "avg_price": round(p.get("avg_price", 0), 2),
                "min_price": round(p.get("min_price", 0), 2),
                "max_price": round(p.get("max_price", 0), 2),
                "purchase_count": p.get("purchase_count", 0),
                "stores": p.get("stores", [])
            }
            for p in products
        ]
    }

# ============ ADMIN WEB DASHBOARD ============

@api_router.get("/admin/dashboard", response_class=HTMLResponse)
async def admin_dashboard():
    """Serve Admin Dashboard HTML."""
    html_content = '''<!DOCTYPE html>
<html lang="el">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>apodixxi Admin Dashboard</title>
    <link rel="icon" type="image/png" href="/api/assets/icon.png">
    <link rel="apple-touch-icon" href="/api/assets/icon.png">
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
    <link href="https://cdn.jsdelivr.net/npm/lucide-static@latest/font/lucide.min.css" rel="stylesheet">
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
            background: #f5f7fa;
            min-height: 100vh;
        }
        
        /* Login Screen */
        .login-container {
            display: flex;
            align-items: center;
            justify-content: center;
            min-height: 100vh;
            background: linear-gradient(135deg, #0D9488 0%, #065F57 100%);
        }
        .login-box {
            background: white;
            padding: 40px;
            border-radius: 16px;
            box-shadow: 0 20px 60px rgba(0,0,0,0.3);
            width: 100%;
            max-width: 400px;
        }
        .login-logo {
            text-align: center;
            margin-bottom: 30px;
        }
        .login-logo h1 {
            color: #0D9488;
            font-size: 32px;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 10px;
        }
        .login-logo p {
            color: #666;
            margin-top: 5px;
        }
        .form-group {
            margin-bottom: 20px;
        }
        .form-group label {
            display: block;
            font-weight: 500;
            color: #333;
            margin-bottom: 8px;
        }
        .form-group input {
            width: 100%;
            padding: 14px 16px;
            border: 2px solid #e5e7eb;
            border-radius: 10px;
            font-size: 16px;
            transition: border-color 0.2s;
        }
        .form-group input:focus {
            outline: none;
            border-color: #0D9488;
        }
        .login-btn {
            width: 100%;
            padding: 14px;
            background: #0D9488;
            color: white;
            border: none;
            border-radius: 10px;
            font-size: 16px;
            font-weight: 600;
            cursor: pointer;
            transition: background 0.2s;
        }
        .login-btn:hover {
            background: #0b7d73;
        }
        .login-error {
            background: #fee2e2;
            color: #dc2626;
            padding: 12px;
            border-radius: 8px;
            margin-bottom: 20px;
            display: none;
        }
        
        /* Dashboard Layout */
        .dashboard { display: none; }
        .dashboard.active { display: block; }
        
        .sidebar {
            position: fixed;
            left: 0;
            top: 0;
            width: 260px;
            height: 100vh;
            background: linear-gradient(180deg, #0D9488 0%, #065F57 100%);
            padding: 20px;
            color: white;
            z-index: 100;
        }
        .sidebar-logo {
            padding: 10px 0 30px;
            border-bottom: 1px solid rgba(255,255,255,0.2);
            margin-bottom: 20px;
        }
        .sidebar-logo h1 {
            font-size: 24px;
            display: flex;
            align-items: center;
            gap: 10px;
        }
        .sidebar-logo p {
            font-size: 12px;
            opacity: 0.7;
            margin-top: 4px;
        }
        .nav-item {
            display: flex;
            align-items: center;
            gap: 12px;
            padding: 14px 16px;
            border-radius: 10px;
            cursor: pointer;
            transition: background 0.2s;
            margin-bottom: 6px;
        }
        .nav-item:hover, .nav-item.active {
            background: rgba(255,255,255,0.15);
        }
        .nav-item svg {
            width: 20px;
            height: 20px;
        }
        .logout-btn {
            position: absolute;
            bottom: 20px;
            left: 20px;
            right: 20px;
            padding: 12px;
            background: rgba(255,255,255,0.1);
            border: 1px solid rgba(255,255,255,0.2);
            border-radius: 10px;
            color: white;
            cursor: pointer;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 8px;
            transition: background 0.2s;
        }
        .logout-btn:hover {
            background: rgba(255,255,255,0.2);
        }
        
        .main-content {
            margin-left: 260px;
            padding: 30px;
            min-height: 100vh;
        }
        .page-header {
            margin-bottom: 30px;
        }
        .page-header h2 {
            font-size: 28px;
            color: #1f2937;
        }
        .page-header p {
            color: #6b7280;
            margin-top: 4px;
        }
        
        /* Stats Cards */
        .stats-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
            gap: 20px;
            margin-bottom: 30px;
        }
        .stat-card {
            background: white;
            padding: 24px;
            border-radius: 12px;
            box-shadow: 0 2px 8px rgba(0,0,0,0.06);
        }
        .stat-card .label {
            color: #6b7280;
            font-size: 14px;
            margin-bottom: 8px;
        }
        .stat-card .value {
            font-size: 32px;
            font-weight: 700;
            color: #1f2937;
        }
        .stat-card.highlight {
            background: linear-gradient(135deg, #0D9488 0%, #065F57 100%);
        }
        .stat-card.highlight .label,
        .stat-card.highlight .value {
            color: white;
        }
        
        /* Tables */
        .card {
            background: white;
            border-radius: 12px;
            box-shadow: 0 2px 8px rgba(0,0,0,0.06);
            overflow: hidden;
            margin-bottom: 24px;
        }
        .card-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 20px 24px;
            border-bottom: 1px solid #e5e7eb;
        }
        .card-header h3 {
            font-size: 18px;
            color: #1f2937;
        }
        .card-body {
            padding: 0;
        }
        table {
            width: 100%;
            border-collapse: collapse;
        }
        th, td {
            padding: 14px 20px;
            text-align: left;
        }
        th {
            background: #f9fafb;
            font-weight: 600;
            color: #374151;
            font-size: 13px;
            text-transform: uppercase;
        }
        td {
            border-top: 1px solid #e5e7eb;
            color: #4b5563;
        }
        tr:hover td {
            background: #f9fafb;
        }
        .promotion-check {
            display: inline-flex; align-items: center; justify-content: center;
            min-width: 44px; min-height: 44px; cursor: pointer;
        }
        .promotion-check input { width: 20px; height: 20px; accent-color: #0D9488; }
        .btn:disabled { opacity: 0.5; cursor: not-allowed; }
        .promotion-selection-bar {
            display: flex; flex-wrap: wrap; align-items: center;
            gap: 12px; margin-bottom: 16px;
        }
        
        /* Buttons */
        .btn {
            padding: 10px 20px;
            border-radius: 8px;
            font-weight: 500;
            cursor: pointer;
            border: none;
            transition: all 0.2s;
            display: inline-flex;
            align-items: center;
            gap: 8px;
        }
        .btn-primary {
            background: #0D9488;
            color: white;
        }
        .btn-primary:hover {
            background: #0b7d73;
        }
        .btn-secondary {
            background: #e5e7eb;
            color: #374151;
        }
        .btn-secondary:hover {
            background: #d1d5db;
        }
        .btn-success {
            background: #059669;
            color: white;
        }
        .btn-danger {
            background: #dc2626;
            color: white;
        }
        
        /* Filters */
        .filters {
            display: flex;
            gap: 12px;
            margin-bottom: 20px;
            flex-wrap: wrap;
        }
        .filter-input {
            padding: 10px 16px;
            border: 2px solid #e5e7eb;
            border-radius: 8px;
            font-size: 14px;
            min-width: 200px;
        }
        .filter-input:focus {
            outline: none;
            border-color: #0D9488;
        }
        
        /* Modal */
        .modal-overlay {
            position: fixed;
            top: 0;
            left: 0;
            right: 0;
            bottom: 0;
            background: rgba(0,0,0,0.5);
            display: flex;
            align-items: center;
            justify-content: center;
            z-index: 1000;
            display: none;
        }
        .modal-overlay.active {
            display: flex;
        }
        .modal {
            background: white;
            border-radius: 16px;
            width: 100%;
            max-width: 600px;
            max-height: 90vh;
            overflow-y: auto;
        }
        .modal-header {
            padding: 20px 24px;
            border-bottom: 1px solid #e5e7eb;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }
        .modal-header h3 {
            font-size: 20px;
            color: #1f2937;
        }
        .modal-close {
            background: none;
            border: none;
            font-size: 24px;
            cursor: pointer;
            color: #6b7280;
        }
        .modal-body {
            padding: 24px;
        }
        .modal-footer {
            padding: 16px 24px;
            border-top: 1px solid #e5e7eb;
            display: flex;
            justify-content: flex-end;
            gap: 12px;
        }
        
        /* Page sections */
        .page { display: none; }
        .page.active { display: block; }
        
        /* Badge */
        .badge {
            display: inline-block;
            padding: 4px 10px;
            border-radius: 20px;
            font-size: 12px;
            font-weight: 500;
        }
        .badge-success {
            background: #d1fae5;
            color: #065f46;
        }
        .badge-warning {
            background: #fef3c7;
            color: #92400e;
        }
        .badge-info {
            background: #dbeafe;
            color: #1e40af;
        }
        
        /* Loading */
        .loading {
            display: flex;
            justify-content: center;
            align-items: center;
            padding: 40px;
        }
        .spinner {
            width: 40px;
            height: 40px;
            border: 3px solid #e5e7eb;
            border-top-color: #0D9488;
            border-radius: 50%;
            animation: spin 1s linear infinite;
        }
        @keyframes spin {
            to { transform: rotate(360deg); }
        }
        
        /* Table scrollable on small screens */
          .card { overflow: visible; }
          .table-wrap { overflow-x: auto; -webkit-overflow-scrolling: touch; }
          table { min-width: 700px; border-collapse: collapse; width: 100%; }
          table th, table td { white-space: nowrap; padding: 10px 12px; text-align: left; border-bottom: 1px solid #e2e8f0; }
          table th { background: #f8fafc; font-weight: 600; font-size: 13px; color: #64748b; }
          .btn { display: inline-flex; align-items: center; gap: 4px; padding: 5px 10px; border-radius: 6px; border: none; cursor: pointer; font-size: 12px; font-weight: 500; }
          .btn-primary { background: #3b82f6; color: #fff; }
          .btn-secondary { background: #e2e8f0; color: #374151; }
          .btn-danger { background: #ef4444; color: #fff; }
          .btn-warning { background: #f59e0b; color: #fff; }

          /* Responsive */
        @media (max-width: 1024px) {
            .sidebar { width: 80px; padding: 10px; }
            .sidebar-logo h1 span, .nav-item span, .logout-btn span { display: none; }
            .main-content { margin-left: 80px; }
        }
    
        .expiry-badge { display:inline-flex;align-items:center;gap:4px;font-size:11px;font-weight:600;padding:2px 8px;border-radius:20px;margin-left:6px;white-space:nowrap; }
        .expiry-badge.warn { background:#fef3c7;color:#b45309;border:1px solid #fcd34d; }
        .expiry-badge.crit { background:#fee2e2;color:#b91c1c;border:1px solid #fca5a5; }
        .expiring-alert { background:#fffbeb;border:1px solid #fcd34d;border-radius:10px;padding:16px 20px;margin-bottom:20px; }
        .expiring-alert h4 { font-size:14px;font-weight:600;color:#92400e;margin-bottom:10px;display:flex;align-items:center;gap:6px; }
        .expiring-alert table { width:100%;font-size:13px; }
        .expiring-alert td { padding:4px 10px; }
        .btn-grant { background:#059669;color:#fff;border:none;border-radius:6px;padding:5px 10px;font-size:12px;cursor:pointer;font-weight:500; }
        .btn-grant:hover { background:#047857; }
        .btn-revoke { background:#dc2626;color:#fff;border:none;border-radius:6px;padding:5px 10px;font-size:12px;cursor:pointer;font-weight:500; }
        .btn-revoke:hover { background:#b91c1c; }
        .modal-date-row { display:flex;gap:12px; }
        .modal-date-row .form-group { flex:1; }
        </style>
</head>
<body>
    <!-- Login Screen -->
    <div class="login-container" id="loginScreen">
        <div class="login-box">
            <div class="login-logo">
                <h1>🧾 apodixxi</h1>
                <p>Admin Dashboard</p>
            </div>
            <div class="login-error" id="loginError"></div>
            <form id="loginForm">
                <div class="form-group">
                    <label>Username</label>
                    <input type="text" id="username" placeholder="admin" required>
                </div>
                <div class="form-group">
                    <label>Password</label>
                    <input type="password" id="password" placeholder="••••••••" required>
                </div>
                <button type="submit" class="login-btn">Σύνδεση</button>
            </form>
        </div>
    </div>
    
    <!-- Dashboard -->
    <div class="dashboard" id="dashboard">
        <aside class="sidebar">
            <div class="sidebar-logo">
                <h1>🧾 <span>apodixxi</span></h1>
                <p>Admin Panel</p>
            </div>
            <nav>
                <div class="nav-item active" data-page="overview">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/></svg>
                    <span>Επισκόπηση</span>
                </div>
                <div class="nav-item" data-page="receipts">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></svg>
                    <span>Αποδείξεις</span>
                </div>
                <div class="nav-item" data-page="store-requests">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 9l1-5h16l1 5"/><path d="M4 9v11a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1V9"/><path d="M9 21v-6h6v6"/></svg>
                    <span>Αιτήσεις Καταστημάτων</span>
                </div>
                <div class="nav-item" data-page="users">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>
                    <span>Χρήστες</span>
                </div>
                <div class="nav-item" data-page="promotions">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>
                    <span>Προωθήσεις</span>
                </div>
                <div class="nav-item" data-page="promo-codes">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 4H3a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h18a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2z"/><path d="M7 12h10"/></svg>
                    <span>Promo Codes</span>
                </div>
            </nav>
            <button class="logout-btn" onclick="logout()">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="20" height="20"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/></svg>
                <span>Αποσύνδεση</span>
            </button>
        </aside>
        
        <main class="main-content">
            <!-- Overview Page -->
            <div class="page active" id="page-overview">
                <div class="page-header">
                    <h2>Επισκόπηση</h2>
                    <p>Συνολικά στατιστικά της εφαρμογής</p>
                </div>
                <div class="stats-grid" id="statsGrid">
                    <div class="loading"><div class="spinner"></div></div>
                </div>
                <div class="card">
                    <div class="card-header">
                        <h3>Κορυφαία Καταστήματα</h3>
                    </div>
                    <div class="card-body">
                        <table>
                            <thead><tr><th>Κατάστημα</th><th>Αποδείξεις</th></tr></thead>
                            <tbody id="topStoresTable"></tbody>
                        </table>
                    </div>
                </div>
            </div>
            
            <!-- Receipts Page -->
            <div class="page" id="page-receipts">
                <div class="page-header">
                    <h2>Αποδείξεις</h2>
                    <p>Διαχείριση και εξαγωγή αποδείξεων</p>
                </div>
                <div class="card">
                    <div class="card-header">
                        <h3>Διόρθωση παλιών αποδείξεων</h3>
                    </div>
                    <div class="card-body" style="padding:20px 24px;">
                        <p style="margin-bottom:14px;color:#6b7280;">Βρείτε αποδείξεις με άγνωστο κατάστημα για ένα γνωστό ΑΦΜ. Η διόρθωση αλλάζει μόνο το όνομα του καταστήματος.</p>
                        <div class="filters" style="margin-bottom:12px;">
                            <select class="filter-input" id="repairStoreVat" aria-label="Επιλογή γνωστού καταστήματος" onchange="resetStoreRepairPreview()">
                                <option value="">Φόρτωση καταστημάτων...</option>
                            </select>
                            <button class="btn btn-primary" id="previewStoreRepairButton" onclick="previewStoreRepair()">Προεπισκόπηση</button>
                            <button class="btn btn-success" id="applyStoreRepairButton" onclick="applyStoreRepair()" disabled>Διόρθωση αποδείξεων</button>
                        </div>
                        <div id="storeRepairPreview" aria-live="polite" style="color:#4b5563;"></div>
                    </div>
                </div>
                <div class="filters">
                    <input type="text" class="filter-input" id="filterStore" placeholder="Φίλτρο κατά κατάστημα...">
                    <input type="text" class="filter-input" id="filterUser" placeholder="Φίλτρο κατά device_id...">
                    <button class="btn btn-primary" onclick="loadReceipts()">Αναζήτηση</button>
                    <button class="btn btn-success" onclick="exportExcel()">📊 Εξαγωγή Excel</button>
                </div>
                <div class="card">
                    <div class="card-body">
                        <table>
                            <thead><tr><th>ID</th><th>Email</th><th>Τηλέφωνο</th><th>Τρόπος Σύνδεσης</th><th>Κατάστημα</th><th>Ημερομηνία</th><th>Σύνολο</th><th>Προϊόντα</th><th>Receipt URL</th></tr></thead>
                            <tbody id="receiptsTable"></tbody>
                        </table>
                    </div>
                </div>
                <div id="receiptsPagination" style="padding: 20px; text-align: center;"></div>
            </div>
            
            <!-- Store Requests Page -->
            <div class="page" id="page-store-requests">
                <div class="page-header">
                    <h2>Αιτήσεις Καταστημάτων</h2>
                    <p>Διαχείριση αιτήσεων προσθήκης καταστημάτων από χρήστες</p>
                </div>
                <div class="filters">
                    <select class="filter-input" id="storeReviewStatus" onchange="loadStoreReviews()">
                        <option value="pending">Σε αναμονή</option>
                        <option value="approved">Εγκεκριμένες</option>
                        <option value="rejected">Απορριφθείσες</option>
                        <option value="all">Όλες</option>
                    </select>
                    <button class="btn btn-primary" onclick="loadStoreReviews()">Ανανέωση</button>
                </div>
                <div class="card">
                    <div class="card-body">
                        <div class="table-wrap"><table>
                            <thead><tr><th>Κατάστημα</th><th>ΑΦΜ</th><th>Απόδειξη</th><th>Device</th><th>Ημερομηνία</th><th>Κατάσταση</th><th>Ενέργειες</th></tr></thead>
                            <tbody id="storeReviewsTable"></tbody>
                        </table></div>
                    </div>
                </div>
            </div>

            <!-- Users Page -->
            <div class="page" id="page-users">
                <div class="page-header">
                    <h2>Χρήστες</h2>
                    <p>Διαχείριση χρηστών</p>
                </div>
                <div class="expiring-alert" id="expiringAlert" style="display:none;">
                    <h4>&#9888;&#65039; Premium Ενεργοποιήσεις προς Λήξη (&le;7 ημέρες)</h4>
                    <table><tbody id="expiringTable"></tbody></table>
                </div>
                <div class="card">
                    <div class="card-body">
                        <table>
                            <thead><tr><th>Email</th><th>Όνομα</th><th>Τύπος</th><th>Premium Διάστημα</th><th>Αποδείξεις</th><th>Εγγραφή</th><th>Ενέργειες</th></tr></thead>
                            <tbody id="usersTable"></tbody>
                        </table>
                    </div>
                </div>
            </div>
            
            <!-- Promotions Page -->
            <div class="page" id="page-promotions">
                <div class="page-header">
                    <h2>Προωθήσεις Προϊόντων</h2>
                    <p>Διαχείριση promoted προϊόντων στις προτάσεις</p>
                </div>
                <div class="filters">
                    <button class="btn btn-primary" onclick="openPromotionModal()">+ Νέα Προώθηση</button>
                    <button class="btn btn-secondary" onclick="openExistingProductsModal()">Επιλογή από Υπάρχοντα</button>
                    <button class="btn btn-secondary" onclick="document.getElementById('excelImportInput').click()">📥 Εισαγωγή από Excel</button>
                    <input type="file" id="excelImportInput" accept=".xlsx" style="display:none" onchange="importPromotionsExcel(this)">
                </div>
                <div class="promotion-selection-bar">
                    <label for="promotionStatus">Κατάσταση:</label>
                    <select id="promotionStatus" onchange="changePromotionFilter()">
                        <option value="inactive">Ανενεργές / ληγμένες</option>
                        <option value="active">Ενεργές</option>
                        <option value="all">Όλες</option>
                    </select>
                    <button class="btn btn-secondary" id="refreshPromotions" onclick="loadPromotions()">Ανανέωση</button>
                    <button class="btn btn-danger" id="deleteSelectedPromotions" onclick="deleteSelectedPromotions()" disabled>
                        Διαγραφή επιλεγμένων (<span id="promotionSelectionCount">0</span>)
                    </button>
                    <span id="promotionSelectionMessage" role="status" aria-live="polite">Δεν υπάρχουν επιλεγμένες προσφορές.</span>
                </div>
                <p style="color:#6b7280;margin-bottom:12px;">Το γενικό checkbox επιλέγει μόνο τις προσφορές της τρέχουσας σελίδας. Η διαγραφή είναι οριστική.</p>
                <div class="card">
                    <div class="card-body">
                        <div class="table-wrap"><table>
                            <thead><tr><th><label class="promotion-check"><input type="checkbox" id="selectAllPromotions" aria-label="Επιλογή όλων των προσφορών της σελίδας" onchange="selectAllPromotionRows(this.checked)"></label></th><th>Τίτλος</th><th>Προϊόν</th><th>Διάστημα ισχύος</th><th>Τιμή</th><th>Κατάστημα</th><th>URL</th><th>Κατάσταση</th><th>Views</th><th>Clicks</th><th>Ενέργειες</th></tr></thead>
                            <tbody id="promotionsTable"></tbody>
                        </table></div>
                    </div>
                </div>
                <div class="promotion-selection-bar">
                    <button class="btn btn-secondary" id="previousPromotions" onclick="changePromotionPage(-1)" disabled>Προηγούμενη</button>
                    <span id="promotionPageInfo" role="status" aria-live="polite"></span>
                    <button class="btn btn-secondary" id="nextPromotions" onclick="changePromotionPage(1)" disabled>Επόμενη</button>
                </div>
            </div>
            
            <!-- Promo Codes Page -->
            <div class="page" id="page-promo-codes">
                <div class="page-header">
                    <h2>Promo Codes</h2>
                    <p>Διαχείριση κωδικών προσφορών για Premium</p>
                </div>
                <div class="filters">
                    <button class="btn btn-primary" onclick="openPromoCodeModal()">+ Νέος Κωδικός</button>
                </div>
                <div class="card">
                    <div class="card-body">
                        <table>
                            <thead><tr><th>Κωδικός</th><th>Διάρκεια</th><th>Χρήσεις</th><th>Κατάσταση</th><th>Ενέργειες</th></tr></thead>
                            <tbody id="promoCodesTable"></tbody>
                        </table>
                    </div>
                </div>
            </div>
        </main>
    </div>
    
    <!-- Promotion Modal -->
    <div class="modal-overlay" id="promotionModal">
        <div class="modal">
            <div class="modal-header">
                <h3>Νέα Προώθηση Προϊόντος</h3>
                <button class="modal-close" onclick="closeModal('promotionModal')">&times;</button>
            </div>
            <div class="modal-body">
                <form id="promotionForm">
                    <div class="form-group">
                        <label>Τίτλος Προώθησης *</label>
                        <input type="text" id="promoTitle" required placeholder="π.χ. Μεγάλη Προσφορά!">
                    </div>
                    <div class="form-group">
                        <label>Περιγραφή</label>
                        <input type="text" id="promoDescription" placeholder="Περιγραφή προσφοράς...">
                    </div>
                    <div class="form-group">
                        <label>Όνομα Προϊόντος *</label>
                        <input type="text" id="promoProductName" required placeholder="π.χ. ΓΑΛΑ ΦΑΡΜΑ 1L">
                    </div>
                    <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 16px;">
                        <div class="form-group">
                            <label>Τιμή Προσφοράς (€)</label>
                            <input type="number" step="0.01" id="promoPrice" placeholder="1.99">
                        </div>
                        <div class="form-group">
                            <label>Αρχική Τιμή (€)</label>
                            <input type="number" step="0.01" id="promoOriginalPrice" placeholder="2.49">
                        </div>
                    </div>
                    <div class="form-group">
                        <label>Κατάστημα</label>
                        <input type="text" id="promoStoreName" placeholder="π.χ. ΣΚΛΑΒΕΝΙΤΗΣ">
                    </div>
                    <div class="form-group">
                        <label>Κωδικός Barcode</label>
                        <input type="text" id="promoBarcodeCode" placeholder="5201234567890">
                    </div>
                    <div class="form-group">
                        <label>URL Εικόνας</label>
                        <input type="text" id="promoImageUrl" placeholder="https://...">
                    </div>
                    <div class="form-group">
                        <label>URL Προσφοράς <small style="color:#888;">(link που ανοίγει η εφαρμογή)</small></label>
                        <input type="text" id="promoUrl" placeholder="https://www.lidl-hellas.gr/el/current-offers">
                    </div>
                    <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 16px;">
                        <div class="form-group">
                            <label>Ημ/νία Έναρξης</label>
                            <input type="date" id="promoStartDate">
                        </div>
                        <div class="form-group">
                            <label>Ημ/νία Λήξης</label>
                            <input type="date" id="promoEndDate">
                        </div>
                    </div>
                    <div class="form-group">
                        <label>Προτεραιότητα (0-100)</label>
                        <input type="number" id="promoPriority" value="10" min="0" max="100">
                    </div>
                </form>
            </div>
            <div class="modal-footer">
                <button class="btn btn-secondary" onclick="closeModal('promotionModal')">Ακύρωση</button>
                <button class="btn btn-primary" onclick="savePromotion()">Αποθήκευση</button>
            </div>
        </div>
    </div>
    
        <!-- Edit Promotion Modal -->
      <div class="modal-overlay" id="editPromoModal" style="display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,0.5);z-index:1000;align-items:center;justify-content:center;">
          <div class="modal" style="max-height:90vh;overflow-y:auto;width:600px;max-width:95%;">
              <div class="modal-header">
                  <h3>✏️ Επεξεργασία Προώθησης</h3>
                  <button class="modal-close" onclick="document.getElementById('editPromoModal').style.display='none'">&times;</button>
              </div>
              <div class="modal-body">
                  <input type="hidden" id="editPromoId">
                  <div class="form-group"><label>Τίτλος *</label><input type="text" id="editPromoTitle" required placeholder="π.χ. Μεγάλη Προσφορά!"></div>
                  <div class="form-group"><label>Περιγραφή</label><input type="text" id="editPromoDescription" placeholder="Περιγραφή..."></div>
                  <div class="form-group"><label>Όνομα Προϊόντος</label><input type="text" id="editPromoProductName" placeholder="π.χ. ΓΑΛΑ ΦΑΡΜΑ 1L"></div>
                  <div style="display:grid;grid-template-columns:1fr 1fr;gap:16px;">
                      <div class="form-group"><label>Τιμή Προσφοράς (€)</label><input type="number" id="editPromoPrice" step="0.01" placeholder="0.00"></div>
                      <div class="form-group"><label>Αρχική Τιμή (€)</label><input type="number" id="editPromoOriginalPrice" step="0.01" placeholder="0.00"></div>
                  </div>
                  <div class="form-group"><label>Κατάστημα</label><input type="text" id="editPromoStore" placeholder="π.χ. Sklavenitis"></div>
                  <div class="form-group"><label>Barcode</label><input type="text" id="editPromoBarcodeCode" placeholder="1234567890"></div>
                  <div class="form-group"><label>URL Εικόνας</label><input type="url" id="editPromoImageUrl" placeholder="https://..."></div>
                  <div class="form-group"><label>URL Προσφοράς</label><input type="url" id="editPromoUrl" placeholder="https://..."></div>
                  <div style="display:grid;grid-template-columns:1fr 1fr;gap:16px;">
                      <div class="form-group"><label>Ημ/νία Έναρξης</label><input type="date" id="editPromoStartDate"></div>
                      <div class="form-group"><label>Ημ/νία Λήξης</label><input type="date" id="editPromoEndDate"></div>
                  </div>
                  <div class="form-group"><label>Προτεραιότητα</label><input type="number" id="editPromoPriority" value="10" min="0" max="100"></div>
                  <div class="form-group" style="display:flex;align-items:center;gap:8px;">
                      <input type="checkbox" id="editPromoActive" style="width:auto;">
                      <label for="editPromoActive" style="margin:0;">Ενεργή</label>
                  </div>
              </div>
              <div class="modal-footer">
                  <button class="btn btn-secondary" onclick="document.getElementById('editPromoModal').style.display='none'">Ακύρωση</button>
                  <button class="btn btn-primary" onclick="savePromoEdit()">💾 Αποθήκευση</button>
              </div>
          </div>
      </div>

      <!-- Existing Products Modal -->
    <div class="modal-overlay" id="existingProductsModal">
        <div class="modal" style="max-width: 800px;">
            <div class="modal-header">
                <h3>Επιλογή από Υπάρχοντα Προϊόντα</h3>
                <button class="modal-close" onclick="closeModal('existingProductsModal')">&times;</button>
            </div>
            <div class="modal-body">
                <div class="filters">
                    <input type="text" class="filter-input" id="searchExistingProduct" placeholder="Αναζήτηση προϊόντος...">
                    <button class="btn btn-primary" onclick="searchExistingProducts()">Αναζήτηση</button>
                </div>
                <table>
                    <thead><tr><th>Προϊόν</th><th>Κωδικός</th><th>Μ.Ο. Τιμή</th><th>Αγορές</th><th></th></tr></thead>
                    <tbody id="existingProductsTable"></tbody>
                </table>
            </div>
        </div>
    </div>
    
    <!-- Promo Code Modal -->
    <div class="modal-overlay" id="promoCodeModal">
        <div class="modal">
            <div class="modal-header">
                <h3>Νέος Promo Code</h3>
                <button class="modal-close" onclick="closeModal('promoCodeModal')">&times;</button>
            </div>
            <div class="modal-body">
                <form id="promoCodeForm">
                    <div class="form-group">
                        <label>Κωδικός *</label>
                        <input type="text" id="pcCode" required placeholder="π.χ. SUMMER2025" style="text-transform: uppercase;">
                    </div>
                    <div class="form-group">
                        <label>Διάρκεια Premium (ημέρες)</label>
                        <input type="number" id="pcDays" value="30" min="1">
                    </div>
                    <div class="form-group">
                        <label>Μέγιστες Χρήσεις (κενό = απεριόριστο)</label>
                        <input type="number" id="pcMaxUses" placeholder="100">
                    </div>
                </form>
            </div>
            <div class="modal-footer">
                <button class="btn btn-secondary" onclick="closeModal('promoCodeModal')">Ακύρωση</button>
                <button class="btn btn-primary" onclick="savePromoCode()">Δημιουργία</button>
            </div>
        </div>
    </div>

    <script>
        const API_BASE = '/api';
        let adminToken = localStorage.getItem('adminToken');
        let currentReceiptsPage = 0;
        let storeRepairOptionsLoaded = false;
        let storeRepairPreviewData = null;
        
        // Check if already logged in
        if (adminToken) {
            showDashboard();
            loadOverview();
        }
        
        // Login
        document.getElementById('loginForm').addEventListener('submit', async (e) => {
            e.preventDefault();
            const username = document.getElementById('username').value;
            const password = document.getElementById('password').value;
            
            try {
                const res = await fetch(`${API_BASE}/admin/login`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ username, password })
                });
                
                const data = await res.json();
                
                if (res.ok) {
                    adminToken = data.admin_token;
                    localStorage.setItem('adminToken', adminToken);
                    showDashboard();
                    loadOverview();
                } else {
                    showLoginError(data.detail || 'Σφάλμα σύνδεσης');
                }
            } catch (err) {
                showLoginError('Σφάλμα σύνδεσης');
            }
        });
        
        function showLoginError(msg) {
            const el = document.getElementById('loginError');
            el.textContent = msg;
            el.style.display = 'block';
        }
        
        function showDashboard() {
            document.getElementById('loginScreen').style.display = 'none';
            document.getElementById('dashboard').classList.add('active');
        }
        
        function logout() {
            localStorage.removeItem('adminToken');
            location.reload();
        }
        
        // Navigation
        document.querySelectorAll('.nav-item').forEach(item => {
            item.addEventListener('click', () => {
                const page = item.dataset.page;
                
                document.querySelectorAll('.nav-item').forEach(i => i.classList.remove('active'));
                item.classList.add('active');
                
                document.querySelectorAll('.page').forEach(p => p.classList.remove('active'));
                document.getElementById('page-' + page).classList.add('active');
                
                // Load page data
                if (page === 'overview') loadOverview();
                else if (page === 'receipts') {
                    loadReceipts();
                    loadStoreRepairOptions();
                }
                else if (page === 'store-requests') loadStoreReviews();
                else if (page === 'users') loadUsers();
                else if (page === 'promotions') loadPromotions();
                else if (page === 'promo-codes') loadPromoCodes();
            });
        });
        
        // API calls
        async function apiCall(endpoint, options = {}) {
            const url = new URL(API_BASE + endpoint, window.location.origin);
            url.searchParams.append('admin_token', adminToken);
            
            const res = await fetch(url, options);
            if (res.status === 403) {
                logout();
                return null;
            }
            return res;
        }
        
        // Format auth provider for display
        function formatAuthProvider(provider) {
            const providers = {
                'email': '📧 Email',
                'google': '🔵 Google',
                'facebook': '🔷 Facebook',
                'apple': '🍎 Apple',
                'phone': '📱 Phone',
                'unknown': '❓ Unknown'
            };
            return providers[provider] || providers['unknown'];
        }
        
        async function loadOverview() {
            try {
                const res = await apiCall('/admin/stats');
                const data = await res.json();
                
                document.getElementById('statsGrid').innerHTML = `
                    <div class="stat-card highlight">
                        <div class="label">Χρήστες</div>
                        <div class="value">${data.total_users || 0}</div>
                    </div>
                    <div class="stat-card">
                        <div class="label">Premium</div>
                        <div class="value">${data.paid_users || 0}</div>
                    </div>
                    <div class="stat-card">
                        <div class="label">Αποδείξεις</div>
                        <div class="value">${data.total_receipts || 0}</div>
                    </div>
                    <div class="stat-card">
                        <div class="label">Προϊόντα</div>
                        <div class="value">${data.total_products || 0}</div>
                    </div>
                    <div class="stat-card">
                        <div class="label">Promo Codes</div>
                        <div class="value">${data.total_promo_codes || 0}</div>
                    </div>
                `;
                
                const topStores = data.top_stores || [];
                document.getElementById('topStoresTable').innerHTML = topStores.map(s => `
                    <tr>
                        <td>${s.name || 'Άγνωστο'}</td>
                        <td><strong>${s.count}</strong></td>
                    </tr>
                `).join('');
            } catch (err) {
                console.error('Error loading overview:', err);
            }
        }
        
        async function loadReceipts() {
            const filterStore = document.getElementById('filterStore').value;
            const filterUser = document.getElementById('filterUser').value;
            
            let endpoint = `/admin/receipts/all?skip=${currentReceiptsPage * 50}&limit=50`;
            if (filterStore) endpoint += `&filter_store=${encodeURIComponent(filterStore)}`;
            if (filterUser) endpoint += `&filter_user=${encodeURIComponent(filterUser)}`;
            
            try {
                const res = await apiCall(endpoint);
                const data = await res.json();
                
                document.getElementById('receiptsTable').innerHTML = data.receipts.map(r => `
                    <tr>
                        <td title="${r.id || r._id}">${(r.id || r._id || '').substring(0, 8)}...</td>
                        <td>${r.user_email || '-'}</td>
                        <td>${r.user_phone || '-'}</td>
                        <td><span class="badge badge-info">${formatAuthProvider(r.auth_provider)}</span></td>
                        <td>${r.store_name || '-'}</td>
                        <td>${r.date || '-'}</td>
                        <td><strong>€${(r.total || 0).toFixed(2)}</strong></td>
                        <td>${(r.items || []).length}</td>
                        <td>${r.receipt_url ? `<a href="${r.receipt_url}" target="_blank" class="btn btn-secondary" style="padding:2px 8px;font-size:12px;">Άνοιγμα</a>` : '-'} <button class="btn btn-danger" style="padding:2px 8px;font-size:12px;" onclick="deleteReceipt('${r.id || r._id}')">Διαγραφή</button></td>
                    </tr>
                `).join('');
                
                const totalPages = Math.ceil(data.total / 50);
                document.getElementById('receiptsPagination').innerHTML = `
                    Σελίδα ${currentReceiptsPage + 1} από ${totalPages} (${data.total} αποδείξεις)
                    ${currentReceiptsPage > 0 ? '<button class="btn btn-secondary" onclick="prevReceiptsPage()">◀ Προηγούμενη</button>' : ''}
                    ${currentReceiptsPage < totalPages - 1 ? '<button class="btn btn-secondary" onclick="nextReceiptsPage()">Επόμενη ▶</button>' : ''}
                `;
            } catch (err) {
                console.error('Error loading receipts:', err);
            }
        }
        
        async function loadStoreRepairOptions() {
            if (storeRepairOptionsLoaded) return;
            const select = document.getElementById('repairStoreVat');
            try {
                const res = await apiCall('/admin/receipts/known-store-repair/options');
                if (!res) return;
                if (!res.ok) throw new Error('Could not load trusted stores');
                const data = await res.json();
                const stores = data.stores || [];
                select.innerHTML = '<option value="">Επιλέξτε κατάστημα και ΑΦΜ</option>' +
                    stores.map(store => `<option value="${escapeHtml(store.vat)}">${escapeHtml(store.store_name)} — ${escapeHtml(store.vat)}</option>`).join('');
                storeRepairOptionsLoaded = true;
                if (!stores.length) {
                    document.getElementById('storeRepairPreview').textContent = 'Δεν υπάρχουν γνωστές αντιστοιχίσεις καταστημάτων.';
                }
            } catch (err) {
                select.innerHTML = '<option value="">Δεν ήταν δυνατή η φόρτωση</option>';
                document.getElementById('storeRepairPreview').textContent = 'Σφάλμα φόρτωσης γνωστών καταστημάτων.';
            }
        }

        async function previewStoreRepair() {
            const vat = document.getElementById('repairStoreVat').value;
            const result = document.getElementById('storeRepairPreview');
            const applyButton = document.getElementById('applyStoreRepairButton');
            storeRepairPreviewData = null;
            applyButton.disabled = true;
            if (!vat) {
                result.textContent = 'Επιλέξτε πρώτα κατάστημα.';
                return;
            }
            result.textContent = 'Αναζήτηση αποδείξεων...';
            try {
                const res = await apiCall('/admin/receipts/known-store-repair/preview?vat=' + encodeURIComponent(vat));
                if (!res) return;
                const data = await res.json();
                if (!res.ok) throw new Error(data.detail || 'Η προεπισκόπηση απέτυχε');
                storeRepairPreviewData = data;
                applyButton.disabled = data.matching_count === 0;
                const sampleRows = (data.sample_receipts || []).map(receipt => `
                    <tr>
                        <td>${escapeHtml(receipt.id)}</td>
                        <td>${escapeHtml(receipt.date || '-')}</td>
                        <td>€${Number(receipt.total || 0).toFixed(2)}</td>
                        <td>${Number(receipt.product_count || 0)}</td>
                    </tr>
                `).join('');
                result.innerHTML = `
                    <p style="margin-bottom:12px;">Βρέθηκαν <strong>${Number(data.matching_count)}</strong> αποδείξεις για <strong>${escapeHtml(data.store_name)}</strong> (ΑΦΜ ${escapeHtml(data.vat)}). Παρακάτω εμφανίζονται έως 10 παραδείγματα.</p>
                    ${sampleRows ? `<div style="overflow-x:auto;"><table><thead><tr><th>ID</th><th>Ημερομηνία</th><th>Σύνολο</th><th>Προϊόντα</th></tr></thead><tbody>${sampleRows}</tbody></table></div>` : ''}
                    ${data.matching_count === 0 ? '<p>Δεν υπάρχουν αποδείξεις για διόρθωση.</p>' : ''}
                `;
            } catch (err) {
                result.textContent = err.message || 'Σφάλμα κατά την προεπισκόπηση.';
            }
        }

        function resetStoreRepairPreview() {
            storeRepairPreviewData = null;
            document.getElementById('applyStoreRepairButton').disabled = true;
            document.getElementById('storeRepairPreview').textContent = '';
        }

        async function applyStoreRepair() {
            const preview = storeRepairPreviewData;
            if (!preview || !preview.matching_count) return;
            if (!confirm(`Θα διορθωθούν έως ${preview.matching_count} αποδείξεις για ${preview.store_name} (ΑΦΜ ${preview.vat}). Θα αλλάξει μόνο το όνομα καταστήματος. Συνέχεια;`)) return;
            const result = document.getElementById('storeRepairPreview');
            const applyButton = document.getElementById('applyStoreRepairButton');
            applyButton.disabled = true;
            try {
                const res = await apiCall('/admin/receipts/known-store-repair/apply?vat=' + encodeURIComponent(preview.vat), { method: 'POST' });
                if (!res) return;
                const data = await res.json();
                if (!res.ok) throw new Error(data.detail || 'Η διόρθωση απέτυχε');
                storeRepairPreviewData = null;
                result.textContent = `Διορθώθηκαν ${data.modified_count} αποδείξεις για ${data.store_name}. Τα ποσά, οι ημερομηνίες και τα προϊόντα δεν άλλαξαν.`;
                loadReceipts();
            } catch (err) {
                result.textContent = err.message || 'Σφάλμα κατά τη διόρθωση.';
                applyButton.disabled = false;
            }
        }

        function prevReceiptsPage() { currentReceiptsPage--; loadReceipts(); }
        function nextReceiptsPage() { currentReceiptsPage++; loadReceipts(); }
        
        async function deleteReceipt(id) {
            if (!id) return;
            if (!confirm('Οριστική διαγραφή αυτής της απόδειξης;')) return;
            try {
                const res = await apiCall('/admin/receipts/' + encodeURIComponent(id), { method: 'DELETE' });
                if (!res) return;
                if (!res.ok) throw new Error('request failed');
                loadReceipts();
            } catch (err) {
                alert('Σφάλμα κατά τη διαγραφή της απόδειξης');
            }
        }
        
        async function exportExcel() {
            const filterStore = document.getElementById('filterStore').value;
            const filterUser = document.getElementById('filterUser').value;
            
            let url = `${API_BASE}/admin/receipts/export-excel?admin_token=${adminToken}`;
            if (filterStore) url += `&filter_store=${encodeURIComponent(filterStore)}`;
            if (filterUser) url += `&filter_user=${encodeURIComponent(filterUser)}`;
            
            window.open(url, '_blank');
        }
        
        function escapeHtml(s) {
            return String(s == null ? '' : s)
                .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
        }

        async function loadStoreReviews() {
            const status = document.getElementById('storeReviewStatus').value;
            const tbody = document.getElementById('storeReviewsTable');
            tbody.innerHTML = '<tr><td colspan="7" style="text-align:center;padding:30px;color:#999;">Φόρτωση...</td></tr>';
            try {
                const res = await apiCall('/admin/store-reviews?status=' + encodeURIComponent(status));
                const data = await res.json();
                const reviews = data.reviews || [];
                if (reviews.length === 0) {
                    tbody.innerHTML = '<tr><td colspan="7" style="text-align:center;padding:40px;color:#999;">Δεν υπάρχουν αιτήσεις</td></tr>';
                    return;
                }
                tbody.innerHTML = reviews.map(function(r) {
                    const id = escapeHtml(r.id);
                    const statusBadge = r.status === 'approved'
                        ? '<span class="badge badge-success">Εγκεκριμένη</span>'
                        : (r.status === 'rejected'
                            ? '<span class="badge badge-warning">Απορρίφθηκε</span>'
                            : '<span class="badge badge-info">Σε αναμονή</span>');
                    const dateStr = r.created_at ? new Date(r.created_at).toLocaleString('el-GR') : '-';
                    const receiptCell = r.receipt_url
                        ? '<a href="' + escapeHtml(r.receipt_url) + '" target="_blank" class="btn btn-secondary" style="padding:2px 8px;font-size:12px;">Άνοιγμα</a>'
                        : '-';
                    const device = escapeHtml(r.device_id || '');
                    let actions = '';
                    if (r.status === 'pending') {
                        actions += '<button class="btn btn-success" onclick="approveStoreReview(\\'' + id + '\\')">✓ Έγκριση</button> ';
                        actions += '<button class="btn btn-secondary" onclick="rejectStoreReview(\\'' + id + '\\')">✕ Απόρριψη</button> ';
                    }
                    if (r.status === 'approved' && r.vat) {
                        actions += '<button class="btn btn-warning" onclick="removeApprovedStore(\\'' + escapeHtml(r.vat) + '\\')">↩️ Ανάκληση έγκρισης</button>' + ' ';
                    }
                    actions += '<button class="btn btn-danger" onclick="deleteStoreReview(\\'' + id + '\\')">🗑️ Διαγραφή</button>';
                    return '<tr>' +
                        '<td><strong>' + escapeHtml(r.store_name || 'Δεν δόθηκε') + '</strong></td>' +
                        '<td>' + escapeHtml(r.vat || '-') + '</td>' +
                        '<td>' + receiptCell + '</td>' +
                        '<td title="' + device + '" style="font-size:12px;color:#666;">' + (device ? device.substring(0, 10) + '…' : '-') + '</td>' +
                        '<td style="font-size:12px;">' + dateStr + '</td>' +
                        '<td>' + statusBadge + '</td>' +
                        '<td style="white-space:nowrap;">' + actions + '</td>' +
                        '</tr>';
                }).join('');
            } catch (err) {
                console.error('Error loading store reviews:', err);
                tbody.innerHTML = '<tr><td colspan="7" style="text-align:center;padding:40px;color:#dc2626;">Σφάλμα φόρτωσης</td></tr>';
            }
        }

        async function approveStoreReview(id) {
            if (!confirm('Έγκριση αυτού του καταστήματος; Θα αναγνωρίζεται πλέον στις αποδείξεις.')) return;
            try {
                const res = await apiCall('/admin/store-reviews/' + id + '/approve', { method: 'POST' });
                if (!res.ok) { const e = await res.json(); alert('Σφάλμα: ' + (e.detail || res.status)); return; }
                loadStoreReviews();
            } catch (err) { alert('Σφάλμα σύνδεσης'); }
        }

        async function rejectStoreReview(id) {
            const reason = prompt('Λόγος απόρριψης (προαιρετικό):', '');
            if (reason === null) return;
            try {
                const res = await apiCall('/admin/store-reviews/' + id + '/reject', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(reason)
                });
                if (!res.ok) { const e = await res.json(); alert('Σφάλμα: ' + (e.detail || res.status)); return; }
                loadStoreReviews();
            } catch (err) { alert('Σφάλμα σύνδεσης'); }
        }

        async function deleteStoreReview(id) {
            if (!confirm('Οριστική διαγραφή αυτής της αίτησης;')) return;
            try {
                const res = await apiCall('/admin/store-reviews/' + id, { method: 'DELETE' });
                if (!res.ok) { const e = await res.json(); alert('Σφάλμα: ' + (e.detail || res.status)); return; }
                loadStoreReviews();
            } catch (err) { alert('Σφάλμα σύνδεσης'); }
        }

        async function removeApprovedStore(vat) {
              if (!confirm('Ανάκληση έγκρισης; Το κατάστημα δεν θα αναγνωρίζεται πλέον στις αποδείξεις.')) return;
              try {
                  const res = await apiCall('/admin/approved-stores/' + encodeURIComponent(vat), { method: 'DELETE' });
                  if (!res.ok) { const e = await res.json(); alert('Σφάλμα: ' + (e.detail || res.status)); return; }
                  loadStoreReviews();
              } catch (err) { alert('Σφάλμα σύνδεσης'); }
          }

        async function loadUsers() {
            try {
                const res = await apiCall('/admin/users/all?limit=200');
                const data = await res.json();
                const users = data.users || [];

                const expiring = users.filter(function(u){ return u.expiring_soon; });
                const alertEl = document.getElementById('expiringAlert');
                if (expiring.length > 0) {
                    alertEl.style.display = 'block';
                    document.getElementById('expiringTable').innerHTML = expiring.map(function(u) {
                        const dl = u.days_left !== null ? u.days_left : '?';
                        const cls = dl <= 2 ? 'crit' : 'warn';
                        return '<tr><td><strong>' + (u.email||'-') + '</strong></td>' +
                            '<td>' + (u.name||'-') + '</td>' +
                            '<td><span class="expiry-badge ' + cls + '">' + dl + ' days</span></td>' +
                            '<td>' + (u.subscription_expires_at ? new Date(u.subscription_expires_at).toLocaleDateString('el-GR') : '-') + '</td></tr>';
                    }).join('');
                } else {
                    alertEl.style.display = 'none';
                }

                document.getElementById('usersTable').innerHTML = users.map(function(u) {
                    const isPaid = u.account_type === 'paid';
                    const dl = u.days_left;
                    let badge = '';
                    if (isPaid && dl !== null) {
                        if (dl <= 2)      badge = '<span class="expiry-badge crit">&#128308; ' + dl + 'd</span>';
                        else if (dl <= 7) badge = '<span class="expiry-badge warn">&#9888; ' + dl + 'd</span>';
                    }
                    const startStr = u.premium_start_date ? new Date(u.premium_start_date).toLocaleDateString('el-GR') : '-';
                    const endStr   = u.subscription_expires_at ? new Date(u.subscription_expires_at).toLocaleDateString('el-GR') : '-';
                    const period   = isPaid
                        ? '<span style="font-size:12px;">' + startStr + ' &#8594; ' + endStr + '</span>' + badge
                        : '<span style="color:#999;font-size:12px;">-</span>';
                    const eid = (u._id || '').toString();
                    const em  = (u.email || '').replace(/['"]/g, '');
                    return '<tr>' +
                        '<td>' + (u.email||'-') + '</td>' +
                        '<td>' + (u.name||'-') + '</td>' +
                        '<td><span class="badge ' + (isPaid?'badge-success':'badge-info') + '">' + (isPaid?'apodixxi+':'Free') + '</span></td>' +
                        '<td>' + period + '</td>' +
                        '<td>' + (u.receipt_count||0) + '</td>' +
                        '<td>' + (u.created_at ? new Date(u.created_at).toLocaleDateString('el-GR') : '-') + '</td>' +
                        '<td style="white-space:nowrap;">' +
                            '<button class="btn-grant" onclick="openGrantModal(this)" data-uid="' + eid + '" data-email="' + em + '">&#127873; Grant</button> ' +
                            (isPaid ? '<button class="btn-revoke" onclick="revokePremium(this)" data-uid="' + eid + '">&#10006; Revoke</button>' : '') +
                        '</td>' +
                        '</tr>';
                }).join('');
            } catch (err) {
                console.error('Error loading users:', err);
            }
        }
        let _grantUserId = null;
        function openGrantModal(btn) {
            _grantUserId = btn.getAttribute('data-uid');
            const email = btn.getAttribute('data-email');
            document.getElementById('grantModalTitle').textContent = 'Grant Premium - ' + email;
            const today = new Date();
            const in30  = new Date(today); in30.setDate(today.getDate() + 30);
            document.getElementById('grantStartDate').value = today.toISOString().slice(0,10);
            document.getElementById('grantEndDate').value   = in30.toISOString().slice(0,10);
            document.getElementById('grantModal').style.display = 'flex';
        }
        function closeGrantModal() {
            document.getElementById('grantModal').style.display = 'none';
            _grantUserId = null;
        }
        async function submitGrantPremium() {
            const startDate = document.getElementById('grantStartDate').value;
            const endDate   = document.getElementById('grantEndDate').value;
            if (!startDate || !endDate) { alert('Select dates.'); return; }
            if (endDate <= startDate)   { alert('End must be after start.'); return; }
            try {
                const res = await fetch(API_BASE + '/admin/users/' + _grantUserId + '/grant-premium?admin_token=' + adminToken, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ start_date: startDate, end_date: endDate })
                });
                if (!res.ok) { const e = await res.json(); alert('Error: ' + (e.detail || res.status)); return; }
                closeGrantModal();
                loadUsers();
            } catch (err) { alert('Connection error'); }
        }
        async function revokePremium(btn) {
            const userId = btn.getAttribute('data-uid');
            if (!confirm('Remove Premium from this user?')) return;
            try {
                const res = await fetch(API_BASE + '/admin/users/' + userId + '/revoke-premium?admin_token=' + adminToken, {
                    method: 'POST'
                });
                if (!res.ok) { const e = await res.json(); alert('Error: ' + (e.detail || res.status)); return; }
                loadUsers();
            } catch (err) { alert('Connection error'); }
        }
        async function downgradeUser(userId) {
            if (!confirm('Είστε σίγουροι ότι θέλετε να υποβαθμίσετε αυτόν τον χρήστη σε Free;')) return;
            
            try {
                await fetch(`${API_BASE}/admin/users/${userId}/downgrade?admin_token=${adminToken}`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' }
                });
                loadUsers();
                alert('Ο χρήστης υποβαθμίστηκε σε Free.');
            } catch (err) {
                alert('Σφάλμα');
            }
        }
        
        const selectedPromotionIds = new Set();
        let promotionRows = [];
        let promotionOffset = 0;
        let promotionTotal = 0;
        const promotionPageSize = 100;
        let promotionLoading = false;
        let promotionDeleting = false;
        let promotionLoadSequence = 0;

        function promotionIsActive(p) {
            return !!p.is_active && !(p.end_date && new Date(p.end_date) < new Date());
        }

        function promotionHtml(value) {
            return String(value == null ? '' : value).replace(/[&<>"']/g, c =>
                ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
        }

        function promotionFormatDate(value) {
            if (!value) return '';
            const raw = String(value).trim();
            const iso = raw.match(/^(\\d{4})-(\\d{2})-(\\d{2})/);
            if (iso) return `${iso[3]}/${iso[2]}/${iso[1]}`;
            const local = raw.match(/^(\\d{1,2})[./-](\\d{1,2})[./-](\\d{4})/);
            if (local) return `${local[1].padStart(2, '0')}/${local[2].padStart(2, '0')}/${local[3]}`;
            const parsed = new Date(raw);
            return Number.isNaN(parsed.getTime())
                ? ''
                : new Intl.DateTimeFormat('el-GR', {
                    timeZone: 'Europe/Athens', day: '2-digit', month: '2-digit', year: 'numeric'
                }).format(parsed);
        }

        function promotionDateRange(p) {
            const start = promotionFormatDate(p.start_date);
            const end = promotionFormatDate(p.end_date);
            if (start && end) return `${start} – ${end}`;
            if (start) return `Από ${start}`;
            if (end) return `Έως ${end}`;
            return '—';
        }

        function updatePromotionSelection() {
            const busy = promotionLoading || promotionDeleting;
            const master = document.getElementById('selectAllPromotions');
            const count = selectedPromotionIds.size;
            master.checked = promotionRows.length > 0 && count === promotionRows.length;
            master.indeterminate = count > 0 && count < promotionRows.length;
            master.disabled = busy || !promotionRows.length;
            document.getElementById('promotionSelectionCount').textContent = count;
            document.getElementById('promotionSelectionMessage').textContent = count
                ? `Επιλεγμένες: ${count} από ${promotionRows.length} στη σελίδα.`
                : 'Δεν υπάρχουν επιλεγμένες προσφορές.';
            document.getElementById('deleteSelectedPromotions').disabled = busy || !count;
            document.getElementById('promotionStatus').disabled = busy;
            document.getElementById('refreshPromotions').disabled = busy;
            document.getElementById('previousPromotions').disabled = busy || promotionOffset === 0;
            document.getElementById('nextPromotions').disabled = busy || promotionOffset + promotionPageSize >= promotionTotal;
            document.querySelectorAll('#promotionsTable input, #promotionsTable button').forEach(el => {
                el.disabled = busy;
                if (el.type === 'checkbox') el.checked = selectedPromotionIds.has(el.dataset.promoId);
            });
        }

        function togglePromotionSelection(id, checked) {
            if (promotionLoading || promotionDeleting || !promotionRows.some(p => p._id === id)) return;
            if (checked) selectedPromotionIds.add(id);
            else selectedPromotionIds.delete(id);
            updatePromotionSelection();
        }

        function selectAllPromotionRows(checked) {
            if (promotionLoading || promotionDeleting) return;
            selectedPromotionIds.clear();
            if (checked) promotionRows.forEach(p => selectedPromotionIds.add(p._id));
            updatePromotionSelection();
        }

        function changePromotionFilter() {
            if (promotionDeleting) return;
            promotionOffset = 0;
            loadPromotions();
        }

        function changePromotionPage(direction) {
            if (promotionLoading || promotionDeleting) return;
            promotionOffset = Math.max(0, promotionOffset + direction * promotionPageSize);
            loadPromotions();
        }

        async function loadPromotions() {
            if (promotionDeleting) return;
            const sequence = ++promotionLoadSequence;
            promotionLoading = true;
            selectedPromotionIds.clear();
            promotionRows = [];
            document.getElementById('promotionsTable').innerHTML = '<tr><td colspan="11">Φόρτωση προσφορών…</td></tr>';
            updatePromotionSelection();
            try {
                const status = document.getElementById('promotionStatus').value;
                const res = await apiCall(`/admin/promotions?status=${status}&skip=${promotionOffset}&limit=${promotionPageSize}`);
                if (!res.ok) throw new Error('Δεν ήταν δυνατή η φόρτωση των προσφορών.');
                const data = await res.json();
                if (sequence !== promotionLoadSequence) return;
                promotionTotal = data.total;
                if (promotionOffset > 0 && !data.promotions.length) {
                    promotionOffset = Math.max(0, Math.floor((promotionTotal - 1) / promotionPageSize) * promotionPageSize);
                    return await loadPromotions();
                }
                promotionRows = data.promotions || [];
                document.getElementById('promotionPageInfo').textContent = promotionTotal
                    ? `${promotionOffset + 1}–${promotionOffset + promotionRows.length} από ${promotionTotal}`
                    : '0 προσφορές';
                document.getElementById('promotionsTable').innerHTML = promotionRows.map(p => `
                    <tr data-promo-id="${promotionHtml(p._id)}">
                        <td><label class="promotion-check"><input type="checkbox" data-promo-id="${promotionHtml(p._id)}" aria-label="${promotionHtml('Επιλογή: ' + (p.title || p.product_name || p._id))}" onchange="togglePromotionSelection(this.dataset.promoId, this.checked)"></label></td>
                        <td>${promotionHtml(p.title || '-')}</td>
                        <td>${promotionHtml(p.product_name || '-')}</td>
                        <td>${promotionHtml(promotionDateRange(p))}</td>
                        <td>${p.price ? '€' + p.price.toFixed(2) : '-'} ${p.original_price ? '<small style="text-decoration:line-through;color:#999">€' + p.original_price.toFixed(2) + '</small>' : ''}</td>
                        <td>${promotionHtml(p.store_name || '-')}</td>
                        <td>${p.url && /^https?:\\/\\//i.test(p.url) ? '<a href="' + promotionHtml(p.url) + '" target="_blank" rel="noopener noreferrer" style="color:#3b82f6;text-decoration:none;font-size:12px;">🔗 Link</a>' : '<span style="color:#94a3b8;font-size:12px;">—</span>'}</td>
                        <td>${promotionIsActive(p) ? '<span class="badge badge-success">Ενεργή</span>' : '<span class="badge badge-warning">Ανενεργή</span>'}</td>
                        <td>${p.views_count || 0}</td>
                        <td>${p.clicks_count || 0}</td>
                        <td>
                            <button class="btn btn-secondary" onclick="togglePromotion(this.closest('tr').dataset.promoId, ${!p.is_active})">${p.is_active ? 'Απενεργ.' : 'Ενεργ.'}</button>
                            <button class="btn btn-primary" style="margin:0 4px;" onclick="editPromotion(this.closest('tr').dataset.promoId)">✏️ Επεξ/σία</button>
                            <button class="btn btn-danger" onclick="deletePromotion(this.closest('tr').dataset.promoId)">🗑️ Διαγραφή</button>
                        </td>
                    </tr>
                `).join('') || '<tr><td colspan="11" style="text-align:center;padding:40px;color:#999;">Δεν υπάρχουν προσφορές σε αυτή την κατάσταση.</td></tr>';
            } catch (err) {
                console.error('Error loading promotions:', err);
                if (sequence === promotionLoadSequence) {
                    promotionTotal = 0;
                    document.getElementById('promotionPageInfo').textContent = '';
                    document.getElementById('promotionsTable').innerHTML = '<tr><td colspan="11">Αποτυχία φόρτωσης. Πατήστε Ανανέωση για νέα προσπάθεια.</td></tr>';
                }
            } finally {
                if (sequence === promotionLoadSequence) {
                    promotionLoading = false;
                    updatePromotionSelection();
                }
            }
        }

        async function deleteSelectedPromotions() {
            if (promotionLoading || promotionDeleting || !selectedPromotionIds.size) return;
            const ids = [...selectedPromotionIds];
            const activeCount = promotionRows.filter(p => selectedPromotionIds.has(p._id) && promotionIsActive(p)).length;
            const warning = activeCount ? ` Προσοχή: ${activeCount} από αυτές είναι ενεργές.` : '';
            if (!confirm(`Να διαγραφούν οριστικά οι ${ids.length} επιλεγμένες προσφορές;${warning} Η διαγραφή δεν αναιρείται.`)) return;
            promotionDeleting = true;
            updatePromotionSelection();
            let completed = false;
            try {
                const res = await apiCall('/admin/promotions/bulk-delete', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({ids}),
                });
                if (!res.ok) {
                    const data = await res.json().catch(() => ({}));
                    throw new Error(typeof data.detail === 'string' ? data.detail : 'Η διαγραφή απέτυχε. Δοκιμάστε ξανά.');
                }
                const data = await res.json();
                selectedPromotionIds.clear();
                completed = true;
                alert(`Διαγράφηκαν ${data.deleted} προσφορές.` + (data.not_found ? ` ${data.not_found} δεν βρέθηκαν (πιθανόν είχαν ήδη διαγραφεί).` : ''));
            } catch (err) {
                alert('Σφάλμα: ' + err.message);
            } finally {
                promotionDeleting = false;
                updatePromotionSelection();
            }
            if (completed) await loadPromotions();
        }
        
        async function importPromotionsExcel(input) {
            const file = input.files[0];
            if (!file) return;
            const fd = new FormData();
            fd.append('file', file);
            try {
                const res = await fetch(`${API_BASE}/admin/promotions/bulk-import?admin_token=${adminToken}`, {
                    method: 'POST', body: fd
                });
                const data = await res.json();
                if (!res.ok) {
                    alert('Σφάλμα: ' + (data.detail || 'Αποτυχία εισαγωγής'));
                } else {
                    let msg = `✅ ${data.created} νέες, ${data.updated} ενημερώθηκαν, ${data.skipped} απορρίφθηκαν`;
                    if (data.errors && data.errors.length) {
                        msg += '\\n\\nΑπορρίψεις:\\n' + data.errors.slice(0, 10)
                            .map(e => `Γραμμή ${e.row}: ${e.reason}`).join('\\n');
                    }
                    alert(msg);
                    loadPromotions();
                }
            } catch (err) {
                alert('Σφάλμα σύνδεσης κατά την εισαγωγή');
            } finally {
                input.value = '';
            }
        }

        async function loadPromoCodes() {
            try {
                const res = await apiCall('/admin/promo-codes');
                const data = await res.json();
                
                document.getElementById('promoCodesTable').innerHTML = (data.promo_codes || []).map(p => `
                    <tr>
                        <td><strong>${p.code}</strong></td>
                        <td>${p.duration_days} ημέρες</td>
                        <td>${p.used_count || 0}${p.max_uses ? '/' + p.max_uses : ''}</td>
                        <td><span class="badge ${p.is_active ? 'badge-success' : 'badge-warning'}">${p.is_active ? 'Ενεργός' : 'Ανενεργός'}</span></td>
                        <td>
                            <button class="btn btn-secondary" onclick="togglePromoCode('${p.code}', ${!p.is_active})">${p.is_active ? 'Απενεργ.' : 'Ενεργ.'}</button>
                            <button class="btn btn-danger" onclick="deletePromoCode('${p.code}')">Διαγραφή</button>
                        </td>
                    </tr>
                `).join('') || '<tr><td colspan="5" style="text-align:center;padding:40px;color:#999;">Δεν υπάρχουν promo codes</td></tr>';
            } catch (err) {
                console.error('Error loading promo codes:', err);
            }
        }
        
        // Modals
        function openPromotionModal() {
            document.getElementById('promotionForm').reset();
            document.getElementById('promotionModal').classList.add('active');
        }
        
        function openPromoCodeModal() {
            document.getElementById('promoCodeForm').reset();
            document.getElementById('promoCodeModal').classList.add('active');
        }
        
        function closeModal(id) {
            document.getElementById(id).classList.remove('active');
        }
        
        async function savePromotion() {
            const promo = {
                title: document.getElementById('promoTitle').value,
                description: document.getElementById('promoDescription').value,
                product_name: document.getElementById('promoProductName').value,
                price: parseFloat(document.getElementById('promoPrice').value) || null,
                original_price: parseFloat(document.getElementById('promoOriginalPrice').value) || null,
                store_name: document.getElementById('promoStoreName').value,
                barcode_code: document.getElementById('promoBarcodeCode').value,
                image_url: document.getElementById('promoImageUrl').value,
                url: document.getElementById('promoUrl').value || null,
                start_date: document.getElementById('promoStartDate').value || null,
                end_date: document.getElementById('promoEndDate').value || null,
                priority: parseInt(document.getElementById('promoPriority').value) || 10,
                target_all_users: true
            };
            
            try {
                await fetch(`${API_BASE}/admin/promotions?admin_token=${adminToken}`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(promo)
                });
                closeModal('promotionModal');
                loadPromotions();
                alert('Η προώθηση δημιουργήθηκε!');
            } catch (err) {
                alert('Σφάλμα');
            }
        }
        
        async function togglePromotion(id, isActive) {
            if (promotionLoading || promotionDeleting) return;
            try {
                const res = await apiCall('/admin/promotions/' + encodeURIComponent(id), {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ is_active: isActive })
                });
                if (!res.ok) throw new Error('Δεν αποθηκεύτηκε η αλλαγή κατάστασης.');
                await loadPromotions();
            } catch (err) {
                alert('Σφάλμα: ' + err.message);
            }
        }
        
        async function deletePromotion(id) {
            if (promotionLoading || promotionDeleting) return;
            if (!confirm('Διαγραφή προώθησης;')) return;
            try {
                const res = await apiCall('/admin/promotions/' + encodeURIComponent(id), { method: 'DELETE' });
                if (!res.ok) throw new Error('Η διαγραφή απέτυχε.');
                await loadPromotions();
            } catch (err) {
                alert('Σφάλμα: ' + err.message);
            }
        }

          async function editPromotion(id) {
              try {
                  const p = promotionRows.find(x => x._id === id);
                  if (!p) return alert('Δεν βρέθηκε η προώθηση');
                  document.getElementById('editPromoId').value = p._id;
                  document.getElementById('editPromoTitle').value = p.title || '';
                  document.getElementById('editPromoDescription').value = p.description || '';
                  document.getElementById('editPromoProductName').value = p.product_name || '';
                  document.getElementById('editPromoPrice').value = p.price || '';
                  document.getElementById('editPromoOriginalPrice').value = p.original_price || '';
                  document.getElementById('editPromoStore').value = p.store_name || '';
                  document.getElementById('editPromoBarcodeCode').value = p.barcode_code || '';
                  document.getElementById('editPromoImageUrl').value = p.image_url || '';
                  document.getElementById('editPromoUrl').value = p.url || '';
                  document.getElementById('editPromoStartDate').value = p.start_date ? p.start_date.split('T')[0] : '';
                  document.getElementById('editPromoEndDate').value = p.end_date ? p.end_date.split('T')[0] : '';
                  document.getElementById('editPromoPriority').value = p.priority ?? 10;
                  document.getElementById('editPromoActive').checked = p.is_active !== false;
                  document.getElementById('editPromoModal').style.display = 'flex';
              } catch (err) {
                  alert('Σφάλμα φόρτωσης: ' + err.message);
              }
          }

          async function savePromoEdit() {
              const id = document.getElementById('editPromoId').value;
              const startVal = document.getElementById('editPromoStartDate').value;
              const endVal = document.getElementById('editPromoEndDate').value;
              const updates = {
                  title: document.getElementById('editPromoTitle').value,
                  description: document.getElementById('editPromoDescription').value,
                  product_name: document.getElementById('editPromoProductName').value,
                  price: parseFloat(document.getElementById('editPromoPrice').value) || null,
                  original_price: parseFloat(document.getElementById('editPromoOriginalPrice').value) || null,
                  store_name: document.getElementById('editPromoStore').value,
                  barcode_code: document.getElementById('editPromoBarcodeCode').value,
                  image_url: document.getElementById('editPromoImageUrl').value,
                  url: document.getElementById('editPromoUrl').value || null,
                  start_date: startVal ? new Date(startVal).toISOString() : null,
                  end_date: endVal ? new Date(endVal).toISOString() : null,
                  priority: parseInt(document.getElementById('editPromoPriority').value) || 10,
                  is_active: document.getElementById('editPromoActive').checked,
              };
              try {
                  const res = await fetch(`${API_BASE}/admin/promotions/${id}?admin_token=${adminToken}`, {
                      method: 'PATCH',
                      headers: {'Content-Type': 'application/json'},
                      body: JSON.stringify(updates)
                  });
                  if (!res.ok) throw new Error(await res.text());
                  document.getElementById('editPromoModal').style.display = 'none';
                  loadPromotions();
              } catch (err) {
                  alert('Σφάλμα αποθήκευσης: ' + err.message);
              }
          }
        
        async function savePromoCode() {
            const code = document.getElementById('pcCode').value.toUpperCase();
            const days = parseInt(document.getElementById('pcDays').value);
            const maxUses = document.getElementById('pcMaxUses').value ? parseInt(document.getElementById('pcMaxUses').value) : null;
            
            try {
                await fetch(`${API_BASE}/admin/promo-codes?admin_token=${adminToken}`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ code, duration_days: days, max_uses: maxUses })
                });
                closeModal('promoCodeModal');
                loadPromoCodes();
                alert('Ο κωδικός δημιουργήθηκε!');
            } catch (err) {
                alert('Σφάλμα');
            }
        }
        
        async function togglePromoCode(code, isActive) {
            try {
                await fetch(`${API_BASE}/admin/promo-codes/${code}/toggle?is_active=${isActive}&admin_token=${adminToken}`, { method: 'PATCH' });
                loadPromoCodes();
            } catch (err) {
                alert('Σφάλμα');
            }
        }
        
        async function deletePromoCode(code) {
            if (!confirm('Διαγραφή κωδικού ' + code + ';')) return;
            try {
                await fetch(`${API_BASE}/admin/promo-codes/${code}?admin_token=${adminToken}`, { method: 'DELETE' });
                loadPromoCodes();
            } catch (err) {
                alert('Σφάλμα');
            }
        }
        
        // Existing products modal
        async function openExistingProductsModal() {
            document.getElementById('existingProductsModal').classList.add('active');
            searchExistingProducts();
        }
        
        async function searchExistingProducts() {
            const search = document.getElementById('searchExistingProduct').value;
            let endpoint = `/admin/products/existing?limit=20`;
            if (search) endpoint += `&search=${encodeURIComponent(search)}`;
            
            try {
                const res = await apiCall(endpoint);
                const data = await res.json();
                
                document.getElementById('existingProductsTable').innerHTML = (data.products || []).map(p => `
                    <tr>
                        <td>${p.name}</td>
                        <td>${p.code || '-'}</td>
                        <td>€${p.avg_price.toFixed(2)}</td>
                        <td>${p.purchase_count}</td>
                        <td><button class="btn btn-primary" onclick="selectExistingProduct('${p.name.replace(/'/g, "\\'")}', ${p.avg_price})">Επιλογή</button></td>
                    </tr>
                `).join('') || '<tr><td colspan="5" style="text-align:center;padding:20px;">Δεν βρέθηκαν προϊόντα</td></tr>';
            } catch (err) {
                console.error('Error:', err);
            }
        }
        
        function selectExistingProduct(name, price) {
            closeModal('existingProductsModal');
            document.getElementById('promoProductName').value = name;
            document.getElementById('promoOriginalPrice').value = price.toFixed(2);
            openPromotionModal();
        }
    </script>

    <!-- Grant Premium Modal -->
    <div class="modal-overlay" id="grantModal" style="display:none;" onclick="if(event.target===this)closeGrantModal()">
        <div class="modal" style="max-width:480px;width:90%;">
            <div class="modal-header">
                <h3 id="grantModalTitle">Grant Premium</h3>
                <button class="modal-close" onclick="closeGrantModal()">&times;</button>
            </div>
            <div class="modal-body">
                <div class="modal-date-row">
                    <div class="form-group">
                        <label>Start Date</label>
                        <input type="date" id="grantStartDate" style="width:100%;padding:10px;border:2px solid #e5e7eb;border-radius:8px;font-size:14px;" />
                    </div>
                    <div class="form-group">
                        <label>End Date</label>
                        <input type="date" id="grantEndDate" style="width:100%;padding:10px;border:2px solid #e5e7eb;border-radius:8px;font-size:14px;" />
                    </div>
                </div>
            </div>
            <div style="display:flex;justify-content:flex-end;gap:10px;padding:16px 24px;border-top:1px solid #e5e7eb;">
                <button class="btn btn-secondary" onclick="closeGrantModal()">Cancel</button>
                <button class="btn-grant" style="padding:10px 24px;font-size:14px;border-radius:8px;" onclick="submitGrantPremium()">Activate Premium</button>
            </div>
        </div>
    </div>

</body>
</html>'''
    return html_content

@api_router.get("/admin/store-reviews")
async def get_store_reviews(
    admin_key: str = Query(None),
    admin_token: str = Query(None),
    status: str = Query(default="pending")
):
    """Get all store review requests (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    query = {} if status == "all" else {"status": status}
    reviews = await db.store_review_requests.find(query, {"_id": 0}).sort("created_at", -1).to_list(100)
    
    return {
        "total": len(reviews),
        "reviews": reviews
    }


@api_router.post("/admin/store-reviews/{review_id}/approve")
async def approve_store_review(
    review_id: str,
    admin_key: str = Query(None),
    admin_token: str = Query(None)
):
    """Approve a store review request and add it to known stores (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    review = await db.store_review_requests.find_one({"id": review_id})
    if not review:
        raise HTTPException(status_code=404, detail="Review not found")
    
    clean_vat = re.sub(r'\D', '', review.get("vat") or "")
    if not re.fullmatch(r'[0-9]{9}', clean_vat):
        review_url = review.get("receipt_url") or ""
        clean_vat = (
            extract_impact_vat_from_url(review_url)
            or extract_s1ecos_vat_from_url(review_url)
        )
        recovered_store_name = ""
        review_provider = detect_provider(review_url)
        if not re.fullmatch(r'[0-9]{9}', clean_vat) and review_provider in {'aade', 'eskap'}:
            try:
                html = await fetch_html(review_url)
                parsed_review = parse_aade_receipt(html, review_url) if review_provider == 'aade' else parse_eskap_receipt(html, review_url)
                clean_vat = re.sub(r'\D', '', parsed_review.get("store_vat", "") or "")
                recovered_store_name = parsed_review.get("store_name", "") or ""
            except Exception as e:
                logger.warning(f"[store-review] Could not recover issuer details for review {review_id}: {e}")
        if not re.fullmatch(r'[0-9]{9}', clean_vat):
            raise HTTPException(status_code=400, detail="Η έγκριση απαιτεί έγκυρο εννεαψήφιο ΑΦΜ.")
        review_updates = {"vat": clean_vat}
        current_store_name = (review.get("store_name") or "").strip()
        if recovered_store_name and current_store_name in {"", "Άγνωστο Κατάστημα", "Δεν δόθηκε"}:
            review_updates["store_name"] = recovered_store_name
            review["store_name"] = recovered_store_name
        await db.store_review_requests.update_one(
            {"id": review_id},
            {"$set": review_updates},
        )

    # Persist the approved store so it survives restarts...
    await db.approved_stores.update_one(
        {"vat": clean_vat},
        {"$set": {
            "vat": clean_vat,
            "store_name": (review.get("store_name") or "").strip(),
            "approved_at": datetime.now(timezone.utc).isoformat()
        }},
        upsert=True
    )

    # Mark the request approved only after the shared recognition record exists.
    await db.store_review_requests.update_one(
        {"id": review_id},
        {"$set": {
            "status": "approved",
            "approved_at": datetime.now(timezone.utc).isoformat()
        }}
    )

    # ...and refresh the in-memory mapping so the parser recognizes it immediately,
    # without a code change or redeploy.
    await refresh_approved_stores()

    return {"success": True, "message": f"Store {review['store_name']} approved"}


@api_router.post("/admin/store-reviews/{review_id}/reject")
async def reject_store_review(
    review_id: str,
    admin_key: str = Query(None),
    admin_token: str = Query(None),
    reason: str = Body(default="")
):
    """Reject a store review request (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    review = await db.store_review_requests.find_one({"id": review_id})
    if not review:
        raise HTTPException(status_code=404, detail="Review not found")
    
    await db.store_review_requests.update_one(
        {"id": review_id},
        {"$set": {
            "status": "rejected",
            "rejected_at": datetime.now(timezone.utc).isoformat(),
            "rejection_reason": reason
        }}
    )
    
    return {"success": True, "message": "Review rejected"}


@api_router.delete("/admin/store-reviews/{review_id}")
async def delete_store_review(
    review_id: str,
    admin_key: str = Query(None),
    admin_token: str = Query(None)
):
    """Delete a store review request (Admin only)."""
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    result = await db.store_review_requests.delete_one({"id": review_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Review not found")
    
    return {"success": True, "message": "Review deleted"}


@api_router.delete("/admin/approved-stores/{vat}")
async def remove_approved_store(
    vat: str,
    admin_key: str = Query(...)
):
    """Remove a store from the live approved list (Admin only).

    Deletes the db.approved_stores row so the parser stops recognizing that
    VAT, then refreshes the in-memory APPROVED_VAT_MAPPING immediately so the
    change takes effect without a redeploy. Used to undo a store that was
    approved by mistake.
    """
    if admin_key != ADMIN_PASSWORD:
        raise HTTPException(status_code=403, detail="Unauthorized")

    result = await db.approved_stores.delete_one({"vat": vat})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Approved store not found")

    # Refresh the in-memory mapping so the parser stops recognizing it immediately.
    await refresh_approved_stores()

    return {"success": True, "message": "Approved store removed"}


@api_router.get("/admin/stats")
async def get_admin_stats(
    admin_key: str = Query(None),
    admin_token: str = Query(None)
):
    """Get admin statistics (Admin only)."""
    # Verify admin access
    is_valid = admin_key == ADMIN_PASSWORD
    if not is_valid and admin_token:
        is_valid = await verify_admin_token(admin_token)
    if not is_valid:
        raise HTTPException(status_code=403, detail="Unauthorized")
    
    total_devices = await db.devices.count_documents({})
    total_receipts = await db.receipts.count_documents({})
    total_products = await db.products.count_documents({})
    pending_reviews = await db.store_review_requests.count_documents({"status": "pending"})
    approved_stores = await db.approved_stores.count_documents({})
    total_users = await db.users.count_documents({})
    total_promo_codes = await db.promo_codes.count_documents({})
    paid_users = await db.users.count_documents({"account_type": "paid"})
    
    # Get top stores by receipt count
    pipeline = [
        {"$group": {"_id": "$store_name", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
        {"$limit": 10}
    ]
    top_stores = await db.receipts.aggregate(pipeline).to_list(10)
    
    return {
        "total_devices": total_devices,
        "total_receipts": total_receipts,
        "total_products": total_products,
        "pending_reviews": pending_reviews,
        "approved_stores": approved_stores,
        "total_users": total_users,
        "total_promo_codes": total_promo_codes,
        "paid_users": paid_users,
        "top_stores": [{"name": s["_id"], "count": s["count"]} for s in top_stores]
    }


# ============ EMAIL NOTIFICATIONS ============

# Public base URL of the production API, used to build absolute links in emails
# (e.g. the "Διαχείριση Αιτήσεων" button). No trailing slash. Override via env if the
# domain ever changes; the default points at the live Coolify deployment.
PUBLIC_API_URL = os.environ.get("PUBLIC_API_URL", "https://api.apodixxi.app").rstrip("/")

# Email settings from environment
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "admin@example.com")
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("SMTP_FROM", "noreply@grocerytracker.app")

def send_admin_notification(subject: str, body: str):
    """Send email notification to admin. Non-blocking, logs errors."""
    if not SMTP_USER or not SMTP_PASSWORD:
        logger.info(f"Email notification skipped (SMTP not configured): {subject}")
        return False
    
    try:
        msg = MIMEMultipart('alternative')
        msg['Subject'] = subject
        msg['From'] = SMTP_FROM
        msg['To'] = ADMIN_EMAIL
        
        # HTML email body
        html_body = f"""
        <html>
        <body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #f5f5f5; padding: 20px;">
            <div style="max-width: 600px; margin: 0 auto; background: white; border-radius: 12px; padding: 24px; box-shadow: 0 2px 8px rgba(0,0,0,0.1);">
                <div style="text-align: center; margin-bottom: 20px;">
                    <h1 style="color: #0D9488; margin: 0;">🧾 apodixxi</h1>
                    <p style="color: #666; margin: 5px 0 0;">Admin Notification</p>
                </div>
                <hr style="border: none; border-top: 1px solid #eee; margin: 20px 0;">
                {body}
                <hr style="border: none; border-top: 1px solid #eee; margin: 20px 0;">
                <p style="color: #999; font-size: 12px; text-align: center;">
                    Αυτό το email στάλθηκε αυτόματα από το apodixxi Admin System.
                </p>
            </div>
        </body>
        </html>
        """
        
        msg.attach(MIMEText(body, 'plain'))
        msg.attach(MIMEText(html_body, 'html'))
        
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)
        
        logger.info(f"Email notification sent: {subject}")
        return True
    except Exception as e:
        logger.error(f"Failed to send email: {e}")
        return False


# ============ AI INTEGRATION WITH GROQ ============

# Groq API Configuration
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
AI_AVAILABLE = bool(GROQ_API_KEY)

if AI_AVAILABLE:
    logger.info("Groq AI enabled successfully")
else:
    logger.warning("GROQ_API_KEY not set - AI features disabled")

@api_router.get("/ai/status")
async def get_ai_status():
    """Diagnostic endpoint: check if Groq AI is configured and available."""
    return {
        "available": AI_AVAILABLE,
        "model": "qwen/qwen3.8-27b" if AI_AVAILABLE else None,
        "key_configured": bool(GROQ_API_KEY),
    }

# Master Categories for AI Classification
from categories import CATEGORIES, MAIN_CATEGORIES, validate_category, build_ai_category_list, DEFAULT_MAIN_CATEGORY, DEFAULT_SUB_CATEGORY

MASTER_CATEGORIES = MAIN_CATEGORIES  # 15 main categories — kept for backward compat

_AI_CATEGORY_LIST = build_ai_category_list()  # built once at startup

async def generate_ai_content(prompt: str) -> str:
    """Generate content using Groq AI."""
    if not AI_AVAILABLE:
        raise HTTPException(status_code=503, detail="AI service not available")
    
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {GROQ_API_KEY}",
                    "Content-Type": "application/json"
                },
                json={
                    "model": "qwen/qwen3.8-27b",
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": 1024,
                    "temperature": 0.7
                }
            )
            response.raise_for_status()
            data = response.json()
            return data["choices"][0]["message"]["content"]
    except httpx.HTTPStatusError as e:
        logger.error(f"Groq AI HTTP error: {e.response.status_code} {e.response.text}")
        raise HTTPException(status_code=500, detail=f"AI error: {e.response.status_code}: {e.response.text}")
    except Exception as e:
        logger.error(f"Groq AI error: {e}")
        raise HTTPException(status_code=500, detail=f"AI error: {str(e)}")

async def classify_product_with_ai(product_name: str, store_name: str = "") -> dict:
    """Classify a product into one of the 15 main + 68 sub categories.
    Returns {"mainCategory": str, "subCategory": str}.
    """
    fallback = {"mainCategory": DEFAULT_MAIN_CATEGORY, "subCategory": DEFAULT_SUB_CATEGORY}
    if not AI_AVAILABLE:
        return fallback

    try:
        prompt = f"""Είσαι σύστημα κατηγοριοποίησης προϊόντων ελληνικού supermarket.
Κατηγοριοποίησε το παρακάτω προϊόν επιλέγοντας ΑΚΡΙΒΩΣ μία Κύρια Κατηγορία και μία Υποκατηγορία από τη λίστα.

ΛΙΣΤΑ ΚΑΤΗΓΟΡΙΩΝ:
{_AI_CATEGORY_LIST}

Προϊόν: {product_name}
{f'Κατάστημα: {store_name}' if store_name else ''}

Απάντησε ΜΟΝΟ σε μορφή JSON χωρίς εξηγήσεις:
{{"mainCategory": "<Κύρια Κατηγορία>", "subCategory": "<Υποκατηγορία>"}}"""

        response_text = await generate_ai_content(prompt)

        json_match = re.search(r'\{[^{}]+\}', response_text, re.DOTALL)
        if json_match:
            parsed = json.loads(json_match.group())
            main_cat = parsed.get("mainCategory", "").strip()
            sub_cat = parsed.get("subCategory", "").strip()
            main_cat, sub_cat = validate_category(main_cat, sub_cat)
            return {"mainCategory": main_cat, "subCategory": sub_cat}

        return fallback
    except Exception as e:
        logger.error(f"AI classification error: {e}")
        return fallback


async def batch_classify_products(products: list) -> dict:
    """Classify up to 30 products in a single AI call.
    Returns {description: {"mainCategory": str, "subCategory": str}}.
    """
    fallback_entry = {"mainCategory": DEFAULT_MAIN_CATEGORY, "subCategory": DEFAULT_SUB_CATEGORY}
    if not AI_AVAILABLE or not products:
        return {p: fallback_entry for p in products}

    try:
        batch = products[:30]
        products_list = "\n".join([f'"{p}"' for p in batch])

        prompt = f"""Είσαι σύστημα κατηγοριοποίησης προϊόντων ελληνικού supermarket.
Κατηγοριοποίησε ΚΑΘΕ προϊόν από τη λίστα επιλέγοντας ΑΚΡΙΒΩΣ μία Κύρια Κατηγορία και μία Υποκατηγορία.

ΛΙΣΤΑ ΚΑΤΗΓΟΡΙΩΝ:
{_AI_CATEGORY_LIST}

ΠΡΟΪΟΝΤΑ:
{products_list}

Απάντησε ΜΟΝΟ σε μορφή JSON χωρίς εξηγήσεις:
{{
  "<προϊόν>": {{"mainCategory": "<Κύρια Κατηγορία>", "subCategory": "<Υποκατηγορία>"}},
  ...
}}"""

        response_text = await generate_ai_content(prompt)

        # Strip markdown code fences that some models add
        response_clean = re.sub(r'```(?:json)?\s*|\s*```', '', response_text).strip()

        json_match = re.search(r'\{.*\}', response_clean, re.DOTALL)
        if json_match:
            json_str = json_match.group()
            try:
                raw = json.loads(json_str)
            except json.JSONDecodeError:
                # Fix trailing commas
                json_str = re.sub(r',\s*}', '}', re.sub(r',\s*]', ']', json_str))
                try:
                    raw = json.loads(json_str)
                except json.JSONDecodeError as je:
                    logger.warning(f"Could not parse AI JSON: {je}")
                    return {p: fallback_entry for p in batch}
            validated: dict = {}
            for product, cats in raw.items():
                if isinstance(cats, dict):
                    main_cat, sub_cat = validate_category(
                        cats.get("mainCategory", "").strip(),
                        cats.get("subCategory", "").strip()
                    )
                    validated[product] = {"mainCategory": main_cat, "subCategory": sub_cat}
                else:
                    validated[product] = fallback_entry
            # Build normalized lookup for fuzzy matching (AI may slightly rename products)
            norm_lookup = {k.strip().lower(): v for k, v in validated.items()}
            # Fill in any products that the AI skipped or renamed
            for p in batch:
                if p not in validated:
                    fuzzy = norm_lookup.get(p.strip().lower())
                    validated[p] = fuzzy if fuzzy else fallback_entry
            return validated

        logger.warning("AI response did not contain valid JSON object")
        return {p: fallback_entry for p in batch}
    except Exception as e:
        logger.error(f"Batch AI classification error: {e}")
        return {p: fallback_entry for p in products}

class AIInsightRequest(BaseModel):
    device_id: str
    insight_type: str = "spending"  # spending, savings, recommendations

class AIChatRequest(BaseModel):
    device_id: str
    message: str
    session_id: Optional[str] = None

class AIRecommendationRequest(BaseModel):
    device_id: str
    category: Optional[str] = None
    limit: int = 5

@api_router.post("/ai/insights")
async def get_ai_insights(request: AIInsightRequest, current_user: dict = Depends(get_current_user)):
    """Get AI-powered insights about user's shopping habits."""
    if not AI_AVAILABLE:
        raise HTTPException(status_code=503, detail="AI service not available")
    
    # Fetch user's receipt data (scoped to the authenticated account)
    receipts = await db.receipts.find(receipt_owner_query(current_user)).to_list(100)
    
    if not receipts:
        return {"insight": "Δεν υπάρχουν αρκετά δεδομένα για ανάλυση. Σκανάρετε περισσότερες αποδείξεις!"}
    
    # Calculate statistics
    total_spent = sum(r.get("total_amount", r.get("total", 0)) for r in receipts)
    stores = {}
    categories = {}
    products = {}
    
    for receipt in receipts:
        store = receipt.get("store_name", "Άγνωστο")
        stores[store] = stores.get(store, 0) + receipt.get("total_amount", receipt.get("total", 0))
        
        for item in receipt.get("items", []):
            cat = item.get("mainCategory") or item.get("category", "Τρόφιμα")
            categories[cat] = categories.get(cat, 0) + item.get("total_price", 0)
            
            name = item.get("name", "")
            if name:
                products[name] = products.get(name, 0) + item.get("quantity", 1)
    
    # Prepare context for AI
    top_stores = sorted(stores.items(), key=lambda x: x[1], reverse=True)[:5]
    top_categories = sorted(categories.items(), key=lambda x: x[1], reverse=True)[:5]
    top_products = sorted(products.items(), key=lambda x: x[1], reverse=True)[:10]
    
    context = f"""
Στοιχεία χρήστη apodixxi:
- Συνολικές αποδείξεις: {len(receipts)}
- Συνολικά έξοδα: {total_spent:.2f}€
- Top καταστήματα: {', '.join([f'{s[0]} ({s[1]:.2f}€)' for s in top_stores])}
- Top κατηγορίες: {', '.join([f'{c[0]} ({c[1]:.2f}€)' for c in top_categories])}
- Συχνά προϊόντα: {', '.join([f'{p[0]} (x{p[1]})' for p in top_products])}
"""
    
    # Create AI prompt based on insight type
    if request.insight_type == "spending":
        prompt = f"""Με βάση τα παρακάτω δεδομένα αγορών, δώσε μια σύντομη ανάλυση (2-3 προτάσεις) για τα έξοδα του χρήστη στα ελληνικά:
{context}

Δώσε πρακτικές συμβουλές για εξοικονόμηση χρημάτων."""
    
    elif request.insight_type == "savings":
        prompt = f"""Με βάση τα παρακάτω δεδομένα αγορών, προτείνε 3 συγκεκριμένους τρόπους εξοικονόμησης στα ελληνικά:
{context}

Να είσαι συγκεκριμένος με ποσά και καταστήματα."""
    
    else:  # recommendations
        prompt = f"""Με βάση τα παρακάτω δεδομένα αγορών, προτείνε προϊόντα ή προσφορές που μπορεί να ενδιαφέρουν τον χρήστη στα ελληνικά:
{context}

Προτείνε 3-5 προϊόντα με βάση τις αγοραστικές του συνήθειες."""
    
    try:
        response_text = await generate_ai_content(prompt)
        
        return {
            "insight": response_text.strip(),
            "stats": {
                "total_receipts": len(receipts),
                "total_spent": round(total_spent, 2),
                "top_store": top_stores[0][0] if top_stores else None,
                "top_category": top_categories[0][0] if top_categories else None
            }
        }
    except Exception as e:
        logger.error(f"AI insight error: {e}")
        raise HTTPException(status_code=500, detail=f"AI error: {str(e)}")


@api_router.post("/ai/chat")
async def ai_chat(request: AIChatRequest, current_user: dict = Depends(get_current_user)):
    """Chat with AI assistant about shopping habits."""
    if not AI_AVAILABLE:
        raise HTTPException(status_code=500, detail="AI service not configured")
    
    # Fetch user's receipt data for context (scoped to the authenticated account)
    receipts = await db.receipts.find(receipt_owner_query(current_user)).to_list(50)
    
    # Build context
    total_spent = sum(r.get("total_amount", r.get("total", 0)) for r in receipts)
    recent_receipts = receipts[:5] if receipts else []
    
    context = f"""
Πληροφορίες χρήστη:
- Αριθμός αποδείξεων: {len(receipts)}
- Συνολικά έξοδα: {total_spent:.2f}€
- Πρόσφατες αγορές: {', '.join([r.get('store_name', 'Άγνωστο') for r in recent_receipts])}
"""
    
    # Best-price lookup from community pool for price-related queries
    price_keywords = ["τιμ", "φθην", "φτην", "καλύτερ", "ακριβ", "κοστ", "που αγορ"]
    message_lower = request.message.lower()
    if any(kw in message_lower for kw in price_keywords):
        stop_words = {"που", "το", "την", "τον", "τα", "για", "τιμη", "τιμες", "βρω",
                      "να", "στο", "στη", "στα", "πιο", "μου", "σου", "ειναι", "ειναι"}
        words = [w for w in re.sub(r'[^\w\s]', ' ', request.message).split()
                 if len(w) > 2 and w.lower() not in stop_words]
        if words:
            product_query = ' '.join(words[:2])
            try:
                pattern_bp = re.compile(re.escape(product_query), re.IGNORECASE)
                bp_pipeline = [
                    {"$unwind": "$items"},
                    {"$match": {"items.description": {"$regex": pattern_bp}, "items.unit_price": {"$gt": 0}}},
                    {"$group": {"_id": "$store_name", "min_price": {"$min": "$items.unit_price"}, "count": {"$sum": 1}}},
                    {"$sort": {"min_price": 1}},
                    {"$limit": 3}
                ]
                bp_results = await db.receipts.aggregate(bp_pipeline).to_list(3)
                if bp_results:
                    price_lines = "\n".join(
                        f"  - {r['_id'] or 'Άγνωστο'}: {r['min_price']:.2f}€ ({r['count']} αγορές)"
                        for r in bp_results
                    )
                    context += f"\nΤιμές κοινότητας για '{product_query}':\n{price_lines}\n"
            except Exception:
                pass

    session_id = request.session_id or f"chat_{request.device_id}_{uuid.uuid4().hex[:8]}"
    
    try:
        system_prompt = f"""Είσαι ο AI βοηθός του apodixxi, μιας εφαρμογής παρακολούθησης αποδείξεων supermarket στην Ελλάδα.
Απαντάς πάντα στα ελληνικά, σύντομα και φιλικά.
{context}
Μπορείς να βοηθήσεις με ερωτήσεις σχετικά με:
- Έξοδα και στατιστικά αγορών
- Συμβουλές εξοικονόμησης
- Σύγκριση τιμών μεταξύ καταστημάτων
- Προτάσεις προϊόντων

Χρήστης: {request.message}"""
        
        response_text = await generate_ai_content(system_prompt)
        
        # Store chat message in database
        await db.ai_chats.insert_one({
            "device_id": request.device_id,
            "session_id": session_id,
            "user_message": request.message,
            "ai_response": response_text,
            "created_at": datetime.now(timezone.utc).isoformat()
        })
        
        return {
            "response": response_text,
            "session_id": session_id
        }
    except Exception as e:
        logger.error(f"AI chat error: {e}")
        raise HTTPException(status_code=500, detail=f"AI error: {str(e)}")


@api_router.post("/ai/smart-recommendations")
async def get_ai_recommendations(request: AIRecommendationRequest, current_user: dict = Depends(get_current_user)):
    """Get AI-powered product recommendations based on shopping history."""
    if not AI_AVAILABLE:
        raise HTTPException(status_code=500, detail="AI service not configured")
    
    # Fetch user's purchase history (scoped to the authenticated account)
    receipts = await db.receipts.find(receipt_owner_query(current_user)).to_list(100)
    
    if not receipts:
        return {"recommendations": [], "message": "Σκανάρετε αποδείξεις για εξατομικευμένες προτάσεις!"}
    
    # Analyze purchase patterns
    products = {}
    stores = set()
    categories = {}
    
    for receipt in receipts:
        stores.add(receipt.get("store_name", ""))
        for item in receipt.get("items", []):
            name = item.get("name", "")
            cat = item.get("mainCategory") or item.get("category", "Τρόφιμα")
            price = item.get("unit_price", 0)
            
            if name:
                if name not in products:
                    products[name] = {"count": 0, "total_spent": 0, "category": cat, "avg_price": 0}
                products[name]["count"] += item.get("quantity", 1)
                products[name]["total_spent"] += item.get("total_price", 0)
    
    top_products = sorted(products.items(), key=lambda x: x[1]["count"], reverse=True)[:15]
    
    category_filter = f"για την κατηγορία {request.category}" if request.category else ""
    
    prompt = f"""Με βάση το ιστορικό αγορών του χρήστη, προτείνε {request.limit} προϊόντα {category_filter} στα ελληνικά.

Συχνά αγοραζόμενα προϊόντα:
{chr(10).join([f'- {p[0]} (x{p[1]["count"]}, κατηγορία: {p[1]["category"]})' for p in top_products])}

Καταστήματα που ψωνίζει: {', '.join(list(stores)[:5])}

Απάντησε σε μορφή JSON array με objects που έχουν: title, description, reason, estimated_savings (προαιρετικό)
Παράδειγμα: [{{"title": "Γάλα σε προσφορά", "description": "Αγοράζετε συχνά γάλα - δείτε προσφορές", "reason": "Βασισμένο στις αγορές σας"}}]"""

    try:
        system_prompt = "Είσαι ένας έξυπνος βοηθός αγορών. Απαντάς ΜΟΝΟ με valid JSON, χωρίς markdown.\n\n" + prompt
        response_text = await generate_ai_content(system_prompt)
        
        # Try to parse JSON response
        try:
            # Clean up response if it has markdown
            clean_response = response_text.strip()
            if clean_response.startswith("```"):
                clean_response = clean_response.split("```")[1]
                if clean_response.startswith("json"):
                    clean_response = clean_response[4:]
            recommendations = json.loads(clean_response)
        except:
            # If JSON parsing fails, return as text
            recommendations = [{"title": "AI Προτάσεις", "description": response_text, "reason": "AI-generated"}]
        
        return {
            "recommendations": recommendations[:request.limit],
            "source": "ai",
            "based_on_receipts": len(receipts)
        }
    except Exception as e:
        logger.error(f"AI recommendations error: {e}")
        raise HTTPException(status_code=500, detail=f"AI error: {str(e)}")


@api_router.get("/ai/weekly-summary")
async def get_weekly_summary(device_id: str = Query(None), current_user: dict = Depends(get_current_user)):
    """Get AI-generated weekly shopping summary."""
    if not AI_AVAILABLE:
        raise HTTPException(status_code=500, detail="AI service not configured")
    
    # Get receipts from last 7 days (scoped to the authenticated account)
    week_ago = datetime.now(timezone.utc) - timedelta(days=7)
    owner_q = receipt_owner_query(current_user)
    
    receipts = await db.receipts.find({
        **owner_q,
        "created_at": {"$gte": week_ago.isoformat()}
    }).to_list(100)
    
    if not receipts:
        # Try getting all receipts if none in last week
        receipts = await db.receipts.find(owner_q).to_list(20)
    
    if not receipts:
        return {
            "summary": "Δεν υπάρχουν αποδείξεις αυτή την εβδομάδα. Σκανάρετε τις αποδείξεις σας!",
            "stats": {}
        }
    
    total = sum(r.get("total_amount", r.get("total", 0)) for r in receipts)
    stores = {}
    items_count = 0
    
    for r in receipts:
        store = r.get("store_name", "Άγνωστο")
        stores[store] = stores.get(store, 0) + r.get("total_amount", r.get("total", 0))
        items_count += len(r.get("items", []))
    
    prompt = f"""Δημιούργησε μια σύντομη εβδομαδιαία ανασκόπηση αγορών (3-4 προτάσεις) στα ελληνικά:

- Συνολικά έξοδα: {total:.2f}€
- Αριθμός αποδείξεων: {len(receipts)}
- Αριθμός προϊόντων: {items_count}
- Καταστήματα: {', '.join([f'{s} ({v:.2f}€)' for s, v in stores.items()])}

Συμπεριέλαβε:
1. Σύνοψη εξόδων
2. Μια παρατήρηση για τις αγορές
3. Μια συμβουλή εξοικονόμησης"""

    try:
        system_prompt = "Είσαι φιλικός οικονομικός σύμβουλος. Δίνεις σύντομες, χρήσιμες συμβουλές στα ελληνικά.\n\n" + prompt
        response_text = await generate_ai_content(system_prompt)
        
        return {
            "summary": response_text,
            "stats": {
                "total_spent": round(total, 2),
                "receipts_count": len(receipts),
                "items_count": items_count,
                "stores": stores
            }
        }
    except Exception as e:
        logger.error(f"Weekly summary error: {e}")
        raise HTTPException(status_code=500, detail=f"AI error: {str(e)}")


# ============ IN-APP PURCHASES ============

class PurchaseVerifyRequest(BaseModel):
    receipt: str
    product_id: str
    platform: str  # 'ios' or 'android'
    user_email: Optional[str] = None

class PurchaseHistoryItem(BaseModel):
    product_id: str
    purchase_date: str
    expires_at: Optional[str] = None
    status: str

@api_router.post("/purchases/verify")
async def verify_purchase(request: PurchaseVerifyRequest):
    """Verify and process an in-app purchase."""
    
    # In production, you would verify the receipt with Apple/Google
    # For now, we trust the purchase and upgrade the user
    
    # Determine subscription duration based on product
    if "monthly" in request.product_id.lower():
        duration_days = 30
        plan_name = "apodixxi+ Μηνιαία"
    elif "yearly" in request.product_id.lower():
        duration_days = 365
        plan_name = "apodixxi+ Ετήσια"
    else:
        duration_days = 30
        plan_name = "apodixxi+"
    
    expires_at = datetime.now(timezone.utc) + timedelta(days=duration_days)
    
    # Update user subscription
    if request.user_email:
        user = await db.users.find_one({"email": request.user_email.lower()})
        if user:
            await db.users.update_one(
                {"_id": user["_id"]},
                {"$set": {
                    "account_type": "paid",
                    "subscription_expires_at": expires_at.isoformat(),
                    "subscription_plan": plan_name,
                    "last_purchase_date": datetime.now(timezone.utc).isoformat()
                }}
            )
    
    # Store purchase record
    purchase_record = {
        "id": str(uuid.uuid4()),
        "user_email": request.user_email,
        "product_id": request.product_id,
        "platform": request.platform,
        "receipt": request.receipt[:100] + "..." if len(request.receipt) > 100 else request.receipt,  # Truncate for storage
        "purchase_date": datetime.now(timezone.utc).isoformat(),
        "expires_at": expires_at.isoformat(),
        "status": "active"
    }
    
    await db.purchases.insert_one(purchase_record)
    
    logger.info(f"Purchase verified: {request.product_id} for {request.user_email}")
    
    return {
        "success": True,
        "message": "Η αγορά επαληθεύτηκε με επιτυχία!",
        "subscription": {
            "plan": plan_name,
            "expires_at": expires_at.isoformat(),
            "status": "active"
        }
    }


@api_router.get("/purchases/status")
async def get_purchase_status(user_email: str):
    """Get user's subscription status."""
    user = await db.users.find_one({"email": user_email.lower()})
    
    if not user:
        return {"status": "free", "has_subscription": False}
    
    account_type = user.get("account_type", "free")
    expires_at = user.get("subscription_expires_at")
    
    # Check if subscription is expired
    if expires_at:
        expires_date = datetime.fromisoformat(expires_at.replace('Z', '+00:00'))
        if expires_date < datetime.now(timezone.utc):
            account_type = "expired"
    
    return {
        "status": account_type,
        "has_subscription": account_type == "paid",
        "subscription_plan": user.get("subscription_plan"),
        "expires_at": expires_at
    }


@api_router.post("/purchases/restore")
async def restore_purchases(user_email: str):
    """Restore purchases for a user."""
    # Find active purchases for this user
    purchases = await db.purchases.find({
        "user_email": user_email.lower(),
        "status": "active"
    }).to_list(10)
    
    if not purchases:
        return {"success": False, "message": "Δεν βρέθηκαν προηγούμενες αγορές"}
    
    # Find the most recent valid purchase
    valid_purchase = None
    for purchase in purchases:
        expires_at = purchase.get("expires_at")
        if expires_at:
            expires_date = datetime.fromisoformat(expires_at.replace('Z', '+00:00'))
            if expires_date > datetime.now(timezone.utc):
                valid_purchase = purchase
                break
    
    if valid_purchase:
        # Restore subscription
        await db.users.update_one(
            {"email": user_email.lower()},
            {"$set": {
                "account_type": "paid",
                "subscription_expires_at": valid_purchase["expires_at"],
                "subscription_plan": valid_purchase.get("product_id", "apodixxi+")
            }}
        )
        return {
            "success": True,
            "message": "Η συνδρομή σου επαναφέρθηκε!",
            "subscription": {
                "expires_at": valid_purchase["expires_at"]
            }
        }
    
    return {"success": False, "message": "Δεν βρέθηκαν ενεργές συνδρομές"}


# ============ APP ICON DOWNLOAD ============

@api_router.get("/assets/icon.png")
async def get_app_icon():
    """Download the app icon."""
    icon_path = "/app/backend/icon.png"
    return FileResponse(icon_path, media_type="image/png", filename="apodixxi-icon.png")

@api_router.get("/download-icon", response_class=HTMLResponse)
async def download_icon_page():
    """Page to download app icon."""
    import base64
    with open("/app/backend/icon.png", "rb") as f:
        icon_base64 = base64.b64encode(f.read()).decode()
    
    html = f'''<!DOCTYPE html>
<html>
<head>
    <title>Download apodixxi Icon</title>
    <style>
        body {{ font-family: Arial; background: #111827; color: white; text-align: center; padding: 50px; }}
        img {{ width: 256px; height: 256px; border-radius: 50px; margin: 20px; }}
        a {{ display: inline-block; background: #2dd4bf; color: #111827; padding: 15px 30px; 
             text-decoration: none; border-radius: 10px; font-weight: bold; margin: 20px; }}
        a:hover {{ background: #14b8a6; }}
    </style>
</head>
<body>
    <h1>apodixxi App Icon</h1>
    <p>1024x1024 PNG - Ready for Google Play Store</p>
    <img src="data:image/png;base64,{icon_base64}" alt="apodixxi icon">
    <br>
    <a href="data:image/png;base64,{icon_base64}" download="apodixxi-icon.png">📥 Download Icon</a>
    <p style="color: #888; margin-top: 30px;">Right-click on image → Save image as...</p>
</body>
</html>'''
    return HTMLResponse(content=html)


# ============ ACCOUNT DELETION ============

@api_router.delete("/account/delete")
async def delete_account(current_user: dict = Depends(get_current_user)):
    """Delete user account and all associated data."""
    user_id = current_user["_id"]
    
    # Delete all user data (receipts are owned by the account, not the device)
    await db.receipts.delete_many(receipt_owner_query(current_user))
    await db.users.delete_one({"_id": user_id})
    
    return {"success": True, "message": "Ο λογαριασμός και όλα τα δεδομένα διαγράφηκαν επιτυχώς"}

@api_router.post("/account/request-deletion")
async def request_account_deletion(email: str = Form(...)):
    """Request account deletion via email."""
    # Find user
    user = await db.users.find_one({"email": email})
    if not user:
        # Don't reveal if email exists
        return {"success": True, "message": "Αν υπάρχει λογαριασμός με αυτό το email, θα λάβετε οδηγίες διαγραφής."}
    
    # In production, send email with deletion link
    # For now, mark for deletion
    await db.users.update_one(
        {"email": email},
        {"$set": {"deletion_requested": True, "deletion_requested_at": datetime.now(timezone.utc).isoformat()}}
    )
    
    return {"success": True, "message": "Το αίτημα διαγραφής καταχωρήθηκε. Θα επεξεργαστεί εντός 48 ωρών."}

# Account Deletion Web Page
@api_router.get("/delete-account", response_class=HTMLResponse)
async def delete_account_page():
    """Serve account deletion request page."""
    html_content = '''<!DOCTYPE html>
<html lang="el">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Διαγραφή Λογαριασμού - apodixxi</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: linear-gradient(135deg, #111827 0%, #1f2937 100%);
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 20px;
        }
        .container {
            background: #1f2937;
            border-radius: 16px;
            padding: 40px;
            max-width: 500px;
            width: 100%;
            box-shadow: 0 25px 50px rgba(0,0,0,0.3);
        }
        .logo {
            width: 80px;
            height: 80px;
            background: #2dd4bf;
            border-radius: 20px;
            margin: 0 auto 24px;
            display: flex;
            align-items: center;
            justify-content: center;
        }
        .logo svg {
            width: 50px;
            height: 50px;
        }
        h1 {
            color: #fff;
            text-align: center;
            margin-bottom: 8px;
            font-size: 24px;
        }
        .subtitle {
            color: #9ca3af;
            text-align: center;
            margin-bottom: 32px;
            font-size: 14px;
        }
        .warning {
            background: rgba(239, 68, 68, 0.1);
            border: 1px solid rgba(239, 68, 68, 0.3);
            border-radius: 12px;
            padding: 16px;
            margin-bottom: 24px;
        }
        .warning h3 {
            color: #ef4444;
            font-size: 14px;
            margin-bottom: 8px;
        }
        .warning ul {
            color: #f87171;
            font-size: 13px;
            padding-left: 20px;
        }
        .warning li {
            margin-bottom: 4px;
        }
        .form-group {
            margin-bottom: 20px;
        }
        label {
            display: block;
            color: #d1d5db;
            margin-bottom: 8px;
            font-size: 14px;
        }
        input[type="email"] {
            width: 100%;
            padding: 14px 16px;
            border: 1px solid #374151;
            border-radius: 10px;
            background: #111827;
            color: #fff;
            font-size: 16px;
            outline: none;
            transition: border-color 0.2s;
        }
        input[type="email"]:focus {
            border-color: #2dd4bf;
        }
        input[type="email"]::placeholder {
            color: #6b7280;
        }
        .checkbox-group {
            display: flex;
            align-items: flex-start;
            gap: 12px;
            margin-bottom: 24px;
        }
        .checkbox-group input {
            margin-top: 3px;
            width: 18px;
            height: 18px;
            accent-color: #2dd4bf;
        }
        .checkbox-group label {
            color: #9ca3af;
            font-size: 13px;
            margin: 0;
        }
        button {
            width: 100%;
            padding: 16px;
            background: #ef4444;
            color: #fff;
            border: none;
            border-radius: 10px;
            font-size: 16px;
            font-weight: 600;
            cursor: pointer;
            transition: background 0.2s;
        }
        button:hover {
            background: #dc2626;
        }
        button:disabled {
            background: #374151;
            cursor: not-allowed;
        }
        .success {
            background: rgba(34, 197, 94, 0.1);
            border: 1px solid rgba(34, 197, 94, 0.3);
            border-radius: 12px;
            padding: 20px;
            text-align: center;
            display: none;
        }
        .success h3 {
            color: #22c55e;
            margin-bottom: 8px;
        }
        .success p {
            color: #86efac;
            font-size: 14px;
        }
        .contact {
            text-align: center;
            margin-top: 24px;
            padding-top: 24px;
            border-top: 1px solid #374151;
        }
        .contact p {
            color: #6b7280;
            font-size: 13px;
        }
        .contact a {
            color: #2dd4bf;
            text-decoration: none;
        }
    </style>
</head>
<body>
    <div class="container">
        <div class="logo">
            <svg viewBox="0 0 50 50" fill="none">
                <path d="M10 5 L35 5 L40 12 L40 40 L10 40 Z" fill="#111827"/>
                <path d="M35 5 L40 12 L35 12 Z" fill="#0d9488"/>
                <rect x="15" y="15" width="18" height="3" rx="1.5" fill="#111827"/>
                <rect x="15" y="22" width="12" height="3" rx="1.5" fill="#111827"/>
            </svg>
        </div>
        
        <h1>Διαγραφή Λογαριασμού</h1>
        <p class="subtitle">apodixxi - Διαχείριση Αποδείξεων</p>
        
        <div id="form-container">
            <div class="warning">
                <h3>⚠️ Προσοχή: Αυτή η ενέργεια είναι μη αναστρέψιμη</h3>
                <ul>
                    <li>Θα διαγραφούν όλες οι αποδείξεις σας</li>
                    <li>Θα διαγραφούν τα στατιστικά σας</li>
                    <li>Θα διαγραφεί το ιστορικό αγορών</li>
                    <li>Δεν θα μπορείτε να ανακτήσετε τα δεδομένα</li>
                </ul>
            </div>
            
            <form id="deleteForm" onsubmit="submitForm(event)">
                <div class="form-group">
                    <label for="email">Email Λογαριασμού</label>
                    <input type="email" id="email" name="email" placeholder="your@email.com" required>
                </div>
                
                <div class="checkbox-group">
                    <input type="checkbox" id="confirm" required>
                    <label for="confirm">Κατανοώ ότι όλα τα δεδομένα μου θα διαγραφούν οριστικά και αυτή η ενέργεια δεν μπορεί να αναιρεθεί.</label>
                </div>
                
                <button type="submit" id="submitBtn">Αίτημα Διαγραφής Λογαριασμού</button>
            </form>
        </div>
        
        <div class="success" id="success">
            <h3>✓ Το αίτημα καταχωρήθηκε</h3>
            <p>Θα επεξεργαστούμε το αίτημά σας εντός 48 ωρών. Θα λάβετε email επιβεβαίωσης όταν ολοκληρωθεί η διαγραφή.</p>
        </div>
        
        <div class="contact">
            <p>Χρειάζεστε βοήθεια; Επικοινωνήστε μαζί μας:<br>
            <a href="mailto:support@apodixxi.app">support@apodixxi.app</a></p>
        </div>
    </div>
    
    <script>
        async function submitForm(e) {
            e.preventDefault();
            const btn = document.getElementById('submitBtn');
            const email = document.getElementById('email').value;
            
            btn.disabled = true;
            btn.textContent = 'Υποβολή...';
            
            try {
                const formData = new FormData();
                formData.append('email', email);
                
                const response = await fetch('/api/account/request-deletion', {
                    method: 'POST',
                    body: formData
                });
                
                if (response.ok) {
                    document.getElementById('form-container').style.display = 'none';
                    document.getElementById('success').style.display = 'block';
                } else {
                    throw new Error('Σφάλμα κατά την υποβολή');
                }
            } catch (error) {
                alert('Παρουσιάστηκε σφάλμα. Παρακαλώ δοκιμάστε ξανά.');
                btn.disabled = false;
                btn.textContent = 'Αίτημα Διαγραφής Λογαριασμού';
            }
        }
    </script>
</body>
</html>'''
    return HTMLResponse(content=html_content)


@api_router.post("/admin/fix-unit-prices")
async def fix_unit_prices_migration():
    """
    One-time migration: recalculate unit_price for all existing receipts
    where the stored value is wrong due to old parser bugs.

    Rules applied (same as current parsers):
    - LIDL: packaged qty>1 where unit_price ≈ total_value → unit_price = total/qty
    - ΣΚΛΑΒΕΝΙΤΗΣ / ΜΑΣΟΥΤΗΣ / JUMBO (entersoft): unit_price is net → multiply by (1+vat%)
    - AB group VATs (094025817,998771189,094357707,094247924): unit_price = total_value/qty
    """
    NET_UNIT_STORES = {"ΣΚΛΑΒΕΝΙΤΗΣ", "ΜΑΣΟΥΤΗΣ", "JUMBO"}
    AB_GROUP_VATS   = {"094025817", "998771189", "094357707", "094247924"}

    updated = 0
    skipped = 0

    cursor = db.receipts.find({}, {"_id": 1, "id": 1, "store_name": 1, "store_vat": 1, "items": 1, "total": 1})
    async for receipt in cursor:
        store_name = receipt.get("store_name", "")
        store_vat  = receipt.get("store_vat", "")
        items      = receipt.get("items", [])
        if not items:
            skipped += 1
            continue

        changed = False
        new_items = []
        for item in items:
            item = dict(item)
            qty    = float(item.get("quantity", 1.0) or 1.0)
            total  = float(item.get("total_value", 0.0) or 0.0)
            up     = float(item.get("unit_price", 0.0) or 0.0)
            vat    = float(item.get("vat_percent", 0.0) or 0.0)

            # LIDL: packaged qty>1 where unit_price was set to total_value
            if store_name == "LIDL" and qty > 1.0 and total > 0 and abs(up - total) < 0.015:
                item["unit_price"] = round(total / qty, 5)
                changed = True

            # Sklavenitis / Masoutis / Jumbo: unit_price was net (without VAT)
            # Detect: unit_price * qty ≈ net portion of total (i.e. up * qty < total * 0.98)
            elif store_name in NET_UNIT_STORES and vat > 0 and up > 0:
                gross_up = round(up * (1.0 + vat / 100.0), 5)
                # Only fix if not already grossed-up (gross_up would overshoot total)
                expected_total_with_current = round(up * qty, 2)
                expected_total_with_gross   = round(gross_up * qty, 2)
                if abs(expected_total_with_gross - total) < abs(expected_total_with_current - total):
                    item["unit_price"] = gross_up
                    changed = True

            # AB group: unit_price = total_value / qty
            # Also fixes weight-based products with embedded weight in description (e.g. "ΜΠΑΝΑΝΕΣ 0,500 KG")
            elif store_vat in AB_GROUP_VATS and qty > 0 and total > 0:
                _unit_m = str(item.get("unit", "")).upper().strip()
                if _unit_m in ('ΚΙΛΑ', 'ΚΙΛΆ', 'KG', 'ΚΙΛΟ') and abs(qty - 1.0) < 0.001 and abs(up - total) < 0.015:
                    _wm2 = re.search(r'(\d+[,.]\d{1,3})\s*(?:KG|ΚΙΛΑ|ΚΙΛΆ|Κιλ)', str(item.get("description", "")), re.IGNORECASE)
                    if _wm2:
                        _wt2 = float(_wm2.group(1).replace(',', '.'))
                        if 0.001 < _wt2 < 100 and abs(_wt2 - 1.0) > 0.005:
                            item["description"] = re.sub(r'\s*\d+[,.]\d{1,3}\s*(?:KG|ΚΙΛΑ|ΚΙΛΆ|Κιλ[αάό]?)', '', str(item.get("description", "")), flags=re.IGNORECASE).strip()
                            item["quantity"] = _wt2
                            item["unit_price"] = round(total / _wt2, 5)
                            changed = True
                        else:
                            correct_up = round(total / qty, 5)
                            if abs(up - correct_up) > 0.005:
                                item["unit_price"] = correct_up
                                changed = True
                    else:
                        correct_up = round(total / qty, 5)
                        if abs(up - correct_up) > 0.005:
                            item["unit_price"] = correct_up
                            changed = True
                else:
                    correct_up = round(total / qty, 5)
                    if abs(up - correct_up) > 0.005:
                        item["unit_price"] = correct_up
                        changed = True
            # General fallback: for any other store fix unit_price = total_value / qty
            elif qty > 0 and total > 0:
                correct_up = round(total / qty, 5)
                if abs(up - correct_up) > 0.01:
                    item["unit_price"] = correct_up
                    changed = True
            new_items.append(item)

        if changed:
            new_total = round(sum(float(i.get("total_value", 0) or 0) for i in new_items), 2)
            await db.receipts.update_one(
                {"_id": receipt["_id"]},
                {"$set": {"items": new_items, "total": new_total}}
            )
            updated += 1
        else:
            skipped += 1

    return {
        "status": "done",
        "receipts_updated": updated,
        "receipts_skipped": skipped
    }


# Mount API router with /api prefix (for Kubernetes/development)

# ============ FAVORITE PRODUCTS ============

class FavoriteInput(BaseModel):
    device_id: str
    name: str


@api_router.get("/favorites")
async def get_favorites(device_id: str = Query(...)):
    """Return the user's favorite product names, enriched with the cheapest current price per favorite."""
    favs = await db.favorites.find(
        {"device_id": device_id}, {"_id": 0}
    ).sort("created_at", -1).to_list(500)

    result = []
    for f in favs:
        name = f.get("name", "")
        best_price = None
        best_store = ""
        last_date = ""
        store_count = 0
        if name:
            matches = await db.products.find(
                {"description": {"$regex": f"^{re.escape(name)}$", "$options": "i"}},
                {"_id": 0}
            ).to_list(100)
            store_count = len(matches)
            for p in matches:
                price = p.get("last_price", 0) or 0
                if price > 0 and (best_price is None or price < best_price):
                    best_price = price
                    best_store = p.get("store_name", "")
                    last_date = p.get("last_date", "")
        result.append({
            "name": name,
            "best_price": best_price,
            "best_store": best_store,
            "last_date": last_date,
            "store_count": store_count,
            "created_at": f.get("created_at", ""),
        })
    return {"favorites": result}


@api_router.post("/favorites")
async def add_favorite(input: FavoriteInput):
    name = (input.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Product name is required")
    await db.favorites.update_one(
        {"device_id": input.device_id, "name_lower": name.lower()},
        {
            "$set": {
                "device_id": input.device_id,
                "name": name,
                "name_lower": name.lower(),
            },
            "$setOnInsert": {
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
        },
        upsert=True,
    )
    return {"status": "added", "name": name}


@api_router.delete("/favorites/{name}")
async def remove_favorite(name: str, device_id: str = Query(...)):
    await db.favorites.delete_one(
        {"device_id": device_id, "name_lower": (name or "").strip().lower()}
    )
    return {"status": "removed", "name": name}


app.include_router(api_router)

# Also mount routes WITHOUT /api prefix for production (Coolify direct access)
# Create a copy of the router without the /api prefix
from fastapi import APIRouter as FastAPIRouter
no_prefix_router = FastAPIRouter()

# Re-register all api_router routes without the /api prefix
for route in api_router.routes:
    no_prefix_router.routes.append(route)

app.include_router(no_prefix_router)

# Root endpoint for health checks
@app.get("/")
async def root():
    return {"message": "apodixxi API", "version": "1.0.0", "status": "healthy"}

async def update_legacy_avin_receipts():
    """Correct legacy AVIN identity on receipts and their indexed price rows."""
    result = await db.receipts.update_many(
        {
            "store_vat": "094057041",
            "store_name": "Άγνωστο Κατάστημα",
        },
        {"$set": {"store_name": "AVIN"}},
    )
    modified_count = result.modified_count
    products_result = await db.products.update_many(
        {
            "store_vat": "094057041",
            "store_name": "Άγνωστο Κατάστημα",
        },
        {"$set": {"store_name": "AVIN"}},
    )
    logger.info(
        "Corrected legacy AVIN identity on %s receipts and %s indexed products",
        modified_count,
        products_result.modified_count,
    )
    return modified_count

@app.on_event("startup")
async def load_approved_stores_on_startup():
    """Warm the approved-stores VAT mapping so admin-approved stores are recognized."""
    await update_legacy_avin_receipts()
    await refresh_approved_stores()

@app.on_event("shutdown")
async def shutdown_db_client():
    client.close()

# trigger-deploy
