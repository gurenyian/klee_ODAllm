#include <klee/klee.h>
#include <assert.h>

int dependency(int *out, int value) {
  *out = 99; /* Deliberately wrong body; must not contaminate the checkpoint. */
  return 0;
}

int main(void) {
  int value;
  int out = 7;
  int *alias = &out;
  klee_make_symbolic(&value, sizeof(value), "value");
  klee_assume(value >= 1);
  klee_assume(value <= 3);
  klee_print_expr("ODA_PREFIX", value);
  dependency(&out, value);
  klee_assert(*alias == value + 7);
  return 0;
}
