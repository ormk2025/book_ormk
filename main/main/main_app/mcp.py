"""MCP-сервер электронной библиотеки: Claude создаёт и публикует веб-книги.

Протокол: Model Context Protocol, транспорт Streamable HTTP без потоковых ответов
(каждый POST получает один JSON-ответ). Доступ — по токену сотрудника (ApiToken):
в заголовке «Authorization: Bearer <токен>» или в адресе /mcp/<токен>/.
"""
import base64
import binascii
import io
import json
import uuid

import bleach
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Max, Q
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.utils.text import slugify
from django.views.decorators.csrf import csrf_exempt
from PIL import Image, UnidentifiedImageError

from .catalog import normalize
from .models import ApiToken, Book, BookElement, Chapter, Facultet

SERVER_INFO = {'name': 'book-ukgu', 'title': 'Электронная библиотека ЮКУ', 'version': '1.0.0'}
PROTOCOL_VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
MAX_REQUEST_BYTES = 25 * 1024 * 1024
MAX_IMAGE_BYTES = 10 * 1024 * 1024
IMAGE_FORMATS = {'PNG': 'png', 'JPEG': 'jpg', 'GIF': 'gif', 'WEBP': 'webp'}

ALLOWED_TAGS = [
    'p', 'br', 'hr', 'h2', 'h3', 'h4', 'strong', 'b', 'em', 'i', 'u', 's', 'sub', 'sup', 'small', 'mark',
    'ul', 'ol', 'li', 'dl', 'dt', 'dd', 'div', 'span', 'section', 'figure', 'figcaption', 'blockquote',
    'table', 'caption', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'img', 'a', 'code', 'pre',
]
ALLOWED_ATTRIBUTES = {
    '*': ['class', 'id', 'title', 'lang'],
    'a': ['href', 'target', 'rel'],
    'img': ['src', 'alt', 'width', 'height', 'loading'],
    'th': ['colspan', 'rowspan', 'scope'],
    'td': ['colspan', 'rowspan'],
    'ol': ['start', 'type'],
}

INSTRUCTIONS = """Сервер электронной библиотеки ЮКУ им. М.Ауэзова (book.ukgu.kz).
Через него из документа преподавателя (обычно Word) собирается веб-книга: титульный лист,
главы с оформленными лабораторными и практическими работами, публикация на сайте.
Перед первой книгой вызови get_formatting_guide и следуй ему: там порядок работы и
разметка блоков, без неё книга будет оформлена неправильно."""

