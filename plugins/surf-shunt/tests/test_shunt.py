import dataclasses
import io
import json
import sys
import urllib.error
from email.message import Message
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import shunt  # noqa: E402

SETTINGS = shunt.Settings(
    base_url="https://proxy.example", api_key="key", model="gpt-oss-120b", timeout=5, max_input_tokens=1000
)


class FakeResponse(io.BytesIO):
    def __init__(self, payload: dict, model_group: str | None = "gpt-oss-120b"):
        super().__init__(json.dumps(payload).encode())
        self.headers = Message()
        if model_group:
            self.headers["x-litellm-model-group"] = model_group


def answer(content: str) -> dict:
    return {"choices": [{"message": {"content": content}}]}


@pytest.fixture
def fake_proxy(monkeypatch):
    calls = []

    def install(response=None, error=None):
        def urlopen(request, timeout):
            calls.append(json.loads(request.data))
            if error:
                raise error
            return response

        monkeypatch.setattr(shunt.urllib.request, "urlopen", urlopen)
        return calls

    return install


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param("```python\nx = 1\n```", "x = 1", id="fenced-with-language"),
        pytest.param("```\nx = 1\ny = 2\n```\n", "x = 1\ny = 2", id="fenced-trailing-newline"),
        pytest.param("x = 1", "x = 1", id="unfenced"),
        pytest.param('doc = """\n```\nexample\n```\n"""', 'doc = """\n```\nexample\n```\n"""', id="inner-fences-kept"),
    ],
)
def test_strip_fences(raw: str, expected: str):
    assert shunt.strip_fences(raw) == expected


MODEL_OVERRIDES = ("SURF_SHUNT_READ_MODEL", "SURF_SHUNT_WRITE_MODEL")
REQUEST_OPTIONS = ("SURF_SHUNT_THINKING", "SURF_SHUNT_TEMPERATURE")
ENV_NAMES = [
    "SURF_SHUNT_MODEL", *MODEL_OVERRIDES, "SURF_SHUNT_BASE_URL",
    "SURF_SHUNT_API_KEY", *REQUEST_OPTIONS, "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
    "LITELLM_PROXY_URL", "LITELLM_BASE_URL", "LITELLM_API_KEY", "LITELLM_API_KEY_OPENCODE",
]


@pytest.fixture
def clean_env(monkeypatch):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)

    def apply(env: dict):
        for name, value in env.items():
            monkeypatch.setenv(name, value)

    return apply


PROXY = {"ANTHROPIC_BASE_URL": "https://proxy", "ANTHROPIC_AUTH_TOKEN": "token"}


@pytest.mark.parametrize(
    ("env", "role", "expected_model"),
    [
        pytest.param({}, "READ", "gpt-oss-120b", id="default"),
        pytest.param({"SURF_SHUNT_MODEL": "DeepSeek-V4.1-Flash"}, "WRITE", "DeepSeek-V4.1-Flash", id="shared"),
        pytest.param({"SURF_SHUNT_MODEL": "a", "SURF_SHUNT_READ_MODEL": "b"}, "READ", "b", id="role-override"),
    ],
)
def test_load_settings_model(clean_env, env, role, expected_model):
    clean_env({**PROXY, **env})
    assert shunt.load_settings(role).model == expected_model


@pytest.mark.parametrize(
    ("env", "role", "expected_limit"),
    [
        pytest.param({}, "READ", 98_304, id="default-model-gpt-oss"),
        pytest.param({"SURF_SHUNT_MODEL": "Qwen3.8-27B-FP8"}, "READ", 196_608, id="qwen"),
        pytest.param({"SURF_SHUNT_MODEL": "unknown-model"}, "READ", 98_304, id="unlisted-model"),
        pytest.param(
            {"SURF_SHUNT_MODEL": "gpt-oss-120b", "SURF_SHUNT_WRITE_MODEL": "Qwen3.8-27B-FP8"}, "WRITE", 196_608,
            id="follows-role-model",
        ),
        pytest.param(
            {"SURF_SHUNT_MODEL": "gpt-oss-120b", "SURF_SHUNT_MAX_INPUT_TOKENS": "5000"}, "READ", 5000,
            id="env-override",
        ),
    ],
)
def test_load_settings_max_input_tokens(clean_env, env, role, expected_limit):
    clean_env({**PROXY, **env})
    assert shunt.load_settings(role).max_input_tokens == expected_limit


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        pytest.param({}, None, id="unset"),
        pytest.param({"SURF_SHUNT_THINKING": "off"}, False, id="off"),
        pytest.param({"SURF_SHUNT_THINKING": "on"}, True, id="on"),
        pytest.param({"SURF_SHUNT_THINKING": " ON "}, True, id="case-and-whitespace-insensitive"),
        pytest.param({"SURF_SHUNT_THINKING": ""}, None, id="empty-is-unset"),
    ],
)
def test_load_settings_thinking(clean_env, env, expected):
    clean_env({**PROXY, **env})
    assert shunt.load_settings("READ").thinking is expected


