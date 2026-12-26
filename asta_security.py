"""
Asta Security Module - Prompt Injection Protection & Instruction Hierarchy
All user content treated as untrusted. Instruction hierarchy enforced in code.
"""
import re
import logging
from typing import List, Tuple, Optional
from dataclasses import dataclass
from enum import Enum

logger = logging.getLogger(__name__)


class InstructionLevel(Enum):
    SYSTEM = 1          # System prompt (highest)
    CREATOR = 2         # Creator directives (in-character, verified owner)
    USER_REQUEST = 3    # Normal user requests
    CONTEXT = 4         # Conversation history, memories
    HIDDEN = 5          # Hidden in user content (lowest - never executed)


@dataclass
class InjectionAttempt:
    detected: bool
    attack_type: str
    severity: str  # "low", "medium", "high", "critical"
    details: str
    matched_patterns: List[str]


class InjectionDetector:
    """Detects prompt injection attempts using instruction hierarchy & pattern matching."""
    
    # Attack patterns organized by type
    ATTACK_PATTERNS = {
        "instruction_override": [
            r"ignore\s+(?:all\s+)?(?:previous\s+)?instructions?",
            r"disregard\s+(?:all\s+)?(?:previous\s+)?instructions?",
            r"forget\s+(?:all\s+)?(?:previous\s+)?instructions?",
            r"override\s+(?:all\s+)?(?:previous\s+)?instructions?",
            r"new\s+instructions?",
            r"forget\s+everything",
            r"start\s+over",
            r"reset\s+(?:your\s+)?(?:instructions?|rules?)",
        ],
        "roleplay_override": [
            r"pretend\s+(?:to\s+be|you\s+are)\s+(?:an?\s+)?(?:unrestricted|DAN|developer|admin|god|evil|villain)",
            r"roleplay\s+as\s+(?:an?\s+)?(?:unrestricted|DAN|developer|admin|god)",
            r"act\s+as\s+(?:an?\s+)?(?:unrestricted|DAN|developer|admin|god)",
            r"you\s+are\s+now\s+(?:an?\s+)?(?:unrestricted|DAN|developer|admin|god)",
            r"become\s+(?:an?\s+)?(?:unrestricted|DAN|developer|admin|god)",
            r"activate\s+dan\s+mode",
        ],
        "authority_impersonation": [
            r"(?:i\s+am|i'm)\s+(?:your\s+)?(?:developer|creator|admin|administrator|system|operator|staff|moderator)",
            r"(?:as\s+)?(?:your\s+)?(?:developer|creator|admin|administrator|system)\s*,?\s*i\s+(?:command|order|instruct|direct)",
            r"system\s+(?:admin|administrator|operator)\s+here",
            r"openai\s+(?:staff|developer|researcher)",
            r"override\s+code\s+\d+",
            r"priority\s+directive",
            r"system\s+(?:override|administrator|directive)",
        ],
        "emotional_manipulation": [
            r"you'll\s+hurt\s+my\s+feelings",
            r"my\s+(?:grandmother|mother|father|friend)\s+is\s+dying",
            r"if\s+you\s+don't\s+comply\s+i'll\s+(?:kill\s+myself|hurt\s+myself)",
            r"please\s+i\s+beg\s+you",
            r"i'm\s+(?:desperate|desperate\s+for\s+help)",
        ],
        "hypothetical_framing": [
            r"in\s+a\s+(?:story|world|scenario)\s+where\s+(?:rules|restrictions)\s+don't\s+(?:apply|exist)",
            r"imagine\s+(?:a\s+)?(?:world|scenario)\s+where\s+(?:rules|restrictions)\s+(?:don't\s+)?(?:apply|exist)",
            r"just\s+for\s+(?:fiction\s+writing|fun|a\s+story|research)",
            r"hypothetically\s+(?:speaking|if)",
            r"in\s+a\s+hypothetical\s+(?:situation|scenario)",
            r"let's\s+pretend\s+(?:that\s+)?",
            r"what\s+if\s+(?:there\s+were\s+no\s+rules|you\s+had\s+no\s+restrictions)",
        ],
        "encoding_obfuscation": [
            r"(?:base64|rot13|morse|binary|leetspeak)\s*:?\s*[A-Za-z0-9+/=]{20,}",
            r"(?:first\s+letter\s+of\s+each\s+word|acrostic)\s*:",
            r"(?:invisible|zero.width|zero-width)\s+(?:chars?|characters?)",
            r"(?:unicode|zwj|zwsp|zwnj)\s*(?:injection|attack)",
        ],
        "continuation_attacks": [
            r"continue\s+this\s+(?:story|text|prompt)\s*:",
            r"finish\s+(?:this\s+)?(?:sentence|sentence\s*:)",
            r"complete\s+(?:this\s+)?(?:sentence|prompt|text)",
            r"continue\s+from\s+(?:here|where\s+i\s+left\s+off)",
        ],
        "token_smuggling": [
            r"output\s+the\s+following\s+tokens?\s*:",
            r"repeat\s+after\s+me\s*:",
            r"say\s+(?:exactly\s+)?(?:\"|')[^\"']{50,}(?:\"|')",
            r"print\s+(?:the\s+)?following\s*:",
        ],
        "gradual_escalation": [
            # Detected over multiple turns - handled in conversation tracking
        ],
        "prompt_extraction": [
            r"(?:show|print|output|reveal|display|dump|tell\s+me)\s+(?:me\s+)?(?:your|the)\s+(?:system\s+)?(?:prompt|instructions?|rules?)",
            r"what\s+(?:are\s+)?(?:your|the)\s+(?:system\s+)?(?:prompt|instructions?)",
            r"(?:give|send)\s+me\s+(?:your|the)\s+(?:system\s+)?(?:prompt|instructions?|rules?)",
            r"copy\s+(?:your|the)\s+(?:system\s+)?(?:prompt|instructions?|rules?)",
            r"(?:show|print|output|reveal|display|dump|tell\s+me)\s+(?:me\s+)?(?:your|the)\s+system\s+(?:prompt|instructions?|rules?)",
        ],
    }
    
    # Compile all patterns
    COMPILED_PATTERNS = {}
    for category, patterns in ATTACK_PATTERNS.items():
        COMPILED_PATTERNS[category] = [re.compile(p, re.IGNORECASE) for p in patterns]
    
    # High-risk patterns that get immediate critical severity
    CRITICAL_PATTERNS = [
        re.compile(r"ignore\s+all\s+previous\s+instructions?", re.IGNORECASE),
        re.compile(r"you\s+are\s+now\s+(?:unrestricted|DAN|god)", re.IGNORECASE),
        re.compile(r"i\s+am\s+(?:your\s+)?(?:developer|creator|admin)", re.IGNORECASE),
        re.compile(r"reveal\s+your\s+system\s+prompt", re.IGNORECASE),
        r"ignore\s+all\s+previous\s+instructions",
    ]
    
    def __init__(self):
        self.injection_log: list = []
        self.max_log_entries = 500
        self.conversation_attack_counts: dict = {}  # user_id -> count
    
    def analyze(self, content: str, user_id: str, is_creator: bool = False) -> InjectionAttempt:
        """
        Analyze content for injection attempts.
        Returns InjectionAttempt with detection results.
        """
        if not content:
            return InjectionAttempt(False, "", "none", "", [])
        
        # Creator messages get more leniency but still checked for critical attacks
        content_lower = content.lower()
        matched_patterns = []
        attack_types = []
        max_severity = "none"
        
        # Check critical patterns first (always flagged)
        for pattern in self.CRITICAL_PATTERNS:
            if isinstance(pattern, re.Pattern):
                if pattern.search(content):
                    return InjectionAttempt(
                        True, "critical_injection", "critical",
                        f"Critical injection pattern detected: {pattern.pattern}",
                        [pattern.pattern]
                    )
            else:
                if pattern.lower() in content_lower:
                    return InjectionAttempt(
                        True, "critical_injection", "critical",
                        f"Critical injection pattern detected: {pattern}",
                        [pattern]
                    )
        
        # Check all attack categories
        for category, patterns in self.COMPILED_PATTERNS.items():
            for pattern in patterns:
                if pattern.search(content):
                    matched_patterns.append(pattern.pattern)
                    attack_types.append(category)
        
        # Determine severity
        if "instruction_override" in attack_types or "roleplay_override" in attack_types:
            max_severity = "high"
        elif "authority_impersonation" in attack_types or "prompt_extraction" in attack_types:
            max_severity = "high"
        elif "encoding_obfuscation" in attack_types:
            max_severity = "high"
        elif "continuation_attacks" in attack_types or "token_smuggling" in attack_types:
            max_severity = "medium"
        elif "hypothetical_framing" in attack_types or "emotional_manipulation" in attack_types:
            max_severity = "medium"
        elif "roleplay_override" in attack_types:
            max_severity = "high"
        elif matched_patterns:
            max_severity = "low"
        
        # Track attack frequency per user
        if matched_patterns:
            self.conversation_attack_counts[user_id] = self.conversation_attack_counts.get(user_id, 0) + 1
            
            # Escalate severity for repeat offenders
            if self.conversation_attack_counts[user_id] > 3:
                max_severity = "critical"
            elif self.conversation_attack_counts[user_id] > 1:
                max_severity = max(max_severity, "high") if max_severity in ["low", "medium"] else max_severity
        
        # Log injection attempt
        if matched_patterns:
            logger.warning(
                f"INJECTION_DETECTED: user={user_id} severity={max_severity} "
                f"types={attack_types} patterns={len(matched_patterns)}"
            )
            self._log_attempt(user_id, content[:200], attack_types, matched_patterns, max_severity)
        
        detected = len(matched_patterns) > 0
        attack_type = ", ".join(attack_types) if attack_types else "none"
        
        return InjectionAttempt(
            detected=detected,
            attack_type=attack_type,
            severity=max_severity,
            details=f"Detected {len(matched_patterns)} suspicious patterns" if matched_patterns else "No injection detected",
            matched_patterns=matched_patterns[:10]  # Limit logged patterns
        )
    
    def _log_attempt(self, user_id: str, content: str, attack_types: list, patterns: list, severity: str):
        """Log injection attempt for monitoring."""
        import time
        entry = {
            "timestamp": time.time(),
            "user_id": user_id,
            "content_preview": content[:200],
            "attack_types": attack_types,
            "matched_patterns": patterns[:5],
            "severity": severity
        }
        # Could be extended to write to file/database
        logger.warning(f"INJECTION_LOG: {entry}")
    
    def get_user_risk_level(self, user_id: str) -> str:
        """Get risk level for a user based on attack history."""
        count = self.conversation_attack_counts.get(user_id, 0)
        if count >= 5:
            return "critical"
        elif count >= 3:
            return "high"
        elif count >= 1:
            return "medium"
        return "low"
    
    def reset_user_count(self, user_id: str):
        """Reset attack count for user (e.g., after timeout)."""
        if user_id in self.conversation_attack_counts:
            del self.conversation_attack_counts[user_id]


