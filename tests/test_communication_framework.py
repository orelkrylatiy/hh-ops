from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

from humanizer_framework import CommunicationFramework
from humanizer_framework.providers.mock import MockProvider

from hh_applicant_tool.automation.reply_worker import (
    ACTION_REPLY,
    ReplyWorker,
    ReplyWorkerConfig,
)
from hh_applicant_tool.communication import (
    CHAT_REPLY_BUSINESS_RULES,
    FrameworkWriter,
    build_application_request,
    build_chat_reply_request,
    conversation_from_context,
)
from hh_applicant_tool.operations._apply_vacancies_apply_flow import (
    application_contact_line,
    append_application_contact,
    letter_quality_issues,
)
from hh_applicant_tool.utils.string import contains_smiley


def _decision(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "chat_id": "chat-1",
        "action": ACTION_REPLY,
        "context": [
            "Работодатель: С React 19 работали?",
            "Я: Да, основной стек React и TypeScript.",
            "Работодатель: Когда удобно созвониться?",
        ],
        "initiated_by_us": True,
        "vacancy_name": "Frontend developer",
        "employer_name": "Acme",
        "latest_message_text": "Когда удобно созвониться?",
        "resume_context": "",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_chat_reply_request_maps_hh_job_search_domain() -> None:
    request = build_chat_reply_request(
        context=_decision().context,
        initiated_by_us=True,
        vacancy_name="Frontend developer",
        employer_name="Acme",
        latest_message_text="Когда удобно созвониться?",
    )
    assert request.domain == "job_search"
    assert request.channel == "hh"
    assert str(request.message_type) == "chat_reply"
    assert request.profile == "frontend-react"
    assert request.language == "ru"
    assert request.business_rules == CHAT_REPLY_BUSINESS_RULES
    assert request.voice is not None
    assert request.context["vacancy"] == {"name": "Frontend developer"}
    assert request.context["initiated_by_candidate"] is True


def test_conversation_from_context_maps_roles() -> None:
    messages = conversation_from_context(
        [
            "Работодатель: С React 19 работали?",
            "Я: Да, основной стек React.",
            "Служебная строка без роли",
        ]
    )
    assert [(m.role, m.content) for m in messages] == [
        ("user", "С React 19 работали?"),
        ("assistant", "Да, основной стек React."),
    ]


def test_framework_prepare_builds_policy_and_bounded_history() -> None:
    request = build_chat_reply_request(
        context=[f"Работодатель: вопрос {n}" for n in range(12)],
        initiated_by_us=False,
        vacancy_name="Frontend developer",
        employer_name="Acme",
        latest_message_text="вопрос 11",
    )
    package = CommunicationFramework().prepare(request)
    assert package.messages[0]["role"] == "system"
    assert len(package.messages) <= 2 + 8 + 1
    assert package.plan.max_chars > 0


def test_live_writer_generates_application_and_chat_reply() -> None:
    letter = (
        "Здравствуйте! Более пяти лет разрабатываю интерфейсы на React и TypeScript. "
        "В вакансии важна работа с продуктовым интерфейсом, и этот опыт подходит "
        "для ваших задач. Буду рад рассказать подробнее о проектах."
    )

    provider = MockProvider([letter, letter, "Да, работал с React и TypeScript."])
    writer = FrameworkWriter(CommunicationFramework(provider=provider))
    application = writer.application(
        vacancy_name="Frontend developer",
        employer_name="Acme",
        source_context="Вакансия: Frontend developer. Резюме: пять лет React и TypeScript.",
    )
    reply = writer.chat_reply(
        context=["Работодатель: Работали с React?"],
        initiated_by_us=True,
        vacancy_name="Frontend developer",
        employer_name="Acme",
        latest_message_text="Работали с React?",
        resume_context="Пять лет React и TypeScript",
    )

    assert application.text == letter
    assert reply.text == "Да, работал с React и TypeScript."
    assert provider.calls


def test_contains_smiley_detects_text_smileys_but_not_parens() -> None:
    assert contains_smiley("Хорошо)")
    assert contains_smiley("Понял :)")
    assert contains_smiley("Отлично! 😀")
    assert not contains_smiley("Есть опыт (финтех, терминалы).")
    assert not contains_smiley("1) опыт 2) стек 3) сроки")
    assert not contains_smiley("")


def test_reply_quality_issues_rejects_smileys() -> None:
    from hh_applicant_tool.automation.reply_worker import reply_quality_issues

    assert "contains a smiley or emoji" in reply_quality_issues("Хорошо)")
    assert "contains a smiley or emoji" in reply_quality_issues("Здравствуйте! 🙂")
    assert (
        reply_quality_issues("Здравствуйте! Спасибо за сообщение, отвечу на вопросы по стеку.")
        == []
    )


def test_letter_quality_issues_rejects_smileys() -> None:
    base = (
        "Здравствуйте! Пишу по вакансии: больше пяти лет делаю интерфейсы на React "
        "и TypeScript, сейчас торговый терминал в финтехе. Стек совпадает, задачи "
        "знакомы, готов рассказать подробнее"
    )
    assert "contains a smiley or emoji" in letter_quality_issues(base + ")")
    assert "contains a smiley or emoji" not in letter_quality_issues(
        base + " (подробности в резюме)."
    )


def test_application_contact_is_appended_once_and_passes_quality_checks() -> None:
    letter = (
        "Здравствуйте! Заинтересовали задачи по развитию продуктового интерфейса. "
        "Более пяти лет работаю с React и TypeScript и готов обсудить опыт подробнее."
    )

    contact = "https://t.me/recruiting_account"
    with_contact = append_application_contact(letter, contact)

    assert with_contact.endswith(application_contact_line(contact))
    assert append_application_contact(with_contact, contact) == with_contact
    assert letter_quality_issues(with_contact, contact) == []


def test_application_contact_removes_stale_model_contacts() -> None:
    letter = (
        "Добрый день!\n\n"
        "Связаться со мной можно в Telegram: @maxxwyy\n\n"
        "Буду рад обсудить задачи: https://t.me/maxxwyy"
    )

    result = append_application_contact(letter, "https://t.me/maxxwyy")

    assert result.count("maxxwyy") == 1
    assert result.count("Telegram") == 1
    assert result.endswith("Telegram: https://t.me/maxxwyy")


def test_application_contact_preserves_experience_on_same_line() -> None:
    body = "Здравствуйте! Разрабатываю терминал на React и TypeScript."
    result = append_application_contact(
        body + " Связаться со мной можно в Telegram: @maxxwyy.",
        "https://t.me/maxxwyy",
    )
    assert result.startswith(body)
    assert result.count("maxxwyy") == 1
    assert append_application_contact(result, "https://t.me/maxxwyy") == result


def test_application_contact_removes_bare_handle_and_cyrillic_contact() -> None:
    result = append_application_contact(
        "Опыт разработки интерфейсов.\nТелеграм: @maxxwyy\n@oldhandle",
        "https://t.me/maxxwyy",
    )
    assert result.count("maxxwyy") == 1
    assert "oldhandle" not in result
    assert result.startswith("Опыт разработки интерфейсов.")


def test_application_request_uses_selected_profile_voice() -> None:
    request = build_application_request(
        vacancy_name="LLM Engineer",
        employer_name="Acme",
        source_context="Python и OpenAI-compatible API",
        profile="ai-engineer",
    )

    assert request.profile == "ai-engineer"
    assert request.voice is not None
    assert request.voice.id == "maxim-ai-engineer"


def test_system_analyst_application_uses_profile_prompt_and_short_interview_style() -> None:
    instructions = "Письмо короткое, цель — собеседование."
    request = build_application_request(
        vacancy_name="Системный аналитик",
        employer_name="Acme",
        source_context="Системный аналитик. REST API, Kafka, PostgreSQL.",
        instructions=instructions,
    )

    assert request.profile == "system-analyst"
    assert request.voice.id == "system-analyst"
    assert request.voice.typo_probability == 0.05
    assert instructions in request.business_rules
    package = CommunicationFramework().prepare(request)
    assert "приглашение на собеседование" in package.messages[0]["content"]
    assert "220-320 знаков" in package.messages[0]["content"]


def test_system_analyst_salary_reply_uses_200k_orientation() -> None:
    request = build_chat_reply_request(
        context=["Работодатель: Какие зарплатные ожидания?"],
        initiated_by_us=False,
        vacancy_name="Системный аналитик",
        employer_name="Acme",
        latest_message_text="Какие зарплатные ожидания?",
        resume_context="Системный аналитик, торговая платформа, REST API.",
    )
    package = CommunicationFramework().prepare(request)
    assert "200 тыс. ₽" in package.messages[0]["content"]
    assert "обсудить на созвоне" in package.messages[0]["content"]


def test_system_analyst_unrelated_reply_does_not_receive_salary_orientation() -> None:
    request = build_chat_reply_request(
        context=["Работодатель: Работали с Kafka?"],
        initiated_by_us=False,
        vacancy_name="Системный аналитик",
        employer_name="Acme",
        latest_message_text="Работали с Kafka?",
        resume_context="Системный аналитик, торговая платформа, REST API.",
    )
    package = CommunicationFramework().prepare(request)
    assert "200 тыс. ₽" not in package.messages[0]["content"]


def test_live_worker_sends_framework_reply_without_legacy_ai() -> None:
    writer = Mock()
    writer.chat_reply.return_value = SimpleNamespace(
        text="Да, работаю с React и TypeScript.",
        plan=SimpleNamespace(action=SimpleNamespace(value="answer")),
        provider="mock",
        issues=[],
    )
    worker = ReplyWorker(
        ReplyWorkerConfig(dry_run=False),
        hh=Mock(),
        framework_writer=writer,
    )
    assert worker.generate_reply(_decision()) == "Да, работаю с React и TypeScript."
    assert writer.chat_reply.call_args.kwargs["resume_context"] == ""


def test_live_worker_skips_failed_framework_reply() -> None:
    writer = Mock()
    writer.chat_reply.side_effect = RuntimeError("provider unavailable")
    worker = ReplyWorker(
        ReplyWorkerConfig(dry_run=False),
        hh=Mock(),
        framework_writer=writer,
    )
    assert worker.generate_reply(_decision()) is None


def test_hh_interview_first_rules_are_in_trusted_system_prompt() -> None:
    request = build_chat_reply_request(
        context=["Работодатель: Был опыт REST API?"],
        initiated_by_us=False,
        vacancy_name="Backend Engineer",
        employer_name="Acme",
        latest_message_text="Был опыт REST API?",
        resume_context="Профиль: делал API интеграции.",
        profile="ai-engineer",
    )
    package = CommunicationFramework().prepare(request)
    assert "максимизировать шансы на приглашение на собеседование" in package.messages[0]["content"]
    assert request.voice.id == "maxim-ai-engineer"
    assert "Профиль: делал API интеграции." in package.messages[1]["content"]


def test_hh_interview_first_correction_is_system_rule_not_persona() -> None:
    request = build_chat_reply_request(
        context=["Работодатель: Был опыт с API?"],
        initiated_by_us=False,
        vacancy_name="Developer",
        employer_name="Acme",
        latest_message_text="Был опыт с API?",
        resume_context="Python, HTTP API",
        retry_disclaimer=True,
    )
    system = CommunicationFramework().prepare(request).messages[0]["content"]
    assert "Предыдущая генерация ответила отказом" in system
    assert "полного резюме" not in request.context["candidate_profile"]


def test_chat_style_is_in_trusted_system_rules() -> None:
    request = build_chat_reply_request(
        context=["Работодатель: Удобно завтра?"],
        initiated_by_us=True,
        vacancy_name="Developer",
        employer_name="Acme",
        latest_message_text="Удобно завтра?",
        retry_style=True,
    )
    system = CommunicationFramework().prepare(request).messages[0]["content"]
    assert "30-180 знаков" in system
    assert "обычные русские слова" in system
    assert "Предыдущий ответ был слишком длинным" in system


def test_hh_experience_reply_does_not_infer_absence_from_missing_facts() -> None:
    request = build_chat_reply_request(
        context=["Работодатель: Работали с кредитными продуктами?"],
        initiated_by_us=False,
        vacancy_name="Системный аналитик",
        employer_name="Acme",
        latest_message_text="Работали с кредитными продуктами?",
        resume_context="Опыт интеграций брокерского сервиса.",
    )
    system = CommunicationFramework().prepare(request).messages[0]["content"]
    assert "Отсутствие сведений в резюме не означает отсутствие опыта" in system
    assert "Не делай категоричных отрицаний" in system
    assert "Начни с наиболее релевантного подтвержденного опыта" in system
    assert "не выдумывай ни наличие, ни отсутствие опыта" in system
