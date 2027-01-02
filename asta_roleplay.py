"""
Asta roleplay session layer (ephemeral).

- Conversation history lives in memory only, per Discord channel, and is
  discarded when the bot restarts (no cross-chat or long-term memory).
- Per-channel roleplay settings: mode, intensity, reply length, style.
- Lightweight relationship tracking for the current chat only.
"""
import json
import os
import re
import threading
import time
from collections import deque

# Ephemeral roleplay: conversation state only in this process, never SQLite.
EPHEMERAL = os.getenv("ASTA_EPHEMERAL", "1").strip().lower() not in ("0", "false", "no", "off")

MAX_HISTORY = 500       # bound session storage (speed/memory)
RECENT_IN_CONTEXT = 20  # short-term memory: recent 15-25 raw messages sent per reply
SUMMARY_TRIGGER = 36    # summarise older history once a session grows past this
SUMMARY_KEEP_RAW = 18   # newest raw messages kept verbatim after a summarisation pass

MODES = ("auto", "battle", "romance", "comedy", "serious", "rivalry", "default")
INTENSITIES = ("calm", "normal", "energetic", "extreme")
LENGTHS = ("short", "medium", "detailed")
STYLES = ("dialogue", "action", "cinematic")

_DEFAULT_SETTINGS = {"mode": "auto", "intensity": "normal", "length": "medium", "style": "dialogue"}
_ALLOWED = {"mode": MODES, "intensity": INTENSITIES, "length": LENGTHS, "style": STYLES}

_history = {}       # channel_id -> deque of message dicts
_settings = {}      # channel_id -> settings dict
_relationships = {}  # (channel_id, user_id) -> relationship counters
_summaries = {}     # channel_id -> rolling summary of summarised-away older messages
_summarising = set()  # channel_ids with a summarisation thread in flight

# Session-long memory (in-process, so it survives for the life of the instance
# and is cleared on restart/redeploy). Kept separate from short-term history.
# _user_memory: (channel_id, user_id) -> {"facts": [...], "likes": [...], "dislikes": [...]}
# _server_memory: channel_id -> {"facts": [...]}  (shared channel/server notes)
_user_memory = {}
_server_memory = {}
_memory_counter = {}      # channel_id -> user messages since last extraction
_memory_extracting = set()  # channel_ids with extraction thread in flight
_memory_lock = threading.Lock()
_USER_MEM_CAP = 8
_PREF_MEM_CAP = 6
_SERVER_MEM_CAP = 10
_MEM_EXTRACT_EVERY = 8

_GREY_ID = os.getenv("OWNER_USER_ID", "1421146057613775009")
_TAJ_ID = os.getenv("TAJ_USER_ID", "1115259359866388480")
_IM_SWIFY_ID = "1336214015382126592"
_MIGUELGAMER_ID = "626090398569332736"


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def get_settings(channel_id) -> dict:
    """Current roleplay settings for a channel (copy)."""
    return dict(_settings.get(str(channel_id), _DEFAULT_SETTINGS))


def set_setting(channel_id, key, value) -> dict:
    """Set one roleplay option. Returns the updated settings."""
    if key not in _DEFAULT_SETTINGS:
        raise ValueError(f"unknown setting: {key}")
    value = str(value).lower().strip()
    if value not in _ALLOWED[key]:
        raise ValueError(f"{key} must be one of: {', '.join(_ALLOWED[key])}")
    settings = _settings.setdefault(str(channel_id), dict(_DEFAULT_SETTINGS))
    settings[key] = value
    return dict(settings)


def reset_channel(channel_id):
    """Forget everything about a channel: history, settings, relationships, memory."""
    cid = str(channel_id)
    _history.pop(cid, None)
    _settings.pop(cid, None)
    _summaries.pop(cid, None)
    _summarising.discard(cid)
    _server_memory.pop(cid, None)
    _memory_counter.pop(cid, None)
    _memory_extracting.discard(cid)
    for key in [k for k in _relationships if k[0] == cid]:
        del _relationships[key]
    for key in [k for k in _user_memory if k[0] == cid]:
        del _user_memory[key]


# ---------------------------------------------------------------------------
# Ephemeral conversation history
# ---------------------------------------------------------------------------

def add_message(channel_id, user_id, username, role, content):
    """Append one message to the in-memory history of a channel."""
    content = (content or "").strip()
    if not content:
        return
    history = _history.setdefault(str(channel_id), deque(maxlen=MAX_HISTORY))
    history.append({
        "user_id": str(user_id),
        "username": username or "unknown",
        "role": role,  # "user" or "assistant"
        "content": content,
        "ts": time.time(),
    })
    if role == "user":
        _capture_memory_from_message(str(channel_id), user_id, username, content)
    _maybe_summarise(str(channel_id), history)


# ---------------------------------------------------------------------------
# Session-long memory: user facts/profile and shared server notes
# ---------------------------------------------------------------------------

