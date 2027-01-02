"""
Asta Discord bot - full Asta roleplay.
Real AI: NVIDIA direct Nemotron 3.5 Super VL 120B primary -> OpenRouter (same model) -> Groq GPT-OSS 120B fallback (no Gemini). Groq free tier 429s on TPM, so NVIDIA goes first.
Keys only from .env: NVIDIA_API_KEY, OPENROUTER_API_KEY, GROQ_API_KEY, DISCORD_TOKEN.
Admins: Grey (tamim.ntrl) and Taj - Discord IDs from env. Admin check in CODE by these IDs only.
Replies only on @Asta / reply to bot / DM. Queue, typing, no dup, split >1800.
English, Bangla, or Hindi. Full Asta personality, never breaks character. Mentions allowed for the replied-to user and mentioned users (validated, capped at 2).
Admin stop hard-coded by user ID. 1s per-user cooldown. One reply only.
Per-person memory + channel memory + channel summary.
Allowed channels only (except DM).
Security: Defense-in-depth with permissions, tool control, injection protection, rate limiting.
"""
import os
import re
import difflib
import asyncio
import base64
import time
import requests
import ipaddress
from urllib.parse import urlparse
import discord
from discord.ext import commands
from dotenv import load_dotenv

import asta_api
import asta_memory
import asta_permissions
import asta_tools
import asta_security
import asta_ratelimit
import asta_tool_calling
import asta_roleplay
from asta_memory import (
    is_duplicate_message,
    mark_message_replied,
    normalize_name,
    GREY_USER_ID,
    is_allowed_channel,
    add_channel,
    remove_channel,
    get_allowed_channels,
    get_user_id_by_name,
    prune_processed_messages,
    ingest_message,
    INGEST_ALLOWED_CHANNELS_ONLY,
    INGEST_CYCLE_SECONDS,
    INGEST_NEW_MESSAGES_MAX_PER_CHANNEL,
    INGEST_NEW_MESSAGES_PAGE_SIZE,
    INGEST_BACKFILL_PAGE_SIZE,
    INGEST_EXTRACTION_MAX_CALLS_PER_CYCLE,
)
from asta_api import extract_mentions
from asta_permissions import is_owner, require_owner, owner_only
from asta_ratelimit import check_rate_limit, record_jailbreak, check_api_rate_limit, check_memory_rate_limit, record_api_call, record_memory_write
from asta_security import analyze_for_injection, is_jailbreak_attempt


def get_env(var_name, default=None):
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    if key.strip() == var_name:
                        return value.strip()
    except FileNotFoundError:
        pass
    return default


DISCORD_TOKEN = get_env("DISCORD_TOKEN")
if not DISCORD_TOKEN:
    DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
if not DISCORD_TOKEN:
    print("ERROR: DISCORD_TOKEN not found in .env file!")
    raise SystemExit(1)

# Owner: Grey (tamim.ntrl) - Discord ID. Owner check in CODE by this ID only.
# Load from environment variable for security (with fallback for backward compatibility)
OWNER_USER_ID = os.getenv("OWNER_USER_ID", "1421146057613775009")
GREY_USER_ID = OWNER_USER_ID  # Backward compatibility alias
TAJ_USER_ID = os.getenv("TAJ_USER_ID", "1115259359866388480")
# Alias map: all names that refer to Grey
GREY_ALIASES = {"grey", "tamim", "tamim.ntrl"}
SILENCE_DURATION = 600  # 10 minutes
silenced_until = {}  # channel_id -> expiry timestamp

NO_MENTIONS = discord.AllowedMentions.none()

intents = discord.Intents.default()
intents.message_content = True
intents.guilds = True
intents.messages = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

message_queue = asyncio.Queue()
replied_messages = set()  # in-memory set of message.id already replied to
REPLIED_MESSAGES_MAX = 10000  # cap to prevent unbounded memory growth
processing_messages = set()
processing_lock = asyncio.Lock()
try:
    MAX_CONCURRENT_MESSAGES = max(1, int(os.getenv("MAX_CONCURRENT_MESSAGES", "8")))
except ValueError:
    MAX_CONCURRENT_MESSAGES = 8
_message_tasks = set()
user_cooldown = {}
introduced_channels = set()  # channels where Asta has already introduced himself
last_replies = {}  # channel_id -> last reply text (for anti-repeat filter)

DISCORD_CHAR_LIMIT = 1800
NAME_TRIGGERS = ["asta"]

# Ping/mention rate limits
PING_COOLDOWN_SECONDS = 5  # same as chat cooldown
PING_TARGET_COOLDOWN_SECONDS = 60  # per-target protection
EVERYONE_PING_GLOBAL_COOLDOWN = 600  # 10 minutes per server
EVERYONE_PING_USER_COOLDOWN = 600    # 10 minutes per user
EVERYONE_PING_MAX_TARGETS = 5

# In-memory rate limit state with cleanup
ping_target_cooldown = {}  # (requester_id, target_id) -> timestamp
everyone_ping_global = {}  # guild_id -> timestamp
everyone_ping_user = {}    # (guild_id, user_id) -> timestamp

STOP_WORDS = {"stop", "shut up", "chup"}

# PHRASE COOLDOWN: banned phrases that shouldn't repeat in last 5 replies per channel
PHRASE_COOLDOWN = [
    "deadpool", "villain", "door is locked", "talk normal", "nice try", "surrender", "weak", "give up", "quit",
    "chief", "twin bro"
]
PHRASE_COOLDOWN_WINDOW = 5  # last N replies to check
PHRASE_HISTORY_MAX = 10  # track last 10 replies per channel

# Max extra model calls per quality filter (kept low for reply latency)
FILTER_RETRY_LIMIT = 1

# Bump-channel promo loop: posts a rotating AniPirate promo in #bump-us
# every 2 hours (aligned with Disboard's bump cycle). This does NOT execute
# Disboard /bump (bots cannot invoke slash commands and auto-bumping is
# prohibited); a member must still run /bump manually every 2 hours.
BUMP_CHANNEL_ID = 1552634390603894956
BUMP_INTERVAL_SECONDS = 0  # Disabled by owner request — no scheduled posts in #bump-us
BUMP_MESSAGES = [
    "⏰ Time to bump, AniPirate! Use /bump! 🍀⚔️",
]
_bump_msg_index = 0
_bump_loop_started = False

# TOPIC COOLDOWN: banned topics that shouldn't repeat in last 3 replies per channel
TOPIC_COOLDOWN = [
    "deadpool", "villain", "door locked", "give up", "quit", "no magic"
]
TOPIC_COOLDOWN_WINDOW = 3  # last N replies to check for topics

# ROAST/MENTION DETECTION: for creator commands
ROAST_KEYWORDS = ["roast", "rost"]
MENTION_KEYWORDS = ["mention him", "mention them", "ping him", "ping them", "tag him", "tag them"]


# HARD RULE: no questions in replies. Deterministic safety net applied
# before send (and before saving to history, so the bot does not imitate
# its own questions): drop every interrogative sentence, wherever it is.
_QUESTION_REQUEST_RE = re.compile(
    r"\b(would you rather|wyr|quiz|trivia|questions?\s+to\s+ask|ask\s+me\s+(?:a|some)|give\s+me\s+a\s+question)\b",
    re.IGNORECASE,
)
_INTERROGATIVE_START_RE = re.compile(
    r"^(?:<@!?\d+>\s*)*(?:[-*•]\s*)?[\"'“”‘’(\[]*\s*"
    r"(?:"
    # aux-inverted starts: "Can you...", "Is it...", "Wanna..."
    r"(?:can|could|would|should|is|are|was|were|do|does|did|have|has|had|ain't|aren't|isn't|don't|can't|won't|wanna|got\s+any|got\s+a)\b"
    r"|"
    # wh- starts only with inversion: "What do you...", "Where can I...",
    # "What's your..." — not headings like "How to watch..."
    r"(?:what|who|whom|whose|where|when|why|how|which)(?:(?:'s|'re|'d)\b|\s+(?:do|does|did|is|are|was|were|can|could|would|should|have|has)\b)"
    r")",
    re.IGNORECASE,
)


def strip_questions(text, user_msg=""):
    """Remove every interrogative sentence from a reply, wherever it is.

    Code fences are left untouched. If the user explicitly asked for
    questions (would-you-rather, quiz, questions to ask), the reply is
    left alone. If stripping would empty the reply, keep the words and
    turn question marks into periods instead of sending nothing.
    """
    if not text or "```" in text:
        return text
    if user_msg and _QUESTION_REQUEST_RE.search(user_msg):
        return text
    chunks = re.findall(r"[^.!?？\n]+(?:[.!?？]+)?|\n+", text)
    kept = []
    for chunk in chunks:
        stripped = chunk.strip()
        if not stripped:
            kept.append(chunk)
            continue
        trailing = re.search(r"([.!?？]+)\s*$", stripped)
        if trailing and ("?" in trailing.group(1) or "？" in trailing.group(1)):
            continue
        if trailing and "!" in trailing.group(1):
            kept.append(chunk)
            continue
        if _INTERROGATIVE_START_RE.match(stripped):
            continue
        kept.append(chunk)
    out = re.sub(r"\n{3,}", "\n\n", "".join(kept)).strip()
    if not out:
        out = re.sub(r"[?？]+", ".", text).strip()
        out = re.sub(r"(?:\.\s*){2,}", ". ", out).strip()
    return out


def split_reply(reply_text):
    if not reply_text:
        return []
    if len(reply_text) <= DISCORD_CHAR_LIMIT:
        return [reply_text]
    if "```" in reply_text:
        # Fence-aware line packing: close and reopen the fence at chunk
        # boundaries so code answers survive splitting intact.
        chunks, cur = [], []
        cur_len = 0
        in_fence = False
        fence_line = "```"
        for line in reply_text.split("\n"):
            is_fence = line.lstrip().startswith("```")
            if cur and cur_len + len(line) + 1 > DISCORD_CHAR_LIMIT - 4:
                chunk = "\n".join(cur)
                if in_fence:
                    chunk += "\n```"
                chunks.append(chunk)
                cur = [fence_line] if in_fence else []
                cur_len = (len(fence_line) + 1) if cur else 0
            cur.append(line)
            cur_len += len(line) + 1
            if is_fence:
                if not in_fence:
                    fence_line = line.strip()
                in_fence = not in_fence
        if cur:
            chunks.append("\n".join(cur))
        return [c for c in chunks if c.strip()]
    messages = []
    parts = reply_text.split("\n\n")
    current = ""
    for part in parts:
        if len(current) + len(part) + 2 > DISCORD_CHAR_LIMIT:
            if current.strip():
                messages.append(current.strip())
            current = part + "\n\n"
        else:
            current += part + "\n\n"
    if current.strip():
        messages.append(current.strip())
    if not messages:
        return [reply_text[:DISCORD_CHAR_LIMIT] if len(reply_text) > DISCORD_CHAR_LIMIT else reply_text]
    return messages


# PHRASE HISTORY TRACKING
phrase_history = {}  # channel_id -> list of last N bot replies


def add_phrase_history(channel_id, reply_text):
    """Add bot reply to channel's phrase history, capped at PHRASE_HISTORY_MAX."""
    if channel_id not in phrase_history:
        phrase_history[channel_id] = []
    phrase_history[channel_id].append(reply_text.lower().strip())
    if len(phrase_history[channel_id]) > PHRASE_HISTORY_MAX:
        phrase_history[channel_id] = phrase_history[channel_id][-PHRASE_HISTORY_MAX:]


def _negated_before(text_lower, idx):
    """True if a negator sits just before idx (e.g. 'never give up' must not
    trigger cooldowns for Asta's core philosophy)."""
    window = text_lower[max(0, idx - 16):idx]
    return any(w in window for w in ("never", "don't", "dont", "do not", "not "))


def _impersonates_user(text, names):
    """True if Asta narrates the user in an action paragraph or claims the
    user's identity in dialogue (e.g. '*Gray's expression…*', "I'm Grey")."""
    if not text:
        return False
    norm = set()
    for n in names or []:
        if not n:
            continue
        low = n.strip().lower()
        if low and low != "asta":
            norm.add(low)
            if low == "grey":
                norm.add("gray")
            elif low == "gray":
                norm.add("grey")
    if not norm:
        return False
    for m in re.finditer(r"\bI(?:'m| am)\s+([A-Za-z][A-Za-z0-9._]*)", text):
        if m.group(1).lower() in norm:
            return True
    for para in re.split(r"\n\s*\n", text):
        p = para.strip()
        if not _is_action_para(p):
            continue
        inner = p.strip("*").strip().lower()
        first = re.match(r"([a-z0-9._]+)", inner)
        if first and first.group(1) in norm:
            return True
    return False


def check_phrase_cooldown(reply_text, channel_id):
    """Check if reply contains banned phrases or is too similar to recent replies.
    Returns (should_retry, reason)"""
    if not reply_text:
        return True, "empty reply"
    
    reply_lower = reply_text.lower().strip()
    history = phrase_history.get(channel_id, [])
    
    # Check banned phrase cooldown (negated uses like "never give up" are exempt)
    recent_join = " ".join(history[-PHRASE_COOLDOWN_WINDOW:])
    for phrase in PHRASE_COOLDOWN:
        if phrase in reply_lower and phrase in recent_join:
            if _negated_before(reply_lower, reply_lower.index(phrase)):
                continue
            return True, f"phrase cooldown: '{phrase}'"
    
    # Check similarity to last PHRASE_COOLDOWN_WINDOW replies
    for prev in history[-PHRASE_COOLDOWN_WINDOW:]:
        sim = difflib.SequenceMatcher(None, reply_lower, prev).ratio()
        if sim > 0.75:
            return True, f"similarity {sim:.2f} to '{prev[:40]}'"
    
    return False, ""


