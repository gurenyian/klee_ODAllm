#include <klee/klee.h>
#include <assert.h>

int dependency(int value) { return value + 1; }

int main(void) {
  int value;
  klee_make_symbolic(&value, sizeof(value), "value");
  klee_print_expr("ODA_PREFIX", value);
  int result = dependency(value);
  klee_print_expr("ODA_RESULT", result);
  if (result == 5)
    klee_assert(0);
  return 0;
}
