"""Pedido DPSSF de 02/12/2026: chefe (titular PFV / mm1), campos dos ecrãs e PMT."""
import os
import tempfile
from io import StringIO

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from payroll import csu2026
from payroll.tests.csu2026_tests import (
    EMIGRANT_HEADERS, HOUSEHOLD_HEADERS, MEMBER_DATA_HEADERS, MEMBER_HEADERS, household, member, member_data,
)


def write_workbook(test, sheets):
    import openpyxl

    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for name, headers, rows in sheets:
        sheet = workbook.create_sheet(name)
        sheet.append(headers)
        for row in rows:
            sheet.append(row)
    handle, path = tempfile.mkstemp(suffix='.xlsx')
    os.close(handle)
    workbook.save(path)
    test.addCleanup(os.remove, path)
    return path


class Csu2026HeadNameTest(SimpleTestCase):

    def _read(self, head_names):
        path = write_workbook(self, (
            (csu2026.SHEET_HOUSEHOLDS, HOUSEHOLD_HEADERS + [csu2026.COL_HEAD_NAME],
             [household(i, f'AB{i}CD{i}') + [name] for i, name in head_names.items()]),
            (csu2026.SHEET_MEMBERS, MEMBER_HEADERS, [
                member(i, pos, name) for i in head_names for pos, name in ((1, 'Ana Lima'), (2, 'Rui Lima'))
            ]),
            (csu2026.SHEET_MEMBER_DATA, MEMBER_DATA_HEADERS, [
                row for i in head_names for row in (
                    member_data(i, 1, 'Ana Lima', 'CHEFE do agregado famíliar'),
                    member_data(i, 2, 'Rui Lima', 'FILHO(A) do chefe do agregado famíliar'),
                )
            ]),
            (csu2026.SHEET_EMIGRANTS, EMIGRANT_HEADERS, []),
        ))
        return csu2026.read_csu_file(path).households

    def test_mm1_prevalece_sobre_f1(self):
        households = self._read({1: ' rui  LIMA ', 2: 'Ana Lima', 3: 'Pessoa Inexistente', 4: None})

        first = households['1']
        self.assertEqual(first.head.full_name, 'Rui Lima')
        # O novo chefe é filho da chefe do CSU → ela passa a mãe
        self.assertEqual([(m.full_name, m.role) for m in first.members],
                         [('Rui Lima', 'HEAD'), ('Ana Lima', 'MOTHER')])
        self.assertTrue(first.head_from_head_name)

        for index in ('2', '4'):  # mm1 = chefe do F1, ou vazio → F1
            self.assertEqual(households[index].head.full_name, 'Ana Lima')
            self.assertFalse(households[index].head_from_head_name)
            self.assertFalse(households[index].head_name_unmatched)

        third = households['3']
        self.assertEqual(third.head.full_name, 'Ana Lima')
        self.assertTrue(third.head_name_unmatched)


def make_member(pos, name, relation, sex='F'):
    return csu2026.Member(key=f'u:{pos}', pos=str(pos), full_name=name, first_name=name.split()[0],
                          last_name=name.split()[-1], sex=sex, dob=None, dob_estimated=False, relation=relation,
                          role=csu2026.role_for(relation, sex), bi='', document_type='', document_number='')


def make_household(members, head_name=''):
    return csu2026.Household(index='9', uuid='u', nia='AB9CD9', nia_original='', present=True, district='',
                             data={}, members=members, head_name=head_name)


