from __future__ import annotations

import sys
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from xml.etree import ElementTree

from survng.app.config import CameraConfig
from survng.app.onvif_events import (
    OnvifEventListener,
    STOP_FORCE_SECONDS,
    STOP_GRACE_SECONDS,
    _PullMessagesResponseCapture,
)


REOLINK_PULLMESSAGES_XML = """
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
        xmlns:tev="http://www.onvif.org/ver10/events/wsdl"
        xmlns:wsnt="http://docs.oasis-open.org/wsn/b-2"
        xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <tev:PullMessagesResponse>
            <wsnt:NotificationMessage>
                <wsnt:Topic Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet">tns1:VideoSource/MotionAlarm</wsnt:Topic>
                <wsnt:Message><tt:Message><tt:Data><tt:SimpleItem Name="State" Value="true" /></tt:Data></tt:Message></wsnt:Message>
            </wsnt:NotificationMessage>
            <wsnt:NotificationMessage>
                <wsnt:Topic Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet">tns1:RuleEngine/MyRuleDetector/VehicleDetect</wsnt:Topic>
                <wsnt:Message><tt:Message><tt:Data><tt:SimpleItem Name="State" Value="true" /></tt:Data></tt:Message></wsnt:Message>
            </wsnt:NotificationMessage>
            <wsnt:NotificationMessage>
                <wsnt:Topic Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet">tns1:RuleEngine/MyRuleDetector/DogCatDetect</wsnt:Topic>
                <wsnt:Message><tt:Message><tt:Data><tt:SimpleItem Name="State" Value="true" /></tt:Data></tt:Message></wsnt:Message>
            </wsnt:NotificationMessage>
            <wsnt:NotificationMessage>
                <wsnt:Topic Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet">tns1:RuleEngine/MyRuleDetector/PeopleDetect</wsnt:Topic>
                <wsnt:Message><tt:Message><tt:Data><tt:SimpleItem Name="State" Value="true" /></tt:Data></tt:Message></wsnt:Message>
            </wsnt:NotificationMessage>
            <wsnt:NotificationMessage>
                <wsnt:Topic Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet">tns1:RuleEngine/MyRuleDetector/FaceDetect</wsnt:Topic>
                <wsnt:Message><tt:Message><tt:Data><tt:SimpleItem Name="State" Value="true" /></tt:Data></tt:Message></wsnt:Message>
            </wsnt:NotificationMessage>
            <wsnt:NotificationMessage>
                <wsnt:Topic Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet">tns1:VideoSource/MotionAlarm</wsnt:Topic>
                <wsnt:Message><tt:Message><tt:Data><tt:SimpleItem Name="State" Value="false" /></tt:Data></tt:Message></wsnt:Message>
            </wsnt:NotificationMessage>
            <wsnt:NotificationMessage>
                <wsnt:Topic Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet">tns1:RuleEngine/MyRuleDetector/VehicleDetect</wsnt:Topic>
                <wsnt:Message><tt:Message><tt:Data><tt:SimpleItem Name="State" Value="false" /></tt:Data></tt:Message></wsnt:Message>
            </wsnt:NotificationMessage>
            <wsnt:NotificationMessage>
                <wsnt:Topic Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet">tns1:RuleEngine/MyRuleDetector/DogCatDetect</wsnt:Topic>
                <wsnt:Message><tt:Message><tt:Data><tt:SimpleItem Name="State" Value="false" /></tt:Data></tt:Message></wsnt:Message>
            </wsnt:NotificationMessage>
            <wsnt:NotificationMessage>
                <wsnt:Topic Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet">tns1:RuleEngine/MyRuleDetector/PeopleDetect</wsnt:Topic>
                <wsnt:Message><tt:Message><tt:Data><tt:SimpleItem Name="State" Value="false" /></tt:Data></tt:Message></wsnt:Message>
            </wsnt:NotificationMessage>
            <wsnt:NotificationMessage>
                <wsnt:Topic Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet">tns1:RuleEngine/MyRuleDetector/FaceDetect</wsnt:Topic>
                <wsnt:Message><tt:Message><tt:Data><tt:SimpleItem Name="State" Value="false" /></tt:Data></tt:Message></wsnt:Message>
            </wsnt:NotificationMessage>
        </tev:PullMessagesResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>
"""

LEGACY_PULLMESSAGES_XML = """
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
        xmlns:tev="http://www.onvif.org/ver10/events/wsdl"
        xmlns:wsnt="http://docs.oasis-open.org/wsn/b-2"
        xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <tev:PullMessagesResponse>
            <wsnt:NotificationMessage>
                <wsnt:Topic>tns1:RuleEngine/CellMotionDetector/Motion</wsnt:Topic>
                <wsnt:Message><tt:Message><tt:Data><tt:SimpleItem Name="IsMotion" Value="true" /></tt:Data></tt:Message></wsnt:Message>
            </wsnt:NotificationMessage>
        </tev:PullMessagesResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>
"""


def camera(*, onvif: bool = False) -> CameraConfig:
    return CameraConfig.model_validate(
        {
            "id": "gate",
            "name": "Gate",
            "stream_url": "rtsp://example.invalid/main",
            "onvif": {
                "enabled": onvif,
                "host": "example.invalid",
                "username": "admin",
            },
        }
    )