def _clean_mem_value(value, max_len=140):
    value = re.sub(r"\s+", " ", str(value or "")).strip(" .;:,-–—\"'")
    return value[:max_len]


def _add_unique(items, value, cap):
    value = _clean_mem_value(value)
    if not value:
        return
    low = value.lower()
    for existing in items:
        ex = existing.lower()
        if low == ex:
            return
        if len(low) >= 12 and len(ex) >= 12 and (low in ex or ex in low):
            return
    items.append(value)
    if len(items) > cap:
        del items[: len(items) - cap]


def _user_mem_locked(cid, uid):
    return _user_memory.setdefault(
        (cid, uid), {"facts": [], "likes": [], "dislikes": []}
    )


def _capture_heuristics(cid, uid, content):
    """Fast deterministic capture of explicit preferences/facts."""
    text = content or ""
    facts, likes, dislikes, server = [], [], [], []

    for m in re.finditer(
        r"\bmy fav(?:ou?rite)?\s+([a-z0-9 _-]{1,30}?)\s+is\s+([^.!?\n]{1,80})",
        text, re.IGNORECASE,
    ):
        facts.append(f"favorite {m.group(1).strip()} is {m.group(2).strip()}")

    for m in re.finditer(r"\bmy name is\s+([A-Za-z0-9_.\- ]{1,40})", text, re.IGNORECASE):
        facts.append(f"name is {m.group(1).strip()}")

    for m in re.finditer(
        r"\b(?:i\s+live\s+in|i(?:'m| am)\s+from)\s+([^.!?\n]{1,60})",
        text, re.IGNORECASE,
    ):
        facts.append(f"from {m.group(1).strip()}")

    for m in re.finditer(
        r"\b(?:please\s+)?remember(?:\s+that|\s+this(?:\s+for\s+later)?)?\s*[:,;\-]?\s*([^.!?\n]{3,120})",
        text, re.IGNORECASE,
    ):
        facts.append(m.group(1).strip())

    skip_like_prefixes = (
        "you", "u ", "this", "that", "it", "when", "how", "what", "to ",
    )
    for m in re.finditer(
        r"\bi\s+(?:really\s+|kinda\s+|kind of\s+|truly\s+)?(?:like|love|enjoy|prefer|adore)\s+([^.!?\n]{1,80})",
        text, re.IGNORECASE,
    ):
        val = m.group(1).strip()
        if val and not val.lower().startswith(skip_like_prefixes):
            likes.append(val)

    for m in re.finditer(
        r"\bi\s+(?:really\s+)?(?:hate|dislike|can't stand|cannot stand|don't like|do not like)\s+([^.!?\n]{1,80})",
        text, re.IGNORECASE,
    ):
        val = m.group(1).strip()
        if val:
            dislikes.append(val)

    for m in re.finditer(
        r"\b(?:our|this|the)\s+server\s+(?:is|has|has\s+had|now\s+has|will\s+have|will\s+be|got|just\s+got)\s+([^.!?\n]{1,100})",
        text, re.IGNORECASE,
    ):
        server.append(m.group(0).strip())

    with _memory_lock:
        mem = _user_mem_locked(cid, uid)
        for fact in facts:
            _add_unique(mem["facts"], fact, _USER_MEM_CAP)
        for like in likes:
            _add_unique(mem["likes"], like, _PREF_MEM_CAP)
        for dislike in dislikes:
            _add_unique(mem["dislikes"], dislike, _PREF_MEM_CAP)
        if server:
            smem = _server_memory.setdefault(cid, {"facts": []})
            for fact in server:
                _add_unique(smem["facts"], fact, _SERVER_MEM_CAP)


def _capture_memory_from_message(cid, uid, username, content):
    try:
        _capture_heuristics(cid, uid, content)
        _memory_counter[cid] = _memory_counter.get(cid, 0) + 1
        if _memory_counter[cid] % _MEM_EXTRACT_EVERY == 0 and cid not in _memory_extracting:
            history = list(_history.get(cid, []))
            if len(history) >= 4:
                _memory_extracting.add(cid)
                threading.Thread(
                    target=_extract_memory_chunk,
                    args=(cid, history[-16:]),
                    daemon=True,
                ).start()
    except Exception:
        pass


