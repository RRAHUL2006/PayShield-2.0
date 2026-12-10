// Deterministic payment-request validation.
#pragma once
#include <algorithm>
#include <cstdint>
#include <string>
#include <string_view>

namespace payshield {

struct ValidationResult { bool valid; std::string message; };

inline constexpr std::int64_t kMaxAmountPaise = 100'000'000;  // INR 1,000,000

inline ValidationResult validate_amount(std::int64_t amount_paise) {
    if (amount_paise <= 0) return {false, "amount must be positive"};
    if (amount_paise > kMaxAmountPaise) return {false, "amount exceeds the per-transaction limit"};
    return {true, "accepted"};
}

inline bool supported_currency(std::string_view c) { return c == "INR" || c == "USD" || c == "EUR"; }
inline bool supported_method(std::string_view m) {
    return m == "UPI" || m == "Card" || m == "Net Banking" || m == "Wallet";
}

inline ValidationResult validate_payment(std::int64_t amount, std::string_view currency, std::string_view method) {
    if (auto a = validate_amount(amount); !a.valid) return a;
    if (!supported_currency(currency)) return {false, "unsupported currency"};
    if (!supported_method(method)) return {false, "unsupported payment method"};
    return {true, "accepted"};
}

}  // namespace payshield
