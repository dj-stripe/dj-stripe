"""
dj-stripe Model Manager Tests.
"""

import datetime
import decimal
from copy import deepcopy
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import models
from django.test import TestCase

from djstripe.models import (
    Charge,
    Customer,
    Invoice,
    Price,
    Subscription,
    SubscriptionItem,
    Transfer,
)
from djstripe.utils import get_timezone_utc

from . import (
    FAKE_PLATFORM_ACCOUNT,
    FAKE_PRICE,
    FAKE_PRICE_II,
    FAKE_PRODUCT,
    FAKE_TRANSFER,
)
from .conftest import CreateAccountMixin


def _unix(*args, **kwargs):
    """Build a Unix timestamp from a datetime spec."""
    return int(
        datetime.datetime(*args, tzinfo=get_timezone_utc(), **kwargs).timestamp()
    )


def _make_subscription(
    *, id, customer, plan, status, start_date, canceled_at=None, **extra_data
):
    """Create a Subscription row with stripe_data populated for ORM lookups.

    Most Subscription fields (status, start_date, canceled_at, plan, ...) live
    in stripe_data since the dj-stripe 2.10 refactor, so the manager methods
    filter via JSONField key paths.
    """
    stripe_data = {
        "id": id,
        "object": "subscription",
        "status": status,
        "start_date": start_date,
        "plan": {"id": plan.id} if plan is not None else None,
    }
    if canceled_at is not None:
        stripe_data["canceled_at"] = canceled_at
    stripe_data.update(extra_data)
    sub = Subscription(id=id, customer=customer, stripe_data=stripe_data)
    sub.save()
    return sub


class SubscriptionManagerTest(CreateAccountMixin, TestCase):
    def setUp(self):
        with patch(
            "stripe.Product.retrieve",
            return_value=deepcopy(FAKE_PRODUCT),
            autospec=True,
        ):
            self.plan = Price.sync_from_stripe_data(FAKE_PRICE)
            self.plan2 = Price.sync_from_stripe_data(FAKE_PRICE_II)

        # 10 active subscriptions on plan, started in Jan 2013
        for i in range(10):
            user = get_user_model().objects.create_user(
                username=f"patrick{i}", email=f"patrick{i}@example.com"
            )
            customer = Customer.objects.create(
                subscriber=user, id=f"cus_xxxxxxxxxxxxxx{i}", livemode=False
            )
            _make_subscription(
                id=f"sub_xxxxxxxxxxxxxx{i}",
                customer=customer,
                plan=self.plan,
                status="active",
                start_date=_unix(2013, 1, 1, 0, 0, 1),
            )

        # 1 canceled subscription on plan, canceled in April 2013
        user = get_user_model().objects.create_user(
            username="patrick11", email="patrick11@example.com"
        )
        customer = Customer.objects.create(
            subscriber=user, id="cus_xxxxxxxxxxxxxx11", livemode=False
        )
        _make_subscription(
            id="sub_xxxxxxxxxxxxxx11",
            customer=customer,
            plan=self.plan,
            status="canceled",
            start_date=_unix(2013, 1, 1, 0, 0, 1),
            canceled_at=_unix(2013, 4, 30),
        )

        # 1 active subscription on plan2
        user = get_user_model().objects.create_user(
            username="patrick12", email="patrick12@example.com"
        )
        customer = Customer.objects.create(
            subscriber=user, id="cus_xxxxxxxxxxxxxx12", livemode=False
        )
        _make_subscription(
            id="sub_xxxxxxxxxxxxxx12",
            customer=customer,
            plan=self.plan2,
            status="active",
            start_date=_unix(2013, 1, 1, 0, 0, 1),
        )

    def test_started_during_no_records(self):
        self.assertEqual(Subscription.objects.started_during(2013, 4).count(), 0)

    def test_started_during_has_records(self):
        self.assertEqual(Subscription.objects.started_during(2013, 1).count(), 12)

    def test_canceled_during(self):
        self.assertEqual(Subscription.objects.canceled_during(2013, 4).count(), 1)

    def test_canceled_all(self):
        self.assertEqual(Subscription.objects.canceled().count(), 1)

    def test_active_all(self):
        self.assertEqual(Subscription.objects.active().count(), 11)

    def test_churn(self):
        self.assertEqual(
            Subscription.objects.churn(), decimal.Decimal(1) / decimal.Decimal(11)
        )

    def test_started_plan_summary(self):
        results = list(Subscription.objects.started_plan_summary_for(2013, 1))
        # 11 subscriptions on plan, 1 on plan2
        keyed = {r["stripe_data__plan__id"]: r["count"] for r in results}
        self.assertEqual(keyed.get(self.plan.id), 11)
        self.assertEqual(keyed.get(self.plan2.id), 1)

    def test_active_plan_summary(self):
        results = list(Subscription.objects.active_plan_summary())
        # 10 active on plan, 1 active on plan2 (canceled one excluded)
        keyed = {r["stripe_data__plan__id"]: r["count"] for r in results}
        self.assertEqual(keyed.get(self.plan.id), 10)
        self.assertEqual(keyed.get(self.plan2.id), 1)

    def test_canceled_plan_summary(self):
        results = list(Subscription.objects.canceled_plan_summary_for(2013, 4))
        keyed = {r["stripe_data__plan__id"]: r["count"] for r in results}
        self.assertEqual(keyed.get(self.plan.id), 1)

    def test_status_filter_does_not_raise_field_error(self):
        # Regression test for issue #2197: Subscription.status was demoted from
        # a model column to a @property over stripe_data, but the manager
        # methods kept filtering on `status` as if it were still a column,
        # raising FieldError. Each lookup should now produce a queryset
        # backed by a stripe_data JSON path, not raise.
        for method in ("active", "canceled", "trialing", "past_due", "incomplete"):
            list(getattr(Subscription.objects, method)())

    def test_subscription_filters_are_composable_on_customer_relation(self):
        subscription = Subscription.objects.active().first()
        assert subscription is not None

        now = datetime.datetime.now(tz=datetime.UTC)
        subscription.stripe_data.update(
            {
                "current_period_end": int(
                    (now + datetime.timedelta(days=7)).timestamp()
                ),
                "cancel_at_period_end": True,
            }
        )
        subscription.save(update_fields=["stripe_data"])
        SubscriptionItem.objects.create(
            id="si_composable_filters",
            subscription=subscription,
            price=self.plan,
            livemode=False,
        )

        subscriptions = (
            subscription.customer.subscriptions.with_status("active", "trialing")
            .period_current()
            .scheduled_for_cancellation()
            .for_product(self.plan.product)
        )

        self.assertQuerySetEqual(subscriptions, [subscription])
        self.assertFalse(
            subscriptions.period_current(at=now + datetime.timedelta(days=8)).exists()
        )


