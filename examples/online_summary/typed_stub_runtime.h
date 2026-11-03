#ifndef ODA_TYPED_STUB_RUNTIME_H
#define ODA_TYPED_STUB_RUNTIME_H

#include <stddef.h>
#include <stdint.h>

extern int oda_online_stub_state(unsigned site, unsigned input);
extern unsigned oda_online_typed_stub_state(unsigned site, const char *input,
                                            size_t input_length, int base);
extern unsigned oda_online_scalar_stub_state(unsigned site, unsigned input);
extern int oda_online_compiled_stub(unsigned slot, int64_t *result, const char *input,
                                    size_t input_length, const char **endptr, int base,
                                    int *valid);
extern int oda_online_compiled_scalar_stub(unsigned slot, unsigned input,
                                           unsigned *output, int *valid);
extern unsigned oda_online_stub_length(unsigned site);
extern uint64_t oda_online_stub_token(unsigned site, unsigned index);
extern void oda_online_stub_used(unsigned site);

static int oda_online_typed_stub_eval(unsigned site, int64_t *result, const char *input,
                                      size_t input_length, const char **endptr, int base, int *valid)
{
    uint64_t stack[128], locals[32] = {0};
    unsigned initialized[32] = {0}, depth = 0;
    unsigned length = oda_online_stub_length(site);
    uint64_t result_value = 0, end_offset = 0;
    int write_result = 0, write_endptr = 0;
    *valid = 0;
    if (!result || !input || !length || length > 512)
        return 0;
    for (unsigned pc = 0, steps = 0; pc < length && steps < 4096; ++pc, ++steps) {
        uint64_t instruction = oda_online_stub_token(site, pc);
        unsigned opcode = (unsigned)(instruction >> 32);
        uint32_t immediate = (uint32_t)instruction;
        if (opcode == 1 || opcode == 2 || opcode == 3 || opcode == 4 || opcode == 5) {
            if (depth == 128)
                return 0;
            if (opcode == 1) {
                stack[depth++] = input_length;
            } else if (opcode == 2) {
                if (++pc >= length)
                    return 0;
                stack[depth++] = oda_online_stub_token(site, pc);
            } else if (opcode == 3) {
                if (immediate >= 32 || !initialized[immediate])
                    return 0;
                stack[depth++] = locals[immediate];
            } else if (opcode == 4) {
                stack[depth++] = (uint64_t)(uint32_t)base;
            } else {
                stack[depth++] = endptr != NULL;
            }
        } else if (opcode == 6 || opcode == 7 || opcode == 8 || opcode == 9 ||
                   opcode == 10 || opcode == 11) {
            if (!depth)
                return 0;
            uint64_t value = stack[--depth];
            if (opcode == 6) {
                if (immediate >= 32)
                    return 0;
                locals[immediate] = value;
                initialized[immediate] = 1;
            } else if (opcode == 7) {
                if (value >= input_length || depth == 128)
                    return 0;
                stack[depth++] = (unsigned char)input[value];
            } else if (opcode == 8) {
                result_value = value;
                write_result = 1;
            } else if (opcode == 9) {
                if (value > input_length || !endptr)
                    return 0;
                end_offset = value;
                write_endptr = 1;
            } else if (opcode == 10) {
                if (write_result)
                    *result = (int64_t)result_value;
                if (write_endptr)
                    *endptr = input + end_offset;
                *valid = 1;
                return (int)value;
            } else {
                if (!value) {
                    if (immediate <= pc || immediate >= length)
                        return 0;
                    pc = immediate - 1;
                }
            }
        } else if (opcode == 12) {
            if (immediate >= length)
                return 0;
            pc = immediate - 1;
        } else if (opcode == 13 || opcode == 14 || opcode == 15) {
            if (!depth)
                return 0;
            stack[depth - 1] = opcode == 13 ? !stack[depth - 1] :
                               opcode == 14 ? -stack[depth - 1] : ~stack[depth - 1];
        } else {
            if (depth < 2)
                return 0;
            uint64_t right = stack[--depth];
            uint64_t left = stack[depth - 1];
            switch (opcode) {
            case 20: stack[depth - 1] = left + right; break;
            case 21: stack[depth - 1] = left - right; break;
            case 22: stack[depth - 1] = left * right; break;
            case 23: if (!right) return 0; stack[depth - 1] = left / right; break;
            case 24: if (!right) return 0; stack[depth - 1] = left % right; break;
            case 25: stack[depth - 1] = left == right; break;
            case 26: stack[depth - 1] = left != right; break;
            case 27: stack[depth - 1] = left < right; break;
            case 28: stack[depth - 1] = left <= right; break;
            case 29: stack[depth - 1] = left > right; break;
            case 30: stack[depth - 1] = left >= right; break;
            default: return 0;
            }
        }
    }
    return 0;
}

#endif
