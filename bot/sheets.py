"""Google Sheets sync for the personal-service bot.

Pushes unsynced rows from the local SQLite database (``leads`` and
``conversations``) to a Google Sheet so the founder can review them on any
device without opening a database file.

Setup (one-time)
-----------------
1. Go to https://console.cloud.google.com → create a project (or use an
   existing one).
2. Enable the *Google Sheets API* and the *Google Drive API* for that project.
3. Create a **service account**:
   IAM & Admin → Service Accounts → Create Service Account.
4. Download the **JSON key** for that service account (Credentials →
   Keys → Add Key → Create new key → JSON). Save it somewhere on the host,
   e.g. ``personal-bot/data/sheets-sa.json``.
5. In Google Sheets, create (or open) the spreadsheet that will hold leads.
   Share it with the service account's email
   (``xxxx@project-name.iam.gserviceaccount.com``) as an *editor*.
6. Copy the spreadsheet ID from the URL:
   ``https://docs.google.com/spreadsheets/d/<SPREADSHEET_ID>/...``
7. In ``.env`` set::

       GOOGLE_SHEETS_SPREADSHEET_ID=<SPREADSHEET_ID>
       GOOGLE_SHEETS_SA_PATH=data/sheets-sa.json

How the sync works
------------------
* The bot keeps a ``synced`` flag on every row in ``leads`` and
  ``conversations``.
* A background thread (started from ``app.py``) polls the DB every
  ``SHEETS_SYNC_INTERVAL`` seconds.
* For each batch of unsynced rows it opens (or creates) a sheet tab named
  ``Leads`` / ``Conversations`` in the target spreadsheet and appends the
  rows via the Sheets *batchUpdate* REST API.
* Once the API confirms the append, the rows are marked ``synced = 1`` so
  they are never re-sent.

The module is **purely additive** — if no spreadsheet ID is configured the
sync loop simply does nothing and logs a one-time notice.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

import requests

logger = logging.getLogger(__name__)

_GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
_SHEETS_API_BASE = "https://sheets.googleapis.com/v4/spreadsheets"
_SHEET_SCOPE = "https://www.googleapis.com/auth/spreadsheets"

#: Column headers the bot writes into the "Leads" tab.
LEAD_COLUMNS = [
    "id",
    "sender",
    "business_name",
    "interested_in",
    "budget",
    "urgency",
    "notes",
    "status",
    "created_at",
]

#: Column headers for the "Conversations" tab.
CONV_COLUMNS = [
    "id",
    "sender",
    "summary",
    "interested",
    "interested_in",
    "last_user_msg",
    "last_bot_reply",
    "created_at",
]


class SheetsError(Exception):
    """Raised when the Sheets API call fails irrecoverably."""


# ---------------------------------------------------------------------------
# Google OAuth (service-account JWT flow, no app-engine / gax needed)
# ---------------------------------------------------------------------------

class _ServiceAccountAuth:
    """Minimal JWT-Bearer auth for a Google service account.

    Uses only ``requests`` + the ``cryptography`` library (installed as a
    dependency of ``google-auth``) to sign the assertion. No GCP client
    library is required.
    """

    def __init__(self, sa_path: str | Path) -> None:
        self._path = Path(sa_path)
        if not self._path.exists():
            raise FileNotFoundError(
                f"Service-account JSON not found at {self._path}. "
                "Create one in Google Cloud Console and point "
                "GOOGLE_SHEETS_SA_PATH at it."
            )
        with self._path.open(encoding="utf-8") as fh:
            self._creds = json.load(fh)

        # Resolve the private key (PEM) and client email from the JSON.
        self._email: str = self._creds["client_email"]
        self._private_key: str = self._creds["private_key"]

        # Lazily-imported so the module can be imported even when
        # cryptography isn't installed yet (e.g. during a fresh clone).
        self._jwt_cache: tuple[str, float] | None = None  # (token, expires_at)

    def get_token(self) -> str:
        """Return a valid OAuth access token, refreshing it when needed."""
        # Reuse a cached token if it's still valid (> 30 s remaining).
        if self._jwt_cache:
            token, exp = self._jwt_cache
            if time.time() < exp - 30:
                return token

        # Build the JWT assertion.
        import jwt  # PyJWT

        now = int(time.time())
        payload = {
            "iss": self._email,
            "aud": _GOOGLE_TOKEN_URL,
            "iat": now,
            "exp": now + 3600,
            "scope": _SHEET_SCOPE,
        }
        # PyJWT needs the key in PEM form; Google's JSON stores it with \n
        # already decoded.
        encoded = jwt.encode(
            payload,
            self._private_key,
            algorithm="RS256",
            headers={"kid": self._creds.get("private_key_id", "")},
        )
        # PyJWT 2.x returns str; older versions returned bytes.
        if isinstance(encoded, bytes):
            encoded = encoded.decode("ascii")

        resp = requests.post(
            _GOOGLE_TOKEN_URL,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": encoded,
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        access_token: str = data["access_token"]
        expires_at = now + int(data.get("expires_in", 3600))
        self._jwt_cache = (access_token, expires_at)
        logger.debug("[sheets] refreshed OAuth token (expires in %ss)", data.get("expires_in"))
        return access_token


# ---------------------------------------------------------------------------
# Sheet helpers
# ---------------------------------------------------------------------------

def _sheet_id_for_row(row: dict[str, Any], columns: list[str]) -> list[Any]:
    """Project a DB row onto the sheet's column order."""
    return [row.get(col, "") for col in columns]


