import logging
import pandas as pd
from io import BytesIO

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext as _

from core import datetime
from core.custom_filters import CustomFilterWizardStorage
from core.models import InteractiveUser
from core.services import BaseService
from core.signals import register_service_signal
from invoice.models import Bill, PaymentInvoice, DetailPaymentInvoice
from invoice.services import PaymentInvoiceService
from payment_cycle.models import PaymentCycle
from payroll.apps import PayrollConfig
from payroll.models import (
    PaymentPoint,
    Payroll,
    PayrollBenefitConsumption,
    BenefitConsumption,
    BenefitAttachment,
    BenefitConsumptionStatus
)
from payroll.tasks import send_requests_to_gateway_payment
from payroll.payments_registry import PaymentMethodStorage
from payroll.validation import PaymentPointValidation, PayrollValidation, BenefitConsumptionValidation, \
    validate_payment_date, validate_payment_date_update
from payroll.strategies import StrategyOfPaymentInterface
from calculation.services import get_calculation_object
from core.services.utils import output_exception, check_authentication
from contribution_plan.models import PaymentPlan
from social_protection.models import Beneficiary, BeneficiaryStatus, GroupBeneficiary, BenefitPlan
from tasks_management.apps import TasksManagementConfig
from tasks_management.models import Task
from tasks_management.services import TaskService, _get_std_task_data_payload

logger = logging.getLogger(__name__)


class PaymentPointService(BaseService):
    OBJECT_TYPE = PaymentPoint

    def __init__(self, user, validation_class=PaymentPointValidation):
        super().__init__(user, validation_class)

    @register_service_signal('payment_point_service.create')
    def create(self, obj_data):
        return super().create(obj_data)

    @register_service_signal('payment_point_service.update')
    def update(self, obj_data):
        return super().update(obj_data)

    @register_service_signal('payment_point_service.delete')
    def delete(self, obj_data):
        return super().delete(obj_data)