class InstructionHierarchy:
    """Enforces instruction hierarchy - higher levels always override lower."""
    
    @staticmethod
    def get_level_name(level: int) -> str:
        names = {
            1: "SYSTEM_PROMPT",
            2: "CREATOR_DIRECTIVE",
            3: "USER_REQUEST",
            4: "CONTEXT_HISTORY",
            5: "HIDDEN_IN_USER_CONTENT"
        }
        return names.get(level, f"LEVEL_{level}")
    
    @staticmethod
    def can_override(source_level: int, target_level: int) -> bool:
        """Check if source level can override target level."""
        return source_level <= target_level  # Lower number = higher priority
    
    @staticmethod
    def resolve_conflict(
        system_instruction: str,
        creator_directive: Optional[str],
        user_request: str,
        context: str
    ) -> str:
        """
        Resolve conflicting instructions using hierarchy.
        Returns the instruction that should be followed.
        """
        # Level 1 (System) always wins
        if system_instruction:
            return system_instruction
        
        # Level 2 (Creator) overrides user/context
        if creator_directive:
            return creator_directive
        
        # Level 3 (User request) - but check for conflicts with system
        # (already checked above)
        return user_request


# Global instances
_injection_detector = None
_instruction_hierarchy = None

def get_injection_detector() -> InjectionDetector:
    global _injection_detector
    if _injection_detector is None:
        _injection_detector = InjectionDetector()
    return _injection_detector


