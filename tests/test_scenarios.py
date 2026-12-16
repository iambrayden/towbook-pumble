"""The scenarios the specification requires, run end to end against the mock adapter."""
import asyncio
from decimal import Decimal

import httpx
import pytest

from ridgeline_dispatch.adapters.base import CallStatus, Kind, OfferStatus
from ridgeline_dispatch.engine import SyncEngine
from ridgeline_dispatch.models import Record
from ridgeline_dispatch.notify.pumble import PumbleClient
from ridgeline_dispatch.workers import OutboxSender, Poller

from .conftest import baseline, events, outbox

FINANCIAL_WORDS = ("Towbook payout", "Company share", "Driver rate", "Previous payout")


def types(db):
    return [e.event_type for e in events(db) if e.event_type != "initial_sync"]


def assert_driver_channels_clean(db):
    for m in outbox(db):
        if m.audience == "driver":
            for word in FINANCIAL_WORDS:
                assert word not in m.text, f"{word!r} leaked into #{m.channel}"


async def test_initial_sync_does_not_flood(poller, mock, db):
    for _ in range(25):
        mock.add_offer()
    for _ in range(10):
        mock.add_call(manual=True)
    await baseline(poller)
    msgs = outbox(db)
    assert [m.channel for m in msgs] == ["dispatch-admin"]
    assert "not posted" in msgs[0].text
    await poller.poll_once()
    assert len(outbox(db)) == 1


async def test_initial_sync_window_posts_only_recent_open_records(poller, mock, db, store):
    store.set("initial_sync_post_window_minutes", 10)
    mock.add_offer()
    mock.add_offer(status=OfferStatus.EXPIRED)
    await baseline(poller)
    assert types(db) == ["offer_received"]


async def test_never_awarded_offer_expires(poller, mock, db):
    await baseline(poller)
    offer = mock.add_offer(payout="140.00")
    await poller.poll_once()
    mock.set_offer_status(offer.source_id, OfferStatus.EXPIRED)
    await poller.poll_once()
    assert types(db) == ["offer_received", "offer_expired"]
    missed = outbox(db, "missed-calls")
    assert len(missed) == 1 and "Offer expired" in missed[0].text
    assert "offer_awarded" not in types(db)


async def test_offer_first_seen_already_expired_is_still_reported(poller, mock, db):
    await baseline(poller)
    mock.add_offer(status=OfferStatus.EXPIRED)
    await poller.poll_once()
    assert types(db) == ["offer_expired"]
    assert "first seen" in outbox(db, "missed-calls")[0].text


async def test_declined_offer(poller, mock, db):
    await baseline(poller)
    offer = mock.add_offer()
    await poller.poll_once()
    mock.set_offer_status(offer.source_id, OfferStatus.DECLINED)
    await poller.poll_once()
    assert types(db)[-1] == "offer_declined"
    assert outbox(db, "missed-calls")


async def test_accepted_is_not_awarded_until_confirmed(poller, mock, db):
    await baseline(poller)
    offer = mock.add_offer(payout="200.00")
    await poller.poll_once()
    mock.set_offer_status(offer.source_id, OfferStatus.ACCEPTED)
    await poller.poll_once()
    for _ in range(3):
        await poller.poll_once()
    assert types(db) == ["offer_received", "offer_accepted"]
    update = outbox(db, "call-updates")[-1].text
    assert "waiting for award confirmation" in update
    with db.session() as s:
        assert s.query(Record).filter_by(source_id=offer.source_id).one().status == "accepted"

    mock.set_offer_status(offer.source_id, OfferStatus.AWARDED)
    mock.add_call(linked_offer=offer.source_id, manual=False)
    await poller.poll_once()
    assert types(db)[-2:] == ["offer_awarded", "call_created"]
    assert "confirmed by Towbook" in outbox(db, "dispatch")[-2].text


