import tempfile
import unittest
from pathlib import Path
from invoice_pdf_index import InvoiceIndex, version_key

class InvoiceIndexTest(unittest.TestCase):
    def test_persistence_and_version_isolation(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / "index.db")
            item = {"id": "a", "eTag": "v1", "name": "FAC.pdf"}
            key = version_key("owner", "root", item, "P26-001")
            index = InvoiceIndex(path)
            self.assertEqual(index.get(key), (False, None))
            index.put(key, 1234.56)
            self.assertEqual(InvoiceIndex(path).get(key), (True, 1234.56))
            for changed in (
                version_key("owner", "root", dict(item, eTag="v2"), "P26-001"),
                version_key("owner", "root", dict(item, id="b"), "P26-001"),
                version_key("owner", "root", dict(item, name="other.pdf"), "P26-001"),
                version_key("owner", "root", item, "P26-002"),
                version_key("owner", "other", item, "P26-001"),
            ):
                self.assertEqual(index.get(changed), (False, None))
            index.put(key, None)
            self.assertEqual(index.get(key), (True, None))

    def test_missing_version_bypasses_cache(self):
        self.assertIsNone(version_key("o", "r", {"id": "a"}, "p"))
        with tempfile.TemporaryDirectory() as d:
            index = InvoiceIndex(str(Path(d) / "index.db"))
            index.put(None, 500)
            self.assertEqual(index.get(None), (False, None))

if __name__ == "__main__":
    unittest.main()