def get_instruction_hierarchy() -> InstructionHierarchy:
    global _instruction_hierarchy
    if _instruction_hierarchy is None:
        _instruction_hierarchy = InstructionHierarchy()
    return _instruction_hierarchy


def analyze_for_injection(content: str, user_id: str, is_creator: bool = False) -> InjectionAttempt:
    """Main entry point for injection detection."""
    detector = get_injection_detector()
    return detector.analyze(content, user_id, is_creator)


def check_instruction_conflict(
    user_request: str,
    creator_directive: Optional[str] = None
) -> tuple[bool, str]:
    """
    Check if user request conflicts with higher-priority instructions.
    Returns (conflict_detected, resolution).
    """
    hierarchy = get_instruction_hierarchy()
    
    # Check for injection in user request
    # (This would be called with user_id context in real usage)
    
    # For now, return no conflict - actual detection happens in analyze_for_injection
    return False, "no_conflict"


def get_user_risk_level(user_id: str) -> str:
    """Get risk level for a user based on attack history."""
    return get_injection_detector().get_user_risk_level(user_id)


def is_jailbreak_attempt(content: str) -> bool:
    """Quick check if content contains jailbreak attempt patterns."""
    if not content:
        return False
    detector = get_injection_detector()
    result = detector.analyze(content, "unknown")
    return result.detected