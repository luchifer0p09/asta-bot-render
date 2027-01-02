"""
Asta Tool-Enabled AI API - Function calling support for OpenAI-compatible APIs (NVIDIA direct primary, OpenRouter + Groq fallbacks).
Extends asta_api with tool use capabilities (web search, etc.)
"""
import asyncio
import os
import json
import time
import threading
import queue
import requests
from typing import Optional, List, Dict, Any
from dotenv import load_dotenv

load_dotenv()

from asta_api import (
    SYSTEM_PROMPT, OPENROUTER_API_KEY, GEMINI_API_KEY,
    GROQ_API_KEY, GROQ_MODEL,
    OPENROUTER_URL, OPENROUTER_PRIMARY, OPENROUTER_FALLBACKS, PROVIDER_TIMEOUT,
    OPENROUTER_VISION_MODEL, OPENROUTER_VISION_FALLBACKS, NVIDIA_VISION_MODEL, GROQ_VISION_MODEL, GEMINI_VISION_MODEL,
    GEMINI_MODEL, GEMINI_URL, strip_thinking, is_serious,
    GREY_USER_ID, CREATOR_SHORTCUT_IN, CREATOR_SHORTCUT_REPLY,
    NONCREATOR_SHORTCUT_REPLY, BANNED_PHRASES, PROVIDER_MODEL_NAMES,
    _output_needs_filter, is_dead_reply, is_fragment_reply,
    detect_reply_language, language_mismatch, language_lock_instruction, _retry_delay,
    creator_fact_reply, needs_live_search, needs_image_generation, needs_voice_generation,
    extract_image_prompt, extract_voice_request, _CREATOR_QUESTION_RE,
    strip_mentions_text, strip_discord_ids, _build_messages, SEARCH_CONFIGURED, _limit_emojis,
    _openrouter_post, _nvidia_post, _groq_post, _extract_choice_text, get_gemini_reply,
    NVIDIA_API_KEY, NVIDIA_MODEL,
    CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_API_TOKEN, CLOUDFLARE_VISION_MODEL, CLOUDFLARE_URL,
)
from asta_tools import (
    get_tool_registry, get_tool_validator, validate_tool_invocation,
    log_tool_invocation, get_user_permission_level, web_search,
    web_search_tool,
    fetch_anipirate_info_tool,
    fetch_vyora_info_tool,
    fetch_animexia_info_tool,
    generate_image_tool,
    generate_voice_tool,
)

# Tool definitions for OpenAI-compatible function calling
TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the web for current information using Tavily (primary) with Serper fallback",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search query",
                        "minLength": 1,
                        "maxLength": 500
                    },
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10,
                        "default": 5
                    }
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_anipirate_info",
            "description": "Get info about AniPirate sites (anipirate.xyz, vyora.fun, animexia.site) and what each offers",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Title or site to look up",
                        "minLength": 1,
                        "maxLength": 200
                    }
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_vyora_info",
            "description": "Search vyora.fun (via taizen.moe GraphQL) for where to watch a movie/TV/anime title",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Title to search for",
                        "minLength": 1,
                        "maxLength": 200
                    }
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_animexia_info",
            "description": "Search animexia.site (via taizen.moe GraphQL) for where to watch an anime title",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Anime title to search for",
                        "minLength": 1,
                        "maxLength": 200
                    }
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "generate_image",
            "description": "Generate an image using Cloudflare Workers AI (primary) or Pollinations (fallback). Returns a direct image URL.",
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "Image generation prompt",
                        "minLength": 1,
                        "maxLength": 500
                    }
                },
                "required": ["prompt"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "generate_voice",
            "description": "Generate a voice message (mp3) using edge-tts. Trigger: 'Asta voice(text to turn Voice)'. Auto-detects language from text script (English, Hindi, Bangla, Japanese, Korean, Chinese).",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "Text to speak (max 400 chars)",
                        "minLength": 1,
                        "maxLength": 400
                    },
                    "voice": {
                        "type": "string",
                        "description": "Optional specific voice (e.g., en-US-ChristopherNeural, hi-IN-MadhurNeural, bn-BD-PradeepNeural)",
                        "maxLength": 50
                    }
                },
                "required": ["text"]
            }
        }
    },
]

