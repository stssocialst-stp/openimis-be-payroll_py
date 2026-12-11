"""
Campos nia e beneficiaryStatus das linhas da folha de pagamento (BenefitConsumptionGQLType).
"""
from graphene import Schema
from graphene.test import Client

from core.models.openimis_graphql_test_case import openIMISGraphQLTestCase, BaseTestContext
from core.test_helpers import LogInHelper
from payroll.schema import Query, Mutation

QUERY = """
query ($payroll: UUID!) {
  benefitConsumptionByPayroll(payrollUuid: $payroll) {
    edges { node { code nia beneficiaryStatus } }
  }
}
"""


class BenefitConsumptionNiaTest(openIMISGraphQLTestCase):

    @classmethod
    def setUpTestData(cls):
        from contribution_plan.models import PaymentPlan
        from individual.models import Group, GroupIndividual, Individual
        from payroll.models import BenefitConsumption, Payroll, PayrollBenefitConsumption
        from social_protection.models import BenefitPlan, BeneficiaryStatus, GroupBeneficiary
        from social_protection.tests.data import service_add_payload

        cls.user = LogInHelper().get_or_create_user_api(username='folha_nia', roles=[7])
        benefit_plan = BenefitPlan(**{**service_add_payload, 'type': BenefitPlan.BenefitPlanType.GROUP_TYPE})
        benefit_plan.save(username=cls.user.username)
        payment_plan = PaymentPlan(code='PP-NIA', name='PFV', benefit_plan=benefit_plan, periodicity=1,
                                   calculation='32d96b58-898a-460a-b357-5fd4b95cd87c', json_ext={})
        payment_plan.save(username=cls.user.username)
        cls.payroll = Payroll(name='Folha Dezembro', payment_plan=payment_plan)
        cls.payroll.save(username=cls.user.username)

        def person(first, json_ext):
            individual = Individual(first_name=first, last_name='Teste', dob='1980-01-01', json_ext=json_ext)
            individual.save(user=cls.user)
            return individual

        def household(code, individual, status, member_deleted=False):
            group = Group(code=code, json_ext={})
            group.save(user=cls.user)
            gi = GroupIndividual(group=group, individual=individual, role=GroupIndividual.Role.HEAD,
                                 recipient_type=GroupIndividual.RecipientType.PRIMARY)
            gi.save(user=cls.user)
            if member_deleted:
                gi.delete(user=cls.user)
            GroupBeneficiary(group=group, benefit_plan=benefit_plan, status=status,
                             json_ext={}).save(username=cls.user.username)

        activa = person('Activa', {'agregado_id': 'FN1AA1'})
        household('FN1AA1', activa, BeneficiaryStatus.ACTIVE)
        suspensa = person('Suspensa', {'agregado_id': 'FN1AA2'})
        household('FN1AA2', suspensa, BeneficiaryStatus.SUSPENDED)
        # Óbito registado depois do pagamento: já não é membro activo do agregado
        falecida = person('Falecida', {'agregado_id': 'fn1aa3'})
        household('FN1AA3', falecida, BeneficiaryStatus.ACTIVE, member_deleted=True)

        for code, individual in (('BC-1', activa), ('BC-2', suspensa), ('BC-3', falecida)):
            benefit = BenefitConsumption(individual=individual, code=code, amount=1500, type='Cash')
            benefit.save(username=cls.user.username)
            PayrollBenefitConsumption(payroll=cls.payroll, benefit=benefit).save(username=cls.user.username)

    def setUp(self):
        super().setUp()
        self.gql_client = Client(Schema(query=Query, mutation=Mutation))
        self.gql_context = BaseTestContext(self.user)

    def test_nia_e_estado_no_programa(self):
        output = self.gql_client.execute(QUERY, context=self.gql_context.get_request(),
                                         variables={'payroll': str(self.payroll.id)})
        self.assertFalse(output.get('errors'), output.get('errors'))
        rows = {edge['node']['code']: (edge['node']['nia'], edge['node']['beneficiaryStatus'])
                for edge in output['data']['benefitConsumptionByPayroll']['edges']}
        self.assertEqual(rows, {
            'BC-1': ('FN1AA1', 'ACTIVE'),
            'BC-2': ('FN1AA2', 'SUSPENDED'),
            # já não é membro activo: o agregado do NIA guardado na pessoa, que continua no programa
            'BC-3': ('FN1AA3', 'ACTIVE'),
        })
