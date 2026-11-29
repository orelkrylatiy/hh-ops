from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from scripts.telegram_bot import (
    TelegramStatsBot,
    aggregate_reports,
    format_stats_message,
    parse_allowed_chat_ids,
    telegram_api_call,
    TelegramAPIError,
)


def _report(target: date | None = None) -> dict:
    return {
        "date": (target or date(2026, 11, 28)).isoformat(),
        "profiles": {
            "default": {
                "apply": {
                    "sent": 3,
                    "ai_errors": 1,
                    "captcha_required": 1,
                    "captcha_failed": 0,
                },
                "reply": {
                    "candidates": 8,
                    "sent": 5,
                    "manual": 2,
                    "errors": 1,
                },
                "runs": {
                    "apply": {"started": 1, "failed": 0, "skipped_busy": 0, "modes": {"live": 1}},
                    "reply": {"started": 2, "failed": 1, "skipped_busy": 0, "modes": {"live": 2}},
                },
                "log_events": {},
            },
            "account2": {
                "apply": {
                    "sent": 1,
                    "ai_errors": 0,
                    "captcha_required": 0,
                    "captcha_failed": 0,
                },
                "reply": {
                    "candidates": 2,
                    "sent": 1,
                    "manual": 0,
                    "errors": 0,
                },
                "runs": {
                    "apply": {"started": 1, "failed": 0, "skipped_busy": 0, "modes": {"live": 1}},
                },
                "log_events": {},
            },
        },
    }


def _bot(tmp_path: Path, *, api_call=None, report_provider=None) -> TelegramStatsBot:
    return TelegramStatsBot(
        token="test-token",
        allowed_chat_ids=frozenset({"123"}),
        config_dir=tmp_path / "config",
        root=tmp_path,
        timezone_name="UTC",
        daily_hour=9,
        api_call=api_call or (lambda *_args, **_kwargs: None),
        report_provider=report_provider or (lambda target: _report(target)),
    )


def test_parse_allowed_chat_ids_accepts_private_and_group_ids() -> None:
    assert parse_allowed_chat_ids("123, -100123,123") == frozenset({"123", "-100123"})


def test_parse_allowed_chat_ids_rejects_non_numeric_values() -> None:
    with pytest.raises(ValueError, match="numeric IDs"):
        parse_allowed_chat_ids("123,not-a-chat")


def test_format_stats_message_contains_only_aggregate_metrics() -> None:
    report = _report()
    report["profiles"]["default"]["raw_message"] = "private recruiter message"
    report["profiles"]["default"]["employer_name"] = "Private Company"

    message = format_stats_message(report)

    assert "Отклики: 3" in message
    assert "Ответы работодателям: 5" in message
    assert "Ручная проверка: 2" in message
    assert "Неудачных запусков: 1/3" in message
    assert "private recruiter message" not in message
    assert "Private Company" not in message


def test_stats_command_sends_report_only_to_allowlisted_chat(tmp_path: Path) -> None:
    sent: list[tuple[str, dict]] = []
    bot = _bot(
        tmp_path,
        api_call=lambda method, payload, **_kwargs: sent.append((method, payload)),
    )

    bot.handle_update(
        {"message": {"chat": {"id": 123}, "text": "/stats"}}
    )

    assert len(sent) == 1
    assert sent[0][0] == "sendMessage"
    assert sent[0][1]["chat_id"] == "123"
    assert "Отклики: 3" in sent[0][1]["text"]


def test_unauthorized_chat_cannot_read_stats_or_change_settings(tmp_path: Path) -> None:
    sent: list[tuple[str, dict]] = []
    bot = _bot(
        tmp_path,
        api_call=lambda method, payload, **_kwargs: sent.append((method, payload)),
    )

    bot.handle_update(
        {"message": {"chat": {"id": 999}, "text": "/notify all on"}}
    )

    assert sent == []
    assert not bot.settings_path.exists()


