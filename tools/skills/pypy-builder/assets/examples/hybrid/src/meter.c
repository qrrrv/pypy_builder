static unsigned char buf[16384];
unsigned char *pypy_buffer(void) { return buf; }
int pypy_capacity(void) { return sizeof buf; }
int count_digits(int size) {
    if (size < 0 || size > (int)sizeof buf) return -1;
    int count = 0;
    for (int i = 0; i < size; ++i)
        if (buf[i] >= '0' && buf[i] <= '9') ++count;
    return count;
}