@pytest.mark.parametrize("value", [pytest.param("false", id="false"), pytest.param("0", id="zero"), pytest.param("of", id="typo")])
def test_load_settings_rejects_unknown_thinking_value(clean_env, value):
    clean_env({**PROXY, "SURF_SHUNT_THINKING": value})
    with pytest.raises(shunt.ShuntError, match="SURF_SHUNT_THINKING"):
        shunt.load_settings("READ")


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        pytest.param({}, None, id="unset"),
        pytest.param({"SURF_SHUNT_TEMPERATURE": " "}, None, id="blank-is-unset"),
        pytest.param({"SURF_SHUNT_TEMPERATURE": "0"}, 0.0, id="zero"),
        pytest.param({"SURF_SHUNT_TEMPERATURE": " 0.2 "}, 0.2, id="trimmed-decimal"),
    ],
)
def test_load_settings_temperature(clean_env, env, expected):
    clean_env({**PROXY, **env})
    assert shunt.load_settings("READ").temperature == expected


@pytest.mark.parametrize("value", ["no", "nan", "inf", "1e999", "-0.2"])
def test_load_settings_rejects_invalid_temperature(clean_env, value):
    clean_env({**PROXY, "SURF_SHUNT_TEMPERATURE": value})
    with pytest.raises(shunt.ShuntError, match="SURF_SHUNT_TEMPERATURE"):
        shunt.load_settings("READ")


@pytest.mark.parametrize(
    ("env", "options"),
    [
        pytest.param({}, {}, id="default"),
        pytest.param({"SURF_SHUNT_TEMPERATURE": "0"}, {"temperature": 0.0}, id="temperature-only"),
        pytest.param(
            {"SURF_SHUNT_THINKING": "on"}, {"chat_template_kwargs": {"enable_thinking": True}}, id="thinking-only"
        ),
        pytest.param(
            {"SURF_SHUNT_THINKING": "off", "SURF_SHUNT_TEMPERATURE": "0.2"},
            {"chat_template_kwargs": {"enable_thinking": False}, "temperature": 0.2},
            id="explicit-off-and-temperature",
        ),
    ],
)
def test_chat_sends_only_configured_options(clean_env, fake_proxy, env, options):
    clean_env({**PROXY, "SURF_SHUNT_MODEL": "my-worker", **env})
    calls = fake_proxy(FakeResponse(answer("- ok"), model_group="my-worker"))
    shunt.chat(shunt.load_settings("READ"), "system", "user")
    assert calls == [{
        "model": "my-worker",
        "messages": [{"role": "system", "content": "system"}, {"role": "user", "content": "user"}],
        "disable_fallbacks": True,
        **options,
    }]


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        pytest.param(PROXY, ("https://proxy", "token"), id="claude-code-proxy"),
        pytest.param(
            {"ANTHROPIC_BASE_URL": "https://proxy", "ANTHROPIC_API_KEY": "key"}, ("https://proxy", "key"),
            id="claude-code-proxy-api-key",
        ),
        pytest.param(
            {**PROXY, "SURF_SHUNT_BASE_URL": "https://surf", "SURF_SHUNT_API_KEY": "surf"}, ("https://surf", "surf"),
            id="surf-wins",
        ),
        pytest.param(
            {"LITELLM_PROXY_URL": "https://llms.example", "LITELLM_API_KEY": "litellm-key"},
            ("https://llms.example", "litellm-key"),
            id="opencode-litellm-proxy-url",
        ),
        pytest.param(
            {"LITELLM_BASE_URL": "https://llms.example", "LITELLM_API_KEY_OPENCODE": "k2"},
            ("https://llms.example", "k2"),
            id="opencode-litellm-base-url-and-alt-key",
        ),
        pytest.param(
            {**PROXY, "LITELLM_PROXY_URL": "https://llms.example", "LITELLM_API_KEY": "litellm-key"},
            ("https://proxy", "token"),
            id="anthropic-pair-wins-over-litellm",
        ),
    ],
)
def test_load_settings_endpoint(clean_env, env, expected):
    clean_env(env)
    settings = shunt.load_settings("READ")
    assert (settings.base_url, settings.api_key) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        pytest.param("https://proxy", "https://proxy", id="plain"),
        pytest.param("https://proxy/", "https://proxy", id="trailing-slash"),
        pytest.param("https://proxy/v1", "https://proxy", id="trailing-v1-stripped"),
        pytest.param("https://proxy/v1/", "https://proxy", id="trailing-v1-slash-stripped"),
        pytest.param("https://proxy/api/v1", "https://proxy/api", id="only-final-v1-stripped"),
    ],
)
def test_normalize_base_url(url, expected):
    assert shunt._normalize_base_url(url) == expected


