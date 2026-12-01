"""Check caller predicates without equating wrapper and dependency returns."""

from pathlib import Path
import shutil
import tempfile
import unittest

from examples.online_summary.dynamic import discover
from examples.online_summary.direct_link import caller_output_obligations
from examples.online_summary.target_goals import backward_predicate_context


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
    def test_changed_predicate_inside_loop_and_switch_is_not_skipped(self):
        for header in ('for (unsigned i=0; i<2; ++i)', 'while (input)', 'do'):
            tail=' while (input);' if header=='do' else ''
            candidate=self.candidate('''int process(unsigned input)
{
    '''+header+''' {
        switch (input & 3u) {
        case 0:
        case 1: {
            if (wrapper(input) == 1) return 77;
            break;
        }
        default: break;
        }
    }'''+tail+'''
    return 0;
}
''',direct_link=True,changed_marker='if (wrapper(input)')
            self.assertTrue(any(g['condition']=='wrapper(input) == 1'
                                for g in candidate['target_goals']),header)

    def candidate(self, target, wrapper=FORWARDER, dependency=DEPENDENCY,
                  direct_link=False, changed_marker='return 77;'):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            text = wrapper + target
            (source / 'target.c').write_text(text)
            (source / 'dependency.c').write_text(dependency)
            changed = [index + 1 for index, line in enumerate(text.splitlines())
                       if changed_marker in line]
            _, candidates = discover(source, ['target.c', 'dependency.c'], 'target.c::process',
                                     {'target.c': changed}, typed=True, compiled_c=True,
                                     direct_link=direct_link)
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
        backward = backward_predicate_context(candidate)
        self.assertEqual(backward['goals'][0]['output_requirements'][0]['kind'], 'caller_return')
        self.assertEqual(backward['goals'][0]['inverse_status'], 'source_guided_not_proven')
        self.assertEqual(backward['goals'][0]['call_routes'][0]['chain'],
                         ['target.c::process', 'target.c::wrapper',
                          'dependency.c::dependency'])
        self.assertEqual([item['condition'] for item in
                          backward['intermediate_branch_predicates']['target.c::wrapper']],
                         ['status == 0 && output == 1'])

    def test_direct_output_predicate_traces_to_formals_and_dependency_branch(self):
        dependency = '''static unsigned helper(unsigned input) { return input; }
int dependency(unsigned input, unsigned *output)
{
    if (helper(input) > 3) { *output = input - 1; return 1; }
    *output = 0;
    return 0;
}
'''
        candidate = self.candidate('''int process(unsigned input)
{
    unsigned out = 0;
    if (dependency(input, &out) == 1 && out == 4) {
        return 77;
    }
    return 0;
}
''', wrapper='int dependency(unsigned, unsigned *);\n', dependency=dependency)
        backward = backward_predicate_context(candidate)
        goal, = backward['goals']
        self.assertEqual(goal['required_outcome'], 'true')
        self.assertEqual([(item['kind'], item['required_operator'], item['value'])
                          for item in goal['output_requirements']],
                         [('return', '==', '1'), ('parameter_write', '==', '4')])
        self.assertEqual([item['name'] for item in goal['input_formals']], ['input', 'output'])
        self.assertEqual(goal['call_routes'][0]['steps'][0]['call_sites'][0]['arguments'],
                         [{'formal': 'input', 'actual': 'input'},
                          {'formal': 'output', 'actual': '&out'}])
        self.assertEqual(backward['candidate_branch_predicates'],
                         [dict(condition='helper(input) > 3', line=4, formal_inputs=['input'])])

    def test_changed_predicate_has_separate_true_and_false_output_cases(self):
        candidate = self.candidate('''int process(unsigned input)
{
    unsigned out = 0;
    if (dependency(input, &out) == 1 && out == 4) return 77;
    return 0;
}
''', wrapper='int dependency(unsigned, unsigned *);\n', direct_link=True,
            changed_marker='if (dependency')
        goal = next(row for row in candidate['target_goals']
                    if row['required_outcome'] == 'either')
        self.assertEqual(goal['required_outcome'], 'either')
        cases = {row['required_outcome']: row['alternatives']
                 for row in goal['predicate_outcome_cases']}
        self.assertEqual(len(cases['true']), 1)
        self.assertEqual({(item['kind'], item['required_operator'], item['value'])
                          for item in cases['true'][0]['output_requirements']},
                         {('return', '==', '1'), ('parameter_write', '==', '4')})
        self.assertEqual(len(cases['false']), 2)
        self.assertEqual(cases['false'][0]['output_requirements'][0]['required_operator'], '!=')
        self.assertEqual(cases['false'][1]['output_requirements'][0]['required_operator'], '==')
        self.assertEqual(backward_predicate_context(candidate)['goals'][0]['inverse_status'],
                         'source_guided_not_proven')

    def test_changed_or_predicate_keeps_alternative_call_paths(self):
        candidate = self.candidate('''int process(unsigned input)
{
    unsigned out = 0;
    if (dependency(input, &out) == 1 || out == 4) return 77;
    return 0;
}
''', wrapper='int dependency(unsigned, unsigned *);\n', direct_link=True,
            changed_marker='if (dependency')
        goal = next(row for row in candidate['target_goals']
                    if row['required_outcome'] == 'either')
        cases = {row['required_outcome']: row['alternatives']
                 for row in goal['predicate_outcome_cases']}
        self.assertEqual(len(cases['true']), 2)
        self.assertEqual(len(cases['false']), 1)
        self.assertEqual([(item['kind'], item['required_operator'])
                          for item in cases['false'][0]['output_requirements']],
                         [('return', '!='), ('parameter_write', '!=')])

    def test_candidate_switch_lists_source_case_classes(self):
        dependency = '''int dependency(unsigned input, unsigned *output)
{
    switch (input) {
    case 1: *output = 4; return 1;
    case 2: *output = 5; return 1;
    default: *output = 0; return 0;
    }
}
'''
        candidate = self.candidate('''int process(unsigned input)
{
    unsigned out = 0;
    if (dependency(input, &out) == 1) return 77;
    return 0;
}
''', wrapper='int dependency(unsigned, unsigned *);\n', dependency=dependency,
            direct_link=True, changed_marker='if (dependency')
        switch = next(row for row in candidate['candidate_predicates']
                      if row['condition'] == 'input')
        self.assertEqual(switch['formal_inputs'], ['input'])
        self.assertEqual(switch['case_values'], ['1', '2'])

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

    def test_forward_exit_and_pointer_output_bind_reaching_target(self):
        dependency = '''static int helper(const char *line) { return line[0] == 0; }
int dependency(const char **value, const char *line)
{
    *value = 0;
    if (helper(line)) return -1;
    *value = line + 1;
    return 0;
}
'''
        candidate = self.candidate('''int process(const char *line)
{
    const char *value_start = NULL;
    int error;
    if ((error = dependency(&value_start, line)) < 0) goto out;
    if (value_start != NULL) {
        if (value_start[0] == 'x') return 77;
    }
out:
    return 0;
}
''', wrapper='#include <stddef.h>\nint dependency(const char **, const char *);\n',
                                   dependency=dependency, direct_link=True)
        goals = candidate['target_goals']
        self.assertTrue(goals)
        requirements = {(item['kind'], item['required_operator'], item['value'])
                        for goal in goals for item in goal.get('output_requirements', [])}
        self.assertIn(('return', '>=', '0'), requirements)
        self.assertIn(('parameter_write', '!=', '0'), requirements)
        self.assertTrue(any(item['reason'] == 'avoid_forward_goto'
                            for goal in goals for item in goal.get('path_conditions', [])))

    def test_struct_member_and_boolean_output_requirements(self):
        dependency = '''typedef struct State { int ready; int other; } State;
void dependency(State *state, unsigned input) { state->ready = input != 0; }
'''
        candidate = self.candidate('''int process(unsigned input)
{
    State state = {0, 0};
    dependency(&state, input);
    if (!state.ready) return 0;
    return 77;
}
''', wrapper='typedef struct State { int ready; int other; } State;\nvoid dependency(State *, unsigned);\n',
                                   dependency=dependency, direct_link=True)
        goal = next(g for g in candidate['target_goals'] if g['required_outcome'] == 'false')
        requirement, = goal['output_requirements']
        self.assertEqual((requirement['kind'], requirement['expression'],
                          requirement['required_operator'], requirement['value']),
                         ('parameter_write', 'state.ready', '!=', '0'))
        contract = caller_output_obligations(candidate)
        self.assertEqual({row['channel'] for row in contract['required_outputs']}, {'state'})
        self.assertEqual(contract['unresolved'], [])

    def test_pointer_content_compared_with_caller_value(self):
        dependency = '''void dependency(unsigned *output, unsigned input) { *output = input + 1; }
'''
        candidate = self.candidate('''int process(unsigned input)
{
    unsigned output = 0;
    unsigned *p = &output;
    dependency(p, input);
    if (*p != input) return 0;
    return 77;
}
''', wrapper='void dependency(unsigned *, unsigned);\n', dependency=dependency,
                                   direct_link=True)
        goal = next(g for g in candidate['target_goals'] if g['required_outcome'] == 'false')
        requirement, = goal['output_requirements']
        self.assertEqual((requirement['expression'], requirement['required_operator'],
                          requirement['value']), ('*p', '==', 'input'))

    def test_pointer_value_is_not_treated_as_pointee_output(self):
        candidate = self.candidate('''int process(unsigned input)
{
    unsigned output = 0;
    unsigned *p = &output;
    dependency(p, input);
    if (!p) return 0;
    return 77;
}
''', wrapper='void dependency(unsigned *, unsigned);\n',
                                   dependency='void dependency(unsigned *p, unsigned input) { *p = input; }\n',
                                   direct_link=True)
        self.assertEqual(candidate['target_goals'], [])

    def test_changed_if_inside_switch_keeps_case_and_dependency_conditions(self):
        candidate = self.candidate('''int process(unsigned input)
{
    switch (input) {
    case 1: {
        if (wrapper(input) == 0) return 77;
        break;
    }
    case 2: break;
    default: break;
    }
    return 0;
}
''')
        goal = next(goal for goal in candidate['target_goals']
                    if goal['condition'] == 'wrapper(input) == 0')
        self.assertEqual([item['condition'] for item in goal['path_conditions']],
                         ['input == 1'])
        self.assertEqual(goal['path_conditions'][0]['reason'], 'switch_case')
        self.assertIn('switch (input)', candidate['target_source'])
        self.assertIn('return 77;', candidate['target_predicate'])

    def test_changed_case_selected_by_dependency_return(self):
        candidate = self.candidate('''int process(unsigned input)
{
    switch (wrapper(input)) {
    case 1: return 77;
    default: return 0;
    }
}
''')
        goal = next(goal for goal in candidate['target_goals']
                    if goal['output_requirements'] and
                    goal['output_requirements'][0]['required_operator'] == '==')
        self.assertEqual(goal['path_conditions'][0]['condition'], 'wrapper(input) == 1')
        self.assertEqual(goal['output_requirements'][0]['required_operator'], '==')
        self.assertEqual(goal['output_requirements'][0]['value'], '1')
        path_case, = goal['path_predicate_cases']
        self.assertEqual(path_case['condition'], 'wrapper(input) == 1')
        self.assertEqual(path_case['alternatives'][0]['output_requirements'][0]['value'], '1')

    def test_changed_switch_selector_is_a_target_goal(self):
        candidate = self.candidate('''int process(unsigned input)
{
    switch (wrapper(input)) {
    case 1: return 77;
    default: return 0;
    }
}
''', changed_marker='switch (wrapper')
        self.assertTrue(any(goal['condition'] == 'wrapper(input)' and
                            goal['required_outcome'] == 'either'
                            for goal in candidate['target_goals']))

    def test_switch_fallthrough_does_not_claim_only_later_case(self):
        candidate = self.candidate('''int process(unsigned input)
{
    switch (input) {
    case 1: wrapper(input);
    case 2: if (wrapper(input) == 0) return 77;
    default: break;
    }
    return 0;
}
''')
        self.assertTrue(candidate['target_goals'])
        self.assertFalse(any(item['reason'] == 'switch_case'
                             for goal in candidate['target_goals']
                             for item in goal['path_conditions']))


if __name__ == '__main__':
    unittest.main()
