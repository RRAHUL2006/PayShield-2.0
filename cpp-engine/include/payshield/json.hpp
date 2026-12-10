#pragma once
#include <cstdio>
#include <string>
#include <string_view>

namespace payshield {
inline std::string json_escape(std::string_view in) {
    std::string out;
    out.reserve(in.size() + 2);
    for (unsigned char c : in) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (c < 0x20) { char buf[8]; std::snprintf(buf, sizeof buf, "\\u%04x", c); out += buf; }
                else out += static_cast<char>(c);
        }
    }
    return out;
}
inline std::string jstr(std::string_view s) { return "\"" + json_escape(s) + "\""; }
inline const char* jbool(bool b) { return b ? "true" : "false"; }
}  // namespace payshield
