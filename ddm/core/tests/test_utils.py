from django.template.exceptions import TemplateSyntaxError
from django.test import TestCase

from ddm.core.utils.encoding import Utf8Repairer, decode_utf8_with_repair
from ddm.core.utils.user_content.template import preprocess_user_content, render_user_content


class TestPreprocessUserContent(TestCase):
    def test_replacement(self):
        content = ''
        self.assertEqual(preprocess_user_content(content), '')

        content = '&gt;'
        self.assertEqual(preprocess_user_content(content), '>')

        content = '&lt;'
        self.assertEqual(preprocess_user_content(content), '<')

        content = 'Some text and random&lt;symbol and random&gt;-symbol.'
        self.assertEqual(preprocess_user_content(content), 'Some text and random<symbol and random>-symbol.')


class TestRenderUserContent(TestCase):
    """
    Test ensures that unsafe tags and filters are not added by mistake and that the most important allowed tags and
    filters are available.
    """
    def test_include_tag_is_invalid(self):
        with self.assertRaises(TemplateSyntaxError):
            render_user_content('{% include "something.html" %}')

    def test_load_tag_is_invalid(self):
        with self.assertRaises(TemplateSyntaxError):
            render_user_content('{% load static %}')

    def test_debug_tag_is_invalid(self):
        with self.assertRaises(TemplateSyntaxError):
            render_user_content('{% debug %}')

    def test_csrf_token_tag_is_invalid(self):
        with self.assertRaises(TemplateSyntaxError):
            render_user_content('{% csrf_token %}')

    def test_extends_tag_is_invalid(self):
        with self.assertRaises(TemplateSyntaxError):
            render_user_content('{% extends "something.html" %}')

    def test_autoescape_tag_is_invalid(self):
        with self.assertRaises(TemplateSyntaxError):
            render_user_content('{% autoescape off %}')

    def test_url_tag_is_invalid(self):
        with self.assertRaises(TemplateSyntaxError):
            render_user_content('{% url "some url name" %}')

    def test_safe_filter_is_invalid(self):
        with self.assertRaises(TemplateSyntaxError):
            render_user_content('{{ "<script>function someFun() {}</script>"|safe }}')

    def test_safeseq_filter_is_invalid(self):
        with self.assertRaises(TemplateSyntaxError):
            context = {'some_list': [1, 2, 3]}
            render_user_content('{{ some_list|safeseq }}', context)

    def test_escapejs_filter_is_invalid(self):
        with self.assertRaises(TemplateSyntaxError):
            render_user_content('{{ "value"|escapejs }}')

    def test_if_tag_is_valid(self):
        self.assertEqual('first', render_user_content('{% if 1 < 2 %}first{% endif %}'))

    def test_for_tag_is_valid(self):
        context = {'some_list': [1, 2, 3]}
        self.assertEqual('123', render_user_content('{% for i in some_list %}{{i}}{% endfor %}', context))


class TestUtf8Repair(TestCase):
    # '😀' (U+1F600) encoded as two separate surrogates (U+D83D, U+DE00).
    separate_surrogates = b'\xed\xa0\xbd\xed\xb8\x80'

    def test_valid_utf8_is_not_changed(self):
        text = 'Zürich café 😀 日本語 \ufffd'
        self.assertEqual((text, False), decode_utf8_with_repair(text.encode('utf-8')))
        self.assertEqual(('', False), decode_utf8_with_repair(b''))

    def test_separately_encoded_surrogates_are_joined(self):
        data = b'a ' + self.separate_surrogates + b' b ' + self.separate_surrogates
        self.assertEqual(('a 😀 b 😀', False), decode_utf8_with_repair(data))
        self.assertEqual(('a 😀 b 😀', False), decode_utf8_with_repair(data, replace_invalid=False))

    def test_repair_across_chunks(self):
        data = ('ä😀 '.encode('utf-8') + self.separate_surrogates) * 3
        for chunk_size in range(1, len(data) + 1):
            with self.subTest(chunk_size=chunk_size):
                repairer = Utf8Repairer()
                text = ''.join(
                    repairer.decode(data[i:i + chunk_size])
                    for i in range(0, len(data), chunk_size))
                text += repairer.decode(b'', final=True)
                self.assertEqual('ä😀 😀' * 3, text)
                self.assertTrue(repairer.repaired)
                self.assertFalse(repairer.lossy)

    def test_unpaired_surrogates_are_replaced(self):
        cases = {
            'high only': b'a \xed\xa0\xbd b',
            'low only': b'a \xed\xb8\x80 b',
            'wrong order': b'a \xed\xb8\x80\xed\xa0\xbd b',
            'high at end': b'a \xed\xa0\xbd',
        }
        for case, data in cases.items():
            with self.subTest(case=case):
                text, lossy = decode_utf8_with_repair(data)
                self.assertTrue(lossy)
                self.assertIn('\ufffd', text)
                text.encode('utf-8')

    def test_invalid_bytes_are_replaced(self):
        self.assertEqual(('a \ufffd b', True), decode_utf8_with_repair(b'a \xff b'))
        self.assertEqual(('a \ufffd', True), decode_utf8_with_repair('a ä'.encode('utf-8')[:-1]))

        # Also if the invalid bytes follow in a later chunk.
        repairer = Utf8Repairer()
        text = repairer.decode('ä'.encode('utf-8')[:1]) + repairer.decode(b'\xff ok') + repairer.decode(b'', final=True)
        self.assertEqual('\ufffd\ufffd ok', text)
        self.assertTrue(repairer.lossy)

    def test_invalid_bytes_raise_error_if_not_replaced(self):
        with self.assertRaises(UnicodeDecodeError):
            decode_utf8_with_repair(b'a \xff b', replace_invalid=False)
        with self.assertRaises(UnicodeDecodeError):
            decode_utf8_with_repair('Zürich'.encode('latin-1'), replace_invalid=False)