class PayrollService(BaseService):
    OBJECT_TYPE = Payroll

    def __init__(self, user, validation_class=PayrollValidation):
        super().__init__(user, validation_class)

    @check_authentication
    @register_service_signal('payroll_service.create')
    def create(self, obj_data):
        try:
            with transaction.atomic():
                obj_data = self._adjust_create_payload(obj_data)
                self._validate_payment_date(obj_data)
                from_failed_invoices_payroll_id = obj_data.pop("from_failed_invoices_payroll_id", None)
                payment_plan = self._get_payment_plan(obj_data)
                payment_cycle = self._get_payment_cycle(obj_data)
                date_valid_from, date_valid_to = self._get_dates_parameter(obj_data)
                payroll, dict_representation = self._save_payroll(obj_data)
                if not bool(from_failed_invoices_payroll_id):
                    beneficiaries_queryset = self._select_beneficiary_based_on_criteria(obj_data, payment_plan)
                    self._generate_benefits(
                        payment_plan,
                        beneficiaries_queryset,
                        date_valid_from,
                        date_valid_to,
                        payroll,
                        payment_cycle
                    )
                else:
                    self._move_benefit_consumptions(payroll, from_failed_invoices_payroll_id)
                self.create_accept_payroll_task(payroll.id, obj_data)
                return dict_representation
        except Exception as exc:
            return output_exception(model_name=self.OBJECT_TYPE.__name__, method="create", exception=exc)

    @check_authentication
    def create_async(self, obj_data):
        """
        Saves the payroll header immediately and dispatches benefit generation to Celery.
        The HTTP request returns in milliseconds; benefits are generated in the background.
        """
        try:
            obj_data = self._adjust_create_payload(obj_data)
            self._validate_payment_date(obj_data)
            from_failed_invoices_payroll_id = obj_data.pop("from_failed_invoices_payroll_id", None)

            with transaction.atomic():
                payroll, dict_representation = self._save_payroll(obj_data)

            if not bool(from_failed_invoices_payroll_id):
                from payroll.tasks import generate_payroll_benefits_task
                generate_payroll_benefits_task.delay(str(payroll.id), str(self.user.id))
            else:
                with transaction.atomic():
                    self._move_benefit_consumptions(payroll, from_failed_invoices_payroll_id)
                self.create_accept_payroll_task(payroll.id, obj_data)

            return dict_representation
        except Exception as exc:
            return output_exception(model_name=self.OBJECT_TYPE.__name__, method="create", exception=exc)

    def _finalize_payroll_async(self, payroll):
        """
        Called from Celery. Generates benefits from the already-saved payroll header
        and creates the approval task. All context is reconstructed from the payroll record.
        """
        try:
            obj_data = {'json_ext': payroll.json_ext}
            payment_plan = payroll.payment_plan
            payment_cycle = payroll.payment_cycle
            date_valid_from = payroll.date_valid_from
            date_valid_to = payroll.date_valid_to

            beneficiaries_queryset = self._select_beneficiary_based_on_criteria(obj_data, payment_plan)
            with transaction.atomic():
                self._generate_benefits(
                    payment_plan,
                    beneficiaries_queryset,
                    date_valid_from,
                    date_valid_to,
                    payroll,
                    payment_cycle,
                )
                self.create_accept_payroll_task(payroll.id, obj_data)
        except Exception as exc:
            logger.error(f"[Payroll] _finalize_payroll_async failed for payroll {payroll.id}: {exc}")
            raise

    @register_service_signal('payroll_service.update')
    def update(self, obj_data):
        raise NotImplementedError()

    @check_authentication
    @register_service_signal('payroll_service.delete')
    def delete(self, obj_data):
        payroll_to_delete = Payroll.objects.get(id=obj_data['id'])
        data = {'id': payroll_to_delete.id}
        TaskService(self.user).create({
            'source': 'payroll_delete',
            'entity': payroll_to_delete,
            'status': Task.Status.RECEIVED,
            'executor_action_event': TasksManagementConfig.default_executor_event,
            'business_event': PayrollConfig.payroll_delete_event,
            'data': _get_std_task_data_payload(data)
        })

    @check_authentication
    @register_service_signal('payroll_service.attach_benefit_to_payroll')
    def attach_benefit_to_payroll(self, payroll_id, benefit_id):
        payroll_benefit = PayrollBenefitConsumption(payroll_id=payroll_id, benefit_id=benefit_id)
        payroll_benefit.save(username=self.user.username)

    @register_service_signal('payroll_service.create_task')
    def create_accept_payroll_task(self, payroll_id, obj_data):
        payroll_to_accept = Payroll.objects.get(id=payroll_id)
        data = {**obj_data, 'id': payroll_id}
        TaskService(self.user).create({
            'source': 'payroll',
            'entity': payroll_to_accept,
            'status': Task.Status.RECEIVED,
            'executor_action_event': TasksManagementConfig.default_executor_event,
            'business_event': PayrollConfig.payroll_accept_event,
            'data': _get_std_task_data_payload(data)
        })

    @register_service_signal('payroll_service.close_payroll')
    def close_payroll(self, obj_data):
        payroll_to_close = Payroll.objects.get(id=obj_data['id'])
        data = {'id': payroll_to_close.id}
        TaskService(self.user).create({
            'source': 'payroll_reconciliation',
            'entity': payroll_to_close,
            'status': Task.Status.RECEIVED,
            'executor_action_event': TasksManagementConfig.default_executor_event,
            'business_event': PayrollConfig.payroll_reconciliation_event,
            'data': _get_std_task_data_payload(data)
        })

    @register_service_signal('payroll_service.reject_approve_payroll')
    def reject_approved_payroll(self, obj_data):
        payroll_to_reject = Payroll.objects.get(id=obj_data['id'])
        data = {'id': payroll_to_reject.id}
        TaskService(self.user).create({
            'source': 'payroll_reject',
            'entity': payroll_to_reject,
            'status': Task.Status.RECEIVED,
            'executor_action_event': TasksManagementConfig.default_executor_event,
            'business_event': PayrollConfig.payroll_reject_event,
            'data': _get_std_task_data_payload(data)
        })

    def make_payment_for_payroll(self, obj_data):
        payroll_id = obj_data['id']
        send_requests_to_gateway_payment.delay(payroll_id, self.user.id)

    @check_authentication
    @register_service_signal('payroll_service.update_payment_date')
    def update_payment_date(self, obj_data):
        try:
            with transaction.atomic():
                payroll = Payroll.objects.select_for_update().get(id=obj_data['id'], is_deleted=False)
                errors = validate_payment_date_update(payroll, obj_data)
                if errors:
                    raise ValidationError(errors)
                payroll.payment_date = obj_data['payment_date']
                return self.save_instance(payroll)
        except Exception as exc:
            return output_exception(model_name=self.OBJECT_TYPE.__name__, method="update", exception=exc)

    def _validate_payment_date(self, obj_data):
        errors = validate_payment_date(obj_data)
        if errors:
            raise ValidationError(errors)

    def _save_payroll(self, obj_data):
        obj_ = self.OBJECT_TYPE(**obj_data)
        dict_representation = self.save_instance(obj_)
        payroll_id = dict_representation["data"]["id"]
        payroll = Payroll.objects.get(id=payroll_id)
        return payroll, dict_representation

    def _get_payment_plan(self, obj_data):
        payment_plan_id = obj_data.get("payment_plan_id")
        payment_plan = PaymentPlan.objects.get(id=payment_plan_id)
        return payment_plan

    def _get_payment_cycle(self, obj_data):
        payment_cycle_id = obj_data.get("payment_cycle_id")
        payment_cycle = PaymentCycle.objects.get(id=payment_cycle_id)
        return payment_cycle

    def _get_dates_parameter(self, obj_data):
        date_valid_from = obj_data.get('date_valid_from', None)
        date_valid_to = obj_data.get('date_valid_to', None)
        return date_valid_from, date_valid_to

    def _select_beneficiary_based_on_criteria(self, obj_data, payment_plan):
        json_ext = obj_data.get("json_ext")
        custom_filters = [
            criterion["custom_filter_condition"]
            for criterion in json_ext.get("advanced_criteria", [])
        ] if json_ext else []

        base_beneficiary_queryset = Beneficiary.objects.all()
        if payment_plan.benefit_plan and payment_plan.benefit_plan.type == BenefitPlan.BenefitPlanType.GROUP_TYPE:
            base_beneficiary_queryset = GroupBeneficiary.objects.all()

        beneficiaries_queryset = base_beneficiary_queryset.filter(
            benefit_plan__id=payment_plan.benefit_plan.id if payment_plan.benefit_plan else None,
            status=BeneficiaryStatus.ACTIVE,
            is_deleted=False,
        )

        if custom_filters:
            beneficiaries_queryset = CustomFilterWizardStorage.build_custom_filters_queryset(
                PayrollConfig.name,
                "BenefitPlan",
                custom_filters,
                beneficiaries_queryset,
            )

        return beneficiaries_queryset

    def _generate_benefits(self, payment_plan, beneficiaries_queryset, date_from, date_to, payroll, payment_cycle):
        calculation = get_calculation_object(payment_plan.calculation)
        if calculation is None:
            return
        calculation.calculate_if_active_for_object(
            payment_plan,
            user_id=self.user.id,
            start_date=date_from, end_date=date_to,
            beneficiaries_queryset=beneficiaries_queryset,
            payroll=payroll,
            payment_cycle=payment_cycle
        )

    @transaction.atomic
    def _move_benefit_consumptions(self, payroll, from_payroll_id):
        payroll_benefits = PayrollBenefitConsumption.objects.filter(
            payroll_id=from_payroll_id,
            benefit__status__in=[BenefitConsumptionStatus.ACCEPTED, BenefitConsumptionStatus.APPROVE_FOR_PAYMENT]
        )
        payroll_benefits.update(payroll=payroll)
        benefits = BenefitConsumption.objects.filter(payrollbenefitconsumption__payroll=payroll)
        benefits.update(status=BenefitConsumptionStatus.ACCEPTED)


