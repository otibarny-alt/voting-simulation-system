"""M-PESA checkout and credential delivery for polling streams."""
import base64
import hashlib
import json
import os
import re
import secrets
import smtplib
import ssl
import threading
from collections import Counter
from datetime import datetime
from email.message import EmailMessage
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import psycopg
import requests
from flask import (
    Blueprint, abort, current_app, redirect, render_template, request, session, url_for,
)
from itsdangerous import BadSignature, URLSafeSerializer, URLSafeTimedSerializer

PRICE = 2600
MAX_PAYMENT = 250_000
STREAMS_PER_PAYMENT = MAX_PAYMENT // PRICE
AVAILABLE_STATES = {"ready", "failed"}
STATUS_LABELS = {
    "ready": "Available",
    "failed": "Available",
    "starting": "Payment pending",
    "pending": "Payment pending",
    "review": "Payment under review",
    "paid": "Purchased",
}
AREA = ("county", "constituency", "ward", "polling_station", "polling_station_code", "stream")
ROLES = (
    ("Entrance Verification", "entrance_id", "entrance_password"),
    ("Voting", "voting_id", "voting_password"),
    ("ID-to-Serial Lookup", "serial_lookup_id", "serial_lookup_password"),
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS terminal_stream_licenses (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    stream_key TEXT NOT NULL,
    email TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'ready',
    checkout_id TEXT UNIQUE,
    checked_at TIMESTAMPTZ,
    paid_at TIMESTAMPTZ,
    emailed_at TIMESTAMPTZ,
    claimed_at TIMESTAMPTZ,
    bulk_order_id TEXT,
    bulk_stream_keys TEXT[],
    UNIQUE (mode, stream_key)
);
ALTER TABLE terminal_stream_licenses ADD COLUMN IF NOT EXISTS bulk_order_id TEXT;
ALTER TABLE terminal_stream_licenses ADD COLUMN IF NOT EXISTS bulk_stream_keys TEXT[];
ALTER TABLE terminal_stream_licenses ADD COLUMN IF NOT EXISTS payer_phone TEXT;
ALTER TABLE terminal_stream_licenses ADD COLUMN IF NOT EXISTS payment_group TEXT;
CREATE INDEX IF NOT EXISTS terminal_stream_licences_payment_group_idx
    ON terminal_stream_licenses (payment_group) WHERE payment_group IS NOT NULL;
CREATE INDEX IF NOT EXISTS terminal_stream_licences_bulk_idx
    ON terminal_stream_licenses (bulk_order_id) WHERE bulk_order_id IS NOT NULL;
"""


def stream_key(row):
    parts = [str(row.get(key) or "").strip() for key in (*AREA, "entrance_id")]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class Daraja:
    def __init__(self):
        self.mode = os.getenv("TERMINAL_LICENSE_MODE", "").strip().lower()
        self.base_url = os.getenv("TERMINAL_LICENSE_BASE_URL", "").strip().rstrip("/")
        self.key = os.getenv("DARAJA_CONSUMER_KEY", "").strip()
        self.secret = os.getenv("DARAJA_CONSUMER_SECRET", "").strip()
        self.shortcode = os.getenv("DARAJA_SHORTCODE", "").strip()
        self.passkey = os.getenv("DARAJA_PASSKEY", "").strip()
        self.party_b = os.getenv("DARAJA_PARTY_B", "").strip() or self.shortcode
        self.transaction_type = os.getenv("DARAJA_TRANSACTION_TYPE", "CustomerPayBillOnline")
        url = urlsplit(self.base_url)
        self.enabled = (
            self.mode in {"sandbox", "production"} and url.scheme == "https"
            and bool(url.hostname) and not any((url.username, url.password, url.path, url.query, url.fragment))
            and all((self.key, self.secret, self.shortcode.isascii(), self.shortcode.isdigit(),
                     self.party_b.isascii(), self.party_b.isdigit(), self.passkey))
            and self.transaction_type in {"CustomerPayBillOnline", "CustomerBuyGoodsOnline"}
        )
        self.api_url = ("https://api.safaricom.co.ke" if self.mode == "production"
                        else "https://sandbox.safaricom.co.ke")

    def call(self, path, fields):
        response = requests.get(
            self.api_url + "/oauth/v1/generate",
            params={"grant_type": "client_credentials"},
            auth=(self.key, self.secret), timeout=(3, 8), allow_redirects=False,
        )
        response.raise_for_status()
        access_token = response.json()["access_token"]
        timestamp = datetime.now(ZoneInfo("Africa/Nairobi")).strftime("%Y%m%d%H%M%S")
        password = base64.b64encode((self.shortcode + self.passkey + timestamp).encode()).decode()
        response = requests.post(
            self.api_url + path,
            headers={"Authorization": f"Bearer {access_token}"},
            json={"BusinessShortCode": self.shortcode, "Password": password,
                  "Timestamp": timestamp, **fields},
            timeout=(3, 10), allow_redirects=False,
        )
        # Daraja can return a structured payment rejection with HTTP 400.
        if response.status_code != 400:
            response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("Unexpected Daraja response")
        return data

    def start(self, order, phone, callback, amount=PRICE):
        return self.call("/mpesa/stkpush/v1/processrequest", {
            "TransactionType": self.transaction_type, "Amount": amount,
            "PartyA": phone, "PartyB": self.party_b, "PhoneNumber": phone,
            "CallBackURL": callback, "AccountReference": "TL" + order[:10],
            "TransactionDesc": "Stream licence",
        })

    def result(self, checkout_id):
        data = self.call("/mpesa/stkpushquery/v1/query", {"CheckoutRequestID": checkout_id})
        if data.get("CheckoutRequestID") != checkout_id or str(data.get("ResponseCode")) != "0":
            return None
        result = str(data.get("ResultCode"))
        if result == "0":
            return "paid"
        if result in {"1", "1032", "1037", "2001"}:
            return "failed"
        return None


def register_terminal_licensing(app, db, assignments, admin_logged_in, smtp):
    bp = Blueprint("terminal_licensing", __name__, url_prefix="/stream-licences")
    def enabled(settings):
        return (settings.enabled and bool(smtp["host"] and smtp["sender"])
                and len(current_app.secret_key or "") >= 32)

    def config():
        settings = Daraja()
        if not enabled(settings):
            abort(503, "Stream licence checkout is currently unavailable.")
        return settings

    def signature(purpose, timed=False):
        cls = URLSafeTimedSerializer if timed else URLSafeSerializer
        return cls(current_app.secret_key, salt="terminal-licence-" + purpose)

    def token_id(token, purpose, max_age=None):
        try:
            signer = signature(purpose, timed=max_age is not None)
            return signer.loads(token, max_age=max_age) if max_age else signer.loads(token)
        except BadSignature:
            abort(404)

    def absolute(settings, view, **params):
        return settings.base_url + url_for("terminal_licensing." + view, **params)

    def form_token():
        return session.setdefault("stream_licence_csrf", secrets.token_urlsafe(24))

    def validate_form():
        if not secrets.compare_digest(request.form.get("csrf", "").encode(), form_token().encode()):
            abort(403)

    def find_assignments(keys):
        records = assignments()
        key_set = set(keys)
        matching = {}
        for row in records:
            key = stream_key(row)
            if key in key_set:
                if key in matching:
                    abort(409, "The stream assignment must be reviewed by an administrator.")
                matching[key] = row
        if matching.keys() != key_set:
            abort(409, "The stream assignment must be reviewed by an administrator.")
        ids = {field: Counter(row.get(field) for row in records) for _, field, _ in ROLES}
        for row in matching.values():
            for _, id_field, password_field in ROLES:
                terminal_id = row.get(id_field)
                if not terminal_id or not row.get(password_field):
                    abort(409, "The stream assignment is missing terminal credentials.")
                if ids[id_field][terminal_id] != 1:
                    abort(409, "The stream assignment has a duplicate terminal ID.")
            if ids["voting_id"][row["entrance_id"]] or ids["entrance_id"][row["voting_id"]]:
                abort(409, "The stream assignment shares an ID between entrance and voting roles.")
        return [matching[key] for key in keys]

    def find_assignment(key):
        return find_assignments([key])[0]

    def order_rows(order):
        return find_assignments(order["bulk_stream_keys"] or [order["stream_key"]])

    def order_amount(order):
        return PRICE * len(order["bulk_stream_keys"] or [order["stream_key"]])

    def sync_bulk_streams(conn, order_id, state):
        conn.execute(
            """UPDATE terminal_stream_licenses SET state=%s,
               paid_at=CASE WHEN %s='paid' THEN NOW() ELSE NULL END,
               bulk_order_id=CASE WHEN %s='failed' THEN NULL ELSE bulk_order_id END
               WHERE bulk_order_id=%s""", (state, state, state, order_id),
        )

    def load(order_id, settings):
        ensure_schema()
        with db() as conn:
            order = conn.execute(
                "SELECT * FROM terminal_stream_licenses WHERE id=%s AND mode=%s",
                (order_id, settings.mode),
            ).fetchone()
        if not order:
            abort(404)
        return order

    def deliver(order_id, settings):
        with db() as conn:
            order = conn.execute(
                "SELECT * FROM terminal_stream_licenses WHERE id=%s FOR UPDATE", (order_id,),
            ).fetchone()
            if order["state"] != "paid" or order["emailed_at"]:
                return
            link = absolute(settings, "claim", token=signature("claim", timed=True).dumps(order_id))
            msg = EmailMessage()
            msg["From"] = smtp["sender"]
            msg["To"] = order["email"]
            msg["Subject"] = "M-PESA payment confirmed — polling-stream terminal licence"
            count = order_amount(order) // PRICE
            amount = f"KES {order_amount(order):,}"
            test_notice = "Sandbox test. No live credentials will be issued.\n\n" if settings.mode == "sandbox" else ""
            msg.set_content(
                f"{test_notice}Payment confirmed for {count} polling stream{'s' if count != 1 else ''} ({amount}).\n"
                f"Payment reference: {order['checkout_id']}\n\n"
                f"Open this one-time link within 7 days to retrieve your terminal credentials:\n{link}\n"
            )
            context = ssl.create_default_context()
            if smtp["ssl"]:
                transport = smtplib.SMTP_SSL(smtp["host"], smtp["port"], timeout=8, context=context)
            else:
                transport = smtplib.SMTP(smtp["host"], smtp["port"], timeout=8)
            with transport as server:
                if not smtp["ssl"]:
                    server.starttls(context=context)
                if smtp["username"]:
                    server.login(smtp["username"], smtp["password"])
                server.send_message(msg)
            conn.execute(
                "UPDATE terminal_stream_licenses SET emailed_at=NOW() WHERE id=%s", (order_id,),
            )

    def reconcile(order, settings, deliver_email=True):
        order_id = order["id"]
        if order["state"] == "pending":
            with db() as conn:
                check = conn.execute(
                    """UPDATE terminal_stream_licenses SET checked_at=NOW()
                       WHERE id=%s AND state='pending'
                       AND (checked_at IS NULL OR checked_at < NOW() - INTERVAL '15 seconds')
                       RETURNING checkout_id""", (order_id,),
                ).fetchone()
            if check:
                try:
                    state = settings.result(check["checkout_id"])
                except (requests.RequestException, ValueError, KeyError):
                    state = None
                    current_app.logger.warning("Daraja STK status query failed for licence %s", order_id)
                if state:
                    with db() as conn:
                        updated = conn.execute(
                            """UPDATE terminal_stream_licenses SET state=%s,
                               paid_at=CASE WHEN %s='paid' THEN NOW() ELSE NULL END
                               WHERE id=%s AND state='pending' AND checkout_id=%s RETURNING id""",
                            (state, state, order_id, check["checkout_id"]),
                        ).fetchone()
                        if updated and order["bulk_stream_keys"]:
                            sync_bulk_streams(conn, order_id, state)
            order = load(order_id, settings)
        if deliver_email and order["state"] == "paid" and not order["emailed_at"]:
            try:
                deliver(order_id, settings)
            except (OSError, smtplib.SMTPException):
                current_app.logger.warning("Credential email delivery failed for licence %s", order_id)
            order = load(order_id, settings)
        return order

    @bp.after_request
    def private_response(response):
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    def normalize_phone(value):
        phone = re.sub(r"[ +()-]", "", value)
        if re.fullmatch(r"0[17][0-9]{8}", phone):
            phone = "254" + phone[1:]
        return phone if re.fullmatch(r"254[17][0-9]{8}", phone) else None

    def valid_email(email):
        return len(email) <= 254 and re.fullmatch(
            r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+", email, flags=re.ASCII
        )

    def confirmed_email(email):
        confirmation = request.form.get("confirm_email", "").strip()
        return valid_email(confirmation) and confirmation.casefold() == email.casefold()

    def start_payment(order_id, phone, settings):
        with db() as conn:
            reserved = conn.execute(
                """UPDATE terminal_stream_licenses SET state='starting',
                   checkout_id=NULL, checked_at=NULL, payer_phone=%s
                   WHERE id=%s AND bulk_order_id IS NULL AND bulk_stream_keys IS NULL
                   AND state IN ('ready','failed') RETURNING id""",
                (phone, order_id),
            ).fetchone()
        if reserved:
            request_payment(order_id, phone, settings, PRICE)

    def request_payment(order_id, phone, settings, amount, bulk=False):
        if not 0 < amount <= MAX_PAYMENT:
            raise ValueError("M-PESA payment exceeds the transaction limit.")
        callback = absolute(settings, "callback", token=signature("callback").dumps(order_id))
        state, checkout_id = "review", None
        try:
            # Preserve the established single-stream provider call.
            data = (settings.start(order_id, phone, callback, amount) if bulk
                    else settings.start(order_id, phone, callback))
            if str(data.get("ResponseCode")) == "0" and data.get("CheckoutRequestID"):
                state, checkout_id = "pending", data["CheckoutRequestID"]
            elif data.get("errorCode") and not data.get("CheckoutRequestID"):
                state = "failed"
        except (requests.RequestException, ValueError, KeyError):
            current_app.logger.warning("Daraja STK initiation needs review for licence %s", order_id)
        with db() as conn:
            conn.execute(
                "UPDATE terminal_stream_licenses SET state=%s, checkout_id=%s, payer_phone=%s WHERE id=%s",
                (state, checkout_id, phone, order_id),
            )
            if bulk:
                sync_bulk_streams(conn, order_id, state)

    schema_ready = False

    def ensure_schema():
        nonlocal schema_ready
        if not schema_ready:
            with db() as conn:
                conn.execute("SELECT pg_advisory_xact_lock(41823902)")
                conn.execute(SCHEMA)
            schema_ready = True

    reconcile_lock = threading.Lock()

    def refresh_pending(settings, keys):
        if not enabled(settings) or not reconcile_lock.acquire(blocking=False):
            return
        flask_app = current_app._get_current_object()

        def refresh():
            try:
                with flask_app.app_context():
                    with db() as conn:
                        orders = conn.execute(
                            """SELECT p.* FROM terminal_stream_licenses p
                               WHERE p.mode=%s AND p.state='pending' AND p.checkout_id IS NOT NULL
                                 AND (p.checked_at IS NULL OR p.checked_at < NOW()-INTERVAL '15 seconds')
                                 AND p.id IN (
                                   SELECT COALESCE(m.bulk_order_id,m.id)
                                   FROM terminal_stream_licenses m WHERE m.mode=%s AND m.stream_key=ANY(%s)
                                 )
                               ORDER BY p.checked_at NULLS FIRST LIMIT 8""",
                            (settings.mode, settings.mode, list(keys)),
                        ).fetchall()
                    for order in orders:
                        reconcile(order, settings)
            except Exception:
                flask_app.logger.exception("Could not refresh pending licence payments")
            finally:
                reconcile_lock.release()

        try:
            threading.Thread(target=refresh, daemon=True, name="licence-reconciliation").start()
        except RuntimeError:
            reconcile_lock.release()
            raise

    def stream_statuses(settings, keys):
        if not keys:
            return {}
        ensure_schema()
        with db() as conn:
            orders = conn.execute(
                """SELECT stream_key,state FROM terminal_stream_licenses
                    WHERE mode=%s AND stream_key=ANY(%s)""",
                (settings.mode, list(keys)),
            ).fetchall()
        if any(row["state"] == "pending" for row in orders):
            refresh_pending(settings, keys)
        states = {row["stream_key"]: row["state"] for row in orders}
        return {key: STATUS_LABELS.get(states.get(key, "ready"), "Payment under review") for key in keys}

    def admin_statuses(rows):
        settings = Daraja()
        keys = [stream_key(row) for row in rows]
        try:
            return stream_statuses(settings, keys)
        except (psycopg.Error, RuntimeError):
            current_app.logger.warning("Stream purchase status is unavailable", exc_info=True)
            return dict.fromkeys(keys, "Status unavailable")

    catalog_source = None
    catalog_data = ({}, set())

    def catalog():
        nonlocal catalog_source, catalog_data
        rows = assignments()
        if rows is not catalog_source:
            nodes = {"": {}}
            stations = set()
            for row in rows:
                labels = [row[field] for field in AREA[:4]]
                if not all(labels) or not row["stream"]:
                    continue
                parent = ""
                for depth, label in enumerate(labels, 1):
                    path = labels[:depth]
                    if depth == 4:
                        path.append(row["polling_station_code"])
                    key = hashlib.sha256(json.dumps(path).encode()).hexdigest()
                    display = label
                    if depth == 4 and row["polling_station_code"].isdigit():
                        display = f"{label} ({row['polling_station_code']})"
                    nodes.setdefault(parent, {})[key] = display
                    parent = key
                nodes.setdefault(parent, {})[stream_key(row)] = row["stream"]
                stations.add(parent)
            catalog_data = (nodes, stations)
            catalog_source = rows
        return catalog_data

    @bp.get("/locations")
    def locations():
        settings = Daraja()
        nodes, stations = catalog()
        parent = request.args.get("parent", "")
        options = nodes.get(parent, {})
        result = {"options": sorted(options.items(), key=lambda item: (item[1].casefold(), item[0]))}
        if parent in stations:
            result["statuses"] = stream_statuses(settings, list(options))
        return result

    @bp.route("/", methods=["GET", "POST"])
    def purchase():
        settings = config()
        error = None
        selection = {}
        if request.method == "POST":
            validate_form()
            selection = {field: request.form.get(field, "") for field in
                         ("county", "constituency", "ward", "station", "stream")}
            parent = ""
            valid_path = True
            nodes, _ = catalog()
            for key in selection.values():
                if key not in nodes.get(parent, {}):
                    valid_path = False
                    break
                parent = key
            email = request.form.get("email", "").strip()
            phone = normalize_phone(request.form.get("phone", ""))
            status_only = request.form.get("action") == "status"
            if not valid_path:
                error = "Select a county, constituency, ward, polling station and stream."
            elif not valid_email(email):
                error = "Enter a valid email address."
            elif not status_only and not confirmed_email(email):
                error = "Enter the same email address in both fields."
            elif not phone and not status_only:
                error = "Enter a valid Kenyan M-PESA number."
            else:
                key = selection["stream"]
                find_assignment(key)
                ensure_schema()
                with db() as conn:
                    if settings.mode == "sandbox" and not status_only:
                        conn.execute(
                            """INSERT INTO terminal_stream_licenses (id,mode,stream_key,email)
                               VALUES (%s,%s,%s,%s) ON CONFLICT (mode,stream_key) DO UPDATE
                               SET id=EXCLUDED.id,email=EXCLUDED.email,checkout_id=NULL,checked_at=NULL,payer_phone=NULL
                               WHERE terminal_stream_licenses.state IN ('ready','failed')
                                 AND terminal_stream_licenses.bulk_order_id IS NULL
                                 AND lower(terminal_stream_licenses.email)<>lower(EXCLUDED.email)""",
                            (secrets.token_hex(16), settings.mode, key, email),
                        )
                    order = conn.execute(
                        """SELECT COALESCE(bulk_order_id,id) AS id,email,state FROM terminal_stream_licenses
                           WHERE mode=%s AND stream_key=%s""", (settings.mode, key),
                    ).fetchone()
                if not order or order["email"].casefold() != email.casefold():
                    error = "Use the email associated with this stream or contact your administrator."
                elif status_only and order["state"] in AVAILABLE_STATES:
                    error = "There is no active purchase for this stream. Select it again to start checkout."
                else:
                    if not status_only and order["state"] in AVAILABLE_STATES:
                        start_payment(order["id"], phone, settings)
                    token = signature("invite").dumps(order["id"])
                    return redirect(url_for(".checkout", token=token), code=303)
        return render_template("stream_licence.html", page="purchase", amount=PRICE,
                               csrf=form_token(), error=error, mode=settings.mode, selection=selection,
                               email=request.form.get("email", ""), phone=request.form.get("phone", ""))

    def bulk_options(county, constituency, ward):
        nodes, _stations = catalog()
        if county not in nodes[""] or constituency not in nodes.get(county, {}):
            return {}
        wards = nodes.get(constituency, {})
        if ward and ward not in wards:
            return {}
        return {
            key: {"name": name, "ward": wards[ward_key], "station": station}
            for ward_key in ([ward] if ward else wards)
            for station_key, station in nodes.get(ward_key, {}).items()
            for key, name in nodes.get(station_key, {}).items()
        }

    @bp.get("/bulk-streams")
    def bulk_streams():
        settings = config()
        options = bulk_options(*(request.args.get(field, "") for field in ("county", "constituency", "ward")))
        statuses = stream_statuses(settings, list(options))
        return {"streams": [
            {"key": key, **row, "status": statuses[key]}
            for key, row in sorted(options.items(), key=lambda item: (
                item[1]["ward"].casefold(), item[1]["station"].casefold(), item[1]["name"].casefold(), item[0]
            ))
        ]}

    def start_bulk_payment(order, phone, settings):
        keys = order["bulk_stream_keys"]
        amount = order_amount(order)
        if amount > MAX_PAYMENT:
            return "This older checkout exceeds the payment limit. Select the streams again to split it."
        with db() as conn:
            parent = conn.execute(
                "SELECT state FROM terminal_stream_licenses WHERE id=%s FOR UPDATE",
                (order["id"],),
            ).fetchone()
            if not parent or parent["state"] != "ready":
                return "This payment already started. Reload to see its status."
            if settings.mode == "sandbox":
                conn.execute(
                    """INSERT INTO terminal_stream_licenses (id,mode,stream_key,email)
                       SELECT md5(%s || key),%s,key,%s FROM unnest(%s::text[]) AS streams(key)
                       ORDER BY key ON CONFLICT (mode,stream_key) DO NOTHING""",
                    (order["id"], settings.mode, order["email"], keys),
                )
            streams = conn.execute(
                """SELECT id,email,state,bulk_order_id FROM terminal_stream_licenses
                   WHERE mode=%s AND stream_key=ANY(%s) ORDER BY stream_key FOR UPDATE""",
                (settings.mode, keys),
            ).fetchall()
            if len(streams) != len(keys) or (settings.mode != "sandbox" and any(
                row["email"].casefold() != order["email"].casefold() for row in streams
            )):
                conn.rollback()
                return "Each selected stream must be available to the same approved email."
            if any(row["state"] not in AVAILABLE_STATES or row["bulk_order_id"] for row in streams):
                conn.rollback()
                return "A stream was purchased or has a payment in progress. Refresh the stream list."
            conn.execute(
                """UPDATE terminal_stream_licenses SET state='starting',bulk_order_id=%s,
                   id=CASE WHEN lower(email)<>lower(%s) THEN md5(%s || stream_key) ELSE id END,
                   email=%s,checkout_id=NULL,checked_at=NULL,payer_phone=NULL
                   WHERE mode=%s AND stream_key=ANY(%s)""",
                (order["id"], order["email"], order["id"], order["email"], settings.mode, keys),
            )
            conn.execute(
                "UPDATE terminal_stream_licenses SET state='starting',payer_phone=%s WHERE id=%s",
                (phone, order["id"]),
            )
        request_payment(order["id"], phone, settings, amount, bulk=True)
        return None

    @bp.route("/bulk", methods=["GET", "POST"])
    def bulk_purchase():
        settings = config()
        selection = {}
        keys = []
        error = None
        if request.method == "POST":
            validate_form()
            selection = {field: request.form.get(field, "") for field in ("county", "constituency", "ward")}
            options = bulk_options(**selection)
            keys = sorted(set(request.form.getlist("streams")))
            email = request.form.get("email", "").strip()
            phone = normalize_phone(request.form.get("phone", ""))
            if not keys or any(key not in options for key in keys):
                error = "Select one or more streams in the chosen constituency or ward."
            elif not valid_email(email) or not confirmed_email(email):
                error = "Enter and confirm a valid email address."
            elif not phone:
                error = "Enter a valid Kenyan M-PESA number."
            else:
                find_assignments(keys)
                ensure_schema()
                group = secrets.token_hex(16)
                payment_ids = []
                with db() as conn:
                    for start in range(0, len(keys), STREAMS_PER_PAYMENT):
                        order_id = secrets.token_hex(16)
                        payment_ids.append(order_id)
                        conn.execute(
                            """INSERT INTO terminal_stream_licenses
                               (id,mode,stream_key,email,bulk_stream_keys,payment_group,payer_phone)
                               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                            (order_id, settings.mode, "bulk:" + order_id, email,
                             keys[start:start + STREAMS_PER_PAYMENT], group, phone),
                        )
                first = load(payment_ids[0], settings)
                if len(payment_ids) == 1:
                    error = start_bulk_payment(first, phone, settings)
                if not error:
                    return redirect(url_for(".checkout", token=signature("invite").dumps(first["id"])), code=303)
        return render_template("stream_licence.html", page="bulk", amount=PRICE,
                               csrf=form_token(), mode=settings.mode, error=error, selection=selection,
                               keys=keys, email=request.form.get("email", ""), phone=request.form.get("phone", ""),
                               streams_per_payment=STREAMS_PER_PAYMENT)

    @bp.get("/admin/purchases")
    def purchases():
        if not admin_logged_in():
            return redirect(url_for("repository_admin_login", next=request.full_path))

        nodes, _ = catalog()
        fields = (
            ("county", "County", "All counties"),
            ("constituency", "Constituency", "All constituencies"),
            ("ward", "Ward", "All wards"),
            ("polling_station", "Polling Station", "All polling stations"),
        )
        parent = ""
        filters = []
        invalid = False
        for name, label, placeholder in fields:
            choices = nodes.get(parent, {}) if parent is not None else {}
            selected = request.args.get(name, "")
            if selected and selected not in choices:
                invalid = True
                selected = ""
            filters.append({
                "name": name, "label": label, "placeholder": placeholder, "selected": selected,
                "choices": sorted(choices.items(), key=lambda item: (item[1].casefold(), item[0])),
            })
            parent = selected or None

        rows = []
        if not invalid:
            selected_depth = sum(bool(field["selected"]) for field in filters)
            condition = ""
            params = ()
            if selected_depth:
                last_selected = filters[selected_depth - 1]["selected"]
                descendants = [last_selected]
                for _ in range(len(fields) + 1 - selected_depth):
                    descendants = [key for node in descendants for key in nodes.get(node, {})]
                condition = "AND (stream_key=ANY(%s::text[]) OR bulk_stream_keys && %s::text[])"
                params = (descendants, descendants)
            ensure_schema()
            with db() as conn:
                rows = conn.execute(
                    """SELECT mode,email,payer_phone,paid_at,checkout_id,
                              COALESCE(cardinality(bulk_stream_keys),1) AS stream_count
                       FROM terminal_stream_licenses
                       WHERE state='paid' AND bulk_order_id IS NULL
                    """ + condition + " ORDER BY paid_at DESC NULLS LAST,id DESC",
                    params,
                ).fetchall()
        return render_template("licence_purchases.html", purchases=rows, filters=filters, invalid_filters=invalid)

    @bp.route("/admin", methods=["GET", "POST"])
    def invite():
        if not admin_logged_in():
            return redirect(url_for("repository_admin_login", next=request.full_path))
        settings = config()
        key = request.values.get("stream_key", "")
        row = find_assignment(key)
        link = None
        error = None
        email = ""
        if request.method == "POST":
            validate_form()
            email = request.form.get("email", "").strip()
            if not valid_email(email):
                error = "Enter a valid official email address."
            elif not confirmed_email(email):
                error = "Enter the same email address in both fields."
            else:
                ensure_schema()
                with db() as conn:
                    order = conn.execute(
                        """INSERT INTO terminal_stream_licenses (id,mode,stream_key,email)
                           VALUES (%s,%s,%s,%s) ON CONFLICT (mode,stream_key) DO UPDATE
                           SET id=EXCLUDED.id,email=EXCLUDED.email,checkout_id=NULL,checked_at=NULL,payer_phone=NULL
                           WHERE terminal_stream_licenses.state='failed'
                             AND terminal_stream_licenses.bulk_order_id IS NULL
                             AND lower(terminal_stream_licenses.email)<>lower(EXCLUDED.email)
                           RETURNING id,email""", (secrets.token_hex(16), settings.mode, key, email),
                    ).fetchone()
                    if not order:
                        order = conn.execute(
                            "SELECT id,email FROM terminal_stream_licenses WHERE mode=%s AND stream_key=%s",
                            (settings.mode, key),
                        ).fetchone()
                    if order["email"].casefold() != email.casefold():
                        abort(409, "This stream already has a licence invitation for another email address.")
                link = absolute(settings, "checkout", token=signature("invite").dumps(order["id"]))
        return render_template("stream_licence.html", page="invite", row=row, link=link,
                               amount=PRICE, key=key, csrf=form_token(), mode=settings.mode,
                               email=email, error=error)

    @bp.route("/checkout/<token>", methods=["GET", "POST"])
    def checkout(token):
        settings = config()
        order_id = token_id(token, "invite")
        order = load(order_id, settings)
        if order["bulk_order_id"]:
            return redirect(url_for(".checkout", token=signature("invite").dumps(order["bulk_order_id"])), code=303)
        rows = order_rows(order)
        error = None
        if request.method == "POST":
            validate_form()
            if request.form.get("action") == "status":
                order = reconcile(order, settings)
            elif request.form.get("action") == "pay" and order["bulk_stream_keys"] and order["state"] == "ready":
                error = start_bulk_payment(order, order["payer_phone"], settings)
                if not error:
                    return redirect(url_for(".checkout", token=token), code=303)
            elif request.form.get("action") == "pay" and not order["bulk_stream_keys"] and order["state"] in AVAILABLE_STATES:
                phone = normalize_phone(request.form.get("phone", ""))
                if not phone:
                    error = "Enter a valid Kenyan M-PESA number."
                else:
                    start_payment(order_id, phone, settings)
                    return redirect(url_for(".checkout", token=token), code=303)
        if request.method == "GET" and order["state"] == "pending":
            refresh_pending(settings, order["bulk_stream_keys"] or [order["stream_key"]])
        payments = []
        if order["payment_group"]:
            with db() as conn:
                group_rows = conn.execute(
                    """SELECT id,state,cardinality(bulk_stream_keys) AS stream_count
                       FROM terminal_stream_licenses WHERE mode=%s AND payment_group=%s ORDER BY bulk_stream_keys[1],id""",
                    (settings.mode, order["payment_group"]),
                ).fetchall()
            payments = [{**row, "token": signature("invite").dumps(row["id"])} for row in group_rows]
        return render_template("stream_licence.html", page="checkout", rows=rows, order=order,
                               purchase_status=STATUS_LABELS.get(order["state"], "Payment under review"),
                               amount=order_amount(order), csrf=form_token(), error=error, mode=settings.mode,
                               payments=payments, price=PRICE)

    @bp.post("/callback/<token>")
    def callback(token):
        settings = config()
        order = load(token_id(token, "callback"), settings)
        data = request.get_json(silent=True)
        if isinstance(data, dict):
            body = data.get("Body")
            event = body.get("stkCallback") if isinstance(body, dict) else None
            if (isinstance(event, dict) and not order["bulk_order_id"] and order["checkout_id"]
                    and event.get("CheckoutRequestID") == order["checkout_id"]):
                reconcile(order, settings)
        return {"ResultCode": 0, "ResultDesc": "Accepted"}

    @bp.route("/claim/<token>", methods=["GET", "POST"])
    def claim(token):
        settings = config()
        order_id = token_id(token, "claim", max_age=7 * 24 * 3600)
        order = load(order_id, settings)
        if order["state"] != "paid" or order["bulk_order_id"]:
            abort(404)
        if order["claimed_at"]:
            abort(410, "These terminal credentials have already been retrieved.")
        rows = order_rows(order)
        credentials = None
        if request.method == "POST":
            validate_form()
            with db() as conn:
                claimed = conn.execute(
                    """UPDATE terminal_stream_licenses SET claimed_at=NOW()
                       WHERE id=%s AND state='paid' AND claimed_at IS NULL RETURNING id""",
                    (order_id,),
                ).fetchone()
                if not claimed:
                    abort(410, "These terminal credentials have already been retrieved.")
            credentials = [(row, [
                (role, row[id_field], row[password_field]) if settings.mode == "production"
                else (role, "SANDBOX", "DEMO ONLY") for role, id_field, password_field in ROLES
            ]) for row in rows]
        return render_template("stream_licence.html", page="claim", rows=rows, credentials=credentials,
                               csrf=form_token(), mode=settings.mode)

    app.register_blueprint(bp)
    app.jinja_env.globals.update(
        terminal_licence_stream_key=stream_key,
        terminal_licence_statuses=admin_statuses,
        terminal_licences_enabled=lambda: enabled(Daraja()),
    )
