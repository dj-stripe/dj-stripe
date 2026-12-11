"""
dj-stripe Webhook Tests.
"""

import hashlib
import hmac
import json
import time
import warnings
from copy import deepcopy
from unittest.mock import patch
from uuid import UUID

import pytest
import stripe
from django.conf import settings
from django.http.request import HttpHeaders
from django.test import TestCase, override_settings
from django.test.client import Client
from django.urls import reverse

from djstripe.models import Event, Transfer, WebhookEventTrigger
from djstripe.models.webhooks import WebhookEndpoint, get_remote_ip
from djstripe.settings import djstripe_settings

from . import (
    FAKE_EVENT_TEST_CHARGE_SUCCEEDED,
    FAKE_EVENT_TRANSFER_CREATED,
    FAKE_STANDARD_ACCOUNT,
    FAKE_TRANSFER,
    FAKE_WEBHOOK_ENDPOINT_1,
    mock_stripe_world,
)
from .conftest import CreateAccountMixin

pytestmark = pytest.mark.django_db


class TestWebhookEventTrigger(CreateAccountMixin, TestCase):
    """Test class to test WebhookEventTrigger model and its methods"""

    def setUp(self):
        # The webhook URL now requires a per-endpoint UUID. Sync the canonical
        # fake endpoint once so each test can POST against its UUID.
        self.webhook_endpoint = WebhookEndpoint.sync_from_stripe_data(
            deepcopy(FAKE_WEBHOOK_ENDPOINT_1)
        )

    def _set_validation_method(self, method):
        self.webhook_endpoint.djstripe_validation_method = method
        self.webhook_endpoint.save()

    def _webhook_url(self, uuid=None):
        return reverse(
            "djstripe:djstripe_webhook_by_uuid",
            kwargs={"uuid": uuid or self.webhook_endpoint.djstripe_uuid},
        )

    def _send_event(self, event_data, *, validation_method="none"):
        # Webhooks now validate per-endpoint. Tests posting unsigned bodies
        # default to "none"; tests that exercise signature/retrieval
        # validation pass an explicit value.
        self._set_validation_method(validation_method)
        return Client().post(
            self._webhook_url(),
            json.dumps(event_data),
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="PLACEHOLDER",
        )

    def _send_event_webhook_endpoint(self, event_data, uuid):
        return Client().post(
            reverse(
                "djstripe:djstripe_webhook_by_uuid",
                kwargs={"uuid": uuid},
            ),
            json.dumps(event_data),
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="PLACEHOLDER",
        )

    def test_webhook_test_event(self):
        self.assertEqual(WebhookEventTrigger.objects.count(), 0)
        with mock_stripe_world():
            resp = self._send_event(FAKE_EVENT_TEST_CHARGE_SUCCEEDED)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(WebhookEventTrigger.objects.count(), 1)

    def test___str__(self):
        self.assertEqual(WebhookEventTrigger.objects.count(), 0)
        with mock_stripe_world():
            resp = self._send_event(FAKE_EVENT_TEST_CHARGE_SUCCEEDED)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(WebhookEventTrigger.objects.count(), 1)
        webhookeventtrigger = WebhookEventTrigger.objects.first()

        self.assertEqual(
            (
                f"id={webhookeventtrigger.id}, valid={webhookeventtrigger.valid},"
                f" processed={webhookeventtrigger.processed}"
            ),
            str(webhookeventtrigger),
        )

    @override_settings(DJSTRIPE_WEBHOOK_VALIDATION="retrieve_event")
    @patch.object(Transfer, "_attach_objects_post_save_hook")
    @patch(
        "stripe.Transfer.retrieve", return_value=deepcopy(FAKE_TRANSFER), autospec=True
    )
    @patch(
        "stripe.Event.retrieve",
        return_value=deepcopy(FAKE_EVENT_TRANSFER_CREATED),
        autospec=True,
    )
    def test_webhook_retrieve_event_fail(
        self,
        event_retrieve_mock,
        transfer_retrieve_mock,
        transfer__attach_object_post_save_hook_mock,
    ):
        invalid_event = deepcopy(FAKE_EVENT_TRANSFER_CREATED)
        invalid_event["id"] = "evt_invalid"
        invalid_event["data"]["valid"] = "not really"

        resp = self._send_event(invalid_event, validation_method="retrieve_event")

        self.assertEqual(resp.status_code, 400)
        self.assertFalse(Event.objects.filter(id="evt_invalid").exists())

    @patch.object(
        WebhookEventTrigger.validate,
        "__defaults__",
        (None, "whsec_XXXXX", 300, "retrieve_event"),
    )
    @patch(
        "stripe.Event.retrieve",
        return_value=stripe.Event.construct_from(
            deepcopy(FAKE_EVENT_TRANSFER_CREATED), "sk_test_foo"
        ),
        autospec=True,
    )
    def test_webhook_retrieve_event_changed_type_fail(self, event_retrieve_mock):
        # same id and data as the real event, but another type
        forged_event = deepcopy(FAKE_EVENT_TRANSFER_CREATED)
        forged_event["type"] = "transfer.reversed"

        resp = self._send_event(forged_event, validation_method="retrieve_event")

        self.assertEqual(resp.status_code, 400)
        self.assertFalse(
            Event.objects.filter(id=FAKE_EVENT_TRANSFER_CREATED["id"]).exists()
        )

    @patch.object(
        WebhookEventTrigger.validate,
        "__defaults__",
        (None, "whsec_XXXXX", 300, "retrieve_event"),
    )
    @patch.object(Transfer, "_attach_objects_post_save_hook")
    @patch(
        "stripe.Account.retrieve",
        return_value=deepcopy(FAKE_STANDARD_ACCOUNT),
        autospec=True,
    )
    @patch(
        "stripe.Transfer.retrieve", return_value=deepcopy(FAKE_TRANSFER), autospec=True
    )
    @patch(
        "stripe.Event.retrieve",
        # what stripe-python returns: a StripeObject, not a dict
        return_value=stripe.Event.construct_from(
            deepcopy(FAKE_EVENT_TRANSFER_CREATED), "sk_test_foo"
        ),
        autospec=True,
    )
    def test_webhook_retrieve_event_pass(
        self,
        event_retrieve_mock,
        transfer_retrieve_mock,
        account_retrieve_mock,
        transfer__attach_object_post_save_hook_mock,
    ):
        resp = self._send_event(
            FAKE_EVENT_TRANSFER_CREATED, validation_method="retrieve_event"
        )

        self.assertEqual(resp.status_code, 200)
        event_retrieve_mock.assert_called_once_with(
            api_key=djstripe_settings.STRIPE_SECRET_KEY,
            stripe_version=FAKE_EVENT_TRANSFER_CREATED["api_version"],
            id=FAKE_EVENT_TRANSFER_CREATED["id"],
        )

    def test_webhook_retrieve_event_changed_livemode_fail(self):
        posted_event = deepcopy(FAKE_EVENT_TRANSFER_CREATED)
        posted_event["livemode"] = not posted_event["livemode"]
        retrieved_event = stripe.Event.construct_from(
            deepcopy(FAKE_EVENT_TRANSFER_CREATED), "sk_test_foo"
        )

        with (
            patch("stripe.Event.retrieve", return_value=retrieved_event),
            patch.object(Event, "process", return_value=None) as process_mock,
        ):
            response = self._send_event(
                posted_event, validation_method="retrieve_event"
            )

        self.assertEqual(response.status_code, 400)
        process_mock.assert_not_called()
        self.assertFalse(Event.objects.filter(id=posted_event["id"]).exists())

    def test_webhook_retrieve_event_changed_account_fail(self):
        for remote_account, posted_account in (
            (None, "acct_other"),
            ("acct_original", None),
            ("acct_original", "acct_other"),
        ):
            with self.subTest(remote=remote_account, posted=posted_account):
                remote_event = deepcopy(FAKE_EVENT_TRANSFER_CREATED)
                posted_event = deepcopy(FAKE_EVENT_TRANSFER_CREATED)
                if remote_account is not None:
                    remote_event["account"] = remote_account
                if posted_account is not None:
                    posted_event["account"] = posted_account
                retrieved_event = stripe.Event.construct_from(
                    remote_event, "sk_test_foo"
                )

                with (
                    patch("stripe.Event.retrieve", return_value=retrieved_event),
                    patch.object(Event, "process", return_value=None) as process_mock,
                ):
                    response = self._send_event(
                        posted_event, validation_method="retrieve_event"
                    )

                self.assertEqual(response.status_code, 400)
                process_mock.assert_not_called()
                self.assertFalse(Event.objects.filter(id=posted_event["id"]).exists())

    def test_webhook_retrieve_event_matching_account_pass(self):
        posted_event = deepcopy(FAKE_EVENT_TRANSFER_CREATED)
        posted_event["account"] = "acct_original"
        retrieved_event = stripe.Event.construct_from(
            deepcopy(posted_event), "sk_test_foo"
        )

        # Isolate validation and dispatch from downstream account syncing.
        with (
            patch("stripe.Event.retrieve", return_value=retrieved_event),
            patch.object(Event, "process", return_value=None) as process_mock,
        ):
            response = self._send_event(
                posted_event, validation_method="retrieve_event"
            )

        self.assertEqual(response.status_code, 200)
        process_mock.assert_called_once_with(
            posted_event, api_key=djstripe_settings.STRIPE_SECRET_KEY
        )

    @override_settings(
        DJSTRIPE_WEBHOOK_VALIDATION="verify_signature",
    )
    @patch.object(Transfer, "_attach_objects_post_save_hook")
    @patch(
        "stripe.Transfer.retrieve", return_value=deepcopy(FAKE_TRANSFER), autospec=True
    )
    @patch(
        "stripe.Event.retrieve",
        return_value=deepcopy(FAKE_EVENT_TRANSFER_CREATED),
        autospec=True,
    )
    def test_webhook_invalid_verify_signature_fail(
        self,
        event_retrieve_mock,
        transfer_retrieve_mock,
        transfer__attach_object_post_save_hook_mock,
    ):
        invalid_event = deepcopy(FAKE_EVENT_TRANSFER_CREATED)
        invalid_event["id"] = "evt_invalid"
        invalid_event["data"]["valid"] = "not really"

        # The endpoint has a secret but the request body has no real signature
        # — verification fails and the handler returns 400.
        self.webhook_endpoint.secret = "whsec_XXXXX"
        self.webhook_endpoint.save()
        resp = self._send_event(invalid_event, validation_method="verify_signature")

        self.assertEqual(resp.status_code, 400)
        self.assertFalse(Event.objects.filter(id="evt_invalid").exists())

    @override_settings(
        DJSTRIPE_WEBHOOK_VALIDATION="verify_signature",
    )
    @patch.object(Transfer, "_attach_objects_post_save_hook")
    @patch(
        "stripe.WebhookSignature.verify_header",
        return_value=True,
        autospec=True,
    )
    @patch(
        "stripe.Account.retrieve",
        return_value=deepcopy(FAKE_STANDARD_ACCOUNT),
        autospec=True,
    )
    @patch(
        "stripe.Transfer.retrieve", return_value=deepcopy(FAKE_TRANSFER), autospec=True
    )
    @patch(
        "stripe.Event.retrieve",
        return_value=deepcopy(FAKE_EVENT_TRANSFER_CREATED),
        autospec=True,
    )
    def test_webhook_verify_signature_pass(
        self,
        event_retrieve_mock,
        transfer_retrieve_mock,
        account_retrieve_mock,
        verify_header_mock,
        transfer__attach_object_post_save_hook_mock,
    ):
        # verify_signature requires a non-empty secret on the endpoint.
        self.webhook_endpoint.secret = "whsec_XXXXX"
        self.webhook_endpoint.save()

        resp = self._send_event(
            FAKE_EVENT_TRANSFER_CREATED, validation_method="verify_signature"
        )

        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Event.objects.filter(id="evt_invalid").exists())
        event_retrieve_mock.assert_not_called()

    def test_verify_signature_without_a_signature_header(self):
        # A request with no Stripe-Signature header cannot be verified. Stripe's
        # verify_header is typed to require the header, so we refuse before
        # calling it rather than handing it None.
        trigger = WebhookEventTrigger(headers={}, body="{}")

        with patch("stripe.WebhookSignature.verify_header") as verify_header_mock:
            assert trigger.verify_signature("whsec_XXXXX", tolerance=300) is False

        verify_header_mock.assert_not_called()

    @staticmethod
    def _stripe_signature_header(payload: str, secret: str, timestamp: int) -> str:
        """Compute a real Stripe-Signature header for the given payload.

        Mirrors how Stripe signs webhook requests:
            signed_payload = f"{timestamp}.{payload}"
            signature = HMAC-SHA256(secret, signed_payload).hexdigest()
            header = f"t={timestamp},v1={signature}"
        """
        signed_payload = f"{timestamp}.{payload}"
        signature = hmac.new(
            secret.encode("utf-8"),
            signed_payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"t={timestamp},v1={signature}"

    @override_settings(DJSTRIPE_WEBHOOK_VALIDATION="verify_signature")
    @patch.object(Transfer, "_attach_objects_post_save_hook")
    @patch(
        "stripe.Account.retrieve",
        return_value=deepcopy(FAKE_STANDARD_ACCOUNT),
        autospec=True,
    )
    @patch(
        "stripe.Transfer.retrieve", return_value=deepcopy(FAKE_TRANSFER), autospec=True
    )
    @patch(
        "stripe.Event.retrieve",
        return_value=deepcopy(FAKE_EVENT_TRANSFER_CREATED),
        autospec=True,
    )
    def test_webhook_real_signature_pass(
        self,
        event_retrieve_mock,
        transfer_retrieve_mock,
        account_retrieve_mock,
        transfer__attach_object_post_save_hook_mock,
    ):
        """End-to-end happy path exercising REAL Stripe HMAC signature
        verification (verify_header is NOT patched here)."""
        secret = "whsec_rguCE5LMINfRKjmIkxDJM1lOPXkAOQp3"
        self.webhook_endpoint.secret = secret
        self.webhook_endpoint.save()
        self._set_validation_method("verify_signature")

        payload = json.dumps(FAKE_EVENT_TRANSFER_CREATED)
        timestamp = int(time.time())
        signature_header = self._stripe_signature_header(payload, secret, timestamp)

        resp = Client().post(
            self._webhook_url(),
            payload,
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE=signature_header,
        )

        self.assertEqual(resp.status_code, 200)
        # The event was accepted (validated as a real Stripe signature) and
        # processed into an Event, with no retrieve_event fallback fired.
        self.assertTrue(Event.objects.filter(type="transfer.created").exists())
        event_retrieve_mock.assert_not_called()
        trigger = WebhookEventTrigger.objects.get()
        self.assertTrue(trigger.valid)

    @override_settings(DJSTRIPE_WEBHOOK_VALIDATION="verify_signature")
    @patch.object(Transfer, "_attach_objects_post_save_hook")
    @patch(
        "stripe.Account.retrieve",
        return_value=deepcopy(FAKE_STANDARD_ACCOUNT),
        autospec=True,
    )
    @patch(
        "stripe.Transfer.retrieve", return_value=deepcopy(FAKE_TRANSFER), autospec=True
    )
    @patch(
        "stripe.Event.retrieve",
        return_value=deepcopy(FAKE_EVENT_TRANSFER_CREATED),
        autospec=True,
    )
    def test_webhook_real_signature_tampered_fail(
        self,
        event_retrieve_mock,
        transfer_retrieve_mock,
        account_retrieve_mock,
        transfer__attach_object_post_save_hook_mock,
    ):
        """A request whose signature was computed with the wrong secret (or
        equivalently a tampered body) must be rejected by REAL signature
        verification (verify_header is NOT patched here)."""
        secret = "whsec_rguCE5LMINfRKjmIkxDJM1lOPXkAOQp3"
        self.webhook_endpoint.secret = secret
        self.webhook_endpoint.save()
        self._set_validation_method("verify_signature")

        invalid_event = deepcopy(FAKE_EVENT_TRANSFER_CREATED)
        invalid_event["id"] = "evt_invalid"
        payload = json.dumps(invalid_event)
        timestamp = int(time.time())
        # Sign with a DIFFERENT secret than the endpoint expects so the HMAC
        # does not match the body -> invalid signature.
        signature_header = self._stripe_signature_header(
            payload, "whsec_WRONGSECRETWRONGSECRETWRONG000000", timestamp
        )

        resp = Client().post(
            self._webhook_url(),
            payload,
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE=signature_header,
        )

        self.assertEqual(resp.status_code, 400)
        self.assertFalse(Event.objects.filter(id="evt_invalid").exists())
        event_retrieve_mock.assert_not_called()
        trigger = WebhookEventTrigger.objects.get()
        self.assertFalse(trigger.valid)

    @patch.object(Transfer, "_attach_objects_post_save_hook")
    @patch(
        "stripe.WebhookSignature.verify_header",
        return_value=True,
        autospec=True,
    )
    @patch(
        "stripe.Account.retrieve",
        return_value=deepcopy(FAKE_STANDARD_ACCOUNT),
        autospec=True,
    )
    @patch(
        "stripe.Transfer.retrieve", return_value=deepcopy(FAKE_TRANSFER), autospec=True
    )
    @patch(
        "stripe.Event.retrieve",
        return_value=deepcopy(FAKE_EVENT_TRANSFER_CREATED),
        autospec=True,
    )
    def test_webhook_endpoint_valid_tolerance_pass(
        self,
        event_retrieve_mock,
        transfer_retrieve_mock,
        account_retrieve_mock,
        verify_header_mock,
        transfer__attach_object_post_save_hook_mock,
    ):
        # Create WebhookEndpoint
        fake_webhook = deepcopy(FAKE_WEBHOOK_ENDPOINT_1)
        fake_webhook["secret"] = "whsec_XXXXX"
        fake_webhook["tolerance"] = 500
        webhook_endpoint = WebhookEndpoint.sync_from_stripe_data(fake_webhook)

        valid_event = deepcopy(FAKE_EVENT_TRANSFER_CREATED)
        resp = self._send_event_webhook_endpoint(
            valid_event, webhook_endpoint.djstripe_uuid
        )

        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Event.objects.filter(id="evt_invalid").exists())
        event_retrieve_mock.assert_not_called()

    @patch.object(
        WebhookEventTrigger.validate, "__defaults__", (None, "whsec_XXXXX", 300, None)
    )
    @patch.object(Transfer, "_attach_objects_post_save_hook")
    @patch("stripe.WebhookSignature.verify_header", autospec=True)
    @patch(
        "stripe.Account.retrieve",
        return_value=deepcopy(FAKE_STANDARD_ACCOUNT),
        autospec=True,
    )
    @patch(
        "stripe.Transfer.retrieve", return_value=deepcopy(FAKE_TRANSFER), autospec=True
    )
    @patch(
        "stripe.Event.retrieve",
        return_value=deepcopy(FAKE_EVENT_TRANSFER_CREATED),
        autospec=True,
    )
    def test_webhook_no_validation_pass(
        self,
        event_retrieve_mock,
        transfer_retrieve_mock,
        account_retrieve_mock,
        verify_header_mock,
        transfer__attach_object_post_save_hook_mock,
    ):
        invalid_event = deepcopy(FAKE_EVENT_TRANSFER_CREATED)
        invalid_event["id"] = "evt_invalid"
        invalid_event["data"]["valid"] = "not really"

        # ensure warning is raised
        with pytest.warns(Warning, match=r"WEBHOOK VALIDATION is disabled."):
            resp = self._send_event(invalid_event)

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(Event.objects.filter(id="evt_invalid").exists())
        event_retrieve_mock.assert_not_called()
        verify_header_mock.assert_not_called()

    def test_webhook_no_signature(self):
        self.assertEqual(WebhookEventTrigger.objects.count(), 0)
        resp = Client().post(self._webhook_url(), "{}", content_type="application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(WebhookEventTrigger.objects.count(), 0)

    def test_webhook_login_required_middleware(self):
        """
        The webhook view must stay reachable for unauthenticated Stripe
        requests when LoginRequiredMiddleware is enabled, rather than being
        redirected to the login page.

        Regression test for
        https://github.com/dj-stripe/dj-stripe/issues/2137
        """
        middleware = (
            *settings.MIDDLEWARE,
            "django.contrib.auth.middleware.LoginRequiredMiddleware",
        )
        with override_settings(MIDDLEWARE=middleware, LOGIN_URL="/login/"):
            resp = Client().post(
                self._webhook_url(), "{}", content_type="application/json"
            )

        # The view is reached (400 for the missing stripe-signature header)
        # instead of a 302 redirect to the login page.
        self.assertEqual(resp.status_code, 400)

    def test_webhook_remote_addr_missing(self):
        # REMOTE_ADDR=None and REMOTE_ADDR="" both mean "no client IP";
        # the webhook should still be recorded with a placeholder address.
        for remote_addr in (None, ""):
            with self.subTest(remote_addr=remote_addr):
                WebhookEventTrigger.objects.all().delete()
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    Client().post(
                        self._webhook_url(),
                        "{}",
                        content_type="application/json",
                        HTTP_STRIPE_SIGNATURE="PLACEHOLDER",
                        REMOTE_ADDR=remote_addr,
                    )

                self.assertEqual(WebhookEventTrigger.objects.count(), 1)
                event_trigger = WebhookEventTrigger.objects.first()
                self.assertEqual(event_trigger.remote_ip, "0.0.0.0")

    @patch.object(Transfer, "_attach_objects_post_save_hook")
    @patch(
        "djstripe.models.WebhookEventTrigger.validate", return_value=True, autospec=True
    )
    @patch("djstripe.models.WebhookEventTrigger.process", autospec=True)
    def test_webhook_reraise_exception(
        self,
        webhook_event_process_mock,
        webhook_event_validate_mock,
        transfer__attach_object_post_save_hook_mock,
    ):
        class ProcessException(Exception):
            pass

        exception_message = "process fail"

        webhook_event_process_mock.side_effect = ProcessException(exception_message)

        self.assertEqual(WebhookEventTrigger.objects.count(), 0)

        fake_event = deepcopy(FAKE_EVENT_TRANSFER_CREATED)

        with self.assertRaisesMessage(ProcessException, exception_message):
            self._send_event(fake_event)

        self.assertEqual(WebhookEventTrigger.objects.count(), 1)
        event_trigger = WebhookEventTrigger.objects.first()
        self.assertEqual(event_trigger.exception, exception_message)

    def test_webhook_view_is_exempt_from_atomic_requests(self):
        # #833: the trigger row (with exception/traceback) must persist on the
        # error path even under ATOMIC_REQUESTS, which requires the view to be
        # exempt so from_request can commit it before re-raising.
        from djstripe.views import ProcessWebhookView

        view = ProcessWebhookView.as_view()
        self.assertTrue(getattr(view, "_non_atomic_requests", None))

    @patch(
        "djstripe.models.WebhookEventTrigger.validate", return_value=True, autospec=True
    )
    @patch("djstripe.models.WebhookEventTrigger.process", autospec=True)
    def test_webhook_error_record_persists_when_processing_rolls_back(
        self, process_mock, validate_mock
    ):
        # #833: a failure during processing must roll back any partially-synced
        # objects, while the trigger row itself survives with the recorded error.
        from djstripe.models import Coupon

        class ProcessException(Exception):
            pass

        def process_side_effect(self, save=True, api_key=None):
            # A partial write that must be undone when processing then fails.
            Coupon.objects.create(id="co_rollback_marker")
            raise ProcessException("boom")

        process_mock.side_effect = process_side_effect

        with self.assertRaises(ProcessException):
            self._send_event(deepcopy(FAKE_EVENT_TRANSFER_CREATED))

        # The trigger row survives, with the error recorded ...
        self.assertEqual(WebhookEventTrigger.objects.count(), 1)
        trigger = WebhookEventTrigger.objects.first()
        self.assertEqual(trigger.exception, "boom")
        self.assertTrue(trigger.traceback)
        # ... but the partial processing write was rolled back.
        self.assertFalse(Coupon.objects.filter(id="co_rollback_marker").exists())

    @patch.object(
        WebhookEventTrigger.validate, "__defaults__", (None, "whsec_XXXXX", 300, None)
    )
    @patch.object(Transfer, "_attach_objects_post_save_hook")
    @patch(
        "stripe.Account.retrieve",
        return_value=deepcopy(FAKE_STANDARD_ACCOUNT),
        autospec=True,
    )
    @patch(
        "stripe.Transfer.retrieve", return_value=deepcopy(FAKE_TRANSFER), autospec=True
    )
    @patch("stripe.Event.retrieve", autospec=True)
    def test_webhook_with_transfer_event_duplicate(
        self,
        event_retrieve_mock,
        transfer_retrieve_mock,
        account_retrieve_mock,
        transfer__attach_object_post_save_hook_mock,
    ):
        fake_event = deepcopy(FAKE_EVENT_TRANSFER_CREATED)
        event_retrieve_mock.return_value = fake_event
        resp = self._send_event(fake_event)

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(Event.objects.filter(type="transfer.created").exists())
        self.assertEqual(1, Event.objects.filter(type="transfer.created").count())

        # Duplication
        resp = self._send_event(fake_event)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(1, Event.objects.filter(type="transfer.created").count())

    @patch.object(
        WebhookEventTrigger.validate, "__defaults__", (None, "whsec_XXXXX", 300, None)
    )
    @patch.object(Transfer, "_attach_objects_post_save_hook")
    @patch(
        "stripe.Account.retrieve",
        return_value=deepcopy(FAKE_STANDARD_ACCOUNT),
        autospec=True,
    )
    @patch(
        "stripe.Transfer.retrieve", return_value=deepcopy(FAKE_TRANSFER), autospec=True
    )
    @patch("stripe.Event.retrieve", autospec=True)
    def test_webhook_good_platform_account(
        self,
        event_retrieve_mock,
        transfer_retrieve_mock,
        account_retrieve_mock,
        transfer__attach_object_post_save_hook_mock,
    ):
        fake_event = deepcopy(FAKE_EVENT_TRANSFER_CREATED)
        event_retrieve_mock.return_value = fake_event
        resp = self._send_event(fake_event)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Event.objects.count(), 1)
        self.assertEqual(WebhookEventTrigger.objects.count(), 1)

        event_trigger = WebhookEventTrigger.objects.first()
        self.assertEqual(
            event_trigger.stripe_trigger_account.id, FAKE_STANDARD_ACCOUNT["id"]
        )

    @patch.object(
        WebhookEventTrigger.validate, "__defaults__", (None, "whsec_XXXXX", 300, None)
    )
    @patch.object(target=Event, attribute="invoke_webhook_handlers", autospec=True)
    @patch(
        "stripe.Transfer.retrieve", return_value=deepcopy(FAKE_TRANSFER), autospec=True
    )
    @patch("stripe.Event.retrieve", autospec=True)
    def test_webhook_error(
        self,
        event_retrieve_mock,
        transfer_retrieve_mock,
        mock_invoke_webhook_handlers,
    ):
        """Test the case where webhook processing fails to ensure we rollback
        and do not commit the Event object to the database.
        """
        mock_invoke_webhook_handlers.side_effect = KeyError("Test error")

        fake_event = deepcopy(FAKE_EVENT_TRANSFER_CREATED)
        event_retrieve_mock.return_value = fake_event
        with self.assertRaises(KeyError):
            self._send_event(fake_event)

        self.assertEqual(Event.objects.count(), 0)
        self.assertEqual(WebhookEventTrigger.objects.count(), 1)

        event_trigger = WebhookEventTrigger.objects.first()
        assert event_trigger
        self.assertEqual(event_trigger.exception, "'Test error'")