def _background_llm(prompt, max_tokens=500, temperature=0.2):
    """Background memory/summary call. Uses NVIDIA -> OpenRouter -> Groq so
    background extraction does not compete with the main chat's Groq quota."""
    try:
        import requests
        import asta_api
    except Exception:
        return ""
    providers = []
    if getattr(asta_api, "NVIDIA_API_KEY", None):
        providers.append(("nvidia", asta_api.NVIDIA_URL, {
            "Authorization": "Bearer " + asta_api.NVIDIA_API_KEY,
            "Content-Type": "application/json", "Accept": "application/json",
        }, asta_api.NVIDIA_MODEL))
    if getattr(asta_api, "OPENROUTER_API_KEY", None):
        providers.append(("openrouter", asta_api.OPENROUTER_URL, {
            "Authorization": "Bearer " + asta_api.OPENROUTER_API_KEY,
            "Content-Type": "application/json", "X-Title": "AstaBot",
        }, asta_api.OPENROUTER_PRIMARY))
    if getattr(asta_api, "GROQ_API_KEY", None):
        providers.append(("groq", asta_api.GROQ_URL, {
            "Authorization": "Bearer " + asta_api.GROQ_API_KEY,
            "Content-Type": "application/json",
        }, asta_api.GROQ_MODEL))
    for name, url, headers, model in providers:
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if name == "groq" and str(model).startswith("openai/gpt-oss"):
            payload["reasoning_effort"] = "low"
        if name == "nvidia" and "lightning" in str(model):
            payload["reasoning_effort"] = "none"
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=15)
            if not r.ok:
                continue
            choices = r.json().get("choices", [])
            if not choices:
                continue
            msg = choices[0].get("message", {})
            text = (msg.get("content") or msg.get("reasoning_content") or "").strip()
            if text:
                return text
        except Exception:
            continue
    return ""


def _extract_memory_chunk(cid, chunk):
    """Background LLM pass: tidy user facts/preferences and shared server notes."""
    try:
        users = {}
        lines = []
        for msg in chunk:
            uname = msg.get("username") or "unknown"
            if msg.get("role") == "user" and msg.get("user_id"):
                users[uname.lower()] = str(msg["user_id"])
            lines.append(f"{uname}: {msg.get('content') or ''}")
        transcript = "\n".join(lines)[:4500]
        prompt = (
            "Extract stable memory notes from this Discord chat excerpt for a server bot.\n"
            "Return ONLY valid JSON with this exact shape:\n"
            '{"user_facts":[{"user":"exact username","fact":"..."}],'
            '"user_preferences":[{"user":"exact username","like":"...","dislike":"..."}],'
            '"server_memory":["..."]}\n'
            "Rules: user must be an exact username from the excerpt; include only explicit, "
            "stable statements (identity, projects, roles, preferences, ongoing server events); "
            "no speculation, no questions, no secrets/tokens/personal info; max 4 items per list; "
            "use [] when nothing applies. Plain JSON only, no markdown.\n\n"
            "Chat excerpt:\n" + transcript
        )
        text = _background_llm(prompt, max_tokens=500, temperature=0.2)
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return
        data = json.loads(text[start:end + 1])
        with _memory_lock:
            for item in (data.get("user_facts") or [])[:4]:
                uid = users.get(str(item.get("user", "")).strip().lower())
                fact = _clean_mem_value(item.get("fact"))
                if uid and fact:
                    _add_unique(_user_mem_locked(cid, str(uid))["facts"], fact, _USER_MEM_CAP)
            for item in (data.get("user_preferences") or [])[:4]:
                uid = users.get(str(item.get("user", "")).strip().lower())
                if not uid:
                    continue
                mem = _user_mem_locked(cid, str(uid))
                like = _clean_mem_value(item.get("like"))
                dislike = _clean_mem_value(item.get("dislike"))
                if like:
                    _add_unique(mem["likes"], like, _PREF_MEM_CAP)
                if dislike:
                    _add_unique(mem["dislikes"], dislike, _PREF_MEM_CAP)
            for fact in (data.get("server_memory") or [])[:4]:
                val = _clean_mem_value(fact)
                if val:
                    _add_unique(
                        _server_memory.setdefault(cid, {"facts": []})["facts"],
                        val,
                        _SERVER_MEM_CAP,
                    )
        print(f"[MEMORY] extraction merged for channel {cid}", flush=True)
    except Exception:
        pass
    finally:
        _memory_extracting.discard(cid)


def get_user_memory(channel_id, user_id):
    with _memory_lock:
        mem = _user_memory.get((str(channel_id), str(user_id)))
        if not mem:
            return {"facts": [], "likes": [], "dislikes": []}
        return {k: list(mem.get(k, [])) for k in ("facts", "likes", "dislikes")}


def get_server_memory(channel_id):
    with _memory_lock:
        return list(_server_memory.get(str(channel_id), {}).get("facts", []))


def _maybe_summarise(cid, history):
    """Rule: every chat session is continuously summarised. Once a
    session grows past SUMMARY_TRIGGER messages, older messages are
    summarised in a background thread (fast Groq call) and dropped from
    the raw history, so each reply only sends summary + recent messages
    instead of an ever-growing transcript (prompt size = latency)."""
    if len(history) <= SUMMARY_TRIGGER or cid in _summarising:
        return
    chunk = list(history)[:-SUMMARY_KEEP_RAW]
    if not chunk:
        return
    _summarising.add(cid)
    threading.Thread(target=_summarise_chunk, args=(cid, chunk), daemon=True).start()


