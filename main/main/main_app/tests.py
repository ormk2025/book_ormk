import io
import json
import os
import re
import shutil
import tempfile
import zipfile
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import unquote

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import OperationalError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import ApiToken, Book, BookElement, Chapter, DailyVisits, Facultet, VideoLecture, VirtualLab


def make_zip(files, name='book.zip'):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for path, content in files.items():
            archive.writestr(path, content)
    return SimpleUploadedFile(name, buffer.getvalue(), content_type='application/zip')


class MediaTestCase(TestCase):
    def setUp(self):
        media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media_root)
        override = override_settings(MEDIA_ROOT=media_root)
        override.enable()
        self.addCleanup(override.disable)
        self.media_root = media_root
        self.facultet = Facultet.objects.create(name='Факультет')

    def create_book(self, **kwargs):
        fields = dict(name='Книга', author='Автор', year=2026, annotation='Аннотация',
                      number=1, facultet=self.facultet)
        return Book.objects.create(**{**fields, **kwargs})

    def read_index(self, book):
        book.refresh_from_db()
        path = os.path.join(self.media_root, book.mobile_folder, 'index.html')
        with open(path, encoding='utf-8') as index:
            return index.read()


class ZipExtractionTests(MediaTestCase):
    def test_new_book_with_zip_is_extracted(self):
        book = self.create_book(mobile_zip=make_zip({'index.html': 'версия 1'}))
        self.assertEqual(self.read_index(book), 'версия 1')
        self.assertEqual(book.mobile_folder, f'books/{book.pk}')

    def test_index_in_subfolder_is_found(self):
        book = self.create_book(mobile_zip=make_zip({'inner/index.html': 'версия 1'}))
        self.assertEqual(self.read_index(book), 'версия 1')
        self.assertEqual(book.mobile_folder, f'books/{book.pk}/inner')

    def test_zip_added_to_existing_book_is_extracted(self):
        book = self.create_book()
        book.mobile_zip = make_zip({'index.html': 'версия 1'})
        book.save()
        self.assertEqual(self.read_index(book), 'версия 1')

    def test_replaced_zip_shows_new_version(self):
        book = self.create_book(mobile_zip=make_zip({'index.html': 'версия 1', 'old.txt': 'x'}))
        book = Book.objects.get(pk=book.pk)
        book.mobile_zip = make_zip({'index.html': 'версия 2'})
        book.save()
        self.assertEqual(self.read_index(book), 'версия 2')
        self.assertFalse(os.path.exists(os.path.join(self.media_root, book.mobile_folder, 'old.txt')))

    def test_unrelated_save_does_not_extract_again(self):
        book = self.create_book(mobile_zip=make_zip({'index.html': 'версия 1'}))
        book = Book.objects.get(pk=book.pk)
        marker = os.path.join(self.media_root, book.mobile_folder, 'marker.txt')
        open(marker, 'w').close()
        book.name = 'Новое название'
        book.save()
        self.assertTrue(os.path.exists(marker))

    def test_missing_folder_is_restored_on_save(self):
        book = self.create_book(mobile_zip=make_zip({'index.html': 'версия 1'}))
        book = Book.objects.get(pk=book.pk)
        shutil.rmtree(os.path.join(self.media_root, book.mobile_folder))
        book.save()
        self.assertEqual(self.read_index(book), 'версия 1')

    def test_broken_zip_keeps_published_version(self):
        book = self.create_book(mobile_zip=make_zip({'index.html': 'версия 1'}))
        book = Book.objects.get(pk=book.pk)
        book.mobile_zip = SimpleUploadedFile('broken.zip', b'not a zip')
        with self.assertLogs('main_app.models', level='ERROR'):
            book.save()
        self.assertEqual(self.read_index(book), 'версия 1')

    def test_zip_without_index_keeps_published_version(self):
        book = self.create_book(mobile_zip=make_zip({'index.html': 'версия 1'}))
        book = Book.objects.get(pk=book.pk)
        book.mobile_zip = make_zip({'readme.txt': 'нет index'})
        with self.assertLogs('main_app.models', level='WARNING'):
            book.save()
        self.assertEqual(self.read_index(book), 'версия 1')

    def test_no_temp_folders_left_behind(self):
        self.create_book(mobile_zip=make_zip({'index.html': 'версия 1'}))
        leftovers = [
            name for name in os.listdir(os.path.join(self.media_root, 'books'))
            if name.startswith('.extract_')
        ]
        self.assertEqual(leftovers, [])


