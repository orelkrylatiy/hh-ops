PRAGMA foreign_keys = OFF;
-- На всякий случай выключаем проверки
BEGIN;
/* ===================== employers ===================== */
CREATE TABLE IF NOT EXISTS employers (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT,
    description TEXT,
    site_url TEXT,
    area_id INTEGER,
    area_name TEXT,
    alternate_url TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
/* ===================== contacts ===================== */
CREATE TABLE IF NOT EXISTS vacancy_contacts (
    id TEXT PRIMARY KEY DEFAULT (lower(hex(randomblob(16)))) NOT NULL,
    vacancy_id INTEGER NOT NULL,
    -- Все это избыточные поля
    vacancy_alternate_url TEXT,
    vacancy_name TEXT,
    vacancy_area_id INTEGER,
    vacancy_area_name TEXT,
    vacancy_salary_from INTEGER,
    vacancy_salary_to INTEGER,
    vacancy_currency VARCHAR(3),
    vacancy_gross BOOLEAN,
    --
    employer_id INTEGER,
    employer_name TEXT,
    --
    name TEXT,
    email TEXT,
    phone_numbers TEXT NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (vacancy_id, email)
);
/* ===================== vacancy_links ===================== */
-- Ссылки/контакты из описания вакансии и внешние анкеты (response_url).
-- Нужны для ручного прохода: анкеты, телеграмы, HR-контакты из текста.
CREATE TABLE IF NOT EXISTS vacancy_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vacancy_id INTEGER NOT NULL,
    -- form | telegram | email | phone | external
    kind TEXT NOT NULL DEFAULT 'external',
    value TEXT NOT NULL,
    -- description | response_url | adv_response_url
    source TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (vacancy_id, value)
);
/* ===================== vacancies ===================== */
CREATE TABLE IF NOT EXISTS vacancies (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    employer_id INTEGER,
    area_id INTEGER,
    area_name TEXT,
    salary_from INTEGER,
    salary_to INTEGER,
    currency VARCHAR(3),
    gross BOOLEAN,
    published_at DATETIME,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    remote BOOLEAN,
    experience TEXT,
    professional_roles TEXT,
    alternate_url TEXT
);
/* ===================== negotiations ===================== */
CREATE TABLE IF NOT EXISTS negotiations (
    id INTEGER PRIMARY KEY,
    state TEXT NOT NULL,
    vacancy_id INTEGER NOT NULL,
    employer_id INTEGER,
    -- Может обнулиться при блокировке раб-о-тодателя
    chat_id INTEGER NOT NULL,
    resume_id TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
/* Aggregate observed state changes only. No negotiation IDs or messages. */
CREATE TABLE IF NOT EXISTS negotiation_status_counts (
    day TEXT NOT NULL,
    state TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, state)
);
CREATE TRIGGER IF NOT EXISTS trg_negotiation_status_counts
AFTER UPDATE OF state ON negotiations
WHEN OLD.state IS NOT NEW.state
BEGIN
    INSERT INTO negotiation_status_counts(day, state, count)
    VALUES (
        date('now'),
        CASE
            WHEN NEW.state = 'rejection' THEN 'discard'
            WHEN NEW.state = 'phone_interview' THEN 'interview'
            WHEN NEW.state IN ('response', 'invitation', 'interview', 'hired', 'discard') THEN NEW.state
            ELSE 'other'
        END,
        1
    )
    ON CONFLICT(day, state) DO UPDATE SET count = count + 1;
END;
/* ===================== settings ===================== */
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
/* ===================== resumes ===================== */
CREATE TABLE IF NOT EXISTS resumes (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    url TEXT,
    alternate_url TEXT,
    status_id TEXT,
    status_name TEXT,
    can_publish_or_update BOOLEAN,
    total_views INTEGER DEFAULT 0,
    new_views INTEGER DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
/* ===================== ИНДЕКСЫ ДЛЯ СТАТИСТИКИ ===================== */
-- Чтобы выборка для отправки на сервер по updated_at не тормозила
CREATE INDEX IF NOT EXISTS idx_vac_upd ON vacancies(updated_at);
CREATE INDEX IF NOT EXISTS idx_emp_upd ON employers(updated_at);
CREATE INDEX IF NOT EXISTS idx_neg_upd ON negotiations(updated_at);
/* ===================== ТРИГГЕРЫ (Всегда обновляют дату) ===================== */
-- Убрал условие WHEN. Теперь при любом UPDATE дата актуализируется принудительно.
CREATE TRIGGER IF NOT EXISTS trg_resumes_updated
AFTER
UPDATE ON resumes BEGIN
UPDATE resumes
SET updated_at = CURRENT_TIMESTAMP
WHERE id = OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS trg_employers_updated
AFTER
UPDATE ON employers BEGIN
UPDATE employers
SET updated_at = CURRENT_TIMESTAMP
WHERE id = OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS trg_vacancy_contacts_updated
AFTER
UPDATE ON vacancy_contacts BEGIN
UPDATE vacancy_contacts
SET updated_at = CURRENT_TIMESTAMP
WHERE id = OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS trg_vacancies_updated
AFTER
UPDATE ON vacancies BEGIN
UPDATE vacancies
SET updated_at = CURRENT_TIMESTAMP
WHERE id = OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS trg_negotiations_updated
AFTER
UPDATE ON negotiations BEGIN
UPDATE negotiations
SET updated_at = CURRENT_TIMESTAMP
WHERE id = OLD.id;
END;
/* ===================== employer_sites ===================== */
CREATE TABLE IF NOT EXISTS employer_sites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employer_id INTEGER NOT NULL,
    site_url TEXT NOT NULL,
    ip_address TEXT,
    title TEXT,
    description TEXT,
    generator TEXT,
    server_name TEXT,
    powered_by TEXT,
    emails TEXT,
    subdomains TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    -- Уникальность пары: один работодатель — один конкретный сайт
    UNIQUE (employer_id, site_url)
);

/* ===================== skipped_vacancies ===================== */
CREATE TABLE IF NOT EXISTS skipped_vacancies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    resume_id TEXT NOT NULL DEFAULT '',
    vacancy_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    alternate_url TEXT,
    name TEXT,
    employer_name TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (resume_id, vacancy_id)
);
/* ===================== manual chat queue ===================== */
CREATE TABLE IF NOT EXISTS manual_chat_queue (
    chat_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    message_text TEXT NOT NULL,
    vacancy_name TEXT,
    employer_name TEXT,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (chat_id, message_id)
);

/* ===================== ИНДЕКСЫ ===================== */
CREATE INDEX IF NOT EXISTS idx_emp_site_upd ON employer_sites(updated_at);
CREATE INDEX IF NOT EXISTS idx_vacancy_links_vacancy ON vacancy_links(vacancy_id);
CREATE INDEX IF NOT EXISTS idx_skipped_vac_resume ON skipped_vacancies(resume_id, vacancy_id);
CREATE INDEX IF NOT EXISTS idx_manual_chat_queue_status ON manual_chat_queue(status, updated_at);

/* ===================== ТРИГГЕРЫ ===================== */
CREATE TRIGGER IF NOT EXISTS trg_employer_sites_updated
AFTER UPDATE ON employer_sites
BEGIN
    UPDATE employer_sites
    SET updated_at = CURRENT_TIMESTAMP
    WHERE id = OLD.id;
END;
COMMIT;
