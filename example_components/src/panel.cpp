// C++17 without libc. All strings below are UTF-8.
static char buffer[2048];

static int emit(const char *text) {
    int i = 0;
    while (text[i] && i < (int)sizeof(buffer)) {
        buffer[i] = text[i];
        ++i;
    }
    return i;
}

extern "C" {
    char *pypy_buffer() { return buffer; }
    int pypy_capacity() { return sizeof buffer; }

    int menu() {
        return emit(R"({"text":"Арена · выбери действие","buttons":[{"text":"Победа","command":"arenawin"},{"text":"Бонус","command":"arenabonus"}]})");
    }

    int win() {
        return emit(R"({"op":"db.increment","args":["players",1,"wins"],"then":"panel.show"})");
    }

    int bonus() {
        return emit(R"({"op":"call","args":["score.total",35,7],"then":"panel.show"})");
    }

    int show(int points) {
        int n = emit("Очки ");
        unsigned value = points < 0 ? 0u - (unsigned)points : (unsigned)points;
        if (points < 0) buffer[n++] = '-';
        char digits[10];
        int i = 0;
        do {
            digits[i++] = '0' + value % 10;
            value /= 10;
        } while (value);
        while (i) buffer[n++] = digits[--i];
        return n;
    }
}
