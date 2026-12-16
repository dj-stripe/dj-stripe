# Managing subscriptions and payment methods

All of the methods below call the Stripe API and sync the result back into the
local database, so the returned object is current without waiting for a webhook.

## Changing a subscription

[`Subscription.update()`][djstripe.models.billing.Subscription.update] accepts any
argument the Stripe
[update subscription](https://stripe.com/docs/api/subscriptions/update) endpoint
takes:

```python
subscription = customer.subscriptions.active().first()

# Change quantity or price on the existing item
subscription.update(
    items=[{"id": subscription.items.first().id, "price": new_price.id}],
    proration_behavior="create_prorations",
)

# Pause collection
subscription.update(pause_collection={"behavior": "void"})
```

## Cancelling

[`Subscription.cancel()`][djstripe.models.billing.Subscription.cancel] cancels
immediately by default. Pass `at_period_end=True` to keep the subscription active
until the current period ends:

```python
subscription.cancel(at_period_end=True)
```

Subscriptions scheduled this way are returned by
`Subscription.objects.scheduled_for_cancellation()`. To undo before the period
ends, call `subscription.update(cancel_at_period_end=False)`.

## Measuring churn

Pass a period to `Subscription.objects.churn()` to get the share of the
subscriptions running just before `start` that ended before `end`:

```python
from datetime import UTC, datetime

Subscription.objects.filter(livemode=True).churn(
    datetime(2026, 3, 1, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC)
)
```

If 50 subscriptions were running when March began and 2 of them ended in March,
the result is `Decimal("0.04")`. Subscriptions that started in March, or were
still in a trial when it began, are in neither number. A subscription set to cancel at the end
of its period counts when it ends, not when the customer asks.

This counts subscriptions, not customers: a customer who ends one subscription
and starts another still counts as one ended. The Stripe Dashboard shows a
different figure, because it counts subscribers and adds new ones to the
denominator.

To leave out statuses such as `paused` or `unpaid`, or to look at one product,
filter first: `Subscription.objects.for_product(product).churn(start, end)`.

## Extending

[`Subscription.extend(delta)`][djstripe.models.billing.Subscription.extend] pushes
the next billing date out by a positive `timedelta`, for out-of-band payment such
as gift cards:

```python
from datetime import timedelta

subscription.extend(timedelta(days=30))
```

**Warning:** Extension works by moving `trial_end`, so Stripe sets the
subscription status to `trialing` until the new date.

## Payment methods

Attach a payment method collected in the browser with
[`Customer.add_payment_method()`][djstripe.models.core.Customer.add_payment_method];
it becomes the default unless you pass `set_default=False`. See
[Adding a payment method](add_payment_method_to_customer.md).

To change the default later, update the customer in Stripe and sync:

```python
import stripe
from djstripe.models import Customer

stripe_customer = stripe.Customer.modify(
    customer.id,
    invoice_settings={"default_payment_method": payment_method.id},
    api_key=customer.default_api_key,
)
Customer.sync_from_stripe_data(stripe_customer)
```

To remove a payment method, call
[`PaymentMethod.detach()`][djstripe.models.payment_methods.PaymentMethod.detach]:

```python
payment_method = customer.payment_methods.get(id="pm_...")
payment_method.detach()
```

A detached payment method can no longer be charged and is unlinked from the
customer locally.
