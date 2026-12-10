"""
AI Kill Switch Protocol — Unit Tests: Alert dispatcher

Covers the logging leak (staff phone numbers and emails written to logs on
failure) and dispatch to unconfigured channels. No network calls.
"""

import logging

import pytest

from integrations import alert_dispatcher as ad

PHONE = "+15555550123"
EMAIL = "cmio@example.org"


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(ad, "PAGERDUTY_ROUTING_KEY", "pd-key")
    monkeypatch.setattr(ad, "SIEM_SYSLOG_ENDPOINT", "https://siem.example.org/ingest")
    monkeypatch.setattr(ad, "EMAIL_API_ENDPOINT", "https://mail.example.org/send")
    monkeypatch.setattr(ad, "SMS_API_ENDPOINT", "https://sms.example.org/send")
    for name in ("CMIO_PHONE", "CIO_PHONE"):
        monkeypatch.setattr(ad, name, PHONE)
    for name in ("CMIO_EMAIL", "CIO_EMAIL", "LEGAL_EMAIL", "EHR_LIAISON_EMAIL"):
        monkeypatch.setattr(ad, name, EMAIL)


@pytest.fixture
def failing_post(monkeypatch):
    calls = []

    def boom(url, json=None, timeout=None):
        calls.append(url)
        raise ad.requests.ConnectionError(f"cannot reach {url} for {json}")

    monkeypatch.setattr(ad.requests, "post", boom)
    return calls


@pytest.fixture
def ok_post(monkeypatch):
    calls = []

    class R:
        status_code = 202

    def ok(url, json=None, timeout=None):
        calls.append(url)
        return R()

    monkeypatch.setattr(ad.requests, "post", ok)
    return calls


class TestNoContactDetailsInLogs:
    def test_failed_sends_do_not_log_phone_or_email(self, configured, failing_post, caplog):
        with caplog.at_level(logging.DEBUG, logger="aksp.alert_dispatcher"):
            results = ad.dispatch_halt_alert(2, "twn-001", "AT-004", "drift")
        assert results["cmio_sms"] == "failed"
        assert results["cmio_email"] == "failed"
        assert PHONE not in caplog.text
        assert EMAIL not in caplog.text

    def test_failure_log_names_channel_and_recipient_role(self, configured, failing_post, caplog):
        with caplog.at_level(logging.ERROR, logger="aksp.alert_dispatcher"):
            ad.dispatch_halt_alert(0, "twn-001", "AT-004", "drift")
        assert "cmio" in caplog.text
        assert "sms" in caplog.text
        assert "ConnectionError" in caplog.text


class TestUnconfiguredChannels:
    def test_unconfigured_channels_are_skipped_not_posted(self, monkeypatch, ok_post):
        for name in (
            "PAGERDUTY_ROUTING_KEY",
            "SIEM_SYSLOG_ENDPOINT",
            "EMAIL_API_ENDPOINT",
            "SMS_API_ENDPOINT",
        ):
            monkeypatch.setattr(ad, name, "")
        monkeypatch.setattr(ad, "CMIO_PHONE", PHONE)
        monkeypatch.setattr(ad, "CMIO_EMAIL", EMAIL)
        results = ad.dispatch_halt_alert(0, "twn-001", "AT-004", "drift")
        assert ok_post == []
        assert results["pagerduty"] == "skipped:not_configured"
        assert results["siem"] == "skipped:not_configured"
        assert results["cmio_sms"] == "skipped:not_configured"
        assert results["cmio_email"] == "skipped:not_configured"

    def test_missing_recipient_is_skipped(self, configured, monkeypatch, ok_post):
        monkeypatch.setattr(ad, "CMIO_PHONE", "")
        results = ad.dispatch_halt_alert(0, "twn-001", "AT-004", "drift")
        assert results["cmio_sms"] == "skipped:no_recipient"


class TestTierRouting:
    def test_tier_0_notifies_cmio_only(self, configured, ok_post):
        results = ad.dispatch_halt_alert(0, "twn-001", "AT-004", "drift")
        assert set(results) == {"pagerduty", "siem", "cmio_sms", "cmio_email"}
        assert results["cmio_sms"] == "sent:202"

    def test_tier_2_adds_cio_legal_and_ehr_liaison(self, configured, ok_post):
        results = ad.dispatch_halt_alert(2, "twn-001", "AT-004", "drift")
        for key in ("cio_sms", "cio_email", "legal_email", "ehr_liaison_email"):
            assert results[key] == "sent:202"
