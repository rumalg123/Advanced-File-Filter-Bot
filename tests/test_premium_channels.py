from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ban_support import Cache
from favorites_recent_support import storage as storage
from pyrogram import enums
from pyrogram.errors import UserIsBlocked, UserNotParticipant

from core.services.bot_settings import BotSettingsService
from core.services.premium_channels import PremiumChannelService
from handlers.commands_handlers.admin import AdminCommandHandler
from repositories.premium_channels import PremiumChannelRepository
from repositories.user import UserRepository, UserStatus

CHANNEL_A, CHANNEL_B, CHANNEL_C = -1001234567890, -1002234567890, -1003234567890
USER = 42
BOT = 123
LINK = 'https://t.me/+test-invite'


def setup_channels(status=None, channel_ids=(CHANNEL_A, CHANNEL_B, CHANNEL_C)):
    status = status or {}

    async def get_chat_member(channel_id, user_id):
        if user_id == 'me':
            return SimpleNamespace(status=enums.ChatMemberStatus.ADMINISTRATOR, privileges=SimpleNamespace(
                can_invite_users=True, can_restrict_members=channel_id != CHANNEL_B,
            ))
        if channel_id not in status:
            raise UserNotParticipant()
        return SimpleNamespace(status=status[channel_id], user=SimpleNamespace(id=user_id))

    client = SimpleNamespace(
        bot_id=BOT,
        get_chat=AsyncMock(return_value=SimpleNamespace(type=enums.ChatType.CHANNEL, username=None, title='QA')),
        get_chat_member=AsyncMock(side_effect=get_chat_member),
        create_chat_invite_link=AsyncMock(return_value=SimpleNamespace(invite_link=LINK)),
        revoke_chat_invite_link=AsyncMock(), send_message=AsyncMock(),
        ban_chat_member=AsyncMock(return_value=True), unban_chat_member=AsyncMock(return_value=True),
    )
    repo = SimpleNamespace(get_state=AsyncMock(), save_invite=AsyncMock(return_value=True),
                           forget_invite=AsyncMock(), finish_cleanup=AsyncMock(),
                           remember_ban=AsyncMock(return_value=True), forget_ban=AsyncMock())
    return client, repo, PremiumChannelService(client, repo, channel_ids)


async def test_premium_channel_settings_validate_privacy_permissions_and_toggle():
    client, _, _ = setup_channels()
    repo = SimpleNamespace(set_setting=AsyncMock(return_value=True), get_setting=AsyncMock(return_value=None))
    settings = BotSettingsService(repo, None, telegram_client=client)
    with pytest.raises(ValueError, match='beginning with -100'):
        await settings.update_setting('PREMIUM_CHANNELS', f'{CHANNEL_A} {CHANNEL_C}')
    with pytest.raises(ValueError, match='Ban Users'):
        await settings.update_setting('PREMIUM_CHANNELS', f'{CHANNEL_A}, {CHANNEL_B}')
    with pytest.raises(ValueError, match='at least one'):
        await settings.update_setting('PREMIUM_CHANNEL_ACCESS', True)
    repo.set_setting.assert_not_awaited()

    assert await settings.update_setting('PREMIUM_CHANNELS', f'{CHANNEL_A}, {CHANNEL_C}, {CHANNEL_A}')
    assert repo.set_setting.await_args.kwargs['value'] == [CHANNEL_A, CHANNEL_C]
    repo.get_setting.return_value = SimpleNamespace(value=[CHANNEL_A, CHANNEL_C])
    assert await settings.update_setting('PREMIUM_CHANNEL_ACCESS', True)
    assert repo.set_setting.await_args.kwargs['value'] is True


async def test_grant_sends_private_limited_invites_and_skips_unavailable_channel():
    client, repo, service = setup_channels()
    expiry = datetime.now(UTC) + timedelta(hours=2)
    repo.get_state.return_value = {'is_premium': True, 'premium_expiry_date': expiry.isoformat()}
    summary = await service.send_invites(USER)
    assert '2 invite(s) sent' in summary and 'Ban Users' in summary
    assert LINK not in summary
    assert [call.args[0] for call in client.create_chat_invite_link.await_args_list] == [CHANNEL_A, CHANNEL_C]
    for call in client.create_chat_invite_link.await_args_list:
        assert call.kwargs['member_limit'] == 1
        assert call.kwargs['expire_date'] == expiry
    for call in client.send_message.await_args_list:
        assert call.args[0] == USER
        assert 'Only one person can join' in call.args[1] and '24 hours' in call.args[1]
        assert f'{expiry:%Y-%m-%d %H:%M UTC}' in call.args[1]
        assert call.kwargs['protect_content']
        assert call.kwargs['reply_markup'].inline_keyboard[0][0].url == LINK


