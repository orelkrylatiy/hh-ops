from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hh_applicant_tool.automation.contact_collector import extract_contacts
from hh_applicant_tool.automation.reply_state import (
    EmployerContactStore,
    FollowupStore,
    ManualChatQueue,
    ReplySendLog,
)
from hh_applicant_tool.automation.upstream_chat_policy import (
    choose_quick_reply,
    is_followup_due,
    is_incoming_reply_due,
    quick_reply_options,
)
from hh_applicant_tool.communication import FrameworkWriter
from hh_applicant_tool.constants import CONFIG_DIR
from hh_applicant_tool.utils.config import resolve_profile_config_dir
from hh_applicant_tool.utils.resume_context import load_resume_context
from hh_applicant_tool.utils.string import contains_smiley

logger = logging.getLogger(__name__)

EMPLOYER_ROLE = "EMPLOYER"
APPLICANT_ROLE = "APPLICANT"
MAX_CONTEXT_MESSAGES = 30
MAX_REPLY_CHARS = 360
FOLLOWUP_MESSAGE = (
    "Здравствуйте! Хотел уточнить, удалось ли ознакомиться с моим откликом. "
    "Буду благодарен за обратную связь."
)

ACTION_REPLY = "REPLY_TEXT"
ACTION_IGNORE = "IGNORE"
ACTION_MANUAL = "MANUAL"
ACTION_FOLLOWUP = "FOLLOWUP"
ACTION_QUICK_REPLY = "QUICK_REPLY"
REPEATED_QUESTION_REPLIES = {"repeated_question_yes": "Да", "repeated_question_yes_lower": "да"}

AI_CLICHES = (
    "важно отметить",
    "таким образом",
    "в данном случае",
    "не просто",
    "дело не только",
)
PLACEHOLDER_TOKENS = ("[", "]", "{{", "}}", "<имя>", "<name>")
# A non-answer about incomplete resume data is never an acceptable recruiter reply.
CONTEXT_DISCLAIMER_RE = re.compile(
    r"(?:в доступной версии резюме|в резюме (?:не указано|нет (?:данных|информации))|"
    r"нет (?:достаточн(?:о|ых) )?(?:данных|информации) (?:в|о) резюме|"
    r"не могу (?:подтвердить|судить по резюме)|"
    r"не хочу (?:дополнять|придумывать) (?:этот )?опыт|"
    r"могу опираться только на сведения из полного резюме)",
    re.IGNORECASE,
)


# HH шлёт служебные уведомления (удаление вакансии и т.п.) с author=employer,
# поэтому роль не помогает - распознаём по тексту. На такие сообщения отвечать нельзя.
SYSTEM_NOTIFICATION_RE = re.compile(
    r"^\s*(Вакансия\s+(не\s+прошла\s+проверку|была\s+удалена|закрыта|снята\s+с\s+публикации|архивирована)"
    r"|Резюме\s+(было\s+)?отклонено"
    r"|Отклик\s+(был\s+)?(отклон|сня|истёк)"
    r"|Вы\s+можете\s+откликаться\s+на\s+другие\s+вакансии)",
    re.IGNORECASE,
)

ACKNOWLEDGEMENT_RE = re.compile(
    r"(спасибо\s+за\s+(отклик|интерес)|ваш\s+отклик\s+(получен|принят)|"
    r"резюме\s+(получено|рассмотрим)|мы\s+(рассмотрим|ознакомимся)|"
    r"(верн[её]мся|свяжемся)\s+с\s+вами)",
    re.IGNORECASE,
)
QUESTIONNAIRE_COMPLETED_RE = re.compile(
    r"(ваши\s+ответы\s+(?:отправлены|переданы)\s+работодателю"
    r"(?:[\s\S]{0,240}?если\s+(?:ваш\s+)?отклик[\s\S]{0,160}?"
    r"(?:заинтересует|подойд[её]т)[\s\S]{0,160}?"
    r"(?:напишет|позвонит|свяжется))?"
    r"|ответы\s+(?:отправлены|переданы)\s+работодателю)",
    re.IGNORECASE,
)

UI_ACTION_RE = re.compile(
    r"(нажм(?:ите|и)\s+(?:на\s+)?кноп|кнопк\w*\s+(?:ниже|выше)|"
    r"выбер(?:ите|и)\s+(?:один\s+)?вариант|выберите\s+ответ)",
    re.IGNORECASE,
)

QUESTION_HINT_RE = re.compile(
    r"\b(сколько|когда|какой|какая|какие|где|почему|готовы|можете|"
    r"есть\s+ли|расскажите|укажите|ответьте|уточните|подскажите)\b",
    re.IGNORECASE,
)

FOLLOWUP_HINT_RE = re.compile(
    r"\b(приглаша\w*|интервью|собеседован\w*|созвон\w*|встреч\w*|"
    r"тестов\w*|задан\w*|зарплат\w*|вилк\w*|офис\w*|удал[её]н\w*|"
    r"гибрид\w*|формат\w*|телеграм\w*|telegram|whatsapp|контакт\w*|"
    r"ссылк\w*|врем\w*|дат\w*)\b",
    re.IGNORECASE,
)


def is_system_notification(text: str) -> bool:
    return bool(SYSTEM_NOTIFICATION_RE.match(text or ""))