class SubscriptionPeriodChurnTest(TestCase):
    """``churn(start, end)``. Expected values are worked out by hand per case."""

    FEB = datetime.datetime(2026, 2, 1, tzinfo=datetime.UTC)
    MARCH = datetime.datetime(2026, 3, 1, tzinfo=datetime.UTC)
    APRIL = datetime.datetime(2026, 4, 1, tzinfo=datetime.UTC)
    MAY = datetime.datetime(2026, 5, 1, tzinfo=datetime.UTC)

    def _subscribe(self, name, *, start=(2026, 1, 10), customer=None, **data):
        customer = customer or Customer.objects.create(id=f"cus_{name}", livemode=False)
        return _make_subscription(
            id=f"sub_{name}",
            customer=customer,
            plan=None,
            status=data.pop("status", "canceled" if data.get("ended_at") else "active"),
            start_date=_unix(*start),
            **data,
        )

    def _churn(self, start=MARCH, end=APRIL):
        return Subscription.objects.churn(start, end)

    def _add_base(self):
        """Two subscriptions running throughout, one of each ``ended_at`` shape."""
        self._subscribe("null", ended_at=None, trial_start=None, trial_end=None)
        self._subscribe("missing")

    def test_opening_base_is_the_denominator(self):
        self._add_base()
        self.assertEqual(self._churn(), 0)
        self._subscribe("ended", ended_at=_unix(2026, 3, 20))
        self._subscribe("ended_2", ended_at=_unix(2026, 3, 21))
        # 2 of the 4 running on 1 March. The all-time figure is 2 / 2.
        self.assertEqual(self._churn(), decimal.Decimal("0.5"))
        self.assertEqual(Subscription.objects.churn(), 1)

    def test_left_out_of_the_base(self):
        self._add_base()
        trial = {"trial_start": _unix(2026, 2, 20), "trial_end": _unix(2026, 3, 6)}
        feb, march = (2026, 2, 20), _unix(2026, 3, 15)
        cases = {
            "inside": {"start": (2026, 3, 5), "ended_at": march},
            "from_start": {"start": (2026, 3, 1), "ended_at": march},
            "ended_before": {"ended_at": _unix(2026, 2, 28, 23, 59, 59)},
            "trial_lapsed": {"start": feb, "ended_at": trial["trial_end"], **trial},
            "trial_converted": {"start": feb, "ended_at": march, **trial},
            "trial_converts_at_start": {
                "start": feb,
                "ended_at": march,
                "trial_start": _unix(*feb),
                "trial_end": _unix(2026, 3, 1),
            },
            "incomplete": {"start": (2026, 2, 28), "status": "incomplete"},
            "incomplete_expired": {
                "start": (2026, 2, 28, 12),
                "status": "incomplete_expired",
                "ended_at": _unix(2026, 3, 1, 11),
            },
        }
        self._subscribe("ended", ended_at=march)
        for name, data in cases.items():
            with self.subTest(name):
                subscription = self._subscribe(name, **data)
                churn = self._churn()
                subscription.delete()
                self.assertEqual(churn, decimal.Decimal(1) / decimal.Decimal(3))

    def test_kept_in_the_base(self):
        self._subscribe("ended", ended_at=_unix(2026, 3, 15))
        cases = {
            "trial_over": {
                "trial_start": _unix(2026, 1, 10),
                "trial_end": _unix(2026, 1, 24),
            },
            # Subscription.extend() puts a paying subscription back in a trial.
            "trial_later": {
                "status": "trialing",
                "trial_start": _unix(2026, 3, 10),
                "trial_end": _unix(2026, 4, 10),
            },
            "past_due": {"status": "past_due"},
            "unpaid": {"status": "unpaid"},
            "paused": {"status": "paused"},
        }
        for name, data in cases.items():
            with self.subTest(name):
                subscription = self._subscribe(name, **data)
                churn = self._churn()
                subscription.delete()
                self.assertEqual(churn, decimal.Decimal("0.5"))

    def test_cancellation_counts_when_the_subscription_ends(self):
        self._subscribe(
            "requested", canceled_at=_unix(2026, 3, 10), cancel_at_period_end=True
        )
        self._subscribe(
            "april", canceled_at=_unix(2026, 3, 25), ended_at=_unix(2026, 4, 10)
        )
        self.assertEqual(self._churn(), 0)
        self.assertEqual(self._churn(self.APRIL, self.MAY), decimal.Decimal("0.5"))

    def test_boundary_endings_count_once_across_adjacent_periods(self):
        self._add_base()
        self._subscribe("at_start", ended_at=_unix(2026, 3, 1))
        self._subscribe("at_end", ended_at=_unix(2026, 4, 1))
        self.assertEqual(self._churn(self.FEB, self.MARCH), 0)
        self.assertEqual(self._churn(), decimal.Decimal("0.25"))
        self.assertEqual(
            self._churn(self.APRIL, self.MAY), decimal.Decimal(1) / decimal.Decimal(3)
        )

    def test_counts_subscriptions_not_customers(self):
        customer = Customer.objects.create(id="cus_two", livemode=False)
        self._subscribe("first", customer=customer)
        self._subscribe("second", customer=customer, ended_at=_unix(2026, 3, 20))
        # Coming back on a new subscription does not undo the one that ended.
        self._subscribe("again", customer=customer, start=(2026, 3, 25))
        self.assertEqual(self._churn(), decimal.Decimal("0.5"))

    def test_empty_base(self):
        self.assertEqual(self._churn(), 0)
        self._subscribe("inside", start=(2026, 3, 5), ended_at=_unix(2026, 3, 25))
        self.assertEqual(self._churn(), 0)

    def test_composes_with_filters(self):
        self._add_base()
        self._subscribe("ended", ended_at=_unix(2026, 3, 20))
        self._subscribe("paused", status="paused")
        subscriptions = Subscription.objects.exclude(stripe_data__status="paused")
        self.assertEqual(self._churn(), decimal.Decimal("0.25"))
        self.assertEqual(
            subscriptions.churn(self.MARCH, self.APRIL),
            decimal.Decimal(1) / decimal.Decimal(3),
        )

    def test_boundaries_are_instants(self):
        self._add_base()
        # 1 April 02:00 UTC is still 31 March in New York (UTC-4).
        self._subscribe("ended", ended_at=_unix(2026, 4, 1, 2))
        new_york = datetime.timezone(datetime.timedelta(hours=-4))
        self.assertEqual(self._churn(), 0)
        self.assertEqual(
            self._churn(end=self.APRIL.replace(tzinfo=new_york)),
            decimal.Decimal(1) / decimal.Decimal(3),
        )
        self.assertEqual(self._churn(end=self.APRIL.astimezone(new_york)), 0)

    def test_boundaries_keep_fractions_of_a_second(self):
        self._add_base()
        self._subscribe("ended", ended_at=_unix(2026, 3, 1))
        # It ended half a second before the period, so it is not in the base.
        self.assertEqual(self._churn(self.MARCH.replace(microsecond=500_000)), 0)

    def test_repeated_hour_when_clocks_go_back(self):
        # 01:30 happens twice in New York on 1 November 2026: at 05:30 and 06:30 UTC.
        first = datetime.datetime(
            2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/New_York")
        )
        second = first.replace(fold=1)
        self._add_base()
        self._subscribe("ended", ended_at=_unix(2026, 11, 1, 6))
        self.assertEqual(
            self._churn(first, second), decimal.Decimal(1) / decimal.Decimal(3)
        )
        with self.assertRaises(ValueError):
            self._churn(second, first)

    def test_joined_rows_count_once(self):
        self._add_base()
        ended = self._subscribe("ended", ended_at=_unix(2026, 3, 20))
        for name in ("a", "b", "c"):
            Invoice.objects.create(
                id=f"in_{name}", livemode=False, customer=ended.customer
            )
        subscriptions = Subscription.objects.filter(
            models.Q(customer__invoices__isnull=True)
            | models.Q(customer__invoices__isnull=False)
        )
        self.assertEqual(subscriptions.count(), 5)
        self.assertEqual(
            subscriptions.churn(self.MARCH, self.APRIL),
            decimal.Decimal(1) / decimal.Decimal(3),
        )
        # Over all time: one canceled and two active Subscriptions.
        self.assertEqual(subscriptions.churn(), decimal.Decimal("0.5"))

    def test_uses_one_query(self):
        self._add_base()
        with self.assertNumQueries(1):
            self._churn()

    def test_rejects_invalid_periods(self):
        naive = datetime.datetime(2026, 3, 1)
        for start, end in (
            (self.MARCH, None),
            (None, self.APRIL),
            (naive, self.APRIL),
            (self.FEB, naive),
            (self.APRIL, self.MARCH),
            (self.MARCH, self.MARCH),
        ):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                self._churn(start, end)