class Csu2026ParentescoTest(SimpleTestCase):
    """Validação DPSSF de 05/12/2026: parentesco depois da mudança de chefe."""

    def setUp(self):
        self.ana = make_member(1, 'Ana Lima', 'CHEFE do agregado famíliar')
        self.rui = make_member(2, 'Rui Lima', 'CÔNJUGE OU PARCEIRO(A) do chefe do agregado famíliar', 'M')
        self.eva = make_member(3, 'Eva Lima', 'FILHO(A) do chefe do agregado famíliar')
        self.ze = make_member(4, 'Zé Costa', 'GENRO/NORA do chefe do agregado famíliar', 'M')
        self.household = make_household([self.ana, self.rui, self.eva, self.ze])

    def test_conjuge_passa_a_chefe(self):
        csu2026.set_head(self.household, self.rui)
        roles = {m.full_name: (m.role, m.pending_relation) for m in self.household.members}
        self.assertEqual(roles['Rui Lima'], ('HEAD', None))
        self.assertEqual(roles['Ana Lima'], ('SPOUSE', None))
        # O parentesco da filha foi declarado em relação à Ana: fica, marcado para validação
        self.assertEqual(roles['Eva Lima'], ('DAUGHTER', {
            'parentesco_csu': 'FILHO(A) do chefe do agregado famíliar', 'em_relacao_a': 'Ana Lima'}))

    def test_parentesco_sem_correspondencia_segura(self):
        csu2026.set_head(self.household, self.ze)
        self.assertEqual(self.ana.role, csu2026.FORMER_HEAD_ROLE)
        self.assertEqual(self.ana.pending_relation['parentesco_csu'], 'CHEFE do agregado famíliar')
        self.assertEqual(csu2026.former_head_role('FILHO(A) do chefe', ''), None)  # sexo desconhecido

    def test_voltar_ao_chefe_do_csu_tira_as_marcas(self):
        csu2026.set_head(self.household, self.eva)
        self.assertEqual((self.ana.role, self.ana.pending_relation), ('MOTHER', None))
        csu2026.set_head(self.household, self.ana)
        self.assertEqual([(m.role, m.pending_relation) for m in self.household.members],
                         [('HEAD', None), ('SPOUSE', None), ('DAUGHTER', None), ('OTHER RELATIVE', None)])

    def test_homonimos_fica_o_chefe_do_f1(self):
        twin = make_member(2, 'Ana Lima', 'IRMÃO(Ã) do chefe do agregado famíliar', 'M')
        household = make_household([self.ana, twin], head_name='ANA LIMA')
        csu2026._apply_head_names({'9': household})
        self.assertIs(household.head, self.ana)
        self.assertFalse(household.head_name_unmatched)


class Csu2026DisplayFieldsTest(SimpleTestCase):

    def test_campos_dos_ecras(self):
        json_ext = {'bilhete_didentidade': 123456, 'csu2026': {'respostas': {'E2': ' Aninha '}}}
        csu2026.apply_display_fields(json_ext, first_name='Ana', last_name='Lima', district='Mé-Zóchi')
        self.assertEqual(json_ext['nome'], 'Ana Lima')
        self.assertEqual(json_ext['vulgo'], 'Aninha')
        self.assertEqual(json_ext['num_doc_id'], '123456')
        self.assertEqual(json_ext['distrito'], 'Mé-Zóchi')

    def test_sem_bi_nem_vulgo_mantem_o_que_existe(self):
        json_ext = {'vulgo': 'antigo', 'num_doc_id': 'X1'}
        csu2026.apply_display_fields(json_ext, first_name='Ronaldo', last_name='-')
        self.assertEqual(json_ext, {'vulgo': 'antigo', 'num_doc_id': 'X1', 'nome': 'Ronaldo'})

    def test_ficheiro_pmt(self):
        rows = [(10, 7.059666633605957), (10, 7.059666633605957), (11, None), (12, '6.5')]
        path = write_workbook(self, (('Sheet1', ['_index', 'pmt26'], rows),))
        self.assertEqual(csu2026.read_pmt_file(path), {'10': 7.059667, '12': 6.5})

        path = write_workbook(self, (('Sheet1', ['_index', 'pmt26'], [(10, 7.1), (10, 7.2)]),))
        with self.assertRaises(csu2026.CsuFileError):
            csu2026.read_pmt_file(path)


RELATION_BY_ROLE = {
    'HEAD': 'CHEFE do agregado famíliar',
    'SON': 'FILHO(A) do chefe do agregado famíliar',
    'DAUGHTER': 'FILHO(A) do chefe do agregado famíliar',
    'BROTHER': 'IRMÃO(Ã) do chefe do agregado famíliar',
}