def _ensure_tab(resp_spreadsheet: dict, tab_name: str, auth: _ServiceAccountAuth) -> str:
    """Return the sheetId (as a string) for ``tab_name``, or create it if missing."""
    sheets = resp_spreadsheet.get("sheets", [])
    for tab in sheets:
        if tab.get("properties", {}).get("title") == tab_name:
            return str(tab["properties"]["sheetId"])
    
    # If the tab doesn't exist, create it using the API
    logger.warning(f"Tab '{tab_name}' not found. Creating it via API...")
    token = auth.get_token()
    
    # Get the spreadsheet metadata to find the spreadsheet ID
    spreadsheet_id = resp_spreadsheet.get("spreadsheetId", "")
    if not spreadsheet_id:
        raise SheetsError("Could not find spreadsheet ID in response.")
    
    # Use the API to add a new sheet
    add_request = {
        "requests": [
            {
                "addSheet": {
                    "properties": {
                        "title": tab_name,
                        "index": len(sheets)  # Add at the end
                    }
                }
            }
        ]
    }
    
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}:batchUpdate"
    resp = requests.post(
        url,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json=add_request,
        timeout=30
    )
    resp.raise_for_status()
    result = resp.json()
    
    # Find the new sheet in the result
    new_sheet_id = result.get("replies", [{}])[0].get("addSheet", {}).get("properties", {}).get("sheetId")
    if new_sheet_id is not None:
        return str(new_sheet_id)
    
    raise SheetsError(f"Failed to create tab '{tab_name}' in spreadsheet.")


