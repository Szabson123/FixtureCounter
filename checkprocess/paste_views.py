"""API widoku "Zagrożenia" - incydenty kontroli przezbrojenia pasty i zgody."""
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from global_app.models import MailEvent
from global_app.utils import send_event_mail_threaded

from .models import (AppOfflineAlert, KillEvent, KillEventAction, KillEventSource, PasteApproval, PasteIncident,
                     PasteIncidentStatus, PlaceGroupToAppKill)
from .serializers import (AppOfflineAlertSerializer, AppOnlineMonitorSerializer, KillEventSerializer,
                          PasteApprovalSerializer, PasteApproveSerializer, PasteIncidentSerializer)
from .services.kill_log import record_event
from .services.paste_check import approve_incident

PERM_PERMANENT = "checkprocess.can_approve_paste_permanent"


class PastePagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 500


class PasteIncidentViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """
    GET  incidents/?status=open&level=danger&group=<id>&incident_type=..&date_from=YYYY-MM-DD&date_to=YYYY-MM-DD
    POST incidents/<id>/approve/  {"permanent": false, "minutes": 60, "all_groups": false, "comment": "..."}
    """
    serializer_class = PasteIncidentSerializer
    pagination_class = PastePagination
    filter_backends = []

    def get_permissions(self):
        if self.action == "approve":
            return [IsAuthenticated()]
        return [AllowAny()]

    def get_queryset(self):
        qs = PasteIncident.objects.select_related("group").order_by("-detected_at")
        p = self.request.query_params
        for field in ("status", "level", "incident_type", "group"):
            if p.get(field):
                qs = qs.filter(**{field: p[field]})
        if p.get("date_from"):
            qs = qs.filter(detected_at__date__gte=p["date_from"])
        if p.get("date_to"):
            qs = qs.filter(detected_at__date__lte=p["date_to"])
        if p.get("search"):
            s = p["search"]
            qs = qs.filter(Q(spi_pcb_name__icontains=s) | Q(retooled_pcb_name__icontains=s) | Q(resolved_by__icontains=s))
        return qs

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        incident = get_object_or_404(PasteIncident, pk=pk)
        ser = PasteApproveSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data

        if data["permanent"] and not request.user.has_perm(PERM_PERMANENT):
            return Response({"detail": "Stałą zgodę może nadać tylko administrator."}, status=status.HTTP_403_FORBIDDEN)

        approval = approve_incident(
            incident,
            user_name=request.user.username,
            permanent=data["permanent"],
            minutes=data["minutes"],
            all_groups=data["all_groups"],
            comment=data["comment"],
        )

        scope = "wszystkie maszyny" if approval.group is None else approval.group.name
        validity = "STAŁA" if approval.permanent else f"do {timezone.localtime(approval.valid_until):%Y-%m-%d %H:%M}"
        send_event_mail_threaded(
            MailEvent.PASTE_APPROVAL,
            incident.group_id,
            f"[SolderMon] Zgoda na niezgodność pasty - {incident.group.name}",
            (f"Użytkownik {approval.approved_by} nadał zgodę ({validity}).\n"
             f"Maszyna: {incident.group.name} (zakres: {scope})\n"
             f"Kod z SPI: {incident.spi_pcb_name}\n"
             f"Przezbrojony kod: {incident.retooled_pcb_name or '-'}\n"
             f"Komentarz: {approval.comment}\n"),
        )

        return Response(PasteApprovalSerializer(approval).data, status=status.HTTP_201_CREATED)


class PasteApprovalViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """
    GET  approvals/?active=true|false&group=<id>
    POST approvals/<id>/revoke/
    """
    serializer_class = PasteApprovalSerializer
    pagination_class = PastePagination
    filter_backends = []

    def get_permissions(self):
        if self.action == "revoke":
            return [IsAuthenticated()]
        return [AllowAny()]

    def get_queryset(self):
        qs = PasteApproval.objects.select_related("group").order_by("-created_at")
        p = self.request.query_params
        if p.get("group"):
            qs = qs.filter(group=p["group"])
        active = p.get("active")
        if active in ("true", "false"):
            now = timezone.now()
            active_q = Q(revoked_at__isnull=True) & (Q(permanent=True) | Q(valid_until__gt=now))
            qs = qs.filter(active_q) if active == "true" else qs.exclude(active_q)
        return qs

    @action(detail=True, methods=["post"])
    def revoke(self, request, pk=None):
        approval = get_object_or_404(PasteApproval, pk=pk)
        if approval.revoked_at:
            return Response({"detail": "Zgoda już cofnięta."}, status=status.HTTP_400_BAD_REQUEST)
        if approval.permanent and not request.user.has_perm(PERM_PERMANENT):
            return Response({"detail": "Stałą zgodę może cofnąć tylko administrator."}, status=status.HTTP_403_FORBIDDEN)
        approval.revoked_at = timezone.now()
        approval.revoked_by = request.user.username
        approval.save(update_fields=["revoked_at", "revoked_by"])
        return Response(PasteApprovalSerializer(approval).data)


class KillEventViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """
    Historia blokad maszyn.
    GET kill-events/?group=<id>&action=kill&source=kill_app&date_from=..&date_to=..&search=..&page=N
    GET kill-events/current/  -> maszyny zablokowane teraz (ostatnia decyzja /kill-app/ = kill)
    """
    serializer_class = KillEventSerializer
    pagination_class = PastePagination
    permission_classes = [AllowAny]
    filter_backends = []

    def get_queryset(self):
        qs = KillEvent.objects.order_by("-created_at", "-id")
        p = self.request.query_params
        for field in ("group", "action", "source"):
            if p.get(field):
                qs = qs.filter(**{field: p[field]})
        if p.get("date_from"):
            qs = qs.filter(created_at__date__gte=p["date_from"])
        if p.get("date_to"):
            qs = qs.filter(created_at__date__lte=p["date_to"])
        if p.get("search"):
            s = p["search"]
            qs = qs.filter(Q(reason__icontains=s) | Q(who__icontains=s) | Q(group_name__icontains=s) | Q(place_name__icontains=s))
        return qs

    @action(detail=False, methods=["get"])
    def current(self, request):
        latest = (
            KillEvent.objects.filter(source=KillEventSource.KILL_APP, group__isnull=False)
            .order_by("group_id", "-created_at", "-id")
            .distinct("group_id")
        )
        blocked = sorted((e for e in latest if e.action == KillEventAction.KILL), key=lambda e: e.created_at)
        return Response(KillEventSerializer(blocked, many=True).data)


class AppOfflineAlertViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """
    Alarmy "aplikacja desktopowa offline, a SPI produkuje" (zakłada/zamyka SMT Counter).
    GET app-offline/?status=open&group=<id>&date_from=..&date_to=..&page=N
    """
    serializer_class = AppOfflineAlertSerializer
    pagination_class = PastePagination
    permission_classes = [AllowAny]
    filter_backends = []

    def get_queryset(self):
        qs = AppOfflineAlert.objects.select_related("group").order_by("-detected_at", "-id")
        p = self.request.query_params
        for field in ("status", "group"):
            if p.get(field):
                qs = qs.filter(**{field: p[field]})
        if p.get("date_from"):
            qs = qs.filter(detected_at__date__gte=p["date_from"])
        if p.get("date_to"):
            qs = qs.filter(detected_at__date__lte=p["date_to"])
        return qs


class AppOnlineMonitorConfigView(APIView):
    """
    Włączanie monitorowania aplikacji desktopowej per grupa. Bez autoryzacji - pod skrypt konfiguracyjny.

    GET   ?group=<nazwa>  -> jedna grupa, bez parametru -> wszystkie
    PATCH {"group": "<nazwa>", "enabled": true|false}
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        qs = PlaceGroupToAppKill.objects.all().order_by("name")
        if request.query_params.get("group"):
            return Response(AppOnlineMonitorSerializer(get_object_or_404(qs, name=request.query_params["group"])).data)
        return Response(AppOnlineMonitorSerializer(qs, many=True).data)

    def patch(self, request):
        group_name = request.data.get("group")
        if not group_name:
            return Response({"error": "Brakuje pola 'group'."}, status=status.HTTP_400_BAD_REQUEST)
        group = get_object_or_404(PlaceGroupToAppKill, name=group_name)
        previous = group.monitor_app_online
        ser = AppOnlineMonitorSerializer(group, data={"monitor_app_online": request.data.get("enabled")}, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        if previous != group.monitor_app_online:
            record_event(
                action=KillEventAction.CONFIG, source=KillEventSource.APP_MONITOR, group=group,
                who=f"API konfiguracyjne ({request.META.get('REMOTE_ADDR')})",
                reason=f"monitorowanie aplikacji desktopowej {'WŁĄCZONE' if group.monitor_app_online else 'WYŁĄCZONE'}",
            )
        return Response(ser.data)
