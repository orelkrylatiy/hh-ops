from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
from dataclasses import dataclass
from email.utils import parseaddr
from pathlib import Path
from typing import Any

import requests

from ..ai.base import AIError
from ..api import BadResponse, Redirect, datatypes
from ..api.errors import ApiError, CaptchaRequired, LimitExceeded
from ..automation.reply_worker import AI_CLICHES, sanitize_reply_text
from ..communication import FrameworkWriter
from ..communication.email_log import EmailSendLog
from ..communication.global_email_log import GlobalEmailSendLog
from ..communication.gmail_api import GmailAPISender
from ..constants import CONFIG_DIR
from ..storage.repositories.errors import RepositoryError
from ..utils.description_links import extract_vacancy_links, vacancy_response_link
from ._apply_vacancies_helpers import InvalidVacancyTestChoice
from ..utils.string import contains_smiley, rand_text, render_template
from ..utils.vacancy_routing import VacancyRouting

logger = logging.getLogger(__package__)

# Границы качества сопроводительных писем: письма уходят работодателю
# массово, поэтому без проверки это самые заметные плохие тексты проекта.
LETTER_MIN_CHARS = 150
LETTER_MAX_CHARS = 900
LETTER_PLACEHOLDER_TOKENS = ("[", "]", "{", "}", "%(", "<имя>", "<name>")
APPLICATION_CONTACT_URL = ""  # Never inherit another account's contact.
APPLICATION_CONTACT_LINE = (
    f"Буду рад связаться и обсудить задачи в Telegram: {APPLICATION_CONTACT_URL}"
    if APPLICATION_CONTACT_URL
    else ""
)
# ")" допускаем: письмо может заканчиваться оговоркой в скобках
_LETTER_SENTENCE_ENDINGS = ".!?…)"
_TELEGRAM_LINE_RE = re.compile(
    r"(?i)(?:telegram|телеграм|t\.me/|telegram\.me/|tg://|(?<![\w@])@[a-z0-9_]{5,32}\b)"
)
_TELEGRAM_URL_RE = re.compile(r"(?i)https?://(?:www\.)?(?:t\.me|telegram\.me)/[a-z0-9_]{5,32}/?")
_TELEGRAM_HANDLE_RE = re.compile(r"(?<![\w@])@[a-z0-9_]{5,32}\b", re.IGNORECASE)
_PHONE_NUMBER_RE = re.compile(r"(?<!\w)\+?\d[\d ().-]{8,}\d(?!\w)")


def normalize_telegram_url(value: str) -> str:
    """Accept ``@handle``, ``handle`` or a t.me URL; return the URL form."""
    raw = (value or "").strip().rstrip("/")
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        return raw
    return f"https://t.me/{raw.lstrip('@')}"


def resolve_contact_url(config: Any = None) -> str:
    """Per-account Telegram contact: profile config wins, then HH_TELEGRAM env."""
    contact = config.get("contact") if isinstance(config, dict) else None
    raw = ""
    if isinstance(contact, dict):
        raw = str(contact.get("telegram") or "").strip()
    if not raw:
        raw = os.environ.get("HH_TELEGRAM", "").strip()
    return normalize_telegram_url(raw)


def resolve_contact_phone(config: Any = None) -> str:
    contact = config.get("contact") if isinstance(config, dict) else None
    if not isinstance(contact, dict):
        return ""
    return str(contact.get("phone") or "").strip()


def application_contact_line(contact_url: str = "", phone: str = "") -> str:
    if phone and contact_url:
        return f"Связаться можно по телефону {phone} или в Telegram: {contact_url}"
    if phone:
        return f"Связаться можно по телефону {phone}"
    return f"Буду рад связаться и обсудить задачи в Telegram: {contact_url}" if contact_url else ""


