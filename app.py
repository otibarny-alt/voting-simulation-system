# V23.93: protected full clean-test reset across voting and candidate services.
import os, sqlite3, csv, json, re, hmac, secrets, hashlib, smtplib, threading, time, shutil, tempfile, copy, gc, uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from datetime import datetime, date, timedelta, time as dt_time
from decimal import Decimal, InvalidOperation
from functools import wraps
from email.message import EmailMessage
from html import unescape
from io import BytesIO, StringIO
from urllib.parse import quote, urljoin, urlparse
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo
from itsdangerous import URLSafeSerializer, URLSafeTimedSerializer, BadSignature
from flask import Flask, render_template, request, redirect, url_for, session, Response, jsonify, send_file, g, stream_with_context, make_response, flash, abort
from markupsafe import escape
try:
 from whitenoise import WhiteNoise
except ImportError:  # Local source inspection can run before dependencies install.
 WhiteNoise=None
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4, A5, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, PageBreak, Image as RLImage, KeepTogether
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from PIL import Image as PILImage
from pypdf import PdfReader, PdfWriter
import master_register as master_register
import import_master_register as master_register_import

def _master_existing_national_ids(national_ids,include_inactive=False,batch_size=2000):
 """Compatibility bridge for old and new master_register modules.

 Render rolling workers can momentarily import an older helper module while
 app.py is already on the new release. Prefer the optimized module methods,
 but query the same master_voters table directly when either method is absent.
 """
 ids=sorted({cleaned for value in national_ids
             if (cleaned:=re.sub(r"\D","",str(value or "")))})
 if not ids:return set()
 method_name="existing_national_ids" if include_inactive else "existing_active_national_ids"
 reader=getattr(master_register,method_name,None)
 if callable(reader):return set(reader(ids))
 database_url=(getattr(master_register,"MASTER_REGISTER_DATABASE_URL","")
               or os.getenv("MASTER_REGISTER_DATABASE_URL","")
               or os.getenv("DATABASE_URL","")).strip()
 if not database_url:raise RuntimeError("MASTER_REGISTER_DATABASE_URL is not configured.")
 found=set()
 with psycopg.connect(database_url,row_factory=dict_row,connect_timeout=3,
                      options="-c statement_timeout=30000 -c lock_timeout=3000") as conn:
  with conn.cursor() as cur:
   for start in range(0,len(ids),max(1,int(batch_size))):
    batch=ids[start:start+max(1,int(batch_size))]
    where="national_id=ANY(%s)" if include_inactive else "active AND national_id=ANY(%s)"
    cur.execute("SELECT national_id FROM master_voters WHERE "+where,(batch,))
    found.update(str(row.get("national_id") or "").strip() for row in cur.fetchall())
 return found

app=Flask(__name__)
app.secret_key=os.getenv("FLASK_SECRET_KEY","training-only-change-me")
app.config["MAX_CONTENT_LENGTH"]=int(os.getenv("DATA_UPLOAD_MAX_MB","30") or 30)*1024*1024
app.config["SEND_FILE_MAX_AGE_DEFAULT"]=3600

# Large imports run outside the initiating HTTP request so Render's proxy does
# not terminate them. Durable progress remains in the PostgreSQL batch table.
_MASTER_REGISTER_IMPORT_LOCK=threading.Lock()
_MASTER_REGISTER_IMPORT_STATE={"running":False,"message":"","error":"","started_at":""}
_PHONE_BACKFILL_LOCK=threading.Lock()
_PHONE_BACKFILL_STATE={"running":False,"message":"","error":"","started_at":"","progress":0,"phase":"idle"}
if WhiteNoise is not None:
 app.wsgi_app=WhiteNoise(
  app.wsgi_app,root=os.path.join(os.path.dirname(os.path.abspath(__file__)),"static"),
  prefix="static/",max_age=3600
 )
DB=os.getenv("DEMO_DB_PATH","training_votes.db")
KENYA_TZ=ZoneInfo("Africa/Nairobi")
OFFICIAL_CLOSE_TIME="08:00"
SMTP_HOST=os.getenv("SMTP_HOST","").strip()
SMTP_PORT=int(os.getenv("SMTP_PORT","587") or 587)
SMTP_USERNAME=os.getenv("SMTP_USERNAME","").strip()
SMTP_PASSWORD=os.getenv("SMTP_PASSWORD","").strip()
SMTP_FROM_EMAIL=os.getenv("SMTP_FROM_EMAIL",SMTP_USERNAME).strip()
SMTP_FROM_NAME=os.getenv("SMTP_FROM_NAME","ODM Training Tally Reports").strip()
SMTP_USE_TLS=os.getenv("SMTP_USE_TLS","true").strip().lower() not in ("0","false","no")
SMTP_USE_SSL=os.getenv("SMTP_USE_SSL","false").strip().lower() in ("1","true","yes")
TALLY_REPORT_FORMAT_VERSION="V23.223-ballot-issuance-v3"

ELECTIONS=[
 ("governor","Governor",6),("senator","Senator",6),
 ("woman_rep","Woman Rep",6),("mna","MNA",6),("mca","MCA",6)
]

# The existing five-contest deployment can enable the presidential contest
# when its approved roster is ready.
if os.getenv("ENABLE_PRESIDENTIAL_BALLOT", "").strip().lower() in {"1", "true", "yes"}:
 ELECTIONS.insert(0,("president","President",6))

def con():
 # Deployed training terminals can briefly overlap during reset/reopen. Give
 # SQLite time to finish the other request instead of returning a bare HTTP 500.
 c=sqlite3.connect(DB,timeout=30); c.row_factory=sqlite3.Row
 c.execute("PRAGMA busy_timeout=30000")
 c.execute('CREATE TABLE IF NOT EXISTS demo_votes(id INTEGER PRIMARY KEY AUTOINCREMENT,voter_session TEXT,election TEXT,candidate INTEGER,candidate_id TEXT,candidate_name TEXT,county TEXT,constituency TEXT,ward TEXT,poll_station TEXT,stream TEXT)')
 vote_cols={r[1] for r in c.execute("PRAGMA table_info(demo_votes)").fetchall()}
 if "candidate_id" not in vote_cols: c.execute("ALTER TABLE demo_votes ADD COLUMN candidate_id TEXT")
 if "candidate_name" not in vote_cols: c.execute("ALTER TABLE demo_votes ADD COLUMN candidate_name TEXT")
 if "dashboard_event_id" not in vote_cols: c.execute("ALTER TABLE demo_votes ADD COLUMN dashboard_event_id TEXT")
 if "dashboard_mirrored" not in vote_cols: c.execute("ALTER TABLE demo_votes ADD COLUMN dashboard_mirrored INTEGER DEFAULT 0")
 if "session_date" not in vote_cols: c.execute("ALTER TABLE demo_votes ADD COLUMN session_date TEXT")
 c.execute('CREATE INDEX IF NOT EXISTS idx_demo_votes_voter ON demo_votes(voter_session)')
 c.execute('CREATE INDEX IF NOT EXISTS idx_demo_votes_dashboard_mirrored ON demo_votes(dashboard_mirrored)')
 c.execute('''CREATE TABLE IF NOT EXISTS stream_sessions(
 id INTEGER PRIMARY KEY AUTOINCREMENT,session_date TEXT NOT NULL,county TEXT,constituency TEXT,ward TEXT,
 poll_station TEXT,stream TEXT,opened_at TEXT,closed_at TEXT,opening_zero_votes INTEGER DEFAULT 0,
 opening_lat REAL, opening_lon REAL, opening_accuracy REAL,
 UNIQUE(session_date,poll_station,stream))''')
 cols={r[1] for r in c.execute("PRAGMA table_info(stream_sessions)").fetchall()}
 # CREATE TABLE IF NOT EXISTS does not upgrade an existing Render disk. V22.63+
 # writes opening_zero_votes during /stream/open, so old databases without that
 # column failed immediately after a terminal reset.
 stream_session_migrations={
  "closed_at":"TEXT",
  "poll_station_code":"TEXT",
 "opening_zero_votes":"INTEGER DEFAULT 0",
  "opening_precast_voters":"INTEGER",
  "opening_lat":"REAL",
  "opening_lon":"REAL",
  "opening_accuracy":"REAL"
 }
 for column,declaration in stream_session_migrations.items():
  if column not in cols:
   c.execute(f"ALTER TABLE stream_sessions ADD COLUMN {column} {declaration}")
 # Persist schema upgrades even when the caller only performs a SELECT and
 # closes the connection (as stream_session() does before /stream/open).
 c.commit()
 return c

def cfg():
 return [{"key":k,"title":t,"count":n,"candidates":[]} for k,t,n in ELECTIONS]


COUNTY_MAIN = os.getenv("COUNTY_MAIN_FILENAME", "county_main.csv")
AGENTS_LOGIN = os.getenv("AGENTS_LOGIN_FILENAME", "agents_login.csv")
DATA_UPLOAD_DIR = os.getenv("DATA_UPLOAD_DIR", "").strip()
VOTING_OPEN_TIME = os.getenv("VOTING_OPEN_TIME", "").strip()
VOTING_CLOSE_TIME = os.getenv("VOTING_CLOSE_TIME", "").strip()
ODM_REPORT_EMBLEM = "odm_report_emblem_v1.png"
REPORT_HEADER_IMAGE_URL = f"/static/{ODM_REPORT_EMBLEM}"
_LEGACY_REPORT_HEADER_URL = os.getenv("REPORT_HEADER_IMAGE_URL", "").strip()
KOBO_BASE_URL = os.getenv("KOBO_BASE_URL", "https://kf.kobotoolbox.org").rstrip("/")
MEMBERSHIP_ASSET_UID = os.getenv("MEMBERSHIP_ASSET_UID", "").strip()
KOBO_API_TOKEN = os.getenv("KOBO_API_TOKEN", "").strip()
MEMBERSHIP_CSV_FILENAME = os.getenv("MEMBERSHIP_CSV_FILENAME", "membership_registration.csv").strip()
MEMBERSHIP_CSV_CACHE_SECONDS = int(os.getenv("MEMBERSHIP_CSV_CACHE_SECONDS", "300") or 300)
_MEMBERSHIP_CSV_CACHE = {"loaded_at": 0.0, "rows": {}, "serial_rows": {}, "media": {}}
_MEMBERSHIP_CSV_LOAD_LOCK = threading.Lock()
_KOBO_TALLY_CACHE = {"loaded_at": 0.0, "rows": {}}
_KOBO_TALLY_LOAD_LOCK = threading.Lock()

MEMBERSHIP_SERIAL_FIELD=os.getenv("MEMBERSHIP_SERIAL_FIELD","basics/serial_no").strip()
AGENTS_ASSET_UID = os.getenv("AGENTS_ASSET_UID", "a4VAzs8X6u5bq6eYWVP4o6").strip()
AGENTS_FORM_CACHE_SECONDS = int(os.getenv("AGENTS_FORM_CACHE_SECONDS", "600") or 600)
KOBO_OPENROSA_SUBMISSION_URL = os.getenv("KOBO_OPENROSA_SUBMISSION_URL", "").strip()
_AGENTS_FORM_CACHE = {"loaded_at":0.0,"field_map":{},"deployment":{}}
CANDIDATE_PORTAL_BASE_URL = os.getenv("CANDIDATE_PORTAL_BASE_URL", "").rstrip("/")
MAIN_NAVIGATION_DASHBOARD_URL = os.getenv(
 "MAIN_NAVIGATION_DASHBOARD_URL",
 "https://candidate-registration-system.onrender.com/navigation"
).strip()
SYSTEM_RESET_TOKEN = os.getenv("SYSTEM_RESET_TOKEN", "").strip()
CANDIDATE_ELIGIBILITY_TOKEN = os.getenv("CANDIDATE_ELIGIBILITY_TOKEN", SYSTEM_RESET_TOKEN).strip()
CANDIDATE_CATALOG_CACHE_SECONDS = max(1,int(os.getenv("CANDIDATE_CATALOG_CACHE_SECONDS","60") or 60))
DASHBOARD_API_KEY = os.getenv("DASHBOARD_API_KEY", "").strip()
# Prefer a dedicated Voting database, then the working master-register
# database. The older general DATABASE_URL remains a compatibility fallback.
DATABASE_URL = (os.getenv("VOTING_DATABASE_URL", "").strip()
                or os.getenv("MASTER_REGISTER_DATABASE_URL", "").strip()
                or os.getenv("DATABASE_URL", "").strip())
SERIAL_LOOKUP_DATABASE_URL=(os.getenv("SERIAL_LOOKUP_DATABASE_URL","").strip()
                            or os.getenv("MASTER_REGISTER_DATABASE_URL","").strip()
                            or DATABASE_URL)
# This is the takeover grace period, not the lifetime of the browser session.
# The owning browser can renew its token after a network/Render interruption;
# another device may claim the terminal only after this grace period.
SERIAL_LOOKUP_LEASE_SECONDS=max(300,int(os.getenv("SERIAL_LOOKUP_LEASE_SECONDS","900") or 900))
SERIAL_LOOKUP_TAKEOVER_GRACE_SECONDS=max(
 60,int(os.getenv("SERIAL_LOOKUP_TAKEOVER_GRACE_SECONDS","90") or 90))
SERIAL_LOOKUP_DEVICE_COOKIE="serial_lookup_device"
_SERIAL_LOOKUP_DB_READY=False
_SERIAL_LOOKUP_DB_INIT_LOCK=threading.Lock()
MASTER_REGISTER_STRICT = os.getenv("MASTER_REGISTER_STRICT", "false").strip().lower() in {"1","true","yes","on"}
ELECTION_ID = os.getenv("ELECTION_ID", "ODM_INTERNAL_NOMINATIONS").strip()
ENTRANCE_APPROVAL_MINUTES = int(os.getenv("ENTRANCE_APPROVAL_MINUTES", "30") or 30)
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
VOTER_VERIFICATION_BASE_URL = os.getenv("VOTER_VERIFICATION_BASE_URL", "https://odm-member-photo-verifier.onrender.com").strip().rstrip("/")
AGENT_SSO_SECRET = os.getenv("AGENT_SSO_SECRET", "").strip()
AGENT_SSO_MAX_AGE_SECONDS = int(os.getenv("AGENT_SSO_MAX_AGE_SECONDS", "300") or 300)
AGENT_SESSION_HOURS = int(os.getenv("AGENT_SESSION_HOURS", "12") or 12)
VOTING_RECOVERY_SECONDS = max(AGENT_SESSION_HOURS * 3600, 30 * 86400)
VOTING_TERMINAL_ACCESS_COOKIE="odm_voting_terminal_access"

# V23.157: one shared party-branding choice for every page and connected service.
# The database record intentionally contains display-only settings. Election data,
# credentials and member identifiers are never rewritten when the party changes.
PARTY_BRANDS={
 "ODM":{
  "code":"ODM","name":"Orange Democratic Movement","abbreviation":"ODM",
  "slogan":"Tuko Tayari","membership_prefix":"ODM",
  "primary":"#ef7d00","secondary":"#111111","accent":"#fff2df",
  "header_file":"brand_odm_header.png"
 },
 "UDA":{
  "code":"UDA","name":"United Democratic Alliance","abbreviation":"UDA",
  "slogan":"Usawa Ni Sawa","membership_prefix":"UDA",
  "primary":"#078b37","secondary":"#ffd20a","accent":"#f2ffe9",
  "header_file":"brand_uda_header.png","asset_version":"fd4ae5a0-v246"
 }
}


def voting_terminal_access_serializer():
 return URLSafeTimedSerializer(app.secret_key,salt="voting-terminal-access-backup-v1")

def set_voting_terminal_access_cookie(response,data):
 response.set_cookie(
  VOTING_TERMINAL_ACCESS_COOKIE,voting_terminal_access_serializer().dumps(dict(data or {})),
  max_age=VOTING_RECOVERY_SECONDS,httponly=True,secure=request.is_secure,samesite="Lax",path="/"
 )
 return response

def clear_voting_terminal_access_cookie(response):
 response.delete_cookie(VOTING_TERMINAL_ACCESS_COOKIE,path="/",samesite="Lax",secure=request.is_secure)
 return response


def current_agent_access():
 data=session.get("voting_agent")
 if not isinstance(data,dict) or not data.get("agent_id") or not data.get("poll_station") or not data.get("stream"):
  raw=request.cookies.get(VOTING_TERMINAL_ACCESS_COOKIE,"")
  if raw:
   try:
    restored=voting_terminal_access_serializer().loads(raw,max_age=VOTING_RECOVERY_SECONDS)
    if isinstance(restored,dict) and restored.get("agent_id") and restored.get("poll_station") and restored.get("stream"):
     data=restored
     session["voting_agent"]=dict(restored)
     session.permanent=True
   except BadSignature:
    data=None
 if not isinstance(data,dict) or not data.get("agent_id") or not data.get("poll_station") or not data.get("stream"):
  return None
 if data.get("election_id")!=ELECTION_ID:
  session.pop("voting_agent",None)
  return None
 if time.time()-float(data.get("authenticated_at") or 0) > VOTING_RECOVERY_SECONDS:
  session.pop("voting_agent",None)
  return None
 return data


VOTER_SESSION_KEYS=(
 "pending_voter_id","membership_serial_no","membership_submission_id",
 "membership_verified","membership_station_match","membership_station",
 "entrance_approval_checked","entrance_approval","entrance_approval_consumed",
 "geo","voter_id","choices","completed","cast_error"
)


def clear_voter_state():
 """Clear one voter's private state without deleting terminal authentication."""
 for key in VOTER_SESSION_KEYS:
  session.pop(key,None)


def reset_session_preserving_terminal():
 """Reset stream/voter state while retaining the authenticated terminal handoff."""
 retained={key:session.get(key) for key in ("voting_agent","terminal_lease_checked_at","_system_usage_sessions") if key in session}
 session.clear()
 session.update(retained)
 session.permanent=True


def pulse_terminal_lease(action="active"):
 """Refresh or release the verifier-side voting-terminal reservation."""
 data=session.get("voting_agent")
 if not isinstance(data,dict):
  return False
 terminal_id=str(data.get("agent_id") or "").strip()
 terminal_token=str(data.get("terminal_session_token") or "").strip()
 if not terminal_id or not terminal_token or not AGENT_SSO_SECRET:
  return False
 try:
  response=requests.post(
   f"{VOTER_VERIFICATION_BASE_URL}/api/terminal-session/pulse",
   json={"terminal_id":terminal_id,"session_token":terminal_token,"action":action},
   headers={"X-Terminal-Bridge-Secret":AGENT_SSO_SECRET},timeout=(3,5),allow_redirects=False
  )
  try:
   result=response.json()
  except (ValueError,TypeError):
   result={}
  if not isinstance(result,dict):
   result={}
  if response.status_code==200 and result.get("ok") is True:
   session.pop("terminal_pause_reason",None)
   session.pop("terminal_pause_message",None)
   return True
  error_message=str(result.get("error") or "").strip()
  if action=="release":
   return None
  if response.status_code==409 and (result.get("reason")=="lease_released" or error_message=="Voting terminal lease not found."):
   session.pop("terminal_pause_reason",None)
   session.pop("terminal_pause_message",None)
   return False
  if "Verification Terminal for this station is not logged in" in error_message:
   session["terminal_pause_reason"]="entrance_terminal_offline"
   session["terminal_pause_message"]=(
    "The Entrance Verification Terminal for this station is logged out. "
    "Please log it back in to allow voting to continue."
   )
   return False
  return None
 except requests.RequestException:
  app.logger.warning("Voting terminal lease pulse failed",exc_info=True)
  return None


STATION_VOTING_METHODS = {"electronic", "paper"}


def electronic_ballot_required(fn):
 @wraps(fn)
 def wrapped(*args,**kwargs):
  method=(current_agent_access() or {}).get("voting_method")
  if method=="paper":
   return Response("PAPER VOTING ONLY. Issue paper ballots after entrance verification.",status=409)
  if method!="electronic":
   return Response("Station voting method is missing. Reset and pair the terminals again.",status=409)
  lock=terminal_lock() or {}
  if electronic_cutoff_reached(lock.get("session_date")):
   return Response(ELECTRONIC_CLOSE_NOTICE,status=409)
  return fn(*args,**kwargs)
 return wrapped


class MixedVotingMethods(Exception):
 pass


@app.errorhandler(MixedVotingMethods)
def mixed_voting_methods(exc):
 return Response(str(exc),status=409,mimetype="text/plain")


def agent_access_required(fn):
 @wraps(fn)
 def wrapped(*args,**kwargs):
  if not current_agent_access():
   if request.method=="GET":
    return redirect(f"{VOTER_VERIFICATION_BASE_URL}/login?mode=voting")
   return render_template("terminal_access_lost.html",
                          voter_verification_base_url=VOTER_VERIFICATION_BASE_URL),403
  fresh_verifier_required=fn.__name__ in {"open_stream","start","confirm_member","cast"}
  if (fresh_verifier_required or session.get("terminal_pause_reason")=="entrance_terminal_offline" or
      time.time()-float(session.get("terminal_lease_checked_at") or 0)>=60):
   lease_ok=pulse_terminal_lease("active")
   if lease_ok is False:
    if session.get("terminal_pause_reason")=="entrance_terminal_offline":
     return render_template("terminal_paused.html",
                            message=session.get("terminal_pause_message")),409
    session.pop("voting_agent",None)
    session.pop("terminal_lease_checked_at",None)
    if request.method=="GET":
     return clear_voting_terminal_access_cookie(redirect(f"{VOTER_VERIFICATION_BASE_URL}/login?mode=voting"))
    response=make_response(render_template("terminal_access_lost.html",replaced=True,
                                           voter_verification_base_url=VOTER_VERIFICATION_BASE_URL),403)
    return clear_voting_terminal_access_cookie(response)
   if lease_ok is None:
    return render_template("terminal_paused.html", reconnecting=True),503,{"Cache-Control":"no-store"}
   session["terminal_lease_checked_at"]=time.time()
  return fn(*args,**kwargs)
 return wrapped


def stream_control_access_required(fn):
 @wraps(fn)
 def wrapped(*args,**kwargs):
  if not current_agent_access() and not repository_admin_logged_in():
   return redirect(f"{VOTER_VERIFICATION_BASE_URL}/login?mode=voting")
  return fn(*args,**kwargs)
 return wrapped


@app.context_processor
def inject_voting_agent_access():
 return {"agent_access":current_agent_access(),"party_brand":page_party_brand()}


def managed_data_file(configured_name):
 """Resolve a CSV from persistent upload storage, seeding it from the build."""
 configured_name=str(configured_name or "").strip()
 packaged=configured_name if os.path.isabs(configured_name) else os.path.join(app.root_path,configured_name)
 if not DATA_UPLOAD_DIR:
  return packaged
 os.makedirs(DATA_UPLOAD_DIR,exist_ok=True)
 target=os.path.join(DATA_UPLOAD_DIR,os.path.basename(configured_name))
 if not os.path.exists(target) and os.path.isfile(packaged):
  shutil.copy2(packaged,target)
 return target

def repository_admin_logged_in():
 return bool(session.get("repository_admin"))


def active_party_brand(force=False):
 """This deployment serves ODM. Shared branding settings cannot change its party."""
 return dict(PARTY_BRANDS["ODM"])


def page_party_brand():
 return active_party_brand()


def odm_report_emblem_path():
 return os.path.join(app.static_folder,ODM_REPORT_EMBLEM)


def use_odm_report_logo(html):
 """Normalize known legacy report header images without changing portraits."""
 def replace_src(match):
  src=match.group(2)
  path=src.split("?",1)[0].split("#",1)[0].lower()
  filename=path.rsplit("/",1)[-1]
  if (src==_LEGACY_REPORT_HEADER_URL or "/party-brand/asset/" in path
      or filename in {"uda-terminal-logo.webp","voting_terminal_uda_logo.webp",
                      "brand_uda_header.png","uda_logo.png","uda-logo.png",
                      "odm_screen_header.png","odm_report_header.png","odm_pdf_header.jpg",
                      "brand_odm_header.png","voter_totals_pdf_header.png"}):
   return match.group(1)+REPORT_HEADER_IMAGE_URL+match.group(3)
  return match.group(0)
 return re.sub(r"""(<img\b[^>]*?\s+src\s*=\s*["'])([^"']+)(["'])""",
               replace_src,html,flags=re.IGNORECASE)


def active_brand_asset_path(party_code=None):
 code=str(party_code or "").strip().upper()
 brand=dict(PARTY_BRANDS.get(code)) if code in PARTY_BRANDS else active_party_brand()
 return os.path.join(app.root_path,"static",brand["header_file"])


def active_brand_header_url(brand=None):
 brand=brand or page_party_brand()
 version=brand.get("asset_version") or brand["code"]
 return url_for("party_brand_asset",kind="header",v=version)


@app.get("/api/party-branding")
def party_branding_api():
 """Public, read-only configuration consumed by the other nomination services."""
 brand=page_party_brand() if request.args.get("page")=="1" else active_party_brand()
 response=jsonify({"ok":True,"brand":brand,
                   "header_url":urljoin(request.url_root,active_brand_header_url(brand).lstrip("/"))})
 response.headers["Cache-Control"]="no-store, no-cache, must-revalidate, max-age=0"
 response.headers["Pragma"]="no-cache";response.headers["Expires"]="0"
 return response


@app.get("/membership-voter-lookup-banner-v23-210.png")
def membership_voter_lookup_banner_v23_210():
 """Serve the ODM banner or the universal UDA banner for the active party."""
 brand=page_party_brand()
 filename=brand["header_file"] if brand["code"]=="UDA" else "orange_voting_banner_v23_210.png"
 path=os.path.join(app.root_path,"static",filename)
 if not os.path.isfile(path):return Response("Page banner is unavailable.",status=404,mimetype="text/plain")
 response=send_file(path,mimetype="image/png",max_age=0,conditional=False)
 response.headers["Cache-Control"]="no-store, no-cache, must-revalidate, max-age=0"
 response.headers["Pragma"]="no-cache";response.headers["Expires"]="0"
 return response


@app.get("/voter-lookup-banner-v23-212.png")
def voter_lookup_banner_v23_212():
 """Serve the ODM banner or the universal UDA banner for the active party."""
 brand=page_party_brand()
 filename=brand["header_file"] if brand["code"]=="UDA" else "voter_lookup_verification_banner_v23_212.png"
 path=os.path.join(app.root_path,"static",filename)
 if not os.path.isfile(path):return Response("Voter lookup banner is unavailable.",status=404,mimetype="text/plain")
 response=send_file(path,mimetype="image/png",max_age=0,conditional=False)
 response.headers["Cache-Control"]="no-store, no-cache, must-revalidate, max-age=0"
 response.headers["Pragma"]="no-cache";response.headers["Expires"]="0"
 return response


@app.get("/system-unavailable-v23-213")
def system_unavailable_v23_213():
 """Cacheable terminal recovery screen used when Render returns a gateway error."""
 response=make_response(render_template("system_unavailable.html"))
 response.headers["Cache-Control"]="public, max-age=86400"
 return response


@app.get("/service-worker-v23-213.js")
def service_worker_v23_213():
 """Replace upstream 502/503/504 navigation responses with a cached recovery UI."""
 script=r'''const CACHE="odm-terminal-fallback-v23-213";
const FALLBACK="/system-unavailable-v23-213";
const PRECACHE=[FALLBACK,"/voter-lookup-banner-v23-212.png"];
self.addEventListener("install",event=>{
 event.waitUntil(caches.open(CACHE).then(cache=>cache.addAll(PRECACHE)).then(()=>self.skipWaiting()));
});
self.addEventListener("activate",event=>{
 event.waitUntil(caches.keys().then(keys=>Promise.all(keys.filter(key=>key.startsWith("odm-terminal-fallback-")&&key!==CACHE).map(key=>caches.delete(key)))).then(()=>self.clients.claim()));
});
self.addEventListener("fetch",event=>{
 const request=event.request;
 if(request.method!=="GET"||request.mode!=="navigate")return;
 event.respondWith((async()=>{
  try{
   const response=await fetch(request);
   if(![502,503,504].includes(response.status))return response;
  }catch(error){}
  return (await caches.match(FALLBACK))||new Response("Service temporarily unavailable. Please retry.",{status:503,headers:{"Content-Type":"text/plain; charset=utf-8"}});
 })());
});'''
 response=Response(script,mimetype="application/javascript")
 response.headers["Cache-Control"]="no-cache, no-store, must-revalidate"
 response.headers["Service-Worker-Allowed"]="/"
 return response


@app.get("/main-navigation-dashboard")
def main_navigation_dashboard():
 """Stable local link to the nomination system's shared navigation hub."""
 target=MAIN_NAVIGATION_DASHBOARD_URL
 parsed=urlparse(target)
 if parsed.scheme not in {"http","https"} or not parsed.netloc:
  target="https://candidate-registration-system.onrender.com/navigation"
 return redirect(target)


@app.get("/party-brand/asset/<kind>")
def party_brand_asset(kind):
 if kind not in {"header","screen","report","pdf"}:return Response("Not found",status=404)
 return send_file(active_brand_asset_path(page_party_brand()["code"]),max_age=60,conditional=True)


@app.route("/admin/party-branding",methods=["GET","POST"])
def admin_party_branding():
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=url_for("admin_party_branding")))
 token=session.get("data_files_csrf")
 if not token:
  token=secrets.token_urlsafe(32);session["data_files_csrf"]=token
 message=error=None
 if request.method=="POST":
  supplied=request.form.get("csrf_token","")
  if not supplied or not hmac.compare_digest(supplied,token):
   error="Security token expired. Reload the page and try again."
  elif request.form.get("party_code") != "ODM":
   error="This voting service is assigned to ODM."
  else:
   message="ODM branding is active on this voting service."
 return render_template("admin_party_branding.html",brands={"ODM":PARTY_BRANDS["ODM"]},
                        active=active_party_brand(),csrf_token=token,
                        message=message,error=error)


@app.after_request
def apply_party_branding_to_html(response):
 """Apply branding even to legacy templates while preserving field/API names."""
 ctype=str(response.headers.get("Content-Type") or "").lower()
 if response.direct_passthrough or 300<=response.status_code<400 or "text/html" not in ctype:return response
 try:
  brand=page_party_brand()
  header_url=active_brand_header_url(brand)
  html=response.get_data(as_text=True)
  if request.endpoint in {"ballot","review"}:
   html=use_odm_report_logo(html)
   header_url=REPORT_HEADER_IMAGE_URL
  if request.endpoint in {
   "stream_report","tallies","close_stream","opening_report_repository",
   "report_repository","report_repository_category","admin_voters_register",
   "unopposed_candidates","admin_unopposed_candidates","contest_winners",
   "admin_contest_winners","winners_runners_up","admin_winners_runners_up",
  }:
   html=use_odm_report_logo(html)
   header_url=REPORT_HEADER_IMAGE_URL
  # Keep the square party emblem separate from generic banner rewriting.
  emblem_url=url_for("static",filename="terminal_party_emblem.webp",v="odm1")
  html=re.sub(r"""(?i)/static/(?:voting_terminal_(?:odm|uda)_logo\.webp|uda-terminal-logo\.webp|(?:brand_uda_header|uda_logo)\.png)(?:\?[^"'\s<>]*)?""",
              lambda _match:emblem_url,html) if request.endpoint in {
               "home","start","next_voter","confirm_member","cancel_member","cast","stream_control"
              } else html
  # These two legacy, cache-busting image routes intentionally retain their
  # distinct ODM artwork while ODM is selected.  Under UDA they must both use
  # the one approved UDA banner, including pages that hard-code either URL.
  if brand["code"]=="UDA":
   for old in ("/membership-voter-lookup-banner-v23-210.png",
               "/voter-lookup-banner-v23-212.png"):
    html=re.sub(re.escape(old)+r"(?:\?[^\"']*)?",header_url,html)
  for old in ("/static/odm_screen_header.png","/static/odm_report_header.png","/static/odm_pdf_header.jpg",
              "/static/voter_verification_logo.jpeg","/static/voter_verification_logo.jpg","/static/voter_verification_logo.png"):
   html=html.replace(old,header_url)
  html=re.sub(r'''(?i)(?:https?://[^"']+)?/static/[^"']*(?:odm|voter_verification_logo)[^"']*\.(?:png|jpe?g)(?:\?[^"']*)?''',
              header_url,html)
  # Text-node replacement avoids renaming stable form fields such as
  # odm_membership_no, which remain part of the database/API contract.
  # Visible wording is party-neutral. Stable database/API names and saved
  # membership identifiers keep their original values.
  payload=json.dumps({"Orange Democratic Movement":"Party","ODM":"Party"})
  addon=f'''<style id="party-brand-theme">:root{{--party-primary:{brand['primary']};--party-secondary:{brand['secondary']};--party-accent:{brand['accent']}}}
  header{{border-bottom-color:var(--party-primary)!important}} a.button,button,.btn,.save,.master-action,.verification-admin-link{{border-color:var(--party-primary)}}
  .party-brand-chip{{background:var(--party-accent);border-left:6px solid var(--party-primary)}}
  #global-main-dashboard-nav{{box-sizing:border-box;width:calc(100% - 36px);max-width:620px;margin:20px auto 12px;display:flex;justify-content:flex-start;gap:10px;flex-wrap:wrap;position:relative;z-index:20}}
  #global-main-dashboard-link,#global-terminal-licence-link{{box-sizing:border-box;display:inline-flex;align-items:center;justify-content:center;gap:7px;max-width:100%;padding:11px 16px;border:3px solid var(--party-primary,#ef7d00);border-radius:10px;background:#111;color:#fff!important;text-decoration:none;font:800 16px/1.2 Arial,sans-serif;box-shadow:0 4px 14px #0003;white-space:normal;text-align:center}}
  #global-main-dashboard-link:hover,#global-main-dashboard-link:focus,#global-terminal-licence-link:hover,#global-terminal-licence-link:focus{{background:var(--party-primary,#ef7d00);color:#111!important;outline:2px solid #111;outline-offset:2px}}
  @media(max-width:600px){{#global-main-dashboard-nav{{width:calc(100% - 24px);margin:12px auto 10px}}#global-main-dashboard-link,#global-terminal-licence-link{{box-sizing:border-box;width:100%;padding:12px 14px;font-size:16px;text-align:center}}}}
  @media print{{#global-main-dashboard-nav{{display:none!important}}}}</style>
  <script id="party-brand-text">(()=>{{const clean=v=>v.replace(/Orange Democratic Movement/gi,'Party').replace(/\\bODM\\b/gi,'Party');const apply=()=>{{document.title=clean(document.title);const w=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);let n;while(n=w.nextNode()){{if(['SCRIPT','STYLE','TEXTAREA','OPTION'].includes(n.parentElement?.tagName)||n.parentElement?.closest('[data-preserve-party-text]'))continue;n.nodeValue=clean(n.nodeValue)}}}};if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',apply);else apply();}})();</script>
  <script id="party-brand-live-banner">(()=>{{
   const known=/(?:odm_screen_header|odm_report_header|odm_pdf_header|voter_verification_logo|orange_voting_banner|voter_lookup_verification_banner|membership-voter-lookup-banner|voter-lookup-banner|party-brand[/]asset[/]header)/i;
   async function sync(){{try{{const r=await fetch('/api/party-branding?page=1&_='+Date.now(),{{cache:'no-store'}});if(!r.ok)return;const d=await r.json(),b=d.brand||{{}};const theme=document.documentElement.style;for(const color of ['primary','secondary','accent']){{if(b[color])theme.setProperty('--party-'+color,b[color]);}}if(b.code!=='UDA'||!d.header_url)return;for(const img of document.images){{const src=img.getAttribute('src')||'';if(known.test(src)&&src!==d.header_url)img.src=d.header_url+(d.header_url.includes('?')?'&':'?')+'live='+Date.now();}}}}catch(e){{}}}}
   if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',sync);else sync();setInterval(sync,10000);
  }})();</script>
  <script id="render-fallback-worker">if("serviceWorker" in navigator){{window.addEventListener("load",()=>navigator.serviceWorker.register("/service-worker-v23-213.js",{{scope:"/"}}).catch(()=>{{}}));}}</script>'''
  html=html.replace("</head>",addon+"</head>")
  terminal_screens={
   "agent_access","terminal_login","terminal_logout","terminal_reset","stream_control",
   "open_stream","close_stream","paper_tally","stream_report","home","next_voter",
   "start","confirm_member","cancel_member","ballot","review","cast","tallies",
  }
  if request.endpoint not in {"membership_portal","membership_application","id_serial_lookup","voter_polling_center_lookup"} and 'id="global-main-dashboard-link"' not in html:
   main_link=""
   if request.endpoint not in terminal_screens:
    main_link=f'<a id="global-main-dashboard-link" href="{url_for("main_navigation_dashboard")}" aria-label="Back to Main Navigation" title="Return to Main Navigation Dashboard">← Back to Main Navigation</a>'
   licence_link=""
   if (request.endpoint not in terminal_screens | {"complete"}
       and app.jinja_env.globals["terminal_licences_enabled"]()
       and not request.path.startswith("/stream-licences")):
    licence_link=f'<a id="global-terminal-licence-link" href="{url_for("terminal_licensing.purchase")}">Terminals License</a>'
   if main_link or licence_link:
    dashboard_link=f'<nav id="global-main-dashboard-nav" aria-label="Main navigation">{main_link}{licence_link}</nav>'
    html=re.sub(r"(?i)(<body(?:\s[^>]*)?>)",lambda match:match.group(1)+dashboard_link,html,count=1)
  if 'class="odm-verification-ribbon voting-terminal-ribbon"' in html:
   response.headers["Cache-Control"]="private, no-store"
  response.set_data(html)
  response.headers["Content-Length"]=str(len(response.get_data()))
 except Exception:
  app.logger.exception("Unable to apply party branding to response")
 return response


@app.get("/agent-access")
def agent_access():
 """Consume a one-time, five-minute handoff from the terminal login service."""
 if not AGENT_SSO_SECRET:
  return Response("Voting Terminal access is not configured. Set the same AGENT_SSO_SECRET on both Render services.",status=503)
 token=(request.args.get("token") or "").strip()
 try:
  payload=URLSafeTimedSerializer(AGENT_SSO_SECRET,salt="voting-agent-handoff-v1").loads(
   token,max_age=AGENT_SSO_MAX_AGE_SECONDS
  )
 except BadSignature:
  return Response("This Voting Terminal access link is invalid or has expired. Return to the Voting Terminal login and try again.",status=403)
 required=("agent_id","nonce","county","constituency","ward","poll_station","stream","terminal_role","terminal_session_token")
 if not isinstance(payload,dict) or any(not str(payload.get(k) or "").strip() for k in required):
  return Response("This Voting Terminal access link is incomplete. Confirm the station and stream credentials in county_main.csv.",status=403)
 if payload.get("election_id")!=ELECTION_ID or payload.get("voting_method") not in STATION_VOTING_METHODS:
  return Response("Select a station voting method when pairing the terminals.",status=409)
 if payload.get("terminal_role")!="voting":
  return Response("Voting access denied: this handoff was not issued to a Voting Terminal.",status=403)
 try:
  with central_control_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""CREATE TABLE IF NOT EXISTS simulation_agent_handoffs(
      nonce TEXT PRIMARY KEY,agent_id TEXT NOT NULL,used_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    cur.execute("INSERT INTO simulation_agent_handoffs(nonce,agent_id) VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING nonce",
                (str(payload["nonce"]),str(payload["agent_id"])))
    accepted=cur.fetchone()
   conn.commit()
 except Exception as exc:
  app.logger.exception("Could not consume agent handoff")
  return render_template("terminal_database_unavailable.html",
   voter_verification_base_url=VOTER_VERIFICATION_BASE_URL),503
 if not accepted:
  return Response("This Voting Terminal access link has already been used. Return to the Voting Terminal login and try again.",status=403)
 session["voting_agent"]={k:str(payload.get(k) or "").strip() for k in (
  "agent_id","agent_name","terminal_role","terminal_session_token","county","constituency","ward","poll_station","poll_station_code","stream","voting_method","election_id"
 )}
 session["voting_agent"]["authenticated_at"]=time.time()
 session.permanent=True
 lease_ok=pulse_terminal_lease("active")
 if lease_ok is not True:
  if lease_ok is False and session.get("terminal_pause_reason")!="entrance_terminal_offline":
   session.pop("voting_agent",None)
   return redirect(f"{VOTER_VERIFICATION_BASE_URL}/login?mode=voting")
  response=make_response(render_template("terminal_paused.html",reconnecting=True),503)
  response.headers["Cache-Control"]="no-store"
  return set_voting_terminal_access_cookie(response,session["voting_agent"])
 session["terminal_lease_checked_at"]=time.time()
 response=redirect(url_for("stream_control"))
 return set_voting_terminal_access_cookie(response,session["voting_agent"])


@app.get("/healthz")
def healthz():
 return Response("ok\n",mimetype="text/plain")


@app.get("/terminal-login")
def terminal_login():
 """Public entry point for a voting device before it has an SSO session."""
 if current_agent_access():
  return redirect(url_for("stream_control"))
 return redirect(f"{VOTER_VERIFICATION_BASE_URL}/login?mode=voting")


@app.get("/terminal-logout")
def terminal_logout():
 if current_agent_access() and pulse_terminal_lease("release") is None:
  return Response("The terminal could not sign out while the connection is unavailable. Try signing out again when the connection returns.",status=503)
 session.clear()
 return clear_voting_terminal_access_cookie(redirect(f"{VOTER_VERIFICATION_BASE_URL}/login?mode=voting"))


@app.post("/terminal-heartbeat")
def terminal_heartbeat():
 if not current_agent_access():
  return jsonify({"ok":False}),401
 lease_ok=pulse_terminal_lease("active")
 if lease_ok is True:
  session["terminal_lease_checked_at"]=time.time()
  lock=signed_terminal_cookie_lock()
  reopened=False
  if lock:
   try:
    closed_ref=closed_stream_cookie()
    agent=current_agent_access()
    if (closed_ref and agent
        and norm_key(agent.get("poll_station"))==norm_key(lock.get("poll_station"))
        and norm_key(agent.get("stream"))==norm_key(lock.get("stream"))):
     restore_remote_owner_after_reopen(
      lock,request.cookies.get(TERMINAL_OWNER_COOKIE,"")
     )
    _row,state_changed=sync_local_stream_session(lock)
    reopened=bool(
     _row and not _row["closed_at"] and closed_ref
     and norm_key(closed_ref.get("poll_station"))==norm_key(lock.get("poll_station"))
     and norm_key(closed_ref.get("stream"))==norm_key(lock.get("stream"))
    )
   except Exception as exc:
    app.logger.warning("Remote reopen heartbeat sync deferred: %s",exc)
  response=jsonify({"ok":True,"stream_reopened":reopened})
  if reopened:
   response.set_cookie(TERMINAL_ACTIVE_COOKIE,terminal_serializer().dumps({
    "session_date":lock.get("session_date") or today_iso(),
    "poll_station":lock.get("poll_station") or "","stream":lock.get("stream") or ""
   }),httponly=True,samesite="Lax",secure=request.is_secure,max_age=86400)
   response.delete_cookie(TERMINAL_CLOSED_COOKIE)
  return response
 if lease_ok is False:
  if session.get("terminal_pause_reason")=="entrance_terminal_offline":
   session.pop("terminal_lease_checked_at",None)
   return jsonify({"ok":False,"paused":True,"reason":"entrance_terminal_offline",
                   "message":session.get("terminal_pause_message")}),409
  session.pop("voting_agent",None)
  session.pop("terminal_lease_checked_at",None)
  response=jsonify({"ok":False})
  clear_voting_terminal_access_cookie(response)
  return response,409
 # A temporary network failure must not interrupt voting already in progress.
 return jsonify({"ok":False,"temporary":True}),503


@app.get("/api/stream-finalization-status")
def stream_finalization_status():
 """Server-to-server status used to stop entrance verification after closure."""
 supplied=request.headers.get("X-Terminal-Bridge-Secret","")
 if not AGENT_SSO_SECRET or not hmac.compare_digest(supplied,AGENT_SSO_SECRET):
  return jsonify({"ok":False,"error":"Unauthorized"}),403
 poll_station=str(request.args.get("poll_station") or "").strip()
 stream=str(request.args.get("stream") or "").strip()
 if not poll_station or not stream:
  return jsonify({"ok":False,"error":"Polling station and stream are required."}),400
 try:
  init_terminal_lock_db()
  with central_control_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""SELECT session_date,closed_at,released_at,voting_method FROM simulation_terminal_locks
                   WHERE poll_station=%s AND stream=%s
                   ORDER BY session_date DESC,locked_at DESC LIMIT 1""",
                (poll_station,stream))
    row=cur.fetchone()
   conn.commit()
  closed=bool(row and (row.get("closed_at") or (
   row.get("voting_method")=="electronic" and electronic_cutoff_reached(row["session_date"])
  )))
  reports_generated=0
  if closed:
   init_repository_db()
   with repository_db() as conn:
    with conn.cursor() as cur:
     cur.execute("""SELECT COUNT(DISTINCT election) AS n FROM simulation_pdf_reports
                    WHERE session_date=%s AND poll_station=%s AND stream=%s AND closed_at=%s AND NOT withdrawn""",
                 (row.get("session_date"),poll_station,stream,row.get("closed_at")))
     report_row=cur.fetchone()
     reports_generated=int((report_row or {}).get("n") or 0)
  return jsonify({
   "ok":True,"poll_station":poll_station,"stream":stream,
   "opened":bool(row and not closed and not row.get("released_at")),"closed":closed,"finalized":closed,"closed_at":str(row.get("closed_at") or "") if row else "",
   "reports_generated":reports_generated
  })
 except Exception as exc:
  app.logger.exception("Stream finalization status check failed")
  return jsonify({"ok":False,"error":f"Stream status is temporarily unavailable ({exc.__class__.__name__})."}),503


# V22.56: shared PostgreSQL connection pool + one-time schema initialization.
# Opening a fresh TLS connection to Render PostgreSQL for every repository query
# is expensive. Reusing a small pool makes repository navigation much faster.
PG_POOL = None
if DATABASE_URL:
 try:
  _pool_url = DATABASE_URL
  if _pool_url.startswith("postgres://"):
   _pool_url = "postgresql://" + _pool_url[len("postgres://"):]
  _pool_min=max(0,int(os.getenv("PG_POOL_MIN_SIZE", "0") or 0))
  _pool_max=max(1,int(os.getenv("PG_POOL_MAX_SIZE", "4") or 4))
  if _pool_min>_pool_max:
   _pool_min=_pool_max
  _pool_timeout=max(3,int(os.getenv("PG_POOL_TIMEOUT_SECONDS", "8") or 8))
  PG_POOL = ConnectionPool(
   conninfo=_pool_url,
   min_size=_pool_min,
   max_size=_pool_max,
   timeout=_pool_timeout,
   max_idle=300,
   max_lifetime=1800,
   kwargs={
    "row_factory":dict_row,
    "connect_timeout":max(2,int(os.getenv("PG_CONNECT_TIMEOUT_SECONDS","5") or 5)),
    "options":"-c statement_timeout=12000"
   },
   open=True
  )
  # ConnectionPool opens its minimum connections in the background.
 except Exception as exc:
  app.logger.warning("Could not start PostgreSQL connection pool: %s", exc)
  PG_POOL = None

_GLOBAL_DB_READY = False
_GLOBAL_DB_INIT_LOCK = threading.Lock()
_TERMINAL_LOCK_DB_READY = False
_TERMINAL_LOCK_DB_INIT_LOCK = threading.Lock()
_VOTER_ACCESS_DB_READY = False
_VOTER_ACCESS_DB_INIT_LOCK = threading.Lock()
_REPOSITORY_DB_READY = False
_REPOSITORY_DB_INIT_LOCK = threading.Lock()
_DASHBOARD_DB_READY = False
_DASHBOARD_DB_INIT_LOCK = threading.Lock()
_MEMBERSHIP_REQUEST_DB_READY = False
_MEMBERSHIP_REQUEST_DB_INIT_LOCK = threading.Lock()
_DASHBOARD_SYNC_RUNNING = False
_DASHBOARD_SYNC_LOCK = threading.Lock()
_REPO_COUNTS_CACHE = {"at": 0.0, "value": {}}
_REPO_COUNTS_TTL = int(os.getenv("REPO_COUNTS_TTL_SECONDS", "120") or 120)
_REPO_FILTER_CACHE = {}
_REPO_FILTER_TTL = int(os.getenv("REPO_FILTER_TTL_SECONDS", "120") or 120)


def kenya_now():
 return datetime.now(KENYA_TZ)

ELECTRONIC_CLOSE_TIME = dt_time(19, 0)
ELECTRONIC_CLOSE_NOTICE = "Electronic voting closed at 7:00 p.m. Kenya time."

def electronic_cutoff_reached(session_date=None):
 now=kenya_now()
 day=date.fromisoformat(session_date) if session_date else now.date()
 return now >= datetime.combine(day,ELECTRONIC_CLOSE_TIME,tzinfo=KENYA_TZ)


def official_close_reached():
 now=kenya_now()
 close_t=dt_time(8,0)
 return now.time() >= close_t

def close_time_message():
 return "08:00 (8:00 AM) Africa/Nairobi"

_CANDIDATE_CATALOG_CACHE={}
_CANDIDATE_CATALOG_CACHE_LOCK=threading.Lock()
_CANDIDATE_CATALOG_KEY_LOCKS={}

def _candidate_catalog_key_lock(cache_key):
 # Different constituencies/wards may be loaded concurrently for a county-wide
 # report, while identical requests still use single-flight.
 with _CANDIDATE_CATALOG_CACHE_LOCK:
  return _CANDIDATE_CATALOG_KEY_LOCKS.setdefault(cache_key,threading.Lock())

def odm_governor_running_mate(row):
 """Read only the explicitly linked deputy supplied by the candidate portal."""
 mate=row.get("running_mate")
 if not isinstance(mate,dict):
  return None
 name=str(mate.get("name") or mate.get("full_name") or "").strip()
 if not name:
  return None
 photo=str(mate.get("photo_url") or "").strip()
 return {"name":name,"photo_url":urljoin(CANDIDATE_PORTAL_BASE_URL.rstrip("/")+"/",photo) if photo else ""}


def candidate_portal_catalog(geo, party_code=None, *, include_email=False):
 party_code=str(party_code or active_party_brand().get("code") or "ODM").strip().upper()
 cache_key=(party_code,)+tuple(norm_key(geo.get(k,"")) for k in ("county","constituency","ward"))
 if include_email:
  cache_key+=("opening-report-email",)
 now=time.monotonic()
 cached=_CANDIDATE_CATALOG_CACHE.get(cache_key)
 if cached and now-cached[0] < CANDIDATE_CATALOG_CACHE_SECONDS:
  return copy.deepcopy(cached[1])
 with _candidate_catalog_key_lock(cache_key):
  # Single-flight the remote catalogue request. Without this guard, concurrent
  # Presidential and MCA refreshes can make identical calls and exhaust the
  # small Render worker while both wait on the candidate service.
  cached=_CANDIDATE_CATALOG_CACHE.get(cache_key)
  now=time.monotonic()
  if cached and now-cached[0] < CANDIDATE_CATALOG_CACHE_SECONDS:
   return copy.deepcopy(cached[1])
  if not CANDIDATE_PORTAL_BASE_URL:
   raise RuntimeError("Candidate Portal connection is not configured.")
  r=requests.get(
   f"{CANDIDATE_PORTAL_BASE_URL}/api/candidates",
   params={
    "county":geo.get("county",""),
    "constituency":geo.get("constituency",""),
    "ward":geo.get("ward",""),
    "party_code":party_code
   },
   timeout=(4,10)
  )
  r.raise_for_status()
  payload=r.json()
  returned_party=str(payload.get("party_code") or party_code).strip().upper() if isinstance(payload,dict) else party_code
  if returned_party!=party_code:
   raise RuntimeError("Candidate Portal returned candidates for the wrong party.")
  if not isinstance(payload,dict) or not isinstance(payload.get("results"),list):
   raise RuntimeError("Candidate Portal returned an invalid ballot catalogue.")
  rows=payload["results"]
  catalog={k:[] for k,_,_ in ELECTIONS}
 position_aliases={
  "president":"president","presidential":"president",
  "governor":"governor","gubernatorial":"governor",
  "senator":"senator","senatorial":"senator",
  "woman_rep":"woman_rep","women_rep":"woman_rep",
  "woman_representative":"woman_rep","women_representative":"woman_rep",
  "mna":"mna","member_of_national_assembly":"mna",
  "member_national_assembly":"mna","national_assembly":"mna",
  "mca":"mca","member_of_county_assembly":"mca",
  "member_county_assembly":"mca","county_assembly":"mca"
 }
 for row in rows:
  raw_position=str(row.get("position","")).strip().lower()
  normalized_position=re.sub(r"[^a-z0-9]+","_",raw_position).strip("_")
  key=position_aliases.get(normalized_position,normalized_position)
  if key not in catalog:
   continue
  catalog[key].append({
   "candidate_id":str(row.get("candidate_id","")).strip(),
   "party_code":party_code,
   "name":str(row.get("full_name","")).strip() or "Unnamed candidate",
   "membership_no":str(row.get("membership_no","")).strip(),
   "bio":str(row.get("bio","")).strip(),
   "photo_url":row.get("photo_url"),
   "running_mate":odm_governor_running_mate(row) if party_code=="ODM" and key=="governor" else (row.get("running_mate") if isinstance(row.get("running_mate"),dict) else None),
   "county":str(row.get("county","")).strip(),
   "constituency":str(row.get("constituency","")).strip(),
   "ward":str(row.get("ward","")).strip(),
   **({"email":str(row.get("email") or "").strip()} if include_email else {})
  })
 for key in catalog:
  catalog[key].sort(key=lambda x:(x["name"].lower(),x["candidate_id"]))
  for idx,cand in enumerate(catalog[key],start=1):
   cand["slot"]=idx
 _CANDIDATE_CATALOG_CACHE[cache_key]=(time.monotonic(),copy.deepcopy(catalog))
 return catalog

def candidate_registration_lock(national_id):
 """Return (registered, error) using the candidate portal's complete register."""
 if not CANDIDATE_PORTAL_BASE_URL:
  return False,"Candidate Registration connection is not configured. Membership changes are temporarily locked."
 if not CANDIDATE_ELIGIBILITY_TOKEN:
  return False,"Candidate Registration security token is not configured. Membership changes are temporarily locked."
 try:
  response=requests.get(
   f"{CANDIDATE_PORTAL_BASE_URL}/api/internal/candidate-registration/{national_id}",
   headers={"Authorization":"Bearer "+CANDIDATE_ELIGIBILITY_TOKEN},
   timeout=(4,10),
  )
  response.raise_for_status()
  payload=response.json()
  if not isinstance(payload,dict) or payload.get("ok") is not True:
   raise ValueError("Candidate Registration returned an invalid response.")
  return bool(payload.get("registered")),None
 except Exception as exc:
  app.logger.warning("Candidate registration lock check failed for %s: %s",national_id,exc)
  return False,"Candidate Registration could not be checked. Membership changes are temporarily locked."

def electronic_ballot_contests(geo):
 catalog=candidate_portal_catalog(geo)
 contests=[]
 for election in cfg():
  candidates=[candidate for candidate in catalog.get(election["key"],[])
              if candidate.get("candidate_id") and candidate["candidate_id"]!="__SKIP__"]
  if candidates:
   contests.append({**election,"count":len(candidates),"candidates":candidates})
 return contests


def validate_ballot_choices(contests,choices):
 """Resolve selections against the current ballot, returning the first missing contest."""
 resolved={}
 for step,election in enumerate(contests):
  key=election["key"]
  choice=choices.get(key)
  candidate_id=choice.get("candidate_id") if isinstance(choice,dict) else None
  selected=next((candidate for candidate in election["candidates"]
                 if candidate["candidate_id"]==candidate_id),None)
  if selected is None:
   return resolved,step
  resolved[key]=selected
 return resolved,None


def ballot_catalogue_unavailable():
 return Response("Candidate data could not be loaded. Reload this page to retry.",status=503)

def current_catalog_or_empty(geo):
 try:
  return candidate_portal_catalog(geo)
 except Exception:
  return {k:[] for k,_,_ in ELECTIONS}


_DASHBOARD_CATALOG_WARMUP = threading.Lock()


def warm_dashboard_candidate_catalogs(geographies,party_code):
 if not geographies or not _DASHBOARD_CATALOG_WARMUP.acquire(blocking=False):
  return
 def worker():
  try:
   for geo in geographies:
    try:
     candidate_portal_catalog(geo,party_code)
    except Exception:
     app.logger.debug("Dashboard candidate catalogue refresh failed",exc_info=True)
     break
  finally:
   _DASHBOARD_CATALOG_WARMUP.release()
 threading.Thread(target=worker,name="dashboard-candidate-warmup",daemon=True).start()


def dashboard_candidate_catalog(election,candidate_totals,event_names=None,event_geo=None):
 """Merge every registered candidate with anonymous vote-event fallbacks.

 The candidate portal is authoritative for who is registered and for the
 electoral area in which a candidate may appear. Stored vote events remain a
 fallback so historical tallies are not hidden if the portal is temporarily
 unavailable or a registration later changes.
 """
 event_names=event_names or {}
 event_geo=event_geo or {}
 candidates_by_id={}
 # The candidate API applies electoral-area security rules: an unfiltered
 # request returns national candidates only. Query each distinct electoral
 # area represented by durable vote events, deduplicated at the position's
 # scope, so county/constituency/ward candidates remain visible in results.
 scope_fields={
  "president":(),
  "governor":("county",),
  "senator":("county",),
  "woman_rep":("county",),
  "mna":("county","constituency"),
  "mca":("county","constituency","ward"),
 }.get(election,("county","constituency","ward"))
 catalogue_geographies=[]
 seen_geographies=set()
 for source_geo in event_geo.values():
  geo={field:str(source_geo.get(field,"") or "").strip() for field in scope_fields}
  key=tuple(norm_key(geo.get(field,"")) for field in scope_fields)
  if key in seen_geographies or (scope_fields and not all(key)):
   continue
  seen_geographies.add(key)
  catalogue_geographies.append(geo)
 if not scope_fields:
  catalogue_geographies=[{}]

 if CANDIDATE_PORTAL_BASE_URL:
  party_code=active_report_party_code()
  to_refresh=[]
  for geo in catalogue_geographies:
   key=(party_code,)+tuple(norm_key(geo.get(field,"")) for field in ("county","constituency","ward"))
   cached=_CANDIDATE_CATALOG_CACHE.get(key)
   if not cached or time.monotonic()-cached[0]>=_CANDIDATE_CATALOG_CACHE_SECONDS:
    to_refresh.append(geo)
   catalog=cached[1] if cached else {}
   for cand in catalog.get(election,[]):
    cid=str(cand.get("candidate_id","") or "").strip()
    if not cid:
     continue
    existing=candidates_by_id.get(cid,{})
    candidates_by_id[cid]={
     "candidate_id":cid,
     "name":cand.get("name") or existing.get("name") or event_names.get(cid) or cid,
     "county":cand.get("county") or existing.get("county") or geo.get("county","") or "",
     "constituency":cand.get("constituency") or existing.get("constituency") or geo.get("constituency","") or "",
     "ward":cand.get("ward") or existing.get("ward") or geo.get("ward","") or "",
     "photo_url":cand.get("photo_url") or existing.get("photo_url"),
     "votes":int(candidate_totals.get(cid,0) or 0)
    }
  warm_dashboard_candidate_catalogs(to_refresh,party_code)

 for cid in set(event_names) | set(candidate_totals):
  if not cid or cid=="__SKIP__":
   continue
  geo=event_geo.get(cid,{})
  existing=candidates_by_id.get(cid)
  if existing:
   # Fill any geographic fields omitted by the portal from the vote event.
   for field in ("county","constituency","ward"):
    if not existing.get(field) and geo.get(field):
     existing[field]=geo[field]
   continue
  candidates_by_id[cid]={
   "candidate_id":cid,
   "name":event_names.get(cid) or cid,
   "county":geo.get("county","") or "",
   "constituency":geo.get("constituency","") or "",
   "ward":geo.get("ward","") or "",
   "photo_url":None,
   "votes":int(candidate_totals.get(cid,0) or 0)
  }

 candidates=list(candidates_by_id.values())
 candidates.sort(key=lambda x:(-int(x.get("votes",0)),str(x.get("name","")).lower()))
 return candidates


def pg_url():
 url=DATABASE_URL
 if url.startswith("postgres://"):
  url="postgresql://"+url[len("postgres://"):]
 return url

def lock_db():
 if not DATABASE_URL:
  raise RuntimeError("DATABASE_URL is required for global device locking.")
 if PG_POOL is not None:
  return PG_POOL.connection(timeout=max(3,int(os.getenv("PG_POOL_TIMEOUT_SECONDS", "8") or 8)))
 return psycopg.connect(
  pg_url(),row_factory=dict_row,
  connect_timeout=max(2,int(os.getenv("PG_CONNECT_TIMEOUT_SECONDS","5") or 5)),
  options="-c statement_timeout=12000"
 )

def central_control_db():
 """Short dedicated connection for time-critical stream lock operations."""
 if not DATABASE_URL:
  raise RuntimeError("DATABASE_URL is required for global device locking.")
 return psycopg.connect(
  pg_url(),row_factory=dict_row,
  connect_timeout=max(2,int(os.getenv("PG_CONTROL_CONNECT_TIMEOUT_SECONDS","5") or 5)),
 options="-c statement_timeout=7000"
 )

def repository_db():
 """Dedicated connection for repository metadata and PDF payloads."""
 if not DATABASE_URL:
  raise RuntimeError("DATABASE_URL is required for the report repository.")
 return psycopg.connect(
  pg_url(),row_factory=dict_row,
  connect_timeout=max(2,int(os.getenv("PG_REPOSITORY_CONNECT_TIMEOUT_SECONDS","5") or 5)),
  options="-c statement_timeout=30000"
 )

def membership_request_db():
 """Dedicated connection so membership requests cannot be starved by the shared pool."""
 if not DATABASE_URL:
  raise RuntimeError("DATABASE_URL is not configured on the voting service.")
 return psycopg.connect(
  pg_url(),row_factory=dict_row,
  connect_timeout=max(3,int(os.getenv("PG_MEMBERSHIP_CONNECT_TIMEOUT_SECONDS","8") or 8)),
  options="-c statement_timeout=15000"
 )

def serial_lookup_db():
 """Use the dedicated/master database before the general voting database."""
 if not SERIAL_LOOKUP_DATABASE_URL:
  raise RuntimeError("No database is configured for exclusive Serial Lookup terminal sessions.")
 url=SERIAL_LOOKUP_DATABASE_URL
 if url.startswith("postgres://"):url="postgresql://"+url[len("postgres://"):]
 return psycopg.connect(url,row_factory=dict_row,connect_timeout=4,
                        options="-c statement_timeout=10000 -c lock_timeout=5000")

def init_serial_lookup_db():
 """Create the shared lease table for exclusive Serial Lookup terminals."""
 global _SERIAL_LOOKUP_DB_READY
 if not SERIAL_LOOKUP_DATABASE_URL:
  raise RuntimeError("SERIAL_LOOKUP_DATABASE_URL, MASTER_REGISTER_DATABASE_URL, or DATABASE_URL is required for exclusive Serial Lookup terminal sessions.")
 if _SERIAL_LOOKUP_DB_READY:return
 with _SERIAL_LOOKUP_DB_INIT_LOCK:
  if _SERIAL_LOOKUP_DB_READY:return
  with serial_lookup_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""CREATE TABLE IF NOT EXISTS serial_lookup_terminal_sessions(
      terminal_id TEXT PRIMARY KEY,session_token TEXT NOT NULL,
      device_token_hash TEXT,
      polling_station TEXT NOT NULL,stream TEXT NOT NULL,
      started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    cur.execute("""ALTER TABLE serial_lookup_terminal_sessions
      ADD COLUMN IF NOT EXISTS device_token_hash TEXT""")
    cur.execute("""CREATE TABLE IF NOT EXISTS serial_lookup_completed_checks(
      election_id TEXT NOT NULL,
      national_id TEXT NOT NULL,
      serial_no TEXT NOT NULL,
      polling_station TEXT NOT NULL,
      stream TEXT NOT NULL,
      terminal_id TEXT NOT NULL,
      checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      PRIMARY KEY(election_id,national_id))""")
   conn.commit()
  _SERIAL_LOOKUP_DB_READY=True

def release_serial_lookup_lease(terminal):
 if not isinstance(terminal,dict) or not terminal.get("terminal_id") or not terminal.get("session_token"):
  return
 try:
  init_serial_lookup_db()
  with serial_lookup_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""DELETE FROM serial_lookup_terminal_sessions
      WHERE terminal_id=%s AND session_token=%s""",
      (terminal["terminal_id"],terminal["session_token"]))
   conn.commit()
 except Exception:
  app.logger.exception("Serial Lookup terminal lease release failed")

def serial_lookup_lease_is_current(terminal,renew=False):
 if not isinstance(terminal,dict) or not terminal.get("terminal_id") or not terminal.get("session_token"):
  return False
 init_serial_lookup_db()
 with serial_lookup_db() as conn:
  with conn.cursor() as cur:
   if renew:
    cur.execute("""UPDATE serial_lookup_terminal_sessions SET last_seen=NOW()
      WHERE terminal_id=%s AND session_token=%s""",
      (terminal["terminal_id"],terminal["session_token"]))
    current=bool(cur.rowcount)
   else:
    cur.execute("""SELECT 1 FROM serial_lookup_terminal_sessions
      WHERE terminal_id=%s AND session_token=%s""",
      (terminal["terminal_id"],terminal["session_token"]))
    current=bool(cur.fetchone())
  conn.commit()
 return current

def serial_lookup_device_hash(device_token):
 return hashlib.sha256(str(device_token or "").encode("utf-8")).hexdigest()

def serial_lookup_terminal_record(row,terminal_id,session_token):
 return {
  "terminal_id":terminal_id,"terminal_role":"serial_lookup",
  "session_token":session_token,
  "polling_station":str(row.get("polling_station") or "").strip(),
  "polling_station_code":str(row.get("polling_station_code") or "").strip(),
  "stream":str(row.get("stream") or "").strip(),
  "county":str(row.get("county") or "").strip(),
  "constituency":str(row.get("constituency") or "").strip(),
  "ward":str(row.get("ward") or "").strip(),
 }

def recover_serial_lookup_device(device_token):
 """Restore the same browser after its Flask session cookie is interrupted."""
 if not device_token:return None
 try:
  init_serial_lookup_db()
  with serial_lookup_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""SELECT terminal_id,session_token FROM serial_lookup_terminal_sessions
      WHERE device_token_hash=%s
        AND last_seen>=NOW()-(%s*INTERVAL '1 second')""",
      (serial_lookup_device_hash(device_token),SERIAL_LOOKUP_LEASE_SECONDS))
    lease=cur.fetchone()
  if not lease:return None
  terminal_id=str(lease.get("terminal_id") or "").strip()
  matches=[row for row in terminal_assignment_rows()
           if terminal_id==str(row.get("serial_lookup_id") or "").strip()]
  if len(matches)!=1:return None
  return serial_lookup_terminal_record(matches[0],terminal_id,str(lease.get("session_token") or ""))
 except Exception:
  app.logger.exception("Serial Lookup device recovery failed")
  return None

def serial_lookup_voted_status(national_id):
 """Return the authoritative completed-vote record, if one exists."""
 init_voter_access_db()
 with central_control_db() as conn:
  with conn.cursor() as cur:
   cur.execute("""SELECT voted_at,voted_at_station,verified_by
     FROM voter_status
     WHERE election_id=%s AND national_id=%s AND voted_at IS NOT NULL""",
     (ELECTION_ID,national_id))
   return cur.fetchone()

def serial_lookup_voted_message(national_id,voted):
 station=str((voted or {}).get("voted_at_station") or "the recorded polling station").strip()
 voted_at=(voted or {}).get("voted_at")
 when=""
 if voted_at:
  try:
   when=" on "+voted_at.astimezone(KENYA_TZ).strftime("%d %b %Y at %H:%M")
  except Exception:
   when=""
 return ("SERIAL LOOKUP NOT ALLOWED: ID No "+national_id+
         " has already voted at "+station+when+
         ". Its serial number cannot be displayed again.")

def init_repository_db():
 """Initialize only the table used by the PDF repository."""
 global _REPOSITORY_DB_READY
 if not DATABASE_URL or _REPOSITORY_DB_READY:
  return
 with _REPOSITORY_DB_INIT_LOCK:
  if _REPOSITORY_DB_READY:
   return
  with repository_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""
     CREATE TABLE IF NOT EXISTS simulation_pdf_reports(
       id BIGSERIAL PRIMARY KEY,
       party_code TEXT NOT NULL DEFAULT 'ODM',
       session_date TEXT NOT NULL,
       election TEXT NOT NULL,
       election_title TEXT NOT NULL,
       county TEXT, constituency TEXT, ward TEXT,
       poll_station TEXT NOT NULL, stream TEXT NOT NULL,
       closed_at TEXT, deposited_at TEXT NOT NULL,
       filename TEXT NOT NULL, pdf_data BYTEA NOT NULL,format_version TEXT NOT NULL DEFAULT '',
       UNIQUE(session_date,election,poll_station,stream)
     )
    """)
    cur.execute("ALTER TABLE simulation_pdf_reports ADD COLUMN IF NOT EXISTS party_code TEXT NOT NULL DEFAULT 'ODM'")
    cur.execute("UPDATE simulation_pdf_reports SET party_code='ODM' WHERE party_code IS NULL OR party_code NOT IN ('ODM','UDA')")
    cur.execute("ALTER TABLE simulation_pdf_reports ADD COLUMN IF NOT EXISTS format_version TEXT NOT NULL DEFAULT ''")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_pdf_election ON simulation_pdf_reports(election)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_pdf_election_deposited ON simulation_pdf_reports(election,deposited_at DESC,id DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_pdf_geo ON simulation_pdf_reports(election,county,constituency,ward,poll_station,stream)")
    # Polling-station and stream names can repeat in different wards/counties.
    # Replace the legacy partial geographic uniqueness rule with the full key.
    cur.execute("ALTER TABLE simulation_pdf_reports DROP CONSTRAINT IF EXISTS simulation_pdf_reports_session_date_election_poll_station_stream_key")
    cur.execute("ALTER TABLE simulation_pdf_reports DROP CONSTRAINT IF EXISTS simulation_pdf_reports_session_date_election_poll_station_s_key")
    cur.execute("DROP INDEX IF EXISTS uq_sim_pdf_full_geo")
    cur.execute("ALTER TABLE simulation_pdf_reports ADD COLUMN IF NOT EXISTS withdrawn BOOLEAN NOT NULL DEFAULT FALSE")
    cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS uq_sim_pdf_party_stream_close
                   ON simulation_pdf_reports(party_code,session_date,election,county,constituency,ward,poll_station,stream,closed_at)""")
    cur.execute("DROP INDEX IF EXISTS uq_sim_pdf_party_full_geo")
    cur.execute("""CREATE OR REPLACE VIEW simulation_pdf_report_versions AS
                   SELECT id,party_code,session_date,election,election_title,county,constituency,
                          ward,poll_station,stream,closed_at,deposited_at,filename,withdrawn,
                          ROW_NUMBER() OVER (
                           PARTITION BY party_code,election,UPPER(TRIM(COALESCE(county,''))),
                                        UPPER(TRIM(COALESCE(constituency,''))),UPPER(TRIM(COALESCE(ward,''))),
                                        UPPER(TRIM(poll_station)),UPPER(TRIM(stream))
                           ORDER BY NULLIF(closed_at,'')::timestamptz DESC NULLS LAST,
                                    session_date DESC,deposited_at DESC,id DESC
                          ) AS version_rank
                   FROM simulation_pdf_reports""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_pdf_party_election ON simulation_pdf_reports(party_code,election,deposited_at DESC,id DESC)")
    cur.execute("""
     CREATE TABLE IF NOT EXISTS simulation_opening_pdf_reports(
       id BIGSERIAL PRIMARY KEY,
       party_code TEXT NOT NULL DEFAULT 'ODM',
       session_date TEXT NOT NULL,
       county TEXT NOT NULL DEFAULT '', constituency TEXT NOT NULL DEFAULT '',
       ward TEXT NOT NULL DEFAULT '', poll_station TEXT NOT NULL, stream TEXT NOT NULL,
       opened_at TEXT, deposited_at TEXT NOT NULL,
       filename TEXT NOT NULL, pdf_data BYTEA NOT NULL
     )
    """)
    cur.execute("""CREATE TABLE IF NOT EXISTS simulation_opening_email_deliveries(
       opening_key TEXT NOT NULL, recipient_hash TEXT NOT NULL, sent BOOLEAN NOT NULL,
       PRIMARY KEY(opening_key,recipient_hash)
     )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS simulation_tally_email_deliveries(
       report_id BIGINT NOT NULL REFERENCES simulation_pdf_reports(id) ON DELETE CASCADE,
       recipient_hash TEXT NOT NULL, sent BOOLEAN NOT NULL,
       PRIMARY KEY(report_id,recipient_hash)
     )""")
    cur.execute("ALTER TABLE simulation_opening_pdf_reports ADD COLUMN IF NOT EXISTS party_code TEXT NOT NULL DEFAULT 'ODM'")
    cur.execute("UPDATE simulation_opening_pdf_reports SET party_code='ODM' WHERE party_code IS NULL OR party_code NOT IN ('ODM','UDA')")
    cur.execute("DROP INDEX IF EXISTS uq_sim_opening_pdf_full_geo")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_sim_opening_pdf_party_full_geo ON simulation_opening_pdf_reports(party_code,session_date,county,constituency,ward,poll_station,stream)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_opening_pdf_party ON simulation_opening_pdf_reports(party_code,deposited_at DESC,id DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_opening_pdf_deposited ON simulation_opening_pdf_reports(deposited_at DESC,id DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_opening_pdf_geo ON simulation_opening_pdf_reports(county,constituency,ward,poll_station,stream)")
    cur.execute("""
     CREATE TABLE IF NOT EXISTS simulation_certified_stream_tallies(
       session_date TEXT NOT NULL,election TEXT NOT NULL,
       county TEXT NOT NULL DEFAULT '',constituency TEXT NOT NULL DEFAULT '',
       ward TEXT NOT NULL DEFAULT '',poll_station TEXT NOT NULL,stream TEXT NOT NULL,
       candidate_id TEXT NOT NULL,candidate_name TEXT,votes INTEGER NOT NULL,
       certified_at TEXT NOT NULL,
       PRIMARY KEY(session_date,election,county,constituency,ward,poll_station,stream,candidate_id)
     )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_certified_tallies_scope ON simulation_certified_stream_tallies(session_date,election,county,constituency,ward)")
    cur.execute("""CREATE TABLE IF NOT EXISTS simulation_paper_vote_tallies(
      session_date TEXT NOT NULL,election TEXT NOT NULL,
      county TEXT NOT NULL DEFAULT '',constituency TEXT NOT NULL DEFAULT '',
      ward TEXT NOT NULL DEFAULT '',poll_station TEXT NOT NULL,stream TEXT NOT NULL,
      candidate_id TEXT NOT NULL,candidate_name TEXT NOT NULL,paper_votes INTEGER NOT NULL CHECK(paper_votes>=0),
      submitted_by TEXT NOT NULL,submitted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      PRIMARY KEY(session_date,election,county,constituency,ward,poll_station,stream,candidate_id)
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS simulation_paper_tally_submissions(
      session_date TEXT NOT NULL,county TEXT NOT NULL DEFAULT '',constituency TEXT NOT NULL DEFAULT '',
      ward TEXT NOT NULL DEFAULT '',poll_station TEXT NOT NULL,stream TEXT NOT NULL,
      category_totals JSONB NOT NULL,paper_voter_count INTEGER,
      submitted_by TEXT NOT NULL,submitted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      PRIMARY KEY(session_date,county,constituency,ward,poll_station,stream)
    )""")
    cur.execute("ALTER TABLE simulation_paper_tally_submissions ADD COLUMN IF NOT EXISTS paper_voter_count INTEGER")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_paper_tallies_dashboard ON simulation_paper_vote_tallies(session_date,election,county,constituency,ward,poll_station,stream)")
   conn.commit()
  _REPOSITORY_DB_READY=True

def init_dashboard_db():
 """Initialize only the two lightweight tables used by live result feeds.

 Dashboard requests must never wait while PDF repository, membership and voter
 administration tables or their indexes are initialized.
 """
 global _DASHBOARD_DB_READY
 if not DATABASE_URL or _DASHBOARD_DB_READY:
  return
 with _DASHBOARD_DB_INIT_LOCK:
  if _DASHBOARD_DB_READY:
   return
  # A repository can contain many PDF blobs, so use a dedicated reset
  # connection with enough time to complete the transaction atomically.
  with psycopg.connect(
   pg_url(),row_factory=dict_row,connect_timeout=10,
   options="-c statement_timeout=120000"
  ) as conn:
   with conn.cursor() as cur:
    cur.execute("""
     CREATE TABLE IF NOT EXISTS simulation_terminal_locks(
       session_date TEXT NOT NULL,poll_station TEXT NOT NULL,stream TEXT NOT NULL,
       county TEXT,constituency TEXT,ward TEXT,owner_token_hash TEXT NOT NULL,
       locked_at TEXT NOT NULL,released_at TEXT,closed_at TEXT,poll_station_code TEXT,
       PRIMARY KEY(session_date,poll_station,stream)
     )
    """)
    cur.execute("""
     CREATE TABLE IF NOT EXISTS simulation_dashboard_vote_events(
       event_id TEXT PRIMARY KEY,session_date TEXT NOT NULL,election TEXT NOT NULL,
       candidate_id TEXT NOT NULL,candidate_name TEXT,county TEXT,constituency TEXT,
       ward TEXT,poll_station TEXT NOT NULL,stream TEXT NOT NULL,recorded_at TEXT NOT NULL
     )
    """)
   conn.commit()
  _DASHBOARD_DB_READY=True

def init_membership_request_db():
 """Initialize only the membership self-service approval table."""
 global _MEMBERSHIP_REQUEST_DB_READY
 if not DATABASE_URL or _MEMBERSHIP_REQUEST_DB_READY:
  return
 with _MEMBERSHIP_REQUEST_DB_INIT_LOCK:
  if _MEMBERSHIP_REQUEST_DB_READY:
   return
  with central_control_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""
     CREATE TABLE IF NOT EXISTS membership_change_requests(
       id BIGSERIAL PRIMARY KEY,national_id TEXT NOT NULL,
       request_type TEXT NOT NULL CHECK(request_type IN ('new','edit')),
       request_data JSONB NOT NULL,original_data JSONB,
       status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
       submitted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),reviewed_at TIMESTAMPTZ,
       reviewed_by TEXT,rejection_reason TEXT
     )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_membership_requests_status_date ON membership_change_requests(status,submitted_at DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_membership_requests_national_id ON membership_change_requests(national_id,submitted_at DESC)")
    cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS uq_membership_requests_serial_ci
                   ON membership_change_requests ((LOWER(request_data->>'serial_no')))
                   WHERE NULLIF(request_data->>'serial_no','') IS NOT NULL""")
   conn.commit()
  _MEMBERSHIP_REQUEST_DB_READY=True

def init_terminal_lock_db():
 """Create only the small lock table needed to open/reset a terminal.

 The former opening path initialized every reporting and membership table
 before checking a stream. That work could queue for 30 seconds and is not
 required for terminal assignment.
 """
 global _TERMINAL_LOCK_DB_READY
 if not DATABASE_URL or _TERMINAL_LOCK_DB_READY:
  return
 with _TERMINAL_LOCK_DB_INIT_LOCK:
  if _TERMINAL_LOCK_DB_READY:
   return
  with central_control_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""
     CREATE TABLE IF NOT EXISTS simulation_terminal_locks(
       session_date TEXT NOT NULL,poll_station TEXT NOT NULL,stream TEXT NOT NULL,
       county TEXT,constituency TEXT,ward TEXT,owner_token_hash TEXT NOT NULL,
       locked_at TEXT NOT NULL,released_at TEXT,closed_at TEXT,poll_station_code TEXT,
       PRIMARY KEY(session_date,poll_station,stream)
     )
    """)
    cur.execute("ALTER TABLE simulation_terminal_locks ADD COLUMN IF NOT EXISTS closed_at TEXT")
    cur.execute("ALTER TABLE simulation_terminal_locks ADD COLUMN IF NOT EXISTS poll_station_code TEXT")
    cur.execute("ALTER TABLE simulation_terminal_locks ADD COLUMN IF NOT EXISTS voting_method TEXT")
    cur.execute("ALTER TABLE simulation_terminal_locks ADD COLUMN IF NOT EXISTS cumulative_certified_close TEXT")
   conn.commit()
  _TERMINAL_LOCK_DB_READY=True

def init_voter_access_db():
 """Create only the two tables required during voter admission and voting."""
 global _VOTER_ACCESS_DB_READY
 if not DATABASE_URL or _VOTER_ACCESS_DB_READY:
  return
 with _VOTER_ACCESS_DB_INIT_LOCK:
  if _VOTER_ACCESS_DB_READY:
   return
  with central_control_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""
     CREATE TABLE IF NOT EXISTS voter_admission_approvals(
       election_id TEXT NOT NULL,national_id TEXT NOT NULL,
       polling_station TEXT NOT NULL,approved_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
       approved_by TEXT NOT NULL,consumed_at TIMESTAMPTZ,
       consumed_station TEXT,consumed_stream TEXT,
       PRIMARY KEY(election_id,national_id)
     )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_voter_admission_station ON voter_admission_approvals(election_id,polling_station,approved_at DESC)")
    cur.execute("""
     CREATE TABLE IF NOT EXISTS voter_status(
       election_id TEXT NOT NULL,national_id TEXT NOT NULL,voted_at TIMESTAMPTZ,
       voted_at_station TEXT,verified_by TEXT,
       PRIMARY KEY(election_id,national_id)
     )
    """)
   conn.commit()
  _VOTER_ACCESS_DB_READY=True

def init_global_lock_db():
 global _GLOBAL_DB_READY
 if not DATABASE_URL or _GLOBAL_DB_READY:
  return
 with _GLOBAL_DB_INIT_LOCK:
  if _GLOBAL_DB_READY:
   return
  with lock_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""
     CREATE TABLE IF NOT EXISTS simulation_terminal_locks(
       session_date TEXT NOT NULL,
       poll_station TEXT NOT NULL,
       stream TEXT NOT NULL,
       county TEXT,
       constituency TEXT,
       ward TEXT,
       owner_token_hash TEXT NOT NULL,
       locked_at TEXT NOT NULL,
       released_at TEXT,
       closed_at TEXT,
       PRIMARY KEY(session_date,poll_station,stream)
     )
    """)
    cur.execute("ALTER TABLE simulation_terminal_locks ADD COLUMN IF NOT EXISTS closed_at TEXT")
    cur.execute("ALTER TABLE simulation_terminal_locks ADD COLUMN IF NOT EXISTS poll_station_code TEXT")
    cur.execute("""
     CREATE TABLE IF NOT EXISTS simulation_pdf_reports(
       id BIGSERIAL PRIMARY KEY,
       party_code TEXT NOT NULL DEFAULT 'ODM',
       session_date TEXT NOT NULL,
       election TEXT NOT NULL,
       election_title TEXT NOT NULL,
       county TEXT, constituency TEXT, ward TEXT,
       poll_station TEXT NOT NULL, stream TEXT NOT NULL,
       closed_at TEXT, deposited_at TEXT NOT NULL,
       filename TEXT NOT NULL, pdf_data BYTEA NOT NULL,format_version TEXT NOT NULL DEFAULT '',
       UNIQUE(session_date,election,poll_station,stream)
     )
    """)
    cur.execute("ALTER TABLE simulation_pdf_reports ADD COLUMN IF NOT EXISTS party_code TEXT NOT NULL DEFAULT 'ODM'")
    cur.execute("UPDATE simulation_pdf_reports SET party_code='ODM' WHERE party_code IS NULL OR party_code NOT IN ('ODM','UDA')")
    cur.execute("ALTER TABLE simulation_pdf_reports ADD COLUMN IF NOT EXISTS format_version TEXT NOT NULL DEFAULT ''")
    # Composite indexes are deliberately metadata-only: pdf_data is never part of an index.
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_pdf_election ON simulation_pdf_reports(election)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_pdf_election_county ON simulation_pdf_reports(election,county)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_pdf_election_constituency ON simulation_pdf_reports(election,constituency)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_pdf_election_ward ON simulation_pdf_reports(election,ward)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_pdf_election_poll_station ON simulation_pdf_reports(election,poll_station)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_pdf_election_stream ON simulation_pdf_reports(election,stream)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_pdf_election_deposited ON simulation_pdf_reports(election,deposited_at DESC,id DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_pdf_geo ON simulation_pdf_reports(election,county,constituency,ward,poll_station,stream)")
    # Anonymous, simulation-only ballot events used by the separate live results dashboard.
    # No National ID, phone number or member identifier is stored here.
    cur.execute("""
     CREATE TABLE IF NOT EXISTS simulation_dashboard_vote_events(
       event_id TEXT PRIMARY KEY,
       session_date TEXT NOT NULL,
       election TEXT NOT NULL,
       candidate_id TEXT NOT NULL,
       candidate_name TEXT,
       county TEXT, constituency TEXT, ward TEXT,
       poll_station TEXT NOT NULL, stream TEXT NOT NULL,
       recorded_at TEXT NOT NULL
     )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_dash_events_date_election ON simulation_dashboard_vote_events(session_date,election)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sim_dash_events_geo ON simulation_dashboard_vote_events(session_date,election,county,constituency,ward,poll_station,stream)")
    cur.execute("""
     CREATE TABLE IF NOT EXISTS voter_admission_approvals(
       election_id TEXT NOT NULL,
       national_id TEXT NOT NULL,
       polling_station TEXT NOT NULL,
       approved_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
       approved_by TEXT NOT NULL,
       consumed_at TIMESTAMPTZ,
       consumed_station TEXT,
       consumed_stream TEXT,
       PRIMARY KEY(election_id,national_id)
     )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_voter_admission_station ON voter_admission_approvals(election_id,polling_station,approved_at DESC)")
    cur.execute("""
     CREATE TABLE IF NOT EXISTS voter_status(
       election_id TEXT NOT NULL,
       national_id TEXT NOT NULL,
       voted_at TIMESTAMPTZ,
       voted_at_station TEXT,
       verified_by TEXT,
       PRIMARY KEY(election_id,national_id)
     )
    """)
    cur.execute("""
     CREATE TABLE IF NOT EXISTS membership_change_requests(
       id BIGSERIAL PRIMARY KEY,
       national_id TEXT NOT NULL,
       request_type TEXT NOT NULL CHECK(request_type IN ('new','edit')),
       request_data JSONB NOT NULL,
       original_data JSONB,
       status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
       submitted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
       reviewed_at TIMESTAMPTZ,
       reviewed_by TEXT,
       rejection_reason TEXT
     )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_membership_requests_status_date ON membership_change_requests(status,submitted_at DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_membership_requests_national_id ON membership_change_requests(national_id,submitted_at DESC)")
   conn.commit()
  _GLOBAL_DB_READY = True

def token_hash(token):
 return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()

def polling_location_label(poll_station,stream=""):
 station_label=re.sub(r"\s+"," ",re.sub(r"[_-]+"," ",str(poll_station or "").strip())).strip().upper()
 stream_label=re.sub(r"\s+"," ",re.sub(r"[_-]+"," ",str(stream or "").strip())).strip().upper()
 if station_label and stream_label.startswith(station_label+" "):
  stream_label=stream_label[len(station_label):].strip()
 parts=[]
 for label in (station_label,stream_label):
  if label and label not in parts:
   parts.append(label)
 return " — ".join(parts) or "THE RECORDED POLLING STATION / STREAM"

def already_voted_message(national_id,poll_station="",stream="",include_prefix=True):
 message=f"ID No {national_id} has already voted at {polling_location_label(poll_station,stream)} and cannot be admitted again."
 return f"VOTING NOT ALLOWED: {message}" if include_prefix else message

def approval_matches_stream(approval,poll_station,stream):
 return bool(stream and approval.get("consumed_stream")==stream
             and station_key(approval.get("consumed_station"))==station_key(poll_station))


def entrance_approval_status(national_id,poll_station,stream):
 init_voter_access_db()
 with central_control_db() as conn:
  with conn.cursor() as cur:
   cur.execute("""
    SELECT a.polling_station,a.approved_at,a.approved_by,a.consumed_at,
           a.consumed_station,a.consumed_stream,
           (a.approved_at >= NOW() - (%s * INTERVAL '1 minute')) AS approval_valid,
           v.voted_at,v.voted_at_station,v.verified_by
    FROM voter_admission_approvals a
    LEFT JOIN voter_status v
      ON v.election_id=a.election_id AND v.national_id=a.national_id
    WHERE a.election_id=%s AND a.national_id=%s
   """,(ENTRANCE_APPROVAL_MINUTES,ELECTION_ID,national_id))
   row=cur.fetchone()
 if not row:
  return False,"This voter has not been verified at the entrance. Please complete entrance verification before proceeding.",None
 if row.get("voted_at"):
  voted_station=row.get("voted_at_station") or row.get("consumed_station") or row.get("polling_station")
  if str(row.get("verified_by") or "").upper()=="PAPER_BALLOT":
   return False,(f"ID No {national_id} selected Paper Voting at "
                 f"{polling_location_label(voted_station)}, is already marked as Voted, "
                 "and cannot access the electronic Voting Terminal."),None
  return False,already_voted_message(national_id,voted_station,row.get("consumed_stream"),include_prefix=False),None
 if row.get("consumed_at") and not approval_matches_stream(row,poll_station,stream):
  return False,"This entrance approval is assigned to a different voting stream. Return to the original stream.",None
 if not row.get("approval_valid"):
  return False,f"Entrance approval has expired. Ask the entrance official to verify the voter again (approval lasts {ENTRANCE_APPROVAL_MINUTES} minutes).",None
 if station_key(row.get("polling_station"))!=station_key(poll_station):
  return False,"Entrance approval was issued for a different polling station.",None
 approval={
  "national_id":str(national_id),
  "polling_station":str(row.get("polling_station") or ""),
  "approved_at":str(row.get("approved_at") or ""),
  "approved_by":str(row.get("approved_by") or "")
 }
 return True,"Entrance approval confirmed.",approval

def consume_entrance_approval(national_id,poll_station,stream):
 init_voter_access_db()
 with central_control_db() as conn:
  with conn.cursor() as cur:
   # Serialize against the final ballot transaction and paper voting.
   cur.execute("""INSERT INTO voter_status(election_id,national_id)
                  VALUES(%s,%s) ON CONFLICT(election_id,national_id) DO NOTHING""",
               (ELECTION_ID,national_id))
   cur.execute("""SELECT voted_at,voted_at_station FROM voter_status
                  WHERE election_id=%s AND national_id=%s FOR UPDATE""",
               (ELECTION_ID,national_id))
   status=cur.fetchone()
   if status and status.get("voted_at"):
    return False,already_voted_message(national_id,status.get("voted_at_station") or poll_station,include_prefix=False)
   cur.execute("""
    SELECT polling_station,consumed_at,consumed_station,consumed_stream,
           (approved_at >= NOW() - (%s * INTERVAL '1 minute')) AS approval_valid
    FROM voter_admission_approvals
    WHERE election_id=%s AND national_id=%s
    FOR UPDATE
   """,(ENTRANCE_APPROVAL_MINUTES,ELECTION_ID,national_id))
   row=cur.fetchone()
   if not row:
    return False,"Entrance approval not found."
   if not row.get("approval_valid"):
    return False,"Entrance approval expired before ballot access. Return to the entrance official."
   if station_key(row.get("polling_station"))!=station_key(poll_station):
    return False,"Entrance approval belongs to a different polling station."
   if row.get("consumed_at"):
    if approval_matches_stream(row,poll_station,stream):
     return True,"Unsubmitted ballot may restart on its original stream."
    return False,"This entrance approval is assigned to a different voting stream. Return to the original stream."
   cur.execute("""
    UPDATE voter_admission_approvals
    SET consumed_at=NOW(),consumed_station=%s,consumed_stream=%s
    WHERE election_id=%s AND national_id=%s AND consumed_at IS NULL
      AND approved_at >= NOW() - (%s * INTERVAL '1 minute')
    RETURNING consumed_at
   """,(poll_station,stream,ELECTION_ID,national_id,ENTRANCE_APPROVAL_MINUTES))
   changed=cur.fetchone()
  conn.commit()
 return (True,"Entrance approval consumed.") if changed else (False,"Entrance approval could not be claimed. Verify the voter again.")

def mark_shared_voter_voted(national_id,poll_station):
 init_voter_access_db()
 with central_control_db() as conn:
  with conn.cursor() as cur:
   cur.execute("""
    INSERT INTO voter_status(election_id,national_id,voted_at,voted_at_station,verified_by)
    VALUES(%s,%s,NOW(),%s,'ELECTRONIC_BALLOT')
    ON CONFLICT(election_id,national_id) DO UPDATE SET
      voted_at=COALESCE(voter_status.voted_at,EXCLUDED.voted_at),
      voted_at_station=COALESCE(voter_status.voted_at_station,EXCLUDED.voted_at_station),
      verified_by=COALESCE(voter_status.verified_by,EXCLUDED.verified_by)
   """,(ELECTION_ID,national_id,poll_station))
  conn.commit()

def global_lock_row(session_date,poll_station,stream):
 if not DATABASE_URL:
  return None
 init_terminal_lock_db()
 with central_control_db() as conn:
  with conn.cursor() as cur:
   cur.execute("""
    SELECT * FROM simulation_terminal_locks
    WHERE session_date=%s AND poll_station=%s AND stream=%s
    LIMIT 1
   """,(session_date,poll_station,stream))
   return cur.fetchone()

def claim_global_lock(lock_data, owner_token, *, allow_create=True):
 """
 Atomically reserve one stream to one device for the day.
 Return whether the claim succeeded, the central row, and whether it was newly created.
 """
 if not DATABASE_URL:
  raise RuntimeError("Global device locking is not configured. Set DATABASE_URL to Render PostgreSQL.")
 init_terminal_lock_db()
 now=datetime.now().astimezone().isoformat(timespec="seconds")
 th=token_hash(owner_token)
 with central_control_db() as conn:
  with conn.cursor() as cur:
   claimed=False
   if allow_create:
    cur.execute("""
     INSERT INTO simulation_terminal_locks(
       session_date,poll_station,stream,county,constituency,ward,poll_station_code,owner_token_hash,locked_at,voting_method,released_at
     ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL)
     ON CONFLICT (session_date,poll_station,stream) DO NOTHING
    """,(
     lock_data["session_date"],lock_data["poll_station"],lock_data["stream"],
     lock_data.get("county",""),lock_data.get("constituency",""),lock_data.get("ward",""),
     lock_data.get("poll_station_code",""),th,now,lock_data.get("voting_method")
    ))
    claimed=cur.rowcount==1
   cur.execute("""
    SELECT * FROM simulation_terminal_locks
    WHERE session_date=%s AND poll_station=%s AND stream=%s
    LIMIT 1
   """,(lock_data["session_date"],lock_data["poll_station"],lock_data["stream"]))
   row=cur.fetchone()
  if lock_data.get("voting_method")=="electronic" and electronic_cutoff_reached(lock_data["session_date"]):
   conn.rollback()
   return False,None,False
  conn.commit()
 if claimed:
  return True,row,True
 # A terminal claim cannot reopen a formally closed stream.
 if row and (row.get("closed_at") or row.get("voting_method") not in (None,"",lock_data["voting_method"])):
  return False,row,False

 # If an earlier record was explicitly released by the owning device, allow a fresh claim.
 if row and row.get("released_at"):
  with central_control_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""
     UPDATE simulation_terminal_locks
     SET county=%s,constituency=%s,ward=%s,poll_station_code=%s,owner_token_hash=%s,voting_method=%s,released_at=NULL
     WHERE session_date=%s AND poll_station=%s AND stream=%s AND released_at IS NOT NULL AND closed_at IS NULL
       AND (voting_method IS NULL OR voting_method='' OR voting_method=%s)
    """,(
     lock_data.get("county",""),lock_data.get("constituency",""),lock_data.get("ward",""),
     lock_data.get("poll_station_code",""),th,lock_data.get("voting_method"),lock_data["session_date"],lock_data["poll_station"],lock_data["stream"],lock_data["voting_method"]
    ))
    reclaimed=cur.rowcount==1
    cur.execute("""
     SELECT * FROM simulation_terminal_locks
     WHERE session_date=%s AND poll_station=%s AND stream=%s
     LIMIT 1
    """,(lock_data["session_date"],lock_data["poll_station"],lock_data["stream"]))
    row=cur.fetchone()
   if lock_data.get("voting_method")=="electronic" and electronic_cutoff_reached(lock_data["session_date"]):
    conn.rollback()
    return False,None,False
   conn.commit()
  return reclaimed,row,False
 return bool(row and hmac.compare_digest(row.get("owner_token_hash",""),th)),row,False

def owns_global_lock(lock_data, owner_token):
 if not lock_data or not owner_token or not DATABASE_URL:
  return False
 row=global_lock_row(lock_data.get("session_date",""),lock_data.get("poll_station",""),lock_data.get("stream",""))
 if not row or row.get("released_at"):
  return False
 return hmac.compare_digest(row.get("owner_token_hash",""),token_hash(owner_token))

def mark_global_stream_closed(lock_data, owner_token):
 if not lock_data or not owner_token or not DATABASE_URL:
  return False
 now=kenya_now().isoformat(timespec="seconds")
 init_terminal_lock_db();init_dashboard_db();init_repository_db()
 with central_control_db() as conn:
  with conn.cursor() as cur:
   cur.execute("""
    UPDATE simulation_terminal_locks
    SET closed_at=%s
    WHERE session_date=%s AND poll_station=%s AND stream=%s
      AND owner_token_hash=%s AND closed_at IS NULL AND released_at IS NULL
   """,(now,lock_data["session_date"],lock_data["poll_station"],lock_data["stream"],token_hash(owner_token)))
   ok=cur.rowcount==1
   if not ok:
    cur.execute("""
     SELECT owner_token_hash,closed_at FROM simulation_terminal_locks
     WHERE session_date=%s AND poll_station=%s AND stream=%s LIMIT 1
    """,(lock_data["session_date"],lock_data["poll_station"],lock_data["stream"]))
    existing=cur.fetchone()
    ok=bool(
     existing and existing.get("closed_at")
     and hmac.compare_digest(existing.get("owner_token_hash","") or "",token_hash(owner_token))
    )
   if ok and lock_data.get("voting_method")=="electronic":
    store_electronic_certification(cur,lock_data)
  conn.commit()
 if ok:
  invalidate_registered_dashboard_payloads()
 return ok

def admin_reopen_global_stream(lock_data):
 """
 Administrator-only override used to reopen a formally closed TRAINING stream.
 An active device retains ownership. A released lock stays available to
 the authenticated station terminal, and recorded votes remain intact.
 """
 if not DATABASE_URL or not lock_data:
  return False
 init_terminal_lock_db();init_repository_db()
 with central_control_db() as conn:
  with conn.cursor() as cur:
   key=(lock_data["session_date"],lock_data["poll_station"],lock_data["stream"])
   cur.execute("""SELECT voting_method FROM simulation_terminal_locks
                  WHERE session_date=%s AND poll_station=%s AND stream=%s FOR UPDATE""",key)
   current=cur.fetchone()
   if current and current.get("voting_method")!="paper" and electronic_cutoff_reached(key[0]):
    raise ValueError(ELECTRONIC_CLOSE_NOTICE+" The stream cannot reopen after the cutoff.")
   cur.execute("""SELECT 1 FROM simulation_paper_tally_submissions
                  WHERE session_date=%s AND poll_station=%s AND stream=%s LIMIT 1""",key)
   if cur.fetchone():
    raise ValueError("A stream cannot reopen after its paper tally has been submitted and locked.")
   cur.execute("""
    UPDATE simulation_terminal_locks
    SET closed_at=NULL
    WHERE session_date=%s AND poll_station=%s AND stream=%s
      AND closed_at IS NOT NULL
   """,(lock_data["session_date"],lock_data["poll_station"],lock_data["stream"]))
   ok=cur.rowcount==1
  conn.commit()
 return ok

def restore_remote_owner_after_reopen(lock_data,owner_token):
 """Repair ownership changed by an older admin-reopen build.

 This is called only for an authenticated voting terminal holding both the
 signed lock cookie and the signed closed-stream cookie for the same stream.
 """
 if not DATABASE_URL or not lock_data or not owner_token:return False
 init_terminal_lock_db()
 with central_control_db() as conn:
  with conn.cursor() as cur:
   cur.execute("""UPDATE simulation_terminal_locks
    SET owner_token_hash=%s,released_at=NULL
    WHERE session_date=%s AND poll_station=%s AND stream=%s
      AND closed_at IS NULL AND released_at IS NULL""",(
     token_hash(owner_token),lock_data.get("session_date") or today_iso(),
     lock_data.get("poll_station") or "",lock_data.get("stream") or ""))
   restored=cur.rowcount==1
  conn.commit()
 return restored

def unlock_paper_tallies_for_reopen(session_date,poll_station,stream):
 """Allow a reopened stream to submit an updated cumulative paper tally."""
 if not DATABASE_URL:
  return
 init_repository_db()
 with repository_db() as conn:
  with conn.cursor() as cur:
   # A reopened stream may admit more paper voters. Unlock the previous paper
   # submission so the cumulative physical count can be entered again after
   # the next close.
   cur.execute("""DELETE FROM simulation_paper_vote_tallies
    WHERE session_date=%s AND poll_station=%s AND stream=%s""",
    (session_date,poll_station,stream))
   cur.execute("""DELETE FROM simulation_paper_tally_submissions
    WHERE session_date=%s AND poll_station=%s AND stream=%s""",
    (session_date,poll_station,stream))
  conn.commit()

def release_global_lock(lock_data, owner_token):
 """
 Only the owning device can release its global lock.
 """
 if not lock_data or not owner_token or not DATABASE_URL:
  return False
 now=datetime.now().astimezone().isoformat(timespec="seconds")
 def perform_release(connection_context):
  with connection_context as conn:
   with conn.cursor() as cur:
    cur.execute("""
     UPDATE simulation_terminal_locks
     SET released_at=%s
     WHERE session_date=%s AND poll_station=%s AND stream=%s
       AND owner_token_hash=%s AND released_at IS NULL
    """,(now,lock_data["session_date"],lock_data["poll_station"],lock_data["stream"],token_hash(owner_token)))
    ok=cur.rowcount==1
    if not ok:
     cur.execute("""
      SELECT owner_token_hash,released_at FROM simulation_terminal_locks
      WHERE session_date=%s AND poll_station=%s AND stream=%s
      LIMIT 1
     """,(lock_data["session_date"],lock_data["poll_station"],lock_data["stream"]))
     existing=cur.fetchone()
     # A reset/clean-data operation may already have removed the central row,
     # while this browser still carries its signed pending-release cookie.  A
     # missing row is therefore already released, not a release failure.  The
     # same is true when another administrative action has marked the row as
     # released.  An existing *active* row still returns False and cannot be
     # taken over by this device.
     ok=(existing is None) or bool(existing.get("released_at"))
   conn.commit()
  return ok

 # Reset must not queue behind slow report/dashboard requests in the shared
 # pool. Use one short-lived connection with strict connection and statement
 # timeouts. The owner-token hash in the UPDATE remains authoritative.
 return perform_release(psycopg.connect(
  pg_url(),row_factory=dict_row,
  connect_timeout=max(2,int(os.getenv("PG_RESET_CONNECT_TIMEOUT_SECONDS","3") or 3)),
  options="-c statement_timeout=5000"
 ))

# PostgreSQL schema initialization is intentionally lazy. Public membership and
# informational pages must become available without waiting for the central lock
# database during every Gunicorn worker startup.

TERMINAL_LOCK_COOKIE = "training_terminal_stream_lock"
TERMINAL_OWNER_COOKIE = "training_terminal_owner_token"
TERMINAL_ACTIVE_COOKIE = "training_terminal_active_stream"
TERMINAL_CLOSED_COOKIE = "training_terminal_closed_stream"
TERMINAL_PENDING_RELEASE_COOKIE = "training_terminal_pending_release"
TERMINAL_LOCK_SALT = "training-terminal-stream-v22"

def terminal_serializer():
 return URLSafeSerializer(app.secret_key, salt=TERMINAL_LOCK_SALT)

def signed_terminal_cookie_lock():
 """Read the signed device assignment without waiting for PostgreSQL.

 Only reset uses this fast path. The database UPDATE still verifies the secret
 owner-token hash before releasing anything, so a signed cookie alone cannot
 release another device's stream.
 """
 raw=request.cookies.get(TERMINAL_LOCK_COOKIE,"")
 owner=request.cookies.get(TERMINAL_OWNER_COOKIE,"")
 if not raw or not owner:
  return None
 try:
  data=terminal_serializer().loads(raw)
 except BadSignature:
  return None
 if not isinstance(data,dict) or not all(data.get(k) for k in ("session_date","poll_station","stream")):
  return None
 return data

def terminal_lock():
 if hasattr(g,"terminal_lock_result"):
  return g.terminal_lock_result
 # Normal navigation must never wait for PostgreSQL. The signed assignment and
 # HttpOnly owner token identify this device locally; all mutations (claim,
 # close and release) still enforce the owner-token hash in PostgreSQL.
 result=signed_terminal_cookie_lock()
 g.terminal_lock_result=result
 return result

def pending_terminal_release():
 raw=request.cookies.get(TERMINAL_PENDING_RELEASE_COOKIE,"")
 if not raw:
  return None
 try:
  data=terminal_serializer().loads(raw)
 except BadSignature:
  return None
 if not isinstance(data,dict) or not all(data.get(k) for k in ("session_date","poll_station","stream")):
  return None
 return data


def norm_key(v):
 return "_".join((v or "").strip().lower().replace("-", " ").split())

def agent_rows():
 try:
  with open(managed_data_file(AGENTS_LOGIN), encoding="utf-8-sig", errors="replace", newline="") as f:
   return list(csv.DictReader(f))
 except Exception:
  return []


_REGISTERED_TOTAL_CACHE={"signature":None,"loaded_at":0.0,"value":0,"breakdown":[],
                         "database_records":0,"kobo_records":0,"overlap_records":0,
                         "kobo_only_records":0,"errors":[]}
_REGISTERED_TOTAL_REFRESH_LOCK=threading.Lock()
_REGISTERED_TOTAL_REFRESH_RUNNING=False
_REGISTERED_TALLY_DB_READY=False
_REGISTERED_TALLY_DB_LOCK=threading.Lock()

def init_registered_tally_cache_db():
 """Create the small durable cache shared by all Render web workers."""
 global _REGISTERED_TALLY_DB_READY
 if not DATABASE_URL or _REGISTERED_TALLY_DB_READY:return
 with _REGISTERED_TALLY_DB_LOCK:
  if _REGISTERED_TALLY_DB_READY:return
  with central_control_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""CREATE TABLE IF NOT EXISTS simulation_registered_voter_tallies(
       county TEXT NOT NULL DEFAULT '',constituency TEXT NOT NULL DEFAULT '',
       ward TEXT NOT NULL DEFAULT '',registered_voters BIGINT NOT NULL,
       updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
       PRIMARY KEY(county,constituency,ward))""")
    cur.execute("""CREATE TABLE IF NOT EXISTS simulation_registered_voter_tally_state(
       cache_key TEXT PRIMARY KEY,components JSONB NOT NULL DEFAULT '{}'::jsonb,
       updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
   conn.commit()
  _REGISTERED_TALLY_DB_READY=True

def load_registered_tally_cache():
 """Load the last complete combined tally without contacting Kobo."""
 if not DATABASE_URL:return False
 try:
  init_registered_tally_cache_db()
  with central_control_db() as conn:
   with conn.cursor() as cur:
    cur.execute("SELECT county,constituency,ward,registered_voters FROM simulation_registered_voter_tallies ORDER BY county,constituency,ward")
    breakdown=[dict(row) for row in cur.fetchall()]
    cur.execute("SELECT components FROM simulation_registered_voter_tally_state WHERE cache_key='combined_register'")
    state=cur.fetchone()
  if not breakdown:return False
  components=dict((state or {}).get("components") or {})
  _REGISTERED_TOTAL_CACHE.update(
   signature=None,loaded_at=0.0,breakdown=breakdown,
   value=sum(to_int(item.get("registered_voters")) for item in breakdown),
   database_records=to_int(components.get("database_records")),
   kobo_records=to_int(components.get("kobo_records")),
   overlap_records=to_int(components.get("overlap_records")),
   kobo_only_records=to_int(components.get("kobo_only_records")),errors=[])
  return True
 except Exception as exc:
  app.logger.warning("Durable registered-voter tally cache unavailable: %s",exc)
  return False

def save_registered_tally_cache():
 """Atomically publish only a complete DB + Kobo refresh."""
 if not DATABASE_URL or _REGISTERED_TOTAL_CACHE.get("errors") or not _REGISTERED_TOTAL_CACHE.get("breakdown"):return
 try:
  init_registered_tally_cache_db()
  rows=[(str(item.get("county") or ""),str(item.get("constituency") or ""),
         str(item.get("ward") or ""),to_int(item.get("registered_voters")))
        for item in _REGISTERED_TOTAL_CACHE["breakdown"]]
  components={key:to_int(_REGISTERED_TOTAL_CACHE.get(key)) for key in
              ("database_records","kobo_records","overlap_records","kobo_only_records")}
  components["combined_unique_records"]=to_int(_REGISTERED_TOTAL_CACHE.get("value"))
  with central_control_db() as conn:
   with conn.cursor() as cur:
    cur.execute("DELETE FROM simulation_registered_voter_tallies")
    cur.executemany("INSERT INTO simulation_registered_voter_tallies(county,constituency,ward,registered_voters) VALUES(%s,%s,%s,%s)",rows)
    cur.execute("""INSERT INTO simulation_registered_voter_tally_state(cache_key,components,updated_at)
                   VALUES('combined_register',%s::jsonb,NOW())
                   ON CONFLICT(cache_key) DO UPDATE SET components=EXCLUDED.components,updated_at=NOW()""",
                (json.dumps(components),))
   conn.commit()
 except Exception as exc:
  app.logger.warning("Could not persist registered-voter tally cache: %s",exc)

def publish_membership_change_to_dashboard_tallies(request_row):
 """Make an approved master-register change visible to every dashboard worker.

 The voters-register write and this small durable aggregate update occur in the
 same request. This avoids waiting for the slower PostgreSQL + Kobo reconciliation
 job before a new member appears in county/constituency/ward dashboard totals.
 """
 if not DATABASE_URL or not request_row:return False
 request_type=str(request_row.get("request_type") or "").strip().lower()
 new_data=dict(request_row.get("request_data") or {})
 old_data=dict(request_row.get("original_data") or {})
 if new_data.get("_fill_blank_only") is True:
  new_data={**old_data,**new_data}
 fields=("county","constituency","ward")
 # Canonicalize through the same county_main hierarchy used by the register.
 # Polling station/ward can therefore recover a blank or legacy county label.
 new_member=_enrich_register_geography({key:new_data.get(key,"") for key in
  ("county","constituency","ward","polling_station")})
 old_member=_enrich_register_geography({key:old_data.get(key,"") for key in
  ("county","constituency","ward","polling_station")})
 new_geo=tuple(str(new_member.get(key) or "").strip() for key in fields)
 old_geo=tuple(str(old_member.get(key) or "").strip() for key in fields)
 if request_type=="edit" and tuple(norm_key(x) for x in old_geo)==tuple(norm_key(x) for x in new_geo):
  invalidate_registered_dashboard_payloads()
  return True
 try:
  init_registered_tally_cache_db()
  with central_control_db() as conn:
   with conn.cursor() as cur:
    cur.execute("SELECT COUNT(*) AS n FROM simulation_registered_voter_tallies")
    if to_int(cur.fetchone().get("n"))<=0:return False
    if request_type=="edit" and any(old_geo):
     cur.execute("""UPDATE simulation_registered_voter_tallies
                    SET registered_voters=GREATEST(0,registered_voters-1),updated_at=NOW()
                    WHERE county=%s AND constituency=%s AND ward=%s""",old_geo)
    if request_type=="new" or (request_type=="edit" and new_geo!=old_geo):
     cur.execute("""INSERT INTO simulation_registered_voter_tallies
                    (county,constituency,ward,registered_voters,updated_at)
                    VALUES(%s,%s,%s,1,NOW())
                    ON CONFLICT(county,constituency,ward) DO UPDATE SET
                    registered_voters=simulation_registered_voter_tallies.registered_voters+1,
                    updated_at=NOW()""",new_geo)
    if request_type=="new":
     cur.execute("SELECT COALESCE(SUM(registered_voters),0) AS n FROM simulation_registered_voter_tallies")
     combined_total=to_int(cur.fetchone().get("n"))
     cur.execute("SELECT components FROM simulation_registered_voter_tally_state WHERE cache_key='combined_register' FOR UPDATE")
     state=cur.fetchone();components=dict((state or {}).get("components") or {})
     components["database_records"]=to_int(components.get("database_records"))+1
     components["combined_unique_records"]=combined_total
     cur.execute("""INSERT INTO simulation_registered_voter_tally_state(cache_key,components,updated_at)
                    VALUES('combined_register',%s::jsonb,NOW())
                    ON CONFLICT(cache_key) DO UPDATE SET components=EXCLUDED.components,updated_at=NOW()""",
                 (json.dumps(components),))
   conn.commit()
  load_registered_tally_cache()
  invalidate_registered_dashboard_payloads()
  return True
 except Exception as exc:
  app.logger.warning("Immediate dashboard register tally update failed: %s",exc)
  return False

def membership_registered_breakdown():
 """Count the deduplicated database + Kobo electorate by geography.

 The active PostgreSQL master register is authoritative for duplicate National
 IDs.  A Kobo membership row is added only when its National ID is absent from
 the database. Ward is the dashboards' finest electorate filter; excluding
 polling stations keeps national dashboard responses compact.
 """
 # Use the exact same merged and county_main-enriched rows displayed by the
 # voters-register page. The former SQL-only grouping used raw geography and
 # could omit records whose county was recovered from ward/polling station.
 try:
  members,stats=combined_voters_register()
  exact_grouped={}
  for member in members:
   geo=tuple(str(member.get(key) or "").strip() for key in ("county","constituency","ward"))
   exact_grouped[geo]=exact_grouped.get(geo,0)+1
  exact_breakdown=[{"county":geo[0],"constituency":geo[1],"ward":geo[2],"registered_voters":count}
                   for geo,count in exact_grouped.items()]
  exact_breakdown.sort(key=lambda item:tuple(norm_key(item[key]) for key in ("county","constituency","ward")))
  database_records=to_int(stats.get("database_records"))
  csv_records=to_int(stats.get("csv_records"))
  csv_added=to_int(stats.get("csv_added"))
  _REGISTERED_TOTAL_CACHE.update(signature=("exact_combined_register",time.time()),loaded_at=time.monotonic(),
   value=len(members),breakdown=exact_breakdown,database_records=database_records,
   kobo_records=csv_records,overlap_records=max(0,csv_records-csv_added),
   kobo_only_records=csv_added,errors=[])
  save_registered_tally_cache()
  return list(exact_breakdown)
 except Exception as exact_exc:
  app.logger.warning("Exact voters-register dashboard tally unavailable; using legacy fallback: %s",exact_exc)
 source_errors=[]
 grouped={}
 database_ids=set()
 database_records=0
 if master_register.configured():
  try:
   master_rows=[dict(row) for row in master_register.registered_breakdown()]
   for item in master_rows:
    geo=tuple(str(item.get(k) or "").strip() for k in ("county","constituency","ward"))
    count=to_int(item.get("registered_voters"))
    grouped[geo]=grouped.get(geo,0)+count
    database_records+=count
   # Publish PostgreSQL immediately. The Kobo media CSV may take longer to
   # download, but dashboards must never show zero while that merge runs.
   if grouped:
    database_breakdown=[{"county":g[0],"constituency":g[1],"ward":g[2],"registered_voters":n} for g,n in grouped.items()]
    database_breakdown.sort(key=lambda x:tuple(norm_key(x[k]) for k in ("county","constituency","ward")))
    _REGISTERED_TOTAL_CACHE.update(signature=None,loaded_at=0.0,value=database_records,
     breakdown=database_breakdown,database_records=database_records,kobo_records=0,
     overlap_records=0,kobo_only_records=0,errors=["kobo_membership_csv_refreshing"])
    invalidate_registered_dashboard_payloads()
  except Exception as exc:
   app.logger.warning("Master register unavailable for dashboard tally: %s",exc)
   source_errors.append("master_register_unavailable")
 try:
  rows=_load_membership_csv()
 except Exception as exc:
  app.logger.warning("Kobo membership CSV unavailable for dashboard tally: %s",exc)
  source_errors.append("kobo_membership_csv_unavailable")
  rows={}
 if master_register.configured() and database_records:
  try:database_ids=_master_existing_national_ids(rows.keys(),include_inactive=False)
  except Exception as exc:
   app.logger.warning("Master/Kobo overlap query unavailable: %s",exc)
   source_errors.append("master_register_overlap_unavailable")
   rows={}
 elif MASTER_REGISTER_STRICT:
  rows={}
 signature=(bool(master_register.configured()),_MEMBERSHIP_CSV_CACHE.get("loaded_at"))
 for national_id,row in rows.items():
  if national_id in database_ids:continue
  geo=tuple(str(row.get(k) or "").strip() for k in ("county","constituency","ward"))
  grouped[geo]=grouped.get(geo,0)+1
 breakdown=[{"county":g[0],"constituency":g[1],"ward":g[2],"registered_voters":n} for g,n in grouped.items()]
 breakdown.sort(key=lambda x:tuple(norm_key(x[k]) for k in ("county","constituency","ward")))
 # If both live sources fail during a transient Render outage, preserve the
 # last successful combined tally instead of replacing it with zeros.
 if source_errors and not grouped and _REGISTERED_TOTAL_CACHE.get("breakdown"):
  _REGISTERED_TOTAL_CACHE["errors"]=source_errors
  return list(_REGISTERED_TOTAL_CACHE["breakdown"])
 _REGISTERED_TOTAL_CACHE.update(signature=signature,loaded_at=time.monotonic(),
                                value=sum(item["registered_voters"] for item in breakdown),
                                breakdown=breakdown,database_records=database_records,
                                kobo_records=len(rows),overlap_records=len(database_ids),
                                kobo_only_records=max(0,len(rows)-len(database_ids)),
                                errors=source_errors)
 if not source_errors:save_registered_tally_cache()
 return list(breakdown)

def invalidate_registered_dashboard_payloads():
 """Discard result payloads that were created before a register refresh."""
 for name in ("_GOV_DASHBOARD_CACHE","_SEN_DASHBOARD_CACHE","_PRES_DASHBOARD_CACHE",
              "_WOMAN_REP_DASHBOARD_CACHE","_MNA_DASHBOARD_CACHE","_MCA_DASHBOARD_CACHE"):
  cache=globals().get(name)
  if isinstance(cache,dict):cache["payload"]=None;cache["at"]=0.0

def refresh_registered_tallies_background(load_saved=False):
 """Warm combined DB + Kobo dashboard totals without blocking result pages."""
 global _REGISTERED_TOTAL_REFRESH_RUNNING
 with _REGISTERED_TOTAL_REFRESH_LOCK:
  if _REGISTERED_TOTAL_REFRESH_RUNNING:return
  _REGISTERED_TOTAL_REFRESH_RUNNING=True
 def worker():
  global _REGISTERED_TOTAL_REFRESH_RUNNING
  try:
   with app.app_context():
    if load_saved:
     load_registered_tally_cache()
    membership_registered_breakdown()
   # Do not leave an early cold-start payload containing zero registered
   # voters in the per-election caches after the background tally is ready.
   invalidate_registered_dashboard_payloads()
  except Exception as exc:
   app.logger.warning("Combined register background refresh failed: %s",exc)
  finally:
   with _REGISTERED_TOTAL_REFRESH_LOCK:_REGISTERED_TOTAL_REFRESH_RUNNING=False
 threading.Thread(target=worker,name="registered-voter-tally-warmup",daemon=True).start()

def authoritative_registered_total():
 """Return unique active database voters plus Kobo-only members."""
 if not _REGISTERED_TOTAL_CACHE.get("breakdown"):
  refresh_registered_tallies_background()
 return int(_REGISTERED_TOTAL_CACHE.get("value") or 0)

def to_int(v):
 try: return int(float(str(v or "0").replace(",","").strip()))
 except Exception: return 0

def registered_voter_index():
 by_stream={}
 for r in agent_rows():
  key=norm_key(r.get("poll_station_name",""))
  if key: by_stream[key]=to_int(r.get("total_registered_voters",0))
 return by_stream


def polling_register_code_key(value):
 """Normalize full or spreadsheet-scientific polling stream codes."""
 try:
  return f"{float(str(value or '').strip()):.5E}"
 except Exception:
  return ""

def full_polling_station_code(value):
 """Render a polling-station code as full digits, never scientific notation."""
 raw=str(value or "").strip().replace(",","")
 if not raw:return ""
 # Preserve digit-only text exactly, including meaningful leading zeroes.
 if re.fullmatch(r"[0-9]+",raw):return raw
 if re.fullmatch(r"[0-9]+\.0+",raw):return raw.split(".",1)[0]
 if re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)[Ee][+-]?[0-9]+",raw):
  try:
   expanded=format(Decimal(raw),"f")
   if "." in expanded:
    whole,fraction=expanded.split(".",1)
    if not fraction.strip("0"):expanded=whole
   return expanded
  except (InvalidOperation,ValueError):
   pass
 return raw


_REPORT_VOTERS_REGISTER_CACHE={"loaded_at":0.0,"members":[]}
_REPORT_VOTERS_REGISTER_LOCK=threading.Lock()


def report_voters_register_members():
 """Return the same merged voter list displayed by Admin > Voters Register."""
 now=time.monotonic()
 if (_REPORT_VOTERS_REGISTER_CACHE["members"]
     and now-_REPORT_VOTERS_REGISTER_CACHE["loaded_at"]<300):
  return _REPORT_VOTERS_REGISTER_CACHE["members"]
 with _REPORT_VOTERS_REGISTER_LOCK:
  now=time.monotonic()
  if (_REPORT_VOTERS_REGISTER_CACHE["members"]
      and now-_REPORT_VOTERS_REGISTER_CACHE["loaded_at"]<300):
   return _REPORT_VOTERS_REGISTER_CACHE["members"]
  members,_stats=combined_voters_register()
  _REPORT_VOTERS_REGISTER_CACHE.update(loaded_at=now,members=members)
  return members


def registered_voters_for_stream(poll_station_code,stream,poll_station="",county="",constituency="",ward=""):
 """Count unique voters from the generated voters register for one station."""
 # Use the exact same combined PostgreSQL + legacy Kobo register count as the
 # Admin Voters Register page.  The older polling_station_code shortcut could
 # count a wider location (or collide after spreadsheet code conversion), so a
 # station showing 101 voters in the register could incorrectly show 200 in
 # the closing tally report.
 canonical=_enrich_register_geography({
  "county":str(county or "").strip(),
  "constituency":str(constituency or "").strip(),
  "ward":str(ward or "").strip(),
  "polling_station":str(poll_station or "").strip()
 })
 exact_filters={key:str(canonical.get(key) or "").strip() for key in
                ("county","constituency","ward","polling_station")}
 if exact_filters["polling_station"]:
  try:
   count,_stats=authoritative_voters_register_count(exact_filters)
   return int(count)
  except Exception as exc:
   app.logger.warning("Authoritative station register count failed; using merged-row fallback: %s",exc)
 # Resolve both the machine key and display label so register rows match either.
 station_aliases={station_key(poll_station)}
 stream_station=re.sub(r"(?:[_\s-]+stream[_\s-]*\d+)\s*$","",str(stream or ""),flags=re.I)
 station_aliases.add(station_key(stream_station))
 target_code=polling_register_code_key(poll_station_code)
 for row in hierarchy_rows():
  if row.get("list_name")!="poll_station":continue
  row_code=polling_register_code_key(row.get("poll_station_code"))
  row_aliases={station_key(row.get("name")),station_key(row.get("label"))}
  if (target_code and row_code==target_code) or (station_aliases & row_aliases):
   station_aliases.update(row_aliases)
 station_aliases.discard("")

 target_geo={
  "county":station_key(county),"constituency":station_key(constituency),"ward":station_key(ward)
 }
 matched=set()
 for member in report_voters_register_members():
  if station_key(member.get("polling_station")) not in station_aliases:
   continue
  # Geographic checks prevent identically named stations in different areas
  # from being combined. Blank legacy register fields remain matchable by station.
  if any(target_geo[key] and station_key(member.get(key))
         and target_geo[key]!=station_key(member.get(key)) for key in target_geo):
   continue
  member_id=re.sub(r"\D","",str(member.get("member_id") or ""))
  if member_id:matched.add(member_id)
 return len(matched)

def hierarchy_rows():
 rows=[]
 try:
  with open(managed_data_file(COUNTY_MAIN), encoding="utf-8-sig", errors="replace", newline="") as f:
   rows=list(csv.DictReader(f))
 except Exception:
  pass
 return rows

# V22.73: build the county hierarchy once per Gunicorn worker and serve only
# the selected branch. This avoids sending all 46,000+ stream rows to the
# browser just to populate the first County dropdown.
_HIERARCHY_CACHE = None
_HIERARCHY_LOCK = threading.Lock()
_REGISTER_GEO_INDEX = None
_TERMINAL_ASSIGNMENTS_CACHE = None

def _hierarchy_cache():
 global _HIERARCHY_CACHE
 if _HIERARCHY_CACHE is not None:
  return _HIERARCHY_CACHE
 with _HIERARCHY_LOCK:
  if _HIERARCHY_CACHE is not None:
   return _HIERARCHY_CACHE
  rows=hierarchy_rows()
  counties=[]
  constituencies={}
  wards={}
  stations={}
  streams={}
  for r in rows:
   kind=(r.get("list_name") or "").strip()
   name=(r.get("name") or "").strip()
   if not name:
    continue
   item={"name":name,"label":(r.get("label") or name).strip()}
   if kind=="county":
    counties.append(item)
   elif kind=="constituency":
    key=norm_key(r.get("county_key",""))
    item["county_key"]=r.get("county_key","")
    constituencies.setdefault(key,[]).append(item)
   elif kind=="ward":
    key=norm_key(r.get("constituency_key",""))
    item["constituency_key"]=r.get("constituency_key","")
    wards.setdefault(key,[]).append(item)
   elif kind=="poll_station":
    key=norm_key(r.get("ward_key",""))
    item["ward_key"]=r.get("ward_key","")
    item["poll_station_code"]=r.get("poll_station_code","")
    stations.setdefault(key,[]).append(item)
   elif kind=="poll_station_stream":
    key=norm_key(r.get("poll_station_key",""))
    item["poll_station_key"]=r.get("poll_station_key","")
    streams.setdefault(key,[]).append(item)
  _HIERARCHY_CACHE={
   "counties":counties,
   "constituencies":constituencies,
   "wards":wards,
   "poll_stations":stations,
   "streams":streams,
  }
 return _HIERARCHY_CACHE

def hierarchy_payload():
 # Kept for backward compatibility with any older client that still requests
 # the complete hierarchy. The new stream-control page does not use it.
 h=_hierarchy_cache()
 return {
  "counties":h["counties"],
  "constituencies":[x for rows in h["constituencies"].values() for x in rows],
  "wards":[x for rows in h["wards"].values() for x in rows],
  "poll_stations":[x for rows in h["poll_stations"].values() for x in rows],
  "streams":[x for rows in h["streams"].values() for x in rows],
 }

@app.get("/api/hierarchy")
def api_hierarchy():
 h=_hierarchy_cache()
 level=(request.args.get("level") or "").strip().lower()
 parent=norm_key(request.args.get("parent") or "")
 if level=="counties":
  payload={"rows":h["counties"]}
 elif level=="constituencies":
  payload={"rows":h["constituencies"].get(parent,[])}
 elif level=="wards":
  payload={"rows":h["wards"].get(parent,[])}
 elif level in ("stations","poll_stations"):
  payload={"rows":h["poll_stations"].get(parent,[])}
 elif level=="streams":
  payload={"rows":h["streams"].get(parent,[])}
 else:
  payload=hierarchy_payload()
 resp=jsonify(payload)
 # county_main.csv changes only when a new build is deployed, so browser/proxy
 # caching is safe and makes repeated navigation virtually instant.
 resp.headers["Cache-Control"]="public, max-age=3600"
 return resp


def kobo_headers():
 return {"Authorization": f"Token {KOBO_API_TOKEN}"}

AGENT_FIELD_ALIASES={
 "national_id":["agent_id_no","agent_national_id","national_id_no","national_id","id_number","national_id_number"],
 "phone":["agent_phone_no","agent_phone","phone_no","phone_number","mobile_no","mobile_number"],
 "full_name":["agent_name","agent_full_name","full_name","member_name","name","name_in_full"],
 "gender":["agent_gender","gender","sex"],"dob":["agent_dob","dob","date_of_birth","birth_date"],
 "membership_no":["agent_membership_no","agent_odm_membership_no","odm_membership_no","odm_membership_number","odm_registration_number","membership_no","membership_number","registration_no"],
 "county":["agent_county","county_name","county","selected_county"],
 "constituency":["agent_constituency","constituency_name","constituency","selected_constituency"],
 "ward":["agent_ward","ward_name","ward","selected_ward"],
 "poll_station":["agent_poll_station","agent_polling_station","polling_station_name","poll_station_name","polling_station","poll_station","selected_poll_station1"],
 "poll_station_code":["agent_poll_station_code","agent_polling_station_code","poll_station_code","polling_station_code","station_code"],
}

def _agent_field_key(value):
 """Normalize Kobo names and human labels for safe semantic matching."""
 return re.sub(r"[^a-z0-9]+","_",str(value or "").strip().lower()).strip("_")

def _agent_label_values(value):
 if isinstance(value,dict):
  return [text for item in value.values() for text in _agent_label_values(item)]
 if isinstance(value,list):
  return [text for item in value for text in _agent_label_values(item)]
 return [str(value)] if value not in (None,"") else []

def agent_form_field_map(force=False):
 """Resolve actual grouped Kobo field paths from the deployed agent form."""
 now=time.time(); cached=_AGENTS_FORM_CACHE.get("field_map") or {}
 if cached and not force and now-float(_AGENTS_FORM_CACHE.get("loaded_at") or 0)<AGENTS_FORM_CACHE_SECONDS:
  return dict(cached)
 if not AGENTS_ASSET_UID or not KOBO_API_TOKEN:
  raise RuntimeError("AGENTS_ASSET_UID and KOBO_API_TOKEN must be configured.")
 response=requests.get(f"{KOBO_BASE_URL}/api/v2/assets/{AGENTS_ASSET_UID}/",headers=kobo_headers(),timeout=(5,25))
 response.raise_for_status(); asset=response.json(); survey=((asset.get("content") or {}).get("survey") or [])
 by_name={}
 for item in survey:
  if not isinstance(item,dict): continue
  question_type=str(item.get("type") or "").lower().replace(" ","_")
  if question_type in ("begin_group","end_group","begin_repeat","end_repeat"):
   continue
  name=str(item.get("name") or "").strip()
  if not name: continue
  path=str(item.get("$xpath") or item.get("xpath") or name).strip().strip("/")
  candidates=[name,path.rsplit("/",1)[-1]]
  candidates.extend(_agent_label_values(item.get("label")))
  candidates.extend(_agent_label_values(item.get("hint")))
  for candidate in candidates:
   key=_agent_field_key(candidate)
   if key:by_name.setdefault(key,path)
 result={}
 for logical,aliases in AGENT_FIELD_ALIASES.items():
  for alias in aliases:
   key=_agent_field_key(alias)
   if key in by_name:
    result[logical]=by_name[key];break
 deployment={
  "identifier":str(asset.get("deployment__identifier") or "").strip(),
  "uuid":str(asset.get("deployment__uuid") or "").strip(),
  "version":str(asset.get("version_id") or asset.get("version") or "").strip(),
 }
 _AGENTS_FORM_CACHE.update(loaded_at=now,field_map=dict(result),deployment=deployment);return result

def agent_member_values(row):
 first=str(row.get("first_name") or "").strip();middle=str(row.get("middle_name") or "").strip();surname=str(row.get("surname") or "").strip()
 full_name=" ".join(x for x in (first,middle,surname) if x).strip() or str(
  row.get("full_name") or row.get("name_in_full") or row.get("member_name") or "").strip()
 return {"national_id":clean_national_id(row.get("national_id_no")),"phone":clean_phone(row.get("phone_no")),
  "full_name":full_name,"gender":str(row.get("gender") or "").strip(),
  "dob":str(row.get("dob") or "").strip(),"membership_no":str(row.get("odm_membership_no") or "").strip(),
  "county":str(row.get("county") or "").strip(),"constituency":str(row.get("constituency") or "").strip(),
  "ward":str(row.get("ward") or "").strip(),"poll_station":str(row.get("poll_station") or "").strip(),
  "poll_station_code":str(row.get("poll_station_code") or "").strip()}

def existing_agent_submission(national_id,field_map):
 path=field_map["national_id"]
 response=requests.get(f"{KOBO_BASE_URL}/api/v2/assets/{AGENTS_ASSET_UID}/data/",headers=kobo_headers(),params={"query":json.dumps({path:national_id}),"limit":1},timeout=(5,25))
 response.raise_for_status();payload=response.json();rows=payload.get("results",payload if isinstance(payload,list) else [])
 return rows[0] if rows else None

def submit_agent_to_kobo(values,field_map):
 """Create a Kobo response through OpenRosa (API v2 data is read-only)."""
 required=[key for key,value in values.items() if value not in (None,"")]
 missing=[key.replace("_"," ") for key in required if key not in field_map]
 if missing:
  raise RuntimeError("These fields could not be matched to the deployed Kobo Agents form: "+", ".join(missing)+". Check the question names or labels in that form.")
 deployment=_AGENTS_FORM_CACHE.get("deployment") or {}
 identifier=str(deployment.get("identifier") or "").strip()
 root_name=AGENTS_ASSET_UID
 if identifier:
  candidate=urlparse(identifier).path.rstrip("/").rsplit("/",1)[-1]
  if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*",candidate or ""):
   root_name=candidate
 root=ET.Element(root_name,{"id":root_name})
 version=str(deployment.get("version") or "").strip()
 if version:root.set("version",version)

 def add_value(path,value):
  parts=[p for p in str(path or "").strip("/").split("/") if p]
  if parts and parts[0] in ("data",root_name,AGENTS_ASSET_UID):parts=parts[1:]
  if not parts:return
  node=root
  for part in parts:
   if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*",part):
    raise RuntimeError(f"Kobo form contains an unsupported XML field name: {part}")
   child=node.find(part)
   node=child if child is not None else ET.SubElement(node,part)
  node.text=str(value)

 for key,value in values.items():
  if value not in (None,"") and key in field_map:add_value(field_map[key],value)
 formhub=ET.SubElement(root,"formhub")
 ET.SubElement(formhub,"uuid").text=str(deployment.get("uuid") or AGENTS_ASSET_UID)
 if version:add_value("__version__",version)
 instance_id="uuid:"+str(uuid.uuid4())
 meta=ET.SubElement(root,"meta");ET.SubElement(meta,"instanceID").text=instance_id
 xml_body=ET.tostring(root,encoding="utf-8",xml_declaration=True)

 submission_url=KOBO_OPENROSA_SUBMISSION_URL
 if not submission_url:
  parsed=urlparse(identifier)
  if parsed.scheme and parsed.netloc:
   submission_url=f"{parsed.scheme}://{parsed.netloc}/submission"
  else:
   parsed=urlparse(KOBO_BASE_URL)
   host=parsed.netloc
   if host.startswith("kf."):host="kc."+host[3:]
   elif host.startswith("kf-"):host="kc-"+host[3:]
   submission_url=f"{parsed.scheme or 'https'}://{host}/submission"
 # Kobo removed every /api/v1 endpoint in 2026. Transparently repair an old
 # Render override so deployments do not keep receiving HTTP 410 responses.
 submission_url=re.sub(r"/api/v1/submissions/?$","/submission",submission_url.rstrip("/"))
 # Do not send Accept: application/xml here. Kobo's current /submission view
 # does not negotiate that media type and returns HTTP 406 before reading XML.
 headers={**kobo_headers(),"X-OpenRosa-Version":"1.0"}
 response=requests.post(submission_url,headers=headers,files={"xml_submission_file":("submission.xml",xml_body,"text/xml")},timeout=(10,60))
 if not response.ok:
  detail=(response.text or response.reason or "Kobo rejected the submission").strip()
  raise RuntimeError(f"Kobo rejected the agent application ({response.status_code}): {detail[:700]}")
 return {"id":instance_id}

def field(row,*names):
 for n in names:
  v=row.get(n)
  if v not in (None,""):
   return str(v).strip()
 return ""

def station_key(v):
 return re.sub(r"[^a-z0-9]+","_",str(v or "").strip().lower()).strip("_")

def _lookup_member_kobo(national_id):
 if not MEMBERSHIP_ASSET_UID or not KOBO_API_TOKEN:
  raise RuntimeError("ODM membership connection is not configured.")
 url=f"{KOBO_BASE_URL}/api/v2/assets/{MEMBERSHIP_ASSET_UID}/data/"
 q={"basics/national_id_no":str(national_id)}
 r=requests.get(url,headers=kobo_headers(),params={"query":json.dumps(q)},timeout=25)
 r.raise_for_status()
 data=r.json()
 rows=data.get("results",data if isinstance(data,list) else [])
 if not rows:
  return None
 # Most recent matching submission if duplicates exist.
 rows=sorted(rows,key=lambda x:x.get("_id",0),reverse=True)
 return rows[0]

def _lookup_member_kobo_by_serial(serial_no):
 if not MEMBERSHIP_ASSET_UID or not KOBO_API_TOKEN:
  raise RuntimeError("ODM membership connection is not configured.")
 url=f"{KOBO_BASE_URL}/api/v2/assets/{MEMBERSHIP_ASSET_UID}/data/"
 q={MEMBERSHIP_SERIAL_FIELD:str(serial_no).strip()}
 r=requests.get(url,headers=kobo_headers(),params={"query":json.dumps(q)},timeout=25)
 r.raise_for_status()
 data=r.json();rows=data.get("results",data if isinstance(data,list) else [])
 if not rows:return None
 rows=sorted(rows,key=lambda x:x.get("_id",0),reverse=True)
 return rows[0]

def _kobo_media_files():
 results=[]
 url=f"{KOBO_BASE_URL}/api/v2/assets/{MEMBERSHIP_ASSET_UID}/files/"
 while url:
  r=requests.get(url,headers=kobo_headers(),timeout=30)
  r.raise_for_status()
  payload=r.json()
  results.extend(payload.get("results",[]))
  url=payload.get("next")
 return results

def _load_membership_csv():
 now=time.time()
 if _MEMBERSHIP_CSV_CACHE["rows"] and now-_MEMBERSHIP_CSV_CACHE["loaded_at"]<MEMBERSHIP_CSV_CACHE_SECONDS:
  return _MEMBERSHIP_CSV_CACHE["rows"]
 with _MEMBERSHIP_CSV_LOAD_LOCK:
  # Double-check after waiting so only one dashboard request downloads and
  # parses the Kobo CSV. Parallel cold-start loads were the principal source of
  # memory spikes and 502 responses on Render.
  now=time.time()
  if _MEMBERSHIP_CSV_CACHE["rows"] and now-_MEMBERSHIP_CSV_CACHE["loaded_at"]<MEMBERSHIP_CSV_CACHE_SECONDS:
   return _MEMBERSHIP_CSV_CACHE["rows"]
  return _load_membership_csv_uncached(now)

def _load_membership_csv_uncached(now):
 content=None
 media={}
 media_error=None
 if MEMBERSHIP_ASSET_UID and KOBO_API_TOKEN:
  try:
   for item in _kobo_media_files():
    filename=str((item.get("metadata") or {}).get("filename") or "").strip()
    if filename:
     media[filename.replace("\\","/").split("/")[-1].lower()]=item
   csv_item=media.get(MEMBERSHIP_CSV_FILENAME.lower())
   if csv_item and csv_item.get("content"):
    r=requests.get(csv_item["content"],headers=kobo_headers(),timeout=60)
    r.raise_for_status()
    content=r.content
  except Exception as exc:
   media_error=exc
 if content is None:
  local_path=os.path.join(app.root_path,MEMBERSHIP_CSV_FILENAME)
  if os.path.isfile(local_path):
   with open(local_path,"rb") as source:
    content=source.read()
  elif media_error:
   raise RuntimeError(f"Unable to load {MEMBERSHIP_CSV_FILENAME} from Kobo media: {media_error}")
  else:
   return {}
 rows={};serial_rows={}
 for raw in csv.DictReader(StringIO(content.decode("utf-8-sig",errors="replace"))):
  row={str(k or "").strip():("" if v is None else str(v).strip()) for k,v in raw.items()}
  national_id=re.sub(r"\D","",row.get("national_id_no",""))
  if national_id:
   rows[national_id]=row
  serial_no=str(row.get("serial_no") or row.get("serial_number") or row.get("serial") or "").strip()
  if serial_no:serial_rows[serial_no.casefold()]=row
 _MEMBERSHIP_CSV_CACHE.update(loaded_at=now,rows=rows,serial_rows=serial_rows,media=media)
 return rows

def _membership_csv_row(national_id):
 row=_load_membership_csv().get(re.sub(r"\D","",str(national_id or "")))
 if not row:
  return None
 return {
  "_id":"membership-csv:"+row.get("national_id_no",""),
  "_membership_source":MEMBERSHIP_CSV_FILENAME,
 "basics/national_id_no":row.get("national_id_no",""),
  MEMBERSHIP_SERIAL_FIELD:row.get("serial_no") or row.get("serial_number") or row.get("serial",""),
  "members_particulars/first_name":row.get("first_name",""),
  "members_particulars/other_names":row.get("middle_name",""),
  "members_particulars/surname":row.get("surname",""),
  "members_particulars/odm_membership_no":row.get("odm_membership_no",""),
  "electorals_units/selected_poll_station1":row.get("poll_station",""),
  "electorals_units/poll_station_label":row.get("poll_station",""),
  "basics/id_photo":row.get("member_id_photo",""),
  "basics/passport_photo":row.get("member_passport_photo",""),
 }

def _master_member_submission(row):
 if not row:return None
 return {
  "_id":"master-register:"+str(row.get("national_id") or ""),
  "_membership_source":"PostgreSQL master register",
  "basics/national_id_no":row.get("national_id") or "",
  MEMBERSHIP_SERIAL_FIELD:row.get("serial_no") or "",
  "members_particulars/first_name":row.get("first_name") or "",
  "members_particulars/other_names":row.get("middle_name") or "",
  "members_particulars/surname":row.get("surname") or "",
  "stored_particulars_confirmed/full_name":row.get("full_name") or "",
  "members_particulars/odm_membership_no":row.get("party_membership_number") or "",
  "basics/phone_no":row.get("phone") or "",
  "basics/gender":row.get("gender") or "",
  "basics/dob":row.get("date_of_birth") or "",
  "electorals_units/county":row.get("county") or "",
  "electorals_units/constituency":row.get("constituency") or "",
  "electorals_units/ward":row.get("ward") or "",
  "electorals_units/selected_poll_station1":row.get("polling_station") or "",
  "electorals_units/poll_station_label":row.get("polling_station") or "",
  "electorals_units/selected_poll_station1_code":row.get("polling_station_code") or "",
  "basics/id_photo":row.get("id_photo_ref") or "",
  "basics/passport_photo":row.get("passport_photo_ref") or "",
 }

def _master_member_csv_shape(row):
 if not row:return None
 return {
  "national_id_no":row.get("national_id") or "","serial_no":row.get("serial_no") or "",
  "odm_membership_no":row.get("party_membership_number") or "",
  "first_name":row.get("first_name") or "","middle_name":row.get("middle_name") or "",
  "surname":row.get("surname") or "","full_name":row.get("full_name") or "",
  "phone_no":row.get("phone") or "","gender":row.get("gender") or "","dob":row.get("date_of_birth") or "",
  "county":row.get("county") or "","constituency":row.get("constituency") or "","ward":row.get("ward") or "",
  "poll_station":row.get("polling_station") or "","poll_station_code":row.get("polling_station_code") or "",
  "member_id_photo":row.get("id_photo_ref") or "","member_passport_photo":row.get("passport_photo_ref") or "",
 }

def membership_source_row(national_id):
 if master_register.configured():
  row=_master_member_csv_shape(master_register.lookup_by_national_id(national_id))
  if row or MASTER_REGISTER_STRICT:return row
 return _load_membership_csv().get(clean_national_id(national_id))

def lookup_member(national_id):
 """Prefer the PostgreSQL master register, with rollout fallbacks."""
 if master_register.configured():
  row=master_register.lookup_by_national_id(national_id)
  if row:return _master_member_submission(row)
  if MASTER_REGISTER_STRICT:return None
 live_error=None
 try:
  row=_lookup_member_kobo(national_id)
  if row:
   return row
 except Exception as exc:
  live_error=exc
 row=_membership_csv_row(national_id)
 if row:
  return row
 if live_error:
  raise live_error
 return None

def lookup_member_by_serial(serial_no):
 """Resolve a public serial number while keeping National ID as the audit key."""
 if master_register.configured():
  row=master_register.lookup_by_serial(serial_no)
  if row:return _master_member_submission(row)
  if MASTER_REGISTER_STRICT:return None
 live_error=None
 try:
  row=_lookup_member_kobo_by_serial(serial_no)
  if row:return row
 except Exception as exc:live_error=exc
 _load_membership_csv()
 csv_row=_MEMBERSHIP_CSV_CACHE.get("serial_rows",{}).get(str(serial_no or "").strip().casefold())
 if csv_row:
  return _membership_csv_row(csv_row.get("national_id_no",""))
 if live_error:raise live_error
 return None

def lookup_member_for_verification(reference):
 """Accept the membership serial number or National ID at voter verification.

 Serial remains the preferred public lookup. A National ID fallback is needed
 for newly approved master-register members and for members who have not yet
 received or retained their generated serial number.
 """
 value=str(reference or "").strip()
 if master_register.configured():
  row=master_register.lookup_by_serial(value)
  if row:return _master_member_submission(row)
  national_id=clean_national_id(value)
  if national_id:
   row=master_register.lookup_by_national_id(national_id)
   if row:return _master_member_submission(row)
  if MASTER_REGISTER_STRICT:return None
 row=lookup_member_by_serial(value)
 if row:return row
 national_id=clean_national_id(value)
 if national_id:
  return lookup_member(national_id)
 return None

def member_view(row):
 first=field(row,"members_particulars/first_name","members_particulars/first_name1")
 other=field(row,"members_particulars/other_names","members_particulars/other_names1")
 surname=field(row,"members_particulars/surname","members_particulars/surname1")
 full=" ".join(x for x in (first,other,surname) if x).strip()
 return {
  "submission_id":row.get("_id"),
  "national_id":field(row,"basics/national_id_no"),
  "serial_no":field(row,MEMBERSHIP_SERIAL_FIELD,"serial_no","serial_number","serial"),
  "full_name":full or field(row,"stored_particulars_confirmed/full_name"),
  "membership_no":field(row,"members_particulars/odm_membership_no","stored_particulars_confirmed/odm_membership_no_confirmed"),
  "polling_station_key":field(
    row,
    "electorals_units/selected_poll_station1",
    "particulars_confirmation/selected_poll_station1_confirmation",
    "stored_particulars_confirmed/selected_poll_station1_calculation",
    "stored_particulars_confirmed/selected_poll_station1_confirmed"
  ),
  "polling_station_label":field(
    row,
    "electorals_units/poll_station_label",
    "electorals_units/selected_poll_station1"
  ),
  "id_photo_name":field(row,"basics/id_photo"),
  "passport_photo_name":field(row,"basics/passport_photo"),
 }

def submission_detail(submission_id):
 url=f"{KOBO_BASE_URL}/api/v2/assets/{MEMBERSHIP_ASSET_UID}/data/{submission_id}/"
 r=requests.get(url,headers=kobo_headers(),timeout=25)
 r.raise_for_status()
 return r.json()

def attachment_url(row,kind):
 field_name="basics/id_photo" if kind=="id" else "basics/passport_photo"
 wanted=field(row,field_name)
 atts=row.get("_attachments") or []
 # Prefer exact question xpath/field match.
 for a in atts:
  xpath=str(a.get("question_xpath") or a.get("question_name") or "")
  if field_name in xpath:
   return a.get("download_url") or a.get("url")
 # Fall back to matching stored filename.
 if wanted:
  for a in atts:
   fn=str(a.get("filename") or "")
   if fn==wanted or fn.endswith("/"+wanted):
    return a.get("download_url") or a.get("url")
 return None

def previous_vote(voter_id):
 c=con()
 try:
  row=c.execute("SELECT poll_station, stream FROM demo_votes WHERE voter_session=? LIMIT 1",(voter_id,)).fetchone()
 finally:
  c.close()
 if row or not DATABASE_URL:
  return row
 try:
  status=serial_lookup_voted_status(clean_national_id(voter_id))
 except Exception:
  app.logger.warning("Previous vote status could not be checked before ballot entry",exc_info=True)
  return None
 if status:
  return {"poll_station":status.get("voted_at_station"),"stream":""}
 return None


def today_iso(): return kenya_now().date().isoformat()

def stream_session(poll_station,stream,session_date=None):
 session_date=session_date or today_iso()
 c=con(); row=c.execute("SELECT * FROM stream_sessions WHERE session_date=? AND poll_station=? AND stream=?",
 (session_date,poll_station,stream)).fetchone(); c.close(); return row

def recover_local_stream_session(lock, central=None):
 """Rebuild an ephemeral SQLite stream row from its central PostgreSQL lock.

 Render deployments can replace the local filesystem while the signed browser
 cookie and authoritative central lock correctly survive. Closing must remain
 available in that situation, especially when votes already exist.
 """
 if not lock or not DATABASE_URL:return None
 session_date=str(lock.get("session_date") or today_iso())
 station=str(lock.get("poll_station") or "").strip();stream=str(lock.get("stream") or "").strip()
 if not station or not stream:return None
 if central is None:
  central=global_lock_row(session_date,station,stream)
 if not central:return None
 opened_at=str(central.get("locked_at") or kenya_now().isoformat(timespec="seconds"))
 closed_at=central.get("closed_at") or None
 try:
  precast=authoritative_precast_voter_count(
   {**dict(central),"poll_station":station,"stream":stream},opened_at)
 except Exception as exc:
  app.logger.warning("Recovered opening pre-cast count unavailable for %s / %s: %s",station,stream,exc)
  precast=0
 c=con()
 try:
  c.execute("""INSERT OR IGNORE INTO stream_sessions(
   session_date,county,constituency,ward,poll_station,stream,poll_station_code,
   opened_at,closed_at,opening_zero_votes,opening_precast_voters)
   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",(
    session_date,central.get("county") or lock.get("county") or "",
    central.get("constituency") or lock.get("constituency") or "",
    central.get("ward") or lock.get("ward") or "",station,stream,
    central.get("poll_station_code") or lock.get("poll_station_code") or "",
    opened_at,closed_at,1 if precast==0 else 0,precast))
  c.commit()
 finally:
  c.close()
 recovered=stream_session(station,stream,session_date)
 if recovered:
  app.logger.warning("Recovered local stream session from central lock for %s / %s",station,stream)
 return recovered

def sync_local_stream_session(lock):
 """Mirror the central open/closed state into this Render worker's SQLite."""
 if not lock or not DATABASE_URL:return None,False
 session_date=str(lock.get("session_date") or today_iso())
 station=str(lock.get("poll_station") or "").strip();stream=str(lock.get("stream") or "").strip()
 if not station or not stream:return None,False
 central=global_lock_row(session_date,station,stream)
 if not central:return stream_session(station,stream,session_date),False
 row=stream_session(station,stream,session_date)
 if not row:
  return recover_local_stream_session(lock),True
 central_closed=str(central.get("closed_at") or "")
 local_closed=str(row["closed_at"] or "")
 if bool(central_closed)==bool(local_closed):return row,False
 c=con()
 try:
  c.execute("UPDATE stream_sessions SET closed_at=? WHERE id=?",(central_closed or None,row["id"]))
  c.commit()
 finally:c.close()
 return stream_session(station,stream,session_date),True

def time_status(ts,expected):
 if not ts or not expected: return None
 try: return datetime.fromisoformat(ts).strftime("%H:%M")==expected
 except Exception: return None

def opening_time_check(ts,expected):
 """Describe exactly how early or late a stream opened."""
 if not ts or not expected:return "SCHEDULE NOT CONFIGURED"
 try:
  actual=datetime.fromisoformat(str(ts))
  actual=actual.astimezone(KENYA_TZ) if actual.tzinfo else actual.replace(tzinfo=KENYA_TZ)
  parts=[int(part) for part in str(expected).strip().split(":")]
  hour,minute=parts[0],parts[1]
  second=parts[2] if len(parts)>2 else 0
  scheduled=actual.replace(hour=hour,minute=minute,second=second,microsecond=0)
  difference=int(round((actual-scheduled).total_seconds()))
 except Exception:
  return "OPENING TIME DIFFERENCE UNAVAILABLE"
 if difference==0:return "ON SCHEDULE — NO TIME DIFFERENCE"
 remaining=abs(difference)
 hours,remaining=divmod(remaining,3600)
 minutes,seconds=divmod(remaining,60)
 units=[]
 if hours:units.append(f"{hours} HOUR"+("S" if hours!=1 else ""))
 if minutes:units.append(f"{minutes} MINUTE"+("S" if minutes!=1 else ""))
 if seconds or not units:units.append(f"{seconds} SECOND"+("S" if seconds!=1 else ""))
 direction="LATE" if difference>0 else "EARLY"
 return direction+" BY "+", ".join(units)


def closed_stream_cookie():
 raw=request.cookies.get(TERMINAL_CLOSED_COOKIE,"")
 if not raw:
  return None
 try:
  data=terminal_serializer().loads(raw)
 except BadSignature:
  return None
 if not isinstance(data,dict):
  return None
 if not data.get("session_date") or not data.get("poll_station") or not data.get("stream"):
  return None
 return data

def terminal_active_after_reset(lock=None):
 if not lock:
  lock=terminal_lock()
 if not lock:
  return False
 raw=request.cookies.get(TERMINAL_ACTIVE_COOKIE,"")
 if not raw:
  return False
 try:
  active=terminal_serializer().loads(raw)
 except BadSignature:
  return False
 if not isinstance(active,dict):
  return False
 return all(
  str(active.get(k,""))==str(lock.get(k,""))
  for k in ("session_date","poll_station","stream")
 )

def locked_stream_vote_count(lock):
 if not lock:
  return 0
 c=con()
 n=c.execute(
  "SELECT COUNT(*) n FROM demo_votes WHERE poll_station=? AND stream=?",
  (lock.get("poll_station",""),lock.get("stream",""))
 ).fetchone()["n"]
 c.close()
 return n

def stream_distinct_voter_count(ref, issued=None):
 # A completed simulated ballot writes one row per election. Count distinct
 # voter sessions so a stream with zero actual participants cannot produce
 # or deposit an empty tally PDF.
 if not ref:
  return 0
 station=str(ref.get("poll_station","") or "")
 stream=str(ref.get("stream","") or "")
 if not station or not stream:
  return 0
 local_count=0
 c=con()
 try:
  row=c.execute(
   "SELECT COUNT(DISTINCT voter_session) n FROM demo_votes WHERE poll_station=? AND stream=?",
   (station,stream)
  ).fetchone()
  local_count=int(row["n"] or 0) if row else 0
 finally:
  c.close()
 # Reopened streams can outlive a Render worker or its ephemeral SQLite file.
 # Every completed ballot is also stored atomically in PostgreSQL as one event
 # per election category. The largest category count is therefore the number
 # of completed voter sessions, including SKIP selections.
 central_count=0
 if DATABASE_URL:
  try:
   _votes,participation_rows=central_stream_tally_rows(ref)
   central_count=max((int(r.get("participation") or 0) for r in participation_rows),default=0)
  except MixedVotingMethods:
   raise
  except Exception as exc:
   app.logger.warning("Could not read preserved central votes for %s / %s: %s",station,stream,exc)
 paper_count=paper_stream_participant_count(ref)
 if issued is None:
  issued=stream_ballots_issued([ref])[0]
 return max(local_count,central_count,paper_count,issued or 0)

def stream_ballots_issued(streams):
 """Read anonymous issuance counts for closed streams in one database round trip."""
 counts=[None]*len(streams)
 if not DATABASE_URL:
  return counts
 lookups=[]
 for index,ref in enumerate(streams):
  if not all(ref.get(key) for key in ("poll_station","stream","session_date","closed_at")):
   continue
  try:
   closed_at=datetime.fromisoformat(str(ref["closed_at"]).replace("Z","+00:00"))
  except ValueError:
   continue
  if closed_at.tzinfo is None:
   closed_at=closed_at.replace(tzinfo=kenya_now().tzinfo)
  lookups.append(dict(
   position=index,session_date=str(ref["session_date"]),closed_at=closed_at.isoformat(),
   county=ref.get("county") or "",constituency=ref.get("constituency") or "",
   ward=ref.get("ward") or "",poll_station=ref["poll_station"],stream=ref["stream"]
  ))
 if not lookups:
  return counts
 try:
  with repository_db() as conn, conn.cursor() as cur:
   cur.execute("""WITH requested AS (
      SELECT * FROM jsonb_to_recordset(%s::jsonb) AS r(
       position INTEGER,session_date TEXT,closed_at TIMESTAMPTZ,
       county TEXT,constituency TEXT,ward TEXT,poll_station TEXT,stream TEXT)
    ), claims AS (
      SELECT DISTINCT ON (a.national_id) a.national_id,a.consumed_at,
       regexp_replace(lower(a.consumed_station),'[^a-z0-9]+','','g') AS station_key,
       regexp_replace(lower(a.consumed_stream),'[^a-z0-9]+','','g') AS stream_key,
       UPPER(COALESCE(v.verified_by,''))='PAPER_BALLOT' AS is_paper
      FROM voter_admission_approvals a
      LEFT JOIN voter_status v ON v.election_id=a.election_id AND v.national_id=a.national_id
      WHERE a.election_id=%s AND a.consumed_at IS NOT NULL
      ORDER BY a.national_id,a.consumed_at DESC
    )
    SELECT r.position,
      COUNT(c.national_id) FILTER (WHERE NOT c.is_paper)
      + GREATEST(COUNT(c.national_id) FILTER (WHERE c.is_paper),
                 COALESCE(p.paper_voter_count,0)) AS issued
    FROM requested r
    LEFT JOIN simulation_paper_tally_submissions p
      USING (session_date,county,constituency,ward,poll_station,stream)
    LEFT JOIN claims c ON c.consumed_at<=r.closed_at
      AND c.station_key=regexp_replace(lower(r.poll_station),'[^a-z0-9]+','','g')
      AND c.stream_key=regexp_replace(lower(r.stream),'[^a-z0-9]+','','g')
    GROUP BY r.position,p.paper_voter_count""",(json.dumps(lookups),ELECTION_ID))
   for row in cur.fetchall():
    counts[row["position"]]=int(row["issued"])
 except Exception:
  app.logger.exception("Could not read ballots issued for closed streams")
 return counts


def paper_stream_participant_count(ref):
 """Largest category total in the locked paper-tally submission."""
 if not DATABASE_URL or not ref:return 0
 try:
  init_repository_db()
  with repository_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""SELECT COALESCE(MAX(category_total),0) AS voters FROM (
      SELECT election,SUM(paper_votes) AS category_total
      FROM simulation_paper_vote_tallies
      WHERE session_date=%s AND county=%s AND constituency=%s AND ward=%s
        AND poll_station=%s AND stream=%s GROUP BY election
    ) totals""",(ref.get("session_date") or today_iso(),ref.get("county") or "",
      ref.get("constituency") or "",ref.get("ward") or "",ref.get("poll_station") or "",ref.get("stream") or ""))
    row=cur.fetchone();return int((row or {}).get("voters") or 0)
 except Exception as exc:
  app.logger.warning("Paper participant count unavailable: %s",exc)
  return 0

def authoritative_paper_voter_count(ref):
 """Count distinct paper-method voters for exactly this station and stream."""
 if not DATABASE_URL or not ref:
  raise RuntimeError("The shared voter database is not configured.")
 station=str(ref.get("poll_station") or "").strip()
 stream=str(ref.get("stream") or "").strip()
 if not station or not stream:
  raise RuntimeError("The polling station or stream assignment is missing.")
 init_voter_access_db()
 station_normalized=re.sub(r"[^a-z0-9]+","",station.lower())
 stream_normalized=re.sub(r"[^a-z0-9]+","",stream.lower())
 # V14.34 stores the real stream. For paper choices made by an older
 # verification build, recover the stream from the approving terminal ID.
 legacy_verifier_ids=[]
 for agent in agent_rows():
  assigned=re.sub(r"[^a-z0-9]+","",str(agent.get("poll_station_name") or "").lower())
  if assigned==stream_normalized or (station_normalized in assigned and stream_normalized in assigned):
   verifier_id=str(agent.get("agent_id_no") or "").strip()
   if verifier_id:legacy_verifier_ids.append(verifier_id)
 with central_control_db() as conn:
  with conn.cursor() as cur:
   cur.execute("""SELECT COUNT(DISTINCT v.national_id) AS voters
    FROM voter_status v
    JOIN voter_admission_approvals a
      ON a.election_id=v.election_id AND a.national_id=v.national_id
    WHERE v.election_id=%s AND v.voted_at IS NOT NULL
      AND UPPER(COALESCE(v.verified_by,''))='PAPER_BALLOT'
      AND regexp_replace(lower(COALESCE(v.voted_at_station,a.consumed_station,a.polling_station,'')),'[^a-z0-9]+','','g')=%s
      AND (
       regexp_replace(lower(COALESCE(a.consumed_stream,'')),'[^a-z0-9]+','','g')=%s
       OR (
        regexp_replace(lower(COALESCE(a.consumed_stream,'')),'[^a-z0-9]+','','g')='paperballot'
        AND COALESCE(a.approved_by,'')=ANY(%s::text[])
       )
      )
   """,(ELECTION_ID,station_normalized,stream_normalized,legacy_verifier_ids))
   row=cur.fetchone()
 return int((row or {}).get("voters") or 0)

def paper_tally_submission(ref):
 if not DATABASE_URL or not ref:return None
 init_repository_db()
 with repository_db() as conn:
  with conn.cursor() as cur:
   cur.execute("""SELECT category_totals,paper_voter_count,submitted_by,submitted_at
    FROM simulation_paper_tally_submissions
    WHERE session_date=%s AND county=%s AND constituency=%s AND ward=%s
      AND poll_station=%s AND stream=%s""",(ref.get("session_date") or today_iso(),
      ref.get("county") or "",ref.get("constituency") or "",ref.get("ward") or "",
      ref.get("poll_station") or "",ref.get("stream") or ""))
   return cur.fetchone()

def paper_tally_submission_has_votes(submission):
 """True when a locked paper submission contains at least one valid vote.

 Individual election categories may legitimately be zero because a paper
 voter can skip a contest.  However, when paper voters exist, an all-zero
 submission must never unlock final reports.
 """
 if not submission:return False
 totals=submission.get("category_totals") if hasattr(submission,"get") else None
 if isinstance(totals,str):
  try:totals=json.loads(totals)
  except (TypeError,ValueError):totals={}
 if not isinstance(totals,dict):return False
 for value in totals.values():
  try:
   if int(value or 0)>0:return True
  except (TypeError,ValueError):
   continue
 return False

def paper_tally_is_report_ready(ref,paper_voter_limit=None):
 """Require a paper submission, and non-zero entries when paper voters exist."""
 submission=paper_tally_submission(ref)
 if not submission:return False
 if paper_voter_limit is None:
  paper_voter_limit=authoritative_paper_voter_count(ref)
 return int(paper_voter_limit or 0)<=0 or paper_tally_submission_has_votes(submission)

def closed_report_readiness(ref):
 """Apply the same voting-method checks when viewing and archiving tallies."""
 voting_method=ref.get("voting_method")
 if not voting_method:
  agent=current_agent_access() or {}
  if all(norm_key(agent.get(k))==norm_key(ref.get(k))
         for k in ("county","constituency","ward","poll_station","stream")):
   voting_method=agent.get("voting_method")
 paper_voter_limit=authoritative_paper_voter_count(ref)
 if voting_method=="electronic":
  if paper_voter_limit>0:
   raise MixedVotingMethods("Tally blocked: this electronic stream has paper voter records.")
  return voting_method,True
 return voting_method,paper_tally_is_report_ready(ref,paper_voter_limit)


def authoritative_precast_voter_count(ref,before_opened_at=None):
 """Count completed voters already recorded for a stream before it opens.

 Uses both anonymous central ballot events and the shared voter-status/admission
 records. The maximum category/event count is used because every completed
 electronic ballot writes one event for each election category.
 """
 if not DATABASE_URL or not ref:return 0
 station=str(ref.get("poll_station") or "").strip();stream=str(ref.get("stream") or "").strip()
 if not station or not stream:return 0
 station_key=re.sub(r'[^a-z0-9]+','',station.lower())
 stream_key=re.sub(r'[^a-z0-9]+','',stream.lower())
 time_clause=""
 params=[station_key,stream_key]
 if before_opened_at:
  time_clause=" AND recorded_at::timestamptz < %s::timestamptz"
  params.append(str(before_opened_at))
 init_dashboard_db();init_voter_access_db();init_repository_db()
 with central_control_db() as conn:
  with conn.cursor() as cur:
   cur.execute(f"""SELECT COALESCE(MAX(category_total),0) AS voters FROM (
      SELECT election,COUNT(*) AS category_total
      FROM simulation_dashboard_vote_events
      WHERE regexp_replace(lower(poll_station),'[^a-z0-9]+','','g')=%s
        AND regexp_replace(lower(stream),'[^a-z0-9]+','','g')=%s
        {time_clause}
      GROUP BY election
    ) totals""",tuple(params))
   event_row=cur.fetchone();event_count=int((event_row or {}).get("voters") or 0)
   status_params=[ELECTION_ID,station_key,stream_key]
   status_time=""
   if before_opened_at:
    status_time=" AND v.voted_at < %s::timestamptz"
    status_params.append(str(before_opened_at))
   cur.execute(f"""SELECT COUNT(DISTINCT v.national_id) AS voters
      FROM voter_status v
      JOIN voter_admission_approvals a
        ON a.election_id=v.election_id AND a.national_id=v.national_id
      WHERE v.election_id=%s AND v.voted_at IS NOT NULL
        AND regexp_replace(lower(COALESCE(v.voted_at_station,a.polling_station,'')),'[^a-z0-9]+','','g')=%s
        AND regexp_replace(lower(COALESCE(a.consumed_stream,'')),'[^a-z0-9]+','','g')=%s
        {status_time}""",tuple(status_params))
   status_row=cur.fetchone();status_count=int((status_row or {}).get("voters") or 0)
   reconciled_count=0
   if all(ref.get(key) for key in ("county","constituency","ward")):
    canonical=dict(ref,session_date=ref.get("session_date") or today_iso())
    category_totals={}
    for row in cumulative_electronic_tally(cur,canonical,before_opened_at):
     election=row["election"]
     category_totals[election]=category_totals.get(election,0)+int(row["votes"])
    reconciled_count=max(category_totals.values(),default=0)
 return max(event_count,status_count,reconciled_count)

def cumulative_electronic_tally(cur,ref,before=None):
 """Compare durable events with each eligible certificate for this stream."""
 key=(ref["session_date"],ref["poll_station"],ref["stream"],ref.get("county") or "",
      ref.get("constituency") or "",ref.get("ward") or "")
 cur.execute("""WITH certificates AS (
   SELECT LOWER(t.election) AS election,t.candidate_id,t.candidate_name,t.votes,
          t.certified_at::timestamptz AS certified_at
   FROM simulation_certified_stream_tallies t
   WHERE t.session_date<=%s AND t.poll_station=%s AND t.stream=%s
     AND t.county=%s AND t.constituency=%s AND t.ward=%s AND t.candidate_id<>'__SKIP__'
     AND (%s::timestamptz IS NULL OR t.certified_at::timestamptz < %s::timestamptz)
     AND NOT EXISTS (
       SELECT 1 FROM simulation_paper_tally_submissions p
       WHERE p.session_date=t.session_date AND p.poll_station=t.poll_station AND p.stream=t.stream
         AND p.county=t.county AND p.constituency=t.constituency AND p.ward=t.ward)
  ), events AS (
   SELECT LOWER(e.election) AS election,e.candidate_id,e.candidate_name,
          e.recorded_at::timestamptz AS recorded_at
   FROM simulation_dashboard_vote_events e
   WHERE e.session_date<=%s AND e.poll_station=%s AND e.stream=%s
     AND e.county=%s AND e.constituency=%s AND e.ward=%s AND e.candidate_id<>'__SKIP__'
     AND (%s::timestamptz IS NULL OR e.recorded_at::timestamptz < %s::timestamptz)
  ), estimates AS (
   SELECT election,candidate_id,MAX(candidate_name) AS candidate_name,COUNT(*) AS votes
     FROM events GROUP BY election,candidate_id
   UNION ALL
   SELECT c.election,c.candidate_id,c.candidate_name,c.votes + (
     SELECT COUNT(*) FROM events e
     WHERE e.election=c.election AND e.candidate_id=c.candidate_id AND e.recorded_at>c.certified_at
   ) AS votes
   FROM certificates c
  )
  SELECT election,0 AS candidate,candidate_id,MAX(candidate_name) AS candidate_name,MAX(votes) AS votes
  FROM estimates GROUP BY election,candidate_id ORDER BY election,candidate_id""",
             (*key,before,before,*key,before,before))
 return cur.fetchall()


def store_electronic_certification(cur,ref):
 rows=cumulative_electronic_tally(cur,ref)
 key=(ref["session_date"],ref.get("county") or "",ref.get("constituency") or "",ref.get("ward") or "",
      ref["poll_station"],ref["stream"])
 for row in rows:
  cur.execute("""INSERT INTO simulation_certified_stream_tallies
    (session_date,county,constituency,ward,poll_station,stream,election,candidate_id,candidate_name,votes,certified_at)
    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
           to_char(clock_timestamp() AT TIME ZONE 'Africa/Nairobi', 'YYYY-MM-DD"T"HH24:MI:SS.US') || '+03:00')
    ON CONFLICT(session_date,election,county,constituency,ward,poll_station,stream,candidate_id)
    DO UPDATE SET votes=EXCLUDED.votes,candidate_name=EXCLUDED.candidate_name,certified_at=EXCLUDED.certified_at""",
    (*key,row["election"],row["candidate_id"],row["candidate_name"],row["votes"]))
 cur.execute("""UPDATE simulation_terminal_locks
                SET voting_method='electronic',cumulative_certified_close=closed_at || '|v2'
                WHERE session_date=%s AND poll_station=%s AND stream=%s AND closed_at IS NOT NULL""",
             (ref["session_date"],ref["poll_station"],ref["stream"]))



def central_stream_tally_rows(ref):
 """Recover a stream tally from central events or its last certified close."""
 if not DATABASE_URL or not ref:
  return [],[]
 requested_date=str(ref.get("session_date") or today_iso())
 station=str(ref.get("poll_station") or "")
 stream=str(ref.get("stream") or "")
 if not station or not stream:
  return [],[]
 station_key=re.sub(r'[^a-z0-9]+','',station.lower())
 stream_key=re.sub(r'[^a-z0-9]+','',stream.lower())
 normalized_match="""regexp_replace(lower(poll_station),'[^a-z0-9]+','','g')=%s
                     AND regexp_replace(lower(stream),'[^a-z0-9]+','','g')=%s"""
 match_parameters=(station_key,stream_key)
 geography=tuple(ref.get(field) or "" for field in ("county","constituency","ward"))
 if all(geography):
  normalized_match+=" AND county=%s AND constituency=%s AND ward=%s"
  match_parameters+=geography
 init_dashboard_db();init_repository_db()
 with central_control_db() as conn:
  with conn.cursor() as cur:
   if ref.get("voting_method")=="electronic":
    vote_rows=cumulative_electronic_tally(cur,dict(ref,session_date=requested_date))
    participation={}
    for row in vote_rows:
     participation[row["election"]]=participation.get(row["election"],0)+int(row["votes"])
    return vote_rows,[{"election":e,"poll_station":station,"stream":stream,"participation":n}
                      for e,n in participation.items()]
   # Always define the legacy fallback. When the exact session-date query
   # succeeds this fallback is intentionally skipped; older code then tried
   # to read an undefined variable and /stream/paper-tally returned HTTP 500.
   legacy=None
   cur.execute(f"""SELECT session_date FROM simulation_dashboard_vote_events
                   WHERE session_date=%s AND {normalized_match}
                   LIMIT 1""",(requested_date,*match_parameters))
   match=cur.fetchone()
   selected_date=match.get("session_date") if match else None
   if not selected_date:
    cur.execute(f"""SELECT session_date FROM simulation_dashboard_vote_events
                    WHERE {normalized_match}
                    ORDER BY session_date DESC LIMIT 1""",match_parameters)
    match=cur.fetchone()
    selected_date=match.get("session_date") if match else None
    if selected_date:
     app.logger.warning("Recovered legacy stream events for %s / %s from session %s instead of %s",station,stream,selected_date,requested_date)
   if not selected_date:
    cur.execute(f"""SELECT session_date FROM simulation_paper_vote_tallies
                    WHERE session_date=%s AND {normalized_match} LIMIT 1""",
                (requested_date,*match_parameters))
    paper_date=cur.fetchone();selected_date=paper_date.get("session_date") if paper_date else None
   if not selected_date:
    vote_rows=[]; geo_rows=[]
   else:
    cur.execute(f"""SELECT election,0 AS candidate,candidate_id,candidate_name,COUNT(*) AS votes
                    FROM simulation_dashboard_vote_events
                    WHERE session_date=%s AND {normalized_match} AND candidate_id IS DISTINCT FROM '__SKIP__'
                    GROUP BY election,candidate_id,candidate_name
                    ORDER BY election,candidate_name,candidate_id""",
                 (selected_date,*match_parameters))
    vote_rows=cur.fetchall()
    cur.execute(f"""SELECT election,MIN(poll_station) AS poll_station,MIN(stream) AS stream,
                           COUNT(*) AS participation
                    FROM simulation_dashboard_vote_events
                    WHERE session_date=%s AND {normalized_match} AND candidate_id IS DISTINCT FROM '__SKIP__'
                    GROUP BY election ORDER BY election""",
                 (selected_date,*match_parameters))
    geo_rows=cur.fetchall()

 # Reports closed by older builds may already have certified machine-readable
 # tallies even when their raw dashboard events used a legacy or missing key.
 combined_votes,combined_geo=merge_paper_tally_rows(ref,vote_rows,geo_rows,selected_date)
 if combined_votes:
  return combined_votes,combined_geo
 try:
  init_repository_db()
  with repository_db() as conn:
   with conn.cursor() as cur:
    cur.execute(f"""SELECT session_date FROM simulation_certified_stream_tallies
                    WHERE session_date=%s AND {normalized_match}
                    LIMIT 1""",(requested_date,*match_parameters))
    match=cur.fetchone()
    selected_date=match.get("session_date") if match else None
    if not selected_date:
     cur.execute(f"""SELECT session_date FROM simulation_certified_stream_tallies
                     WHERE {normalized_match}
                     ORDER BY session_date DESC LIMIT 1""",match_parameters)
     match=cur.fetchone()
     selected_date=match.get("session_date") if match else None
    if not selected_date:
     return [],[]
    cur.execute(f"""SELECT election,0 AS candidate,candidate_id,MAX(candidate_name) AS candidate_name,
                           SUM(votes) AS votes
                    FROM simulation_certified_stream_tallies
                    WHERE session_date=%s AND {normalized_match} AND candidate_id IS DISTINCT FROM '__SKIP__'
                    GROUP BY election,candidate_id ORDER BY election,candidate_name,candidate_id""",
                (selected_date,*match_parameters))
    vote_rows=cur.fetchall()
    cur.execute(f"""SELECT election,MIN(poll_station) AS poll_station,MIN(stream) AS stream,
                           SUM(votes) AS participation
                    FROM simulation_certified_stream_tallies
                    WHERE session_date=%s AND {normalized_match} AND candidate_id IS DISTINCT FROM '__SKIP__'
                    GROUP BY election ORDER BY election""",
                (selected_date,*match_parameters))
    geo_rows=cur.fetchall()
  return merge_paper_tally_rows(ref,vote_rows,geo_rows,selected_date)
 except MixedVotingMethods:
  raise
 except Exception as exc:
  app.logger.warning("Certified stream tally recovery failed for %s / %s: %s",station,stream,exc)
  return [],[]

def merge_paper_tally_rows(ref,vote_rows,geo_rows,session_date=None):
 """Read counted paper votes and reject a stream containing both voting methods."""
 if not DATABASE_URL:return vote_rows,geo_rows
 session_date=session_date or ref.get("session_date") or today_iso()
 try:
  init_repository_db()
  with repository_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""SELECT election,candidate_id,candidate_name,paper_votes
      FROM simulation_paper_vote_tallies
      WHERE session_date=%s AND county=%s AND constituency=%s AND ward=%s
        AND poll_station=%s AND stream=%s""",(session_date,ref.get("county") or "",
      ref.get("constituency") or "",ref.get("ward") or "",ref.get("poll_station") or "",ref.get("stream") or ""))
    paper=cur.fetchall()
    cur.execute("""SELECT paper_voter_count FROM simulation_paper_tally_submissions
      WHERE session_date=%s AND county=%s AND constituency=%s AND ward=%s
        AND poll_station=%s AND stream=%s""",(session_date,ref.get("county") or "",
      ref.get("constituency") or "",ref.get("ward") or "",ref.get("poll_station") or "",ref.get("stream") or ""))
    submission=cur.fetchone()
  if not paper:return vote_rows,geo_rows
  if (any(int(row.get("votes") or 0)>0 for row in vote_rows)
      and (any(int(row.get("paper_votes") or 0)>0 for row in paper)
           or int((submission or {}).get("paper_voter_count") or 0)>0)):
   raise MixedVotingMethods("Tally blocked: electronic and paper votes exist for this stream. Ask the administrator to reconcile the records.")
  votes={}
  for row in vote_rows:
   key=(str(row.get("election") or ""),str(row.get("candidate_id") or ""))
   votes[key]={"election":key[0],"candidate":0,"candidate_id":key[1],
               "candidate_name":str(row.get("candidate_name") or key[1]),"votes":int(row.get("votes") or 0)}
  paper_totals={}
  for row in paper:
   key=(str(row.get("election") or ""),str(row.get("candidate_id") or ""))
   item=votes.setdefault(key,{"election":key[0],"candidate":0,"candidate_id":key[1],
          "candidate_name":str(row.get("candidate_name") or key[1]),"votes":0})
   amount=int(row.get("paper_votes") or 0);item["votes"]+=amount
   paper_totals[key[0]]=paper_totals.get(key[0],0)+amount
  geo={str(row.get("election") or ""):dict(row) for row in geo_rows}
  for election,_title,_slots in ELECTIONS:
   total=int(paper_totals.get(election,0) or 0)
   item=geo.setdefault(election,{"election":election,"poll_station":ref.get("poll_station") or "",
     "stream":ref.get("stream") or "","participation":0})
   item["participation"]=int(item.get("participation") or 0)+total
  return list(votes.values()),list(geo.values())
 except MixedVotingMethods:
  raise
 except Exception as exc:
  app.logger.warning("Paper tally merge unavailable for %s / %s: %s",ref.get("poll_station"),ref.get("stream"),exc)
  return vote_rows,geo_rows

@app.post("/terminal/reset")
@agent_access_required
def terminal_reset():
 # Do not call terminal_lock() here: it confirms ownership through the shared
 # PostgreSQL pool and can block reset for 30 seconds. The atomic release below
 # performs the authoritative ownership check with a short direct connection.
 lock=signed_terminal_cookie_lock()
 g.terminal_lock_result=lock
 if not lock:
  return render_template(
   "stream_control.html",row=None,poll_station="",stream="",
   open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error="Terminal reset denied: this browser/device does not own a valid central stream lock."
  )

 try:
  votes=locked_stream_vote_count(lock)
  row=stream_session(lock.get("poll_station",""),lock.get("stream",""),lock.get("session_date"))
 except Exception as exc:
  app.logger.exception("Terminal reset could not read local stream state")
  return render_template(
   "stream_control.html",row=None,poll_station=lock.get("poll_station",""),
   stream=lock.get("stream",""),open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error=f"TERMINAL RESET TEMPORARILY UNAVAILABLE: the terminal database did not respond. Nothing was reset; wait a few seconds and retry. {exc}"
  ),503
 can_reset=(votes==0) or (row and row["closed_at"])
 if not can_reset:
  return render_template(
   "stream_control.html",row=row,poll_station=lock.get("poll_station",""),
   stream=lock.get("stream",""),open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error="Terminal reset blocked: simulated votes already exist in this open stream. Close the stream before changing station."
  )

 owner=request.cookies.get(TERMINAL_OWNER_COOKIE,"")
 release_pending=False
 try:
  released=release_global_lock(lock,owner)
 except Exception as exc:
  app.logger.warning("Central stream release deferred during terminal reset: %s",exc)
  released=False
  release_pending=True
 if not released:
  # Keep the signed release request and owner token. Before this device can
  # open another stream, open_stream() must finish releasing this old lock.
  # This is fail-safe: an unavailable database leaves the old stream over-
  # locked centrally rather than allowing another device to take it over.
  release_pending=True

 reset_session_preserving_terminal()
 session["awaiting_new_stream_after_reset"]=True
 session["terminal_reset_completed"]=True
 if release_pending:
  session["terminal_reset_notice"]="Terminal reset locally. The previous central lock will be released automatically before a new stream is opened."
 resp=redirect(url_for("stream_control"))
 resp.delete_cookie(TERMINAL_LOCK_COOKIE)
 resp.delete_cookie(TERMINAL_ACTIVE_COOKIE)
 resp.delete_cookie(TERMINAL_CLOSED_COOKIE)
 if release_pending:
  resp.set_cookie(TERMINAL_PENDING_RELEASE_COOKIE,terminal_serializer().dumps(lock),
                  httponly=True,samesite="Lax",secure=request.is_secure,max_age=86400)
 else:
  resp.delete_cookie(TERMINAL_OWNER_COOKIE)
  resp.delete_cookie(TERMINAL_PENDING_RELEASE_COOKIE)
 return resp

@app.get("/stream-control")
@stream_control_access_required
def stream_control():
 current_lock=terminal_lock()
 ps=request.args.get("poll_station","").strip()
 st=request.args.get("stream","").strip()

 # When arriving from the voter-verification screen the URL may not contain
 # station/stream query parameters. Use the authoritative device lock instead.
 if current_lock:
  if not ps:
   ps=current_lock.get("poll_station","")
  if not st:
   st=current_lock.get("stream","")

 lookup_date=current_lock.get("session_date") if current_lock else None
 row=None
 if current_lock and ps and st:
  try:row,_changed=sync_local_stream_session(current_lock)
  except Exception as exc:
   app.logger.warning("Stream-control central state sync deferred: %s",exc)
 if row is None:row=stream_session(ps,st,lookup_date) if ps and st else None
 recovery_error=""
 if current_lock and ps and st and not row:
  try:
   row=recover_local_stream_session(current_lock)
  except Exception as exc:
   app.logger.exception("Could not recover local stream state for %s / %s",ps,st)
   recovery_error=("STREAM RECOVERY TEMPORARILY UNAVAILABLE: the central stream is still safely locked "
                   "and all votes are preserved. Refresh this page when the database reconnects.")
 owns_current=bool(
  current_lock and row
  and current_lock.get("poll_station")==row["poll_station"]
  and current_lock.get("stream")==row["stream"]
 )

 is_admin=repository_admin_logged_in()
 if is_admin and not session.get("data_files_csrf"):
  session["data_files_csrf"]=secrets.token_urlsafe(32)

 return render_template(
  "stream_control.html",
  row=row,poll_station=ps,stream=st,
  open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
  report_header_image_url=REPORT_HEADER_IMAGE_URL,
  post_reset_new_stream_locked=bool(session.get("post_reset_new_stream_locked")),
  reset_required=bool(current_lock and not terminal_active_after_reset(current_lock)),
  can_close_now=official_close_reached(),
  official_close_time=close_time_message(),
  owns_current_stream=owns_current,
  stream_admin_logged_in=is_admin,
  agent_access=current_agent_access(),
  error=recovery_error,
  reopened_notice=session.pop("stream_reopened_notice","") or session.pop("terminal_reset_notice","")
 )

@app.post("/stream/admin-reopen")
def admin_reopen_stream():
 admin_page=url_for("admin_data_files",view="closed-streams",_anchor="closed-stream-administration")
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=admin_page))

 token=session.get("data_files_csrf")
 if not token or not hmac.compare_digest(request.form.get("csrf_token",""),token):
  session["data_files_error"]="Security token expired. Reload the page and try again."
  return redirect(admin_page)

 ps=(request.form.get("poll_station") or "").strip()
 st=(request.form.get("stream") or "").strip()
 session_date=(request.form.get("session_date") or "").strip() or today_iso()
 if not ps or not st:
  return redirect(admin_page)

 lock_data={"session_date":session_date,"poll_station":ps,"stream":st}
 try:
  if not admin_reopen_global_stream(lock_data):
   raise ValueError("The central record does not show this stream as formally closed for the selected date.")
 except ValueError as exc:
  session["data_files_error"]=f"ADMIN REOPEN FAILED: {exc}"
  return redirect(admin_page)
 except Exception:
  app.logger.exception("Central stream reopen failed for %s / %s",ps,st)
  session["data_files_error"]="ADMIN REOPEN FAILED: The central stream database could not confirm the change."
  return redirect(admin_page)

 # The central reopen is committed. Refresh any local copy if present.
 try:
  sync_local_stream_session(lock_data)
 except Exception:
  app.logger.exception("Local stream sync deferred after reopen for %s / %s",ps,st)

 # Keep the last published PDFs until a new close is successfully deposited.
 try:
  unlock_paper_tallies_for_reopen(session_date,ps,st)
 except Exception as exc:
  app.logger.warning("Could not unlock paper tallies during reopen: %s",exc)

 notice=f"ADMIN REOPEN COMPLETE: {ps} / {st} is open again. Existing votes were preserved."
 if request.form.get("from_admin_data_files"):
  session["data_files_message"]=notice
 else:
  session["stream_reopened_notice"]=notice
 session.pop("post_reset_new_stream_locked",None)
 session.pop("awaiting_new_stream_after_reset",None)
 session.pop("terminal_reset_completed",None)

 for cache in (_GOV_DASHBOARD_CACHE,_SEN_DASHBOARD_CACHE,_PRES_DASHBOARD_CACHE,
               _WOMAN_REP_DASHBOARD_CACHE,_MNA_DASHBOARD_CACHE,_MCA_DASHBOARD_CACHE):
  cache["payload"]=None

 if request.form.get("from_admin_data_files"):
  return redirect(admin_page)
 return redirect(url_for("stream_control",poll_station=ps,stream=st))

@app.post("/stream/open")
@agent_access_required
def open_stream():
 f=request.form; ps=f.get("poll_station","").strip(); st=f.get("stream","").strip()

 agent=current_agent_access()
 if agent.get("voting_method")=="electronic" and electronic_cutoff_reached():
  return Response(ELECTRONIC_CLOSE_NOTICE,status=409)
 if agent.get("voting_method") not in STATION_VOTING_METHODS:
  return Response("Station voting method is missing. Ask the administrator to reset and pair the terminals again.",status=409)
 if norm_key(ps)!=norm_key(agent.get("poll_station")) or norm_key(st)!=norm_key(agent.get("stream")):
  return Response("OPENING BLOCKED: this agent is not assigned to the submitted polling-station stream.",status=403)

 if ps and st:
  ps=agent["poll_station"];st=agent["stream"]

 if not ps or not st:
  return render_template(
   "stream_control.html",row=None,poll_station=ps,stream=st,
   open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error="OPENING BLOCKED: select a polling station and stream, then try again."
  ),400

 # Keep the local opening record. PostgreSQL decides whether it is still closed.
 try:
  previous_session=stream_session(ps,st)
 except Exception as exc:
  app.logger.exception("Could not read local stream state for %s / %s",ps,st)
  return render_template(
   "stream_control.html",row=None,poll_station=ps,stream=st,
   open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error=f"OPENING TEMPORARILY UNAVAILABLE: the terminal stream database did not respond. Wait a few seconds and retry. {exc}"
  ),503

 # Read the signed local assignment without performing a separate central DB
 # lookup. claim_global_lock() below atomically checks the authoritative row,
 # so the former preliminary query only doubled opening latency.
 existing_local=signed_terminal_cookie_lock()
 if existing_local and (existing_local.get("poll_station")!=ps or existing_local.get("stream")!=st):
  return render_template(
   "stream_control.html",
   row=stream_session(existing_local.get("poll_station",""),existing_local.get("stream",""),existing_local.get("session_date")),
   poll_station=existing_local.get("poll_station",""),stream=existing_local.get("stream",""),
   open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error="This device is already centrally locked to another polling-station stream. Use the owner-device reset procedure first."
  )

 c=None
 try:
  c=con()
  local_precast=c.execute("SELECT COUNT(DISTINCT voter_session) n FROM demo_votes WHERE poll_station=? AND stream=?",(ps,st)).fetchone()["n"]
  precast=max(int(local_precast or 0),authoritative_precast_voter_count({
   **{key:str(agent.get(key) or "").strip() for key in ("county","constituency","ward")},
   "poll_station":ps,"stream":st,"session_date":today_iso()}))
 except Exception as exc:
  app.logger.exception("Could not complete pre-cast check for %s / %s",ps,st)
  return render_template(
   "stream_control.html",row=previous_session,poll_station=ps,stream=st,
   open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error=f"OPENING TEMPORARILY UNAVAILABLE: the zero-vote check could not be completed. No stream was opened or reset. Wait a few seconds and retry. {exc}"
  ),503
 finally:
  if c is not None:c.close()
 # Do not erase or conceal pre-existing votes. Preserve the count in the
 # opening snapshot and clearly certify that this was not a clean-zero opening.
 lock_data={"county":str(agent.get("county") or "").strip(),"constituency":str(agent.get("constituency") or "").strip(),
            "ward":str(agent.get("ward") or "").strip(),"poll_station":ps,"stream":st,
            "poll_station_code":str(agent.get("poll_station_code") or "").strip(),"session_date":today_iso(),
            "voting_method":agent["voting_method"]}
 existing_owner=request.cookies.get(TERMINAL_OWNER_COOKIE,"")
 owner_token=existing_owner or secrets.token_urlsafe(32)

 pending_release=pending_terminal_release()
 if pending_release:
  try:
   previous_released=release_global_lock(pending_release,owner_token)
  except Exception as exc:
   app.logger.warning("Pending terminal release could not be completed before opening: %s",exc)
   return render_template(
    "stream_control.html",row=None,poll_station=ps,stream=st,
    open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
    report_header_image_url=REPORT_HEADER_IMAGE_URL,
    error="OPENING PAUSED: this terminal was reset locally, but the previous central lock is still awaiting database confirmation. No new stream was opened. Retry when the central database is available."
   ),503
  if not previous_released:
   return render_template(
    "stream_control.html",row=None,poll_station=ps,stream=st,
    open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
    report_header_image_url=REPORT_HEADER_IMAGE_URL,
    error="OPENING BLOCKED: the previous central stream lock could not be released by this device. An administrator must inspect the central lock record."
   ),409

 try:
  claimed,central_row,new_stream=claim_global_lock(
   lock_data,owner_token,
   allow_create=not (previous_session and previous_session["closed_at"])
  )
 except Exception as exc:
  app.logger.exception("Could not atomically claim central stream lock for %s / %s",ps,st)
  return render_template(
   "stream_control.html",row=None,poll_station=ps,stream=st,
   open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error=f"OPENING TEMPORARILY UNAVAILABLE: the central lock database could not be reached within the short safety timeout. No stream was opened or reset. Retry once the database service is available. {exc}"
  ),503

 if not claimed:
  if agent.get("voting_method")=="electronic" and electronic_cutoff_reached(lock_data["session_date"]):
   return Response(ELECTRONIC_CLOSE_NOTICE,status=409)
  if (central_row and central_row.get("closed_at")) or (
   central_row is None and previous_session and previous_session["closed_at"]
  ):
   return render_template(
    "stream_control.html",row=previous_session,poll_station=ps,stream=st,
    open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
    report_header_image_url=REPORT_HEADER_IMAGE_URL,
    error="REOPENING BLOCKED: this voting stream is formally closed. An administrator must use the Admin Reopen control.",
    can_close_now=official_close_reached(),official_close_time=close_time_message()
   )
  if central_row and central_row.get("voting_method") not in (None,"",lock_data["voting_method"]):
   return Response("Choose the stream's original voting method when pairing the terminals.",status=409)
  locked_at=(central_row or {}).get("locked_at","")
  return render_template(
   "stream_control.html",row=None,poll_station=ps,stream=st,
   open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error=f"OPENING BLOCKED: {ps} / {st} is already locked to another device. Lock time: {locked_at or 'recorded centrally'}. This device cannot unlock or take over that stream."
  )

 now=kenya_now().isoformat(timespec="seconds")
 try: opening_lat=float(f.get("opening_lat","")) if f.get("opening_lat","") else None
 except: opening_lat=None
 try: opening_lon=float(f.get("opening_lon","")) if f.get("opening_lon","") else None
 except: opening_lon=None
 try: opening_accuracy=float(f.get("opening_accuracy","")) if f.get("opening_accuracy","") else None
 except: opening_accuracy=None

 c=None
 try:
  if previous_session:
   if previous_session["closed_at"]:
    c=con()
    c.execute("UPDATE stream_sessions SET closed_at=NULL WHERE id=?",(previous_session["id"],))
    c.commit()
  elif not new_stream:
   if recover_local_stream_session(lock_data,central_row) is None:
    raise RuntimeError("The existing central stream could not be restored locally.")
  else:
   c=con()
   c.execute("""INSERT OR IGNORE INTO stream_sessions
   (session_date,county,constituency,ward,poll_station,stream,poll_station_code,opened_at,
    opening_zero_votes,opening_precast_voters,opening_lat,opening_lon,opening_accuracy)
   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",(today_iso(),str(agent.get("county") or "").strip(),str(agent.get("constituency") or "").strip(),str(agent.get("ward") or "").strip(),ps,st,
    str(agent.get("poll_station_code") or "").strip(),now,1 if precast==0 else 0,precast,opening_lat,opening_lon,opening_accuracy))
   c.commit()
 except Exception:
  if c is not None:
   try: c.rollback()
   except Exception: pass
  # Do not strand a central lock when the local stream record could not be
  # created. Releasing it lets the same terminal safely retry the operation.
  if new_stream or not existing_owner:
   try:
    release_global_lock(lock_data,owner_token)
   except Exception as release_exc:
    app.logger.warning("Could not release central lock after local open failure: %s",release_exc)
  app.logger.exception("Local stream creation failed for %s / %s",ps,st)
  return render_template(
   "stream_control.html",row=None,poll_station=ps,stream=st,
   open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error="OPENING FAILED: the terminal database could not create this stream. Please retry from Stream Control."
  )
 finally:
  if c is not None:
   c.close()

 activated_after_reset=bool(
  session.pop("awaiting_new_stream_after_reset",False)
  and session.get("terminal_reset_completed")
 )
 if activated_after_reset:
  session["post_reset_new_stream_locked"]=True
 else:
  session.pop("post_reset_new_stream_locked",None)

 # Opening is already committed locally and centrally. Repository generation
 # runs independently so a slow candidate image/service cannot delay the
 # officer's transition to the opened-stream control page.
 if new_stream and not previous_session:
  defer_opening_report_deposit({
   "session_date":today_iso(),"county":str(agent.get("county") or "").strip(),
   "constituency":str(agent.get("constituency") or "").strip(),"ward":str(agent.get("ward") or "").strip(),
   "poll_station":ps,"stream":st,"opened_at":now,"poll_station_code":agent.get("poll_station_code",""),
   "opening_precast_voters":precast,
   "opening_lat":opening_lat,"opening_lon":opening_lon,"opening_accuracy":opening_accuracy
  })

 resp=redirect(url_for("stream_control",poll_station=ps,stream=st))
 resp.set_cookie(TERMINAL_LOCK_COOKIE,terminal_serializer().dumps(lock_data),
                 httponly=True,samesite="Lax",secure=request.is_secure,max_age=86400)
 resp.set_cookie(TERMINAL_OWNER_COOKIE,owner_token,
                 httponly=True,samesite="Lax",secure=request.is_secure,max_age=86400)
 # Every successful opening activates this stream on the owning device. Earlier
 # builds wrote this cookie only after a terminal reset, so a first-time GPS
 # opening was immediately treated as inactive and the Training Ballot link was
 # omitted on the redirected control page.
 resp.set_cookie(
  TERMINAL_ACTIVE_COOKIE,
  terminal_serializer().dumps({
   "session_date":lock_data["session_date"],
   "poll_station":lock_data["poll_station"],
   "stream":lock_data["stream"]
  }),
  httponly=True,samesite="Lax",secure=request.is_secure,max_age=86400
 )
 resp.delete_cookie(TERMINAL_PENDING_RELEASE_COOKIE)
 return resp

@app.post("/stream/close")
@agent_access_required
def close_stream():
 ps=request.form.get("poll_station","").strip(); st=request.form.get("stream","").strip()
 agent=current_agent_access()
 if agent.get("voting_method") not in STATION_VOTING_METHODS:
  return Response("Station voting method is missing. Ask the administrator to reset and pair the terminals again.",status=409)
 if norm_key(ps)!=norm_key(agent.get("poll_station")) or norm_key(st)!=norm_key(agent.get("stream")):
  return Response("CLOSING BLOCKED: this agent is not assigned to this polling-station stream.",status=403)
 if agent["voting_method"]=="electronic" and electronic_cutoff_reached((terminal_lock() or {}).get("session_date")):
  return redirect(url_for("stream_control",poll_station=ps,stream=st),code=303)
 lock=terminal_lock()

 if not lock or lock.get("poll_station")!=ps or lock.get("stream")!=st:
  return render_template(
   "stream_control.html",row=stream_session(ps,st,lock.get("session_date") if lock else None),poll_station=ps,stream=st,
   open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error="Close denied: only the device that owns the central lock for this polling-station stream can close it.",
   can_close_now=official_close_reached(),official_close_time=close_time_message()
  )

 row=stream_session(ps,st,lock.get("session_date"))
 if not row:
  return redirect(url_for("stream_control",poll_station=ps,stream=st))

 if row["closed_at"]:
  return render_template(
   "stream_control.html",row=row,poll_station=ps,stream=st,
   open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error="This voting stream is formally closed. An administrator must use the Admin Reopen control.",
   can_close_now=False,official_close_time=close_time_message()
  )

 # Closing is a high-impact action. Re-enter the password assigned to this
 # Voting Terminal before any local or central closed state is changed.
 supplied_password=str(request.form.get("terminal_password") or "")
 assignment=next((item for item in terminal_assignment_rows()
                  if hmac.compare_digest(str(item.get("voting_id") or "").strip(),
                                         str(agent.get("agent_id") or "").strip())
                  and norm_key(item.get("polling_station"))==norm_key(ps)
                  and norm_key(item.get("stream"))==norm_key(st)),None)
 expected_password=str((assignment or {}).get("voting_password") or "")
 if not supplied_password or not expected_password or not hmac.compare_digest(supplied_password,expected_password):
  return render_template(
   "stream_control.html",row=row,poll_station=ps,stream=st,
   open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error="CLOSING NOT AUTHORIZED: enter the correct Voting Terminal password. The stream remains open and voting can continue.",
   can_close_now=official_close_reached(),official_close_time=close_time_message(),
   owns_current_stream=True
  ),403

 # TESTING: official closing is temporarily fixed at 08:00 East Africa Time.
 if not official_close_reached():
  return render_template(
   "stream_control.html",row=row,poll_station=ps,stream=st,
   open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error=f"CLOSING BLOCKED: voting cannot be closed before {close_time_message()}.",
   can_close_now=False,official_close_time=close_time_message()
  )

 owner=request.cookies.get(TERMINAL_OWNER_COOKIE,"")
 try:
  centrally_closed=mark_global_stream_closed(dict(lock,voting_method=agent["voting_method"]),owner)
 except Exception as exc:
  app.logger.warning("Central stream close confirmation failed for %s / %s: %s",ps,st,exc)
  return render_template(
   "stream_control.html",row=row,poll_station=ps,stream=st,
   open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error="CLOSING TEMPORARILY UNAVAILABLE: the central lock service did not confirm closure. The stream remains open and no tally state was changed. Retry when the database is available.",
   can_close_now=True,official_close_time=close_time_message(),owns_current_stream=True
  ),503
 if not centrally_closed:
  return render_template(
   "stream_control.html",row=row,poll_station=ps,stream=st,
   open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error="Closing blocked: the central lock could not be marked permanently closed.",
   can_close_now=True,official_close_time=close_time_message()
  )

 now=kenya_now().isoformat(timespec="seconds")
 c=None
 try:
  c=con()
  c.execute("UPDATE stream_sessions SET closed_at=? WHERE id=? AND closed_at IS NULL",(now,row["id"]))
  c.commit()
 except Exception as exc:
  if c is not None:
   try:c.rollback()
   except Exception:pass
  app.logger.exception("Local closed-stream state could not be saved for %s / %s",ps,st)
  return render_template(
   "stream_control.html",row=row,poll_station=ps,stream=st,
   open_time=VOTING_OPEN_TIME,close_time=VOTING_CLOSE_TIME,
   report_header_image_url=REPORT_HEADER_IMAGE_URL,
   error="CLOSING PARTIALLY CONFIRMED: the central record is closed, but the local tally state could not yet be saved. Retry Close Voting Stream; the operation is safe to repeat.",
   can_close_now=True,official_close_time=close_time_message(),owns_current_stream=True
  ),503
 finally:
  if c is not None:c.close()

 # Once closed, voting stops unless an authenticated administrator explicitly reopens this training stream.
 # Preserve a signed read-only reference so the closed stream's tally dashboard
 # remains available for opening, viewing and printing.
 resp=redirect(url_for("paper_tally" if agent["voting_method"]=="paper" else "tallies"))
 resp.delete_cookie(TERMINAL_ACTIVE_COOKIE)
 resp.set_cookie(
  TERMINAL_CLOSED_COOKIE,
  terminal_serializer().dumps({
   "session_date":lock.get("session_date",today_iso()),
   "poll_station":ps,
   "stream":st,
   "poll_station_code":lock.get("poll_station_code",""),
   "voting_method":agent["voting_method"]
  }),
  httponly=True,samesite="Lax",secure=request.is_secure,max_age=86400
 )
 return resp

def assert_no_electronic_events(cur,ref):
 cur.execute("""SELECT 1 FROM simulation_dashboard_vote_events
    WHERE county=%s AND constituency=%s AND ward=%s AND poll_station=%s AND stream=%s LIMIT 1""",
    tuple(ref[field] for field in ("county","constituency","ward","poll_station","stream")))
 if cur.fetchone():
  raise MixedVotingMethods("Paper tally blocked: electronic ballots exist for this stream. Ask the administrator to reconcile the records.")

@app.route("/stream/paper-tally",methods=["GET","POST"])
@agent_access_required
def paper_tally():
 """Capture one immutable candidate-by-candidate paper tally after closing."""
 agent=current_agent_access()
 if agent.get("voting_method")!="paper":
  return Response("Paper tally entry is available only for a station paired for Paper Voting.",status=409)
 available,ref,row=tallies_available()
 if not available or not row:return Response("Paper tally entry is available only after this stream is formally closed.",status=409)
 ref={"session_date":ref.get("session_date") or today_iso(),"county":row["county"] or "",
      "constituency":row["constituency"] or "","ward":row["ward"] or "",
      "poll_station":row["poll_station"] or "","stream":row["stream"] or ""}
 if norm_key(agent.get("poll_station"))!=norm_key(ref["poll_station"]) or norm_key(agent.get("stream"))!=norm_key(ref["stream"]):
  return Response("Paper tally entry denied: this terminal is assigned to another stream.",status=403)
 try:
  existing=paper_tally_submission(ref)
  catalog=current_catalog_or_empty(ref)
  sections=[{"key":key,"title":title,"candidates":catalog.get(key,[])} for key,title,_ in ELECTIONS]
  init_dashboard_db()
  if locked_stream_vote_count(ref):
   raise MixedVotingMethods("Paper tally blocked: electronic ballots exist for this stream.")
  with central_control_db() as conn, conn.cursor() as cur:
   assert_no_electronic_events(cur,ref)
  paper_voter_limit=authoritative_paper_voter_count(ref)
 except MixedVotingMethods:
  raise
 except Exception as exc:
  app.logger.exception("Paper tally page could not be prepared for %s / %s",ref["poll_station"],ref["stream"])
  return render_template("paper_tally_unavailable.html",ref=ref),503
 # Earlier builds accepted and locked an all-zero paper submission even when
 # the verification service recorded paper voters.  Treat that legacy state
 # as incomplete so the terminal can correct it instead of generating a false
 # electronic-only final report.
 repairing_empty_submission=bool(existing and paper_voter_limit>0 and not paper_tally_submission_has_votes(existing))
 if repairing_empty_submission:
  existing=None
 # Bind the form to the authenticated pairing and this exact stream closure.
 # Concurrent requests may refresh Flask's session cookie while the form is open.
 closure=str(row["closed_at"])
 form_scope=json.dumps([
  "paper-tally-v1",ELECTION_ID,agent["terminal_session_token"],agent["agent_id"],
  ref["session_date"],ref["poll_station"],ref["stream"],closure
 ],separators=(",",":"))
 csrf=hmac.new(app.secret_key.encode("utf-8"),form_scope.encode("utf-8"),hashlib.sha256).hexdigest()
 error=""
 draft_votes={}
 if request.method=="POST":
  elections=request.form.getlist("election");candidate_ids=request.form.getlist("candidate_id")
  candidate_names=request.form.getlist("candidate_name");values=request.form.getlist("paper_votes")
  draft_votes={(election,cid):value if re.fullmatch(r"[0-9]{1,12}",value) else ""
               for election,cid,value in zip(elections,candidate_ids,values)}
  supplied=request.form.get("csrf_token","")
  if not re.fullmatch(r"[0-9a-f]{64}",supplied) or not hmac.compare_digest(supplied,csrf):
   error="The form security token changed. Your entries are still shown below. Check them against the count sheet and submit again."
  elif existing:error="Paper votes for this polling-station stream have already been submitted and locked."
  else:
   allowed={(section["key"],str(c.get("candidate_id") or "")):str(c.get("name") or "") for section in sections for c in section["candidates"]}
   entries=[];category_totals={key:0 for key,_,_ in ELECTIONS}
   if not (len(elections)==len(candidate_ids)==len(candidate_names)==len(values)==len(allowed)):
    error="The submitted paper form is incomplete. Reload it and enter every candidate total."
   else:
    seen=set()
    for election,cid,_posted_name,value in zip(elections,candidate_ids,candidate_names,values):
     key=(election,cid)
     if key not in allowed or key in seen:error="The submitted candidate list does not match the approved ballot.";break
     seen.add(key)
     try:votes=int(value)
     except (TypeError,ValueError):error="Every paper vote total must be a whole number.";break
     if votes<0:error="Paper vote totals cannot be negative.";break
     entries.append((election,cid,allowed[key],votes));category_totals[election]+=votes
   if not error and seen!=set(allowed):error="Enter paper totals for every approved candidate."
   if not error and paper_voter_limit>0 and sum(category_totals.values())<=0:
    error=(f"Paper Voting was selected by {paper_voter_limit:,} voter(s). "
           "Enter the counted paper votes before generating final reports. "
           "A category with no counted votes may remain zero, but the entire paper tally cannot be zero.")
   if not error:
    category_titles={key:title for key,title,_ in ELECTIONS}
    for election,total in category_totals.items():
     if total>paper_voter_limit:
      error=(f"{category_titles.get(election,election)} paper votes total {total:,}, "
             f"which exceeds the {paper_voter_limit:,} voter(s) recorded for Paper Voting "
             "in this polling-station stream. Reduce that category total before submitting.")
      break
   if not error:
    try:
     init_repository_db()
     with repository_db() as conn:
      with conn.cursor() as cur:
       cur.execute("""SELECT closed_at FROM simulation_terminal_locks
                      WHERE session_date=%s AND poll_station=%s AND stream=%s FOR UPDATE""",
                   (ref["session_date"],ref["poll_station"],ref["stream"]))
       closed=cur.fetchone()
       if not closed or not closed.get("closed_at"):
        raise ValueError("Close this stream before submitting paper ballots.")
       if str(closed["closed_at"])!=closure:
        raise ValueError("The stream was closed again while this form was open. Review the updated form before submitting.")
       assert_no_electronic_events(cur,ref)
       if repairing_empty_submission:
        cur.execute("""SELECT category_totals FROM simulation_paper_tally_submissions
                       WHERE session_date=%s AND poll_station=%s AND stream=%s""",
                    (ref["session_date"],ref["poll_station"],ref["stream"]))
        if paper_tally_submission_has_votes(cur.fetchone()):
         raise ValueError("Paper tally was already submitted by another active session.")
        # Remove the invalid legacy lock and any electronic-only PDFs it
        # allowed. Corrected reports will be regenerated from combined totals.
        cur.execute("""DELETE FROM simulation_pdf_reports
         WHERE session_date=%s AND poll_station=%s AND stream=%s AND closed_at=%s""",
         (ref["session_date"],ref["poll_station"],ref["stream"],closed["closed_at"]))
        cur.execute("""DELETE FROM simulation_certified_stream_tallies
         WHERE session_date=%s AND poll_station=%s AND stream=%s""",
         (ref["session_date"],ref["poll_station"],ref["stream"]))
        cur.execute("""DELETE FROM simulation_paper_vote_tallies
         WHERE session_date=%s AND poll_station=%s AND stream=%s""",
         (ref["session_date"],ref["poll_station"],ref["stream"]))
        cur.execute("""DELETE FROM simulation_paper_tally_submissions
         WHERE session_date=%s AND poll_station=%s AND stream=%s""",
         (ref["session_date"],ref["poll_station"],ref["stream"]))
       cur.execute("""INSERT INTO simulation_paper_tally_submissions(
        session_date,county,constituency,ward,poll_station,stream,category_totals,paper_voter_count,submitted_by)
        VALUES(%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s) ON CONFLICT DO NOTHING RETURNING submitted_at""",
        (ref["session_date"],ref["county"],ref["constituency"],ref["ward"],ref["poll_station"],ref["stream"],
         json.dumps(category_totals),paper_voter_limit,str(agent.get("agent_id") or "Voting Terminal")))
       accepted=cur.fetchone()
       if not accepted:raise ValueError("Paper tally was already submitted by another active session.")
       for election,cid,name,votes in entries:
        cur.execute("""INSERT INTO simulation_paper_vote_tallies(
         session_date,election,county,constituency,ward,poll_station,stream,
         candidate_id,candidate_name,paper_votes,submitted_by)
         VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
         (ref["session_date"],election,ref["county"],ref["constituency"],ref["ward"],ref["poll_station"],ref["stream"],
          cid,name,votes,str(agent.get("agent_id") or "Voting Terminal")))
      conn.commit()
     if repairing_empty_submission:invalidate_repository_cache()
     for cache in (_GOV_DASHBOARD_CACHE,_SEN_DASHBOARD_CACHE,_PRES_DASHBOARD_CACHE,_WOMAN_REP_DASHBOARD_CACHE,_MNA_DASHBOARD_CACHE,_MCA_DASHBOARD_CACHE):cache["payload"]=None
     return redirect(url_for("tallies"))
    except Exception as exc:
     app.logger.exception("Paper tally submission failed for %s / %s",ref["poll_station"],ref["stream"])
     error="Paper tally was not saved: "+str(exc)
 response=make_response(render_template("paper_tally.html",ref=ref,sections=sections,
                        existing=existing,csrf_token=csrf,error=error,
                        paper_voter_limit=paper_voter_limit,draft_votes=draft_votes,
                        default_vote="" if request.method=="POST" else "0"))
 response.headers["Cache-Control"]="no-store"
 return response

def populate_report_agents(geo, candidates, party_code=None):
 """Attach the verified station roster to certification rows by public candidate ID."""
 candidates=list(candidates)
 if not candidates:
  return
 roster={}
 status="No agent assigned"
 try:
  if not CANDIDATE_PORTAL_BASE_URL or not CANDIDATE_ELIGIBILITY_TOKEN:
   raise RuntimeError("Candidate Portal service connection is not configured.")
  params={field:geo.get(field,"") for field in
          ("county","constituency","ward","poll_station","poll_station_code")}
  params["party_code"]=party_code or active_report_party_code()
  response=requests.get(
   f"{CANDIDATE_PORTAL_BASE_URL}/api/internal/station-agents",params=params,
   headers={"Authorization":"Bearer "+CANDIDATE_ELIGIBILITY_TOKEN},
   timeout=(2,5),allow_redirects=False,
  )
  response.raise_for_status()
  payload=response.json()
  if not isinstance(payload,dict) or payload.get("ok") is not True or not isinstance(payload.get("agents"),dict):
   raise ValueError("Invalid agent roster response.")
  roster=payload["agents"]
 except (RuntimeError, ValueError, requests.RequestException):
  status="Agent roster unavailable"
  app.logger.warning("Could not load station agent roster for %s",geo.get("poll_station"),exc_info=True)
 for candidate in candidates:
  agent=roster.get(candidate["candidate_id"])
  candidate["agent"]=agent
  candidate["agent_status"]=status


def opening_report_agent_rows(geo,catalog,party_code=None):
 positions=[{"key":key,"title":title,"candidates":catalog.get(key,[])}
            for key,title,_slots in ELECTIONS]
 populate_report_agents(geo,(candidate for pos in positions for candidate in pos["candidates"]),party_code)
 return positions


def reconcile_opening_report_count(row):
 """Repair a stored opening snapshot using evidence dated before opening."""
 snapshot=dict(row)
 if not DATABASE_URL or not snapshot.get("opened_at"):
  return snapshot
 try:
  verified=authoritative_precast_voter_count(snapshot,snapshot["opened_at"])
  saved=snapshot.get("opening_precast_voters")
  count=max(int(saved or 0),verified)
 except Exception:
  app.logger.exception("Could not reconcile pre-existing votes at opening")
  return snapshot
 snapshot.update(opening_precast_voters=count,opening_zero_votes=int(count==0))
 return snapshot


@app.get("/stream/report")
def stream_report():
 ps=request.args.get("poll_station","").strip(); st=request.args.get("stream","").strip()
 report_lock=signed_terminal_cookie_lock()
 if not report_lock:
  report_lock=closed_stream_cookie()
 assigned=report_lock and report_lock.get("poll_station")==ps and report_lock.get("stream")==st
 if not assigned and not repository_admin_logged_in():
  abort(403)
 report_date=report_lock.get("session_date") if assigned else None
 row=stream_session(ps,st,report_date)
 if not row:return redirect(url_for("stream_control",poll_station=ps,stream=st))
 row=reconcile_opening_report_count(row)

 geo={
  "county":row["county"] or "",
  "constituency":row["constituency"] or "",
  "ward":row["ward"] or "",
  "poll_station":row["poll_station"] or "",
  "poll_station_code":row["poll_station_code"] or "",
  "stream":row["stream"] or ""
 }

 candidate_error=""
 try:
  catalog=candidate_portal_catalog(geo)
 except Exception as exc:
  catalog={k:[] for k,_,_ in ELECTIONS}
  candidate_error=f"Registered candidate names could not be loaded from the Candidate Registration Portal: {exc}"

 position_rows=opening_report_agent_rows(geo,catalog)

 # Idempotent safety retry: opening normally deposits in the background as
 # soon as it succeeds. Viewing the certificate repairs a transient repository
 # failure without producing a duplicate row.
 defer_opening_report_deposit({key:row[key] for key in (
  "session_date","county","constituency","ward","poll_station","stream",
  "opened_at","opening_precast_voters","opening_lat","opening_lon","opening_accuracy","poll_station_code"
 )})

 opening_email_token=None
 if assigned and signed_terminal_cookie_lock() and row["opened_at"]:
  opening_email_token=session.setdefault("opening_email_csrf",secrets.token_urlsafe(32))
 return render_template("stream_report.html",row=row,opening_email_token=opening_email_token,
  open_time=VOTING_OPEN_TIME,
  report_header_image_url=REPORT_HEADER_IMAGE_URL,
  open_ok=time_status(row["opened_at"],VOTING_OPEN_TIME),
  opening_check=opening_time_check(row["opened_at"],VOTING_OPEN_TIME),
  position_rows=position_rows,
  candidate_error=candidate_error),200,{"Cache-Control":"private, no-store"}

def voting_stream_ready():
 lock=terminal_lock()
 if not lock:
  return False,None,None
 agent=current_agent_access()
 if not agent or norm_key(lock.get("poll_station"))!=norm_key(agent.get("poll_station")) or norm_key(lock.get("stream"))!=norm_key(agent.get("stream")):
  return False,lock,None
 try:row,_changed=sync_local_stream_session(lock)
 except Exception:row=stream_session(lock.get("poll_station",""),lock.get("stream",""),lock.get("session_date"))
 if not row or not row["opened_at"] or row["closed_at"]:
  return False,lock,row
 # A previous/stale device lock is not active for voter entry.
 # It becomes active only after this device resets and opens a new stream.
 # The activation is stored in a signed cookie, not the voter session.
 if not terminal_active_after_reset(lock):
  return False,lock,row
 return True,lock,row

@app.get("/")
@agent_access_required
def home():
 if (current_agent_access() or {}).get("voting_method")=="paper":
  return redirect(url_for("stream_control"))
 if (current_agent_access() or {}).get("voting_method")!="electronic":
  return Response("Station voting method is missing. Reset and pair the terminals again.",status=409)
 session.pop("post_reset_new_stream_locked",None)
 ready,lock,row=voting_stream_ready()
 return render_template("voting_terminal_ribbon.html",stream_ready=ready,stream_row=row)

@app.get("/next-voter")
@agent_access_required
def next_voter():
 """Remove the completed voter's private state without touching stream cookies."""
 for key in (
  "pending_voter_id","membership_serial_no","membership_submission_id","membership_verified",
  "membership_station_match","membership_station","entrance_approval_checked",
  "entrance_approval","entrance_approval_consumed","geo","voter_id","choices",
  "completed"
 ):
  session.pop(key,None)
 response=redirect(url_for("home"))
 response.headers["Cache-Control"]="no-store"
 return response

@app.post("/start")
@agent_access_required
@electronic_ballot_required
def start():
 ready,lock,ss=voting_stream_ready()
 if not ready:
  return render_template(
   "voting_terminal_ribbon.html",
   stream_ready=False,
   stream_row=ss,
   error="Serial-number entry is blocked until this computer has been assigned to an opened voting stream and the pre-opening report has been generated."
  )

 serial_no=request.form.get("serial_no","").strip()
 if not serial_no:
  return render_template("voting_terminal_ribbon.html",stream_ready=True,stream_row=ss,error="Enter the voter's membership serial number or National ID.")
 geo={k:lock.get(k,"") for k in ("session_date","county","constituency","ward","poll_station","stream")}

 try:
  row=lookup_member_for_verification(serial_no)
 except Exception as e:
  return render_template("voting_terminal_ribbon.html",error=f"Unable to verify voter from the membership lookup sources: {e}")
 if not row:
  return render_template("voting_terminal_ribbon.html",stream_ready=True,stream_row=ss,error=f"No voter record was found for membership serial number or National ID {serial_no}.")

 member=member_view(row)
 voter=clean_national_id(member.get("national_id"))
 if not voter:
  return render_template("voting_terminal_ribbon.html",error="The matched membership record has no valid National ID and cannot proceed to voting.")

 previous=previous_vote(voter)
 if previous:
  return render_template("voting_terminal_ribbon.html",error=already_voted_message(voter,previous["poll_station"],previous["stream"]))

 try:
  entrance_ok,entrance_message,entrance_approval=entrance_approval_status(voter,geo.get("poll_station",""),geo.get("stream",""))
 except Exception as e:
  return render_template("voting_terminal_ribbon.html",stream_ready=True,stream_row=ss,error=f"Unable to check entrance approval: {e}")
 if not entrance_ok:
  return render_template("voting_terminal_ribbon.html",stream_ready=True,stream_row=ss,error=f"VOTING NOT ALLOWED: {entrance_message}")

 membership_station = member.get("polling_station_key") or member.get("polling_station_label") or ""
 locked_station = geo.get("poll_station","")
 station_match = bool(membership_station and locked_station and station_key(membership_station)==station_key(locked_station))

 clear_voter_state()
 session["pending_voter_id"]=voter
 session["membership_serial_no"]=member.get("serial_no") or serial_no
 session["membership_submission_id"]=member["submission_id"]
 session["membership_verified"]=True
 session["membership_station_match"]=station_match
 session["membership_station"]=membership_station
 session["entrance_approval_checked"]=True
 session["entrance_approval"]=entrance_approval
 session["geo"]=geo
 return begin_verified_ballot()

@app.post("/membership/confirm")
@agent_access_required
@electronic_ballot_required
def confirm_member():
 return begin_verified_ballot()


def begin_verified_ballot():
 """Claim entrance approval before redirecting to the first ballot."""
 if not session.get("membership_verified") or not session.get("pending_voter_id"):
  return redirect(url_for("home"))
 if not session.get("membership_station_match"):
  geo=session.get("geo",{})
  voter=session.get("pending_voter_id")
  try:
   row=lookup_member(voter)
   member=member_view(row) if row else {}
  except Exception:
   member={}
  return render_template(
   "member_verify.html",
   member=member,
   geo=geo,
   station_match=False,
   error="VOTING NOT ALLOWED: the polling station recorded in the ODM Membership Registration Database does not match this terminal's locked polling station."
  )
 voter=session.get("pending_voter_id")
 previous=previous_vote(voter)
 if previous:
  clear_voter_state()
  return render_template("voting_terminal_ribbon.html",error=already_voted_message(voter,previous["poll_station"],previous["stream"]))
 geo=session.get("geo",{})
 lock=terminal_lock()
 if not lock or any(geo.get(k,"")!=lock.get(k,"") for k in ("session_date","county","constituency","ward","poll_station","stream")):
  clear_voter_state()
  return render_template("voting_terminal_ribbon.html",error="Terminal stream verification changed. Restart voter verification.")
 ss=stream_session(geo.get("poll_station",""),geo.get("stream",""),geo.get("session_date"))
 if not ss or ss["closed_at"]:
  clear_voter_state()
  return render_template("voting_terminal_ribbon.html",error="This stream is not open for simulated voting.")
 if not session.get("entrance_approval_checked") or not session.get("entrance_approval"):
  clear_voter_state()
  return render_template("voting_terminal_ribbon.html",error="Entrance approval was not checked. Restart voter verification.")
 try:
  approval_claimed,approval_message=consume_entrance_approval(voter,geo.get("poll_station",""),geo.get("stream",""))
 except Exception as e:
  return render_template("voting_terminal_ribbon.html",stream_ready=True,stream_row=ss,error=f"Unable to claim entrance approval: {e}")
 if not approval_claimed:
  clear_voter_state()
  return render_template("voting_terminal_ribbon.html",error=f"VOTING NOT ALLOWED: {approval_message}")
 session["voter_id"]=voter
 session["entrance_approval_consumed"]=True
 session["choices"]={}
 session.pop("pending_voter_id",None)
 return redirect(url_for("ballot",step=0))

@app.post("/membership/cancel")
@agent_access_required
def cancel_member():
 keep_geo=session.get("geo")
 clear_voter_state()
 return redirect(url_for("home"))

@app.get("/membership-photo/<submission_id>/<kind>")
def membership_photo(submission_id,kind):
 if kind not in ("id","passport"):
  return Response(status=404)
 if str(session.get("membership_submission_id"))!=str(submission_id):
  return Response(status=403)
 try:
  if str(submission_id).startswith("membership-csv:"):
   national_id=str(submission_id).split(":",1)[1]
   row=_membership_csv_row(national_id) or {}
   filename=field(row,"basics/id_photo" if kind=="id" else "basics/passport_photo")
   item=_MEMBERSHIP_CSV_CACHE["media"].get(filename.replace("\\","/").split("/")[-1].lower()) if filename else None
   media=item.get("content") if item else None
  else:
   row=submission_detail(submission_id)
   media=attachment_url(row,kind)
  if not media:
   return Response(status=404)
  r=requests.get(media,headers=kobo_headers(),timeout=25,stream=True)
  r.raise_for_status()
  return Response(r.iter_content(chunk_size=65536),
                  content_type=r.headers.get("Content-Type","image/jpeg"))
 except Exception:
  return Response(status=404)

@app.get("/membership/my-photo/<kind>")
def membership_self_photo(kind):
 """Privately preview the signed-in member's saved Kobo media image."""
 if kind not in ("id","passport"):
  return Response(status=404)
 national_id=clean_national_id(session.get("membership_member_id"))
 if not national_id:
  return Response(status=403)
 try:
  current=membership_source_row(national_id) or {}
  latest=latest_membership_request(national_id)
  values=dict(current)
  if latest and latest.get("request_data"):
   if not current:
    values.update(latest["request_data"])
   elif not str(values.get("member_passport_photo") or "").strip():
    values["member_passport_photo"]=latest["request_data"].get("member_passport_photo") or ""
  if not str(values.get("member_passport_photo") or "").strip():
   try:
    values["member_passport_photo"]=(_load_membership_csv().get(national_id) or {}).get("member_passport_photo") or ""
   except Exception:
    pass
  key="member_id_photo" if kind=="id" else "member_passport_photo"
  photo_ref=str(values.get(key) or "").strip()
  if photo_ref.lower().startswith(("https://","http://")):
   media=photo_ref
  else:
   # The master register stores the Kobo media filename, not its download URL.
   # Refreshing the membership CSV/media index resolves that filename after a
   # new upload or process restart; otherwise the cache may still be empty.
   _load_membership_csv()
   filename=photo_ref.replace("\\","/").split("/")[-1]
   item=_MEMBERSHIP_CSV_CACHE["media"].get(filename.lower()) if filename else None
   media=item.get("content") if item else None
   # Legacy Kobo photographs may be submission attachments rather than form
   # media files. Resolve the member's latest attachment when no media-file
   # match exists.
   if not media:
    kobo_row=_lookup_member_kobo(national_id)
    media=attachment_url(kobo_row or {},kind)
  if not media:
   return Response(status=404)
  response=requests.get(media,headers=kobo_headers(),timeout=25,stream=True)
  response.raise_for_status()
  return Response(response.iter_content(chunk_size=65536),
                  content_type=response.headers.get("Content-Type","image/jpeg"),
                  headers={"Cache-Control":"private, no-store"})
 except Exception:
  app.logger.exception("Membership self-service photo preview failed")
  return Response(status=404)

@app.route("/ballot/<int:step>",methods=["GET","POST"])
@agent_access_required
@electronic_ballot_required
def ballot(step):
 if "voter_id" not in session:return redirect(url_for("home"))
 try:
  contests=electronic_ballot_contests(session.get("geo",{}))
 except Exception:
  return ballot_catalogue_unavailable()
 if not contests:return Response("No active candidates are available for this terminal.",status=409)
 if step>=len(contests):return redirect(url_for("review"))
 election=contests[step]
 choices=dict(session.get("choices",{}))
 if request.method=="POST":
  selected_id=request.form.get("candidate","").strip()
  valid_action=request.form.get("action","choose")=="choose"
  selected=next((candidate for candidate in election["candidates"]
                 if candidate["candidate_id"]==selected_id),None) if valid_action else None
  if not selected:
   return render_template("ballot.html",e=election,step=step,total=len(contests),
                          error="Choose one registered candidate before continuing.",selected=None),400
  choices[election["key"]]={"candidate_id":selected["candidate_id"]}
  session["choices"]=choices
  if step+1<len(contests):return redirect(url_for("ballot",step=step+1))
  return redirect(url_for("review"))
 saved=choices.get(election["key"],{})
 selected_id=saved.get("candidate_id") if isinstance(saved,dict) else None
 return render_template("ballot.html",e=election,step=step,total=len(contests),selected=selected_id)


@app.get("/review")
@agent_access_required
@electronic_ballot_required
def review():
 if "voter_id" not in session:return redirect(url_for("home"))
 geo=session.get("geo",{})
 try:
  contests=electronic_ballot_contests(geo)
 except Exception:
  return ballot_catalogue_unavailable()
 if not contests:return Response("No active candidates are available for this terminal.",status=409)
 choices,missing=validate_ballot_choices(contests,session.get("choices",{}))
 if missing is not None:return redirect(url_for("ballot",step=missing))
 return render_template("review.html",elections=contests,choices=choices,geo=geo,
                        voter_id=session["voter_id"],error=session.pop("cast_error",None))


@app.post("/cast")
@agent_access_required
@electronic_ballot_required
def cast():
 if "voter_id" not in session:return redirect(url_for("home"))
 geo=session["geo"]
 ready,lock,_=voting_stream_ready()
 if not ready or any(norm_key(lock.get(key))!=norm_key(geo.get(key))
                     for key in ("session_date","county","constituency","ward","poll_station","stream")):
  return Response("The ballot no longer matches an open stream on this terminal.",status=409)
 try:
  contests=electronic_ballot_contests(geo)
 except Exception:
  return ballot_catalogue_unavailable()
 if not contests:return Response("No active candidates are available for this terminal.",status=409)
 choices,missing=validate_ballot_choices(contests,session.get("choices",{}))
 if missing is not None:return redirect(url_for("ballot",step=missing))
 c=con(); voter=session["voter_id"]
 existing=c.execute("SELECT poll_station, stream FROM demo_votes WHERE voter_session=? LIMIT 1",(voter,)).fetchone()
 if existing:
  c.close()
  clear_voter_state()
  return render_template("voting_terminal_ribbon.html",error=already_voted_message(voter,existing["poll_station"],existing["stream"]))
 prepared=[]; session_date=geo.get("session_date") or today_iso(); recorded_at=kenya_now().isoformat(timespec="seconds")
 try:
  for e in contests:
   picked=choices[e["key"]]
   event_id=secrets.token_hex(24)
   row=(event_id,session_date,e["key"],picked.get("candidate_id",""),picked["name"],
        geo["county"],geo["constituency"],geo["ward"],geo["poll_station"],geo["stream"],recorded_at)
   prepared.append(row)
   c.execute("""INSERT INTO demo_votes(
    voter_session,election,candidate,candidate_id,candidate_name,county,constituency,ward,poll_station,stream,
    dashboard_event_id,dashboard_mirrored,session_date
   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
    (voter,e["key"],picked.get("slot",0),picked.get("candidate_id",""),picked["name"],
     geo["county"],geo["constituency"],geo["ward"],geo["poll_station"],geo["stream"],event_id,0,session_date))

  # The anonymous result events and identifiable already-voted marker commit in
  # one PostgreSQL transaction. A failure rolls back both and leaves Review open.
  init_dashboard_db(); init_voter_access_db()
  with central_control_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""SELECT closed_at,released_at,owner_token_hash FROM simulation_terminal_locks
                   WHERE session_date=%s AND poll_station=%s AND stream=%s FOR UPDATE""",
                (session_date,geo["poll_station"],geo["stream"]))
    open_stream_lock=cur.fetchone()
    if not open_stream_lock or open_stream_lock.get("closed_at") or open_stream_lock.get("released_at"):
     raise ValueError("The stream is no longer open. This ballot was not saved.")
    owner=request.cookies.get(TERMINAL_OWNER_COOKIE,"")
    if not owner or not hmac.compare_digest(open_stream_lock.get("owner_token_hash") or "",token_hash(owner)):
     raise ValueError("This Voting Terminal no longer owns the stream. This ballot was not saved.")
    cur.execute("""INSERT INTO voter_status(election_id,national_id)
                   VALUES(%s,%s) ON CONFLICT(election_id,national_id) DO NOTHING""",
                (ELECTION_ID,voter))
    cur.execute("""SELECT voted_at,voted_at_station FROM voter_status
                   WHERE election_id=%s AND national_id=%s FOR UPDATE""",
                (ELECTION_ID,voter))
    status=cur.fetchone()
    if status and status.get("voted_at"):
     raise ValueError(already_voted_message(voter,status.get("voted_at_station") or geo.get("poll_station"),geo.get("stream")))
    for row in prepared:
     cur.execute("""INSERT INTO simulation_dashboard_vote_events(
                     event_id,session_date,election,candidate_id,candidate_name,county,constituency,ward,poll_station,stream,recorded_at)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT(event_id) DO NOTHING""",row)
    cur.execute("""UPDATE voter_status SET voted_at=NOW(),voted_at_station=%s,verified_by=%s
                   WHERE election_id=%s AND national_id=%s""",
                (geo.get("poll_station",""),"ELECTRONIC_BALLOT",ELECTION_ID,voter))
    # Check the database clock after any lock waits and just before commit.
    cur.execute("""SELECT clock_timestamp() >=
                   ((%s::date + time '19:00') AT TIME ZONE 'Africa/Nairobi') AS past_cutoff""",
                (session_date,))
    if cur.fetchone()["past_cutoff"]:
     raise ValueError(ELECTRONIC_CLOSE_NOTICE+" This ballot was not saved.")
   conn.commit()
  c.execute("UPDATE demo_votes SET dashboard_mirrored=1 WHERE voter_session=?",(voter,))
  c.commit()
 except Exception as exc:
  try:c.rollback()
  except Exception:pass
  app.logger.error("Ballot transaction rejected for %s: %s",voter,exc)
  session["cast_error"]="BALLOT NOT SAVED: the central tally database did not confirm all required selections together. No partial ballot was accepted by this attempt. Please retry Save Simulated Ballot Set. " + str(exc)
  return redirect(url_for("review"))
 finally:
  c.close()
 for cache in (_GOV_DASHBOARD_CACHE,_SEN_DASHBOARD_CACHE,_PRES_DASHBOARD_CACHE,
               _WOMAN_REP_DASHBOARD_CACHE,_MNA_DASHBOARD_CACHE,_MCA_DASHBOARD_CACHE):
  cache["payload"]=None
 _REGISTER_SUMMARY_CACHE.clear()
 session["completed"]=True
 return redirect(url_for("complete"))



def sync_unmirrored_votes_to_dashboard():
 """
 Mirror completed simulation ballot rows into PostgreSQL for the read-only live dashboard.
 The mirror is anonymous: it stores only election/candidate/geography plus a random event id.
 Event IDs make retries idempotent, so a temporary database error cannot double-count a row.
 """
 if not DATABASE_URL:
  return 0
 init_universal_reset_db()
 try:
  with central_control_db() as guard:
   guard_reset_writes(guard)
   return mirror_unmirrored_votes()
 except UniversalResetInProgress:
  return 0


def mirror_unmirrored_votes():
 init_dashboard_db()
 c=con()
 rows=c.execute("""
  SELECT id,election,candidate_id,candidate_name,county,constituency,ward,poll_station,stream,dashboard_event_id,session_date
  FROM demo_votes
  WHERE COALESCE(dashboard_mirrored,0)=0
  ORDER BY id
 """).fetchall()
 if not rows:
  c.close()
  return 0
 prepared=[]
 now=kenya_now().isoformat(timespec="seconds")
 try:
  for r in rows:
   event_id=(r["dashboard_event_id"] or "").strip() or secrets.token_hex(24)
   if not r["dashboard_event_id"]:
    c.execute("UPDATE demo_votes SET dashboard_event_id=? WHERE id=?",(event_id,r["id"]))
   prepared.append((
    event_id,(r["session_date"] or today_iso()),r["election"] or "",r["candidate_id"] or "",r["candidate_name"] or "",
    r["county"] or "",r["constituency"] or "",r["ward"] or "",r["poll_station"] or "",r["stream"] or "",now,r["id"]
   ))
  c.commit()
  with lock_db() as conn:
   with conn.cursor() as cur:
    for row in prepared:
     cur.execute("""
      INSERT INTO simulation_dashboard_vote_events(
       event_id,session_date,election,candidate_id,candidate_name,county,constituency,ward,poll_station,stream,recorded_at
      ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
      ON CONFLICT(event_id) DO NOTHING
     """,row[:-1])
   conn.commit()
  c.executemany("UPDATE demo_votes SET dashboard_mirrored=1 WHERE id=?",[(row[-1],) for row in prepared])
  c.commit()
  return len(prepared)
 finally:
  c.close()

def defer_dashboard_sync():
 """Mirror dashboard events without delaying completion or Next Voter."""
 global _DASHBOARD_SYNC_RUNNING
 with _DASHBOARD_SYNC_LOCK:
  if _DASHBOARD_SYNC_RUNNING:
   return
  _DASHBOARD_SYNC_RUNNING=True

 def worker():
  global _DASHBOARD_SYNC_RUNNING
  try:
   with app.app_context():
    sync_unmirrored_votes_to_dashboard()
  except Exception as exc:
   app.logger.warning("Background dashboard mirror sync deferred: %s",exc)
  finally:
   with _DASHBOARD_SYNC_LOCK:
    _DASHBOARD_SYNC_RUNNING=False

 threading.Thread(target=worker,name="dashboard-vote-sync",daemon=True).start()


def dashboard_election_aliases(election):
 """Return canonical and legacy keys used by earlier training-ballot builds."""
 if election=="woman_rep":
  return (
   "woman_rep","women_rep","woman-rep","women-rep",
   "womanrep","womenrep",
   "woman-representative","women-representative",
   "woman_representative","women_representative",
   "woman representative","women representative",
   "woman rep","women rep"
  )
 return (election,)


def _certified_dashboard_snapshot(election):
 """Return the latest formal result for every submitted stream in one contest.

 A deposited closing report writes the final electronic + paper tally to
 simulation_certified_stream_tallies.  This is the authoritative result and
 must remain visible even after terminal locks are released or reset. Streams
 may close on different calendar dates, so never restrict the feed to one
 global MAX(session_date).  Select the newest certified version independently
 for each full polling-station stream identity.
 """
 if not DATABASE_URL:
  return None
 aliases=dashboard_election_aliases(election)
 init_terminal_lock_db();init_repository_db()
 try:
  with repository_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""WITH stream_versions AS (
                    SELECT session_date,election,county,constituency,ward,
                           poll_station,stream,MAX(certified_at) AS certified_at
                    FROM simulation_certified_stream_tallies
                    WHERE LOWER(election)=ANY(%s)
                    GROUP BY session_date,election,county,constituency,ward,
                             poll_station,stream
                   ), latest_streams AS (
                    SELECT DISTINCT ON (
                      LOWER(TRIM(county)),LOWER(TRIM(constituency)),
                      LOWER(TRIM(ward)),LOWER(TRIM(poll_station)),LOWER(TRIM(stream))
                    ) session_date,election,county,constituency,ward,poll_station,
                      stream,certified_at
                    FROM stream_versions
                    ORDER BY LOWER(TRIM(county)),LOWER(TRIM(constituency)),
                      LOWER(TRIM(ward)),LOWER(TRIM(poll_station)),LOWER(TRIM(stream)),
                      session_date DESC,certified_at DESC
                   ), stream_methods AS (
                    SELECT s.*,COALESCE(l.voting_method='electronic' AND l.closed_at IS NOT NULL
                      AND l.cumulative_certified_close=l.closed_at || '|v2',FALSE) AS cumulative_electronic
                    FROM latest_streams s LEFT JOIN simulation_terminal_locks l
                      USING(session_date,poll_station,stream)
                   ), certified_votes AS (
                    SELECT t.session_date,s.election,t.county,t.constituency,t.ward,t.poll_station,t.stream,
                           t.candidate_id,MAX(t.candidate_name) AS candidate_name,SUM(t.votes) AS n,
                           BOOL_OR(s.cumulative_electronic) AS cumulative_electronic
                    FROM simulation_certified_stream_tallies t
                    JOIN stream_methods s
                      ON t.session_date=s.session_date AND t.election=s.election
                     AND t.county=s.county AND t.constituency=s.constituency AND t.ward=s.ward
                     AND t.poll_station=s.poll_station AND t.stream=s.stream
                    GROUP BY t.session_date,s.election,t.county,t.constituency,t.ward,t.poll_station,
                             t.stream,t.candidate_id
                   ), source_votes AS (
                    SELECT s.session_date,e.county,e.constituency,e.ward,e.poll_station,e.stream,e.candidate_id,
                           COUNT(*) AS electronic_votes,0 AS paper_votes
                    FROM simulation_dashboard_vote_events e
                    JOIN stream_methods s ON e.session_date<=s.session_date AND e.county=s.county
                      AND e.constituency=s.constituency AND e.ward=s.ward AND e.poll_station=s.poll_station AND e.stream=s.stream
                    WHERE NOT s.cumulative_electronic AND LOWER(e.election)=ANY(%s)
                    GROUP BY s.session_date,e.county,e.constituency,e.ward,e.poll_station,e.stream,e.candidate_id
                    UNION ALL
                    SELECT p.session_date,p.county,p.constituency,p.ward,p.poll_station,p.stream,p.candidate_id,
                           0 AS electronic_votes,SUM(p.paper_votes) AS paper_votes
                    FROM simulation_paper_vote_tallies p
                    JOIN stream_methods s USING (session_date,county,constituency,ward,poll_station,stream)
                    WHERE NOT s.cumulative_electronic AND LOWER(p.election)=ANY(%s)
                    GROUP BY p.session_date,p.county,p.constituency,p.ward,p.poll_station,p.stream,p.candidate_id
                   ), method_totals AS (
                    SELECT session_date,county,constituency,ward,poll_station,stream,candidate_id,
                           SUM(electronic_votes) AS electronic_votes,SUM(paper_votes) AS paper_votes
                    FROM source_votes GROUP BY session_date,county,constituency,ward,poll_station,stream,candidate_id
                   )
                   SELECT t.*,CASE WHEN t.cumulative_electronic THEN t.n
                                   WHEN t.n=COALESCE(m.electronic_votes+m.paper_votes,0)
                                   THEN COALESCE(m.electronic_votes,0) END AS electronic_votes,
                              CASE WHEN t.cumulative_electronic THEN 0
                                   WHEN t.n=COALESCE(m.electronic_votes+m.paper_votes,0)
                                   THEN COALESCE(m.paper_votes,0) END AS paper_votes
                   FROM certified_votes t LEFT JOIN method_totals m
                     USING (session_date,county,constituency,ward,poll_station,stream,candidate_id)""",
                (list(aliases),list(aliases),list(aliases)))
    rows=list(cur.fetchall())
    if not rows:
     return None
    cur.execute("""WITH stream_versions AS (
                    SELECT session_date,election,county,constituency,ward,
                           poll_station,stream,MAX(certified_at) AS certified_at
                    FROM simulation_certified_stream_tallies
                    WHERE LOWER(election)=ANY(%s)
                    GROUP BY session_date,election,county,constituency,ward,
                             poll_station,stream
                   )
                   SELECT DISTINCT ON (
                     LOWER(TRIM(county)),LOWER(TRIM(constituency)),
                     LOWER(TRIM(ward)),LOWER(TRIM(poll_station)),LOWER(TRIM(stream))
                   ) session_date,county,constituency,ward,poll_station,stream,
                     certified_at AS locked_at,NULL::TEXT AS released_at,
                     certified_at AS closed_at
                   FROM stream_versions
                   ORDER BY LOWER(TRIM(county)),LOWER(TRIM(constituency)),
                     LOWER(TRIM(ward)),LOWER(TRIM(poll_station)),LOWER(TRIM(stream)),
                     session_date DESC,certified_at DESC""",(list(aliases),))
    certified_streams=list(cur.fetchall())
    cur.execute("""SELECT DISTINCT ON (
                     LOWER(TRIM(county)),LOWER(TRIM(constituency)),
                     LOWER(TRIM(ward)),LOWER(TRIM(poll_station)),LOWER(TRIM(stream))
                   ) session_date,county,constituency,ward,poll_station,
                     stream,locked_at,released_at,closed_at
                   FROM simulation_terminal_locks
                   ORDER BY LOWER(TRIM(county)),LOWER(TRIM(constituency)),
                     LOWER(TRIM(ward)),LOWER(TRIM(poll_station)),LOWER(TRIM(stream)),
                     COALESCE(closed_at,locked_at) DESC,session_date DESC""")
    stored_locks=list(cur.fetchall())
  by_stream={
   (norm_key(r.get("county")),norm_key(r.get("constituency")),
    norm_key(r.get("ward")),norm_key(r.get("poll_station")),norm_key(r.get("stream"))):r
   for r in stored_locks
  }
  for row in certified_streams:
   key=(norm_key(row.get("county")),norm_key(row.get("constituency")),
        norm_key(row.get("ward")),norm_key(row.get("poll_station")),norm_key(row.get("stream")))
   existing=by_stream.get(key)
   if not existing or not existing.get("closed_at"):
    by_stream[key]=row
  return rows,list(by_stream.values())
 except Exception as exc:
  app.logger.warning("Certified %s dashboard snapshot unavailable: %s",election,exc)
  return None


def _persistent_dashboard_snapshot(election):
 """Return anonymous dashboard aggregates for an election, with safe fallback behavior.

 If the PostgreSQL mirror is temporarily unavailable or contains no rows while the local
 SQLite ballot store still has votes, return None so the API uses the local fallback.
 If today's mirror is empty after a deploy/date rollover, use the most recent mirrored
 simulation date for that election so previously mirrored training results remain visible.
 """
 if not DATABASE_URL:
  return None
 certified=_certified_dashboard_snapshot(election)
 if certified is not None:
  return certified
 init_dashboard_db();init_repository_db()
 try:
  c=con()
  aliases=dashboard_election_aliases(election)
  marks=','.join('?' for _ in aliases)
  pending=c.execute(f"SELECT 1 FROM demo_votes WHERE LOWER(election) IN ({marks}) AND COALESCE(dashboard_mirrored,0)=0 LIMIT 1",aliases).fetchone()
  local_count=int(c.execute(f"SELECT COUNT(*) FROM demo_votes WHERE LOWER(election) IN ({marks})",aliases).fetchone()[0] or 0)
  c.close()
  if pending:
   sync_unmirrored_votes_to_dashboard()
 except Exception as exc:
  app.logger.warning("%s dashboard mirror sync failed; using local fallback: %s", election, exc)
  return None

 session_date=today_iso()
 try:
  with lock_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""WITH combined AS (
      SELECT county,constituency,ward,poll_station,stream,candidate_id,candidate_name,COUNT(*) AS electronic_votes,0 AS paper_votes
      FROM simulation_dashboard_vote_events WHERE session_date=%s AND LOWER(election)=ANY(%s)
      GROUP BY county,constituency,ward,poll_station,stream,candidate_id,candidate_name
      UNION ALL
      SELECT county,constituency,ward,poll_station,stream,candidate_id,candidate_name,0 AS electronic_votes,SUM(paper_votes) AS paper_votes
      FROM simulation_paper_vote_tallies WHERE session_date=%s AND LOWER(election)=ANY(%s)
      GROUP BY county,constituency,ward,poll_station,stream,candidate_id,candidate_name)
     SELECT county,constituency,ward,poll_station,stream,candidate_id,MAX(candidate_name) AS candidate_name,
       SUM(electronic_votes+paper_votes) AS n,SUM(electronic_votes) AS electronic_votes,SUM(paper_votes) AS paper_votes
     FROM combined GROUP BY county,constituency,ward,poll_station,stream,candidate_id
    """,(session_date,list(aliases),session_date,list(aliases)))
    rows=cur.fetchall()

    # If PostgreSQL is empty but this worker still has local votes, never mask them.
    if not rows and local_count>0:
     return None

    # Across Render deploys the local SQLite file can be fresh/empty while the durable
    # anonymous mirror still has the user's most recent training session. Use that session.
    if not rows:
     cur.execute("""SELECT MAX(session_date) AS d FROM (
       SELECT session_date FROM simulation_dashboard_vote_events WHERE LOWER(election)=ANY(%s)
       UNION ALL SELECT session_date FROM simulation_paper_vote_tallies WHERE LOWER(election)=ANY(%s)
      ) dates""",(list(aliases),list(aliases)))
     latest=cur.fetchone()
     latest_date=(latest.get("d") if latest else None) if hasattr(latest,'get') else (latest[0] if latest else None)
     if latest_date:
      session_date=str(latest_date)
      cur.execute("""WITH combined AS (
       SELECT county,constituency,ward,poll_station,stream,candidate_id,candidate_name,COUNT(*) AS electronic_votes,0 AS paper_votes
       FROM simulation_dashboard_vote_events WHERE session_date=%s AND LOWER(election)=ANY(%s)
       GROUP BY county,constituency,ward,poll_station,stream,candidate_id,candidate_name
       UNION ALL
       SELECT county,constituency,ward,poll_station,stream,candidate_id,candidate_name,0 AS electronic_votes,SUM(paper_votes) AS paper_votes
       FROM simulation_paper_vote_tallies WHERE session_date=%s AND LOWER(election)=ANY(%s)
       GROUP BY county,constituency,ward,poll_station,stream,candidate_id,candidate_name)
       SELECT county,constituency,ward,poll_station,stream,candidate_id,MAX(candidate_name) AS candidate_name,
       SUM(electronic_votes+paper_votes) AS n,SUM(electronic_votes) AS electronic_votes,SUM(paper_votes) AS paper_votes
       FROM combined GROUP BY county,constituency,ward,poll_station,stream,candidate_id
      """,(session_date,list(aliases),session_date,list(aliases)))
      rows=cur.fetchall()

    cur.execute("""
     SELECT session_date,county,constituency,ward,poll_station,stream,locked_at,released_at,closed_at
     FROM simulation_terminal_locks
     WHERE session_date=%s
     ORDER BY COALESCE(closed_at,locked_at) DESC
    """,(session_date,))
    locks=cur.fetchall()
  return rows,locks
 except Exception as exc:
  app.logger.warning("%s persistent dashboard read failed; using local fallback: %s", election, exc)
  return None


def persistent_presidential_dashboard_snapshot():
 return _persistent_dashboard_snapshot("president")


def persistent_gubernatorial_dashboard_snapshot():
 return _persistent_dashboard_snapshot("governor")


def persistent_senatorial_dashboard_snapshot():
 return _persistent_dashboard_snapshot("senator")


def persistent_mna_dashboard_snapshot():
 return _persistent_dashboard_snapshot("mna")


def persistent_mca_dashboard_snapshot():
 return _persistent_dashboard_snapshot("mca")


def persistent_woman_rep_dashboard_snapshot():
 return _persistent_dashboard_snapshot("woman_rep")

def dashboard_api_authorized():
 supplied=request.headers.get("X-Dashboard-Key","")
 return bool(DASHBOARD_API_KEY and supplied and hmac.compare_digest(supplied,DASHBOARD_API_KEY))

_DASHBOARD_REGISTER_READ_AT = 0.0
_DASHBOARD_REGISTER_READ_LOCK = threading.Lock()

def refresh_dashboard_register_cache():
 global _DASHBOARD_REGISTER_READ_AT
 if time.monotonic()-_DASHBOARD_REGISTER_READ_AT < 15 or not _DASHBOARD_REGISTER_READ_LOCK.acquire(blocking=False):
  return
 _DASHBOARD_REGISTER_READ_AT=time.monotonic()

 def refresh():
  try:
   load_registered_tally_cache()
  finally:
   _DASHBOARD_REGISTER_READ_LOCK.release()
 threading.Thread(target=refresh,name="dashboard-register-refresh",daemon=True).start()


def dashboard_registered_metadata():
 # Read the durable aggregate off the request path, including on cache hits.
 refresh_dashboard_register_cache()
 # On the first dashboard request per worker, warm the combined register in the background.
 if not _REGISTERED_TOTAL_CACHE.get("breakdown"):
  refresh_registered_tallies_background()
 return {
  "registered_voters_source":"postgresql_master_register_plus_kobo_membership_csv" if master_register.configured() else "kobo_membership_registration_csv",
  "registered_voter_breakdown":list(_REGISTERED_TOTAL_CACHE.get("breakdown") or []),
  "registered_voter_components":{
   "database_records":int(_REGISTERED_TOTAL_CACHE.get("database_records") or 0),
   "kobo_records":int(_REGISTERED_TOTAL_CACHE.get("kobo_records") or 0),
   "overlap_records":int(_REGISTERED_TOTAL_CACHE.get("overlap_records") or 0),
   "kobo_only_records":int(_REGISTERED_TOTAL_CACHE.get("kobo_only_records") or 0),
   "combined_unique_records":int(_REGISTERED_TOTAL_CACHE.get("value") or 0),
   "refreshing":bool(_REGISTERED_TOTAL_REFRESH_RUNNING),
   "source_errors":list(_REGISTERED_TOTAL_CACHE.get("errors") or []),
  },
  "expected_streams_source":"voting_system_county_main_csv",
  "expected_streams_total":sum(len(rows) for rows in _hierarchy_cache()["streams"].values()),
 }

def with_current_registered_metadata(payload):
 """Refresh only register totals inside a cached vote payload.

 Vote aggregation remains cached for speed, but electorate counts must always
 match the current voters register, including changes made by another worker.
 """
 result=copy.deepcopy(payload or {})
 result.update(dashboard_registered_metadata())
 totals=dict(result.get("totals") or {})
 totals["registered_voters"]=authoritative_registered_total()
 result["totals"]=totals
 return result

def requested_dashboard_party_code():
 """Party requested by a results dashboard; defaults to active branding."""
 code=str(request.args.get("party_code") or active_report_party_code()).strip().upper()
 return code if code in {"ODM","UDA"} else active_report_party_code()

def party_candidate_id_matches(candidate_id,party_code):
 cid=str(candidate_id or "").strip().upper()
 if not cid or cid=="__SKIP__":return False
 # V1.73+ IDs are ODM-CAND-* / UDA-CAND-*. Pre-party candidate IDs belong
 # to the historical ODM dataset and remain visible under ODM.
 return cid.startswith("UDA-") if party_code=="UDA" else not cid.startswith("UDA-")

def add_candidate_vote_methods(stream,candidate_id,row):
 methods=stream.setdefault("candidate_vote_methods",{})
 previous=methods.get(candidate_id,(0,0))
 electronic,paper=row["electronic_votes"],row["paper_votes"]
 if previous is None or electronic is None or paper is None:
  methods[candidate_id]=None
 else:
  methods[candidate_id]=(previous[0]+int(electronic),previous[1]+int(paper))


_DASHBOARD_LICENSE_CACHE={"at":0.0,"rows":None}
_DASHBOARD_LICENSE_LOCK=threading.Lock()


def dashboard_license_rows(party_code):
 """Aggregate delivered production licenses by electoral area without exposing purchases."""
 party_code=party_code or active_report_party_code()
 with _DASHBOARD_LICENSE_LOCK:
  cached=_DASHBOARD_LICENSE_CACHE
  now=time.monotonic()
  if cached.get("party")==party_code and now-cached["at"]<15:
   return cached["rows"]
  rows=load_dashboard_license_rows(party_code)
  cached.update(at=now,party=party_code,rows=rows)
  return rows


def load_dashboard_license_rows(party_code):
 if not DATABASE_URL:
  return None
 from terminal_licensing import stream_key
 try:
  init_terminal_lock_db()
  init_repository_db()
  required={key for key,_,_ in ELECTIONS}
  def area_key(county,constituency,ward,station,stream):
   return tuple(station_key(value) for value in (county,constituency,ward,station,stream))

  with central_control_db() as conn, conn.cursor() as cur:
   cur.execute("SELECT to_regclass('terminal_stream_licenses') AS table_name")
   if not cur.fetchone()["table_name"]:
    return {"areas":[],"streams":[]}
   cur.execute("""SELECT DISTINCT child.stream_key
    FROM terminal_stream_licenses child
    JOIN terminal_stream_licenses delivery ON delivery.id=COALESCE(child.bulk_order_id,child.id)
    WHERE child.mode='production' AND child.state='paid' AND child.bulk_stream_keys IS NULL
      AND delivery.mode=child.mode AND delivery.state='paid' AND delivery.emailed_at IS NOT NULL""")
   issued={row["stream_key"] for row in cur.fetchall()}
   if not issued:
    return {"areas":[],"streams":[]}
   cur.execute("""SELECT l.session_date,l.county,l.constituency,l.ward,l.poll_station,
                         l.stream,l.locked_at,l.closed_at,
     ARRAY(SELECT DISTINCT p.election FROM simulation_pdf_reports p
           WHERE p.party_code=%s AND p.session_date=l.session_date
             AND p.county=l.county AND p.constituency=l.constituency AND p.ward=l.ward
             AND p.poll_station=l.poll_station AND p.stream=l.stream
             AND p.closed_at=l.closed_at AND NOT p.withdrawn) AS reports
    FROM simulation_terminal_locks l
    ORDER BY l.session_date DESC,l.locked_at DESC""",(party_code,))
   locks={}
   for row in cur.fetchall():
    key=area_key(row["county"],row["constituency"],row["ward"],row["poll_station"],row["stream"])
    locks.setdefault(key,row)
   cur.execute("""SELECT DISTINCT county,constituency,ward,poll_station,stream
    FROM simulation_opening_pdf_reports WHERE party_code=%s""",(party_code,))
   opening_reports={area_key(row["county"],row["constituency"],row["ward"],row["poll_station"],row["stream"])
                    for row in cur.fetchall()}

  areas={}
  streams=[]
  for assignment in terminal_assignment_rows():
   key=stream_key(assignment)
   if key not in issued:
    continue
   issued.remove(key)
   geo=tuple(assignment.get(field) or "" for field in ("county","constituency","ward"))
   identity=area_key(*geo,assignment["polling_station"],assignment["stream"])
   lock=locks.get(identity)
   if lock and lock["locked_at"] and lock["closed_at"] and required.issubset(lock["reports"]):
    status="used"
   elif (lock and lock["locked_at"]) or identity in opening_reports:
    status="pending"
   else:
    status="unused"
   streams.append(dict(zip(("county","constituency","ward"),geo),
    poll_station=assignment["polling_station"],stream=assignment["stream"],status=status))
   area=areas.setdefault(geo,dict(zip(("county","constituency","ward"),geo),issued=0,used=0,pending=0,unused=0))
   area["issued"]+=1
   area[status]+=1
  if issued:
   app.logger.warning("Dashboard licence counts omit %d delivered keys missing from current stream assignments",len(issued))
  return {"areas":list(areas.values()),"streams":streams}
 except Exception:
  app.logger.exception("Dashboard licence counts could not be loaded")
  return None


def dashboard_vote_methods(payload):
 """Summarize provenance only where it reconciles with the displayed total."""
 streams=payload.get("streams") or []
 totals=payload.setdefault("totals",{})
 for stream in streams:
  methods=stream.pop("candidate_vote_methods",{})
  votes=stream.get("candidate_votes") or {}
  parts=[methods.get(cid) for cid,n in votes.items() if int(n or 0)>0]
  electronic=sum(p[0] for p in parts if p is not None)
  paper=sum(p[1] for p in parts if p is not None)
  total=int(stream.get("candidate_selections") or 0)
  known=all(p is not None for p in parts) and electronic+paper==total
  stream.update(electronic_votes_cast=electronic if known else None,
                paper_votes_cast=paper if known else None,total_votes_cast=total)
 # Use the same issuance count for every contest on a closed stream.
 for stream,issued in zip(streams,stream_ballots_issued(streams)):
  if issued is not None:
   stream["participants"]=max(issued,stream["candidate_selections"])
  stream["ballots_issued"]=issued
  stream["issued_without_counted_vote"]=(issued-stream["candidate_selections"]
    if issued is not None and issued>=stream["candidate_selections"] else None)
 totals["participants"]=sum(int(s.get("participants") or 0) for s in streams)
 for key in ("electronic_votes_cast","paper_votes_cast"):
  totals[key]=sum(stream[key] for stream in streams) if all(stream[key] is not None for stream in streams) else None
 totals["total_votes_cast"]=int(totals.get("candidate_selections") or 0)
 licenses=dashboard_license_rows(payload.get("party_code"))
 payload["license_areas"]=licenses["areas"] if licenses is not None else None
 payload["license_streams"]=licenses["streams"] if licenses is not None else None
 return payload


def party_scoped_dashboard_payload(payload,party_code):
 """Return one party's results without mixing the other party's candidates.

 Historical rows are classified by the permanent candidate-ID prefix. New
 stream payloads may additionally carry party_code. This preserves older ODM
 results and correctly separates UDA-CAND-* votes already recorded.
 """
 result=copy.deepcopy(payload or {});party_code=str(party_code or "ODM").upper()
 result["party_code"]=party_code
 result["candidates"]=[c for c in (result.get("candidates") or [])
  if party_candidate_id_matches(c.get("candidate_id"),party_code)]
 scoped_streams=[]
 for original in result.get("streams") or []:
  item=copy.deepcopy(original);original_votes=dict(item.get("candidate_votes") or {})
  matched={cid:v for cid,v in original_votes.items() if party_candidate_id_matches(cid,party_code)}
  tagged=str(item.get("party_code") or "").strip().upper()
  if original_votes and not matched:continue
  if not original_votes and (tagged or "ODM")!=party_code:continue
  item["party_code"]=tagged or ("UDA" if any(str(cid).upper().startswith("UDA-") for cid in matched) else "ODM")
  item["candidate_votes"]=matched
  for field in ("candidate_names","candidate_counties","candidate_constituencies","candidate_wards","candidate_vote_methods"):
   if isinstance(item.get(field),dict):item[field]={cid:v for cid,v in item[field].items() if cid in matched}
  item["candidate_selections"]=sum(int(v or 0) for v in matched.values())
  scoped_streams.append(item)
 result["streams"]=scoped_streams
 totals=dict(result.get("totals") or {})
 totals["candidate_selections"]=sum(int(s.get("candidate_selections") or 0) for s in scoped_streams)
 totals["skipped"]=sum(int(s.get("skipped") or 0) for s in scoped_streams)
 result["totals"]=totals
 return dashboard_vote_methods(result)

# Very short cache for the gubernatorial feed. This prevents several dashboard browser
# requests from repeating the same PostgreSQL aggregation at the same moment.
_GOV_DASHBOARD_CACHE={"at":0.0,"payload":None}
_GOV_DASHBOARD_CACHE_LOCK=threading.Lock()
GOV_DASHBOARD_CACHE_SECONDS=max(30,int(os.getenv("GOV_DASHBOARD_CACHE_SECONDS","120")))

_PRES_DASHBOARD_CACHE={"at":0.0,"payload":None}
_PRES_DASHBOARD_CACHE_LOCK=threading.Lock()
PRES_DASHBOARD_CACHE_SECONDS=max(30,int(os.getenv("PRES_DASHBOARD_CACHE_SECONDS","120")))

_SEN_DASHBOARD_CACHE={"at":0.0,"payload":None}
_SEN_DASHBOARD_CACHE_LOCK=threading.Lock()
SEN_DASHBOARD_CACHE_SECONDS=max(30,int(os.getenv("SEN_DASHBOARD_CACHE_SECONDS","120")))

_WOMAN_REP_DASHBOARD_CACHE={"at":0.0,"payload":None}
_WOMAN_REP_DASHBOARD_CACHE_LOCK=threading.Lock()
WOMAN_REP_DASHBOARD_CACHE_SECONDS=max(30,int(os.getenv("WOMAN_REP_DASHBOARD_CACHE_SECONDS","120")))

_MNA_DASHBOARD_CACHE={"at":0.0,"payload":None}
_MNA_DASHBOARD_CACHE_LOCK=threading.Lock()
MNA_DASHBOARD_CACHE_SECONDS=max(30,int(os.getenv("MNA_DASHBOARD_CACHE_SECONDS","120")))

_MCA_DASHBOARD_CACHE={"at":0.0,"payload":None}
_MCA_DASHBOARD_CACHE_LOCK=threading.Lock()
MCA_DASHBOARD_CACHE_SECONDS=max(30,int(os.getenv("MCA_DASHBOARD_CACHE_SECONDS","120")))


def _build_woman_rep_dashboard_payload():
 """Aggregate the anonymous Woman Representative simulation vote feed."""
 try:
  persistent=persistent_woman_rep_dashboard_snapshot()
 except Exception as exc:
  app.logger.warning("Persistent woman_rep dashboard snapshot unavailable; using local fallback: %s",exc)
  persistent=None

 if persistent is not None:
  rows,lock_rows=persistent
  sessions=[]
  for r in lock_rows:
   # released_at only means that the terminal/device lock was released.  It does
   # not undo the formal opening of the polling-station stream.  A stream stays
   # OPEN from locked_at until closed_at is recorded.
   opened_at=r.get("locked_at") or ""
   sessions.append({
    "session_date":r.get("session_date") or "",
    "county":r.get("county") or "",
    "constituency":r.get("constituency") or "",
    "ward":r.get("ward") or "",
    "poll_station":r.get("poll_station") or "",
    "stream":r.get("stream") or "",
    "opened_at":opened_at,
    "closed_at":r.get("closed_at") or ""
   })
 else:
  c=con()
  aliases=dashboard_election_aliases("woman_rep")
  marks=','.join('?' for _ in aliases)
  rows=c.execute(f"""
   SELECT county,constituency,ward,poll_station,stream,candidate_id,candidate_name,COUNT(*) AS n,COUNT(*) AS electronic_votes,0 AS paper_votes
   FROM demo_votes
   WHERE LOWER(election) IN ({marks})
   GROUP BY county,constituency,ward,poll_station,stream,candidate_id,candidate_name
   ORDER BY county,constituency,ward,poll_station,stream,candidate_name
  """,aliases).fetchall()
  sessions=c.execute("""
   SELECT session_date,county,constituency,ward,poll_station,stream,opened_at,closed_at
   FROM stream_sessions
   ORDER BY COALESCE(closed_at,opened_at) DESC
  """).fetchall()
  c.close()

 streams={}
 candidate_totals={}
 candidate_counties={}
 participants_total=0

 for r in rows:
  stream_name=(r["stream"] or "").strip()
  if not stream_name:
   continue
  county=(r["county"] or "").strip()
  key=(county,(r["constituency"] or "").strip(),(r["ward"] or "").strip(),(r["poll_station"] or "").strip(),stream_name)
  item=streams.setdefault(key,{
   "county":r["county"] or "",
   "constituency":r["constituency"] or "",
   "ward":r["ward"] or "",
   "poll_station":r["poll_station"] or "",
   "stream":stream_name,
   "candidate_votes":{},
   "candidate_names":{},
   "candidate_counties":{},
   "candidate_selections":0,
   "skipped":0,
   "participants":0
  })
  cid=(r["candidate_id"] or "").strip()
  n=int(r["n"] or 0)
  if cid=="__SKIP__":continue
  item["candidate_votes"][cid]=item["candidate_votes"].get(cid,0)+n
  item["candidate_names"][cid]=(r["candidate_name"] or cid)
  item["candidate_counties"][cid]=county
  item["candidate_selections"]+=n
  add_candidate_vote_methods(item,cid,r)
  candidate_totals[cid]=candidate_totals.get(cid,0)+n
  if county:
   candidate_counties[cid]=county
  item["participants"]+=n
  participants_total+=n

 session_map={}
 for r in sessions:
  stream_name=(r["stream"] or "").strip()
  if not stream_name:
   continue
  key=((r["county"] or "").strip(),(r["constituency"] or "").strip(),(r["ward"] or "").strip(),(r["poll_station"] or "").strip(),stream_name)
  session_map[key]={
   "session_date":r["session_date"] or "",
   "opened_at":r["opened_at"] or "",
   "closed_at":r["closed_at"] or ""
  }
  if key not in streams:
   streams[key]={
    "county":r["county"] or "",
    "constituency":r["constituency"] or "",
    "ward":r["ward"] or "",
    "poll_station":r["poll_station"] or "",
    "stream":stream_name,
    "candidate_votes":{},"candidate_names":{},"candidate_counties":{},
    "candidate_selections":0,"skipped":0,"participants":0
   }

 for key,item in streams.items():
  sess=session_map.get(key,{})
  item["opened_at"]=sess.get("opened_at","")
  item["closed_at"]=sess.get("closed_at","")
  item["session_date"]=sess.get("session_date","")
  item["status"]="CLOSED" if item["closed_at"] else ("OPEN" if item["opened_at"] else "NOT STARTED")

 names={}
 for item in streams.values():
  names.update(item.get("candidate_names",{}))
 event_geo={cid:{"county":candidate_counties.get(cid,"")} for cid in set(names) | set(candidate_totals)}
 candidates=dashboard_candidate_catalog("woman_rep",candidate_totals,names,event_geo)

 return {
  "source":"training_simulation",
 "simulation_only":True,
 "election":"woman_rep",
  **dashboard_registered_metadata(),
  "candidates":candidates,
  "streams":list(streams.values()),
  "totals":{
   "registered_voters":authoritative_registered_total(),
   "candidate_selections":sum(candidate_totals.values()),
   "skipped":0,
   "participants":participants_total
  }
 }


@app.get("/api/dashboard/women-representative")
@app.get("/api/dashboard/woman-representative")
@app.get("/api/dashboard/women-rep")
@app.get("/api/dashboard/woman-rep")
def api_dashboard_woman_rep():
 """Read-only aggregate feed for the Women Representative Simulation Results Dashboard."""
 if not dashboard_api_authorized():
  return jsonify({"error":"Unauthorized"}),401
 party_code=requested_dashboard_party_code();now_ts=time.time()
 cached=_WOMAN_REP_DASHBOARD_CACHE.get("payload")
 if cached is not None and now_ts-float(_WOMAN_REP_DASHBOARD_CACHE.get("at") or 0)<WOMAN_REP_DASHBOARD_CACHE_SECONDS:
  return jsonify(party_scoped_dashboard_payload(with_current_registered_metadata(cached),party_code))
 payload=_build_woman_rep_dashboard_payload()
 with _WOMAN_REP_DASHBOARD_CACHE_LOCK:
  _WOMAN_REP_DASHBOARD_CACHE["payload"]=payload
  _WOMAN_REP_DASHBOARD_CACHE["at"]=time.time()
 return jsonify(party_scoped_dashboard_payload(payload,party_code))

@app.get("/api/dashboard/president")
def api_dashboard_president():
 """
 Read-only aggregate feed for the separate Presidential Simulation Results Dashboard.
 No voter National IDs are returned.
 """
 if not dashboard_api_authorized():
  return jsonify({"error":"Unauthorized"}),401

 now_ts=time.time()
 cached=_PRES_DASHBOARD_CACHE.get("payload")
 if cached is not None and now_ts-float(_PRES_DASHBOARD_CACHE.get("at") or 0)<PRES_DASHBOARD_CACHE_SECONDS:
  return jsonify(dashboard_vote_methods(with_current_registered_metadata(cached)))

 # Prefer the persistent anonymous PostgreSQL mirror so dashboard totals survive
 # Render deploys/restarts and reflect the current simulation across workers/devices.
 try:
  persistent=persistent_presidential_dashboard_snapshot()
 except Exception as exc:
  app.logger.warning("Persistent dashboard snapshot unavailable; using local fallback: %s",exc)
  persistent=None

 if persistent is not None:
  rows,lock_rows=persistent
  sessions=[]
  for r in lock_rows:
   # Releasing a device reservation must not erase the formal stream opening.
   opened_at=r.get("locked_at") or ""
   sessions.append({
    "session_date":r.get("session_date") or "",
    "county":r.get("county") or "",
    "constituency":r.get("constituency") or "",
    "ward":r.get("ward") or "",
    "poll_station":r.get("poll_station") or "",
    "stream":r.get("stream") or "",
    "opened_at":opened_at,
    "closed_at":r.get("closed_at") or ""
   })
 else:
  c=con()
  rows=c.execute("""
   SELECT county,constituency,ward,poll_station,stream,candidate_id,candidate_name,COUNT(*) AS n,COUNT(*) AS electronic_votes,0 AS paper_votes
   FROM demo_votes
   WHERE election='president'
   GROUP BY county,constituency,ward,poll_station,stream,candidate_id,candidate_name
   ORDER BY county,constituency,ward,poll_station,stream,candidate_name
  """).fetchall()
  sessions=c.execute("""
   SELECT session_date,county,constituency,ward,poll_station,stream,opened_at,closed_at
   FROM stream_sessions
   ORDER BY COALESCE(closed_at,opened_at) DESC
  """).fetchall()
  c.close()

 streams={}
 candidate_totals={}
 participants_total=0

 for r in rows:
  stream_name=(r["stream"] or "").strip()
  if not stream_name:
   continue
  # Use the full geographic identity. Stream names are not globally unique in county_main.csv.
  key=((r["county"] or "").strip(),(r["constituency"] or "").strip(),(r["ward"] or "").strip(),(r["poll_station"] or "").strip(),stream_name)
  item=streams.setdefault(key,{
   "county":r["county"] or "",
   "constituency":r["constituency"] or "",
   "ward":r["ward"] or "",
   "poll_station":r["poll_station"] or "",
   "stream":stream_name,
   "candidate_votes":{},
   "candidate_names":{},
   "candidate_selections":0,
   "skipped":0,
   "participants":0
  })
  cid=(r["candidate_id"] or "").strip()
  n=int(r["n"] or 0)
  if cid=="__SKIP__":continue
  item["candidate_votes"][cid]=item["candidate_votes"].get(cid,0)+n
  item["candidate_names"][cid]=(r["candidate_name"] or cid)
  item["candidate_selections"]+=n
  add_candidate_vote_methods(item,cid,r)
  candidate_totals[cid]=candidate_totals.get(cid,0)+n
  item["participants"]+=n
  participants_total+=n

 # Add stream status/times without exposing individual voter records.
 session_map={}
 for r in sessions:
  stream_name=(r["stream"] or "").strip()
  if not stream_name:
   continue
  key=((r["county"] or "").strip(),(r["constituency"] or "").strip(),(r["ward"] or "").strip(),(r["poll_station"] or "").strip(),stream_name)
  session_map[key]={
   "session_date":r["session_date"] or "",
   "county":r["county"] or "",
   "constituency":r["constituency"] or "",
   "ward":r["ward"] or "",
   "poll_station":r["poll_station"] or "",
   "stream":stream_name,
   "opened_at":r["opened_at"] or "",
   "closed_at":r["closed_at"] or ""
  }
  if key not in streams:
   streams[key]={
    "county":r["county"] or "",
    "constituency":r["constituency"] or "",
    "ward":r["ward"] or "",
    "poll_station":r["poll_station"] or "",
    "stream":stream_name,
    "candidate_votes":{},
    "candidate_names":{},
    "candidate_selections":0,
    "skipped":0,
    "participants":0
   }

 for key,item in streams.items():
  sess=session_map.get(key,{})
  item["opened_at"]=sess.get("opened_at","")
  item["closed_at"]=sess.get("closed_at","")
  item["session_date"]=sess.get("session_date","")
  item["status"]="CLOSED" if item["closed_at"] else ("OPEN" if item["opened_at"] else "NOT STARTED")

 # Merge the current national catalogue with names actually present in stored vote
 # events. This preserves zero-vote catalogue candidates without hiding votes when a
 # candidate ID was renamed, replaced or temporarily absent from the live catalogue.
 seen_names={}
 for item in streams.values():
  seen_names.update(item.get("candidate_names",{}))
 candidates=dashboard_candidate_catalog("president",candidate_totals,seen_names)

 payload={
  "source":"training_simulation",
  "simulation_only":True,
  "election":"president",
  **dashboard_registered_metadata(),
  "candidates":candidates,
  "streams":list(streams.values()),
  "totals":{
   "registered_voters":authoritative_registered_total(),
   "candidate_selections":sum(candidate_totals.values()),
   "skipped":0,
   "participants":participants_total
  }
 }
 with _PRES_DASHBOARD_CACHE_LOCK:
  _PRES_DASHBOARD_CACHE["payload"]=payload
  _PRES_DASHBOARD_CACHE["at"]=time.time()
 return jsonify(dashboard_vote_methods(copy.deepcopy(payload)))
@app.get("/api/dashboard/governor")
def api_dashboard_governor():
 """
 Read-only aggregate feed for the separate Gubernatorial Simulation Results Dashboard.
 No voter National IDs are returned.
 """
 if not dashboard_api_authorized():
  return jsonify({"error":"Unauthorized"}),401

 party_code=requested_dashboard_party_code();now_ts=time.time()
 cached=_GOV_DASHBOARD_CACHE.get("payload")
 if cached is not None and now_ts-float(_GOV_DASHBOARD_CACHE.get("at") or 0)<GOV_DASHBOARD_CACHE_SECONDS:
  return jsonify(party_scoped_dashboard_payload(with_current_registered_metadata(cached),party_code))

 # Prefer the persistent anonymous PostgreSQL mirror so dashboard totals survive
 # Render deploys/restarts and reflect the current simulation across workers/devices.
 try:
  persistent=persistent_gubernatorial_dashboard_snapshot()
 except Exception as exc:
  app.logger.warning("Persistent dashboard snapshot unavailable; using local fallback: %s",exc)
  persistent=None

 if persistent is not None:
  rows,lock_rows=persistent
  sessions=[]
  for r in lock_rows:
   # A released device reservation does not undo the formal stream opening.
   opened_at=r.get("locked_at") or ""
   sessions.append({
    "session_date":r.get("session_date") or "",
    "county":r.get("county") or "",
    "constituency":r.get("constituency") or "",
    "ward":r.get("ward") or "",
    "poll_station":r.get("poll_station") or "",
    "stream":r.get("stream") or "",
    "opened_at":opened_at,
    "closed_at":r.get("closed_at") or ""
   })
 else:
  c=con()
  rows=c.execute("""
   SELECT county,constituency,ward,poll_station,stream,candidate_id,candidate_name,COUNT(*) AS n,COUNT(*) AS electronic_votes,0 AS paper_votes
   FROM demo_votes
   WHERE election='governor'
   GROUP BY county,constituency,ward,poll_station,stream,candidate_id,candidate_name
   ORDER BY county,constituency,ward,poll_station,stream,candidate_name
  """).fetchall()
  sessions=c.execute("""
   SELECT session_date,county,constituency,ward,poll_station,stream,opened_at,closed_at
   FROM stream_sessions
   ORDER BY COALESCE(closed_at,opened_at) DESC
  """).fetchall()
  c.close()

 streams={}
 candidate_totals={}
 participants_total=0

 for r in rows:
  stream_name=(r["stream"] or "").strip()
  if not stream_name:
   continue
  # Use the full geographic identity. Stream names are not globally unique in county_main.csv.
  key=((r["county"] or "").strip(),(r["constituency"] or "").strip(),(r["ward"] or "").strip(),(r["poll_station"] or "").strip(),stream_name)
  item=streams.setdefault(key,{
   "county":r["county"] or "",
   "constituency":r["constituency"] or "",
   "ward":r["ward"] or "",
   "poll_station":r["poll_station"] or "",
   "stream":stream_name,
   "candidate_votes":{},
   "candidate_names":{},
   "candidate_selections":0,
   "skipped":0,
   "participants":0
  })
  cid=(r["candidate_id"] or "").strip()
  n=int(r["n"] or 0)
  if cid=="__SKIP__":continue
  item["candidate_votes"][cid]=item["candidate_votes"].get(cid,0)+n
  item["candidate_names"][cid]=(r["candidate_name"] or cid)
  item["candidate_selections"]+=n
  add_candidate_vote_methods(item,cid,r)
  candidate_totals[cid]=candidate_totals.get(cid,0)+n
  item["participants"]+=n
  participants_total+=n

 # Add stream status/times without exposing individual voter records.
 session_map={}
 for r in sessions:
  stream_name=(r["stream"] or "").strip()
  if not stream_name:
   continue
  key=((r["county"] or "").strip(),(r["constituency"] or "").strip(),(r["ward"] or "").strip(),(r["poll_station"] or "").strip(),stream_name)
  session_map[key]={
   "session_date":r["session_date"] or "",
   "county":r["county"] or "",
   "constituency":r["constituency"] or "",
   "ward":r["ward"] or "",
   "poll_station":r["poll_station"] or "",
   "stream":stream_name,
   "opened_at":r["opened_at"] or "",
   "closed_at":r["closed_at"] or ""
  }
  if key not in streams:
   streams[key]={
    "county":r["county"] or "",
    "constituency":r["constituency"] or "",
    "ward":r["ward"] or "",
    "poll_station":r["poll_station"] or "",
    "stream":stream_name,
    "candidate_votes":{},
    "candidate_names":{},
    "candidate_selections":0,
    "skipped":0,
    "participants":0
   }

 for key,item in streams.items():
  sess=session_map.get(key,{})
  item["opened_at"]=sess.get("opened_at","")
  item["closed_at"]=sess.get("closed_at","")
  item["session_date"]=sess.get("session_date","")
  item["status"]="CLOSED" if item["closed_at"] else ("OPEN" if item["opened_at"] else "NOT STARTED")

 # Merge all registered county candidates, including those with zero votes,
 # with names retained in anonymous vote events.
 names={}
 candidate_counties={}
 for item in streams.values():
  names.update(item.get("candidate_names",{}))
  for cid in item.get("candidate_names",{}):
   candidate_counties[cid]=item.get("county","") or candidate_counties.get(cid,"")
 event_geo={cid:{"county":candidate_counties.get(cid,"")} for cid in set(names) | set(candidate_totals)}
 candidates=dashboard_candidate_catalog("governor",candidate_totals,names,event_geo)

 payload={
  "source":"training_simulation",
  "simulation_only":True,
  "election":"governor",
  **dashboard_registered_metadata(),
  "candidates":candidates,
  "streams":list(streams.values()),
  "totals":{
   "registered_voters":authoritative_registered_total(),
   "candidate_selections":sum(candidate_totals.values()),
   "skipped":0,
   "participants":participants_total
  }
 }
 with _GOV_DASHBOARD_CACHE_LOCK:
  _GOV_DASHBOARD_CACHE["payload"]=payload
  _GOV_DASHBOARD_CACHE["at"]=time.time()
 return jsonify(party_scoped_dashboard_payload(payload,party_code))


@app.get("/api/dashboard/senator")
def api_dashboard_senator():
 """
 Read-only aggregate feed for the separate Senatorial Simulation Results Dashboard.
 No voter National IDs are returned.
 """
 if not dashboard_api_authorized():
  return jsonify({"error":"Unauthorized"}),401

 party_code=requested_dashboard_party_code();now_ts=time.time()
 cached=_SEN_DASHBOARD_CACHE.get("payload")
 if cached is not None and now_ts-float(_SEN_DASHBOARD_CACHE.get("at") or 0)<SEN_DASHBOARD_CACHE_SECONDS:
  return jsonify(party_scoped_dashboard_payload(with_current_registered_metadata(cached),party_code))

 # Prefer the persistent anonymous PostgreSQL mirror so dashboard totals survive
 # Render deploys/restarts and reflect the current simulation across workers/devices.
 try:
  persistent=persistent_senatorial_dashboard_snapshot()
 except Exception as exc:
  app.logger.warning("Persistent dashboard snapshot unavailable; using local fallback: %s",exc)
  persistent=None

 if persistent is not None:
  rows,lock_rows=persistent
  sessions=[]
  for r in lock_rows:
   # A released device reservation does not undo the formal stream opening.
   opened_at=r.get("locked_at") or ""
   sessions.append({
    "session_date":r.get("session_date") or "",
    "county":r.get("county") or "",
    "constituency":r.get("constituency") or "",
    "ward":r.get("ward") or "",
    "poll_station":r.get("poll_station") or "",
    "stream":r.get("stream") or "",
    "opened_at":opened_at,
    "closed_at":r.get("closed_at") or ""
   })
 else:
  c=con()
  rows=c.execute("""
   SELECT county,constituency,ward,poll_station,stream,candidate_id,candidate_name,COUNT(*) AS n,COUNT(*) AS electronic_votes,0 AS paper_votes
   FROM demo_votes
   WHERE election='senator'
   GROUP BY county,constituency,ward,poll_station,stream,candidate_id,candidate_name
   ORDER BY county,constituency,ward,poll_station,stream,candidate_name
  """).fetchall()
  sessions=c.execute("""
   SELECT session_date,county,constituency,ward,poll_station,stream,opened_at,closed_at
   FROM stream_sessions
   ORDER BY COALESCE(closed_at,opened_at) DESC
  """).fetchall()
  c.close()

 streams={}
 candidate_totals={}
 participants_total=0

 for r in rows:
  stream_name=(r["stream"] or "").strip()
  if not stream_name:
   continue
  # Use the full geographic identity. Stream names are not globally unique in county_main.csv.
  key=((r["county"] or "").strip(),(r["constituency"] or "").strip(),(r["ward"] or "").strip(),(r["poll_station"] or "").strip(),stream_name)
  item=streams.setdefault(key,{
   "county":r["county"] or "",
   "constituency":r["constituency"] or "",
   "ward":r["ward"] or "",
   "poll_station":r["poll_station"] or "",
   "stream":stream_name,
   "candidate_votes":{},
   "candidate_names":{},
   "candidate_selections":0,
   "skipped":0,
   "participants":0
  })
  cid=(r["candidate_id"] or "").strip()
  n=int(r["n"] or 0)
  if cid=="__SKIP__":continue
  item["candidate_votes"][cid]=item["candidate_votes"].get(cid,0)+n
  item["candidate_names"][cid]=(r["candidate_name"] or cid)
  item["candidate_selections"]+=n
  add_candidate_vote_methods(item,cid,r)
  candidate_totals[cid]=candidate_totals.get(cid,0)+n
  item["participants"]+=n
  participants_total+=n

 # Add stream status/times without exposing individual voter records.
 session_map={}
 for r in sessions:
  stream_name=(r["stream"] or "").strip()
  if not stream_name:
   continue
  key=((r["county"] or "").strip(),(r["constituency"] or "").strip(),(r["ward"] or "").strip(),(r["poll_station"] or "").strip(),stream_name)
  session_map[key]={
   "session_date":r["session_date"] or "",
   "county":r["county"] or "",
   "constituency":r["constituency"] or "",
   "ward":r["ward"] or "",
   "poll_station":r["poll_station"] or "",
   "stream":stream_name,
   "opened_at":r["opened_at"] or "",
   "closed_at":r["closed_at"] or ""
  }
  if key not in streams:
   streams[key]={
    "county":r["county"] or "",
    "constituency":r["constituency"] or "",
    "ward":r["ward"] or "",
    "poll_station":r["poll_station"] or "",
    "stream":stream_name,
    "candidate_votes":{},
    "candidate_names":{},
    "candidate_selections":0,
    "skipped":0,
    "participants":0
   }

 for key,item in streams.items():
  sess=session_map.get(key,{})
  item["opened_at"]=sess.get("opened_at","")
  item["closed_at"]=sess.get("closed_at","")
  item["session_date"]=sess.get("session_date","")
  item["status"]="CLOSED" if item["closed_at"] else ("OPEN" if item["opened_at"] else "NOT STARTED")

 # Merge all registered county candidates, including those with zero votes,
 # with names retained in anonymous vote events.
 names={}
 candidate_counties={}
 for item in streams.values():
  names.update(item.get("candidate_names",{}))
  for cid in item.get("candidate_names",{}):
   candidate_counties[cid]=item.get("county","") or candidate_counties.get(cid,"")
 event_geo={cid:{"county":candidate_counties.get(cid,"")} for cid in set(names) | set(candidate_totals)}
 candidates=dashboard_candidate_catalog("senator",candidate_totals,names,event_geo)

 payload={
  "source":"training_simulation",
  "simulation_only":True,
  "election":"senator",
  **dashboard_registered_metadata(),
  "candidates":candidates,
  "streams":list(streams.values()),
  "totals":{
   "registered_voters":authoritative_registered_total(),
   "candidate_selections":sum(candidate_totals.values()),
   "skipped":0,
   "participants":participants_total
  }
 }
 with _SEN_DASHBOARD_CACHE_LOCK:
  _SEN_DASHBOARD_CACHE["payload"]=payload
  _SEN_DASHBOARD_CACHE["at"]=time.time()
 return jsonify(party_scoped_dashboard_payload(payload,party_code))


def _build_mna_dashboard_payload():
 """Aggregate the anonymous Member of National Assembly simulation vote feed."""
 try:
  persistent=persistent_mna_dashboard_snapshot()
 except Exception as exc:
  app.logger.warning("Persistent MNA dashboard snapshot unavailable; using local fallback: %s",exc)
  persistent=None

 if persistent is not None:
  rows,lock_rows=persistent
  sessions=[]
  for r in lock_rows:
   opened_at=r.get("locked_at") or ""
   sessions.append({
    "session_date":r.get("session_date") or "","county":r.get("county") or "",
    "constituency":r.get("constituency") or "","ward":r.get("ward") or "",
    "poll_station":r.get("poll_station") or "","stream":r.get("stream") or "",
    "opened_at":opened_at,"closed_at":r.get("closed_at") or ""
   })
 else:
  c=con()
  rows=c.execute("""
   SELECT county,constituency,ward,poll_station,stream,candidate_id,candidate_name,COUNT(*) AS n,COUNT(*) AS electronic_votes,0 AS paper_votes
   FROM demo_votes WHERE election='mna'
   GROUP BY county,constituency,ward,poll_station,stream,candidate_id,candidate_name
   ORDER BY county,constituency,ward,poll_station,stream,candidate_name
  """).fetchall()
  sessions=c.execute("""
   SELECT session_date,county,constituency,ward,poll_station,stream,opened_at,closed_at
   FROM stream_sessions ORDER BY COALESCE(closed_at,opened_at) DESC
  """).fetchall()
  c.close()

 streams={}
 candidate_totals={}
 candidate_counties={}
 candidate_constituencies={}
 participants_total=0
 for r in rows:
  stream_name=(r["stream"] or "").strip()
  if not stream_name:
   continue
  county=(r["county"] or "").strip()
  constituency=(r["constituency"] or "").strip()
  key=(county,constituency,(r["ward"] or "").strip(),(r["poll_station"] or "").strip(),stream_name)
  item=streams.setdefault(key,{
   "county":county,"constituency":constituency,"ward":r["ward"] or "",
   "poll_station":r["poll_station"] or "","stream":stream_name,
   "candidate_votes":{},"candidate_names":{},"candidate_counties":{},
   "candidate_constituencies":{},"candidate_selections":0,"skipped":0,"participants":0
  })
  cid=(r["candidate_id"] or "").strip()
  n=int(r["n"] or 0)
  if cid=="__SKIP__":continue
  item["candidate_votes"][cid]=item["candidate_votes"].get(cid,0)+n
  item["candidate_names"][cid]=(r["candidate_name"] or cid)
  item["candidate_counties"][cid]=county
  item["candidate_constituencies"][cid]=constituency
  item["candidate_selections"]+=n
  add_candidate_vote_methods(item,cid,r)
  candidate_totals[cid]=candidate_totals.get(cid,0)+n
  if county: candidate_counties[cid]=county
  if constituency: candidate_constituencies[cid]=constituency
  item["participants"]+=n
  participants_total+=n

 session_map={}
 for r in sessions:
  stream_name=(r["stream"] or "").strip()
  if not stream_name:
   continue
  key=((r["county"] or "").strip(),(r["constituency"] or "").strip(),
       (r["ward"] or "").strip(),(r["poll_station"] or "").strip(),stream_name)
  session_map[key]={"session_date":r["session_date"] or "","opened_at":r["opened_at"] or "","closed_at":r["closed_at"] or ""}
  if key not in streams:
   streams[key]={
    "county":r["county"] or "","constituency":r["constituency"] or "","ward":r["ward"] or "",
    "poll_station":r["poll_station"] or "","stream":stream_name,
    "candidate_votes":{},"candidate_names":{},"candidate_counties":{},"candidate_constituencies":{},
    "candidate_selections":0,"skipped":0,"participants":0
   }
 for key,item in streams.items():
  sess=session_map.get(key,{})
  item["opened_at"]=sess.get("opened_at","")
  item["closed_at"]=sess.get("closed_at","")
  item["session_date"]=sess.get("session_date","")
  item["status"]="CLOSED" if item["closed_at"] else ("OPEN" if item["opened_at"] else "NOT STARTED")

 names={}
 for item in streams.values():
  names.update(item.get("candidate_names",{}))
 event_geo={cid:{"county":candidate_counties.get(cid,""),"constituency":candidate_constituencies.get(cid,"")} for cid in set(names) | set(candidate_totals)}
 candidates=dashboard_candidate_catalog("mna",candidate_totals,names,event_geo)
 return {
  "source":"training_simulation","simulation_only":True,"election":"mna",
  **dashboard_registered_metadata(),
  "candidates":candidates,"streams":list(streams.values()),
  "totals":{"registered_voters":authoritative_registered_total(),"candidate_selections":sum(candidate_totals.values()),"skipped":0,"participants":participants_total}
 }


@app.get("/api/dashboard/mna")
@app.get("/api/dashboard/member-national-assembly")
def api_dashboard_mna():
 """Read-only MNA aggregate feed; returns no voter identifiers."""
 if not dashboard_api_authorized():
  return jsonify({"error":"Unauthorized"}),401
 party_code=requested_dashboard_party_code();now_ts=time.time()
 cached=_MNA_DASHBOARD_CACHE.get("payload")
 if cached is not None and now_ts-float(_MNA_DASHBOARD_CACHE.get("at") or 0)<MNA_DASHBOARD_CACHE_SECONDS:
  return jsonify(party_scoped_dashboard_payload(with_current_registered_metadata(cached),party_code))
 payload=_build_mna_dashboard_payload()
 with _MNA_DASHBOARD_CACHE_LOCK:
  _MNA_DASHBOARD_CACHE["payload"]=payload
  _MNA_DASHBOARD_CACHE["at"]=time.time()
 return jsonify(party_scoped_dashboard_payload(payload,party_code))


def _build_mca_dashboard_payload():
 """Aggregate anonymous MCA votes and retain each candidate's registered ward."""
 try:
  persistent=persistent_mca_dashboard_snapshot()
 except Exception as exc:
  app.logger.warning("Persistent MCA dashboard snapshot unavailable; using local fallback: %s",exc)
  persistent=None

 if persistent is not None:
  rows,lock_rows=persistent
  sessions=[]
  for r in lock_rows:
   opened_at=r.get("locked_at") or ""
   sessions.append({
    "session_date":r.get("session_date") or "","county":r.get("county") or "",
    "constituency":r.get("constituency") or "","ward":r.get("ward") or "",
    "poll_station":r.get("poll_station") or "","stream":r.get("stream") or "",
    "opened_at":opened_at,"closed_at":r.get("closed_at") or ""
   })
 else:
  c=con()
  rows=c.execute("""
   SELECT county,constituency,ward,poll_station,stream,candidate_id,candidate_name,COUNT(*) AS n,COUNT(*) AS electronic_votes,0 AS paper_votes
   FROM demo_votes WHERE election='mca'
   GROUP BY county,constituency,ward,poll_station,stream,candidate_id,candidate_name
   ORDER BY county,constituency,ward,poll_station,stream,candidate_name
  """).fetchall()
  sessions=c.execute("""
   SELECT session_date,county,constituency,ward,poll_station,stream,opened_at,closed_at
   FROM stream_sessions ORDER BY COALESCE(closed_at,opened_at) DESC
  """).fetchall()
  c.close()

 streams={};candidate_totals={};candidate_counties={};candidate_constituencies={};candidate_wards={}
 participants_total=0
 for r in rows:
  stream_name=(r["stream"] or "").strip()
  if not stream_name: continue
  county=(r["county"] or "").strip();constituency=(r["constituency"] or "").strip();ward=(r["ward"] or "").strip()
  key=(county,constituency,ward,(r["poll_station"] or "").strip(),stream_name)
  item=streams.setdefault(key,{
   "county":county,"constituency":constituency,"ward":ward,
   "poll_station":r["poll_station"] or "","stream":stream_name,
   "candidate_votes":{},"candidate_names":{},"candidate_counties":{},
   "candidate_constituencies":{},"candidate_wards":{},
   "candidate_selections":0,"skipped":0,"participants":0
  })
  cid=(r["candidate_id"] or "").strip();n=int(r["n"] or 0)
  if cid=="__SKIP__":continue
  item["candidate_votes"][cid]=item["candidate_votes"].get(cid,0)+n
  item["candidate_names"][cid]=(r["candidate_name"] or cid)
  item["candidate_counties"][cid]=county
  item["candidate_constituencies"][cid]=constituency
  item["candidate_wards"][cid]=ward
  item["candidate_selections"]+=n
  add_candidate_vote_methods(item,cid,r)
  candidate_totals[cid]=candidate_totals.get(cid,0)+n
  if county:candidate_counties[cid]=county
  if constituency:candidate_constituencies[cid]=constituency
  if ward:candidate_wards[cid]=ward
  item["participants"]+=n;participants_total+=n

 session_map={}
 for r in sessions:
  stream_name=(r["stream"] or "").strip()
  if not stream_name:continue
  key=((r["county"] or "").strip(),(r["constituency"] or "").strip(),(r["ward"] or "").strip(),(r["poll_station"] or "").strip(),stream_name)
  session_map[key]={"session_date":r["session_date"] or "","opened_at":r["opened_at"] or "","closed_at":r["closed_at"] or ""}
  if key not in streams:
   streams[key]={"county":r["county"] or "","constituency":r["constituency"] or "","ward":r["ward"] or "","poll_station":r["poll_station"] or "","stream":stream_name,"candidate_votes":{},"candidate_names":{},"candidate_counties":{},"candidate_constituencies":{},"candidate_wards":{},"candidate_selections":0,"skipped":0,"participants":0}
 for key,item in streams.items():
  sess=session_map.get(key,{})
  item["opened_at"]=sess.get("opened_at","");item["closed_at"]=sess.get("closed_at","");item["session_date"]=sess.get("session_date","")
  item["status"]="CLOSED" if item["closed_at"] else ("OPEN" if item["opened_at"] else "NOT STARTED")

 names={}
 for item in streams.values():names.update(item.get("candidate_names",{}))
 event_geo={cid:{"county":candidate_counties.get(cid,""),"constituency":candidate_constituencies.get(cid,""),"ward":candidate_wards.get(cid,"")} for cid in set(names) | set(candidate_totals)}
 candidates=dashboard_candidate_catalog("mca",candidate_totals,names,event_geo)
 return {"source":"training_simulation","simulation_only":True,"election":"mca",**dashboard_registered_metadata(),"candidates":candidates,"streams":list(streams.values()),"totals":{"registered_voters":authoritative_registered_total(),"candidate_selections":sum(candidate_totals.values()),"skipped":0,"participants":participants_total}}


@app.get("/api/dashboard/mca")
@app.get("/api/dashboard/member-county-assembly")
def api_dashboard_mca():
 """Read-only MCA aggregate feed; returns no voter identifiers."""
 if not dashboard_api_authorized():return jsonify({"error":"Unauthorized"}),401
 party_code=requested_dashboard_party_code();now_ts=time.time();cached=_MCA_DASHBOARD_CACHE.get("payload")
 if cached is not None and now_ts-float(_MCA_DASHBOARD_CACHE.get("at") or 0)<MCA_DASHBOARD_CACHE_SECONDS:return jsonify(party_scoped_dashboard_payload(with_current_registered_metadata(cached),party_code))
 payload=_build_mca_dashboard_payload()
 with _MCA_DASHBOARD_CACHE_LOCK:
  _MCA_DASHBOARD_CACHE["payload"]=payload;_MCA_DASHBOARD_CACHE["at"]=time.time()
 return jsonify(party_scoped_dashboard_payload(payload,party_code))


@app.get("/complete")
@agent_access_required
def complete():
 if not session.get("completed"):return redirect(url_for("home"))
 geo=session.get("geo",{})
 lock=terminal_lock()
 stream_row=None
 if lock:
  stream_row=stream_session(lock.get("poll_station",""),lock.get("stream",""),lock.get("session_date"))
 return render_template("complete.html",geo=geo,terminal_lock=lock,stream_row=stream_row)

def tallies_available():
 # The signed device/session references survive Render worker restarts.
 for ref in (terminal_lock(),closed_stream_cookie()):
  if not ref:
   continue
  try:
   central=global_lock_row(ref["session_date"],ref["poll_station"],ref["stream"])
  except Exception:
   app.logger.warning("Could not confirm central stream closure",exc_info=True)
   continue
  if not central or not central.get("closed_at"):
   continue
  enriched=dict(ref)
  for key in ("county","constituency","ward","poll_station","stream","session_date"):
   enriched[key]=central.get(key) or ref.get(key) or ""
  agent=current_agent_access() or {}
  same_stream=all(norm_key(agent.get(key))==norm_key(enriched.get(key))
                  for key in ("poll_station","stream","county","constituency","ward"))
  enriched["voting_method"]=central.get("voting_method") or ref.get("voting_method") or (
      agent.get("voting_method") if same_stream else None)
  return True,enriched,central
 return False,terminal_lock(),None

@app.get("/tallies")
def tallies():
 available,lock,row=tallies_available()
 if not available:
  return render_template(
   "tallies_locked.html",
   terminal_lock=lock,
   stream_row=row,
   official_close_time="08:00 (8:00 AM)"
  ),403

 try:
  voting_method,paper_ready=closed_report_readiness(lock)
 except MixedVotingMethods:
  raise
 except Exception as exc:
  app.logger.exception("Paper-voter readiness could not be confirmed before tally generation")
  return render_template("paper_tally_unavailable.html",ref=lock),503
 if not paper_ready:
  return redirect(url_for("paper_tally"))
 if voting_method=="electronic":
  lock["voting_method"]="electronic"
  try:
   with central_control_db() as conn, conn.cursor() as cur:
    cur.execute("""SELECT closed_at,cumulative_certified_close FROM simulation_terminal_locks
                   WHERE session_date=%s AND poll_station=%s AND stream=%s FOR UPDATE""",
                (lock["session_date"],lock["poll_station"],lock["stream"]))
    latest=cur.fetchone()
    if not latest or latest["closed_at"]!=row["closed_at"]:
     return redirect(url_for("stream_control"))
    repaired=latest["cumulative_certified_close"]!=latest["closed_at"]+"|v2"
    if repaired:
     store_electronic_certification(cur,lock)
   if repaired:
    invalidate_registered_dashboard_payloads()
  except Exception:
   app.logger.exception("Could not refresh electronic stream certification")
   return Response("The central electronic totals could not be confirmed. Refresh to retry.",status=503)
 paper_submission=paper_tally_submission(lock) or {}
 paper_category_totals=paper_submission.get("category_totals") if hasattr(paper_submission,"get") else {}
 if isinstance(paper_category_totals,str):
  try:paper_category_totals=json.loads(paper_category_totals)
  except (TypeError,ValueError):paper_category_totals={}
 if not isinstance(paper_category_totals,dict):paper_category_totals={}

 # Require either recorded participation or issued ballots for a closing report.
 report_ref=dict(lock or closed_stream_cookie() or {},closed_at=row["closed_at"])
 issued=stream_ballots_issued([report_ref])[0]
 if issued is None and paper_submission.get("paper_voter_count") is not None:
  issued=int(paper_submission["paper_voter_count"])
 participants=stream_distinct_voter_count(report_ref,issued)
 if participants <= 0:
  return render_template(
   "no_voting_report.html",
   poll_station=report_ref.get("poll_station", ""),
   stream=report_ref.get("stream", ""),
   report_header_image_url=REPORT_HEADER_IMAGE_URL
  ),409

 report_poll_station=str(report_ref.get("poll_station","") or "").strip()
 report_stream=str(report_ref.get("stream","") or "").strip()
 report_station_code=str(report_ref.get("poll_station_code","") or "").strip()
 if not report_station_code and row is not None:
  try: report_station_code=str(row["poll_station_code"] or "").strip()
  except Exception: pass
 c=con()
 vote_rows=c.execute("""SELECT election,candidate,candidate_id,candidate_name,COUNT(*) votes
 FROM demo_votes
 WHERE poll_station=? AND stream=? AND candidate_id IS NOT '__SKIP__'
 GROUP BY election,candidate,candidate_id,candidate_name
 ORDER BY election,candidate_name,candidate""",(report_poll_station,report_stream)).fetchall()
 geo_rows=c.execute("""SELECT election,poll_station,stream,
 COUNT(DISTINCT voter_session) participation
 FROM demo_votes
 WHERE poll_station=? AND stream=? AND candidate_id IS NOT '__SKIP__'
 GROUP BY election,poll_station,stream
 ORDER BY election,poll_station,stream""",(report_poll_station,report_stream)).fetchall()
 c.close()

 # PostgreSQL is authoritative for completed ballots. This recovers every
 # preserved vote after an administrator reopens a stream even if Render has
 # restarted and the terminal's local SQLite copy contains no fresh votes.
 try:
  central_vote_rows,central_geo_rows=central_stream_tally_rows(report_ref)
  if central_vote_rows or voting_method in STATION_VOTING_METHODS:
   vote_rows=central_vote_rows
   geo_rows=central_geo_rows
 except MixedVotingMethods:
  raise
 except Exception as exc:
  if voting_method=="paper":
   app.logger.warning("Paper tally recovery failed: %s",exc)
   return render_template("paper_tally_unavailable.html",ref=report_ref),503
  if voting_method=="electronic":
   return Response("The central electronic totals could not be loaded. Refresh to retry.",status=503)
  app.logger.warning("Central tally recovery failed; using local stream rows: %s",exc)

 vote_map={}
 legacy_vote_map={}
 vote_name_map={}
 for r in vote_rows:
  cid=(r["candidate_id"] or "").strip()
  if cid=="__SKIP__":
   continue
  if cid:
   vote_map[(r["election"],cid)]=vote_map.get((r["election"],cid),0)+int(r["votes"])
   vote_name_map[(r["election"],cid)]=(r["candidate_name"] or cid)
  else:
   try: legacy_slot=int(r["candidate"])
   except: legacy_slot=0
   legacy_vote_map[(r["election"],legacy_slot)]=legacy_vote_map.get((r["election"],legacy_slot),0)+int(r["votes"])
 # Every registered-voter calculation below comes from this one polling-register
 # lookup, resolved by station code plus stream identity.
 authoritative_registered=registered_voters_for_stream(
  report_station_code,report_stream,report_poll_station,
  report_ref.get("county",""),report_ref.get("constituency",""),report_ref.get("ward","")
 )
 hp=hierarchy_payload()
 stream_to_station={norm_key(x["name"]):norm_key(x.get("poll_station_key","")) for x in hp["streams"]}
 station_labels={norm_key(x["name"]):x.get("label") or x["name"] for x in hp["poll_stations"]}
 stream_labels={norm_key(x["name"]):x.get("label") or x["name"] for x in hp["streams"]}

 geo_by_election={}
 for r in geo_rows: geo_by_election.setdefault(r["election"],[]).append(r)

 tally_sections=[]
 available,tally_ref,closed_row=tallies_available()
 tally_geo=tally_ref or {}
 catalog=current_catalog_or_empty(tally_geo)

 for e in cfg():
  candidates=[]
  seen=set()
  for cand in catalog.get(e["key"],[]):
   cid=cand["candidate_id"]
   seen.add(cid)
   candidates.append({
    "slot":cand["slot"],"candidate_id":cid,"name":cand["name"],
    "membership_no":cand.get("membership_no",""),
    "photo_url":cand.get("photo_url"),
    "votes":vote_map.get((e["key"],cid),0)
   })
  for (ek,cid),votes in vote_map.items():
   if ek==e["key"] and cid not in seen:
    candidates.append({
     "slot":999999,"candidate_id":cid,
     "name":vote_name_map.get((ek,cid),cid),
     "membership_no":"","photo_url":None,"votes":votes
    })
  for (ek,slot),votes in legacy_vote_map.items():
   if ek==e["key"]:
    candidates.append({
     "slot":slot,"candidate_id":f"LEGACY-{slot}",
     "name":f"Legacy Candidate {slot}",
     "membership_no":"","photo_url":None,"votes":votes
    })
  candidates.sort(key=lambda x:(-x["votes"],x["name"].lower()))
  category_candidate_votes=sum(int(c.get("votes",0) or 0) for c in candidates)
  previous_votes=None; previous_rank=0
  for position,cand in enumerate(candidates,start=1):
   if previous_votes is None or cand["votes"]!=previous_votes: previous_rank=position
   cand["rank"]=previous_rank
   cand["percentage"]=(100.0*int(cand.get("votes",0) or 0)/category_candidate_votes) if category_candidate_votes else 0.0
   previous_votes=cand["votes"]

  stream_summary=[]; station_acc={}; election_cast=0; election_participation=0
  stream_registered_total=authoritative_registered
  for r in geo_by_election.get(e["key"],[]):
   sk=norm_key(r["stream"]); pk=norm_key(r["poll_station"]) or stream_to_station.get(sk,"")
   participation=int(r["participation"] or 0)
   cast=participation
   registered=authoritative_registered
   election_cast+=cast
   election_participation+=participation
   stream_summary.append({
    "name":stream_labels.get(sk,(r["stream"] or "").replace("_"," ").title()),
    "votes_cast":cast,
    "participation":participation,
    "registered":registered,
   })
   st=station_acc.setdefault(pk,{
    "name":station_labels.get(pk,(r["poll_station"] or "").replace("_"," ").title()),
    "votes_cast":0,"participation":0,"registered":0
   })
   st["votes_cast"]+=cast
   st["participation"]+=participation

  # This certificate is for one active stream. Its electorate is identical for
  # President, Governor, Senator, Woman Representative, MNA and MCA.
  if not stream_summary:
   sk=norm_key(report_stream)
   stream_summary.append({
    "name":stream_labels.get(sk,report_stream.replace("_"," ").title()),
    "votes_cast":0,"participation":0,
    "registered":authoritative_registered
   })
  if not station_acc:
   pk=norm_key(report_poll_station)
   station_acc[pk]={
    "name":report_poll_station.replace("_"," ").title(),
    "votes_cast":0,"participation":0,"registered":authoritative_registered
   }

  for pk,st in station_acc.items():
   st["streams_count"]=1
   st["registered"]=authoritative_registered

  station_summary=sorted(station_acc.values(),key=lambda x:x["name"])
  stream_summary.sort(key=lambda x:x["name"])
  station_registered_total=sum(x["registered"] for x in station_summary)

  paper_cast=max(0,int(paper_category_totals.get(e["key"],0) or 0))
  electronic_cast=max(0,election_cast-paper_cast)
  tally_sections.append({"key":e["key"],"title":e["title"],"candidates":candidates,
   "electronic_votes_cast":electronic_cast,
   "paper_votes_cast":paper_cast,
   "total_votes_cast":election_cast,
   "total_participation":max(participants,election_participation),
   "issued_without_counted_vote":(issued-election_cast
     if issued is not None and issued>=election_cast else None),
   "stream_registered_total":stream_registered_total,
   "station_registered_total":station_registered_total,
   "streams":stream_summary,"stations":station_summary})

 populate_report_agents(dict(report_ref,poll_station_code=report_station_code),(candidate for section in tally_sections for candidate in section["candidates"]))
 return render_template("tallies.html",sections=tally_sections,report_closed_at=row["closed_at"],
                        tally_email_token=session.setdefault("tally_email_csrf",secrets.token_urlsafe(32))),200,{"Cache-Control":"private, no-store"}


def _pdf_plain_html(value):
 value=re.sub(r"<br\s*/?>","\n",str(value or ""),flags=re.I)
 value=re.sub(r"<[^>]+>","",value)
 return re.sub(r"\s+"," ",unescape(value)).strip()

def _pdf_photo(src,deadline):
 """Load a bounded candidate-portal image into the report."""
 src=unescape(str(src or "")).strip()
 if not src or not CANDIDATE_PORTAL_BASE_URL:
  return None
 base=urlparse(CANDIDATE_PORTAL_BASE_URL)
 url=urlparse(urljoin(CANDIDATE_PORTAL_BASE_URL+"/",src))
 if (base.scheme not in {"http","https"} or url.netloc!=base.netloc
     or not re.fullmatch(r"/candidate-photo/[0-9]+",url.path)):
  return None
 remaining=deadline-time.monotonic()
 if remaining<=0:
  return None
 try:
  max_bytes=3*1024*1024
  # Use the configured scheme even if the portal generated an HTTP link
  # behind its reverse proxy.
  photo_url=base._replace(path=url.path,params="",query="",fragment="").geturl()
  with requests.get(photo_url,timeout=(min(2,remaining),min(2,remaining)),
                    stream=True,allow_redirects=False) as response:
   if response.status_code!=200:
    return None
   chunks=[];total=0
   for chunk in response.iter_content(65536):
    if time.monotonic()>=deadline:
     return None
    total+=len(chunk)
    if total>max_bytes:
     raise ValueError("candidate photo is larger than 3 MB")
    chunks.append(chunk)
  raw=b"".join(chunks)
  if not raw:return None
  source=BytesIO(raw)
  with PILImage.open(source) as original:
   if original.width*original.height>12_000_000:
    return None
   original.thumbnail((260,300))
   picture=original.convert("RGB")
  compact=BytesIO();picture.save(compact,format="JPEG",quality=78,optimize=True);compact.seek(0)
  image=RLImage(compact,width=18*mm,height=21*mm,kind="proportional")
  image._source_buffer=compact
  return image
 except Exception as exc:
  app.logger.warning("Candidate photo unavailable for closing tally PDF: %s",exc)
  return None

def _pdf_table_rows(table_html):
 rows=[]
 for row_html in re.findall(r"<tr\b[^>]*>(.*?)</tr>",table_html,flags=re.I|re.S):
  cells=[]
  for cell_html in re.findall(r"<t[hd]\b[^>]*>(.*?)</t[hd]>",row_html,flags=re.I|re.S):
   cells.append((_pdf_plain_html(cell_html),cell_html))
  if cells:rows.append(cells)
 return rows

def render_tally_pdf_reportlab(report_html, ref=None):
 ref=ref or {}
 source=str(report_html or "")
 output=BytesIO()
 document=SimpleDocTemplate(output,pagesize=A4,rightMargin=10*mm,leftMargin=10*mm,topMargin=8*mm,bottomMargin=9*mm)
 styles=getSampleStyleSheet()
 title_match=re.search(r'<div class="tally-heading".*?<h2[^>]*>(.*?)</h2>',source,flags=re.I|re.S)
 contest=_pdf_plain_html(title_match.group(1)) if title_match else str(ref.get("contest") or "Voting").replace("_"," ").title()
 title_style=ParagraphStyle("FallbackTitle",parent=styles["Title"],alignment=TA_CENTER,fontSize=17,leading=20,textColor=colors.HexColor("#111827"),spaceAfter=3*mm)
 section_style=ParagraphStyle("FallbackSection",parent=styles["Heading3"],fontSize=11,leading=14,textColor=colors.HexColor("#111827"),spaceBefore=4*mm,spaceAfter=2*mm)
 header_style=ParagraphStyle("FallbackHeader",parent=styles["BodyText"],fontName="Helvetica-Bold",fontSize=7.4,leading=9,textColor=colors.white)
 notice_style=ParagraphStyle("FallbackNotice",parent=styles["BodyText"],alignment=TA_CENTER,fontSize=8.5,textColor=colors.HexColor("#9b4c00"),spaceAfter=3*mm)
 body_style=ParagraphStyle("FallbackBody",parent=styles["BodyText"],fontSize=8.2,leading=10)
 small_style=ParagraphStyle("FallbackSmall",parent=body_style,fontSize=7.4,leading=9)
 story=[]
 # odm_report_header.png in an older build was truncated. Use the validated
 # screen header and verify it before ReportLab receives it; branding must
 # never be allowed to abort all five nomination-report deposits.
 header_path=odm_report_emblem_path()
 try:
  with PILImage.open(header_path) as header_check:header_check.verify()
  story.extend([RLImage(header_path,width=190*mm,height=31*mm,kind="proportional"),Spacer(1,2*mm)])
 except Exception as exc:
  app.logger.warning("PDF report header omitted because it is invalid: %s",exc)
 story.extend([
  Paragraph(str(escape(contest))+" Closing Tally Report",title_style),
  Paragraph("TRAINING / SIMULATION ONLY — NOT OFFICIAL ELECTION RESULTS",notice_style),
 ])
 rows=[
  ["County",str(ref.get("county") or "Not recorded"),"Constituency",str(ref.get("constituency") or "Not recorded")],
  ["Ward",str(ref.get("ward") or "Not recorded"),"Polling station",str(ref.get("poll_station") or ref.get("polling_station") or ref.get("station") or "Not recorded")],
  ["Stream",str(ref.get("stream") or "Not recorded"),"Closed",str(ref.get("closed_at") or ref.get("generated_at") or "Not recorded")],
 ]
 location=Table(rows,colWidths=[24*mm,59*mm,25*mm,78*mm],hAlign="LEFT")
 location.setStyle(TableStyle([
  ("FONTNAME",(0,0),(0,-1),"Helvetica-Bold"),("FONTNAME",(2,0),(2,-1),"Helvetica-Bold"),("FONTSIZE",(0,0),(-1,-1),8),
  ("VALIGN",(0,0),(-1,-1),"TOP"),("GRID",(0,0),(-1,-1),0.4,colors.HexColor("#aaaaaa")),
  ("BACKGROUND",(0,0),(0,-1),colors.HexColor("#fff0d9")),("BACKGROUND",(2,0),(2,-1),colors.HexColor("#fff0d9")),
  ("BOTTOMPADDING",(0,0),(-1,-1),4),("TOPPADDING",(0,0),(-1,-1),4),
 ]))
 story.extend([location,Spacer(1,3*mm)])

 meta=re.search(r'<div class="report-generation-meta"[^>]*>(.*?)</div>\s*</div>',source,flags=re.I|re.S)
 if meta:
  details=[]
  for label,value in re.findall(r'<div[^>]*>\s*<b>([^<]+)</b>\s*<span[^>]*>(.*?)</span>\s*</div>',meta.group(1),flags=re.I|re.S):
   details.append([_pdf_plain_html(label),_pdf_plain_html(value)])
  if details:
   meta_rows=[]
   for i in range(0,len(details),2):
    pair=details[i:i+2]
    row=[]
    for item in pair:row.extend([Paragraph(str(escape(item[0])),small_style),Paragraph(str(escape(item[1])),small_style)])
    while len(row)<4:row.extend(["",""])
    meta_rows.append(row)
   meta_table=Table(meta_rows,colWidths=[25*mm,65*mm,25*mm,65*mm])
   meta_table.setStyle(TableStyle([("BOX",(0,0),(-1,-1),0.5,colors.HexColor("#c7c7c7")),("INNERGRID",(0,0),(-1,-1),0.25,colors.HexColor("#dddddd")),("BACKGROUND",(0,0),(0,-1),colors.HexColor("#f6f6f6")),("BACKGROUND",(2,0),(2,-1),colors.HexColor("#f6f6f6")),("VALIGN",(0,0),(-1,-1),"TOP"),("TOPPADDING",(0,0),(-1,-1),3),("BOTTOMPADDING",(0,0),(-1,-1),3)]))
   story.extend([Paragraph("Report Generation Details",section_style),meta_table,Spacer(1,3*mm)])

 candidate_match=re.search(r'<table class="candidate-tally-table"[^>]*>(.*?)</table>',source,flags=re.I|re.S)
 candidate_rows=[]
 photo_deadline=time.monotonic()+10.0
 if candidate_match:
  parsed=_pdf_table_rows(candidate_match.group(1))
  for row_index,row in enumerate(parsed):
   if row_index==0:
    candidate_rows.append([Paragraph("Rank",header_style),Paragraph("Photo",header_style),Paragraph("Candidate",header_style),Paragraph("Votes",header_style),Paragraph("%",header_style)])
    continue
   values=[x[0] for x in row]
   if len(values)<5:continue
   photo_match=re.search(r'<img\b[^>]*src=["\']([^"\']+)',row[1][1],flags=re.I)
   photo=_pdf_photo(photo_match.group(1),photo_deadline) if photo_match else None
   candidate_rows.append([Paragraph(str(escape(values[0])),body_style),photo or Paragraph("Photo unavailable" if photo_match else "No photo",small_style),Paragraph(str(escape(values[2])),body_style),Paragraph(str(escape(values[3])),body_style),Paragraph(str(escape(values[4])),body_style)])
 if candidate_rows:
  tally=Table(candidate_rows,colWidths=[13*mm,23*mm,91*mm,23*mm,28*mm],repeatRows=1)
  tally.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#111111")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.45,colors.HexColor("#aaaaaa")),("VALIGN",(0,0),(-1,-1),"MIDDLE"),("ALIGN",(0,0),(1,-1),"CENTER"),("ALIGN",(3,1),(-1,-1),"CENTER"),("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#fff8ee")]),("TOPPADDING",(0,0),(-1,-1),4),("BOTTOMPADDING",(0,0),(-1,-1),4)]))
  story.extend([Paragraph("Candidate Tallies",section_style),tally])

 summary=[]
 for label,value,extra in re.findall(r'<div class="[^"]*summary-box[^"]*">\s*<span>(.*?)</span>\s*<strong>(.*?)</strong>\s*(?:<small>(.*?)</small>)?',source,flags=re.I|re.S):
  summary.append([_pdf_plain_html(label),_pdf_plain_html(value)+(" ("+_pdf_plain_html(extra)+")" if _pdf_plain_html(extra) else "")])
 if summary:
  summary_rows=[]
  for i in range(0,len(summary),2):
   pair=summary[i:i+2];row=[]
   for item in pair:row.extend([Paragraph(str(escape(item[0])),small_style),Paragraph("<b>"+str(escape(item[1]))+"</b>",body_style)])
   while len(row)<4:row.extend(["",""])
   summary_rows.append(row)
  summary_table=Table(summary_rows,colWidths=[52*mm,35*mm,52*mm,35*mm])
  summary_table.setStyle(TableStyle([("GRID",(0,0),(-1,-1),0.4,colors.HexColor("#b8b8b8")),("BACKGROUND",(0,0),(0,-1),colors.HexColor("#fff0d9")),("BACKGROUND",(2,0),(2,-1),colors.HexColor("#fff0d9")),("VALIGN",(0,0),(-1,-1),"MIDDLE"),("TOPPADDING",(0,0),(-1,-1),4),("BOTTOMPADDING",(0,0),(-1,-1),4)]))
  story.extend([Paragraph("Voter Participation Summary",section_style),summary_table])

 story.append(PageBreak())
 story.append(Paragraph("Candidate Agents' Certification — Polling Station Stream",title_style))
 story.append(Paragraph("We, the undersigned candidate agents, confirm that this is a true copy of the simulated results recorded for this polling station stream.",body_style))
 cert_rows=[[Paragraph(label,header_style) for label in
             ("Candidate","Assigned Agent","Signature","Date / Time")]]
 signature_table=re.search(r'<table class="signature-table"[^>]*>(.*?)</table>',source,flags=re.I|re.S)
 if signature_table:
  for row in _pdf_table_rows(signature_table.group(1))[1:]:
   if len(row)==4:
    agent_lines=[_pdf_plain_html(line) for line in re.split(r"<br\s*/?>",row[1][1],flags=re.I)]
    agent_text="<br/>".join(str(escape(line)) for line in agent_lines if line)
    cert_rows.append([Paragraph(str(escape(row[0][0])),small_style),Paragraph(agent_text,small_style),"",""])
 certification=Table(cert_rows,colWidths=[65*mm,52*mm,33*mm,30*mm],repeatRows=1,minRowHeights=[8*mm]+[16*mm]*(len(cert_rows)-1))
 certification.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#111111")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.5,colors.HexColor("#888888")),("VALIGN",(0,0),(-1,-1),"MIDDLE"),("TOPPADDING",(0,0),(-1,-1),4),("BOTTOMPADDING",(0,0),(-1,-1),4)]))
 story.extend([Spacer(1,3*mm),certification,Spacer(1,7*mm),Paragraph("<b>Presiding Officer</b> &nbsp;&nbsp; Name: __________________________ &nbsp;&nbsp; Signature: ____________________ &nbsp;&nbsp; Date/Time: __________________",body_style),Spacer(1,7*mm),Paragraph("<b>Returning Officer</b> &nbsp;&nbsp; Name: __________________________ &nbsp;&nbsp; Signature: ____________________ &nbsp;&nbsp; Date/Time: __________________",body_style)])
 document.build(story)
 pdf=output.getvalue()
 output.close()
 if not pdf.startswith(b"%PDF"):raise RuntimeError("ReportLab did not produce a valid PDF")
 return pdf


def render_tally_pdf(report_html, ref=None):
 ref=ref or {}
 fallback_report_html=report_html
 try:
  return render_tally_pdf_reportlab(fallback_report_html,ref)
 except Exception:
  # A malformed or unreachable decorative asset must never prevent the
  # archival report. The image-free HTML renderer remains the final fallback.
  app.logger.exception("Formatted tally PDF failed; using image-free HTML fallback")
 report_html=re.sub(r'<button\b[^>]*>.*?</button>','',report_html,flags=re.I|re.S)
 # Repository PDFs are archival tally documents, not photo-verification pages.
 # Loading every remote candidate image (twice per candidate) caused xhtml2pdf
 # to exceed the memory limit on Render. Remove all images from the submitted
 # section; one local ODM report header is added below.
 report_html=re.sub(r'<img\b[^>]*>','',report_html,flags=re.I|re.S)
 css="""
 @page { size: A4; margin: 7mm; }
 body{font-family:Helvetica,Arial,sans-serif;color:#111;font-size:9pt;line-height:1.12}
 h1,h2,h3,h4,p{margin-top:0} h2{font-size:15pt;margin:0 0 5px 0} h3{font-size:11pt;margin:4px 0} h4{font-size:9.5pt;margin:3px 0}
 table{width:100%;border-collapse:collapse;margin:4px 0} th,td{border:1px solid #aaa;padding:3px 4px;text-align:left;vertical-align:middle;line-height:1.08}
 img{max-width:76px;height:auto}.print-report-header img{max-width:100%;width:100%;height:auto}
 .tally-candidate-photo,.cert-candidate-photo{max-width:56px;max-height:64px}
 .tally-actions,.no-print,.gps-help{display:none}.report-generation-meta,.summary-box{border:1px solid #bbb;padding:4px;margin:3px 0}
 .report-meta-grid,.summary-grid{display:block}.report-meta-grid div,.summary-box{margin:1px 0}.signature-space{height:26px}
 .participation,.agent-certification,.officer-certification,.signature-section{margin-top:6px!important;padding-top:4px!important}
 .signature-table th,.signature-table td,.agent-sign-table th,.agent-sign-table td{padding:2px 3px!important}
 """
 pdf_header_html=""
 try:
  header_path=odm_report_emblem_path()
  if os.path.isfile(header_path):
   import base64
   with open(header_path,"rb") as f: header_b64=base64.b64encode(f.read()).decode("ascii")
   pdf_header_html='<div class="pdf-odm-header"><img src="data:image/png;base64,'+header_b64+'" alt="ODM Report Header"></div>'
  elif REPORT_HEADER_IMAGE_URL:
   u=REPORT_HEADER_IMAGE_URL
   if u.startswith("/"):u=urljoin(request.host_url,u)
   pdf_header_html='<div class="pdf-odm-header"><img src="'+u+'" alt="ODM Report Header"></div>'
 except Exception as exc: app.logger.warning("Could not prepare repository PDF header: %s",exc)
 geo_ident='<table border="1" cellspacing="0" cellpadding="3" width="100%" style="border:1px solid #777;margin:0 0 5px 0;font-size:9pt;line-height:1.05"><tr><td colspan="2" align="center" style="background:#f2f2f2;font-weight:bold;font-size:9.5pt;padding:3px"><b>REPORT LOCATION IDENTIFICATION</b></td></tr><tr><td width="50%"><b>County:</b> '+str(escape(ref.get('county','') or '—'))+'</td><td width="50%"><b>Constituency:</b> '+str(escape(ref.get('constituency','') or '—'))+'</td></tr><tr><td><b>Ward:</b> '+str(escape(ref.get('ward','') or '—'))+'</td><td><b>Polling Station Stream:</b> '+str(escape(ref.get('poll_station','') or '—'))+' — '+str(escape(ref.get('stream','') or '—'))+'</td></tr></table>'
 html='<!doctype html><html><head><meta charset="utf-8"><style>'+css+' .pdf-odm-header{text-align:center;margin:0 0 4px}.pdf-odm-header img{width:31mm;height:31mm}.pdf-stream-ident{border:1px solid #9a9a9a;background:#f7f7f7;padding:7px 9px;margin:0 0 10px;font-size:10.5pt;line-height:1.35}.pdf-stream-ident .pdf-ident-title{text-align:center;font-weight:700;font-size:11pt;margin:0 0 5px}.pdf-stream-ident table{width:100%;border-collapse:collapse;margin:0}.pdf-stream-ident td{width:50%;border:1px solid #c5c5c5;padding:5px 7px;vertical-align:top}</style></head><body>'+pdf_header_html+geo_ident+'<div style="font-weight:700;color:#9b0000;margin-bottom:5px;font-size:9pt">TRAINING / SIMULATION ONLY — no official vote was cast.</div>'+use_odm_report_logo(report_html)+'</body></html>'
 buf=BytesIO()
 try:
  from xhtml2pdf import pisa
  result=pisa.CreatePDF(html,dest=buf,encoding="utf-8",path=request.host_url)
  if result.err: raise RuntimeError("PDF rendering failed")
  pdf=buf.getvalue()
  if not pdf.startswith(b"%PDF"):raise RuntimeError("HTML renderer did not produce a valid PDF")
  return pdf
 except Exception:
  app.logger.exception("Image-free HTML tally PDF renderer also failed")
  raise
 finally:
  buf.close()
  # xhtml2pdf builds a large temporary document tree. Release it before the
  # next category request reaches this long-lived Gunicorn worker.
  try: del result
  except Exception: pass
  del html,report_html,fallback_report_html,pdf_header_html
  gc.collect()

def active_report_party_code():
 code=str(active_party_brand().get("code") or "ODM").strip().upper()
 return code if code in {"ODM","UDA"} else "ODM"

def requested_report_party(value=None):
 code=str(value if value is not None else request.args.get("party_code","")).strip().upper()
 return code if code in {"ODM","UDA","ALL"} else active_report_party_code()

def repository_counts(force=False,party_code=None):
 if not DATABASE_URL:return {}
 init_repository_db()
 party_code=requested_report_party(party_code)
 with repository_db() as conn:
  with conn.cursor() as cur:
   if party_code=="ALL":
    cur.execute("SELECT election,COUNT(*) AS report_count FROM simulation_pdf_report_versions WHERE version_rank=1 AND NOT withdrawn GROUP BY election")
   else:
    cur.execute("SELECT election,COUNT(*) AS report_count FROM simulation_pdf_report_versions WHERE version_rank=1 AND NOT withdrawn AND party_code=%s GROUP BY election",(party_code,))
   value={r['election']:int(r['report_count']) for r in cur.fetchall()}
 return dict(value)

def invalidate_repository_cache():
 _REPO_COUNTS_CACHE["value"]={}
 _REPO_COUNTS_CACHE["at"]=0.0
 _REPO_FILTER_CACHE.clear()

def repository_filter_sets(election,filters):
 """Return cascading dropdown values with a short in-process cache."""
 party_code=requested_report_party(filters.get("party_code"))
 key=(party_code,election,filters.get("county","") or "",filters.get("constituency","") or "",filters.get("ward","") or "",filters.get("poll_station","") or "")
 now=time.monotonic()
 cached=_REPO_FILTER_CACHE.get(key)
 if cached and (now-cached[0]) < _REPO_FILTER_TTL:
  return {k:list(v) for k,v in cached[1].items()}
 result={"counties":[],"constituencies":[],"wards":[],"stations":[],"streams":[]}
 specs=[
  ("counties","county",{}),
  ("constituencies","constituency",{"county":filters.get("county","")}),
  ("wards","ward",{"county":filters.get("county",""),"constituency":filters.get("constituency","")}),
  ("stations","poll_station",{"county":filters.get("county",""),"constituency":filters.get("constituency",""),"ward":filters.get("ward","")}),
  ("streams","stream",{"county":filters.get("county",""),"constituency":filters.get("constituency",""),"ward":filters.get("ward",""),"poll_station":filters.get("poll_station","")}),
 ]
 init_repository_db()
 with repository_db() as conn:
  with conn.cursor() as cur:
   for out_key,column,parents in specs:
    if column!='county':
     parent={'constituency':'county','ward':'constituency','poll_station':'ward','stream':'poll_station'}[column]
     if not filters.get(parent):
      continue
    where=['election=%s']; params=[election]
    if party_code!="ALL":
     where.append('party_code=%s');params.append(party_code)
    for pkey,val in parents.items():
     if val:
      where.append(f"{pkey}=%s"); params.append(val)
    sql=f"SELECT DISTINCT {column} AS value FROM simulation_pdf_reports WHERE {' AND '.join(where)} AND COALESCE({column},'')<>'' ORDER BY {column}"
    cur.execute(sql,params)
    result[out_key]=[r['value'] for r in cur.fetchall()]
 _REPO_FILTER_CACHE[key]=(now,{k:list(v) for k,v in result.items()})
 return result

def repository_category_rows(election,filters,page=1,per_page=50,history=False):
 init_repository_db()
 version_condition='version_rank>1' if history else 'version_rank=1'
 where=['election=%s',version_condition,'NOT withdrawn']; params=[election]
 party_code=requested_report_party(filters.get("party_code"))
 if party_code!="ALL":
  where.append('party_code=%s');params.append(party_code)
 for key in ('county','constituency','ward','poll_station','stream'):
  val=(filters.get(key) or '').strip()
  if val:
   where.append(f"{key}=%s"); params.append(val)
 offset=(page-1)*per_page
 base=' AND '.join(where)
 with repository_db() as conn:
  with conn.cursor() as cur:
   cur.execute(f"SELECT COUNT(*) AS n FROM simulation_pdf_report_versions WHERE {base}",params)
   total=int(cur.fetchone()['n'])
   cur.execute(f"""SELECT id,party_code,session_date,election,election_title,county,constituency,ward,poll_station,stream,closed_at,deposited_at,filename
    FROM simulation_pdf_report_versions WHERE {base}
    ORDER BY deposited_at DESC,id DESC LIMIT %s OFFSET %s""",params+[per_page,offset])
   rows=cur.fetchall()
 return rows,total

def certify_stream_tally(ref,election):
 """Persist the anonymous machine-readable tally represented by a stream PDF."""
 session_date=ref.get("session_date") or today_iso()
 aliases=dashboard_election_aliases(election)
 rows=[]
 if DATABASE_URL:
  try:
   recovered,_participation=central_stream_tally_rows(ref)
   rows=[{
    "candidate_id":r.get("candidate_id") or "",
    "candidate_name":r.get("candidate_name") or "",
    "n":int(r.get("votes") or 0)
   } for r in recovered if str(r.get("election") or "").lower() in aliases and r.get("candidate_id")!="__SKIP__"]
  except MixedVotingMethods:
   raise
  except Exception as exc:
   app.logger.warning("Central stream certification lookup failed; using local votes: %s",exc)
 if not rows:
  marks=','.join('?' for _ in aliases)
  c=con()
  try:
   rows=c.execute(f"""
    SELECT candidate_id,candidate_name,COUNT(*) AS n
    FROM demo_votes
    WHERE session_date=? AND LOWER(election) IN ({marks}) AND candidate_id IS NOT '__SKIP__'
      AND county=? AND constituency=? AND ward=? AND poll_station=? AND stream=?
    GROUP BY candidate_id,candidate_name
   """,(session_date,*aliases,ref.get('county',''),ref.get('constituency',''),
        ref.get('ward',''),ref.get('poll_station',''),ref.get('stream',''))).fetchall()
  finally:
   c.close()
 if not rows:
  raise RuntimeError("No structured votes were found for this closed stream report.")
 now=kenya_now().isoformat(timespec='seconds')
 init_repository_db()
 with repository_db() as conn:
  with conn.cursor() as cur:
   cur.execute("""DELETE FROM simulation_certified_stream_tallies
                  WHERE session_date=%s AND election=%s AND county=%s AND constituency=%s
                    AND ward=%s AND poll_station=%s AND stream=%s""",
               (session_date,election,ref.get('county',''),ref.get('constituency',''),
                ref.get('ward',''),ref.get('poll_station',''),ref.get('stream','')))
   for row in rows:
    cur.execute("""INSERT INTO simulation_certified_stream_tallies(
                    session_date,election,county,constituency,ward,poll_station,stream,
                    candidate_id,candidate_name,votes,certified_at)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (session_date,election,ref.get('county',''),ref.get('constituency',''),
                 ref.get('ward',''),ref.get('poll_station',''),ref.get('stream',''),
                 row['candidate_id'] or '',row['candidate_name'] or '',int(row['n'] or 0),now))
  conn.commit()
 return len(rows)

@app.post("/report-repository/deposit")
def deposit_report():
 available,ref,row=tallies_available()
 if not available:return jsonify({"ok":False,"error":"Reports can be deposited only after formal stream closing."}),403
 if not DATABASE_URL:return jsonify({"ok":False,"error":"Central repository requires DATABASE_URL (shared PostgreSQL)."}),503
 data=request.get_json(silent=True) or {}; election=str(data.get("election","")).strip().lower(); report_html=str(data.get("report_html","")).strip()
 allowed={k:t for k,t,_ in ELECTIONS}
 if election not in allowed or not report_html:return jsonify({"ok":False,"error":"Invalid report."}),400
 if data.get("closed_at")!=row["closed_at"]:
  return jsonify(ok=False,error="This report is from a different closing. Refresh the tally page before saving."),409
 try:
  method,ready=closed_report_readiness(ref)
  if method:
   ref["voting_method"]=method
  if not ready:
   return jsonify({
    "ok":False,"paper_tally_required":True,
    "error":"The required paper tally is missing or incomplete. Submit the paper tally before saving reports."
   }),409
 except MixedVotingMethods as exc:
  return jsonify(ok=False,error=str(exc)),409
 except Exception as exc:
  app.logger.warning("Paper-tally readiness check failed before report deposit: %s",exc)
  return jsonify({"ok":False,"error":"Final report paused: paper-voter records could not be confirmed."}),503
 # A closed stream must have recorded participation or issued ballots.
 try:
  participants=stream_distinct_voter_count(dict(ref,closed_at=row["closed_at"]))
 except MixedVotingMethods as exc:
  return jsonify(ok=False,error=str(exc)),409
 except Exception:
  app.logger.exception("Could not check participation for a closed-stream report")
  return jsonify(ok=False,error="Could not check voter participation. Retry saving the report."),503
 if participants < 1:
  return jsonify({
   "ok":False,
   "no_votes":True,
   "error":"No report generated: this polling-station stream recorded no simulated voters."
  }),409
 title=allowed[election];party_code=active_report_party_code()
 safe=lambda v: re.sub(r'[^A-Za-z0-9_-]+','_',str(v or '')).strip('_') or 'unknown'
 filename=f"{party_code}_{safe(title)}_Tally_{safe(ref.get('poll_station'))}_{safe(ref.get('stream'))}.pdf"
 now=kenya_now().isoformat(timespec='seconds')
 try:
  init_repository_db()
  if method!="electronic":
   certify_stream_tally(ref,election)
 except MixedVotingMethods as exc:
  return jsonify(ok=False,error=str(exc)),409
 except Exception:
  app.logger.exception("Could not certify the closed-stream tally for %s",election)
  return jsonify(ok=False,error="Could not certify the tally from stored votes. Report was not archived."),503
 # Critical speed path: if this stream/category PDF already exists, do NOT run
 # xhtml2pdf again. Tally pages may be revisited many times after closing.
 try:
  with repository_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""SELECT id, filename, format_version, closed_at FROM simulation_pdf_reports
                   WHERE party_code=%s AND session_date=%s AND election=%s AND county=%s AND constituency=%s
                     AND ward=%s AND poll_station=%s AND stream=%s AND closed_at=%s AND NOT withdrawn
                   LIMIT 1""",
                (party_code,ref.get('session_date',today_iso()),election,ref.get('county',''),ref.get('constituency',''),
                 ref.get('ward',''),ref.get('poll_station',''),ref.get('stream',''),row['closed_at']))
    existing=cur.fetchone()
  if existing and existing.get('format_version')==TALLY_REPORT_FORMAT_VERSION and existing.get('closed_at')==row['closed_at']:
   return jsonify({"ok":True,"filename":existing.get('filename') or filename,"already_exists":True})
 except Exception:
  app.logger.exception("Could not read the closed-stream report repository")
  return jsonify(ok=False,error="The report repository could not be read. Retry saving the report."),503
 try:
  pdf=render_tally_pdf(report_html,dict(ref,party_code=party_code,closed_at=row["closed_at"] if row else ""))
 except Exception:
  app.logger.exception("Could not generate the closed-stream PDF for %s",election)
  return jsonify(ok=False,error="The server could not generate the PDF. Retry saving the report."),503
 try:
  with repository_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""SELECT closed_at FROM simulation_terminal_locks
                   WHERE session_date=%s AND poll_station=%s AND stream=%s FOR UPDATE""",
                (ref["session_date"],ref["poll_station"],ref["stream"]))
    latest=cur.fetchone()
    if not latest or latest["closed_at"]!=row["closed_at"]:
     return jsonify(ok=False,error="The stream was reopened. Refresh the tally page after it closes again."),409
    cur.execute("""INSERT INTO simulation_pdf_reports(party_code,session_date,election,election_title,county,constituency,ward,poll_station,stream,closed_at,deposited_at,filename,pdf_data,format_version)
     VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
     ON CONFLICT(party_code,session_date,election,county,constituency,ward,poll_station,stream,closed_at) DO UPDATE SET withdrawn=FALSE,election_title=EXCLUDED.election_title,deposited_at=EXCLUDED.deposited_at,filename=EXCLUDED.filename,pdf_data=EXCLUDED.pdf_data,format_version=EXCLUDED.format_version""",
     (party_code,ref.get('session_date',today_iso()),election,title,ref.get('county',''),ref.get('constituency',''),ref.get('ward',''),ref.get('poll_station',''),ref.get('stream',''),row['closed_at'] if row else '',now,filename,psycopg.Binary(pdf),TALLY_REPORT_FORMAT_VERSION))
   conn.commit()
 except Exception:
  app.logger.exception("Could not archive the closed-stream PDF for %s",election)
  return jsonify(ok=False,error="The PDF was generated but could not be stored. Retry saving the report."),503
 invalidate_repository_cache()
 del pdf,report_html
 gc.collect()
 return jsonify({"ok":True,"filename":filename})

@app.route("/report-repository/admin-login", methods=["GET","POST"])
def repository_admin_login():
 error=""
 if request.method=="POST":
  username=(request.form.get("username") or "").strip()
  password=request.form.get("password") or ""
  if not ADMIN_USERNAME or not ADMIN_PASSWORD:
   error="Administrator login is not configured on the server."
  elif hmac.compare_digest(username,ADMIN_USERNAME) and hmac.compare_digest(password,ADMIN_PASSWORD):
   session["repository_admin"]=True
   next_url=(request.args.get("next") or "").strip()
   if not next_url.startswith("/") or next_url.startswith("//"):
    next_url=url_for("report_repository")
   return redirect(next_url)
  else:
   error="Invalid administrator username or password."
 next_url=(request.args.get("next") or "").strip()
 if not next_url.startswith("/") or next_url.startswith("//"):
  next_url=url_for("report_repository")
 return render_template("repository_admin_login.html",error=error,next_url=next_url)


DATA_FILE_SPECS={
 "county_main":{
  "label":"County hierarchy",
  "configured":lambda:COUNTY_MAIN,
  "required":{"list_name","name","label"},
 },
 "agents_login":{
  "label":"Agents and registered voters",
  "configured":lambda:AGENTS_LOGIN,
  "required":{"agent_id_no","poll_station_code","poll_station_name","total_registered_voters"},
 },
}

MEMBERSHIP_CSV_REQUIRED={
 "national_id_no","phone_no","odm_membership_no","first_name","middle_name",
 "surname","dob","gender","county","constituency","ward","poll_station","poll_station_code",
 "member_id_photo","member_passport_photo"
}

MEMBERSHIP_SELF_SERVICE_FIELDS=(
 "phone_no","odm_membership_no","first_name","middle_name","surname","dob","gender",
 "county","constituency","ward","poll_station","poll_station_code",
 "member_passport_photo",
)

MEMBERSHIP_SERIAL_DIGITS=8

MEMBERSHIP_IMAGE_FIELDS={
 "member_passport_photo":("passport_photo","Passport photo"),
}

def upload_membership_image(upload,national_id,kind):
 """Validate and store a private member image in Kobo form media."""
 if not MEMBERSHIP_ASSET_UID or not KOBO_API_TOKEN:
  raise RuntimeError("MEMBERSHIP_ASSET_UID and KOBO_API_TOKEN must be configured for photo uploads.")
 original=str(upload.filename or "").strip()
 extension=os.path.splitext(original)[1].lower()
 allowed={".jpg":"image/jpeg",".jpeg":"image/jpeg",".png":"image/png",".webp":"image/webp"}
 if extension not in allowed:
  raise ValueError("Upload JPG, JPEG, PNG or WEBP image files only.")
 content=upload.read()
 if not content:
  raise ValueError("The selected image file is empty.")
 if len(content)>10*1024*1024:
  raise ValueError("Each membership image must be 10 MB or smaller.")
 valid=(
  content.startswith(b"\xff\xd8\xff") if extension in (".jpg",".jpeg") else
  content.startswith(b"\x89PNG\r\n\x1a\n") if extension==".png" else
  content.startswith(b"RIFF") and content[8:12]==b"WEBP"
 )
 if not valid:
  raise ValueError("The selected file does not contain a valid image matching its extension.")
 filename=f"member_{kind}_{national_id}_{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(4)}{extension}"
 endpoint=f"{KOBO_BASE_URL}/api/v2/assets/{MEMBERSHIP_ASSET_UID}/files.json"
 response=requests.post(endpoint,headers=kobo_headers(),data={
  "file_type":"form_media",
  "description":f"{active_party_brand()['abbreviation']} membership {kind.replace('_',' ')} for National ID {national_id}",
  "metadata":json.dumps({"filename":filename}),
 },files={"content":(filename,BytesIO(content),allowed[extension])},timeout=90)
 if not response.ok:
  detail=re.sub(r"\s+"," ",(response.text or "").strip())[:500]
  raise RuntimeError(f"Kobo rejected the {kind.replace('_',' ')} upload (HTTP {response.status_code}): {detail}")
 _MEMBERSHIP_CSV_CACHE.update(loaded_at=0.0,rows={},serial_rows={},media={})
 return filename

def clean_national_id(value):
 return re.sub(r"\D","",str(value or ""))

def clean_phone(value):
 digits=re.sub(r"\D","",str(value or ""))
 if digits.startswith("254") and len(digits)==12:
  digits="0"+digits[3:]
 elif len(digits)==9:
  digits="0"+digits
 return digits

def normalize_membership_dob(value):
 """Return a membership date of birth in the HTML/PostgreSQL ISO format."""
 text=str(value or "").strip()
 if not text:return ""
 for pattern in ("%Y-%m-%d","%d/%m/%Y","%m/%d/%Y","%d-%m-%Y"):
  try:
   parsed=datetime.strptime(text,pattern).date()
   if parsed>kenya_now().date() or parsed.year<1900:return ""
   return parsed.isoformat()
  except ValueError:
   continue
 return ""

def membership_dob_bounds(application_date=None):
 """Return inclusive DOB bounds for applicants aged 18 through 99."""
 application_date=application_date or kenya_now().date()
 def years_before(years):
  try:return application_date.replace(year=application_date.year-years)
  except ValueError:return application_date.replace(year=application_date.year-years,day=28)
 return years_before(100)+timedelta(days=1),years_before(18)

def membership_dob_is_eligible(value,application_date=None):
 normalized=normalize_membership_dob(value)
 if not normalized:return False
 parsed=datetime.strptime(normalized,"%Y-%m-%d").date()
 minimum,maximum=membership_dob_bounds(application_date)
 return minimum<=parsed<=maximum

def registered_phone_owner(phone,national_id):
 """Find another approved member already using this normalized phone."""
 phone=clean_phone(phone); national_id=clean_national_id(national_id)
 if not phone:return None
 if master_register.configured():
  return master_register.phone_owner(phone,national_id)
 for owner_id,row in _load_membership_csv().items():
  if owner_id!=national_id and clean_phone(row.get("phone_no"))==phone:
   return owner_id
 return None

def assert_membership_phone_available(cur,phone,national_id,include_pending=True):
 """Serialize phone claims and reject approved or pending duplicate use."""
 phone=clean_phone(phone); national_id=clean_national_id(national_id)
 cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",("membership-phone:"+phone,))
 if registered_phone_owner(phone,national_id):
  raise ValueError("This phone number is already registered to another member. Use a different phone number.")
 if include_pending:
  local=phone[1:] if phone.startswith("0") and len(phone)==10 else phone
  variants=list(dict.fromkeys((phone,local,"254"+local,"+254"+local)))
  cur.execute("""SELECT national_id FROM membership_change_requests
                 WHERE status='pending' AND national_id<>%s
                   AND request_data->>'phone_no'=ANY(%s) LIMIT 1""",(national_id,variants))
  if cur.fetchone():
   raise ValueError("This phone number is already being used in another pending membership request. Use a different phone number.")

def generate_unique_membership_serial(cur):
 """Generate a numeric serial unused by requests, the CSV, or either register table."""
 lower=10**(MEMBERSHIP_SERIAL_DIGITS-1)
 span=9*lower
 # The advisory transaction lock makes the check-and-insert sequence safe
 # when several applicants submit at the same time.
 cur.execute("SELECT pg_advisory_xact_lock(hashtext('membership-serial-generation'))")
 if not master_register.configured():
  csv_serials=_load_membership_csv()
  del csv_serials  # Loading refreshes _MEMBERSHIP_CSV_CACHE['serial_rows'].
 for _ in range(100):
  candidate=str(lower+secrets.randbelow(span))
  if not master_register.configured() and candidate.casefold() in _MEMBERSHIP_CSV_CACHE.get("serial_rows",{}):
   continue
  if master_register.configured() and master_register.serial_exists(candidate):
   continue
  cur.execute("""SELECT 1 FROM membership_change_requests
                 WHERE LOWER(request_data->>'serial_no')=LOWER(%s) LIMIT 1""",(candidate,))
  if not cur.fetchone():
   return candidate
 raise RuntimeError("A unique membership serial number could not be generated. Please try again.")

def membership_request_row(row):
 if not row:
  return None
 item=dict(row)
 for key in ("request_data","original_data"):
  value=item.get(key)
  if isinstance(value,str):
   try:item[key]=json.loads(value)
   except Exception:item[key]={}
  elif value is None:item[key]={}
 return item

def latest_membership_request(national_id):
 init_membership_request_db()
 with membership_request_db() as conn:
  with conn.cursor() as cur:
   cur.execute("""SELECT * FROM membership_change_requests
                  WHERE national_id=%s ORDER BY submitted_at DESC,id DESC LIMIT 1""",
               (clean_national_id(national_id),))
   return membership_request_row(cur.fetchone())

def optional_latest_membership_request(national_id):
 """Return approval state without taking down the public CSV lookup."""
 try:
  return latest_membership_request(national_id),None
 except Exception as exc:
  app.logger.warning("Membership approval database unavailable for %s: %s",clean_national_id(national_id),exc)
  return None,str(exc)

def membership_csv_source_bytes():
 media=current_membership_csv_media()
 if media and media.get("content"):
  response=requests.get(media["content"],headers=kobo_headers(),timeout=90)
  response.raise_for_status()
  return response.content
 local_path=os.path.join(app.root_path,MEMBERSHIP_CSV_FILENAME)
 if os.path.isfile(local_path):
  with open(local_path,"rb") as source:
   return source.read()
 raise RuntimeError(f"{MEMBERSHIP_CSV_FILENAME} is missing from Kobo media and no packaged fallback exists.")

def approve_membership_request(request_id,reviewer):
 """Apply one pending request to the authoritative register and mark it approved."""
 init_membership_request_db()
 with membership_request_db() as conn:
  with conn.cursor() as cur:
   cur.execute("SELECT pg_advisory_xact_lock(hashtext('membership-registration-csv-update'))")
   cur.execute("SELECT * FROM membership_change_requests WHERE id=%s FOR UPDATE",(request_id,))
   request_row=membership_request_row(cur.fetchone())
   if not request_row:
    raise ValueError("Membership request was not found.")
   if request_row["status"]!="pending":
    raise ValueError("This membership request has already been reviewed.")
   updates=request_row.get("request_data") or {}
   fill_blank_only=request_row["request_type"]=="edit" and updates.get("_fill_blank_only") is True
   requested_phone=clean_phone(updates.get("phone_no"))
   if not requested_phone and not fill_blank_only:
    raise ValueError("This membership request has no valid phone number.")
   # Recheck at approval time in case the number was assigned after this
   # request was submitted. Other pending requests do not block the first
   # valid approval; subsequent approvals will then see the approved owner.
   if requested_phone:
    assert_membership_phone_available(cur,requested_phone,request_row["national_id"],include_pending=False)
   candidate_locked,candidate_lock_error=candidate_registration_lock(request_row["national_id"])
   if candidate_lock_error:
    raise RuntimeError(candidate_lock_error)
   if candidate_locked:
    raise ValueError("Membership changes cannot be approved because this National ID has registered as a candidate.")
   if master_register.configured():
    if request_row["request_type"]=="new":
     updates["odm_membership_no"]=active_party_brand()["membership_prefix"]+request_row["national_id"]
    master_register.apply_membership_change(
     request_row["national_id"],request_row["request_type"],updates,request_id=request_id)
    cur.execute("""UPDATE membership_change_requests
                   SET status='approved',reviewed_at=NOW(),reviewed_by=%s,rejection_reason=NULL
                   WHERE id=%s""",(reviewer,request_id))
    conn.commit()
    _MEMBERSHIP_CSV_CACHE.update(loaded_at=0.0,rows={},serial_rows={},media={})
    if not publish_membership_change_to_dashboard_tallies(request_row):
     refresh_registered_tallies_background()
    return "postgresql_master_register"
   raw=membership_csv_source_bytes()
   text=raw.decode("utf-8-sig",errors="replace")
   reader=csv.DictReader(StringIO(text))
   headers=list(reader.fieldnames or [])
   missing=MEMBERSHIP_CSV_REQUIRED-set(headers)
   if missing:
    raise ValueError("Current membership CSV is missing required columns: "+", ".join(sorted(missing)))
   if "serial_no" not in headers:
    headers.append("serial_no")
   rows=[]; matched=False; national_id=request_row["national_id"]
   if request_row["request_type"]=="new":
    updates["odm_membership_no"]=active_party_brand()["membership_prefix"]+national_id
    if not str(updates.get("serial_no") or "").strip():
     raise ValueError("This new membership request has no generated serial number.")
   for source_row in reader:
    row={key:("" if value is None else str(value)) for key,value in source_row.items()}
    if clean_national_id(row.get("national_id_no"))==national_id:
     if request_row["request_type"]=="new":
      raise ValueError("This National ID was added to the membership CSV while the request was pending.")
     for key in MEMBERSHIP_SELF_SERVICE_FIELDS:
      if fill_blank_only:
       if key not in updates or not str(updates[key] or "").strip():
        continue
       if str(row.get(key) or "").strip():
        raise ValueError("A field was filled in another session. Reload your voter details.")
      row[key]=str(updates.get(key,"")).strip()
     row["national_id_no"]=national_id
     matched=True
    rows.append(row)
   if request_row["request_type"]=="edit" and not matched:
    raise ValueError("The member record to be edited is no longer present in the membership CSV.")
   if request_row["request_type"]=="new":
    new_row={header:"" for header in headers}
    new_row["national_id_no"]=national_id
    for key in MEMBERSHIP_SELF_SERVICE_FIELDS:
     new_row[key]=str(updates.get(key,"")).strip()
    new_row["serial_no"]=str(updates.get("serial_no","")).strip()
    rows.append(new_row)
   output=StringIO(newline="")
   writer=csv.DictWriter(output,fieldnames=headers,extrasaction="ignore")
   writer.writeheader(); writer.writerows(rows)
   fd,temp_path=tempfile.mkstemp(prefix="membership-approved-",suffix=".csv")
   os.close(fd)
   try:
    with open(temp_path,"wb") as target:
     target.write(output.getvalue().encode("utf-8-sig"))
    validate_membership_csv(temp_path)
    replace_kobo_membership_csv(temp_path)
   finally:
    if os.path.exists(temp_path):os.unlink(temp_path)
   cur.execute("""UPDATE membership_change_requests
                  SET status='approved',reviewed_at=NOW(),reviewed_by=%s,rejection_reason=NULL
                  WHERE id=%s""",(reviewer,request_id))
 conn.commit()
 _MEMBERSHIP_CSV_CACHE.update(loaded_at=0.0,rows={},serial_rows={},media={})
 return "kobo_membership_csv"

def kobo_membership_media_files():
 if not MEMBERSHIP_ASSET_UID or not KOBO_API_TOKEN:
  raise RuntimeError("MEMBERSHIP_ASSET_UID and KOBO_API_TOKEN must be configured.")
 results=[]
 url=f"{KOBO_BASE_URL}/api/v2/assets/{MEMBERSHIP_ASSET_UID}/files/"
 while url:
  response=requests.get(url,headers=kobo_headers(),timeout=30)
  response.raise_for_status()
  payload=response.json()
  results.extend(payload.get("results",[]))
  url=payload.get("next")
 return results

def current_membership_csv_media():
 matches=[]
 for item in kobo_membership_media_files():
  filename=str((item.get("metadata") or {}).get("filename") or "").strip()
  if filename.lower()==MEMBERSHIP_CSV_FILENAME.lower():
   matches.append(item)
 if not matches:
  return None
 return sorted(matches,key=lambda item:str(item.get("date_created") or item.get("uid") or ""),reverse=True)[0]

def normalize_uploaded_csv_utf8(path):
 """Decode common spreadsheet CSV encodings and rewrite as UTF-8 with BOM."""
 with open(path,"rb") as source:
  raw=source.read()
 if not raw:
  raise ValueError("The uploaded CSV is empty.")
 if b"\x00" in raw:
  raise ValueError("The uploaded file appears to be binary, not a CSV text file.")
 decoded=None; source_encoding=None
 for encoding in ("utf-8-sig","utf-8","cp1252","iso-8859-1"):
  try:
   decoded=raw.decode(encoding,errors="strict")
   source_encoding=encoding
   break
  except UnicodeDecodeError:
   continue
 if decoded is None:
  raise ValueError("The CSV text encoding could not be recognized. Save it as UTF-8 CSV and try again.")
 # Kobo and the application receive one predictable encoding regardless of
 # whether Excel exported UTF-8, Windows-1252 or Latin-1 source bytes.
 with open(path,"wb") as target:
  target.write(decoded.encode("utf-8-sig"))
 return source_encoding

def validate_membership_csv(path):
 with open(path,encoding="utf-8-sig",errors="strict",newline="") as source:
  reader=csv.DictReader(source)
  headers=set(reader.fieldnames or [])
  missing=MEMBERSHIP_CSV_REQUIRED-headers
  if missing:
   raise ValueError("Missing required columns: "+", ".join(sorted(missing)))
  rows=0; ids=set()
  for row in reader:
   rows+=1
   national_id=re.sub(r"\D","",str(row.get("national_id_no") or ""))
   if not re.fullmatch(r"\d{7,8}",national_id):
    raise ValueError(f"Row {rows + 1} has an invalid National ID.")
   if national_id in ids:
    raise ValueError(f"Duplicate National ID found at row {rows + 1}.")
   ids.add(national_id)
  if rows<1:
   raise ValueError("The uploaded CSV contains no data rows.")
 return rows

def replace_kobo_membership_csv(path):
 old_files=[]
 for item in kobo_membership_media_files():
  filename=str((item.get("metadata") or {}).get("filename") or "").strip()
  if filename.lower()==MEMBERSHIP_CSV_FILENAME.lower():
   old_files.append(item)
 endpoint=f"{KOBO_BASE_URL}/api/v2/assets/{MEMBERSHIP_ASSET_UID}/files/"
 upload_endpoint=f"{KOBO_BASE_URL}/api/v2/assets/{MEMBERSHIP_ASSET_UID}/files.json"

 def error_detail(response):
  try:
   payload=response.json()
   detail=json.dumps(payload,ensure_ascii=False) if payload else ""
  except Exception:
   detail=""
  if not detail:
   detail=(response.text or "").strip()
  detail=re.sub(r"\s+"," ",detail)[:800]
  return f"HTTP {response.status_code}: {detail}" if detail else f"HTTP {response.status_code}"

 # Kobo reserves form-media filenames and rejects a second file with the same
 # name. Retain the current bytes for rollback, remove only matching copies,
 # and then upload the already validated replacement.
 rollback_bytes=None
 if old_files:
  current=sorted(old_files,key=lambda item:str(item.get("date_created") or item.get("uid") or ""),reverse=True)[0]
  content_url=str(current.get("content") or "").strip()
  if not content_url:
   current_uid=str(current.get("uid") or "")
   content_url=f"{endpoint}{current_uid}/content/"
  backup_response=requests.get(content_url,headers=kobo_headers(),timeout=90)
  if not backup_response.ok:
   raise RuntimeError("Could not back up the current Kobo membership CSV before replacement: "+error_detail(backup_response))
  rollback_bytes=backup_response.content

 for item in old_files:
  uid=str(item.get("uid") or "")
  if not uid:
   continue
  delete_response=requests.delete(f"{endpoint}{uid}/",headers=kobo_headers(),timeout=30)
  if delete_response.status_code not in (200,202,204,404):
   raise RuntimeError("Kobo could not remove the previous membership CSV: "+error_detail(delete_response))

 try:
  with open(path,"rb") as source:
   response=requests.post(
    upload_endpoint,headers=kobo_headers(),data={
     "file_type":"form_media",
     "description":"ODM membership registration fallback CSV",
     "metadata":json.dumps({"filename":MEMBERSHIP_CSV_FILENAME}),
    },
    files={"content":(MEMBERSHIP_CSV_FILENAME,source,"text/csv")},timeout=90
   )
  if not response.ok:
   raise RuntimeError(error_detail(response))
 except Exception as upload_exc:
  rollback_note=""
  if rollback_bytes is not None:
   restore_response=requests.post(
    upload_endpoint,headers=kobo_headers(),data={
     "file_type":"form_media",
     "description":"ODM membership registration fallback CSV (restored backup)",
     "metadata":json.dumps({"filename":MEMBERSHIP_CSV_FILENAME}),
    },
    files={"content":(MEMBERSHIP_CSV_FILENAME,BytesIO(rollback_bytes),"text/csv")},timeout=90
   )
   rollback_note=" The previous Kobo file was restored." if restore_response.ok else " WARNING: Kobo also rejected restoration of the previous file: "+error_detail(restore_response)
  raise RuntimeError("Kobo rejected the replacement upload at "+upload_endpoint+": "+str(upload_exc)+rollback_note) from upload_exc

 _MEMBERSHIP_CSV_CACHE.update(loaded_at=0.0,rows={},serial_rows={},media={})
 return []

def backfill_kobo_membership_csv_test_phones():
 """Backfill blank phone_no cells in the actual Kobo membership media CSV."""
 media=current_membership_csv_media()
 if not media or not media.get("content"):
  raise RuntimeError(f"{MEMBERSHIP_CSV_FILENAME} is missing from Kobo media.")
 response=requests.get(media["content"],headers=kobo_headers(),timeout=90)
 response.raise_for_status()
 text=response.content.decode("utf-8-sig",errors="strict")
 reader=csv.DictReader(StringIO(text));headers=list(reader.fieldnames or [])
 missing=MEMBERSHIP_CSV_REQUIRED-set(headers)
 if missing:
  raise ValueError("Current Kobo membership CSV is missing required columns: "+", ".join(sorted(missing)))
 rows=[];occupied=set();updated=0;skipped_invalid=0;skipped_conflict=0
 for source_row in reader:
  row={key:("" if value is None else str(value)) for key,value in source_row.items()}
  phone=clean_phone(row.get("phone_no"))
  if phone:occupied.add(phone)
  rows.append(row)
 for row in rows:
  if str(row.get("phone_no") or "").strip():continue
  national_id=clean_national_id(row.get("national_id_no"))
  if not re.fullmatch(r"\d{7,8}",national_id):
   skipped_invalid+=1;continue
  generated="07"+national_id
  if generated in occupied:
   skipped_conflict+=1;continue
  row["phone_no"]=generated;occupied.add(generated);updated+=1
 if not updated:
  return {"updated":0,"skipped_invalid_id":skipped_invalid,"skipped_conflict":skipped_conflict}
 output=StringIO(newline="");writer=csv.DictWriter(output,fieldnames=headers,extrasaction="ignore")
 writer.writeheader();writer.writerows(rows)
 fd,temp_path=tempfile.mkstemp(prefix="membership-phone-backfill-",suffix=".csv");os.close(fd)
 try:
  with open(temp_path,"wb") as target:target.write(output.getvalue().encode("utf-8-sig"))
  validate_membership_csv(temp_path)
  replace_kobo_membership_csv(temp_path)
 finally:
  if os.path.exists(temp_path):os.unlink(temp_path)
 return {"updated":updated,"skipped_invalid_id":skipped_invalid,"skipped_conflict":skipped_conflict}

def _all_kobo_membership_submissions():
 if not MEMBERSHIP_ASSET_UID or not KOBO_API_TOKEN:
  raise RuntimeError("MEMBERSHIP_ASSET_UID and KOBO_API_TOKEN must be configured.")
 rows=[]; url=f"{KOBO_BASE_URL}/api/v2/assets/{MEMBERSHIP_ASSET_UID}/data/?limit=1000"
 while url:
  response=requests.get(url,headers=kobo_headers(),timeout=60); response.raise_for_status()
  payload=response.json(); rows.extend(payload.get("results",[])); url=payload.get("next")
 return rows

def _live_kobo_tally_rows():
 """Return the latest live Kobo membership submission per National ID."""
 now=time.time()
 if _KOBO_TALLY_CACHE["rows"] and now-_KOBO_TALLY_CACHE["loaded_at"]<MEMBERSHIP_CSV_CACHE_SECONDS:
  return _KOBO_TALLY_CACHE["rows"]
 with _KOBO_TALLY_LOAD_LOCK:
  now=time.time()
  if _KOBO_TALLY_CACHE["rows"] and now-_KOBO_TALLY_CACHE["loaded_at"]<MEMBERSHIP_CSV_CACHE_SECONDS:
   return _KOBO_TALLY_CACHE["rows"]
  rows={}
  for submission in _all_kobo_membership_submissions():
   member=_register_member_from_kobo(submission)
   national_id=clean_national_id(member.get("member_id"))
   if not national_id:continue
   candidate={
    "national_id_no":national_id,
    "county":str(member.get("county") or "").strip(),
    "constituency":str(member.get("constituency") or "").strip(),
    "ward":str(member.get("ward") or "").strip(),
    "_submission_time":str(member.get("submission_time") or ""),
    "_id":to_int(submission.get("_id")),
   }
   previous=rows.get(national_id)
   if not previous or (candidate["_submission_time"],candidate["_id"]) >= (previous.get("_submission_time",""),previous.get("_id",0)):
    rows[national_id]=candidate
  _KOBO_TALLY_CACHE.update(loaded_at=now,rows=rows)
  return rows

def _register_member_from_kobo(row):
 first=field(row,"members_particulars/first_name","members_particulars/first_name1","basics/first_name","first_name")
 middle=field(row,"members_particulars/other_names","members_particulars/other_names1","members_particulars/middle_name","middle_name")
 surname=field(row,"members_particulars/surname","members_particulars/surname1","basics/surname","surname")
 full_name=" ".join(value for value in (first,middle,surname) if value).strip() or field(row,"stored_particulars_confirmed/full_name","full_name","name")
 return {"member_id":field(row,"basics/national_id_no","national_id_no"),
  "membership_type":"Ordinary Member",
  "serial_no":field(row,MEMBERSHIP_SERIAL_FIELD,"basics/serial_number","serial_no","serial_number","serial"),"full_name":full_name,
  "odm_registration_no":field(row,"members_particulars/odm_membership_no","stored_particulars_confirmed/odm_membership_no_confirmed","odm_membership_no"),
  "phone_no":field(row,"members_particulars/phone_no","basics/phone_no","phone_no","phone"),
  "county":field(row,"electorals_units/county","electorals_units/selected_county","electorals_units/selected_county1","electorals_units/county_name","particulars_confirmation/selected_county1_confirmation","stored_particulars_confirmed/selected_county1_confirmed","county"),
  "constituency":field(row,"electorals_units/constituency","electorals_units/selected_constituency","electorals_units/selected_constituency1","particulars_confirmation/selected_constituency1_confirmation","stored_particulars_confirmed/selected_constituency1_confirmed","constituency"),
  "ward":field(row,"electorals_units/ward","electorals_units/selected_ward","electorals_units/selected_ward1","particulars_confirmation/selected_ward1_confirmation","stored_particulars_confirmed/selected_ward1_confirmed","ward"),
  "polling_station":field(row,"electorals_units/poll_station_label","electorals_units/selected_poll_station1","stored_particulars_confirmed/selected_poll_station1_confirmed","poll_station"),
  "submission_time":str(row.get("_submission_time") or ""),"source":"Kobo submission"}

def _register_member_from_csv(row):
 return {"member_id":str(row.get("national_id_no") or "").strip(),
  "membership_type":str(row.get("membership_type") or "Ordinary Member").strip() or "Ordinary Member",
  "serial_no":str(row.get("serial_no") or row.get("serial_number") or row.get("serial") or "").strip(),
  "full_name":" ".join(str(row.get(key) or "").strip() for key in ("first_name","middle_name","surname") if str(row.get(key) or "").strip()),
  "odm_registration_no":str(row.get("odm_membership_no") or "").strip(),"phone_no":str(row.get("phone_no") or "").strip(),"county":str(row.get("county") or "").strip(),
  "constituency":str(row.get("constituency") or "").strip(),"ward":str(row.get("ward") or "").strip(),
  "polling_station":str(row.get("poll_station") or "").strip(),"submission_time":"","source":MEMBERSHIP_CSV_FILENAME}

def _enrich_register_geography(member):
 """Fill/canonicalize a member's electoral labels from county_main.csv."""
 index=_register_geography_index()
 def first(kind,value,parent_key="",parent_field=""):
  candidates=index[kind].get(station_key(value),[])
  if parent_key and parent_field:
   narrowed=[row for row in candidates if norm_key(row.get(parent_field))==norm_key(parent_key)]
   if narrowed: candidates=narrowed
  return candidates[0] if candidates else None
 county=first("counties",member.get("county"))
 constituency=first("constituencies",member.get("constituency"),(county or {}).get("name"),"county_key")
 ward=first("wards",member.get("ward"),(constituency or {}).get("name"),"constituency_key")
 station=first("stations",member.get("polling_station"),(ward or {}).get("name"),"ward_key")
 if not ward and station: ward=first("wards",station.get("ward_key"))
 if not constituency and ward: constituency=first("constituencies",ward.get("constituency_key"))
 if not county and constituency: county=first("counties",constituency.get("county_key"))
 if county: member["county"]=county.get("label") or member.get("county","")
 if constituency: member["constituency"]=constituency.get("label") or member.get("constituency","")
 if ward: member["ward"]=ward.get("label") or member.get("ward","")
 if station: member["polling_station"]=station.get("label") or member.get("polling_station","")
 return member

def _register_geography_index():
 """Build the register's hierarchy lookups once per worker, not once per voter."""
 global _REGISTER_GEO_INDEX
 if _REGISTER_GEO_INDEX is not None: return _REGISTER_GEO_INDEX
 hierarchy=_hierarchy_cache()
 index={"counties":{},"constituencies":{},"wards":{},"stations":{}}
 sources={
  "counties":hierarchy["counties"],
  "constituencies":[row for rows in hierarchy["constituencies"].values() for row in rows],
  "wards":[row for rows in hierarchy["wards"].values() for row in rows],
  "stations":[row for rows in hierarchy["poll_stations"].values() for row in rows],
 }
 for kind,rows in sources.items():
  for row in rows:
   for alias in {station_key(row.get("name")),station_key(row.get("label"))}:
    if alias: index[kind].setdefault(alias,[]).append(row)
 _REGISTER_GEO_INDEX=index
 return index

def _csv_only_register_members(filters=None):
 """Return filtered legacy-CSV members that do not exist in PostgreSQL."""
 csv_rows=_load_membership_csv()
 members=[]
 for member_id,raw in csv_rows.items():
  member=_enrich_register_geography(_register_member_from_csv(raw))
  member["member_id"]=clean_national_id(member.get("member_id") or member_id)
  if member["member_id"] and (not filters or _filter_register([member],filters)):
   members.append(member)
 if master_register.configured() and members:
  existing=_master_existing_national_ids((member["member_id"] for member in members),include_inactive=True)
  members=[member for member in members if member["member_id"] not in existing]
 return members

_REGISTER_COUNT_CACHE={}
_REGISTER_COUNT_LOCK=threading.Lock()
_REGISTER_SUMMARY_CACHE={}
_REGISTER_SUMMARY_LOCK=threading.Lock()

def authoritative_voters_register_count(filters=None):
 """Count PostgreSQL + legacy CSV without constructing display rows."""
 filters=dict(filters or {})
 cache_key=tuple((key,station_key(filters.get(key))) for key in
                 ("national_id","membership_type","county","constituency","ward","polling_station"))
 now=time.time();cached=_REGISTER_COUNT_CACHE.get(cache_key)
 if cached and now-cached[0]<5:return cached[1],dict(cached[2])
 if master_register.configured():
  with _REGISTER_COUNT_LOCK:
   now=time.time();cached=_REGISTER_COUNT_CACHE.get(cache_key)
   if cached and now-cached[0]<5:return cached[1],dict(cached[2])
   database_count=master_register.voters_register_count(filters)
   legacy_count=len(_csv_only_register_members(filters))
   stats={"source":"postgresql_master_register_plus_legacy_membership",
          "database_records":database_count,"csv_added":legacy_count}
   total=database_count+legacy_count
   _REGISTER_COUNT_CACHE[cache_key]=(now,total,stats)
   return total,dict(stats)
 members,stats=combined_voters_register(filters,limit=0)
 return int(stats.get("unique_members",len(members))),stats

def _all_voted_national_ids():
 """Fetch only voters who have voted; never send the whole register to SQL."""
 try:
  init_voter_access_db()
  with central_control_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""SELECT DISTINCT national_id FROM voter_status
                   WHERE election_id=%s AND voted_at IS NOT NULL""",(ELECTION_ID,))
    voted={clean_national_id(row.get("national_id")) for row in cur.fetchall()
           if clean_national_id(row.get("national_id"))}
    return voted | confirmed_legacy_voter_status(cur).keys()
 except Exception:
  app.logger.warning("Central voted-ID query failed; using local votes",exc_info=True)
  c=con()
  try:
   rows=c.execute("SELECT DISTINCT voter_session FROM demo_votes").fetchall()
   return {clean_national_id(row["voter_session"]) for row in rows
           if clean_national_id(row["voter_session"])}
  finally:c.close()

def authoritative_voters_register_summary(filters=None):
 """Return totals for every voter in the selected filter, not just the page."""
 filters=dict(filters or {})
 cache_key=tuple((key,station_key(filters.get(key))) for key in
                 ("national_id","membership_type","county","constituency","ward","polling_station"))
 now=time.time();cached=_REGISTER_SUMMARY_CACHE.get(cache_key)
 if cached and now-cached[0]<30:return dict(cached[1])
 with _REGISTER_SUMMARY_LOCK:
  now=time.time();cached=_REGISTER_SUMMARY_CACHE.get(cache_key)
  if cached and now-cached[0]<30:return dict(cached[1])
  if master_register.configured():
   legacy=_csv_only_register_members(filters)
   database_total=master_register.voters_register_count(filters)
   database_stations=master_register.voters_register_distinct_stations(filters)
   total=database_total+len(legacy)
   voted_ids=_all_voted_national_ids()
   database_voted=master_register.matching_active_national_ids(voted_ids,filters)
   legacy_voted={clean_national_id(member.get("member_id")) for member in legacy} & voted_ids
   voted=len(database_voted|legacy_voted)
   station_rows=[*database_stations,*legacy]
  else:
   rows,_stats=combined_voters_register(filters,limit=None)
   total=len({clean_national_id(member.get("member_id")) for member in rows
              if clean_national_id(member.get("member_id"))})
   voted_ids=_all_voted_national_ids()
   voted=len({clean_national_id(member.get("member_id")) for member in rows} & voted_ids)
   station_rows=rows
  stations={tuple(station_key(member.get(key)) for key in
                  ("county","constituency","ward","polling_station"))
            for member in station_rows if station_key(member.get("polling_station"))}
  summary={"total":total,"polling_stations":len(stations),"voted":voted,
           "not_voted":max(0,total-voted)}
  _REGISTER_SUMMARY_CACHE[cache_key]=(now,summary)
  return dict(summary)

def combined_voters_register(filters=None,limit=None):
 """Merge master, live Kobo and CSV members by National ID.

 The PostgreSQL master row wins when an ID exists in more than one source.
 This keeps imported/corrected data authoritative while retaining members who
 were registered in Kobo before the master-register migration.
 """
 newest={}; database_records=0
 if master_register.configured():
  # Browser filters submit canonical county_main display labels. Apply the
  # complete hierarchy in PostgreSQL so ward/station requests do not first
  # load and sort an entire constituency.
  master_filters=dict(filters or {})
  # Bound interactive display queries. Loading an entire county into a single
  # web worker caused Render gateway timeouts.
  database_limit=(max(1,int(limit))+1) if limit is not None else None
  master_members=master_register.voters_register_rows(master_filters,limit=database_limit)
  for member in master_members:
   member_id=re.sub(r"\D","",str(member.get("member_id") or ""))
   if member_id:
    member["member_id"]=member_id;member["source"]="PostgreSQL master register"
    newest[member_id]=member
 # With PostgreSQL active, membership_registration.csv is the legacy Kobo
 # register snapshot. Do not paginate through every live Kobo submission on
 # each admin page load; that was the principal source of slow register views.
 if master_register.configured():
  kobo_rows=[]
 else:
  kobo_rows=_all_kobo_membership_submissions()
 for raw in kobo_rows:
  member=_register_member_from_kobo(raw); member_id=re.sub(r"\D","",member["member_id"])
  if not member_id: continue
  member["member_id"]=member_id; existing=newest.get(member_id)
  if not existing:
   newest[member_id]=member
  elif existing.get("source")!="PostgreSQL master register" and member["submission_time"]>=existing.get("submission_time",""):
   newest[member_id]=member
 csv_rows=_load_membership_csv(); csv_added=0; csv_fields_filled=0
 # Compatibility with deployments whose Render build briefly loads an older
 # master_register module during a rolling restart.  The legacy module has no
 # tombstone reader, so the register must not fail merely because that optional
 # helper is absent.
 inactive_reader=getattr(master_register,"inactive_national_ids",None)
 inactive_master_ids=(inactive_reader()
                      if callable(inactive_reader) and master_register.configured() and csv_rows else set())
 for member_id,raw in csv_rows.items():
  if member_id in inactive_master_ids:continue
  csv_member=_register_member_from_csv(raw)
  if member_id not in newest: newest[member_id]=csv_member; csv_added+=1
  else:
   for key in ("serial_no","full_name","odm_registration_no","phone_no","membership_type","county","constituency","ward","polling_station"):
    if not str(newest[member_id].get(key) or "").strip() and str(csv_member.get(key) or "").strip():
     newest[member_id][key]=csv_member[key]; csv_fields_filled+=1
 members=[_enrich_register_geography(member) for member in newest.values()]
 def id_sort_key(member):
  value=str(member.get("member_id") or "").strip()
  digits=re.sub(r"\D","",value)
  return (0,int(digits),value) if digits else (1,0,value.lower())
 members.sort(key=lambda member:(station_key(member.get("county")),station_key(member.get("constituency")),station_key(member.get("ward")),station_key(member.get("polling_station")),id_sort_key(member)))
 if filters:members=_filter_register(members,filters)
 database_records=sum(1 for member in members if member.get("source")=="PostgreSQL master register")
 unique_total=len(members)
 if limit is not None and master_register.configured():
  unique_total,count_stats=authoritative_voters_register_count(filters)
  database_records=count_stats.get("database_records",database_records)
  csv_added=count_stats.get("csv_added",csv_added)
 if limit is not None:members=members[:int(limit)]
 return members,{"source":"postgresql_master_register_plus_legacy_membership" if master_register.configured() else "legacy_membership",
                 "database_records":database_records,"displayed_records":len(members),
                 "kobo_submissions":len(kobo_rows),"csv_records":len(csv_rows),"csv_added":csv_added,
                 "csv_fields_filled":csv_fields_filled,"unique_members":unique_total}

def _register_filters():
 filters={key:(request.args.get(key) or "").strip() for key in ("county","constituency","ward","polling_station")}
 filters["national_id"]=clean_national_id(request.args.get("national_id"))
 membership_type=(request.args.get("membership_type") or "").strip()
 filters["membership_type"]=membership_type if membership_type in {"Ordinary Member","Life Member","Election Official"} else ""
 return filters

def _register_hierarchy_options(filters):
 """Return the county_main.csv branch matching the current register filters."""
 hierarchy=_hierarchy_cache()
 def chosen(rows,value):
  wanted=station_key(value)
  return next((row for row in rows if wanted and wanted in (station_key(row.get("name")),station_key(row.get("label")))),None)
 counties=hierarchy["counties"]
 county=chosen(counties,filters.get("county"))
 constituencies=hierarchy["constituencies"].get(norm_key((county or {}).get("name","")),[]) if county else []
 constituency=chosen(constituencies,filters.get("constituency"))
 wards=hierarchy["wards"].get(norm_key((constituency or {}).get("name","")),[]) if constituency else []
 ward=chosen(wards,filters.get("ward"))
 stations=hierarchy["poll_stations"].get(norm_key((ward or {}).get("name","")),[]) if ward else []
 return {"counties":counties,"constituencies":constituencies,"wards":wards,"stations":stations}

def _filter_register(members,filters):
 def matches(member):
  if filters.get("national_id") and clean_national_id(member.get("member_id"))!=filters["national_id"]:
   return False
  if filters.get("membership_type") and str(member.get("membership_type") or "Ordinary Member").strip()!=filters["membership_type"]:
   return False
  return all(not filters.get(key) or station_key(member.get(key))==station_key(filters[key])
             for key in ("county","constituency","ward","polling_station"))
 return [member for member in members if matches(member)]

def _register_station_groups(members):
 groups=[]
 for member in members:
  key=tuple(member.get(k,"") for k in ("county","constituency","ward","polling_station"))
  if not groups or groups[-1][0]!=key: groups.append((key,[]))
  groups[-1][1].append(member)
 return groups

def _register_scope_label(filters):
 if filters.get("polling_station"):return "at "+filters["polling_station"]
 if filters.get("ward"):return "in "+filters["ward"]+" Ward"
 if filters.get("constituency"):return "in "+filters["constituency"]+" Constituency"
 if filters.get("county"):return "in "+filters["county"]+" County"
 return "in the selected register"

VOTER_TOTAL_LEVELS={
 "county":("County",("county",),()),
 "constituency":("Constituency",("county","constituency"),("county",)),
 # A county may preview every ward across all of its constituencies. Selecting
 # a constituency remains an optional narrowing filter, not a requirement.
 "ward":("Ward",("county","constituency","ward"),("county",)),
 "polling_station":("Polling Station",("county","constituency","ward","polling_station"),("county","constituency","ward")),
}

def _voter_totals_request():
 level=str(request.args.get("level") or "county").strip()
 if level not in VOTER_TOTAL_LEVELS:level="county"
 filters={key:str(request.args.get(key) or "").strip()
          for key in ("county","constituency","ward","polling_station")}
 return level,filters

def _voter_totals_missing_parent(level,filters):
 _label,_fields,required=VOTER_TOTAL_LEVELS[level]
 return next((key for key in required if not filters.get(key)),None)

def combined_voter_totals(level,filters):
 """Return exact grouped totals from master voters plus legacy-only members."""
 label,fields,_required=VOTER_TOTAL_LEVELS[level]
 missing=_voter_totals_missing_parent(level,filters)
 if missing:
  raise ValueError(f"Select a {missing.replace('_',' ')} before generating totals per {label.lower()}.")
 grouped={}
 display={}
 database_records=0
 if master_register.configured():
  grouped_reader=getattr(master_register,"voters_register_grouped_totals",None)
  if callable(grouped_reader):
   database_rows=grouped_reader(fields,filters)
  else:
   # Compatibility with deployments where app.py updated before the local
   # master_register.py module. Aggregate the established summary-row API in
   # memory rather than failing the administrator's PDF with AttributeError.
   summary_reader=getattr(master_register,"voters_register_summary_rows",None)
   source_rows=(summary_reader(filters) if callable(summary_reader)
                else master_register.voters_register_rows(filters))
   fallback_grouped={};fallback_display={}
   for source_row in source_rows:
    values=tuple(str(source_row.get(field) or "").strip() for field in fields)
    key=tuple(station_key(value) for value in values)
    fallback_grouped[key]=fallback_grouped.get(key,0)+1
    fallback_display.setdefault(key,values)
   database_rows=[{**{field:fallback_display[key][index]
                      for index,field in enumerate(fields)},
                   "registered_voters":count}
                  for key,count in fallback_grouped.items()]
  for row in database_rows:
   values=tuple(str(row.get(field) or "").strip() for field in fields)
   key=tuple(station_key(value) for value in values)
   count=to_int(row.get("registered_voters"))
   grouped[key]=grouped.get(key,0)+count;display.setdefault(key,values);database_records+=count
  legacy_members=_csv_only_register_members(filters)
 else:
  legacy_members,_stats=combined_voters_register(filters)
 for member in legacy_members:
  values=tuple(str(member.get(field) or "").strip() for field in fields)
  key=tuple(station_key(value) for value in values)
  grouped[key]=grouped.get(key,0)+1;display.setdefault(key,values)
 rows=[]
 for key,count in grouped.items():
  values=display[key]
  rows.append({**{field:values[index] for index,field in enumerate(fields)},
               "registered_voters":int(count)})
 rows.sort(key=lambda row:tuple(station_key(row.get(field)) for field in fields))
 return rows,{"level":level,"level_label":label,"fields":fields,
              "database_records":database_records,"legacy_records":len(legacy_members),
              "total":sum(row["registered_voters"] for row in rows)}

BALLOT_CHECKLIST_POSITIONS=(
 ("governor","Governor"),("senator","Senator"),
 ("woman_rep","Woman Representative"),("mna","MNA"),("mca","MCA")
)

def attach_ballot_checklists(rows):
 """Attach five scope-aware nomination-ballot availability checks."""
 if not rows:return rows
 # Load the complete approved catalogue once for each county represented by
 # the displayed rows.
 county_catalogs={}
 county_labels={}
 for row in rows:
  county=str(row.get("county") or "").strip();key=station_key(county)
  if key and key not in county_labels:county_labels[key]=county
 for key,county in county_labels.items():
  county_catalogs[key]=candidate_portal_catalog({"county":county})
 constituency_catalogs={};ward_catalogs={}
 for row in rows:
  county_key=station_key(row.get("county"))
  county_catalog=county_catalogs.get(county_key,{})
  statuses={}
  for position,label in BALLOT_CHECKLIST_POSITIONS:
   if position in ("governor","senator","woman_rep"):
    count=len(county_catalog.get(position,[]))
   elif position=="mna":
    constituency=str(row.get("constituency") or "").strip()
    scope_key=(county_key,station_key(constituency))
    if scope_key not in constituency_catalogs:
     constituency_catalogs[scope_key]=candidate_portal_catalog({
      "county":str(row.get("county") or "").strip(),
      "constituency":constituency}) if constituency else {}
    count=len(constituency_catalogs[scope_key].get(position,[]))
   else:
    constituency=str(row.get("constituency") or "").strip()
    ward=str(row.get("ward") or "").strip()
    scope_key=(county_key,station_key(constituency),station_key(ward))
    if scope_key not in ward_catalogs:
     ward_catalogs[scope_key]=candidate_portal_catalog({
      "county":str(row.get("county") or "").strip(),
      "constituency":constituency,"ward":ward}) if constituency and ward else {}
    count=len(ward_catalogs[scope_key].get(position,[]))
   # A paper ballot is required only for a contested position.  A sole
   # approved candidate remains in the electronic voting catalogue but is
   # handled administratively as an unopposed/direct-nomination candidate.
   state="contested" if count>=2 else ("unopposed" if count==1 else "missing")
   statuses[position]={"label":label,"exists":count>=2,"count":count,
                       "state":state,"unopposed":count==1}
  row["ballot_statuses"]=statuses
 return rows

def voter_totals_pdf(rows,meta,filters):
 output=BytesIO();styles=getSampleStyleSheet();page_width,_=landscape(A4)
 font_dir=os.path.join(app.root_path,"static","fonts")
 regular_font=os.path.join(font_dir,"DejaVuSans.ttf")
 bold_font=os.path.join(font_dir,"DejaVuSans-Bold.ttf")
 pdf_font="Helvetica";pdf_bold_font="Helvetica-Bold"
 if os.path.isfile(regular_font) and os.path.isfile(bold_font):
  if "DejaVuSans" not in pdfmetrics.getRegisteredFontNames():
   pdfmetrics.registerFont(TTFont("DejaVuSans",regular_font))
  if "DejaVuSans-Bold" not in pdfmetrics.getRegisteredFontNames():
   pdfmetrics.registerFont(TTFont("DejaVuSans-Bold",bold_font))
  pdf_font="DejaVuSans";pdf_bold_font="DejaVuSans-Bold"
 title_style=ParagraphStyle("VoterTotalsTitle",parent=styles["Title"],fontName="Helvetica-Bold",
  fontSize=16,leading=19,alignment=TA_CENTER,textColor=colors.HexColor("#14213d"),spaceAfter=5)
 subtitle=ParagraphStyle("VoterTotalsSubtitle",parent=styles["BodyText"],fontSize=9,leading=12,
  alignment=TA_CENTER,textColor=colors.HexColor("#444444"),spaceAfter=6)
 small=ParagraphStyle("VoterTotalsSmall",parent=styles["BodyText"],fontSize=8,leading=10)
 header=ParagraphStyle("VoterTotalsHeader",parent=small,fontName="Helvetica-Bold",textColor=colors.white,alignment=TA_CENTER)
 mark_style=ParagraphStyle("VoterTotalsMark",parent=small,fontName=pdf_bold_font,fontSize=13,
  leading=14,alignment=TA_CENTER)
 summary_label=ParagraphStyle("VoterTotalsSummaryLabel",parent=small,fontName=pdf_bold_font)
 def footer(canvas,doc):
  canvas.saveState();canvas.setFont("Helvetica",7);canvas.setFillColor(colors.HexColor("#555555"))
  canvas.drawString(14*mm,8*mm,"ODM Voter Totals — Administrative Report")
  canvas.drawRightString(page_width-14*mm,8*mm,f"Page {doc.page}");canvas.restoreState()
 doc=SimpleDocTemplate(output,pagesize=landscape(A4),rightMargin=14*mm,leftMargin=14*mm,
  topMargin=11*mm,bottomMargin=14*mm,title=f"ODM Voter Totals by {meta['level_label']}")
 story=[];logo_path=odm_report_emblem_path()
 if os.path.isfile(logo_path):story.append(RLImage(logo_path,width=178*mm,height=36.8*mm,kind="proportional"))
 scope_parts=[f"{key.replace('_',' ').title()}: {value}" for key,value in filters.items() if value]
 scope=" | ".join(scope_parts) if scope_parts else "National register"
 story.extend([Paragraph(f"REGISTERED VOTERS BY {escape(meta['level_label'].upper())}",title_style),
  Paragraph(escape(scope),subtitle),
  Paragraph(f"Generated: {kenya_now().strftime('%d %B %Y, %H:%M:%S')} EAT",subtitle)])
 fields=meta["fields"]
 pdf_position_labels={"governor":"Governor","senator":"Senator",
                      "woman_rep":"Woman Rep","mna":"MNA","mca":"MCA"}
 headings=["No.",*[field.replace("_"," ").title() for field in fields],"Registered Voters",
           *[pdf_position_labels[key] for key,_label in BALLOT_CHECKLIST_POSITIONS]]
 data=[[Paragraph(escape(value),header) for value in headings]]
 for number,row in enumerate(rows,1):
  statuses=row.get("ballot_statuses",{})
  values=[str(number),*[str(row.get(field) or "Not specified") for field in fields],f"{row['registered_voters']:,}"]
  cells=[Paragraph(escape(value),small) for value in values]
  cells.extend(Paragraph("✓" if statuses.get(key,{}).get("exists") else "✕",mark_style)
               for key,_label in BALLOT_CHECKLIST_POSITIONS)
  data.append(cells)
 total_row=["",*([""]*(len(fields)-1)),"GRAND TOTAL",f"{meta['total']:,}",
            *([""]*len(BALLOT_CHECKLIST_POSITIONS))]
 data.append([Paragraph(escape(value),header if index in (len(fields),len(fields)+1) else small)
              for index,value in enumerate(total_row)])
 available=269*mm;number_width=10*mm;total_width=29*mm
 status_widths=[18*mm,18*mm,24*mm,16*mm,16*mm]
 geo_width=(available-number_width-total_width-sum(status_widths))/max(1,len(fields))
 table=Table(data,colWidths=[number_width,*([geo_width]*len(fields)),total_width,*status_widths],repeatRows=1,hAlign="LEFT")
 voter_column=len(fields)+1;status_start=voter_column+1
 table_style=[
  ("BACKGROUND",(0,0),(-1,0),colors.HexColor("#ef7d00")),("TEXTCOLOR",(0,0),(-1,0),colors.white),
  ("BACKGROUND",(0,-1),(-1,-1),colors.HexColor("#14213d")),("TEXTCOLOR",(0,-1),(-1,-1),colors.white),
  ("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#999999")),("VALIGN",(0,0),(-1,-1),"MIDDLE"),
  ("ALIGN",(voter_column,1),(voter_column,-1),"RIGHT"),("ALIGN",(status_start,1),(-1,-1),"CENTER"),
  ("LEFTPADDING",(0,0),(-1,-1),3),("RIGHTPADDING",(0,0),(-1,-1),3),
  ("TOPPADDING",(0,0),(-1,-1),4),("BOTTOMPADDING",(0,0),(-1,-1),4),
  ("ROWBACKGROUNDS",(0,1),(-1,-2),[colors.white,colors.HexColor("#f5f7fa")])]
 for row_index,row in enumerate(rows,1):
  statuses=row.get("ballot_statuses",{})
  for offset,(key,_label) in enumerate(BALLOT_CHECKLIST_POSITIONS):
   exists=bool(statuses.get(key,{}).get("exists"))
   cell=(status_start+offset,row_index)
   table_style.extend([("BACKGROUND",cell,cell,colors.HexColor("#e8f7ec") if exists else colors.HexColor("#fdeaea")),
                       ("TEXTCOLOR",cell,cell,colors.HexColor("#176b2c") if exists else colors.HexColor("#9b1c1c")),
                       ("FONTNAME",cell,cell,"Helvetica-Bold")])
 table.setStyle(TableStyle(table_style))
 ballot_quantities={key:sum(int(row.get("registered_voters") or 0)
                            for row in rows
                            if row.get("ballot_statuses",{}).get(key,{}).get("exists"))
                    for key,_label in BALLOT_CHECKLIST_POSITIONS}
 quantity_data=[[Paragraph("Ballot Category",header),Paragraph("Required Ballots to Print",header)]]
 for key,label in BALLOT_CHECKLIST_POSITIONS:
  quantity_data.append([Paragraph(escape(label),summary_label),
                        Paragraph(f"{ballot_quantities[key]:,}",summary_label)])
 total_ballot_sheets=sum(ballot_quantities.values())
 quantity_data.append([Paragraph("TOTAL BALLOT PAPERS",header),
                       Paragraph(f"{total_ballot_sheets:,}",header)])
 quantity_table=Table(quantity_data,colWidths=[78*mm,58*mm],hAlign="LEFT",repeatRows=1)
 quantity_table.setStyle(TableStyle([
  ("BACKGROUND",(0,0),(-1,0),colors.HexColor("#ef7d00")),("TEXTCOLOR",(0,0),(-1,0),colors.white),
  ("BACKGROUND",(0,-1),(-1,-1),colors.HexColor("#14213d")),("TEXTCOLOR",(0,-1),(-1,-1),colors.white),
  ("GRID",(0,0),(-1,-1),0.4,colors.HexColor("#999999")),("VALIGN",(0,0),(-1,-1),"MIDDLE"),
  ("ALIGN",(1,1),(1,-1),"RIGHT"),("ROWBACKGROUNDS",(0,1),(-1,-2),[colors.white,colors.HexColor("#f5f7fa")]),
  ("LEFTPADDING",(0,0),(-1,-1),5),("RIGHTPADDING",(0,0),(-1,-1),5),
  ("TOPPADDING",(0,0),(-1,-1),4),("BOTTOMPADDING",(0,0),(-1,-1),4)]))
 story.extend([table,Spacer(1,5*mm),Paragraph(
  "Ballot checks: ✓ = contested ballot (two or more approved candidates); ✕ = no printable ballot. A one-candidate contest is unopposed/direct nomination and is not printed.",small),
  Spacer(1,4*mm),Paragraph("BALLOT PAPERS REQUIRED FOR THIS FILTER",title_style),
  Paragraph("Each voter requires one ballot in every available category. A category with no approved ballot in a row contributes zero to its print quantity.",small),
  Spacer(1,2*mm),quantity_table,Spacer(1,3*mm),Paragraph(
  f"Source: active PostgreSQL master register ({meta['database_records']:,}) plus Kobo/legacy-only members ({meta['legacy_records']:,}); duplicate National IDs use the master record.",small)])
 doc.build(story,onFirstPage=footer,onLaterPages=footer)
 return output.getvalue()

def _ballot_candidates_for_position(catalog,position,geo):
 candidates=list(catalog.get(position,[]))
 scope_key={"governor":"county","senator":"county","woman_rep":"county",
            "mna":"constituency","mca":"ward"}.get(position)
 if scope_key:
  wanted=station_key(geo.get(scope_key))
  candidates=[candidate for candidate in candidates
              if not station_key(candidate.get(scope_key))
              or station_key(candidate.get(scope_key))==wanted]
 return candidates

def _emergency_ballot_filters():
 return {key:(request.args.get(key) or "").strip()
         for key in ("county","constituency","ward","polling_station")}

def _validated_ballot_geo(filters):
 if not all(filters.get(key) for key in ("county","constituency","ward","polling_station")):
  raise ValueError("Filter to one polling station before generating ballots.")
 options=_register_hierarchy_options(filters)
 wanted=station_key(filters["polling_station"])
 station=next((row for row in options.get("stations",[])
               if wanted in {station_key(row.get("name")),station_key(row.get("label"))}),None)
 if not station:raise ValueError("The selected polling station is not valid for this ward.")
 return {**filters,"polling_station":station.get("label") or filters["polling_station"],
         "polling_station_code":full_polling_station_code(station.get("poll_station_code"))}

_BALLOT_PHOTO_CACHE={}
def _ballot_candidate_photo(url,scale=1):
 value=str(url or "").strip()
 if not value:return Paragraph("PHOTO",getSampleStyleSheet()["Normal"])
 absolute=urljoin(CANDIDATE_PORTAL_BASE_URL.rstrip("/")+"/",value)
 cached=_BALLOT_PHOTO_CACHE.get(absolute)
 if cached is None:
  try:
   response=requests.get(absolute,timeout=(3,8));response.raise_for_status()
   image=PILImage.open(BytesIO(response.content));image.verify()
   cached=response.content
  except Exception:
   cached=b""
  _BALLOT_PHOTO_CACHE[absolute]=cached
 if not cached:return Paragraph("PHOTO",getSampleStyleSheet()["Normal"])
 return RLImage(BytesIO(cached),width=22*mm*scale,height=26*mm*scale,kind="proportional")

def _draw_emergency_ballot_watermark(canvas,doc):
 """Tile a faint ODM logo behind the content on every generated ballot page."""
 page_width,page_height=canvas._pagesize
 canvas.saveState()
 try:
  canvas.setFillColor(colors.HexColor("#fff7ed"))
  canvas.rect(0,0,page_width,page_height,stroke=0,fill=1)
  from reportlab.lib.utils import ImageReader
  logo=ImageReader(os.path.join(app.root_path,"static","terminal_party_emblem.webp"))
  canvas.setFillAlpha(0.12)
  size=24*mm
  for column in range(4):
   x=page_width*(column+0.5)/4
   y=page_height-15*mm
   while y>=15*mm:
    canvas.drawImage(logo,x-size/2,y-size/2,width=size,height=size,
                     preserveAspectRatio=True,anchor="c",mask="auto")
    y-=30*mm
 finally:
  canvas.restoreState()


def _paper_ballot_height_mm(candidates):
 rows=[candidates[i:i+2] for i in range(0,len(candidates),2)]
 ticket_rows=sum(any(candidate.get("running_mate") for candidate in row) for row in rows)
 return max(210,116+32*len(rows)+21*ticket_rows)


PAPER_BALLOT_TITLES = {
 "governor": "GOVERNOR / KURA YA GAVANA",
 "senator": "SENATOR / KURA YA SENETA",
 "woman_rep": "WOMEN REP / KURA YA MWAKILISHI YA WAMAMA",
 "mna": "MNA / KURA YA MBUNGE",
 "mca": "MCA / KURA YA MCA",
}


def _emergency_ballot_sections(geo,requested):
 """Return the exact approved ballot sections shared by preview and PDF."""
 valid={key for key,_,_ in ELECTIONS}
 if requested!="all" and requested not in valid:
  raise ValueError("Select a valid election position.")
 catalog=candidate_portal_catalog(geo)
 sections=[]
 for key,title,_scope in ELECTIONS:
  if requested not in ("all",key):continue
  candidates=[]
  for candidate in _ballot_candidates_for_position(catalog,key,geo):
   item=dict(candidate)
   photo=str(item.get("photo_url") or "").strip()
   item["preview_photo_url"]=urljoin(CANDIDATE_PORTAL_BASE_URL.rstrip("/")+"/",photo) if photo else ""
   if item.get("running_mate"):
    mate=dict(item["running_mate"])
    mate_photo=mate.get("photo_url")
    mate["preview_photo_url"]=urljoin(CANDIDATE_PORTAL_BASE_URL.rstrip("/")+"/",mate_photo) if mate_photo else ""
    item["running_mate"]=mate
   candidates.append(item)
  # Do not remove the sole candidate from the voting catalogue.  This rule is
  # deliberately confined to paper-ballot generation.
  if len(candidates)>=2:
   sections.append({"key":key,"title":title,"ballot_title":PAPER_BALLOT_TITLES.get(key,title.upper()),"candidates":candidates,
                    "preview_min_height_mm":_paper_ballot_height_mm(candidates)})
  elif len(candidates)==1 and requested==key:
   raise ValueError(
    f"Ballot printing is not allowed for {title}: {candidates[0].get('name') or 'the approved candidate'} "
    "is unopposed and must be processed for direct nomination."
   )
 if not sections:
  raise ValueError("No contested positions are available for ballot printing at the selected polling station. Positions with one approved candidate are unopposed and must be processed for direct nomination.")
 return sections
 # A fine security frame and footer give the printed ballot a formal finish
 # without competing with the voting boxes.
 canvas.saveState()
 try:
  canvas.setStrokeColor(colors.HexColor("#ef7d00"))
  canvas.setFillColor(colors.HexColor("#14213d"))
  try:canvas.setStrokeAlpha(0.32);canvas.setFillAlpha(0.48)
  except Exception:
   canvas.setStrokeColor(colors.HexColor("#efb36d"));canvas.setFillColor(colors.HexColor("#687082"))
  canvas.setLineWidth(0.65)
  canvas.rect(4*mm,4*mm,page_width-8*mm,page_height-8*mm,stroke=1,fill=0)
  canvas.setFont("Helvetica-Bold",5.8)
  canvas.drawCentredString(page_width/2,4.9*mm,"ODM - OFFICIAL NOMINATION BALLOT")
 finally:
  canvas.restoreState()

@app.get("/admin/emergency-ballots")
def admin_emergency_ballots():
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.full_path))
 filters=_emergency_ballot_filters()
 requested=(request.args.get("position") or "all").strip().lower()
 copies=max(1,min(50,to_int(request.args.get("copies") or 1)))
 preview_requested=str(request.args.get("preview") or "").strip()=="1"
 preview_sections=[];preview_geo=None;preview_error=None
 if preview_requested:
  try:
   preview_geo=_validated_ballot_geo(filters)
   preview_sections=_emergency_ballot_sections(preview_geo,requested)
  except Exception as exc:
   preview_error=str(exc)
 return render_template("admin_emergency_ballots.html",filters=filters,
                        options=_register_hierarchy_options(filters),
                        positions=[("all","All positions")]+[(key,title) for key,title,_ in ELECTIONS],
                        requested_position=requested,copies=copies,preview_requested=preview_requested,
                        preview_sections=preview_sections,preview_geo=preview_geo,preview_error=preview_error,
                        candidate_portal_base_url=CANDIDATE_PORTAL_BASE_URL)

@app.get("/admin/emergency-ballot-banner-v23-209.png")
def emergency_ballot_banner_v23_209():
 """Serve the current ballot banner without browser or proxy caching."""
 if not repository_admin_logged_in():
  return Response("Administrator login required.",status=403,mimetype="text/plain")
 path=os.path.join(app.root_path,"static","odm_paper_ballot_header_v1.png")
 if not os.path.isfile(path):return Response("Ballot banner is unavailable.",status=404,mimetype="text/plain")
 response=send_file(path,mimetype="image/png",max_age=0,conditional=False)
 response.headers["Cache-Control"]="no-store, no-cache, must-revalidate, max-age=0"
 response.headers["Pragma"]="no-cache";response.headers["Expires"]="0"
 return response

@app.get("/admin/emergency-ballots.pdf")
def download_emergency_ballots_pdf():
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.full_path))
 try:
  geo=_validated_ballot_geo(_emergency_ballot_filters())
  requested=(request.args.get("position") or "all").strip().lower()
  copies=max(1,min(50,to_int(request.args.get("copies") or 1)))
  sections=_emergency_ballot_sections(geo,requested)
  output=BytesIO();writer=PdfWriter()
  styles=getSampleStyleSheet()
  title_style=ParagraphStyle("BallotTitle",parent=styles["Title"],fontSize=15,leading=17,
                             textColor=colors.HexColor("#ef7d00"),spaceAfter=3*mm)
  small=ParagraphStyle("BallotSmall",parent=styles["Normal"],fontSize=7.5,leading=9)
  name_style=ParagraphStyle("CandidateName",parent=styles["Normal"],fontSize=9,leading=10.5,fontName="Helvetica-Bold")
  # Versioned filename forces Render/browser caches to load the current NECC
  # ballot banner instead of retaining the earlier 20th-anniversary artwork.
  logo_path=os.path.join(app.root_path,"static","odm_paper_ballot_header_v1.png")
  for copy_number in range(1,copies+1):
   for section in sections:
    position,title=section["key"],section["title"]
    page_height=_paper_ballot_height_mm(section["candidates"])*mm
    page_output=BytesIO()
    doc=SimpleDocTemplate(page_output,pagesize=(A5[0],page_height),leftMargin=8*mm,rightMargin=8*mm,
                          topMargin=7*mm,bottomMargin=7*mm,
                          title="ODM Emergency Paper Ballot")
    story=[]
    if os.path.isfile(logo_path):story.append(RLImage(logo_path,width=126*mm,height=26.1*mm,kind="proportional"))
    story.append(Paragraph(str(escape(section["ballot_title"])),title_style))
    story.append(Paragraph("TRAINING / SIMULATION ONLY - use only when authorised after electronic voting failure",small))
    station_ref=full_polling_station_code(geo.get("polling_station_code")) or re.sub(r"[^A-Za-z0-9]+","",geo["polling_station"])[:18]
    details=[[Paragraph("Election position",small),Paragraph(str(escape(title)),name_style)],
             [Paragraph("Polling station",small),Paragraph(str(escape(geo["polling_station"])),name_style)],
             [Paragraph("Ward / Constituency",small),Paragraph(str(escape(geo["ward"]+" / "+geo["constituency"])),small)],
             [Paragraph("County",small),Paragraph(str(escape(geo["county"])),small)],
             [Paragraph("Ballot reference",small),Paragraph(str(escape(f"{station_ref}-{position.upper()}-{copy_number:03d}")),small)]]
    detail_table=Table(details,colWidths=[32*mm,94*mm])
    detail_table.setStyle(TableStyle([("GRID",(0,0),(-1,-1),0.45,colors.grey),
                                      ("BACKGROUND",(0,0),(0,-1),colors.HexColor("#fff1d6")),
                                      ("VALIGN",(0,0),(-1,-1),"MIDDLE"),
                                      ("LEFTPADDING",(0,0),(-1,-1),3),("RIGHTPADDING",(0,0),(-1,-1),3)]))
    story.extend([Spacer(1,2*mm),detail_table,Spacer(1,3*mm),
                  Paragraph("Place one clear mark in the box beside one choice / Weka alama ndani ya sanduku kwa uliyemchagua pekee.",name_style),Spacer(1,2*mm)])
    cards=[]
    for number,candidate in enumerate(section["candidates"],1):
     card_style=ParagraphStyle("CardName",parent=name_style,fontSize=6.6,leading=7.3,fontName="Helvetica")
     candidate_text=Paragraph(str(escape(candidate.get("name") or "Unnamed candidate")),card_style)
     checkbox=Paragraph("[&nbsp;&nbsp;]",ParagraphStyle("VoteBox",parent=styles["Normal"],fontSize=13,alignment=TA_CENTER))
     card_rows=[[_ballot_candidate_photo(candidate.get("photo_url")),candidate_text,checkbox]]
     mate=candidate.get("running_mate")
     if mate:
      deputy_text=Paragraph(str(escape(mate.get("name") or ""))+"<br/>Deputy Governor",card_style)
      card_rows=[[
       [_ballot_candidate_photo(candidate.get("photo_url")),candidate_text],
       [_ballot_candidate_photo(mate.get("photo_url"),scale=2/3 if position=="governor" else 1),deputy_text],
       checkbox,
      ]]
     card=Table(card_rows,colWidths=[24*mm,24*mm,15*mm],
                minRowHeights=[43*mm if mate else 29*mm])
     card_styles=[("BOX",(0,0),(-1,-1),0.8,colors.black),("INNERGRID",(0,0),(-1,-1),0.35,colors.grey),
                  ("VALIGN",(0,0),(-1,-1),"MIDDLE"),("ALIGN",(0,0),(0,-1),"CENTER"),
                  ("ALIGN",(-1,0),(-1,-1),"CENTER"),("LEFTPADDING",(0,0),(-1,-1),2),
                  ("RIGHTPADDING",(0,0),(-1,-1),2)]
     card.setStyle(TableStyle(card_styles))
     cards.append(card)
    card_rows=[]
    for start in range(0,len(cards),2):
     card_rows.append([cards[start],cards[start+1] if start+1<len(cards) else ""])
    table=Table(card_rows,colWidths=[63*mm,63*mm],hAlign="CENTER")
    table.setStyle(TableStyle([("VALIGN",(0,0),(-1,-1),"TOP"),("LEFTPADDING",(0,0),(-1,-1),1),
                               ("RIGHTPADDING",(0,0),(-1,-1),1),("TOPPADDING",(0,0),(-1,-1),1),
                               ("BOTTOMPADDING",(0,0),(-1,-1),1)]))
    story.extend([table,Spacer(1,3*mm),Paragraph("Presiding Officer stamp/signature: __________________________________",small),
                  Spacer(1,2*mm),Paragraph("Do not write the voter's name or National ID on this ballot.",small)])
    doc.build(story,onFirstPage=_draw_emergency_ballot_watermark,
              onLaterPages=_draw_emergency_ballot_watermark)
    page_output.seek(0);reader=PdfReader(page_output)
    if len(reader.pages)!=1:
     raise ValueError(f"The {title} ballot could not fit on one page.")
    writer.add_page(reader.pages[0])
  writer.write(output)
  output.seek(0)
  filename="A5_emergency_ballots_"+re.sub(r"[^A-Za-z0-9]+","_",geo["polling_station"]).strip("_")+".pdf"
  return send_file(output,mimetype="application/pdf",as_attachment=True,download_name=filename,max_age=0)
 except Exception as exc:
  app.logger.exception("Emergency ballot PDF generation failed")
  return Response("Emergency ballots could not be generated: "+str(exc),status=502,mimetype="text/plain")


def confirmed_legacy_voter_status(cur, national_ids=None):
 """Read legacy participation only when every retained event exists centrally."""
 if national_ids is not None and not national_ids:
  return {}
 local=con()
 try:
  where=""
  params=[]
  if national_ids is not None:
   where=" WHERE voter_session IN ("+",".join("?" for _ in national_ids)+")"
   params=list(national_ids)
  rows=local.execute("""SELECT voter_session,poll_station,dashboard_event_id
                       FROM demo_votes"""+where,params).fetchall()
 finally:
  local.close()
 ballots={}
 for row in rows:
  voter=clean_national_id(row["voter_session"])
  if voter:
   ballots.setdefault(voter,[]).append(row)
 event_ids=list({row["dashboard_event_id"] for row in rows if row["dashboard_event_id"]})
 if not event_ids:
  return {}
 cur.execute("""SELECT event_id FROM simulation_dashboard_vote_events
                WHERE event_id=ANY(%s)""",(event_ids,))
 recorded={row["event_id"] for row in cur.fetchall()}
 return {
  voter:{"status":"Voted","voted_at":None,"voted_at_station":str(ballot[0]["poll_station"] or ""),
         "voting_method":"Electronic"}
  for voter,ballot in ballots.items()
  if all(row["dashboard_event_id"] in recorded for row in ballot)
 }


def voter_participation_status(national_ids, *, require_central=False):
 """Bulk-read participation status without exposing ballot selections."""
 ids=[];seen=set()
 for value in national_ids:
  national_id=clean_national_id(value)
  if national_id and national_id not in seen:
   seen.add(national_id);ids.append(national_id)
 if not ids:return {}
 statuses={}
 try:
  init_voter_access_db()
  with central_control_db() as conn:
   with conn.cursor() as cur:
    cur.execute("""SELECT national_id,voted_at,voted_at_station,verified_by FROM voter_status
                   WHERE election_id=%s AND national_id=ANY(%s) AND voted_at IS NOT NULL""",
                (ELECTION_ID,ids))
    for row in cur.fetchall():
     national_id=clean_national_id(row.get("national_id"))
     statuses[national_id]={"status":"Voted","voted_at":row.get("voted_at"),
                            "voted_at_station":str(row.get("voted_at_station") or ""),
                            "voting_method":("Paper" if str(row.get("verified_by") or "").upper()=="PAPER_BALLOT" else "Electronic")}
    statuses.update(confirmed_legacy_voter_status(cur,[item for item in ids if item not in statuses]))
  return statuses
 except Exception:
  if require_central:raise
  app.logger.warning("Central voter status lookup failed; using local vote fallback",exc_info=True)
  c=con()
  try:
   marks=",".join("?" for _ in ids)
   rows=c.execute(f"""SELECT voter_session,MIN(poll_station) AS poll_station
                       FROM demo_votes WHERE voter_session IN ({marks})
                       GROUP BY voter_session""",ids).fetchall()
   for row in rows:
    national_id=clean_national_id(row["voter_session"])
    statuses[national_id]={"status":"Voted","voted_at":None,
                           "voted_at_station":str(row["poll_station"] or ""),"voting_method":"Electronic"}
   return statuses
  finally:c.close()


def attach_voting_status(members):
 statuses=voter_participation_status(member.get("member_id") for member in members)
 for member in members:
  detail=statuses.get(clean_national_id(member.get("member_id")))
  member["voting_status"]="Voted" if detail else "Not Voted"
  member["voting_method"]=(detail or {}).get("voting_method","")
  member["voted_at_station"]=(detail or {}).get("voted_at_station","")
 return members

def terminal_assignment_rows():
 """Resolve county_main terminal credentials to polling-station geography."""
 global _TERMINAL_ASSIGNMENTS_CACHE
 if _TERMINAL_ASSIGNMENTS_CACHE is not None:return _TERMINAL_ASSIGNMENTS_CACHE
 rows=hierarchy_rows()
 terminal_key=lambda value:re.sub(r"[^a-z0-9]+","",str(value or "").strip().lower())
 counties={station_key(row.get("name")):row for row in rows if row.get("list_name")=="county"}
 constituencies=[row for row in rows if row.get("list_name")=="constituency"]
 constituency_by_name={station_key(row.get("name")):row for row in constituencies}
 constituency_by_number={f"{i:03d}":row for i,row in enumerate(constituencies,1)}
 wards_by_name={}
 for row in rows:
  if row.get("list_name")=="ward":wards_by_name.setdefault(station_key(row.get("name")),[]).append(row)
 stations_by_name={}
 for row in rows:
  if row.get("list_name")!="poll_station":continue
  code=str(row.get("poll_station_code") or "").strip()
  try:padded=str(round(float(code))).zfill(12)
  except Exception:padded=""
  code_constituency=constituency_by_number.get(padded[2:5]) if len(padded)>=5 else None
  ward_options=wards_by_name.get(station_key(row.get("ward_key")),[])
  ward=next((item for item in ward_options if code_constituency and station_key(item.get("constituency_key"))==station_key(code_constituency.get("name"))),None) or (ward_options[0] if ward_options else None)
  constituency=constituency_by_name.get(station_key((ward or {}).get("constituency_key"))) or code_constituency
  county=counties.get(station_key((constituency or {}).get("county_key")))
  station=dict(row);station.update(county=(county or {}).get("label",""),constituency=(constituency or {}).get("label",""),ward=(ward or {}).get("label",""))
  stations_by_name.setdefault(terminal_key(row.get("name")),[]).append(station)
 stream_groups=[]
 for stream in (row for row in rows if row.get("list_name")=="poll_station_stream"):
  key=terminal_key(stream.get("poll_station_key"))
  if not stream_groups or stream_groups[-1][0]!=key:stream_groups.append((key,[]))
  stream_groups[-1][1].append(stream)
 occurrences={};assignments=[]
 for key,streams in stream_groups:
  candidates=stations_by_name.get(key,[]);occurrence=occurrences.get(key,0);occurrences[key]=occurrence+1
  station=candidates[min(occurrence,len(candidates)-1)] if candidates else {}
  for stream in streams:
   match=re.search(r"(?:^|_)stream_(\d+)$",str(stream.get("name") or ""),flags=re.I)
   assignments.append({
    "county":station.get("county",""),"constituency":station.get("constituency",""),"ward":station.get("ward",""),
    "polling_station":station.get("label") or str(stream.get("poll_station_key") or "").replace("_"," ").upper(),
    "polling_station_code":station.get("poll_station_code",""),"stream":stream.get("label") or stream.get("name",""),
    "stream_number":int(match.group(1)) if match else None,"entrance_id":stream.get("entrance_id",""),
    "entrance_password":stream.get("entrance_password",""),"voting_id":stream.get("voting_id",""),
    "voting_password":stream.get("voting_passwaord") or stream.get("voting_password",""),
    "serial_lookup_id":stream.get("serial_lookup_id",""),
    "serial_lookup_password":stream.get("serial_lookup_password","")
   })
 _TERMINAL_ASSIGNMENTS_CACHE=assignments
 return assignments

def filtered_terminal_assignments(filters):
 return [row for row in terminal_assignment_rows() if all(not filters.get(key) or station_key(row.get(key))==station_key(filters[key]) for key in filters)]

@app.post("/api/terminal-credentials/resolve")
def resolve_terminal_credentials():
 """Authoritative server-to-server terminal assignment lookup."""
 supplied=request.headers.get("X-Terminal-Bridge-Secret","")
 if not AGENT_SSO_SECRET or not hmac.compare_digest(supplied,AGENT_SSO_SECRET):
  return jsonify({"ok":False,"error":"Unauthorized"}),403
 payload=request.get_json(silent=True) or {}
 terminal_id=str(payload.get("terminal_id") or "").strip()
 terminal_mode=str(payload.get("terminal_mode") or "").strip().lower()
 if terminal_mode not in {"verification","voting"} or not terminal_id:
  return jsonify({"ok":False,"error":"Terminal ID and role are required."}),400
 id_key="entrance_id" if terminal_mode=="verification" else "voting_id"
 password_key="entrance_password" if terminal_mode=="verification" else "voting_password"
 opposite_id_key="voting_id" if terminal_mode=="verification" else "entrance_id"
 assignments=terminal_assignment_rows()
 matches=[item for item in assignments if str(item.get(id_key) or "").strip()==terminal_id]
 if not matches:return jsonify({"ok":False,"error":"Terminal assignment not found."}),404
 if len(matches)>1:
  return jsonify({"ok":False,"error":
   f"Duplicate {terminal_mode} terminal ID in county_main.csv. Every terminal ID must identify exactly one polling station and stream."}),409
 # A numeric ID must never identify both terminal roles, even on the same row.
 if any(str(item.get(opposite_id_key) or "").strip()==terminal_id for item in assignments):
  return jsonify({"ok":False,"error":
   "This terminal ID is assigned to both Verification and Voting roles in county_main.csv. Supply a different ID for every terminal."}),409
 row=matches[0]
 paired_terminal_id=str(row.get(opposite_id_key) or "").strip()
 password=str(row.get(password_key) or "").strip()
 if not password or not paired_terminal_id:
  return jsonify({"ok":False,"error":
   "This polling-station stream has incomplete terminal credentials in county_main.csv."}),409
 if paired_terminal_id==terminal_id:
  return jsonify({"ok":False,"error":
   "Verification and Voting terminals for a stream must use different IDs."}),409
 station_code=str(row.get("polling_station_code") or "").strip()
 station_name=str(row.get("polling_station") or "").strip()
 stream_name=str(row.get("stream") or "").strip()
 assignment_key="|".join((station_code or station_key(station_name),station_key(stream_name)))
 return jsonify({"ok":True,"terminal":{
  "terminal_id":terminal_id,"terminal_role":terminal_mode,"password":password,
  "paired_terminal_id":paired_terminal_id,"assignment_key":assignment_key,
  "stream":str(row.get("stream") or ""),"stream_label":str(row.get("stream") or ""),
  "polling_station":str(row.get("polling_station") or ""),"polling_station_label":str(row.get("polling_station") or ""),
  "poll_station_code":str(row.get("polling_station_code") or ""),"ward":str(row.get("ward") or ""),
  "constituency":str(row.get("constituency") or ""),"county":str(row.get("county") or "")
 }})

def _safe_register_filename(filters,extension):
 area=next((filters[key] for key in ("polling_station","ward","constituency","county") if filters.get(key)),"National")
 area=re.sub(r"[^A-Za-z0-9_-]+","_",area).strip("_") or "National"
 member_type=re.sub(r"[^A-Za-z0-9_-]+","_",filters.get("membership_type") or "").strip("_")
 suffix=f"_{member_type}" if member_type else ""
 return f"Voters_Register_{area}{suffix}.{extension}"

WINNERS_REPORT_ELECTIONS=(
 ("governor","Governor",("county",)),
 ("senator","Senator",("county",)),
 ("woman_rep","Women Representative",("county",)),
 ("mna","Member of National Assembly",("county","constituency")),
 ("mca","Member of County Assembly",("county","constituency","ward")),
)

def _winner_source_rows(election):
 """Read certified closed-stream tallies, never raw votes from open streams."""
 aliases=dashboard_election_aliases(election)
 if DATABASE_URL:
  try:
   init_repository_db()
   with repository_db() as conn:
    with conn.cursor() as cur:
     cur.execute("""SELECT MAX(d) AS d FROM (
                    SELECT session_date AS d FROM simulation_certified_stream_tallies WHERE LOWER(election)=ANY(%s)
                    UNION ALL
                    SELECT session_date AS d FROM simulation_dashboard_vote_events WHERE LOWER(election)=ANY(%s)
                    UNION ALL
                    SELECT session_date AS d FROM simulation_paper_vote_tallies WHERE LOWER(election)=ANY(%s)
                   ) dates""",(list(aliases),list(aliases),list(aliases)))
     latest=cur.fetchone(); session_date=(latest.get('d') if latest else None)
     if session_date:
      cur.execute("""SELECT county,constituency,ward,poll_station,stream,candidate_id,candidate_name,SUM(votes) AS n
                     FROM simulation_certified_stream_tallies
                     WHERE session_date=%s AND LOWER(election)=ANY(%s)
                     GROUP BY county,constituency,ward,poll_station,stream,candidate_id,candidate_name""",
                  (session_date,list(aliases)))
      rows=list(cur.fetchall())
      # Backfill reports deposited before V23.55 from durable anonymous events.
      # Exclude whole streams that already have a certified structured tally.
      cur.execute("""SELECT e.county,e.constituency,e.ward,e.poll_station,e.stream,
                            e.candidate_id,e.candidate_name,COUNT(*) AS n
                     FROM simulation_dashboard_vote_events e
                     JOIN simulation_terminal_locks l
                       ON l.session_date=e.session_date AND l.poll_station=e.poll_station AND l.stream=e.stream
                     WHERE e.session_date=%s AND LOWER(e.election)=ANY(%s) AND l.closed_at IS NOT NULL
                       AND NOT EXISTS (
                         SELECT 1 FROM simulation_certified_stream_tallies c
                         WHERE c.session_date=e.session_date AND LOWER(c.election)=LOWER(e.election)
                           AND c.county=e.county AND c.constituency=e.constituency AND c.ward=e.ward
                           AND c.poll_station=e.poll_station AND c.stream=e.stream
                       )
                     GROUP BY e.county,e.constituency,e.ward,e.poll_station,e.stream,e.candidate_id,e.candidate_name""",
                  (session_date,list(aliases)))
      rows.extend(cur.fetchall())
      cur.execute("""SELECT p.county,p.constituency,p.ward,p.poll_station,p.stream,
                            p.candidate_id,p.candidate_name,SUM(p.paper_votes) AS n
                     FROM simulation_paper_vote_tallies p
                     JOIN simulation_terminal_locks l
                       ON l.session_date=p.session_date AND l.poll_station=p.poll_station AND l.stream=p.stream
                     WHERE p.session_date=%s AND LOWER(p.election)=ANY(%s) AND l.closed_at IS NOT NULL
                       AND NOT EXISTS (
                         SELECT 1 FROM simulation_certified_stream_tallies c
                         WHERE c.session_date=p.session_date AND LOWER(c.election)=LOWER(p.election)
                           AND c.county=p.county AND c.constituency=p.constituency AND c.ward=p.ward
                           AND c.poll_station=p.poll_station AND c.stream=p.stream
                       )
                     GROUP BY p.county,p.constituency,p.ward,p.poll_station,p.stream,p.candidate_id,p.candidate_name""",
                  (session_date,list(aliases)))
      rows.extend(cur.fetchall())
      if rows:return rows
  except Exception as exc:
   app.logger.warning("Certified winner tally unavailable for %s: %s",election,exc)
 aliases=dashboard_election_aliases(election); marks=','.join('?' for _ in aliases)
 c=con()
 try:
  return c.execute(f"""
   SELECT v.county,v.constituency,v.ward,v.poll_station,v.stream,v.candidate_id,v.candidate_name,COUNT(*) AS n
   FROM demo_votes v JOIN stream_sessions s
     ON s.session_date=v.session_date AND s.poll_station=v.poll_station AND s.stream=v.stream
   WHERE LOWER(v.election) IN ({marks}) AND s.closed_at IS NOT NULL
   GROUP BY v.county,v.constituency,v.ward,v.poll_station,v.stream,v.candidate_id,v.candidate_name
  """,aliases).fetchall()
 finally: c.close()

def _winner_area_label(area_fields,area):
 if not area_fields: return "National"
 values=[str(area.get(field) or "").strip() for field in area_fields]
 return " / ".join(value or f"{field.replace('_',' ').title()} not specified" for field,value in zip(area_fields,values))

def winners_and_runners_up_report(filters=None):
 filters=filters or {}
 sections=[]
 try: registered_catalog=candidate_portal_catalog({})
 except Exception as exc:
  app.logger.warning("Candidate catalogue unavailable for winners report; using stored vote candidates: %s",exc)
  registered_catalog={key:[] for key,_,_ in ELECTIONS}
 for election,title,area_fields in WINNERS_REPORT_ELECTIONS:
  county_filter=(filters.get(f"{election}_county") or "").strip() if election in ("mna","mca") else ""
  contests={}
  for row in _winner_source_rows(election):
   cid=str(row["candidate_id"] or "").strip()
   if not cid or cid=="__SKIP__": continue
   area={field:str(row[field] or "").strip() for field in area_fields}
   if county_filter and station_key(area.get("county"))!=station_key(county_filter): continue
   area_key=tuple(station_key(area[field]) for field in area_fields)
   contest=contests.setdefault(area_key,{"area":area,"candidates":{},"streams":set()})
   contest["streams"].add(tuple(station_key(row[field]) for field in ("county","constituency","ward","poll_station","stream")))
   candidate=contest["candidates"].setdefault(cid,{"candidate_id":cid,"name":str(row["candidate_name"] or cid).strip(),"votes":0})
   candidate["votes"]+=int(row["n"] or 0)
   if str(row["candidate_name"] or "").strip(): candidate["name"]=str(row["candidate_name"]).strip()
  for candidate in registered_catalog.get(election,[]):
   cid=str(candidate.get("candidate_id") or "").strip()
   if not cid: continue
   area={field:str(candidate.get(field) or "").strip() for field in area_fields}
   if area_fields and any(not area[field] for field in area_fields): continue
   if county_filter and station_key(area.get("county"))!=station_key(county_filter): continue
   area_key=tuple(station_key(area[field]) for field in area_fields)
   contest=contests.setdefault(area_key,{"area":area,"candidates":{},"streams":set()})
   contest["candidates"].setdefault(cid,{"candidate_id":cid,"name":str(candidate.get("name") or cid).strip(),"votes":0})
  results=[]
  for contest in contests.values():
   candidates=sorted(contest["candidates"].values(),key=lambda item:(-item["votes"],station_key(item["name"]),item["candidate_id"]))
   total=sum(item["votes"] for item in candidates)
   if total==0:
    leaders=[{**item,"rank":0,"result":"No result","share":0.0} for item in candidates]
    results.append({"area":contest["area"],"area_label":_winner_area_label(area_fields,contest["area"]),"total_votes":0,"stream_count":len(contest["streams"]),"leaders":leaders})
    continue
   distinct_votes=sorted({item["votes"] for item in candidates},reverse=True)
   rank_for_votes={votes:index+1 for index,votes in enumerate(distinct_votes)}
   rank_counts={rank:sum(1 for item in candidates if rank_for_votes[item["votes"]]==rank) for rank in (1,2)}
   leaders=[]
   for item in candidates:
    rank=rank_for_votes[item["votes"]]
    result=(("Joint winner" if rank_counts.get(1,0)>1 else "Winner") if rank==1 else
            (("Joint runner-up" if rank_counts.get(2,0)>1 else "Runner-up") if rank==2 else f"Rank {rank}"))
    leaders.append({**item,"rank":rank,"result":result,"share":round((item["votes"]*100/total),2) if total else 0.0})
   results.append({"area":contest["area"],"area_label":_winner_area_label(area_fields,contest["area"]),"total_votes":total,"stream_count":len(contest["streams"]),"leaders":leaders})
  results.sort(key=lambda item:tuple(station_key(item["area"].get(field)) for field in area_fields))
  sections.append({"election":election,"title":title,"contests":results,"contest_count":len(results),"county_filter":county_filter})
 return sections

def _register_pdf(members,filters):
 output=BytesIO(); page_width,_=landscape(A4); styles=getSampleStyleSheet()
 title_style=ParagraphStyle("RegisterTitle",parent=styles["Title"],fontName="Helvetica-Bold",fontSize=16,leading=19,alignment=TA_CENTER,textColor=colors.HexColor("#14213d"),spaceAfter=6)
 station_style=ParagraphStyle("Station",parent=styles["Heading2"],fontName="Helvetica-Bold",fontSize=12,leading=15,textColor=colors.HexColor("#111111"),spaceAfter=5)
 small=ParagraphStyle("Small",parent=styles["BodyText"],fontName="Helvetica",fontSize=7.2,leading=8.5)
 header=ParagraphStyle("Header",parent=small,fontName="Helvetica-Bold",textColor=colors.white,alignment=TA_CENTER)
 def footer(canvas,doc):
  canvas.saveState(); canvas.setFont("Helvetica",7); canvas.setFillColor(colors.HexColor("#555555")); canvas.drawString(12*mm,8*mm,"ODM Voters Register - Election Officials' Physical Verification Copy"); canvas.drawRightString(page_width-12*mm,8*mm,f"Page {doc.page}"); canvas.restoreState()
 doc=SimpleDocTemplate(output,pagesize=landscape(A4),rightMargin=10*mm,leftMargin=10*mm,topMargin=10*mm,bottomMargin=13*mm,title="ODM Voters Register")
 story=[]; groups=_register_station_groups(members)
 for index,(area,station_members) in enumerate(groups):
  county,constituency,ward,polling_station=area
  story.extend([Paragraph("ODM VOTERS REGISTER",title_style),Paragraph(f"Polling Station: {escape(polling_station or 'Not specified')}",station_style),Paragraph(f"County: {escape(county or 'Not specified')} &nbsp;&nbsp; Constituency: {escape(constituency or 'Not specified')} &nbsp;&nbsp; Ward: {escape(ward or 'Not specified')} &nbsp;&nbsp; Registered members: {len(station_members):,}",small),Spacer(1,4*mm)])
  data=[[Paragraph(value,header) for value in ("No.","Member ID","Full name","Phone number","Membership Type","County","Constituency","Ward","Polling station","Voting status","Checked")]]
  for number,member in enumerate(station_members,1):
   values=(str(number),member["member_id"],member["full_name"],member.get("phone_no",""),member.get("membership_type","Ordinary Member"),member["county"],member["constituency"],member["ward"],member["polling_station"],member.get("voting_status","Not Voted"),"")
   data.append([Paragraph(escape(str(value or "")),small) for value in values])
  table=Table(data,colWidths=[7*mm,17*mm,31*mm,22*mm,24*mm,18*mm,24*mm,21*mm,34*mm,20*mm,10*mm],repeatRows=1,hAlign="LEFT")
  table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#ef7d00")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#9a9a9a")),("VALIGN",(0,0),(-1,-1),"MIDDLE"),("LEFTPADDING",(0,0),(-1,-1),3),("RIGHTPADDING",(0,0),(-1,-1),3),("TOPPADDING",(0,0),(-1,-1),3),("BOTTOMPADDING",(0,0),(-1,-1),3),("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f5f7fa")])]))
  story.append(table)
  if index<len(groups)-1: story.append(PageBreak())
 if not groups: story=[Paragraph("ODM VOTERS REGISTER",title_style),Paragraph("No members matched the selected filters.",styles["BodyText"])]
 doc.build(story,onFirstPage=footer,onLaterPages=footer); return output.getvalue()


def validate_admin_csv(path,file_type):
 spec=DATA_FILE_SPECS[file_type]
 with open(path,encoding="utf-8-sig",errors="strict",newline="") as f:
  reader=csv.DictReader(f)
  headers=set(reader.fieldnames or [])
  missing=spec["required"]-headers
  if missing:
   raise ValueError("Missing required columns: "+", ".join(sorted(missing)))
  rows=0; kinds=set()
  for row in reader:
   rows+=1
   if file_type=="county_main":
    kinds.add((row.get("list_name") or "").strip())
   elif rows<=200 and str(row.get("total_registered_voters") or "").strip():
    if to_int(row.get("total_registered_voters"))<0:
     raise ValueError("Registered-voter totals cannot be negative.")
  if rows<1:
   raise ValueError("The uploaded CSV contains no data rows.")
  if file_type=="county_main" and not {"county","constituency","ward","poll_station","poll_station_stream"}.issubset(kinds):
   raise ValueError("County hierarchy must contain county, constituency, ward, poll_station and poll_station_stream rows.")
 return rows


def master_register_batches(limit=12):
 """Return recent durable import batches for the protected admin page."""
 if not master_register.configured():
  return []
 # Schema creation is an explicit admin action. A read-only page load must not
 # run DDL or wait for a schema lock when PostgreSQL is recovering.
 with master_register.connect() as conn:
  with conn.cursor() as cur:
   cur.execute("""SELECT batch_id,filename,mode,status,staged_rows,valid_rows,
                         rejected_rows,promoted_rows,started_at,staged_at,promoted_at,notes
                  FROM voter_register_import_batches
                  ORDER BY started_at DESC LIMIT %s""",(int(limit),))
   return list(cur.fetchall())


def import_current_kobo_register_worker():
 """Download Kobo media to disk and stage it without holding an HTTP request."""
 temp_path=""
 try:
  _MASTER_REGISTER_IMPORT_STATE.update(
   running=True,error="",message="Downloading the current Kobo membership register…",
   started_at=kenya_now().isoformat(timespec="seconds"))
  media=current_membership_csv_media()
  if not media or not media.get("content"):
   raise RuntimeError(f"{MEMBERSHIP_CSV_FILENAME} is missing from Kobo media.")
  temp_root=DATA_UPLOAD_DIR or tempfile.gettempdir()
  os.makedirs(temp_root,exist_ok=True)
  fd,temp_path=tempfile.mkstemp(prefix="master-register-import-",suffix="-"+os.path.basename(MEMBERSHIP_CSV_FILENAME),dir=temp_root)
  os.close(fd)
  with requests.get(media["content"],headers=kobo_headers(),timeout=(30,300),stream=True) as upstream:
   upstream.raise_for_status()
   with open(temp_path,"wb") as target:
    for chunk in upstream.iter_content(chunk_size=1024*1024):
     if chunk:target.write(chunk)
  _MASTER_REGISTER_IMPORT_STATE["message"]="Validating and staging the register in PostgreSQL…"
  batch_id=master_register_import.stage(temp_path,"replace","utf-8-sig")
  _MASTER_REGISTER_IMPORT_STATE["message"]=f"Batch {batch_id} staged successfully. Review the counts below, then activate it."
 except Exception as exc:
  app.logger.exception("Master register background import failed")
  _MASTER_REGISTER_IMPORT_STATE["error"]=str(exc)
  _MASTER_REGISTER_IMPORT_STATE["message"]=""
 finally:
  if temp_path and os.path.exists(temp_path):
   try:os.unlink(temp_path)
   except OSError:pass
  _MASTER_REGISTER_IMPORT_STATE["running"]=False
  _MASTER_REGISTER_IMPORT_LOCK.release()


def validate_master_register_admin_post():
 supplied=request.form.get("csrf_token","")
 token=session.get("data_files_csrf","")
 return bool(supplied and token and hmac.compare_digest(supplied,token))


@app.post("/admin/data-files/backfill-test-phones")
def admin_backfill_test_phones():
 """Queue the durable PostgreSQL and Kobo backfill without holding the request."""
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=url_for("admin_data_files")))
 if not validate_master_register_admin_post():
  session["data_files_error"]="Security token expired. Reload the page and try again."
  return redirect(url_for("admin_data_files")+"#test-phone-backfill")
 if not master_register.configured():
  session["data_files_error"]="MASTER_REGISTER_DATABASE_URL is not configured. No database update was started."
 elif not _PHONE_BACKFILL_LOCK.acquire(blocking=False):
  session["data_files_error"]="The permanent phone-number update is already running. Reload this page to see its status."
 else:
  _PHONE_BACKFILL_STATE.update(running=True,message="Update queued…",error="",started_at=kenya_now().isoformat(timespec="seconds"),progress=5,phase="queued")
  threading.Thread(target=phone_backfill_worker,name="permanent-phone-backfill",daemon=True).start()
  session["data_files_message"]="The permanent PostgreSQL phone update and Kobo synchronization have started in the background. Reload this page to see the result."
 return redirect(url_for("admin_data_files")+"#test-phone-backfill")


def phone_backfill_worker():
 """Persist generated phones, then synchronize the Kobo membership media CSV."""
 messages=[];errors=[];failed_progress=None
 try:
  try:
   _PHONE_BACKFILL_STATE.update(message="Waiting for PostgreSQL locks and permanently updating phone fields…",progress=15,phase="postgresql")
   result=master_register.backfill_missing_test_phones()
   messages.append(f"PostgreSQL permanently updated {result['updated']:,} voters")
   _PHONE_BACKFILL_STATE.update(message=messages[-1]+". Preparing Kobo synchronization…",progress=55,phase="postgresql_complete")
   if result["skipped_invalid_id"] or result["skipped_conflict"]:
    messages.append(f"PostgreSQL skipped {result['skipped_invalid_id']:,} invalid IDs and {result['skipped_conflict']:,} conflicting generated phones")
  except Exception as exc:
   app.logger.exception("Permanent PostgreSQL phone backfill failed");errors.append("PostgreSQL: "+str(exc));failed_progress=15
  if not errors:
   try:
    _PHONE_BACKFILL_STATE.update(message="Synchronizing missing phone numbers to the Kobo membership CSV…",progress=65,phase="kobo")
    result=backfill_kobo_membership_csv_test_phones()
    messages.append(f"Kobo CSV updated {result['updated']:,} voters")
    _PHONE_BACKFILL_STATE.update(message=messages[-1]+". Finalizing caches…",progress=95,phase="finalizing")
    if result["skipped_invalid_id"] or result["skipped_conflict"]:
     messages.append(f"Kobo CSV skipped {result['skipped_invalid_id']:,} invalid IDs and {result['skipped_conflict']:,} conflicting generated phones")
   except Exception as exc:
    app.logger.exception("Background Kobo phone backfill failed");errors.append("Kobo CSV: "+str(exc));failed_progress=65
 finally:
  _MEMBERSHIP_CSV_CACHE.update(loaded_at=0.0,rows={},serial_rows={},media={})
  _PHONE_BACKFILL_STATE["error"]="; ".join(errors)
  _PHONE_BACKFILL_STATE["message"]=(". ".join(messages)+". Existing phone numbers were preserved.") if messages else ""
  _PHONE_BACKFILL_STATE["progress"]=failed_progress if errors else 100
  _PHONE_BACKFILL_STATE["phase"]="failed" if errors else "complete"
  _PHONE_BACKFILL_STATE["running"]=False
  _PHONE_BACKFILL_LOCK.release()


@app.get("/admin/data-files/backfill-test-phones/status")
def admin_backfill_test_phones_status():
 if not repository_admin_logged_in():
  return jsonify({"ok":False,"error":"Administrator login required."}),403
 response=jsonify({"ok":True,**dict(_PHONE_BACKFILL_STATE)})
 response.headers["Cache-Control"]="no-store, no-cache, must-revalidate, private"
 return response


UNIVERSAL_RESET_SCHEMA = """CREATE TABLE IF NOT EXISTS simulation_universal_resets(
 reset_id TEXT PRIMARY KEY, cutoff TIMESTAMPTZ NOT NULL,
 election_id TEXT NOT NULL, phase TEXT NOT NULL, retry_ids TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
 started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), completed_at TIMESTAMPTZ)"""
UNIVERSAL_RESET_LOCK = 68121313
_UNIVERSAL_RESET_SCHEMA_READY = False
_UNIVERSAL_RESET_SCHEMA_LOCK = threading.Lock()


def init_universal_reset_db():
 global _UNIVERSAL_RESET_SCHEMA_READY
 if _UNIVERSAL_RESET_SCHEMA_READY:return
 with _UNIVERSAL_RESET_SCHEMA_LOCK:
  if not _UNIVERSAL_RESET_SCHEMA_READY:
   with central_control_db() as conn:
    conn.execute(UNIVERSAL_RESET_SCHEMA)
   _UNIVERSAL_RESET_SCHEMA_READY=True


def universal_reset_deadline():
 value=os.getenv("UNIVERSAL_RESET_BEFORE","").strip()
 if not value:return None
 try:deadline=datetime.fromisoformat(value)
 except ValueError:return None
 return deadline if deadline.tzinfo is not None else None


def latest_universal_reset(conn):
 return conn.execute("""SELECT reset_id,cutoff,election_id,phase,started_at,completed_at
                         FROM simulation_universal_resets ORDER BY started_at DESC LIMIT 1""").fetchone()


class UniversalResetInProgress(Exception):
 pass


def guard_reset_writes(conn):
 locked=conn.execute("SELECT pg_try_advisory_xact_lock_shared(%s) AS acquired",
                     (UNIVERSAL_RESET_LOCK,)).fetchone()
 if not locked["acquired"]:raise UniversalResetInProgress("Universal reset in progress. Retry after it finishes.")
 latest=latest_universal_reset(conn)
 if latest and latest["phase"]!="complete":
  raise UniversalResetInProgress("Universal reset in progress. Retry after the administrator completes it.")
 return latest


@app.before_request
def hold_reset_guard_on_voting_writes():
 protected={"agent_access","start","confirm_member","ballot","cast","open_stream","close_stream",
            "paper_tally","admin_reopen_stream","deposit_report","id_serial_lookup","terminal_reset"}
 if not DATABASE_URL or request.endpoint not in protected:return
 # A reset waits for in-flight operations to finish and holds the same lock
 # exclusively. New operations fail while the persisted reset is incomplete.
 if request.method!="POST" and request.endpoint!="agent_access":return
 init_universal_reset_db()
 conn=central_control_db()
 try:
  last=guard_reset_writes(conn)
 except UniversalResetInProgress as exc:
  conn.close()
  return Response(str(exc),status=503)
 except Exception:
  conn.close()
  app.logger.exception("Could not confirm universal reset status")
  return Response("Terminal reset status is temporarily unavailable. Retry shortly.",status=503)
 g.universal_reset_guard=conn
 if last and request.endpoint in {"start","confirm_member","ballot","cast","open_stream","close_stream","paper_tally","terminal_reset"}:
  agent=current_agent_access()
  if agent and float(agent.get("authenticated_at") or 0)<=last["completed_at"].timestamp():
   session.pop("voting_agent",None)
   return clear_voting_terminal_access_cookie(redirect(url_for("terminal_login"),code=303))


@app.teardown_request
def release_reset_write_guard(_error):
 conn=g.pop("universal_reset_guard",None)
 if conn is not None:conn.close()


def verifier_reset_step(reset_id,action):
 response=requests.post(f"{VOTER_VERIFICATION_BASE_URL}/api/admin/terminal-sessions/reset-all",
                       headers={"X-Terminal-Bridge-Secret":AGENT_SSO_SECRET},
                       json={"reset_id":reset_id,"action":action,"election_id":ELECTION_ID},
                       timeout=(4,35))
 if not response.ok or not response.json().get("ok"):
  raise RuntimeError(f"The Verification service could not {action} terminal sessions (HTTP {response.status_code}).")


def clear_universal_reset_data(conn):
 for table in ("simulation_pdf_reports","simulation_opening_pdf_reports",
               "simulation_certified_stream_tallies","simulation_dashboard_vote_events",
               "simulation_paper_vote_tallies","simulation_paper_tally_submissions",
               "simulation_terminal_locks","simulation_agent_handoffs",
               "voter_admission_approvals","voter_status"):
  existing=conn.execute("SELECT to_regclass(%s) AS table_name",(table,)).fetchone()
  if not existing["table_name"]:continue
  if table in {"voter_admission_approvals","voter_status"}:
   conn.execute(f'DELETE FROM "{table}" WHERE election_id=%s',(ELECTION_ID,))
  else:
   conn.execute(f'DELETE FROM "{table}"')
 with serial_lookup_db() as serial_db:
  for table in ("serial_lookup_terminal_sessions","serial_lookup_completed_checks"):
   if not serial_db.execute("SELECT to_regclass(%s) AS table_name",(table,)).fetchone()["table_name"]:continue
   if table=="serial_lookup_completed_checks":
    serial_db.execute("DELETE FROM serial_lookup_completed_checks WHERE election_id=%s",(ELECTION_ID,))
   else:serial_db.execute("DELETE FROM serial_lookup_terminal_sessions")
 local=con()
 try:
  with local:
   local.execute("DELETE FROM demo_votes")
   local.execute("DELETE FROM stream_sessions")
 finally:
  local.close()


def run_universal_terminal_reset(request_id):
 if not DATABASE_URL or not SERIAL_LOOKUP_DATABASE_URL or not AGENT_SSO_SECRET:
  raise ValueError("Configure the voting and lookup databases and the shared Verification bridge before resetting.")
 init_universal_reset_db()
 with psycopg.connect(pg_url(),row_factory=dict_row,connect_timeout=10,
                      options="-c statement_timeout=90000") as conn:
  got_lock=conn.execute("SELECT pg_try_advisory_lock(%s) AS acquired",(UNIVERSAL_RESET_LOCK,)).fetchone()
  if not got_lock["acquired"]:
   raise ValueError("A terminal operation is still running. Wait briefly, then retry the universal reset.")
  recorded=conn.execute("SELECT phase FROM simulation_universal_resets WHERE reset_id=%s OR %s=ANY(retry_ids)",
                        (request_id,request_id)).fetchone()
  if recorded and recorded["phase"]=="complete":return
  latest=latest_universal_reset(conn)
  if latest and latest["phase"]!="complete":
   if latest["election_id"]!=ELECTION_ID:
    raise ValueError("Restore the previous election ID to finish the incomplete reset.")
   reset_id=latest["reset_id"]
   phase=latest["phase"]
   if not recorded:
    conn.execute("UPDATE simulation_universal_resets SET retry_ids=array_append(retry_ids,%s) WHERE reset_id=%s",
                 (request_id,reset_id))
    conn.commit()
  else:
   deadline=universal_reset_deadline()
   if not deadline or kenya_now()>=deadline:
    raise ValueError("The universal reset is disabled. Set the pre-voting deadline before voting starts.")
   reset_id=request_id
   verifier_reset_step(reset_id,"check")
   if kenya_now()>=deadline:
    raise ValueError("The pre-voting reset deadline has passed.")
   phase="started"
   conn.execute("""INSERT INTO simulation_universal_resets(reset_id,cutoff,election_id,phase)
                   VALUES(%s,%s,%s,%s)""",(reset_id,deadline,ELECTION_ID,phase))
   conn.commit()
  if phase=="started":
   verifier_reset_step(reset_id,"pause")
   clear_universal_reset_data(conn)
   conn.execute("UPDATE simulation_universal_resets SET phase='cleared' WHERE reset_id=%s",(reset_id,))
   conn.commit()
  verifier_reset_step(reset_id,"resume")
  conn.execute("""UPDATE simulation_universal_resets SET phase='complete',completed_at=NOW()
                   WHERE reset_id=%s""",(reset_id,))
  conn.commit()
 invalidate_repository_cache()
 _REGISTER_SUMMARY_CACHE.clear()
 for cache in (_GOV_DASHBOARD_CACHE,_SEN_DASHBOARD_CACHE,_PRES_DASHBOARD_CACHE,
               _WOMAN_REP_DASHBOARD_CACHE,_MNA_DASHBOARD_CACHE,_MCA_DASHBOARD_CACHE):
  cache["payload"]=None


@app.post("/admin/data-files/reset-test-data")
@app.post("/admin/data-files/terminal-resets/all")
def admin_reset_test_data():
 """Release every terminal and clear pre-voting simulation data."""
 target=url_for("admin_terminal_resets")
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=target))
 supplied=request.form.get("csrf_token","").encode()
 expected=str(session.get("terminal_reset_csrf") or session.get("data_files_csrf") or "").encode()
 if request.path.endswith("/reset-test-data"):
  expected=str(session.get("data_files_csrf") or "").encode()
 if not supplied or not expected or not hmac.compare_digest(supplied,expected):
  flash("Security token expired. Reload the page and try again.","error")
 elif request.form.get("confirmation","").strip()!="CLEAR TEST DATA":
  flash("Type CLEAR TEST DATA exactly to confirm the universal reset.","error")
 else:
  try:
   reset_id=request.form.get("reset_request_id","")
   if not re.fullmatch(r"[a-f0-9]{32}",reset_id):
    raise ValueError("Reload the reset page to get a fresh confirmation form.")
   run_universal_terminal_reset(reset_id)
  except ValueError as exc:
   flash(str(exc),"error")
  except Exception:
   app.logger.exception("Universal terminal reset did not complete")
   flash("The universal reset has not completed. Retry from this page before opening any terminals.","error")
  else:
   for key in tuple(session):
    if key not in {"repository_admin","data_files_csrf","terminal_reset_csrf"}:
     session.pop(key,None)
   flash("Universal reset complete. All terminal sessions were released and simulation votes, station methods, tallies and reports were cleared.","success")
   response=redirect(target)
   for cookie in (VOTING_TERMINAL_ACCESS_COOKIE,TERMINAL_LOCK_COOKIE,TERMINAL_OWNER_COOKIE,
                  TERMINAL_ACTIVE_COOKIE,TERMINAL_CLOSED_COOKIE,TERMINAL_PENDING_RELEASE_COOKIE):
    response.delete_cookie(cookie)
   return response
 return redirect(target)


@app.post("/admin/data-files/master-register/schema")
def admin_master_register_schema():
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=url_for("admin_data_files")))
 if not validate_master_register_admin_post():
  session["data_files_error"]="Security token expired. Reload the page and try again."
 elif not master_register.configured():
  session["data_files_error"]="MASTER_REGISTER_DATABASE_URL is not configured on this Render service."
 else:
  try:
   master_register.ensure_schema(force=True)
   session["data_files_message"]="Master voters register schema migration completed successfully."
  except Exception as exc:
   app.logger.exception("Master register schema migration failed")
   session["data_files_error"]="Schema migration failed: "+str(exc)
 return redirect(url_for("admin_data_files",view="master-batches",_anchor="master-register-database"))


@app.post("/admin/data-files/master-register/import")
def admin_master_register_import():
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=url_for("admin_data_files")))
 if not validate_master_register_admin_post():
  session["data_files_error"]="Security token expired. Reload the page and try again."
 elif not master_register.configured():
  session["data_files_error"]="MASTER_REGISTER_DATABASE_URL is not configured on this Render service."
 elif not _MASTER_REGISTER_IMPORT_LOCK.acquire(blocking=False):
  session["data_files_error"]="A master-register import is already running on this service."
 else:
  _MASTER_REGISTER_IMPORT_STATE.update(running=True,message="Import queued…",error="",started_at=kenya_now().isoformat(timespec="seconds"))
  threading.Thread(target=import_current_kobo_register_worker,name="master-register-import",daemon=True).start()
  session["data_files_message"]="The Kobo register import has started. Reload this page to see its progress and validation counts."
 return redirect(url_for("admin_data_files",view="master-batches",_anchor="master-register-database"))


@app.post("/admin/data-files/master-register/promote/<batch_id>")
def admin_master_register_promote(batch_id):
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=url_for("admin_data_files")))
 if not validate_master_register_admin_post():
  session["data_files_error"]="Security token expired. Reload the page and try again."
 else:
  try:
   parsed=uuid.UUID(batch_id)
   master_register_import.promote(parsed,allow_rejections=False)
   session["data_files_message"]=f"Import batch {parsed} is now the active master voters register."
  except Exception as exc:
   app.logger.exception("Master register activation failed")
   session["data_files_error"]="Register activation blocked: "+str(exc)
 return redirect(url_for("admin_data_files",view="master-batches",_anchor="master-register-database"))


@app.route("/admin/data-files/terminal-resets",methods=["GET","POST"])
def admin_terminal_resets():
 """Voting-admin proxy for verification/voting station-session resets."""
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=url_for("admin_terminal_resets")))
 filter_keys=("county","constituency","ward","polling_station")
 filters={key:str(request.values.get(key) or "").strip() for key in filter_keys}
 assignments=terminal_assignment_rows()
 def matches(row,keys):
  return all(not filters.get(key) or station_key(row.get(key))==station_key(filters[key]) for key in keys)
 counties=sorted({str(row.get("county") or "").strip() for row in assignments if str(row.get("county") or "").strip()},key=str.casefold)
 constituencies=sorted({str(row.get("constituency") or "").strip() for row in assignments
                         if matches(row,("county",)) and str(row.get("constituency") or "").strip()},key=str.casefold)
 wards=sorted({str(row.get("ward") or "").strip() for row in assignments
               if matches(row,("county","constituency")) and str(row.get("ward") or "").strip()},key=str.casefold)
 polling_stations=sorted({str(row.get("polling_station") or "").strip() for row in assignments
                          if matches(row,("county","constituency","ward")) and str(row.get("polling_station") or "").strip()},key=str.casefold)
 token=session.get("terminal_reset_csrf")
 if not token:
  token=secrets.token_urlsafe(32);session["terminal_reset_csrf"]=token
 if request.method=="POST":
  supplied=str(request.form.get("csrf_token") or "")
  terminal_id=str(request.form.get("terminal_id") or "").strip()
  if not supplied or not hmac.compare_digest(supplied,token):
   flash("Security token expired. Reload the page and try again.","error")
  elif not terminal_id:
   flash("Select an active station terminal to reset.","error")
  elif not AGENT_SSO_SECRET:
   flash("Terminal reset bridge is not configured. Set the same AGENT_SSO_SECRET on both Render services.","error")
  else:
   assigned=[row for row in assignments if str(row.get("entrance_id") or "").strip()==terminal_id]
   if len(assigned)!=1:
    flash("This entrance terminal does not have a unique station and stream assignment.","error")
    return redirect(url_for("admin_terminal_resets",**{key:value for key,value in filters.items() if value}))
   assignment=assigned[0]
   reset_key=(today_iso(),assignment["polling_station"],assignment["stream"])
   try:
    current_lock=global_lock_row(*reset_key)
    response=requests.post(
     f"{VOTER_VERIFICATION_BASE_URL}/api/admin/terminal-sessions/{quote(terminal_id,safe='')}/release",
     headers={"X-Terminal-Bridge-Secret":AGENT_SSO_SECRET},timeout=(4,10))
    payload=response.json() if response.content else {}
   except Exception:
    app.logger.exception("Station terminal admin reset failed")
    flash("The station reset could not be confirmed. Check both terminal sessions and retry if needed.","error")
   else:
    if response.ok and payload.get("ok"):
     try:
      if current_lock and not current_lock.get("released_at"):
       with central_control_db() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE simulation_terminal_locks SET released_at=%s
                       WHERE session_date=%s AND poll_station=%s AND stream=%s
                         AND owner_token_hash=%s AND released_at IS NULL""",(
         kenya_now().isoformat(timespec="seconds"),*reset_key,current_lock["owner_token_hash"]))
        conn.commit()
     except Exception:
      app.logger.exception("Could not release the station stream lock after terminal reset")
      flash("Both terminal sessions were signed out, but the stream lock release could not be confirmed.","error")
     else:
      flash("Verification and Voting Terminal sessions were released. This station can now log in again.","success")
    else:
     flash(str(payload.get("message") or payload.get("error") or "The station terminal could not be reset."),"error")
  return redirect(url_for("admin_terminal_resets",**{key:value for key,value in filters.items() if value}))
 terminals=[];error=None
 if not filters["county"]:
  # Do not request or render the nationwide active-terminal list. The admin
  # must narrow the page to a county first, then may continue to station level.
  pass
 elif not AGENT_SSO_SECRET:
  error="Terminal reset bridge is not configured. Set the same AGENT_SSO_SECRET on both Render services."
 else:
  try:
   response=requests.get(f"{VOTER_VERIFICATION_BASE_URL}/api/admin/terminal-sessions",
                         headers={"X-Terminal-Bridge-Secret":AGENT_SSO_SECRET},timeout=(4,10))
   payload=response.json() if response.content else {}
   if not response.ok or not payload.get("ok"):
    raise RuntimeError(str(payload.get("error") or f"HTTP {response.status_code}"))
   active_terminals=payload.get("terminals") or []
   assignments_by_id={str(row.get("entrance_id") or "").strip():row for row in assignments
                      if str(row.get("entrance_id") or "").strip()}
   assignments_by_station_stream={
    (station_key(row.get("polling_station")),station_key(row.get("stream"))):row for row in assignments
   }
   for terminal in active_terminals:
    terminal_id=str(terminal.get("terminal_id") or "").strip()
    assignment=assignments_by_id.get(terminal_id) or assignments_by_station_stream.get(
     (station_key(terminal.get("polling_station")),station_key(terminal.get("stream")))) or {}
    enriched=dict(terminal)
    for key in filter_keys:
     if assignment.get(key):enriched[key]=assignment[key]
    if matches(enriched,filter_keys):terminals.append(enriched)
   terminals.sort(key=lambda row:(station_key(row.get("polling_station")),station_key(row.get("stream")),str(row.get("terminal_id") or "")))
  except Exception:
   app.logger.exception("Active station terminals could not be loaded")
   error="Active terminals could not be loaded from the Verification service. No session was changed. Retry shortly."
 return render_template("admin_terminal_resets.html",terminals=terminals,error=error,csrf_token=token,
                        filters=filters,counties=counties,constituencies=constituencies,
                        wards=wards,polling_stations=polling_stations,
                        universal_reset_before=universal_reset_deadline(),reset_request_id=uuid.uuid4().hex)


@app.get("/uda/admin/data-files")
def uda_admin_data_files():
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=url_for("uda_admin_data_files")))
 counts=None
 if DATABASE_URL:
  try:
   counts=repository_counts(party_code="UDA")
  except Exception:
   app.logger.exception("UDA closing report counts could not be loaded")
 response=make_response(render_template("uda_admin_data_files.html",counts=counts))
 response.headers["Cache-Control"]="private, no-store"
 return response


@app.route("/admin/data-files",methods=["GET","POST"])
def admin_data_files():
 global _HIERARCHY_CACHE,_REGISTER_GEO_INDEX,_TERMINAL_ASSIGNMENTS_CACHE
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=url_for("admin_data_files")))

 token=session.get("data_files_csrf")
 if not token:
  token=secrets.token_urlsafe(32)
  session["data_files_csrf"]=token

 if request.method=="POST":
  supplied=request.form.get("csrf_token","")
  if not supplied or not hmac.compare_digest(supplied,token):
   session["data_files_error"]="Security token expired. Reload the page and try again."
   return redirect(url_for("admin_data_files"))
  file_type=(request.form.get("file_type") or "").strip()
  spec=DATA_FILE_SPECS.get(file_type)
  upload=request.files.get("csv_file")
  is_membership=file_type=="membership_registration"
  if (not spec and not is_membership) or not upload or not upload.filename:
   session["data_files_error"]="Select the CSV file to upload."
   return redirect(url_for("admin_data_files"))
  if not upload.filename.lower().endswith(".csv"):
   session["data_files_error"]="Only .csv files are accepted."
   return redirect(url_for("admin_data_files"))

  if is_membership:
   fd,temp_path=tempfile.mkstemp(prefix="membership-upload-",suffix=".csv")
   os.close(fd)
   try:
    upload.save(temp_path)
    source_encoding=normalize_uploaded_csv_utf8(temp_path)
    rows=validate_membership_csv(temp_path)
    delete_failures=replace_kobo_membership_csv(temp_path)
    if delete_failures:
     session["data_files_message"]=f"Membership Registration CSV uploaded to Kobo ({rows:,} rows; normalized from {source_encoding} to UTF-8). Kobo retained {len(delete_failures)} older copy/copies that could not be removed."
    else:
     session["data_files_message"]=f"Membership Registration CSV replaced in Kobo media successfully ({rows:,} rows; normalized from {source_encoding} to UTF-8)."
   except Exception as exc:
    session["data_files_error"]=f"Membership CSV upload rejected: {exc}"
   finally:
    if os.path.exists(temp_path):
     os.unlink(temp_path)
   return redirect(url_for("admin_data_files"))

  target=managed_data_file(spec["configured"]())
  os.makedirs(os.path.dirname(target),exist_ok=True)
  fd,temp_path=tempfile.mkstemp(prefix="data-upload-",suffix=".csv",dir=os.path.dirname(target))
  os.close(fd)
  try:
   upload.save(temp_path)
   normalize_uploaded_csv_utf8(temp_path)
   rows=validate_admin_csv(temp_path,file_type)
   backup_root=os.path.join(DATA_UPLOAD_DIR or app.root_path,"data_backups")
   os.makedirs(backup_root,exist_ok=True)
   if os.path.isfile(target):
    stamp=kenya_now().strftime("%Y%m%d-%H%M%S-%f")
    shutil.copy2(target,os.path.join(backup_root,f"{os.path.basename(target)}.{stamp}.bak"))
   os.replace(temp_path,target)
   if file_type=="county_main":
    with _HIERARCHY_LOCK:
     _HIERARCHY_CACHE=None
     _REGISTER_GEO_INDEX=None
     _TERMINAL_ASSIGNMENTS_CACHE=None
   session["data_files_message"]=f"{spec['label']} CSV replaced successfully ({rows:,} rows)."
  except Exception as exc:
   if os.path.exists(temp_path):
    os.unlink(temp_path)
   session["data_files_error"]=f"Upload rejected: {exc}"
  return redirect(url_for("admin_data_files"))

 files=[]
 for key,spec in DATA_FILE_SPECS.items():
  configured_name=spec["configured"]()
  packaged=os.path.join(app.root_path,configured_name)
  uploaded=os.path.join(DATA_UPLOAD_DIR,os.path.basename(configured_name)) if DATA_UPLOAD_DIR else packaged
  try:
   info=os.stat(uploaded)
  except FileNotFoundError:
   try:
    info=os.stat(packaged)
   except OSError:
    info=None
  except OSError:
   info=None
  files.append({
   "key":key,"label":spec["label"],"filename":os.path.basename(configured_name),
   "size":info.st_size if info else 0,
   "modified":datetime.fromtimestamp(info.st_mtime,KENYA_TZ).isoformat(timespec="seconds") if info else "Missing"
  })
 # Do not call Kobo while rendering this page. A slow or paginated Kobo media
 # response previously held the whole admin page until Render returned 502.
 # The explicit download/upload/import actions still resolve the live Kobo file.
 files.append({
  "key":"membership_registration","label":"Membership Registration (Kobo media)",
  "filename":MEMBERSHIP_CSV_FILENAME,"size":0,
  "modified":"Live details are checked only when an action is requested", "remote":True,
 })
 show_closed_streams=request.args.get("view")=="closed-streams"
 closed_streams=[]
 closed_streams_error=""
 if show_closed_streams:
  try:
   with central_control_db() as conn, conn.cursor() as cur:
    cur.execute("""SELECT session_date,county,poll_station,stream,closed_at
                   FROM simulation_terminal_locks
                   WHERE closed_at IS NOT NULL
                   ORDER BY closed_at DESC,poll_station,stream""")
    closed_streams=cur.fetchall()
  except Exception:
   app.logger.exception("Admin closed-stream list could not be loaded")
   closed_streams_error="The central closed-stream list could not be loaded. Reload this page to retry."
 show_master_batches=request.args.get("view")=="master-batches"
 master_batches=[]
 master_register_error=""
 if show_master_batches and master_register.configured():
  try:master_batches=master_register_batches()
  except Exception as exc:
   app.logger.exception("Master register status could not be loaded")
   master_register_error=str(exc)
 return render_template(
 "admin_data_files.html",files=files,csrf_token=token,
  message=session.pop("data_files_message",None),error=session.pop("data_files_error",None),
  persistent=bool(DATA_UPLOAD_DIR),voter_verification_base_url=VOTER_VERIFICATION_BASE_URL,
  candidate_portal_base_url=CANDIDATE_PORTAL_BASE_URL,
  show_closed_streams=show_closed_streams,closed_streams=closed_streams,closed_streams_error=closed_streams_error,
  master_register_configured=master_register.configured(),show_master_batches=show_master_batches,master_batches=master_batches,
  master_register_error=master_register_error,master_import_state=dict(_MASTER_REGISTER_IMPORT_STATE),
  phone_backfill_state=dict(_PHONE_BACKFILL_STATE)
 )


_ADMIN_RESULTS_DESTINATIONS={'governor': ('https://gubernatorial-simulation-results.onrender.com', 'Governor'), 'senator': ('https://senatorial-results-dashboard.onrender.com', 'Senator'), 'woman_rep': ('https://women-rep-results-dashboard.onrender.com', 'Women Representative'), 'mna': ('https://member-of-na-results-dashboard.onrender.com', 'MNA'), 'mca': ('https://member-of-ca-results-dashboard.onrender.com', 'MCA')}

@app.route("/admin/data-files/results",methods=["GET","POST"])
def admin_data_files_results():
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.path))
 if len(os.getenv("FLASK_SECRET_KEY","").strip())<32:
  return Response("Administrator sign-in is not configured.",status=503)
 party='ODM'
 token=session.setdefault("admin_results_csrf",secrets.token_urlsafe(24))
 if request.method=="GET":
  return render_template("admin_results_access.html",destinations=_ADMIN_RESULTS_DESTINATIONS,csrf_token=token),200,{"Cache-Control":"private, no-store"}
 if not hmac.compare_digest(token,request.form.get("csrf_token","")):
  return Response("Reload Admin Data Files before opening a dashboard.",status=403)
 audience=request.form.get("dashboard","")
 destination=_ADMIN_RESULTS_DESTINATIONS.get(audience)
 if not destination:
  return Response("Unknown dashboard.",status=400)
 key=os.getenv(party+"_RESULTS_ADMIN_KEY","").strip()
 if len(key)<32:
  return Response("Administrator results access is not configured.",status=503)
 grant=URLSafeTimedSerializer(key,salt="results-admin-handoff-v1").dumps({"party":party,"audience":audience})
 return render_template("admin_results_access.html",action=destination[0]+"/admin-results/handoff",party=party,grant=grant),200,{"Cache-Control":"private, no-store","Referrer-Policy":"no-referrer"}


@app.route("/membership",methods=["GET","POST"])
def membership_portal():
 """Public entry point for private membership status and change requests."""
 error=None
 if request.method=="POST":
  national_id=clean_national_id(request.form.get("national_id"))
  if not re.fullmatch(r"\d{7,8}",national_id):
   error="Enter a valid 7- or 8-digit National ID number."
  else:
   try:
    csv_row=membership_source_row(national_id)
    latest,approval_db_error=optional_latest_membership_request(national_id)
    session["membership_member_id"]=national_id
    session["membership_member_phone"]=clean_phone(
     (csv_row or {}).get("phone_no") or ((latest or {}).get("request_data") or {}).get("phone_no")
    )
    session["membership_member_existing"]=bool(csv_row)
    session["membership_approval_db_error"]=bool(approval_db_error)
    session["membership_csrf"]=secrets.token_urlsafe(32)
    return redirect(url_for("membership_application"))
   except Exception as exc:
    app.logger.exception("Membership portal lookup failed")
    error=f"Membership lookup is temporarily unavailable: {exc}"
 return render_template("membership_portal.html",error=error)

@app.route("/agents",methods=["GET","POST"])
def agent_recruitment_portal():
 error=None
 if request.method=="POST":
  national_id=clean_national_id(request.form.get("national_id"))
  if not re.fullmatch(r"\d{7,8}",national_id):error="Enter a valid 7- or 8-digit National ID number."
  else:
   try:
    row=membership_source_row(national_id)
    if not row:error="This National ID was not found in membership registration. Complete membership registration before applying as an agent."
    else:
     field_map=agent_form_field_map()
     if existing_agent_submission(national_id,field_map):error="An agent application already exists for this National ID. Duplicate applications are not allowed."
     else:
      session["agent_member_id"]=national_id;session["agent_csrf"]=secrets.token_urlsafe(32)
      return redirect(url_for("agent_recruitment_application"))
   except Exception as exc:
    app.logger.exception("Agent recruitment verification failed");error=f"Agent verification is temporarily unavailable: {exc}"
 return render_template("agent_recruitment_portal.html",error=error)

@app.route("/agents/application",methods=["GET","POST"])
def agent_recruitment_application():
 national_id=clean_national_id(session.get("agent_member_id"))
 if not national_id:return redirect(url_for("agent_recruitment_portal"))
 token=session.get("agent_csrf") or secrets.token_urlsafe(32);session["agent_csrf"]=token
 try:
  row=membership_source_row(national_id)
  if not row:raise RuntimeError("The verified membership record is no longer available.")
  values=agent_member_values(row)
 except Exception as exc:return render_template("agent_recruitment_application.html",values={},csrf_token=token,error=str(exc)),502
 error=None
 if request.method=="POST":
  supplied=request.form.get("csrf_token","")
  if not supplied or not hmac.compare_digest(supplied,token):error="Security token expired. Reload the page and try again."
  elif request.form.get("confirm_membership")!="yes":error="Confirm that the displayed membership details belong to you."
  elif not all(values.get(k) for k in ("national_id","full_name","membership_no","poll_station")):error="The membership record is incomplete. National ID, name, ODM membership number and polling station are required."
  else:
   try:
    field_map=agent_form_field_map(force=True)
    if existing_agent_submission(national_id,field_map):error="An agent application already exists for this National ID. Duplicate applications are not allowed."
    else:
     result=submit_agent_to_kobo(values,field_map);session.pop("agent_member_id",None);session.pop("agent_csrf",None)
     submission_id=(result.get("_id") or result.get("id") or "") if isinstance(result,dict) else ""
     return render_template("agent_recruitment_complete.html",values=values,submission_id=submission_id)
   except Exception as exc:
    app.logger.exception("Kobo agent application submission failed");error=f"The application was not saved: {exc}"
 return render_template("agent_recruitment_application.html",values=values,csrf_token=token,error=error)

@app.post("/agents/cancel")
def agent_recruitment_cancel():
 session.pop("agent_member_id",None);session.pop("agent_csrf",None)
 return redirect(url_for("agent_recruitment_portal"))


@app.route("/membership/application",methods=["GET","POST"])
def membership_application():
 national_id=clean_national_id(session.get("membership_member_id"))
 if not national_id:
  return redirect(url_for("membership_portal"))
 try:
  current=membership_source_row(national_id)
 except Exception as exc:
  return render_template("membership_application.html",national_id=national_id,current={},values={},editable_fields=(),latest=None,csrf_token=session.get("membership_csrf",""),error=str(exc),message=None),502
 latest,approval_db_error=optional_latest_membership_request(national_id)
 token=session.get("membership_csrf") or secrets.token_urlsafe(32)
 session["membership_csrf"]=token
 message=session.pop("membership_message",None); error=None
 candidate_locked=False; candidate_lock_error=None
 if current:
  candidate_locked,candidate_lock_error=candidate_registration_lock(national_id)
 values=dict(current or {})
 if latest and latest.get("request_data"):
  request_values=latest["request_data"]
  if not current:
   values.update(request_values)
  elif latest.get("status")=="approved":
   # Older master-register imports may predate the DOB, gender and passport
   # columns. Preserve the authoritative master row, but repair its blank
   # presentation fields from the member's most recent saved request.
   for key in ("dob","gender","member_passport_photo"):
    if not str(values.get(key) or "").strip() and str(request_values.get(key) or "").strip():
     values[key]=request_values[key]
 if current and any(not str(values.get(key) or "").strip() for key in ("dob","gender","member_passport_photo")):
  try:
   legacy=dict(_load_membership_csv().get(national_id) or {})
  except Exception as exc:
   app.logger.warning("Legacy membership enrichment unavailable for %s: %s",national_id,exc)
   legacy={}
  for key in ("dob","gender","member_passport_photo"):
   if not str(values.get(key) or "").strip() and str(legacy.get(key) or "").strip():
    values[key]=legacy[key]
 editable_fields={key for key in MEMBERSHIP_SELF_SERVICE_FIELDS
                  if not current or not str(values.get(key) or "").strip()}
 editable_fields.difference_update(("odm_membership_no","poll_station_code"))
 if candidate_locked or candidate_lock_error:
  editable_fields.clear()
 if values.get("dob"):
  values["dob"]=normalize_membership_dob(values.get("dob"))
 values["gender"]=str(values.get("gender") or "").strip().upper()
 values.setdefault("phone_no",session.get("membership_member_phone",""))
 if not current:
  values["odm_membership_no"]=active_party_brand()["membership_prefix"]+national_id
 if request.method=="POST":
  supplied=request.form.get("csrf_token","")
  if not supplied or not hmac.compare_digest(supplied,token):
   error="Security token expired. Reload the page and try again."
  elif candidate_locked:
   error="Voter details cannot be changed because this National ID has registered as a candidate."
  elif candidate_lock_error:
   error=candidate_lock_error
  else:
   submitted={key:str(request.form.get(key) or "").strip()
              for key in editable_fields if key not in MEMBERSHIP_IMAGE_FIELDS}
   for key,normalize in (("phone_no",clean_phone),("dob",normalize_membership_dob),
                         ("gender",str.upper)):
    if submitted.get(key):
     normalized=normalize(submitted[key])
     if normalized:
      submitted[key]=normalized
   if not current:
    submitted["odm_membership_no"]=values["odm_membership_no"]
    submitted["poll_station_code"]=str(request.form.get("poll_station_code") or "").strip()
   elif submitted.get("poll_station") and not str(values.get("poll_station_code") or "").strip():
    ward=norm_key(submitted.get("ward") or values.get("ward") or "")
    station=norm_key(submitted["poll_station"])
    codes={option["poll_station_code"] for option in _hierarchy_cache()["poll_stations"].get(ward,[])
           if station in (norm_key(option["name"]),norm_key(option["label"])) and option["poll_station_code"]}
    if len(codes)==1:
     submitted["poll_station_code"]=codes.pop()
   if current:
    submitted={key:value for key,value in submitted.items() if value}
   values.update(submitted)
   uploads={key:request.files.get(form_name) for key,(form_name,_) in MEMBERSHIP_IMAGE_FIELDS.items()
            if key in editable_fields}
   uploads={key:upload for key,upload in uploads.items() if upload and upload.filename}
   required_labels={
    "phone_no":"Phone number","odm_membership_no":"Party registration number",
    "first_name":"First name","surname":"Surname","dob":"Date of Birth","gender":"Gender","county":"County",
    "constituency":"Constituency","ward":"Ward","poll_station":"Polling station",
   }
   missing=[label for key,label in required_labels.items() if not current and not submitted.get(key)]
   if not current:
    for key,(form_name,label) in MEMBERSHIP_IMAGE_FIELDS.items():
     if key not in uploads:
      missing.append(label)
   if missing:
    error="Complete the following fields: "+", ".join(missing)+"."
   elif current and not submitted and not uploads:
    error="Enter a value in at least one blank field before saving."
   elif submitted.get("phone_no") and not re.fullmatch(r"0\d{9}",submitted["phone_no"]):
    error="Enter a valid phone number."
   elif submitted.get("dob") and not membership_dob_is_eligible(submitted["dob"]):
    error="The applicant must be at least 18 years old and less than 100 years old on the application date."
   elif submitted.get("gender") and submitted["gender"] not in ("MALE","FEMALE"):
    error="Select a valid gender."
   else:
    try:
     init_membership_request_db()
     for key,upload in uploads.items():
      submitted[key]=upload_membership_image(upload,national_id,MEMBERSHIP_IMAGE_FIELDS[key][0])
     if current:
      submitted["_fill_blank_only"]=True
     request_type="edit" if current else "new"
     with membership_request_db() as conn:
      with conn.cursor() as cur:
       # Validate and reserve the phone/serial before recording the change.
       # The request row remains as an audit trail, but it is applied
       # automatically immediately after this transaction commits.
       if submitted.get("phone_no"):
        assert_membership_phone_available(cur,submitted["phone_no"],national_id)
       if request_type=="new":
        submitted["serial_no"]=generate_unique_membership_serial(cur)
       cur.execute("""INSERT INTO membership_change_requests
        (national_id,request_type,request_data,original_data,status)
        VALUES(%s,%s,%s::jsonb,%s::jsonb,'pending') RETURNING id""",
        (national_id,request_type,json.dumps(submitted),json.dumps(current or {})))
       request_id=int(cur.fetchone()["id"])
      conn.commit()
     approval_target=approve_membership_request(request_id,"automatic membership registration")
     serial_note=(" Your voter serial number is "+submitted["serial_no"]+".") if request_type=="new" else ""
     destination=("active voters register" if approval_target=="postgresql_master_register" else "voters register")
     session["membership_message"]="Your voter details were saved and are now active in the "+destination+"."+serial_note
     return redirect(url_for("membership_application"))
    except Exception as exc:
     app.logger.exception("Membership request submission failed")
     error="Voter details were not saved: "+str(exc)
 minimum_dob,maximum_dob=membership_dob_bounds()
 return render_template("membership_application.html",national_id=national_id,current=current or {},values=values,editable_fields=editable_fields,latest=latest,csrf_token=token,error=error,message=message,candidate_locked=candidate_locked,candidate_lock_error=candidate_lock_error,minimum_dob=minimum_dob.isoformat(),maximum_dob=maximum_dob.isoformat())


@app.post("/membership/logout")
def membership_logout():
 for key in ("membership_member_id","membership_member_phone","membership_member_existing","membership_csrf","membership_message"):
  session.pop(key,None)
 return redirect(url_for("membership_portal"))


@app.route("/admin/membership-requests",methods=["GET","POST"])
def admin_membership_requests():
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.path))
 token=session.get("membership_admin_csrf") or secrets.token_urlsafe(32)
 session["membership_admin_csrf"]=token
 message=session.pop("membership_admin_message",None); error=session.pop("membership_admin_error",None)
 if request.method=="POST":
  supplied=request.form.get("csrf_token","")
  if not supplied or not hmac.compare_digest(supplied,token):
   session["membership_admin_error"]="Security token expired. Reload the page and try again."
   return redirect(url_for("admin_membership_requests"))
  try:
   request_id=int(request.form.get("request_id") or 0)
   decision=(request.form.get("decision") or "").strip().lower()
   if decision=="approve":
    approval_target=approve_membership_request(request_id,ADMIN_USERNAME or "administrator")
    if approval_target=="postgresql_master_register":
     session["membership_admin_message"]="Membership request approved and the PostgreSQL master voters register was updated."
    else:
     session["membership_admin_message"]="Membership request approved and the Kobo membership CSV was updated."
   elif decision=="reject":
    reason=(request.form.get("rejection_reason") or "").strip()
    if not reason:raise ValueError("Enter a reason for rejection.")
    init_membership_request_db()
    with membership_request_db() as conn:
     with conn.cursor() as cur:
      cur.execute("""UPDATE membership_change_requests SET status='rejected',reviewed_at=NOW(),
                     reviewed_by=%s,rejection_reason=%s WHERE id=%s AND status='pending'""",
                  (ADMIN_USERNAME or "administrator",reason,request_id))
      if cur.rowcount!=1:raise ValueError("The request was not found or was already reviewed.")
     conn.commit()
    session["membership_admin_message"]="Membership request rejected."
   else:raise ValueError("Choose Approve or Reject.")
  except Exception as exc:
   app.logger.exception("Membership request review failed")
   session["membership_admin_error"]=str(exc)
  return redirect(url_for("admin_membership_requests",status=request.args.get("status","pending")))
 status=(request.args.get("status") or "pending").strip().lower()
 if status not in ("pending","approved","rejected","all"):status="pending"
 init_membership_request_db()
 with membership_request_db() as conn:
  with conn.cursor() as cur:
   if status=="all":
    cur.execute("SELECT * FROM membership_change_requests ORDER BY submitted_at DESC,id DESC LIMIT 500")
   else:
    cur.execute("SELECT * FROM membership_change_requests WHERE status=%s ORDER BY submitted_at DESC,id DESC LIMIT 500",(status,))
   rows=[membership_request_row(row) for row in cur.fetchall()]
 return render_template("admin_membership_requests.html",rows=rows,status=status,csrf_token=token,message=message,error=error)


@app.get("/admin/data-files/download/<file_type>")
def download_admin_data_file(file_type):
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.path))
 spec=DATA_FILE_SPECS.get((file_type or "").strip())
 if (file_type or "").strip()=="membership_registration":
  try:
   media=current_membership_csv_media()
   if not media or not media.get("content"):
    return Response("membership_registration.csv is missing from Kobo media.",status=404,mimetype="text/plain")
   upstream=requests.get(media["content"],headers=kobo_headers(),timeout=60)
   upstream.raise_for_status()
   return Response(upstream.content,mimetype="text/csv; charset=utf-8",headers={
    "Content-Disposition":f'attachment; filename="{MEMBERSHIP_CSV_FILENAME}"',
    "Cache-Control":"no-store",
   })
  except Exception as exc:
   return Response(f"Unable to download membership CSV from Kobo: {exc}",status=502,mimetype="text/plain")
 if not spec:
  return Response("Unknown data file.",status=404,mimetype="text/plain")
 path=managed_data_file(spec["configured"]())
 if not os.path.isfile(path):
  return Response("Current data file is missing.",status=404,mimetype="text/plain")
 return send_file(path,mimetype="text/csv; charset=utf-8",as_attachment=True,
                  download_name=os.path.basename(path),conditional=True)

@app.get("/admin/user-manual")
def admin_user_manual():
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.path))
 return render_template("admin_user_manual.html")

@app.get("/admin/user-manual/download")
def download_admin_user_manual():
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.path))
 path=os.path.join(app.root_path,"static","manuals","ODM_2027_Nomination_System_User_Manual_V1.docx")
 if not os.path.isfile(path):
  return Response("User manual is unavailable on this deployment.",status=404,mimetype="text/plain")
 return send_file(path,
  mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  as_attachment=True,download_name="ODM_2027_Nomination_System_User_Manual_V1.docx",conditional=True)

@app.get("/admin/voters-register")
def admin_voters_register():
 if not repository_admin_logged_in(): return redirect(url_for("repository_admin_login",next=request.full_path))
 token=session.get("voters_register_csrf") or secrets.token_urlsafe(32)
 session["voters_register_csrf"]=token
 filters=_register_filters()
 if not any(filters.values()):
  return render_template("admin_voters_register.html",groups=[],filters=filters,options=_register_hierarchy_options(filters),stats={},total=0,displayed=0,truncated=False,error=None,prompt="Enter a National ID or select a county, then click Apply Filters to load the register.",csrf_token=token)
 try:
  members,stats=combined_voters_register(filters,limit=501)
  truncated=stats.get("unique_members",len(members))>500
  if len(members)>500:members=members[:500]
  attach_voting_status(members)
  groups=_register_station_groups(members)
  # Keep the first page render bounded.  The former synchronous call to
  # authoritative_voters_register_summary() opened several additional
  # PostgreSQL connections and could exceed Render's gateway timeout even
  # after the first 500 register rows had loaded successfully.  The browser's
  # existing /summary refresh replaces these provisional values immediately
  # and continues to refresh them in the background.
  displayed_voted=sum(1 for member in members if member.get("voting_status")=="Voted")
  displayed_stations={tuple(station_key(member.get(key)) for key in
                            ("county","constituency","ward","polling_station"))
                      for member in members if station_key(member.get("polling_station"))}
  total=int(stats.get("unique_members",len(members)) or 0)
  summary={"total":total,"polling_stations":len(displayed_stations),
           "voted":displayed_voted,"not_voted":max(0,total-displayed_voted)}
  return render_template("admin_voters_register.html",groups=groups,filters=filters,options=_register_hierarchy_options(filters),stats=stats,total=summary["total"],summary=summary,scope_label=_register_scope_label(filters),displayed=len(members),truncated=truncated,error=None,prompt=None,csrf_token=token)
 except Exception as exc:
  # This is an administrative data view, not a disconnected voting terminal.
  # Returning 502 caused the global recovery layer to hide the useful error
  # behind the misleading "system is reconnecting" page.
  app.logger.exception("Voters register page failed")
  return render_template("admin_voters_register.html",groups=[],filters=filters,options=_register_hierarchy_options(filters),stats={},total=0,displayed=0,truncated=False,error=str(exc),prompt=None,csrf_token=token),200

def _valid_voters_register_csrf():
 supplied=str(request.form.get("csrf_token") or "")
 expected=str(session.get("voters_register_csrf") or "")
 return bool(supplied and expected and hmac.compare_digest(supplied,expected))

def _voters_register_return_url():
 value=str(request.form.get("return_to") or "").strip()
 return value if value.startswith("/admin/voters-register") and not value.startswith("//") else url_for("admin_voters_register")

@app.post("/admin/voters-register/<national_id>/edit")
def admin_voters_register_edit(national_id):
 if not repository_admin_logged_in():return redirect(url_for("repository_admin_login",next=request.path))
 if not _valid_voters_register_csrf():abort(400)
 national_id=clean_national_id(national_id)
 try:
  row=membership_source_row(national_id)
  if not row and master_register.configured():
   legacy=dict(_load_membership_csv().get(national_id) or {})
   if legacy:
    serial_no=str(legacy.get("serial_no") or legacy.get("serial_number") or legacy.get("serial") or "").strip()
    if not serial_no:raise ValueError("This legacy voter has no serial number and cannot be promoted for editing.")
    master_register.apply_membership_change(national_id,"new",{
     "serial_no":serial_no,"odm_membership_no":legacy.get("odm_membership_no",""),
     "first_name":legacy.get("first_name",""),"middle_name":legacy.get("middle_name",""),
     "surname":legacy.get("surname",""),"phone_no":legacy.get("phone_no",""),
     "dob":legacy.get("dob",""),"gender":legacy.get("gender",""),
     "county":legacy.get("county",""),"constituency":legacy.get("constituency",""),
     "ward":legacy.get("ward",""),"poll_station":legacy.get("poll_station",""),
     "poll_station_code":legacy.get("poll_station_code",""),
     "member_passport_photo":legacy.get("member_passport_photo","")
    })
    row=membership_source_row(national_id)
  if not row:raise ValueError("This active voter record could not be opened for editing.")
  session["membership_member_id"]=national_id
  session["membership_member_phone"]=clean_phone(row.get("phone_no"))
  session["membership_member_existing"]=True
  session["membership_csrf"]=secrets.token_urlsafe(32)
  session["membership_admin_return_url"]=_voters_register_return_url()
  return redirect(url_for("membership_application"))
 except Exception as exc:
  flash("Voter record could not be opened for editing: "+str(exc),"error")
  return redirect(_voters_register_return_url())

@app.post("/admin/voters-register/<national_id>/delete")
def admin_voters_register_delete(national_id):
 if not repository_admin_logged_in():return redirect(url_for("repository_admin_login",next=request.path))
 if not _valid_voters_register_csrf():abort(400)
 return_url=_voters_register_return_url();national_id=clean_national_id(national_id)
 if not re.fullmatch(r"\d{7,8}",national_id):
  flash("The voter record has an invalid National ID and was not deleted.","error")
  return redirect(return_url)
 try:
  if national_id in _all_voted_national_ids():
   raise ValueError("This voter has already voted. The record is protected and cannot be deleted from the election register.")
  if not master_register.configured():
   raise RuntimeError("MASTER_REGISTER_DATABASE_URL is not configured. Deletion was not attempted.")
  deactivate=getattr(master_register,"deactivate_voter",None)
  if not callable(deactivate):
   raise RuntimeError("The deletion helper is not active on this server yet. Redeploy this complete package, then retry.")
  deactivate(national_id)
  _REGISTER_COUNT_CACHE.clear();_REGISTER_SUMMARY_CACHE.clear()
  flash("Voter ID "+national_id+" was removed from the active voters register. An audit tombstone was retained.","success")
 except Exception as exc:
  flash("Voter record was not deleted: "+str(exc),"error")
 return redirect(return_url)

@app.get("/admin/voter-totals")
def admin_voter_totals():
 if not repository_admin_logged_in():return redirect(url_for("repository_admin_login",next=request.full_path))
 level,filters=_voter_totals_request()
 missing_parent=_voter_totals_missing_parent(level,filters)
 preview_requested=str(request.args.get("preview") or "").strip()=="1"
 rows=[];meta=None;preview_error=None;ballot_checklist_error=None
 if preview_requested and not missing_parent:
  try:
   rows,meta=combined_voter_totals(level,filters)
   if not rows:preview_error="No voters matched the selected report scope."
   else:
    try:attach_ballot_checklists(rows)
    except Exception as exc:
     app.logger.exception("County ballot checklist failed")
     ballot_checklist_error="Ballot availability could not be checked: "+str(exc)
  except Exception as exc:
   app.logger.exception("Voter totals web preview failed")
   preview_error="Voter totals could not be loaded: "+str(exc)
 return render_template("admin_voter_totals.html",level=level,levels=VOTER_TOTAL_LEVELS,
                        filters=filters,options=_register_hierarchy_options(filters),
                        missing_parent=missing_parent,preview_requested=preview_requested,
                        rows=rows,meta=meta,preview_error=preview_error,
                        ballot_checklist_positions=BALLOT_CHECKLIST_POSITIONS,
                        ballot_checklist_error=ballot_checklist_error,
                        generated_at=kenya_now().strftime("%d %B %Y, %H:%M:%S EAT"))

def _unopposed_candidates(filters,requested_position="all"):
 """Return sole approved candidates grouped by their constitutional scope."""
 valid={key for key,_title,_step in ELECTIONS}
 if requested_position not in valid|{"all"}:
  raise ValueError("Select a valid election position.")
 rows=[]
 def add_if_single(position,title,candidates,scope,county="",constituency="",ward=""):
  # Candidate IDs are stable; de-duplicate defensively in case an upstream API
  # repeats a record while merging geographic results.
  unique={str(c.get("candidate_id") or c.get("name") or "").strip():c for c in candidates}
  unique.pop("",None)
  if len(unique)!=1:return
  candidate=next(iter(unique.values()))
  rows.append({"position":position,"position_label":title,
               "candidate_id":candidate.get("candidate_id") or "",
               "candidate_name":candidate.get("name") or "Unnamed candidate",
               "county":county,"constituency":constituency,"ward":ward,
               "scope":scope,"status":"Direct nomination — unopposed"})

 county=str(filters.get("county") or "").strip()
 if not county:
  raise ValueError("Select a county first. The county view lists every unopposed position from Governor to MCA.")

 # The Candidate Registration API returns MNA only for an exact constituency
 # and MCA only for an exact ward. Expand the chosen county using county_main.
 hierarchy=_hierarchy_cache()
 county_row=next((item for item in hierarchy.get("counties",[])
                  if station_key(county) in {station_key(item.get("name")),station_key(item.get("label"))}),None)
 if not county_row:raise ValueError("The selected county is not available in county_main.csv.")
 county_label=str(county_row.get("label") or county_row.get("name") or county).strip()
 county_name=str(county_row.get("name") or county_label).strip()
 constituency_rows=list(hierarchy.get("constituencies",{}).get(norm_key(county_name),[]))
 selected_constituency=str(filters.get("constituency") or "").strip()
 if selected_constituency:
  constituency_rows=[item for item in constituency_rows
                     if station_key(selected_constituency) in {station_key(item.get("name")),station_key(item.get("label"))}]
  if not constituency_rows:raise ValueError("The selected constituency is not in this county.")
 selected_ward=str(filters.get("ward") or "").strip()
 scopes=[("county",{"county":county_label},"","")]
 for constituency_row in constituency_rows:
  constituency_label=str(constituency_row.get("label") or constituency_row.get("name") or "").strip()
  constituency_name=str(constituency_row.get("name") or constituency_label).strip()
  scopes.append(("constituency",{"county":county_label,"constituency":constituency_label},constituency_label,""))
  ward_rows=list(hierarchy.get("wards",{}).get(norm_key(constituency_name),[]))
  if selected_ward:
   ward_rows=[item for item in ward_rows
              if station_key(selected_ward) in {station_key(item.get("name")),station_key(item.get("label"))}]
   if not ward_rows:raise ValueError("The selected ward is not in this constituency.")
  for ward_row in ward_rows:
   ward_label=str(ward_row.get("label") or ward_row.get("name") or "").strip()
   scopes.append(("ward",{"county":county_label,"constituency":constituency_label,"ward":ward_label},constituency_label,ward_label))

 catalogs={}
 with ThreadPoolExecutor(max_workers=min(6,max(1,len(scopes)))) as executor:
  pending={executor.submit(candidate_portal_catalog,geo):(scope,geo,constituency,ward)
           for scope,geo,constituency,ward in scopes}
  for future in as_completed(pending):
   scope,geo,constituency,ward=pending[future]
   catalogs[(scope,station_key(constituency),station_key(ward))]=(future.result(),geo,constituency,ward)

 county_catalog=catalogs[("county","","")][0]
 for position,title in (("governor","Governor"),("senator","Senator"),("woman_rep","Woman Representative")):
  if requested_position not in ("all",position):continue
  add_if_single(position,title,county_catalog.get(position,[]),f"{county_label} County",county=county_label)
 if requested_position in ("all","mna"):
  for scope,catalog_info in catalogs.items():
   if scope[0]!="constituency":continue
   catalog,_geo,constituency,_ward=catalog_info
   add_if_single("mna","MNA",catalog.get("mna",[]),f"{constituency} Constituency",county=county_label,constituency=constituency)
 if requested_position in ("all","mca"):
  for scope,catalog_info in catalogs.items():
   if scope[0]!="ward":continue
   catalog,_geo,constituency,ward=catalog_info
   add_if_single("mca","MCA",catalog.get("mca",[]),f"{ward} Ward",county=county_label,constituency=constituency,ward=ward)
 rows.sort(key=lambda row:(next((i for i,(key,_title,_step) in enumerate(ELECTIONS) if key==row["position"]),99),station_key(row["county"]),station_key(row["constituency"]),station_key(row["ward"]),row["candidate_name"].lower()))
 return rows

def unopposed_candidates_pdf(rows,filters,position):
 """Create the printable direct-nomination list for the selected filters."""
 output=BytesIO();styles=getSampleStyleSheet();page_width,_=landscape(A4)
 title_style=ParagraphStyle("UnopposedTitle",parent=styles["Title"],fontName="Helvetica-Bold",
  fontSize=16,leading=19,alignment=TA_CENTER,textColor=colors.HexColor("#14213d"),spaceAfter=5)
 small=ParagraphStyle("UnopposedSmall",parent=styles["BodyText"],fontSize=8,leading=10)
 header=ParagraphStyle("UnopposedHeader",parent=small,fontName="Helvetica-Bold",textColor=colors.white,alignment=TA_CENTER)
 cell=ParagraphStyle("UnopposedCell",parent=small,fontSize=7.5,leading=9)
 mark=ParagraphStyle("UnopposedMark",parent=small,fontName="Helvetica-Bold",fontSize=13,alignment=TA_CENTER,textColor=colors.HexColor("#9b1c1c"))
 def footer(canvas,doc):
  canvas.saveState();canvas.setFont("Helvetica",7);canvas.setFillColor(colors.HexColor("#555555"))
  canvas.drawString(14*mm,8*mm,"ODM Unopposed Candidates — Administrative Direct-Nomination Report")
  canvas.drawRightString(page_width-14*mm,8*mm,f"Page {doc.page}");canvas.restoreState()
 doc=SimpleDocTemplate(output,pagesize=landscape(A4),rightMargin=12*mm,leftMargin=12*mm,
  topMargin=10*mm,bottomMargin=14*mm,title="ODM Unopposed Candidates / Direct Nomination")
 story=[];logo_path=odm_report_emblem_path()
 if os.path.isfile(logo_path):story.append(RLImage(logo_path,width=178*mm,height=36.8*mm,kind="proportional"))
 scope_parts=[f"{key.replace('_',' ').title()}: {value}" for key,value in filters.items() if value]
 if position!="all":scope_parts.append("Position: "+next((title for key,title,_step in ELECTIONS if key==position),position.upper()))
 story.extend([Paragraph("UNOPPOSED CANDIDATES / DIRECT NOMINATION",title_style),
  Paragraph(escape(" | ".join(scope_parts)),small),
  Paragraph(f"Generated: {kenya_now().strftime('%d %B %Y, %H:%M:%S')} EAT",small),Spacer(1,3*mm)])
 headings=["No.","Position","Candidate","Candidate ID","Electoral Scope","County","Constituency","Ward","Ballot","Administrative Action"]
 data=[[Paragraph(escape(value),header) for value in headings]]
 for number,row in enumerate(rows,1):
  values=[str(number),row["position_label"],row["candidate_name"],row["candidate_id"] or "—",row["scope"],row["county"] or "National",row["constituency"] or "—",row["ward"] or "—"]
  data.append([*[Paragraph(escape(str(value)),cell) for value in values],Paragraph("X",mark),Paragraph("Direct nomination — unopposed",cell)])
 widths=[10,18,40,28,35,25,31,25,14,43]
 table=Table(data,colWidths=[value*mm for value in widths],repeatRows=1,hAlign="LEFT")
 table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#ef7d00")),
  ("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.4,colors.HexColor("#999999")),
  ("VALIGN",(0,0),(-1,-1),"MIDDLE"),("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f5f7fa")]),
  ("BACKGROUND",(8,1),(8,-1),colors.HexColor("#fdeaea")),("ALIGN",(8,1),(8,-1),"CENTER"),
  ("LEFTPADDING",(0,0),(-1,-1),3),("RIGHTPADDING",(0,0),(-1,-1),3),
  ("TOPPADDING",(0,0),(-1,-1),4),("BOTTOMPADDING",(0,0),(-1,-1),4)]))
 story.extend([table,Spacer(1,4*mm),Paragraph(
  f"Total unopposed positions: {len(rows):,}. These candidates remain in the electronic voting system. Paper-ballot printing is blocked because each listed electoral scope has exactly one approved candidate.",small)])
 doc.build(story,onFirstPage=footer,onLaterPages=footer)
 return output.getvalue()

@app.get("/admin/unopposed-candidates")
def admin_unopposed_candidates():
 if not repository_admin_logged_in():return redirect(url_for("repository_admin_login",next=request.full_path))
 filters={key:str(request.args.get(key) or "").strip() for key in ("county","constituency","ward")}
 position=str(request.args.get("position") or "all").strip().lower()
 search_requested=str(request.args.get("search") or "").strip()=="1"
 token=session.get("unopposed_candidates_csrf")
 if not token:
  token=secrets.token_urlsafe(32);session["unopposed_candidates_csrf"]=token
 rows=[];error=None
 if search_requested:
  try:rows=_unopposed_candidates(filters,position)
  except Exception as exc:
   app.logger.exception("Unopposed-candidate lookup failed")
   error=str(exc)
 return render_template("admin_unopposed_candidates.html",filters=filters,
                        options=_register_hierarchy_options(filters),position=position,
                        positions=[("all","All positions")]+[(key,title) for key,title,_step in ELECTIONS],
                        search_requested=search_requested,rows=rows,error=error,
                        csrf_token=token,
                        generated_at=kenya_now().strftime("%d %B %Y, %H:%M:%S EAT"))

@app.get("/admin/unopposed-candidates.pdf")
def download_unopposed_candidates_pdf():
 if not repository_admin_logged_in():return redirect(url_for("repository_admin_login",next=request.full_path))
 filters={key:str(request.args.get(key) or "").strip() for key in ("county","constituency","ward")}
 position=str(request.args.get("position") or "all").strip().lower()
 try:
  rows=_unopposed_candidates(filters,position)
  if not rows:return Response("No unopposed candidates matched the selected filters.",status=404,mimetype="text/plain")
  pdf=unopposed_candidates_pdf(rows,filters,position)
  area=filters.get("ward") or filters.get("constituency") or filters.get("county") or "Selected_Area"
  safe_area=re.sub(r"[^A-Za-z0-9_-]+","_",area).strip("_") or "Selected_Area"
  return send_file(BytesIO(pdf),mimetype="application/pdf",as_attachment=False,
                   download_name=f"ODM_Unopposed_Candidates_{safe_area}.pdf",max_age=0)
 except ValueError as exc:return Response(str(exc),status=400,mimetype="text/plain")
 except Exception as exc:
  app.logger.exception("Unopposed candidates PDF generation failed")
  return Response("The unopposed-candidates PDF could not be generated.",status=502,mimetype="text/plain")

@app.post("/api/admin/unopposed-candidates/email")
def email_unopposed_candidates_pdf():
 if not repository_admin_logged_in():return jsonify({"ok":False,"error":"Administrator login required."}),403
 data=request.get_json(silent=True) or {}
 supplied=str(data.get("csrf_token") or "");expected=str(session.get("unopposed_candidates_csrf") or "")
 if not supplied or not expected or not hmac.compare_digest(supplied,expected):
  return jsonify({"ok":False,"error":"Security token expired. Reload the page and try again."}),403
 recipient=str(data.get("email") or "").strip()
 filters={key:str(data.get(key) or "").strip() for key in ("county","constituency","ward")}
 position=str(data.get("position") or "all").strip().lower()
 try:
  rows=_unopposed_candidates(filters,position)
  if not rows:return jsonify({"ok":False,"error":"No unopposed candidates matched the selected filters."}),404
  pdf=unopposed_candidates_pdf(rows,filters,position)
  area=filters.get("ward") or filters.get("constituency") or filters.get("county") or "Selected Area"
  safe_area=re.sub(r"[^A-Za-z0-9_-]+","_",area).strip("_") or "Selected_Area"
  return send_stored_repository_pdf(recipient,
   f"ODM Unopposed Candidates / Direct Nomination - {area}",
   f"Attached is the filtered administrative list of {len(rows):,} unopposed position(s) for {area}. Each listed position is excluded from paper-ballot printing.",
   f"ODM_Unopposed_Candidates_{safe_area}.pdf",pdf)
 except ValueError as exc:return jsonify({"ok":False,"error":str(exc)}),400
 except Exception:
  app.logger.exception("Unopposed candidates email generation failed")
  return jsonify({"ok":False,"error":"The unopposed-candidates PDF could not be generated or emailed."}),502

@app.get("/admin/voter-totals.pdf")
def download_voter_totals_pdf():
 if not repository_admin_logged_in():return redirect(url_for("repository_admin_login",next=request.full_path))
 level,filters=_voter_totals_request()
 try:
  rows,meta=combined_voter_totals(level,filters)
  if not rows:return Response("No voters matched the selected report scope.",status=404,mimetype="text/plain")
  attach_ballot_checklists(rows)
  pdf=voter_totals_pdf(rows,meta,filters)
  scope=next((filters[key] for key in ("polling_station","ward","constituency","county") if filters.get(key)),"National")
  safe_scope=re.sub(r"[^A-Za-z0-9_-]+","_",scope).strip("_") or "National"
  filename=f"ODM_Voter_Totals_By_{level.title().replace('_','_')}_{safe_scope}.pdf"
  return send_file(BytesIO(pdf),mimetype="application/pdf",as_attachment=True,download_name=filename,max_age=0)
 except ValueError as exc:
  return Response(str(exc),status=400,mimetype="text/plain")
 except Exception as exc:
  app.logger.exception("Voter totals PDF generation failed")
  return Response("Voter totals PDF could not be generated: "+str(exc),status=502,mimetype="text/plain")


@app.get("/api/voters-register/count")
def api_voters_register_count():
 """Return the exact count used by the protected voters-register page.

 Results dashboards must call this endpoint instead of maintaining an
 independent electorate total. A source failure returns 503; it never returns
 a guessed, cached, or partially reconstructed count.
 """
 if not dashboard_api_authorized():
  return jsonify({"ok":False,"error":"Unauthorized"}),401
 filters={key:(request.args.get(key) or "").strip()
          for key in ("county","constituency","ward","polling_station")}
 try:
  registered_voters,stats=authoritative_voters_register_count(filters)
  return jsonify({
   "ok":True,"registered_voters":to_int(registered_voters),
   "filters":filters,"source":stats.get("source"),
   "database_records":to_int(stats.get("database_records")),
   "legacy_records_added":to_int(stats.get("csv_added")),
   "generated_at":kenya_now().isoformat(timespec="seconds")
  })
 except Exception as exc:
  app.logger.exception("Authoritative voters-register count failed")
  return jsonify({"ok":False,"error":"The authoritative voters register could not be counted: "+str(exc)}),503



@app.post("/admin/voters-register/voting-status")
def admin_voters_register_voting_status():
 if not repository_admin_logged_in():return jsonify({"ok":False,"error":"Administrator login required."}),403
 payload=request.get_json(silent=True)
 if not isinstance(payload,dict) or not isinstance(payload.get("national_ids"),list):
  return jsonify({"ok":False,"error":"national_ids must be a list."}),400
 cleaned=list(dict.fromkeys(filter(None,map(clean_national_id,payload["national_ids"][:5000]))))
 try:
  voted=voter_participation_status(cleaned,require_central=bool(DATABASE_URL))
 except Exception:
  app.logger.warning("Live voters-register status lookup failed",exc_info=True)
  return jsonify({"ok":False,"error":"Voting status is temporarily unavailable."}),503
 response=jsonify({"ok":True,"statuses":{item:("Voted" if item in voted else "Not Voted") for item in cleaned},
                   "methods":{item:(voted.get(item) or {}).get("voting_method","") for item in cleaned},
                   "updated_at":kenya_now().isoformat(timespec="seconds")})
 response.headers["Cache-Control"]="no-store, private"
 return response

@app.get("/admin/voters-register/summary")
def admin_voters_register_summary():
 if not repository_admin_logged_in():return jsonify({"ok":False,"error":"Administrator login required."}),403
 try:
  summary=authoritative_voters_register_summary(_register_filters())
  return jsonify({"ok":True,**summary,"updated_at":kenya_now().isoformat(timespec="seconds")})
 except Exception as exc:
  app.logger.exception("Full voters-register summary failed")
  return jsonify({"ok":False,"error":"Full register summary is temporarily unavailable: "+str(exc)}),503


@app.get("/admin/data-files/id-serial-lookup")
def legacy_admin_id_serial_lookup():
 """Keep old bookmarks working while separating lookup from administration."""
 return redirect(url_for("id_serial_lookup"),code=302)


@app.route("/id-serial-lookup",methods=["GET","POST"])
def id_serial_lookup():
 """Station-bound National-ID lookup with no access path into administration."""
 device_token=str(request.cookies.get(SERIAL_LOOKUP_DEVICE_COOKIE) or "").strip()
 existing_device=bool(re.fullmatch(r"[A-Za-z0-9_-]{32,128}",device_token))
 if not existing_device:
  device_token=secrets.token_urlsafe(32)
 token=session.get("serial_lookup_csrf")
 if not token:
  token=secrets.token_urlsafe(32)
  session["serial_lookup_csrf"]=token
 if request.args.get("logout")=="1":
  release_serial_lookup_lease(session.get("serial_lookup_terminal"))
  session.pop("serial_lookup_terminal",None)
  return redirect(url_for("id_serial_lookup"))
 lookup_terminal=session.get("serial_lookup_terminal") or None
 if not lookup_terminal and existing_device:
  lookup_terminal=recover_serial_lookup_device(device_token)
  if lookup_terminal:
   session["serial_lookup_terminal"]=lookup_terminal
   session.modified=True
 serial_no=None
 full_name=None
 polling_station=None
 error=None
 national_id=""
 if lookup_terminal:
  try:
   if not serial_lookup_lease_is_current(lookup_terminal):
    session.pop("serial_lookup_terminal",None);lookup_terminal=None
    error="This Serial Lookup login is no longer active. It may have expired or been opened on another terminal. Please log in again."
  except Exception as exc:
   app.logger.exception("Serial Lookup lease validation failed")
   # Do not destroy a valid browser login merely because PostgreSQL or Render
   # was briefly unreachable. The page remains usable and its heartbeat will
   # renew the same token as soon as the service recovers.
   error="Connection interrupted. This terminal remains signed in and will reconnect automatically."
 if request.method=="POST":
  supplied=request.form.get("csrf_token","")
  if not supplied or not hmac.compare_digest(supplied,token):
   error="This page has expired. Refresh it and try again."
  elif not lookup_terminal:
   terminal_id=str(request.form.get("terminal_id") or "").strip()
   terminal_password=str(request.form.get("terminal_password") or "")
   matches=[row for row in terminal_assignment_rows()
            if terminal_id==str(row.get("serial_lookup_id") or "").strip()]
   if not terminal_id or not terminal_password:
    error="Enter the terminal ID and password supplied for this polling station."
   elif not matches:
    error="Terminal ID or password is incorrect."
   elif len(matches)!=1:
    error="This Serial Lookup ID is duplicated in county_main.csv and cannot identify one polling station. Ask the administrator to correct the assignments."
   else:
    row=matches[0]
    expected_password=str(row.get("serial_lookup_password") or "")
    if not expected_password:
     error="This station has no Serial Lookup password in county_main.csv."
    elif not hmac.compare_digest(terminal_password,expected_password):
     error="Terminal ID or password is incorrect."
    else:
     lease_token=secrets.token_urlsafe(32)
     lookup_terminal=serial_lookup_terminal_record(row,terminal_id,lease_token)
     try:
      init_serial_lookup_db()
      with serial_lookup_db() as conn:
       with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",("serial-lookup:"+terminal_id,))
        cur.execute("""SELECT device_token_hash,last_seen FROM serial_lookup_terminal_sessions
          WHERE terminal_id=%s FOR UPDATE""",(terminal_id,))
        existing=cur.fetchone()
        same_device=bool(existing and hmac.compare_digest(
          str(existing.get("device_token_hash") or ""),
          serial_lookup_device_hash(device_token)))
        active_other=False
        if existing and not same_device:
         cur.execute("""SELECT 1 FROM serial_lookup_terminal_sessions
           WHERE terminal_id=%s
             AND last_seen>=NOW()-(%s*INTERVAL '1 second')""",
           (terminal_id,SERIAL_LOOKUP_TAKEOVER_GRACE_SECONDS))
         active_other=bool(cur.fetchone())
        already_active=active_other
        if not already_active:
         cur.execute("""INSERT INTO serial_lookup_terminal_sessions
           (terminal_id,session_token,device_token_hash,polling_station,stream,started_at,last_seen)
           VALUES(%s,%s,%s,%s,%s,NOW(),NOW())
           ON CONFLICT(terminal_id) DO UPDATE SET session_token=EXCLUDED.session_token,
             device_token_hash=EXCLUDED.device_token_hash,
             polling_station=EXCLUDED.polling_station,stream=EXCLUDED.stream,
             started_at=NOW(),last_seen=NOW()""",
           (terminal_id,lease_token,serial_lookup_device_hash(device_token),
            lookup_terminal["polling_station"],lookup_terminal["stream"]))
       if already_active:conn.rollback()
       else:conn.commit()
      if already_active:
       lookup_terminal=None
       wait_minutes=max(1,(SERIAL_LOOKUP_TAKEOVER_GRACE_SECONDS+59)//60)
       error=f"Login blocked: this Serial Lookup ID is already active on another terminal. Log out there or wait {wait_minutes} minutes after it goes offline."
      else:
       session["serial_lookup_terminal"]=lookup_terminal
       session.modified=True
       response=redirect(url_for("id_serial_lookup"),code=303)
       response.set_cookie(SERIAL_LOOKUP_DEVICE_COOKIE,device_token,max_age=60*60*24*30,
                           secure=True,httponly=True,samesite="Lax")
       return response
     except Exception as exc:
      app.logger.exception("Serial Lookup terminal lease could not be reserved")
      lookup_terminal=None
      error="The lookup terminal could not sign in right now. Please try again in a moment."
  else:
   national_id=clean_national_id(request.form.get("national_id"))
   if not re.fullmatch(r"\d{7,8}",national_id):
    error="Enter a valid 7- or 8-digit National ID number."
   else:
    try:
     row=lookup_member(national_id)
     if row:
      member=member_view(row)
      serial_no=str(member.get("serial_no") or "").strip()
      full_name=str(member.get("full_name") or "").strip()
      polling_station=str(member.get("polling_station_label") or member.get("polling_station_key") or "").strip()
      assigned_station=str(lookup_terminal.get("polling_station") or "").strip()
      if station_key(polling_station)!=station_key(assigned_station):
       serial_no=None;full_name=None
       error=("This voter is registered at " + (polling_station or "another polling station") +
              ". This lookup terminal is restricted to " + assigned_station + ".")
     if not row:
      error="We couldn’t find a voter with that National ID. Check the number and try again."
     elif not serial_no and not error:
      error="This voter record does not have a serial number."
     elif serial_no and not error:
      voted=serial_lookup_voted_status(national_id)
      if voted:
       serial_no=None;full_name=None;polling_station=None
       error=serial_lookup_voted_message(national_id,voted)
    except Exception as exc:
     app.logger.exception("Standalone ID-to-serial lookup failed")
     serial_no=None;full_name=None;polling_station=None
     error="We couldn’t complete the lookup right now. Please try again in a moment."
 response=make_response(render_template("admin_id_serial_lookup.html",csrf_token=token,
                        national_id=national_id,serial_no=serial_no,full_name=full_name,
                        polling_station=polling_station,error=error,lookup_terminal=lookup_terminal))
 response.headers["Cache-Control"]="no-store, no-cache, must-revalidate, private"
 response.headers["Pragma"]="no-cache"
 response.headers["X-Robots-Tag"]="noindex, nofollow"
 response.set_cookie(SERIAL_LOOKUP_DEVICE_COOKIE,device_token,max_age=60*60*24*30,
                     secure=True,httponly=True,samesite="Lax")
 return response

@app.post("/api/id-serial-lookup/keepalive")
def id_serial_lookup_keepalive():
 terminal=session.get("serial_lookup_terminal")
 if not terminal:return jsonify({"ok":False,"error":"Serial Lookup login required."}),401
 supplied=str((request.get_json(silent=True) or {}).get("csrf_token") or "")
 expected=str(session.get("serial_lookup_csrf") or "")
 if not supplied or not expected or not hmac.compare_digest(supplied,expected):
  return jsonify({"ok":False,"error":"Security token expired."}),403
 try:
  current=serial_lookup_lease_is_current(terminal,renew=True)
 except Exception as exc:
  app.logger.warning("Serial Lookup keepalive temporarily unavailable: %s",exc)
  return jsonify({"ok":False,"error":"The lookup-terminal session database is temporarily unavailable."}),503
 if not current:
  session.pop("serial_lookup_terminal",None)
  return jsonify({"ok":False,"error":"This Serial Lookup login is no longer active."}),409
 return jsonify({"ok":True})

@app.route("/voter-polling-center-lookup",methods=["GET","POST"])
def voter_polling_center_lookup():
 """Independent ID lookup showing only voter name and polling centre."""
 token=session.get("polling_center_lookup_csrf")
 if not token:
  token=secrets.token_urlsafe(32);session["polling_center_lookup_csrf"]=token
 national_id="";full_name=None;polling_center=None;error=None
 if request.method=="POST":
  supplied=str(request.form.get("csrf_token") or "")
  if not supplied or not hmac.compare_digest(supplied,token):
   error="Security token expired. Reload the page and try again."
  else:
   national_id=clean_national_id(request.form.get("national_id"))
   if not re.fullmatch(r"\d{7,8}",national_id):
    error="Enter a valid 7- or 8-digit National ID number."
   else:
    try:
     row=lookup_member(national_id)
     if not row:
      error="No voter record was found for that National ID."
     else:
      member=member_view(row)
      full_name=str(member.get("full_name") or "").strip()
      polling_center=str(member.get("polling_station_label") or member.get("polling_station_key") or "").strip()
      if not polling_center:error="This voter record does not have a polling centre assigned."
    except Exception:
     app.logger.exception("Independent voter polling-centre lookup failed")
     error="The voters register is temporarily unavailable. Please try again."
 response=make_response(render_template("voter_polling_center_lookup.html",csrf_token=token,
  national_id=national_id,full_name=full_name,polling_center=polling_center,error=error))
 response.headers["Cache-Control"]="no-store, no-cache, must-revalidate, private"
 response.headers["Pragma"]="no-cache";response.headers["X-Robots-Tag"]="noindex, nofollow"
 return response

@app.get("/admin/terminal-assignments")
@app.get("/admin/data-files/terminal-assignments")
def admin_terminal_assignments():
 if not repository_admin_logged_in():return redirect(url_for("repository_admin_login",next=request.full_path))
 filters=_register_filters()
 try:
  options=_register_hierarchy_options(filters)
  assignments=filtered_terminal_assignments(filters) if any(filters.values()) else []
  return render_template("admin_terminal_assignments.html",assignments=assignments,filters=filters,options=options,total=len(assignments),error=None)
 except Exception as exc:
  app.logger.exception("Terminal assignments could not be loaded")
  options={"counties":[],"constituencies":[],"wards":[],"stations":[]}
  return render_template("admin_terminal_assignments.html",assignments=[],filters=filters,options=options,total=0,error="Terminal assignments could not be loaded: "+str(exc)),502


@app.get("/terminal-credentials-lookup")
def terminal_credentials_lookup():
 """Administrator-protected area credential lookup."""
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.full_path))
 filters=_register_filters()
 selected={key:value for key,value in filters.items() if value}
 complete=bool(filters.get("county"))
 assignments=[]
 error=None
 token=session.get("terminal_credentials_csrf")
 if not token:
  token=secrets.token_urlsafe(32);session["terminal_credentials_csrf"]=token
 try:
  options=_register_hierarchy_options(filters)
  if complete:
   assignments=filtered_terminal_assignments(selected)
 except Exception as exc:
  app.logger.exception("Standalone terminal credential lookup failed")
  options={"counties":[],"constituencies":[],"wards":[],"stations":[]}
  error="Terminal assignments could not be loaded: "+str(exc)
 response=make_response(render_template(
  "terminal_credentials_lookup.html",assignments=assignments,filters=filters,
  options=options,total=len(assignments),complete=complete,error=error,csrf_token=token
 ))
 response.headers["Cache-Control"]="no-store, no-cache, must-revalidate, private"
 response.headers["Pragma"]="no-cache"
 response.headers["X-Robots-Tag"]="noindex, nofollow"
 return response

def terminal_credentials_pdf(assignments,filters):
 """Create the branded PDF used for both printing and email."""
 output=BytesIO();page_width,page_height=landscape(A4);styles=getSampleStyleSheet()
 area=next((str(filters.get(key) or "").strip() for key in
            ("polling_station","ward","constituency","county") if filters.get(key)),"Selected Area")
 title_style=ParagraphStyle("CredentialTitle",parent=styles["Title"],fontName="Helvetica-Bold",
                            fontSize=16,leading=19,alignment=TA_CENTER,spaceAfter=4)
 info_style=ParagraphStyle("CredentialInfo",parent=styles["BodyText"],fontSize=8,leading=10,
                           alignment=TA_CENTER,spaceAfter=7)
 cell_style=ParagraphStyle("CredentialCell",parent=styles["BodyText"],fontName="Helvetica",
                           fontSize=6.3,leading=7.4)
 secret_style=ParagraphStyle("CredentialSecret",parent=cell_style,fontName="Courier-Bold",fontSize=6.4)
 header_style=ParagraphStyle("CredentialHeader",parent=cell_style,fontName="Helvetica-Bold",
                             textColor=colors.white,alignment=TA_CENTER)
 header_path=odm_report_emblem_path()
 def page_header_footer(canvas,doc):
  canvas.saveState()
  if os.path.isfile(header_path):
   try:canvas.drawImage(header_path,(page_width-190*mm)/2,page_height-29*mm,width=190*mm,height=31*mm,preserveAspectRatio=True,mask="auto")
   except Exception:pass
  canvas.setFont("Helvetica",7);canvas.setFillColor(colors.HexColor("#555555"))
  canvas.drawString(10*mm,7*mm,"Restricted ODM Polling-Station Terminal Credentials")
  canvas.drawRightString(page_width-10*mm,7*mm,f"Page {doc.page}")
  canvas.restoreState()
 doc=SimpleDocTemplate(output,pagesize=landscape(A4),rightMargin=7*mm,leftMargin=7*mm,
                       topMargin=34*mm,bottomMargin=11*mm,
                       title=f"Polling-Station Terminal Credentials - {area}")
 story=[Paragraph("POLLING-STATION TERMINAL CREDENTIALS",title_style),
        Paragraph(f"Selected area: {escape(area)} &nbsp;&nbsp; | &nbsp;&nbsp; Streams: {len(assignments):,} &nbsp;&nbsp; | &nbsp;&nbsp; Generated: {kenya_now().strftime('%d %B %Y %H:%M EAT')}",info_style)]
 headings=("Polling station","Stream","Entrance verification ID","Entrance password",
           "Voting ID","Voting password","ID-to-Serial lookup ID","ID-to-Serial lookup password")
 data=[[Paragraph(value,header_style) for value in headings]]
 for row in assignments:
  values=(row.get("polling_station"),row.get("stream"),row.get("entrance_id"),row.get("entrance_password"),
          row.get("voting_id"),row.get("voting_password"),row.get("serial_lookup_id"),row.get("serial_lookup_password"))
  data.append([Paragraph(escape(str(value or "")),cell_style if index<2 else secret_style)
               for index,value in enumerate(values)])
 table=Table(data,colWidths=[43*mm,38*mm,31*mm,31*mm,29*mm,29*mm,34*mm,34*mm],repeatRows=1,hAlign="CENTER")
 table.setStyle(TableStyle([
  ("BACKGROUND",(0,0),(-1,0),colors.HexColor("#ef7d00")),("TEXTCOLOR",(0,0),(-1,0),colors.white),
  ("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#999999")),("VALIGN",(0,0),(-1,-1),"MIDDLE"),
  ("LEFTPADDING",(0,0),(-1,-1),2),("RIGHTPADDING",(0,0),(-1,-1),2),
  ("TOPPADDING",(0,0),(-1,-1),3),("BOTTOMPADDING",(0,0),(-1,-1),3),
  ("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f5f7fa")]),
  ("BACKGROUND",(6,1),(7,-1),colors.HexColor("#fff8e8"))]))
 story.append(table);doc.build(story,onFirstPage=page_header_footer,onLaterPages=page_header_footer)
 return output.getvalue(),area

@app.get("/terminal-credentials-lookup.pdf")
def terminal_credentials_lookup_pdf():
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.full_path))
 filters=_register_filters();selected={key:value for key,value in filters.items() if value}
 if not filters.get("county"):return Response("Select at least a county before creating the PDF.",status=400,mimetype="text/plain")
 try:
  assignments=filtered_terminal_assignments(selected)
  if not assignments:return Response("No terminal credentials matched the selected filters.",status=404,mimetype="text/plain")
  pdf_data,area=terminal_credentials_pdf(assignments,filters)
  safe_area=re.sub(r"[^A-Za-z0-9_-]+","_",area).strip("_") or "Selected_Area"
  return send_file(BytesIO(pdf_data),mimetype="application/pdf",as_attachment=False,
                   download_name=f"Terminal_Credentials_{safe_area}.pdf",max_age=0)
 except Exception as exc:
  app.logger.exception("Terminal credentials PDF generation failed")
  return Response("The terminal credentials PDF could not be generated.",status=502,mimetype="text/plain")

@app.get("/terminal-credentials-lookup.csv")
def terminal_credentials_lookup_csv():
 """Download exactly the filtered terminal credential assignments as CSV."""
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.full_path))
 filters=_register_filters();selected={key:value for key,value in filters.items() if value}
 if not filters.get("county"):
  return Response("Select at least a county before downloading the CSV.",status=400,mimetype="text/plain")
 try:
  assignments=filtered_terminal_assignments(selected)
  if not assignments:return Response("No terminal credentials matched the selected filters.",status=404,mimetype="text/plain")
  columns=("county","constituency","ward","polling_station","stream","entrance_id",
           "entrance_password","voting_id","voting_password","serial_lookup_id","serial_lookup_password")
  output=StringIO(newline="");writer=csv.DictWriter(output,fieldnames=columns);writer.writeheader()
  for row in assignments:writer.writerow({key:row.get(key,"") for key in columns})
  area=next((filters[key] for key in ("polling_station","ward","constituency","county") if filters[key]),"Selected_Area")
  safe_area=re.sub(r"[^A-Za-z0-9_-]+","_",area).strip("_") or "Selected_Area"
  return Response("\ufeff"+output.getvalue(),mimetype="text/csv; charset=utf-8",headers={
   "Content-Disposition":f'attachment; filename="Terminal_Credentials_{safe_area}.csv"',
   "Cache-Control":"no-store, no-cache, must-revalidate, private",
   "X-Robots-Tag":"noindex, nofollow"})
 except Exception:
  app.logger.exception("Terminal credentials CSV generation failed")
  return Response("The terminal credentials CSV could not be generated.",status=502,mimetype="text/plain")

@app.post("/api/terminal-credentials/email")
def email_terminal_credentials():
 """Email the selected county/constituency/ward/station credentials as PDF."""
 if not repository_admin_logged_in():
  return jsonify({"ok":False,"error":"Administrator login required."}),403
 data=request.get_json(silent=True) or {}
 supplied=str(data.get("csrf_token") or "")
 expected=str(session.get("terminal_credentials_csrf") or "")
 if not supplied or not expected or not hmac.compare_digest(supplied,expected):
  return jsonify({"ok":False,"error":"Security token expired. Reload the page and try again."}),403
 recipient=str(data.get("email") or "").strip()
 if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",recipient):
  return jsonify({"ok":False,"error":"Enter a valid recipient email address."}),400
 filters={key:str(data.get(key) or "").strip() for key in ("county","constituency","ward","polling_station")}
 selected={key:value for key,value in filters.items() if value}
 if not filters["county"]:
  return jsonify({"ok":False,"error":"Select at least a county before emailing credentials."}),400
 if not SMTP_HOST or not SMTP_FROM_EMAIL:
  return jsonify({"ok":False,"error":"Email is not configured. Set SMTP_HOST and SMTP_FROM_EMAIL on Render."}),503
 try:
  assignments=filtered_terminal_assignments(selected)
  if not assignments:
   return jsonify({"ok":False,"error":"No terminal credentials were found for the selected filters."}),404
  pdf_data,area=terminal_credentials_pdf(assignments,filters)
  safe_area=re.sub(r"[^A-Za-z0-9_-]+","_",area).strip("_") or "Selected_Area"
  msg=EmailMessage();msg["From"]=f"{SMTP_FROM_NAME} <{SMTP_FROM_EMAIL}>";msg["To"]=recipient
  msg["Subject"]=f"Polling-Station Terminal Credentials - {area}"
  msg.set_content(f"Attached is the branded PDF containing {len(assignments):,} polling-station stream credential assignments for {area}. Protect this restricted information from unauthorized access.")
  msg.add_attachment(pdf_data,maintype="application",subtype="pdf",
                     filename=f"Terminal_Credentials_{safe_area}.pdf")
  smtp_cls=smtplib.SMTP_SSL if SMTP_USE_SSL else smtplib.SMTP
  with smtp_cls(SMTP_HOST,SMTP_PORT,timeout=25) as server:
   if not SMTP_USE_SSL and SMTP_USE_TLS:server.starttls()
   if SMTP_USERNAME:server.login(SMTP_USERNAME,SMTP_PASSWORD)
   server.send_message(msg)
 except smtplib.SMTPAuthenticationError:
  return jsonify({"ok":False,"error":"SMTP authentication failed. Check the configured email username and app password."}),502
 except Exception as exc:
  app.logger.exception("Filtered terminal credentials email failed")
  return jsonify({"ok":False,"error":"The credentials email could not be sent. Check the Render SMTP settings and try again."}),502
 return jsonify({"ok":True,"message":f"{len(assignments):,} credential assignments emailed successfully to {recipient}."})

@app.get("/admin/voters-register.csv")
def download_voters_register_csv():
 if not repository_admin_logged_in(): return redirect(url_for("repository_admin_login",next=request.full_path))
 filters=_register_filters()
 try:
  columns=["member_id","full_name","phone_no","membership_type","county","constituency","ward","polling_station","voting_status"]
  members,_=combined_voters_register(filters);attach_voting_status(members);output=StringIO(newline="");writer=csv.DictWriter(output,fieldnames=columns);writer.writeheader()
  for member in members:writer.writerow({key:member.get(key,"") for key in columns})
  return Response("\ufeff"+output.getvalue(),mimetype="text/csv; charset=utf-8",headers={"Content-Disposition":f'attachment; filename="{_safe_register_filename(filters,"csv")}"',"Cache-Control":"no-store"})
 except Exception as exc: return Response(f"Unable to generate voters register: {exc}",status=502,mimetype="text/plain")

@app.get("/admin/voters-register.pdf")
def download_voters_register_pdf():
 if not repository_admin_logged_in(): return redirect(url_for("repository_admin_login",next=request.full_path))
 filters=_register_filters()
 try:
  members,_=combined_voters_register(filters)
  if len(members)>5000:
   return Response("Select a ward or polling station containing no more than 5,000 voters before generating a printable PDF. Use CSV download for larger areas.",status=400,mimetype="text/plain")
  attach_voting_status(members);pdf=_register_pdf(members,filters)
  return send_file(BytesIO(pdf),mimetype="application/pdf",as_attachment=True,download_name=_safe_register_filename(filters,"pdf"),max_age=0)
 except Exception as exc: return Response(f"Unable to generate voters register: {exc}",status=502,mimetype="text/plain")

WINNER_TABS = {
 "governor": ("Gubernatorial Winners", 1), "senator": ("Senatorial Winners", 1),
 "woman_rep": ("Woman Representative Winners", 1), "mna": ("MNA Winners", 2), "mca": ("MCA Winners", 3),
}
WINNER_GEOGRAPHY = ("county", "constituency", "ward", "poll_station", "stream")


def winner_area_inventory(depth, county_filter):
 hierarchy = _hierarchy_cache()
 areas, aliases = {}, {}
 def visit(path, rows, level):
  for row in rows:
   label = row["label"]
   if level == 0 and county_filter and county_filter not in (station_key(label), station_key(row["name"])):
    continue
   current = (*path, row)
   key = tuple(station_key(item["label"]) for item in current)
   if len(current) == depth:
    areas[key] = {"label": " / ".join(item["label"] for item in current),
                  "candidates": {}, "expected": 0, "reported": set(), "unknown_votes": False}
   for field in ("label", "name"):
    aliases[(key[:-1], station_key(row[field]))] = key[-1]
   if level+1 < depth:
    branch = ("constituencies", "wards")[level]
    visit(current, hierarchy[branch].get(norm_key(row["name"]), []), level+1)
 visit((), hierarchy["counties"], 0)
 # Use the geography release shipped with the results dashboard.
 with open(os.path.join(os.path.dirname(__file__),"dashboard_expected_stream_counts.json"),encoding="utf-8") as source:
  for county,constituency,ward,count in json.load(source):
   values=(county,constituency,ward)
   if sum(bool(value) for value in values)!=depth:
    continue
   geo=dict(zip(WINNER_GEOGRAPHY,values))
   area=areas.get(winner_area_key(geo,aliases,depth))
   if area is not None:
    area["expected"]=count
 return areas, aliases


def winner_area_key(row, aliases, depth):
 key = ()
 for field in WINNER_GEOGRAPHY[:depth]:
  key += (aliases.get((key, station_key(row.get(field))), station_key(row.get(field))),)
 return key


def classify_winner_area(area):
 candidates = sorted(area["candidates"].values(), key=lambda c: (-c["votes"], c["full_name"].casefold()))
 if not candidates:
  return "No Candidate", None
 if area["unknown_votes"]:
  return "Review ballot and tally", None
 if len(candidates) == 1:
  return "Unopposed", candidates[0]
 if not area["reported"]:
  return "Awaiting submitted returns", None
 if not candidates[0]["votes"]:
  return "No votes recorded", None
 if candidates[0]["votes"] == candidates[1]["votes"]:
  return "Tie", None
 if not area["expected"] or len(area["reported"])<area["expected"]:
  return "Provisional winner", candidates[0]
 return "Winner", candidates[0]


def area_winners(election, county, party):
 if not CANDIDATE_PORTAL_BASE_URL or not CANDIDATE_ELIGIBILITY_TOKEN or not DATABASE_URL:
  raise RuntimeError("Set up the candidate portal connection and central results database first.")
 depth = WINNER_TABS[election][1]
 areas, aliases = winner_area_inventory(depth, station_key(county))
 response = requests.get(f"{CANDIDATE_PORTAL_BASE_URL}/api/internal/winner-candidates",
  params={"party_code":party,"position":election},
  headers={"Authorization":"Bearer "+CANDIDATE_ELIGIBILITY_TOKEN}, timeout=(4,15))
 response.raise_for_status()
 payload = response.json()
 if payload.get("party_code") != party or payload.get("position") != election:
  raise RuntimeError("Candidate registration returned another contest.")
 for candidate in payload["results"]:
  area = areas.get(winner_area_key(candidate, aliases, depth))
  if area is not None:
   area["candidates"][candidate["candidate_id"]] = {**candidate, "votes":0}
 snapshot = _persistent_dashboard_snapshot(election)
 if snapshot is None:
  raise RuntimeError("The central results snapshot is unavailable.")
 rows, sessions = snapshot
 streams = {}
 for raw in rows:
  row = dict(raw)
  cid = row.get("candidate_id")
  if not cid or cid=="__SKIP__":
   continue
  key = winner_area_key(row,aliases,5)
  streams.setdefault(key,[]).append(row)
 session_date = None
 for raw in sessions:
  row = dict(raw)
  if not row.get("closed_at"):
   continue
  key = winner_area_key(row,aliases,5)
  area = areas.get(key[:depth])
  if area is None or not key[-1] or key in area["reported"]:
   continue
  all_votes = streams.get(key,[])
  votes = [vote for vote in all_votes if party_candidate_id_matches(vote["candidate_id"],party)]
  if (all_votes and not votes) or (not all_votes and party!="ODM"):
   continue
  area["reported"].add(key)
  date = str(row.get("session_date") or "")
  if date:
   session_date = max(session_date or date,date)
  for vote in votes:
   candidate = area["candidates"].get(vote["candidate_id"])
   if candidate is not None:
    candidate["votes"] += int(vote["n"] or 0)
   elif vote["n"]:
    area["unknown_votes"] = True
 results = []
 for key, area in sorted(areas.items()):
  status, winner = classify_winner_area(area)
  results.append(dict(key=key,area=area["label"],status=status,winner=winner,
                      reported=len(area["reported"]),expected=area["expected"]))
 return session_date, results


def winner_selection(values):
 election = values.get("position", "governor")
 if election not in WINNER_TABS:
  abort(400)
 county = str(values.get("county") or "").strip() if election in ("mna","mca") else ""
 if county and not any(station_key(county) in (station_key(c["name"]),station_key(c["label"]))
                       for c in _hierarchy_cache()["counties"]):
  abort(400)
 return election, county


def winner_table_row(row):
 winner = row["winner"]
 return (row["area"], winner["full_name"] if winner else "",
         str(winner["votes"]) if row["status"] in ("Winner","Provisional winner") else "",
         f'{row["reported"]} / {row["expected"]}', row["status"])


def winner_selection_digest(party,election,county,date,winners):
 return hashlib.sha256(json.dumps([party,election,county,date,winners],sort_keys=True).encode()).hexdigest()


@app.get("/admin/contest-winners")
def admin_contest_winners():
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.full_path))
 election,county = winner_selection(request.args)
 party = active_report_party_code()
 try:
  date, rows = area_winners(election,county,party)
 except Exception:
  app.logger.exception("Contest winners unavailable")
  return Response("The winners report is temporarily unavailable. Check the candidate portal and central results connection, then retry.",status=503)
 title = f"{party} {WINNER_TABS[election][0]}"
 if request.args.get("format") == "pdf":
  output = BytesIO()
  styles = getSampleStyleSheet()
  data = [["Electoral area","Winner","Votes","Submitted / total streams","Status"]]
  data += [[Paragraph(escape(value),styles["BodyText"]) for value in winner_table_row(row)] for row in rows]
  table = Table(data,colWidths=[235,190,60,100,150],repeatRows=1)
  table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#ffe8ce")),
    ("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f3f5f8")]),
    ("VALIGN",(0,0),(-1,-1),"TOP")]))
  SimpleDocTemplate(output,pagesize=landscape(A4),leftMargin=35,rightMargin=35,title=title).build([
   Paragraph(escape(title),styles["Title"]),
   Paragraph(escape(f"{county or 'All areas'} · {date or 'No certified polling date'}"),styles["BodyText"]),
   Spacer(1,10),table])
  return send_file(BytesIO(output.getvalue()),mimetype="application/pdf",as_attachment=True,
                   download_name=f"{party}_{election}_winners.pdf",max_age=0)
 return render_template("admin_contest_winners.html", title=title, tabs=WINNER_TABS,
  election=election,county=county,counties=_hierarchy_cache()["counties"],date=date,
  rows=[winner_table_row(row) for row in rows], token=session.setdefault("contest_winners_csrf",secrets.token_urlsafe(32)),
  winner_count=sum(row["status"] in ("Winner","Unopposed") for row in rows),
  digest=winner_selection_digest(party,election,county,date,[row for row in rows if row["status"] in ("Winner","Unopposed")])),200,{"Cache-Control":"private, no-store"}


@app.post("/admin/contest-winners/email")
def email_contest_winners():
 if not repository_admin_logged_in():
  abort(403)
 data = request.get_json(silent=True)
 token = session.get("contest_winners_csrf","")
 if not isinstance(data,dict) or not token or not hmac.compare_digest(token.encode(),str(data.get("token") or "").encode()):
  abort(403)
 election,county = winner_selection(data)
 party = active_report_party_code()
 if not SMTP_HOST or not SMTP_FROM_EMAIL:
  return jsonify(ok=False,error="Configure the mail server before emailing winners."),503
 try:
  date,rows = area_winners(election,county,party)
  winners = [row for row in rows if row["status"] in ("Winner","Unopposed")]
  offset = data.get("offset",0)
  if type(offset) is not int or offset < 0:
   return jsonify(ok=False,error="Invalid delivery position."),400
  # Bind each batch to the reviewed results so a mid-send update requires review again.
  digest = winner_selection_digest(party,election,county,date,winners)
  if data.get("digest") != digest:
   return jsonify(ok=False,error="The winners list changed. Refresh and review it before sending again."),409
  sent = missing = already = failed = 0
  with repository_db() as conn:
   smtp_class = smtplib.SMTP_SSL if SMTP_USE_SSL else smtplib.SMTP
   with smtp_class(SMTP_HOST,SMTP_PORT,timeout=12) as mail:
    if SMTP_USE_TLS and not SMTP_USE_SSL:
     mail.starttls()
    if SMTP_USERNAME:
     mail.login(SMTP_USERNAME,SMTP_PASSWORD)
    for row in winners[offset:offset+10]:
     winner = row["winner"]
     email = str(winner.get("email") or "").strip()
     if not re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+",email,flags=re.ASCII):
      missing += 1
      continue
     key = hashlib.sha256(json.dumps([party,election,date,row["key"],winner["candidate_id"],row["status"],winner["votes"]]).encode()).hexdigest()
     address = hashlib.sha256(email.casefold().encode()).hexdigest()
     conn.execute("SELECT pg_advisory_xact_lock(%s)",(int.from_bytes(bytes.fromhex(key)[:8],"big",signed=True),))
     previous = conn.execute("""SELECT sent FROM simulation_opening_email_deliveries
       WHERE opening_key=%s AND recipient_hash=%s""",("winner:"+key,address)).fetchone()
     if previous and previous["sent"]:
      already += 1
      conn.commit()
      continue
     msg = EmailMessage()
     msg["From"] = f"{SMTP_FROM_NAME} <{SMTP_FROM_EMAIL}>"
     msg["To"] = email
     msg["Subject"] = f"Congratulations on your {party} nomination result"
     reason = "were listed as unopposed" if row["status"] == "Unopposed" else "placed first in the certified tally"
     msg.set_content(f"Dear {winner['full_name']},\n\nCongratulations. You {reason} for {WINNER_TABS[election][0].removesuffix(' Winners')} in {row['area']}.\n\nTraining and simulation only.")
     try:
      accepted = not mail.send_message(msg)
     except (smtplib.SMTPRecipientsRefused,smtplib.SMTPDataError):
      accepted = False
     if accepted:
      conn.execute("""INSERT INTO simulation_opening_email_deliveries(opening_key,recipient_hash,sent)
       VALUES(%s,%s,TRUE) ON CONFLICT(opening_key,recipient_hash) DO UPDATE SET sent=TRUE""",("winner:"+key,address))
      sent += 1
     else:
      failed += 1
     conn.commit()
  return jsonify(ok=True,sent=sent,already=already,missing=missing,failed=failed,
                 next_offset=offset+10 if offset+10<len(winners) else None,digest=digest)
 except Exception:
  app.logger.exception("Winner email delivery interrupted")
  return jsonify(ok=False,error="Winner email delivery was interrupted. Retry to send any outstanding messages."),503


@app.get("/admin/winners-runners-up")
def admin_winners_runners_up():
 if not repository_admin_logged_in(): return redirect(url_for("repository_admin_login",next=request.full_path))
 filters={key:(request.args.get(key) or "").strip() for key in ("mna_county","mca_county")}
 counties=_hierarchy_cache()["counties"]
 try:
  sections=winners_and_runners_up_report(filters)
  return render_template("admin_winners_runners_up.html",sections=sections,filters=filters,counties=counties,error=None,generated_at=kenya_now().strftime("%d %B %Y, %H:%M"))
 except Exception as exc:
  app.logger.exception("Unable to generate winners and runners-up report")
  return render_template("admin_winners_runners_up.html",sections=[],filters=filters,counties=counties,error=str(exc),generated_at=kenya_now().strftime("%d %B %Y, %H:%M")),502

@app.get("/admin/winners-runners-up.csv")
def download_winners_runners_up_csv():
 if not repository_admin_logged_in(): return redirect(url_for("repository_admin_login",next=request.full_path))
 filters={key:(request.args.get(key) or "").strip() for key in ("mna_county","mca_county")}
 try:
  output=StringIO(newline=""); columns=["category","elective_area","position","candidate_id","candidate_name","votes","vote_share_percent","total_valid_votes"]
  writer=csv.DictWriter(output,fieldnames=columns);writer.writeheader()
  for section in winners_and_runners_up_report(filters):
   for contest in section["contests"]:
    for leader in contest["leaders"]:
     writer.writerow({"category":section["title"],"elective_area":contest["area_label"],"position":leader["result"],"candidate_id":leader["candidate_id"],"candidate_name":leader["name"],"votes":leader["votes"],"vote_share_percent":f'{leader["share"]:.2f}',"total_valid_votes":contest["total_votes"]})
  return Response("\ufeff"+output.getvalue(),mimetype="text/csv; charset=utf-8",headers={"Content-Disposition":'attachment; filename="Winners_and_Runners_Up.csv"',"Cache-Control":"no-store"})
 except Exception as exc: return Response(f"Unable to generate winners report: {exc}",status=502,mimetype="text/plain")

@app.post("/report-repository/admin-logout")
def repository_admin_logout():
 session.pop("repository_admin",None)
 return redirect(url_for("report_repository"))

@app.get("/report-repository")
def report_repository():
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.full_path))
 order=[('governor','Gubernatorial Reports'),('senator','Senatorial Reports'),('woman_rep','Women Rep Reports'),('mna','MNA Reports'),('mca','MCA Reports')]
 party_code=requested_report_party();counts={}; error=''
 if not DATABASE_URL:
  error='Central repository requires DATABASE_URL (shared PostgreSQL).'
 else:
  try:
   counts=repository_counts(party_code=party_code)
  except Exception:
   app.logger.exception('Report repository summary could not be loaded')
   error='The report database is temporarily unavailable. The repository link is working; please retry shortly or check the Render database connection.'
 groups=[{'key':k,'title':title,'count':counts.get(k,0)} for k,title in order]
 total_reports=sum(g['count'] for g in groups)
 resp=app.make_response(render_template(
  'report_repository.html',groups=groups,total_reports=total_reports,error=error,party_code=party_code,
  is_admin=repository_admin_logged_in(),has_closed_stream=bool(closed_stream_cookie())
 ))
 resp.headers['Cache-Control']='private, max-age=15'
 return resp

def opening_repository_data(filters,page=1,per_page=50):
 """Return paginated opening certificates and cascading filter choices."""
 init_repository_db()
 party_code=requested_report_party(filters.get("party_code"))
 where=[];params=[]
 if party_code!="ALL":
  where.append("party_code=%s");params.append(party_code)
 for key in ("county","constituency","ward","poll_station","stream"):
  value=(filters.get(key) or "").strip()
  if value:
   where.append(f"{key}=%s");params.append(value)
 base=(" WHERE "+" AND ".join(where)) if where else ""
 offset=(page-1)*per_page
 choices={"counties":[],"constituencies":[],"wards":[],"stations":[],"streams":[]}
 specs=[("counties","county",()),("constituencies","constituency",("county",)),
        ("wards","ward",("county","constituency")),
        ("stations","poll_station",("county","constituency","ward")),
        ("streams","stream",("county","constituency","ward","poll_station"))]
 with repository_db() as conn:
  with conn.cursor() as cur:
   cur.execute(f"SELECT COUNT(*) AS n FROM simulation_opening_pdf_reports{base}",params)
   total=int(cur.fetchone()["n"] or 0)
   cur.execute(f"""SELECT id,party_code,session_date,county,constituency,ward,poll_station,stream,
                    opened_at,deposited_at,filename
                   FROM simulation_opening_pdf_reports{base}
                   ORDER BY deposited_at DESC,id DESC LIMIT %s OFFSET %s""",params+[per_page,offset])
   rows=cur.fetchall()
   for output,column,parents in specs:
    choice_where=[];choice_params=[]
    if party_code!="ALL":
     choice_where.append("party_code=%s");choice_params.append(party_code)
    for parent in parents:
     value=(filters.get(parent) or "").strip()
     if value:
      choice_where.append(f"{parent}=%s");choice_params.append(value)
    clause=(" WHERE "+" AND ".join(choice_where)+" AND ") if choice_where else " WHERE "
    cur.execute(f"SELECT DISTINCT {column} AS value FROM simulation_opening_pdf_reports{clause}COALESCE({column},'')<>'' ORDER BY {column}",choice_params)
    choices[output]=[item["value"] for item in cur.fetchall()]
 return rows,total,choices

@app.get("/opening-report-repository")
def opening_report_repository():
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.full_path))
 filters={key:(request.args.get(key) or "").strip() for key in ("county","constituency","ward","poll_station","stream")}
 filters["party_code"]=requested_report_party()
 try:page=max(1,int(request.args.get("page","1")))
 except Exception:page=1
 per_page=50;rows=[];total=0;pages=1;error=""
 choices={"counties":[],"constituencies":[],"wards":[],"stations":[],"streams":[]}
 if not DATABASE_URL:
  error="Central opening-report repository requires DATABASE_URL (shared PostgreSQL)."
 else:
  try:
   rows,total,choices=opening_repository_data(filters,page,per_page)
   pages=max(1,(total+per_page-1)//per_page)
   if page>pages:
    page=pages;rows,total,choices=opening_repository_data(filters,page,per_page)
  except Exception:
   app.logger.exception("Opening report repository could not be loaded")
   error="The opening report database is temporarily unavailable. Please retry shortly."
 response=app.make_response(render_template("opening_report_repository.html",rows=rows,total=total,
  page=page,pages=pages,per_page=per_page,filters=filters,error=error,is_admin=repository_admin_logged_in(),
  counties=choices["counties"],constituencies=choices["constituencies"],wards=choices["wards"],
  stations=choices["stations"],streams=choices["streams"]))
 response.headers["Cache-Control"]="private, max-age=10"
 return response

@app.get("/opening-report-repository/pdf/<int:report_id>")
def opening_repository_pdf(report_id):
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.full_path))
 if not DATABASE_URL:return Response("Repository unavailable",status=503)
 init_repository_db()
 with repository_db() as conn:
  with conn.cursor() as cur:
   cur.execute("SELECT filename,pdf_data FROM simulation_opening_pdf_reports WHERE id=%s",(report_id,));row=cur.fetchone()
 if not row:return Response("Opening report not found",status=404)
 data=bytes(row["pdf_data"])
 return Response(data,mimetype="application/pdf",headers={"Content-Disposition":f'inline; filename="{row["filename"]}"',"Content-Length":str(len(data)),"Cache-Control":"private, max-age=3600"})

@app.get("/opening-report-repository/download/<int:report_id>")
def opening_repository_download(report_id):
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.full_path))
 if not DATABASE_URL:return Response("Repository unavailable",status=503)
 init_repository_db()
 with repository_db() as conn:
  with conn.cursor() as cur:
   cur.execute("SELECT filename,pdf_data FROM simulation_opening_pdf_reports WHERE id=%s",(report_id,));row=cur.fetchone()
 if not row:return Response("Opening report not found",status=404)
 data=bytes(row["pdf_data"])
 return Response(data,mimetype="application/pdf",headers={"Content-Disposition":f'attachment; filename="{row["filename"]}"',"Content-Length":str(len(data)),"Cache-Control":"private, max-age=3600"})


def send_stored_repository_pdf(recipient,subject,body,filename,pdf_data):
 """Email an already archived PDF without regenerating the report."""
 if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",recipient):
  return jsonify({"ok":False,"error":"Enter a valid recipient email address."}),400
 if not SMTP_HOST or not SMTP_FROM_EMAIL:
  return jsonify({"ok":False,"error":"Email is not configured on the server. Set the SMTP environment variables in Render."}),503
 clean_subject=re.sub(r"[\r\n]+"," ",str(subject or "Voting Report"))
 safe_filename=os.path.basename(str(filename or "Voting_Report.pdf"))
 msg=EmailMessage()
 msg["Subject"]=clean_subject
 msg["From"]=f"{SMTP_FROM_NAME} <{SMTP_FROM_EMAIL}>"
 msg["To"]=recipient
 msg.set_content(str(body or "The requested voting report is attached.")+"\n\nTRAINING / SIMULATION ONLY — NOT OFFICIAL ELECTION RESULTS.")
 msg.add_attachment(bytes(pdf_data),maintype="application",subtype="pdf",filename=safe_filename)
 try:
  smtp_cls=smtplib.SMTP_SSL if SMTP_USE_SSL else smtplib.SMTP
  with smtp_cls(SMTP_HOST,SMTP_PORT,timeout=25) as server:
   if not SMTP_USE_SSL and SMTP_USE_TLS:
    server.ehlo();server.starttls();server.ehlo()
   if SMTP_USERNAME:server.login(SMTP_USERNAME,SMTP_PASSWORD)
   server.send_message(msg)
 except smtplib.SMTPAuthenticationError:
  app.logger.exception("Repository report email authentication failed")
  return jsonify({"ok":False,"error":"SMTP authentication failed. Check SMTP_USERNAME and SMTP_PASSWORD."}),502
 except smtplib.SMTPConnectError:
  app.logger.exception("Repository report email connection failed")
  return jsonify({"ok":False,"error":f"Could not connect to SMTP server {SMTP_HOST}:{SMTP_PORT}."}),502
 except (TimeoutError,OSError):
  app.logger.exception("Repository report email network failure")
  return jsonify({"ok":False,"error":"The email connection timed out or was blocked. Check the Render SMTP settings."}),502
 except smtplib.SMTPException as exc:
  app.logger.exception("Repository report SMTP failure")
  return jsonify({"ok":False,"error":f"The SMTP server rejected the message ({exc.__class__.__name__})."}),502
 except Exception as exc:
  app.logger.exception("Repository report email failed")
  return jsonify({"ok":False,"error":f"The report could not be emailed ({exc.__class__.__name__})."}),502
 return jsonify({"ok":True,"message":f"Report emailed successfully to {recipient}."})


@app.post("/opening-report-repository/email/<int:report_id>")
def opening_repository_email(report_id):
 if not repository_admin_logged_in():
  return jsonify({"ok":False,"error":"Administrator login is required to email repository reports."}),403
 recipient=str((request.get_json(silent=True) or {}).get("email") or "").strip()
 if not DATABASE_URL:return jsonify({"ok":False,"error":"Repository unavailable."}),503
 init_repository_db()
 with repository_db() as conn:
  with conn.cursor() as cur:
   cur.execute("""SELECT filename,pdf_data,party_code,county,constituency,ward,poll_station,stream
                  FROM simulation_opening_pdf_reports WHERE id=%s""",(report_id,))
   row=cur.fetchone()
 if not row:return jsonify({"ok":False,"error":"Opening report not found."}),404
 area=" / ".join(str(row.get(key) or "") for key in ("county","constituency","ward","poll_station","stream"))
 party=str(row.get("party_code") or "ODM")
 return send_stored_repository_pdf(recipient,f"{party} Voting Stream Opening Report - {area}",
  f"The archived {party} voting-stream opening report for {area} is attached.",row["filename"],row["pdf_data"])

@app.post("/opening-report-repository/delete/<int:report_id>")
def opening_repository_delete(report_id):
 if not repository_admin_logged_in():return Response("Administrator login required to delete opening reports.",status=403)
 if not DATABASE_URL:return Response("Repository unavailable",status=503)
 init_repository_db()
 with repository_db() as conn:
  with conn.cursor() as cur:cur.execute("DELETE FROM simulation_opening_pdf_reports WHERE id=%s",(report_id,))
  conn.commit()
 return redirect(url_for("opening_report_repository"))

@app.get("/report-repository/<election>")
def report_repository_category(election):
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.full_path))
 allowed={k:t for k,t,_ in ELECTIONS}
 if election not in allowed:return Response('Report category not found',status=404)
 if not DATABASE_URL:return Response('Repository unavailable',status=503)
 filters={k:(request.args.get(k,'') or '').strip() for k in ('county','constituency','ward','poll_station','stream')}
 filters['party_code']=requested_report_party()
 history=request.args.get('view')=='history'
 try: page=max(1,int(request.args.get('page','1')))
 except Exception: page=1
 per_page=50
 error=''; rows=[]; total=0; pages=1; filter_sets={'counties':[],'constituencies':[],'wards':[],'stations':[],'streams':[]}
 try:
  init_repository_db()
  rows,total=repository_category_rows(election,filters,page,per_page,history=history)
  pages=max(1,(total+per_page-1)//per_page)
  if page>pages:
   page=pages; rows,total=repository_category_rows(election,filters,page,per_page,history=history)
  filter_sets=repository_filter_sets(election,filters)
 except Exception:
  app.logger.exception('Report repository category could not be loaded: %s',election)
  error='The report database is temporarily unavailable. Please retry shortly or check the Render database connection.'
 report_tabs=[('governor','Gubernatorial'),('senator','Senatorial'),('woman_rep','Women Rep'),('mna','MNA'),('mca','MCA')]
 resp=app.make_response(render_template('report_repository_category.html',election=election,history=history,title=allowed[election]+' Reports',report_tabs=report_tabs,rows=rows,total=total,page=page,pages=pages,per_page=per_page,filters=filters,counties=filter_sets['counties'],constituencies=filter_sets['constituencies'],wards=filter_sets['wards'],stations=filter_sets['stations'],streams=filter_sets['streams'],is_admin=repository_admin_logged_in(),error=error))
 resp.headers['Cache-Control']='private, no-store'
 return resp

@app.post("/report-repository/delete/<int:report_id>")
def repository_delete(report_id):
 if not repository_admin_logged_in():
  return Response('Administrator login required to delete repository reports.',status=403)
 if not DATABASE_URL:return Response('Repository unavailable',status=503)
 init_repository_db()
 with repository_db() as conn:
  with conn.cursor() as cur:
   cur.execute('SELECT id,election,filename FROM simulation_pdf_reports WHERE id=%s AND NOT withdrawn',(report_id,)); r=cur.fetchone()
   if not r:return Response('Report not found',status=404)
   cur.execute("UPDATE simulation_pdf_reports SET withdrawn=TRUE,pdf_data=decode('', 'hex') WHERE id=%s",(report_id,))
  conn.commit()
 invalidate_repository_cache()
 election=(r.get('election') or '').strip()
 if election in {k for k,_,_ in ELECTIONS}:
  return redirect(url_for('report_repository_category',election=election))
 return redirect(url_for('report_repository'))

@app.get("/report-repository/pdf/<int:report_id>")
def repository_pdf(report_id):
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.full_path))
 if not DATABASE_URL:return Response('Repository unavailable',status=503)
 init_repository_db()
 with repository_db() as conn:
  with conn.cursor() as cur:
   cur.execute('SELECT filename,pdf_data FROM simulation_pdf_reports WHERE id=%s AND NOT withdrawn',(report_id,)); r=cur.fetchone()
 if not r:return Response('Report not found',status=404)
 data=bytes(r['pdf_data'])
 resp=Response(data,mimetype='application/pdf',headers={'Content-Disposition':f'inline; filename="{r["filename"]}"','Content-Length':str(len(data)),'Cache-Control':'private, max-age=3600'})
 return resp

@app.get("/report-repository/download/<int:report_id>")
def repository_download(report_id):
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.full_path))
 if not DATABASE_URL:return Response('Repository unavailable',status=503)
 init_repository_db()
 with repository_db() as conn:
  with conn.cursor() as cur:
   cur.execute('SELECT filename,pdf_data FROM simulation_pdf_reports WHERE id=%s AND NOT withdrawn',(report_id,)); r=cur.fetchone()
 if not r:return Response('Report not found',status=404)
 data=bytes(r['pdf_data'])
 resp=Response(data,mimetype='application/pdf',headers={'Content-Disposition':f'attachment; filename="{r["filename"]}"','Content-Length':str(len(data)),'Cache-Control':'private, max-age=3600'})
 return resp


@app.post("/report-repository/email/<int:report_id>")
def repository_email(report_id):
 if not repository_admin_logged_in():
  return jsonify({"ok":False,"error":"Administrator login is required to email repository reports."}),403
 recipient=str((request.get_json(silent=True) or {}).get("email") or "").strip()
 if not DATABASE_URL:return jsonify({"ok":False,"error":"Repository unavailable."}),503
 init_repository_db()
 with repository_db() as conn:
  with conn.cursor() as cur:
   cur.execute("""SELECT filename,pdf_data,party_code,election,election_title,county,constituency,ward,poll_station,stream
                  FROM simulation_pdf_reports WHERE id=%s AND NOT withdrawn""",(report_id,))
   row=cur.fetchone()
 if not row:return jsonify({"ok":False,"error":"Report not found."}),404
 area=" / ".join(str(row.get(key) or "") for key in ("county","constituency","ward","poll_station","stream"))
 title=str(row.get("election_title") or row.get("election") or "Voting").strip()
 party=str(row.get("party_code") or "ODM")
 return send_stored_repository_pdf(recipient,f"{party} {title} Tally Report - {area}",
  f"The archived {party} {title} tally report for {area} is attached.",row["filename"],row["pdf_data"])

def render_opening_report_pdf(row,position_rows):
 """Create a printable A4 opening certificate without browser-side HTML."""
 buffer=BytesIO()
 doc=SimpleDocTemplate(buffer,pagesize=A4,rightMargin=14*mm,leftMargin=14*mm,
                       topMargin=12*mm,bottomMargin=12*mm,
                       title="Voting Stream Opening Report")
 styles=getSampleStyleSheet()
 title_style=ParagraphStyle("OpeningTitle",parent=styles["Title"],fontSize=21,
                            leading=25,alignment=TA_CENTER,spaceAfter=8)
 heading_style=ParagraphStyle("OpeningHeading",parent=styles["Heading2"],fontSize=13,
                              leading=16,spaceBefore=9,spaceAfter=5)
 small_style=ParagraphStyle("OpeningSmall",parent=styles["BodyText"],fontSize=8.5,leading=11)
 warning_style=ParagraphStyle("OpeningWarning",parent=styles["BodyText"],fontSize=10,
                              leading=13,alignment=TA_CENTER,textColor=colors.HexColor("#a84c00"),spaceAfter=10)
 story=[]
 header_path=odm_report_emblem_path()
 if os.path.isfile(header_path):
  try:
   story.extend([RLImage(header_path,width=181*mm,height=31*mm,kind="proportional"),Spacer(1,4*mm)])
  except Exception as exc:
   app.logger.warning("Opening report header image omitted: %s",exc)
 story.append(Paragraph("Voting Stream Opening Report",title_style))
 story.append(Paragraph("TRAINING / SIMULATION ONLY — NOT OFFICIAL ELECTION RESULTS",warning_style))

 def value(key,default=""):
  try:return row[key] if row[key] is not None else default
  except Exception:return default
 opened_at=str(value("opened_at",""))
 precast_voters=int(value("opening_precast_voters",0) or 0)
 precast_label=("0 — VERIFIED CLEAN" if precast_voters==0 else
                f"{precast_voters} — PRE-EXISTING VOTES RECORDED — NOT A CLEAN OPENING")
 info=[
  ["Party",str(value("party_code")) or "ODM"],
  ["County",str(value("county")) or "Not recorded"],
  ["Constituency",str(value("constituency")) or "Not recorded"],
  ["Ward",str(value("ward")) or "Not recorded"],
  ["Polling Station",str(value("poll_station"))],
  ["Stream",str(value("stream"))],
  ["Date",str(value("session_date"))],
  ["Pre-existing voters at opening",precast_label],
  ["Scheduled opening",VOTING_OPEN_TIME or "Not configured"],
  ["Actual opening timestamp",opened_at or "Not recorded"],
  ["Opening check",opening_time_check(opened_at,VOTING_OPEN_TIME)],
  ["Opening Station GPS Latitude",f'{float(value("opening_lat")):.7f}' if value("opening_lat",None) is not None else "Not captured at opening"],
  ["Opening Station GPS Longitude",f'{float(value("opening_lon")):.7f}' if value("opening_lon",None) is not None else "Not captured at opening"],
  ["GPS Accuracy",f'{float(value("opening_accuracy")):.1f} metres' if value("opening_accuracy",None) is not None else "Not available"],
  ["GPS Capture Status","Captured and stored when stream opened" if value("opening_lat",None) is not None and value("opening_lon",None) is not None else "Opening GPS was not stored"],
 ]
 info_table=Table(info,colWidths=[57*mm,124*mm],repeatRows=0)
 info_table.setStyle(TableStyle([
  ("GRID",(0,0),(-1,-1),0.55,colors.HexColor("#777777")),
  ("BACKGROUND",(0,0),(0,-1),colors.HexColor("#fff0dc")),
  ("FONTNAME",(0,0),(0,-1),"Helvetica-Bold"),
  ("FONTNAME",(1,0),(1,-1),"Helvetica"),
  ("FONTSIZE",(0,0),(-1,-1),8.5),("LEADING",(0,0),(-1,-1),10.5),
  ("VALIGN",(0,0),(-1,-1),"TOP"),("LEFTPADDING",(0,0),(-1,-1),5),
  ("RIGHTPADDING",(0,0),(-1,-1),5),("TOPPADDING",(0,0),(-1,-1),4),
  ("BOTTOMPADDING",(0,0),(-1,-1),4),
 ]))
 certification=("We, the undersigned agents, verify that before simulated voting started in this polling-station stream, "
                "the system displayed zero pre-existing voters and was clean." if precast_voters==0 else
                f"OPENING EXCEPTION: We, the undersigned agents, acknowledge that the system already contained "
                f"{precast_voters} completed voter record{'s' if precast_voters!=1 else ''} for this polling-station "
                "stream when it was opened. This opening is not certified as clean-zero.")
 story.extend([info_table,Paragraph("Opening Certification — Candidate Agents",heading_style),
  Paragraph(certification,small_style)])
 for position in position_rows:
  story.append(Paragraph(str(escape(position.get("title") or "")),heading_style))
  rows=[["Candidate","Assigned Agent","Signature","Date / Time"]]
  candidates=position.get("candidates") or []
  if candidates:
   for candidate in candidates:
    agent=candidate.get("agent")
    lines=[agent["full_name"],"ID: "+agent["national_id"],"Phone: "+agent["phone"]] if agent else [
     candidate.get("agent_status","Agent roster unavailable")]
    details=Paragraph("<br/>".join(str(escape(line)) for line in lines),small_style)
    rows.append([Paragraph(str(escape(candidate.get("name") or "Unnamed candidate")),small_style),details,"",""])
  else:
   rows.append([Paragraph("No active registered candidate found for this electoral area.",small_style),"","",""])
  table=Table(rows,colWidths=[58*mm,53*mm,35*mm,35*mm],repeatRows=1,minRowHeights=[7*mm]+[14*mm]*(len(rows)-1))
  table.setStyle(TableStyle([
   ("GRID",(0,0),(-1,-1),0.5,colors.HexColor("#777777")),
   ("BACKGROUND",(0,0),(-1,0),colors.HexColor("#efefef")),
   ("FONTNAME",(0,0),(-1,0),"Helvetica-Bold"),("FONTSIZE",(0,0),(-1,-1),8),
   ("VALIGN",(0,0),(-1,-1),"MIDDLE"),("LEFTPADDING",(0,0),(-1,-1),4),
  ]))
  story.append(table)
 story.extend([Paragraph("Opening — Election Officials",heading_style),
  Paragraph("Presiding Officer: Name ____________________  Signature ____________________  Date/Time ____________________",small_style),Spacer(1,4*mm),
  Paragraph("Returning Officer: Name ____________________  Signature ____________________  Date/Time ____________________",small_style)])
 doc.build(story)
 return buffer.getvalue()

_OPENING_REPORT_DEPOSITING=set()
_OPENING_REPORT_DEPOSIT_LOCK=threading.Lock()

def deposit_opening_report_snapshot(snapshot):
 """Create/update one opening certificate in the shared PostgreSQL archive."""
 if not DATABASE_URL:
  raise RuntimeError("Central opening-report repository requires DATABASE_URL.")
 geo={key:str(snapshot.get(key) or "") for key in ("county","constituency","ward","poll_station","stream","poll_station_code")}
 party_code=str(snapshot.get("party_code") or active_report_party_code()).strip().upper()
 if party_code not in {"ODM","UDA"}:party_code="ODM"
 try:
  catalog=candidate_portal_catalog(geo,party_code)
 except Exception as exc:
  app.logger.warning("Candidate catalogue unavailable while depositing opening report: %s",exc)
  catalog={k:[] for k,_,_ in ELECTIONS}
 position_rows=opening_report_agent_rows(geo,catalog,party_code)
 pdf=render_opening_report_pdf(reconcile_opening_report_count(snapshot),position_rows)
 safe=lambda value:re.sub(r"[^A-Za-z0-9_-]+","_",str(value or "")).strip("_") or "unknown"
 filename=(f"{party_code}_Opening_Report_{safe(snapshot.get('county'))}_{safe(snapshot.get('constituency'))}_"
           f"{safe(snapshot.get('ward'))}_{safe(snapshot.get('poll_station'))}_{safe(snapshot.get('stream'))}.pdf")
 deposited_at=kenya_now().isoformat(timespec="seconds")
 init_repository_db()
 with repository_db() as conn:
  with conn.cursor() as cur:
   cur.execute("""INSERT INTO simulation_opening_pdf_reports(
                   party_code,session_date,county,constituency,ward,poll_station,stream,
                   opened_at,deposited_at,filename,pdf_data)
                  VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                  ON CONFLICT(party_code,session_date,county,constituency,ward,poll_station,stream)
                  DO UPDATE SET opened_at=EXCLUDED.opened_at,
                    deposited_at=EXCLUDED.deposited_at,filename=EXCLUDED.filename,
                    pdf_data=EXCLUDED.pdf_data""",
               (party_code,snapshot.get("session_date") or today_iso(),geo["county"],geo["constituency"],geo["ward"],
                geo["poll_station"],geo["stream"],snapshot.get("opened_at") or "",deposited_at,
                filename,psycopg.Binary(pdf)))
  conn.commit()
 return filename

def defer_opening_report_deposit(snapshot):
 """Single-flight background deposit; safe to call again from report viewing."""
 snapshot=dict(snapshot or {})
 snapshot.setdefault("party_code",active_report_party_code())
 key=tuple(str(snapshot.get(name) or "") for name in (
  "party_code","session_date","county","constituency","ward","poll_station","stream"
 ))
 if not snapshot.get("poll_station") or not snapshot.get("stream"):
  return False
 with _OPENING_REPORT_DEPOSIT_LOCK:
  if key in _OPENING_REPORT_DEPOSITING:
   return False
  _OPENING_REPORT_DEPOSITING.add(key)
 def worker():
  try:
   with app.app_context():
    init_universal_reset_db()
    with central_control_db() as guard:
     latest=guard_reset_writes(guard)
     if latest:
      opened_at=datetime.fromisoformat(str(snapshot.get("opened_at") or ""))
      if opened_at.tzinfo is None:opened_at=opened_at.replace(tzinfo=kenya_now().tzinfo)
      if opened_at<=latest["started_at"]:return
     deposit_opening_report_snapshot(snapshot)
  except Exception:
   app.logger.exception("Automatic opening-report repository deposit failed for %s / %s",snapshot.get("poll_station"),snapshot.get("stream"))
  finally:
   with _OPENING_REPORT_DEPOSIT_LOCK:
    _OPENING_REPORT_DEPOSITING.discard(key)
 threading.Thread(target=worker,name="opening-report-deposit",daemon=True).start()
 return True

def opening_ballot_recipients(catalog, geo, method):
 recipients={}
 missing=0
 for election,_,_ in ELECTIONS:
  candidates=_ballot_candidates_for_position(catalog,election,geo) if method=="paper" else catalog.get(election,[])
  if method=="paper" and len(candidates)<2:
   continue
  for candidate in candidates:
   if candidate.get("candidate_id") in (None,"","__SKIP__"):
    continue
   email=candidate.get("email","")
   if re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+",email,flags=re.ASCII):
    recipients.setdefault(email.casefold(),email)
   else:
    missing+=1
 return recipients,missing


@app.post("/email-opening-report/aspirants")
def email_opening_report_to_aspirants():
 data=request.get_json(silent=True)
 if not isinstance(data,dict):
  abort(400)
 token=session.get("opening_email_csrf","")
 if not token or not hmac.compare_digest(token.encode(),str(data.get("token") or "").encode()):
  abort(403)
 lock=signed_terminal_cookie_lock()
 if not lock or any(data.get(key)!=lock.get(key) for key in ("poll_station","stream","session_date")):
  abort(403)
 row=stream_session(lock["poll_station"],lock["stream"],lock["session_date"])
 if not row or not row["opened_at"]:
  return jsonify(ok=False,error="Open this voting stream before emailing its report."),409
 method=lock.get("voting_method")
 if method not in STATION_VOTING_METHODS:
  return jsonify(ok=False,error="The stream’s voting method could not be verified."),409
 if not SMTP_HOST or not SMTP_FROM_EMAIL or not DATABASE_URL:
  return jsonify(ok=False,error="Opening report email requires the server’s SMTP and report database settings."),503

 party=active_report_party_code()
 geo={key:str(row[key] or "") for key in ("county","constituency","ward","poll_station","stream","poll_station_code")}
 opening_key=hashlib.sha256(json.dumps([
  party,str(row["session_date"]),str(row["opened_at"]),*geo.values()
 ]).encode()).hexdigest()
 advisory_key=int.from_bytes(bytes.fromhex(opening_key)[:8],"big",signed=True)
 retry=data.get("retry") is True
 sent=0
 try:
  catalog=candidate_portal_catalog(geo,party,include_email=True)
  recipients,missing=opening_ballot_recipients(catalog,geo,method)
  init_repository_db()
  with repository_db() as conn:
   locked=conn.execute("SELECT pg_try_advisory_lock(%s) AS locked",(advisory_key,)).fetchone()
   if not locked["locked"]:
    return jsonify(ok=True,busy=True)
   statuses={entry["recipient_hash"]:entry["sent"] for entry in conn.execute(
    "SELECT recipient_hash,sent FROM simulation_opening_email_deliveries WHERE opening_key=%s",(opening_key,)
   ).fetchall()}
   pending=[]
   already_sent=0
   for address,email in recipients.items():
    key=hashlib.sha256(address.encode()).hexdigest()
    if statuses.get(key):
     already_sent+=1
    elif retry or key not in statuses:
     pending.append((key,email))
   conn.commit()
   if pending:
    stored=conn.execute("""SELECT filename,pdf_data FROM simulation_opening_pdf_reports
     WHERE party_code=%s AND session_date=%s AND county=%s AND constituency=%s AND ward=%s
       AND poll_station=%s AND stream=%s AND opened_at=%s""",
     (party,row["session_date"],geo["county"],geo["constituency"],geo["ward"],
      geo["poll_station"],geo["stream"],row["opened_at"])).fetchone()
    conn.commit()
    if stored and stored["pdf_data"]:
     pdf,filename=bytes(stored["pdf_data"]),stored["filename"]
    else:
     pdf=render_opening_report_pdf(reconcile_opening_report_count(row),opening_report_agent_rows(geo,catalog,party))
     filename="Opening_Report.pdf"
    location=re.sub(r"[\r\n]+"," "," / ".join(geo[k] for k in ("county","constituency","ward","poll_station","stream")))
    smtp_cls=smtplib.SMTP_SSL if SMTP_USE_SSL else smtplib.SMTP
    with smtp_cls(SMTP_HOST,SMTP_PORT,timeout=15) as server:
     if not SMTP_USE_SSL and SMTP_USE_TLS:
      server.ehlo();server.starttls();server.ehlo()
     if SMTP_USERNAME:
      server.login(SMTP_USERNAME,SMTP_PASSWORD)
     for key,email in pending:
      msg=EmailMessage()
      msg["Subject"]="Voting Stream Opening Report - "+location
      msg["From"]=f"{SMTP_FROM_NAME} <{SMTP_FROM_EMAIL}>"
      msg["To"]=email
      msg.set_content(f"The opening report for {location} is attached. TRAINING / SIMULATION ONLY.")
      msg.add_attachment(pdf,maintype="application",subtype="pdf",filename=filename)
      accepted=False
      try:
       accepted=not server.send_message(msg)
      except (smtplib.SMTPRecipientsRefused,smtplib.SMTPDataError):
       app.logger.warning("Opening report rejected for a ballot recipient")
      conn.execute("""INSERT INTO simulation_opening_email_deliveries(opening_key,recipient_hash,sent)
       VALUES(%s,%s,%s) ON CONFLICT(opening_key,recipient_hash) DO UPDATE SET sent=EXCLUDED.sent""",
       (opening_key,key,accepted))
      conn.commit()
      sent+=int(accepted)
  return jsonify(ok=True,sent=sent,already_sent=already_sent,missing=missing,
                 remaining=len(recipients)-sent-already_sent)
 except Exception:
  app.logger.exception("Opening report delivery failed for stream %s",geo["stream"])
  return jsonify(ok=False,sent=sent,error="Opening report email could not finish. Use the manual button to retry outstanding deliveries."),503


@app.post("/email-opening-report")
def email_opening_report():
 data=request.get_json(silent=True) or {}
 recipient=str(data.get("email","")).strip()
 poll_station=str(data.get("poll_station","")).strip()
 stream=str(data.get("stream","")).strip()
 if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",recipient):
  return jsonify({"ok":False,"error":"Enter a valid email address."}),400
 active=signed_terminal_cookie_lock()
 if not active or active.get("poll_station")!=poll_station or active.get("stream")!=stream:
  return jsonify({"ok":False,"error":"This device is not assigned to the selected voting stream."}),403
 row=stream_session(poll_station,stream,active.get("session_date"))
 if not row or not row["opened_at"]:
  return jsonify({"ok":False,"error":"The voting stream has not been opened, so an opening report is unavailable."}),409
 if not SMTP_HOST or not SMTP_FROM_EMAIL:
  return jsonify({"ok":False,"error":"Email is not configured on the server. Set the SMTP environment variables in Render."}),503
 geo={key:(row[key] or "") for key in ("county","constituency","ward","poll_station","stream","poll_station_code")}
 try:
  catalog=candidate_portal_catalog(geo)
 except Exception as exc:
  app.logger.warning("Candidate catalogue unavailable for emailed opening report: %s",exc)
  catalog={k:[] for k,_,_ in ELECTIONS}
 position_rows=opening_report_agent_rows(geo,catalog)
 try:
  pdf_bytes=render_opening_report_pdf(reconcile_opening_report_count(row),position_rows)
 except Exception as exc:
  app.logger.exception("Opening report PDF generation failed")
  return jsonify({"ok":False,"error":f"The opening report PDF could not be prepared ({exc.__class__.__name__})."}),500
 safe_station=re.sub(r"[^A-Za-z0-9_-]+","_",poll_station or "polling_station").strip("_")
 safe_stream=re.sub(r"[^A-Za-z0-9_-]+","_",stream or "stream").strip("_")
 safe_county=re.sub(r"[^A-Za-z0-9_-]+","_",str(row["county"] or "county")).strip("_")
 safe_constituency=re.sub(r"[^A-Za-z0-9_-]+","_",str(row["constituency"] or "constituency")).strip("_")
 safe_ward=re.sub(r"[^A-Za-z0-9_-]+","_",str(row["ward"] or "ward")).strip("_")
 filename=f"Opening_Report_{safe_county}_{safe_constituency}_{safe_ward}_{safe_station}_{safe_stream}.pdf"
 clean_station=re.sub(r"[\r\n]+"," ",poll_station)
 clean_stream=re.sub(r"[\r\n]+"," ",stream)
 msg=EmailMessage()
 clean_county=re.sub(r"[\r\n]+"," ",str(row["county"] or ""))
 clean_constituency=re.sub(r"[\r\n]+"," ",str(row["constituency"] or ""))
 clean_ward=re.sub(r"[\r\n]+"," ",str(row["ward"] or ""))
 msg["Subject"]=f"Voting Stream Opening Report - {clean_county} - {clean_constituency} - {clean_ward} - {clean_station} - {clean_stream}"
 msg["From"]=f"{SMTP_FROM_NAME} <{SMTP_FROM_EMAIL}>"
 msg["To"]=recipient
 msg.set_content(f"Voting stream opening report for {clean_county} / {clean_constituency} / {clean_ward} / {poll_station} / {stream}. The printable PDF report is attached. TRAINING / SIMULATION ONLY.")
 msg.add_alternative("<p><b>Voting Stream Opening Report</b></p><p>County: "+str(escape(clean_county))+"<br>Constituency: "+str(escape(clean_constituency))+"<br>Ward: "+str(escape(clean_ward))+"<br>Polling station: "+str(escape(poll_station))+"<br>Stream: "+str(escape(stream))+"</p><p>The printable PDF report is attached.</p><p><b>TRAINING / SIMULATION ONLY — NOT OFFICIAL ELECTION RESULTS.</b></p>",subtype="html")
 msg.add_attachment(pdf_bytes,maintype="application",subtype="pdf",filename=filename)
 try:
  smtp_cls=smtplib.SMTP_SSL if SMTP_USE_SSL else smtplib.SMTP
  with smtp_cls(SMTP_HOST,SMTP_PORT,timeout=25) as server:
   if not SMTP_USE_SSL and SMTP_USE_TLS:
    server.ehlo();server.starttls();server.ehlo()
   if SMTP_USERNAME:server.login(SMTP_USERNAME,SMTP_PASSWORD)
   server.send_message(msg)
 except smtplib.SMTPAuthenticationError:
  app.logger.exception("Opening report email authentication failed")
  return jsonify({"ok":False,"error":"SMTP authentication failed. For Gmail, use the full Gmail address as SMTP_USERNAME and a 16-character Google App Password as SMTP_PASSWORD."}),502
 except smtplib.SMTPConnectError:
  app.logger.exception("Opening report email connection failed")
  return jsonify({"ok":False,"error":f"Could not connect to SMTP server {SMTP_HOST}:{SMTP_PORT}. Check SMTP_HOST, SMTP_PORT and SSL/TLS settings."}),502
 except (TimeoutError,OSError):
  app.logger.exception("Opening report email network/timeout failure")
  return jsonify({"ok":False,"error":f"SMTP connection timed out or was blocked while connecting to {SMTP_HOST}:{SMTP_PORT}."}),502
 except smtplib.SMTPException as exc:
  app.logger.exception("Opening report email SMTP failure")
  return jsonify({"ok":False,"error":f"SMTP server rejected the message: {exc.__class__.__name__}. Check the Render logs for details."}),502
 except Exception as exc:
  app.logger.exception("Opening report email failed")
  return jsonify({"ok":False,"error":f"Email could not be sent ({exc.__class__.__name__}). Check the SMTP settings and Render logs."}),502
 return jsonify({"ok":True,"message":f"Opening report PDF emailed to {recipient}."})

@app.post("/email-tally/aspirants")
def email_tally_to_aspirants():
 data=request.get_json(silent=True)
 if not isinstance(data,dict):
  abort(400)
 token=session.get("tally_email_csrf","")
 if not token or not hmac.compare_digest(token.encode(),str(data.get("token") or "").encode()):
  abort(403)
 available,ref,row=tallies_available()
 if not available or data.get("closed_at")!=row["closed_at"]:
  return jsonify(ok=False,error="Refresh the tally page for the current stream closing."),409
 election=data.get("election")
 allowed={key:title for key,title,_ in ELECTIONS}
 if not isinstance(election,str) or election not in allowed:
  abort(400)
 if not SMTP_HOST or not SMTP_FROM_EMAIL or not DATABASE_URL:
  return jsonify(ok=False,error="Result emails need the server’s mail and report database settings."),503

 party=active_report_party_code()
 sent=0
 try:
  method,ready=closed_report_readiness(ref)
  if not ready or method not in STATION_VOTING_METHODS:
   return jsonify(ok=False,error="The stream tally is not ready to send."),409
  catalogue=candidate_portal_catalog(ref,party,include_email=True)
  recipients,missing=opening_ballot_recipients({election:catalogue.get(election,[])},ref,method)
  init_repository_db()
  with repository_db() as conn:
   report=conn.execute("""SELECT id,filename,pdf_data FROM simulation_pdf_reports
    WHERE party_code=%s AND session_date=%s AND election=%s AND county=%s AND constituency=%s
       AND ward=%s AND poll_station=%s AND stream=%s AND closed_at=%s AND format_version=%s AND NOT withdrawn""",
    (party,ref["session_date"],election,ref["county"],ref["constituency"],ref["ward"],
     ref["poll_station"],ref["stream"],row["closed_at"],TALLY_REPORT_FORMAT_VERSION)).fetchone()
   if not report or not report["pdf_data"]:
    return jsonify(ok=False,error="Save the category report before emailing it."),409
   report_id=report["id"]
   # Use a separate advisory-lock namespace from opening report delivery.
   advisory_key=int.from_bytes(hashlib.sha256(f"tally-email:{report_id}".encode()).digest()[:8],"big",signed=True)
   if not conn.execute("SELECT pg_try_advisory_lock(%s) AS locked",(advisory_key,)).fetchone()["locked"]:
    return jsonify(ok=True,busy=True)
   statuses={r["recipient_hash"]:r["sent"] for r in conn.execute(
    "SELECT recipient_hash,sent FROM simulation_tally_email_deliveries WHERE report_id=%s",(report_id,)
   ).fetchall()}
   conn.commit()
   pending=[]
   already_sent=0
   for address,email in recipients.items():
    key=hashlib.sha256(address.encode()).hexdigest()
    if statuses.get(key):
     already_sent+=1
    elif data.get("retry") is True or key not in statuses:
     pending.append((key,email))
   if pending:
    location=re.sub(r"[\r\n]+"," "," / ".join(str(ref[k]) for k in ("county","constituency","ward","poll_station","stream")))
    smtp_cls=smtplib.SMTP_SSL if SMTP_USE_SSL else smtplib.SMTP
    with smtp_cls(SMTP_HOST,SMTP_PORT,timeout=15) as server:
     if not SMTP_USE_SSL and SMTP_USE_TLS:
      server.ehlo();server.starttls();server.ehlo()
     if SMTP_USERNAME:
      server.login(SMTP_USERNAME,SMTP_PASSWORD)
     for key,email in pending:
      latest=global_lock_row(ref["session_date"],ref["poll_station"],ref["stream"])
      if not latest or latest.get("closed_at")!=row["closed_at"]:
       return jsonify(ok=False,sent=sent,error="The stream closing changed. Refresh before sending any more results."),409
      msg=EmailMessage()
      msg["Subject"]=f"{allowed[election]} Tally Report - {location}"
      msg["From"]=f"{SMTP_FROM_NAME} <{SMTP_FROM_EMAIL}>"
      msg["To"]=email
      msg.set_content(f"The {allowed[election]} tally report for {location} is attached. TRAINING / SIMULATION ONLY.")
      msg.add_attachment(bytes(report["pdf_data"]),maintype="application",subtype="pdf",filename=report["filename"])
      accepted=False
      try:
       accepted=not server.send_message(msg)
      except (smtplib.SMTPRecipientsRefused,smtplib.SMTPDataError):
       app.logger.warning("Tally report rejected for a ballot recipient in %s",election)
      conn.execute("""INSERT INTO simulation_tally_email_deliveries(report_id,recipient_hash,sent)
       VALUES(%s,%s,%s) ON CONFLICT(report_id,recipient_hash) DO UPDATE SET sent=EXCLUDED.sent""",
       (report_id,key,accepted))
      conn.commit()
      sent+=int(accepted)
  return jsonify(ok=True,sent=sent,already_sent=already_sent,missing=missing,
                 remaining=len(recipients)-sent-already_sent)
 except Exception:
  app.logger.exception("Aspirant tally email failed for category %s",election)
  return jsonify(ok=False,sent=sent,error="Email delivery was interrupted. Retry outstanding emails from this page."),503


@app.post("/email-tally")
def email_tally():
 available,lock,row=tallies_available()
 if not available:
  return jsonify({"ok":False,"error":"Tally reports are available only after the voting stream has been officially closed."}),403
 data=request.get_json(silent=True) or {}
 recipient=str(data.get("email","")).strip()
 election=str(data.get("election","")).strip().lower()
 report_html=str(data.get("report_html","")).strip()
 allowed={k:t for k,t,_ in ELECTIONS}
 if election not in allowed:
  return jsonify({"ok":False,"error":"Invalid tally report."}),400
 ref=lock or closed_stream_cookie() or {}
 if stream_distinct_voter_count(dict(ref,closed_at=row["closed_at"])) < 1:
  return jsonify({
   "ok":False,
   "no_votes":True,
   "error":"No report generated: this polling-station stream recorded no simulated voters."
  }),409
 if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",recipient):
  return jsonify({"ok":False,"error":"Enter a valid email address."}),400
 if not report_html:
  return jsonify({"ok":False,"error":"The report content is empty."}),400
 if not SMTP_HOST or not SMTP_FROM_EMAIL:
  return jsonify({"ok":False,"error":"Email is not configured on the server. Set the SMTP environment variables in Render."}),503
 safe_title=allowed[election]
 station=ref.get("poll_station","")
 stream=ref.get("stream","")
 # Reuse a current archived PDF for this party and stream when available.
 pdf_bytes=None
 pdf_filename=""
 try:
  if DATABASE_URL:
   init_repository_db()
   with repository_db() as conn:
    with conn.cursor() as cur:
     cur.execute("""SELECT filename,pdf_data FROM simulation_pdf_reports
                    WHERE party_code=%s AND format_version=%s AND session_date=%s AND election=%s
                      AND county=%s AND constituency=%s AND ward=%s AND poll_station=%s AND stream=%s
                      AND NOT withdrawn
                    ORDER BY NULLIF(closed_at,'')::timestamptz DESC NULLS LAST,id DESC LIMIT 1""",
                 (active_report_party_code(),TALLY_REPORT_FORMAT_VERSION,ref.get('session_date',today_iso()),
                  election,ref.get('county',''),ref.get('constituency',''),ref.get('ward',''),station,stream))
     stored=cur.fetchone()
   if stored and stored.get("pdf_data"):
    pdf_bytes=bytes(stored["pdf_data"])
    pdf_filename=str(stored.get("filename") or "")
 except Exception as exc:
  app.logger.warning("Stored tally PDF lookup failed; using safe renderer: %s",exc)

 safe_station=re.sub(r'[^A-Za-z0-9_-]+','_',station or 'polling_station').strip('_')
 safe_stream=re.sub(r'[^A-Za-z0-9_-]+','_',stream or 'stream').strip('_')
 safe_report=re.sub(r'[^A-Za-z0-9_-]+','_',safe_title).strip('_')
 if not pdf_filename:
  pdf_filename=f"{safe_report}_Tally_{safe_station}_{safe_stream}.pdf"
 if pdf_bytes is None:
  try:
   pdf_bytes=render_tally_pdf(report_html,ref)
  except Exception as exc:
   app.logger.exception("Memory-safe tally PDF generation failed")
   return jsonify({"ok":False,"error":f"The tally PDF could not be prepared ({exc.__class__.__name__}). Retry after the closed-stream report has been saved to the repository."}),500
 if not pdf_bytes:
  return jsonify({"ok":False,"error":"The saved tally PDF is empty. Reopen the tally page and retry saving the closed-stream report."}),500

 clean_station=re.sub(r'[\r\n]+',' ',str(station))
 clean_stream=re.sub(r'[\r\n]+',' ',str(stream))
 subject=f"{safe_title} Tally Report - {clean_station} - {clean_stream}"

 msg=EmailMessage()
 msg["Subject"]=subject
 msg["From"]=f"{SMTP_FROM_NAME} <{SMTP_FROM_EMAIL}>"
 msg["To"]=recipient
 msg.set_content(f"{safe_title} training/simulation tally report for {station} / {stream}. The printable PDF report is attached to this email.")
 msg.add_alternative('<p><b>'+safe_title+'</b> training/simulation tally report for '+station+' / '+stream+'.</p><p>The printable PDF report is attached to this email for easy download and printing.</p><p><b>TRAINING / SIMULATION ONLY — no official vote was cast.</b></p>',subtype="html")
 msg.add_attachment(pdf_bytes, maintype="application", subtype="pdf", filename=pdf_filename)
 try:
  smtp_cls=smtplib.SMTP_SSL if SMTP_USE_SSL else smtplib.SMTP
  with smtp_cls(SMTP_HOST,SMTP_PORT,timeout=25) as server:
   if not SMTP_USE_SSL and SMTP_USE_TLS:
    server.ehlo()
    server.starttls()
    server.ehlo()
   if SMTP_USERNAME:
    server.login(SMTP_USERNAME,SMTP_PASSWORD)
   server.send_message(msg)
 except smtplib.SMTPAuthenticationError as exc:
  app.logger.exception("Tally email authentication failed")
  return jsonify({"ok":False,"error":"SMTP authentication failed. For Gmail, use the full Gmail address as SMTP_USERNAME and a 16-character Google App Password as SMTP_PASSWORD."}),502
 except smtplib.SMTPConnectError as exc:
  app.logger.exception("Tally email connection failed")
  return jsonify({"ok":False,"error":f"Could not connect to SMTP server {SMTP_HOST}:{SMTP_PORT}. Check SMTP_HOST, SMTP_PORT and SSL/TLS settings."}),502
 except (TimeoutError, OSError) as exc:
  app.logger.exception("Tally email network/timeout failure")
  return jsonify({"ok":False,"error":f"SMTP connection timed out or was blocked while connecting to {SMTP_HOST}:{SMTP_PORT}."}),502
 except smtplib.SMTPException as exc:
  app.logger.exception("Tally email SMTP failure")
  return jsonify({"ok":False,"error":f"SMTP server rejected the message: {exc.__class__.__name__}. Check the Render logs for details."}),502
 except Exception as exc:
  app.logger.exception("Tally email failed")
  return jsonify({"ok":False,"error":f"Email could not be sent ({exc.__class__.__name__}). Check the SMTP settings and Render logs."}),502
 return jsonify({"ok":True,"message":f"{safe_title} tally report PDF emailed to {recipient}."})

@app.post("/reset-demo")
def reset():
 c=con(); c.execute("DELETE FROM demo_votes"); c.commit(); c.close(); session.clear()
 return redirect(url_for("home"))


@app.context_processor
def inject_report_branding():
 # Most pages need only the branding value. Earlier builds performed several
 # PostgreSQL and SQLite queries here for every template, which made membership,
 # administration and dashboard pages fail whenever the lock service was slow.
 defaults={
  "report_header_image_url":REPORT_HEADER_IMAGE_URL,
  "terminal_lock":None,"terminal_lock_vote_count":0,"stream_ready":False,
  "stream_row":None,"closed_stream_row":None,"reset_required":False,
  "stream_admin_logged_in":repository_admin_logged_in()
 }
 stream_endpoints={
  "home","start","confirm_member","cast","complete","stream_control",
  "terminal_reset","open_stream","close_stream","admin_reopen_stream",
  "stream_report","tallies","reset"
 }
 if request.endpoint not in stream_endpoints:
  return defaults
 lock=terminal_lock()
 ready=False
 row=None
 closed_row=None
 vote_count=0
 try:
  if lock:
   row=stream_session(lock.get("poll_station",""),lock.get("stream",""),lock.get("session_date"))
   vote_count=locked_stream_vote_count(lock)
   ready=bool(
    row and row["opened_at"] and not row["closed_at"]
    and terminal_active_after_reset(lock)
   )
  closed_ref=closed_stream_cookie()
  if closed_ref:
   closed_row=stream_session(closed_ref.get("poll_station",""),closed_ref.get("stream",""),closed_ref.get("session_date"))
 except Exception as exc:
  # Rendering an explanatory error page must never trigger a second uncaught
  # database error. Route handlers remain responsible for reporting the action
  # failure; these conservative defaults keep all controls safely locked.
  app.logger.warning("Stream template context database read deferred: %s",exc)
  ready=False
  row=None
  closed_row=None
  vote_count=0

 return {
  "report_header_image_url":REPORT_HEADER_IMAGE_URL,
  "terminal_lock": lock,
  "terminal_lock_vote_count": vote_count,
  "stream_ready": ready,
  "stream_row": row or closed_row,
  "closed_stream_row": closed_row,
  "reset_required": bool(lock and not terminal_active_after_reset(lock)),
  "stream_admin_logged_in": repository_admin_logged_in()
 }

def close_due_electronic_streams():
 """Close due streams and archive their anonymous totals in one transaction."""
 init_terminal_lock_db()
 init_dashboard_db()
 init_repository_db()
 init_universal_reset_db()
 with central_control_db() as conn:
  guard_reset_writes(conn)
  with conn.cursor() as cur:
   cur.execute("""WITH due AS (
     SELECT l.session_date,l.poll_station,l.stream,
            l.session_date || 'T19:00:00+03:00' AS cutoff
     FROM simulation_terminal_locks l
     WHERE l.closed_at IS NULL AND l.released_at IS NULL
       AND l.session_date <= (clock_timestamp() AT TIME ZONE 'Africa/Nairobi')::date::text
       AND clock_timestamp() >= ((l.session_date::date + time '19:00') AT TIME ZONE 'Africa/Nairobi')
       AND (l.voting_method='electronic' OR (l.voting_method IS NULL AND EXISTS (
         SELECT 1 FROM simulation_dashboard_vote_events e
         WHERE e.session_date=l.session_date AND e.poll_station=l.poll_station AND e.stream=l.stream
       ) AND NOT EXISTS (
         SELECT 1 FROM simulation_paper_tally_submissions p
         WHERE p.session_date=l.session_date AND p.poll_station=l.poll_station AND p.stream=l.stream
       )))
     ORDER BY l.session_date,l.poll_station,l.stream
     LIMIT 100 FOR UPDATE OF l SKIP LOCKED
    )
    UPDATE simulation_terminal_locks l SET closed_at=d.cutoff,voting_method='electronic'
    FROM due d WHERE l.session_date=d.session_date AND l.poll_station=d.poll_station AND l.stream=d.stream
    RETURNING l.session_date,l.poll_station,l.stream,l.closed_at,l.county,l.constituency,l.ward""")
   closed=cur.fetchall()
   for ref in closed:
    store_electronic_certification(cur,ref)
   count=len(closed)
  conn.commit()
 if count:
  invalidate_repository_cache()
  invalidate_registered_dashboard_payloads()
 return count


def repair_closed_electronic_results():
 """Reconcile missed or pre-upgrade closings using the existing ballot ledger."""
 init_terminal_lock_db();init_dashboard_db();init_repository_db();init_universal_reset_db()
 with central_control_db() as conn, conn.cursor() as cur:
  guard_reset_writes(conn)
  cur.execute("""SELECT l.session_date,l.county,l.constituency,l.ward,l.poll_station,l.stream
   FROM simulation_terminal_locks l
   WHERE l.closed_at IS NOT NULL AND l.cumulative_certified_close IS DISTINCT FROM (l.closed_at || '|v2')
    AND NOT EXISTS (SELECT 1 FROM simulation_terminal_locks newer
       WHERE newer.poll_station=l.poll_station AND newer.stream=l.stream
         AND newer.county IS NOT DISTINCT FROM l.county AND newer.constituency IS NOT DISTINCT FROM l.constituency
         AND newer.ward IS NOT DISTINCT FROM l.ward AND newer.session_date>l.session_date AND newer.closed_at IS NOT NULL)
    AND (l.voting_method='electronic' OR (l.voting_method IS NULL
       AND EXISTS (SELECT 1 FROM simulation_dashboard_vote_events e
          WHERE e.session_date=l.session_date AND e.poll_station=l.poll_station AND e.stream=l.stream)
       AND NOT EXISTS (SELECT 1 FROM simulation_paper_tally_submissions p
          WHERE p.session_date=l.session_date AND p.poll_station=l.poll_station AND p.stream=l.stream)))
   ORDER BY l.session_date DESC,l.poll_station,l.stream
   LIMIT 10 FOR UPDATE OF l SKIP LOCKED""")
  refs=cur.fetchall()
  for ref in refs:
   store_electronic_certification(cur,ref)
 if refs:
  invalidate_registered_dashboard_payloads()
 return len(refs)


def run_electronic_stream_closer():
 time.sleep(5)
 next_repair=0.0
 while True:
  try:
   while close_due_electronic_streams()==100:
    pass
   if time.monotonic()>=next_repair:
    next_repair=time.monotonic()+60
    repair_closed_electronic_results()
  except UniversalResetInProgress:
   pass
  except Exception:
   app.logger.exception("Electronic stream closing will retry")
  time.sleep(10)


if DATABASE_URL:
 threading.Thread(target=run_electronic_stream_closer,name="electronic-stream-closer",daemon=True).start()


from terminal_licensing import register_terminal_licensing
register_terminal_licensing(app, central_control_db, terminal_assignment_rows, repository_admin_logged_in, {
 "host":SMTP_HOST,"port":SMTP_PORT,"sender":SMTP_FROM_EMAIL,"username":SMTP_USERNAME,
 "password":SMTP_PASSWORD,"ssl":SMTP_USE_SSL,
})

from system_usage import install_usage_tracking, usage_summary, IDLE_MINUTES, PUBLIC_SERVICES, SERVICES

def _usage_active_services(response):
 services=set()
 if session.get("membership_member_id"): services.add("voters_registration")
 if session.get("serial_lookup_terminal"): services.add("serial_lookup")
 if session.get("voting_agent"): services.add("voting")
 if session.get("repository_admin"): services.add("admin_files")
 return services

install_usage_tracking(app,("voters_registration","serial_lookup","voting","admin_files"),_usage_active_services)

@app.get("/admin/system-usage")
def admin_system_usage():
 if not repository_admin_logged_in():
  return redirect(url_for("repository_admin_login",next=request.full_path))
 error=None
 try:
  rows=[(label,status,(active,
        first.astimezone(kenya_now().tzinfo).strftime("%d %b %Y, %H:%M:%S") if first else None,
        last.astimezone(kenya_now().tzinfo).strftime("%d %b %Y, %H:%M:%S") if last else None,ended))
        for label,status,(active,first,last,ended) in usage_summary()]
 except Exception:
  app.logger.warning("System usage summary unavailable",exc_info=True)
  error="The usage database is unavailable. Check USAGE_DATABASE_URL and refresh."
  rows=[(label,"Public access" if key in PUBLIC_SERVICES else "Unavailable",(None,None,None,None))
        for key,label in SERVICES]
 return render_template("admin_system_usage.html",rows=rows,error=error,idle_minutes=IDLE_MINUTES),200,{"Cache-Control":"private, no-store"}


if __name__=="__main__": app.run(host="0.0.0.0",port=int(os.getenv("PORT","5000")))
