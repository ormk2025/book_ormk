"""Поиск и фильтры каталога книг.

SQLite сравнивает без учёта регистра только латиницу, поэтому «Математика» не находила
«математика». Книг немного, так что поиск выполняется в Python по нормализованному тексту.
"""
import re

# Кириллические буквы, которые выглядят как латинские: в шифрах специальностей
# встречаются и «6В061», и «6B061».
LOOKALIKES = str.maketrans('авекмнорстух', 'abekmhopctyx')
CODE_SEPARATORS = re.compile(r'[,;/\s]+')

FIELDS = {
    'all': ('Все поля', ('name', 'author', 'specialty_code', 'year', 'number')),
    'name': ('Название', ('name',)),
    'author': ('Автор', ('author',)),
    'specialty': ('Шифр специальности', ('specialty_code',)),
    'year': ('Год', ('year',)),
    'number': ('Рег. номер', ('number',)),
}


def normalize(value):
    return str(value if value is not None else '').casefold().replace('ё', 'е').translate(LOOKALIKES)


def specialty_codes(book):
    """Шифры специальностей книги, например {'6B061'}. Пустое множество, если шифров нет."""
    tokens = CODE_SEPARATORS.split(normalize(book.specialty_code))
    return {token.upper() for token in tokens if any(ch.isdigit() for ch in token)}


def is_for_all_specialties(book):
    """«Для всех образовательных программ» и подобные: текст есть, шифров нет."""
    return bool((book.specialty_code or '').strip()) and not specialty_codes(book)


def matches(book, words, field):
    text = ' '.join(normalize(getattr(book, name)) for name in FIELDS[field][1])
    return all(word in text for word in words)


def filter_books(books, query='', field='all', specialty=''):
    books = list(books)
    words = normalize(query).split()
    if field not in FIELDS:
        field = 'all'
    if words:
        books = [book for book in books if matches(book, words, field)]
    if specialty:
        code = normalize(specialty).upper()
        books = [
            book for book in books
            if code in specialty_codes(book) or is_for_all_specialties(book)
        ]
    return books


def all_specialty_codes(books):
    return sorted(set().union(*(specialty_codes(book) for book in books)))
