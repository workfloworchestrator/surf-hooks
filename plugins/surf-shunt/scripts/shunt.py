#!/usr/bin/env python3
"""
surf-shunt: delegate I/O-heavy work to an on-prem model behind an OpenAI-compatible (LiteLLM) proxy.

  shunt.py bulk-read  --question "..." --paths a.py b.py
  shunt.py code-write --spec "..." --reference ref.py [--target out.py] [--force]

Every call is one-shot: the files go to the worker model, only its answer comes
back. The answer goes to stdout, a one-line usage note to stderr.

Configuration (environment):
  SURF_SHUNT_MODEL              model for both roles (default: gpt-oss-120b)
  SURF_SHUNT_READ_MODEL         override for bulk-read
  SURF_SHUNT_WRITE_MODEL        override for code-write
  SURF_SHUNT_BASE_URL           proxy URL  } set both, or neither to reuse the harness's
  SURF_SHUNT_API_KEY            proxy key  } ANTHROPIC_* pair (Claude Code) or LITELLM_* pair (OpenCode)
  SURF_SHUNT_TIMEOUT            seconds per call (default: 300)
  SURF_SHUNT_THINKING           on | off: opt in to the chat-template enable_thinking flag
  SURF_SHUNT_TEMPERATURE        opt in to a sampling temperature (a finite non-negative number)
  SURF_SHUNT_MAX_INPUT_TOKENS   refuse requests estimated above this
                                (default: 3/4 of the model's window in MODEL_CONTEXT_TOKENS)
"""

import argparse
import ast
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from math import ceil, isfinite
from pathlib import Path

DEFAULT_MODEL = "gpt-oss-120b"
DEFAULT_TIMEOUT = 300

# Context windows (prompt + answer), measured against the SURF proxy on 2026-11-02
MODEL_CONTEXT_TOKENS = {
    "gpt-oss-120b": 131_072,
    "Qwen3.8-27B-FP8": 262_144,
}
DEFAULT_CONTEXT_TOKENS = 131_072
# The answer shares the window and requests are sized with a rough chars/4
# estimate, so only three quarters of it goes to input
INPUT_SHARE = 0.75

# Token estimate modelled on how the tokenizer splits text: a word (with its leading
# space) is one token per ~10 letters, every digit and whitespace run is a token,
# and punctuation is a token per ~2 characters. Calibrated against Qwen3.8-27B-FP8
# on 2026-11-02: within ~5% for Python, Markdown and uv.lock, where a flat
# chars/4 estimate undercounted lockfile hashes 2.6x.
TOKEN_PIECE = re.compile(r" ?[A-Za-z]+|\d| ?[^\sA-Za-z\d]+|\s+")

BULK_READER_PROMPT = (
    "You are a precise code analyst. Read the provided files and answer the question concisely. "
    "Output structured bullets only. No greetings, no prose, no preambles, no summaries. "
    "Lead each bullet with the exact name or type. Use nested bullets for details. "
    "Skip anything the caller did not ask for. If the files do not contain the answer, say so. "
    "Cite source claims inline with a single-line JSON object inside <cite>...</cite>. "
    "Use the numeric id from the file tag. For a Python definition, give the qualified symbol "
    'and its exact first definition line: <cite>{"file":1,"symbol":"Class.method",'
    '"definition":"def method(self):"}</cite>. For other lines, copy one full source line: '
    '<cite>{"file":1,"line":"setting = load()"}</cite>. If that line is repeated in Python, '
    'include its enclosing qualified symbol in the "symbol" field. Copy all text except outer '
    "whitespace and escape quotes and backslashes as JSON. Never write line numbers yourself."
)

CODE_WRITER_PROMPT = (
    "You generate code files based on a spec and reference files. Match the existing patterns, "
    "conventions, naming, and style exactly. Output only the code for the requested file - "
    "no explanations, no markdown fences. If the spec is ambiguous, make reasonable choices "
    "that match the patterns in the reference code."
)

