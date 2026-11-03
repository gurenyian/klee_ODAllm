#ifndef ODA_STUB_RUNTIME_H
#define ODA_STUB_RUNTIME_H

#include <stdint.h>

extern int oda_online_stub_state(unsigned site, unsigned input);
extern unsigned oda_online_stub_length(unsigned site);
extern uint64_t oda_online_stub_token(unsigned site, unsigned index);

static int oda_online_stub_eval(unsigned site, uint32_t input, uint32_t *output, int *valid)
{
    uint32_t stack[128];
    unsigned depth = 0;
    unsigned length = oda_online_stub_length(site);
    uint32_t local_output = *output;
    int dirty = 0;
    *valid = 0;
    if (!length || length > 128)
        return 0;
    for (unsigned pc = 0; pc < length; ++pc) {
        uint64_t token = oda_online_stub_token(site, pc);
        unsigned opcode = (unsigned)(token >> 32);
        uint32_t immediate = (uint32_t)token;
        if (opcode == 1 || opcode == 2 || opcode == 25) {
            if (depth == 128)
                return 0;
            stack[depth++] = opcode == 1 ? input : opcode == 2 ? immediate : local_output;
        } else if (opcode == 11 || opcode == 12 || opcode == 19) {
            if (!depth)
                return 0;
            stack[depth - 1] = opcode == 11 ? ~stack[depth - 1] :
                               opcode == 12 ? -stack[depth - 1] : !stack[depth - 1];
        } else if (opcode == 20 || opcode == 21 || opcode == 22) {
            if (!depth)
                return 0;
            uint32_t value = stack[--depth];
            if (opcode == 20)
                local_output = value, dirty = 1;
            else if (opcode == 21) {
                if (dirty)
                    *output = local_output;
                *valid = 1;
                return (int)value;
            } else if (!value) {
                if (immediate <= pc || immediate >= length)
                    return 0;
                pc = immediate - 1;
            }
        } else if (opcode == 23) {
            if (immediate <= pc || immediate >= length)
                return 0;
            pc = immediate - 1;
        } else {
            if (depth < 2)
                return 0;
            uint32_t right = stack[--depth];
            uint32_t left = stack[depth - 1];
            switch (opcode) {
            case 3: stack[depth - 1] = left + right; break;
            case 4: stack[depth - 1] = left - right; break;
            case 5: stack[depth - 1] = left * right; break;
            case 6: stack[depth - 1] = left & right; break;
            case 7: stack[depth - 1] = left | right; break;
            case 8: stack[depth - 1] = left ^ right; break;
            case 9: stack[depth - 1] = left << (right & 31u); break;
            case 10: stack[depth - 1] = left >> (right & 31u); break;
            case 13: stack[depth - 1] = left == right; break;
            case 14: stack[depth - 1] = left != right; break;
            case 15: stack[depth - 1] = left < right; break;
            case 16: stack[depth - 1] = left <= right; break;
            case 17: stack[depth - 1] = left > right; break;
            case 18: stack[depth - 1] = left >= right; break;
            default: return 0;
            }
        }
    }
    return 0;
}

#endif
