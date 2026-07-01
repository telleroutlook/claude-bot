#!/usr/bin/env python3
"""
Tests for issue #124: dual-channel fault tolerance in notification system.

Acceptance criteria:
1. Consecutive failures on a notification channel trip a circuit breaker.
2. A circuit-broken channel is skipped during notify().
3. Successful sends reset the channel's failure counter.
4. After the cooldown period, the channel auto-recovers.
5. Notifications still go through healthy channels when another is paused.
"""
import logging
import os
import time
from unittest import mock
import urllib.error

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _reset_channel_state():
    """Reset all channel circuit-breaker state between tests."""
    import notify as _notify
    _notify._channel_state.clear()


def _set_env(monkeypatch, key, value):
    """Set an environment variable in the notify module."""
    monkeypatch.setenv(key, value)
    import notify as _notify
    import importlib
    importlib.reload(_notify)
    _reset_channel_state()


# ---------------------------------------------------------------------------
# Acceptance 1: Consecutive failures trip circuit breaker
# ---------------------------------------------------------------------------

class TestConsecutiveFailuresTripCircuitBreaker:
    """After N consecutive failures, the channel circuit breaker opens."""

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://feishu.example.com/hook/test")
        monkeypatch.setenv("NOTIFY_CIRCUIT_BREAKER_THRESHOLD", "3")
        monkeypatch.setenv("NOTIFY_CIRCUIT_BREAKER_COOLDOWN", "300")
        # Reload notify with new env
        import notify as _notify
        import importlib
        importlib.reload(_notify)
        _reset_channel_state()
        yield
        _reset_channel_state()

    def test_one_failure_does_not_trip(self):
        """One failure should not trip the circuit breaker."""
        import notify as _notify

        assert not _notify._channel_is_paused("feishu")
        _notify._record_channel_failure("feishu")
        assert not _notify._channel_is_paused("feishu")

    def test_two_failures_do_not_trip(self):
        """Two failures should not trip the circuit breaker."""
        import notify as _notify

        _notify._record_channel_failure("feishu")
        _notify._record_channel_failure("feishu")
        assert not _notify._channel_is_paused("feishu")

    def test_three_failures_trip_breaker(self):
        """Three consecutive failures (threshold=3) trip the circuit breaker."""
        import notify as _notify

        for _ in range(3):
            _notify._record_channel_failure("feishu")

        assert _notify._channel_is_paused("feishu"), "Channel should be paused after 3 failures"

    def test_four_failures_still_paused(self):
        """After tripping, additional failures keep the channel paused."""
        import notify as _notify

        for _ in range(4):
            _notify._record_channel_failure("feishu")

        assert _notify._channel_is_paused("feishu")

    def test_different_channels_independent(self):
        """Failures on one channel do not affect another channel."""
        import notify as _notify

        for _ in range(5):
            _notify._record_channel_failure("feishu")

        assert _notify._channel_is_paused("feishu")
        assert not _notify._channel_is_paused("telegram")


# ---------------------------------------------------------------------------
# Acceptance 2: Circuit-broken channel is skipped during notify()
# ---------------------------------------------------------------------------