class TransferManagerTest(TestCase):
    @patch.object(Transfer, "_attach_objects_post_save_hook")
    @patch(
        "stripe.Account.retrieve",
        return_value=deepcopy(FAKE_PLATFORM_ACCOUNT),
    )
    def test_transfer_summary(
        self, account_retrieve_mock, transfer__attach_object_post_save_hook_mock
    ):
        def FAKE_TRANSFER_III():
            data = deepcopy(FAKE_TRANSFER)
            data["id"] = "tr_17O4U52eZvKYlo2CmyYbDAEy"
            data["amount"] = 19010
            data["created"] = 1451560845
            return data

        def FAKE_TRANSFER_II():
            data = deepcopy(FAKE_TRANSFER)
            data["id"] = "tr_16hTzv2eZvKYlo2CWuyMmuvV"
            data["amount"] = 2000
            data["created"] = 1440420000
            return data

        Transfer.sync_from_stripe_data(deepcopy(FAKE_TRANSFER))
        Transfer.sync_from_stripe_data(FAKE_TRANSFER_II())
        Transfer.sync_from_stripe_data(FAKE_TRANSFER_III())

        self.assertEqual(Transfer.objects.during(2015, 8).count(), 2)

        totals = Transfer.objects.paid_totals_for(2015, 12)
        self.assertEqual(totals["total_amount"], 19010)