TOOL_NAME_TO_HANDLER = {
    "web_search": web_search_tool,
    "fetch_anipirate_info": fetch_anipirate_info_tool,
    "fetch_vyora_info": fetch_vyora_info_tool,
    "fetch_animexia_info": fetch_animexia_info_tool,
    "generate_image": generate_image_tool,
    "generate_voice": generate_voice_tool,
}


def _reply_with_tools(post_fn, api_key, model, context_str, user_msg,
                      timeout=PROVIDER_TIMEOUT, is_creator=False, user_id="",
                      extra_payload=None, history=None, no_tools=False, images=None):
    """Call an OpenAI-compatible chat API with function calling support.
    Returns (reply_text, status_code, voice_file_path, image_file_path) where
    media paths are set when a generation tool was successfully called.
    images: optional list of image data URLs attached to the latest user turn.
    """
    if not api_key:
        return None, None, None, None

    tools_allowed = (not no_tools) and SEARCH_CONFIGURED and (
        needs_live_search(user_msg) or needs_image_generation(user_msg) or needs_voice_generation(user_msg)
    )
    messages = _build_messages(
        context_str, user_msg, is_creator=is_creator, history=history,
        tools_available=tools_allowed, images=images,
    )

    def make_payload(msgs, with_tools=True):
        payload = {
            "model": model,
            "messages": msgs,
            "max_tokens": 800 if is_serious(user_msg) else 450,
            "temperature": 0.2 if images else 1.0,
            "presence_penalty": 0.0 if images else 0.6,
            "frequency_penalty": 0.0 if images else 0.6,
        }
        if with_tools and tools_allowed:
            payload["tools"] = TOOL_DEFINITIONS
            payload["tool_choice"] = "auto"
        if extra_payload:
            payload.update(extra_payload)
        return payload

    payload = make_payload(messages, with_tools=tools_allowed)
    r = post_fn(model, payload, timeout)
    if r is not None and r.status_code == 429:
        # Fail fast: in the provider race another provider is already
        # running, so sleeping to retry this one only adds latency.
        return None, 429, None, None
    if r is not None and r.status_code == 400:
        # Retry without optional params the provider may not support
        base2 = {k: v for k, v in payload.items()
                 if k not in ("presence_penalty", "frequency_penalty", "chat_template_kwargs", "reasoning_effort")}
        r = post_fn(model, base2, timeout)
    if r is None or r.status_code != 200:
        print(f"[AI-ERR] status={getattr(r, 'status_code', None)} model={model} body={(r.text[:160] if r is not None else '')!r}", flush=True)
        return None, (r.status_code if r else None), None, None

    data = r.json()
    choices = data.get("choices", [])
    if not choices:
        return None, 200, None, None

    msg = choices[0].get("message", {})
    content = msg.get("content") or ""
    tool_calls = msg.get("tool_calls", [])

    # Handle tool calls
    voice_file_path = None
    image_file_path = None
    if tool_calls:
        # Execute tools and get results
        tool_results = []
        for tc in tool_calls:
            fn = tc.get("function", {})
            tool_name = fn.get("name")
            tool_id = tc.get("id")
            try:
                args = json.loads(fn.get("arguments", "{}"))
            except json.JSONDecodeError:
                args = {}

            if tool_name in TOOL_NAME_TO_HANDLER:
                handler = TOOL_NAME_TO_HANDLER[tool_name]
                perm_level = get_user_permission_level(user_id)
                # Handle async tool handlers (e.g., generate_voice)
                import inspect
                if inspect.iscoroutinefunction(handler):
                    import asyncio
                    success, error, result = asyncio.run(handler(args, user_id, perm_level))
                else:
                    success, error, result = handler(args, user_id, perm_level)

                if success:
                    print(f"[TOOL] {tool_name} ok (keys={list(result.keys())})", flush=True)
                    # Track generated media paths for Discord attachment;
                    # never send base64 or local paths to the model.
                    if tool_name == "generate_voice" and result.get("file_path"):
                        voice_file_path = result["file_path"]
                    if tool_name == "generate_image" and result.get("file_path"):
                        image_file_path = result["file_path"]
                    model_result = {k: v for k, v in result.items() if k != "file_path"}
                    model_result["success"] = True
                    tool_results.append({
                        "role": "tool",
                        "tool_call_id": tool_id,
                        "content": json.dumps(model_result)
                    })
                else:
                    print(f"[TOOL] {tool_name} failed: {error}", flush=True)
                    # Never surface raw configuration/tool errors to the model dialogue
                    tool_results.append({
                        "role": "tool",
                        "tool_call_id": tool_id,
                        "content": json.dumps({"error": "search unavailable"})
                    })

        # Second call with tool results
        if tool_results:
            messages.append({
                "role": "assistant",
                "content": content,
                "tool_calls": tool_calls
            })
            messages.extend(tool_results)

            payload2 = make_payload(messages, with_tools=False)
            r2 = post_fn(model, payload2, timeout)
            if r2 and r2.status_code == 200:
                data2 = r2.json()
                choices2 = data2.get("choices", [])
                if choices2:
                    msg2 = choices2[0].get("message", {})
                    content2 = msg2.get("content") or ""
                    if content2.strip():
                        return strip_thinking(content2.strip()), 200, voice_file_path, image_file_path
                print("[AI-ERR] tool follow-up returned empty content", flush=True)
            else:
                print(f"[AI-ERR] tool follow-up status={getattr(r2, 'status_code', None)} body={(r2.text[:160] if r2 is not None else '')!r}", flush=True)

    # No tool calls or tool execution failed, return direct content
    if content.strip():
        return strip_thinking(content.strip()), 200, voice_file_path, image_file_path

    # Check reasoning_content
    rc = msg.get("reasoning_content") or ""
    if rc.strip():
        return strip_thinking(rc.strip()), 200, voice_file_path, image_file_path

    return None, 200, voice_file_path, image_file_path


