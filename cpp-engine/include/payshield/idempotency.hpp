// Thread-safe idempotency registry: the first caller for a key wins; identical replays are detected;
// the same key with a different fingerprint is a conflict.
#pragma once
#include <mutex>
#include <string>
#include <unordered_map>

namespace payshield {

enum class ClaimResult { New, Replay, Conflict };

class IdempotencyStore {
public:
    ClaimResult claim(const std::string& key, const std::string& fingerprint) {
        std::lock_guard<std::mutex> guard(mutex_);
        auto [it, inserted] = entries_.try_emplace(key, fingerprint);
        if (inserted) return ClaimResult::New;
        return it->second == fingerprint ? ClaimResult::Replay : ClaimResult::Conflict;
    }
    std::size_t size() const {
        std::lock_guard<std::mutex> guard(mutex_);
        return entries_.size();
    }
private:
    mutable std::mutex mutex_;
    std::unordered_map<std::string, std::string> entries_;
};

}  // namespace payshield