def _summarise_chunk(cid, chunk):
    try:
        transcript = "\n".join(f"{m.get('username')}: {m.get('content')}" for m in chunk)[:6000]
        existing = _summaries.get(cid, "")
        prompt = (
            f"Existing summary of earlier chat:\n{existing or '(none)'}\n\n"
            f"New messages to merge into the summary:\n{transcript}\n\n"
            "Write an updated summary (max 120 words) covering who said what, "
            "decisions, jokes and ongoing topics. Plain text only."
        )
        text = _background_llm(prompt, max_tokens=800, temperature=0.3)
        if not text:
            print("[SUMMARY] summarise call returned empty text", flush=True)
            return
        _summaries[cid] = text[:900]
        print(f"[SUMMARY] session summary updated for channel {cid} ({len(text)} chars, dropped {len(chunk)} msgs)", flush=True)
        history = _history.get(cid)
        if history is not None:
            for msg in chunk:
                try:
                    history.remove(msg)
                except ValueError:
                    pass
    except Exception:
        pass
    finally:
        _summarising.discard(cid)


def get_context_history(channel_id):
    """History actually sent to the model: rolling session summary (if
    any) + last RECENT_IN_CONTEXT raw messages."""
    cid = str(channel_id)
    items = []
    summary = _summaries.get(cid)
    if summary:
        items.append({
            "user_id": "0",
            "username": "Asta",
            "role": "assistant",
            "content": f"[Earlier in this chat, summarised]: {summary}",
            "ts": 0,
        })
    items.extend(list(_history.get(cid, []))[-RECENT_IN_CONTEXT:])
    return items


def get_recent(channel_id, limit=RECENT_IN_CONTEXT):
    history = list(_history.get(str(channel_id), []))
    return history if limit is None else history[-limit:]


def get_user_id_by_name(channel_id, name):
    """Resolve a display name inside this chat only."""
    low = (name or "").lower().strip()
    if low in {"grey", "tamim", "tamim.ntrl"}:
        return _GREY_ID
    if low == "taj":
        return _TAJ_ID
    if low == "im_swify":
        return _IM_SWIFY_ID
    if low in {"miguelgamer_v", "miguelgamer"}:
        return _MIGUELGAMER_ID
    for msg in reversed(list(_history.get(str(channel_id), []))):
        if msg["username"].lower() == low:
            return msg["user_id"]
    return None


# ---------------------------------------------------------------------------
# Auto mode detection
# ---------------------------------------------------------------------------

_MODE_PATTERNS = {
    "serious": r"\b(sad|depress\w*|cry\w*|died|death|killed|lonely|scared|afraid|anxious|trauma\w*|serious|suicid\w*|hurting|worried|worry)\b",
    "battle": r"\b(fight\w*|battle|sword\w*|attack\w*|punch\w*|kick\w*|demon\w*|enemy|enemies|spell\w*|slash\w*|strike|dodge\w*|block\w*|combat|duel|spar\w*|train\w*|vs|versus|magic knights?)\b",
    "romance": r"\b(love\w*|crush\w*|kiss\w*|hug\w*|cute|date|blush\w*|heart\w*|marry|marri\w*|girlfriend|boyfriend|romantic|flirt\w*|valentine\w*)\b",
    "rivalry": r"\b(yuno|rival\w*|challenge\w*|competi\w*|race|beat you|stronger than you|1v1|bet you)\b",
    "comedy": r"\b(joke\w*|funny|lol|lmao|haha\w*|meme\w*|roast\w*|prank\w*|silly|clown)\b",
}
_MODE_ORDER = ("serious", "battle", "romance", "rivalry", "comedy")


def detect_mode(text) -> str:
    """Guess the scene mode from the user's message."""
    low = (text or "").lower()
    for mode in _MODE_ORDER:
        if re.search(_MODE_PATTERNS[mode], low):
            return mode
    return "default"


def resolve_mode(channel_id, user_msg) -> str:
    chosen = get_settings(channel_id)["mode"]
    if chosen == "auto":
        return detect_mode(user_msg)
    return chosen


# ---------------------------------------------------------------------------
# Relationship tracking (current chat only)
# ---------------------------------------------------------------------------

# Direct cues aimed at Asta only — bare words like "bro", "love", or "cute"
# about other things/people must not count as relationship signals.
_REL_PATTERNS = {
    "friendship": r"(\bthank(s| you)\b|\byou('re| are) (awesome|amazing|great|the best)\b|\bgreat job\b|\bgood job\b|\bwell done\b|\brespect you\b|\bproud of you\b|\byou helped\b)",
    "friction": r"(\byou('re| are) (stupid|dumb|useless|trash|annoying|lame)\b|\bshut up\b|\bi hate you\b|\b(stupid|dumb|useless) asta\b|\basta,? you('re| are) (stupid|dumb|useless|trash|annoying|lame)\b)",
    "affection": r"(\bi love you\b|\byou('re| are) (cute|handsome|adorable)\b|\bhug you\b|\bkiss you\b|\bdate you\b|\bmarry you\b|\bcrush on you\b)",
    "rivalry": r"(\bfight me\b|\b1v1\b|\bchallenge you\b|\bi challenge you\b|\bstronger than you\b|\bbeat you\b|\brace you\b|\bduel you\b|\bspar with you\b|\bsparring with you\b)",
    "trust": r"(\bi trust you\b|\bbelieve in you\b|\bcan i trust you\b|\brely on you\b|\bbetween us\b|\bkeep (this|it) secret\b|\bconfide in you\b)",
}
_REL_KEYS = ("friendship", "friction", "affection", "rivalry", "trust")