FORMATTING_GUIDE = """# Как собрать веб-книгу

## Порядок работы
1. Прочитай документ целиком. Определи: название, авторов, вид издания, факультет, кафедру,
   год, аннотацию и, если они есть в документе, рекомендацию к изданию, рецензентов, УДК, ББК, ISBN.
2. list_faculties — найди id факультета. find_books — проверь, нет ли уже такой книги.
3. create_book — книга создаётся черновиком, студенты её не видят.
4. Для каждого крупного раздела документа — add_chapter (по порядку). Картинки из документа
   загрузи через upload_image и вставь полученный url в <img src>. Обложку — upload_image с as_cover=true.
5. get_book — проверь, что все главы на месте и ничего не пропущено.
6. publish_book — публикация. Пришли пользователю ссылку на книгу.

## Главные правила
- Текст автора переноси полностью и дословно. Не сокращай, не пересказывай, не добавляй своё.
  Явные опечатки не исправляй молча — перечисли их пользователю в конце.
- Язык книги — язык документа (русский, казахский или английский).
- Если данных для титульного листа нет в документе, не придумывай их: оставь поле пустым
  и скажи пользователю, что нужно заполнить.
- Название главы передаётся отдельно (title), в html его не повторяй. Не используй h1.
- Главы нумеруются автоматически по порядку. Номера из документа («1.», «2.3.») в title не пиши.
- Нумерация работ внутри главы: «Лабораторная работа N.M», где N — номер главы по порядку,
  M — номер работы в главе.

## Разметка html главы
Обычный текст — <p>. Разделы главы — <h2> (попадают в оглавление), подразделы — <h3>.
Списки — <ul>/<ol>. Таблицы — внутри <figure class="wb-table">, подпись в <figcaption>,
заголовок таблицы в <thead>. Нижние и верхние индексы — <sub>/<sup> или символы ₀₁₂ ²³.

Готовые блоки (используй именно эти классы):

Лабораторная, практическая работа или эксперимент — обёртка с меткой и заголовком:
<section class="wb-lab">
  <span class="wb-lab-label">Лабораторная работа 2.1</span>
  <h2>Определение влажности муки</h2>
  ... содержимое работы ...
</section>
(для практической — «Практическая работа 2.1», для опыта — «Эксперимент 2.1»)

Метод и цель:
<dl class="wb-meta"><div><dt>Метод</dt><dd>высушивание</dd></div><div><dt>Цель</dt><dd>...</dd></div></dl>

Оборудование и материалы:
<div class="wb-box wb-equipment"><h4>Необходимое оборудование и материалы</h4><ul><li>Весы</li></ul></div>

Ход работы (шаги нумеруются кружками):
<div class="wb-box wb-steps"><h4>Порядок проведения работы</h4><ol><li>Взвешивают 5 г муки</li></ol></div>

Формула с пояснением:
<div class="wb-formula"><div class="wb-formula-expr">W = (m₁ − m₂) / (m₁ − m₀) × 100</div>
<dl class="wb-where"><dt>W</dt><dd>влажность, %</dd><dt>m₀</dt><dd>масса бюксы, г</dd></dl></div>

Выноски (первым идёт <b> с заголовком):
<div class="wb-callout wb-result"><b>Результат</b>текст</div>      — результат, вывод
<div class="wb-callout wb-norm"><b>Норматив</b>текст</div>         — норма, требование стандарта
<div class="wb-callout wb-note"><b>Примечание</b>текст</div>       — пояснение, подсказка
<div class="wb-callout wb-warning"><b>Техника безопасности</b>текст</div> — предупреждение

Контрольные вопросы: <h2>Контрольные вопросы</h2><ol class="wb-questions"><li>...</li></ol>
Список литературы — отдельной главой: <ol class="wb-refs"><li>...</li></ol>
Картинка: <figure><img src="URL из upload_image" alt="описание"><figcaption>Рисунок 1 — подпись</figcaption></figure>

Скрипты, стили (style) и внешние файлы удаляются сервером.
"""


class ToolError(Exception):
    """Ошибка, которую должен увидеть и исправить Claude."""


def site_url(path):
    return settings.SITE_URL.rstrip('/') + path


def sanitize(html):
    return bleach.clean(
        html or '', tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRIBUTES,
        protocols=['http', 'https', 'mailto'], strip=True, strip_comments=True,
    )


def get_arg(args, name, kind=str, required=False, default=None):
    value = args.get(name, default)
    if value is None or value == '':
        if required:
            raise ToolError(f'Не передан обязательный параметр «{name}».')
        return default
    try:
        if kind is bool:
            return value if isinstance(value, bool) else str(value).lower() in ('1', 'true', 'yes')
        return kind(value)
    except (TypeError, ValueError):
        raise ToolError(f'Параметр «{name}» должен быть типа {kind.__name__}.')


def editable_book(token, book_id):
    book = Book.objects.filter(pk=book_id).first()
    if not book:
        raise ToolError(f'Книга {book_id} не найдена.')
    if book.mobile_zip:
        raise ToolError('Это ZIP-книга, её нельзя менять через MCP.')
    if book.created_by_id != token.user_id and not token.user.is_superuser:
        raise ToolError('Эту книгу создал другой сотрудник: менять можно только свои книги.')
    return book


