"""Подготовка содержимого веб-книги к показу: оглавление и якоря разделов."""
import re

from django.utils.html import strip_tags
from django.utils.safestring import mark_safe

HEADING = re.compile(r'<h([23])((?:\s[^>]*)?)>(.*?)</h\1>', re.IGNORECASE | re.DOTALL)
HEADING_ID = re.compile(r'\sid\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)


def prepare_chapter(chapter, number):
    """HTML главы с id у заголовков h2/h3 и список этих заголовков для оглавления."""
    html = '\n'.join(element.content for element in chapter.elements.all())
    headings = []

    def add_anchor(match):
        level, attrs, text = match.groups()
        existing = HEADING_ID.search(attrs)
        anchor = existing.group(1) if existing else f'c{number}-s{len(headings) + 1}'
        headings.append({'level': int(level), 'title': strip_tags(text).strip(), 'anchor': anchor})
        if existing:
            return match.group(0)
        return f'<h{level}{attrs} id="{anchor}">{text}</h{level}>'

    html = HEADING.sub(add_anchor, html)
    return mark_safe(html), headings


def book_contents(book):
    contents = []
    for number, chapter in enumerate(book.chapters.prefetch_related('elements'), start=1):
        html, headings = prepare_chapter(chapter, number)
        contents.append({'chapter': chapter, 'number': number, 'html': html, 'headings': headings})
    return contents