class HHCLIError(RuntimeError):
    """Raised when the hh-applicant-tool subprocess fails."""


@dataclass(frozen=True)
class ReplyWorkerConfig:
    profile_id: str = ""
    dry_run: bool = True
    max_chats: int = 100
    send_retries: int = 2
    send_retry_delay: float = 1.0
    human_cooldown_minutes: float = 0.0
    max_chat_age_days: float = 0.0
    followup_enabled: bool = False
    followup_after_days: float = 2.0
    auto_quick_replies: bool = False
    # Чаты, которые бот обязан игнорировать (живой диалог для ручного ответа).
    skip_chat_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReplyDecision:
    chat_id: str
    expected_last_message_id: str
    context: list[str]
    initiated_by_us: bool
    vacancy_name: str
    employer_name: str
    action: str = ACTION_REPLY
    reason: str = "employer_message"
    latest_message_text: str = ""
    resume_context: str = ""
    quick_options: tuple[str, ...] = ()
    resume_id: str = ""
    resume_alias: str = ""


class HHCLI:
    """Small JSON boundary around the existing CLI.

    Keeping network/auth logic in the main CLI means cron and the interactive
    commands use exactly the same token refresh and HTTP implementation.
    """

    # Транзиентные сетевые сбои hh/api: соединения до api.hh.ru периодически
    # флапают, и без ретраев падает весь прогон на первом же запросе.
    TRANSIENT_MARKERS = (
        "connection aborted",
        "connection reset",
        "timed out",
        "timeout",
        "max retries exceeded",
        "remote disconnected",
        "proxy error",
    )

    def __init__(self, profile_id: str = "") -> None:
        self.profile_id = profile_id

    @classmethod
    def _is_transient(cls, details: str) -> bool:
        lowered = details.lower()
        return any(marker in lowered for marker in cls.TRANSIENT_MARKERS)

    def _base_command(self) -> list[str]:
        # Планировщик не активирует venv: голое имя "hh-applicant-tool" не
        # резолвится по PATH, и subprocess падает с WinError 2 ещё до запроса.
        # Зовём CLI через тот же интерпретатор, что и сам воркер.
        command = [sys.executable, "-m", "hh_applicant_tool", "--no-auto-auth"]
        if self.profile_id:
            command.extend(["--profile-id", self.profile_id])
        return command

    def call_api(
        self,
        endpoint: str,
        *,
        method: str = "GET",
        json_data: dict[str, Any] | None = None,
        form_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # --method идёт ДО позиционных: argparse не матчит позиционные после
        # опциональных в nargs="*" (endpoint, --method POST, param=... -> error).
        command = [*self._base_command(), "call-api"]
        if method != "GET":
            command.extend(["--method", method])
        command.append(endpoint)
        if form_params is not None:
            # call-api без --data шлёт PARAM=VALUE как form-encoded тело
            command.extend(f"{key}={value}" for key, value in form_params.items())
        if json_data is not None:
            command.extend(
                ["--data", json.dumps(json_data, ensure_ascii=False, separators=(",", ":"))]
            )

        # Ретраим только GET: повторный POST может задвоить сообщение,
        # идемпотентность отправки решается в send_reply через перечитывание чата.
        attempts = 3 if method == "GET" else 1
        # Дочерний CLI пишет эмодзи/кириллицу в pipe: без UTF-8-режима Python на
        # Windows падает на charmap ещё до ответа. all-profiles.sh экспортирует
        # PYTHONUTF8 для планировщика, но прямой запуск reply.sh проходит без
        # него — задаём UTF-8 и ребёнку (env), и декодированию его вывода.
        child_env = {**os.environ, "PYTHONUTF8": "1"}
        for attempt in range(attempts):
            try:
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                    check=False,
                    env=child_env,
                )
            except subprocess.TimeoutExpired as exc:
                # Зависший CLI-вызов — транзиентная проблема, как и сетевые
                # сбои: ретраим GET и отдаём HHCLIError после исчерпания.
                details = f"HH CLI timed out after 60s: {' '.join(command)}"
                if attempt + 1 < attempts:
                    time.sleep(3 * (attempt + 1))
                    continue
                raise HHCLIError(details) from exc
            if result.returncode != 0:
                details = result.stderr.strip() or result.stdout.strip() or "unknown HH CLI error"
                if attempt + 1 < attempts and self._is_transient(details):
                    time.sleep(3 * (attempt + 1))
                    continue
                raise HHCLIError(details)
            if not result.stdout.strip():
                return {}
            try:
                payload = json.loads(result.stdout)
            except json.JSONDecodeError as exc:
                raise HHCLIError(f"invalid HH JSON: {result.stdout[:300]}") from exc
            if not isinstance(payload, dict):
                raise HHCLIError("HH API returned a non-object response")
            return payload
        raise HHCLIError("unreachable")