THINKING_VALUES = {"on": True, "off": False}

FENCED = re.compile(r"\A```[^\n]*\n(?P<body>.*?)\n?```\Z", re.DOTALL)
# Reasoning models served without a reasoning parser leak their thoughts inline
THINK_BLOCK = re.compile(r"<think>.*?</think>\s*", re.DOTALL)
# Quoted JSON strings may contain literal citation tags.
CITATION_PAYLOAD = r'<cite>\s*(?P<payload>\{(?:[^"{}\r\n]|"(?:[^"\\\r\n]|\\[^\r\n])*")*\})\s*</cite>'
CITATION = re.compile(
    CITATION_PAYLOAD + r"|<cite>(?:(?!<cite>)[^\r\n])*?</cite>|</?cite>"
)
BULK_READ_TAGS = re.compile(CITATION_PAYLOAD + r"|(?P<think_start><think>)|(?P<think_end></think>\s*)")
PYTHON_DEFINITION = re.compile(r"(?:async\s+def|def|class)\s+([^\s(\[:]+)")
VERIFIED_CITATION = "[verified citation]"
UNVERIFIED_CITATION = "[unverified citation]"


class ShuntError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    base_url: str
    api_key: str
    model: str
    timeout: int
    max_input_tokens: int
    thinking: bool | None = None
    temperature: float | None = None


def _env_thinking() -> bool | None:
    raw = os.environ.get("SURF_SHUNT_THINKING", "").strip().lower()
    if not raw:
        return None
    if raw not in THINKING_VALUES:
        raise ShuntError(f"SURF_SHUNT_THINKING must be one of {sorted(THINKING_VALUES)}, got {raw!r}")
    return THINKING_VALUES[raw]


def _env_temperature() -> float | None:
    raw = os.environ.get("SURF_SHUNT_TEMPERATURE", "").strip()
    if not raw:
        return None
    error = f"SURF_SHUNT_TEMPERATURE must be a finite non-negative number, got {raw!r}"
    try:
        temperature = float(raw)
    except ValueError as exc:
        raise ShuntError(error) from exc
    if not isfinite(temperature) or temperature < 0:
        raise ShuntError(error)
    return temperature


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name, "")
    return int(value) if value.isdigit() else default


def _first_env(*names: str) -> str:
    return next((os.environ[name] for name in names if os.environ.get(name)), "")


def _normalize_base_url(url: str) -> str:
    """The chat endpoint is <base>/v1/chat/completions; strip a trailing /v1 so both
    `https://proxy` and `https://proxy/v1` (as OpenCode providers configure it) work."""
    return url.rstrip("/").removesuffix("/v1")


def _endpoint() -> tuple[str, str]:
    """Proxy URL and key, always taken from the same source so a key is never sent to a foreign host."""
    surf_url, surf_key = os.environ.get("SURF_SHUNT_BASE_URL", ""), os.environ.get("SURF_SHUNT_API_KEY", "")
    if surf_url or surf_key:
        if not (surf_url and surf_key):
            raise ShuntError("set both SURF_SHUNT_BASE_URL and SURF_SHUNT_API_KEY, or neither")
        return _normalize_base_url(surf_url), surf_key

    # Reuse the harness's own proxy credentials only together with the proxy they belong to.
    # Claude Code: ANTHROPIC_BASE_URL + ANTHROPIC_AUTH_TOKEN/ANTHROPIC_API_KEY.
    anthropic_url = os.environ.get("ANTHROPIC_BASE_URL", "")
    anthropic_key = _first_env("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")
    if anthropic_url and anthropic_key:
        return _normalize_base_url(anthropic_url), anthropic_key

    # OpenCode: the litellm provider configured in opencode.json reads these.
    litellm_url = _first_env("LITELLM_PROXY_URL", "LITELLM_BASE_URL")
    litellm_key = _first_env("LITELLM_API_KEY", "LITELLM_API_KEY_OPENCODE")
    if litellm_url and litellm_key:
        return _normalize_base_url(litellm_url), litellm_key

    raise ShuntError(
        "no proxy configured: set SURF_SHUNT_BASE_URL and SURF_SHUNT_API_KEY, "
        "or ANTHROPIC_BASE_URL with ANTHROPIC_AUTH_TOKEN (Claude Code), "
        "or LITELLM_PROXY_URL with LITELLM_API_KEY (OpenCode)"
    )