def editable_chapter(token, chapter_id):
    chapter = Chapter.objects.select_related('book').filter(pk=chapter_id).first()
    if not chapter:
        raise ToolError(f'Глава {chapter_id} не найдена.')
    editable_book(token, chapter.book_id)
    return chapter


def book_links(book):
    return {
        'url': site_url(reverse('books:book_detail', args=[book.pk])),
        'full_book_url': site_url(reverse('books:book_full', args=[book.pk])),
    }


def book_summary(book):
    return {
        'book_id': book.pk, 'name': book.name, 'author': book.author, 'year': book.year,
        'published': book.is_published, 'chapters': book.chapters.count(), **book_links(book),
    }


BOOK_FIELDS = {
    'name': (str, 'Название книги.'),
    'author': (str, 'Авторы, как на титульном листе: «Иванов И.И., Петров П.П.».'),
    'year': (int, 'Год издания.'),
    'faculty_id': (int, 'id факультета из list_faculties.'),
    'annotation': (str, 'Аннотация: 2–5 предложений, для кого и о чём книга.'),
    'edition_type': (str, 'Вид издания: «Учебное пособие», «Лабораторный практикум», «Методические указания»…'),
    'department': (str, 'Кафедра, без слова «кафедра».'),
    'specialty_code': (str, 'Шифры образовательных программ через запятую, например «6B07210, 6B07215».'),
    'city': (str, 'Город издания. По умолчанию Шымкент.'),
    'approval': (str, 'Текст «Рекомендовано к изданию…», если он есть в документе.'),
    'reviewers': (str, 'Рецензенты, каждый с новой строки: «ФИО, степень, должность».'),
    'udk': (str, 'УДК.'),
    'bbk': (str, 'ББК.'),
    'isbn': (str, 'ISBN.'),
}
MODEL_FIELD = {'faculty_id': 'facultet_id'}


def apply_book_fields(book, args, required=()):
    for name, (kind, _) in BOOK_FIELDS.items():
        value = get_arg(args, name, kind, required=name in required)
        if value is None:
            continue
        if name == 'faculty_id' and not Facultet.objects.filter(pk=value).exists():
            raise ToolError(f'Факультет {value} не найден, посмотри list_faculties.')
        if kind is str:
            value = value.strip()
        setattr(book, MODEL_FIELD.get(name, name), value)


def write_chapter_html(chapter, html):
    chapter.elements.all().delete()
    BookElement.objects.create(chapter=chapter, content=sanitize(html), order=1)


# ---------------------------------------------------------------- инструменты

def tool_get_formatting_guide(token, args):
    return FORMATTING_GUIDE


def tool_list_faculties(token, args):
    return {'faculties': [{'id': f.pk, 'name': f.name} for f in Facultet.objects.order_by('name')]}


def tool_find_books(token, args):
    query = get_arg(args, 'query', default='')
    limit = min(get_arg(args, 'limit', int, default=20), 50)
    books = Book.objects.filter(Q(is_published=True) | Q(created_by=token.user)).order_by('-id')
    words = normalize(query).split()
    # Фильтр в Python: SQLite сравнивает без учёта регистра только латиницу
    books = [b for b in books if all(w in normalize(f'{b.name} {b.author}') for w in words)]
    return {'books': [
        {**book_summary(b), 'editable': not b.mobile_zip and (b.created_by_id == token.user_id or token.user.is_superuser)}
        for b in books[:limit]
    ]}


def tool_create_book(token, args):
    book = Book(created_by=token.user, is_published=False, number=0)
    apply_book_fields(book, args, required=('name', 'author', 'year', 'faculty_id', 'annotation'))
    with transaction.atomic():
        book.number = (Book.objects.aggregate(m=Max('number'))['m'] or 0) + 1
        book.save()
    return {**book_summary(book), 'registration_number': book.number,
            'note': 'Книга создана черновиком. Добавь главы через add_chapter, затем publish_book.'}