def append_rows(
    auth: _ServiceAccountAuth,
    spreadsheet_id: str,
    tab_name: str,
    rows: list[list[Any]],
) -> int:
    """Append ``rows`` to ``tab_name`` and return the number of rows written.

    Raises :class:`SheetsError` on API failure.
    """
    if not rows:
        return 0

    token = auth.get_token()

    # Ensure the tab exists (creates it via API if missing).
    resp_spreadsheet = requests.get(
        f"{_SHEETS_API_BASE}/{spreadsheet_id}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
    )
    resp_spreadsheet.raise_for_status()
    _ensure_tab(resp_spreadsheet.json(), tab_name, auth)

    # Append all rows (header + data) in one call.
    # The Google Sheets API appValues endpoint automatically appends
    # below the last filled row, so headers won't duplicate if the
    # tab already has them — but we do send the header row each time
    # to keep things simple.  Use USER_ENTERED so dates stay dates.
    body = {"values": rows}
    url = (
        f"{_SHEETS_API_BASE}/{spreadsheet_id}/values/{tab_name}:append"
        "?valueInputOption=USER_ENTERED"
    )
    resp = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        json=body,
        timeout=30,
    )
    if resp.status_code == 400:
        # The 400 Bad Request from /values/{range}/append often means
        # the tab name contains special chars or the range is invalid.
        # Fall back to the sheetId-based endpoint.
        resp_spreadsheet2 = requests.get(
            f"{_SHEETS_API_BASE}/{spreadsheet_id}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=20,
        )
        sheet_id = _ensure_tab(resp_spreadsheet2.json(), tab_name, auth)
        url = (
            f"{_SHEETS_API_BASE}/{spreadsheet_id}/values/{sheet_id}:append"
            "?valueInputOption=USER_ENTERED"
        )
        resp = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json=body,
            timeout=30,
        )

    resp.raise_for_status()
    result = resp.json()
    written = int(result.get("updates", {}).get("updatedRows", len(rows)))
    return written



# ---------------------------------------------------------------------------
# Public sync API
# ---------------------------------------------------------------------------

def sync_leads(store, auth: _ServiceAccountAuth, spreadsheet_id: str) -> int:
    """Push all unsynced leads to the ``Leads`` tab. Returns count written."""
    unsynced = store.unsynced_leads(limit=200)
    if not unsynced:
        return 0

    header = [LEAD_COLUMNS]  # first row is the column header (idempotent)
    data = [_sheet_id_for_row(r, LEAD_COLUMNS) for r in unsynced]

    written = append_rows(auth, spreadsheet_id, "Leads", header + data)
    ids = [r["id"] for r in unsynced]
    store.mark_leads_synced(ids)
    logger.info("[sheets] synced %d leads → sheet '%s'", written, spreadsheet_id[:8])
    return written


def sync_conversations(store, auth: _ServiceAccountAuth, spreadsheet_id: str) -> int:
    """Push unsynced conversations to the ``Conversations`` tab."""
    unsynced = store.unsynced_conversations(limit=200)
    if not unsynced:
        return 0

    header = [CONV_COLUMNS]
    data = [_sheet_id_for_row(r, CONV_COLUMNS) for r in unsynced]
    written = append_rows(auth, spreadsheet_id, "Conversations", header + data)

    ids = [r["id"] for r in unsynced]
    store.mark_conversations_synced(ids)
    logger.info("[sheets] synced %d conversations → sheet '%s'", written, spreadsheet_id[:8])
    return written


def sheets_sync_loop(
    store,
    auth: _ServiceAccountAuth,
    spreadsheet_id: str,
    *,
    interval: float = 60.0,
    stop_event: threading.Event | None = None,
) -> None:
    """Background worker: periodically push unsynced rows to Google Sheets.

    Fails gracefully — a transient network error just logs a warning and
    retries on the next tick; the unsynced flag keeps the rows queued.
    """
    logger.info("[sheets] sync loop started (interval=%.0fs)", interval)
    while not (stop_event and stop_event.is_set()):
        try:
            sync_leads(store, auth, spreadsheet_id)
            sync_conversations(store, auth, spreadsheet_id)
        except SheetsError as exc:
            logger.warning("[sheets] sync error: %s", exc)
        except requests.RequestException as exc:
            logger.warning("[sheets] network error, will retry: %s", exc)
        except Exception as exc:  # pragma: no cover - keep loop alive
            logger.error("[sheets] unexpected error: %s", exc)
        # Sleep in small increments so stop_event is noticed quickly.
        for _ in range(int(interval)):
            if stop_event and stop_event.is_set():
                return
            time.sleep(1)
    logger.info("[sheets] sync loop stopped")
