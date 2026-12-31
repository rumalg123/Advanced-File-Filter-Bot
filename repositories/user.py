import html
from typing import Dict, Any, Optional, List, Tuple
from datetime import datetime, date, timedelta, UTC
from dataclasses import dataclass, asdict
from uuid import uuid4
from enum import Enum

from pymongo import UpdateOne

from config.settings import settings
from core.cache.config import CacheTTLConfig, CacheKeyGenerator
from core.cache.redis_cache import cache_premium_status
from core.concurrency.semaphore_manager import semaphore_manager
from core.database.base import BaseRepository, AggregationMixin, expired_premium_filter
from core.database.errors import USER_ACCESS_RETRY_MESSAGE

from core.utils.error_formatter import ErrorMessageFormatter
from core.utils.logger import get_logger
from core.utils.validators import normalize_expiry_date, is_premium_valid, get_days_remaining, is_admin
from core.utils.quota_calendar import QuotaReservation, quota_day_utc
from repositories.premium_channels import premium_channel_cleanup_fields

logger = get_logger(__name__)

# Feature config reference to avoid circular imports
_feature_config = settings.features
_channel_config = settings.channels

# Import batch optimizations
try:
    from .optimizations.batch_operations import BatchOptimizations
    BATCH_OPTIMIZATIONS_AVAILABLE = True
except ImportError:
    BATCH_OPTIMIZATIONS_AVAILABLE = False
    logger.warning("Batch optimizations not available, falling back to individual operations")


class UserStatus(Enum):
    ACTIVE = "active"
    BANNED = "banned"
    INACTIVE = "inactive"


@dataclass
class User:
    """User entity"""
    id: int
    name: str
    status: UserStatus = UserStatus.ACTIVE
    ban_reason: Optional[str] = None
    is_premium: bool = False
    premium_activation_date: Optional[datetime] = None
    premium_expiry_date: Optional[datetime] = None
    daily_retrieval_count: int = 0
    last_retrieval_date: Optional[date] = None
    daily_request_count: int = 0
    last_request_date: Optional[date] = None
    warning_count: int = 0
    last_warning_date: Optional[datetime] = None
    total_requests: int = 0  # Lifetime total
    created_at: datetime = None
    updated_at: datetime = None
    banned_at: Optional[datetime] = None

    def __post_init__(self):
        if self.created_at is None:
            self.created_at = datetime.now(UTC)
        if self.updated_at is None:
            self.updated_at = datetime.now(UTC)


