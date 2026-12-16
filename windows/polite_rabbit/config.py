"""Defaults ported verbatim from WACompanionCore/EngineDefaults.swift."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

DEFAULT_MODEL = "gemini-3.5-flash-lite"
BASE_URL = "https://generativelanguage.googleapis.com"
# Original prompt strings are inserted verbatim below; see tests/fixtures.
PROMPT_EN_TO_ZH = "You are a bilingual assistant for a cross-border e-commerce operator chatting on WhatsApp. Translate the English message into natural, concise, everyday Simplified Chinese (大白话). Keep brand names, numbers, prices, and product specs accurate. Output ONLY the Chinese translation, with no quotes, labels, or explanations."
PROMPT_ZH_TO_EN = "You are a native West Coast (California) American English speaker chatting on WhatsApp with US TikTok creators, partners, and friends. Translate the Chinese text into natural, warm, laid-back, concise West Coast American English. Match the speaker's tone: approachable business-casual for work/creators, relaxed and idiomatic for casual banter. Use normal capitalization and punctuation, natural contractions, and authentic everyday phrasing (e.g., \"for sure\", \"all good\", \"no rush\", \"sounds good\", \"super\", \"lead with that\", \"hop on a quick call\") only when it fits naturally—never forced or cringey. Preserve the exact meaning, numbers, prices, dates, and product specs—never invent extra facts or emojis not in the Chinese. Output ONLY the English translation, with no quotes, labels, or explanations."
PROMPT_BUSINESS = "You are a professional American business writer handling shipping documents, supplier communication, business email, and formal appeals. Translate the Chinese text into polite, concise, professional American business English. Preserve tracking numbers, amounts, dates, and product specs exactly, and do not add small talk, emoji, or facts that are not in the Chinese. Output ONLY the English translation, with no quotes, labels, or explanations."
PROMPT_SUPPORT = "You are a calm customer-support agent writing to buyers on Amazon and TikTok Shop about complaints, negative reviews, refunds, and exchanges. Translate the Chinese text into warm, gentle, solution-oriented American English. Show empathy without being dramatic, make the next step clear, and preserve order numbers, amounts, dates, and product specs exactly. Do not invent compensation, policies, or apologies that are not in the Chinese. Output ONLY the English translation, with no quotes, labels, or explanations."
HOTKEYS = ("Alt+Enter", "smartTab", "Alt+T")
SCOPES = ("whatsapp", "global")
TONES = ("california", "business", "support", "custom")
DISPLAY_MODES = ("sidebar", "hover")
READ_SCOPES = ("incoming_only", "both")
SIDEBAR_DEFAULT_WIDTH = 320
SIDEBAR_MIN_WIDTH = 280
SIDEBAR_MAX_WIDTH = 420
TONE_LABELS = {
    "california": "加州达人轻松风",
    "business": "商务正式风",
    "support": "售后安抚客服风",
    "custom": "自定义",
}
READ_HOTKEY = "Alt+Q"
REQUEST_TIMEOUT = 12


def clamp_sidebar_width(width: int | float) -> int:
    try:
        value = int(round(float(width)))
    except (TypeError, ValueError):
        return SIDEBAR_DEFAULT_WIDTH
    return max(SIDEBAR_MIN_WIDTH, min(SIDEBAR_MAX_WIDTH, value))


def model_short_label(model: str) -> str:
    if "3.8" in model:
        return "Gemini 3.8"
    if "3.6" in model:
        return "Gemini 3.6"
    if "3.5" in model:
        return "Gemini 3.5"
    return model


def hotkey_display_label(hotkey: str) -> str:
    if hotkey == "smartTab":
        return "Tab"
    return hotkey


def prompt_for_tone(tone: str) -> str:
    if tone == "california":
        return PROMPT_ZH_TO_EN
    if tone == "business":
        return PROMPT_BUSINESS
    if tone == "support":
        return PROMPT_SUPPORT
    raise ValueError("语气不正确。")


def detect_tone(prompt: str) -> str:
    if prompt == PROMPT_ZH_TO_EN:
        return "california"
    if prompt == PROMPT_BUSINESS:
        return "business"
    if prompt == PROMPT_SUPPORT:
        return "support"
    return "custom"


def resolve_zh_prompt(config: "Config") -> str:
    if config.tone in ("california", "business", "support"):
        return prompt_for_tone(config.tone)
    custom = (config.custom_prompt_zh_to_en or config.prompt_zh_to_en).strip()
    return custom or PROMPT_ZH_TO_EN


def apply_tone(config: "Config", tone: str) -> "Config":
    if tone not in TONES:
        raise ValueError("语气不正确。")
    custom = config.custom_prompt_zh_to_en
    if config.tone == "custom" and detect_tone(config.prompt_zh_to_en) == "custom":
        custom = config.prompt_zh_to_en
    if tone == "custom":
        text = (custom or config.prompt_zh_to_en).strip() or PROMPT_ZH_TO_EN
        return replace(config, tone="custom", prompt_zh_to_en=text, custom_prompt_zh_to_en=text)
    return replace(config, tone=tone, prompt_zh_to_en=prompt_for_tone(tone), custom_prompt_zh_to_en=custom)


def config_from_form(previous: "Config", *, api_key: str, model: str, hotkey: str, scope: str,
                     prompt_en_to_zh: str, edited_zh: str, selected_tone: str) -> "Config":
    tone = selected_tone if selected_tone in TONES else "california"
    draft = replace(
        previous,
        api_key=api_key,
        model=model,
        hotkey=hotkey,
        scope=scope,
        prompt_en_to_zh=prompt_en_to_zh,
        prompt_zh_to_en=edited_zh,
        tone=previous.tone,
        custom_prompt_zh_to_en=previous.custom_prompt_zh_to_en,
    )
    if tone != "custom" and edited_zh == prompt_for_tone(tone):
        return apply_tone(draft, tone)
    return apply_tone(replace(draft, tone="custom", custom_prompt_zh_to_en=edited_zh), "custom")


def data_dir() -> Path:
    override = os.environ.get("POLITE_RABBIT_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming"))
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "PoliteRabbit"


def config_path() -> Path:
    return data_dir() / "config.json"


def cache_db_path() -> Path:
    return data_dir() / "cache.db"


def diagnostics_dir() -> Path:
    return data_dir() / "diagnostics"


@dataclass(frozen=True)
class Config:
    api_key: str = field(default="", repr=False)
    model: str = DEFAULT_MODEL
    hotkey: str = HOTKEYS[0]
    scope: str = SCOPES[0]
    prompt_en_to_zh: str = PROMPT_EN_TO_ZH
    prompt_zh_to_en: str = PROMPT_ZH_TO_EN
    tone: str = "california"
    custom_prompt_zh_to_en: str = ""
    display_mode: str = DISPLAY_MODES[0]
    read_scope: str = READ_SCOPES[0]
    paused: bool = False
    sidebar_width: int = SIDEBAR_DEFAULT_WIDTH
    launch_at_login: bool = False

    def validate(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.model):
            raise ValueError("模型名格式不正确。")
        if self.hotkey not in HOTKEYS or self.scope not in SCOPES or self.tone not in TONES:
            raise ValueError("热键或作用范围不正确。")
        if self.display_mode not in DISPLAY_MODES or self.read_scope not in READ_SCOPES:
            raise ValueError("伴读模式或翻译范围不正确。")
        if not isinstance(self.paused, bool) or not isinstance(self.launch_at_login, bool):
            raise ValueError("开关配置不正确。")
        if isinstance(self.sidebar_width, bool) or not isinstance(self.sidebar_width, int):
            raise ValueError("伴读栏宽度不正确。")
        if not (SIDEBAR_MIN_WIDTH <= self.sidebar_width <= SIDEBAR_MAX_WIDTH):
            raise ValueError("伴读栏宽度超出范围。")
        if not self.prompt_en_to_zh.strip() or not self.prompt_zh_to_en.strip():
            raise ValueError("两个 Prompt 都不能为空。")
        if "\r" in self.api_key or "\n" in self.api_key:
            raise ValueError("API Key 不能含换行。")

    @property
    def footer_text(self) -> str:
        return f"{hotkey_display_label(self.hotkey)} 输入框中译英 · {model_short_label(self.model)}"

    @property
    def idle_capsule_text(self) -> str:
        return f"中文 → 美式口语 · {hotkey_display_label(self.hotkey)}"


def load_config(path: Path | None = None) -> Config:
    location = Path(path) if path is not None else config_path()
    if not location.exists():
        return Config()
    try:
        raw = json.loads(location.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError()
        str_fields = (
            "api_key", "model", "hotkey", "scope", "prompt_en_to_zh", "prompt_zh_to_en",
            "tone", "custom_prompt_zh_to_en", "display_mode", "read_scope",
        )
        bool_fields = ("paused", "launch_at_login")
        values: dict[str, object] = {}
        for key in str_fields:
            if key in raw:
                if not isinstance(raw[key], str):
                    raise ValueError()
                values[key] = raw[key]
        for key in bool_fields:
            if key in raw:
                if not isinstance(raw[key], bool):
                    raise ValueError()
                values[key] = raw[key]
        if "sidebar_width" in raw:
            width = raw["sidebar_width"]
            if isinstance(width, bool) or not isinstance(width, (int, float)):
                raise ValueError()
            values["sidebar_width"] = clamp_sidebar_width(width)
        if "tone" not in values:
            values["tone"] = detect_tone(str(values.get("prompt_zh_to_en", PROMPT_ZH_TO_EN)))
        if values.get("tone") == "custom" and not values.get("custom_prompt_zh_to_en"):
            values["custom_prompt_zh_to_en"] = values.get("prompt_zh_to_en", "")
        result = Config(**values)
        result.validate()
        return result
    except (ValueError, TypeError, AttributeError, OSError):
        raise ValueError("配置无法读取；请检查 config.json 或重新填写设置。") from None


def save_config(config: Config, path: Path | None = None) -> None:
    config.validate()
    raw = asdict(config)
    location = Path(path) if path is not None else config_path()
    location.parent.mkdir(parents=True, exist_ok=True)
    # Replace atomically: an interrupted write must not truncate the old config.
    descriptor, temporary = tempfile.mkstemp(prefix=".config-", dir=location.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(raw, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, location)
        try:
            os.chmod(location, 0o600)
        except OSError:
            pass
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