def load_json_config(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as file:
        payload = json.load(file)
    if not isinstance(payload, dict):
        raise ValueError("config.json must contain a JSON object")
    return payload


def message_role(message: dict[str, Any]) -> str:
    sender = message.get("sender_display_info")
    if not isinstance(sender, dict):
        author = message.get("author")
        if isinstance(author, dict):
            participant = str(author.get("participant_type") or "").upper()
            return participant if participant in (EMPLOYER_ROLE, APPLICANT_ROLE) else ""
        return ""
    return str(sender.get("role") or "").upper()


def message_text(message: dict[str, Any]) -> str:
    payload = message.get("payload")
    if isinstance(payload, dict):
        text = str(payload.get("text") or "").strip()
        if text:
            return text
    return str(message.get("text") or "").strip()


def message_id(message: dict[str, Any]) -> str:
    return str(message.get("id") or "")


def message_created_at(message: dict[str, Any]) -> str:
    """Timestamp for both current /negotiations and legacy /common/chats payloads."""
    return str(message.get("created_at") or message.get("creation_time") or "").strip()


def sorted_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return chat messages oldest-first, failing closed if order is unknowable."""
    if not messages:
        return []
    if any(not message_created_at(item) for item in messages):
        logger.warning(
            "HH chat history contains a message without created_at/creation_time; "
            "refusing to infer the latest sender"
        )
        return []
    return sorted(messages, key=message_created_at)


def normalize_message_text(text: str) -> str:
    """Normalize harmless formatting differences for repeated-bot detection."""
    normalized = re.sub(r"\s+", " ", (text or "").strip().lower())
    return normalized.strip(" .,!?:;…-")


def repeated_employer_message_count(messages: list[dict[str, Any]]) -> int:
    """Count earlier exact matches for the latest employer message."""
    ordered = sorted_messages(messages)
    if len(ordered) < 2 or message_role(ordered[-1]) != EMPLOYER_ROLE:
        return 0

    latest_text = normalize_message_text(message_text(ordered[-1]))
    if not latest_text:
        return 0

    return sum(
        1
        for item in ordered[:-1]
        if message_role(item) == EMPLOYER_ROLE
        and normalize_message_text(message_text(item)) == latest_text
    )


def repeated_employer_message_after_reply(messages: list[dict[str, Any]]) -> bool:
    """Compatibility helper: true when the latest employer message is repeated."""
    return repeated_employer_message_count(messages) > 0


def candidate_answers_to_repeated_question(messages: list[dict[str, Any]]) -> int:
    """Count applicant messages after the first occurrence of the repeated text."""
    ordered = sorted_messages(messages)
    if len(ordered) < 2 or message_role(ordered[-1]) != EMPLOYER_ROLE:
        return 0
    latest_text = normalize_message_text(message_text(ordered[-1]))
    if not latest_text:
        return 0
    seen = False
    answers = 0
    for item in ordered[:-1]:
        if (
            message_role(item) == EMPLOYER_ROLE
            and normalize_message_text(message_text(item)) == latest_text
        ):
            seen = True
            continue
        if seen and message_role(item) == APPLICANT_ROLE:
            answers += 1
    return answers


def repeated_question_fallback(messages: list[dict[str, Any]]) -> str | None:
    """Repeat the candidate's last answer to the same repeated question."""
    if not messages or message_role(messages[-1]) != EMPLOYER_ROLE:
        return None
    latest = messages[-1]
    text = message_text(latest)
    normalized = normalize_message_text(text)
    latest_id = message_id(latest)
    if not latest_id or not normalized:
        return None
    if "?" not in text and not QUESTION_HINT_RE.search(text) and not FOLLOWUP_HINT_RE.search(text):
        return None

    seen_ids = {latest_id}
    answers: list[str] = []
    for item in reversed(messages[:-1]):
        role = message_role(item)
        if role == APPLICANT_ROLE:
            answer = message_text(item).strip()
            if answer:
                answers.append(answer)
            continue
        if role != EMPLOYER_ROLE or normalize_message_text(message_text(item)) != normalized:
            break
        prior_id = message_id(item)
        if not prior_id or prior_id in seen_ids:
            continue
        seen_ids.add(prior_id)
        previous_answer = next(iter(answers), "")
        if not previous_answer:
            # Preserve the established literal fallback when the employer
            # duplicated a question before the candidate had answered it.
            return "repeated_question_yes"
        if re.match(r"^\s*(?:да|yes)\b", previous_answer, re.IGNORECASE):
            return "repeated_question_yes"
        if len(previous_answer) > MAX_REPLY_CHARS or reply_quality_issues(previous_answer):
            return None
        return "repeated_question_echo:" + previous_answer
    return None


def classify_chat(messages: list[dict[str, Any]]) -> tuple[str, str]:
    """Classify the latest employer turn before spending an LLM call."""
    ordered = sorted_messages(messages)
    if not ordered:
        return ACTION_IGNORE, "empty_or_unordered_history"

    latest = ordered[-1]
    text = message_text(latest)
    if message_role(latest) != EMPLOYER_ROLE:
        return ACTION_IGNORE, "latest_not_employer"
    if not text:
        return ACTION_MANUAL, "employer_message_without_text"
    if is_system_notification(text):
        return ACTION_IGNORE, "hh_system_notification"
    if UI_ACTION_RE.search(text):
        return ACTION_MANUAL, "ui_action_hint"
    if (
        QUESTIONNAIRE_COMPLETED_RE.search(text)
        and "?" not in text
        and not QUESTION_HINT_RE.search(text)
        and not FOLLOWUP_HINT_RE.search(text)
    ):
        return ACTION_IGNORE, "questionnaire_completed"
    if (
        "?" not in text
        and not QUESTION_HINT_RE.search(text)
        and not FOLLOWUP_HINT_RE.search(text)
        and ACKNOWLEDGEMENT_RE.search(text)
    ):
        return ACTION_IGNORE, "acknowledgement_without_question"
    if repeated_employer_message_count(ordered):
        fallback = repeated_question_fallback(ordered)
        if fallback is not None:
            return ACTION_REPLY, fallback
        return ACTION_MANUAL, "repeated_employer_question"
    return ACTION_REPLY, "employer_message"


def sanitize_reply_text(text: str) -> str:
    """Normalize punctuation and yo in generated free-text chat replies."""
    return (text or "").translate(str.maketrans({"—": "-", "–": "-", "ё": "е", "Ё": "Е"}))


def reply_quality_issues(text: str) -> list[str]:
    normalized = " ".join((text or "").split())
    if not normalized:
        return ["empty reply"]

    issues: list[str] = []
    lowered = normalized.lower()
    if len(normalized) > MAX_REPLY_CHARS:
        issues.append("reply is too long")
    if "—" in normalized or "–" in normalized:
        issues.append("contains a long dash")
    if any(token in normalized for token in PLACEHOLDER_TOKENS):
        issues.append("contains a placeholder")
    if any(phrase in lowered for phrase in AI_CLICHES):
        issues.append("contains an AI-style cliche")
    if CONTEXT_DISCLAIMER_RE.search(normalized):
        issues.append("contains a resume-data disclaimer")
    if contains_smiley(normalized):
        issues.append("contains a smiley or emoji")
    return issues


def compact_resume_context(
    persona: str, full_resume: dict[str, Any], query: str, limit: int = 2700
) -> str:
    """Prioritize relevant concrete experience under Humanizer's 3500-char JSON cap."""
    parts: list[str] = []
    if title := str(full_resume.get("title") or "").strip():
        parts.append(f"Должность в HH: {title}")
    if skills := str(full_resume.get("skills") or "").strip():
        parts.append(f"О себе в HH: {skills[:600]}")
    skill_set = full_resume.get("skill_set")
    if isinstance(skill_set, list) and skill_set:
        skills_text = ", ".join(
            str(skill.get("name") or "") if isinstance(skill, dict) else str(skill)
            for skill in skill_set[:45]
        )
        parts.append(f"Навыки HH: {skills_text[:600]}")
    experience = full_resume.get("experience")
    if isinstance(experience, list):
        for item in experience[:3]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("company") or "")
            position = str(item.get("position") or "")
            description = str(item.get("description") or "")
            parts.append(f"Опыт HH: {name}, {position}. {description[:850]}")

    remote = "\n".join(parts)
    tokens = {
        word
        for word in re.findall(r"[a-zа-яё0-9]{4,}", query.lower())
        if word not in {"какие", "какой", "какая", "опыт", "работали", "были", "есть"}
    }

    def excerpt(text: str, budget: int) -> str:
        if len(text) <= budget:
            return text
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            return ""
        # Include the opening positioning, then relevant examples from the
        # entire persona/full resume (not merely its first few paragraphs).
        chosen = [lines[0]]
        remaining = list(enumerate(lines[1:], 1))
        remaining.sort(
            key=lambda indexed: (
                -sum(token in indexed[1].lower() for token in tokens),
                indexed[0],
            )
        )
        for _, line in remaining:
            if line in chosen:
                continue
            candidate = "\n".join([*chosen, line])
            if len(candidate) <= budget:
                chosen.append(line)
        return "\n".join(chosen)[:budget]

    # Reserve room for vacancy, employer and latest message in prompt JSON.
    # Local persona first (per-resume positioning), then actual HH resume.
    persona_budget = min(1550, limit) if persona else 0
    local_text = excerpt(persona.strip(), persona_budget) if persona_budget else ""
    remote_budget = max(0, limit - len(local_text) - (2 if local_text else 0))
    remote_text = excerpt(remote, remote_budget) if remote_budget else ""
    return "\n\n".join(part for part in (local_text, remote_text) if part)