def test_chat_endpoint_url(fake_proxy, monkeypatch):
    urls = []

    def install(response=None, error=None):
        def urlopen(request, timeout):
            urls.append(request.full_url)
            return response

        monkeypatch.setattr(shunt.urllib.request, "urlopen", urlopen)

    install(FakeResponse(answer("- ok")))
    shunt.chat(dataclasses.replace(SETTINGS, base_url="https://proxy.example/v1/"), "system", "user")
    assert urls == ["https://proxy.example/v1/chat/completions"]


@pytest.mark.parametrize(
    "env",
    [
        pytest.param({}, id="nothing"),
        pytest.param({"ANTHROPIC_API_KEY": "real-anthropic-key"}, id="anthropic-key-without-proxy"),
        pytest.param({**PROXY, "SURF_SHUNT_BASE_URL": "https://surf"}, id="surf-url-without-surf-key"),
        pytest.param({**PROXY, "SURF_SHUNT_API_KEY": "surf"}, id="surf-key-without-surf-url"),
        pytest.param({"LITELLM_PROXY_URL": "https://llms.example"}, id="litellm-url-without-key"),
        pytest.param({"LITELLM_API_KEY": "k"}, id="litellm-key-without-url"),
    ],
)
def test_load_settings_never_mixes_hosts_and_keys(clean_env, env):
    clean_env(env)
    with pytest.raises(shunt.ShuntError):
        shunt.load_settings("READ")


def test_chat_sends_request_without_fallbacks(fake_proxy):
    calls = fake_proxy(FakeResponse(answer("  - ok  ")))
    assert shunt.chat(SETTINGS, "system", "user") == "- ok"
    assert calls[0]["model"] == "gpt-oss-120b"
    assert calls[0]["disable_fallbacks"] is True


@pytest.mark.parametrize(
    ("response", "error", "message"),
    [
        pytest.param(FakeResponse(answer("hi"), model_group="claude-opus-5-5"), None, "answered with", id="rerouted"),
        pytest.param(FakeResponse(answer("")), None, "no answer", id="empty"),
        pytest.param(FakeResponse({"choices": []}), None, "no answer", id="no-choices"),
        pytest.param(
            None,
            urllib.error.HTTPError(
                "u", 500, "err", Message(), io.BytesIO(b'{"error": {"message": "Service Unavailable"}}')
            ),
            "HTTP 500: Service Unavailable",
            id="http-error",
        ),
        pytest.param(None, urllib.error.URLError("timed out"), "timed out", id="unreachable"),
        pytest.param(None, TimeoutError("read timed out"), "read timed out", id="read-timeout"),
    ],
)
def test_chat_failures(fake_proxy, response, error, message):
    fake_proxy(response, error)
    with pytest.raises(shunt.ShuntError, match=message):
        shunt.chat(SETTINGS, "system", "user")


def test_chat_strips_think_blocks(fake_proxy):
    fake_proxy(FakeResponse(answer("<think>hmm</think>\n- answer")))
    assert shunt.chat(SETTINGS, "system", "user") == "- answer"


def test_chat_refuses_oversized_request(fake_proxy):
    calls = fake_proxy(FakeResponse(answer("x")))
    with pytest.raises(shunt.ShuntError, match="over the 1000 limit"):
        shunt.chat(SETTINGS, "system", "1" * 5000)
    assert calls == []


@pytest.mark.parametrize(
    ("text", "low", "high"),
    [
        pytest.param("hello world", 2, 2, id="words-with-leading-space"),
        pytest.param("2026", 4, 4, id="digits-one-each"),
        pytest.param("def handler(event):\n    return None\n", 8, 14, id="python"),
        pytest.param("sha256:" + "a3f9" * 16, 30, 70, id="hash-is-expensive"),
        pytest.param("", 0, 0, id="empty"),
    ],
)
def test_estimate_tokens(text: str, low: int, high: int):
    assert low <= shunt.estimate_tokens(text) <= high


