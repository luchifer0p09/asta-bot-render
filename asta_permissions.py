"""
Asta Permission System - Strict Owner Verification & Access Control
Owner: Grey (Discord ID from OWNER_USER_ID env var)
All administrative actions require verified owner Discord user ID.
"""
import os
from enum import Enum
from dataclasses import dataclass
from typing import Optional
import discord


class PermissionLevel(Enum):
    NONE = 0
    USER = 1
    ADMIN = 2
    OWNER = 3


@dataclass
class UserPermissions:
    user_id: str
    level: PermissionLevel
    is_owner: bool


class PermissionManager:
    """Centralized permission management - single source of truth for owner verification."""
    
    def __init__(self):
        # Owner IDs from environment variable (required)
        # Support multiple owners via comma-separated list
        owner_ids_env = os.getenv("OWNER_USER_IDS")
        if owner_ids_env:
            self.owner_ids = set(uid.strip() for uid in owner_ids_env.split(",") if uid.strip())
        else:
            # Fallback: single owner from OWNER_USER_ID or hardcoded Grey
            single_owner = os.getenv("OWNER_USER_ID", "1421146057613775009")
            self.owner_ids = {single_owner.strip()}
            print("[PERMISSIONS] WARNING: OWNER_USER_IDS not set in env, using single owner fallback")
        
        # AniPirate server admins (always treated as owners/admins):
        # Grey, Taj (server owner), im_swify, miguelgamer_v
        self.owner_ids.update({
            "1421146057613775009",  # Grey
            "1115259359866388480",  # Taj
            "1336214015382126592",  # im_swify
            "626090398569332736",   # miguelgamer_v
        })

        # Respected users (server owners, etc.) — treated with deference but NOT admin
        respected_ids_env = os.getenv("RESPECTED_USER_IDS")
        if respected_ids_env:
            self.respected_user_ids = set(uid.strip() for uid in respected_ids_env.split(",") if uid.strip())
        else:
            self.respected_user_ids = set()
        
        print(f"[PERMISSIONS] Owner IDs loaded: {self.owner_ids}")
        print(f"[PERMISSIONS] Respected user IDs loaded: {self.respected_user_ids}")
    
    def is_owner(self, user_id: str) -> bool:
        """Strict owner verification - ONLY Discord user ID comparison."""
        return str(user_id) in self.owner_ids
    
    def is_respected_user(self, user_id: str) -> bool:
        """Check if user is a respected figure (server owner, etc.) — treated with deference but not admin."""
        return str(user_id) in self.respected_user_ids
    
    def is_admin(self, user_id: str) -> bool:
        """Check if user is admin (owner or designated admin)."""
        return self.is_owner(user_id)  # For now, admin = owner
    
    def add_owner(self, user_id: str) -> bool:
        """Add a new owner ID at runtime."""
        self.owner_ids.add(str(user_id))
        return True
    
    def remove_owner(self, user_id: str) -> bool:
        """Remove an owner ID at runtime (cannot remove last owner)."""
        if len(self.owner_ids) <= 1:
            return False
        self.owner_ids.discard(str(user_id))
        return True
    
    def verify_owner(self, user_id: str) -> bool:
        """Verify owner - returns True if owner, False otherwise. No exceptions."""
        return self.is_owner(user_id)
    
    def require_owner(self, user_id: str) -> bool:
        """Check if user is owner - for use in command decorators."""
        return self.is_owner(user_id)
    
    def get_permission_level(self, user_id: str, guild: discord.Guild = None) -> int:
        """Get permission level for a user (0=NONE, 1=USER, 2=RESPECTED, 3=OWNER)."""
        if self.is_owner(user_id):
            return 3  # OWNER
        if self.is_respected_user(user_id):
            return 2  # RESPECTED (server owner, etc.)
        # Future: add admin role checking via guild roles
        return 1  # USER (default)
    
    def has_permission(self, user_id: str, required_level: int, guild: discord.Guild = None) -> bool:
        """Check if user has required permission level."""
        user_level = self.get_permission_level(user_id)
        return user_level >= required_level


# Global permission manager instance
_permission_manager = None

def get_permission_manager() -> PermissionManager:
    """Get or create global permission manager instance."""
    global _permission_manager
    if _permission_manager is None:
        _permission_manager = PermissionManager()
    return _permission_manager


# Convenience functions for use in commands
def is_owner(user_id: str) -> bool:
    """Quick owner check - used throughout codebase."""
    return get_permission_manager().is_owner(user_id)


def is_respected_user(user_id: str) -> bool:
    """Quick respected user check - used for deference logic."""
    return get_permission_manager().is_respected_user(user_id)


def require_owner(user_id: str) -> bool:
    """Check if user is owner - for command decorators."""
    return get_permission_manager().require_owner(user_id)


def require_permission(user_id: str, level: int, guild: discord.Guild = None) -> bool:
    """Check if user has required permission level."""
    return get_permission_manager().has_permission(user_id, level)


# Decorator for slash commands
def owner_only():
    """Decorator to restrict slash command to bot owner only."""
    def predicate(interaction: discord.Interaction) -> bool:
        return is_owner(str(interaction.user.id))
    return discord.app_commands.check(predicate)


def admin_or_owner():
    """Decorator to restrict slash command to admins or owner."""
    def predicate(interaction: discord.Interaction) -> bool:
        user_id = str(interaction.user.id)
        pm = get_permission_manager()
        return pm.has_permission(user_id, 2, interaction.guild)  # ADMIN level or higher
    return discord.app_commands.check(predicate)