def default_max_input_tokens(model: str) -> int:
    return int(MODEL_CONTEXT_TOKENS.get(model, DEFAULT_CONTEXT_TOKENS) * INPUT_SHARE)


def load_settings(role: str) -> Settings:
    base_url, api_key = _endpoint()
    model = _first_env(f"SURF_SHUNT_{role}_MODEL", "SURF_SHUNT_MODEL") or DEFAULT_MODEL
    return Settings(
        base_url=base_url,
        api_key=api_key,
        model=model,
        timeout=_env_int("SURF_SHUNT_TIMEOUT", DEFAULT_TIMEOUT),
        max_input_tokens=_env_int("SURF_SHUNT_MAX_INPUT_TOKENS", default_max_input_tokens(model)),
        thinking=_env_thinking(),
        temperature=_env_temperature(),
    )


def _piece_tokens(piece: str) -> int:
    core = piece.lstrip(" ") or piece
    if core[0].isalpha():
        return ceil(len(core) / 10)
    if core[0].isdigit() or core[0].isspace():
        return 1
    return ceil(len(core) / 2)


def estimate_tokens(text: str) -> int:
    return sum(_piece_tokens(match.group()) for match in TOKEN_PIECE.finditer(text))


def _http_error_message(exc: urllib.error.HTTPError) -> str:
    raw = exc.read().decode("utf-8", errors="replace")
    try:
        return json.loads(raw)["error"]["message"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return raw[:500]


def strip_bulk_read_thoughts(content: str) -> str:
    """Remove reasoning blocks while ignoring think tags inside citation payloads."""
    parts: list[str] = []
    start = 0
    think_start = None
    for match in BULK_READ_TAGS.finditer(content):
        if match["think_start"] and think_start is None:
            think_start = match.start()
        elif match["think_end"] and think_start is not None:
            parts.append(content[start:think_start])
            start = match.end()
            think_start = None
    parts.append(content[start:])
    return "".join(parts)


def chat(settings: Settings, system: str, user: str, *, preserve_citations: bool = False) -> str:
    tokens = estimate_tokens(system + user)
    if tokens > settings.max_input_tokens:
        raise ShuntError(
            f"request is ~{tokens} tokens, over the {settings.max_input_tokens} limit "
            f"for {settings.model}. Send fewer files per call, split a large file "
            f"(split -l 1500 <file> /tmp/shunt-part-) and ask about each part, or use grep "
            f"for lookups in lockfiles and generated files."
        )

    body = {
        "model": settings.model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        # Never let the proxy reroute to another (possibly cloud-hosted) model
        "disable_fallbacks": True,
    }
    if settings.temperature is not None:
        body["temperature"] = settings.temperature
    if settings.thinking is not None:
        body["chat_template_kwargs"] = {"enable_thinking": settings.thinking}
    request = urllib.request.Request(
        f"{_normalize_base_url(settings.base_url)}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {settings.api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=settings.timeout) as response:
            payload = json.load(response)
            served_by = response.headers.get("x-litellm-model-group")
    except urllib.error.HTTPError as exc:
        raise ShuntError(
            f"{settings.model} returned HTTP {exc.code}: {_http_error_message(exc)} "
            f"[request ~{tokens} tokens; the proxy hides context-length errors, so if this is "
            f"close to the model's window, send less per call]"
        ) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ShuntError(f"could not get an answer from {settings.model} at {settings.base_url}: {reason}") from exc

    if served_by and served_by != settings.model:
        raise ShuntError(f"asked for {settings.model} but the proxy answered with {served_by}; answer discarded")

    choices = payload.get("choices") or [{}]
    content = choices[0].get("message", {}).get("content") or ""
    content = strip_bulk_read_thoughts(content) if preserve_citations else THINK_BLOCK.sub("", content)
    content = content.strip()
    if not content:
        raise ShuntError(f"{settings.model} returned no answer")
    return content


def strip_fences(text: str) -> str:
    match = FENCED.match(text.strip())
    return match["body"] if match else text


def read_files(paths: list[str]) -> list[tuple[str, str]]:
    missing = [path for path in paths if not Path(path).is_file()]
    if missing:
        raise ShuntError(f"file(s) not found: {', '.join(missing)}")
    return [(path, Path(path).read_text(encoding="utf-8", errors="replace")) for path in paths]


def _file_blocks(files: list[tuple[str, str]], *, numbered: bool = False) -> str:
    blocks: list[str] = []
    for file_id, (path, text) in enumerate(files, 1):
        id_attribute = f' id="{file_id}"' if numbered else ""
        blocks.append(f'<file{id_attribute} path="{path}">\n{text}\n</file>\n\n')
    return "".join(blocks)


def wrap_files(paths: list[str]) -> str:
    return _file_blocks(read_files(paths))


# A None span marks a qualified name defined more than once.
SymbolSpans = dict[str, tuple[int, int] | None]


def python_symbols(text: str) -> SymbolSpans | None:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None

    symbols: SymbolSpans = {}
    pending: list[tuple[ast.AST, str]] = [(tree, "")]
    while pending:
        node, prefix = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = prefix + node.name
            symbols[name] = None if name in symbols else (node.lineno, node.end_lineno or node.lineno)
            prefix = name + "."
        pending.extend((child, prefix) for child in ast.iter_child_nodes(node))
    return symbols


def _unique_matching_line(lines: list[str], quote: str, start: int, end: int) -> int | None:
    if not quote:
        return None
    matches = [number for number in range(start, end + 1) if lines[number - 1].strip() == quote]
    return matches[0] if len(matches) == 1 else None


def citation_line(citation: dict, lines: list[str], symbols: SymbolSpans | None) -> int | None:
    symbol = citation.get("symbol", "")
    line = citation.get("line", "")
    definition = citation.get("definition", "")
    if not all(isinstance(value, str) for value in (symbol, line, definition)):
        return None
    symbol, line, definition = symbol.strip(), line.strip(), definition.strip()
    if line and definition:
        return None

    if not symbol:
        return _unique_matching_line(lines, line, 1, len(lines))

    if symbols is None:
        # Without an AST, require a unique, unindented definition line and a bare name.
        match = PYTHON_DEFINITION.match(definition)
        if not match or match[1] != symbol or "." in symbol:
            return None
        number = _unique_matching_line(lines, definition, 1, len(lines))
        return number if number is not None and not lines[number - 1][0].isspace() else None

    span = symbols.get(symbol)
    if span is None:
        return None
    start, end = span
    if not line:
        return start if not definition or lines[start - 1].strip() == definition else None
    return _unique_matching_line(lines, line, start, end)


def raw_citation_pattern(files: list[tuple[str, str]]) -> re.Pattern[str]:
    paths = {name for path, _ in files for name in (path, str(Path(path)), Path(path).name) if name}
    paths.update(f"./{path}" for path in tuple(paths) if not path.startswith(("/", "./")))
    pattern = rf"(?P<url>\b[\w+.-]+://[^\s`<>]+)|{re.escape(VERIFIED_CITATION)}"
    if paths:
        known = "|".join(re.escape(path) for path in sorted(paths, key=len, reverse=True))
        locations = r"(?::[0-9]+(?:[-:][0-9]+)*|#L[0-9]+(?:-L?[0-9]+)?)"
        pattern += rf"|(?<![\w./\\~+@`-])(?P<ticks>`*)(?:{known}){locations}\b(?![/\\])(?P=ticks)"
    return re.compile(pattern)


def resolve_citations(answer: str, files: list[tuple[str, str]]) -> str:
    indexes: dict[int, tuple[list[str], SymbolSpans | None]] = {}
    raw = raw_citation_pattern(files)

    def unverified(text: str) -> str:
        return raw.sub(lambda match: match["url"] or UNVERIFIED_CITATION, text)

    def resolve(payload: str | None) -> str:
        try:
            citation = json.loads(payload) if payload else {}
        except (ValueError, RecursionError):
            return UNVERIFIED_CITATION
        file_id = citation.get("file")
        if type(file_id) is not int or not 1 <= file_id <= len(files):
            return UNVERIFIED_CITATION
        path, text = files[file_id - 1]
        if file_id not in indexes:
            # Split only on newlines, as Python's parser does after read_text normalizes them.
            symbols = python_symbols(text) if Path(path).suffix in {".py", ".pyi"} else {}
            indexes[file_id] = text.split("\n"), symbols
        lines, symbols = indexes[file_id]
        number = citation_line(citation, lines, symbols)
        if number is None:
            return UNVERIFIED_CITATION
        return f"`{path}:{number}` {VERIFIED_CITATION}"

    parts: list[str] = []
    start = 0
    for match in CITATION.finditer(answer):
        parts.extend((unverified(answer[start:match.start()]), resolve(match["payload"])))
        start = match.end()
    parts.append(unverified(answer[start:]))
    return "".join(parts)


def bulk_read_message(files: list[tuple[str, str]], question: str) -> str:
    return _file_blocks(files, numbered=True) + f"Question: {question}\n"


def _report_usage(message: str, settings: Settings) -> None:
    print(f"[surf-shunt: ~{estimate_tokens(message)} input tokens -> {settings.model}]", file=sys.stderr)


def bulk_read(args: argparse.Namespace) -> None:
    settings = load_settings("READ")
    files = read_files(args.paths)
    message = bulk_read_message(files, args.question)
    answer = chat(settings, BULK_READER_PROMPT, message, preserve_citations=True)
    print(resolve_citations(answer, files))
    _report_usage(message, settings)


def code_write(args: argparse.Namespace) -> None:
    target = Path(args.target) if args.target else None
    if target and target.exists() and not args.force:
        raise ShuntError(f"{target} already exists; pass --force to overwrite it")

    settings = load_settings("WRITE")
    output_line = f"Output file: {target}\n\n" if target else ""
    message = f"Spec: {args.spec}\n\n{output_line}Reference files:\n\n{wrap_files(args.reference)}"
    code = strip_fences(chat(settings, CODE_WRITER_PROMPT, message))

    if target:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(code.rstrip("\n") + "\n", encoding="utf-8")
        print(f"Wrote {len(code.splitlines())} lines to {target}", file=sys.stderr)
    else:
        print(code)
    _report_usage(message, settings)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="shunt.py", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)

    read = commands.add_parser("bulk-read", help="ask a question about one or more files")
    read.add_argument("--question", required=True)
    read.add_argument("--paths", nargs="+", required=True)
    read.set_defaults(handler=bulk_read)

    write = commands.add_parser("code-write", help="generate a file that follows reference files")
    write.add_argument("--spec", required=True)
    write.add_argument("--reference", nargs="+", required=True, help="file(s) whose patterns to match")
    write.add_argument("--target", help="write here instead of stdout")
    write.add_argument("--force", action="store_true", help="overwrite an existing --target")
    write.set_defaults(handler=code_write)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        args.handler(args)
    except ShuntError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
