import random
import html
import re
import uuid
from contextlib import nullcontext
from datetime import datetime
from typing import Optional, List

from pyrogram import Client, filters
from pyrogram.types import Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from pyrogram.errors import UserIsBlocked, InputUserDeactivated, PeerIdInvalid

from core.cache.config import CacheKeyGenerator, CacheTTLConfig
from core.database.errors import SEARCH_RETRY_MESSAGE
from core.services.search_results import SearchResultsService
from core.utils.button_builder import ButtonBuilder
from core.utils.error_formatter import ErrorMessageFormatter
from core.utils.file_emoji import get_file_emoji
from core.utils.helpers import format_file_size
from core.utils.logger import get_logger
from handlers.decorators import check_ban
from core.utils.pagination import PaginationBuilder
from core.utils.telegram_api import telegram_api
from core.utils.validators import validate_callback_data
from handlers.base import BaseHandler

logger = get_logger(__name__)


def _request_keyword_html(keyword: str) -> str:
    """Keep untrusted request text literal and leave room for the admin card."""
    return html.escape(keyword[:500]) + ('…' if len(keyword) > 500 else '')


class RequestHandler(BaseHandler):
    """Handler for #request feature in support group"""

    def __init__(self, bot):
        super().__init__(bot)
        self.background_tasks: List = []  # Track any background tasks
        
        # Initialize search results service
        self.search_results_service = SearchResultsService(
            cache_manager=bot.cache,
            config=bot.config,
            recommendation_service=getattr(bot, 'recommendation_service', None),
            media_repo=bot.media_repo,
            task_manager=getattr(bot, 'handler_manager', None),
        )
        
        self.register_handlers()

    def register_handlers(self) -> None:
        """Register request handlers"""
        if not self.bot.config.SUPPORT_GROUP_ID:
            logger.info("Support group not configured, skipping request handler")
            return

        # Handle #request messages in support group
        self._register_message_handlers([
            (self.handle_request_message,
             filters.chat(self.bot.config.SUPPORT_GROUP_ID) & filters.text & filters.regex(r"(?i)^#request\s+"))
        ])

        # Handle request action callbacks
        self._register_callback_handlers([
            (self.handle_request_callback, filters.regex(r"^req_action#"))
        ])

        logger.info(f"RequestHandler registered {len(self._handlers)} handlers")

    # cleanup() method is inherited from BaseHandler, with background_tasks cleanup added
    async def cleanup(self) -> None:
        """Clean up handler resources including background tasks"""
        await self.search_results_service.tasks.close()
        # Cancel any background tasks specific to this handler
        for task in self.background_tasks:
            if not task.done():
                task.cancel()

        if self.background_tasks:
            import asyncio
            await asyncio.gather(*self.background_tasks, return_exceptions=True)

        self.background_tasks.clear()

        # Call parent cleanup
        await super().cleanup()

    # _create_auto_delete_task, _schedule_auto_delete, and _auto_delete_message
    # are all inherited from BaseHandler

    @check_ban()
    async def handle_request_message(self, client: Client, message: Message):
        """Handle #request messages in support group"""
        if not message.text or not message.from_user:
            return

        if self._shutdown.is_set():
            logger.debug("Ignoring request message during shutdown")
            return

        # Extract keyword after #request
        match = re.match(r"^#request\s+(.+)", message.text, re.IGNORECASE)
        if not match:
            return

        keyword = match.group(1).strip()
        user_id = message.from_user.id

        feature_service = getattr(self.bot, 'feature_service', None)
        if (
            feature_service
            and feature_service.enabled('FEATURE_REQUEST_TRACKING')
        ):
            try:
                existing = await self.bot.feature_repo.get_content_request(user_id, message.id)
                if existing:
                    return await message.reply_text(
                        "📮 This request has already been recorded. Use /myrequests to check it."
                    )
                pending = await self.bot.feature_repo.find_pending_content_request(
                    user_id, keyword
                )
                if pending:
                    return await message.reply_text(
                        "📮 You already have a pending request for "
                        f"<code>{html.escape(pending['query'])}</code>. "
                        "Use /myrequests to check it."
                    )
            except Exception as e:
                logger.warning(f"Could not check duplicate tracked requests: {e}")

        # Check request limits
        is_allowed, limit_message, should_ban, should_log_warning = await self.bot.user_repo.track_request(user_id,message.from_user.first_name)

        if should_ban:
            # Auto-ban the user
            channels = getattr(self.bot, 'premium_channel_service', None)
            async with channels.user_lock(user_id) if channels else nullcontext():
                success, banned_user = await self.bot.user_repo.auto_ban_for_request_abuse(user_id)

            if success:
                if channels:
                    try:
                        await channels.reconcile_user_access(user_id)
                    except Exception as error:
                        logger.warning('Premium channel updates for auto-banned user %s will retry (%s)',
                                       user_id, type(error).__name__)
                # Notify user about ban
                ban_msg = (
                    ErrorMessageFormatter.format_access_denied("You have been banned from using this bot") + "\n"
                    f"<b>Reason:</b> Over request warning limit\n"
                    f"<b>Date:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                    "You exceeded the maximum number of request warnings.\n"
                    "Please contact the bot administrator to appeal."
                )

                await message.reply_text(ban_msg)

                # Try to send PM notification
                try:
                    await telegram_api.call_api(
                        client.send_message,
                        user_id,
                        ban_msg,
                        chat_id=user_id
                    )
                except Exception as e:
                    logger.error(f"error sending ban_msg in request handler: {e}")
                    pass

                # Log to admin channel
                if self.bot.config.LOG_CHANNEL:
                    log_text = (
                        f"#AutoBan #RequestAbuse\n"
                        f"<b>User:</b> <code>{user_id}</code> ({html.escape(banned_user.name) if banned_user else 'Unknown'})\n"
                        f"<b>Reason:</b> Over request warning limit\n"
                        f"<b>Total Requests:</b> {banned_user.total_requests if banned_user else 'N/A'}\n"
                        f"<b>Warnings:</b> {banned_user.warning_count if banned_user else 'N/A'}\n"
                        f"<b>Date:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                    )
                    await telegram_api.call_api(
                        client.send_message,
                        self.bot.config.LOG_CHANNEL,
                        log_text,
                        chat_id=self.bot.config.LOG_CHANNEL
                    )
                return

        if not is_allowed:
            # Send message to user
            await message.reply_text(limit_message)

            # Only log warning to admin channel for actual abuse (not premium denial)
            if should_log_warning and self.bot.config.LOG_CHANNEL:
                user = message.from_user
                warning_text = (
                    f"#RequestWarning\n"
                    f"👤 <b>User:</b> {user.mention} [<code>{user_id}</code>]\n"
                    f"📝 <b>Username:</b> @{user.username if user.username else 'N/A'}\n"
                    f"🔍 <b>Keyword:</b> <code>{_request_keyword_html(keyword)}</code>\n"
                    f"⚠️ <b>Message:</b> {limit_message}\n"
                    f"📅 <b>Date:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                )
                await telegram_api.call_api(
                    client.send_message,
                    self.bot.config.LOG_CHANNEL,
                    warning_text,
                    chat_id=self.bot.config.LOG_CHANNEL
                )
            return

        # Normal request processing continues here
        search_results = await self._search_for_request(client, message, keyword, user_id)

        if search_results is None:
            return

        if search_results:
            logger.debug(f"Search results found for request: {keyword}")
        else:
            tracked_request = None
            if (
                feature_service
                and feature_service.enabled('FEATURE_REQUEST_TRACKING')
            ):
                try:
                    tracked_request, created = await self.bot.feature_repo.create_content_request(
                        user_id, message.id, keyword
                    )
                    if not created:
                        return await message.reply_text(
                            "📮 You already have a pending request for "
                            f"<code>{html.escape(tracked_request['query'])}</code>. "
                            "Use /myrequests to check it."
                        )
                except Exception as e:
                    # Tracking is additive and must not block the established request flow.
                    logger.warning(f"Could not persist request tracking data: {e}")

            # No results, forward to admins if possible
            forwarded = await self._forward_request_to_admins(client, message, keyword)
            if forwarded:
                await message.reply_text(
                    ErrorMessageFormatter.format_info("Your request has been noted.", title="Request Noted") + f" {limit_message}\n"
                    "Admins will process it as soon as possible."
                )
            else:
                if tracked_request:
                    try:
                        await self.bot.feature_repo.update_content_request(
                            user_id, message.id, 'forward_failed', 0
                        )
                    except Exception as e:
                        logger.warning(f"Could not update tracked request after forward failure: {e}")
                        pass
                await message.reply_text(
                    ErrorMessageFormatter.format_error(
                        "Your request could not be forwarded to admins right now. Please try again later."
                    ) + f" {limit_message}"
                )

    async def _search_for_request(self, client: Client, message: Message, keyword: str, user_id: int) -> Optional[bool]:
        """Search for files matching the request"""
        try:
            # Don't search if shutting down
            if self._shutdown.is_set():
                return None

            # Search for files
            page_size = self.bot.config.MAX_BTN_SIZE
            files, next_offset, total, has_access, access_reason = await self.bot.file_service.search_files_with_access_check(
                user_id=user_id,
                query=keyword,
                chat_id=user_id,
                offset=0,
                limit=page_size
            )

            if not has_access:
                await message.reply_text(html.escape(access_reason or SEARCH_RETRY_MESSAGE))
                return None

            if files:
                # Send search results using centralized service
                search_sent = await self.search_results_service.send_results(
                    client=client,
                    message=message,
                    files=files,
                    query=keyword,
                    total=total,
                    page_size=page_size,
                    user_id=user_id,
                    is_private=False,
                    auto_delete_callback=lambda msg, delay: self._create_auto_delete_task(
                        self._auto_delete_message(msg, delay)
                    ),
                    shutdown_check=lambda: self._shutdown.is_set()
                )
                if search_sent:
                    return search_sent
                else:
                    await message.reply_text(SEARCH_RETRY_MESSAGE)
                    return None
            return False
        except Exception as e:
            logger.error(f"Error searching for request: {e}")
            await message.reply_text(SEARCH_RETRY_MESSAGE)
            return None


    async def _forward_request_to_admins(self, client: Client, message: Message, keyword: str):
        """Forward request to admin channel"""
        if self._shutdown.is_set():
            return False
        user = message.from_user

        # Build request info
        request_text = (
            f"📮 <b>New Content Request</b>\n"
            f"👤 <b>User:</b> {user.mention} [<code>{user.id}</code>]\n"
            f"📝 <b>Username:</b> @{user.username if user.username else 'N/A'}\n"
            f"📅 <b>Date:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"🔍 <b>Keyword:</b> <code>{_request_keyword_html(keyword)}</code>\n"
        )

        # Build buttons
        message_link = f"https://t.me/c/{str(self.bot.config.SUPPORT_GROUP_ID)[4:]}/{message.id}"

        buttons = [
            [ButtonBuilder.action_button("📩 View Message", url=message_link)],
            [
                ButtonBuilder.action_button("❌ Unavailable", callback_data=f"req_action#unavail#{user.id}#{message.id}"),
                ButtonBuilder.action_button("✅ Already Available", callback_data=f"req_action#avail#{user.id}#{message.id}")
            ],
            [
                ButtonBuilder.action_button("📤 Upload Complete", callback_data=f"req_action#done#{user.id}#{message.id}"),
                ButtonBuilder.action_button("🚫 Reject Request", callback_data=f"req_action#reject#{user.id}#{message.id}")
            ]
        ]

        # Send to REQ_CHANNEL or LOG_CHANNEL
        target_channel = self.bot.config.REQ_CHANNEL or self.bot.config.LOG_CHANNEL
        if not target_channel:
            logger.warning("Cannot forward request: neither REQ_CHANNEL nor LOG_CHANNEL is configured")
            return False

        try:
            # telegram_api.call_api already uses semaphore_manager internally
            await telegram_api.call_api(
                client.send_message,
                target_channel,
                request_text,
                reply_markup=InlineKeyboardMarkup(buttons),
                chat_id=target_channel
            )
            return True
        except Exception as e:
            logger.error(f"Failed to forward request: {e}")
            return False

    async def handle_request_callback(self, client: Client, query: CallbackQuery):
        """Handle request action callbacks"""
        if self._shutdown.is_set():
            await query.answer(ErrorMessageFormatter.format_warning("Bot is shutting down", plain_text=True), show_alert=True)
            return

        if not query.from_user or query.from_user.id not in self.bot.config.ADMINS:
            await query.answer(
                ErrorMessageFormatter.format_warning("Only bot admins can manage requests.", plain_text=True),
                show_alert=True
            )
            return

        # Validate callback data using validator
        is_valid, data = validate_callback_data(query, expected_parts=4)
        if not is_valid or len(data) != 4 or data[0] != 'req_action':
            return await query.answer(ErrorMessageFormatter.format_invalid("data", plain_text=True), show_alert=True)

        _, action, user_id, msg_id = data
        try:
            user_id = int(user_id)
            msg_id = int(msg_id)
            if not (0 < user_id <= 9223372036854775807 and 0 < msg_id <= 2147483647):
                raise ValueError('Request identifiers out of range')
        except (ValueError, TypeError):
            return await query.answer(
                ErrorMessageFormatter.format_invalid("request identifiers", plain_text=True),
                show_alert=True
            )

        # Map actions to messages
        action_messages = {
            'unavail': ErrorMessageFormatter.format_error("Your requested content is currently unavailable."),
            'avail': ErrorMessageFormatter.format_success("Your requested content is already available! Please search for it."),
            'done': ErrorMessageFormatter.format_success("Your requested content has been uploaded! You can now search for it.", title="Upload Complete"),
            'reject': ErrorMessageFormatter.format_access_denied("Your request has been rejected by admins.")
        }

        if action not in action_messages:
            return await query.answer("Invalid request action.", show_alert=True)

        response_msg = action_messages[action]
        status_map = {
            'unavail': 'unavailable',
            'avail': 'available',
            'done': 'completed',
            'reject': 'rejected',
        }
        target_status = status_map[action]

        # Existing tracked cards retain their guard even if new tracking is off.
        tracking_repository = getattr(self.bot, 'feature_repo', None)
        transition_claimed = False
        if tracking_repository is not None:
            try:
                tracked_request = await self.bot.feature_repo.get_content_request(
                    user_id, msg_id
                )
                if tracked_request:
                    transition_claimed = await self.bot.feature_repo.claim_content_request_transition(
                        user_id, msg_id, target_status, query.from_user.id
                    )
                    if not transition_claimed:
                        return await query.answer(
                            "This request has already been handled or an update is in progress.", show_alert=True
                        )
            except Exception as e:
                # Sending without the claim could duplicate an in-flight update.
                logger.warning(f"Could not claim tracked request transition: {e}")
                return await query.answer(
                    "Request tracking is temporarily unavailable. Please try again.",
                    show_alert=True
                )

        # Try to send PM first
        notification_sent = False
        try:
            await telegram_api.call_api(
                client.send_message,
                user_id,
                response_msg,
                chat_id=user_id
            )
            notification_sent = True
        except (UserIsBlocked, InputUserDeactivated, PeerIdInvalid):
            pass
        except Exception as e:
            logger.error(f"Failed to send PM: {e}")

        # If PM failed and we have support group, try there
        if not notification_sent and self.bot.config.SUPPORT_GROUP_ID:
            try:
                user = await telegram_api.call_api(
                    client.get_users,
                    user_id
                )
                mention_msg = (
                    f"{user.mention}, due to bot being blocked, here's your request update:\n"
                    f"{response_msg}"
                )

                await telegram_api.call_api(
                    client.send_message,
                    self.bot.config.SUPPORT_GROUP_ID,
                    mention_msg,
                    reply_to_message_id=msg_id,
                    chat_id=self.bot.config.SUPPORT_GROUP_ID
                )
                notification_sent = True
            except Exception as e:
                logger.error(f"Failed to send to group: {e}")

        if not notification_sent:
            if transition_claimed:
                try:
                    await self.bot.feature_repo.rollback_content_request_transition(
                        user_id, msg_id, target_status
                    )
                except Exception as e:
                    logger.warning(f"Could not roll back request transition: {e}")
            await query.answer(
                ErrorMessageFormatter.format_error(
                    "Failed to notify the requester. The action was not marked as complete.",
                    plain_text=True
                ),
                show_alert=True
            )
            return

        if transition_claimed:
            try:
                finished = await self.bot.feature_repo.finish_content_request_transition(
                    user_id, msg_id, target_status
                )
            except Exception as e:
                logger.warning(f"Could not finish tracked request transition: {e}")
                finished = False
            if not finished:
                return await query.answer(
                    "Requester notified, but tracking could not be finalized. "
                    "Check the request before retrying.",
                    show_alert=True
                )

        # Update admin message
        await query.message.edit_reply_markup(None)
        await query.message.edit_text(
            html.escape(str(query.message.text or '')) + "\n" + ErrorMessageFormatter.format_success(f"Action Taken: {action.title()}", include_prefix=False)
        )

        await query.answer(
            ErrorMessageFormatter.format_success(
                f"User notified: {action.title()}",
                plain_text=True
            )
        )