def test_notify_command_persists_per_profile_switches(tmp_path: Path) -> None:
    config = tmp_path / "config"
    (config / "default").mkdir(parents=True)
    (config / "default" / "data").touch()
    (config / "account2").mkdir(parents=True)
    (config / "account2" / "data").touch()
    sent: list[tuple[str, dict]] = []
    bot = _bot(
        tmp_path,
        api_call=lambda method, payload, **_kwargs: sent.append((method, payload)),
    )

    bot.handle_update(
        {"message": {"chat": {"id": 123}, "text": "/notify account2 on"}}
    )

    saved = json.loads(bot.settings_path.read_text(encoding="utf-8"))
    assert saved["daily_reports"]["profiles"] == {"account2": True}
    assert bot.settings_path.stat().st_mode & 0o777 == 0o600
    assert "включена" in sent[-1][1]["text"]


def test_daily_report_is_sent_once_and_only_for_enabled_profiles(tmp_path: Path) -> None:
    sent: list[tuple[str, dict]] = []
    bot = _bot(
        tmp_path,
        api_call=lambda method, payload, **_kwargs: sent.append((method, payload)),
    )
    bot.settings["daily_reports"]["profiles"] = {
        "default": True,
        "account2": False,
    }
    now = datetime(2026, 11, 29, 9, 0, tzinfo=ZoneInfo("UTC"))

    assert bot.maybe_send_daily_report(now) is True
    assert bot.maybe_send_daily_report(now) is False
    assert len(sent) == 1
    assert "Аккаунт: default" in sent[0][1]["text"]
    assert "Аккаунт: account2" not in sent[0][1]["text"]
    assert bot.state_path.stat().st_mode & 0o777 == 0o600


def test_daily_report_waits_until_configured_hour(tmp_path: Path) -> None:
    sent: list[tuple[str, dict]] = []
    bot = _bot(
        tmp_path,
        api_call=lambda method, payload, **_kwargs: sent.append((method, payload)),
    )
    bot.settings["daily_reports"]["profiles"] = {"default": True}
    now = datetime(2026, 11, 29, 8, 59, tzinfo=ZoneInfo("UTC"))

    assert bot.maybe_send_daily_report(now) is False
    assert sent == []


def test_daily_report_retries_only_chats_that_did_not_receive_it(tmp_path: Path) -> None:
    sent_chat_ids: list[str] = []
    fail_once = {"456": True}

    def api_call(_method, payload, **_kwargs):
        chat_id = str(payload["chat_id"])
        sent_chat_ids.append(chat_id)
        if chat_id == "456" and fail_once["456"]:
            fail_once["456"] = False
            from scripts.telegram_bot import TelegramAPIError

            raise TelegramAPIError("temporary send failure")

    bot = TelegramStatsBot(
        token="test-token",
        allowed_chat_ids=frozenset({"123", "456"}),
        config_dir=tmp_path / "config",
        root=tmp_path,
        timezone_name="UTC",
        daily_hour=9,
        api_call=api_call,
        report_provider=lambda target: _report(target),
    )
    bot.settings["daily_reports"]["profiles"] = {"default": True}
    now = datetime(2026, 11, 29, 9, 0, tzinfo=ZoneInfo("UTC"))

    assert bot.maybe_send_daily_report(now) is False
    assert bot.maybe_send_daily_report(now) is True
    assert sent_chat_ids == ["123", "456", "456"]


def test_weekly_aggregation_sums_profile_counters(tmp_path: Path) -> None:
    reports = [
        _report(date(2026, 11, 27)),
        _report(date(2026, 11, 28)),
    ]
    combined = aggregate_reports(reports)

    assert combined["profiles"]["default"]["apply"]["sent"] == 6
    assert combined["profiles"]["default"]["reply"]["sent"] == 10
    assert combined["profiles"]["default"]["runs"]["reply"]["failed"] == 2


def test_telegram_api_error_never_exposes_bot_token(monkeypatch) -> None:
    token = "secret-test-token"

    def fail_request(*_args, **_kwargs):
        raise OSError("connection reset")

    monkeypatch.setattr("scripts.telegram_bot.urlopen", fail_request)

    with pytest.raises(TelegramAPIError) as caught:
        telegram_api_call(token, "sendMessage", {"chat_id": "123", "text": "test"})

    assert token not in str(caught.value)
    assert "connection reset" not in str(caught.value)
