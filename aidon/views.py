import ipaddress
import logging

from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from . import manual_pallet as mp

logger = logging.getLogger(__name__)


def _clean_ip(raw: str | None) -> str | None:
    """Czysty adres IP albo None. Proxy (np. IIS/ARR) dokleja port: '10.1.2.3:54321', '[::1]:443'."""
    value = (raw or "").strip()
    if not value:
        return None
    if value.startswith("[") and "]" in value:  # [IPv6]:port
        value = value[1:value.index("]")]
    elif value.count(":") == 1:  # IPv4:port
        value = value.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def _client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded:
        ip = _clean_ip(forwarded.split(",")[0])
        if ip:
            return ip
    return _clean_ip(request.META.get("REMOTE_ADDR"))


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
            try:
                close_ids = [int(i) for i in close_ids]
            except (TypeError, ValueError):
                raise mp.ManualPalletError("Niepoprawna lista 'expected_close_ids'.")
        except mp.ManualPalletError as e:
            return _error(e)

        try:
            result = mp.register(
                pallet_number=pallet_number,
                slots=slots,
                expected_close_ids=close_ids,
                acknowledged_warnings=request.data.get("acknowledged_warnings") or [],
                operator=str(request.data.get("operator") or ""),
                client_ip=_client_ip(request),
            )
        except mp.ManualPalletError as e:
            return _error(e)
        except Exception as e:
            # Transakcja jest wycofana w całości - nic nie zostało zapisane.
            logger.exception("Ręczna rejestracja palety %s nie powiodła się", pallet_number)
            return Response(
                {"error": f"Błąd serwera, paleta NIE została zapisana ({type(e).__name__}: {e}).",
                 "code": "server_error"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        return Response(result, status=status.HTTP_201_CREATED)