class CorrigirAgregadosCsu2026Test(TestCase):

    @classmethod
    def setUpTestData(cls):
        from core.test_helpers import LogInHelper
        from location.models import Location
        from social_protection.models import BenefitPlan, GroupBeneficiary, BeneficiaryStatus
        from social_protection.tests.data import service_add_payload

        cls.user = LogInHelper().get_or_create_user_api(username='csu_correcao')
        cls.district = Location.objects.filter(type='D', validity_to__isnull=True).first()
        village = Location.objects.filter(type='V', validity_to__isnull=True,
                                          parent__parent=cls.district).first()

        # Agregado fora do PFV: o mm1 indica o filho
        cls.group_mm1, (cls.ana, cls.rui, cls.zita) = cls._household('TS1AB1', '501', [
            ('Ana', 'Lima', 'HEAD', 'Aninha', '111'), ('Rui', 'Lima', 'SON', 'Ruizinho', None),
            ('Zita', 'Lima', 'DAUGHTER', 'Zizi', None)], location=village)
        # Agregado do PFV: a titular (PRIMARY) é a filha
        cls.group_pfv, (cls.eva, cls.rita) = cls._household('TS1AB2', '502', [
            ('Eva', 'Costa', 'HEAD', 'Evinha', None), ('Rita', 'Costa', 'DAUGHTER', 'Ritinha', '222')],
            primary=1)
        benefit_plan = BenefitPlan(**{**service_add_payload, 'type': BenefitPlan.BenefitPlanType.GROUP_TYPE})
        benefit_plan.save(username=cls.user.username)
        GroupBeneficiary(group=cls.group_pfv, benefit_plan=benefit_plan, status=BeneficiaryStatus.ACTIVE,
                         json_ext={}).save(username=cls.user.username)
        cls.benefit_plan = benefit_plan
        # Homónimos (como o INDEX 5871): o mm1 corresponde a dois membros, um deles chefe no F1
        cls.group_twins, _ = cls._household('TS1AB3', '503', [
            ('Sílvia', 'Mendes', 'HEAD', None, None), ('Silvia', 'Mendes', 'BROTHER', None, None)])

    @classmethod
    def _household(cls, code, index, people, primary=0, location=None):
        from individual.models import Group, GroupIndividual, Individual

        group = Group(code=code, location=location or cls.district, json_ext={})
        group.save(user=cls.user)
        individuals = []
        for position, (first, last, role, nickname, bi) in enumerate(people):
            json_ext = {'csu2026': {'index': index, 'respostas': {'E2': nickname} if nickname else {},
                                    'parentesco': RELATION_BY_ROLE[role]},
                        'sexo': 'M' if role in ('SON', 'BROTHER') else 'F'}
            if bi:
                json_ext['bilhete_didentidade'] = bi
            if role == 'HEAD':
                json_ext['csu2026_agregado'] = {'index': index}
                json_ext['PMT'] = 1.0
            individual = Individual(first_name=first, last_name=last, dob='1990-01-01', json_ext=json_ext)
            individual.save(user=cls.user)
            gi = GroupIndividual(group=group, individual=individual, role=role)
            if position == primary:
                gi.recipient_type = GroupIndividual.RecipientType.PRIMARY
            gi.save(user=cls.user)
            individuals.append(individual)
        group.json_ext = {'csu2026_agregado': {'index': index}}
        group.save(user=cls.user)
        return group, individuals

    def _files(self):
        csu = write_workbook(self, ((csu2026.SHEET_HOUSEHOLDS, ['_index', 'mm1'],
                                     [('501', 'RUI LIMA'), ('502', 'Eva Costa'), ('503', 'SILVIA MENDES')]),))
        pmt = write_workbook(self, (('Sheet1', ['_index', 'pmt26'], [(501, 7.25), (999, 6.0)]),))
        return csu, pmt

    def _run(self, **options):
        csu, pmt = self._files()
        out = StringIO()
        call_command('corrigir_agregados_csu_2026', csu=csu, pmt=pmt, username=self.user.username,
                     benefit_plan_id=str(self.benefit_plan.id), stdout=out, **options)
        return out.getvalue()

    def _roles(self, group):
        from individual.models import GroupIndividual

        return {gi.individual.first_name: gi.role
                for gi in GroupIndividual.objects.filter(group=group, is_deleted=False).select_related('individual')}

    def test_dry_run_nao_grava(self):
        output = self._run(dry_run=True)
        self.assertIn('chefe alterado (mm1)', output)
        self.assertIn('chefe alterado (titular PFV)', output)
        self.assertEqual(self._roles(self.group_mm1), {'Ana': 'HEAD', 'Rui': 'SON', 'Zita': 'DAUGHTER'})
        self.ana.refresh_from_db()
        self.assertNotIn('nome', self.ana.json_ext)

    def test_correccao(self):
        from individual.models import Group, Individual

        output = self._run()
        self.assertNotIn('mm1 sem correspondência', output)
        self.assertIn('chefe anterior passa a MOTHER', output)

        # mm1: o filho passa a chefe e recebe os dados do agregado e o PMT do ficheiro
        # O novo chefe é filho da chefe do CSU → ela passa a MOTHER; a irmã fica com o parentesco do
        # CSU (em relação à Ana), marcado para validação
        self.assertEqual(self._roles(self.group_mm1), {'Ana': 'MOTHER', 'Rui': 'HEAD', 'Zita': 'DAUGHTER'})
        rui, ana = Individual.objects.get(id=self.rui.id), Individual.objects.get(id=self.ana.id)
        zita = Individual.objects.get(first_name='Zita', last_name='Lima')
        self.assertEqual(zita.json_ext[csu2026.PENDING_RELATION_KEY],
                         {'parentesco_csu': RELATION_BY_ROLE['DAUGHTER'], 'em_relacao_a': 'Ana Lima'})
        self.assertNotIn(csu2026.PENDING_RELATION_KEY, ana.json_ext)
        self.assertNotIn(csu2026.PENDING_RELATION_KEY, rui.json_ext)
        self.assertEqual(rui.json_ext['csu2026_agregado'], {'index': '501'})
        self.assertEqual(rui.json_ext['PMT'], 7.25)
        self.assertNotIn('csu2026_agregado', ana.json_ext)
        self.assertNotIn('PMT', ana.json_ext)
        self.assertEqual((ana.json_ext['nome'], ana.json_ext['vulgo'], ana.json_ext['num_doc_id']),
                         ('Ana Lima', 'Aninha', '111'))
        # O distrito é o da localização do agregado, mesmo que seja uma aldeia
        self.assertEqual(ana.json_ext['distrito'], self.district.name)

        group = Group.objects.get(id=self.group_mm1.id)
        self.assertEqual((group.json_ext['nome'], group.json_ext['vulgo'], group.json_ext['PMT']),
                         ('Rui Lima', 'Ruizinho', 7.25))
        self.assertEqual(group.json_ext['head'], 'Rui Lima')

        # PFV: a titular passa a chefe (prevalece sobre o mm1); sem PMT no ficheiro → sem a chave
        self.assertEqual(self._roles(self.group_pfv), {'Eva': 'MOTHER', 'Rita': 'HEAD'})
        rita = Individual.objects.get(id=self.rita.id)
        self.assertEqual(rita.json_ext['csu2026_agregado'], {'index': '502'})
        self.assertNotIn('PMT', rita.json_ext)
        self.assertNotIn('PMT', Group.objects.get(id=self.group_pfv.id).json_ext)
        self.assertEqual(rita.json_ext['num_doc_id'], '222')

        # Homónimos: fica a chefe do F1, sem sinalização
        self.assertEqual(self._roles(self.group_twins), {'Sílvia': 'HEAD', 'Silvia': 'BROTHER'})

        # Segunda passagem: nada a alterar
        output = self._run()
        self.assertNotIn('chefe alterado', output)
        self.assertNotIn('membros actualizados', output)

    def test_agregado_sem_localizacao_recebe_o_distrito_do_csu(self):
        from individual.models import Group, Individual
        from location.models import Location

        district = Location.objects.create(code='TSMZ', name='MÉ-ZÓCHI', type='D', parent=self.district.parent,
                                           audit_user_id=-1)
        Group.objects.filter(id=self.group_mm1.id).update(
            location=None, json_ext={'csu2026_agregado': {'index': '501', 'distrito': 'Mé-Zóchi'}})

        output = self._run()

        self.assertEqual(Group.objects.get(id=self.group_mm1.id).location_id, district.id)
        rui = Individual.objects.get(id=self.rui.id)
        self.assertEqual((rui.location_id, rui.json_ext['distrito']), (district.id, 'MÉ-ZÓCHI'))
        self.assertIn('localização atribuída', output)
