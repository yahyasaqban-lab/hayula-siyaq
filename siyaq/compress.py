"""Siyaq Compress — Safe, content-aware, recoverable context compression engine.

Core invariants:
1. Content-type detection routes payloads to specialized compressors instead of
   running destructive global regexes over code or structured data.
2. Code, commands, file paths, identifiers, numbers, IPs, and error messages
   stay verbatim. Newlines are never globally collapsed.
3. Any lossy fold persists the byte-exact original to CCRStore *first* and
   attaches a `ccr_<hex>` recovery handle so the agent can pull back exact
   lines or full records at any time.
4. Fail-closed: if the compressed output (including its recovery marker) does
   not strictly reduce inferred token count, the original text is returned
   byte-for-byte unchanged.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter
from html.parser import HTMLParser
from typing import Any

from .ccr import CCRStore
from .tokens import count_tokens, token_counter_info

# ─── Safe Universal Terminal Cleaners (Lossless / Presentation-Only) ─────────

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CR_PROGRESS_RE = re.compile(r"^[^\n]*\r(?!\n)", re.MULTILINE)
_SPINNER_ONLY_LINE_RE = re.compile(r"^\s*[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏|/\\-]\s*$")
_TRAILING_WS_RE = re.compile(r"[ \t]+$", re.MULTILINE)
_EXCESS_BLANK_RE = re.compile(r"\n{3,}")

# ─── Detection Heuristics ────────────────────────────────────────────────────

_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$", re.MULTILINE)
_UNIFIED_DIFF_RE = re.compile(r"^--- .+\n\+\+\+ .+\n@@ ", re.MULTILINE)
_PY_TB_RE = re.compile(r"Traceback \(most recent call last\):")
_JS_STACK_RE = re.compile(r"(?:Error|TypeError|ReferenceError|SyntaxError|RangeError)[^\n]*\n\s+at\s+")
_GO_PANIC_RE = re.compile(r"^panic: .+\n\ngoroutine \d+", re.MULTILINE)
_DOCKER_PS_RE = re.compile(r"^CONTAINER ID\s+IMAGE\s+COMMAND", re.MULTILINE)
_DOCKER_BUILD_RE = re.compile(r"^#\d+\s+(?:\[|DONE|CACHED|transferring)", re.MULTILINE)
_TEST_MARKERS_RE = re.compile(
    r"(?:^=== (?:RUN|PASS|FAIL|SKIP)\s+"
    r"|^---\s+(?:PASS|FAIL|SKIP):"
    r"|^test\s+\S+\s+\.\.\.\s+(?:ok|FAILED|ignored)"
    r"|^(?:PASS|FAIL)\s+\S+\.(?:test|spec)\."
    r"|^collected \d+ items"
    r"|^\S+\.py::\S+\s+(?:PASSED|FAILED|ERROR|SKIPPED)"
    r"|^ok\s+\S+\s+[\d.]+s)",
    re.MULTILINE,
)
_HTML_DOC_RE = re.compile(
    r"(?is)^\s*(?:<!DOCTYPE\s+html|<html[\s>]|<head[\s>]|<body[\s>]|<div[\s>]|<section[\s>]|<main[\s>])"
)
_LOG_LINE_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s+"
    r"|\[?(?:TRACE|DEBUG|INFO|WARN|WARNING|ERROR|FATAL|CRITICAL)\]?[\s:])"
)
_CODE_SIGNAL_RE = re.compile(
    r"^[ \t]*(?:def |async def |class |import |from .+ import |func |package |use "
    r"|pub (?:fn|struct|enum|trait|mod) |async fn |fn |struct |enum |trait |impl "
    r"|export (?:default )?(?:async )?(?:function|const|class|interface|type) "
    r"|interface |type \w+\s*=|const |let (?:mut )?|var |#include )",
    re.MULTILINE,
)

# ─── Error / High-Signal Line Detection ──────────────────────────────────────

_SIGNAL_LINE_RE = re.compile(
    r"(?i)(?:\berror\b|\bfail(?:ed|ure)?\b|\bexception\b|\bpanic\b|\bfatal\b"
    r"|\btraceback\b|\bassert(?:ion)?\b|\bwarning\b|\bwarn\b|E\s{3,}|^\s*FAILED\b|^\s*FAIL\b)"
)
_LIB_FRAME_RE = re.compile(
    r"(?:site-packages|dist-packages|node_modules|/usr/lib/|/usr/local/lib/|"
    r"internal/modules/|node:internal|importlib|_pytest/)"
)


def strip_terminal_noise(text: str) -> str:
    """Losslessly strip ANSI escape sequences, carriage-return progress overwrites, and trailing spaces."""
    had_trailing_nl = text.endswith("\n")
    out = _ANSI_RE.sub("", text)
    # Handle carriage-return progress updates (keep only final state of overwritten line)
    if "\r" in out:
        fixed_lines: list[str] = []
        for raw_line in out.splitlines(keepends=True):
            ending = "\n" if raw_line.endswith("\n") else ""
            body = raw_line[:-1] if ending else raw_line
            if "\r" in body:
                # Normalize CRLF first, then keep text after last standalone \r
                body = body.rstrip("\r")
                if "\r" in body:
                    body = body.rsplit("\r", 1)[-1]
            fixed_lines.append(body + ending)
        out = "".join(fixed_lines)
    # Drop spinner-only lines
    lines = [ln for ln in out.splitlines() if not _SPINNER_ONLY_LINE_RE.match(ln)]
    out = "\n".join(lines)
    if had_trailing_nl and out:
        out += "\n"
    out = _TRAILING_WS_RE.sub("", out)
    out = _EXCESS_BLANK_RE.sub("\n\n", out)
    return out


def detect_content_type(text: str) -> str:
    """Detect payload content type deterministically."""
    stripped = text.strip()
    if not stripped:
        return "text"

    # 1. JSON (must actually parse)
    if (stripped.startswith("{") and stripped.endswith("}")) or (
        stripped.startswith("[") and stripped.endswith("]")
    ):
        try:
            json.loads(stripped)
            return "json"
        except Exception:
            pass

    # 2. Git / unified diff
    if _DIFF_HEADER_RE.search(text) or _UNIFIED_DIFF_RE.search(text):
        return "git-diff"

    # 3. Test runner output
    test_hits = len(_TEST_MARKERS_RE.findall(text))
    if test_hits >= 2 or (test_hits >= 1 and ("FAILED" in text or "PASSED" in text or "=== FAIL" in text)):
        return "test-report"

    # 4. Stack trace / traceback
    if _PY_TB_RE.search(text) or _JS_STACK_RE.search(text) or _GO_PANIC_RE.search(text):
        return "traceback"

    # 5. Docker ps / buildkit output
    if _DOCKER_PS_RE.search(text) or len(_DOCKER_BUILD_RE.findall(text)) >= 3:
        return "docker"

    # 6. HTML document (strictly document/markup starts so code generics are never misclassified)
    if _HTML_DOC_RE.search(stripped) and stripped.count("</") >= 2:
        return "html"

    lines = stripped.splitlines()

    # 7. Tabular (Markdown pipe table, ASCII box table, or CSV)
    if len(lines) >= 4:
        pipe_lines = sum(1 for ln in lines[:30] if ln.strip().startswith("|") and ln.strip().endswith("|"))
        if pipe_lines >= 4:
            return "table"
        comma_counts = [ln.count(",") for ln in lines[:15] if ln.strip()]
        if len(comma_counts) >= 4 and comma_counts[0] >= 2 and all(
            c == comma_counts[0] for c in comma_counts[1:min(8, len(comma_counts))]
        ):
            # Ensure it's not source code with commas
            if not _CODE_SIGNAL_RE.search(text):
                return "table"

    # 8. Logs
    if len(lines) >= 5:
        sample = lines[:40]
        log_hits = sum(1 for ln in sample if _LOG_LINE_RE.match(ln))
        if log_hits >= max(3, int(len(sample) * 0.4)):
            return "log"

    # 9. Source code (fail-closed: keep verbatim)
    if len(_CODE_SIGNAL_RE.findall(text)) >= 2:
        return "code"

    return "text"


# ─── Specialized Safe Compressors ────────────────────────────────────────────
# Every compressor returns (compressed_text, is_lossy, summary_note, ops_applied).


def _compress_json(text: str) -> tuple[str, bool, str, int]:
    """Minify JSON and fold large homogeneous arrays without losing schema or error items."""
    try:
        data = json.loads(text)
    except Exception:
        return text, False, "", 0

    ops = 0

    def _prune_empty_nulls(obj: Any) -> Any:
        nonlocal ops
        if isinstance(obj, dict):
            cleaned = {}
            for k, v in obj.items():
                if v is None:
                    ops += 1
                    continue
                cleaned[k] = _prune_empty_nulls(v)
            return cleaned
        if isinstance(obj, list):
            return [_prune_empty_nulls(x) for x in obj]
        return obj

    # Step 1: Compact JSON (lossless)
    compact = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    ops_total = 1 if compact != text else 0

    # Step 2: If large array of objects/items, fold homogeneous middle items while keeping
    # first 3, last 2, and any item containing error/fail/warn signals.
    lossy = False
    note = ""
    if isinstance(data, list) and len(data) > 12:
        kept_indices: set[int] = {0, 1, 2, len(data) - 2, len(data) - 1}
        error_count = 0
        for idx, item in enumerate(data):
            s = json.dumps(item, separators=(",", ":"), ensure_ascii=False)
            if _SIGNAL_LINE_RE.search(s):
                kept_indices.add(idx)
                error_count += 1
        folded = len(data) - len(kept_indices)
        if folded >= 5:
            ordered = sorted(kept_indices)
            out_lines = [f"[{len(data)} JSON items; {folded} homogeneous items folded, {error_count} error/warn items kept]"]
            prev = -1
            for idx in ordered:
                if prev != -1 and idx > prev + 1:
                    out_lines.append(f"... ({idx - prev - 1} items omitted) ...")
                out_lines.append(f"[{idx}] {json.dumps(data[idx], separators=(',', ':'), ensure_ascii=False)}")
                prev = idx
            return "\n".join(out_lines), True, f"{folded}/{len(data)} JSON items folded", ops_total + 1

    # Also check dict with a single large list field (common REST API pagination response)
    if isinstance(data, dict):
        folded_any = False
        new_obj: dict[str, Any] = {}
        folded_desc: list[str] = []
        for k, v in data.items():
            if isinstance(v, list) and len(v) > 12:
                kept_indices = {0, 1, 2, len(v) - 2, len(v) - 1}
                for idx, item in enumerate(v):
                    if _SIGNAL_LINE_RE.search(json.dumps(item, separators=(",", ":"), ensure_ascii=False)):
                        kept_indices.add(idx)
                folded = len(v) - len(kept_indices)
                if folded >= 5:
                    folded_any = True
                    sample = [v[i] for i in sorted(kept_indices)]
                    new_obj[k] = {
                        "_siyaq_folded": f"{folded}/{len(v)} items omitted",
                        "sample": sample,
                    }
                    folded_desc.append(f"{k}:{folded}/{len(v)}")
                    continue
            new_obj[k] = v
        if folded_any:
            folded_json = json.dumps(new_obj, separators=(",", ":"), ensure_ascii=False)
            return folded_json, True, f"JSON arrays folded ({', '.join(folded_desc)})", ops_total + 1

    # Otherwise pure lossless minification
    if len(compact) < len(text):
        return compact, False, "JSON minified", ops_total
    return text, False, "", 0


def _compress_git_diff(text: str) -> tuple[str, bool, str, int]:
    """Compress git diffs while preserving EVERY filename, hunk header, and +/- line verbatim."""
    lines = text.splitlines()
    out: list[str] = []
    folded_context = 0
    dropped_meta = 0
    ops = 0

    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        # Keep diff header with exact filenames (shortened safely)
        m = _DIFF_HEADER_RE.match(ln)
        if m:
            a_path, b_path = m.group(1), m.group(2)
            out.append(f"=== {b_path}" if a_path == b_path else f"=== {a_path} -> {b_path}")
            ops += 1
            i += 1
            continue
        # Drop redundant git index/mode boilerplate when file header already shown
        if ln.startswith(("index ", "--- a/", "+++ b/")):
            dropped_meta += 1
            i += 1
            continue
        # Keep hunk headers, +/- lines, binary notices, rename notices verbatim
        if ln.startswith(("@@", "+", "-", "Binary files", "rename from", "rename to", "new file", "deleted file")):
            out.append(ln)
            i += 1
            continue
        # Context line (starts with space): keep 1 line adjacent to changes, fold long interior runs
        if ln.startswith(" "):
            run_start = i
            while i < n and lines[i].startswith(" "):
                i += 1
            run = lines[run_start:i]
            if len(run) <= 3:
                out.extend(run)
            else:
                out.append(run[0])
                omitted = len(run) - 2
                folded_context += omitted
                out.append(f"  ... ({omitted} unchanged lines) ...")
                out.append(run[-1])
                ops += 1
            continue
        out.append(ln)
        i += 1

    if folded_context == 0 and dropped_meta == 0:
        return text, False, "", 0
    summary = f"{folded_context} context lines & {dropped_meta} diff headers folded"
    return "\n".join(out), True, summary, ops


def _compress_test_report(text: str) -> tuple[str, bool, str, int]:
    """Fold passing/skipped test noise while keeping EVERY failure, assertion, and summary verbatim."""
    lines = text.splitlines()
    out: list[str] = []
    passing_folded = 0
    skipped_folded = 0
    in_failure_block = False

    pass_re = re.compile(
        r"^(?:=== RUN\s+|---\s+PASS:|ok\s+\S+\s+[\d.]+s|PASS\s+|test\s+\S+\s+\.\.\.\s+ok$|"
        r"\S+\.py::\S+\s+PASSED\b|\s*✓\s+|\s*✔\s+)"
    )
    skip_re = re.compile(r"(?:SKIPPED\b|---\s+SKIP:|\.\.\.\s+ignored$|\s*○\s+)")
    fail_start_re = re.compile(
        r"(?:^=== FAIL|^---\s+FAIL:|^FAIL\b|^FAILED\b|={3,}\s*FAILURES\s*={3,}|"
        r"={3,}\s*ERRORS\s*={3,}|^test\s+\S+\s+\.\.\.\s+FAILED|^Traceback\b|AssertionError)"
    )
    summary_re = re.compile(
        r"(?i)(?:^\d+\s+(?:passed|failed|error|skipped)|^Test Suites:|^Tests:|^test result:|"
        r"^Ran \d+ tests|^FAIL\s+\S+\s+[\d.]+s|short test summary info)"
    )

    for ln in lines:
        if fail_start_re.search(ln):
            in_failure_block = True
            out.append(ln)
            continue
        if summary_re.search(ln):
            in_failure_block = False
            out.append(ln)
            continue
        if in_failure_block:
            out.append(ln)
            continue
        if pass_re.search(ln) and not _SIGNAL_LINE_RE.search(ln):
            passing_folded += 1
            continue
        if skip_re.search(ln) and not _SIGNAL_LINE_RE.search(ln):
            skipped_folded += 1
            continue
        out.append(ln)

    if passing_folded + skipped_folded < 3:
        return text, False, "", 0

    header = f"[siyaq test-report: {passing_folded} passing lines folded"
    if skipped_folded:
        header += f", {skipped_folded} skipped folded"
    header += "; all failures & summaries preserved verbatim]"
    out.insert(0, header)
    return "\n".join(out), True, f"{passing_folded} passing, {skipped_folded} skipped lines folded", 1


def _compress_traceback(text: str) -> tuple[str, bool, str, int]:
    """Fold third-party/stdlib frames while keeping user frames, root error, and top/bottom frames verbatim."""
    lines = text.splitlines()
    out: list[str] = []
    lib_run = 0
    total_folded = 0

    def _flush_lib():
        nonlocal lib_run, total_folded
        if lib_run >= 2:
            out.append(f"  ... ({lib_run} library/runtime frames folded) ...")
            total_folded += lib_run
        lib_run = 0

    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        # Python traceback frame pair: `  File "...", line N, in ...` + next source line
        if ln.startswith('  File "') and _LIB_FRAME_RE.search(ln):
            lib_run += 1
            i += 1
            # Skip indented code line belonging to that library frame
            if i < n and lines[i].startswith("    ") and not lines[i].startswith('  File "'):
                i += 1
            continue
        # JS/Node stack frame: `    at ... (node_modules/... or node:internal/...)`
        if re.match(r"^\s+at\s+", ln) and _LIB_FRAME_RE.search(ln):
            lib_run += 1
            i += 1
            continue
        _flush_lib()
        out.append(ln)
        i += 1

    _flush_lib()
    if total_folded < 2:
        return text, False, "", 0
    return "\n".join(out), True, f"{total_folded} library stack frames folded", 1


def _compress_docker(text: str) -> tuple[str, bool, str, int]:
    """Compress verbose Docker BuildKit step chatter and long 64-char SHA/container IDs."""
    lines = text.splitlines()
    out: list[str] = []
    folded = 0

    # Shorten 64-char container/image hex IDs to standard 12-char short IDs (preserving sha256: prefix clarity)
    sha64_re = re.compile(r"\b([a-f0-9]{12})[a-f0-9]{52}\b")

    if _DOCKER_BUILD_RE.search(text):
        for ln in lines:
            if _SIGNAL_LINE_RE.search(ln):
                out.append(ln)
                continue
            if re.match(r"^#\d+\s+(?:transferring|load metadata|load build|CACHED|sha256:|extracting|unpacking)", ln):
                folded += 1
                continue
            out.append(sha64_re.sub(r"\1", ln))
        if folded >= 3:
            out.insert(0, f"[siyaq docker-build: {folded} cached/transfer progress lines folded]")
            return "\n".join(out), True, f"{folded} docker build progress lines folded", 1

    shortened = [sha64_re.sub(r"\1", ln.replace("docker.io/library/", "")) for ln in lines]
    joined = "\n".join(shortened)
    if joined != text:
        return joined, True, "docker IDs & registry prefixes shortened", 1
    return text, False, "", 0


def _compress_table(text: str) -> tuple[str, bool, str, int]:
    """Keep table headers, first/last rows, and any rows with error/warn signals; fold repetitive middle rows."""
    lines = text.splitlines()
    if len(lines) <= 12:
        return text, False, "", 0

    is_pipe = lines[0].strip().startswith("|")
    header_end = 2 if (is_pipe and len(lines) > 1 and re.match(r"^\s*[|+:-]+[\s|+:-]*$", lines[1])) else 1
    body = lines[header_end:]
    if len(body) <= 10:
        return text, False, "", 0

    kept: set[int] = {0, 1, 2, len(body) - 2, len(body) - 1}
    signal_rows = 0
    for idx, row in enumerate(body):
        if _SIGNAL_LINE_RE.search(row):
            kept.add(idx)
            signal_rows += 1

    folded = len(body) - len(kept)
    if folded < 5:
        return text, False, "", 0

    out = list(lines[:header_end])
    prev = -1
    for idx in sorted(kept):
        if prev != -1 and idx > prev + 1:
            out.append(f"... ({idx - prev - 1} rows folded; {signal_rows} error/warn rows kept) ...")
        out.append(body[idx])
        prev = idx
    return "\n".join(out), True, f"{folded}/{len(body)} table rows folded", 1


class _SafeHTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style", "noscript", "svg"):
            self._skip_depth += 1
        elif tag in ("p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"):
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript", "svg") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            cleaned = re.sub(r"[ \t]+", " ", data)
            if cleaned.strip():
                self._chunks.append(cleaned)


def _compress_html(text: str) -> tuple[str, bool, str, int]:
    """Extract readable text from actual HTML documents (never runs on code generics)."""
    parser = _SafeHTMLTextExtractor()
    try:
        parser.feed(text)
    except Exception:
        return text, False, "", 0
    lines = [ln.strip() for ln in "".join(parser._chunks).splitlines() if ln.strip()]
    out = "\n".join(lines)
    if not out or len(out) >= len(text):
        return text, False, "", 0
    return out, True, "HTML markup stripped to structured text", 1


def _normalize_log_template(line: str) -> str:
    """Create a structural template of a log line for repetition grouping (never alters emitted lines)."""
    t = re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?", "<TS>", line)
    t = re.sub(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b", "<UUID>", t)
    t = re.sub(r"\b(?:req|trace|span|session)[-_][A-Za-z0-9_-]{6,}\b", "<ID>", t)
    t = re.sub(r"\b\d+(?:\.\d+)?(?:ms|s|us|µs|ns|KB|MB|GB|B)?\b", "<N>", t)
    return t


def _compress_logs(text: str) -> tuple[str, bool, str, int]:
    """Collapse repetitive INFO/DEBUG log templates while preserving EVERY warning/error verbatim."""
    lines = text.splitlines()
    if len(lines) < 6:
        return text, False, "", 0

    out: list[str] = []
    seen_templates: Counter[str] = Counter()
    folded_per_template: Counter[str] = Counter()
    first_seen_idx: dict[str, int] = {}
    folded_total = 0

    # Keep first occurrence of each non-error template; keep ALL error/warn lines verbatim;
    # also keep last line if it summarizes completion.
    last_idx = len(lines) - 1
    for idx, ln in enumerate(lines):
        if _SIGNAL_LINE_RE.search(ln) or idx == last_idx:
            out.append(ln)
            continue
        tpl = _normalize_log_template(ln)
        seen_templates[tpl] += 1
        if seen_templates[tpl] == 1:
            first_seen_idx[tpl] = len(out)
            out.append(ln)
        else:
            folded_per_template[tpl] += 1
            folded_total += 1

    if folded_total < 3:
        return text, False, "", 0

    # Annotate folded templates cleanly right after their first occurrence
    annotated: list[str] = []
    idx_to_count = {
        first_seen_idx[tpl]: count for tpl, count in folded_per_template.items() if count > 0
    }
    for i, ln in enumerate(out):
        annotated.append(ln)
        if i in idx_to_count:
            annotated.append(f"  [... +{idx_to_count[i]} similar log lines folded]")

    return "\n".join(annotated), True, f"{folded_total} repetitive log lines folded", 1


def _compress_generic_text(text: str) -> tuple[str, bool, str, int]:
    """Safely fold consecutive identical lines and repetitive template runs in generic terminal output."""
    lines = text.splitlines()
    if len(lines) < 4:
        return text, False, "", 0

    out: list[str] = []
    folded = 0
    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        run_end = i + 1
        while run_end < n and lines[run_end] == ln:
            run_end += 1
        run_len = run_end - i
        if run_len >= 3 and ln.strip():
            out.append(ln)
            out.append(f"[... repeated {run_len - 1} more times]")
            folded += run_len - 1
        else:
            out.extend(lines[i:run_end])
        i = run_end

    if folded < 2:
        return text, False, "", 0
    return "\n".join(out), True, f"{folded} duplicate lines collapsed", 1


# ─── Public Engine Class ─────────────────────────────────────────────────────


class Compress:
    """Safe, content-aware, CCR-backed token compression engine."""

    COMPRESSORS = {
        "json": _compress_json,
        "git-diff": _compress_git_diff,
        "test-report": _compress_test_report,
        "traceback": _compress_traceback,
        "docker": _compress_docker,
        "table": _compress_table,
        "html": _compress_html,
        "log": _compress_logs,
        "text": _compress_generic_text,
    }

    def __init__(self, config: dict[str, Any] | None = None, ccr: CCRStore | None = None):
        self.config = config or {}
        if ccr is not None:
            self.ccr: CCRStore | None = ccr
        elif self.config.get("ccr_enabled", True):
            self.ccr = CCRStore(
                db_path=self.config.get("ccr_db"),
                ephemeral=bool(self.config.get("ephemeral", False)),
            )
        else:
            self.ccr = None

        self.min_tokens: int = int(self.config.get("min_tokens", 40))
        self.stats_counters = {
            "calls": 0,
            "compressed_calls": 0,
            "passthrough_calls": 0,
            "original_tokens": 0,
            "compressed_tokens": 0,
        }

    def status(self) -> dict[str, Any]:
        return {
            "active": True,
            "engine": "siyaq_ccr_v2",
            "compressors": list(self.COMPRESSORS.keys()) + ["code (verbatim)"],
            "ccr_enabled": self.ccr is not None,
            "token_counter": token_counter_info(),
            "stats": dict(self.stats_counters),
        }

    def detect(self, text: str) -> str:
        """Detect the content type of `text`."""
        cleaned = strip_terminal_noise(text)
        return detect_content_type(cleaned)

    def retrieve(
        self, handle: str, query: str | None = None, verify_only: bool = False
    ) -> dict[str, Any]:
        """Recover original text (or query-narrowed whole units) from CCR."""
        if self.ccr is None:
            return {
                "found": False,
                "error_code": "siyaq_ccr_disabled",
                "error": "CCR recovery store is disabled.",
            }
        return self.ccr.retrieve(handle, query=query, verify_only=verify_only)

    def compress(
        self,
        text: str,
        content_type: str | None = None,
        max_tokens: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Safely compress `text` with fail-closed token verification and CCR persistence."""
        self.stats_counters["calls"] += 1
        if not text:
            self.stats_counters["passthrough_calls"] += 1
            return self._passthrough("", "text", 0)

        original_tokens = count_tokens(text)
        self.stats_counters["original_tokens"] += original_tokens

        cleaned = strip_terminal_noise(text)
        cleaned_lossless = cleaned != text
        detected = content_type or detect_content_type(cleaned)

        # Short payloads or source code pass through verbatim (unless terminal noise was stripped)
        if detected == "code" or (original_tokens < self.min_tokens and not cleaned_lossless):
            if cleaned_lossless and count_tokens(cleaned) < original_tokens:
                return self._finalize(text, cleaned, detected, original_tokens, False, "ANSI/terminal noise stripped", 1, metadata)
            self.stats_counters["passthrough_calls"] += 1
            self.stats_counters["compressed_tokens"] += original_tokens
            return self._passthrough(text, detected, original_tokens)

        compressor = self.COMPRESSORS.get(detected, _compress_generic_text)
        try:
            candidate, is_lossy, summary_note, ops = compressor(cleaned)
        except Exception:
            # Fail closed to original on any compressor error
            self.stats_counters["passthrough_calls"] += 1
            self.stats_counters["compressed_tokens"] += original_tokens
            return self._passthrough(text, detected, original_tokens)

        if cleaned_lossless:
            ops += 1
            if not summary_note:
                summary_note = "terminal noise stripped"

        # Optional hard token cap (e.g., for bounded tool output) — only if CCR can store original!
        if max_tokens and max_tokens > 0 and count_tokens(candidate) > max_tokens and self.ccr is not None:
            lines = candidate.splitlines()
            if len(lines) > 6:
                head_budget = max(20, int(max_tokens * 0.55))
                tail_budget = max(15, int(max_tokens * 0.30))
                head: list[str] = []
                tail: list[str] = []
                used = 0
                for ln in lines:
                    t = count_tokens(ln)
                    if used + t > head_budget and head:
                        break
                    head.append(ln)
                    used += t
                used_tail = 0
                for ln in reversed(lines[len(head):]):
                    t = count_tokens(ln)
                    if used_tail + t > tail_budget and tail:
                        break
                    tail.append(ln)
                    used_tail += t
                tail.reverse()
                omitted = len(lines) - len(head) - len(tail)
                if omitted > 0:
                    candidate = "\n".join(head + [f"... ({omitted} lines folded for token budget) ..."] + tail)
                    is_lossy = True
                    summary_note = (f"{summary_note}; " if summary_note else "") + f"capped to ~{max_tokens} tokens"
                    ops += 1

        # Invariant: never emit lossy output without a CCR store
        if is_lossy and self.ccr is None:
            if cleaned_lossless and count_tokens(cleaned) < original_tokens:
                return self._finalize(text, cleaned, detected, original_tokens, False, "terminal noise stripped", 1, metadata)
            self.stats_counters["passthrough_calls"] += 1
            self.stats_counters["compressed_tokens"] += original_tokens
            return self._passthrough(text, detected, original_tokens)

        return self._finalize(text, candidate, detected, original_tokens, is_lossy, summary_note, ops, metadata)

    def _finalize(
        self,
        original: str,
        candidate: str,
        content_type: str,
        original_tokens: int,
        is_lossy: bool,
        summary_note: str,
        ops: int,
        metadata: dict[str, Any] | None,
    ) -> dict[str, Any]:
        # Persist original BEFORE emitting any lossy output
        recovery_handle: str | None = None
        final_text = candidate

        if is_lossy and self.ccr is not None:
            # First check whether even without marker it's smaller
            raw_cand_tokens = count_tokens(candidate)
            if raw_cand_tokens >= original_tokens:
                self.stats_counters["passthrough_calls"] += 1
                self.stats_counters["compressed_tokens"] += original_tokens
                return self._passthrough(original, content_type, original_tokens)

            # Store byte-exact original first (CCR invariant)
            try:
                recovery_handle = self.ccr.store(
                    original_text=original,
                    content_type=content_type,
                    original_tokens=original_tokens,
                    compressed_tokens=raw_cand_tokens,
                    metadata=metadata,
                )
            except Exception:
                # Fail closed if CCR write fails
                self.stats_counters["passthrough_calls"] += 1
                self.stats_counters["compressed_tokens"] += original_tokens
                return self._passthrough(original, content_type, original_tokens)

            marker = f"\n[siyaq: {summary_note} | retrieve(\"{recovery_handle}\")]"
            final_text = candidate.rstrip("\n") + marker

        compressed_tokens = count_tokens(final_text)

        # Fail-closed token check: must strictly save tokens
        if compressed_tokens >= original_tokens:
            self.stats_counters["passthrough_calls"] += 1
            self.stats_counters["compressed_tokens"] += original_tokens
            return self._passthrough(original, content_type, original_tokens)

        self.stats_counters["compressed_calls"] += 1
        self.stats_counters["compressed_tokens"] += compressed_tokens

        orig_chars = len(original)
        comp_chars = len(final_text)
        char_ratio = round((1 - comp_chars / orig_chars) * 100, 1) if orig_chars else 0.0
        token_ratio = round((1 - compressed_tokens / original_tokens) * 100, 1) if original_tokens else 0.0

        return {
            "original_size": orig_chars,
            "compressed_size": comp_chars,
            "original_tokens": original_tokens,
            "compressed_tokens": compressed_tokens,
            "tokens_saved": original_tokens - compressed_tokens,
            "ratio": token_ratio,
            "char_ratio": char_ratio,
            "content_type": content_type,
            "lossy": is_lossy,
            "recovery_handle": recovery_handle,
            "summary": summary_note,
            "text": final_text,
            "patterns_applied": ops,
            "savings": f"{token_ratio}% ({original_tokens - compressed_tokens} tokens, inferred)",
            "basis": "inferred",
        }

    def _passthrough(self, text: str, content_type: str, tokens: int) -> dict[str, Any]:
        return {
            "original_size": len(text),
            "compressed_size": len(text),
            "original_tokens": tokens,
            "compressed_tokens": tokens,
            "tokens_saved": 0,
            "ratio": 0.0,
            "char_ratio": 0.0,
            "content_type": content_type,
            "lossy": False,
            "recovery_handle": None,
            "summary": "",
            "text": text,
            "patterns_applied": 0,
            "savings": "0.0% (0 tokens, passthrough)",
            "basis": "inferred",
        }
