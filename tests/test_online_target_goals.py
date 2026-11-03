"""Check caller predicates without equating wrapper and dependency returns."""

from pathlib import Path
import shutil
import tempfile
import unittest

from examples.online_summary.dynamic import discover


DEPENDENCY = '''static int helper(unsigned input) { return input & 1u; }
int dependency(unsigned input, unsigned *output)
{
    *output = (unsigned)helper(input);
    return helper(input);
}
'''
FORWARDER = '''int dependency(unsigned, unsigned *);
int wrapper(unsigned input)
{
    unsigned output = 0;
    return dependency(input, &output);
}
'''


@unittest.skipUnless(shutil.which('clang-13'), 'Clang 13 required')
class TargetGoalTests(unittest.TestCase):
    def candidate(self, target, wrapper=FORWARDER):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            text = wrapper + target
            (source / 'target.c').write_text(text)
            (source / 'dependency.c').write_text(DEPENDENCY)
            changed = [index + 1 for index, line in enumerate(text.splitlines()) if 'return 77;' in line]
            _, candidates = discover(source, ['target.c', 'dependency.c'], 'target.c::process',
                                     {'target.c': changed}, typed=True, compiled_c=True)
            return next(candidate for candidate in candidates if candidate['name'] == 'dependency')

    def test_combines_prior_early_returns_and_records_wrapper_bindings(self):
        candidate = self.candidate('''int process(unsigned input)
{
    if (input > 9) return 0;
    if (wrapper(input) == 0) return 0;
    return 77;
}
''')
        goal, = candidate['target_goals']
        self.assertEqual(goal['required_outcome'], 'false')
        self.assertEqual([(guard['condition'], guard['required_outcome'])
                          for guard in goal['path_conditions']],
                         [('input > 9', 'false'), ('wrapper(input) == 0', 'false')])
        self.assertEqual(goal['path_combination'], 'all_of')
        requirement, = goal['output_requirements']
        self.assertEqual(requirement['kind'], 'caller_return')
        self.assertEqual(requirement['expression'], 'wrapper(input)')
        self.assertEqual(requirement['required_operator'], '!=')
        self.assertEqual(requirement['value'], '0')
        context = candidate['caller_context']
        self.assertEqual(context['call_chains'], [['target.c::process', 'target.c::wrapper',
                                                  'dependency.c::dependency']])
        self.assertIn('return dependency', context['intermediate_sources']['target.c::wrapper'])
        call = next(site for site in context['call_sites'] if site['callee'] == 'dependency.c::dependency')
        self.assertEqual(call['arguments'][1], {'formal': 'output', 'actual': '&output'})

    def test_return_remapping_is_not_rewritten_as_dependency_failure(self):
        wrapper = '''int dependency(unsigned, unsigned *);
int wrapper(unsigned input)
{
    unsigned output = 0;
    int status = dependency(input, &output);
    if (status == 0 && output == 1) return -1;
    return 0;
}
'''
        candidate = self.candidate('''int process(unsigned input)
{
    if (wrapper(input) == 0) return 0;
    return 77;
}
''', wrapper)
        requirement, = candidate['target_goals'][0]['output_requirements']
        self.assertEqual(requirement['expression'], 'wrapper(input)')
        self.assertEqual(requirement['kind'], 'caller_return')
        self.assertIn('status == 0 && output == 1',
                      candidate['caller_context']['intermediate_sources']['target.c::wrapper'])
        self.assertEqual(candidate['caller_context']['relation'], 'call_reachability_not_return_equivalence')

    def test_partially_returning_branch_does_not_force_opposite_condition(self):
        candidate = self.candidate('''int process(unsigned input)
{
    if (wrapper(input) == 0) {
        if (input < 2) return 0;
    }
    return 77;
}
''')
        self.assertEqual(candidate['target_goals'], [])

    def test_returning_else_requires_true_branch(self):
        candidate = self.candidate('''int process(unsigned input)
{
    if (wrapper(input) != 1) { input += 1; }
    else return 0;
    return 77;
}
''')
        goal, = candidate['target_goals']
        self.assertEqual(goal['required_outcome'], 'true')
        self.assertEqual(goal['output_requirements'][0]['required_operator'], '!=')

    def test_goto_bypass_does_not_acquire_early_return_guard(self):
        candidate = self.candidate('''int process(unsigned input)
{
    if (input) goto changed;
    if (wrapper(input) == 0) return 0;
changed:
    return 77;
}
''')
        self.assertEqual(candidate['target_goals'], [])

    def test_loop_jump_before_return_does_not_force_opposite_condition(self):
        for jump in ('break', 'continue'):
            with self.subTest(jump=jump):
                candidate = self.candidate('''int process(unsigned input)
{
    while (input--) {
        if (wrapper(input) == 0) { JUMP; return 0; }
        return 77;
    }
    return 0;
}
'''.replace('JUMP', jump))
                self.assertEqual(candidate['target_goals'], [])

    def test_false_disjunction_keeps_both_complementary_requirements(self):
        candidate = self.candidate('''int process(unsigned input)
{
    if (0 == wrapper(input) || 2 > wrapper(input)) return 0;
    return 77;
}
''')
        goal, = candidate['target_goals']
        self.assertEqual([(item['required_operator'], item['value'])
                          for item in goal['output_requirements']], [('!=', '0'), ('>=', '2')])

    def test_false_conjunction_does_not_require_both_operands_false(self):
        candidate = self.candidate('''int process(unsigned input)
{
    if (wrapper(input) == 0 && input < 2) return 0;
    return 77;
}
''')
        goal, = candidate['target_goals']
        self.assertEqual(goal['required_outcome'], 'false')
        self.assertEqual(goal['output_requirements'], [])
        self.assertEqual(goal['path_conditions'][0]['condition'], 'wrapper(input) == 0 && input < 2')


if __name__ == '__main__':
    unittest.main()