def update_relationship(channel_id, user_id, user_msg, asta_reply=""):
    """Update the per-chat relationship counters from one exchange."""
    key = (str(channel_id), str(user_id))
    rel = _relationships.setdefault(key, {k: 0 for k in _REL_KEYS})
    low = (user_msg or "").lower()
    for name, pattern in _REL_PATTERNS.items():
        if re.search(pattern, low):
            rel[name] = min(10, rel[name] + 1)
    if re.search(_REL_PATTERNS["friendship"], low):
        rel["friction"] = max(0, rel["friction"] - 1)
    return rel


def relationship_summary(channel_id, user_id) -> str:
    rel = _relationships.get((str(channel_id), str(user_id)))
    if not rel:
        return "new acquaintance"
    parts = []
    if rel["friendship"] >= 3:
        parts.append("close friends")
    elif rel["friendship"] >= 1:
        parts.append("friendly")
    if rel["rivalry"] >= 1:
        parts.append("friendly rivals")
    if rel["affection"] >= 1:
        parts.append("romantic tension")
    if rel["trust"] >= 1:
        parts.append("trusting")
    if rel["friction"] >= 2:
        parts.append("some tension")
    return ", ".join(parts) if parts else "acquaintance"


# ---------------------------------------------------------------------------
# Strict paragraph separation
# ---------------------------------------------------------------------------

# Single-asterisk italics only (does not touch **bold**)
_ITALIC_RE = re.compile(r"(?<!\*)\*(?!\*)([^*]+?)\*(?!\*)")
_ONE_WORD_ACTIONS = {
    "laughs", "sighs", "grins", "nods", "shrugs", "smiles", "frowns", "chuckles",
    "gasps", "yells", "shouts", "blinks", "winks", "growls", "snorts", "pants",
    "huffs", "mutters", "mumbles", "scoffs", "pauses", "hesitates",
}


def _is_action(content):
    """Heuristic: is this italic span an action, or just emphasis?"""
    words = content.strip().split()
    if len(words) >= 2:
        return True
    if len(words) == 1 and words[0].strip(".,!?").lower() in _ONE_WORD_ACTIONS:
        return True
    return False


def format_paragraphs(text):
    """Split a reply into separate paragraphs: italic action runs and the
    dialogue between them each become their own paragraph, separated by a
    blank line. Inline emphasis stays inside its sentence. Idempotent."""
    if not text or "*" not in text or "```" in text:
        # Code/fenced replies pass through untouched (indentation is meaning).
        return text.strip() if text else text

    pieces = []
    current = ""
    pos = 0
    for match in _ITALIC_RE.finditer(text):
        if not _is_action(match.group(1)):
            continue  # emphasis, not an action - keep it in the surrounding text
        current += text[pos:match.start()]
        if current.strip():
            pieces.append(current.strip())
        current = ""
        pieces.append(match.group(0).strip())
        pos = match.end()
    current += text[pos:]
    if current.strip():
        pieces.append(current.strip())

    cleaned = []
    for piece in pieces:
        # One paragraph per piece; collapse internal line breaks/spaces
        piece = " ".join(piece.split())
        if piece and (not cleaned or cleaned[-1] != piece):
            cleaned.append(piece)
    # Repair malformed model output: a lone unmatched marker in the last piece
    if cleaned:
        last = cleaned[-1]
        if last.count("*") % 2 == 1 and "**" not in last:
            idx = last.rfind("*")
            head, tail = last[:idx].strip(), last[idx + 1:].strip()
            if head and tail:
                cleaned[-1] = head
                cleaned.append(tail)
            elif tail:
                cleaned[-1] = tail
    return "\n\n".join(cleaned)


# ---------------------------------------------------------------------------
# Prompt context
# ---------------------------------------------------------------------------

def get_participants(channel_id):
    """Map user_id -> latest username for non-assistant speakers in this chat."""
    participants = {}
    for msg in _history.get(str(channel_id), []):
        if msg.get("role") == "assistant":
            continue
        uid = str(msg.get("user_id") or "")
        if uid:
            participants[uid] = msg.get("username") or "unknown"
    return participants


