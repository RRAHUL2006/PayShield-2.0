// Minimal dependency-free test runner (no network/FetchContent needed to build tests).
#include <atomic>
#include <cstdint>
#include <iostream>
#include <thread>
#include <vector>

#include "payshield/idempotency.hpp"
#include "payshield/refund.hpp"
#include "payshield/state.hpp"
#include "payshield/validation.hpp"

using namespace payshield;
static int failures = 0, checks = 0;
#define CHECK(cond) do { ++checks; if (!(cond)) { ++failures; std::cerr << "FAIL " << __FILE__ << ":" << __LINE__ << "  " #cond "\n"; } } while (0)

void test_amount_validation() {
    CHECK(!validate_amount(0).valid);
    CHECK(!validate_amount(-5).valid);
    CHECK(validate_amount(1).valid);
    CHECK(validate_amount(kMaxAmountPaise).valid);
    CHECK(!validate_amount(kMaxAmountPaise + 1).valid);
    CHECK(!validate_payment(100, "JPY", "UPI").valid);
    CHECK(!validate_payment(100, "INR", "Cheque").valid);
    CHECK(validate_payment(100, "INR", "Net Banking").valid);
}

void test_state_machine() {
    using S = PaymentState;
    // Happy path
    CHECK(StateMachine::allowed(S::Created, S::Validated));
    CHECK(StateMachine::allowed(S::Validated, S::Processing));
    CHECK(StateMachine::allowed(S::Processing, S::Succeeded));
    CHECK(StateMachine::allowed(S::Succeeded, S::RefundPending));
    CHECK(StateMachine::allowed(S::RefundPending, S::PartiallyRefunded));
    CHECK(StateMachine::allowed(S::PartiallyRefunded, S::RefundPending));
    CHECK(StateMachine::allowed(S::PartiallyRefunded, S::Refunded));
    // Safety: success only reachable from in-flight/uncertain states, never straight from CREATED/VALIDATED/FAILED
    CHECK(!StateMachine::allowed(S::Created, S::Succeeded));
    CHECK(!StateMachine::allowed(S::Validated, S::Succeeded));
    CHECK(!StateMachine::allowed(S::Failed, S::Succeeded));
    CHECK(!StateMachine::allowed(S::Refunded, S::Succeeded));
    CHECK(!StateMachine::allowed(S::Succeeded, S::Failed));
    CHECK(!StateMachine::allowed(S::Succeeded, S::Refunded));  // must pass through REFUND_PENDING
    // Terminal and self transitions
    for (auto s : kAllStates) { CHECK(!StateMachine::allowed(s, s)); CHECK(!StateMachine::allowed(S::Refunded, s)); }
    // Uncertain outcome can resolve either way but not be silently skipped
    CHECK(StateMachine::allowed(S::RequiresReconciliation, S::Succeeded));
    CHECK(StateMachine::allowed(S::RequiresReconciliation, S::Failed));
    // legacy alias
    CHECK(parse_state("SUCCESS").value() == S::Succeeded);
    CHECK(!parse_state("BOGUS").has_value());
    // v1 retry contract
    CHECK(StateMachine::allowed_retry(S::Failed, S::Pending));
    CHECK(!StateMachine::allowed_retry(S::Succeeded, S::Pending));
    CHECK(!StateMachine::allowed_retry(S::Refunded, S::Pending));
    // every string round-trips
    for (auto s : kAllStates) CHECK(parse_state(to_string(s)).value() == s);
}

void test_refund_math() {
    CHECK(check_refund(10000, 0, 10000).ok);
    CHECK(check_refund(10000, 0, 2500).ok);
    CHECK(check_refund(10000, 2500, 7500).ok);               // multiple partials summing to the total
    CHECK(!check_refund(10000, 2500, 7501).ok);              // one paisa over
    CHECK(!check_refund(10000, 10000, 1).ok);                // fully reserved
    CHECK(!check_refund(10000, 0, 0).ok);
    CHECK(!check_refund(10000, 0, -1).ok);
    CHECK(!check_refund(10000, 12000, 1).ok);                // corrupt totals
    CHECK(check_refund(10000, 2500, 1).refundable_remaining == 7500);
    CHECK(check_refund(INT64_MAX, INT64_MAX - 5, 5).ok);     // no overflow at the boundary
    CHECK(!check_refund(INT64_MAX, INT64_MAX - 5, 6).ok);
    CHECK(status_after_refund(10000, 0) == PaymentState::Succeeded);
    CHECK(status_after_refund(10000, 1) == PaymentState::PartiallyRefunded);
    CHECK(status_after_refund(10000, 10000) == PaymentState::Refunded);
}

void test_idempotency_basic() {
    IdempotencyStore s;
    CHECK(s.claim("k1", "fpA") == ClaimResult::New);
    CHECK(s.claim("k1", "fpA") == ClaimResult::Replay);
    CHECK(s.claim("k1", "fpB") == ClaimResult::Conflict);
    CHECK(s.claim("k2", "fpB") == ClaimResult::New);
    CHECK(s.size() == 2);
}

void test_idempotency_concurrent() {
    // 64 threads race for the same key: exactly one may win.
    IdempotencyStore s;
    std::atomic<int> winners{0}, replays{0}, conflicts{0};
    std::vector<std::thread> ts;
    for (int i = 0; i < 64; ++i)
        ts.emplace_back([&] {
            switch (s.claim("payment-123", "same-fingerprint")) {
                case ClaimResult::New: ++winners; break;
                case ClaimResult::Replay: ++replays; break;
                case ClaimResult::Conflict: ++conflicts; break;
            }
        });
    for (auto& t : ts) t.join();
    CHECK(winners == 1); CHECK(replays == 63); CHECK(conflicts == 0); CHECK(s.size() == 1);

    // Many keys in parallel: every key is claimed exactly once.
    IdempotencyStore many;
    std::atomic<int> news{0};
    std::vector<std::thread> t2;
    for (int t = 0; t < 8; ++t)
        t2.emplace_back([&] { for (int k = 0; k < 500; ++k) if (many.claim("k" + std::to_string(k), "f") == ClaimResult::New) ++news; });
    for (auto& t : t2) t.join();
    CHECK(news == 500); CHECK(many.size() == 500);
}

int main() {
    test_amount_validation(); test_state_machine(); test_refund_math();
    test_idempotency_basic(); test_idempotency_concurrent();
    std::cout << checks << " checks, " << failures << " failures\n";
    return failures == 0 ? 0 : 1;
}
