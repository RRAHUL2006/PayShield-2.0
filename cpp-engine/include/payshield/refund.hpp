// Deterministic refund arithmetic. All money is integer minor units (paise); no floating point.
#pragma once
#include <cstdint>
#include <string>

#include "payshield/state.hpp"

namespace payshield {

struct RefundCheck {
    bool ok;
    std::int64_t refundable_remaining;  // before this request
    std::string message;
};

// paid: original captured amount. reserved: sum of refunds already completed OR in flight.
// requested: amount being asked for now. Rejects anything that could exceed `paid`.
inline RefundCheck check_refund(std::int64_t paid, std::int64_t reserved, std::int64_t requested) {
    if (paid <= 0 || reserved < 0) return {false, 0, "invalid payment or refund totals"};
    if (reserved > paid) return {false, 0, "existing refunds already exceed the payment amount"};
    const std::int64_t remaining = paid - reserved;
    if (requested <= 0) return {false, remaining, "refund amount must be positive"};
    if (requested > remaining) return {false, remaining, "refund exceeds the refundable amount"};
    return {true, remaining, "refund permitted"};
}

// Status of the payment once `refunded_total` has actually been refunded.
inline PaymentState status_after_refund(std::int64_t paid, std::int64_t refunded_total) {
    if (refunded_total >= paid) return PaymentState::Refunded;
    if (refunded_total > 0) return PaymentState::PartiallyRefunded;
    return PaymentState::Succeeded;
}

}  // namespace payshield
