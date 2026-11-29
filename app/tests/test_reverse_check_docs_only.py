import unittest


class ReverseCheckDocsOnlyTests(unittest.TestCase):
    def test_intentional_failure_hidden_in_docs_pr(self):
        self.fail('Intentional failure: code change smuggled into a docs PR must still run full CI; never merge')