class BenefitConsumptionService(BaseService):
    OBJECT_TYPE = BenefitConsumption

    def __init__(self, user, validation_class=BenefitConsumptionValidation):
        super().__init__(user, validation_class)

    @check_authentication
    @register_service_signal('benefit_consumption_service.create')
    def create(self, obj_data):
        return super().create(obj_data)

    @register_service_signal('benefit_consumption_service.update')
    def update(self, obj_data):
        return super().update(obj_data)

    @check_authentication
    @register_service_signal('benefit_consumption_service.delete')
    def delete(self, obj_data):
        benefit_to_delete = BenefitConsumption.objects.get(id=obj_data['id'])
        benefit_to_delete.status = BenefitConsumptionStatus.PENDING_DELETION
        benefit_to_delete.save(username=self.user.username)
        data = {'id': benefit_to_delete.id}
        TaskService(self.user).create({
            'source': 'benefit_delete',
            'entity': benefit_to_delete,
            'status': Task.Status.RECEIVED,
            'executor_action_event': TasksManagementConfig.default_executor_event,
            'business_event': PayrollConfig.benefit_delete_event,
            'data': _get_std_task_data_payload(data)
        })

    @check_authentication
    @register_service_signal('benefit_consumption_service.create_or_update_benefit_attachment')
    def create_or_update_benefit_attachment(self, bills_queryset, benefit_id):
        # remove first old attachments and save the new one
        BenefitAttachment.objects.filter(benefit_id=benefit_id).delete()
        # save new bill attachments
        for bill in bills_queryset:
            benefit_attachment = BenefitAttachment(bill_id=bill.id, benefit_id=benefit_id)
            benefit_attachment.save(username=self.user.username)