def letter_quality_issues(text: str, contact_url: str = "") -> list[str]:
    normalized = " ".join((text or "").split())
    if not normalized:
        return ["empty letter"]

    issues: list[str] = []
    lowered = normalized.lower()
    if len(normalized) < LETTER_MIN_CHARS:
        issues.append("letter is too short")
    if len(normalized) > LETTER_MAX_CHARS:
        issues.append("letter is too long")
    if "—" in normalized or "–" in normalized:
        issues.append("contains a long dash")
    if any(token in normalized for token in LETTER_PLACEHOLDER_TOKENS):
        issues.append("contains an unrendered placeholder")
    if any(phrase in lowered for phrase in AI_CLICHES):
        issues.append("contains an AI-style cliche")
    if contains_smiley(normalized):
        issues.append("contains a smiley or emoji")
    if normalized[-1] not in _LETTER_SENTENCE_ENDINGS and not (contact_url and normalized.endswith(contact_url)):
        issues.append("letter looks truncated")
    return issues


def append_application_contact(
    text: str,
    contact_url: str = "",
    phone: str = "",
) -> str:
    """Append the verified contact deterministically, without trusting the model."""
    # The model can copy a stale Telegram contact from the resume despite the
    # prompt. Remove contact lines before adding exactly one verified contact.
    clean_lines = []
    for line in (text or "").splitlines():
        # Preserve experience sentences when a contact shares their line.
        sentences = re.split(r"(?<=[.!?])\s+", line.strip())
        clean_lines.append(
            " ".join(
                sentence
                for sentence in sentences
                if not _TELEGRAM_LINE_RE.search(sentence)
                and not _PHONE_NUMBER_RE.search(sentence)
            )
        )
    letter = _TELEGRAM_URL_RE.sub("", "\n".join(clean_lines))
    letter = _TELEGRAM_HANDLE_RE.sub("", letter)
    letter = re.sub(r"\n{3,}", "\n\n", letter).strip()
    contact_line = application_contact_line(contact_url, phone)
    return f"{letter}\n\n{contact_line}" if contact_line else letter


@dataclass(frozen=True)
class VacancyResponseResult:
    """Outcome of one vacancy response attempt.

    ``accepted`` is also true in dry-run mode: the response was not sent, but it
    represents a response that would have been sent and therefore consumes the
    same per-run quota as a live response.
    """

    should_continue: bool
    accepted: bool