@pytest.mark.parametrize('new_grant', [True, False])
async def test_addpremium_delivers_links_on_grant_or_active_retry(new_grant):
    client, repo, service = setup_channels(channel_ids=[CHANNEL_A])
    expiry = datetime.now(UTC) + timedelta(days=7)
    user = SimpleNamespace(is_premium=True, premium_expiry_date=expiry, status=UserStatus.ACTIVE)
    repo.get_state.return_value = {'is_premium': True, 'premium_expiry_date': expiry}
    handler = object.__new__(AdminCommandHandler)
    handler.bot = SimpleNamespace(
        config=SimpleNamespace(ADMINS=[1], PREMIUM_DURATION_DAYS=7, LOG_CHANNEL=0),
        premium_channel_service=service,
        user_repo=SimpleNamespace(update_premium_status=AsyncMock(return_value=(new_grant, 'Status', user))),
        cache_invalidator=SimpleNamespace(invalidate_user_cache=AsyncMock()),
    )
    message = SimpleNamespace(from_user=SimpleNamespace(id=1), command=['addpremium', str(USER)],
                              reply_text=AsyncMock())

    await handler.add_premium_command(client, message)

    assert client.send_message.await_count == (2 if new_grant else 1)
    assert '1 invite(s) sent' in message.reply_text.await_args.args[0]


async def test_stopped_bot_dm_rolls_back_invite_and_stops_further_delivery():
    client, repo, service = setup_channels()
    repo.get_state.return_value = {
        'is_premium': True, 'premium_expiry_date': datetime.now(UTC) + timedelta(days=30),
    }
    client.send_message.side_effect = UserIsBlocked()
    summary = await service.send_invites(USER)
    assert 'start or unblock' in summary
    client.create_chat_invite_link.assert_awaited_once()
    client.revoke_chat_invite_link.assert_awaited_once_with(CHANNEL_A, LINK)
    repo.forget_invite.assert_awaited_once_with(USER, CHANNEL_A, LINK)


async def test_cleanup_kicks_members_retries_permissions_and_skips_departed_users():
    client, repo, service = setup_channels({CHANNEL_A: enums.ChatMemberStatus.MEMBER})
    repo.get_state.return_value = {
        'is_premium': False,
        'premium_channel_cleanup': {'id': 'expiry', 'channels': [CHANNEL_A, CHANNEL_B, CHANNEL_C]},
        'premium_channel_invites': {str(CHANNEL_A): LINK},
    }
    assert await service.reconcile_user_access(USER) == [CHANNEL_B]
    client.revoke_chat_invite_link.assert_awaited_once_with(CHANNEL_A, LINK)
    assert client.ban_chat_member.await_args.args == (CHANNEL_A, USER)
    assert client.ban_chat_member.await_args.kwargs['until_date'] > datetime.now(UTC)
    client.unban_chat_member.assert_awaited_once_with(CHANNEL_A, USER)
    repo.finish_cleanup.assert_awaited_once_with(USER, 'expiry', [CHANNEL_B])


async def test_bot_ban_applies_permanent_channel_ban_and_retries_missing_rights():
    client, repo, service = setup_channels({CHANNEL_A: enums.ChatMemberStatus.MEMBER})
    repo.get_state.return_value = {
        'is_premium': False, 'status': 'banned',
        'premium_channel_cleanup': {'id': 'ban', 'channels': [CHANNEL_A, CHANNEL_B, CHANNEL_C]},
        'premium_channel_invites': {str(CHANNEL_A): LINK},
    }
    assert await service.reconcile_user_access(USER) == [CHANNEL_B]
    repo.remember_ban.assert_awaited_once_with(USER, CHANNEL_A)
    client.ban_chat_member.assert_awaited_once_with(CHANNEL_A, USER)
    client.unban_chat_member.assert_not_awaited()
    client.revoke_chat_invite_link.assert_awaited_once_with(CHANNEL_A, LINK)


