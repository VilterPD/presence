#!/usr/bin/env python3
"""
presence_sync.py  (Mapping Refresh)

Purpose
-------
Refresh the *mapping table* (Absence <-> 3CX) in SQLite.

What it does:
- Fetches user lists from Absence (Hawk auth) and 3CX (XAPI OAuth client credentials).
- Keeps valid account links and matches new links by email or by an unambiguous double surname.
- Upserts a unified "users" record into SQLite, including:
    - absence_user_id / absence_email / absence_seen_at
    - threecx_user_id / threecx_email / extension / threecx_seen_at
    - display_name (best-effort)
- Writes a short run/event log to the DB.

What it does NOT do:
- It does NOT change 3CX presence/profile.
  That is handled by the runtime sync loop (presence.py).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from collections import Counter
from typing import Dict, List, Optional

import httpx
from mohawk import Sender

from db import DB, utc_now_iso


# -----------------------------
# Config helpers
# -----------------------------
def env_required(name: str) -> str:
    v = os.getenv(name, "").strip()
    if not v:
        raise SystemExit(f"[FATAL] Missing required env var: {name}")
    return v


def env(name: str, default: str) -> str:
    v = os.getenv(name, default)
    return (v or "").strip()


def env_int(name: str, default: int) -> int:
    v = os.getenv(name, "")
    if not v:
        return default
    try:
        return int(v)
    except ValueError:
        raise SystemExit(f"[FATAL] Env var {name} must be int, got: {v!r}")


def norm_email(s: Optional[str]) -> str:
    return (s or "").strip().lower()


# -----------------------------
# Absence client (Hawk)
# -----------------------------
class AbsenceClient:
    """
    Absence API uses Hawk. Hawk signs the request content, so we must use a deterministic JSON encoding.
    """

    def __init__(self, base_url: str, api_id: str, api_key: str, timeout_s: int = 20):
        self.base_url = base_url.rstrip("/")
        self.api_id = api_id
        self.api_key = api_key
        self.timeout = httpx.Timeout(timeout_s)

    def _hawk_header(self, url: str, method: str, content: bytes, content_type: str) -> str:
        sender = Sender(
            credentials={"id": self.api_id, "key": self.api_key, "algorithm": "sha256"},
            url=url,
            method=method.upper(),
            content=content,
            content_type=content_type,
        )
        return sender.request_header

    def post_json(self, path: str, payload: dict) -> dict:
        url = f"{self.base_url}{path}"

        # Deterministic encoding for Hawk signature
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": self._hawk_header(url, "POST", content=body, content_type="application/json"),
        }

        with httpx.Client(timeout=self.timeout) as client:
            r = client.post(url, headers=headers, content=body)
            r.raise_for_status()
            return r.json()

    def list_users(self, limit: int = 100) -> List[dict]:
        """
        Absence v2 listing:
          POST /api/v2/users { skip, limit, filter }

        We fetch all users page-by-page.
        """
        all_rows: List[dict] = []
        skip = 0

        while True:
            payload = {"skip": skip, "limit": limit, "filter": {}}
            data = self.post_json("/api/v2/users", payload)

            rows = data.get("data")
            if not isinstance(rows, list):
                raise ValueError("Absence user response has no data list")
            all_rows.extend(rows)

            if len(rows) < limit:
                break

            skip += limit
            if skip > 10000:  # safety valve
                raise ValueError("Absence user pagination exceeded its limit")

        return all_rows


# -----------------------------
# 3CX XAPI client (OAuth token)
# -----------------------------
class ThreeCXClient:

    def __init__(self, pbx_fqdn: str, client_id: str, client_secret: str, timeout_s: int = 20):
        self.pbx = pbx_fqdn.strip()
        self.client_id = client_id
        self.client_secret = client_secret
        self.timeout = httpx.Timeout(timeout_s)

    def token(self) -> str:
        url = f"https://{self.pbx}/connect/token"
        data = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "client_credentials",
        }

        with httpx.Client(timeout=self.timeout) as client:
            r = client.post(
                url,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=data,
                auth=(self.client_id, self.client_secret),
            )
            r.raise_for_status()
            j = r.json()

        tok = j.get("access_token") or ""
        if not tok:
            raise RuntimeError(f"3CX token response missing access_token: {j}")
        return tok

    def xapi_get(self, token: str, path_and_query: str) -> dict:
        url = f"https://{self.pbx}{path_and_query}"
        with httpx.Client(timeout=self.timeout) as client:
            r = client.get(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
            r.raise_for_status()
            return r.json()

    def list_users(self, token: str) -> List[dict]:
        """
        OData limit: $top max 100. Paginate using $skip.
        """
        all_rows: List[dict] = []
        top = 100
        skip = 0

        while True:
            q = (
                "/xapi/v1/Users"
                "?$select=Id,Number,EmailAddress,FirstName,LastName,DisplayName"
                f"&$top={top}&$skip={skip}"
            )
            j = self.xapi_get(token, q)
            rows = j.get("value")
            if not isinstance(rows, list):
                raise ValueError("3CX user response has no value list")
            all_rows.extend(rows)

            if len(rows) < top:
                break

            skip += top
            if skip > 10000:
                raise ValueError("3CX user pagination exceeded its limit")

        return all_rows


# -----------------------------
# Mapping helpers
# -----------------------------
def absence_account_id(user: dict) -> str:
    return str(user.get("_id") or user.get("id") or "").strip()


def threecx_account_id(user: dict) -> Optional[int]:
    try:
        return int(user.get("Id"))
    except (TypeError, ValueError):
        return None


def index_by_email(users: List[dict], field: str) -> Dict[str, dict]:
    emails = [norm_email(user.get(field)) for user in users]
    counts = Counter(emails)
    duplicates = sorted(email for email, count in counts.items() if email and count > 1)
    if duplicates:
        raise ValueError(f"Duplicate {field} addresses: {', '.join(duplicates)}")
    return {email: user for email, user in zip(emails, users) if email and counts[email] == 1}


PERSONAL_EMAIL = re.compile(r"([^\W\d_]+)\.([^\W\d_]+)(?:-([^\W\d_]+))?@([^@\s]+)")


def double_surname_match(first: str, second: str) -> bool:
    left = PERSONAL_EMAIL.fullmatch(first)
    right = PERSONAL_EMAIL.fullmatch(second)
    if not left or not right:
        return False
    first_name, last_name, second_surname, domain = left.groups()
    other_first, other_last, other_second, other_domain = right.groups()
    if (first_name, domain) != (other_first, other_domain):
        return False
    if second_surname and not other_second:
        return other_last in (last_name, second_surname)
    return bool(other_second and not second_surname and last_name in (other_last, other_second))


def mapping_rows(
    absence_users: List[dict], threecx_idx: Dict[str, dict], stored_users: List[sqlite3.Row]
) -> Dict[str, tuple[Optional[dict], Optional[dict]]]:
    ids = [absence_account_id(user) for user in absence_users]
    if not ids or any(not uid for uid in ids) or len(set(ids)) != len(ids):
        raise ValueError("Absence user list is empty or contains missing or duplicate IDs")
    threecx_ids = [threecx_account_id(user) for user in threecx_idx.values()]
    if not threecx_ids or None in threecx_ids or len(set(threecx_ids)) != len(threecx_ids):
        raise ValueError("3CX user list is empty or contains missing or duplicate IDs")
    absence_by_id = {uid: user for user in absence_users if (uid := absence_account_id(user))}
    absence_emails = {norm_email(user.get("email")) for user in absence_users}
    absence_idx = index_by_email(absence_users, "email")
    stored_by_email = {row["email"]: row for row in stored_users}
    stored_by_absence = {row["absence_user_id"]: row for row in stored_users if row["absence_user_id"]}
    stored_by_threecx = {
        row["threecx_user_id"]: row for row in stored_users if row["threecx_user_id"] is not None
    }
    linked_ids = {
        row["absence_user_id"] for row in stored_users
        if row["absence_user_id"] and (row["threecx_user_id"] is not None or row["extension"])
    }
    available = {
        email: user for email, user in absence_idx.items()
        if absence_account_id(user) and absence_account_id(user) not in linked_ids
    }
    matches = {}
    targets = {}
    for email, user in threecx_idx.items():
        uid = threecx_account_id(user)
        if uid is None:
            continue
        stored = stored_by_threecx.get(uid)
        canonical = stored["email"] if stored else email
        owner = stored_by_email.get(canonical)
        if owner and owner["threecx_user_id"] not in (None, uid):
            print(f"[WARN] Email {email} belongs to another stored 3CX account")
            continue
        targets[email] = canonical
        existing_id = stored["absence_user_id"] if stored else None
        if existing_id in absence_by_id:
            matches[email] = absence_by_id[existing_id]
            available.pop(norm_email(matches[email].get("email")), None)
        elif email in available:
            matches[email] = available.pop(email)

    candidates = {
        email: [other for other in available if double_surname_match(email, other)]
        for email in targets.keys() - matches.keys() - absence_emails
    }
    candidate_counts = Counter(other for options in candidates.values() for other in options)
    for email, options in sorted(candidates.items()):
        if len(options) == 1 and candidate_counts[options[0]] == 1:
            matches[email] = available.pop(options[0])
            print(f"[INFO] Matched {email} to {options[0]} by double surname")
        elif options:
            print(f"[WARN] Ambiguous double-surname match for {email}")

    rows = {canonical: (matches.get(email), threecx_idx[email]) for email, canonical in targets.items()}
    matched_ids = linked_ids | {absence_account_id(user) for user in matches.values()}
    for email, user in absence_idx.items():
        uid = absence_account_id(user)
        owner = stored_by_absence.get(uid)
        canonical = owner["email"] if owner else email
        existing = stored_by_email.get(canonical)
        if uid not in matched_ids and canonical not in rows and not (
            existing and (existing["threecx_user_id"] is not None or existing["extension"])
        ):
            rows[canonical] = (user, None)
    return rows


def display_name_from_parts(first: str, last: str, fallback: str = "") -> str:
    first = (first or "").strip()
    last = (last or "").strip()
    full = (first + " " + last).strip()
    return full or (fallback or "").strip()


# -----------------------------
# Main
# -----------------------------
def main() -> int:
    role = os.getenv("ROLE", "").strip().lower()
    if role in ("backup", "secondary", "standby"):
        print("[INFO] ROLE indicates standby mode; exiting.")
        return 0

    # Config
    db_path = env("DB_PATH", "/data/presence.db")
    timeout_s = env_int("HTTP_TIMEOUT_SECONDS", 20)

    absence_base = env("ABSENCE_BASE_URL", "https://app.absence.io")
    absence_id = env_required("ABSENCE_API_ID")
    absence_key = env_required("ABSENCE_API_KEY")

    pbx = env_required("THREECX_PBX_FQDN")
    threecx_id = env_required("THREECX_CLIENT_ID")
    threecx_secret = env_required("THREECX_CLIENT_SECRET")

    # DB (schema is idempotent)
    db = DB(db_path)
    db.ensure_schema()

    run_name = "mapping_refresh"
    db.log_event(source="sync", kind="mapping_refresh", message="started", ts=utc_now_iso())

    print("[INFO] presence_sync (mapping refresh) started")
    print(f"[INFO] DB_PATH={db_path}")
    print(f"[INFO] Absence={absence_base}")
    print(f"[INFO] 3CX={pbx}")

    try:
        # 1) Absence users
        a = AbsenceClient(absence_base, absence_id, absence_key, timeout_s=timeout_s)
        absence_users = a.list_users(limit=100)
        print(f"[OK] Absence users fetched: total={len(absence_users)}")

        # 2) 3CX users
        t = ThreeCXClient(pbx, threecx_id, threecx_secret, timeout_s=timeout_s)
        token = t.token()
        threecx_users = t.list_users(token)
        threecx_idx = index_by_email(threecx_users, "EmailAddress")
        print(f"[OK] 3CX users fetched: total={len(threecx_users)} with_email={len(threecx_idx)}")

        now = utc_now_iso()
        upserted = 0
        linked_absence = 0
        linked_threecx = 0

        with db.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            rows = mapping_rows(absence_users, threecx_idx, db.list_mapping_users(con))
            for email, (au, tu) in sorted(rows.items()):
                absence_user = au or {}
                threecx_user = tu or {}
                threecx_name = display_name_from_parts(
                    threecx_user.get("FirstName") or "",
                    threecx_user.get("LastName") or "",
                    fallback=threecx_user.get("DisplayName") or "",
                )
                absence_name = display_name_from_parts(
                    absence_user.get("firstName") or "",
                    absence_user.get("lastName") or "",
                    fallback=absence_user.get("name") or "",
                )

                db.upsert_user(
                    email=email,
                    display_name=threecx_name or absence_name or email,
                    is_active=1,
                    absence_user_id=absence_account_id(absence_user) or None,
                    absence_email=(absence_user.get("email") or email) if au else None,
                    absence_seen_at=now if au else None,
                    threecx_user_id=threecx_account_id(threecx_user),
                    threecx_email=threecx_user.get("EmailAddress"),
                    extension=str(threecx_user.get("Number") or "").strip() or None,
                    threecx_seen_at=now if tu else None,
                    connection=con,
                    move_absence=tu is not None,
                )
                upserted += 1
                linked_absence += int(au is not None)
                linked_threecx += int(tu is not None)

        db.run_ok(run_name, when=utc_now_iso())
        db.log_event(
            source="sync",
            kind="mapping_refresh",
            message=f"completed: upserted={upserted} linked_absence={linked_absence} linked_threecx={linked_threecx}",
        )

        print("[OK] mapping refresh completed")
        print(f"[INFO] upserted:       {upserted}")
        print(f"[INFO] linked absence: {linked_absence}")
        print(f"[INFO] linked 3cx:     {linked_threecx}")

        # Compact report: who is ready for presence.py
        rows = db.list_users_ready_for_sync()
        print(f"[INFO] users_ready_for_sync: {len(rows)}")
        if rows:
            print("---- READY (email -> ext / threecx_user_id / absence_user_id) ----")
            for r in rows:
                print(
                    f"{r['email']:<35} -> ext={str(r['extension'] or '-'):>4}  "
                    f"3cx_id={str(r['threecx_user_id'] or '-'):>4}  "
                    f"abs_id={str(r['absence_user_id'] or '-')}"
                )

        print("[OK] presence_sync finished successfully.")
        return 0

    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        db.run_error(run_name, err, when=utc_now_iso())
        db.log_event(source="sync", kind="error", message=err)
        print(f"[ERROR] mapping refresh failed: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
