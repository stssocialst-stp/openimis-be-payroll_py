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


class PfvListaSemCsuTest(TestCase):
    """
    Agregados carregados só a partir da lista de pagamento (como em produção, antes da importação do
    CSU): um Individual por agregado, com NIA, INDEX e BI no json_ext.
    """

    @classmethod
    def setUpTestData(cls):
        from core.test_helpers import LogInHelper
        from social_protection.models import BenefitPlan, BeneficiaryStatus, GroupBeneficiary
        from social_protection.tests.data import service_add_payload

        cls.user = LogInHelper().get_or_create_user_api(username='pfv_sem_csu')
        cls.benefit_plan = BenefitPlan(**{**service_add_payload, 'type': BenefitPlan.BenefitPlanType.GROUP_TYPE})
        cls.benefit_plan.save(username=cls.user.username)
        cls.groups = {}
        for code, index, first, last, bi in (
                ('LS1AA1', '801', 'Albertina', 'Dias', '98652'),        # BI repetido entre agregados
                ('LS1AA2', '802', 'Albetina', 'Marcelo', '98652'),
                ('LS1AA3', '7218', 'Jaquiniza', 'Cardoso', '22579'),    # INDEX corrigido (7218 → 7467)
                ('LS1AA4', '9600', 'Esmeralda', 'Pereira', '261743'),   # INDEX corrigido (9600 → 767)
                ('LS1AA5', '803', 'Piquinina', 'Esteves', '234969'),    # chefe falecida
        ):
            cls.groups[code] = cls._household(code, index, first, last, bi)
        # Outro registo com o BI 98652, fora destes agregados
        cls._person('Outra', 'Pessoa', {'bilhete_didentidade': '98652'})
        for group in cls.groups.values():
            GroupBeneficiary(group=group, benefit_plan=cls.benefit_plan, status=BeneficiaryStatus.ACTIVE,
                             json_ext={}).save(username=cls.user.username)

    @classmethod
    def _person(cls, first, last, json_ext):
        from individual.models import Individual

        individual = Individual(first_name=first, last_name=last, dob='1980-01-01', json_ext=json_ext)
        individual.save(user=cls.user)
        return individual

    @classmethod
    def _household(cls, code, index, first, last, bi):
        from individual.models import Group, GroupIndividual

        group = Group(code=code, json_ext={})
        group.save(user=cls.user)
        individual = cls._person(first, last, {'agregado_id': code, 'index_csu2026': index,
                                               'bilhete_didentidade': bi, 'NIB': f'0002000000000000{index:0>5}'})
        GroupIndividual(group=group, individual=individual, role=GroupIndividual.Role.HEAD,
                        recipient_type=GroupIndividual.RecipientType.PRIMARY).save(user=cls.user)
        return group

    @staticmethod
    def _rows():
        return [
            list_row('Albertina Dias', 'LS1AA1', '801', bi='98652', nib='000300000000000000001'),
            list_row('Albetina Marcelo', 'LS1AA2', '802', bi='98652', nib='000300000000000000002'),
            list_row('Jaquiniza Cardoso', 'LS1AA3', '7467', bi='22579', nib='000300000000000000003'),
            list_row('Esmeralda Pereira', 'LS1AA4', '9600', bi='261743', nib='000300000000000000004'),
            list_row('Edmer Quaresma', 'LS1AA5', '803', nib='000300000000000000005'),
        ]

    def _corrections(self):
        handle, path = tempfile.mkstemp(suffix='.csv')
        with os.fdopen(handle, 'w', encoding='utf-8') as out:
            out.write('tipo,index,valor_anterior,valor_novo,referencia\n'
                      'INDEX_LISTA,7218,,7467,Email DPSSF 23/11\n'
                      'INDEX_LISTA,9600,,767,Email DPSSF 23/11\n'
                      'OBITO,LS1AA5,234969,,Email DPSSF 10/12/2026\n')
        self.addCleanup(os.remove, path)
        return path

    def _import(self, **options):
        path = write_workbook(self, (('Folha1', LIST_HEADERS, self._rows()),))
        out = StringIO()
        call_command('import_beneficiarios_excel', path, username=self.user.username,
                     benefit_plan_id=str(self.benefit_plan.id), suspender_ausentes=True,
                     correcoes=self._corrections(), stdout=out, **options)
        return out.getvalue()

    def _titular(self, code):
        from individual.models import GroupIndividual

        gis = GroupIndividual.objects.filter(group=self.groups[code], is_deleted=False).select_related('individual')
        return {(gi.individual.first_name, gi.role, gi.recipient_type) for gi in gis}

    def _json(self, code):
        from individual.models import GroupIndividual

        return GroupIndividual.objects.get(group=self.groups[code], is_deleted=False).individual.json_ext

    def test_simulacao(self):
        output = self._import(dry_run=True)
        self.assertIn('Conflitos (não alterados) : 0', output)
        self.assertIn('Chefe do agregado mudado  : 1', output)
        self.assertIn('Óbitos registados         : 1', output)
        self.assertIn('Mudanças de conta (NIB)   : 5', output)
        self.assertIn('Erros                     : 0', output)
        self.assertEqual(self._titular('LS1AA5'), {('Piquinina', 'HEAD', 'PRIMARY')})

    def test_bi_repetido_e_index_corrigido(self):
        output = self._import()
        self.assertIn('Conflitos (não alterados) : 0', output)
        self.assertEqual(self._json('LS1AA1')['NIB'], '000300000000000000001')
        self.assertEqual(self._json('LS1AA2')['NIB'], '000300000000000000002')
        self.assertEqual(self._json('LS1AA3')['index_csu2026'], '7467')
        self.assertEqual(self._json('LS1AA4')['index_csu2026'], '767')
        self.assertEqual(self._json('LS1AA4')['NIB'], '000300000000000000004')

    def test_obito_substitui_titular_sem_escrever_por_cima(self):
        from individual.models import Individual

        piquinina = Individual.objects.get(json_ext__bilhete_didentidade='234969')
        output = self._import()
        self.assertIn('NIA LS1AA5: Piquinina Esteves deixa de ser membro activo', output)
        self.assertEqual(self._titular('LS1AA5'), {('Edmer', 'HEAD', 'PRIMARY')})
        piquinina.refresh_from_db()
        self.assertEqual((piquinina.first_name, piquinina.last_name), ('Piquinina', 'Esteves'))
        self.assertEqual(piquinina.json_ext['obito']['agregado'], 'LS1AA5')
        edmer = Individual.objects.get(first_name='Edmer')
        self.assertNotEqual(edmer.id, piquinina.id)
        self.assertEqual((edmer.nib, edmer.json_ext['index_csu2026']), ('000300000000000000005', '803'))
        self.assertIn('Verificação final', output)
        self.assertIn('agregados activos: 5 | titulares: 5 | NIB repetidos: 0', output)

        # Mês seguinte, com o mesmo ficheiro de correcções: nada muda e não há conflitos
        output = self._import()
        self.assertIn('Conflitos (não alterados) : 0', output)
        self.assertIn('Indivíduos criados        : 0', output)
        self.assertIn('Óbitos registados         : 0', output)
        self.assertEqual(self._titular('LS1AA5'), {('Edmer', 'HEAD', 'PRIMARY')})
