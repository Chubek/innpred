// INNML/2 records are pre-order: L start end child-count, A/Q start end
// hex-text. A rejected input produces E offset message and exits with status 1.
#include <iostream>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>
#include <LibDSL.hpp>

namespace {
struct Record {
    const dsl::SExpr& node;
    std::size_t start, end;
};

// libstone's LocatedSExpr attaches only an input envelope to the root. Walk
// the already accepted tree to recover token boundaries; libstone alone
// determines the tree, decoded values, and whether the input is accepted.
struct Boundaries {
    std::string_view source;
    std::size_t pos = 0;
    std::vector<Record> records;

    void skip_trivia() {
        while (pos < source.size()) {
            if (static_cast<unsigned char>(source[pos]) <= ' ') {
                ++pos;
            } else if (source[pos] == ';') {
                const auto newline = source.find('\n', pos + 1);
                pos = newline == source.npos ? source.size() : newline;
            } else {
                break;
            }
        }
    }

    void consume(char expected) {
        if (pos == source.size() || source[pos] != expected)
            throw std::logic_error("libstone tree and source boundaries disagree");
        ++pos;
    }

    void locate(const dsl::SExpr& node) {
        skip_trivia();
        const auto index = records.size();
        records.push_back({node, pos, pos});
        if (!node.is_atom) {
            consume('(');
            for (const auto& child : node.items)
                locate(child);
            skip_trivia();
            consume(')');
        } else if (source[pos] == '"') {
            consume('"');
            while (pos < source.size() && source[pos] != '"') {
                if (source[pos++] == '\\' && pos < source.size())
                    ++pos;
            }
            consume('"');
        } else {
            if (source.substr(pos, node.text.size()) != node.text)
                throw std::logic_error("libstone atom and source boundaries disagree");
            pos += node.text.size();
        }
        records[index].end = pos;
    }
};

void emit(const Record& record) {
    const auto& node = record.node;
    const auto tag = node.is_atom ? (node.quoted ? 'Q' : 'A') : 'L';
    std::cout << tag << ' ' << record.start << ' ' << record.end << ' ';
    if (!node.is_atom) {
        std::cout << node.items.size();
    } else {
        constexpr char hex[] = "0123456789abcdef";
        for (unsigned char c : node.text)
            std::cout << hex[c >> 4] << hex[c & 15];
    }
    std::cout.put('\n');
}

void emit_parse_error(std::string_view message, std::size_t byte_limit) {
    // libstone exposes the position in the exception text. Its pre-parse
    // byte-limit check has no position; point to the first excess byte.
    constexpr std::string_view prefix = "S-expression at ";
    if (message.starts_with(prefix)) {
        message.remove_prefix(prefix.size());
        const auto separator = message.find(": ");
        if (separator != message.npos) {
            std::cout << "INNML/2\nE " << message.substr(0, separator) << ' '
                      << message.substr(separator + 2) << '\n';
            return;
        }
    }
    if (message == "S-expression byte limit exceeded") {
        std::cout << "INNML/2\nE " << byte_limit << ' ' << message << '\n';
        return;
    }
    throw std::logic_error("unrecognized libstone parse error: " + std::string(message));
}
}

int main() {
    try {
        const dsl::SExprLimits limits;
        std::string input(limits.max_bytes + 1, '\0');
        std::cin.read(input.data(), input.size());
        if (std::cin.bad())
            throw std::runtime_error("could not read InnML source");
        input.resize(std::cin.gcount());
        std::optional<dsl::live::LocatedSExpr> tree;
        try {
            dsl::live::SourceManager sources;
            const auto id = sources.add("input", input);
            dsl::live::NodeTable nodes;
            tree.emplace(dsl::live::parse_located_sexpr(
                sources, nodes, {0, input.size(), id}, limits));
        } catch (const std::invalid_argument& error) {
            emit_parse_error(error.what(), limits.max_bytes);
            return 1;
        }
        if (tree->span.begin != 0 || tree->span.end != input.size())
            throw std::logic_error("libstone root envelope does not cover the source");
        Boundaries boundaries{input, 0, {}};
        boundaries.locate(tree->value);
        boundaries.skip_trivia();
        if (boundaries.pos != input.size())
            throw std::logic_error("libstone tree does not cover the source");
        std::cout << "INNML/2\n";
        for (const auto& record : boundaries.records)
            emit(record);
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 2;
    }
}
