"""Deliver premium channel invites and reconcile access when premium ends."""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from weakref import WeakValueDictionary

from pyrogram import enums
from pyrogram.errors import (
    ChatWriteForbidden,
    InputUserDeactivated,
    InviteHashExpired,
    InviteHashInvalid,
    PeerIdInvalid,
    UserIsBlocked,
    UserNotParticipant,
    YouBlockedUser,
)
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.utils.logger import get_logger
from core.utils.telegram_api import telegram_api
from core.utils.validators import normalize_expiry_date

logger = get_logger(__name__)
INVITE_PREFIX = 'premium-'
INVITE_LIFETIME = timedelta(hours=24)


class ChannelAccessError(ValueError):
    """An operator-facing error without Telegram invite URLs."""


class PremiumDMUnavailableError(Exception):
    """The bot could not reach the user in their private chat."""


async def _require_bot_rights(client, channel_id, *, invite=False, remove=False):
    try:
        member = await telegram_api.call_api(
            client.get_chat_member, channel_id, 'me', chat_id=channel_id,
        )
    except Exception as error:
        raise ChannelAccessError(f'Cannot verify bot permissions in channel {channel_id}.') from error
    if member.status == enums.ChatMemberStatus.OWNER:
        return
    if member.status != enums.ChatMemberStatus.ADMINISTRATOR:
        raise ChannelAccessError(f'Make the bot an administrator in channel {channel_id}.')
    privileges = getattr(member, 'privileges', None)
    if invite and not getattr(privileges, 'can_invite_users', False):
        raise ChannelAccessError(f'Grant the bot Invite Users permission in channel {channel_id}.')
    if remove and not getattr(privileges, 'can_restrict_members', False):
        raise ChannelAccessError(f'Grant the bot Ban Users permission in channel {channel_id}.')


async def inspect_premium_channel(client, channel_id):
    try:
        chat = await telegram_api.call_api(client.get_chat, channel_id, chat_id=channel_id)
    except Exception as error:
        raise ChannelAccessError(f'Cannot access channel {channel_id}. Add the bot as an administrator.') from error
    usernames = getattr(chat, 'usernames', None) or []
    public = any(username.active for username in usernames)
    if chat.username and all(username.username != chat.username for username in usernames):
        public = True
    if chat.type != enums.ChatType.CHANNEL or public:
        raise ChannelAccessError(f'Use a private broadcast channel for {channel_id}.')
    await _require_bot_rights(client, channel_id, invite=True, remove=True)
    return chat


def _active_expiry(state):
    if not state or state.get('is_premium') is not True:
        return None
    expiry = state.get('premium_expiry_date')
    if isinstance(expiry, str):
        try:
            expiry = datetime.fromisoformat(expiry)
        except ValueError:
            return None
    if isinstance(expiry, datetime):
        expiry = normalize_expiry_date(expiry)
        if expiry > datetime.now(UTC):
            return expiry
    return None


def _is_member(member):
    if member is None:
        return False
    if member.status == enums.ChatMemberStatus.RESTRICTED:
        return member.is_member is True
    return member.status in {
        enums.ChatMemberStatus.OWNER, enums.ChatMemberStatus.ADMINISTRATOR,
        enums.ChatMemberStatus.MEMBER,
    }