class PageTests(MediaTestCase):
    def test_public_pages(self):
        zip_book = self.create_book(mobile_zip=make_zip({'index.html': 'книга'}))
        web_book = self.create_book()
        chapter = Chapter.objects.create(book=web_book, title='Глава 1')
        BookElement.objects.create(chapter=chapter, content='<p>Текст главы</p>')
        VideoLecture.objects.create(title='Лекция', video_file='video_lectures/a.mp4')

        for url, expected in [
            (reverse('books:index'), 'hero-badge'),
                        (reverse('books:all_books'), 'Книга'),
            (reverse('books:faculty_books', args=[self.facultet.pk]), 'Книга'),
            (reverse('books:book_detail', args=[zip_book.pk]), reverse('books:read_book', args=[zip_book.pk])),
            (reverse('books:book_detail', args=[web_book.pk]), 'Глава 1'),
            (reverse('books:chapter_detail', args=[chapter.pk]), 'Текст главы'),
            (reverse('books:video_lectures'), 'Лекция'),
        ]:
            with self.subTest(url=url):
                self.assertContains(self.client.get(url), expected)


class VirtualLabTests(MediaTestCase):
    def create_lab(self, **kwargs):
        return VirtualLab.objects.create(
            title='Качество муки',
            html_file=SimpleUploadedFile('Виртуальная лаборатория.html', b'<h1>lab</h1>'),
            **kwargs,
        )

    def test_list_and_player(self):
        lab = self.create_lab(description='Шесть опытов')
        url = reverse('books:virtual_lab_detail', args=[lab.pk])
        page = self.client.get(reverse('books:virtual_labs'))
        self.assertContains(page, 'Качество муки')
        self.assertContains(page, url)
        self.assertContains(self.client.get(url), f'src="{lab.html_file.url}"')

    def test_player_iframe_is_isolated_from_site(self):
        html = self.client.get(
            reverse('books:virtual_lab_detail', args=[self.create_lab().pk])
        ).content.decode()
        sandbox = re.search(r'sandbox="([^"]*)"', html).group(1).split()
        self.assertIn('allow-scripts', sandbox)
        self.assertNotIn('allow-same-origin', sandbox)

    def test_unpublished_lab_is_hidden(self):
        lab = self.create_lab(is_published=False)
        self.assertNotContains(self.client.get(reverse('books:virtual_labs')), 'Качество муки')
        response = self.client.get(reverse('books:virtual_lab_detail', args=[lab.pk]))
        self.assertEqual(response.status_code, 404)

    def test_every_page_links_to_section(self):
        book = self.create_book()
        web_book = self.create_book()
        chapter = Chapter.objects.create(book=web_book, title='Глава 1')
        for url in [
            reverse('books:index'), reverse('books:all_books'), reverse('books:video_lectures'),
            reverse('books:faculty_books', args=[self.facultet.pk]),
            reverse('books:book_detail', args=[book.pk]),
            reverse('books:book_detail', args=[web_book.pk]),
            reverse('books:chapter_detail', args=[chapter.pk]),
        ]:
            with self.subTest(url=url):
                self.assertContains(self.client.get(url), reverse('books:virtual_labs'))


BROWSER = {'HTTP_USER_AGENT': 'Mozilla/5.0 (Windows NT 10.0) Chrome/130.0'}


