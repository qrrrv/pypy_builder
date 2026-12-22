static char buffer[1024];

template <unsigned N> int emit(const char (&value)[N]) {
    static_assert(N <= sizeof(buffer));
    for (unsigned i = 0; i + 1 < N; ++i) buffer[i] = value[i];
    return N - 1;
}

extern "C" {
    char *pypy_buffer() { return buffer; }
    int pypy_capacity() { return sizeof buffer; }
    int menu() {
        return emit(R"({"text":"Фонарь","buttons":[{"text":"Совет","command":"lanternhint"},{"text":"Зажечь","command":"lanternvisit"}]})");
    }
    int hint() { return emit(R"({"op":"asset.text","args":["hint"]})"); }
    int visit() { return emit(R"({"op":"storage.increment","args":["visits"]})"); }
}
