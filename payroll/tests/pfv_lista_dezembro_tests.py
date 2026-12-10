"""
Lista de pagamento PFV de Dezembro 2026 (validação DPSSF de 10/12/2026): saídas suspensas no programa,
correcção de nome do titular, mudança de chefe e registo de óbito.
"""
import os
import tempfile
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from payroll.tests.csu2026_chefe_tests import write_workbook

LIST_HEADERS = ['nome_chefe', 'distrito', 'categoria_eligibilidade', 'agregado_id', 'sexo_chefe', 'data_n',
                'bilhete_didentidade', 'pan', 'subconta', 'NIBs', 'valor', 'Situação', 'INDEX CSU2026']
CHEFE = 'CHEFE do agregado famíliar'
NETO = 'NETO(A) do chefe do agregado famíliar'


def list_row(name, nia, index, bi=None, nib='000100000000000000001'):
    return [name, '', 'PFV 2026', nia, 'F', None, bi, f'PAN{nia}', f'SUB{nia}', nib, 1500, 'Mantém', index]


class PfvListaDezembroTest(TestCase):

    @classmethod
    def setUpTestData(cls):
        from core.test_helpers import LogInHelper
        from location.models import Location
        from social_protection.models import BenefitPlan, BeneficiaryStatus, GroupBeneficiary
        from social_protection.tests.data import service_add_payload

        cls.user = LogInHelper().get_or_create_user_api(username='pfv_dezembro')
        cls.district = Location.objects.filter(type='D', validity_to__isnull=True).first()
        cls.benefit_plan = BenefitPlan(**{**service_add_payload, 'type': BenefitPlan.BenefitPlanType.GROUP_TYPE})
        cls.benefit_plan.save(username=cls.user.username)

        # Nome do titular corrigido pela DPSSF (como XU2HP1)
        cls.group_name, (cls.adelina,) = cls._household('TS2AA1', '601', [
            ('Adelina', 'Correia', 'HEAD', CHEFE, 'F', '133')])
        # Chefe falecida; o neto passa a chefe e titular (como XN8GE8)
        cls.group_death, (cls.piquinina, cls.edmer) = cls._household('TS2AA2', '602', [
            ('Piquinina', 'Esteves', 'HEAD', CHEFE, 'F', '234'),
            ('Edmer', 'Quaresma', 'GRANDSON', NETO, 'M', None)])
        # Saída da lista
        cls.group_out, _ = cls._household('TS2AA3', '603', [('Rosa', 'Neves', 'HEAD', CHEFE, 'F', '345')])

        for group in (cls.group_name, cls.group_death, cls.group_out):
            GroupBeneficiary(group=group, benefit_plan=cls.benefit_plan, status=BeneficiaryStatus.ACTIVE,
                             json_ext={}).save(username=cls.user.username)

    @classmethod
    def _household(cls, code, index, people):
        from individual.models import Group, GroupIndividual, Individual

        group = Group(code=code, location=cls.district, json_ext={})
        group.save(user=cls.user)
        individuals = []
        for position, (first, last, role, relation, sex, bi) in enumerate(people):
            json_ext = {'csu2026': {'index': index, 'respostas': {}, 'parentesco': relation}, 'sexo': sex}
            if bi:
                json_ext['bilhete_didentidade'] = bi
            if role == 'HEAD':
                json_ext['csu2026_agregado'] = {'index': index}
            individual = Individual(first_name=first, last_name=last, dob='1990-01-01', json_ext=json_ext)
            individual.save(user=cls.user)
            gi = GroupIndividual(group=group, individual=individual, role=role)
            if position == 0:
                gi.recipient_type = GroupIndividual.RecipientType.PRIMARY
            gi.save(user=cls.user)
            individuals.append(individual)
        group.json_ext = {'csu2026_agregado': {'index': index}}
        group.save(user=cls.user)
        return group, individuals

    def _corrections(self, new_name='Adelaide Correia', extra=()):
        handle, path = tempfile.mkstemp(suffix='.csv')
        with os.fdopen(handle, 'w', encoding='utf-8') as out:
            out.write('tipo,index,valor_anterior,valor_novo,referencia\n')
            out.write(f'NOME,601,Adelina Correia,{new_name},Email DPSSF 10/12\n')
            for line in extra:
                out.write(line + '\n')
        self.addCleanup(os.remove, path)
        return path

    @staticmethod
    def _rows(nib_601='000100000000000000601', nib_602='000100000000000000602'):
        return [
            list_row('Adelaide Correia', 'TS2AA1', '601', bi=133, nib=nib_601),
            list_row('Edmer Quaresma', 'TS2AA2', '602', nib=nib_602),
        ]

    def _import(self, corrections=None, rows=None, **options):
        path = write_workbook(self, (('Folha1', LIST_HEADERS, rows or self._rows()),))
        out = StringIO()
        call_command('import_beneficiarios_excel', path, username=self.user.username,
                     benefit_plan_id=str(self.benefit_plan.id), suspender_ausentes=True,
                     correcoes=corrections or self._corrections(), stdout=out, **options)
        return out.getvalue()

    def _status(self, group):
        from social_protection.models import GroupBeneficiary

        return GroupBeneficiary.objects.get(group=group, benefit_plan=self.benefit_plan).status

    def _roles(self, group):
        from individual.models import GroupIndividual

        return {gi.individual.first_name: (gi.role, gi.recipient_type)
                for gi in GroupIndividual.objects.filter(group=group, is_deleted=False).select_related('individual')}

    def test_dry_run_nao_grava(self):
        output = self._import(dry_run=True)
        self.assertIn('NIA TS2AA3 — suspenso no programa', output)
        self.assertEqual(self._status(self.group_out), 'ACTIVE')
        self.adelina.refresh_from_db()
        self.assertEqual(self.adelina.first_name, 'Adelina')

    def test_lista_de_dezembro(self):
        from individual.models import Group, Individual

        output = self._import()
        self.assertIn('Suspensos (fora da lista) : 1', output)

        # Saída: suspensa no programa, sem apagar nada; as outras continuam activas
        self.assertEqual(self._status(self.group_out), 'SUSPENDED')
        self.assertEqual(self._status(self.group_name), 'ACTIVE')
        self.assertFalse(Group.objects.get(id=self.group_out.id).is_deleted)

        # Correcção de nome: o titular do CSU fica com o nome da DPSSF, também nos ecrãs e no Group
        adelina = Individual.objects.get(id=self.adelina.id)
        self.assertEqual((adelina.first_name, adelina.last_name, adelina.nib),
                         ('Adelaide', 'Correia', '000100000000000000601'))
        self.assertEqual(adelina.json_ext['nome'], 'Adelaide Correia')
        self.assertEqual(Group.objects.get(id=self.group_name.id).json_ext['nome'], 'Adelaide Correia')
        self.assertIn('nome Adelina Correia → Adelaide Correia', output)

        # Mudança de chefe: o neto passa a chefe e titular; a avó fica GRANDMOTHER
        self.assertEqual(self._roles(self.group_death),
                         {'Edmer': ('HEAD', 'PRIMARY'), 'Piquinina': ('GRANDMOTHER', None)})

        # Segunda passagem: a correcção já está feita e o suspenso continua suspenso
        output = self._import()
        self.assertNotIn('nome Adelina', output)
        self.assertIn('Suspensos (fora da lista) : 0', output)

    def test_agregado_suspenso_que_volta_a_lista_e_reactivado(self):
        self._import()
        path = write_workbook(self, (('Folha1', LIST_HEADERS, [
            list_row('Rosa Neves', 'TS2AA3', '603', bi=345),
            list_row('Adelaide Correia', 'TS2AA1', '601', bi=133),
            list_row('Edmer Quaresma', 'TS2AA2', '602'),
        ]),))
        call_command('import_beneficiarios_excel', path, username=self.user.username,
                     benefit_plan_id=str(self.benefit_plan.id), suspender_ausentes=True, stdout=StringIO())
        self.assertEqual(self._status(self.group_out), 'ACTIVE')

    def test_nome_da_lista_diferente_da_correccao_e_conflito(self):
        output = self._import(corrections=self._corrections(new_name='Outra Pessoa'))
        self.assertIn("a correcção de nome indica 'Outra Pessoa'", output)
        self.adelina.refresh_from_db()
        self.assertEqual(self.adelina.first_name, 'Adelina')
        # O agregado está na lista: não é suspenso, mesmo com conflito
        self.assertEqual(self._status(self.group_name), 'ACTIVE')

    def test_registar_obito(self):
        from individual.models import Group, GroupIndividual, Individual

        # O chefe não pode ser registado antes de mudar o chefe
        with self.assertRaises(CommandError):
            call_command('registar_obito', nia='TS2AA2', bi='234', referencia='Email DPSSF 10/12',
                         username=self.user.username, stdout=StringIO())

        self._import()
        call_command('registar_obito', nia='TS2AA2', bi='234', referencia='Email DPSSF 10/12', dry_run=True,
                     username=self.user.username, stdout=StringIO())
        self.assertIn('Piquinina', self._roles(self.group_death))

        out = StringIO()
        call_command('registar_obito', nia='TS2AA2', bi='234', referencia='Email DPSSF 10/12',
                     username=self.user.username, stdout=out)
        self.assertIn('deixa de ser membro activo do agregado TS2AA2', out.getvalue())
        self.assertEqual(self._roles(self.group_death), {'Edmer': ('HEAD', 'PRIMARY')})

        # Nada é apagado: a pessoa e a ligação ficam no histórico
        piquinina = Individual.objects.get(id=self.piquinina.id)
        self.assertFalse(piquinina.is_deleted)
        self.assertEqual(piquinina.json_ext['obito']['referencia'], 'Email DPSSF 10/12')
        self.assertIsNone(piquinina.json_ext['obito']['data'])
        self.assertTrue(GroupIndividual.objects.filter(group=self.group_death, individual=piquinina,
                                                       is_deleted=True).exists())
        self.assertEqual(Group.objects.get(id=self.group_death.id).json_ext['nome'], 'Edmer Quaresma')

    # ── Casos indicados no ficheiro de correcções (carregamento feito pela DPSSF) ──

    def test_obito_no_ficheiro_de_correccoes(self):
        from individual.models import Individual

        corrections = self._corrections(extra=['OBITO,602,234,2026-11-30,Email DPSSF 10/12'])
        # Simulação: a chefe só deixa de o ser com a lista, mas o óbito já aparece no relatório
        output = self._import(corrections=corrections, dry_run=True)
        self.assertIn('Óbitos registados         : 1', output)
        self.assertIn('Piquinina', self._roles(self.group_death))

        output = self._import(corrections=corrections)
        self.assertIn('NIA TS2AA2: Piquinina Esteves deixa de ser membro activo', output)
        self.assertEqual(self._roles(self.group_death), {'Edmer': ('HEAD', 'PRIMARY')})
        piquinina = Individual.objects.get(id=self.piquinina.id)
        self.assertEqual(piquinina.json_ext['obito']['data'], '2026-11-30')

    def test_obito_do_titular_da_lista_e_conflito(self):
        output = self._import(corrections=self._corrections(extra=['OBITO,TS2AA1,133,,Email DPSSF']))
        self.assertIn('é o titular do agregado TS2AA1 na lista', output)
        self.assertIn('Adelaide', self._roles(self.group_name))

    def test_saida_por_graduacao(self):
        from social_protection.models import GroupBeneficiary

        output = self._import(corrections=self._corrections(extra=['SAIDA,603,,graduated,Ofício 12/2026']))
        self.assertIn('Graduados (fora da lista) : 1', output)
        self.assertIn('Suspensos (fora da lista) : 0', output)
        beneficiary = GroupBeneficiary.objects.get(group=self.group_out, benefit_plan=self.benefit_plan)
        self.assertEqual(beneficiary.status, 'GRADUATED')
        self.assertEqual(beneficiary.json_ext['saida']['motivo'], 'Ofício 12/2026')

    def test_saida_de_agregado_da_lista_e_ignorada(self):
        output = self._import(corrections=self._corrections(extra=['SAIDA,TS2AA1,,SUSPENDED,Teste']))
        self.assertIn('consta da lista — ignorada', output)
        self.assertEqual(self._status(self.group_name), 'ACTIVE')

    def test_numero_de_saidas_diferente_do_esperado_nao_grava(self):
        with self.assertRaisesMessage(CommandError, 'eram esperados 2'):
            self._import(suspensos_esperados=2)
        self.assertEqual(self._status(self.group_out), 'ACTIVE')
        self.adelina.refresh_from_db()
        self.assertEqual(self.adelina.first_name, 'Adelina')

        output = self._import(suspensos_esperados=1)
        self.assertEqual(self._status(self.group_out), 'SUSPENDED')
        self.assertIn('Verificação final         : agregados activos: 2 | titulares: 2 | NIB repetidos: 0', output)

    def test_nib_repetido_na_lista_e_conflito(self):
        output = self._import(rows=self._rows(nib_602='000100000000000000601'))
        self.assertIn('NIB 000100000000000000601 repetido no ficheiro (já na linha 2)', output)
        self.assertEqual(self._roles(self.group_death)['Piquinina'], ('HEAD', 'PRIMARY'))

    def test_mudancas_de_conta_e_entradas(self):
        output = self._import()
        self.assertIn('Mudanças de conta (NIB)   : 0', output)
        output = self._import(rows=self._rows(nib_601='000200000000000009999'), dry_run=True)
        self.assertIn('NIA TS2AA1: 000100***0601 → 000200***9999', output)

        path = write_workbook(self, (('Folha1', LIST_HEADERS, self._rows() + [
            list_row('Rosa Neves', 'TS2AA3', '603', bi=345, nib='000100000000000000603')]),))
        out = StringIO()
        call_command('import_beneficiarios_excel', path, username=self.user.username,
                     benefit_plan_id=str(self.benefit_plan.id), suspender_ausentes=True, stdout=out)
        self.assertIn('NIA TS2AA3 — Rosa Neves (reactivado)', out.getvalue())

    def test_tarefa_do_ecra_com_correccoes(self):
        import base64
        from core.models import MutationLog
        from payroll.tasks import importar_beneficiarios_task

        path = write_workbook(self, (('Folha1', LIST_HEADERS, self._rows()),))
        with open(path, 'rb') as handle:
            excel_b64 = base64.b64encode(handle.read()).decode('ascii')
        with open(self._corrections(), 'rb') as handle:
            corrections_b64 = base64.b64encode(handle.read()).decode('ascii')
        log = MutationLog.objects.create(client_mutation_id='pfv-dez-teste', client_mutation_label='teste',
                                         status=0, user=self.user, json_content='{}')
        importar_beneficiarios_task(log.client_mutation_id, excel_b64, self.user.username, False, None,
                                    str(self.benefit_plan.id), None, 'CASH', '.xlsx',
                                    correcoes_b64=corrections_b64, suspender_ausentes=True, suspensos_esperados=1)
        log.refresh_from_db()
        self.assertEqual(log.status, 2, log.error)
        self.assertIn('nome Adelina Correia → Adelaide Correia', log.json_ext['output'])
        self.assertEqual(self._status(self.group_out), 'SUSPENDED')

    def test_direito_de_carregar_a_lista(self):
        from types import SimpleNamespace
        from payroll.views_beneficiarios import _require_import_right

        def request(is_staff, rights):
            user = SimpleNamespace(is_staff=is_staff, has_perms=lambda perms: set(perms) <= set(rights))
            return SimpleNamespace(user=user)

        self.assertIsNone(_require_import_right(request(True, [])))
        self.assertIsNone(_require_import_right(request(False, ['208001'])))
        self.assertEqual(_require_import_right(request(False, [])).status_code, 403)