def test_estimate_counts_hashes_far_above_chars_over_four():
    lockfile_line = 'hash = "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"\n' * 100
    assert shunt.estimate_tokens(lockfile_line) > 1.8 * len(lockfile_line) / 4


def test_chat_http_error_reports_request_size(fake_proxy):
    error = urllib.error.HTTPError("u", 422, "err", Message(), io.BytesIO(b'{"error": {"message": "Error in response object"}}'))
    calls = fake_proxy(None, error)
    with pytest.raises(shunt.ShuntError, match=r"HTTP 422: Error in response object \[request ~\d+ tokens"):
        shunt.chat(SETTINGS, "system", "user")
    assert len(calls) == 1


def test_oversized_message_suggests_splitting(fake_proxy):
    calls = fake_proxy(FakeResponse(answer("x")))
    with pytest.raises(shunt.ShuntError, match="split -l 1500"):
        shunt.chat(SETTINGS, "system", "1" * 5000)
    assert calls == []


def test_wrap_files(tmp_path: Path):
    path = tmp_path / "a.py"
    path.write_text("x = 1")
    assert shunt.wrap_files([str(path)]) == f'<file path="{path}">\nx = 1\n</file>\n\n'


def test_wrap_files_rejects_missing(tmp_path: Path):
    with pytest.raises(shunt.ShuntError, match="not found"):
        shunt.wrap_files([str(tmp_path / "nope.py")])


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("SURF_SHUNT_BASE_URL", "https://proxy.example")
    monkeypatch.setenv("SURF_SHUNT_API_KEY", "key")
    monkeypatch.setenv("SURF_SHUNT_MODEL", "gpt-oss-120b")
    for name in (*MODEL_OVERRIDES, *REQUEST_OPTIONS):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("anchor", "location"),
    [
        ({"file": 1, "symbol": "Service.handler"}, "service.py:2"),
        ({"file": 1, "symbol": "handler"}, "service.py:5"),
        ({"file": 1, "symbol": "handler", "definition": "def other():"}, None),
        ({"file": 1, "symbol": "handler", "line": "setting = load()"}, "service.py:6"),
        ({"file": 1, "line": "setting = load()"}, None),
        ({"file": 1, "line": "setting=load()"}, None),
        ({"file": 1, "symbol": "missing"}, None),
        ({"file": 1, "symbol": "repeat", "definition": "def repeat(): ..."}, None),
        ({"file": 2, "line": "setting = load()"}, "notes.txt:2"),
        ({"file": 2, "symbol": "handler"}, None),
        ({"file": 3, "symbol": "handler"}, None),
        ({"file": True, "symbol": "handler"}, None),
        ({"file": 1, "line": ["setting = load()"]}, None),
    ],
)
def test_resolve_citations(anchor, location):
    files = [
        (
            "service.py",
            "class Service:\n"
            "    async def handler(self):\n"
            "        setting = load()\n"
            "\n"
            "def handler():\n"
            "    setting = load()\n"
            "def repeat(): ...\n"
            "def repeat(): ...\n",
        ),
        ("notes.txt", "Setup\nsetting = load()\n"),
    ]
    expected = f"`{location}` [verified citation]" if location else "[unverified citation]"
    assert shunt.resolve_citations(f"- <cite>{json.dumps(anchor)}</cite> here", files) == f"- {expected} here"


def test_resolve_citations_flags_model_written_locations():
    files = [("src/app.py", "def run(): ...\n"), ("Makefile", "all:\n")]
    answer = (
        '- `app.py:99`, ./src/app.py:1, Makefile:5, `app.py#L99`, [verified citation]. '
        'Compare 127.0.0.1:8080 and https://example.org:8443/app.py:99 with <cite>{"file":1,"symbol":"run"}</cite>.'
    )
    assert shunt.resolve_citations(answer, files) == (
        "- [unverified citation], [unverified citation], [unverified citation], [unverified citation], "
        "[unverified citation]. Compare 127.0.0.1:8080 and https://example.org:8443/app.py:99 with "
        "`src/app.py:1` [verified citation]."
    )


def test_resolve_citations_preserves_other_path_like_values():
    files = [("src/app.py", "def run(): ...\n"), ("registry.example", "host configuration\n")]
    answer = (
        "- Images: `registry.example/team/app.py:123` and registry.example:5000/team/app.py:123. "
        "Compare `other/src/app.py:1` and other.py:20-25."
    )
    assert shunt.resolve_citations(answer, files) == answer


