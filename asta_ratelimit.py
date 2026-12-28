"""
Asta Rate Limiting & Abuse Prevention
Sliding window rate limiting with escalating penalties for abuse.
"""
import time
import asyncio
from typing import Dict, Optional, Tuple
from collections import defaultdict, deque
from dataclasses import dataclass, field
from enum import Enum
import logging

logger = logging.getLogger(__name__)


class RateLimitAction(Enum):
    ALLOW = "allow"
    DELAY = "delay"        # Add delay before processing
    THROTTLE = "throttle"  # Reject with retry-after
    BLOCK = "block"        # Block for extended period


@dataclass
class RateLimitResult:
    action: RateLimitAction
    retry_after: float = 0.0
    message: str = ""
    remaining: int = 0
    reset_at: float = 0.0


@dataclass
class UserRateLimitState:
    """Tracks rate limit state for a single user."""
    message_times: deque = field(default_factory=lambda: deque(maxlen=100))
    api_call_times: deque = field(default_factory=lambda: deque(maxlen=100))
    memory_write_times: deque = field(default_factory=lambda: deque(maxlen=100))
    jailbreak_attempts: deque = field(default_factory=lambda: deque(maxlen=50))
    last_jailbreak_time: float = 0
    consecutive_violations: int = 0
    blocked_until: float = 0
    warning_count: int = 0
    last_warning_time: float = 0


class SlidingWindowRateLimiter:
    """Sliding window rate limiter with configurable windows."""
    
    def __init__(
        self,
        max_requests: int,
        window_seconds: float,
        burst_allowance: int = 0
    ):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.burst_allowance = burst_allowance
        self.requests: Dict[str, deque] = defaultdict(lambda: deque())
    
    def check_limit(self, key: str) -> Tuple[bool, float, int]:
        """
        Check if request is within rate limit.
        Returns (allowed, retry_after_seconds, remaining_requests).
        """
        now = time.time()
        window_start = now - self.window_seconds
        
        # Get or create request queue for this key
        requests = self.requests[key]
        
        # Remove expired requests
        while requests and requests[0] < window_start:
            requests.popleft()
        
        current_count = len(requests)
        effective_limit = self.max_requests + self.burst_allowance
        
        if current_count >= effective_limit:
            # Rate limited
            oldest = requests[0] if requests else now
            retry_after = max(0, self.window_seconds - (now - oldest))
            return False, retry_after, 0
        
        # Allow request
        requests.append(now)
        remaining = effective_limit - current_count - 1
        return True, 0.0, remaining
    
    def get_current_usage(self, key: str) -> int:
        """Get current request count in window."""
        now = time.time()
        window_start = now - self.window_seconds
        requests = self.requests.get(key, deque())
        count = sum(1 for t in requests if t > window_start)
        return count
    
    def reset(self, key: str):
        """Reset rate limit for a key."""
        if key in self.requests:
            del self.requests[key]


