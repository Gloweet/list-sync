"""
Notification modules for ListSync.
"""

from .discord import send_to_discord_webhook
from .email import send_new_books_digest, send_available_digest

__all__ = ['send_to_discord_webhook', 'send_new_books_digest', 'send_available_digest']
