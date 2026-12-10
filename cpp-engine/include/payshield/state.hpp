// PayShield core: payment lifecycle state machine (single source of truth for legal transitions).
#pragma once
#include <array>
#include <optional>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace payshield {

enum class PaymentState {
    Created, Validated, Processing, Pending, Succeeded, Failed,
    RequiresReconciliation, RefundPending, PartiallyRefunded, Refunded
};

inline constexpr std::array<PaymentState, 10> kAllStates = {
    PaymentState::Created, PaymentState::Validated, PaymentState::Processing, PaymentState::Pending,
    PaymentState::Succeeded, PaymentState::Failed, PaymentState::RequiresReconciliation,
    PaymentState::RefundPending, PaymentState::PartiallyRefunded, PaymentState::Refunded};

inline std::string_view to_string(PaymentState s) {
    switch (s) {
        case PaymentState::Created: return "CREATED";
        case PaymentState::Validated: return "VALIDATED";
        case PaymentState::Processing: return "PROCESSING";
        case PaymentState::Pending: return "PENDING";
        case PaymentState::Succeeded: return "SUCCEEDED";
        case PaymentState::Failed: return "FAILED";
        case PaymentState::RequiresReconciliation: return "REQUIRES_RECONCILIATION";
        case PaymentState::RefundPending: return "REFUND_PENDING";
        case PaymentState::PartiallyRefunded: return "PARTIALLY_REFUNDED";
        case PaymentState::Refunded: return "REFUNDED";
    }
    return "UNKNOWN";
}

// Accepts the legacy v1 spelling "SUCCESS" as an alias of SUCCEEDED.
inline std::optional<PaymentState> parse_state(std::string_view text) {
    if (text == "SUCCESS") return PaymentState::Succeeded;
    for (auto s : kAllStates) if (to_string(s) == text) return s;
    return std::nullopt;
}

class StateMachine {
public:
    // Legal transitions. Anything not listed is rejected, including self-transitions.
    static bool allowed(PaymentState from, PaymentState to) {
        using S = PaymentState;
        switch (from) {
            case S::Created:   return to == S::Validated || to == S::Failed;
            case S::Validated: return to == S::Processing || to == S::Failed;
            case S::Processing:
                return to == S::Succeeded || to == S::Failed || to == S::Pending ||
                       to == S::RequiresReconciliation;
            case S::Pending:
                return to == S::Processing || to == S::Succeeded || to == S::Failed ||
                       to == S::RequiresReconciliation;
            case S::Failed:    return to == S::Pending || to == S::Processing;  // retry
            case S::RequiresReconciliation:
                return to == S::Succeeded || to == S::Failed || to == S::Pending;
            case S::Succeeded: return to == S::RefundPending;
            case S::RefundPending:
                return to == S::PartiallyRefunded || to == S::Refunded || to == S::Succeeded;
            case S::PartiallyRefunded: return to == S::RefundPending || to == S::Refunded;
            case S::Refunded:  return false;  // terminal
        }
        return false;
    }

    // v1 contract: `retry FAILED PENDING`
    static bool allowed_retry(PaymentState from, PaymentState to) {
        return from == PaymentState::Failed && (to == PaymentState::Pending || to == PaymentState::Processing);
    }

    static std::vector<std::pair<PaymentState, PaymentState>> table() {
        std::vector<std::pair<PaymentState, PaymentState>> out;
        for (auto a : kAllStates) for (auto b : kAllStates) if (allowed(a, b)) out.emplace_back(a, b);
        return out;
    }
};

}  // namespace payshield
