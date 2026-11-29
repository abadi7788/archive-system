"""Build-time native OCR smoke test. Synthetic documents only; no app secrets/network."""
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile

import arabic_reshaper
from bidi.algorithm import get_display
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas


def verify():
    config = {'timeout': 60, 'page_timeout': 30, 'max_chars': 250000, 'max_pages': 5,
              'max_pixels': 12000000, 'max_dimension': 3000, 'languages': 'ara+eng',
              'memory_mb': 768, 'min_native_chars': 40}
    with tempfile.TemporaryDirectory(prefix='archive-native-smoke-') as directory:
        root = Path(directory)
        image = Image.new('RGB', (1400, 330), 'white')
        font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', 64, layout_engine=ImageFont.Layout.BASIC)
        draw = ImageDraw.Draw(image)
        draw.text((60, 40), 'ARCHIVE TEST 123', font=font, fill='black')
        draw.text((60, 170), get_display(arabic_reshaper.reshape('مرحبا بالعالم')), font=font, fill='black')
        png = io.BytesIO(); image.save(png, format='PNG')
        native = io.BytesIO()
        pdf = canvas.Canvas(native)
        sentence = 'Archive local PDF text extraction is independent of any Google key.'
        pdf.drawString(40, 750, sentence)
        pdf.showPage()
        pdf.drawImage(ImageReader(io.BytesIO(png.getvalue())), 35, 500, width=520, height=123)
        pdf.save()
        for number, (mime, data) in enumerate([('image/png', png.getvalue()), ('application/pdf', native.getvalue())]):
            job = root / str(number); job.mkdir()
            source, output = job / 'source', job / 'result.json'
            source.write_bytes(data)
            subprocess.run([sys.executable, '-m', 'app.services.local_ocr_worker', str(source), mime, str(output), json.dumps(config)],
                           check=True, timeout=70)
            result = json.loads(output.read_text(encoding='utf-8'))
            assert result.get('ok'), f'Local OCR smoke failed: {result.get("code")}'
            assert 'ARCHIVE' in result['text'].upper() and '123' in result['text'], 'Synthetic image text not recognized'
            if mime == 'application/pdf':
                assert sentence in result['text'] and result['pages'] == 2 and result['ocr_pages'] == 1, 'Mixed PDF text/OCR routing failed'
            else:
                assert any('\u0621' <= char <= '\u064a' for char in result['text']), f'Synthetic Arabic text not recognized: {result["text"]!r}'
    print('Local OCR smoke passed: Arabic/English image and mixed native/scanned PDF; no Gemini requests.')


if __name__ == '__main__':
    verify()