async def test_unban_lifts_only_managed_channel_bans_without_contacting_user():
    client, repo, service = setup_channels(channel_ids=[CHANNEL_A])
    original = client.get_chat_member.side_effect

    async def get_chat_member(channel_id, user_id):
        if user_id == 'me':
            return await original(channel_id, user_id)
        return SimpleNamespace(status=enums.ChatMemberStatus.BANNED,
                               restricted_by=SimpleNamespace(id=BOT if channel_id == CHANNEL_A else 7))

    client.get_chat_member.side_effect = get_chat_member
    # CHANNEL_C was removed from the configured list, but still has a tracked ban.
    repo.get_state.return_value = {'is_premium': False, 'status': 'active',
                                   'premium_channel_bans': [CHANNEL_A, CHANNEL_C]}
    handler = object.__new__(AdminCommandHandler)
    user = SimpleNamespace(status=UserStatus.ACTIVE)
    handler.bot = SimpleNamespace(
        config=SimpleNamespace(ADMINS=[1], LOG_CHANNEL=0), premium_channel_service=service,
        user_repo=SimpleNamespace(unban_user=AsyncMock(return_value=(True, 'Unbanned', user))),
        cache_invalidator=SimpleNamespace(invalidate_user_cache=AsyncMock()),
    )
    message = SimpleNamespace(from_user=SimpleNamespace(id=1), command=['unban', str(USER)],
                              reply_text=AsyncMock())
    await handler.unban_command(client, message)
    client.unban_chat_member.assert_awaited_once_with(CHANNEL_A, USER)
    assert [call.args for call in repo.forget_ban.await_args_list] == [(USER, CHANNEL_A), (USER, CHANNEL_C)]
    client.create_chat_invite_link.assert_not_awaited()
    client.send_message.assert_not_awaited()


@pytest.mark.parametrize('banned', [True, False])
@pytest.mark.parametrize('count', [1, 200])
async def test_admin_user_reports_render_short_lists_and_upload_long_lists(banned, count):
    async def rows(*, banned):
        for user_id in range(count):
            yield {'_id': user_id, 'name': 'Person <literal>', 'ban_reason': 'Abuse'}

    async def upload(path, **kwargs):
        document = Path(path).read_text(encoding='utf-8')
        assert 'Person <literal>' in document and f'{count - 1} | Person' in document
        assert ('Reason: Abuse' in document) is banned
        assert kwargs['protect_content']

    handler = object.__new__(AdminCommandHandler)
    handler.bot = SimpleNamespace(config=SimpleNamespace(ADMINS=[1]),
                                  user_repo=SimpleNamespace(iter_user_access_report=rows))
    message = SimpleNamespace(from_user=SimpleNamespace(id=1),
                              chat=SimpleNamespace(type=enums.ChatType.PRIVATE, id=1),
                              reply_text=AsyncMock(), reply_document=AsyncMock(side_effect=upload))
    command = handler.banned_users_command if banned else handler.premium_users_command
    await command(None, message)
    if count == 1:
        assert '0 | Person <literal>' in message.reply_text.await_args.args[0]
        assert message.reply_text.await_args.kwargs['parse_mode'] == enums.ParseMode.DISABLED
        message.reply_document.assert_not_awaited()
    else:
        message.reply_document.assert_awaited_once()
        assert not Path(message.reply_document.await_args.args[0]).exists()
        message.reply_text.assert_not_awaited()


async def test_admin_report_rejects_group_requests_without_reading_user_records():
    handler = object.__new__(AdminCommandHandler)
    handler.bot = SimpleNamespace(config=SimpleNamespace(ADMINS=[1]), user_repo=None)
    message = SimpleNamespace(from_user=SimpleNamespace(id=1), reply_text=AsyncMock(),
                              chat=SimpleNamespace(type=enums.ChatType.SUPERGROUP))
    await handler.banned_users_command(None, message)
    assert 'private chat' in message.reply_text.await_args.args[0]


@pytest.mark.parametrize('joiner,active,kicked', [(USER, True, False), (USER, False, True), (99, True, True)])
async def test_join_consumes_link_and_checks_the_intended_subscriber(joiner, active, kicked):
    client, repo, service = setup_channels({CHANNEL_A: enums.ChatMemberStatus.MEMBER})
    repo.get_state.return_value = {
        'is_premium': active, 'premium_expiry_date': datetime.now(UTC) + timedelta(days=1),
    }
    update = SimpleNamespace(
        chat=SimpleNamespace(id=CHANNEL_A),
        invite_link=SimpleNamespace(name=f'premium-{USER}', invite_link=LINK, creator=SimpleNamespace(id=BOT)),
        new_chat_member=SimpleNamespace(status=enums.ChatMemberStatus.MEMBER, user=SimpleNamespace(id=joiner)),
    )
    await service.on_chat_member_update(client, update)
    client.revoke_chat_invite_link.assert_awaited_once_with(CHANNEL_A, LINK)
    repo.forget_invite.assert_awaited_once_with(USER, CHANNEL_A, LINK)
    assert bool(client.unban_chat_member.await_count) is kicked