async def test_accepted_then_not_awarded(poller, mock, db):
    await baseline(poller)
    offer = mock.add_offer()
    await poller.poll_once()
    mock.set_offer_status(offer.source_id, OfferStatus.ACCEPTED)
    await poller.poll_once()
    mock.set_offer_status(offer.source_id, OfferStatus.NOT_AWARDED)
    await poller.poll_once()
    assert types(db) == ["offer_received", "offer_accepted", "offer_not_awarded"]
    assert "Offer not awarded" in outbox(db, "missed-calls")[-1].text


async def test_offer_disappearing_is_reported_without_guessing(poller, mock, db):
    await baseline(poller)
    offer = mock.add_offer()
    await poller.poll_once()
    mock.remove_offer(offer.source_id)
    await poller.poll_once()
    assert types(db)[-1] == "offer_unlisted"
    text = outbox(db, "missed-calls")[-1].text
    assert "outcome not reported" in text
    assert "expired" not in text.lower() and "awarded" not in text.lower()


async def test_manual_call(poller, mock, db):
    await baseline(poller)
    call = mock.add_call(manual=True, payout="95.00")
    await poller.poll_once()
    assert types(db) == ["manual_call_created"]
    assert "New manual call" in outbox(db, "dispatch")[0].text
    mock.set_call_status(call.source_id, CallStatus.ENROUTE)
    await poller.poll_once()
    mock.set_call_status(call.source_id, CallStatus.COMPLETED)
    await poller.poll_once()
    assert types(db) == ["manual_call_created", "call_status_changed", "call_completed"]
    assert outbox(db, "completed-calls")


async def test_duplicate_detection(poller, mock, db, engine, store):
    await baseline(poller)
    mock.add_offer()
    for _ in range(5):
        await poller.poll_once()
    assert types(db) == ["offer_received"]
    restarted = Poller(store, SyncEngine(store), adapter_override=mock)
    await restarted.poll_once()
    assert types(db) == ["offer_received"]
    with db.session() as s:
        assert engine.emit(s, "offer_received", events(db, "offer_received")[0].dedup_key, "x") is None
    assert len(outbox(db, "dispatch")) == 1


async def test_payout_change_recalculates_and_republishes(poller, mock, db):
    await baseline(poller)
    offer = mock.add_offer(payout="100.00")
    await poller.poll_once()
    mock.set_payout(Kind.OFFER, offer.source_id, "150.00")
    await poller.poll_once()
    assert types(db) == ["offer_received", "payout_changed"]
    with db.session() as s:
        row = s.query(Record).filter_by(source_id=offer.source_id).one()
        assert (row.payout, row.driver_pay, row.company_share) == ("150.00", "97.50", "52.50")
    driver_msg = outbox(db, "call-updates")[-1].text
    assert "Driver pay: $97.50" in driver_msg and "Previous driver pay: $65.00" in driver_msg
    assert "150" not in driver_msg and "52.50" not in driver_msg
    admin_msg = outbox(db, "dispatch-admin")[-1].text
    assert "Towbook payout: $150.00" in admin_msg and "Company share: $52.50" in admin_msg
    assert "Previous payout: $100.00" in admin_msg
    assert_driver_channels_clean(db)


async def test_commission_rate_change_applies_to_new_payouts(poller, mock, db, store):
    await baseline(poller)
    store.set("driver_commission_percent", "70")
    mock.add_offer(payout="100.00")
    await poller.poll_once()
    assert "Driver pay: $70.00" in outbox(db, "dispatch")[-1].text


async def test_missing_payout_shows_pending(poller, mock, db):
    await baseline(poller)
    offer = mock.add_offer(payout=None)
    await poller.poll_once()
    for m in outbox(db):
        if m.event_id == events(db, "offer_received")[0].id:
            assert "$0.00" not in m.text
            assert "Driver pay: Pending" in m.text
    admin = outbox(db, "dispatch-admin")[-1].text
    assert "Towbook payout: Pending" in admin and "Company share: Pending" in admin
    with db.session() as s:
        row = s.query(Record).filter_by(source_id=offer.source_id).one()
        assert row.payout is None and row.driver_pay is None and row.company_share is None
    mock.set_payout(Kind.OFFER, offer.source_id, "88.00")
    await poller.poll_once()
    assert "Driver pay: $57.20" in outbox(db, "call-updates")[-1].text
    assert "Previous driver pay: Pending" in outbox(db, "call-updates")[-1].text