class CaptureProtocolTest(unittest.TestCase):
    def test_onvif_response_arriving_after_stop_does_not_emit_callback(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        listener._stop.clear()
        notification = SimpleNamespace(Topic="motion", Message="motion")
        response = SimpleNamespace(NotificationMessage=[notification])
        pullpoint = Mock()

        def pull_messages(_request):
            listener._stop.set()
            return response

        pullpoint.PullMessages.side_effect = pull_messages
        callback = Mock()
        listener.on_motion = callback
        fake_onvif = type("FakeOnvifCamera", (), {})
        modules = {
            "onvif": SimpleNamespace(ONVIFCamera=fake_onvif),
            "zeep": SimpleNamespace(Transport=object),
            "zeep.cache": SimpleNamespace(SqliteCache=object),
        }
        with (
            patch.dict(sys.modules, modules),
            patch.object(listener, "_subscribe", return_value=pullpoint) as subscribe,
            patch.object(listener, "_unsubscribe"),
            patch.object(listener, "_close_transport"),
        ):
            listener._run_until_stopped()

        callback.assert_not_called()
        subscribe.assert_called_once()
        self.assertEqual(listener.poll_errors, 0)
        self.assertEqual(listener.notifications_received, 0)
        self.assertEqual(listener.motion_events_received, 0)
        self.assertEqual(listener.callback_errors, 0)

    def test_onvif_callback_failure_does_not_force_resubscription(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        listener._stop.clear()
        notification = SimpleNamespace(
            Topic="tns1:RuleEngine/CellMotionDetector/Motion",
            Message='<tt:SimpleItem Name="IsMotion" Value="true"/>',
        )
        pullpoint = Mock()
        pullpoint.PullMessages.return_value = SimpleNamespace(
            NotificationMessage=[notification]
        )

        def callback(*_args, **_kwargs):
            listener._stop.set()
            raise RuntimeError("application failure")

        listener.on_motion = Mock(side_effect=callback)
        fake_onvif = type("FakeOnvifCamera", (), {})
        modules = {
            "onvif": SimpleNamespace(ONVIFCamera=fake_onvif),
            "zeep": SimpleNamespace(Transport=object),
            "zeep.cache": SimpleNamespace(SqliteCache=object),
        }
        with (
            patch.dict(sys.modules, modules),
            patch.object(listener, "_subscribe", return_value=pullpoint),
            patch.object(listener, "_unsubscribe"),
            patch.object(listener, "_close_transport"),
        ):
            listener._run_until_stopped()

        listener.on_motion.assert_called_once()
        self.assertEqual(listener.poll_errors, 0)
        self.assertEqual(listener.notifications_received, 1)
        self.assertEqual(listener.motion_events_received, 1)
        self.assertEqual(listener.callback_errors, 1)

    def test_onvif_run_always_releases_subscription_and_transport(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        manager = Mock()
        transport = SimpleNamespace(session=Mock())
        listener._subscription_manager = manager
        listener._transport = transport

        with patch.object(listener, "_run_until_stopped", return_value=None):
            listener._run()

        manager.Unsubscribe.assert_called_once_with()
        transport.session.close.assert_called_once_with()
        self.assertFalse(listener.connected)

    def test_onvif_clean_stop_unsubscribes_before_closing_transport(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        manager = Mock()
        transport = SimpleNamespace(session=Mock())
        listener._subscription_manager = manager
        listener._transport = transport
        order: list[str] = []
        manager.Unsubscribe.side_effect = lambda: order.append("unsubscribe")
        transport.session.close.side_effect = lambda: order.append("close")

        with patch.object(
            listener,
            "_run_until_stopped",
            side_effect=lambda _generation, stop: stop.wait(2),
        ):
            listener.start()
            listener.stop()

        self.assertEqual(order, ["unsubscribe", "close"])
        self.assertFalse(listener.running)

    def test_onvif_worker_is_daemonized_and_forced_stop_is_bounded(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        thread = Mock()
        thread.is_alive.return_value = True
        with patch("survng.app.onvif_events.threading.Thread", return_value=thread) as factory:
            listener.start()
            listener.stop()

        self.assertTrue(factory.call_args.kwargs["daemon"])
        self.assertEqual(
            [call.kwargs["timeout"] for call in thread.join.call_args_list],
            [STOP_GRACE_SECONDS, STOP_FORCE_SECONDS],
        )
        self.assertLessEqual(STOP_GRACE_SECONDS + STOP_FORCE_SECONDS, 15)

    def test_onvif_restart_waits_for_stopping_generation_before_replacing_it(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        stopping = Mock()
        stopping.is_alive.side_effect = [True, False, False]
        listener._thread = stopping
        listener._stop.set()
        replacement = Mock()

        with patch(
            "survng.app.onvif_events.threading.Thread",
            return_value=replacement,
        ):
            listener.start()

        stopping.join.assert_called_once_with(timeout=STOP_FORCE_SECONDS)
        replacement.start.assert_called_once_with()
        self.assertIs(listener._thread, replacement)

    def test_onvif_restart_rejects_a_generation_that_remains_stuck(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        stopping = Mock()
        stopping.is_alive.return_value = True
        listener._thread = stopping
        listener._stop.set()

        with self.assertRaisesRegex(RuntimeError, "still stopping"):
            listener.start()

        stopping.join.assert_called_once_with(timeout=STOP_FORCE_SECONDS)

    def test_onvif_start_cannot_cross_an_unfinished_stop_transaction(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        thread = Mock()
        thread.is_alive.return_value = True
        listener._thread = thread

        ticket = listener.request_stop()

        with self.assertRaisesRegex(RuntimeError, "stop is still pending"):
            listener.start()
        self.assertIs(listener.request_stop(), ticket)
        thread.start.assert_not_called()

    def test_stale_onvif_stop_ticket_cannot_finalize_a_new_generation(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        old_thread = Mock()
        old_thread.is_alive.return_value = False
        listener._thread = old_thread
        old_ticket = listener.request_stop()
        self.assertTrue(listener.wait_stopped(1.0, old_ticket))

        replacement = Mock()
        replacement.is_alive.return_value = True
        with patch(
            "survng.app.onvif_events.threading.Thread",
            return_value=replacement,
        ):
            listener.start()

        self.assertFalse(listener.wait_stopped(0.0, old_ticket))
        self.assertIs(listener._thread, replacement)
        self.assertTrue(listener.connected is False)

    def test_onvif_stop_during_subscribe_closes_generation_once(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        entered = threading.Event()
        released = threading.Event()
        transport = SimpleNamespace(session=Mock())
        transport.session.close.side_effect = released.set

        def subscribe(*_args, **_kwargs):
            with listener._lifecycle_lock:
                listener._transport = transport
                listener._transport_generation = listener._generation
            entered.set()
            self.assertTrue(released.wait(1))
            return Mock()

        with (
            patch.object(listener, "_subscribe", side_effect=subscribe),
            patch("survng.app.onvif_events.STOP_GRACE_SECONDS", 0.01),
            patch("survng.app.onvif_events.STOP_FORCE_SECONDS", 0.2),
        ):
            listener.start()
            self.assertTrue(entered.wait(1))
            listener.request_stop()
            self.assertTrue(listener.wait_stopped(1.0))

        transport.session.close.assert_called_once_with()
        listener.on_motion.assert_not_called()
        self.assertFalse(listener.running)

    def test_onvif_stop_during_pull_drops_returned_notification(self) -> None:
        callback = Mock()
        listener = OnvifEventListener(camera(onvif=True), callback)
        entered = threading.Event()
        released = threading.Event()
        manager = Mock()
        transport = SimpleNamespace(session=Mock())
        transport.session.close.side_effect = released.set
        notification = SimpleNamespace(Topic="motion", Message="motion")
        response = SimpleNamespace(NotificationMessage=[notification])
        pullpoint = Mock()

        def pull_messages(_request):
            entered.set()
            self.assertTrue(released.wait(1))
            return response

        pullpoint.PullMessages.side_effect = pull_messages

        def subscribe(*_args, **_kwargs):
            with listener._lifecycle_lock:
                generation = listener._generation
                listener._transport = transport
                listener._transport_generation = generation
                listener._subscription_manager = manager
                listener._subscription_generation = generation
            return pullpoint

        with (
            patch.object(listener, "_subscribe", side_effect=subscribe),
            patch("survng.app.onvif_events.STOP_GRACE_SECONDS", 0.01),
            patch("survng.app.onvif_events.STOP_FORCE_SECONDS", 0.2),
        ):
            listener.start()
            self.assertTrue(entered.wait(1))
            listener.request_stop()
            self.assertTrue(listener.wait_stopped(1.0))

        callback.assert_not_called()
        manager.Unsubscribe.assert_called_once_with()
        transport.session.close.assert_called_once_with()
        self.assertEqual(listener.notifications_received, 0)
        self.assertFalse(listener.running)

    def test_onvif_stop_during_renew_cannot_resume_polling(self) -> None:
        callback = Mock()
        listener = OnvifEventListener(camera(onvif=True), callback)
        entered = threading.Event()
        released = threading.Event()
        manager = Mock()
        transport = SimpleNamespace(session=Mock())
        transport.session.close.side_effect = released.set
        pullpoint = Mock()

        def renew(**_kwargs):
            entered.set()
            self.assertTrue(released.wait(1))
            return SimpleNamespace(
                CurrentTime="2026-08-08T12:00:00Z",
                TerminationTime="2026-08-08T13:00:00Z",
            )

        manager.Renew.side_effect = renew

        def subscribe(*_args, **_kwargs):
            with listener._lifecycle_lock:
                generation = listener._generation
                listener._transport = transport
                listener._transport_generation = generation
                listener._subscription_manager = manager
                listener._subscription_generation = generation
            listener._subscription_granted_lifetime_seconds = 60.0
            listener._subscription_expires_monotonic = time.monotonic()
            return pullpoint

        with (
            patch.object(listener, "_subscribe", side_effect=subscribe),
            patch("survng.app.onvif_events.STOP_GRACE_SECONDS", 0.01),
            patch("survng.app.onvif_events.STOP_FORCE_SECONDS", 0.2),
        ):
            listener.start()
            self.assertTrue(entered.wait(1))
            listener.request_stop()
            self.assertTrue(listener.wait_stopped(1.0))

        manager.Renew.assert_called_once_with(TerminationTime="PT10M")
        manager.Unsubscribe.assert_called_once_with()
        transport.session.close.assert_called_once_with()
        pullpoint.PullMessages.assert_not_called()
        callback.assert_not_called()
        self.assertEqual(listener.renewals, 0)
        self.assertFalse(listener.running)

    def test_onvif_numeric_off_state_is_not_reported_as_motion(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())

        self.assertFalse(
            listener._is_motion_event(
                "tns1:RuleEngine/CellMotionDetector/Motion",
                '<tt:SimpleItem Value="0" Name="IsMotion"/>',
            )
        )
        self.assertTrue(
            listener._is_motion_event(
                "tns1:RuleEngine/CellMotionDetector/Motion",
                '<tt:SimpleItem Value="1" Name="IsMotion"/>',
            )
        )
        self.assertTrue(
            listener._is_motion_event(
                "tns1:RuleEngine/CellMotionDetector/Motion",
                (
                    '<tt:SimpleItem Value="0" Name="State"/>'
                    '<tt:SimpleItem Name="IsMotion" Value="true"/>'
                ),
            )
        )

    def test_onvif_structured_off_state_is_not_reported_as_motion(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())

        self.assertFalse(
            listener._is_motion_event(
                "tns1:RuleEngine/CellMotionDetector/Motion",
                "{'Name': 'IsMotion', 'Value': false}",
            )
        )
        self.assertIsNone(listener._motion_event_state("tns1:VideoSource", "signal ok"))

    def test_onvif_motion_topic_without_explicit_state_is_not_a_start(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        ambiguous_xml = """
        <SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                xmlns:tev="http://www.onvif.org/ver10/events/wsdl"
                xmlns:wsnt="http://docs.oasis-open.org/wsn/b-2"
                xmlns:tt="http://www.onvif.org/ver10/schema">
            <SOAP-ENV:Body>
                <tev:PullMessagesResponse>
                    <wsnt:NotificationMessage>
                        <wsnt:Topic Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet">tns1:VideoSource/MotionAlarm</wsnt:Topic>
                        <wsnt:Message><tt:Message><tt:Data/></tt:Message></wsnt:Message>
                    </wsnt:NotificationMessage>
                </tev:PullMessagesResponse>
            </SOAP-ENV:Body>
        </SOAP-ENV:Envelope>
        """

        self.assertIsNone(
            listener._motion_event_state(
                "tns1:RuleEngine/CellMotionDetector/Motion",
                "<tt:Message><tt:Data/></tt:Message>",
            )
        )
        self.assertIsNone(
            listener._motion_event_state("tns1:VideoSource/MotionAlarm", "motion alarm")
        )
        raw = listener._raw_pullmessages_notifications(ambiguous_xml)[0]
        self.assertIsNone(listener._raw_notification_motion_state(raw))

    def test_reolink_pullmessages_parser_uses_raw_topic_and_simple_items(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        notifications = listener._raw_pullmessages_notifications(
            REOLINK_PULLMESSAGES_XML
        )

        self.assertEqual(
            [item.topic for item in notifications],
            [
                "tns1:VideoSource/MotionAlarm",
                "tns1:RuleEngine/MyRuleDetector/VehicleDetect",
                "tns1:RuleEngine/MyRuleDetector/DogCatDetect",
                "tns1:RuleEngine/MyRuleDetector/PeopleDetect",
                "tns1:RuleEngine/MyRuleDetector/FaceDetect",
                "tns1:VideoSource/MotionAlarm",
                "tns1:RuleEngine/MyRuleDetector/VehicleDetect",
                "tns1:RuleEngine/MyRuleDetector/DogCatDetect",
                "tns1:RuleEngine/MyRuleDetector/PeopleDetect",
                "tns1:RuleEngine/MyRuleDetector/FaceDetect",
            ],
        )
        self.assertEqual(
            [listener._raw_notification_motion_state(item) for item in notifications],
            [True, True, True, True, True, False, False, False, False, False],
        )
        self.assertIn("SimpleItem", notifications[0].message_xml)

    def test_legacy_raw_notification_uses_text_parser_fallback(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        notification = listener._raw_pullmessages_notifications(
            LEGACY_PULLMESSAGES_XML
        )[0]
        topic, message = listener._extract_event(SimpleNamespace(), notification)

        self.assertIsNone(listener._raw_notification_motion_state(notification))
        self.assertTrue(listener._motion_event_state(topic, message))

    def test_pullmessages_ingress_capture_keeps_only_pullmessages_response(self) -> None:
        capture = _PullMessagesResponseCapture()
        envelope = ElementTree.fromstring(REOLINK_PULLMESSAGES_XML)

        capture.ingress(envelope, {}, SimpleNamespace(name="PullMessages"))
        capture.ingress(envelope, {}, SimpleNamespace(name="Renew"))
        sent_envelope, sent_headers = capture.egress(
            envelope,
            {"Content-Type": "application/soap+xml"},
            SimpleNamespace(name="PullMessages"),
            {},
        )

        listener = OnvifEventListener(camera(onvif=True), Mock())
        captured = listener._raw_pullmessages_notifications(capture.take())
        self.assertEqual(len(captured), 10)
        self.assertEqual(capture.take(), "")
        self.assertIs(sent_envelope, envelope)
        self.assertEqual(sent_headers["Content-Type"], "application/soap+xml")

    def test_pullmessages_capture_is_replaced_for_each_zeep_client(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        first = SimpleNamespace(zeep_client=SimpleNamespace(plugins=[]))
        second = SimpleNamespace(zeep_client=SimpleNamespace(plugins=[]))

        listener._enable_pullmessages_capture(first)
        first_capture = listener._pullmessages_capture
        listener._enable_pullmessages_capture(second)

        self.assertIsNotNone(first_capture)
        self.assertIsNot(listener._pullmessages_capture, first_capture)
        self.assertEqual(first.zeep_client.plugins, [first_capture])
        self.assertEqual(second.zeep_client.plugins, [listener._pullmessages_capture])

    def test_raw_notifications_are_authoritative_when_zeep_omits_an_entry(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        raw = listener._raw_pullmessages_notifications(REOLINK_PULLMESSAGES_XML)
        parsed_only_second = [SimpleNamespace(Topic="parsed-second")]

        inputs = listener._notification_inputs(parsed_only_second, raw[:2])

        self.assertEqual(len(inputs), 2)
        self.assertEqual([item[1].topic for item in inputs], [
            "tns1:VideoSource/MotionAlarm",
            "tns1:RuleEngine/MyRuleDetector/VehicleDetect",
        ])
        self.assertTrue(all(item[0] is None for item in inputs))

    def test_failed_pull_capture_can_be_cleared_before_next_response(self) -> None:
        capture = _PullMessagesResponseCapture()
        old_envelope = ElementTree.fromstring(REOLINK_PULLMESSAGES_XML)
        new_xml = REOLINK_PULLMESSAGES_XML.replace(
            "tns1:VideoSource/MotionAlarm",
            "tns1:RuleEngine/NewDetector/Motion",
            1,
        )
        new_envelope = ElementTree.fromstring(new_xml)
        operation = SimpleNamespace(name="PullMessages")

        capture.ingress(old_envelope, {}, operation)
        capture.clear()
        capture.ingress(new_envelope, {}, operation)

        listener = OnvifEventListener(camera(onvif=True), Mock())
        notifications = listener._raw_pullmessages_notifications(capture.take())
        self.assertEqual(
            notifications[0].topic,
            "tns1:RuleEngine/NewDetector/Motion",
        )

    def test_onvif_effectiveness_degrades_without_changing_transport_health(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        listener.connected = True
        listener.notifications_received = 10
        listener.motion_events_received = 2
        listener.inactive_motion_events = 6
        now = datetime.now(timezone.utc)

        for _ in range(3):
            listener.record_ema_observation(False, now)

        status = listener.effectiveness_snapshot()
        self.assertTrue(listener.connected)
        self.assertEqual(status["signal_effectiveness_status"], "degraded")
        self.assertTrue(status["signal_degraded"])
        self.assertEqual(status["ema_window_observations"], 3)
        self.assertEqual(status["ema_window_without_onvif"], 3)
        self.assertEqual(status["ema_window_match_rate"], 0.0)
        self.assertEqual(status["recognized_notifications"], 8)
        self.assertEqual(status["notification_recognition_rate"], 0.8)
        self.assertEqual(status["active_motion_rate"], 0.25)

    def test_onvif_effectiveness_requires_enough_ema_evidence(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        listener.connected = True

        listener.record_ema_observation(False)
        listener.record_ema_observation(False)

        status = listener.effectiveness_snapshot()
        self.assertEqual(status["signal_effectiveness_status"], "insufficient_data")
        self.assertFalse(status["signal_degraded"])

    def test_onvif_effectiveness_counts_one_match_in_either_arrival_order(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        listener.connected = True
        first = datetime.now(timezone.utc)
        second = first + timedelta(seconds=10)
        record = listener.record_ema_observation

        self.assertTrue(record(True, first, episode_id="camera-first"))
        self.assertFalse(record(False, first, episode_id="camera-first"))
        self.assertFalse(record(False, second, episode_id="ema-first"))
        self.assertFalse(record(False, second, episode_id="ema-first"))
        pending = listener.effectiveness_snapshot()
        self.assertEqual(pending["ema_window_observations"], 2)
        self.assertEqual(pending["ema_without_onvif"], 1)
        self.assertEqual(pending["last_ema_without_onvif_at"], second.isoformat())

        later = second + timedelta(seconds=1)
        self.assertTrue(record(True, later, episode_id="ema-first"))
        self.assertFalse(record(True, later, episode_id="ema-first"))
        status = listener.effectiveness_snapshot()
        self.assertEqual(status["ema_qualified_observations"], 2)
        self.assertEqual(status["ema_onvif_matches"], 2)
        self.assertEqual(status["ema_without_onvif"], 0)
        self.assertEqual(status["ema_window_observations"], 2)
        self.assertEqual(status["ema_window_match_rate"], 1.0)
        self.assertEqual(status["last_ema_observation_at"], second.isoformat())
        self.assertEqual(status["last_ema_onvif_match_at"], second.isoformat())
        self.assertEqual(status["last_ema_without_onvif_at"], "")

    def test_onvif_effectiveness_late_match_restores_previous_miss_and_original_window(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        listener.connected = True
        first = datetime.now(timezone.utc)
        second = first + timedelta(seconds=5)
        with patch("survng.app.onvif_events.time.monotonic") as clock:
            clock.return_value = 0.0
            listener.record_ema_observation(False, first, episode_id="earlier")
            clock.return_value = 5.0
            listener.record_ema_observation(False, second, episode_id="later")
            clock.return_value = 8.0
            self.assertTrue(listener.record_ema_observation(True, second, episode_id="later"))
            status = listener.effectiveness_snapshot()
            self.assertEqual(status["last_ema_without_onvif_at"], first.isoformat())
            self.assertEqual(status["ema_window_without_onvif"], 1)
            clock.return_value = 3606.0
            self.assertFalse(listener.record_ema_observation(True, second, episode_id="later"))
            expired = listener.effectiveness_snapshot()
            self.assertEqual(expired["ema_window_observations"], 0)
            self.assertEqual(expired["ema_qualified_observations"], 2)
            self.assertEqual(expired["ema_onvif_matches"], 1)

    def test_onvif_effectiveness_bounds_episode_history_independently_of_totals(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        first = datetime.now(timezone.utc)
        second = first + timedelta(seconds=5)
        third = first + timedelta(seconds=10)
        with patch("survng.app.onvif_events.EFFECTIVENESS_OBSERVATION_LIMIT", 2):
            listener.record_ema_observation(False, first, episode_id="first")
            listener.record_ema_observation(False, second, episode_id="second")
            listener.record_ema_observation(True, third, episode_id="third")
            self.assertTrue(listener.record_ema_observation(True, second, episode_id="second"))
            status = listener.effectiveness_snapshot()
        self.assertEqual(status["ema_qualified_observations"], 3)
        self.assertEqual(status["ema_window_observations"], 2)
        self.assertEqual(status["ema_window_without_onvif"], 0)
        self.assertEqual(status["last_ema_without_onvif_at"], first.isoformat())
        self.assertEqual(status["last_ema_onvif_match_at"], third.isoformat())
        self.assertEqual(status["signal_effectiveness_status"], "transport_unavailable")

    def test_unknown_notification_samples_are_bounded_and_do_not_store_payload(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        observed = datetime.now(timezone.utc)

        for index in range(8):
            listener._record_unknown_notification(
                f"tns1:Device/Status/{index}",
                f"username=admin&password=secret-{index}",
                observed,
            )

        samples = listener.effectiveness_snapshot()["unknown_notification_samples"]
        self.assertEqual(len(samples), 5)
        self.assertEqual(samples[0]["topic"], "tns1:Device/Status/3")
        self.assertIn("message_fingerprint", samples[0])
        self.assertNotIn("message", samples[0])
        self.assertNotIn("secret", repr(samples))

    def test_onvif_subscription_renews_before_expiration(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        manager = Mock()
        manager.Renew.return_value = SimpleNamespace(
            CurrentTime="2026-07-26T12:00:00Z",
            TerminationTime="2026-07-26T13:00:00Z",
        )
        listener._subscription_manager = manager
        listener.subscription_lifetime_seconds = 120
        listener._subscription_granted_lifetime_seconds = 3600
        listener._subscription_expires_monotonic = time.monotonic() + 120

        self.assertTrue(listener._subscription_renewal_due())
        self.assertTrue(listener._renew_subscription())

        manager.Renew.assert_called_once_with(TerminationTime="PT10M")
        self.assertEqual(listener.renewal_attempts, 1)
        self.assertEqual(listener.renewals, 1)
        self.assertEqual(listener.renewal_errors, 0)
        self.assertEqual(listener.subscription_lifetime_seconds, 3600)

    def test_onvif_renew_retries_before_giving_up(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        manager = Mock()
        manager.Renew.side_effect = [
            RuntimeError("temporary"),
            RuntimeError("temporary"),
            SimpleNamespace(
                CurrentTime="2026-07-26T12:00:00Z",
                TerminationTime="2026-07-26T13:00:00Z",
            ),
        ]
        listener._subscription_manager = manager
        listener._stop.clear()

        with patch("survng.app.onvif_events.SUBSCRIPTION_RENEW_RETRY_SECONDS", 0):
            self.assertTrue(listener._renew_subscription_with_retries())

        self.assertEqual(manager.Renew.call_count, 3)
        self.assertEqual(listener.renewal_attempts, 3)
        self.assertEqual(listener.renewals, 1)
        self.assertEqual(listener.renewal_errors, 2)

    def test_onvif_overlap_resubscribe_creates_before_destroy(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        listener._stop.clear()
        old_manager = Mock()
        old_transport = SimpleNamespace(session=Mock())
        new_pullpoint = Mock()
        order: list[str] = []

        with listener._lifecycle_lock:
            listener._subscription_manager = old_manager
            listener._subscription_generation = listener._generation
            listener._transport = old_transport
            listener._transport_generation = listener._generation
        listener.last_connected_at = "2026-07-26T11:00:00+00:00"

        def subscribe(*_args, **_kwargs):
            order.append("subscribe")
            self.assertIsNone(listener._subscription_manager)
            self.assertIsNone(listener._transport)
            with listener._lifecycle_lock:
                listener._subscription_manager = Mock()
                listener._subscription_generation = listener._generation
                listener._transport = SimpleNamespace(session=Mock())
                listener._transport_generation = listener._generation
            return new_pullpoint

        old_manager.Unsubscribe.side_effect = lambda: order.append("unsubscribe")
        old_transport.session.close.side_effect = lambda: order.append("close")

        with patch.object(listener, "_subscribe", side_effect=subscribe):
            pullpoint = listener._overlap_resubscribe(object, object, object)

        self.assertIs(pullpoint, new_pullpoint)
        self.assertEqual(order, ["subscribe", "unsubscribe", "close"])
        self.assertEqual(listener.resubscriptions, 1)
        old_manager.Unsubscribe.assert_called_once_with()
        old_transport.session.close.assert_called_once_with()

    def test_onvif_renew_failure_overlap_resubscribes_without_gap_teardown_first(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        listener._stop.clear()
        first_pullpoint = Mock()
        second_pullpoint = Mock()
        manager = Mock()
        manager.Renew.side_effect = RuntimeError("renew refused")
        order: list[str] = []
        subscribe_calls = {"count": 0}

        def pull_messages(_request):
            listener._stop.set()
            return SimpleNamespace(NotificationMessage=[])

        first_pullpoint.PullMessages.side_effect = pull_messages
        second_pullpoint.PullMessages.side_effect = pull_messages

        def subscribe(*_args, **_kwargs):
            subscribe_calls["count"] += 1
            order.append(f"subscribe-{subscribe_calls['count']}")
            with listener._lifecycle_lock:
                generation = listener._generation
                listener._subscription_manager = manager
                listener._subscription_generation = generation
                listener._transport = SimpleNamespace(session=Mock())
                listener._transport_generation = generation
            listener._subscription_granted_lifetime_seconds = 60.0
            if subscribe_calls["count"] == 1:
                # Force immediate renew so the failure/overlap path runs.
                listener._subscription_expires_monotonic = time.monotonic()
                return first_pullpoint
            listener._subscription_expires_monotonic = time.monotonic() + 3600
            return second_pullpoint

        def unsubscribe(*_args, **_kwargs):
            order.append("unsubscribe")

        def close_transport(*_args, **_kwargs):
            order.append("close")

        fake_onvif = type("FakeOnvifCamera", (), {})
        modules = {
            "onvif": SimpleNamespace(ONVIFCamera=fake_onvif),
            "zeep": SimpleNamespace(Transport=object),
            "zeep.cache": SimpleNamespace(SqliteCache=object),
        }
        with (
            patch.dict(sys.modules, modules),
            patch.object(listener, "_subscribe", side_effect=subscribe),
            patch.object(listener, "_unsubscribe", side_effect=unsubscribe),
            patch.object(listener, "_close_transport", side_effect=close_transport),
            patch.object(
                listener,
                "_release_detached_resources",
                side_effect=lambda manager, transport: order.append("release-old"),
            ),
            patch("survng.app.onvif_events.SUBSCRIPTION_RENEW_RETRY_SECONDS", 0),
            patch("survng.app.onvif_events.SUBSCRIPTION_RENEW_RETRY_ATTEMPTS", 2),
        ):
            listener._run_until_stopped()

        self.assertGreaterEqual(subscribe_calls["count"], 2)
        self.assertIn("subscribe-2", order)
        self.assertLess(order.index("subscribe-2"), order.index("release-old"))
        self.assertEqual(listener.renewal_errors, 2)
        self.assertEqual(listener.resubscriptions, 1)

    def test_onvif_poll_without_subscription_times_preserves_renewal_deadline(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        listener._record_subscription_times(SimpleNamespace(
            CurrentTime="2026-07-26T12:00:00Z",
            TerminationTime="2026-07-26T13:00:00Z",
        ))
        deadline = listener._subscription_expires_monotonic

        listener._record_subscription_times(SimpleNamespace())

        self.assertEqual(listener._subscription_expires_monotonic, deadline)
        self.assertEqual(listener.subscription_lifetime_seconds, 3600)

    def test_onvif_skewed_camera_clock_without_current_time_still_renews(self) -> None:
        # Without CurrentTime and no known offset, a camera clock far behind
        # (or ahead of) ours must not read as an expired (or hours-long)
        # subscription, and pulls repeating the same TerminationTime must
        # not push renewal back.
        now = datetime.now(timezone.utc)
        for termination in (now - timedelta(minutes=30), now + timedelta(hours=3)):
            listener = OnvifEventListener(camera(onvif=True), Mock())
            response = SimpleNamespace(
                TerminationTime=termination.isoformat().replace("+00:00", "Z"),
            )
            listener._record_subscription_times(response)
            self.assertEqual(listener.subscription_lifetime_seconds, 600.0)
            self.assertFalse(listener._subscription_renewal_due())
            deadline = listener._subscription_expires_monotonic

            with patch("time.monotonic", return_value=time.monotonic() + 500):
                listener._record_subscription_times(response)
                self.assertEqual(listener._subscription_expires_monotonic, deadline)
                self.assertTrue(listener._subscription_renewal_due())

    def test_onvif_known_camera_clock_offset_reads_terminations_without_current_time(self) -> None:
        listener = OnvifEventListener(camera(onvif=True), Mock())
        behind = datetime.now(timezone.utc) - timedelta(minutes=30)
        listener._record_subscription_times(SimpleNamespace(
            CurrentTime=behind.isoformat().replace("+00:00", "Z"),
        ))
        listener._record_subscription_times(SimpleNamespace(
            TerminationTime=(behind + timedelta(minutes=4)).isoformat().replace("+00:00", "Z"),
        ))
        self.assertAlmostEqual(listener.subscription_lifetime_seconds, 240.0, delta=5.0)

    def test_onvif_subscription_address_accepts_plain_string(self) -> None:
        subscription = SimpleNamespace(
            SubscriptionReference=SimpleNamespace(Address="http://camera/subscription")
        )

        self.assertEqual(
            OnvifEventListener._subscription_address(subscription),
            "http://camera/subscription",
        )


if __name__ == "__main__":
    unittest.main()


# Captured from a Reolink doorbell (front-door): a press, its release 15 s
# later, and the state report sent when SurvNG subscribes.
DOORBELL_PRESS_XML = (
    '<ns0:Message xmlns:ns0="http://docs.oasis-open.org/wsn/b-2" xmlns:ns1="http://www.onvif.org/ver10/schema">'
    '<ns1:Message UtcTime="2026-11-22T16:45:43Z" PropertyOperation="Changed">'
    '<ns1:Source><ns1:SimpleItem Name="Source" Value="000" /></ns1:Source>'
    '<ns1:Data><ns1:SimpleItem Name="State" Value="true" /></ns1:Data></ns1:Message></ns0:Message>'
)
DOORBELL_RELEASE_XML = DOORBELL_PRESS_XML.replace("16:45:43", "16:45:58").replace('Value="true"', 'Value="false"')
DOORBELL_INITIALIZED_XML = DOORBELL_RELEASE_XML.replace('"Changed"', '"Initialized"')
VISITOR_TOPIC = "tns1:RuleEngine/MyRuleDetector/Visitor"


def doorbell_camera(*, enabled: bool = True) -> CameraConfig:
    return CameraConfig.model_validate({
        "id": "front-door", "name": "Front door", "stream_url": "rtsp://example.invalid/main",
        "onvif": {"enabled": True, "host": "example.invalid", "username": "admin"},
        "doorbell": {"enabled": enabled},
    })


def run_notifications(listener: OnvifEventListener, batches: list[list[tuple[str, str]]]) -> None:
    """Drive the real PullMessages loop, one subscription, then stop."""
    listener._stop.clear()
    remaining = list(batches)

    def pull_messages(_request):
        if not remaining:
            listener._stop.set()
            return SimpleNamespace(NotificationMessage=[])
        return SimpleNamespace(NotificationMessage=[
            SimpleNamespace(Topic=topic, Message=message) for topic, message in remaining.pop(0)
        ])

    pullpoint = Mock()
    pullpoint.PullMessages.side_effect = pull_messages
    modules = {
        "onvif": SimpleNamespace(ONVIFCamera=type("FakeOnvifCamera", (), {})),
        "zeep": SimpleNamespace(Transport=object),
        "zeep.cache": SimpleNamespace(SqliteCache=object),
    }
    with (
        patch.dict(sys.modules, modules),
        patch.object(listener, "_subscribe", return_value=pullpoint),
        patch.object(listener, "_unsubscribe"),
        patch.object(listener, "_close_transport"),
    ):
        listener._run_until_stopped()


class DoorbellRecognitionTest(unittest.TestCase):
    def test_press_is_recognized_once_and_never_reaches_motion(self) -> None:
        on_motion, on_doorbell = Mock(), Mock()
        listener = OnvifEventListener(doorbell_camera(), on_motion, on_doorbell=on_doorbell)

        run_notifications(listener, [
            [(VISITOR_TOPIC, DOORBELL_INITIALIZED_XML)],
            [(VISITOR_TOPIC, DOORBELL_PRESS_XML)],
            # A repeated true is the same press; Reolink holds it ~15 s.
            [(VISITOR_TOPIC, DOORBELL_PRESS_XML)],
            [(VISITOR_TOPIC, DOORBELL_RELEASE_XML)],
            [(VISITOR_TOPIC, DOORBELL_PRESS_XML.replace("16:45:43", "16:46:30"))],
        ])

        self.assertEqual(on_doorbell.call_count, 2)
        topic, message, event_at = on_doorbell.call_args_list[0].args
        self.assertEqual(topic, VISITOR_TOPIC)
        self.assertIn('PropertyOperation="Changed"', message)
        on_motion.assert_not_called()
        self.assertEqual(listener.doorbell_presses, 2)
        # The identical re-sent press (same UtcTime) is a copy, not a notification.
        self.assertEqual(listener.doorbell_notifications, 4)
        self.assertEqual(listener.duplicate_notifications, 1)
        self.assertEqual(listener.unrecognized_notifications, 0)
        self.assertTrue(listener.last_doorbell_press_at)

    def test_initialized_report_is_never_a_press(self) -> None:
        on_doorbell = Mock()
        listener = OnvifEventListener(doorbell_camera(), Mock(), on_doorbell=on_doorbell)
        pressed_at_subscribe = DOORBELL_PRESS_XML.replace('"Changed"', '"Initialized"')

        run_notifications(listener, [[(VISITOR_TOPIC, pressed_at_subscribe)], [(VISITOR_TOPIC, DOORBELL_RELEASE_XML)]])

        on_doorbell.assert_not_called()
        self.assertEqual(listener.doorbell_presses, 0)

    def test_disabled_camera_keeps_doorbell_topics_unrecognized(self) -> None:
        on_motion, on_doorbell = Mock(), Mock()
        listener = OnvifEventListener(doorbell_camera(enabled=False), on_motion, on_doorbell=on_doorbell)

        run_notifications(listener, [[(VISITOR_TOPIC, DOORBELL_PRESS_XML)]])

        on_doorbell.assert_not_called()
        on_motion.assert_not_called()
        self.assertEqual(listener.unrecognized_notifications, 1)
        self.assertEqual(listener.doorbell_notifications, 0)

    def test_doorbell_topics_never_take_over_motion_notices(self) -> None:
        camera_config = doorbell_camera()
        camera_config.doorbell.topics = ["RuleEngine/MyRuleDetector/PeopleDetect"]
        on_motion, on_doorbell = Mock(), Mock()
        listener = OnvifEventListener(camera_config, on_motion, on_doorbell=on_doorbell)

        run_notifications(listener, [[("tns1:RuleEngine/MyRuleDetector/PeopleDetect", DOORBELL_PRESS_XML)]])

        on_motion.assert_called_once()
        on_doorbell.assert_not_called()

    def test_doorbell_callback_failure_is_counted_and_polling_continues(self) -> None:
        listener = OnvifEventListener(doorbell_camera(), Mock(), on_doorbell=Mock(side_effect=RuntimeError("boom")))

        run_notifications(listener, [[(VISITOR_TOPIC, DOORBELL_PRESS_XML)], [(VISITOR_TOPIC, DOORBELL_RELEASE_XML)]])

        self.assertEqual(listener.callback_errors, 1)
        self.assertEqual(listener.doorbell_presses, 1)
        self.assertEqual(listener.doorbell_notifications, 2)
        self.assertEqual(listener.poll_errors, 0)


class DoorbellInspectorTest(unittest.TestCase):
    def test_listener_marks_the_press_for_the_inspector(self) -> None:
        from survng.app.onvif_inspector import ONVIF_INSPECTOR

        after = ONVIF_INSPECTOR.events_after(0, limit=1)["next"]
        listener = OnvifEventListener(doorbell_camera(), Mock(), on_doorbell=Mock())

        run_notifications(listener, [
            [(VISITOR_TOPIC, DOORBELL_INITIALIZED_XML)],
            [(VISITOR_TOPIC, DOORBELL_PRESS_XML)],
            [(VISITOR_TOPIC, DOORBELL_RELEASE_XML)],
        ])

        events = ONVIF_INSPECTOR.events_after(after, camera="front-door")["events"]
        self.assertEqual([event["doorbell_press"] for event in events], [False, True, False])
        self.assertEqual([event["changed"] for event in events], [False, True, False])
        self.assertTrue(all(event["recognized"] for event in events))