class TestCircuitBrokenChannelSkipped:
    """When a channel is circuit-broken, notify() should skip it."""

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://feishu.example.com/hook/test")
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
        monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://webhook.example.com/notify")
        monkeypatch.setenv("NOTIFY_CIRCUIT_BREAKER_THRESHOLD", "2")
        monkeypatch.setenv("NOTIFY_CIRCUIT_BREAKER_COOLDOWN", "600")
        import notify as _notify
        import importlib
        importlib.reload(_notify)
        _reset_channel_state()
        yield
        _reset_channel_state()

    def test_paused_channel_not_called(self):
        """A circuit-broken channel should not receive HTTP requests."""
        import notify as _notify

        # Trip the feishu circuit breaker
        for _ in range(2):
            _notify._record_channel_failure("feishu")
        assert _notify._channel_is_paused("feishu")

        with mock.patch.object(_notify, "_send_feishu_card") as mock_feishu, \
             mock.patch.object(_notify, "_send_telegram") as mock_telegram, \
             mock.patch.object(_notify, "_send_webhook") as mock_webhook:
            _notify.notify("test message")

        mock_feishu.assert_not_called()
        mock_telegram.assert_called_once()
        mock_webhook.assert_called_once()

    def test_notify_merged_skips_paused_feishu(self):
        """notify_merged should skip a circuit-broken Feishu channel."""
        import notify as _notify

        for _ in range(2):
            _notify._record_channel_failure("feishu")

        with mock.patch.object(_notify, "_send_feishu_card") as mock_feishu, \
             mock.patch.object(_notify, "_send_telegram") as mock_telegram, \
             mock.patch.object(_notify, "_send_webhook") as mock_webhook:
            _notify.notify_merged("owner/repo", 1, "title", "42", 1000)

        mock_feishu.assert_not_called()
        mock_telegram.assert_called_once()
        mock_webhook.assert_called_once()

    def test_all_channels_configured_two_paused(self):
        """When 2 of 3 channels are paused, only the healthy one is called."""
        import notify as _notify

        for _ in range(2):
            _notify._record_channel_failure("feishu")
            _notify._record_channel_failure("telegram")

        assert _notify._channel_is_paused("feishu")
        assert _notify._channel_is_paused("telegram")
        assert not _notify._channel_is_paused("webhook")

        with mock.patch.object(_notify, "_send_feishu_card") as mock_feishu, \
             mock.patch.object(_notify, "_send_telegram") as mock_telegram, \
             mock.patch.object(_notify, "_send_webhook") as mock_webhook:
            _notify.notify("test message")

        mock_feishu.assert_not_called()
        mock_telegram.assert_not_called()
        mock_webhook.assert_called_once()


# ---------------------------------------------------------------------------
# Acceptance 3: Successful sends reset the failure counter
# ---------------------------------------------------------------------------

class TestSuccessResetsFailureCounter:
    """A successful send resets the consecutive failure counter."""

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://feishu.example.com/hook/test")
        monkeypatch.setenv("NOTIFY_CIRCUIT_BREAKER_THRESHOLD", "3")
        monkeypatch.setenv("NOTIFY_CIRCUIT_BREAKER_COOLDOWN", "300")
        import notify as _notify
        import importlib
        importlib.reload(_notify)
        _reset_channel_state()
        yield
        _reset_channel_state()

    def test_success_resets_counter(self):
        """After 2 failures, a success resets the counter to 0."""
        import notify as _notify

        _notify._record_channel_failure("feishu")
        _notify._record_channel_failure("feishu")
        assert _notify._get_channel_state("feishu")["consecutive_failures"] == 2

        _notify._record_channel_success("feishu")
        assert _notify._get_channel_state("feishu")["consecutive_failures"] == 0

    def test_success_after_one_failure_allows_more_retries(self):
        """After 2 failures + 1 success, 2 more failures should not trip."""
        import notify as _notify

        _notify._record_channel_failure("feishu")
        _notify._record_channel_failure("feishu")
        _notify._record_channel_success("feishu")
        _notify._record_channel_failure("feishu")
        _notify._record_channel_failure("feishu")

        assert not _notify._channel_is_paused("feishu"), "Should not be paused after interleaved success"

    def test_no_reset_when_counter_is_zero(self):
        """Recording success when counter is already 0 is a no-op."""
        import notify as _notify

        _notify._record_channel_success("feishu")
        assert _notify._get_channel_state("feishu")["consecutive_failures"] == 0


# ---------------------------------------------------------------------------
# Acceptance 4: Channel auto-recovers after cooldown
# ---------------------------------------------------------------------------