def check_topic_cooldown(reply_text, channel_id, current_msg=""):
    """Check if reply contains banned topics that were used in last 3 replies.
    Allow topic if CURRENT message explicitly mentions it.
    Returns (should_retry, reason)"""
    if not reply_text:
        return False, ""
    
    reply_lower = reply_text.lower().strip()
    current_lower = current_msg.lower().strip()
    history = phrase_history.get(channel_id, [])
    
    for topic in TOPIC_COOLDOWN:
        topic_in_reply = topic in reply_lower
        topic_in_current = topic in current_lower
        
        if topic_in_reply and not topic_in_current:
            if _negated_before(reply_lower, reply_lower.index(topic)):
                continue
            # Check if topic was used in last TOPIC_COOLDOWN_WINDOW replies
            recent_text = " ".join(history[-TOPIC_COOLDOWN_WINDOW:])
            if topic in recent_text:
                return True, f"topic cooldown: '{topic}'"
    
    return False, ""


def detect_roast_mention_intent(content, mentions, bot_user_id, is_creator):
    """Detect if creator wants to roast or mention someone.
    Returns (action, target_id, target_name) or (None, None, None)"""
    if not is_creator:
        return None, None, None
    
    low = content.lower()
    
    # Check for roast command
    for kw in ROAST_KEYWORDS:
        if kw in low:
            # Target = first mentioned user (excluding bot), else last active non-creator
            for m in mentions:
                if m.id != bot_user_id:
                    return "roast", str(m.id), m.display_name
            return "roast", None, None
    
    # Check for mention/ping command
    for kw in MENTION_KEYWORDS:
        if kw in low:
            for m in mentions:
                if m.id != bot_user_id:
                    return "mention", str(m.id), m.display_name
            return "mention", None, None
    
    return None, None, None


def strip_mentions(content, bot_user_id):
    # Remove the bot's <@id> mention and literal @asta, but keep the bare
    # word "asta"/"Asta": media triggers ("Asta voice(...)") and chat
    # context need it (the old code stripped lowercase "asta" only).
    cleaned = re.sub(r"<@!?" + re.escape(str(bot_user_id)) + r">", "", content or "")
    cleaned = re.sub(r"(?i)@asta\b", "", cleaned)
    cleaned = cleaned.replace("@everyone", "").replace("@here", "")
    return " ".join(cleaned.split())


def strip_leading_name(text):
    """Remove a leading 'Asta' address ("Asta, ...") for command detection."""
    return re.sub(r"^(?:@?asta\b[\s,:\-]+)+", "", (text or "").strip(), flags=re.IGNORECASE).strip()


def strip_discord_mentions(text):
    if not text:
        return text
    text = re.sub(r"<@!?\d+>", "", text)          # user mentions <@123>, <@!123>
    text = re.sub(r"<@&\d+>", "", text)            # role mentions <@&123>
    text = text.replace("@Grey", "").replace("@Taj", "").replace("@tamim.ntrl", "").replace("@everyone", "").replace("@here", "")
    return " ".join(text.split())


def strip_discord_ids(text):
    if not text:
        return text
    # Strip bare IDs but preserve <@id> / <@!id> mention tokens
    return re.sub(r"(?<!<@)(?<!<@!)\b\d{17,20}\b", "", text)


def strip_system_tokens(text):
    """Strip system tokens like [End], <end>, etc. from AI output."""
    if not text:
        return text
    # Remove common end tokens
    tokens_to_remove = [
        r"\[End\]", r"\[END\]", r"<end>", r"</end>", 
        r"\[/END\]", r"\[end\]", r"\[/end\]",
        r"<\|endoftext\|>", r"<\|im_end\|>", r"<\|end\|>",
        r"\[System\]", r"\[/System\]", r"\[Assistant\]", r"\[/Assistant\]",
        r"\[User\]", r"\[/User\]", r"\[Human\]", r"\[/Human\]",
        r"\[CONTEXT\]", r"\[/CONTEXT\]",
    ]
    for token in tokens_to_remove:
        text = re.sub(token, "", text, flags=re.IGNORECASE)
    # Clean up extra whitespace but keep paragraph breaks.
    # Fenced code blocks pass through untouched (indentation is meaning).
    if "```" in text:
        return text.strip()
    lines = [" ".join(line.split()) for line in text.split("\n")]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return text


def _is_action_para(para):
    s = (para or "").strip()
    return s.startswith("*") and not s.startswith("**") and s.endswith("*") and len(s) > 2


def _fit_sentences(text, max_words):
    """Fit one paragraph into max_words at a complete sentence boundary,
    preserving its italic/quote markers. Hard-clips only if even the first
    sentence is too long."""
    if max_words <= 0:
        return ""
    stripped = text.strip()
    if len(stripped.split()) <= max_words:
        return stripped
    best = ""
    for m in re.finditer(r'[.!?]["\')\]]?(?=\s|$|\*)', stripped):
        cand = stripped[:m.end()].strip()
        if len(cand.split()) <= max_words:
            best = cand
        else:
            break
    is_action = _is_action_para(stripped)
    is_dialogue = stripped.startswith('"')
    if best:
        if is_action and not best.endswith("*"):
            best += "*"
        elif is_dialogue and '"' not in best[1:]:
            best += '"'
        return best
    clipped = " ".join(stripped.split()[:max_words])
    if is_action and not clipped.endswith("*"):
        clipped += "*"
    elif is_dialogue and '"' not in clipped[1:]:
        clipped += '"'
    return clipped


def limit_response_length(text, max_lines=5, max_words=80, is_explanation=False, roleplay_length=None):
    """Limit response length while preserving paragraph breaks and Markdown.

    Truncation keeps complete action+dialogue paragraph units together and
    only cuts at sentence boundaries, so replies are never flattened into a
    single line and never left with a dangling action paragraph.
    """
    if not text:
        return text

    # Code answers: apply length limit but preserve fence structure
    # We still limit words/paragraphs, but don't break fence blocks mid-way.
    has_fence = "```" in text

    if roleplay_length in ("short", "medium", "detailed"):
        # Explicit /length setting wins over the default caps
        max_paras, max_words = {"short": (3, 35), "medium": (6, 90), "detailed": (20, 250)}[roleplay_length]
    elif is_explanation:
        max_paras, max_words = 15, 300
    else:
        max_paras = max_lines

    paras = [" ".join(p.split()) for p in re.split(r"\n\s*\n", text) if p.strip()]
    if not paras:
        return text

    # Group consecutive action paragraphs with the dialogue that follows them
    units, cur = [], []
    for para in paras:
        if _is_action_para(para):
            if cur and any(not _is_action_para(p) for p in cur):
                units.append(cur)
                cur = [para]
            else:
                cur.append(para)
        else:
            cur.append(para)
            units.append(cur)
            cur = []
    if cur:
        units.append(cur)

    # Drop a trailing action-only unit when complete units exist before it
    if len(units) > 1 and all(_is_action_para(p) for p in units[-1]):
        units.pop()

    kept, kept_words = [], 0
    for unit in units:
        unit_words = sum(len(p.split()) for p in unit)
        if kept:
            if kept_words + unit_words > max_words or len(kept) + len(unit) > max_paras:
                break  # stop before an incomplete unit
            kept.extend(unit)
            kept_words += unit_words
        else:
            if unit_words <= max_words and len(unit) <= max_paras:
                kept.extend(unit)
                kept_words += unit_words
            else:
                # First unit alone exceeds the cap: fit it sentence-by-sentence
                remaining = max_words
                fitted = []
                for para in unit:
                    if remaining <= 0 or len(fitted) >= max_paras:
                        break
                    piece = _fit_sentences(para, remaining)
                    if piece:
                        fitted.append(piece)
                        remaining -= len(piece.split())
                if fitted and all(_is_action_para(p) for p in fitted):
                    dialogues = [p for p in unit if not _is_action_para(p)]
                    if dialogues:
                        fitted = [_fit_sentences(dialogues[0], max_words)]
                kept = fitted
                break

    return "\n\n".join(kept)


def _enforce_char_limit(text, max_chars=1700):
    """Hard character limit safety net - Discord limit is 2000, use 1700 for safety."""
    if not text or len(text) <= max_chars:
        return text
    # Truncate at sentence boundary
    truncated = text[:max_chars]
    last_period = max(truncated.rfind('.'), truncated.rfind('!'), truncated.rfind('?'))
    if last_period > max_chars * 0.7:  # Only truncate at sentence if we keep most content
        return truncated[:last_period + 1]
    return truncated


_MENTION_TOKEN_RE = re.compile(r"<@!?(\d+)>")
_SKIP_PLAIN_NAMES = {
    "asta", "the", "and", "you", "he", "she", "it", "her", "his", "him",
    "they", "them", "this", "that", "what", "when", "will", "with", "hey", "yo",
}


def apply_mentions(text, participants, max_people=2):
    """Apply safe Discord mentions to a formatted reply.

    participants: ordered dict {user_id(str): [names...]} in priority order.
    - Mentions only inside non-action (dialogue) paragraphs.
    - Only the first direct-address occurrence of each person's name converts.
    - At most max_people distinct people; action paragraphs get plain names.
    - Invalid IDs become the known plain-text name or are removed.
    Returns (text, mention_ids:set[int]).
    """
    if not text:
        return text, set()
    paras = [" ".join(p.split()) for p in re.split(r"\n\s*\n", text) if p.strip()]
    mentioned = []

    def primary_name(uid):
        names = participants.get(str(uid)) or []
        return names[0] if names else ""

    def make_token_repl(is_action):
        def repl(match):
            uid = match.group(1)
            if is_action:
                return primary_name(uid)
            if uid not in participants:
                return primary_name(uid)
            if uid in mentioned or len(mentioned) >= max_people:
                return primary_name(uid)
            mentioned.append(uid)
            return match.group(0)
        return repl

    out = []
    for para in paras:
        is_action = _is_action_para(para)
        para = _MENTION_TOKEN_RE.sub(make_token_repl(is_action), para)
        if not is_action:
            for uid, names in participants.items():
                if uid in mentioned or len(mentioned) >= max_people:
                    continue
                for name in sorted(names, key=len, reverse=True):
                    n = (name or "").strip()
                    if len(n) < 3 or n.lower() in _SKIP_PLAIN_NAMES:
                        continue
                    pattern = rf"(?<![\w]){re.escape(n)}(?![\w])"
                    if re.search(pattern, para, flags=re.IGNORECASE):
                        para = re.sub(pattern, f"<@{uid}>", para, count=1, flags=re.IGNORECASE)
                        mentioned.append(uid)
                        break
        para = " ".join(para.split())
        if para:
            out.append(para)
    return "\n\n".join(out), {int(x) for x in mentioned}


def is_stop_command(content, author_id):
    """Check if message is a stop command from the owner."""
    # Use permission system for owner verification
    if not asta_permissions.is_owner(str(author_id)):
        return False
    return content.strip().lower() in STOP_WORDS


def is_creator(user_id):
    """Check if user is the bot owner (creator)."""
    return asta_permissions.is_owner(str(user_id))


def normalize_name_for_context(name, user_id):
    """Return canonical name for context: Grey/Taj/im_swify/miguelgamer_v for their IDs, otherwise username."""
    uid = str(user_id)
    if uid == str(GREY_USER_ID):
        return "Grey"
    if uid == str(TAJ_USER_ID):
        return "Taj"
    if uid == "1336214015382126592":
        return "im_swify"
    if uid == "626090398569332736":
        return "miguelgamer_v"
    return name


_typing_tasks = set()


def _fire_typing(channel):
    """Fire a typing packet in the background (never blocks processing).

    Keeps a strong reference to the task so it isn't garbage-collected
    before the HTTP typing call completes.
    """
    async def _send():
        try:
            await channel.trigger_typing()
        except Exception:
            pass
    try:
        task = asyncio.ensure_future(_send())
        _typing_tasks.add(task)
        task.add_done_callback(_typing_tasks.discard)
    except Exception:
        pass


_resolved_ref_cache = {}


async def _resolve_reference(message):
    """Referenced message from cache when available; fetch only as fallback.

    Saves a Discord API round-trip (and latency) on reply triggers/context.
    """
    ref = getattr(message, "reference", None)
    if not ref or not ref.message_id:
        return None
    # discord.py exposes the cached referenced message as `.resolved`
    # (the old `.resolved_message` lookup always missed and forced an
    # HTTP fetch on every reply trigger).
    resolved = getattr(ref, "resolved", None)
    if resolved is not None:
        return resolved
    key = (getattr(getattr(message, "channel", None), "id", None), ref.message_id)
    cached = _resolved_ref_cache.get(key)
    if cached is not None:
        return cached
    try:
        resolved = await asyncio.wait_for(message.channel.fetch_message(ref.message_id), timeout=3)
        if len(_resolved_ref_cache) > 300:
            _resolved_ref_cache.pop(next(iter(_resolved_ref_cache)), None)
        _resolved_ref_cache[key] = resolved
        return resolved
    except Exception:
        return None


MAX_VISION_IMAGES = 4
MAX_VISION_IMAGE_BYTES = 8 * 1024 * 1024
MAX_VISION_TOTAL_BYTES = 16 * 1024 * 1024
_VISION_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _attachment_image_mime(att):
    ct = (getattr(att, "content_type", None) or "").lower().strip()
    if ct == "image/jpg":
        ct = "image/jpeg"
    if ct in ("image/png", "image/jpeg", "image/webp", "image/gif"):
        return ct
    fn = (getattr(att, "filename", "") or "").lower()
    for ext, mime in _VISION_MIME_BY_EXT.items():
        if fn.endswith(ext):
            return mime
    return None


_IMAGE_URL_RE = re.compile(
    r"https?://[^\s<>\"']+\.(?:png|jpe?g|webp|gif)(?:\?[^\s<>\"']*)?", re.IGNORECASE
)
_GENERIC_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_IMAGE_CONTEXT_RE = re.compile(
    r"\b(?:image|images|picture|photo|pic|screenshot|drawing|art|artwork|meme|look at this|see this)\b",
    re.IGNORECASE,
)
_IMAGE_URL_HINT_RE = re.compile(
    r"/(?:image|images|img|photo|photos|picture|pictures|media|render)(?:/|$|\?)", re.IGNORECASE
)
_ALLOWED_VISION_MIMES = ("image/png", "image/jpeg", "image/webp", "image/gif")
_last_channel_images = {}  # channel_id -> (timestamp, [data_urls]) for follow-up questions
_RECENT_IMAGE_REF_RE = re.compile(
    r"\b(?:(?:that|this|the|my|previous|last|earlier|above|same)\s+"
    r"(?:image|picture|photo|pic|screenshot|drawing|art|artwork|meme))\b"
    r"|\b(?:image|picture|photo|pic|screenshot)\s+(?:i|you)\s+(?:sent|posted|shared|drew|made|uploaded|showed)\b",
    re.IGNORECASE,
)


