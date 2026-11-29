import unittest
from app.services.document_context import select_context, ContextNotFound, CONTEXT_CHARS, FULL_CHARS


class DocumentContextTests(unittest.TestCase):
    def test_retrieves_arabic_match_past_old_first_60000_characters(self):
        source = 'Unrelated material. ' * 4000 + 'إِجازة أَحمد رقم ١٢٣ والمبلغ ٥٠٠٠ ريال. ' * 30
        text, info = select_context(source, 'اجازة احمد 123')
        self.assertLessEqual(len(text), CONTEXT_CHARS)
        self.assertIn('٥٠٠٠', text)
        self.assertNotEqual(text, source[:len(text)])
        self.assertEqual(info['mode'], 'excerpts')
        self.assertTrue(info['truncated'])
        self.assertEqual(info['sent_characters'], len(text))

    def test_general_or_explicit_full_request_is_bounded_and_disclosed(self):
        source = 'document text ' * 10000
        for question, full in [('لخص المستند', False), ('Summarize it', False), ('A specific question', True)]:
            text, info = select_context(source, question, full_document=full)
            self.assertEqual(len(text), FULL_CHARS)
            self.assertTrue(info['truncated'])
            self.assertEqual(info['mode'], 'full')

    def test_small_document_preserved_and_unmatched_long_document_not_invented(self):
        text, info = select_context('Original unchanged text', 'What is the content?')
        self.assertEqual(text, 'Original unchanged text')
        self.assertFalse(info['truncated'])
        for question in ['Nonexistentfoobar', 'the in of', '؟؟؟']:
            with self.assertRaises(ContextNotFound):
                select_context('irrelevant content ' * 1000, question)
