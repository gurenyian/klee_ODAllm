import unittest

from coverage_counts import count_coverage


class CoverageTest(unittest.TestCase):
    def test_line_counts_and_branch_outcomes(self):
        listing = '  1|   |#include <stdio.h>\n  2|  1|int f(int x) {\n  3|  1| if (x)\n  4|  0|  return 1;\n  5|  1| return 0;\n'
        branches = [[3, 6, 3, 7, 0, 1, 0, 0, 4],
                    [5, 2, 6, 9, 1, 1, 0, 0, 4]]
        coverage = count_coverage(listing, branches, {3, 4, 6})
        self.assertEqual(coverage['changed_lines'], (1, 2))
        self.assertEqual(coverage['module_lines'], (3, 4))
        self.assertEqual(coverage['changed_branches'], (3, 4))
        self.assertEqual(count_coverage(listing, branches, {4})['changed_branches'], (0, 0))

    def test_half_open_region_and_abbreviated_line_counts(self):
        listing = '  8| 1.2k| f(x);\n  9|    0| return 0;\n'
        branches = [[8, 4, 9, 1, 2, 0, 0, 0, 4]]
        self.assertEqual(count_coverage(listing, branches, {9}), {
            'changed_lines': (0, 1), 'module_lines': (1, 2), 'changed_branches': (0, 0),
        })