def tool_update_book(token, args):
    book = editable_book(token, get_arg(args, 'book_id', int, required=True))
    apply_book_fields(book, args)
    book.save()
    return book_summary(book)


def tool_get_book(token, args):
    book = editable_book(token, get_arg(args, 'book_id', int, required=True))
    data = book_summary(book)
    data.update({name: getattr(book, MODEL_FIELD.get(name, name)) for name in BOOK_FIELDS})
    data['cover'] = site_url(book.title_image.url) if book.title_image else None
    data['chapters'] = [
        {'chapter_id': c.pk, 'number': n, 'title': c.title,
         'html_length': sum(len(e.content) for e in c.elements.all())}
        for n, c in enumerate(book.chapters.prefetch_related('elements'), start=1)
    ]
    return data


def tool_add_chapter(token, args):
    book = editable_book(token, get_arg(args, 'book_id', int, required=True))
    title = get_arg(args, 'title', required=True).strip()
    html = get_arg(args, 'html', required=True)
    position = get_arg(args, 'position', int)
    with transaction.atomic():
        chapters = list(book.chapters.all())
        if position is None or position > len(chapters):
            position = len(chapters) + 1
        position = max(1, position)
        for index, existing in enumerate(chapters, start=1):
            new_order = index if index < position else index + 1
            if existing.order != new_order:
                Chapter.objects.filter(pk=existing.pk).update(order=new_order)
        chapter = Chapter.objects.create(book=book, title=title, order=position)
        write_chapter_html(chapter, html)
    return {'chapter_id': chapter.pk, 'number': position,
            'url': site_url(reverse('books:chapter_detail', args=[chapter.pk]))}


def tool_get_chapter(token, args):
    chapter = editable_chapter(token, get_arg(args, 'chapter_id', int, required=True))
    return {'chapter_id': chapter.pk, 'book_id': chapter.book_id, 'title': chapter.title,
            'html': '\n'.join(e.content for e in chapter.elements.all())}


def tool_update_chapter(token, args):
    chapter = editable_chapter(token, get_arg(args, 'chapter_id', int, required=True))
    title = get_arg(args, 'title')
    html = get_arg(args, 'html')
    with transaction.atomic():
        if title:
            chapter.title = title.strip()
            chapter.save(update_fields=['title'])
        if html is not None:
            write_chapter_html(chapter, html)
    return {'chapter_id': chapter.pk, 'url': site_url(reverse('books:chapter_detail', args=[chapter.pk]))}


def tool_delete_chapter(token, args):
    chapter = editable_chapter(token, get_arg(args, 'chapter_id', int, required=True))
    book = chapter.book
    with transaction.atomic():
        chapter.delete()
        for index, rest in enumerate(book.chapters.all(), start=1):
            Chapter.objects.filter(pk=rest.pk).update(order=index)
    return {'deleted': True, 'chapters_left': book.chapters.count()}


def tool_upload_image(token, args):
    book = editable_book(token, get_arg(args, 'book_id', int, required=True))
    filename = get_arg(args, 'filename', default='image')
    try:
        data = base64.b64decode(get_arg(args, 'data_base64', required=True), validate=True)
    except (binascii.Error, ValueError):
        raise ToolError('data_base64 — не корректный base64.')
    if len(data) > MAX_IMAGE_BYTES:
        raise ToolError('Картинка больше 10 МБ, уменьши её.')
    try:
        with Image.open(io.BytesIO(data)) as image:
            kind = image.format
            image.verify()
    except (UnidentifiedImageError, OSError):
        raise ToolError('Это не картинка или файл повреждён. Подходят PNG, JPEG, GIF, WEBP.')
    if kind not in IMAGE_FORMATS:
        raise ToolError(f'Формат {kind} не поддерживается. Подходят PNG, JPEG, GIF, WEBP.')
    stem = slugify(filename.rsplit('.', 1)[0], allow_unicode=True)[:40] or 'image'
    name = f'{stem}-{uuid.uuid4().hex[:8]}.{IMAGE_FORMATS[kind]}'
    if get_arg(args, 'as_cover', bool, default=False):
        book.title_image.save(name, ContentFile(data), save=True)
        path = book.title_image.url
    else:
        path = default_storage.url(default_storage.save(f'web_books/{book.pk}/{name}', ContentFile(data)))
    return {'url': path, 'absolute_url': site_url(path)}


