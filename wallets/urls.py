"""Wallet API routes, activated only after tenant isolation exists."""
from django.urls import path

from wallets import views

urlpatterns = [
    path("wallets/", views.WalletListCreateView.as_view(), name="wallet-list-create"),
    path(
        "wallets/<uuid:wallet_uuid>/",
        views.WalletDetailView.as_view(),
        name="wallet-detail",
    ),
]