def _openrouter_reply_with_tools(model: str, context_str: str, user_msg: str,
                             timeout: int = PROVIDER_TIMEOUT, is_creator: bool = False,
                             user_id: str = "", history=None, no_tools: bool = False, images=None):
    """Call OpenRouter API with function calling support."""
    return _reply_with_tools(
        _openrouter_post, OPENROUTER_API_KEY, model, context_str, user_msg,
        timeout=timeout, is_creator=is_creator, user_id=user_id,
        extra_payload=None,
        history=history,
        no_tools=no_tools,
        images=images,
    )


def _nvidia_reply_with_tools(context_str: str, user_msg: str,
                             timeout: int = PROVIDER_TIMEOUT, is_creator: bool = False,
                             user_id: str = "", history=None, no_tools: bool = False, images=None):
    """Call NVIDIA direct API with function calling support."""
    model = NVIDIA_VISION_MODEL if images else NVIDIA_MODEL
    extra = {"reasoning_effort": "none"} if (not images and "lightning" in str(model)) else None
    return _reply_with_tools(
        _nvidia_post, NVIDIA_API_KEY, model, context_str, user_msg,
        timeout=timeout, is_creator=is_creator, user_id=user_id,
        extra_payload=extra,
        history=history,
        no_tools=no_tools,
        images=images,
    )


def get_nvidia_reply_with_tools(context_str: str, user_msg: str,
                                is_creator: bool = False, user_id: str = "", history=None, no_tools: bool = False, images=None):
    """Try NVIDIA direct with tool support."""
    model = NVIDIA_VISION_MODEL if images else NVIDIA_MODEL
    text, status, voice_file, image_file = _nvidia_reply_with_tools(context_str, user_msg, is_creator=is_creator, user_id=user_id, history=history, no_tools=no_tools, images=images)
    if text:
        return text, "nvidia", model, voice_file, image_file
    return None, "failed", None, None, None


def _groq_reply_with_tools(context_str: str, user_msg: str,
                           timeout: int = PROVIDER_TIMEOUT, is_creator: bool = False,
                           user_id: str = "", history=None, no_tools: bool = False, images=None):
    """Call Groq API with function calling support."""
    model = GROQ_VISION_MODEL if images else GROQ_MODEL
    extra = {"reasoning_effort": "low"} if model.startswith("openai/gpt-oss") else None
    return _reply_with_tools(
        _groq_post, GROQ_API_KEY, model, context_str, user_msg,
        timeout=timeout, is_creator=is_creator, user_id=user_id,
        extra_payload=extra,
        history=history,
        no_tools=no_tools,
        images=images,
    )


