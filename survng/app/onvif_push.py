"""WS-BaseNotification subscription setup using the existing events WSDL."""
from __future__ import annotations

from copy import deepcopy
import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from .onvif_push_consumer import PushConsumer
from .onvif_transport import canonical_onvif_host

PRODUCER_BINDING = "{http://www.onvif.org/ver10/events/wsdl}NotificationProducerBinding"
SUBSCRIBE_ACTION = "http://docs.oasis-open.org/wsn/bw-2/NotificationProducer/SubscribeRequest"
WSA = "http://www.w3.org/2005/08/addressing"
WSN = "http://docs.oasis-open.org/wsn/b-2"


class PushSubscribeError(RuntimeError):
    """Only constant stage and class names are safe for reporting."""


def push_request_rejected(exc: BaseException | None) -> bool:
    """A coded SOAP sender fault confirms the camera rejected the request."""
    from zeep.exceptions import Fault

    if isinstance(exc, PushSubscribeError):
        exc = exc.__cause__
    return isinstance(exc, Fault) and re.split(r"[:}]", str(exc.code))[-1] in {
        "Sender", "Client",
    }


def subscribe_error(exc: Exception) -> str:
    """Expose only exception classes, never SOAP bodies, endpoints or tokens."""
    labels = []
    current: BaseException | None = exc
    for _ in range(6):
        if current is None:
            break
        label = type(current).__name__
        if label in labels:
            break
        labels.append(label)
        current = current.__cause__ or current.__context__
    return "Subscribe: " + " / ".join(labels)


def _reply_to():
    from lxml import etree

    reply = etree.Element(f"{{{WSA}}}ReplyTo", nsmap={"wsa": WSA})
    etree.SubElement(reply, f"{{{WSA}}}Address").text = WSA + "/anonymous"
    return reply


class _ReferenceHeaders:
    """WS-Addressing EPR parameters belong only to this lease's manager."""

    def __init__(self, parameters):
        self.parameters = parameters

    def egress(self, envelope, http_headers, operation, binding_options):
        from zeep.wsdl.utils import get_or_create_header

        header = get_or_create_header(envelope)
        for element in self.parameters:
            item = deepcopy(element)
            item.set(f"{{{WSA}}}IsReferenceParameter", "true")
            header.append(item)
        return envelope, http_headers

    @staticmethod
    def ingress(envelope, http_headers, operation):
        return envelope, http_headers


def _endpoint(address: str, hosts: set[str]):
    url = urlsplit(address)
    if (
        url.scheme not in ("http", "https")
        or canonical_onvif_host(url.hostname or "") not in hosts
        or url.username is not None
        or url.password is not None
        or url.fragment
        or any(char.isspace() or ord(char) < 32 for char in address)
    ):
        raise ValueError("untrusted ONVIF endpoint")
    return url


def _effective_port(endpoint) -> int:
    if endpoint.port is not None:
        return endpoint.port
    return 443 if endpoint.scheme == "https" else 80


class RenewOnly:
    """Vendor selectors never authorize cancellation, including orphan cleanup."""

    def __init__(self, service):
        self.Renew = service.Renew


def _matches_profile(profile, producer, target) -> bool:
    if target.hostname != producer.hostname or producer.query:
        return False
    if profile == "tapo_path":
        return (
            producer.path == "/onvif/service" and not target.query
            and re.fullmatch(r"/[a-fA-F0-9]{32}", target.path) is not None
        )
    paths = {"subscription_idx": "/onvif/Subscription", "notification_idx": "/onvif/Notification"}
    return (
        producer.path == "/onvif/event_service" and target.path == paths.get(profile)
        and re.fullmatch(r"Idx=[0-9]{1,20}", target.query) is not None
    )