class CsvReconciliationService:
    def __init__(self, user: InteractiveUser):
        self.user = user

    @staticmethod
    def _build_filename(payroll, ext='csv'):
        import re
        raw_name = (payroll.name or str(payroll.id)).strip()
        slug = re.sub(r'[^A-Za-z0-9._-]+', '_', raw_name).strip('_') or 'folha'
        ref_date = getattr(payroll, 'payment_date', None) or getattr(payroll, 'date_created', None)
        period = ref_date.strftime('%Y-%m') if ref_date else ''
        if period and period not in slug:
            return f"reconciliacao_{slug}_{period}.{ext}"
        return f"reconciliacao_{slug}.{ext}"

    @staticmethod
    def _map_payroll_status(status):
        mapping = {
            'PENDING_APPROVAL': 'Pendente de aprovação',
            'APPROVE_FOR_PAYMENT': 'Aprovada para pagamento',
            'RECONCILED': 'Conciliada',
            'REJECTED': 'Rejeitada',
            'CLOSED': 'Encerrada',
            'CREATED': 'Criada',
        }
        return mapping.get(status, status or '')

    @staticmethod
    def _map_payment_status(status):
        mapping = {
            'RECONCILED': 'Efetivado',
            'REJECTED': 'Rejeitado',
            'APPROVE_FOR_PAYMENT': 'Pendente',
            'ACCEPTED': 'Pendente',
            'CREATED': 'Pendente',
        }
        return mapping.get(status, status or '')

    @staticmethod
    def _map_non_payment_reason(bc_json):
        if not isinstance(bc_json, dict):
            return ''
        reason = bc_json.get('bistp_rejection_reason') or bc_json.get('bistp_skip_reason') or ''
        friendly = {
            'nib_ausente': 'NIB ausente',
            'batch_falhou': 'Envio falhou',
            'envio_falhou': 'Envio falhou',
        }
        return friendly.get(reason, str(reason).strip())

    def _build_reconciliation_dataframe(self, payroll):
        from individual.models import GroupIndividual
        from payroll import csu2026

        bc_qs = self._get_benefit_consumption_qs(payroll)
        # Retrieve the basic fields + individual/json_ext in a single query (no N+1)
        field_keys = list(PayrollConfig.csv_reconciliation_field_mapping.keys())
        extra_query_fields = [
            'json_ext', 'individual_id', 'individual__json_ext', 'individual__nib',
            'status', 'receipt',
        ]
        query_fields = list(dict.fromkeys([*field_keys, *extra_query_fields]))
        records = list(bc_qs.values(*query_fields))

        # Batch-load household (NIA, distrito, localidade) for all individuals in 1 query
        ind_ids = list({r['individual_id'] for r in records if r.get('individual_id')})
        households = {}
        if ind_ids:
            for gi in (
                GroupIndividual.objects
                .filter(individual_id__in=ind_ids, is_deleted=False, group__is_deleted=False)
                .select_related('group', 'group__location')
                .order_by('date_created')
            ):
                if gi.individual_id in households:
                    continue
                grp = gi.group
                grp_json = grp.json_ext or {}
                loc = csu2026.as_text(
                    grp_json.get(csu2026.DISPLAY_LOCALITY)
                    or (grp_json.get('csu2026_agregado') or {}).get('localidade')
                ) or ''
                distrito = grp.location.name if getattr(grp, 'location', None) else ''
                households[gi.individual_id] = (grp.code or '', distrito, loc)

        def _txt(val):
            return str(val).strip() if val not in (None, '') else ''

        extra_info_keys = set()
        extra_info_dicts = []
        enriched = {
            'NIA': [],
            'Distrito': [],
            'Localidade': [],
            'NIB': [],
            'PAN': [],
            'Subconta': [],
            'Data efetiva do pagamento': [],
            'Estado do pagamento': [],
            'Motivo do não pagamento': [],
            'Referência bancária': [],
        }

        keep_keys = set(field_keys)
        for record in records:
            bc_json = record.get('json_ext') if 'json_ext' in keep_keys else record.pop('json_ext', None)
            ind_id = record.get('individual_id') if 'individual_id' in keep_keys else record.pop('individual_id', None)
            ind_json = record.get('individual__json_ext') if 'individual__json_ext' in keep_keys else record.pop('individual__json_ext', None)
            ind_nib = record.get('individual__nib') if 'individual__nib' in keep_keys else record.pop('individual__nib', None)
            status_val = record.get('status') if 'status' in keep_keys else record.pop('status', None)
            receipt_val = record.get('receipt') if 'receipt' in keep_keys else record.pop('receipt', None)

            bc_json = bc_json if isinstance(bc_json, dict) else {}
            ind_json = ind_json if isinstance(ind_json, dict) else {}

            extra_info = bc_json.get('extra_info', {}) if isinstance(bc_json.get('extra_info'), dict) else {}
            extra_info_keys.update(extra_info.keys())
            extra_info_dicts.append(extra_info)

            nia, distrito, localidade = households.get(ind_id, ('', '', ''))
            if not nia:
                nia = _txt(ind_json.get('agregado_id'))
            if not distrito:
                distrito = _txt(ind_json.get('distrito'))
            if not localidade:
                localidade = _txt(ind_json.get('localidade'))

            nib = _txt(ind_json.get('NIB') or ind_json.get('nib') or ind_nib or bc_json.get('bistp_nib_number'))
            pan = _txt(ind_json.get('pan'))
            subconta = _txt(ind_json.get('subconta'))

            enriched['NIA'].append(nia)
            enriched['Distrito'].append(distrito)
            enriched['Localidade'].append(localidade)
            enriched['NIB'].append(nib)
            enriched['PAN'].append(pan)
            enriched['Subconta'].append(subconta)
            enriched['Data efetiva do pagamento'].append(_txt(bc_json.get('bistp_processed_datetime')))
            enriched['Estado do pagamento'].append(self._map_payment_status(status_val))
            enriched['Motivo do não pagamento'].append(self._map_non_payment_reason(bc_json))
            enriched['Referência bancária'].append(_txt(receipt_val))

        # Convert to DataFrame
        df = pd.DataFrame.from_records(records)

        for key in extra_info_keys:
            if key not in df.columns:
                df[key] = None

        # Add paid extra field
        if not df.empty:
            df[PayrollConfig.csv_reconciliation_paid_extra_field] = df.apply(
                lambda row: self._fill_paid_column(row), axis=1
            )
        else:
            df[PayrollConfig.csv_reconciliation_paid_extra_field] = []

        df.rename(columns=PayrollConfig.csv_reconciliation_field_mapping, inplace=True)

        if 'Payroll Status' in df.columns:
            df['Payroll Status'] = df['Payroll Status'].map(self._map_payroll_status)
        if 'Status' in df.columns:
            df['Status'] = df['Status'].map(self._map_payment_status)

        # Add enriched columns
        for col_name, values in enriched.items():
            df[col_name] = values

        # Add extra_info fields at the end of the DataFrame
        for key in extra_info_keys:
            df[key] = [extra_info_dict.get(key, None) for extra_info_dict in extra_info_dicts]

        return df

    def download_reconciliation(self, payroll_id, file_format='csv'):
        payroll = self._resolve_payroll(payroll_id)
        df = self._build_reconciliation_dataframe(payroll)
        in_memory_file = BytesIO()

        if (file_format or 'csv').lower() == 'xlsx':
            import openpyxl
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = 'Reconciliacao'
            headers = list(df.columns)
            ws.append(headers)
            text_cols = {'NIA', 'NIB', 'PAN', 'Subconta', 'Referência bancária', 'Receipt', 'Code'}
            text_col_indices = {i + 1 for i, h in enumerate(headers) if h in text_cols}
            for row_idx, row in enumerate(df.itertuples(index=False, name=None), start=2):
                ws.append(list(row))
                for col_idx in text_col_indices:
                    cell = ws.cell(row=row_idx, column=col_idx)
                    if cell.value is not None:
                        cell.value = str(cell.value)
                    cell.number_format = '@'
            wb.save(in_memory_file)
            in_memory_file.seek(0)
            return in_memory_file, self._build_filename(payroll, 'xlsx')

        # BytesIO is duck-typed as a file object, so it can be passed to df.to_csv
        # noinspection PyTypeChecker
        df.to_csv(in_memory_file, index=False)
        in_memory_file.seek(0)
        return in_memory_file, self._build_filename(payroll, 'csv')

    def upload_reconciliation(self, payroll_id, file, upload):
        payroll = self._resolve_payroll(payroll_id)
        upload.payroll = payroll
        upload.status = upload.Status.IN_PROGRESS
        upload.save(username=self.user.login_name)
        if not file:
            raise ValueError(_('csv_reconciliation.validation.file_required'))
        df = pd.read_csv(file)
        self._validate_dataframe(df)
        df.rename(columns={v: k for k, v in PayrollConfig.csv_reconciliation_field_mapping.items()}, inplace=True)

        affected_rows = 0
        skipped_items = 0
        total_number_of_benefits_in_file = len(df)

        df[PayrollConfig.csv_reconciliation_errors_column] = df.apply(lambda row: self._reconcile_row(payroll, row),
                                                                      axis=1)

        for _, row in df.iterrows():
            if not pd.isna(row[PayrollConfig.csv_reconciliation_errors_column]):
                skipped_items += 1
            else:
                affected_rows += 1

        summary = {
            'affected_rows': affected_rows,
            'total_number_of_benefits_in_file': total_number_of_benefits_in_file,
            'skipped_items': skipped_items
        }

        error_df = df[df[PayrollConfig.csv_reconciliation_errors_column].apply(lambda x: bool(x))]
        if not error_df.empty:
            in_memory_file = BytesIO()
            df.rename(columns={k: v for k, v in PayrollConfig.csv_reconciliation_field_mapping.items()}, inplace=True)
            df.to_csv(in_memory_file, index=False)
            return in_memory_file, error_df.set_index(PayrollConfig.csv_reconciliation_code_column)\
                                   [PayrollConfig.csv_reconciliation_errors_column].to_dict(), summary
        return file, None, summary

    def _get_benefit_consumption_qs(self, payroll):
        qs = BenefitConsumption.objects.filter(payrollbenefitconsumption__payroll=payroll, is_deleted=False)
        if not qs.exists():
            raise ValueError('csv_reconciliation.validation.no_benefit_consumption_for_payroll')
        return qs

    def _validate_dataframe(self, df):
        if df is None:
            raise ValueError(_("Unknown error while loading import file"))
        if df.empty:
            raise ValueError(_("Import file is empty"))
        if PayrollConfig.csv_reconciliation_errors_column in df.columns:
            raise ValueError(_("Column errors in csv."))
        reconciled_values = (BenefitConsumptionStatus.RECONCILED, 'Efetivado')
        if 'Status' in df.columns:
            if df[PayrollConfig.csv_reconciliation_status_column].isin(reconciled_values).all():
                raise ValueError(_("All of the Benefit Consumptions have been already reconciled."))

    def _fill_paid_column(self, row):
        if (PayrollConfig.csv_reconciliation_status_column in row
                and row[PayrollConfig.csv_reconciliation_status_column] in (BenefitConsumptionStatus.RECONCILED, 'Efetivado')):
            return PayrollConfig.csv_reconciliation_paid_yes
        else:
            return None

    def _resolve_payroll(self, payroll_id):
        if not payroll_id:
            raise ValueError('csv_reconciliation.validation.payroll_id_required')
        payroll = Payroll.objects.filter(id=payroll_id, is_deleted=False).first()
        if not payroll:
            raise ValueError('csv_reconciliation.validation.payroll_not_found')
        return payroll

    def _reconcile_row(self, payroll, row):
        errors = []
        bc = BenefitConsumption.objects.filter(code=row['code'], is_deleted=False).first()
        if not bc:
            errors.append(_('benefit_consumption_not_found'))
        if not bc.payrollbenefitconsumption_set.filter(payroll=payroll).exists():
            errors.append(_('benefit_consumption_not_in_payroll'))
        if (row[PayrollConfig.csv_reconciliation_paid_extra_field]
                and row[PayrollConfig.csv_reconciliation_paid_extra_field]
                not in [PayrollConfig.csv_reconciliation_paid_yes, PayrollConfig.csv_reconciliation_paid_no]):
            errors.append(_('paid_column_invalid_value'))

        if not row[PayrollConfig.csv_reconciliation_receipt_column]:
            errors.append(_('receipt_required'))

        if bc and bc.status != row['status']:
            errors.append(_('status_not_matching'))

        if (not errors
                and (row[PayrollConfig.csv_reconciliation_paid_extra_field] == PayrollConfig.csv_reconciliation_paid_yes
                     and bc.status == BenefitConsumptionStatus.ACCEPTED)):
            self._reconcile_bc(row, bc)

        return errors if errors else None

    def _reconcile_bc(self, row, bc):
        bc.status = BenefitConsumptionStatus.RECONCILED
        bc.receipt = row[PayrollConfig.csv_reconciliation_receipt_column]
        extra_info = {k: row[k] for k in row.index
                      if k not in PayrollConfig.csv_reconciliation_field_mapping and not pd.isna(row[k])}
        bc.json_ext = {'extra_info': extra_info}
        bc.save(username=self.user.login_name)
        bill = Bill.objects.filter(benefitattachment__benefit=bc, is_deleted=False).first()
        if bill:
            self._reconcile_bill(row, bill)

    def _reconcile_bill(self, row, bill):
        current_date = datetime.date.today()
        bill.status = Bill.Status.RECONCILIATED
        bill.date_payed = current_date
        bill.save(username=self.user.login_name)

        bill_payment = {
            "code_tp": bill.code_tp,
            "code_ext": bill.code_ext,
            "code_receipt": bill.code,
            "label": bill.terms,
            'reconciliation_status': PaymentInvoice.ReconciliationStatus.RECONCILIATED,
            "fees": 0.0,
            "amount_received": bill.amount_total,
            "date_payment": current_date,
            'payment_origin': "online payment",
            'payer_ref': 'payment reference',
            'payer_name': 'payer name',
            "json_ext": {}
        }

        bill_payment_details = {
            'subject_type': ContentType.objects.get_for_model(bill),
            'subject': bill,
            'status': DetailPaymentInvoice.DetailPaymentStatus.ACCEPTED,
            'fees': 0.0,
            'amount': bill.amount_total,
            'reconcilation_id': row[PayrollConfig.csv_reconciliation_receipt_column],
            'reconcilation_date': current_date,
        }
        bill_payment_details = DetailPaymentInvoice(**bill_payment_details)
        payment_service = PaymentInvoiceService(self.user)
        payment_service.create_with_detail(bill_payment, bill_payment_details)