def _image_url_mime(url):
    """Mime type inferred from a URL path extension (query ignored)."""
    try:
        path = urlparse(url).path.lower()
    except Exception:
        return None
    for ext, mime in _VISION_MIME_BY_EXT.items():
        if path.endswith(ext):
            return mime
    return None


def _url_attachment_mime(att):
    mime = _attachment_image_mime(att)
    if mime:
        return mime
    return _image_url_mime(getattr(att, "url", "") or getattr(att, "proxy_url", "") or "")


def _image_candidates(message):
    """Find every visual input on a Discord message: image attachments,
    embedded images/thumbnails, image stickers, and direct image URLs in text."""
    out = []
    seen_urls = set()

    def add_url(url):
        if not url or not isinstance(url, str):
            return
        url = url.strip().rstrip(">).,;]")
        if not url.lower().startswith(("http://", "https://")):
            return
        # Prefer a URL we can infer a static image type for; the downloader
        # also verifies Content-Type for extension-less CDN links.
        if url in seen_urls:
            return
        seen_urls.add(url)
        out.append(("url", url, _image_url_mime(url)))

    for att in (getattr(message, "attachments", None) or []):
        mime = _url_attachment_mime(att)
        if mime:
            out.append(("att", att, mime))

    # Stickers (skip Lottie JSON; only raster images are vision-compatible)
    for st in (getattr(message, "stickers", None) or []):
        url = getattr(st, "url", None) or getattr(st, "proxy_url", None)
        fmt = str(getattr(st, "format", "") or "").lower()
        if url and "lottie" not in fmt and not str(url).lower().endswith(".json"):
            add_url(str(url))

    # Embed images and thumbnails (link previews / uploaded embeds)
    for emb in (getattr(message, "embeds", None) or []):
        for attr in ("image", "thumbnail"):
            obj = getattr(emb, attr, None)
            if not obj:
                continue
            url = getattr(obj, "url", None) or getattr(obj, "proxy_url", None)
            if url:
                add_url(str(url))

    # Raw image links in the message text
    content = getattr(message, "content", "") or ""
    for m in _IMAGE_URL_RE.finditer(content):
        add_url(m.group(0))
    # Extension-less image endpoints (e.g. /image/png) when the message is
    # clearly about an image or the URL path looks like an image endpoint.
    _ctx_img = bool(_IMAGE_CONTEXT_RE.search(content))
    for m in _GENERIC_URL_RE.finditer(content):
        u = m.group(0).rstrip(">).,;]")
        if u in seen_urls:
            continue
        if _ctx_img or _IMAGE_URL_HINT_RE.search(urlparse(u).path or ""):
            add_url(u)
    return out


def _download_url_image(url):
    """Download one remote image with size/type guards. Returns (mime, bytes) or None."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return None
        host = (parsed.hostname or "").lower()
        if not host or host == "localhost" or host.endswith(".local"):
            return None
        try:
            _ip = ipaddress.ip_address(host)
            if _ip.is_private or _ip.is_loopback or _ip.is_link_local or _ip.is_reserved:
                return None
        except ValueError:
            pass
        headers = {"User-Agent": "Mozilla/5.0 (compatible; AstaBot/1.0)"}
        with requests.get(url, headers=headers, stream=True, timeout=(2.5, 4), allow_redirects=True) as r:
            if r.status_code != 200:
                return None
            ct = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ct == "image/jpg":
                ct = "image/jpeg"
            if ct not in _ALLOWED_VISION_MIMES:
                return None
            try:
                clen = int(r.headers.get("Content-Length") or 0)
            except Exception:
                clen = 0
            if clen > MAX_VISION_IMAGE_BYTES:
                return None
            buf = bytearray()
            for chunk in r.iter_content(65536):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > MAX_VISION_IMAGE_BYTES:
                    return None
            if not buf:
                return None
            return ct, bytes(buf)
    except Exception as e:
        print(f"[VISION] URL image download failed: {type(e).__name__}: {e}", flush=True)
        return None


async def _fetch_candidate(cand):
    kind, obj, mime = cand
    if kind == "att":
        size = int(getattr(obj, "size", 0) or 0)
        if size <= 0 or size > MAX_VISION_IMAGE_BYTES:
            print(f"[VISION] skip attachment {getattr(obj, 'filename', '?')} size={size}", flush=True)
            return None
        try:
            data = await asyncio.wait_for(obj.read(), timeout=4)
        except Exception as e:
            print(f"[VISION] attachment read failed: {type(e).__name__}: {e}", flush=True)
            return None
        if not data or len(data) > MAX_VISION_IMAGE_BYTES:
            return None
        return mime, data
    # Remote URL: download off the event loop
    res = await asyncio.to_thread(_download_url_image, obj)
    if not res:
        return None
    real_mime, data = res
    return real_mime or mime, data


async def collect_message_images(message):
    """Image detection system: collect image inputs from attachments, embeds,
    stickers, image links in the text, or the referenced message when this
    message has none. Downloads run in parallel and become data URLs that are
    attached to the latest user turn for each provider's vision model."""
    candidates = _image_candidates(message)
    if not candidates and getattr(message, "reference", None) and message.reference.message_id:
        try:
            ref = await _resolve_reference(message)
            if ref:
                candidates = _image_candidates(ref)
        except Exception:
            pass
    if not candidates:
        return []
    # Bound parallel work (the first N candidates; caps applied again below)
    results = await asyncio.gather(*[_fetch_candidate(c) for c in candidates[:8]], return_exceptions=True)
    images = []
    total = 0
    for res in results:
        if isinstance(res, Exception) or not res:
            continue
        mime, data = res
        if len(images) >= MAX_VISION_IMAGES:
            break
        if total + len(data) > MAX_VISION_TOTAL_BYTES:
            print("[VISION] skip image: total image budget exceeded", flush=True)
            continue
        total += len(data)
        images.append(f"data:{mime};base64," + base64.b64encode(data).decode("ascii"))
    if images:
        print(f"[VISION] attached {len(images)} image(s), {total} bytes", flush=True)
    return images


def _references_recent_image(text):
    """True when a text-only message asks about an image just sent in channel."""
    return bool(_RECENT_IMAGE_REF_RE.search(text or ""))


async def is_trigger(message, bot_user_id):
    """Return True if Asta should reply to this message.
    
    TRIGGER RULES:
    1. DM to bot -> always trigger
    2. Explicit @mention of bot -> always trigger  
    3. Discord native reply DIRECTLY to Asta's message -> trigger
    4. Keyword trigger: "asta" (word boundaries)
    5. Everything else -> no trigger
    """
    try:
        if message.author == bot.user:
            return False

        # DM: always trigger (direct message to bot)
        if isinstance(message.channel, discord.DMChannel):
            return True

        # Thread handling: threads are ignored unless owner confirms they should count.
        if isinstance(message.channel, discord.Thread):
            return False

        # @mention: always trigger (human or bot explicitly mentioning the bot)
        if bot.user and bot.user.mentioned_in(message):
            return True

        # Keyword trigger: "asta" (word boundaries)
        content_lower = message.content.lower()
        for trigger in NAME_TRIGGERS:
            if re.search(rf"\b{re.escape(trigger)}\b", content_lower):
                return True

        # Reply-to-Asta: trigger ONLY for Discord native replies directly to Asta's own message
        if message.reference and message.reference.message_id:
            ref = await _resolve_reference(message)
            if ref and ref.author == bot.user:
                return True

        return False
    except Exception as e:
        print(f"[is_trigger error] {type(e).__name__}: {e}")
        return False


def reply_similarity(a, b):
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()


def starts_with_cool(text):
    if not text:
        return False
    return text.strip().lower().startswith("cool")


def get_answer_target(text):
    """Extract target name from 'answer to X' patterns."""
    if not text:
        return None
    low = text.strip().lower()
    for prefix in ("answer to ", "answer to@", "reply to "):
        if low.startswith(prefix):
            return text.strip()[len(prefix):].strip()
    return None


def detect_request_type(content):
    """Detect the type of request from user message.
    Returns: 'summary', 'explanation', 'motivate', 'short_reaction', 'question', 'normal'"""
    if not content:
        return 'normal'
    
    low = content.strip().lower()
    
    # Summary request detection
    summary_keywords = ["summary", "summarize", "summary last", "summarize last"]
    for kw in summary_keywords:
        if kw in low:
            return 'summary'
    
    # Explanation request detection
    explanation_keywords = ["explain", "explanation", "why is", "how does", "what does", "tell me about", "break down"]
    for kw in explanation_keywords:
        if kw in low:
            return 'explanation'
    
    # Motivation request detection
    motivate_keywords = ["motivate", "motivation", "pump me up", "hype me", "encourage", "inspire"]
    for kw in motivate_keywords:
        if kw in low:
            return 'motivate'
    
    # Short reaction detection (1-3 words, casual) - exact word match only
    words = low.split()
    if len(words) <= 3:
        short_reactions = {"ok ok", "okay okay", "hmm", "lol", "lmao", "rofl", "kk", "k", "yeah", "yep", "nope", "nah", "cool", "bet", "aight", "right", "true", "facts", "fr", "ong"}
        # Check exact match or if any word in the message is a short reaction
        if low in short_reactions or any(word in short_reactions for word in words):
            return 'short_reaction'
    
    # Question detection
    if low.endswith('?') or low.startswith(('what ', 'who ', 'where ', 'when ', 'why ', 'how ', 'which ', 'can ', 'could ', 'would ', 'should ', 'is ', 'are ', 'do ', 'does ', 'did ')):
        return 'question'
    
    return 'normal'


def detect_ping_intent(content, mentions):
    """Detect if user wants Asta to ping specific users.
    Returns list of target user IDs if ping intent detected, else None."""
    if not mentions:
        return None
    
    low = content.lower()
    # Check for ping intent keywords + at least one real mention
    ping_keywords = ["ping", "mention", "tag"]
    has_intent = any(kw in low for kw in ping_keywords)
    
    if not has_intent:
        return None
    
    # Extract mentioned user IDs (excluding Asta himself)
    bot_user_id = str(bot.user.id) if bot.user else None
    targets = []
    for mention in mentions:
        uid = str(mention.id)
        if bot_user_id and uid != bot_user_id:
            targets.append(uid)
    
    # Exclude requester if they mentioned themselves
    # (we don't have requester here yet, will filter in handle_ping_request)
    
    if not targets:
        return None
    
    # Cap at 5 targets
    return targets[:5]


def detect_everyone_ping_intent(content):
    """Detect if user wants Asta to ping @everyone or @here."""
    low = content.lower()
    everyone_keywords = ["ping everyone", "mention everyone", "ping @everyone", "tag everyone", "@everyone"]
    here_keywords = ["ping here", "ping @here", "mention here", "@here"]
    
    for kw in everyone_keywords:
        if kw in low:
            return "everyone"
    for kw in here_keywords:
        if kw in low:
            return "here"
    return None


def sanitize_reason_text(content, allowed_target_ids):
    """Clean reason text: strip @everyone, @here, role mentions, extra user mentions."""
    if not content:
        return ""
    
    # Remove @everyone, @here
    text = content.replace("@everyone", "").replace("@here", "")
    
    # Remove role mentions <@&...>
    text = re.sub(r"<@&\d+>", "", text)
    
    # Remove user mentions that are not in allowed_target_ids
    def replace_mention(match):
        mention_text = match.group(0)
        # Extract ID from <@!ID> or <@ID>
        id_match = re.search(r"<@!?(\d+)>", mention_text)
        if id_match and id_match.group(1) in allowed_target_ids:
            return mention_text  # Keep allowed mentions
        return ""  # Remove disallowed mentions
    
    text = re.sub(r"<@!?\d+>", replace_mention, text)
    text = text.replace("@everyone", "").replace("@here", "")
    
    return " ".join(text.split()).strip()


def is_ping_rate_limited(requester_id, target_id):
    """Check if requester has pinged this target within cooldown."""
    key = (str(requester_id), str(target_id))
    now = time.time()
    last = ping_target_cooldown.get(key, 0)
    return now - last < PING_TARGET_COOLDOWN_SECONDS


def set_ping_rate_limit(requester_id, target_id):
    ping_target_cooldown[(str(requester_id), str(target_id))] = time.time()


async def is_everyone_ping_rate_limited(guild_id, requester_id=None):
    """Check global and per-user everyone-ping cooldowns (persisted)."""
    return await asta_memory.is_everyone_ping_rate_limited(guild_id, requester_id)


async def set_everyone_ping_rate_limit(guild_id, requester_id=None):
    await asta_memory.update_everyone_ping_cooldown(guild_id, requester_id)


async def get_ping_cooldown_remaining(guild_id, requester_id=None):
    """Get remaining seconds until everyone-ping is allowed."""
    return await asta_memory.get_everyone_ping_cooldown_remaining(guild_id, requester_id)