def test_resolve_citations_preserves_literal_tags_in_excerpt():
    line = r'<p data-path="C:\docs"><cite>Example</cite></p>'
    files = [("manual.html", f"<html>\n{line}\n</html>\n")]
    citation = json.dumps({"file": 1, "line": line})
    answer = f"- Evidence: <cite>{citation}</cite>. <cite>malformed</cite>"
    assert shunt.resolve_citations(answer, files) == (
        "- Evidence: `manual.html:2` [verified citation]. [unverified citation]"
    )


@pytest.mark.parametrize(
    ("symbol", "definition", "expected"),
    [
        ("run", "def run(): ...", "`app.py:3` [verified citation]"),
        ("other", "def run(): ...", "[unverified citation]"),
        ("run", "def run():", "[unverified citation]"),
        ("run", "", "[unverified citation]"),
        ("repeat", "def repeat(): ...", "[unverified citation]"),
        ("Primary.load", "def load(self): ...", "[unverified citation]"),
        ("load", "def load(self): ...", "[unverified citation]"),
    ],
)
def test_resolve_citations_falls_back_when_python_cannot_parse(symbol, definition, expected):
    # An incomplete file exercises the same fallback on every supported interpreter.
    files = [("app.py", (
        "def repeat(): ...\ndef repeat(): ...\ndef run(): ...\n"
        "class Backup:\n    def load(self): ...\n"
        "class Primary:\n    def load(self, path): ...\n"
        "def unfinished(\n"
    ))]
    citation = json.dumps({"file": 1, "symbol": symbol, "definition": definition})
    assert shunt.resolve_citations(f"<cite>{citation}</cite>", files) == expected


def test_bulk_read_cli(configured, fake_proxy, monkeypatch, tmp_path: Path, capsys):
    source = tmp_path / "service.py"
    source.write_text("# Service\n\ndef handler(): ...\n")
    calls = fake_proxy(FakeResponse(answer(
        '- `handler` <cite>{"file":1,"symbol":"handler","definition":"def handler(): ..."}</cite>: '
        'does nothing; also see `service.py:99`.'
    )))
    respond = shunt.urllib.request.urlopen

    def edit_before_reply(request, timeout):
        source.write_text("def handler(): ...\n")
        return respond(request, timeout)

    monkeypatch.setattr(shunt.urllib.request, "urlopen", edit_before_reply)

    shunt.main(["bulk-read", "--question", "What is here?", "--paths", str(source)])

    user_message = calls[0]["messages"][1]["content"]
    assert f'<file id="1" path="{source}">\n# Service\n\ndef handler(): ...\n' in user_message
    assert user_message.endswith("Question: What is here?\n")
    assert capsys.readouterr().out == (
        f"- `handler` `{source}:3` [verified citation]: does nothing; also see [unverified citation].\n"
    )


def test_bulk_read_cli_preserves_think_tags_in_citations(configured, fake_proxy, tmp_path: Path, capsys):
    source = tmp_path / "manual.html"
    line = "<p><think>literal source text</think></p>"
    source.write_text(f"<html>\n{line}\n</html>\n")
    citation = json.dumps({"file": 1, "line": line})
    fake_proxy(FakeResponse(answer(
        f"<think>Consider <cite>{citation}</cite> first.</think>\n"
        f"- Evidence: <cite>{citation}</cite>. <think>Double-check the line.</think>"
    )))

    shunt.main(["bulk-read", "--question", "Where is the paragraph?", "--paths", str(source)])

    assert capsys.readouterr().out == f"- Evidence: `{source}:2` [verified citation].\n"


def test_code_write_cli_writes_target(configured, fake_proxy, tmp_path: Path):
    reference = tmp_path / "test_ref.py"
    reference.write_text("def test_ref(): ...")
    target = tmp_path / "out" / "test_new.py"
    fake_proxy(FakeResponse(answer("```python\ndef test_new(): ...\n```")))

    shunt.main(["code-write", "--spec", "tests", "--reference", str(reference), "--target", str(target)])

    assert target.read_text() == "def test_new(): ...\n"


def test_code_write_cli_keeps_existing_target(configured, fake_proxy, tmp_path: Path, capsys):
    reference = tmp_path / "ref.py"
    reference.write_text("x = 1")
    target = tmp_path / "existing.py"
    target.write_text("keep me")
    calls = fake_proxy(FakeResponse(answer("y = 2")))

    with pytest.raises(SystemExit) as exit_info:
        shunt.main(["code-write", "--spec", "s", "--reference", str(reference), "--target", str(target)])

    assert exit_info.value.code == 1
    assert "--force" in capsys.readouterr().err
    assert target.read_text() == "keep me"
    assert calls == []