class TestWebhookHandlers(TestCase):
    def test_webhook_event_trigger_invalid_body(self):
        trigger = WebhookEventTrigger(remote_ip="127.0.0.1", body="invalid json")
        assert not trigger.json_body


class TestGetRemoteIp:
    class RequestClass:
        def __init__(self, data):
            self.data = data

        @property
        def headers(self):
            return HttpHeaders(self.META)

        @property
        def META(self):
            return self.data

    @pytest.mark.parametrize(
        "data",
        [
            {"HTTP_X_FORWARDED_FOR": "127.0.0.1,345.5.5.3,451.1.1.2"},
            {
                "REMOTE_ADDR": "422.0.0.1",
                "HTTP_X_FORWARDED_FOR": "127.0.0.1,345.5.5.3,451.1.1.2",
            },
            {
                "REMOTE_ADDR": "127.0.0.1",
            },
        ],
    )
    def test_get_remote_ip(self, data):
        request = self.RequestClass(data)
        assert get_remote_ip(request) == "127.0.0.1"

    @pytest.mark.parametrize(
        "data,expected",
        [
            # IPv4 with a port (e.g. appended by Azure) is stripped
            ({"HTTP_X_FORWARDED_FOR": "127.0.0.1:54321"}, "127.0.0.1"),
            (
                {"HTTP_X_FORWARDED_FOR": "127.0.0.1:54321,345.5.5.3:80"},
                "127.0.0.1",
            ),
            # Bare IPv6 addresses are left untouched
            ({"HTTP_X_FORWARDED_FOR": "2001:db8::1"}, "2001:db8::1"),
            ({"HTTP_X_FORWARDED_FOR": "::1"}, "::1"),
            # Bracketed IPv6, with and without a port
            ({"HTTP_X_FORWARDED_FOR": "[2001:db8::1]:8080"}, "2001:db8::1"),
            ({"HTTP_X_FORWARDED_FOR": "[2001:db8::1]"}, "2001:db8::1"),
        ],
    )
    def test_get_remote_ip_strips_port(self, data, expected):
        request = self.RequestClass(data)
        assert get_remote_ip(request) == expected

    @pytest.mark.parametrize(
        "data",
        [
            {
                "REMOTE_ADDR": "",
            },
            {
                "pqwwe": "127.0.0.1",
            },
        ],
    )
    def test_get_remote_ip_remote_addr_is_none(self, data):
        request = self.RequestClass(data)

        with pytest.warns(
            UserWarning,
            match=r"Could not determine remote IP \(missing REMOTE_ADDR\)\.",
        ):
            assert get_remote_ip(request) == "0.0.0.0"