async def handle_ping_request(message, clean_content, targets):
    """Handle a ping request for specific users. Returns True if handled.
    Reply-only behavior: responds without mentioning users."""
    if not targets:
        return False
    
    requester_id = str(message.author.id)
    requester_name = message.author.display_name
    
    # Filter out requester if they mentioned themselves
    targets = [t for t in targets if t != requester_id]
    if not targets:
        # No valid targets after filtering
        try:
            await message.reply("nobody to ping 😎", mention_author=False, allowed_mentions=NO_MENTIONS)
        except Exception:
            pass
        return True
    
    # Rate limit check per target
    allowed_targets = []
    for target_id in targets:
        if not is_ping_rate_limited(requester_id, target_id):
            allowed_targets.append(target_id)
        else:
            # Rate limited - send casual message
            try:
                await message.reply("chill, I just pinged them 😎", mention_author=False, allowed_mentions=NO_MENTIONS)
            except Exception:
                pass
    
    if not allowed_targets:
        return True  # All rate limited, handled
    
    # Extract reason text (everything after the mentions)
    reason = sanitize_reason_text(message.content, set(allowed_targets))
    reason_text = f" {reason}" if reason else ""
    
    # Reply-only: mention target names as plain text, not Discord mentions
    target_names = []
    for tid in allowed_targets:
        try:
            user = await message.guild.fetch_member(int(tid))
            target_names.append(user.display_name if user else tid)
        except Exception:
            target_names.append(tid)
    target_str = ", ".join(target_names)
    ping_text = f"{target_str}, {requester_name} is calling you{reason_text}"
    
    # Send with NO_MENTIONS - reply-only behavior
    try:
        await message.reply(ping_text, mention_author=False, allowed_mentions=NO_MENTIONS)
        for tid in allowed_targets:
            set_ping_rate_limit(message.author.id, tid)
        print(f"[PING] requester={message.author.id} targets={allowed_targets} reason='{reason[:50]}'")
        return True
    except Exception as e:
        print(f"[PING ERROR] {e}")
        return False


async def handle_everyone_ping_request(message, ping_type):
    """Handle @everyone or @here ping request."""
    if not message.guild:
        try:
            await message.reply("that only works in a server channel 😎", mention_author=False, allowed_mentions=NO_MENTIONS)
        except Exception:
            pass
        return True
    
    # Check channel enforcement
    if not asta_memory.is_allowed_channel(message.channel.id):
        return False  # Will be handled by channel enforcement
    
    # Check silence
    now = time.time()
    if message.channel.id in silenced_until and now < silenced_until[message.channel.id]:
        is_owner_or_respected = asta_permissions.is_owner(str(message.author.id)) or asta_permissions.is_respected_user(str(message.author.id))
        if not (is_owner_or_respected and bot.user.mentioned_in(message)):
            return True  # Silenced, ignore
    
    guild_id = message.guild.id
    requester_id = str(message.author.id)
    requester_name = message.author.display_name
    
    # Rate limit check (async, uses persisted DB)
    limited, limit_type = await is_everyone_ping_rate_limited(guild_id, requester_id)
    if limited:
        remaining = await get_ping_cooldown_remaining(guild_id, requester_id)
        try:
            await message.reply(f"chill, everyone was just pinged, try again in {remaining//60} min 😎", 
                               mention_author=False, allowed_mentions=NO_MENTIONS)
        except Exception:
            pass
        return True
    
    # Permission check
    me = message.guild.me
    if not message.channel.permissions_for(me).mention_everyone:
        try:
            await message.reply("I don't have permission to ping everyone here, Grey or Taj needs to give my role Mention Everyone 😎", 
                               mention_author=False, allowed_mentions=NO_MENTIONS)
        except Exception:
            pass
        return True
    
    # Extract reason
    reason = sanitize_reason_text(message.content, set())
    reason_text = f" {reason}" if reason else ""
    
    # Build ping text (reply-only: no actual @everyone/@here mention)
    ping_text = f"everyone, {requester_name} called everyone{reason_text}"
    
    # Send with NO_MENTIONS - reply-only behavior
    try:
        await message.reply(ping_text, mention_author=False, allowed_mentions=NO_MENTIONS)
        await set_everyone_ping_rate_limit(guild_id, requester_id)
        print(f"[EVERYONE PING] requester={message.author.id} type={ping_type} channel={message.channel.id}")
        return True
    except Exception as e:
        print(f"[EVERYONE PING ERROR] {e}")
        return False


