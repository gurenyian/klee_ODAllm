#include <assert.h>

int dependency(int *out, int value) {
  assert(value >= 1);
  assert(value <= 3);
  *out += value;
  return 0;
}