def tool_publish_book(token, args):
    book = editable_book(token, get_arg(args, 'book_id', int, required=True))
    published = get_arg(args, 'published', bool, default=True)
    if published and not book.chapters.exists():
        raise ToolError('В книге нет глав: публиковать нечего.')
    book.is_published = published
    book.save(update_fields=['is_published'])
    return book_summary(book)


def schema(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


def str_prop(description):
    return {'type': 'string', 'description': description}


def int_prop(description):
    return {'type': 'integer', 'description': description}


def book_properties():
    return {name: (int_prop if kind is int else str_prop)(text) for name, (kind, text) in BOOK_FIELDS.items()}


READ_ONLY = {'readOnlyHint': True, 'openWorldHint': False}
WRITE = {'readOnlyHint': False, 'destructiveHint': False, 'openWorldHint': False}

TOOLS = {
    'get_formatting_guide': (tool_get_formatting_guide, 'Правила сборки книги и HTML-разметка блоков. Вызови перед первой книгой.', schema({}), READ_ONLY),
    'list_faculties': (tool_list_faculties, 'Список факультетов с id.', schema({}), READ_ONLY),
    'find_books': (tool_find_books, 'Поиск книг по названию и автору: опубликованные и свои черновики.', schema({
        'query': str_prop('Слова из названия или фамилия автора.'), 'limit': int_prop('Сколько вернуть, до 50.'),
    }), READ_ONLY),
    'create_book': (tool_create_book, 'Создаёт веб-книгу черновиком с данными титульного листа.',
                    schema(book_properties(), ['name', 'author', 'year', 'faculty_id', 'annotation']), WRITE),
    'update_book': (tool_update_book, 'Меняет данные титульного листа своей книги. Передавай только то, что меняется.',
                    schema({'book_id': int_prop('id книги.'), **book_properties()}, ['book_id']), WRITE),
    'get_book': (tool_get_book, 'Данные своей книги и список её глав.', schema({'book_id': int_prop('id книги.')}, ['book_id']), READ_ONLY),
    'add_chapter': (tool_add_chapter, 'Добавляет главу в конец книги или на позицию position.', schema({
        'book_id': int_prop('id книги.'), 'title': str_prop('Название главы без номера.'),
        'html': str_prop('Содержимое главы в разметке из get_formatting_guide.'),
        'position': int_prop('Номер места, начиная с 1. Без него — в конец.'),
    }, ['book_id', 'title', 'html']), WRITE),
    'get_chapter': (tool_get_chapter, 'Название и HTML главы своей книги.', schema({'chapter_id': int_prop('id главы.')}, ['chapter_id']), READ_ONLY),
    'update_chapter': (tool_update_chapter, 'Заменяет название и/или весь HTML главы.', schema({
        'chapter_id': int_prop('id главы.'), 'title': str_prop('Новое название.'), 'html': str_prop('Новый HTML целиком.'),
    }, ['chapter_id']), WRITE),
    'delete_chapter': (tool_delete_chapter, 'Удаляет главу своей книги.', schema({'chapter_id': int_prop('id главы.')}, ['chapter_id']),
                       {'readOnlyHint': False, 'destructiveHint': True, 'openWorldHint': False}),
    'upload_image': (tool_upload_image, 'Загружает картинку для книги (PNG, JPEG, GIF, WEBP до 10 МБ). Возвращает url для <img src>.', schema({
        'book_id': int_prop('id книги.'), 'filename': str_prop('Имя файла, например «рисунок-1.png».'),
        'data_base64': str_prop('Содержимое файла в base64.'),
        'as_cover': {'type': 'boolean', 'description': 'true — сделать обложкой книги.'},
    }, ['book_id', 'data_base64']), WRITE),
    'publish_book': (tool_publish_book, 'Публикует книгу (или снимает с публикации при published=false).', schema({
        'book_id': int_prop('id книги.'), 'published': {'type': 'boolean', 'description': 'По умолчанию true.'},
    }, ['book_id']), WRITE),
}


# ---------------------------------------------------------------- протокол

def rpc_error(msg_id, code, message):
    return {'jsonrpc': '2.0', 'id': msg_id, 'error': {'code': code, 'message': message}}


def call_tool(token, params):
    name = params.get('name')
    if name not in TOOLS:
        return None
    func = TOOLS[name][0]
    args = params.get('arguments') or {}
    try:
        result = func(token, args)
    except ToolError as error:
        return {'content': [{'type': 'text', 'text': str(error)}], 'isError': True}
    if isinstance(result, str):
        return {'content': [{'type': 'text', 'text': result}]}
    return {'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False, indent=1)}],
            'structuredContent': result}


def handle_message(token, message):
    if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
        return rpc_error(None, -32600, 'Invalid Request')
    msg_id = message.get('id')
    method = message.get('method')
    if method is None or msg_id is None:  # ответы клиента и уведомления
        return None
    params = message.get('params') or {}
    if method == 'initialize':
        requested = params.get('protocolVersion')
        return {'jsonrpc': '2.0', 'id': msg_id, 'result': {
            'protocolVersion': requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[1],
            'capabilities': {'tools': {'listChanged': False}},
            'serverInfo': SERVER_INFO,
            'instructions': INSTRUCTIONS,
        }}
    if method == 'ping':
        return {'jsonrpc': '2.0', 'id': msg_id, 'result': {}}
    if method == 'tools/list':
        return {'jsonrpc': '2.0', 'id': msg_id, 'result': {'tools': [
            {'name': name, 'description': description, 'inputSchema': input_schema, 'annotations': hints}
            for name, (_, description, input_schema, hints) in TOOLS.items()
        ]}}
    if method == 'tools/call':
        result = call_tool(token, params)
        if result is None:
            return rpc_error(msg_id, -32602, f'Unknown tool: {params.get("name")}')
        return {'jsonrpc': '2.0', 'id': msg_id, 'result': result}
    return rpc_error(msg_id, -32601, f'Method not found: {method}')


def bearer_token(request):
    header = request.META.get('HTTP_AUTHORIZATION', '')
    return header[7:].strip() if header.lower().startswith('bearer ') else ''


@csrf_exempt
def endpoint(request, token=None):
    if request.method != 'POST':
        response = HttpResponse(status=405)
        response['Allow'] = 'POST'
        return response
    api_token = ApiToken.authenticate(token or bearer_token(request))
    if not api_token:
        response = JsonResponse({'error': 'Нужен действующий токен: выдаётся в админке сайта.'}, status=401)
        response['WWW-Authenticate'] = 'Bearer'
        return response
    if int(request.META.get('CONTENT_LENGTH') or 0) > MAX_REQUEST_BYTES:
        return JsonResponse(rpc_error(None, -32600, 'Запрос больше 25 МБ'), status=413)
    try:
        payload = json.loads(request.read(MAX_REQUEST_BYTES + 1))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse(rpc_error(None, -32700, 'Parse error'), status=400)

    if isinstance(payload, list):
        replies = [reply for reply in (handle_message(api_token, m) for m in payload) if reply]
        return JsonResponse(replies, safe=False, json_dumps_params={'ensure_ascii': False}) if replies else HttpResponse(status=202)
    reply = handle_message(api_token, payload)
    if reply is None:
        return HttpResponse(status=202)
    return JsonResponse(reply, json_dumps_params={'ensure_ascii': False})
