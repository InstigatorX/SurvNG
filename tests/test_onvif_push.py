"""Exercise the worker and bundled WS-Notification bindings without a camera."""
import socket
import threading
import time
from concurrent.futures import Future
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import BadStatusLine, HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit
from types import SimpleNamespace
from unittest.mock import Mock

import onvif
import pytest
import zeep
from lxml import etree
from requests import Response
from zeep.exceptions import Fault

from survng.app import onvif_events as events
from survng.app.onvif_transport import discovery_camera_class
from survng.app.config import CameraConfig
from survng.app.onvif_push_consumer import PushConsumer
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
            payload += """
                <n:CurrentTime>2026-04-12T12:00:00Z</n:CurrentTime>
                <n:TerminationTime>2026-04-12T12:01:30Z</n:TerminationTime>
            """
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
        service(transport), consumer, "127.0.0.1", events.PUSH_LEASE, events.SUBSCRIPTION_MANAGER_BINDING
    )


def test_soap_consumer_address_lease_and_manager_epr():
    transport = LocalTransport(
        BASE, '<a:ReferenceParameters><t:SubscriptionId xmlns:t="urn:test">42</t:SubscriptionId></a:ReferenceParameters>'
    )
    response, manager = subscribe(transport)
    assert response.TerminationTime > response.CurrentTime
    manager.Renew(TerminationTime=events.PUSH_LEASE)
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
    response, manager = subscribe(wire)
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
    _, manager = subscribe_push(
        event_service, consumer, host, events.PUSH_LEASE, events.SUBSCRIPTION_MANAGER_BINDING,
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
    _, manager = subscribe_push(
        event_service, consumer, "camera.test", events.PUSH_LEASE, events.SUBSCRIPTION_MANAGER_BINDING,
    )
    assert manager is not None
    assert wire.sent[0][0] == producer


def listener(tmp_path, on_motion):
    camera = CameraConfig.model_validate({
        "id": "test", "name": "Camera", "stream_url": "rtsp://fixture.invalid/main",
        "onvif": {"host": "127.0.0.1", "port": 2020, "enabled": True, "transport": "push"},
    })
    return events.OnvifEventListener(camera, on_motion, cache_dir=tmp_path)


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
            assert deadline > clock[0]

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
    worker._run()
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
    response, manager = subscribe(LocalTransport(target, params))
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
    worker.start()
    try:
        assert received.wait(4), worker.last_error
        assert worker.connected is not reply_lost
        assert wire.status == 202
        assert callback.call_args.kwargs["active"]
        assert worker.last_topic == "tns1:RuleEngine/CellMotionDetector/Motion"
    finally:
        worker.stop()
    assert not worker.connected and not worker.running
    assert worker._push_consumer is None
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
        return SimpleNamespace(), manager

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
    monkeypatch.setattr(events, "subscribe_push", lambda *args: (grant, manager))
    with pytest.raises(RuntimeError, match="lifetime"):
        worker._listen_push(None, None, None, worker._generation, worker._stop)
    manager.Renew.assert_not_called()
    manager.Unsubscribe.assert_called_once_with()
    assert not worker.connected and worker._push_consumer is None


def test_push_unsupported_does_not_initiate_pullpoint(monkeypatch, tmp_path):
    worker = listener(tmp_path, Mock())
    pull = Mock(side_effect=AssertionError("implicit downgrade"))
    monkeypatch.setattr(worker, "_subscribe", pull)
    monkeypatch.setattr(worker, "_listen_push", Mock(side_effect=RuntimeError("fault /secret-path")))
    waits = []

    def wait(seconds):
        waits.append(seconds)
        return len(waits) >= 2

    monkeypatch.setattr(worker._stop, "wait", wait)
    worker._run()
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
    monkeypatch.setattr(events, "subscribe_push", lambda *args: (grant, manager))
    monkeypatch.setattr(worker, "_subscription_renewal_due", lambda: True)

    pending = Future()
    start = Mock(return_value=pending)
    monkeypatch.setattr(worker, "_start_push_renewal", start)
    _advance_receiver(monkeypatch, clock, observed, pending)
    if not release_ok:
        manager.Unsubscribe.side_effect = TimeoutError("lost release")
    worker._listen_push(None, None, None, worker._generation, worker._stop)
    assert observed == [140.0] and worker.motion_events_received == 1
    assert clock[0] == 245.0
    start.assert_called_once_with(manager)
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
    _advance_receiver(monkeypatch, clock, observed)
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
            worker._listen_push(None, None, None, worker._generation, worker._stop)
    else:
        worker._listen_push(None, None, None, worker._generation, worker._stop)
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
        worker._push.retry_after = events.time.monotonic() + events.PUSH_LEASE_SECONDS
        raise ConnectionError("private callback")

    def wait(seconds):
        deadlines.append(seconds)
        return True

    monkeypatch.setattr(worker, "_listen_push", fail)
    monkeypatch.setattr(worker._stop, "wait", wait)
    worker._run()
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
    monkeypatch.setattr(events, "subscribe_push", lambda *args: (grant, manager))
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
    monkeypatch.setattr(events, "subscribe_push", lambda *args: (grant, manager))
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


def _advance_receiver(monkeypatch, clock, observed, pending=None):
    """Send one motion after SOAP failure, then run to the admission deadline."""
    def receive(consumer, timeout):
        if pending is not None and not pending.done():
            clock[0] += 40
            pending.set_exception(TimeoutError("lost answer"))
            return []
        if not observed:
            observed.append(clock[0])
            return events.OnvifEventListener._raw_pullmessages_notifications("""
                <Notify><NotificationMessage><Topic>tns1:RuleEngine/CellMotionDetector/Motion</Topic>
                <Message><Message><Data><SimpleItem Name="IsMotion" Value="true"/>
                </Data></Message></Message></NotificationMessage></Notify>
            """)
        clock[0] += timeout
        assert clock[0] <= 246
        return []

    monkeypatch.setattr(PushConsumer, "receive", receive)


def test_renew_reply_after_old_expiry_keeps_accepting_callbacks(tmp_path, monkeypatch):
    from survng.app import onvif_push_consumer as push

    worker = listener(tmp_path, Mock())
    clock = [100.0]
    fake = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(events, "time", fake)
    monkeypatch.setattr(push, "time", fake)
    worker._subscription_expires_monotonic = worker._push.retry_after = 105
    worker._subscription_granted_lifetime_seconds = 30
    pending = Future()
    monkeypatch.setattr(worker, "_start_push_renewal", lambda manager: pending)
    now = datetime.now(timezone.utc)
    grant = SimpleNamespace(CurrentTime=now, TerminationTime=now + timedelta(seconds=60))
    with PushConsumer((socket.AF_INET, ("127.0.0.1", 2020))) as consumer:
        worker._push_consumer = consumer
        original = consumer.receive

        def receive(timeout):
            if not pending.done():
                clock[0] = 106
                pending.set_result((grant, (now, clock[0])))
                assert not worker.connected and worker.push_delivery_state == "uncertain"
                assert consumer.enqueue(worker._raw_pullmessages_notifications("""
                    <Notify><NotificationMessage><Topic>Motion</Topic><Message><Message>
                    <Data><SimpleItem Name="IsMotion" Value="true"/></Data>
                    </Message></Message></NotificationMessage></Notify>"""))
                return original(0)
            worker._stop.set()
            return []

        monkeypatch.setattr(consumer, "receive", receive)
        worker._serve_push(consumer, Mock(), worker._generation, worker._stop)
        assert worker.motion_events_received == worker.renewals == 1
        assert worker._subscription_expires_monotonic == 166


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
        worker._record_renewal(grant, push=True)
    assert worker.connected and worker.push_delivery_state == "quiet"
    worker._deliver_push_batch(batch, worker._generation, worker._stop)
    assert worker.push_delivery_state == "verified"
    clock[0] += 106
    assert not worker.connected and worker.push_delivery_state == "down"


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