async def test_driver_channels_never_carry_financials(poller, mock, db):
    await baseline(poller)
    for p in ("123.45", None, "999.99"):
        o = mock.add_offer(payout=p)
        await poller.poll_once()
        mock.set_offer_status(o.source_id, OfferStatus.ACCEPTED)
        await poller.poll_once()
        mock.set_offer_status(o.source_id, OfferStatus.AWARDED)
        c = mock.add_call(linked_offer=o.source_id, manual=False)
        await poller.poll_once()
        mock.set_payout(Kind.CALL, c.source_id, "300.00")
        mock.set_call_status(c.source_id, CallStatus.COMPLETED)
        await poller.poll_once()
    assert_driver_channels_clean(db)
    assert any(m.audience == "admin" and "Company share" in m.text for m in outbox(db))


async def test_single_channel_mode_driver_audience(poller, mock, db, store):
    store.set("single_channel_mode", True)
    store.set_secret("webhook:single", "https://hooks.example.test/single")
    await baseline(poller)
    o = mock.add_offer(payout="100.00")
    await poller.poll_once()
    mock.set_payout(Kind.OFFER, o.source_id, "120.00")
    await poller.poll_once()
    msgs = [m for m in outbox(db) if m.channel != "dispatch-admin" or m.event_id != events(db)[0].id]
    assert {m.channel for m in msgs} == {"single"}
    assert_driver_channels_clean(db)


async def test_disabled_channel_gets_nothing(poller, mock, db, store):
    channels = store.get("channels")
    channels["dispatch"]["enabled"] = False
    store.set("channels", channels)
    await baseline(poller)
    mock.add_offer()
    await poller.poll_once()
    assert outbox(db, "dispatch") == []
    assert outbox(db, "dispatch-admin")


async def test_simultaneous_offers(poller, mock, db):
    await baseline(poller)
    offers = [mock.add_offer(payout=str(100 + i)) for i in range(6)]
    await poller.poll_once()
    assert types(db) == ["offer_received"] * 6
    assert len(outbox(db, "dispatch")) == 6
    for o in offers[:3]:
        mock.set_offer_status(o.source_id, OfferStatus.ACCEPTED)
    for o in offers[3:]:
        mock.set_offer_status(o.source_id, OfferStatus.EXPIRED)
    await poller.poll_once()
    assert types(db).count("offer_accepted") == 3 and types(db).count("offer_expired") == 3


async def test_auth_expiry_alerts_once_and_recovers(poller, mock, db):
    await baseline(poller)
    mock.fail_auth = True
    delays = [await poller.poll_once() for _ in range(4)]
    assert poller.state == "auth_expired"
    assert len(events(db, "integration_auth_expired")) == 1
    assert delays[1] > delays[0]
    assert "sign-in" in outbox(db, "dispatch-errors")[0].text.lower()
    mock.fail_auth = False
    mock.add_offer()
    await poller.poll_once()
    assert poller.state == "ok"
    assert len(events(db, "integration_recovered")) == 1
    assert types(db)[-2:] == ["offer_received", "integration_recovered"]


async def test_network_interruption_backoff_and_recovery(poller, mock, db, store):
    store.set("poll_interval_seconds", 5)
    await baseline(poller)
    mock.fail_network = 5
    delays = [await poller.poll_once() for _ in range(5)]
    assert poller.state == "unavailable"
    assert delays[0] < delays[2] < delays[4]
    assert all(d <= 305 for d in delays)
    assert len(events(db, "integration_unavailable")) == 1
    offer = mock.add_offer()
    await poller.poll_once()
    assert poller.state == "ok" and poller.consecutive_failures == 0
    assert events(db, "integration_recovered")
    assert offer.source_id in outbox(db, "dispatch")[-1].text


