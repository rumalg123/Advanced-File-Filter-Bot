"""MongoDB state for premium channel invites and pending removals."""

from uuid import uuid4


def premium_channel_cleanup_fields(channel_ids):
    if not channel_ids:
        return {}
    # Write the pending work atomically with the entitlement change so expiry
    # from a file request or the scheduler cannot lose the channel cleanup.
    return {'premium_channel_cleanup': {'id': uuid4().hex, 'channels': list(channel_ids)}}


class PremiumChannelRepository:
    def __init__(self, user_repo):
        self.user_repo = user_repo

    async def get_state(self, user_id):
        collection = await self.user_repo.get_collection()
        return await self.user_repo.db_pool.execute_with_retry(
            collection.find_one,
            {'_id': user_id},
            {'is_premium': 1, 'premium_expiry_date': 1, 'status': 1,
             'premium_channel_invites': 1, 'premium_channel_cleanup': 1, 'premium_channel_bans': 1},
        )

    async def pending_user_ids(self):
        collection = await self.user_repo.get_collection()
        async for doc in collection.find({'$or': [
            {'premium_channel_cleanup': {'$exists': True}},
            {'status': {'$ne': 'banned'}, 'premium_channel_bans.0': {'$exists': True}},
        ]}, {'_id': 1}):
            yield doc['_id']

    async def queue_banned_join(self, user_id, channel_id):
        collection = await self.user_repo.get_collection()
        await self.user_repo.db_pool.execute_with_retry(
            collection.update_one, {'_id': user_id, 'status': 'banned'},
            [{'$set': {'premium_channel_cleanup': {
                'id': uuid4().hex,
                'channels': {'$setUnion': [{'$ifNull': ['$premium_channel_cleanup.channels', []]}, [channel_id]]},
            }}}],
        )

    async def remember_ban(self, user_id, channel_id):
        collection = await self.user_repo.get_collection()
        result = await self.user_repo.db_pool.execute_with_retry(
            collection.update_one, {'_id': user_id, 'status': 'banned'},
            {'$addToSet': {'premium_channel_bans': channel_id}},
        )
        return result.matched_count == 1

    async def forget_ban(self, user_id, channel_id):
        collection = await self.user_repo.get_collection()
        await self.user_repo.db_pool.execute_with_retry(
            collection.update_one, {'_id': user_id, 'status': {'$ne': 'banned'}},
            {'$pull': {'premium_channel_bans': channel_id}},
        )

    async def finish_cleanup(self, user_id, cleanup_id, remaining):
        collection = await self.user_repo.get_collection()
        update = ({'$set': {'premium_channel_cleanup.channels': remaining}} if remaining
                  else {'$unset': {'premium_channel_cleanup': ''}})
        await self.user_repo.db_pool.execute_with_retry(
            collection.update_one,
            {'_id': user_id, 'premium_channel_cleanup.id': cleanup_id,
             '$or': [{'is_premium': False}, {'status': 'banned'}]},
            update,
        )

    async def save_invite(self, user_id, channel_id, link, expiry_value):
        collection = await self.user_repo.get_collection()
        field = f'premium_channel_invites.{channel_id}'
        result = await self.user_repo.db_pool.execute_with_retry(
            collection.update_one,
            {'_id': user_id, 'is_premium': True, 'premium_expiry_date': expiry_value,
             'status': {'$ne': 'banned'}, '$expr': {'$gt': [{'$toDate': '$premium_expiry_date'}, '$$NOW']},
             '$or': [{field: {'$exists': False}}, {field: link}]},
            {'$set': {field: link}},
        )
        return result.matched_count == 1

    async def forget_invite(self, user_id, channel_id, link):
        collection = await self.user_repo.get_collection()
        field = f'premium_channel_invites.{channel_id}'
        await self.user_repo.db_pool.execute_with_retry(
            collection.update_one, {'_id': user_id, field: link}, {'$unset': {field: ''}},
        )
