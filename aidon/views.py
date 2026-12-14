from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from . import manual_pallet as mp


def _client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded:
        return forwarded.split(",")[0].strip() or None
    return request.META.get("REMOTE_ADDR") or None


def _error(e: mp.ManualPalletError):
    return Response({"error": e.message, "code": e.code}, status=e.status)


class ManualPalletCheckView(APIView):
    """Podgląd przed zapisem: co zostanie zamknięte i jakie są ostrzeżenia. Nic nie zapisuje."""
    permission_classes = [AllowAny]

    def post(self, request):
        try:
            pallet_number = mp.normalize_pallet_number(request.data.get("pallet_number"))
            slots = mp.normalize_slots(request.data.get("slots") or {}, pallet_number) \
                if request.data.get("slots") else {}
        except mp.ManualPalletError as e:
            return _error(e)
        return Response(mp.analyse(pallet_number, slots))


class ManualPalletRegisterView(APIView):
    """Zapis ręcznej palety (AOI PASS) + zamknięcie starych aktywnych palet o tym numerze."""
    permission_classes = [AllowAny]

    def post(self, request):
        try:
            pallet_number = mp.normalize_pallet_number(request.data.get("pallet_number"))
            slots = mp.normalize_slots(request.data.get("slots"), pallet_number)
            close_ids = request.data.get("expected_close_ids")
            if not isinstance(close_ids, list):
                raise mp.ManualPalletError("Brak listy 'expected_close_ids' - najpierw sprawdź paletę.")
            result = mp.register(
                pallet_number=pallet_number,
                slots=slots,
                expected_close_ids=close_ids,
                acknowledged_warnings=request.data.get("acknowledged_warnings") or [],
                operator=str(request.data.get("operator") or ""),
                client_ip=_client_ip(request),
            )
        except (TypeError, ValueError):
            return Response({"error": "Niepoprawne dane.", "code": "invalid"}, status=status.HTTP_400_BAD_REQUEST)
        except mp.ManualPalletError as e:
            return _error(e)
        return Response(result, status=status.HTTP_201_CREATED)
