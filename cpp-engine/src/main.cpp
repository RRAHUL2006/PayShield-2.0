// payment-core CLI. Every command prints exactly one line of JSON on stdout.
// Exit codes: 0 = command processed (inspect the JSON), 2 = usage error.
#include <charconv>
#include <iostream>
#include <string>
#include <vector>

#include "payshield/json.hpp"
#include "payshield/refund.hpp"
#include "payshield/state.hpp"
#include "payshield/validation.hpp"

using namespace payshield;

namespace {
constexpr const char* kVersion = "2.0.0";

bool parse_i64(const std::string& s, std::int64_t& out) {
    const char* b = s.data(); const char* e = b + s.size();
    auto [p, ec] = std::from_chars(b, e, out);
    return ec == std::errc() && p == e;
}
int usage(const std::string& msg) {
    std::cout << "{\"ok\":false,\"message\":" << jstr(msg) << "}\n";
    return 2;
}
}  // namespace

int main(int argc, char* argv[]) {
    if (argc < 2) return usage("missing command");
    const std::string cmd = argv[1];
    const std::vector<std::string> a(argv + 2, argv + argc);

    if (cmd == "health") { std::cout << "{\"ok\":true,\"engine\":\"cpp20\",\"version\":\"" << kVersion << "\"}\n"; return 0; }
    if (cmd == "version") { std::cout << "{\"ok\":true,\"version\":\"" << kVersion << "\"}\n"; return 0; }

    if (cmd == "validate" && a.size() == 1) {
        std::int64_t amount;
        if (!parse_i64(a[0], amount)) { std::cout << "{\"valid\":false,\"message\":\"invalid integer amount\"}\n"; return 0; }
        auto r = validate_amount(amount);
        std::cout << "{\"valid\":" << jbool(r.valid) << ",\"message\":" << jstr(r.message) << "}\n";
        return 0;
    }
    if (cmd == "validate-payment" && a.size() == 3) {
        std::int64_t amount;
        if (!parse_i64(a[0], amount)) { std::cout << "{\"valid\":false,\"message\":\"invalid integer amount\"}\n"; return 0; }
        auto r = validate_payment(amount, a[1], a[2]);
        std::cout << "{\"valid\":" << jbool(r.valid) << ",\"message\":" << jstr(r.message) << "}\n";
        return 0;
    }
    if ((cmd == "transition" || cmd == "retry") && a.size() == 2) {
        auto from = parse_state(a[0]); auto to = parse_state(a[1]);
        bool ok = from && to && (cmd == "transition" ? StateMachine::allowed(*from, *to)
                                                     : StateMachine::allowed_retry(*from, *to));
        const char* what = cmd == "transition" ? "transition" : "retry transition";
        std::cout << "{\"allowed\":" << jbool(ok) << ",\"message\":\"" << what << (ok ? " accepted" : " rejected") << "\"}\n";
        return 0;
    }
    if (cmd == "refund-check" && a.size() == 3) {
        std::int64_t paid, reserved, requested;
        if (!parse_i64(a[0], paid) || !parse_i64(a[1], reserved) || !parse_i64(a[2], requested))
            return usage("refund-check needs three integers: paid reserved requested");
        auto r = check_refund(paid, reserved, requested);
        std::cout << "{\"ok\":" << jbool(r.ok) << ",\"refundable_remaining\":" << r.refundable_remaining
                  << ",\"message\":" << jstr(r.message) << "}\n";
        return 0;
    }
    if (cmd == "refund-status" && a.size() == 2) {
        std::int64_t paid, refunded;
        if (!parse_i64(a[0], paid) || !parse_i64(a[1], refunded)) return usage("refund-status needs two integers: paid refunded_total");
        std::cout << "{\"status\":" << jstr(to_string(status_after_refund(paid, refunded))) << "}\n";
        return 0;
    }
    if (cmd == "table" && a.empty()) {
        std::cout << "{\"transitions\":[";
        bool first = true;
        for (auto& [x, y] : StateMachine::table()) {
            std::cout << (first ? "" : ",") << "[\"" << to_string(x) << "\",\"" << to_string(y) << "\"]";
            first = false;
        }
        std::cout << "]}\n";
        return 0;
    }
    return usage("unknown command or invalid arguments");
}
