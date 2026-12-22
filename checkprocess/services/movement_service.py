from checkprocess.validation import ValidationErrorWithCode
from checkprocess.services.kill_log import set_kill_flag
from checkprocess.services.paste_check import close_empty_place_incident
from checkprocess.models import ProductObjectProcessLog, AppToKill, ConditionLog, MessageToApp, ProductObject
from django.core.exceptions import ObjectDoesNotExist
from datetime import datetime, timedelta
from django.utils.timezone import now
from django.db import transaction
from django.utils import timezone


def close_mother_if_empty(mother):
    """Zamyka karton, jeśli nie ma w nim już żadnego aktywnego (end=False) dziecka."""
    if mother is None or not mother.is_mother or mother.end:
        return

    if ProductObject.objects.filter(mother_object=mother, end=False).exists():
        return

    mother.end = True
    mother.current_place = None
    mother.current_process = None
    mother.save(update_fields=['end', 'current_place', 'current_process'])


def detach_from_mother(product_obj, skip_mother=None):
    """Odpina obiekt od kartonu (zapisuje ex_mother) i zamyka karton, jeśli został pusty."""
    mother = product_obj.mother_object

    if not mother or mother == skip_mother:
        return

    if not mother.full_sn:
        raise ValueError(f"Mother object {mother.id} has no full_sn")

    product_obj.ex_mother = mother.full_sn
    product_obj.mother_object = None
    product_obj.save(update_fields=['ex_mother', 'mother_object'])

    close_mother_if_empty(mother)


class MovementHandler:
    @staticmethod
    def get_handler(movement_type, product_object, place, process, who, result=None, printer_name=None):
        if movement_type == 'move':
            return MoveHandler(product_object, place, process, who, movement_type=movement_type)
        elif movement_type == 'receive':
            return ReceiveHandler(product_object, place, process, who, printer_name=printer_name, movement_type=movement_type)
        elif movement_type == 'check':
            return CheckHandler(product_object, place, process, who, result=result, movement_type=movement_type)
        elif movement_type == 'trash':
            return TrashHandler(product_object, place, process, who, movement_type=movement_type)
        else:
            raise ValidationErrorWithCode(
                message='Brak obsługi dla tego typu ruchu',
                code='unsuported_movement_type'
            )
        

class BaseMovementHandler:
    def __init__(self, product_object, place, process, who, *, printer_name=None, result=None, movement_type=None):
        self.product_object = product_object
        self.place = place
        self.process = process
        self.who = who
        self.result = result
        self.printer_name = printer_name
        self.movement_type = movement_type

    def execute(self):
        raise NotImplementedError
    
    def _handle_orphaning(self, product_obj):
        # Dzieci ruszane razem ze swoim kartonem (mother == self.product_object) zostają w kartonie.
        detach_from_mother(product_obj, skip_mother=self.product_object)
    

class MoveHandler(BaseMovementHandler):
    def execute(self):
        self._move_product_object(self.product_object)

        for child in self.product_object.child_object.all():
            self._move_product_object(child)

    def _move_product_object(self, product_object):
        self.create_move_log(product_object) # I know it should be the last one but I need 'current_place' for admins
        self.delete_current_place(product_object)
        self.set_quarantin_if_needed(product_object)
        self.set_expire_if_needed(product_object)
        self._handle_orphaning(product_object)

    def create_move_log(self, product_object):
        ProductObjectProcessLog.objects.create(
            product_object=product_object,
            process=self.process,
            entry_time=timezone.now(),
            who_entry=self.who,
            place=product_object.current_place,
            movement_type=self.movement_type
        )

    def delete_current_place(self, product_object):
        product_object.current_place = None
        product_object.last_move = timezone.now()
        product_object.save()

    def set_quarantin_if_needed(self, product_object):
        for attr in ['defaults', 'starts', 'conditions']:
            conf = getattr(self.process, attr, None)
            if conf and conf.quranteen_time:
                product_object.quranteen_time = now() + timedelta(hours=conf.quranteen_time)
                product_object.save()
                return

    def set_expire_if_needed(self, product_object):
        for attr in ['defaults', 'starts', 'conditions']:
            conf = getattr(self.process, attr, None)
            if conf and conf.how_much_days_exp_date:
                product_object.exp_date_in_process = now().date() + timedelta(days=conf.how_much_days_exp_date)
                product_object.save()
                return
            

