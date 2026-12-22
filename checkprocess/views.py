import logging

from django.shortcuts import get_object_or_404
from django.db import transaction, IntegrityError, models
from django_filters.rest_framework import DjangoFilterBackend
from django.utils import timezone
from django.db.models import F, Count, Q, Value, CharField, DateTimeField, TextField, UUIDField, Case, When
from django.db.models.functions import Coalesce, Concat

from rest_framework import viewsets, status, filters, mixins
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.generics import ListAPIView, GenericAPIView, UpdateAPIView
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.permissions import AllowAny

from .permissions import HasPermCanSeeAdminPage, HasPermCanUpdateAdminPage
from .filters import ProductObjectFilter, ProductObjectProcessLogFilter
from .parsers import get_parser
from .utils import detect_parser_type, get_printer_info_from_card, poke_process, check_expire_date_from_sigip, delete_last_object_from_process
from .validation import ProcessMovementValidator, ValidationErrorWithCode
from .models import (Product, ProductProcess, ProductObject, ProductObjectProcess, ProductObjectProcessLog, Place, AppToKill, Edge, SubProduct,
                    LastProductOnPlace, PlaceGroupToAppKill, MessageToApp, LogFromMistake, ProductObjectAdminLog)

from .serializers import(ProductSerializer, ProductProcessSerializer, ProductObjectSerializer, ProductObjectProcessSerializer,
                        ProductObjectProcessLogSerializer, PlaceSerializer, EdgeSerializer, BulkProductObjectCreateSerializer, BulkProductObjectCreateToMotherSerializer,
                        PlaceGroupToAppKillSerializer, RetoolingSerializer, StencilStartProdSerializer, LogFromMistakeSerializer, ProductProcessSimpleSerializer,
                        AppToKillSerializer, PlaceSerializerAdmin, UnifyLogsSerializer, ProductObjectAdminSerializer, ProductObjectAdminSerializerProcessHelper,
                        PlaceGroupToAppKillUpdateSerializer, ProductObjectAdminSerializerPlaceHelper, BoschSilliconCheck, BoschSilliconAdd,
                        PasteCheckModeSerializer)

from checkprocess.services.movement_service import MovementHandler, detach_from_mother
from checkprocess.services.edge_service import EdgeSameInSameOut
from checkprocess.services.paste_check import close_incident_on_retooling, incident_payload_for_app
from checkprocess.services.kill_log import set_kill_flag, log_kill_decision, record_event
from checkprocess.services import admin_log
from .models import KillEventAction, KillEventSource

from datetime import timedelta, date, datetime
from rest_framework.pagination import PageNumberPagination


class BasicProcessPagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = 'page_size'
    max_page_size = 100
    

class ProductViewSet(viewsets.ModelViewSet):
    queryset = Product.objects.all()
    serializer_class = ProductSerializer


class ProductProcessViewSet(viewsets.ModelViewSet):
    serializer_class = ProductProcessSerializer

    def get_queryset(self):
        product_id = self.kwargs.get('product_id')
        return ProductProcess.objects.filter(product_id=product_id)

    def perform_create(self, serializer):
        product_id = self.kwargs.get('product_id')
        product = get_object_or_404(Product, pk=product_id)
        serializer.save(product=product)


class ProductProcessList(ListAPIView):
    serializer_class = ProductProcessSimpleSerializer
    permission_classes = [HasPermCanSeeAdminPage]
    queryset = ProductProcess.objects.all()
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['label']


class PlaceViewSet(viewsets.ModelViewSet):
    serializer_class = PlaceSerializer
    
    def get_queryset(self):
        process_id = self.kwargs.get('process_id')
        return Place.objects.filter(process=process_id)
    
    def perform_create(self, serializer):
        process_id = self.kwargs.get('process_id')
        process = get_object_or_404(ProductProcess, pk=process_id)
        serializer.save(process=process)


class PlaceInGroupAdmin(viewsets.ModelViewSet):
    permission_classes=[HasPermCanSeeAdminPage]
    serializer_class=PlaceSerializerAdmin
    queryset = Place.objects.all()

    http_method_names = ['get', 'patch']

    def get_queryset(self):
        group_id = self.kwargs.get('group_id')
        return Place.objects.filter(group_id=group_id)


