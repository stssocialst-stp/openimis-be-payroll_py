"""
uniformizar_localizacao: distrito do Príncipe → RAP, distrito e localidade do CSU nos membros e agregados;
e a coluna da localidade na exportação dos agregados.
"""
import io

import pandas as pd
from django.core.management import call_command
from django.test import TestCase

from core.test_helpers import LogInHelper


class UniformizarLocalizacaoTest(TestCase):

    @classmethod
    def setUpTestData(cls):
        from individual.models import Group, GroupIndividual, Individual
        from location.models import Location
        from payroll import csu2026_agregado

        cls.user = LogInHelper().get_or_create_user_api(username='uniformizar_loc')
        other_district = Location.objects.filter(type='D', validity_to__isnull=True).first()
        cls.principe = Location.objects.create(code='TSPR', name='PRÍNCIPE', type='D',
                                               parent=other_district.parent, audit_user_id=-1)

        def household(code, location, head_json):
            group = Group(code=code, json_ext={}, location=location)
            group.save(user=cls.user)
            members = []
            for first, role, json_ext in (('Chefe', GroupIndividual.Role.HEAD, head_json),
                                          ('Filho', GroupIndividual.Role.SON, {'distrito': 'PRÍNCIPE'})):
                individual = Individual(first_name=first, last_name=code, dob='1980-01-01', json_ext=json_ext)
                individual.save(user=cls.user)
                GroupIndividual(group=group, individual=individual, role=role).save(user=cls.user)
                members.append(individual)
            csu2026_agregado.align_group(group, cls.user)
            return group, members

        cls.group_csu, cls.members_csu = household(
            'UL1AA1', cls.principe,
            {'distrito': 'PRÍNCIPE', 'csu2026_agregado': {'index': '1', 'distrito': 'RAP',
                                                          'localidade': 'Santo António'}})
        cls.other_district = other_district
        cls.group_sem_csu, cls.members_sem_csu = household('UL1AA2', other_district, {})

    def _run(self, *extra):
        out = io.StringIO()
        call_command('uniformizar_localizacao', *extra, username=self.user.username, stdout=out)
        return out.getvalue()

    def test_simulacao_nao_grava(self):
        output = self._run('--dry-run')
        self.assertIn('Distrito renomeado: PRÍNCIPE → RAP', output)
        self.principe.refresh_from_db()
        self.assertEqual(self.principe.name, 'PRÍNCIPE')
        self.members_csu[1].refresh_from_db()
        self.assertEqual(self.members_csu[1].json_ext['distrito'], 'PRÍNCIPE')

    def test_distrito_e_localidade(self):
        from individual.models import Group

        output = self._run()
        self.assertIn('Distrito renomeado: PRÍNCIPE → RAP', output)
        self.principe.refresh_from_db()
        self.assertEqual(self.principe.name, 'RAP')

        for individual in self.members_csu:
            individual.refresh_from_db()
            self.assertEqual((individual.json_ext['distrito'], individual.json_ext['localidade']),
                             ('RAP', 'Santo António'))
        group = Group.objects.get(id=self.group_csu.id)
        self.assertEqual((group.json_ext['distrito'], group.json_ext['localidade']), ('RAP', 'Santo António'))

        # sem dados do CSU: só o distrito
        for individual in self.members_sem_csu:
            individual.refresh_from_db()
            self.assertEqual(individual.json_ext['distrito'], self.other_district.name)
            self.assertNotIn('localidade', individual.json_ext)

        # segunda passagem não altera nada
        self.assertIn('Agregados alterados       : 0', self._run())

    def test_coluna_localidade_no_export(self):
        from payroll.export_patches import patch_group_locality

        self._run()
        df = patch_group_locality(pd.DataFrame({'group__id': [self.group_csu.id, self.group_sem_csu.id]}))
        self.assertEqual(df['group__localidade'].iloc[0], 'Santo António')
        self.assertTrue(pd.isna(df['group__localidade'].iloc[1]))  # sem CSU: vazia
