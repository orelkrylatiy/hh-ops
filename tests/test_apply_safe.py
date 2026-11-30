from __future__ import annotations

import argparse
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hh_applicant_tool.ai.base import AIError
from hh_applicant_tool.operations._apply_vacancies_apply_flow import VacancyResponseResult
from hh_applicant_tool.operations.apply_safe import Operation


def _vacancy() -> dict[str, object]:
    return {
        "id": "vacancy-1",
        "name": "Frontend developer",
        "alternate_url": "https://example.test/vacancies/1",
        "employer": {"name": "Example"},
        "relations": [],
        "archived": False,
        "has_test": False,
        "response_url": None,
    }


def _resume() -> dict[str, object]:
    return {
        "id": "resume-1",
        "title": "Frontend developer",
        "alternate_url": "https://example.test/resumes/1",
    }


def _placeholders() -> dict[str, str]:
    return {
        "first_name": "Максим",
        "last_name": "",
        "email": "",
        "phone": "",
        "resume_hash": "resume-1",
        "resume_title": "Frontend developer",
        "resume_url": "https://example.test/resumes/1",
        "vacancy_name": "Frontend developer",
        "employer_name": "Example",
    }


def _args(*extra: str) -> argparse.Namespace:
    operation = Operation()
    parser = argparse.ArgumentParser()
    operation.setup_parser(parser)
    return parser.parse_args(list(extra))


def test_framework_applications_need_no_project_ai_provider() -> None:
    operation = Operation()
    operation._apply_vacancies = Mock()
    args = _args("--ai", "--force-message", "--skip-tests")
    tool = SimpleNamespace(
        config={
            "cover_letter_fallback": {
                "enabled": True,
                "message": "Здравствуйте, %(first_name)s. Рассмотрите мое резюме.",
            }
        },
        get_cover_letter_ai=Mock(side_effect=ValueError("provider unavailable")),
    )

    assert operation.run(tool, args) is None
    tool.get_cover_letter_ai.assert_not_called()
    operation._apply_vacancies.assert_called_once_with()


def test_runtime_ai_failure_uses_account_fallback_and_contact(monkeypatch) -> None:
    operation = Operation()
    operation.force_message = True
    operation.cover_letter_fallback_enabled = True
    operation.cover_fallback_allow_without_contact = False
    operation.cover_letter = "Здравствуйте! Прошу рассмотреть моё резюме. Буду рад обсудить задачи."
    operation.cover_fallback_count = 0
    operation.message_prompt = "Сгенерируй письмо"
    operation._build_cover_letter_context = Mock(return_value="context")
    operation.cover_letter_ai = True
    operation.tool = SimpleNamespace(config={"contact": {"telegram": "https://t.me/example"}})
    monkeypatch.setattr(
        "hh_applicant_tool.operations._apply_vacancies_apply_flow.FrameworkWriter",
        Mock(side_effect=AIError("LLM down")),
    )
    letter = operation._build_cover_letter(_vacancy(), _resume(), _placeholders())
    assert "рассмотреть моё резюме" in letter
    assert "https://t.me/example" in letter
    assert operation.cover_fallback_count == 1
    operation.dry_run = False
    operation.response_delay_min = operation.response_delay_max = 0
    operation.tool.api_client = Mock()
    operation.tool.api_client.post.return_value = {}
    assert operation._send_vacancy_response(
        _vacancy(), "resume-1", letter, resume=_resume()
    ).accepted
    assert operation.tool.api_client.post.call_args.args[1]["message"] == letter


def test_failed_preflight_uses_fallback_without_calling_writer(monkeypatch) -> None:
    monkeypatch.setenv("HH_COVER_FALLBACK_ONLY", "1")
    operation = Operation()
    operation.force_message = operation.cover_letter_fallback_enabled = (
        operation.cover_letter_ai
    ) = True
    operation.cover_fallback_allow_without_contact = True
    operation.cover_letter = "Здравствуйте! Прошу рассмотреть моё резюме. Буду рад обсудить задачи."
    operation.cover_fallback_count = 0
    operation.tool = SimpleNamespace(config={})
    writer = Mock(side_effect=AssertionError("writer should not be called"))
    monkeypatch.setattr(
        "hh_applicant_tool.operations._apply_vacancies_apply_flow.FrameworkWriter", writer
    )
    assert "рассмотреть" in operation._build_cover_letter(_vacancy(), _resume(), _placeholders())
    writer.assert_not_called()


def test_missing_contact_and_disabled_fallback_fail_closed(monkeypatch) -> None:
    monkeypatch.setenv("HH_COVER_FALLBACK_ONLY", "1")
    operation = Operation()
    operation.force_message = operation.cover_letter_ai = True
    operation.cover_letter_fallback_enabled = True
    operation.cover_fallback_allow_without_contact = False
    operation.tool = SimpleNamespace(config={})
    with pytest.raises(AIError, match="Telegram contact"):
        operation._build_cover_letter(_vacancy(), _resume(), _placeholders())
    operation.cover_letter_fallback_enabled = False
    with pytest.raises(AIError, match="fallback disabled"):
        operation._build_cover_letter(_vacancy(), _resume(), _placeholders())


def test_generated_cover_letter_is_sent_as_negotiation_message() -> None:
    operation = Operation()
    operation.dry_run = False
    operation.force_message = True
    operation.response_delay_min = 0
    operation.response_delay_max = 0
    api_client = Mock()
    api_client.post.return_value = {}
    operation.tool = SimpleNamespace(api_client=api_client)

    result = operation._send_vacancy_response(
        _vacancy(),
        "resume-1",
        "Конкретное сопроводительное письмо",
        resume=_resume(),
    )

    assert result == VacancyResponseResult(should_continue=True, accepted=True)
    endpoint, params = api_client.post.call_args.args[:2]
    assert endpoint == "/negotiations"
    assert params["resume_id"] == "resume-1"
    assert params["vacancy_id"] == "vacancy-1"
    assert params["message"] == "Конкретное сопроводительное письмо"


def test_force_message_refuses_to_apply_with_empty_cover_letter() -> None:
    operation = Operation()
    operation.dry_run = False
    operation.force_message = True
    operation.tool = SimpleNamespace(api_client=Mock())

    result = operation._send_vacancy_response(_vacancy(), "resume-1", "   ")

    assert result == VacancyResponseResult(should_continue=True, accepted=False)
    operation.tool.api_client.post.assert_not_called()


def test_disabled_fallback_does_not_change_framework_startup() -> None:
    operation = Operation()
    operation._apply_vacancies = Mock()
    args = _args("--ai", "--force-message", "--skip-tests")
    tool = SimpleNamespace(
        config={
            "cover_letter_fallback": {
                "enabled": False,
                "message": "Static fallback",
            }
        },
        get_cover_letter_ai=Mock(side_effect=ValueError("provider unavailable")),
    )

    assert operation.run(tool, args) is None
    tool.get_cover_letter_ai.assert_not_called()
    operation._apply_vacancies.assert_called_once_with()


def test_apply_safe_resolves_resume_alias_before_batch() -> None:
    operation = Operation()
    operation._apply_vacancies = Mock()
    args = _args("--resume-alias", "ai-engineer")
    tool = SimpleNamespace(
        config={
            "resume_aliases": {
                "primary": "resume-front",
                "ai-engineer": "resume-ai",
            },
            "cover_letter_fallback": {
                "enabled": True,
                "message": "Static fallback",
            },
        },
        get_cover_letter_ai=Mock(),
    )

    result = operation.run(tool, args)

    assert result is None
    assert operation.resume_id == "resume-ai"
    operation._apply_vacancies.assert_called_once_with()
