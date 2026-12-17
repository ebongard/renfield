"""
JWT Token Blacklist Service

Redis-based token blacklist for logout/revocation.
Stores JTI (JWT ID) with TTL matching the token's remaining lifetime.
"""
import redis.asyncio as aioredis
from loguru import logger

BLACKLIST_PREFIX = "blacklist:"


class RevocationCheckUnavailable(Exception):
    """The revocation store could not be asked, so a token's status is UNKNOWN.

    Not "revoked" and not "valid": callers must reject the request (fail closed)
    but must not tell the client its session is over. REST answers 503, so the
    frontend keeps the session and the next request after the outage succeeds
    (#1797). Before, a Redis blip answered 401 and logged every user out.
    """


class TokenBlacklist:
    """Redis-backed JWT token blacklist."""

    def _get_redis(self) -> aioredis.Redis:
        # Shared process-wide pooled client (services.redis_client), closed by
        # lifecycle.close_redis() on shutdown — mirrors login_lockout, which
        # documents why: a PRIVATE from_url client here was never closed and
        # leaked its pool past shutdown (flagged in the 2026-08-20 test-rot
        # sweep). Kept as an instance method: tests patch this seam.
        from services.redis_client import get_redis

        return get_redis()

    async def add(self, jti: str, ttl_seconds: int) -> bool:
        """
        Blacklist a token JTI.

        Args:
            jti: The JWT ID to blacklist
            ttl_seconds: Time-to-live in seconds (token's remaining lifetime)

        Returns:
            True if the revocation was persisted (or was a no-op because the token
            had already expired, ttl<=0), False if the write FAILED (Redis
            unreachable). Security audit M6: callers (logout) must not report
            success when the revocation could not be persisted — otherwise the
            token silently resurrects once Redis recovers.
        """
        if ttl_seconds <= 0:
            return True
        try:
            redis = self._get_redis()
            await redis.setex(f"{BLACKLIST_PREFIX}{jti}", ttl_seconds, "1")
            return True
        except Exception as e:
            logger.error(f"Failed to blacklist token: {e}")
            return False

    async def is_blacklisted(self, jti: str) -> bool:
        """
        Check if a token JTI is blacklisted.

        Args:
            jti: The JWT ID to check

        Returns:
            True if the token has been revoked, False if it has not.

        Raises:
            RevocationCheckUnavailable: the store could not be asked. Fail CLOSED
            (#698): an unverifiable token is never honoured, but it is not
            reported as revoked either (#1797) — the caller rejects the request
            as "cannot verify right now".
        """
        try:
            redis = self._get_redis()
            return await redis.exists(f"{BLACKLIST_PREFIX}{jti}") > 0
        except Exception as e:
            logger.error(f"Token blacklist check failed — rejecting as unverifiable: {e}")
            raise RevocationCheckUnavailable(str(e)) from e


# Singleton instance
token_blacklist = TokenBlacklist()
