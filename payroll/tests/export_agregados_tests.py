"""
Exportação dos agregados do programa (groupBeneficiaryExport): filtro por estado e nome do chefe; e o
endpoint que diz ao frontend se o utilizador pode carregar a lista de pagamento.
"""
import io
import json
from types import SimpleNamespace

import pandas as pd
from django.test import TestCase
from graphene import Schema
from graphene.test import Client
from rest_framework.test import APIRequestFactory, force_authenticate

from core.models.openimis_graphql_test_case import openIMISGraphQLTestCase, BaseTestContext
from core.test_helpers import LogInHelper


class ExportAgregadosTest(openIMISGraphQLTestCase):

    @classmethod
    def setUpTestData(cls):
        from individual.models import Group, GroupIndividual, Individual
        from social_protection.models import BenefitPlan, BeneficiaryStatus, GroupBeneficiary
        from social_protection.tests.data import service_add_payload

        cls.user = LogInHelper().get_or_create_user_api(username='export_agregados', roles=[7])
        cls.benefit_plan = BenefitPlan(**{**service_add_payload, 'type': BenefitPlan.BenefitPlanType.GROUP_TYPE})
        cls.benefit_plan.save(username=cls.user.username)

        def household(code, head, other, status, account=None):
            group = Group(code=code, json_ext={})
            group.save(user=cls.user)
            for first, role, json_ext in ((other, GroupIndividual.Role.SON, {}),
                                          (head, GroupIndividual.Role.HEAD, account or {})):
                individual = Individual(first_name=first, last_name='Teste', dob='1980-01-01', json_ext=json_ext)
                individual.save(user=cls.user)
                recipient = GroupIndividual.RecipientType.PRIMARY if account else None
                GroupIndividual(group=group, individual=individual, role=role,
                                recipient_type=recipient).save(user=cls.user)
            GroupBeneficiary(group=group, benefit_plan=cls.benefit_plan, status=status,
                             json_ext={}).save(username=cls.user.username)

        household('EX1AA1', 'Activa', 'Filho1', BeneficiaryStatus.ACTIVE,
                  account={'NIB': '000100000012345678901', 'pan': '4000123412341234', 'subconta': '77'})
        household('EX1AA2', 'Suspensa', 'Filho2', BeneficiaryStatus.SUSPENDED)

    def _export(self, status=None):
        from core.models import ExportableQueryModel
        from social_protection.schema import Query, Mutation

        status_arg = f', status: {status}' if status else ''  # enum GroupBeneficiaryStatus
        query = f'''
        query {{
          groupBeneficiaryExport(
            benefitPlan_Id: "{self.benefit_plan.id}"{status_arg},
            fields: ["group.id", "group.code", "status", "jsonExt"],
            fieldsColumns: {json.dumps(json.dumps({
                "group__code": "NIA", "status": "Estado", "group__head_name": "Chefe do agregado",
                "group__nib": "NIB", "group__pan": "PAN", "group__subconta": "Subconta"}))}
          )
        }}'''
        output = Client(Schema(query=Query, mutation=Mutation)).execute(
            query, context=BaseTestContext(self.user).get_request())
        self.assertFalse(output.get('errors'), output.get('errors'))
        export = ExportableQueryModel.objects.get(name=output['data']['groupBeneficiaryExport'])
        content = export.content.read()
        return pd.read_csv(io.StringIO(content.decode() if isinstance(content, bytes) else content), dtype=str)

    def test_nome_do_chefe(self):
        df = self._export()
        rows = dict(zip(df['NIA'], df['Chefe do agregado']))
        self.assertEqual(rows, {'EX1AA1': 'Activa Teste', 'EX1AA2': 'Suspensa Teste'})

    def test_dados_bancarios_do_titular(self):
        df = self._export().set_index('NIA')
        self.assertEqual(list(df.loc['EX1AA1', ['NIB', 'PAN', 'Subconta']]),
                         ['000100000012345678901', '4000123412341234', '77'])
        # sem titular (PRIMARY) as colunas ficam vazias
        self.assertTrue(df.loc['EX1AA2', ['NIB', 'PAN', 'Subconta']].isna().all())

    def test_filtro_por_estado(self):
        df = self._export(status='SUSPENDED')
        self.assertEqual(list(df['NIA']), ['EX1AA2'])
        self.assertEqual(list(df['Estado']), ['SUSPENDED'])


class AcessoCarregamentoTest(TestCase):

    def _get(self, is_staff, rights):
        from payroll.views_beneficiarios import beneficiarios_importar_acesso

        user = SimpleNamespace(is_authenticated=True, is_staff=is_staff,
                               has_perms=lambda perms: all(p in rights for p in perms))
        request = APIRequestFactory().get('/api/payroll/beneficiarios/importar/acesso/')
        force_authenticate(request, user=user)
        response = beneficiarios_importar_acesso(request)
        self.assertEqual(response.status_code, 200)
        return response.data['pode_carregar']

    def test_acesso(self):
        self.assertTrue(self._get(True, []))
        self.assertTrue(self._get(False, ['208001']))
        self.assertFalse(self._get(False, []))
