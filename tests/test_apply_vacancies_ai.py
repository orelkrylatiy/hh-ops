from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hh_applicant_tool.operations.apply_vacancies import Operation


@pytest.mark.parametrize("experience", [None, [], [None, "malformed"]])
def test_resume_analysis_tolerates_missing_or_malformed_experience(
    monkeypatch,
    experience,
) -> None:
    monkeypatch.setattr(
        "hh_applicant_tool.operations._apply_vacancies_ai.load_resume_context",
        lambda **_kwargs: "",
    )
    operation = Operation()
    operation.tool = SimpleNamespace(config={}, profile_id="default")
    operation.resume_alias = None
    operation._resume_analysis_cache = {}
    operation._get_full_resume = Mock(
        return_value={
            "id": "resume-1",
            "title": "Backend developer",
            "skills": "Python",
            "experience": experience,
        }
    )

    result = operation._analyze_resume_heavy({"id": "resume-1"})

    assert "Должность: Backend developer" in result
    assert "Python" in result
    assert "ОПЫТ РАБОТЫ" not in result
