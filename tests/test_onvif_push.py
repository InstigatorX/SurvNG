"""Exercise the worker and bundled WS-Notification bindings without a camera."""
import asyncio
import socket
import threading
import time
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.client import BadStatusLine, HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import onvif
import pytest
import zeep
from lxml import etree
from requests import Response
from zeep.exceptions import Fault

from survng.app import onvif_events as events
from survng.app.onvif_inspector import OnvifInspector
from survng.app.onvif_push_consumer import _parse_notify
from survng.app.onvif_transport import discovery_camera_class
from survng.app.config import CameraConfig
from survng.app.onvif_push import WSA, subscribe_push

BASE = "http://127.0.0.1:2020/onvif/events"
SOAP = "http://www.w3.org/2003/05/soap-envelope"
WSN = "http://docs.oasis-open.org/wsn/b-2"


class LocalTransport(zeep.Transport):
    def __init__(self, manager, parameters):
        super().__init__()
        self.session.pinned_peer = (socket.AF_INET, ("127.0.0.1", 2020))
        self.manager = manager
        self.parameters = parameters
        self.sent = []

    def load(self, url):
        assert url.startswith("/") or url.startswith("file:")
        return super().load(url)

    def post_xml(self, address, envelope, headers):
        self.sent.append((address, envelope))
        name = etree.QName(envelope.find(f"{{{SOAP}}}Body")[0]).localname
        payload = ""
        if name == "Subscribe":
            payload = f"""
                <n:SubscriptionReference>
                  <a:Address>{self.manager}</a:Address>
                  {self.parameters}
                </n:SubscriptionReference>
            """
        if name in ("Renew", "Subscribe"):
            # The bundled WS-Notification schema reverses these for Renew.
            current = "<n:CurrentTime>2026-04-12T12:00:00Z</n:CurrentTime>"
            end = "<n:TerminationTime>2026-04-12T12:01:30Z</n:TerminationTime>"
            if name == "Renew":
                current = "<n:CurrentTime>2026-04-12T12:01:12Z</n:CurrentTime>"
                end = "<n:TerminationTime>2026-04-12T12:02:42Z</n:TerminationTime>"
            payload += current + end if name == "Subscribe" else end + current
        response = Response()
        response.status_code = 200
        response._content = f"""
          <s:Envelope xmlns:s="{SOAP}" xmlns:a="{WSA}" xmlns:n="{WSN}">
            <s:Body><n:{name}Response>{payload}</n:{name}Response></s:Body>
          </s:Envelope>""".encode()
        return response


def service(transport):
    wsdl = Path(onvif.__file__).parent.parent / "wsdl" / "events.wsdl"
    client = zeep.Client(
        str(wsdl), transport=transport, settings=zeep.Settings(strict=False),
        plugins=[events._SubscriptionManagerAddressing()],
        wsse=zeep.wsse.username.UsernameToken("fixture", "fixture", use_digest=True),
    )
    return SimpleNamespace(zeep_client=client, xaddr=BASE)


def subscribe(transport):
    consumer = SimpleNamespace(url="http://127.0.0.1:9876/fixture", camera_ip="127.0.0.1")
    return subscribe_push(
        service(transport), consumer, "127.0.0.1", "PT105S", events.SUBSCRIPTION_MANAGER_BINDING
    )


def test_soap_consumer_address_lease_and_manager_epr():
    transport = LocalTransport(
        BASE, '<a:ReferenceParameters><t:SubscriptionId xmlns:t="urn:test">42</t:SubscriptionId></a:ReferenceParameters>'
    )
    response, manager, decision = subscribe(transport)
    assert decision == "scoped_header"
    assert response.TerminationTime > response.CurrentTime
    renewed = manager.Renew(TerminationTime="PT105S")
    assert renewed.TerminationTime - renewed.CurrentTime == timedelta(seconds=90)
    manager.Unsubscribe()
    assert len(transport.sent) == 3
    for (target, soap), action in zip(transport.sent, ("Subscribe", "Renew", "Unsubscribe")):
        assert target == BASE
        assert soap.findtext(f".//{{{WSA}}}To") == target
        assert soap.findtext(f".//{{{WSA}}}Action").endswith("/" + action + "Request")
        assert soap.find(".//{*}Security") is not None
        if action == "Subscribe":
            assert soap.nsmap["a"] == WSA
            assert soap.nsmap["n"] == WSN
            address = soap.find(".//{*}ConsumerReference/{*}Address")
            assert address.prefix == "a"
            assert soap.findtext(".//{*}ConsumerReference/{*}Address") == "http://127.0.0.1:9876/fixture"
            assert soap.findtext(".//{*}InitialTerminationTime") == "PT105S"
            assert soap.findall(f".//{{{WSA}}}ReplyTo/{{{WSA}}}Address")[0].text == WSA + "/anonymous"
            assert len(soap.findall(f".//{{{WSA}}}ReplyTo")) == 1
            assert soap.findtext(".//{*}UsernameToken/{*}Created").endswith("Z")
        else:
            token = soap.find(".//{urn:test}SubscriptionId")
            assert token.text == "42"
            assert token.get(f"{{{WSA}}}IsReferenceParameter") == "true"


@pytest.mark.parametrize("target", [BASE, "http://others.invalid:2020/subscription/77", "http://127.0.0.1:8000/service"])
def test_ambiguous_or_foreign_epr_never_gets_a_manager(target):
    wire = LocalTransport(target, "")
    response, manager, _ = subscribe(wire)
    assert response.TerminationTime and manager is None
    assert len(wire.sent) == 1


@pytest.mark.parametrize("host", ["https://camera.test", "camera.test."])
def test_push_endpoint_uses_the_same_host_normalization_as_peer_pinning(host):
    producer = "https://camera.test:2020/onvif/events"
    manager_url = "https://camera.test:2020/subscriptions/27"
    wire = LocalTransport(manager_url, "")
    event_service = service(wire)
    event_service.xaddr = producer
    consumer = SimpleNamespace(url="http://127.0.0.1:9876/fixture", camera_ip="127.0.0.1")
    _, manager, _ = subscribe_push(
        event_service, consumer, host, "PT105S", events.SUBSCRIPTION_MANAGER_BINDING,
    )
    assert manager is not None
    assert wire.sent[0][0] == producer


def test_push_endpoint_accepts_expanded_spelling_of_pinned_ipv6_peer():
    producer = "http://[0:0:0:0:0:0:0:1]:2020/onvif/events"
    manager_url = "http://[::1]:2020/subscriptions/27"
    wire = LocalTransport(manager_url, "")
    event_service = service(wire)
    event_service.xaddr = producer
    consumer = SimpleNamespace(url="http://[::1]:9876/fixture", camera_ip="::1")
    _, manager, _ = subscribe_push(
        event_service, consumer, "camera.test", "PT105S", events.SUBSCRIPTION_MANAGER_BINDING,
    )
    assert manager is not None
    assert wire.sent[0][0] == producer


@pytest.fixture(autouse=True)
def isolated_push_admissions(monkeypatch):
    monkeypatch.setattr(events, "_PUSH_ADMISSIONS", events.PushAdmissions())


def listener(tmp_path, on_motion, camera_id="test"):
    camera = CameraConfig.model_validate({
        "id": camera_id, "name": "Camera", "stream_url": "rtsp://fixture.invalid/main",
        "onvif": {"host": "127.0.0.1", "port": 2020, "enabled": True, "transport": "push"},
    })
    return events.OnvifEventListener(camera, on_motion, cache_dir=tmp_path)


def _exercise(worker, *, single=False):
    async def run():
        scheduler = events.PushScheduler()
        try:
            if single:
                await worker._listen_push(None, None, None, worker._generation, worker._stop, scheduler, asyncio.Event())
            else:
                await worker._run_push(scheduler, asyncio.Event(), worker._generation, worker._stop)
        finally:
            scheduler.close()

    asyncio.run(asyncio.wait_for(run(), timeout=4))