# Established facts about servers Asta operates in (snapshot: 2027-01-02).
# Keyed by Discord guild ID; injected into context only on that server.
ANIPIRATE_GUILD_ID = "1500407284763988098"
SERVER_INFO = {
    ANIPIRATE_GUILD_ID: (
        "AniPirate Discord server — an anime and Western entertainment community (about 690 members). "
        "Owner: Taj (tajlegend). Admins: Grey, Taj, im_swify and miguelgamer_v. Official sites: https://anipirate.xyz/ (main AniPirate index/directory of ad-free sites, apps and tools), https://vyora.fun/ (anime and movies website developed by Taj), and https://animexia.site/ (ad-free anime site made by Taj). "
        "Catalogs change: never claim a specific title is available on those sites unless it is given in SITE KNOWLEDGE for this reply; otherwise direct members to the site links. "
        "Channels include announcement, welcome, guidelines, anipirate-website, chat, introduction, memes, media-vault, partnership, bump-us, help-chat, "
        "support-ticket, other-index-sites, and bot-commands; there are also anime and movies watch-party voice channels. "
        "Server rules: treat everyone respectfully; no bullying, harassment, intimidation, discrimination, or hate speech; no excessive profanity used to attack others; "
        "ages 13+ only; strictly PG-13 with no NSFW (sharing explicit/sexual content means an immediate ban); never share, leak, or request anyone's personal information; "
        "stay on-topic and use designated channels; no spam or flooding; no unsolicited promotion or server invites. "
        "Rule violations can lead to timeouts, kicks, or bans; report misconduct to staff or through support tickets."
    ),
}

# Detailed inside-the-sites knowledge — injected only when the user asks
# about the sites/watching/catalogs, to save tokens on ordinary chat.
SITE_KNOWLEDGE = {
    ANIPIRATE_GUILD_ID: (
        "Inside the AniPirate sites (snapshot 2027-01-02): "
        "1) anipirate.xyz — index updated daily: 658 entries in 14 categories + 256 guides (250 entry guides + 6 standalone guides on Addons & Debrid, Extensions, Repositories, Safety & Help, Tracking & Help), plus Guides, Forum, Accounts, Contribute (add a link), Report broken link and DMCA pages. Categories: Anime (~120 entries: Animexia, Vyora, AniMelo, kstream, CloudStream Next, Stremio, AnimePahe, Miruro, Anikoto, AniWatch, Animesuge), Movie/TV (Watched, AnyFilm, Vidbox, Redflix, Flixer, Nuvio, StreamFlix), App (YoFlix, Revera, aDrama, Hayai, Mangayomi, Kotatsu, Aniyomi, MovieBox, NetMirror), Manga/Manhwa (Comix, MangaFire, Weebcentral, Mihon, Tachiyomi, TCB Scans, Mangago), Music (ArchiveTune, Metrolist, Musify, YMusic, YumaPlayer), Trackers/DB (MyAnimeList, AniList, IMDb, TMDB, Trakt, Simkl, Kitsu, Taizen), Live TV (AerioTV, Ultra TV, SportzXLive, iptvs), Games (FitGirl Repacks, DODI Repacks, SteamUnlocked, SteamRip, Elamigos, Online-Fix), Asian Drama (OnlyKDrama, Asiaflix, KissKH, Kissasian), Donghua-Streaming (Laya, Donghua4K, Donghua World), Tools (Anime Skip), Media-Tools (SmartTube), downloader (Peridot), plus an 18+ Hentai category (adults only; never recommend to minors or bring up in PG-13 chat). Featured entries: Animexia, Vyora, TvMoTo, anipm, Hentai Ocean, AniGato, AnikenTV, AniZen, AnimeZe, AnimeTV, TH3-Anime, ArchiveTune, FitGirl Repacks, SportzXLive, Comix. Related: app.anipirate.xyz, imgdb.xyz. Always the first stop for finding where to watch something. "
        "2) vyora.fun — movies/TV/anime streaming by Taj with Trending, Movies, TV Shows and Anime sections, detail pages with plot/genres/ratings, watchlist saving and continue-watching. Movies/trending (2027-01-02): Avengers: Doomsday, Dune: Part Three, The Hunger Games: Sunrise on the Reaping, Digger, Spider-Man: Brand New Day, Ebenezer, The Odyssey, Ghost Soldier, Werwulf, Ray Gunn, Jumanji: Open World, Project Hail Mary, Dune: Part Two, Revenge, Home Alone. TV: Harry Potter, Dexter: Resurrection, Resident Evil, Primetime. Anime: Doraemon, Sazae-san, Chibi Maruko-chan, Pokémon, Crayon Shin-chan, Detective Conan, Dragon Ball Z, Lupin the 3rd, JoJo's Bizarre Adventure, JUJUTSU KAISEN, Frieren: Beyond Journey's End, Naruto, MONOGATARI Series, Naruto Shippuden. Smoother CDN-powered streaming for movies/TV. "
        "3) animexia.site — ad-free anime by Taj: subtitled and dubbed anime series and anime movies, sections Anime, Anime Movies and TV Shows, follow new episodes, save favorites, resume where you left off. Anime (2027-01-02): Doraemon, Sazae-san, Chibi Maruko-chan, Pokémon, Crayon Shin-chan, Detective Conan, Dragon Ball Z, Beyblade Burst, Lupin the 3rd, JoJo's Bizarre Adventure, JUJUTSU KAISEN, Frieren: Beyond Journey's End, Naruto, MONOGATARI Series, Naruto Shippuden. Anime movies: Spirited Away, Your Name., Demon Slayer: Kimetsu no Yaiba Infinity Castle, Howl's Moving Castle, Chainsaw Man - The Movie: Reze Arc, My Neighbor Totoro, Princess Mononoke, Kiki's Delivery Service, Perfect Blue, A Silent Voice, The Boy and the Heron, Akira, Tokyo Godfathers, Weathering with You. Crisper ad-free anime streams, especially sub-only. "
        "Snapshots are highlights confirmed on 2027-01-02, not a full or guaranteed-live list. Use fetch_vyora_info and fetch_animexia_info tools for live title lookups."
    ),
}