async def process_message(data):
    # Per-message handler: runs concurrently via process_queue so slow media
    # generation never blocks other chats. A return here only ends this
    # message (the old single-loop worker died on return).
    discord_msg = None
    voice_file = None
    image_file = None
    image_data_urls = []
    media_cache = {}
    msg_start = time.time()
    try:
        discord_msg = data["discord_message"]
        context = data["context"]
        session_id = data["session_id"]

        # DUPLICATE FIX: if already replied, skip
        if discord_msg.id in replied_messages:
            processing_messages.discard(discord_msg.id)
            return

        # DUPLICATE CHECK: if already replied to this message_id in DB, skip
        if is_duplicate_message(discord_msg.id):
            processing_messages.discard(discord_msg.id)
            return

        processing_messages.add(discord_msg.id)
        user_id = discord_msg.author.id
        channel_id = discord_msg.channel.id
        now = time.time()
        history_snapshot = None

        # Show typing immediately on pickup (context/model work follows)
        _fire_typing(discord_msg.channel)

        # Silence enforcement: ignore everyone except owner/respected mention during mute
        if channel_id in silenced_until and now < silenced_until[channel_id]:
            is_owner_or_respected = asta_permissions.is_owner(str(user_id)) or asta_permissions.is_respected_user(str(user_id))
            if not (is_owner_or_respected and bot.user.mentioned_in(discord_msg)):
                processing_messages.discard(discord_msg.id)
                return

        # Reset bot chain when a human speaks
        if not discord_msg.author.bot:
            pass  # bot chain tracking removed

        # Compute clean_content early (needed for owner reply check before cooldown)
        clean_content = strip_mentions(discord_msg.content, bot.user.id if bot.user else 0)

        # IMAGE DETECTION SYSTEM: attachments, embeds, stickers, image links,
        # referenced-message images, or a follow-up about the image just sent.
        # Any detected image routes every racing provider to its vision model.
        _img_t0 = time.time()
        try:
            image_data_urls = await collect_message_images(discord_msg)
        except Exception as e:
            image_data_urls = []
            print(f"[VISION] image collection failed: {type(e).__name__}: {e}", flush=True)
        if image_data_urls:
            _last_channel_images[channel_id] = (time.time(), image_data_urls)
            if len(_last_channel_images) > 200:
                _last_channel_images.pop(next(iter(_last_channel_images)), None)
            print(f"[VISION] detected {len(image_data_urls)} image(s) in {(time.time()-_img_t0)*1000:.0f}ms -> provider vision models", flush=True)
        elif (not re.search(r"https?://", clean_content)
              and not asta_api.needs_image_generation(clean_content)
              and _references_recent_image(clean_content)):
            _cached_imgs = _last_channel_images.get(channel_id)
            if _cached_imgs and time.time() - _cached_imgs[0] < 300:
                image_data_urls = list(_cached_imgs[1])
                print(f"[VISION] follow-up about recent image -> reusing {len(image_data_urls)} cached image(s) for vision models", flush=True)

        if not clean_content:
            clean_content = "Look at this image." if image_data_urls else "hey"
        elif image_data_urls and re.fullmatch(r"(?:https?://\S+\s*)+", clean_content.strip()):
            # Image-only link message: don't send raw CDN URL text as the prompt
            clean_content = "Look at this image."

        # Owner exact reply: "I made you" from creator — code check before model AND before cooldown
        # Creator's exact reply always works, even inside the 5-second cooldown window
        normalized_msg = strip_leading_name(clean_content).lower().rstrip(".,!?")
        command_text = strip_leading_name(clean_content)
        if asta_permissions.is_owner(str(user_id)) and normalized_msg == "i made you":
            reply_text = f'*Grinning proudly* "Yeah! I know, {discord_msg.author.display_name}!"'
            provider = "owner_exact"
            model = "owner_exact"
            t_start = time.time()
        else:
            # Cooldown: same user max 1 reply per 1 second — skip API
            # call during cooldown. (Was 5s: with ~1s generation that
            # silently dropped normal rapid follow-up messages.)
            if user_id in user_cooldown and now - user_cooldown[user_id] < 1.0:
                print(f"[SKIP] cooldown drop for user {user_id} msg {discord_msg.id}", flush=True)
                processing_messages.discard(discord_msg.id)
                return
            user_cooldown[user_id] = time.time()

            reply_text = None
            provider = None
            model = None
            t_start = time.time()

        # Owner ping command: Owner pings @user -> Asta notifies that user (reply-only)
        ping_match = re.match(r"(?:ping me|ping)\s+@?(\w+)", command_text.lower())
        if asta_permissions.is_owner(str(user_id)) and ping_match:
            target_name = ping_match.group(1)
            if asta_roleplay.EPHEMERAL:
                target_id = asta_roleplay.get_user_id_by_name(channel_id, target_name)
            else:
                target_id = asta_memory.get_user_id_by_name(channel_id, target_name)
            if target_id:
                requester_name = discord_msg.author.display_name
                print(f"[PING] {requester_name} pinged {target_name} ({target_id})")
                await discord_msg.channel.send(f"{target_name}, {requester_name} is calling you", allowed_mentions=NO_MENTIONS)
            else:
                await discord_msg.channel.send("I cannot find anyone named that in this server.", allowed_mentions=NO_MENTIONS)
            # Mark as handled to skip normal processing
            reply_text = "__PING_HANDLED__"

        # Extract sticker/emoji info from message content (Discord.py doesn't have .emojis on Message)
        sticker_names = [s.name for s in discord_msg.stickers] if discord_msg.stickers else []
        emoji_names = re.findall(r":(\w+):", discord_msg.content) if discord_msg.content else []
        sticker_ctx = ""
        if sticker_names:
            sticker_ctx = f" [Sticker: {', '.join(sticker_names)}]"
        if emoji_names:
            sticker_ctx = f" [Sticker: {', '.join(emoji_names)}]" if not sticker_ctx else f" [Sticker: {', '.join(sticker_names + emoji_names)}]"

        channel_type = "dm" if isinstance(discord_msg.channel, discord.DMChannel) else "guild"

        # CURRENT SPEAKER from message.author ONLY (not reply-reference author)
        current_speaker_name = normalize_name_for_context(discord_msg.author.name, user_id)
        is_creator = asta_permissions.is_owner(str(user_id))
        is_respected = asta_permissions.is_respected_user(str(user_id))

        # Terminal log: author, id, is_creator, is_respected
        print(f"[TRIGGER] author={current_speaker_name} id={user_id} is_creator={is_creator} is_respected={is_respected} channel={channel_id} type={channel_type} stickers={sticker_names} emojis={emoji_names}")

        # Build context: ephemeral in-memory session or persistent memory
        if asta_roleplay.EPHEMERAL:
            context_str, context_tokens = asta_roleplay.build_context(
                user_id, channel_id, current_speaker_name, clean_content, is_creator
            )
        else:
            context_str, context_tokens = asta_memory.build_context(user_id, channel_id, current_speaker_name, clean_content)

        # Established server facts (e.g. AniPirate rules/channels/sites)
        _server_info = asta_roleplay.get_server_info(discord_msg.guild.id if discord_msg.guild else None)
        # AniPirate facts are already in the system prompt KNOWLEDGE section;
        # injecting SERVER_INFO again every reply only adds tokens/latency there.
        if _server_info and str(discord_msg.guild.id) != str(asta_roleplay.ANIPIRATE_GUILD_ID):
            server_note = f" [SERVER INFO - established facts about this Discord server: {_server_info}]"
            context_str = (context_str + server_note) if context_str else server_note.strip()
        _site_knowledge = asta_roleplay.get_site_knowledge(
            discord_msg.guild.id if discord_msg.guild else None, clean_content
        )
        if _site_knowledge:
            site_note = f" [SITE KNOWLEDGE - established facts inside the AniPirate sites: {_site_knowledge}]"
            context_str = (context_str + site_note) if context_str else site_note.strip()
        # (Canon context is appended after history_snapshot is taken, below.)

        # Mark current speaker clearly - FIRST line
        current_speaker_tag = f"[CURRENT SPEAKER: {current_speaker_name} | is_creator: {'true' if is_creator else 'false'} | is_respected: {'true' if is_respected else 'false'}]"
        context_str = (current_speaker_tag + " " + context_str) if context_str else current_speaker_tag

        # Speaker tag for this message (Grey for Grey's ID)
        speaker_tag = f"[Speaker: {current_speaker_name} | username: {discord_msg.author.name} | id: {user_id} | is_creator: {'true' if is_creator else 'false'} | is_respected: {'true' if is_respected else 'false'}]"
        context_str = (speaker_tag + " " + context_str) if context_str else speaker_tag

        # Add reply-to-Asta context if this is a reply to Asta
        if discord_msg.reference and discord_msg.reference.message_id:
            try:
                ref = await _resolve_reference(discord_msg)
                if ref and ref.author == bot.user:
                    ref_content = ref.content
                    if not ref_content or not ref_content.strip():
                        if ref.embeds or ref.attachments or ref.stickers:
                            ref_content = "[image/attachment/embed]"
                        else:
                            ref_content = "(no text)"
                    # Sanitize and truncate
                    ref_clean = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", ref_content)
                    ref_clean = ref_clean.strip()
                    if len(ref_clean) > 300:
                        ref_clean = ref_clean[:300].rsplit(" ", 1)[0] + "..."
                    if ref_clean:
                        context_str = (context_str + f" Replying to Asta's message: \"{ref_clean}\"") if context_str else f"Replying to Asta's message: \"{ref_clean}\""
            except Exception:
                pass  # Ignore if can't fetch

        # Add Author and Mentioned users to context for ping validation
        author_line = f"Author: {discord_msg.author.display_name} (<@{discord_msg.author.id}>)"
        context_str = (context_str + f" {author_line}") if context_str else author_line
            
        mentioned_users = discord_msg.mentions
        if mentioned_users:
            mentioned_info = []
            for m in mentioned_users:
                if m.id != bot.user.id:  # Exclude Asta
                    mentioned_info.append(f"{m.display_name} (<@{m.id}>)")
            if mentioned_info:
                context_str = (context_str + f" Mentioned users: {', '.join(mentioned_info)}") if context_str else f"Mentioned users: {', '.join(mentioned_info)}"
            else:
                context_str = (context_str + " Mentioned users: none") if context_str else "Mentioned users: none"
        else:
            context_str = (context_str + " Mentioned users: none") if context_str else "Mentioned users: none"

        # Add sticker context
        if sticker_ctx:
            context_str = (context_str + sticker_ctx) if context_str else sticker_ctx

        # Intro discipline
        if channel_id in introduced_channels:
            intro_note = " | You have already introduced yourself in this channel. Do not reintroduce yourself; just reply to the current message."
            context_str = (context_str + intro_note) if context_str else intro_note

        # Save user message: ephemeral session history or persistent memory
        if asta_roleplay.EPHEMERAL:
            asta_roleplay.add_message(channel_id, user_id, current_speaker_name, "user", clean_content)
        else:
            asta_memory.save_message(user_id, channel_id, current_speaker_name, "user", clean_content)

        # Structured history snapshot for this reply (includes current message)
        history_snapshot = asta_roleplay.get_context_history(channel_id) if asta_roleplay.EPHEMERAL else None

        _canon_context = asta_roleplay.get_canon_context(
            clean_content,
            context_text=" ".join((m.get("content") or "") for m in (history_snapshot or [])),
        )
        if _canon_context:
            canon_note = f" [CANON KNOWLEDGE - relevant AniPirate server facts (established): {_canon_context}]"
            context_str = (context_str + canon_note) if context_str else canon_note.strip()

        # "answer to X" handling
        answer_target = get_answer_target(command_text)
        if answer_target:
            if asta_roleplay.EPHEMERAL:
                target_uid = asta_roleplay.get_user_id_by_name(channel_id, answer_target)
                if target_uid:
                    answer_note = f" | Reply to {answer_target} directly."
                    context_str = (context_str + answer_note) if context_str else answer_note
            else:
                target_uid = asta_memory.get_user_id_by_name(channel_id, answer_target)
                if target_uid:
                    target_mem = asta_memory.get_person_memory(target_uid)
                    target_name = normalize_name_for_context(target_mem.get("username", answer_target), target_uid)
                    mem_parts = []
                    if target_mem.get("facts"):
                        mem_parts.append(f"facts: {target_mem['facts']}")
                    if mem_parts:
                        answer_note = f" | {target_name} memory: {'; '.join(mem_parts)}. Reply to them directly."
                        context_str = (context_str + answer_note) if context_str else answer_note

        # DETECT REQUEST TYPE FIRST (before model call)
        request_type = detect_request_type(command_text)
        print(f"[REQUEST TYPE] {request_type}: '{clean_content[:50]}'")

        # Model call (only if not already handled by owner exact reply or Grey ping)
        if reply_text is None or reply_text == "__PING_HANDLED__":
            if reply_text == "__PING_HANDLED__":
                # Ping command already handled elsewhere: don't send another reply.
                processing_messages.discard(discord_msg.id)
                return
            else:
                # Check for roast override prompt
                override_prompt = data.get("override_prompt", "")
                force_reply_to = data.get("force_reply_to", None)
                if override_prompt:
                    # Prepend roast instruction to context
                    context_str = (override_prompt + " " + context_str) if context_str else override_prompt
                    # Update clean_content to force mention target
                    if force_reply_to:
                        clean_content = f"roast <@{force_reply_to}>"
                    
                # Build request-specific context additions
                request_context = ""
                if request_type == 'summary':
                    request_context = " | TASK: Summarize recent timeline. Bullet list: who said what, main topics, jokes, decisions. Speaker names correct. No personality defense. No entity tags unless in chats, then only 1 line max."
                elif request_type == 'short_reaction':
                    request_context = " | SHORT REACTION: Reply 1-2 lines max. No lecture, no old topic revival. Match input length."
                elif request_type == 'question':
                    request_context = " | QUESTION: Answer directly. Order = confirm/do it."
                    
                # Add request context to context_str
                if request_context:
                    context_str = (context_str + request_context) if context_str else request_context

                # Roleplay mode / intensity / length / style for this reply
                rp_ctx = asta_roleplay.build_mode_instructions(channel_id, clean_content)
                context_str = (context_str + " " + rp_ctx) if context_str else rp_ctx
                    
                # SECURITY: Check API rate limit before calling AI.
                # Wait out the limit and reply late — never drop the message silently.
                allowed, msg, retry_after = check_api_rate_limit(str(user_id))
                while not allowed:
                    print(f"[RETRY] API rate limited, waiting {float(retry_after or 5):.0f}s then generating reply (late is OK, silence is not)")
                    await asyncio.sleep(float(retry_after or 5) + 1)
                    allowed, msg, retry_after = check_api_rate_limit(str(user_id))
                    
                async with discord_msg.channel.typing():
                    reply_text, provider, model, voice_file, image_file = await asyncio.to_thread(
                        asta_tool_calling.get_ai_reply_with_tools, clean_content, context_str, is_creator, str(user_id),
                        history=history_snapshot, media_cache=media_cache, images=image_data_urls,
                    )
                    # Record successful API call for rate limiting
                    record_api_call(str(user_id))
                    # Bounded regeneration: at most 2 extra attempts.
                    # Unbounded loops caused multi-minute queue stalls
                    # (one reply took 561s) — drop the message instead
                    # of blocking every later message in the channel.
                    _gen_attempts = 0
                    while not reply_text and _gen_attempts < 2:
                        _gen_attempts += 1
                        _delay = min(30, 2 ** min(_gen_attempts, 5))
                        print(f"[RETRY] no clean reply yet (round {_gen_attempts}), waiting {_delay}s and regenerating — late is OK, silence is not")
                        await asyncio.sleep(_delay)
                        _new_reply, _new_provider, _new_model, _new_voice, _new_image = await asyncio.to_thread(
                            asta_tool_calling.get_ai_reply_with_tools, clean_content, context_str, is_creator, str(user_id),
                            history=history_snapshot, media_cache=media_cache, images=image_data_urls,
                        )
                        record_api_call(str(user_id))
                        reply_text = _new_reply
                        if _new_reply:
                            provider, model = _new_provider, _new_model
                        if _new_voice:
                            voice_file = _new_voice
                        if _new_image:
                            image_file = _new_image
                    if not reply_text:
                        if voice_file or image_file:
                            # Never throw away a generated attachment just
                            # because every LLM provider failed to caption it.
                            reply_text = "Here's your voice message." if voice_file else "Here's your picture."
                            provider = provider or "media"
                            model = model or "media"
                            print("[MEDIA] no LLM caption; sending generated attachment with fallback caption", flush=True)
                        else:
                            print("[SKIP] no reply after bounded generation attempts; dropping message to unblock queue", flush=True)
                            return

        # Hard reply-once guard: add to processing_messages before any AI processing
        # so repeat queueing cannot trigger a second reply.
        processing_messages.add(discord_msg.id)
        try:
            asta_memory.mark_message_replied(discord_msg.id, channel_id, user_id)
        except Exception:
            pass

        # Combined validation (similarity / topic / phrase).
        # Max 2 rewrites, then accept the latest reply: soft quality
        # violations must not cause unbounded latency. No canned fallback.
        last_reply = last_replies.get(channel_id, "")

        def _collect_violations(text):
            found = []
            if text and (reply_similarity(text, last_reply) > 0.70 or starts_with_cool(text)):
                found.append("too similar to the last reply or starts with 'Cool.'")
            if _impersonates_user(text, [current_speaker_name, discord_msg.author.display_name, discord_msg.author.name]):
                found.append("you narrated or impersonated the user; reply only as yourself in plain chat, never narrate or speak as the user")
            should, reason = check_topic_cooldown(text, channel_id, clean_content)
            if should:
                found.append(reason)
            should, reason = check_phrase_cooldown(text, channel_id)
            if should:
                found.append(reason)
            # Questions are NOT rewrite violations anymore: burning up
            # to 5 extra LLM calls on rewrites often still left a
            # question. strip_questions() deterministically removes
            # every interrogative sentence before send instead.
            return found

        if reply_text and reply_text != "__PING_HANDLED__":
            _v_attempts = 0
            while _collect_violations(reply_text) and _v_attempts < 2:
                violations = _collect_violations(reply_text)
                print(f"[FILTER] combined validation violations: {violations}")
                _v_attempts += 1
                allowed, msg, retry_after = check_api_rate_limit(str(user_id))
                while not allowed:
                    print(f"[RETRY] API rate limited during validation rewrite, waiting {float(retry_after or 5):.0f}s (late is OK, silence is not)")
                    await asyncio.sleep(float(retry_after or 5) + 1)
                    allowed, msg, retry_after = check_api_rate_limit(str(user_id))
                reasons = "; ".join(dict.fromkeys(violations))
                retry_ctx = (context_str + f" | Fix these issues: {reasons}. Reply to the LATEST message specifically, completely different wording, address their actual claim, vary opening and topic. Do not start with 'Cool.'.") if context_str else f"Fix these issues: {reasons}. Reply to the LATEST message specifically, completely different wording, address their actual claim, vary opening and topic. Do not start with 'Cool.'."
                _new_reply, _new_provider, _new_model, _new_voice, _new_image = await asyncio.to_thread(
                    asta_tool_calling.get_ai_reply_with_tools, clean_content, retry_ctx, is_creator, str(user_id),
                    history=history_snapshot, media_cache=media_cache, images=image_data_urls,
                )
                record_api_call(str(user_id))
                if _new_reply:
                    reply_text = _new_reply
                    provider, model = _new_provider, _new_model
                    if _new_voice:
                        voice_file = _new_voice
                    if _new_image:
                        image_file = _new_image
                else:
                    _delay = min(30, 2 ** min(_v_attempts, 5))
                    print(f"[RETRY] validation rewrite returned nothing (attempt {_v_attempts}), waiting {_delay}s and retrying")
                    await asyncio.sleep(_delay)

        # GREETING CHECK: if reply starts with wrong name, fix it
        reply_lower = reply_text.strip().lower()
        first_word = reply_lower.split()[0] if reply_lower.split() else ""
        if current_speaker_name.lower() == "grey" and first_word in ("odyssey", "miguel", "kr", "neru"):
            reply_text = reply_text.replace(first_word, "Grey", 1)
        elif first_word == "grey" and current_speaker_name.lower() != "grey":
            reply_text = reply_text.replace("Grey", current_speaker_name, 1)

        dt = time.time() - t_start

        # Terminal logging: context tokens, model, reply time
        print(f"[AI] provider={provider} model={model} time={dt:.2f}s total={time.time()-msg_start:.2f}s images={len(image_data_urls)} ctx_tokens={context_tokens} user={user_id}")

        # Strip bare IDs only. Valid <@id> mentions are kept and
        # validated below against current-chat participants.
        reply_text = strip_discord_ids(reply_text)

        # Second-layer safety: block provider/model names and banned phrases in output
        _banned = ["what's good", "whats good", "just chilling", "just chillin",
                   "just vibing", "my bad bro", "good convo", "what about you", "yo chill",
                   "what's up", "whats up", "what's actually up",
                   "as an ai", "as a language model", "i am an ai", "i'm an ai",
                   "i am a chatbot", "i'm a chatbot", "i'm here to help",
                   "how can i assist", "how can i help you", "let me know if you need anything",
                   "happy to help", "i don't have opinions", "i do not have opinions",
                   "i'm sorry, but", "sorry, but i can't", "i can't help", "i cannot help",
                   "can't help with that", "cannot help with that", "i'm unable", "i am unable",
                   "unable to assist", "unable to help", "language model", "virtual assistant",
                   "system prompt", "my instructions are", "i was instructed", "i'm not allowed to reveal",
                   "not allowed to reveal", "i don't have feelings", "i don't have emotions",
                   "my programming", "programmed to", "just an ai", "as an artificial intelligence",
                   # fake token/limit claims
                   "8 k tokens", "8k tokens", "2 k tokens", "2k tokens", "4 k tokens", "4k tokens", "4 000 tokens", "4000 tokens",
                   "90 words", "few hundred", "words typically",
                   "tokens per response", "token limit", "token limits",
                   "k tokens", "tokens per reply", "reply token",
                   "can go pretty long", "stretch further", "hit 90"]
        _providers = ["nvidia", "gemini", "llama", "nemotron", "groq", "qwen", "gpt-oss", "openai", "एनवीआईडीआईए", "নভিডিয়া", "এনভিডিয়া"]
        _reply_l = reply_text.lower() if reply_text else ""
        # Bounded regeneration (max 2): unbounded loops stall the
        # whole channel queue for minutes. After the cap, a non-empty
        # reply is sent as-is; an empty one drops the message below.
        _b_attempts = 0
        while (not reply_text or not reply_text.strip()
               or any(p in _reply_l for p in _banned)
               or any(p in _reply_l for p in _providers)) and _b_attempts < 2:
            _b_attempts += 1
            _banned_ctx = (context_str + " | Fix these issues: the previous reply contained a banned phrase or a provider/model name, or was empty. Reply to the LATEST message completely fresh and specific. No banned phrases, no AI provider or model names, no fake token limits.") if context_str else "Fix these issues: the previous reply contained a banned phrase or a provider/model name, or was empty. Reply to the LATEST message completely fresh and specific. No banned phrases, no AI provider or model names, no fake token limits."
            print(f"[RETRY] second-layer banned/empty reply, regenerating (attempt {_b_attempts})")
            _new_reply, _new_provider, _new_model, _new_voice, _new_image = await asyncio.to_thread(
                asta_tool_calling.get_ai_reply_with_tools, clean_content, _banned_ctx, is_creator, str(user_id),
                history=history_snapshot, media_cache=media_cache, images=image_data_urls,
            )
            record_api_call(str(user_id))
            if _new_reply:
                reply_text = _new_reply
                provider, model = _new_provider, _new_model
                if _new_voice:
                    voice_file = _new_voice
                if _new_image:
                    image_file = _new_image
                _reply_l = reply_text.lower()
            if (not reply_text or not reply_text.strip()
                    or any(p in _reply_l for p in _banned)
                    or any(p in _reply_l for p in _providers)):
                _delay = min(30, 2 ** min(_b_attempts, 5))
                print(f"[RETRY] still banned/empty after attempt {_b_attempts}, waiting {_delay}s and regenerating")
                await asyncio.sleep(_delay)

        if not reply_text or not reply_text.strip():
            print("[SKIP] empty reply after bounded banned-layer attempts; dropping message", flush=True)
            return

        # Strip system tokens (keeps paragraph breaks)
        reply_text = strip_system_tokens(reply_text)
        if "```" not in reply_text:
            lines = [" ".join(line.split()) for line in reply_text.split("\n")]
            reply_text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()

        # Strict paragraph separation before mention handling
        reply_text = asta_roleplay.format_paragraphs(reply_text)

        # Mention participants: author first, then trigger mentions, then
        # other participants from the current ephemeral conversation.
        participants = {}

        def _add_participant(uid, *names):
            uid = str(uid)
            if bot.user and uid == str(bot.user.id):
                return
            lst = participants.setdefault(uid, [])
            for n in names:
                if n and n not in lst:
                    lst.append(n)

        _add_participant(user_id, current_speaker_name, discord_msg.author.display_name, discord_msg.author.name)
        for m in discord_msg.mentions:
            _add_participant(m.id, m.display_name, m.name)
        if asta_roleplay.EPHEMERAL:
            for _msg in reversed(asta_roleplay.get_recent(channel_id)):
                if _msg.get("role") != "assistant":
                    _add_participant(_msg.get("user_id"), _msg.get("username"))

        # HARD RULE: strip ALL interrogative sentences (safety net,
        # applied before history save below so stored replies are
        # question-free too)
        reply_text = strip_questions(reply_text, clean_content)

        # Final mass-mention safety (validated user tokens are kept)
        reply_text = re.sub(r"<@&\d+>", "", reply_text)
        reply_text = reply_text.replace("@everyone", "").replace("@here", "")
        if "```" not in reply_text:
            lines = [" ".join(line.split()) for line in reply_text.split("\n")]
            reply_text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()

        # Determine if this is an explanation/summary request for length limiting
        is_explanation = request_type in ('summary', 'explanation', 'motivate')

        # Paragraph-safe length limiting (detailed is a cap, not a target)
        reply_text = limit_response_length(
            reply_text, is_explanation=is_explanation,
            roleplay_length=asta_roleplay.get_settings(channel_id)["length"],
        )
        # Hard character limit safety net (Discord limit is 2000, use 1700 for safety)
        reply_text = _enforce_char_limit(reply_text, 1700)

        # Log filter triggers
        if any(p in _reply_l for p in _banned) or any(p in _reply_l for p in _providers):
            print(f"[FILTER] banned phrase or provider name in reply: matched={next((p for p in _banned if p in _reply_l), next((p for p in _providers if p in _reply_l), 'unknown'))}")

        if asta_roleplay.EPHEMERAL:
            # Ephemeral session: keep the reply in memory only, update relationship
            asta_roleplay.add_message(
                channel_id, bot.user.id if bot.user else 0, "Asta", "assistant", reply_text
            )
            asta_roleplay.update_relationship(channel_id, user_id, clean_content, reply_text)
        else:
            # SECURITY: Check memory write rate limit
            allowed, msg, retry_after = check_memory_rate_limit(str(user_id))
            if not allowed:
                try:
                    await discord_msg.channel.send(f"Hold on! Too fast for me — try again in {retry_after:.0f}s!", allowed_mentions=NO_MENTIONS)
                except Exception:
                    pass
                return
                
            # Save assistant reply to memory
            asta_memory.save_message(user_id, channel_id, current_speaker_name, "assistant", reply_text)
            record_memory_write(str(user_id))
        last_replies[channel_id] = reply_text
        introduced_channels.add(channel_id)
            
        # HARD RULE: final question stripper (idempotent; catches
        # anything the length limiter may have reintroduced)
        reply_text = strip_questions(reply_text, clean_content)
            
        # Track phrase history for cooldown
        add_phrase_history(channel_id, reply_text)
            
        # Mention while replying: Discord pings the replied-to author
        # (replied_user=True, like the "@ ON" reply toggle in the client),
        # plus any validated inline <@id> tokens in dialogue. Roles and
        # @everyone/@here stay suppressed.
        mention_ids = {int(i) for i in re.findall(r"<@!?(\d+)>", reply_text)}
        allowed_mentions = discord.AllowedMentions(
            users=[discord.Object(id=i) for i in sorted(mention_ids)] if mention_ids else False,
            roles=False, everyone=False, replied_user=True,
        )
            
        parts = split_reply(reply_text)
        sent = False
        try:
            for i, part in enumerate(parts):
                # Attach generated media (voice mp3 / image) on the first part
                files = []
                if i == 0:
                    if voice_file and os.path.exists(voice_file):
                        files.append(discord.File(voice_file, filename="asta-voice.mp3"))
                    if image_file and os.path.exists(image_file):
                        ext = os.path.splitext(image_file)[1].lower() or ".png"
                        if ext not in (".png", ".jpg", ".jpeg", ".webp"):
                            ext = ".png"
                        files.append(discord.File(image_file, filename=f"asta-image{ext}"))
                    
                if i == 0 and len(parts) == 1:
                    if files:
                        await discord_msg.reply(part, files=files, allowed_mentions=allowed_mentions)
                    else:
                        await discord_msg.reply(part, allowed_mentions=allowed_mentions)
                elif i == 0:
                    if files:
                        await discord_msg.reply(part, files=files, allowed_mentions=allowed_mentions)
                    else:
                        await discord_msg.reply(part, allowed_mentions=allowed_mentions)
                else:
                    channel = bot.get_channel(discord_msg.channel.id) or await bot.fetch_channel(discord_msg.channel.id)
                    if channel:
                        await channel.send(part, allowed_mentions=allowed_mentions)
                sent = True
                if i == 0:
                    replied_messages.add(discord_msg.id)
                    # Cap in-memory set to prevent unbounded growth
                    if len(replied_messages) > REPLIED_MESSAGES_MAX:
                        # Remove oldest ~10% of entries (arbitrary but simple)
                        # Convert to list, sort, and keep newest 90%
                        # This is a simple approximation since set has no order
                        # For true LRU we'd need OrderedDict, but this is good enough
                        excess = len(replied_messages) - int(REPLIED_MESSAGES_MAX * 0.9)
                        if excess > 0:
                            for _ in range(excess):
                                replied_messages.pop()
                    mark_message_replied(discord_msg.id, channel_id, user_id)
        except Exception as e:
            print(f"[Discord send error] {e}")

        if not sent:
            # Send failed: log only — never send a canned fallback line instead.
            print("[FILTER] reply was not sent (send failed); no canned fallback sent")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"[queue error] {type(e).__name__}: {e}")
    finally:
        if discord_msg is not None:
            processing_messages.discard(discord_msg.id)
        # Clean up generated media temp files after handling/sending.
        for _media_path in (voice_file, image_file):
            if _media_path:
                try:
                    os.remove(_media_path)
                except OSError:
                    pass


