"""
🐉 Siyaq Compress — Token Compression Engine
=============================================
100+ CLI/text compression patterns across 10 categories that reduce token usage by 40-90%.
Ported from Rushd Pipeline v4 → Hayula Pipeline v1
"""

import json
import re


class Compress:
    """Token compression engine — 100+ patterns for CLI/text output."""

    # Patterns that intentionally flatten line structure or strip angle-bracket tags
    # (applied in full prose mode, skipped when preserve_newlines=True).
    PROSE_ONLY_PATTERNS = frozenset({r"\s+", r"<[^>]+>", r"^ .*\n(?=^.)"})

    def __init__(self, config: dict = None):
        self.config = config or {}
        self.patterns_loaded = 0
        self._load_patterns()

    def status(self) -> dict:
        return {
            "active": True,
            "patterns": self.patterns_loaded,
            "compression_ratio": "40-90%",
            "categories": [
                "ansi_control",
                "build_test",
                "docker_k8s",
                "git_diff",
                "secrets_network",
                "path",
                "stacktrace",
                "json",
                "log",
                "table",
                "repeating",
            ],
        }

    def _load_patterns(self):
        """Load all compression patterns in safe dependency order."""
        self.patterns = []

        # ─── 1. ANSI & Terminal Control Noise (5 patterns) ────────
        self.patterns.extend([
            (r"\x1b\[[0-9;?]*[a-zA-Z]", "", "Remove ANSI CSI escape codes"),
            (r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", "Remove ANSI OSC escape sequences"),
            (r"[^\n]*\r(?!\n)", "", "Remove carriage-return progress overwrites"),
            (r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷]", "", "Remove spinner chars"),
            (r"[\u200b-\u200d\ufeff]", "", "Remove zero-width and BOM chars"),
        ])

        # ─── 2. Build, Package Manager & Test Noise (12 patterns) ─
        self.patterns.extend([
            (r"^Requirement already satisfied: [^\n]+\n", "", "Remove pip already-satisfied lines"),
            (r"^(?:Downloading|Using cached|Collecting) [^\n]+\n", "", "Remove pip download progress"),
            (r"^\[notice\] [^\n]+\n", "", "Remove pip upgrade notices"),
            (r"^npm (?:http fetch|WARN deprecated|notice) [^\n]+\n", "", "Remove npm fetch/deprecation noise"),
            (r"^\s*(?:Compiling|Downloading|Downloaded|Fresh|Updating) [a-zA-Z0-9_-]+ v\d+\.\d+[^\n]*\n", "", "Remove cargo build progress"),
            (r"^(?:platform [^\n]+|rootdir: [^\n]+|configfile: [^\n]+|plugins: [^\n]+|cachedir: [^\n]+)\n", "", "Remove pytest environment headers"),
            (r"^collected \d+ items?(?: / \d+ deselected)?\n", "", "Remove pytest collection count"),
            (r"^\s*\d+%?\s*\[[=#>\-\s]{10,}\][^\n]*\n", "", "Remove progress bar lines"),
            (r"^make(?:\[\d+\])?: (?:Entering|Leaving) directory [^\n]+\n", "", "Remove make directory chatter"),
            (r"^(?:Reading package lists|Building dependency tree|Reading state information|Preparing to unpack|Unpacking )[^\n]*\n", "", "Remove apt/dpkg progress chatter"),
            (r"^(?:transforming|rendering chunks|computing gzip size)[^\n]*\n", "", "Remove bundler progress lines"),
            (r"^go: downloading [^\n]+\n", "", "Remove Go module download lines"),
        ])

        # ─── 3. Docker / Podman / Kubernetes Patterns (10 patterns)
        self.patterns.extend([
            (r"sha256:([a-f0-9]{12})[a-f0-9]{52}", r"sha256:\1", "Shorten sha256 image digests"),
            (r"\b([a-f0-9]{12})[a-f0-9]{52}\b", r"\1", "Shorten 64-char container IDs"),
            (r"\s{2,}(Up|Exited|Created)[^\n]*$", "", "Remove container status details"),
            (r"docker\.io/library/", "", "Remove docker.io/library prefix"),
            (r"(?:docker\.io|registry-1\.docker\.io)/", "", "Remove Docker Hub registry prefix"),
            (r"^#\d+ (?:CACHED|DONE \d+\.\d+s|transferring [^\n]+)\n", "", "Remove BuildKit cache/transfer lines"),
            (r"^[a-f0-9]{12}: (?:Pulling fs layer|Waiting|Downloading|Verifying Checksum|Download complete|Extracting|Pull complete|Already exists)[^\n]*\n", "", "Remove Docker pull layer chatter"),
            (r"^\s*f:[a-zA-Z0-9_.-]+:\s*\{\}\s*\n", "", "Remove K8s managedFields noise"),
            (r"(-[a-z0-9]{8,10}-[a-z0-9]{5})\b", "-[pod]", "Shorten K8s pod hash suffixes"),
            (r"^(?:Digest: sha256:[a-f0-9]+|Status: Downloaded newer image[^\n]*|Status: Image is up to date[^\n]*)\n", "", "Remove Docker pull summary lines"),
        ])

        # ─── 4. Git Diff & VCS Patterns (10 patterns) ────────────
        self.patterns.extend([
            (r"^ .*\n(?=^.)", "", "Remove diff context lines"),
            (r"^diff --git a/([^\s]+) b/[^\s]+", r"diff \1", "Shorten git diff headers"),
            (r"^index [0-9a-f]{7,40}\.\.[0-9a-f]{7,40}(?: \d+)?\n", "", "Remove git index metadata lines"),
            (r"(@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@)[^\n]*", r"\1", "Shorten git hunk headers"),
            (r"^\\ No newline at end of file\n?", "", "Remove diff EOF newline notices"),
            (r"^(?:old mode|new mode|similarity index|dissimilarity index) [^\n]+\n", "", "Remove git mode/similarity headers"),
            (r"^(Author:\s*[^<\n]+?)\s*<[^>]+>$", r"\1", "Shorten git log author emails"),
            (r"^(?:Enumerating|Counting|Compressing|Receiving|Resolving) (?:objects|deltas):[^\n]*\n", "", "Remove git fetch/clone progress"),
            (r"^hint: [^\n]+\n", "", "Remove git hint lines"),
            (r"^(commit )([0-9a-f]{8})[0-9a-f]{32}\b", r"\1\2", "Shorten git commit SHAs"),
        ])

        # ─── 5. Secrets, Auth & Network Patterns (8 patterns) ────
        self.patterns.extend([
            (r"data:[a-zA-Z0-9.+/-]+;base64,[A-Za-z0-9+/=]{40,}", "[data-uri]", "Collapse base64 data URIs"),
            (r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b", "[jwt]", "Collapse JWT tokens"),
            (r"Bearer\s+[A-Za-z0-9._~+/=-]{20,}", "Bearer [token]", "Collapse Bearer auth tokens"),
            (r"\b(?:AKIA[0-9A-Z]{16}|sk-[a-zA-Z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,})\b", "[secret]", "Scrub API keys and tokens"),
            (r"[?&](?:utm_[a-z]+|fbclid|gclid|mc_cid|mc_eid|ref_src)=[^&\s]+", "", "Strip URL tracking parameters"),
            (r"(\?[^\s#]{40,})", "?[query]", "Truncate long URL query strings"),
            (r"\b(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\b", "[mac]", "Collapse MAC addresses"),
            (r"\b(?:[0-9a-fA-F]{1,4}:){4,7}[0-9a-fA-F]{1,4}\b", "[ipv6]", "Collapse IPv6 addresses"),
        ])

        # ─── 6. Path Patterns (13 patterns) ──────────────────────
        self.patterns.extend([
            (r"/home/y7/projects/", "~/p/", "Collapse projects path"),
            (r"/home/y7/", "~/", "Collapse y7 home path"),
            (r"/Users/ai/", "~ai/", "Collapse AI user path"),
            (r"/mnt/user-data/", "/mnt/", "Collapse data mount"),
            (r"/data/data/com\.termux/files/home/", "~/", "Collapse Android Termux home"),
            (r"/data/data/com\.termux/files/usr/", "$PREFIX/", "Collapse Android Termux prefix"),
            (r"/home/\w+/", "~/", "Shorten Linux home paths"),
            (r"/Users/\w+/", "~/", "Shorten macOS home paths"),
            (r"C:\\Users\\[^\\\s]+\\", r"~\\", "Shorten Windows home paths"),
            (r"(?:[~/\w.-]+/)?lib/python\d+\.\d+/site-packages/", "<site-packages>/", "Collapse Python site-packages paths"),
            (r"(?:[~/\w.-]+/)?node_modules/", "<node_modules>/", "Collapse node_modules paths"),
            (r"([a-zA-Z0-9_-]{20,})/", lambda m: m.group(1)[:8] + ".../", "Shorten long dir names"),
            (r"/([a-zA-Z0-9_-]{15,}\.)", lambda m: "/" + m.group(1)[:10] + ".\u2026", "Shorten long filenames"),
        ])

        # ─── 7. Stack Trace & Error Patterns (10 patterns) ───────
        self.patterns.extend([
            (r"Traceback[^\n]*\n(?:  File [^\n]*\n(?:    [^\n]*\n)?)+", lambda m: self._compress_traceback(m.group(0)), "Compress Python tracebacks"),
            (r"(?:Error|TypeError|ReferenceError|SyntaxError):[^\n]*\n(?:\s+at\s+[^\n]+\n?){3,}", lambda m: self._compress_js_stack(m.group(0)), "Compress JS stack traces"),
            (r"^\s+at\s+[^\n]*(?:node:internal|node_modules)[^\n]*\n?", "", "Remove internal Node stack frames"),
            (r"^\s+at\s+.*?\(.*?\)", "", "Remove redundant stack frames"),
            (r"^(?:\t|    )at (?:java\.|javax\.|sun\.|jdk\.|org\.springframework\.)[^\n]+\n", "", "Remove internal JVM stack frames"),
            (r"^note: run with `RUST_BACKTRACE=1`[^\n]*\n?", "", "Remove Rust backtrace hint"),
            (r"^runtime\.[a-zA-Z0-9_.]+\([^\n]*\)\n\t[^\n]+/runtime/[^\n]+\n", "", "Remove Go runtime stack frames"),
            (r"During handling of the above exception, another exception occurred:", "[chained exception]", "Shorten chained exception banner"),
            (r"The above exception was the direct cause of the following exception:", "[caused by]", "Shorten exception cause banner"),
            (r'^  File "<frozen importlib\._bootstrap[^>]*>", line \d+, in [^\n]+\n', "", "Remove frozen importlib frames"),
        ])

        # ─── 8. JSON / Structured Data Patterns (8 patterns) ─────
        self.patterns.extend([
            (r"```json\n([\s\S]*?)```", lambda m: self._minify_json(m.group(1)), "Minify JSON blocks"),
            (r'"[^"]+":\s*(null|undefined|None|NaN)\s*,?\s*', "", "Remove null JSON values"),
            (r'"[^"]+":\s*\{\}\s*,?\s*', "", "Remove empty JSON objects"),
            (r'"[^"]+":\s*\[\]\s*,?\s*', "", "Remove empty JSON arrays"),
            (r'"[^"]+":\s*""\s*,?\s*', "", "Remove empty JSON strings"),
            (r'"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"', lambda m: f'{m.group(0)[:17]}..."', "Truncate JSON ISO timestamps"),
            (r'"[A-Za-z0-9+/=]{64,}"', '"[blob]"', "Collapse large JSON base64 blobs"),
            (r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b", "[uuid]", "Collapse UUIDs"),
        ])

        # ─── 9. Log & Telemetry Patterns (11 patterns) ───────────
        self.patterns.extend([
            (r"\b[a-f0-9]{64}\b", "[sha256]", "Collapse 64-char SHA-256 hashes"),
            (r"\b[a-f0-9]{40}\b", "[sha]", "Collapse 40-char SHA-1 hashes"),
            (r"\b[a-f0-9]{32}\b", "[hash]", "Collapse 32-char MD5 hashes"),
            (r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[,.]\d{3,6}", lambda m: m.group(0)[:19], "Shorten log millisecond timestamps"),
            (r"(\d{2}:\d{2}:\d{2})\.\d{3,9}(?:Z|[+-]\d{2}:?\d{2})?", r"\1", "Trim subsecond timestamp tails"),
            (r"req-[a-zA-Z0-9_-]{6,}", "[req-id]", "Collapse request IDs"),
            (r"(?:trace|span|corr|correlation)[-_]?id[=:]\s*[a-zA-Z0-9_-]{12,}", "[trace-id]", "Collapse trace/correlation IDs"),
            (r"report-\d{4}-\d{2}-\d{2}-\d{3,}", "[report-id]", "Collapse report IDs"),
            (r"session-[a-zA-Z0-9_-]{8,}", "[session]", "Collapse session IDs"),
            (r"User-Agent:\s*Mozilla/5\.0[^\n]{20,}", "User-Agent: [browser]", "Shorten verbose User-Agent headers"),
            (r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", "[ip]", "Collapse IPv4 addresses"),
        ])

        # ─── 10. Table & Markdown Formatting Patterns (8 patterns)
        self.patterns.extend([
            (r"^[+\-=|]{4,}\n", "", "Remove ASCII table borders"),
            (r"\|([^\n]{80,})\|", lambda m: self._compress_wide_row(m.group(0)), "Compress wide table rows"),
            (r"^\|[\s|]+\|\n", "", "Remove empty table rows"),
            (r"^[─━═┄┅┈┉┬┴┼├┤┌┐└┘]{4,}\n?", "", "Remove Unicode box-drawing dividers"),
            (r"^(?:[-*_]\s*){4,}$\n?", "", "Remove Markdown horizontal rules"),
            (r"\|\s{2,}([^|\n]+?)\s{2,}(?=\|)", r"| \1 ", "Trim padded table cells"),
            (r"^[#*~=]{10,}$\n?", "", "Remove decorative ASCII banners"),
            (r"<!--[\s\S]*?-->", "", "Remove HTML comments"),
        ])

        # ─── 11. Repeating & Whitespace Noise Patterns (8 patterns)
        self.patterns.extend([
            (
                r"^([^\n]{10,})\n(?:\1\n){2,}",
                lambda m: f"{m.group(1)}\n[... repeated {m.group(0).count(chr(10)) - 1} more times]\n",
                "Collapse repeated identical lines",
            ),
            (r"^\s*[\^~]{6,}\s*$\n?", "", "Remove diagnostic caret underlines"),
            (r"\n{3,}", "\n\n", "Collapse multiple blank lines"),
            (r" {2,}", " ", "Collapse multiple spaces"),
            (r"[ \t]+$", "", "Trim trailing whitespace"),
            (r"<[^>]+>", " ", "Remove HTML tags (keep text spacing)"),
            (r"\s+", " ", "Collapse multiple whitespace"),
            (r"(\b\w+\s+)\1{2,}", lambda m: m.group(1), "Remove triplicate repeated words"),
            (r"\b(\d{10,})\b", lambda m: f"{m.group(1)[:3]}...{m.group(1)[-3:]}", "Shorten large numbers (10+ digits)"),
        ])

        self.patterns_loaded = len(self.patterns)

    def compress(self, text: str, *, preserve_newlines: bool = False) -> dict:
        """Compress text using all loaded patterns.

        Set ``preserve_newlines=True`` to skip prose-only patterns that flatten
        newlines or strip angle-bracket tokens (ideal for CLI/log/diff output).
        """
        if not text:
            return {
                "original_size": 0,
                "compressed_size": 0,
                "ratio": 0,
                "text": "",
                "patterns_applied": 0,
            }

        original_size = len(text)
        compressed = text
        patterns_applied = 0

        for pattern, replacement, _name in self.patterns:
            if preserve_newlines and pattern in self.PROSE_ONLY_PATTERNS:
                continue
            try:
                flags = (
                    re.MULTILINE
                    if isinstance(pattern, str) and ("^" in pattern or "$" in pattern or r"\n" in pattern)
                    else 0
                )
                new_text = re.sub(pattern, replacement, compressed, flags=flags)
                if new_text != compressed:
                    patterns_applied += 1
                compressed = new_text
            except Exception:
                pass

        if preserve_newlines:
            lines = [re.sub(r"[ \t]{2,}", " ", ln).rstrip() for ln in compressed.splitlines()]
            compressed = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()

        compressed_size = len(compressed)
        ratio = 0
        if original_size > 0:
            ratio = round((1 - compressed_size / original_size) * 100, 1)

        return {
            "original_size": original_size,
            "compressed_size": compressed_size,
            "ratio": ratio,
            "text": compressed,
            "patterns_applied": patterns_applied,
            "savings": f"{ratio}% ({original_size - compressed_size} chars)",
        }

    def _compress_traceback(self, tb: str) -> str:
        lines = tb.strip().split("\n")
        if len(lines) <= 4:
            return tb
        first = lines[0]
        last = lines[-1]
        return f"{first}\n  ... ({len(lines) - 2} frames omitted) ...\n{last}\n"

    def _compress_js_stack(self, stack: str) -> str:
        lines = stack.strip().split("\n")
        if len(lines) <= 3:
            return stack
        return f"{lines[0]}\n  ... ({len(lines) - 2} frames) ...\n"

    def _minify_json(self, text: str) -> str:
        try:
            parsed = json.loads(text)
            return json.dumps(parsed, separators=(",", ":"))
        except Exception:
            return text[:500]

    def _compress_wide_row(self, row: str) -> str:
        cols = row.split("|")
        if len(cols) <= 4:
            return row
        return f"|{cols[1].strip()}|...|{cols[-2].strip()}|"