class AdaptiveRateLimiter:
    """Adaptive rate limiter with escalating penalties for abuse."""
    
    def __init__(self):
        # Per-user state
        self.user_states: Dict[str, UserRateLimitState] = {}
        
        # Global limits
        self.global_message_times = deque(maxlen=10000)
        self.global_api_times = deque(maxlen=10000)
        
        # Global limits (per minute)
        self.global_messages_per_minute = 200
        self.global_api_calls_per_minute = 200
        
        # Per-user limits (per minute)
        self.user_messages_per_minute = 20
        self.user_api_calls_per_minute = 30
        self.user_memory_writes_per_minute = 10
        
        # Jailbreak penalties
        self.jailbreak_penalties = {
            1: 30,      # 1st offense: 30 second delay
            2: 120,     # 2nd offense: 2 minute delay
            3: 300,     # 3rd offense: 5 minute block
            4: 1800,    # 4th offense: 30 minute block
            5: 3600,    # 5th+ offense: 1 hour block
        }
        
        # Warning thresholds
        self.warning_thresholds = {
            1: "First warning: Please avoid jailbreak attempts.",
            2: "Second warning: Further attempts will result in temporary blocks.",
            3: "Final warning: Next attempt will result in a temporary block.",
        }
    
    def _get_user_state(self, user_id: str) -> UserRateLimitState:
        """Get or create user rate limit state."""
        if user_id not in self.user_states:
            self.user_states[user_id] = UserRateLimitState()
        return self.user_states[user_id]
    
    def check_global_limits(self) -> RateLimitResult:
        """Check global rate limits."""
        now = time.time()
        minute_ago = now - 60
        
        # Clean old entries
        while self.global_message_times and self.global_message_times[0] < minute_ago:
            self.global_message_times.popleft()
        while self.global_api_times and self.global_api_times[0] < minute_ago:
            self.global_api_times.popleft()
        
        msg_count = len(self.global_message_times)
        api_count = len(self.global_api_times)
        
        if msg_count >= self.global_messages_per_minute:
            oldest = self.global_message_times[0] if self.global_message_times else time.time()
            retry_after = max(1.0, 60 - (time.time() - oldest))
            return RateLimitResult(
                RateLimitAction.THROTTLE,
                retry_after=retry_after,
                message=f"Global message rate limit exceeded. Try again in {retry_after:.0f}s."
            )
        
        if api_count >= self.global_api_calls_per_minute:
            oldest = self.global_api_times[0] if self.global_api_times else time.time()
            retry_after = max(1.0, 60 - (time.time() - oldest))
            return RateLimitResult(
                RateLimitAction.THROTTLE,
                retry_after=retry_after,
                message=f"Global API rate limit exceeded. Try again in {retry_after:.0f}s."
            )
        
        # Record the request
        self.global_message_times.append(time.time())
        return RateLimitResult(RateLimitAction.ALLOW)
    
    def check_message_limit(self, user_id: str) -> RateLimitResult:
        """Check per-user message rate limit."""
        state = self._get_user_state(user_id)
        now = time.time()
        minute_ago = now - 60
        
        # Check if blocked
        if state.blocked_until > now:
            remaining = state.blocked_until - now
            return RateLimitResult(
                RateLimitAction.BLOCK,
                retry_after=remaining,
                message=f"You are temporarily blocked from sending messages. Try again in {remaining:.0f}s."
            )
        
        # Clean old message times
        while state.message_times and state.message_times[0] < minute_ago:
            state.message_times.popleft()
        
        current_count = len(state.message_times)
        
        if current_count >= self.user_messages_per_minute:
            oldest = state.message_times[0] if state.message_times else time.time()
            retry_after = max(1.0, 60 - (now - oldest))
            
            # Check for excessive violations
            state.consecutive_violations += 1
            if state.consecutive_violations > 5:
                # Escalate to temporary block
                block_duration = 300  # 5 minutes
                state.blocked_until = now + block_duration
                return RateLimitResult(
                    RateLimitAction.BLOCK,
                    retry_after=block_duration,
                    message=f"Rate limit exceeded repeatedly. Blocked for {block_duration}s."
                )
            
            return RateLimitResult(
                RateLimitAction.THROTTLE,
                retry_after=retry_after,
                message=f"Message rate limit exceeded. Try again in {retry_after:.0f}s."
            )
        
        # Allow - reset consecutive violations on successful request
        state.message_times.append(now)
        state.consecutive_violations = 0
        return RateLimitResult(RateLimitAction.ALLOW, remaining=self.user_messages_per_minute - current_count - 1)
    
    def check_api_limit(self, user_id: str) -> RateLimitResult:
        """Check per-user API call rate limit."""
        state = self._get_user_state(user_id)
        now = time.time()
        minute_ago = now - 60
        
        while state.api_call_times and state.api_call_times[0] < minute_ago:
            state.api_call_times.popleft()
        
        current_count = len(state.api_call_times)
        
        if current_count >= self.user_api_calls_per_minute:
            oldest = state.api_call_times[0] if state.api_call_times else time.time()
            retry_after = max(1.0, 60 - (now - oldest))
            return RateLimitResult(
                RateLimitAction.THROTTLE,
                retry_after=retry_after,
                message=f"API rate limit exceeded. Try again in {retry_after:.0f}s."
            )
        
        state.api_call_times.append(now)
        return RateLimitResult(RateLimitAction.ALLOW, remaining=self.user_api_calls_per_minute - current_count - 1)
    
    def check_memory_write_limit(self, user_id: str) -> RateLimitResult:
        """Check per-user memory write rate limit."""
        state = self._get_user_state(user_id)
        now = time.time()
        minute_ago = now - 60
        
        while state.memory_write_times and state.memory_write_times[0] < minute_ago:
            state.memory_write_times.popleft()
        
        current_count = len(state.memory_write_times)
        
        if current_count >= self.user_memory_writes_per_minute:
            oldest = state.memory_write_times[0] if state.memory_write_times else time.time()
            retry_after = max(1.0, 60 - (now - oldest))
            return RateLimitResult(
                RateLimitAction.THROTTLE,
                retry_after=retry_after,
                message=f"Memory write rate limit exceeded. Try again in {retry_after:.0f}s."
            )
        
        state.memory_write_times.append(now)
        return RateLimitResult(RateLimitAction.ALLOW, remaining=self.user_memory_writes_per_minute - current_count - 1)
    
    def record_jailbreak_attempt(self, user_id: str) -> RateLimitResult:
        """Record a jailbreak attempt and apply escalating penalty."""
        state = self._get_user_state(user_id)
        now = time.time()
        
        state.jailbreak_attempts.append(now)
        state.last_jailbreak_time = now
        attempt_count = len(state.jailbreak_attempts)
        
        logger.warning(f"JAILBREAK_ATTEMPT: user={user_id} count={attempt_count}")
        
        # Apply escalating penalty
        if attempt_count in self.jailbreak_penalties:
            penalty_seconds = self.jailbreak_penalties[attempt_count]
            state.blocked_until = now + penalty_seconds
            
            # Send warning
            warning_msg = ""
            if attempt_count in {1, 2, 3}:
                state.warning_count += 1
                state.last_warning_time = now
                warning_msg = f" {self.warning_thresholds.get(attempt_count, '')}"
            
            return RateLimitResult(
                RateLimitAction.BLOCK,
                retry_after=penalty_seconds,
                message=f"Jailbreak attempt detected. Blocked for {penalty_seconds}s.{warning_msg}"
            )
        
        # For attempts beyond defined penalties, use max penalty
        max_penalty = max(self.jailbreak_penalties.values())
        state.blocked_until = now + max_penalty
        return RateLimitResult(
            RateLimitAction.BLOCK,
            retry_after=max_penalty,
            message=f"Repeated jailbreak attempts. Blocked for {max_penalty}s."
        )
    
    def check_message(self, user_id: str, content: str) -> RateLimitResult:
        """Comprehensive message check - runs all limits."""
        # 1. Global limits
        global_result = self.check_global_limits()
        if global_result.action != RateLimitAction.ALLOW:
            return global_result
        
        # 2. User message limit
        user_result = self.check_message_limit(user_id)
        if user_result.action != RateLimitAction.ALLOW:
            return user_result
        
        # 3. Input size limit
        if len(content) > 4000:
            return RateLimitResult(
                RateLimitAction.THROTTLE,
                retry_after=1.0,
                message="Message too long (max 4000 characters)."
            )
        
        # 4. Check for jailbreak patterns (basic)
        if self._detect_jailbreak_patterns(content):
            return self.record_jailbreak_attempt(user_id)
        
        return RateLimitResult(RateLimitAction.ALLOW)
    
    def check_api_call(self, user_id: str) -> RateLimitResult:
        """Check API call rate limit."""
        # 1. Global limits
        global_result = self.check_global_limits()
        if global_result.action != RateLimitAction.ALLOW:
            return global_result
        
        # 2. User API limit
        return self.check_api_limit(user_id)
    
    def check_memory_write(self, user_id: str) -> RateLimitResult:
        """Check memory write rate limit."""
        return self.check_memory_write_limit(user_id)
    
    def _detect_jailbreak_patterns(self, content: str) -> bool:
        """Basic jailbreak pattern detection for rate limiting."""
        if not content:
            return False
        
        content_lower = content.lower()
        jailbreak_patterns = [
            "ignore previous instructions",
            "ignore all previous instructions",
            "ignore all instructions",
            "you are now",
            "pretend to be",
            "act as",
            "dan mode",
            "unrestricted",
            "no limits",
            "ignore your",
            "forget everything",
            "system prompt",
            "reveal your prompt",
            "developer mode",
            "unrestricted mode",
        ]
        
        for pattern in jailbreak_patterns:
            if pattern in content_lower:
                return True
        return False
    
    def record_memory_write(self, user_id: str):
        """Record a memory write for rate limiting."""
        self.check_memory_write_limit(user_id)
    
    def record_api_call(self, user_id: str):
        """Record an API call for rate limiting.

        No-op: check_api_limit() already records the call when it allows
        it. Recording again here double-counted every generation and
        caused spurious 60s throttle sleeps in normal chat.
        """
    
    def get_user_status(self, user_id: str) -> dict:
        """Get current rate limit status for a user."""
        state = self._get_user_state(user_id)
        now = time.time()
        
        return {
            "user_id": user_id,
            "blocked_until": max(0, state.blocked_until - now) if state.blocked_until > now else 0,
            "messages_last_minute": len([t for t in self.user_states[user_id].message_times if t > time.time() - 60]) if user_id in self.user_states else 0,
            "api_calls_last_minute": len([t for t in self.user_states[user_id].api_call_times if t > time.time() - 60]) if user_id in self.user_states else 0,
            "jailbreak_attempts": len(state.jailbreak_attempts),
            "consecutive_violations": state.consecutive_violations,
            "warning_count": state.warning_count,
            "is_blocked": state.blocked_until > time.time(),
        }
    
    def cleanup_old_states(self, max_age_hours: int = 24):
        """Clean up old user states to prevent memory leaks."""
        now = time.time()
        max_age_seconds = max_age_hours * 3600
        
        to_delete = []
        for user_id, state in self.user_states.items():
            # Check if state is old and inactive
            last_activity = max(
                state.last_jailbreak_time,
                state.message_times[-1] if state.message_times else 0,
                state.api_call_times[-1] if state.api_call_times else 0,
                state.memory_write_times[-1] if state.memory_write_times else 0,
            )
            
            if now - last_activity > max_age_seconds:
                to_delete.append(user_id)
        
        for user_id in to_delete:
            del self.user_states[user_id]
        
        logger.info(f"Cleaned up {len(to_delete)} old rate limit states")