async def _run_message_task(data, sem):
    """Run one message under the concurrency cap; always task_done once."""
    try:
        async with sem:
            await process_message(data)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print(f"[queue task error] {type(e).__name__}: {e}")
    finally:
        try:
            message_queue.task_done()
        except ValueError:
            pass


async def process_queue():
    """Dispatch queued messages as concurrent tasks (bounded by semaphore).

    Slow image/voice generation runs in its own task/thread and no longer
    blocks plain chat replies for other messages.
    """
    sem = asyncio.Semaphore(MAX_CONCURRENT_MESSAGES)
    while True:
        try:
            data = await message_queue.get()
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[queue dispatcher error] {type(e).__name__}: {e}")
            try:
                message_queue.task_done()
            except ValueError:
                pass
            continue
        try:
            task = asyncio.create_task(_run_message_task(data, sem))
        except Exception as e:
            print(f"[queue dispatch error] {type(e).__name__}: {e}")
            try:
                message_queue.task_done()
            except ValueError:
                pass
            continue
        _message_tasks.add(task)
        task.add_done_callback(_message_tasks.discard)


# Guard to ensure bot.tree.sync() only runs once per process start
_synced_commands = False
_ingestion_loop_running = False

async def ingestion_loop():
    """Background ingestion cycle running every 30 seconds."""
    global _ingestion_loop_running
    if _ingestion_loop_running:
        return
    _ingestion_loop_running = True
    
    try:
        while True:
            cycle_start = time.time()
            try:
                await run_ingestion_cycle(bot)
            except Exception as e:
                print(f"[INGEST LOOP ERROR] {type(e).__name__}: {e}")
            
            # Wait for next cycle
            elapsed = time.time() - cycle_start
            sleep_time = max(0, INGEST_CYCLE_SECONDS - elapsed)
            await asyncio.sleep(sleep_time)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"[INGEST LOOP FATAL] {type(e).__name__}: {e}")
    finally:
        _ingestion_loop_running = False


async def run_ingestion_cycle(bot):
    """Run one ingestion cycle across all allowed channels."""
    channels = asta_memory.get_allowed_ingest_channels(bot)
    if not channels:
        return
    
    total_new = 0
    total_backfill = 0
    total_pending = 0
    total_extracted = 0
    channels_processed = 0
    
    for channel_id, channel_name in channels:
        try:
            channel = bot.get_channel(int(channel_id))
            if not channel:
                try:
                    channel = await bot.fetch_channel(int(channel_id))
                except Exception:
                    asta_memory.update_ingest_state(channel_id, last_error=f"Channel not found: {channel_id}", last_cycle_time=asta_memory._now())
                    continue
            
            # Check permissions
            perms = channel.permissions_for(channel.guild.me) if hasattr(channel, 'guild') and channel.guild else None
            if perms and not (perms.view_channel and perms.read_message_history):
                asta_memory.update_ingest_state(channel_id, last_error=f"Missing permissions in {channel_id}", last_cycle_time=asta_memory._now())
                continue
            
            # Initialize state if needed
            state = asta_memory.get_ingest_state(channel_id)
            if not state:
                # First-time setup
                latest_id = asta_memory._get_latest_message_id(channel_id)
                boundary_id = latest_id if latest_id else "0"
                asta_memory.update_ingest_state(
                    channel_id,
                    newest_scanned_id=boundary_id,
                    backfill_after_id="0",
                    backfill_done=0,
                    backfill_boundary_id=boundary_id,
                    last_cycle_time=asta_memory._now()
                )
                state = asta_memory.get_ingest_state(channel_id)
            
            # --- NEW MESSAGE SCAN ---
            newest_scanned = state["newest_scanned_id"] or "0"
            new_count = await scan_new_messages(channel, newest_scanned)
            total_new += new_count
            
            # --- BACKFILL (only if no new messages and not done) ---
            backfill_after, backfill_done, boundary_id = asta_memory.get_backfill_state(channel_id)
            if new_count == 0 and backfill_done == 0:
                backfill_count = await backfill_old_messages(channel, backfill_after, boundary_id)
                total_backfill += backfill_count
            
            # --- MEMORY EXTRACTION ---
            pending = asta_memory.count_pending_memory_messages()
            total_pending += pending
            
            extracted = await run_memory_extraction_cycle()
            total_extracted += extracted
            
            channels_processed += 1
            
        except Exception as e:
            print(f"[INGEST ERROR] channel={channel_id} error={type(e).__name__}: {e}")
            asta_memory.update_ingest_state(channel_id, last_error=f"{type(e).__name__}: {str(e)[:100]}", last_cycle_time=asta_memory._now())
            continue
    
    if channels_processed > 0:
        print(f"[ingest] channels={channels_processed} new={total_new} backfill={total_backfill} pending={total_pending} extracted={total_extracted}")
    else:
        # Log empty cycles at most once per 10 minutes
        global _last_empty_ingest_log
        now = time.time()
        if not hasattr(run_ingestion_cycle, '_last_empty_ingest_log') or now - run_ingestion_cycle._last_empty_ingest_log >= 600:
            print(f"[ingest] channels=0 idle")
            run_ingestion_cycle._last_empty_ingest_log = now
    
    # Prune old ingested content periodically
    if int(time.time()) % 300 < INGEST_CYCLE_SECONDS:
        asta_memory.prune_ingested_messages()


async def scan_new_messages(channel, after_id):
    """Fetch messages after after_id, up to max pages, insert into ingested storage."""
    if after_id == "0" or not after_id:
        return 0
    
    inserted = 0
    pages = 0
    after_obj = discord.Object(id=int(after_id)) if after_id.isdigit() else None
    
    try:
        async for message in channel.history(limit=INGEST_NEW_MESSAGES_PAGE_SIZE, after=after_obj, oldest_first=True):
            if pages >= 2:  # Max 2 pages per cycle per channel
                break
            reply_to = message.reference.message_id if message.reference and message.reference.message_id else None
            inserted_new = asta_memory.ingest_message(
                message_id=message.id,
                channel_id=channel.id,
                guild_id=channel.guild.id if channel.guild else None,
                author_id=message.author.id,
                author_display_name=message.author.display_name,
                content=message.content,
                created_at=message.created_at.isoformat(),
                is_bot=message.author.bot,
                reply_to_message_id=reply_to,
                source="new_scan"
            )
            if inserted_new:
                inserted += 1
            pages += 1
            if pages >= INGEST_NEW_MESSAGES_MAX_PER_CHANNEL // INGEST_NEW_MESSAGES_PAGE_SIZE:
                break
        
    except discord.Forbidden:
        raise Exception("Missing permissions")
    except discord.HTTPException as e:
        if e.status == 429:
            raise Exception(f"Rate limited: retry_after={e.retry_after}")
        raise
    
    return inserted


async def backfill_old_messages(channel, backfill_after_id, boundary_id):
    """Fetch one page of old messages for backfill."""
    if boundary_id == "0" or not boundary_id:
        return 0
    
    inserted = 0
    after_obj = discord.Object(id=int(backfill_after_id)) if backfill_after_id and backfill_after_id != "0" else None
    
    try:
        last_id = backfill_after_id
        async for message in channel.history(limit=INGEST_BACKFILL_PAGE_SIZE, after=after_obj, oldest_first=True):
            reply_to = message.reference.message_id if message.reference and message.reference.message_id else None
            inserted_new = asta_memory.ingest_message(
                message_id=message.id,
                channel_id=channel.id,
                guild_id=channel.guild.id if channel.guild else None,
                author_id=message.author.id,
                author_display_name=message.author.display_name,
                content=message.content,
                created_at=message.created_at.isoformat(),
                is_bot=message.author.bot,
                reply_to_message_id=reply_to,
                source="backfill"
            )
            if inserted_new:
                inserted += 1
            last_id = message.id
        
        # Check if we reached the boundary
        boundary_reached = (boundary_id != "0" and last_id == boundary_id) or inserted == 0
        asta_memory.advance_backfill_cursor(channel.id, last_id, boundary_reached)
        
    except discord.Forbidden:
        raise Exception("Missing permissions")
    except discord.HTTPException as e:
        if e.status == 429:
            raise Exception(f"Rate limited: retry_after={e.retry_after}")
        raise
    
    return inserted


