from django.urls import path

from apps.catalog import views
from apps.catalog.transfer import catalogue_view

# <str:slug> rather than <slug:slug>: new slugs are Latin, but a row saved
# before that rule may still carry a Persian one («ابزار-توسعه»), and Django's
# slug converter is ASCII-only.
urlpatterns = [
    path("", views.home, name="home"),
    path("search/", views.search, name="search"),
    path("search/suggest/", views.search_suggest, name="search-suggest"),
    path("faq/", views.faq, name="faq"),
    path("c/<str:slug>/", views.category, name="category"),
    path("p/<str:slug>/", views.product, name="product"),
    path("catalogue/", catalogue_view, name="catalogue-transfer"),
    path("catalogue/<slug:slug>/", catalogue_view, name="catalogue-transfer-product"),
]