class ProductObjectViewSet(viewsets.ModelViewSet):
    serializer_class = ProductObjectSerializer
    queryset = ProductObject.objects.all()

    filter_backends = [DjangoFilterBackend, OrderingFilter, SearchFilter]
    filterset_class = ProductObjectFilter

    ordering_fields = [
        'serial_number',
        'created_at',
        'quranteen_time',
        'production_date',
        'exp_date_in_process',
        'expire_date',
        'expire_date_final',
        'sub_product__name',
        'current_place',
        'sito_basic_unnamed_place',
        'free_plain_text',
        'sito_cycles_count',
        'last_move',
        'full_sn',
    ]

    search_fields = ['free_plain_text', 'sito_basic_unnamed_place', 'serial_number', 'full_sn']

    ordering = ['-created_at']
    pagination_class = BasicProcessPagination

    def get_queryset(self):
        product_id = self.kwargs.get('product_id')
        process_uuid = self.kwargs.get('process_uuid')

        return (
            ProductObject.objects.filter(
                Q(is_mother=True) | Q(mother_object__isnull=True),
                product_id=product_id,
                current_process_id=process_uuid
            )
            .annotate(
                expire_date_final=Coalesce(
                    F("exp_date_in_process"),
                    F("expire_date"),
                )
            )
        )

    
    @action(detail=True, methods=['get'], url_path='children')
    def get_children(self, request, pk=None, **kwargs):
        product_object = self.get_object()
        
        if not product_object.is_mother:
            return Response([], status=200)

        children = product_object.child_object.filter(end=False)
        serializer = self.get_serializer(children, many=True)
        return Response(serializer.data, status=200)
    
    @action(detail=True, methods=['patch'], url_path='change-place')
    def change_place(self, request, pk=None, **kwargs):
        obj = self.get_object()
        new_place_name = request.data.get("place_name")

        if not new_place_name:
            return Response({"error": "Pole 'place_name' jest wymagane."}, status=400)

        if not obj.current_process:
            return Response({"error": "Obiekt nie znajduje się w żadnym procesie."}, status=400)

        try:
            new_place = Place.objects.get(name=new_place_name)
        except Place.DoesNotExist:
            return Response({"error": f"Miejsce '{new_place_name}' nie istnieje."}, status=400)

        if new_place.process != obj.current_process:
            return Response({
                "error": "Nowe miejsce nie należy do tego samego procesu, w którym znajduje się obiekt."
            }, status=400)

        obj.current_place = new_place
        obj.save(update_fields=["current_place"])

        return Response({
            "status": "Zmieniono miejsce obiektu.",
            "new_place": new_place.name
        }, status=200)
    
    @action(detail=False, methods=["patch"], url_path="change-place-by-sn")
    def change_place_by_sn(self, request, **kwargs):
        full_sn = request.data.get("obj_full_sn")
        new_place_name = request.data.get("place_name")

        if not full_sn:
            return Response({"error": "Pole 'obj_full_sn' jest wymagane."}, status=400)
        if not new_place_name:
            return Response({"error": "Pole 'place_name' jest wymagane."}, status=400)

        try:
            obj = ProductObject.objects.get(full_sn=full_sn)
        except ProductObject.DoesNotExist:
            return Response({"error": f"Obiekt SN '{full_sn}' nie istnieje."}, status=404)

        if not obj.current_process:
            return Response({"error": "Obiekt nie znajduje się w żadnym procesie."}, status=400)

        try:
            new_place = Place.objects.get(name=new_place_name)
        except Place.DoesNotExist:
            return Response({"error": f"Miejsce '{new_place_name}' nie istnieje."}, status=400)

        if new_place.process != obj.current_process:
            return Response({
                "error": "Nowe miejsce nie należy do tego samego procesu, w którym znajduje się obiekt."
            }, status=400)

        obj.current_place = new_place
        obj.save(update_fields=["current_place"])

        return Response({
            "status": "Zmieniono miejsce obiektu.",
            "new_place": new_place.name,
            "object_id": obj.id,
            "serial_number": obj.serial_number
        }, status=200)


    def perform_create(self, serializer):
        product_id = self.kwargs.get('product_id')
        process_uuid = self.kwargs.get('process_uuid')
        
        product = get_object_or_404(Product, pk=product_id)
        process = get_object_or_404(ProductProcess, pk=process_uuid)

        place_name = serializer.validated_data.pop('place_name') 
        who_entry = serializer.validated_data.pop('who_entry')
        full_sn = serializer.validated_data.get('full_sn')

        
        mother_sn = serializer.validated_data.pop('mother_sn', None)
        mother_obj = None
        
        parser_type = detect_parser_type(full_sn)
        
        if not hasattr(process, 'starts'):
            raise ValidationError("To nie jest process startowy")

        try:
            parser = get_parser(parser_type)
            sub_product, serial_number, production_date, expire_date, serial_type, q_code = parser.parse(full_sn)
        except ValueError as e:
            raise ValidationError(str(e))
        
        try:
            sub_product_obj = SubProduct.objects.get(product=product, name=sub_product)
        except SubProduct.DoesNotExist:
            raise ValidationError(f"SubProduct '{sub_product}' nie istnieje dla produktu '{product.name}'.")
        
        if ProductObject.objects.filter(full_sn=full_sn).exists():
            raise ValidationError("Taki obiekt już istnieje")
        
        with transaction.atomic():
            try:
                place_obj = Place.objects.get(name=place_name, process=process)
            except Place.DoesNotExist:
                raise ValidationError(
                    {"message": f"Takie miejsce nie istnieje: {place_name}", "code": "place_not_found"}
                )

            serializer.validated_data.update({
                "serial_number": serial_number,
                "production_date": production_date,
                "expire_date": expire_date,
                "product": product,
                "sub_product": sub_product_obj,
            })

            if serial_type and serial_type == "M" and q_code == "12":
                serializer.validated_data['is_mother'] = True
            
            if serial_type == 'karton':
                serializer.validated_data['is_mother'] = True
            
            product_object = serializer.save()

            product_object.current_place = place_obj
            product_object.current_process = process
            
            product_object.save()
            
            ProductObjectProcessLog.objects.create(product_object=product_object, process=process, entry_time=timezone.now(), who_entry=who_entry, place=place_obj, movement_type='create')


class ProductObjectProcessViewSet(viewsets.ModelViewSet):
    serializer_class = ProductObjectProcessSerializer

    def get_queryset(self):
        product_object_id = self.kwargs.get('product_object_id')
        return ProductObjectProcess.objects.filter(product_object_id=product_object_id)

    def perform_create(self, serializer):
        product_object_id = self.kwargs.get('product_object_id')
        product_object = get_object_or_404(ProductObject, pk=product_object_id)
        serializer.save(product_object=product_object)


class ProductObjectProcessLogViewSet(viewsets.ModelViewSet):
    serializer_class = ProductObjectProcessLogSerializer
    queryset = ProductObjectProcessLog.objects.all()

    search_fields = ['product_object__serial_number', 'product_object__full_sn']
    ordering_fields = ['entry_time', 'exit_time']
    ordering = ['-entry_time']

    def get_queryset(self):
        queryset = super().get_queryset()
        sn = self.request.query_params.get('sn')

        if sn:
            try:
                product_object = ProductObject.objects.get(
                    models.Q(serial_number=sn) | models.Q(full_sn=sn)
                )
            except ProductObject.DoesNotExist:
                raise ValidationError({"sn": "Product object with this SN not found."})

            queryset = queryset.filter(product_object=product_object)
            
        else:
            raise ValidationError({"sn": "Musisz podać jaki kolwiek sn"})

        return queryset
    
    @action(detail=False, methods=['get'], url_path='all-logs')
    def all_logs(self, request):
        logs = (
            ProductObjectProcessLog.objects
            .select_related('product_object', 'process', 'place')
            .order_by('-entry_time')
        )

        serializer = self.get_serializer(logs, many=True)
        data = serializer.data

        return Response(data)


class ProductMoveView(APIView):
    def post(self, request, *args, **kwargs):
        
        process_uuid = self.kwargs.get('process_uuid')
        full_sn = request.data.get('full_sn')
        place_name = request.data.get('place_name')
        movement_type = request.data.get('movement_type')
        who = request.data.get('who')
        result = request.data.get('result')

        try:
            validator = ProcessMovementValidator(process_uuid, full_sn, place_name, movement_type, who)
            validator.run()
            
            product_object = validator.product_object
            place = validator.place
            process = validator.process
            new_place = product_object.current_place
            MessageToApp.objects.filter(line=new_place, send=False).update(send=True)
            handler = MovementHandler.get_handler(movement_type, product_object, place, process, who, result)
            handler.execute()

            obj = ProductObject.objects.get(full_sn=full_sn)
            
            return Response(
                {"detail": "Ruch został wykonany pomyślnie.",
                 "id": obj.id,
                 "is_mother": obj.is_mother},
                status=status.HTTP_200_OK
            )
        
        except ValidationErrorWithCode as e:
            return Response(
                {"detail": e.message, "code": e.code},
                status=status.HTTP_400_BAD_REQUEST
            )

        