class PremiumChannelService:
    def __init__(self, client, repository, channel_ids):
        self.client = client
        self.repository = repository
        self.channel_ids = tuple(channel_ids)
        self._user_locks = WeakValueDictionary()

    def user_lock(self, user_id):
        # The admin commands use this same lock around entitlement mutations.
        lock = self._user_locks.get(user_id)
        if lock is None:
            lock = self._user_locks[user_id] = asyncio.Lock()
        return lock

    async def _get_member(self, channel_id, user_id):
        try:
            return await telegram_api.call_api(
                self.client.get_chat_member, channel_id, user_id, chat_id=channel_id,
            )
        except UserNotParticipant:
            return None

    async def _revoke_invite(self, user_id, channel_id, link):
        with suppress(InviteHashExpired, InviteHashInvalid):
            await telegram_api.call_api(
                self.client.revoke_chat_invite_link, channel_id, link, chat_id=channel_id,
            )
        await self.repository.forget_invite(user_id, channel_id, link)

    async def send_invites(self, user_id):
        """Return a status summary for the admin without exposing the links."""
        sent = already_joined = 0
        issues = []
        async with self.user_lock(user_id):
            for channel_id in self.channel_ids:
                state = await self.repository.get_state(user_id)
                expiry = _active_expiry(state)
                if expiry is None or state.get('status') == 'banned':
                    issues.append('The user must have active premium and be unbanned in the bot.')
                    break
                try:
                    chat = await inspect_premium_channel(self.client, channel_id)
                    member = await self._get_member(channel_id, user_id)
                    previous = state.get('premium_channel_invites', {}).get(str(channel_id))
                    if previous:
                        await self._revoke_invite(user_id, channel_id, previous)
                    if _is_member(member):
                        already_joined += 1
                        continue
                    if member and member.status == enums.ChatMemberStatus.BANNED:
                        raise ChannelAccessError(f'The user is banned in channel {channel_id}.')
                    now = datetime.now(UTC)
                    if expiry <= now:
                        raise ChannelAccessError('The premium grant expired before the invite could be sent.')
                    invite_expiry = min(expiry, now + INVITE_LIFETIME)
                    invite = await telegram_api.call_api(
                        self.client.create_chat_invite_link, channel_id,
                        name=f'{INVITE_PREFIX}{user_id}', member_limit=1,
                        expire_date=invite_expiry, chat_id=channel_id,
                    )
                    link = invite.invite_link
                    try:
                        if not await self.repository.save_invite(user_id, channel_id, link, state['premium_expiry_date']):
                            raise ChannelAccessError('Premium changed before the invite could be sent.')
                        await self._notify_invite(user_id, chat.title, link, invite_expiry)
                    except (Exception, asyncio.CancelledError):
                        try:
                            await self._revoke_invite(user_id, channel_id, link)
                        except Exception as error:
                            logger.warning('Premium invite rollback failed for user %s, channel %s (%s)',
                                           user_id, channel_id, type(error).__name__)
                        raise
                    sent += 1
                except ChannelAccessError as error:
                    issues.append(str(error))
                except PremiumDMUnavailableError:
                    issues.append('The bot could not DM the user. Ask them to start or unblock the bot.')
                    break
                except Exception as error:
                    issues.append(f'Channel {channel_id} failed ({type(error).__name__}).')
                    logger.warning('Premium invite failed for user %s, channel %s (%s)',
                                   user_id, channel_id, type(error).__name__)
        summary = f'Premium channels: {sent} invite(s) sent, {already_joined} already joined.'
        if issues:
            summary += '\n' + '\n'.join(issues[:8])
            if len(issues) > 8:
                summary += f'\n{len(issues) - 8} additional channel errors.'
            summary += '\nRepeat /addpremium to retry after resolving the errors.'
        return summary

    async def _notify_invite(self, user_id, channel_title, link, invite_expiry):
        try:
            await telegram_api.call_api(
                self.client.send_message, user_id,
                'Your premium channel invite is ready. Only one person can join with this link. '
                'It expires after 24 hours or when your premium ends, whichever comes first.\n\n'
                f'Expires {invite_expiry.astimezone(UTC):%Y-%m-%d %H:%M UTC}.',
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                    f'Join {channel_title or "premium channel"}'[:64], url=link,
                )]]), protect_content=True, chat_id=user_id,
            )
        except (ChatWriteForbidden, InputUserDeactivated, PeerIdInvalid, UserIsBlocked, YouBlockedUser) as error:
            raise PremiumDMUnavailableError from error

    async def _kick_if_member(self, channel_id, user_id):
        await _require_bot_rights(self.client, channel_id, remove=True)
        member = await self._get_member(channel_id, user_id)
        if not _is_member(member):
            return
        if member.status in {enums.ChatMemberStatus.OWNER, enums.ChatMemberStatus.ADMINISTRATOR}:
            raise ChannelAccessError(f'A channel owner must handle member {user_id} in channel {channel_id}.')

        # Refresh the temporary ban deadline on each API attempt. If unban is
        # interrupted by shutdown or lost permissions, Telegram lifts it itself.
        async def ban_chat_member():
            return await self.client.ban_chat_member(
                channel_id, user_id, until_date=datetime.now(UTC) + timedelta(minutes=5),
            )

        try:
            if not await telegram_api.call_api(ban_chat_member, chat_id=channel_id):
                raise ChannelAccessError(f'Telegram did not remove user {user_id} from channel {channel_id}.')
        except UserNotParticipant:
            return
        if not await telegram_api.call_api(self.client.unban_chat_member, channel_id, user_id, chat_id=channel_id):
            raise ChannelAccessError(f'Telegram did not lift the temporary ban in channel {channel_id}.')

    async def _ban_if_member(self, channel_id, user_id):
        await _require_bot_rights(self.client, channel_id, remove=True)
        member = await self._get_member(channel_id, user_id)
        if not _is_member(member):
            return
        if member.status in {enums.ChatMemberStatus.OWNER, enums.ChatMemberStatus.ADMINISTRATOR}:
            raise ChannelAccessError(f'A channel owner must handle member {user_id} in channel {channel_id}.')
        # Persist ownership before calling Telegram so an interrupted response
        # still leaves enough information to lift the ban on /unban.
        if not await self.repository.remember_ban(user_id, channel_id):
            return
        if not await telegram_api.call_api(
            self.client.ban_chat_member, channel_id, user_id, chat_id=channel_id,
        ):
            raise ChannelAccessError(f'Telegram did not ban user {user_id} in channel {channel_id}.')

    async def _lift_managed_ban(self, channel_id, user_id):
        await _require_bot_rights(self.client, channel_id, remove=True)
        member = await self._get_member(channel_id, user_id)
        if member and member.status == enums.ChatMemberStatus.BANNED:
            moderator = getattr(member, 'restricted_by', None)
            if moderator is None:
                raise ChannelAccessError(f'Cannot verify who banned user {user_id} in channel {channel_id}.')
            if moderator.id == self.client.bot_id and not await telegram_api.call_api(
                self.client.unban_chat_member, channel_id, user_id, chat_id=channel_id,
            ):
                raise ChannelAccessError(f'Telegram did not unban user {user_id} in channel {channel_id}.')
        await self.repository.forget_ban(user_id, channel_id)

    async def reconcile_user_access(self, user_id):
        """Apply the current entitlement and leave unfinished channel work queued."""
        async with self.user_lock(user_id):
            state = await self.repository.get_state(user_id)
            if not state:
                return []
            return await self._reconcile_locked(user_id, state)

    async def _reconcile_locked(self, user_id, state):
        cleanup = state.get('premium_channel_cleanup')
        banned = state.get('status') == 'banned'
        pending = cleanup['channels'] if cleanup and (banned or not state.get('is_premium')) else []
        lift_bans = [] if banned else state.get('premium_channel_bans', [])
        configured_pending = [channel_id for channel_id in pending if channel_id in self.channel_ids]
        channels = dict.fromkeys(configured_pending + lift_bans)
        pending_set = set(pending)
        lift_set = set(lift_bans)
        remaining = []
        for channel_id in channels:
            link = state.get('premium_channel_invites', {}).get(str(channel_id))
            failed = False
            if link and channel_id in pending_set:
                try:
                    await self._revoke_invite(user_id, channel_id, link)
                except Exception as error:
                    failed = True
                    logger.warning('Premium invite revocation pending for user %s in channel %s (%s)',
                                   user_id, channel_id, type(error).__name__)
            try:
                if banned:
                    await self._ban_if_member(channel_id, user_id)
                elif channel_id in pending_set and channel_id in self.channel_ids:
                    await self._kick_if_member(channel_id, user_id)
                if channel_id in lift_set:
                    await self._lift_managed_ban(channel_id, user_id)
            except Exception as error:
                failed = True
                logger.warning('Premium channel access update pending for user %s in channel %s (%s)',
                               user_id, channel_id, str(error) if isinstance(error, ChannelAccessError) else type(error).__name__)
            if failed:
                remaining.append(channel_id)
        if pending:
            await self.repository.finish_cleanup(
                user_id, cleanup['id'], [channel_id for channel_id in remaining if channel_id in pending_set],
            )
        return remaining

    async def retry_pending_access(self):
        async for user_id in self.repository.pending_user_ids():
            try:
                await self.reconcile_user_access(user_id)
            except Exception as error:
                logger.warning('Could not reconcile premium channels for user %s (%s)', user_id, type(error).__name__)

    async def on_chat_member_update(self, client, update):
        channel_id = update.chat.id
        invite = update.invite_link
        if channel_id not in self.channel_ids or not invite or not _is_member(update.new_chat_member):
            return
        name = invite.name or ''
        owner = name.removeprefix(INVITE_PREFIX)
        if not name.startswith(INVITE_PREFIX) or not owner.isascii() or not owner.isdecimal():
            return
        if not invite.creator or invite.creator.id != client.bot_id:
            return
        user_id = update.new_chat_member.user.id
        owner_id = int(owner)
        async with self.user_lock(user_id):
            try:
                await self._revoke_invite(owner_id, channel_id, invite.invite_link)
            except Exception as error:
                logger.warning('Could not revoke used premium invite in channel %s (%s)',
                               channel_id, type(error).__name__)
            try:
                state = await self.repository.get_state(user_id)
                if state and state.get('status') == 'banned':
                    await self.repository.queue_banned_join(user_id, channel_id)
                    current = await self.repository.get_state(user_id)
                    if current:
                        await self._reconcile_locked(user_id, current)
                elif user_id != owner_id or not _active_expiry(state):
                    await self._kick_if_member(channel_id, user_id)
            except Exception as error:
                logger.warning('Could not verify premium join for user %s in channel %s (%s)',
                               user_id, channel_id, type(error).__name__)