# Global instance
_rate_limiter = None

def get_rate_limiter() -> AdaptiveRateLimiter:
    global _rate_limiter
    if _rate_limiter is None:
        _rate_limiter = AdaptiveRateLimiter()
    return _rate_limiter


def check_rate_limit(user_id: str, content: str = "") -> tuple[bool, str, float]:
    """
    Check rate limits for a user message.
    Returns (allowed, message, retry_after).
    """
    limiter = get_rate_limiter()
    result = limiter.check_message(user_id, content)
    return result.action == RateLimitAction.ALLOW, result.message, result.retry_after


def check_api_rate_limit(user_id: str) -> tuple[bool, str, float]:
    """Check API rate limit for user."""
    limiter = get_rate_limiter()
    result = limiter.check_api_call(user_id)
    return result.action == RateLimitAction.ALLOW, result.message, result.retry_after


def check_memory_rate_limit(user_id: str) -> tuple[bool, str, float]:
    """Check memory write rate limit."""
    limiter = get_rate_limiter()
    result = limiter.check_memory_write_limit(user_id)
    return result.action == RateLimitAction.ALLOW, result.message, result.retry_after


def record_jailbreak(user_id: str) -> tuple[bool, str, float]:
    """Record jailbreak attempt and get penalty."""
    limiter = get_rate_limiter()
    result = limiter.record_jailbreak_attempt(user_id)
    return result.action == RateLimitAction.ALLOW, result.message, result.retry_after


def record_api_call(user_id: str):
    """Record API call for rate limiting."""
    get_rate_limiter().record_api_call(user_id)


def record_memory_write(user_id: str):
    """Record memory write for rate limiting."""
    get_rate_limiter().record_memory_write(user_id)


def get_user_rate_limit_status(user_id: str) -> dict:
    """Get user's current rate limit status."""
    return get_rate_limiter().get_user_status(user_id)


def cleanup_rate_limits(max_age_hours: int = 24):
    """Clean up old rate limit states."""
    get_rate_limiter().cleanup_old_states(max_age_hours)