from django.urls import path

from .views import ManualPalletCheckView, ManualPalletRegisterView

urlpatterns = [
    path('manual-pallet/check/', ManualPalletCheckView.as_view(), name='aidon-manual-pallet-check'),
    path('manual-pallet/register/', ManualPalletRegisterView.as_view(), name='aidon-manual-pallet-register'),
]
