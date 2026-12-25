# Creating individual charges

## Payment Intents (recommended)

[`PaymentIntent.create()`][djstripe.models.core.PaymentIntent.create] creates a
[PaymentIntent](https://stripe.com/docs/payments/payment-intents) in Stripe and
syncs it. This supports SCA and all payment method types:

```python
from djstripe.models import PaymentIntent

intent = PaymentIntent.create(
    amount=1000,  # minor units: 10.00 USD
    currency="usd",
    customer=customer,
    payment_method=customer.default_payment_method,
    off_session=True,
    confirm=True,
)
```

Keyword arguments are passed through to the Stripe API; dj-stripe model
instances are converted to their ids.

Collect the payment method in the browser first; see
[Integrating Stripe Elements](../stripe_elements_js.md). The resulting `Charge` is
synced through webhooks or when the intent is synced.

## `Customer.charge()` (legacy Charges API)

[`Customer.charge()`][djstripe.models.core.Customer.charge] wraps the older
[Charges API](https://stripe.com/docs/api/charges/create). It takes a `Decimal`
amount in major units and charges the customer's default source:

```python
from decimal import Decimal

customer.charge(Decimal("10.00"), currency="usd")
```

For [zero-decimal currencies](#displaying-amounts) such as JPY, `Customer.charge()`
still multiplies the amount by 100. Use `PaymentIntent.create()` for those.

This does not handle authentication challenges such as 3D Secure and can fail
where SCA applies.

## Displaying amounts

Stripe expresses most amounts in hundredths of the currency's main unit (`1000` is
10.00 USD), but uses whole units for
[zero-decimal currencies](https://docs.stripe.com/currencies#zero-decimal) (`1000`
is 1,000 JPY). `djstripe.utils.get_friendly_stripe_amount()` formats an amount
received from Stripe accordingly:

```python
from djstripe.utils import get_friendly_stripe_amount

get_friendly_stripe_amount(1000, "usd")  # "$10.00 USD"
get_friendly_stripe_amount(1000, "jpy")  # "1,000 JPY"
```

If the amount is already in the main unit, use
`djstripe.utils.get_friendly_currency_amount()` instead.

The currencies treated as zero-decimal are BIF, CLP, DJF, GNF, JPY, KMF, KRW, MGA,
PYG, RWF, VND, VUV, XAF, XOF and XPF, as listed in
`djstripe_settings.ZERO_DECIMAL_CURRENCIES`.

This only affects amounts shown as text, such as `str(charge)` or
`Price.human_readable_price`. Stored values are unchanged: `Charge.amount` is always
Stripe's amount divided by 100, so a charge of 1,000 JPY is stored as `10.00`. To
format it yourself, use `get_friendly_stripe_amount(charge.amount * 100, charge.currency)`.