async def test_short_blip_below_threshold_is_silent(poller, mock, db):
    await baseline(poller)
    mock.fail_network = 1
    await poller.poll_once()
    await poller.poll_once()
    assert not events(db, "integration_unavailable") and not events(db, "integration_recovered")


async def test_webhook_failure_retries_then_succeeds(poller, mock, db, sender, pumble):
    await baseline(poller)
    mock.add_offer()
    await poller.poll_once()
    pumble.responses = [(500, {}), (500, {})] * 10
    await sender.send_due()
    pending = [m for m in outbox(db) if m.status == "pending"]
    assert pending and all(m.attempts == 1 and m.last_error for m in pending)
    with db.session() as s:
        from sqlalchemy import update
        from ridgeline_dispatch.models import OutboxMessage
        s.execute(update(OutboxMessage).values(next_attempt_at=OutboxMessage.created_at))
    pumble.responses = []
    await sender.send_due()
    assert all(m.status == "sent" for m in outbox(db))


async def test_webhook_rate_limit_respects_retry_after(poller, mock, db, sender, pumble):
    await baseline(poller)
    mock.add_offer()
    await poller.poll_once()
    pumble.responses = [(429, {"Retry-After": "120"})]
    await sender.send_due(limit=1)
    m = outbox(db)[0]
    gap = (m.next_attempt_at - m.created_at).total_seconds()
    assert m.status == "pending" and gap >= 115


async def test_webhook_permanent_failure_goes_dead_and_alerts(poller, mock, db, sender, pumble, store):
    store.set("max_send_attempts", 2)
    await baseline(poller)
    mock.add_offer()
    await poller.poll_once()
    from sqlalchemy import update
    from ridgeline_dispatch.models import OutboxMessage
    pumble.responses = [(500, {})] * 50
    for _ in range(3):
        await sender.send_due()
        with db.session() as s:
            s.execute(update(OutboxMessage).where(OutboxMessage.status == "pending").values(next_attempt_at=OutboxMessage.created_at))
    dead = [m for m in outbox(db) if m.status == "dead"]
    assert dead
    assert len(events(db, "delivery_failed")) == len([m for m in dead if m.channel != "dispatch-errors"])


async def test_network_error_to_pumble_is_retryable(store, engine, db, poller, mock):
    def boom(request):
        raise httpx.ConnectError("down")

    sender = OutboxSender(store, engine, PumbleClient(transport=httpx.MockTransport(boom)))
    await baseline(poller)
    await sender.send_due()
    m = outbox(db)[0]
    assert m.status == "pending" and "Network error" in m.last_error


async def test_restart_resumes_pending_outbox(poller, mock, db, store, pumble):
    await baseline(poller)
    mock.add_offer()
    mock.add_offer()
    await poller.poll_once()
    assert all(m.status == "pending" for m in outbox(db))
    sender2 = OutboxSender(store, SyncEngine(store), PumbleClient(transport=httpx.MockTransport(pumble.handler)))
    await sender2.send_due()
    assert all(m.status == "sent" for m in outbox(db))
    poller2 = Poller(store, SyncEngine(store), adapter_override=mock)
    await poller2.poll_once()
    assert len(events(db, "initial_sync")) == 1
    assert types(db) == ["offer_received", "offer_received"]
    assert len(pumble.posts) == len(outbox(db))


async def test_mentions_are_neutralized(poller, mock, db):
    await baseline(poller)
    mock.add_offer(account="@channel <!everyone> Club\x07")
    await poller.poll_once()
    text = outbox(db, "dispatch")[0].text
    assert "@channel" not in text and "<!" not in text and "\x07" not in text


async def test_run_loop_stops_gracefully(poller, mock):
    task = asyncio.create_task(poller.run())
    await asyncio.sleep(0.05)
    poller.stop()
    await asyncio.wait_for(task, timeout=2)