@pytest.mark.integration
@pytest.mark.parametrize('path', ['optimized', 'fallback', 'single', 'manual'])
async def test_legacy_premium_queues_cleanup_and_renewal_cancels_it(storage, path):
    _, pool, db = storage
    repo = UserRepository(pool, Cache(), premium_channel_ids=[CHANNEL_A, CHANNEL_B])
    premium = PremiumChannelRepository(repo)
    delta = timedelta(days=1 if path == 'manual' else -1)
    await db.users.insert_one({'_id': USER, 'name': 'Legacy', 'is_premium': True,
                               'premium_expiry_date': (datetime.now(UTC) + delta).isoformat()})
    if path == 'manual':
        assert (await repo.update_premium_status(USER, False))[0]
    elif path == 'single':
        user = await repo.get_user(USER, use_cache=False)
        assert not (await UserRepository.check_and_update_premium_status.__wrapped__(repo, user))[0]
    else:
        if path == 'fallback':
            repo.batch_ops = None
        assert (await repo.cleanup_expired_premium())['expired_count'] == 1

    assert [user_id async for user_id in premium.pending_user_ids()] == [USER]
    state = await premium.get_state(USER)
    cleanup = state['premium_channel_cleanup']
    assert cleanup['channels'] == [CHANNEL_A, CHANNEL_B]
    await premium.finish_cleanup(USER, cleanup['id'], [CHANNEL_B])
    assert (await premium.get_state(USER))['premium_channel_cleanup']['channels'] == [CHANNEL_B]

    assert (await repo.update_premium_status(USER, True))[0]
    await premium.finish_cleanup(USER, cleanup['id'], [CHANNEL_A])
    current = await premium.get_state(USER)
    assert not [user_id async for user_id in premium.pending_user_ids()]
    assert current['is_premium']
    assert await premium.save_invite(USER, CHANNEL_A, LINK, current['premium_expiry_date'])
    assert (await repo.get_user(USER, use_cache=False)).is_premium
    await premium.forget_invite(USER, CHANNEL_A, LINK)
    assert not (await premium.get_state(USER))['premium_channel_invites']


@pytest.mark.integration
@pytest.mark.parametrize('automatic', [True, False])
async def test_moderation_commits_revocation_and_retains_pending_unbans(storage, automatic):
    _, pool, db = storage
    repo = UserRepository(pool, Cache(), premium_channel_ids=[CHANNEL_A])
    premium = PremiumChannelRepository(repo)
    expiry = datetime.now(UTC) + timedelta(days=1)
    await db.users.insert_many([
        {'_id': USER, 'name': 'Target', 'is_premium': True, 'warning_count': 100,
         'premium_expiry_date': 'malformed'},
        {'_id': USER + 1, 'name': 'Active', 'is_premium': True, 'premium_expiry_date': expiry.isoformat()},
        {'_id': USER + 2, 'name': 'Expired', 'is_premium': True, 'premium_expiry_date': datetime.now(UTC)},
    ])
    if automatic:
        assert (await repo.auto_ban_for_request_abuse(USER))[0]
    else:
        assert (await repo.ban_user(USER, '$literal reason'))[0]
    assert [row['_id'] async for row in repo.iter_user_access_report(banned=False)] == [USER + 1]
    report = [row async for row in repo.iter_user_access_report(banned=True)]
    assert report[0]['banned_at'] and report[0]['_id'] == USER
    assert report[0]['ban_reason'] == ('Over request warning limit' if automatic else '$literal reason')

    state = await premium.get_state(USER)
    assert state['status'] == 'banned' and state['premium_expiry_date'] is None
    assert await premium.remember_ban(USER, CHANNEL_A)
    await premium.finish_cleanup(USER, state['premium_channel_cleanup']['id'], [])
    assert [user_id async for user_id in premium.pending_user_ids()] == []

    assert (await repo.unban_user(USER))[0]
    state = await premium.get_state(USER)
    assert state['status'] == 'active' and not state['is_premium']
    assert [user_id async for user_id in premium.pending_user_ids()] == [USER]
    await premium.forget_ban(USER, CHANNEL_A)
    assert [user_id async for user_id in premium.pending_user_ids()] == []