class StatsTests(MediaTestCase):
    def setUp(self):
        super().setUp()
        self.visit_url = reverse('books:visit')

    def test_browser_counted_once_a_day(self):
        self.assertEqual(self.client.post(self.visit_url, **BROWSER).json(), {'today': 1, 'total': 1})
        self.assertEqual(self.client.post(self.visit_url, **BROWSER).json(), {'today': 1, 'total': 1})
        other = self.client_class()
        self.assertEqual(other.post(self.visit_url, **BROWSER).json(), {'today': 2, 'total': 2})

    def test_total_includes_previous_days(self):
        DailyVisits.objects.create(date=timezone.localdate() - timedelta(days=1), visitors=10)
        self.assertEqual(self.client.post(self.visit_url, **BROWSER).json(), {'today': 1, 'total': 11})

    def test_bots_are_not_counted(self):
        for agent in ['Googlebot/2.1', 'curl/8.0', '']:
            response = self.client.post(self.visit_url, HTTP_USER_AGENT=agent)
            self.assertEqual(response.json(), {'today': 0, 'total': 0})

    def test_visit_needs_no_csrf_token_and_only_post(self):
        strict = self.client_class(enforce_csrf_checks=True)
        self.assertEqual(strict.post(self.visit_url, **BROWSER).status_code, 200)
        self.assertEqual(self.client.get(self.visit_url, **BROWSER).status_code, 405)

    def test_zip_book_readers(self):
        book = self.create_book(mobile_zip=make_zip({'глава/index.html': 'книга'}))
        url = reverse('books:read_book', args=[book.pk])
        response = self.client.get(url, **BROWSER)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(unquote(response['Location']), f'/media/books/{book.pk}/глава/index.html')
        self.client.get(url, **BROWSER)
        self.client_class().get(url, HTTP_USER_AGENT='Googlebot/2.1')
        self.client_class().get(url, **BROWSER)
        book.refresh_from_db()
        self.assertEqual(book.readers, 2)
        self.assertContains(self.client.get(reverse('books:book_detail', args=[book.pk])), 'Читателей:</strong> 2')

    def test_reading_one_book_does_not_block_another(self):
        books = [self.create_book(mobile_zip=make_zip({'index.html': 'x'})) for _ in range(2)]
        for book in books:
            self.client.get(reverse('books:read_book', args=[book.pk]), **BROWSER)
            book.refresh_from_db()
            self.assertEqual(book.readers, 1)

    def test_web_book_counts_reader_once_for_all_chapters(self):
        book = self.create_book()
        for number in (1, 2):
            chapter = Chapter.objects.create(book=book, title=f'Глава {number}')
            self.client.get(reverse('books:chapter_detail', args=[chapter.pk]), **BROWSER)
        book.refresh_from_db()
        self.assertEqual(book.readers, 1)

    def test_book_without_file(self):
        url = reverse('books:read_book', args=[self.create_book().pk])
        self.assertEqual(self.client.get(url, **BROWSER).status_code, 404)

    def test_counter_failure_does_not_block_reading(self):
        book = self.create_book(mobile_zip=make_zip({'index.html': 'x'}))
        with patch('main_app.stats.Book.objects.filter', side_effect=OperationalError('locked')):
            response = self.client.get(reverse('books:read_book', args=[book.pk]), **BROWSER)
        self.assertEqual(response.status_code, 302)


