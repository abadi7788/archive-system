"""Local OCR orchestration contracts; native CLI outputs are simulated explicitly."""
import asyncio
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from app.services.local_ocr_worker import extract, ExtractionFailure
from app.services.local_ocr import extract_document_text, LocalExtractionError
from app.services.search_text import normalize_text

CONFIG = {'timeout': 10, 'page_timeout': 5, 'max_chars': 10000, 'max_pages': 10,
          'max_pixels': 1000000, 'max_dimension': 1000, 'languages': 'ara+eng', 'memory_mb': 768, 'min_native_chars': 40}


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        self.calls = []

    def native(self, *, pages=2, native_text=None, recognized='نص عربي English 123', encrypted=False, raster=False):
        def run(args, **kwargs):
            self.calls.append(args)
            self.assertFalse(kwargs.get('shell', False))
            self.assertEqual(kwargs['env']['OMP_THREAD_LIMIT'], '1')
            if args[0] == 'pdfinfo':
                kwargs['stdout'].write(f'Pages: {pages}\nEncrypted: {"yes" if encrypted else "no"}\n'.encode())
            elif args[0] == 'pdfimages':
                if raster: kwargs['stdout'].write(b'1 0 image 1000 1000 rgb 3 8 jpeg no 1 0 200 200 1K 1%\n')
            elif args[0] == 'pdftotext':
                number = int(args[args.index('-f') + 1])
                Path(args[-1]).write_text((native_text or {}).get(number, ''), encoding='utf-8')
            elif args[0] == 'pdftoppm':
                Image.new('RGB', (100, 120), 'white').save(args[-1] + '.png')
            elif args[0] == 'tesseract':
                self.assertEqual(args[args.index('-l') + 1], 'ara+eng')
                Path(args[2] + '.txt').write_text(recognized, encoding='utf-8')
            return subprocess.CompletedProcess(args, 0)
        return patch('app.services.local_ocr_worker.subprocess.run', side_effect=run)

    def test_native_pdf_uses_text_without_rendering_or_ocr(self):
        self.source.write_bytes(b'%PDF fixture')
        text = 'Selectable text with dates and invoice numbers. ' * 3
        with self.native(native_text={1: text, 2: text}):
            result = extract(self.source, 'application/pdf', CONFIG)
        self.assertEqual(result['method'], 'local-pdf-text')
        self.assertEqual(result['ocr_pages'], 0)
        self.assertEqual(result['pages'], 2)
        self.assertFalse(any(call[0] in {'tesseract', 'pdftoppm'} for call in self.calls))

    def test_mixed_pdf_ocr_only_sparse_pages_and_preserves_native_caption(self):
        self.source.write_bytes(b'%PDF fixture')
        with self.native(native_text={1: 'A long native text page. ' * 5, 2: 'Caption'}):
            result = extract(self.source, 'application/pdf', CONFIG)
        self.assertEqual(result['ocr_pages'], 1)
        self.assertIn('Caption', result['text'])
        self.assertIn('نص عربي', result['text'])
        self.assertEqual(sum(call[0] == 'tesseract' for call in self.calls), 1)

    def test_pdf_with_native_header_and_raster_body_still_runs_ocr(self):
        self.source.write_bytes(b'%PDF fixture')
        native = 'A native digital header with sufficient characters. '
        with self.native(pages=1, native_text={1: native}, raster=True):
            result = extract(self.source, 'application/pdf', CONFIG)
        self.assertIn(native.strip(), result['text'])
        self.assertIn('نص عربي', result['text'])
        self.assertEqual(result['ocr_pages'], 1)

    def test_all_tiff_frames_are_processed(self):
        first = Image.new('RGB', (90, 80), 'white')
        first.save(self.source, format='TIFF', save_all=True, append_images=[Image.new('RGB', (70, 80), 'white')])
        with self.native():
            result = extract(self.source, 'image/tiff', CONFIG)
        self.assertEqual(result['pages'], 2)
        self.assertEqual(result['ocr_pages'], 2)
        self.assertEqual(sum(call[0] == 'tesseract' for call in self.calls), 2)

    def test_transparency_is_composited_and_safely_masked_input_path_used(self):
        Image.new('RGBA', (100, 80), (0, 0, 0, 0)).save(self.source, format='PNG')
        with self.native():
            result = extract(self.source, 'image/png', CONFIG)
        self.assertEqual(result['method'], 'local-image-ocr')
        with Image.open(self.root / 'page.png') as image:
            self.assertEqual(image.mode, 'L')
            self.assertEqual(image.getpixel((0, 0)), 255)

    def test_page_character_and_pixel_limits_never_report_partial_success(self):
        self.source.write_bytes(b'%PDF fixture')
        for config in [dict(CONFIG, max_pages=1), dict(CONFIG, max_chars=5)]:
            with self.native(), self.assertRaises(ExtractionFailure) as error:
                extract(self.source, 'application/pdf', config)
            self.assertEqual(error.exception.code, 'ocr_limits')
        Image.new('RGB', (110, 100)).save(self.source, format='PNG')
        with self.native(), self.assertRaises(ExtractionFailure) as error:
            extract(self.source, 'image/png', dict(CONFIG, max_pixels=100))
        self.assertEqual(error.exception.code, 'ocr_limits')

    def test_encrypted_empty_invalid_and_missing_engines_are_safe(self):
        self.source.write_bytes(b'%PDF fixture')
        with self.native(encrypted=True), self.assertRaises(ExtractionFailure) as error:
            extract(self.source, 'application/pdf', CONFIG)
        self.assertEqual(error.exception.code, 'ocr_encrypted')
        Image.new('RGB', (80, 80), 'white').save(self.source, format='PNG')
        with self.native(recognized=''), self.assertRaises(ExtractionFailure) as error:
            extract(self.source, 'image/png', CONFIG)
        self.assertEqual(error.exception.code, 'ocr_no_text')
        with patch('app.services.local_ocr_worker.subprocess.run', side_effect=FileNotFoundError('private path')), self.assertRaises(ExtractionFailure) as error:
            extract(self.source, 'image/png', CONFIG)
        self.assertEqual(error.exception.code, 'ocr_dependency_unavailable')
        self.source.write_bytes(b'broken file secret')
        with self.assertRaises(ExtractionFailure) as error:
            extract(self.source, 'image/png', CONFIG)
        self.assertEqual(str(error.exception), 'ocr_invalid_document')

    def test_pdfinfo_incorrect_password_is_not_mislabeled_as_corrupt(self):
        self.source.write_bytes(b'%PDF fixture')
        def rejected(args, **kwargs):
            kwargs['stderr'].write(b'Command Line Error: Incorrect password')
            return subprocess.CompletedProcess(args, 1)
        with patch('app.services.local_ocr_worker.subprocess.run', side_effect=rejected), self.assertRaises(ExtractionFailure) as error:
            extract(self.source, 'application/pdf', CONFIG)
        self.assertEqual(error.exception.code, 'ocr_encrypted')

    def test_native_page_timeout_is_a_safe_code(self):
        self.source.write_bytes(b'%PDF fixture')
        with patch('app.services.local_ocr_worker.subprocess.run', side_effect=subprocess.TimeoutExpired('secret path', 1)), self.assertRaises(ExtractionFailure) as error:
            extract(self.source, 'application/pdf', CONFIG)
        self.assertEqual(error.exception.code, 'ocr_timeout')

    def test_arabic_normalization_preserves_source_meaningful_letters(self):
        self.assertEqual(normalize_text('إِجـازة أَحمد ١٢٣ ۴۵۶ على'), 'اجازة احمد 123 456 علي')
        self.assertNotEqual(normalize_text('مدرسة'), normalize_text('مدرسه'))


class ParentProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_isolated_worker_reports_missing_tool_without_provider_keys(self):
        content = io.BytesIO()
        Image.new('RGB', (40, 40), 'white').save(content, format='PNG')
        with patch.dict(os.environ, {'PATH': '', 'GEMINI_API_KEY': 'do-not-forward-this-secret'}):
            with self.assertRaises(LocalExtractionError) as error:
                await extract_document_text(content.getvalue(), 'image/png')
        self.assertEqual(error.exception.code, 'ocr_dependency_unavailable')

    async def test_cancellation_kills_job_group_reaps_worker_and_removes_plaintext(self):
        started, stopped = asyncio.Event(), asyncio.Event()
        paths = []
        class Process:
            pid = 123456789
            returncode = None
            async def wait(self):
                started.set()
                await stopped.wait()
        process = Process()
        async def create(*args, **kwargs):
            paths.append(Path(args[3]).parent)
            self.assertNotIn('GEMINI_API_KEY', kwargs['env'])
            self.assertTrue(kwargs['start_new_session'])
            return process
        def kill(*_):
            process.returncode = -9
            stopped.set()
        with patch('app.services.local_ocr.asyncio.create_subprocess_exec', side_effect=create), patch('app.services.local_ocr.os.killpg', side_effect=kill) as killed:
            task = asyncio.create_task(extract_document_text(b'secret original', 'image/png'))
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        killed.assert_called_once()
        self.assertFalse(paths[0].exists())


class BuildContracts(unittest.TestCase):
    def test_production_image_requires_native_tools_and_credential_free_smoke(self):
        root = Path(__file__).resolve().parents[2]
        docker = (root / 'backend/Dockerfile').read_text()
        for package in ['poppler-utils', 'tesseract-ocr-ara', 'tesseract-ocr-eng']:
            self.assertIn(package, docker)
        self.assertIn('RUN python verify_local_ocr.py', docker)
        self.assertNotIn('app.core.config', (root / 'backend/verify_local_ocr.py').read_text())
