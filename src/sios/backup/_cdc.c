#include <stdint.h>
#include <stddef.h>
size_t sios_cdc_cuts(const uint8_t *data, size_t n, const uint64_t *table,
                     uint64_t mask, size_t min_sz, size_t max_sz,
                     size_t *cuts, size_t cap) {
    size_t start = 0, count = 0;
    if (n == 0) {
        if (cap) cuts[count] = 0;
        return 1;
    }
    if (n <= min_sz) {
        if (cap) cuts[count] = n;
        return 1;
    }
    while (start < n) {
        size_t rem = n - start;
        if (rem <= min_sz) {
            if (count < cap) cuts[count] = n;
            count++;
            break;
        }
        size_t end_limit = start + max_sz;
        if (end_limit > n) end_limit = n;
        uint64_t fp = 0;
        size_t cut = end_limit;
        size_t pos = start + min_sz;
        while (pos < end_limit) {
            fp = (fp << 1) + table[data[pos]];
            if ((fp & mask) == 0) { cut = pos + 1; break; }
            pos++;
        }
        if (count < cap) cuts[count] = cut;
        count++;
        start = cut;
    }
    return count;
}