class CatalogTests(MediaTestCase):
    def setUp(self):
        super().setUp()
        self.other = Facultet.objects.create(name='Юридический')
        self.math = self.create_book(name='Высшая математика', author='Иванов И.И.', year=2024,
                                     number=1705, specialty_code='6В061')
        self.law = Book.objects.create(name='Құқық негіздері', author='Smith J.', year=2025, number=1800,
                                       annotation='x', facultet=self.other, specialty_code='6B04210, 7M01')
        self.common = self.create_book(name='Философия', author='Петров П.', year=2025, number=1900,
                                       specialty_code='для всех образовательных программ')
        self.url = reverse('books:all_books')

    def names(self, **params):
        return [book.name for book in self.client.get(self.url, params).context['books']]

    def test_search_ignores_letter_case_in_russian_and_kazakh(self):
        for query in ['математика', 'МАТЕМАТИКА', 'Высшая Математика', 'иванов']:
            with self.subTest(query=query):
                self.assertEqual(self.names(q=query), ['Высшая математика'])
        self.assertEqual(self.names(q='ҚҰҚЫҚ'), ['Құқық негіздері'])

    def test_search_by_code_with_cyrillic_or_latin_letters(self):
        self.assertEqual(self.names(q='6B061'), ['Высшая математика'])
        self.assertEqual(self.names(q='6в061'), ['Высшая математика'])

    def test_search_by_year_and_registration_number(self):
        self.assertEqual(self.names(q='1705'), ['Высшая математика'])
        self.assertEqual(sorted(self.names(q='2025', field='year')), sorted(['Құқық негіздері', 'Философия']))

    def test_search_in_selected_field_only(self):
        self.assertEqual(self.names(q='Иванов', field='name'), [])
        self.assertEqual(self.names(q='Иванов', field='author'), ['Высшая математика'])

    def test_filters(self):
        self.assertEqual(self.names(facultet=self.other.pk), ['Құқық негіздері'])
        self.assertEqual(self.names(year=2024), ['Высшая математика'])
        self.assertEqual(self.names(specialty='6B061'), ['Высшая математика', 'Философия'])
        # Книги «для всех образовательных программ» подходят под любую специальность
        self.assertEqual(sorted(self.names(specialty='7M01', year=2025)), sorted(['Құқық негіздері', 'Философия']))
        self.assertEqual(self.names(specialty='7M01', facultet=self.other.pk), ['Құқық негіздері'])

    def test_filter_options_and_table(self):
        page = self.client.get(self.url)
        self.assertEqual(page.context['specialties'], ['6B04210', '6B061', '7M01'])
        self.assertEqual(list(page.context['years']), [2025, 2024])
        self.assertContains(page, '<td class="num">1705</td>', html=True)
        self.assertContains(page, '<td class="num">2024</td>', html=True)

    def test_found_counter_and_empty_result(self):
        page = self.client.get(self.url, {'q': 'нет такой книги'})
        self.assertContains(page, 'Найдено: 0 из 3')
        self.assertContains(page, 'Ничего не найдено')

    def test_bad_parameters_do_not_break_page(self):
        page = self.client.get(self.url, {'facultet': 'abc', 'year': 'x', 'field': 'zzz', 'q': 'математика'})
        self.assertEqual(page.status_code, 200)
        self.assertEqual([b.name for b in page.context['books']], ['Высшая математика'])

    def test_home_search_form_and_old_links(self):
        home = self.client.get(reverse('books:index'))
        self.assertContains(home, f'action="{self.url}"')
        self.assertContains(home, 'name="field"')
        response = self.client.get(reverse('books:index'), {'q': 'Математика'})
        self.assertRedirects(response, self.url + '?q=%D0%9C%D0%B0%D1%82%D0%B5%D0%BC%D0%B0%D1%82%D0%B8%D0%BA%D0%B0')


class SitePagesTests(MediaTestCase):
    def test_about_page(self):
        page = self.client.get(reverse('books:about'))
        self.assertContains(page, 'Чем мы занимаемся')
        self.assertContains(page, 'content-ormk@auezov.edu.kz')

    def test_logo_and_contacts_link_on_every_page(self):
        book = self.create_book()
        for url in [reverse('books:index'), reverse('books:all_books'), reverse('books:about'),
                    reverse('books:video_lectures'), reverse('books:virtual_labs'),
                    reverse('books:faculty_books', args=[self.facultet.pk]),
                    reverse('books:book_detail', args=[book.pk])]:
            with self.subTest(url=url):
                page = self.client.get(url)
                self.assertContains(page, 'href="https://auezov.edu.kz/index.html"')
                self.assertContains(page, f'href="{reverse("books:about")}">КОНТАКТЫ</a>')
                self.assertNotContains(page, 'Корпус Г')


