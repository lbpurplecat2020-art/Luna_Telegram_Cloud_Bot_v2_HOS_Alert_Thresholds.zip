#!/usr/bin/env python3
"""Luna Telegram Cloud Bot.

Standalone Telegram bot for Geotab + HOS only.

It intentionally does not import the desktop Luna app. This makes it suitable
for cloud workers, VPS services, Docker containers, or always-on Python hosts.
"""
from __future__ import annotations

import json
import hashlib
import os
import re
import sqlite3
import sys
import time
import traceback
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


APP_NAME = "Luna Telegram Cloud Bot"
DB_PATH = Path(os.environ.get("LUNA_DB_PATH", "luna_cloud_bot.sqlite"))
LOG_PATH = Path(os.environ.get("LUNA_LOG_PATH", "luna_cloud_bot.log"))

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_CHAT_IDS = {
    item.strip()
    for item in os.environ.get("ALLOWED_CHAT_IDS", "").split(",")
    if item.strip()
}

MYGEOTAB_USERNAME = os.environ.get("MYGEOTAB_USERNAME", "").strip()
MYGEOTAB_PASSWORD = os.environ.get("MYGEOTAB_PASSWORD", "").strip()
MYGEOTAB_DATABASE = os.environ.get("MYGEOTAB_DATABASE", "").strip()

POLL_TIMEOUT_SECONDS = int(os.environ.get("POLL_TIMEOUT_SECONDS", "25"))
GEOTAB_REFRESH_SECONDS = int(os.environ.get("GEOTAB_REFRESH_SECONDS", "300"))
HOS_WARNING_MINUTES = int(os.environ.get("HOS_WARNING_MINUTES", "30"))
HOS_HEALTH_CHECK_MINUTES = int(os.environ.get("HOS_HEALTH_CHECK_MINUTES", "130"))
ALERT_REPEAT_SECONDS = int(os.environ.get("ALERT_REPEAT_SECONDS", "300"))
CYCLE_ALERT_MINUTES = int(os.environ.get("CYCLE_ALERT_MINUTES", str(15 * 60)))


def parse_threshold_list(env_name: str, default: str) -> list[int]:
    raw = os.environ.get(env_name, default)
    values: list[int] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            values.append(int(item))
        except ValueError:
            print(f"Ignoring invalid threshold value for {env_name}: {item}", flush=True)
    return sorted(set(values))


REST_ALERT_THRESHOLDS = parse_threshold_list("REST_ALERT_MINUTES", "60,30,15,5")
DRIVING_ALERT_THRESHOLDS = parse_threshold_list("DRIVING_ALERT_MINUTES", "120,60,30,5")
WORKDAY_ALERT_THRESHOLDS = parse_threshold_list("WORKDAY_ALERT_MINUTES", "120,60,30,5")


def log(message: str) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}"
    print(line, flush=True)
    try:
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:
        pass