def test_push_dispatch_stops_cleanly_without_polling_or_false_quiet_disconnect(monkeypatch, tmp_path):
    wire = LocalTransport(BASE + "/subscription/37", "")
    real = service(wire)
    callback = Mock()
    worker = listener(tmp_path, callback)
    factory = Mock()
    monkeypatch.setattr(worker, "_open_events", lambda *args: (factory, real))
    clock = [events.time.monotonic()]
    monkeypatch.setattr(events, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(events, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    active = []

    class Consumer:
        url = "http://127.0.0.1:9876/test"
        camera_ip = "127.0.0.1"

        def __init__(self, peer):
            assert peer[1][0] == self.camera_ip

        def __enter__(self):
            return self

        def __exit__(self, *args):
            active.append("closed")

        def set_deadline(self, deadline):
            assert deadline == float("-inf") or deadline > clock[0]

        closed = False

        def has_pending(self):
            return not worker._stop.is_set()

        def set_wakeup(self, callback):
            if callback:
                callback()

        def seal(self):
            return []

        def receive(self, timeout):
            if callback.call_count:
                clock[0] += events.POLL_STALE_SECONDS + 1
                assert worker.connected
                assert not worker.last_poll_success_at
                worker._stop.set()
                return []
            assert not worker.connected
            return worker._raw_pullmessages_notifications("""
                <Notify><NotificationMessage><Topic>tns1:RuleEngine/CellMotionDetector/Motion</Topic>
                <Message><Message UtcTime="2026-04-12T12:00:01Z"><Data>
                <SimpleItem Name="IsMotion" Value="true"/>
                </Data></Message></Message></NotificationMessage></Notify>
            """)

    monkeypatch.setattr(events, "PushConsumer", Consumer)
    _exercise(worker)
    assert active == ["closed"]
    assert callback.call_count == 1 and callback.call_args.kwargs["active"] is True
    assert worker.notifications_received == worker.motion_events_received == 1
    assert not worker.connected
    assert not factory.mock_calls
    assert [etree.QName(doc.find("{*}Body")[0]).localname for _, doc in wire.sent] == [
        "Subscribe", "Unsubscribe",
    ]

@pytest.mark.parametrize("target, params", [
    (BASE + "?channel=1", ""),
    (BASE + "/PullPoint/subscription/27", ""),
    (BASE + "/manager", '<a:ReferenceParameters><t:Channel xmlns:t="urn:test">1</t:Channel></a:ReferenceParameters>'),
    (BASE + "/arbitrary", ""),
])
def test_shared_manager_is_never_contacted(target, params):
    response, manager, _ = subscribe(LocalTransport(target, params))
    assert response.TerminationTime and manager is None


def test_empty_subscribe_response_does_not_look_like_a_grant():
    class Empty(LocalTransport):
        def post_xml(self, address, envelope, headers):
            response = Response()
            response.status_code = 202
            response._content = b""
            return response

    with pytest.raises(RuntimeError, match="reference"):
        subscribe(Empty(BASE, ""))


def test_quiet_push_renewal_margin_respects_short_grants(tmp_path, monkeypatch):
    worker = listener(tmp_path, Mock())
    clock = [100.0]
    monkeypatch.setattr(events, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    now = datetime.now(timezone.utc)
    worker._record_subscription_times(SimpleNamespace(
        CurrentTime=now, TerminationTime=now + timedelta(seconds=4)
    ))
    assert not worker._subscription_renewal_due()
    clock[0] += 2.1
    assert worker._subscription_renewal_due()


@pytest.mark.parametrize("reply_lost", [False, True])
def test_worker_accepts_gate_notify_during_subscribe_and_retires_callback(monkeypatch, tmp_path, reply_lost):
    """Loopback only. A camera can Notify before completing its Subscribe reply."""
    received = threading.Event()
    callback = Mock(side_effect=lambda *args, **kw: received.set())
    worker = listener(tmp_path, callback)
    payload = b"""
    <s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
        xmlns:n="http://docs.oasis-open.org/wsn/b-2"
        xmlns:tt="http://www.onvif.org/ver10/schema">
      <s:Body><n:Notify><n:NotificationMessage>
        <n:Topic>tns1:RuleEngine/CellMotionDetector/Motion</n:Topic>
        <n:Message><tt:Message PropertyOperation="Changed">
          <tt:Data><tt:SimpleItem Name="IsMotion" Value="true"/></tt:Data>
        </tt:Message></n:Message>
      </n:NotificationMessage></n:Notify></s:Body>
    </s:Envelope>"""

    class Loopback(LocalTransport):
        def post_xml(self, address, envelope, headers):
            path = envelope.findtext(".//{*}ConsumerReference/{*}Address")
            if path:
                parsed = urlsplit(path)
                assert parsed.hostname == "127.0.0.1"
                client = HTTPConnection("127.0.0.1", parsed.port, timeout=2)
                try:
                    client.request("POST", parsed.path, payload, {"Content-Type": "application/soap+xml"})
                    self.status = client.getresponse().status
                finally:
                    client.close()
                if reply_lost:
                    raise TimeoutError("lost Subscribe reply")
            return super().post_xml(address, envelope, headers)

    wire = Loopback(BASE, "")
    factory = Mock()
    monkeypatch.setattr(worker, "_open_events", lambda *args: (factory, service(wire)))

    def snapshot():
        return events.ONVIF_INSPECTOR.state_snapshot()["cameras"]["test"]

    initial = snapshot()["listener_generation"]
    worker.start()
    try:
        assert received.wait(4), worker.last_error
        state = snapshot()
        assert state["listener_generation"] != initial
        assert state["safe_renewal"] is (None if reply_lost else False)
        assert state["expire_and_resubscribe"] is (None if reply_lost else True)
        assert state["push_manager_decision"] == (None if reply_lost else "unscoped_path")
        assert state["last_resubscription_at"] is None
        assert worker.connected is not reply_lost
        assert wire.status == 202
        assert callback.call_args.kwargs["active"]
        assert worker.last_topic == "tns1:RuleEngine/CellMotionDetector/Motion"
    finally:
        worker.stop()
    assert not worker.connected and not worker.running
    assert worker._push_consumer is None
    assert snapshot()["safe_renewal"] is None
    assert snapshot()["push_manager_decision"] is None
    assert snapshot()["expire_and_resubscribe"] is None
    assert listener(tmp_path, Mock()).listener_generation != state["listener_generation"]
    if reply_lost:
        assert not wire.sent
    else:
        assert wire.sent[0][1].findtext(".//{*}InitialTerminationTime") == "PT105S"
        assert len(wire.sent) == 1  # Shared manager: no ambiguous unsubscribe.


def test_stop_during_subscribe_closes_consumer_before_camera_returns(monkeypatch, tmp_path):
    worker = listener(tmp_path, Mock())
    started, release = threading.Event(), threading.Event()
    manager = Mock()
    manager._client = None
    monkeypatch.setattr(worker, "_open_events", lambda *args: (Mock(), service(LocalTransport(BASE, ""))))

    def blocked(service, consumer, *args):
        started.set()
        release.wait(4)
        return SimpleNamespace(), manager, "scoped_path"

    monkeypatch.setattr(events, "subscribe_push", blocked)
    worker.start()
    try:
        assert started.wait(2)
        consumer = worker._push_consumer
        ticket = worker.request_stop()
        with pytest.raises(OSError):
            consumer.receive(timeout=0)
    finally:
        release.set()
        worker.stop()
    assert ticket.stop_event.is_set()
    assert worker._push_consumer is None
    manager.Unsubscribe.assert_called_once_with()


def test_discovery_leaves_subscription_choice_to_camera_settings():
    class Camera:
        def update_xaddrs(self):
            try:
                self.create_events_service().CreatePullPointSubscription()
            except RuntimeError:
                pass

        def create_events_service(self, from_template=True):
            return fake_service

    fake_service = Mock()
    camera = discovery_camera_class(Camera)()
    camera.update_xaddrs()
    assert not fake_service.mock_calls
    assert camera.create_events_service() is fake_service


def test_expired_push_grant_backs_off_instead_of_renewing(monkeypatch, tmp_path):
    worker = listener(tmp_path, Mock())
    manager = Mock()
    manager._client = None
    now = datetime.now(timezone.utc)
    grant = SimpleNamespace(CurrentTime=now, TerminationTime=now)
    monkeypatch.setattr(worker, "_open_events", lambda *args: (None, service(LocalTransport(BASE, ""))))
    monkeypatch.setattr(events, "subscribe_push", lambda *args: (grant, manager, "scoped_path"))
    with pytest.raises(RuntimeError, match="lifetime"):
        _exercise(worker, single=True)
    manager.Renew.assert_not_called()
    manager.Unsubscribe.assert_called_once_with()
    assert not worker.connected and worker._push_consumer is None


def test_push_unsupported_does_not_initiate_pullpoint(monkeypatch, tmp_path):
    worker = listener(tmp_path, Mock())
    pull = Mock(side_effect=AssertionError("implicit downgrade"))
    monkeypatch.setattr(worker, "_subscribe", pull)
    monkeypatch.setattr(worker, "_listen_push", Mock(side_effect=RuntimeError("fault /secret-path")))
    waits = []

    async def wait(signal, seconds):
        waits.append(seconds)
        return len(waits) >= 2

    monkeypatch.setattr(events, "wait_until_signal", wait)
    _exercise(worker)
    assert len(waits) == 2 and waits[1] > waits[0]
    assert not worker.connected
    assert "secret-path" not in worker.last_error
    pull.assert_not_called()


@pytest.mark.parametrize("release_ok", [True, False])
def test_ambiguous_renewal_receives_until_possible_expiry_before_release(tmp_path, monkeypatch, release_ok):
    worker = listener(tmp_path, Mock())
    manager = Mock()
    manager._client = None
    clock = [100.0]
    observed = []
    monkeypatch.setattr(events, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    now = datetime.now(timezone.utc)
    grant = SimpleNamespace(CurrentTime=now, TerminationTime=now + timedelta(seconds=10))
    monkeypatch.setattr(worker, "_open_events", lambda *args: (None, service(LocalTransport(BASE, ""))))
    monkeypatch.setattr(events, "subscribe_push", lambda *args: (grant, manager, "scoped_path"))
    monkeypatch.setattr(worker, "_subscription_renewal_due", lambda: True)

    def lose_reply(**kwargs):
        clock[0] += 40
        raise TimeoutError("lost answer")

    manager.Renew.side_effect = lose_reply
    _advance_receiver(monkeypatch, worker, clock, observed)
    if not release_ok:
        manager.Unsubscribe.side_effect = TimeoutError("lost release")
    _exercise(worker, single=True)
    assert observed == [140.0] and worker.motion_events_received == 1
    assert clock[0] == 245.0
    manager.Renew.assert_called_once_with(TerminationTime="PT105S")
    manager.Unsubscribe.assert_called_once_with()
    if release_ok:
        assert worker._push.retry_after == 0.0
    else:
        assert worker._push.retry_after == 245.0


@pytest.mark.parametrize("rejected", [True, False])
def test_subscribe_holdoff_starts_when_an_ambiguous_request_finishes(tmp_path, monkeypatch, rejected):
    worker = listener(tmp_path, Mock())
    clock = [100.0]
    observed = []
    _advance_receiver(monkeypatch, worker, clock, observed)
    monkeypatch.setattr(events, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(worker, "_open_events", lambda *args: (None, service(LocalTransport(BASE, ""))))

    def subscribe_late(*args):
        clock[0] += 40
        if rejected:
            raise events.PushSubscribeError("Subscribe: Fault") from Fault("Rejected", code="s:Sender")
        raise TimeoutError("lost answer")

    monkeypatch.setattr(events, "subscribe_push", subscribe_late)
    if rejected:
        with pytest.raises(events.PushSubscribeError):
            _exercise(worker, single=True)
    else:
        _exercise(worker, single=True)
    assert worker._push.retry_after == (0.0 if rejected else 245.0)
    assert observed == ([] if rejected else [140.0])
    assert worker.motion_events_received == int(not rejected)
    assert clock[0] == (140.0 if rejected else 245.0)


def test_push_invalid_status_has_operation_and_no_private_data(tmp_path):
    class BadResponse(LocalTransport):
        def post_xml(self, address, envelope, headers):
            from requests.exceptions import ConnectionError as ClientError
            from urllib3.exceptions import ProtocolError

            try:
                raise BadStatusLine("private camera reply")
            except BadStatusLine as problem:
                try:
                    raise ProtocolError("secret URL", problem) from problem
                except ProtocolError as transport:
                    raise ClientError("private credentials") from transport

    with pytest.raises(events.PushSubscribeError) as caught:
        subscribe(BadResponse(BASE, ""))
    worker = listener(tmp_path, Mock())
    assert worker._error_text(caught.value) == "Push Subscribe: ConnectionError / ProtocolError / BadStatusLine"


def test_retry_warning_includes_ambiguous_lease_delay(monkeypatch, tmp_path, caplog):
    worker = listener(tmp_path, Mock())
    deadlines = []

    def fail(*_args):
        worker._push.retry_after = events.time.monotonic() + 105
        raise ConnectionError("private callback")

    async def wait(signal, seconds):
        deadlines.append(seconds)
        return True

    monkeypatch.setattr(worker, "_listen_push", fail)
    monkeypatch.setattr(events, "wait_until_signal", wait)
    _exercise(worker)
    assert deadlines == [pytest.approx(105, abs=1)]
    assert "retrying in 105s" in caplog.text
    assert "private callback" not in caplog.text


@pytest.mark.parametrize("fail", [True, False])
def test_push_delivers_motion_while_renewal_is_blocked_and_honors_grant(tmp_path, monkeypatch, fail):
    active = threading.Event()
    release_renewal = threading.Event()
    delivered = threading.Event()
    released = threading.Event()
    motion = Mock(side_effect=lambda *args, **kwargs: delivered.set())
    worker = listener(tmp_path, motion)
    manager = Mock()
    manager._client = None
    now = datetime.now(timezone.utc)
    grant = SimpleNamespace(CurrentTime=now, TerminationTime=now + timedelta(seconds=60))
    monkeypatch.setattr(worker, "_open_events", lambda *args: (None, service(LocalTransport(BASE, ""))))
    monkeypatch.setattr(events, "subscribe_push", lambda *args: (grant, manager, "scoped_path"))
    monkeypatch.setattr(worker, "_subscription_renewal_due", lambda: worker.renewals == 0)

    def renew(**kwargs):
        assert kwargs["TerminationTime"] == "PT105S"
        active.set()
        assert release_renewal.wait(5)
        if fail:
            raise TimeoutError("lost answer")
        return SimpleNamespace(CurrentTime=now, TerminationTime=now + timedelta(seconds=83))

    manager.Renew.side_effect = renew
    manager.Unsubscribe.side_effect = released.set
    worker.start()
    try:
        assert active.wait(3)
        state = events.ONVIF_INSPECTOR.state_snapshot()["cameras"]["test"]
        assert state["safe_renewal"] is True
        assert state["expire_and_resubscribe"] is False
        assert state["granted_seconds"] == 60
        consumer = worker._push_consumer
        endpoint = urlsplit(consumer.url)
        payload = f"""<s:Envelope xmlns:s="{SOAP}" xmlns:n="{WSN}"
          xmlns:tt="http://www.onvif.org/ver10/schema"><s:Body><n:Notify>
          <n:NotificationMessage><n:Topic>tns1:RuleEngine/CellMotionDetector/Motion</n:Topic>
          <n:Message><tt:Message><tt:Data><tt:SimpleItem Name="IsMotion" Value="true"/>
          </tt:Data></tt:Message></n:Message></n:NotificationMessage>
          </n:Notify></s:Body></s:Envelope>"""
        with closing(HTTPConnection(endpoint.hostname, endpoint.port, timeout=2)) as client:
            client.request("POST", endpoint.path, payload, {"Content-Type": "application/soap+xml"})
            assert client.getresponse().status == 202
        assert delivered.wait(2)
        assert motion.call_args.kwargs["active"] is True
        manager.Unsubscribe.assert_not_called()
        release_renewal.set()
        if fail:
            deadline = time.monotonic() + 4
            while worker.renewal_errors < events.SUBSCRIPTION_RENEW_RETRY_ATTEMPTS and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not released.wait(0.1)
            delivered.clear()
            with closing(HTTPConnection(endpoint.hostname, endpoint.port, timeout=2)) as client:
                client.request("POST", endpoint.path, payload.replace("true", "false"))
                assert client.getresponse().status == 202
            assert delivered.wait(2) and motion.call_args.kwargs["active"] is False
            assert worker.renewal_errors == events.SUBSCRIPTION_RENEW_RETRY_ATTEMPTS
            state = events.ONVIF_INSPECTOR.state_snapshot()["cameras"]["test"]
            assert state["last_renewal_error_reason"] == "timeout"
            assert datetime.fromisoformat(state["last_renewal_error_at"]).tzinfo == timezone.utc
            assert "lost answer" not in str(state)
        else:
            deadline = time.monotonic() + 2
            while not worker.renewals and time.monotonic() < deadline:
                time.sleep(0.01)
            assert worker.renewals == 1
            assert 82 <= worker.subscription_lifetime_seconds <= 83
            assert worker._push.retry_after == worker._subscription_expires_monotonic
    finally:
        release_renewal.set()
        worker.stop()
    manager.Unsubscribe.assert_called_once_with()


def test_stop_waits_for_renewal_before_release(tmp_path, monkeypatch):
    worker = listener(tmp_path, Mock())
    manager = Mock()
    manager._client = None
    started = threading.Event()
    finish = threading.Event()
    now = datetime.now(timezone.utc)
    grant = SimpleNamespace(CurrentTime=now, TerminationTime=now + timedelta(seconds=60))
    monkeypatch.setattr(worker, "_open_events", lambda *args: (None, service(LocalTransport(BASE, ""))))
    monkeypatch.setattr(events, "subscribe_push", lambda *args: (grant, manager, "scoped_path"))
    monkeypatch.setattr(worker, "_subscription_renewal_due", lambda: True)

    def renew(**kwargs):
        started.set()
        assert finish.wait(5)
        return grant

    manager.Renew.side_effect = renew
    worker.start()
    try:
        assert started.wait(3)
        consumer = worker._push_consumer
        ticket = worker.request_stop()
        with pytest.raises(OSError, match="consumer stopped"):
            consumer.receive(0)
        manager.Unsubscribe.assert_not_called()
        finish.set()
        assert worker.wait_stopped(2, ticket)
    finally:
        finish.set()
        worker.stop()
    manager.Unsubscribe.assert_called_once_with()
    assert worker.renewals == 0


def test_pullpoint_duration_is_unchanged(tmp_path):
    worker = listener(tmp_path, Mock())
    worker.camera.onvif.transport = "pullpoint"
    manager = Mock()
    manager._client = None
    now = datetime.now(timezone.utc)
    manager.Renew.return_value = SimpleNamespace(
        CurrentTime=now, TerminationTime=now + timedelta(minutes=10),
    )
    assert worker._adopt_manager(worker._generation, manager)
    assert worker._renew_subscription()
    manager.Renew.assert_called_once_with(TerminationTime="PT10M")
    assert worker.subscription_lifetime_seconds == 600
    state = events.ONVIF_INSPECTOR.state_snapshot()["cameras"][worker.camera.id]
    assert state["safe_renewal"] is state["expire_and_resubscribe"] is None
    assert state["renewal_not_started"] is None
    assert state["poll_connection_drops"] == 0
    assert state["last_renewed_at"] == worker.last_renewed_at


def _advance_receiver(monkeypatch, worker, clock, observed):
    """Inject after the lost reply, then fast-forward to the admission deadline."""
    from survng.app import onvif_push_consumer as push
    monkeypatch.setattr(push, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def receive(signal, timeout):
        observed.append(clock[0])
        batch = worker._raw_pullmessages_notifications("""
            <Notify><NotificationMessage><Topic>tns1:RuleEngine/CellMotionDetector/Motion</Topic>
            <Message><Message><Data><SimpleItem Name="IsMotion" Value="true"/>
            </Data></Message></Message></NotificationMessage></Notify>
        """)
        assert worker._push_consumer.enqueue(batch)
        while not worker.motion_events_received:
            await asyncio.sleep(0.001)
        clock[0] += timeout
        return False

    monkeypatch.setattr(events, "wait_until_signal", receive)


def test_renew_reply_after_old_expiry_keeps_accepting_callbacks(tmp_path, monkeypatch):
    from survng.app import onvif_push_consumer as push

    delivered = threading.Event()
    worker = listener(tmp_path, lambda *a, **kw: delivered.set())
    clock = [100.0]
    fake = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(events, "time", fake)
    monkeypatch.setattr(push, "time", fake)
    manager = Mock()
    manager._client = None
    now = datetime.now(timezone.utc)
    grant = SimpleNamespace(CurrentTime=now, TerminationTime=now + timedelta(seconds=5))
    monkeypatch.setattr(worker, "_open_events", lambda *args: (None, service(LocalTransport(BASE, ""))))
    monkeypatch.setattr(events, "subscribe_push", lambda *args: (grant, manager, "scoped_path"))
    monkeypatch.setattr(worker, "_subscription_renewal_due", lambda: worker.renewals == 0)

    def renew(**kwargs):
        clock[0] = 106
        assert not worker.connected and worker.push_delivery_state == "uncertain"
        assert worker._push_consumer.enqueue(worker._raw_pullmessages_notifications("""
            <Notify><NotificationMessage><Topic>Motion</Topic><Message><Message>
            <Data><SimpleItem Name="IsMotion" Value="true"/></Data>
            </Message></Message></NotificationMessage></Notify>"""))
        assert delivered.wait(2)
        return SimpleNamespace(CurrentTime=now, TerminationTime=now + timedelta(seconds=60))

    async def stop(signal, seconds):
        assert worker.motion_events_received == worker.renewals == 1
        assert worker._subscription_expires_monotonic == 166
        worker._stop.set()
        return True

    manager.Renew.side_effect = renew
    monkeypatch.setattr(events, "wait_until_signal", stop)
    _exercise(worker, single=True)
    manager.Renew.assert_called_once()


def test_renewals_do_not_refresh_push_delivery_evidence(tmp_path, monkeypatch):
    worker = listener(tmp_path, Mock())
    clock = [100.0]
    monkeypatch.setattr(events, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    now = datetime.now(timezone.utc)
    grant = SimpleNamespace(CurrentTime=now, TerminationTime=now + timedelta(seconds=105))
    batch = worker._raw_pullmessages_notifications("""
        <Notify><NotificationMessage><Topic>Motion</Topic><Message><Message>
        <Data><SimpleItem Name="IsMotion" Value="true"/></Data>
        </Message></Message></NotificationMessage></Notify>""")
    worker._push_consumer = Mock()
    worker._record_subscription_times(grant)
    assert worker.push_delivery_state == "subscribed"
    worker._deliver_push_batch(batch, worker._generation, worker._stop)
    assert worker.push_delivery_state == "verified"
    for _ in range(3):
        clock[0] += 84
        grant.CurrentTime += timedelta(seconds=84)
        grant.TerminationTime += timedelta(seconds=84)
        worker._record_renewal(grant)
    assert worker.renewals == 3
    assert worker.connected and worker.push_delivery_state == "quiet"
    worker._deliver_push_batch(batch, worker._generation, worker._stop)
    assert worker.push_delivery_state == "verified"
    clock[0] += 106
    assert not worker.connected and worker.push_delivery_state == "down"


def test_inspector_samples_push_lease_atomically_during_same_generation_change(tmp_path, monkeypatch):
    worker = listener(tmp_path, Mock())
    worker._push_consumer = Mock()
    worker._push.retry_after = 120
    now = datetime.now(timezone.utc)
    grant = SimpleNamespace(CurrentTime=now, TerminationTime=now + timedelta(seconds=105))
    diagnostics = worker.lease_diagnostics
    clock = Mock(return_value=100)
    monkeypatch.setattr(events, "time", SimpleNamespace(monotonic=clock))

    def finish_renewal_before_snapshot():
        # Reproduce a lease update between the generic Inspector reads and
        # acquisition of the listener's diagnostics lock.
        with worker._lifecycle_lock:
            worker._push.last_delivery = 99
            worker._subscription_manager = Mock()
            worker.renewal_attempts = 3
            worker.renewal_errors = 2
            worker.resubscriptions = 4
            worker._record_renewal(grant, received_at=(now, 95))
        clock.reset_mock()
        result = diagnostics()
        clock.assert_called_once_with()
        return result

    monkeypatch.setattr(worker, "lease_diagnostics", finish_renewal_before_snapshot)
    state = events.ONVIF_INSPECTOR.state_snapshot()["cameras"]["test"]
    assert state["push_delivery_state"] == "verified" and state["connected"]
    assert state["subscription_termination_time"] == grant.TerminationTime.isoformat()
    assert state["subscription_lifetime_seconds"] == 100
    assert state["renewal_attempts"] == 3 and state["renewal_errors"] == 2
    assert state["renewals"] == 1 and state["resubscriptions"] == 4
    assert state["poll_connection_drops"] is None


def test_inspector_tracks_expiry_replacement_separately_from_listener_restart(tmp_path, monkeypatch):
    worker = listener(tmp_path, Mock())
    monkeypatch.setattr(worker, "_open_events", lambda *args: (None, service(LocalTransport(BASE, ""))))
    monkeypatch.setattr(events, "PushConsumer", MagicMock())
    now = datetime.now(timezone.utc)
    grant = SimpleNamespace(CurrentTime=now, TerminationTime=now + timedelta(seconds=105))
    monkeypatch.setattr(events, "subscribe_push", lambda *args: (grant, None, "unscoped_path"))

    async def expired(signal, delay):
        assert 100 < delay <= 105
        return False

    monkeypatch.setattr(events, "wait_until_signal", expired)
    with ExitStack() as resources:
        def connect():
            return worker._connect_push(None, None, None, worker._generation, worker._stop, resources)

        consumer, manager = connect()
        generation = worker.listener_generation
        worker._deliver_push_batch([], worker._generation, worker._stop)
        assert worker.push_delivery_state == "verified"
        asyncio.run(worker._manage_push_lease(
            consumer, manager, worker._generation, worker._stop, Mock(), asyncio.Event()
        ))
        connect()
        state = events.ONVIF_INSPECTOR.state_snapshot()["cameras"]["test"]
        assert state["listener_generation"] == generation
        assert state["push_delivery_state"] == "subscribed"
        assert state["resubscriptions"] == 1
        assert state["last_resubscription_at"] == state["last_connected_at"]
        assert state["last_resubscription_reason"] == "lease_expired_no_manager"
        assert state["renewal_attempts"] == state["renewal_not_started"] == 0

        worker._generation += 1
        grant.CurrentTime = None
        connect()
        state = events.ONVIF_INSPECTOR.state_snapshot()["cameras"]["test"]
        assert state["listener_generation"] != generation
        assert state["last_resubscription_reason"] == "listener_restart"
        assert state["granted_seconds"] is None
        assert state["subscription_current_time"] is None
        assert worker._subscription_granted_lifetime_seconds == worker.camera.onvif.push_lease_seconds


def test_renewal_fault_classification_never_echoes_camera_fields(tmp_path):
    worker = listener(tmp_path, Mock())
    worker._report_renewal_failure(Fault("private-address", code="private-reference"))
    state = events.ONVIF_INSPECTOR.state_snapshot()["cameras"]["test"]
    assert state["last_renewal_error_reason"] == "soap_fault"
    assert "private-" not in str(state)
    assert state["last_resubscription_reason"] is None


def test_transport_neutral_event_preserves_raw_camera_fields(tmp_path):
    worker = listener(tmp_path, Mock())
    raw, = worker._raw_pullmessages_notifications("""
        <Notify><NotificationMessage><Topic Dialect="vendor">tns1:VideoSource/MotionAlarm</Topic>
        <Message><Message UtcTime="2026-01-01T01:02:03Z" PropertyOperation="Changed">
        <Source><SimpleItem Name="Channel" Value="Upper"/></Source>
        <Data><SimpleItem Name="IsMotion" Value="True"/></Data>
        </Message></Message></NotificationMessage></Notify>""")
    events_by_transport = [
        worker.normalize_event("gate", transport, 7, None, raw)
        for transport in ("pullpoint", "push")
    ]
    for event in events_by_transport:
        assert event.camera_id == "gate" and event.generation == 7
        assert event.camera_timestamp == datetime(2026, 1, 1, 1, 2, 3, tzinfo=timezone.utc)
        assert event.notice.dialect == "vendor" and event.notice.operation == "Changed"
        assert event.notice.source == (("Channel", "Upper"),)
        assert event.notice.data == (("IsMotion", "True"),)
        assert event.notice.simple_items == (("channel", "upper"), ("ismotion", "true"))
    assert events_by_transport[0].notice == events_by_transport[1].notice


def _field_notice(transport, rule, object_id, inside, *, category=None):
    wrapper = "n:Notify" if transport == "push" else "t:PullMessagesResponse"
    typed = f'<tt:SimpleItem Name="ObjectType" Value="{category}"/>' if category else ""
    xml = f"""
        <s:Envelope xmlns:s="{SOAP}" xmlns:n="{WSN}" xmlns:tt="http://www.onvif.org/ver10/schema"
            xmlns:t="http://www.onvif.org/ver10/events/wsdl">
        <s:Body><{wrapper}><n:NotificationMessage>
          <n:Topic>tns1:RuleEngine/FieldDetector/ObjectsInside</n:Topic>
          <n:Message><tt:Message PropertyOperation="Changed">
            <tt:Source><tt:SimpleItem Name="VideoSourceConfigurationToken" Value="00000"/>
              <tt:SimpleItem Name="Rule" Value="{rule}"/></tt:Source>
            <tt:Key><tt:SimpleItem Name="ObjectId" Value="{object_id}"/></tt:Key>
            <tt:Data><tt:SimpleItem Name="IsInside" Value="{str(inside).lower()}"/>{typed}</tt:Data>
          </tt:Message></n:Message>
        </n:NotificationMessage></{wrapper}></s:Body></s:Envelope>"""
    if transport == "push":
        return _parse_notify(xml.encode())[0]
    return events.NotificationDecoder._raw_pullmessages_notifications(xml)[0]


@pytest.mark.parametrize("transport", ["push", "pullpoint"])
@pytest.mark.parametrize("rule", ["Person", "Vehicle", "Animal"])
def test_field_detector_matches_object_exits_and_labels_rules(tmp_path, monkeypatch, transport, rule):
    inspector = OnvifInspector()
    monkeypatch.setattr(events, "ONVIF_INSPECTOR", inspector)
    callback = Mock()
    worker = listener(tmp_path, callback)
    worker.camera.onvif.transport = transport
    for object_id, inside, occupied in (
        ("67", True, True), ("68", True, True), ("67", False, True), ("68", False, False),
    ):
        raw = _field_notice(transport, rule, object_id, inside)
        assert raw.key == (("ObjectId", object_id),)
        worker._dispatch_notifications([(None, raw)], worker._generation, worker._stop)
        event = inspector.events_after(changes_only=True)["events"][-1]
        assert event["classification"] == "motion"
        assert event["rule_class"] == rule.lower()
        assert event["active"] is event["reported_state"] is inside
        state = inspector.state_snapshot()["cameras"]["test"]
        assert state["rules"][rule.lower()]["active"] is occupied
        assert state["classes"]["motion"]["active"] is occupied
        assert rule.lower() not in state["classes"]
    assert len(inspector.events_after(changes_only=True)["events"]) == 4
    assert [call.kwargs["active"] for call in callback.call_args_list] == [True, True, False]
    assert 'Value="67"' in callback.call_args_list[0].args[1]
    assert 'Value="68"' in callback.call_args_list[-1].args[1]


def test_field_detector_object_ids_are_local_to_the_rule(tmp_path, monkeypatch):
    inspector = OnvifInspector()
    monkeypatch.setattr(events, "ONVIF_INSPECTOR", inspector)
    callback = Mock()
    worker = listener(tmp_path, callback)
    notices = [
        (None, _field_notice("push", rule, "67", inside))
        for rule, inside in [("Person", True), ("Vehicle", True), ("Person", False)]
    ]
    worker._dispatch_notifications(notices, worker._generation, worker._stop)
    rules = inspector.state_snapshot()["cameras"]["test"]["rules"]
    assert not rules["person"]["active"] and rules["vehicle"]["active"]
    assert [call.kwargs["active"] for call in callback.call_args_list] == [True, True]


def test_field_detector_preserves_identity_when_pull_capture_is_missing(tmp_path, monkeypatch):
    inspector = OnvifInspector()
    monkeypatch.setattr(events, "ONVIF_INSPECTOR", inspector)
    callback = Mock()
    worker = listener(tmp_path, callback)
    worker.camera.onvif.transport = "pullpoint"
    client = service(LocalTransport(BASE, "")).zeep_client
    holder = client.get_element(f"{{{WSN}}}NotificationMessage")
    for object_id, inside in (("67", True), ("68", True), ("67", False), ("68", False)):
        raw = _field_notice("pullpoint", "Animal", object_id, inside)
        xml = etree.fromstring(
            f'<n:NotificationMessage xmlns:n="{WSN}"><n:Topic Dialect="fixture">{raw.topic}</n:Topic>'
            f'{raw.message_xml}</n:NotificationMessage>'
        )
        parsed = holder.parse(xml, client.wsdl.types)
        worker._dispatch_notifications([(parsed, None)], worker._generation, worker._stop)
    observed = inspector.events_after(changes_only=True)["events"]
    assert [event["rule_class"] for event in observed] == ["animal"] * 4
    assert [call.kwargs["active"] for call in callback.call_args_list] == [True, True, False]


def test_field_detector_explicit_class_lasts_until_last_matching_exit(tmp_path, monkeypatch):
    inspector = OnvifInspector()
    monkeypatch.setattr(events, "ONVIF_INSPECTOR", inspector)
    worker = listener(tmp_path, Mock())
    for object_id, inside, occupied in (
        ("67", True, True), ("68", True, True), ("67", False, True), ("68", False, False),
    ):
        raw = _field_notice("push", "Person", object_id, inside, category="Vehicle" if inside else None)
        worker._dispatch_notifications([(None, raw)], worker._generation, worker._stop)
        state = inspector.state_snapshot()["cameras"]["test"]
        assert not state["rules"]
        assert state["classes"]["vehicle"]["active"] is occupied
        assert state["classes"]["motion"]["active"] is occupied


@pytest.mark.parametrize("other_detector", [False, True])
def test_field_detector_long_dwell_reconciles_only_its_own_classes(tmp_path, monkeypatch, other_detector):
    inspector = OnvifInspector()
    monkeypatch.setattr(events, "ONVIF_INSPECTOR", inspector)
    worker = listener(tmp_path, Mock())
    for inside, elapsed in ((True, 0), (False, 180)):
        raw = _field_notice("push", "Vehicle", "67", inside, category="Vehicle" if inside else None)
        notice = replace(raw, receipt=(datetime.now(timezone.utc), elapsed))
        worker._dispatch_notifications([(None, notice)], worker._generation, worker._stop)
        if inside and other_detector:
            inspector.record(
                camera_id="test", topic="tns1:RuleEngine/MyRuleDetector/VehicleDetect",
                normalized_topic="ruleengine/myruledetector/vehicledetect", active=True,
            )
    observed = inspector.events_after(changes_only=True)["events"]
    assert observed[-1]["active"] is False
    classes = inspector.state_snapshot()["cameras"]["test"]["classes"]
    assert classes["vehicle"]["active"] is other_detector
    assert classes["motion"]["active"] is False


def test_saturated_discovery_does_not_strand_stops_or_block_release(tmp_path, monkeypatch):
    healthy, first, second, waiting = [listener(tmp_path, Mock(), f"camera{i}") for i in range(4)]
    release = threading.Event()
    subscribed = threading.Event()
    blocked = [threading.Event(), threading.Event()]
    manager = Mock()
    manager._client = None
    now = datetime.now(timezone.utc)

    def subscribe(*args):
        subscribed.set()
        return SimpleNamespace(CurrentTime=now, TerminationTime=now + timedelta(seconds=105)), manager, "scoped_path"

    def block(index):
        def open_events(*args):
            blocked[index].set()
            release.wait(6)
            raise TimeoutError()
        return open_events

    monkeypatch.setattr(healthy, "_open_events", lambda *args: (None, service(LocalTransport(BASE, ""))))
    monkeypatch.setattr(events, "subscribe_push", subscribe)
    never = Mock(side_effect=AssertionError("retired discovery started"))
    monkeypatch.setattr(waiting, "_open_events", never)
    try:
        healthy.start()
        assert subscribed.wait(2)
        for index, worker in enumerate((first, second)):
            monkeypatch.setattr(worker, "_open_events", block(index))
            worker.start()
            assert blocked[index].wait(2)
        waiting.start()
        for worker in (waiting, healthy):
            assert worker.wait_stopped(1, worker.request_stop())
            assert worker.abandoned_workers == 0
        manager.Unsubscribe.assert_called_once_with()
    finally:
        release.set()
        for worker in (healthy, first, second, waiting):
            worker.stop()
    never.assert_not_called()


def test_renewal_queue_expires_without_sending_or_reserving_a_lease(tmp_path):
    scheduler = events.PushScheduler()
    release = threading.Event()
    running = [threading.Event(), threading.Event()]
    worker = listener(tmp_path, Mock())
    manager = Mock()

    def block(index):
        running[index].set()
        release.wait(3)

    async def exercise():
        busy = [asyncio.create_task(scheduler.renew.run(block, index)) for index in range(2)]
        try:
            while not all(e.is_set() for e in running):
                await asyncio.sleep(0.001)
            expires = time.monotonic() + 0.1
            worker._subscription_expires_monotonic = worker._push.retry_after = expires
            worker._subscription_granted_lifetime_seconds = 5
            await worker._manage_push_lease(
                Mock(), manager, worker._generation, worker._stop, scheduler, asyncio.Event()
            )
            assert expires <= time.monotonic() < expires + 0.8
            assert worker._push.retry_after == expires and worker.renewal_attempts == 0
            state = events.ONVIF_INSPECTOR.state_snapshot()["cameras"]["test"]
            assert state["renewal_not_started"] == 1
            assert state["last_renewal_error_at"] is None
            with pytest.raises(events.NotStarted):
                worker._renew_push(manager, worker._generation, worker._stop, Mock(), expires)
        finally:
            release.set()
            await asyncio.gather(*busy)
            scheduler.close()

    asyncio.run(asyncio.wait_for(exercise(), timeout=2))
    manager.Renew.assert_not_called()


def test_slow_camera_dispatch_preserves_peer_progress_and_lease_renewal(tmp_path, monkeypatch):
    blocked, unblock, peer, renewed = (threading.Event() for _ in range(4))
    order = []

    def slow(*args, active):
        order.append(active)
        if active:
            blocked.set()
            unblock.wait(5)

    first = listener(tmp_path, slow)
    second = listener(tmp_path, lambda *args, **kwargs: peer.set(), "peer")
    now = datetime.now(timezone.utc)
    grant = SimpleNamespace(CurrentTime=now, TerminationTime=now + timedelta(seconds=2))
    manager = Mock()
    manager._client = None

    def renew(**kwargs):
        renewed.set()
        return SimpleNamespace(CurrentTime=now, TerminationTime=now + timedelta(seconds=105))

    manager.Renew.side_effect = renew
    for worker in (first, second):
        monkeypatch.setattr(worker, "_open_events", lambda *args: (None, service(LocalTransport(BASE, ""))))
    def subscribe(*args):
        if args[1] is first._push_consumer:
            return grant, manager, "scoped_path"
        return grant, None, "unscoped_path"

    monkeypatch.setattr(events, "subscribe_push", subscribe)

    def enqueue(worker, value):
        assert worker._push_consumer.enqueue(worker._raw_pullmessages_notifications(f"""
            <Notify><NotificationMessage><Topic>Motion</Topic><Message><Message>
            <Data><SimpleItem Name="IsMotion" Value="{value}"/></Data>
            </Message></Message></NotificationMessage></Notify>"""))

    try:
        first.start()
        second.start()
        deadline = time.monotonic() + 2
        while not all(w.last_connected_at for w in (first, second)) and time.monotonic() < deadline:
            time.sleep(0.005)
        assert first._push_consumer.server_address == second._push_consumer.server_address
        enqueue(first, "true")
        assert blocked.wait(1)
        enqueue(first, "false")
        enqueue(second, "true")
        assert peer.wait(1) and renewed.wait(2)
        assert order == [True]
        unblock.set()
        deadline = time.monotonic() + 1
        while len(order) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert order == [True, False]
    finally:
        unblock.set()
        first.stop()
        second.stop()


@pytest.mark.parametrize("case", ["stop", "retire", "press", "release"])
def test_interrupted_doorbell_press_disposition(tmp_path, monkeypatch, case):
    worker = listener(tmp_path, Mock())
    worker.camera.doorbell.enabled = True
    worker.on_doorbell = Mock()
    flow = worker.handoff.flow
    value = "false" if case == "release" else "true"
    raw = worker._raw_pullmessages_notifications(f"""
        <Notify><NotificationMessage><Topic>tns1:RuleEngine/MyRuleDetector/Visitor</Topic>
        <Message><Message PropertyOperation="Changed">
        <Data><SimpleItem Name="State" Value="{value}"/></Data>
        </Message></Message></NotificationMessage></Notify>""")
    # A generation-only retirement must also settle the unprocessed tail.
    count = 2 if case == "retire" else 1
    batch = flow.reserve(raw * count, (datetime.now(timezone.utc), time.monotonic()))
    assert batch is not None and flow.snapshot()["pending"] == count
    classify = events.reported_notice_state

    def interrupt(message, items):
        state = classify(message, items)
        if case == "stop":
            worker._stop.set()
        elif case == "retire":
            with worker._lifecycle_lock:
                worker._generation += 1
        return state

    observer = Mock()
    monkeypatch.setattr(events.ONVIF_INSPECTOR, "record", observer)
    monkeypatch.setattr(events, "reported_notice_state", interrupt)
    worker._deliver_push_batch(batch, worker._generation, worker._stop)

    counts = flow.snapshot()
    assert counts["pending"] == 0
    assert counts["discarded_stopped"] == counts["discarded"] == (count if case in ("stop", "retire") else 0)
    assert counts["filtered"] == int(case == "release")
    assert counts["delivered"] == worker.on_doorbell.call_count == int(case == "press")
    assert observer.call_count == int(case in ("press", "release"))


def test_queued_doorbell_press_and_release_drain_once_on_expiry(tmp_path):
    from survng.app.onvif_push_consumer import PushConsumer

    worker = listener(tmp_path, Mock())
    worker.camera.doorbell.enabled = True
    worker.on_doorbell = Mock()

    async def exercise():
        scheduler = events.PushScheduler()
        try:
            with PushConsumer((socket.AF_INET, ("127.0.0.1", 2020))) as consumer:
                for value in ("true", "true", "false", "true"):
                    assert consumer.enqueue(worker._raw_pullmessages_notifications(f"""
                        <Notify><NotificationMessage><Topic>tns1:RuleEngine/MyRuleDetector/Visitor</Topic>
                        <Message><Message PropertyOperation="Changed">
                        <Data><SimpleItem Name="State" Value="{value}"/></Data>
                        </Message></Message></NotificationMessage></Notify>"""))
                delivery = events.OrderedDelivery(
                    consumer, scheduler.dispatch, worker._deliver_push_batch, worker._generation, worker._stop, asyncio.Event()
                )
                delivery.start()
                await delivery.finish()
                assert not consumer.has_pending()
                assert worker.doorbell_notifications == 4
                assert worker.on_doorbell.call_count == 2
                worker.on_motion.assert_not_called()
        finally:
            scheduler.close()

    asyncio.run(asyncio.wait_for(exercise(), timeout=2))


def test_stop_retires_queued_delivery_even_when_receiver_already_failed():
    from survng.app.onvif_push_consumer import PushConsumer

    async def exercise():
        scheduler = events.PushScheduler()
        stop_signal = asyncio.Event()
        stop = threading.Event()
        consumer = PushConsumer((socket.AF_INET, ("127.0.0.1", 2020)))
        callback = Mock()
        delivery = events.OrderedDelivery(
            consumer, scheduler.dispatch, callback, 1, stop, stop_signal
        )
        # Hold ready cameras in the queue, as when both workers are busy.
        scheduler.dispatch.start = lambda: None
        try:
            delivery.start()
            consumer._failed()
            assert delivery in scheduler.dispatch.ready
            stop.set()
            stop_signal.set()
            consumer.request_close()
            await asyncio.wait_for(delivery.finished.wait(), timeout=1)
            assert not scheduler.dispatch.ready
            await delivery.finish()
            callback.assert_not_called()
        finally:
            scheduler.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("scheme,port", [("http", 80), ("https", 443)])
@pytest.mark.parametrize("explicit_manager", [True, False])
def test_default_port_spelling_keeps_scoped_manager(scheme, port, explicit_manager):
    origin = f"{scheme}://127.0.0.1"
    explicit = f"{origin}:{port}"
    producer = (origin if explicit_manager else explicit) + "/events"
    target = (explicit if explicit_manager else origin) + "/subscriptions/42"
    wire = LocalTransport(target, "")
    event_service = service(wire)
    event_service.xaddr = producer
    consumer = SimpleNamespace(url="http://127.0.0.1:9876/fixture", camera_ip="127.0.0.1")
    _, manager, decision = subscribe_push(
        event_service, consumer, "127.0.0.1", "PT105S", events.SUBSCRIPTION_MANAGER_BINDING,
    )
    assert manager is not None
    renewed = manager.Renew(TerminationTime="PT105S")
    assert renewed.TerminationTime - renewed.CurrentTime == timedelta(seconds=90)
    manager.Unsubscribe()
    assert [address for address, _ in wire.sent] == [producer, target, target]
    assert decision == "scoped_path"


@pytest.mark.parametrize("target,reason", [
    ("http://others.invalid:2020/subscriptions/42", "untrusted_endpoint"),
    ("https://127.0.0.1:2020/subscriptions/42", "scheme_mismatch"),
    ("http://127.0.0.1:80/subscriptions/42", "port_mismatch"),
    ("http://127.0.0.1:bad/subscriptions/42", "invalid_reference"),
    (BASE + "/PullPoint/subscriptions/42", "pullpoint_path"),
    (BASE + "?channel=private", "unscoped_query"),
    (BASE + "?SubscriptionId=private", "scoped_query"),
    (BASE, "unscoped_path"),
])
def test_inspector_explains_manager_selection_without_echoing_reference(tmp_path, monkeypatch, target, reason):
    wire = LocalTransport(target, "")
    worker = listener(tmp_path, Mock())
    monkeypatch.setattr(worker, "_open_events", lambda *args: (None, service(wire)))
    with ExitStack() as resources:
        _, manager = worker._connect_push(None, None, None, worker._generation, worker._stop, resources)
        state = events.ONVIF_INSPECTOR.state_snapshot()["cameras"]["test"]
        assert state["push_manager_decision"] == reason
        assert state["safe_renewal"] is (reason == "scoped_query")
        assert (manager is not None) == state["safe_renewal"]
        assert "private" not in str(state)
        worker._unsubscribe(worker._generation)
    assert len(wire.sent) == (2 if manager is not None else 1)


def test_equivalent_port_does_not_make_a_shared_path_unique():
    wire = LocalTransport("http://127.0.0.1:80/subscriptions/27", "")
    event_service = service(wire)
    event_service.xaddr = "http://127.0.0.1/subscriptions/27/"
    consumer = SimpleNamespace(url="http://127.0.0.1:9876/fixture", camera_ip="127.0.0.1")
    _, manager, decision = subscribe_push(
        event_service, consumer, "127.0.0.1", "PT105S", events.SUBSCRIPTION_MANAGER_BINDING,
    )
    assert manager is None and decision == "unscoped_path"
    assert len(wire.sent) == 1


@pytest.mark.parametrize("seconds", [105, 300, 600])
def test_push_request_grant_and_quiet_threshold_are_independent(tmp_path, monkeypatch, seconds):
    worker = listener(tmp_path, Mock())
    worker.camera.onvif.push_lease_seconds = seconds
    wire = LocalTransport(BASE + "/subscriptions/27", "")
    monkeypatch.setattr(worker, "_open_events", lambda *args: (None, service(wire)))
    with ExitStack() as stack:
        consumer, manager = worker._connect_push(None, None, None, worker._generation, worker._stop, stack)
        assert worker.lease_diagnostics()["push_requested_seconds"] == seconds
        assert worker._renew_margin() == 18  # Camera grants 90 seconds.
        response, stamp = worker._renew_push(
            manager, worker._generation, worker._stop, consumer, worker._subscription_expires_monotonic,
        )
        # The fixture advances 72 seconds to the renewal margin.
        stamp = stamp[0] + timedelta(seconds=72), stamp[1] + 72
        worker._record_renewal(response, received_at=stamp)
        assert worker.lease_diagnostics()["granted_seconds"] == 90
        assert worker._push.retry_after == stamp[1] + 90
        assert wire.sent[0][1].findtext(".//{*}InitialTerminationTime") == f"PT{seconds}S"
        assert wire.sent[1][1].findtext(".//{*}TerminationTime") == f"PT{seconds}S"
        worker._unsubscribe(worker._generation)
    worker._push.last_delivery = 0
    assert worker._push.delivery_state(105, 600, True) == "quiet"
    monkeypatch.setattr(events, "time", SimpleNamespace(monotonic=lambda: 100.0))
    previous = worker._reserve_push_lease()
    assert worker._push.retry_after >= 100 + seconds
    worker._finish_push_request(worker._generation, previous, TimeoutError())
    assert worker._push.retry_after == 100 + seconds


def test_invalid_push_policy_rejected():
    from pydantic import ValidationError
    from survng.app.config import OnvifConfig

    assert OnvifConfig().push_lease_seconds == 105
    assert "push_renewal_profile" not in OnvifConfig(push_renewal_profile="standard").model_dump()
    for values in ({"push_lease_seconds": 0}, {"push_lease_seconds": 601}, {"push_renewal_profile": "subscription_idx"}):
        with pytest.raises(ValidationError):
            OnvifConfig.model_validate(values)


@pytest.mark.parametrize("duration", [105, 300, 600])
def test_reload_preserves_previous_holdoff_even_if_replacement_stops(monkeypatch, tmp_path, duration):
    clock = [100.0]
    monkeypatch.setattr(events, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    delays = []
    starts = []

    async def wait(signal, delay):
        delays.append(delay)
        if len(delays) == 1:
            clock[0] += 5
            return True
        clock[0] += delay
        return False

    monkeypatch.setattr(events, "wait_until_signal", wait)
    for index in range(3):
        worker = listener(tmp_path, Mock())
        worker.camera.onvif.host = ("Camera.Test.", "camera.test", "CAMERA.TEST")[index]

        async def listen(*args):
            starts.append(clock[0])
            worker._push.retry_after = clock[0] + duration
            clock[0] += 10
            worker._stop.set()

        monkeypatch.setattr(worker, "_listen_push", listen)
        _exercise(worker)
    assert starts == [100, 100 + duration]
    assert delays == [duration - 10, duration - 15]


@pytest.mark.parametrize("released", [True, False])
def test_retired_push_owner_blocks_reload_until_cleanup(monkeypatch, tmp_path, released):
    clock = [0.0]
    monkeypatch.setattr(events, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    first, other = listener(tmp_path, Mock()), listener(tmp_path, Mock())
    starts = []

    async def listen(*args):
        starts.append(clock[0])
        other._stop.set()

    async def wait(signal, delay):
        clock[0] += 1
        state = other.lease_diagnostics()
        assert state["push_callback_wait_seconds"] == 1
        if delay == 0.25:
            assert state["push_waiting_for_owner"]
            assert state["push_holdoff_seconds"] is None
            return True
        assert not state["push_waiting_for_owner"]
        assert state["push_holdoff_seconds"] == delay - 1
        clock[0] += delay - 1
        return False

    async def retire(*args):
        first._stop.set()
        first._generation += 1
        previous = first._reserve_push_lease()
        clock[0] += 60
        first._finish_push_request(0, previous, TimeoutError())
        assert first._push.retry_after == 165
        await other._run_push(args[-2], asyncio.Event(), other._generation, other._stop)
        assert not starts
        assert not other.lease_diagnostics()["push_waiting_for_owner"]
        manager = Mock()
        if not released:
            manager.Unsubscribe.side_effect = TimeoutError()
        first._release_detached_resources(manager, None, 0)

    monkeypatch.setattr(first, "_listen_push", retire)
    monkeypatch.setattr(other, "_listen_push", listen)
    monkeypatch.setattr(events, "wait_until_signal", wait)
    _exercise(first)
    _exercise(other)
    assert starts == [61 if released else 165]


@pytest.mark.parametrize("requested,granted,renew", [
    (105, 600, False), (600, 105, False), (600, None, False),
    (105, 600, True), (600, 105, True), (600, None, True), (600, "stale", True),
    (600, "end_only", True),
])
def test_late_push_reply_hands_off_grant_without_reviving_status(
    monkeypatch, tmp_path, renew, requested, granted,
):
    first = listener(tmp_path, Mock())
    first.camera.onvif.push_lease_seconds = requested
    other = listener(tmp_path, Mock())
    clock = [0.0]
    monkeypatch.setattr(events, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(events, "PushConsumer", MagicMock())
    svc = service(LocalTransport(BASE, ""))
    monkeypatch.setattr(first, "_open_events", lambda *args: (None, svc))
    now = datetime.now(timezone.utc)
    manager = Mock()
    manager.Unsubscribe.side_effect = TimeoutError()

    def late(**kwargs):
        first._stop.set()
        first._generation += 1
        clock[0] += 5
        current = now + timedelta(seconds=clock[0])
        if granted == "end_only":
            return SimpleNamespace(TerminationTime=current + timedelta(seconds=105))
        if granted == "stale":
            return SimpleNamespace(CurrentTime=now, TerminationTime=now + timedelta(seconds=105))
        if granted is None:
            return SimpleNamespace()
        return SimpleNamespace(CurrentTime=current, TerminationTime=current + timedelta(seconds=granted))

    def subscribe(*args):
        if not renew:
            return late(), None, "unscoped"
        return SimpleNamespace(CurrentTime=now, TerminationTime=now + timedelta(seconds=105)), manager, "scoped_path"

    manager.Renew.side_effect = late
    monkeypatch.setattr(events, "subscribe_push", subscribe)

    async def listen(*args):
        with ExitStack() as stack:
            result = first._connect_push(None, None, None, 0, first._stop, stack)
            if renew:
                clock[0] = 100
                await first._manage_push_lease(*result, 0, first._stop, args[-2], asyncio.Event())
                first._release_detached_resources(manager, None, 0)
            else:
                assert result is None

    delays = []

    async def wait(signal, delay):
        delays.append(delay)
        return True

    monkeypatch.setattr(first, "_listen_push", listen)
    monkeypatch.setattr(events, "wait_until_signal", wait)
    _exercise(first)
    assert first.renewals == 0 and not first.connected
    assert first._subscription_expires_monotonic == (105 if renew else None)
    _exercise(other)
    expected = 105 if granted == "end_only" else granted if isinstance(granted, int) else requested
    assert delays == [expected]


def _handoff_worker(tmp_path, camera_id="handoff"):
    from survng.app.camera import CameraWorker
    from survng.app.camera_lifecycle import CameraLifecycleService, CameraRuntimeState

    motion = Mock()
    doorbell = Mock()
    instance = listener(tmp_path, motion, camera_id)
    instance.on_doorbell = doorbell
    capture = Mock()
    capture.threads.return_value = {}
    capture.wait_stopped.return_value = {}
    runtime = Mock()
    runtime.active_workers.return_value = []
    runtime.wait_stopped.return_value = True
    lifecycle = CameraLifecycleService(
        camera_id=camera_id, state=CameraRuntimeState(), capture=capture,
        onvif=instance, motion_runtime=runtime,
    )
    worker = CameraWorker.__new__(CameraWorker)
    worker.camera = instance.camera
    worker.lifecycle = lifecycle
    worker.handle_motion_event = motion
    worker.handle_doorbell_press = doorbell
    return worker


def _wait_push(predicate):
    end = time.monotonic() + 4
    while not predicate():
        assert time.monotonic() < end
        time.sleep(0.005)


def _handoff_post(url, active):
    parsed = urlsplit(url)
    with closing(HTTPConnection("127.0.0.1", parsed.port, timeout=2)) as client:
        payload = f"""
        <s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:n="http://docs.oasis-open.org/wsn/b-2"
            xmlns:tt="http://www.onvif.org/ver10/schema">
          <s:Body><n:Notify><n:NotificationMessage>
            <n:Topic>tns1:RuleEngine/CellMotionDetector/Motion</n:Topic>
            <n:Message><tt:Message PropertyOperation="Changed">
              <tt:Data><tt:SimpleItem Name="IsMotion" Value="{str(active).lower()}"/></tt:Data>
            </tt:Message></n:Message>
          </n:NotificationMessage></n:Notify></s:Body>
        </s:Envelope>""".encode()
        client.request("POST", parsed.path, payload, {"Content-Type": "application/soap+xml"})
        return client.getresponse().status


def test_push_keeps_one_live_callback_through_worker_replacement(tmp_path):
    from survng.app.onvif_handoff import PushContinuity

    first = _handoff_worker(tmp_path)
    first.camera.doorbell.enabled = True
    source = first.onvif
    wire = LocalTransport(BASE, "")
    source._open_events = lambda *args: (Mock(), service(wire))
    first.lifecycle.start()
    try:
        _wait_push(lambda: source.last_connected_at)
        generation = source.listener_generation
        url = source._push_consumer.url
        second = _handoff_worker(tmp_path)
        second.camera.name = "Changed name"
        second.camera.doorbell.enabled = True
        second.camera.doorbell.notify = "never"
        with PushContinuity([second.camera]) as continuity:
            continuity.prepare([first])
            continuity.park(first)
            assert second.camera.id in continuity.parked
            first.lifecycle.stop()
            before = time.time()
            for active in [True, False, True, False]:
                assert _handoff_post(url, active) == 202
            _wait_push(lambda: len(source.handoff.queue) == 4)
            after = time.time()
            continuity.adopt(second)
            assert second.onvif is second.lifecycle.onvif is source
            assert not first.handle_motion_event.called and not second.handle_motion_event.called
            second.lifecycle.start()
        calls = second.handle_motion_event.call_args_list
        assert [call.kwargs["active"] for call in calls] == [True, False, True, False]
        assert all(before <= call.kwargs["received_epoch"] <= after for call in calls)
        assert _handoff_post(url, True) == 202
        _wait_push(lambda: len(calls) == 5)
        assert source.listener_generation == generation
        assert len(wire.sent) == 1
        assert source.lease_diagnostics()["push_handoff_dropped"] == 0
        second.lifecycle.stop()
        assert not source.running
    finally:
        source.stop()


@pytest.mark.parametrize("change", ["password", "port", "transport", "enabled", "push_lease_seconds"])
def test_changed_push_inputs_do_not_inherit_listener(tmp_path, change):
    from survng.app.onvif_handoff import PushContinuity

    old, new = _handoff_worker(tmp_path), _handoff_worker(tmp_path)
    setattr(new.camera.onvif, change, {
        "password": "changed", "port": 81, "transport": "pullpoint", "enabled": False,
        "push_lease_seconds": 600,
    }[change])
    old.onvif._thread = Mock(is_alive=lambda: True)
    with PushContinuity([new.camera]) as continuity:
        continuity.park(old)
        assert not continuity.parked


def test_push_transfer_waits_for_inflight_target_and_bounds_backlog(tmp_path):
    from survng.app.onvif_handoff import PushContinuity

    old, new = _handoff_worker(tmp_path), _handoff_worker(tmp_path)
    source = old.onvif
    source._thread = Mock(is_alive=lambda: True)
    entered, release = threading.Event(), threading.Event()
    source.on_motion = lambda: (entered.set(), release.wait(2))
    now = datetime.now(timezone.utc)
    thread = threading.Thread(target=source.handoff.deliver, args=(source, source._stop, now, "on_motion"))
    thread.start()
    assert entered.wait(1)
    timer = threading.Timer(0.03, release.set)
    timer.start()
    with PushContinuity([new.camera]) as continuity:
        continuity.park(old)
        thread.join(1)
        timer.join(1)
        assert source.handoff.pending
        for _ in range(129):
            source.handoff.deliver(source, source._stop, now, "on_doorbell", "press")
        assert len(source.handoff.queue) == 128 and source.handoff.dropped == 1
        continuity.adopt(new)
        source.handoff.resume(source)
        assert new.handle_doorbell_press.call_count == 128
        assert not old.handle_doorbell_press.called


def test_disable_while_awaiting_admission_discards_parked_delivery(tmp_path):
    from survng.app.onvif_handoff import PushContinuity

    first, second = _handoff_worker(tmp_path), _handoff_worker(tmp_path)
    source = first.onvif
    wire = LocalTransport(BASE, "")
    source._open_events = lambda *args: (Mock(), service(wire))
    first.lifecycle.start()
    try:
        _wait_push(lambda: source.last_connected_at)
        with PushContinuity([second.camera]) as continuity:
            continuity.park(first)
            first.lifecycle.stop()
            continuity.adopt(second)
            assert _handoff_post(source._push_consumer.url, True) == 202
            _wait_push(lambda: len(source.handoff.queue) == 1)
            second.lifecycle.set_detection_enabled(False)
            assert not source.running and not source.handoff.queue
            assert source.handoff.dropped == 1
            second.lifecycle.set_detection_enabled(True)
            assert not second.handle_motion_event.called
    finally:
        source.stop()


def test_failed_settings_save_reuses_original_push_route_during_recovery(tmp_path):
    from survng.app.config import AppConfig
    from survng.app.manager_reload import ManagerGenerationLifecycle, ManagerReloadHooks

    first, second, recovery = [_handoff_worker(tmp_path) for _ in range(3)]
    source = first.onvif
    wire = LocalTransport(BASE, "")
    source._open_events = lambda *args: (Mock(), service(wire))

    def manager(worker):
        instance = Mock(workers={worker.camera.id: worker})

        def stop():
            instance.push_continuity.park(worker)
            worker.lifecycle.stop()
            return {}

        instance.stop_all_with_runtime_preferences.side_effect = stop
        instance.stop_all.side_effect = stop
        instance.start_all.side_effect = worker.lifecycle.start
        return instance

    first.lifecycle.start()
    try:
        _wait_push(lambda: source.last_connected_at)
        url = source._push_consumer.url
        second.camera.name = "New name"

        def fail(*args, **kwargs):
            assert second.onvif is source
            raise OSError("disk full")

        hooks = ManagerReloadHooks(
            active_storage_tasks=lambda _: [], active_ai_operations=lambda: {},
            prewarmer_running=lambda: False, stop_prewarmer=Mock(), start_prewarmer=Mock(),
            save_config=fail, publish_runtime=Mock(), refresh_runtime_caches=Mock(),
            storage_error=RuntimeError, ai_error=RuntimeError,
        )
        controller = ManagerGenerationLifecycle(
            lock=threading.RLock(), stopping=threading.Event(),
            manager_factory=Mock(side_effect=[manager(second), manager(recovery)]), hooks=hooks,
        )
        with pytest.raises(RuntimeError, match="previous configuration was restored"):
            controller.reload(
                AppConfig(cameras=[first.camera]), manager(first), AppConfig(cameras=[second.camera]), persist=True,
            )
        assert recovery.onvif is source
        assert _handoff_post(url, True) == 202
        _wait_push(lambda: recovery.handle_motion_event.called)
        assert not second.handle_motion_event.called
        assert len(wire.sent) == 1 and source.handoff.transfers == 2
        state = events.ONVIF_INSPECTOR.state_snapshot()["cameras"][source.camera.id]
        assert state["listener_generation"] == source.listener_generation
        recovery.lifecycle.stop()
    finally:
        source.stop()


def test_live_arrival_cannot_extend_startup_replay(tmp_path):
    order = []
    entered, release = threading.Event(), threading.Event()

    def callback(value, **kwargs):
        order.append((value, threading.current_thread(), kwargs.get("received_epoch")))
        if value == 1:
            entered.set()
            release.wait(2)

    source = listener(tmp_path, callback)
    bridge = source.handoff
    bridge.pending = True
    args = (source, source._stop, datetime.now(timezone.utc), "on_motion")
    bridge.deliver(*args, 1)
    bridge.deliver(*args, 2)
    startup = threading.Thread(target=bridge.resume, args=(source,))
    startup.start()
    assert entered.wait(1)
    live = threading.Thread(target=bridge.deliver, args=(*args, 3))
    live.start()
    live.join(0.05)
    release.set()
    startup.join(1)
    live.join(1)
    assert not startup.is_alive() and not live.is_alive()
    epoch = args[2].timestamp()
    assert order == [(1, startup, epoch), (2, startup, epoch), (3, live, epoch)]


@pytest.mark.parametrize("disable", [False, True])
def test_failed_capture_preserves_route_across_retries_until_start_or_disable(tmp_path, disable):
    from survng.app.onvif_handoff import PushContinuity

    first = _handoff_worker(tmp_path)
    source = first.onvif
    wire = LocalTransport(BASE, "")
    source._open_events = lambda *args: (Mock(), service(wire))
    first.lifecycle.start()
    try:
        _wait_push(lambda: source.last_connected_at)
        url = source._push_consumer.url
        second = _handoff_worker(tmp_path)
        state = events.ONVIF_INSPECTOR.state_snapshot()["cameras"][source.camera.id]
        assert state["listener_generation"] == source.listener_generation
        with PushContinuity([second.camera]) as continuity:
            continuity.prepare([first])
            continuity.park(first)
            first.lifecycle.stop()
            continuity.adopt(second)
        second.lifecycle.capture.start.side_effect = [False, OSError("offline"), True]
        before = time.time()
        for index, active in enumerate([True, False], 1):
            assert _handoff_post(url, active) == 202
            _wait_push(lambda: len(source.handoff.queue) == index)
            with pytest.raises(RuntimeError):
                second.lifecycle.start()
            assert source.running and source.lease_diagnostics()["push_handoff_retry_pending"]
            assert source._push_consumer.url == url
            assert not second.handle_motion_event.called
        after = time.time()
        if disable:
            second.lifecycle.set_detection_enabled(False)
            assert not source.running and source.handoff.dropped == 2
            assert not second.handle_motion_event.called
        else:
            second.lifecycle.start()
            calls = second.handle_motion_event.call_args_list
            assert [c.kwargs["active"] for c in calls] == [True, False]
            assert all(before <= c.kwargs["received_epoch"] <= after for c in calls)
            assert not source.handoff.dropped and len(wire.sent) == 1
        assert not source.handoff.queue and not source.handoff.retry_pending
        second.lifecycle.stop()
    finally:
        source.stop()


def test_busy_preflight_releases_fleet_and_preserves_accepted_work(tmp_path, monkeypatch):
    from survng.app import onvif_handoff as handoff

    monkeypatch.setattr(handoff, "QUIESCE_SECONDS", 0.05)
    workers = [_handoff_worker(tmp_path, name) for name in ("peer", "busy")]
    entered, release = threading.Event(), threading.Event()
    calls = []

    def slow(*args, active, received_epoch):
        calls.append((active, received_epoch))
        entered.set()
        release.wait(3)

    busy = workers[-1].onvif
    busy.on_motion = slow
    try:
        for worker in workers:
            worker.onvif._open_events = lambda *args: (Mock(), service(LocalTransport(BASE, "")))
            worker.lifecycle.start()
        _wait_push(lambda: all(w.onvif.last_connected_at for w in workers))
        url = busy._push_consumer.url
        assert _handoff_post(url, True) == 202 and entered.wait(1)
        assert _handoff_post(url, False) == 202
        accepted = time.time()
        with pytest.raises(handoff.PushPreflightBusy), handoff.PushContinuity(
            [worker.camera for worker in workers]
        ) as continuity:
            continuity.prepare(workers)
        assert busy.handoff.timeouts == 1 and busy._push_consumer.url == url
        assert all(w.onvif.running and not w.onvif.handoff.pending for w in workers)
        release.set()
        assert _handoff_post(workers[0].onvif._push_consumer.url, True) == 202
        _wait_push(lambda: len(calls) == 2 and workers[0].handle_motion_event.called)
        assert [item[0] for item in calls] == [True, False]
        assert calls[-1][1] <= accepted
    finally:
        release.set()
        for worker in workers:
            worker.lifecycle.stop()


def test_preflight_covers_camera_started_before_controls_quiesce(tmp_path):
    from survng.app.onvif_handoff import PushContinuity

    first, second = _handoff_worker(tmp_path), _handoff_worker(tmp_path)
    source = first.onvif
    source._open_events = lambda *args: (Mock(), service(LocalTransport(BASE, "")))
    try:
        with PushContinuity([second.camera]) as continuity:
            continuity.prepare([first])
            first.lifecycle.start()
            _wait_push(lambda: source.last_connected_at)
            assert _handoff_post(source._push_consumer.url, True) == 202
            _wait_push(lambda: source.notifications_received == 1)
            continuity.park(first)
            first.lifecycle.stop()
            continuity.adopt(second)
            second.lifecycle.start()
        _wait_push(lambda: second.handle_motion_event.called)
        assert not first.handle_motion_event.called
        second.handle_motion_event.assert_called_once()
        second.lifecycle.stop()
    finally:
        source.stop()


def test_stalled_routes_borrow_bounded_workers_and_release_them_when_idle(monkeypatch):
    from survng.app.onvif_push_consumer import PushConsumer

    async def exercise():
        scheduler = events.PushScheduler()
        pool = scheduler.dispatch
        pool.spare_idle_seconds = 0.1
        consumers = [
            PushConsumer((socket.AF_INET, (address, 2020)))
            for address in ["127.0.0.1"] * 3 + ["127.0.0.2", "127.0.0.3"]
        ]
        entered = [threading.Event() for _ in consumers]
        release = [threading.Event() for _ in consumers]
        seen = [[] for _ in consumers]

        def enqueue(i, value):
            assert consumers[i].enqueue([events._RawOnvifNotification("Motion", "motion", value, ())])

        def callback(batch, i, _stop):
            seen[i].append(batch[0].message_xml)
            if batch[0].message_xml == "hold":
                entered[i].set()
                release[i].wait(5)

        deliveries = [
            events.OrderedDelivery(c, pool, callback, i, threading.Event(), asyncio.Event())
            for i, c in enumerate(consumers)
        ]

        async def until(predicate):
            async with asyncio.timeout(1):
                while not predicate():
                    await asyncio.sleep(0.002)

        try:
            for delivery in deliveries:
                delivery.start()
            assert len(pool.threads) == 2
            for i in range(2):
                enqueue(i, "hold")
                await until(entered[i].is_set)
            # Queue both peers before the scheduler can process its first
            # timer. Progress must not depend on another arrival.
            enqueue(2, "hold")
            enqueue(3, "hold")
            await until(lambda: entered[2].is_set() and entered[3].is_set())
            for i in range(4):
                enqueue(i, "after")
            # Both a same-source and an unrelated peer acquired a turn while
            # both original workers were still stalled. No fifth thread.
            assert len(pool.threads) == 4
            wait = Mock()
            monkeypatch.setattr(consumers[4].flow, "worker_wait", wait)
            enqueue(4, "healthy")
            await asyncio.sleep(0.04)
            assert len(pool.threads) == 4 and not seen[4]
            assert seen[:4] == [["hold"]] * 4
            release[2].set()
            await until(lambda: seen[4] and len(seen[2]) == 2)
            wait.assert_called_once_with()
            assert seen[4] == ["healthy"]
            for gate in release:
                gate.set()
            await until(lambda: len(pool.threads) == 2)
            assert seen[:4] == [["hold", "after"]] * 4
        finally:
            for gate in release:
                gate.set()
            await asyncio.gather(*(delivery.finish() for delivery in deliveries))
            scheduler.close()
            for consumer in consumers:
                consumer.close()

    asyncio.run(exercise())


def test_port_edit_inherits_only_same_camera_host_lease_exclusion():
    registry = events.PushAdmissions()
    old, new = ("gate", "camera", 80), ("gate", "camera", 8000)
    owner = object()
    assert registry.claim(old, owner, 1) == 0
    assert registry.claim(new, object(), 2) is None
    assert registry.claim(("peer", "camera", 80), object(), 2) == 0
    assert registry.claim(("gate", "other", 80), object(), 2) == 0
    registry.release(old, owner, 600, 2)
    assert registry.claim(new, object(), 3) == 600


def test_push_revocation_precedes_stalled_frame_cleanup(tmp_path, monkeypatch):
    from survng.app import camera_lifecycle

    worker = _handoff_worker(tmp_path)
    source = worker.onvif
    source._open_events = lambda *args: (Mock(), service(LocalTransport(BASE, "")))
    monkeypatch.setattr(camera_lifecycle, "MOTION_THREAD_STOP_TIMEOUT_SECONDS", 0.01)
    worker.lifecycle.start()
    try:
        _wait_push(lambda: source.last_connected_at)
        route = source._push_consumer
        with worker.lifecycle.state.detection_work() as admitted:
            assert admitted
            with pytest.raises(camera_lifecycle.DetectionShutdownIncomplete):
                worker.lifecycle.set_detection_enabled(False)
            assert route.closed and not source.running
            assert not worker.handle_motion_event.called
        state = events.ONVIF_INSPECTOR.state_snapshot()["cameras"][source.camera.id]
        assert state["last_retired_push_flow"]["reason"] == "detection_disabled"
    finally:
        worker.lifecycle.stop()