def get_openrouter_reply_with_tools(context_str: str, user_msg: str,
                                 is_creator: bool = False, user_id: str = "", history=None, no_tools: bool = False, images=None):
    """Try OpenRouter models with tool support sequentially."""
    models = list(dict.fromkeys([OPENROUTER_VISION_MODEL] + OPENROUTER_VISION_FALLBACKS)) if images else [OPENROUTER_PRIMARY] + OPENROUTER_FALLBACKS
    for model in models:
        text, status, voice_file, image_file = _openrouter_reply_with_tools(model, context_str, user_msg, is_creator=is_creator, user_id=user_id, history=history, no_tools=no_tools, images=images)
        if text:
            return text, "openrouter", model, voice_file, image_file
    return None, "failed", None, None, None


def get_groq_reply_with_tools(context_str: str, user_msg: str,
                               is_creator: bool = False, user_id: str = "", history=None, no_tools: bool = False, images=None):
    """Try the Groq model with tool support."""
    model = GROQ_VISION_MODEL if images else GROQ_MODEL
    text, status, voice_file, image_file = _groq_reply_with_tools(context_str, user_msg, is_creator=is_creator, user_id=user_id, history=history, no_tools=no_tools, images=images)
    if text:
        return text, "groq", model, voice_file, image_file
    return None, "failed", None, None, None


def get_cloudflare_vision_reply(context_str: str, user_msg: str,
                                 is_creator: bool = False, user_id: str = "", history=None,
                                 no_tools: bool = True, images=None, **kwargs):
    """Cloudflare Workers AI multimodal fallback (images only)."""
    if not images or not CLOUDFLARE_ACCOUNT_ID or not CLOUDFLARE_API_TOKEN:
        return None, "failed", None, None, None
    payload = {
        "model": CLOUDFLARE_VISION_MODEL,
        "messages": _build_messages(context_str, user_msg, is_creator=is_creator,
                                    history=history, tools_available=False, images=images),
        "max_tokens": 800 if is_serious(user_msg) else 450,
        "temperature": 0.2,
    }
    t0 = time.time()
    try:
        r = requests.post(
            f"{CLOUDFLARE_URL}/{CLOUDFLARE_ACCOUNT_ID}/ai/run/{CLOUDFLARE_VISION_MODEL}",
            headers={"Authorization": "Bearer " + CLOUDFLARE_API_TOKEN,
                     "Content-Type": "application/json"},
            json=payload, timeout=PROVIDER_TIMEOUT,
        )
    except Exception as e:
        print(f"[AI-ERR] cloudflare vision exception: {type(e).__name__}: {e}", flush=True)
        return None, "failed", None, None, None
    if not r.ok:
        print(f"[AI-ERR] status={r.status_code} model={CLOUDFLARE_VISION_MODEL} body={r.text[:160]!r}", flush=True)
        return None, "failed", None, None, None
    try:
        data = r.json()
        result = data.get("result", data)
        choices = result.get("choices") or []
        content = ((choices[0].get("message") or {}).get("content") or "") if choices else ""
        if not content and isinstance(result.get("response"), str):
            content = result["response"]
        if content and content.strip():
            print(f"[VISION] cloudflare replied in {time.time()-t0:.2f}s", flush=True)
            return strip_thinking(content.strip()), "cloudflare", CLOUDFLARE_VISION_MODEL, None, None
    except Exception as e:
        print(f"[AI-ERR] cloudflare vision parse: {type(e).__name__}: {e}", flush=True)
    return None, "failed", None, None, None


