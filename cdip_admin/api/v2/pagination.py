from proxy_pagination import ProxyPagination
from rest_framework.pagination import (
    CursorPagination,
    LimitOffsetPagination,
    PageNumberPagination,
)


class _FilterSourcesLimitOffset(LimitOffsetPagination):
    default_limit = 50


class _FilterSourcesPageNumber(PageNumberPagination):
    page_size = 50
    page_size_query_param = "page_size"


class _FilterSourcesCursor(CursorPagination):
    page_size = 50
    # `external_id` is unique per provider, not globally, and one filter may hold sources
    # from several providers. Cursor pagination skips or repeats rows when the ordering is
    # not unique, so `id` breaks the ties.
    ordering = ("external_id", "id")


class FilterSourcesPagination(ProxyPagination):
    """Sources inside a single routing filter.

    A filter may hold up to ``SOURCE_FILTER_MAX_SOURCES`` entries, so these are paged
    rather than returned whole. Defaults to 50 per page instead of the project-wide 20,
    and keeps the house ``?pager=`` mechanism: ``?pager=limit&limit=100``,
    ``?pager=page&page_size=100``.
    """

    default_pager = _FilterSourcesLimitOffset
    pager_mapping = {
        "limit": _FilterSourcesLimitOffset,
        "page": _FilterSourcesPageNumber,
        "cursor": _FilterSourcesCursor,
    }


class _ProviderViewsLimitOffset(LimitOffsetPagination):
    default_limit = 20
    max_limit = 100


class _ProviderViewsPageNumber(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class ProviderViewsPagination(ProxyPagination):
    """The provider list keeps the house ``?pager=`` choice, without the cursor pager. A page
    is a number of providers, not of routes, ordered by provider name (or by ``ordering``: name,
    owner__name, type__name) and then id, so a page never splits a provider and ``count``
    is the number of providers."""

    default_pager = _ProviderViewsLimitOffset
    pager_mapping = {
        "limit": _ProviderViewsLimitOffset,
        "page": _ProviderViewsPageNumber,
    }
