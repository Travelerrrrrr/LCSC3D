import unittest


class ReverseCheckTests(unittest.TestCase):
    def test_intentional_failure_for_ci_reverse_check(self):
        self.fail('Intentional failure: CI reverse check for aggregate test-and-build job; never merge')