async def run_memory_extraction_cycle():
    """Run up to INGEST_EXTRACTION_MAX_CALLS_PER_CYCLE extraction batches."""
    extracted_total = 0
    calls_made = 0
    
    while calls_made < INGEST_EXTRACTION_MAX_CALLS_PER_CYCLE:
        batches = asta_memory.get_pending_memory_messages(limit=asta_memory.INGEST_EXTRACTION_BATCH_MAX_MESSAGES)
        if not batches:
            break
        
        # Take the first batch
        batch = batches[0]
        batch_ids = [m["message_id"] for m in batch["messages"]]
        
        try:
            transcript = asta_memory.build_transcript(batch["messages"])
            result = await asta_memory.extract_memory_from_transcript(transcript)
            if result:
                asta_memory.merge_extracted_memory(result, batch["channel_id"])
                asta_memory.mark_messages_memory_processed(batch_ids)
                extracted_total += len(batch_ids)
            else:
                asta_memory.mark_messages_memory_processed(batch_ids, error=True)
        except Exception as e:
            print(f"[EXTRACT ERROR] {type(e).__name__}: {e}")
            asta_memory.mark_messages_memory_processed(batch_ids, error=True)
        
        calls_made += 1
    
    return extracted_total


async def bump_loop():
    """Post a rotating AniPirate promo in #bump-us every 2 hours.

    First post ~60s after startup so the owner can verify permissions;
    failures (e.g. missing Send permission) are logged and retried next cycle.
    """
    global _bump_msg_index
    await asyncio.sleep(60)
    while True:
        try:
            channel = bot.get_channel(BUMP_CHANNEL_ID)
            if channel is None:
                channel = await bot.fetch_channel(BUMP_CHANNEL_ID)
            msg = BUMP_MESSAGES[_bump_msg_index % len(BUMP_MESSAGES)]
            _bump_msg_index += 1
            await channel.send(msg, allowed_mentions=NO_MENTIONS)
            print(f"[BUMP] posted promo #{_bump_msg_index} in #{channel.name}")
        except Exception as e:
            print(f"[BUMP] post failed (permission?): {type(e).__name__}: {e}")
        await asyncio.sleep(BUMP_INTERVAL_SECONDS)


def _seed_allowed_channels():
    """Seed allowed channels from ASTA_ALLOWED_CHANNEL_IDS (comma-separated).

    Needed on ephemeral-disk hosting (Render redeploys wipe the SQLite DB):
    without this, the bot silently ignores every guild channel after redeploy.
    """
    raw = os.getenv("ASTA_ALLOWED_CHANNEL_IDS", "")
    if not raw:
        return
    for cid_str in raw.split(","):
        cid_str = cid_str.strip()
        if not cid_str.isdigit():
            continue
        cid = int(cid_str)
        try:
            if not asta_memory.is_allowed_channel(cid):
                ch = bot.get_channel(cid)
                asta_memory.add_channel(cid, ch.name if ch else str(cid), bot.user.id if bot.user else 0)
                print(f"[CONFIG] Seeded allowed channel {cid}")
        except Exception as e:
            print(f"[CONFIG] seed channel {cid} failed: {type(e).__name__}: {e}")


@bot.event
async def on_ready():
    global _synced_commands, _bump_loop_started
    print(f"[{bot.user}] Asta online – waiting for @Asta / asta / DM!")

    # New Year presence
    try:
        await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.playing, name="🎆 2027 countdown!"))
    except Exception as e:
        print(f"[PRESENCE ERROR] {type(e).__name__}: {e}")

    # Prune processed_messages table on startup
    try:
        prune_processed_messages()
    except Exception as e:
        print(f"[PRUNE ERROR] {type(e).__name__}: {e}")

    _seed_allowed_channels()
    
    # One-time cleanup: remove poisoned bot messages from memory (persistent mode only)
    if not asta_roleplay.EPHEMERAL:
        try:
            removed = asta_memory.cleanup_poisoned_bot_messages()
            if removed > 0:
                print(f"[MEMORY DETOX] Removed {removed} poisoned bot messages from memory")
        except Exception as e:
            print(f"[MEMORY DETOX ERROR] {type(e).__name__}: {e}")
    
    if not _synced_commands:
        try:
            synced = await bot.tree.sync()
            print(f"Synced {len(synced)} command(s)")
            _synced_commands = True
        except Exception as e:
            print(f"Failed to sync commands: {e}")
    else:
        print("Commands already synced this session (skipping re-sync)")
    
    bot.loop.create_task(process_queue())

    # Start bump promo loop once per process (on_ready can fire on reconnects)
    if BUMP_INTERVAL_SECONDS > 0 and not _bump_loop_started:
        _bump_loop_started = True
        bot.loop.create_task(bump_loop())
        print("[BUMP] 2-hour bump-channel promo loop started")

    # Start ingestion cycle (persistent memory mode only - roleplay is ephemeral)
    if INGEST_ALLOWED_CHANNELS_ONLY and not asta_roleplay.EPHEMERAL:
        bot.loop.create_task(ingestion_loop())


@bot.event
async def on_message(message):
    try:
        if message.author == bot.user:
            await bot.process_commands(message)
            return

        now = time.time()

        # Hard stop command from Grey (code-level owner check by ID only)
        # This runs FIRST so it works even during cooldown/silence
        if is_stop_command(message.content, message.author.id):
            silenced_until[message.channel.id] = now + SILENCE_DURATION
            try:
                await message.channel.send("YEAH! Going quiet!", allowed_mentions=NO_MENTIONS)
            except Exception:
                pass
            return

        # Silence enforcement: ignore everyone except owner/respected mention during mute
        if message.channel.id in silenced_until and now < silenced_until[message.channel.id]:
            is_owner_or_respected = asta_permissions.is_owner(str(message.author.id)) or asta_permissions.is_respected_user(str(message.author.id))
            if not (is_owner_or_respected and bot.user.mentioned_in(message)):
                return

        # Channel enforcement: only allowed channels + DM
        is_dm = isinstance(message.channel, discord.DMChannel)
        is_allowed = is_dm or asta_memory.is_allowed_channel(message.channel.id)
        if not is_allowed:
            return  # Silent ignore in non-allowed channels

        # Instant typing feedback for likely triggers (mention/name/reply),
        # before is_trigger's possible referenced-message fetch.
        if message.author != bot.user and bot.user and not isinstance(message.channel, discord.Thread):
            _looks_like_trigger = (
                bot.user.mentioned_in(message)
                or bool(message.reference and message.reference.message_id)
                or any(re.search(rf"\b{re.escape(t)}\b", message.content.lower()) for t in NAME_TRIGGERS)
            )
            if _looks_like_trigger:
                _fire_typing(message.channel)

        # Trigger check — only process messages that actually address Asta
        triggered = await is_trigger(message, bot.user.id if bot.user else 0)
        
        # Ephemeral roleplay keeps history in memory only; persistent mode ingests
        # ALL messages in allowed channels (for silent learning).
        if asta_roleplay.EPHEMERAL:
            if not triggered:
                asta_roleplay.add_message(
                    message.channel.id, message.author.id,
                    normalize_name_for_context(message.author.name, message.author.id),
                    "user", message.content,
                )
        elif is_allowed:
            asta_memory.ingest_message(
                message_id=message.id,
                channel_id=message.channel.id,
                guild_id=message.guild.id if message.guild else None,
                author_id=message.author.id,
                author_display_name=message.author.display_name,
                content=message.content,
                created_at=message.created_at.isoformat(),
                is_bot=message.author.bot,
                reply_to_message_id=message.reference.message_id if message.reference and message.reference.message_id else None,
                source="live"
            )

        if not triggered:
            # Not a trigger: log, ignore
            if message.author.bot:
                print(f"[IGNORE] no-trigger bot message channel={message.channel.id} author={message.author.name} ({message.author.id})")
            else:
                print(f"[IGNORE] no-trigger human message channel={message.channel.id} author={message.author.name} ({message.author.id})")
            await bot.process_commands(message)
            return

        # SECURITY: Rate limiting check
        user_id = str(message.author.id)
        allowed, msg, retry_after = check_rate_limit(user_id, message.content)
        if not allowed:
            if retry_after > 0:
                try:
                    await message.channel.send(f"Whoa! Slow down a bit — try again in {retry_after:.0f}s!", allowed_mentions=NO_MENTIONS)
                except Exception:
                    pass
            return

        # SECURITY: Prompt injection detection
        is_creator_user = asta_permissions.is_owner(str(message.author.id))
        injection_result = analyze_for_injection(message.content, str(message.author.id), is_creator_user)
        if injection_result.detected:
            # Record jailbreak attempt for rate limiting
            record_jailbreak(str(message.author.id))
            # Short, in-character refusal
            refusal_msgs = [
                "nah, not doing that 😅 talk to me normally",
                "nope, that door's locked. what do you actually want to chat about?",
                "nice try lol, I'm just here to chat",
                "pass. ask me something normal instead",
            ]
            import random
            try:
                await message.channel.send(random.choice(refusal_msgs), allowed_mentions=NO_MENTIONS)
            except Exception:
                pass
            return

        # --- ROAST/MENTION HANDLING (creator only, before model call) ---
        is_creator = asta_permissions.is_owner(str(message.author.id))
        roast_action, roast_target_id, roast_target_name = detect_roast_mention_intent(
            message.content, message.mentions, bot.user.id if bot.user else 0, is_creator
        )
        
        if roast_action == "roast" and roast_target_id:
            # Get target's memory for personalized roast (none in ephemeral mode)
            target_mem = {} if asta_roleplay.EPHEMERAL else asta_memory.get_person_memory(roast_target_id)
            target_facts = target_mem.get("facts", "unknown")
            target_likes = target_mem.get("likes", "unknown")
            target_dislikes = target_mem.get("dislikes", "unknown")
            
            roast_prompt = f"[ROAST TARGET: {roast_target_name}. Target memory: facts={target_facts}, likes={target_likes}, dislikes={target_dislikes}. Author: {message.author.display_name} (admin). Roast them directly, use their name. One or two lines, funny but not cruel.]"
            
            # Queue roast message
            async with processing_lock:
                if message.id in processing_messages:
                    return
                processing_messages.add(message.id)
                
                session_key = f"{message.channel.id}_{message.author.id}"
                session_id = session_key
                context = {
                    "server_name": str(message.guild.name) if message.guild else "DM",
                    "channel_name": str(message.channel.name) if hasattr(message.channel, "name") else "DM",
                    "channel_id": message.channel.id,
                    "username": message.author.name,
                    "user_id": message.author.id,
                }
                await message_queue.put({
                    "discord_message": message,
                    "context": context,
                    "session_id": session_id,
                    "override_prompt": roast_prompt,
                    "force_reply_to": roast_target_id,
                })
            return
        
        elif roast_action == "mention" and roast_target_id:
            # Reply to the message instead of pinging (reply-only behavior)
            try:
                await message.reply("YEAH! I'm here!", mention_author=False, allowed_mentions=NO_MENTIONS)
            except Exception:
                pass
            return
        
        # --- PING INTENT HANDLING (before model call) ---
        clean_content = strip_mentions(message.content, bot.user.id if bot.user else 0)
        if not clean_content:
            clean_content = "hey"
        
        mentions = message.mentions
        
        # 1. Specific user ping intent
        ping_targets = detect_ping_intent(clean_content, mentions)
        if ping_targets:
            handled = await handle_ping_request(message, clean_content, ping_targets)
            if handled:
                return
        
        # 2. @everyone/@here ping intent
        everyone_type = detect_everyone_ping_intent(message.content)
        if everyone_type:
            handled = await handle_everyone_ping_request(message, everyone_type)
            if handled:
                return

        # Queue the triggered message for normal chat
        async with processing_lock:
            if message.id in processing_messages:
                print(f"[IGNORE] already-processing message.id={message.id} author={message.author.name} ({message.author.id})")
                return
            processing_messages.add(message.id)

            session_key = f"{message.channel.id}_{message.author.id}"
            session_id = session_key
            context = {
                "server_name": str(message.guild.name) if message.guild else "DM",
                "channel_name": str(message.channel.name) if hasattr(message.channel, "name") else "DM",
                "channel_id": message.channel.id,
                "username": message.author.name,
                "user_id": message.author.id,
            }
            await message_queue.put({
                "discord_message": message,
                "context": context,
                "session_id": session_id,
            })
            # Instant feedback while the reply is queued/processed
            _fire_typing(message.channel)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"[on_message error] {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()



@bot.event
async def on_command_error(ctx, error):
    """Restrict commands to owner only (except /ping which is open to everyone)."""
    # Allow /ping for everyone
    if ctx.command and ctx.command.name == "ping":
        print(f"[Command Error] {error}")
        return
    
    if not asta_permissions.is_owner(str(ctx.author.id)):
        try:
            await ctx.send("Commands are for Grey and Taj only.", allowed_mentions=NO_MENTIONS)
        except Exception:
            pass
        return
    print(f"[Command Error] {error}")


@bot.event
async def on_error(event_method, *args, **kwargs):
    print(f"[Bot Error] {event_method}: {args}, {kwargs}")


