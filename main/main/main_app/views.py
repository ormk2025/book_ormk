from django.db import DatabaseError
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render, get_object_or_404
from django.utils.encoding import iri_to_uri
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from django.urls import reverse
from . import catalog, stats, webbook
from .models import Facultet, Book, VideoLecture, Chapter, VirtualLab


def index(request):
    # Старые ссылки вида /?q=... ведут на каталог с поиском
    if request.GET.get('q'):
        return redirect(f"{reverse('books:all_books')}?{request.GET.urlencode()}")
    return render(request, 'index.html', {
        'facultets': Facultet.objects.all(),
        'books': Book.objects.filter(last_book=True, is_published=True),
        'total_books': Book.objects.filter(is_published=True).count(),
        'search_fields': catalog.FIELDS,
    })


def all_books(request):
    facultets = Facultet.objects.all()
    query = request.GET.get('q', '').strip()
    field = request.GET.get('field', 'all')
    facultet = request.GET.get('facultet', '')
    year = request.GET.get('year', '')
    specialty = request.GET.get('specialty', '')

    all_qs = Book.objects.filter(is_published=True).select_related('facultet').order_by('name')
    books = all_qs
    if facultet.isdigit():
        books = books.filter(facultet_id=facultet)
    if year.isdigit():
        books = books.filter(year=year)
    books = catalog.filter_books(books, query, field, specialty)

    return render(request, 'all_books.html', {
        'facultets': facultets,
        'books': books,
        'total_books': all_qs.count(),
        'years': all_qs.order_by('-year').values_list('year', flat=True).distinct(),
        'specialties': catalog.all_specialty_codes(all_qs),
        'search_fields': catalog.FIELDS,
        'f': {'q': query, 'field': field, 'facultet': facultet, 'year': year, 'specialty': specialty},
        'filtered': any([query, facultet, year, specialty]),
    })


def about(request):
    return render(request, 'about.html', {'facultets': Facultet.objects.all()})


def faculty_books(request, facultet_id):
    facultet = get_object_or_404(Facultet, id=facultet_id)
    books = Book.objects.filter(facultet=facultet, is_published=True)
    facultets = Facultet.objects.all()
    return render(request, 'faculty_books.html', {
        'facultets': facultets,
        'facultet': facultet,
        'books': books
    })


def book_detail(request, book_id):
    book = get_object_or_404(Book.visible_to(request.user), id=book_id)
    facultets = Facultet.objects.all()

    if book.is_web_book:
        return render(request, 'book_detail_web.html', {
            'book': book,
            'facultets': facultets,
            'chapters': webbook.book_contents(book),
        })

    index_html_path = book.get_index_html_path()
    return render(request, 'book_detail.html', {
        'book': book,
        'facultets': facultets,
        'index_html_path': index_html_path
    })


def chapter_detail(request, chapter_id):
    chapter = get_object_or_404(Chapter, id=chapter_id, book__in=Book.visible_to(request.user))
    book = chapter.book
    contents = webbook.book_contents(book)
    idx = next(i for i, item in enumerate(contents) if item['chapter'].id == chapter.id)
    response = render(request, 'chapter_detail.html', {
        'book': book,
        'chapter': chapter,
        'number': idx + 1,
        'chapters': contents,
        'content': contents[idx]['html'],
        'facultets': Facultet.objects.all(),
        'prev_chapter': contents[idx - 1]['chapter'] if idx > 0 else None,
        'next_chapter': contents[idx + 1]['chapter'] if idx + 1 < len(contents) else None,
    })
    if book.is_published:
        stats.count_reader(request, response, book, path='/chapter/')
    return response


def book_full(request, book_id):
    """Вся веб-книга на одной странице: для чтения подряд и печати в PDF."""
    book = get_object_or_404(Book.visible_to(request.user), id=book_id)
    contents = webbook.book_contents(book)
    if not contents:
        raise Http404
    return render(request, 'book_full.html', {'book': book, 'chapters': contents})




def video_lectures(request):
    
    videos = VideoLecture.objects.all().order_by('-id')

    return render(request, 'video_lectures.html', {
        
        'videos': videos
    })


def virtual_labs(request):
    return render(request, 'virtual_labs.html', {
        'facultets': Facultet.objects.all(),
        'labs': VirtualLab.objects.filter(is_published=True),
    })


def virtual_lab_detail(request, lab_id):
    lab = get_object_or_404(VirtualLab, id=lab_id, is_published=True)
    return render(request, 'virtual_lab_detail.html', {'lab': lab})


@never_cache
@require_GET
def read_book(request, book_id):
    """Считает читателя и открывает файл ZIP-книги."""
    book = get_object_or_404(Book, id=book_id, is_published=True)
    index_html_path = book.get_index_html_path()
    if not index_html_path:
        raise Http404
    response = redirect(iri_to_uri(index_html_path))
    stats.count_reader(request, response, book, path=request.path)
    return response


# Без CSRF-токена: запрос только увеличивает счётчик и не использует права пользователя
@csrf_exempt
@never_cache
@require_POST
def visit(request):
    try:
        counted = 'visited' not in request.COOKIES and stats.is_countable(request)
        if counted:
            stats.count_visit()
        response = JsonResponse(stats.visit_totals())
    except DatabaseError:
        return JsonResponse({}, status=503)
    if counted:
        stats.set_day_cookie(response, 'visited')
    return response
