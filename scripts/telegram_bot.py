#!/usr/bin/env python3
"""Allowlisted Telegram control plane for privacy-safe HH Ops statistics.

The bot only reads local daily reports/logs and read-only SQLite snapshots. It
never calls HH endpoints or sends employer messages.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from collections.abc import Callable
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parents[1]
REPORT_SCRIPT = PROJECT_ROOT / "scripts" / "ops" / "daily_report.py"
PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
LOGGER = logging.getLogger("hh_ops.telegram")
SETTINGS_FILENAME = "telegram_bot_settings.json"
STATE_FILENAME = "telegram_bot_state.json"
POLL_TIMEOUT_SECONDS = 25
REQUEST_TIMEOUT_SECONDS = 35
MAX_TELEGRAM_MESSAGE_CHARS = 3900


class TelegramAPIError(RuntimeError):
    """A Telegram Bot API request failed without exposing its token."""


def parse_allowed_chat_ids(raw: str) -> frozenset[str]:
    """Parse a comma-separated allowlist of numeric Telegram chat IDs."""
    values: set[str] = set()
    for item in raw.split(","):
        value = item.strip()
        if not value:
            continue
        if not re.fullmatch(r"-?\d+", value):
            raise ValueError("HH_OPS_TELEGRAM_ALLOWED_CHAT_IDS must contain numeric IDs")
        values.add(value)
    return frozenset(values)


def telegram_api_call(
    token: str,
    method: str,
    payload: dict[str, Any],
    *,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> Any:
    """Call Telegram without logging the token-bearing URL or response body."""
    if not token:
        raise TelegramAPIError("Telegram bot token is not configured")
    request = Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise TelegramAPIError(
            f"Telegram {method} request failed ({type(exc).__name__})"
        ) from None
    if not isinstance(body, dict) or body.get("ok") is not True:
        raise TelegramAPIError(f"Telegram {method} returned ok=false")
    return body.get("result")


def _atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=".telegram-bot-", dir=path.parent)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(value, output, ensure_ascii=False, indent=2, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_name, path)
        if os.name != "nt":
            path.chmod(0o600)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return dict(default)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        LOGGER.warning("Ignoring unreadable Telegram bot state/settings file: %s", path.name)
        return dict(default)
    return value if isinstance(value, dict) else dict(default)


def _empty_profile_metrics() -> dict[str, Any]:
    return {
        "apply": {
            "sent": 0,
            "ai_errors": 0,
            "captcha_required": 0,
            "captcha_failed": 0,
        },
        "reply": {
            "candidates": 0,
            "sent": 0,
            "manual": 0,
            "errors": 0,
        },
        "runs": {},
        "log_events": {},
    }


def aggregate_reports(reports: list[dict[str, Any]]) -> dict[str, Any]:
    """Sum daily counters without carrying raw logs, messages, IDs or URLs."""
    aggregated: dict[str, Any] = {"date": "7d", "profiles": {}}
    profiles: dict[str, dict[str, Any]] = aggregated["profiles"]
    for report in reports:
        for profile_name, metrics in report.get("profiles", {}).items():
            target = profiles.setdefault(profile_name, _empty_profile_metrics())
            for group in ("apply", "reply"):
                for key, value in metrics.get(group, {}).items():
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        target[group][key] = target[group].get(key, 0) + int(value)
            for command, run_metrics in metrics.get("runs", {}).items():
                bucket = target["runs"].setdefault(
                    command,
                    {"started": 0, "failed": 0, "skipped_busy": 0, "modes": {}},
                )
                for key in ("started", "failed", "skipped_busy"):
                    bucket[key] += int(run_metrics.get(key, 0) or 0)
                for mode, count in run_metrics.get("modes", {}).items():
                    bucket["modes"][mode] = bucket["modes"].get(mode, 0) + int(count or 0)
            for key, value in metrics.get("log_events", {}).items():
                target["log_events"][key] = target["log_events"].get(key, 0) + int(value or 0)
            if metrics.get("database"):
                target["database"] = metrics["database"]
    return aggregated


def format_stats_message(
    report: dict[str, Any],
    selected_profiles: list[str] | None = None,
    *,
    title: str | None = None,
) -> str:
    """Render aggregate-only account statistics suitable for Telegram."""
    profiles = report.get("profiles", {})
    names = (
        sorted(set(selected_profiles))
        if selected_profiles is not None
        else sorted(profiles)
    )
    period = title or f"Статистика за {report.get('date', 'выбранный период')}"
    lines = [f"📊 HH Ops — {period}"]
    if not names:
        lines.append("Нет данных по аккаунтам за выбранный период.")
        return "\n".join(lines)

    totals = {"applications": 0, "replies": 0, "manual": 0, "errors": 0}
    for profile_name in names:
        metrics = profiles.get(profile_name, _empty_profile_metrics())
        apply_metrics = metrics.get("apply", {})
        reply_metrics = metrics.get("reply", {})
        run_metrics = metrics.get("runs", {})
        run_started = sum(int(item.get("started", 0) or 0) for item in run_metrics.values())
        run_failed = sum(int(item.get("failed", 0) or 0) for item in run_metrics.values())
        applications = int(apply_metrics.get("sent", 0) or 0)
        replies = int(reply_metrics.get("sent", 0) or 0)
        manual = int(reply_metrics.get("manual", 0) or 0)
        reply_errors = int(reply_metrics.get("errors", 0) or 0)
        ai_errors = int(apply_metrics.get("ai_errors", 0) or 0)
        captcha = int(apply_metrics.get("captcha_required", 0) or 0)
        captcha += int(apply_metrics.get("captcha_failed", 0) or 0)

        totals["applications"] += applications
        totals["replies"] += replies
        totals["manual"] += manual
        totals["errors"] += reply_errors + ai_errors + run_failed

        lines.extend(
            [
                "",
                f"Аккаунт: {profile_name}",
                f"Отклики: {applications} · Ответы работодателям: {replies}",
                f"Обработано чатов: {int(reply_metrics.get('candidates', 0) or 0)}"
                f" · Ручная проверка: {manual}",
                f"Ошибки ответов: {reply_errors} · Ошибки AI: {ai_errors}"
                f" · Неудачных запусков: {run_failed}/{run_started}",
                f"CAPTCHA: {captcha}",
            ]
        )

    lines.extend(
        [
            "",
            "Итого по выбранным аккаунтам:",
            f"Отклики: {totals['applications']} · Ответы: {totals['replies']}"
            f" · Ручная проверка: {totals['manual']}",
            f"Ошибки (AI, ответы и запуски): {totals['errors']}",
        ]
    )
    message = "\n".join(lines)
    if len(message) <= MAX_TELEGRAM_MESSAGE_CHARS:
        return message
    return message[: MAX_TELEGRAM_MESSAGE_CHARS - 32].rstrip() + "\n… (отчёт сокращён)"


class TelegramStatsBot:
    """Allowlisted Telegram bot with per-profile daily-report switches."""

    def __init__(
        self,
        *,
        token: str,
        allowed_chat_ids: frozenset[str],
        config_dir: Path,
        root: Path = PROJECT_ROOT,
        timezone_name: str = "Europe/Moscow",
        daily_hour: int = 9,
        api_call: Callable[..., Any] | None = None,
        report_provider: Callable[[date], dict[str, Any] | None] | None = None,
    ) -> None:
        self.token = token.strip()
        self.allowed_chat_ids = allowed_chat_ids
        self.config_dir = config_dir
        self.root = root
        self.timezone_name = timezone_name
        self.daily_hour = daily_hour
        self.settings_path = config_dir / SETTINGS_FILENAME
        self.state_path = config_dir / STATE_FILENAME
        self.api_call = api_call or (
            lambda method, payload, **kwargs: telegram_api_call(
                self.token, method, payload, **kwargs
            )
        )
        self.report_provider = report_provider or self._build_report
        self.settings = _read_json(
            self.settings_path,
            {"schema_version": 1, "daily_reports": {"profiles": {}}},
        )
        self.state = _read_json(
            self.state_path,
            {"offset": 0, "last_daily_sent_date": None},
        )
        self.offset = max(0, int(self.state.get("offset", 0) or 0))

    def _save_settings(self) -> None:
        _atomic_write_json(self.settings_path, self.settings)

    def _save_state(self) -> None:
        self.state["offset"] = self.offset
        _atomic_write_json(self.state_path, self.state)

    def _daily_profile_settings(self) -> dict[str, bool]:
        daily = self.settings.get("daily_reports")
        if not isinstance(daily, dict):
            daily = {}
            self.settings["daily_reports"] = daily
        profiles = daily.get("profiles")
        if not isinstance(profiles, dict):
            profiles = {}
            daily["profiles"] = profiles
        return {
            str(name): bool(enabled)
            for name, enabled in profiles.items()
            if PROFILE_NAME_RE.fullmatch(str(name))
        }

    def available_profiles(self) -> list[str]:
        names: set[str] = set()
        latest_report = self.root / "ops" / "latest.json"
        if latest_report.exists():
            try:
                value = json.loads(latest_report.read_text(encoding="utf-8"))
                names.update(
                    str(name)
                    for name in value.get("profiles", {})
                    if PROFILE_NAME_RE.fullmatch(str(name))
                )
            except (OSError, json.JSONDecodeError, AttributeError):
                pass
        if (self.config_dir / "config.json").exists() or (
            self.config_dir / "data"
        ).exists():
            names.add("default")
        if self.config_dir.exists():
            for child in self.config_dir.iterdir():
                if (
                    child.is_dir()
                    and PROFILE_NAME_RE.fullmatch(child.name)
                    and (
                        (child / "config.json").exists()
                        or (child / "data").exists()
                    )
                ):
                    names.add(child.name)
        names.update(self._daily_profile_settings())
        return sorted(names)

    def _build_report(self, target: date) -> dict[str, Any] | None:
        """Run the existing privacy-safe report builder in an isolated temp dir."""
        with tempfile.TemporaryDirectory(prefix="hh-ops-telegram-report-") as temp_dir:
            environment = os.environ.copy()
            environment["CONFIG_DIR"] = str(self.config_dir)
            command = [
                sys.executable,
                str(REPORT_SCRIPT),
                "--date",
                target.isoformat(),
                "--timezone",
                self.timezone_name,
                "--root",
                str(self.root),
                "--output-dir",
                temp_dir,
            ]
            try:
                result = subprocess.run(
                    command,
                    cwd=self.root,
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=45,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                LOGGER.warning("Could not build Telegram stats report (%s)", type(exc).__name__)
                return None
            if result.returncode != 0:
                LOGGER.warning(
                    "Telegram stats report builder failed (exit %s)",
                    result.returncode,
                )
                return None
            report_path = Path(temp_dir) / "daily" / f"{target.isoformat()}.json"
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                LOGGER.warning("Telegram stats report file is missing or invalid")
                return None
            return report if isinstance(report, dict) else None

    def _reports_for_period(self, period: str) -> dict[str, Any] | None:
        now = datetime.now(ZoneInfo(self.timezone_name)).date()
        if period == "today":
            dates = [now]
        elif period == "yesterday":
            dates = [now - timedelta(days=1)]
        elif period in {"7d", "week"}:
            dates = [now - timedelta(days=offset) for offset in range(6, -1, -1)]
        else:
            try:
                dates = [date.fromisoformat(period)]
            except ValueError:
                return None

        reports: list[dict[str, Any]] = []
        for target in dates:
            try:
                report = self.report_provider(target)
            except Exception as exc:
                LOGGER.warning(
                    "Telegram stats report failed (%s)",
                    type(exc).__name__,
                )
                continue
            if report is not None:
                reports.append(report)
        if not reports:
            return None
        if len(reports) == 1:
            return reports[0]
        combined = aggregate_reports(reports)
        combined["date"] = f"{dates[0].isoformat()} — {dates[-1].isoformat()}"
        return combined

    def _send_text(self, chat_id: str, message: str) -> bool:
        try:
            self.api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": message,
                    "disable_web_page_preview": True,
                },
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except TelegramAPIError:
            LOGGER.warning("Telegram sendMessage failed")
            return False
        return True

    def _handle_stats(self, chat_id: str, arguments: list[str]) -> None:
        profile: str | None = None
        period = "today"
        period_names = {"today", "yesterday", "7d", "week"}
        if arguments:
            if arguments[0] in period_names or re.fullmatch(r"\d{4}-\d{2}-\d{2}", arguments[0]):
                period = arguments[0]
                if len(arguments) > 1:
                    profile = arguments[1]
            else:
                profile = arguments[0]
                if len(arguments) > 1:
                    period = arguments[1]
        if profile is not None and profile != "all" and not PROFILE_NAME_RE.fullmatch(profile):
            self._send_text(chat_id, "Некорректное имя аккаунта.")
            return
        report = self._reports_for_period(period)
        if report is None:
            self._send_text(chat_id, "Не удалось сформировать статистику. Проверьте логи HH Ops.")
            return
        if (
            profile
            and profile != "all"
            and profile not in report.get("profiles", {})
            and profile not in self.available_profiles()
        ):
            self._send_text(chat_id, f"Аккаунт {profile} не найден.")
            return
        selected = [profile] if profile and profile != "all" else None
        self._send_text(chat_id, format_stats_message(report, selected))

    def _handle_notify(self, chat_id: str, arguments: list[str]) -> None:
        profiles = self.available_profiles()
        current = self._daily_profile_settings()
        if not arguments or arguments[0].lower() in {"status", "list"}:
            if not profiles:
                self._send_text(chat_id, "Профили HH пока не найдены.")
                return
            lines = ["🔔 Ежедневная статистика по аккаунтам:"]
            for profile in profiles:
                state = "включена" if current.get(profile, False) else "выключена"
                lines.append(f"• {profile}: {state}")
            lines.append("\nКоманда: /notify <аккаунт|all> <on|off>")
            self._send_text(chat_id, "\n".join(lines))
            return

        if len(arguments) != 2 or arguments[1].lower() not in {"on", "off"}:
            self._send_text(chat_id, "Формат: /notify <аккаунт|all> <on|off>")
            return
        target, raw_state = arguments[0], arguments[1].lower()
        enabled = raw_state == "on"
        if target == "all":
            if not profiles:
                self._send_text(chat_id, "Профили HH пока не найдены.")
                return
            for profile in profiles:
                current[profile] = enabled
            changed = ", ".join(profiles)
        else:
            if not PROFILE_NAME_RE.fullmatch(target):
                self._send_text(chat_id, "Некорректное имя аккаунта.")
                return
            if target not in profiles:
                self._send_text(chat_id, f"Аккаунт {target} не найден в CONFIG_DIR.")
                return
            current[target] = enabled
            changed = target
        self.settings.setdefault("daily_reports", {})["profiles"] = current
        self._save_settings()
        state_text = "включена" if enabled else "выключена"
        self._send_text(
            chat_id,
            f"Ежедневная статистика {state_text}: {changed}.\n"
            "Текущие настройки: /notify status",
        )

    def handle_update(self, update: dict[str, Any]) -> None:
        message = update.get("message") or update.get("edited_message")
        if not isinstance(message, dict):
            return
        chat = message.get("chat")
        if not isinstance(chat, dict):
            return
        chat_id = str(chat.get("id", ""))
        if chat_id not in self.allowed_chat_ids:
            return
        raw_text = message.get("text")
        if not isinstance(raw_text, str):
            return
        parts = raw_text.strip().split()
        if not parts:
            return
        command = parts[0].split("@", 1)[0].lower()
        arguments = parts[1:]
        if command in {"/start", "/help"}:
            self._send_text(
                chat_id,
                "HH Ops — статистика и уведомления.\n"
                "/stats [аккаунт|all] [today|yesterday|7d]\n"
                "/notify status — настройки уведомлений\n"
                "/notify <аккаунт|all> <on|off> — ежедневная статистика",
            )
        elif command == "/stats":
            self._handle_stats(chat_id, arguments)
        elif command == "/notify":
            self._handle_notify(chat_id, arguments)
        else:
            self._send_text(chat_id, "Неизвестная команда. Используйте /help.")

    def maybe_send_daily_report(self, now: datetime | None = None) -> bool:
        local_now = now or datetime.now(ZoneInfo(self.timezone_name))
        if local_now.hour < self.daily_hour:
            return False
        today_key = local_now.date().isoformat()
        if self.state.get("last_daily_sent_date") == today_key:
            return False
        enabled_profiles = [
            name for name, enabled in self._daily_profile_settings().items() if enabled
        ]
        if not enabled_profiles:
            return False
        target = local_now.date() - timedelta(days=1)
        try:
            report = self.report_provider(target)
        except Exception as exc:
            LOGGER.warning(
                "Daily Telegram stats report failed (%s)",
                type(exc).__name__,
            )
            return False
        if report is None:
            return False
        message = format_stats_message(
            report,
            enabled_profiles,
            title=f"Ежедневная статистика за {target.isoformat()}",
        )

        sent_date = self.state.get("daily_sent_date")
        sent_chats = (
            set(self.state.get("daily_sent_chat_ids", []))
            if sent_date == today_key
            else set()
        )
        for chat_id in sorted(self.allowed_chat_ids):
            if chat_id in sent_chats:
                continue
            if self._send_text(chat_id, message):
                sent_chats.add(chat_id)
        self.state["daily_sent_date"] = today_key
        self.state["daily_sent_chat_ids"] = sorted(sent_chats)
        if sent_chats == set(self.allowed_chat_ids):
            self.state["last_daily_sent_date"] = today_key
            self._save_state()
            return True
        self._save_state()
        return False

    def run_forever(self) -> None:
        if not self.token:
            raise RuntimeError("Set HH_OPS_TELEGRAM_BOT_TOKEN before starting the bot")
        if not self.allowed_chat_ids:
            raise RuntimeError("Set HH_OPS_TELEGRAM_ALLOWED_CHAT_IDS before starting the bot")
        LOGGER.info("HH Ops Telegram stats bot started")
        while True:
            self.maybe_send_daily_report()
            try:
                updates = self.api_call(
                    "getUpdates",
                    {
                        "offset": self.offset,
                        "timeout": POLL_TIMEOUT_SECONDS,
                        "allowed_updates": ["message"],
                    },
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
            except TelegramAPIError:
                LOGGER.warning("Telegram polling failed; retrying in 5 seconds")
                time.sleep(5)
                continue
            if not isinstance(updates, list):
                time.sleep(1)
                continue
            for update in updates:
                if not isinstance(update, dict):
                    continue
                try:
                    self.handle_update(update)
                except Exception as exc:
                    LOGGER.warning(
                        "Telegram update handler failed (%s)",
                        type(exc).__name__,
                    )
                try:
                    update_id = int(update.get("update_id", -1))
                except (TypeError, ValueError):
                    continue
                if update_id >= 0:
                    self.offset = max(self.offset, update_id + 1)
                    self._save_state()


def main() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    token = os.getenv("HH_OPS_TELEGRAM_BOT_TOKEN", "").strip()
    allowed = parse_allowed_chat_ids(os.getenv("HH_OPS_TELEGRAM_ALLOWED_CHAT_IDS", ""))
    daily_hour = int(os.getenv("HH_OPS_TELEGRAM_DAILY_HOUR", "9"))
    if not 0 <= daily_hour <= 23:
        raise ValueError("HH_OPS_TELEGRAM_DAILY_HOUR must be between 0 and 23")
    config_dir = Path(os.getenv("CONFIG_DIR", str(PROJECT_ROOT / "config")))
    bot = TelegramStatsBot(
        token=token,
        allowed_chat_ids=allowed,
        config_dir=config_dir,
        root=PROJECT_ROOT,
        timezone_name=os.getenv("TZ", "Europe/Moscow"),
        daily_hour=daily_hour,
    )
    bot.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