class TestChannelAutoRecoversAfterCooldown:
    """After the cooldown period expires, the channel is automatically re-enabled."""

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://feishu.example.com/hook/test")
        monkeypatch.setenv("NOTIFY_CIRCUIT_BREAKER_THRESHOLD", "2")
        monkeypatch.setenv("NOTIFY_CIRCUIT_BREAKER_COOLDOWN", "10")
        import notify as _notify
        import importlib
        importlib.reload(_notify)
        _reset_channel_state()
        yield
        _reset_channel_state()

    def test_still_paused_during_cooldown(self):
        """Channel remains paused during the cooldown window."""
        import notify as _notify

        for _ in range(2):
            _notify._record_channel_failure("feishu")
        assert _notify._channel_is_paused("feishu")

    def test_recovers_after_cooldown(self):
        """Channel recovers after cooldown expires."""
        import notify as _notify

        for _ in range(2):
            _notify._record_channel_failure("feishu")

        # Fast-forward past cooldown
        state = _notify._get_channel_state("feishu")
        state["paused_until"] = time.time() - 1  # expired

        assert not _notify._channel_is_paused("feishu"), "Channel should recover after cooldown"
        assert state["consecutive_failures"] == 0, "Failure counter should reset on recovery"

    def test_recovers_and_can_fail_again(self):
        """After recovery, the channel can fail and re-trip the breaker."""
        import notify as _notify

        # Trip, recover, then fail again
        for _ in range(2):
            _notify._record_channel_failure("feishu")
        state = _notify._get_channel_state("feishu")
        state["paused_until"] = time.time() - 1  # expire cooldown
        assert not _notify._channel_is_paused("feishu")

        # Fail again — should re-trip
        for _ in range(2):
            _notify._record_channel_failure("feishu")
        assert _notify._channel_is_paused("feishu"), "Channel should re-trip after recovery + new failures"


# ---------------------------------------------------------------------------
# Acceptance 5: Notifications go through healthy channels when one is paused
# ---------------------------------------------------------------------------