def _manager(client, reference, producer, hosts, binding, profile="standard") -> tuple[Any, str]:
    """A general event service or a shared manager cannot identify our lease."""
    from lxml import etree

    address = getattr(reference, "Address", None)
    if not isinstance(address, str):
        address = getattr(address, "_value_1", None)
    if not isinstance(address, str) or not address.strip():
        return None, "missing_address"
    address = address.strip()
    try:
        target = _endpoint(address, hosts)
    except ValueError:
        return None, "untrusted_endpoint"
    if target.scheme != producer.scheme:
        return None, "scheme_mismatch"
    if _effective_port(target) != _effective_port(producer):
        return None, "port_mismatch"
    parameters = getattr(reference.ReferenceParameters, "_value_1", None) or []
    if profile == "auto" and reference.ReferenceParameters is None:
        # Structural observations only. A changing selector can still refer
        # to shared state. These matches never produce a manager proxy.
        for candidate in ("subscription_idx", "notification_idx"):
            if _matches_profile(candidate, producer, target):
                return None, "auto_unproven_" + candidate
        if (
            producer.path == "/onvif/service" and target.hostname == producer.hostname
            and not producer.query and not target.query
            and re.fullmatch(r"/[a-zA-Z0-9_-]{12}", target.path)
        ):
            return None, "auto_unproven_opaque12"
    if profile not in {"auto", "standard"}:
        # Require an exact shape. No fallback to a broader manager policy.
        if reference.ReferenceParameters is not None or not _matches_profile(profile, producer, target):
            return None, "profile_mismatch"
        return RenewOnly(client.create_service(binding, address)), "renew_only_" + profile
    if any(
        not isinstance(p, etree._Element)
        or etree.QName(p).namespace in (
            WSA, "http://www.w3.org/2003/05/soap-envelope",
            "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd",
        )
        for p in parameters
    ):
        return None, "unsupported_parameters"
    # A path distinct from the producer can still name a shared service.
    # Do not treat channel, port, a generic query or vendor routing metadata
    # as permission to renew or cancel potentially unrelated subscriptions.
    path = target.path.rstrip("/").lower()
    if "pullpoint" in path or "pullsubscription" in path:
        return None, "pullpoint_path"
    identifiers = {"subscriptionid", "subscriptionkey", "subscriptionreference", "subscriptiontoken"}
    scoped_header = any(
        etree.QName(p).localname.lower() in identifiers and (p.text or "").strip()
        for p in parameters
    )
    scoped_query = any(
        key.lower() in identifiers and value.strip()
        for key, value in parse_qsl(target.query)
    )
    scoped_path = re.search(
        r"/(?:subscriptions?|subscriptionmanager)[/_-](?:[0-9]+|[a-f0-9-]{8,})$", path
    )
    if scoped_header:
        decision = "scoped_header"
    elif scoped_query:
        decision = "scoped_query"
    elif scoped_path and path != producer.path.rstrip("/").lower():
        decision = "scoped_path"
    elif target.query:
        return None, "unscoped_query"
    elif parameters:
        return None, "unscoped_parameters"
    else:
        return None, "unscoped_path"
    if parameters:
        client.plugins.append(_ReferenceHeaders(parameters))
    return client.create_service(binding, address), decision


def subscribe_push(
    events: Any, consumer: PushConsumer, host: str, duration: str,
    manager_binding: str, profile: str = "standard",
) -> tuple[Any, Any, str]:
    client = events.zeep_client
    hosts = {canonical_onvif_host(host), canonical_onvif_host(consumer.camera_ip)}
    endpoint = _endpoint(events.xaddr, hosts)
    producer = client.create_service(PRODUCER_BINDING, events.xaddr)
    # Gate returns malformed HTTP when the consumer address redeclares
    # WS-Addressing locally. Declare both namespaces on the envelope.
    client.set_ns_prefix("a", WSA)
    client.set_ns_prefix("n", WSN)
    # Use the same WS-Security Created value in the digest and in the header.
    # The event client is private to this Push lease.
    if client.wsse is not None:
        client.wsse.zulu_timestamp = True
    try:
        subscription = producer.Subscribe(
            _soapheaders=[_reply_to()],
            ConsumerReference={"Address": consumer.url},
            InitialTerminationTime=duration,
        )
    except Exception as exc:
        raise PushSubscribeError(subscribe_error(exc)) from exc
    if not getattr(subscription, "SubscriptionReference", None):
        raise RuntimeError("ONVIF Push response lacks a subscription reference")
    try:
        manager, decision = _manager(
            client, subscription.SubscriptionReference, endpoint, hosts, manager_binding, profile
        )
    except (AttributeError, ValueError, TypeError):
        # Keep listening for the granted interval, including cameras that
        # accept Push but return an unusable endpoint reference.
        manager, decision = None, "invalid_reference"
    return subscription, manager, decision