def clean(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value != value:
        return ""
    return str(value).strip()


def canonical(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", " ", clean(value).casefold()).strip()


def html_escape(value: object) -> str:
    text = clean(value)
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def first_non_empty(values: list[object]) -> str:
    for value in values:
        text = clean(value)
        if text:
            return text
    return ""


def parse_float(value: object) -> float | None:
    text = clean(value)
    if not text:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def parse_duration_minutes(value: object) -> float | None:
    text = clean(value)
    if not text:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number > 1000:
            return number / 60
        if 0 <= number <= 24:
            return number * 60
        return number
    match = re.fullmatch(r"(\d+):(\d{1,2})(?::\d{1,2})?", text)
    if match:
        return int(match.group(1)) * 60 + int(match.group(2))
    hour_minute = re.fullmatch(r"(?:(\d+(?:\.\d+)?)\s*h(?:ours?)?)?\s*(?:(\d+(?:\.\d+)?)\s*m(?:in(?:utes?)?)?)?", text.casefold())
    if hour_minute and (hour_minute.group(1) or hour_minute.group(2)):
        return (float(hour_minute.group(1) or 0) * 60) + float(hour_minute.group(2) or 0)
    number = parse_float(text)
    if number is None:
        return None
    if number > 1000:
        return number / 60
    if 0 <= number <= 24:
        return number * 60
    return number


def format_duration(minutes: float | None) -> str:
    if minutes is None:
        return ""
    minutes = max(0, int(round(minutes)))
    hours, mins = divmod(minutes, 60)
    return f"{hours:02d}:{mins:02d}"


def nested_value(value: object, key_names: set[str]) -> object:
    if isinstance(value, dict):
        for key, item in value.items():
            if canonical(key) in key_names and clean(item):
                return item
        for item in value.values():
            found = nested_value(item, key_names)
            if clean(found):
                return found
    if isinstance(value, list):
        for item in value:
            found = nested_value(item, key_names)
            if clean(found):
                return found
    return ""


def nested_duration(value: object, key_names: set[str]) -> float | None:
    if isinstance(value, dict):
        for key, item in value.items():
            if canonical(key) in key_names:
                parsed = parse_duration_minutes(item)
                if parsed is not None:
                    return parsed
        for item in value.values():
            parsed = nested_duration(item, key_names)
            if parsed is not None:
                return parsed
    if isinstance(value, list):
        for item in value:
            parsed = nested_duration(item, key_names)
            if parsed is not None:
                return parsed
    return None


def entity_id(value: object) -> str:
    if isinstance(value, dict):
        return clean(value.get("id", ""))
    return clean(value)


def geotab_display_name(user: dict[str, object]) -> str:
    first_last = " ".join(
        part
        for part in (clean(user.get("firstName", "")), clean(user.get("lastName", "")))
        if part
    )
    if first_last:
        return first_last
    name = clean(user.get("name", ""))
    if name and "@" not in name:
        return name
    if name and "@" in name:
        local = name.split("@", 1)[0]
        return re.sub(r"[._+-]+", " ", local).strip().title()
    return entity_id(user.get("id", ""))


def duty_to_hos_status(raw_status: object, row: dict[str, str] | None = None) -> str:
    row = row or {}
    rest = parse_duration_minutes(row.get("Rest available", ""))
    driving = parse_duration_minutes(row.get("Driving available", ""))
    workday = parse_duration_minutes(row.get("Workday available", ""))
    if rest == 480 and driving in {0, 660} and workday in {0, 840}:
        return "Off Duty"

    key = canonical(raw_status)
    if not key:
        return ""
    if key in {"d", "drive", "driving"} or "driving" in key:
        return "Driving"
    if key in {"sb", "sleeper berth", "break", "rest", "taking break"} or "break" in key or "sleeper" in key:
        return "Break"
    if key in {"off", "off duty", "offline"} or "off duty" in key:
        return "Off Duty"
    if key in {"on", "on duty", "ym", "yard move"} or "on duty" in key or "yard" in key:
        return "On Duty"
    return clean(raw_status)


def lowest_hos_minutes(row: dict[str, str]) -> float:
    if canonical(duty_to_hos_status(row.get("HOS Status", ""), row)) == "off duty":
        return float("inf")
    values = [
        parse_duration_minutes(row.get("Rest available", "")),
        parse_duration_minutes(row.get("Driving available", "")),
        parse_duration_minutes(row.get("Workday available", "")),
    ]
    valid = [value for value in values if value is not None]
    return min(valid) if valid else float("inf")


def format_fuel(value: object) -> str:
    text = clean(value)
    if not text:
        return ""
    if "%" in text:
        return text
    number = parse_float(text)
    if number is None:
        return text
    if 0 <= number <= 1:
        return f"{round(number * 100)}%"
    if 0 <= number <= 100:
        return f"{round(number)}%"
    return text


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS chats (
              chat_id TEXT PRIMARY KEY,
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS snoozes (
              key TEXT PRIMARY KEY,
              until_ts REAL NOT NULL,
              action TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sent_alerts (
              key TEXT PRIMARY KEY,
              sent_ts REAL NOT NULL
            );
            """
        )
        self.conn.commit()

    def add_chat(self, chat_id: int | str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO chats(chat_id, created_at) VALUES (?, ?)",
            (str(chat_id), datetime.now(timezone.utc).isoformat()),
        )
        self.conn.commit()

    def chats(self) -> list[str]:
        rows = self.conn.execute("SELECT chat_id FROM chats ORDER BY created_at").fetchall()
        return [str(row["chat_id"]) for row in rows]

    def snooze(self, key: str, seconds: int, action: str) -> None:
        until_ts = time.time() + seconds
        self.conn.execute(
            "INSERT OR REPLACE INTO snoozes(key, until_ts, action, updated_at) VALUES (?, ?, ?, ?)",
            (key, until_ts, action, datetime.now(timezone.utc).isoformat()),
        )
        self.conn.commit()

    def is_snoozed(self, key: str) -> bool:
        row = self.conn.execute("SELECT until_ts FROM snoozes WHERE key = ?", (key,)).fetchone()
        if not row:
            return False
        if float(row["until_ts"]) > time.time():
            return True
        self.conn.execute("DELETE FROM snoozes WHERE key = ?", (key,))
        self.conn.commit()
        return False

    def recently_sent(self, key: str) -> bool:
        row = self.conn.execute("SELECT sent_ts FROM sent_alerts WHERE key = ?", (key,)).fetchone()
        if not row:
            return False
        return float(row["sent_ts"]) + ALERT_REPEAT_SECONDS > time.time()

    def mark_sent(self, key: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO sent_alerts(key, sent_ts) VALUES (?, ?)",
            (key, time.time()),
        )
        self.conn.commit()


class TelegramClient:
    def __init__(self, token: str) -> None:
        self.base_url = f"https://api.telegram.org/bot{token}/"

    def call(self, method: str, payload: dict[str, Any] | None = None, timeout: int = 60) -> dict[str, Any]:
        request = urllib.request.Request(
            self.base_url + method,
            data=json.dumps(payload or {}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Telegram {method} failed: HTTP {exc.code}: {detail}") from exc
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {data}")
        return data

    def send_message(self, chat_id: str | int, text: str, reply_markup: dict[str, Any] | None = None) -> None:
        chunks = split_message(text)
        for index, chunk in enumerate(chunks):
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            if reply_markup and index == len(chunks) - 1:
                payload["reply_markup"] = reply_markup
            self.call("sendMessage", payload)

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> None:
        self.call("answerCallbackQuery", {"callback_query_id": callback_query_id, "text": text})


def split_message(text: str, limit: int = 3800) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in text.splitlines():
        if current and current_len + len(line) + 1 > limit:
            chunks.append("\n".join(current))
            current = []
            current_len = 0
        current.append(line)
        current_len += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return chunks


@dataclass
class GeotabSnapshot:
    created_at: datetime
    devices: list[dict[str, str]]
    hos_rows: list[dict[str, str]]
    diagnostics: list[str]


class GeotabClient:
    def __init__(self) -> None:
        self.snapshot: GeotabSnapshot | None = None
        self.last_refresh = 0.0

    def refresh(self, force: bool = False) -> GeotabSnapshot:
        if self.snapshot and not force and time.time() - self.last_refresh < GEOTAB_REFRESH_SECONDS:
            return self.snapshot
        snapshot = self._load_snapshot()
        self.snapshot = snapshot
        self.last_refresh = time.time()
        return snapshot

    def _load_snapshot(self) -> GeotabSnapshot:
        diagnostics: list[str] = []

        def note(message: str) -> None:
            diagnostics.append(message)
            log("Geotab: " + message)

        missing = [
            name
            for name, value in (
                ("MYGEOTAB_USERNAME", MYGEOTAB_USERNAME),
                ("MYGEOTAB_PASSWORD", MYGEOTAB_PASSWORD),
                ("MYGEOTAB_DATABASE", MYGEOTAB_DATABASE),
            )
            if not value
        ]
        if missing:
            note("Missing Geotab environment variables: " + ", ".join(missing))
            return GeotabSnapshot(datetime.now(), [], [], diagnostics)

        try:
            import mygeotab  # type: ignore[import-not-found]
        except Exception as exc:
            note(f"mygeotab import failed: {exc}")
            return GeotabSnapshot(datetime.now(), [], [], diagnostics)

        try:
            api = mygeotab.API(
                username=MYGEOTAB_USERNAME,
                password=MYGEOTAB_PASSWORD,
                database=MYGEOTAB_DATABASE,
            )
            api.authenticate()
            note(f"Authenticated to MyGeotab database {MYGEOTAB_DATABASE}.")
        except Exception as exc:
            note(f"MyGeotab authentication failed: {exc}")
            return GeotabSnapshot(datetime.now(), [], [], diagnostics)

        users = self._get_users(api, note)
        devices = self._get_devices(api, users, note)
        duty_rows = self._get_duty_rows(api, users, note)
        availability_rows = self._get_hos_availability(api, users, duty_rows, note)
        hos_rows = merge_hos_rows(availability_rows, duty_rows)
        return GeotabSnapshot(datetime.now(), devices, hos_rows, diagnostics)

    def _get_users(self, api: Any, note) -> dict[str, str]:
        try:
            rows = api.get("User", resultsLimit=10000)
        except Exception as exc:
            note(f"User fetch failed: {exc}")
            return {}
        lookup: dict[str, str] = {}
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            user_id = entity_id(row.get("id", ""))
            if user_id:
                lookup[user_id] = geotab_display_name(row)
        note(f"Fetched User records: {len(lookup)}")
        return lookup

    def _get_devices(self, api: Any, users: dict[str, str], note) -> list[dict[str, str]]:
        try:
            devices = api.get("Device")
        except Exception as exc:
            note(f"Device fetch failed: {exc}")
            return []
        device_by_id: dict[str, dict[str, object]] = {}
        for device in devices or []:
            if isinstance(device, dict):
                device_by_id[entity_id(device.get("id", ""))] = device

        status_by_device: dict[str, dict[str, object]] = {}
        try:
            statuses = api.get("DeviceStatusInfo")
            for status in statuses or []:
                if isinstance(status, dict):
                    device_id = entity_id(status.get("device", ""))
                    if device_id:
                        status_by_device[device_id] = status
            note(f"Fetched DeviceStatusInfo rows: {len(status_by_device)}")
        except Exception as exc:
            note(f"DeviceStatusInfo fetch failed: {exc}")

        fuel_by_device = self._get_fuel_by_device(api, note)
        rows: list[dict[str, str]] = []
        for device_id, device in device_by_id.items():
            status = status_by_device.get(device_id, {})
            coordinate = status.get("coordinate", {}) if isinstance(status, dict) else {}
            if not isinstance(coordinate, dict):
                coordinate = {}
            driver_id = entity_id(
                status.get("driver", "")
                or status.get("currentDriver", "")
                or status.get("user", "")
            ) if isinstance(status, dict) else ""
            lat = clean(coordinate.get("y", ""))
            lon = clean(coordinate.get("x", ""))
            rows.append(
                {
                    "Status": "Live" if status else "Device only",
                    "Device Name": clean(device.get("name", "")),
                    "Device ID": device_id,
                    "VIN": clean(device.get("vehicleIdentificationNumber", "")),
                    "Serial Number": clean(device.get("serialNumber", "")),
                    "License Plate": clean(device.get("licensePlate", "")),
                    "Driver": users.get(driver_id, driver_id),
                    "Latitude": lat,
                    "Longitude": lon,
                    "Coordinate": f"{lat}, {lon}".strip(", "),
                    "Speed": clean(status.get("speed", "")) if isinstance(status, dict) else "",
                    "Bearing": clean(status.get("bearing", "")) if isinstance(status, dict) else "",
                    "Fuel": fuel_by_device.get(device_id, ""),
                    "Date Time": clean(status.get("dateTime", "")) if isinstance(status, dict) else "",
                }
            )
        rows.sort(key=lambda row: (0 if row["Status"] == "Live" else 1, canonical(row["Device Name"])))
        note(f"Fetched Device records: {len(rows)}")
        return rows

    def _get_fuel_by_device(self, api: Any, note) -> dict[str, str]:
        diagnostic_ids = [
            "DiagnosticFuelLevelId",
            "DiagnosticFuelLevelPercentageId",
            "DiagnosticFuelTankLevelId",
            "DiagnosticDeviceFuelLevelId",
        ]
        try:
            diagnostics = api.get("Diagnostic", resultsLimit=5000)
            for diagnostic in diagnostics or []:
                if not isinstance(diagnostic, dict):
                    continue
                name = canonical(diagnostic.get("name", ""))
                diagnostic_id = entity_id(diagnostic.get("id", ""))
                if diagnostic_id and "fuel" in name and any(token in name for token in ("level", "tank", "percent", "remaining")):
                    diagnostic_ids.append(diagnostic_id)
        except Exception as exc:
            note(f"Diagnostic lookup failed; using known fuel diagnostics only: {exc}")

        fuel_by_device: dict[str, str] = {}
        seen_at: dict[str, str] = {}
        for diagnostic_id in dict.fromkeys(diagnostic_ids):
            try:
                rows = api.get(
                    "StatusData",
                    search={"diagnosticSearch": {"id": diagnostic_id}},
                    resultsLimit=5000,
                )
            except Exception:
                continue
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                device_id = entity_id(row.get("device", ""))
                timestamp = first_non_empty([row.get("dateTime", ""), row.get("date", "")])
                if not device_id or (fuel_by_device.get(device_id) and timestamp <= seen_at.get(device_id, "")):
                    continue
                fuel = format_fuel(row.get("data", ""))
                if fuel:
                    fuel_by_device[device_id] = fuel
                    seen_at[device_id] = timestamp
        if fuel_by_device:
            note(f"Fetched fuel rows for devices: {len(fuel_by_device)}")
        return fuel_by_device

    def _get_duty_rows(self, api: Any, users: dict[str, str], note) -> list[dict[str, str]]:
        since = datetime.utcnow() - timedelta(hours=36)
        try:
            logs = api.get("DutyStatusLog", search={"fromDate": since.isoformat()}, resultsLimit=5000)
        except Exception as exc:
            note(f"DutyStatusLog fetch failed: {exc}")
            return []
        latest: dict[str, tuple[str, dict[str, object]]] = {}
        for row in logs or []:
            if not isinstance(row, dict):
                continue
            driver_id = entity_id(row.get("driver", "") or row.get("user", "") or row.get("employee", ""))
            if not driver_id:
                continue
            timestamp = first_non_empty([row.get("dateTime", ""), row.get("start", ""), row.get("eventDateTime", "")])
            existing = latest.get(driver_id)
            if existing is None or timestamp > existing[0]:
                latest[driver_id] = (timestamp, row)

        output: list[dict[str, str]] = []
        for driver_id, (timestamp, row) in latest.items():
            raw = first_non_empty([row.get("status", ""), row.get("dutyStatus", ""), row.get("state", ""), row.get("eventType", "")])
            output.append(
                {
                    "Driver ID": driver_id,
                    "Driver": users.get(driver_id, driver_id),
                    "Geotab Duty Status": raw,
                    "Geotab Duty Status Time": timestamp,
                    "HOS Status": duty_to_hos_status(raw),
                }
            )
        note(f"Fetched latest DutyStatusLog rows: {len(output)}")
        return output

    def _get_hos_availability(self, api: Any, users: dict[str, str], duty_rows: list[dict[str, str]], note) -> list[dict[str, str]]:
        duty_by_id = {row["Driver ID"]: row for row in duty_rows if row.get("Driver ID")}
        object_names = ["DutyStatusAvailability", "HosAvailability", "UserHosAvailability", "Availability"]
        errors: list[str] = []
        for object_name in object_names:
            try:
                rows = api.get(object_name, resultsLimit=5000)
            except Exception as exc:
                errors.append(f"{object_name}: {exc}")
                continue
            output: list[dict[str, str]] = []
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                driver_id = entity_id(row.get("driver", "") or row.get("user", ""))
                if not driver_id:
                    continue
                duty = duty_by_id.get(driver_id, {})
                raw_status = clean(duty.get("Geotab Duty Status", ""))
                rest = nested_duration(row, {"restavailable", "breakavailable", "rest", "break", "timeuntilbreak"})
                driving = nested_duration(row, {"drivingavailable", "driveavailable", "availabledrivingtime", "driving", "drive"})
                workday = nested_duration(row, {"workdayavailable", "dutyavailable", "ondutyavailable", "availabledutytime", "shiftavailable", "workday"})
                cycle = nested_duration(row, {"cycleavailable", "availablecycletime", "cycle"})
                output_row = {
                    "Driver ID": driver_id,
                    "Driver": users.get(driver_id, driver_id),
                    "HOS Status": "",
                    "Geotab Duty Status": raw_status,
                    "Geotab Duty Status Time": clean(duty.get("Geotab Duty Status Time", "")),
                    "Rest available": format_duration(rest),
                    "Driving available": format_duration(driving),
                    "Workday available": format_duration(workday),
                    "Cycle available": format_duration(cycle),
                    "Source": object_name,
                }
                output_row["HOS Status"] = duty_to_hos_status(raw_status, output_row)
                output.append(output_row)
            if output:
                note(f"Fetched HOS availability from {object_name}: {len(output)}")
                return output
        if errors:
            note("HOS availability objects unavailable: " + " | ".join(errors[-3:]))
        return []


def merge_hos_rows(availability_rows: list[dict[str, str]], duty_rows: list[dict[str, str]]) -> list[dict[str, str]]:
    by_id: dict[str, dict[str, str]] = {}
    for row in duty_rows:
        driver_id = row.get("Driver ID", "")
        if driver_id:
            by_id[driver_id] = dict(row)
    for row in availability_rows:
        driver_id = row.get("Driver ID", "")
        merged = dict(by_id.get(driver_id, {}))
        merged.update({key: value for key, value in row.items() if clean(value)})
        if not merged.get("HOS Status"):
            merged["HOS Status"] = duty_to_hos_status(merged.get("Geotab Duty Status", ""), merged)
        by_id[driver_id] = merged
    rows = list(by_id.values())
    rows.sort(key=lambda row: (lowest_hos_minutes(row), canonical(row.get("Driver", ""))))
    return rows


def main_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "HOS", "callback_data": "cmd:hos"},
                {"text": "Warnings", "callback_data": "cmd:warnings"},
            ],
            [
                {"text": "Geotab", "callback_data": "cmd:geotab"},
                {"text": "Refresh", "callback_data": "cmd:refresh"},
            ],
        ]
    }


def warning_keyboard(alert_key: str, action_group: str) -> dict[str, Any]:
    if action_group == "rest":
        buttons = [
            {"text": "Driver took break", "callback_data": f"ack:break:{alert_key}"},
            {"text": "Ignore 30m", "callback_data": f"snooze:ignore30:{alert_key}"},
        ]
    elif action_group == "driving":
        buttons = [
            {"text": "Driver used Adverse", "callback_data": f"ack:adverse:{alert_key}"},
            {"text": "Ignore 30m", "callback_data": f"snooze:ignore30:{alert_key}"},
        ]
    elif action_group == "workday":
        buttons = [
            {"text": "Driver used 16h Exemption", "callback_data": f"ack:16h:{alert_key}"},
            {"text": "Ignore 30m", "callback_data": f"snooze:ignore30:{alert_key}"},
        ]
    elif action_group == "cycle":
        buttons = [
            {"text": "Ignore 10h", "callback_data": f"snooze:ignore10h:{alert_key}"},
        ]
    else:
        buttons = [
            {"text": "Ignore 30m", "callback_data": f"snooze:ignore30:{alert_key}"},
        ]
    return {"inline_keyboard": [buttons]}


class LunaCloudBot:
    def __init__(self) -> None:
        if not TELEGRAM_BOT_TOKEN:
            raise SystemExit("Missing TELEGRAM_BOT_TOKEN environment variable.")
        self.telegram = TelegramClient(TELEGRAM_BOT_TOKEN)
        self.store = StateStore(DB_PATH)
        self.geotab = GeotabClient()
        self.offset = 0
        self.last_alert_scan = 0.0

    def is_allowed(self, chat_id: int | str) -> bool:
        if not ALLOWED_CHAT_IDS:
            return True
        return str(chat_id) in ALLOWED_CHAT_IDS

    def help_text(self) -> str:
        return "\n".join(
            [
                f"<b>{APP_NAME}</b>",
                "Cloud scope: Geotab API + HOS only.",
                "",
                "/whoami - show your Telegram chat ID",
                "/geotab - live truck summary",
                "/hos - HOS availability sorted by lowest Rest/Driving/Workday",
                "/warnings - HOS warnings",
                "/health - 2h10m HOS health check",
                "/driver name_or_unit - search driver or truck",
                "/refresh - force fresh Geotab pull",
            ]
        )

    def format_geotab(self) -> str:
        snapshot = self.geotab.refresh()
        live = sum(1 for row in snapshot.devices if row.get("Status") == "Live")
        moving = sum(1 for row in snapshot.devices if parse_float(row.get("Speed", "")) and (parse_float(row.get("Speed", "")) or 0) > 1)
        lines = [
            "<b>Geotab Live</b>",
            f"Snapshot: {snapshot.created_at.strftime('%m/%d/%Y %H:%M:%S')}",
            f"Live: <b>{live}</b> | Moving: <b>{moving}</b> | Total: <b>{len(snapshot.devices)}</b>",
            "",
        ]
        for row in snapshot.devices[:20]:
            lines.append(
                f"- <b>{html_escape(row.get('Device Name'))}</b> | {html_escape(row.get('Status'))} | "
                f"{html_escape(row.get('Speed')) or '-'} mph | Fuel {html_escape(row.get('Fuel')) or '-'} | "
                f"{html_escape(row.get('Driver')) or '-'} | {html_escape(row.get('Coordinate')) or '-'}"
            )
        if snapshot.diagnostics:
            lines.extend(["", "<b>Diagnostics</b>"])
            lines.extend(f"- {html_escape(item)}" for item in snapshot.diagnostics[-5:])
        return "\n".join(lines)

    def format_hos(self) -> str:
        snapshot = self.geotab.refresh()
        lines = [
            "<b>HOS Availability</b>",
            f"Sorted by lowest active Rest/Driving/Workday.",
            "",
        ]
        if not snapshot.hos_rows:
            lines.append("No HOS rows returned. Check Geotab permissions for HOS availability and DutyStatusLog.")
            return "\n".join(lines)
        for row in snapshot.hos_rows[:30]:
            lines.append(
                f"- <b>{html_escape(row.get('Driver'))}</b> | {html_escape(row.get('HOS Status')) or '-'} | "
                f"Raw {html_escape(row.get('Geotab Duty Status')) or '-'} | "
                f"Rest {html_escape(row.get('Rest available')) or '-'} | "
                f"Drive {html_escape(row.get('Driving available')) or '-'} | "
                f"Workday {html_escape(row.get('Workday available')) or '-'}"
            )
        return "\n".join(lines)

    def hos_warnings(self) -> list[dict[str, str]]:
        snapshot = self.geotab.refresh()
        warnings: list[dict[str, str]] = []

        def reached_threshold(minutes: float | None, thresholds: list[int]) -> int | None:
            if minutes is None:
                return None
            for threshold in thresholds:
                if minutes <= threshold:
                    return threshold
            return None

        for row in snapshot.hos_rows:
            hos_status = duty_to_hos_status(row.get("Geotab Duty Status", "") or row.get("HOS Status", ""), row)
            status_key = canonical(hos_status)
            if status_key == "off duty":
                continue

            alert_specs = [
                ("Rest available", "Break Violation", "rest", REST_ALERT_THRESHOLDS),
                ("Driving available", "Driving Hours Violation", "driving", DRIVING_ALERT_THRESHOLDS),
                ("Workday available", "ON DUTY Violation", "workday", WORKDAY_ALERT_THRESHOLDS),
            ]
            for column, label, action_group, thresholds in alert_specs:
                minutes = parse_duration_minutes(row.get(column, ""))
                threshold = reached_threshold(minutes, thresholds)
                if threshold is None:
                    continue
                key = self.alert_key(row, column, threshold)
                warnings.append(
                    {
                        "key": key,
                        "Driver": row.get("Driver", ""),
                        "Column": column,
                        "Violation": label,
                        "Available": format_duration(minutes),
                        "Threshold": format_duration(threshold),
                        "Action Group": action_group,
                        "Raw": row.get("Geotab Duty Status", ""),
                    }
                )
            cycle_minutes = parse_duration_minutes(row.get("Cycle available", ""))
            if status_key in {"driving", "on duty"} and cycle_minutes is not None and cycle_minutes < CYCLE_ALERT_MINUTES:
                key = self.alert_key(row, "Cycle available", CYCLE_ALERT_MINUTES)
                warnings.append(
                    {
                        "key": key,
                        "Driver": row.get("Driver", ""),
                        "Column": "Cycle available",
                        "Violation": "Cycle available under 15 hours",
                        "Available": format_duration(cycle_minutes),
                        "Threshold": format_duration(CYCLE_ALERT_MINUTES),
                        "Action Group": "cycle",
                        "Raw": row.get("Geotab Duty Status", ""),
                    }
                )
        warnings.sort(key=lambda row: (parse_duration_minutes(row["Available"]) or 0, canonical(row["Driver"])))
        return warnings

    def format_warnings(self) -> str:
        warnings = self.hos_warnings()
        lines = ["<b>HOS Warnings</b>"]
        active = [row for row in warnings if not self.store.is_snoozed(row["key"])]
        if not active:
            lines.append("No active warnings.")
            return "\n".join(lines)
        for row in active[:30]:
            lines.append(
                f"- <b>{html_escape(row['Driver'])}</b> | {html_escape(row['Violation'])} | "
                f"{html_escape(row['Column'])}: <b>{html_escape(row['Available'])}</b> "
                f"(threshold {html_escape(row.get('Threshold', ''))}) | Raw {html_escape(row['Raw']) or '-'}"
            )
        return "\n".join(lines)

    def format_health(self) -> str:
        snapshot = self.geotab.refresh()
        rows: list[tuple[float, dict[str, str], str]] = []
        for row in snapshot.hos_rows:
            if canonical(duty_to_hos_status(row.get("HOS Status", ""), row)) == "off duty":
                continue
            for column in ("Driving available", "Workday available"):
                minutes = parse_duration_minutes(row.get(column, ""))
                if minutes is not None and minutes <= HOS_HEALTH_CHECK_MINUTES:
                    rows.append((minutes, row, column))
        rows.sort(key=lambda item: (item[0], canonical(item[1].get("Driver", ""))))
        lines = [f"<b>Driver Trip HOS Health Check under {format_duration(HOS_HEALTH_CHECK_MINUTES)}</b>"]
        if not rows:
            lines.append("No health checks due.")
            return "\n".join(lines)
        for minutes, row, column in rows[:30]:
            lines.append(
                f"- <b>{html_escape(row.get('Driver'))}</b> | {html_escape(column)}: "
                f"<b>{format_duration(minutes)}</b> | {html_escape(row.get('HOS Status')) or '-'}"
            )
        return "\n".join(lines)

    def format_driver(self, query: str) -> str:
        snapshot = self.geotab.refresh()
        q = canonical(query)
        lines = [f"<b>Search: {html_escape(query)}</b>"]
        hos = [row for row in snapshot.hos_rows if q and q in canonical(row.get("Driver", ""))]
        devices = [
            row for row in snapshot.devices
            if q and any(q in canonical(row.get(column, "")) for column in ("Driver", "Device Name", "License Plate", "VIN", "Serial Number"))
        ]
        if hos:
            lines.append("\n<b>HOS</b>")
            for row in hos[:10]:
                lines.append(
                    f"- {html_escape(row.get('Driver'))} | {html_escape(row.get('HOS Status')) or '-'} | "
                    f"Rest {html_escape(row.get('Rest available')) or '-'} | "
                    f"Drive {html_escape(row.get('Driving available')) or '-'} | "
                    f"Workday {html_escape(row.get('Workday available')) or '-'}"
                )
        if devices:
            lines.append("\n<b>Geotab</b>")
            for row in devices[:10]:
                lines.append(
                    f"- {html_escape(row.get('Device Name'))} | Driver {html_escape(row.get('Driver')) or '-'} | "
                    f"{html_escape(row.get('Status'))} | {html_escape(row.get('Speed')) or '-'} mph | "
                    f"Fuel {html_escape(row.get('Fuel')) or '-'} | {html_escape(row.get('Coordinate')) or '-'}"
                )
        if len(lines) == 1:
            lines.append("No match found.")
        return "\n".join(lines)

    def alert_key(self, row: dict[str, str], column: str, threshold: float) -> str:
        raw_key = "|".join(
            [
                canonical(row.get("Driver", "")),
                canonical(row.get("Driver ID", "")),
                canonical(column),
                str(int(threshold)),
            ]
        )
        return "hos:" + hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:18]

    def scan_and_send_alerts(self) -> None:
        if time.time() - self.last_alert_scan < 60:
            return
        self.last_alert_scan = time.time()
        warnings = self.hos_warnings()
        chats = sorted(set(self.store.chats()) | ALLOWED_CHAT_IDS)
        if not chats:
            return
        for warning in warnings:
            key = warning["key"]
            if self.store.is_snoozed(key) or self.store.recently_sent(key):
                continue
            text = (
                f"<b>HOS WARNING</b>\n"
                f"Driver: <b>{html_escape(warning['Driver'])}</b>\n"
                f"Alert: {html_escape(warning['Violation'])}\n"
                f"{html_escape(warning['Column'])}: <b>{html_escape(warning['Available'])}</b>\n"
                f"Threshold: {html_escape(warning.get('Threshold', ''))}\n"
                f"Raw Geotab Status: {html_escape(warning['Raw']) or '-'}"
            )
            for chat_id in chats:
                if self.is_allowed(chat_id):
                    self.telegram.send_message(chat_id, text, warning_keyboard(key, warning.get("Action Group", "")))
            self.store.mark_sent(key)

    def handle_command(self, chat_id: int, text: str) -> None:
        command, _, argument = text.strip().partition(" ")
        command = command.lower()
        if command in {"/start", "/help"}:
            self.store.add_chat(chat_id)
            self.telegram.send_message(chat_id, self.help_text(), main_keyboard())
        elif command == "/whoami":
            self.telegram.send_message(chat_id, f"Your Telegram chat ID is:\n<code>{chat_id}</code>")
        elif command == "/geotab":
            self.telegram.send_message(chat_id, self.format_geotab(), main_keyboard())
        elif command == "/hos":
            self.telegram.send_message(chat_id, self.format_hos(), main_keyboard())
        elif command == "/warnings":
            self.telegram.send_message(chat_id, self.format_warnings(), main_keyboard())
        elif command == "/health":
            self.telegram.send_message(chat_id, self.format_health(), main_keyboard())
        elif command == "/refresh":
            self.geotab.refresh(force=True)
            self.telegram.send_message(chat_id, "Fresh Geotab/HOS snapshot loaded.", main_keyboard())
        elif command == "/driver" and argument.strip():
            self.telegram.send_message(chat_id, self.format_driver(argument.strip()), main_keyboard())
        else:
            self.telegram.send_message(chat_id, self.help_text(), main_keyboard())

    def handle_callback(self, callback: dict[str, Any]) -> None:
        callback_id = clean(callback.get("id", ""))
        data = clean(callback.get("data", ""))
        message = callback.get("message", {}) if isinstance(callback.get("message", {}), dict) else {}
        chat = message.get("chat", {}) if isinstance(message.get("chat", {}), dict) else {}
        chat_id = chat.get("id")
        if chat_id is None or not self.is_allowed(chat_id):
            self.telegram.answer_callback_query(callback_id, "Not allowed")
            return
        self.telegram.answer_callback_query(callback_id, "Done")

        if data.startswith("cmd:"):
            command = data.split(":", 1)[1]
            if command == "hos":
                self.telegram.send_message(chat_id, self.format_hos(), main_keyboard())
            elif command == "warnings":
                self.telegram.send_message(chat_id, self.format_warnings(), main_keyboard())
            elif command == "geotab":
                self.telegram.send_message(chat_id, self.format_geotab(), main_keyboard())
            elif command == "refresh":
                self.geotab.refresh(force=True)
                self.telegram.send_message(chat_id, "Fresh Geotab/HOS snapshot loaded.", main_keyboard())
            return

        parts = data.split(":", 2)
        if len(parts) != 3:
            return
        kind, action, key = parts
        if kind == "ack":
            self.store.snooze(key, 86400 * 30, action)
            self.telegram.send_message(chat_id, f"Recorded: {html_escape(action)}. This alert is acknowledged.")
        elif kind == "snooze":
            seconds = 10 * 60 * 60 if action == "ignore10h" else 30 * 60
            self.store.snooze(key, seconds, action)
            label = "10 hours" if seconds == 10 * 60 * 60 else "30 minutes"
            self.telegram.send_message(chat_id, f"Snoozed for {label}.")

    def run(self) -> None:
        log(f"{APP_NAME} started.")
        while True:
            try:
                result = self.telegram.call(
                    "getUpdates",
                    {
                        "offset": self.offset,
                        "timeout": POLL_TIMEOUT_SECONDS,
                        "allowed_updates": ["message", "callback_query"],
                    },
                    timeout=POLL_TIMEOUT_SECONDS + 10,
                )
                for update in result.get("result", []):
                    self.offset = max(self.offset, int(update.get("update_id", 0)) + 1)
                    if "callback_query" in update:
                        self.handle_callback(update["callback_query"])
                        continue
                    message = update.get("message", {})
                    if not isinstance(message, dict):
                        continue
                    chat = message.get("chat", {}) if isinstance(message.get("chat", {}), dict) else {}
                    chat_id = chat.get("id")
                    if chat_id is None:
                        continue
                    if not self.is_allowed(chat_id):
                        log(f"Rejected unauthorized chat: {chat_id}")
                        continue
                    text = clean(message.get("text", ""))
                    if text:
                        self.handle_command(int(chat_id), text)
                self.scan_and_send_alerts()
            except KeyboardInterrupt:
                log("Stopped.")
                return
            except Exception:
                log("Loop error:\n" + traceback.format_exc())
                time.sleep(8)


def main() -> int:
    LunaCloudBot().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
