#ifndef ODA_EXPRESSION_RUNTIME_H
#define ODA_EXPRESSION_RUNTIME_H

#include <stdint.h>

extern uint64_t oda_online_program_state(unsigned site, unsigned input);
extern unsigned oda_online_program_length(unsigned site);
extern uint64_t oda_online_program_token(unsigned site, unsigned index);

static uint32_t oda_online_eval(unsigned site, uint32_t input, int *valid)
{
    uint32_t stack[64];
    unsigned depth = 0;
    unsigned length = oda_online_program_length(site);
    *valid = 0;
    if (length == 0 || length > 64)
        return 0;
    for (unsigned index = 0; index < length; ++index) {
        uint64_t token = oda_online_program_token(site, index);
        unsigned opcode = (unsigned)(token >> 32);
        uint32_t immediate = (uint32_t)token;
        if (opcode == 1 || opcode == 2) {
            if (depth == 64)
                return 0;
            stack[depth++] = opcode == 1 ? input : immediate;
        } else if (opcode == 11 || opcode == 12) {
            if (depth < 1)
                return 0;
            stack[depth - 1] = opcode == 11 ? ~stack[depth - 1] : -stack[depth - 1];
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
            default: return 0;
            }
        }
    }
    if (depth != 1)
        return 0;
    *valid = 1;
    return stack[0];
}

#endif
