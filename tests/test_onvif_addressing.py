"""Check ONVIF addressing and HTTP peer selection without contacting a camera."""
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import onvif
import pytest
import requests
import zeep
from lxml import etree
from zeep.transports import Transport
from zeep.wsse.username import UsernameToken

from survng.app.onvif_events import (
    SUBSCRIPTION_MANAGER_BINDING, _SubscriptionManagerAddressing,
)
from survng.app.onvif_transport import CancellableSession

WSA = "http://www.w3.org/2005/08/addressing"
ENDPOINT = "http://fixture.invalid/onvif/subscription/123"


class OfflineTransport(Transport):
    def load(self, url):
        if url.startswith(("http://", "https://")):
            raise AssertionError("Test must not fetch remote WSDLs")
        return super().load(url)

    def post_xml(self, *args, **kwargs):
        raise AssertionError("Test must not send requests")


@pytest.fixture
def client():
    wsdl = Path(onvif.__file__).parent.parent / "wsdl" / "events.wsdl"
    transport = OfflineTransport()
    try:
        yield zeep.Client(
            str(wsdl), transport=transport, settings=zeep.Settings(strict=False),
            wsse=UsernameToken("fixture", "fixture", use_digest=True),
            plugins=[_SubscriptionManagerAddressing()],
        )
    finally:
        transport.session.close()


def envelope(client, binding, operation, **kwargs):
    service = client.create_service(binding, ENDPOINT)
    return service._binding._create(
        operation, (), kwargs, client=client, options=service._binding_options,
    )[0]


def check_addressing(xml, action):
    for name in ("Action", "To", "MessageID"):
        assert len(xml.findall(f".//{{{WSA}}}{name}")) == 1
    assert xml.findtext(f".//{{{WSA}}}Action") == action
    assert xml.findtext(f".//{{{WSA}}}To") == ENDPOINT
    assert xml.findtext(f".//{{{WSA}}}MessageID").startswith("urn:uuid:")
    assert len(xml.xpath("//*[local-name()='Security']")) == 1


@pytest.mark.parametrize("operation", ["Renew", "Unsubscribe"])
def test_manager_requests_receive_addressing_and_keep_security(client, operation):
    kwargs = {"TerminationTime": "PT1H"} if operation == "Renew" else {}
    xml = envelope(client, SUBSCRIPTION_MANAGER_BINDING, operation, **kwargs)
    check_addressing(xml, "http://docs.oasis-open.org/wsn/bw-2/SubscriptionManager/" + operation + "Request")
    if operation == "Renew":
        assert xml.xpath("//*[local-name()='TerminationTime']/text()") == ["PT1H"]
    second = envelope(client, SUBSCRIPTION_MANAGER_BINDING, operation, **kwargs)
    assert second.findtext(f".//{{{WSA}}}MessageID") != xml.findtext(f".//{{{WSA}}}MessageID")


@pytest.mark.parametrize("binding,operation,kwargs", [
    ("EventBinding", "CreatePullPointSubscription", {"InitialTerminationTime": "PT1H"}),
    ("PullPointSubscriptionBinding", "PullMessages", {"Timeout": "PT5S", "MessageLimit": 10}),
])
def test_automatically_addressed_operations_are_not_duplicated(client, binding, operation, kwargs):
    binding = "{http://www.onvif.org/ver10/events/wsdl}" + binding
    service = client.create_service(binding, ENDPOINT)
    expected_action = service._binding.get(operation).abstract.wsa_action
    assert expected_action
    check_addressing(envelope(client, binding, operation, **kwargs), expected_action)


def test_explicit_addressing_is_preserved_without_duplicate_headers(client):
    message_id = etree.Element(f"{{{WSA}}}MessageID")
    message_id.text = "urn:uuid:explicit-test-id"
    xml = envelope(client, SUBSCRIPTION_MANAGER_BINDING, "Renew",
                   TerminationTime="PT1H", _soapheaders=[message_id])
    check_addressing(xml, "http://docs.oasis-open.org/wsn/bw-2/SubscriptionManager/RenewRequest")
    assert xml.findtext(f".//{{{WSA}}}MessageID") == message_id.text


def test_push_session_pins_the_tcp_peer_selected_during_discovery(monkeypatch):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.headers["Host"], self.path))
            # HTTP/1.0 closes each reply, forcing a new connection per operation.
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    host = "camera.fixture.invalid"
    ip = "127.0.0.1"
    lookups = []

    def resolve(name, port, family, socktype):
        lookups.append((name, port))
        assert name == host
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.2", port)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port)),
        ]

    with HTTPServer((ip, 0), Handler) as server, CancellableSession(pin_host=host) as session:
        port = server.server_port
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        monkeypatch.setattr(socket, "getaddrinfo", resolve)
        try:
            assert session.pinned_peer is None
            assert session.post(f"http://{host}:{port}/discover", timeout=2).status_code == 204
            assert session.pinned_peer == (socket.AF_INET, (ip, port))
            assert session.post(f"http://{host}:{port}/subscribe", timeout=2).status_code == 204
            assert session.post(f"http://{ip}:{port}/manager", timeout=2).status_code == 204
            with pytest.raises(requests.exceptions.ConnectionError):
                session.post(f"http://other.fixture.invalid:{port}/foreign", timeout=2)
            session.cancel()
            with pytest.raises(requests.exceptions.ConnectionError):
                session.post(f"http://{host}:{port}/cancelled", timeout=2)
        finally:
            server.shutdown()
            server_thread.join(2)

    assert lookups == [(host, port)]
    assert seen == [
        (f"{host}:{port}", "/discover"),
        (f"{host}:{port}", "/subscribe"),
        (f"{ip}:{port}", "/manager"),
    ]
