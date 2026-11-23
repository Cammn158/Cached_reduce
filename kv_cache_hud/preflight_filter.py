from __future__ import annotations

import json
import os
import re
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import project_root_dir

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")

SECRET_PATTERNS: Tuple[Tuple[str, str, re.Pattern[str]], ...] = (
    ("SECRET_ANTHROPIC_KEY", "Anthropic API Key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}\b")),
    ("SECRET_OPENAI_KEY", "OpenAI API Key", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_\-]{24,}\b")),
    ("SECRET_GOOGLE_KEY", "Google API Key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("SECRET_GITHUB_TOKEN", "GitHub Token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("SECRET_AWS_KEY", "AWS Access Key ID", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "SECRET_PRIVATE_KEY",
        "Private Key PEM",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"),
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
    ("CTX_EXPLOIT", "Từ khóa khai thác lỗ hổng (cần nêu rõ ngữ cảnh phòng thủ/vá lỗi)", re.compile(r"\b(?:exploit|shellcode|reverse\s+shell|privilege\s+escalation)\b", re.IGNORECASE)),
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
    r"(?:^|[\\/])(?:\.env(?:\.[^\\/\s]+)?|id_rsa|id_ed25519|credentials\.json|secrets?\.(?:json|ya?ml|toml)|[^\\/\s]+\.pem|[^\\/\s]+\.key)$",
    re.IGNORECASE,
)


def normalize_text(text: str) -> str:
    if not text:
        return ""
    cleaned = _ZERO_WIDTH_RE.sub("", text)
    return unicodedata.normalize("NFKC", cleaned)


def is_anthropic_model(model_name: str) -> bool:
    low = (model_name or "").lower()
    return any(tok in low for tok in ("claude", "anthropic", "sonnet", "opus", "haiku"))


@dataclass
class FilterConfig:
    mode: str = "standard"  # standard | strict | audit
    auto_strict_anthropic: bool = True
    block_secrets: bool = True
    block_aup_hard: bool = True
    warn_sensitive_context: bool = True
    warn_prompt_injection: bool = True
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
        defaults = asdict(cls())
        merged = {k: raw.get(k, v) for k, v in defaults.items()}
        if merged["mode"] not in ("standard", "strict", "audit"):
            merged["mode"] = "standard"
        for k in ("custom_block_terms", "custom_warn_terms", "allowlist_terms"):
            val = merged.get(k)
            merged[k] = [str(x).strip() for x in val if str(x).strip()] if isinstance(val, list) else []
        for k in ("auto_strict_anthropic", "block_secrets", "block_aup_hard", "warn_sensitive_context", "warn_prompt_injection"):
            merged[k] = bool(merged.get(k, defaults[k]))
        return cls(**merged)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)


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
        env_dir = os.environ.get("HUD_FILTER_DIR")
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
        for key in (
            "auto_strict_anthropic",
            "block_secrets",
            "block_aup_hard",
            "warn_sensitive_context",
            "warn_prompt_injection",
        ):
            if key in updates:
                setattr(cfg, key, bool(updates[key]))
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

        low_norm = scan_text.lower()
        for term in cfg.custom_block_terms:
            if term.lower() in low_norm:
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
            if term.lower() in low_norm:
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
            return {"decision": "PASS", "findings": []}
        findings: List[Dict[str, Any]] = []

        for key in ("Path", "AbsolutePath", "TargetFile", "file_path"):
            val = str(args.get(key) or "").strip()
            if val and SENSITIVE_FILE_RE.search(val):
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

        cmd = str(args.get("CommandLine") or args.get("command") or "")
        if cmd:
            cmd_res = self.evaluate(cmd, model_name=model_name, source="tool_hook", record_event=True)
            findings.extend(cmd_res["findings"])

        decision = "PASS"
        if any(f["severity"] == "BLOCK" for f in findings):
            decision = "BLOCK"
        elif findings:
            decision = "WARN"
        return {"decision": decision, "findings": findings}

    def _append_event(self, event: Dict[str, Any]) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
            self._trim_log_if_needed()
        except OSError:
            pass

    def _trim_log_if_needed(self, max_lines: int = 120) -> None:
        try:
            if not self.log_path.exists() or self.log_path.stat().st_size < 40_000:
                return
            lines = self.log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            if len(lines) > max_lines:
                self.log_path.write_text("\n".join(lines[-max_lines:]) + "\n", encoding="utf-8")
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