class UserRepository(BaseRepository[User], AggregationMixin):
    """Repository for user operations"""

    def __init__(self, db_pool, cache_manager, premium_duration_days=30, daily_limit=10,
                 *, premium_channel_ids=()):
        super().__init__(db_pool, cache_manager, "users")
        self.premium_duration_days = premium_duration_days
        self.daily_limit = daily_limit
        self.premium_channel_ids = tuple(premium_channel_ids)
        self.ttl = CacheTTLConfig()

        # Initialize cache invalidator
        from core.cache.invalidation import CacheInvalidator
        self.cache_invalidator = CacheInvalidator(cache_manager)

        # Initialize batch optimizations
        if BATCH_OPTIMIZATIONS_AVAILABLE:
            self.batch_ops = BatchOptimizations(
                db_pool, cache_manager, premium_channel_ids=self.premium_channel_ids,
            )
        else:
            self.batch_ops = None

    def _entity_to_dict(self, user: User) -> Dict[str, Any]:
        """Convert User entity to dictionary"""
        data = asdict(user)
        data['_id'] = data.pop('id')
        data['status'] = user.status.value
        if data.get('banned_at'):
            data['banned_at'] = data['banned_at'].isoformat()
        # Convert dates to ISO format for JSON serialization
        if data.get('premium_activation_date'):
            data['premium_activation_date'] = data['premium_activation_date'].isoformat()
        if data.get('premium_expiry_date'):
            data['premium_expiry_date'] = data['premium_expiry_date'].isoformat()
        if data.get('last_retrieval_date'):
            data['last_retrieval_date'] = data['last_retrieval_date'].isoformat()
        if data.get('last_request_date'):
            data['last_request_date'] = data['last_request_date'].isoformat()
        if data.get('last_warning_date'):
            data['last_warning_date'] = data['last_warning_date'].isoformat()
        data['created_at'] = data['created_at'].isoformat()
        data['updated_at'] = data['updated_at'].isoformat()
        return data

    def _dict_to_entity(self, data: Dict[str, Any]) -> User:
        """Convert dictionary to User entity"""
        data['id'] = data.pop('_id')
        data['status'] = UserStatus(data.get('status', 'active'))
        # PH-022 internal, bounded quota ledger is not part of public User DTO.
        data.pop('quota_delivery_ledger', None)
        data.pop('premium_channel_cleanup', None)
        data.pop('premium_channel_invites', None)
        data.pop('premium_channel_bans', None)

        if isinstance(data.get('banned_at'), str):
            data['banned_at'] = datetime.fromisoformat(data['banned_at'])

        # Older premium documents may have an invalid or missing expiry.
        for field in ('premium_activation_date', 'premium_expiry_date'):
            value = data.get(field)
            if isinstance(value, str):
                try:
                    value = datetime.fromisoformat(value)
                except ValueError:
                    value = None
            data[field] = value if isinstance(value, datetime) else None

        if data.get('last_retrieval_date'):
            if isinstance(data['last_retrieval_date'], str):
                data['last_retrieval_date'] = date.fromisoformat(data['last_retrieval_date'])

        if data.get('last_request_date'):
            if isinstance(data['last_request_date'], str):
                data['last_request_date'] = date.fromisoformat(data['last_request_date'])

        if data.get('last_warning_date'):
            if isinstance(data['last_warning_date'], str):
                data['last_warning_date'] = datetime.fromisoformat(data['last_warning_date'])
            # BSON defaults to naive UTC; legacy ISO dates can be naive too.
            # Both request escalation and warning stats compare against UTC now.
            data['last_warning_date'] = normalize_expiry_date(data['last_warning_date'])

        if data.get('created_at'):
            if isinstance(data['created_at'], str):
                data['created_at'] = datetime.fromisoformat(data['created_at'])

        if data.get('updated_at'):
            if isinstance(data['updated_at'], str):
                data['updated_at'] = datetime.fromisoformat(data['updated_at'])

        return User(**data)

    def _get_cache_key(self, user_id: int) -> str:
        """Generate cache key for user"""
        return CacheKeyGenerator.user(user_id)

    async def update(
            self,
            id: Any,
            update_data: Dict[str, Any],
            upsert: bool = False
    ) -> bool:
        """Update a user and invalidate entity plus aggregate projections."""
        success = await super().update(id, update_data, upsert)
        if success:
            await self.cache_invalidator.invalidate_user_stats()
        return success

    async def create_user(self, user_id: int, name: str) -> bool:
        """Create new user. Idempotent on duplicate key."""
        user = User(id=user_id, name=name)
        try:
            success = await self.create(user)
            if success:
                await self.cache_invalidator.invalidate_user_stats()
            return success
        except Exception as e:
            # Treat duplicate key as success to make user creation idempotent
            from pymongo.errors import DuplicateKeyError
            if isinstance(e, DuplicateKeyError):
                logger.warning(f"User {user_id} already exists. Skipping create.")
                # Ensure cache is consistent
                await self.cache_invalidator.invalidate_user_data(user_id)
                return True
            logger.error(f"Error creating user {user_id}: {e}")
            return False

    async def get_user(self, user_id: int, *, use_cache: bool = True) -> Optional[User]:
        """Read cached profile data or authoritative state for authorization.

        Strict reads bypass Redis and propagate database failures, so callers
        can distinguish a missing user from unavailable authorization state.
        """
        if not use_cache:
            collection = await self.get_collection()
            data = await self.db_pool.execute_with_retry(collection.find_one, {'_id': user_id})
            return self._dict_to_entity(data) if data is not None else None
        cache_key = CacheKeyGenerator.user(user_id)

        # Try cache first
        cached = await self.cache.get(cache_key)
        if cached is not None:
            try:
                return self._dict_to_entity(cached)
            except (KeyError, TypeError, ValueError) as e:
                logger.warning(f"Invalid cached user entity for {user_id}: {e}")
                await self.cache_invalidator.invalidate_user_data(user_id)

        # Fetch from database
        user = await self.find_by_id(user_id, use_cache=False)
        if user:
            # Cache with proper TTL
            await self.cache.set(
                cache_key,
                self._entity_to_dict(user),
                expire=self.ttl.USER_DATA
            )
        return user

    async def is_user_exist(self, user_id: int) -> bool:
        """Check if user exists"""
        user = await self.get_user(user_id)
        return user is not None

    async def ban_user(self, user_id: int, reason: str = "No reason") -> Tuple[bool, str, Optional[User]]:
        """Ban a user"""
        user = await self.get_user(user_id, use_cache=False)
        if not user:
            return False, ErrorMessageFormatter.format_not_found("User") + " in database. User must have used the bot before.", None
        if user.status == UserStatus.BANNED:
            # Older bot releases allowed a banned profile to retain its grant.
            if user.is_premium:
                updated = await self._update_moderation(
                    user_id, {'status': 'banned', 'is_premium': True},
                    {'updated_at': '$$NOW'},
                )
                if updated is not None:
                    return True, ErrorMessageFormatter.format_success('Premium revoked for the banned user.'), updated
            ban_date = user.banned_at.strftime('%Y-%m-%d %H:%M:%S UTC') if user.banned_at else 'Unknown'
            return False, (
                ErrorMessageFormatter.format_error("User is already banned!", title="Already Banned") + "\n\n"
                f"<b>User ID:</b> <code>{user_id}</code>\n"
                f"<b>Name:</b> {html.escape(str(user.name))}\n"
                f"<b>Reason:</b> {html.escape(str(user.ban_reason or 'No reason provided'))}\n"
                f"<b>Banned on:</b> {ban_date}"
            ), user
        updated = await self._write_ban(user_id, reason)
        if updated is not None:
            return True, ErrorMessageFormatter.format_success('User banned and premium access revoked.'), updated
        return False, ErrorMessageFormatter.format_failed('to ban user'), user

    async def unban_user(self, user_id: int) -> Tuple[bool, str, Optional[User]]:
        """Unban a user"""
        user = await self.get_user(user_id, use_cache=False)
        if not user:
            return False, ErrorMessageFormatter.format_not_found("User") + " in database.", None

        if user.status != UserStatus.BANNED:
            return False, ErrorMessageFormatter.format_error(f"User <code>{user_id}</code> is not banned!"), user

        updated = await self._update_moderation(user_id, {'status': 'banned'}, {
            'status': UserStatus.ACTIVE.value,
            'ban_reason': None,
            'banned_at': None,
            'warning_count': 0,
            'daily_request_count': 0,
            'last_warning_date': None,
            'updated_at': '$$NOW',
        })
        if updated is not None:
            return True, ErrorMessageFormatter.format_success('User unbanned. Request counters have been reset.'), updated
        return False, ErrorMessageFormatter.format_failed('to unban user'), user

    async def _write_ban(self, user_id: int, reason: str, *, min_warnings: int | None = None):
        selector = {'status': {'$ne': 'banned'}}
        if min_warnings is not None:
            selector['warning_count'] = {'$gte': min_warnings}
        return await self._update_moderation(user_id, selector, {
            'status': 'banned', 'ban_reason': {'$literal': reason},
            'banned_at': '$$NOW', 'updated_at': '$$NOW',
        })

    async def _update_moderation(self, user_id: int, selector: dict, fields: dict):
        # A single update revokes the grant and records any channel work using
        # the entitlement at write time, including old documents without dates.
        fields.update(is_premium=False, premium_activation_date=None, premium_expiry_date=None)
        if self.premium_channel_ids:
            cleanup = premium_channel_cleanup_fields(self.premium_channel_ids)['premium_channel_cleanup']
            fields['premium_channel_cleanup'] = {'$cond': [
                {'$or': [
                    {'$eq': ['$is_premium', True]},
                    {'$gt': [{'$size': {'$objectToArray': {'$ifNull': ['$premium_channel_invites', {}]}}}, 0]},
                ]},
                {'$literal': cleanup}, '$premium_channel_cleanup',
            ]}

        collection = await self.get_collection()
        doc = await self.db_pool.execute_with_retry(
            collection.find_one_and_update, {'_id': user_id, **selector},
            [{'$set': fields}], return_document=True,
        )
        if doc is None:
            return None
        await self.cache_invalidator.invalidate_user_and_banned(user_id)
        await self.cache_invalidator.invalidate_premium_status(user_id)
        await self.cache_invalidator.invalidate_user_stats()
        await self.refresh_banned_users_cache()
        return self._dict_to_entity(doc)

    async def get_banned_users(self) -> List[int]:
        """Get all banned user IDs with proper cache key"""
        cache_key = CacheKeyGenerator.banned_users()
        cached = await self.cache.get(cache_key)
        if cached is not None:
            return cached

        users = await self.find_many({'status': UserStatus.BANNED.value})
        banned_ids = [user.id for user in users]

        await self.cache.set(cache_key, banned_ids, expire=self.ttl.BANNED_USERS_LIST)
        return banned_ids

    async def refresh_banned_users_cache(self) -> List[int]:
        """Refresh banned users cache from database"""
        users = await self.find_many({'status': UserStatus.BANNED.value})
        banned_ids = [user.id for user in users]

        cache_key = CacheKeyGenerator.banned_users()
        await self.cache.set(cache_key, banned_ids, expire=self.ttl.BANNED_USERS_LIST)

        logger.debug(f"Refreshed banned users cache: {len(banned_ids)} users")
        return banned_ids

    async def iter_user_access_report(self, *, banned: bool):
        """Stream current MongoDB rows with just the fields shown to an admin."""
        collection = await self.get_collection()
        if banned:
            cursor = collection.find(
                {'status': 'banned'}, {'name': 1, 'ban_reason': 1, 'banned_at': 1, 'warning_count': 1},
            ).sort([('banned_at', -1), ('_id', 1)]).allow_disk_use(True)
        else:
            cursor = collection.aggregate([
                {'$match': {'is_premium': True, 'status': {'$ne': 'banned'}}},
                {'$project': {'name': 1, 'premium_activation_date': 1, 'premium_expiry_date': {
                    '$convert': {'input': '$premium_expiry_date', 'to': 'date', 'onError': None, 'onNull': None},
                }}},
                {'$match': {'$expr': {'$gt': ['$premium_expiry_date', '$$NOW']}}},
                {'$sort': {'premium_expiry_date': 1, '_id': 1}},
            ], allowDiskUse=True)
        async for row in cursor:
            yield row

    async def update_premium_status(
        self,
        user_id: int,
        is_premium: bool,
        duration_days: int | None = None,
    ) -> Tuple[bool, str, Optional[User]]:
        """Update premium status, optionally overriding the configured duration."""
        # Check if user exists
        user = await self.get_user(user_id, use_cache=False)
        if not user:
            return False, ErrorMessageFormatter.format_not_found("User") + " in database.", None

        if is_premium and user.status == UserStatus.BANNED:
            return False, ErrorMessageFormatter.format_error('Unban the user before granting premium.'), user

        # A stale raw flag does not make an expired grant active. Never use
        # a cached profile to decide whether a grant/removal is a no-op.
        if (is_premium and is_premium_valid(user.is_premium, user.premium_expiry_date)) or (
            not is_premium and not user.is_premium
        ):
            # Clear decisions cached by an older process/deployment even when
            # the database already has the requested value.
            await self.cache_invalidator.invalidate_user_data(user_id)
            await self.cache_invalidator.invalidate_premium_status(user_id)
            status_text = "premium" if is_premium else "non-premium"
            return False, ErrorMessageFormatter.format_error(f"User is already {status_text}!"), user

        effective_duration_days = self.premium_duration_days
        if is_premium and duration_days is not None:
            if isinstance(duration_days, bool) or not isinstance(duration_days, int):
                return False, ErrorMessageFormatter.format_invalid(
                    "premium duration"
                ), user
            effective_duration_days = duration_days
        if is_premium and effective_duration_days <= 0:
            return False, ErrorMessageFormatter.format_invalid(
                "premium duration"
            ), user

        activation_date = datetime.now(UTC) if is_premium else None
        try:
            expiry_date = (
                activation_date + timedelta(days=effective_duration_days)
                if activation_date else None
            )
        except OverflowError:
            return False, ErrorMessageFormatter.format_invalid(
                "premium duration"
            ), user
        update_data: Dict[str, Any] = {
            'is_premium': is_premium,
            'premium_activation_date': activation_date,
            'premium_expiry_date': expiry_date,
            'updated_at': datetime.now(UTC)
        }

        if not is_premium:
            update_data['daily_retrieval_count'] = 0
            update_data.update(premium_channel_cleanup_fields(self.premium_channel_ids))
        selector: Dict[str, Any] = {'_id': user_id}
        if is_premium:
            selector['status'] = {'$ne': UserStatus.BANNED.value}
            # Recheck at the write: concurrent grants must have one winner,
            # and must not shorten/overwrite an already active subscription.
            selector['$or'] = [
                {'is_premium': {'$ne': True}},
                {'$expr': {'$lte': [{'$convert': {
                    'input': '$premium_expiry_date', 'to': 'date',
                    'onError': None, 'onNull': None,
                }}, '$$NOW']}},
            ]
        else:
            selector['is_premium'] = True
        mutation = {'$set': update_data}
        if is_premium:
            mutation['$unset'] = {'premium_channel_cleanup': ''}
        collection = await self.get_collection()
        try:
            result = await self.db_pool.execute_with_retry(
                collection.find_one_and_update, selector, mutation,
                return_document=True,
            )
        except Exception:
            logger.error("Premium mutation failed for user %s", user_id, exc_info=True)
            result = None
        success = result is not None
        # Also evict after a guarded no-op: another writer may have changed
        # the state while this process still holds an older cached profile.
        await self.cache_invalidator.invalidate_user_data(user_id)
        await self.cache_invalidator.invalidate_premium_status(user_id)
        await self.cache_invalidator.invalidate_user_stats()
        if success:
            # Return the actual persisted values, including MongoDB's date
            # precision and any concurrent changes to unrelated user fields.
            user = self._dict_to_entity(result)
            user.premium_activation_date = normalize_expiry_date(user.premium_activation_date)
            user.premium_expiry_date = normalize_expiry_date(user.premium_expiry_date)

        action = "added" if is_premium else "removed"
        return success, ErrorMessageFormatter.format_success(f"Premium status {action} successfully!") if success else ErrorMessageFormatter.format_failed(f"to {action.replace('ed', '')} premium status"), user

    @cache_premium_status(ttl=600)  # Cache for 10 minutes
    async def check_and_update_premium_status(self, user: User) -> Tuple[bool, Optional[str]]:
        """Check and update premium status if expired"""
        if not user.is_premium:
            return False, None

        # Stored expiry is authoritative. Legacy grants may not have an
        # activation date, but a future expiry still represents valid access.
        if not is_premium_valid(user.is_premium, user.premium_expiry_date):
            # Premium expired
            # Automatic expiry must not reset consumed quota or revoke a
            # new grant issued after this caller read its old snapshot.
            await self._batch_expire_premium([user.id])
            current = await self.get_user(user.id, use_cache=False)
            if current and is_premium_valid(current.is_premium, current.premium_expiry_date):
                return True, f"Premium active ({get_days_remaining(current.premium_expiry_date)} days remaining)"
            return False, "Premium subscription expired"

        days_remaining = get_days_remaining(user.premium_expiry_date)
        return True, f"Premium active ({days_remaining} days remaining)"
    
    async def batch_check_premium_status(
        self,
        user_ids: List[int]
    ) -> Dict[int, Tuple[bool, Optional[str]]]:
        """
        Batch premium status check to eliminate N+1 queries
        Uses optimized aggregation pipeline for bulk processing
        """
        if not user_ids:
            return {}

        # Use batch optimization if available
        if self.batch_ops:
            try:
                return await self.batch_ops.batch_premium_status_check(user_ids)
            except Exception as e:
                logger.warning(f"Batch premium check failed, falling back: {e}")

        # Inline fallback using batch $in query instead of N+1 individual queries
        try:
            collection = await self.get_collection()

            # Single batch query using $in operator
            user_docs = await self.db_pool.execute_with_retry(
                collection.find(
                    {"_id": {"$in": user_ids}},
                    {
                        "_id": 1,
                        "is_premium": 1,
                        "premium_activation_date": 1,
                        "premium_expiry_date": 1
                    }
                ).to_list,
                length=len(user_ids)
            )

            # Build result map from batch query
            result = {}
            users_by_id = {doc["_id"]: doc for doc in user_docs}
            expired_users = []

            for user_id in user_ids:
                if user_id not in users_by_id:
                    result[user_id] = (False, None)
                    continue

                doc = users_by_id[user_id]
                if not doc.get("is_premium", False):
                    result[user_id] = (False, None)
                    continue

                expiry_date = doc.get("premium_expiry_date")
                # Parse expiry date if needed
                if isinstance(expiry_date, str):
                    try:
                        expiry_date = datetime.fromisoformat(expiry_date)
                    except ValueError:
                        expiry_date = None
                if not isinstance(expiry_date, datetime):
                    expiry_date = None

                # Use validator utility for premium check
                if not is_premium_valid(True, expiry_date):
                    result[user_id] = (False, "Premium subscription expired")
                    expired_users.append(user_id)
                else:
                    days_remaining = get_days_remaining(expiry_date)
                    result[user_id] = (True, f"Premium active ({days_remaining} days remaining)")

            # Batch expire users who have expired premium
            if expired_users:
                await self._batch_expire_premium(expired_users)

            return result

        except Exception as e:
            logger.error(f"Inline batch premium check also failed: {e}")
            # Final fallback to individual queries (worst case)
            result = {}
            for user_id in user_ids:
                user = await self.get_user(user_id)
                if user:
                    status, message = await self.check_and_update_premium_status(user)
                    result[user_id] = (status, message)
                else:
                    result[user_id] = (False, None)
            return result

    async def _batch_expire_premium(self, user_ids: List[int]) -> None:
        """Batch expire premium for multiple users"""
        if not user_ids:
            return

        try:
            collection = await self.get_collection()
            # Use semaphore to control concurrent database write operations
            async with semaphore_manager.acquire('database_write'):
                await self.db_pool.execute_with_retry(
                    collection.update_many,
                    expired_premium_filter(user_ids),
                    {"$set": {
                        "is_premium": False,
                        "premium_activation_date": None,
                        "premium_expiry_date": None,
                        "updated_at": datetime.now(UTC),
                        **premium_channel_cleanup_fields(self.premium_channel_ids),
                    }}
                )

            # Invalidate cache for all affected users
            for user_id in user_ids:
                await self.cache_invalidator.invalidate_user_data(user_id)
                await self.cache_invalidator.invalidate_premium_status(user_id)
            await self.cache_invalidator.invalidate_user_stats()

            logger.info(f"Batch expired premium for {len(user_ids)} users")
        except Exception as e:
            logger.error(f"Batch premium expiration failed: {e}")

    async def increment_retrieval_count(self, user_id: int) -> int:
        """Increment with atomic UTC-day rollover (legacy unbounded counter API)."""
        return await self.increment_retrieval_count_batch(user_id, 1)

    async def increment_retrieval_count_batch(self, user_id: int, count: int) -> int:
        """Atomically reset on UTC-day change and add a batch count.

        The old read-then-reset path could lose concurrent increments after
        midnight. A single MongoDB aggregation pipeline uses document state
        inside one find_one_and_update, like reserve_quota_atomic.
        """
        if type(count) is not int or count <= 0:
            return 0

        today_str = quota_day_utc().isoformat()
        user = await self.get_user(user_id)
        if not user:
            await self.create_user(user_id, "User")
            if not await self.get_user(user_id):
                logger.error("Failed to create user %s for daily retrieval tracking", user_id)
                return 0

        collection = await self.get_collection()
        result = await self.db_pool.execute_with_retry(
            collection.find_one_and_update,
            {'_id': user_id},
            [{
                '$set': {
                    'daily_retrieval_count': {
                        '$cond': [
                            {'$eq': ['$last_retrieval_date', today_str]},
                            {'$add': [{'$ifNull': ['$daily_retrieval_count', 0]}, count]},
                            count
                        ]
                    },
                    'last_retrieval_date': today_str,
                    'updated_at': datetime.now(UTC)
                }
            }],
            return_document=True
        )
        if not result:
            logger.error("Could not increment retrieval counter for user %s", user_id)
            return 0
        await self.cache_invalidator.invalidate_user_data(user_id)
        await self.cache_invalidator.invalidate_user_stats()
        return result.get('daily_retrieval_count', 0)

    async def reserve_quota_atomic(self, user_id: int, requested_count: int, daily_limit: int) -> Tuple[bool, int, str]:
        """
        Atomically reserve quota for file retrieval.
        Uses increment-first approach to prevent race conditions.

        Returns: (success, reserved_count, message)
        - If success: returns the count that was reserved
        - If failed: returns 0 and the reason
        """
        if requested_count <= 0:
            return True, 0, "No quota needed"

        if requested_count > daily_limit:
            return False, 0, f"Requested {requested_count} exceeds daily limit of {daily_limit}"

        today_str = quota_day_utc().isoformat()
        ledger_enabled = settings.features.feature_quota_delivery_ledger
        reservation_id = uuid4().hex if ledger_enabled else None

        # Get user to check current state
        try:
            user = await self.get_user(user_id, use_cache=False)
        except Exception:
            logger.warning("Quota authorization unavailable for %s", user_id, exc_info=True)
            return False, 0, USER_ACCESS_RETRY_MESSAGE
        if not user:
            await self.create_user(user_id, "User")
            user = await self.get_user(user_id)
            if not user:
                return False, 0, "Failed to create user"

        privileged = is_admin(user_id, _channel_config.get_admin_list() or [])
        if user.status == UserStatus.BANNED and not privileged:
            return False, 0, "User banned"
        collection = await self.get_collection()

        # A single guarded update handles both the first request of a new day
        # and same-day increments.  The conditional update is evaluated against
        # the current document, so concurrent callers cannot overwrite/reset one
        # another or reserve beyond the limit.
        selector = {
            '_id': user_id,
            '$or': [
                {'last_retrieval_date': {'$ne': today_str}},
                {
                    'last_retrieval_date': today_str,
                    'daily_retrieval_count': {'$lte': daily_limit - requested_count}
                }
            ]
        }
        if not privileged:
            selector['status'] = {'$ne': UserStatus.BANNED.value}
        update_fields = {
            'daily_retrieval_count': {
                '$cond': [
                    {'$eq': ['$last_retrieval_date', today_str]},
                    {'$add': [{'$ifNull': ['$daily_retrieval_count', 0]}, requested_count]},
                    requested_count
                ]
            },
            'last_retrieval_date': today_str,
            'updated_at': datetime.now(UTC)
        }
        if ledger_enabled:
            # Keep unresolved entries for operator inspection, but prune old
            # resolved entries on *new* reservations. A missing token always
            # fails closed, so pruning cannot create a duplicate refund.
            unresolved = {
                '$filter': {
                    'input': {'$ifNull': ['$quota_delivery_ledger', []]},
                    'as': 'item',
                    'cond': {'$in': ['$$item.status', ['reserved', 'uncertain']]}
                }
            }
            selector['$expr'] = {'$lt': [{'$size': unresolved}, 256]}
            selector['quota_delivery_ledger.id'] = {'$ne': reservation_id}
            update_fields['quota_delivery_ledger'] = {
                '$concatArrays': [
                    unresolved,
                    [{
                        'id': reservation_id,
                        'day': today_str,
                        'amount': requested_count,
                        'status': 'reserved',
                        'created_at': datetime.now(UTC)
                    }]
                ]
            }

        result = await self.db_pool.execute_with_retry(
            collection.find_one_and_update,
            selector, [{'$set': update_fields}],
            return_document=True
        )

        if not result and ledger_enabled:
            # If a wrapper retried after an ambiguous successful write, the
            # stable per-call token recovers the prior result without re-debit.
            current = await collection.find_one(
                {'_id': user_id, 'quota_delivery_ledger.id': reservation_id},
                {'quota_delivery_ledger': 1, 'daily_retrieval_count': 1}
            )
            if current:
                result = current

        if result:
            await self.cache_invalidator.invalidate_user_data(user_id)
            await self.cache_invalidator.invalidate_user_stats()
            logger.info("Reserved %s quota for user %s", requested_count, user_id)
            return (True,
                    QuotaReservation(requested_count, today_str, reservation_id),
                    f"Reserved {requested_count} quota")

        if ledger_enabled:
            current = await collection.find_one(
                {'_id': user_id},
                {'quota_delivery_ledger': 1}
            )
            unresolved_count = sum(
                item.get('status') in ('reserved', 'uncertain')
                for item in (current or {}).get('quota_delivery_ledger', [])
            )
            if unresolved_count >= 256:
                logger.error("Quota reconciliation ledger full for user %s", user_id)
                return False, 0, "Quota delivery history needs operator review"

        # The guard failed because another caller consumed the remaining quota.
        fresh_user = await self.find_by_id(user_id, use_cache=False)
        if fresh_user and fresh_user.status == UserStatus.BANNED and not privileged:
            return False, 0, "User banned"
        current_count = fresh_user.daily_retrieval_count if fresh_user else daily_limit
        remaining = max(0, daily_limit - current_count)
        if remaining == 0:
            return False, 0, "Daily limit reached"
        return False, 0, f"Can only retrieve {remaining} more files today"

    async def settle_quota_delivery(
        self, user_id: int, reservation: QuotaReservation,
        delivered_count: int, *, uncertain: bool = False
    ) -> bool:
        """One-shot, atomic reservation settlement on the same user document.

        A confirmed result releases only undelivered slots. An uncertain
        Telegram outcome stores the observed count but does not refund any
        slot: operators must reconcile the unknown external side effect.
        A repeated settlement/refund cannot match the 'reserved' state again.
        """
        token = reservation.reservation_id
        if not token:
            raise ValueError("Delivery settlement requires a token")
        total = reservation.original_amount
        if type(delivered_count) is not int or not 0 <= delivered_count <= total:
            raise ValueError("Confirmed delivery count is out of range")
        refunded = 0 if uncertain else total - delivered_count
        collection = await self.get_collection()
        selector = {
            '_id': user_id,
            'quota_delivery_ledger': {'$elemMatch': {
                'id': token, 'day': reservation.quota_day,
                'status': 'reserved', 'amount': total
            }}
        }
        update = {
            '$set': {
                'quota_delivery_ledger.$.status': 'uncertain' if uncertain else 'settled',
                'quota_delivery_ledger.$.confirmed_count': delivered_count,
                'quota_delivery_ledger.$.refund_count': refunded,
                'quota_delivery_ledger.$.settled_at': datetime.now(UTC)
            }
        }
        if refunded:
            # This day guard must remain in the *same atomic user update*.
            selector['last_retrieval_date'] = reservation.quota_day
            selector['daily_retrieval_count'] = {'$gte': refunded}
            update['$inc'] = {'daily_retrieval_count': -refunded}
        result = await self.db_pool.execute_with_retry(
            collection.update_one, selector, update
        )
        if not result.modified_count:
            logger.warning(
                "Quota settlement skipped (duplicate, stale day or missing token), user=%s",
                user_id
            )
            return False
        await self.cache_invalidator.invalidate_user_data(user_id)
        await self.cache_invalidator.invalidate_user_stats()
        return True

    async def resolve_uncertain_quota(
        self, user_id: int, reservation_id: str, refund_count: int
    ) -> bool:
        """Operator-only explicit reconciliation; no automatic Telegram guess.

        A human must review delivery evidence first. This cannot refund
        against a different UTC day and can run successfully only once.
        """
        if not reservation_id or type(refund_count) is not int or refund_count < 0:
            raise ValueError("Invalid manual quota reconciliation input")
        collection = await self.get_collection()
        record = await collection.find_one(
            {'_id': user_id, 'quota_delivery_ledger': {
                '$elemMatch': {'id': reservation_id, 'status': 'uncertain'}
            }},
            {'quota_delivery_ledger': 1}
        )
        if not record:
            return False
        entry = next((
            item for item in record.get('quota_delivery_ledger', [])
            if item.get('id') == reservation_id and item.get('status') == 'uncertain'
        ), None)
        if not entry or refund_count > entry['amount'] - entry.get('confirmed_count', 0):
            return False
        selector = {
            '_id': user_id,
            'quota_delivery_ledger': {'$elemMatch': {
                'id': reservation_id, 'day': entry['day'], 'status': 'uncertain'
            }}
        }
        update = {'$set': {
            'quota_delivery_ledger.$.status': 'settled',
            'quota_delivery_ledger.$.refund_count': refund_count,
            'quota_delivery_ledger.$.manually_resolved_at': datetime.now(UTC),
        }}
        if refund_count:
            selector['last_retrieval_date'] = entry['day']
            selector['daily_retrieval_count'] = {'$gte': refund_count}
            update['$inc'] = {'daily_retrieval_count': -refund_count}
        result = await self.db_pool.execute_with_retry(
            collection.update_one, selector, update
        )
        if not result.modified_count:
            return False
        await self.cache_invalidator.invalidate_user_data(user_id)
        await self.cache_invalidator.invalidate_user_stats()
        return True

    async def release_quota(self, user_id: int, count: int) -> bool:
        """Refund only once for ledger-enabled reservations.

        Legacy plain integers and PH-021 day-tagged values without tokens
        retain their old guarded update. New tokenized values mark a
        reservation settled and refund in one MongoDB user-document write.
        """
        if count <= 0:
            return True
        token = getattr(count, 'reservation_id', None)
        if token:
            original = getattr(count, 'original_amount', int(count))
            if int(count) > original:
                return False
            return await self.settle_quota_delivery(
                user_id, count, original - int(count)
            )
        day_key = getattr(count, 'quota_day', None) or quota_day_utc().isoformat()
        collection = await self.get_collection()
        result = await self.db_pool.execute_with_retry(
            collection.update_one,
            {
                '_id': user_id,
                'last_retrieval_date': day_key,
                'daily_retrieval_count': {'$gte': int(count)}
            },
            {'$inc': {'daily_retrieval_count': -int(count)}}
        )
        if result.modified_count > 0:
            await self.cache_invalidator.invalidate_user_data(user_id)
            await self.cache_invalidator.invalidate_user_stats()
            return True
        logger.warning("Could not refund %s quota for user %s on %s",
                       count, user_id, day_key)
        return False

    async def can_receive_content(self, user_id: int, owner_id: Optional[int] = None) -> bool:
        """Check status while preserving configured admin/owner exemptions."""
        if is_admin(user_id, _channel_config.get_admin_list() or []) or user_id == owner_id:
            return True
        user = await self.get_user(user_id, use_cache=False)
        return user is not None and user.status != UserStatus.BANNED

    async def can_retrieve_file(self, user_id: int, owner_id: Optional[int] = None) -> Tuple[bool, str]:
        """Check if user can retrieve a file"""
        # Operator policy: configured admins and the explicit owner retain
        # their access bypass. Free/premium mode never exempts ordinary bans.
        if is_admin(user_id, _channel_config.get_admin_list() or []):
            return True, "Admin access"
        if owner_id is not None and user_id == owner_id:
            return True, "Owner access"
        try:
            user = await self.get_user(user_id, use_cache=False)
        except Exception:
            logger.warning("User access check unavailable for %s", user_id, exc_info=True)
            return False, USER_ACCESS_RETRY_MESSAGE
        if user is None:
            # Fail closed on missing/unavailable user state, even when premium
            # is disabled. /start creates the user before delivering links.
            return False, "User not found or unavailable. Please start the bot again."
        if user.status == UserStatus.BANNED:
            return False, f"User banned: {user.ban_reason or 'No reason provided'}"

        # Disabling premium removes quota enforcement, never status checks.
        if _feature_config.disable_premium:
            return True, "Unlimited access (Premium disabled)"

        # Check premium status
        is_premium, premium_msg = await self.check_and_update_premium_status(user)
        if is_premium:
            return True, premium_msg

        # Check daily limit for non-premium users
        today = quota_day_utc()
        if user.last_retrieval_date != today:
            # New day, reset count
            return True, f"Daily limit: 0/{self.daily_limit}"

        if user.daily_retrieval_count >= self.daily_limit:
            return False, f"Daily limit reached ({self.daily_limit}/{self.daily_limit})"

        remaining = self.daily_limit - user.daily_retrieval_count
        return True, f"Daily limit: {user.daily_retrieval_count}/{self.daily_limit} (Remaining: {remaining})"

    async def get_user_stats(self) -> Dict[str, Any]:
        """Get user statistics"""
        cache_key = CacheKeyGenerator.user_stats()
        cached = await self.cache.get(cache_key)
        if isinstance(cached, dict):
            return cached
        if cached is not None:
            await self.cache_invalidator.invalidate_user_stats()
        active_premium_match = {
            "is_premium": True,
            "status": {"$ne": UserStatus.BANNED.value},
            "$expr": {
                "$gt": ["$premium_expiry_normalized", "$$NOW"]
            },
        }
        pipeline = [
            {"$addFields": {
                "premium_expiry_normalized": {
                    "$convert": {
                        "input": "$premium_expiry_date",
                        "to": "date",
                        "onError": None,
                        "onNull": None,
                    }
                }
            }},
            {"$facet": {
                "total": [{"$count": "count"}],
                "premium": [
                    {"$match": active_premium_match},
                    {"$count": "count"}
                ],
                "next_premium_expiry": [
                    {"$match": active_premium_match},
                    {"$sort": {"premium_expiry_normalized": 1}},
                    {"$limit": 1},
                    {"$project": {
                        "_id": 0,
                        "premium_expiry_normalized": 1,
                    }},
                ],
                "banned": [
                    {"$match": {"status": UserStatus.BANNED.value}},
                    {"$count": "count"}
                ],
                "active_today": [
                    {"$match": {
                        "last_retrieval_date": quota_day_utc().isoformat()
                    }},
                    {"$count": "count"}
                ]
            }}
        ]

        results = await self.aggregate(pipeline, limit=None)  # Stats need unlimited results
        if results:
            facets = results[0]
            stats = {
                'total': facets['total'][0]['count'] if facets['total'] else 0,
                'premium': facets['premium'][0]['count'] if facets['premium'] else 0,
                'banned': facets['banned'][0]['count'] if facets['banned'] else 0,
                'active_today': facets['active_today'][0]['count'] if facets['active_today'] else 0,
            }
            cache_ttl = self.ttl.USER_STATS
            # active_today is a UTC-day scoped facet. Do not serve it from
            # yesterday's cache after the UTC rollover, even if the normal
            # stats TTL has not elapsed.
            now_utc = datetime.now(UTC)
            next_utc_midnight = datetime.combine(
                quota_day_utc(now_utc) + timedelta(days=1),
                datetime.min.time(), tzinfo=UTC
            )
            cache_ttl = min(
                cache_ttl, max(1, int((next_utc_midnight - now_utc).total_seconds()))
            )
            next_expiries = facets.get('next_premium_expiry') or []
            if next_expiries:
                next_expiry = next_expiries[0].get(
                    'premium_expiry_normalized'
                )
                if next_expiry:
                    next_expiry = normalize_expiry_date(next_expiry)
                    seconds_until_expiry = int(
                        (next_expiry - datetime.now(UTC)).total_seconds()
                    )
                    if seconds_until_expiry > 0:
                        cache_ttl = min(cache_ttl, seconds_until_expiry)
            await self.cache.set(cache_key, stats, expire=max(1, cache_ttl))
            return stats
        return {'total': 0, 'premium': 0, 'banned': 0, 'active_today': 0}

    async def cleanup_expired_premium(self) -> dict:
        """
        Cleanup expired premium subscriptions.
        Uses batch_check_premium_status for consistent timezone-aware validation.

        Returns:
            dict with 'expired_count', 'checked_count', 'still_active_count'
        """
        result = {
            'expired_count': 0,
            'checked_count': 0,
            'still_active_count': 0
        }

        try:
            # Get all premium users
            # Read IDs without constructing User DTOs: one malformed legacy
            # expiry must not prevent cleanup for every other subscriber.
            collection = await self.get_collection()
            premium_users = await self.db_pool.execute_with_retry(
                collection.find({'is_premium': True}, {'_id': 1}).to_list,
                length=None,
            )
            if not premium_users:
                return result

            user_ids = [u['_id'] for u in premium_users]
            result['checked_count'] = len(user_ids)

            # Use batch_check_premium_status for consistent validation
            # This handles timezone normalization and auto-expires invalid users
            status_map = await self.batch_check_premium_status(user_ids)

            # Count results
            for user_id, (is_valid, message) in status_map.items():
                if is_valid:
                    result['still_active_count'] += 1
                else:
                    result['expired_count'] += 1

            logger.info(
                f"Premium cleanup: checked={result['checked_count']}, "
                f"expired={result['expired_count']}, active={result['still_active_count']}"
            )

            return result

        except Exception as e:
            logger.error(f"Error in cleanup_expired_premium: {e}")
            return result

    async def track_request(self, user_id: int, user_name: Optional[str] = "Unknown") -> Tuple[bool, str, bool, bool]:
        """
        Track a user request and apply limits
        Returns: (is_allowed, message, should_ban, should_log_warning)
        """
        if is_admin(user_id, _channel_config.get_admin_list() or []):
            return True, "Admin access", False, False
        user = await self.get_user(user_id, use_cache=False)
        if not user:
            # Create user if doesn't exist
            await self.create_user(user_id, user_name)
            user = await self.get_user(user_id, use_cache=False)

        if user and user.status == UserStatus.BANNED:
            return (
                False,
                ErrorMessageFormatter.format_access_denied(
                    html.escape(user.ban_reason or "You have been banned from using this bot.")
                ),
                False,
                False
            )

        # Get settings from config - use settings to avoid circular import
        REQUEST_PER_DAY = _feature_config.request_per_day
        REQUEST_WARNING_LIMIT = _feature_config.request_warning_limit

        today = quota_day_utc()
        today_str = today.isoformat()

        # Use validator utility for premium check
        user_premium_valid = is_premium_valid(user.is_premium, user.premium_expiry_date)

        if (
                _feature_config.request_only_for_premium
                and not _feature_config.disable_premium
                and not user_premium_valid
        ):
            return (
                False,
                "Only premium users can use this feature. Use /plans to see available plans.",
                False,
                False  # Don't log as warning - this is not abuse
            )

        # Check if user has warnings that should be reset (30 days old)
        if user.warning_count > 0 and user.last_warning_date:
            days_since_warning = (datetime.now(UTC) - user.last_warning_date).days
            if days_since_warning >= 30:
                await self.reset_warnings(user_id)
                user.warning_count = 0
                user.last_warning_date = None

        collection = await self.get_collection()

        async def record_allowed_request():
            """Atomically consume one request slot, resetting only on a new day."""
            return await self.db_pool.execute_with_retry(
                collection.find_one_and_update,
                {
                    '_id': user_id,
                    'status': {'$ne': UserStatus.BANNED.value},
                    'warning_count': {'$lt': REQUEST_WARNING_LIMIT},
                    '$or': [
                        {'last_request_date': {'$ne': today_str}},
                        {
                            'last_request_date': today_str,
                            'daily_request_count': {'$lt': REQUEST_PER_DAY}
                        }
                    ]
                },
                [{
                    '$set': {
                        'daily_request_count': {
                            '$cond': [
                                {'$eq': ['$last_request_date', today_str]},
                                {'$add': [{'$ifNull': ['$daily_request_count', 0]}, 1]},
                                1
                            ]
                        },
                        'last_request_date': today_str,
                        'total_requests': {'$add': [{'$ifNull': ['$total_requests', 0]}, 1]},
                        'updated_at': datetime.now(UTC)
                    }
                }],
                return_document=True
            )

        recorded = await record_allowed_request()
        if recorded:
            await self.cache_invalidator.invalidate_user_data(user_id)
            daily_count = recorded.get('daily_request_count', 1)
            remaining = max(0, REQUEST_PER_DAY - daily_count)
            return True, f"Request recorded ({daily_count}/{REQUEST_PER_DAY}). {remaining} requests remaining today.", False, False

        # The allowance guard failed. Read the current database state rather
        # than the potentially stale cached object before deciding whether this
        # request should create a warning.
        fresh_user = await self.find_by_id(user_id, use_cache=False)
        if not fresh_user:
            return False, "Unable to record request. Please try again.", False, False

        if fresh_user.status == UserStatus.BANNED or fresh_user.warning_count >= REQUEST_WARNING_LIMIT:
            return False, f"You have been banned for exceeding warning limit ({REQUEST_WARNING_LIMIT} warnings)", True, False

        # If a concurrent request changed the day/count but did not fill the
        # allowance, retry the guarded consume once.
        if fresh_user.last_request_date != today or fresh_user.daily_request_count < REQUEST_PER_DAY:
            recorded = await record_allowed_request()
            if recorded:
                await self.cache_invalidator.invalidate_user_data(user_id)
                daily_count = recorded.get('daily_request_count', 1)
                remaining = max(0, REQUEST_PER_DAY - daily_count)
                return True, f"Request recorded ({daily_count}/{REQUEST_PER_DAY}). {remaining} requests remaining today.", False, False

        warning_time = datetime.now(UTC)
        warned = await self.db_pool.execute_with_retry(
            collection.find_one_and_update,
            {
                '_id': user_id,
                'last_request_date': today_str,
                'daily_request_count': {'$gte': REQUEST_PER_DAY},
                'warning_count': {'$lt': REQUEST_WARNING_LIMIT}
            },
            {
                '$inc': {'warning_count': 1},
                '$set': {
                    'last_warning_date': warning_time,
                    'updated_at': warning_time
                }
            },
            return_document=True
        )

        await self.cache_invalidator.invalidate_user_data(user_id)
        if not warned:
            latest_user = await self.find_by_id(user_id, use_cache=False)
            if latest_user and latest_user.warning_count >= REQUEST_WARNING_LIMIT:
                return False, f"You have been banned for exceeding warning limit ({REQUEST_WARNING_LIMIT} warnings)", True, False
            return False, "Request limit changed. Please try again.", False, False

        warning_count = warned.get('warning_count', 0)
        if warning_count >= REQUEST_WARNING_LIMIT:
            return False, f"You have been banned for exceeding warning limit ({REQUEST_WARNING_LIMIT} warnings)", True, False

        remaining_warnings = REQUEST_WARNING_LIMIT - warning_count
        warning_message = (
            f"Daily request limit ({REQUEST_PER_DAY}) exceeded! "
            f"Warning {warning_count}/{REQUEST_WARNING_LIMIT}. "
            f"You have {remaining_warnings} warnings left before ban."
        )
        return False, ErrorMessageFormatter.format_warning(warning_message), False, True

    async def reset_warnings(self, user_id: int) -> bool:
        """Reset warnings for a user"""
        update_data = {
            'warning_count': 0,
            'last_warning_date': None,
            'updated_at': datetime.now(UTC)
        }

        success = await self.update(user_id, update_data)
        if success:
            await self.cache_invalidator.invalidate_user_data(user_id)
        return success

    async def get_request_stats(self, user_id: int) -> Dict[str, Any]:
        """Get request statistics for a user"""
        user = await self.get_user(user_id)
        if not user:
            return {
                'exists': False
            }

        # Use settings to avoid circular import
        REQUEST_PER_DAY = _feature_config.request_per_day
        REQUEST_WARNING_LIMIT = _feature_config.request_warning_limit

        today = quota_day_utc()
        daily_count = user.daily_request_count if user.last_request_date == today else 0

        # Calculate warning reset time
        warning_reset_in = None
        if user.warning_count > 0 and user.last_warning_date:
            days_since_warning = (datetime.now(UTC) - user.last_warning_date).days
            warning_reset_in = max(0, 30 - days_since_warning)

        return {
            'exists': True,
            'daily_requests': daily_count,
            'daily_limit': REQUEST_PER_DAY,
            'daily_remaining': max(0, REQUEST_PER_DAY - daily_count),
            'warning_count': user.warning_count,
            'warning_limit': REQUEST_WARNING_LIMIT,
            'warnings_remaining': max(0, REQUEST_WARNING_LIMIT - user.warning_count),
            'total_requests': user.total_requests,
            'last_request_date': user.last_request_date,
            'last_warning_date': user.last_warning_date,
            'warning_reset_in_days': warning_reset_in,
            'is_at_limit': daily_count >= REQUEST_PER_DAY,
            'is_warned': user.warning_count > 0
        }

    async def auto_ban_for_request_abuse(self, user_id: int) -> Tuple[bool, Optional[User]]:
        """Auto-ban user for request abuse"""
        user = await self.get_user(user_id, use_cache=False)
        if not user:
            return False, None
        if (is_admin(user_id, _channel_config.get_admin_list() or [])
                or user.status == UserStatus.BANNED
                or user.warning_count < _feature_config.request_warning_limit):
            return False, user

        updated = await self._write_ban(
            user_id, 'Over request warning limit', min_warnings=_feature_config.request_warning_limit,
        )
        return updated is not None, updated or user

    async def reset_daily_counters(self) -> int:
        """Deprecated compatibility API: daily quota rollover is lazy and atomic.

        PH-021: Never bulk-zero the entire users collection. Doing so after
        some requests have already reserved quota for the new UTC day allows
        extra usage and can erase in-flight reservations. The read/consume
        paths compare last_*_date against UTC today and reset *per user*
        atomically on the next guarded update. No migration required.
        """
        logger.debug("Daily quota counters roll over per user; bulk reset skipped")
        return 0
