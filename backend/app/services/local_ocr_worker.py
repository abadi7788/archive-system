"""Isolated local OCR subprocess. No network, shell commands or provider keys.

Run only through local_ocr.extract_document_text. Native children inherit resource
limits and the process group, so cancellation kills the complete job tree.
"""
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time


class ExtractionFailure(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def extract(source: Path, mime: str, config: dict) -> dict:
    from PIL import Image, ImageOps, UnidentifiedImageError
    deadline = time.monotonic() + config['timeout']
    maximum = config['max_chars']
    work = source.parent
    text_parts = []
    used = 0

    def run(args, output=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ExtractionFailure('ocr_timeout')
        try:
            with open(output or os.devnull, 'wb') as stdout, open(work / 'tool.stderr', 'wb') as stderr:
                result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=stdout,
                                        stderr=stderr, timeout=min(remaining, config['page_timeout']),
                                        check=False, env={**os.environ, 'LC_ALL': 'C', 'OMP_THREAD_LIMIT': '1'})
            if result.returncode != 0:
                # Inspect only a bounded private diagnostic; never return native
                # tool output (which may contain paths or document contents).
                with open(work / 'tool.stderr', 'rb') as diagnostic:
                    error = diagnostic.read(4096).lower()
                if args[0] == 'pdfinfo' and b'password' in error:
                    raise ExtractionFailure('ocr_encrypted')
                raise ExtractionFailure('ocr_invalid_document')
        except FileNotFoundError:
            raise ExtractionFailure('ocr_dependency_unavailable') from None
        except subprocess.TimeoutExpired:
            raise ExtractionFailure('ocr_timeout') from None

    def read_text(path):
        if path.stat().st_size > maximum * 4:
            raise ExtractionFailure('ocr_limits')
        return path.read_text(encoding='utf-8', errors='replace').replace('\x00', '').strip()

    def append(text):
        nonlocal used
        used += len(text) + 2
        if used > maximum:
            raise ExtractionFailure('ocr_limits')
        text_parts.append(text)

    def recognize(image):
        if image.width * image.height > config['max_pixels']:
            raise ExtractionFailure('ocr_limits')
        # Bound decoded images before loading, respect camera orientation, and
        # composite transparent images onto white rather than an unreadable black.
        image = ImageOps.exif_transpose(image)
        image.thumbnail((config['max_dimension'], config['max_dimension']))
        if image.mode in ('RGBA', 'LA') or 'transparency' in image.info:
            rgba = image.convert('RGBA')
            base = Image.new('RGBA', rgba.size, 'white')
            base.alpha_composite(rgba)
            image = base.convert('RGB')
        image = ImageOps.autocontrast(image.convert('L'))
        image.save(work / 'page.png')
        output = work / 'recognized'
        run(['tesseract', str(work / 'page.png'), str(output), '-l', config['languages'], '--dpi', '200', '--psm', '3'])
        return read_text(output.with_suffix('.txt'))

    try:
        if mime == 'application/pdf':
            info = work / 'info.txt'
            run(['pdfinfo', str(source)], info)
            if info.stat().st_size > 1024 * 1024:
                raise ExtractionFailure('ocr_limits')
            metadata = info.read_text(errors='replace')
            if re.search(r'^Encrypted:\s+yes', metadata, re.MULTILINE):
                raise ExtractionFailure('ocr_encrypted')
            match = re.search(r'^Pages:\s+(\d+)', metadata, re.MULTILINE)
            if not match:
                raise ExtractionFailure('ocr_invalid_document')
            pages = int(match[1])
            if pages < 1 or pages > config['max_pages']:
                raise ExtractionFailure('ocr_limits')
            ocr_pages = 0
            for number in range(1, pages + 1):
                text_file = work / 'native.txt'
                run(['pdftotext', '-f', str(number), '-l', str(number), '-enc', 'UTF-8', '-layout', str(source), str(text_file)])
                native = read_text(text_file)
                # A PDF with a short caption may still contain a scanned body.
                # Keep its native text and OCR sparse-text pages as well.
                image_list = work / 'images.txt'
                run(['pdfimages', '-f', str(number), '-l', str(number), '-list', str(source)], image_list)
                if image_list.stat().st_size > 1024 * 1024:
                    raise ExtractionFailure('ocr_limits')
                raster = re.findall(r'^\s*\d+\s+\d+\s+(?:image|mask|smask)\s+(\d+)\s+(\d+)', image_list.read_text(errors='replace'), re.MULTILINE)
                has_raster_text = any(int(width) * int(height) >= 4096 for width, height in raster)
                if sum(char.isalnum() for char in native) >= config['min_native_chars'] and not has_raster_text:
                    append(native)
                    continue
                run(['pdftoppm', '-f', str(number), '-l', str(number), '-singlefile', '-scale-to', str(config['max_dimension']),
                     '-r', '200', '-png', str(source), str(work / 'rendered')])
                with Image.open(work / 'rendered.png') as image:
                    recognized = recognize(image)
                append(native + '\n' + recognized if native and recognized else recognized or native)
                ocr_pages += 1
                (work / 'rendered.png').unlink(missing_ok=True)
            method = 'local-pdf-text' if not ocr_pages else 'local-pdf-ocr'
        elif mime.startswith('image/'):
            with Image.open(source) as image:
                pages = getattr(image, 'n_frames', 1)
                if pages > config['max_pages']:
                    raise ExtractionFailure('ocr_limits')
                for frame in range(pages):
                    image.seek(frame)
                    append(recognize(image))
            ocr_pages, method = pages, 'local-image-ocr'
        else:
            raise ExtractionFailure('ocr_invalid_document')
    except (Image.DecompressionBombError, Image.DecompressionBombWarning, MemoryError):
        raise ExtractionFailure('ocr_limits') from None
    except (UnidentifiedImageError, OSError, ValueError, EOFError):
        raise ExtractionFailure('ocr_invalid_document') from None
    text = '\n\n'.join(text_parts).strip()
    if not text:
        raise ExtractionFailure('ocr_no_text')
    return {'text': text, 'method': method, 'pages': pages, 'ocr_pages': ocr_pages}


def main():
    source, mime, result_path, config_json = sys.argv[1:]
    config = json.loads(config_json)
    # Production is Linux. Set limits inside the fresh interpreter, never in the
    # API process (and never with thread-unsafe preexec_fn).
    if os.name == 'posix':
        import resource
        memory = config['memory_mb'] * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        resource.setrlimit(resource.RLIMIT_CPU, (math.ceil(config['timeout']), math.ceil(config['timeout']) + 1))
        resource.setrlimit(resource.RLIMIT_FSIZE, (32 * 1024 * 1024, 32 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
    try:
        result = {'ok': True, **extract(Path(source), mime, config)}
    except ExtractionFailure as exc:
        result = {'ok': False, 'code': exc.code}
    except Exception:
        result = {'ok': False, 'code': 'ocr_invalid_document'}
    Path(result_path).write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')


if __name__ == '__main__':
    main()