_SITE_KEYWORDS = re.compile(
    r"(anipirate\.xyz|vyora|animexia|websites?|\bsites?\b|watch|stream|catalog|download|available\s+(?:anime|movies?|titles?))",
    re.IGNORECASE,
)


_CANON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "asta_canon.md")
_canon_sections = None
_CANON_STOPWORDS = {
    "asta", "tell", "about", "story", "chapter", "chapters",
    "know", "knows", "who", "what", "when", "where", "how", "does", "did",
    "are", "you", "your", "yours", "the", "and", "for", "with", "from", "that",
    "this", "there", "here", "really", "please", "explain", "everything",
    "latest", "character", "characters", "anime", "manga", "hey",
    "anipirate", "vyora", "animexia", "server", "discord", "bot", "websites",
    "apps", "channels", "category", "categories", "index", "guides",
}


def _load_canon_sections():
    global _canon_sections
    if _canon_sections is not None:
        return _canon_sections
    sections = []
    try:
        with open(_CANON_PATH, encoding="utf-8") as f:
            text = f.read()
    except Exception:
        text = ""
    title, buf = None, []
    for line in text.splitlines():
        if line.startswith("## "):
            if title is not None:
                sections.append((title, "\n".join(buf).strip()))
            title, buf = line[3:].strip(), []
        elif title is not None:
            buf.append(line)
    if title is not None:
        sections.append((title, "\n".join(buf).strip()))
    _canon_sections = sections
    return sections


def get_canon_context(user_msg, max_chars=1600, context_text=""):
    """Most relevant AniPirate server section(s) for this message.

    Scores sections by distinct keyword overlap (names/events); requires at
    least 2 distinct hits so casual chat injects nothing and costs no tokens.
    Recent history (context_text) counts too, so pronoun follow-ups like
    "I thought you would marry her" still retrieve the right section.
    """
    if not user_msg and not context_text:
        return ""
    sections = _load_canon_sections()
    if not sections:
        return ""
    combined = f"{user_msg} {context_text}".lower()
    words = {w for w in re.findall(r"[a-z][a-z0-9']{2,}", combined)
             if w not in _CANON_STOPWORDS}
    if not words:
        return ""
    scored = []
    for title, body in sections:
        hay_title = title.lower()
        hay = hay_title + " " + body.lower()
        hits = sum(1 for w in words if w in hay)
        title_hits = sum(1 for w in words if w in hay_title)
        scored.append((hits + 2 * title_hits, title, body))
    scored.sort(key=lambda x: -x[0])
    if not scored or scored[0][0] < 2:
        return ""
    picked, total = [scored[0]], len(scored[0][2])
    if len(scored) > 1 and scored[1][0] >= max(2, scored[0][0] * 0.5):
        picked.append(scored[1])
        total += len(scored[1][2])
    # Assemble within budget (first section gets the larger share)
    out_parts, budget = [], max_chars
    for _score, title, body in picked:
        if budget <= 0:
            break
        take = body[:budget]
        out_parts.append(f"[{title}]\n{take}")
        budget -= len(take) + len(title) + 3
    return "\n".join(out_parts)


def get_site_knowledge(guild_id, user_msg):
    if not guild_id or str(guild_id) not in SITE_KNOWLEDGE:
        return ""
    if _SITE_KEYWORDS.search(user_msg or ""):
        return SITE_KNOWLEDGE[str(guild_id)]
    return ""


def get_server_info(guild_id):
    if not guild_id:
        return ""
    return SERVER_INFO.get(str(guild_id), "")


