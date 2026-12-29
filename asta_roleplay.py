"""
Asta roleplay session layer (ephemeral).

- Conversation history lives in memory only, per Discord channel, and is
  discarded when the bot restarts (no cross-chat or long-term memory).
- Per-channel roleplay settings: mode, intensity, reply length, style.
- Lightweight relationship tracking for the current chat only.
"""
import os
import re
import time
from collections import deque

# Ephemeral roleplay: conversation state only in this process, never SQLite.
EPHEMERAL = os.getenv("ASTA_EPHEMERAL", "1").strip().lower() not in ("0", "false", "no", "off")

MAX_HISTORY = 200       # bound session storage (speed/memory)
RECENT_IN_CONTEXT = 20  # send only recent history per reply (bounds prompt size/latency)

MODES = ("auto", "battle", "romance", "comedy", "serious", "rivalry", "default")
INTENSITIES = ("calm", "normal", "energetic", "extreme")
LENGTHS = ("short", "medium", "detailed")
STYLES = ("dialogue", "action", "cinematic")

_DEFAULT_SETTINGS = {"mode": "auto", "intensity": "normal", "length": "medium", "style": "dialogue"}
_ALLOWED = {"mode": MODES, "intensity": INTENSITIES, "length": LENGTHS, "style": STYLES}

_history = {}       # channel_id -> deque of message dicts
_settings = {}      # channel_id -> settings dict
_relationships = {}  # (channel_id, user_id) -> relationship counters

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
    """Forget everything about a channel: history, settings, relationships."""
    cid = str(channel_id)
    _history.pop(cid, None)
    _settings.pop(cid, None)
    for key in [k for k in _relationships if k[0] == cid]:
        del _relationships[key]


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


# Established facts about servers Asta operates in (snapshot: 2026-12-24).
# Keyed by Discord guild ID; injected into context only on that server.
ANIPIRATE_GUILD_ID = "1500407284763988098"
SERVER_INFO = {
    ANIPIRATE_GUILD_ID: (
        "AniPirate Discord server — an anime and Western entertainment community (about 690 members). "
        "Owner: Taj (tajlegend). Admins: Grey, Taj, im_swify and miguelgamer_v. Official sites: https://anipirate.xyz/ (main AniPirate index/directory of ad-free sites, apps and tools), https://vyora.fun/ (anime and movies website developed by Taj), and https://animexia.site/ (ad-free anime site made by Taj). "
        "Catalogs change: never claim a specific title is available on those sites unless it is given in SITE KNOWLEDGE for this reply; otherwise direct members to the site links. "
        "Channels include announcement, welcome, guidelines, anipirate-website, chat, introduction, memes, media-vault, partnership, bump-us, help-chat, "
        "support-ticket, other-index-sites, bot-commands, and asta-chat (this Asta roleplay channel); there are also anime and movies watch-party voice channels. "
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
        "Inside the AniPirate sites (snapshot 2026-12-24): "
        "1) anipirate.xyz — directory/index updated daily: 253 entries + 256 guides, forum/accounts/contribute pages (add a link, report a broken link, DMCA); example entries: animexia, vyora, yoflix, tvmoto, animelo, kstream, moviebox, comix, stremio, cloudstream-next. "
        "2) vyora.fun — movies/TV/anime streaming by Taj with trending/movies/TV/anime sections, watchlist saving and continue-watching; trending/movie examples confirmed 2026-12-24: Avengers: Doomsday, Dune: Part Three, Spider-Man: Brand New Day, The Odyssey, Dune: Part Two; anime examples: Doraemon, Pokemon, Bleach, Detective Conan, Naruto, Hunter x Hunter, JUJUTSU KAISEN, Dragon Ball Z. "
        "3) animexia.site — ad-free anime by Taj: subtitled and dubbed series and films, follow new episodes, save favorites, resume where you left off; anime movie examples confirmed 2026-12-24: Spirited Away, Your Name., Howl's Moving Castle, Princess Mononoke, Akira, Perfect Blue, A Silent Voice, Demon Slayer: Kimetsu no Yaiba Infinity Castle, Chainsaw Man - The Movie: Reze Arc. "
        "Examples are highlights confirmed on 2026-12-24, not a full or guaranteed-live list. "
        "4) Where-to-watch deep search links (verified working routes, added 2026-12-29): when someone asks where to watch a title, send the site's own search page with the exact title the user named in the q= parameter (spaces as +): anime -> https://animexia.site/search?q=<Title> (ad-free, subbed and dubbed); movies/TV -> https://vyora.fun/search?q=<Title>. You may give both. These search routes are safe to send — they are not guessed title pages. Never invent a specific /details/ or title-page URL; if the title is unknown to you or a search looks empty, fall back to the main index https://anipirate.xyz/."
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


_FACT_PATTERNS = [
    (re.compile(r"my favou?rite ([\w ]{1,30}?)\s+is\s+([^.;\n]{2,40})", re.IGNORECASE), "favorite {}: {}"),
    (re.compile(r"\bi (?:like|love|enjoy)\s+([^.;\n]{3,40})", re.IGNORECASE), "likes {}"),
    (re.compile(r"\bcall me\s+([A-Za-z0-9_. ]{2,25})", re.IGNORECASE), "goes by {}"),
    (re.compile(r"\bi live in\s+([^.;\n]{2,30})", re.IGNORECASE), "lives in {}"),
    (re.compile(r"\bi ?am from\s+([^.;\n]{2,30})", re.IGNORECASE), "from {}"),
]
_FACT_STOP = {"it", "this", "that", "you", "him", "her", "them", "the", "everything", "anything"}


def extract_user_facts(channel_id, user_id, max_facts=5):
    """Sticky per-user facts (favorites, likes, name) harvested from the
    stored session history of this chat — survives beyond the recent-message
    window sent to the model, within the ephemeral session."""
    facts = []
    seen = set()
    for msg in _history.get(str(channel_id), []):
        if msg.get("role") != "user" or str(msg.get("user_id")) != str(user_id):
            continue
        content = msg.get("content") or ""
        for pat, fmt in _FACT_PATTERNS:
            for m in pat.finditer(content):
                vals = [v.strip().strip(".,!?\"'") for v in m.groups()]
                vals[-1] = re.split(r"\s+and\s+(i|we|you)\s+", vals[-1], flags=re.IGNORECASE)[0].strip()
                if vals[-1].lower() in _FACT_STOP or vals[-1].lower().startswith(("it ", "this ", "that ")) or len(vals[-1]) < 2:
                    continue
                try:
                    fact = fmt.format(*vals)
                except Exception:
                    continue
                key = fact.lower()
                if key not in seen:
                    seen.add(key)
                    facts.append(fact)
    return facts[-max_facts:]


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
    facts = extract_user_facts(channel_id, user_id)
    if facts:
        lines.append("Facts this user shared earlier in this chat (use naturally, do not recite): " + "; ".join(facts))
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
        "This is an ephemeral session: you only know this conversation (plus any facts listed in the context block). Never claim to remember other chats or servers.",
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
