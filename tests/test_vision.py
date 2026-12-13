import base64
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from course_picker import vision


class _FakeCompletions:
    def __init__(self, content):
        self.calls = []
        self._content = content

    def create(self, **kwargs):
        self.calls.append(kwargs)
        message = SimpleNamespace(content=self._content)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class _FakeClient:
    def __init__(self, content):
        self.completions = _FakeCompletions(content)
        self.chat = SimpleNamespace(completions=self.completions)


class ImageSourceTests(unittest.TestCase):
    def test_url_and_data_uri_pass_through(self):
        self.assertEqual(vision._build_image_url('https://example.com/a.png'),
                         'https://example.com/a.png')
        data_uri = 'data:image/png;base64,AAAA'
        self.assertEqual(vision._build_image_url(data_uri), data_uri)

    def test_local_file_becomes_base64_data_uri(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'shot.png'
            path.write_bytes(b'\x89PNG\r\n\x1a\nfake')
            url = vision._build_image_url(path)
            self.assertTrue(url.startswith('data:image/png;base64,'))
            self.assertEqual(base64.b64decode(url.split(',', 1)[1]), path.read_bytes())

    def test_bytes_use_given_mime_type(self):
        url = vision._build_image_url(b'abc', mime_type='image/jpeg')
        self.assertEqual(url, 'data:image/jpeg;base64,YWJj')

    def test_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            vision._build_image_url('/nonexistent/image.png')


class RecognizeTests(unittest.TestCase):
    def test_sends_expected_payload_and_strips_answer(self):
        fake = _FakeClient('  hello  ')
        with mock.patch.object(vision.ImageRecognizer, '_get_client', return_value=fake):
            answer = vision.recognize_image(
                'https://example.com/a.png', '图片里有什么文字？',
                model='custom-model', detail='high', max_tokens=32)
        self.assertEqual(answer, 'hello')
        call = fake.completions.calls[0]
        self.assertEqual(call['model'], 'custom-model')
        self.assertEqual(call['max_tokens'], 32)
        text_part, image_part = call['messages'][0]['content']
        self.assertEqual(text_part, {'type': 'text', 'text': '图片里有什么文字？'})
        self.assertEqual(image_part['image_url'],
                         {'url': 'https://example.com/a.png', 'detail': 'high'})

    def test_recognize_text_uses_ocr_prompt(self):
        fake = _FakeClient('第一行\n第二行')
        with mock.patch.object(vision.ImageRecognizer, '_get_client', return_value=fake):
            answer = vision.recognize_text('https://example.com/a.png')
        self.assertEqual(answer, '第一行\n第二行')
        self.assertEqual(fake.completions.calls[0]['messages'][0]['content'][0]['text'],
                         vision.TEXT_PROMPT)

    def test_recognizer_applies_constructor_defaults(self):
        fake = _FakeClient('ok')
        recognizer = vision.ImageRecognizer(detail='low', max_tokens=8)
        with mock.patch.object(recognizer, '_get_client', return_value=fake):
            self.assertEqual(recognizer.recognize('https://example.com/a.png'), 'ok')
        call = fake.completions.calls[0]
        self.assertEqual(call['messages'][0]['content'][1]['image_url']['detail'], 'low')
        self.assertEqual(call['max_tokens'], 8)

    def test_missing_api_key_raises_clear_error(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(vision.VisionConfigError):
                vision.recognize_image('https://example.com/a.png')

    def test_empty_prompt_rejected(self):
        recognizer = vision.ImageRecognizer(api_key='unused')
        with self.assertRaises(ValueError):
            recognizer.recognize('https://example.com/a.png', '   ')


if __name__ == '__main__':
    unittest.main()