def safe_preview_reply(initiated_by_us: bool) -> str:
    if initiated_by_us:
        return "Здравствуйте! Спасибо за сообщение. Готов ответить на вопросы и обсудить детали."
    return "Здравствуйте! Спасибо за приглашение. Готов ответить на вопросы и обсудить детали."


def build_context(messages: list[dict[str, Any]]) -> tuple[list[str], bool]:
    ordered = sorted_messages(messages)
    if not ordered:
        return [], False
    first_role = message_role(ordered[0])
    context: list[str] = []
    for item in ordered[-MAX_CONTEXT_MESSAGES:]:
        text = message_text(item)
        if not text:
            continue
        role = message_role(item)
        if role == APPLICANT_ROLE:
            author = "Я"
        elif role == EMPLOYER_ROLE:
            author = "Работодатель"
        else:
            continue
        context.append(f"{author}: {text}")
    return context, first_role == APPLICANT_ROLE


class ReplyWorker:
    def __init__(
        self,
        config: ReplyWorkerConfig,
        *,
        hh: HHCLI,
        manual_queue: ManualChatQueue | None = None,
        framework_writer: FrameworkWriter | None,
        send_log: ReplySendLog | None = None,
        contact_store: EmployerContactStore | None = None,
        followup_store: FollowupStore | None = None,
    ) -> None:
        self.config = config
        self.hh = hh
        self.manual_queue = manual_queue
        self.framework_writer = framework_writer
        self.send_log = send_log
        self.contact_store = contact_store
        self.followup_store = followup_store
        self.contacts_collected_last_scan = 0
        self.resume_aliases = self._load_resume_aliases()
        self._full_resume_cache: dict[str, dict[str, Any]] = {}

    def _load_resume_aliases(self) -> dict[str, str]:
        base_dir = Path(os.environ.get("CONFIG_DIR", str(CONFIG_DIR)))
        config_dir = resolve_profile_config_dir(base_dir, self.config.profile_id)
        try:
            payload = json.loads((config_dir / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
        aliases = payload.get("resume_aliases", {}) if isinstance(payload, dict) else {}
        return aliases if isinstance(aliases, dict) else {}

    def collect_candidate_chats(self) -> list[dict[str, Any]]:
        """Collect chats via /negotiations (/common/chats is forbidden for API tokens)."""
        chats: list[dict[str, Any]] = []
        page = 0
        inspected = 0
        per_page = min(max(self.config.max_chats, 1), 100)
        self.contacts_collected_last_scan = 0
        while inspected < self.config.max_chats:
            payload = self.hh.call_api(f"/negotiations?page={page}&per_page={per_page}")
            items = payload.get("items")
            if not isinstance(items, list) or not items:
                break
            for item in items:
                if not isinstance(item, dict):
                    continue
                if inspected >= self.config.max_chats:
                    break
                inspected += 1
                negotiation_id = str(item.get("id") or "")
                if not negotiation_id:
                    continue
                messages: list[dict[str, Any]] | None = None
                if self.contact_store is not None:
                    try:
                        messages = self._negotiation_messages(negotiation_id)
                    except HHCLIError as exc:
                        logger.warning(
                            "Could not load messages for negotiation %s: %s", negotiation_id, exc
                        )
                        continue
                    self.contacts_collected_last_scan += self._collect_contacts(
                        item, negotiation_id, messages
                    )
                state = item.get("state")
                if isinstance(state, dict) and state.get("id") == "discard":
                    if negotiation_id and self.manual_queue is not None and not self.config.dry_run:
                        self.manual_queue.resolve_chat(negotiation_id)
                    continue
                # /negotiations exposes messaging_status: only "ok" chats accept
                # POST /negotiations/{id}/messages (no_invitation/disabled_by_employer
                # are rejected server-side; skip them before burning AI/API calls).
                messaging_status = str(item.get("messaging_status") or "")
                if messaging_status and messaging_status != "ok":
                    continue
                if negotiation_id in self.config.skip_chat_ids:
                    continue
                if messages is None:
                    try:
                        messages = self._negotiation_messages(negotiation_id)
                    except HHCLIError as exc:
                        logger.warning(
                            "Could not load messages for negotiation %s: %s", negotiation_id, exc
                        )
                        continue
                ordered = sorted_messages(messages)
                if not ordered:
                    continue
                latest = ordered[-1]
                latest_id = message_id(latest)
                latest_role = message_role(latest)
                if latest_role != EMPLOYER_ROLE:
                    if self.manual_queue is not None and not self.config.dry_run:
                        self.manual_queue.resolve_chat(negotiation_id)
                    if (
                        latest_role == APPLICANT_ROLE
                        and self.config.followup_enabled
                        and self.followup_store is not None
                        and not self.followup_store.is_recorded(negotiation_id)
                        and is_followup_due(
                            latest,
                            after_days=self.config.followup_after_days,
                            max_chat_age_days=self.config.max_chat_age_days,
                        )
                        and not any(
                            is_system_notification(message_text(item))
                            for item in ordered[-6:]
                            if message_role(item) == EMPLOYER_ROLE
                        )
                    ):
                        chats.append(item)
                    continue
                if not is_incoming_reply_due(
                    latest,
                    human_cooldown_minutes=self.config.human_cooldown_minutes,
                    max_chat_age_days=self.config.max_chat_age_days,
                ):
                    continue
                if (
                    self.send_log is not None
                    and latest_id
                    and self.send_log.is_recorded(negotiation_id, latest_id)
                ):
                    logger.info(
                        "Chat %s already answered for employer message %s",
                        negotiation_id,
                        latest_id,
                    )
                    continue
                if self.manual_queue is not None and not self.config.dry_run and latest_id:
                    self.manual_queue.resolve_chat(
                        negotiation_id,
                        keep_message_id=latest_id,
                    )
                chats.append(item)
                if len(chats) >= self.config.max_chats:
                    break
            pages = int(payload.get("pages") or 0)
            if not pages or page + 1 >= pages:
                break
            page += 1
        return chats

    def _collect_contacts(
        self,
        chat: dict[str, Any],
        chat_id: str,
        messages: list[dict[str, Any]],
    ) -> int:
        if self.contact_store is None:
            return 0
        vacancy_name, employer_name = self._vacancy_info(chat)
        inserted = 0
        for message in messages:
            if message_role(message) != EMPLOYER_ROLE:
                continue
            text = message_text(message)
            msg_id = message_id(message)
            if not text or not msg_id:
                continue
            for contact in extract_contacts(text):
                if self.contact_store.save(
                    profile_id=self.config.profile_id,
                    chat_id=chat_id,
                    message_id=msg_id,
                    message_created_at=message_created_at(message),
                    vacancy_name=vacancy_name,
                    employer_name=employer_name,
                    contact_type=contact.contact_type,
                    contact_value=contact.value,
                    normalized_value=contact.normalized_value,
                    message_text=text,
                ):
                    inserted += 1
                    logger.info(
                        "Saved %s contact from chat %s: %s",
                        contact.contact_type,
                        chat_id,
                        contact.normalized_value,
                    )
        return inserted

    def _negotiation_messages(self, negotiation_id: str) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        page = 0
        while page < 10:
            payload = self.hh.call_api(f"/negotiations/{negotiation_id}/messages?page={page}")
            items = payload.get("items")
            if not isinstance(items, list) or not items:
                break
            messages.extend(item for item in items if isinstance(item, dict))
            pages = int(payload.get("pages") or 0)
            if not pages or page + 1 >= pages:
                break
            page += 1
        return messages

    def _chat_detail(self, chat_id: str) -> dict[str, Any]:
        return {"messages": self._negotiation_messages(chat_id)}

    @staticmethod
    def _latest_message(detail: dict[str, Any]) -> dict[str, Any] | None:
        raw = detail.get("messages")
        if not isinstance(raw, list):
            return None
        messages = [item for item in raw if isinstance(item, dict)]
        ordered = sorted_messages(messages)
        return ordered[-1] if ordered else None

    @staticmethod
    def _write_allowed(detail: dict[str, Any]) -> bool:
        states = detail.get("chat_states")
        if not isinstance(states, dict):
            return True
        write_state = states.get("write_message_state")
        if not isinstance(write_state, dict):
            return True
        return write_state.get("allowed") is not False

    def _vacancy_info(self, chat: dict[str, Any]) -> tuple[str, str]:
        vacancy = chat.get("vacancy")
        if isinstance(vacancy, dict):
            employer = vacancy.get("employer")
            employer_name = str(employer.get("name") or "") if isinstance(employer, dict) else ""
            return str(vacancy.get("name") or "вакансия"), employer_name
        return self._vacancy_context({})

    def _vacancy_context(self, detail: dict[str, Any]) -> tuple[str, str]:
        display = detail.get("display")
        fallback_title = (
            str(display.get("title") or "вакансия") if isinstance(display, dict) else "вакансия"
        )
        vacancy_id = str(detail.get("vacancy_id") or "")
        if not vacancy_id:
            return fallback_title, ""
        try:
            vacancy = self.hh.call_api(f"/vacancies/{vacancy_id}")
        except HHCLIError as exc:
            logger.warning("Could not load vacancy %s: %s", vacancy_id, exc)
            return fallback_title, ""
        employer = vacancy.get("employer")
        employer_name = ""
        if isinstance(employer, dict):
            employer_name = str(employer.get("name") or "")
        return str(vacancy.get("name") or fallback_title), employer_name

    def make_decision(self, chat: dict[str, Any]) -> ReplyDecision | None:
        chat_id = str(chat.get("id") or "")
        if not chat_id or chat_id in self.config.skip_chat_ids:
            return None
        detail = self._chat_detail(chat_id)
        if detail.get("block_reason") or not self._write_allowed(detail):
            return None

        latest = self._latest_message(detail)
        if latest is None:
            return None
        latest_id = message_id(latest)
        if not latest_id:
            return None
        latest_role = message_role(latest)
        followup = latest_role == APPLICANT_ROLE
        if followup:
            if (
                not self.config.followup_enabled
                or self.followup_store is None
                or self.followup_store.is_recorded(chat_id)
                or not is_followup_due(
                    latest,
                    after_days=self.config.followup_after_days,
                    max_chat_age_days=self.config.max_chat_age_days,
                )
            ):
                return None
        elif latest_role != EMPLOYER_ROLE or not is_incoming_reply_due(
            latest,
            human_cooldown_minutes=self.config.human_cooldown_minutes,
            max_chat_age_days=self.config.max_chat_age_days,
        ):
            return None

        raw_messages = detail.get("messages")
        messages = (
            [item for item in raw_messages if isinstance(item, dict)]
            if isinstance(raw_messages, list)
            else []
        )
        context, initiated_by_us = build_context(messages)
        if not context:
            return None
        if followup:
            action, reason = ACTION_FOLLOWUP, "unanswered_application"
            options = ()
        else:
            action, reason = classify_chat(messages)
            options = quick_reply_options(latest)
            if options and (
                reason in REPEATED_QUESTION_REPLIES
                or reason.startswith("repeated_question_echo:")
            ):
                # Explicit buttons take precedence over free-text fallback.
                action, reason = ACTION_MANUAL, "ui_action_hint"
            if (
                self.config.auto_quick_replies
                and options
                and action != ACTION_IGNORE
                and reason != "repeated_employer_question"
            ):
                action, reason = ACTION_QUICK_REPLY, "structured_send_options"
        vacancy_name, employer_name = self._vacancy_info(chat)
        resume = chat.get("resume")
        resume_id = str(resume.get("id") or "") if isinstance(resume, dict) else ""
        # Negotiation lists sometimes omit resume.id. Infer only when there is
        # exactly one configured resume, never guess across multiple personas.
        if not resume_id and len(self.resume_aliases) == 1:
            resume_id = str(next(iter(self.resume_aliases.values())))
        resume_alias = next(
            (
                alias
                for alias, configured_id in self.resume_aliases.items()
                if str(configured_id) == resume_id
            ),
            None,
        )
        resume_context = load_resume_context(
            resume_id=resume_id,
            alias=resume_alias,
            profile_id=self.config.profile_id,
        )
        return ReplyDecision(
            chat_id=chat_id,
            expected_last_message_id=latest_id,
            context=context,
            initiated_by_us=initiated_by_us,
            vacancy_name=vacancy_name,
            employer_name=employer_name,
            action=action,
            reason=reason,
            latest_message_text=message_text(latest),
            resume_context=resume_context,
            quick_options=options,
            resume_id=resume_id,
            resume_alias=resume_alias or "",
        )

    def _live_resume_context(self, decision: ReplyDecision) -> str:
        """Use the selected persona AND HH's full resume for recruiter answers.

        Called only for live generation; dry-run never downloads a full resume.
        The selected resume ID is the only allowed source: no cross-account mix.
        """
        local = (getattr(decision, "resume_context", "") or "").strip()
        resume_id = str(getattr(decision, "resume_id", "") or "")
        full: dict[str, Any] = {}
        if resume_id:
            if resume_id in self._full_resume_cache:
                full = self._full_resume_cache[resume_id]
            else:
                try:
                    value = self.hh.call_api(f"/resumes/{resume_id}")
                    if isinstance(value, dict):
                        full = value
                        self._full_resume_cache[resume_id] = value
                except HHCLIError as exc:
                    logger.warning(
                        "HH full resume unavailable for chat %s, using persona: %s",
                        decision.chat_id,
                        exc,
                    )
        return compact_resume_context(
            local, full, decision.latest_message_text + " " + decision.vacancy_name
        )

    def generate_reply(self, decision: ReplyDecision) -> str | None:
        # Repeated questions reuse the candidate's own earlier answer verbatim.
        if decision.reason.startswith("repeated_question_echo:"):
            return decision.reason.removeprefix("repeated_question_echo:")
        if decision.reason in REPEATED_QUESTION_REPLIES:
            return REPEATED_QUESTION_REPLIES[decision.reason]
        # A follow-up is sent after our own application message, so there is no
        # new employer message for the model to answer. Keep it deterministic:
        # generated replies here can invent recruiter statements or contacts.
        if decision.action == ACTION_FOLLOWUP:
            return FOLLOWUP_MESSAGE
        if self.config.dry_run:
            if decision.action == ACTION_QUICK_REPLY:
                return f"[preview: выбор из {len(decision.quick_options)} вариантов]"
            return safe_preview_reply(decision.initiated_by_us)
        if self.framework_writer is None:
            raise ValueError("FrameworkWriter is required for live replies")
        request_args = {
            "context": (
                [
                    *decision.context,
                    "Выбери только один точный ответ из вариантов: "
                    + " | ".join(decision.quick_options),
                ]
                if decision.action == ACTION_QUICK_REPLY
                else decision.context
            ),
            "initiated_by_us": decision.initiated_by_us,
            "vacancy_name": decision.vacancy_name,
            "employer_name": decision.employer_name,
            "latest_message_text": decision.latest_message_text,
            "resume_context": self._live_resume_context(decision),
            "profile": (
                "ai-engineer"
                if getattr(decision, "resume_alias", "") == "ai-engineer"
                else "frontend-react"
            ),
        }
        try:
            result = self.framework_writer.chat_reply(**request_args)
            reply = result.text.strip()
            if decision.action != ACTION_QUICK_REPLY:
                reply = sanitize_reply_text(reply)
                issues = reply_quality_issues(reply)
                if issues:
                    logger.warning(
                        "Framework reply needs revision for chat %s: %s",
                        decision.chat_id,
                        ", ".join(issues),
                    )
                    result = self.framework_writer.chat_reply(
                        **request_args,
                        retry_disclaimer=bool(CONTEXT_DISCLAIMER_RE.search(reply)),
                        retry_style=True,
                    )
                    reply = sanitize_reply_text(result.text.strip())
        except Exception as exc:
            logger.error("Framework reply failed for chat %s: %s", decision.chat_id, exc)
            return None
        if decision.action == ACTION_QUICK_REPLY:
            matched = choose_quick_reply(reply, decision.quick_options)
            if matched is None:
                logger.warning("No confident structured option for chat %s", decision.chat_id)
                return None
            # HH's explicit option text must remain byte-for-byte unchanged.
            reply = matched
        issues = reply_quality_issues(reply)
        if issues:
            logger.warning(
                "Framework reply rejected for chat %s: %s", decision.chat_id, ", ".join(issues)
            )
            return None
        # Humanizer's str subclass exposes diagnostics as dynamic attributes.
        plan = getattr(result, "plan", None)
        logger.info(
            "Framework reply generated for chat %s: plan=%s provider=%s issues=%s",
            decision.chat_id,
            getattr(getattr(plan, "action", None), "value", None),
            getattr(result, "provider", None),
            [issue.code for issue in getattr(result, "issues", ())],
        )
        return reply

    def is_still_current(self, decision: ReplyDecision) -> bool:
        detail = self._chat_detail(decision.chat_id)
        if not self._write_allowed(detail):
            return False
        latest = self._latest_message(detail)
        if latest is None:
            return False
        expected_role = APPLICANT_ROLE if decision.action == ACTION_FOLLOWUP else EMPLOYER_ROLE
        return (
            message_role(latest) == expected_role
            and message_id(latest) == decision.expected_last_message_id
        )

    def _message_already_sent(self, decision: ReplyDecision, text: str) -> bool:
        detail = self._chat_detail(decision.chat_id)
        latest = self._latest_message(detail)
        return bool(
            latest
            and message_role(latest) == APPLICANT_ROLE
            and message_text(latest) == text.strip()
        )

    def send_reply(self, decision: ReplyDecision, text: str) -> bool:
        if self.config.dry_run:
            return True
        for attempt in range(self.config.send_retries + 1):
            try:
                self.hh.call_api(
                    f"/negotiations/{decision.chat_id}/messages",
                    method="POST",
                    form_params={"message": text},
                )
                return True
            except HHCLIError as exc:
                if self._message_already_sent(decision, text):
                    logger.info(
                        "Chat %s already contains the intended reply; treating retry as success",
                        decision.chat_id,
                    )
                    return True
                if attempt >= self.config.send_retries:
                    logger.error("Failed to send chat %s: %s", decision.chat_id, exc)
                    return False
                time.sleep(self.config.send_retry_delay)
        return False

    def run(self) -> dict[str, Any]:
        stats: dict[str, Any] = {
            "candidates": 0,
            "planned": 0,
            "sent": 0,
            "stale": 0,
            "skipped": 0,
            "ignored": 0,
            "manual": 0,
            "errors": 0,
            "contacts_saved": 0,
            "fallback": 0,
        }
        candidates = self.collect_candidate_chats()
        stats["contacts_saved"] = self.contacts_collected_last_scan
        stats["candidates"] = len(candidates)
        for chat in candidates:
            try:
                decision = self.make_decision(chat)
                if decision is None:
                    stats["skipped"] += 1
                    continue
                if decision.action == ACTION_IGNORE:
                    logger.info(
                        "Chat %s classified IGNORE: %s",
                        decision.chat_id,
                        decision.reason,
                    )
                    stats["ignored"] += 1
                    continue
                if decision.action == ACTION_MANUAL:
                    logger.warning(
                        "Chat %s requires manual/browser handling: %s",
                        decision.chat_id,
                        decision.reason,
                    )
                    if self.manual_queue is not None and not self.config.dry_run:
                        self.manual_queue.enqueue(
                            chat_id=decision.chat_id,
                            message_id=decision.expected_last_message_id,
                            message_text=decision.latest_message_text,
                            vacancy_name=decision.vacancy_name,
                            employer_name=decision.employer_name,
                            reason=decision.reason,
                        )
                    stats["manual"] += 1
                    continue
                reply = self.generate_reply(decision)
                if not reply:
                    if decision.action == ACTION_QUICK_REPLY:
                        if self.manual_queue is not None and not self.config.dry_run:
                            self.manual_queue.enqueue(
                                chat_id=decision.chat_id,
                                message_id=decision.expected_last_message_id,
                                message_text=decision.latest_message_text,
                                vacancy_name=decision.vacancy_name,
                                employer_name=decision.employer_name,
                                reason="quick_reply_uncertain",
                            )
                        stats["manual"] += 1
                    else:
                        stats["errors"] += 1
                    continue
                if self.config.dry_run:
                    logger.info("DRY-RUN chat=%s reply=%s", decision.chat_id, reply)
                    stats["planned"] += 1
                    continue
                if not self.is_still_current(decision):
                    logger.info(
                        "Chat %s changed while generating; skip stale reply", decision.chat_id
                    )
                    stats["stale"] += 1
                    continue
                if decision.action == ACTION_FOLLOWUP:
                    if self.followup_store is None or not self.followup_store.claim(
                        decision.chat_id, decision.expected_last_message_id
                    ):
                        stats["skipped"] += 1
                        continue
                elif self.send_log is not None and not self.send_log.claim(
                    decision.chat_id, decision.expected_last_message_id
                ):
                    stats["skipped"] += 1
                    continue
                if self.send_reply(decision, reply):
                    if decision.action == ACTION_FOLLOWUP:
                        if self.followup_store is not None:
                            self.followup_store.mark_sent(decision.chat_id)
                    elif self.send_log is not None:
                        self.send_log.mark_sent(decision.chat_id, decision.expected_last_message_id)
                    stats["sent"] += 1
                    if (
                        decision.reason.startswith("repeated_question_echo:")
                        or decision.reason in REPEATED_QUESTION_REPLIES
                    ):
                        stats["fallback"] += 1
                else:
                    stats["errors"] += 1
            except (HHCLIError, ValueError) as exc:
                logger.error("Reply worker skipped a chat: %s", exc)
                stats["errors"] += 1
        return stats