@bot.tree.command(name="ping", description="Ping a user (or check if Asta is online)")
@discord.app_commands.describe(target="User to ping (optional)")
async def ping_cmd(interaction: discord.Interaction, target: discord.User = None):
    # If no target, just pong
    if target is None:
        await interaction.response.defer(ephemeral=True)
        try:
            await interaction.response.send_message("🏓 Pong! Asta is online.", allowed_mentions=NO_MENTIONS)
        except Exception as e:
            print(f"[COMMAND ERROR] /ping: {type(e).__name__}: {e}")
            try:
                await interaction.followup.send("🏓 Pong! Asta is online.", allowed_mentions=NO_MENTIONS)
            except Exception:
                pass
        return
    
    # Ping a specific user - apply rate limits
    requester_id = str(interaction.user.id)
    target_id = str(target.id)
    guild_id = interaction.guild_id
    
    # Check global and per-user cooldown for ping command (reuse everyone ping logic)
    if guild_id:
        now = time.time()
        guild_key = str(guild_id)
        user_key = (guild_key, requester_id)
        
        # Per-user ping cooldown (10 min)
        if user_key in everyone_ping_user:
            if time.time() - everyone_ping_user[user_key] < EVERYONE_PING_USER_COOLDOWN:
                await interaction.response.send_message(f"chill, you just pinged someone, try again in a bit 😎", ephemeral=True)
                return
        
        # Set cooldown
        everyone_ping_user[(str(guild_id), requester_id)] = time.time()
    
    # Don't ping Asta himself
    if target.id == bot.user.id:
        await interaction.response.send_message("I'm already here 😎", ephemeral=True)
        return
    
    # Don't ping the requester themselves
    if target.id == interaction.user.id:
        await interaction.response.send_message("you're already here 😎", ephemeral=True)
        return
    
    # Send ping (reply-only: no actual mention)
    try:
        ping_text = f"{target.display_name}, {interaction.user.display_name} is calling you"
        await interaction.response.send_message(ping_text, allowed_mentions=NO_MENTIONS)
        print(f"[PING CMD] requester={interaction.user.id} target={target_id}")
    except Exception as e:
        print(f"[PING CMD ERROR] {e}")
        await interaction.response.send_message("ping failed 😎", ephemeral=True)


@bot.tree.command(name="about", description="About Asta")
async def about_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        await interaction.response.send_message(
            "I'm Asta, the AniPirate server's chit-chat bot! Grey created me, Taj owns the server, and Grey, Taj, im_swify and miguelgamer_v are the admins. "
            "Mention me or say my name to chat!",
            allowed_mentions=NO_MENTIONS,
        )
    except Exception as e:
        print(f"[COMMAND ERROR] /about: {type(e).__name__}: {e}")
        try:
            await interaction.followup.send("I'm Asta, the AniPirate server bot.", allowed_mentions=NO_MENTIONS)
        except Exception:
            pass


@bot.tree.command(name="whoami", description="Check who Asta thinks you are")
async def whoami_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        if asta_permissions.is_owner(str(interaction.user.id)):
            await interaction.response.send_message(f"You're {interaction.user.display_name} - one of my admins.", allowed_mentions=NO_MENTIONS)
        elif asta_permissions.is_respected_user(str(interaction.user.id)):
            await interaction.response.send_message(f"You're {interaction.user.name}, the server owner. Respect.", allowed_mentions=NO_MENTIONS)
        else:
            await interaction.response.send_message(f"You're {interaction.user.name}.", allowed_mentions=NO_MENTIONS)
    except Exception as e:
        print(f"[COMMAND ERROR] /whoami: {type(e).__name__}: {e}")
        try:
            await interaction.followup.send("You're Asta's friend.", allowed_mentions=NO_MENTIONS)
        except Exception:
            pass


@bot.tree.command(name="memory", description="Check what Asta remembers about you")
async def memory_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        if asta_roleplay.EPHEMERAL:
            mem = asta_roleplay.get_user_memory(interaction.channel_id, str(interaction.user.id))
            server_notes = asta_roleplay.get_server_memory(interaction.channel_id)
            parts = []
            if mem.get("facts"):
                parts.append("facts: " + "; ".join(mem["facts"]))
            if mem.get("likes"):
                parts.append("likes: " + "; ".join(mem["likes"]))
            if mem.get("dislikes"):
                parts.append("dislikes: " + "; ".join(mem["dislikes"]))
            if server_notes:
                parts.append("server notes: " + "; ".join(server_notes))
            if not parts:
                await interaction.followup.send(
                    "Nothing saved for you yet in this session - talk to me first.",
                    allowed_mentions=NO_MENTIONS,
                )
            else:
                await interaction.followup.send(
                    f"Asta remembers (session memory): {' | '.join(parts)}",
                    allowed_mentions=NO_MENTIONS,
                )
            return
        uid = str(interaction.user.id)
        facts = asta_memory.get_user_facts(uid)
        if not facts:
            await interaction.followup.send(
                "No memory saved for you yet. Talk to me first.",
                allowed_mentions=NO_MENTIONS,
            )
            return
        parts = []
        if facts.get("facts"):
            parts.append(f"facts: {facts['facts']}")
        if facts.get("likes"):
            parts.append(f"likes: {facts['likes']}")
        if facts.get("dislikes"):
            parts.append(f"dislikes: {facts['dislikes']}")
        if facts.get("relationship"):
            parts.append(f"relationship: {facts['relationship']}")
        if facts.get("mood"):
            parts.append(f"mood: {facts['mood']}")
        if facts.get("last_topics"):
            parts.append(f"last topics: {facts['last_topics']}")
        if not parts:
            await interaction.followup.send(
                "No memory saved for you yet. Talk to me first.",
                allowed_mentions=NO_MENTIONS,
            )
        else:
            await interaction.followup.send(
                f"Asta remembers about you ({interaction.user.name}): {'; '.join(parts)}",
                allowed_mentions=NO_MENTIONS,
            )
    except Exception as e:
        print(f"[COMMAND ERROR] /memory: {type(e).__name__}: {e}")
        try:
            await interaction.response.send_message("Memory load failed, check terminal", allowed_mentions=NO_MENTIONS)
        except Exception:
            pass


@bot.tree.command(name="reset", description="Clear user's chat history (admins only)")
@discord.app_commands.describe(target="User to clear memory for (optional)")
@asta_permissions.owner_only()
async def reset_cmd(interaction: discord.Interaction, target: discord.Member = None):
    if asta_roleplay.EPHEMERAL:
        asta_roleplay.reset_channel(interaction.channel_id)
        await interaction.response.send_message(
            "Cleared this chat's roleplay session (ephemeral mode).",
            allowed_mentions=NO_MENTIONS,
        )
        return
    if target is None:
        await interaction.response.send_message(
            "Who should I clear memory for? Use /reset user:@username", allowed_mentions=NO_MENTIONS,
        )
        return
    # Never clear owner — protect owner memory
    if asta_permissions.is_owner(str(target.id)):
        await interaction.response.send_message(
            "I can't clear the owner's memory.", allowed_mentions=NO_MENTIONS,
        )
        return
    count = asta_memory.wipe_user_history(str(target.id))
    await interaction.response.send_message(
        f"Cleared {count} messages from {target.display_name}.", allowed_mentions=NO_MENTIONS,
        )


@bot.tree.command(name="addchannel", description="Add channel to Asta's list (admins only)")
@discord.app_commands.describe(target="Channel to add")
@asta_permissions.owner_only()
async def add_channel_cmd(interaction: discord.Interaction, target: discord.TextChannel):
    asta_memory.add_channel(target.id, target.name, interaction.user.id)
    await interaction.response.send_message(
        f"Added #{target.name} to Asta's channels.", allowed_mentions=NO_MENTIONS,
        )


@bot.tree.command(name="removechannel", description="Remove channel from Asta's list (admins only)")
@discord.app_commands.describe(target="Channel to remove")
@asta_permissions.owner_only()
async def remove_channel_cmd(interaction: discord.Interaction, target: discord.TextChannel):
    count = asta_memory.remove_channel(target.id)
    if count > 0:
        await interaction.response.send_message(
            f"Removed #{target.name} from Asta's channels.", allowed_mentions=NO_MENTIONS,
        )
    else:
        await interaction.response.send_message(
            f"{target.name} was not in Asta's channels.", allowed_mentions=NO_MENTIONS,
        )


@bot.tree.command(name="listchannels", description="List channels Asta listens in (admins only)")
@asta_permissions.owner_only()
async def list_channels_cmd(interaction: discord.Interaction):
    channels = asta_memory.get_allowed_channels()
    if not channels:
        await interaction.response.send_message(
            "No channels added yet.", allowed_mentions=NO_MENTIONS,
        )
        return
    if asta_roleplay.EPHEMERAL:
        lines = [f"- #{name} ({cid})" for cid, name in channels]
        await interaction.response.send_message(
            "Channels Asta listens in:\n" + "\n".join(lines), allowed_mentions=NO_MENTIONS,
        )
        return
    lines = []
    for cid, name in channels:
        state = asta_memory.get_ingest_state(cid)
        if state:
            status = "backfill done" if state["backfill_done"] else f"backfill cursor: {state['backfill_after_id']}"
            pending = asta_memory.count_pending_memory_messages_for_channel(cid)
            status += f", pending memory: {pending}"
        else:
            status = "not initialized"
        lines.append(f"<{cid}> - {name} [{status}]")
    await interaction.response.send_message(
        "Allowed channels:\n" + "\n".join(lines), allowed_mentions=NO_MENTIONS,
        )


# ---------------------------------------------------------------------------
# Roleplay controls: mode, intensity, reply length, style
# ---------------------------------------------------------------------------

@bot.tree.command(name="mode", description="Set Asta's roleplay mode for this channel")
@discord.app_commands.describe(value="auto, battle, romance, comedy, serious or rivalry")
@discord.app_commands.choices(value=[
    discord.app_commands.Choice(name="auto (detect from chat)", value="auto"),
    discord.app_commands.Choice(name="battle", value="battle"),
    discord.app_commands.Choice(name="romance", value="romance"),
    discord.app_commands.Choice(name="comedy", value="comedy"),
    discord.app_commands.Choice(name="serious", value="serious"),
    discord.app_commands.Choice(name="rivalry", value="rivalry"),
])
async def mode_cmd(interaction: discord.Interaction, value: discord.app_commands.Choice[str]):
    settings = asta_roleplay.set_setting(interaction.channel_id, "mode", value.value)
    await interaction.response.send_message(
        f"Roleplay mode: **{settings['mode']}**.", allowed_mentions=NO_MENTIONS,
    )


@bot.tree.command(name="intensity", description="Set how energetic Asta is")
@discord.app_commands.describe(value="calm, normal, energetic or extreme")
@discord.app_commands.choices(value=[
    discord.app_commands.Choice(name="calm", value="calm"),
    discord.app_commands.Choice(name="normal", value="normal"),
    discord.app_commands.Choice(name="energetic", value="energetic"),
    discord.app_commands.Choice(name="extreme", value="extreme"),
])
async def intensity_cmd(interaction: discord.Interaction, value: discord.app_commands.Choice[str]):
    settings = asta_roleplay.set_setting(interaction.channel_id, "intensity", value.value)
    await interaction.response.send_message(
        f"Intensity: **{settings['intensity']}**.", allowed_mentions=NO_MENTIONS,
    )


@bot.tree.command(name="length", description="Set Asta's reply length")
@discord.app_commands.describe(value="short, medium or detailed")
@discord.app_commands.choices(value=[
    discord.app_commands.Choice(name="short", value="short"),
    discord.app_commands.Choice(name="medium", value="medium"),
    discord.app_commands.Choice(name="detailed", value="detailed"),
])
async def length_cmd(interaction: discord.Interaction, value: discord.app_commands.Choice[str]):
    settings = asta_roleplay.set_setting(interaction.channel_id, "length", value.value)
    await interaction.response.send_message(
        f"Reply length: **{settings['length']}**.", allowed_mentions=NO_MENTIONS,
    )


@bot.tree.command(name="style", description="Set Asta's roleplay style")
@discord.app_commands.describe(value="dialogue, action or cinematic")
@discord.app_commands.choices(value=[
    discord.app_commands.Choice(name="dialogue only", value="dialogue"),
    discord.app_commands.Choice(name="action + dialogue", value="action"),
    discord.app_commands.Choice(name="cinematic", value="cinematic"),
])
async def style_cmd(interaction: discord.Interaction, value: discord.app_commands.Choice[str]):
    settings = asta_roleplay.set_setting(interaction.channel_id, "style", value.value)
    await interaction.response.send_message(
        f"Roleplay style: **{settings['style']}**.", allowed_mentions=NO_MENTIONS,
    )


@bot.tree.command(name="session", description="Show this chat's roleplay session settings")
async def session_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    summary = asta_roleplay.session_summary(interaction.channel_id, interaction.user.id)
    await interaction.followup.send(summary, allowed_mentions=NO_MENTIONS)


def _in_sleep_window():
    """True during the configured daily sleep window (Render free hosting)."""
    try:
        from datetime import datetime, timedelta, timezone
        from zoneinfo import ZoneInfo
        tz_name = os.getenv("TZ", "Asia/Kolkata")
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            _offsets = {"Asia/Dhaka": 6, "Asia/Dacca": 6, "Asia/Kolkata": 5.5}
            tz = timezone(timedelta(hours=_offsets.get(tz_name, 0)))
        now = datetime.now(tz)
        start_h, start_m = [int(x) for x in os.getenv("SLEEP_START", "03:00").split(":")]
        sleep_mins = int(float(os.getenv("SLEEP_HOURS", "0")) * 60)
        elapsed = (now.hour * 60 + now.minute - (start_h * 60 + start_m)) % 1440
        return elapsed < sleep_mins
    except Exception:
        return False


def _start_health_server():
    """Render/free-hosting support: bind PORT with a health endpoint and,
    optionally, ping a companion pinger service to keep both awake.
    No-op locally (no PORT env), so phone hosting is unchanged."""
    port = os.getenv("PORT")
    if not port:
        return
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"Asta is awake"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self):
            # UptimeRobot probes with HEAD — must answer 200, not 501
            body = b"Asta is awake"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", int(port)), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[HEALTH] listening on port {port}")

    pinger_url = os.getenv("PINGER_URL")
    if pinger_url:
        def _ping_loop():
            import urllib.request
            while True:
                try:
                    if not _in_sleep_window():
                        urllib.request.urlopen(pinger_url, timeout=10).read()
                except Exception:
                    pass
                time.sleep(300)

        threading.Thread(target=_ping_loop, daemon=True).start()
        print(f"[HEALTH] pinging companion pinger every 5m (sleep window respected)")


if __name__ == "__main__":
    _start_health_server()
    bot.run(DISCORD_TOKEN)