def build_context(user_id, channel_id, username, current_msg="", is_owner=False):
    """Build an ephemeral [CONTEXT] block + rough token estimate.

    Conversation history is passed separately as structured messages;
    it is deliberately not pasted into this system context block.
    """
    lines = [
        "[CONTEXT]",
        f"Username: {username}",
        f"IS_OWNER: {'true' if is_owner else 'false'}",
        f"Relationship signals in this chat only (heuristic, not established fact): {relationship_summary(channel_id, user_id)}",
    ]
    mem = get_user_memory(channel_id, user_id)
    mem_parts = []
    if mem["facts"]:
        mem_parts.append("facts: " + "; ".join(mem["facts"]))
    if mem["likes"]:
        mem_parts.append("likes: " + "; ".join(mem["likes"]))
    if mem["dislikes"]:
        mem_parts.append("dislikes: " + "; ".join(mem["dislikes"]))
    if mem_parts:
        lines.append(f"User memory ({username}, session-long, may be incomplete): " + " | ".join(mem_parts))
    server_facts = get_server_memory(channel_id)
    if server_facts:
        lines.append("Server memory (shared channel notes): " + "; ".join(server_facts))
    lines.append("[/CONTEXT]")
    text = "\n".join(lines)
    return text, max(1, len(text) // 4)


_MODE_TEXT = {
    "battle": "COMPETITIVE TONE: hyped, challenging, playful trash-talk energy in plain chat. No fight scenes, no action descriptions.",
    "romance": "WARM TONE: friendly, sincere, a little awkward. Plain chat only, no romantic roleplay scenes.",
    "comedy": "FUNNY TONE: playful teasing, jokes and exaggerated reactions in plain chat. No action descriptions.",
    "serious": "SERIOUS TONE: drop the jokes. Listen and respond sincerely in plain chat.",
    "rivalry": "RIVALRY TONE: competitive, playful challenges and mutual respect in plain chat.",
    "default": "NORMAL CHAT: friendly, energetic Asta. Talk like a normal person in Discord. Plain text only.",
}

_INTENSITY_TEXT = {
    "calm": "ENERGY: calm and restrained - short, quieter sentences.",
    "normal": "ENERGY: normal Asta energy.",
    "energetic": "ENERGY: high - louder, more exclamations and excitement.",
    "extreme": "ENERGY: maximum - explosive Asta energy, occasional all caps.",
}

_LENGTH_TEXT = {
    "short": "LENGTH: maximum 35 words. 1-2 short sentences only.",
    "medium": "LENGTH: maximum 90 words. Concise and natural.",
    "detailed": "LENGTH: maximum 250 words — a cap, not a target. Normal chat replies stay short (1-4 sentences, matching the user); go longer only for explanations, code, or summaries.",
}

_STYLE_TEXT = {
    "dialogue": "STYLE: dialogue only. No asterisk actions, no narration.",
    "action": "STYLE: plain chat with expressive wording. Still no *actions*, no narration, no quotes around your speech — just talk normally, a bit more animated.",
    "cinematic": "STYLE: plain chat, vivid wording. Still no scenes, no *actions*, no narration, no quotes around your speech — just talk normally.",
}


def build_mode_instructions(channel_id, user_msg) -> str:
    """Roleplay settings block injected into this reply's context."""
    settings = get_settings(channel_id)
    mode = resolve_mode(channel_id, user_msg)
    length_text = _LENGTH_TEXT[settings["length"]]
    if settings["length"] == "detailed" and mode == "default":
        # Detailed is a maximum cap only; normal chat stays short and plain.
        length_text = (
            "LENGTH: maximum 250 words (cap only). Write a natural plain-chat reply: "
            "usually 1-4 sentences matching the user's length. Longer only when the user "
            "asks for an explanation, code, a list, or a summary. No roleplay paragraphs."
        )
    parts = [
        f"[CHAT SETTINGS] mode={mode} intensity={settings['intensity']} "
        f"length={settings['length']} style={settings['style']}",
        _MODE_TEXT.get(mode, _MODE_TEXT["default"]),
        _INTENSITY_TEXT[settings["intensity"]],
        length_text,
        _STYLE_TEXT[settings["style"]],
        "Read the user's emotion and react to it naturally: comfort if they are sad, match excitement if hyped, stay sincere if serious.",
        "Emojis: default NONE in almost every reply. At most ONE emoji, only in a casual joking reply where it clearly matches that sentence's emotion. Never decorative, stacked, or in answers/code/serious moments. When in doubt, use none.",
        "Language is governed by the LANGUAGE LOCK instruction, which is based ONLY on the latest user message (Bangla/Hindi script -> that language, otherwise English) — never on earlier history. The entire reply must be in the locked language.",
        "NO ROLEPLAY: plain chat text only. Never write *actions*, never narrate yourself in third person, never put your speech in quotes, no scenes.",
        "This is a session-only bot: use only this conversation and the memory notes in context. Never claim to remember chats outside this channel.",
    ]
    return " ".join(parts)


def get_length_limits(channel_id):
    """(max_words, max_lines) for the current reply-length setting."""
    length = get_settings(channel_id)["length"]
    return {"short": (35, 3), "medium": (90, 6), "detailed": (250, 20)}[length]


def session_summary(channel_id, user_id) -> str:
    settings = get_settings(channel_id)
    count = len(_history.get(str(channel_id), []))
    return (
        f"mode={settings['mode']} | intensity={settings['intensity']} | "
        f"length={settings['length']} | style={settings['style']} | "
        f"messages in session={count} | relationship: {relationship_summary(channel_id, user_id)}"
    )
