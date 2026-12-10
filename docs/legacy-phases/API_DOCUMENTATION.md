# API documentation

Base URL: `http://localhost:8000`

## Health
`GET /health`

## List payments
`GET /api/payments`

## Create payment
`POST /api/payments`
Header: `Idempotency-Key: a-client-generated-key`

JSON body:
```json
{
  "customer_name": "Rahul",
  "customer_email": "rahul@example.com",
  "amount_paise": 25000,
  "method": "UPI"
}
```

## Get payment
`GET /api/payments/{payment_id}`

## Sandbox outcome
`POST /api/payments/{payment_id}/simulate?outcome=SUCCESS`
Allowed outcomes: `SUCCESS`, `FAILED`.

## Full refund
`POST /api/payments/{payment_id}/refunds`
Body: `{}`. Only successful payments can be refunded in this demo.
