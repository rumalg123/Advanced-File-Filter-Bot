import asyncio
import html
import os
import re
import shlex
import signal
import tempfile
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Dict, List

from pyrogram import Client, enums, filters
from pyrogram.types import Message, InlineKeyboardButton, InlineKeyboardMarkup

from core.cache.config import CacheKeyGenerator
from core.database.errors import USER_ACCESS_RETRY_MESSAGE
from core.utils.telegram_api import telegram_api
from core.services.broadcast import BroadcastService
from core.cache.monitor import CacheMonitor
from core.concurrency.semaphore_manager import semaphore_manager
from core.utils.button_builder import ButtonBuilder
from core.utils.caption import CaptionFormatter
from core.utils.error_formatter import ErrorMessageFormatter
from core.utils.helpers import format_file_size
from core.utils.logger import get_logger
from core.utils.performance import performance_monitor
from core.utils.validators import admin_only, is_premium_valid, normalize_expiry_date, owner_only
from handlers.commands_handlers.base import BaseCommandHandler
from repositories.user import UserStatus

logger = get_logger(__name__)


class AdminCommandHandler(BaseCommandHandler):
    """Handler for admin-only commands"""

    MAX_PREMIUM_OVERRIDE_DAYS = 36500
    SHELL_TIMEOUT_SECONDS = 300

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.broadcasting_in_progress = False
        self.broadcast_task = None
        self.broadcast_state_key = CacheKeyGenerator.broadcast_state()
        self.broadcast_state_ttl = 3600

    def _get_active_broadcast_task(self):
        """Return the active broadcast task if one is still running."""
        task = self.broadcast_task
        if task and not task.done():
            return task

        global_task = getattr(self.bot, '_active_broadcast_task', None)
        if global_task and not global_task.done():
            return global_task

        return None

    def _has_pending_broadcast(self) -> bool:
        """Check whether a broadcast is awaiting confirmation."""
        return bool(getattr(self.bot, '_pending_broadcast', None))

    async def _clear_pending_broadcast(self, *, reset_rate_limit: bool) -> bool:
        """Clear a pending confirmation and optionally release its limiter."""
        pending = getattr(self.bot, '_pending_broadcast', None)
        self.bot._pending_broadcast = None

        if not pending:
            return False

        if reset_rate_limit:
            admin_id = pending.get('admin_id')
            if admin_id:
                try:
                    await self.bot.app_rate_limiter.reset_rate_limit(
                        admin_id, 'broadcast'
                    )
                except Exception as e:
                    logger.warning(
                        "Could not reset broadcast rate limit for admin %s: %s",
                        admin_id,
                        e
                    )

        return True
        
    async def _get_broadcast_state(self):
        """Get broadcast state from Redis and in-memory task tracking."""
        try:
            state = await self.bot.cache.get(self.broadcast_state_key)
            redis_active = state == "active" if state else False
            task_active = self._get_active_broadcast_task() is not None
            is_active = redis_active or task_active or self.broadcasting_in_progress
            logger.debug(
                "Broadcast state check: redis=%s task=%s memory=%s -> %s",
                state,
                task_active,
                self.broadcasting_in_progress,
                is_active
            )
            self.broadcasting_in_progress = is_active
            return is_active
        except Exception as e:
            logger.error(f"Error getting broadcast state: {e}")
            return self.broadcasting_in_progress or self._get_active_broadcast_task() is not None
    
    async def _set_broadcast_state(self, active: bool):
        """Set broadcast state in Redis"""
        try:
            if active:
                await self.bot.cache.set(self.broadcast_state_key, "active", expire=self.broadcast_state_ttl)
                logger.info("Broadcast state set to ACTIVE")
            else:
                await self.bot.cache_invalidator.invalidate_broadcast_state(self.broadcast_state_key)
                logger.info("Broadcast state cleared")
            self.broadcasting_in_progress = active
        except Exception as e:
            logger.error(f"Error setting broadcast state: {e}")
            self.broadcasting_in_progress = active  # Always update memory state

    async def _refresh_broadcast_state(self):
        """Keep the broadcast state key alive for long-running broadcasts."""
        try:
            refreshed = await self.bot.cache.expire(self.broadcast_state_key, self.broadcast_state_ttl)
            if not refreshed:
                await self.bot.cache.set(self.broadcast_state_key, "active", expire=self.broadcast_state_ttl)
        except Exception as e:
            logger.error(f"Error refreshing broadcast state: {e}")

    def _parse_quoted_command(self, text: str) -> List[str]:
        """Parse command with quoted arguments"""
        try:
            return shlex.split(text)
        except ValueError:
            # Fallback to simple split if shlex fails
            return text.split()

    @staticmethod
    def _truncate_message_preview(text: str, limit: int = 200) -> str:
        """
        Build a safe preview string from Pyrogram rich text objects.

        Pyrogram's rich string wrapper can raise on direct slicing when emoji
        land on a surrogate boundary, so convert to a plain Python string first.
        """
        plain_text = str(text)
        return plain_text[:limit] + ("..." if len(plain_text) > limit else "")

    async def _notify_user(self, client: Client, user_id: int, message: str) -> bool:
        """Send notification to user, return True if successful"""
        try:
            await telegram_api.call_api(
                client.send_message,
                user_id,
                message,
                chat_id=user_id
            )
            return True
        except Exception as e:
            logger.warning(f"Failed to notify user {user_id}: {e}")
            return False
    @admin_only
    async def broadcast_command(self, client: Client, message: Message):
        """Enhanced broadcast command with HTML formatting and preview"""
        if not message.reply_to_message:
            await message.reply_text(
                ErrorMessageFormatter.format_warning("Reply to a message to broadcast it.") + "\n\n"
                "<b>Features:</b>\n"
                "• Preserves Telegram message formatting\n"
                "• Parses supported HTML tags in plain text and captions\n"
                "• Preview before sending\n"
                "• Can broadcast text, photos, videos, documents\n"
                "• Confirmation buttons for safety",
                parse_mode=CaptionFormatter.get_parse_mode()
            )
            return

        # Check persistent broadcast state
        is_broadcasting = await self._get_broadcast_state()
        if is_broadcasting:
            await message.reply_text(ErrorMessageFormatter.format_warning("A broadcast is already in progress. Use /stop_broadcast to stop it."))
            return

        if self._has_pending_broadcast():
            await message.reply_text(
                ErrorMessageFormatter.format_warning(
                    "A broadcast confirmation is already pending. Confirm or cancel it first."
                )
            )
            return

        # Rate limit check
        is_allowed, cooldown = await self.bot.app_rate_limiter.check_rate_limit(
            message.from_user.id,
            'broadcast'
        )
        if not is_allowed:
            await message.reply_text(
                ErrorMessageFormatter.format_warning(f"Broadcast rate limit. Try again in {cooldown} seconds.")
            )
            return

        broadcast_msg = message.reply_to_message
        user_count = await self.bot.user_repo.count(BroadcastService.recipient_filter(self.bot.config.ADMINS))

        # Create preview message
        preview_text = f"📡 <b>Broadcast Preview</b>\n\n"
        preview_text += f"👥 <b>Total Recipients:</b> {user_count:,} users\n\n"
        preview_text += f"📄 <b>Message Preview:</b>\n"
        
        if broadcast_msg.text:
            # Show text preview (limit to 200 chars)
            text_preview = html.escape(
                self._truncate_message_preview(broadcast_msg.text)
            )
            preview_text += f"<i>{text_preview}</i>"
        elif broadcast_msg.caption:
            # Show caption preview for media
            caption_preview = html.escape(
                self._truncate_message_preview(broadcast_msg.caption)
            )
            preview_text += f"<i>{caption_preview}</i>"
        elif broadcast_msg.document:
            file_name = html.escape(str(broadcast_msg.document.file_name or "Unnamed"))
            preview_text += f"📄 <i>Document: {file_name}</i>"
        elif broadcast_msg.photo:
            preview_text += f"🖼 <i>Photo</i>"
        elif broadcast_msg.video:
            preview_text += f"🎥 <i>Video</i>"
        elif broadcast_msg.audio:
            preview_text += f"🎵 <i>Audio</i>"
        else:
            preview_text += f"📱 <i>Media message</i>"

        preview_text += "\n\n" + ErrorMessageFormatter.format_warning(
            "This will send the message to all users.", title="Warning"
        )

        # Confirmation buttons
        buttons = InlineKeyboardMarkup([
            [
                ButtonBuilder.action_button("✅ Confirm Broadcast", callback_data="confirm_broadcast"),
                ButtonBuilder.action_button("❌ Cancel", callback_data="cancel_broadcast")
            ]
        ])

        # Publish pending state only after Telegram accepts the preview. A
        # failed preview must not leave a phantom confirmation or consumed
        # broadcast limit behind.
        try:
            await message.reply_text(
                preview_text,
                reply_markup=buttons,
                parse_mode=CaptionFormatter.get_parse_mode()
            )
        except Exception as e:
            try:
                await self.bot.app_rate_limiter.reset_rate_limit(
                    message.from_user.id, 'broadcast'
                )
            except Exception as reset_error:
                logger.warning(
                    "Could not reset broadcast limit after preview failure: %s",
                    reset_error
                )
            logger.error("Could not send broadcast preview: %s", e)
            return

        self.bot._pending_broadcast = {
            'message': broadcast_msg,
            'admin_id': message.from_user.id,
            'admin_message_id': message.id
        }

    async def handle_broadcast_confirmation(self, client: Client, callback_query):
        """Handle broadcast confirmation callback"""
        if not hasattr(self.bot, '_pending_broadcast') or not self.bot._pending_broadcast:
            await callback_query.answer(ErrorMessageFormatter.format_not_found("Pending broadcast", plain_text=True), show_alert=True)
            return

        pending = self.bot._pending_broadcast
        if callback_query.from_user.id != pending['admin_id']:
            await callback_query.answer(ErrorMessageFormatter.format_access_denied("Only the admin who initiated this broadcast can confirm it", plain_text=True), show_alert=True)
            return

        if callback_query.data == "cancel_broadcast":
            await callback_query.answer("Broadcast cancelled")
            await self._clear_pending_broadcast(reset_rate_limit=True)
            await callback_query.message.edit_text(ErrorMessageFormatter.format_info("Broadcast cancelled", title="Cancelled"))
            return

        if callback_query.data == "confirm_broadcast":
            # Check persistent broadcast state
            is_broadcasting = await self._get_broadcast_state()
            if is_broadcasting:
                await callback_query.answer(
                    ErrorMessageFormatter.format_warning(
                        "A broadcast is already in progress.",
                        plain_text=True
                    ),
                    show_alert=True
                )
                return

            # Callback queries expire quickly. Acknowledge the button before
            # starting a potentially long-running delivery operation.
            await callback_query.answer("Broadcast started")

            # Set broadcast state as active
            await self._set_broadcast_state(True)
            broadcast_msg = pending['message']

            logger.info(f"Starting broadcast for admin {callback_query.from_user.id}")
            try:
                await callback_query.message.edit_text("📡 Starting broadcast...")
            except Exception as e:
                logger.error("Could not initialize broadcast status message: %s", e)
                await self._set_broadcast_state(False)
                await self._clear_pending_broadcast(reset_rate_limit=True)
                return

            # Progress callback
            async def update_progress(stats: Dict[str, int]):
                try:
                    processed = stats['success'] + stats['blocked'] + stats['deleted'] + stats['failed']
                    total = stats['total']
                    progress_percent = (processed / total * 100) if total else 0.0

                    await self._refresh_broadcast_state()

                    text = (
                            f"📡 <b>Broadcast Progress</b>\n\n"
                            f"👥 Total Users: {stats['total']:,}\n"
                            f"✅ Success: {stats['success']:,}\n"
                            f"🚫 Blocked: {stats['blocked']:,}\n"
                            f"❌ Deleted: {stats['deleted']:,}\n"
                            f"⚠️ Failed: {stats['failed']:,}\n\n"
                            f"📊 Processed: {processed:,}/{stats['total']:,}\n"
                            f"⏳ Progress: {progress_percent:.1f}%"
                        )

                    await telegram_api.call_api(
                            callback_query.message.edit_text,
                            text,
                            parse_mode=CaptionFormatter.get_parse_mode()
                        )
                except Exception as e:
                    logger.error(f"Progress update error: {e}")

            # Start broadcast task
            start_time = datetime.now()
            
            try:
                self.broadcast_task = asyncio.create_task(
                    self.bot.broadcast_service.broadcast_to_users(
                        client,
                        broadcast_msg,
                        progress_callback=update_progress
                    )
                )
                
                # Store global reference for cross-handler access
                self.bot._active_broadcast_task = self.broadcast_task
                
                final_stats = await self.broadcast_task

                # Final message
                duration = datetime.now() - start_time
                if final_stats['total'] == 0:
                    await callback_query.message.edit_text(
                        ErrorMessageFormatter.format_info("Broadcast completed", title="Broadcast Completed") + "\n\n"
                        f"Duration: {duration}\n"
                        "Total Users: 0\n"
                        "Success: 0\n"
                        "Blocked: 0\n"
                        "Deleted: 0\n"
                        "Failed: 0",
                        parse_mode=CaptionFormatter.get_parse_mode()
                    )
                    return
                success_rate = (
                    final_stats['success'] / final_stats['total'] * 100
                    if final_stats['total'] else 0.0
                )
                final_text = (
                    ErrorMessageFormatter.format_success("Broadcast Completed!", title="Broadcast Completed") + "\n\n"
                    f"⏱ Duration: {duration}\n"
                    f"📊 Total Users: {final_stats['total']:,}\n"
                    f"✅ Success: {final_stats['success']:,} ({success_rate:.1f}%)\n"
                    f"🚫 Blocked: {final_stats['blocked']:,}\n"
                    f"❌ Deleted: {final_stats['deleted']:,}\n"
                    f"⚠️ Failed: {final_stats['failed']:,}"
                )

                await callback_query.message.edit_text(final_text, parse_mode=CaptionFormatter.get_parse_mode())

                # Log broadcast
                if self.bot.config.LOG_CHANNEL:
                    try:
                        await telegram_api.call_api(
                            client.send_message,
                            self.bot.config.LOG_CHANNEL,
                            f"#Broadcast\n"
                            f"Admin: {callback_query.from_user.mention}\n"
                            f"Total: {final_stats['total']:,}\n"
                            f"Success: {final_stats['success']:,}",
                            parse_mode=CaptionFormatter.get_parse_mode(),
                            chat_id=self.bot.config.LOG_CHANNEL
                        )
                    except Exception as e:
                        logger.warning("Could not write broadcast log: %s", e)

            except asyncio.CancelledError:
                await callback_query.message.edit_text(
                    "🛑 <b>Broadcast Stopped</b>\n\n"
                    "The broadcast was manually stopped by an admin.",
                    parse_mode=CaptionFormatter.get_parse_mode()
                )
                # Reset rate limit when broadcast is cancelled
                await self.bot.app_rate_limiter.reset_rate_limit(callback_query.from_user.id, 'broadcast')
            except Exception as e:
                logger.error(f"Broadcast error: {e}")
                await callback_query.message.edit_text(
                    ErrorMessageFormatter.format_failed(str(e), action="Broadcast"),
                    parse_mode=CaptionFormatter.get_parse_mode()
                )
                # Reset rate limit when broadcast fails
                await self.bot.app_rate_limiter.reset_rate_limit(callback_query.from_user.id, 'broadcast')
            finally:
                await self._set_broadcast_state(False)
                self.broadcast_task = None
                await self._clear_pending_broadcast(reset_rate_limit=False)
                # Clear global reference
                if hasattr(self.bot, '_active_broadcast_task'):
                    self.bot._active_broadcast_task = None

    @admin_only
    async def stop_broadcast_command(self, client: Client, message: Message):
        """Stop ongoing broadcast"""
        # Check persistent broadcast state
        is_broadcasting = await self._get_broadcast_state()
        memory_state = self.broadcasting_in_progress
        task_exists = self.broadcast_task is not None
        
        # Also check global task reference
        global_task_exists = hasattr(self.bot, '_active_broadcast_task') and self.bot._active_broadcast_task is not None
        
        logger.info(f"Stop broadcast check - Redis: {is_broadcasting}, Memory: {memory_state}, Task: {task_exists}, Global: {global_task_exists}")

        pending_cleared = await self._clear_pending_broadcast(
            reset_rate_limit=True
        )

        if not is_broadcasting and not memory_state and not task_exists and not global_task_exists:
            if pending_cleared:
                await message.reply_text(
                    ErrorMessageFormatter.format_info(
                        "Pending broadcast confirmation cancelled.",
                        title="Broadcast Cancelled"
                    ),
                    parse_mode=CaptionFormatter.get_parse_mode()
                )
                return
            await message.reply_text(ErrorMessageFormatter.format_not_found("Broadcast") + " currently in progress")
            return

        # Clear persistent state regardless of task status
        await self._set_broadcast_state(False)
        
        # Try to find and cancel the broadcast task across all handlers
        task_cancelled = False
        if self.broadcast_task:
            self.broadcast_task.cancel()
            task_cancelled = True
            logger.info("Cancelled broadcast task from current handler instance")
        
        # Also check if there's a global broadcast task reference we can cancel
        if hasattr(self.bot, '_active_broadcast_task') and self.bot._active_broadcast_task:
            try:
                self.bot._active_broadcast_task.cancel()
                self.bot._active_broadcast_task = None  # Clear immediately after cancelling
                task_cancelled = True
                logger.info("Cancelled broadcast task from global reference")
            except Exception as e:
                logger.error(f"Error cancelling global broadcast task: {e}")
                # Clear reference even if cancellation failed
                self.bot._active_broadcast_task = None
        
        if task_cancelled:
            await message.reply_text("🛑 <b>Broadcast stopped!</b>\n\nThe ongoing broadcast has been cancelled.", parse_mode=CaptionFormatter.get_parse_mode())
        else:
            # Handle case where bot was restarted but broadcast state persisted
            await message.reply_text(
                "🛑 <b>Broadcast state cleared!</b>\n\n"
                "The broadcast was likely interrupted by a restart. State has been reset.",
                parse_mode=CaptionFormatter.get_parse_mode()
            )

    @admin_only
    async def reset_broadcast_limit_command(self, client: Client, message: Message):
        """Reset broadcast rate limit for admin (for testing/debugging)"""
        try:
            user_id = message.from_user.id
            pending_cleared = await self._clear_pending_broadcast(
                reset_rate_limit=True
            )
            await self.bot.app_rate_limiter.reset_rate_limit(user_id, 'broadcast')
            await message.reply_text(
                ErrorMessageFormatter.format_success("Broadcast Rate Limit Reset", title="Broadcast Rate Limit Reset") + "\n\n"
                "You can now use the broadcast command again."
                + ("\nPending confirmation cleared." if pending_cleared else ""),
                parse_mode=CaptionFormatter.get_parse_mode()
            )
            logger.info(f"Admin {user_id} reset their broadcast rate limit")
        except Exception as e:
            await message.reply_text(ErrorMessageFormatter.format_error(f"Error resetting rate limit: {str(e)}"))
            logger.error(f"Error resetting broadcast rate limit: {e}")

    @admin_only
    async def users_command(self, client: Client, message: Message):
        """Get total users count"""
        stats = await self.bot.user_repo.get_user_stats()

        text = (
            f"👥 <b>User Statistics</b>\n\n"
            f"Total Users: {stats['total']:,}\n"
            f"Premium Users: {stats['premium']:,}\n"
            f"Banned Users: {stats['banned']:,}\n"
            f"Active Today: {stats['active_today']:,}"
        )

        await message.reply_text(text)

    @admin_only
    async def banned_users_command(self, client: Client, message: Message):
        await self._send_user_access_report(message, banned=True)

    @admin_only
    async def premium_users_command(self, client: Client, message: Message):
        await self._send_user_access_report(message, banned=False)

    @staticmethod
    def _report_date(value):
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value)
            except ValueError:
                return 'Unknown'
        if isinstance(value, datetime):
            return f'{normalize_expiry_date(value).astimezone(UTC):%Y-%m-%d %H:%M UTC}'
        return 'Unknown'

    async def _send_user_access_report(self, message: Message, *, banned: bool):
        if message.chat.type != enums.ChatType.PRIVATE:
            await message.reply_text('Open a private chat with the bot to view this report.')
            return

        title = 'Banned users' if banned else 'Active premium users'
        filename = 'banned-users.txt' if banned else 'premium-users.txt'
        try:
            with tempfile.TemporaryDirectory(prefix='user-access-report-') as folder:
                report = Path(folder) / filename
                preview = []
                units_left = 3900  # Leave room for the heading within Telegram's limit.
                count = 0
                with report.open('w', encoding='utf-8') as output:
                    output.write(f'{title}\n')
                    async for user in self.bot.user_repo.iter_user_access_report(banned=banned):
                        count += 1
                        name = ' '.join(str(user.get('name') or 'Unknown').splitlines())
                        row = f"\n{user['_id']} | {name}\n"
                        if banned:
                            reason = ' '.join(str(user.get('ban_reason') or 'No reason provided').splitlines())
                            row += (f"Banned on {self._report_date(user.get('banned_at'))}\n"
                                    f"Reason: {reason}\nWarnings: {user.get('warning_count', 0)}\n")
                        else:
                            row += (f"Activated {self._report_date(user.get('premium_activation_date'))}\n"
                                    f"Expires {self._report_date(user.get('premium_expiry_date'))}\n")
                        output.write(row)
                        if units_left >= 0:
                            units_left -= len(row.encode('utf-16-le')) // 2
                            if units_left >= 0:
                                preview.append(row)
                heading = f'{title} ({count:,})'
                if units_left >= 0:
                    await message.reply_text(heading + '\n' + ''.join(preview), parse_mode=enums.ParseMode.DISABLED,
                                             protect_content=True)
                else:
                    await telegram_api.call_api(
                        message.reply_document, str(report), caption=heading,
                        parse_mode=enums.ParseMode.DISABLED, protect_content=True, chat_id=message.chat.id,
                    )
        except Exception as error:
            logger.warning('Could not deliver %s report (%s)', title.lower(), type(error).__name__)
            await message.reply_text('Could not load or send this report. Please try again.')

    @admin_only
    async def ban_command(self, client: Client, message: Message):
        """Ban a user"""
        # Parse command with quoted arguments
        try:
            parts = self._parse_quoted_command(message.text)
            if len(parts) < 2:
                await message.reply_text(
                    "<b>Usage:</b> <code>/ban &lt;user_id&gt; [reason]</code>\n"
                    "<b>Examples:</b>\n"
                    "• <code>/ban 123456789</code>\n"
                    "• <code>/ban 123456789 Spamming</code>\n"
                    "• <code>/ban 123456789 \"Spamming and hate speech\"</code>"
                )
                return

            target_user_id = int(parts[1])
            reason = " ".join(parts[2:]) if len(parts) > 2 else "No reason provided"

        except ValueError:
            await message.reply_text(ErrorMessageFormatter.format_invalid("user ID format"))
            return
        except Exception as e:
            await message.reply_text(ErrorMessageFormatter.format_error(f"Error parsing command: {str(e)}"))
            return

        # Ban the user
        channels = getattr(self.bot, 'premium_channel_service', None)
        try:
            async with channels.user_lock(target_user_id) if channels else nullcontext():
                success, msg, user_data = await self.bot.user_repo.ban_user(target_user_id, reason)
        except Exception as e:
            logger.error(f"Error occurred while banning user: {e}")
            await message.reply_text(ErrorMessageFormatter.format_error(USER_ACCESS_RETRY_MESSAGE))
            return

        await message.reply_text(msg)
        if channels and user_data and (success or user_data.status == UserStatus.BANNED):
            await self._reconcile_moderated_channels(message, channels, target_user_id)

        if success and user_data:
            await self.bot.cache_invalidator.invalidate_user_cache(target_user_id)
            reason = user_data.ban_reason or reason
            # Notify the banned user
            ban_notification = (
                ErrorMessageFormatter.format_access_denied("You have been banned from using this bot") + "\n"
                f"<b>Reason:</b> {html.escape(reason)}\n"
                f"<b>Date:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                "If you believe this is a mistake, please contact the bot administrator."
            )

            notification_sent = await self._notify_user(client, target_user_id, ban_notification)

            # Log to admin channel
            if self.bot.config.LOG_CHANNEL:
                try:
                    log_text = (
                        f"#UserBanned\n\n"
                        f"<b>User:</b> <code>{target_user_id}</code> ({html.escape(str(user_data.name))})\n"
                        f"<b>Reason:</b> {html.escape(reason)}\n"
                        f"<b>Admin:</b> {message.from_user.mention}\n"
                        f"<b>Notification:</b> {ErrorMessageFormatter.format_success('Sent', include_prefix=False) if notification_sent else ErrorMessageFormatter.format_failed('Failed', include_prefix=False)}\n"
                        f"<b>Date:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                    )
                    await telegram_api.call_api(
                        client.send_message,
                        self.bot.config.LOG_CHANNEL,
                        log_text,
                        chat_id=self.bot.config.LOG_CHANNEL
                    )
                except Exception as e:
                    logger.error(f"Failed to log ban action: {e}")

    @admin_only
    async def unban_command(self, client: Client, message: Message):
        """Unban a user"""
        if len(message.command) < 2:
            await message.reply_text("<b>Usage:</b> <code>/unban &lt;user_id&gt;</code>")
            return

        try:
            target_user_id = int(message.command[1])
        except ValueError:
            await message.reply_text(ErrorMessageFormatter.format_invalid("user ID format"))
            return

        # Unban the user
        channels = getattr(self.bot, 'premium_channel_service', None)
        try:
            async with channels.user_lock(target_user_id) if channels else nullcontext():
                success, msg, user_data = await self.bot.user_repo.unban_user(target_user_id)
        except Exception as e:
            logger.error(f"Error occurred while unbanning user: {e}")
            await message.reply_text(ErrorMessageFormatter.format_error(USER_ACCESS_RETRY_MESSAGE))
            return

        await message.reply_text(msg)
        if channels and user_data and (success or user_data.status != UserStatus.BANNED):
            await self._reconcile_moderated_channels(message, channels, target_user_id)

        if success and user_data:
            await self.bot.cache_invalidator.invalidate_user_cache(target_user_id)

            # Log to admin channel
            if self.bot.config.LOG_CHANNEL:
                try:
                    log_text = (
                        f"#UserUnbanned\n\n"
                        f"<b>User:</b> <code>{target_user_id}</code> ({html.escape(str(user_data.name))})\n"
                        f"<b>Admin:</b> {message.from_user.mention}\n"
                        f"<b>Date:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                    )
                    await telegram_api.call_api(
                        client.send_message,
                        self.bot.config.LOG_CHANNEL,
                        log_text,
                        chat_id=self.bot.config.LOG_CHANNEL
                    )
                except Exception as e:
                    logger.error(f"Failed to log unban action: {e}")

    async def _reconcile_moderated_channels(self, message, channels, user_id):
        try:
            pending = await channels.reconcile_user_access(user_id)
        except Exception as error:
            logger.warning('Premium channel updates for user %s will retry (%s)', user_id, type(error).__name__)
            await message.reply_text('The hourly job will retry the premium channel updates.')
            return
        if pending:
            await message.reply_text(f'The hourly job will retry access updates for {len(pending)} premium channel(s).')

    @admin_only
    async def add_premium_command(self, client: Client, message: Message):
        """Add premium status using the configured or an optional day duration."""
        if len(message.command) < 2 or len(message.command) > 3:
            await message.reply_text(
                "<b>Usage:</b> "
                "<code>/addpremium &lt;user_id&gt; [duration]</code>\n"
                "Example: <code>/addpremium 123456789 100d</code>",
                parse_mode=CaptionFormatter.get_parse_mode()
            )
            return

        try:
            target_user_id = int(message.command[1])
        except ValueError:
            await message.reply_text(ErrorMessageFormatter.format_invalid("user ID format"))
            return

        duration_days = int(self.bot.config.PREMIUM_DURATION_DAYS)
        has_override = len(message.command) == 3
        if has_override:
            duration_match = re.fullmatch(
                r'([1-9]\d*)d', str(message.command[2]).strip().lower()
            )
            if not duration_match:
                await message.reply_text(
                    ErrorMessageFormatter.format_invalid(
                        "premium duration; use a positive day value such as 100d"
                    )
                )
                return
            duration_days = int(duration_match.group(1))
            if duration_days > self.MAX_PREMIUM_OVERRIDE_DAYS:
                await message.reply_text(
                    ErrorMessageFormatter.format_invalid(
                        "premium duration; maximum override is 36500d"
                    )
                )
                return

        # Pass the effective value explicitly so storage, admin output, user
        # notification, and logging cannot drift from one another.
        channels = getattr(self.bot, 'premium_channel_service', None)
        async with channels.user_lock(target_user_id) if channels else nullcontext():
            success, msg, user_data = await self.bot.user_repo.update_premium_status(
                target_user_id, True, duration_days=duration_days
            )

        if success and user_data and user_data.premium_expiry_date:
            msg += (
                f"\n<b>Duration:</b> {duration_days} days"
                f"\n<b>Expires:</b> "
                f"{user_data.premium_expiry_date.strftime('%Y-%m-%d %H:%M:%S')} UTC"
            )
        await message.reply_text(msg)

        if success and user_data:
            await self.bot.cache_invalidator.invalidate_user_cache(target_user_id)
            # Notify the user
            premium_notification = (
                "🎉 <b>Congratulations! You have been upgraded to Premium!</b>\n\n"
                f"<b>Benefits:</b>\n"
                f"• Unlimited file downloads\n"
                f"• Priority support\n"
                f"• Advanced features\n"
                f"• Valid for {duration_days} days\n\n"
                f"<b>Activated on:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                "Enjoy your premium access! 🌟"
            )

            notification_sent = await self._notify_user(client, target_user_id, premium_notification)
            if channels:
                if notification_sent:
                    await self._send_premium_channel_invites(message, channels, target_user_id)
                else:
                    await message.reply_text(
                        'The bot could not DM this user. Ask them to start or unblock the bot, then repeat /addpremium.',
                        parse_mode=enums.ParseMode.DISABLED,
                    )

            # Log to admin channel
            if self.bot.config.LOG_CHANNEL:
                try:
                    log_text = (
                        f"#PremiumAdded\n\n"
                        f"<b>User:</b> <code>{target_user_id}</code> ({user_data.name})\n"
                        f"<b>Duration:</b> {duration_days} days\n"
                        f"<b>Admin:</b> {message.from_user.mention}\n"
                        f"<b>Notification:</b> {ErrorMessageFormatter.format_success('Sent', include_prefix=False) if notification_sent else ErrorMessageFormatter.format_failed('Failed', include_prefix=False)}\n"
                        f"<b>Date:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                    )
                    await telegram_api.call_api(
                        client.send_message,
                        self.bot.config.LOG_CHANNEL,
                        log_text,
                        chat_id=self.bot.config.LOG_CHANNEL
                    )
                except Exception as e:
                    logger.error(f"Failed to log premium addition: {e}")
        elif (channels and user_data and user_data.status != UserStatus.BANNED
              and is_premium_valid(user_data.is_premium, user_data.premium_expiry_date)):
            # Retrying an active grant can deliver missing links without changing its expiry.
            await self._send_premium_channel_invites(message, channels, target_user_id)

    async def _send_premium_channel_invites(self, message, channels, user_id):
        try:
            summary = await channels.send_invites(user_id)
        except Exception as error:
            logger.warning('Could not complete premium invites for user %s (%s)', user_id, type(error).__name__)
            summary = 'Premium channel delivery could not finish. Repeat /addpremium to retry the invites.'
        await message.reply_text(summary, parse_mode=enums.ParseMode.DISABLED)

    @admin_only
    async def remove_premium_command(self, client: Client, message: Message):
        """Remove premium status from user"""
        if len(message.command) < 2:
            await message.reply_text("<b>Usage:</b> <code>/removepremium &lt;user_id&gt;</code>", parse_mode=CaptionFormatter.get_parse_mode())
            return

        try:
            target_user_id = int(message.command[1])
        except ValueError:
            await message.reply_text(ErrorMessageFormatter.format_invalid("user ID format"))
            return

        # Remove premium status
        channels = getattr(self.bot, 'premium_channel_service', None)
        async with channels.user_lock(target_user_id) if channels else nullcontext():
            success, msg, user_data = await self.bot.user_repo.update_premium_status(target_user_id, False)

        await message.reply_text(msg)

        if success and user_data:
            await self.bot.cache_invalidator.invalidate_user_cache(target_user_id)
            if channels:
                try:
                    remaining = await channels.reconcile_user_access(target_user_id)
                    if remaining:
                        await message.reply_text(
                            f'Channel access cleanup is pending for {len(remaining)} channel(s). The hourly job will retry.',
                            parse_mode=enums.ParseMode.DISABLED,
                        )
                except Exception as error:
                    logger.warning('Premium channel cleanup for user %s will retry (%s)',
                                   target_user_id, type(error).__name__)
                    await message.reply_text('The hourly job will retry channel access cleanup.')
            # Notify the user
            premium_removal_notification = (
                "📋 <b>Your premium subscription has been removed</b>\n\n"
                f"<b>New Limits:</b>\n"
                f"• {self.bot.config.NON_PREMIUM_DAILY_LIMIT} files per day\n"
                f"• Standard support\n\n"
                f"<b>Date:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                "Thank you for using our premium service!"
            )

            notification_sent = await self._notify_user(client, target_user_id, premium_removal_notification)

            # Log to admin channel
            if self.bot.config.LOG_CHANNEL:
                try:
                    log_text = (
                        f"#PremiumRemoved\n\n"
                        f"<b>User:</b> <code>{target_user_id}</code> ({user_data.name})\n"
                        f"<b>Admin:</b> {message.from_user.mention}\n"
                        f"<b>Notification:</b> {ErrorMessageFormatter.format_success('Sent', include_prefix=False) if notification_sent else ErrorMessageFormatter.format_failed('Failed', include_prefix=False)}\n"
                        f"<b>Date:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                    )
                    await telegram_api.call_api(
                        client.send_message,
                        self.bot.config.LOG_CHANNEL,
                        log_text,
                        chat_id=self.bot.config.LOG_CHANNEL
                    )
                except Exception as e:
                    logger.error(f"Failed to log premium removal: {e}")

    @admin_only
    async def log_command(self, client: Client, message: Message):
        """Send log files to admin"""
        try:
            log_path = Path("logs/bot.txt")

            if not log_path.exists():
                await message.reply_text(ErrorMessageFormatter.format_not_found("Log file"))
                return

            # Check file size
            file_size = log_path.stat().st_size

            if file_size > 50 * 1024 * 1024:  # 50MB limit
                await message.reply_text(
                    ErrorMessageFormatter.format_error(f"Log file too large ({format_file_size(file_size)}). ") +
                    "Please check logs directly on the server."
                )
                return

            # Send log file
            await message.reply_document(
                document=str(log_path),
                caption=f"📄 Bot Log File\n📊 Size: {format_file_size(file_size)}",
                file_name=f"bot_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
            )

        except Exception as e:
            logger.error(f"Error sending log file: {e}")
            await message.reply_text(ErrorMessageFormatter.format_error(str(e)))

    @admin_only
    async def performance_command(self, client: Client, message: Message):
        """Get bot performance metrics"""
        try:
            # Get performance metrics
            metrics = await performance_monitor.get_metrics()

            # Format uptime
            uptime_seconds = metrics['uptime_seconds']
            days = int(uptime_seconds // 86400)
            hours = int((uptime_seconds % 86400) // 3600)
            minutes = int((uptime_seconds % 3600) // 60)
            seconds = int(uptime_seconds % 60)

            uptime_str = ""
            if days > 0:
                uptime_str += f"{days}d "
            if hours > 0:
                uptime_str += f"{hours}h "
            if minutes > 0:
                uptime_str += f"{minutes}m "
            uptime_str += f"{seconds}s"

            # Build response text
            text = (
                "🚀 <b>Bot Performance Metrics</b>\n\n"
                f"<b>Event Loop:</b> {metrics['event_loop']}\n"
                f"<b>Mode:</b> {metrics.get('optimization', 'Standard Mode')}\n"
            )

            if metrics['event_loop'] == 'uvloop':
                text += f"<b>Performance:</b> {metrics.get('expected_improvement', 'Optimized')}\n"
            else:
                text += f"<b>Note:</b> {metrics.get('recommendation', '')}\n"

            memory_mb = metrics.get(
                'process_memory_rss_mb', metrics.get('memory_mb', 0.0)
            )
            cpu_percent = metrics.get(
                'process_cpu_percent', metrics.get('cpu_percent', 0.0)
            )

            text += (
                f"\n📊 <b>System Resources:</b>\n"
                f"├ Memory: {memory_mb:.2f} MB\n"
                f"├ CPU: {cpu_percent:.1f}%\n"
                f"├ Threads: {metrics['num_threads']}\n"
                f"├ File Descriptors: {metrics['num_fds']}\n"
                f"└ Pending Tasks: {metrics['pending_tasks']}\n\n"
                f"⏱ <b>Uptime:</b> {uptime_str}"
            )

            # Add concurrency metrics
            concurrency_metrics = await semaphore_manager.get_metrics()
            if concurrency_metrics:
                text += "\n\n🔄 <b>Concurrency:</b>\n"
                for domain, stats in concurrency_metrics.items():
                    if stats['total_requests'] > 0:
                        text += (
                            f"├ <b>{domain}:</b> "
                            f"{stats['current_active']}/{stats['max_concurrent']} "
                            f"(peak: {stats['peak_concurrent']}, "
                            f"total: {stats['total_requests']:,})\n"
                        )

            await message.reply_text(text)

        except Exception as e:
            logger.error(f"Error getting performance metrics: {e}")
            await message.reply_text(ErrorMessageFormatter.format_error(f"Error getting performance metrics: {str(e)}"))

    @admin_only
    async def cache_stats_command(self, client: Client, message: Message):
        """Get cache statistics"""
        monitor = CacheMonitor(self.bot.cache)

        status_msg = await message.reply_text("📊 Analyzing cache...")

        try:
            stats = await monitor.get_cache_stats()

            if "error" in stats:
                await status_msg.edit_text(ErrorMessageFormatter.format_error(stats['error']))
                return

            text = (
                "📊 <b>Cache Statistics</b>\n\n"
                "<b>Memory Usage:</b>\n"
                f"├ Used: {stats['memory']['used_memory_human']}\n"
                f"├ RSS: {stats['memory']['used_memory_rss_human']}\n"
                f"├ Peak: {stats['memory']['used_memory_peak_human']}\n"
                f"└ Fragmentation: {stats['memory']['mem_fragmentation_ratio']}\n\n"

                "<b>Performance:</b>\n"
                f"├ Hit Rate: {stats['performance']['cache_hit_rate']}\n"
                f"├ Hits: {stats['performance']['keyspace_hits']:,}\n"
                f"├ Misses: {stats['performance']['keyspace_misses']:,}\n"
                f"└ Ops/sec: {stats['performance']['instantaneous_ops_per_sec']}\n\n"

                "<b>Keys by Type:</b>\n"
            )

            for pattern, count in stats['keys']['by_pattern'].items():
                text += f"├ {pattern}: {count:,}\n"

            text += f"\n<b>Total Keys:</b> {stats['keys']['total_keys']:,}"
            text += f"\n<b>Keys with TTL:</b> {stats['keys']['expires']:,}"

            # Add serialization stats if available
            if 'serialization' in stats and stats['serialization']:
                ser_stats = stats['serialization']
                text += "\n\n<b>Serialization:</b>\n"
                text += f"├ Total ops: {ser_stats.get('serializations', 0):,}\n"
                text += f"├ Compressions: {ser_stats.get('compressions', 0):,}\n"
                bytes_saved = ser_stats.get('bytes_saved', 0)
                if bytes_saved > 1024:
                    text += f"└ Bytes saved: {bytes_saved / 1024:.1f} KB\n"
                else:
                    text += f"└ Bytes saved: {bytes_saved} B\n"

            await status_msg.edit_text(text)

        except Exception as e:
            await status_msg.edit_text(ErrorMessageFormatter.format_error(str(e)))

    @admin_only
    async def cache_analyze_command(self, client: Client, message: Message):
        """Analyze cache usage patterns"""
        monitor = CacheMonitor(self.bot.cache)

        status_msg = await message.reply_text("🔍 Analyzing cache usage...")

        try:
            # Classify intentional aliases and identify stale alias keys.
            alias_groups = await monitor.find_duplicate_data()

            # Analyze usage
            analysis = await monitor.analyze_cache_usage()

            text = "🔍 <b>Cache Analysis</b>\n\n"

            if alias_groups:
                stale_count = sum(len(group['stale_cache_keys']) for group in alias_groups)
                text += f"<b>Media alias groups:</b> {len(alias_groups)}\n"
                text += f"<b>Safely removable stale aliases:</b> {stale_count}\n"
                for group in alias_groups[:5]:
                    text += (
                        f"├ File {str(group['file_id'])[:10]}...: "
                        f"{group['count']} known aliases, "
                        f"{len(group['stale_cache_keys'])} stale\n"
                    )
                if len(alias_groups) > 5:
                    text += f"└ ... and {len(alias_groups) - 5} more\n"
                text += "\n"

            if analysis['large_values']:
                text += f"<b>📦 Large Cache Values ({len(analysis['large_values'])}):</b>\n"
                for item in analysis['large_values'][:3]:
                    text += f"├ {item['key'][:30]}... - {item['size_human']}\n"
                text += "\n"

            if analysis['no_ttl']:
                text += f"<b>⏰ Keys without TTL: {len(analysis['no_ttl'])}</b>\n\n"

            text += "<b>📊 Key Size Distribution:</b>\n"
            for category, count in sorted(analysis['key_size_distribution'].items()):
                text += f"├ {category}: {count}\n"

            # Analyze serialization efficiency
            ser_analysis = await monitor.analyze_serialization_efficiency(sample_size=15)
            if ser_analysis.get('samples_analyzed', 0) > 0:
                text += "\n\n<b>📦 Serialization Efficiency:</b>\n"
                text += f"├ Samples analyzed: {ser_analysis['samples_analyzed']}\n"
                if ser_analysis.get('potential_savings'):
                    savings = ser_analysis['potential_savings']
                    text += f"├ Potential savings: {savings.get('human', 'N/A')} ({savings.get('percent', 0)}%)\n"
                if ser_analysis.get('recommendations'):
                    text += f"└ Tip: {ser_analysis['recommendations'][0]}\n"

            await status_msg.edit_text(text)

        except Exception as e:
            await status_msg.edit_text(ErrorMessageFormatter.format_error(str(e)))

    @admin_only
    async def cache_cleanup_command(self, client: Client, message: Message):
        """Clean up only media aliases proven stale."""
        if len(message.command) < 2 or message.command[1] != "confirm":
            await message.reply_text(
                ErrorMessageFormatter.format_warning("Cache Cleanup", title="Cache Cleanup") + "\n\n"
                "This removes only stale media alias keys. Valid file ID, unique ID, and reference aliases are preserved.\n"
                "Use <code>/cache_cleanup confirm</code> to proceed."
            )
            return

        monitor = CacheMonitor(self.bot.cache)
        status_msg = await message.reply_text("🧹 Cleaning up cache...")

        try:
            alias_groups = await monitor.find_duplicate_data()
            stale_keys = list(dict.fromkeys(
                key
                for group in alias_groups
                for key in group['stale_cache_keys']
            ))

            if not stale_keys:
                await status_msg.edit_text(
                    ErrorMessageFormatter.format_success("No stale media aliases found!")
                )
                return

            cleaned = 0
            for key in stale_keys:
                if await self.bot.cache.delete(key):
                    cleaned += 1

            await status_msg.edit_text(
                ErrorMessageFormatter.format_success("Cache Cleanup Complete", title="Cache Cleanup Complete") + "\n\n"
                f"Removed {cleaned} stale alias entries\n"
                "Preserved all recognized media identifier aliases"
            )

        except Exception as e:
            await status_msg.edit_text(ErrorMessageFormatter.format_error(str(e)))

    @staticmethod
    def _terminate_shell_process(process):
        try:
            if os.name == 'posix':
                os.killpg(process.pid, signal.SIGKILL)
            elif process.returncode is None:
                process.kill()
        except ProcessLookupError:
            pass

    @owner_only
    async def shell_command(self, client: Client, message: Message):
        """Execute shell commands via bot (Owner only)."""
        try:
            # Extract command from message
            command_parts = message.text.split(' ', 1)
            if len(command_parts) < 2:
                await message.reply_text(
                    "🐚 <b>Shell Command Usage:</b>\n\n" +
                    "<b>Syntax:</b> <code>/shell &lt;command&gt;</code>\n\n" +
                    "<b>Examples:</b>\n" +
                    "• <code>/shell pip install requests</code>\n" +
                    "• <code>/shell ls -la</code>\n" +
                    "• <code>/shell git status</code>\n" +
                    "• <code>/shell python --version</code>\n" +
                    "• <code>/shell df -h</code>\n\n" +
                    ErrorMessageFormatter.format_warning("This command has full system access. Use with extreme caution!", title="Security Warning") + "\n\n" +
                    "<b>Safe Commands:</b>\n" +
                    "• Package management: <code>pip install/uninstall</code>\n" +
                    "• File operations: <code>ls</code>, <code>cat</code>, <code>head</code>, <code>tail</code>\n" +
                    "• System info: <code>ps</code>, <code>df</code>, <code>free</code>, <code>uname</code>\n" +
                    "• Git operations: <code>git status</code>, <code>git log</code>\n\n" +
                    "<b>Dangerous Commands:</b>\n" +
                    ErrorMessageFormatter.format_error("Avoid: <code>rm -rf</code>, <code>chmod 777</code>, <code>sudo su</code>, etc.", include_prefix=False),
                    parse_mode=CaptionFormatter.get_parse_mode()
                )
                return
            
            command = command_parts[1].strip()
            command_html = html.escape(command)
            
            # Security warning for dangerous commands
            dangerous_patterns = [
                r'\brm\s+-rf\b', r'\brm\s+.*\*', r'\bchmod\s+777\b', 
                r'\bsudo\s+su\b', r'\bmkfs\b', r'\bformat\b',
                r'\bdd\s+if=', r'\bfdisk\b', r'\bcrontab\s+-r\b',
                r'>\s*/dev/', r'\bkill\s+-9.*1\b'
            ]
            
            is_dangerous = any(re.search(pattern, command, re.IGNORECASE) for pattern in dangerous_patterns)
            
            if is_dangerous:
                await message.reply_text(
                    ErrorMessageFormatter.format_warning("Potentially Dangerous Command Detected", title="Potentially Dangerous Command Detected") + "\n\n"
                    f"<b>Command:</b> <code>{command_html}</code>\n\n"
                    f"This command appears to be potentially destructive. "
                    f"Please review carefully before execution.\n\n"
                    f"Review and execute this command from your server terminal.",
                    parse_mode=CaptionFormatter.get_parse_mode()
                )
                return
            
            # Send initial status message
            status_msg = await message.reply_text(
                f"🐚 <b>Executing Shell Command</b>\n\n"
                f"<b>Command:</b> <code>{command_html}</code>\n"
                f"<b>Status:</b> Running...\n\n"
                f"⏳ Please wait for output...",
                parse_mode=CaptionFormatter.get_parse_mode()
            )
            
            logger.info(f"Shell command initiated by owner: {command}")
            start_time = datetime.now()
            
            # Execute command with timeout
            try:
                process = await asyncio.create_subprocess_shell(
                    command, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, cwd=os.getcwd(),
                    env=os.environ.copy(), start_new_session=os.name == 'posix',
                )
                communication = asyncio.create_task(process.communicate())
                try:
                    stdout, stderr = await asyncio.wait_for(
                        asyncio.shield(communication), timeout=self.SHELL_TIMEOUT_SECONDS)
                    return_code = process.returncode
                    execution_time = (datetime.now() - start_time).total_seconds()
                except asyncio.TimeoutError:
                    self._terminate_shell_process(process)
                    stdout, stderr = await communication
                    return_code = -1
                    execution_time = self.SHELL_TIMEOUT_SECONDS
                    stderr += b'\nCommand timed out; its process group was terminated.'
                except asyncio.CancelledError:
                    self._terminate_shell_process(process)
                    await asyncio.shield(communication)
                    raise
                stdout = stdout.decode('utf-8', errors='replace')
                stderr = stderr.decode('utf-8', errors='replace')

            except Exception as e:
                await status_msg.edit_text(
                    f"🐚 <b>Shell Command Failed</b>\n\n" +
                    f"<b>Command:</b> <code>{command_html}</code>\n" +
                    f"<b>Error:</b> {html.escape(str(e))}\n\n" +
                    ErrorMessageFormatter.format_failed("Execution failed before completion"),
                    parse_mode=CaptionFormatter.get_parse_mode()
                )
                logger.error(f"Shell command execution failed: {e}")
                return
            
            # Prepare output message
            execution_status = ErrorMessageFormatter.format_success("Success", include_prefix=False) if return_code == 0 else ErrorMessageFormatter.format_error(f"Failed (Exit Code: {return_code})", include_prefix=False)
            
            # Combine stdout and stderr
            output_parts = []
            if stdout.strip():
                output_parts.append(f"<b>📤 STDOUT:</b>\n<pre>\n{html.escape(stdout.strip())}\n</pre>")
            if stderr.strip():
                output_parts.append(f"<b>📥 STDERR:</b>\n<pre>\n{html.escape(stderr.strip())}\n</pre>")
            
            if not output_parts:
                output_text = "<i>(No output generated)</i>"
            else:
                output_text = "\n\n".join(output_parts)
            
            # Create result message
            result_message = f"""🐚 <b>Shell Command Executed</b>

<b>Command:</b> <code>{command_html}</code>
<b>Status:</b> {execution_status}
<b>Execution Time:</b> {execution_time:.2f}s
<b>Return Code:</b> {return_code}

{output_text}"""
            
            # Handle long outputs
            if len(result_message) > 4096:  # Telegram message limit
                # Send basic info first
                basic_info = f"""🐚 <b>Shell Command Executed</b>

<b>Command:</b> <code>{command_html}</code>
<b>Status:</b> {execution_status}
<b>Execution Time:</b> {execution_time:.2f}s
<b>Return Code:</b> {return_code}

{ErrorMessageFormatter.format_warning('Output too long - sending as file...', include_prefix=False)}"""
                
                await status_msg.edit_text(basic_info, parse_mode=CaptionFormatter.get_parse_mode())
                
                # Create output file
                full_output = f"Shell Command: {command}\n"
                full_output += f"Executed at: {start_time.strftime('%Y-%m-%d %H:%M:%S UTC')}\n"
                full_output += f"Return Code: {return_code}\n"
                full_output += f"Execution Time: {execution_time:.2f}s\n"
                full_output += "=" * 50 + "\n\n"
                
                if stdout.strip():
                    full_output += "STDOUT:\n" + stdout + "\n\n"
                if stderr.strip():
                    full_output += "STDERR:\n" + stderr + "\n"
                
                # Unique files avoid concurrent command collisions; cleanup
                # also runs when Telegram upload fails or is cancelled.
                output_path = None
                try:
                    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                            prefix='shell_output_', suffix='.txt', delete=False) as output:
                        output_path = output.name
                        output.write(full_output)
                    await message.reply_document(
                        output_path,
                        caption=f"📄 Shell command output\n<b>Command:</b> <code>{command_html}</code>",
                        parse_mode=CaptionFormatter.get_parse_mode(),
                    )
                finally:
                    if output_path is not None:
                        Path(output_path).unlink(missing_ok=True)
            else:
                # Send normal message
                await status_msg.edit_text(result_message, parse_mode=CaptionFormatter.get_parse_mode())
            
            logger.info(f"Shell command completed: {command} (exit code: {return_code}, time: {execution_time:.2f}s)")
            
        except Exception as e:
            logger.error(f"Error in shell command: {e}")
            try:
                await status_msg.edit_text(
                    f"🐚 <b>Shell Command Error</b>\n\n"
                    f"<b>Command:</b> <code>{command_html if 'command_html' in locals() else 'Unknown'}</code>\n"
                    f"<b>Error:</b> {html.escape(str(e))}\n\n"
                    f"{ErrorMessageFormatter.format_error('Unexpected error occurred')}",
                    parse_mode=CaptionFormatter.get_parse_mode()
                )
            except Exception as exc:
                logger.error(f"Failed to edit status message after shell command error: {exc}")
                await message.reply_text(
                    f"🐚 <b>Shell Command Error</b>\n\n"
                    f"<b>Error:</b> {html.escape(str(e))}\n\n"
                    f"{ErrorMessageFormatter.format_failed('to execute shell command')}",
                    parse_mode=CaptionFormatter.get_parse_mode()
                )
