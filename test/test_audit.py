"""The audit reads claims out of the artefact rather than out of our copy of them."""
import hashlib
import unittest

from xiv_publish import audit


class ConceptDoiTest(unittest.TestCase):
    def test_no_bytes_is_no_answer(self):
        self.assertIsNone(audit.concept_doi_in_pdf(None))

    def test_garbage_is_no_answer(self):
        self.assertIsNone(audit.concept_doi_in_pdf(b"not a pdf at all"))

    @unittest.skipUnless(audit.shutil.which("pdftotext"), "pdftotext is not installed")
    def test_it_reads_the_doi_out_of_a_real_pdf(self):
        # The example paper rendered with a concept DOI, as a deposit would carry it.
        pdf = self._rendered_pdf()
        if pdf is None:
            self.skipTest("gen-pdf is not available to render the example")
        self.assertEqual(audit.concept_doi_in_pdf(pdf), "10.5281/zenodo.24466632")

    @staticmethod
    def _rendered_pdf():
        import shutil
        import subprocess
        import tempfile
        from pathlib import Path

        gen_pdf = shutil.which("gen-pdf")
        if gen_pdf is None:
            return None
        example = next(iter(sorted(Path("/gnu/store").glob(
            "*bhxiv-gen-pdf-*/share/bhxiv-gen-pdf/example/logic"))), None)
        if example is None:
            return None
        out = Path(tempfile.mkdtemp()) / "paper.pdf"
        result = subprocess.run([gen_pdf, "--doi", "10.5281/zenodo.24466632",
                                 str(example), str(out)],
                                capture_output=True)
        return out.read_bytes() if result.returncode == 0 and out.exists() else None


class ClassifyTest(unittest.TestCase):
    """A PDF that prints its own version DOI is old, not wrong."""

    def test_the_concept_doi_is_what_we_want(self):
        verdict, note = audit.classify_printed("10.5281/zenodo.1", "10.5281/zenodo.1",
                                              "10.5281/zenodo.2")
        self.assertEqual((verdict, note), (audit.OK, None))

    def test_its_own_version_doi_is_said_but_not_a_failure(self):
        verdict, note = audit.classify_printed("10.5281/zenodo.2", "10.5281/zenodo.1",
                                              "10.5281/zenodo.2")
        self.assertEqual(verdict, audit.OK)
        self.assertIn("before the concept DOI", note)

    def test_anything_else_is_a_disagreement(self):
        verdict, _ = audit.classify_printed("10.5281/zenodo.9", "10.5281/zenodo.1",
                                            "10.5281/zenodo.2")
        self.assertEqual(verdict, audit.DOI_MISMATCH)

    def test_no_text_is_no_verdict(self):
        verdict, note = audit.classify_printed(None, "10.5281/zenodo.1", "10.5281/zenodo.2")
        self.assertEqual(verdict, audit.OK)
        self.assertIn("skipped", note)


class Sha256Test(unittest.TestCase):
    def test_the_digest_of_the_bytes_we_fetched_is_what_gets_compared(self):
        # audit_version computes sha256(pdf); this pins the shape it is compared with.
        digest = hashlib.sha256(b"%PDF-1.7 fake").hexdigest()
        self.assertTrue(audit.SHA256_RE.match(digest))
        self.assertFalse(audit.SHA256_RE.match("unknown:24497647"))


if __name__ == "__main__":
    unittest.main()
