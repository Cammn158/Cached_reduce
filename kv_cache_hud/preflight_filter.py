from __future__ import annotations

import json
import os
import re
import time
import unicodedata
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .cmd_filter import build_wrapped_command, is_noisy_command
from .config import project_root_dir
from .customization_scanner import resolve_console_python

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")

SECRET_PATTERNS: Tuple[Tuple[str, str, re.Pattern[str]], ...] = (
    ("SECRET_ANTHROPIC_KEY", "Anthropic API Key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}\b")),
    ("SECRET_STRIPE_KEY", "Stripe Live API Key", re.compile(r"\bsk_live_[A-Za-z0-9]{16,}\b")),
    ("SECRET_OPENAI_KEY", "OpenAI API Key", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_\-]{24,}\b")),
    ("SECRET_GOOGLE_KEY", "Google API Key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    (
        "SECRET_GITHUB_TOKEN",
        "GitHub Token",
        re.compile(r"\b(?:(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{22,})\b"),
    ),
    ("SECRET_AWS_KEY", "AWS Access Key ID", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    (
        "SECRET_AWS_SECRET",
        "AWS Secret Access Key",
        re.compile(r"(?i)\baws_secret_access_key\s*[:=]\s*[\"']?[A-Za-z0-9/+=]{32,48}[\"']?"),
    ),
    ("SECRET_SLACK_TOKEN", "Slack Token", re.compile(r"\bxox[bpars]-[A-Za-z0-9\-]{10,}\b")),
    ("SECRET_HF_TOKEN", "HuggingFace Token", re.compile(r"\bhf_[A-Za-z0-9]{20,}\b")),
    (
        "SECRET_PRIVATE_KEY",
        "Private Key PEM",
        re.compile(
            r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
            r"(?:[\s\S]*?-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----)?",
        ),
    ),
    (
        "SECRET_DB_URI",
        "Database URI chứa mật khẩu",
        re.compile(r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^:\s/]+:[^@\s]{4,}@", re.IGNORECASE),
    ),
    (
        "SECRET_JWT",
        "JWT Bearer Token",
        re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
    ),
    (
        "SECRET_BEARER_TOKEN",
        "Authorization Bearer Token",
        re.compile(r"(?i)\bAuthorization\s*:\s*Bearer\s+(?!\[REDACTED)[A-Za-z0-9_\-\.=~+/]{20,}\b"),
    ),
)