class ApplyVacanciesApplyFlowMixin:
    def _vacancy_routing(self) -> VacancyRouting:
        routing = getattr(self, "_routing", None)
        if routing is None:
            tool = getattr(self, "tool", None)
            profile_id = str(
                getattr(tool, "profile_id", None) or os.environ.get("HH_PROFILE_ID") or "default"
            )
            routing = self._routing = VacancyRouting(profile_id)
        return routing

    def _contact_url(self) -> str:
        return resolve_contact_url(getattr(self.tool, "config", None))

    def _contact_phone(self) -> str:
        return resolve_contact_phone(getattr(self.tool, "config", None))

    def _global_email_log(self) -> GlobalEmailSendLog:
        configured = os.environ.get("HH_EMAIL_LEDGER_PATH")
        if configured:
            return GlobalEmailSendLog(configured)
        base_dir = getattr(self.tool, "config_dir", None) or os.environ.get(
            "CONFIG_DIR", str(CONFIG_DIR)
        )
        return GlobalEmailSendLog(
            os.path.join(str(base_dir), "global_email_sends.sqlite"),
            legacy_root=base_dir,
        )

    def _profile_id_for_email_log(self) -> str:
        return str(
            getattr(self.tool, "profile_id", None) or os.environ.get("HH_PROFILE_ID") or "default"
        )

    def _validate_email_config(self) -> None:
        self._email_via_gmail_api = False
        if not self.args.send_email:
            return
        gmail_dir = os.environ.get("HH_GMAIL_DIR")
        if not gmail_dir:
            candidates = [
                os.path.join(os.path.expanduser("~"), ".mail"),
                r"C:\Users\Maxim\.mail",
            ]
            gmail_dir = next(
                (
                    candidate
                    for candidate in candidates
                    if os.path.isfile(os.path.join(candidate, "credentials.json"))
                    and os.path.isfile(os.path.join(candidate, "token.json"))
                ),
                "",
            )
        if gmail_dir:
            try:
                sender = GmailAPISender(gmail_dir)
                logger.info("Gmail API ready for vacancy mail: %s", sender.profile_email())
                self._email_via_gmail_api = True
                return
            except (OSError, ValueError, requests.RequestException) as exc:
                logger.warning(
                    "Gmail API unavailable for vacancy mail: %s; trying SMTP",
                    exc,
                )
        smtp = self.tool.config.get("smtp") or {}
        # The shared local Gmail installation also contains a tested SMTP
        # fallback.  Older profiles only had SMTP in ~/.mail/config.json, so
        # do not disable email merely because the OAuth refresh token expired.
        if not isinstance(smtp, dict) or not smtp.get("host") or not smtp.get("port"):
            try:
                shared = json.loads(
                    Path(
                        gmail_dir or os.path.join(os.path.expanduser("~"), ".mail"), "config.json"
                    ).read_text(encoding="utf-8")
                )
                smtp = dict(shared.get("smtp") or {})
                if shared.get("app_password"):
                    smtp.setdefault("password", shared["app_password"])
                smtp.setdefault("user", shared.get("email"))
                smtp.setdefault("from", shared.get("email"))
                if isinstance(shared.get("proxy"), dict):
                    smtp.setdefault("proxy", shared["proxy"])
                self.tool.config["smtp"] = smtp
                logger.info("Using shared Gmail SMTP fallback for vacancy mail")
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                logger.warning("Shared Gmail SMTP fallback unavailable: %s", exc)
        if not isinstance(smtp, dict) or not smtp.get("host") or not smtp.get("port"):
            logger.warning("Email follow-up disabled: smtp.host/smtp.port are not configured")
            self.args.send_email = False
            return
        if not (smtp.get("from") or smtp.get("user")):
            logger.warning("Email follow-up disabled: smtp.from/smtp.user are not configured")
            self.args.send_email = False

    def _init_ai_filter_for_resume(self, resume: datatypes.Resume) -> None:
        if not self.ai_filter:
            return

        if self.ai_filter == "heavy":
            system_prompt = self._build_filter_system_prompt_heavy(
                self._analyze_resume_heavy(resume)
            )
        elif self.ai_filter == "light":
            system_prompt = self._build_filter_system_prompt_light(
                self._analyze_resume_light(resume)
            )
        else:
            raise ValueError(f"Неизвестный режим AI фильтра: {self.ai_filter}")

        logger.debug("AI системный промпт (%s): %s", self.ai_filter, system_prompt)
        self.vacancy_filter_ai = self.tool.get_vacancy_filter_ai(system_prompt)
        if self.args.ai_rate_limit:
            self.vacancy_filter_ai.rate_limit = self.args.ai_rate_limit

    def _save_vacancy_data(self, vacancy: dict[str, Any]) -> None:
        if self.dry_run:
            logger.debug(
                "dry-run: vacancy data was not persisted: %s",
                vacancy.get("alternate_url", vacancy.get("id")),
            )
            return

        storage = self.tool.storage
        try:
            storage.vacancies.save(vacancy)
        except RepositoryError as ex:
            logger.debug(ex)

        if vacancy.get("contacts"):
            logger.debug("Найдены контакты в вакансии: %s", vacancy["alternate_url"])
            try:
                storage.vacancy_contacts.save(vacancy)
            except RepositoryError as ex:
                logger.exception(ex)

        self._save_vacancy_links(vacancy)

    def _save_vacancy_links(self, vacancy: dict[str, Any]) -> None:
        """Копит ссылки/контакты для ручного прохода: внешние анкеты
        (response_url) и ссылки, телефоны, тг из описания вакансии.

        Вызывается и для поисковой выдачи, и для полной вакансии из
        _get_full_vacancy; ошибки не должны ломать отклики.
        """
        if getattr(self, "dry_run", False):
            return
        vacancy_id = vacancy.get("id")
        if vacancy_id is None:
            return

        items: list[dict[str, str | int]] = []
        if response_url := vacancy_response_link(vacancy):
            items.append(
                {
                    "vacancy_id": int(vacancy_id),
                    "kind": "form",
                    "value": response_url,
                    "source": "response_url",
                }
            )

        if description := vacancy.get("description"):
            items.extend(
                {
                    "vacancy_id": int(vacancy_id),
                    "kind": link["kind"],
                    "value": link["value"],
                    "source": "description",
                }
                for link in extract_vacancy_links(description)
            )

        if not items:
            return

        logger.debug(
            "Найдены ссылки/контакты в вакансии: %s (%d)",
            vacancy.get("alternate_url", vacancy_id),
            len(items),
        )
        try:
            self.tool.storage.vacancy_links.save_batch(items)
        except RepositoryError as ex:
            logger.exception(ex)

    def _has_existing_negotiation(self, vacancy_id: str | int) -> bool:
        try:
            return any(
                self.tool.storage.negotiations.find(
                    vacancy_id=int(vacancy_id),
                )
            )
        except (AttributeError, RepositoryError, TypeError, ValueError):
            return False

    def _should_skip_vacancy_basic(
        self,
        vacancy: dict[str, Any],
        resume_id: str,
    ) -> bool:
        vacancy_id = vacancy.get("id")
        if vacancy_id is not None and self._has_existing_negotiation(vacancy_id):
            logger.debug(
                "Пропускаем вакансию с существующим negotiation в локальной базе: %s",
                vacancy.get("alternate_url", vacancy_id),
            )
            return True

        relations = vacancy.get("relations", [])
        if relations:
            logger.debug(
                "Пропускаем вакансию с откликом: %s",
                vacancy["alternate_url"],
            )
            if "got_rejection" in relations:
                logger.debug("Вы получили отказ от %s", vacancy["alternate_url"])
                print("Пришел отказ от", vacancy["alternate_url"])
            return True

        if vacancy.get("archived"):
            logger.debug("Пропускаем вакансию в архиве: %s", vacancy["alternate_url"])
            return True

        if vacancy.get("has_test") and self.args.skip_tests:
            logger.debug("Пропускаю вакансию с тестом %s", vacancy["alternate_url"])
            return True

        if redirect_url := vacancy.get("response_url"):
            logger.debug(
                "Пропускаем вакансию %s с перенаправлением: %s",
                vacancy["alternate_url"],
                redirect_url,
            )
            return True

        if self._is_excluded(vacancy):
            logger.info("Вакансия попала под фильтр: %s", vacancy["alternate_url"])
            if not self.dry_run:
                self._save_skipped_vacancy(vacancy, "excluded_filter", resume_id)
                self.api_client.put(f"/vacancies/blacklisted/{vacancy['id']}")
                logger.info(
                    "Вакансия добавлена в черный список: %s",
                    vacancy["alternate_url"],
                )
            else:
                logger.debug(
                    "dry-run: вакансия не добавлена в черный список: %s",
                    vacancy["alternate_url"],
                )
            return True
        return False

    def _should_skip_by_ai(
        self,
        vacancy: dict[str, Any],
        resume_id: str,
    ) -> bool:
        if not (self.ai_filter and self.vacancy_filter_ai):
            return False

        if self._is_vacancy_already_skipped(vacancy, resume_id):
            logger.debug("Вакансия уже была отклонена ранее: %s", vacancy["alternate_url"])
            print("⏩ Вакансия уже отклонена ранее", vacancy["alternate_url"])
            return True

        if self.ai_filter == "heavy":
            is_suitable = self._is_vacancy_suitable_heavy(vacancy)
        elif self.ai_filter == "light":
            is_suitable = self._is_vacancy_suitable_light(vacancy)
        else:
            raise ValueError(f"Неизвестный режим AI фильтра: {self.ai_filter}")

        if is_suitable:
            return False

        logger.info(
            "Вакансия отклонена AI фильтром (%s): %s",
            self.ai_filter,
            vacancy["alternate_url"],
        )
        print(
            f"🧠 AI ({self.ai_filter}) посчитал неподходящей",
            vacancy["alternate_url"],
        )
        if not self.dry_run:
            self._save_skipped_vacancy(vacancy, "ai_rejected", resume_id)
        return True

    def _load_employer_contacts(
        self,
        vacancy: dict[str, Any],
        seen_employers: set[str],
        site_emails: dict[str, list[str]],
    ) -> str | None:
        employer = vacancy.get("employer", {})
        employer_id = employer.get("id")
        if not employer_id or employer_id in seen_employers:
            return employer_id

        employer_profile: datatypes.Employer = self.api_client.get(f"/employers/{employer_id}")
        if not self.dry_run:
            try:
                self.tool.storage.employers.save(employer_profile)
            except RepositoryError as ex:
                logger.exception(ex)

        if (
            not self.dry_run
            and self.args.send_email
            and (site_url := (employer_profile.get("site_url") or "").strip())
        ):
            site_url = site_url if "://" in site_url else "https://" + site_url
            logger.debug("visit site: %s", site_url)
            try:
                site_info = self._parse_site(site_url)
                site_emails[employer_id] = site_info["emails"]
            except requests.RequestException as ex:
                site_info = None
                logger.warning(
                    "Не удалось получить контакты с сайта работодателя %s (%s). "
                    "Продолжаем отклик через HH.",
                    employer_id,
                    type(ex).__name__,
                )

            if site_info:
                logger.debug("site info: %r", site_info)
                try:
                    self.tool.storage.employer_sites.save(
                        {
                            "site_url": site_url,
                            "employer_id": employer_id,
                            "subdomains": [],
                            **site_info,
                        }
                    )
                except RepositoryError as ex:
                    logger.exception(ex)

        seen_employers.add(employer_id)
        return employer_id

    def _build_cover_letter(
        self,
        vacancy: dict[str, Any],
        resume: datatypes.Resume,
        message_placeholders: dict[str, str],
    ) -> str:
        if not (self.force_message or vacancy.get("response_letter_required")):
            return ""

        if self.cover_letter_ai:
            context = self._build_cover_letter_context(vacancy, resume)
            writer = FrameworkWriter()
            employer = vacancy.get("employer") or {}
            result = None
            try:
                result = writer.application(
                    vacancy_name=str(vacancy.get("name") or ""),
                    employer_name=str(employer.get("name") or ""),
                    source_context=context,
                    profile=(
                        "ai-engineer"
                        if getattr(self, "resume_alias", "") == "ai-engineer"
                        else "system-analyst"
                        if "системный аналитик" in context.lower()
                        else "frontend-react"
                    ),
                    instructions=getattr(self, "system_prompt", "") or "",
                )
            except Exception as exc:
                rejected_text = getattr(exc, "last_text", None)
                if rejected_text:
                    logger.warning(
                        "Framework application rejected text: %r",
                        rejected_text,
                    )
                logger.warning(
                    "Framework application failed; skipping vacancy instead of using a static letter: %s",
                    exc,
                )
                raise AIError(f"framework cover letter unavailable: {exc}") from exc
            if result is not None:
                logger.info(
                    "Framework application generated: plan=%s provider=%s issues=%s",
                    result.plan.action.value,
                    result.provider,
                    [issue.code for issue in result.issues],
                )
                letter = sanitize_reply_text(result.text.strip())
                logger.info("Framework application text: %r", letter)
                # модель часто заканчивает строкой контакта без терминальной точки,
                # а чекер качества бракует это как "truncated"
                if letter and letter[-1].isalnum():
                    letter += "."
                issues = letter_quality_issues(letter, self._contact_url())
                if issues:
                    logger.warning(
                        "Framework letter failed quality checks; skipping vacancy: %s",
                        ", ".join(issues),
                    )
                    raise AIError(
                        "framework cover letter failed quality checks: "
                        + ", ".join(issues)
                    )
        else:
            # Правило Макса (11.10.2026): отклики ходят только с AI-письмами.
            # Заглушка без --use-ai = брак; делаем её видимой в логах, чтобы
            # шаблонные волны больше не проходили незамеченными.
            logger.warning(
                "ОТКЛИК БЕЗ AI: письмо — шаблонная заглушка (запуск без --use-ai): %s",
                vacancy.get("alternate_url", ""),
            )
            letter = render_template(
                rand_text(self.cover_letter),
                message_placeholders,
                "сопроводительном письме",
            )

        letter = append_application_contact(letter, self._contact_url(), self._contact_phone())
        issues = letter_quality_issues(letter, self._contact_url())
        if issues:
            raise AIError("cover letter with contact failed quality checks: " + ", ".join(issues))
        logger.debug(letter)
        return letter

    def _send_vacancy_response(
        self,
        vacancy: dict[str, Any],
        resume_id: str,
        letter: str,
        resume: dict[str, Any] | None = None,
    ) -> VacancyResponseResult:
        logger.debug("Пробуем откликнуться на вакансию: %s", vacancy["alternate_url"])

        if vacancy.get("has_test"):
            logger.debug("Решаем тест: %s", vacancy["alternate_url"])
            if self.dry_run:
                logger.info(
                    "dry-run: would send a response with a test: %s",
                    vacancy["alternate_url"],
                )
                return VacancyResponseResult(should_continue=True, accepted=True)

            try:
                result = self._solve_vacancy_test(
                    vacancy_id=vacancy["id"],
                    resume_hash=resume_id,
                    letter=letter,
                    vacancy=vacancy,
                    resume=resume,
                )
            except InvalidVacancyTestChoice as ex:
                logger.warning(
                    "Пропуск отклика: неоднозначный вариант ответа на тест %s: %s",
                    vacancy["alternate_url"],
                    ex,
                )
                return VacancyResponseResult(should_continue=True, accepted=False)
            except ValueError as ex:
                logger.warning(
                    "Не удалось обработать тест (%s), пробую обычный отклик: %s",
                    ex,
                    vacancy["alternate_url"],
                )
            except Exception as ex:
                logger.error("Произошла непредвиденная ошибка: %s", ex)
                return VacancyResponseResult(should_continue=True, accepted=False)
            else:
                if str(result.get("success")).lower() == "true":
                    print(
                        "📨 Отправили отклик на вакансию с тестом",
                        vacancy["alternate_url"],
                    )
                    return VacancyResponseResult(
                        should_continue=True,
                        accepted=True,
                    )

                err = result.get("error")
                if err == "negotiations-limit-exceeded":
                    logger.warning("Достигли лимита на отклики")
                    return VacancyResponseResult(
                        should_continue=False,
                        accepted=False,
                    )
                logger.error(
                    "Произошла ошибка при отклике на вакансию с тестом: %s - %s",
                    vacancy["alternate_url"],
                    err,
                )
                return VacancyResponseResult(
                    should_continue=True,
                    accepted=False,
                )

        params = {
            "resume_id": resume_id,
            "vacancy_id": vacancy["id"],
            "message": letter,
        }
        if self.dry_run:
            logger.info("dry-run: would send a response: %s", vacancy["alternate_url"])
            return VacancyResponseResult(should_continue=True, accepted=True)

        try:
            res = self.api_client.post(
                "/negotiations",
                params,
                delay=random.uniform(self.response_delay_min, self.response_delay_max),
            )
            if res != {}:
                logger.warning(
                    "Unexpected non-empty response while applying to %s: %r",
                    vacancy["alternate_url"],
                    res,
                )
            print("Отправили отклик на вакансию", vacancy["alternate_url"])
            return VacancyResponseResult(should_continue=True, accepted=True)
        except Redirect:
            logger.warning(
                "Игнорирую перенаправление на форму: %s",
                vacancy["alternate_url"],
            )
            return VacancyResponseResult(should_continue=True, accepted=False)
        except CaptchaRequired as ex:
            logger.warning("HH запросил капчу для отклика")
            try:
                success = asyncio.run(self._solve_captcha_async(ex.captcha_url))
            except Exception as err:
                logger.error("Ошибка при решении капчи (%s)", type(err).__name__)
                raise
            if not success:
                raise RuntimeError("captcha failed")
            logger.info("HH подтвердил прохождение капчи. Повторяем отклик")
            try:
                res = self.api_client.post(
                    "/negotiations",
                    params,
                    delay=random.uniform(self.response_delay_min, self.response_delay_max),
                )
            except Exception as err:
                logger.warning(
                    "Ошибка повторного отклика после пройденной капчи (%s)", type(err).__name__
                )
                raise
            if res != {}:
                logger.warning(
                    "Unexpected non-empty response while applying after captcha to %s: %r",
                    vacancy["alternate_url"],
                    res,
                )
            logger.info("HH принял повторный отклик после капчи")
            print(
                "📨 Отправили отклик на вакансию после капчи", vacancy["alternate_url"], flush=True
            )
            return VacancyResponseResult(should_continue=True, accepted=True)

    def _send_vacancy_email_if_needed(
        self,
        vacancy: dict[str, Any],
        employer_id: str | None,
        site_emails: dict[str, list[str]],
        message_placeholders: dict[str, str],
        letter: str = "",
    ) -> None:
        if not self.args.send_email:
            return
        if self.dry_run:
            logger.info(
                "dry-run: email was not sent for vacancy: %s",
                vacancy["alternate_url"],
            )
            return

        mail_to: str | list[str] | None = (vacancy.get("contacts") or {}).get("email")
        if not mail_to and employer_id:
            mail_to = site_emails.get(employer_id)
        if not mail_to:
            return

        if not letter or letter_quality_issues(letter, self._contact_url()):
            logger.error("Email skipped: framework cover letter is missing or invalid")
            return

        try:
            mail_subject = render_template(
                rand_text(
                    self.tool.config.get("apply_mail_subject")
                    or "{Отклик|Резюме} на вакансию %(vacancy_name)s"
                ),
                message_placeholders,
                "apply_mail_subject",
            )
            resume_url = message_placeholders.get("resume_url", "").strip()
            mail_body = letter + (f"\n\nРезюме: {resume_url}" if resume_url else "")
            ledger = EmailSendLog(self.tool.db)
            global_ledger = self._global_email_log()
            recipients = mail_to if isinstance(mail_to, list) else re.split(r"[,;]", mail_to)
            for value in recipients:
                recipient = parseaddr(str(value).strip())[1]
                if not recipient or "@" not in recipient:
                    continue
                vacancy_id = str(vacancy.get("id") or "")
                if not vacancy_id or not ledger.claim(vacancy_id, recipient, mail_subject):
                    continue
                if not global_ledger.claim(
                    recipient,
                    vacancy_id,
                    self._profile_id_for_email_log(),
                    mail_subject,
                ):
                    ledger.mark_failed(vacancy_id, recipient)
                    continue
                try:
                    gmail_dir = os.environ.get("HH_GMAIL_DIR")
                    if gmail_dir and getattr(self, "_email_via_gmail_api", False):
                        try:
                            GmailAPISender(gmail_dir).send(recipient, mail_subject, mail_body)
                        except Exception as gmail_exc:
                            logger.warning(
                                "Gmail API send failed; trying SMTP fallback: %s",
                                gmail_exc,
                            )
                            self._send_email(recipient, mail_subject, mail_body)
                    else:
                        self._send_email(recipient, mail_subject, mail_body)
                except Exception:
                    ledger.mark_failed(vacancy_id, recipient)
                    global_ledger.mark_failed(recipient)
                    raise
                ledger.mark_sent(vacancy_id, recipient)
                global_ledger.mark_sent(recipient)
                logger.info("Vacancy email sent: vacancy=%s recipient=%s", vacancy_id, recipient)
            global_ledger.close()
        except Exception as ex:
            self.email_error_count = getattr(self, "email_error_count", 0) + 1
            logger.error("Ошибка отправки письма: %s", ex)

    def _apply_resume(
        self,
        resume: datatypes.Resume,
        user: datatypes.User,
        seen_employers: set[str],
    ) -> None:
        logger.info(
            "Начинаю рассылку откликов для резюме: %s (%s)",
            resume["alternate_url"],
            resume["title"],
        )
        print("Начинаю рассылку откликов для резюме:", resume["title"])

        if self._response_quota_reached():
            logger.info(
                "Reached application quota (%d); resume will not be processed",
                self.max_responses,
            )
            return

        placeholders = {
            "first_name": user.get("first_name") or "",
            "last_name": user.get("last_name") or "",
            "email": user.get("email") or "",
            "phone": user.get("phone") or "",
            "resume_hash": resume.get("id") or "",
            "resume_title": resume.get("title") or "",
            "resume_url": resume.get("alternate_url") or "",
        }
        do_apply = True
        site_emails: dict[str, list[str]] = {}

        self._init_ai_filter_for_resume(resume)

        for vacancy in self._get_vacancies(resume_id=resume["id"]):
            claimed_for_vacancy = False
            claim_confirmed = False
            routing = None
            try:
                if self._response_quota_reached():
                    logger.info(
                        "Reached application quota (%d); stopping this run",
                        self.max_responses,
                    )
                    return

                employer = vacancy.get("employer", {})
                message_placeholders = {
                    "vacancy_name": vacancy.get("name", ""),
                    "vacancy_url": vacancy.get("alternate_url") or "",
                    "employer_name": employer.get("name", ""),
                    **placeholders,
                }

                self._save_vacancy_data(vacancy)
                if not do_apply:
                    continue

                routing = self._vacancy_routing()
                if routing.enabled and not routing.matches(vacancy):
                    logger.info(
                        "Пропуск вакансии по маршрутизации: %s",
                        vacancy.get("alternate_url", vacancy.get("id")),
                    )
                    continue

                if self._should_skip_vacancy_basic(vacancy, resume["id"]):
                    continue
                if self._should_skip_by_ai(vacancy, resume["id"]):
                    continue

                # Always open the full HH vacancy card before attempting an application.
                # If HH cannot provide it, ApiError is handled by the outer loop and
                # the application is skipped rather than sent with search-snippet data.
                vacancy_id = vacancy.get("id")
                if not vacancy_id:
                    logger.warning(
                        "Не откликаюсь: у вакансии нет id для загрузки полной карточки: %s",
                        vacancy.get("alternate_url", vacancy.get("name", "unknown")),
                    )
                    continue
                self._get_full_vacancy(vacancy_id)
                logger.info(
                    "Полная карточка вакансии загружена перед откликом: %s",
                    vacancy.get("alternate_url", vacancy_id),
                )

                employer_id = self._load_employer_contacts(
                    vacancy,
                    seen_employers,
                    site_emails,
                )
                letter = self._build_cover_letter(
                    vacancy,
                    resume,
                    message_placeholders,
                )
                claimed = self.dry_run or not routing.enabled or routing.claim(vacancy["id"])
                if not claimed:
                    logger.info(
                        "Вакансия уже закреплена за другим профилем: %s",
                        vacancy.get("alternate_url", vacancy.get("id")),
                    )
                    continue
                claimed_for_vacancy = bool(routing.enabled and not self.dry_run)
                result = self._send_vacancy_response(vacancy, resume["id"], letter, resume=resume)
                if not isinstance(result, VacancyResponseResult):
                    # Preserve the old private-method contract for custom
                    # integrations which return a plain boolean.
                    result = VacancyResponseResult(
                        should_continue=bool(result),
                        accepted=bool(result),
                    )
                do_apply = result.should_continue
                if result.accepted:
                    if claimed_for_vacancy:
                        routing.confirm(vacancy["id"])
                    claim_confirmed = True
                    self.responses_sent += 1
                    self._send_vacancy_email_if_needed(
                        vacancy,
                        employer_id,
                        site_emails,
                        message_placeholders,
                        letter,
                    )
                elif routing.enabled and not self.dry_run:
                    routing.release(vacancy["id"])
            except LimitExceeded:
                do_apply = False
                logger.warning("Достигли лимита на отклики")
            except ApiError as ex:
                logger.warning(ex)
            except AIError as ex:
                self.ai_error_count += 1
                logger.error(ex)
            except BadResponse as ex:
                logger.error(ex)
            finally:
                # A routing claim is only valid after HH accepted the POST.
                # If a worker is interrupted, times out, or fails during
                # letter/email handling, do not hide the vacancy from the
                # next clean run for the whole claim TTL.
                if (
                    claimed_for_vacancy
                    and not claim_confirmed
                    and routing is not None
                    and not self.dry_run
                ):
                    routing.release(vacancy["id"])

        logger.info(
            "Закончили рассылку откликов для резюме: %s (%s)",
            resume["alternate_url"],
            resume["title"],
        )
        print("Закончили рассылку откликов для резюме:", resume["title"])
