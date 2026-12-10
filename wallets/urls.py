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
    path(
        "wallets/<uuid:wallet_uuid>/deposits/",
        views.WalletDepositView.as_view(),
        name="wallet-deposit",
    ),
    path(
        "wallets/<uuid:wallet_uuid>/withdrawals/",
        views.WalletWithdrawalView.as_view(),
        name="wallet-withdrawal",
    ),
    path(
        "wallets/<uuid:wallet_uuid>/reversals/",
        views.WalletReversalView.as_view(),
        name="wallet-reversal",
    ),
    path(
        "wallets/<uuid:wallet_uuid>/freeze/",
        views.WalletFreezeView.as_view(),
        name="wallet-freeze",
    ),
    path(
        "wallets/<uuid:wallet_uuid>/unfreeze/",
        views.WalletUnfreezeView.as_view(),
        name="wallet-unfreeze",
    ),
    path(
        "wallets/<uuid:wallet_uuid>/transactions/",
        views.WalletHistoryView.as_view(),
        name="wallet-transactions",
    ),
    path(
        "transfers/",
        views.TransferCreateView.as_view(),
        name="transfer-create",
    ),
]
