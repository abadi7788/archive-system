"""Asynchronous, bounded, network-independent document text extraction."""
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import signal
import sys
import tempfile

from app.core.config import settings

ERRORS = frozenset({'ocr_dependency_unavailable', 'ocr_timeout', 'ocr_limits', 'ocr_no_text', 'ocr_invalid_document', 'ocr_encrypted', 'ocr_unsupported_format'})
_slots: asyncio.Semaphore | None = None
_slots_loop = None


class LocalExtractionError(RuntimeError):
    def __init__(self, code: str):
        self.code = code if code in ERRORS else 'ocr_invalid_document'
        super().__init__(self.code)


async def extract_document_text(content: bytes, mime_type: str) -> dict:
    global _slots, _slots_loop
    if not content:
        raise LocalExtractionError('ocr_invalid_document')
    if len(content) > settings.extraction_max_bytes:
        raise LocalExtractionError('ocr_limits')
    loop = asyncio.get_running_loop()
    if _slots is None or _slots_loop is not loop:
        _slots, _slots_loop = asyncio.Semaphore(settings.local_ocr_concurrency), loop
    async with _slots:
        config = {
            'timeout': settings.local_ocr_timeout_seconds,
            'page_timeout': settings.local_ocr_page_timeout_seconds,
            'max_chars': 250_000, 'max_pages': settings.local_ocr_max_pages,
            'max_pixels': settings.local_ocr_max_pixels, 'max_dimension': 3000,
            'memory_mb': settings.local_ocr_memory_mb, 'languages': 'ara+eng', 'min_native_chars': 40,
        }
        with tempfile.TemporaryDirectory(prefix='archive-ocr-') as directory:
            source = Path(directory) / 'source'
            output = Path(directory) / 'result.json'
            # Never pass original filenames or shell syntax to native tools.
            await asyncio.to_thread(source.write_bytes, content)
            env = {name: os.environ[name] for name in ('PATH', 'SYSTEMROOT', 'LD_LIBRARY_PATH', 'PYTHONPATH') if name in os.environ}
            env.update({'PYTHONPATH': str(Path(__file__).resolve().parents[2]), 'PYTHONIOENCODING': 'utf-8', 'OMP_THREAD_LIMIT': '1'})
            process = await asyncio.create_subprocess_exec(
                sys.executable, '-m', 'app.services.local_ocr_worker', str(source), mime_type, str(output), json.dumps(config),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                env=env, start_new_session=os.name == 'posix',
            )
            try:
                await asyncio.wait_for(process.wait(), timeout=config['timeout'] + 5)
                if process.returncode or not output.exists():
                    raise LocalExtractionError('ocr_limits' if process.returncode and process.returncode < 0 else 'ocr_invalid_document')
                if output.stat().st_size > config['max_chars'] * 4 + 4096:
                    raise LocalExtractionError('ocr_limits')
                result = json.loads(await asyncio.to_thread(output.read_text, encoding='utf-8'))
                if not result.get('ok'):
                    raise LocalExtractionError(result.get('code'))
                if not isinstance(result.get('text'), str) or not result['text'].strip() or len(result['text']) > config['max_chars']:
                    raise LocalExtractionError('ocr_invalid_document')
                if result.get('method') not in {'local-image-ocr', 'local-pdf-text', 'local-pdf-ocr'}:
                    raise LocalExtractionError('ocr_invalid_document')
                return result
            except asyncio.TimeoutError:
                raise LocalExtractionError('ocr_timeout') from None
            finally:
                # Also terminate descendants if the worker itself exited first.
                if os.name == 'posix':
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                elif process.returncode is None:
                    process.kill()
                await process.wait()