class WebBookTests(MediaTestCase):
    def setUp(self):
        super().setUp()
        self.book = self.create_book(name='Практикум по муке', edition_type='Лабораторный практикум',
                                     department='Технология хлеба', udk='664.641', reviewers='Петров П.П.')
        self.chapter = Chapter.objects.create(book=self.book, title='Физико-химические показатели', order=1)
        BookElement.objects.create(chapter=self.chapter, order=1, content=(
            '<section class="wb-lab"><h2>Влажность</h2><p>Текст</p></section>'
            '<h2 id="own-id">Зольность</h2><h3>Расчёт</h3>'))
        Chapter.objects.create(book=self.book, title='Литература', order=2)
        self.staff = get_user_model().objects.create_user('staff', password='x', is_staff=True)

    def test_title_page_and_contents(self):
        page = self.client.get(reverse('books:book_detail', args=[self.book.pk]))
        for text in ['Лабораторный практикум', 'Кафедра «Технология хлеба»', '664.641', 'Петров П.П.',
                     'Шымкент, 2026', 'Физико-химические показатели']:
            self.assertContains(page, text)
        chapter_url = reverse('books:chapter_detail', args=[self.chapter.pk])
        self.assertContains(page, f'href="{chapter_url}#c1-s1">Влажность</a>', html=False)
        self.assertContains(page, f'href="{chapter_url}#own-id">Зольность</a>', html=False)

    def test_chapter_has_anchors_and_navigation(self):
        page = self.client.get(reverse('books:chapter_detail', args=[self.chapter.pk]))
        self.assertContains(page, '<h2 id="c1-s1">Влажность</h2>', html=True)
        self.assertContains(page, '<h2 id="own-id">Зольность</h2>', html=True)
        self.assertContains(page, 'Глава 1')
        self.assertContains(page, 'Литература')

    def test_full_book_for_print(self):
        page = self.client.get(reverse('books:book_full', args=[self.book.pk]))
        self.assertContains(page, 'window.print()')
        self.assertContains(page, 'id="chapter-2"')
        zip_book = self.create_book(mobile_zip=make_zip({'index.html': 'x'}))
        self.assertEqual(self.client.get(reverse('books:book_full', args=[zip_book.pk])).status_code, 404)

    def test_drafts_hidden_from_readers_but_visible_to_staff(self):
        self.book.is_published = False
        self.book.save()
        urls = [reverse('books:book_detail', args=[self.book.pk]),
                reverse('books:chapter_detail', args=[self.chapter.pk]),
                reverse('books:book_full', args=[self.book.pk])]
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 404)
        for listing in [reverse('books:all_books'), reverse('books:faculty_books', args=[self.facultet.pk])]:
            self.assertNotContains(self.client.get(listing), 'Практикум по муке')
        self.client.force_login(self.staff)
        for url in urls:
            self.assertContains(self.client.get(url), 'Черновик')


PNG_1PX = ('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==')