class TestNotificationsThroughHealthyChannels:
    """When one channel is paused, others still deliver notifications."""

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://feishu.example.com/hook/test")
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
        monkeypatch.setenv("NOTIFY_CIRCUIT_BREAKER_THRESHOLD", "2")
        monkeypatch.setenv("NOTIFY_CIRCUIT_BREAKER_COOLDOWN", "600")
        import notify as _notify
        import importlib
        importlib.reload(_notify)
        _reset_channel_state()
        yield
        _reset_channel_state()

    def test_telegram_receives_when_feishu_paused(self):
        """Telegram should still receive messages when Feishu is circuit-broken."""
        import notify as _notify

        for _ in range(2):
            _notify._record_channel_failure("feishu")

        with mock.patch("notify.urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__ = mock.Mock(return_value=mock.Mock(read=lambda: b'{"code":0}'))
            mock_urlopen.return_value.__exit__ = mock.Mock(return_value=False)

            _notify.notify("test message", feishu_title="Test", feishu_color="blue")

            # Telegram should be called (via _send_telegram), Feishu should be skipped
            calls = [c[0][0].full_url for c in mock_urlopen.call_args_list]
            telegram_calls = [c for c in calls if "telegram.org" in c]
            feishu_calls = [c for c in calls if "feishu.example.com" in c]
            assert len(telegram_calls) == 1, "Telegram should be called"
            assert len(feishu_calls) == 0, "Feishu should be skipped"

    def test_notify_failed_uses_healthy_channel(self):
        """notify_failed should still deliver through healthy channels."""
        import notify as _notify

        for _ in range(2):
            _notify._record_channel_failure("feishu")

        with mock.patch("notify.urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__ = mock.Mock(return_value=mock.Mock(read=lambda: b'{"code":0}'))
            mock_urlopen.return_value.__exit__ = mock.Mock(return_value=False)

            _notify.notify_failed("owner/repo", 42, "title", "test", "reason")

            calls = [c[0][0].full_url for c in mock_urlopen.call_args_list]
            telegram_calls = [c for c in calls if "telegram.org" in c]
            feishu_calls = [c for c in calls if "feishu.example.com" in c]
            assert len(telegram_calls) == 1
            assert len(feishu_calls) == 0


# ---------------------------------------------------------------------------
# Integration: channel failure during actual HTTP call trips breaker
# ---------------------------------------------------------------------------

class TestHttpFailureTripsCircuitBreaker:
    """Real HTTP failures during _send_* calls increment the failure counter."""

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://feishu.example.com/hook/test")
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
        monkeypatch.setenv("NOTIFY_CIRCUIT_BREAKER_THRESHOLD", "3")
        monkeypatch.setenv("NOTIFY_CIRCUIT_BREAKER_COOLDOWN", "300")
        import notify as _notify
        import importlib
        importlib.reload(_notify)
        _reset_channel_state()
        yield
        _reset_channel_state()

    def test_feishu_http_error_increments_counter(self):
        """An HTTP error from Feishu should increment the failure counter."""
        import notify as _notify

        with mock.patch("notify.urllib.request.urlopen", side_effect=urllib.error.URLError("Connection refused")):
            _notify._send_feishu_card("Test", "content", "blue")

        state = _notify._get_channel_state("feishu")
        assert state["consecutive_failures"] == 1

    def test_feishu_three_http_errors_trips_breaker(self):
        """Three consecutive HTTP errors from Feishu trip the circuit breaker."""
        import notify as _notify

        with mock.patch("notify.urllib.request.urlopen", side_effect=urllib.error.URLError("Connection refused")):
            for _ in range(3):
                _notify._send_feishu_card("Test", "content", "blue")

        assert _notify._channel_is_paused("feishu")

    def test_telegram_http_error_increments_counter(self):
        """An HTTP error from Telegram should increment the failure counter."""
        import notify as _notify

        with mock.patch("notify.urllib.request.urlopen", side_effect=urllib.error.URLError("Timeout")):
            _notify._send_telegram("test message")

        state = _notify._get_channel_state("telegram")
        assert state["consecutive_failures"] == 1

    def test_successful_send_resets_after_failures(self):
        """A successful send resets the failure counter even after previous failures."""
        import notify as _notify

        # Two failures
        with mock.patch("notify.urllib.request.urlopen", side_effect=urllib.error.URLError("fail")):
            _notify._send_feishu_card("Test", "content", "blue")
            _notify._send_feishu_card("Test", "content", "blue")

        assert _notify._get_channel_state("feishu")["consecutive_failures"] == 2

        # One success
        with mock.patch("notify.urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__ = mock.Mock(return_value=mock.Mock(read=lambda: b'{"code":0}'))
            mock_urlopen.return_value.__exit__ = mock.Mock(return_value=False)
            _notify._send_feishu_card("Test", "content", "blue")

        assert _notify._get_channel_state("feishu")["consecutive_failures"] == 0


# ---------------------------------------------------------------------------
# _any_channel_available
# ---------------------------------------------------------------------------

class TestAnyChannelAvailable:
    """_any_channel_available returns True if at least one channel is healthy."""

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://feishu.example.com/hook/test")
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
        monkeypatch.setenv("NOTIFY_CIRCUIT_BREAKER_THRESHOLD", "2")
        monkeypatch.setenv("NOTIFY_CIRCUIT_BREAKER_COOLDOWN", "600")
        import notify as _notify
        import importlib
        importlib.reload(_notify)
        _reset_channel_state()
        yield
        _reset_channel_state()

    def test_true_when_all_healthy(self):
        """Returns True when all channels are healthy."""
        import notify as _notify
        assert _notify._any_channel_available()

    def test_true_when_one_healthy(self):
        """Returns True when at least one channel is healthy."""
        import notify as _notify
        for _ in range(2):
            _notify._record_channel_failure("feishu")
        assert _notify._any_channel_available()

    def test_false_when_all_paused(self):
        """Returns False when all channels are circuit-broken."""
        import notify as _notify
        for _ in range(2):
            _notify._record_channel_failure("feishu")
            _notify._record_channel_failure("telegram")
        assert not _notify._any_channel_available()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
