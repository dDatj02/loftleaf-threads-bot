#!/usr/bin/env python3
"""Automated Threads promotional poster for Loftleaf — Đảo Mây Thư Thái.

Features:
- Anti-duplication content angle & media selection with configurable cooldown.
- Clean URL normalization using GAME_PUBLIC_URL (or core_info.play_url).
- Vietnamese cozy-gamer copy generation via the modern `google-genai` SDK.
- Two-step Threads Graph API publishing (IMAGE post + optional first-comment reply).
- Safe `--dry-run` mode for local testing without live Threads API calls.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import requests

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional for environments without python-dotenv
    load_dotenv = None


THREADS_API_BASE = "https://graph.threads.net/v1.0"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
THREADS_HARD_CHAR_LIMIT = 450
RECENT_POSTS_CONTEXT_LIMIT = 5
SUPPORTED_THREADS_IMAGE_EXTS = (".jpg", ".jpeg", ".png")

LOGGER = logging.getLogger("threads_poster")


class PosterError(Exception):
    """Base error for unrecoverable automation failures."""


class ThreadsAPIError(PosterError):
    """Raised when the Threads Graph API returns an error response."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: int | None = None,
        error_subcode: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.error_subcode = error_subcode


@dataclass(frozen=True)
class PlannedPost:
    """Resolved posting plan ready for dry-run inspection or live publishing."""

    angle: dict[str, Any]
    media: dict[str, Any]
    media_type: str  # "IMAGE" or "VIDEO"
    fallback_media: dict[str, Any] | None
    play_url: str
    media_url: str
    fallback_image_url: str | None
    caption: str
    first_comment: str | None
    cta_style: str


