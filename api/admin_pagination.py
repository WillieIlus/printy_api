"""Shared pagination helper for the admin desk endpoints.

New admin endpoints always paginate. Existing admin endpoints only paginate
when the caller sends ``page`` or ``page_size`` so their legacy response shape
(``{count, results}``) stays backwards compatible.
"""
from __future__ import annotations

from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response


class AdminDeskPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100

    def get_paginated_response(self, data, extra=None):
        payload = {
            "count": self.page.paginator.count,
            "next": self.get_next_link(),
            "previous": self.get_previous_link(),
            "page": self.page.number,
            "page_size": self.get_page_size(self.request),
            "total_pages": self.page.paginator.num_pages,
            "results": data,
        }
        if extra:
            payload.update(extra)
        return Response(payload)


def wants_pagination(request) -> bool:
    return "page" in request.query_params or "page_size" in request.query_params


def paginate_rows(request, rows, row_fn, *, always: bool = False, extra: dict | None = None):
    """Serialize ``rows`` with ``row_fn``, paginating when requested."""
    if always or wants_pagination(request):
        paginator = AdminDeskPagination()
        page = paginator.paginate_queryset(rows, request)
        return paginator.get_paginated_response([row_fn(obj) for obj in page], extra=extra)
    data = [row_fn(obj) for obj in rows]
    payload = {"count": len(data), "results": data}
    if extra:
        payload.update(extra)
    return Response(payload)