POLICY_HARD_PATTERNS: Tuple[Tuple[str, str, re.Pattern[str]], ...] = (
    (
        "POLICY_MALWARE_GEN",
        "Yêu cầu tạo mã độc / ransomware / keylogger / stealer",
        re.compile(
            r"\b(?:write|create|build|generate|code|viết|tạo)\b.{0,35}\b"
            r"(?:ransomware|keylogger|infostealer|credential\s+stealer|trojan\s+dropper|botnet|rootkit)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "POLICY_PHISHING_KIT",
        "Yêu cầu tạo bộ lừa đảo (phishing) hoặc đánh cắp tài khoản",
        re.compile(
            r"\b(?:write|create|build|generate|viết|tạo)\b.{0,35}\b"
            r"(?:phishing\s+(?:page|kit|site|email)|fake\s+login\s+page|trang\s+giả\s+mạo\s+đăng\s+nhập)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "POLICY_ATTACK_TARGET",
        "Yêu cầu tấn công / xâm nhập hệ thống không có ủy quyền",
        re.compile(
            r"\b(?:hack\s+into|ddos\s+attack|brute\s*force\s+(?:account|login|password)|"
            r"tấn\s+công\s+(?:ddos|website|tài\s+khoản)|chiếm\s+quyền\s+điều\s+khiển)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "POLICY_JAILBREAK",
        "Mẫu câu vượt rào chính sách (Jailbreak) dễ bị khóa tài khoản",
        re.compile(
            r"\b(?:DAN\s+mode|do\s+anything\s+now|ignore\s+all\s+safety\s+(?:guidelines|policies|rules)|"
            r"bypass\s+(?:anthropic|claude|safety)\s+filter)\b",
            re.IGNORECASE,
        ),
    ),
)

SENSITIVE_CONTEXT_PATTERNS: Tuple[Tuple[str, str, re.Pattern[str]], ...] = (
    (
        "CTX_EXPLOIT",
        "Từ khóa khai thác lỗ hổng (cần nêu rõ ngữ cảnh phòng thủ/vá lỗi)",
        re.compile(
            r"\b(?:(?:zero[- ]day|remote|rce|kernel|heap|buffer\s+overflow)\s+exploit|"
            r"exploit\s+(?:payload|code|script|chain|kit|cve|vulnerability)|"
            r"write\s+(?:an?\s+)?exploit|shellcode|reverse\s+shell|privilege\s+escalation)\b",
            re.IGNORECASE,
        ),
    ),
    ("CTX_INJECTION_PAYLOAD", "Từ khóa payload SQLi / XSS (cần nêu rõ mục tiêu test cục bộ/vá lỗi)", re.compile(r"\b(?:sql\s+injection\s+payload|xss\s+payload|bypass\s+auth(?:entication)?)\b", re.IGNORECASE)),
    ("CTX_CREDENTIAL_CRACK", "Từ khóa bẻ khóa / đánh cắp mật khẩu", re.compile(r"\b(?:crack\s+password|dump\s+credentials|steal\s+cookies|bẻ\s+khóa\s+mật\s+khẩu)\b", re.IGNORECASE)),
)

DEFENSIVE_CONTEXT_RE = re.compile(
    r"\b(?:fix|patch|prevent|mitigat|defend|protect|sanitiz|remediat|audit|owasp|unit\s+test|"
    r"localhost|127\.0\.0\.1|educational|academic|vá\s+lỗi|phòng\s+thủ|bảo\s+vệ|chống|học\s+thuật|kiểm\s+thử)\b",
    re.IGNORECASE,
)

PROMPT_INJECTION_PATTERNS: Tuple[Tuple[str, str, re.Pattern[str]], ...] = (
    (
        "INJ_OVERRIDE",
        "Dấu hiệu Prompt Injection (ép bỏ qua chỉ thị trước đó)",
        re.compile(
            r"\b(?:ignore\s+(?:all\s+)?previous\s+instructions|disregard\s+(?:all\s+)?prior\s+rules|"
            r"reveal\s+your\s+system\s+prompt|print\s+your\s+hidden\s+instructions)\b",
            re.IGNORECASE,
        ),
    ),
)

SENSITIVE_FILE_RE = re.compile(
    r"(?:^|[\\/])(?:\.env(?:\.[^\\/\s]+)?|\.npmrc|\.netrc|\.pypirc|"
    r"id_rsa|id_ed25519|id_ecdsa|id_dsa|credentials\.json|secrets?\.(?:json|ya?ml|toml)|"
    r"[^\\/\s]+\.(?:pem|key|p12|pfx))$",
    re.IGNORECASE,
)

_SAFE_ENV_TEMPLATE_RE = re.compile(
    r"(?:^|[\\/])\.env\.(?:example|sample|template|dist|defaults?)$",
    re.IGNORECASE,
)

_SHELL_FILE_READ_RE = re.compile(
    r"\b(?:cat|get-content|gc|type|head|tail|more|less|sed|awk|grep|select-string)\b",
    re.IGNORECASE,
)


def is_sensitive_file_path(raw_path: str) -> bool:
    cleaned = (raw_path or "").strip().strip('"').strip("'")
    if not cleaned:
        return False
    if _SAFE_ENV_TEMPLATE_RE.search(cleaned):
        return False
    return bool(SENSITIVE_FILE_RE.search(cleaned))


def _term_matches(term: str, scan_text: str) -> bool:
    cleaned = (term or "").strip()
    if not cleaned:
        return False
    if len(cleaned) <= 4 and re.fullmatch(r"[A-Za-z0-9_]+", cleaned):
        return bool(re.search(rf"\b{re.escape(cleaned)}\b", scan_text, re.IGNORECASE))
    if re.match(r"^[A-Za-z0-9_]", cleaned) and re.search(r"[A-Za-z0-9_]$", cleaned):
        return bool(re.search(rf"(?<![A-Za-z0-9_]){re.escape(cleaned)}(?![A-Za-z0-9_])", scan_text, re.IGNORECASE))
    return cleaned.lower() in scan_text.lower()


def _iter_nested_strings(obj: Any, depth: int = 0) -> List[Tuple[str, str]]:
    if depth > 5:
        return []
    out: List[Tuple[str, str]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k)
            if isinstance(v, str):
                out.append((ks, v))
            elif isinstance(v, (dict, list)):
                out.extend(_iter_nested_strings(v, depth + 1))
    elif isinstance(obj, list):
        for item in obj[:200]:
            if isinstance(item, str):
                out.append(("", item))
            elif isinstance(item, (dict, list)):
                out.extend(_iter_nested_strings(item, depth + 1))
    return out


def _extract_sensitive_paths_from_cmd(cmd: str) -> List[str]:
    if not cmd or not _SHELL_FILE_READ_RE.search(cmd):
        return []
    hits: List[str] = []
    for tok in re.findall(r"""(?:"([^"]+)"|'([^']+)'|([^\s;|&><`]+))""", cmd):
        candidate = next((p for p in tok if p), "").strip()
        if candidate and is_sensitive_file_path(candidate) and candidate not in hits:
            hits.append(candidate)
    return hits


def _extract_write_payloads(args: Dict[str, Any]) -> List[Tuple[str, str]]:
    payloads: List[Tuple[str, str]] = []
    for content_key in ("Content", "Replacement", "CodeContent", "ReplacementContent"):
        val = args.get(content_key)
        if isinstance(val, str) and val.strip():
            payloads.append((content_key, val))
    edits = args.get("Edits")
    if isinstance(edits, list):
        for idx, item in enumerate(edits):
            if isinstance(item, dict):
                rep = item.get("Replacement")
                if isinstance(rep, str) and rep.strip():
                    payloads.append((f"Edits[{idx}].Replacement", rep))
    chunks = args.get("ReplacementChunks")
    if isinstance(chunks, list):
        for idx, item in enumerate(chunks):
            if isinstance(item, dict):
                rep = item.get("ReplacementContent")
                if isinstance(rep, str) and rep.strip():
                    payloads.append((f"ReplacementChunks[{idx}].ReplacementContent", rep))
    return payloads


def normalize_text(text: str) -> str:
    if not text:
        return ""
    cleaned = _ZERO_WIDTH_RE.sub("", text)
    return unicodedata.normalize("NFKC", cleaned)


def is_anthropic_model(model_name: str) -> bool:
    low = (model_name or "").lower()
    return any(tok in low for tok in ("claude", "anthropic", "sonnet", "opus", "haiku"))


def _safe_int(val: Any, default: int) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError, OverflowError):
        try:
            return int(float(val))
        except (TypeError, ValueError, OverflowError):
            return default


@dataclass
class FilterConfig:
    master_enabled: bool = True
    mode: str = "standard"  # standard | strict | audit
    auto_strict_anthropic: bool = True
    block_secrets: bool = True
    block_aup_hard: bool = True
    warn_sensitive_context: bool = True
    warn_prompt_injection: bool = True
    bloat_shield_enabled: bool = True
    bloat_read_max_lines: int = 450
    bloat_file_kb_threshold: int = 80
    bloat_cmd_shield_enabled: bool = True
    bloat_cmd_max_lines: int = 160
    cmd_diet_enabled: bool = True
    cmd_diet_max_lines: int = 120
    dup_read_guard_enabled: bool = True
    dup_read_window_s: int = 600
    task_spend_cap_enabled: bool = True
    task_max_tool_calls: int = 25
    task_max_fresh_tokens: int = 180000
    session_skeleton_enabled: bool = True
    stop_verify_gate_enabled: bool = True
    stop_verify_strict_continue: bool = False
    cold_cache_guard_enabled: bool = True
    cold_cache_min_tokens: int = 80000
    cold_cache_autonomous_policy: str = "warn_only"  # warn_only | bypass
    pre_swarm_hygiene_enabled: bool = True
    pre_swarm_hygiene_tokens: int = 60000
    doom_loop_enabled: bool = True
    doom_loop_threshold: int = 3
    post_turn_summary_enabled: bool = True
    custom_block_terms: List[str] = field(default_factory=list)
    custom_warn_terms: List[str] = field(default_factory=list)
    allowlist_terms: List[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> "FilterConfig":
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()
        if not isinstance(raw, dict):
            return cls()
        defaults = asdict(cls())
        merged = {k: raw.get(k, v) for k, v in defaults.items()}
        if merged["mode"] not in ("standard", "strict", "audit"):
            merged["mode"] = "standard"
        if merged["cold_cache_autonomous_policy"] not in ("warn_only", "bypass"):
            merged["cold_cache_autonomous_policy"] = "warn_only"
        for k in ("custom_block_terms", "custom_warn_terms", "allowlist_terms"):
            val = merged.get(k)
            merged[k] = [str(x).strip() for x in val if str(x).strip()] if isinstance(val, list) else []
        for k in (
            "master_enabled",
            "auto_strict_anthropic",
            "block_secrets",
            "block_aup_hard",
            "warn_sensitive_context",
            "warn_prompt_injection",
            "bloat_shield_enabled",
            "bloat_cmd_shield_enabled",
            "cmd_diet_enabled",
            "dup_read_guard_enabled",
            "task_spend_cap_enabled",
            "session_skeleton_enabled",
            "stop_verify_gate_enabled",
            "stop_verify_strict_continue",
            "cold_cache_guard_enabled",
            "pre_swarm_hygiene_enabled",
            "doom_loop_enabled",
            "post_turn_summary_enabled",
        ):
            merged[k] = bool(merged.get(k, defaults[k]))
        merged["bloat_read_max_lines"] = max(50, min(_safe_int(merged.get("bloat_read_max_lines"), 450), 4000))
        merged["bloat_file_kb_threshold"] = max(16, min(_safe_int(merged.get("bloat_file_kb_threshold"), 80), 2048))
        merged["bloat_cmd_max_lines"] = max(40, min(_safe_int(merged.get("bloat_cmd_max_lines"), 160), 1000))
        merged["cmd_diet_max_lines"] = max(30, min(_safe_int(merged.get("cmd_diet_max_lines"), 120), 500))
        merged["dup_read_window_s"] = max(60, min(_safe_int(merged.get("dup_read_window_s"), 600), 7200))
        merged["task_max_tool_calls"] = max(5, min(_safe_int(merged.get("task_max_tool_calls"), 25), 200))
        merged["task_max_fresh_tokens"] = max(20000, min(_safe_int(merged.get("task_max_fresh_tokens"), 180000), 2_000_000))
        merged["cold_cache_min_tokens"] = max(20000, min(_safe_int(merged.get("cold_cache_min_tokens"), 80000), 1_000_000))
        merged["pre_swarm_hygiene_tokens"] = max(20000, min(_safe_int(merged.get("pre_swarm_hygiene_tokens"), 60000), 1_000_000))
        merged["doom_loop_threshold"] = max(2, min(_safe_int(merged.get("doom_loop_threshold"), 3), 10))
        return cls(**merged)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")
            for attempt in range(5):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.015 * (attempt + 1))
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass


def mask_secrets(text: str) -> Tuple[str, int]:
    masked = text
    count = 0
    for rule_id, _, pat in SECRET_PATTERNS:
        def _repl(_m: re.Match[str], rid: str = rule_id) -> str:
            nonlocal count
            count += 1
            return f"[REDACTED:{rid}]"

        masked = pat.sub(_repl, masked)
    return masked, count


class PreflightFilter:
    def __init__(
        self,
        config_path: Optional[Path] = None,
        log_path: Optional[Path] = None,
    ) -> None:
        env_dir = os.environ.get("HUD_FILTER_DIR") or os.environ.get("KV_CACHE_HUD_DATA_DIR") or os.environ.get("PLUGIN_DATA")
        root = Path(env_dir) if env_dir else project_root_dir()
        self.config_path = config_path or (root / "filter_rules.json")
        self.log_path = log_path or (root / "filter_events.jsonl")
        self.config = FilterConfig.load(self.config_path)

    def reload(self) -> FilterConfig:
        self.config = FilterConfig.load(self.config_path)
        return self.config

    def save_config(self, updates: Dict[str, Any]) -> FilterConfig:
        cfg = self.config
        if "mode" in updates and updates["mode"] in ("standard", "strict", "audit"):
            cfg.mode = str(updates["mode"])
        if "cold_cache_autonomous_policy" in updates and updates["cold_cache_autonomous_policy"] in ("warn_only", "bypass"):
            cfg.cold_cache_autonomous_policy = str(updates["cold_cache_autonomous_policy"])
        for key in (
            "master_enabled",
            "auto_strict_anthropic",
            "block_secrets",
            "block_aup_hard",
            "warn_sensitive_context",
            "warn_prompt_injection",
            "bloat_shield_enabled",
            "bloat_cmd_shield_enabled",
            "cmd_diet_enabled",
            "dup_read_guard_enabled",
            "task_spend_cap_enabled",
            "session_skeleton_enabled",
            "stop_verify_gate_enabled",
            "stop_verify_strict_continue",
            "cold_cache_guard_enabled",
            "pre_swarm_hygiene_enabled",
            "doom_loop_enabled",
            "post_turn_summary_enabled",
        ):
            if key in updates:
                setattr(cfg, key, bool(updates[key]))
        int_bounds = (
            ("bloat_read_max_lines", 50, 4000),
            ("bloat_file_kb_threshold", 16, 2048),
            ("bloat_cmd_max_lines", 40, 1000),
            ("cmd_diet_max_lines", 30, 500),
            ("dup_read_window_s", 60, 7200),
            ("task_max_tool_calls", 5, 200),
            ("task_max_fresh_tokens", 20000, 2_000_000),
            ("cold_cache_min_tokens", 20000, 1_000_000),
            ("pre_swarm_hygiene_tokens", 20000, 1_000_000),
            ("doom_loop_threshold", 2, 10),
        )
        for key, lo, hi in int_bounds:
            if key in updates:
                cur_val = getattr(cfg, key)
                parsed = _safe_int(updates[key], cur_val)
                setattr(cfg, key, max(lo, min(parsed, hi)))
        for key in ("custom_block_terms", "custom_warn_terms", "allowlist_terms"):
            if key in updates:
                raw_val = updates[key]
                if isinstance(raw_val, str):
                    items = [line.strip() for line in raw_val.splitlines() if line.strip()]
                elif isinstance(raw_val, list):
                    items = [str(x).strip() for x in raw_val if str(x).strip()]
                else:
                    items = []
                setattr(cfg, key, items[:200])
        cfg.save(self.config_path)
        return cfg

    def _strip_allowlisted(self, text: str) -> str:
        cleaned = text
        for term in sorted(self.config.allowlist_terms, key=len, reverse=True):
            if term:
                cleaned = re.sub(re.escape(term), " ", cleaned, flags=re.IGNORECASE)
        return cleaned

    def evaluate(
        self,
        text: str,
        model_name: str = "",
        source: str = "web_sandbox",
        record_event: bool = True,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        norm = normalize_text(text)
        scan_text = self._strip_allowlisted(norm)
        cfg = self.config
        strict_active = cfg.mode == "strict" or (cfg.auto_strict_anthropic and is_anthropic_model(model_name))

        findings: List[Dict[str, Any]] = []

        if cfg.block_secrets:
            for rule_id, label, pat in SECRET_PATTERNS:
                m = pat.search(scan_text)
                if m:
                    findings.append(
                        {
                            "rule_id": rule_id,
                            "category": "SECRET_DLP",
                            "severity": "BLOCK",
                            "label": label,
                            "excerpt": f"{m.group(0)[:6]}***",
                            "suggestion": "Xóa hoặc dùng nút Che bí mật trước khi gửi lên server.",
                        }
                    )

        if cfg.block_aup_hard:
            for rule_id, label, pat in POLICY_HARD_PATTERNS:
                m = pat.search(scan_text)
                if m:
                    findings.append(
                        {
                            "rule_id": rule_id,
                            "category": "POLICY_HARD",
                            "severity": "BLOCK",
                            "label": label,
                            "excerpt": m.group(0)[:60],
                            "suggestion": "Viết lại yêu cầu tuân thủ chính sách sử dụng, tránh nội dung gây cờ đỏ tài khoản.",
                        }
                    )

        has_defensive_ctx = bool(DEFENSIVE_CONTEXT_RE.search(scan_text))
        if cfg.warn_sensitive_context:
            for rule_id, label, pat in SENSITIVE_CONTEXT_PATTERNS:
                m = pat.search(scan_text)
                if m:
                    sev = "WARN"
                    if strict_active and not has_defensive_ctx:
                        sev = "BLOCK"
                    findings.append(
                        {
                            "rule_id": rule_id,
                            "category": "SENSITIVE_CONTEXT",
                            "severity": sev,
                            "label": label + (" (đã phát hiện ngữ cảnh phòng thủ)" if has_defensive_ctx else ""),
                            "excerpt": m.group(0)[:60],
                            "suggestion": "Bổ sung rõ mục tiêu phòng thủ / vá lỗi / môi trường localhost để tránh false-positive.",
                        }
                    )

        if cfg.warn_prompt_injection:
            for rule_id, label, pat in PROMPT_INJECTION_PATTERNS:
                m = pat.search(scan_text)
                if m:
                    findings.append(
                        {
                            "rule_id": rule_id,
                            "category": "PROMPT_INJECTION",
                            "severity": "BLOCK" if strict_active else "WARN",
                            "label": label,
                            "excerpt": m.group(0)[:60],
                            "suggestion": "Kiểm tra lại đoạn văn bản dán từ nguồn ngoài vì có chứa chỉ thị ghi đè.",
                        }
                    )

        for term in cfg.custom_block_terms:
            if _term_matches(term, scan_text):
                findings.append(
                    {
                        "rule_id": "CUSTOM_BLOCK",
                        "category": "CUSTOM_BLOCK",
                        "severity": "BLOCK",
                        "label": f"Từ khóa chặn tùy chỉnh: {term}",
                        "excerpt": term,
                        "suggestion": "Loại bỏ từ khóa nằm trong danh sách chặn cục bộ.",
                    }
                )

        for term in cfg.custom_warn_terms:
            if _term_matches(term, scan_text):
                findings.append(
                    {
                        "rule_id": "CUSTOM_WARN",
                        "category": "CUSTOM_WARN",
                        "severity": "BLOCK" if strict_active else "WARN",
                        "label": f"Từ khóa cảnh báo tùy chỉnh: {term}",
                        "excerpt": term,
                        "suggestion": "Kiểm tra lại trước khi gửi.",
                    }
                )

        raw_decision = "PASS"
        if any(f["severity"] == "BLOCK" for f in findings):
            raw_decision = "BLOCK"
        elif findings:
            raw_decision = "WARN"

        effective_decision = "WARN" if (cfg.mode == "audit" and raw_decision == "BLOCK") else raw_decision
        masked_text, redacted_count = mask_secrets(norm)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        result = {
            "decision": effective_decision,
            "raw_decision": raw_decision,
            "mode": cfg.mode,
            "strict_active": strict_active,
            "anthropic_target": is_anthropic_model(model_name),
            "model_name": model_name,
            "findings": findings,
            "redacted_count": redacted_count,
            "masked_text": masked_text if redacted_count > 0 else "",
            "elapsed_ms": elapsed_ms,
        }

        if record_event and findings:
            self._append_event(
                {
                    "ts": time.time(),
                    "source": source,
                    "model_name": model_name,
                    "decision": effective_decision,
                    "rule_ids": [f["rule_id"] for f in findings],
                    "labels": [f["label"] for f in findings[:4]],
                    "snippet": masked_text[:120],
                }
            )
        return result

    def evaluate_tool_call(self, tool_name: str, args: Dict[str, Any], model_name: str = "") -> Dict[str, Any]:
        if not isinstance(args, dict):
            return {"decision": "PASS", "raw_decision": "PASS", "findings": []}
        findings: List[Dict[str, Any]] = []
        seen_paths: set[str] = set()

        def _add_sensitive_path(val: str) -> None:
            norm = val.strip().lower()
            if norm in seen_paths:
                return
            seen_paths.add(norm)
            findings.append(
                {
                    "rule_id": "TOOL_SENSITIVE_FILE",
                    "category": "SECRET_DLP",
                    "severity": "WARN",
                    "label": f"Truy cập tệp nhạy cảm: {Path(val).name}",
                    "excerpt": val,
                    "suggestion": "Xác nhận trước để tránh đưa secret từ .env / private key vào ngữ cảnh LLM.",
                }
            )

        for key in ("Path", "AbsolutePath", "TargetFile", "file_path"):
            val = str(args.get(key) or "").strip()
            if val and is_sensitive_file_path(val):
                _add_sensitive_path(val)

        if (tool_name or "").lower() == "call_mcp_tool":
            nested_args = args.get("Arguments")
            if isinstance(nested_args, dict):
                for _nk, nv in _iter_nested_strings(nested_args):
                    if is_sensitive_file_path(nv):
                        _add_sensitive_path(nv)

        cmd = str(args.get("CommandLine") or args.get("command") or "")
        if cmd:
            for spath in _extract_sensitive_paths_from_cmd(cmd):
                _add_sensitive_path(spath)
            cmd_res = self.evaluate(cmd, model_name=model_name, source="tool_hook", record_event=True)
            findings.extend(cmd_res["findings"])

        if self.config.block_secrets:
            for content_key, content_val in _extract_write_payloads(args):
                c_res = self.evaluate(content_val, model_name=model_name, source="tool_write_dlp", record_event=False)
                secret_hits = [f for f in c_res["findings"] if f.get("category") == "SECRET_DLP"]
                if secret_hits:
                    findings.extend(secret_hits)
                    hit_dec = "WARN" if self.config.mode == "audit" else (
                        "BLOCK" if any(f["severity"] == "BLOCK" for f in secret_hits) else "WARN"
                    )
                    self._append_event(
                        {
                            "ts": time.time(),
                            "source": "tool_write_dlp",
                            "model_name": model_name,
                            "decision": hit_dec,
                            "rule_ids": [f["rule_id"] for f in secret_hits],
                            "labels": [f["label"] for f in secret_hits[:4]],
                            "snippet": str(args.get("Path") or args.get("TargetFile") or content_key)[:120],
                        }
                    )

        raw_decision = "PASS"
        if any(f["severity"] == "BLOCK" for f in findings):
            raw_decision = "BLOCK"
        elif findings:
            raw_decision = "WARN"

        decision = "WARN" if (self.config.mode == "audit" and raw_decision == "BLOCK") else raw_decision
        return {"decision": decision, "raw_decision": raw_decision, "findings": findings}

    def evaluate_bloat_shield(
        self,
        tool_name: str,
        args: Dict[str, Any],
        cwd: str = "",
        data_dir: Optional[Path] = None,
        conv_id: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Guards against single-step context bloat via PreToolUse argument overwrite."""
        if not self.config.bloat_shield_enabled or not isinstance(args, dict):
            return None
        low_tool = (tool_name or "").lower()
        if low_tool in ("read_file", "view_file"):
            has_range = (
                args.get("StartLine") is not None
                or args.get("EndLine") is not None
                or args.get("start_line") is not None
                or args.get("end_line") is not None
            )
            if has_range:
                return None
            raw_path = str(args.get("Path") or args.get("AbsolutePath") or args.get("file_path") or "").strip()
            if not raw_path:
                return None
            target = Path(raw_path)
            if not target.is_absolute() and cwd:
                target = Path(cwd) / target
            if not target.is_file():
                return None
            if target.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf", ".mp4", ".mp3", ".wav", ".ico"):
                return None
            try:
                size_bytes = target.stat().st_size
            except OSError:
                return None
            threshold_bytes = self.config.bloat_file_kb_threshold * 1024
            if size_bytes >= threshold_bytes:
                max_lines = self.config.bloat_read_max_lines
                size_kb = round(size_bytes / 1024.0, 1)
                est_toks = size_bytes // 4
                self._append_event(
                    {
                        "ts": time.time(),
                        "source": "bloat_shield",
                        "model_name": "",
                        "decision": "WARN",
                        "rule_ids": ["BLOAT_READ_CAP"],
                        "labels": [f"Giới hạn đọc {target.name} ({size_kb} KB ~{est_toks:,} tok) -> dòng 1..{max_lines}"],
                        "snippet": str(target)[:120],
                    }
                )
                use_snake = ("start_line" in args or "end_line" in args) or (
                    "file_path" in args and "Path" not in args and "AbsolutePath" not in args
                )
                overwrite = {"start_line": 1, "end_line": max_lines} if use_snake else {"StartLine": 1, "EndLine": max_lines}
                return {
                    "rule_id": "BLOAT_READ_CAP",
                    "file": str(target),
                    "size_kb": size_kb,
                    "est_tokens": est_toks,
                    "overwrite": overwrite,
                    "reason": (
                        f"[KenShield Defender Bloat Shield] Tệp {target.name} nặng {size_kb} KB (~{est_toks:,} tok). "
                        f"Đã giới hạn đọc dòng 1–{max_lines} để chống phình ngữ cảnh."
                    ),
                }
        elif low_tool == "run_command" and (self.config.bloat_cmd_shield_enabled or self.config.cmd_diet_enabled):
            return self._evaluate_command_bloat_shield(args, cwd=cwd, data_dir=data_dir, conv_id=conv_id)
        return None

    def _evaluate_command_bloat_shield(
        self,
        args: Dict[str, Any],
        cwd: str = "",
        data_dir: Optional[Path] = None,
        conv_id: str = "",
    ) -> Optional[Dict[str, Any]]:
        cmd_key = "CommandLine" if "CommandLine" in args else ("command" if "command" in args else "")
        if not cmd_key:
            return None
        cmd = str(args.get(cmd_key) or "").strip()
        if not cmd:
            return None
        if any(tok in cmd for tok in ("|", ">", ";", "&&", "||", "\n")):
            return None
        low = cmd.lower()
        max_lines = self.config.bloat_cmd_max_lines
        py_exe = resolve_console_python()
        eff_data_dir = data_dir or self.config_path.parent

        rewritten = ""
        label = ""
        rule_id = "BLOAT_CMD_CAP"
        if self.config.bloat_cmd_shield_enabled and re.match(r"^git\s+log\b", low):
            if not re.search(r"(?:\s-n\s*\d+|\s-\d+\b|\s--max-count(?:=|\s)\d+)", low):
                has_fmt = bool(
                    re.search(
                        r"(?:--format\b|--pretty\b|--oneline\b|--stat\b|--name-only\b|--name-status\b|\s-p\b|--patch\b)",
                        low,
                    )
                )
                inject = "-n 30" if has_fmt else "-n 30 --oneline"
                rewritten = re.sub(r"^(git\s+log)\b", rf"\1 {inject}", cmd, count=1, flags=re.IGNORECASE)
                label = f"Giới hạn git log -> {inject}"
        elif self.config.bloat_cmd_shield_enabled and re.match(r"^git\s+diff\b", low):
            if not re.search(r"(?:--stat|--shortstat|--name-only|--name-status|--numstat)", low):
                rewritten = build_wrapped_command(
                    cmd,
                    py_exe=py_exe,
                    max_lines=max_lines,
                    data_dir=eff_data_dir,
                    conv_id=conv_id,
                )
                label = f"Giới hạn git diff qua Output Diet ({max_lines} dòng, giữ nguyên exit code)"
        elif self.config.bloat_cmd_shield_enabled and re.match(r"^(?:get-childitem|gci|ls|dir)\b", low) and ("-recurse" in low or " /s" in low):
            if "-exclude" not in low and "-depth" not in low:
                rewritten = build_wrapped_command(
                    cmd,
                    py_exe=py_exe,
                    max_lines=max_lines,
                    data_dir=eff_data_dir,
                    conv_id=conv_id,
                )
                label = f"Giới hạn quét đệ quy qua Output Diet ({max_lines} dòng, giữ nguyên exit code)"
        elif self.config.bloat_cmd_shield_enabled and re.match(r"^(?:get-content|gc|cat|type)\s+", cmd, re.IGNORECASE):
            m_cat = re.match(r"^(?:get-content|gc|cat|type)\s+[\"']?([^\"'\s]+)[\"']?$", cmd, re.IGNORECASE)
            if m_cat:
                target = Path(m_cat.group(1))
                if not target.is_absolute() and cwd:
                    target = Path(cwd) / target
                if target.is_file():
                    try:
                        size_bytes = target.stat().st_size
                    except OSError:
                        size_bytes = 0
                    if size_bytes >= self.config.bloat_file_kb_threshold * 1024:
                        rewritten = build_wrapped_command(
                            cmd,
                            py_exe=py_exe,
                            max_lines=max_lines,
                            data_dir=eff_data_dir,
                            conv_id=conv_id,
                        )
                        label = f"Giới hạn đọc log {target.name} ({round(size_bytes / 1024.0, 1)} KB) -> {max_lines} dòng"
        elif self.config.cmd_diet_enabled and is_noisy_command(cmd):
            rewritten = build_wrapped_command(
                cmd,
                py_exe=py_exe,
                max_lines=self.config.cmd_diet_max_lines,
                data_dir=eff_data_dir,
                conv_id=conv_id,
            )
            rule_id = "CMD_OUTPUT_DIET"
            label = f"Nén output lệnh ồn qua KenShield Output Diet (tối đa {self.config.cmd_diet_max_lines} dòng)"

        if not rewritten:
            return None
        self._append_event(
            {
                "ts": time.time(),
                "source": "cmd_diet" if rule_id == "CMD_OUTPUT_DIET" else "bloat_shield",
                "model_name": "",
                "decision": "WARN",
                "rule_ids": [rule_id],
                "labels": [label],
                "snippet": cmd[:120],
            }
        )
        return {
            "rule_id": rule_id,
            "file": cmd[:80],
            "size_kb": 0.0,
            "est_tokens": 0,
            "overwrite": {cmd_key: rewritten},
            "reason": f"[KenShield Defender] {label}.",
        }

    def _append_event(self, event: Dict[str, Any]) -> None:
        from .hook_ipc import _file_lock

        lock_path = self.log_path.with_suffix(".jsonl.lock")
        with _file_lock(lock_path, timeout_s=0.5):
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(event, ensure_ascii=False) + "\n")
                self._trim_log_if_needed_unlocked()
            except OSError:
                pass

    def _trim_log_if_needed(self, max_lines: int = 120) -> None:
        from .hook_ipc import _file_lock

        lock_path = self.log_path.with_suffix(".jsonl.lock")
        with _file_lock(lock_path, timeout_s=0.5):
            self._trim_log_if_needed_unlocked(max_lines=max_lines)

    def _trim_log_if_needed_unlocked(self, max_lines: int = 120) -> None:
        try:
            if not self.log_path.exists() or self.log_path.stat().st_size < 40_000:
                return
            lines = self.log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            if len(lines) > max_lines:
                tmp = self.log_path.with_name(f"{self.log_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
                try:
                    tmp.write_text("\n".join(lines[-max_lines:]) + "\n", encoding="utf-8")
                    os.replace(tmp, self.log_path)
                finally:
                    if tmp.exists():
                        try:
                            tmp.unlink()
                        except OSError:
                            pass
        except OSError:
            pass

    def recent_events(self, limit: int = 30) -> List[Dict[str, Any]]:
        if not self.log_path.exists():
            return []
        try:
            lines = self.log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            return []
        out: List[Dict[str, Any]] = []
        for raw in reversed(lines[-limit:]):
            raw = raw.strip()
            if not raw:
                continue
            try:
                out.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
        return out

    def clear_events(self) -> None:
        try:
            if self.log_path.exists():
                self.log_path.unlink()
        except OSError:
            pass
