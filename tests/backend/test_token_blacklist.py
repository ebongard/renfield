"""Tests for the JWT revocation blacklist — fail-closed behavior (#698, #1797).

An unreachable store must never let a token through (#698) and must never report
it as revoked either (#1797): ``is_blacklisted`` raises ``RevocationCheckUnavailable``
so callers reject with "cannot verify right now" instead of "session over".
"""
import pytest

from services.token_blacklist import RevocationCheckUnavailable, TokenBlacklist


class _Redis:
    def __init__(self, exists_result=None, error=None):
        self._exists_result = exists_result
        self._error = error

    async def exists(self, *_a, **_k):
        if self._error:
            raise self._error
        return self._exists_result


class TestTokenBlacklistFailClosed:
    """The revocation check must FAIL CLOSED when the store is unreachable."""

    @pytest.mark.unit
    async def test_store_unreachable_raises_unavailable(self, monkeypatch):
        """#698 + #1797: no client → neither "valid" (False) nor "revoked" (True)."""
        tb = TokenBlacklist()

        def _boom():
            raise ConnectionError("redis unreachable")

        monkeypatch.setattr(tb, "_get_redis", _boom)
        with pytest.raises(RevocationCheckUnavailable):
            await tb.is_blacklisted("any-jti")

    @pytest.mark.unit
    async def test_error_on_exists_raises_unavailable(self, monkeypatch):
        """Same when the query itself fails (mid-request Redis drop, timeout)."""
        tb = TokenBlacklist()
        monkeypatch.setattr(tb, "_get_redis", lambda: _Redis(error=TimeoutError("timed out")))
        with pytest.raises(RevocationCheckUnavailable):
            await tb.is_blacklisted("any-jti")

    @pytest.mark.unit
    @pytest.mark.parametrize(("exists_result", "expected"), [(1, True), (0, False)])
    async def test_reachable_store_answers_revoked_or_not(self, monkeypatch, exists_result, expected):
        """Negative control: a reachable store still answers plainly."""
        tb = TokenBlacklist()
        monkeypatch.setattr(tb, "_get_redis", lambda: _Redis(exists_result=exists_result))
        assert await tb.is_blacklisted("any-jti") is expected
