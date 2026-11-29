import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import unittest
from itertools import product, permutations
from playoff_scenarios import build_scenarios, compress, status, win_loss_conditions

class ScenarioTests(unittest.TestCase):
    def test_compression_preserves_exact_truth_set(self):
        truth = {(a,b,c) for a,b,c in product(range(3), repeat=3) if a == 0 or (b != 2 and c == 1)}
        expanded = set()
        for masks in compress(truth, 3):
            expanded.update(product(*[[v for v in range(3) if mask & (1 << v)] for mask in masks]))
        self.assertEqual(expanded, truth)

    def test_hidden_ties_preserve_guarantees(self):
        truth = {(a,b,c) for a,b,c in product(range(3), repeat=3) if a == 0 or (b != 2 and c == 1)}
        displayed = win_loss_conditions(compress(truth, 3))
        expanded = set()
        for masks in displayed:
            self.assertTrue(all(mask in (1,4,7) for mask in masks))
            expanded.update(product(*[[v for v in range(3) if mask & (1 << v)] for mask in masks]))
        self.assertTrue(expanded <= truth)
        self.assertEqual({row for row in expanded if 1 not in row}, {row for row in truth if 1 not in row})
        self.assertEqual(win_loss_conditions([[2,7]]), [])

    def test_weekly_paths_and_empty_states(self):
        records = {name: dict(wins=wins, ties=0, games=9) for name,wins in zip('ABCD',[5,5,4,4])}
        result = build_scenarios(records, [['A','C'],['B','D']],10,9,10,2)
        a = next(row for row in result['teams'] if row['team']=='A' and row['kind']=='clinch')
        self.assertTrue(any(mask[0]&1 for mask in a['conditions']))
        self.assertTrue(any(row['kind']=='eliminate' for row in result['teams']))
        self.assertIn('unavailable',build_scenarios(records,[],10,9,10,2)['note'])
        self.assertIn('complete',build_scenarios(records,[],11,10,10,2)['note'])

    def test_guarantees_hold_for_all_future_outcomes_and_tiebreak_orders(self):
        # Compare conservative bounds with actual seeds for every future result
        # and every possible order among tied teams, with and without divisions.
        for divisions in (None,dict(A=0,B=0,C=1,D=1)):
            for values in product(range(3),repeat=4):
                points=dict(zip('ABCD',values)); proven=status(points,1,2,divisions)
                for gains in product((0,.5,1),repeat=2):
                    final=dict(points)
                    for (a,b),gain in zip([('A','C'),('B','D')],gains):final[a]+=gain;final[b]+=1-gain
                    for order in permutations('ABCD'):
                        ranked=sorted(order,key=lambda t:-final[t])
                        if divisions:
                            winners=[next(t for t in ranked if divisions[t]==d) for d in (0,1)]
                            qualified=set(winners)
                        else:qualified=set(ranked[:2])
                        for team,kind in proven.items():
                            if kind=='clinch':self.assertIn(team,qualified)
                            if kind=='eliminate':self.assertNotIn(team,qualified)

if __name__=='__main__':unittest.main()