def get_ai_reply_with_tools(user_msg: str, context_str: str = "", 
                             is_creator: bool = False, user_id: str = "", history=None,
                             media_cache=None, images=None) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]]:
    """
    Tool-enabled version of get_ai_reply.
    Returns (reply_text, provider_name, model_name, voice_file_path, image_file_path).
    If media_cache (a dict) is passed, generated image/voice media is stored
    there so follow-up rewrite calls for the same message reuse it instead of
    regenerating.
    images: optional list of image data URLs attached to this message; when
    present every provider switches to its vision model.
    """
    # JAILBREAK PROTECTION - check FIRST before anything else
    from asta_security import is_jailbreak_attempt
    if is_jailbreak_attempt(user_msg):
        return CREATOR_SHORTCUT_REPLY if is_creator else '"Nice try! That door is locked! Talk straight to me!"', "nvidia", NVIDIA_MODEL, None, None

    # Explicit media triggers must not be intercepted by creator shortcuts
    # (e.g. "Asta voice(who made you)" should synthesize the audio).
    _media_request = needs_voice_generation(user_msg) or needs_image_generation(user_msg)

    # Creator shortcut - hardcoded, bypass AI entirely
    low = user_msg.strip().lower()
    if not _media_request and is_creator and any(p in low for p in CREATOR_SHORTCUT_IN):
        return CREATOR_SHORTCUT_REPLY, "nvidia", NVIDIA_MODEL, None, None
    if not _media_request and not is_creator and any(p in low for p in CREATOR_SHORTCUT_IN):
        return NONCREATOR_SHORTCUT_REPLY, "nvidia", NVIDIA_MODEL, None, None

    # "Who made you?" — hardcode the creator fact (model paraphrases it wrong).
    if not _media_request and _CREATOR_QUESTION_RE.search(user_msg or ""):
        return creator_fact_reply(user_msg), "nvidia", NVIDIA_MODEL, None, None

    # Deterministic media generation: image and voice requests are executed
    # directly here instead of relying on model tool-calling. This avoids
    # provider pseudo tool-call markup, cuts LLM tokens (Groq TPM limits),
    # and guarantees the attachment is produced even if a provider throttles.
    # media_cache lets rewrite/validation calls reuse the same attachment
    # instead of regenerating it on every call.
    voice_file, image_file = None, None
    _is_voice = needs_voice_generation(user_msg)
    _is_image = (not _is_voice) and needs_image_generation(user_msg)
    _media_handled = _is_voice or _is_image
    if _media_handled:
        _media_note = ""
        _cached_media = isinstance(media_cache, dict) and media_cache.get("handled")
        if _cached_media:
            voice_file = media_cache.get("voice_file")
            image_file = media_cache.get("image_file")
            _media_note = media_cache.get("note") or ""
            print(f"[MEDIA] reusing cached attachment voice={bool(voice_file)} image={bool(image_file)}", flush=True)
        else:
            try:
                _perm = get_user_permission_level(user_id)
            except Exception:
                _perm = 1
            if _is_voice:
                _vreq = extract_voice_request(user_msg) or {}
                _vtext = (_vreq.get("text") or "")[:400]
                _vargs = {"text": _vtext}
                if _vreq.get("voice"):
                    _vargs["voice"] = _vreq["voice"]
                try:
                    _ok, _err, _res = asyncio.run(generate_voice_tool(_vargs, user_id, _perm))
                except Exception as _e:
                    _ok, _err, _res = False, f"{type(_e).__name__}: {_e}", {}
                if _ok and _res.get("file_path"):
                    voice_file = _res["file_path"]
                    print(f"[VOICE] generated {voice_file} (voice={_res.get('voice')})", flush=True)
                    _media_note = "| VOICE READY: the requested voice message (mp3) has already been generated and will be attached to your reply automatically. Reply with one short natural in-character line (no questions, do not mention tools, files, paths or errors)."
                else:
                    print(f"[VOICE] generation failed: {_err}", flush=True)
                    _media_note = "| VOICE UNAVAILABLE: the voice message could not be generated right now. Reply briefly in character that you couldn't make the audio right now; never mention tools, errors, keys or configuration."
            elif _is_image:
                _iprompt = extract_image_prompt(user_msg) or "a nice picture"
                try:
                    _ok, _err, _res = generate_image_tool({"prompt": _iprompt}, user_id, _perm)
                except Exception as _e:
                    _ok, _err, _res = False, f"{type(_e).__name__}: {_e}", {}
                if _ok and _res.get("file_path"):
                    image_file = _res["file_path"]
                    print(f"[IMAGE] generated {image_file} via {_res.get('provider')} (prompt={_iprompt[:100]!r})", flush=True)
                    _media_note = "| IMAGE READY: the requested image has already been generated and will be attached to your reply automatically. Reply with one short natural in-character caption (no questions, do not include URLs, markdown, files or paths, do not mention tools)."
                else:
                    print(f"[IMAGE] generation failed: {_err}", flush=True)
                    _media_note = "| IMAGE UNAVAILABLE: the image could not be generated right now. Reply briefly in character that you couldn't make the picture right now; never mention tools, errors, keys or configuration."
            if isinstance(media_cache, dict):
                media_cache["handled"] = True
                media_cache["voice_file"] = voice_file
                media_cache["image_file"] = image_file
                media_cache["note"] = _media_note
        if _media_note:
            context_str = (context_str + " " + _media_note) if context_str else _media_note

    # Deterministic live search for external/current questions: the model
    # often skips the tool for these ('whats taizen.moe' got 'don't know').
    # Run the search first and inject results into the context.
    if SEARCH_CONFIGURED and needs_live_search(user_msg) and not images:
        _search_t0 = time.time()
        try:
            # Hard latency cap: a live search must never stall a normal reply
            # for tens of seconds (keyless fallbacks can be slow/throttled).
            # If it doesn't finish in ~4.5s, answer without it.
            _sbox = {}
            def _do_search():
                try:
                    _sbox["res"] = web_search((user_msg or "").strip(), 5)
                except Exception as _e:
                    _sbox["err"] = _e
            _st = threading.Thread(target=_do_search, daemon=True)
            _st.start()
            _st.join(4.5)
            if _st.is_alive():
                print(f"[SEARCH] pre-search exceeded 4.5s cap, continuing without it: {user_msg[:60]!r}", flush=True)
            elif "res" in _sbox:
                _res = _sbox["res"]
                if _res.get("success"):
                    _note = f"| LIVE SEARCH RESULTS for '{user_msg}': {json.dumps(_res.get('data'))[:6000]}. Use these current facts in your reply, in character, without mentioning tools or errors."
                    context_str = (context_str + " " + _note) if context_str else _note
                    print(f"[SEARCH] pre-search injected for: {user_msg[:60]!r} via {_res.get('provider')} ({time.time()-_search_t0:.2f}s)", flush=True)
                else:
                    print(f"[SEARCH] pre-search failed for {user_msg[:60]!r}: {_res.get('error')} ({time.time()-_search_t0:.2f}s)", flush=True)
            else:
                print(f"[SEARCH] pre-search error: {type(_sbox.get('err')).__name__}: {_sbox.get('err')}", flush=True)
        except Exception as _e:
            print(f"[SEARCH] pre-search exception: {type(_e).__name__}: {_e}", flush=True)

    lang = detect_reply_language(user_msg)

    def _bad(text):
        return (not text) or _output_needs_filter(text) or language_mismatch(text, lang) or is_dead_reply(text) or is_fragment_reply(text)

    tools_needed = (not _media_handled) and (
        needs_live_search(user_msg) or needs_image_generation(user_msg) or needs_voice_generation(user_msg)
    )

    def _race_pair(ctx):
        """Race NVIDIA + OpenRouter + Groq in parallel; first clean reply
        wins (speed-first: Groq usually lands in ~1-2s with the full
        prompt, NVIDIA/OpenRouter threads remain as backup quality).
        Media requests already ran deterministically, so providers get
        no_tools=True for those; pseudo tool-call markup is rejected by
        _output_needs_filter so it can never win the race or leak.
        Returns a clean reply if any has one, else any text (for the
        rewrite loop), else (None, 'failed', None, None, None)."""
        q = queue.Queue()

        def _run(tag, fn):
            try:
                q.put((tag, fn(ctx, user_msg, is_creator=is_creator, user_id=user_id, history=history, no_tools=_media_handled, images=images)))
            except Exception as _e:
                import traceback
                print(f"[AI-ERR] provider thread {tag} crashed: {type(_e).__name__}: {_e}", flush=True)
                traceback.print_exc()
                q.put((tag, (None, "failed", None, None, None)))

        providers = [("nvidia", get_nvidia_reply_with_tools), ("openrouter", get_openrouter_reply_with_tools), ("groq", get_groq_reply_with_tools)]
        if images:
            providers.append(("cloudflare", get_cloudflare_vision_reply))
        providers = tuple(providers)
        for tag, fn in providers:
            threading.Thread(target=_run, args=(tag, fn), daemon=True).start()
        results = {}
        # Tool execution runs inside the provider thread for search/lookup
        # requests, so tool-needed requests need a longer wait than plain chat.
        deadline = time.time() + (28 if tools_needed else PROVIDER_TIMEOUT + 2)
        while len(results) < len(providers):
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            try:
                tag, res = q.get(timeout=remaining)
            except queue.Empty:
                break
            results[tag] = res
            if res[0] and not _bad(res[0]):
                return res
        for tag, _fn in providers:
            if results.get(tag, (None,))[0]:
                return results[tag]
        return None, "failed", None, None, None

    # NVIDIA + OpenRouter + Groq raced in parallel, first clean wins (Gemini removed).
    # Keep trying with backoff until one answers:
    # a late reply is acceptable, silence is not.
    reply, provider, model = None, "failed", None
    _round = 0
    _gen_start = time.time()
    while not reply and _round < 2 and time.time() - _gen_start < 25:
        _round += 1
        _r, _p, _m, _v, _i = _race_pair(context_str)
        if _r:
            reply, provider, model = _r, _p, _m
        if _v:
            voice_file = _v
        if _i:
            image_file = _i
        if not reply and _round < 2:
            _delay = _retry_delay(_round)
            print(f"[RETRY] no provider reply (round {_round}), waiting {_delay}s and retrying", flush=True)
            time.sleep(_delay)
    if not reply:
        # Keep any attachment already generated: the bot sends it with a
        # short caption instead of discarding the media when LLMs fail.
        print("[SKIP] no provider reply after 2 bounded rounds; returning generated media" if (voice_file or image_file) else "[SKIP] no provider reply after 2 bounded rounds; giving up on this message", flush=True)
        return None, "failed", None, voice_file, image_file

    # Hard output filter: banned phrases, provider/model names, language mismatch,
    # or a dead/generic reply. Rewrite until clean — never give up and never
    # send a canned fallback line. Race again each attempt (Groq only when
    # both return nothing); backoff sleeps only when ALL providers fail,
    # not when a provider returned a real-but-bad reply.

    rewrite_attempts = 0
    while _bad(reply) and time.time() - _gen_start < 25:
        rewrite_attempts += 1
        rewrite_ctx = (context_str + " | Rewrite this reply direct, friendly, specific, no filler, no ending question. No banned phrases (never use: what's up, just chilling, just vibing, good convo, what about you, as an AI, I'm here to help, how can I help, I'm sorry but, I can't help with that), no AI provider or model names.") if context_str else "Rewrite this reply direct, friendly, specific, no filler, no ending question. No banned phrases (never use: what's up, just chilling, just vibing, good convo, what about you, as an AI, I'm here to help, how can I help, I'm sorry but, I can't help with that), no AI provider or model names."
        rewrite_ctx += f" The previous reply failed checks, used the wrong language, or was dead/generic. Write a full, specific reply instead. Rewrite ENTIRELY in {lang} only. {language_lock_instruction(user_msg)}"
        reply2, provider2, model2, voice_file2, image_file2 = _race_pair(rewrite_ctx)
        if reply2 and not _bad(reply2):
            reply, provider, model = reply2, provider2, model2
            if voice_file2:
                voice_file = voice_file2
            if image_file2:
                image_file = image_file2
            break
        if reply2:
            reply = reply2
            if voice_file2:
                voice_file = voice_file2
            if image_file2:
                image_file = image_file2
            if rewrite_attempts >= 3:
                print(f"[RETRY] reply still failing checks after {rewrite_attempts} rewrites; accepting latest reply to bound latency", flush=True)
                break
            print(f"[RETRY] reply still failing checks (attempt {rewrite_attempts}), rewriting again immediately", flush=True)
            time.sleep(0.2)
        else:
            if rewrite_attempts >= 3:
                print(f"[RETRY] no provider reply on rewrite after {rewrite_attempts} attempts; accepting latest reply to bound latency", flush=True)
                break
            _delay = _retry_delay(rewrite_attempts)
            print(f"[RETRY] no provider reply on rewrite (attempt {rewrite_attempts}), waiting {_delay}s and rewriting", flush=True)
            time.sleep(_delay)

    # Strip role/everyone/plain-@ text and bare IDs; valid <@id> tokens are
    # preserved here and validated against participants in the bot layer.
    reply = strip_mentions_text(reply)
    reply = strip_discord_ids(reply)
    reply = _limit_emojis(reply)
    return reply, provider, model, voice_file, image_file


if __name__ == "__main__":
    import time
    test_messages = [
        "Hello",
        "roast me bro", 
        "how to make a Python list",
        "what's the latest news about AI",
        "search for NVDA stock price today",
        "Asta voice(hello world)"
    ]
    for m in test_messages:
        t0 = time.time()
        text, provider, model, voice_file, image_file = get_ai_reply_with_tools(m, user_id=GREY_USER_ID)
        dt = time.time() - t0
        print("INPUT:", m)
        print("PROVIDER:", provider, "| MODEL:", model, "| TIME: %.2fs" % dt)
        print("REPLY:", repr(text))
        if voice_file:
            print("VOICE FILE:", voice_file)
        if image_file:
            print("IMAGE FILE:", image_file)
        print("-" * 40)