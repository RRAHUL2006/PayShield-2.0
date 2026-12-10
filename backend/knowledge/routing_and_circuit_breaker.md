# Routing and the circuit breaker

## Strategies
Reliability prefers the highest success rate. Speed prefers the lowest latency. Cost prefers the lowest fee. Balanced mixes them with weights. Adaptive is balanced with a penalty for providers whose success rate is trending down. Scores are normalised and ties break on provider id, so the same input always gives the same choice.

## Observed metrics
Success rate and latency come from real attempts, smoothed toward the provider's declared target so a new provider is not judged on two samples. Business declines do not count against a provider; infrastructure failures do.

## Circuit breaker
After CIRCUIT_FAILURE_THRESHOLD consecutive infrastructure failures a provider's circuit opens and it receives no traffic. After the cooldown one probe request is allowed (half-open). A success closes the circuit; a failure reopens it.

## Changing policy
A routing policy change is a request that a human approver must approve before it takes effect.