class ProductMoveListView(APIView):
    def post(self, request, *args, **kwargs):
        
        process_uuid = self.kwargs.get('process_uuid')
        full_sn = request.data.get('full_sn')
        place_name = request.data.get('place_name')
        movement_type = request.data.get('movement_type')
        who = request.data.get('who')
        result = request.data.get('result')

        if not isinstance(full_sn, list):
            full_sn = [full_sn]
        
        product_objects = ProductObject.objects.filter(full_sn__in=full_sn)
        processes = product_objects.values_list("current_process_id", flat=True).distinct()
        if processes.count() > 1:
            return Response(
                {"detail": "Wszystkie obiekty muszą należeć do tego samego procesu."},
                status=status.HTTP_400_BAD_REQUEST
            )

        responses = []

        try:
            for sn in full_sn:
                validator = ProcessMovementValidator(process_uuid, sn, place_name, movement_type, who)
                validator.run()
                
                product_object = validator.product_object
                place = validator.place
                process = validator.process
                
                handler = MovementHandler.get_handler(movement_type, product_object, place, process, who, result)
                handler.execute()

                obj = ProductObject.objects.get(full_sn=sn)
                
                responses.append({
                    "id": obj.id,
                    "is_mother": obj.is_mother,
                    "full_sn": sn,
                    "detail": "Ruch został wykonany pomyślnie."
                })

                last_sn = sn 

            return Response(responses, status=status.HTTP_200_OK)

        except ValidationErrorWithCode as e:
            return Response(
                {"detail": e.message, "code": e.code},
                status=status.HTTP_400_BAD_REQUEST
            )


class ScrapProduct(APIView):
    def post(self, request, *args, **kwargs):
        process_uuid = self.kwargs.get('process_uuid')
        place_name = request.data.get('place_name')
        who = request.data.get('who')
        full_sn = request.data.get("full_sn")
        movement_type = request.data.get("movement_type")
        
        # For logic its always receive but we are using class ProcessMovementValidator and class requires it.
        if movement_type != 'trash':
            raise ValidationError("Tylko przyjmowanie dla tego enpointu")
        
        try:
            validator = ProcessMovementValidator(process_uuid, full_sn, place_name, movement_type, who)
            validator.run()
            
            product_object = validator.product_object
            place = validator.place
            process = validator.process
            
            ProductObjectProcessLog.objects.create(product_object=product_object, process=process, who_entry=who, place=place, movement_type=movement_type)
            
            product_object.end = True
            product_object.current_process = process
            product_object.current_place = place
            product_object.save()

            # Złomowane dziecko wychodzi z kartonu; pusty karton zostaje zamknięty.
            detach_from_mother(product_object)

            return Response(
                {"detail": "Ruch został wykonany pomyślnie."},
                status=status.HTTP_200_OK
            )
        
        except ValidationErrorWithCode as e:
            return Response(
                {"detail": e.message, "code": e.code},
                status=status.HTTP_400_BAD_REQUEST
            )
    

class ContinueProduction(APIView):
    def post(self, request, *args, **kwargs):
        process_uuid = self.kwargs.get('process_uuid')
        place_name = request.data.get('place_name')
        movement_type = request.data.get('movement_type')
        who = request.data.get('who')
        full_sn = request.data.get('full_sn')
        
        # For logic its always receive but we are using class ProcessMovementValidator and class requires it.
        if movement_type != 'receive':
            raise ValidationError("Tylko przyjmowanie dla tego enpointu")
        
        try:
            validator = ProcessMovementValidator(process_uuid, full_sn, place_name, movement_type, who)
            validator.run()
            
            product_object = validator.product_object
            place = validator.place
            process = validator.process
            
            last_production = (
                LastProductOnPlace.objects
                .filter(product_process=process, place=place, p_type__isnull=False)  # wpisy sita (start stencil) nie mają pasty
                .order_by('-date')
                .first()
            )

            if not last_production:
                raise ValidationErrorWithCode("Brak historii pasty na tym stanowsku", code="NO_PASTE_HISTORY")

            if last_production.p_type.name != product_object.sub_product.name:
                raise ValidationError("Nie możesz użyć tej pasty do tego produktu – ostatnia używana była inna.")

            
            handler = MovementHandler.get_handler(movement_type, product_object, place, process, who)
            handler.execute()
            
            return Response(
                {"detail": "Ruch został wykonany pomyślnie."},
                status=status.HTTP_200_OK
            )
        
        except ValidationErrorWithCode as e:
            return Response(
                {"detail": e.message, "code": e.code},
                status=status.HTTP_400_BAD_REQUEST
            )


