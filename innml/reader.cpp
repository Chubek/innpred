// Map libstone's bounded S-expression tree to a line-based wire format.
#include <iostream>
#include <LibDSL.hpp>

static void emit(const dsl::SExpr& node) {
    if (node.is_atom) {
        constexpr char hex[] = "0123456789abcdef";
        std::cout.put(node.quoted ? 'Q' : 'A');
        for (unsigned char c : node.text)
            std::cout << hex[c >> 4] << hex[c & 15];
        std::cout.put('\n');
    } else {
        std::cout << "(\n";
        for (const auto& child : node.items) emit(child);
        std::cout << ")\n";
    }
}

int main() {
    try {
        dsl::SExprLimits limits;
        std::string input(limits.max_bytes + 1, '\0');
        std::cin.read(input.data(), input.size());
        input.resize(std::cin.gcount());
        emit(dsl::parse_bounded_sexpr(input, limits));
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