class TestWebhookEndpoint(CreateAccountMixin):
    """Test Class to test WebhookEndpoint and its methods"""

    def test_sync_from_stripe_data_non_existent_webhook_endpoint(self):
        fake_webhook = deepcopy(FAKE_WEBHOOK_ENDPOINT_1)
        webhook_endpoint = WebhookEndpoint.sync_from_stripe_data(fake_webhook)

        assert webhook_endpoint.id == fake_webhook["id"]
        assert isinstance(webhook_endpoint.djstripe_uuid, UUID)

        # assert WebHookEndpoint's secret does not exist for a new sync
        assert not webhook_endpoint.secret

    def test_sync_from_stripe_data_dashboard_created_endpoint(self):
        # Endpoints created outside dj-stripe (eg. on the Stripe dashboard) have
        # no djstripe_uuid in their metadata. Syncing them must still work and
        # auto-generate a djstripe_uuid rather than crash with a DoesNotExist
        # caused by a NOT NULL violation (#2146).
        fake_webhook = deepcopy(FAKE_WEBHOOK_ENDPOINT_1)
        fake_webhook["metadata"] = {}
        del fake_webhook["djstripe_uuid"]

        webhook_endpoint = WebhookEndpoint.sync_from_stripe_data(fake_webhook)

        assert webhook_endpoint.id == fake_webhook["id"]
        assert isinstance(webhook_endpoint.djstripe_uuid, UUID)

        # Re-syncing keeps the generated uuid stable
        generated_uuid = webhook_endpoint.djstripe_uuid
        WebhookEndpoint.sync_from_stripe_data(deepcopy(fake_webhook))
        webhook_endpoint.refresh_from_db()
        assert webhook_endpoint.djstripe_uuid == generated_uuid

    def test_sync_from_stripe_data_existent_webhook_endpoint(self):
        fake_webhook_1 = deepcopy(FAKE_WEBHOOK_ENDPOINT_1)
        webhook_endpoint = WebhookEndpoint.sync_from_stripe_data(fake_webhook_1)
        assert webhook_endpoint
        assert webhook_endpoint.id == fake_webhook_1["id"]
        djstripe_uuid = webhook_endpoint.djstripe_uuid

        assert isinstance(djstripe_uuid, UUID)

        # assert WebHookEndpoint's secret does not exist for a new sync
        assert not webhook_endpoint.secret

        # add a secret to the webhook_endpoint
        fake_webhook_2 = deepcopy(FAKE_WEBHOOK_ENDPOINT_1)
        fake_webhook_2["secret"] = "whsec_rguCE5LMINfRKjmIkxDJM1lOPXkAOQp3"
        webhook_endpoint.secret = fake_webhook_2["secret"]
        webhook_endpoint.save()

        # re-sync the WebhookEndpoint instance
        WebhookEndpoint.sync_from_stripe_data(fake_webhook_2)

        webhook_endpoint.refresh_from_db()
        assert webhook_endpoint.id == fake_webhook_2["id"]
        # assert secret got updated
        assert webhook_endpoint.secret == fake_webhook_2["secret"]

        # assert UUID didn't get regenerated
        assert webhook_endpoint.djstripe_uuid == djstripe_uuid

    def test___str__(self):
        fake_webhook = deepcopy(FAKE_WEBHOOK_ENDPOINT_1)
        webhook_endpoint = WebhookEndpoint.sync_from_stripe_data(fake_webhook)
        assert webhook_endpoint
        assert str(webhook_endpoint) == webhook_endpoint.url
        assert (
            str(webhook_endpoint)
            == "https://dev.example.com/stripe/webhook/f6f9aa0e-cb6c-4e0f-b5ee-5e2b9e0716d8"
        )