class StencilStartNewProd(GenericAPIView):
    serializer_class = StencilStartProdSerializer

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        process_uuid = self.kwargs.get('process_uuid')

        place_name = data['place_name']
        movement_type = data['movement_type']
        who = data['who']
        full_sn = data['full_sn']

        validator = ProcessMovementValidator(process_uuid, full_sn, place_name, movement_type, who)

        try:
            validator.run()

            product_object = validator.product_object
            place = validator.place
            process = validator.process

            try:
                defaults = getattr(process, "defaults", None)

                if not defaults or not defaults.stencil_production_process_type:
                    raise ValidationErrorWithCode(
                        message="Ten proces nie pozwala na rozpoczęcie produkcji przez ten endpoint.",
                        code="process_config_error"
                    )
                
                if not defaults.use_poke:
                    raise ValidationErrorWithCode(
                        message="Ten proces wymaga poke do aplikacji.",
                        code="poke_required"
                    )

                if defaults.use_poke:
                    poke_process(7)

                handler = MovementHandler.get_handler(movement_type, product_object, place, process, who)
                handler.execute()

                message_one = 'Produkcja tym sitem trwa ponad 7.5 godziny za 30 min aplikacja zostanie wyłączona'
                message_two = 'Produkcja trwa już 8 godzin wyłączam aplikacje do czasu przezbrojenia'

                MessageToApp.objects.create(
                    line=place,
                    message=message_one,
                    send=False,
                    when_trigger=timezone.now() + timedelta(hours=7, minutes=30),
                    product=product_object.product
                )

                MessageToApp.objects.create(
                    line=place,
                    message=message_two,
                    send=False,
                    when_trigger=timezone.now() + timedelta(hours=8),
                    product=product_object.product
                )

                LastProductOnPlace.objects.create(
                    product_process=process, 
                    place=place
                )
                
                return Response(
                    {"detail": "Ruch został wykonany pomyślnie."},
                    status=status.HTTP_200_OK
                )
            
            except ValidationErrorWithCode as e:
                validator.save_error_log(e)
                raise e

        except ValidationErrorWithCode as e:
            return Response(
                {"detail": e.message, "code": e.code},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        except Exception as e:
            validator.save_error_log(ValidationErrorWithCode(str(e), code="internal_server_error"))
            
            return Response(
                {"detail": "Wystąpił nieoczekiwany błąd serwera.", "code": "unknown_error"},
                status=status.HTTP_400_BAD_REQUEST
            )


class ProductStartNewProduction(APIView):
    def post(self, request, *args, **kwargs):
        
        process_uuid = self.kwargs.get('process_uuid')
        production_card = request.data.get('production_card')
        place_name = request.data.get('place_name')
        movement_type = request.data.get('movement_type')
        who = request.data.get('who')
        full_sn = request.data.get('full_sn')
        
        if movement_type != 'receive':
            raise ValidationError("Tylko przyjmowanie dla tego enpointu")
        
        if not production_card:
            raise ValidationError("Bez karty nie możemy pójść dalej")
        
        validator = ProcessMovementValidator(process_uuid, full_sn, place_name, movement_type, who)
        try:
            validator.run()

            product_object = validator.product_object
            place = validator.place
            process = validator.process
            
            try:
                if not hasattr(process, 'defaults') or not process.defaults.production_process_type:
                    raise ValidationError({"error": "Ten proces nie pozwala na rozpoczęcie produkcji przez ten endpoint."})
                
                normalized_names, printer_name = get_printer_info_from_card(production_card)

                if not product_object.sub_product:
                    raise ValidationError({"error": "Obiekt nie ma przypisanego subproduktu."})
                if product_object.sub_product.name not in normalized_names:
                    raise ValidationError({"error": "Nie możesz użyć tego typu pasty dla tego produktu"})
                
                handler = MovementHandler.get_handler(movement_type, product_object, place, process, who, printer_name=printer_name)
                handler.execute()
                
                LastProductOnPlace.objects.create(product_process=process, place=place, p_type=product_object.sub_product, name_of_productig_product=printer_name)
                close_incident_on_retooling(place.group, printer_name, who)

                return Response(
                    {"detail": "Ruch został wykonany pomyślnie."},
                    status=status.HTTP_200_OK
                )
            
            except ValidationErrorWithCode as e:
                validator.save_error_log(e)
                raise e
        
        except ValidationErrorWithCode as e:
            return Response(
                {"detail": e.message, "code": e.code},
                status=status.HTTP_400_BAD_REQUEST
            )
        except Exception as e:
             return Response(
                {"detail": str(e), "code": "unknown_error"},
                status=status.HTTP_400_BAD_REQUEST
            )


class AppKillStatusView(APIView):
    def get(self, request):
        group_name = request.query_params.get("group")
        if not group_name:
            return Response({"error": "Brakuje parametru 'group'."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            group = PlaceGroupToAppKill.objects.get(name=group_name)
        except PlaceGroupToAppKill.DoesNotExist:
            return Response({"error": f"Grupa '{group_name}' nie istnieje."}, status=status.HTTP_404_NOT_FOUND)

        # Meldunek aplikacji desktopowej - zawsze, także przy wyłączonym monitoringu (monitor offline w SMT Counterze)
        PlaceGroupToAppKill.objects.filter(pk=group.pk).update(last_check=timezone.now())

        if group.checking == False:
            log_kill_decision(group, False, [], unblock_reason="monitoring grupy wyłączony")  # nigdy nie zabijamy
            return Response({
                "group": group_name,
                "expired": False,
                "places_with_expired": [],
                "kill": False,
                "per_place": {}
            }, status=200)

        # Kontrola przezbrojenia pasty (tryb enforce) i puste miejsca (każdy tryb; stare .exe ignoruje pole 'incident')
        try:
            paste_incident, paste_kill = incident_payload_for_app(group)
        except Exception:
            # błąd kontroli pasty nie może zablokować dotychczasowej logiki kill
            logging.getLogger("killlog").exception("Błąd kontroli pasty dla grupy %s - pomijam", group_name)
            paste_incident, paste_kill = None, False

        places_qs = (
            Place.objects
            .filter(group=group, process__killing_app=True)
            .only("id", "name")
        )

        place_ids = list(places_qs.values_list("id", flat=True))

        paste_reason = (
            f"linia produkuje przy pustym miejscu (incydent #{paste_incident['id']}): {paste_incident['retooled_pcb_name']}, "
            f"kod na SPI {paste_incident['spi_pcb_name']}"
            if paste_kill and paste_incident['type'] == 'empty_place' else
            f"ZAGROŻENIE pasty (incydent #{paste_incident['id']}): kod na SPI {paste_incident['spi_pcb_name']}, "
            f"przezbrojono na {paste_incident['retooled_pcb_name'] or 'brak'}"
            if paste_kill else None
        )

        if not place_ids:
            log_kill_decision(group, paste_kill, [paste_reason] if paste_reason else [],
                              incident_id=paste_incident['id'] if paste_kill else None)
            return Response({
                "group": group_name,
                "expired": False,
                "places_with_expired": [],
                "kill": paste_kill,
                "per_place": {},
                "incident": paste_incident,
            }, status=200)
        
        current_time = timezone.now()
        today = date.today()

        expired_conditions = Q(
            exp_date_in_process__lt=today
        ) | Q(
            max_in_process__isnull=False,
            max_in_process__lt=current_time 
        )
        expired_ids = list(
            ProductObject.objects.filter(
                expired_conditions,
                current_place_id__in=place_ids
            ).values_list("current_place_id", flat=True).distinct()
        )
        places_with_expired = list(
            Place.objects.filter(id__in=expired_ids).values_list("name", flat=True)
        )
        expired_any = bool(expired_ids)

        msg_obj = MessageToApp.objects.filter(
            line__in=place_ids,
            send=False,
            when_trigger__lte=timezone.now()
        ).order_by("when_trigger").first()

        message_to_send = msg_obj.message if msg_obj else ""
        if msg_obj:
            msg_obj.send = True
            msg_obj.save()

        per_place_flags = dict(
            AppToKill.objects.filter(line_name_id__in=place_ids)
            .values_list("line_name_id", "killing_flag")
        )
        manual_kill_any = any(per_place_flags.values()) if per_place_flags else False
        effective_kill = manual_kill_any or expired_any or paste_kill

        reasons = []
        if manual_kill_any:
            place_names = dict(places_qs.values_list("id", "name"))
            flagged = [place_names.get(pid, str(pid)) for pid, flag in per_place_flags.items() if flag]
            reasons.append(f"flaga kill (AppToKill) na miejscu: {', '.join(flagged)}")
        if expired_any:
            reasons.append(f"przeterminowany produkt / przekroczony czas pracy na: {', '.join(places_with_expired)}")
        if paste_reason:
            reasons.append(paste_reason)
        log_kill_decision(group, effective_kill, reasons, incident_id=paste_incident['id'] if paste_kill else None)

        return Response({
            "group": group_name,
            "expired": expired_any,
            "places_with_expired": places_with_expired,
            "kill": effective_kill,
            "per_place": per_place_flags,
            "message": message_to_send,
            "incident": paste_incident,
        }, status=200)
        

class GraphImportView(APIView):
    @transaction.atomic
    def post(self, request, product_id):
        product = Product.objects.get(id=product_id)

        nodes_data = request.data.get('nodes', [])
        edges_data = request.data.get('edges', [])

        node_serializer = ProductProcessSerializer(data=nodes_data, many=True, context={'product': product})
        node_serializer.is_valid(raise_exception=True)

        created_nodes = []
        for item in node_serializer.validated_data:
            node = ProductProcess.objects.create(**item)
            created_nodes.append(node)

        edge_serializer = EdgeSerializer(data=edges_data, many=True)
        edge_serializer.is_valid(raise_exception=True)

        node_map = {str(n.id): n for n in created_nodes}

        for n in ProductProcess.objects.filter(product=product):
            node_map[str(n.id)] = n

        for item in edge_serializer.validated_data:
            source = node_map.get(str(item['source']))
            target = node_map.get(str(item['target']))
            if source and target:
                Edge.objects.create(
                    id=item['id'],
                    type=item['type'],
                    animated=item['animated'],
                    label=item.get('label', ''),
                    source=source,
                    target=target,
                    source_handle=item.get('source_handle'),
                    target_handle=item.get('target_handle')
                )

        return Response({'status': 'imported'}, status=status.HTTP_201_CREATED)
    
    def get(self, request, product_id):
        product = get_object_or_404(Product, id=product_id)

        nodes = ProductProcess.objects.filter(product=product)
        edges = Edge.objects.filter(
            source__product=product,
            target__product=product
        )

        node_serializer = ProductProcessSerializer(nodes, many=True)
        edge_serializer = EdgeSerializer(edges, many=True)

        return Response({
            'name': product.name,
            'nodes': node_serializer.data,
            'edges': edge_serializer.data
        })
        
        
class BulkProductObjectCreateView(APIView):
    def post(self, request, product_id, process_uuid):
        serializer = BulkProductObjectCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        place_name = serializer.validated_data['place_name']
        who_entry = serializer.validated_data['who_entry']
        objects_data = serializer.validated_data['objects']

        product = get_object_or_404(Product, pk=product_id)
        process = get_object_or_404(ProductProcess, pk=process_uuid)

        if not process.starts:
            raise ValidationError("To nie jest process startowy")

        try:
            with transaction.atomic():
                try:
                    place_obj = Place.objects.get(name=place_name, process=process)
                except:
                    raise ValidationError("Takie miejsce nie istnieje")
                created_serials = []

                for obj in objects_data:
                    full_sn = obj.get('full_sn')
                    if not full_sn:
                        raise ValidationError("Brakuje 'full_sn' w jednym z obiektów.")

                    parser_type = detect_parser_type(full_sn)
                    try:
                        parser = get_parser(parser_type)
                        sub_product, serial_number, production_date, expire_date, serial_type, q_code = parser.parse(full_sn)
                    except ValueError as e:
                        raise ValidationError(f"Błąd parsowania SN '{full_sn}': {str(e)}")

                    try:
                        sub_product_obj = SubProduct.objects.get(product=product, name=sub_product)
                    except SubProduct.DoesNotExist:
                        raise ValidationError(f"SubProduct '{sub_product}' nie istnieje dla produktu '{product.name}'.")

                    product_object = ProductObject(
                        full_sn=full_sn,
                        product=product,
                        sub_product=sub_product_obj,
                        serial_number=serial_number,
                        production_date=production_date,
                        expire_date=expire_date,
                        current_place=place_obj,
                        current_process=process
                    )

                    if serial_type and serial_type == "M" and q_code == "12":
                        product_object.is_mother = True
                    
                    if serial_type == 'karton':
                        product_object.is_mother = True

                    product_object.save()
                    created_serials.append(serial_number)

                    ProductObjectProcessLog.objects.create(
                        product_object=product_object,
                        process=process,
                        entry_time=timezone.now(),
                        who_entry=who_entry,
                        place=place_obj,
                        movement_type='create'
                    )

        except IntegrityError as e:
            if "unique" in str(e).lower():
                raise ValidationError({"error": "Jeden z obiektów już istnieje"})
            raise ValidationError("Błąd podczas zapisu")

        return Response({"message": "Dodano obiekty", "serials": created_serials}, status=status.HTTP_201_CREATED)

            
class BulkProductObjectCreateAndAddMotherView(APIView):
    def post(self, request, product_id, process_uuid):
        serializer = BulkProductObjectCreateToMotherSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        who_entry = serializer.validated_data['who_entry']
        objects_data = serializer.validated_data['objects']
        mother_sn = serializer.validated_data['mother_sn']

        product = get_object_or_404(Product, pk=product_id)
        process = get_object_or_404(ProductProcess, pk=process_uuid)
        mother = get_object_or_404(ProductObject, full_sn=mother_sn, is_mother=True)

        place_name = mother.current_place.name if mother.current_place else None

        if not process.starts:
            raise ValidationError("To nie jest process startowy")

        try:
            with transaction.atomic():
                if place_name and mother.current_place:
                    try:
                        place_obj = Place.objects.get(name=place_name, process=process)
                    except Place.DoesNotExist:
                        raise ValidationError("Takie miejsce nie istnieje")
                else:
                    place_obj = None
                created_serials = []

                for obj in objects_data:
                    full_sn = obj.get('full_sn')
                    if not full_sn:
                        raise ValidationError("Brakuje 'full_sn' w jednym z obiektów.")

                    parser_type = detect_parser_type(full_sn)
                    try:
                        parser = get_parser(parser_type)
                        sub_product, serial_number, production_date, expire_date, serial_type, q_code = parser.parse(full_sn)
                    except ValueError as e:
                        raise ValidationError(f"Błąd parsowania SN '{full_sn}': {str(e)}")

                    try:
                        sub_product_obj = SubProduct.objects.get(product=product, name=sub_product)
                    except SubProduct.DoesNotExist:
                        raise ValidationError(f"SubProduct '{sub_product}' nie istnieje dla produktu '{product.name}'.")
                    
                    existing_children_count = ProductObject.objects.filter(
                        mother_object=mother,
                        sub_product=sub_product_obj
                    ).count()

                    if sub_product_obj.child_limit is not None and existing_children_count >= sub_product_obj.child_limit:
                        raise ValidationError(
                            f"Przekroczono limit {sub_product_obj.child_limit} dla SubProduct '{sub_product_obj.name}' (matka {mother.full_sn})."
                        )

                    product_object = ProductObject(
                        full_sn=full_sn,
                        product=product,
                        sub_product=sub_product_obj,
                        serial_number=serial_number,
                        production_date=production_date,
                        expire_date=expire_date,
                        current_place=place_obj,
                        current_process=process,
                        exp_date_in_process = mother.exp_date_in_process if mother else None,
                        quranteen_time = mother.quranteen_time if mother else None,
                        mother_object = mother
                    )

                    product_object.save()
                    created_serials.append(serial_number)

                    ProductObjectProcessLog.objects.create(
                        product_object=product_object,
                        process=process,
                        entry_time=timezone.now(),
                        who_entry=who_entry,
                        place=place_obj,
                        movement_type='create'
                    )

        except IntegrityError as e:
            if "unique" in str(e).lower():
                raise ValidationError({"error": "Jeden z obiektów już istnieje"})
            raise ValidationError("Błąd podczas zapisu")

        return Response({"message": "Dodano obiekty", "serials": created_serials}, status=status.HTTP_201_CREATED)
    

class ListGroupsStatuses(ListAPIView):
    serializer_class = PlaceGroupToAppKillSerializer
    queryset = PlaceGroupToAppKill.objects.all()
    ordering = ["name"]


class GroupUpdateStatus(UpdateAPIView):
    queryset = PlaceGroupToAppKill.objects.all()
    serializer_class = PlaceGroupToAppKillUpdateSerializer
    permission_classes = [HasPermCanUpdateAdminPage]

    def perform_update(self, serializer):
        group = serializer.save()
        logging.getLogger("killlog").warning(
            "MONITORING grupy %s %s ręcznie z panelu admina | kto: %s%s",
            group.name, "WŁĄCZONY" if group.checking else "WYŁĄCZONY", self.request.user.username,
            "" if group.checking else " (grupa nie będzie zabijana niezależnie od flag)",
        )
        record_event(
            action=KillEventAction.CONFIG, source=KillEventSource.ADMIN, group=group, who=self.request.user.username,
            reason=f"monitoring {'WŁĄCZONY' if group.checking else 'WYŁĄCZONY (grupa nie będzie zabijana niezależnie od flag)'}",
        )


class PasteCheckModeView(APIView):
    """
    Tryb sprawdzania przezbrojenia pasty per grupa (maszyna). Bez autoryzacji - pod skrypt konfiguracyjny.

    GET   ?group=<nazwa>  -> jedna grupa, bez parametru -> wszystkie
    PATCH {"group": "<nazwa>", "mode": "off|observe|enforce"}
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        qs = PlaceGroupToAppKill.objects.all().order_by("name")
        group_name = request.query_params.get("group")
        if group_name:
            group = get_object_or_404(qs, name=group_name)
            return Response(PasteCheckModeSerializer(group).data)
        return Response(PasteCheckModeSerializer(qs, many=True).data)

    def patch(self, request):
        group_name = request.data.get("group")
        if not group_name:
            return Response({"error": "Brakuje pola 'group'."}, status=status.HTTP_400_BAD_REQUEST)

        group = get_object_or_404(PlaceGroupToAppKill, name=group_name)
        previous = group.paste_check_mode
        ser = PasteCheckModeSerializer(group, data={"paste_check_mode": request.data.get("mode")}, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        logging.getLogger("killlog").warning(
            "TRYB kontroli pasty grupy %s: %s -> %s (API konfiguracyjne, IP %s)",
            group.name, previous, group.paste_check_mode, request.META.get("REMOTE_ADDR"),
        )
        if previous != group.paste_check_mode:
            record_event(
                action=KillEventAction.CONFIG, source=KillEventSource.PASTE, group=group,
                who=f"API konfiguracyjne ({request.META.get('REMOTE_ADDR')})",
                reason=f"tryb kontroli pasty: {previous} -> {group.paste_check_mode}",
            )
        return Response(ser.data, status=status.HTTP_200_OK)


class SubProductsCounter(ListAPIView):
    def get(self, request, *args, **kwargs):
        product_id = request.query_params.get("product_id")
        process_uuid = request.query_params.get("process_uuid")

        if not product_id or not process_uuid:
            return Response(
                {"detail": "Brak wymaganych parametrów: product_id, process_uuid"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Filtruj ProductObject
        queryset = (
            ProductObject.objects.filter(
                product_id=product_id,
                current_process_id=process_uuid,
                current_place__isnull=False,
            )
            .values("sub_product__name")
            .annotate(count=Count("id"))
        )

        result = {}
        for row in queryset:
            name = row["sub_product__name"] or "Brak sub produktu"
            result[name] = row["count"]

        return Response(result, status=status.HTTP_200_OK)
    

class RetoolingView(GenericAPIView):
    serializer_class = RetoolingSerializer

    def post(self, request, *args, **kwargs):
        try:
            return self._retool(request, *args, **kwargs)
        except Exception as e:
            # Flaga kill ustawiona na starcie przezbrojenia zostaje - logujemy dlaczego maszyna dalej stoi
            detail = getattr(e, "message", None) or getattr(e, "detail", None) or str(e)
            logging.getLogger("killlog").warning(
                "PRZEZBROJENIE ODRZUCONE na miejscu '%s' (karta %s) | kto: %s | blokada zostaje bo: %s",
                request.data.get("place_name"), request.data.get("production_card"), request.data.get("who"), detail,
            )
            try:
                place = Place.objects.filter(name=request.data.get("place_name"), process_id=self.kwargs.get("process_uuid")).first()
            except Exception:
                place = None
            record_event(
                action=KillEventAction.RETOOLING_REJECTED, source=KillEventSource.RETOOLING, place=place,
                who=request.data.get("who"),
                reason=f"karta {request.data.get('production_card')}: {detail} (blokada zostaje)",
            )
            raise

    def _retool(self, request, *args, **kwargs):
        process_uuid = self.kwargs.get('process_uuid')

        ser = self.serializer_class(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data

        place_name = data["place_name"]
        movement_type = data["movement_type"]
        who = data["who"]
        production_card = data["production_card"]

        process = ProductProcess.objects.get(id=process_uuid)
        place = Place.objects.filter(name=place_name, process=process).first()

        if not place:
            raise ValidationError({"error": "Nie znaleziono miejsca dla danego procesu."})

        try:
            kill_flag = AppToKill.objects.get(line_name=place)
        except AppToKill.DoesNotExist:
            raise ValidationErrorWithCode(
                message="AppKill nie istnieje dla danego miejsca.",
                code="app_kill_no_exist"
            )

        set_kill_flag(
            kill_flag, True,
            reason=f"rozpoczęto przezbrojenie (karta {production_card}) - blokada do czasu poprawnego przezbrojenia",
            who=who,
            source=KillEventSource.RETOOLING,
        )

        if movement_type != "retooling":
            raise ValidationError({"error": "Nieprawidłowy typ ruchu (oczekiwano 'retooling')."})

        if not production_card:
            raise ValidationError({"error": "Bez karty nie możemy pójść dalej."})

        normalized_names, printer_name = get_printer_info_from_card(production_card)

        try:
            product_object = ProductObject.objects.get(current_process=process, current_place=place)
        except:
            raise ValidationError({"error": "Nie można przezbroic bo w środku nie ma pasty"})
        
        today = timezone.localdate()
        expiry = product_object.exp_date_in_process or product_object.expire_date

        if expiry and expiry < today:
            raise ValidationError({"error": "Obiekt jest przeterminowany"})

        if not product_object.sub_product:
            raise ValidationError({"error": "Obiekt nie ma przypisanego subproduktu."})

        if product_object.sub_product.name not in normalized_names:
            raise ValidationError({"error": "Nie możesz użyć tego typu pasty dla tego produktu."})
        
        last_production = (
            LastProductOnPlace.objects
            .filter(product_process=process, place=place, p_type__isnull=False)  # wpisy sita (start stencil) nie mają pasty
            .order_by('-date')
            .first()
        )

        if not last_production:
            raise ValidationErrorWithCode(
                message="Brak historii pasty na tym stanowisku.",
                code="NO_PASTE_HISTORY"
            )

        if last_production.p_type.name != product_object.sub_product.name:
            raise ValidationError({"error": "Nie możesz użyć tej pasty do tego produktu – ostatnia używana była inna."})

        if kill_flag.killing_flag:
            set_kill_flag(
                kill_flag, False,
                reason=f"przezbrojenie OK na {printer_name} (pasta {product_object.sub_product.name}, karta {production_card})",
                who=who,
                source=KillEventSource.RETOOLING,
            )
        
        ProductObjectProcessLog.objects.create(
            product_object=product_object,
            process=process,
            entry_time=timezone.now(),
            who_entry=who,
            place=place,
            name_of_productig_product=printer_name,
            movement_type=movement_type
        )

        # Zapamiętujemy kod, na który przezbrojono - z tym SMT Counter porównuje pcb_name z SPI
        LastProductOnPlace.objects.create(
            product_process=process,
            place=place,
            p_type=product_object.sub_product,
            name_of_productig_product=printer_name,
        )
        close_incident_on_retooling(place.group, printer_name, who)

        return Response({"success": "Objekt przezbrojony"}, status=status.HTTP_200_OK)
        

class LogFromMistakeData(mixins.ListModelMixin, viewsets.GenericViewSet):
    serializer_class = LogFromMistakeSerializer
    queryset = LogFromMistake.objects.all()
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['process__label', 'place__name']
    search_fields = []
    ordering_fields = []


class UnifyLogsPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100


class UnifiedLogsViewSet(viewsets.GenericViewSet):
    serializer_class = UnifyLogsSerializer
    pagination_class = UnifyLogsPagination
    permission_classes = [HasPermCanUpdateAdminPage]
    queryset = LogFromMistake.objects.none() 

    def list(self, request, *args, **kwargs):
        process_uuid = self.kwargs.get('process_id')
        place_id = self.kwargs.get('place_id')
        product_id = self.kwargs.get('product_id')

        mistakes_qs = LogFromMistake.objects.all()
        process_qs = ProductObjectProcessLog.objects.all()
        admin_qs = ProductObjectAdminLog.objects.all()

        if process_uuid:
            mistakes_qs = mistakes_qs.filter(process_id=process_uuid)
            process_qs = process_qs.filter(process_id=process_uuid)
            admin_qs = admin_qs.filter(process_id=process_uuid)

        elif place_id:
            mistakes_qs = mistakes_qs.filter(place_id=place_id)
            process_qs = process_qs.filter(place_id=place_id)
            admin_qs = admin_qs.filter(place_id=place_id)
        
        elif product_id:
            mistakes_qs = mistakes_qs.filter(product_object=product_id)
            process_qs = process_qs.filter(product_object=product_id)
            admin_qs = admin_qs.filter(product_object=product_id)

        else:
            return Response({"error": "Missing process_id or place_id"}, status=400)
        
        mistakes_qs = mistakes_qs.annotate(
            log_type=Value('MISTAKE', output_field=CharField()),
            date=F('created_at'),
            who_value=F('who'),
            movement=F('movement_type'),
            proc_label=F('process__label'),
            pl_name=F('place__name'),
            proc_id=F('process_id'),
            pl_id=F('place_id'),
            info=F('error_message'),
            info_code=F('error_code'),
            product_object_name=F('product_object__full_sn'),
            object_id=F('product_object__id')
        ).values(
            'id', 'log_type', 'date', 'who_value', 'movement', 'info_code', 'product_object_name',
            'proc_id', 'proc_label', 'pl_id', 'pl_name', 'info', 'object_id'
        )

        process_qs = process_qs.annotate(
            log_type=Value('PROCESS', output_field=CharField()),
            date=F('entry_time'),
            who_value=F('who_entry'),
            movement=F('movement_type'),
            proc_label=F('process__label'),
            pl_name=F('place__name'),
            proc_id=F('process_id'),
            pl_id=F('place_id'),
            info=Value(None, output_field=TextField()),
            info_code=Value(None, output_field=TextField()),
            product_object_name=F('product_object__full_sn'),
            object_id=F('product_object__id')
        ).values(
            'id', 'log_type', 'date', 'who_value', 'movement', 'info_code', 'product_object_name',
            'proc_id', 'proc_label', 'pl_id', 'pl_name', 'info', 'object_id'
        )

        # Ręczne zmiany z panelu administratora (etykieta na froncie: "Zmienione przez administratora")
        admin_qs = admin_qs.annotate(
            log_type=Value('ADMIN', output_field=CharField()),
            date=F('created_at'),
            who_value=F('who'),
            movement=Case(
                When(action=ProductObjectAdminLog.ACTION_DELETE, then=Value('usunięcie (administrator)')),
                default=Value('edycja (administrator)'),
                output_field=CharField(),
            ),
            proc_label=F('process__label'),
            pl_name=F('place__name'),
            proc_id=F('process_id'),
            pl_id=F('place_id'),
            info=F('summary'),
            info_code=Concat(Value('admin_'), F('action'), output_field=CharField()),
            product_object_name=Coalesce(F('product_object__full_sn'), F('product_sn')),
            object_id=F('product_object__id')
        ).values(
            'id', 'log_type', 'date', 'who_value', 'movement', 'info_code', 'product_object_name',
            'proc_id', 'proc_label', 'pl_id', 'pl_name', 'info', 'object_id'
        )

        union_qs = mistakes_qs.union(process_qs, admin_qs, all=True)
        union_qs = union_qs.order_by('-date')

        page = self.paginate_queryset(union_qs)
        if page is not None:
            mapped_data = [
                {
                    'id': item['id'],
                    'log_type': item['log_type'],
                    'date': item['date'],
                    'who_value': item['who_value'],
                    'movement': item['movement'],
                    'info': item['info'],
                    'proc_id': item['proc_id'],
                    'proc_label': item['proc_label'],
                    'pl_id': item['pl_id'],
                    'pl_name': item['pl_name'],
                    'info_code': item['info_code'],
                    'product_object_name': item['product_object_name'],
                    'object_id': item['object_id']
                }
                for item in page
            ]

            serializer = self.get_serializer(mapped_data, many=True)
            return self.get_paginated_response(serializer.data)

        return Response(serializer.data)
    

class ProductObjectAdminViewSet(viewsets.ModelViewSet):
    serializer_class = ProductObjectAdminSerializer
    queryset = ProductObject.objects.all()
    pagination_class = UnifyLogsPagination
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['full_sn', 'serial_number', 'sito_basic_unnamed_place', 'free_plain_text']

    def get_permissions(self):
        if self.action in ("list", "retrieve"):
            permission_classes = [HasPermCanSeeAdminPage]
        else:
            permission_classes = [HasPermCanUpdateAdminPage]

        return [permission() for permission in permission_classes]
    
    def get_queryset(self):
        queryset = (
            ProductObject.objects
            .select_related('product', 'current_process', 'current_place', 'sub_product')
            .order_by(F('last_move').desc(nulls_last=True))  #Tylko dla postgresql
        )

        product_id = self.kwargs.get('product_id')
        if product_id:
            queryset = queryset.filter(product=product_id)

        return queryset

    # Ręczne zmiany z panelu trafiają do admin-logs jako "Zmienione przez administratora"
    def perform_update(self, serializer):
        before = admin_log.snapshot(serializer.instance)
        obj = serializer.save()
        admin_log.log_admin_update(obj, before, self.request)

    def perform_destroy(self, instance):
        with transaction.atomic():  # gdy delete się nie uda, log usunięcia też się wycofa
            admin_log.log_admin_delete(instance, self.request)
            instance.delete()


class ProductObjectAdminViewSetProcessHelper(ListAPIView):
    serializer_class = ProductObjectAdminSerializerProcessHelper
    pagination_class = UnifyLogsPagination
    permission_classes = [HasPermCanUpdateAdminPage]
    queryset = ProductProcess.objects.none()

    def get_queryset(self):
        product_id = self.kwargs.get('product_id')
        return ProductProcess.objects.filter(product_id=product_id)
    

class ProductObjectAdminViewSetPlaceHelper(ListAPIView):
    serializer_class = ProductObjectAdminSerializerPlaceHelper
    pagination_class = UnifyLogsPagination
    permission_classes = [HasPermCanUpdateAdminPage]
    queryset = Place.objects.none()

    def get_queryset(self):
        product_id = self.kwargs.get('product_id')
        return Place.objects.filter(process__product_id=product_id)


from django.db import IntegrityError, transaction


class SilliconAddingBosch(GenericAPIView):
    serializer_class = BoschSilliconAdd
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        place_name = serializer.validated_data['place']
        sillicon = serializer.validated_data['sn']

        place = get_object_or_404(Place, name=place_name)
        product = get_object_or_404(Product, name="Silicone")  # I know its bad desing but in this situation enough
        sub_product = get_object_or_404(SubProduct, name="Bosch")  # Same here :)

        existing = ProductObject.objects.filter(full_sn=sillicon).first()
        if existing is not None:
            if existing.current_place_id == place.id and not existing.end:
                return Response(
                    {"code": "ALREADY_ATTACHED", "message": "Ten klej jest już podpięty na tym stanowisku."},
                    status=status.HTTP_409_CONFLICT,
                )
            return Response(
                {"code": "ALREADY_USED", "message": "Ten klej był już używany."},
                status=status.HTTP_409_CONFLICT,
            )

        is_valid, expire_date = check_expire_date_from_sigip(sillicon)

        try:
            with transaction.atomic():
                ProductObject.objects.filter(current_place=place).update(current_place=None, end=True)

                if is_valid:
                    ProductObject.objects.create(
                        product=product,
                        sub_product=sub_product,
                        is_mother=False,
                        current_place=place,
                        serial_number=sillicon,
                        full_sn=sillicon,
                        expire_date=expire_date,
                        exp_date_in_process=expire_date,
                    )
        except IntegrityError as exc:
            if "full_sn" in str(exc):
                return Response(
                    {"code": "ALREADY_USED", "message": "Ten klej był już używany."},
                    status=status.HTTP_409_CONFLICT,
                )
            raise

        return Response({"success": "Objekt przezbrojony"}, status=status.HTTP_200_OK)

class SilliconCheckBosch(GenericAPIView):
    serializer_class = BoschSilliconCheck
    
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        place_name = serializer.validated_data['place']
        place = get_object_or_404(Place, name=place_name)
        try:
            sillicon = ProductObject.objects.get(current_place=place, end=False)
        except ProductObject.DoesNotExist:
            return Response({"message": False}, status=status.HTTP_200_OK)

        is_valid, expire_date = check_expire_date_from_sigip(sillicon.serial_number)

        if expire_date != sillicon.expire_date:
            sillicon.expire_date = expire_date
            sillicon.exp_date_in_process = expire_date
            sillicon.save(update_fields=['expire_date', 'exp_date_in_process'])

        return Response(
            {
                "message": is_valid,
                "object": {
                    "id": sillicon.id,
                    "serial_number": sillicon.serial_number,
                    "expire_date": sillicon.expire_date,
                }
            },
            status=status.HTTP_200_OK
        )
    