class ReceiveHandler(BaseMovementHandler):
    def execute(self):
        # Matka
        self._receive_product_object(self.product_object)

        # Dzieci
        for child in self.product_object.child_object.all():
            self._receive_product_object(child)

        self.set_killing_flag_on_false_if_need()
        close_empty_place_incident(getattr(self.place, 'group', None), self.who)

    def _receive_product_object(self, product_obj):
        self.set_current_place_and_process(product_obj)
        self.create_log(product_obj)
        self._handle_orphaning(product_obj)
        self.set_max_hours_on_product(product_obj)
        self.set_quarantin_if_needed(product_obj)

    def set_max_hours_on_product(self, product_object):
        conf = getattr(self.process, 'defaults', None)
        if conf and conf.how_much_hours_max_working:
            product_object.max_in_process = now() + timedelta(hours=conf.how_much_hours_max_working)
            product_object.save()

    def create_log(self, product_obj):
        ProductObjectProcessLog.objects.create(
            product_object=product_obj,
            process=self.process,
            entry_time=timezone.now(),
            who_entry=self.who,
            place=self.place,
            name_of_productig_product=self.printer_name, 
            movement_type=self.movement_type
        )

    def set_current_place_and_process(self, product_obj):
        product_obj.current_place = self.place
        product_obj.current_process = self.process
        product_obj.last_move = timezone.now()
        product_obj.save()
    
    def set_quarantin_if_needed(self, product_obj):
        for attr in ['defaults', 'starts', 'conditions']:
            conf = getattr(self.process, attr, None)
            if conf and conf.quranteen_time_receive is not None:
                product_obj.quranteen_time = now() + timedelta(minutes=conf.quranteen_time_receive)
                product_obj.save()
                return

    def set_killing_flag_on_false_if_need(self):
        if not self.process or not self.process.killing_app:
            return

        try:
            kill_flag = AppToKill.objects.get(line_name=self.place)
        except AppToKill.DoesNotExist:
            raise ValidationErrorWithCode(
                message='AppKill nie istnieje dla danego miejsca.',
                code='app_kill_no_exist'
            )

        if kill_flag:
            set_kill_flag(
                kill_flag, False,
                reason=f"poprawny ruch '{self.movement_type}' (SN {self.product_object.full_sn})",
                who=self.who,
            )


class CheckHandler(BaseMovementHandler):
    def execute(self):
        self.set_current_place_and_process()
        self.create_log()

    def create_log(self):
        ConditionLog.objects.create(process=self.process, product=self.product_object, result=self.result, who=self.who)
        ProductObjectProcessLog.objects.create(
            product_object=self.product_object,
            process=self.process,
            entry_time=timezone.now(),
            who_entry=self.who,
            place=None,
            movement_type=self.movement_type
        )
        
    def set_current_place_and_process(self):
        product_object = self.product_object
        product_object.current_process = self.process
        product_object.save()
    

class TrashHandler(BaseMovementHandler):

    def execute(self):
        self._trash_product_object(self.product_object)

    def _trash_product_object(self, product_obj):
        self.set_current_place_and_process(product_obj)
        self.create_log(product_obj)
        self.set_obj_as_ended(product_obj)
        # Złomowane dziecko musi wyjść z kartonu, inaczej karton nigdy się nie zamknie.
        self._handle_orphaning(product_obj)


    def create_log(self, product_obj):
        ProductObjectProcessLog.objects.create(
            product_object=product_obj,
            process=self.process,
            entry_time=timezone.now(),
            who_entry=self.who,
            place=self.place,
            name_of_productig_product=self.printer_name, 
            movement_type=self.movement_type
        )

    def set_current_place_and_process(self, product_obj):
        product_obj.current_place = self.place
        product_obj.current_process = self.process
        product_obj.last_move = timezone.now()
        product_obj.save()
    
    def set_obj_as_ended(self, product_obj):
        product_obj.end = True
        product_obj.save()

