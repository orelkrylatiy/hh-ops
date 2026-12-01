from __future__ import annotations

import base64
import json
from email.message import Message
from urllib.error import HTTPError

from hh_applicant_tool.utils import opencode


def test_kimi_api_receives_image_and_returns_answer(tmp_path, monkeypatch) -> None:
    image_path = tmp_path / "sample.png"
    image_bytes = b"synthetic-png-image"
    image_path.write_bytes(image_bytes)
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps(
                {"choices": [{"message": {"content": "A red square."}}]}
            ).encode()

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["payload"] = json.loads(request.data)
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setenv("KIMI_API_KEY", "test-token")
    monkeypatch.setattr(opencode.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(
        opencode,
        "spawn_opencode",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("OpenCode should not run")),
    )

    provider_used: list[str] = []
    answer = opencode.run_opencode(
        "Describe the image.", files=[image_path], provider_sink=provider_used
    )

    assert answer == "A red square."
    assert provider_used == ["kimi-http"]
    assert captured["url"] == "https://api.moonshot.ai/v1/chat/completions"
    assert captured["payload"]["model"] == "kimi-k3.1-pro"
    assert captured["payload"]["reasoning_effort"] == "low"
    assert "thinking" not in captured["payload"]
    image_part = captured["payload"]["messages"][0]["content"][1]
    assert image_part["type"] == "image_url"
    assert image_part["image_url"]["url"].endswith(base64.b64encode(image_bytes).decode())


def test_kimi_api_retries_429_and_honors_retry_after(monkeypatch) -> None:
    calls = []
    delays = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps(
                {"choices": [{"message": {"content": "Recovered after retry."}}]}
            ).encode()

    def fake_urlopen(request, timeout):
        calls.append((request, timeout))
        if len(calls) == 1:
            headers = Message()
            headers["Retry-After"] = "2"
            raise HTTPError(request.full_url, 429, "Too Many Requests", headers, None)
        return FakeResponse()

    monkeypatch.setenv("KIMI_API_KEY", "test-token")
    monkeypatch.setattr(opencode.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(opencode.time, "sleep", delays.append)
    monkeypatch.setattr(opencode, "record_usage", lambda *_args, **_kwargs: None)

    assert opencode._run_kimi_api("Reply.") == "Recovered after retry."
    assert len(calls) == 2
    assert delays == [2.0]


def test_kimi_api_failure_falls_back_to_opencode(monkeypatch) -> None:
    monkeypatch.setattr(opencode, "_run_kimi_api", lambda *_args, **_kwargs: None)

    class FakeProcess:
        pid = 1
        returncode = 0

        def communicate(self, timeout):
            del timeout
            return (
                '{"type":"step_start","part":{}}\n'
                '{"type":"text","part":{"text":"OpenCode answer"}}\n'
                '{"type":"step_finish","part":{"reason":"stop"}}',
                "",
            )

    monkeypatch.setattr(opencode, "spawn_opencode", lambda *_args, **_kwargs: FakeProcess())

    provider_used: list[str] = []
    assert opencode.run_opencode("Reply.", provider_sink=provider_used) == "OpenCode answer"
    assert provider_used == ["opencode-cli"]


def test_opencode_captcha_preserves_cyrillic_phrase(tmp_path, monkeypatch) -> None:
    image_path = tmp_path / "captcha.png"
    metadata_path = tmp_path / "CURRENT.json"
    metadata_path.write_text(
        json.dumps({"image": str(image_path)}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        opencode,
        "run_opencode",
        lambda *args, **kwargs: "Текст на изображении: «автов ожидание»",
    )

    assert opencode.solve_captcha_with_opencode(metadata_path) == "автов ожидание"


def test_opencode_captcha_uses_61_sol(tmp_path, monkeypatch) -> None:
    image_path = tmp_path / "captcha.png"
    metadata_path = tmp_path / "CURRENT.json"
    metadata_path.write_text(
        json.dumps({"image": str(image_path)}),
        encoding="utf-8",
    )

    def fake_run(*args, **kwargs):
        assert kwargs["models"] == (opencode.OPENCODE_CAPTCHA_MODEL,)
        return "изъянов налущив"

    monkeypatch.setattr(opencode, "run_opencode", fake_run)

    assert opencode.solve_captcha_with_opencode(metadata_path) == "изъянов налущив"


def test_opencode_captcha_does_not_retry_same_model_on_timeout(tmp_path, monkeypatch) -> None:
    metadata = tmp_path / 'CURRENT.json'
    metadata.write_text(json.dumps({'image': str(tmp_path / 'image.png')}), encoding='utf-8')
    calls = []
    def fail(*args, **kwargs):
        calls.append(kwargs['models'])
        raise TimeoutError('probe timeout')
    monkeypatch.setattr(opencode, 'run_opencode', fail)
    assert opencode.solve_captcha_with_opencode(metadata) == ''
    assert calls == [(opencode.OPENCODE_CAPTCHA_MODEL,)]


def test_opencode_captcha_rejects_refusal_without_switching_model(tmp_path, monkeypatch) -> None:
    metadata = tmp_path / 'CURRENT.json'
    metadata.write_text(json.dumps({'image': str(tmp_path / 'image.png')}), encoding='utf-8')
    calls = []
    def refusal(*args, **kwargs):
        calls.append(kwargs['models'])
        return "Sorry, I can't help solve CAPTCHAs."
    monkeypatch.setattr(opencode, 'run_opencode', refusal)
    assert opencode.solve_captcha_with_opencode(metadata) == ''
    assert calls == [(opencode.OPENCODE_CAPTCHA_MODEL,)]