class McpTests(MediaTestCase):
    def setUp(self):
        super().setUp()
        User = get_user_model()
        self.worker = User.objects.create_user('worker')
        self.other = User.objects.create_user('other')
        self.token = self.make_token(self.worker)
        self.url = reverse('books:mcp')

    def make_token(self, user, **kwargs):
        token = ApiToken(name='test', user=user, **kwargs)
        raw = token.issue()
        token.save()
        return raw

    def rpc(self, method, params=None, token=None, msg_id=1, url=None):
        body = {'jsonrpc': '2.0', 'method': method, 'params': params or {}}
        if msg_id is not None:
            body['id'] = msg_id
        return self.client.post(url or self.url, json.dumps(body), content_type='application/json',
                                HTTP_AUTHORIZATION=f'Bearer {token or self.token}',
                                HTTP_ACCEPT='application/json, text/event-stream')

    def call(self, tool, /, _token=None, **arguments):
        result = self.rpc('tools/call', {'name': tool, 'arguments': arguments}, token=_token).json()['result']
        return result

    def ok(self, tool, /, **arguments):
        result = self.call(tool, **arguments)
        self.assertFalse(result.get('isError'), result['content'][0]['text'])
        return result.get('structuredContent', result['content'][0]['text'])

    def create_book(self, **extra):
        return self.ok('create_book', name='Практикум', author='Иванов И.И.', year=2026,
                       faculty_id=self.facultet.pk, annotation='Для студентов.', **extra)

    def test_requires_valid_token(self):
        self.assertEqual(self.client.post(self.url, '{}', content_type='application/json').status_code, 401)
        self.assertEqual(self.rpc('ping', token='wrong').status_code, 401)
        ApiToken.objects.update(is_active=False)
        self.assertEqual(self.rpc('ping').status_code, 401)

    def test_protocol(self):
        init = self.rpc('initialize', {'protocolVersion': '2025-06-18', 'capabilities': {},
                                       'clientInfo': {'name': 't', 'version': '1'}}).json()
        self.assertEqual(init['result']['protocolVersion'], '2025-06-18')
        self.assertIn('tools', init['result']['capabilities'])
        self.assertIn('get_formatting_guide', init['result']['instructions'])
        self.assertEqual(self.rpc('notifications/initialized', msg_id=None).status_code, 202)
        names = [t['name'] for t in self.rpc('tools/list').json()['result']['tools']]
        self.assertIn('create_book', names)
        self.assertEqual(self.rpc('nope').json()['error']['code'], -32601)
        self.assertEqual(self.rpc('tools/call', {'name': 'nope'}).json()['error']['code'], -32602)
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_token_in_url(self):
        url = reverse('books:mcp_with_token', args=[self.token])
        response = self.client.post(url, json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}),
                                    content_type='application/json')
        self.assertEqual(response.json()['result'], {})

    def test_build_and_publish_book(self):
        book = self.create_book(edition_type='Лабораторный практикум', reviewers='Петров П.П.')
        book_id = book['book_id']
        self.assertFalse(book['published'])
        self.assertEqual(self.client.get(f'/book/{book_id}/').status_code, 404)

        image = self.ok('upload_image', book_id=book_id, filename='Рисунок 1.png', data_base64=PNG_1PX)
        self.assertTrue(image['url'].startswith(f'/media/web_books/{book_id}/'))
        cover = self.ok('upload_image', book_id=book_id, filename='обложка.png', data_base64=PNG_1PX, as_cover=True)
        self.assertTrue(cover['url'].startswith('/media/upload/'))

        html = (f'<section class="wb-lab"><span class="wb-lab-label">Лабораторная работа 1.1</span>'
                f'<h2>Влажность</h2><img src="{image["url"]}" alt="x" onerror="alert(1)"></section>'
                '<script>alert(1)</script><p style="color:red">Текст</p>')
        first = self.ok('add_chapter', book_id=book_id, title='Глава Б', html=html)
        self.ok('add_chapter', book_id=book_id, title='Глава А', html='<p>Введение</p>', position=1)
        stored = self.ok('get_chapter', chapter_id=first['chapter_id'])['html']
        self.assertNotIn('<script', stored)
        self.assertNotIn('onerror', stored)
        self.assertNotIn('style=', stored)
        self.assertIn('class="wb-lab"', stored)

        info = self.ok('get_book', book_id=book_id)
        self.assertEqual([c['title'] for c in info['chapters']], ['Глава А', 'Глава Б'])
        self.assertEqual(info['reviewers'], 'Петров П.П.')

        published = self.ok('publish_book', book_id=book_id)
        self.assertTrue(published['published'])
        self.assertTrue(published['url'].startswith('https://book.ukgu.kz/book/'))
        page = self.client.get(f'/book/{book_id}/')
        self.assertContains(page, 'Лабораторный практикум')
        self.assertContains(page, 'Глава А')
        self.assertEqual(Book.objects.get(pk=book_id).created_by, self.worker)

    def test_cannot_touch_other_peoples_or_zip_books(self):
        book_id = self.create_book()['book_id']
        other_token = self.make_token(self.other)
        result = self.call('add_chapter', _token=other_token, book_id=book_id, title='x', html='<p>x</p>')
        self.assertTrue(result['isError'])
        zip_book = MediaTestCase.create_book(self, mobile_zip=make_zip({'index.html': 'x'}))
        self.assertTrue(self.call('update_book', book_id=zip_book.pk, name='x')['isError'])
        self.assertEqual(Book.objects.get(pk=zip_book.pk).name, 'Книга')

    def test_find_books(self):
        self.create_book()
        MediaTestCase.create_book(self, name='Высшая МАТЕМАТИКА')
        draft = MediaTestCase.create_book(self, name='Чужой черновик', is_published=False)
        found = self.ok('find_books', query='математика')['books']
        self.assertEqual([b['name'] for b in found], ['Высшая МАТЕМАТИКА'])
        self.assertFalse(found[0]['editable'])
        names = [b['name'] for b in self.ok('find_books')['books']]
        self.assertIn('Практикум', names)
        self.assertNotIn(draft.name, names)

    def test_bad_arguments_are_reported_to_claude(self):
        result = self.call('create_book', name='Без автора')
        self.assertTrue(result['isError'])
        self.assertIn('author', result['content'][0]['text'])
        self.assertTrue(self.call('create_book', name='x', author='y', year=2026, annotation='z', faculty_id=999)['isError'])
        book_id = self.create_book()['book_id']
        self.assertTrue(self.call('upload_image', book_id=book_id, data_base64='bm90IGFuIGltYWdl')['isError'])
        self.assertTrue(self.call('publish_book', book_id=book_id)['isError'])

    def test_batch_request(self):
        body = [{'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}, {'jsonrpc': '2.0', 'method': 'notifications/initialized'}]
        response = self.client.post(self.url, json.dumps(body), content_type='application/json',
                                    HTTP_AUTHORIZATION=f'Bearer {self.token}')
        self.assertEqual(len(response.json()), 1)

    def test_admin_shows_new_token_once(self):
        admin_user = get_user_model().objects.create_superuser('boss', 'b@example.com', 'x')
        self.client.force_login(admin_user)
        response = self.client.post(reverse('admin:main_app_apitoken_add'),
                                    {'name': 'Ассистент', 'user': self.worker.pk, 'is_active': 'on'}, follow=True)
        created = ApiToken.objects.get(name='Ассистент')
        shown = [str(m) for m in response.context['messages']]
        raw = re.search(r'Токен: <code>([^<]+)</code>', shown[0]).group(1)
        self.assertEqual(ApiToken.authenticate(raw), created)
        self.assertNotIn(raw, created.token_hash)
        created.refresh_from_db()
        self.assertIsNotNone(created.last_used_at)


class AdminTests(MediaTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(
            get_user_model().objects.create_superuser('admin', 'admin@example.com', 'password')
        )

    def test_admin_pages_open(self):
        book = self.create_book()
        chapter = Chapter.objects.create(book=book, title='Глава 1')
        for url in [
            reverse('admin:index'),
            reverse('admin:main_app_book_changelist'),
            reverse('admin:main_app_book_add'),
            reverse('admin:main_app_dailyvisits_changelist'),
            reverse('admin:main_app_book_change', args=[book.pk]),
            reverse('admin:main_app_chapter_change', args=[chapter.pk]),
        ]:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_replacing_zip_through_admin_form(self):
        book = self.create_book(mobile_zip=make_zip({'index.html': 'версия 1'}))
        form = self.client.get(reverse('admin:main_app_book_change', args=[book.pk])).context['adminform'].form
        data = {
            'name': book.name, 'author': book.author, 'year': book.year,
            'facultet': book.facultet_id, 'number': book.number, 'annotation': book.annotation,
            'mobile_zip': make_zip({'index.html': 'версия 2'}),
            'chapters-TOTAL_FORMS': 0, 'chapters-INITIAL_FORMS': 0,
            'chapters-MIN_NUM_FORMS': 0, 'chapters-MAX_NUM_FORMS': 1000,
        }
        self.assertIn('mobile_zip', form.fields)
        response = self.client.post(reverse('admin:main_app_book_change', args=[book.pk]), data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.read_index(book), 'версия 2')

    def test_virtual_lab_accepts_only_html(self):
        url = reverse('admin:main_app_virtuallab_add')
        self.assertEqual(self.client.get(url).status_code, 200)
        data = {'title': 'Тема', 'order': 0, 'is_published': 'on'}
        self.client.post(url, {**data, 'html_file': SimpleUploadedFile('lab.exe', b'x')})
        self.assertEqual(VirtualLab.objects.count(), 0)
        self.client.post(url, {**data, 'html_file': SimpleUploadedFile('lab.html', b'<p>x</p>')})
        self.assertEqual(VirtualLab.objects.count(), 1)
        self.assertContains(self.client.get(reverse('admin:main_app_virtuallab_changelist')), 'Открыть')

    def test_anonymous_cannot_upload_summernote_attachment(self):
        self.client.logout()
        response = self.client.post(
            '/summernote/upload_attachment/',
            {'files': SimpleUploadedFile('a.png', b'x', content_type='image/png')},
        )
        self.assertNotEqual(response.status_code, 200)
