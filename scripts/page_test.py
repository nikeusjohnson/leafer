import unittest
from page_content import fingerprint


class FingerprintTests(unittest.TestCase):
    def test_only_meaningful_changes(self):
        body = '<p>Checked 15 December 2026 at 09:01</p><div>£120</div><script>1</script>'
        update = body.replace('15 December', '16 December').replace('09:01','10:21').replace('1</script','2</script')
        self.assertEqual(fingerprint(body), fingerprint(update))
        self.assertNotEqual(fingerprint(body), fingerprint(update.replace('120', '121')))
        self.assertNotEqual(fingerprint(body), fingerprint(body+'<button data-code="new">Save</button>'))

    def test_exclusions(self):
        self.assertIsNone(fingerprint('<meta name="robots" content="noindex,follow">Hidden'))
        with self.assertRaises(ValueError):
            fingerprint('<title>Vercel Security Checkpoint</title>')

if __name__ == '__main__':
    unittest.main()