class ChargeManagerTest(TestCase):
    def setUp(self):
        customer = Customer.objects.create(id="cus_XXXXXXX", livemode=False)

        def make_charge(*, id, created, amount, amount_refunded, status, paid=False):
            stripe_data = {
                "id": id,
                "object": "charge",
                "amount_refunded": int(amount_refunded * 100)
                if isinstance(amount_refunded, decimal.Decimal)
                else amount_refunded,
                "paid": paid,
                "refunded": False,
                "disputed": False,
            }
            charge = Charge(
                id=id,
                customer=customer,
                created=created,
                amount=amount,
                currency="usd",
                status=status,
                stripe_data=stripe_data,
            )
            charge.save()
            return charge

        self.march_charge = make_charge(
            id="ch_XXXXMAR1",
            created=datetime.datetime(2015, 3, 31, tzinfo=get_timezone_utc()),
            amount=0,
            amount_refunded=0,
            status="pending",
        )
        self.april_charge_1 = make_charge(
            id="ch_XXXXAPR1",
            created=datetime.datetime(2015, 4, 1, tzinfo=get_timezone_utc()),
            amount=decimal.Decimal("20.15"),
            amount_refunded=0,
            status="succeeded",
            paid=True,
        )
        self.april_charge_2 = make_charge(
            id="ch_XXXXAPR2",
            created=datetime.datetime(2015, 4, 18, tzinfo=get_timezone_utc()),
            amount=decimal.Decimal("10.35"),
            amount_refunded=decimal.Decimal("5.35"),
            status="succeeded",
            paid=True,
        )
        self.april_charge_3 = make_charge(
            id="ch_XXXXAPR3",
            created=datetime.datetime(2015, 4, 30, tzinfo=get_timezone_utc()),
            amount=decimal.Decimal("100.00"),
            amount_refunded=decimal.Decimal("80.00"),
            status="pending",
            paid=False,
        )
        self.may_charge = make_charge(
            id="ch_XXXXMAY1",
            created=datetime.datetime(2015, 5, 1, tzinfo=get_timezone_utc()),
            amount=0,
            amount_refunded=0,
            status="pending",
        )
        self.november_charge = make_charge(
            id="ch_XXXXNOV1",
            created=datetime.datetime(2015, 11, 16, tzinfo=get_timezone_utc()),
            amount=0,
            amount_refunded=0,
            status="pending",
        )
        self.charge_2014 = make_charge(
            id="ch_XXXX20141",
            created=datetime.datetime(2014, 12, 31, tzinfo=get_timezone_utc()),
            amount=0,
            amount_refunded=0,
            status="pending",
        )
        self.charge_2016 = make_charge(
            id="ch_XXXX20161",
            created=datetime.datetime(2016, 1, 1, tzinfo=get_timezone_utc()),
            amount=0,
            amount_refunded=0,
            status="pending",
        )

    def test_is_during_april_2015(self):
        raw_charges = Charge.objects.during(year=2015, month=4)
        charges = [charge.id for charge in raw_charges]

        self.assertIn(self.april_charge_1.id, charges, "April charge 1 not in charges.")
        self.assertIn(self.april_charge_2.id, charges, "April charge 2 not in charges.")
        self.assertIn(self.april_charge_3.id, charges, "April charge 3 not in charges.")

        self.assertNotIn(
            self.march_charge.id, charges, "March charge unexpectedly in charges."
        )
        self.assertNotIn(
            self.may_charge.id, charges, "May charge unexpectedly in charges."
        )
        self.assertNotIn(
            self.november_charge.id, charges, "November charge unexpectedly in charges."
        )
        self.assertNotIn(
            self.charge_2014.id, charges, "2014 charge unexpectedly in charges."
        )
        self.assertNotIn(
            self.charge_2016.id, charges, "2016 charge unexpectedly in charges."
        )

    def test_is_during_december_2015_rollover(self):
        # The 2016 charge is on 2016-01-01 00:00 UTC, i.e. the start of the
        # *next* month, and so must be excluded from December by the half-open
        # [start, next_month) UTC range (which must roll the year over).
        december_charge = Charge(
            id="ch_XXXXDEC1",
            customer=Customer.objects.get(id="cus_XXXXXXX"),
            created=datetime.datetime(2015, 12, 15, tzinfo=get_timezone_utc()),
            amount=0,
            currency="usd",
            status="pending",
            stripe_data={"id": "ch_XXXXDEC1", "object": "charge"},
        )
        december_charge.save()

        charges = [charge.id for charge in Charge.objects.during(year=2015, month=12)]

        self.assertIn(december_charge.id, charges)
        self.assertNotIn(self.november_charge.id, charges)
        self.assertNotIn(self.charge_2016.id, charges)

    def test_during_is_utc_regardless_of_time_zone(self):
        # Stripe stores `created` in UTC, so `during()` must select the same
        # calendar month no matter what settings.TIME_ZONE is active.
        from django.test import override_settings

        april_utc = {charge.id for charge in Charge.objects.during(year=2015, month=4)}

        for tz in ("UTC", "America/New_York", "Asia/Tokyo"):
            with override_settings(TIME_ZONE=tz):
                april = {
                    charge.id for charge in Charge.objects.during(year=2015, month=4)
                }
                self.assertEqual(
                    april,
                    april_utc,
                    f"during() selection changed under TIME_ZONE={tz}",
                )
                # Boundary charges (00:00 UTC on month edges) stay excluded.
                self.assertNotIn(self.march_charge.id, april)
                self.assertNotIn(self.may_charge.id, april)

    def test_get_paid_totals_for_april_2015(self):
        paid_totals = Charge.objects.paid_totals_for(year=2015, month=4)

        self.assertEqual(
            decimal.Decimal("30.50"),
            paid_totals["total_amount"],
            "Total amount is not correct.",
        )
        self.assertEqual(
            535,
            paid_totals["total_refunded"],
            "Total amount refunded is not correct.",
        )