def configure_logging(verbose: bool = False) -> None:
    """Configure clean, timestamped console logging with UTF-8 safety."""
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def parse_history_timestamp(raw_date: str) -> datetime | None:
    """Parse ISO-8601 timestamps or YYYY-MM-DD dates from post_history.json."""
    if not raw_date or not isinstance(raw_date, str):
        return None
    cleaned = raw_date.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        try:
            parsed = datetime.strptime(cleaned[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def load_game_profile(profile_path: Path) -> dict[str, Any]:
    """Load and validate game_profile.json."""
    if not profile_path.exists():
        raise PosterError(f"Profile file not found: {profile_path}")
    with profile_path.open("r", encoding="utf-8") as fh:
        data: dict[str, Any] = json.load(fh)

    for required_key in ("posting_rules", "core_info", "content_angles", "media_library"):
        if required_key not in data:
            raise PosterError(f"Missing required key '{required_key}' in {profile_path}")
    if not data["content_angles"]:
        raise PosterError("content_angles must contain at least one entry.")
    if not data["media_library"]:
        raise PosterError("media_library must contain at least one entry.")
    return data


def load_post_history(history_path: Path) -> list[dict[str, Any]]:
    """Load post_history.json, initializing it as [] if it does not exist."""
    if not history_path.exists():
        LOGGER.info("History file not found at %s; initializing as [].", history_path)
        history_path.write_text("[]\n", encoding="utf-8")
        return []

    raw_text = history_path.read_text(encoding="utf-8").strip()
    if not raw_text:
        return []
    data = json.loads(raw_text)
    if not isinstance(data, list):
        raise PosterError(f"Expected a JSON list in {history_path}, got {type(data).__name__}")
    return data


def save_post_history(history_path: Path, history: list[dict[str, Any]]) -> None:
    """Persist post_history.json atomically with readable UTF-8 formatting."""
    tmp_path = history_path.with_suffix(history_path.suffix + ".tmp")
    serialized = json.dumps(history, ensure_ascii=False, indent=2) + "\n"
    tmp_path.write_text(serialized, encoding="utf-8")
    tmp_path.replace(history_path)


def normalize_base_url(raw_url: str) -> str:
    """Normalize a public base URL without trailing slashes or duplicate path slashes."""
    url = raw_url.strip()
    if not url:
        raise PosterError("Resolved play_url / GAME_PUBLIC_URL is empty.")
    if not url.startswith(("http://", "https://")):
        url = f"https://{url}"

    parts = urlsplit(url)
    clean_path = re.sub(r"/{2,}", "/", parts.path).rstrip("/")
    normalized = urlunsplit((parts.scheme, parts.netloc, clean_path, "", ""))
    return normalized


def resolve_play_url(core_info: dict[str, Any], *, dry_run: bool) -> str:
    """Resolve GAME_PUBLIC_URL env var, defaulting to core_info.play_url."""
    env_url = os.getenv("GAME_PUBLIC_URL", "").strip()
    source = "GAME_PUBLIC_URL env var" if env_url else "game_profile.json core_info.play_url"
    raw_url = env_url or str(core_info.get("play_url", "")).strip()
    normalized = normalize_base_url(raw_url)
    LOGGER.info("Resolved public base URL (%s): %s", source, normalized)

    if "YOUR_DOMAIN_HERE" in normalized:
        msg = (
            "Public URL still contains placeholder 'YOUR_DOMAIN_HERE'. "
            "Set GAME_PUBLIC_URL or update core_info.play_url in game_profile.json."
        )
        if dry_run:
            LOGGER.warning("[DRY-RUN] %s", msg)
        else:
            raise PosterError(msg)
    return normalized


def resolve_media_public_base_url(play_url: str) -> str:
    """Resolve optional MEDIA_PUBLIC_BASE_URL for repo-hosted media, defaulting to play_url."""
    env_media_url = os.getenv("MEDIA_PUBLIC_BASE_URL", "").strip()
    if env_media_url:
        normalized = normalize_base_url(env_media_url)
        LOGGER.info("Resolved repo media base URL (MEDIA_PUBLIC_BASE_URL): %s", normalized)
        return normalized
    return play_url


def normalize_media_url(
    media: dict[str, Any],
    public_base_url: str,
    *,
    repo_media_base_url: str | None = None,
) -> str:
    """Join relative media paths with the proper public base URL without duplicate slashes."""
    raw_media_url = str(media.get("url", "")).strip()
    if not raw_media_url:
        raise PosterError(f"Media entry '{media.get('id')}' has an empty url.")

    needs_domain = bool(media.get("needs_public_domain", False))
    if needs_domain or not raw_media_url.startswith(("http://", "https://")):
        chosen_base = (
            repo_media_base_url
            if media.get("media_source") == "repo_media" and repo_media_base_url
            else public_base_url
        )
        base = chosen_base.rstrip("/")
        rel_path = re.sub(r"/{2,}", "/", "/" + raw_media_url.lstrip("/"))
        return f"{base}{rel_path}"

    parts = urlsplit(raw_media_url)
    clean_path = re.sub(r"/{2,}", "/", parts.path)
    return urlunsplit((parts.scheme, parts.netloc, clean_path, parts.query, parts.fragment))


def get_threads_media_type(media: dict[str, Any]) -> str:
    """Map media_library['type'] to Threads Graph API media_type ('IMAGE' or 'VIDEO')."""
    raw_type = str(media.get("type", "image")).strip().lower()
    if raw_type == "video":
        return "VIDEO"
    return "IMAGE"


def is_standard_threads_image(url: str) -> bool:
    """Check whether URL ends with a Threads-documented image format (JPEG/PNG)."""
    path = urlsplit(url).path.lower()
    return path.endswith(SUPPORTED_THREADS_IMAGE_EXTS)


def select_content_angle(
    angles: list[dict[str, Any]],
    history: list[dict[str, Any]],
    cooldown_days: int,
    *,
    now: datetime | None = None,
    rng: random.Random | None = None,
    forced_angle_id: int | None = None,
) -> dict[str, Any]:
    """Select an angle avoiding duplicates within `cooldown_days`.

    Rule:
    1. Prefer randomly selecting an angle that has NOT appeared in the last `cooldown_days`.
    2. If all angles were used within `cooldown_days`, select the one with the oldest posting date.
    """
    if forced_angle_id is not None:
        for angle in angles:
            if int(angle["id"]) == forced_angle_id:
                LOGGER.info("Using forced angle_id=%s (%s)", forced_angle_id, angle["angle_title"])
                return angle
        raise PosterError(f"Forced angle_id={forced_angle_id} not found in game_profile.json.")

    rng = rng or random.Random()
    now = now or utc_now()
    cutoff = now - timedelta(days=cooldown_days)

    last_used: dict[int, datetime] = {}
    for entry in history:
        if "angle_id" not in entry:
            continue
        try:
            aid = int(entry["angle_id"])
        except (TypeError, ValueError):
            continue
        ts = parse_history_timestamp(str(entry.get("date", "")))
        if ts is None:
            continue
        if aid not in last_used or ts > last_used[aid]:
            last_used[aid] = ts

    eligible = [
        angle
        for angle in angles
        if int(angle["id"]) not in last_used or last_used[int(angle["id"])] < cutoff
    ]

    if eligible:
        chosen = rng.choice(eligible)
        LOGGER.info(
            "Selected angle_id=%s (%s | %s) from %d/%d cooldown-eligible angles (cooldown=%dd).",
            chosen["id"],
            chosen["category"],
            chosen["angle_title"],
            len(eligible),
            len(angles),
            cooldown_days,
        )
        return chosen

    oldest_ts = min(last_used[int(angle["id"])] for angle in angles)
    oldest_candidates = [angle for angle in angles if last_used[int(angle["id"])] == oldest_ts]
    chosen = rng.choice(oldest_candidates)
    LOGGER.info(
        "All %d angles were used within %d days; picked oldest angle_id=%s (%s | last used %s).",
        len(angles),
        cooldown_days,
        chosen["id"],
        chosen["angle_title"],
        oldest_ts.isoformat(),
    )
    return chosen


def select_media_for_angle(
    media_library: list[dict[str, Any]],
    category: str,
    history: list[dict[str, Any]],
    *,
    rng: random.Random | None = None,
    forced_media_id: str | None = None,
) -> dict[str, Any]:
    """Select a media asset matching `category`, prioritizing least-recently used media."""
    if forced_media_id:
        for item in media_library:
            if str(item["id"]) == forced_media_id:
                LOGGER.info(
                    "Using forced media_id=%s (%s | %s)",
                    item["id"],
                    item.get("type", "image"),
                    item["url"],
                )
                return item
        raise PosterError(f"Forced media_id='{forced_media_id}' not found in game_profile.json.")

    rng = rng or random.Random()
    matching = [
        item for item in media_library if category in (item.get("best_for_categories") or [])
    ]
    candidates = matching if matching else list(media_library)

    last_used: dict[str, datetime] = {}
    for entry in history:
        mid = str(entry.get("media_id", "")).strip()
        if not mid:
            continue
        ts = parse_history_timestamp(str(entry.get("date", "")))
        if ts is None:
            continue
        if mid not in last_used or ts > last_used[mid]:
            last_used[mid] = ts

    never_used = [item for item in candidates if str(item["id"]) not in last_used]
    if never_used:
        chosen = rng.choice(never_used)
        LOGGER.info(
            "Selected unused media_id=%s (%s) matching category '%s'.",
            chosen["id"],
            chosen["url"],
            category,
        )
        return chosen

    oldest_ts = min(last_used[str(item["id"])] for item in candidates)
    oldest_candidates = [item for item in candidates if last_used[str(item["id"])] == oldest_ts]
    chosen = rng.choice(oldest_candidates)
    LOGGER.info(
        "Selected least-recently used media_id=%s (%s | last used %s) for category '%s'.",
        chosen["id"],
        chosen["url"],
        oldest_ts.isoformat(),
        category,
    )
    return chosen


def find_fallback_standard_media(
    media_library: list[dict[str, Any]],
    category: str,
    primary_media_id: str,
    public_base_url: str,
    *,
    repo_media_base_url: str | None = None,
) -> dict[str, Any] | None:
    """Find a JPEG/PNG fallback image in case Threads rejects a .webp or video container."""
    standard_items = [
        item
        for item in media_library
        if str(item["id"]) != primary_media_id
        and get_threads_media_type(item) == "IMAGE"
        and is_standard_threads_image(
            normalize_media_url(item, public_base_url, repo_media_base_url=repo_media_base_url)
        )
    ]
    if not standard_items:
        return None
    for item in standard_items:
        if category in (item.get("best_for_categories") or []):
            return item
    return standard_items[0]


def get_recent_posts(
    history: list[dict[str, Any]], limit: int = RECENT_POSTS_CONTEXT_LIMIT
) -> list[dict[str, Any]]:
    """Return up to `limit` most recent published posts ordered newest-first."""
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    ordered = sorted(
        history,
        key=lambda item: parse_history_timestamp(str(item.get("date", ""))) or epoch,
        reverse=True,
    )
    return ordered[:limit]


def build_gemini_prompts(
    core_info: dict[str, Any],
    posting_rules: dict[str, Any],
    angle: dict[str, Any],
    media: dict[str, Any],
    recent_posts: list[dict[str, Any]],
    play_url: str,
) -> tuple[str, str]:
    """Construct system and user prompts for natural Vietnamese Threads content."""
    max_chars = min(int(posting_rules.get("max_characters", THREADS_HARD_CHAR_LIMIT)), THREADS_HARD_CHAR_LIMIT)
    hashtag_limit = int(posting_rules.get("hashtag_limit", 2))
    cta_style = str(angle.get("cta_style", "comment_link")).strip()

    if cta_style == "direct_link":
        cta_instruction = (
            f"- CTA style là `direct_link`: BẮT BUỘC chèn tự nhiên đường link `{play_url}` ngay trong nội dung bài chính "
            "(ví dụ ở đoạn kết). KHÔNG dùng placeholder `{play_url}`, ghi thẳng link thật."
        )
    else:
        cta_instruction = (
            "- CTA style là `comment_link`: TUYỆT ĐỐI KHÔNG chèn link web, URL, domain hay `{play_url}` vào bài chính. "
            "Link sẽ được bot tự đăng ở bình luận đầu tiên sau đó. Kết bài bằng cảm xúc tự nhiên hoặc câu hỏi gợi mở tương tác."
        )

    system_instruction = (
        "Bạn là người sáng tạo nội dung cho game indie cozy Việt Nam trên nền tảng Threads.\n"
        f"Phong cách bắt buộc: {posting_rules.get('language', 'Tiếng Việt tự nhiên, gần gũi như game thủ Threads.')}\n"
        "Nguyên tắc viết:\n"
        "- Viết tự nhiên như một người chơi / indie dev thật đang kể chuyện hoặc chia sẻ trên Threads.\n"
        "- TUYỆT ĐỐI tránh sáo rỗng, ngôn ngữ quảng cáo lố ('siêu phẩm', 'đỉnh cao', 'tải ngay kẻo lỡ', 'bom tấn', 'không thể bỏ lỡ', 'trải nghiệm ngay hôm nay').\n"
        "- Không dùng định dạng Markdown (không dùng **in đậm**, *in nghiêng*, tiêu đề #, hay dấu ngoặc kép bọc cả bài).\n"
        "- Chia đoạn ngắn gọn, thoáng mắt (2–4 đoạn ngắn cách nhau bằng dòng trống).\n"
        f"- Dùng tối đa {hashtag_limit} hashtag (hoặc không cần hashtag nếu thấy tự nhiên hơn).\n"
        f"- Tổng độ dài bài viết TUYỆT ĐỐI không vượt quá {max_chars} ký tự (tính cả khoảng trắng, xuống dòng, hashtag và link nếu có).\n"
        "- Chỉ trả về duy nhất nội dung bài đăng hoàn chỉnh, không thêm lời dẫn hay giải thích."
    )

    recent_block = (
        "Chưa có bài đăng nào trước đó."
        if not recent_posts
        else "\n".join(
            f"- [{idx}] ({post.get('date', '?')} | angle {post.get('angle_id', '?')} | {post.get('category', '?')}): "
            f"{str(post.get('caption', '')).replace(chr(10), ' ')}"
            for idx, post in enumerate(recent_posts, start=1)
        )
    )

    usp_lines = "\n".join(f"- {u}" for u in core_info.get("usp", []))
    keywords = ", ".join(core_info.get("key_keywords", []))

    media_kind_vi = (
        "VIDEO GAMEPLAY NGẮN (có chuyển động/âm thanh, KHÔNG gọi là 'bức ảnh' hay 'tấm hình')"
        if get_threads_media_type(media) == "VIDEO"
        else "HÌNH ẢNH MINH HỌA"
    )

    user_prompt = f"""Hãy viết MỘT bài đăng Threads mới cho game dựa trên thông tin dưới đây.

=== THÔNG TIN GAME ===
- Tên game: {core_info.get("game_name")}
- Tagline: {core_info.get("tagline")}
- Thể loại: {core_info.get("genre")}
- Đối tượng mục tiêu: {core_info.get("target_audience")}
- Điểm nổi bật (USP):
{usp_lines}
- Từ khóa tham khảo: {keywords}

=== GÓC NỘI DUNG HÔM NAY ===
- Category: {angle.get("category")}
- Tiêu đề góc: {angle.get("angle_title")}
- Thông điệp chính: {angle.get("key_message")}
- Ý tưởng mở đầu (chỉ để tham khảo cảm hứng, hãy biến tấu mới mẻ): {angle.get("hook_idea")}
- Bài mẫu tham khảo (KHÔNG chép nguyên văn, hãy viết lại mới hoàn toàn theo cùng tinh thần):
{angle.get("sample_post")}
- CTA style: {cta_style}
- Mẫu bình luận đầu tiên (chỉ để bạn hiểu ngữ cảnh, không viết bình luận vào bài chính): {angle.get("first_comment_template")}

=== MEDIA ĐI KÈM BÀI ĐĂNG ({media_kind_vi}) ===
- Media ID: {media.get("id")} (loại: {media.get("type", "image")})
- Mô tả nội dung media: {media.get("description")}
(Nội dung bài đăng nên ăn khớp tự nhiên với media đi kèm này.)

=== 5 BÀI ĐĂNG GẦN NHẤT (BẮT BUỘC TRÁNH LẶP CÂU MỞ ĐẦU & CÁCH DIỄN ĐẠT) ===
{recent_block}

=== YÊU CẦU BẮT BUỘC ===
{cta_instruction}
- Tối đa {hashtag_limit} hashtag (1–2 hashtag hoặc không dùng).
- Độ dài <= {max_chars} ký tự (nên nhắm khoảng 250–400 ký tự để đọc gọn trên Threads).
- Chỉ xuất duy nhất nội dung bài đăng."""

    return system_instruction, user_prompt


def generate_caption_with_gemini(
    api_key: str,
    model_name: str,
    system_instruction: str,
    user_prompt: str,
) -> str:
    """Generate a Threads post caption using the official `google-genai` SDK."""
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise PosterError(
            "Missing required package 'google-genai'. Run: pip install -r requirements.txt"
        ) from exc

    client = genai.Client(api_key=api_key)
    LOGGER.info("Calling Gemini API (model=%s)...", model_name)
    try:
        response = client.models.generate_content(
            model=model_name,
            contents=user_prompt,
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                temperature=0.85,
                max_output_tokens=600,
            ),
        )
    except Exception as exc:
        raise PosterError(f"Gemini API generation failed: {exc}") from exc

    text = (response.text or "").strip()
    if not text:
        raise PosterError("Gemini API returned an empty caption.")
    return text


def clean_generated_text(raw_text: str) -> str:
    """Strip accidental markdown code fences, wrapping quotes, and excess blank lines."""
    text = raw_text.strip()
    # Strip fenced markdown code blocks if the model returned them
    fence_match = re.match(r"^```(?:[a-zA-Z0-9_-]+)?\s*\n(.*?)\n```$", text, flags=re.DOTALL)
    if fence_match:
        text = fence_match.group(1).strip()
    # Strip matching wrapping quotes
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'", "“", "”"):
        text = text[1:-1].strip()
    # Remove simple markdown bold/italic markers
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    # Normalize line endings and collapse 3+ newlines
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def enforce_hashtag_limit(text: str, hashtag_limit: int) -> str:
    """Ensure the post contains at most `hashtag_limit` hashtags."""
    hashtags = list(re.finditer(r"(?<!\w)#[0-9A-Za-zÀ-ỹ_]+", text))
    if len(hashtags) <= hashtag_limit:
        return text

    result = text
    for match in reversed(hashtags[hashtag_limit:]):
        result = result[: match.start()] + result[match.end() :]
    result = re.sub(r"[ \t]{2,}", " ", result)
    result = re.sub(r"[ \t]+\n", "\n", result)
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result.strip()


def truncate_text_cleanly(text: str, max_chars: int) -> str:
    """Shorten text to <= max_chars at a natural sentence or word boundary."""
    if len(text) <= max_chars:
        return text
    if max_chars <= 1:
        return text[:max_chars]

    ellipsis = "…"
    budget = max_chars - len(ellipsis)
    candidate = text[:budget].rstrip()

    # Prefer cutting cleanly at the end of a paragraph or sentence if we keep >= 60% of budget
    min_keep = int(budget * 0.6)
    for sep in ("\n\n", "\n", ". ", "! ", "? "):
        idx = candidate.rfind(sep)
        if idx >= min_keep:
            end_pos = idx + (1 if sep.strip() in (".", "!", "?") else 0)
            trimmed = candidate[:end_pos].rstrip()
            if trimmed:
                return trimmed

    # Otherwise trim to last whitespace boundary
    last_space = candidate.rfind(" ")
    if last_space >= int(budget * 0.5):
        candidate = candidate[:last_space].rstrip(" ,;:-")
    return f"{candidate}{ellipsis}"


def finalize_caption(
    raw_caption: str,
    *,
    cta_style: str,
    play_url: str,
    max_chars: int = THREADS_HARD_CHAR_LIMIT,
    hashtag_limit: int = 2,
) -> str:
    """Normalize caption, enforce CTA link rules, hashtag limit, and <= 450 char limit."""
    effective_limit = min(max_chars, THREADS_HARD_CHAR_LIMIT)
    text = clean_generated_text(raw_caption)
    text = enforce_hashtag_limit(text, hashtag_limit)

    if cta_style == "direct_link":
        text = text.replace("{play_url}", play_url)
        if play_url not in text:
            text = f"{text}\n\n{play_url}"

        if len(text) > effective_limit:
            # Preserve the play_url intact while shortening the surrounding copy.
            without_url = re.sub(re.escape(play_url) + r"/?", "", text).strip()
            without_url = re.sub(r"[:\-–—]\s*$", "", without_url).strip()
            without_url = re.sub(r"\n{3,}", "\n\n", without_url)
            suffix = f"\n\n{play_url}"
            body_budget = effective_limit - len(suffix)
            if body_budget <= 10:
                return play_url[:effective_limit]
            shortened_body = truncate_text_cleanly(without_url, body_budget)
            text = f"{shortened_body}{suffix}"
    else:
        # comment_link: make sure the URL does not leak into the main post body
        text = text.replace("{play_url}", "")
        text = text.replace(play_url, "")
        text = re.sub(r"https?://\S+", "", text)
        text = re.sub(r"[ \t]{2,}", " ", text)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        text = re.sub(r"[:\-–—]\s*$", "", text).strip()
        text = truncate_text_cleanly(text, effective_limit)

    if len(text) > effective_limit:
        text = truncate_text_cleanly(text, effective_limit)
    return text


def build_first_comment(angle: dict[str, Any], play_url: str) -> str:
    """Build the first-comment reply text from angle['first_comment_template']."""
    template = str(angle.get("first_comment_template", "")).strip()
    if not template:
        template = "Chơi thử Loftleaf miễn phí ngay trên trình duyệt tại đây nhé: {play_url}"
    comment = template.replace("{play_url}", play_url)
    if play_url not in comment:
        comment = f"{comment} {play_url}"
    if len(comment) > THREADS_HARD_CHAR_LIMIT:
        without_url = comment.replace(play_url, "").strip()
        suffix = f" {play_url}"
        budget = THREADS_HARD_CHAR_LIMIT - len(suffix)
        comment = f"{truncate_text_cleanly(without_url, budget)}{suffix}"
    return comment


class ThreadsClient:
    """Thin, resilient HTTP client for the Threads Graph API v1.0."""

    def __init__(
        self,
        user_id: str,
        access_token: str,
        *,
        base_url: str = THREADS_API_BASE,
        timeout_seconds: int = 30,
    ) -> None:
        self.user_id = user_id.strip()
        self.access_token = access_token.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.session = requests.Session()

    def _redact(self, text: str) -> str:
        if not self.access_token:
            return text
        return text.replace(self.access_token, "***REDACTED***")

    def _request(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self.access_token}"}

        # Pass access_token in form body for POST requests per Threads API docs
        post_data = dict(data) if data is not None else None
        if post_data is not None and "access_token" not in post_data:
            post_data["access_token"] = self.access_token

        try:
            response = self.session.request(
                method=method,
                url=url,
                params=params,
                data=post_data,
                headers=headers,
                timeout=self.timeout_seconds,
            )
        except requests.RequestException as exc:
            raise ThreadsAPIError(
                f"HTTP {method} {url} failed: {self._redact(str(exc))}"
            ) from exc

        try:
            payload: dict[str, Any] = response.json()
        except ValueError:
            payload = {"raw_body": response.text[:500]}

        if not response.ok or "error" in payload:
            err = payload.get("error", {}) if isinstance(payload, dict) else {}
            err_msg = err.get("message") or payload.get("raw_body") or response.reason
            err_type = err.get("type", "HTTPError")
            err_code = err.get("code")
            err_subcode = err.get("error_subcode")
            fbtrace_id = err.get("fbtrace_id")
            detail = (
                f"Threads API error ({response.status_code}) [{err_type} "
                f"code={err_code} subcode={err_subcode} trace={fbtrace_id}]: "
                f"{self._redact(str(err_msg))}"
            )
            raise ThreadsAPIError(
                detail,
                status_code=response.status_code,
                error_code=err_code,
                error_subcode=err_subcode,
            )

        return payload

    def create_container(
        self,
        *,
        media_type: str,
        text: str,
        image_url: str | None = None,
        video_url: str | None = None,
        reply_to_id: str | None = None,
    ) -> str:
        """Create a Threads media container (step 1 of publishing)."""
        payload: dict[str, Any] = {
            "media_type": media_type,
            "text": text,
        }
        if image_url:
            payload["image_url"] = image_url
        if video_url:
            payload["video_url"] = video_url
        if reply_to_id:
            payload["reply_to_id"] = reply_to_id

        result = self._request("POST", f"{self.user_id}/threads", data=payload)
        creation_id = str(result.get("id", "")).strip()
        if not creation_id:
            raise ThreadsAPIError(f"Threads container creation returned no 'id': {result}")
        LOGGER.info("Created Threads %s container: id=%s", media_type, creation_id)
        return creation_id

    def wait_for_container(
        self,
        creation_id: str,
        *,
        initial_delay: float = 3.0,
        poll_interval: float = 3.0,
        max_wait_seconds: float = 30.0,
    ) -> None:
        """Wait until a Threads media container finishes processing."""
        if initial_delay > 0:
            time.sleep(initial_delay)

        deadline = time.monotonic() + max_wait_seconds
        while True:
            status_resp = self._request(
                "GET",
                creation_id,
                params={"fields": "status,error_message"},
            )
            status = str(status_resp.get("status", "")).upper()
            error_message = status_resp.get("error_message")
            LOGGER.info("Container %s status: %s", creation_id, status or "UNKNOWN")

            if status in ("FINISHED", "PUBLISHED"):
                return
            if status in ("ERROR", "EXPIRED"):
                raise ThreadsAPIError(
                    f"Container {creation_id} failed with status={status}: {error_message}"
                )
            if time.monotonic() >= deadline:
                LOGGER.warning(
                    "Timed out waiting for container %s (last status=%s); attempting publish anyway.",
                    creation_id,
                    status,
                )
                return
            time.sleep(poll_interval)

    def publish_container(self, creation_id: str) -> str:
        """Publish a prepared Threads media container (step 2 of publishing)."""
        result = self._request(
            "POST",
            f"{self.user_id}/threads_publish",
            data={"creation_id": creation_id},
        )
        post_id = str(result.get("id", "")).strip()
        if not post_id:
            raise ThreadsAPIError(f"Threads publish returned no 'id': {result}")
        LOGGER.info("Published Threads post successfully: post_id=%s", post_id)
        return post_id

    def publish_media_post(
        self,
        *,
        media_type: str,
        text: str,
        media_url: str,
        fallback_image_url: str | None = None,
    ) -> tuple[str, bool]:
        """Publish an IMAGE or VIDEO post, falling back to JPEG/PNG if needed.

        Returns `(post_id, used_fallback)`.
        """
        is_video = media_type == "VIDEO"
        try:
            creation_id = self.create_container(
                media_type=media_type,
                text=text,
                video_url=media_url if is_video else None,
                image_url=None if is_video else media_url,
            )
            self.wait_for_container(
                creation_id,
                initial_delay=5.0 if is_video else 3.0,
                poll_interval=5.0 if is_video else 3.0,
                max_wait_seconds=120.0 if is_video else 30.0,
            )
            post_id = self.publish_container(creation_id)
            return post_id, False
        except ThreadsAPIError as exc:
            should_fallback = fallback_image_url and (
                is_video or not is_standard_threads_image(media_url)
            )
            if should_fallback:
                LOGGER.warning(
                    "Primary %s media (%s) failed on Threads API (%s). "
                    "Retrying with JPEG/PNG fallback image: %s",
                    media_type,
                    media_url,
                    exc,
                    fallback_image_url,
                )
                creation_id = self.create_container(
                    media_type="IMAGE",
                    text=text,
                    image_url=fallback_image_url,
                )
                self.wait_for_container(creation_id)
                post_id = self.publish_container(creation_id)
                return post_id, True
            raise

    def publish_reply(self, *, parent_post_id: str, text: str) -> str:
        """Publish a TEXT reply (first comment) under an existing Threads post."""
        time.sleep(2.0)
        creation_id = self.create_container(
            media_type="TEXT",
            text=text,
            reply_to_id=parent_post_id,
        )
        time.sleep(2.0)
        return self.publish_container(creation_id)


def print_dry_run_summary(plan: PlannedPost) -> None:
    """Print the full planned API calls and payloads for `--dry-run` mode."""
    threads_user_placeholder = os.getenv("THREADS_USER_ID", "").strip() or "{THREADS_USER_ID}"
    media_url_field = "video_url" if plan.media_type == "VIDEO" else "image_url"
    main_payload = {
        "media_type": plan.media_type,
        media_url_field: plan.media_url,
        "text": plan.caption,
    }
    history_preview = {
        "date": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "angle_id": plan.angle["id"],
        "category": plan.angle["category"],
        "media_id": plan.media["id"],
        "post_id": "<DRY_RUN_POST_ID>",
        "caption": plan.caption,
        "cta_style": plan.cta_style,
    }

    divider = "=" * 72
    print(f"\n{divider}")
    print("DRY-RUN PLAN (NO LIVE THREADS API CALLS WERE MADE)")
    print(divider)
    print(f"Angle        : #{plan.angle['id']} [{plan.angle['category']}] {plan.angle['angle_title']}")
    print(f"CTA Style    : {plan.cta_style}")
    print(f"Play URL     : {plan.play_url}")
    print(f"Media        : {plan.media['id']} ({plan.media_type}) -> {plan.media_url}")
    if plan.fallback_image_url and plan.fallback_media:
        print(f"Fallback Img : {plan.fallback_media['id']} -> {plan.fallback_image_url}")
    print(f"Caption Len  : {len(plan.caption)} / {THREADS_HARD_CHAR_LIMIT} chars")
    print("-" * 72)
    print("CAPTION PREVIEW:")
    print(plan.caption)
    print("-" * 72)
    print(f"STEP 1 -> POST {THREADS_API_BASE}/{threads_user_placeholder}/threads")
    print(json.dumps(main_payload, ensure_ascii=False, indent=2))
    print(f"\nSTEP 2 -> POST {THREADS_API_BASE}/{threads_user_placeholder}/threads_publish")
    print(json.dumps({"creation_id": "<MAIN_CREATION_ID>"}, indent=2))

    if plan.cta_style == "comment_link" and plan.first_comment:
        reply_payload = {
            "media_type": "TEXT",
            "reply_to_id": "<PUBLISHED_POST_ID>",
            "text": plan.first_comment,
        }
        print(f"\nSTEP 3 (First Comment) -> POST {THREADS_API_BASE}/{threads_user_placeholder}/threads")
        print(json.dumps(reply_payload, ensure_ascii=False, indent=2))
        print(f"\nSTEP 4 (Publish Reply) -> POST {THREADS_API_BASE}/{threads_user_placeholder}/threads_publish")
        print(json.dumps({"creation_id": "<REPLY_CREATION_ID>"}, indent=2))
        print(f"First Comment Len: {len(plan.first_comment)} / {THREADS_HARD_CHAR_LIMIT} chars")

    print("\nPOST HISTORY RECORD PREVIEW (not written in dry-run):")
    print(json.dumps(history_preview, ensure_ascii=False, indent=2))
    print(f"{divider}\n")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        description="Automated Threads promotional poster for Loftleaf — Đảo Mây Thư Thái."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Plan and print full payloads without calling the Threads API or saving history.",
    )
    parser.add_argument(
        "--profile",
        type=Path,
        default=script_dir / "game_profile.json",
        help="Path to game_profile.json (default: ./game_profile.json).",
    )
    parser.add_argument(
        "--history",
        type=Path,
        default=script_dir / "post_history.json",
        help="Path to post_history.json (default: ./post_history.json).",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help=f"Gemini model name (default: env GEMINI_MODEL or {DEFAULT_GEMINI_MODEL}).",
    )
    parser.add_argument(
        "--angle-id",
        type=int,
        default=None,
        help="Optional angle ID override for testing a specific content angle.",
    )
    parser.add_argument(
        "--media-id",
        type=str,
        default=None,
        help="Optional media ID override (e.g., media_28) for testing an image or video.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug-level logging.",
    )
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    """Execute the end-to-end posting workflow."""
    if load_dotenv is not None:
        load_dotenv()

    # Re-resolve model after loading .env if user didn't pass --model explicitly
    model_name = args.model or os.getenv("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL

    LOGGER.info("[Step 1/6] Loading profile and post history...")
    profile = load_game_profile(args.profile)
    history = load_post_history(args.history)

    posting_rules: dict[str, Any] = profile["posting_rules"]
    core_info: dict[str, Any] = profile["core_info"]
    content_angles: list[dict[str, Any]] = profile["content_angles"]
    media_library: list[dict[str, Any]] = profile["media_library"]

    cooldown_days = int(posting_rules.get("cooldown_days", 14))
    max_chars = min(int(posting_rules.get("max_characters", THREADS_HARD_CHAR_LIMIT)), THREADS_HARD_CHAR_LIMIT)
    hashtag_limit = int(posting_rules.get("hashtag_limit", 2))

    LOGGER.info("[Step 2/6] Selecting angle, media, and normalizing URLs...")
    play_url = resolve_play_url(core_info, dry_run=args.dry_run)
    repo_media_base_url = resolve_media_public_base_url(play_url)
    angle = select_content_angle(
        content_angles,
        history,
        cooldown_days,
        forced_angle_id=args.angle_id,
    )
    media = select_media_for_angle(
        media_library,
        str(angle["category"]),
        history,
        forced_media_id=args.media_id,
    )
    media_type = get_threads_media_type(media)
    media_url = normalize_media_url(
        media,
        play_url,
        repo_media_base_url=repo_media_base_url,
    )

    fallback_media: dict[str, Any] | None = None
    fallback_image_url: str | None = None
    if media_type == "VIDEO" or not is_standard_threads_image(media_url):
        fallback_media = find_fallback_standard_media(
            media_library,
            str(angle["category"]),
            str(media["id"]),
            play_url,
            repo_media_base_url=repo_media_base_url,
        )
        if fallback_media:
            fallback_image_url = normalize_media_url(
                fallback_media,
                play_url,
                repo_media_base_url=repo_media_base_url,
            )
        if media_type == "IMAGE":
            LOGGER.warning(
                "Selected media '%s' (%s) uses a non-JPEG/PNG extension. "
                "Threads Graph API prefers JPEG/PNG; automatic fallback ready: %s",
                media["id"],
                media_url,
                fallback_image_url or "none",
            )
        else:
            LOGGER.info(
                "Selected VIDEO media '%s' (%s); fallback JPEG/PNG image ready: %s",
                media["id"],
                media_url,
                fallback_image_url or "none",
            )

    cta_style = str(angle.get("cta_style", "comment_link")).strip()
    if cta_style not in ("direct_link", "comment_link"):
        LOGGER.warning("Unknown cta_style '%s'; defaulting to 'comment_link'.", cta_style)
        cta_style = "comment_link"

    LOGGER.info("[Step 3/6] Generating Threads caption via Gemini API...")
    recent_posts = get_recent_posts(history, limit=RECENT_POSTS_CONTEXT_LIMIT)
    system_instruction, user_prompt = build_gemini_prompts(
        core_info=core_info,
        posting_rules=posting_rules,
        angle=angle,
        media=media,
        recent_posts=recent_posts,
        play_url=play_url,
    )

    gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if gemini_api_key:
        raw_caption = generate_caption_with_gemini(
            api_key=gemini_api_key,
            model_name=model_name,
            system_instruction=system_instruction,
            user_prompt=user_prompt,
        )
    elif args.dry_run:
        LOGGER.warning(
            "[DRY-RUN] GEMINI_API_KEY is not set; using angle.sample_post as local preview."
        )
        raw_caption = str(angle.get("sample_post", "")).strip()
    else:
        raise PosterError("Missing required environment variable: GEMINI_API_KEY")

    caption = finalize_caption(
        raw_caption,
        cta_style=cta_style,
        play_url=play_url,
        max_chars=max_chars,
        hashtag_limit=hashtag_limit,
    )
    first_comment = build_first_comment(angle, play_url) if cta_style == "comment_link" else None
    LOGGER.info("Caption ready (%d chars, cta_style=%s).", len(caption), cta_style)

    plan = PlannedPost(
        angle=angle,
        media=media,
        media_type=media_type,
        fallback_media=fallback_media,
        play_url=play_url,
        media_url=media_url,
        fallback_image_url=fallback_image_url,
        caption=caption,
        first_comment=first_comment,
        cta_style=cta_style,
    )

    if args.dry_run:
        LOGGER.info("[Step 4/6] Dry-run enabled; skipping live Threads API calls.")
        print_dry_run_summary(plan)
        return 0

    LOGGER.info("[Step 4/6] Validating Threads API credentials & publishing main %s post...", plan.media_type)
    threads_user_id = os.getenv("THREADS_USER_ID", "").strip()
    threads_access_token = os.getenv("THREADS_ACCESS_TOKEN", "").strip()
    if not threads_user_id or not threads_access_token:
        raise PosterError(
            "Missing required environment variables: THREADS_USER_ID and/or THREADS_ACCESS_TOKEN"
        )

    client = ThreadsClient(user_id=threads_user_id, access_token=threads_access_token)
    post_id, used_fallback = client.publish_media_post(
        media_type=plan.media_type,
        text=plan.caption,
        media_url=plan.media_url,
        fallback_image_url=plan.fallback_image_url,
    )
    published_media_id = (
        str(plan.fallback_media["id"]) if used_fallback and plan.fallback_media else str(plan.media["id"])
    )

    LOGGER.info("[Step 5/6] Saving published post to %s...", args.history)
    new_record = {
        "date": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "angle_id": plan.angle["id"],
        "category": plan.angle["category"],
        "media_id": published_media_id,
        "post_id": post_id,
        "caption": plan.caption,
        "cta_style": plan.cta_style,
    }
    history.append(new_record)
    save_post_history(args.history, history)
    LOGGER.info("Saved record to %s (total posts in history: %d).", args.history, len(history))

    if plan.cta_style == "comment_link" and plan.first_comment:
        LOGGER.info("[Step 6/6] Publishing first comment reply on post_id=%s...", post_id)
        try:
            reply_id = client.publish_reply(parent_post_id=post_id, text=plan.first_comment)
            LOGGER.info("Published first comment reply successfully: reply_id=%s", reply_id)
        except ThreadsAPIError as exc:
            LOGGER.error(
                "Main post %s was published and saved to history, but first comment failed: %s",
                post_id,
                exc,
            )
            return 1
    else:
        LOGGER.info("[Step 6/6] CTA style is 'direct_link'; no first comment needed.")

    LOGGER.info("Workflow completed successfully!")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    args = parse_args(argv)
    configure_logging(verbose=args.verbose)
    try:
        return run(args)
    except PosterError as exc:
        LOGGER.error("Fatal error: %s", exc)
        return 1
    except Exception as exc:  # pragma: no cover - defensive top-level catch
        LOGGER.exception("Unexpected error: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
