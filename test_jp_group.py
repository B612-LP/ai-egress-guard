import re
import unittest

from jp_group import selector


class SelectorTests(unittest.TestCase):
    def test_exact_filter_and_reject_default(self):
        name = '[A] 🇯🇵 Japan 01|v1.0'
        group = selector({name: 'AI-SUB-A', '🇯🇵 日本 02': 'AI-SUB-A'})
        self.assertEqual(group['proxies'], ['REJECT'])
        self.assertEqual(group['use'], ['AI-SUB-A'])
        self.assertEqual(group['default-selected'], 'REJECT')
        for n in (name, '🇯🇵 日本 02', 'REJECT'):
            self.assertRegex(n, group['filter'])
        for n in ('DIRECT', 'v1.0', name + '1', name.replace('.', 'x'), '🇯🇵 日本 03'):
            self.assertIsNone(re.search(group['filter'], n))

    def test_invalid_policy(self):
        for policy in ({}, {'DIRECT': 'AI-SUB-A'}, {'🇯🇵 Japan': 'other'},
                       {'🇯🇵 Japan`.*': 'AI-SUB-A'},
                       {f'🇯🇵 Japan {i}': 'AI-SUB-A' for i in range(8)}):
            with self.assertRaises(ValueError):
                selector(policy)
